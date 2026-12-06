"""Export Reading Room bibliographic records as CSL-JSON and via Zotero's local API.

Per ADR 0010, the Reading Room is the evidence layer and Zotero remains the
bibliography of record. Exports preserve scoped contributor roles (author,
editor, translator, container-author), the edition and book format actually
read, and explicit field-level verification status. Unverified, provisional,
or disputed values are always marked rather than silently exported as fact.

Direct send communicates strictly with a loopback Zotero desktop connector
(default http://127.0.0.1:23119), never opens a network listener, and never
transmits records to external servers.
"""
from __future__ import annotations

from contextlib import nullcontext
import copy
import json
from pathlib import Path
import re
import secrets
import sqlite3
from typing import Any
from urllib.parse import urlsplit

from fastapi import HTTPException, Query, Request
from fastapi.responses import JSONResponse
import httpx
from pydantic import BaseModel, Field

from . import block_records, citations
from .local_server import LOCAL_HOSTS, local_base_url
from .storage import jsonl, read_json

DEFAULT_ZOTERO_URL = 'http://127.0.0.1:23119'
ZOTERO_API_VERSION = '3'
CSL_SCHEMA_VERSION = 'csl-json-1.0.2'
SCOPES = ('work', 'section', 'unit', 'selection', 'passage')

_YEAR_SINGLE = re.compile(r'^(\d{1,4})$')
_YEAR_RANGE = re.compile(r'^(\d{1,4})\s*[–-]\s*(\d{1,4})$')
_DOI_PREFIX = re.compile(r'^https?://doi\.org/', re.I)
_SLUG_RE = re.compile(r'[^a-z0-9]+')

_CSL_TYPE_MAP = {
    'book': 'book',
    'chapter': 'chapter',
    'poem': 'chapter',
    'entry': 'entry-encyclopedia',
    'scripture': 'book',
}
_ZOTERO_TYPE_MAP = {
    'book': 'book',
    'chapter': 'bookSection',
    'entry-encyclopedia': 'encyclopediaArticle',
}
_STATUS_MARKER = {
    'provisional': '[provisional]',
    'disputed': '[disputed]',
    'candidate': '[unverified]',
    'unverified': '[unverified]',
}
_STATUS_LABEL = {
    'verified': 'verified',
    'provisional': 'provisional',
    'disputed': 'disputed',
    'candidate': 'catalog candidate',
    'observed': 'observed from local files',
    'unverified': 'unverified',
    'missing': 'missing',
}


class ZoteroStatusResponse(BaseModel):
    running: bool
    endpoint: str
    status: str
    version: str | None = None
    message: str


class ZoteroSendResponse(BaseModel):
    sent: bool
    zotero_running: bool
    status: str
    endpoint: str
    message: str
    items_sent: int = 0
    session_id: str | None = None
    target_id: str
    target_scope: str
    verification_state: str
    ready: bool
    needs_review: bool
    missing_fields: list[str] = Field(default_factory=list)
    review_fields: list[str] = Field(default_factory=list)
    unverified_fields: list[dict[str, Any]] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    filename: str
    csl_item_count: int = 0


def validate_zotero_url(value: str | None) -> str:
    """Validate that a Zotero local connector address is strictly HTTP loopback."""
    if value is None:
        return DEFAULT_ZOTERO_URL
    if not isinstance(value, str) or not value or any(char.isspace() for char in value):
        raise ValueError('Zotero address must be a loopback HTTP URL such as http://127.0.0.1:23119.')
    try:
        parsed = urlsplit(value)
        port = parsed.port if parsed.port is not None else 80
        if (
            parsed.scheme != 'http'
            or parsed.hostname not in LOCAL_HOSTS
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in ('', '/')
            or parsed.query
            or parsed.fragment
            or not 1 <= port <= 65535
        ):
            raise ValueError
    except ValueError:
        raise ValueError(
            'Zotero address must be an HTTP loopback URL on 127.0.0.1, localhost, or ::1 with no path, query, or credentials.'
        ) from None
    host = f'[{parsed.hostname}]' if parsed.hostname == '::1' else parsed.hostname
    return f'http://{host}:{port}'


def zotero_base_url(lib, override: str | None = None) -> str:
    """Resolve the loopback Zotero address from override, library override, or config."""
    if override is not None:
        return validate_zotero_url(override)
    attr_override = getattr(lib, '_zotero_url', None)
    if attr_override is not None:
        return validate_zotero_url(attr_override)
    state = getattr(lib, 'state', None)
    if state is not None:
        raw_config = read_json(state / 'config.json', {})
        if isinstance(raw_config, dict):
            configured = raw_config.get('zotero_url')
            if configured is not None:
                return validate_zotero_url(configured)
    return DEFAULT_ZOTERO_URL


def _clean(value: Any, limit: int = 2000) -> str:
    return citations._text(value, limit)


def _field_status(event: dict, field: str, *, has_value: bool, from_catalog: bool = False, observed: bool = False) -> str:
    if not has_value:
        return 'missing'
    if field in event.get('value', {}):
        source = event.get('field_events', {}).get(field, event)
        raw = source.get('status', 'provisional')
        if raw == 'confirmed' and _clean(source.get('evidence'), 4000):
            return 'verified'
        if raw == 'disputed':
            return 'disputed'
        return 'provisional'
    if observed:
        return 'observed'
    if from_catalog:
        return 'candidate'
    return 'unverified'


def _mark_text(value: str, status: str) -> str:
    cleaned = _clean(value)
    if not cleaned or status in ('verified', 'observed'):
        return cleaned
    marker = _STATUS_MARKER.get(status, '[unverified]')
    if cleaned.endswith(marker):
        return cleaned
    return f'{cleaned} {marker}'


def _csl_names(people: list[dict] | None, status: str) -> list[dict[str, str]]:
    result: list[dict[str, str]] = []
    for person in people or []:
        if not isinstance(person, dict):
            continue
        if status == 'verified':
            if person.get('literal'):
                literal = _clean(person['literal'], 500)
                if literal:
                    result.append({'literal': literal})
            else:
                family = _clean(person.get('family'), 500)
                given = _clean(person.get('given'), 500)
                suffix = _clean(person.get('suffix'), 500)
                if family:
                    entry: dict[str, str] = {'family': family}
                    if given:
                        entry['given'] = given
                    if suffix:
                        entry['suffix'] = suffix
                    result.append(entry)
                elif given:
                    result.append({'literal': given})
        else:
            display = citations._display(person)
            if display:
                result.append({'literal': _mark_text(display, status)})
    return result


def _names_equal(first: list[dict] | None, second: list[dict] | None) -> bool:
    if not first or not second or len(first) != len(second):
        return False
    return [citations._display(p).casefold() for p in first] == [citations._display(p).casefold() for p in second]


def _csl_issued(year_raw: Any, status: str) -> dict[str, Any] | None:
    year = _clean(year_raw, 40)
    if not year:
        return None
    if status != 'verified':
        return {'literal': _mark_text(year, status)}
    single = _YEAR_SINGLE.fullmatch(year)
    if single:
        return {'date-parts': [[int(single.group(1))]]}
    span = _YEAR_RANGE.fullmatch(year)
    if span:
        return {'date-parts': [[int(span.group(1))], [int(span.group(2))]]}
    return {'literal': year}


def _normalize_doi(raw: Any) -> str:
    value = _clean(raw, 500)
    if not value:
        return ''
    return _DOI_PREFIX.sub('', value)


def _is_personal_bookshare_url(url: str) -> bool:
    host = (urlsplit(url).hostname or '').lower()
    return host == 'read.bookshare.org' or host.endswith('.read.bookshare.org')


def _safe_external_url(raw: Any) -> str | None:
    value = citations._url(raw)
    if not value:
        return None
    if urlsplit(value).hostname in LOCAL_HOSTS:
        return None
    if _is_personal_bookshare_url(value):
        return None
    return value


def _observed_format(files: list[dict], meta: dict) -> str:
    formats = list(dict.fromkeys(
        Path(f.get('path', '')).suffix.lower().lstrip('.')
        for f in files
        if isinstance(f, dict) and f.get('path')
    ))
    if formats == ['epub']:
        return 'EPUB'
    if formats == ['pdf']:
        return 'PDF'
    if formats == ['docx']:
        return 'Bookshare Word edition' if meta.get('bookshare_id') else 'Microsoft Word document'
    if len(formats) > 1:
        return 'Electronic edition (' + '/'.join(fmt.upper() for fmt in formats[:4]) + ')'
    return 'Electronic edition'


def _safe_filename(title: str | None, scope: str, target_id: str) -> str:
    raw = (title or '').lower()
    slug = _SLUG_RE.sub('-', raw).strip('-')[:60].strip('-')
    if not slug:
        slug = _SLUG_RE.sub('-', f'{scope}-{target_id}'.lower()).strip('-')[:60].strip('-')
    return f"{slug or 'reading-room-record'}.csl.json"


def _epub_page_locator(blocks: list[dict]) -> dict[str, Any] | None:
    pages: list[str] = []
    for block in blocks:
        if block.get('kind') == 'pagebreak' or block.get('is_boilerplate'):
            continue
        if Path((block.get('path') or '')).suffix.lower() == '.epub':
            loc = block.get('locator')
            raw_page = loc.get('page') if isinstance(loc, dict) else None
            if raw_page:
                page = _clean(raw_page, 100)
                if page and page not in pages:
                    pages.append(page)
    if not pages:
        return None
    if all(p.isdecimal() for p in pages) and [int(p) for p in pages] == sorted(int(p) for p in pages):
        runs: list[list[str]] = []
        for page in pages:
            if runs and int(page) == int(runs[-1][-1]) + 1:
                runs[-1].append(page)
            else:
                runs.append([page])
        value = ', '.join(run[0] if len(run) == 1 else f'{run[0]}–{run[-1]}' for run in runs)
        if len(value) > 500:
            value = ', '.join(pages[:20])
    else:
        value = ', '.join(pages[:20])
    return {
        'type': 'page',
        'value': value,
        'display': value,
        'verified': True,
        'origin': 'source_page_markers',
        'evidence': 'Explicit EPUB page labels attached to this section; not reflow or extraction ordinals.',
        'source_labels': pages[:20],
    }


def _resolve_supplied_locator(override: Any) -> dict[str, Any] | None:
    if override is None:
        return None
    citations.validate_locator(override)
    if isinstance(override, str):
        value = _clean(override, 500)
        return {
            'type': 'section',
            'value': value,
            'verified': False,
            'origin': 'supplied_override',
            'evidence': '',
            'display': value,
        }
    labels = {'page': '', 'chapter': 'chap. ', 'section': 'sec. ', 'paragraph': 'para. ', 'verse': ''}
    value = _clean(override['value'], 500)
    return {
        **override,
        'value': value,
        'verified': bool(override.get('verified', False)),
        'evidence': _clean(override.get('evidence'), 4000),
        'origin': 'supplied_override',
        'display': labels[override['type']] + value,
    }


def _work_files(cat: dict, work: dict, file_ids: list[str] | None = None) -> list[dict]:
    if file_ids:
        return [cat['files'][fid] for fid in file_ids if fid in cat.get('files', {})]
    files = []
    seen_ids: set[str] = set()
    for entry in work.get('files', []):
        fid = entry.get('id') if isinstance(entry, dict) else entry
        if fid in cat.get('files', {}):
            files.append(cat['files'][fid])
            seen_ids.add(fid)
        elif isinstance(entry, dict):
            files.append(entry)
            if fid:
                seen_ids.add(fid)
    if not files:
        catalog_files = [
            f
            for f in cat.get('files', {}).values()
            if isinstance(f, dict) and f.get('work_id') == work.get('id') and f.get('id') not in seen_ids
        ]
        catalog_files.sort(key=lambda f: (f.get('sequence', 0), f.get('path', '')))
        files.extend(catalog_files)
    return files


def _verify_section_files(cat: dict, work: dict, files: list[dict]) -> None:
    from .storage import digest

    indexed = {f['id']: f for f in work.get('files', []) if isinstance(f, dict) and f.get('id')}
    for file_rec in files:
        fid = file_rec.get('id')
        live = cat.get('files', {}).get(fid) if fid else file_rec
        old = indexed.get(fid) if fid else None
        if (
            not live
            or not live.get('available', True)
            or (live.get('state') is not None and live.get('state') != 'ready')
            or (old is not None and live.get('sha256') != old.get('sha256'))
        ):
            raise ValueError('Source version is unavailable or changed; synchronize and review the section.')
        path_str = live.get('path')
        expected_sha = live.get('sha256')
        if path_str and expected_sha:
            try:
                unchanged = digest(Path(path_str)) == expected_sha
            except OSError:
                unchanged = False
            if not unchanged:
                raise ValueError('Source file changed or disappeared; synchronize before using this text.')


def _resolve_scope(lib, target_id: str, scope: str | None, effective: dict) -> str:
    if scope is not None:
        if scope not in SCOPES:
            raise ValueError('Choose work, section, unit, selection, or passage as the export scope.')
        return scope
    if target_id in effective:
        return 'work'
    with lib._db() as db:
        if db.execute('SELECT 1 FROM sections WHERE id=?', (target_id,)).fetchone():
            return 'section'
        try:
            if db.execute('SELECT 1 FROM reading_units WHERE id=?', (target_id,)).fetchone():
                return 'unit'
        except sqlite3.OperationalError:
            pass
        if db.execute('SELECT 1 FROM passages WHERE id=?', (target_id,)).fetchone():
            return 'passage'
    if any(r.get('id') == target_id for r in jsonl(lib.state / 'selections.jsonl')):
        return 'selection'
    from . import passage_history
    if passage_history.resolve(lib, target_id, verify_bytes=True) is not None:
        return 'passage'
    raise ValueError('Unknown book, section, reading unit, selection, or passage.')


def _verification_state(
    *,
    ready: bool,
    missing_fields: list[str],
    unverified_fields: list[dict[str, Any]],
) -> str:
    if ready:
        return 'verified'
    statuses = {entry['status'] for entry in unverified_fields}
    if 'disputed' in statuses:
        return 'disputed'
    if 'provisional' in statuses:
        return 'provisional'
    if missing_fields and not statuses:
        return 'incomplete'
    return 'unverified'


def _csl_item_id(scope: str, target_id: str, suffix: str = '') -> str:
    raw = f'reading-room:{scope}:{target_id}'
    if suffix:
        raw += ':' + suffix
    return re.sub(r'\s+', '-', raw)


def _format_note_lines(
    *,
    verification_state: str,
    ready: bool,
    record_scope: str,
    target_scope: str,
    format_name: str,
    format_status: str,
    edition: str,
    edition_status: str,
    work_id: str,
    edition_id: str | None,
    section_id: str | None,
    unit_id: str | None,
    selection_id: str | None,
    passage_id: str | None,
    segment_id: str | None,
    unverified_fields: list[dict[str, Any]],
    missing_fields: list[str],
    review_fields: list[str],
    withheld_lines: list[str],
    locator_line: str | None,
    warnings: list[str],
) -> str:
    lines: list[str] = []
    if ready:
        lines.append('Reading Room verification: verified')
    else:
        lines.append(f'Reading Room verification: needs review ({verification_state})')
    lines.append(f'Reading Room scope: {_clean(record_scope)} ({_clean(target_scope)})')
    if format_name:
        lines.append(
            f'Reading Room format read: {_clean(format_name)} ({_STATUS_LABEL.get(format_status, format_status)})'
        )
    if edition:
        lines.append(
            f'Reading Room edition: {_clean(edition)} ({_STATUS_LABEL.get(edition_status, edition_status)})'
        )
    if locator_line:
        lines.append(_clean(locator_line))
    if unverified_fields:
        summary = ', '.join(
            f"{_clean(item['field'])} ({_STATUS_LABEL.get(item['status'], item['status'])})"
            for item in unverified_fields
        )
        lines.append(f'Reading Room unverified fields: {summary}')
    if missing_fields:
        lines.append('Reading Room missing fields: ' + ', '.join(_clean(field) for field in missing_fields))
    extra_review = [
        field for field in review_fields
        if field not in {item['field'] for item in unverified_fields}
    ]
    if extra_review:
        lines.append('Reading Room review needed: ' + ', '.join(_clean(field) for field in extra_review))
    for extra_line in withheld_lines:
        if extra_line:
            lines.append(_clean(extra_line))
    for warning in warnings[:6]:
        cleaned = _clean(warning, 400)
        if cleaned:
            lines.append(f'Reading Room warning: {cleaned}')
    lines.append(f'Reading Room work ID: {_clean(work_id)}')
    if edition_id:
        lines.append(f'Reading Room edition ID: {_clean(edition_id)}')
    if section_id:
        lines.append(f'Reading Room section ID: {_clean(section_id)}')
    if unit_id:
        lines.append(f'Reading Room unit ID: {_clean(unit_id)}')
    if selection_id:
        lines.append(f'Reading Room selection ID: {_clean(selection_id)}')
    if passage_id:
        lines.append(f'Reading Room passage ID: {_clean(passage_id)}')
    if segment_id:
        lines.append(f'Reading Room segment ID: {_clean(segment_id)}')
    return '\n'.join(lines)


def csl_item_to_zotero_item(
    csl_item: dict[str, Any],
    *,
    ready: bool,
    verification_state: str,
    unverified_statuses: set[str],
) -> dict[str, Any]:
    """Translate one CSL-JSON item into a Zotero Connector /connector/saveItems item."""
    csl_type = csl_item.get('type', 'book')
    item_type = _ZOTERO_TYPE_MAP.get(csl_type, 'book')
    item: dict[str, Any] = {
        'itemType': item_type,
        'title': _clean(csl_item.get('title') or '[title unverified]'),
    }
    if csl_item.get('title-short'):
        item['shortTitle'] = _clean(csl_item['title-short'])
    if csl_item.get('container-title'):
        if item_type == 'encyclopediaArticle':
            item['encyclopediaTitle'] = _clean(csl_item['container-title'])
        elif item_type == 'bookSection':
            item['bookTitle'] = _clean(csl_item['container-title'])

    creators: list[dict[str, Any]] = []
    extra_lines: list[str] = []

    def add_creators(people: list[dict] | None, creator_type: str) -> None:
        for person in people or []:
            if 'literal' in person:
                creators.append({
                    'lastName': _clean(person['literal'], 500),
                    'fieldMode': 1,
                    'creatorType': creator_type,
                })
            else:
                first = _clean(person.get('given'), 500)
                suffix = _clean(person.get('suffix'), 500)
                if suffix:
                    first = f'{first}, {suffix}' if first else suffix
                creators.append({
                    'firstName': first,
                    'lastName': _clean(person.get('family'), 500),
                    'creatorType': creator_type,
                })

    add_creators(csl_item.get('author'), 'author')
    add_creators(csl_item.get('editor'), 'editor')
    add_creators(csl_item.get('translator'), 'translator')
    if csl_item.get('container-author'):
        if item_type == 'bookSection':
            add_creators(csl_item.get('container-author'), 'bookAuthor')
        elif item_type == 'encyclopediaArticle':
            add_creators(csl_item.get('container-author'), 'contributor')
            names = '; '.join(
                p.get('literal') or ' '.join(x for x in (p.get('given'), p.get('family')) if x)
                for p in csl_item['container-author']
            )
            if names:
                extra_lines.append(f'Container author: {_clean(names)}')
        else:
            add_creators(csl_item.get('container-author'), 'author')
    if creators:
        item['creators'] = creators

    if csl_item.get('publisher'):
        item['publisher'] = _clean(csl_item['publisher'])
    issued = csl_item.get('issued')
    if isinstance(issued, dict):
        if issued.get('date-parts') and isinstance(issued['date-parts'], list):
            parts = [str(part[0]) for part in issued['date-parts'] if isinstance(part, list) and part]
            if parts:
                item['date'] = '–'.join(parts)
        elif issued.get('literal'):
            item['date'] = _clean(issued['literal'], 100)
    if csl_item.get('edition'):
        item['edition'] = _clean(csl_item['edition'])
    if csl_item.get('volume'):
        item['volume'] = _clean(csl_item['volume'])
    if csl_item.get('page') and item_type in ('bookSection', 'encyclopediaArticle'):
        item['pages'] = _clean(csl_item['page'], 500)
    if csl_item.get('ISBN'):
        item['ISBN'] = _clean(csl_item['ISBN'], 100)
    if csl_item.get('URL'):
        item['url'] = _clean(csl_item['URL'])

    if csl_item.get('DOI'):
        extra_lines.append(f"DOI: {_clean(csl_item['DOI'], 500)}")
    if csl_item.get('volume-title'):
        extra_lines.append(f"volume-title: {_clean(csl_item['volume-title'])}")
    if csl_item.get('medium'):
        extra_lines.append(f"medium: {_clean(csl_item['medium'])}")
    if csl_item.get('genre'):
        extra_lines.append(f"genre: {_clean(csl_item['genre'])}")
    if csl_item.get('note'):
        extra_lines.append(str(csl_item['note']))
    if extra_lines:
        item['extra'] = '\n'.join(extra_lines)

    tags = ['reading-room']
    if ready:
        tags.append('reading-room:verified')
    else:
        tags.append('reading-room:needs-review')
        if 'provisional' in unverified_statuses or verification_state == 'provisional':
            tags.append('reading-room:provisional')
        if 'disputed' in unverified_statuses or verification_state == 'disputed':
            tags.append('reading-room:disputed')
        if 'candidate' in unverified_statuses or 'unverified' in unverified_statuses or verification_state == 'unverified':
            tags.append('reading-room:unverified')
    item['tags'] = [{'tag': tag} for tag in dict.fromkeys(tags)]
    return item


def _build_scripture_entry(
    *,
    work: dict,
    work_event: dict,
    wb: dict,
    section_event: dict,
    sb: dict,
    locator: dict[str, Any] | None,
    caller_locator_supplied: bool,
    target_scope: str,
    target_id: str,
    section_id: str | None,
    unit_id: str | None,
    selection_id: str | None,
    passage_id: str | None,
    segment_id: str | None,
    id_suffix: str,
    files: list[dict],
    extra_warnings: list[str],
    extra_review_fields: list[str],
) -> dict[str, Any]:
    missing: list[str] = []
    review: list[str] = list(extra_review_fields)
    unverified: list[dict[str, Any]] = []
    verified: list[str] = []
    provenance: dict[str, Any] = {}
    warnings: list[str] = list(extra_warnings)

    for field in ('type', 'scripture_scope', 'bible_translation'):
        val = sb.get(field)
        prov = citations._provenance(section_event, field)
        provenance['section.' + field] = prov
        status = _field_status(section_event, field, has_value=bool(val))
        if not val:
            missing.append('section.' + field)
        elif status == 'verified':
            verified.append('section.' + field)
        else:
            review.append('section.' + field)
            unverified.append({'field': 'section.' + field, 'status': status, 'origin': prov['origin'], 'evidence': prov['evidence']})

    if sb.get('scripture_scope') != 'text_only':
        review.append('section.scripture_scope')
        warnings.append(
            'This target is not verified as Scripture text only. Separate commentary, quotations, and translation notes before citing.'
        )

    loc = locator or _resolve_supplied_locator(sb.get('locator'))
    loc_val = _clean(loc.get('value'), 500) if loc else ''
    loc_verified = bool(loc and loc.get('verified'))
    # A provisional/disputed bibliography annotation cannot confirm its embedded locator,
    # whereas an explicit verified caller override remains trusted.
    from_unverified_annotation = (
        bool(loc_val)
        and not caller_locator_supplied
        and loc is not None
        and loc.get('origin') == 'supplied_override'
        and sb.get('locator') is not None
        and not citations._verified(section_event, 'locator')
    )
    if from_unverified_annotation:
        loc_verified = False
    if not loc_val:
        missing.append('locator')
    elif loc.get('type') != 'verse' or not re.search(r'\S.*\s+\d+:\d+', loc_val):
        review.append('locator')
        warnings.append('Scripture requires its biblical book, chapter, and verse; a page, heading, or extraction position is not sufficient.')
    if loc_val and not loc_verified:
        review.append('locator')
        loc_status = _field_status(section_event, 'locator', has_value=True) if from_unverified_annotation else 'unverified'
        if loc_status == 'verified':
            loc_status = 'unverified'
        unverified.append({'field': 'locator', 'status': loc_status, 'origin': loc.get('origin', 'unknown'), 'evidence': loc.get('evidence', '')})
    elif loc_val and loc_verified:
        verified.append('locator')

    translation = _clean(sb.get('bible_translation'))
    trans_status = _field_status(section_event, 'bible_translation', has_value=bool(translation))
    ref_display = _mark_text(loc_val, 'verified' if loc_verified else 'unverified') if loc_val else '[biblical reference unverified]'
    trans_display = _mark_text(translation, trans_status) if translation else '[translation unverified]'
    title = f'{ref_display} ({trans_display})'

    meta = work.get('metadata', {})
    if 'format' in wb and wb['format']:
        format_name = _clean(wb['format'])
        format_prov = citations._provenance(work_event, 'format', meta.get('edition_verification'))
        provenance['format'] = format_prov
        format_status = _field_status(work_event, 'format', has_value=True)
        if format_status == 'verified':
            verified.append('format')
        else:
            review.append('format')
            unverified.append({'field': 'format', 'status': format_status, 'origin': format_prov['origin'], 'evidence': format_prov['evidence']})
    else:
        format_name = _observed_format(files, meta)
        format_status = 'observed'
        provenance['format'] = {
            'origin': 'local_source_files',
            'status': 'observed',
            'evidence': 'Observed from the local source file format on disk.',
        }
    in_wb_edition = 'edition' in wb
    edition_raw = wb['edition'] if in_wb_edition else meta.get('edition')
    edition_status = _field_status(
        work_event,
        'edition',
        has_value=bool(edition_raw),
        from_catalog=not in_wb_edition and bool(edition_raw),
    )
    if edition_raw:
        edition_prov = citations._provenance(work_event, 'edition', meta.get('edition_verification'))
        provenance['edition'] = edition_prov
        if edition_status == 'verified':
            verified.append('edition')
        else:
            review.append('edition')
            unverified.append({'field': 'edition', 'status': edition_status, 'origin': edition_prov['origin'], 'evidence': edition_prov['evidence']})
    warnings.append(
        'Scripture is normally cited in text or notes without a separate bibliography entry. Cite study notes and commentary separately.'
    )

    missing = list(dict.fromkeys(missing))
    review = list(dict.fromkeys(review))
    warnings = list(dict.fromkeys(warnings))[:30]
    ready = not missing and not review and not unverified
    state = _verification_state(ready=ready, missing_fields=missing, unverified_fields=unverified)
    note = _format_note_lines(
        verification_state=state,
        ready=ready,
        record_scope='scripture',
        target_scope=target_scope,
        format_name=format_name,
        format_status=format_status,
        edition=_clean(edition_raw),
        edition_status=edition_status,
        work_id=work['id'],
        edition_id=work.get('edition_id'),
        section_id=section_id,
        unit_id=unit_id,
        selection_id=selection_id,
        passage_id=passage_id,
        segment_id=segment_id,
        unverified_fields=unverified,
        missing_fields=missing,
        review_fields=review,
        withheld_lines=[],
        locator_line=f"Reading Room locator: {loc_val} ({'verified' if loc_verified else 'unverified'})" if loc_val else None,
        warnings=warnings,
    )
    csl_item: dict[str, Any] = {
        'id': _csl_item_id(target_scope, target_id, id_suffix),
        'type': 'book',
        'title': title,
        'medium': _mark_text(format_name, format_status),
        'note': note,
    }
    if edition_raw:
        csl_item['edition'] = _mark_text(edition_raw, edition_status)
    zotero_item = csl_item_to_zotero_item(
        csl_item,
        ready=ready,
        verification_state=state,
        unverified_statuses={item['status'] for item in unverified},
    )
    return {
        'csl_item': csl_item,
        'zotero_item': zotero_item,
        'ready': ready,
        'needs_review': not ready,
        'verification_state': state,
        'verified_fields': list(dict.fromkeys(verified)),
        'unverified_fields': unverified,
        'missing_fields': missing,
        'review_fields': review,
        'warnings': warnings,
        'provenance': provenance,
        'bibliography_required': False,
        'title_for_filename': f"{loc_val or work.get('title', '')}-{translation}".strip('-'),
    }


def _build_record_entry(
    *,
    work: dict,
    work_event: dict,
    wb: dict,
    section: dict | None,
    section_event: dict,
    sb: dict,
    edits: dict,
    files: list[dict],
    target_scope: str,
    target_id: str,
    locator: dict[str, Any] | None = None,
    caller_locator_supplied: bool = False,
    require_locator: bool = False,
    section_id: str | None = None,
    unit_id: str | None = None,
    selection_id: str | None = None,
    passage_id: str | None = None,
    segment_id: str | None = None,
    id_suffix: str = '',
    citation_extent: str | None = None,
    extra_warnings: list[str] | None = None,
    extra_review_fields: list[str] | None = None,
) -> dict[str, Any]:
    citations.validate_bibliography(wb)
    citations.validate_bibliography(sb)

    effective_suffix = id_suffix or segment_id or ''
    if sb.get('type') == 'scripture':
        return _build_scripture_entry(
            work=work,
            work_event=work_event,
            wb=wb,
            section_event=section_event,
            sb=sb,
            locator=locator,
            caller_locator_supplied=caller_locator_supplied,
            target_scope=target_scope,
            target_id=target_id,
            section_id=section_id,
            unit_id=unit_id,
            selection_id=selection_id,
            passage_id=passage_id,
            segment_id=segment_id,
            id_suffix=effective_suffix,
            files=files,
            extra_warnings=list(extra_warnings or []),
            extra_review_fields=list(extra_review_fields or []),
        )

    meta = work.get('metadata', {})
    provenance: dict[str, Any] = {}
    missing: list[str] = []
    review: list[str] = list(extra_review_fields or [])
    unverified: list[dict[str, Any]] = []
    verified: list[str] = []
    warnings: list[str] = list(extra_warnings or [])
    withheld_lines: list[str] = []

    def resolve_work_field(name: str, fallback: Any = None, *, required: bool = False, check_unverified: bool = True):
        in_wb = name in wb
        value = wb[name] if in_wb else fallback
        prov = citations._provenance(work_event, name, meta.get('edition_verification'))
        provenance[name] = prov
        has_val = bool(value) if name not in ('authors', 'editors', 'translators') else bool(value)
        status = _field_status(work_event, name, has_value=has_val, from_catalog=not in_wb and has_val)
        if required and not has_val:
            missing.append(name)
        elif has_val:
            if status == 'verified':
                verified.append(name)
            elif check_unverified:
                review.append(name)
                unverified.append({'field': name, 'status': status, 'origin': prov['origin'], 'evidence': prov['evidence']})
        return value, status

    book_title_raw, book_title_status = resolve_work_field('title', work.get('title'), required=True)
    publisher_raw, publisher_status = resolve_work_field('publisher', meta.get('publisher'), required=True)
    year_raw, year_status = resolve_work_field('year', meta.get('publication_year') or meta.get('year'), required=True)
    editors, editors_status = resolve_work_field('editors', citations._name_candidates(work, 'editor'))
    editors = editors or []
    volume_translators, volume_translators_status = resolve_work_field('translators', citations._name_candidates(work, 'translator'))
    volume_translators = volume_translators or []
    book_authors, book_authors_status = resolve_work_field('authors', citations._name_candidates(work, 'author'))
    book_authors = book_authors or []

    edition_raw, edition_status = resolve_work_field('edition', meta.get('edition'))
    volume_raw, volume_status = resolve_work_field('volume', meta.get('volume'))
    volume_title_raw, volume_title_status = resolve_work_field('volume_title', meta.get('volume_title'))
    book_short_title_raw, book_short_title_status = resolve_work_field('short_title', None)

    url_raw, url_status = resolve_work_field('url', None)
    doi_raw, doi_status = resolve_work_field('doi', None)

    if 'format' in wb and wb['format']:
        format_name = _clean(wb['format'])
        prov = citations._provenance(work_event, 'format', meta.get('edition_verification'))
        provenance['format'] = prov
        format_status = _field_status(work_event, 'format', has_value=True)
        if format_status == 'verified':
            verified.append('format')
        else:
            review.append('format')
            unverified.append({'field': 'format', 'status': format_status, 'origin': prov['origin'], 'evidence': prov['evidence']})
    else:
        format_name = _observed_format(files, meta)
        format_status = 'observed'
        provenance['format'] = {
            'origin': 'local_source_files',
            'status': 'observed',
            'evidence': 'Observed from the local source file format on disk.',
        }

    # Catalog ISBN is never silently promoted into verified CSL-JSON ISBN.
    isbn_raw = _clean(meta.get('isbn'), 100)
    if isbn_raw:
        provenance['isbn'] = {
            'origin': 'acquisition_catalog',
            'status': 'candidate',
            'evidence': _clean(meta.get('edition_verification') or 'Recorded in acquisition catalog metadata; verify against this copy.', 4000),
            'value': isbn_raw,
        }
        withheld_lines.append(f'Reading Room catalog ISBN (unverified): {isbn_raw}')

    citation_type = sb.get('type') or 'book'
    is_contribution = citation_type != 'book'
    authors = book_authors
    authors_status = book_authors_status
    translators = volume_translators
    translators_status = volume_translators_status
    contribution_title = ''
    contribution_title_status = 'missing'
    contribution_short_title = ''
    contribution_short_title_status = 'missing'
    container_authors: list[dict] = []
    container_authors_status = 'missing'

    if is_contribution:
        authors = sb.get('authors') or []
        contribution_title = _clean(sb.get('title'))
        for field in ('authors', 'title', 'type'):
            prov = citations._provenance(section_event, field)
            provenance['section.' + field] = prov
            raw_val = sb.get(field)
            is_missing = raw_val is None if field == 'authors' else not raw_val
            if is_missing:
                missing.append('section.' + field)
            else:
                st = _field_status(section_event, field, has_value=True)
                if st == 'verified':
                    verified.append('section.' + field)
                else:
                    review.append('section.' + field)
                    unverified.append({'field': 'section.' + field, 'status': st, 'origin': prov['origin'], 'evidence': prov['evidence']})
        authors_status = _field_status(section_event, 'authors', has_value=bool(authors))
        contribution_title_status = _field_status(section_event, 'title', has_value=bool(contribution_title))

        if sb.get('short_title'):
            contribution_short_title = _clean(sb['short_title'])
            prov = citations._provenance(section_event, 'short_title')
            provenance['section.short_title'] = prov
            contribution_short_title_status = _field_status(section_event, 'short_title', has_value=True)
            if contribution_short_title_status == 'verified':
                verified.append('section.short_title')
            else:
                review.append('section.short_title')
                unverified.append({'field': 'section.short_title', 'status': contribution_short_title_status, 'origin': prov['origin'], 'evidence': prov['evidence']})

        author_source = section_event.get('field_events', {}).get('authors', section_event)
        if author_source.get('origin') == 'source_byline' and any(person.get('literal') for person in authors):
            review.append('section.name_order')
            warnings.append(
                'The closing byline and contributor list verify this author. Confirm the structured name or intended bibliography name order before academic submission; no surname order was guessed.'
            )

        if sb.get('translators') is not None:
            translators = sb['translators']
            prov = citations._provenance(section_event, 'translators')
            provenance['section.translators'] = prov
            translators_status = _field_status(section_event, 'translators', has_value=True)
            if translators_status == 'verified':
                verified.append('section.translators')
            else:
                review.append('section.translators')
                unverified.append({'field': 'section.translators', 'status': translators_status, 'origin': prov['origin'], 'evidence': prov['evidence']})
            # When the section explicitly overrides translators, remove volume translator
            # from unverified_fields since the volume translator is not exported.
            unverified = [item for item in unverified if item['field'] != 'translators']
            review = [field for field in review if field != 'translators']

        # Keep containing book authors distinct from chapter authors (container-author / bookAuthor).
        if book_authors and not _names_equal(book_authors, authors):
            container_authors = book_authors
            container_authors_status = book_authors_status
            unverified = [
                {**item, 'field': 'container-author'} if item['field'] == 'authors' else item
                for item in unverified
            ]
            review = ['container-author' if field == 'authors' else field for field in review]
        elif book_authors and _names_equal(book_authors, authors):
            # Same author for chapter and monograph; omit duplicate container-author,
            # and let section.authors own the exported author's verification state.
            unverified = [item for item in unverified if item['field'] != 'authors']
            review = [field for field in review if field != 'authors']
        elif not editors and not book_authors:
            warnings.append('The contribution’s container has no verified author/editor credit.')
    elif section is not None:
        # Unstructured section or passage with edited-volume context or an attribution
        # override: never attribute to volume editors or silently present as verified.
        has_volume_editors = bool(editors) or any(c.get('role') == 'editor' for c in work.get('contributors', []))
        section_attr = section.get('attribution', '') or ''
        has_passage_override = bool(passage_id and edits.get((passage_id, 'attribution')))
        has_distinct_credit = (
            has_volume_editors
            or section_attr != work.get('author')
            or 'unverified' in section_attr.lower()
            or bool(edits.get((section['id'], 'attribution')))
            or has_passage_override
        )
        if has_distinct_credit:
            citation_extent = citation_extent or 'containing_work'
            review.append('section.authorship')
            if has_volume_editors:
                warnings.append(
                    'This export represents the containing volume because this section has no independently verified contribution bibliography. Do not attribute the section to the volume editors.'
                )
            else:
                warnings.append(
                    'This export represents the containing volume because this section or passage has a distinct or unverified attribution override without structured contribution bibliography.'
                )

    if not (authors or (not is_contribution and (editors or translators))):
        target_event = section_event if is_contribution else work_event
        target_bib = sb if is_contribution else wb
        if target_bib.get('authors') != [] or not citations._verified(target_event, 'authors'):
            missing.append('authors')

    # Catalog name-order warning matching citations.py
    for label, people in [('authors', authors), ('editors', editors), ('translators', translators)]:
        if people and label not in wb and not (label in sb and is_contribution):
            warnings.append(
                f'Catalog {label} retain their supplied name order. Verify structured names before academic submission.'
            )

    # Edition notes and discrepancies stay visible until resolved
    for key in ('edition_note', 'catalog_discrepancy', 'source_quality_note'):
        if meta.get(key):
            warnings.append(_clean(meta[key], 1500))
            if not (citations._verified(work_event, 'year') and 'edition' in wb and citations._verified(work_event, 'edition')):
                review.append('edition_context')

    if any(not f.get('available', True) for f in files if isinstance(f, dict)):
        warnings.append('One or more local source files for this book are currently unavailable on disk.')

    if not work_event:
        warnings.append(
            'No structured bibliography correction is recorded for this work; catalog details are unverified candidates, not verified bibliographic data.'
        )

    # Locator handling (printed page goes in CSL `page` only for contributions AND only if verified)
    csl_page: str | None = None
    locator_line: str | None = None
    if locator and locator.get('value'):
        loc_type = locator.get('type')
        loc_val = _clean(locator.get('value'), 500)
        loc_verified = bool(locator.get('verified'))
        # A provisional/disputed bibliography annotation cannot confirm its embedded locator,
        # whereas an explicit verified caller override remains trusted.
        from_unverified_annotation = (
            not caller_locator_supplied
            and locator.get('origin') == 'supplied_override'
            and sb.get('locator') is not None
            and not citations._verified(section_event, 'locator')
        )
        if from_unverified_annotation:
            loc_verified = False
        loc_status = (
            _field_status(section_event, 'locator', has_value=True)
            if from_unverified_annotation
            else 'unverified'
        )
        if loc_status == 'verified':
            loc_status = 'unverified'
        if loc_type == 'page':
            if loc_verified:
                verified.append('locator')
                full_contribution_pages = (
                    is_contribution
                    and not caller_locator_supplied
                    and not locator.get('partial_coverage')
                    and (
                        target_scope == 'section'
                        or (locator.get('origin') == 'supplied_override' and sb.get('locator') is not None)
                    )
                )
                if full_contribution_pages:
                    csl_page = loc_val
                else:
                    locator_line = f'Reading Room cited page: {loc_val} (verified)'
            else:
                review.append('locator')
                unverified.append({'field': 'locator', 'status': loc_status, 'origin': locator.get('origin', 'unknown'), 'evidence': locator.get('evidence', '')})
                status_tag = f' ({_STATUS_LABEL.get(loc_status, loc_status)})' if loc_status != 'unverified' else ''
                withheld_lines.append(
                    f'Reading Room unverified page locator{status_tag}: {loc_val} (verify against source)'
                )
        else:
            loc_display = _clean(locator.get('display') or loc_val, 500)
            locator_line = f"Reading Room locator: {loc_display} ({'verified' if loc_verified else _STATUS_LABEL.get(loc_status, loc_status)})"
            if loc_verified:
                verified.append('locator')
            elif require_locator or from_unverified_annotation:
                review.append('locator')
                unverified.append({'field': 'locator', 'status': loc_status, 'origin': locator.get('origin', 'unknown'), 'evidence': locator.get('evidence', '')})
    elif require_locator:
        missing.append('locator')

    # Structured DOI and URL: export into CSL slots only when verified; otherwise note explicitly.
    # For contributions, wb['doi'] belongs to the containing book, not the chapter/poem/entry.
    verified_doi = ''
    if doi_raw:
        normalized_doi = _normalize_doi(doi_raw)
        if is_contribution:
            withheld_lines.append(
                f'Reading Room containing-book DOI ({_STATUS_LABEL.get(doi_status, doi_status)}): {normalized_doi}'
            )
        elif doi_status == 'verified':
            verified_doi = normalized_doi
        else:
            withheld_lines.append(f'Reading Room unverified DOI ({_STATUS_LABEL.get(doi_status, doi_status)}): {normalized_doi}')

    verified_url: str | None = None
    if url_raw:
        safe_url = _safe_external_url(url_raw)
        if safe_url:
            if url_status == 'verified':
                verified_url = safe_url
            else:
                withheld_lines.append(f'Reading Room unverified URL ({_STATUS_LABEL.get(url_status, url_status)}): {safe_url}')
        else:
            parsed_raw = citations._url(url_raw)
            if parsed_raw and _is_personal_bookshare_url(parsed_raw):
                warnings.append('Personal Bookshare Web Reader URLs are omitted from Zotero URL fields.')
            else:
                warnings.append('Localhost URLs are omitted from Zotero URL fields.')

    missing = list(dict.fromkeys(missing))
    review = list(dict.fromkeys(review))
    warnings = list(dict.fromkeys(warnings))[:30]
    ready = not missing and not review and not unverified
    state = _verification_state(ready=ready, missing_fields=missing, unverified_fields=unverified)

    record_scope = citation_extent or citation_type
    csl_type = _CSL_TYPE_MAP.get(citation_type, 'book')
    book_title = _mark_text(book_title_raw, book_title_status) if book_title_raw else '[title unverified]'

    csl_item: dict[str, Any] = {
        'id': _csl_item_id(target_scope, target_id, effective_suffix),
        'type': csl_type,
    }

    if is_contribution:
        csl_item['title'] = (
            _mark_text(contribution_title, contribution_title_status)
            if contribution_title
            else '[contribution title unverified]'
        )
        if contribution_short_title:
            csl_item['title-short'] = _mark_text(contribution_short_title, contribution_short_title_status)
        csl_item['container-title'] = book_title
        if citation_type == 'poem':
            csl_item['genre'] = 'poem'
    else:
        csl_item['title'] = book_title
        if book_short_title_raw:
            csl_item['title-short'] = _mark_text(book_short_title_raw, book_short_title_status)

    csl_authors = _csl_names(authors, authors_status)
    if csl_authors:
        csl_item['author'] = csl_authors
    csl_editors = _csl_names(editors, editors_status)
    if csl_editors:
        csl_item['editor'] = csl_editors
    csl_translators = _csl_names(translators, translators_status)
    if csl_translators:
        csl_item['translator'] = csl_translators
    if container_authors:
        csl_container_authors = _csl_names(container_authors, container_authors_status)
        if csl_container_authors:
            csl_item['container-author'] = csl_container_authors

    if publisher_raw:
        csl_item['publisher'] = _mark_text(publisher_raw, publisher_status)
    issued = _csl_issued(year_raw, year_status)
    if issued:
        csl_item['issued'] = issued
    if edition_raw:
        csl_item['edition'] = _mark_text(edition_raw, edition_status)
    if volume_raw:
        csl_item['volume'] = _mark_text(volume_raw, volume_status)
    if volume_title_raw:
        csl_item['volume-title'] = _mark_text(volume_title_raw, volume_title_status)
    if csl_page:
        csl_item['page'] = csl_page
    if verified_doi:
        csl_item['DOI'] = verified_doi
    if verified_url:
        csl_item['URL'] = verified_url
    if format_name:
        csl_item['medium'] = _mark_text(format_name, format_status)

    csl_item['note'] = _format_note_lines(
        verification_state=state,
        ready=ready,
        record_scope=record_scope,
        target_scope=target_scope,
        format_name=format_name,
        format_status=format_status,
        edition=_clean(edition_raw),
        edition_status=edition_status,
        work_id=work['id'],
        edition_id=work.get('edition_id'),
        section_id=section_id,
        unit_id=unit_id,
        selection_id=selection_id,
        passage_id=passage_id,
        segment_id=segment_id,
        unverified_fields=unverified,
        missing_fields=missing,
        review_fields=review,
        withheld_lines=withheld_lines,
        locator_line=locator_line,
        warnings=warnings,
    )

    zotero_item = csl_item_to_zotero_item(
        csl_item,
        ready=ready,
        verification_state=state,
        unverified_statuses={item['status'] for item in unverified},
    )
    return {
        'csl_item': csl_item,
        'zotero_item': zotero_item,
        'ready': ready,
        'needs_review': not ready,
        'verification_state': state,
        'verified_fields': list(dict.fromkeys(verified)),
        'unverified_fields': unverified,
        'missing_fields': missing,
        'review_fields': review,
        'warnings': warnings,
        'provenance': provenance,
        'bibliography_required': True,
        'title_for_filename': contribution_title if is_contribution and contribution_title else _clean(book_title_raw),
    }


def _entry_from_citation(
    lib,
    citation: dict[str, Any],
    cat: dict,
    effective: dict,
    edits: dict,
    *,
    target_scope: str,
    target_id: str,
    caller_locator_supplied: bool = False,
    id_suffix: str = '',
    extra_segment_notes: set[str] | None = None,
) -> dict[str, Any]:
    identity = citation.get('source_identity', {})
    work_id = identity['work_id']
    if work_id not in effective:
        raise ValueError('This record’s book is no longer available in the current library.')
    work = effective[work_id]
    section_id = identity.get('section_id')
    passage_id = identity.get('passage_id')
    unit_id = identity.get('unit_id')
    segment_id = citation.get('segment_id') or identity.get('segment_id')
    selection_id = target_id if target_scope == 'selection' else None

    section = None
    if section_id:
        with lib._db() as db:
            row = db.execute('SELECT data FROM sections WHERE id=?', (section_id,)).fetchone()
            if row is not None:
                section = json.loads(row['data'])

    work_event, wb = citations._annotation(edits, work_id)
    unresolved_segment = False
    credit = None
    segment_credit = None
    seg_notes: set[str] = {str(n) for n in (extra_segment_notes or set()) if n}
    for note_val in citation.get('_segment_warning_notes') or []:
        if isinstance(note_val, str) and note_val:
            seg_notes.add(note_val)
    blocks: list[dict[str, Any]] = []
    if passage_id and (segment_id or section is None):
        with lib._db() as db:
            prow = db.execute('SELECT * FROM passages WHERE id=?', (passage_id,)).fetchone()
            if prow is not None and segment_id:
                blocks = block_records.blocks_in_range(db, prow['work_id'], prow['first_ordinal'], prow['last_ordinal'])
        if prow is None:
            from . import passage_history
            hist = passage_history.resolve(lib, passage_id, verify_bytes=True)
            if hist is not None:
                blocks = hist.get('blocks') or []
                hist_section = hist.get('section')
                if isinstance(hist_section, dict):
                    if section is None and hist_section.get('data'):
                        section = json.loads(hist_section['data'])
                    if not section_id and hist_section.get('id'):
                        section_id = hist_section['id']
    if segment_id:
        # Resolve exact component bibliography from the passage's recorded segments.
        from .passage_segments import segments_for_passage
        segment = next((s for s in segments_for_passage(passage_id, edits, blocks) if s['segment_id'] == segment_id), None)
        if segment is not None:
            sb = copy.deepcopy(segment['bibliography'])
            section_event = {k: v for k, v in segment['event'].items() if k not in ('value', 'field_events')}
            section_event['value'] = sb
            if segment.get('notes'):
                seg_notes.add(str(segment['notes']))
            section = {
                **(section or {'id': section_id or passage_id or target_id}),
                'attribution': segment.get('attribution', ''),
            }
            segment_credit = {'attribution': segment.get('attribution', ''), 'event': section_event}
        else:
            section_event, sb = {}, {}
            unresolved_segment = True
    else:
        section_event, sb = citations._annotation(edits, section_id, section.get('source_bibliography') if section else None) if section_id else ({}, {})
        if passage_id:
            if edits.get((passage_id, 'bibliography')):
                section_event, sb = citations._annotation(edits, passage_id, section_event)
            from .passage_curation import passage_credit
            credit = passage_credit(passage_id, edits)
            if credit:
                section = {
                    **(section or {'id': section_id or passage_id or target_id}),
                    'attribution': credit['attribution'],
                }

    file_ids = [f['file_id'] for f in identity.get('files', []) if isinstance(f, dict) and f.get('file_id')]
    files = _work_files(cat, work, file_ids or None)

    extra_review = [
        f for f in citation.get('review_fields', [])
        if f in (
            'section.authorship',
            'unit.boundaries',
            'unit.bibliography',
            'component.attribution',
            'component.user_correction',
            'locator.coverage',
            'ocr.low_confidence',
        )
    ]
    extra_warnings = [
        w for w in citation.get('warnings', [])
        if w not in seg_notes and any(phrase in w for phrase in (
            'boundaries require review',
            'containing-volume citation',
            'unresolved source type or credit',
            'unresolved source type or contributor credit',
            '2,000 source blocks',
            'source-block inspection limit',
            'separately credited',
            'Automatic component credits are withheld',
            'Passage contributor requires verification',
            'Section contributor requires verification',
            'Scripture scope requires verification',
            'Scripture classification is provisional',
            'Bible translation requires verification',
            'low-confidence OCR',
            'recognized on-device via OCR',
            'PDF page labels',
            'detected printed folios',
            'PDF page indices',
            'EPUB page markers and PDF blocks',
            'disagreed on at least one page',
            'Printed page evidence covers only part of this span',
            'Ignored a PDF page label',
            'No printed page label',
        ))
    ]
    if segment_credit is not None:
        from .passage_curation import credit_limitations
        extra_warnings = credit_limitations(extra_warnings, segment_credit)
    if credit:
        from .passage_curation import credit_limitations
        extra_warnings = credit_limitations(extra_warnings, credit)
    if passage_id and not segment_id:
        from .passage_segments import segment_conflict
        conflict = segment_conflict(passage_id, edits)
        if conflict and conflict not in extra_warnings:
            extra_warnings.append(conflict)
    if unresolved_segment:
        extra_review.append('component.attribution')
        extra_warnings.append('This source component could not be resolved against the current passage blocks; verify its credit before citing.')
    entry = _build_record_entry(
        work=work,
        work_event=work_event,
        wb=wb,
        section=section,
        section_event=section_event,
        sb=sb,
        edits=edits,
        files=files,
        target_scope='segment' if segment_id else target_scope,
        target_id=target_id,
        locator=citation.get('locator'),
        caller_locator_supplied=caller_locator_supplied,
        require_locator=target_scope in ('passage', 'selection'),
        section_id=section_id,
        unit_id=unit_id,
        selection_id=selection_id,
        passage_id=passage_id,
        segment_id=segment_id,
        id_suffix=id_suffix or segment_id or '',
        citation_extent=citation.get('citation_extent'),
        extra_warnings=extra_warnings,
        extra_review_fields=extra_review,
    )
    if seg_notes:
        entry['_segment_warning_notes'] = sorted(seg_notes)
    return entry


def export_csl_json(
    lib,
    target_id: str,
    *,
    scope: str | None = None,
    locator: Any = None,
    segment_id: str | None = None,
    _include_warning_provenance: bool = False,
) -> dict[str, Any]:
    """Build a CSL-JSON 1.0.2 export package for a book, section, unit, selection, or passage."""
    cat = lib._catalog()
    effective, edits = lib._effective(cat)
    resolved_scope = _resolve_scope(lib, target_id, scope, effective)
    if segment_id and resolved_scope != 'passage':
        raise ValueError('A source segment can be specified only when exporting a passage.')

    entries: list[dict[str, Any]] = []
    work_id: str
    section_id: str | None = None
    local_url: str

    caller_locator_supplied = locator is not None
    if resolved_scope == 'work':
        if target_id not in effective:
            raise ValueError('Unknown book.')
        work = effective[target_id]
        work_id = work['id']
        work_event, wb = citations._annotation(edits, work_id)
        files = _work_files(cat, work)
        resolved_locator = _resolve_supplied_locator(locator)
        entries.append(_build_record_entry(
            work=work,
            work_event=work_event,
            wb=wb,
            section=None,
            section_event={},
            sb={},
            edits=edits,
            files=files,
            target_scope='work',
            target_id=work_id,
            locator=resolved_locator,
            caller_locator_supplied=caller_locator_supplied,
            require_locator=False,
        ))
        local_url = local_base_url(lib) + '/books/' + work_id

    elif resolved_scope == 'section':
        from .pdf_ocr import summarize_blocks_ocr

        ocr_precomputed = None
        all_file_ids: list[str] = []
        has_pdf_beyond_2000 = False
        with lib._db() as db:
            row = db.execute('SELECT work_id, data FROM sections WHERE id=?', (target_id,)).fetchone()
            if row is None:
                raise ValueError('Unknown section.')
            work_id = row['work_id']
            section = json.loads(row['data'])
            section_blocks = block_records.blocks_for_section(db, target_id, limit=2001)
            if len(section_blocks) > 2000:
                seen_fids: set[str] = set()

                def _stream_section_ocr():
                    nonlocal has_pdf_beyond_2000
                    for idx, blk in enumerate(block_records.iter_blocks_for_section(db, target_id)):
                        fid = blk.get('file_id')
                        if fid and fid not in seen_fids:
                            seen_fids.add(fid)
                            all_file_ids.append(fid)
                        if idx >= 2000 and Path(blk.get('path') or '').suffix.lower() == '.pdf' and blk.get('kind') != 'pagebreak' and not blk.get('is_boilerplate'):
                            has_pdf_beyond_2000 = True
                        yield blk

                ocr_precomputed = summarize_blocks_ocr(_stream_section_ocr())
            else:
                all_file_ids = list(dict.fromkeys(b['file_id'] for b in section_blocks if b.get('file_id')))
                ocr_precomputed = summarize_blocks_ocr(section_blocks)
        if work_id not in effective:
            raise ValueError('Unknown book for this section.')
        work = effective[work_id]
        section_id = target_id
        files = _work_files(cat, work, all_file_ids or None)
        _verify_section_files(cat, work, files)
        work_event, wb = citations._annotation(edits, work_id)
        section_event, sb = citations._annotation(edits, target_id, section.get('source_bibliography'))
        resolved_locator = _resolve_supplied_locator(locator)
        extra_warnings: list[str] = []
        extra_review: list[str] = []
        citations._ocr_citation_assessment(section_blocks, extra_review, extra_warnings, precomputed=ocr_precomputed)
        if resolved_locator is None:
            resolved_locator = _resolve_supplied_locator(sb.get('locator'))
            if resolved_locator is None and sb.get('type') != 'scripture':
                cand_warnings: list[str] = []
                cand = citations._locator(lib, {}, section_blocks[:2000], section, None, cand_warnings)
                if cand.get('origin') == 'source_page_markers':
                    if has_pdf_beyond_2000:
                        resolved_locator = {
                            **cand,
                            'verified': False,
                            'status': 'pending_verification',
                            'origin': 'mixed_epub_pdf_partial',
                            'partial_coverage': True,
                            'evidence': 'Explicit EPUB page labels cover only the EPUB portion of this mixed EPUB/PDF section; PDF blocks lack verified printed page numbers.',
                        }
                        extra_warnings.append(
                            'This section spans both EPUB page markers and PDF blocks; printed page coverage is incomplete and requires verification against both sources before submission.'
                        )
                    else:
                        resolved_locator = _epub_page_locator(section_blocks[:2000])
                elif cand.get('origin') in citations.PDF_PAGE_EVIDENCE_ORIGINS:
                    resolved_locator = cand
                    extra_warnings.extend(cand_warnings)
            if len(section_blocks) > 2000 and resolved_locator and resolved_locator.get('origin') in (
                'source_page_markers',
                *citations.PDF_PAGE_EVIDENCE_ORIGINS,
            ):
                resolved_locator = {
                    **resolved_locator,
                    'verified': False,
                    'partial_coverage': True,
                }
                extra_warnings.append(
                    'This section spans more than 2,000 source blocks; page-range coverage is incomplete. Verify the full page range against the source.'
                )
                extra_review.append('locator.coverage')
        entries.append(_build_record_entry(
            work=work,
            work_event=work_event,
            wb=wb,
            section=section,
            section_event=section_event,
            sb=sb,
            edits=edits,
            files=files,
            target_scope='section',
            target_id=target_id,
            locator=resolved_locator,
            caller_locator_supplied=caller_locator_supplied,
            require_locator=False,
            section_id=section_id,
            extra_warnings=extra_warnings,
            extra_review_fields=extra_review,
        ))
        local_url = local_base_url(lib) + '/bibliography/' + target_id

    elif resolved_scope == 'unit':
        from . import unit_citations

        unit, work, blocks, sections = unit_citations._load_unit(lib, target_id)
        unit_citations._verify_files(lib, work, blocks)
        groups = unit_citations._credit_groups(lib, unit, blocks, sections, edits)
        if len(groups) > 1 or (len(groups) == 1 and groups[0]['key'] != ('section', unit['root_section_id'])):
            if len(groups) > 1 and locator is not None:
                raise ValueError('A single locator override cannot cover separately credited reading-unit components.')
            work_id = work['id']
            section_id = unit['root_section_id']
            seen_suffixes: set[str] = set()
            for idx, group in enumerate(groups):
                component = group['component']
                if component:
                    component['blocks'] = group['blocks']
                rendered = unit_citations._render_extent(
                    lib,
                    work,
                    group['section'],
                    group['blocks'],
                    edits,
                    passage_id=group['passage_id'],
                    component=component,
                    locator=locator,
                )
                if group['conflict']:
                    unit_citations._review(rendered, 'component.user_correction', group['conflict'])
                if unit.get('structure_status') != 'supported':
                    unit_citations._review(
                        rendered,
                        'unit.boundaries',
                        'The reading unit’s complete boundaries require review; its source text remains available.',
                    )
                if rendered['metadata']['type'] == 'book' and any(
                    c.get('role') == 'editor' for c in work.get('contributors', [])
                ):
                    rendered['citation_extent'] = 'containing_work'
                    unit_citations._review(
                        rendered,
                        'unit.bibliography',
                        'This is a containing-volume citation. The complete unit has no independently verified contribution bibliography; a passage-specific credit does not establish it.',
                    )
                unit_citations._decorate(lib, rendered, unit, 'unit', target_id, group['blocks'])
                group_notes: set[str] = set()
                if component and component.get('notes'):
                    group_notes.add(str(component['notes']))
                base_suffix = ''
                if len(groups) > 1:
                    raw_suffix = (component.get('segment_id') if component else None) or group['passage_id'] or f'part-{idx + 1}'
                    base_suffix = raw_suffix
                    if base_suffix in seen_suffixes:
                        base_suffix = f'{raw_suffix}-{idx + 1}'
                    seen_suffixes.add(base_suffix)
                entries.append(_entry_from_citation(
                    lib,
                    rendered,
                    cat,
                    effective,
                    edits,
                    target_scope='unit',
                    target_id=target_id,
                    caller_locator_supplied=caller_locator_supplied and len(groups) == 1,
                    id_suffix=base_suffix,
                    extra_segment_notes=group_notes or None,
                ))
            local_url = local_base_url(lib) + '/cite/unit/' + target_id
        else:
            citation = lib.cite_unit(target_id, locator=locator)
            work_id = citation['source_identity']['work_id']
            section_id = citation['source_identity'].get('section_id')
            entries.append(_entry_from_citation(
                lib,
                citation,
                cat,
                effective,
                edits,
                target_scope='unit',
                target_id=target_id,
                caller_locator_supplied=caller_locator_supplied,
            ))
            local_url = citation.get('links', {}).get('local_citation') or (local_base_url(lib) + '/cite/unit/' + target_id)

    elif resolved_scope == 'selection':
        citation = lib.cite_selection(target_id, locator=locator)
        work_id = citation['source_identity']['work_id']
        section_id = citation['source_identity'].get('section_id')
        if citation.get('component_citations'):
            for idx, component in enumerate(citation['component_citations']):
                suffix = component.get('segment_id') or f'part-{idx + 1}'
                entries.append(_entry_from_citation(
                    lib,
                    component,
                    cat,
                    effective,
                    edits,
                    target_scope='selection',
                    target_id=target_id,
                    caller_locator_supplied=False,
                    id_suffix=suffix,
                ))
        else:
            entries.append(_entry_from_citation(
                lib,
                citation,
                cat,
                effective,
                edits,
                target_scope='selection',
                target_id=target_id,
                caller_locator_supplied=caller_locator_supplied,
            ))
        local_url = citation.get('links', {}).get('local_citation') or (local_base_url(lib) + '/cite/selection/' + target_id)

    else:  # passage
        try:
            citation = lib.cite(target_id, locator=locator, segment_id=segment_id, _include_warning_provenance=True)
        except TypeError as exc:
            if '_include_warning_provenance' not in str(exc):
                raise
            citation = lib.cite(target_id, locator=locator, segment_id=segment_id)
        work_id = citation['source_identity']['work_id']
        section_id = citation['source_identity'].get('section_id')
        if citation.get('component_citations') and not segment_id:
            if locator is not None:
                raise ValueError('A single locator override cannot cover separately credited passage components. Choose a segment with --segment.')
            for idx, component in enumerate(citation['component_citations']):
                suffix = component.get('segment_id') or f'part-{idx + 1}'
                entries.append(_entry_from_citation(
                    lib,
                    component,
                    cat,
                    effective,
                    edits,
                    target_scope='passage',
                    target_id=target_id,
                    caller_locator_supplied=False,
                    id_suffix=suffix,
                ))
        else:
            if not segment_id and citation.get('metadata_scope') == 'segment' and locator is not None:
                raise ValueError('A single locator override requires --segment for segmented passages. Choose a segment with --segment.')
            entries.append(_entry_from_citation(
                lib,
                citation,
                cat,
                effective,
                edits,
                target_scope='passage',
                target_id=target_id,
                caller_locator_supplied=caller_locator_supplied,
            ))
        local_url = citation.get('links', {}).get('local_citation') or (local_base_url(lib) + '/cite/' + target_id)

    all_verified = list(dict.fromkeys(f for e in entries for f in e['verified_fields']))
    all_missing = list(dict.fromkeys(f for e in entries for f in e['missing_fields']))
    all_review = list(dict.fromkeys(f for e in entries for f in e['review_fields']))
    all_warnings = list(dict.fromkeys(w for e in entries for w in e['warnings']))
    if len(entries) > 1:
        all_warnings.insert(
            0,
            f'This target contains {len(entries)} separately credited components exported as separate CSL-JSON items; their credits were not merged.',
        )
    all_unverified: list[dict[str, Any]] = []
    seen_unverified: set[tuple[str, str]] = set()
    for entry in entries:
        for item in entry['unverified_fields']:
            key = (item['field'], item['status'])
            if key not in seen_unverified:
                seen_unverified.add(key)
                all_unverified.append(item)

    ready = all(e['ready'] for e in entries)
    state = _verification_state(ready=ready, missing_fields=all_missing, unverified_fields=all_unverified)
    provenance = entries[0]['provenance'] if len(entries) == 1 else {
        f'component_{i}': e['provenance'] for i, e in enumerate(entries)
    }
    target_scope_out = 'segment' if segment_id else resolved_scope
    filename = _safe_filename(entries[0]['title_for_filename'], target_scope_out, target_id)
    package = {
        'schema': CSL_SCHEMA_VERSION,
        'target_id': target_id,
        'target_scope': target_scope_out,
        'work_id': work_id,
        'section_id': section_id,
        'ready': ready,
        'needs_review': not ready,
        'verification_state': state,
        'bibliography_required': any(e['bibliography_required'] for e in entries),
        'verified_fields': all_verified,
        'unverified_fields': all_unverified,
        'missing_fields': all_missing,
        'review_fields': all_review,
        'warnings': all_warnings[:30],
        'provenance': provenance,
        'items': [e['csl_item'] for e in entries],
        'zotero_items': [e['zotero_item'] for e in entries],
        'filename': filename,
        'local_url': local_url,
    }
    if _include_warning_provenance:
        package['_segment_warning_notes'] = list(
            dict.fromkeys(note for e in entries for note in e.get('_segment_warning_notes', ()))
        )
    return package


def _http_client(timeout: float, client: httpx.Client | None):
    if client is not None:
        return nullcontext(client)
    return httpx.Client(trust_env=False, follow_redirects=False, timeout=timeout)


def check_zotero_local(
    zotero_url: str | None = None,
    *,
    timeout: float = 2.0,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Check whether Zotero desktop's local connector server is listening on loopback."""
    base = validate_zotero_url(zotero_url)
    headers = {'X-Zotero-Connector-API-Version': ZOTERO_API_VERSION}
    try:
        with _http_client(timeout, client) as http:
            response = http.get(f'{base}/connector/ping', headers=headers)
    except (httpx.HTTPError, OSError):
        return {
            'running': False,
            'endpoint': base,
            'status': 'not_running',
            'version': None,
            'message': (
                f'Zotero does not appear to be running on this computer ({base}). '
                'Start Zotero desktop and try again, or download CSL-JSON and import it using File → Import in Zotero.'
            ),
        }

    version = response.headers.get('x-zotero-version')
    looks_like_zotero = (
        response.status_code == 200
        and (
            'zotero' in response.text.lower()
            or bool(version)
            or bool(response.headers.get('x-zotero-connector-api-version'))
        )
    )
    if looks_like_zotero:
        suffix = f' (Zotero {version})' if version else ''
        return {
            'running': True,
            'endpoint': base,
            'status': 'running',
            'version': version,
            'message': f'Zotero local connector is running at {base}{suffix}.',
        }
    return {
        'running': False,
        'endpoint': base,
        'status': 'unexpected_response',
        'version': version,
        'message': (
            f'The local service at {base} did not respond as Zotero (HTTP {response.status_code}). '
            'Verify that Zotero desktop is open, or download CSL-JSON and import it using File → Import in Zotero.'
        ),
    }


def send_to_zotero(
    lib,
    target_id: str,
    *,
    scope: str | None = None,
    locator: Any = None,
    segment_id: str | None = None,
    zotero_url: str | None = None,
    timeout: float = 5.0,
    client: httpx.Client | None = None,
    _include_warning_provenance: bool = False,
) -> dict[str, Any]:
    """Send a Reading Room record directly to a running local Zotero desktop instance."""
    exported = export_csl_json(
        lib,
        target_id,
        scope=scope,
        locator=locator,
        segment_id=segment_id,
        _include_warning_provenance=_include_warning_provenance,
    )
    base = zotero_base_url(lib, zotero_url)
    ping = check_zotero_local(base, timeout=min(timeout, 2.0), client=client)
    if not ping['running']:
        return {
            'sent': False,
            'zotero_running': False,
            'status': 'zotero_unavailable',
            'endpoint': base,
            'message': ping['message'],
            'items_sent': 0,
            'session_id': None,
            'export': exported,
        }

    session_id = 'reading-room-' + secrets.token_hex(12)
    payload = {
        'sessionID': session_id,
        'uri': exported['local_url'],
        'items': exported['zotero_items'],
    }
    headers = {
        'Content-Type': 'application/json',
        'X-Zotero-Connector-API-Version': ZOTERO_API_VERSION,
    }
    try:
        with _http_client(timeout, client) as http:
            response = http.post(f'{base}/connector/saveItems', json=payload, headers=headers)
    except (httpx.ConnectError, httpx.ConnectTimeout):
        return {
            'sent': False,
            'zotero_running': False,
            'status': 'zotero_unavailable',
            'endpoint': base,
            'message': (
                f'Lost connection to Zotero at {base} before saving. '
                'Check that Zotero desktop is still open, or download CSL-JSON and import it with File → Import.'
            ),
            'items_sent': 0,
            'session_id': session_id,
            'export': exported,
        }
    except (httpx.HTTPError, OSError):
        return {
            'sent': False,
            'zotero_running': True,
            'status': 'zotero_uncertain',
            'endpoint': base,
            'message': (
                f'The request to Zotero at {base} timed out or closed before a confirmation arrived; '
                'the record may already have been saved. Check your selected Zotero collection before retrying or importing CSL-JSON.'
            ),
            'items_sent': 0,
            'session_id': session_id,
            'export': exported,
        }

    if response.status_code in (200, 201):
        count = len(exported['zotero_items'])
        noun = 'record' if count == 1 else 'records'
        if exported['ready']:
            message = f'Sent {count} verified {noun} to Zotero.'
        else:
            message = (
                f'Sent {count} {noun} to Zotero with unverified or provisional fields explicitly marked. '
                'Review the flagged fields in Zotero or the Reading Room before citing.'
            )
        return {
            'sent': True,
            'zotero_running': True,
            'status': 'sent',
            'endpoint': base,
            'message': message,
            'items_sent': count,
            'session_id': session_id,
            'export': exported,
        }

    if response.status_code == 409:
        message = (
            'Zotero reported a save-session conflict (HTTP 409). Retry the send, '
            'or download CSL-JSON and import it with File → Import in Zotero.'
        )
    else:
        message = (
            f'Zotero could not save the record right now (HTTP {response.status_code}). '
            'Check that Zotero is unlocked with a writable library selected and no dialog blocking it, '
            'or download CSL-JSON and import it with File → Import.'
        )
    return {
        'sent': False,
        'zotero_running': True,
        'status': 'zotero_rejected',
        'endpoint': base,
        'message': message,
        'items_sent': 0,
        'session_id': session_id,
        'export': exported,
    }


def add_zotero_parser(subparsers):
    from .cli import _add_project_tracking_args

    cmd = subparsers.add_parser(
        'zotero',
        help='Export verified bibliographic records as CSL-JSON or send them to local Zotero desktop',
    )
    cmd.add_argument('action', choices=['export', 'send', 'status'], default='export', nargs='?')
    cmd.add_argument('target_id', nargs='?', help='Book, section, reading unit, selection, or passage ID')
    cmd.add_argument('--scope', choices=list(SCOPES), default=None, help='Explicit target scope (usually auto-detected)')
    cmd.add_argument('--locator', help='Optional JSON locator with type, value, verified, and evidence')
    cmd.add_argument('--segment', help='Passage source-component segment ID')
    cmd.add_argument('--output', type=Path, help='Write pure CSL-JSON array to this new file path (export only)')
    cmd.add_argument('--zotero-url', default=None, help=f'Loopback Zotero connector URL (default {DEFAULT_ZOTERO_URL})')
    _add_project_tracking_args(cmd)
    return cmd


def run_zotero_cli(lib, args):
    from .cli import _parse_cli_json, _prepare_cli_context
    from .work_record_cli import _write_export_file
    from .work_records import CLI_PRODUCER, record_cli_project_activity

    project_id, actor, checkpoint = _prepare_cli_context(lib, args)
    if args.action == 'status':
        if args.target_id or args.output or args.locator or args.segment or args.scope:
            raise ValueError('zotero status accepts only --zotero-url and --json.')
        if checkpoint is not None:
            checkpoint.enforce_project_policy('zotero_status')
        return lib.zotero_status(zotero_url=args.zotero_url)
    if not args.target_id:
        raise ValueError('Provide a book, section, reading unit, selection, or passage ID.')
    locator = _parse_cli_json(args.locator, '--locator') if args.locator else None
    if checkpoint is not None:
        checkpoint.enforce_project_policy('zotero')
    if args.action == 'export':
        if args.zotero_url is not None:
            raise ValueError('--zotero-url applies to zotero send and zotero status, not CSL-JSON export.')
        if checkpoint is not None:
            result = export_csl_json(
                lib,
                args.target_id,
                scope=args.scope,
                locator=locator,
                segment_id=args.segment,
                _include_warning_provenance=True,
            )
            source_policy = checkpoint.resolve_source_policy(str(result.get('work_id') or ''))
            result = checkpoint.apply_zotero_bounds(result, source_policy)
        else:
            result = lib.export_csl_json(args.target_id, scope=args.scope, locator=locator, segment_id=args.segment)
        if args.output is not None:
            _write_export_file(args.output, json.dumps(result['items'], ensure_ascii=False, indent=2) + '\n')
            result = {**result, 'output_path': str(args.output)}
    else:
        if args.output is not None:
            raise ValueError('--output applies to zotero export, not zotero send.')
        if checkpoint is not None:
            result = send_to_zotero(
                lib,
                args.target_id,
                scope=args.scope,
                locator=locator,
                segment_id=args.segment,
                zotero_url=args.zotero_url,
                _include_warning_provenance=True,
            )
            work_id = str((result.get('export') or {}).get('work_id') or '')
            source_policy = checkpoint.resolve_source_policy(work_id)
            result = checkpoint.apply_zotero_bounds(result, source_policy)
        else:
            result = lib.send_to_zotero(
                args.target_id,
                scope=args.scope,
                locator=locator,
                segment_id=args.segment,
                zotero_url=args.zotero_url,
            )
    if project_id is not None:
        assert actor is not None
        record_cli_project_activity(
            lib,
            project_id,
            action=f'zotero_{args.action}',
            result=result,
            actor=actor,
            context={'target_id': args.target_id, 'scope': args.scope, 'segment_id': args.segment},
            producer=CLI_PRODUCER,
        )
    return result


def register_zotero_routes(app, library, form, call, identifier) -> None:
    """Register loopback-safe Zotero CSL-JSON export and local send API endpoints."""

    def _parse_locator_fields(data: dict[str, str], *, allow_verified: bool) -> dict[str, Any] | None:
        value = data.get('locator_value', '').strip()
        if not value:
            return None
        return {
            'type': data.get('locator_type', 'section') or 'section',
            'value': value,
            'verified': bool(allow_verified and data.get('locator_verified') == 'yes'),
            'evidence': data.get('locator_evidence', '').strip() if allow_verified else '',
        }

    def _parse_scope(raw: str) -> str | None:
        cleaned = raw.strip()
        if not cleaned:
            return None
        if cleaned not in SCOPES:
            raise HTTPException(400, 'Choose work, section, unit, selection, or passage as the export scope.')
        return cleaned

    @app.get('/api/zotero/status', response_model=ZoteroStatusResponse)
    async def api_zotero_status() -> dict[str, Any]:
        return await call('zotero_status')

    @app.get('/api/zotero/export/{target_id}')
    async def api_zotero_export(
        target_id: str,
        scope: str = Query('', max_length=20),
        segment: str = Query('', max_length=160),
        locator_type: str = Query('', max_length=20),
        locator_value: str = Query('', max_length=300),
        format: str = Query('json', max_length=10),
    ) -> Any:
        if format not in ('json', 'csl'):
            raise HTTPException(400, 'Choose json or csl for Zotero export.')
        locator = _parse_locator_fields({'locator_type': locator_type, 'locator_value': locator_value}, allow_verified=False)
        exported = await call(
            'export_csl_json',
            identifier(target_id),
            scope=_parse_scope(scope),
            locator=locator,
            segment_id=identifier(segment) if segment else None,
        )
        if format == 'csl':
            return JSONResponse(
                exported['items'],
                media_type='application/vnd.citationstyles.csl+json',
                headers={'Content-Disposition': f'attachment; filename="{exported["filename"]}"'},
            )
        return exported

    from .ui_models import UiAction
    action_extra = {
        'requestBody': {'required': True, 'content': {'application/json': {'schema': UiAction.model_json_schema()}}},
        'parameters': [{'in': 'header', 'name': 'X-CSRF-Token', 'required': True, 'schema': {'type': 'string'}}],
    }

    @app.post('/api/zotero/export/{target_id}', openapi_extra=action_extra)
    async def api_zotero_export_download(request: Request, target_id: str) -> JSONResponse:
        data = await form(request)
        segment = data.get('segment', '').strip()
        exported = await call(
            'export_csl_json',
            identifier(target_id),
            scope=_parse_scope(data.get('scope', '')),
            locator=_parse_locator_fields(data, allow_verified=True),
            segment_id=identifier(segment) if segment else None,
        )
        return JSONResponse(
            exported['items'],
            media_type='application/vnd.citationstyles.csl+json',
            headers={'Content-Disposition': f'attachment; filename="{exported["filename"]}"'},
        )

    @app.post('/api/zotero/send/{target_id}', response_model=ZoteroSendResponse, openapi_extra=action_extra)
    async def api_zotero_send(request: Request, target_id: str) -> dict[str, Any]:
        # Never accept a client-supplied zotero_url over HTTP; use only server loopback config.
        data = await form(request)
        segment = data.get('segment', '').strip()
        result = await call(
            'send_to_zotero',
            identifier(target_id),
            scope=_parse_scope(data.get('scope', '')),
            locator=_parse_locator_fields(data, allow_verified=True),
            segment_id=identifier(segment) if segment else None,
        )
        exported = result['export']
        return {
            'sent': result['sent'],
            'zotero_running': result['zotero_running'],
            'status': result['status'],
            'endpoint': result['endpoint'],
            'message': result['message'],
            'items_sent': result['items_sent'],
            'session_id': result['session_id'],
            'target_id': exported['target_id'],
            'target_scope': exported['target_scope'],
            'verification_state': exported['verification_state'],
            'ready': exported['ready'],
            'needs_review': exported['needs_review'],
            'missing_fields': exported['missing_fields'],
            'review_fields': exported['review_fields'],
            'unverified_fields': exported['unverified_fields'],
            'warnings': exported['warnings'],
            'filename': exported['filename'],
            'csl_item_count': len(exported['items']),
        }
