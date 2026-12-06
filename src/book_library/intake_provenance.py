"""Safe provenance audit and backfill for existing library holdings.

Reports works missing a Bookshare ID or printed-page markers and attaches
verified Bookshare (or other provider) provenance without duplicating intake
jobs, mutating original files, or starting paid processing.
"""
from __future__ import annotations

from collections.abc import Collection
import copy
import json
from pathlib import Path
import re
from typing import Any

from . import block_records
from .ai_permissions import (
    _MISSING,
    _assert_not_symlink,
    _is_safe_id,
    _iter_json_dir,
    _read_json_nofollow,
    _read_store,
    _require_safe_id,
    carry_provenance_work_permission,
    permission_write_guard,
)
from .intake_registration import (
    acquisition_priority,
    extract_bookshare_id_from_url,
    is_bookshare_url,
    validate_bookshare_provider_id,
    validate_source_url,
)
from .storage import atomic_json, now, stable, writer

_PROVIDER_RE = re.compile(r'^[a-z][a-z0-9_-]{0,79}$')


class ProvenanceConflictError(ValueError):
    """Raised when attaching provenance would overwrite a different recorded provider_id."""


def _read_canonical_acquisitions(lib) -> tuple[dict[str, dict[str, Any]], list[dict[str, str]]]:
    """Read .library/acquisitions/*.json using O_NOFOLLOW | O_NONBLOCK and S_ISREG."""
    acquisitions_dir = Path(lib.state) / 'acquisitions'
    records: dict[str, dict[str, Any]] = {}
    errors: list[dict[str, str]] = []
    for path in _iter_json_dir(acquisitions_dir, label='Acquisitions directory'):
        try:
            rec = _read_json_nofollow(path, _MISSING, label='Acquisition record')
        except (OSError, ValueError) as exc:
            errors.append({'file': path.name, 'error': str(exc)})
            continue
        if rec is _MISSING or not isinstance(rec, dict) or not _is_safe_id(rec.get('id')):
            errors.append({'file': path.name, 'error': 'Invalid acquisition record structure.'})
            continue
        if rec.get('superseded_by'):
            continue
        records[rec['id']] = rec
    return records, errors


def _work_acquisitions(
    work_id: str,
    cat: dict[str, Any],
    canonical_records: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    matched: dict[str, dict[str, Any]] = {}
    for aid, acq in (cat.get('acquisitions') or {}).items():
        if isinstance(acq, dict) and acq.get('work_id') == work_id:
            canonical = canonical_records.get(aid)
            if isinstance(canonical, dict):
                merged = {
                    **copy.deepcopy(acq),
                    'source_label': canonical.get('source_label') or acq.get('record', {}).get('source_label'),
                    'provenance': canonical.get('provenance') or acq.get('provenance') or {},
                    'metadata': canonical.get('metadata') or acq.get('record') or {},
                    '_intake_acquisition_id': aid,
                }
                matched[aid] = merged
            else:
                matched[aid] = copy.deepcopy(acq)
    for aid, rec in canonical_records.items():
        if aid in matched:
            continue
        existing_wids = rec.get('existing_work_ids')
        if isinstance(existing_wids, list) and work_id in existing_wids:
            matched[aid] = {**copy.deepcopy(rec), '_intake_acquisition_id': aid}
    return sorted(matched.values(), key=acquisition_priority)


def _block_has_printed_page_marker(block: dict[str, Any], file_formats: dict[str, str]) -> bool:
    loc = block.get('locator') or {}
    if not isinstance(loc, dict):
        loc = {}
    fmt = file_formats.get(str(block.get('file_id') or '')) or Path(str(block.get('path') or '')).suffix.lower().lstrip('.')
    if fmt == 'epub':
        raw_page = str(loc.get('page') or '').strip()
        if raw_page and not block_records.FORBIDDEN_PAGE_LABEL_RE.search(raw_page):
            return True
    elif fmt == 'pdf':
        ev = loc.get('printed_page_evidence')
        if isinstance(ev, dict):
            label = str(ev.get('label') or '').strip()
            if label and not block_records.FORBIDDEN_PAGE_LABEL_RE.search(label):
                return True
    if block.get('kind') == 'pagebreak' and block.get('printed_page') is True:
        return True
    return False


def _printed_page_status_by_work(
    lib,
    cat: dict[str, Any],
    *,
    work_ids: Collection[str] | None = None,
) -> tuple[dict[str, bool], set[str]]:
    has_markers: dict[str, bool] = {}
    indexed_works: set[str] = set()
    if not lib._active():
        return has_markers, indexed_works
    file_formats = {
        fid: Path(str(f.get('path') or '')).suffix.lower().lstrip('.')
        for fid, f in (cat.get('files') or {}).items()
        if isinstance(f, dict)
    }
    target_filter = set(work_ids) if work_ids is not None else None
    with lib._db() as db:
        if getattr(db, 'is_sharded', False):
            indexed_works = set(db.work_order)
        else:
            indexed_works = {row[0] for row in db.execute('SELECT id FROM works')}
        scan_works = sorted(indexed_works & target_filter) if target_filter is not None else sorted(indexed_works)
        for work_id in scan_works:
            found = False
            for block in block_records.iter_blocks_for_work(db, work_id):
                if _block_has_printed_page_marker(block, file_formats):
                    found = True
                    break
            has_markers[work_id] = found
    return has_markers, indexed_works


def audit_intake_provenance(lib, *, missing_only: bool = False) -> dict[str, Any]:
    """Report works missing bookshare_id or printed-page markers without mutating files or running paid AI."""
    if type(missing_only) is not bool:
        raise ValueError('missing_only must be true or false.')
    cat = lib._catalog()
    works_map = cat.get('works') or {}
    files_map = cat.get('files') or {}
    canonical_records, record_errors = _read_canonical_acquisitions(lib)
    markers_by_work, indexed_works = _printed_page_status_by_work(lib, cat)

    entries: list[dict[str, Any]] = []
    missing_bookshare_count = 0
    missing_page_markers_count = 0
    missing_either_count = 0
    with_bookshare_count = 0
    with_page_markers_count = 0

    for work_id, work in sorted(works_map.items(), key=lambda item: (str(item[1].get('title', '')).casefold(), item[0])):
        meta = work.get('metadata') if isinstance(work.get('metadata'), dict) else {}
        acqs = _work_acquisitions(work_id, cat, canonical_records)
        winning = acqs[-1] if acqs else None
        provider = (
            (winning.get('provider') if winning else None)
            or meta.get('acquisition_provider')
            or ('bookshare' if meta.get('bookshare_id') is not None else 'local')
        )
        raw_pid = (
            winning.get('provider_id')
            if winning and winning.get('provider_id') is not None
            else meta.get('bookshare_id')
        )
        provider_id = str(raw_pid).strip() if raw_pid is not None and not isinstance(raw_pid, bool) and str(raw_pid).strip() else None
        bookshare_id = (
            str(meta.get('bookshare_id')).strip()
            if meta.get('bookshare_id') is not None and str(meta.get('bookshare_id')).strip()
            else (provider_id if provider == 'bookshare' else None)
        )
        source_url = (
            meta.get('source_url')
            or (winning.get('metadata', {}).get('source_url') if winning and isinstance(winning.get('metadata'), dict) else None)
            or (winning.get('record', {}).get('source_url') if winning and isinstance(winning.get('record'), dict) else None)
        )
        source_label = (
            (winning.get('source_label') if winning else None)
            or meta.get('acquisition_source_label')
            or ('Bookshare accessible export' if provider == 'bookshare' else 'Local copy')
        )
        work_files = sorted(
            [f for f in files_map.values() if isinstance(f, dict) and f.get('work_id') == work_id],
            key=lambda f: (f.get('sequence', 0), str(f.get('path') or '')),
        )
        formats = list(dict.fromkeys(
            Path(str(f.get('path') or '')).suffix.lower().lstrip('.')
            for f in work_files
            if f.get('path')
        ))
        is_indexed = work_id in indexed_works
        has_pages = bool(markers_by_work.get(work_id, False))
        missing_bookshare = not bool(bookshare_id)
        missing_pages = not has_pages
        if missing_bookshare:
            missing_bookshare_count += 1
        else:
            with_bookshare_count += 1
        if missing_pages:
            missing_page_markers_count += 1
        else:
            with_page_markers_count += 1
        if missing_bookshare or missing_pages:
            missing_either_count += 1
        if missing_only and not (missing_bookshare or missing_pages):
            continue
        entries.append({
            'work_id': work_id,
            'title': work.get('title', ''),
            'author': work.get('author', ''),
            'folder': work.get('folder', ''),
            'formats': formats,
            'provider': provider,
            'provider_id': provider_id,
            'bookshare_id': bookshare_id,
            'source_url': source_url,
            'source_label': source_label,
            'acquisition_id': winning.get('id') if winning else None,
            'indexed': is_indexed,
            'has_printed_page_markers': has_pages,
            'missing_bookshare_id': missing_bookshare,
            'missing_printed_page_markers': missing_pages,
        })

    return {
        'works': entries,
        'summary': {
            'total_works': len(works_map),
            'returned_works': len(entries),
            'with_bookshare_id_count': with_bookshare_count,
            'missing_bookshare_id_count': missing_bookshare_count,
            'with_printed_page_markers_count': with_page_markers_count,
            'missing_printed_page_markers_count': missing_page_markers_count,
            'missing_either_count': missing_either_count,
            'indexed_works_count': len(indexed_works),
        },
        **({'acquisition_read_errors': record_errors} if record_errors else {}),
    }


def _validate_provenance_inputs(
    work_id: str,
    *,
    provider: str,
    provider_id: Any,
    source_url: str | None,
    source_label: str | None,
) -> tuple[str, str, str | None, str | None, str]:
    _require_safe_id(work_id, 'book identifier')
    if not isinstance(provider, str) or not _PROVIDER_RE.fullmatch(provider.strip()):
        raise ValueError('Use a short provider name such as bookshare, local, or publisher.')
    clean_provider = provider.strip()
    clean_url = validate_source_url(source_url) if isinstance(source_url, str) and source_url.strip() else None
    if source_url is not None and not isinstance(source_url, str):
        raise ValueError('Source URL must be text.')
    if clean_provider == 'bookshare':
        clean_pid = validate_bookshare_provider_id(provider_id, source_urls=(clean_url,))
    else:
        if provider_id is None or isinstance(provider_id, bool) or not isinstance(provider_id, (str, int)):
            raise ValueError('Provide a valid provider_id for this provenance update.')
        clean_pid = str(provider_id).strip()
        if not clean_pid or len(clean_pid) > 256 or any(ord(c) < 32 or ord(c) == 127 for c in clean_pid):
            raise ValueError('The provider record identifier is not valid.')
    if source_label is not None:
        if not isinstance(source_label, str):
            raise ValueError('Source label must be plain text.')
        clean_label = source_label.strip()
        if len(clean_label) > 160 or any(ord(c) < 32 or ord(c) == 127 for c in clean_label):
            raise ValueError('Use a short plain-text source label (at most 160 characters).')
        if not clean_label:
            clean_label = 'Bookshare accessible export' if clean_provider == 'bookshare' else ('Local copy' if clean_provider == 'local' else clean_provider)
    else:
        clean_label = 'Bookshare accessible export' if clean_provider == 'bookshare' else ('Local copy' if clean_provider == 'local' else clean_provider)
    return work_id, clean_provider, clean_pid, clean_url, clean_label


def set_work_provenance(
    lib,
    work_id: str,
    *,
    provider: str = 'bookshare',
    provider_id: Any = None,
    source_url: str | None = None,
    source_label: str | None = None,
    replace: bool = False,
) -> dict[str, Any]:
    """Attach verified provider provenance to an existing work without duplicating intake jobs or running paid AI."""
    if type(replace) is not bool:
        raise ValueError('replace must be true or false.')
    work_id, clean_provider, clean_pid, clean_url, clean_label = _validate_provenance_inputs(
        work_id,
        provider=provider,
        provider_id=provider_id,
        source_url=source_url,
        source_label=source_label,
    )
    pre_cat = lib._catalog()
    if work_id not in (pre_cat.get('works') or {}):
        raise LookupError('Unknown book identifier.')

    from .disk_guard import check_build_space

    exact_updated = False
    with permission_write_guard(lib.state, [work_id]):
        with writer(lib.state):
            cat = lib._catalog()
            works_map = cat.get('works') or {}
            if work_id not in works_map:
                raise LookupError('Unknown book identifier.')
            work = works_map[work_id]
            files_map = cat.get('files') or {}
            work_files = sorted(
                [f for f in files_map.values() if isinstance(f, dict) and f.get('work_id') == work_id],
                key=lambda f: (f.get('sequence', 0), str(f.get('path') or '')),
            )
            if not work_files:
                raise ValueError('Cannot attach provenance to a book without cataloged source files.')

            acquisitions_dir = Path(lib.state) / 'acquisitions'
            _assert_not_symlink(Path(lib.state), 'Library state directory', require_dir=True)
            _assert_not_symlink(acquisitions_dir, 'Acquisitions directory', require_dir=True)
            canonical_records, _ = _read_canonical_acquisitions(lib)
            existing_acqs = _work_acquisitions(work_id, cat, canonical_records)

            meta = work.setdefault('metadata', {})
            existing_bid = meta.get('bookshare_id')
            if existing_bid is not None and str(existing_bid).strip():
                if (clean_provider != 'bookshare' or str(existing_bid).strip() != clean_pid) and not replace:
                    raise ProvenanceConflictError(
                        f'Book {work_id} already records bookshare_id={str(existing_bid).strip()}. '
                        'Pass --replace to overwrite existing provenance.'
                    )
            for acq in existing_acqs:
                acq_prov = acq.get('provider') or 'local'
                acq_pid = acq.get('provider_id')
                if acq_pid is not None and str(acq_pid).strip():
                    if (acq_prov, str(acq_pid).strip()) != (clean_provider, clean_pid) and not replace:
                        raise ProvenanceConflictError(
                            f'Book {work_id} already records {acq_prov} provider_id={str(acq_pid).strip()}. '
                            'Pass --replace to overwrite existing provenance.'
                        )

            folder = work.get('folder') or str(Path(work_files[0]['path']).parent)
            file_entries = []
            for order, file_rec in enumerate(work_files):
                fpath = Path(file_rec['path'])
                sha = file_rec.get('sha256') or ''
                size = file_rec.get('size', file_rec.get('bytes', 0))
                mtime_ns = file_rec.get('mtime_ns', 0)
                file_entries.append({
                    'path': str(fpath),
                    'name': fpath.name,
                    'format': fpath.suffix[1:].lower(),
                    'sha256': sha,
                    'bytes': size,
                    'mtime_ns': mtime_ns,
                    'sequence': file_rec.get('sequence', order),
                })

            identity = stable('source', folder, *[entry['sha256'] or entry['path'] for entry in file_entries])
            record_id = stable('acquisition', identity, clean_provider, clean_pid or '')
            record_path = acquisitions_dir / (record_id + '.json')
            _assert_not_symlink(record_path, 'Acquisition record', require_regular=True)

            prior_canonical = canonical_records.get(record_id)
            if prior_canonical is None and existing_acqs:
                for cand in reversed(existing_acqs):
                    if cand.get('id') in canonical_records:
                        prior_canonical = canonical_records[cand['id']]
                        break

            def _file_sig_list(items: list[dict[str, Any]]) -> list[tuple[str, str]]:
                return [
                    (str(Path(str(item.get('path') or '')).expanduser().resolve()), str(item.get('sha256') or ''))
                    for item in items
                    if isinstance(item, dict) and item.get('path')
                ]

            target_sigs = _file_sig_list(file_entries)
            evidence_canonical = None
            for cand_rec in ([prior_canonical] if isinstance(prior_canonical, dict) else []) + [
                canonical_records[a['id']]
                for a in reversed(existing_acqs)
                if isinstance(a, dict) and a.get('id') in canonical_records
            ]:
                if isinstance(cand_rec, dict) and isinstance(cand_rec.get('files'), list) and _file_sig_list(cand_rec['files']) == target_sigs:
                    evidence_canonical = cand_rec
                    break

            preserved_files = copy.deepcopy(evidence_canonical['files']) if evidence_canonical is not None else file_entries
            preserved_requested_files = (
                copy.deepcopy(evidence_canonical['requested_files'])
                if evidence_canonical is not None and isinstance(evidence_canonical.get('requested_files'), list)
                else copy.deepcopy(preserved_files)
            )
            if evidence_canonical is not None and isinstance(evidence_canonical.get('validation'), dict):
                preserved_validation = copy.deepcopy(evidence_canonical['validation'])
                preserved_validation['files_hashed'] = True
            else:
                preserved_validation = {'files_hashed': True, 'retained_source_checked': False}

            work_file_paths = {
                str(Path(str(item.get('path') or '')).expanduser().resolve())
                for item in work_files
                if isinstance(item, dict) and item.get('path')
            }
            replaces_acq_ids: list[str] = []
            seen_replaces: set[str] = set()
            for cand_id in [
                *(
                    list(prior_canonical.get('replaces_acquisition_ids') or [])
                    if isinstance(prior_canonical, dict)
                    else []
                ),
                *[
                    a.get('id') or a.get('_intake_acquisition_id')
                    for a in existing_acqs
                    if isinstance(a, dict)
                ],
                *[
                    old_aid
                    for old_aid, old_rec in canonical_records.items()
                    if (
                        (isinstance(old_rec.get('existing_work_ids'), list) and work_id in old_rec['existing_work_ids'])
                        or (cat.get('acquisitions') or {}).get(old_aid, {}).get('work_id') == work_id
                        or (
                            bool(work_file_paths)
                            and {
                                str(Path(str(item.get('path') or '')).expanduser().resolve())
                                for item in (old_rec.get('files') or [])
                                if isinstance(item, dict) and item.get('path')
                            } == work_file_paths
                        )
                    )
                ],
            ]:
                if isinstance(cand_id, str) and cand_id and cand_id != record_id and cand_id not in seen_replaces:
                    seen_replaces.add(cand_id)
                    replaces_acq_ids.append(cand_id)

            prior_prov_name = (
                prior_canonical.get('provider')
                if isinstance(prior_canonical, dict) and prior_canonical.get('provider')
                else meta.get('acquisition_provider')
            )
            prior_pid_raw = (
                prior_canonical.get('provider_id')
                if isinstance(prior_canonical, dict) and prior_canonical.get('provider_id') is not None
                else meta.get('bookshare_id')
            )
            prior_pid_norm = str(prior_pid_raw).strip() if prior_pid_raw is not None and not isinstance(prior_pid_raw, bool) and str(prior_pid_raw).strip() else None
            same_provenance_identity = (prior_prov_name == clean_provider and prior_pid_norm == clean_pid)

            base_metadata = copy.deepcopy(prior_canonical.get('metadata')) if isinstance(prior_canonical, dict) and isinstance(prior_canonical.get('metadata'), dict) else {}
            if not base_metadata.get('title'):
                base_metadata['title'] = work.get('title') or Path(file_entries[0]['path']).stem
            for key in ('authors', 'editors', 'translators', 'publisher', 'publication_year', 'edition', 'volume', 'volume_title', 'isbn', 'format'):
                if key not in base_metadata and key in meta and meta[key] is not None:
                    base_metadata[key] = copy.deepcopy(meta[key])
            if clean_url is not None:
                base_metadata['source_url'] = clean_url
            else:
                cand_url = base_metadata.get('source_url') or meta.get('source_url')
                keep_prior_url = False
                if isinstance(cand_url, str) and cand_url.strip() and same_provenance_identity:
                    if clean_provider == 'bookshare':
                        try:
                            validate_bookshare_provider_id(clean_pid, source_urls=(cand_url,))
                            keep_prior_url = True
                        except ValueError:
                            keep_prior_url = False
                    elif not is_bookshare_url(cand_url):
                        keep_prior_url = True
                if keep_prior_url:
                    base_metadata['source_url'] = cand_url
                else:
                    base_metadata.pop('source_url', None)

            existing_record = _read_json_nofollow(record_path, _MISSING, label='Acquisition record')
            effective_source_url = base_metadata.get('source_url')
            if clean_provider == 'bookshare' and effective_source_url:
                validate_bookshare_provider_id(clean_pid, source_urls=(effective_source_url,))

            already_matches = (
                isinstance(existing_record, dict)
                and existing_record.get('provider') == clean_provider
                and existing_record.get('provider_id') == clean_pid
                and existing_record.get('source_label') == clean_label
                and existing_record.get('metadata', {}).get('source_url') == effective_source_url
                and record_id in (cat.get('acquisitions') or {})
                and cat['acquisitions'][record_id].get('work_id') == work_id
                and cat['acquisitions'][record_id].get('provider') == clean_provider
                and cat['acquisitions'][record_id].get('provider_id') == clean_pid
                and meta.get('acquisition_provider') == clean_provider
                and meta.get('acquisition_source_label') == clean_label
                and (clean_provider != 'bookshare' or meta.get('bookshare_id') == clean_pid)
                and meta.get('source_url') == effective_source_url
                and all(f.get('acquisition_id') == record_id for f in work_files)
            )
            active_meta = lib._active()
            work_is_indexed = False
            index_stale = False
            if active_meta:
                with lib._db() as db:
                    row = db.execute('SELECT data FROM works WHERE id=?', (work_id,)).fetchone()
                    work_is_indexed = row is not None
                    if row is not None:
                        try:
                            indexed_data = json.loads(row['data'])
                            indexed_meta = indexed_data.get('metadata', {}) if isinstance(indexed_data, dict) else {}
                        except (TypeError, ValueError):
                            indexed_meta = {}
                        index_stale = (
                            indexed_meta.get('acquisition_provider') != clean_provider
                            or indexed_meta.get('acquisition_source_label') != clean_label
                            or (clean_provider == 'bookshare' and indexed_meta.get('bookshare_id') != clean_pid)
                            or (clean_provider != 'bookshare' and indexed_meta.get('bookshare_id') is not None)
                            or indexed_meta.get('source_url') != effective_source_url
                        )

            if already_matches and not index_stale:
                return {
                    'work_id': work_id,
                    'title': work.get('title', ''),
                    'provider': clean_provider,
                    'provider_id': clean_pid,
                    'bookshare_id': clean_pid if clean_provider == 'bookshare' else meta.get('bookshare_id'),
                    'source_label': clean_label,
                    'source_url': effective_source_url,
                    'acquisition_id': record_id,
                    'changed': False,
                    'exact_index_updated': False,
                }

            # Check exact index disk space BEFORE mutating catalog/acquisitions whenever an active index
            # already contains this work and will receive a single-work shard metadata refresh.
            if work_is_indexed:
                check_build_space(lib, 'exact')

            if already_matches and index_stale:
                lib._refresh_work_exact_metadata_locked(cat, work_id, checked_exact=True)
                return {
                    'work_id': work_id,
                    'title': work.get('title', ''),
                    'provider': clean_provider,
                    'provider_id': clean_pid,
                    'bookshare_id': clean_pid if clean_provider == 'bookshare' else meta.get('bookshare_id'),
                    'source_label': clean_label,
                    'source_url': effective_source_url,
                    'acquisition_id': record_id,
                    'changed': True,
                    'exact_index_updated': True,
                }

            prior_prov = (
                copy.deepcopy(prior_canonical.get('provenance'))
                if isinstance(prior_canonical, dict) and isinstance(prior_canonical.get('provenance'), dict)
                else {}
            )
            prior_evidence = (
                copy.deepcopy(prior_canonical.get('inspection_evidence'))
                if isinstance(prior_canonical, dict) and isinstance(prior_canonical.get('inspection_evidence'), list)
                else []
            )
            prior_discrepancies = (
                copy.deepcopy(prior_canonical.get('discrepancies'))
                if isinstance(prior_canonical, dict) and isinstance(prior_canonical.get('discrepancies'), list)
                else []
            )
            supplied_meta = (
                copy.deepcopy(prior_canonical.get('supplied_metadata'))
                if isinstance(prior_canonical, dict) and isinstance(prior_canonical.get('supplied_metadata'), dict)
                else copy.deepcopy(base_metadata)
            )
            if clean_url is not None:
                supplied_meta['source_url'] = clean_url
            elif effective_source_url is not None:
                supplied_meta['source_url'] = effective_source_url
            else:
                supplied_meta.pop('source_url', None)

            timestamp = now()
            created_at = (
                existing_record.get('created_at')
                if isinstance(existing_record, dict) and isinstance(existing_record.get('created_at'), str)
                else timestamp
            )
            canonical_record = {
                'schema_version': 1,
                'id': record_id,
                'identity': identity,
                'path': folder,
                'folder': folder,
                'provider': clean_provider,
                'provider_id': clean_pid,
                'source_label': clean_label,
                'metadata': base_metadata,
                'supplied_metadata': supplied_meta,
                'files': preserved_files,
                'requested_files': preserved_requested_files,
                'provenance': prior_prov,
                'inspection_evidence': prior_evidence,
                'discrepancies': prior_discrepancies,
                'validation': preserved_validation,
                'existing_work_ids': [work_id],
                'duplicate_candidates': [],
                'created_at': created_at,
                'updated_at': timestamp,
                **({'replaces_acquisition_ids': sorted(replaces_acq_ids)} if replaces_acq_ids else {}),
            }
            if isinstance(prior_canonical, dict) and 'ai_processing_permission' in prior_canonical:
                canonical_record['ai_processing_permission'] = copy.deepcopy(prior_canonical['ai_processing_permission'])

            # Write canonical acquisition record (atomic_json uses 0o600 mkstemp + os.replace + fsync_dir).
            atomic_json(record_path, canonical_record)

            if replace:
                # Mark superseded canonical acquisitions for this work and record superseded legacy
                # .catalog keys in .library/superseded-acquisitions.json so sync() stays deterministic.
                sup_path = Path(lib.state) / 'superseded-acquisitions.json'
                sup_raw = _read_json_nofollow(sup_path, _MISSING, label='Superseded acquisitions')
                if sup_raw is _MISSING:
                    sup_doc: dict[str, Any] = {'schema_version': 1, 'legacy_keys': []}
                elif isinstance(sup_raw, dict):
                    sup_doc = copy.deepcopy(sup_raw)
                else:
                    raise ValueError('Superseded acquisitions record must be a JSON object.')
                legacy_keys = [
                    [str(item[0]), str(item[1]), str(item[2])]
                    for item in sup_doc.get('legacy_keys', [])
                    if isinstance(item, (list, tuple)) and len(item) == 3
                ]
                seen_legacy = {tuple(item) for item in legacy_keys}
                norm_folder = str(Path(folder).expanduser().resolve())
                for old_aid, old_entry in (cat.get('acquisitions') or {}).items():
                    if old_aid == record_id or not isinstance(old_entry, dict) or old_entry.get('work_id') != work_id:
                        continue
                    if old_aid not in canonical_records:
                        old_prov = str(old_entry.get('provider') or 'local').strip() or 'local'
                        raw_old_pid = old_entry.get('provider_id')
                        old_pid = str(raw_old_pid).strip() if raw_old_pid is not None and not isinstance(raw_old_pid, bool) else ''
                        tup = (norm_folder, old_prov, old_pid)
                        if tup not in seen_legacy:
                            seen_legacy.add(tup)
                            legacy_keys.append(list(tup))
                if legacy_keys:
                    sup_doc['legacy_keys'] = legacy_keys
                    sup_doc['updated_at'] = timestamp
                    atomic_json(sup_path, sup_doc)

                for old_aid, old_rec in list(canonical_records.items()):
                    if old_aid == record_id:
                        continue
                    old_cat_entry = (cat.get('acquisitions') or {}).get(old_aid)
                    old_existing_wids = old_rec.get('existing_work_ids')
                    old_rec_paths = {
                        str(Path(str(item.get('path') or '')).expanduser().resolve())
                        for item in (old_rec.get('files') or [])
                        if isinstance(item, dict) and item.get('path')
                    }
                    belongs_to_work = (
                        (isinstance(old_cat_entry, dict) and old_cat_entry.get('work_id') == work_id)
                        or (isinstance(old_existing_wids, list) and work_id in old_existing_wids)
                        or (old_aid in seen_replaces)
                        or (bool(work_file_paths) and old_rec_paths == work_file_paths)
                    )
                    if belongs_to_work:
                        old_path = acquisitions_dir / f'{old_aid}.json'
                        _assert_not_symlink(old_path, 'Acquisition record', require_regular=True)
                        updated_old = copy.deepcopy(old_rec)
                        updated_old['superseded_by'] = record_id
                        updated_old['updated_at'] = timestamp
                        atomic_json(old_path, updated_old)

            # Update catalog acquisition & work metadata deterministically.
            cat_record_payload = {
                **copy.deepcopy(base_metadata),
                'folder': folder,
                'files': copy.deepcopy(preserved_files),
                'acquisition_provider': clean_provider,
                'acquisition_source_label': clean_label,
                'acquisition_context': {
                    'inspection_evidence': prior_evidence,
                    'discrepancies': prior_discrepancies,
                },
                **({'bookshare_id': clean_pid} if clean_provider == 'bookshare' else {}),
            }
            text_ready = all(f.get('available') and f.get('state') == 'ready' for f in work_files)
            cat_acq = {
                'id': record_id,
                'work_id': work_id,
                'edition_id': work.get('edition_id'),
                'provider': clean_provider,
                'provider_id': clean_pid,
                'record': cat_record_payload,
                'stage': 'text_ready' if text_ready else 'downloaded',
                'created_at': created_at,
                **({'provenance': prior_prov} if prior_prov else {}),
            }
            cat_acqs = cat.setdefault('acquisitions', {})
            if replace:
                for old_aid in [
                    aid
                    for aid, entry in cat_acqs.items()
                    if aid != record_id and isinstance(entry, dict) and entry.get('work_id') == work_id
                ]:
                    cat_acqs.pop(old_aid, None)
            cat_acqs[record_id] = cat_acq
            meta['acquisition_provider'] = clean_provider
            meta['acquisition_source_label'] = clean_label
            if clean_provider == 'bookshare':
                meta['bookshare_id'] = clean_pid
            elif replace:
                meta.pop('bookshare_id', None)
            if effective_source_url is not None:
                meta['source_url'] = effective_source_url
            else:
                meta.pop('source_url', None)
            for file_rec in work_files:
                file_rec['acquisition_id'] = record_id
            cat['updated_at'] = timestamp

            perm_store = _read_store(lib.state)
            acqs_by_work = {work_id: [a for a in cat['acquisitions'].values() if a.get('work_id') == work_id]}
            carry_provenance_work_permission(
                lib,
                record_id,
                work_id,
                acquisition_record=cat_acq,
                catalog=cat,
                acquisitions_by_work=acqs_by_work,
                store=perm_store,
                replaced_acquisition_ids=replaces_acq_ids,
            )
            atomic_json(lib.state / 'catalog.json', cat)

            if work_is_indexed:
                lib._refresh_work_exact_metadata_locked(cat, work_id, checked_exact=True)
                exact_updated = True

    return {
        'work_id': work_id,
        'title': work.get('title', ''),
        'provider': clean_provider,
        'provider_id': clean_pid,
        'bookshare_id': clean_pid if clean_provider == 'bookshare' else meta.get('bookshare_id'),
        'source_label': clean_label,
        'source_url': effective_source_url,
        'acquisition_id': record_id,
        'changed': True,
        'exact_index_updated': exact_updated,
    }
