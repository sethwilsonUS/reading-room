"""Durable per-source AI processing permissions and external-provider guards.

Every source carries an AI processing permission governing whether extracted
text may ever be sent to an external AI provider. Permissions live in private
library state alongside durable curation and survive index rebuilds, storage
compaction, and migrations. Changing a permission to be less restrictive
requires explicit confirmation and never automatically starts paid work.
"""
from __future__ import annotations

from contextlib import nullcontext
import copy
import errno
import json
import os
from pathlib import Path
import re
import stat
from urllib.parse import urlsplit

from .storage import append_jsonl, atomic_json, now, writer

SCHEMA_VERSION = 1
LOCAL_ONLY = 'local_only'
EXTERNAL_ALLOWED = 'external_allowed'
PERMISSIONS = (LOCAL_ONLY, EXTERNAL_ALLOWED)

PERMISSION_ALIASES = {
    'local_only': LOCAL_ONLY,
    'local-only': LOCAL_ONLY,
    'external_allowed': EXTERNAL_ALLOWED,
    'external-allowed': EXTERNAL_ALLOWED,
}

ORIGINS = (
    'institutional_license',
    'publisher_terms',
    'user_choice',
    'intake_default',
)
EDITABLE_ORIGINS = (
    'institutional_license',
    'publisher_terms',
    'user_choice',
)

PERMISSION_LABELS = {
    LOCAL_ONLY: 'Local only',
    EXTERNAL_ALLOWED: 'External AI allowed',
}

ORIGIN_LABELS = {
    'institutional_license': 'Institutional or library license',
    'publisher_terms': 'Publisher or platform terms',
    'user_choice': 'User choice',
    'intake_default': 'Default on intake',
    'default': 'Library default (unrestricted source)',
}

DEFAULT_UNRESTRICTED_REASON = (
    'No source-specific restriction recorded. External AI still requires '
    'separate feature authorization and accepted spending limits.'
)
LICENSED_LIBRARY_DEFAULT_REASON = (
    'Licensed library e-resource; institutional license terms restrict '
    'external AI processing.'
)
DEFAULT_LOCAL_ONLY_REASON = 'Marked local-only to keep extracted text off external AI providers.'
DEFAULT_EXTERNAL_ALLOWED_REASON = 'Confirmed eligible for separately authorized external AI processing.'

MAX_REASON_LENGTH = 1000

LICENSED_LIBRARY_PROVIDERS = frozenset({
    'library',
    'libraries',
    'institutional_library',
    'academic_library',
    'university_library',
    'college_library',
    'library_eresource',
    'library_license',
    'interlibrary_loan',
    'ill',
    'course_reserve',
    'library_database',
    'proquest',
    'ebook_central',
    'ebsco',
    'ebscohost',
    'jstor',
    'hathitrust',
    'overdrive',
    'libby',
})

_LICENSED_PROVIDER_TOKENS = frozenset({
    'library',
    'libraries',
    'institutional',
    'eresource',
    'interlibrary',
    'ill',
    'reserve',
    'proquest',
    'ebsco',
    'ebscohost',
    'jstor',
    'hathitrust',
    'overdrive',
    'libby',
})

_LICENSED_TEXT_PATTERN = re.compile(
    r'\b(?:'
    r'licensed\s+library|'
    r'library\s+e-?resources?|'
    r'library\s+licen[cs]es?|'
    r'institutional\s+licen[cs]es?|'
    r'university\s+librar(?:y|ies)|'
    r'academic\s+librar(?:y|ies)|'
    r'college\s+librar(?:y|ies)|'
    r'seminary\s+librar(?:y|ies)|'
    r'public\s+librar(?:y|ies)|'
    r'interlibrary\s+loans?|'
    r'course\s+reserves?|'
    r'ebook\s+central|'
    r'proquest|'
    r'ebsco(?:host)?|'
    r'jstor|'
    r'hathitrust|'
    r'ezproxy|'
    r'libproxy'
    r')\b',
    re.IGNORECASE,
)

_LICENSED_URL_DOMAINS = (
    'proquest.com',
    'ebsco.com',
    'ebscohost.com',
    'jstor.org',
    'hathitrust.org',
    'overdrive.com',
    'libbyapp.com',
)


class ExternalAIProhibitedError(ValueError):
    """Raised when an operation tries to send a local-only source to an external AI provider."""


class PermissionConfirmationRequiredError(ValueError):
    """Raised when changing to a less restrictive AI permission without explicit confirmation."""


class PermissionConflictError(ValueError):
    """Raised when an edit references an outdated AI processing permission version."""


_MISSING = object()
_NOFOLLOW = getattr(os, 'O_NOFOLLOW', 0)
_NONBLOCK = getattr(os, 'O_NONBLOCK', 0)


def _store_path(state):
    return Path(state) / 'ai-permissions.json'


def _history_path(state):
    return Path(state) / 'ai-permissions-history.jsonl'


def _empty_store():
    return {'schema_version': SCHEMA_VERSION, 'works': {}, 'acquisitions': {}}


_SAFE_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,199}$')


def _is_safe_id(value) -> bool:
    return isinstance(value, str) and bool(_SAFE_ID_RE.fullmatch(value)) and '..' not in value


def _require_safe_id(value, label: str) -> str:
    if not _is_safe_id(value):
        raise ValueError(f'Invalid {label}.')
    return value


def _reject_json_constant(token: str) -> None:
    raise ValueError(f'Unsupported JSON constant {token!r}.')


_UNSUPPORTED_FSYNC_ERRNOS = frozenset({
    errno.EINVAL,
    getattr(errno, 'EOPNOTSUPP', errno.EINVAL),
    getattr(errno, 'ENOTSUP', errno.EINVAL),
})


def _str_list(value) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str) and item]


def _assert_not_symlink(
    path: Path,
    label: str,
    *,
    require_regular: bool = False,
    require_dir: bool = False,
) -> None:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        if require_dir:
            cur = path
            while True:
                parent = cur.parent
                if parent == cur:
                    return
                try:
                    pst = os.lstat(parent)
                except FileNotFoundError:
                    cur = parent
                    continue
                except OSError as exc:
                    raise ValueError(f'{label} parent could not be inspected: {exc}') from None
                if stat.S_ISLNK(pst.st_mode):
                    raise ValueError(f'{label} cannot be created inside a symbolic link.')
                if not stat.S_ISDIR(pst.st_mode):
                    raise ValueError(f'{label} parent must be a directory.')
                return
        return
    except OSError as exc:
        raise ValueError(f'{label} could not be inspected: {exc}') from None
    if stat.S_ISLNK(st.st_mode):
        raise ValueError(f'{label} cannot be a symbolic link.')
    if require_dir and not stat.S_ISDIR(st.st_mode):
        raise ValueError(f'{label} must be a directory.')
    if require_regular and not stat.S_ISREG(st.st_mode):
        raise ValueError(f'{label} must be a regular file.')


def _assert_ordinary_state(state) -> None:
    state_path = Path(state)
    _assert_not_symlink(state_path, 'Library state directory', require_dir=True)
    _assert_not_symlink(state_path / 'writer.lock', 'Library writer lock', require_regular=True)
    _assert_not_symlink(_store_path(state_path), 'AI processing permission store', require_regular=True)
    _assert_not_symlink(_history_path(state_path), 'AI processing permission history log', require_regular=True)


def _fsync_dir(directory: Path) -> None:
    """Flush directory entry changes to stable storage, propagating real I/O errors."""
    flags = os.O_RDONLY | _NOFOLLOW | getattr(os, 'O_DIRECTORY', 0)
    fd = os.open(directory, flags)
    try:
        try:
            os.fsync(fd)
        except OSError as exc:
            if exc.errno not in _UNSUPPORTED_FSYNC_ERRNOS:
                raise
    finally:
        os.close(fd)


def _read_text_nofollow(path: Path, *, label: str) -> str | object:
    try:
        fd = os.open(path, os.O_RDONLY | _NOFOLLOW | _NONBLOCK)
    except FileNotFoundError:
        return _MISSING
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f'{label} cannot be a symbolic link.') from None
        if exc.errno == errno.ENXIO:
            raise ValueError(f'{label} must be a regular file.') from None
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f'{label} must be a regular file.')
        chunks = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        return b''.join(chunks).decode('utf-8')
    except UnicodeDecodeError:
        raise ValueError(f'{label} must be valid UTF-8.') from None
    finally:
        os.close(fd)


def _read_json_nofollow(path: Path, default=_MISSING, *, label: str = 'JSON record'):
    raw_text = _read_text_nofollow(Path(path), label=label)
    if raw_text is _MISSING:
        return default
    try:
        return json.loads(raw_text, parse_constant=_reject_json_constant)
    except (json.JSONDecodeError, ValueError):
        raise ValueError(f'{label} contains invalid JSON.') from None


def _iter_json_dir(directory: Path, *, label: str = 'Library state directory') -> list[Path]:
    """Enumerate *.json files via os.scandir after lstat so symlinks/non-dirs fail closed."""
    try:
        st = os.lstat(directory)
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise ValueError(f'{label} could not be inspected: {exc}') from None
    if stat.S_ISLNK(st.st_mode):
        raise ValueError(f'{label} cannot be a symbolic link.')
    if not stat.S_ISDIR(st.st_mode):
        raise ValueError(f'{label} must be a directory.')
    try:
        with os.scandir(directory) as entries:
            names = sorted(
                entry.name
                for entry in entries
                if entry.name.endswith('.json') and not entry.name.startswith('.')
            )
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise ValueError(f'{label} could not be read: {exc}') from None
    return [directory / name for name in names]


def _validate_stored_record(entry, *, section: str, key: str) -> dict:
    if not isinstance(key, str) or not key.strip():
        raise ValueError(f'AI processing permission store {section} contains an invalid key.')
    if not isinstance(entry, dict):
        raise ValueError(f'AI processing permission store {section}[{key!r}] must be a JSON object.')
    if 'permission' not in entry:
        raise ValueError(f'AI processing permission store {section}[{key!r}] is missing a permission value.')
    normalize_permission(entry['permission'])
    if 'origin' in entry and entry['origin'] is not None and not isinstance(entry['origin'], str):
        raise ValueError(f'AI processing permission store {section}[{key!r}] has an invalid origin.')
    if 'reason' in entry and entry['reason'] is not None and not isinstance(entry['reason'], str):
        raise ValueError(f'AI processing permission store {section}[{key!r}] has an invalid reason.')
    for ts_key in ('created_at', 'updated_at', 'confirmed_at'):
        if ts_key in entry and entry[ts_key] is not None and not isinstance(entry[ts_key], str):
            raise ValueError(f'AI processing permission store {section}[{key!r}] has an invalid {ts_key}.')
    if 'version' in entry:
        ver = entry['version']
        if type(ver) is not int or ver < 0:
            raise ValueError(f'AI processing permission store {section}[{key!r}] has an invalid version.')
    if 'covered_acquisition_ids' in entry:
        covered = entry['covered_acquisition_ids']
        if not isinstance(covered, list) or any(not isinstance(item, str) or not item.strip() for item in covered):
            raise ValueError(f'AI processing permission store {section}[{key!r}] has invalid covered_acquisition_ids.')
    return dict(entry)


def _read_store(state):
    raw = _read_json_nofollow(_store_path(state), _MISSING, label='AI processing permission store')
    if raw is _MISSING:
        return _empty_store()
    if not isinstance(raw, dict):
        raise ValueError('AI processing permission store must be a JSON object.')
    if 'schema_version' in raw:
        sv = raw['schema_version']
        if type(sv) is not int or sv != SCHEMA_VERSION:
            raise ValueError('AI processing permission store has an unsupported schema_version.')
    if 'works' not in raw or not isinstance(raw['works'], dict):
        raise ValueError('AI processing permission store works must be a JSON object.')
    if 'acquisitions' not in raw or not isinstance(raw['acquisitions'], dict):
        raise ValueError('AI processing permission store acquisitions must be a JSON object.')
    works = {
        key: _validate_stored_record(val, section='works', key=key)
        for key, val in raw['works'].items()
    }
    acquisitions = {
        key: _validate_stored_record(val, section='acquisitions', key=key)
        for key, val in raw['acquisitions'].items()
    }
    return {
        'schema_version': SCHEMA_VERSION,
        'works': works,
        'acquisitions': acquisitions,
    }


def _write_store(state, store):
    state_path = Path(state)
    _assert_not_symlink(state_path, 'Library state directory', require_dir=True)
    _assert_not_symlink(_store_path(state_path), 'AI processing permission store', require_regular=True)
    store['schema_version'] = SCHEMA_VERSION
    json.dumps(store, ensure_ascii=False, allow_nan=False)
    atomic_json(_store_path(state_path), store)
    _fsync_dir(state_path)


def normalize_permission(value) -> str:
    if not isinstance(value, str):
        raise ValueError('Choose local-only or external-allowed for AI processing permission.')
    normalized = PERMISSION_ALIASES.get(value.strip().lower())
    if normalized is None:
        raise ValueError('Choose local-only or external-allowed for AI processing permission.')
    return normalized


def normalize_origin(value, *, default: str = 'user_choice') -> str:
    if value is None or value == '':
        return default
    if not isinstance(value, str):
        raise ValueError('Choose a supported AI processing permission origin.')
    normalized = value.strip().lower().replace('-', '_')
    if normalized not in ORIGINS:
        raise ValueError(
            'Choose a supported AI processing permission origin: '
            + ', '.join(ORIGINS)
            + '.'
        )
    return normalized


def normalize_reason(value, *, required: bool = True, default: str = '') -> str:
    if value is None:
        cleaned = default.replace('\r\n', '\n').replace('\r', '\n').strip()
    elif isinstance(value, str):
        cleaned = value.replace('\r\n', '\n').replace('\r', '\n').strip()
    else:
        raise ValueError('AI processing permission reason must be plain text.')
    if not cleaned:
        if required:
            raise ValueError('Provide a brief reason for this AI processing permission.')
        return default.replace('\r\n', '\n').replace('\r', '\n').strip()
    if len(cleaned) > MAX_REASON_LENGTH:
        raise ValueError(f'Keep the AI processing permission reason to {MAX_REASON_LENGTH} characters or fewer.')
    if any((ord(char) < 32 and char not in ('\n', '\t')) or ord(char) == 127 for char in cleaned):
        raise ValueError('AI processing permission reason contains unsupported control characters.')
    try:
        cleaned.encode('utf-8')
    except UnicodeEncodeError:
        raise ValueError('AI processing permission reason cannot contain unpaired Unicode surrogate characters.') from None
    return cleaned


def is_less_restrictive(current_permission: str, new_permission: str) -> bool:
    return current_permission == LOCAL_ONLY and new_permission == EXTERNAL_ALLOWED


def is_external_semantic_engine(engine: str | None) -> bool:
    return engine != 'local'


def _url_is_licensed_library(value) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        parsed = urlsplit(value.strip())
    except ValueError:
        return False
    host = (parsed.hostname or '').lower()
    if not host:
        return False
    if any(host == domain or host.endswith('.' + domain) for domain in _LICENSED_URL_DOMAINS):
        return True
    labels = host.split('.')
    return any(
        label in {'ezproxy', 'libproxy', 'library', 'libraries'}
        or 'ezproxy' in label
        or 'libproxy' in label
        for label in labels
    )


def is_licensed_library_context(context) -> bool:
    """Return True when acquisition metadata indicates licensed library material."""
    if not isinstance(context, dict):
        return False
    provenance = context.get('provenance') if isinstance(context.get('provenance'), dict) else {}
    metadata = context.get('metadata') if isinstance(context.get('metadata'), dict) else {}
    record = context.get('record') if isinstance(context.get('record'), dict) else {}

    for container in (context, provenance, metadata, record):
        if container.get('licensed_library') is True or container.get('institutional_license') is True:
            return True

    for key in ('provider', 'acquisition_provider', '_provider'):
        provider = context.get(key) or record.get(key)
        if isinstance(provider, str) and provider.strip():
            lowered = provider.strip().lower()
            if lowered in LICENSED_LIBRARY_PROVIDERS:
                return True
            tokens = {token for token in re.split(r'[_-]+', lowered) if token}
            if tokens & _LICENSED_PROVIDER_TOKENS:
                return True

    text_candidates = [
        context.get('source_label'),
        context.get('license'),
        context.get('license_type'),
        provenance.get('license'),
        provenance.get('license_type'),
        provenance.get('source_type'),
        provenance.get('format_reason'),
        metadata.get('acquisition_source_label'),
        record.get('source_label'),
        record.get('acquisition_source_label'),
        record.get('license'),
        record.get('license_type'),
    ]
    for candidate in text_candidates:
        if isinstance(candidate, str) and candidate.strip() and _LICENSED_TEXT_PATTERN.search(candidate):
            return True

    url_candidates = [
        context.get('source_url'),
        metadata.get('source_url'),
        provenance.get('source_url'),
        record.get('source_url'),
    ]
    for candidate in url_candidates:
        if _url_is_licensed_library(candidate):
            return True

    return False


def parse_context_permission(raw) -> dict | None:
    """Validate optional ai_processing_permission supplied in an intake context."""
    if raw is None:
        return None
    if isinstance(raw, str):
        permission = normalize_permission(raw)
        return {
            'permission': permission,
            'origin': 'user_choice',
            'reason': DEFAULT_LOCAL_ONLY_REASON if permission == LOCAL_ONLY else DEFAULT_EXTERNAL_ALLOWED_REASON,
            'confirm_less_restrictive': False,
        }
    if not isinstance(raw, dict):
        raise ValueError('Intake ai_processing_permission must be a permission string or JSON object.')
    if 'permission' not in raw:
        raise ValueError('Intake ai_processing_permission object must include a permission field.')
    permission = normalize_permission(raw.get('permission'))
    origin = normalize_origin(raw.get('origin'), default='institutional_license' if permission == LOCAL_ONLY else 'user_choice')
    default_reason = (
        LICENSED_LIBRARY_DEFAULT_REASON
        if permission == LOCAL_ONLY and origin == 'institutional_license'
        else DEFAULT_LOCAL_ONLY_REASON if permission == LOCAL_ONLY else DEFAULT_EXTERNAL_ALLOWED_REASON
    )
    reason = normalize_reason(raw.get('reason'), required='reason' in raw, default=default_reason)
    confirm = raw.get('confirm_less_restrictive', False)
    if type(confirm) is not bool:
        raise ValueError('confirm_less_restrictive must be true or false.')
    return {
        'permission': permission,
        'origin': origin,
        'reason': reason,
        'confirm_less_restrictive': confirm,
    }


def _decorate(record: dict | None, *, inferred_licensed: bool = False) -> dict:
    if record is None:
        if inferred_licensed:
            return {
                'permission': LOCAL_ONLY,
                'permission_label': PERMISSION_LABELS[LOCAL_ONLY],
                'is_local_only': True,
                'allows_external_ai': False,
                'reason': LICENSED_LIBRARY_DEFAULT_REASON,
                'origin': 'institutional_license',
                'origin_label': ORIGIN_LABELS['institutional_license'],
                'recorded': False,
                'inferred_licensed_default': True,
                'version': 0,
                'confirmed_less_restrictive': False,
                'created_at': None,
                'updated_at': None,
            }
        return {
            'permission': EXTERNAL_ALLOWED,
            'permission_label': PERMISSION_LABELS[EXTERNAL_ALLOWED],
            'is_local_only': False,
            'allows_external_ai': True,
            'reason': DEFAULT_UNRESTRICTED_REASON,
            'origin': 'default',
            'origin_label': ORIGIN_LABELS['default'],
            'recorded': False,
            'inferred_licensed_default': False,
            'version': 0,
            'confirmed_less_restrictive': False,
            'created_at': None,
            'updated_at': None,
        }
    if 'permission' not in record:
        raise ValueError('AI processing permission record is missing a permission value.')
    permission = normalize_permission(record['permission'])
    raw_origin = record.get('origin')
    origin = raw_origin if isinstance(raw_origin, str) and raw_origin in ORIGIN_LABELS else 'user_choice'
    raw_version = record.get('version', 1)
    if type(raw_version) is not int or raw_version < 0:
        raise ValueError('AI processing permission record has an invalid version.')
    raw_reason = record.get('reason')
    if raw_reason is not None and not isinstance(raw_reason, str):
        raise ValueError('AI processing permission record has an invalid reason.')
    return {
        'permission': permission,
        'permission_label': PERMISSION_LABELS[permission],
        'is_local_only': permission == LOCAL_ONLY,
        'allows_external_ai': permission == EXTERNAL_ALLOWED,
        'reason': raw_reason or '',
        'origin': origin,
        'origin_label': ORIGIN_LABELS[origin],
        'recorded': True,
        'inferred_licensed_default': False,
        'version': raw_version,
        'confirmed_less_restrictive': bool(record.get('confirmed_less_restrictive', False)),
        'created_at': record.get('created_at'),
        'updated_at': record.get('updated_at'),
        **({'confirmed_at': record['confirmed_at']} if record.get('confirmed_at') else {}),
    }


def _catalog_mapping(catalog: dict, key: str) -> dict:
    if not isinstance(catalog, dict):
        raise ValueError('Library catalog must be a JSON object.')
    if key not in catalog:
        return {}
    mapping = catalog[key]
    if not isinstance(mapping, dict):
        raise ValueError(f'Library catalog {key} must be a JSON object.')
    return mapping


def _catalog_acquisitions_for_work(catalog: dict, work_id: str) -> list[dict]:
    return [
        acq for acq in _catalog_mapping(catalog, 'acquisitions').values()
        if isinstance(acq, dict) and acq.get('work_id') == work_id
    ]


def _work_permission_from_store(store: dict, catalog: dict, work_id: str) -> dict:
    explicit = store['works'].get(work_id)
    acquisitions = _catalog_acquisitions_for_work(catalog, work_id)
    if isinstance(explicit, dict):
        decorated_explicit = _decorate(explicit)
        if decorated_explicit['is_local_only']:
            return decorated_explicit
        # Never let an uncovered restricted/licensed acquisition be silently weakened by an earlier work record.
        for acq in acquisitions:
            aid = acq.get('id')
            if not isinstance(aid, str) or not aid or _acquisition_covered_by_work(explicit, aid):
                continue
            stored_acq = store['acquisitions'].get(aid)
            if isinstance(stored_acq, dict) and normalize_permission(stored_acq['permission']) == LOCAL_ONLY:
                return _decorate(stored_acq)
            if stored_acq is None and is_licensed_library_context(acq):
                return _decorate(None, inferred_licensed=True)
        return decorated_explicit
    stored_acquisitions = []
    for acq in acquisitions:
        aid = acq.get('id')
        if not isinstance(aid, str) or not aid:
            continue
        stored_acq = store['acquisitions'].get(aid)
        if isinstance(stored_acq, dict):
            stored_acquisitions.append(stored_acq)
    if stored_acquisitions:
        restricted = next((item for item in stored_acquisitions if item.get('permission') == LOCAL_ONLY), None)
        return _decorate(restricted or stored_acquisitions[0])
    if any(is_licensed_library_context(acq) for acq in acquisitions):
        return _decorate(None, inferred_licensed=True)
    work = _catalog_mapping(catalog, 'works').get(work_id)
    if isinstance(work, dict) and is_licensed_library_context(work):
        return _decorate(None, inferred_licensed=True)
    return _decorate(None)


def _catalog_for(lib, catalog: dict | None = None) -> dict:
    if catalog is not None:
        if not isinstance(catalog, dict):
            raise ValueError('Library catalog must be a JSON object.')
        return catalog
    if hasattr(lib, '_catalog'):
        raw = lib._catalog()
        if not isinstance(raw, dict):
            raise ValueError('Library catalog must be a JSON object.')
        return raw
    raw = _read_json_nofollow(Path(lib.state) / 'catalog.json', _MISSING, label='Library catalog')
    if raw is _MISSING:
        return {'works': {}, 'files': {}, 'acquisitions': {}}
    if not isinstance(raw, dict):
        raise ValueError('Library catalog must be a JSON object.')
    return raw


def work_permission(lib, work_id: str, *, catalog: dict | None = None) -> dict:
    """Resolve the current effective AI processing permission for a work."""
    cat = _catalog_for(lib, catalog)
    store = _read_store(lib.state)
    return _work_permission_from_store(store, cat, work_id)


def acquisition_permission(
    lib,
    acquisition_id: str | None,
    *,
    work_ids: list[str] | None = None,
    catalog: dict | None = None,
    acquisition: dict | None = None,
) -> dict:
    """Resolve the current effective AI processing permission for an acquisition/intake."""
    if acquisition_id is not None and acquisition_id != '':
        _require_safe_id(acquisition_id, 'acquisition identifier')
    cat = _catalog_for(lib, catalog)
    cat_acquisitions = _catalog_mapping(cat, 'acquisitions')
    store = _read_store(lib.state)
    linked_works = [wid for wid in (work_ids or []) if isinstance(wid, str) and wid]
    if not linked_works and acquisition_id:
        cat_acq = cat_acquisitions.get(acquisition_id)
        if isinstance(cat_acq, dict) and isinstance(cat_acq.get('work_id'), str) and cat_acq['work_id']:
            linked_works = [cat_acq['work_id']]
    stored_acq = store['acquisitions'].get(acquisition_id) if acquisition_id else None
    if linked_works:
        resolved = [_work_permission_from_store(store, cat, wid) for wid in linked_works]
        restricted = next((item for item in resolved if item['is_local_only']), None)
        if restricted is not None:
            return restricted
        if (
            isinstance(stored_acq, dict)
            and normalize_permission(stored_acq['permission']) == LOCAL_ONLY
            and not all(_acquisition_covered_by_work(store['works'].get(wid), acquisition_id) for wid in linked_works)
        ):
            return _decorate(stored_acq)
        recorded = next((item for item in resolved if item['recorded']), None)
        if recorded is not None:
            return recorded
    if isinstance(stored_acq, dict):
        return _decorate(stored_acq)
    acq_record = acquisition
    if acq_record is None and acquisition_id:
        acquisitions_dir = Path(lib.state) / 'acquisitions'
        _assert_not_symlink(acquisitions_dir, 'Acquisitions directory', require_dir=True)
        raw_acq = _read_json_nofollow(
            acquisitions_dir / (acquisition_id + '.json'),
            _MISSING,
            label='Acquisition record',
        )
        if raw_acq is not _MISSING:
            if not isinstance(raw_acq, dict):
                raise ValueError('Acquisition record must be a JSON object.')
            acq_record = raw_acq
    if acq_record is None and acquisition_id:
        acq_record = cat_acquisitions.get(acquisition_id)
    if is_licensed_library_context(acq_record):
        return _decorate(None, inferred_licensed=True)
    return _decorate(None)


def is_local_only_work(lib, work_id: str, *, catalog: dict | None = None) -> bool:
    return work_permission(lib, work_id, catalog=catalog)['is_local_only']


def allows_external_ai(lib, work_id: str, *, catalog: dict | None = None) -> bool:
    return work_permission(lib, work_id, catalog=catalog)['allows_external_ai']


def local_only_work_ids(lib, *, catalog: dict | None = None) -> set[str]:
    cat = _catalog_for(lib, catalog)
    store = _read_store(lib.state)
    return {
        work_id
        for work_id in _catalog_mapping(cat, 'works')
        if _work_permission_from_store(store, cat, work_id)['is_local_only']
    }


def local_only_file_ids(lib, *, catalog: dict | None = None) -> set[str]:
    cat = _catalog_for(lib, catalog)
    restricted_works = local_only_work_ids(lib, catalog=cat)
    if not restricted_works:
        return set()
    return {
        fid
        for fid, record in _catalog_mapping(cat, 'files').items()
        if isinstance(record, dict) and isinstance(record.get('work_id'), str) and record['work_id'] in restricted_works
    }


def require_external_ai_allowed(
    lib,
    work_id: str,
    *,
    operation: str = 'external AI processing',
    catalog: dict | None = None,
) -> dict:
    """Refuse external AI dispatch when a source is marked local-only or unverifiable."""
    try:
        record = work_permission(lib, work_id, catalog=catalog)
    except (OSError, ValueError) as exc:
        raise ExternalAIProhibitedError(
            f'Cannot verify AI processing permission for {operation}: {exc}'
        ) from None
    if record['is_local_only']:
        raise ExternalAIProhibitedError(
            f"Cannot run {operation} for this source because its AI processing permission is "
            f"Local only ({record['origin_label']}: {record['reason']}). "
            'Local reading, exact search, and manual editing remain available.'
        )
    return record


def require_sources_external_allowed(
    state,
    *,
    work_ids=None,
    file_ids=None,
    operation: str = 'external AI processing',
) -> None:
    """Verify per-source AI processing permissions directly from library state before provider dispatch."""
    if not work_ids and not file_ids:
        return
    try:
        raw_catalog = _read_json_nofollow(Path(state) / 'catalog.json', _MISSING, label='Library catalog')
    except (OSError, ValueError) as exc:
        raise ExternalAIProhibitedError(
            f'Cannot verify AI processing permission for {operation} because catalog state could not be read: {exc}'
        ) from None
    if raw_catalog is _MISSING:
        if file_ids:
            raise ExternalAIProhibitedError(
                f'Cannot verify AI processing permission for {operation} because catalog state is unavailable.'
            )
        cat = {'works': {}, 'files': {}, 'acquisitions': {}}
    elif not isinstance(raw_catalog, dict):
        raise ExternalAIProhibitedError(
            f'Cannot verify AI processing permission for {operation} because catalog state is invalid.'
        )
    else:
        cat = raw_catalog
    try:
        store = _read_store(state)
    except (OSError, ValueError) as exc:
        raise ExternalAIProhibitedError(
            f'Cannot verify AI processing permission for {operation} because the permission store could not be read: {exc}'
        ) from None
    targets: set[str] = set()
    if work_ids:
        for wid in work_ids:
            if not isinstance(wid, str) or not wid.strip():
                raise ExternalAIProhibitedError(
                    f'Cannot verify AI processing permission for {operation} with an invalid work identifier.'
                )
            targets.add(wid)
    if file_ids:
        files_map = cat.get('files')
        if not isinstance(files_map, dict):
            raise ExternalAIProhibitedError(
                f'Cannot verify AI processing permission for {operation} because catalog file records are unavailable.'
            )
        for fid in file_ids:
            if not isinstance(fid, str) or not fid.strip():
                raise ExternalAIProhibitedError(
                    f'Cannot verify AI processing permission for {operation} with an invalid source file identifier.'
                )
            record = files_map.get(fid)
            work_id = record.get('work_id') if isinstance(record, dict) else None
            if not isinstance(work_id, str) or not work_id.strip():
                raise ExternalAIProhibitedError(
                    f'Cannot verify AI processing permission for unknown source file {fid!r}; refusing {operation}.'
                )
            targets.add(work_id)
    for wid in sorted(targets):
        try:
            resolved = _work_permission_from_store(store, cat, wid)
        except (OSError, ValueError) as exc:
            raise ExternalAIProhibitedError(
                f'Cannot verify AI processing permission for {operation}: {exc}'
            ) from None
        if resolved['is_local_only']:
            raise ExternalAIProhibitedError(
                f"Cannot run {operation} for this source because its AI processing permission is "
                f"Local only ({resolved['origin_label']}: {resolved['reason']}). "
                'Local reading, exact search, and manual editing remain available.'
            )


def _check_expected_version(current: dict, expected_version) -> None:
    if expected_version is None:
        return
    if type(expected_version) is not int or expected_version != current['version']:
        raise PermissionConflictError(
            'AI processing permission changed while this view was open. Reload before saving.'
        )


def _record_history(state, entry: dict) -> None:
    state_path = Path(state)
    history = _history_path(state_path)
    _assert_not_symlink(state_path, 'Library state directory', require_dir=True)
    _assert_not_symlink(history, 'AI processing permission history log', require_regular=True)
    json.dumps(entry, ensure_ascii=False, allow_nan=False)
    append_jsonl(history, entry)


def permission_history(lib, target_id: str) -> list[dict]:
    """Return durable audit history entries for a work or acquisition ID."""
    raw = _read_text_nofollow(_history_path(lib.state), label='AI processing permission history log')
    if raw is _MISSING:
        return []
    entries = []
    # Split strictly on physical newline characters so Unicode line/paragraph
    # separators (U+2028/U+2029) inside JSON strings never fracture a JSONL row.
    for raw_line in raw.split('\n'):
        line = raw_line.rstrip('\r')
        if not line.strip():
            continue
        try:
            event = json.loads(line, parse_constant=_reject_json_constant)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(event, dict):
            continue
        if (
            (isinstance(event.get('target_id'), str) and event['target_id'] == target_id)
            or target_id in _str_list(event.get('work_ids'))
            or target_id in _str_list(event.get('acquisition_ids'))
        ):
            entries.append(event)
    return entries


def set_work_permission(
    lib,
    work_id: str,
    permission: str,
    *,
    reason: str,
    origin: str = 'user_choice',
    confirm_less_restrictive: bool = False,
    expected_version: int | None = None,
    actor: str = 'user',
    locked: bool = False,
) -> dict:
    """Durably update a book's AI processing permission and sync linked acquisitions."""
    _require_safe_id(work_id, 'book identifier')
    normalized_permission = normalize_permission(permission)
    normalized_origin = normalize_origin(origin, default='user_choice')
    normalized_reason = normalize_reason(reason, required=True)
    if type(confirm_less_restrictive) is not bool:
        raise ValueError('confirm_less_restrictive must be true or false.')
    _assert_ordinary_state(lib.state)
    with nullcontext() if locked else writer(lib.state):
        cat = _catalog_for(lib)
        if work_id not in _catalog_mapping(cat, 'works'):
            raise LookupError('Unknown book.')
        store = _read_store(lib.state)
        current = _work_permission_from_store(store, cat, work_id)
        _check_expected_version(current, expected_version)
        less_restrictive = is_less_restrictive(current['permission'], normalized_permission)
        if less_restrictive and not confirm_less_restrictive:
            raise PermissionConfirmationRequiredError(
                'Changing a source from Local only to External AI allowed is less restrictive '
                'and requires explicit confirmation after checking the source’s license or terms.'
            )
        timestamp = now()
        next_version = current['version'] + 1
        existing_work = store['works'].get(work_id) or {}
        acquisition_ids = [
            acq['id']
            for acq in _catalog_acquisitions_for_work(cat, work_id)
            if isinstance(acq.get('id'), str) and acq['id']
        ]
        # Also sync any intake acquisition record pointing at this work.
        for path in _iter_json_dir(Path(lib.state) / 'intakes', label='Intake directory'):
            try:
                job = _read_json_nofollow(path, _MISSING, label='Intake record')
            except (OSError, ValueError):
                continue
            if isinstance(job, dict) and work_id in _str_list(job.get('work_ids')):
                aid = job.get('acquisition_id')
                if isinstance(aid, str) and aid and aid not in acquisition_ids:
                    acquisition_ids.append(aid)
        covered_acquisitions = sorted(
            {
                *(existing_work.get('covered_acquisition_ids') or []),
                *([existing_work['acquisition_id']] if isinstance(existing_work.get('acquisition_id'), str) else []),
                *acquisition_ids,
            }
        )
        record = {
            'permission': normalized_permission,
            'reason': normalized_reason,
            'origin': normalized_origin,
            'version': next_version,
            'confirmed_less_restrictive': less_restrictive,
            'created_at': existing_work.get('created_at') or current.get('created_at') or timestamp,
            'updated_at': timestamp,
            'work_id': work_id,
            'covered_acquisition_ids': covered_acquisitions,
            **({'confirmed_at': timestamp} if less_restrictive else {}),
        }
        store['works'][work_id] = copy.deepcopy(record)
        for aid in acquisition_ids:
            prior_acq = store['acquisitions'].get(aid) or {}
            store['acquisitions'][aid] = {
                **copy.deepcopy(record),
                'acquisition_id': aid,
                **({'source_identity': prior_acq['source_identity']} if prior_acq.get('source_identity') else {}),
            }
        _write_store(lib.state, store)
        _record_history(
            lib.state,
            {
                'target_scope': 'work',
                'target_id': work_id,
                'work_ids': [work_id],
                'acquisition_ids': acquisition_ids,
                'previous_permission': current['permission'],
                'permission': normalized_permission,
                'reason': normalized_reason,
                'origin': normalized_origin,
                'confirmed_less_restrictive': less_restrictive,
                'version': next_version,
                'actor': actor,
                'created_at': timestamp,
            },
        )
        decorated = _decorate(store['works'][work_id])
        from .intake import reconcile_intake_jobs_for_work
        reconcile_intake_jobs_for_work(lib, work_id, catalog=cat, locked=True)
        return decorated


def set_acquisition_permission(
    lib,
    acquisition_id: str,
    permission: str,
    *,
    reason: str,
    origin: str = 'user_choice',
    confirm_less_restrictive: bool = False,
    expected_version: int | None = None,
    work_ids: list[str] | None = None,
    source_identity: str | None = None,
    acquisition: dict | None = None,
    actor: str = 'user',
    locked: bool = False,
) -> dict:
    """Durably update AI processing permission for an acquisition and any linked works."""
    _require_safe_id(acquisition_id, 'acquisition identifier')
    normalized_permission = normalize_permission(permission)
    normalized_origin = normalize_origin(origin, default='user_choice')
    normalized_reason = normalize_reason(reason, required=True)
    if type(confirm_less_restrictive) is not bool:
        raise ValueError('confirm_less_restrictive must be true or false.')
    _assert_ordinary_state(lib.state)
    with nullcontext() if locked else writer(lib.state):
        cat = _catalog_for(lib)
        cat_works = _catalog_mapping(cat, 'works')
        cat_acquisitions = _catalog_mapping(cat, 'acquisitions')
        store = _read_store(lib.state)
        linked_works = list(dict.fromkeys(wid for wid in (work_ids or []) if isinstance(wid, str) and wid))
        cat_acq = cat_acquisitions.get(acquisition_id)
        if isinstance(cat_acq, dict) and isinstance(cat_acq.get('work_id'), str) and cat_acq['work_id'] and cat_acq['work_id'] not in linked_works:
            linked_works.append(cat_acq['work_id'])
        if acquisition is None:
            acquisitions_dir = Path(lib.state) / 'acquisitions'
            _assert_not_symlink(acquisitions_dir, 'Acquisitions directory', require_dir=True)
            raw_acq = _read_json_nofollow(
                acquisitions_dir / (acquisition_id + '.json'),
                _MISSING,
                label='Acquisition record',
            )
            if raw_acq is not _MISSING:
                if not isinstance(raw_acq, dict):
                    raise ValueError('Acquisition record must be a JSON object.')
                acquisition = raw_acq
            else:
                acquisition = cat_acq
        if isinstance(acquisition, dict):
            for wid in _str_list(acquisition.get('existing_work_ids')):
                if wid in cat_works and wid not in linked_works:
                    linked_works.append(wid)
        current = acquisition_permission(
            lib,
            acquisition_id,
            work_ids=linked_works,
            catalog=cat,
            acquisition=acquisition,
        )
        _check_expected_version(current, expected_version)
        less_restrictive = is_less_restrictive(current['permission'], normalized_permission)
        if less_restrictive and not confirm_less_restrictive:
            raise PermissionConfirmationRequiredError(
                'Changing a source from Local only to External AI allowed is less restrictive '
                'and requires explicit confirmation after checking the source’s license or terms.'
            )
        timestamp = now()
        next_version = current['version'] + 1
        prior_acq = store['acquisitions'].get(acquisition_id) or {}
        record = {
            'permission': normalized_permission,
            'reason': normalized_reason,
            'origin': normalized_origin,
            'version': next_version,
            'confirmed_less_restrictive': less_restrictive,
            'created_at': prior_acq.get('created_at') or current.get('created_at') or timestamp,
            'updated_at': timestamp,
            'acquisition_id': acquisition_id,
            **({'source_identity': source_identity or prior_acq.get('source_identity')}
               if (source_identity or prior_acq.get('source_identity')) else {}),
            **({'confirmed_at': timestamp} if less_restrictive else {}),
        }
        store['acquisitions'][acquisition_id] = copy.deepcopy(record)
        for wid in linked_works:
            if wid in cat_works:
                prior_work = store['works'].get(wid) or {}
                covered = sorted(
                    {
                        *(prior_work.get('covered_acquisition_ids') or []),
                        *([prior_work['acquisition_id']] if isinstance(prior_work.get('acquisition_id'), str) else []),
                        acquisition_id,
                    }
                )
                store['works'][wid] = {
                    **copy.deepcopy(record),
                    'work_id': wid,
                    'covered_acquisition_ids': covered,
                }
        _write_store(lib.state, store)
        _record_history(
            lib.state,
            {
                'target_scope': 'acquisition',
                'target_id': acquisition_id,
                'work_ids': linked_works,
                'acquisition_ids': [acquisition_id],
                'previous_permission': current['permission'],
                'permission': normalized_permission,
                'reason': normalized_reason,
                'origin': normalized_origin,
                'confirmed_less_restrictive': less_restrictive,
                'version': next_version,
                'actor': actor,
                'created_at': timestamp,
            },
        )
        return _decorate(store['acquisitions'][acquisition_id])


def _acquisition_covered_by_work(work_perm: dict | None, acquisition_id: str) -> bool:
    if not isinstance(work_perm, dict):
        return False
    covered = set(work_perm.get('covered_acquisition_ids') or [])
    if isinstance(work_perm.get('acquisition_id'), str):
        covered.add(work_perm['acquisition_id'])
    return acquisition_id in covered


def plan_intake_initial_permission(
    lib,
    acquisition: dict,
    *,
    permission: str | None = None,
    reason: str | None = None,
    origin: str | None = None,
    confirm_less_restrictive: bool = False,
    catalog: dict | None = None,
) -> dict:
    """Resolve and validate initial intake AI permission without mutating durable state."""
    if type(confirm_less_restrictive) is not bool:
        raise ValueError('confirm_less_restrictive must be true or false.')
    context_perm = parse_context_permission(acquisition.get('ai_processing_permission'))
    explicit = permission is not None or context_perm is not None
    if permission is None and (reason is not None or origin is not None) and context_perm is None:
        raise ValueError('Supply --ai-permission when setting an AI permission reason or origin.')

    cat = _catalog_for(lib, catalog)
    cat_works = _catalog_mapping(cat, 'works')
    store = _read_store(lib.state)
    linked_works = [
        wid for wid in _str_list(acquisition.get('existing_work_ids'))
        if wid in cat_works
    ]
    current = acquisition_permission(
        lib,
        acquisition['id'],
        work_ids=linked_works,
        catalog=cat,
        acquisition=acquisition,
    )
    licensed_default = is_licensed_library_context(acquisition)
    acq_entry = store['acquisitions'].get(acquisition['id'])
    explicitly_loosened_for_acq = (
        (isinstance(acq_entry, dict) and acq_entry.get('permission') == EXTERNAL_ALLOWED)
        or (
            bool(linked_works)
            and all(
                isinstance(store['works'].get(wid), dict)
                and store['works'][wid].get('permission') == EXTERNAL_ALLOWED
                and _acquisition_covered_by_work(store['works'][wid], acquisition['id'])
                for wid in linked_works
            )
        )
    )

    if not explicit:
        if licensed_default:
            if current['recorded'] and (current['is_local_only'] or explicitly_loosened_for_acq):
                return {'effective': current, 'write': None, 'linked_works': linked_works}
            effective = _decorate(None, inferred_licensed=True)
            return {
                'effective': effective,
                'write': {
                    'permission': LOCAL_ONLY,
                    'reason': LICENSED_LIBRARY_DEFAULT_REASON,
                    'origin': 'institutional_license',
                    'confirm_less_restrictive': False,
                    'actor': 'intake_default',
                },
                'linked_works': linked_works,
            }
        return {'effective': current, 'write': None, 'linked_works': linked_works}

    chosen_permission = normalize_permission(
        permission if permission is not None else context_perm['permission']
    )
    chosen_origin = normalize_origin(
        origin if origin is not None else (
            context_perm['origin'] if context_perm else (
                'institutional_license' if (chosen_permission == LOCAL_ONLY and licensed_default) else 'user_choice'
            )
        ),
        default='user_choice',
    )
    default_reason = (
        LICENSED_LIBRARY_DEFAULT_REASON
        if chosen_permission == LOCAL_ONLY and chosen_origin == 'institutional_license'
        else DEFAULT_LOCAL_ONLY_REASON if chosen_permission == LOCAL_ONLY else DEFAULT_EXTERNAL_ALLOWED_REASON
    )
    if reason is not None:
        chosen_reason = normalize_reason(reason, required=True)
    elif context_perm is not None and context_perm.get('reason'):
        chosen_reason = normalize_reason(context_perm['reason'], required=True)
    else:
        chosen_reason = default_reason
    effective_confirm = confirm_less_restrictive or bool(
        context_perm and context_perm.get('confirm_less_restrictive')
    )
    # Check whether overriding an existing local-only record or a licensed-library default.
    baseline_permission = (
        LOCAL_ONLY
        if (current['is_local_only'] or (licensed_default and not explicitly_loosened_for_acq))
        else current['permission']
    )
    if is_less_restrictive(baseline_permission, chosen_permission) and not effective_confirm:
        raise PermissionConfirmationRequiredError(
            'Changing a source from Local only to External AI allowed is less restrictive '
            'and requires explicit confirmation after checking the source’s license or terms.'
        )
    if (
        current['recorded']
        and current['permission'] == chosen_permission
        and current['origin'] == chosen_origin
        and current['reason'] == chosen_reason
    ):
        return {'effective': current, 'write': None, 'linked_works': linked_works}
    preview = _decorate(
        {
            'permission': chosen_permission,
            'reason': chosen_reason,
            'origin': chosen_origin,
            'version': current['version'] + 1,
            'confirmed_less_restrictive': is_less_restrictive(baseline_permission, chosen_permission),
        }
    )
    return {
        'effective': preview,
        'write': {
            'permission': chosen_permission,
            'reason': chosen_reason,
            'origin': chosen_origin,
            'confirm_less_restrictive': effective_confirm,
            'actor': 'intake',
        },
        'linked_works': linked_works,
    }


def set_intake_initial_permission(
    lib,
    acquisition: dict,
    *,
    permission: str | None = None,
    reason: str | None = None,
    origin: str | None = None,
    confirm_less_restrictive: bool = False,
    locked: bool = False,
) -> dict:
    """Apply explicit or safe-default AI processing permission when creating an intake."""
    _assert_ordinary_state(lib.state)
    with nullcontext() if locked else writer(lib.state):
        plan = plan_intake_initial_permission(
            lib,
            acquisition,
            permission=permission,
            reason=reason,
            origin=origin,
            confirm_less_restrictive=confirm_less_restrictive,
        )
        if plan['write'] is None:
            return plan['effective']
        spec = plan['write']
        return set_acquisition_permission(
            lib,
            acquisition['id'],
            spec['permission'],
            reason=spec['reason'],
            origin=spec['origin'],
            confirm_less_restrictive=spec['confirm_less_restrictive'],
            work_ids=plan['linked_works'],
            source_identity=acquisition.get('identity'),
            acquisition=acquisition,
            actor=spec['actor'],
            locked=True,
        )


def bind_acquisition_to_work(
    lib,
    acquisition_id: str,
    work_id: str,
    *,
    acquisition_record: dict | None = None,
    locked: bool = False,
) -> dict | None:
    """Attach a durable acquisition AI permission to its indexed work ID without weakening it."""
    if not isinstance(acquisition_id, str) or not acquisition_id or not isinstance(work_id, str) or not work_id:
        return None
    _assert_ordinary_state(lib.state)
    with nullcontext() if locked else writer(lib.state):
        store = _read_store(lib.state)
        acq_perm = store['acquisitions'].get(acquisition_id)
        work_perm = store['works'].get(work_id)
        if isinstance(work_perm, dict):
            covered = set(work_perm.get('covered_acquisition_ids') or [])
            if isinstance(work_perm.get('acquisition_id'), str):
                covered.add(work_perm['acquisition_id'])
            # Never weaken an existing local-only work record.
            if work_perm.get('permission') == LOCAL_ONLY:
                return _decorate(work_perm)
            # Never let a distinct restricted acquisition (or newer restriction) be silently dropped.
            if isinstance(acq_perm, dict) and acq_perm.get('permission') == LOCAL_ONLY:
                if acquisition_id not in covered or int(acq_perm.get('version', 0)) > int(work_perm.get('version', 0)):
                    timestamp = now()
                    next_version = max(int(work_perm.get('version', 0)), int(acq_perm.get('version', 0))) + 1
                    restricted_record = {
                        **copy.deepcopy(acq_perm),
                        'work_id': work_id,
                        'acquisition_id': acquisition_id,
                        'version': next_version,
                        'updated_at': timestamp,
                        'covered_acquisition_ids': sorted(covered | {acquisition_id}),
                    }
                    store['works'][work_id] = copy.deepcopy(restricted_record)
                    store['acquisitions'][acquisition_id] = copy.deepcopy(restricted_record)
                    _write_store(lib.state, store)
                    _record_history(
                        lib.state,
                        {
                            'target_scope': 'work',
                            'target_id': work_id,
                            'work_ids': [work_id],
                            'acquisition_ids': [acquisition_id],
                            'previous_permission': work_perm.get('permission', EXTERNAL_ALLOWED),
                            'permission': LOCAL_ONLY,
                            'reason': restricted_record.get('reason', DEFAULT_LOCAL_ONLY_REASON),
                            'origin': restricted_record.get('origin', 'user_choice'),
                            'confirmed_less_restrictive': False,
                            'version': next_version,
                            'actor': 'acquisition_bind',
                            'created_at': timestamp,
                        },
                    )
                    return _decorate(store['works'][work_id])
            # Never let a distinct unrecorded licensed-library acquisition be silently overridden.
            if (
                acq_perm is None
                and acquisition_record is not None
                and is_licensed_library_context(acquisition_record)
                and acquisition_id not in covered
            ):
                timestamp = now()
                next_version = int(work_perm.get('version', 0)) + 1
                record = {
                    'permission': LOCAL_ONLY,
                    'reason': LICENSED_LIBRARY_DEFAULT_REASON,
                    'origin': 'institutional_license',
                    'version': next_version,
                    'confirmed_less_restrictive': False,
                    'created_at': timestamp,
                    'updated_at': timestamp,
                    'work_id': work_id,
                    'acquisition_id': acquisition_id,
                    'covered_acquisition_ids': sorted(covered | {acquisition_id}),
                }
                store['works'][work_id] = copy.deepcopy(record)
                store['acquisitions'][acquisition_id] = copy.deepcopy(record)
                _write_store(lib.state, store)
                _record_history(
                    lib.state,
                    {
                        'target_scope': 'work',
                        'target_id': work_id,
                        'work_ids': [work_id],
                        'acquisition_ids': [acquisition_id],
                        'previous_permission': work_perm.get('permission', EXTERNAL_ALLOWED),
                        'permission': LOCAL_ONLY,
                        'reason': LICENSED_LIBRARY_DEFAULT_REASON,
                        'origin': 'institutional_license',
                        'confirmed_less_restrictive': False,
                        'version': next_version,
                        'actor': 'intake_default',
                        'created_at': timestamp,
                    },
                )
                return _decorate(store['works'][work_id])
            return _decorate(work_perm)
        if isinstance(acq_perm, dict):
            covered = sorted(set(acq_perm.get('covered_acquisition_ids') or []) | {acquisition_id})
            store['works'][work_id] = {
                **copy.deepcopy(acq_perm),
                'work_id': work_id,
                'covered_acquisition_ids': covered,
            }
            _write_store(lib.state, store)
            return _decorate(store['works'][work_id])
        if acquisition_record is not None and is_licensed_library_context(acquisition_record):
            timestamp = now()
            record = {
                'permission': LOCAL_ONLY,
                'reason': LICENSED_LIBRARY_DEFAULT_REASON,
                'origin': 'institutional_license',
                'version': 1,
                'confirmed_less_restrictive': False,
                'created_at': timestamp,
                'updated_at': timestamp,
                'work_id': work_id,
                'acquisition_id': acquisition_id,
                'covered_acquisition_ids': [acquisition_id],
            }
            store['works'][work_id] = copy.deepcopy(record)
            store['acquisitions'][acquisition_id] = copy.deepcopy(record)
            _write_store(lib.state, store)
            _record_history(
                lib.state,
                {
                    'target_scope': 'work',
                    'target_id': work_id,
                    'work_ids': [work_id],
                    'acquisition_ids': [acquisition_id],
                    'previous_permission': LOCAL_ONLY,
                    'permission': LOCAL_ONLY,
                    'reason': LICENSED_LIBRARY_DEFAULT_REASON,
                    'origin': 'institutional_license',
                    'confirmed_less_restrictive': False,
                    'version': 1,
                    'actor': 'intake_default',
                    'created_at': timestamp,
                },
            )
            return _decorate(store['works'][work_id])
        return None


def permission_summary(lib, *, catalog: dict | None = None) -> dict:
    """Cheap read-only summary of AI processing permissions across the library."""
    cat = _catalog_for(lib, catalog)
    store = _read_store(lib.state)
    works = _catalog_mapping(cat, 'works')
    by_origin: dict[str, int] = {}
    local_only_ids: list[str] = []
    external_allowed_ids: list[str] = []
    for work_id in sorted(works):
        resolved = _work_permission_from_store(store, cat, work_id)
        origin = resolved['origin']
        by_origin[origin] = by_origin.get(origin, 0) + 1
        if resolved['is_local_only']:
            local_only_ids.append(work_id)
        else:
            external_allowed_ids.append(work_id)
    return {
        'total_books': len(works),
        'local_only_books': len(local_only_ids),
        'external_allowed_books': len(external_allowed_ids),
        'by_origin': by_origin,
        'local_only_work_ids': local_only_ids,
    }


def list_work_permissions(lib, *, catalog: dict | None = None) -> list[dict]:
    cat = _catalog_for(lib, catalog)
    store = _read_store(lib.state)
    items = []
    for work_id, work in sorted(
        _catalog_mapping(cat, 'works').items(),
        key=lambda pair: str((pair[1] if isinstance(pair[1], dict) else {}).get('title', '')).casefold(),
    ):
        items.append({
            'work_id': work_id,
            'title': work.get('title', work_id) if isinstance(work, dict) else work_id,
            **_work_permission_from_store(store, cat, work_id),
        })
    return items


def review_coverage_summary(lib, works: dict | None = None, *, catalog: dict | None = None) -> dict:
    """Honest AI metadata review coverage separating local-only skips from unreviewed eligible books."""
    cat = _catalog_for(lib, catalog)
    if works is not None:
        if not isinstance(works, dict):
            raise ValueError('Library catalog works must be a JSON object.')
        work_map = works
    else:
        work_map = _catalog_mapping(cat, 'works')
    restricted = local_only_work_ids(lib, catalog=cat) & set(work_map)
    eligible = set(work_map) - restricted

    ai_reviewed: set[str] = set()
    reviews_dir = Path(lib.state) / 'reviews'
    try:
        reviews_st = os.lstat(reviews_dir)
    except OSError:
        reviews_st = None
    if reviews_st is not None and not stat.S_ISLNK(reviews_st.st_mode) and stat.S_ISDIR(reviews_st.st_mode):
        for work_id in work_map:
            if not _is_safe_id(work_id):
                continue
            try:
                draft = _read_json_nofollow(reviews_dir / (work_id + '.json'), _MISSING, label='Review draft')
            except (OSError, ValueError):
                continue
            draft_status = draft.get('suggestion_status') if isinstance(draft, dict) else None
            if isinstance(draft_status, str) and draft_status in {'complete', 'partial'}:
                ai_reviewed.add(work_id)

    skipped_targets = 0
    intakes_dir = Path(lib.state) / 'intakes'
    try:
        intake_paths = _iter_json_dir(intakes_dir, label='Intake directory')
    except (OSError, ValueError):
        intake_paths = []
    for path in intake_paths:
        try:
            job = _read_json_nofollow(path, _MISSING, label='Intake record')
        except (OSError, ValueError):
            continue
        if not isinstance(job, dict):
            continue
        raw_targets = job.get('targets')
        if not isinstance(raw_targets, list):
            continue
        for target in raw_targets:
            if not isinstance(target, dict):
                continue
            target_status = target.get('status')
            target_work_id = target.get('work_id')
            target_attempts = target.get('attempts', 0)
            if target_status == 'skipped_local_only':
                skipped_targets += 1
            elif (
                target.get('scope') == 'work'
                and isinstance(target_work_id, str)
                and target_work_id in work_map
                and type(target_attempts) is int
                and target_attempts > 0
                and isinstance(target_status, str)
                and target_status in {'applied', 'no_change', 'needs_evidence', 'incomplete'}
            ):
                ai_reviewed.add(target_work_id)

    reviewed_eligible = ai_reviewed & eligible
    unreviewed_eligible = eligible - reviewed_eligible
    return {
        'total_books': len(work_map),
        'eligible_books': len(eligible),
        'ai_reviewed_books': len(reviewed_eligible),
        'eligible_unreviewed_books': len(unreviewed_eligible),
        'local_only_skipped_books': len(restricted),
        'local_only_skipped_targets': skipped_targets,
        'scope': (
            'External AI metadata review coverage only. Local-only sources are excluded from '
            'external AI review; manual editing and source verification remain available.'
        ),
    }
