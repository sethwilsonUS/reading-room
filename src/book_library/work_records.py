"""Reading Room adapter connecting private Projects to the standalone work-record component.

Work-record files live strictly inside ``<library_root>/.library/work-records/``,
survive index rebuilds and storage compaction, are included in ``.library``
backups, and are never deleted automatically.

Synchronization invariant: any operation touching both ``projects.json`` and a
project's work record acquires ``writer(lib.state)`` first, then the per-record
work-record lock inside ``WorkRecordStore``.
"""
from __future__ import annotations

import copy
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
    WorkRecordIntegrityError,
    WorkRecordStore,
    validate_producer,
)

WORK_RECORDS_DIRNAME = 'work-records'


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


def prepare_project_work_record(lib, project_id: str) -> dict[str, Any]:
    """Return a live project record after flushing any pending work-record governance event.

    Stays read-only (never acquires ``writer(lib.state)``) on the normal path when no
    interrupted ``work_record_pending_event`` exists.
    """
    cleaned_id = _clean_id(project_id, 'project')
    store = load_store(lib)
    raw_project = _require_project(store, cleaned_id)
    if raw_project.get('archived') or not raw_project.get('work_record_pending_event'):
        return _decorate_project(store, raw_project)
    wr_store = work_record_store(lib)
    with writer(lib.state):
        store = load_store(lib)
        raw_project = _require_project(store, cleaned_id)
        if not raw_project.get('archived') and raw_project.get('work_record_pending_event'):
            _flush_pending_governance_locked(lib, store, raw_project, wr_store)
        return _decorate_project(store, raw_project)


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
    """Single shared recording function for UI, CLI, and agent/MCP producers."""
    wr_store = work_record_store(lib)
    with writer(lib.state):
        project = _prepare_writable_work_record_locked(lib, project_id, wr_store)
        entry = wr_store.append(
            project['id'],
            actor=actor,
            entry_type=entry_type,
            summary=summary,
            category=category,
            details=details,
            producer=producer,
            attestation=attestation,
            timestamp=timestamp,
        )
        return entry.to_dict()


def record_project_entry_if_enabled(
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
) -> dict[str, Any] | None:
    """Append an entry under the canonical ``writer(lib.state) -> WorkRecordStore`` lock when enabled.

    Returns ``None`` (without creating work-record files) if the project's work record is
    disabled after flushing any pending governance event. Raises ``ProjectNotFoundError``
    if missing, ``ValueError`` if archived, or ``WorkRecordIntegrityError`` if tampered.
    """
    cleaned_id = _clean_id(project_id, 'project')
    wr_store = work_record_store(lib)
    with writer(lib.state):
        store = load_store(lib)
        raw_project = _require_project(store, cleaned_id)
        if raw_project.get('archived'):
            raise ValueError('Cannot add work-record entries to an archived project. Restore the project first.')
        if raw_project.get('work_record_pending_event'):
            _flush_pending_governance_locked(lib, store, raw_project, wr_store)
        decorated = _decorate_project(store, raw_project)
        if not decorated.get('work_record_enabled'):
            return None
        entry = wr_store.append(
            decorated['id'],
            actor=actor,
            entry_type=entry_type,
            summary=summary,
            category=category,
            details=details,
            producer=producer,
            attestation=attestation,
            timestamp=timestamp,
        )
        return entry.to_dict()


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
