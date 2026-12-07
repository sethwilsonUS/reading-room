"""First-run welcome state, books-folder setup, and read-only demo preview.

Design invariants:
- Read-only inspection (`welcome_state`, `welcome_prompt`, `help_state`, and
  `demo_*`) never mutates disk state inside the user's library, never contacts
  macOS Keychain, and never starts paid AI work.
- Existing configured libraries are detected conservatively and never clobbered:
  they start with `first_run_settled=True` so welcome never interrupts an
  existing user unprompted, while remaining reopenable from Help.
- Once completed or skipped, `first_run_settled` remains True permanently even
  when the tour is reopened from Help.
- No welcome step enables paid features or contacts any external network host.
"""
from __future__ import annotations

import atexit
import errno
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import tempfile
import threading
from typing import Any

from . import exact_index
from .assistant.budget import ASSISTANT_COSTS_FILENAME
from .assistant.chat import PRIVATE_CHAT_DB_FILENAME
from .assistant.project_chat import PROJECT_CHAT_JOURNAL_DIRNAME
from .assistant.settings import assistant_config_summary, read_assistant_config
from .demo import DemoLibrary, create_demo
from .finish_submit import FINISH_SUBMIT_DIRNAME
from .install_defaults import _split_existing_prefix, paths_overlap
from .onboarding import checkout_path, initialize as initialize_library
from .passage_pointers import POINTER_STORE_FILENAME
from .pre_submission_check import PRE_SUBMISSION_ACKS_FILENAME
from .projects import LEGACY_SERIES_ARCHIVE_FILENAME, STORE_FILENAME as PROJECTS_FILENAME
from .public_config import _legacy_paid_authorization, read_settings
from .quotation_check import ACKNOWLEDGMENTS_FILENAME as QUOTATION_ACKS_FILENAME
from .storage import atomic_json, now, writer
from .studio_proofread import PROOFREAD_CHECKPOINTS_DIRNAME
from .usage_migration import MIGRATIONS_DIRNAME as USAGE_MIGRATIONS_DIRNAME, USAGE_FILENAME
from .work_records import WORK_RECORDS_DIRNAME

WELCOME_SCHEMA_VERSION = 1
WELCOME_FILENAME = 'welcome.json'
MAX_WELCOME_BYTES = 65_536
MAX_WELCOME_JSON_DEPTH = 32
MAX_BOOKS_FOLDER_LEN = 1024
MAX_DEMO_QUERY_LEN = 300

WELCOME_STEPS: tuple[str, ...] = (
    'books-folder',
    'display',
    'tour',
    'demo',
    'ai-assistant',
)

WELCOME_STEP_INFO: dict[str, dict[str, Any]] = {
    'books-folder': {
        'id': 'books-folder',
        'number': 1,
        'title': 'Choose your books folder',
        'short_title': 'Books folder',
        'summary': 'Confirm where your books live on this Mac.',
    },
    'display': {
        'id': 'display',
        'number': 2,
        'title': 'Pick a theme and text size',
        'short_title': 'Theme & text size',
        'summary': 'Choose colors and reading text size that feel comfortable.',
    },
    'tour': {
        'id': 'tour',
        'number': 3,
        'title': 'Tour the main places',
        'short_title': 'Main places',
        'summary': 'See Library, Projects, Chat, Check & Proofread Studio, and Finish and submit.',
    },
    'demo': {
        'id': 'demo',
        'number': 4,
        'title': 'Try the demo library',
        'short_title': 'Demo library',
        'summary': 'Search and inspect a fictional demonstration book with no setup needed.',
    },
    'ai-assistant': {
        'id': 'ai-assistant',
        'number': 5,
        'title': 'Set up the AI assistant (optional)',
        'short_title': 'AI assistant',
        'summary': 'Keep AI off for now, or open AI assistant settings to review consent and limits.',
    },
}

_VALID_STATUSES = frozenset({'pending', 'in_progress', 'completed', 'skipped'})
_DEMO_PASSAGE_ID_RE = re.compile(r'^[A-Za-z0-9_.:-]{1,160}$')
_FORBIDDEN_SYSTEM_ROOTS = frozenset({
    '/',
    '/System',
    '/Library',
    '/Applications',
    '/usr',
    '/bin',
    '/sbin',
    '/etc',
    '/var',
    '/private',
    '/Volumes',
    '/dev',
    '/proc',
    '/sys',
})

_DEMO_LOCK = threading.Lock()
_DEMO_DIR: Path | None = None
_DEMO_LIB: DemoLibrary | None = None


def _cleanup_demo_dir(path: str) -> None:
    shutil.rmtree(path, ignore_errors=True)


def _reject_json_constant(token: str) -> None:
    raise ValueError(f'Welcome state contains unsupported JSON constant {token!r}.')


def _assert_no_surrogates_and_depth(value: Any, *, max_depth: int = MAX_WELCOME_JSON_DEPTH) -> None:
    stack: list[tuple[Any, int]] = [(value, 0)]
    while stack:
        item, depth = stack.pop()
        if depth > max_depth:
            raise ValueError('Welcome state is nested too deeply.')
        if isinstance(item, str):
            try:
                item.encode('utf-8')
            except UnicodeEncodeError as exc:
                raise ValueError('Welcome state contains unpaired Unicode surrogate characters.') from exc
        elif isinstance(item, dict):
            for key, child in item.items():
                stack.append((key, depth + 1))
                stack.append((child, depth + 1))
        elif isinstance(item, list):
            for child in item:
                stack.append((child, depth + 1))


def _is_demo_library(lib: Any) -> bool:
    return isinstance(lib, DemoLibrary) or bool(getattr(lib, '_is_demo', False))


def _lstat_or_none(path: Path) -> os.stat_result | None:
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def _dir_has_entry(directory: Path, *, suffix: str | None = None, dirs_only: bool = False) -> bool:
    st = _lstat_or_none(directory)
    if st is None or stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        return False
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                if dirs_only:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            return True
                    except OSError:
                        continue
                elif suffix is not None:
                    if entry.name.endswith(suffix):
                        return True
                else:
                    return True
    except OSError:
        return False
    return False


def _read_regular_json(path: Path, *, max_bytes: int = MAX_WELCOME_BYTES, label: str = 'Welcome state') -> dict[str, Any] | None:
    """Read a small regular JSON object safely with O_NOFOLLOW + bounded read."""
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f'{label} must not be a symbolic link.') from None
        if exc.errno == errno.ENXIO:
            raise ValueError(f'{label} must be an ordinary file.') from None
        raise ValueError(f'{label} is unreadable ({exc.strerror or "OS error"}).') from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f'{label} must be an ordinary file.')
        chunks: list[bytes] = []
        remaining = max_bytes + 1
        while remaining > 0:
            chunk = os.read(fd, min(remaining, 16_384))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw_bytes = b''.join(chunks)
        if len(raw_bytes) > max_bytes:
            raise ValueError(f'{label} exceeds the safety size limit.')
    except OSError as exc:
        raise ValueError(f'{label} is unreadable ({exc.strerror or "OS error"}).') from None
    finally:
        os.close(fd)
    try:
        parsed = json.loads(raw_bytes.decode('utf-8'), parse_constant=_reject_json_constant)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        raise ValueError(f'{label} is unreadable or corrupt.') from None
    if not isinstance(parsed, dict):
        raise ValueError(f'{label} must be a JSON object.')
    _assert_no_surrogates_and_depth(parsed)
    return parsed


def _canonical_completed_steps(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        raise ValueError('Welcome state completed_steps must be a list.')
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str) or item not in WELCOME_STEP_INFO:
            raise ValueError('Welcome state contains an unrecognized completed step.')
        seen.add(item)
    return [step for step in WELCOME_STEPS if step in seen]


def _validate_welcome_record(raw: dict[str, Any]) -> dict[str, Any]:
    version = raw.get('schema_version')
    if type(version) is not int or version != WELCOME_SCHEMA_VERSION:
        raise ValueError('Welcome state uses an unsupported schema version.')
    status = raw.get('status')
    if not isinstance(status, str) or status not in _VALID_STATUSES:
        raise ValueError('Welcome state has an invalid status.')
    current_step = raw.get('current_step')
    if not isinstance(current_step, str) or current_step not in WELCOME_STEP_INFO:
        raise ValueError('Welcome state has an invalid current_step.')
    completed_steps = _canonical_completed_steps(raw.get('completed_steps', []))
    first_run_settled = raw.get('first_run_settled')
    if type(first_run_settled) is not bool:
        raise ValueError('Welcome state first_run_settled must be true or false.')
    books_folder_confirmed = raw.get('books_folder_confirmed')
    if type(books_folder_confirmed) is not bool:
        raise ValueError('Welcome state books_folder_confirmed must be true or false.')
    chosen_books_folder = raw.get('chosen_books_folder')
    if chosen_books_folder is not None:
        if not isinstance(chosen_books_folder, str) or not chosen_books_folder.strip() or len(chosen_books_folder) > MAX_BOOKS_FOLDER_LEN:
            raise ValueError('Welcome state chosen_books_folder is invalid.')
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in chosen_books_folder):
            raise ValueError('Welcome state chosen_books_folder contains control characters.')
    for ts_field in ('started_at', 'updated_at', 'completed_at', 'skipped_at'):
        ts_val = raw.get(ts_field)
        if ts_val is not None and (not isinstance(ts_val, str) or len(ts_val) > 64):
            raise ValueError(f'Welcome state {ts_field} is invalid.')
    return {
        'schema_version': WELCOME_SCHEMA_VERSION,
        'status': status,
        'current_step': current_step,
        'completed_steps': completed_steps,
        'first_run_settled': first_run_settled or status in ('completed', 'skipped'),
        'books_folder_confirmed': books_folder_confirmed,
        'chosen_books_folder': chosen_books_folder,
        'started_at': raw.get('started_at'),
        'updated_at': raw.get('updated_at'),
        'completed_at': raw.get('completed_at'),
        'skipped_at': raw.get('skipped_at'),
    }


def _read_welcome_record(state: Path) -> tuple[dict[str, Any] | None, str | None]:
    """Read `.library/welcome.json` safely, returning `(record, error)`."""
    try:
        state_info = state.lstat()
    except FileNotFoundError:
        return None, None
    except OSError as exc:
        return None, f'Library state directory is unreadable ({exc.strerror or "OS error"}).'
    if stat.S_ISLNK(state_info.st_mode) or not stat.S_ISDIR(state_info.st_mode):
        return None, 'Library state directory must be an ordinary directory.'
    try:
        raw = _read_regular_json(state / WELCOME_FILENAME, label='Welcome state')
    except ValueError as exc:
        return None, str(exc)
    if raw is None:
        return None, None
    try:
        return _validate_welcome_record(raw), None
    except ValueError as exc:
        return None, str(exc)


def _assert_safe_dir_ancestors(target: Path, *, label: str) -> None:
    """Walk every existing ancestor of `target` with lstat; reject symlinks and non-dirs."""
    cur = target
    ancestors: list[Path] = []
    while True:
        ancestors.append(cur)
        if cur.parent == cur:
            break
        cur = cur.parent
    ancestors.reverse()
    for part in ancestors:
        st = _lstat_or_none(part)
        if st is None:
            continue
        if stat.S_ISLNK(st.st_mode):
            # Allow platform root symlinks like macOS /var -> private/var or /tmp -> private/tmp
            # ONLY when `part` is a top-level system alias and not the target itself.
            if part != target and len(part.parts) <= 2 and str(part) in {'/tmp', '/var', '/etc'}:
                continue
            raise ValueError(f'{label} cannot use a symbolic link ({part.name or part}).')
        if not stat.S_ISDIR(st.st_mode):
            raise ValueError(f'{label} must be a folder, not an existing file.')


def _write_welcome_record(state: Path, record: dict[str, Any]) -> None:
    """Atomically persist `welcome.json`, rejecting symlinked state dirs or files."""
    _assert_safe_dir_ancestors(state, label='Library state directory')
    state.mkdir(parents=True, exist_ok=True)
    target = state / WELCOME_FILENAME
    st = _lstat_or_none(target)
    if st is not None:
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise ValueError('Welcome state file must be an ordinary file, not a symbolic link.')
    validated = _validate_welcome_record(record)
    atomic_json(target, validated)


_EXISTING_LIBRARY_FILES: tuple[str, ...] = (
    'current.json',
    PROJECTS_FILENAME,
    LEGACY_SERIES_ARCHIVE_FILENAME,
    'curation.jsonl',
    USAGE_FILENAME,
    'costs.jsonl',
    ASSISTANT_COSTS_FILENAME,
    'ai-permissions.json',
    'ai-permissions-history.jsonl',
    PRIVATE_CHAT_DB_FILENAME,
    'page-witnesses.jsonl',
    'selections.jsonl',
    'passage-history.sqlite3',
    POINTER_STORE_FILENAME,
    QUOTATION_ACKS_FILENAME,
    PRE_SUBMISSION_ACKS_FILENAME,
    'source-aliases.json',
    'superseded-acquisitions.json',
    'semantic.json',
)


def _read_indexed_book_count(lib: Any) -> int | None:
    """Return the active exact-index work count, or `None` if unavailable."""
    state = getattr(lib, 'state', None)
    if not isinstance(state, Path):
        return 0
    state_st = _lstat_or_none(state)
    if state_st is None:
        return 0
    if stat.S_ISLNK(state_st.st_mode) or not stat.S_ISDIR(state_st.st_mode):
        return None
    current_path = state / 'current.json'
    st = _lstat_or_none(current_path)
    if st is None:
        return 0
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return None
    try:
        active = _read_regular_json(current_path, label='Active exact index pointer')
    except ValueError:
        return None
    if not active:
        return None
    gen_root = exact_index.generations_root(lib)
    gen_st = _lstat_or_none(gen_root)
    if gen_st is None or stat.S_ISLNK(gen_st.st_mode) or not stat.S_ISDIR(gen_st.st_mode):
        return None
    if not exact_index.is_sharded_active(active):
        db_name = active.get('database')
        if (
            not isinstance(db_name, str)
            or not db_name
            or '/' in db_name
            or '\\' in db_name
            or db_name in {'.', '..'}
        ):
            return None
        db_path = gen_root / db_name
        db_st = _lstat_or_none(db_path)
        if db_st is None or stat.S_ISLNK(db_st.st_mode) or not stat.S_ISREG(db_st.st_mode):
            return None
    try:
        with exact_index.open_exact_db(lib) as db:
            if getattr(db, 'is_sharded', False):
                return len(db.work_ids)
            row = db.execute('SELECT COUNT(*) FROM works').fetchone()
            return int(row[0]) if row is not None else 0
    except (OSError, ValueError, sqlite3.Error, KeyError, TypeError, AttributeError):
        return None


def _catalog_has_content(state: Path) -> bool:
    st = _lstat_or_none(state / 'catalog.json')
    if st is None:
        return False
    try:
        cat = _read_regular_json(state / 'catalog.json', max_bytes=16 * 1024 * 1024, label='Catalog')
    except ValueError:
        # Unreadable/existing catalog still indicates a non-fresh library; stay conservative.
        return True
    if not isinstance(cat, dict):
        return True
    works = cat.get('works')
    files = cat.get('files')
    return bool((isinstance(works, dict) and works) or (isinstance(files, dict) and files))


def is_existing_configured_library(lib: Any) -> bool:
    """Detect an existing, already-used library conservatively without modifying disk.

    A fresh library created by `bin/library init` has `config.json` (paid features
    off), `defaults-initialized.json` (`existing_library: false`), default
    `taxonomy.json`, and default `focuses/` — and returns `False` so first-launch
    welcome opens as expected.
    """
    if _is_demo_library(lib):
        return True
    state = getattr(lib, 'state', None)
    if not isinstance(state, Path):
        return False
    state_info = _lstat_or_none(state)
    if state_info is None or stat.S_ISLNK(state_info.st_mode) or not stat.S_ISDIR(state_info.st_mode):
        return False

    try:
        defaults_marker = _read_regular_json(state / 'defaults-initialized.json', label='Defaults marker')
    except ValueError:
        defaults_marker = None
    if isinstance(defaults_marker, dict) and defaults_marker.get('existing_library') is True:
        return True

    # Run O(1) stat/scandir checks before parsing catalog.json or config.json.
    for artifact in _EXISTING_LIBRARY_FILES:
        if _lstat_or_none(state / artifact) is not None:
            return True

    for dirname in (
        'intakes',
        'acquisitions',
        'reviews',
        'review-jobs',
        FINISH_SUBMIT_DIRNAME,
        PROJECT_CHAT_JOURNAL_DIRNAME,
        PROOFREAD_CHECKPOINTS_DIRNAME,
        'selections',
    ):
        if _dir_has_entry(state / dirname, suffix='.json'):
            return True
    if _dir_has_entry(state / WORK_RECORDS_DIRNAME, dirs_only=True) or _dir_has_entry(
        state / WORK_RECORDS_DIRNAME,
        suffix='.json',
    ):
        return True
    if _dir_has_entry(state / USAGE_MIGRATIONS_DIRNAME):
        return True
    if _dir_has_entry(state / 'semantic'):
        return True

    if _catalog_has_content(state):
        return True

    try:
        cfg = read_settings(state)
    except ValueError:
        # Corrupt config on an existing directory: never interrupt or clobber.
        return True
    if cfg:
        if cfg.get('openai_env_file') or cfg.get('local_base_url'):
            return True
        budget = cfg.get('budget')
        if isinstance(budget, dict) and budget.get('accepted_at'):
            return True
        semantic = cfg.get('semantic')
        if isinstance(semantic, dict) and (
            semantic.get('enabled') is True or semantic.get('full_build_approved') is True
        ):
            return True
        review = cfg.get('metadata_review')
        if isinstance(review, dict) and review.get('enabled') is True:
            return True
        assistant = cfg.get('assistant')
        if isinstance(assistant, dict) and (
            assistant.get('enabled') is True or assistant.get('consent_recorded_at')
        ):
            return True
        assistant_budget = cfg.get('assistant_budget')
        if isinstance(assistant_budget, dict) and assistant_budget.get('accepted_at'):
            return True
        try:
            if _legacy_paid_authorization(state, cfg):
                return True
        except ValueError:
            return True

    return False


def _resolve_binding_path(lib: Any) -> Path | None:
    """Resolve `.reading-room/local.json` strictly when configured for this run.

    Tests that construct `Library(tmp_path)` without setting `_binding_path` or
    `READING_ROOM_BINDING_PATH` return `None` so tests never touch the checkout's
    real `.reading-room/local.json`.
    """
    injected = getattr(lib, '_binding_path', None)
    if isinstance(injected, Path):
        return injected
    if isinstance(injected, str) and injected.strip():
        return Path(injected.strip())
    raw = os.environ.get('READING_ROOM_BINDING_PATH', '').strip()
    if raw:
        return Path(raw)
    return None


def _resolve_checkout_dir(lib: Any, binding_path: Path | None) -> Path | None:
    injected = getattr(lib, '_checkout_path', None)
    if isinstance(injected, Path):
        return injected
    if binding_path is not None and binding_path.parent.name == '.reading-room':
        return binding_path.parent.parent
    return checkout_path()


def _dir_writable(path: Path) -> bool:
    cur = path
    while not cur.exists() and cur != cur.parent:
        cur = cur.parent
    return cur.is_dir() and os.access(cur, os.W_OK | os.X_OK)


def _paid_features_off_summary(state: Path) -> tuple[bool, bool, bool]:
    """Return `(semantic_enabled, automatic_metadata_review, config_unavailable)` read-only."""
    try:
        cfg = read_settings(state)
    except ValueError:
        return False, False, True
    semantic = cfg.get('semantic') if isinstance(cfg.get('semantic'), dict) else {}
    review = cfg.get('metadata_review') if isinstance(cfg.get('metadata_review'), dict) else {}
    return bool(semantic.get('enabled') is True), bool(review.get('enabled') is True), False


def _paid_ai_status_phrase(state: Path, *, existing_library: bool) -> str:
    """Return an honest plain-language summary of paid AI state in `state` without changing it."""
    semantic_on, review_on, cfg_unavail = _paid_features_off_summary(state)
    if cfg_unavail:
        return 'Your existing paid AI settings were not changed.'
    try:
        assistant_cfg = read_assistant_config(state)
    except ValueError:
        return 'Your existing paid AI settings were not changed.'
    assistant_on = bool(assistant_cfg.get('enabled') is True)
    if assistant_on or semantic_on or review_on:
        return 'Your existing paid AI settings and permissions were kept unchanged.'
    if existing_library:
        return 'Your existing library settings were kept unchanged, and paid AI features remain off.'
    return 'Paid AI features stay off by default.'


def _build_steps_list(current_step: str, completed_steps: list[str]) -> list[dict[str, Any]]:
    completed_set = set(completed_steps)
    items: list[dict[str, Any]] = []
    for step_id in WELCOME_STEPS:
        meta = WELCOME_STEP_INFO[step_id]
        items.append({
            'id': meta['id'],
            'number': meta['number'],
            'title': meta['title'],
            'short_title': meta['short_title'],
            'summary': meta['summary'],
            'completed': step_id in completed_set,
            'current': step_id == current_step,
        })
    return items


def welcome_state(lib: Any) -> dict[str, Any]:
    """Build the read-only welcome state payload for `/welcome`, `/help`, and `/api/welcome`."""
    state = getattr(lib, 'state', None)
    root = getattr(lib, 'root', None)
    is_demo = _is_demo_library(lib)
    if not isinstance(state, Path) or not isinstance(root, Path):
        return {
            'status': 'completed',
            'first_run_settled': True,
            'should_auto_open': False,
            'existing_library': True,
            'is_demo': is_demo,
            'current_step': WELCOME_STEPS[0],
            'step_number': 1,
            'total_steps': len(WELCOME_STEPS),
            'completed_steps': [],
            'steps': _build_steps_list(WELCOME_STEPS[0], []),
            'completed_at': None,
            'skipped_at': None,
            'state_unavailable': False,
            'state_error': '',
            'books_folder': {
                'current_path': '',
                'chosen_path': '',
                'pending_switch': False,
                'exists': False,
                'writable': False,
                'confirmed': True,
                'book_count': 0,
                'root_source': 'default',
                'binding_available': False,
                'env_override_active': False,
            },
            'assistant': {
                'enabled': False,
                'provider': 'openai',
                'budget_accepted': False,
                'unavailable': False,
                'all_paid_features_off': True,
                'settings_url': '/settings/ai',
            },
        }
    record, state_error = _read_welcome_record(state)
    state_unavailable = state_error is not None
    existing_library = is_existing_configured_library(lib)

    if record is not None:
        status = record['status']
        current_step = record['current_step']
        completed_steps = list(record['completed_steps'])
        first_run_settled = bool(record['first_run_settled']) or status in ('completed', 'skipped')
        books_folder_confirmed = bool(record['books_folder_confirmed'])
        chosen_folder = record.get('chosen_books_folder') or str(lib.root)
        completed_at = record.get('completed_at')
        skipped_at = record.get('skipped_at')
    else:
        status = 'completed' if existing_library and not is_demo else 'pending'
        current_step = WELCOME_STEPS[0]
        completed_steps = []
        first_run_settled = existing_library or is_demo
        books_folder_confirmed = existing_library
        chosen_folder = str(lib.root)
        completed_at = None
        skipped_at = None

    should_auto_open = not state_unavailable and not is_demo and not first_run_settled

    binding_path = _resolve_binding_path(lib)
    root_source = os.environ.get('READING_ROOM_ROOT_SOURCE', '').strip()
    if not root_source:
        root_source = 'LIBRARY_ROOT' if os.environ.get('LIBRARY_ROOT', '').strip() else 'default'
    env_override_active = binding_path is None and bool(os.environ.get('LIBRARY_ROOT', '').strip())
    pending_switch = False
    if chosen_folder:
        chosen_path_obj = Path(chosen_folder)
        try:
            if chosen_path_obj.exists() and root.exists():
                pending_switch = not os.path.samefile(chosen_path_obj, root)
            else:
                pending_switch = chosen_folder != str(root)
        except OSError:
            pending_switch = chosen_folder != str(root)

    assistant_summary = assistant_config_summary(state)
    semantic_enabled, review_enabled, config_unavailable = _paid_features_off_summary(state)
    assistant_enabled = bool(assistant_summary.get('enabled'))
    assistant_unavailable = bool(assistant_summary.get('unavailable')) or config_unavailable
    budget_info = assistant_summary.get('budget') if isinstance(assistant_summary.get('budget'), dict) else {}
    budget_accepted = bool(budget_info.get('accepted'))

    step_meta = WELCOME_STEP_INFO[current_step]

    return {
        'status': status,
        'first_run_settled': first_run_settled,
        'should_auto_open': should_auto_open,
        'existing_library': existing_library,
        'is_demo': is_demo,
        'current_step': current_step,
        'step_number': step_meta['number'],
        'total_steps': len(WELCOME_STEPS),
        'completed_steps': completed_steps,
        'steps': _build_steps_list(current_step, completed_steps),
        'completed_at': completed_at,
        'skipped_at': skipped_at,
        'state_unavailable': state_unavailable,
        'state_error': state_error or '',
        'books_folder': {
            'current_path': str(lib.root),
            'chosen_path': chosen_folder,
            'pending_switch': pending_switch,
            'exists': lib.root.is_dir(),
            'writable': _dir_writable(lib.root),
            'confirmed': books_folder_confirmed,
            'book_count': _read_indexed_book_count(lib),
            'root_source': root_source,
            'binding_available': binding_path is not None,
            'env_override_active': env_override_active,
        },
        'assistant': {
            'enabled': assistant_enabled,
            'provider': str(assistant_summary.get('provider') or 'openai'),
            'budget_accepted': budget_accepted,
            'unavailable': assistant_unavailable,
            'all_paid_features_off': (
                not assistant_unavailable
                and not assistant_enabled
                and not semantic_enabled
                and not review_enabled
            ),
            'settings_url': '/settings/ai',
        },
    }


def welcome_prompt(lib: Any) -> dict[str, Any]:
    """O(1), fault-isolated lightweight summary for `GET /` (`SearchData.welcome_prompt`).

    Reads `.library/welcome.json` directly without opening `catalog.json`, the
    active exact index, or `assistant-costs.jsonl`. Only consults
    `is_existing_configured_library()` when `welcome.json` is absent.
    """
    is_demo = _is_demo_library(lib)
    state = getattr(lib, 'state', None)
    root = getattr(lib, 'root', None)
    if is_demo or not isinstance(state, Path) or not isinstance(root, Path):
        return {
            'should_auto_open': False,
            'status': 'pending' if is_demo else 'completed',
            'current_step': WELCOME_STEPS[0],
            'step_number': 1,
            'total_steps': len(WELCOME_STEPS),
            'first_run_settled': True,
            'unavailable': False,
        }
    try:
        record, state_error = _read_welcome_record(state)
        if state_error is not None:
            return {
                'should_auto_open': False,
                'status': 'unavailable',
                'current_step': WELCOME_STEPS[0],
                'step_number': 1,
                'total_steps': len(WELCOME_STEPS),
                'first_run_settled': True,
                'unavailable': True,
            }
        if record is not None:
            status = str(record['status'])
            current_step = str(record['current_step'])
            first_run_settled = bool(record['first_run_settled']) or status in ('completed', 'skipped')
            return {
                'should_auto_open': not first_run_settled,
                'status': status,
                'current_step': current_step,
                'step_number': int(WELCOME_STEP_INFO[current_step]['number']),
                'total_steps': len(WELCOME_STEPS),
                'first_run_settled': first_run_settled,
                'unavailable': False,
            }
        existing_library = is_existing_configured_library(lib)
        return {
            'should_auto_open': not existing_library,
            'status': 'completed' if existing_library else 'pending',
            'current_step': WELCOME_STEPS[0],
            'step_number': 1,
            'total_steps': len(WELCOME_STEPS),
            'first_run_settled': existing_library,
            'unavailable': False,
        }
    except (OSError, ValueError, AttributeError):
        return {
            'should_auto_open': False,
            'status': 'unavailable',
            'current_step': WELCOME_STEPS[0],
            'step_number': 1,
            'total_steps': len(WELCOME_STEPS),
            'first_run_settled': True,
            'unavailable': True,
        }


def help_state(lib: Any) -> dict[str, Any]:
    """Build the read-only payload for `GET /help`."""
    welcome = welcome_state(lib)
    return {
        'welcome': welcome,
        'books_folder_path': welcome['books_folder']['current_path'],
        'book_count': welcome['books_folder']['book_count'],
        'assistant_enabled': welcome['assistant']['enabled'],
        'all_paid_features_off': welcome['assistant']['all_paid_features_off'],
    }


def _default_record(existing_library: bool) -> dict[str, Any]:
    ts = now()
    return {
        'schema_version': WELCOME_SCHEMA_VERSION,
        'status': 'completed' if existing_library else 'in_progress',
        'current_step': WELCOME_STEPS[0],
        'completed_steps': [],
        'first_run_settled': existing_library,
        'books_folder_confirmed': existing_library,
        'chosen_books_folder': None,
        'started_at': ts,
        'updated_at': ts,
        'completed_at': None,
        'skipped_at': None,
    }


def _load_or_init_record_locked(lib: Any) -> dict[str, Any]:
    existing_library = is_existing_configured_library(lib)
    record, err = _read_welcome_record(lib.state)
    if err is not None:
        # Refuse to overwrite a symbolic link; allow replacing a corrupt regular file.
        target = lib.state / WELCOME_FILENAME
        st = _lstat_or_none(target)
        if st is not None and (stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode)):
            raise ValueError(err)
        return _default_record(existing_library)
    if record is None:
        return _default_record(existing_library)
    return record


def update_welcome_progress(
    lib: Any,
    *,
    current_step: str,
    completed_step: str | None = None,
) -> dict[str, Any]:
    """Persist welcome step progress for resume without ever un-settling a finished library."""
    if _is_demo_library(lib):
        raise ValueError('This disposable demo is read-only. Start your own library to save welcome progress.')
    if current_step not in WELCOME_STEP_INFO:
        raise ValueError('Choose a valid welcome step.')
    if completed_step is not None and completed_step not in WELCOME_STEP_INFO:
        raise ValueError('Choose a valid completed welcome step.')

    saved_record: dict[str, Any] | None = None
    try:
        with writer(lib.state):
            record = _load_or_init_record_locked(lib)
            settled = bool(record['first_run_settled']) or record['status'] in ('completed', 'skipped')
            completed = set(record['completed_steps'])
            if completed_step is not None:
                completed.add(completed_step)
            record['completed_steps'] = [step for step in WELCOME_STEPS if step in completed]
            record['updated_at'] = now()
            if settled:
                # Never revert a completed or skipped welcome back into auto-opening on launch.
                record['first_run_settled'] = True
                if record['status'] not in ('completed', 'skipped'):
                    record['status'] = 'completed'
            else:
                record['status'] = 'in_progress'
                record['current_step'] = current_step
            _write_welcome_record(lib.state, record)
            saved_record = dict(record)
    except OSError as exc:
        raise ValueError(f'Could not save welcome progress ({exc.strerror or "filesystem error"}).') from None

    if saved_record is not None and not saved_record['first_run_settled']:
        _propagate_progress_to_chosen_folder(
            lib,
            chosen_folder=saved_record.get('chosen_books_folder'),
            source_record=saved_record,
            create_if_missing=False,
        )

    state = welcome_state(lib)
    step_meta = WELCOME_STEP_INFO[current_step]
    return {
        'ok': True,
        'message': f"Step {step_meta['number']} of {len(WELCOME_STEPS)}: {step_meta['title']}.",
        'welcome': state,
    }


def _validate_books_folder_input(raw_path: str, *, checkout: Path | None) -> Path:
    if not isinstance(raw_path, str):
        raise ValueError('Enter a folder path for your books.')
    cleaned = raw_path.strip()
    if not cleaned:
        raise ValueError('Enter a folder path for your books.')
    if len(cleaned) > MAX_BOOKS_FOLDER_LEN:
        raise ValueError(f'Keep the books folder path to {MAX_BOOKS_FOLDER_LEN:,} characters or fewer.')
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValueError('The books folder path contains unsupported control characters.')
    try:
        cleaned.encode('utf-8')
    except UnicodeEncodeError:
        raise ValueError('The books folder path contains invalid Unicode characters.') from None

    expanded = Path(os.path.expanduser(cleaned))
    if not expanded.is_absolute():
        raise ValueError('Enter a full folder path, such as ~/Documents/Reading Room.')
    normalized = Path(os.path.abspath(str(expanded)))

    if str(normalized) in _FORBIDDEN_SYSTEM_ROOTS:
        raise ValueError('Choose a personal folder for your books rather than a system folder.')

    _assert_safe_dir_ancestors(normalized, label='Books folder')

    anc, tail = _split_existing_prefix(normalized)
    canonical = anc.joinpath(*tail) if tail else anc

    if str(canonical) in _FORBIDDEN_SYSTEM_ROOTS:
        raise ValueError('Choose a personal folder for your books rather than a system folder.')

    try:
        home_resolved = Path.home().resolve()
        if canonical == home_resolved or (canonical.exists() and os.path.samefile(canonical, home_resolved)):
            raise ValueError(
                'Choose a subfolder inside your home folder (for example, ~/Documents/Reading Room) rather than your entire home folder.'
            )
    except OSError:
        pass

    if checkout is not None and paths_overlap(canonical, checkout):
        raise ValueError(
            'Choose a books folder outside the Reading Room application folder so your books stay separate from app updates.'
        )

    if not _dir_writable(canonical):
        raise ValueError('The Reading Room cannot write to that folder. Choose a folder you have permission to use.')

    return canonical


def _validate_checkout_binding_target(binding_path: Path) -> dict[str, Any]:
    folder = binding_path.parent
    _assert_safe_dir_ancestors(folder, label='Application settings folder')
    st = _lstat_or_none(binding_path)
    if st is not None and (stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode)):
        raise ValueError('Saved folder setting must be an ordinary file, not a symbolic link.')
    return _read_regular_json(binding_path, label='Saved folder setting') or {}


def _save_checkout_binding(binding_path: Path, target_root: Path) -> None:
    existing = _validate_checkout_binding_target(binding_path)
    folder = binding_path.parent
    folder.mkdir(parents=True, exist_ok=True)
    existing.update(schema_version=1, library_root=str(target_root))
    atomic_json(binding_path, existing)


def _restore_welcome_record_locked(
    state: Path,
    prev_record: dict[str, Any] | None,
    *,
    prev_exists: bool,
) -> None:
    """Best-effort rollback of `welcome.json` while the caller holds `writer(state)`."""
    try:
        target = state / WELCOME_FILENAME
        if prev_record is not None:
            _write_welcome_record(state, prev_record)
        elif not prev_exists:
            st = _lstat_or_none(target)
            if st is not None and stat.S_ISREG(st.st_mode):
                target.unlink()
    except (OSError, ValueError):
        return


def _propagate_progress_to_chosen_folder(
    lib: Any,
    *,
    chosen_folder: str | None,
    source_record: dict[str, Any],
    create_if_missing: bool,
) -> bool:
    """Mirror unfinished welcome progress into a fresh target books folder.

    Returns True only when a brand-new `welcome.json` was created in the target
    folder. Never touches an existing configured library or overwrites a
    pre-existing welcome record from another session.
    """
    if not chosen_folder:
        return False
    if source_record.get('first_run_settled') or source_record.get('status') in ('completed', 'skipped'):
        return False
    try:
        chosen = Path(chosen_folder)
        if not chosen.is_absolute():
            return False
        if chosen.exists() and lib.root.exists() and os.path.samefile(chosen, lib.root):
            return False
        if not chosen.is_dir():
            return False
        _assert_safe_dir_ancestors(chosen, label='Chosen books folder')
    except (OSError, ValueError):
        return False

    from .service import Library

    target_lib = Library(chosen)
    if is_existing_configured_library(target_lib):
        return False
    try:
        with writer(target_lib.state):
            existing, err = _read_welcome_record(target_lib.state)
            if err is not None:
                return False
            created_new = False
            if existing is None:
                if not create_if_missing:
                    return False
                created_new = True
                target_record = _default_record(False)
                if source_record.get('started_at'):
                    target_record['started_at'] = source_record['started_at']
            else:
                if existing['first_run_settled'] or existing['status'] != 'in_progress':
                    return False
                if not source_record.get('started_at') or existing.get('started_at') != source_record.get('started_at'):
                    return False
                target_record = dict(existing)
            target_record['status'] = 'in_progress'
            target_record['first_run_settled'] = False
            target_record['current_step'] = source_record['current_step']
            target_record['completed_steps'] = list(source_record['completed_steps'])
            target_record['books_folder_confirmed'] = True
            target_record['chosen_books_folder'] = str(chosen)
            target_record['updated_at'] = source_record.get('updated_at') or now()
            _write_welcome_record(target_lib.state, target_record)
            return created_new
    except (OSError, ValueError):
        return False


def confirm_or_change_books_folder(
    lib: Any,
    *,
    folder_path: str | None = None,
) -> dict[str, Any]:
    """Confirm the current books folder or choose a different one safely.

    Never moves, modifies, or uploads original books, never clobbers an existing
    configured library, and never enables any paid AI feature. Persists welcome
    state before committing `.reading-room/local.json` so a failed write leaves
    the previous binding intact.
    """
    if _is_demo_library(lib):
        raise ValueError('This disposable demo is read-only. Start your own library to choose a books folder.')

    binding_path = _resolve_binding_path(lib)
    checkout = _resolve_checkout_dir(lib, binding_path)
    raw = str(lib.root) if folder_path is None else folder_path
    candidate = _validate_books_folder_input(raw, checkout=checkout)

    same_as_current = False
    try:
        if candidate.exists() and lib.root.exists() and os.path.samefile(candidate, lib.root):
            same_as_current = True
    except OSError:
        same_as_current = str(candidate) == str(lib.root)

    if binding_path is not None:
        _validate_checkout_binding_target(binding_path)
        if not _dir_writable(binding_path.parent):
            raise ValueError('The Reading Room cannot update its saved folder setting in that location.')

    if same_as_current:
        current_existing = is_existing_configured_library(lib)
        try:
            if not lib.root.exists():
                lib.root.mkdir(parents=True, exist_ok=True)
            with writer(lib.state):
                prev_exists = _lstat_or_none(lib.state / WELCOME_FILENAME) is not None
                prev_record, prev_err = _read_welcome_record(lib.state)
                record = _load_or_init_record_locked(lib)
                settled = bool(record['first_run_settled']) or record['status'] in ('completed', 'skipped')
                completed = set(record['completed_steps'])
                completed.add('books-folder')
                record['completed_steps'] = [step for step in WELCOME_STEPS if step in completed]
                record['books_folder_confirmed'] = True
                record['chosen_books_folder'] = str(lib.root)
                record['updated_at'] = now()
                if not settled:
                    record['status'] = 'in_progress'
                    if record['current_step'] == 'books-folder':
                        record['current_step'] = 'display'
                _write_welcome_record(lib.state, record)
                if binding_path is not None:
                    try:
                        _save_checkout_binding(binding_path, lib.root)
                    except (OSError, ValueError) as exc:
                        if prev_err is None:
                            _restore_welcome_record_locked(lib.state, prev_record, prev_exists=prev_exists)
                        if isinstance(exc, ValueError):
                            raise
                        raise ValueError(
                            f'Could not save the books folder setting ({exc.strerror or "filesystem error"}).'
                        ) from None
        except OSError as exc:
            raise ValueError(f'Could not save the books folder setting ({exc.strerror or "filesystem error"}).') from None

        paid_phrase = _paid_ai_status_phrase(lib.state, existing_library=current_existing)
        return {
            'ok': True,
            'message': f'Books folder confirmed: {lib.root}. Your original books stay untouched here. {paid_phrase}',
            'welcome': welcome_state(lib),
        }

    # Different folder chosen: create it if needed and safely initialize `.library`
    # without clobbering any existing library settings, books, or permissions.
    from .service import Library

    saved_record: dict[str, Any] | None = None
    binding_saved = False
    try:
        candidate.mkdir(parents=True, exist_ok=True)
        resolved_candidate = candidate.resolve()
        target_lib = Library(resolved_candidate)
        target_was_existing = is_existing_configured_library(target_lib)
        initialize_library(target_lib)

        with writer(lib.state):
            prev_exists = _lstat_or_none(lib.state / WELCOME_FILENAME) is not None
            prev_record, prev_err = _read_welcome_record(lib.state)
            record = _load_or_init_record_locked(lib)
            settled = bool(record['first_run_settled']) or record['status'] in ('completed', 'skipped')
            completed = set(record['completed_steps'])
            completed.add('books-folder')
            record['completed_steps'] = [step for step in WELCOME_STEPS if step in completed]
            record['books_folder_confirmed'] = True
            record['chosen_books_folder'] = str(resolved_candidate)
            record['updated_at'] = now()
            if not settled:
                record['status'] = 'in_progress'
                if record['current_step'] == 'books-folder':
                    record['current_step'] = 'display'
            _write_welcome_record(lib.state, record)
            if binding_path is not None:
                try:
                    _save_checkout_binding(binding_path, resolved_candidate)
                    binding_saved = True
                except (OSError, ValueError) as exc:
                    if prev_err is None:
                        _restore_welcome_record_locked(lib.state, prev_record, prev_exists=prev_exists)
                    if isinstance(exc, ValueError):
                        raise
                    raise ValueError(
                        f'Could not save the books folder setting ({exc.strerror or "filesystem error"}).'
                    ) from None
            saved_record = dict(record)
    except OSError as exc:
        raise ValueError(f'Could not prepare that books folder ({exc.strerror or "filesystem error"}).') from None

    if saved_record is not None and not saved_record['first_run_settled'] and not target_was_existing:
        _propagate_progress_to_chosen_folder(
            lib,
            chosen_folder=str(resolved_candidate),
            source_record=saved_record,
            create_if_missing=True,
        )

    paid_phrase = _paid_ai_status_phrase(target_lib.state, existing_library=target_was_existing)
    if binding_saved:
        message = (
            f'Saved {resolved_candidate} as your books folder. Close and reopen The Reading Room when you finish '
            f'this welcome tour to switch to that folder. No existing books were moved or changed. {paid_phrase}'
        )
    else:
        message = (
            f'Prepared {resolved_candidate} as a books folder. No existing books were moved or changed. {paid_phrase} '
            'Because this session was started with an explicit folder setting, restart with that folder selected to switch to it.'
        )
    return {
        'ok': True,
        'message': message,
        'welcome': welcome_state(lib),
    }


def _propagate_settlement_to_chosen_folder(
    lib: Any,
    *,
    chosen_folder: str | None,
    source_record: dict[str, Any],
    target_status: str,
    timestamp: str,
) -> None:
    """When the user switched folders during welcome, record settlement in the new folder too.

    Never touches an existing configured library or overwrites a pre-existing
    welcome record belonging to an independent tour session.
    """
    if not chosen_folder:
        return
    try:
        chosen = Path(chosen_folder)
        if not chosen.is_absolute():
            return
        if chosen.exists() and lib.root.exists() and os.path.samefile(chosen, lib.root):
            return
        if not chosen.is_dir():
            return
        _assert_safe_dir_ancestors(chosen, label='Chosen books folder')
    except (OSError, ValueError):
        return

    from .service import Library

    target_lib = Library(chosen)
    if is_existing_configured_library(target_lib):
        return
    try:
        with writer(target_lib.state):
            existing, err = _read_welcome_record(target_lib.state)
            if err is not None:
                return
            if existing is not None:
                if existing['first_run_settled'] or existing['status'] in ('completed', 'skipped'):
                    return
                if not source_record.get('started_at') or existing.get('started_at') != source_record.get('started_at'):
                    return
                record = dict(existing)
            else:
                record = _default_record(False)
                if source_record.get('started_at'):
                    record['started_at'] = source_record['started_at']
            record['status'] = target_status
            record['first_run_settled'] = True
            record['books_folder_confirmed'] = True
            record['chosen_books_folder'] = str(chosen)
            record['updated_at'] = timestamp
            if target_status == 'completed':
                record['completed_at'] = timestamp
                record['current_step'] = WELCOME_STEPS[-1]
                record['completed_steps'] = list(WELCOME_STEPS)
            else:
                record['skipped_at'] = timestamp
            _write_welcome_record(target_lib.state, record)
    except (OSError, ValueError):
        # Settlement in the active library already succeeded; never fail completion over a secondary mirror.
        return


def complete_welcome(lib: Any) -> dict[str, Any]:
    """Mark the welcome tour completed so it never reappears unprompted."""
    if _is_demo_library(lib):
        raise ValueError('This disposable demo is read-only. Start your own library to save welcome progress.')
    ts = now()
    chosen_folder: str | None = None
    saved_record: dict[str, Any] | None = None
    try:
        with writer(lib.state):
            record = _load_or_init_record_locked(lib)
            record['status'] = 'completed'
            record['first_run_settled'] = True
            record['current_step'] = WELCOME_STEPS[-1]
            completed = set(record['completed_steps'])
            completed.update(WELCOME_STEPS)
            record['completed_steps'] = [step for step in WELCOME_STEPS if step in completed]
            record['updated_at'] = ts
            if not record.get('completed_at'):
                record['completed_at'] = ts
            chosen_folder = record.get('chosen_books_folder')
            _write_welcome_record(lib.state, record)
            saved_record = dict(record)
    except OSError as exc:
        raise ValueError(f'Could not save welcome completion ({exc.strerror or "filesystem error"}).') from None

    if saved_record is not None:
        _propagate_settlement_to_chosen_folder(
            lib,
            chosen_folder=chosen_folder,
            source_record=saved_record,
            target_status='completed',
            timestamp=ts,
        )
    return {
        'ok': True,
        'message': 'Welcome tour complete. You can reopen it anytime from Help.',
        'welcome': welcome_state(lib),
    }


def skip_welcome(lib: Any) -> dict[str, Any]:
    """Skip the welcome tour so it never reappears unprompted."""
    if _is_demo_library(lib):
        raise ValueError('This disposable demo is read-only. Start your own library to save welcome progress.')
    ts = now()
    chosen_folder: str | None = None
    saved_record: dict[str, Any] | None = None
    try:
        with writer(lib.state):
            record = _load_or_init_record_locked(lib)
            record['status'] = 'skipped'
            record['first_run_settled'] = True
            record['updated_at'] = ts
            if not record.get('skipped_at'):
                record['skipped_at'] = ts
            chosen_folder = record.get('chosen_books_folder')
            _write_welcome_record(lib.state, record)
            saved_record = dict(record)
    except OSError as exc:
        raise ValueError(f'Could not save skipping the welcome tour ({exc.strerror or "filesystem error"}).') from None

    if saved_record is not None:
        _propagate_settlement_to_chosen_folder(
            lib,
            chosen_folder=chosen_folder,
            source_record=saved_record,
            target_status='skipped',
            timestamp=ts,
        )
    return {
        'ok': True,
        'message': 'Welcome tour skipped. You can reopen it anytime from Help.',
        'welcome': welcome_state(lib),
    }


# ---------------------------------------------------------------------------
# Read-only, zero-paid-call in-app synthetic demo sandbox (Step 4)
# ---------------------------------------------------------------------------


def _get_demo_library() -> DemoLibrary:
    """Return a lazily initialized read-only synthetic demo library in temp storage."""
    global _DEMO_DIR, _DEMO_LIB
    with _DEMO_LOCK:
        if (
            _DEMO_LIB is not None
            and _DEMO_DIR is not None
            and (_DEMO_DIR / '.library' / 'current.json').is_file()
        ):
            return _DEMO_LIB
        folder = Path(tempfile.mkdtemp(prefix='reading-room-demo-preview-'))
        atexit.register(_cleanup_demo_dir, str(folder))
        _DEMO_DIR = folder
        _DEMO_LIB = create_demo(folder)
        return _DEMO_LIB


def demo_overview() -> dict[str, Any]:
    """Return read-only metadata for the synthetic demonstration book."""
    demo_lib = _get_demo_library()
    books = demo_lib.books()
    book = books[0] if books else {'id': '', 'title': 'The River and the Thread', 'author': 'Example Author'}
    return {
        'read_only': True,
        'paid_features_off': True,
        'notice': (
            'This demonstration book is invented sample text kept separate from your own books folder. '
            'Searching and reading here run locally with all paid AI features turned off.'
        ),
        'book': {
            'id': str(book.get('id', '')),
            'title': str(book.get('title', 'The River and the Thread')),
            'author': str(book.get('author', 'Example Author')),
            'description': 'An original fictional demonstration book with two short sections.',
        },
        'sample_queries': ['copper birds', 'silver bells', 'shared table'],
    }


def demo_search(query: str) -> dict[str, Any]:
    """Run local exact search against the read-only synthetic demonstration book."""
    if not isinstance(query, str):
        raise ValueError('Enter a word or phrase to search in the demo library.')
    cleaned = query.strip()
    if not cleaned:
        raise ValueError('Enter a word or phrase to search in the demo library.')
    if len(cleaned) > MAX_DEMO_QUERY_LEN:
        raise ValueError(f'Keep the demo search phrase to {MAX_DEMO_QUERY_LEN} characters or fewer.')
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValueError('The demo search phrase contains unsupported control characters.')
    demo_lib = _get_demo_library()
    result = demo_lib.search(cleaned, engine='exact', limit=5, connections=0)
    matches: list[dict[str, Any]] = []
    for hit in result.get('direct', []):
        matches.append({
            'id': str(hit.get('id', '')),
            'title': str(hit.get('title', '')),
            'attribution': str(hit.get('attribution', '')),
            'location': str(hit.get('location', '')),
            'text': str(hit.get('text', '')),
        })
    return {
        'query': cleaned,
        'engine': 'exact',
        'read_only': True,
        'paid_features_off': True,
        'matches': matches,
        'warnings': [str(w) for w in result.get('warnings', [])],
    }


def _demo_passage_exists(demo_lib: DemoLibrary, passage_id: str) -> bool:
    with demo_lib._db() as db:
        return db.execute('SELECT 1 FROM passages WHERE id=?', (passage_id,)).fetchone() is not None


def demo_read(passage_id: str) -> dict[str, Any]:
    """Read a synthetic demonstration passage in its surrounding section context."""
    if not isinstance(passage_id, str) or not _DEMO_PASSAGE_ID_RE.fullmatch(passage_id):
        raise ValueError('Choose a valid demonstration passage.')
    demo_lib = _get_demo_library()
    if not _demo_passage_exists(demo_lib, passage_id):
        raise LookupError('That demonstration passage was not found.')
    reading = demo_lib.read(passage_id, context=3)
    if not reading:
        raise LookupError('That demonstration passage was not found.')
    passage = reading.get('passage') or {}
    blocks: list[dict[str, Any]] = []
    for item in reading.get('blocks', []):
        blocks.append({
            'id': str(item.get('id', '')),
            'kind': str(item.get('kind', 'paragraph')),
            'text': str(item.get('text', '')),
            'location': str(item.get('location') or ''),
            'selected': bool(item.get('selected')),
        })
    return {
        'passage_id': passage_id,
        'title': str(passage.get('title', '')),
        'attribution': str(passage.get('attribution', '')),
        'location': str(passage.get('location', '')),
        'text': str(passage.get('text', '')),
        'blocks': blocks,
        'read_only': True,
    }


def demo_cite(passage_id: str) -> dict[str, Any]:
    """Build a Chicago citation draft with honest verification warnings for a demo passage."""
    if not isinstance(passage_id, str) or not _DEMO_PASSAGE_ID_RE.fullmatch(passage_id):
        raise ValueError('Choose a valid demonstration passage.')
    demo_lib = _get_demo_library()
    if not _demo_passage_exists(demo_lib, passage_id):
        raise LookupError('That demonstration passage was not found.')
    citation = demo_lib.cite(passage_id)
    if not citation:
        raise LookupError('That demonstration passage was not found.')
    return {
        'passage_id': passage_id,
        'full_note': str(citation.get('full_note', '')),
        'short_note': str(citation.get('short_note', '')),
        'bibliography': str(citation.get('bibliography', '')),
        'warnings': [str(w) for w in citation.get('warnings', [])],
        'read_only': True,
    }
