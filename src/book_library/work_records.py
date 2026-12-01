"""Reading Room adapter connecting private Projects to the standalone work-record component.

Work-record files live strictly inside ``<library_root>/.library/work-records/``,
survive index rebuilds and storage compaction, are included in ``.library``
backups, and are never deleted automatically.
"""
from __future__ import annotations

from typing import Any

from .projects import get_project, update_project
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


def set_project_work_record(
    lib,
    project_id: str,
    *,
    enabled: bool | None,
    producer: str = 'reading_room',
) -> dict[str, Any]:
    """Enable, pause, or reset a project's work record without ever deleting entries."""
    if enabled is not None and not isinstance(enabled, bool):
        raise ValueError('Project work record setting must be true, false, or null (default).')
    cleaned_producer = validate_producer(producer)
    before = get_project(lib, project_id)
    if before.get('archived'):
        raise ValueError('Restore this archived project before changing its Project work record setting.')
    store = work_record_store(lib)
    verification = store.verify(before['id'])
    if not verification.valid:
        first_msg = verification.issues[0].message if verification.issues else 'Hash-chain verification failed.'
        raise WorkRecordIntegrityError(
            f'Cannot change recording state on a tampered Project work record: {first_msg}',
            verification=verification,
        )

    updated = update_project(lib, before['id'], work_record_enabled=enabled)
    effective_before = bool(before.get('work_record_enabled'))
    effective_after = bool(updated.get('work_record_enabled'))

    if effective_after and (not effective_before or verification.entry_count == 0):
        store.append(
            updated['id'],
            actor=Actor.user(),
            entry_type='work_record_enabled',
            category='record_event',
            producer=cleaned_producer,
            summary='Enabled Project work record.',
            details={
                'enabled': True,
                'source': updated.get('work_record_source', 'project'),
            },
        )
    elif not effective_after and effective_before and verification.entry_count > 0:
        store.append(
            updated['id'],
            actor=Actor.user(),
            entry_type='work_record_disabled',
            category='record_event',
            producer=cleaned_producer,
            summary='Paused Project work record. Existing entries remain intact.',
            details={
                'enabled': False,
                'retained': True,
            },
        )

    return {
        'project': updated,
        'work_record': get_project_work_record(lib, updated['id']),
    }


def _require_writable_work_record(lib, project_id: str) -> dict[str, Any]:
    project = get_project(lib, project_id)
    if project.get('archived'):
        raise ValueError('Cannot add work-record entries to an archived project. Restore the project first.')
    if not project.get('work_record_enabled'):
        raise ValueError('Enable the Project work record for this project before recording entries.')
    return project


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
    project = _require_writable_work_record(lib, project_id)
    entry = work_record_store(lib).append(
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
    project = _require_writable_work_record(lib, project_id)
    entry = work_record_store(lib).add_manual_ai_entry(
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
