"""Opaque Passage pointer handles, near-miss heading/locator sanitizers, and local resolution.

Used by ``AgentCheckpoint`` in its explicit ``in_app_pointer`` dispatch mode so that
every **Local only** source reaches an in-app AI provider strictly as a **Passage pointer**
(source title/creator, sanitized heading, citation locator, and opaque handle) with zero
source wording (ADR 0018), while resolving locally back to the Reading Room reader or
Bookshare Web Reader handoff for the author's own reading.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
import contextlib
import errno
import fcntl
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
from typing import Any, Literal
import unicodedata
from urllib.parse import quote

from .ai_policy import (
    PolicyConfigurationError,
    _safe_os_error,
    assert_ordinary_path,
    reject_json_constant,
    validate_json_depth,
)
from .storage import fsync_dir, now, open_sqlite, stable
from .work_record.models import is_strict_int

DISPATCH_MODE_AGENT_CLI: Literal['agent_cli'] = 'agent_cli'
DISPATCH_MODE_IN_APP_POINTER: Literal['in_app_pointer'] = 'in_app_pointer'
DispatchMode = Literal['agent_cli', 'in_app_pointer']
VALID_DISPATCH_MODES: frozenset[str] = frozenset({
    DISPATCH_MODE_AGENT_CLI,
    DISPATCH_MODE_IN_APP_POINTER,
})

# Documented size limits for External AI allowed results in in-app pointer-only mode.
# Project AI policy may narrow these limits further, never broaden them.
IN_APP_EXTERNAL_MAX_CHARS = 12_000
IN_APP_EXTERNAL_MAX_BLOCKS = 40
IN_APP_EXTERNAL_SEARCH_HIT_MAX_CHARS = 2_000
IN_APP_EXTERNAL_SEARCH_TOTAL_CHARS = 16_000
IN_APP_POINTER_MAX_HEADING_CHARS = 140

POINTER_SCOPES: frozenset[str] = frozenset({
    'passage',
    'unit',
    'selection',
    'section',
    'work',
})
PointerScope = Literal['passage', 'unit', 'selection', 'section', 'work']

POINTER_HANDLE_RE = re.compile(r'^pp_[0-9a-f]{24}$')
POINTER_STORE_FILENAME = 'passage-pointers.sqlite3'
POINTER_LOCK_FILENAME = 'passage-pointers.lock'

POINTER_ONLY_WITHHELD_REASON = (
    'Source wording is withheld because this source’s AI processing permission is Local only. '
    'Use the passage pointer handle to direct the author to read or select the passage locally.'
)
POINTER_ONLY_PROJECT_REASON = (
    'Source wording is withheld because Project AI policy requires local-only handling. '
    'Use the passage pointer handle to direct the author to read or select the passage locally.'
)
POINTER_ONLY_UNRESOLVED_REASON = (
    'Source wording is withheld because the referenced source could not be verified as External AI allowed.'
)

_NOFOLLOW = getattr(os, 'O_NOFOLLOW', 0)

_WORD_TOKEN_RE = re.compile(r"[^\W_]+(?:['’][^\W_]+)*", re.UNICODE)
_NON_SPACE_SCRIPT_RE = re.compile(
    r'[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uac00-\ud7af\u0e00-\u0e7f]'
)
_NON_LATIN_LETTER_RE = re.compile(
    r'[\u0370-\u03ff\u0400-\u052f\u0590-\u077f\u0900-\u0dff\u10a0-\u10ff\u3040-\u9fff\uac00-\ud7af]'
)
_LINE_SPLIT_RE = re.compile(r'[\r\n]+|[.!?。！？]+')
_STOPWORDS: frozenset[str] = frozenset({
    'a', 'an', 'and', 'are', 'as', 'at', 'be', 'but', 'by', 'for', 'from',
    'has', 'have', 'he', 'her', 'his', 'in', 'into', 'is', 'it', 'its',
    'of', 'on', 'or', 'our', 'she', 'that', 'the', 'their', 'them', 'there',
    'these', 'they', 'this', 'those', 'to', 'was', 'we', 'were', 'what',
    'when', 'where', 'which', 'who', 'with', 'you', 'your',
})
_STRUCTURAL_PREFIX_WORDS: frozenset[str] = frozenset({
    'chapter', 'chap', 'ch', 'section', 'sec', 'part', 'pt', 'book', 'bk',
    'appendix', 'app', 'unit', 'lesson', 'volume', 'vol', 'introduction',
    'preface', 'foreword', 'epilogue', 'conclusion', 'prologue', 'afterword',
    'excursus', 'interlude', 'homily', 'sermon', 'lecture', 'essay', 'note',
    'notes', 'commentary', 'lemma', 'on', 'about', 'regarding',
})
_DANGLING_LEAD_RE = re.compile(
    r'^(?:commentary\s+on|notes?\s+on|excursus\s+on|reflections?\s+on|study\s+of|'
    r'analysis\s+of|lemma|quote|quotation|excerpt|on|about|regarding)\s*[:：—–\-]?\s*$',
    re.IGNORECASE,
)
_DOUBLE_QUOTE_SPAN_RE = re.compile(
    r'"[^"]*"|“[^”]*”|«[^»]*»|„[^“”"]*[“”"]|「[^」]*」|『[^』]*』'
)
_UNCLOSED_DOUBLE_QUOTE_RE = re.compile(r'["“«„「『].*$')
_SINGLE_QUOTE_SPAN_RE = re.compile(
    r"(?:(?<=^)|(?<=[\s(\[—–\-:;：]))(?:‘[^’]+’|'[^']+')(?=$|[\s)\].,;:!?—–\-])"
)
_UNCLOSED_CURLY_SINGLE_RE = re.compile(r'(?:(?<=^)|(?<=[\s(\[—–\-:;：]))‘.*$')
_UNCLOSED_ASCII_SINGLE_RE = re.compile(r"(?:(?<=^)|(?<=[\s(\[—–\-:;：]))'.*$")
_CLAUSE_SPLIT_RE = re.compile(r'(\s*(?::|：|—|–|\s-\s|;|；|\||｜|·|・|\s/\s)\s*)')
_MULTI_SENTENCE_RE = re.compile(
    r'(?<!\bch)(?<!\bsec)(?<!\bpt)(?<!\bvol)(?<!\bst)(?<!\bdr)(?<!\bno)'
    r'(?<!\bvv)(?<!\bpp)(?<!\bed)(?<!\bcf)(?<!\bfig)(?<!\bpl)(?<!\bvs)'
    r'(?<!\b[A-Za-z])(?<!\b\d)(?<!\b\d\d)[.!?]\s+[A-Z“"‘\'\(]'
)
_FORBIDDEN_LOCATOR_ORDINAL_RE = re.compile(
    r'\b(?:block|blocks|ordinal|ordinals|chunk|chunks|paragraph\s+index|screen\s+page)\b',
    re.IGNORECASE,
)


def _has_control_or_surrogate(value: str) -> bool:
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        return True
    try:
        value.encode('utf-8')
    except UnicodeEncodeError:
        return True
    return False


def validate_dispatch_mode(mode: Any) -> DispatchMode:
    """Validate an explicit ``AgentCheckpoint`` dispatch mode."""
    if not isinstance(mode, str) or mode not in VALID_DISPATCH_MODES:
        raise ValueError(
            f'Unsupported checkpoint dispatch_mode {mode!r}. '
            f'Expected one of: {", ".join(sorted(VALID_DISPATCH_MODES))}.'
        )
    if mode == DISPATCH_MODE_IN_APP_POINTER:
        return DISPATCH_MODE_IN_APP_POINTER
    return DISPATCH_MODE_AGENT_CLI


def validate_in_app_limit(value: Any, *, name: str, maximum: int) -> int:
    """Validate an optional narrowing in-app External AI size limit."""
    if not is_strict_int(value) or not (1 <= value <= maximum):
        raise ValueError(f'{name} must be an integer between 1 and {maximum}.')
    return int(value)


def validate_pointer_handle(handle: Any) -> str:
    """Strictly validate an opaque Passage pointer handle (``pp_<24hex>``)."""
    if not isinstance(handle, str) or _has_control_or_surrogate(handle) or POINTER_HANDLE_RE.fullmatch(handle) is None:
        raise ValueError('Passage pointer handle must match pp_<24 lowercase hex characters>.')
    return handle


def mint_pointer_handle(
    *,
    scope: str,
    target_id: str,
    work_id: str,
    block_id: str | None = None,
) -> str:
    """Deterministically mint an opaque ``pp_<24hex>`` handle from structural IDs only."""
    if not isinstance(scope, str) or scope not in POINTER_SCOPES:
        raise ValueError(f'Unsupported passage pointer scope {scope!r}.')
    if not isinstance(target_id, str) or not target_id.strip():
        raise ValueError('Passage pointer target_id must be a non-empty string.')
    if not isinstance(work_id, str) or not work_id.strip():
        raise ValueError('Passage pointer work_id must be a non-empty string.')
    clean_block = block_id.strip() if isinstance(block_id, str) and block_id.strip() else ''
    return stable('pp', 'v1', scope, target_id.strip(), work_id.strip(), clean_block)


def build_pointer_target(
    *,
    scope: PointerScope,
    target_id: str,
    work_id: str,
    passage_id: str | None = None,
    unit_id: str | None = None,
    section_id: str | None = None,
    selection_id: str | None = None,
    block_id: str | None = None,
) -> dict[str, Any]:
    """Construct a wording-free local pointer target record keyed by its opaque handle."""
    clean_target = target_id.strip()
    clean_work = work_id.strip()
    clean_block = block_id.strip() if isinstance(block_id, str) and block_id.strip() else None
    handle = mint_pointer_handle(
        scope=scope,
        target_id=clean_target,
        work_id=clean_work,
        block_id=clean_block,
    )
    return {
        'handle': handle,
        'scope': scope,
        'target_id': clean_target,
        'work_id': clean_work,
        'passage_id': passage_id.strip() if isinstance(passage_id, str) and passage_id.strip() else None,
        'unit_id': unit_id.strip() if isinstance(unit_id, str) and unit_id.strip() else None,
        'section_id': section_id.strip() if isinstance(section_id, str) and section_id.strip() else None,
        'selection_id': selection_id.strip() if isinstance(selection_id, str) and selection_id.strip() else None,
        'block_id': clean_block,
    }


def _assert_pointer_store_paths(state_dir: Path) -> Path:
    assert_ordinary_path(state_dir, 'Library state directory', expect_dir=True)
    db_path = state_dir / POINTER_STORE_FILENAME
    assert_ordinary_path(db_path, 'Passage pointer store', expect_dir=False)
    for suffix in ('-journal', '-wal', '-shm'):
        assert_ordinary_path(
            state_dir / f'{POINTER_STORE_FILENAME}{suffix}',
            f'Passage pointer store sidecar ({suffix})',
            expect_dir=False,
        )
    return db_path


@contextlib.contextmanager
def _pointer_store_lock(state_dir: Path):
    """Acquire a leaf-only exclusive file lock for `.library/passage-pointers.sqlite3`."""
    if not assert_ordinary_path(state_dir, 'Library state directory', expect_dir=True):
        raise PolicyConfigurationError('Library state directory does not exist.')
    lock_path = state_dir / POINTER_LOCK_FILENAME
    assert_ordinary_path(lock_path, 'Passage pointer lock', expect_dir=False)
    flags = os.O_CREAT | os.O_RDWR | os.O_APPEND | _NOFOLLOW
    try:
        fd = os.open(lock_path, flags, 0o600)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, getattr(errno, 'EMLINK', -1)):
            raise PolicyConfigurationError('Passage pointer lock must be an ordinary file, not a symlink.') from None
        raise PolicyConfigurationError(f'Passage pointer lock could not be opened: {_safe_os_error(exc)}') from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise PolicyConfigurationError('Passage pointer lock must be an ordinary file.')
    except Exception:
        os.close(fd)
        raise
    with os.fdopen(fd, 'a+') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def persist_pointer_targets(lib: Any, targets: Iterable[Mapping[str, Any]]) -> None:
    """Persist wording-free opaque handle -> local target mappings in `.library/passage-pointers.sqlite3`."""
    rows: list[tuple[str, str, str, str, str | None, str | None, str | None, str | None, str | None, str]] = []
    ts = now()
    seen: set[str] = set()
    for item in targets:
        if not isinstance(item, Mapping):
            continue
        handle = validate_pointer_handle(item.get('handle'))
        if handle in seen:
            continue
        scope = item.get('scope')
        target_id = item.get('target_id')
        work_id = item.get('work_id')
        if scope not in POINTER_SCOPES or not isinstance(target_id, str) or not target_id.strip():
            continue
        if not isinstance(work_id, str) or not work_id.strip():
            continue
        seen.add(handle)
        rows.append((
            handle,
            str(scope),
            target_id.strip(),
            work_id.strip(),
            str(item['passage_id']).strip() if isinstance(item.get('passage_id'), str) and item['passage_id'].strip() else None,
            str(item['unit_id']).strip() if isinstance(item.get('unit_id'), str) and item['unit_id'].strip() else None,
            str(item['section_id']).strip() if isinstance(item.get('section_id'), str) and item['section_id'].strip() else None,
            str(item['selection_id']).strip() if isinstance(item.get('selection_id'), str) and item['selection_id'].strip() else None,
            str(item['block_id']).strip() if isinstance(item.get('block_id'), str) and item['block_id'].strip() else None,
            ts,
        ))
    if not rows:
        return

    state_dir = Path(lib.state)
    with _pointer_store_lock(state_dir):
        db_path = _assert_pointer_store_paths(state_dir)
        existed = assert_ordinary_path(db_path, 'Passage pointer store', expect_dir=False)
        if not existed:
            try:
                create_fd = os.open(db_path, os.O_CREAT | os.O_EXCL | os.O_RDWR | _NOFOLLOW, 0o600)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, getattr(errno, 'EMLINK', -1)):
                    raise PolicyConfigurationError(
                        'Passage pointer store must be an ordinary file, not a symlink.'
                    ) from None
                raise PolicyConfigurationError(
                    f'Passage pointer store could not be created: {_safe_os_error(exc)}'
                ) from None
            try:
                os.close(create_fd)
            finally:
                fsync_dir(state_dir)
        try:
            with open_sqlite(db_path) as conn:
                conn.execute(
                    'CREATE TABLE IF NOT EXISTS passage_pointers('
                    'handle TEXT PRIMARY KEY, '
                    'scope TEXT NOT NULL, '
                    'target_id TEXT NOT NULL, '
                    'work_id TEXT NOT NULL, '
                    'passage_id TEXT, '
                    'unit_id TEXT, '
                    'section_id TEXT, '
                    'selection_id TEXT, '
                    'block_id TEXT, '
                    'created_at TEXT NOT NULL'
                    ') WITHOUT ROWID'
                )
                conn.executemany(
                    'INSERT OR IGNORE INTO passage_pointers('
                    'handle, scope, target_id, work_id, passage_id, unit_id, section_id, selection_id, block_id, created_at'
                    ') VALUES(?,?,?,?,?,?,?,?,?,?)',
                    rows,
                )
        except (sqlite3.Error, OSError) as exc:
            raise PolicyConfigurationError(
                f'Passage pointer store could not be updated: {_safe_os_error(exc) if isinstance(exc, OSError) else exc}'
            ) from None


def lookup_pointer_target(
    lib: Any,
    handle: str,
    *,
    registry: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Look up a validated opaque handle from an in-memory registry or `.library/passage-pointers.sqlite3`."""
    clean_handle = validate_pointer_handle(handle)
    if registry is not None and clean_handle in registry:
        entry = registry[clean_handle]
        if isinstance(entry, Mapping):
            return {
                'handle': clean_handle,
                'scope': entry.get('scope'),
                'target_id': entry.get('target_id'),
                'work_id': entry.get('work_id'),
                'passage_id': entry.get('passage_id'),
                'unit_id': entry.get('unit_id'),
                'section_id': entry.get('section_id'),
                'selection_id': entry.get('selection_id'),
                'block_id': entry.get('block_id'),
            }

    state_dir = Path(lib.state)
    db_path = _assert_pointer_store_paths(state_dir)
    if not assert_ordinary_path(db_path, 'Passage pointer store', expect_dir=False):
        return None
    try:
        uri = db_path.resolve().as_uri() + '?mode=ro'
        with open_sqlite(uri, uri=True) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                'SELECT handle, scope, target_id, work_id, passage_id, unit_id, section_id, selection_id, block_id '
                'FROM passage_pointers WHERE handle=?',
                (clean_handle,),
            ).fetchone()
    except (sqlite3.Error, OSError) as exc:
        raise PolicyConfigurationError(
            f'Passage pointer store could not be safely read: {_safe_os_error(exc) if isinstance(exc, OSError) else exc}'
        ) from None
    if row is None:
        return None
    return {
        'handle': str(row['handle']),
        'scope': str(row['scope']),
        'target_id': str(row['target_id']),
        'work_id': str(row['work_id']),
        'passage_id': str(row['passage_id']) if row['passage_id'] is not None else None,
        'unit_id': str(row['unit_id']) if row['unit_id'] is not None else None,
        'section_id': str(row['section_id']) if row['section_id'] is not None else None,
        'selection_id': str(row['selection_id']) if row['selection_id'] is not None else None,
        'block_id': str(row['block_id']) if row['block_id'] is not None else None,
    }


def lookup_pointer_targets_batch(
    lib: Any,
    handles: Iterable[str],
    *,
    registry: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    """Batch-look up validated opaque handles with a single read-only SQLite open."""
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw_h in handles:
        if not isinstance(raw_h, str):
            continue
        try:
            ch = validate_pointer_handle(raw_h)
        except ValueError:
            continue
        if ch not in seen:
            seen.add(ch)
            cleaned.append(ch)
    if not cleaned:
        return {}

    found: dict[str, dict[str, Any]] = {}
    remaining: list[str] = []
    for ch in cleaned:
        if registry is not None and ch in registry and isinstance(registry[ch], Mapping):
            entry = registry[ch]
            found[ch] = {
                'handle': ch,
                'scope': entry.get('scope'),
                'target_id': entry.get('target_id'),
                'work_id': entry.get('work_id'),
                'passage_id': entry.get('passage_id'),
                'unit_id': entry.get('unit_id'),
                'section_id': entry.get('section_id'),
                'selection_id': entry.get('selection_id'),
                'block_id': entry.get('block_id'),
            }
        else:
            remaining.append(ch)
    if not remaining:
        return found

    state_dir = Path(lib.state)
    db_path = _assert_pointer_store_paths(state_dir)
    if not assert_ordinary_path(db_path, 'Passage pointer store', expect_dir=False):
        return found
    try:
        uri = db_path.resolve().as_uri() + '?mode=ro'
        with open_sqlite(uri, uri=True) as conn:
            conn.row_factory = sqlite3.Row
            # Query in safe SQLite bind-parameter chunks (<= 500 per statement).
            for start in range(0, len(remaining), 500):
                chunk = remaining[start : start + 500]
                placeholders = ','.join('?' for _ in chunk)
                rows = conn.execute(
                    'SELECT handle, scope, target_id, work_id, passage_id, unit_id, section_id, selection_id, block_id '
                    f'FROM passage_pointers WHERE handle IN ({placeholders})',
                    tuple(chunk),
                ).fetchall()
                for row in rows:
                    h_str = str(row['handle'])
                    found[h_str] = {
                        'handle': h_str,
                        'scope': str(row['scope']),
                        'target_id': str(row['target_id']),
                        'work_id': str(row['work_id']),
                        'passage_id': str(row['passage_id']) if row['passage_id'] is not None else None,
                        'unit_id': str(row['unit_id']) if row['unit_id'] is not None else None,
                        'section_id': str(row['section_id']) if row['section_id'] is not None else None,
                        'selection_id': str(row['selection_id']) if row['selection_id'] is not None else None,
                        'block_id': str(row['block_id']) if row['block_id'] is not None else None,
                    }
    except (sqlite3.Error, OSError) as exc:
        raise PolicyConfigurationError(
            f'Passage pointer store could not be safely read: {_safe_os_error(exc) if isinstance(exc, OSError) else exc}'
        ) from None
    return found


def _tokenize_words(text: str) -> list[str]:
    norm = unicodedata.normalize('NFKC', text).casefold()
    return _WORD_TOKEN_RE.findall(norm)


def _normalize_clause(text: str) -> str:
    return ' '.join(_tokenize_words(text))


def _compact_text(text: str) -> str:
    return ''.join(_tokenize_words(text))


class WorkBodyIndex:
    """Script-agnostic shingle and verbatim-line index of a work's non-heading body/note text."""

    def __init__(self) -> None:
        self.word_5grams: set[tuple[str, ...]] = set()
        self.content_3grams: set[tuple[str, str, str]] = set()
        self.normalized_lines: set[str] = set()
        self.compact_blocks: list[str] = []

    def add_text(self, text: str) -> None:
        if not isinstance(text, str) or not text.strip():
            return
        tokens = _tokenize_words(text)
        if not tokens:
            return
        if len(tokens) >= 5:
            for idx in range(len(tokens) - 4):
                self.word_5grams.add(tuple(tokens[idx : idx + 5]))
        # Index 3-content-word triples occurring within any contiguous 5-token window.
        n = len(tokens)
        for start in range(n):
            if tokens[start] in _STOPWORDS:
                continue
            window_end = min(n, start + 5)
            content_in_win = [tok for tok in tokens[start:window_end] if tok not in _STOPWORDS]
            if len(content_in_win) >= 3:
                for i in range(len(content_in_win) - 2):
                    self.content_3grams.add((content_in_win[i], content_in_win[i + 1], content_in_win[i + 2]))
        for seg in _LINE_SPLIT_RE.split(text):
            seg_norm = _normalize_clause(seg)
            if seg_norm:
                self.normalized_lines.add(seg_norm)
            for sent in re.split(r'[.!?。！？؟]+', seg):
                sent_tokens = _tokenize_words(sent)
                if 1 <= len(sent_tokens) <= 6:
                    self.normalized_lines.add(' '.join(sent_tokens))
        compact = ''.join(tokens)
        if compact:
            self.compact_blocks.append(compact)

    def overlaps(self, candidate: str) -> bool:
        if not isinstance(candidate, str) or not candidate.strip():
            return False
        tokens = _tokenize_words(candidate)
        if not tokens:
            return False
        if len(tokens) >= 5:
            for idx in range(len(tokens) - 4):
                if tuple(tokens[idx : idx + 5]) in self.word_5grams:
                    return True
        n = len(tokens)
        for start in range(n):
            if tokens[start] in _STOPWORDS:
                continue
            window_end = min(n, start + 5)
            content_in_win = [tok for tok in tokens[start:window_end] if tok not in _STOPWORDS]
            if len(content_in_win) >= 3:
                for i in range(len(content_in_win) - 2):
                    if (content_in_win[i], content_in_win[i + 1], content_in_win[i + 2]) in self.content_3grams:
                        return True
        normalized = ' '.join(tokens)
        # Exact short-line or sentence match (for example a poem line, short verse, or epigraph repeated verbatim).
        if normalized in self.normalized_lines and not _is_bare_structural_label(tokens):
            return True
        # Script-agnostic compact substring check for CJK / non-space and non-Latin scripts.
        compact = ''.join(tokens)
        if _NON_SPACE_SCRIPT_RE.search(compact) is not None and len(compact) >= 4:
            if any(compact in block_compact for block_compact in self.compact_blocks):
                return True
        if _NON_LATIN_LETTER_RE.search(compact) is not None and len(compact) >= 6:
            if any(compact in block_compact for block_compact in self.compact_blocks):
                return True
        return False


def _is_bare_structural_label(tokens: list[str]) -> bool:
    """Return True for bare numbering labels like 'chapter 1', 'part ii', 'section 3'."""
    if not tokens or len(tokens) > 2:
        return False
    if len(tokens) == 1:
        return tokens[0].isdigit() or tokens[0] in _STRUCTURAL_PREFIX_WORDS
    return tokens[0] in _STRUCTURAL_PREFIX_WORDS and (
        tokens[1].isdigit() or re.fullmatch(r'[ivxlcdm]+', tokens[1]) is not None
    )


def build_work_body_index(lib: Any, work_id: str, *, db: Any = None) -> WorkBodyIndex | None:
    """Build a ``WorkBodyIndex`` across all non-heading blocks (body, notes, blockquotes) of ``work_id``."""
    if not isinstance(work_id, str) or not work_id.strip():
        return None
    from . import block_records
    from .exact_index import resolve_work_db

    index = WorkBodyIndex()
    wid = work_id.strip()

    def _populate(conn: Any) -> bool:
        if resolve_work_db(conn, wid) is None:
            return False
        for blk in block_records.iter_blocks_for_work(conn, wid):
            kind = blk.get('kind')
            if kind in ('heading', 'pagebreak') or blk.get('is_boilerplate'):
                continue
            text = blk.get('text')
            if isinstance(text, str) and text.strip():
                index.add_text(text)
        return True

    try:
        if db is not None:
            if not _populate(db):
                return None
        else:
            with lib._db() as conn:
                if not _populate(conn):
                    return None
    except (ValueError, sqlite3.Error, OSError):
        return None
    return index


def _clean_heading_punctuation(text: str) -> str:
    cleaned = re.sub(r'\(\s*\)|\[\s*\]', '', text)
    cleaned = re.sub(r'\s{2,}', ' ', cleaned).strip()
    cleaned = re.sub(r'^(?:[:：;；—–\-,|｜·・/]+)\s*', '', cleaned)
    cleaned = re.sub(r'\s*(?:[:：;；—–\-,|｜·・/]+)$', '', cleaned)
    cleaned = re.sub(r'\s{2,}', ' ', cleaned).strip()
    if _DANGLING_LEAD_RE.fullmatch(cleaned):
        return ''
    return cleaned


def _is_structural_prefix(clause: str) -> bool:
    tokens = _tokenize_words(clause)
    if not tokens or len(tokens) > 4 or len(clause) > 40:
        return False
    return tokens[0] in _STRUCTURAL_PREFIX_WORDS or tokens[0].isdigit()


def sanitize_pointer_heading(
    raw_heading: Any,
    *,
    body_index: WorkBodyIndex | None = None,
    max_chars: int = IN_APP_POINTER_MAX_HEADING_CHARS,
    require_body_index: bool = False,
) -> tuple[str, bool]:
    """Sanitize a heading for pointer-only mode so it never leaks quoted or duplicated body/note text.

    When ``require_body_index=True`` and ``body_index is None``, fails closed and
    withholds any non-empty source-derived heading rather than passing it unchecked.
    Returns ``(safe_heading, was_redacted_or_withheld)``.
    """
    if not isinstance(raw_heading, str):
        return '', False
    stripped = raw_heading.strip()
    if not stripped:
        return '', False
    if require_body_index and body_index is None:
        return '', True
    if '\n' in stripped or '\r' in stripped:
        first_line = stripped.splitlines()[0].strip()
        if not first_line:
            return '', True
        safe_first, _ = sanitize_pointer_heading(
            first_line,
            body_index=body_index,
            max_chars=max_chars,
            require_body_index=require_body_index,
        )
        if safe_first and _is_structural_prefix(safe_first):
            return safe_first, True
        return '', True
    if _has_control_or_surrogate(stripped):
        stripped = ''.join(ch for ch in stripped if ord(ch) >= 32 and ord(ch) != 127)
        try:
            stripped.encode('utf-8')
        except UnicodeEncodeError:
            return '', True
        stripped = stripped.strip()
        if not stripped:
            return '', True

    changed = False
    working = stripped

    # Step 1: Strip explicit quoted spans (double quotes, curly quotes, guillemets, CJK quotes, single-quoted phrases).
    after_double = _DOUBLE_QUOTE_SPAN_RE.sub('', working)
    if after_double != working:
        working = after_double
        changed = True
    after_unclosed_double = _UNCLOSED_DOUBLE_QUOTE_RE.sub('', working)
    if after_unclosed_double != working:
        working = after_unclosed_double
        changed = True
    after_single = _SINGLE_QUOTE_SPAN_RE.sub('', working)
    if after_single != working:
        working = after_single
        changed = True
    after_unclosed_single = _UNCLOSED_CURLY_SINGLE_RE.sub('', working)
    if after_unclosed_single != working:
        working = after_unclosed_single
        changed = True
    after_unclosed_ascii_single = _UNCLOSED_ASCII_SINGLE_RE.sub('', working)
    if after_unclosed_ascii_single != working:
        working = after_unclosed_ascii_single
        changed = True

    working = _clean_heading_punctuation(working)
    if not working:
        return '', True

    # Step 2: Check each clause individually and the full heading against non-heading body & note text.
    if body_index is not None:
        parts = _CLAUSE_SPLIT_RE.split(working)
        if len(parts) >= 3:
            kept_clauses: list[str] = []
            clause_removed = False
            for idx in range(0, len(parts), 2):
                clause = _clean_heading_punctuation(parts[idx])
                if not clause:
                    continue
                if body_index.overlaps(clause):
                    clause_removed = True
                    changed = True
                    continue
                kept_clauses.append(clause)
            if clause_removed:
                candidate = _clean_heading_punctuation(' — '.join(kept_clauses)) if kept_clauses else ''
                if candidate and not body_index.overlaps(candidate):
                    working = candidate
                else:
                    return '', True
            elif body_index.overlaps(working):
                return '', True
        elif body_index.overlaps(working):
            return '', True

    # Step 3: Guard against multi-sentence or overlong prose masquerading as a heading.
    if len(working) > max_chars or _MULTI_SENTENCE_RE.search(working) is not None:
        parts = _CLAUSE_SPLIT_RE.split(working)
        prefix = _clean_heading_punctuation(parts[0]) if parts else ''
        if prefix and _is_structural_prefix(prefix) and not (body_index is not None and body_index.overlaps(prefix)):
            return prefix, True
        return '', True

    return working, changed


def sanitize_pointer_attribution(
    raw_attribution: Any,
    *,
    body_index: WorkBodyIndex | None = None,
    max_chars: int = 240,
    require_body_index: bool = False,
) -> str:
    """Keep creator/contributor credit strings while stripping any quoted prose or body overlap."""
    if not isinstance(raw_attribution, str) or not raw_attribution.strip():
        return ''
    cleaned, _ = sanitize_pointer_heading(
        raw_attribution,
        body_index=body_index,
        max_chars=max_chars,
        require_body_index=require_body_index,
    )
    return cleaned


def unavailable_pointer_locator() -> dict[str, Any]:
    return {
        'type': None,
        'value': None,
        'display': '',
        'verified': False,
        'origin': 'unavailable',
        'origin_label': 'Unavailable',
        'rung': 'unavailable',
    }


def sanitize_pointer_locator(
    locator: Any,
    *,
    body_index: WorkBodyIndex | None = None,
    require_body_index: bool = False,
) -> dict[str, Any]:
    """Return a wording-free citation locator following the locator ladder (no evidence or witness notes)."""
    if not isinstance(locator, Mapping):
        return unavailable_pointer_locator()
    rung = str(locator.get('rung') or '').strip()
    loc_type = locator.get('type') if isinstance(locator.get('type'), str) else None
    if not rung:
        if loc_type in ('page', 'pages', 'printed_page'):
            rung = 'printed_page'
        elif loc_type in ('standard_reference', 'scripture', 'canonical', 'verse'):
            rung = 'standard_reference'
        elif loc_type in ('section', 'chapter', 'heading'):
            rung = 'chapter_or_section'
    origin = str(locator.get('origin') or 'unavailable').strip() or 'unavailable'
    origin_label = str(locator.get('origin_label') or 'Unavailable').strip() or 'Unavailable'
    verified = bool(locator.get('verified', False))
    raw_value = locator.get('value')
    raw_display = locator.get('display')

    if rung == 'unavailable' or raw_value is None or (isinstance(raw_value, str) and not raw_value.strip()):
        return unavailable_pointer_locator()

    if rung in ('printed_page', 'standard_reference'):
        val_str = str(raw_value).strip()
        disp_str = str(raw_display).strip() if isinstance(raw_display, str) else val_str
        max_val_len = 40 if (require_body_index and body_index is None) else 120
        max_disp_len = 60 if (require_body_index and body_index is None) else 160
        if (
            not val_str
            or len(val_str) > max_val_len
            or len(disp_str) > max_disp_len
            or '\n' in val_str
            or '\r' in val_str
            or '\n' in disp_str
            or '\r' in disp_str
            or _has_control_or_surrogate(val_str)
            or _has_control_or_surrogate(disp_str)
            or _DOUBLE_QUOTE_SPAN_RE.search(val_str) is not None
            or _DOUBLE_QUOTE_SPAN_RE.search(disp_str) is not None
            or _FORBIDDEN_LOCATOR_ORDINAL_RE.search(val_str) is not None
            or (body_index is not None and (body_index.overlaps(val_str) or body_index.overlaps(disp_str)))
        ):
            return unavailable_pointer_locator()
        clean: dict[str, Any] = {
            'type': loc_type or ('page' if rung == 'printed_page' else 'standard_reference'),
            'value': val_str,
            'display': disp_str or val_str,
            'verified': verified,
            'origin': origin,
            'origin_label': origin_label,
            'rung': rung,
        }
        raw_pages = locator.get('pages')
        if isinstance(raw_pages, list):
            safe_pages = [
                str(p).strip()
                for p in raw_pages[:20]
                if isinstance(p, str) and p.strip() and len(p.strip()) <= 32 and not _has_control_or_surrogate(p)
            ]
            if safe_pages:
                clean['pages'] = safe_pages
        return clean

    # Rung 3 (chapter_or_section) or any fallback heading locator: strictly sanitize heading text
    # and fail closed whenever require_body_index=True and body_index is unavailable.
    val_str = str(raw_value).strip()
    safe_heading, _ = sanitize_pointer_heading(
        val_str,
        body_index=body_index,
        require_body_index=require_body_index,
    )
    if not safe_heading:
        return unavailable_pointer_locator()
    if loc_type == 'chapter':
        display = (
            f'“{safe_heading}”'
            if safe_heading.casefold().startswith('chapter ')
            else f'chap. “{safe_heading}”'
        )
    else:
        display = f'sec. “{safe_heading}”'
    return {
        'type': loc_type if loc_type in ('chapter', 'section') else 'section',
        'value': safe_heading,
        'display': display,
        'verified': verified,
        'origin': origin if origin != 'unavailable' else 'indexed_heading',
        'origin_label': origin_label if origin_label != 'Unavailable' else 'Chapter or section heading',
        'rung': 'chapter_or_section',
    }


def _extract_name_list(raw: Any) -> list[str]:
    names: list[str] = []
    if isinstance(raw, str):
        cleaned = raw.strip()
        if cleaned:
            names.append(cleaned)
    elif isinstance(raw, list):
        for entry in raw:
            if isinstance(entry, str) and entry.strip():
                if entry.strip() not in names:
                    names.append(entry.strip())
            elif isinstance(entry, Mapping):
                name = entry.get('name') or entry.get('display')
                if not isinstance(name, str) or not name.strip():
                    given = str(entry.get('given') or '').strip()
                    family = str(entry.get('family') or '').strip()
                    literal = str(entry.get('literal') or '').strip()
                    name = literal or ' '.join(part for part in (given, family) if part)
                if isinstance(name, str) and name.strip() and name.strip() not in names:
                    names.append(name.strip())
    return names


def extract_source_bibliographic_summary(
    work: Mapping[str, Any] | None,
    *,
    fallback_title: str = '',
    fallback_creator: str = '',
    fallback_edition: Any = None,
) -> dict[str, Any]:
    """Return clean bibliographic metadata preserving distinct author/editor/translator roles."""
    w = work if isinstance(work, Mapping) else {}
    meta = w.get('metadata') if isinstance(w.get('metadata'), Mapping) else {}
    title = str(w.get('title') or fallback_title or '').strip()

    authors: list[str] = []
    editors: list[str] = []
    translators: list[str] = []
    role_contributors: list[dict[str, str]] = []
    seen_role_pairs: set[tuple[str, str]] = set()

    def _add_role(name: str, role: str) -> None:
        clean_name = name.strip()
        clean_role = role.strip().lower() or 'contributor'
        if not clean_name:
            return
        if clean_role == 'author':
            if clean_name not in authors:
                authors.append(clean_name)
        elif clean_role == 'editor':
            if clean_name not in editors:
                editors.append(clean_name)
        elif clean_role == 'translator':
            if clean_name not in translators:
                translators.append(clean_name)
        pair = (clean_name, clean_role)
        if pair not in seen_role_pairs:
            seen_role_pairs.add(pair)
            role_contributors.append({'name': clean_name, 'role': clean_role})

    for a in _extract_name_list(w.get('author')):
        _add_role(a, 'author')
    for a in _extract_name_list(w.get('authors')) + _extract_name_list(meta.get('authors')):
        _add_role(a, 'author')
    for e in _extract_name_list(w.get('editors')) + _extract_name_list(meta.get('editors')):
        _add_role(e, 'editor')
    for t in _extract_name_list(w.get('translators')) + _extract_name_list(meta.get('translators')):
        _add_role(t, 'translator')

    raw_contribs = w.get('contributors')
    if isinstance(raw_contribs, list):
        for contrib in raw_contribs:
            if isinstance(contrib, Mapping):
                name = contrib.get('name') or contrib.get('display')
                if not isinstance(name, str) or not name.strip():
                    given = str(contrib.get('given') or '').strip()
                    family = str(contrib.get('family') or '').strip()
                    name = ' '.join(part for part in (given, family) if part)
                role = str(contrib.get('role') or 'contributor').strip().lower()
                if isinstance(name, str) and name.strip():
                    _add_role(name, role)
            elif isinstance(contrib, str) and contrib.strip():
                _add_role(contrib, 'contributor')

    # Build display creators with explicit role labels so editors/translators are never silently presented as authors.
    creators: list[str] = []
    for a in authors:
        if a not in creators:
            creators.append(a)
    for e in editors:
        label = f'{e} (ed.)'
        if e not in authors and label not in creators:
            creators.append(label)
    for t in translators:
        label = f'{t} (trans.)'
        if t not in authors and label not in creators:
            creators.append(label)
    for rc in role_contributors:
        if rc['role'] not in ('author', 'editor', 'translator'):
            label = rc['name'] if rc['role'] == 'contributor' else f"{rc['name']} ({rc['role']})"
            if rc['name'] not in authors and label not in creators:
                creators.append(label)

    if not creators and isinstance(fallback_creator, str) and fallback_creator.strip():
        creators.append(fallback_creator.strip())

    summary: dict[str, Any] = {
        'title': title,
        'creator': '; '.join(creators),
        'creators': creators,
        'authors': authors,
        'editors': editors,
        'translators': translators,
        'contributors': role_contributors,
    }
    edition = meta.get('edition') if meta.get('edition') is not None else fallback_edition
    if isinstance(edition, str) and edition.strip():
        summary['edition'] = edition.strip()
    year = meta.get('publication_year') if meta.get('publication_year') is not None else meta.get('year')
    if year is not None and str(year).strip():
        summary['year'] = str(year).strip()
    publisher = meta.get('publisher')
    if isinstance(publisher, str) and publisher.strip():
        summary['publisher'] = publisher.strip()
    return summary


def work_source_hashes(
    lib: Any,
    work_id: str,
    *,
    catalog: Mapping[str, Any] | None = None,
    file_ids: Iterable[str] | None = None,
) -> dict[str, str]:
    """Return ``{file_id: sha256}`` for verified files of ``work_id`` (for same-edition page witness resolution)."""
    if not isinstance(work_id, str) or not work_id.strip():
        return {}
    wid = work_id.strip()
    cat: Mapping[str, Any] | None = catalog
    if cat is None:
        try:
            loaded = lib._catalog()
            cat = loaded if isinstance(loaded, Mapping) else None
        except (ValueError, KeyError, sqlite3.Error, OSError, PolicyConfigurationError):
            cat = None
    if not isinstance(cat, Mapping):
        return {}
    files_map = cat.get('files')
    if not isinstance(files_map, Mapping):
        return {}
    allowed_ids = {str(fid).strip() for fid in file_ids if isinstance(fid, str) and fid.strip()} if file_ids is not None else None
    hashes: dict[str, str] = {}
    for fid, fobj in files_map.items():
        if not isinstance(fid, str) or not isinstance(fobj, Mapping):
            continue
        if fobj.get('work_id') != wid:
            continue
        if allowed_ids is not None and fid not in allowed_ids:
            continue
        sha = fobj.get('sha256')
        if isinstance(sha, str) and sha.strip():
            hashes[fid] = sha.strip()
    return hashes


def build_passage_pointer(
    *,
    handle: str,
    scope: PointerScope,
    pointer_only: bool,
    source: Mapping[str, Any],
    heading: str,
    heading_withheld: bool,
    locator: Mapping[str, Any],
    source_permission: str,
    wording_withheld_reason: str | None = None,
) -> dict[str, Any]:
    """Construct the canonical Passage pointer object exposed to an in-app AI provider."""
    clean_handle = validate_pointer_handle(handle)
    pointer: dict[str, Any] = {
        'kind': 'passage_pointer',
        'handle': clean_handle,
        'scope': scope,
        'pointer_only': bool(pointer_only),
        'source': dict(source),
        'heading': heading,
        'heading_withheld': bool(heading_withheld),
        'locator': dict(locator),
        'source_permission': source_permission,
    }
    if pointer_only and wording_withheld_reason:
        pointer['wording_withheld_reason'] = wording_withheld_reason
    return pointer


def _safe_local_source_permission(lib: Any, work_id: str) -> str:
    """Resolve effective source AI permission locally, failing closed to ``local_only``."""
    try:
        perm = lib.ai_permission(work_id)
        if isinstance(perm, Mapping) and perm.get('is_local_only') is False:
            return 'external_allowed'
    except (ValueError, KeyError, sqlite3.Error, OSError, PolicyConfigurationError):
        return 'local_only'
    return 'local_only'


def _load_work_dict(lib: Any, db: Any, work_id: str) -> dict[str, Any] | None:
    from .exact_index import resolve_work_db

    target_db = resolve_work_db(db, work_id) if db is not None else None
    if target_db is not None:
        try:
            row = target_db.execute('SELECT data FROM works WHERE id=?', (work_id,)).fetchone()
            if row is not None and row[0]:
                parsed = json.loads(row[0], parse_constant=reject_json_constant)
                validate_json_depth(parsed, 'Indexed work record')
                if isinstance(parsed, dict):
                    return parsed
        except (sqlite3.Error, ValueError, PolicyConfigurationError):
            pass
    try:
        cat = lib._catalog()
        works = cat.get('works') if isinstance(cat, Mapping) else None
        if isinstance(works, Mapping) and isinstance(works.get(work_id), dict):
            return dict(works[work_id])
    except (ValueError, KeyError, sqlite3.Error, OSError, PolicyConfigurationError):
        pass
    return None


def resolve_passage_pointer(
    lib: Any,
    handle: str,
    *,
    registry: Mapping[str, Mapping[str, Any]] | None = None,
    db: sqlite3.Connection | None = None,
    work_cache: dict[str, dict[str, Any]] | None = None,
    prefetched_target: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Resolve an opaque Passage pointer handle locally back to reader or Bookshare handoff targets.

    Returns navigation URLs (``read_url`` and optional ``bookshare_reader_url``) and
    local bibliographic/locator display metadata without returning source body wording.
    """
    clean_handle = validate_pointer_handle(handle)
    target = (
        dict(prefetched_target)
        if prefetched_target is not None
        else lookup_pointer_target(lib, clean_handle, registry=registry)
    )
    if target is None:
        return {
            'handle': clean_handle,
            'resolved': False,
            'available': False,
            'unavailable_reason': 'Unknown passage pointer handle.',
            'scope': None,
            'target_id': None,
            'work_id': None,
            'passage_id': None,
            'unit_id': None,
            'section_id': None,
            'selection_id': None,
            'block_id': None,
            'read_url': None,
            'bookshare_reader_url': None,
            'handoff': None,
            'source_title': '',
            'source_creator': '',
            'heading': '',
            'heading_withheld': False,
            'locator': unavailable_pointer_locator(),
            'source_permission': 'local_only',
        }

    from . import block_records, bookshare_links, citations, passage_history
    from .exact_index import resolve_work_db

    scope = str(target['scope'])
    target_id = str(target['target_id'])
    work_id = str(target['work_id'])
    passage_id: str | None = target.get('passage_id')
    unit_id: str | None = target.get('unit_id')
    section_id: str | None = target.get('section_id')
    selection_id: str | None = target.get('selection_id')
    block_id: str | None = target.get('block_id')

    cached_work = work_cache.get(work_id) if work_cache is not None else None
    source_permission = (
        str(cached_work['source_permission'])
        if cached_work is not None
        else _safe_local_source_permission(lib, work_id)
    )
    read_url: str | None = None
    bookshare_url: str | None = None
    available = False
    unavailable_reason: str | None = None
    heading = ''
    locator: dict[str, Any] = unavailable_pointer_locator()
    work: dict[str, Any] | None = None
    work_body_index: WorkBodyIndex | None = None

    try:
        db_ctx = contextlib.nullcontext(db) if db is not None else lib._db()
        with db_ctx as active_db:
            target_db = resolve_work_db(active_db, work_id)
            if cached_work is not None:
                work = cached_work['work']
                work_body_index = cached_work['work_body_index']
                has_units = bool(cached_work['has_units'])
                epub_spine_hrefs = cached_work['epub_spine_hrefs']
                cached_default_hashes = cached_work['default_source_hashes']
            else:
                work = _load_work_dict(lib, active_db, work_id)
                work_body_index = (
                    build_work_body_index(lib, work_id, db=active_db) if target_db is not None else None
                )
                has_units = bool(
                    target_db is not None
                    and target_db.execute("SELECT 1 FROM sqlite_master WHERE name='reading_units'").fetchone()
                )
                epub_spine_hrefs = (
                    bookshare_links.load_work_epub_spine_hrefs(target_db, getattr(lib, 'state', None), work)
                    if target_db is not None and work is not None and bookshare_links.work_bookshare_id(work) is not None
                    else {}
                )
                cached_default_hashes = None
                if work_cache is not None:
                    cached_work = {
                        'source_permission': source_permission,
                        'work': work,
                        'work_body_index': work_body_index,
                        'has_units': has_units,
                        'epub_spine_hrefs': epub_spine_hrefs,
                        'default_source_hashes': None,
                    }
                    work_cache[work_id] = cached_work

            def _resolve_block_handoff(blk: Mapping[str, Any] | None) -> str | None:
                if work is None or bookshare_links.work_bookshare_id(work) is None:
                    return None
                if blk is not None and target_db is not None:
                    return bookshare_links.resolve_block_bookshare_reader_url(
                        target_db,
                        getattr(lib, 'state', None),
                        work,
                        blk,
                        epub_spine_hrefs=epub_spine_hrefs,
                    )
                return bookshare_links.work_bookshare_reader_url(work)

            def _resolve_unit_for_block(bid: str | None) -> str | None:
                if not bid or not has_units or target_db is None:
                    return None
                owner = target_db.execute(
                    'SELECT ru.id, ru.data FROM unit_blocks ub '
                    'JOIN reading_units ru ON ru.id=ub.unit_id '
                    'WHERE ub.block_id=? ORDER BY ru.ordinal LIMIT 1',
                    (bid,),
                ).fetchone()
                if owner is None:
                    return None
                try:
                    owner_data = json.loads(owner['data'], parse_constant=reject_json_constant)
                except (ValueError, PolicyConfigurationError):
                    return None
                if isinstance(owner_data, Mapping) and owner_data.get('structure_status') != 'needs_review':
                    return str(owner['id'])
                return None

            def _resolve_locator_for_blocks(
                blk_rows: list[dict[str, Any]],
                sec_dict: dict[str, Any] | None,
                *,
                witness_targets: list[tuple[str, str]] = (),
            ) -> dict[str, Any]:
                nonlocal cached_default_hashes
                if not blk_rows and not sec_dict:
                    return unavailable_pointer_locator()
                try:
                    blk_file_ids = [
                        str(b['file_id'])
                        for b in blk_rows
                        if isinstance(b, Mapping) and isinstance(b.get('file_id'), str) and b['file_id'].strip()
                    ]
                    src_hashes = (
                        work_source_hashes(lib, work_id, file_ids=blk_file_ids)
                        if blk_file_ids
                        else None
                    )
                    if not src_hashes:
                        if cached_default_hashes is None:
                            cached_default_hashes = work_source_hashes(lib, work_id)
                            if cached_work is not None:
                                cached_work['default_source_hashes'] = cached_default_hashes
                        src_hashes = cached_default_hashes
                    raw_loc = citations.resolve_locator_ladder(
                        lib,
                        blk_rows[:2000],
                        sec_dict or {},
                        warnings=[],
                        work_id=work_id,
                        edition_id=work.get('edition_id') if isinstance(work, Mapping) else None,
                        source_hashes=src_hashes or None,
                        witness_targets=list(witness_targets),
                        work=work,
                    )
                    return sanitize_pointer_locator(
                        raw_loc,
                        body_index=work_body_index,
                        require_body_index=(source_permission == 'local_only'),
                    )
                except (ValueError, sqlite3.Error, OSError, PolicyConfigurationError):
                    return unavailable_pointer_locator()

            if scope == 'passage':
                pid = passage_id or target_id
                passage_id = pid
                prow = (
                    target_db.execute(
                        'SELECT * FROM passages WHERE id=? AND work_id=?',
                        (pid, work_id),
                    ).fetchone()
                    if target_db is not None
                    else None
                )
                if prow is not None:
                    available = True
                    section_id = str(prow['section_id']) if prow['section_id'] else section_id
                    heading = str(prow['heading'] or '').strip()
                    p_blocks = block_records.blocks_in_range(
                        target_db, work_id, prow['first_ordinal'], prow['last_ordinal'], limit=200
                    )
                    target_block = (
                        block_records.block_by_id(target_db, work_id, block_id)
                        if block_id
                        else None
                    )
                    if target_block is None:
                        target_block = next(
                            (b for b in p_blocks if not b.get('is_boilerplate') and b.get('kind') != 'pagebreak'),
                            p_blocks[0] if p_blocks else None,
                        )
                    if target_block is not None and not block_id:
                        block_id = str(target_block['id'])
                    resolved_unit = unit_id or _resolve_unit_for_block(block_id)
                    if resolved_unit and block_id:
                        unit_id = resolved_unit
                        read_url = (
                            f"/units/{quote(resolved_unit, safe='')}"
                            f"?anchor={quote(block_id, safe='')}#{quote(block_id, safe='')}"
                        )
                    else:
                        read_url = f"/read/{quote(pid, safe='')}"
                    bookshare_url = _resolve_block_handoff(target_block)
                    sec_row = (
                        target_db.execute('SELECT data FROM sections WHERE id=?', (section_id,)).fetchone()
                        if section_id
                        else None
                    )
                    sec_dict = json.loads(sec_row['data'], parse_constant=reject_json_constant) if sec_row else {'title': heading}
                    locator = _resolve_locator_for_blocks(
                        p_blocks,
                        sec_dict,
                        witness_targets=[('passage', pid)] + ([('section', section_id)] if section_id else []),
                    )
                else:
                    hist = (
                        passage_history.resolve(lib, pid, db=target_db, verify_bytes=False)
                        if target_db is not None
                        else None
                    )
                    if isinstance(hist, Mapping) and isinstance(hist.get('passage'), Mapping):
                        available = True
                        hp = hist['passage']
                        heading = str(hp.get('heading') or '').strip()
                        section_id = str(hp.get('section_id') or '') or section_id
                        read_url = f"/read/{quote(pid, safe='')}"
                        h_blocks = [b for b in (hist.get('blocks') or []) if isinstance(b, dict)]
                        target_block = h_blocks[0] if h_blocks else None
                        bookshare_url = _resolve_block_handoff(target_block)
                        h_sec = hist.get('section')
                        sec_dict = (
                            json.loads(h_sec['data'], parse_constant=reject_json_constant)
                            if isinstance(h_sec, Mapping) and isinstance(h_sec.get('data'), str)
                            else {'title': heading}
                        )
                        locator = _resolve_locator_for_blocks(h_blocks, sec_dict)
                    else:
                        unavailable_reason = 'This passage is no longer available in the current library index.'

            elif scope == 'unit':
                uid = unit_id or target_id
                unit_id = uid
                urow = (
                    target_db.execute(
                        'SELECT id, work_id, title, data FROM reading_units WHERE id=? AND work_id=?',
                        (uid, work_id),
                    ).fetchone()
                    if has_units and target_db is not None
                    else None
                )
                if urow is not None:
                    available = True
                    heading = str(urow['title'] or '').strip()
                    u_blocks = block_records.blocks_for_unit(target_db, uid)
                    target_block = (
                        next((b for b in u_blocks if b.get('id') == block_id), None)
                        if block_id
                        else None
                    )
                    if target_block is None:
                        target_block = next(
                            (b for b in u_blocks if not b.get('is_boilerplate') and b.get('kind') != 'pagebreak'),
                            u_blocks[0] if u_blocks else None,
                        )
                    if block_id and target_block is not None and target_block.get('id') == block_id:
                        read_url = (
                            f"/units/{quote(uid, safe='')}"
                            f"?anchor={quote(block_id, safe='')}#{quote(block_id, safe='')}"
                        )
                    else:
                        read_url = f"/units/{quote(uid, safe='')}"
                    bookshare_url = _resolve_block_handoff(target_block)
                    locator = _resolve_locator_for_blocks(
                        u_blocks,
                        {'title': heading, 'structure_role': 'chapter'},
                        witness_targets=[('unit', uid)],
                    )
                else:
                    unavailable_reason = 'This reading unit is no longer available in the current library index.'

            elif scope == 'selection':
                sid = selection_id or target_id
                selection_id = sid
                from . import unit_citations

                sel_res: dict[str, Any] | None = None
                try:
                    loaded_sel = unit_citations.selection(lib, sid)
                    if isinstance(loaded_sel, Mapping):
                        sel_res = dict(loaded_sel)
                except (ValueError, sqlite3.Error, OSError, PolicyConfigurationError):
                    sel_res = None

                if sel_res is not None and sel_res.get('work_id') == work_id and sel_res.get('available') is True:
                    available = True
                    sel_unit = str(sel_res.get('unit_id') or unit_id or '').strip()
                    unit_id = sel_unit or unit_id
                    if sel_unit:
                        read_url = f"/units/{quote(sel_unit, safe='')}?selection={quote(sid, safe='')}"
                    else:
                        read_url = f"/selections/{quote(sid, safe='')}"
                    ranges = sel_res.get('source_ranges') if isinstance(sel_res.get('source_ranges'), list) else []
                    first_bid = (
                        str(ranges[0]['block_id'])
                        if ranges and isinstance(ranges[0], Mapping) and isinstance(ranges[0].get('block_id'), str)
                        else block_id
                    )
                    target_block = (
                        block_records.block_by_id(target_db, work_id, first_bid)
                        if first_bid and target_db is not None
                        else None
                    )
                    if first_bid:
                        block_id = first_bid
                    bookshare_url = _resolve_block_handoff(target_block)
                    if sel_unit and has_units and target_db is not None:
                        urow = target_db.execute('SELECT title FROM reading_units WHERE id=?', (sel_unit,)).fetchone()
                        if urow is not None:
                            heading = str(urow['title'] or '').strip()
                    raw_sel_loc = (
                        sel_res.get('citation_locator')
                        if isinstance(sel_res.get('citation_locator'), Mapping)
                        else (sel_res.get('locator') if isinstance(sel_res.get('locator'), Mapping) else None)
                    )
                    if raw_sel_loc is not None:
                        locator = sanitize_pointer_locator(
                            raw_sel_loc,
                            body_index=work_body_index,
                            require_body_index=(source_permission == 'local_only'),
                        )
                    else:
                        sel_blocks = (
                            [
                                blk
                                for r in ranges
                                if isinstance(r, Mapping) and isinstance(r.get('block_id'), str)
                                for blk in (block_records.block_by_id(target_db, work_id, r['block_id']),)
                                if blk is not None
                            ]
                            if target_db is not None
                            else []
                        )
                        locator = _resolve_locator_for_blocks(
                            sel_blocks,
                            {'title': heading},
                            witness_targets=[('selection', sid)],
                        )
                elif sel_res is not None and sel_res.get('work_id') == work_id:
                    available = False
                    unavailable_reason = str(
                        sel_res.get('error') or 'This saved selection no longer matches its source coordinates.'
                    )
                else:
                    unavailable_reason = 'This saved selection is no longer available.'

            elif scope == 'section':
                sec_id = section_id or target_id
                section_id = sec_id
                srow = (
                    target_db.execute(
                        'SELECT id, work_id, data FROM sections WHERE id=? AND work_id=?',
                        (sec_id, work_id),
                    ).fetchone()
                    if target_db is not None
                    else None
                )
                if srow is not None:
                    available = True
                    sec_data = json.loads(srow['data'], parse_constant=reject_json_constant)
                    heading = str(sec_data.get('title') or '').strip()
                    first_p = target_db.execute(
                        'SELECT id FROM passages WHERE section_id=? AND boilerplate=0 ORDER BY ordinal LIMIT 1',
                        (sec_id,),
                    ).fetchone()
                    if first_p is not None:
                        passage_id = str(first_p['id'])
                    sec_blocks = block_records.blocks_for_section(target_db, sec_id, limit=50)
                    target_block = next(
                        (b for b in sec_blocks if not b.get('is_boilerplate') and b.get('kind') != 'pagebreak'),
                        sec_blocks[0] if sec_blocks else None,
                    )
                    if target_block is not None and not block_id:
                        block_id = str(target_block['id'])
                    resolved_unit = unit_id or _resolve_unit_for_block(block_id)
                    if resolved_unit:
                        unit_id = resolved_unit
                        read_url = f"/units/{quote(resolved_unit, safe='')}"
                    elif passage_id:
                        read_url = f"/read/{quote(passage_id, safe='')}"
                    else:
                        read_url = f"/books/{quote(work_id, safe='')}"
                    bookshare_url = _resolve_block_handoff(target_block)
                    locator = _resolve_locator_for_blocks(
                        sec_blocks,
                        sec_data,
                        witness_targets=[('section', sec_id)],
                    )
                else:
                    unavailable_reason = 'This section is no longer available in the current library index.'

            else:  # work
                if work is not None:
                    available = True
                    read_url = f"/books/{quote(work_id, safe='')}"
                    bookshare_url = bookshare_links.work_bookshare_reader_url(work)
                else:
                    unavailable_reason = 'This book is no longer available in the library.'
    except (ValueError, sqlite3.Error, OSError, PolicyConfigurationError):
        if work is None:
            work = _load_work_dict(lib, None, work_id)
        if scope == 'work' and work is not None:
            available = True
            read_url = f"/books/{quote(work_id, safe='')}"
            bookshare_url = bookshare_links.work_bookshare_reader_url(work)
        else:
            available = False
            unavailable_reason = 'The local library index is currently unavailable for resolving this passage pointer.'

    bib = extract_source_bibliographic_summary(work)
    source_creator = bib['creator']
    if source_permission == 'local_only':
        source_creator = sanitize_pointer_attribution(source_creator, body_index=work_body_index)
    sanitized_heading, heading_withheld = sanitize_pointer_heading(
        heading,
        body_index=work_body_index,
        require_body_index=(source_permission == 'local_only'),
    )
    return {
        'handle': clean_handle,
        'resolved': True,
        'available': available,
        'unavailable_reason': unavailable_reason,
        'scope': scope,
        'target_id': target_id,
        'work_id': work_id,
        'passage_id': passage_id,
        'unit_id': unit_id,
        'section_id': section_id,
        'selection_id': selection_id,
        'block_id': block_id,
        'read_url': read_url,
        'bookshare_reader_url': bookshare_url,
        'handoff': 'bookshare' if bookshare_url else ('reader' if read_url else None),
        'source_title': bib['title'],
        'source_creator': source_creator,
        'heading': sanitized_heading,
        'heading_withheld': heading_withheld,
        'locator': locator,
        'source_permission': source_permission,
    }


def resolve_passage_pointers_batch(
    lib: Any,
    handles: Iterable[str],
    *,
    registry: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    """Batch-resolve Passage pointer handles reusing one DB connection and per-work ``WorkBodyIndex``."""
    ordered: list[str] = []
    seen: set[str] = set()
    for raw_h in handles:
        if not isinstance(raw_h, str):
            continue
        try:
            ch = validate_pointer_handle(raw_h)
        except ValueError:
            continue
        if ch not in seen:
            seen.add(ch)
            ordered.append(ch)
    if not ordered:
        return {}

    try:
        targets = lookup_pointer_targets_batch(lib, ordered, registry=registry)
    except (ValueError, sqlite3.Error, OSError, PolicyConfigurationError):
        targets = {}

    results: dict[str, dict[str, Any]] = {}
    work_cache: dict[str, dict[str, Any]] = {}
    try:
        with lib._db() as shared_db:
            for ch in ordered:
                target = targets.get(ch)
                if target is None:
                    results[ch] = {
                        'handle': ch,
                        'resolved': False,
                        'available': False,
                        'unavailable_reason': 'Unknown passage pointer handle.',
                        'scope': None,
                        'target_id': None,
                        'work_id': None,
                        'passage_id': None,
                        'unit_id': None,
                        'section_id': None,
                        'selection_id': None,
                        'block_id': None,
                        'read_url': None,
                        'bookshare_reader_url': None,
                        'handoff': None,
                        'source_title': '',
                        'source_creator': '',
                        'heading': '',
                        'heading_withheld': False,
                        'locator': unavailable_pointer_locator(),
                        'source_permission': 'local_only',
                    }
                    continue
                results[ch] = resolve_passage_pointer(
                    lib,
                    ch,
                    registry=registry,
                    db=shared_db,
                    work_cache=work_cache,
                    prefetched_target=target,
                )
    except (ValueError, sqlite3.Error, OSError, PolicyConfigurationError):
        for ch in ordered:
            if ch not in results:
                target = targets.get(ch)
                if target is None:
                    results[ch] = {
                        'handle': ch,
                        'resolved': False,
                        'available': False,
                        'unavailable_reason': 'Unknown passage pointer handle.',
                        'scope': None,
                        'target_id': None,
                        'work_id': None,
                        'passage_id': None,
                        'unit_id': None,
                        'section_id': None,
                        'selection_id': None,
                        'block_id': None,
                        'read_url': None,
                        'bookshare_reader_url': None,
                        'handoff': None,
                        'source_title': '',
                        'source_creator': '',
                        'heading': '',
                        'heading_withheld': False,
                        'locator': unavailable_pointer_locator(),
                        'source_permission': 'local_only',
                    }
                else:
                    results[ch] = resolve_passage_pointer(
                        lib,
                        ch,
                        registry=registry,
                        db=None,
                        work_cache=work_cache,
                        prefetched_target=target,
                    )
    return results
