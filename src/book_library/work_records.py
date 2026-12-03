"""Reading Room adapter connecting private Projects to the standalone work-record component.

Work-record files live strictly inside ``<library_root>/.library/work-records/``,
survive index rebuilds and storage compaction, are included in ``.library``
backups, and are never deleted automatically.

Synchronization invariant: any operation touching both ``projects.json`` and a
project's work record acquires ``writer(lib.state)`` first, then the per-record
work-record lock inside ``WorkRecordStore``.

All Reading Room UI, CLI, library-action hooks, and future MCP/agent callers
route project-scoped recording through ``record_project_activity`` so one place
enforces actor attribution, semantic/input validation, pending-governance
recovery, chain verification, and the rule that disabled projects record
nothing and create no files on disk.
"""
from __future__ import annotations

import copy
import re
from typing import Any

from .projects import (
    _UNSET,
    _apply_project_update_locked,
    _build_project_record_locked,
    _clean_id,
    _decorate_project,
    _require_project,
    _save_store,
    get_project,
    load_store,
)
from .storage import uid, writer
from .work_record import (
    Actor,
    ExportContext,
    MAX_SUMMARY,
    WorkRecordIntegrityError,
    WorkRecordStore,
    validate_attestation,
    validate_category,
    validate_details,
    validate_entry_semantics,
    validate_entry_type,
    validate_identifier,
    validate_line,
    validate_multiline,
    validate_producer,
    validate_timestamp,
)

WORK_RECORDS_DIRNAME = 'work-records'
MAX_NOTE = 4_000
MAX_QUOTATION_EXCERPT = 500
_BLOCK_ORDINAL_RE = re.compile(r'\bblock\s+\d+\b', re.IGNORECASE)


def _has_project_id(project_id: Any) -> bool:
    if project_id is None:
        return False
    if isinstance(project_id, str):
        return bool(project_id.strip())
    raise ValueError('Invalid project identifier.')


def work_record_store(lib) -> WorkRecordStore:
    """Return the standalone WorkRecordStore rooted in private ``.library`` state."""
    return WorkRecordStore(lib.state / WORK_RECORDS_DIRNAME)


def _parent_label(project: dict[str, Any]) -> str:
    parent_type = project.get('parent_type')
    parent_title = str(project.get('parent_title') or '').strip()
    parent_term = str(project.get('parent_term') or '').strip()
    if parent_type == 'course':
        return f'Course: {parent_title} ({parent_term})' if parent_term else f'Course: {parent_title}'
    if parent_type == 'series':
        return f'Series: {parent_title}'
    return 'Standalone project'


def _combined_ai_policy(project: dict[str, Any]) -> str:
    course_policy = str(project.get('course_ai_policy') or '').strip()
    project_policy = str(project.get('ai_policy') or '').strip()
    if course_policy and project_policy:
        return f'Course syllabus policy:\n{course_policy}\n\nProject policy note:\n{project_policy}'
    return course_policy or project_policy


def build_export_context(project: dict[str, Any]) -> ExportContext:
    return ExportContext(
        project_id=str(project['id']),
        project_title=str(project.get('title') or ''),
        parent_label=_parent_label(project),
        ai_policy=_combined_ai_policy(project),
    )


_ALLOWED_TARGET_UPDATE_KEYS = frozenset({
    'title',
    'description',
    'ai_policy',
    'course_id',
    'series_id',
    'work_record_enabled',
    'updated_at',
})


def _flush_pending_governance_locked(
    lib,
    projects_store: dict[str, Any],
    project: dict[str, Any],
    wr_store: WorkRecordStore,
) -> None:
    """Complete any unfinished toggle governance event persisted on ``project`` (caller holds writer)."""
    pending = project.get('work_record_pending_event')
    if not pending:
        return
    project_id = project['id']
    wr_store.recover(project_id)
    existing_entries = wr_store.entries(project_id)
    if not any(entry.entry_id == pending['entry_id'] for entry in existing_entries):
        wr_store.append(
            project_id,
            actor=Actor.user(),
            entry_type=pending['entry_type'],
            category='record_event',
            producer=pending['producer'],
            summary=pending['summary'],
            details=pending['details'],
            entry_id=pending['entry_id'],
        )
    target_updates = pending.get('target_updates')
    if isinstance(target_updates, dict):
        for key, value in target_updates.items():
            if key in _ALLOWED_TARGET_UPDATE_KEYS:
                project[key] = value
    project['work_record_pending_event'] = None
    _save_store(lib, projects_store)


def _is_unsafe_char(ch: str, *, allow_whitespace: bool = False) -> bool:
    code = ord(ch)
    if 0xD800 <= code <= 0xDFFF or code == 127:
        return True
    if code < 32:
        return not (allow_whitespace and ch in ('\n', '\t'))
    return False


def _clip_line(value: Any, maximum: int = MAX_SUMMARY) -> str:
    """Normalize text onto one clean UTF-8 line without control/surrogate characters."""
    raw = str(value or '')
    cleaned = ' '.join(''.join(' ' if _is_unsafe_char(ch) else ch for ch in raw).split())
    if len(cleaned) <= maximum:
        return cleaned
    return cleaned[: max(1, maximum - 1)].rstrip() + '…'


def _clip_multiline(value: Any, maximum: int = MAX_QUOTATION_EXCERPT) -> str:
    """Normalize multiline UTF-8 text without unsafe control or surrogate characters."""
    raw = str(value or '').replace('\r\n', '\n').replace('\r', '\n')
    cleaned = ''.join(ch for ch in raw if not _is_unsafe_char(ch, allow_whitespace=True)).strip()
    if len(cleaned) <= maximum:
        return cleaned
    return cleaned[: max(1, maximum - 1)].rstrip() + '…'


def _extract_locator_info(
    citation: dict[str, Any] | None,
) -> tuple[str, str | None, str | None, str | None]:
    """Return ``(display, type, origin, printed_page)`` from a source-backed citation locator.

    Never fabricates a printed page or treats extraction block ordinals as citation locators.
    """
    loc = (citation or {}).get('locator')
    if not isinstance(loc, dict):
        return '', None, None, None
    loc_type = _clip_line(loc.get('type'), 100) if isinstance(loc.get('type'), str) and loc.get('type').strip() else None
    loc_origin = _clip_line(loc.get('origin'), 100) if isinstance(loc.get('origin'), str) and loc.get('origin').strip() else None
    loc_value = _clip_line(loc.get('value'), 200) if isinstance(loc.get('value'), str) and loc.get('value').strip() else None
    loc_display = _clip_line(loc.get('display') or '', 400)
    printed_page: str | None = None
    if loc_type == 'page' and loc_value and (loc_origin == 'source_page_markers' or loc.get('verified') is True):
        printed_page = loc_value
    return loc_display, loc_type, loc_origin, printed_page


def _locator_suffix(locator_display: str, printed_page: str | None) -> str:
    if printed_page:
        return f' (p. {printed_page})'
    if locator_display:
        return f' ({locator_display})'
    return ''


def initialize_project_work_record(
    lib,
    project: dict[str, Any],
    *,
    producer: str = 'reading_room',
) -> dict[str, Any] | None:
    """Record the opening governance entry when a new project starts with work recording on."""
    cleaned_producer = validate_producer(producer)
    if not project.get('work_record_enabled'):
        return None
    store = work_record_store(lib)
    entry = store.append(
        project['id'],
        actor=Actor.user(),
        entry_type='work_record_enabled',
        category='record_event',
        producer=cleaned_producer,
        summary='Enabled Project work record.',
        details={
            'enabled': True,
            'source': project.get('work_record_source', 'default'),
        },
    )
    return entry.to_dict()


def create_project_with_work_record(
    lib,
    *,
    title: str,
    course_id: str | None = None,
    series_id: str | None = None,
    description: str = '',
    ai_policy: str = '',
    work_record_enabled: bool | None = None,
    producer: str = 'reading_room',
) -> dict[str, Any]:
    """Atomically create a Project and initialize its work record before committing projects.json."""
    cleaned_producer = validate_producer(producer)
    wr_store = work_record_store(lib)
    with writer(lib.state):
        store = load_store(lib)
        record, decorated = _build_project_record_locked(
            store,
            title=title,
            course_id=course_id,
            series_id=series_id,
            description=description,
            ai_policy=ai_policy,
            work_record_enabled=work_record_enabled,
        )
        if decorated['work_record_enabled']:
            wr_store.append(
                record['id'],
                actor=Actor.user(),
                entry_type='work_record_enabled',
                category='record_event',
                producer=cleaned_producer,
                summary='Enabled Project work record.',
                details={
                    'enabled': True,
                    'source': decorated.get('work_record_source', 'default'),
                },
            )
        store['projects'][record['id']] = record
        _save_store(lib, store)
        return decorated


def _toggle_and_update_project_locked(
    lib,
    project_id: str,
    *,
    title: Any = _UNSET,
    description: Any = _UNSET,
    ai_policy: Any = _UNSET,
    course_id: Any = _UNSET,
    series_id: Any = _UNSET,
    enabled: Any = _UNSET,
    producer: str = 'reading_room',
    include_work_record: bool = False,
) -> dict[str, Any]:
    """Update project fields and execute a recoverable work-record toggle under one writer lock."""
    if enabled is not _UNSET and enabled is not None and not isinstance(enabled, bool):
        raise ValueError('Project work record setting must be true, false, or null (default).')
    cleaned_producer = validate_producer(producer)
    cleaned_id = _clean_id(project_id, 'project')
    wr_store = work_record_store(lib)

    with writer(lib.state):
        store = load_store(lib)
        project = _require_project(store, cleaned_id)

        # 1. Recover any previously interrupted governance transition before evaluating the new update.
        if project.get('work_record_pending_event'):
            _flush_pending_governance_locked(lib, store, project, wr_store)

        before_decorated = _decorate_project(store, project)
        effective_before = bool(before_decorated['work_record_enabled'])

        # 2. Validate all requested updates on a copy before mutating the store.
        candidate_project = copy.deepcopy(project)
        after_decorated = _apply_project_update_locked(
            store,
            candidate_project,
            title=title,
            description=description,
            ai_policy=ai_policy,
            course_id=course_id,
            series_id=series_id,
            work_record_enabled=enabled,
        )
        effective_after = bool(after_decorated['work_record_enabled'])

        # Parent/metadata updates that neither set work_record_enabled nor change effective
        # recording state stay non-governing and emit no work-record events.
        if enabled is _UNSET and effective_before == effective_after:
            store['projects'][cleaned_id] = candidate_project
            _save_store(lib, store)
            decorated = _decorate_project(store, candidate_project)
            if not include_work_record:
                return decorated
            return _with_optional_work_record_snapshot(wr_store, decorated)

        if project.get('archived'):
            raise ValueError('Restore this archived project before changing its Project work record setting.')

        # 3. Verify chain integrity before changing projects.json.
        verification = wr_store.verify(cleaned_id)
        if not verification.valid:
            first_msg = verification.issues[0].message if verification.issues else 'Hash-chain verification failed.'
            raise WorkRecordIntegrityError(
                f'Cannot change recording state on a tampered Project work record: {first_msg}',
                verification=verification,
            )

        target_updates: dict[str, Any] = {'updated_at': candidate_project['updated_at']}
        if title is not _UNSET:
            target_updates['title'] = candidate_project['title']
        if description is not _UNSET:
            target_updates['description'] = candidate_project['description']
        if ai_policy is not _UNSET:
            target_updates['ai_policy'] = candidate_project['ai_policy']
        if course_id is not _UNSET or series_id is not _UNSET:
            target_updates['course_id'] = candidate_project['course_id']
            target_updates['series_id'] = candidate_project['series_id']
        if enabled is not _UNSET:
            target_updates['work_record_enabled'] = candidate_project['work_record_enabled']

        new_event: dict[str, Any] | None = None
        if effective_after and (not effective_before or verification.entry_count == 0):
            new_event = {
                'entry_id': uid('wre'),
                'entry_type': 'work_record_enabled',
                'producer': cleaned_producer,
                'summary': 'Enabled Project work record.',
                'details': {
                    'enabled': True,
                    'source': after_decorated.get('work_record_source', 'project'),
                },
                'target_updates': target_updates,
            }
        elif not effective_after and effective_before and verification.entry_count > 0:
            new_event = {
                'entry_id': uid('wre'),
                'entry_type': 'work_record_disabled',
                'producer': cleaned_producer,
                'summary': 'Paused Project work record. Existing entries remain intact.',
                'details': {
                    'enabled': False,
                    'retained': True,
                },
                'target_updates': target_updates,
            }

        if new_event is not None:
            # 4. Stage ONLY the pending governance intent in projects.json while keeping the
            #    last committed setting intact until the governance entry is durable.
            project['work_record_pending_event'] = new_event
            _save_store(lib, store)

            # 5. Append the durable governance entry, then commit target_updates and clear pending.
            _flush_pending_governance_locked(lib, store, project, wr_store)
            committed = project
        else:
            candidate_project['work_record_pending_event'] = None
            store['projects'][cleaned_id] = candidate_project
            _save_store(lib, store)
            committed = candidate_project

        decorated = _decorate_project(store, committed)
        if not include_work_record:
            return decorated
        return _with_optional_work_record_snapshot(wr_store, decorated)


def _with_optional_work_record_snapshot(wr_store: WorkRecordStore, decorated: dict[str, Any]) -> dict[str, Any]:
    """Attach a read-only work-record snapshot without masking an already-committed toggle."""
    try:
        inspected = wr_store.inspect(decorated['id'])
    except (OSError, ValueError):
        return {'project': decorated, 'work_record': None}
    return {
        'project': decorated,
        'work_record': {
            **inspected,
            'project_id': decorated['id'],
            'project_title': decorated['title'],
            'enabled': bool(decorated.get('work_record_enabled')),
            'override': decorated.get('work_record_override'),
            'source': decorated.get('work_record_source', 'default'),
            'archived': bool(decorated.get('archived')),
        },
    }


def set_project_work_record(
    lib,
    project_id: str,
    *,
    enabled: bool | None,
    producer: str = 'reading_room',
) -> dict[str, Any]:
    """Enable, pause, or reset a project's work record without ever deleting entries."""
    return _toggle_and_update_project_locked(
        lib,
        project_id,
        enabled=enabled,
        producer=producer,
        include_work_record=True,
    )


def update_project_with_work_record(
    lib,
    project_id: str,
    *,
    title: Any = _UNSET,
    description: Any = _UNSET,
    ai_policy: Any = _UNSET,
    course_id: Any = _UNSET,
    series_id: Any = _UNSET,
    work_record_enabled: Any = _UNSET,
    producer: str = 'reading_room',
) -> dict[str, Any]:
    """Update Project metadata together with any governed work-record transition atomically."""
    return _toggle_and_update_project_locked(
        lib,
        project_id,
        title=title,
        description=description,
        ai_policy=ai_policy,
        course_id=course_id,
        series_id=series_id,
        enabled=work_record_enabled,
        producer=producer,
    )


def _prepare_writable_work_record_locked(
    lib,
    project_id: str,
    wr_store: WorkRecordStore,
) -> dict[str, Any]:
    """Verify project is active & enabled, flushing any pending governance event first (caller holds writer)."""
    cleaned_id = _clean_id(project_id, 'project')
    store = load_store(lib)
    project = _require_project(store, cleaned_id)
    if project.get('archived'):
        raise ValueError('Cannot add work-record entries to an archived project. Restore the project first.')
    if project.get('work_record_pending_event'):
        _flush_pending_governance_locked(lib, store, project, wr_store)
    decorated = _decorate_project(store, project)
    if not decorated.get('work_record_enabled'):
        raise ValueError('Enable the Project work record for this project before recording entries.')
    return decorated


def _preflight_project_activity_locked(
    lib,
    project_id: str,
    wr_store: WorkRecordStore,
    *,
    require_enabled: bool = False,
) -> dict[str, Any] | None:
    """Validate project state, flush pending governance, and verify chain integrity (caller holds writer)."""
    cleaned_id = _clean_id(project_id, 'project')
    store = load_store(lib)
    project = _require_project(store, cleaned_id)
    if project.get('archived'):
        raise ValueError('Cannot add work-record entries to an archived project. Restore the project first.')
    if project.get('work_record_pending_event'):
        _flush_pending_governance_locked(lib, store, project, wr_store)
    decorated = _decorate_project(store, project)
    if not decorated.get('work_record_enabled'):
        if require_enabled:
            raise ValueError('Enable the Project work record for this project before recording entries.')
        return None
    verification = wr_store.verify(decorated['id'])
    if not verification.valid:
        first_msg = verification.issues[0].message if verification.issues else 'Hash-chain verification failed.'
        raise WorkRecordIntegrityError(
            f"Cannot record activity on a tampered Project work record for “{decorated['title']}”: {first_msg}",
            verification=verification,
        )
    return decorated


def preflight_project_activity(
    lib,
    project_id: str | None,
    *,
    actor: Actor | dict[str, Any] | None = None,
    producer: str = 'reading_room',
    require_enabled: bool = False,
    _writer_held: bool = False,
) -> dict[str, Any] | None:
    """Validate actor, producer, project state, and chain integrity BEFORE mutating library state.

    Acquires ``writer(lib.state)`` before inspecting/flushing pending governance and
    verifying ``WorkRecordStore`` (unless ``_writer_held=True`` because the caller
    already holds ``writer(lib.state)``). Returns ``None`` when no project was supplied
    or the target project's work record is disabled (leaving disk untouched with zero
    side effects).
    """
    if actor is not None:
        Actor.from_dict(actor)
    validate_producer(producer)

    if not _has_project_id(project_id):
        if require_enabled:
            raise ValueError('Provide a project ID.')
        return None

    wr_store = work_record_store(lib)
    if _writer_held:
        return _preflight_project_activity_locked(
            lib, project_id, wr_store, require_enabled=require_enabled
        )
    with writer(lib.state):
        return _preflight_project_activity_locked(
            lib, project_id, wr_store, require_enabled=require_enabled
        )


def _resolve_validated_category(
    *,
    actor: Actor,
    entry_type: str,
    category: str | None,
    attestation: str,
) -> str:
    resolved_category = (
        validate_category(category)
        if category is not None
        else ('ai_assistance' if actor.kind == 'agent' or entry_type == 'manual_ai_entry' else 'author_work')
    )
    validate_entry_semantics(
        actor=actor,
        category=resolved_category,
        entry_type=entry_type,
        attestation=attestation,
    )
    return resolved_category


def record_project_activity(
    lib,
    project_id: str | None,
    *,
    actor: Actor | dict[str, Any],
    entry_type: str,
    summary: str,
    details: dict[str, Any] | None = None,
    producer: str = 'reading_room',
    category: str | None = None,
    attestation: str = 'system_recorded',
    timestamp: str | None = None,
    require_enabled: bool = False,
    _writer_held: bool = False,
) -> dict[str, Any] | None:
    """Single shared recording function across UI, CLI, service hooks, and MCP/agent callers.

    Core invariant: when ``project_id`` is omitted or the target project does
    not have ``work_record_enabled == True``, records NOTHING (no-op, no
    work-record directory or file created) unless ``require_enabled=True``.
    Acquires ``writer(lib.state)`` before ``WorkRecordStore`` (unless ``_writer_held=True``).
    """
    resolved_actor = Actor.from_dict(actor)
    cleaned_entry_type = validate_entry_type(entry_type)
    cleaned_producer = validate_producer(producer)
    cleaned_summary = validate_line(summary, 'Entry summary', maximum=MAX_SUMMARY, required=True)
    cleaned_attestation = validate_attestation(attestation)
    cleaned_details = validate_details(details)
    resolved_category = _resolve_validated_category(
        actor=resolved_actor,
        entry_type=cleaned_entry_type,
        category=category,
        attestation=cleaned_attestation,
    )
    cleaned_timestamp = validate_timestamp(timestamp, 'Entry timestamp') if timestamp is not None else None

    if not _has_project_id(project_id):
        if require_enabled:
            raise ValueError('Provide a project ID.')
        return None

    wr_store = work_record_store(lib)

    def _execute_locked() -> dict[str, Any] | None:
        project = _preflight_project_activity_locked(
            lib, project_id, wr_store, require_enabled=require_enabled
        )
        if project is None:
            return None
        entry = wr_store.append(
            project['id'],
            actor=resolved_actor,
            entry_type=cleaned_entry_type,
            summary=cleaned_summary,
            category=resolved_category,
            details=cleaned_details,
            producer=cleaned_producer,
            attestation=cleaned_attestation,
            timestamp=cleaned_timestamp,
        )
        return entry.to_dict()

    if _writer_held:
        return _execute_locked()
    with writer(lib.state):
        return _execute_locked()


def record_project_entry(
    lib,
    project_id: str,
    *,
    actor: Actor | dict[str, Any],
    entry_type: str,
    summary: str,
    category: str | None = None,
    details: dict[str, Any] | None = None,
    producer: str = 'reading_room',
    attestation: str = 'system_recorded',
    timestamp: str | None = None,
) -> dict[str, Any]:
    """Append an explicit work-record entry, requiring recording to be enabled."""
    recorded = record_project_activity(
        lib,
        project_id,
        actor=actor,
        entry_type=entry_type,
        summary=summary,
        category=category,
        details=details,
        producer=producer,
        attestation=attestation,
        timestamp=timestamp,
        require_enabled=True,
    )
    assert recorded is not None
    return recorded


def mark_source_read(
    lib,
    project_id: str,
    *,
    unit_id: str | None = None,
    passage_id: str | None = None,
    note: str = '',
    actor: Actor | dict[str, Any] | None = None,
    producer: str = 'reading_room',
    timestamp: str | None = None,
) -> dict[str, Any]:
    """Explicitly mark one specific reading unit or passage as read.

    Never marks a whole book as read from a single passage or reading unit, and
    records nothing if the target project's work record is disabled.
    """
    resolved_actor = Actor.from_dict(actor) if actor is not None else Actor.user()
    if resolved_actor.kind != 'user':
        raise ValueError(
            'Explicit "Mark as read" records only the author\'s own reading and requires a user actor.'
        )
    cleaned_producer = validate_producer(producer)
    cleaned_note = validate_multiline('' if note is None else note, 'Reading note', maximum=MAX_NOTE, required=False)
    cleaned_timestamp = validate_timestamp(timestamp, 'Entry timestamp') if timestamp is not None else None

    if unit_id is not None and not isinstance(unit_id, str):
        raise ValueError('Invalid reading unit identifier.')
    if passage_id is not None and not isinstance(passage_id, str):
        raise ValueError('Invalid passage identifier.')
    has_unit = bool(unit_id and unit_id.strip())
    has_passage = bool(passage_id and passage_id.strip())
    if has_unit == has_passage:
        raise ValueError(
            'Specify exactly one reading unit (--unit) or passage (--passage) to mark as read. '
            'Whole-book marking is not supported.'
        )

    project = get_project(lib, project_id)
    if project.get('archived'):
        raise ValueError('Cannot add work-record entries to an archived project. Restore the project first.')

    if has_unit:
        assert unit_id is not None
        cleaned_target = validate_identifier(unit_id, 'reading unit')
        reading = lib.read_unit(cleaned_target, max_chars=500)
        citation = lib.cite_unit(cleaned_target)
        unit = reading['unit']
        work = reading['work']
        scope = 'unit'
        target_id = _clip_line(unit['id'], 200)
        work_id = _clip_line(work['id'], 200)
        work_title = _clip_line(work.get('title') or work_id, 300)
        unit_title = _clip_line(unit.get('contextual_title') or unit.get('title') or target_id, 300)
        locator_display, loc_type, loc_origin, printed_page = _extract_locator_info(citation)
        details: dict[str, Any] = {
            'scope': 'unit',
            'work_id': work_id,
            'work_title': work_title,
            'unit_id': target_id,
            'unit_title': unit_title,
            'verified_by_library': True,
        }
        if unit.get('attribution'):
            details['attribution'] = _clip_line(unit['attribution'], 300)
        if locator_display:
            details['locator'] = locator_display
            if loc_type:
                details['locator_type'] = loc_type
            if loc_origin:
                details['locator_origin'] = loc_origin
        if printed_page:
            details['printed_page'] = printed_page
        if cleaned_note:
            details['note'] = cleaned_note
        scope_phrase = f'reading unit “{unit_title}”'
        summary = _clip_line(
            f'Marked reading unit as read: “{unit_title}” in {work_title}{_locator_suffix(locator_display, printed_page)}.'
        )
    else:
        assert passage_id is not None
        cleaned_target = validate_identifier(passage_id, 'passage')
        reading = lib.read(cleaned_target, context=0)
        citation = lib.cite(cleaned_target)
        passage = reading['passage']
        work = reading['work']
        section = reading.get('section') or {}
        scope = 'passage'
        target_id = _clip_line(passage['id'], 200)
        work_id = _clip_line(passage['work_id'], 200)
        work_title = _clip_line(work.get('title') or passage.get('title') or work_id, 300)
        section_title = _clip_line(section.get('title') or '', 300)
        locator_display, loc_type, loc_origin, printed_page = _extract_locator_info(citation)
        details = {
            'scope': 'passage',
            'work_id': work_id,
            'work_title': work_title,
            'passage_id': target_id,
            'verified_by_library': True,
        }
        if section.get('id'):
            details['section_id'] = _clip_line(section['id'], 200)
        if section_title:
            details['section_title'] = section_title
        if passage.get('attribution'):
            details['attribution'] = _clip_line(passage['attribution'], 300)
        if locator_display:
            details['locator'] = locator_display
            if loc_type:
                details['locator_type'] = loc_type
            if loc_origin:
                details['locator_origin'] = loc_origin
        if printed_page:
            details['printed_page'] = printed_page
        if cleaned_note:
            details['note'] = cleaned_note
        section_part = f' — {section_title}' if section_title else ''
        scope_phrase = f'passage in “{work_title}”{section_part}'
        summary = _clip_line(
            f'Marked passage as read: {work_title}{section_part}{_locator_suffix(locator_display, printed_page)}.'
        )

    entry = record_project_activity(
        lib,
        project['id'],
        actor=resolved_actor,
        entry_type='reading_marked',
        summary=summary,
        details=details,
        producer=cleaned_producer,
        attestation='system_recorded',
        timestamp=cleaned_timestamp,
        require_enabled=False,
    )
    try:
        current_project = get_project(lib, project['id'])
    except (OSError, ValueError, LookupError):
        current_project = project
    project_title = str(current_project.get('title') or project['title'])
    if entry is None:
        return {
            'recorded': False,
            'project_id': project['id'],
            'project_title': project_title,
            'work_record_enabled': False,
            'scope': scope,
            'target_id': target_id,
            'message': f'Project work record is off for “{project_title}”; no reading activity was recorded.',
            'entry': None,
        }
    return {
        'recorded': True,
        'project_id': project['id'],
        'project_title': project_title,
        'work_record_enabled': True,
        'scope': scope,
        'target_id': target_id,
        'message': f"Marked {scope_phrase} as read in “{project_title}” (entry #{entry['seq']}).",
        'entry': entry,
    }


def record_quotation_verification(
    lib,
    project_id: str,
    *,
    selection_id: str | None = None,
    passage_id: str | None = None,
    unit_id: str | None = None,
    segment_id: str | None = None,
    locator: dict[str, Any] | None = None,
    evidence: str = '',
    note: str = '',
    actor: Actor | dict[str, Any] | None = None,
    producer: str = 'reading_room',
    timestamp: str | None = None,
) -> dict[str, Any]:
    """Record an author's explicit quotation or citation verification for a specific target."""
    resolved_actor = Actor.from_dict(actor) if actor is not None else Actor.user()
    if resolved_actor.kind != 'user':
        raise ValueError(
            'Quotation and citation verification records only the author\'s own verification '
            'and requires a user actor; agents should record agent_citation via record_project_activity.'
        )
    cleaned_producer = validate_producer(producer)
    cleaned_evidence = validate_multiline(
        '' if evidence is None else evidence, 'Verification evidence', maximum=MAX_NOTE, required=False
    )
    cleaned_note = validate_multiline('' if note is None else note, 'Verification note', maximum=MAX_NOTE, required=False)
    cleaned_timestamp = validate_timestamp(timestamp, 'Entry timestamp') if timestamp is not None else None

    for raw_val, label in (
        (selection_id, 'selection'),
        (passage_id, 'passage'),
        (unit_id, 'reading unit'),
        (segment_id, 'segment'),
    ):
        if raw_val is not None and not isinstance(raw_val, str):
            raise ValueError(f'Invalid {label} identifier.')
    cleaned_segment_id = (
        validate_identifier(segment_id, 'segment')
        if isinstance(segment_id, str) and segment_id.strip()
        else None
    )
    provided = [
        kind
        for kind, raw in (('selection', selection_id), ('passage', passage_id), ('unit', unit_id))
        if raw and raw.strip()
    ]
    if len(provided) != 1:
        raise ValueError('Specify exactly one target: --selection, --passage, or --unit.')
    if cleaned_segment_id and provided[0] != 'passage':
        raise ValueError('Source component --segment applies only to passage verification.')

    if locator is not None:
        if not isinstance(locator, dict):
            raise ValueError('Locator must be a JSON object.')
        if locator.get('verified') is not True:
            raise ValueError(
                'Supplied locator overrides must be verified (verified=true) with source evidence '
                'before recording quotation verification.'
            )
        from .citations import validate_locator
        validate_locator(locator)
        validate_line(locator['value'], 'Locator value', maximum=500, required=True)
        validate_multiline(locator.get('evidence', ''), 'Locator evidence', maximum=MAX_NOTE, required=True)

    project = get_project(lib, project_id)
    if project.get('archived'):
        raise ValueError('Cannot add work-record entries to an archived project. Restore the project first.')

    scope = provided[0]
    if scope == 'selection':
        assert selection_id is not None
        target_id = validate_identifier(selection_id, 'selection')
        saved = lib.selection(target_id)
        if not saved.get('available'):
            raise ValueError(saved.get('error') or 'Saved selection is unavailable.')
        citation = lib.cite_selection(target_id, locator=locator)
        if citation.get('component_citations') or citation.get('metadata_scope') == 'mixed':
            raise ValueError(
                'This selection spans multiple separately credited source components. '
                'Create a selection inside one source component before recording quotation verification.'
            )
        work_id = _clip_line(saved['work_id'], 200)
        work_title = _clip_line(saved.get('work_title') or work_id, 300)
        unit_title = _clip_line(saved.get('title') or '', 300)
        locator_display, loc_type, loc_origin, printed_page = _extract_locator_info(citation)
        details: dict[str, Any] = {
            'scope': 'selection',
            'selection_id': target_id,
            'unit_id': _clip_line(saved['unit_id'], 200),
            'unit_title': unit_title,
            'work_id': work_id,
            'work_title': work_title,
            'quotation': _clip_multiline(saved.get('quotation', ''), MAX_QUOTATION_EXCERPT),
            'verified_by_library': True,
        }
        scope_phrase = f'selection from “{unit_title or work_title}”'
        summary = _clip_line(
            f'Verified quotation and citation for selection in “{unit_title or work_title}” ({work_title})'
            f'{_locator_suffix(locator_display, printed_page)}.'
        )
    elif scope == 'unit':
        assert unit_id is not None
        target_id = validate_identifier(unit_id, 'reading unit')
        reading = lib.read_unit(target_id, max_chars=500)
        citation = lib.cite_unit(target_id, locator=locator)
        unit = reading['unit']
        work = reading['work']
        work_id = _clip_line(work['id'], 200)
        work_title = _clip_line(work.get('title') or work_id, 300)
        unit_title = _clip_line(unit.get('contextual_title') or unit.get('title') or target_id, 300)
        locator_display, loc_type, loc_origin, printed_page = _extract_locator_info(citation)
        details = {
            'scope': 'unit',
            'unit_id': target_id,
            'unit_title': unit_title,
            'work_id': work_id,
            'work_title': work_title,
            'verified_by_library': True,
        }
        scope_phrase = f'citation for reading unit “{unit_title}”'
        summary = _clip_line(
            f'Verified citation for reading unit “{unit_title}” in {work_title}'
            f'{_locator_suffix(locator_display, printed_page)}.'
        )
    else:
        assert passage_id is not None
        target_id = validate_identifier(passage_id, 'passage')
        reading = lib.read(target_id, context=0)
        citation = lib.cite(target_id, locator=locator, segment_id=cleaned_segment_id)
        if citation.get('component_citations') and not cleaned_segment_id:
            raise ValueError(
                'Choose a specific source component (--segment) before recording verification '
                'for a multi-component passage.'
            )
        passage = reading['passage']
        work = reading['work']
        section = reading.get('section') or {}
        work_id = _clip_line(passage['work_id'], 200)
        work_title = _clip_line(work.get('title') or passage.get('title') or work_id, 300)
        section_title = _clip_line(section.get('title') or '', 300)
        locator_display, loc_type, loc_origin, printed_page = _extract_locator_info(citation)
        details = {
            'scope': 'passage',
            'passage_id': target_id,
            'work_id': work_id,
            'work_title': work_title,
            'verified_by_library': True,
        }
        if cleaned_segment_id:
            details['segment_id'] = cleaned_segment_id
        if section_title:
            details['section_title'] = section_title
        section_part = f' — {section_title}' if section_title else ''
        scope_phrase = f'citation for passage in “{work_title}”{section_part}'
        summary = _clip_line(
            f'Verified quotation and citation for passage in {work_title}{section_part}'
            f'{_locator_suffix(locator_display, printed_page)}.'
        )

    if locator_display:
        details['locator'] = locator_display
        if loc_type:
            details['locator_type'] = loc_type
        if loc_origin:
            details['locator_origin'] = loc_origin
    if printed_page:
        details['printed_page'] = printed_page
    if citation.get('full_note'):
        details['full_note'] = _clip_line(citation['full_note'], 600)
    resolved_evidence = cleaned_evidence or (
        _clip_multiline(locator.get('evidence', ''), MAX_NOTE) if isinstance(locator, dict) and locator.get('evidence') else ''
    )
    if resolved_evidence:
        details['evidence'] = resolved_evidence
    if cleaned_note:
        details['note'] = cleaned_note

    entry_type = 'quotation_verified'
    entry = record_project_activity(
        lib,
        project['id'],
        actor=resolved_actor,
        entry_type=entry_type,
        summary=summary,
        details=details,
        producer=cleaned_producer,
        attestation='system_recorded',
        timestamp=cleaned_timestamp,
        require_enabled=False,
    )
    try:
        current_project = get_project(lib, project['id'])
    except (OSError, ValueError, LookupError):
        current_project = project
    project_title = str(current_project.get('title') or project['title'])
    if entry is None:
        return {
            'recorded': False,
            'project_id': project['id'],
            'project_title': project_title,
            'work_record_enabled': False,
            'scope': scope,
            'target_id': target_id,
            'message': f'Project work record is off for “{project_title}”; nothing was recorded.',
            'entry': None,
        }
    return {
        'recorded': True,
        'project_id': project['id'],
        'project_title': project_title,
        'work_record_enabled': True,
        'scope': scope,
        'target_id': target_id,
        'message': f"Recorded verification of {scope_phrase} in “{project_title}” (entry #{entry['seq']}).",
        'entry': entry,
    }


def _validated_activity_payload(
    *,
    actor: Actor,
    entry_type: str,
    summary: str,
    details: dict[str, Any],
    producer: str,
    category: str | None = None,
    attestation: str = 'system_recorded',
    require_enabled: bool = False,
) -> dict[str, Any]:
    """Validate all entry fields and semantics upfront so no caller can fail after mutating library logs."""
    resolved_actor = Actor.from_dict(actor)
    cleaned_entry_type = validate_entry_type(entry_type)
    cleaned_attestation = validate_attestation(attestation)
    resolved_category = _resolve_validated_category(
        actor=resolved_actor,
        entry_type=cleaned_entry_type,
        category=category,
        attestation=cleaned_attestation,
    )
    return {
        'actor': resolved_actor,
        'entry_type': cleaned_entry_type,
        'category': resolved_category,
        'summary': validate_line(summary, 'Entry summary', maximum=MAX_SUMMARY, required=True),
        'details': validate_details(details),
        'producer': validate_producer(producer),
        'attestation': cleaned_attestation,
        'require_enabled': require_enabled,
    }


def prepare_selection_activity(
    lib,
    project_id: str | None,
    selection_record: dict[str, Any],
    *,
    citation: dict[str, Any] | None = None,
    actor: Actor | dict[str, Any] | None = None,
    producer: str = 'reading_room',
) -> dict[str, Any] | None:
    """Build and validate a project-linked selection work-record payload before disk mutation."""
    del lib  # Signature matches sibling prepare_* helpers.
    if not _has_project_id(project_id):
        return None
    resolved_actor = Actor.from_dict(actor) if actor is not None else Actor.user()
    selection_id = _clip_line(selection_record.get('id'), 200)
    unit_id = _clip_line(selection_record.get('unit_id'), 200)
    work_id = _clip_line(selection_record.get('work_id'), 200)
    work_title = _clip_line(selection_record.get('work_title') or work_id or 'source', 300)
    unit_title = _clip_line(selection_record.get('title') or unit_id or 'section', 300)
    quotation = _clip_multiline(selection_record.get('quotation', ''), MAX_QUOTATION_EXCERPT)
    locator_display, loc_type, loc_origin, printed_page = _extract_locator_info(citation)
    details: dict[str, Any] = {
        'scope': 'selection',
        'selection_id': selection_id,
        'unit_id': unit_id,
        'unit_title': unit_title,
        'work_id': work_id,
        'work_title': work_title,
        'char_count': len(str(selection_record.get('quotation', ''))),
        'quotation': quotation,
        'verified_by_library': True,
    }
    if locator_display:
        details['locator'] = locator_display
        if loc_type:
            details['locator_type'] = loc_type
        if loc_origin:
            details['locator_origin'] = loc_origin
    if printed_page:
        details['printed_page'] = printed_page
    entry_type = 'selection_created' if resolved_actor.kind == 'user' else 'agent_selection'
    summary = _clip_line(
        f'Created exact source selection in “{unit_title}” ({work_title})'
        f'{_locator_suffix(locator_display, printed_page)}.'
    )
    return _validated_activity_payload(
        actor=resolved_actor,
        entry_type=entry_type,
        summary=summary,
        details=details,
        producer=producer,
    )


def record_selection_activity(
    lib,
    project_id: str | None,
    selection_record: dict[str, Any],
    *,
    citation: dict[str, Any] | None = None,
    actor: Actor | dict[str, Any] | None = None,
    producer: str = 'reading_room',
) -> dict[str, Any] | None:
    """Record a project-linked source selection via the single shared recording function."""
    prepared = prepare_selection_activity(
        lib,
        project_id,
        selection_record,
        citation=citation,
        actor=actor,
        producer=producer,
    )
    if prepared is None:
        return None
    return record_project_activity(lib, project_id, **prepared)


def prepare_usage_activity(
    lib,
    project_id: str | None,
    usage_record: dict[str, Any],
    *,
    actor: Actor | dict[str, Any] | None = None,
    producer: str = 'reading_room',
) -> dict[str, Any] | None:
    """Build and validate a project-linked usage/note work-record payload before disk mutation."""
    del lib
    if not _has_project_id(project_id):
        return None
    resolved_actor = Actor.from_dict(actor) if actor is not None else Actor.user()
    raw_scope = (
        usage_record.get('target_scope')
        or (
            'selection'
            if usage_record.get('selection_id')
            else 'unit'
            if usage_record.get('unit_id')
            else 'passage'
            if usage_record.get('passage_id')
            else 'work'
        )
    )
    scope = _clip_line(raw_scope, 64) or 'work'
    kind = _clip_line(usage_record.get('kind') or 'inspected', 64) or 'inspected'
    work_id = _clip_line(usage_record.get('work_id'), 200)
    work_title = _clip_line(usage_record.get('title') or work_id or 'source', 300) or 'source'
    unit_title = _clip_line(usage_record.get('unit_title') or '', 300)
    details: dict[str, Any] = {
        'scope': scope,
        'usage_id': _clip_line(usage_record.get('id'), 200),
        'usage_kind': kind,
        'verified_by_library': True,
    }
    purpose = _clip_line(usage_record.get('purpose'), 100)
    if purpose:
        details['purpose'] = purpose
    if work_id:
        details['work_id'] = work_id
    if work_title:
        details['work_title'] = work_title
    unit_id = _clip_line(usage_record.get('unit_id'), 200)
    if unit_id:
        details['unit_id'] = unit_id
    if unit_title:
        details['unit_title'] = unit_title
    passage_id = _clip_line(usage_record.get('passage_id'), 200)
    if passage_id:
        details['passage_id'] = passage_id
    selection_id = _clip_line(usage_record.get('selection_id'), 200)
    if selection_id:
        details['selection_id'] = selection_id
    target_id = _clip_line(usage_record.get('target_id'), 200)
    if target_id:
        details['target_id'] = target_id
    attribution = _clip_line(usage_record.get('attribution'), 300)
    if attribution:
        details['attribution'] = attribution
    raw_loc = _clip_line(usage_record.get('location'), 400)
    if raw_loc and not _BLOCK_ORDINAL_RE.search(raw_loc):
        details['locator'] = raw_loc
    quotation = _clip_multiline(usage_record.get('quotation'), MAX_QUOTATION_EXCERPT)
    if quotation:
        details['quotation'] = quotation
    raw_notes = _clip_multiline(usage_record.get('notes') or '', MAX_NOTE)
    raw_evidence = _clip_multiline(usage_record.get('evidence') or '', MAX_NOTE)
    if raw_notes:
        details['note'] = raw_notes
    if raw_evidence and raw_evidence != raw_notes:
        details['evidence'] = raw_evidence

    scope_label = {
        'selection': 'selection',
        'unit': 'reading unit',
        'passage': 'passage',
    }.get(scope, 'source')
    target_desc = f'“{unit_title}” ({work_title})' if unit_title and unit_title != work_title else f'“{work_title}”'
    summary = _clip_line(f'Recorded {scope_label} research note ({kind}) for {target_desc}.')
    entry_type = 'author_note' if resolved_actor.kind == 'user' else 'agent_action'
    return _validated_activity_payload(
        actor=resolved_actor,
        entry_type=entry_type,
        summary=summary,
        details=details,
        producer=producer,
    )


def record_usage_activity(
    lib,
    project_id: str | None,
    usage_record: dict[str, Any],
    *,
    actor: Actor | dict[str, Any] | None = None,
    producer: str = 'reading_room',
) -> dict[str, Any] | None:
    """Record a project-linked research note / usage action via the single shared recording function."""
    prepared = prepare_usage_activity(
        lib,
        project_id,
        usage_record,
        actor=actor,
        producer=producer,
    )
    if prepared is None:
        return None
    return record_project_activity(lib, project_id, **prepared)


_CITATION_ANNOTATION_FIELDS: frozenset[str] = frozenset({
    'bibliography',
    'attribution',
    'author',
    'title',
    'contributors',
})


def _event_field_family(event: dict[str, Any]) -> str:
    raw_family = event.get('field') or str(event.get('review_field') or '').partition('.')[0]
    return _clip_line(raw_family, 120)


def prepare_annotation_activity(
    lib,
    project_id: str | None,
    target_id: str,
    annotation_record: dict[str, Any],
    *,
    actor: Actor | dict[str, Any] | None = None,
    producer: str = 'reading_room',
) -> dict[str, Any] | None:
    """Build and validate a project-linked annotation work-record payload before disk mutation."""
    if not _has_project_id(project_id):
        return None
    if actor is not None:
        resolved_actor = Actor.from_dict(actor)
    elif annotation_record.get('origin') == 'codex':
        resolved_actor = Actor.agent('Codex')
    else:
        resolved_actor = Actor.user()

    try:
        meta = lib.bibliography_record(target_id)
    except (ValueError, LookupError):
        meta = {'id': target_id, 'scope': 'target', 'title': target_id, 'work_id': '', 'work_title': ''}

    cleaned_target_id = _clip_line(target_id, 200)
    field = _clip_line(annotation_record.get('field') or '', 100)
    status = _clip_line(annotation_record.get('status') or 'provisional', 64) or 'provisional'
    target_scope = _clip_line(meta.get('scope') or 'target', 64) or 'target'
    work_title = _clip_line(meta.get('work_title') or meta.get('title') or cleaned_target_id, 300)
    target_title = _clip_line(meta.get('title') or cleaned_target_id, 300)

    is_citation_verification = (
        resolved_actor.kind == 'user'
        and status == 'confirmed'
        and field in _CITATION_ANNOTATION_FIELDS
    )
    if resolved_actor.kind == 'agent':
        entry_type = 'agent_citation' if field in _CITATION_ANNOTATION_FIELDS else 'agent_action'
    elif is_citation_verification:
        entry_type = 'citation_verified'
    else:
        entry_type = 'author_note'

    details: dict[str, Any] = {
        'target_scope': target_scope,
        'target_id': cleaned_target_id,
        'field': field,
        'status': status,
        'verified_by_library': True,
    }
    annotation_id = _clip_line(annotation_record.get('id'), 200)
    if annotation_id:
        details['annotation_id'] = annotation_id
    work_id = _clip_line(meta.get('work_id'), 200)
    if work_id:
        details['work_id'] = work_id
    if work_title:
        details['work_title'] = work_title
    if target_scope == 'passage':
        details['passage_id'] = cleaned_target_id
    if field == 'bibliography' and isinstance(annotation_record.get('value'), dict):
        bib_fields = sorted(
            cleaned for k in annotation_record['value'].keys() if (cleaned := _clip_line(k, 120))
        )
        if bib_fields:
            details['fields'] = bib_fields
    if field == 'notes' and isinstance(annotation_record.get('value'), str):
        note_text = _clip_multiline(annotation_record['value'], MAX_NOTE)
        if note_text:
            details['note'] = note_text
    evidence_text = _clip_multiline(annotation_record.get('evidence'), MAX_NOTE)
    if evidence_text:
        details['evidence'] = evidence_text

    if field == 'notes':
        summary = _clip_line(f'Saved note on {target_scope} “{target_title}” ({work_title}).')
    elif is_citation_verification:
        summary = _clip_line(f'Verified {field} citation details for {target_scope} “{target_title}” ({work_title}).')
    else:
        summary = _clip_line(f'Recorded {field} annotation ({status}) for {target_scope} “{target_title}” ({work_title}).')

    return _validated_activity_payload(
        actor=resolved_actor,
        entry_type=entry_type,
        summary=summary,
        details=details,
        producer=producer,
    )


def record_annotation_activity(
    lib,
    project_id: str | None,
    target_id: str,
    annotation_record: dict[str, Any],
    *,
    actor: Actor | dict[str, Any] | None = None,
    producer: str = 'reading_room',
) -> dict[str, Any] | None:
    """Record a project-linked annotation, note, or citation-detail verification."""
    prepared = prepare_annotation_activity(
        lib,
        project_id,
        target_id,
        annotation_record,
        actor=actor,
        producer=producer,
    )
    if prepared is None:
        return None
    return record_project_activity(lib, project_id, **prepared)


def prepare_review_apply_activity(
    lib,
    project_id: str | None,
    target_id: str,
    events: list[dict[str, Any]],
    *,
    actor: Actor | dict[str, Any] | None = None,
    producer: str = 'reading_room',
) -> dict[str, Any] | None:
    """Build and validate a project-linked guided-review apply payload before disk mutation."""
    if not _has_project_id(project_id) or not events:
        return None
    resolved_actor = Actor.from_dict(actor) if actor is not None else Actor.user()
    try:
        meta = lib.bibliography_record(target_id)
    except (ValueError, LookupError):
        meta = {'id': target_id, 'scope': 'target', 'title': target_id, 'work_id': '', 'work_title': ''}

    cleaned_target_id = _clip_line(target_id, 200)
    target_scope = _clip_line(meta.get('scope') or 'target', 64) or 'target'
    work_title = _clip_line(meta.get('work_title') or meta.get('title') or cleaned_target_id, 300)
    target_title = _clip_line(meta.get('title') or cleaned_target_id, 300)
    all_fields = list(
        dict.fromkeys(
            field_name
            for e in events
            if (field_name := _clip_line(e.get('review_field') or e.get('field') or '', 120))
        )
    )
    verified_fields = list(
        dict.fromkeys(
            field_name
            for e in events
            if e.get('status') == 'confirmed'
            and (field_name := _clip_line(e.get('review_field') or e.get('field') or '', 120))
        )
    )
    provisional_fields = list(
        dict.fromkeys(
            field_name
            for e in events
            if e.get('status') != 'confirmed'
            and (field_name := _clip_line(e.get('review_field') or e.get('field') or '', 120))
        )
    )
    evidences = list(
        dict.fromkeys(
            cleaned
            for e in events
            if (cleaned := _clip_line(e.get('evidence') or '', 400))
        )
    )

    is_user_actor = resolved_actor.kind == 'user'
    details: dict[str, Any] = {
        'target_scope': target_scope,
        'target_id': cleaned_target_id,
        'fields': all_fields,
        'verified_by_library': True,
    }
    if is_user_actor and verified_fields:
        details['verified_fields'] = verified_fields
    if is_user_actor and provisional_fields:
        details['provisional_fields'] = provisional_fields
    work_id = _clip_line(meta.get('work_id'), 200)
    if work_id:
        details['work_id'] = work_id
    if work_title:
        details['work_title'] = work_title
    if target_scope == 'passage':
        details['passage_id'] = cleaned_target_id
    if verified_fields and not provisional_fields:
        details['status'] = 'confirmed'
    elif verified_fields and provisional_fields:
        details['status'] = 'mixed'
    else:
        details['status'] = 'provisional'
    if evidences:
        details['evidence'] = '; '.join(evidences[:5])

    has_citation_field = any(_event_field_family(e) in _CITATION_ANNOTATION_FIELDS for e in events)
    has_verified_citation_field = any(
        e.get('status') == 'confirmed' and _event_field_family(e) in _CITATION_ANNOTATION_FIELDS
        for e in events
    )
    if not is_user_actor:
        entry_type = 'agent_citation' if has_citation_field else 'agent_action'
    elif has_verified_citation_field:
        entry_type = 'citation_verified'
    else:
        entry_type = 'author_note'

    if not is_user_actor:
        field_list = ', '.join(all_fields) or 'metadata'
        summary = _clip_line(
            f'Recorded {field_list} ({details["status"]}) for {target_scope} “{target_title}” ({work_title}).'
        )
    elif verified_fields and provisional_fields:
        summary = _clip_line(
            f'Verified {", ".join(verified_fields)} and saved provisional {", ".join(provisional_fields)} '
            f'for {target_scope} “{target_title}” ({work_title}).'
        )
    else:
        verb = 'Verified' if verified_fields else 'Saved'
        field_list = ', '.join(verified_fields or all_fields) or 'metadata'
        summary = _clip_line(
            f'{verb} {field_list} for {target_scope} “{target_title}” ({work_title}).'
        )
    return _validated_activity_payload(
        actor=resolved_actor,
        entry_type=entry_type,
        summary=summary,
        details=details,
        producer=producer,
    )


def record_review_apply_activity(
    lib,
    project_id: str | None,
    target_id: str,
    events: list[dict[str, Any]],
    *,
    actor: Actor | dict[str, Any] | None = None,
    producer: str = 'reading_room',
) -> dict[str, Any] | None:
    """Record a project-linked guided-review apply batch via the shared recording function."""
    prepared = prepare_review_apply_activity(
        lib,
        project_id,
        target_id,
        events,
        actor=actor,
        producer=producer,
    )
    if prepared is None:
        return None
    return record_project_activity(lib, project_id, **prepared)


def add_manual_ai_entry(
    lib,
    project_id: str,
    *,
    event_date: str,
    tool: str,
    description: str,
    actor: Actor | dict[str, Any] | None = None,
    producer: str = 'reading_room',
    timestamp: str | None = None,
) -> dict[str, Any]:
    """Append an author-attested Manual AI entry to an enabled project work record."""
    wr_store = work_record_store(lib)
    with writer(lib.state):
        project = _prepare_writable_work_record_locked(lib, project_id, wr_store)
        entry = wr_store.add_manual_ai_entry(
            project['id'],
            event_date=event_date,
            tool=tool,
            description=description,
            actor=actor,
            producer=producer,
            timestamp=timestamp,
        )
        return entry.to_dict()


def get_project_work_record(lib, project_id: str) -> dict[str, Any]:
    """Read-only snapshot of a project's work record, verification state, and summary."""
    project = get_project(lib, project_id)
    inspected = work_record_store(lib).inspect(project['id'])
    return {
        **inspected,
        'project_id': project['id'],
        'project_title': project['title'],
        'enabled': bool(project.get('work_record_enabled')),
        'override': project.get('work_record_override'),
        'source': project.get('work_record_source', 'default'),
        'archived': bool(project.get('archived')),
    }


def verify_project_work_record(lib, project_id: str) -> dict[str, Any]:
    """Verify hash-chain and head-checkpoint integrity for a project's work record."""
    project = get_project(lib, project_id)
    result = work_record_store(lib).verify(project['id'])
    return {
        **result.to_dict(),
        'project_id': project['id'],
        'project_title': project['title'],
        'enabled': bool(project.get('work_record_enabled')),
    }


def export_project_work_record(lib, project_id: str, *, fmt: str = 'html') -> dict[str, Any]:
    """Export a project's work record as screen-reader-friendly HTML or Markdown."""
    project = get_project(lib, project_id)
    exported = work_record_store(lib).export(
        project['id'],
        fmt=fmt,
        context=build_export_context(project),
    )
    return {
        **exported,
        'project_id': project['id'],
        'project_title': project['title'],
        'enabled': bool(project.get('work_record_enabled')),
    }
