"""Durable curation and atomic, single-writer index generations."""
from __future__ import annotations
import contextlib, datetime as dt, errno, fcntl, hashlib, json, os, sqlite3, stat, tempfile, uuid
from pathlib import Path

_FSYNC_DIR_UNSUPPORTED_ERRNOS = frozenset({
    errno.EINVAL,
    getattr(errno, 'EOPNOTSUPP', errno.EINVAL),
    getattr(errno, 'ENOTSUP', errno.EINVAL),
})


def fsync_dir(path):
    """Flush directory entry changes (file creation or atomic replace) to stable storage."""
    flags = os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0) | getattr(os, 'O_NOFOLLOW', 0)
    try:
        dir_fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno in _FSYNC_DIR_UNSUPPORTED_ERRNOS:
            return
        raise
    try:
        os.fsync(dir_fd)
    except OSError as exc:
        if exc.errno not in _FSYNC_DIR_UNSUPPORTED_ERRNOS:
            raise
    finally:
        os.close(dir_fd)


def fsync_file(path):
    """Flush a regular file's data and metadata to stable storage without following symlinks."""
    flags = os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    fd = os.open(path, flags)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError('Expected an ordinary file.')
        try:
            os.fsync(fd)
        except OSError as exc:
            if exc.errno not in _FSYNC_DIR_UNSUPPORTED_ERRNOS:
                raise
    finally:
        os.close(fd)


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def uid(prefix):
    return prefix + '_' + uuid.uuid4().hex[:20]


def stable(prefix, *parts):
    return prefix + '_' + hashlib.sha256('\0'.join(map(str, parts)).encode()).hexdigest()[:24]


def digest(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as f:
        for data in iter(lambda: f.read(1024 * 1024), b''): h.update(data)
    return h.hexdigest()


def read_json(path, default=None):
    try: return json.loads(Path(path).read_text())
    except FileNotFoundError: return default


def atomic_json(path, data):
    path = Path(path); path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix='.' + path.name, dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as f:
            json.dump(data, f, ensure_ascii=False, indent=2); f.write('\n'); f.flush(); os.fsync(f.fileno())
        os.replace(name, path)
        fsync_dir(path.parent)
    finally:
        if os.path.exists(name): os.unlink(name)


@contextlib.contextmanager
def writer(state):
    state = Path(state)
    if state.is_symlink():
        raise ValueError(f'State directory must not be a symlink: {state}')
    state.mkdir(parents=True, exist_ok=True)
    lock_path = state / 'writer.lock'
    if lock_path.is_symlink():
        raise ValueError(f'Writer lock must be an ordinary file: {lock_path}')
    flags = os.O_CREAT | os.O_RDWR | os.O_APPEND | getattr(os, 'O_NOFOLLOW', 0)
    try:
        fd = os.open(lock_path, flags, 0o600)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EMLINK):
            raise ValueError(f'Writer lock must be an ordinary file: {lock_path}') from None
        raise
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f'Writer lock must be an ordinary file: {lock_path}')
    except Exception:
        os.close(fd)
        raise
    with os.fdopen(fd, 'a+') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try: yield
        finally: fcntl.flock(lock, fcntl.LOCK_UN)


def _is_valid_jsonl_tail(tail: bytes) -> bool:
    """Return True when an unterminated trailing fragment is a complete UTF-8 JSON row."""
    stripped = tail.rstrip(b'\r')
    if not stripped.strip():
        return False
    try:
        json.loads(stripped.decode('utf-8'))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False
    return True


def append_jsonl(path, record):
    encoded = (json.dumps(record, ensure_ascii=False) + '\n').encode('utf-8')
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, 'O_NOFOLLOW', 0), 0o644)
    except FileExistsError:
        fd = None
    if fd is not None:
        os.close(fd)
        try:
            fsync_dir(path.parent)
        except BaseException:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
    elif path.stat().st_size:
        with path.open('r+b') as existing:
            existing.seek(-1, os.SEEK_END)
            if existing.read(1) != b'\n':
                existing.seek(0)
                raw = existing.read()
                tail_start = raw.rfind(b'\n') + 1
                if _is_valid_jsonl_tail(raw[tail_start:]):
                    existing.seek(0, os.SEEK_END)
                    existing.write(b'\n')
                else:
                    existing.truncate(tail_start)
                existing.flush()
                os.fsync(existing.fileno())
    else:
        fsync_dir(path.parent)
    with path.open('ab') as f:
        f.write(encoded)
        f.flush()
        os.fsync(f.fileno())


def append_jsonl_batch(path, records):
    """Atomically append a validated batch; caller holds the shared writer lock.

    Replacing a complete temporary log ensures a failed write cannot leave half
    a reviewed correction applied. Existing bytes, including history, survive.
    """
    if not records:
        return
    appended = ''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in records).encode('utf-8')
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    previous = path.read_bytes() if path.exists() else b''
    if previous and not previous.endswith(b'\n'):
        tail_start = previous.rfind(b'\n') + 1
        if _is_valid_jsonl_tail(previous[tail_start:]):
            previous += b'\n'
        else:
            previous = previous[:tail_start]
    fd, name = tempfile.mkstemp(prefix='.' + path.name, dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(previous)
            stream.write(appended)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        fsync_dir(path.parent)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def jsonl(path):
    path = Path(path)
    if not path.exists():
        return []
    result = []
    # Split strictly on physical newline bytes so U+2028/U+2029 inside JSON text
    # never fracture a valid JSONL row into unparseable fragments. Report invalid
    # UTF-8 in any completed row (followed by b'\n'); tolerate torn UTF-8 only on
    # an unterminated trailing fragment, and skip truncated JSON fragments left
    # behind by an interrupted append.
    parts = path.read_bytes().split(b'\n')
    last_idx = len(parts) - 1
    for idx, raw_line in enumerate(parts):
        line = raw_line.rstrip(b'\r')
        if not line.strip():
            continue
        is_incomplete_final = idx == last_idx
        try:
            text = line.decode('utf-8')
        except UnicodeDecodeError:
            if is_incomplete_final:
                continue  # Torn trailing UTF-8 sequence cannot invalidate earlier events.
            raise
        try:
            result.append(json.loads(text))
        except json.JSONDecodeError:
            continue  # Interrupted log line cannot invalidate earlier events.
    return result


SCHEMA = '''
PRAGMA page_size=8192;
PRAGMA journal_mode=DELETE;
PRAGMA synchronous=FULL;
CREATE TABLE works(id TEXT PRIMARY KEY,title TEXT,author TEXT,data TEXT);
CREATE TABLE sections(id TEXT PRIMARY KEY,work_id TEXT,title TEXT,ordinal INTEGER,data TEXT);
CREATE INDEX sections_work ON sections(work_id,ordinal);
CREATE TABLE blocks(id TEXT PRIMARY KEY,work_id TEXT,section_id TEXT,ordinal INTEGER,file_id TEXT,text TEXT,data TEXT);
CREATE INDEX blocks_context ON blocks(work_id,ordinal);
CREATE INDEX blocks_section ON blocks(section_id,ordinal);
CREATE TABLE block_files(file_id TEXT PRIMARY KEY,work_id TEXT,path TEXT,warnings TEXT);
CREATE INDEX block_files_work ON block_files(work_id);
CREATE TABLE block_sections(section_id TEXT PRIMARY KEY,work_id TEXT,attribution TEXT,heading_path_id INTEGER,member_id INTEGER,text_type TEXT,default_flags INTEGER);
CREATE INDEX block_sections_work ON block_sections(work_id);
CREATE TABLE block_heading_paths(work_id TEXT,path_id INTEGER,headings TEXT,PRIMARY KEY(work_id,path_id)) WITHOUT ROWID;
CREATE TABLE block_members(work_id TEXT,member_id INTEGER,member TEXT,PRIMARY KEY(work_id,member_id)) WITHOUT ROWID;
CREATE TABLE passages(id TEXT PRIMARY KEY,work_id TEXT,section_id TEXT,ordinal INTEGER,first_ordinal INTEGER,last_ordinal INTEGER,text TEXT,heading TEXT,attribution TEXT,boilerplate INTEGER,data TEXT);
CREATE INDEX passages_work ON passages(work_id,ordinal);
CREATE INDEX passages_section ON passages(section_id,ordinal);
CREATE VIRTUAL TABLE passage_fts USING fts5(text,heading,attribution,content='passages',content_rowid='rowid',tokenize='unicode61 remove_diacritics 2');
CREATE TABLE facets(target_id TEXT,work_id TEXT,facet TEXT,value TEXT,origin TEXT,status TEXT,evidence TEXT);
CREATE INDEX facets_lookup ON facets(facet,value,work_id);
CREATE TABLE metadata(key TEXT PRIMARY KEY,value TEXT);
'''


class ClosingConnection(sqlite3.Connection):
    """SQLite connection whose ``with`` block also closes it.

    The standard library's connection context manager only commits or rolls
    back; the file handle stays open until garbage collection, which leaks
    descriptors in the long-running server and raises ResourceWarning on
    Python 3.13+. Every connection here is scoped to one ``with`` block.
    """
    def __exit__(self, exc_type, exc, tb):
        try:
            return super().__exit__(exc_type, exc, tb)
        finally:
            self.close()


def open_sqlite(database, **kwargs):
    """Open a ClosingConnection; arguments match :func:`sqlite3.connect`."""
    return sqlite3.connect(database, factory=ClosingConnection, **kwargs)


def connect(path):
    db=open_sqlite(f'file:{path}?mode=ro',uri=True)
    db.row_factory=sqlite3.Row
    return db
