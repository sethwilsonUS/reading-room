"""Durable same-edition page witnesses for copies lacking printed page markers."""
from __future__ import annotations

import copy
import datetime as dt
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from typing import Any
from urllib.parse import urlparse

from . import block_records
from .ai_policy import PolicyConfigurationError, reject_json_constant, validate_json_depth
from .storage import append_jsonl, digest, now, uid, writer

WITNESS_KINDS: tuple[str, ...] = ('logos', 'search_inside', 'print_copy', 'library_copy', 'other')
TARGET_SCOPES: tuple[str, ...] = ('passage', 'selection', 'unit', 'section')

_ID_RE = re.compile(r'^[A-Za-z0-9_.:-]{1,160}$')
_ISBN_RE = re.compile(r'^[0-9Xx -]{10,32}$')
_ISO_DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')
_ALLOWED_RECORD_KEYS = frozenset({
    'target_scope',
    'target_id',
    'page',
    'witness_identity',
    'witness_kind',
    'witness_url',
    'edition_evidence',
    'witness_edition',
    'witness_year',
    'witness_isbn',
    'same_edition',
    'checked_by',
    'checked_at',
    'notes',
    'request_id',
})
_FORBIDDEN_WITNESS_HOSTS = frozenset({'read.bookshare.org'})
_DIFFERENT_EDITION_TOKENS = re.compile(
    r'\b(?:different|wrong|other|another|mismatched)\s+edition\b',
    re.I,
)
_EDITION_ORDINAL_MAP = {
    'first': '1st',
    'second': '2nd',
    'third': '3rd',
    'fourth': '4th',
    'fifth': '5th',
    'sixth': '6th',
    'seventh': '7th',
    'eighth': '8th',
    'ninth': '9th',
    'tenth': '10th',
    'revised': 'rev',
}


def _check_utf8(value: str, label: str) -> None:
    try:
        value.encode('utf-8')
    except UnicodeEncodeError as exc:
        raise ValueError(f'{label} contains invalid Unicode characters.') from exc


def _validate_line(value: Any, label: str, *, maximum: int, required: bool = False) -> str:
    if value is None:
        if required:
            raise ValueError(f'{label} is required.')
        return ''
    if not isinstance(value, str):
        raise ValueError(f'{label} must be text.')
    _check_utf8(value, label)
    normalized = value.replace('\r\n', '\n').replace('\r', '\n')
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in normalized):
        raise ValueError(f'{label} cannot contain control characters.')
    cleaned = re.sub(r'\s+', ' ', normalized).strip()
    if required and not cleaned:
        raise ValueError(f'{label} is required.')
    if len(cleaned) > maximum:
        raise ValueError(f'{label} must be at most {maximum} characters.')
    return cleaned


def _validate_multiline(value: Any, label: str, *, maximum: int, required: bool = False) -> str:
    if value is None:
        if required:
            raise ValueError(f'{label} is required.')
        return ''
    if not isinstance(value, str):
        raise ValueError(f'{label} must be text.')
    _check_utf8(value, label)
    normalized = value.replace('\r\n', '\n').replace('\r', '\n')
    if any((ord(ch) < 32 and ch not in ('\n', '\t')) or ord(ch) == 127 for ch in normalized):
        raise ValueError(f'{label} cannot contain control characters.')
    cleaned = normalized.strip()
    if required and not cleaned:
        raise ValueError(f'{label} is required.')
    if len(cleaned) > maximum:
        raise ValueError(f'{label} must be at most {maximum} characters.')
    return cleaned


def _validate_identifier(value: Any, label: str) -> str:
    if not isinstance(value, str) or '..' in value or not _ID_RE.fullmatch(value):
        raise ValueError(f'{label} must be a valid identifier.')
    return value


def _validate_checked_at(value: Any, *, apply_default: bool = True) -> str | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        return dt.datetime.now(dt.timezone.utc).date().isoformat() if apply_default else None
    cleaned = _validate_line(value, 'Check date', maximum=64, required=True)
    if not cleaned.isascii():
        raise ValueError('Check date must be an ISO-8601 date (YYYY-MM-DD) or timestamp.')
    if _ISO_DATE_RE.fullmatch(cleaned):
        try:
            dt.date.fromisoformat(cleaned)
        except ValueError as exc:
            raise ValueError('Check date must be a valid calendar date (YYYY-MM-DD).') from exc
        return cleaned
    try:
        parsed = dt.datetime.fromisoformat(cleaned)
    except ValueError as exc:
        raise ValueError('Check date must be a valid ISO-8601 date (YYYY-MM-DD) or timestamp.') from exc
    return parsed.isoformat()


def _validate_witness_url(value: Any) -> str:
    cleaned = _validate_line(value, 'Witness URL', maximum=2000, required=False)
    if not cleaned:
        return ''
    parsed = urlparse(cleaned)
    host = (parsed.hostname or '').lower()
    if parsed.scheme not in ('http', 'https') or not parsed.netloc or parsed.username or parsed.password:
        raise ValueError('Witness URL must be an HTTP or HTTPS URL without embedded credentials.')
    if host in _FORBIDDEN_WITNESS_HOSTS:
        raise ValueError('Personal Bookshare Web Reader links cannot be recorded as a scholarly page witness.')
    return cleaned


def _norm_edition(value: str) -> str:
    text = re.sub(r'[.,;:()\[\]]+', ' ', value.casefold())
    tokens = []
    for tok in text.split():
        mapped = _EDITION_ORDINAL_MAP.get(tok, tok)
        if mapped in ('edition', 'ed', 'edn'):
            continue
        tokens.append(mapped)
    return ' '.join(tokens)


def _norm_year(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return ''
    text = str(value).strip()
    match = re.search(r'\b(\d{4})\b', text)
    return match.group(1) if match else text


def validate_witness_payload(payload: Any, *, apply_default_checked_at: bool = True) -> dict[str, Any]:
    """Validate a page witness payload strictly before resolving or storing it."""
    if not isinstance(payload, dict):
        raise ValueError('Page witness payload must be a JSON object.')
    unknown = set(payload) - _ALLOWED_RECORD_KEYS
    if unknown:
        raise ValueError('Unsupported page witness fields: ' + ', '.join(sorted(unknown)) + '.')
    target_scope = payload.get('target_scope')
    if not isinstance(target_scope, str) or target_scope not in TARGET_SCOPES:
        raise ValueError('Choose a passage, selection, reading unit, or section for the page witness.')
    target_id = _validate_identifier(payload.get('target_id'), 'Target ID')

    page = _validate_line(payload.get('page'), 'Printed page', maximum=500, required=True)
    if block_records.FORBIDDEN_PAGE_LABEL_RE.search(page):
        raise ValueError('Extraction, layout, and PDF page indices cannot be used as printed page numbers.')

    same_edition = payload.get('same_edition')
    if type(same_edition) is not bool or same_edition is not True:
        raise ValueError(
            'A page witness must come from the same edition as this source copy; '
            'a different edition or format pagination is rejected.'
        )

    witness_identity = _validate_line(
        payload.get('witness_identity'), 'Witness identity', maximum=500, required=True
    )
    raw_kind = payload.get('witness_kind', 'other')
    if raw_kind is None or raw_kind == '':
        witness_kind = 'other'
    elif not isinstance(raw_kind, str) or raw_kind not in WITNESS_KINDS:
        raise ValueError('Choose a supported witness kind (logos, search_inside, print_copy, library_copy, or other).')
    else:
        witness_kind = raw_kind
    witness_url = _validate_witness_url(payload.get('witness_url'))
    edition_evidence = _validate_multiline(
        payload.get('edition_evidence'), 'Edition evidence', maximum=4000, required=True
    )
    witness_edition = _validate_line(payload.get('witness_edition'), 'Witness edition', maximum=500)
    if witness_edition and _DIFFERENT_EDITION_TOKENS.search(witness_edition):
        raise ValueError(
            'A different edition is rejected as a page witness; record a witness only from the same edition.'
        )
    raw_year = payload.get('witness_year')
    if raw_year is not None and raw_year != '':
        if isinstance(raw_year, bool) or not isinstance(raw_year, (str, int)):
            raise ValueError('Witness publication year must be text or a year integer.')
        witness_year = _validate_line(str(raw_year), 'Witness publication year', maximum=40, required=True)
    else:
        witness_year = ''
    witness_isbn = _validate_line(payload.get('witness_isbn'), 'Witness ISBN', maximum=40)
    if witness_isbn:
        compact_isbn = re.sub(r'[ -]', '', witness_isbn)
        if not _ISBN_RE.fullmatch(witness_isbn) or len(compact_isbn) not in (10, 13):
            raise ValueError('Witness ISBN must be a 10- or 13-character ISBN.')
    checked_by = _validate_line(payload.get('checked_by'), 'Checked by', maximum=200, required=True)
    checked_at = _validate_checked_at(payload.get('checked_at'), apply_default=apply_default_checked_at)
    notes = _validate_multiline(payload.get('notes'), 'Notes', maximum=4000)

    raw_request_id = payload.get('request_id')
    request_id = None
    if raw_request_id is not None and raw_request_id != '':
        request_id = _validate_identifier(raw_request_id, 'Request ID')

    cleaned: dict[str, Any] = {
        'target_scope': target_scope,
        'target_id': target_id,
        'page': page,
        'witness_identity': witness_identity,
        'witness_kind': witness_kind,
        'edition_evidence': edition_evidence,
        'same_edition': True,
        'checked_by': checked_by,
        **({'checked_at': checked_at} if checked_at is not None else {}),
    }
    if witness_url:
        cleaned['witness_url'] = witness_url
    if witness_edition:
        cleaned['witness_edition'] = witness_edition
    if witness_year:
        cleaned['witness_year'] = witness_year
    if witness_isbn:
        cleaned['witness_isbn'] = witness_isbn
    if notes:
        cleaned['notes'] = notes
    if request_id is not None:
        cleaned['request_id'] = request_id
    return cleaned


def _verify_files_for_hashes(lib: Any, cat: dict[str, Any], work: dict[str, Any], file_ids: list[str]) -> dict[str, str]:
    indexed = {f['id']: f for f in work.get('files', []) if isinstance(f, dict) and f.get('id')}
    hashes: dict[str, str] = {}
    for fid in dict.fromkeys(file_ids):
        file = cat.get('files', {}).get(fid)
        old = indexed.get(fid)
        if not file or not old or not file.get('available') or file.get('state') != 'ready' or file.get('sha256') != old.get('sha256'):
            raise ValueError('Source version is unavailable or changed; synchronize before recording a page witness.')
        try:
            unchanged = digest(Path(file['path'])) == file.get('sha256')
        except OSError:
            unchanged = False
        if not unchanged:
            raise ValueError('Source file changed or disappeared; synchronize before recording a page witness.')
        hashes[fid] = str(file['sha256'])
    return hashes


def _resolve_target(lib: Any, target_scope: str, target_id: str) -> dict[str, Any]:
    from . import unit_citations

    cat = lib._catalog()
    effective, edits = lib._effective(cat)
    if target_scope == 'selection':
        saved = unit_citations.selection(lib, target_id)
        if not saved.get('available'):
            raise ValueError(saved.get('error') or 'Saved selection is unavailable.')
        if unit_citations.selection_has_multiple_components(lib, target_id):
            raise ValueError(
                'This selection spans multiple separately credited source components; '
                'record a page witness on a single-component selection instead.'
            )
        work_id = saved['work_id']
        work = effective[work_id]
        source_hashes = dict(saved['source_identity']['source_hashes'])
        return {
            'work': work,
            'work_id': work_id,
            'edition_id': work.get('edition_id'),
            'unit_id': saved['unit_id'],
            'selection_id': target_id,
            'source_hashes': source_hashes,
            'edits': edits,
        }
    if target_scope == 'unit':
        unit, work, blocks, _ = unit_citations._load_unit(lib, target_id)
        files = unit_citations._verify_files(lib, work, blocks)
        return {
            'work': work,
            'work_id': work['id'],
            'edition_id': work.get('edition_id'),
            'unit_id': target_id,
            'section_id': unit.get('root_section_id'),
            'source_hashes': {f['file_id']: f['sha256'] for f in files},
            'edits': edits,
        }
    if target_scope == 'passage':
        with lib._db() as db:
            row = db.execute('SELECT * FROM passages WHERE id=?', (target_id,)).fetchone()
            if row is None:
                raise ValueError('Unknown passage ID.')
            work_id = row['work_id']
            work_row = db.execute('SELECT data FROM works WHERE id=?', (work_id,)).fetchone()
            indexed_work = json.loads(work_row['data']) if work_row is not None else effective[work_id]
        work = effective[work_id]
        file_ids = json.loads(row['data']).get('file_ids', [])
        source_hashes = _verify_files_for_hashes(lib, cat, indexed_work, file_ids)
        return {
            'work': work,
            'work_id': work_id,
            'edition_id': work.get('edition_id'),
            'section_id': row['section_id'],
            'passage_id': target_id,
            'source_hashes': source_hashes,
            'edits': edits,
        }
    # section
    with lib._db() as db:
        row = db.execute('SELECT * FROM sections WHERE id=?', (target_id,)).fetchone()
        if row is None:
            raise ValueError('Unknown section ID.')
        work_id = row['work_id']
        work_row = db.execute('SELECT data FROM works WHERE id=?', (work_id,)).fetchone()
        indexed_work = json.loads(work_row['data']) if work_row is not None else effective[work_id]
        section_file_ids = list(
            dict.fromkeys(
                b['file_id']
                for b in block_records.blocks_for_section(db, target_id)
                if b.get('file_id')
            )
        )
    work = effective[work_id]
    file_ids = section_file_ids or [
        f['id'] for f in indexed_work.get('files', []) if isinstance(f, dict) and f.get('id')
    ]
    source_hashes = _verify_files_for_hashes(lib, cat, indexed_work, file_ids)
    return {
        'work': work,
        'work_id': work_id,
        'edition_id': work.get('edition_id'),
        'section_id': target_id,
        'source_hashes': source_hashes,
        'edits': edits,
    }


def _effective_work_edition_year(target_info: dict[str, Any]) -> tuple[str, str]:
    work = target_info['work']
    edits = target_info.get('edits') or {}
    meta = work.get('metadata') or {}
    wb = (edits.get((work['id'], 'bibliography')) or {}).get('value') or {}
    work_edition = str((wb.get('edition') if 'edition' in wb else meta.get('edition')) or '').strip()
    work_year = str(
        (wb.get('year') if 'year' in wb else (meta.get('publication_year') or meta.get('year'))) or ''
    ).strip()
    return work_edition, work_year


def _check_work_edition_compatibility(cleaned: dict[str, Any], target_info: dict[str, Any]) -> None:
    work_edition, work_year = _effective_work_edition_year(target_info)

    if cleaned.get('witness_edition') and work_edition:
        if _norm_edition(cleaned['witness_edition']) != _norm_edition(work_edition):
            raise ValueError(
                f"Witness edition '{cleaned['witness_edition']}' does not match this source copy’s edition "
                f"'{work_edition}'; a different edition is rejected as a page witness."
            )
    if cleaned.get('witness_year') and work_year:
        if _norm_year(cleaned['witness_year']) != _norm_year(work_year):
            raise ValueError(
                f"Witness publication year '{cleaned['witness_year']}' does not match this source copy’s "
                f"publication year '{work_year}'; a different edition is rejected as a page witness."
            )
    if 'source_edition' in cleaned:
        snap_edition = str(cleaned.get('source_edition') or '').strip()
        if (snap_edition or work_edition) and _norm_edition(snap_edition) != _norm_edition(work_edition):
            raise ValueError(
                f"Recorded page witness edition snapshot '{snap_edition}' no longer matches current source "
                f"edition '{work_edition}'."
            )
    if 'source_year' in cleaned:
        snap_year = str(cleaned.get('source_year') or '').strip()
        if (snap_year or work_year) and _norm_year(snap_year) != _norm_year(work_year):
            raise ValueError(
                f"Recorded page witness year snapshot '{snap_year}' no longer matches current source "
                f"publication year '{work_year}'."
            )


def _read_witness_events(lib: Any) -> list[dict[str, Any]]:
    path = Path(lib.state) / 'page-witnesses.jsonl'
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return []
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EISDIR, errno.ENOTDIR, getattr(errno, 'ENXIO', errno.EINVAL)):
            raise ValueError('Page witness log must be an ordinary file.') from None
        raise ValueError(f'Unable to read page witness log: {exc.strerror}') from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError('Page witness log must be an ordinary file.')
    except Exception:
        os.close(fd)
        raise
    chunks: list[bytes] = []
    with os.fdopen(fd, 'rb') as stream:
        while True:
            chunk = stream.read(65536)
            if not chunk:
                break
            chunks.append(chunk)
    raw = b''.join(chunks)
    parts = raw.split(b'\n')
    last_idx = len(parts) - 1
    events: list[dict[str, Any]] = []
    for idx, raw_line in enumerate(parts):
        line = raw_line.rstrip(b'\r')
        if not line.strip():
            continue
        is_incomplete_final = idx == last_idx
        try:
            text = line.decode('utf-8')
        except UnicodeDecodeError:
            if is_incomplete_final:
                continue
            raise ValueError('Page witness log contains invalid UTF-8 data.') from None
        try:
            parsed = json.loads(text, parse_constant=reject_json_constant)
            validate_json_depth(parsed, 'Page witness log')
        except (ValueError, RecursionError, PolicyConfigurationError) as exc:
            if is_incomplete_final:
                continue
            raise ValueError(f'Page witness log contains corrupt entry: {exc}') from None
        if isinstance(parsed, dict):
            events.append(parsed)
    return events


def _request_fingerprint(cleaned: dict[str, Any]) -> str:
    canonical = {k: v for k, v in cleaned.items() if k != 'request_id'}
    if 'checked_at' not in canonical:
        canonical['checked_at'] = None
    return hashlib.sha256(
        json.dumps(canonical, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    ).hexdigest()


def record_page_witness(lib: Any, payload: dict[str, Any]) -> dict[str, Any]:
    """Durably record a same-edition page witness; strictly rejects different editions."""
    cleaned = validate_witness_payload(payload, apply_default_checked_at=False)
    fingerprint = _request_fingerprint(cleaned)
    request_id = cleaned.get('request_id')
    log_path = Path(lib.state) / 'page-witnesses.jsonl'

    with writer(lib.state):
        events = _read_witness_events(lib)
        if request_id is not None:
            existing = next(
                (e for e in events if e.get('action') == 'record' and e.get('request_id') == request_id),
                None,
            )
            if existing is not None:
                if (
                    existing.get('target_scope') != cleaned['target_scope']
                    or existing.get('target_id') != cleaned['target_id']
                    or existing.get('request_fingerprint') != fingerprint
                ):
                    raise ValueError('That request_id was already used for a different page witness.')
                result = copy.deepcopy(existing)
                result['idempotent'] = True
                return result

        target_info = _resolve_target(lib, cleaned['target_scope'], cleaned['target_id'])
        _check_work_edition_compatibility(cleaned, target_info)
        source_edition, source_year = _effective_work_edition_year(target_info)
        if not cleaned.get('checked_at'):
            cleaned['checked_at'] = dt.datetime.now(dt.timezone.utc).date().isoformat()

        record: dict[str, Any] = {
            'id': uid('witness'),
            'action': 'record',
            'work_id': target_info['work_id'],
            'edition_id': target_info.get('edition_id'),
            'source_edition': source_edition,
            'source_year': source_year,
            'source_hashes': target_info['source_hashes'],
            'created_at': now(),
            'request_fingerprint': fingerprint,
            **cleaned,
        }
        for key in ('section_id', 'unit_id', 'selection_id', 'passage_id'):
            if target_info.get(key):
                record[key] = target_info[key]
        append_jsonl(log_path, record)
        return copy.deepcopy(record)


def revoke_page_witness(
    lib: Any,
    witness_id: str,
    *,
    reason: str = '',
    request_id: str | None = None,
    target_scope: str | None = None,
    target_id: str | None = None,
) -> dict[str, Any]:
    """Append a durable revocation entry for a recorded page witness."""
    cleaned_id = _validate_identifier(witness_id, 'Witness ID')
    cleaned_reason = _validate_multiline(reason, 'Revocation reason', maximum=1000) or 'Revoked by author.'
    cleaned_req = _validate_identifier(request_id, 'Request ID') if request_id else None
    if target_scope is not None and target_scope not in TARGET_SCOPES:
        raise ValueError('Choose a passage, selection, reading unit, or section for the page witness.')
    cleaned_target_id = _validate_identifier(target_id, 'Target ID') if target_id is not None else None
    log_path = Path(lib.state) / 'page-witnesses.jsonl'

    with writer(lib.state):
        events = _read_witness_events(lib)
        if cleaned_req is not None:
            existing_rev = next(
                (e for e in events if e.get('action') == 'revoke' and e.get('request_id') == cleaned_req),
                None,
            )
            if existing_rev is not None:
                if (
                    existing_rev.get('witness_id') != cleaned_id
                    or existing_rev.get('reason') != cleaned_reason
                    or (target_scope is not None and existing_rev.get('target_scope') != target_scope)
                    or (cleaned_target_id is not None and existing_rev.get('target_id') != cleaned_target_id)
                ):
                    raise ValueError('That request_id was already used for a different page witness revocation.')
                result = copy.deepcopy(existing_rev)
                result['idempotent'] = True
                return result
        target_rec = next((e for e in events if e.get('action') == 'record' and e.get('id') == cleaned_id), None)
        if target_rec is None:
            raise ValueError('Unknown page witness ID.')
        if (target_scope is not None and target_rec.get('target_scope') != target_scope) or (
            cleaned_target_id is not None and target_rec.get('target_id') != cleaned_target_id
        ):
            raise ValueError('That page witness belongs to a different target and cannot be revoked from this route.')
        already_revoked = any(
            e.get('action') == 'revoke' and e.get('witness_id') == cleaned_id for e in events
        )
        if already_revoked:
            raise ValueError('That page witness has already been revoked.')
        event: dict[str, Any] = {
            'id': uid('wrevoke'),
            'action': 'revoke',
            'witness_id': cleaned_id,
            'target_scope': target_rec.get('target_scope'),
            'target_id': target_rec.get('target_id'),
            'work_id': target_rec.get('work_id'),
            'reason': cleaned_reason,
            'created_at': now(),
        }
        if cleaned_req is not None:
            event['request_id'] = cleaned_req
        append_jsonl(log_path, event)
        return copy.deepcopy(event)


def list_page_witnesses(
    lib: Any,
    *,
    work_id: str | None = None,
    target_scope: str | None = None,
    target_id: str | None = None,
    include_revoked: bool = False,
) -> list[dict[str, Any]]:
    """List recorded page witnesses with active/revoked state."""
    if work_id is not None:
        _validate_identifier(work_id, 'Work ID')
    if target_scope is not None and target_scope not in TARGET_SCOPES:
        raise ValueError('Unsupported witness target scope.')
    if target_id is not None:
        _validate_identifier(target_id, 'Target ID')

    events = _read_witness_events(lib)
    records_by_id: dict[str, dict[str, Any]] = {}
    revoked_by_id: dict[str, dict[str, Any]] = {}
    active_by_target: dict[tuple[str, str], str] = {}
    for ev in events:
        action = ev.get('action')
        if action == 'record' and isinstance(ev.get('id'), str):
            rec = copy.deepcopy(ev)
            rec['active'] = True
            rec['revoked'] = False
            key = (str(rec.get('target_scope') or ''), str(rec.get('target_id') or ''))
            prev_id = active_by_target.get(key)
            if prev_id and prev_id in records_by_id:
                records_by_id[prev_id]['active'] = False
                records_by_id[prev_id]['superseded_by'] = rec['id']
            active_by_target[key] = rec['id']
            records_by_id[rec['id']] = rec
        elif action == 'revoke' and isinstance(ev.get('witness_id'), str):
            wid = ev['witness_id']
            revoked_by_id[wid] = ev
            if wid in records_by_id:
                records_by_id[wid]['active'] = False
                records_by_id[wid]['revoked'] = True
                records_by_id[wid]['revoked_at'] = ev.get('created_at')
                records_by_id[wid]['revocation_reason'] = ev.get('reason')
                key = (str(records_by_id[wid].get('target_scope') or ''), str(records_by_id[wid].get('target_id') or ''))
                if active_by_target.get(key) == wid:
                    active_by_target.pop(key, None)

    results = []
    for rec in records_by_id.values():
        if work_id is not None and rec.get('work_id') != work_id:
            continue
        if target_scope is not None and rec.get('target_scope') != target_scope:
            continue
        if target_id is not None and rec.get('target_id') != target_id:
            continue
        if not include_revoked and not rec.get('active'):
            continue
        results.append(rec)
    return results


def _hashes_match(witness_hashes: Any, current_hashes: dict[str, str] | list[str] | None) -> bool:
    if not current_hashes:
        return False
    if isinstance(witness_hashes, dict) and isinstance(current_hashes, dict):
        return witness_hashes == current_hashes
    if isinstance(witness_hashes, dict):
        w_vals = sorted(str(v) for v in witness_hashes.values() if v)
    elif isinstance(witness_hashes, list):
        w_vals = sorted(str(v) for v in witness_hashes if v)
    else:
        return False
    if isinstance(current_hashes, dict):
        c_vals = sorted(str(v) for v in current_hashes.values() if v)
    else:
        c_vals = sorted(str(v) for v in current_hashes if v)
    return bool(w_vals) and w_vals == c_vals


def _hashes_subset_match(witness_hashes: Any, current_hashes: dict[str, str] | list[str] | None) -> bool:
    if not current_hashes:
        return False
    if isinstance(witness_hashes, dict) and isinstance(current_hashes, dict):
        return all(witness_hashes.get(fid) == sha for fid, sha in current_hashes.items())
    w_vals = (
        {str(v) for v in witness_hashes.values() if v}
        if isinstance(witness_hashes, dict)
        else {str(v) for v in witness_hashes if v}
        if isinstance(witness_hashes, list)
        else set()
    )
    c_vals = (
        {str(v) for v in current_hashes.values() if v}
        if isinstance(current_hashes, dict)
        else {str(v) for v in current_hashes if v}
    )
    return bool(c_vals) and c_vals.issubset(w_vals)


def resolve_target_witness(
    lib: Any,
    *,
    work_id: str,
    edition_id: str | None,
    source_hashes: dict[str, str] | list[str],
    targets: list[tuple[str, str]],
    work: dict[str, Any] | None = None,
    edits: dict[Any, Any] | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Return the active same-edition witness for the first matching target, or ``(None, reason)``."""
    if not targets:
        return None, None
    try:
        active = list_page_witnesses(lib, work_id=work_id, include_revoked=False)
    except ValueError:
        return None, 'witness_store_unreadable'
    by_target = {
        (str(w.get('target_scope') or ''), str(w.get('target_id') or '')): w
        for w in active
        if w.get('active') is True and w.get('same_edition') is True
    }
    saw_stale = False
    saw_edition_mismatch = False
    effective_work = work
    effective_edits = edits
    own_target_cache: dict[tuple[str, str], dict[str, Any] | None] = {}
    for scope, tid in targets:
        if not tid:
            continue
        candidate = by_target.get((scope, tid))
        if candidate is None:
            continue
        if edition_id and candidate.get('edition_id') and candidate.get('edition_id') != edition_id:
            saw_stale = True
            continue
        recorded_hashes = candidate.get('source_hashes')
        if _hashes_match(recorded_hashes, source_hashes):
            pass
        elif _hashes_subset_match(recorded_hashes, source_hashes) and hasattr(lib, '_catalog'):
            key = (scope, tid)
            if key not in own_target_cache:
                try:
                    own_target_cache[key] = _resolve_target(lib, scope, tid)
                except ValueError:
                    own_target_cache[key] = None
            own_info = own_target_cache[key]
            if (
                own_info is None
                or (edition_id and own_info.get('edition_id') and own_info.get('edition_id') != edition_id)
                or not _hashes_match(recorded_hashes, own_info.get('source_hashes'))
            ):
                saw_stale = True
                continue
        else:
            saw_stale = True
            continue
        if effective_work is None and hasattr(lib, '_effective') and hasattr(lib, '_catalog'):
            works_map, loaded_edits = lib._effective(lib._catalog())
            effective_work = works_map.get(work_id)
            effective_edits = loaded_edits
        if isinstance(effective_work, dict):
            try:
                _check_work_edition_compatibility(
                    candidate,
                    {'work': effective_work, 'edits': effective_edits or {}},
                )
            except ValueError:
                saw_edition_mismatch = True
                continue
        return candidate, None
    if saw_edition_mismatch:
        return None, 'edition_mismatch'
    if saw_stale:
        return None, 'stale_witness'
    return None, None


def witness_payload_from_fields(
    data: dict[str, Any],
    *,
    target_scope: str | None = None,
    target_id: str | None = None,
) -> dict[str, Any]:
    """Build a page-witness payload from submitted form or JSON fields."""
    raw_same = data.get('same_edition')
    if isinstance(raw_same, bool):
        same_edition = raw_same
    elif isinstance(raw_same, str):
        same_edition = raw_same.strip().lower() in ('yes', 'true', '1', 'on')
    else:
        same_edition = False
    raw_diff = data.get('different_edition')
    if raw_diff is True or (isinstance(raw_diff, str) and raw_diff.strip().lower() in ('yes', 'true', '1', 'on')):
        same_edition = False

    def _str(key: str) -> str:
        val = data.get(key, '')
        return val.strip() if isinstance(val, str) else ''

    payload: dict[str, Any] = {
        'target_scope': target_scope or _str('target_scope'),
        'target_id': target_id or _str('target_id'),
        'page': data.get('page', '').strip() if isinstance(data.get('page'), str) else data.get('page'),
        'witness_identity': (
            data.get('witness_identity', '').strip()
            if isinstance(data.get('witness_identity'), str)
            else data.get('witness_identity')
        ),
        'witness_kind': _str('witness_kind') or 'other',
        'edition_evidence': (
            data.get('edition_evidence', '').strip()
            if isinstance(data.get('edition_evidence'), str)
            else data.get('edition_evidence')
        ),
        'same_edition': same_edition,
        'checked_by': (
            data.get('checked_by', '').strip()
            if isinstance(data.get('checked_by'), str)
            else data.get('checked_by')
        ),
    }
    for optional in ('witness_url', 'witness_edition', 'witness_year', 'witness_isbn', 'checked_at', 'notes', 'request_id'):
        raw = data.get(optional)
        if isinstance(raw, str) and raw.strip():
            payload[optional] = raw.strip()
        elif isinstance(raw, int) and not isinstance(raw, bool) and optional == 'witness_year':
            payload[optional] = raw
    return payload


def public_witness_summary(witness: dict[str, Any]) -> dict[str, Any]:
    """Return the public citation-facing metadata for an active page witness."""
    summary: dict[str, Any] = {
        'witness_id': witness['id'],
        'witness_identity': witness['witness_identity'],
        'witness_kind': witness.get('witness_kind', 'other'),
        'edition_evidence': witness['edition_evidence'],
        'checked_by': witness['checked_by'],
        'checked_at': witness['checked_at'],
        'same_edition': True,
        'page': witness['page'],
    }
    for optional in ('witness_edition', 'witness_year', 'witness_isbn', 'witness_url', 'notes', 'target_scope', 'target_id'):
        if witness.get(optional):
            summary[optional] = witness[optional]
    return summary
