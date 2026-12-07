"""Project AI policy restrictions, author-recorded overrides, and Agent CLI excerpt bounds.

Domain semantics (see GLOSSARY.md):
- Source AI processing permission follows the source into every project.
- Project AI policy follows the project (inheriting parent Course restrictions)
  and can narrow, NEVER broaden, what a source's AI processing permission allows.
- Only the author (never an agent call) may record or revoke a Project AI policy
  override, and every override requires a recorded reason.
"""
from __future__ import annotations

from collections.abc import Iterator
import contextlib
import copy
import errno
import json
import os
from pathlib import Path
import stat
from typing import Any
import unicodedata

from .citation_styles import (
    citation_style_options as _citation_style_options,
    supported_citation_style_ids as _supported_citation_style_ids,
)
from .storage import atomic_json, now, uid, writer
from .work_record.models import (
    Actor,
    is_strict_int,
    validate_identifier,
    validate_multiline,
    validate_timestamp,
)

DEFAULT_LOCAL_ONLY_MAX_EXCERPT_CHARS = 600
MIN_LOCAL_ONLY_MAX_EXCERPT_CHARS = 100
MAX_LOCAL_ONLY_MAX_EXCERPT_CHARS = 4_000

DEFAULT_LOCAL_ONLY_MAX_BLOCKS = 3
MIN_LOCAL_ONLY_MAX_BLOCKS = 1
MAX_LOCAL_ONLY_MAX_BLOCKS = 10

MAX_OVERRIDE_REASON = 2_000
MAX_OVERRIDES_PER_PROJECT = 100
MAX_JSON_DEPTH = 128
MAX_SYLLABUS_AI_STATEMENT = 16_000

BOOLEAN_RESTRICTION_KEYS: tuple[str, ...] = (
    'forbid_all_ai',
    'forbid_search',
    'forbid_semantic_search',
    'forbid_reading',
    'forbid_contents',
    'forbid_citation_drafting',
    'forbid_proofreading',
    'forbid_record_use',
    'require_local_only',
)

NUMERIC_RESTRICTION_KEYS: tuple[str, ...] = (
    'max_excerpt_chars',
    'max_excerpt_blocks',
)

ALL_RESTRICTION_KEYS: tuple[str, ...] = BOOLEAN_RESTRICTION_KEYS + NUMERIC_RESTRICTION_KEYS

ACTIVITY_RULE_KEYS: tuple[str, ...] = (
    'brainstorming_and_qa',
    'outlining',
    'draft_feedback',
    'writing_paper_text',
)

ALL_OVERRIDABLE_POLICY_RULES: tuple[str, ...] = ALL_RESTRICTION_KEYS + ACTIVITY_RULE_KEYS

ACTIVITY_RULE_ENFORCEMENT_LABEL = 'Instruction the assistant follows'
ACTIVITY_RULE_ENFORCEMENT_NOTE = (
    'Activity rules are instructions the assistant follows in project chats (and planned course '
    'chats), unlike tool rules enforced in code. A determined prompt can sometimes defeat '
    'instructions, so declines are recorded as policy refusals and every turn is recorded when '
    'the work record is on; external agent hosts receive them through `agent context` as '
    'instructions only.'
)
TOOL_RULE_ENFORCEMENT_LABEL = 'Enforced in code'

ACTIVITY_RULE_METADATA: dict[str, dict[str, str]] = {
    'brainstorming_and_qa': {
        'key': 'brainstorming_and_qa',
        'label': 'Brainstorming and Q&A',
        'description': 'Talking through ideas, questions, and concepts without drafting paper prose.',
        'enforcement': 'instruction',
        'enforcement_label': ACTIVITY_RULE_ENFORCEMENT_LABEL,
    },
    'outlining': {
        'key': 'outlining',
        'label': 'Outlining',
        'description': 'Creating or structuring an outline or section plan for your paper.',
        'enforcement': 'instruction',
        'enforcement_label': ACTIVITY_RULE_ENFORCEMENT_LABEL,
    },
    'draft_feedback': {
        'key': 'draft_feedback',
        'label': 'Feedback on your draft',
        'description': (
            'Giving feedback on text you wrote; does not weaken forbid_proofreading, '
            'which remains enforced in code.'
        ),
        'enforcement': 'instruction',
        'enforcement_label': ACTIVITY_RULE_ENFORCEMENT_LABEL,
    },
    'writing_paper_text': {
        'key': 'writing_paper_text',
        'label': 'Writing text for your paper',
        'description': 'Drafting, rewriting, or generating prose intended to go into your paper.',
        'enforcement': 'instruction',
        'enforcement_label': ACTIVITY_RULE_ENFORCEMENT_LABEL,
    },
}

DEFAULT_CITATION_STYLE = 'chicago_18'
SUPPORTED_CITATION_STYLES: tuple[str, ...] = _supported_citation_style_ids()
CITATION_STYLE_OPTIONS: tuple[dict[str, str], ...] = _citation_style_options()
CITATION_STYLE_LABELS: dict[str, str] = {
    opt['id']: opt['label'] for opt in CITATION_STYLE_OPTIONS
}
CITATION_STYLE_PLANNED_NOTE = (
    'Only Chicago 18 notes-bibliography is available in this release; more citation styles are planned.'
)

SOURCE_PERMISSION_RULES: frozenset[str] = frozenset({
    'local_only',
    'source_ai_permission',
    'local_only_excerpt_bound',
})

RESTRICTION_DESCRIPTIONS: dict[str, str] = {
    'forbid_all_ai': 'Forbids all AI assistance (Agent CLI library commands, in-app project chats, and in-app AI proofreading) for this project.',
    'forbid_search': 'Forbids agent library search (`search`) for this project.',
    'forbid_semantic_search': 'Forbids non-exact semantic search in agent mode; wholly local exact-text search (`--exact`) remains allowed.',
    'forbid_reading': 'Forbids agent reading of source passages and units (`read`, `read-unit`, and `search --with-context`).',
    'forbid_contents': 'Forbids listing book outlines (`contents`) in agent mode for this project.',
    'forbid_citation_drafting': 'Forbids drafting citations (`cite`, `cite-unit`, `cite-selection`, and `search --with-context`) in agent mode for this project.',
    'forbid_proofreading': 'Forbids AI proofreading passes (both in-app Studio AI proofreading and BYO-agent `work-record record-proofread`) for this project.',
    'forbid_record_use': 'Forbids recording research-use events (`usage record`) in agent mode for this project.',
    'require_local_only': 'Treats all sources in this project as local-only in agent mode (bounded excerpts only, no non-exact semantic search).',
    'max_excerpt_chars': 'Caps source excerpt characters returned per agent call for this project (can only narrow local-only bounds).',
    'max_excerpt_blocks': 'Caps source blocks returned per agent reading call for this project (can only narrow local-only bounds).',
}

SOURCE_PERMISSION_PRECEDENCE_NOTE = (
    'Source AI processing permissions (local_only) always take precedence; '
    'Project AI policy and author overrides can narrow access but can never '
    'broaden a local-only source.'
)

_NOFOLLOW = getattr(os, 'O_NOFOLLOW', 0)
_NONBLOCK = getattr(os, 'O_NONBLOCK', 0)


class PolicyConfigurationError(ValueError):
    """Raised when private policy or permission configuration is corrupt, unreadable, or unsafe."""


def _contains_lone_surrogate(text: str) -> bool:
    return any(0xD800 <= ord(ch) <= 0xDFFF for ch in text)


def _ensure_valid_utf8(value: Any, label: str) -> Any:
    if isinstance(value, str) and _contains_lone_surrogate(value):
        raise PolicyConfigurationError(f'{label} cannot contain invalid UTF-16 surrogate characters.')
    return value


def _reject_lone_surrogates(value: Any, label: str, *, max_depth: int = MAX_JSON_DEPTH) -> None:
    """Iteratively reject unpaired UTF-16 surrogates and excessive JSON nesting depth."""
    stack: list[tuple[Any, int]] = [(value, 0)]
    while stack:
        current, depth = stack.pop()
        if depth > max_depth:
            raise PolicyConfigurationError(f'{label} exceeds maximum JSON nesting depth ({max_depth}).')
        if isinstance(current, str):
            if _contains_lone_surrogate(current):
                raise PolicyConfigurationError(f'{label} contains invalid UTF-16 surrogate characters.')
        elif isinstance(current, dict):
            next_depth = depth + 1
            for key, item in current.items():
                stack.append((key, next_depth))
                stack.append((item, next_depth))
        elif isinstance(current, list):
            next_depth = depth + 1
            for item in current:
                stack.append((item, next_depth))


def validate_json_depth(value: Any, label: str, *, max_depth: int = MAX_JSON_DEPTH) -> None:
    """Validate that a parsed JSON value has safe nesting depth and valid UTF-8 strings."""
    _reject_lone_surrogates(value, label, max_depth=max_depth)


_IGNORED_FSYNC_DIR_ERRNOS = frozenset(
    code
    for code in (
        errno.EINVAL,
        errno.EBADF,
        errno.EROFS,
        getattr(errno, 'EOPNOTSUPP', None),
        getattr(errno, 'ENOTSUP', None),
    )
    if code is not None
)


def reject_json_constant(token: str) -> Any:
    """Reject non-standard JSON constants (NaN, Infinity, -Infinity) during strict parsing."""
    raise PolicyConfigurationError(f'Non-standard JSON constant {token!r} is not allowed.')


def _fsync_dir(directory: Path) -> None:
    """Flush directory entry changes to stable storage, propagating real I/O errors."""
    flags = os.O_RDONLY | _NOFOLLOW | getattr(os, 'O_DIRECTORY', 0)
    fd = os.open(directory, flags)
    try:
        try:
            os.fsync(fd)
        except OSError as exc:
            if exc.errno not in _IGNORED_FSYNC_DIR_ERRNOS:
                raise
    finally:
        os.close(fd)


def _safe_os_error(exc: OSError) -> str:
    """Return a clean OS error description without leaking private filesystem paths."""
    return exc.strerror or type(exc).__name__


def assert_ordinary_path(path: Path, label: str, *, expect_dir: bool = False) -> bool:
    """Fail closed on symlinks (including dangling symlinks), unreadable paths, and unexpected file types.

    Returns ``False`` only when ``path`` does not exist, and ``True`` when it exists
    as the expected ordinary file or directory.
    """
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise PolicyConfigurationError(f'{label} could not be safely verified: {_safe_os_error(exc)}') from None
    if stat.S_ISLNK(st.st_mode):
        raise PolicyConfigurationError(
            f'{label} must be an ordinary {"directory" if expect_dir else "file"}, not a symlink.'
        )
    if expect_dir:
        if not stat.S_ISDIR(st.st_mode):
            raise PolicyConfigurationError(f'{label} must be an ordinary directory.')
    elif not stat.S_ISREG(st.st_mode):
        raise PolicyConfigurationError(f'{label} must be an ordinary file.')
    return True


def read_strict_text(path: Path, label: str, *, max_bytes: int | None = None) -> str | None:
    """Read a regular UTF-8 file without following symlinks or blocking on FIFOs.

    Returns ``None`` ONLY when ``path`` does not exist.
    """
    assert_ordinary_path(path, label, expect_dir=False)
    flags = os.O_RDONLY | _NOFOLLOW | _NONBLOCK
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno in {errno.ELOOP, getattr(errno, 'EMLINK', -1)}:
            raise PolicyConfigurationError(f'{label} must be an ordinary file, not a symlink.') from None
        if exc.errno == errno.ENXIO:
            raise PolicyConfigurationError(f'{label} must be an ordinary file.') from None
        raise PolicyConfigurationError(f'{label} could not be read: {_safe_os_error(exc)}') from None

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise PolicyConfigurationError(f'{label} must be an ordinary file.')
        if max_bytes is not None and st.st_size > max_bytes:
            raise PolicyConfigurationError(f'{label} must be at most {max_bytes:,} bytes.')
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if max_bytes is not None and total > max_bytes:
                raise PolicyConfigurationError(f'{label} must be at most {max_bytes:,} bytes.')
            chunks.append(chunk)
        return b''.join(chunks).decode('utf-8')
    except UnicodeDecodeError:
        raise PolicyConfigurationError(f'{label} must be valid UTF-8.') from None
    except PolicyConfigurationError:
        raise
    except OSError as exc:
        raise PolicyConfigurationError(f'{label} could not be read: {_safe_os_error(exc)}') from None
    finally:
        os.close(fd)


@contextlib.contextmanager
def open_strict_lines(path: Path, label: str) -> Iterator[Iterator[str] | None]:
    """Stream physical UTF-8 lines from an ordinary file without following symlinks or blocking on FIFOs.

    Yields ``None`` ONLY when ``path`` does not exist; otherwise yields a line iterator that
    decodes each physical ``b'\\n'``-delimited line strictly as UTF-8 on demand and closes
    deterministically on early exit.
    """
    assert_ordinary_path(path, label, expect_dir=False)
    flags = os.O_RDONLY | _NOFOLLOW | _NONBLOCK
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        yield None
        return
    except OSError as exc:
        if exc.errno in {errno.ELOOP, getattr(errno, 'EMLINK', -1)}:
            raise PolicyConfigurationError(f'{label} must be an ordinary file, not a symlink.') from None
        if exc.errno == errno.ENXIO:
            raise PolicyConfigurationError(f'{label} must be an ordinary file.') from None
        raise PolicyConfigurationError(f'{label} could not be read: {_safe_os_error(exc)}') from None

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            os.close(fd)
            raise PolicyConfigurationError(f'{label} must be an ordinary file.')
    except PolicyConfigurationError:
        raise
    except OSError as exc:
        os.close(fd)
        raise PolicyConfigurationError(f'{label} could not be read: {_safe_os_error(exc)}') from None

    def _iter_lines(fh) -> Iterator[str]:
        try:
            for raw_line in fh:
                if raw_line.endswith(b'\n'):
                    raw_line = raw_line[:-1]
                if raw_line.endswith(b'\r'):
                    raw_line = raw_line[:-1]
                try:
                    yield raw_line.decode('utf-8')
                except UnicodeDecodeError:
                    raise PolicyConfigurationError(f'{label} must be valid UTF-8.') from None
        except OSError as exc:
            raise PolicyConfigurationError(f'{label} could not be read: {_safe_os_error(exc)}') from None

    with os.fdopen(fd, 'rb') as fh:
        yield _iter_lines(fh)


def read_strict_json_object(path: Path, label: str) -> dict[str, Any] | None:
    """Read a JSON object strictly; return None ONLY when the file does not exist.

    Uses ``O_NOFOLLOW | O_NONBLOCK`` + ``fstat`` to fail closed atomically on
    symlinks (including dangling symlinks), FIFOs and non-regular files,
    unreadable files, malformed JSON, lone UTF-16 surrogates, JSON ``null``,
    or non-object roots.
    """
    raw_text = read_strict_text(path, label)
    if raw_text is None:
        return None
    try:
        data = json.loads(raw_text, parse_constant=reject_json_constant)
    except PolicyConfigurationError:
        raise
    except (ValueError, RecursionError):
        raise PolicyConfigurationError(f'{label} contains invalid JSON.') from None
    if not isinstance(data, dict):
        raise PolicyConfigurationError(f'{label} must be a JSON object.')
    _reject_lone_surrogates(data, label)
    return data


def default_agent_policy_settings() -> dict[str, int]:
    return {
        'local_only_max_excerpt_chars': DEFAULT_LOCAL_ONLY_MAX_EXCERPT_CHARS,
        'local_only_max_blocks': DEFAULT_LOCAL_ONLY_MAX_BLOCKS,
    }


def _validate_excerpt_chars(value: Any, label: str) -> int:
    if not is_strict_int(value) or not (MIN_LOCAL_ONLY_MAX_EXCERPT_CHARS <= value <= MAX_LOCAL_ONLY_MAX_EXCERPT_CHARS):
        raise PolicyConfigurationError(
            f'{label} must be an integer between {MIN_LOCAL_ONLY_MAX_EXCERPT_CHARS} and '
            f'{MAX_LOCAL_ONLY_MAX_EXCERPT_CHARS}.'
        )
    return value


def _validate_excerpt_blocks(value: Any, label: str) -> int:
    if not is_strict_int(value) or not (MIN_LOCAL_ONLY_MAX_BLOCKS <= value <= MAX_LOCAL_ONLY_MAX_BLOCKS):
        raise PolicyConfigurationError(
            f'{label} must be an integer between {MIN_LOCAL_ONLY_MAX_BLOCKS} and '
            f'{MAX_LOCAL_ONLY_MAX_BLOCKS}.'
        )
    return value


def _parse_agent_policy_section(config: dict[str, Any] | None) -> dict[str, int]:
    defaults = default_agent_policy_settings()
    if config is None or 'agent_policy' not in config:
        return defaults
    section = config['agent_policy']
    if not isinstance(section, dict):
        raise PolicyConfigurationError('Library configuration "agent_policy" section must be a JSON object.')
    chars = defaults['local_only_max_excerpt_chars']
    if 'local_only_max_excerpt_chars' in section:
        chars = _validate_excerpt_chars(
            section['local_only_max_excerpt_chars'],
            'agent_policy.local_only_max_excerpt_chars',
        )
    blocks = defaults['local_only_max_blocks']
    if 'local_only_max_blocks' in section:
        blocks = _validate_excerpt_blocks(
            section['local_only_max_blocks'],
            'agent_policy.local_only_max_blocks',
        )
    return {
        'local_only_max_excerpt_chars': chars,
        'local_only_max_blocks': blocks,
    }


def read_agent_policy_settings(state: Path) -> dict[str, int]:
    """Read configurable Agent CLI local-only excerpt bounds from `.library/config.json`, failing closed."""
    assert_ordinary_path(state, 'Library state directory', expect_dir=True)
    config = read_strict_json_object(state / 'config.json', 'Library configuration')
    return _parse_agent_policy_section(config)


def configure_agent_policy(
    lib,
    *,
    local_only_max_excerpt_chars: int | None = None,
    local_only_max_blocks: int | None = None,
) -> dict[str, int]:
    """Durably configure local-only Agent CLI excerpt bounds in `.library/config.json`."""
    if local_only_max_excerpt_chars is None and local_only_max_blocks is None:
        raise ValueError(
            'Provide --local-only-max-excerpt-chars and/or --local-only-max-blocks to configure Agent CLI excerpt bounds.'
        )
    validated_chars = (
        _validate_excerpt_chars(local_only_max_excerpt_chars, 'local_only_max_excerpt_chars')
        if local_only_max_excerpt_chars is not None
        else None
    )
    validated_blocks = (
        _validate_excerpt_blocks(local_only_max_blocks, 'local_only_max_blocks')
        if local_only_max_blocks is not None
        else None
    )
    assert_ordinary_path(lib.state, 'Library state directory', expect_dir=True)
    assert_ordinary_path(lib.state / 'writer.lock', 'Library writer lock', expect_dir=False)
    with writer(lib.state):
        assert_ordinary_path(lib.state, 'Library state directory', expect_dir=True)
        config_path = lib.state / 'config.json'
        config = read_strict_json_object(config_path, 'Library configuration')
        if config is None:
            config = {}
        current = _parse_agent_policy_section(config)
        existing_section = dict(config.get('agent_policy') or {})
        existing_section['local_only_max_excerpt_chars'] = (
            validated_chars if validated_chars is not None else current['local_only_max_excerpt_chars']
        )
        existing_section['local_only_max_blocks'] = (
            validated_blocks if validated_blocks is not None else current['local_only_max_blocks']
        )
        config['agent_policy'] = existing_section
        atomic_json(config_path, config)
        _fsync_dir(lib.state)
        return {
            'local_only_max_excerpt_chars': existing_section['local_only_max_excerpt_chars'],
            'local_only_max_blocks': existing_section['local_only_max_blocks'],
        }


def default_restrictions() -> dict[str, Any]:
    """Return a clean default machine-readable Project AI policy restriction set."""
    result: dict[str, Any] = {key: False for key in BOOLEAN_RESTRICTION_KEYS}
    for key in NUMERIC_RESTRICTION_KEYS:
        result[key] = None
    return result


def validate_restrictions(raw: Any, *, allow_none: bool = False) -> dict[str, Any]:
    """Strictly validate and normalize machine-readable AI policy restrictions."""
    if raw is None:
        if allow_none:
            return default_restrictions()
        raise ValueError('AI policy restrictions must be a JSON object.')
    if not isinstance(raw, dict):
        raise ValueError('AI policy restrictions must be a JSON object.')
    _reject_lone_surrogates(raw, 'AI policy restrictions')
    unknown = sorted(set(raw.keys()) - set(ALL_RESTRICTION_KEYS))
    if unknown:
        raise ValueError(
            f"Unsupported AI policy restriction key(s): {', '.join(unknown)}. "
            f"Supported keys: {', '.join(ALL_RESTRICTION_KEYS)}."
        )
    normalized = default_restrictions()
    for key in BOOLEAN_RESTRICTION_KEYS:
        if key in raw:
            val = raw[key]
            if type(val) is not bool:
                raise ValueError(f'AI policy restriction {key!r} must be true or false.')
            normalized[key] = val
    if 'max_excerpt_chars' in raw:
        val = raw['max_excerpt_chars']
        if val is not None:
            normalized['max_excerpt_chars'] = _validate_excerpt_chars(val, 'max_excerpt_chars')
    if 'max_excerpt_blocks' in raw:
        val = raw['max_excerpt_blocks']
        if val is not None:
            normalized['max_excerpt_blocks'] = _validate_excerpt_blocks(val, 'max_excerpt_blocks')
    return normalized


def default_course_activity_rules() -> dict[str, bool]:
    """Return default chat-activity rules for a Course (outlining and writing text disallowed)."""
    return {
        'brainstorming_and_qa': True,
        'outlining': False,
        'draft_feedback': True,
        'writing_paper_text': False,
    }


def default_project_activity_rules() -> dict[str, bool]:
    """Return default project-level chat-activity rules (all four allowed; no extra narrowing)."""
    return {key: True for key in ACTIVITY_RULE_KEYS}


def validate_activity_rules(
    raw: Any,
    *,
    scope: str = 'project',
    allow_none: bool = False,
    base: dict[str, bool] | None = None,
) -> dict[str, bool]:
    """Strictly validate and normalize chat-activity rules (unknown keys and non-booleans rejected)."""
    if scope not in ('course', 'project'):
        raise ValueError(f'Unsupported activity-rule scope {scope!r}.')
    if base is not None:
        normalized = dict(base)
    else:
        normalized = (
            default_course_activity_rules()
            if scope == 'course'
            else default_project_activity_rules()
        )
    if raw is None:
        if allow_none:
            return normalized
        raise ValueError('AI activity rules must be a JSON object.')
    if not isinstance(raw, dict):
        raise ValueError('AI activity rules must be a JSON object.')
    _reject_lone_surrogates(raw, 'AI activity rules')
    for key in raw:
        if not isinstance(key, str):
            raise ValueError('AI activity rule keys must be strings.')
    unknown = sorted(set(raw.keys()) - set(ACTIVITY_RULE_KEYS))
    if unknown:
        raise ValueError(
            f"Unsupported AI activity rule key(s): {', '.join(unknown)}. "
            f"Supported keys: {', '.join(ACTIVITY_RULE_KEYS)}."
        )
    for key in ACTIVITY_RULE_KEYS:
        if key in raw:
            val = raw[key]
            if type(val) is not bool:
                raise ValueError(f'AI activity rule {key!r} must be true or false.')
            normalized[key] = val
    return normalized


def validate_citation_style(raw: Any, *, allow_none: bool = False) -> str | None:
    """Strictly validate a citation style identifier (ships with `chicago_18`; more planned)."""
    if raw is None:
        if allow_none:
            return None
        raise ValueError(
            'Citation style is required. Supported styles: '
            f"{', '.join(SUPPORTED_CITATION_STYLES)} (more styles are planned)."
        )
    if not isinstance(raw, str):
        raise ValueError('Citation style must be text.')
    _ensure_valid_utf8(raw, 'Citation style')
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise ValueError('Citation style cannot contain control characters or line breaks.')
    cleaned = raw.strip()
    if not cleaned:
        raise ValueError(
            'Citation style is required. Supported styles: '
            f"{', '.join(SUPPORTED_CITATION_STYLES)} (more styles are planned)."
        )
    if cleaned not in SUPPORTED_CITATION_STYLES:
        raise ValueError(
            f'Unsupported citation style {cleaned!r}. '
            f"Supported styles: {', '.join(SUPPORTED_CITATION_STYLES)} (more styles are planned)."
        )
    return cleaned


def citation_style_label(style_id: str) -> str:
    """Return the human-readable label for a supported citation style."""
    return CITATION_STYLE_LABELS.get(style_id, style_id)


def build_course_activity_rule_details(rules: dict[str, bool]) -> list[dict[str, Any]]:
    """Build plain-language activity rule detail rows for a Course."""
    validated = validate_activity_rules(rules, scope='course', allow_none=False)
    details: list[dict[str, Any]] = []
    for key in ACTIVITY_RULE_KEYS:
        meta = ACTIVITY_RULE_METADATA[key]
        details.append({
            'key': key,
            'label': meta['label'],
            'description': meta['description'],
            'allowed': validated[key],
            'source': 'course',
            'enforcement': 'instruction',
            'enforcement_label': ACTIVITY_RULE_ENFORCEMENT_LABEL,
        })
    return details


def merge_activity_rules(
    course_rules: dict[str, bool] | None,
    project_rules: dict[str, bool],
    *,
    has_course: bool,
) -> tuple[dict[str, bool], dict[str, str]]:
    """Merge Course -> Project chat-activity rules with strictly narrowing inheritance.

    - A Course project starts from the Course's rules; a Project can narrow an
      allowed rule to not allowed (`False`), never broaden a Course's `False`.
    - A standalone project uses its own rules (default all four allowed).
    """
    project = validate_activity_rules(project_rules, scope='project', allow_none=False)
    merged: dict[str, bool] = {}
    sources: dict[str, str] = {}

    if not has_course:
        for key in ACTIVITY_RULE_KEYS:
            merged[key] = bool(project[key])
            sources[key] = 'project'
        return merged, sources

    course = validate_activity_rules(course_rules, scope='course', allow_none=True)
    for key in ACTIVITY_RULE_KEYS:
        c_allowed = bool(course[key])
        p_allowed = bool(project[key])
        merged[key] = c_allowed and p_allowed
        if not c_allowed and not p_allowed:
            sources[key] = 'course_and_project'
        elif not c_allowed:
            sources[key] = 'course'
        elif not p_allowed:
            sources[key] = 'project'
        else:
            sources[key] = 'course'
    return merged, sources


def validate_override_rule(rule: Any) -> str:
    """Validate that an override targets a project-policy rule and NEVER a source permission."""
    if not isinstance(rule, str) or not rule.strip():
        raise ValueError('Provide a Project AI policy rule name to override.')
    _ensure_valid_utf8(rule, 'Policy override rule')
    cleaned = rule.strip()
    if cleaned in SOURCE_PERMISSION_RULES:
        raise ValueError(
            'Source AI processing permissions (local_only) cannot be overridden by a Project AI policy override. '
            'Project policy can narrow access but can never broaden a local-only source.'
        )
    if cleaned not in ALL_OVERRIDABLE_POLICY_RULES:
        raise ValueError(
            f'Unsupported Project AI policy rule {cleaned!r}. '
            f"Supported rules: {', '.join(ALL_OVERRIDABLE_POLICY_RULES)}."
        )
    return cleaned


def validate_override_record(raw: Any) -> dict[str, Any]:
    """Strictly validate a persisted author-recorded Project AI policy override."""
    if not isinstance(raw, dict):
        raise PolicyConfigurationError('Each Project AI policy override must be a JSON object.')
    expected_keys = {
        'id',
        'rule',
        'reason',
        'actor',
        'recorded_by',
        'active',
        'created_at',
        'revoked_at',
        'revoked_reason',
    }
    if set(raw.keys()) != expected_keys:
        raise PolicyConfigurationError('Project AI policy override has missing or unexpected fields.')
    try:
        override_id = validate_identifier(_ensure_valid_utf8(raw['id'], 'Policy override ID'), 'policy override')
        rule = validate_override_rule(_ensure_valid_utf8(raw['rule'], 'Policy override rule'))
        reason = validate_multiline(
            _ensure_valid_utf8(raw['reason'], 'Policy override reason'),
            'Policy override reason',
            maximum=MAX_OVERRIDE_REASON,
            required=True,
        )
        if raw['recorded_by'] != 'user':
            raise PolicyConfigurationError(
                'Project AI policy overrides must be recorded by the author (user), never an agent.'
            )
        if isinstance(raw['actor'], dict):
            _reject_lone_surrogates(raw['actor'], 'Policy override actor')
        actor = Actor.from_dict(raw['actor'])
        if actor.kind != 'user':
            raise PolicyConfigurationError(
                'Project AI policy overrides must carry a user actor, never an agent actor.'
            )
        if type(raw['active']) is not bool:
            raise PolicyConfigurationError('Project AI policy override active flag must be true or false.')
        created_at = validate_timestamp(
            _ensure_valid_utf8(raw['created_at'], 'Override created_at'),
            'Override created_at',
        )
        revoked_at = raw['revoked_at']
        if revoked_at is not None:
            revoked_at = validate_timestamp(
                _ensure_valid_utf8(revoked_at, 'Override revoked_at'),
                'Override revoked_at',
            )
        revoked_reason = raw['revoked_reason']
        if revoked_reason is not None:
            revoked_reason = validate_multiline(
                _ensure_valid_utf8(revoked_reason, 'Override revocation reason'),
                'Override revocation reason',
                maximum=MAX_OVERRIDE_REASON,
                required=False,
            )
        if raw['active'] and revoked_at is not None:
            raise PolicyConfigurationError('Active Project AI policy override cannot have revoked_at set.')
        if raw['active'] and revoked_reason is not None:
            raise PolicyConfigurationError('Active Project AI policy override cannot have revoked_reason set.')
        if not raw['active'] and revoked_at is None:
            raise PolicyConfigurationError('Revoked Project AI policy override must include revoked_at.')
    except PolicyConfigurationError:
        raise
    except ValueError as exc:
        raise PolicyConfigurationError(str(exc)) from None
    return {
        'id': override_id,
        'rule': rule,
        'reason': reason,
        'actor': actor.to_dict(),
        'recorded_by': 'user',
        'active': raw['active'],
        'created_at': created_at,
        'revoked_at': revoked_at,
        'revoked_reason': revoked_reason,
    }


def new_override_record(*, rule: str, reason: str, actor_name: str = 'Author') -> dict[str, Any]:
    """Construct a validated, author-attested Project AI policy override record."""
    cleaned_rule = validate_override_rule(rule)
    cleaned_reason = validate_multiline(reason, 'Policy override reason', maximum=MAX_OVERRIDE_REASON, required=True)
    actor = Actor.user(name=actor_name)
    record = {
        'id': uid('override'),
        'rule': cleaned_rule,
        'reason': cleaned_reason,
        'actor': actor.to_dict(),
        'recorded_by': 'user',
        'active': True,
        'created_at': now(),
        'revoked_at': None,
        'revoked_reason': None,
    }
    return validate_override_record(record)


def merge_restrictions(
    course_restrictions: dict[str, Any],
    project_restrictions: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, str]]:
    """Merge Course -> Project restrictions with strictly narrowing inheritance.

    - Boolean prohibitions combine via logical OR (a Project cannot silently
      relax an inherited Course restriction without an explicit author override).
    - Numeric excerpt caps combine via min() across non-None values.
    """
    course = validate_restrictions(course_restrictions)
    project = validate_restrictions(project_restrictions)
    merged: dict[str, Any] = {}
    sources: dict[str, str] = {}

    for key in BOOLEAN_RESTRICTION_KEYS:
        c_val = bool(course[key])
        p_val = bool(project[key])
        merged[key] = c_val or p_val
        if c_val and p_val:
            sources[key] = 'course_and_project'
        elif c_val:
            sources[key] = 'course'
        elif p_val:
            sources[key] = 'project'
        else:
            sources[key] = 'none'

    for key in NUMERIC_RESTRICTION_KEYS:
        c_val = course[key]
        p_val = project[key]
        if c_val is not None and p_val is not None:
            merged[key] = min(c_val, p_val)
            if c_val == p_val:
                sources[key] = 'course_and_project'
            elif c_val < p_val:
                sources[key] = 'course'
            else:
                sources[key] = 'project'
        elif c_val is not None:
            merged[key] = c_val
            sources[key] = 'course'
        elif p_val is not None:
            merged[key] = p_val
            sources[key] = 'project'
        else:
            merged[key] = None
            sources[key] = 'none'

    return merged, sources


def resolve_effective_project_policy(
    course: dict[str, Any] | None,
    project: dict[str, Any],
) -> dict[str, Any]:
    """Compute the full effective Project AI policy (inheritance + author overrides)."""
    if isinstance(course, dict) and 'ai_policy_restrictions' in course:
        try:
            course_restrictions = validate_restrictions(course['ai_policy_restrictions'], allow_none=False)
        except ValueError as exc:
            raise PolicyConfigurationError(str(exc)) from None
    else:
        course_restrictions = default_restrictions()

    if 'ai_policy_restrictions' in project:
        try:
            project_restrictions = validate_restrictions(project['ai_policy_restrictions'], allow_none=False)
        except ValueError as exc:
            raise PolicyConfigurationError(str(exc)) from None
    else:
        project_restrictions = default_restrictions()

    inherited, sources = merge_restrictions(course_restrictions, project_restrictions)

    has_course = isinstance(course, dict)
    if has_course and 'ai_activity_rules' in course:
        try:
            course_activity_rules: dict[str, bool] | None = validate_activity_rules(
                course['ai_activity_rules'],
                scope='course',
                allow_none=False,
            )
        except ValueError as exc:
            raise PolicyConfigurationError(str(exc)) from None
    elif has_course:
        course_activity_rules = default_course_activity_rules()
    else:
        course_activity_rules = None

    if 'ai_activity_rules' in project:
        try:
            project_activity_rules = validate_activity_rules(
                project['ai_activity_rules'],
                scope='project',
                allow_none=False,
            )
        except ValueError as exc:
            raise PolicyConfigurationError(str(exc)) from None
    else:
        project_activity_rules = default_project_activity_rules()

    inherited_activity_rules, activity_sources = merge_activity_rules(
        course_activity_rules,
        project_activity_rules,
        has_course=has_course,
    )

    if 'ai_policy_overrides' in project:
        raw_overrides = project['ai_policy_overrides']
        if not isinstance(raw_overrides, list):
            raise PolicyConfigurationError('Project ai_policy_overrides must be a list.')
    else:
        raw_overrides = []
    all_overrides = [validate_override_record(item) for item in raw_overrides]
    active_overrides = [item for item in all_overrides if item['active']]

    effective = copy.deepcopy(inherited)
    effective_sources = dict(sources)
    overridden_rules = {item['rule'] for item in active_overrides}
    for rule in overridden_rules:
        if rule in BOOLEAN_RESTRICTION_KEYS:
            if inherited[rule]:
                effective[rule] = False
                effective_sources[rule] = 'overridden'
        elif rule in NUMERIC_RESTRICTION_KEYS:
            if inherited[rule] is not None:
                effective[rule] = None
                effective_sources[rule] = 'overridden'

    effective_activity = dict(inherited_activity_rules)
    effective_activity_sources = dict(activity_sources)
    for rule in overridden_rules:
        if rule in ACTIVITY_RULE_KEYS and not inherited_activity_rules[rule]:
            effective_activity[rule] = True
            effective_activity_sources[rule] = 'overridden'

    # `forbid_all_ai` is enforced in code and disables all AI assistance;
    # activity rules and activity-rule overrides never weaken it.
    blocked_by_forbid_all_ai = bool(effective['forbid_all_ai'])
    if blocked_by_forbid_all_ai:
        forbid_source = effective_sources['forbid_all_ai']
        for key in ACTIVITY_RULE_KEYS:
            effective_activity[key] = False
            effective_activity_sources[key] = forbid_source

    activity_rule_details: list[dict[str, Any]] = []
    for key in ACTIVITY_RULE_KEYS:
        meta = ACTIVITY_RULE_METADATA[key]
        activity_rule_details.append({
            'key': key,
            'label': meta['label'],
            'description': meta['description'],
            'allowed': effective_activity[key],
            'course_allowed': course_activity_rules[key] if course_activity_rules is not None else None,
            'project_allowed': project_activity_rules[key],
            'inherited_allowed': inherited_activity_rules[key],
            'source': effective_activity_sources[key],
            'enforcement': 'instruction',
            'enforcement_label': ACTIVITY_RULE_ENFORCEMENT_LABEL,
            'blocked_by_forbid_all_ai': blocked_by_forbid_all_ai,
        })

    if has_course:
        raw_course_style = course.get('citation_style') if 'citation_style' in course else DEFAULT_CITATION_STYLE
        try:
            course_citation_style = validate_citation_style(raw_course_style, allow_none=False)
        except ValueError as exc:
            raise PolicyConfigurationError(str(exc)) from None
        assert course_citation_style is not None
    else:
        course_citation_style = None

    raw_project_style = project.get('citation_style')
    try:
        project_citation_style = validate_citation_style(raw_project_style, allow_none=True)
    except ValueError as exc:
        raise PolicyConfigurationError(str(exc)) from None

    if has_course:
        assert course_citation_style is not None
        effective_citation_style = course_citation_style
        citation_style_source = 'course'
    else:
        effective_citation_style = project_citation_style or DEFAULT_CITATION_STYLE
        citation_style_source = 'project'

    course_text = str(course.get('ai_policy') or '').strip() if isinstance(course, dict) else ''
    project_text = str(project.get('ai_policy') or '').strip()
    if course_text and project_text:
        combined_text = f'Course syllabus policy:\n{course_text}\n\nProject policy note:\n{project_text}'
    else:
        combined_text = course_text or project_text

    return {
        'ai_policy_text': combined_text,
        'course_ai_policy_text': course_text,
        'syllabus_ai_statement': course_text,
        'project_ai_policy_text': project_text,
        'course_restrictions': course_restrictions,
        'project_restrictions': project_restrictions,
        'inherited_restrictions': inherited,
        'effective_restrictions': effective,
        'restriction_sources': effective_sources,
        'course_activity_rules': course_activity_rules,
        'project_activity_rules': project_activity_rules,
        'inherited_activity_rules': inherited_activity_rules,
        'effective_activity_rules': effective_activity,
        'activity_rule_sources': effective_activity_sources,
        'activity_rule_details': activity_rule_details,
        'activity_rules_blocked_by_forbid_all_ai': blocked_by_forbid_all_ai,
        'activity_rule_enforcement_label': ACTIVITY_RULE_ENFORCEMENT_LABEL,
        'activity_rule_enforcement_note': ACTIVITY_RULE_ENFORCEMENT_NOTE,
        'course_citation_style': course_citation_style,
        'project_citation_style': project_citation_style,
        'effective_citation_style': effective_citation_style,
        'effective_citation_style_label': citation_style_label(effective_citation_style),
        'citation_style_source': citation_style_source,
        'citation_style_note': CITATION_STYLE_PLANNED_NOTE,
        'all_overrides': all_overrides,
        'active_overrides': active_overrides,
        'source_permission_precedence': SOURCE_PERMISSION_PRECEDENCE_NOTE,
    }


def truncate_excerpt(text: str, max_chars: int) -> tuple[str, bool]:
    """Strictly truncate `text` to at most `max_chars` without splitting Unicode combining marks."""
    if not is_strict_int(max_chars) or max_chars < 1:
        raise ValueError('max_chars must be a positive integer.')
    if len(text) <= max_chars:
        return text, False
    if max_chars == 1:
        return '…', True
    budget = max_chars - 1
    cut = budget
    if cut < len(text) and unicodedata.category(text[cut]) in ('Mn', 'Mc', 'Me'):
        while cut > 0 and unicodedata.category(text[cut - 1]) in ('Mn', 'Mc', 'Me'):
            cut -= 1
        if cut > 0:
            cut -= 1
    if cut == 0:
        return '…', True
    prefix = text[:cut].rstrip()
    if not prefix:
        prefix = text[:cut]
    clipped = prefix + '…'
    return clipped, True
