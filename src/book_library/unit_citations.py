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
from .local_server import local_base_url
from .storage import append_jsonl, digest, jsonl, now, open_sqlite, stable, uid, writer

MAX_SELECTION_BLOCKS = 2000
MAX_SELECTION_CHARS = 200000


def _hash(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def _load_unit(lib, unit_id):
    with lib._db() as db:
        row = db.execute('SELECT * FROM reading_units WHERE id=?', (unit_id,)).fetchone()
        if row is None:
            raise ValueError('Reading unit is unavailable; inspect the current book contents.')
        unit = {**json.loads(row['data']), **{k: row[k] for k in ('id', 'work_id', 'node_id', 'title', 'ordinal')}}
        work_row = db.execute('SELECT data FROM works WHERE id=?', (unit['work_id'],)).fetchone()
        work = json.loads(work_row['data'])
        blocks = []
        for block in block_records.blocks_for_unit(db, unit_id):
            if block.get('is_boilerplate') or block.get('kind') == 'pagebreak' or not block.get('text', '').strip():
                continue
            block['unit_role'] = block['role']
            blocks.append(block)
        sections = {r['id']: json.loads(r['data']) for r in db.execute('SELECT id,data FROM sections WHERE work_id=?', (unit['work_id'],))}
    if not blocks:
        raise ValueError('This reading unit has no selectable source text.')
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
            raise ValueError('Source version is unavailable or changed; synchronize and review the selection.')
        if expected is not None and expected.get(fid) != file.get('sha256'):
            raise ValueError('The saved selection belongs to a different source version; it has not been reattached.')
        try:
            unchanged = digest(Path(file['path'])) == file.get('sha256')
        except OSError:
            unchanged = False
        if not unchanged:
            raise ValueError('Source file changed or disappeared; synchronize before using this text.')
        versions.append({'file_id': fid, 'sha256': file['sha256'], 'path': file['path']})
    return versions


def _ranges(blocks, source_ranges):
    if not isinstance(source_ranges, list) or not 1 <= len(source_ranges) <= MAX_SELECTION_BLOCKS:
        raise ValueError(f'Select between 1 and {MAX_SELECTION_BLOCKS} source blocks.')
    positions = {b['id']: i for i, b in enumerate(blocks)}
    cleaned = []
    for value in source_ranges:
        if not isinstance(value, dict) or set(value) != {'block_id', 'start', 'end'}:
            raise ValueError('Each selection range needs block_id, start, and end.')
        if not isinstance(value['block_id'], str):
            raise ValueError('Selection block IDs must be source identifiers.')
        pos = positions.get(value['block_id'])
        start, end = value['start'], value['end']
        if pos is None or type(start) is not int or type(end) is not int:
            raise ValueError('Selection endpoints must be source blocks in this unit with integer character offsets.')
        # Native browser selections may be made backwards; range offsets remain
        # ordered within each block, and the outer list can be reversed safely.
        if start > end:
            start, end = end, start
        if not 0 <= start < end <= len(blocks[pos]['text']):
            raise ValueError('Selection character offsets are outside the source text.')
        cleaned.append({'block_id': value['block_id'], 'start': start, 'end': end})
    indexes = [positions[r['block_id']] for r in cleaned]
    if len(set(indexes)) != len(indexes):
        raise ValueError('A source block may appear only once in a selection.')
    if indexes == sorted(indexes, reverse=True):
        cleaned.reverse(); indexes.reverse()
    if indexes != list(range(indexes[0], indexes[-1] + 1)):
        raise ValueError('Select one contiguous span; source paragraphs between the endpoints cannot be skipped.')
    for i, item in enumerate(cleaned):
        text = blocks[positions[item['block_id']]]['text']
        if (i and item['start'] != 0) or (i < len(cleaned) - 1 and item['end'] != len(text)):
            raise ValueError('Only the first and last selected source blocks may be partial.')
    if sum(r['end'] - r['start'] for r in cleaned) > MAX_SELECTION_CHARS:
        raise ValueError('The selection is too long; cite the complete reading unit instead.')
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
                citation = _cite_selection_data(lib, result)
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
        record = {'id': selection_id, 'target_scope': 'selection', 'unit_id': unit_id,
                  'work_id': work['id'], 'title': unit['title'], 'work_title': work['title'],
                  'source_ranges': ranges, 'quotation': '\n\n'.join(b['text'] for b in chosen),
                  'source_files': files, 'source_identity': identity,
                  'source_anchors': [{'block_id': r['block_id'], 'locator': lookup[r['block_id']]['locator'],
                                      'text_sha256': _hash(lookup[r['block_id']]['text'])} for r in ranges],
                  'created_at': now(), 'offset_unit': 'unicode_code_points'}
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
        candidate = {**record, 'available': True, 'links': _selection_links(lib, unit_id, selection_id), **extra_ocr}
        prepared = None
        entry_id = None
        pending_id = None
        operation_id = None
        if project is not None:
            citation = _cite_selection_data(lib, candidate)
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
    record = next((r for r in jsonl(lib.state / 'selections.jsonl') if r['id'] == selection_id), None)
    if record is None:
        raise ValueError('Unknown saved selection.')
    result = copy.deepcopy(record)
    result.pop('selection_operation_id', None)
    try:
        unit, work, blocks, _ = _load_unit(lib, record['unit_id'])
        ranges, chosen = _ranges(blocks, record['source_ranges'])
        files = _verify_files(lib, work, chosen, record['source_identity']['source_hashes'])
        lookup = {b['id']: b for b in blocks}
        if any(_hash(lookup[a['block_id']]['text']) != a['text_sha256'] or lookup[a['block_id']]['locator'] != a['locator']
               for a in record['source_anchors']):
            raise ValueError('The selection’s source anchors changed; its saved text has not been reattached.')
        if '\n\n'.join(b['text'] for b in chosen) != record['quotation']:
            raise ValueError('Saved selection text no longer matches its exact source coordinates.')
        result.update(available=True, source_files=files)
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
    except ValueError as error:
        result.update(available=False, error=str(error))
    result['links'] = _selection_links(lib, record['unit_id'], selection_id)
    return result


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
    return _decorate(lib, result, unit, 'selection', selection_id, chosen, ranges, saved['quotation'])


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
