"""Standalone append-only file store for tamper-evident project work records.

Operates on any directory supplied by a caller with zero dependency on
``book_library`` internals. Records are never auto-deleted or silently edited.
"""
from __future__ import annotations

import contextlib
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import stat
import sys
import tempfile
from typing import Any, Callable, Iterator, Literal, NoReturn, Sequence, TypeVar

from .chain import (
    build_entry,
    build_head,
    build_pending,
    canonical_json,
    parse_pending,
    parse_strict_json,
    verify_chain,
)
from .conversations import (
    ArchivedConversation,
    CONVERSATIONS_DIRNAME,
    CONVERSATION_META_FILENAME,
    CONVERSATION_RAW_FILENAME,
    ConversationNotFoundError,
    LinkedConversationExport,
    MAX_CONVERSATION_BYTES,
    _DARWIN_ROOT_SYMLINKS,
    _READ_CHUNK_BYTES,
    conversation_format_label,
    conversation_id_from_sha256,
    default_conversation_title,
    derive_conversation_links,
    detect_and_parse_transcript,
    read_transcript_source_file,
    utc_imported_timestamp,
    validate_conversation_id,
    validate_conversation_title,
    validate_link_note,
)
from .export import is_entry_chain_tampered, render_html, render_markdown, safe_export_filename, summarize_entries
from .fingerprint import (
    FINGERPRINT_FORMAT_VERSION,
    FingerprintVerificationResult,
    MAX_FINGERPRINT_NOTE,
    compute_record_tag,
    format_record_fingerprint,
    format_spoken_summary,
    format_utc_fingerprint_time,
    verify_fingerprint_against_chain,
)
from .models import (
    Actor,
    ExportContext,
    GLOBAL_EXPORT_SCOPE,
    MAX_DESCRIPTION,
    MAX_SUMMARY,
    MAX_TOOL,
    SCHEMA_VERSION,
    VerificationIssue,
    VerificationResult,
    WorkRecordEntry,
    WorkRecordIntegrityError,
    is_strict_int,
    utc_now,
    validate_entry_type,
    validate_hex64,
    validate_identifier,
    validate_iso_date,
    validate_line,
    validate_multiline,
    validate_producer,
    validate_timestamp,
)
from .redactions import (
    ActiveRedaction,
    derive_redactions,
    format_tool_call_args,
    normalize_redactable_text,
    redactions_for_export,
    resolve_entry_field_text,
    resolve_turn_field_text,
    span_sha256,
    validate_char_range,
    validate_entry_field_name,
    validate_export_scope,
    validate_redaction_reason,
    validate_turn_field_name,
)

LOG_FILENAME = 'entries.jsonl'
HEAD_FILENAME = 'head.json'
PENDING_FILENAME = 'pending.json'
LOCK_FILENAME = '.lock'
DIR_READY_FILENAME = '.dir-ready'
DIR_SETUP_PENDING_FILENAME = '.dir-setup-pending'
_COMMIT_EVIDENCE_FILENAMES = (HEAD_FILENAME, LOG_FILENAME, PENDING_FILENAME)
_MAX_READY_MARKER_BYTES = 64 * 1024
_DIR_STABILITY_RETRIES = 4
_STAGING_PREFIX = '.importing-'
MAX_CONVERSATION_META_BYTES = 1 * 1024 * 1024  # 1 MiB ceiling for immutable meta.json
_T = TypeVar('_T')
_DELETABLE_RECORD_FILENAMES: frozenset[str] = frozenset({LOG_FILENAME, HEAD_FILENAME, PENDING_FILENAME})
_ALLOWED_RECORD_FILENAMES: frozenset[str] = frozenset({
    LOG_FILENAME,
    HEAD_FILENAME,
    PENDING_FILENAME,
    LOCK_FILENAME,
    DIR_READY_FILENAME,
    DIR_SETUP_PENDING_FILENAME,
})


class _ArchiveSizeExceededError(ValueError):
    """Internal marker raised when an archived file exceeds its safety size ceiling."""


class PartialWorkRecordOperationError(OSError):
    """Raised when a multi-record conversation link or unlink commits a subset of targets before failing."""

    def __init__(
        self,
        message: str,
        *,
        action: str,
        conversation_id: str,
        committed_record_ids: list[str],
        failed_record_id: str,
        unstarted_record_ids: list[str],
        uncertain_record_ids: Sequence[str] = (),
        failed_status: str = 'failed_pending_recovery',
        target_statuses: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.action = action
        self.conversation_id = conversation_id
        self.committed_record_ids = list(committed_record_ids)
        self.failed_record_id = failed_record_id
        self.failed_status = failed_status
        self.unstarted_record_ids = list(unstarted_record_ids)
        self.uncertain_record_ids = list(uncertain_record_ids)
        self.target_statuses: dict[str, str] = (
            dict(target_statuses)
            if target_statuses is not None
            else {
                **{rid: 'committed' for rid in committed_record_ids},
                failed_record_id: failed_status,
                **{rid: 'unstarted' for rid in unstarted_record_ids},
                **{rid: 'pending_cleanup_uncertain' for rid in uncertain_record_ids},
            }
        )


def _lstat_optional(path: Path) -> os.stat_result | None:
    """Return ``os.lstat(path)``, or ``None`` strictly on ``FileNotFoundError``."""
    try:
        return os.lstat(path)
    except FileNotFoundError:
        return None


def _open_ordinary_dir_fd(path: Path, label: str, *, allow_missing_tail: bool = False) -> int | None:
    """Walk ``path`` component-by-component with ``O_NOFOLLOW | O_DIRECTORY`` and return the bound dir FD."""
    dir_flags = os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0)
    nofollow_flags = dir_flags | getattr(os, 'O_NOFOLLOW', 0)
    traverse_mode = getattr(os, 'O_SEARCH', getattr(os, 'O_PATH', os.O_RDONLY))
    traverse_flags = traverse_mode | getattr(os, 'O_DIRECTORY', 0)
    traverse_nofollow = traverse_flags | getattr(os, 'O_NOFOLLOW', 0)
    parts = path.parts
    if path.is_absolute():
        components = [c for c in parts[1:] if c not in ('', '.')]
        at_root = True
        try:
            cur_fd = os.open(parts[0], dir_flags)
        except OSError as exc:
            if components and exc.errno == errno.EACCES and traverse_mode != os.O_RDONLY:
                cur_fd = os.open(parts[0], traverse_flags)
            else:
                raise
    else:
        components = [c for c in parts if c not in ('', '.')]
        at_root = False
        try:
            cur_fd = os.open('.', dir_flags)
        except OSError as exc:
            if components and exc.errno == errno.EACCES and traverse_mode != os.O_RDONLY:
                cur_fd = os.open('.', traverse_flags)
            else:
                raise
    try:
        last_idx = len(components) - 1
        for idx, comp in enumerate(components):
            if comp == '..':
                raise ValueError(f'{label} must be an ordinary directory.')
            is_last = idx == last_idx
            try:
                next_fd = os.open(comp, nofollow_flags, dir_fd=cur_fd)
            except FileNotFoundError:
                if allow_missing_tail:
                    os.close(cur_fd)
                    return None
                raise
            except OSError as exc:
                if not is_last and exc.errno == errno.EACCES and traverse_mode != os.O_RDONLY:
                    try:
                        next_fd = os.open(comp, traverse_nofollow, dir_fd=cur_fd)
                    except FileNotFoundError:
                        if allow_missing_tail:
                            os.close(cur_fd)
                            return None
                        raise
                    except OSError as trav_exc:
                        if trav_exc.errno in (errno.ELOOP, errno.ENOTDIR):
                            raise ValueError(f'{label} must be an ordinary directory.') from None
                        raise
                elif (
                    exc.errno in (errno.ELOOP, errno.ENOTDIR)
                    and at_root
                    and idx == 0
                    and sys.platform == 'darwin'
                    and comp in _DARWIN_ROOT_SYMLINKS
                ):
                    try:
                        link_target = os.readlink(comp, dir_fd=cur_fd)
                    except OSError:
                        link_target = ''
                    if link_target == f'private/{comp}':
                        try:
                            priv_fd = os.open('private', nofollow_flags, dir_fd=cur_fd)
                        except OSError as priv_exc:
                            if priv_exc.errno == errno.EACCES and traverse_mode != os.O_RDONLY:
                                priv_fd = os.open('private', traverse_nofollow, dir_fd=cur_fd)
                            else:
                                raise
                        try:
                            try:
                                next_fd = os.open(comp, nofollow_flags, dir_fd=priv_fd)
                            except OSError as alias_exc:
                                if not is_last and alias_exc.errno == errno.EACCES and traverse_mode != os.O_RDONLY:
                                    next_fd = os.open(comp, traverse_nofollow, dir_fd=priv_fd)
                                else:
                                    raise
                        finally:
                            os.close(priv_fd)
                    else:
                        raise ValueError(f'{label} must be an ordinary directory.') from None
                elif exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise ValueError(f'{label} must be an ordinary directory.') from None
                else:
                    raise
            os.close(cur_fd)
            cur_fd = next_fd
        return cur_fd
    except BaseException:
        os.close(cur_fd)
        raise


def _assert_ordinary_dir(path: Path, label: str) -> None:
    dir_fd = _open_ordinary_dir_fd(path, label, allow_missing_tail=True)
    if dir_fd is not None:
        os.close(dir_fd)


def _assert_ordinary_file(path: Path, label: str) -> None:
    parent_fd = _open_ordinary_dir_fd(path.parent, label, allow_missing_tail=True)
    if parent_fd is None:
        return
    try:
        try:
            st = os.lstat(path.name, dir_fd=parent_fd)
        except FileNotFoundError:
            return
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                raise ValueError(f'{label} must be an ordinary file.') from None
            raise
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise ValueError(f'{label} must be an ordinary file.')
    finally:
        os.close(parent_fd)


def _open_ordinary_file(path: Path, flags: int, label: str, *, mode: int = 0o600) -> int:
    """Open an ordinary regular file bound to its verified no-symlink parent directory."""
    parent_fd = _open_ordinary_dir_fd(path.parent, label, allow_missing_tail=False)
    try:
        try:
            st = os.lstat(path.name, dir_fd=parent_fd)
        except FileNotFoundError:
            st = None
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                raise ValueError(f'{label} must be an ordinary file.') from None
            raise
        if st is not None and (stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode)):
            raise ValueError(f'{label} must be an ordinary file.')
        open_flags = flags | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
        try:
            fd = os.open(path.name, open_flags, mode, dir_fd=parent_fd)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.EISDIR, errno.ENXIO):
                raise ValueError(f'{label} must be an ordinary file.') from None
            raise
    finally:
        os.close(parent_fd)
    try:
        opened_stat = os.fstat(fd)
        if not stat.S_ISREG(opened_stat.st_mode):
            raise ValueError(f'{label} must be an ordinary file.')
    except Exception:
        os.close(fd)
        raise
    return fd


def _read_ordinary_bytes(path: Path, label: str, *, max_bytes: int | None = None) -> bytes:
    """Read an ordinary regular file without following symlinks, enforcing an optional byte cap."""
    fd = _open_ordinary_file(path, os.O_RDONLY, label)
    if max_bytes is not None:
        try:
            if os.fstat(fd).st_size > max_bytes:
                raise _ArchiveSizeExceededError(
                    f'{label} exceeds maximum supported size of {max_bytes:,} bytes.'
                )
        except Exception:
            os.close(fd)
            raise
    with os.fdopen(fd, 'rb') as stream:
        if max_bytes is None:
            return stream.read()
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = stream.read(_READ_CHUNK_BYTES)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise _ArchiveSizeExceededError(
                    f'{label} exceeds maximum supported size of {max_bytes:,} bytes.'
                )
            chunks.append(chunk)
        return b''.join(chunks)


def _read_optional_ordinary_bytes(path: Path, label: str) -> tuple[bool, bytes | None]:
    """Read an optional ordinary regular file; return ``(False, None)`` only if missing."""
    try:
        return True, _read_ordinary_bytes(path, label)
    except FileNotFoundError:
        return False, None


def _fsync_dir(path: Path) -> None:
    """Flush directory entry changes (mkdir, rename, unlink) to stable storage."""
    dir_fd = _open_ordinary_dir_fd(path, 'Directory path', allow_missing_tail=False)
    assert dir_fd is not None
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _fsync_ordinary_file(path: Path, label: str) -> None:
    """Flush an existing ordinary regular file to stable storage without modifying it."""
    fd = _open_ordinary_file(path, os.O_RDONLY, label)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _is_darwin_root_alias(path: Path) -> bool:
    """Return True for sanctioned macOS root firmlink/symlink aliases (``/var``, ``/tmp``, ``/etc``)."""
    return (
        sys.platform == 'darwin'
        and len(path.parts) == 2
        and path.parts[0] == '/'
        and path.parts[1] in _DARWIN_ROOT_SYMLINKS
    )


def _same_mount_ancestors(base_dir: Path) -> list[Path]:
    """Return ``base_dir`` followed by every same-mount ancestor directory up to mount/root boundary."""
    base_dir = base_dir.absolute()
    ancestors: list[Path] = [base_dir]
    base_st = _lstat_optional(base_dir)
    base_dev = base_st.st_dev if base_st is not None else None
    cursor = base_dir.parent
    seen: set[Path] = {base_dir}
    depth = 0
    while cursor not in seen:
        seen.add(cursor)
        cur_st = _lstat_optional(cursor)
        if (
            depth > 0
            and not _is_darwin_root_alias(cursor)
            and base_dev is not None
            and cur_st is not None
            and cur_st.st_dev != base_dev
        ):
            break
        ancestors.append(cursor)
        if cursor == cursor.parent:
            break
        cursor = cursor.parent
        depth += 1
    return ancestors


def _dir_entries(paths: Sequence[Path]) -> list[list[int | str]] | None:
    """Return ``[[st_dev, st_ino, name_hex], ...]`` via ``os.lstat`` only, or ``None`` if any is missing."""
    entries: list[list[int | str]] = []
    for path in paths:
        abs_path = path.absolute()
        st = _lstat_optional(abs_path)
        if st is None:
            return None
        entries.append([st.st_dev, st.st_ino, os.fsencode(abs_path.name).hex()])
    return entries


def _fingerprint_entries(entries: Sequence[list[int | str]]) -> str:
    """Return the SHA-256 fingerprint for validated ``_dir_entries`` records."""
    return hashlib.sha256(canonical_json(list(entries)).encode('utf-8')).hexdigest()


def _dir_fingerprint(paths: Sequence[Path]) -> str | None:
    """Return a destination-bound SHA-256 fingerprint for ``paths``, or ``None`` if any is missing."""
    entries = _dir_entries(paths)
    if entries is None:
        return None
    return _fingerprint_entries(entries)


def _dir_dev_ino(path: Path) -> tuple[int, int] | None:
    """Return ``(st_dev, st_ino)`` for ``path``, or ``None`` if missing."""
    st = _lstat_optional(path.absolute())
    if st is None:
        return None
    return (st.st_dev, st.st_ino)


def _pending_setup_boundary(base_dir: Path) -> tuple[list[Path], Path | None]:
    """Return missing directories below ``first_existing`` before ``mkdir(parents=True)`` runs."""
    cursor = base_dir.absolute()
    missing_dirs: list[Path] = []
    seen: set[Path] = set()
    while cursor not in seen and _lstat_optional(cursor) is None:
        seen.add(cursor)
        missing_dirs.append(cursor)
        if cursor == cursor.parent:
            return missing_dirs, None
        cursor = cursor.parent
    if not missing_dirs or _lstat_optional(cursor) is None:
        return [], None
    return missing_dirs, cursor


_HEX_DIGITS = frozenset('0123456789abcdef')


def _validate_ancestor_entries(raw: Any, expected_fp: str) -> list[list[int | str]] | None:
    """Return validated ``[[st_dev, st_ino, name_hex], ...]`` matching ``expected_fp``, or ``None``."""
    if not isinstance(raw, list) or not raw:
        return None
    validated: list[list[int | str]] = []
    for item in raw:
        if (
            not isinstance(item, list)
            or len(item) != 3
            or type(item[0]) is not int
            or type(item[1]) is not int
            or not isinstance(item[2], str)
            or len(item[2]) % 2 != 0
            or not all(ch in _HEX_DIGITS for ch in item[2])
        ):
            return None
        validated.append([item[0], item[1], item[2]])
    if _fingerprint_entries(validated) != expected_fp:
        return None
    return validated


def _read_ordinary_marker_bytes(
    directory: Path,
    filename: str,
    label: str = 'Work-record directory',
) -> tuple[Literal['present', 'oversized', 'missing'], bytes | None]:
    """Read an ordinary bounded setup marker file bound to ``directory`` without following symlinks."""
    dir_fd = _open_ordinary_dir_fd(directory, label, allow_missing_tail=True)
    if dir_fd is None:
        return 'missing', None
    try:
        try:
            st = os.lstat(filename, dir_fd=dir_fd)
        except FileNotFoundError:
            return 'missing', None
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise ValueError('Work-record setup marker must be an ordinary file.')
        if st.st_size > _MAX_READY_MARKER_BYTES:
            return 'oversized', None
        open_flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
        try:
            marker_fd = os.open(filename, open_flags, dir_fd=dir_fd)
        except FileNotFoundError:
            return 'missing', None
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.EISDIR, errno.ENXIO):
                raise ValueError('Work-record setup marker must be an ordinary file.') from None
            raise
        try:
            opened_st = os.fstat(marker_fd)
            if not stat.S_ISREG(opened_st.st_mode):
                raise ValueError('Work-record setup marker must be an ordinary file.')
            if opened_st.st_size > _MAX_READY_MARKER_BYTES:
                return 'oversized', None
            with os.fdopen(marker_fd, 'rb') as stream:
                marker_fd = -1
                raw_bytes = stream.read(_MAX_READY_MARKER_BYTES + 1)
        finally:
            if marker_fd >= 0:
                os.close(marker_fd)
    finally:
        os.close(dir_fd)
    if len(raw_bytes) > _MAX_READY_MARKER_BYTES:
        return 'oversized', None
    return 'present', raw_bytes


def _read_ready_marker(
    directory: Path,
    expected_fingerprint: str | None,
    label: str = 'Work-record directory',
) -> tuple[Literal['valid', 'stale', 'missing'], list[list[int | str]] | None]:
    """Inspect ``directory/.dir-ready``, returning state and any validated prior ancestor chain."""
    status, raw_bytes = _read_ordinary_marker_bytes(directory, DIR_READY_FILENAME, label)
    if status == 'missing':
        return 'missing', None
    if status == 'oversized' or raw_bytes is None:
        return 'stale', None
    try:
        parsed = json.loads(raw_bytes.decode('utf-8'))
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError):
        return 'stale', None
    if (
        not isinstance(parsed, dict)
        or type(parsed.get('schema_version')) is not int
        or parsed.get('schema_version') != SCHEMA_VERSION
        or not isinstance(parsed.get('fingerprint'), str)
    ):
        return 'stale', None
    marker_fp = parsed['fingerprint']
    prior_ancestors = _validate_ancestor_entries(parsed.get('ancestors'), marker_fp)
    if expected_fingerprint is not None and marker_fp == expected_fingerprint:
        return 'valid', prior_ancestors
    return 'stale', prior_ancestors


def _ready_marker_state(
    directory: Path,
    expected_fingerprint: str | None,
    label: str = 'Work-record directory',
) -> Literal['valid', 'stale', 'missing']:
    """Inspect ``directory/.dir-ready`` and validate it against live destination entries."""
    return _read_ready_marker(directory, expected_fingerprint, label)[0]


def _write_ordinary_marker_json(directory: Path, filename: str, payload_obj: dict[str, Any]) -> None:
    """Atomically write an ordinary ``0o600`` JSON marker file inside ``directory``."""
    marker_path = directory / filename
    _assert_ordinary_file(marker_path, 'Work-record setup marker')
    payload = (canonical_json(payload_obj) + '\n').encode('utf-8')
    fd, temp_name = tempfile.mkstemp(prefix='.' + filename + '.', dir=directory)
    temp_removed = False
    try:
        with os.fdopen(fd, 'wb') as stream:
            fd = -1
            os.fchmod(stream.fileno(), 0o600)
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, marker_path)
        temp_removed = True
        _fsync_dir(directory)
    finally:
        if fd >= 0:
            os.close(fd)
        if not temp_removed:
            try:
                os.unlink(temp_name)
            except FileNotFoundError:
                pass


def _write_ready_marker(
    directory: Path,
    fingerprint: str,
    *,
    ancestors: Sequence[list[int | str]] | None = None,
) -> None:
    """Atomically record that ``directory`` and its parent/ancestor entries are durably synced."""
    payload_obj: dict[str, Any] = {'schema_version': SCHEMA_VERSION, 'fingerprint': fingerprint}
    if ancestors is not None:
        payload_obj['ancestors'] = list(ancestors)
    _write_ordinary_marker_json(directory, DIR_READY_FILENAME, payload_obj)


def _relocation_lca_index(
    prior_ancestors: Sequence[list[int | str]],
    current_entries: Sequence[list[int | str]],
) -> int | None:
    """Return the index in ``current_entries`` of the lowest common ancestor above the highest move/rename."""
    common_tail = 0
    max_common = min(len(prior_ancestors), len(current_entries))
    while common_tail < max_common and prior_ancestors[-1 - common_tail] == current_entries[-1 - common_tail]:
        common_tail += 1
    if 0 < common_tail < len(current_entries):
        return len(current_entries) - common_tail
    return None


def _sync_readable_ancestors(ancestors: Sequence[Path]) -> None:
    """Sync same-mount ancestors upward, stopping cleanly only on unrelated search-only EACCES."""
    for directory in ancestors:
        try:
            _fsync_dir(directory)
        except OSError as exc:
            if exc.errno == errno.EACCES:
                break
            raise


def _child_expected_parent_entries(
    parent_dir: Path,
    parent_entries: list[list[int | str]],
    child_dev: int,
) -> list[list[int | str]]:
    """Return the ancestor entries expected for ``_same_mount_ancestors(child)[1:]``."""
    if (
        len(parent_entries) >= 2
        and not _is_darwin_root_alias(parent_dir.absolute().parent)
        and parent_entries[1][0] != child_dev
    ):
        return parent_entries[:1]
    return parent_entries


def _sync_replaced_parent_ancestors(
    live_ancestors: Sequence[Path],
    expected_entries: Sequence[list[int | str]] | None,
    live_entries: Sequence[list[int | str]],
) -> None:
    """Sync parent entries covering a replaced directory up through its LCA (or fallback chain)."""
    lca_idx = _relocation_lca_index(expected_entries, live_entries) if expected_entries is not None else None
    if lca_idx is not None:
        for ancestor in live_ancestors[1 : lca_idx + 1]:
            _fsync_dir(ancestor)
        return
    if len(live_ancestors) > 1:
        _fsync_dir(live_ancestors[1])
    _sync_readable_ancestors(live_ancestors[2:])


def _open_verified_parent_fd(
    parent_dir: Path,
    expected_parent_entries: list[list[int | str]] | None,
) -> tuple[int, list[list[int | str]]]:
    """Open ``parent_dir`` O_RDONLY and confirm its durable ancestry; re-sync if replaced."""
    expected = expected_parent_entries
    abs_parent = parent_dir.absolute()
    for attempt in range(_DIR_STABILITY_RETRIES):
        parent_fd = _open_ordinary_dir_fd(
            parent_dir,
            'Work-record parent directory',
            allow_missing_tail=False,
        )
        assert parent_fd is not None
        try:
            parent_st = os.fstat(parent_fd)
            live_ancestors = _same_mount_ancestors(parent_dir)
            live_entries = _dir_entries(live_ancestors)
            if live_entries is None:
                fd_matches_live = False
            elif _is_darwin_root_alias(abs_parent):
                abs_parent_st = _lstat_optional(abs_parent)
                if abs_parent_st is not None and stat.S_ISLNK(abs_parent_st.st_mode):
                    expected_target = f'private/{abs_parent.parts[1]}'
                    try:
                        link_target = os.readlink(abs_parent)
                    except OSError:
                        link_target = ''
                    if link_target != expected_target:
                        raise ValueError('Work-record parent directory must not be a symlink.')
                    alias_target_st = _lstat_optional(Path('/private') / abs_parent.parts[1])
                    fd_matches_live = alias_target_st is not None and (
                        parent_st.st_dev,
                        parent_st.st_ino,
                    ) == (alias_target_st.st_dev, alias_target_st.st_ino)
                else:
                    fd_matches_live = (parent_st.st_dev, parent_st.st_ino) == (
                        live_entries[0][0],
                        live_entries[0][1],
                    )
            else:
                fd_matches_live = (parent_st.st_dev, parent_st.st_ino) == (
                    live_entries[0][0],
                    live_entries[0][1],
                )
        except BaseException:
            os.close(parent_fd)
            raise
        if live_entries is None:
            os.close(parent_fd)
            raise FileNotFoundError(
                errno.ENOENT,
                'Work-record parent directory disappeared during setup.',
                str(parent_dir),
            )
        if expected is not None and fd_matches_live and live_entries == expected:
            return parent_fd, live_entries
        os.close(parent_fd)
        if attempt + 1 == _DIR_STABILITY_RETRIES:
            break
        _sync_replaced_parent_ancestors(live_ancestors, expected, live_entries)
        expected = live_entries
    raise OSError(
        errno.EAGAIN,
        'Work-record parent directory changed repeatedly during durable setup.',
    )


def _read_setup_pending(directory: Path) -> tuple[tuple[int, int], list[list[int | str]]] | None:
    """Read any pending fresh-setup ``(sync_root, ancestors)`` recorded in ``directory``."""
    status, raw_bytes = _read_ordinary_marker_bytes(
        directory, DIR_SETUP_PENDING_FILENAME, 'Work-record store directory'
    )
    if status != 'present' or raw_bytes is None:
        return None
    try:
        parsed = json.loads(raw_bytes.decode('utf-8'))
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError):
        return None
    if (
        isinstance(parsed, dict)
        and type(parsed.get('schema_version')) is int
        and parsed.get('schema_version') == SCHEMA_VERSION
    ):
        sync_root = parsed.get('sync_root')
        marker_fp = parsed.get('fingerprint')
        if (
            isinstance(sync_root, list)
            and len(sync_root) == 2
            and type(sync_root[0]) is int
            and type(sync_root[1]) is int
            and isinstance(marker_fp, str)
        ):
            validated_ancestors = _validate_ancestor_entries(parsed.get('ancestors'), marker_fp)
            if validated_ancestors is not None:
                return ((sync_root[0], sync_root[1]), validated_ancestors)
    return None


def _write_setup_pending(directory: Path, first_existing: Path) -> tuple[tuple[int, int], list[list[int | str]]] | None:
    """Persist the pre-existing parent boundary and full ancestry across interrupted setup retries."""
    dev_ino = _dir_dev_ino(first_existing)
    if dev_ino is None:
        return None
    entries = _dir_entries(_same_mount_ancestors(directory))
    if entries is None:
        return None
    fingerprint = _fingerprint_entries(entries)
    _write_ordinary_marker_json(
        directory,
        DIR_SETUP_PENDING_FILENAME,
        {
            'schema_version': SCHEMA_VERSION,
            'sync_root': [dev_ino[0], dev_ino[1]],
            'fingerprint': fingerprint,
            'ancestors': entries,
        },
    )
    return (dev_ino, entries)


def _clear_setup_pending(directory: Path) -> None:
    """Remove ``.dir-setup-pending`` after ``.dir-ready`` is durable, syncing ``directory`` if removed."""
    dir_fd = _open_ordinary_dir_fd(directory, 'Work-record store directory', allow_missing_tail=True)
    if dir_fd is None:
        return
    removed = False
    try:
        try:
            st = os.lstat(DIR_SETUP_PENDING_FILENAME, dir_fd=dir_fd)
        except FileNotFoundError:
            return
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise ValueError('Work-record setup marker must be an ordinary file.')
        try:
            os.unlink(DIR_SETUP_PENDING_FILENAME, dir_fd=dir_fd)
            removed = True
        except FileNotFoundError:
            return
    finally:
        os.close(dir_fd)
    if removed:
        _fsync_dir(directory)


def _has_record_commit_evidence_fd(dir_fd: int) -> bool:
    """Return True iff open directory ``dir_fd`` holds ordinary commit-protocol files."""
    for filename in _COMMIT_EVIDENCE_FILENAMES:
        try:
            st = os.lstat(filename, dir_fd=dir_fd)
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            continue
        return True
    return False


def _has_record_commit_evidence(record_dir: Path) -> bool:
    """Return True iff ``record_dir`` contains ordinary commit-protocol files from a completed setup."""
    dir_fd = _open_ordinary_dir_fd(record_dir, 'Work-record directory', allow_missing_tail=True)
    if dir_fd is None:
        return False
    try:
        return _has_record_commit_evidence_fd(dir_fd)
    finally:
        os.close(dir_fd)


def _has_pre_upgrade_committed_record(base_dir: Path) -> bool:
    """Return True iff ``base_dir`` holds at least one pre-upgrade record with commit-protocol files."""
    dir_fd = _open_ordinary_dir_fd(base_dir, 'Work-record store directory', allow_missing_tail=True)
    if dir_fd is None:
        return False
    open_flags = os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0) | getattr(os, 'O_NOFOLLOW', 0)
    try:
        with os.scandir(dir_fd) as entries:
            child_names = [
                entry.name
                for entry in entries
                if not entry.name.startswith(('.', '_'))
                and not entry.is_symlink()
                and entry.is_dir(follow_symlinks=False)
            ]
        for name in child_names:
            try:
                child_fd = os.open(name, open_flags, dir_fd=dir_fd)
            except OSError:
                continue
            try:
                if stat.S_ISDIR(os.fstat(child_fd).st_mode) and _has_record_commit_evidence_fd(child_fd):
                    return True
            finally:
                os.close(child_fd)
        return False
    finally:
        os.close(dir_fd)


def _has_record_files(record_dir: Path) -> bool:
    return any(_lstat_optional(record_dir / name) is not None for name in _DELETABLE_RECORD_FILENAMES)
def _cleanup_stale_staging_dirs(conv_root: Path) -> None:
    """Remove abandoned hidden staging directories left by an interrupted conversation import."""
    dir_fd = _open_ordinary_dir_fd(conv_root, 'Conversation archive directory', allow_missing_tail=False)
    assert dir_fd is not None
    try:
        with os.scandir(dir_fd) as entries:
            stale_names = [
                entry.name
                for entry in entries
                if entry.name.startswith(_STAGING_PREFIX)
                and not entry.is_symlink()
                and entry.is_dir(follow_symlinks=False)
            ]
    finally:
        os.close(dir_fd)
    removed = False
    for name in stale_names:
        shutil.rmtree(conv_root / name)
        removed = True
    if removed:
        _fsync_dir(conv_root)


def _atomic_write_json(
    path: Path,
    payload: dict[str, Any],
    *,
    on_replaced: Callable[[], None] | None = None,
) -> None:
    _assert_ordinary_dir(path.parent, 'Work-record directory')
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix='.' + path.name + '.', dir=path.parent)
    temp_removed = False
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            fd = -1
            json.dump(payload, stream, ensure_ascii=False, indent=2, sort_keys=True)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, path)
        temp_removed = True
        if on_replaced is not None:
            on_replaced()
        _fsync_dir(path.parent)
    finally:
        if fd >= 0:
            os.close(fd)
        if not temp_removed:
            try:
                os.unlink(temp_name)
            except FileNotFoundError:
                pass


def _sanitize_single_line(value: str, maximum: int) -> str:
    safe = value.encode('utf-8', errors='replace').decode('utf-8')
    cleaned = ''.join(ch if ord(ch) >= 32 and ord(ch) != 127 else ' ' for ch in safe)
    return ' '.join(cleaned.split())[:maximum]


def _normalize_record_ids(record_ids: Sequence[str]) -> list[str]:
    if isinstance(record_ids, (str, bytes)):
        raise ValueError('Provide a list of one or more project/record identifiers.')
    unique: list[str] = []
    seen: set[str] = set()
    for raw in record_ids:
        cleaned = validate_identifier(raw, 'record')
        if cleaned not in seen:
            seen.add(cleaned)
            unique.append(cleaned)
    if not unique:
        raise ValueError('Provide at least one project/record identifier.')
    return unique


def _record_lock_sort_key(record_id: str) -> tuple[str, str]:
    """Return a global lock order key that matches case-variant aliases on case-insensitive volumes."""
    return (record_id.casefold(), record_id)


def _resume_cli_hint(
    action_label: str,
    conv_id: str,
    target_ids: Sequence[str],
    *,
    note: str = '',
    reason: str = '',
    actor: Actor | None = None,
    cli_root: Path | str | None = None,
) -> str:
    parts = ['library']
    if cli_root is not None:
        root_str = str(cli_root)
        if root_str:
            parts.append(f'--root={shlex.quote(root_str)}')
    parts.extend([
        'work-record',
        f'{action_label}-conversation',
        '--conversation',
        conv_id,
    ])
    for rid in target_ids:
        parts.extend(['--project', rid])
    if action_label == 'link' and note:
        parts.append(f'--note={shlex.quote(note)}')
    elif action_label == 'unlink' and reason:
        parts.append(f'--reason={shlex.quote(reason)}')
    if actor is not None:
        if actor.kind == 'agent':
            parts.extend(['--actor-kind', 'agent', f'--actor-name={shlex.quote(actor.name)}'])
            if actor.id:
                parts.append(f'--actor-id={shlex.quote(actor.id)}')
        else:
            if actor.name and actor.name != 'Author':
                parts.append(f'--actor-name={shlex.quote(actor.name)}')
            if actor.id and actor.id != 'author':
                parts.append(f'--actor-id={shlex.quote(actor.id)}')
    parts.append('--resume')
    return f"CLI: {' '.join(parts)}"


def _is_case_insensitive_volume(path: Path) -> bool:
    """Detect read-only whether the filesystem hosting ``path`` folds case on the same mount."""
    cursor = path
    while _lstat_optional(cursor) is None and cursor != cursor.parent:
        cursor = cursor.parent
    while cursor != cursor.parent:
        cur_st = _lstat_optional(cursor)
        parent_st = _lstat_optional(cursor.parent)
        if cur_st is None or parent_st is None or cur_st.st_dev != parent_st.st_dev:
            return False
        swapped = cursor.name.swapcase()
        if swapped != cursor.name:
            alt_st = _lstat_optional(cursor.parent / swapped)
            return alt_st is not None and alt_st.st_dev == cur_st.st_dev and alt_st.st_ino == cur_st.st_ino
        cursor = cursor.parent
    return False


class WorkRecordStore:
    """Reusable append-only store for hash-chained project work records."""

    def __init__(self, base_dir: Path | str, *, cli_root: Path | str | None = None):
        self.base_dir = Path(base_dir)
        self.cli_root = Path(cli_root) if cli_root is not None else None

    def _record_dir(self, record_id: str) -> Path:
        cleaned = validate_identifier(record_id, 'record')
        _assert_ordinary_dir(self.base_dir, 'Work-record store directory')
        record_dir = self.base_dir / cleaned
        _assert_ordinary_dir(record_dir, 'Work-record directory')
        if self.base_dir.exists():
            resolved_base = self.base_dir.resolve()
            resolved_child = (resolved_base / cleaned).resolve()
            if resolved_child.parent != resolved_base:
                raise ValueError('Invalid record identifier path.')
        return record_dir

    def _sync_store_boundary(
        self,
        ancestors: Sequence[Path],
        entries: Sequence[list[int | str]],
        *,
        pending_setup: tuple[tuple[int, int], list[list[int | str]]] | None,
        prior_ancestors: Sequence[list[int | str]] | None,
    ) -> None:
        """Sync only the directory entries created or relocated, without failing on unrelated 0111 ancestors."""
        # 1. Fresh or interrupted setup with validated .dir-setup-pending boundary and ancestry:
        #    - Unchanged location: sync strictly up through sync_root (never opening ancestors above it).
        #    - Relocated while pending: sync strictly up through max(sync_root, destination LCA).
        #    - Cross-mount relocation while pending: sync base_dir, base_dir.parent, and sync_root (if
        #      still present) strictly, then walk higher ancestors stopping cleanly on search-only EACCES.
        if pending_setup is not None:
            pending_root, pending_ancestors = pending_setup
            sync_root_idx: int | None = None
            for idx, entry in enumerate(entries):
                if (entry[0], entry[1]) == pending_root:
                    sync_root_idx = idx
                    break
            if pending_ancestors == entries:
                if sync_root_idx is not None:
                    for directory in ancestors[: sync_root_idx + 1]:
                        _fsync_dir(directory)
                    return
            else:
                lca_idx = _relocation_lca_index(pending_ancestors, entries)
                if lca_idx is not None:
                    stop_idx = max(sync_root_idx, lca_idx) if sync_root_idx is not None else lca_idx
                    for directory in ancestors[: stop_idx + 1]:
                        _fsync_dir(directory)
                    return
                strict_end = max(2, (sync_root_idx + 1) if sync_root_idx is not None else 2)
                for directory in ancestors[:strict_end]:
                    _fsync_dir(directory)
                for directory in ancestors[strict_end:]:
                    try:
                        _fsync_dir(directory)
                    except OSError as exc:
                        if exc.errno == errno.EACCES:
                            break
                        raise
                return

        # 2. Relocated or copied store with a verified prior ancestor chain:
        #    find the lowest common ancestor immediately above the highest differing entry,
        #    sync strictly up through that LCA, and never open unrelated ancestors above it.
        if prior_ancestors is not None:
            lca_idx = _relocation_lca_index(prior_ancestors, entries)
            if lca_idx is not None:
                for directory in ancestors[: lca_idx + 1]:
                    _fsync_dir(directory)
                return

        # 3. Fallback (corrupt/unparseable .dir-ready, pre-existing empty base_dir without
        #    .dir-setup-pending, or cross-mount restore with zero common ancestors):
        #    sync base_dir and base_dir.parent strictly; sync higher same-mount ancestors upward,
        #    stopping cleanly on search-only EACCES while propagating all other I/O or durability errors.
        for directory in ancestors[:2]:
            _fsync_dir(directory)
        for directory in ancestors[2:]:
            try:
                _fsync_dir(directory)
            except OSError as exc:
                if exc.errno == errno.EACCES:
                    break
                raise

    def _create_store_dirs_durably(
        self,
        missing_dirs: Sequence[Path],
        first_existing: Path | None,
    ) -> list[list[int | str]] | None:
        """Create missing store directories top-down, verifying parent durability and stability."""
        # 1. Fail closed BEFORE creating any directory if first_existing cannot be opened O_RDONLY
        #    (e.g. a 0311 write+search-only or symlinked creation parent).
        # 2. Sync readable same-mount ancestors strictly above first_existing (breaking cleanly only on
        #    unrelated 0111 EACCES while propagating EIO/EROFS/EPERM) and verify first_existing and its
        #    ancestry remained unchanged across the sync before descending.
        expected_parent_entries: list[list[int | str]] | None = None
        if first_existing is not None:
            check_fd = _open_ordinary_dir_fd(
                first_existing,
                'Work-record parent directory',
                allow_missing_tail=False,
            )
            assert check_fd is not None
            os.close(check_fd)
            for attempt in range(_DIR_STABILITY_RETRIES):
                fe_ancestors = _same_mount_ancestors(first_existing)
                fe_before = _dir_entries(fe_ancestors)
                if fe_before is None:
                    raise FileNotFoundError(
                        errno.ENOENT,
                        'Work-record parent directory disappeared during setup.',
                        str(first_existing),
                    )
                _sync_readable_ancestors(fe_ancestors[1:])
                fe_after = _dir_entries(_same_mount_ancestors(first_existing))
                if fe_after == fe_before:
                    expected_parent_entries = fe_after
                    break
                if attempt + 1 == _DIR_STABILITY_RETRIES:
                    raise OSError(
                        errno.EAGAIN,
                        'Work-record parent directory changed repeatedly during durable setup.',
                    )

        # 3. Create every intermediate directory strictly above self.base_dir top-down using a verified
        #    O_RDONLY parent dir_fd matching the durable ancestry (re-syncing if a parent was replaced),
        #    immediately fsync that parent, and confirm the live step ancestry before descending.
        for step_dir in reversed(missing_dirs[1:]):
            parent_fd, expected_parent_entries = _open_verified_parent_fd(
                step_dir.parent,
                expected_parent_entries,
            )
            created_by_us = False
            try:
                try:
                    os.mkdir(step_dir.name, dir_fd=parent_fd)
                    created_by_us = True
                except FileExistsError:
                    pass
                if not created_by_us:
                    _assert_ordinary_dir(step_dir, 'Work-record parent directory')
                step_st = os.lstat(step_dir.name, dir_fd=parent_fd)
                if stat.S_ISLNK(step_st.st_mode) or not stat.S_ISDIR(step_st.st_mode):
                    raise ValueError('Work-record parent directory must be an ordinary directory.')
                try:
                    _fsync_dir(step_dir.parent)
                except BaseException:
                    if created_by_us:
                        try:
                            os.rmdir(step_dir.name, dir_fd=parent_fd)
                        except OSError:
                            pass
                    raise
            finally:
                os.close(parent_fd)

            expected_step_entries: list[list[int | str]] = [
                [step_st.st_dev, step_st.st_ino, os.fsencode(step_dir.name).hex()],
                *_child_expected_parent_entries(step_dir.parent, expected_parent_entries, step_st.st_dev),
            ]
            verified_step_entries: list[list[int | str]] | None = None
            for attempt in range(_DIR_STABILITY_RETRIES):
                step_ancestors = _same_mount_ancestors(step_dir)
                step_entries = _dir_entries(step_ancestors)
                if step_entries is None:
                    raise FileNotFoundError(
                        errno.ENOENT,
                        'Work-record parent directory disappeared during setup.',
                        str(step_dir),
                    )
                if step_entries == expected_step_entries:
                    verified_step_entries = step_entries
                    break
                if attempt + 1 == _DIR_STABILITY_RETRIES:
                    break
                _sync_replaced_parent_ancestors(
                    step_ancestors,
                    expected_step_entries,
                    step_entries,
                )
                expected_step_entries = step_entries
            if verified_step_entries is None:
                raise OSError(
                    errno.EAGAIN,
                    'Work-record parent directory changed repeatedly during durable setup.',
                )
            expected_parent_entries = verified_step_entries

        # 4. Finally create self.base_dir itself under a verified O_RDONLY parent dir_fd (again failing
        #    closed before mkdir on a 0311 or symlinked direct parent, and re-syncing if replaced).
        base_abs = missing_dirs[0]
        base_parent_fd, synced_parent_entries = _open_verified_parent_fd(
            base_abs.parent,
            expected_parent_entries,
        )
        try:
            try:
                os.mkdir(base_abs.name, dir_fd=base_parent_fd)
            except FileExistsError:
                pass
            base_st = os.lstat(base_abs.name, dir_fd=base_parent_fd)
            if stat.S_ISLNK(base_st.st_mode) or not stat.S_ISDIR(base_st.st_mode):
                raise ValueError('Work-record store directory must be an ordinary directory.')
        finally:
            os.close(base_parent_fd)
        _assert_ordinary_dir(self.base_dir, 'Work-record store directory')
        return _child_expected_parent_entries(base_abs.parent, synced_parent_entries, base_st.st_dev)

    def _sync_child_dir_ready(self, directory: Path, label: str) -> None:
        """Sync ``directory.parent`` for ``directory`` and publish ``.dir-ready`` only if stable."""
        for _ in range(_DIR_STABILITY_RETRIES):
            _assert_ordinary_dir(directory, label)
            before_fp = _dir_fingerprint((directory, directory.parent))
            if before_fp is None:
                raise FileNotFoundError(
                    errno.ENOENT,
                    f'{label} disappeared during setup.',
                    str(directory),
                )
            _fsync_dir(directory.parent)
            after_sync_fp = _dir_fingerprint((directory, directory.parent))
            if after_sync_fp != before_fp:
                continue
            _write_ready_marker(directory, before_fp)
            after_marker_fp = _dir_fingerprint((directory, directory.parent))
            if after_marker_fp == before_fp:
                return
        raise OSError(
            errno.EAGAIN,
            f'{label} changed repeatedly during durable setup.',
        )

    def _ensure_store_ready(self, *, allow_pre_upgrade: bool = True) -> None:
        """Ensure ``self.base_dir`` and any created or relocated ancestors are durably synced."""
        _assert_ordinary_dir(self.base_dir, 'Work-record store directory')
        current_ancestors = _same_mount_ancestors(self.base_dir)
        current_entries = _dir_entries(current_ancestors)
        expected_fp = _fingerprint_entries(current_entries) if current_entries is not None else None
        state, prior_ancestors = _read_ready_marker(self.base_dir, expected_fp, 'Work-record store directory')
        if state == 'valid':
            return
        if allow_pre_upgrade and state == 'missing' and _has_pre_upgrade_committed_record(self.base_dir):
            return

        missing_dirs, first_existing = _pending_setup_boundary(self.base_dir)
        existing_pending: tuple[tuple[int, int], list[list[int | str]]] | None = None
        synced_parent_entries: list[list[int | str]] | None = None
        if missing_dirs:
            synced_parent_entries = self._create_store_dirs_durably(missing_dirs, first_existing)
            post_mkdir_ancestors = _same_mount_ancestors(self.base_dir)
            post_mkdir_entries = _dir_entries(post_mkdir_ancestors)
            if post_mkdir_entries is None:
                raise FileNotFoundError(
                    errno.ENOENT,
                    'Work-record store directory disappeared during setup.',
                    str(self.base_dir),
                )
            if synced_parent_entries is not None and post_mkdir_entries[1:] == synced_parent_entries:
                existing_pending = _write_setup_pending(self.base_dir, self.base_dir.absolute().parent)
            elif synced_parent_entries is not None:
                parent_lca = _relocation_lca_index(synced_parent_entries, post_mkdir_entries[1:])
                if parent_lca is not None:
                    existing_pending = _write_setup_pending(
                        self.base_dir,
                        post_mkdir_ancestors[parent_lca + 1],
                    )
            if existing_pending is not None and existing_pending[1] != post_mkdir_entries:
                _clear_setup_pending(self.base_dir)
                existing_pending = None
        else:
            existing_pending = _read_setup_pending(self.base_dir)
            _assert_ordinary_dir(self.base_dir, 'Work-record store directory')

        prior_synced_entries: list[list[int | str]] | None = None
        published_entries: list[list[int | str]] | None = None
        for _ in range(_DIR_STABILITY_RETRIES):
            _assert_ordinary_dir(self.base_dir, 'Work-record store directory')
            ancestors = _same_mount_ancestors(self.base_dir)
            entries = _dir_entries(ancestors)
            if entries is None:
                raise FileNotFoundError(
                    errno.ENOENT,
                    'Work-record store directory disappeared during setup.',
                    str(self.base_dir),
                )
            if prior_synced_entries is not None:
                self._sync_store_boundary(
                    ancestors,
                    entries,
                    pending_setup=None,
                    prior_ancestors=prior_synced_entries,
                )
            elif synced_parent_entries is not None and entries[1:] != synced_parent_entries:
                parent_lca = _relocation_lca_index(synced_parent_entries, entries[1:])
                if parent_lca is not None:
                    for directory in ancestors[: parent_lca + 2]:
                        _fsync_dir(directory)
                else:
                    self._sync_store_boundary(
                        ancestors,
                        entries,
                        pending_setup=None,
                        prior_ancestors=None,
                    )
            else:
                self._sync_store_boundary(
                    ancestors,
                    entries,
                    pending_setup=existing_pending if state == 'missing' else None,
                    prior_ancestors=prior_ancestors if state == 'stale' else None,
                )

            post_entries = _dir_entries(_same_mount_ancestors(self.base_dir))
            if post_entries != entries:
                prior_synced_entries = entries
                continue

            fingerprint = _fingerprint_entries(entries)
            _write_ready_marker(self.base_dir, fingerprint, ancestors=entries)
            after_marker_entries = _dir_entries(_same_mount_ancestors(self.base_dir))
            if after_marker_entries != entries:
                prior_synced_entries = entries
                continue
            published_entries = entries
            break
        if published_entries is None:
            raise OSError(
                errno.EAGAIN,
                'Work-record directory tree changed repeatedly during durable setup.',
            )
        _clear_setup_pending(self.base_dir)

    def _fsync_archive_dirs(self, conv_root: Path) -> None:
        """Flush archive root (and any incomplete or relocated store setup) to stable storage."""
        self._ensure_store_ready(allow_pre_upgrade=False)
        conv_fp = _dir_fingerprint((conv_root, conv_root.parent))
        if _ready_marker_state(conv_root, conv_fp, 'Conversation archive directory') != 'valid':
            self._sync_child_dir_ready(conv_root, 'Conversation archive directory')
        _fsync_dir(conv_root)

    def _conversations_root(self) -> Path:
        _assert_ordinary_dir(self.base_dir, 'Work-record store directory')
        conv_root = self.base_dir / CONVERSATIONS_DIRNAME
        _assert_ordinary_dir(conv_root, 'Conversation archive directory')
        if self.base_dir.exists():
            resolved_base = self.base_dir.resolve()
            resolved_root = (resolved_base / CONVERSATIONS_DIRNAME).resolve()
            if resolved_root.parent != resolved_base:
                raise ValueError('Invalid conversation archive directory path.')
        return conv_root

    def _conversation_dir(self, conversation_id: str) -> Path:
        cleaned = validate_conversation_id(conversation_id)
        conv_root = self._conversations_root()
        conv_dir = conv_root / cleaned
        _assert_ordinary_dir(conv_dir, 'Archived conversation directory')
        if conv_root.exists():
            resolved_root = conv_root.resolve()
            resolved_child = (resolved_root / cleaned).resolve()
            if resolved_child.parent != resolved_root:
                raise ValueError('Invalid conversation archive path.')
        return conv_dir

    def _assert_distinct_record_dirs(self, target_ids: list[str], record_dirs: dict[str, Path]) -> None:
        """Reject target sets where distinct record IDs resolve to the same directory."""
        if len(target_ids) < 2:
            return
        seen_inodes: dict[tuple[int, int], str] = {}
        for rid in target_ids:
            st = _lstat_optional(record_dirs[rid])
            if st is None:
                continue
            key = (st.st_dev, st.st_ino)
            if key in seen_inodes:
                raise ValueError(
                    f'Work-record targets {seen_inodes[key]!r} and {rid!r} resolve to the same record directory.'
                )
            seen_inodes[key] = rid
        casefolded: dict[str, str] = {}
        case_collision: tuple[str, str] | None = None
        for rid in target_ids:
            folded = rid.casefold()
            if folded in casefolded:
                case_collision = (casefolded[folded], rid)
                break
            casefolded[folded] = rid
        if case_collision is not None and _is_case_insensitive_volume(self.base_dir):
            first_rid, second_rid = case_collision
            raise ValueError(
                f'Work-record targets {first_rid!r} and {second_rid!r} resolve to the same record directory on a case-insensitive filesystem.'
            )

    @contextlib.contextmanager
    def _write_lock(
        self,
        target_dir: Path,
        label: str = 'Work-record directory',
        *,
        held_lock_inodes: set[tuple[int, int]] | None = None,
    ) -> Iterator[None]:
        _assert_ordinary_dir(self.base_dir, 'Work-record store directory')
        _assert_ordinary_dir(target_dir, label)
        is_conv_root = target_dir.name == CONVERSATIONS_DIRNAME
        self._ensure_store_ready(allow_pre_upgrade=not is_conv_root)
        target_fp = _dir_fingerprint((target_dir, target_dir.parent))
        target_state = _ready_marker_state(target_dir, target_fp, label)
        is_legacy_record = (
            target_state == 'missing'
            and not is_conv_root
            and _has_record_commit_evidence(target_dir)
        )
        if target_state != 'valid' and not is_legacy_record:
            target_dir.mkdir(parents=True, exist_ok=True)
            _assert_ordinary_dir(target_dir, label)
            self._sync_child_dir_ready(target_dir, label)
        lock_path = target_dir / LOCK_FILENAME
        lock_fd = _open_ordinary_file(
            lock_path,
            os.O_CREAT | os.O_RDWR,
            'Work-record lock file',
            mode=0o600,
        )
        with os.fdopen(lock_fd, 'r+b') as lock_file:
            lock_key: tuple[int, int] | None = None
            if held_lock_inodes is not None:
                lock_st = os.fstat(lock_file.fileno())
                lock_key = (lock_st.st_dev, lock_st.st_ino)
                if lock_key in held_lock_inodes:
                    raise ValueError(
                        f'Multiple work-record targets resolve to the same record directory ({target_dir.name!r}).'
                    )
                held_lock_inodes.add(lock_key)
            try:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            finally:
                if held_lock_inodes is not None and lock_key is not None:
                    held_lock_inodes.discard(lock_key)

    @contextlib.contextmanager
    def _read_lock(self, target_dir: Path) -> Iterator[None]:
        lock_path = target_dir / LOCK_FILENAME
        try:
            lock_fd = _open_ordinary_file(lock_path, os.O_RDONLY, 'Work-record lock file')
        except FileNotFoundError:
            yield
            return
        with os.fdopen(lock_fd, 'rb') as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_SH)
            try:
                yield
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    def _read_conversations_synchronized(self, reader: Callable[[Path], _T]) -> _T:
        """Read ``_conversations/`` safely against concurrent first-import lock creation."""
        conv_root = self._conversations_root()
        lock_path = conv_root / LOCK_FILENAME
        for _ in range(5):
            lock_st = _lstat_optional(lock_path)
            if lock_st is not None:
                if stat.S_ISLNK(lock_st.st_mode):
                    raise ValueError('Work-record lock file must be an ordinary file.')
                with self._read_lock(conv_root):
                    return reader(conv_root)
            try:
                snapshot = reader(conv_root)
            except FileNotFoundError:
                continue
            if _lstat_optional(lock_path) is not None:
                # A writer initialized the archive lock during our unlocked snapshot; retry under LOCK_SH.
                continue
            return snapshot
        with self._read_lock(conv_root):
            return reader(conv_root)

    def _read_chain_only_synchronized(self, record_id: str, record_dir: Path) -> tuple[VerificationResult, list[WorkRecordEntry]]:
        """Read a record's hash chain safely against concurrent first-append lock creation."""
        lock_path = record_dir / LOCK_FILENAME
        for _ in range(5):
            lock_st = _lstat_optional(lock_path)
            if lock_st is not None:
                if stat.S_ISLNK(lock_st.st_mode):
                    raise ValueError('Work-record lock file must be an ordinary file.')
                with self._read_lock(record_dir):
                    return self._read_chain_only_unlocked(record_id, record_dir)
            try:
                snapshot = self._read_chain_only_unlocked(record_id, record_dir)
            except FileNotFoundError:
                continue
            if _lstat_optional(lock_path) is not None:
                continue
            return snapshot
        with self._read_lock(record_dir):
            return self._read_chain_only_unlocked(record_id, record_dir)

    def _inspect_conversation_archive(
        self,
        conversation_id: str,
        *,
        expected_sha256: str | None = None,
        expected_byte_size: int | None = None,
        expected_format: str | None = None,
        expected_source_path: str | None = None,
        expected_imported_at: str | None = None,
    ) -> tuple[ArchivedConversation | None, bytes | None, str | None, str]:
        """Verify an archived conversation directory on disk without mutating anything.

        Returns ``(meta, raw_bytes, issue_code, issue_message)``.
        """
        try:
            cleaned_id = validate_conversation_id(conversation_id)
            conv_dir = self._conversation_dir(cleaned_id)
            conv_dir_st = _lstat_optional(conv_dir)
        except (OSError, ValueError) as exc:
            detail = exc.strerror if isinstance(exc, OSError) and exc.strerror else str(exc)
            return None, None, 'conversation_archive_corrupt', detail

        if conv_dir_st is None:
            return (
                None,
                None,
                'missing_conversation_archive',
                f'Archived transcript for conversation {cleaned_id!r} is missing.',
            )

        raw_path = conv_dir / CONVERSATION_RAW_FILENAME
        meta_path = conv_dir / CONVERSATION_META_FILENAME
        try:
            _assert_ordinary_file(raw_path, 'Archived transcript file')
            _assert_ordinary_file(meta_path, 'Archived conversation metadata')
        except (OSError, ValueError) as exc:
            detail = exc.strerror if isinstance(exc, OSError) and exc.strerror else str(exc)
            return None, None, 'conversation_archive_corrupt', detail

        try:
            raw_bytes = _read_ordinary_bytes(
                raw_path,
                'Archived transcript file',
                max_bytes=MAX_CONVERSATION_BYTES,
            )
        except FileNotFoundError:
            return (
                None,
                None,
                'missing_conversation_archive',
                f'Archived transcript file for conversation {cleaned_id!r} is missing.',
            )
        except _ArchiveSizeExceededError as exc:
            return (
                None,
                None,
                'conversation_size_mismatch',
                f'Archived transcript for {cleaned_id!r} failed size check: {exc}',
            )
        except (OSError, ValueError) as exc:
            detail = exc.strerror if isinstance(exc, OSError) and exc.strerror else str(exc)
            return (
                None,
                None,
                'conversation_archive_corrupt',
                f'Could not read archived transcript for {cleaned_id!r} ({detail}).',
            )

        actual_sha = hashlib.sha256(raw_bytes).hexdigest()
        actual_size = len(raw_bytes)

        meta: ArchivedConversation | None = None
        try:
            meta_raw = _read_ordinary_bytes(
                meta_path,
                'Archived conversation metadata',
                max_bytes=MAX_CONVERSATION_META_BYTES,
            )
            meta_obj = parse_strict_json(meta_raw.decode('utf-8'))
            meta = ArchivedConversation.from_dict(meta_obj)
        except FileNotFoundError:
            return (
                None,
                raw_bytes,
                'conversation_archive_corrupt',
                f'Archived metadata file for conversation {cleaned_id!r} is missing.',
            )
        except (OSError, UnicodeDecodeError, ValueError, RecursionError) as exc:
            detail = exc.strerror if isinstance(exc, OSError) and exc.strerror else str(exc)
            return (
                None,
                raw_bytes,
                'conversation_archive_corrupt',
                f'Archived metadata for conversation {cleaned_id!r} is invalid: {detail}',
            )

        if meta.conversation_id != cleaned_id:
            return (
                meta,
                raw_bytes,
                'conversation_archive_corrupt',
                f'Archived metadata conversation_id does not match directory {cleaned_id!r}.',
            )
        if actual_sha != meta.content_sha256:
            return (
                meta,
                raw_bytes,
                'conversation_hash_mismatch',
                f'Archived transcript for conversation {cleaned_id!r} does not match its recorded SHA-256 digest.',
            )
        if actual_size != meta.byte_size:
            return (
                meta,
                raw_bytes,
                'conversation_size_mismatch',
                f'Archived transcript byte size for conversation {cleaned_id!r} does not match its recorded metadata.',
            )
        if expected_sha256 is not None and actual_sha != expected_sha256:
            return (
                meta,
                raw_bytes,
                'conversation_hash_mismatch',
                f'Archived transcript for conversation {cleaned_id!r} does not match its chained work-record SHA-256 digest.',
            )
        if expected_byte_size is not None and actual_size != expected_byte_size:
            return (
                meta,
                raw_bytes,
                'conversation_size_mismatch',
                f'Archived transcript byte size for conversation {cleaned_id!r} does not match its chained work-record entry.',
            )
        if expected_format and meta.format != expected_format:
            return (
                meta,
                raw_bytes,
                'conversation_meta_mismatch',
                f'Archived metadata format for conversation {cleaned_id!r} does not match its chained work-record entry.',
            )
        if expected_source_path and meta.source_path != expected_source_path:
            return (
                meta,
                raw_bytes,
                'conversation_meta_mismatch',
                f'Archived metadata source_path for conversation {cleaned_id!r} does not match its chained work-record entry.',
            )
        if expected_imported_at and meta.imported_at != expected_imported_at:
            return (
                meta,
                raw_bytes,
                'conversation_meta_mismatch',
                f'Archived metadata imported_at for conversation {cleaned_id!r} does not match its chained work-record entry.',
            )
        return meta, raw_bytes, None, ''

    def _inspect_conversation_metadata_only(
        self,
        conversation_id: str,
    ) -> tuple[ArchivedConversation | None, str | None, str]:
        """Inspect archived conversation metadata and file stat WITHOUT hashing ``transcript.jsonl``."""
        try:
            cleaned_id = validate_conversation_id(conversation_id)
            conv_dir = self._conversation_dir(cleaned_id)
            conv_dir_fd = _open_ordinary_dir_fd(conv_dir, 'Archived conversation directory', allow_missing_tail=True)
        except (OSError, ValueError) as exc:
            detail = exc.strerror if isinstance(exc, OSError) and exc.strerror else str(exc)
            return None, 'conversation_archive_corrupt', detail

        if conv_dir_fd is None:
            return (
                None,
                'missing_conversation_archive',
                f'Archived transcript for conversation {cleaned_id!r} is missing.',
            )

        try:
            try:
                raw_st = os.lstat(CONVERSATION_RAW_FILENAME, dir_fd=conv_dir_fd)
            except FileNotFoundError:
                return (
                    None,
                    'missing_conversation_archive',
                    f'Archived transcript file for conversation {cleaned_id!r} is missing.',
                )
            except OSError as exc:
                detail = exc.strerror if exc.strerror else str(exc)
                return (
                    None,
                    'conversation_archive_corrupt',
                    f'Could not inspect archived transcript for {cleaned_id!r} ({detail}).',
                )
            if stat.S_ISLNK(raw_st.st_mode) or not stat.S_ISREG(raw_st.st_mode):
                return None, 'conversation_archive_corrupt', 'Archived transcript file must be an ordinary file.'
            if raw_st.st_size > MAX_CONVERSATION_BYTES:
                return (
                    None,
                    'conversation_size_mismatch',
                    f'Archived transcript for {cleaned_id!r} exceeds maximum supported size of {MAX_CONVERSATION_BYTES:,} bytes.',
                )
        finally:
            os.close(conv_dir_fd)

        meta_path = conv_dir / CONVERSATION_META_FILENAME
        try:
            meta_raw = _read_ordinary_bytes(
                meta_path,
                'Archived conversation metadata',
                max_bytes=MAX_CONVERSATION_META_BYTES,
            )
            meta_obj = parse_strict_json(meta_raw.decode('utf-8'))
            meta = ArchivedConversation.from_dict(meta_obj)
        except FileNotFoundError:
            return (
                None,
                'conversation_archive_corrupt',
                f'Archived metadata file for conversation {cleaned_id!r} is missing.',
            )
        except (OSError, UnicodeDecodeError, ValueError, RecursionError) as exc:
            detail = exc.strerror if isinstance(exc, OSError) and exc.strerror else str(exc)
            return (
                None,
                'conversation_archive_corrupt',
                f'Archived metadata for conversation {cleaned_id!r} is invalid: {detail}',
            )

        if meta.conversation_id != cleaned_id:
            return (
                meta,
                'conversation_archive_corrupt',
                f'Archived metadata conversation_id does not match directory {cleaned_id!r}.',
            )
        if raw_st.st_size != meta.byte_size:
            return (
                meta,
                'conversation_size_mismatch',
                f'Archived transcript byte size for conversation {cleaned_id!r} does not match its recorded metadata.',
            )
        return meta, None, ''

    def _verify_referenced_conversations_with_cache(
        self,
        entries: list[WorkRecordEntry],
    ) -> tuple[
        list[VerificationIssue],
        dict[tuple[str, str, int | None, str, str, str], tuple[ArchivedConversation | None, str | None, str]],
    ]:
        malformed_issues: list[VerificationIssue] = []
        to_check: list[tuple[int, str, str, int | None, str, str, str]] = []
        checked: set[tuple[str, str, int | None, str, str, str]] = set()
        for entry in entries:
            if entry.entry_type != 'conversation_linked':
                continue
            raw_cid = entry.details.get('conversation_id')
            raw_sha = entry.details.get('content_sha256')
            try:
                cid = validate_conversation_id(raw_cid)
            except ValueError:
                malformed_issues.append(
                    VerificationIssue(
                        code='invalid_conversation_link',
                        message=f'Conversation link entry #{entry.seq} is missing a valid conversation_id.',
                        seq=entry.seq,
                    )
                )
                continue
            try:
                expected_sha = validate_hex64(raw_sha, 'Conversation SHA-256 digest')
            except ValueError:
                malformed_issues.append(
                    VerificationIssue(
                        code='invalid_conversation_link',
                        message=f'Conversation link entry #{entry.seq} is missing a valid 64-character SHA-256 content_sha256.',
                        seq=entry.seq,
                    )
                )
                continue
            if conversation_id_from_sha256(expected_sha) != cid:
                malformed_issues.append(
                    VerificationIssue(
                        code='invalid_conversation_link',
                        message=(
                            f'Conversation link entry #{entry.seq} conversation_id {cid!r} '
                            'does not match its content_sha256 digest.'
                        ),
                        seq=entry.seq,
                    )
                )
                continue
            if 'byte_size' in entry.details:
                raw_size = entry.details['byte_size']
                if not is_strict_int(raw_size) or raw_size < 1:
                    malformed_issues.append(
                        VerificationIssue(
                            code='invalid_conversation_link',
                            message=f'Conversation link entry #{entry.seq} has an invalid byte_size.',
                            seq=entry.seq,
                        )
                    )
                    continue
                expected_size: int | None = raw_size
            else:
                expected_size = None
            invalid_meta_field = False
            meta_vals: dict[str, str] = {}
            for field_name in ('format', 'source_path', 'imported_at'):
                if field_name in entry.details:
                    raw_val = entry.details[field_name]
                    if not isinstance(raw_val, str) or not raw_val.strip():
                        malformed_issues.append(
                            VerificationIssue(
                                code='invalid_conversation_link',
                                message=f'Conversation link entry #{entry.seq} has an invalid or empty {field_name} value.',
                                seq=entry.seq,
                            )
                        )
                        invalid_meta_field = True
                        break
                    meta_vals[field_name] = raw_val
                else:
                    meta_vals[field_name] = ''
            if invalid_meta_field:
                continue
            expected_fmt = meta_vals['format']
            expected_src = meta_vals['source_path']
            expected_imp = meta_vals['imported_at']
            key = (cid, expected_sha, expected_size, expected_fmt, expected_src, expected_imp)
            if key in checked:
                continue
            checked.add(key)
            to_check.append((entry.seq, *key))
        if not to_check:
            return malformed_issues, {}

        def _check_all(
            _conv_root: Path,
        ) -> tuple[
            list[VerificationIssue],
            dict[tuple[str, str, int | None, str, str, str], tuple[ArchivedConversation | None, str | None, str]],
        ]:
            issues: list[VerificationIssue] = []
            cache: dict[
                tuple[str, str, int | None, str, str, str],
                tuple[ArchivedConversation | None, str | None, str],
            ] = {}
            for seq, cid, expected_sha, expected_size, expected_fmt, expected_src, expected_imp in to_check:
                meta, _, code, message = self._inspect_conversation_archive(
                    cid,
                    expected_sha256=expected_sha,
                    expected_byte_size=expected_size,
                    expected_format=expected_fmt or None,
                    expected_source_path=expected_src or None,
                    expected_imported_at=expected_imp or None,
                )
                cache[(cid, expected_sha, expected_size, expected_fmt, expected_src, expected_imp)] = (
                    meta,
                    code,
                    message,
                )
                if code is not None:
                    issues.append(VerificationIssue(code=code, message=message, seq=seq))
            return issues, cache

        archive_issues, archive_cache = self._read_conversations_synchronized(_check_all)
        return malformed_issues + archive_issues, archive_cache

    def _verify_referenced_conversations(self, entries: list[WorkRecordEntry]) -> list[VerificationIssue]:
        issues, _ = self._verify_referenced_conversations_with_cache(entries)
        return issues

    def _read_chain_only_unlocked(self, record_id: str, record_dir: Path) -> tuple[VerificationResult, list[WorkRecordEntry]]:
        log_path = record_dir / LOG_FILENAME
        head_path = record_dir / HEAD_FILENAME
        pending_path = record_dir / PENDING_FILENAME
        has_log, raw_log = _read_optional_ordinary_bytes(log_path, 'Work-record log file')
        has_head, raw_head = _read_optional_ordinary_bytes(head_path, 'Work-record head checkpoint')
        has_pending, raw_pending = _read_optional_ordinary_bytes(pending_path, 'Work-record pending append record')
        return verify_chain(
            record_id,
            raw_log_bytes=raw_log,
            raw_head_bytes=raw_head,
            has_log_file=has_log,
            has_head_file=has_head,
            raw_pending_bytes=raw_pending,
            has_pending_file=has_pending,
        )

    def _verify_active_redactions(
        self,
        entries: list[WorkRecordEntry],
        conv_cache: dict[
            tuple[str, str, int | None, str, str, str],
            tuple[ArchivedConversation | None, str | None, str],
        ],
    ) -> list[VerificationIssue]:
        """Verify every active redaction's target existence, character bounds, and canonical span SHA-256."""
        active: list[ActiveRedaction] = derive_redactions(entries)['active_objects']
        if not active:
            return []

        issues: list[VerificationIssue] = []
        entries_by_id = {entry.entry_id: entry for entry in entries}
        active_by_seq: dict[int, ActiveRedaction] = {red.seq: red for red in active}
        currently_linked: set[str] = set()
        linked_when_recorded: dict[int, bool] = {}
        for entry in entries:
            if entry.seq in active_by_seq:
                red_at_seq = active_by_seq[entry.seq]
                if red_at_seq.target_kind == 'conversation_turn':
                    linked_when_recorded[red_at_seq.seq] = bool(
                        red_at_seq.conversation_id and red_at_seq.conversation_id in currently_linked
                    )
            if entry.entry_type == 'conversation_linked':
                cid = entry.details.get('conversation_id')
                if isinstance(cid, str) and cid:
                    currently_linked.add(cid)
            elif entry.entry_type == 'conversation_unlinked':
                cid = entry.details.get('conversation_id')
                if isinstance(cid, str) and cid:
                    currently_linked.discard(cid)
        failed_archive_cids = {
            key[0]
            for key, (_meta, code, _msg) in conv_cache.items()
            if code is not None
        }
        turn_reds_by_cid: dict[str, list[ActiveRedaction]] = {}

        for red in active:
            if red.target_kind == 'entry':
                target_entry = entries_by_id.get(red.entry_id)
                if target_entry is None:
                    issues.append(
                        VerificationIssue(
                            code='invalid_redaction_target',
                            message=(
                                f'Redaction entry #{red.seq} targets missing entry {red.entry_id!r}.'
                            ),
                            seq=red.seq,
                        )
                    )
                    continue
                if target_entry.seq >= red.seq:
                    issues.append(
                        VerificationIssue(
                            code='invalid_redaction_target',
                            message=(
                                f'Redaction entry #{red.seq} cannot target entry #{target_entry.seq} '
                                f'({red.entry_id!r}) recorded at or after the redaction.'
                            ),
                            seq=red.seq,
                        )
                    )
                    continue
                if red.target_seq is not None and target_entry.seq != red.target_seq:
                    issues.append(
                        VerificationIssue(
                            code='invalid_redaction_target',
                            message=(
                                f'Redaction entry #{red.seq} target_seq #{red.target_seq} does not match '
                                f'target entry {red.entry_id!r} (#{target_entry.seq}).'
                            ),
                            seq=red.seq,
                        )
                    )
                    continue
                try:
                    target_text = resolve_entry_field_text(target_entry, red.field)
                    validate_char_range(red.start, red.end, target_text)
                    expected_digest = validate_hex64(red.span_sha256, 'Redacted span SHA-256')
                except ValueError as exc:
                    issues.append(
                        VerificationIssue(
                            code='invalid_redaction_target',
                            message=f'Redaction entry #{red.seq} has an invalid target or span: {exc}',
                            seq=red.seq,
                        )
                    )
                    continue
                actual_digest = span_sha256(target_text[red.start:red.end])
                if actual_digest != expected_digest:
                    issues.append(
                        VerificationIssue(
                            code='invalid_redaction_target',
                            message=(
                                f'Redaction entry #{red.seq} span_sha256 does not match the target span '
                                f'on entry {red.entry_id!r} ({red.field}[{red.start}:{red.end}]).'
                            ),
                            seq=red.seq,
                        )
                    )
            else:
                if not linked_when_recorded.get(red.seq, False):
                    issues.append(
                        VerificationIssue(
                            code='invalid_redaction_target',
                            message=(
                                f'Redaction entry #{red.seq} targets conversation {red.conversation_id!r}, '
                                'which was not linked to this work record when the redaction was recorded.'
                            ),
                            seq=red.seq,
                        )
                    )
                    continue
                if red.conversation_id in failed_archive_cids:
                    # Archive corruption/missing is already recorded as an archive-level issue.
                    continue
                turn_reds_by_cid.setdefault(red.conversation_id, []).append(red)

        if turn_reds_by_cid:
            def _check_turn_redactions(_conv_root: Path) -> list[VerificationIssue]:
                turn_issues: list[VerificationIssue] = []
                for cid, reds in turn_reds_by_cid.items():
                    meta, raw_bytes, code, err_msg = self._inspect_conversation_archive(cid)
                    if code is not None or raw_bytes is None:
                        turn_issues.append(
                            VerificationIssue(
                                code=code or 'conversation_archive_corrupt',
                                message=err_msg or f'Archived conversation {cid!r} failed verification.',
                                seq=reds[0].seq,
                            )
                        )
                        continue
                    expected_fmt = (meta.format if meta is not None else '') or 'auto'
                    try:
                        parsed_conv = detect_and_parse_transcript(raw_bytes, fmt=expected_fmt)
                    except ValueError as exc:
                        turn_issues.append(
                            VerificationIssue(
                                code='conversation_archive_corrupt',
                                message=f'Archived conversation {cid!r} could not be parsed: {exc}',
                                seq=reds[0].seq,
                            )
                        )
                        continue
                    turns_by_index = {turn.index: turn for turn in parsed_conv.turns}
                    for red in reds:
                        target_turn = turns_by_index.get(red.turn_index) if red.turn_index is not None else None
                        if target_turn is None:
                            turn_issues.append(
                                VerificationIssue(
                                    code='invalid_redaction_target',
                                    message=(
                                        f'Redaction entry #{red.seq} targets missing turn {red.turn_index} '
                                        f'in conversation {cid!r}.'
                                    ),
                                    seq=red.seq,
                                )
                            )
                            continue
                        try:
                            target_text = resolve_turn_field_text(target_turn, red.field)
                            validate_char_range(red.start, red.end, target_text)
                            expected_digest = validate_hex64(red.span_sha256, 'Redacted span SHA-256')
                        except ValueError as exc:
                            turn_issues.append(
                                VerificationIssue(
                                    code='invalid_redaction_target',
                                    message=f'Redaction entry #{red.seq} has an invalid turn target or span: {exc}',
                                    seq=red.seq,
                                )
                            )
                            continue
                        actual_digest = span_sha256(target_text[red.start:red.end])
                        if actual_digest != expected_digest:
                            turn_issues.append(
                                VerificationIssue(
                                    code='invalid_redaction_target',
                                    message=(
                                        f'Redaction entry #{red.seq} span_sha256 does not match turn {red.turn_index} '
                                        f'of conversation {cid!r} ({red.field}[{red.start}:{red.end}]).'
                                    ),
                                    seq=red.seq,
                                )
                            )
                return turn_issues

            issues.extend(self._read_conversations_synchronized(_check_turn_redactions))

        return issues

    def _read_and_verify_with_cache_unlocked(
        self,
        record_id: str,
        record_dir: Path,
    ) -> tuple[
        VerificationResult,
        list[WorkRecordEntry],
        bool,
        dict[tuple[str, str, int | None, str, str, str], tuple[ArchivedConversation | None, str | None, str]],
    ]:
        result, parsed = self._read_chain_only_unlocked(record_id, record_dir)
        chain_valid = result.valid
        conv_issues, conv_cache = self._verify_referenced_conversations_with_cache(parsed)
        redaction_issues = self._verify_active_redactions(parsed, conv_cache)
        extra_issues = conv_issues + redaction_issues
        if extra_issues:
            all_issues = result.issues + tuple(extra_issues)
            result = VerificationResult(
                record_id=result.record_id,
                valid=False,
                status='tampered',
                entry_count=result.entry_count,
                head_seq=result.head_seq,
                head_hash=result.head_hash,
                issues=all_issues,
            )
        return result, parsed, chain_valid, conv_cache

    def _read_and_verify_unlocked(self, record_id: str, record_dir: Path) -> tuple[VerificationResult, list[WorkRecordEntry]]:
        result, parsed, _, _ = self._read_and_verify_with_cache_unlocked(record_id, record_dir)
        return result, parsed

    def _read_and_verify_with_cache_synchronized(
        self,
        record_id: str,
        record_dir: Path,
    ) -> tuple[
        VerificationResult,
        list[WorkRecordEntry],
        bool,
        dict[tuple[str, str, int | None, str, str, str], tuple[ArchivedConversation | None, str | None, str]],
    ]:
        """Read and verify a record (retaining request-local archive check results) safely against lock creation."""
        lock_path = record_dir / LOCK_FILENAME
        for _ in range(5):
            lock_st = _lstat_optional(lock_path)
            if lock_st is not None:
                if stat.S_ISLNK(lock_st.st_mode):
                    raise ValueError('Work-record lock file must be an ordinary file.')
                with self._read_lock(record_dir):
                    return self._read_and_verify_with_cache_unlocked(record_id, record_dir)
            try:
                snapshot = self._read_and_verify_with_cache_unlocked(record_id, record_dir)
            except FileNotFoundError:
                continue
            if _lstat_optional(lock_path) is not None:
                continue
            return snapshot
        with self._read_lock(record_dir):
            return self._read_and_verify_with_cache_unlocked(record_id, record_dir)

    def _read_and_verify_synchronized(self, record_id: str, record_dir: Path) -> tuple[VerificationResult, list[WorkRecordEntry]]:
        """Read and verify a record safely against concurrent first-append lock creation."""
        lock_path = record_dir / LOCK_FILENAME
        for _ in range(5):
            lock_st = _lstat_optional(lock_path)
            if lock_st is not None:
                if stat.S_ISLNK(lock_st.st_mode):
                    raise ValueError('Work-record lock file must be an ordinary file.')
                with self._read_lock(record_dir):
                    return self._read_and_verify_unlocked(record_id, record_dir)
            try:
                snapshot = self._read_and_verify_unlocked(record_id, record_dir)
            except FileNotFoundError:
                continue
            if _lstat_optional(lock_path) is not None:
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
        has_pending, raw_pending = _read_optional_ordinary_bytes(pending_path, 'Work-record pending append record')
        if has_pending and raw_pending is not None:
            log_path = record_dir / LOG_FILENAME
            head_path = record_dir / HEAD_FILENAME
            _assert_ordinary_file(log_path, 'Work-record log file')
            _assert_ordinary_file(head_path, 'Work-record head checkpoint')
            pending_obj, _ = parse_pending(record_id, raw_pending)
            pending_line_bytes = (canonical_json(pending_obj['entry']) + '\n').encode('utf-8')
            if verification.entry_count > 0:
                needs_head = True
                has_head, raw_head = _read_optional_ordinary_bytes(head_path, 'Work-record head checkpoint')
                if has_head and raw_head is not None:
                    try:
                        current_head = parse_strict_json(raw_head.decode('utf-8'))
                        needs_head = not (
                            isinstance(current_head, dict)
                            and current_head.get('entry_count') == verification.entry_count
                            and current_head.get('head_hash') == verification.head_hash
                        )
                    except (OSError, UnicodeDecodeError, ValueError):
                        needs_head = True
                # When recovery commits a staged entry into head.json, complete any short write
                # and always fsync entries.jsonl before writing head.json or removing pending.json.
                has_log, raw_log = _read_optional_ordinary_bytes(log_path, 'Work-record log file')
                if needs_head and has_log and raw_log is not None:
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
                    log_fd = _open_ordinary_file(
                        log_path,
                        os.O_CREAT | os.O_WRONLY | os.O_APPEND,
                        'Work-record log file',
                        mode=0o600,
                    )
                    with os.fdopen(log_fd, 'ab') as log_stream:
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
                else:
                    # Ensure both entries.jsonl and head.json plus directory entry are durable
                    # before removing pending.json.
                    for durable_path, durable_label in (
                        (log_path, 'Work-record log file'),
                        (head_path, 'Work-record head checkpoint'),
                    ):
                        durable_fd = _open_ordinary_file(durable_path, os.O_RDWR, durable_label)
                        try:
                            os.fsync(durable_fd)
                        finally:
                            os.close(durable_fd)
                    _fsync_dir(record_dir)
            elif (
                (log_st := _lstat_optional(log_path)) is not None
                and log_st.st_size == 0
                and _lstat_optional(head_path) is None
            ):
                log_path.unlink()
                _fsync_dir(record_dir)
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
        _assert_ordinary_dir(record_dir, 'Work-record directory')
        if _lstat_optional(record_dir) is None:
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

    def _append_entry_unlocked(
        self,
        record_id: str,
        record_dir: Path,
        verification: VerificationResult,
        existing_entries: Sequence[WorkRecordEntry],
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
        next_seq = verification.entry_count + 1
        entry = build_entry(
            record_id=record_id,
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
        if any(existing.entry_id == entry.entry_id for existing in existing_entries):
            raise ValueError(
                f'Work-record entry identifier {entry.entry_id!r} already exists in record {record_id!r}.'
            )
        log_path = record_dir / LOG_FILENAME
        head_path = record_dir / HEAD_FILENAME
        pending_path = record_dir / PENDING_FILENAME
        _assert_ordinary_file(log_path, 'Work-record log file')
        _assert_ordinary_file(head_path, 'Work-record head checkpoint')
        _assert_ordinary_file(pending_path, 'Work-record pending append record')

        serialized_line = (canonical_json(entry.to_dict()) + '\n').encode('utf-8')
        pending_payload = build_pending(
            record_id=record_id,
            expected_entry_count=verification.entry_count,
            expected_head_seq=verification.head_seq,
            expected_head_hash=verification.head_hash,
            entry=entry,
        )
        head_payload = build_head(
            record_id=record_id,
            entry_count=next_seq,
            head_seq=next_seq,
            head_hash=entry.content_hash,
            updated_at=entry.timestamp,
        )

        _atomic_write_json(pending_path, pending_payload)
        log_fd = _open_ordinary_file(
            log_path,
            os.O_CREAT | os.O_WRONLY | os.O_APPEND,
            'Work-record log file',
            mode=0o600,
        )
        with os.fdopen(log_fd, 'ab') as log_stream:
            if os.fstat(log_stream.fileno()).st_size == 0:
                _fsync_dir(record_dir)
            log_stream.write(serialized_line)
            log_stream.flush()
            os.fsync(log_stream.fileno())
        _atomic_write_json(head_path, head_payload)
        pending_path.unlink()
        _fsync_dir(record_dir)
        return entry

    def list_record_ids(self) -> list[str]:
        """List record identifiers currently stored on disk (read-only)."""
        dir_fd = _open_ordinary_dir_fd(self.base_dir, 'Work-record store directory', allow_missing_tail=True)
        if dir_fd is None:
            return []
        try:
            with os.scandir(dir_fd) as entries:
                dir_entries = sorted(entries, key=lambda item: item.name)
            ids: list[str] = []
            for entry in dir_entries:
                if entry.name.startswith(('.', '_')) or entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                    continue
                child = self.base_dir / entry.name
                if _has_record_files(child):
                    ids.append(entry.name)
            return ids
        finally:
            os.close(dir_fd)

    def verify(self, record_id: str) -> VerificationResult:
        """Verify a record's hash chain, checkpoint, and archived conversation copies."""
        cleaned = validate_identifier(record_id, 'record')
        record_dir = self._record_dir(cleaned)
        _assert_ordinary_dir(record_dir, 'Work-record directory')
        if _lstat_optional(record_dir) is None:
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

    def verify_fingerprint(self, record_id: str, against: str) -> FingerprintVerificationResult:
        """Verify the full chain and check append-only growth from a Record fingerprint."""
        cleaned = validate_identifier(record_id, 'record')
        record_dir = self._record_dir(cleaned)
        _assert_ordinary_dir(record_dir, 'Work-record directory')
        if _lstat_optional(record_dir) is None:
            result, parsed = verify_chain(
                cleaned,
                raw_log_bytes=None,
                raw_head_bytes=None,
                has_log_file=False,
                has_head_file=False,
            )
        else:
            result, parsed = self._read_and_verify_synchronized(cleaned, record_dir)
        return verify_fingerprint_against_chain(
            record_id=cleaned,
            against=against,
            verification=result,
            entries=parsed,
        )

    def _enrich_linked_conversations(
        self,
        linked: list[dict[str, Any]],
        *,
        link_issues_by_seq: dict[int, str] | None = None,
        verified_archive_cache: dict[
            tuple[str, str, int | None, str, str, str],
            tuple[ArchivedConversation | None, str | None, str],
        ]
        | None = None,
    ) -> list[dict[str, Any]]:
        if not linked:
            return []
        issue_map = link_issues_by_seq or {}
        cache = verified_archive_cache or {}

        def _build_row(
            item: dict[str, Any],
            meta: ArchivedConversation | None,
            code: str | None,
            err_msg: str,
        ) -> dict[str, Any]:
            linked_seq = item.get('linked_seq')
            link_issue = issue_map.get(linked_seq) if is_strict_int(linked_seq) else None
            row = dict(item)
            if meta is not None:
                row.setdefault('raw_filename', meta.raw_filename)
                row['record_count'] = meta.record_count
                row['tool_event_count'] = meta.tool_event_count
                row['system_event_count'] = meta.system_event_count
                row['telemetry_record_count'] = meta.telemetry_record_count
                row['has_truncated_source_fields'] = meta.has_truncated_source_fields
            row['integrity_valid'] = code is None and link_issue is None
            row['integrity_error'] = err_msg or link_issue or ''
            return row

        # Reuse request-local verification results whenever all active links were already verified.
        pending_keys: list[tuple[dict[str, Any], tuple[str, str, int | None, str, str, str]]] = []
        all_cached = True
        for item in linked:
            cid = item['conversation_id']
            expected_sha = item.get('content_sha256') or ''
            expected_size = item.get('byte_size') if is_strict_int(item.get('byte_size')) and item['byte_size'] > 0 else None
            expected_fmt = item.get('format') if isinstance(item.get('format'), str) and item.get('format') else ''
            expected_src = item.get('source_path') if isinstance(item.get('source_path'), str) and item.get('source_path') else ''
            expected_imp = item.get('imported_at') if isinstance(item.get('imported_at'), str) and item.get('imported_at') else ''
            key = (cid, expected_sha, expected_size, expected_fmt, expected_src, expected_imp)
            pending_keys.append((item, key))
            if key not in cache:
                all_cached = False

        if all_cached:
            return [_build_row(item, *cache[key]) for item, key in pending_keys]

        def _enrich_all(_conv_root: Path) -> list[dict[str, Any]]:
            enriched: list[dict[str, Any]] = []
            for item, key in pending_keys:
                if key in cache:
                    meta, code, err_msg = cache[key]
                else:
                    cid, expected_sha, expected_size, expected_fmt, expected_src, expected_imp = key
                    meta, _, code, err_msg = self._inspect_conversation_archive(
                        cid,
                        expected_sha256=expected_sha or None,
                        expected_byte_size=expected_size,
                        expected_format=expected_fmt or None,
                        expected_source_path=expected_src or None,
                        expected_imported_at=expected_imp or None,
                    )
                enriched.append(_build_row(item, meta, code, err_msg))
            return enriched

        return self._read_conversations_synchronized(_enrich_all)

    def _inspect_record_synchronized(
        self,
        record_id: str,
        record_dir: Path,
    ) -> tuple[
        VerificationResult,
        list[WorkRecordEntry],
        bool,
        dict[tuple[str, str, int | None, str, str, str], tuple[ArchivedConversation | None, str | None, str]],
        bool,
    ]:
        """Read verification, archive cache, entries, and file presence atomically with lock-creation retry."""
        lock_path = record_dir / LOCK_FILENAME
        for _ in range(5):
            lock_st = _lstat_optional(lock_path)
            if lock_st is not None:
                if stat.S_ISLNK(lock_st.st_mode):
                    raise ValueError('Work-record lock file must be an ordinary file.')
                with self._read_lock(record_dir):
                    result, parsed, chain_valid, conv_cache = self._read_and_verify_with_cache_unlocked(
                        record_id, record_dir
                    )
                    return result, parsed, chain_valid, conv_cache, _has_record_files(record_dir)
            try:
                result, parsed, chain_valid, conv_cache = self._read_and_verify_with_cache_unlocked(
                    record_id, record_dir
                )
                has_files = _has_record_files(record_dir)
            except FileNotFoundError:
                continue
            if _lstat_optional(lock_path) is not None:
                continue
            return result, parsed, chain_valid, conv_cache, has_files
        with self._read_lock(record_dir):
            result, parsed, chain_valid, conv_cache = self._read_and_verify_with_cache_unlocked(
                record_id, record_dir
            )
            return result, parsed, chain_valid, conv_cache, _has_record_files(record_dir)

    def inspect(self, record_id: str) -> dict[str, Any]:
        """Return verification status, summary counts, linked conversations, redactions, and readable entries."""
        cleaned = validate_identifier(record_id, 'record')
        record_dir = self._record_dir(cleaned)
        _assert_ordinary_dir(record_dir, 'Work-record directory')
        has_record_files = False
        if _lstat_optional(record_dir) is None:
            result, parsed = verify_chain(
                cleaned,
                raw_log_bytes=None,
                raw_head_bytes=None,
                has_log_file=False,
                has_head_file=False,
            )
            conv_cache: dict[
                tuple[str, str, int | None, str, str, str],
                tuple[ArchivedConversation | None, str | None, str],
            ] = {}
        else:
            result, parsed, _, conv_cache, has_record_files = self._inspect_record_synchronized(
                cleaned,
                record_dir,
            )
        links = derive_conversation_links(parsed)
        link_issues_by_seq = {
            issue.seq: issue.message
            for issue in result.issues
            if issue.seq is not None and issue.code == 'invalid_conversation_link'
        }
        redaction_state = derive_redactions(parsed)
        return {
            'record_id': cleaned,
            'verification': result.to_dict(),
            'summary': summarize_entries(parsed),
            'linked_conversations': self._enrich_linked_conversations(
                links['linked'],
                link_issues_by_seq=link_issues_by_seq,
                verified_archive_cache=conv_cache,
            ),
            'conversation_link_history': links['history'],
            'redactions': redaction_state['active'],
            'redaction_history': redaction_state['history'],
            'export_scopes': redaction_state['export_scopes'],
            'has_record_files': has_record_files,
            'entries': [entry.to_dict() for entry in parsed],
        }

    def entries(self, record_id: str) -> list[WorkRecordEntry]:
        """Return verified entries in sequence order; raises WorkRecordIntegrityError if tampered."""
        cleaned = validate_identifier(record_id, 'record')
        record_dir = self._record_dir(cleaned)
        _assert_ordinary_dir(record_dir, 'Work-record directory')
        if _lstat_optional(record_dir) is None:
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
        cleaned_entry_type = validate_entry_type(entry_type)
        if cleaned_entry_type in ('redaction', 'redaction_removed', 'record_fingerprint_shared'):
            hint = (
                'use produce_fingerprint() instead.'
                if cleaned_entry_type == 'record_fingerprint_shared'
                else 'use redact_entry(), redact_conversation_turn(), or remove_redaction() instead.'
            )
            raise ValueError(f'Entry type {cleaned_entry_type!r} cannot be recorded via append(); {hint}')
        record_dir = self._record_dir(cleaned)
        with self._write_lock(record_dir):
            verification, parsed = self._recover_pending_unlocked(cleaned, record_dir)
            return self._append_entry_unlocked(
                cleaned,
                record_dir,
                verification,
                parsed,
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

    def produce_fingerprint(
        self,
        record_id: str,
        *,
        note: str = '',
        actor: Actor | dict[str, Any] | None = None,
        producer: str = 'work_record',
        timestamp: str | None = None,
    ) -> dict[str, Any]:
        """Produce a paste-safe Record fingerprint for the current head and append a chained entry after it."""
        cleaned = validate_identifier(record_id, 'record')
        resolved_actor = Actor.from_dict(actor) if actor is not None else Actor.user()
        cleaned_producer = validate_producer(producer)
        cleaned_note = validate_multiline(
            '' if note is None else note,
            'Fingerprint note',
            maximum=MAX_FINGERPRINT_NOTE,
            required=False,
        )
        cleaned_timestamp = (
            validate_timestamp(timestamp, 'Fingerprint timestamp') if timestamp is not None else None
        )
        record_dir = self._record_dir(cleaned)
        _assert_ordinary_dir(record_dir, 'Work-record directory')
        if _lstat_optional(record_dir) is None or not _has_record_files(record_dir):
            raise ValueError('Record at least one work-record entry before producing a Record fingerprint.')

        with self._write_lock(record_dir):
            verification, parsed = self._recover_pending_unlocked(cleaned, record_dir)
            if not verification.valid:
                first_msg = (
                    verification.issues[0].message
                    if verification.issues
                    else 'Hash-chain verification failed.'
                )
                raise WorkRecordIntegrityError(
                    f'Cannot produce a Record fingerprint on a tampered work record {cleaned!r}: {first_msg}',
                    verification=verification,
                )
            if verification.head_seq < 1 or not parsed:
                raise ValueError('Record at least one work-record entry before producing a Record fingerprint.')

            head_seq = verification.head_seq
            head_hash = verification.head_hash
            record_tag = compute_record_tag(cleaned)
            entry_ts = cleaned_timestamp or utc_now()
            utc_time = format_utc_fingerprint_time(entry_ts)
            fingerprint_str = format_record_fingerprint(
                record_tag=record_tag,
                head_seq=head_seq,
                head_hash=head_hash,
                timestamp=utc_time,
            )
            spoken_summary = format_spoken_summary(head_seq=head_seq, utc_time=utc_time)
            details: dict[str, Any] = {
                'fingerprint': fingerprint_str,
                'format_version': FINGERPRINT_FORMAT_VERSION,
                'record_tag': record_tag,
                'fingerprinted_seq': head_seq,
                'fingerprinted_hash': head_hash,
                'captured_at': utc_time,
                'spoken_summary': spoken_summary,
                'delivery_claimed': False,
            }
            if cleaned_note:
                details['note'] = cleaned_note
            if resolved_actor.kind == 'agent':
                summary = (
                    f'Generated Record fingerprint for sequence #{head_seq} ({utc_time}) '
                    'for author to share (not delivered by agent).'
                )
                category = 'ai_assistance'
            else:
                summary = f'Produced Record fingerprint for sequence #{head_seq} ({utc_time}).'
                category = 'record_event'

            entry = self._append_entry_unlocked(
                cleaned,
                record_dir,
                verification,
                parsed,
                actor=resolved_actor,
                entry_type='record_fingerprint_shared',
                category=category,
                attestation='system_recorded',
                summary=summary,
                details=details,
                producer=cleaned_producer,
                timestamp=entry_ts,
            )
        return {
            'record_id': cleaned,
            'fingerprint': fingerprint_str,
            'format_version': FINGERPRINT_FORMAT_VERSION,
            'record_tag': record_tag,
            'fingerprinted_seq': head_seq,
            'fingerprinted_hash': head_hash,
            'utc_time': utc_time,
            'spoken_summary': spoken_summary,
            'note': cleaned_note,
            'actor': resolved_actor.to_dict(),
            'delivery_claimed': False,
            'entry': entry.to_dict(),
        }

    # ------------------------------------------------------------------
    # Whole, byte-identical conversation archival & multi-project linking
    # ------------------------------------------------------------------

    def import_conversation(
        self,
        source_path: Path | str,
        *,
        fmt: str = 'auto',
        title: str = '',
        imported_at: str | None = None,
    ) -> dict[str, Any]:
        """Archive a whole Antigravity or Codex transcript byte-for-byte without modifying source."""
        cleaned_title_override = validate_conversation_title(title)
        cleaned_imported_at = utc_imported_timestamp(imported_at)
        raw_bytes, content_sha256, recorded_source_path, raw_filename = read_transcript_source_file(source_path)
        parsed = detect_and_parse_transcript(raw_bytes, fmt=fmt)

        conv_id = conversation_id_from_sha256(content_sha256)
        cleaned_session_id = _sanitize_single_line(parsed.source_session_id, 240)
        resolved_title = cleaned_title_override or default_conversation_title(
            parsed, raw_filename, session_id=cleaned_session_id
        )

        archived = ArchivedConversation.from_dict(
            ArchivedConversation(
                schema_version=SCHEMA_VERSION,
                conversation_id=conv_id,
                format=parsed.format,
                content_sha256=content_sha256,
                byte_size=len(raw_bytes),
                source_path=recorded_source_path,
                raw_filename=raw_filename,
                imported_at=cleaned_imported_at,
                title=resolved_title,
                source_session_id=cleaned_session_id,
                record_count=parsed.record_count,
                turn_count=len(parsed.turns),
                user_prompt_count=parsed.user_prompt_count,
                assistant_response_count=parsed.assistant_response_count,
                tool_event_count=parsed.tool_event_count,
                system_event_count=parsed.system_event_count,
                telemetry_record_count=parsed.telemetry_record_count,
                has_truncated_source_fields=parsed.has_truncated_source_fields,
            ).to_dict()
        )

        conv_root = self._conversations_root()
        with self._write_lock(conv_root, label='Conversation archive directory'):
            _cleanup_stale_staging_dirs(conv_root)
            conv_dir = self._conversation_dir(conv_id)
            if _lstat_optional(conv_dir) is not None:
                existing_meta, _, issue_code, issue_msg = self._inspect_conversation_archive(conv_id)
                if issue_code is not None or existing_meta is None:
                    raise WorkRecordIntegrityError(
                        f'Existing archived copy for {conv_id!r} failed integrity verification: {issue_msg}'
                    )
                if existing_meta.content_sha256 != content_sha256:
                    raise ValueError(
                        f'Conversation archive identifier collision for {conv_id!r} with a different SHA-256 digest.'
                    )
                # Ensure archived files, the conversation directory, archive root, and store ancestors
                # are durable on disk even after an interrupted prior import or a copy-based restore.
                _fsync_ordinary_file(conv_dir / CONVERSATION_RAW_FILENAME, 'Archived transcript file')
                _fsync_ordinary_file(conv_dir / CONVERSATION_META_FILENAME, 'Archived conversation metadata')
                _fsync_dir(conv_dir)
                self._fsync_archive_dirs(conv_root)
                return {
                    'conversation': existing_meta.to_dict(),
                    'already_imported': True,
                }

            # Stage both transcript bytes and metadata inside a hidden temp directory, fsync both
            # files and the staging directory, then publish atomically via os.rename so readers
            # never see a partial archive directory and interrupted imports recover cleanly.
            staging_dir = Path(tempfile.mkdtemp(prefix=f'{_STAGING_PREFIX}{conv_id}-', dir=conv_root))
            try:
                staged_raw = staging_dir / CONVERSATION_RAW_FILENAME
                staged_meta = staging_dir / CONVERSATION_META_FILENAME
                raw_fd = _open_ordinary_file(
                    staged_raw,
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                    'Staged transcript file',
                    mode=0o600,
                )
                with os.fdopen(raw_fd, 'wb') as raw_stream:
                    os.fchmod(raw_stream.fileno(), 0o600)
                    raw_stream.write(raw_bytes)
                    raw_stream.flush()
                    os.fsync(raw_stream.fileno())
                meta_fd = _open_ordinary_file(
                    staged_meta,
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                    'Staged conversation metadata',
                    mode=0o600,
                )
                with os.fdopen(meta_fd, 'w', encoding='utf-8') as meta_stream:
                    os.fchmod(meta_stream.fileno(), 0o600)
                    json.dump(archived.to_dict(), meta_stream, ensure_ascii=False, indent=2, sort_keys=True)
                    meta_stream.write('\n')
                    meta_stream.flush()
                    os.fsync(meta_stream.fileno())
                _fsync_dir(staging_dir)
                os.rename(staging_dir, conv_dir)
                self._fsync_archive_dirs(conv_root)
            finally:
                if _lstat_optional(staging_dir) is not None:
                    shutil.rmtree(staging_dir, ignore_errors=True)
            return {
                'conversation': archived.to_dict(),
                'already_imported': False,
            }

    def get_conversation(self, conversation_id: str) -> ArchivedConversation:
        """Return verified metadata for an archived conversation."""
        cleaned_id = validate_conversation_id(conversation_id)
        meta, _, code, msg = self._read_conversations_synchronized(
            lambda _root: self._inspect_conversation_archive(cleaned_id)
        )
        if code == 'missing_conversation_archive':
            raise ConversationNotFoundError(f'Archived conversation {cleaned_id!r} was not found.')
        if code is not None or meta is None:
            raise WorkRecordIntegrityError(msg or f'Archived conversation {cleaned_id!r} failed verification.')
        return meta

    def read_conversation_bytes(self, conversation_id: str) -> bytes:
        """Return verified byte-identical raw bytes of an archived conversation."""
        cleaned_id = validate_conversation_id(conversation_id)
        _, raw_bytes, code, msg = self._read_conversations_synchronized(
            lambda _root: self._inspect_conversation_archive(cleaned_id)
        )
        if code == 'missing_conversation_archive':
            raise ConversationNotFoundError(f'Archived conversation {cleaned_id!r} was not found.')
        if code is not None or raw_bytes is None:
            raise WorkRecordIntegrityError(msg or f'Archived conversation {cleaned_id!r} failed verification.')
        return raw_bytes

    def list_conversations(
        self,
        *,
        verify_content: bool = True,
        record_link_overrides: dict[str, tuple[bool, set[str]]] | None = None,
    ) -> list[dict[str, Any]]:
        """List archived conversations with their linked record IDs (read-only).

        When ``verify_content=True`` (default), verifies every archived transcript's
        SHA-256 digest and size (setting ``integrity_valid`` to ``True``/``False`` and
        ``integrity_status`` to ``'verified'``/``'corrupt'``). When ``verify_content=False``,
        discovers conversations from ``meta.json`` + file stat without rehashing transcripts
        and marks intact candidates explicitly unverified (``integrity_valid=None``,
        ``integrity_status='unverified'``).

        Optional ``record_link_overrides`` supplies an already-observed ``(chain_valid, linked_cids)``
        snapshot for specific record IDs so callers building a project-scoped view derive linked
        lists, availability filters, and per-row project associations from one chain observation.
        """
        def _scan_archive(root: Path) -> list[dict[str, Any]]:
            dir_fd = _open_ordinary_dir_fd(root, 'Conversation archive directory', allow_missing_tail=True)
            if dir_fd is None:
                return []
            try:
                with os.scandir(dir_fd) as entries:
                    dir_entries = sorted(entries, key=lambda item: item.name)
            finally:
                os.close(dir_fd)
            items: list[dict[str, Any]] = []
            for entry in dir_entries:
                if entry.name.startswith('.'):
                    continue
                try:
                    cid = validate_conversation_id(entry.name)
                except ValueError:
                    continue
                if verify_content:
                    meta, _, code, err_msg = self._inspect_conversation_archive(cid)
                else:
                    meta, code, err_msg = self._inspect_conversation_metadata_only(cid)
                if meta is not None:
                    row = meta.to_dict()
                else:
                    row = {
                        'conversation_id': cid,
                        'format': '',
                        'title': cid,
                        'content_sha256': '',
                        'byte_size': 0,
                        'source_path': '',
                        'imported_at': '',
                    }
                if verify_content:
                    row['integrity_valid'] = code is None
                    row['integrity_status'] = 'verified' if code is None else 'corrupt'
                else:
                    row['integrity_valid'] = None if code is None else False
                    row['integrity_status'] = 'unverified' if code is None else 'corrupt'
                row['integrity_error'] = err_msg
                items.append(row)
            return items

        items = self._read_conversations_synchronized(_scan_archive)
        if not items:
            return []

        overrides = record_link_overrides or {}
        linked_by_conv: dict[str, list[str]] = {}
        unverified_linked_by_conv: dict[str, list[str]] = {}
        record_ids = sorted(set(self.list_record_ids()) | set(overrides.keys()))
        for rec_id in record_ids:
            if rec_id in overrides:
                chain_valid, linked_cids = overrides[rec_id]
                target_map = linked_by_conv if chain_valid else unverified_linked_by_conv
                for cid in sorted(linked_cids):
                    target_map.setdefault(cid, []).append(rec_id)
                continue
            try:
                validate_identifier(rec_id, 'record')
                rec_dir = self._record_dir(rec_id)
                chain_ver, parsed = self._read_chain_only_synchronized(rec_id, rec_dir)
            except (OSError, ValueError):
                continue
            links = derive_conversation_links(parsed)
            target_map = linked_by_conv if chain_ver.valid else unverified_linked_by_conv
            for cid in links['linked_ids']:
                target_map.setdefault(cid, []).append(rec_id)

        for row in items:
            row['linked_record_ids'] = linked_by_conv.get(row['conversation_id'], [])
            unverified_ids = unverified_linked_by_conv.get(row['conversation_id'], [])
            if unverified_ids:
                row['unverified_linked_record_ids'] = unverified_ids

        items.sort(key=lambda item: (str(item.get('imported_at') or ''), str(item.get('conversation_id') or '')))
        return items

    def linked_conversations(self, record_id: str) -> dict[str, Any]:
        """Return currently linked conversations and link/unlink history for one record."""
        inspected = self.inspect(record_id)
        return {
            'record_id': inspected['record_id'],
            'linked_conversations': inspected['linked_conversations'],
            'history': inspected['conversation_link_history'],
            'verification': inspected['verification'],
        }

    def _append_multi_record_entries_unlocked(
        self,
        *,
        action_label: str,
        target_ids: list[str],
        record_dirs: dict[str, Path],
        verifications: dict[str, VerificationResult],
        parsed_by_id: dict[str, list[WorkRecordEntry]],
        actor: Actor,
        entry_type: str,
        summary: str,
        details: dict[str, Any],
        producer: str,
        timestamp: str,
        all_target_ids: Sequence[str] | None = None,
        preserved_statuses: dict[str, str] | None = None,
    ) -> list[WorkRecordEntry]:
        """Two-phase multi-record append under held sorted exclusive write locks.

        Phase 0 builds and validates every entry/pending/head payload in memory.
        Phase 1 stages ``pending.json`` on every target, rolling back all staged
        ``pending.json`` files if staging fails on any target.
        Phase 2 appends ``entries.jsonl``, commits ``head.json``, and removes
        ``pending.json`` per target; on mid-commit I/O failure, unstarted
        targets' ``pending.json`` files are removed, the failing target keeps
        its ``pending.json`` for crash recovery, and the raised error explicitly
        names committed vs failed record IDs.
        """
        prepared: list[tuple[str, Path, WorkRecordEntry, bytes, dict[str, Any], dict[str, Any]]] = []
        for rid in target_ids:
            record_dir = record_dirs[rid]
            verification = verifications[rid]
            next_seq = verification.entry_count + 1
            entry = build_entry(
                record_id=rid,
                seq=next_seq,
                prev_hash=verification.head_hash,
                actor=actor,
                entry_type=entry_type,
                summary=summary,
                category='ai_assistance',
                details=details,
                producer=producer,
                attestation='system_recorded',
                timestamp=timestamp,
            )
            if any(existing.entry_id == entry.entry_id for existing in parsed_by_id[rid]):
                raise ValueError(
                    f'Work-record entry identifier {entry.entry_id!r} already exists in record {rid!r}.'
                )
            _assert_ordinary_file(record_dir / LOG_FILENAME, 'Work-record log file')
            _assert_ordinary_file(record_dir / HEAD_FILENAME, 'Work-record head checkpoint')
            _assert_ordinary_file(record_dir / PENDING_FILENAME, 'Work-record pending append record')
            serialized_line = (canonical_json(entry.to_dict()) + '\n').encode('utf-8')
            pending_payload = build_pending(
                record_id=rid,
                expected_entry_count=verification.entry_count,
                expected_head_seq=verification.head_seq,
                expected_head_hash=verification.head_hash,
                entry=entry,
            )
            head_payload = build_head(
                record_id=rid,
                entry_count=next_seq,
                head_seq=next_seq,
                head_hash=entry.content_hash,
                updated_at=entry.timestamp,
            )
            prepared.append((rid, record_dir, entry, serialized_line, pending_payload, head_payload))

        # Phase 1: stage pending.json across all targets before committing any log line.
        # Track every target whose pending.json was actually replaced (including if _fsync_dir
        # fails right after os.replace) so rollback cleans up only files created by this call.
        hint_targets = list(all_target_ids) if all_target_ids is not None else list(target_ids)
        prior_statuses = dict(preserved_statuses or {})
        hint_note = str(details.get('note') or '')
        hint_reason = str(details.get('reason') or '')
        staged: list[tuple[str, Path]] = []
        failed_stage_rid: str | None = None
        try:
            for rid, record_dir, _, _, pending_payload, _ in prepared:
                failed_stage_rid = rid
                _atomic_write_json(
                    record_dir / PENDING_FILENAME,
                    pending_payload,
                    on_replaced=lambda _rid=rid, _dir=record_dir: staged.append((_rid, _dir)),
                )
        except Exception as exc:
            cleanup_uncertain_rids: list[str] = []
            for staged_rid, staged_dir in reversed(staged):
                try:
                    (staged_dir / PENDING_FILENAME).unlink(missing_ok=True)
                    _fsync_dir(staged_dir)
                except OSError:
                    cleanup_uncertain_rids.append(staged_rid)
            if cleanup_uncertain_rids:
                cleanup_uncertain_rids.reverse()
                assert failed_stage_rid is not None
                detail = exc.strerror if isinstance(exc, OSError) and exc.strerror else str(exc)
                conv_id = str(details.get('conversation_id') or '')
                uncertain_set = set(cleanup_uncertain_rids)
                clean_unstarted_rids = [
                    r for r, *_ in prepared if r != failed_stage_rid and r not in uncertain_set
                ]
                failed_status = (
                    'pending_cleanup_uncertain'
                    if failed_stage_rid in uncertain_set
                    else 'failed_staging'
                )
                target_statuses: dict[str, str] = {
                    **prior_statuses,
                    **{r: 'unstarted' for r in clean_unstarted_rids},
                    **{r: 'pending_cleanup_uncertain' for r in cleanup_uncertain_rids},
                }
                if failed_stage_rid not in uncertain_set:
                    target_statuses[failed_stage_rid] = failed_status
                parts = [
                    f'Partial multi-record conversation {action_label} ({conv_id}): '
                    f'staging failed on {failed_stage_rid!r} ({detail});',
                ]
                if prior_statuses:
                    parts.append(f'already complete {list(prior_statuses)};')
                parts.append(
                    f'rollback could not confirm pending cleanup on {cleanup_uncertain_rids};'
                )
                if clean_unstarted_rids:
                    parts.append(f'unstarted targets {clean_unstarted_rids} were cleared;')
                parts.append(
                    f'recover target state or retry with resume=True '
                    f'({_resume_cli_hint(action_label, conv_id, hint_targets, note=hint_note, reason=hint_reason, actor=actor, cli_root=self.cli_root)}).'
                )
                raise PartialWorkRecordOperationError(
                    ' '.join(parts),
                    action=action_label,
                    conversation_id=conv_id,
                    committed_record_ids=[],
                    failed_record_id=failed_stage_rid,
                    unstarted_record_ids=clean_unstarted_rids,
                    uncertain_record_ids=cleanup_uncertain_rids,
                    failed_status=failed_status,
                    target_statuses=target_statuses,
                ) from exc
            raise

        # Phase 2: commit log -> head -> unlink(pending) -> fsync(record_dir) per target.
        committed_rids: list[str] = []
        entries_written: list[WorkRecordEntry] = []
        for idx, (rid, record_dir, entry, serialized_line, _, head_payload) in enumerate(prepared):
            log_path = record_dir / LOG_FILENAME
            head_path = record_dir / HEAD_FILENAME
            pending_path = record_dir / PENDING_FILENAME
            head_committed = False
            pending_unlinked = False
            try:
                log_fd = _open_ordinary_file(
                    log_path,
                    os.O_CREAT | os.O_WRONLY | os.O_APPEND,
                    'Work-record log file',
                    mode=0o600,
                )
                with os.fdopen(log_fd, 'ab') as log_stream:
                    if os.fstat(log_stream.fileno()).st_size == 0:
                        _fsync_dir(record_dir)
                    log_stream.write(serialized_line)
                    log_stream.flush()
                    os.fsync(log_stream.fileno())
                _atomic_write_json(head_path, head_payload)
                head_committed = True
                pending_path.unlink()
                pending_unlinked = True
                _fsync_dir(record_dir)
                committed_rids.append(rid)
                entries_written.append(entry)
            except Exception as exc:
                # Clean up staged pending.json on remaining targets and track whether each
                # target's pending intent was cleanly removed or remains uncertain on disk.
                # Because Phase 1 already staged pending.json on every target, any Phase 2
                # failure leaves pending intent or unconfirmed durability on ``rid`` (even
                # when idx == 0 fails before appending) and must raise PartialWorkRecordOperationError.
                clean_unstarted_rids: list[str] = []
                cleanup_uncertain_rids: list[str] = []
                for u_rid, unstarted_dir, _, _, _, _ in prepared[idx + 1 :]:
                    try:
                        (unstarted_dir / PENDING_FILENAME).unlink(missing_ok=True)
                        _fsync_dir(unstarted_dir)
                        clean_unstarted_rids.append(u_rid)
                    except OSError:
                        cleanup_uncertain_rids.append(u_rid)
                detail = exc.strerror if isinstance(exc, OSError) and exc.strerror else str(exc)
                conv_id = str(details.get('conversation_id') or '')
                if head_committed and pending_unlinked:
                    failed_status = 'committed_durability_uncertain'
                    failed_clause = (
                        f'{rid!r} committed log and head (pending removed), '
                        f'but final directory sync failed ({detail})'
                    )
                else:
                    failed_status = 'failed_pending_recovery'
                    failed_clause = f'failed on {rid!r} ({detail}, pending recovery)'
                target_statuses = {
                    **prior_statuses,
                    **{r: 'committed' for r in committed_rids},
                    rid: failed_status,
                    **{r: 'unstarted' for r in clean_unstarted_rids},
                    **{r: 'pending_cleanup_uncertain' for r in cleanup_uncertain_rids},
                }
                parts = [f'Partial multi-record conversation {action_label} ({conv_id}):']
                if prior_statuses:
                    parts.append(f'already complete {list(prior_statuses)};')
                if committed_rids:
                    parts.append(f'committed {committed_rids};')
                parts.append(f'{failed_clause};')
                if clean_unstarted_rids:
                    parts.append(f'unstarted targets {clean_unstarted_rids} were cleared;')
                if cleanup_uncertain_rids:
                    parts.append(
                        f'targets {cleanup_uncertain_rids} still have uncertain pending cleanup;'
                    )
                parts.append(
                    f'refresh target state after recovery or retry with resume=True '
                    f'({_resume_cli_hint(action_label, conv_id, hint_targets, note=hint_note, reason=hint_reason, actor=actor, cli_root=self.cli_root)}).'
                )
                raise PartialWorkRecordOperationError(
                    ' '.join(parts),
                    action=action_label,
                    conversation_id=conv_id,
                    committed_record_ids=committed_rids,
                    failed_record_id=rid,
                    unstarted_record_ids=clean_unstarted_rids,
                    uncertain_record_ids=cleanup_uncertain_rids,
                    failed_status=failed_status,
                    target_statuses=target_statuses,
                ) from exc

        return entries_written

    def _raise_recovery_partial_error(
        self,
        *,
        exc: OSError,
        action_label: Literal['link', 'unlink'],
        conversation_id: str,
        failed_rid: str,
        failed_dir: Path,
        had_pending: bool,
        all_target_ids: Sequence[str],
        record_dirs: dict[str, Path],
        already_complete_ids: Sequence[str],
        already_status: Literal['already_linked', 'already_unlinked'],
        outstanding_ids: Sequence[str],
        recovered_rids: Sequence[str],
        remaining_ids: Sequence[str],
        actor: Actor,
        note: str = '',
        reason: str = '',
    ) -> NoReturn:
        """Surface target statuses and a runnable resume hint when pending recovery fails on disk."""
        detail = exc.strerror if exc.strerror else str(exc)
        try:
            pending_still_exists = _lstat_optional(failed_dir / PENDING_FILENAME) is not None
            head_exists = _lstat_optional(failed_dir / HEAD_FILENAME) is not None
        except OSError:
            pending_still_exists = True
            head_exists = False
        if had_pending and not pending_still_exists and head_exists:
            failed_status = 'committed_durability_uncertain'
            failed_clause = (
                f'pending recovery on {failed_rid!r} updated head and removed pending, '
                f'but final directory sync failed ({detail})'
            )
        elif had_pending and not pending_still_exists:
            failed_status = 'pending_cleanup_uncertain'
            failed_clause = (
                f'pending recovery on {failed_rid!r} removed pending, '
                f'but final directory sync failed ({detail})'
            )
        else:
            failed_status = 'failed_pending_recovery'
            failed_clause = f'pending recovery failed on {failed_rid!r} ({detail})'

        recovered_set = set(recovered_rids)
        recovered_outstanding = [r for r in outstanding_ids if r in recovered_set]
        clean_unstarted_rids = [r for r in outstanding_ids if r not in recovered_set]
        remaining_pending_rids: list[str] = []
        for rem_rid in remaining_ids:
            try:
                has_rem_pending = _lstat_optional(record_dirs[rem_rid] / PENDING_FILENAME) is not None
            except OSError:
                has_rem_pending = True
            if has_rem_pending:
                remaining_pending_rids.append(rem_rid)
            else:
                clean_unstarted_rids.append(rem_rid)

        target_statuses: dict[str, str] = {
            **{r: already_status for r in already_complete_ids},
            **{r: 'recovered' for r in recovered_outstanding},
            **{r: 'unstarted' for r in clean_unstarted_rids},
            **{r: 'pending_recovery' for r in remaining_pending_rids},
            failed_rid: failed_status,
        }
        parts = [f'Partial multi-record conversation {action_label} ({conversation_id}):']
        if already_complete_ids:
            parts.append(f'already complete {list(already_complete_ids)};')
        if recovered_outstanding:
            parts.append(f'recovered prior pending state on {recovered_outstanding};')
        parts.append(f'{failed_clause};')
        if clean_unstarted_rids:
            parts.append(f'unstarted targets {clean_unstarted_rids} were not modified;')
        if remaining_pending_rids:
            parts.append(f'remaining targets {remaining_pending_rids} still have pending recovery;')
        parts.append(
            f'refresh target state after recovery or retry with resume=True '
            f'({_resume_cli_hint(action_label, conversation_id, all_target_ids, note=note, reason=reason, actor=actor, cli_root=self.cli_root)}).'
        )
        raise PartialWorkRecordOperationError(
            ' '.join(parts),
            action=action_label,
            conversation_id=conversation_id,
            committed_record_ids=[],
            failed_record_id=failed_rid,
            unstarted_record_ids=clean_unstarted_rids,
            uncertain_record_ids=remaining_pending_rids,
            failed_status=failed_status,
            target_statuses=target_statuses,
        ) from exc

    def link_conversation(
        self,
        conversation_id: str,
        record_ids: Sequence[str],
        *,
        actor: Actor | dict[str, Any] | None = None,
        producer: str = 'work_record',
        note: str = '',
        timestamp: str | None = None,
        resume: bool = False,
    ) -> dict[str, Any]:
        """Preflight all targets, stage pending records, and append ``conversation_linked`` under sorted locks.

        When ``resume=True``, recovers any staged pending record on each target under lock,
        skips targets already linked after recovery (avoiding duplicates), and appends only
        to still-outstanding targets.
        """
        cleaned_cid = validate_conversation_id(conversation_id)
        target_ids = _normalize_record_ids(record_ids)
        resolved_actor = Actor.from_dict(actor) if actor is not None else Actor.user()
        cleaned_producer = validate_producer(producer)
        cleaned_note = validate_link_note(note, 'Link note')
        event_timestamp = validate_timestamp(timestamp, 'Entry timestamp') if timestamp is not None else utc_now()

        conv = self.get_conversation(cleaned_cid)
        record_dirs = {rid: self._record_dir(rid) for rid in target_ids}
        self._assert_distinct_record_dirs(target_ids, record_dirs)

        # Read-only preflight before acquiring write locks so rejected targets never create empty lock dirs.
        for rid in target_ids:
            if _lstat_optional(record_dirs[rid]) is not None:
                verification, parsed = self._read_and_verify_synchronized(rid, record_dirs[rid])
                if not verification.valid:
                    first_msg = verification.issues[0].message if verification.issues else 'Hash-chain verification failed.'
                    raise WorkRecordIntegrityError(
                        f'Cannot link conversation to tampered work record {rid!r}: {first_msg}',
                        verification=verification,
                    )
                if not resume and cleaned_cid in derive_conversation_links(parsed)['linked_ids']:
                    raise ValueError(
                        f'Conversation {cleaned_cid} is already linked to work record {rid!r}.'
                    )

        held_lock_inodes: set[tuple[int, int]] = set()
        with contextlib.ExitStack() as stack:
            # Lock in canonical case-insensitive-safe global order so concurrent multi-project links cannot deadlock.
            for rid in sorted(target_ids, key=_record_lock_sort_key):
                stack.enter_context(self._write_lock(record_dirs[rid], held_lock_inodes=held_lock_inodes))

            # Re-verify archived copy and preflight EVERY target record under exclusive locks.
            conv = self.get_conversation(cleaned_cid)
            verifications: dict[str, VerificationResult] = {}
            parsed_by_id: dict[str, list[WorkRecordEntry]] = {}
            already_linked_ids: list[str] = []
            outstanding_ids: list[str] = []
            recovered_rids: list[str] = []
            for idx, rid in enumerate(target_ids):
                had_pending = False
                try:
                    had_pending = _lstat_optional(record_dirs[rid] / PENDING_FILENAME) is not None
                    verification, parsed = self._recover_pending_unlocked(rid, record_dirs[rid])
                except OSError as exc:
                    if had_pending or recovered_rids:
                        self._raise_recovery_partial_error(
                            exc=exc,
                            action_label='link',
                            conversation_id=cleaned_cid,
                            failed_rid=rid,
                            failed_dir=record_dirs[rid],
                            had_pending=had_pending,
                            all_target_ids=target_ids,
                            record_dirs=record_dirs,
                            already_complete_ids=already_linked_ids,
                            already_status='already_linked',
                            outstanding_ids=outstanding_ids,
                            recovered_rids=recovered_rids,
                            remaining_ids=target_ids[idx + 1 :],
                            actor=resolved_actor,
                            note=cleaned_note,
                        )
                    raise
                if had_pending:
                    recovered_rids.append(rid)
                links = derive_conversation_links(parsed)
                if cleaned_cid in links['linked_ids']:
                    if not resume:
                        raise ValueError(
                            f'Conversation {cleaned_cid} is already linked to work record {rid!r}.'
                        )
                    already_linked_ids.append(rid)
                    continue
                verifications[rid] = verification
                parsed_by_id[rid] = parsed
                outstanding_ids.append(rid)

            entries_written: list[WorkRecordEntry] = []
            if outstanding_ids:
                fmt_label = conversation_format_label(conv.format)
                summary_candidate = f'Linked {fmt_label}: {conv.title} ({conv.conversation_id})'
                if len(summary_candidate) > MAX_SUMMARY:
                    summary_candidate = summary_candidate[: MAX_SUMMARY - 1].rstrip() + '…'

                details: dict[str, Any] = {
                    'conversation_id': conv.conversation_id,
                    'format': conv.format,
                    'title': conv.title,
                    'content_sha256': conv.content_sha256,
                    'byte_size': conv.byte_size,
                    'source_path': conv.source_path,
                    'imported_at': conv.imported_at,
                    'source_session_id': conv.source_session_id,
                    'turn_count': conv.turn_count,
                    'user_prompt_count': conv.user_prompt_count,
                    'assistant_response_count': conv.assistant_response_count,
                    'archive_relpath': f'{CONVERSATIONS_DIRNAME}/{conv.conversation_id}/{CONVERSATION_RAW_FILENAME}',
                }
                if cleaned_note:
                    details['note'] = cleaned_note

                entries_written = self._append_multi_record_entries_unlocked(
                    action_label='link',
                    target_ids=outstanding_ids,
                    record_dirs=record_dirs,
                    verifications=verifications,
                    parsed_by_id=parsed_by_id,
                    actor=resolved_actor,
                    entry_type='conversation_linked',
                    summary=summary_candidate,
                    details=details,
                    producer=cleaned_producer,
                    timestamp=event_timestamp,
                    all_target_ids=target_ids,
                    preserved_statuses={rid: 'already_linked' for rid in already_linked_ids},
                )

        target_statuses = {
            **{rid: 'already_linked' for rid in already_linked_ids},
            **{rid: 'linked' for rid in outstanding_ids},
        }
        return {
            'conversation': conv.to_dict(),
            'linked_record_ids': outstanding_ids,
            'already_linked_record_ids': already_linked_ids,
            'target_statuses': target_statuses,
            'entries': [entry.to_dict() for entry in entries_written],
        }

    def unlink_conversation(
        self,
        conversation_id: str,
        record_ids: Sequence[str],
        *,
        actor: Actor | dict[str, Any] | None = None,
        producer: str = 'work_record',
        reason: str = '',
        timestamp: str | None = None,
        resume: bool = False,
    ) -> dict[str, Any]:
        """Preflight all targets, stage pending records, and append ``conversation_unlinked`` without deleting archive.

        When ``resume=True``, recovers any staged pending record on each existing target under lock,
        skips targets already unlinked after recovery, and unlinks only still-linked targets.
        """
        cleaned_cid = validate_conversation_id(conversation_id)
        target_ids = _normalize_record_ids(record_ids)
        resolved_actor = Actor.from_dict(actor) if actor is not None else Actor.user()
        cleaned_producer = validate_producer(producer)
        cleaned_reason = validate_link_note(reason, 'Unlink reason')
        event_timestamp = validate_timestamp(timestamp, 'Entry timestamp') if timestamp is not None else utc_now()

        conv = self.get_conversation(cleaned_cid)
        record_dirs = {rid: self._record_dir(rid) for rid in target_ids}
        self._assert_distinct_record_dirs(target_ids, record_dirs)

        # Read-only preflight before acquiring write locks so unlinked/missing targets never create empty lock dirs.
        lock_candidates: list[str] = []
        missing_targets: set[str] = set()
        for rid in target_ids:
            if _lstat_optional(record_dirs[rid]) is None:
                if not resume:
                    raise ValueError(
                        f'Conversation {cleaned_cid} is not currently linked to work record {rid!r}.'
                    )
                missing_targets.add(rid)
                continue
            verification, parsed = self._read_and_verify_synchronized(rid, record_dirs[rid])
            if not verification.valid:
                first_msg = verification.issues[0].message if verification.issues else 'Hash-chain verification failed.'
                raise WorkRecordIntegrityError(
                    f'Cannot unlink conversation on tampered work record {rid!r}: {first_msg}',
                    verification=verification,
                )
            if not resume and cleaned_cid not in derive_conversation_links(parsed)['linked_ids']:
                raise ValueError(
                    f'Conversation {cleaned_cid} is not currently linked to work record {rid!r}.'
                )
            lock_candidates.append(rid)

        already_unlinked_ids: list[str] = [rid for rid in target_ids if rid in missing_targets]
        outstanding_ids: list[str] = []
        entries_written: list[WorkRecordEntry] = []

        held_lock_inodes: set[tuple[int, int]] = set()
        with contextlib.ExitStack() as stack:
            for rid in sorted(lock_candidates, key=_record_lock_sort_key):
                stack.enter_context(self._write_lock(record_dirs[rid], held_lock_inodes=held_lock_inodes))

            conv = self.get_conversation(cleaned_cid)
            verifications: dict[str, VerificationResult] = {}
            parsed_by_id: dict[str, list[WorkRecordEntry]] = {}
            recovered_rids: list[str] = []
            for idx, rid in enumerate(lock_candidates):
                had_pending = False
                try:
                    had_pending = _lstat_optional(record_dirs[rid] / PENDING_FILENAME) is not None
                    verification, parsed = self._recover_pending_unlocked(rid, record_dirs[rid])
                except OSError as exc:
                    if had_pending or recovered_rids:
                        self._raise_recovery_partial_error(
                            exc=exc,
                            action_label='unlink',
                            conversation_id=cleaned_cid,
                            failed_rid=rid,
                            failed_dir=record_dirs[rid],
                            had_pending=had_pending,
                            all_target_ids=target_ids,
                            record_dirs=record_dirs,
                            already_complete_ids=already_unlinked_ids,
                            already_status='already_unlinked',
                            outstanding_ids=outstanding_ids,
                            recovered_rids=recovered_rids,
                            remaining_ids=lock_candidates[idx + 1 :],
                            actor=resolved_actor,
                            reason=cleaned_reason,
                        )
                    raise
                if had_pending:
                    recovered_rids.append(rid)
                links = derive_conversation_links(parsed)
                if cleaned_cid not in links['linked_ids']:
                    if not resume:
                        raise ValueError(
                            f'Conversation {cleaned_cid} is not currently linked to work record {rid!r}.'
                        )
                    already_unlinked_ids.append(rid)
                    continue
                verifications[rid] = verification
                parsed_by_id[rid] = parsed
                outstanding_ids.append(rid)

            if outstanding_ids:
                fmt_label = conversation_format_label(conv.format)
                summary_candidate = (
                    f'Unlinked {fmt_label}: {conv.title} ({conv.conversation_id}). '
                    'Archived transcript copy remains intact.'
                )
                if len(summary_candidate) > MAX_SUMMARY:
                    summary_candidate = summary_candidate[: MAX_SUMMARY - 1].rstrip() + '…'

                details: dict[str, Any] = {
                    'conversation_id': conv.conversation_id,
                    'format': conv.format,
                    'title': conv.title,
                    'content_sha256': conv.content_sha256,
                    'archived_copy_retained': True,
                }
                if cleaned_reason:
                    details['reason'] = cleaned_reason

                entries_written = self._append_multi_record_entries_unlocked(
                    action_label='unlink',
                    target_ids=outstanding_ids,
                    record_dirs=record_dirs,
                    verifications=verifications,
                    parsed_by_id=parsed_by_id,
                    actor=resolved_actor,
                    entry_type='conversation_unlinked',
                    summary=summary_candidate,
                    details=details,
                    producer=cleaned_producer,
                    timestamp=event_timestamp,
                    all_target_ids=target_ids,
                    preserved_statuses={rid: 'already_unlinked' for rid in already_unlinked_ids},
                )

        target_statuses = {
            **{rid: 'already_unlinked' for rid in already_unlinked_ids},
            **{rid: 'unlinked' for rid in outstanding_ids},
        }
        return {
            'conversation': conv.to_dict(),
            'unlinked_record_ids': outstanding_ids,
            'already_unlinked_record_ids': already_unlinked_ids,
            'target_statuses': target_statuses,
            'entries': [entry.to_dict() for entry in entries_written],
            'archived_copy_retained': True,
        }

    def _load_linked_conversations_for_export(
        self,
        entries: list[WorkRecordEntry],
        *,
        link_issues_by_seq: dict[int, str] | None = None,
    ) -> list[LinkedConversationExport]:
        links = derive_conversation_links(entries)
        if not links['linked']:
            return []
        issue_map = link_issues_by_seq or {}

        def _load_all(_conv_root: Path) -> list[LinkedConversationExport]:
            exports: list[LinkedConversationExport] = []
            for item in links['linked']:
                cid = item['conversation_id']
                expected_sha = item.get('content_sha256') or None
                expected_size = item.get('byte_size') if is_strict_int(item.get('byte_size')) and item['byte_size'] > 0 else None
                expected_fmt = item.get('format') if isinstance(item.get('format'), str) and item.get('format') else None
                expected_src = item.get('source_path') if isinstance(item.get('source_path'), str) and item.get('source_path') else None
                expected_imp = item.get('imported_at') if isinstance(item.get('imported_at'), str) and item.get('imported_at') else None
                meta, raw_bytes, code, err_msg = self._inspect_conversation_archive(
                    cid,
                    expected_sha256=expected_sha,
                    expected_byte_size=expected_size,
                    expected_format=expected_fmt,
                    expected_source_path=expected_src,
                    expected_imported_at=expected_imp,
                )
                linked_seq = item.get('linked_seq')
                link_issue = issue_map.get(linked_seq) if is_strict_int(linked_seq) else None
                parsed_conv = None
                integrity_error = err_msg or link_issue or ''
                if code is None and raw_bytes is not None:
                    expected_fmt = (meta.format if meta is not None else item.get('format')) or 'auto'
                    try:
                        parsed_conv = detect_and_parse_transcript(raw_bytes, fmt=expected_fmt)
                    except ValueError as exc:
                        if not integrity_error:
                            integrity_error = f'Archived transcript could not be parsed: {exc}'

                exports.append(
                    LinkedConversationExport(
                        conversation_id=cid,
                        format=(meta.format if meta is not None else item.get('format') or ''),
                        title=item.get('title') or (meta.title if meta is not None else cid),
                        source_path=item.get('source_path') or (meta.source_path if meta is not None else ''),
                        content_sha256=item.get('content_sha256') or (meta.content_sha256 if meta is not None else ''),
                        byte_size=(
                            item['byte_size']
                            if is_strict_int(item.get('byte_size')) and item['byte_size'] > 0
                            else (meta.byte_size if meta is not None else 0)
                        ),
                        imported_at=item.get('imported_at') or (meta.imported_at if meta is not None else ''),
                        linked_at=item.get('linked_at') or '',
                        linked_seq=item.get('linked_seq') or 0,
                        linked_by=item.get('linked_by') or 'Author',
                        link_note=item.get('note') or '',
                        source_session_id=item.get('source_session_id') or (meta.source_session_id if meta is not None else ''),
                        parsed=parsed_conv,
                        integrity_error=integrity_error,
                        linked_entry_id=item.get('linked_entry_id') or '',
                    )
                )
            return exports

        return self._read_conversations_synchronized(_load_all)

    # ------------------------------------------------------------------
    # Visible export redactions (append-only) & explicit record deletion
    # ------------------------------------------------------------------

    def redact_entry(
        self,
        record_id: str,
        *,
        entry_id: str,
        field: str,
        start: int,
        end: int,
        reason: str = '',
        export_scope: str = GLOBAL_EXPORT_SCOPE,
        actor: Actor | dict[str, Any] | None = None,
        producer: str = 'work_record',
        timestamp: str | None = None,
    ) -> WorkRecordEntry:
        """Append a hash-chained visible redaction targeting an exact span on an existing entry."""
        cleaned_record_id = validate_identifier(record_id, 'record')
        cleaned_entry_id = validate_identifier(entry_id, 'entry')
        cleaned_field = validate_entry_field_name(field)
        if not is_strict_int(start) or not is_strict_int(end) or start < 0 or end <= start:
            raise ValueError('Redaction start and end offsets must be integers with 0 <= start < end.')
        cleaned_reason = validate_redaction_reason(reason)
        cleaned_scope = validate_export_scope(export_scope, allow_empty=True)
        resolved_actor = Actor.from_dict(actor) if actor is not None else Actor.user()
        cleaned_producer = validate_producer(producer)
        if timestamp is not None:
            validate_timestamp(timestamp, 'Entry timestamp')

        record_dir = self._record_dir(cleaned_record_id)
        _assert_ordinary_dir(record_dir, 'Work-record directory')
        if _lstat_optional(record_dir) is None or not _has_record_files(record_dir):
            raise ValueError(
                f'Work record {cleaned_record_id!r} has no entries yet; entry {cleaned_entry_id!r} was not found.'
            )

        with self._write_lock(record_dir):
            verification, parsed = self._recover_pending_unlocked(cleaned_record_id, record_dir)
            target_entry = next((item for item in parsed if item.entry_id == cleaned_entry_id), None)
            if target_entry is None:
                raise ValueError(f'Entry {cleaned_entry_id!r} was not found in work record {cleaned_record_id!r}.')

            target_text = resolve_entry_field_text(target_entry, cleaned_field)
            valid_start, valid_end = validate_char_range(start, end, target_text)
            digest = span_sha256(target_text[valid_start:valid_end])

            scope_phrase = 'all exports' if cleaned_scope == GLOBAL_EXPORT_SCOPE else f'export scope {cleaned_scope!r}'
            summary_candidate = (
                f'Redacted span [{valid_start}:{valid_end}] of entry #{target_entry.seq} '
                f'({target_entry.entry_id}, {cleaned_field}) for {scope_phrase}.'
            )
            if cleaned_reason:
                summary_candidate = f'{summary_candidate} Reason: {cleaned_reason}'
            if len(summary_candidate) > MAX_SUMMARY:
                summary_candidate = summary_candidate[: MAX_SUMMARY - 1].rstrip() + '…'

            details: dict[str, Any] = {
                'target_kind': 'entry',
                'entry_id': target_entry.entry_id,
                'target_seq': target_entry.seq,
                'field': cleaned_field,
                'start': valid_start,
                'end': valid_end,
                'span_length': valid_end - valid_start,
                'span_sha256': digest,
                'export_scope': cleaned_scope,
            }
            if cleaned_reason:
                details['reason'] = cleaned_reason

            return self._append_entry_unlocked(
                cleaned_record_id,
                record_dir,
                verification,
                parsed,
                actor=resolved_actor,
                entry_type='redaction',
                category='record_event',
                attestation='user_attested' if resolved_actor.kind == 'user' else 'system_recorded',
                producer=cleaned_producer,
                summary=summary_candidate,
                details=details,
                timestamp=timestamp,
            )

    def redact_conversation_turn(
        self,
        record_id: str,
        *,
        conversation_id: str,
        turn_index: int,
        start: int,
        end: int,
        field: str = 'text',
        reason: str = '',
        export_scope: str = GLOBAL_EXPORT_SCOPE,
        actor: Actor | dict[str, Any] | None = None,
        producer: str = 'work_record',
        timestamp: str | None = None,
    ) -> WorkRecordEntry:
        """Append a hash-chained visible redaction targeting an exact span on a linked conversation turn."""
        cleaned_record_id = validate_identifier(record_id, 'record')
        cleaned_cid = validate_conversation_id(conversation_id)
        if not is_strict_int(turn_index) or turn_index < 1:
            raise ValueError('Conversation turn index must be a positive integer (1-based).')
        cleaned_field = validate_turn_field_name(field)
        if not is_strict_int(start) or not is_strict_int(end) or start < 0 or end <= start:
            raise ValueError('Redaction start and end offsets must be integers with 0 <= start < end.')
        cleaned_reason = validate_redaction_reason(reason)
        cleaned_scope = validate_export_scope(export_scope, allow_empty=True)
        resolved_actor = Actor.from_dict(actor) if actor is not None else Actor.user()
        cleaned_producer = validate_producer(producer)
        if timestamp is not None:
            validate_timestamp(timestamp, 'Entry timestamp')

        record_dir = self._record_dir(cleaned_record_id)
        _assert_ordinary_dir(record_dir, 'Work-record directory')
        if _lstat_optional(record_dir) is None or not _has_record_files(record_dir):
            raise ValueError(
                f'Work record {cleaned_record_id!r} has no entries yet; conversation {cleaned_cid!r} is not linked.'
            )

        with self._write_lock(record_dir):
            verification, parsed = self._recover_pending_unlocked(cleaned_record_id, record_dir)
            links = derive_conversation_links(parsed)
            link_item = next((item for item in links['linked'] if item['conversation_id'] == cleaned_cid), None)
            if link_item is None:
                raise ValueError(
                    f'Conversation {cleaned_cid!r} is not currently linked to work record {cleaned_record_id!r}.'
                )

            expected_sha = link_item.get('content_sha256') or None
            expected_size = (
                link_item['byte_size']
                if is_strict_int(link_item.get('byte_size')) and link_item['byte_size'] > 0
                else None
            )
            expected_fmt_meta = (
                link_item.get('format')
                if isinstance(link_item.get('format'), str) and link_item.get('format')
                else None
            )
            expected_src = (
                link_item.get('source_path')
                if isinstance(link_item.get('source_path'), str) and link_item.get('source_path')
                else None
            )
            expected_imp = (
                link_item.get('imported_at')
                if isinstance(link_item.get('imported_at'), str) and link_item.get('imported_at')
                else None
            )
            meta, raw_bytes, code, err_msg = self._read_conversations_synchronized(
                lambda _root: self._inspect_conversation_archive(
                    cleaned_cid,
                    expected_sha256=expected_sha,
                    expected_byte_size=expected_size,
                    expected_format=expected_fmt_meta,
                    expected_source_path=expected_src,
                    expected_imported_at=expected_imp,
                )
            )
            if code is not None or raw_bytes is None:
                raise WorkRecordIntegrityError(
                    err_msg or f'Archived conversation {cleaned_cid!r} failed integrity verification.',
                    verification=verification,
                )
            expected_fmt = (meta.format if meta is not None else link_item.get('format')) or 'auto'
            try:
                parsed_conv = detect_and_parse_transcript(raw_bytes, fmt=expected_fmt)
            except ValueError as exc:
                raise WorkRecordIntegrityError(
                    f'Archived conversation {cleaned_cid!r} could not be parsed: {exc}',
                    verification=verification,
                ) from None
            target_turn = next((turn for turn in parsed_conv.turns if turn.index == turn_index), None)
            if target_turn is None:
                if parsed_conv.turns:
                    raise ValueError(
                        f'Turn {turn_index} was not found in conversation {cleaned_cid!r} '
                        f'(valid turns: 1 to {len(parsed_conv.turns)}).'
                    )
                raise ValueError(f'Conversation {cleaned_cid!r} has no conversational turns to redact.')

            target_text = resolve_turn_field_text(target_turn, cleaned_field)
            valid_start, valid_end = validate_char_range(start, end, target_text)
            digest = span_sha256(target_text[valid_start:valid_end])

            scope_phrase = 'all exports' if cleaned_scope == GLOBAL_EXPORT_SCOPE else f'export scope {cleaned_scope!r}'
            summary_candidate = (
                f'Redacted span [{valid_start}:{valid_end}] of conversation {cleaned_cid} '
                f'turn {target_turn.index} ({cleaned_field}) for {scope_phrase}.'
            )
            if cleaned_reason:
                summary_candidate = f'{summary_candidate} Reason: {cleaned_reason}'
            if len(summary_candidate) > MAX_SUMMARY:
                summary_candidate = summary_candidate[: MAX_SUMMARY - 1].rstrip() + '…'

            details: dict[str, Any] = {
                'target_kind': 'conversation_turn',
                'conversation_id': cleaned_cid,
                'turn_index': target_turn.index,
                'turn_line_number': target_turn.line_number,
                'field': cleaned_field,
                'start': valid_start,
                'end': valid_end,
                'span_length': valid_end - valid_start,
                'span_sha256': digest,
                'export_scope': cleaned_scope,
            }
            if cleaned_reason:
                details['reason'] = cleaned_reason

            return self._append_entry_unlocked(
                cleaned_record_id,
                record_dir,
                verification,
                parsed,
                actor=resolved_actor,
                entry_type='redaction',
                category='record_event',
                attestation='user_attested' if resolved_actor.kind == 'user' else 'system_recorded',
                producer=cleaned_producer,
                summary=summary_candidate,
                details=details,
                timestamp=timestamp,
            )

    def remove_redaction(
        self,
        record_id: str,
        redaction_id: str,
        *,
        reason: str = '',
        actor: Actor | dict[str, Any] | None = None,
        producer: str = 'work_record',
        timestamp: str | None = None,
    ) -> WorkRecordEntry:
        """Append a hash-chained ``redaction_removed`` entry without editing prior chain entries."""
        cleaned_record_id = validate_identifier(record_id, 'record')
        cleaned_rid = validate_identifier(redaction_id, 'redaction')
        cleaned_reason = validate_redaction_reason(reason)
        resolved_actor = Actor.from_dict(actor) if actor is not None else Actor.user()
        cleaned_producer = validate_producer(producer)
        if timestamp is not None:
            validate_timestamp(timestamp, 'Entry timestamp')

        record_dir = self._record_dir(cleaned_record_id)
        _assert_ordinary_dir(record_dir, 'Work-record directory')
        if _lstat_optional(record_dir) is None or not _has_record_files(record_dir):
            raise ValueError(f'Redaction {cleaned_rid!r} was not found in work record {cleaned_record_id!r}.')

        with self._write_lock(record_dir):
            verification, parsed = self._recover_pending_unlocked(cleaned_record_id, record_dir)
            derived = derive_redactions(parsed)
            target = next((item for item in derived['active_objects'] if item.redaction_id == cleaned_rid), None)
            if target is None:
                raise ValueError(
                    f'Redaction {cleaned_rid!r} is not currently active in work record {cleaned_record_id!r}.'
                )

            summary_candidate = (
                f'Removed export redaction {cleaned_rid} (scope: {target.export_scope}). '
                'Prior redaction entry remains in the hash chain.'
            )
            if cleaned_reason:
                summary_candidate = f'{summary_candidate} Reason: {cleaned_reason}'
            if len(summary_candidate) > MAX_SUMMARY:
                summary_candidate = summary_candidate[: MAX_SUMMARY - 1].rstrip() + '…'

            details: dict[str, Any] = {
                'redaction_id': cleaned_rid,
                'target_kind': target.target_kind,
                'field': target.field,
                'export_scope': target.export_scope,
                'original_entry_retained': True,
            }
            if target.target_kind == 'entry':
                details['entry_id'] = target.entry_id
            else:
                details['conversation_id'] = target.conversation_id
                if target.turn_index is not None:
                    details['turn_index'] = target.turn_index
            if cleaned_reason:
                details['reason'] = cleaned_reason

            return self._append_entry_unlocked(
                cleaned_record_id,
                record_dir,
                verification,
                parsed,
                actor=resolved_actor,
                entry_type='redaction_removed',
                category='record_event',
                attestation='user_attested' if resolved_actor.kind == 'user' else 'system_recorded',
                producer=cleaned_producer,
                summary=summary_candidate,
                details=details,
                timestamp=timestamp,
            )

    def get_conversation_turns(self, record_id: str, conversation_id: str) -> dict[str, Any]:
        """Return verified normalized turns of a linked conversation for read-only span inspection."""
        cleaned_record_id = validate_identifier(record_id, 'record')
        cleaned_cid = validate_conversation_id(conversation_id)
        record_dir = self._record_dir(cleaned_record_id)
        _assert_ordinary_dir(record_dir, 'Work-record directory')
        if _lstat_optional(record_dir) is None:
            raise ValueError(f'Conversation {cleaned_cid!r} is not currently linked to work record {cleaned_record_id!r}.')

        verification, parsed = self._read_and_verify_synchronized(cleaned_record_id, record_dir)
        if not verification.valid:
            first_msg = verification.issues[0].message if verification.issues else 'Hash-chain verification failed.'
            raise WorkRecordIntegrityError(
                f'Cannot inspect turns on tampered work record {cleaned_record_id!r}: {first_msg}',
                verification=verification,
            )
        links = derive_conversation_links(parsed)
        link_item = next((item for item in links['linked'] if item['conversation_id'] == cleaned_cid), None)
        if link_item is None:
            raise ValueError(
                f'Conversation {cleaned_cid!r} is not currently linked to work record {cleaned_record_id!r}.'
            )
        expected_sha = link_item.get('content_sha256') or None
        expected_size = (
            link_item['byte_size']
            if is_strict_int(link_item.get('byte_size')) and link_item['byte_size'] > 0
            else None
        )
        expected_fmt_meta = (
            link_item.get('format')
            if isinstance(link_item.get('format'), str) and link_item.get('format')
            else None
        )
        expected_src = (
            link_item.get('source_path')
            if isinstance(link_item.get('source_path'), str) and link_item.get('source_path')
            else None
        )
        expected_imp = (
            link_item.get('imported_at')
            if isinstance(link_item.get('imported_at'), str) and link_item.get('imported_at')
            else None
        )
        meta, raw_bytes, code, err_msg = self._read_conversations_synchronized(
            lambda _root: self._inspect_conversation_archive(
                cleaned_cid,
                expected_sha256=expected_sha,
                expected_byte_size=expected_size,
                expected_format=expected_fmt_meta,
                expected_source_path=expected_src,
                expected_imported_at=expected_imp,
            )
        )
        if code == 'missing_conversation_archive':
            raise ConversationNotFoundError(err_msg or f'Archived conversation {cleaned_cid!r} was not found.')
        if code is not None or raw_bytes is None:
            raise WorkRecordIntegrityError(
                err_msg or f'Archived conversation {cleaned_cid!r} failed integrity verification.',
                verification=verification,
            )
        expected_fmt = (meta.format if meta is not None else link_item.get('format')) or 'auto'
        try:
            parsed_conv = detect_and_parse_transcript(raw_bytes, fmt=expected_fmt)
        except ValueError as exc:
            raise WorkRecordIntegrityError(
                f'Archived conversation {cleaned_cid!r} could not be parsed: {exc}',
                verification=verification,
            ) from None

        turns_payload: list[dict[str, Any]] = []
        for turn in parsed_conv.turns:
            tool_calls_payload: list[dict[str, Any]] = []
            for idx, call in enumerate(turn.tool_calls):
                has_args = 'args' in call and call['args'] is not None
                tool_calls_payload.append({
                    'index': idx,
                    'name': str(call.get('name') or 'tool'),
                    'call_id': str(call.get('call_id') or ''),
                    'args_text': normalize_redactable_text(format_tool_call_args(call['args'])) if has_args else '',
                })
            turns_payload.append({
                'index': turn.index,
                'line_number': turn.line_number,
                'speaker_role': turn.speaker_role,
                'speaker_label': turn.speaker_label,
                'record_type': turn.record_type,
                'timestamp': turn.timestamp,
                'text': normalize_redactable_text(turn.text),
                'thinking': normalize_redactable_text(turn.thinking),
                'tool_calls': tool_calls_payload,
            })
        return {
            'record_id': cleaned_record_id,
            'conversation_id': cleaned_cid,
            'title': link_item.get('title') or (meta.title if meta is not None else cleaned_cid),
            'format': (meta.format if meta is not None else link_item.get('format') or ''),
            'turn_count': len(turns_payload),
            'turns': turns_payload,
        }

    @staticmethod
    def _chain_identity_unlocked(
        record_dir: Path,
        deletable_names: Sequence[str],
    ) -> tuple[dict[str, Any], bytes | None]:
        """Compute identity hashes, log byte length, and staged seq-1 hash inside ``_write_lock``."""
        file_hashes: dict[str, str] = {}
        first_line_sha256: str | None = None
        log_byte_size: int | None = None
        pending_first_line_sha256: str | None = None
        raw_log_bytes: bytes | None = None
        for name in sorted(deletable_names):
            raw_bytes = _read_ordinary_bytes(record_dir / name, f'Work-record file {name}')
            file_hashes[name] = hashlib.sha256(raw_bytes).hexdigest()
            if name == LOG_FILENAME:
                raw_log_bytes = raw_bytes
                log_byte_size = len(raw_bytes)
                first_line = next((line for line in raw_bytes.split(b'\n') if line.strip()), None)
                if first_line is not None:
                    first_line_sha256 = hashlib.sha256(first_line).hexdigest()
            elif name == PENDING_FILENAME:
                try:
                    parsed_pending = parse_strict_json(raw_bytes.decode('utf-8'))
                except (UnicodeDecodeError, ValueError):
                    parsed_pending = None
                if isinstance(parsed_pending, dict):
                    staged_entry = parsed_pending.get('entry')
                    if (
                        isinstance(staged_entry, dict)
                        and not isinstance(staged_entry.get('seq'), bool)
                        and staged_entry.get('seq') == 1
                    ):
                        try:
                            pending_first_line_sha256 = hashlib.sha256(
                                canonical_json(staged_entry).encode('utf-8')
                            ).hexdigest()
                        except (TypeError, ValueError):
                            pending_first_line_sha256 = None
        return (
            {
                'first_line_sha256': first_line_sha256,
                'log_byte_size': log_byte_size,
                'pending_first_line_sha256': pending_first_line_sha256,
                'file_hashes': file_hashes,
            },
            raw_log_bytes,
        )

    @staticmethod
    def _matches_expected_chain(
        current_fp: dict[str, Any],
        cur_log_bytes: bytes | None,
        expected_chain: dict[str, Any],
    ) -> bool:
        """Return True iff remaining deletable files still belong to ``expected_chain``."""
        exp_first = expected_chain.get('first_line_sha256')
        exp_hashes = expected_chain.get('file_hashes')
        if not isinstance(exp_hashes, dict):
            return False
        cur_first = current_fp.get('first_line_sha256')
        cur_hashes = current_fp.get('file_hashes')
        if not isinstance(cur_hashes, dict) or not cur_hashes:
            return True
        if LOG_FILENAME in cur_hashes and cur_log_bytes is not None:
            exp_log_size = expected_chain.get('log_byte_size')
            exp_log_hash = exp_hashes.get(LOG_FILENAME)
            exp_pending_first = expected_chain.get('pending_first_line_sha256')
            if isinstance(exp_log_size, int) and not isinstance(exp_log_size, bool) and exp_log_size >= 0:
                if exp_log_size > 0 and isinstance(exp_log_hash, str):
                    if isinstance(exp_pending_first, str) and exp_pending_first:
                        if b'\n' in cur_log_bytes:
                            return (
                                cur_first == exp_pending_first
                                and len(cur_log_bytes) >= exp_log_size
                                and hashlib.sha256(cur_log_bytes[:exp_log_size]).hexdigest() == exp_log_hash
                            )
                        return cur_hashes.get(LOG_FILENAME) == exp_log_hash or (
                            PENDING_FILENAME in cur_hashes
                            and cur_hashes[PENDING_FILENAME] == exp_hashes.get(PENDING_FILENAME)
                            and len(cur_log_bytes) >= exp_log_size
                            and hashlib.sha256(cur_log_bytes[:exp_log_size]).hexdigest() == exp_log_hash
                        )
                    return (
                        len(cur_log_bytes) >= exp_log_size
                        and hashlib.sha256(cur_log_bytes[:exp_log_size]).hexdigest() == exp_log_hash
                    )
                if isinstance(exp_pending_first, str) and exp_pending_first and cur_first == exp_pending_first:
                    return True
                return (
                    set(cur_hashes.keys()).issubset(exp_hashes.keys())
                    and all(cur_hashes[name] == exp_hashes[name] for name in cur_hashes)
                )
            if LOG_FILENAME not in exp_hashes:
                return bool(
                    isinstance(exp_pending_first, str) and exp_pending_first and cur_first == exp_pending_first
                )
            if isinstance(exp_first, str) and exp_first:
                return cur_first == exp_first
            return (
                set(cur_hashes.keys()).issubset(exp_hashes.keys())
                and all(cur_hashes[name] == exp_hashes[name] for name in cur_hashes)
            )
        return (
            set(cur_hashes.keys()).issubset(exp_hashes.keys())
            and all(cur_hashes[name] == exp_hashes[name] for name in cur_hashes)
        )

    def preflight_delete_record(self, record_id: str, *, allow_missing: bool = False) -> dict[str, Any] | None:
        """Validate work-record deletion preconditions without unlinking any files.

        Returns the targeted chain identity dict when deletable chain files are
        present, or ``None`` when ``allow_missing=True`` and chain files are
        already absent.
        """
        cleaned = validate_identifier(record_id, 'record')
        record_dir = self._record_dir(cleaned)
        _assert_ordinary_dir(self.base_dir, 'Work-record store directory')
        _assert_ordinary_dir(record_dir, 'Work-record directory')
        if _lstat_optional(record_dir) is None:
            if allow_missing:
                return None
            raise ValueError(f'Work record {cleaned!r} has no stored files to delete.')
        if not _has_record_files(record_dir):
            if not allow_missing:
                raise ValueError(f'Work record {cleaned!r} has no stored files to delete.')
            with self._write_lock(record_dir):
                dir_fd = _open_ordinary_dir_fd(record_dir, 'Work-record directory', allow_missing_tail=False)
                assert dir_fd is not None
                try:
                    with os.scandir(dir_fd) as entries_iter:
                        for entry in entries_iter:
                            if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                                raise ValueError(
                                    'Work-record directory contains unexpected non-file entries and cannot be deleted.'
                                )
                            if entry.name not in _ALLOWED_RECORD_FILENAMES:
                                raise ValueError(
                                    f'Work-record directory contains unexpected entry {entry.name!r} and cannot be deleted.'
                                )
                finally:
                    os.close(dir_fd)
            return None

        with self._write_lock(record_dir):
            dir_fd = _open_ordinary_dir_fd(record_dir, 'Work-record directory', allow_missing_tail=False)
            assert dir_fd is not None
            try:
                deletable_names: list[str] = []
                with os.scandir(dir_fd) as entries_iter:
                    for entry in entries_iter:
                        if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                            raise ValueError(
                                'Work-record directory contains unexpected non-file entries and cannot be deleted.'
                            )
                        if entry.name not in _ALLOWED_RECORD_FILENAMES:
                            raise ValueError(
                                f'Work-record directory contains unexpected entry {entry.name!r} and cannot be deleted.'
                            )
                        if entry.name in _DELETABLE_RECORD_FILENAMES:
                            deletable_names.append(entry.name)
                if not deletable_names:
                    if allow_missing:
                        return None
                    raise ValueError(f'Work record {cleaned!r} has no stored files to delete.')
                chain_identity, _ = self._chain_identity_unlocked(record_dir, deletable_names)
                return chain_identity
            finally:
                os.close(dir_fd)

    def delete_record(
        self,
        record_id: str,
        *,
        confirm: bool = False,
        allow_missing: bool = False,
        expected_chain: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Explicitly delete one work record's chain files; never touches archived conversations.

        All validation, deterministic sidecar-first unlinks, and directory fsync
        happen inside ``_write_lock``. The inert ``.lock`` file is intentionally
        left in place so a concurrent writer's active flock inode can never be
        unlinked underneath it. When ``expected_chain`` is provided (e.g.,
        recovering an interrupted deletion), any replacement chain that does not
        extend the originally targeted log prefix is preserved untouched.
        """
        cleaned = validate_identifier(record_id, 'record')
        if confirm is not True:
            raise ValueError('Deleting a work record requires explicit confirmation (confirm=True).')

        record_dir = self._record_dir(cleaned)
        _assert_ordinary_dir(self.base_dir, 'Work-record store directory')
        _assert_ordinary_dir(record_dir, 'Work-record directory')
        if _lstat_optional(record_dir) is None:
            if allow_missing:
                return {
                    'record_id': cleaned,
                    'deleted': True,
                    'deleted_entry_count': 0,
                    'archived_conversations_retained': True,
                }
            raise ValueError(f'Work record {cleaned!r} has no stored files to delete.')
        if not _has_record_files(record_dir) and not allow_missing:
            raise ValueError(f'Work record {cleaned!r} has no stored files to delete.')

        deleted_entries = 0
        with self._write_lock(record_dir):
            dir_fd = _open_ordinary_dir_fd(record_dir, 'Work-record directory', allow_missing_tail=False)
            assert dir_fd is not None
            try:
                names_to_delete: list[str] = []
                has_log = False
                with os.scandir(dir_fd) as entries_iter:
                    for entry in entries_iter:
                        if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                            raise ValueError(
                                'Work-record directory contains unexpected non-file entries and cannot be deleted.'
                            )
                        if entry.name not in _ALLOWED_RECORD_FILENAMES:
                            raise ValueError(
                                f'Work-record directory contains unexpected entry {entry.name!r} and cannot be deleted.'
                            )
                        if entry.name in _DELETABLE_RECORD_FILENAMES:
                            names_to_delete.append(entry.name)
                            if entry.name == LOG_FILENAME:
                                has_log = True

                if not names_to_delete:
                    if allow_missing:
                        os.fsync(dir_fd)
                        return {
                            'record_id': cleaned,
                            'deleted': True,
                            'deleted_entry_count': 0,
                            'archived_conversations_retained': True,
                        }
                    raise ValueError(f'Work record {cleaned!r} has no stored files to delete.')

                cur_log_bytes: bytes | None = None
                if expected_chain is not None:
                    current_fp, cur_log_bytes = self._chain_identity_unlocked(record_dir, names_to_delete)
                    if not self._matches_expected_chain(current_fp, cur_log_bytes, expected_chain):
                        os.fsync(dir_fd)
                        return {
                            'record_id': cleaned,
                            'deleted': True,
                            'deleted_entry_count': 0,
                            'archived_conversations_retained': True,
                        }

                if has_log:
                    if cur_log_bytes is not None:
                        deleted_entries = sum(1 for line in cur_log_bytes.split(b'\n') if line.strip())
                    else:
                        log_path = record_dir / LOG_FILENAME
                        try:
                            raw_log = _read_ordinary_bytes(log_path, 'Work-record log file')
                            deleted_entries = sum(1 for line in raw_log.split(b'\n') if line.strip())
                        except OSError:
                            deleted_entries = 0

                # Always unlink sidecars (pending.json, head.json) before entries.jsonl so a
                # mid-crash can never leave an orphaned sidecar without its log prefix.
                ordered_deletes = [
                    name for name in (PENDING_FILENAME, HEAD_FILENAME, LOG_FILENAME) if name in names_to_delete
                ]
                for name in ordered_deletes:
                    os.unlink(name, dir_fd=dir_fd)
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)

        return {
            'record_id': cleaned,
            'deleted': True,
            'deleted_entry_count': deleted_entries,
            'archived_conversations_retained': True,
        }

    def export(
        self,
        record_id: str,
        *,
        fmt: str = 'html',
        context: ExportContext | None = None,
        export_scope: str | None = None,
    ) -> dict[str, Any]:
        """Render a readable HTML or Markdown timeline export together with verification state."""
        cleaned_fmt = fmt.strip().lower()
        if cleaned_fmt == 'md':
            cleaned_fmt = 'markdown'
        if cleaned_fmt not in ('html', 'markdown'):
            raise ValueError("Export format must be 'html' or 'markdown'.")

        raw_scope = export_scope if export_scope is not None else (context.export_scope if context else GLOBAL_EXPORT_SCOPE)
        resolved_scope = validate_export_scope(raw_scope, allow_empty=True)

        cleaned = validate_identifier(record_id, 'record')
        record_dir = self._record_dir(cleaned)
        _assert_ordinary_dir(record_dir, 'Work-record directory')
        if _lstat_optional(record_dir) is None:
            verification, parsed = verify_chain(
                cleaned,
                raw_log_bytes=None,
                raw_head_bytes=None,
                has_log_file=False,
                has_head_file=False,
            )
            linked_exports: list[LinkedConversationExport] = []
        else:
            verification, parsed = self._read_and_verify_synchronized(cleaned, record_dir)
            link_issues_by_seq = {
                issue.seq: issue.message
                for issue in verification.issues
                if issue.seq is not None and issue.code == 'invalid_conversation_link'
            }
            linked_exports = self._load_linked_conversations_for_export(
                parsed,
                link_issues_by_seq=link_issues_by_seq,
            )
            extra_issues: list[VerificationIssue] = []
            for conv in linked_exports:
                if not conv.integrity_error:
                    continue
                already_flagged = any(
                    conv.conversation_id in issue.message
                    or (
                        conv.linked_seq
                        and issue.seq == conv.linked_seq
                        and issue.code.startswith(
                            ('conversation_', 'missing_conversation_', 'invalid_conversation_')
                        )
                    )
                    for issue in verification.issues
                )
                if not already_flagged:
                    detail = (
                        conv.integrity_error
                        if conv.conversation_id in conv.integrity_error
                        else f'Conversation {conv.conversation_id!r}: {conv.integrity_error}'
                    )
                    extra_issues.append(
                        VerificationIssue(
                            code='conversation_archive_corrupt',
                            message=detail,
                            seq=conv.linked_seq or None,
                        )
                    )
            if extra_issues:
                verification = VerificationResult(
                    record_id=verification.record_id,
                    valid=False,
                    status='tampered',
                    entry_count=verification.entry_count,
                    head_seq=verification.head_seq,
                    head_hash=verification.head_hash,
                    issues=verification.issues + tuple(extra_issues),
                )

        ctx = context or ExportContext(project_id=cleaned, generated_at=utc_now(), export_scope=resolved_scope)
        ctx = ExportContext(
            project_id=ctx.project_id,
            project_title=ctx.project_title,
            parent_label=ctx.parent_label,
            ai_policy=ctx.ai_policy,
            author_label=ctx.author_label,
            generated_at=ctx.generated_at or utc_now(),
            export_scope=resolved_scope,
        )
        if is_entry_chain_tampered(verification):
            applicable_redactions: list[ActiveRedaction] = []
        else:
            rendered_conv_ids = {conv.conversation_id for conv in linked_exports if conv.parsed is not None}
            _, applicable_redactions = redactions_for_export(
                parsed,
                export_scope=resolved_scope,
                linked_conversation_ids=rendered_conv_ids,
            )
        content = (
            render_html(
                parsed,
                verification,
                context=ctx,
                linked_conversations=linked_exports,
                export_scope=resolved_scope,
            )
            if cleaned_fmt == 'html'
            else render_markdown(
                parsed,
                verification,
                context=ctx,
                linked_conversations=linked_exports,
                export_scope=resolved_scope,
            )
        )
        return {
            'record_id': cleaned,
            'format': cleaned_fmt,
            'export_scope': resolved_scope,
            'active_redaction_count': len(applicable_redactions),
            'filename': safe_export_filename(cleaned, ctx.project_title, cleaned_fmt),
            'media_type': 'text/html; charset=utf-8' if cleaned_fmt == 'html' else 'text/markdown; charset=utf-8',
            'content': content,
            'verification': verification.to_dict(),
        }

    def export_html(
        self,
        record_id: str,
        *,
        context: ExportContext | None = None,
        export_scope: str | None = None,
    ) -> str:
        return self.export(record_id, fmt='html', context=context, export_scope=export_scope)['content']

    def export_markdown(
        self,
        record_id: str,
        *,
        context: ExportContext | None = None,
        export_scope: str | None = None,
    ) -> str:
        return self.export(record_id, fmt='markdown', context=context, export_scope=export_scope)['content']
