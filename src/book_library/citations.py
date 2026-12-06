"""Bounded, source-grounded Chicago 18 notes/bibliography for local passages.

Rules: https://www.chicagomanualofstyle.org/tools_citationguide/citation-guide-1.html
SMU context: https://guides.smu.edu/theologycitations/home and
https://guides.smu.edu/chicagonb . Instructors may require Turabian or SBL instead.

``bibliography`` annotations are field-wise patches on works or sections:
  title, short_title, authors/editors/translators, publisher, year, edition,
  volume, volume_title, url, doi, format, type, locator.
Names are [{"given":"Jane","family":"Doe"}] or
[{"literal":"Liu Xinwu","short":"Liu"}] (no automatic cultural inversion).
Section type is chapter/poem/entry; title is the contribution's title. Work
publication data supplies its container. A confirmed annotation with evidence
verifies its provided fields. Catalog values remain labeled as candidates.
Null authors mean unknown; a confirmed empty list means no named author.
Null section translators inherit the volume; an empty list explicitly overrides
that credit with no named translator for the contribution.

Locator overrides: {"type":"page|chapter|section|paragraph|verse", "value":"…",
"verified":true, "evidence":"…"}. Plain strings are unverified candidates.
No original archives are opened, AI called, or bibliographic facts invented.
"""
from __future__ import annotations

import copy
import hashlib
import html
import json
import re
from pathlib import Path
from urllib.parse import urlparse
from . import block_records
from .intake_registration import is_bookshare_url
from .local_server import local_base_url

STYLE = 'chicago-18-notes-bibliography'
STYLE_NAME = 'Chicago Manual of Style, 18th edition — notes and bibliography'
RULE_URLS = [
    'https://www.chicagomanualofstyle.org/tools_citationguide/citation-guide-1.html',
    'https://guides.smu.edu/chicagonb',
    'https://guides.smu.edu/theologycitations/home',
]
SCHEMA = {
    'text_fields': ['title', 'short_title', 'publisher', 'year', 'edition', 'volume', 'volume_title', 'url', 'doi', 'format', 'standard_reference', 'bible_translation', 'bible_translation_short'],
    'name_fields': ['authors', 'editors', 'translators'],
    'name_examples': [{'given': 'Jane', 'family': 'Doe'}, {'literal': 'Liu Xinwu', 'short': 'Liu'}],
    'types': ['book', 'chapter', 'poem', 'entry', 'scripture'],
    'scripture_scopes': ['text_only', 'mixed'],
    'locator_types': ['page', 'standard_reference', 'chapter', 'section', 'paragraph', 'verse'],
    'locator_rungs': ['printed_page', 'standard_reference', 'chapter_or_section', 'unavailable'],
    'verification': 'Use a confirmed bibliography annotation with source evidence. Unknown fields stay unknown.',
}
_FIELDS = set(SCHEMA['text_fields'] + SCHEMA['name_fields'] + ['type', 'locator', 'scripture_scope'])
_NAME_FIELDS = set(SCHEMA['name_fields'])
_LOCATOR_TYPES = set(SCHEMA['locator_types'])
_BAD_HEADINGS = re.compile(r'^(?:front matter|(?:table of )?contents|list of (?:figures|illustrations|tables)|index|untitled)$', re.I)
FORBIDDEN_PAGE_LABEL_RE = block_records.FORBIDDEN_PAGE_LABEL_RE
_FORBIDDEN_ORDINAL_RE = re.compile(
    r'(?:^|[^a-z0-9])(?:'
    r'(?:blocks?|paragraphs?|positions?|locations?|offsets?)\s*[-_./:#]*\s*\d+'
    r'|rendered'
    r'|pdf(?:\s*[-_./:#]*\s*(?:pages?|pgs?\.?|pp?\.?|index(?:es|ed)?|indices|num(?:ber)?s?|\d)|$|[^a-z])'
    r')',
    re.I,
)


def _text(value, limit=2000):
    return re.sub(r'\s+', ' ', str(value or '')).strip()[:limit]


def _url(value):
    value = _text(value)
    parsed = urlparse(value)
    return value if parsed.scheme in ('http', 'https') and parsed.netloc and not parsed.username and not parsed.password else None


def validate_locator(value):
    if isinstance(value, str):
        if not value.strip() or len(value) > 500:
            raise ValueError('Locator text must be 1–500 characters.')
        return
    if not isinstance(value, dict) or set(value) - {'type', 'value', 'verified', 'evidence'}:
        raise ValueError('Locator must contain type, value, and optional verified/evidence fields.')
    if value.get('type') not in _LOCATOR_TYPES or not isinstance(value.get('value'), str) or not value['value'].strip() or len(value['value']) > 500:
        raise ValueError('Choose a supported locator type and 1–500 characters of source locator text.')
    if 'verified' in value and not isinstance(value['verified'], bool):
        raise ValueError('Locator verified must be true or false.')
    if value.get('evidence') is not None and (not isinstance(value['evidence'], str) or len(value['evidence']) > 4000):
        raise ValueError('Locator evidence must be text of at most 4000 characters.')
    if value.get('verified') and not _text(value.get('evidence')):
        raise ValueError('A verified locator requires source evidence.')
    if value.get('type') == 'page' and FORBIDDEN_PAGE_LABEL_RE.search(value['value']):
        raise ValueError('Extraction, layout, and PDF page indices cannot be used as printed page numbers.')
    if value.get('type') == 'standard_reference' and _FORBIDDEN_ORDINAL_RE.search(value['value']):
        raise ValueError('Extraction ordinals and PDF page indices cannot be used as standard references.')


def validate_bibliography(value, *, allow_legacy_bookshare_url: bool = False):
    """Reject malformed/oversized curation before it reaches the durable log."""
    if not isinstance(value, dict) or set(value) - _FIELDS:
        raise ValueError('Bibliography must be an object using the supported citation fields.')
    if len(json.dumps(value, ensure_ascii=False)) > 30000:
        raise ValueError('Bibliography metadata exceeds the 30,000-character limit.')
    for key, item in value.items():
        if item is None:  # Explicitly clear an incorrect field without inventing a replacement.
            continue
        if key in _NAME_FIELDS:
            if not isinstance(item, list) or len(item) > 50:
                raise ValueError(key + ' must be a list of at most 50 structured names.')
            for person in item:
                if not isinstance(person, dict) or set(person) - {'given', 'family', 'literal', 'short', 'suffix'}:
                    raise ValueError('Names require given/family or literal, with optional short/suffix.')
                if any(not isinstance(v, str) or len(v) > 500 for v in person.values()):
                    raise ValueError('Name components must be strings of at most 500 characters.')
                literal = _text(person.get('literal'))
                if literal and (_text(person.get('given')) or _text(person.get('family'))):
                    raise ValueError('Use either literal or given/family for a name, not both.')
                if not literal and not _text(person.get('family')):
                    raise ValueError('A name needs literal or family; given alone is ambiguous.')
        elif key == 'locator':
            validate_locator(item)
        elif key == 'type':
            if item not in SCHEMA['types']:
                raise ValueError('Citation type must be book, chapter, poem, entry, or scripture.')
        elif key == 'scripture_scope':
            if item not in SCHEMA['scripture_scopes']:
                raise ValueError('Scripture scope must be text_only or mixed.')
        elif key == 'year':
            if isinstance(item, bool) or not isinstance(item, (str, int)) or len(str(item)) > 40:
                raise ValueError('Publication year must be a short string or integer.')
        elif not isinstance(item, str) or len(item) > 2000:
            raise ValueError(key + ' must be text of at most 2000 characters.')
        if key == 'url' and item:
            if not _url(item):
                raise ValueError('Citation URL must be an HTTP or HTTPS URL without embedded credentials.')
            if not allow_legacy_bookshare_url and is_bookshare_url(item):
                raise ValueError('Bookshare catalog and Web Reader URLs are personal access links and cannot be saved as scholarly bibliography URLs.')
        if key == 'doi' and item and not re.fullmatch(r'(?:https://doi\.org/)?10\.\d{4,9}/\S+', item):
            raise ValueError('Use a DOI beginning with 10. or https://doi.org/.')
        if key == 'standard_reference' and item and _FORBIDDEN_ORDINAL_RE.search(item):
            raise ValueError('Extraction ordinals and PDF page indices cannot be used as standard references.')


def _display(person):
    if person.get('literal'):
        return _text(person['literal'])
    parts = [_text(person.get('given')), _text(person.get('family'))]
    name = ' '.join(p for p in parts if p)
    return name + (', ' + _text(person['suffix']) if person.get('suffix') else '')


def _inverted(person):
    if person.get('literal'):
        return _display(person)
    name = _text(person.get('family'))
    if person.get('given'):
        name += ', ' + _text(person['given'])
    if person.get('suffix'):
        name += ', ' + _text(person['suffix'])
    return name


def _short_name(person):
    return _text(person.get('short') or person.get('family') or person.get('literal'))


def _join_names(people, mode='note'):
    if not people:
        return ''
    # CMOS 18, 13.23: bibliography lists up to six names (first three + et al.
    # beyond six). Credits after "edited/translated by" keep natural order;
    # only the first name at the entry's head is inverted. See the official
    # quick guide's chapter example and help-tools/what-s-new.html.
    bibliography = mode in ('bibliography', 'bibliography_inline')
    if mode in ('note', 'short') and len(people) > 2:
        return (_short_name(people[0]) if mode == 'short' else _display(people[0])) + ' et al.'
    shown = people[:3] if bibliography and len(people) > 6 else people
    names = [(_inverted(p) if i == 0 else _display(p)) if mode == 'bibliography' else _short_name(p) if mode == 'short' else _display(p) for i, p in enumerate(shown)]
    if bibliography and len(people) > 6:
        return ', '.join(names) + ', et al.'
    if len(names) == 1:
        return names[0]
    if len(names) == 2:
        return names[0] + (', and ' if mode == 'bibliography' else ' and ') + names[1]
    return ', '.join(names[:-1]) + ', and ' + names[-1]


def _name_candidates(work, role):
    meta = work.get('metadata', {})
    # Explicit acquisition roles remain candidates, with supplied name structure
    # preserved. A combined display credit does not establish any of these roles.
    key = {'author': 'authors', 'editor': 'editors', 'translator': 'translators'}.get(role)
    if key and isinstance(meta.get(key), list):
        return [copy.deepcopy(n) if isinstance(n, dict) else {'literal': _text(n)} for n in meta[key]
                if isinstance(n, dict) and _display(n) or not isinstance(n, dict) and _text(n)][:50]
    return [{'literal': _text(p['name'])} for p in work.get('contributors', []) if p.get('role') == role and _text(p.get('name')) and _text(p.get('name')).lower() != 'unknown'][:50]


def _annotation(edits, target, derived=None):
    """Source bylines supply a base; durable corrections win field by field."""
    event = copy.deepcopy(derived or {})
    curated = edits.get((target, 'bibliography'), {})
    if not event:
        return curated, copy.deepcopy(curated.get('value', {}))
    event.setdefault('field_events', {})
    for field in event.get('value', {}):
        event['field_events'].setdefault(field, {key: value for key, value in event.items() if key not in ('value', 'field_events')})
    for field, value in curated.get('value', {}).items():
        event.setdefault('value', {})[field] = copy.deepcopy(value)
        event['field_events'][field] = copy.deepcopy(curated.get('field_events', {}).get(field, curated))
    return event, copy.deepcopy(event.get('value', {}))


def _verified(event, field):
    origin = event.get('field_events', {}).get(field, event)
    return origin.get('status') == 'confirmed' and bool(origin.get('evidence'))


def _provenance(event, field, fallback=None):
    source = event.get('field_events', {}).get(field, event)
    if field in event.get('value', {}):
        return {'origin': source.get('origin', 'curation'), 'status': source.get('status', 'provisional'), 'evidence': _text(source.get('evidence'), 4000), 'annotation_id': source.get('id'), 'target_id': source.get('target_id')}
    return {'origin': 'acquisition_catalog', 'status': 'candidate', 'evidence': _text(fallback, 4000)}


def _format_page_labels(pages):
    if all(p.isdecimal() for p in pages) and [int(p) for p in pages] == sorted(int(p) for p in pages):
        runs = []
        for page in pages:
            if runs and int(page) == int(runs[-1][-1]) + 1:
                runs[-1].append(page)
            else:
                runs.append([page])
        value = ', '.join(run[0] if len(run) == 1 else run[0] + '–' + run[-1] for run in runs)
        if len(value) <= 500:
            return value
    return ', '.join(pages[:20])[:500]


PDF_PAGE_EVIDENCE_ORIGINS = frozenset({
    'pdf_page_labels',
    'pdf_printed_folio',
    'pdf_page_evidence',
    'mixed_epub_pdf_partial',
})


_UNSET = object()


def _ocr_citation_assessment(block_rows, review, warnings, *, precomputed=_UNSET):
    """Record OCR provenance and flag low-confidence spans across all cited blocks."""
    if precomputed is _UNSET:
        from .pdf_ocr import summarize_blocks_ocr

        blocks = (
            block_records.decode_block_row(raw) if (hasattr(raw, 'keys') and 'data' in raw.keys()) else raw
            for raw in block_rows
        )
        info = summarize_blocks_ocr(blocks)
    else:
        info = precomputed
    if not info:
        return None
    if info['low_confidence']:
        review.append('ocr.low_confidence')
        if info.get('low_confidence_text', bool(info.get('low_confidence_block_count'))):
            min_c = info.get('min_text_confidence', info.get('min_confidence'))
            suffix = (
                f' (lowest confidence {int(round(min_c * 100))}%)'
                if isinstance(min_c, (int, float)) and not isinstance(min_c, bool)
                else ''
            )
            warnings.append(
                f'This cited passage contains low-confidence OCR text{suffix} from a scanned PDF; '
                'verify the exact wording against the original scan before quoting or submitting.'
            )
        if info.get('low_confidence_folio'):
            fc = info.get('min_folio_confidence')
            fsuffix = (
                f' (confidence {int(round(fc * 100))}%)'
                if isinstance(fc, (int, float)) and not isinstance(fc, bool)
                else ''
            )
            warnings.append(
                f'A printed page folio on an affected page came from low-confidence OCR{fsuffix}; '
                'verify the printed page number against the original scanned PDF.'
            )
    else:
        warnings.append(
            'Text in this cited passage was recognized on-device via OCR; '
            'verify exact wording against the original scanned PDF before quoting.'
        )
    return info


def _merge_component_ocr(components):
    infos = [c.get('ocr') for c in components if isinstance(c.get('ocr'), dict) and c['ocr'].get('has_ocr')]
    if not infos:
        return None
    confs = [float(i['min_confidence']) for i in infos if isinstance(i.get('min_confidence'), (int, float)) and not isinstance(i.get('min_confidence'), bool)]
    text_confs = [float(i['min_text_confidence']) for i in infos if isinstance(i.get('min_text_confidence'), (int, float)) and not isinstance(i.get('min_text_confidence'), bool)]
    folio_confs = [float(i['min_folio_confidence']) for i in infos if isinstance(i.get('min_folio_confidence'), (int, float)) and not isinstance(i.get('min_folio_confidence'), bool)]
    low_pages = list(dict.fromkeys(p for i in infos for p in i.get('low_confidence_pages', [])))
    low_ids = list(dict.fromkeys(bid for i in infos for bid in i.get('low_confidence_block_ids', [])))
    low_text = any(bool(i.get('low_confidence_text', bool(i.get('low_confidence_block_count')))) for i in infos)
    low_folio = any(bool(i.get('low_confidence_folio')) for i in infos)
    return {
        'has_ocr': True,
        'ocr_block_count': sum(int(i.get('ocr_block_count', 0)) for i in infos),
        'low_confidence': bool(low_text or low_folio or any(bool(i.get('low_confidence')) for i in infos)),
        'low_confidence_text': low_text,
        'low_confidence_block_count': sum(int(i.get('low_confidence_block_count', 0)) for i in infos),
        'low_confidence_block_ids': low_ids[:20],
        'low_confidence_pages': low_pages[:20],
        'low_confidence_folio': low_folio,
        'min_confidence': round(min(confs), 3) if confs else None,
        'min_text_confidence': round(min(text_confs), 3) if text_confs else None,
        'min_folio_confidence': round(min(folio_confs), 3) if folio_confs else None,
        'engines': sorted({e for i in infos for e in i.get('engines', [])}),
        'recognition_levels': sorted({lv for i in infos for lv in i.get('recognition_levels', [])}),
    }


_LOCATOR_LABELS = {
    'page': '',
    'standard_reference': '',
    'chapter': 'chap. ',
    'section': 'sec. ',
    'paragraph': 'para. ',
    'verse': '',
}


def locator_rung(locator_type):
    if locator_type == 'page':
        return 'printed_page'
    if locator_type in ('standard_reference', 'verse'):
        return 'standard_reference'
    if locator_type in ('chapter', 'section', 'paragraph'):
        return 'chapter_or_section'
    return 'unavailable'


def _format_override_locator(override):
    validate_locator(override)
    if isinstance(override, str):
        val = _text(override, 500)
        return {
            'type': 'section',
            'value': val,
            'verified': False,
            'origin': 'supplied_override',
            'origin_label': 'Supplied locator (unverified)',
            'rung': 'chapter_or_section',
            'evidence': '',
            'display': val,
            'ladder_reason': 'Supplied locator override (unverified text).',
        }
    loc_type = override['type']
    val = _text(override['value'], 500)
    rung = locator_rung(loc_type)
    verified = bool(override.get('verified', False))
    result = {
        **override,
        'value': val,
        'origin': 'supplied_override',
        'rung': rung,
        'origin_label': (
            'Supplied printed page'
            if loc_type == 'page'
            else 'Standard reference'
            if rung == 'standard_reference'
            else 'Supplied chapter or section'
        ),
        'display': _LOCATOR_LABELS[loc_type] + val,
        'ladder_reason': (
            f'Locator rung {1 if rung == "printed_page" else 2 if rung == "standard_reference" else 3} '
            f'({rung.replace("_", " ")}): uses supplied {"verified " if verified else "unverified "}locator.'
        ),
    }
    return result


def resolve_locator_ladder(
    lib,
    block_rows,
    section,
    *,
    explicit_override=None,
    bib_locator=None,
    bib_standard_reference=None,
    bib_standard_reference_verified=False,
    bib_standard_reference_evidence='',
    warnings=None,
    work_id=None,
    edition_id=None,
    source_hashes=None,
    witness_targets=None,
    selection_extent=False,
    work=None,
    edits=None,
):
    """Resolve the best citation locator: printed page -> standard reference -> chapter/section."""
    if warnings is None:
        warnings = []
    pages = []
    epub_rejected_label = False
    epub_partial = False
    pdf_labels = []
    pdf_sources = set()
    pdf_pages = []
    pdf_has_conflict = False
    pdf_rejected_label = False
    has_pdf_blocks = False
    pdf_has_unlabelled = False
    non_pdf_unlabelled = False
    block_std_refs = []

    for raw in block_rows:
        block = block_records.decode_block_row(raw)
        # A terminal marker announces the next page but is not content on it.
        # Following text/image blocks inherit its label and count normally.
        if block.get('kind') == 'pagebreak':
            continue
        suffix = Path(block.get('path', '')).suffix.lower()
        loc = block.get('locator') or {}
        raw_std = _text(loc.get('standard_reference'), 500)
        if raw_std and not _FORBIDDEN_ORDINAL_RE.search(raw_std) and raw_std not in block_std_refs:
            block_std_refs.append(raw_std)
        # extractor v2 locator.page means an explicit EPUB marker, never Word layout or PDF index.
        epub_page = _text(loc.get('page'), 100) if suffix == '.epub' and loc.get('page') else ''
        if epub_page:
            if FORBIDDEN_PAGE_LABEL_RE.search(epub_page):
                epub_rejected_label = True
                epub_partial = True
                non_pdf_unlabelled = True
            elif epub_page not in pages:
                pages.append(epub_page)
        elif suffix == '.epub':
            has_substantive_content = bool(_text(block.get('text'))) or bool(block.get('image_refs'))
            if has_substantive_content and (pages or block.get('kind') != 'heading'):
                epub_partial = True
            non_pdf_unlabelled = True
        elif suffix == '.pdf':
            has_pdf_blocks = True
            pdf_idx = loc.get('pdf_page')
            if isinstance(pdf_idx, int) and not isinstance(pdf_idx, bool) and pdf_idx not in pdf_pages:
                pdf_pages.append(pdf_idx)
            ev = loc.get('printed_page_evidence')
            if isinstance(ev, dict) and _text(ev.get('label'), 100):
                label = _text(ev['label'], 100)
                if FORBIDDEN_PAGE_LABEL_RE.search(label):
                    pdf_rejected_label = True
                    pdf_has_unlabelled = True
                    continue
                if label not in pdf_labels:
                    pdf_labels.append(label)
                if ev.get('source') in ('pdf_page_labels', 'printed_folio'):
                    pdf_sources.add(ev['source'])
                if ev.get('conflict'):
                    pdf_has_conflict = True
            else:
                pdf_has_unlabelled = True
        else:
            non_pdf_unlabelled = True

    if epub_rejected_label:
        warnings.append(
            'Ignored an EPUB page marker that refers to an index or layout position rather than a printed page.'
        )
    if pdf_rejected_label:
        warnings.append(
            'Ignored a PDF page label that refers to a PDF page index or layout position rather than a printed page.'
        )

    active_witness = None
    witness_warning = None
    if lib is not None and work_id and source_hashes and witness_targets:
        from . import page_witness
        active_witness, witness_warning = page_witness.resolve_target_witness(
            lib,
            work_id=work_id,
            edition_id=edition_id,
            source_hashes=source_hashes,
            targets=witness_targets,
            work=work,
            edits=edits,
        )
        if witness_warning == 'stale_witness':
            warnings.append(
                'A previously recorded page witness for this target does not match the current source file version and was not applied.'
            )
        elif witness_warning == 'edition_mismatch':
            warnings.append(
                'A previously recorded page witness no longer matches the current edition metadata and was not applied.'
            )
        elif witness_warning == 'witness_store_unreadable':
            warnings.append(
                'Recorded page witnesses could not be loaded; verify page witness state before relying on this locator.'
            )

    if explicit_override is not None:
        result = _format_override_locator(explicit_override)
        if pdf_pages and 'pdf_pages' not in result:
            result['pdf_pages'] = pdf_pages[:20]
        if result['rung'] != 'printed_page' and (pages or active_witness is not None):
            warnings.append(
                'Previewing a non-page locator while printed page evidence is available on this source; prefer printed pages when available.'
            )
        return result

    parsed_bib_locator = None
    if bib_locator is not None:
        parsed_bib_locator = _format_override_locator(bib_locator)

    # For selections, exact source markers or selection-specific witnesses take precedence
    # over an inherited section/passage bibliography locator range.
    if not selection_extent and parsed_bib_locator is not None and parsed_bib_locator['type'] == 'page' and parsed_bib_locator.get('verified') is True:
        warnings.append(
            'Locator rung 1 (printed page): uses verified printed page curation checked against this edition.'
        )
        if pdf_pages and 'pdf_pages' not in parsed_bib_locator:
            parsed_bib_locator['pdf_pages'] = pdf_pages[:20]
        return parsed_bib_locator

    if pages:
        value = _format_page_labels(pages)
        if has_pdf_blocks:
            warnings.append(
                'This passage spans both EPUB page markers and PDF blocks; printed page coverage '
                'is incomplete and requires verification against both sources before submission.'
            )
            return {
                'type': 'page',
                'value': value,
                'display': value,
                'verified': False,
                'status': 'pending_verification',
                'origin': 'mixed_epub_pdf_partial',
                'origin_label': 'Partial source page markers (mixed EPUB/PDF)',
                'rung': 'printed_page',
                'ladder_reason': 'Locator rung 1 (printed page, incomplete): explicit EPUB page markers cover only the EPUB portion of a mixed EPUB/PDF passage.',
                'evidence': (
                    'Explicit EPUB page labels cover only the EPUB portion of this mixed EPUB/PDF '
                    'passage; PDF blocks lack verified printed page numbers.'
                ),
                'source_labels': pages[:20],
                'pdf_pages': pdf_pages[:20],
                'partial_coverage': True,
            }
        if epub_partial:
            warnings.append(
                'This passage includes unlabelled text or an ignored layout marker alongside explicit EPUB page markers; '
                'printed page coverage is incomplete and requires verification before submission.'
            )
            return {
                'type': 'page',
                'value': value,
                'display': value,
                'verified': False,
                'status': 'pending_verification',
                'origin': 'epub_page_markers_partial',
                'origin_label': 'Partial source page markers',
                'rung': 'printed_page',
                'ladder_reason': 'Locator rung 1 (printed page, incomplete): explicit EPUB page markers cover only part of the selected passage.',
                'evidence': (
                    'Explicit EPUB page labels cover only part of this passage; unlabelled content or ignored '
                    'layout markers require verification against the printed copy.'
                ),
                'source_labels': pages[:20],
                'partial_coverage': True,
            }
        warnings.append(
            'Locator rung 1 (printed page): uses explicit source page markers from this copy, rather than extraction ordinals or reflowed screen positions.'
        )
        return {
            'type': 'page',
            'value': value,
            'display': value,
            'verified': True,
            'origin': 'source_page_markers',
            'origin_label': 'Source page markers',
            'rung': 'printed_page',
            'ladder_reason': 'Locator rung 1 (printed page): explicit source page markers attached to the selected text.',
            'evidence': 'Explicit EPUB page labels attached to the selected passage; not reflow or extraction ordinals.',
            'source_labels': pages[:20],
        }

    witness_is_direct_selection = bool(
        selection_extent and active_witness is not None and active_witness.get('target_scope') == 'selection'
    )
    if selection_extent and not witness_is_direct_selection and parsed_bib_locator is not None and parsed_bib_locator['type'] == 'page' and parsed_bib_locator.get('verified') is True:
        warnings.append(
            'Locator rung 1 (printed page): uses verified printed page curation checked against this edition.'
        )
        if pdf_pages and 'pdf_pages' not in parsed_bib_locator:
            parsed_bib_locator['pdf_pages'] = pdf_pages[:20]
        return parsed_bib_locator

    if active_witness is not None:
        from . import page_witness
        witness_summary = page_witness.public_witness_summary(active_witness)
        w_page = witness_summary['page']
        warnings.append(
            'Locator rung 1 (printed page): uses a recorded same-edition page witness rather than source page markers in this copy; verify the witness identity, edition evidence, and check date before submission.'
        )
        return {
            'type': 'page',
            'value': w_page,
            'display': w_page,
            'verified': True,
            'origin': 'page_witness',
            'origin_label': 'Page witness',
            'rung': 'printed_page',
            'ladder_reason': (
                f"Locator rung 1 (printed page): same-edition page witness “{witness_summary['witness_identity']}” "
                f"checked by {witness_summary['checked_by']} on {witness_summary['checked_at']}."
            ),
            'evidence': (
                f"Page witness ({witness_summary['witness_identity']}, checked by {witness_summary['checked_by']} "
                f"on {witness_summary['checked_at']}): {witness_summary['edition_evidence']}"
            ),
            'witness': witness_summary,
            **({'pdf_pages': pdf_pages[:20]} if pdf_pages else {}),
        }

    if selection_extent and parsed_bib_locator is not None and parsed_bib_locator['type'] == 'page' and parsed_bib_locator.get('verified') is True:
        warnings.append(
            'Locator rung 1 (printed page): uses verified printed page curation checked against this edition.'
        )
        if pdf_pages and 'pdf_pages' not in parsed_bib_locator:
            parsed_bib_locator['pdf_pages'] = pdf_pages[:20]
        return parsed_bib_locator

    if pdf_labels:
        value = _format_page_labels(pdf_labels)
        if pdf_sources == {'pdf_page_labels'}:
            origin = 'pdf_page_labels'
            source_desc = 'PDF page labels'
            origin_label = 'PDF page labels (pending verification)'
        elif pdf_sources == {'printed_folio'}:
            origin = 'pdf_printed_folio'
            source_desc = 'detected printed folios'
            origin_label = 'Detected printed folios (pending verification)'
        else:
            origin = 'pdf_page_evidence'
            source_desc = 'PDF page labels and detected printed folios'
            origin_label = 'PDF page labels and detected printed folios (pending verification)'
        evidence_text = (
            f'Unverified printed page evidence from {source_desc} (pending verification; distinct from '
            'PDF page indices). Verify against the printed page before citing.'
        )
        warnings.append(
            f'Printed page locator comes from {source_desc} and is pending verification against the '
            'source copy before submission.'
        )
        warnings.append(
            'Locator rung 1 (printed page, pending verification): uses unverified PDF printed page evidence rather than raw PDF page indices.'
        )
        if pdf_has_conflict:
            warnings.append(
                'PDF page labels and detected printed folios disagreed on at least one page in this '
                'span; verify the actual printed page.'
            )
        partial_coverage = pdf_has_unlabelled or non_pdf_unlabelled
        if partial_coverage:
            warnings.append(
                'Printed page evidence covers only part of this span; verify complete printed page '
                'numbers against the PDF.'
            )
        return {
            'type': 'page',
            'value': value,
            'display': value,
            'verified': False,
            'status': 'pending_verification',
            'origin': origin,
            'origin_label': origin_label,
            'rung': 'printed_page',
            'ladder_reason': f'Locator rung 1 (printed page, pending verification): {source_desc}.',
            'evidence': evidence_text,
            'source_labels': pdf_labels[:20],
            'pdf_pages': pdf_pages[:20],
            **({'has_conflict': True} if pdf_has_conflict else {}),
            **({'partial_coverage': True} if partial_coverage else {}),
        }

    if parsed_bib_locator is not None and parsed_bib_locator['type'] == 'page':
        warnings.append(
            'Locator rung 1 (printed page, unverified): uses an unverified printed page candidate; verify against the source copy or a same-edition page witness.'
        )
        if pdf_pages and 'pdf_pages' not in parsed_bib_locator:
            parsed_bib_locator['pdf_pages'] = pdf_pages[:20]
        return parsed_bib_locator

    # Rung 2: Standard reference (when no printed page or witness is available)
    if parsed_bib_locator is not None and parsed_bib_locator['rung'] == 'standard_reference':
        if parsed_bib_locator.get('verified'):
            warnings.append(
                'Locator rung 2 (standard reference): no printed page markers or page witness are available for this copy, so this citation uses an edition-independent standard reference.'
            )
        else:
            warnings.append(
                'Locator rung 2 (standard reference, unverified): no printed page markers or page witness are available for this copy; verify this standard reference against the source text and numbering convention before submission.'
            )
        if pdf_pages and 'pdf_pages' not in parsed_bib_locator:
            parsed_bib_locator['pdf_pages'] = pdf_pages[:20]
        return parsed_bib_locator

    cleaned_bib_std = _text(bib_standard_reference, 500)
    if cleaned_bib_std and not _FORBIDDEN_ORDINAL_RE.search(cleaned_bib_std):
        if bib_standard_reference_verified:
            warnings.append(
                'Locator rung 2 (standard reference): no printed page markers or page witness are available for this copy, so this citation uses an edition-independent standard reference.'
            )
        else:
            warnings.append(
                'Locator rung 2 (standard reference, unverified): no printed page markers or page witness are available for this copy; verify this standard reference against the source text and numbering convention before submission.'
            )
        return {
            'type': 'standard_reference',
            'value': cleaned_bib_std,
            'display': cleaned_bib_std,
            'verified': bool(bib_standard_reference_verified),
            'origin': 'standard_reference',
            'origin_label': 'Standard reference',
            'rung': 'standard_reference',
            'ladder_reason': 'Locator rung 2 (standard reference): no printed page or page witness is available; uses recorded standard reference.',
            'evidence': _text(bib_standard_reference_evidence, 4000) or 'Standard reference recorded for this target.',
            **({'pdf_pages': pdf_pages[:20]} if pdf_pages else {}),
        }

    section_std_ref = _text(section.get('standard_reference'), 500)
    if section_std_ref and _FORBIDDEN_ORDINAL_RE.search(section_std_ref):
        section_std_ref = ''
    if block_std_refs or section_std_ref:
        ref_val = ', '.join(block_std_refs[:20])[:500] if block_std_refs else section_std_ref
        warnings.append(
            'Locator rung 2 (standard reference, unverified): no printed page markers or page witness are available for this copy; verify this standard reference against the source text and numbering convention before submission.'
        )
        return {
            'type': 'standard_reference',
            'value': ref_val,
            'display': ref_val,
            'verified': False,
            'origin': 'standard_reference',
            'origin_label': 'Standard reference (source metadata, unverified)',
            'rung': 'standard_reference',
            'ladder_reason': 'Locator rung 2 (standard reference): no printed page or page witness is available; uses source-derived standard reference.',
            'evidence': 'Source-derived standard reference; verify numbering convention against the source text.',
            **({'pdf_pages': pdf_pages[:20]} if pdf_pages else {}),
        }

    # Rung 3: Chapter or section (when neither printed page nor standard reference is available)
    if parsed_bib_locator is not None:
        warnings.append(
            'Locator rung 3 (chapter or section): neither a printed page (or page witness) nor a standard reference is available for this copy, so this citation falls back to chapter or section identification.'
        )
        if pdf_pages and 'pdf_pages' not in parsed_bib_locator:
            parsed_bib_locator['pdf_pages'] = pdf_pages[:20]
        return parsed_bib_locator

    heading = _text(section.get('title'), 500)
    if heading and not _BAD_HEADINGS.fullmatch(heading) and len(heading) < 300:
        if has_pdf_blocks:
            warnings.append(
                'No printed page label or folio was detected in this PDF; PDF page indices are not '
                'printed pages. This citation uses the indexed section heading; verify that heading '
                'in the source before submission.'
            )
        else:
            warnings.append('No fixed page marker is available. This citation uses the indexed section heading; verify that heading in the source before submission.')
        warnings.append(
            'Locator rung 3 (chapter or section): neither a printed page (or page witness) nor a standard reference is available for this copy, so this citation falls back to chapter or section identification.'
        )
        is_chapter = section.get('structure_role') == 'chapter'
        loc_type = 'chapter' if is_chapter else 'section'
        display = (
            ('“' + heading + '”' if heading.casefold().startswith('chapter ') else 'chap. “' + heading + '”')
            if is_chapter
            else ('sec. “' + heading + '”')
        )
        return {
            'type': loc_type,
            'value': heading,
            'display': display,
            'verified': False,
            'origin': 'indexed_heading',
            'origin_label': 'Chapter or section heading',
            'rung': 'chapter_or_section',
            'ladder_reason': 'Locator rung 3 (chapter or section): no printed page, page witness, or standard reference is available; falls back to indexed heading.',
            'evidence': 'Source-derived heading; may be provisional or broader than the quoted passage.',
            **({'pdf_pages': pdf_pages[:20]} if pdf_pages else {}),
        }

    if has_pdf_blocks:
        warnings.append(
            'No printed page label, folio, or section locator is recorded for this PDF. Extraction '
            'blocks, Word layout pages, and PDF page indices are not scholarly page numbers.'
        )
    else:
        warnings.append('No reliable page or section locator is recorded. Extraction blocks and Word layout pages are not scholarly page numbers.')
    warnings.append(
        'Locator rung unavailable: no printed page, page witness, standard reference, or chapter/section heading is available. Extraction ordinals and reflowed screen positions are never used as citation locators.'
    )
    return {
        'type': None,
        'value': None,
        'display': '',
        'verified': False,
        'origin': 'unavailable',
        'origin_label': 'Unavailable',
        'rung': 'unavailable',
        'ladder_reason': 'Locator rung unavailable: no printed page, page witness, standard reference, or chapter/section heading is available.',
        'evidence': '',
        **({'pdf_pages': pdf_pages[:20]} if pdf_pages else {}),
    }


def _locator(lib, row, block_rows, section, override, warnings, *, explicit_override=None, bib_standard_reference=None, bib_standard_reference_verified=False, bib_standard_reference_evidence='', work_id=None, edition_id=None, source_hashes=None, witness_targets=None, selection_extent=False, work=None, edits=None):
    return resolve_locator_ladder(
        lib,
        block_rows,
        section,
        explicit_override=explicit_override,
        bib_locator=override,
        bib_standard_reference=bib_standard_reference,
        bib_standard_reference_verified=bib_standard_reference_verified,
        bib_standard_reference_evidence=bib_standard_reference_evidence,
        warnings=warnings,
        work_id=work_id,
        edition_id=edition_id,
        source_hashes=source_hashes,
        witness_targets=witness_targets,
        selection_extent=selection_extent,
        work=work,
        edits=edits,
    )


def _sentence(text):
    return text.rstrip(' .') + '.'


def _render(data, mode='plain'):
    def escape(value):
        value = str(value)
        if mode == 'html':
            return html.escape(value)
        if mode == 'markdown':
            return re.sub(r'([\\`*_\[\]<>])', r'\\\1', value)
        return value
    def title(value):
        value = escape(value)
        return '<i>' + value + '</i>' if mode == 'html' else '*' + value + '*' if mode == 'markdown' else value
    def quoted(value):
        return '“' + escape(value).replace('“', '‘').replace('”', '’') + '”'
    if data['type'] == 'scripture':
        reference = escape(data['locator']['value'] or '[biblical reference unverified]')
        translation = escape(data.get('bible_translation') or '[translation unverified]')
        short_translation = escape(data.get('bible_translation_short') or data.get('bible_translation') or '[translation unverified]')
        return {'full_note': _sentence(reference + ' (' + translation + ')'),
                'short_note': _sentence(reference + ' (' + short_translation + ')'),
                'bibliography': ''}
    authors = data['authors']; editors = data['editors']; translators = data['translators']
    creator_role = ''
    creators = authors
    if not creators and data['type'] == 'book':
        if editors:
            creators = editors; creator_role = 'eds.' if len(editors) > 1 else 'ed.'
        elif translators:
            creators = translators; creator_role = 'trans.'
    lead = escape(_join_names(creators))
    bib_lead = escape(_join_names(creators, 'bibliography'))
    short_lead = escape(_join_names(creators, 'short'))
    if creator_role:
        lead += ', ' + creator_role; bib_lead += ', ' + creator_role
    if data['type'] != 'book':
        note = (lead + ', ' if lead else '') + quoted(data['contribution_title']) + ', in ' + title(data['title'])
        short = (short_lead + ', ' if short_lead else '') + quoted(data['contribution_short_title'])
        bib = (_sentence(bib_lead) + ' ' if bib_lead else '') + _sentence(quoted(data['contribution_title'])) + ' In ' + title(data['title'])
        if editors:
            note += ', ed. ' + escape(_join_names(editors))
            bib += ', edited by ' + escape(_join_names(editors, 'bibliography_inline'))
    else:
        note = (lead + ', ' if lead else '') + title(data['title'])
        short = (short_lead + ', ' if short_lead else '') + title(data['short_title'])
        bib = (_sentence(bib_lead) + ' ' if bib_lead else '') + title(data['title'])
        if authors and editors:
            note += ', ed. ' + escape(_join_names(editors))
            bib = _sentence(bib) + ' Edited by ' + escape(_join_names(editors, 'bibliography_inline'))
    if translators and creator_role != 'trans.':
        note += ', trans. ' + escape(_join_names(translators))
        bib = _sentence(bib) + ' Translated by ' + escape(_join_names(translators, 'bibliography_inline'))
    if data.get('edition'):
        note += ', ' + escape(data['edition'])
        bib = _sentence(bib) + ' ' + escape(data['edition'])
    if data.get('volume'):
        vol = 'vol. ' + escape(data['volume'])
        if data.get('volume_title'):
            vol += ', ' + title(data['volume_title'])
        note += ', ' + vol; bib = _sentence(bib) + ' ' + vol[0].upper() + vol[1:]
    publication = escape(data['publisher']) + ', ' + escape(data['year'])
    note += ' (' + publication + ')'
    bib = _sentence(bib) + ' ' + publication
    if data['locator']['display']:
        note += ', ' + escape(data['locator']['display'])
        short += ', ' + escape(data['locator']['display'])
    if data['access']:
        note += ', ' + escape(data['access'])
        bib = _sentence(bib) + ' ' + escape(data['access'])
    return {key: re.sub(r'”([,.])', r'\1”', _sentence(value)) for key, value in [('full_note', note), ('short_note', short), ('bibliography', bib)]}


def _cite_scripture(lib, passage_id, row, block_rows, section, work, cat,
                    event, bibliography, warnings, locator, target_id,
                    *, ocr_info_override=_UNSET):
    """Cite Bible text by reference and version, never by a commentary author."""
    missing = []; review = []; provenance = {}
    for field in ('type', 'scripture_scope', 'bible_translation'):
        provenance['section.' + field] = _provenance(event, field)
        if not bibliography.get(field):
            missing.append('section.' + field)
        elif not _verified(event, field):
            review.append('section.' + field)
    short_translation = _text(bibliography.get('bible_translation_short'))
    if short_translation:
        provenance['section.bible_translation_short'] = _provenance(event, 'bible_translation_short')
        if not _verified(event, 'bible_translation_short'):
            review.append('section.bible_translation_short')
            short_translation = ''
    if bibliography.get('scripture_scope') != 'text_only':
        review.append('section.scripture_scope')
        warnings.append('This target is not verified as Scripture text only. Separate commentary, quotations, and translation notes before treating this as a citation of the complete passage.')
    chosen = locator if locator is not None else bibliography.get('locator')
    resolved = _locator(
        lib,
        row,
        block_rows[:2000],
        section,
        None,
        warnings,
        explicit_override=chosen,
    )
    if not resolved.get('value'):
        missing.append('locator')
    if resolved.get('type') != 'verse' or not re.search(r'\S.*\s+\d+:\d+', resolved.get('value') or ''):
        review.append('locator')
        warnings.append('Scripture requires its biblical book, chapter, and verse; a page, heading, or extraction position is not sufficient.')
    if not resolved.get('verified'):
        review.append('locator')
    if locator is None:
        provenance['section.locator'] = _provenance(event, 'locator')
        if bibliography.get('locator') and not _verified(event, 'locator'):
            review.append('locator')
    if len(block_rows) > 2000:
        review.append('locator.coverage')
        warnings.append('The passage exceeds the source-block inspection limit; verify complete reference coverage.')
    ocr_info = _ocr_citation_assessment(block_rows, review, warnings, precomputed=ocr_info_override)
    meta = work.get('metadata', {})
    files = [cat['files'][fid] for fid in json.loads(row['data'])['file_ids']]
    data = {'type': 'scripture', 'title': work.get('title'),
            'authors': [], 'editors': [], 'translators': [],
            'bible_translation': _text(bibliography.get('bible_translation')),
            'bible_translation_short': short_translation,
            'scripture_scope': bibliography.get('scripture_scope'), 'locator': resolved,
            'container_title': work.get('title')}
    versions = [{'file_id': f['id'], 'sha256': f.get('sha256'), 'path': f['path']} for f in files[:20]]
    identity = {'work_id': work['id'], 'edition_id': work.get('edition_id'),
                'section_id': section['id'], 'passage_id': passage_id,
                'source_hashes': [f.get('sha256') for f in files], 'locator': resolved, 'style': STYLE}
    citation_id = 'citation_' + hashlib.sha256(json.dumps(identity, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:24]
    warnings.append('Scripture is normally cited by biblical book, chapter, verse, and translation in text or notes, without a separate bibliography entry. Cite study notes and commentary separately. Course-specific instructions can override this convention.')
    return {'citation_id': citation_id, 'style': STYLE, 'style_name': STYLE_NAME, **_render(data),
            'html': _render(data, 'html'), 'markdown': _render(data, 'markdown'),
            'ready': not missing and not review, 'needs_review': bool(missing or review),
            'metadata_scope': 'passage' if target_id == passage_id else 'section',
            'contribution_target_id': target_id, 'bibliography_required': False,
            'missing_fields': list(dict.fromkeys(missing)), 'review_fields': list(dict.fromkeys(review)),
            'warnings': list(dict.fromkeys(warnings))[:30], 'locator': resolved, 'metadata': data,
            'attribution': _text(section.get('attribution'), 2000), 'provenance': provenance,
            'source_identity': {**identity, 'files': versions, 'generation': lib._active().get('generation')},
            'links': {'local_passage': local_base_url(lib) + '/read/' + passage_id,
                      'local_citation': local_base_url(lib) + '/cite/' + passage_id,
                      'source_files': [f['path'] for f in files[:20]], 'canonical': None,
                      'acquisition': _url(meta.get('source_url')), 'style_guidance': RULE_URLS + [
                          'https://guides.lib.monash.edu/chicago-18-a-notes/ancient-and-sacred-sources',
                          'https://libguides.princeton.edu/religion/citingsacredtexts']},
            'schema': SCHEMA,
            **({'ocr': ocr_info} if ocr_info else {})}


def cite_passage(lib, passage_id, locator=None, segment_id=None, *, _include_warning_provenance=False):
    """Select a complete passage, or one explicitly bounded source component."""
    from .passage_segments import segments_for_passage, segment_conflict
    _, edits = lib._effective(lib._catalog())
    event = edits.get((passage_id, 'segments'))
    if not event:
        if segment_id:
            raise ValueError('This passage has no recorded source components.')
        result = _cite_passage(lib, passage_id, locator)
        if _include_warning_provenance:
            result['_segment_warning_notes'] = []
        return result
    # read() performs source freshness checks before any component is cited.
    lib.read(passage_id, context=0, max_chars=500)
    with lib._db() as db:
        row = db.execute('SELECT * FROM passages WHERE id=?', (passage_id,)).fetchone()
        blocks = block_records.blocks_in_range(db, row['work_id'], row['first_ordinal'], row['last_ordinal'])
    segments = segments_for_passage(passage_id, edits, blocks)
    if not segments:
        warning = segment_conflict(passage_id, edits) or 'Source components are unavailable; recheck their recorded boundaries.'
        if segment_id:
            raise ValueError('This source component is withheld. ' + warning)
        result = _cite_passage(lib, passage_id, locator)
        result['warnings'] = list(dict.fromkeys([*result['warnings'], warning]))
        result['review_fields'] = list(dict.fromkeys([*result['review_fields'], 'component.user_correction']))
        result.update(ready=False, needs_review=True)
        if _include_warning_provenance:
            result['_segment_warning_notes'] = []
        return result
    if segment_id:
        segment = next((item for item in segments if item['segment_id'] == segment_id), None)
        if segment is None:
            raise ValueError('Unknown source component for this passage.')
        return _component_citation(
            lib,
            passage_id,
            segment,
            locator,
            _include_warning_provenance=_include_warning_provenance,
        )
    components = [
        _component_citation(lib, passage_id, segment, _include_warning_provenance=_include_warning_provenance)
        for segment in segments
    ]
    if len(components) == 1:
        return components[0]
    result = copy.deepcopy(components[0])
    mixed_ocr = _merge_component_ocr(components)
    mixed_review = ['choose_component']
    mixed_warnings = ['This passage contains separately credited material. Choose the Scripture, commentary, or other component you actually used; there is no single citation for all of it.']
    if mixed_ocr and mixed_ocr['low_confidence']:
        mixed_review.append('ocr.low_confidence')
        if mixed_ocr.get('low_confidence_text', True):
            mixed_warnings.append('One or more components in this passage contain low-confidence OCR text; verify exact wording against the original scanned PDF.')
        if mixed_ocr.get('low_confidence_folio'):
            mixed_warnings.append('A printed page folio on one or more components came from low-confidence OCR; verify the printed page against the original scanned PDF.')
    result.update(full_note='', short_note='', bibliography='',
                  html={'full_note':'','short_note':'','bibliography':''},
                  markdown={'full_note':'','short_note':'','bibliography':''},
                  ready=False, needs_review=True, metadata_scope='passage',
                  metadata={'type':'mixed','authors':[],'editors':[],'translators':[]},
                  attribution='Multiple source components; choose the text you are citing',
                  missing_fields=[], review_fields=mixed_review,
                  component_citations=components,
                  warnings=mixed_warnings,
                  locator={'type':None,'value':None,'display':'','verified':False,'origin':'unavailable','origin_label':'Unavailable','rung':'unavailable'},
                  bibliography_required=False)
    if _include_warning_provenance:
        result['_segment_warning_notes'] = []
    if mixed_ocr:
        result['ocr'] = mixed_ocr
    else:
        result.pop('ocr', None)
    result.pop('segment_id', None); result.pop('text_type', None)
    result['source_identity'].pop('segment_id', None)
    result['source_identity'].pop('source_block_ids', None)
    result['links']['local_citation'] = local_base_url(lib) + '/cite/' + passage_id
    result['citation_id'] = 'citation_' + hashlib.sha256(json.dumps(result['source_identity'], sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:24]
    return result


def _component_citation(lib, passage_id, segment, locator=None, *, _include_warning_provenance=False):
    result = _cite_passage(lib, passage_id, locator, _segment=segment)
    result.update(segment_id=segment['segment_id'], text_type=segment['text_type'], metadata_scope='segment')
    result['excerpt'] = '\n'.join(block.get('text','') for block in segment['blocks'])[:500]
    if segment['text_type'] == 'unknown' or 'unverified' in segment['attribution'].lower():
        result['review_fields'].append('component.attribution')
        result.update(ready=False, needs_review=True)
        result['warnings'].append('This component still has an unresolved source type or credit; inspect the recorded evidence before citing it.')
    result['source_identity'].update(segment_id=segment['segment_id'],
                                     source_block_ids=[block['id'] for block in segment['blocks']])
    result['citation_id'] = 'citation_' + hashlib.sha256(json.dumps(result['source_identity'], sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:24]
    result['links']['local_citation'] += '?segment=' + segment['segment_id']
    if segment.get('notes'):
        result['warnings'].append(segment['notes'])
        if _include_warning_provenance:
            result['_segment_warning_notes'] = [segment['notes']]
    elif _include_warning_provenance:
        result['_segment_warning_notes'] = []
    return result


def _cite_passage(lib, passage_id, locator=None, _segment=None):
    """Return a citation draft plus evidence; never convert uncertainty into fact."""
    reading = lib.read(passage_id, context=0, max_chars=500)
    cat = lib._catalog(); effective, edits = lib._effective(cat)
    passage = reading['passage']; work = effective[passage['work_id']]
    ocr_precomputed = _UNSET
    with lib._db() as db:
        row = db.execute('SELECT * FROM passages WHERE id=?', (passage_id,)).fetchone()
        section_row = db.execute('SELECT data FROM sections WHERE id=?', (row['section_id'],)).fetchone()
        block_rows = [] if _segment else block_records.blocks_in_range(
            db, row['work_id'], row['first_ordinal'], row['last_ordinal'], limit=2001
        )
        if _segment is None and len(block_rows) > 2000:
            # Inspect OCR provenance across the entire passage (not truncated at 2,000 blocks)
            # in a single streaming pass so long OCR spans never hide low-confidence flags.
            from .pdf_ocr import summarize_blocks_ocr
            ocr_precomputed = summarize_blocks_ocr(
                block_records.iter_blocks_in_range(
                    db, row['work_id'], row['first_ordinal'], row['last_ordinal']
                )
            )
    section = json.loads(section_row['data']); warnings = list(passage.get('limitations', []))[:20]
    work_event, wb = _annotation(edits, work['id']); section_event, sb = _annotation(edits, section['id'], section.get('source_bibliography'))
    passage_bibliography=edits.get((passage_id,'bibliography'))
    if passage_bibliography:
        section_event,sb=_annotation(edits,passage_id,section_event)
    from .passage_curation import passage_credit, credit_limitations
    credit=passage_credit(passage_id,edits)
    if credit:section['attribution']=credit['attribution']
    warnings=credit_limitations(warnings,credit)
    contribution_target_id=passage_id if passage_bibliography or credit else section['id']
    if _segment:
        # Component metadata is independent of the broader passage/section.
        # It must never inherit a neighboring scholar or a stale verse range.
        sb = copy.deepcopy(_segment['bibliography'])
        section_event = {key:value for key,value in _segment['event'].items() if key not in ('value','field_events')}
        section_event['value'] = sb
        section['attribution'] = _segment['attribution']
        block_rows = list(_segment['blocks'])
        warnings = [warning for warning in warnings if not warning.startswith((
            'This passage contains separately credited portions.',
            'A described portion still has unresolved text type or attribution;',
            'Scripture scope requires verification;',
            'Scripture classification is provisional or disputed;',
            'Bible translation requires verification;'))]
        warnings = credit_limitations(warnings, {'attribution':_segment['attribution'], 'event':section_event})
        contribution_target_id = passage_id
    validate_bibliography(wb, allow_legacy_bookshare_url=True)
    validate_bibliography(sb, allow_legacy_bookshare_url=True)
    if sb.get('type') == 'scripture':
        if not credit and not _segment:
            from .passage_curation import scripture_credit
            scripture = scripture_credit(sb, section_event)
            section['attribution'] = scripture['attribution']
            warnings = credit_limitations(warnings, scripture)
        return _cite_scripture(lib, passage_id, row, block_rows, section, work, cat,
                               section_event, sb, warnings, locator, contribution_target_id,
                               ocr_info_override=ocr_precomputed)
    meta = work.get('metadata', {}); provenance = {}; missing = []; review = []
    def field(name, fallback=None, required=False):
        value = wb[name] if name in wb else fallback
        provenance[name] = _provenance(work_event, name, meta.get('edition_verification'))
        if required and not value:
            missing.append(name)
        elif value and not _verified(work_event, name):
            review.append(name)
        return value
    book_title = _text(field('title', work.get('title'), True)) or '[title unverified]'
    publisher = _text(field('publisher', meta.get('publisher'), True)) or '[publisher unverified]'
    year = _text(field('year', meta.get('publication_year') or meta.get('year'), True), 40) or '[year unverified]'
    editors = field('editors', _name_candidates(work, 'editor')) or []
    translators = field('translators', _name_candidates(work, 'translator')) or []
    book_authors = field('authors', _name_candidates(work, 'author')) or []
    citation_type = sb.get('type') or 'book'
    authors = book_authors; contribution_title = None
    if citation_type != 'book':
        authors = sb.get('authors') or []
        contribution_title = _text(sb.get('title')) or '[contribution title unverified]'
        for name in ('authors', 'title', 'type'):
            provenance['section.' + name] = _provenance(section_event, name)
            if (sb.get(name) is None if name == 'authors' else not sb.get(name)):
                missing.append('section.' + name)
            elif not _verified(section_event, name):
                review.append('section.' + name)
        if sb.get('short_title') and not _verified(section_event, 'short_title'):
            review.append('section.short_title')
        author_source = section_event.get('field_events', {}).get('authors', section_event)
        if author_source.get('origin') == 'source_byline' and any(person.get('literal') for person in authors):
            review.append('section.name_order')
            warnings.append('The closing byline and contributor list verify this author. Confirm the structured name or intended bibliography name order before academic submission; no surname order was guessed.')
        if sb.get('translators') is not None:
            translators = sb['translators']
            provenance['section.translators'] = _provenance(section_event, 'translators')
            if translators and not _verified(section_event, 'translators'):
                review.append('section.translators')
        if not editors and not book_authors:
            warnings.append('The contribution’s container has no verified author/editor credit.')
    elif section.get('attribution') != work.get('author') and (editors or 'unverified' in section.get('attribution', '').lower() or edits.get((section['id'], 'attribution'))):
        warnings.append('This draft cites the volume as a whole. Add structured section bibliography metadata to cite its chapter, poem, or entry under the actual contributor.')
        review.append('section.authorship')
    if not (authors or (citation_type == 'book' and (editors or translators))):
        # A confirmed explicit empty author list permits a genuinely anonymous work.
        target_event = section_event if citation_type != 'book' else work_event
        target_bib = sb if citation_type != 'book' else wb
        if target_bib.get('authors') != [] or not _verified(target_event, 'authors'):
            missing.append('authors')
    for label, people in [('authors', authors), ('editors', editors), ('translators', translators)]:
        if people and label not in wb and not (label in sb and citation_type != 'book'):
            warnings.append('Catalog ' + label + ' retain their supplied name order. Verify structured names for bibliography inversion and shortened notes.')
    file_ids = json.loads(row['data'])['file_ids']
    files = [cat['files'][fid] for fid in file_ids]
    source_hashes = {f['id']: f.get('sha256') for f in files if f.get('sha256')}
    witness_targets = getattr(lib, '_witness_targets', None)
    if witness_targets is None:
        witness_targets = [] if _segment is not None else [('passage', passage_id), ('section', section['id'])]
    std_ref_event = section_event.get('field_events', {}).get('standard_reference', section_event)
    full_extent_blocks = getattr(lib, '_full_extent_blocks', None)
    locator_blocks = full_extent_blocks if full_extent_blocks is not None else block_rows[:2000]
    resolved_locator = _locator(
        lib,
        row,
        locator_blocks,
        section,
        sb.get('locator'),
        warnings,
        explicit_override=locator,
        bib_standard_reference=sb.get('standard_reference'),
        bib_standard_reference_verified=_verified(section_event, 'standard_reference'),
        bib_standard_reference_evidence=std_ref_event.get('evidence', ''),
        work_id=work['id'],
        edition_id=work.get('edition_id'),
        source_hashes=source_hashes,
        witness_targets=witness_targets,
        selection_extent=bool(getattr(lib, '_selection_extent', False)),
        work=work,
        edits=edits,
    )
    if full_extent_blocks is None and len(block_rows) > 2000:
        warnings.append('The passage spans more than 2,000 source blocks; locator coverage is incomplete. Supply a verified pinpoint locator.')
        review.append('locator.coverage')
    ocr_info = _ocr_citation_assessment(block_rows, review, warnings, precomputed=ocr_precomputed)
    if not resolved_locator['value']:
        missing.append('locator')
    elif not resolved_locator.get('verified'):
        review.append('locator')
    edition = _text(field('edition', meta.get('edition')))
    volume = _text(field('volume', meta.get('volume')))
    volume_title = _text(field('volume_title', meta.get('volume_title')))
    short_title = _text(field('short_title')) or book_title
    raw_url = _url(field('url'))
    if raw_url and is_bookshare_url(raw_url):
        canonical_url = None
        if 'url' in review:
            review.remove('url')
        warnings.append('Ignored a personal Bookshare URL in citation metadata; Bookshare links are convenience navigation rather than scholarly citation URLs.')
    else:
        canonical_url = raw_url
    doi = field('doi')
    if doi:
        canonical_url = doi if doi.startswith('https://doi.org/') else 'https://doi.org/' + doi
    formats = list(dict.fromkeys(Path(f['path']).suffix.lower().lstrip('.') for f in files))
    format_name = _text(field('format')) or ('EPUB' if formats == ['epub'] else 'PDF' if formats == ['pdf'] else ('Bookshare Word edition' if meta.get('bookshare_id') else 'Microsoft Word document') if formats == ['docx'] else 'Electronic edition')
    if 'url' in wb and canonical_url and not _verified(work_event, 'url'):
        review.append('url')
    if doi and not _verified(work_event, 'doi'):
        review.append('doi')
    data = {'type': citation_type, 'title': book_title, 'short_title': short_title,
            'contribution_title': contribution_title, 'contribution_short_title': _text(sb.get('short_title')) or contribution_title,
            'authors': authors, 'editors': editors, 'translators': translators, 'publisher': publisher,
            'year': year, 'edition': edition, 'volume': volume, 'volume_title': volume_title,
            'access': canonical_url or format_name, 'locator': resolved_locator}
    # Publication metadata from another edition cannot quietly be presented as checked.
    for key in ('edition_note', 'catalog_discrepancy', 'source_quality_note'):
        if meta.get(key):
            warnings.append(_text(meta[key], 1500))
            if not (_verified(work_event, 'year') and 'edition' in wb and _verified(work_event, 'edition')):
                review.append('edition_context')
    if review:
        warnings.append('Verify the listed candidate fields against this copy’s title/copyright pages and the cited passage. A copyright date alone may not identify the consulted edition.')
    if not work_event:
        warnings.append('No structured bibliography correction is recorded for this work; catalog details are citation candidates, not certified bibliographic data.')
    warnings.append('Plain text omits italics; use the HTML or Markdown variants to retain title formatting. Course-specific instructions can override Chicago 18.')
    versions = [{'file_id': f['id'], 'sha256': f.get('sha256'), 'path': f['path']} for f in files[:20]]
    identity_input = {'work_id': work['id'], 'edition_id': work.get('edition_id'), 'section_id': section['id'], 'passage_id': passage_id, 'source_hashes': [f.get('sha256') for f in files], 'locator': resolved_locator, 'style': STYLE}
    citation_id = 'citation_' + hashlib.sha256(json.dumps(identity_input, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:24]
    missing = list(dict.fromkeys(missing)); review = list(dict.fromkeys(review))
    return {'citation_id': citation_id, 'style': STYLE, 'style_name': STYLE_NAME, **_render(data),
            'html': _render(data, 'html'), 'markdown': _render(data, 'markdown'),
            'ready': not missing and not review, 'needs_review': bool(missing or review),
            'metadata_scope': 'passage' if contribution_target_id==passage_id else 'section',
            'contribution_target_id': contribution_target_id,
            'missing_fields': missing, 'review_fields': review, 'warnings': list(dict.fromkeys(warnings))[:30],
            'locator': resolved_locator, 'metadata': data, 'attribution': _text(section.get('attribution'), 2000),
            'provenance': provenance, 'source_identity': {**identity_input, 'files': versions, 'generation': lib._active().get('generation')},
            'links': {'local_passage': local_base_url(lib) + '/read/' + passage_id,
                      'local_citation': local_base_url(lib) + '/cite/' + passage_id,
                      'source_files': [f['path'] for f in files[:20]], 'canonical': canonical_url,
                      'acquisition': _url(meta.get('source_url')), 'style_guidance': RULE_URLS},
            'schema': SCHEMA,
            **({'ocr': ocr_info} if ocr_info else {})}
