"""Exact source selections and citations whose extent is independent of chunks.

Selections are durable source coordinates, never a quotation-string search.
The citation adapter reuses the established Chicago renderer with an isolated
context containing only the selected source blocks. In particular, citing a
unit does not borrow the first search passage's corrections or page locator.
"""
from __future__ import annotations

import contextlib
import copy
import hashlib
import json
import re
import sqlite3
from pathlib import Path

from . import block_records, citations
from .ai_policy import reject_json_constant, validate_json_depth
from .local_server import local_base_url
from .storage import append_jsonl, digest, jsonl, now, open_sqlite, stable, uid, writer

MAX_SELECTION_BLOCKS = 2000
MAX_SELECTION_CHARS = 200000


class _SelectionResolutionError(ValueError):
    """Selection validation failure carrying a machine-readable unresolved reason."""

    def __init__(self, message: str, *, reason: str) -> None:
        super().__init__(message)
        self.reason = reason


def _hash(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def _receipt_id(selection_id: str, quotation_sha256: str) -> str:
    return stable('receipt', selection_id, quotation_sha256)


def _record_quotation_sha256(record: dict) -> str:
    existing = record.get('quotation_sha256')
    if isinstance(existing, str) and existing.strip():
        return existing.strip()
    quotation = record.get('quotation')
    if isinstance(quotation, str):
        return _hash(quotation)
    return ''


def _record_receipt_id(record: dict) -> str:
    existing = record.get('receipt_id')
    if isinstance(existing, str) and existing.strip():
        return existing.strip()
    sel_id = record.get('id')
    sha = _record_quotation_sha256(record)
    if isinstance(sel_id, str) and sel_id.strip() and sha:
        return _receipt_id(sel_id.strip(), sha)
    return ''


def _clean_locator(raw_locator):
    if not isinstance(raw_locator, dict):
        return None
    cleaned = {}
    for key in ('type', 'value', 'display', 'verified', 'origin', 'evidence', 'status', 'partial_coverage'):
        if key in raw_locator:
            cleaned[key] = copy.deepcopy(raw_locator[key])
    for list_key in ('source_labels', 'pdf_pages'):
        if isinstance(raw_locator.get(list_key), list):
            cleaned[list_key] = copy.deepcopy(raw_locator[list_key])
    return cleaned or None


def _merge_warnings(*warning_lists) -> list[str]:
    return list(dict.fromkeys(
        str(w) for wl in warning_lists for w in (wl or []) if isinstance(w, str) and w.strip()
    ))


def _safe_selection_citation(lib, saved: dict) -> tuple[dict | None, list[str]]:
    """Format selection citation without letting locator-formatter errors break selection retrieval."""
    try:
        return _cite_selection_data(lib, saved), []
    except _SelectionResolutionError:
        raise
    except ValueError as exc:
        return None, [f'Citation locator could not be formatted for this selection: {exc}']


def _extract_receipt_citation_fields(citation: dict | None) -> dict:
    if not isinstance(citation, dict):
        return {
            'attribution': '',
            'metadata_scope': 'section',
            'citation_locator': None,
            'component_locators': [],
            'locator_warnings': [],
        }
    metadata_scope = str(citation.get('metadata_scope') or 'section')
    component_locators = []
    if metadata_scope == 'mixed' and isinstance(citation.get('component_citations'), list):
        for comp in citation['component_citations']:
            if not isinstance(comp, dict):
                continue
            comp_loc = _clean_locator(comp.get('locator'))
            component_locators.append({
                'metadata_scope': str(comp.get('metadata_scope') or 'section'),
                'text_type': str(comp.get('text_type') or 'prose'),
                'attribution': str(comp.get('attribution') or ''),
                'locator': comp_loc,
                'locator_verified': bool(comp_loc and comp_loc.get('verified') is True),
                'source_ranges': copy.deepcopy(comp.get('source_ranges') or []),
            })
    raw_warnings = citation.get('warnings') or []
    locator_warnings = list(dict.fromkeys(
        str(w) for w in raw_warnings if isinstance(w, str) and w.strip()
    ))[:20]
    return {
        'attribution': str(citation.get('attribution') or ''),
        'metadata_scope': metadata_scope,
        'citation_locator': _clean_locator(citation.get('locator')),
        'component_locators': component_locators,
        'locator_warnings': locator_warnings,
    }


def _build_quotation_receipt(
    record: dict,
    *,
    citation: dict | None = None,
    resolved: bool = True,
    unresolved_reason: str | None = None,
    diagnostics: dict | None = None,
) -> dict:
    quotation_sha256 = _record_quotation_sha256(record)
    receipt_id = _record_receipt_id(record)
    quotation = record.get('quotation') if isinstance(record.get('quotation'), str) else ''
    ranges = copy.deepcopy(record.get('source_ranges') or [])
    anchors = copy.deepcopy(record.get('source_anchors') or [])
    identity = record.get('source_identity') if isinstance(record.get('source_identity'), dict) else {}
    source_hashes = copy.deepcopy(identity.get('source_hashes') or {})
    if citation is not None:
        meta = _extract_receipt_citation_fields(citation)
    else:
        meta = {
            'attribution': str(record.get('attribution') or ''),
            'metadata_scope': str(record.get('metadata_scope') or 'section'),
            'citation_locator': _clean_locator(record.get('citation_locator')),
            'component_locators': copy.deepcopy(record.get('component_locators') or []),
            'locator_warnings': list(record.get('locator_warnings') or []),
        }
    locator = meta['citation_locator']
    locator_verified = bool(locator and locator.get('verified') is True)
    receipt = {
        'receipt_id': receipt_id,
        'selection_id': record['id'],
        'target_scope': 'selection',
        'status': 'resolved' if resolved else 'unresolved',
        'resolved': bool(resolved),
        'unresolved_reason': None if resolved else unresolved_reason,
        'work_id': record['work_id'],
        'unit_id': record['unit_id'],
        'work_title': record.get('work_title', ''),
        'unit_title': record.get('title', ''),
        'attribution': meta['attribution'],
        'metadata_scope': meta['metadata_scope'],
        'content_fingerprint': {
            'algorithm': 'sha256',
            'quotation_sha256': quotation_sha256,
            'char_count': len(quotation),
            'block_count': len(ranges),
        },
        'source_coordinates': {
            'work_id': record['work_id'],
            'unit_id': record['unit_id'],
            'offset_unit': record.get('offset_unit', 'unicode_code_points'),
            'source_ranges': ranges,
            'source_anchors': anchors,
            'source_hashes': source_hashes,
        },
        'locator': locator,
        'locator_verified': locator_verified,
        'locator_warnings': meta['locator_warnings'],
        'created_at': record.get('created_at', ''),
    }
    if meta['component_locators']:
        receipt['component_locators'] = meta['component_locators']
    if diagnostics is not None:
        receipt['diagnostics'] = copy.deepcopy(diagnostics)
    return receipt


def _find_selection_record(lib, selection_or_receipt_id: str) -> dict | None:
    target = selection_or_receipt_id.strip()
    if not target:
        return None
    for row in jsonl(lib.state / 'selections.jsonl'):
        if not isinstance(row, dict) or not isinstance(row.get('id'), str):
            continue
        if row['id'] == target:
            return row
        if _record_receipt_id(row) == target:
            return row
    return None


def _strict_receipt_json_constant(token: str):
    raise ValueError(f'Quotation receipt contains unsupported JSON constant: {token}')


def _validate_receipt_utf8(value, label: str = 'Quotation receipt'):
    if isinstance(value, str):
        try:
            value.encode('utf-8')
        except UnicodeEncodeError:
            raise ValueError(f'{label} contains invalid Unicode.') from None
    elif isinstance(value, list):
        for item in value:
            _validate_receipt_utf8(item, label)
    elif isinstance(value, dict):
        for k, v in value.items():
            if not isinstance(k, str):
                raise ValueError(f'{label} keys must be strings.')
            _validate_receipt_utf8(k, label)
            _validate_receipt_utf8(v, label)


def _load_unit(lib, unit_id):
    with lib._db() as db:
        row = db.execute('SELECT * FROM reading_units WHERE id=?', (unit_id,)).fetchone()
        if row is None:
            raise _SelectionResolutionError(
                'Reading unit is unavailable; inspect the current book contents.',
                reason='unit_unavailable',
            )
        unit = {**json.loads(row['data']), **{k: row[k] for k in ('id', 'work_id', 'node_id', 'title', 'ordinal')}}
        work_row = db.execute('SELECT data FROM works WHERE id=?', (unit['work_id'],)).fetchone()
        if work_row is None:
            raise _SelectionResolutionError(
                'Source work is unavailable; inspect the current library holdings.',
                reason='unit_unavailable',
            )
        work = json.loads(work_row['data'])
        blocks = []
        for block in block_records.blocks_for_unit(db, unit_id):
            if block.get('is_boilerplate') or block.get('kind') == 'pagebreak' or not block.get('text', '').strip():
                continue
            block['unit_role'] = block['role']
            blocks.append(block)
        sections = {r['id']: json.loads(r['data']) for r in db.execute('SELECT id,data FROM sections WHERE work_id=?', (unit['work_id'],))}
    if not blocks:
        raise _SelectionResolutionError(
            'This reading unit has no selectable source text.',
            reason='unit_unavailable',
        )
    return unit, work, blocks, sections


def _verify_files(lib, work, blocks, expected=None):
    """Check the published generation, live catalog, and actual source bytes."""
    cat = lib._catalog()
    indexed = {f['id']: f for f in work.get('files', [])}
    file_ids = list(dict.fromkeys(b['file_id'] for b in blocks))
    versions = []
    for fid in file_ids:
        file = cat.get('files', {}).get(fid)
        old = indexed.get(fid)
        if not file or not old or not file.get('available') or file.get('state') != 'ready' or file.get('sha256') != old.get('sha256'):
            raise _SelectionResolutionError(
                'Source version is unavailable or changed; synchronize and review the selection.',
                reason='source_changed',
            )
        if expected is not None and expected.get(fid) != file.get('sha256'):
            raise _SelectionResolutionError(
                'The saved selection belongs to a different source version; it has not been reattached.',
                reason='source_changed',
            )
        try:
            unchanged = digest(Path(file['path'])) == file.get('sha256')
        except OSError:
            unchanged = False
        if not unchanged:
            raise _SelectionResolutionError(
                'Source file changed or disappeared; synchronize before using this text.',
                reason='source_changed',
            )
        versions.append({'file_id': fid, 'sha256': file['sha256'], 'path': file['path']})
    return versions


def _ranges(blocks, source_ranges):
    if not isinstance(source_ranges, list) or not 1 <= len(source_ranges) <= MAX_SELECTION_BLOCKS:
        raise _SelectionResolutionError(
            f'Select between 1 and {MAX_SELECTION_BLOCKS} source blocks.',
            reason='coordinates_invalid',
        )
    positions = {b['id']: i for i, b in enumerate(blocks)}
    cleaned = []
    for value in source_ranges:
        if not isinstance(value, dict) or set(value) != {'block_id', 'start', 'end'}:
            raise _SelectionResolutionError(
                'Each selection range needs block_id, start, and end.',
                reason='coordinates_invalid',
            )
        if not isinstance(value['block_id'], str):
            raise _SelectionResolutionError(
                'Selection block IDs must be source identifiers.',
                reason='coordinates_invalid',
            )
        pos = positions.get(value['block_id'])
        start, end = value['start'], value['end']
        if pos is None or type(start) is not int or type(end) is not int:
            raise _SelectionResolutionError(
                'Selection endpoints must be source blocks in this unit with integer character offsets.',
                reason='coordinates_invalid',
            )
        # Native browser selections may be made backwards; range offsets remain
        # ordered within each block, and the outer list can be reversed safely.
        if start > end:
            start, end = end, start
        if not 0 <= start < end <= len(blocks[pos]['text']):
            raise _SelectionResolutionError(
                'Selection character offsets are outside the source text.',
                reason='coordinates_invalid',
            )
        cleaned.append({'block_id': value['block_id'], 'start': start, 'end': end})
    indexes = [positions[r['block_id']] for r in cleaned]
    if len(set(indexes)) != len(indexes):
        raise _SelectionResolutionError(
            'A source block may appear only once in a selection.',
            reason='coordinates_invalid',
        )
    if indexes == sorted(indexes, reverse=True):
        cleaned.reverse(); indexes.reverse()
    if indexes != list(range(indexes[0], indexes[-1] + 1)):
        raise _SelectionResolutionError(
            'Select one contiguous span; source paragraphs between the endpoints cannot be skipped.',
            reason='coordinates_invalid',
        )
    for i, item in enumerate(cleaned):
        text = blocks[positions[item['block_id']]]['text']
        if (i and item['start'] != 0) or (i < len(cleaned) - 1 and item['end'] != len(text)):
            raise _SelectionResolutionError(
                'Only the first and last selected source blocks may be partial.',
                reason='coordinates_invalid',
            )
    if sum(r['end'] - r['start'] for r in cleaned) > MAX_SELECTION_CHARS:
        raise _SelectionResolutionError(
            'The selection is too long; cite the complete reading unit instead.',
            reason='coordinates_invalid',
        )
    chosen = []
    from .pdf_ocr import slice_block_ocr
    for value in cleaned:
        block = copy.deepcopy(blocks[positions[value['block_id']]])
        block['text'] = block['text'][value['start']:value['end']]
        if isinstance(block.get('ocr'), dict):
            block['ocr'] = slice_block_ocr(block['ocr'], value['start'], value['end'])
        chosen.append(block)
    return cleaned, chosen


def _selection_links(lib, unit_id, selection_id):
    base = local_base_url(lib)
    return {'local_unit': base + '/units/' + unit_id,
            'local_selection': base + '/units/' + unit_id + '?selection=' + selection_id,
            'local_preview': base + '/selections/' + selection_id,
            'local_citation': base + '/cite/selection/' + selection_id}


def create_selection(
    lib,
    unit_id,
    source_ranges,
    *,
    project_id=None,
    actor=None,
    producer='reading_room',
):
    """Persist an explicitly selected, validated source extent; no usage event."""
    from . import work_records
    from .work_record import Actor, validate_producer

    if actor is not None:
        Actor.from_dict(actor)
    validate_producer(producer)

    with writer(lib.state):
        from .usage_migration import recover_pending_migrations_if_needed_locked
        recover_pending_migrations_if_needed_locked(lib)
        unit, work, blocks, _ = _load_unit(lib, unit_id)
        ranges, chosen = _ranges(blocks, source_ranges)
        files = _verify_files(lib, work, chosen)
        lookup = {b['id']: b for b in blocks}
        identity = {'work_id': work['id'], 'unit_id': unit_id, 'source_ranges': ranges,
                    'source_hashes': {f['file_id']: f['sha256'] for f in files}}
        selection_id = stable('selection', json.dumps(identity, sort_keys=True, ensure_ascii=False))
        existing = next((r for r in jsonl(lib.state / 'selections.jsonl') if r['id'] == selection_id), None)
        if existing:
            result = selection(lib, selection_id)
            if not result['available']:
                raise ValueError(result['error'])
            recovered = work_records.recover_pending_selection_activity_locked(
                lib,
                project_id,
                selection_id,
                actor=actor,
                existing_operation_id=existing.get('selection_operation_id'),
            )
            if recovered is not None:
                return {**result, 'work_record_entry': recovered}
            project = work_records.preflight_project_activity(
                lib, project_id, actor=actor, producer=producer, _writer_held=True
            )
            if project is not None:
                citation, _ = _safe_selection_citation(lib, result)
                prepared = work_records.prepare_selection_activity(
                    lib,
                    project['id'],
                    result,
                    citation=citation,
                    actor=actor,
                    producer=producer,
                )
                if prepared is not None:
                    entry_id = work_records.selection_activity_entry_id(project['id'], selection_id, actor)
                    work_entry = work_records.record_project_activity(
                        lib,
                        project['id'],
                        **prepared,
                        entry_id=entry_id,
                        _writer_held=True,
                        _idempotent=True,
                    )
                    if work_entry is not None:
                        result = {**result, 'work_record_entry': work_entry}
            return result

        project = work_records.preflight_project_activity(
            lib, project_id, actor=actor, producer=producer, _writer_held=True
        )
        quotation_text = '\n\n'.join(b['text'] for b in chosen)
        quotation_sha256 = _hash(quotation_text)
        receipt_id = _receipt_id(selection_id, quotation_sha256)
        record = {'id': selection_id, 'receipt_id': receipt_id, 'target_scope': 'selection', 'unit_id': unit_id,
                  'work_id': work['id'], 'title': unit['title'], 'work_title': work['title'],
                  'source_ranges': ranges, 'quotation': quotation_text, 'quotation_sha256': quotation_sha256,
                  'source_files': files, 'source_identity': identity,
                  'source_anchors': [{'block_id': r['block_id'], 'locator': lookup[r['block_id']]['locator'],
                                      'text_sha256': _hash(lookup[r['block_id']]['text'])} for r in ranges],
                  'created_at': now(), 'offset_unit': 'unicode_code_points'}
        citation, citation_warnings = _safe_selection_citation(lib, record)
        receipt_meta = _extract_receipt_citation_fields(citation)
        if citation_warnings:
            receipt_meta['locator_warnings'] = _merge_warnings(
                receipt_meta['locator_warnings'], citation_warnings
            )[:20]
        record.update(receipt_meta)
        from .pdf_ocr import summarize_blocks_ocr
        sel_ocr = summarize_blocks_ocr(chosen)
        extra_ocr = {}
        if sel_ocr:
            extra_ocr['ocr'] = sel_ocr
            if sel_ocr['low_confidence']:
                ocr_warnings = []
                if sel_ocr.get('low_confidence_text', bool(sel_ocr.get('low_confidence_block_count'))):
                    min_tc = sel_ocr.get('min_text_confidence', sel_ocr.get('min_confidence'))
                    tsuffix = f' (lowest confidence {int(round(min_tc * 100))}%)' if isinstance(min_tc, (int, float)) and not isinstance(min_tc, bool) else ''
                    ocr_warnings.append(
                        f'This selection includes low-confidence OCR text{tsuffix}; verify exact wording against the original scanned PDF before quoting or citing.'
                    )
                if sel_ocr.get('low_confidence_folio'):
                    min_fc = sel_ocr.get('min_folio_confidence')
                    fsuffix = f' (confidence {int(round(min_fc * 100))}%)' if isinstance(min_fc, (int, float)) and not isinstance(min_fc, bool) else ''
                    ocr_warnings.append(
                        f'A printed page folio on this selection came from low-confidence OCR{fsuffix}; verify the printed page against the original scanned PDF.'
                    )
                if ocr_warnings:
                    extra_ocr['warnings'] = ocr_warnings
        if citation_warnings:
            extra_ocr['warnings'] = _merge_warnings(extra_ocr.get('warnings'), citation_warnings)
        diagnostics = {
            'reason': None,
            'source_checked': True,
            'fingerprint_matched': True,
            'coordinates_matched': True,
            'locator_verified': bool(
                receipt_meta['citation_locator'] and receipt_meta['citation_locator'].get('verified') is True
            ),
        }
        quotation_receipt = _build_quotation_receipt(
            record,
            citation=citation,
            resolved=True,
            diagnostics=diagnostics,
        )
        candidate = {
            **record,
            'available': True,
            'resolved': True,
            'status': 'resolved',
            'unresolved_reason': None,
            'diagnostics': diagnostics,
            'locator': quotation_receipt['locator'],
            'locator_verified': quotation_receipt['locator_verified'],
            'quotation_receipt': quotation_receipt,
            'links': _selection_links(lib, unit_id, selection_id),
            **extra_ocr,
        }
        prepared = None
        entry_id = None
        pending_id = None
        operation_id = None
        if project is not None:
            prepared = work_records.prepare_selection_activity(
                lib,
                project['id'],
                candidate,
                citation=citation,
                actor=actor,
                producer=producer,
            )
            if prepared is not None:
                entry_id = work_records.selection_activity_entry_id(project['id'], selection_id, actor)
                actor_key = work_records.selection_actor_key(actor)
                operation_id = uid('selop')
                pending_id = work_records.stage_pending_activity_locked(
                    lib,
                    kind='selection',
                    project_id=project['id'],
                    entry_id=entry_id,
                    primary_key={
                        'selection_id': selection_id,
                        'actor_key': actor_key,
                        'operation_id': operation_id,
                    },
                    prepared=prepared,
                )
        record_to_log = {**record, 'selection_operation_id': operation_id} if operation_id is not None else record
        append_jsonl(lib.state / 'selections.jsonl', record_to_log)
        result = candidate
        if prepared is not None and project is not None and entry_id is not None and pending_id is not None:
            work_entry = work_records.record_project_activity(
                lib,
                project['id'],
                **prepared,
                entry_id=entry_id,
                _writer_held=True,
                _idempotent=True,
                _flush_pending=False,
            )
            work_records.clear_pending_activity_locked(lib, project['id'], pending_id)
            if work_entry is not None:
                result = {**result, 'work_record_entry': work_entry}
    return result


def selection(lib, selection_id):
    record = _find_selection_record(lib, selection_id)
    if record is None:
        raise ValueError('Unknown saved selection.')
    canonical_id = record['id']
    result = copy.deepcopy(record)
    result.pop('selection_operation_id', None)
    quotation_sha256 = _record_quotation_sha256(result)
    receipt_id = _record_receipt_id(result)
    result['quotation_sha256'] = quotation_sha256
    result['receipt_id'] = receipt_id
    citation = None
    coordinates_checked = False
    fingerprint_checked = False
    try:
        unit, work, blocks, _ = _load_unit(lib, record['unit_id'])
        ranges, chosen = _ranges(blocks, record['source_ranges'])
        files = _verify_files(lib, work, chosen, record['source_identity']['source_hashes'])
        coordinates_checked = True
        lookup = {b['id']: b for b in blocks}
        if any(_hash(lookup[a['block_id']]['text']) != a['text_sha256'] or lookup[a['block_id']]['locator'] != a['locator']
               for a in record['source_anchors']):
            raise _SelectionResolutionError(
                'The selection’s source anchors changed; its saved text has not been reattached.',
                reason='anchors_changed',
            )
        reconstructed = '\n\n'.join(b['text'] for b in chosen)
        if reconstructed != record['quotation'] or _hash(reconstructed) != quotation_sha256:
            raise _SelectionResolutionError(
                'Saved selection text no longer matches its exact source coordinates.',
                reason='fingerprint_mismatch',
            )
        fingerprint_checked = True
        result.update(available=True, source_files=files)
        citation, citation_warnings = _safe_selection_citation(lib, result)
        receipt_meta = _extract_receipt_citation_fields(citation)
        if citation_warnings:
            receipt_meta['locator_warnings'] = _merge_warnings(
                receipt_meta['locator_warnings'], citation_warnings
            )[:20]
        result.update(receipt_meta)
        from .pdf_ocr import summarize_blocks_ocr
        sel_ocr = summarize_blocks_ocr(chosen)
        if sel_ocr:
            result['ocr'] = sel_ocr
            if sel_ocr['low_confidence']:
                ocr_warnings = []
                if sel_ocr.get('low_confidence_text', bool(sel_ocr.get('low_confidence_block_count'))):
                    min_tc = sel_ocr.get('min_text_confidence', sel_ocr.get('min_confidence'))
                    tsuffix = f' (lowest confidence {int(round(min_tc * 100))}%)' if isinstance(min_tc, (int, float)) and not isinstance(min_tc, bool) else ''
                    ocr_warnings.append(
                        f'This selection includes low-confidence OCR text{tsuffix}; verify exact wording against the original scanned PDF before quoting or citing.'
                    )
                if sel_ocr.get('low_confidence_folio'):
                    min_fc = sel_ocr.get('min_folio_confidence')
                    fsuffix = f' (confidence {int(round(min_fc * 100))}%)' if isinstance(min_fc, (int, float)) and not isinstance(min_fc, bool) else ''
                    ocr_warnings.append(
                        f'A printed page folio on this selection came from low-confidence OCR{fsuffix}; verify the printed page against the original scanned PDF.'
                    )
                if ocr_warnings:
                    result['warnings'] = list(dict.fromkeys([
                        *result.get('warnings', []),
                        *ocr_warnings,
                    ]))
        if citation_warnings:
            result['warnings'] = _merge_warnings(result.get('warnings'), citation_warnings)
        diagnostics = {
            'reason': None,
            'source_checked': True,
            'fingerprint_matched': True,
            'coordinates_matched': True,
            'locator_verified': bool(
                receipt_meta['citation_locator'] and receipt_meta['citation_locator'].get('verified') is True
            ),
        }
        quotation_receipt = _build_quotation_receipt(
            result,
            citation=citation,
            resolved=True,
            diagnostics=diagnostics,
        )
        result.update(
            resolved=True,
            status='resolved',
            unresolved_reason=None,
            diagnostics=diagnostics,
            locator=quotation_receipt['locator'],
            locator_verified=quotation_receipt['locator_verified'],
            quotation_receipt=quotation_receipt,
        )
    except ValueError as error:
        reason = error.reason if isinstance(error, _SelectionResolutionError) else 'source_changed'
        saved_locator = _clean_locator(result.get('citation_locator'))
        diagnostics = {
            'reason': reason,
            'source_checked': True,
            'fingerprint_matched': fingerprint_checked,
            'coordinates_matched': coordinates_checked,
            'locator_verified': bool(saved_locator and saved_locator.get('verified') is True),
        }
        quotation_receipt = _build_quotation_receipt(
            result,
            citation=None,
            resolved=False,
            unresolved_reason=reason,
            diagnostics=diagnostics,
        )
        result.update(
            available=False,
            resolved=False,
            status='unresolved',
            unresolved_reason=reason,
            error=str(error),
            diagnostics=diagnostics,
            locator=quotation_receipt['locator'],
            locator_verified=quotation_receipt['locator_verified'],
            quotation_receipt=quotation_receipt,
        )
    result['links'] = _selection_links(lib, record['unit_id'], canonical_id)
    return result


def _is_bounded_preview(preview: str, full: str) -> bool:
    if preview in ('', '…') or preview == full or full.startswith(preview):
        return True
    if preview.endswith('…') and full.startswith(preview[:-1]):
        return True
    return False


def _locator_matches_expected(claimed_loc, expected_loc, *, bounded: bool) -> bool:
    if claimed_loc is None:
        return expected_loc is None
    if not isinstance(claimed_loc, dict) or expected_loc is None:
        return False
    if claimed_loc.get('type') != expected_loc.get('type') or claimed_loc.get('value') != expected_loc.get('value'):
        return False
    for key, val in claimed_loc.items():
        if key == 'evidence':
            exp_ev = expected_loc.get('evidence')
            if not isinstance(val, str) or not isinstance(exp_ev, str):
                return False
            if bounded:
                if not _is_bounded_preview(val, exp_ev):
                    return False
            elif val != exp_ev:
                return False
        elif key not in expected_loc or val != expected_loc[key]:
            return False
    return True


def _component_locators_match(claimed_comps, expected_comps: list[dict], *, bounded: bool) -> bool:
    if not isinstance(claimed_comps, list):
        return False
    if not bounded:
        if len(claimed_comps) != len(expected_comps):
            return False
        for c, e in zip(claimed_comps, expected_comps):
            if not isinstance(c, dict):
                return False
            if (
                c.get('metadata_scope') != e.get('metadata_scope')
                or c.get('text_type') != e.get('text_type')
                or c.get('attribution') != e.get('attribution')
                or type(c.get('locator_verified')) is not bool
                or c.get('locator_verified') != e.get('locator_verified')
                or c.get('source_ranges') != e.get('source_ranges')
                or not _locator_matches_expected(c.get('locator'), e.get('locator'), bounded=False)
            ):
                return False
        return True
    if len(claimed_comps) > len(expected_comps):
        return False
    for c, e in zip(claimed_comps, expected_comps):
        if not isinstance(c, dict):
            return False
        if (
            c.get('metadata_scope') != e.get('metadata_scope')
            or c.get('text_type') != e.get('text_type')
            or c.get('attribution') != e.get('attribution')
            or type(c.get('locator_verified')) is not bool
            or c.get('locator_verified') != e.get('locator_verified')
            or not _locator_matches_expected(c.get('locator'), e.get('locator'), bounded=True)
        ):
            return False
        c_ranges = c.get('source_ranges')
        e_ranges = e.get('source_ranges') or []
        if not isinstance(c_ranges, list) or c_ranges != e_ranges[:len(c_ranges)]:
            return False
    return True


def _live_selection_meta(lib, record: dict) -> dict | None:
    try:
        unit, work, blocks, _ = _load_unit(lib, record['unit_id'])
        _, chosen = _ranges(blocks, record['source_ranges'])
        _verify_files(lib, work, chosen, record['source_identity']['source_hashes'])
        lookup = {b['id']: b for b in blocks}
        if any(_hash(lookup[a['block_id']]['text']) != a['text_sha256'] or lookup[a['block_id']]['locator'] != a['locator']
               for a in record['source_anchors']):
            return None
        reconstructed = '\n\n'.join(b['text'] for b in chosen)
        if reconstructed != record['quotation'] or _hash(reconstructed) != _record_quotation_sha256(record):
            return None
        citation, _ = _safe_selection_citation(lib, {**record, 'available': True})
        return _extract_receipt_citation_fields(citation)
    except ValueError:
        return None


class _HistoricalLibraryView:
    """Read-only library proxy evaluating effective curation at a historical curation prefix."""

    def __init__(self, lib, events: list[dict]) -> None:
        self._lib = lib
        self._events = events

    def __getattr__(self, name):
        return getattr(self._lib, name)

    def _curation(self):
        return self._events

    def _effective(self, cat):
        return type(self._lib)._effective(self, cat)


def _historical_curation_meta_matches(
    lib,
    record: dict,
    claimed: dict,
    inner: dict,
    *,
    is_wrapped: bool,
    is_citation_payload: bool,
    bounded: bool,
) -> bool:
    """Check whether claimed citation metadata matches a real earlier curation state."""
    try:
        unit, _, blocks, sections = _load_unit(lib, record['unit_id'])
        _, chosen = _ranges(blocks, record['source_ranges'])
    except ValueError:
        return False
    selected_sec_ids = {b['section_id'] for b in chosen}
    with lib._db() as db:
        passage_ids = {
            pid
            for pid, sec_id, first_ord, last_ord in db.execute(
                'SELECT id, section_id, first_ordinal, last_ordinal FROM passages WHERE work_id=?',
                (unit['work_id'],),
            )
            if sec_id in selected_sec_ids
            and any(first_ord <= b['global_ordinal'] <= last_ord for b in chosen)
        }
    relevant_targets = {record['work_id'], record['unit_id'], *sections.keys(), *passage_ids}
    all_curation = lib._curation()
    relevant_indices = [
        idx
        for idx, ev in enumerate(all_curation)
        if isinstance(ev, dict)
        and (ev.get('operation') == 'retract' or ev.get('target_id') in relevant_targets)
    ]
    if not relevant_indices:
        return False
    # Check newest-first across bounded recent history plus the pre-curation empty baseline.
    prefix_slices: list[list[dict]] = [
        all_curation[: idx + 1] for idx in reversed(relevant_indices[-64:])
    ]
    prefix_slices.append([])
    for events_prefix in prefix_slices:
        view = _HistoricalLibraryView(lib, events_prefix)
        citation, _ = _safe_selection_citation(view, {**record, 'available': True})
        hist_meta = _extract_receipt_citation_fields(citation)
        if not _meta_mismatches(
            claimed,
            inner,
            hist_meta,
            is_wrapped=is_wrapped,
            is_citation_payload=is_citation_payload,
            bounded=bounded,
        ):
            return True
    return False


def _meta_mismatches(
    claimed: dict,
    inner: dict,
    meta: dict,
    *,
    is_wrapped: bool,
    is_citation_payload: bool,
    bounded: bool,
) -> list[str]:
    errs: list[str] = []
    if 'attribution' in inner or ('attribution' in claimed and not is_wrapped):
        claimed_attr = inner['attribution'] if 'attribution' in inner else claimed.get('attribution')
        if claimed_attr != meta['attribution']:
            errs.append('Receipt attribution does not match the selection.')
    if 'metadata_scope' in inner or ('metadata_scope' in claimed and not is_wrapped):
        claimed_scope = inner['metadata_scope'] if 'metadata_scope' in inner else claimed.get('metadata_scope')
        if claimed_scope != meta['metadata_scope']:
            errs.append('Receipt metadata_scope does not match the selection.')
    expected_loc = meta['citation_locator']
    expected_verified = bool(expected_loc and expected_loc.get('verified') is True)
    if 'locator_verified' in inner or ('locator_verified' in claimed and not is_citation_payload):
        claimed_ver = inner['locator_verified'] if 'locator_verified' in inner else claimed.get('locator_verified')
        if type(claimed_ver) is not bool or claimed_ver != expected_verified:
            errs.append('Receipt locator_verified does not match the selection.')
    loc_candidates = []
    if is_citation_payload:
        if 'locator' in inner:
            loc_candidates.append(inner['locator'])
        if 'citation_locator' in claimed:
            loc_candidates.append(claimed['citation_locator'])
    else:
        if 'locator' in inner:
            loc_candidates.append(inner['locator'])
        elif 'locator' in claimed:
            loc_candidates.append(claimed['locator'])
        if 'citation_locator' in claimed:
            loc_candidates.append(claimed['citation_locator'])
    for claimed_loc in loc_candidates:
        if claimed_loc is not None and not isinstance(claimed_loc, dict):
            errs.append('Receipt locator must be an object.')
            break
        if not _locator_matches_expected(claimed_loc, expected_loc, bounded=bounded):
            if expected_loc is None and isinstance(claimed_loc, dict):
                errs.append('Receipt claims a citation locator, which is absent on the saved selection.')
            elif isinstance(claimed_loc, dict) and claimed_loc.get('verified') is True and not expected_verified:
                errs.append('Receipt claims a verified citation locator, which is not verified for this selection.')
            else:
                errs.append('Receipt citation locator does not match the saved selection locator.')
            break
    if 'component_locators' in inner or ('component_locators' in claimed and not is_citation_payload):
        claimed_comps = (
            inner['component_locators'] if 'component_locators' in inner else claimed.get('component_locators')
        )
        if not _component_locators_match(claimed_comps, meta['component_locators'], bounded=bounded):
            errs.append('Receipt component_locators do not match the selection.')
    return errs


def resolve_selection_receipt(lib, receipt):
    """Deterministically resolve a quotation receipt ID, selection ID, or JSON receipt."""
    claimed = None
    if isinstance(receipt, str):
        token = receipt.strip()
        if not token:
            raise ValueError('Provide a quotation receipt ID, selection ID, or JSON receipt.')
        _validate_receipt_utf8(token, 'Quotation receipt')
        if token.startswith('{'):
            try:
                parsed = json.loads(token, parse_constant=_strict_receipt_json_constant)
            except (ValueError, RecursionError) as exc:
                raise ValueError('Quotation receipt must contain valid JSON.') from exc
            validate_json_depth(parsed, 'Quotation receipt')
            if not isinstance(parsed, dict):
                raise ValueError('Quotation receipt JSON must be an object.')
            claimed = parsed
            token = ''
    elif isinstance(receipt, dict):
        validate_json_depth(receipt, 'Quotation receipt')
        _validate_receipt_utf8(receipt, 'Quotation receipt')
        claimed = receipt
        token = ''
    else:
        raise ValueError('Quotation receipt must be a receipt ID, selection ID, or JSON object.')

    if claimed is None:
        record = _find_selection_record(lib, token)
        if record is None:
            diagnostics = {
                'reason': 'unknown_receipt',
                'source_checked': False,
                'fingerprint_matched': False,
                'coordinates_matched': False,
                'locator_verified': False,
            }
            return {
                'resolved': False,
                'status': 'unresolved',
                'available': False,
                'unresolved_reason': 'unknown_receipt',
                'error': 'No saved selection matches this quotation receipt.',
                'receipt_id': token if token.startswith('receipt_') else None,
                'selection_id': None if token.startswith('receipt_') else token,
                'target_scope': 'selection',
                'diagnostics': diagnostics,
                'quotation_receipt': None,
            }
        return selection(lib, record['id'])

    # Validate structured/JSON receipt payload against saved selection and live source.
    is_wrapped = 'quotation_receipt' in claimed
    if is_wrapped and not isinstance(claimed.get('quotation_receipt'), dict):
        raise ValueError('quotation_receipt must be a JSON object.')
    inner = claimed['quotation_receipt'] if is_wrapped else claimed
    is_citation_payload = (
        is_wrapped and isinstance(claimed.get('citation_id'), str) and bool(claimed['citation_id'].strip())
    )
    claimed_receipt_id = inner.get('receipt_id', claimed.get('receipt_id'))
    claimed_selection_id = inner.get('selection_id', claimed.get('selection_id', claimed.get('id')))
    if claimed_receipt_id is not None and (not isinstance(claimed_receipt_id, str) or not claimed_receipt_id.strip()):
        raise ValueError('Quotation receipt receipt_id must be a non-empty string.')
    if claimed_selection_id is not None and (not isinstance(claimed_selection_id, str) or not claimed_selection_id.strip()):
        raise ValueError('Quotation receipt selection_id must be a non-empty string.')
    lookup_key = (
        claimed_selection_id.strip()
        if isinstance(claimed_selection_id, str) and claimed_selection_id.strip()
        else (claimed_receipt_id.strip() if isinstance(claimed_receipt_id, str) and claimed_receipt_id.strip() else '')
    )
    if not lookup_key:
        raise ValueError('Quotation receipt must include receipt_id or selection_id.')

    record = _find_selection_record(lib, lookup_key)
    if record is None:
        diagnostics = {
            'reason': 'unknown_receipt',
            'source_checked': False,
            'fingerprint_matched': False,
            'coordinates_matched': False,
            'locator_verified': False,
        }
        return {
            'resolved': False,
            'status': 'unresolved',
            'available': False,
            'unresolved_reason': 'unknown_receipt',
            'error': 'No saved selection matches this quotation receipt.',
            'receipt_id': claimed_receipt_id.strip() if isinstance(claimed_receipt_id, str) else None,
            'selection_id': claimed_selection_id.strip() if isinstance(claimed_selection_id, str) else None,
            'target_scope': 'selection',
            'diagnostics': diagnostics,
            'quotation_receipt': None,
        }

    saved_sha = _record_quotation_sha256(record)
    saved_receipt_id = _record_receipt_id(record)
    mismatches = []
    fingerprint_matched = True
    coordinates_matched = True
    is_bounded_receipt = bool(inner.get('bounded') is True or claimed.get('bounded') is True)

    if is_wrapped:
        shared_pairs = [
            ('receipt_id', 'receipt_id', False, False),
            ('selection_id', 'selection_id', False, False),
            ('id', 'selection_id', False, False),
            ('target_id', 'selection_id', False, False),
            ('work_id', 'work_id', False, True),
            ('unit_id', 'unit_id', False, True),
            ('work_title', 'work_title', False, False),
            ('unit_title', 'unit_title', False, False),
            ('target_scope', 'target_scope', False, False),
            ('quotation_sha256', 'quotation_sha256', True, False),
            ('offset_unit', 'offset_unit', False, True),
            ('attribution', 'attribution', False, False),
            ('metadata_scope', 'metadata_scope', False, False),
            ('citation_locator', 'locator', False, False),
        ]
        if not is_citation_payload:
            shared_pairs.extend([
                ('title', 'unit_title', False, False),
                ('locator', 'locator', False, False),
                ('locator_verified', 'locator_verified', False, False),
                ('component_locators', 'component_locators', False, False),
            ])
        for outer_k, inner_k, fp_flag, coord_flag in shared_pairs:
            if outer_k in claimed and inner_k in inner and claimed[outer_k] != inner[inner_k]:
                mismatches.append(f'Outer {outer_k} does not match nested quotation_receipt.{inner_k}.')
                if fp_flag:
                    fingerprint_matched = False
                if coord_flag:
                    coordinates_matched = False

    for scope_val in (inner.get('target_scope'), claimed.get('target_scope')):
        if scope_val is not None and scope_val != 'selection':
            mismatches.append('Receipt target_scope must be selection.')

    if 'receipt_id' in inner or 'receipt_id' in claimed:
        if not isinstance(claimed_receipt_id, str) or claimed_receipt_id.strip() != saved_receipt_id:
            mismatches.append('Receipt ID does not match the saved selection.')
    if 'selection_id' in inner or 'selection_id' in claimed or 'id' in claimed or 'target_id' in claimed:
        for sel_key_val in (
            inner.get('selection_id'),
            claimed.get('selection_id'),
            claimed.get('id'),
            claimed.get('target_id'),
        ):
            if sel_key_val is not None and (not isinstance(sel_key_val, str) or sel_key_val.strip() != record['id']):
                mismatches.append('Selection ID does not match the saved selection.')
                break

    if 'work_id' in inner or 'work_id' in claimed:
        claimed_work_id = inner['work_id'] if 'work_id' in inner else claimed.get('work_id')
        if claimed_work_id != record['work_id']:
            mismatches.append('Receipt work_id does not match the saved selection.')
            coordinates_matched = False

    if 'unit_id' in inner or 'unit_id' in claimed:
        claimed_unit_id = inner['unit_id'] if 'unit_id' in inner else claimed.get('unit_id')
        if claimed_unit_id != record['unit_id']:
            mismatches.append('Receipt unit_id does not match the saved selection.')
            coordinates_matched = False

    if 'work_title' in inner or 'work_title' in claimed:
        claimed_wt = inner['work_title'] if 'work_title' in inner else claimed.get('work_title')
        if claimed_wt != record.get('work_title', ''):
            mismatches.append('Receipt work_title does not match the saved selection.')

    if 'unit_title' in inner or 'unit_title' in claimed or (not is_citation_payload and 'title' in claimed):
        for ut_key, ut_src in (('unit_title', inner), ('unit_title', claimed), ('title', claimed)):
            if ut_key == 'title' and is_citation_payload:
                continue
            if ut_key in ut_src and ut_src[ut_key] != record.get('title', ''):
                mismatches.append('Receipt unit_title does not match the saved selection.')
                break

    fp = inner.get('content_fingerprint') if isinstance(inner.get('content_fingerprint'), dict) else {}
    if 'content_fingerprint' in inner and not isinstance(inner.get('content_fingerprint'), dict):
        mismatches.append('Receipt content_fingerprint must be an object.')
        fingerprint_matched = False
    if 'algorithm' in fp and fp['algorithm'] != 'sha256':
        mismatches.append('Receipt content_fingerprint.algorithm must be sha256.')
        fingerprint_matched = False
    for sha_src in (fp, inner, claimed):
        if 'quotation_sha256' in sha_src and sha_src['quotation_sha256'] != saved_sha:
            mismatches.append('Receipt content fingerprint (quotation_sha256) does not match the saved selection.')
            fingerprint_matched = False
            break
    if 'char_count' in fp and (type(fp['char_count']) is not int or fp['char_count'] != len(record['quotation'])):
        mismatches.append('Receipt char_count does not match the saved selection.')
        fingerprint_matched = False
    if 'block_count' in fp and (type(fp['block_count']) is not int or fp['block_count'] != len(record['source_ranges'])):
        mismatches.append('Receipt block_count does not match the saved selection.')
        coordinates_matched = False
    if 'quotation' in claimed:
        if isinstance(claimed.get('quotation'), str):
            if is_bounded_receipt:
                if not _is_bounded_preview(claimed['quotation'], record['quotation']):
                    mismatches.append('Bounded quotation preview does not match a prefix of the saved selection.')
                    fingerprint_matched = False
            elif _hash(claimed['quotation']) != saved_sha:
                mismatches.append('Supplied quotation text does not match the saved selection fingerprint.')
                fingerprint_matched = False
        else:
            mismatches.append('Supplied quotation must be a string.')
            fingerprint_matched = False

    coords = inner.get('source_coordinates') if isinstance(inner.get('source_coordinates'), dict) else {}
    if 'source_coordinates' in inner and not isinstance(inner.get('source_coordinates'), dict):
        mismatches.append('Receipt source_coordinates must be an object.')
        coordinates_matched = False
    if 'work_id' in coords and coords['work_id'] != record['work_id']:
        mismatches.append('Receipt source_coordinates.work_id does not match the saved selection.')
        coordinates_matched = False
    if 'unit_id' in coords and coords['unit_id'] != record['unit_id']:
        mismatches.append('Receipt source_coordinates.unit_id does not match the saved selection.')
        coordinates_matched = False
    expected_offset_unit = record.get('offset_unit', 'unicode_code_points')
    for ou_src in (coords, inner, claimed):
        if 'offset_unit' in ou_src and ou_src['offset_unit'] != expected_offset_unit:
            mismatches.append('Receipt offset_unit does not match the saved selection.')
            coordinates_matched = False
            break

    if is_wrapped and 'source_ranges' in claimed and 'source_ranges' in coords and claimed['source_ranges'] != coords['source_ranges']:
        mismatches.append('Outer source_ranges does not match nested source_coordinates.source_ranges.')
        coordinates_matched = False
    if 'source_ranges' in coords or 'source_ranges' in claimed:
        claimed_ranges = coords['source_ranges'] if 'source_ranges' in coords else claimed.get('source_ranges')
        if is_bounded_receipt and isinstance(claimed_ranges, list) and claimed_ranges:
            if claimed_ranges != record['source_ranges'][:len(claimed_ranges)]:
                mismatches.append('Bounded receipt source_ranges do not match a prefix of the saved selection.')
                coordinates_matched = False
        elif claimed_ranges != record['source_ranges']:
            mismatches.append('Receipt source_ranges do not match the saved selection.')
            coordinates_matched = False

    outer_hashes_present = isinstance(claimed.get('source_identity'), dict) and 'source_hashes' in claimed['source_identity']
    if outer_hashes_present:
        outer_si = claimed['source_identity']
        if 'work_id' in outer_si and outer_si['work_id'] != record['work_id']:
            mismatches.append('Outer source_identity.work_id does not match the saved selection.')
            coordinates_matched = False
        if 'unit_id' in outer_si and outer_si['unit_id'] != record['unit_id']:
            mismatches.append('Outer source_identity.unit_id does not match the saved selection.')
            coordinates_matched = False
        outer_hashes = outer_si['source_hashes']
        if isinstance(outer_hashes, dict):
            if is_wrapped and 'source_hashes' in coords and outer_hashes != coords['source_hashes']:
                mismatches.append('Outer source_identity.source_hashes does not match nested source_coordinates.source_hashes.')
                coordinates_matched = False
            if outer_hashes != record['source_identity']['source_hashes']:
                mismatches.append('Receipt source file hashes do not match the saved selection.')
                coordinates_matched = False
        elif is_citation_payload and isinstance(outer_hashes, list):
            outer_files = outer_si.get('files')
            expected_hashes = record['source_identity']['source_hashes']
            if not isinstance(outer_files, list) or len(outer_files) != len(outer_hashes):
                mismatches.append('Outer citation source_identity files do not match source_hashes.')
                coordinates_matched = False
            else:
                file_map = {
                    f.get('file_id'): f.get('sha256')
                    for f in outer_files
                    if isinstance(f, dict) and isinstance(f.get('file_id'), str)
                }
                if file_map != expected_hashes or sorted(outer_hashes) != sorted(expected_hashes.values()):
                    mismatches.append('Citation source file hashes do not match the saved selection.')
                    coordinates_matched = False
        else:
            mismatches.append('Receipt source file hashes do not match the saved selection.')
            coordinates_matched = False
    if 'source_hashes' in coords:
        if coords['source_hashes'] != record['source_identity']['source_hashes']:
            mismatches.append('Receipt source file hashes do not match the saved selection.')
            coordinates_matched = False

    if is_wrapped and not is_bounded_receipt and 'source_anchors' in claimed and 'source_anchors' in coords:
        if claimed['source_anchors'] != coords['source_anchors']:
            mismatches.append('Outer source_anchors does not match nested source_coordinates.source_anchors.')
            coordinates_matched = False
    anchor_checks = []
    if 'source_anchors' in coords:
        anchor_checks.append(coords['source_anchors'])
    if 'source_anchors' in claimed and (not is_wrapped or is_bounded_receipt):
        anchor_checks.append(claimed['source_anchors'])
    for claimed_anchors in anchor_checks:
        if is_bounded_receipt and isinstance(claimed_anchors, list) and claimed_anchors:
            if claimed_anchors != record['source_anchors'][:len(claimed_anchors)]:
                mismatches.append('Bounded receipt source_anchors do not match the saved selection.')
                coordinates_matched = False
                break
        elif claimed_anchors != record['source_anchors']:
            mismatches.append('Receipt source_anchors do not match the saved selection.')
            coordinates_matched = False
            break

    saved_meta = {
        'attribution': str(record.get('attribution') or ''),
        'metadata_scope': str(record.get('metadata_scope') or 'section'),
        'citation_locator': _clean_locator(record.get('citation_locator')),
        'component_locators': copy.deepcopy(record.get('component_locators') or []),
    }
    saved_locator = saved_meta['citation_locator']
    live_meta = _live_selection_meta(lib, record)
    valid_metas = [saved_meta] + ([live_meta] if live_meta is not None else [])
    meta_errors = [
        _meta_mismatches(
            claimed,
            inner,
            meta,
            is_wrapped=is_wrapped,
            is_citation_payload=is_citation_payload,
            bounded=is_bounded_receipt,
        )
        for meta in valid_metas
    ]
    if all(errs for errs in meta_errors):
        if not _historical_curation_meta_matches(
            lib,
            record,
            claimed,
            inner,
            is_wrapped=is_wrapped,
            is_citation_payload=is_citation_payload,
            bounded=is_bounded_receipt,
        ):
            mismatches.extend(min(meta_errors, key=len))

    if mismatches:
        saved_copy = copy.deepcopy(record)
        saved_copy.pop('selection_operation_id', None)
        saved_copy['quotation_sha256'] = saved_sha
        saved_copy['receipt_id'] = saved_receipt_id
        diagnostics = {
            'reason': 'receipt_mismatch',
            'mismatches': mismatches,
            'source_checked': False,
            'fingerprint_matched': fingerprint_matched,
            'coordinates_matched': coordinates_matched,
            'locator_verified': bool(saved_locator and saved_locator.get('verified') is True),
        }
        saved_receipt = _build_quotation_receipt(
            saved_copy,
            citation=None,
            resolved=False,
            unresolved_reason='receipt_mismatch',
            diagnostics=diagnostics,
        )
        return {
            **saved_copy,
            'available': False,
            'resolved': False,
            'status': 'unresolved',
            'unresolved_reason': 'receipt_mismatch',
            'error': ' '.join(mismatches),
            'diagnostics': diagnostics,
            'locator': saved_receipt['locator'],
            'locator_verified': saved_receipt['locator_verified'],
            'quotation_receipt': saved_receipt,
            'links': _selection_links(lib, record['unit_id'], record['id']),
        }

    return selection(lib, record['id'])


class _CitationContext:
    """Minimal read-only adapter to the existing citation formatter.

    The private SQLite database contains only the actual chosen blocks, with
    temporary sequential ordinals. No source or published index is modified.
    """
    def __init__(self, lib, work, section, blocks, passage_id, edits, *, db, attribution=None):
        self.lib = lib
        self.edits = edits
        self.work = work
        self.db = db
        self.db.row_factory = sqlite3.Row
        self.db.executescript('''CREATE TABLE passages(id,work_id,section_id,first_ordinal,last_ordinal,data);
            CREATE TABLE sections(id,data);''')
        files = list(dict.fromkeys(b['file_id'] for b in blocks))
        self.db.execute('INSERT INTO passages VALUES(?,?,?,?,?,?)',
                        (passage_id, work['id'], section['id'], 0, len(blocks)-1, json.dumps({'file_ids': files})))
        self.db.execute('INSERT INTO sections VALUES(?,?)', (section['id'], json.dumps(section, ensure_ascii=False)))
        block_records.create_memory_blocks(self.db, work['id'], section['id'], blocks)
        self.passage = {'id': passage_id, 'work_id': work['id'], 'attribution': attribution or section.get('attribution', ''), 'limitations': []}

    def __getattr__(self, name):
        return getattr(self.lib, name)

    def _db(self):
        return contextlib.nullcontext(self.db)

    def _effective(self, cat):
        works, _ = self.lib._effective(cat)
        return works, self.edits

    def read(self, passage_id, **kwargs):
        return {'passage': self.passage}


def _render_extent(lib, work, section, blocks, edits, *, passage_id=None, component=None, locator=None):
    fake_id = passage_id or stable('extent', section['id'], *(b['id'] for b in blocks))
    with open_sqlite(':memory:') as db:
        context = _CitationContext(lib, work, section, blocks, fake_id, edits, db=db)
        # A source-marked pinpoint takes priority over a broader inherited section
        # locator for selected prose. Scripture still needs its canonical reference.
        event, bibliography = citations._annotation(edits, section['id'], section.get('source_bibliography'))
        if passage_id and edits.get((passage_id, 'bibliography')):
            event, bibliography = citations._annotation(edits, passage_id, event)
        if component:
            bibliography = component['bibliography']
        resolved = None
        locator_warnings = []
        if locator is None and bibliography.get('type') != 'scripture':
            candidate = citations._locator(lib, {}, blocks, section, None, locator_warnings)
            if candidate['origin'] == 'source_page_markers':
                # Verified endnotes may be far from the body. Express disjoint
                # printed pages as disjoint ranges, never a misleading envelope.
                pages = list(dict.fromkeys(str(b['locator']['page']) for b in blocks
                             if Path(b.get('path', '')).suffix.lower() == '.epub' and b.get('locator', {}).get('page')))
                if pages:
                    value = citations._format_page_labels(pages)
                    candidate.update(value=value, display=value, source_labels=pages)
                resolved = candidate
                locator = {k: candidate[k] for k in ('type', 'value', 'verified', 'evidence')}
            elif candidate['origin'] in citations.PDF_PAGE_EVIDENCE_ORIGINS and not bibliography.get('locator'):
                resolved = candidate
                override_candidate = {k: candidate[k] for k in ('type', 'value', 'verified', 'evidence')}
                try:
                    citations.validate_locator(override_candidate)
                    locator = override_candidate
                except ValueError:
                    resolved = None
                    locator_warnings.clear()
        result = citations._cite_passage(context, fake_id, locator, _segment=component)
    if resolved:
        result['locator'] = resolved
        result['metadata']['locator'] = resolved
        if resolved.get('origin') in citations.PDF_PAGE_EVIDENCE_ORIGINS:
            result['source_identity']['locator'] = resolved
        if locator_warnings:
            result['warnings'] = list(dict.fromkeys([*locator_warnings, *result['warnings']]))[:30]
        result['review_fields'] = [f for f in result['review_fields'] if f != 'locator.coverage']
        result['warnings'] = [w for w in result['warnings'] if '2,000 source blocks' not in w and 'source-block inspection limit' not in w]
        result.update(ready=not(result['missing_fields'] or result['review_fields']), needs_review=bool(result['missing_fields'] or result['review_fields']))
    if component:
        result.update(metadata_scope='segment', segment_id=component['segment_id'], text_type=component['text_type'])
        if component['text_type'] == 'unknown' or 'unverified' in component['attribution'].lower():
            _review(result, 'component.attribution', 'This selected component still has unresolved source type or contributor credit.')
    elif not passage_id:
        result['metadata_scope'] = 'section'
    result['source_identity'].pop('passage_id', None)
    if passage_id:
        result['source_identity']['passage_id'] = passage_id
    return result


def _review(result, field, warning):
    result['review_fields'] = list(dict.fromkeys([*result['review_fields'], field]))
    result['warnings'] = list(dict.fromkeys([*result['warnings'], warning]))
    result.update(ready=False, needs_review=True)


def _decorate(lib, result, unit, scope, target_id, blocks, ranges=None, quotation=None):
    result.update(target_scope=scope, target_id=target_id, unit_id=unit['id'])
    result['source_identity'].update(target_scope=scope, target_id=target_id, unit_id=unit['id'],
                                      source_block_ids=[b['id'] for b in blocks])
    if ranges is not None:
        result.update(source_ranges=ranges, quotation=quotation)
        result['source_identity']['source_ranges'] = ranges
    result['citation_id'] = stable('citation', json.dumps(result['source_identity'], ensure_ascii=False, sort_keys=True))
    base = local_base_url(lib)
    result['links'].update(local_unit=base + '/units/' + unit['id'],
                           local_passage=base + '/units/' + unit['id'] + ('?selection=' + target_id if scope == 'selection' else ''),
                           local_citation=base + '/cite/' + scope + '/' + target_id)
    return result


def _credit_groups(lib, unit, blocks, sections, edits):
    """Resolve component/passages live, while leaving unit metadata untouched."""
    from .passage_segments import segments_for_passage, segment_conflict
    from .passage_curation import passage_credit
    with lib._db() as db:
        passages = [dict(r) for r in db.execute('SELECT * FROM passages WHERE work_id=? ORDER BY ordinal', (unit['work_id'],))]
        block_passage = {}
        for block in blocks:
            block_passage[block['id']] = next((p for p in passages if p['section_id'] == block['section_id'] and p['first_ordinal'] <= block['global_ordinal'] <= p['last_ordinal']), None)
        components = {}; conflicts = {}
        for passage in {p['id']: p for p in block_passage.values() if p}.values():
            conflict = segment_conflict(passage['id'], edits)
            if conflict:
                conflicts[passage['id']] = conflict
            if not edits.get((passage['id'], 'segments')) or conflict:
                continue
            rows = block_records.blocks_in_range(
                db, unit['work_id'], passage['first_ordinal'], passage['last_ordinal']
            )
            for segment in segments_for_passage(passage['id'], edits, rows):
                for block in segment['blocks']:
                    components[block['id']] = segment
    root = sections[unit['root_section_id']]
    groups = []
    for block in blocks:
        passage = block_passage[block['id']]
        pid = passage['id'] if passage else None
        component = components.get(block['id'])
        section = sections[block['section_id']]
        has_section_credit = section.get('source_bibliography') or edits.get((section['id'], 'bibliography')) or edits.get((section['id'], 'attribution'))
        if not has_section_credit:
            section = root
        has_passage_credit = pid and (edits.get((pid, 'bibliography')) or passage_credit(pid, edits) or edits.get((pid, 'segments')))
        key = ('component', pid, component['segment_id']) if component else ('passage', pid) if has_passage_credit else ('section', section['id'])
        if not groups or groups[-1]['key'] != key:
            groups.append({'key': key, 'section': section, 'passage_id': pid if has_passage_credit or component else None,
                           'component': copy.deepcopy(component), 'blocks': [], 'conflict': conflicts.get(pid)})
        groups[-1]['blocks'].append(block)
    return groups


def _mixed_result(components):
    result = copy.deepcopy(components[0])
    mixed_ocr = citations._merge_component_ocr(components)
    mixed_review = ['multiple_source_components']
    mixed_warnings = ['The selected text crosses distinct citation scopes. Use the component citations; no single author or locator has been inferred for the combined text.']
    if mixed_ocr and mixed_ocr['low_confidence']:
        mixed_review.append('ocr.low_confidence')
        if mixed_ocr.get('low_confidence_text', True):
            mixed_warnings.append('One or more selected components contain low-confidence OCR text; verify exact wording against the original scanned PDF.')
        if mixed_ocr.get('low_confidence_folio'):
            mixed_warnings.append('A printed page folio on one or more selected components came from low-confidence OCR; verify the printed page against the original scanned PDF.')
    result.update(full_note='', short_note='', bibliography='',
                  html={'full_note': '', 'short_note': '', 'bibliography': ''},
                  markdown={'full_note': '', 'short_note': '', 'bibliography': ''},
                  ready=False, needs_review=True, metadata_scope='mixed',
                  metadata={'type': 'mixed', 'authors': [], 'editors': [], 'translators': []},
                  attribution='Separately credited source components', component_citations=components,
                  missing_fields=[], review_fields=mixed_review, bibliography_required=False,
                  locator={'type': None, 'value': None, 'display': '', 'verified': False},
                  warnings=mixed_warnings)
    if mixed_ocr:
        result['ocr'] = mixed_ocr
    else:
        result.pop('ocr', None)
    for key in ('segment_id', 'text_type', 'contribution_target_id'):
        result.pop(key, None)
    for key in ('segment_id', 'passage_id'):
        result['source_identity'].pop(key, None)
    return result


def unit_has_multiple_components(lib, unit_id):
    """Return True when a reading unit spans separately credited source components.

    Detects both multi-group units and units whose blocks carry component,
    passage, or sub-section credits that a root-section unit citation would omit.
    """
    unit, _, blocks, sections = _load_unit(lib, unit_id)
    _, edits = lib._effective(lib._catalog())
    groups = _credit_groups(lib, unit, blocks, sections, edits)
    if len(groups) > 1:
        return True
    if len(groups) == 1 and groups[0]['key'] != ('section', unit['root_section_id']):
        return True
    return False


def selection_has_multiple_components(lib, selection_id):
    """Return True when an available saved selection spans multiple credit scopes."""
    saved = selection(lib, selection_id)
    if not saved['available']:
        return False
    unit, _, blocks, sections = _load_unit(lib, saved['unit_id'])
    _, chosen = _ranges(blocks, saved['source_ranges'])
    _, edits = lib._effective(lib._catalog())
    return len(_credit_groups(lib, unit, chosen, sections, edits)) > 1


def _cite_selection_data(lib, saved, locator=None):
    selection_id = saved['id']
    unit, work, blocks, sections = _load_unit(lib, saved['unit_id'])
    ranges, chosen = _ranges(blocks, saved['source_ranges'])
    _, edits = lib._effective(lib._catalog())
    groups = _credit_groups(lib, unit, chosen, sections, edits)
    if len(groups) > 1 and locator is not None:
        raise ValueError('A single locator override cannot cover separately credited selection components.')
    components = []
    for group in groups:
        component = group['component']
        if component:
            component['blocks'] = group['blocks']
        result = _render_extent(lib, work, group['section'], group['blocks'], edits,
                                passage_id=group['passage_id'], component=component, locator=locator)
        if group['conflict']:
            _review(result, 'component.user_correction', group['conflict'])
        selected_ids = {b['id'] for b in group['blocks']}
        result.update(excerpt='\n\n'.join(b['text'] for b in group['blocks']), text_type=result.get('text_type', 'prose'))
        _decorate(lib, result, unit, 'selection', selection_id, group['blocks'],
                  [r for r in ranges if r['block_id'] in selected_ids], result['excerpt'])
        components.append(result)
    result = components[0] if len(components) == 1 else _mixed_result(components)
    decorated = _decorate(lib, result, unit, 'selection', selection_id, chosen, ranges, saved['quotation'])
    quotation_sha256 = _record_quotation_sha256(saved)
    receipt_id = _record_receipt_id(saved)
    if quotation_sha256 and receipt_id:
        receipt_citation = decorated
        if locator is not None:
            receipt_citation, _ = _safe_selection_citation(lib, saved)
        decorated['receipt_id'] = receipt_id
        decorated['quotation_sha256'] = quotation_sha256
        decorated['quotation_receipt'] = _build_quotation_receipt(
            {**saved, 'quotation_sha256': quotation_sha256, 'receipt_id': receipt_id},
            citation=receipt_citation,
            resolved=True,
        )
    return decorated


def cite_selection(lib, selection_id, locator=None):
    saved = selection(lib, selection_id)
    if not saved['available']:
        raise ValueError(saved['error'])
    return _cite_selection_data(lib, saved, locator=locator)


def cite_unit(lib, unit_id, locator=None):
    unit, work, blocks, sections = _load_unit(lib, unit_id)
    _verify_files(lib, work, blocks)
    _, edits = lib._effective(lib._catalog())
    section = copy.deepcopy(sections[unit['root_section_id']])
    result = _render_extent(lib, work, section, blocks, edits, locator=locator)
    if unit.get('structure_status') != 'supported':
        _review(result, 'unit.boundaries', 'The reading unit’s complete boundaries require review; its source text remains available.')
    # Publication metadata can honestly cite the enclosing volume, but must not
    # masquerade as a recovered essay's independently verified bibliography.
    if result['metadata']['type'] == 'book' and any(c.get('role') == 'editor' for c in work.get('contributors', [])):
        result['citation_extent'] = 'containing_work'
        _review(result, 'unit.bibliography', 'This is a containing-volume citation. The complete unit has no independently verified contribution bibliography; a passage-specific credit does not establish it.')
    return _decorate(lib, result, unit, 'unit', unit_id, blocks)


def record_target_usage(lib, scope, target_id, event, *, actor=None, producer='reading_room'):
    """Resolve scope server-side; client text cannot choose a source or author."""
    from .work_record import Actor, validate_producer

    if scope not in {'unit', 'selection'} or not isinstance(event, dict):
        raise ValueError('Choose a reading unit or saved selection as the research target.')
    if actor is not None:
        Actor.from_dict(actor)
    validate_producer(producer)
    allowed = {}
    for key, limit in [('kind', 40), ('purpose', 100), ('project_id', 160), ('request_id', 160), ('project', 1000), ('destination', 1000), ('notes', 20000), ('evidence', 20000)]:
        if key in event:
            if not isinstance(event[key], str) or len(event[key]) > limit:
                raise ValueError('Invalid research event ' + key + '.')
            allowed[key] = event[key]
    if allowed.get('kind') not in ('inspected', 'offered', 'recommended', 'selected', 'used'):
        raise ValueError('Unknown usage event kind.')
    allowed.setdefault('evidence', 'User explicitly recorded this ' + scope + ' as ' + allowed.get('kind', '') + ' in the Reading Room.')
    raw_request_id = allowed.get('request_id')
    if raw_request_id:
        if not re.fullmatch(r'[A-Za-z0-9_.:-]{1,160}', raw_request_id):
            raise ValueError('Usage event request_id must be a valid identifier.')
        if hasattr(lib, 'recover_target_usage_request'):
            recovered = lib.recover_target_usage_request(scope, target_id, allowed)
            if recovered is not None:
                return recovered
    if scope == 'selection':
        saved = selection(lib, target_id)
        if not saved['available']:
            raise ValueError(saved['error'])
        unit, work, blocks, _ = _load_unit(lib, saved['unit_id'])
        _, chosen = _ranges(blocks, saved['source_ranges'])
        identity = saved['source_identity']
        extra = {'selection_id': target_id, 'source_ranges': saved['source_ranges'], 'quotation': saved['quotation']}
        citation = cite_selection(lib, target_id)
    else:
        unit, work, chosen, _ = _load_unit(lib, target_id)
        files = _verify_files(lib, work, chosen)
        identity = {'work_id': work['id'], 'unit_id': unit['id'], 'source_hashes': {f['file_id']: f['sha256'] for f in files},
                    'source_block_ids': [b['id'] for b in chosen]}
        extra = {}
        citation = cite_unit(lib, target_id)
    def credit(result):
        if result.get('component_citations'):
            return '; '.join(dict.fromkeys(credit(c) for c in result['component_citations']))
        metadata = result.get('metadata', {})
        if metadata.get('authors'):
            return '; '.join(citations._display(person) for person in metadata['authors'])
        if result.get('citation_extent') == 'containing_work' and metadata.get('editors'):
            return 'Contributor unverified; edited by ' + '; '.join(citations._display(person) for person in metadata['editors'])
        return result.get('attribution', '')
    return lib.record_usage(
        {
            **allowed,
            'target_scope': scope,
            'target_id': target_id,
            'unit_id': unit['id'],
            'work_id': work['id'],
            'title': work['title'],
            'unit_title': unit['title'],
            'location': citation.get('locator', {}).get('display') or chosen[0].get('location', ''),
            'attribution': credit(citation),
            'source_identity': identity,
            **extra,
        },
        actor=actor,
        producer=producer,
        _citation=citation,
    )
