"""Standalone byte-identical conversation archival and transcript parsing (ADR 0011).

Supports importing full Antigravity transcripts (``transcript_full.jsonl``,
rejecting compact logs whose steps carry ``truncated_fields``) and Codex
session logs (``*.jsonl``) whole, storing byte-for-byte identical copies inside
private work-record state, and rendering complete, unexcerpted turns where
author prompts are structurally and visually distinguishable from assistant
responses, harness context, and tool/system events.

This module intentionally uses Python stdlib only with zero imports from
``book_library`` internals.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
from typing import Any, Literal

from .chain import parse_strict_json
from .models import (
    SCHEMA_VERSION,
    _assert_utf8_encodable,
    is_strict_int,
    utc_now,
    validate_hex64,
    validate_line,
    validate_multiline,
    validate_timestamp,
)

CONVERSATIONS_DIRNAME = '_conversations'
CONVERSATION_RAW_FILENAME = 'transcript.jsonl'
CONVERSATION_META_FILENAME = 'meta.json'
CONVERSATION_FORMATS: tuple[str, ...] = ('antigravity', 'codex')
CONVERSATION_FORMAT_LABELS: dict[str, str] = {
    'antigravity': 'Antigravity transcript',
    'codex': 'Codex session log',
}

MAX_CONVERSATION_BYTES = 100 * 1024 * 1024  # 100 MiB safety ceiling
MAX_CONVERSATION_TITLE = 240
MAX_SOURCE_PATH = 2_000
MAX_LINK_NOTE = 2_000
_READ_CHUNK_BYTES = 256 * 1024
_MAX_NORMALIZE_DEPTH = 64
_DARWIN_ROOT_SYMLINKS: frozenset[str] = frozenset({'var', 'tmp', 'etc'})
_CODEX_HARNESS_ORIGINS: frozenset[str] = frozenset({
    'harness',
    'system',
    'developer',
    'environment',
    'runtime',
    'tool',
    'instructions',
})
UNCERTAIN_USER_HARNESS_LABEL = 'User-role message (origin uncertain — possible harness context)'

_CONV_ID_RE = re.compile(r'^conv_[a-f0-9]{24}$')

_ANTIGRAVITY_STEP_TYPES: frozenset[str] = frozenset({
    'USER_INPUT',
    'PLANNER_RESPONSE',
    'GENERIC',
    'SYSTEM_MESSAGE',
    'CHECKPOINT',
    'ERROR_MESSAGE',
})

_CODEX_TOP_TYPES: frozenset[str] = frozenset({
    'session_meta',
    'response_item',
    'event_msg',
    'turn_context',
    'compacted',
    'token_usage_record',
    'world_state',
    'inter_agent_communication_metadata',
})

_CODEX_TELEMETRY_EVENT_TYPES: frozenset[str] = frozenset({
    'token_count',
    'task_started',
    'task_complete',
    'thread_settings_applied',
    'thread_goal_updated',
})

_CODEX_HARNESS_LOWER_PREFIXES: tuple[str, ...] = (
    '<environment_context',
    '<user_instructions',
    '<heartbeat',
    '<permissions instructions',
    '<instructions>',
    '<collaboration_mode',
    '<apps_instructions',
    '<skills_instructions',
)


def _is_codex_harness_wrapper(text: str) -> bool:
    """Return True when Codex user-role text begins with a known harness-wrapper tag or header."""
    stripped = text.lstrip()
    if not stripped:
        return False
    if stripped.startswith('# AGENTS.md instructions'):
        return True
    lowered = stripped.lower()
    return any(lowered.startswith(prefix) for prefix in _CODEX_HARNESS_LOWER_PREFIXES)


def _has_codex_harness_provenance(
    payload: dict[str, Any] | None,
    item: dict[str, Any] | None = None,
) -> bool:
    """Return True when explicit non-author provenance establishes a harness-injected message."""
    for container in (payload, item):
        if not isinstance(container, dict):
            continue
        for flag_key in ('is_meta', 'synthetic', 'harness'):
            if container.get(flag_key) is True:
                return True
        for origin_key in ('origin', 'source'):
            raw_origin = container.get(origin_key)
            if isinstance(raw_origin, str) and raw_origin.strip().lower() in _CODEX_HARNESS_ORIGINS:
                return True
    return False


def _classify_codex_user_message(
    text: str,
    payload: dict[str, Any] | None,
    item: dict[str, Any] | None = None,
) -> tuple[Literal['user', 'system'], str]:
    """Classify a Codex user-role message using explicit provenance first, labeling prefix-only matches as uncertain."""
    if _has_codex_harness_provenance(payload, item=item):
        return 'system', 'Harness context (sent as user role)'
    if _is_codex_harness_wrapper(text):
        return 'user', UNCERTAIN_USER_HARNESS_LABEL
    return 'user', 'Author prompt'

EXPECTED_CONVERSATION_META_KEYS: frozenset[str] = frozenset({
    'schema_version',
    'conversation_id',
    'format',
    'content_sha256',
    'byte_size',
    'source_path',
    'raw_filename',
    'imported_at',
    'title',
    'source_session_id',
    'record_count',
    'turn_count',
    'user_prompt_count',
    'assistant_response_count',
    'tool_event_count',
    'system_event_count',
    'telemetry_record_count',
    'has_truncated_source_fields',
})


class ConversationNotFoundError(KeyError):
    """Lookup error raised when an archived conversation identifier is not found."""

    def __str__(self) -> str:
        return str(self.args[0]) if self.args else 'Archived conversation not found.'


def conversation_id_from_sha256(content_sha256: str) -> str:
    digest = validate_hex64(content_sha256, 'Conversation SHA-256 digest')
    return f'conv_{digest[:24]}'


def validate_conversation_id(value: Any) -> str:
    if not isinstance(value, str) or not _CONV_ID_RE.fullmatch(value):
        raise ValueError('Invalid conversation identifier (expected conv_<24 hex chars>).')
    return value


def validate_conversation_format(value: Any, *, allow_auto: bool = False) -> str:
    if not isinstance(value, str):
        raise ValueError("Conversation format must be 'antigravity', 'codex', or 'auto'.")
    cleaned = value.strip().lower()
    allowed = ('auto', *CONVERSATION_FORMATS) if allow_auto else CONVERSATION_FORMATS
    if cleaned not in allowed:
        choices = ', '.join(allowed)
        raise ValueError(f'Conversation format must be one of: {choices}.')
    return cleaned


def conversation_format_label(fmt: str) -> str:
    return CONVERSATION_FORMAT_LABELS.get(fmt, fmt)


def _validate_preserved_line(
    value: Any,
    label: str,
    *,
    maximum: int,
    required: bool = True,
) -> str:
    """Validate a single-line string without trimming significant leading or trailing spaces."""
    if not isinstance(value, str):
        raise ValueError(f'{label} must be text.')
    _assert_utf8_encodable(value, label)
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError(f'{label} cannot contain control characters.')
    if required and not value.strip():
        raise ValueError(f'{label} is required.')
    if len(value) > maximum:
        raise ValueError(f'{label} must be {maximum:,} characters or fewer.')
    return value


def validate_source_path_string(value: Any) -> str:
    return _validate_preserved_line(value, 'Source path', maximum=MAX_SOURCE_PATH, required=True)


def validate_conversation_title(value: Any) -> str:
    if value is None:
        return ''
    return validate_line(value, 'Conversation title', maximum=MAX_CONVERSATION_TITLE, required=False)


def validate_link_note(value: Any, label: str = 'Note') -> str:
    if value is None:
        return ''
    return validate_multiline(value, label, maximum=MAX_LINK_NOTE, required=False)


def _open_parent_dir_no_symlink(parent_path: Path, label: str) -> int:
    """Open ``parent_path`` component-by-component without traversing symbolic links."""
    dir_flags = os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0)
    nofollow_flags = dir_flags | getattr(os, 'O_NOFOLLOW', 0)
    parts = parent_path.parts
    if parent_path.is_absolute():
        cur_fd = os.open(parts[0], dir_flags)
        components = parts[1:]
        at_root = True
    else:
        cur_fd = os.open('.', dir_flags)
        components = parts
        at_root = False
    try:
        for idx, comp in enumerate(components):
            if comp in ('', '.'):
                continue
            if comp == '..':
                raise ValueError(f'{label} cannot contain parent-directory traversal ("..").')
            try:
                next_fd = os.open(comp, nofollow_flags, dir_fd=cur_fd)
            except OSError as exc:
                if (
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
                        priv_fd = os.open('private', nofollow_flags, dir_fd=cur_fd)
                        try:
                            next_fd = os.open(comp, nofollow_flags, dir_fd=priv_fd)
                        finally:
                            os.close(priv_fd)
                    else:
                        raise ValueError(f'{label} must not traverse a symbolic link.') from None
                elif exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    is_link = exc.errno == errno.ELOOP
                    if not is_link:
                        try:
                            is_link = stat.S_ISLNK(os.lstat(comp, dir_fd=cur_fd).st_mode)
                        except OSError:
                            is_link = False
                    if is_link:
                        raise ValueError(f'{label} must not traverse a symbolic link.') from None
                    raise ValueError(f'{label} must be an ordinary directory.') from None
                elif exc.errno == errno.ENOENT:
                    raise FileNotFoundError(exc.errno, exc.strerror) from None
                else:
                    raise ValueError(f'Could not inspect {label.lower()} ({exc.strerror or exc}).') from None
            os.close(cur_fd)
            cur_fd = next_fd
        return cur_fd
    except BaseException:
        os.close(cur_fd)
        raise


def read_transcript_source_file(
    source_path: Path | str,
    *,
    max_bytes: int = MAX_CONVERSATION_BYTES,
) -> tuple[bytes, str, str, str]:
    """Read a transcript source file safely without following symlinks or mutating it.

    Returns ``(raw_bytes, sha256_hex, display_source_path, raw_filename)``.
    """
    if isinstance(source_path, Path):
        raw_str = str(source_path)
    elif isinstance(source_path, str):
        raw_str = source_path
    else:
        raise ValueError('Transcript source path must be a file path.')

    if not raw_str or not raw_str.strip():
        raise ValueError('Provide a path to an Antigravity transcript or Codex session log.')
    _assert_utf8_encodable(raw_str, 'Transcript source path')
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_str):
        raise ValueError('Transcript source path cannot contain control characters.')
    if raw_str.endswith('/') or (os.sep != '/' and raw_str.endswith(os.sep)):
        raise ValueError('Transcript source path must be a file, not a directory.')

    candidate = Path(raw_str).expanduser()
    if '..' in candidate.parts:
        raise ValueError('Transcript source path cannot contain parent-directory traversal ("..").')
    leaf_name = candidate.name
    if not leaf_name or leaf_name in ('.', '..'):
        raise ValueError('Transcript source path must be a file, not a directory.')

    try:
        parent_fd = _open_parent_dir_no_symlink(candidate.parent, 'Transcript source directory')
    except FileNotFoundError:
        raise ValueError(f'Transcript file does not exist: {raw_str}') from None

    hasher = hashlib.sha256()
    chunks: list[bytes] = []
    total = 0
    fd = -1
    try:
        # Inspect leaf metadata relative to the verified no-symlink parent directory descriptor.
        try:
            link_stat = os.lstat(leaf_name, dir_fd=parent_fd)
        except FileNotFoundError:
            raise ValueError(f'Transcript file does not exist: {raw_str}') from None
        except OSError as exc:
            raise ValueError(f'Could not inspect transcript path ({exc.strerror or exc}).') from None

        if stat.S_ISLNK(link_stat.st_mode):
            raise ValueError('Transcript source path must be an ordinary file, not a symbolic link.')
        if stat.S_ISDIR(link_stat.st_mode):
            raise ValueError('Transcript source path must be a file, not a directory.')
        if not stat.S_ISREG(link_stat.st_mode):
            raise ValueError('Transcript source path must be an ordinary readable file.')
        if link_stat.st_size == 0:
            raise ValueError('Transcript file is empty.')
        if link_stat.st_size > max_bytes:
            raise ValueError(f'Transcript file exceeds maximum supported size of {max_bytes:,} bytes.')

        flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
        try:
            fd = os.open(leaf_name, flags, dir_fd=parent_fd)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.EISDIR, errno.ENXIO):
                raise ValueError('Transcript source path must be an ordinary readable file.') from None
            raise ValueError(f'Could not open transcript file ({exc.strerror or exc}).') from None

        opened_stat = os.fstat(fd)
        if not stat.S_ISREG(opened_stat.st_mode):
            raise ValueError('Transcript source path must be an ordinary readable file.')
        if opened_stat.st_size > max_bytes:
            raise ValueError(f'Transcript file exceeds maximum supported size of {max_bytes:,} bytes.')
        with os.fdopen(fd, 'rb') as stream:
            fd = -1
            while True:
                chunk = stream.read(_READ_CHUNK_BYTES)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError(f'Transcript file exceeds maximum supported size of {max_bytes:,} bytes.')
                hasher.update(chunk)
                chunks.append(chunk)
    finally:
        if fd >= 0:
            os.close(fd)
        os.close(parent_fd)

    if total == 0:
        raise ValueError('Transcript file is empty.')

    raw_bytes = b''.join(chunks)
    if candidate.is_absolute():
        recorded_path = str(candidate)
    else:
        recorded_path = str(Path.cwd() / candidate)
    recorded_path = validate_source_path_string(recorded_path)
    raw_filename = _validate_preserved_line(leaf_name, 'Filename', maximum=255, required=True)
    return raw_bytes, hasher.hexdigest(), recorded_path, raw_filename


@dataclass(frozen=True)
class ConversationTurn:
    """Single full, unexcerpted turn or event parsed from an agent transcript."""

    index: int
    line_number: int
    speaker_role: Literal['user', 'assistant', 'tool', 'system']
    speaker_label: str
    timestamp: str
    record_type: str
    text: str
    thinking: str = ''
    tool_calls: tuple[dict[str, Any], ...] = ()
    model: str = ''
    truncated_fields: tuple[str, ...] = ()
    media: tuple[dict[str, str], ...] = ()
    has_escaped_surrogates: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            'index': self.index,
            'line_number': self.line_number,
            'speaker_role': self.speaker_role,
            'speaker_label': self.speaker_label,
            'timestamp': self.timestamp,
            'record_type': self.record_type,
            'text': self.text,
            'thinking': self.thinking,
            'tool_calls': list(self.tool_calls),
            'model': self.model,
            'truncated_fields': list(self.truncated_fields),
            'media': list(self.media),
            'has_escaped_surrogates': self.has_escaped_surrogates,
        }


@dataclass(frozen=True)
class ParsedConversation:
    """Complete parsed representation of an Antigravity or Codex transcript."""

    format: Literal['antigravity', 'codex']
    source_session_id: str
    model: str
    record_count: int
    turns: tuple[ConversationTurn, ...]
    user_prompt_count: int
    assistant_response_count: int
    tool_event_count: int
    system_event_count: int
    telemetry_record_count: int
    has_truncated_source_fields: bool


@dataclass(frozen=True)
class ArchivedConversation:
    """Immutable metadata record for a byte-identical archived conversation."""

    schema_version: int
    conversation_id: str
    format: Literal['antigravity', 'codex']
    content_sha256: str
    byte_size: int
    source_path: str
    raw_filename: str
    imported_at: str
    title: str
    source_session_id: str
    record_count: int
    turn_count: int
    user_prompt_count: int
    assistant_response_count: int
    tool_event_count: int
    system_event_count: int
    telemetry_record_count: int
    has_truncated_source_fields: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            'schema_version': self.schema_version,
            'conversation_id': self.conversation_id,
            'format': self.format,
            'content_sha256': self.content_sha256,
            'byte_size': self.byte_size,
            'source_path': self.source_path,
            'raw_filename': self.raw_filename,
            'imported_at': self.imported_at,
            'title': self.title,
            'source_session_id': self.source_session_id,
            'record_count': self.record_count,
            'turn_count': self.turn_count,
            'user_prompt_count': self.user_prompt_count,
            'assistant_response_count': self.assistant_response_count,
            'tool_event_count': self.tool_event_count,
            'system_event_count': self.system_event_count,
            'telemetry_record_count': self.telemetry_record_count,
            'has_truncated_source_fields': self.has_truncated_source_fields,
        }

    @classmethod
    def from_dict(cls, raw: Any) -> ArchivedConversation:
        if not isinstance(raw, dict):
            raise ValueError('Archived conversation metadata must be a JSON object.')
        if set(raw.keys()) != EXPECTED_CONVERSATION_META_KEYS:
            raise ValueError('Archived conversation metadata has missing or unexpected fields.')
        if not is_strict_int(raw['schema_version']) or raw['schema_version'] != SCHEMA_VERSION:
            raise ValueError('Unsupported archived conversation schema version.')
        conv_id = validate_conversation_id(raw['conversation_id'])
        fmt = validate_conversation_format(raw['format'], allow_auto=False)
        digest = validate_hex64(raw['content_sha256'], 'Conversation SHA-256 digest')
        if conversation_id_from_sha256(digest) != conv_id:
            raise ValueError('Archived conversation identifier does not match its content SHA-256 digest.')
        for int_field in (
            'byte_size',
            'record_count',
            'turn_count',
            'user_prompt_count',
            'assistant_response_count',
            'tool_event_count',
            'system_event_count',
            'telemetry_record_count',
        ):
            if not is_strict_int(raw[int_field]) or raw[int_field] < 0:
                raise ValueError(f'Archived conversation field {int_field!r} must be a non-negative integer.')
        if raw['byte_size'] < 1:
            raise ValueError('Archived conversation byte_size must be positive.')
        if not isinstance(raw['has_truncated_source_fields'], bool):
            raise ValueError('Archived conversation has_truncated_source_fields must be a boolean.')
        return cls(
            schema_version=raw['schema_version'],
            conversation_id=conv_id,
            format=fmt,  # type: ignore[arg-type]
            content_sha256=digest,
            byte_size=raw['byte_size'],
            source_path=validate_source_path_string(raw['source_path']),
            raw_filename=_validate_preserved_line(raw['raw_filename'], 'Filename', maximum=255, required=True),
            imported_at=validate_timestamp(raw['imported_at'], 'Import timestamp'),
            title=validate_line(raw['title'], 'Conversation title', maximum=MAX_CONVERSATION_TITLE, required=True),
            source_session_id=validate_line(
                raw['source_session_id'], 'Source session ID', maximum=240, required=False
            ),
            record_count=raw['record_count'],
            turn_count=raw['turn_count'],
            user_prompt_count=raw['user_prompt_count'],
            assistant_response_count=raw['assistant_response_count'],
            tool_event_count=raw['tool_event_count'],
            system_event_count=raw['system_event_count'],
            telemetry_record_count=raw['telemetry_record_count'],
            has_truncated_source_fields=raw['has_truncated_source_fields'],
        )


@dataclass(frozen=True)
class LinkedConversationExport:
    """Full linked-conversation payload supplied to HTML and Markdown export renderers."""

    conversation_id: str
    format: str
    title: str
    source_path: str
    content_sha256: str
    byte_size: int
    imported_at: str
    linked_at: str
    linked_seq: int
    linked_by: str
    link_note: str = ''
    source_session_id: str = ''
    parsed: ParsedConversation | None = None
    integrity_error: str = ''
    linked_entry_id: str = ''


def _decode_jsonl_records(raw_bytes: bytes) -> list[tuple[int, dict[str, Any]]]:
    if not raw_bytes:
        raise ValueError('Conversation transcript is empty.')
    try:
        decoded = raw_bytes.decode('utf-8')
    except UnicodeDecodeError:
        raise ValueError('Conversation transcript must be valid UTF-8 JSONL.') from None

    records: list[tuple[int, dict[str, Any]]] = []
    for line_no, raw_line in enumerate(decoded.split('\n'), start=1):
        raw_line = raw_line.rstrip('\r')
        if not raw_line.strip():
            continue
        try:
            obj = parse_strict_json(raw_line, max_depth=None)
        except RecursionError:
            raise ValueError(
                f'Transcript line {line_no} exceeds maximum supported JSON nesting depth.'
            ) from None
        except ValueError as exc:
            raise ValueError(f'Transcript line {line_no} is not valid JSON ({exc}).') from None
        if not isinstance(obj, dict):
            raise ValueError(f'Transcript line {line_no} must be a JSON object.')
        records.append((line_no, obj))
    if not records:
        raise ValueError('Conversation transcript contains no JSON records.')
    return records


def _is_antigravity_record(obj: dict[str, Any]) -> bool:
    rec_type = obj.get('type')
    if isinstance(rec_type, str) and rec_type in _ANTIGRAVITY_STEP_TYPES:
        return True
    if is_strict_int(obj.get('step_index')) and isinstance(rec_type, str) and rec_type.isupper():
        return True
    return False


def _is_codex_record(obj: dict[str, Any]) -> bool:
    rec_type = obj.get('type')
    if not isinstance(rec_type, str) or rec_type not in _CODEX_TOP_TYPES:
        return False
    if rec_type == 'world_state':
        return True
    return isinstance(obj.get('payload'), dict)


def detect_transcript_format(records: list[tuple[int, dict[str, Any]]]) -> Literal['antigravity', 'codex']:
    ag_hits = sum(1 for _, obj in records if _is_antigravity_record(obj))
    codex_hits = sum(1 for _, obj in records if _is_codex_record(obj))
    if ag_hits > 0 and codex_hits == 0:
        return 'antigravity'
    if codex_hits > 0 and ag_hits == 0:
        return 'codex'
    if ag_hits > 0 and codex_hits > 0:
        raise ValueError('Transcript mixes Antigravity and Codex record schemas and cannot be imported safely.')
    raise ValueError(
        'Could not recognize transcript format as an Antigravity transcript or Codex session log.'
    )


def _contains_lone_surrogate(value: str) -> bool:
    try:
        value.encode('utf-8')
        return False
    except UnicodeEncodeError:
        return True


def _value_has_lone_surrogate(value: Any, *, _depth: int = 0) -> bool:
    if _depth > _MAX_NORMALIZE_DEPTH:
        raise RecursionError('Maximum JSON nesting depth exceeded.')
    if isinstance(value, str):
        return _contains_lone_surrogate(value)
    if isinstance(value, list):
        return any(_value_has_lone_surrogate(item, _depth=_depth + 1) for item in value)
    if isinstance(value, dict):
        return any(
            _value_has_lone_surrogate(k, _depth=_depth + 1)
            or _value_has_lone_surrogate(v, _depth=_depth + 1)
            for k, v in value.items()
        )
    return False


def _tool_calls_have_lone_surrogate(raw: Any) -> bool:
    if not isinstance(raw, list):
        return False
    for item in raw:
        if isinstance(item, dict):
            raw_name = str(item.get('name') or item.get('tool') or 'tool')
            if _contains_lone_surrogate(raw_name):
                return True
            if item.get('call_id') and _contains_lone_surrogate(str(item['call_id'])):
                return True
            args = item.get('args', item.get('arguments', item.get('input')))
            if args is not None and _value_has_lone_surrogate(args):
                return True
        elif _value_has_lone_surrogate(item):
            return True
    return False


def _media_have_lone_surrogate(raw: Any) -> bool:
    if not isinstance(raw, list):
        return False
    for entry in raw:
        if isinstance(entry, dict):
            if _contains_lone_surrogate(str(entry.get('mime_type') or '')) or _contains_lone_surrogate(
                str(entry.get('uri') or '')
            ):
                return True
    return False


def _sanitize_utf8_text(value: str) -> str:
    """Return ordinary UTF-8 unchanged; mark and escape lone UTF-16 surrogates distinctly for UTF-8 export."""
    try:
        value.encode('utf-8')
        return value
    except UnicodeEncodeError:
        return f'[non-UTF-8 escaped: {_escape_surrogate_text(value)}]'


def _escape_surrogate_text(raw: str) -> str:
    """Return a reversible UTF-8 representation of a string containing lone UTF-16 surrogates."""
    return ''.join(
        '\\\\' if ch == '\\' else (f'\\u{ord(ch):04x}' if 0xD800 <= ord(ch) <= 0xDFFF else ch)
        for ch in raw
    )


def dumps_export_json(value: Any, *, indent: int | None = 2) -> str:
    """Serialize structured JSON for UTF-8 exports while keeping lone surrogates distinct from literal escapes."""
    raw = json.dumps(value, ensure_ascii=False, indent=indent, sort_keys=True)
    try:
        raw.encode('utf-8')
        return raw
    except UnicodeEncodeError:
        # json.dumps has already escaped literal backslashes as '\\', so replacing only lone
        # UTF-16 surrogates with '\uXXXX' preserves exact JSON distinctness between a lone
        # surrogate ("\ud800") and a literal escape string ("\\ud800") while keeping valid UTF-8.
        return ''.join(
            f'\\u{ord(ch):04x}' if 0xD800 <= ord(ch) <= 0xDFFF else ch
            for ch in raw
        )


def _validate_export_json_depth(value: Any, *, _depth: int = 0) -> Any:
    """Validate nesting depth on structured JSON payloads while preserving raw strings until serialization."""
    if _depth > _MAX_NORMALIZE_DEPTH:
        raise RecursionError('Maximum JSON nesting depth exceeded.')
    if isinstance(value, list):
        for item in value:
            _validate_export_json_depth(item, _depth=_depth + 1)
    elif isinstance(value, dict):
        for item in value.values():
            _validate_export_json_depth(item, _depth=_depth + 1)
    return value


def _stringify_content(value: Any, *, _depth: int = 0, sanitize: bool = True) -> str:
    if _depth > _MAX_NORMALIZE_DEPTH:
        raise RecursionError('Maximum JSON nesting depth exceeded.')
    if value is None:
        return ''
    if isinstance(value, str):
        return _sanitize_utf8_text(value) if sanitize else value
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            part = _extract_content_part(item, _depth=_depth + 1, sanitize=sanitize)
            if part:
                parts.append(part)
        return '\n\n'.join(parts)
    if isinstance(value, dict):
        return _extract_content_part(value, _depth=_depth + 1, sanitize=sanitize)
    raw_str = str(value)
    return _sanitize_utf8_text(raw_str) if sanitize else raw_str


def _extract_content_part(item: Any, *, _depth: int = 0, sanitize: bool = True) -> str:
    if _depth > _MAX_NORMALIZE_DEPTH:
        raise RecursionError('Maximum JSON nesting depth exceeded.')
    if item is None:
        return ''
    if isinstance(item, str):
        return _sanitize_utf8_text(item) if sanitize else item
    if not isinstance(item, dict):
        validated = _validate_export_json_depth(item, _depth=_depth + 1)
        return (
            dumps_export_json(validated, indent=None)
            if sanitize
            else json.dumps(validated, ensure_ascii=False, sort_keys=True)
        )
    itype = _sanitize_utf8_text(str(item.get('type') or '')) if sanitize else str(item.get('type') or '')
    if isinstance(item.get('text'), str):
        return _sanitize_utf8_text(item['text']) if sanitize else item['text']
    if isinstance(item.get('content'), str):
        return _sanitize_utf8_text(item['content']) if sanitize else item['content']
    if isinstance(item.get('message'), str):
        return _sanitize_utf8_text(item['message']) if sanitize else item['message']
    if itype == 'encrypted_content' or 'encrypted_content' in item:
        return '[Encrypted content preserved in archived transcript]'
    if itype in ('image', 'input_image') or 'image_url' in item or 'uri' in item:
        uri = item.get('uri') or item.get('image_url') or ''
        mime = item.get('mime_type') or ''
        joined = ' '.join(p for p in (str(mime), str(uri)) if p).strip()
        detail = _sanitize_utf8_text(joined) if sanitize else joined
        return f'[Attached media: {detail}]' if detail else '[Attached media]'
    validated = _validate_export_json_depth(item, _depth=_depth + 1)
    return (
        dumps_export_json(validated, indent=None)
        if sanitize
        else json.dumps(validated, ensure_ascii=False, sort_keys=True)
    )


def _codex_message_mirror_parts(value: Any, *, _depth: int = 0) -> list[tuple[str, str]]:
    if _depth > _MAX_NORMALIZE_DEPTH:
        raise RecursionError('Maximum JSON nesting depth exceeded.')
    if value is None:
        return []
    if isinstance(value, str):
        return [('text', value)] if value else []
    if isinstance(value, list):
        parts: list[tuple[str, str]] = []
        for item in value:
            parts.extend(_codex_message_mirror_part(item, _depth=_depth + 1))
        return parts
    if isinstance(value, dict):
        return _codex_message_mirror_part(value, _depth=_depth + 1)
    validated = _validate_export_json_depth(value, _depth=_depth + 1)
    return [('json', json.dumps(validated, ensure_ascii=False, sort_keys=True))]


def _codex_message_mirror_part(item: Any, *, _depth: int = 0) -> list[tuple[str, str]]:
    if _depth > _MAX_NORMALIZE_DEPTH:
        raise RecursionError('Maximum JSON nesting depth exceeded.')
    if item is None:
        return []
    if isinstance(item, str):
        return [('text', item)] if item else []
    if not isinstance(item, dict):
        validated = _validate_export_json_depth(item, _depth=_depth + 1)
        return [('json', json.dumps(validated, ensure_ascii=False, sort_keys=True))]
    itype = str(item.get('type') or '')
    if itype == 'encrypted_content' or 'encrypted_content' in item:
        validated = _validate_export_json_depth(item, _depth=_depth + 1)
        return [('encrypted', json.dumps(validated, ensure_ascii=False, sort_keys=True))]
    if itype in ('image', 'input_image') or 'image_url' in item or 'uri' in item:
        validated = _validate_export_json_depth(item, _depth=_depth + 1)
        return [('media', json.dumps(validated, ensure_ascii=False, sort_keys=True))]
    if isinstance(item.get('text'), str):
        return [('text', item['text'])] if item['text'] else []
    if isinstance(item.get('content'), str):
        return [('text', item['content'])] if item['content'] else []
    if isinstance(item.get('message'), str):
        return [('text', item['message'])] if item['message'] else []
    validated = _validate_export_json_depth(item, _depth=_depth + 1)
    return [('json', json.dumps(validated, ensure_ascii=False, sort_keys=True))]


def _codex_message_mirror_key(value: Any) -> tuple[tuple[str, str], ...] | None:
    """Return a typed, boundary-preserving mirror key independent of display formatting.

    Adjacent text parts (plain strings and ``text``/``content``/``message`` parts such as
    ``input_text``/``output_text``) are collected per run and joined once with ``\\n\\n``
    so plain strings still match equivalent text parts in linear time, while structured
    JSON values, media, and encrypted payloads retain their exact per-part types and
    boundaries. Returns ``None`` when any part exceeds the JSON nesting depth limit so
    renderable messages are neither rejected nor falsely matched as mirrors.
    """
    try:
        parts = _codex_message_mirror_parts(value)
    except RecursionError:
        return None
    coalesced: list[tuple[str, str]] = []
    text_run: list[str] = []
    for kind, payload in parts:
        if kind == 'text':
            text_run.append(payload)
        else:
            if text_run:
                coalesced.append(('text', '\n\n'.join(text_run)))
                text_run.clear()
            coalesced.append((kind, payload))
    if text_run:
        coalesced.append(('text', '\n\n'.join(text_run)))
    return tuple(coalesced)


def _normalize_tool_calls(raw: Any) -> tuple[dict[str, Any], ...]:
    if not isinstance(raw, list):
        return ()
    calls: list[dict[str, Any]] = []
    for item in raw:
        if isinstance(item, dict):
            name = _sanitize_utf8_text(str(item.get('name') or item.get('tool') or 'tool'))
            args = item.get('args', item.get('arguments', item.get('input')))
            entry: dict[str, Any] = {'name': name}
            if args is not None:
                entry['args'] = _validate_export_json_depth(args)
            if item.get('call_id'):
                entry['call_id'] = _sanitize_utf8_text(str(item['call_id']))
            calls.append(entry)
        else:
            calls.append({'name': 'tool', 'args': _validate_export_json_depth(item)})
    return tuple(calls)


def _normalize_media(raw: Any) -> tuple[dict[str, str], ...]:
    if not isinstance(raw, list):
        return ()
    items: list[dict[str, str]] = []
    for entry in raw:
        if isinstance(entry, dict):
            items.append({
                'mime_type': _sanitize_utf8_text(str(entry.get('mime_type') or '')),
                'uri': _sanitize_utf8_text(str(entry.get('uri') or '')),
            })
    return tuple(items)


def _opt_clean_str(mapping: dict[str, Any], *keys: str, sanitize: bool = True) -> str:
    """Return the first non-empty stripped string value for ``keys``, ignoring non-string types."""
    for key in keys:
        value = mapping.get(key)
        if isinstance(value, str):
            cleaned = (_sanitize_utf8_text(value) if sanitize else value).strip()
            if cleaned:
                return cleaned
    return ''


def _parse_antigravity_records(records: list[tuple[int, dict[str, Any]]]) -> ParsedConversation:
    turns: list[ConversationTurn] = []
    model_seen = ''
    user_count = 0
    assistant_count = 0
    tool_count = 0
    system_count = 0
    has_truncated = False

    for line_no, obj in records:
        try:
            raw_rec_type = str(obj.get('type') or 'UNKNOWN')
            raw_source = _opt_clean_str(obj, 'source', sanitize=False)
            raw_timestamp = _opt_clean_str(obj, 'created_at', sanitize=False)
            raw_model = _opt_clean_str(obj, 'model', sanitize=False)
            rec_type = _sanitize_utf8_text(raw_rec_type)
            source = _opt_clean_str(obj, 'source')
            timestamp = _opt_clean_str(obj, 'created_at')
            model = _opt_clean_str(obj, 'model')
            if model and not model_seen:
                model_seen = model

            raw_content = _stringify_content(obj.get('content'), sanitize=False)
            raw_thinking = _stringify_content(obj.get('thinking'), sanitize=False)
            raw_error = _stringify_content(obj.get('error'), sanitize=False)
            content = _stringify_content(obj.get('content'))
            thinking = _stringify_content(obj.get('thinking'))
            error_text = _stringify_content(obj.get('error'))
            raw_truncated = obj.get('truncated_fields')
            turn_has_surrogates = (
                _contains_lone_surrogate(raw_rec_type)
                or _contains_lone_surrogate(raw_source)
                or _contains_lone_surrogate(raw_timestamp)
                or _contains_lone_surrogate(raw_model)
                or _contains_lone_surrogate(raw_content)
                or _contains_lone_surrogate(raw_thinking)
                or _contains_lone_surrogate(raw_error)
                or _tool_calls_have_lone_surrogate(obj.get('tool_calls'))
                or _media_have_lone_surrogate(obj.get('media'))
                or (
                    isinstance(raw_truncated, list)
                    and any(_contains_lone_surrogate(str(f)) for f in raw_truncated if f)
                )
            )
            tool_calls = _normalize_tool_calls(obj.get('tool_calls'))
            media = _normalize_media(obj.get('media'))

            raw_trunc = obj.get('truncated_fields')
            if isinstance(raw_trunc, list):
                if raw_trunc:
                    cleaned_fields = tuple(
                        _sanitize_utf8_text(str(field)).strip() for field in raw_trunc if str(field).strip()
                    )
                    truncated_fields = cleaned_fields or ('<unspecified>',)
                else:
                    truncated_fields = ()
            elif isinstance(raw_trunc, str) and raw_trunc:
                truncated_fields = (_sanitize_utf8_text(raw_trunc).strip() or '<unspecified>',)
            elif raw_trunc:
                truncated_fields = (_sanitize_utf8_text(str(raw_trunc)),)
            else:
                truncated_fields = ()
            if truncated_fields:
                raise ValueError(
                    f'Antigravity transcript line {line_no} is a compact log with truncated_fields '
                    f'({", ".join(truncated_fields)}). Conversations must be imported whole without excerpting; '
                    'import the sibling transcript_full.jsonl file instead.'
                )

            body_parts = [p for p in (content, f'Error: {error_text}' if error_text else '') if p]
            body_text = '\n\n'.join(body_parts)

            speaker_role: Literal['user', 'assistant', 'tool', 'system']
            if rec_type == 'USER_INPUT' or source.upper().startswith('USER'):
                speaker_role = 'user'
                speaker_label = 'Author prompt'
                user_count += 1
            elif rec_type == 'PLANNER_RESPONSE':
                speaker_role = 'assistant'
                speaker_label = f'Assistant response ({model})' if model else 'Assistant response'
                assistant_count += 1
            elif rec_type == 'GENERIC' and source.upper() == 'MODEL':
                speaker_role = 'tool'
                speaker_label = 'Tool / agent step'
                tool_count += 1
            elif rec_type in ('SYSTEM_MESSAGE', 'CHECKPOINT', 'ERROR_MESSAGE', 'GENERIC'):
                speaker_role = 'system'
                label_map = {
                    'SYSTEM_MESSAGE': 'System message',
                    'CHECKPOINT': 'Checkpoint',
                    'ERROR_MESSAGE': 'Error message',
                    'GENERIC': 'System event',
                }
                speaker_label = label_map[rec_type]
                system_count += 1
            else:
                speaker_role = 'system'
                speaker_label = f'Transcript record ({rec_type})'
                if not body_text and not thinking and not tool_calls:
                    validated_obj = _validate_export_json_depth(obj)
                    body_text = dumps_export_json(validated_obj, indent=None)
                    if _value_has_lone_surrogate(validated_obj):
                        turn_has_surrogates = True
                system_count += 1
        except RecursionError:
            raise ValueError(
                f'Transcript line {line_no} exceeds maximum supported JSON nesting depth.'
            ) from None

        turns.append(
            ConversationTurn(
                index=len(turns) + 1,
                line_number=line_no,
                speaker_role=speaker_role,
                speaker_label=speaker_label,
                timestamp=timestamp,
                record_type=rec_type,
                text=body_text,
                thinking=thinking,
                tool_calls=tool_calls,
                model=model,
                truncated_fields=truncated_fields,
                media=media,
                has_escaped_surrogates=turn_has_surrogates,
            )
        )

    return ParsedConversation(
        format='antigravity',
        source_session_id='',
        model=model_seen,
        record_count=len(records),
        turns=tuple(turns),
        user_prompt_count=user_count,
        assistant_response_count=assistant_count,
        tool_event_count=tool_count,
        system_event_count=system_count,
        telemetry_record_count=0,
        has_truncated_source_fields=has_truncated,
    )


def _format_codex_item_completed_tool(
    item: dict[str, Any],
) -> tuple[str, str, tuple[dict[str, Any], ...], bool]:
    raw_itype = str(item.get('type') or 'Tool')
    itype = _sanitize_utf8_text(raw_itype)
    if itype == 'CommandExecution':
        cmd = item.get('command')
        raw_cmd_str = ' '.join(str(c) for c in cmd) if isinstance(cmd, list) else str(cmd or '')
        cmd_str = _sanitize_utf8_text(raw_cmd_str)
        raw_out_src = (
            item.get('aggregated_output') or item.get('formatted_output') or item.get('stdout')
        )
        raw_out = _stringify_content(raw_out_src, sanitize=False)
        out = _stringify_content(raw_out_src)
        raw_stderr = _stringify_content(item.get('stderr'), sanitize=False)
        stderr = _stringify_content(item.get('stderr'))
        exit_code = item.get('exit_code')
        raw_exit_str = str(exit_code) if exit_code is not None else ''
        exit_str = _sanitize_utf8_text(raw_exit_str) if exit_code is not None else ''
        parts = [
            p
            for p in (
                f'Command: {cmd_str}' if cmd_str else '',
                f'Exit code: {exit_str}' if exit_code is not None else '',
                out,
                f'Stderr:\n{stderr}' if stderr else '',
            )
            if p
        ]
        has_surr = (
            _contains_lone_surrogate(raw_cmd_str)
            or _contains_lone_surrogate(raw_out)
            or _contains_lone_surrogate(raw_stderr)
            or _contains_lone_surrogate(raw_exit_str)
        )
        return 'Tool: Command execution', '\n\n'.join(parts), (), has_surr
    if itype == 'McpToolCall':
        raw_server = str(item.get('server') or '').strip()
        raw_tool = str(item.get('tool') or item.get('actionName') or 'mcp_tool').strip()
        server = _sanitize_utf8_text(raw_server)
        tool = _sanitize_utf8_text(raw_tool)
        label = f'MCP tool call: {server}/{tool}' if server else f'MCP tool call: {tool}'
        args = item.get('arguments')
        raw_result = item.get('result') if item.get('result') is not None else item.get('error')
        raw_result_text = _stringify_content(raw_result, sanitize=False)
        result_text = _stringify_content(raw_result)
        calls = (
            ({'name': f'{server}/{tool}' if server else tool, 'args': _validate_export_json_depth(args)},)
            if args is not None
            else ()
        )
        has_surr = (
            _contains_lone_surrogate(raw_server)
            or _contains_lone_surrogate(raw_tool)
            or _contains_lone_surrogate(raw_result_text)
            or (args is not None and _value_has_lone_surrogate(args))
        )
        return label, result_text, calls, has_surr
    if itype == 'FileChange':
        changes = item.get('changes')
        text = (
            dumps_export_json(_validate_export_json_depth(changes), indent=2)
            if changes is not None
            else ''
        )
        has_surr = changes is not None and _value_has_lone_surrogate(changes)
        return 'Tool: File change', text, (), has_surr
    if itype == 'WebSearch':
        raw_query = str(item.get('query') or '')
        query = _sanitize_utf8_text(raw_query)
        results = item.get('results')
        parts = [
            p
            for p in (
                f'Query: {query}' if query else '',
                (
                    dumps_export_json(_validate_export_json_depth(results), indent=2)
                    if results
                    else ''
                ),
            )
            if p
        ]
        has_surr = _contains_lone_surrogate(raw_query) or (bool(results) and _value_has_lone_surrogate(results))
        return 'Tool: Web search', '\n\n'.join(parts), (), has_surr
    validated_item = _validate_export_json_depth(item)
    return (
        f'Tool: {itype}',
        dumps_export_json(validated_item, indent=2),
        (),
        _contains_lone_surrogate(raw_itype) or _value_has_lone_surrogate(validated_item),
    )


def _parse_codex_records(records: list[tuple[int, dict[str, Any]]]) -> ParsedConversation:
    source_session_id = ''
    provider_fallback = ''
    provider_fallback_surr = False
    first_turn_model = ''
    first_turn_model_surr = False
    all_canonical_ids: set[str] = set()
    canonical_item_ids: set[tuple[str, str]] = set()
    canonical_unkeyable_message_ids: set[tuple[str, str]] = set()
    canonical_call_ids: set[str] = set()
    canonical_messages: Counter[tuple[str, tuple[tuple[str, str], ...]]] = Counter()
    canonical_unidentified_messages: Counter[tuple[str, tuple[tuple[str, str], ...]]] = Counter()
    canonical_identified_messages: Counter[tuple[str, tuple[tuple[str, str], ...]]] = Counter()
    canonical_message_keys_by_id: dict[tuple[str, str], list[tuple[str, tuple[tuple[str, str], ...]]]] = {}
    completed_mirror_keys_by_line: dict[int, tuple[tuple[str, str], ...] | None] = {}
    keyable_completed_by_id: dict[tuple[str, str], list[tuple[str, tuple[tuple[str, str], ...]]]] = {}
    canonical_web_search_queries: Counter[str] = Counter()

    # Pre-scan metadata and per-item canonical response_item counterparts so only matching mirrors are suppressed.
    for line_no, obj in records:
        rec_type = obj.get('type')
        payload = obj.get('payload')
        if not isinstance(payload, dict):
            continue
        try:
            if rec_type == 'session_meta':
                sid = _opt_clean_str(payload, 'id', 'session_id')
                if sid and not source_session_id:
                    source_session_id = sid
                raw_provider = _opt_clean_str(payload, 'model_provider', sanitize=False)
                provider = _opt_clean_str(payload, 'model_provider')
                if provider and not provider_fallback:
                    provider_fallback = provider
                    provider_fallback_surr = _contains_lone_surrogate(raw_provider)
            elif rec_type == 'turn_context':
                raw_turn_model = _opt_clean_str(payload, 'model', sanitize=False)
                turn_model = _opt_clean_str(payload, 'model')
                if turn_model and not first_turn_model:
                    first_turn_model = turn_model
                    first_turn_model_surr = _contains_lone_surrogate(raw_turn_model)
            elif rec_type == 'response_item':
                ptype = _sanitize_utf8_text(str(payload.get('type') or ''))
                canonical_kind: str | None = None
                msg_role = ''
                if ptype == 'message':
                    msg_role = _sanitize_utf8_text(str(payload.get('role') or '')).strip().lower()
                    if msg_role == 'user':
                        canonical_kind = 'UserMessage'
                    elif msg_role == 'assistant':
                        canonical_kind = 'AgentMessage'
                    else:
                        canonical_kind = 'SystemMessage'
                elif ptype == 'agent_message':
                    canonical_kind = 'AgentMessage'
                elif ptype in (
                    'function_call',
                    'function_call_output',
                    'custom_tool_call',
                    'custom_tool_call_output',
                ):
                    canonical_kind = 'ToolCall'
                elif ptype == 'web_search_call':
                    canonical_kind = 'WebSearch'
                elif ptype == 'compaction':
                    canonical_kind = 'Compaction'
                elif ptype == 'reasoning' and (
                    _stringify_content(payload.get('summary'))
                    or _stringify_content(payload.get('content'))
                ):
                    canonical_kind = 'Reasoning'
                canonical_msg_mirror_key: tuple[tuple[str, str], ...] | None = None
                is_canonical_message = ptype in ('message', 'agent_message')
                if is_canonical_message:
                    canonical_msg_mirror_key = _codex_message_mirror_key(payload.get('content'))
                item_id = _opt_clean_str(payload, 'id', sanitize=False)
                if item_id:
                    all_canonical_ids.add(item_id)
                if canonical_kind is not None and item_id:
                    canonical_item_ids.add((canonical_kind, item_id))
                    if is_canonical_message and canonical_msg_mirror_key is None:
                        canonical_unkeyable_message_ids.add((canonical_kind, item_id))
                if ptype in (
                    'function_call',
                    'function_call_output',
                    'custom_tool_call',
                    'custom_tool_call_output',
                    'web_search_call',
                ):
                    call_id = _opt_clean_str(payload, 'call_id', sanitize=False)
                    if call_id:
                        canonical_call_ids.add(call_id)
                        all_canonical_ids.add(call_id)
                canonical_msg_role: str | None = None
                if ptype == 'message' and msg_role in ('user', 'assistant'):
                    canonical_msg_role = msg_role
                elif ptype == 'agent_message':
                    canonical_msg_role = 'assistant'
                if canonical_msg_role is not None and canonical_msg_mirror_key is not None:
                    msg_mirror_entry = (canonical_msg_role, canonical_msg_mirror_key)
                    canonical_messages[msg_mirror_entry] += 1
                    if item_id and canonical_kind is not None:
                        canonical_identified_messages[msg_mirror_entry] += 1
                        canonical_message_keys_by_id.setdefault((canonical_kind, item_id), []).append(
                            msg_mirror_entry
                        )
                    else:
                        canonical_unidentified_messages[msg_mirror_entry] += 1
                elif ptype == 'web_search_call':
                    raw_action = payload.get('action')
                    ws_query = _opt_clean_str(payload, 'query', sanitize=False) or (
                        _opt_clean_str(raw_action, 'query', sanitize=False) if isinstance(raw_action, dict) else ''
                    )
                    if ws_query:
                        canonical_web_search_queries[ws_query] += 1
            elif rec_type == 'event_msg':
                if (
                    _sanitize_utf8_text(str(payload.get('type') or '')) == 'item_completed'
                    and isinstance(payload.get('item'), dict)
                ):
                    comp_item = payload['item']
                    comp_itype = _sanitize_utf8_text(str(comp_item.get('type') or ''))
                    if comp_itype in ('UserMessage', 'AgentMessage'):
                        comp_mirror_key = _codex_message_mirror_key(comp_item.get('content'))
                        completed_mirror_keys_by_line[line_no] = comp_mirror_key
                        comp_item_id = _opt_clean_str(comp_item, 'id', sanitize=False)
                        if comp_item_id and comp_mirror_key is not None:
                            comp_role = 'user' if comp_itype == 'UserMessage' else 'assistant'
                            keyable_completed_by_id.setdefault((comp_itype, comp_item_id), []).append(
                                (comp_role, comp_mirror_key)
                            )
        except RecursionError:
            raise ValueError(
                f'Transcript line {line_no} exceeds maximum supported JSON nesting depth.'
            ) from None

    turns: list[ConversationTurn] = []
    event_msg_mirrors: Counter[tuple[str, tuple[tuple[str, str], ...]]] = Counter(canonical_messages)
    item_completed_unidentified_msg_mirrors: Counter[tuple[str, tuple[tuple[str, str], ...]]] = Counter(
        canonical_unidentified_messages
    )
    item_completed_identified_msg_mirrors: Counter[tuple[str, tuple[tuple[str, str], ...]]] = Counter(
        canonical_identified_messages
    )
    for id_key, comp_entries in keyable_completed_by_id.items():
        if id_key not in canonical_item_ids or id_key in canonical_unkeyable_message_ids:
            continue
        tracked_keys = canonical_message_keys_by_id.get(id_key)
        if not tracked_keys:
            continue
        for comp_entry in comp_entries:
            if not tracked_keys:
                break
            if comp_entry in tracked_keys:
                tracked_keys.remove(comp_entry)
                consumed_entry = comp_entry
            else:
                consumed_entry = tracked_keys.pop(0)
            if item_completed_identified_msg_mirrors[consumed_entry] > 0:
                item_completed_identified_msg_mirrors[consumed_entry] -= 1
    item_completed_web_search_mirrors: Counter[str] = Counter(canonical_web_search_queries)
    first_model = first_turn_model or provider_fallback
    current_model = first_model
    current_model_surr = first_turn_model_surr if first_turn_model else provider_fallback_surr
    primary_model = ''
    user_count = 0
    assistant_count = 0
    tool_count = 0
    system_count = 0
    telemetry_count = 0

    for line_no, obj in records:
        try:
            raw_rec_type = str(obj.get('type') or '')
            raw_timestamp = str(obj.get('timestamp') or '')
            rec_type = _sanitize_utf8_text(raw_rec_type)
            timestamp = _sanitize_utf8_text(raw_timestamp)
            ts_surr = _contains_lone_surrogate(raw_timestamp)
            payload = obj.get('payload')

            if rec_type == 'turn_context':
                if isinstance(payload, dict):
                    raw_turn_model = _opt_clean_str(payload, 'model', sanitize=False)
                    turn_model = _opt_clean_str(payload, 'model')
                    if turn_model:
                        current_model = turn_model
                        current_model_surr = _contains_lone_surrogate(raw_turn_model)
                        if not primary_model:
                            primary_model = turn_model
                telemetry_count += 1
                continue

            if rec_type in (
                'session_meta',
                'token_usage_record',
                'world_state',
                'inter_agent_communication_metadata',
            ):
                telemetry_count += 1
                continue

            if rec_type == 'compacted':
                raw_msg = _stringify_content(payload.get('message'), sanitize=False) if isinstance(payload, dict) else ''
                msg = _stringify_content(payload.get('message')) if isinstance(payload, dict) else ''
                turns.append(
                    ConversationTurn(
                        index=len(turns) + 1,
                        line_number=line_no,
                        speaker_role='system',
                        speaker_label='Context compaction',
                        timestamp=timestamp,
                        record_type='compacted',
                        text=msg or 'Session context compacted in log.',
                        has_escaped_surrogates=ts_surr or _contains_lone_surrogate(raw_msg),
                    )
                )
                system_count += 1
                continue

            if rec_type == 'response_item':
                if not isinstance(payload, dict):
                    telemetry_count += 1
                    continue
                ptype = _sanitize_utf8_text(str(payload.get('type') or ''))

                if ptype == 'message':
                    raw_role = str(payload.get('role') or '').strip().lower()
                    role = _sanitize_utf8_text(raw_role)
                    raw_text = _stringify_content(payload.get('content'), sanitize=False)
                    text = _stringify_content(payload.get('content'))
                    speaker_role: Literal['user', 'assistant', 'tool', 'system']
                    if role == 'user':
                        speaker_role, speaker_label = _classify_codex_user_message(raw_text, payload)
                        if speaker_role == 'system':
                            system_count += 1
                        else:
                            user_count += 1
                    elif role == 'assistant':
                        speaker_role = 'assistant'
                        speaker_label = f'Assistant response ({current_model})' if current_model else 'Assistant response'
                        assistant_count += 1
                    else:
                        speaker_role = 'system'
                        speaker_label = f'System / {role}' if role else 'System message'
                        system_count += 1
                    turns.append(
                        ConversationTurn(
                            index=len(turns) + 1,
                            line_number=line_no,
                            speaker_role=speaker_role,
                            speaker_label=speaker_label,
                            timestamp=timestamp,
                            record_type=f'response_item.{ptype}',
                            text=text,
                            model=current_model if speaker_role == 'assistant' else '',
                            has_escaped_surrogates=(
                                ts_surr
                                or (current_model_surr if speaker_role == 'assistant' else False)
                                or _contains_lone_surrogate(raw_role)
                                or _contains_lone_surrogate(raw_text)
                            ),
                        )
                    )
                    continue

                if ptype == 'agent_message':
                    raw_author = str(payload.get('author') or '').strip()
                    raw_recipient = str(payload.get('recipient') or '').strip()
                    author = _sanitize_utf8_text(raw_author)
                    recipient = _sanitize_utf8_text(raw_recipient)
                    if author and recipient:
                        speaker_label = f'Agent message ({author} → {recipient})'
                    elif author:
                        speaker_label = f'Agent message ({author})'
                    else:
                        speaker_label = 'Agent message'
                    raw_text = _stringify_content(payload.get('content'), sanitize=False)
                    text = _stringify_content(payload.get('content'))
                    turns.append(
                        ConversationTurn(
                            index=len(turns) + 1,
                            line_number=line_no,
                            speaker_role='assistant',
                            speaker_label=speaker_label,
                            timestamp=timestamp,
                            record_type='response_item.agent_message',
                            text=text,
                            model=current_model,
                            has_escaped_surrogates=(
                                ts_surr
                                or current_model_surr
                                or _contains_lone_surrogate(raw_author)
                                or _contains_lone_surrogate(raw_recipient)
                                or _contains_lone_surrogate(raw_text)
                            ),
                        )
                    )
                    assistant_count += 1
                    continue

                if ptype in ('function_call', 'custom_tool_call'):
                    raw_name = str(payload.get('name') or 'tool')
                    name = _sanitize_utf8_text(raw_name)
                    raw_args = payload.get('arguments') if ptype == 'function_call' else payload.get('input')
                    raw_call_id = str(payload['call_id']) if payload.get('call_id') else ''
                    call_entry: dict[str, Any] = {'name': name}
                    if raw_call_id:
                        call_entry['call_id'] = _sanitize_utf8_text(raw_call_id)
                    if raw_args is not None:
                        call_entry['args'] = _validate_export_json_depth(raw_args)
                    turns.append(
                        ConversationTurn(
                            index=len(turns) + 1,
                            line_number=line_no,
                            speaker_role='tool',
                            speaker_label=f'Tool call: {name}',
                            timestamp=timestamp,
                            record_type=f'response_item.{ptype}',
                            text='',
                            tool_calls=(call_entry,),
                            has_escaped_surrogates=(
                                ts_surr
                                or _contains_lone_surrogate(raw_name)
                                or _contains_lone_surrogate(raw_call_id)
                                or (raw_args is not None and _value_has_lone_surrogate(raw_args))
                            ),
                        )
                    )
                    tool_count += 1
                    continue

                if ptype in ('function_call_output', 'custom_tool_call_output'):
                    raw_name = str(payload.get('name') or '').strip()
                    name = _sanitize_utf8_text(raw_name)
                    raw_output_text = _stringify_content(payload.get('output'), sanitize=False)
                    output_text = _stringify_content(payload.get('output'))
                    turns.append(
                        ConversationTurn(
                            index=len(turns) + 1,
                            line_number=line_no,
                            speaker_role='tool',
                            speaker_label=f'Tool output: {name}' if name else 'Tool output',
                            timestamp=timestamp,
                            record_type=f'response_item.{ptype}',
                            text=output_text,
                            has_escaped_surrogates=(
                                ts_surr
                                or _contains_lone_surrogate(raw_name)
                                or _contains_lone_surrogate(raw_output_text)
                            ),
                        )
                    )
                    tool_count += 1
                    continue

                if ptype == 'reasoning':
                    raw_summary = _stringify_content(payload.get('summary'), sanitize=False)
                    raw_content_r = _stringify_content(payload.get('content'), sanitize=False)
                    summary_text = _stringify_content(payload.get('summary'))
                    content_text = _stringify_content(payload.get('content'))
                    combined = '\n\n'.join(p for p in (summary_text, content_text) if p)
                    if combined:
                        turns.append(
                            ConversationTurn(
                                index=len(turns) + 1,
                                line_number=line_no,
                                speaker_role='assistant',
                                speaker_label='Assistant reasoning',
                                timestamp=timestamp,
                                record_type='response_item.reasoning',
                                text='',
                                thinking=combined,
                                model=current_model,
                                has_escaped_surrogates=(
                                    ts_surr
                                    or current_model_surr
                                    or _contains_lone_surrogate(raw_summary)
                                    or _contains_lone_surrogate(raw_content_r)
                                ),
                            )
                        )
                        assistant_count += 1
                    else:
                        telemetry_count += 1
                    continue

                if ptype == 'web_search_call':
                    validated_ws = _validate_export_json_depth(payload)
                    turns.append(
                        ConversationTurn(
                            index=len(turns) + 1,
                            line_number=line_no,
                            speaker_role='tool',
                            speaker_label='Tool: Web search',
                            timestamp=timestamp,
                            record_type='response_item.web_search_call',
                            text=dumps_export_json(validated_ws, indent=2),
                            has_escaped_surrogates=ts_surr or _value_has_lone_surrogate(validated_ws),
                        )
                    )
                    tool_count += 1
                    continue

                if ptype == 'compaction':
                    raw_comp_src = payload.get('message') or payload.get('content')
                    raw_comp = _stringify_content(raw_comp_src, sanitize=False)
                    turns.append(
                        ConversationTurn(
                            index=len(turns) + 1,
                            line_number=line_no,
                            speaker_role='system',
                            speaker_label='Context compaction',
                            timestamp=timestamp,
                            record_type='response_item.compaction',
                            text=_stringify_content(raw_comp_src) or 'Session context compacted in log.',
                            has_escaped_surrogates=ts_surr or _contains_lone_surrogate(raw_comp),
                        )
                    )
                    system_count += 1
                    continue

                telemetry_count += 1
                continue

            if rec_type == 'event_msg':
                if not isinstance(payload, dict):
                    telemetry_count += 1
                    continue
                ptype = _sanitize_utf8_text(str(payload.get('type') or ''))
                if ptype in _CODEX_TELEMETRY_EVENT_TYPES:
                    telemetry_count += 1
                    continue
                if ptype == 'turn_aborted':
                    raw_reason = str(payload.get('reason') or 'Turn aborted')
                    reason = _sanitize_utf8_text(raw_reason)
                    turns.append(
                        ConversationTurn(
                            index=len(turns) + 1,
                            line_number=line_no,
                            speaker_role='system',
                            speaker_label='Turn aborted',
                            timestamp=timestamp,
                            record_type='event_msg.turn_aborted',
                            text=reason,
                            has_escaped_surrogates=ts_surr or _contains_lone_surrogate(raw_reason),
                        )
                    )
                    system_count += 1
                    continue
                if ptype == 'user_message':
                    raw_msg_src = payload.get('message') or payload.get('text') or payload.get('content')
                    mirror_key = _codex_message_mirror_key(raw_msg_src)
                    if mirror_key is not None:
                        msg_key = ('user', mirror_key)
                        if event_msg_mirrors[msg_key] > 0:
                            event_msg_mirrors[msg_key] -= 1
                            telemetry_count += 1
                            continue
                    raw_text = _stringify_content(raw_msg_src, sanitize=False)
                    text = _stringify_content(raw_msg_src)
                    speaker_role, speaker_label = _classify_codex_user_message(raw_text, payload)
                    turns.append(
                        ConversationTurn(
                            index=len(turns) + 1,
                            line_number=line_no,
                            speaker_role=speaker_role,
                            speaker_label=speaker_label,
                            timestamp=timestamp,
                            record_type='event_msg.user_message',
                            text=text,
                            has_escaped_surrogates=ts_surr or _contains_lone_surrogate(raw_text),
                        )
                    )
                    if speaker_role == 'system':
                        system_count += 1
                    else:
                        user_count += 1
                    continue
                if ptype == 'agent_message':
                    raw_msg_src = payload.get('message') or payload.get('text') or payload.get('content')
                    mirror_key = _codex_message_mirror_key(raw_msg_src)
                    if mirror_key is not None:
                        msg_key = ('assistant', mirror_key)
                        if event_msg_mirrors[msg_key] > 0:
                            event_msg_mirrors[msg_key] -= 1
                            telemetry_count += 1
                            continue
                    raw_text = _stringify_content(raw_msg_src, sanitize=False)
                    text = _stringify_content(raw_msg_src)
                    turns.append(
                        ConversationTurn(
                            index=len(turns) + 1,
                            line_number=line_no,
                            speaker_role='assistant',
                            speaker_label=f'Assistant response ({current_model})' if current_model else 'Assistant response',
                            timestamp=timestamp,
                            record_type='event_msg.agent_message',
                            text=text,
                            model=current_model,
                            has_escaped_surrogates=ts_surr or current_model_surr or _contains_lone_surrogate(raw_text),
                        )
                    )
                    assistant_count += 1
                    continue
                if ptype == 'item_completed' and isinstance(payload.get('item'), dict):
                    item = payload['item']
                    item_id = _opt_clean_str(item, 'id', sanitize=False)
                    item_call_id = _opt_clean_str(item, 'call_id', sanitize=False)
                    itype = _sanitize_utf8_text(str(item.get('type') or ''))
                    completed_kind = (
                        'ToolCall'
                        if itype in ('CommandExecution', 'McpToolCall', 'FileChange', 'DynamicToolCall')
                        else itype
                    )
                    completed_msg_mirror_key: tuple[tuple[str, str], ...] | None = None
                    has_canonical_id = bool(item_id and (completed_kind, item_id) in canonical_item_ids)
                    is_unkeyable_shared_id = bool(
                        item_id and (completed_kind, item_id) in canonical_unkeyable_message_ids
                    )
                    has_other_kind_canonical_id = bool(
                        item_id and not has_canonical_id and item_id in all_canonical_ids
                    )
                    if itype in ('UserMessage', 'AgentMessage'):
                        # Explicit 4-case completion mirror contract:
                        # 1. Same-kind canonical ID exists -> suppress iff both sides are keyable
                        #    (already reserved from identified mirrors in pass 1); never fall back to text.
                        # 2. item_id belongs to a different canonical kind -> never suppress by ID and
                        #    never consult text mirror counters; retain the completion.
                        # 3. item_id is present with no canonical match -> consult ONLY canonical
                        #    messages lacking an id (never steal a canonical message with its own id).
                        # 4. item_id is absent -> consult unidentified mirrors first, then identified.
                        completed_msg_mirror_key = completed_mirror_keys_by_line.get(line_no)
                        if has_canonical_id:
                            if completed_msg_mirror_key is not None and not is_unkeyable_shared_id:
                                telemetry_count += 1
                                continue
                        elif not has_other_kind_canonical_id and completed_msg_mirror_key is not None:
                            msg_role_key = 'user' if itype == 'UserMessage' else 'assistant'
                            msg_key = (msg_role_key, completed_msg_mirror_key)
                            if item_id:
                                if item_completed_unidentified_msg_mirrors[msg_key] > 0:
                                    item_completed_unidentified_msg_mirrors[msg_key] -= 1
                                    telemetry_count += 1
                                    continue
                            else:
                                if item_completed_unidentified_msg_mirrors[msg_key] > 0:
                                    item_completed_unidentified_msg_mirrors[msg_key] -= 1
                                    telemetry_count += 1
                                    continue
                                if item_completed_identified_msg_mirrors[msg_key] > 0:
                                    item_completed_identified_msg_mirrors[msg_key] -= 1
                                    telemetry_count += 1
                                    continue
                    elif has_canonical_id:
                        telemetry_count += 1
                        continue
                    if itype == 'UserMessage':
                        try:
                            raw_text = _stringify_content(item.get('content'), sanitize=False)
                            text = _stringify_content(item.get('content'))
                        except RecursionError:
                            if has_canonical_id:
                                safe_item_id = _sanitize_utf8_text(item_id)
                                id_detail = f' (shared item ID {safe_item_id!r})' if safe_item_id else ''
                                turns.append(
                                    ConversationTurn(
                                        index=len(turns) + 1,
                                        line_number=line_no,
                                        speaker_role='system',
                                        speaker_label='Depth-limited UserMessage omitted',
                                        timestamp=timestamp,
                                        record_type='event_msg.item_completed.UserMessage.depth_limited',
                                        text=(
                                            f'Depth-limited UserMessage completion at source line {line_no}{id_detail} '
                                            f'exceeded the maximum supported JSON nesting depth ({_MAX_NORMALIZE_DEPTH}) '
                                            'and was not rendered. Sharing an item ID with a canonical turn does not '
                                            'establish that both records contain identical content; inspect the archived '
                                            'raw transcript if needed.'
                                        ),
                                        has_escaped_surrogates=ts_surr or _contains_lone_surrogate(item_id),
                                    )
                                )
                                system_count += 1
                                continue
                            raise
                        speaker_role, speaker_label = _classify_codex_user_message(raw_text, payload, item=item)
                        turns.append(
                            ConversationTurn(
                                index=len(turns) + 1,
                                line_number=line_no,
                                speaker_role=speaker_role,
                                speaker_label=speaker_label,
                                timestamp=timestamp,
                                record_type='event_msg.item_completed.UserMessage',
                                text=text,
                                has_escaped_surrogates=ts_surr or _contains_lone_surrogate(raw_text),
                            )
                        )
                        if speaker_role == 'system':
                            system_count += 1
                        else:
                            user_count += 1
                        continue
                    if itype == 'AgentMessage':
                        try:
                            raw_text = _stringify_content(item.get('content'), sanitize=False)
                            text = _stringify_content(item.get('content'))
                        except RecursionError:
                            if has_canonical_id:
                                safe_item_id = _sanitize_utf8_text(item_id)
                                id_detail = f' (shared item ID {safe_item_id!r})' if safe_item_id else ''
                                turns.append(
                                    ConversationTurn(
                                        index=len(turns) + 1,
                                        line_number=line_no,
                                        speaker_role='system',
                                        speaker_label='Depth-limited AgentMessage omitted',
                                        timestamp=timestamp,
                                        record_type='event_msg.item_completed.AgentMessage.depth_limited',
                                        text=(
                                            f'Depth-limited AgentMessage completion at source line {line_no}{id_detail} '
                                            f'exceeded the maximum supported JSON nesting depth ({_MAX_NORMALIZE_DEPTH}) '
                                            'and was not rendered. Sharing an item ID with a canonical turn does not '
                                            'establish that both records contain identical content; inspect the archived '
                                            'raw transcript if needed.'
                                        ),
                                        has_escaped_surrogates=ts_surr or _contains_lone_surrogate(item_id),
                                    )
                                )
                                system_count += 1
                                continue
                            raise
                        turns.append(
                            ConversationTurn(
                                index=len(turns) + 1,
                                line_number=line_no,
                                speaker_role='assistant',
                                speaker_label=f'Assistant response ({current_model})' if current_model else 'Assistant response',
                                timestamp=timestamp,
                                record_type='event_msg.item_completed.AgentMessage',
                                text=text,
                                model=current_model,
                                has_escaped_surrogates=ts_surr or current_model_surr or _contains_lone_surrogate(raw_text),
                            )
                        )
                        assistant_count += 1
                        continue
                    if itype == 'Plan':
                        plan_src = item.get('text') or item.get('content') or item.get('plan') or item.get('steps')
                        raw_plan_text = _stringify_content(plan_src, sanitize=False)
                        plan_text = _stringify_content(plan_src)
                        plan_has_surr = _contains_lone_surrogate(raw_plan_text)
                        if not plan_text:
                            validated_item = _validate_export_json_depth(item)
                            plan_text = dumps_export_json(validated_item, indent=2)
                            plan_has_surr = _value_has_lone_surrogate(validated_item)
                        turns.append(
                            ConversationTurn(
                                index=len(turns) + 1,
                                line_number=line_no,
                                speaker_role='assistant',
                                speaker_label=f'Assistant plan ({current_model})' if current_model else 'Assistant plan',
                                timestamp=timestamp,
                                record_type='event_msg.item_completed.Plan',
                                text=plan_text,
                                model=current_model,
                                has_escaped_surrogates=ts_surr or current_model_surr or plan_has_surr,
                            )
                        )
                        assistant_count += 1
                        continue
                    if itype in ('CommandExecution', 'McpToolCall', 'FileChange', 'WebSearch', 'DynamicToolCall'):
                        if (item_call_id and item_call_id in canonical_call_ids) or (
                            item_id and item_id in canonical_call_ids
                        ):
                            telemetry_count += 1
                            continue
                        if itype == 'WebSearch' and not has_other_kind_canonical_id:
                            ws_query = _opt_clean_str(item, 'query', sanitize=False)
                            if ws_query and item_completed_web_search_mirrors[ws_query] > 0:
                                item_completed_web_search_mirrors[ws_query] -= 1
                                telemetry_count += 1
                                continue
                        label, text, calls, tool_has_surr = _format_codex_item_completed_tool(item)
                        turns.append(
                            ConversationTurn(
                                index=len(turns) + 1,
                                line_number=line_no,
                                speaker_role='tool',
                                speaker_label=label,
                                timestamp=timestamp,
                                record_type=f'event_msg.item_completed.{itype}',
                                text=text,
                                tool_calls=calls,
                                has_escaped_surrogates=ts_surr or tool_has_surr,
                            )
                        )
                        tool_count += 1
                        continue
                    telemetry_count += 1
                    continue

                telemetry_count += 1
                continue

            # Unknown future top-level record type: preserve as system event regardless of payload shape.
            validated_obj = _validate_export_json_depth(obj)
            turns.append(
                ConversationTurn(
                    index=len(turns) + 1,
                    line_number=line_no,
                    speaker_role='system',
                    speaker_label=f'Transcript record ({rec_type or "unknown"})',
                    timestamp=timestamp,
                    record_type=rec_type or 'unknown',
                    text=dumps_export_json(validated_obj, indent=None),
                    has_escaped_surrogates=(
                        ts_surr
                        or _contains_lone_surrogate(raw_rec_type)
                        or _value_has_lone_surrogate(validated_obj)
                    ),
                )
            )
            system_count += 1
        except RecursionError:
            raise ValueError(
                f'Transcript line {line_no} exceeds maximum supported JSON nesting depth.'
            ) from None

    return ParsedConversation(
        format='codex',
        source_session_id=source_session_id,
        model=primary_model or first_model,
        record_count=len(records),
        turns=tuple(turns),
        user_prompt_count=user_count,
        assistant_response_count=assistant_count,
        tool_event_count=tool_count,
        system_event_count=system_count,
        telemetry_record_count=telemetry_count,
        has_truncated_source_fields=False,
    )


def parse_antigravity_transcript(raw_bytes: bytes) -> ParsedConversation:
    """Parse an Antigravity JSONL transcript whole without excerpting."""
    records = _decode_jsonl_records(raw_bytes)
    detected = detect_transcript_format(records)
    if detected != 'antigravity':
        raise ValueError(f"Transcript does not match Antigravity format (detected '{detected}').")
    return _parse_antigravity_records(records)


def parse_codex_transcript(raw_bytes: bytes) -> ParsedConversation:
    """Parse a Codex session JSONL log whole without excerpting."""
    records = _decode_jsonl_records(raw_bytes)
    detected = detect_transcript_format(records)
    if detected != 'codex':
        raise ValueError(f"Transcript does not match Codex format (detected '{detected}').")
    return _parse_codex_records(records)


def detect_and_parse_transcript(raw_bytes: bytes, *, fmt: str = 'auto') -> ParsedConversation:
    """Validate and parse an Antigravity or Codex transcript whole."""
    cleaned_fmt = validate_conversation_format(fmt, allow_auto=True)
    records = _decode_jsonl_records(raw_bytes)
    detected = detect_transcript_format(records)
    if cleaned_fmt != 'auto' and detected != cleaned_fmt:
        raise ValueError(
            f"Transcript format mismatch: expected '{cleaned_fmt}', but file matches '{detected}'."
        )
    if detected == 'antigravity':
        return _parse_antigravity_records(records)
    return _parse_codex_records(records)


def _clean_single_line(value: str, maximum: int) -> str:
    safe = _sanitize_utf8_text(value)
    cleaned = ''.join(ch if ord(ch) >= 32 and ord(ch) != 127 else ' ' for ch in safe)
    return ' '.join(cleaned.split())[:maximum]


def default_conversation_title(
    parsed: ParsedConversation,
    raw_filename: str,
    *,
    session_id: str | None = None,
) -> str:
    label = conversation_format_label(parsed.format)
    raw_sid = parsed.source_session_id if session_id is None else session_id
    cleaned_sid = _clean_single_line(raw_sid, 240)
    cleaned_filename = _clean_single_line(raw_filename, 255) or CONVERSATION_RAW_FILENAME
    suffix = cleaned_sid[:24] if cleaned_sid else cleaned_filename
    candidate = f'{label}: {suffix}'.strip()
    if len(candidate) > MAX_CONVERSATION_TITLE:
        candidate = candidate[: MAX_CONVERSATION_TITLE - 1].rstrip() + '…'
    return candidate


def _detail_string(details: dict[str, Any], key: str, default: str = '') -> str:
    value = details.get(key)
    return value if isinstance(value, str) and value else default


def derive_conversation_links(entries: list[Any]) -> dict[str, Any]:
    """Derive currently linked conversations and full link/unlink history from chained entries."""
    active: dict[str, dict[str, Any]] = {}
    history: list[dict[str, Any]] = []

    for entry in entries:
        entry_type = getattr(entry, 'entry_type', '')
        details = getattr(entry, 'details', {}) or {}
        if not isinstance(details, dict):
            continue
        raw_cid = details.get('conversation_id')
        if not isinstance(raw_cid, str) or not _CONV_ID_RE.fullmatch(raw_cid):
            continue

        actor = getattr(entry, 'actor', None)
        if actor is not None:
            actor_display = (
                f'Agent: {actor.name}' if getattr(actor, 'kind', '') == 'agent' else f'{actor.name} (author)'
            )
            actor_dict = actor.to_dict()
        else:
            actor_display = 'Author'
            actor_dict = {'kind': 'user', 'id': 'author', 'name': 'Author'}

        if entry_type == 'conversation_linked':
            title = _detail_string(details, 'title', raw_cid)
            link_info = {
                'conversation_id': raw_cid,
                'format': _detail_string(details, 'format'),
                'content_sha256': _detail_string(details, 'content_sha256'),
                'byte_size': (
                    details['byte_size']
                    if is_strict_int(details.get('byte_size')) and details['byte_size'] > 0
                    else 0
                ),
                'source_path': _detail_string(details, 'source_path'),
                'imported_at': _detail_string(details, 'imported_at'),
                'title': title,
                'source_session_id': _detail_string(details, 'source_session_id'),
                'turn_count': details.get('turn_count') if is_strict_int(details.get('turn_count')) else 0,
                'user_prompt_count': (
                    details.get('user_prompt_count') if is_strict_int(details.get('user_prompt_count')) else 0
                ),
                'assistant_response_count': (
                    details.get('assistant_response_count')
                    if is_strict_int(details.get('assistant_response_count'))
                    else 0
                ),
                'linked_at': str(getattr(entry, 'timestamp', '')),
                'linked_seq': getattr(entry, 'seq', 0),
                'linked_entry_id': str(getattr(entry, 'entry_id', '')),
                'linked_by': actor_display,
                'note': _detail_string(details, 'note'),
            }
            active[raw_cid] = link_info
            history.append({
                'action': 'linked',
                'seq': getattr(entry, 'seq', 0),
                'timestamp': str(getattr(entry, 'timestamp', '')),
                'actor': actor_dict,
                'conversation_id': raw_cid,
                'title': title,
                'note': link_info['note'],
            })
        elif entry_type == 'conversation_unlinked':
            previous = active.pop(raw_cid, None)
            title = _detail_string(details, 'title', previous['title'] if previous else raw_cid)
            history.append({
                'action': 'unlinked',
                'seq': getattr(entry, 'seq', 0),
                'timestamp': str(getattr(entry, 'timestamp', '')),
                'actor': actor_dict,
                'conversation_id': raw_cid,
                'title': title,
                'reason': _detail_string(details, 'reason'),
                'archived_copy_retained': details.get('archived_copy_retained') is not False,
            })

    return {
        'linked': list(active.values()),
        'linked_ids': list(active.keys()),
        'history': history,
    }


def utc_imported_timestamp(imported_at: str | None) -> str:
    if imported_at is None:
        return utc_now()
    validated = validate_timestamp(imported_at, 'Import timestamp')
    parsed = datetime.fromisoformat(validated)
    return parsed.astimezone(timezone.utc).isoformat()
