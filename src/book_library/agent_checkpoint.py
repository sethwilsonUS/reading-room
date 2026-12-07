"""Central Agent CLI checkpoint for source AI permissions, Project AI policy, and bounded excerpts.

Every Agent CLI invocation (`--agent-name` / `LIBRARY_AGENT_NAME`) passes through
``AgentCheckpoint`` to enforce BOTH:
1. Per-source AI processing permission (``Library.ai_permission(work_id)``), live
   from durable ``.library/ai-permissions.json`` (failing closed on corrupt,
   unreadable, or symlinked private state).
2. Project AI policy (inherited Course -> Project narrowing restrictions plus
   any author-recorded overrides), live from ``.library/projects.json`` when an
   active project is set.

Invariant: Project AI policy and author overrides can NARROW access (for example,
bounding ``external_allowed`` sources or forbidding an agent command) but can
NEVER broaden a ``local_only`` source's AI processing permission or bypass its
bounded-excerpt / zero-external-provider boundary.
"""
from __future__ import annotations

import bisect
from collections.abc import Mapping
import copy
from dataclasses import dataclass
import hashlib
import html as html_lib
import json
import os
import re
import sqlite3
from typing import Any, Literal

from .ai_permissions import (
    EXTERNAL_ALLOWED,
    LOCAL_ONLY,
    _acquisitions_by_work,
    _files_by_work,
    _has_unreconciled_unreadable_acquisitions,
    _read_store as _read_ai_permission_store,
    _work_permission_from_store,
)
from .ai_policy import (
    ACTIVITY_RULE_ENFORCEMENT_LABEL,
    CITATION_STYLE_PLANNED_NOTE,
    PolicyConfigurationError,
    RESTRICTION_DESCRIPTIONS,
    SOURCE_PERMISSION_PRECEDENCE_NOTE,
    _safe_os_error,
    assert_ordinary_path,
    default_restrictions,
    open_strict_lines,
    read_agent_policy_settings,
    read_strict_json_object,
    read_strict_text,
    reject_json_constant,
    truncate_excerpt,
    validate_json_depth,
)
from .passage_pointers import (
    DISPATCH_MODE_AGENT_CLI,
    DISPATCH_MODE_IN_APP_POINTER,
    IN_APP_EXTERNAL_MAX_BLOCKS,
    IN_APP_EXTERNAL_MAX_CHARS,
    IN_APP_EXTERNAL_SEARCH_HIT_MAX_CHARS,
    IN_APP_EXTERNAL_SEARCH_TOTAL_CHARS,
    POINTER_ONLY_PROJECT_REASON,
    POINTER_ONLY_UNRESOLVED_REASON,
    POINTER_ONLY_WITHHELD_REASON,
    VALID_DISPATCH_MODES,
    DispatchMode,
    PointerScope,
    WorkBodyIndex,
    build_passage_pointer,
    build_pointer_target,
    build_work_body_index,
    extract_source_bibliographic_summary,
    mint_pointer_handle,
    persist_pointer_targets,
    resolve_passage_pointer,
    sanitize_pointer_attribution,
    sanitize_pointer_heading,
    sanitize_pointer_locator,
    unavailable_pointer_locator,
    validate_dispatch_mode,
    validate_in_app_limit,
    validate_pointer_handle,
    work_source_hashes,
)
from .projects import get_project, load_store
from .research import (
    CITATION_FIELDS,
    DEFAULT_CONTEXT_PASSAGES,
    DEFAULT_HIT_CHARS,
    DEFAULT_TOTAL_CHARS,
    MAX_TOTAL_CHARS,
    MIN_HIT_CHARS,
    _context_anchor,
    _context_offset,
    citation_summary,
    source_context,
)
from .storage import open_sqlite, stable
from .work_record.models import Actor, is_strict_int
from .work_records import (
    CLI_PRODUCER,
    _clip_line,
    _combined_ai_policy,
    record_project_activity,
    work_record_store,
)

_LOCAL_ONLY_CONTINUATION_WARNING_PREFIXES: tuple[str, ...] = (
    'This is a bounded fragment of the matched passage. Use continuation offsets',
    'Surrounding context reached the display limit;',
    'This is a continuation within the same reading unit; use the continuation links',
)

_BLOCK_EXTRA_LINK_KEYS: tuple[str, ...] = ('links', 'note_refs', 'note_links')


class PolicyStateError(PolicyConfigurationError):
    """Raised when private policy or permission state cannot be safely verified."""

    code = 'policy_state_error'

    def to_error_payload(self) -> dict[str, Any]:
        return {
            'error': str(self),
            'code': self.code,
        }


class PolicyRefusalError(ValueError):
    """Typed structured refusal returned when Project AI policy or source permission blocks a call."""

    code = 'policy_refused'

    def __init__(
        self,
        *,
        command: str,
        rule: str,
        scope: Literal['project_policy', 'source_permission'],
        policy_source: str,
        explanation: str,
        override_allowed: bool,
        override_instructions: str,
        work_record_recorded: bool = False,
        work_record_entry_id: str | None = None,
    ) -> None:
        self.refusal: dict[str, Any] = {
            'command': command,
            'rule': rule,
            'scope': scope,
            'policy_source': policy_source,
            'explanation': explanation,
            'override_allowed': override_allowed,
            'override_instructions': override_instructions,
            'work_record_recorded': work_record_recorded,
            'work_record_entry_id': work_record_entry_id,
        }
        super().__init__(explanation)

    def to_error_payload(self) -> dict[str, Any]:
        return {
            'error': str(self),
            'code': self.code,
            'policy_refusal': dict(self.refusal),
        }


@dataclass(frozen=True)
class SourcePolicyDecision:
    """Resolved effective access boundary for one work under the current project."""

    work_id: str
    source_permission: Literal['local_only', 'external_allowed']
    source_origin: str
    source_origin_label: str
    source_reason: str
    excerpt_bounded: bool
    max_excerpt_chars: int | None
    max_excerpt_blocks: int | None
    bound_reason: str | None
    bound_scope: Literal[
        'none',
        'source_permission',
        'project_policy',
        'source_permission_and_project_policy',
        'in_app_size_limit',
        'in_app_size_limit_and_project_policy',
    ]
    override_allowed: bool
    pointer_only: bool = False
    navigation_restricted: bool = False


def assert_author_only_cli(command: str, *, action_label: str, agent_name: str | None = None) -> None:
    """Fail closed if an agent session attempts an author-only policy mutation."""
    env_agent = os.environ.get('LIBRARY_AGENT_NAME')
    has_env_agent = env_agent is not None and env_agent != ''
    has_explicit_agent = isinstance(agent_name, str) and bool(agent_name.strip())
    if has_env_agent or has_explicit_agent:
        trigger = (
            'an agent identity (--agent-name / LIBRARY_AGENT_NAME) is set'
            if has_explicit_agent
            else 'LIBRARY_AGENT_NAME is set'
        )
        raise PolicyRefusalError(
            command=command,
            rule='author_only_governance',
            scope='project_policy',
            policy_source='author_governance',
            explanation=(
                f'Refused {action_label} because {trigger}. '
                'Only the author may perform author-only governance, verification, or policy changes, '
                'never an agent call.'
            ),
            override_allowed=False,
            override_instructions=(
                'Run this command directly as the author without --agent-name or LIBRARY_AGENT_NAME set.'
            ),
        )


def _validate_catalog_structure(catalog: dict[str, Any]) -> None:
    if 'works' in catalog:
        works = catalog['works']
        if not isinstance(works, dict):
            raise PolicyConfigurationError('Library catalog "works" must be a JSON object.')
        if any(not isinstance(item, dict) for item in works.values()):
            raise PolicyConfigurationError('Library catalog "works" contains an invalid entry.')
    if 'acquisitions' in catalog:
        acquisitions = catalog['acquisitions']
        if not isinstance(acquisitions, dict):
            raise PolicyConfigurationError('Library catalog "acquisitions" must be a JSON object.')
        if any(not isinstance(item, dict) for item in acquisitions.values()):
            raise PolicyConfigurationError('Library catalog "acquisitions" contains an invalid entry.')
    if 'files' in catalog:
        files = catalog['files']
        if not isinstance(files, dict):
            raise PolicyConfigurationError('Library catalog "files" must be a JSON object.')
        if any(not isinstance(item, dict) for item in files.values()):
            raise PolicyConfigurationError('Library catalog "files" contains an invalid entry.')


def _clear_block_extras(item: dict[str, Any]) -> bool:
    cleared = False
    for key in _BLOCK_EXTRA_LINK_KEYS:
        if key in item:
            if item[key]:
                cleared = True
            item[key] = []
    return cleared


def _block_extras_prose_chars(item: dict[str, Any]) -> int:
    total = 0
    for key in _BLOCK_EXTRA_LINK_KEYS:
        entries = item.get(key)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if isinstance(entry, str):
                total += len(entry)
            elif isinstance(entry, dict):
                for field in ('label', 'text', 'title'):
                    val = entry.get(field)
                    if isinstance(val, str):
                        total += len(val)
    return total


def _format_policy_error(exc: BaseException) -> str:
    if isinstance(exc, OSError):
        return _safe_os_error(exc)
    return str(exc)


def _load_verified_policy_snapshot(
    lib,
    *,
    check_projects: bool = False,
) -> tuple[dict[str, int], dict[str, Any] | None, dict[str, Any]]:
    """Fail-closed single-pass verification and snapshot of private policy and permission state."""
    try:
        assert_ordinary_path(lib.state, 'Library state directory', expect_dir=True)
        catalog = read_strict_json_object(lib.state / 'catalog.json', 'Library catalog')
        if catalog is not None:
            _validate_catalog_structure(catalog)
        assert_ordinary_path(lib.state / 'projects.json', 'Private projects store', expect_dir=False)
        if check_projects:
            load_store(lib)
        agent_settings = read_agent_policy_settings(lib.state)
        perm_store = _read_ai_permission_store(lib.state)
    except (PolicyConfigurationError, ValueError, OSError) as exc:
        raise PolicyStateError(
            'Refused agent command because private AI permission or policy state could not be safely verified: '
            f'{_format_policy_error(exc)}'
        ) from None
    return agent_settings, catalog, perm_store


def verify_private_policy_state(lib, *, check_projects: bool = False) -> dict[str, int]:
    """Fail-closed preflight checking state dir, config, permissions, and catalog files."""
    agent_settings, _, _ = _load_verified_policy_snapshot(lib, check_projects=check_projects)
    return agent_settings


def lookup_passage_work_id(lib, passage_id: str) -> str | None:
    """Resolve ``work_id`` for a current or historical passage without reading full body text."""
    try:
        with lib._db() as db:
            row = db.execute('SELECT work_id FROM passages WHERE id=?', (passage_id,)).fetchone()
            if row is not None:
                return str(row['work_id'])
    except ValueError:
        return None
    history_path = lib.state / 'passage-history.sqlite3'
    if not assert_ordinary_path(history_path, 'Passage history database', expect_dir=False):
        return None
    try:
        uri = history_path.resolve().as_uri() + '?mode=ro'
        with open_sqlite(uri, uri=True) as history:
            row = history.execute('SELECT work_id FROM extents WHERE id=?', (passage_id,)).fetchone()
            if row is not None and row[0] is not None:
                return str(row[0])
    except (sqlite3.Error, OSError) as exc:
        raise PolicyStateError(
            f'Passage history database could not be safely read: {_format_policy_error(exc)}'
        ) from None
    return None


def lookup_unit_work_id(lib, unit_id: str) -> str | None:
    """Resolve ``work_id`` for a reading unit without reading full body text."""
    try:
        with lib._db() as db:
            row = db.execute('SELECT work_id FROM reading_units WHERE id=?', (unit_id,)).fetchone()
            if row is not None:
                return str(row['work_id'])
    except ValueError:
        return None
    return None


def lookup_section_work_id(lib, section_id: str) -> str | None:
    """Resolve ``work_id`` for a section without reading full body text."""
    try:
        with lib._db() as db:
            row = db.execute('SELECT work_id FROM sections WHERE id=?', (section_id,)).fetchone()
            if row is not None:
                return str(row['work_id'])
    except ValueError:
        return None
    return None


def _unit_selectable_blocks(lib, unit_id: str) -> list[dict[str, Any]]:
    """Return selectable non-boilerplate text blocks for ``unit_id`` in reading order."""
    from . import block_records

    try:
        with lib._db() as db:
            blocks: list[dict[str, Any]] = []
            for block in block_records.blocks_for_unit(db, unit_id):
                if (
                    block.get('is_boilerplate')
                    or block.get('kind') == 'pagebreak'
                    or not str(block.get('text') or '').strip()
                ):
                    continue
                blocks.append(block)
            return blocks
    except ValueError:
        return []


def _selection_item_receipt_id(item: dict[str, Any]) -> str | None:
    existing = item.get('receipt_id')
    if isinstance(existing, str) and existing.strip():
        return existing.strip()
    sel_id = item.get('id')
    quotation = item.get('quotation')
    if isinstance(sel_id, str) and sel_id.strip() and isinstance(quotation, str):
        sha = item.get('quotation_sha256')
        if not isinstance(sha, str) or not sha.strip():
            sha = hashlib.sha256(quotation.encode('utf-8')).hexdigest()
        return stable('receipt', sel_id.strip(), sha.strip())
    return None


def _load_selection_records_map(lib) -> dict[str, dict[str, Any]]:
    """Parse ``selections.jsonl`` once using strict physical-line JSON parsing."""
    selections_path = lib.state / 'selections.jsonl'
    raw = read_strict_text(selections_path, 'Saved selections log')
    if raw is None:
        return {}
    records: dict[str, dict[str, Any]] = {}
    for raw_line in raw.split('\n'):
        line = raw_line[:-1] if raw_line.endswith('\r') else raw_line
        if not line.strip():
            continue
        try:
            item = json.loads(line, parse_constant=reject_json_constant)
            validate_json_depth(item, 'Saved selections log')
        except (ValueError, RecursionError):
            raise PolicyStateError('Saved selections log contains invalid JSON.') from None
        if not isinstance(item, dict):
            raise PolicyStateError('Saved selections log contains a non-object entry.')
        sel_id = item.get('id')
        if isinstance(sel_id, str) and sel_id:
            records[sel_id] = item
        rcpt_id = _selection_item_receipt_id(item)
        if isinstance(rcpt_id, str) and rcpt_id:
            records[rcpt_id] = item
    return records


class _LazySelectionCache:
    """Load ``selections.jsonl`` at most once, and only on the first actual lookup.

    When ``target_id`` is provided (single-selection calls), stops scanning at the
    matching row and caches only that single record instead of retaining the full file.
    """

    def __init__(self, lib, *, target_id: str | None = None) -> None:
        self._lib = lib
        self._target_id = target_id
        self._loaded = False
        self._records: dict[str, dict[str, Any]] = {}

    def get(self, selection_id: str) -> dict[str, Any] | None:
        if self._target_id is not None:
            if selection_id == self._target_id:
                if not self._loaded:
                    rec = _lookup_selection_record(self._lib, self._target_id)
                    if rec is not None:
                        self._records[self._target_id] = rec
                    self._loaded = True
                return self._records.get(selection_id)
            return _lookup_selection_record(self._lib, selection_id)
        if not self._loaded:
            self._records = _load_selection_records_map(self._lib)
            self._loaded = True
        return self._records.get(selection_id)


def _lookup_selection_record(
    lib,
    selection_id: str,
    *,
    selections_by_id: dict[str, dict[str, Any]] | _LazySelectionCache | None = None,
) -> dict[str, Any] | None:
    """Resolve a saved selection record from ``selections.jsonl`` streaming physical lines until matched."""
    if selections_by_id is not None:
        return selections_by_id.get(selection_id)
    selections_path = lib.state / 'selections.jsonl'
    with open_strict_lines(selections_path, 'Saved selections log') as lines:
        if lines is None:
            return None
        for line in lines:
            if not line.strip():
                continue
            try:
                item = json.loads(line, parse_constant=reject_json_constant)
                validate_json_depth(item, 'Saved selections log')
            except (ValueError, RecursionError):
                raise PolicyStateError('Saved selections log contains invalid JSON.') from None
            if not isinstance(item, dict):
                raise PolicyStateError('Saved selections log contains a non-object entry.')
            if item.get('id') == selection_id or _selection_item_receipt_id(item) == selection_id:
                return item
    return None


def lookup_selection_work_id(
    lib,
    selection_id: str,
    *,
    selections_by_id: dict[str, dict[str, Any]] | _LazySelectionCache | None = None,
) -> str | None:
    """Resolve ``work_id`` for a saved selection without returning its quotation text."""
    item = _lookup_selection_record(lib, selection_id, selections_by_id=selections_by_id)
    if item is None:
        return None
    work_id = item.get('work_id')
    if isinstance(work_id, str) and work_id.strip():
        return work_id
    raise PolicyStateError('Saved selection record is missing a valid work_id.')


def lookup_receipt_work_id(lib, receipt: Any) -> str | None:
    """Resolve ``work_id`` for a receipt ID, selection ID, or JSON receipt payload."""
    if isinstance(receipt, str):
        token = receipt.strip()
        if not token:
            return None
        if token.startswith('{'):
            try:
                parsed = json.loads(token, parse_constant=reject_json_constant)
                validate_json_depth(parsed, 'Quotation receipt')
            except (ValueError, RecursionError, PolicyConfigurationError):
                return None
            if not isinstance(parsed, dict):
                return None
            receipt = parsed
        else:
            return lookup_selection_work_id(lib, token)
    if isinstance(receipt, dict):
        inner = receipt.get('quotation_receipt') if isinstance(receipt.get('quotation_receipt'), dict) else receipt
        claimed_selection_id = inner.get('selection_id', receipt.get('selection_id', receipt.get('id')))
        claimed_receipt_id = inner.get('receipt_id', receipt.get('receipt_id'))
        if isinstance(claimed_selection_id, str) and claimed_selection_id.strip():
            return lookup_selection_work_id(lib, claimed_selection_id.strip())
        if isinstance(claimed_receipt_id, str) and claimed_receipt_id.strip():
            return lookup_selection_work_id(lib, claimed_receipt_id.strip())
    return None


def resolve_usage_work_id(
    lib,
    event: dict[str, Any],
    *,
    selections_by_id: dict[str, dict[str, Any]] | _LazySelectionCache | None = None,
) -> str | None:
    """Resolve ``work_id`` for a usage event across explicit IDs and ``(target_scope, target_id)``."""
    if not isinstance(event, dict):
        return None
    work_id = event.get('work_id') or event.get('source_work_id')
    if isinstance(work_id, str) and work_id.strip():
        return work_id.strip()
    passage_id = event.get('passage_id') or event.get('source_passage_id')
    if isinstance(passage_id, str) and passage_id.strip():
        found = lookup_passage_work_id(lib, passage_id.strip())
        if found:
            return found
    unit_id = event.get('unit_id')
    if isinstance(unit_id, str) and unit_id.strip():
        found = lookup_unit_work_id(lib, unit_id.strip())
        if found:
            return found
    selection_id = event.get('selection_id')
    if isinstance(selection_id, str) and selection_id.strip():
        found = lookup_selection_work_id(lib, selection_id.strip(), selections_by_id=selections_by_id)
        if found:
            return found
    target_scope = event.get('target_scope')
    target_id = event.get('target_id')
    if isinstance(target_scope, str) and isinstance(target_id, str) and target_id.strip():
        cleaned_target = target_id.strip()
        if target_scope == 'work':
            return cleaned_target
        if target_scope == 'passage':
            found = lookup_passage_work_id(lib, cleaned_target)
            if found:
                return found
        elif target_scope == 'unit':
            found = lookup_unit_work_id(lib, cleaned_target)
            if found:
                return found
        elif target_scope == 'selection':
            found = lookup_selection_work_id(lib, cleaned_target, selections_by_id=selections_by_id)
            if found:
                return found
    source_identity = event.get('source_identity')
    if isinstance(source_identity, dict):
        si_work = source_identity.get('work_id')
        if isinstance(si_work, str) and si_work.strip():
            return si_work.strip()
    return None


def build_agent_context(
    lib,
    *,
    project_id: str,
    agent_name: str | None = None,
    dispatch_mode: DispatchMode = DISPATCH_MODE_AGENT_CLI,
) -> dict[str, Any]:
    """Read-only snapshot of active project metadata, Project AI policy, and work-record status.

    Creates no directories or files and appends no work-record entries.
    """
    validated_mode = validate_dispatch_mode(dispatch_mode)
    actor = Actor.agent(agent_name) if agent_name is not None else None
    agent_settings = verify_private_policy_state(lib, check_projects=True)
    project = get_project(lib, project_id)
    if project.get('archived'):
        raise ValueError(
            f"Project '{project['id']}' is archived. Restore the project before starting an agent session."
        )
    inspected = work_record_store(lib).inspect(project['id'])
    verification = dict(inspected.get('verification') or {})
    context: dict[str, Any] = {
        'project': {
            'id': project['id'],
            'title': project['title'],
            'description': project.get('description', ''),
            'archived': bool(project.get('archived', False)),
            'parent_type': project.get('parent_type'),
            'parent_id': project.get('parent_id'),
            'parent_title': project.get('parent_title', ''),
            'parent_term': project.get('parent_term', ''),
            'parent_archived': bool(project.get('parent_archived', False)),
            'work_record_enabled': bool(project.get('work_record_enabled')),
            'work_record_source': project.get('work_record_source', 'default'),
        },
        'actor': actor.to_dict() if actor is not None else None,
        'ai_policy': {
            'ai_policy_text': _combined_ai_policy(project),
            'course_ai_policy_text': str(project.get('course_ai_policy') or ''),
            'project_ai_policy_text': str(project.get('ai_policy') or ''),
            'course_restrictions': project['course_ai_policy_restrictions'],
            'project_restrictions': project['ai_policy_restrictions'],
            'inherited_restrictions': project['inherited_ai_policy_restrictions'],
            'effective_restrictions': project['effective_ai_policy_restrictions'],
            'restriction_sources': project['ai_policy_restriction_sources'],
            'active_overrides': project['active_ai_policy_overrides'],
            'local_only_excerpt_bounds': {
                'max_excerpt_chars': agent_settings['local_only_max_excerpt_chars'],
                'max_blocks': agent_settings['local_only_max_blocks'],
            },
            'source_permission_precedence': SOURCE_PERMISSION_PRECEDENCE_NOTE,
        },
        'work_record': {
            'project_id': project['id'],
            'enabled': bool(project.get('work_record_enabled')),
            'override': project.get('work_record_override'),
            'source': project.get('work_record_source', 'default'),
            'record_id': inspected.get('record_id', project['id']),
            'valid': bool(verification.get('valid', False)),
            'status': verification.get('status', 'empty'),
            'entry_count': int(verification.get('entry_count', 0)),
            'head_seq': int(verification.get('head_seq', 0)),
            'head_hash': verification.get('head_hash', ''),
            'issues': list(verification.get('issues') or []),
            'summary': dict(inspected.get('summary') or {}),
        },
        'agent_defaults': {
            'search_default_engine': 'exact',
            'paid_semantic_requires_explicit_authorization': True,
            'local_only_bounded_excerpts': True,
        },
        'instructions': {
            'enforcement': 'instructions_only',
            'enforcement_label': ACTIVITY_RULE_ENFORCEMENT_LABEL,
            'enforcement_note': (
                'These chat-activity rules, citation style, and syllabus AI statement are '
                'instructions for the agent host to follow in conversation. The Reading Room '
                'cannot enforce chat-activity rules inside an external agent host; tool rules '
                'in ai_policy.effective_restrictions (including forbid_all_ai and '
                'forbid_proofreading) remain enforced in code by the Agent CLI.'
            ),
            'activity_rules': project['effective_ai_activity_rules'],
            'activity_rule_sources': project['ai_activity_rule_sources'],
            'activity_rule_details': project['ai_activity_rule_details'],
            'blocked_by_forbid_all_ai': bool(project['activity_rules_blocked_by_forbid_all_ai']),
            'proofreading_enforced_in_code': {
                'forbid_proofreading': bool(
                    project['effective_ai_policy_restrictions'].get('forbid_proofreading', False)
                ),
                'forbid_all_ai': bool(
                    project['effective_ai_policy_restrictions'].get('forbid_all_ai', False)
                ),
                'note': (
                    'forbid_all_ai and forbid_proofreading keep their code-enforced meaning '
                    'and are never weakened by chat-activity rules.'
                ),
            },
            'citation_style': {
                'id': project['effective_citation_style'],
                'label': project['effective_citation_style_label'],
                'source': project['citation_style_source'],
                'planned_note': CITATION_STYLE_PLANNED_NOTE,
            },
            'syllabus_ai_statement': str(project.get('syllabus_ai_statement') or ''),
            'project_ai_policy_note': str(project.get('ai_policy') or ''),
        },
    }
    if validated_mode == DISPATCH_MODE_IN_APP_POINTER:
        context['dispatch_mode'] = DISPATCH_MODE_IN_APP_POINTER
        context['ai_policy']['in_app_external_limits'] = {
            'max_chars': IN_APP_EXTERNAL_MAX_CHARS,
            'max_blocks': IN_APP_EXTERNAL_MAX_BLOCKS,
            'search_hit_max_chars': IN_APP_EXTERNAL_SEARCH_HIT_MAX_CHARS,
            'search_total_chars': IN_APP_EXTERNAL_SEARCH_TOTAL_CHARS,
        }
        context['agent_defaults']['local_only_bounded_excerpts'] = False
        context['agent_defaults']['local_only_pointer_only'] = True
    return context


def _policy_source_phrase(policy_source: str) -> str:
    if policy_source == 'course':
        return 'parent Course AI policy'
    if policy_source == 'project':
        return 'Project AI policy'
    if policy_source == 'course_and_project':
        return 'parent Course and Project AI policy'
    return 'source AI processing permission'


def _override_instructions(project_id: str | None, rule: str, *, override_allowed: bool) -> str:
    if not override_allowed:
        return (
            'This boundary is enforced by the source’s Local only AI processing permission. '
            'Project AI policies and author policy overrides can never broaden a local-only source.'
        )
    target = project_id or '<project_id>'
    return (
        'Only the author may record a Project AI policy override with a recorded reason '
        f'outside an agent session: '
        f'library project override-add {target} --rule {rule} --reason "<reason>"'
    )


def resolve_agent_cli_checkpoint(
    lib,
    *,
    project_id: str | None = None,
    agent_name: str | None = None,
    command_name: str | None = None,
    check_active_env_project: bool = True,
    readonly: bool = False,
) -> AgentCheckpoint | None:
    """Return an ``AgentCheckpoint`` when invoked in Agent CLI mode, or ``None`` for human CLI.

    When ``check_active_env_project=True`` and ``LIBRARY_PROJECT`` names a different
    project than ``project_id``, the active session project's ``forbid_all_ai`` rule
    is also enforced before proceeding so an agent cannot bypass an active session ban
    by targeting another project ID. When ``readonly=True``, Project policies are read
    without calling write/recovery preflight so verification works on archived or
    damaged work records.
    """
    from .projects import get_project
    from .work_records import preflight_project_activity

    if agent_name is not None:
        agent_actor = Actor.agent(agent_name)
    else:
        env_agent = os.environ.get('LIBRARY_AGENT_NAME')
        if env_agent is None or env_agent == '':
            return None
        agent_actor = Actor.agent(env_agent)

    env_project = os.environ.get('LIBRARY_PROJECT')
    cleaned_env_project: str | None = None
    if env_project is not None and env_project != '':
        if not env_project.strip():
            raise ValueError('LIBRARY_PROJECT must be a valid project ID.')
        cleaned_env_project = env_project

    if check_active_env_project and cleaned_env_project and project_id and cleaned_env_project != project_id:
        if readonly:
            active_project = get_project(lib, cleaned_env_project)
        else:
            active_project = preflight_project_activity(
                lib,
                cleaned_env_project,
                actor=agent_actor,
                producer=CLI_PRODUCER,
                require_enabled=False,
                return_disabled=True,
            )
        active_cp = AgentCheckpoint(
            lib,
            actor=agent_actor,
            project=active_project,
            producer=CLI_PRODUCER,
            log_refusals=not readonly,
        )
        if active_cp.effective_restrictions.get('forbid_all_ai'):
            active_cp._refuse_project_rule(command_name or 'agent', 'forbid_all_ai')

    effective_project_id = project_id if (isinstance(project_id, str) and project_id.strip()) else cleaned_env_project
    project = None
    if effective_project_id is not None:
        if readonly:
            project = get_project(lib, effective_project_id)
        else:
            project = preflight_project_activity(
                lib,
                effective_project_id,
                actor=agent_actor,
                producer=CLI_PRODUCER,
                require_enabled=False,
                return_disabled=True,
            )
    return AgentCheckpoint(
        lib,
        actor=agent_actor,
        project=project,
        producer=CLI_PRODUCER,
        log_refusals=not readonly,
    )


def resolve_in_app_checkpoint(
    lib,
    *,
    project_id: str | None = None,
    agent_name: str = 'Reading Room Assistant',
    actor_id: str | None = None,
    producer: str = 'in_app_assistant',
    log_refusals: bool = True,
    readonly: bool = False,
    persist_pointers: bool | None = None,
    external_allowed_max_chars: int | None = None,
    external_allowed_max_blocks: int | None = None,
    external_allowed_search_hit_max_chars: int | None = None,
    external_allowed_search_total_chars: int | None = None,
) -> AgentCheckpoint:
    """Return an ``AgentCheckpoint`` configured for in-app pointer-only dispatch (ADR 0018).

    Uses the exact same single checkpoint enforcement path as Agent CLI, switching to
    ``dispatch_mode='in_app_pointer'`` so **Local only** sources emit zero wording (only
    Passage pointers with opaque handles) and **External AI allowed** sources stay within
    documented in-app size limits (narrowable by Project AI policy).
    """
    from .projects import get_project
    from .work_records import preflight_project_activity

    agent_actor = Actor.agent(agent_name, actor_id=actor_id)
    project = None
    if project_id is not None:
        if not isinstance(project_id, str) or not project_id.strip():
            raise ValueError('Provide a valid project ID.')
        cleaned_pid = project_id.strip()
        if readonly:
            project = get_project(lib, cleaned_pid)
        else:
            project = preflight_project_activity(
                lib,
                cleaned_pid,
                actor=agent_actor,
                producer=producer,
                require_enabled=False,
                return_disabled=True,
            )
    effective_persist = (not readonly) if persist_pointers is None else bool(persist_pointers)
    return AgentCheckpoint(
        lib,
        actor=agent_actor,
        project=project,
        producer=producer,
        log_refusals=bool(log_refusals) and not readonly,
        dispatch_mode=DISPATCH_MODE_IN_APP_POINTER,
        persist_pointers=effective_persist,
        external_allowed_max_chars=external_allowed_max_chars,
        external_allowed_max_blocks=external_allowed_max_blocks,
        external_allowed_search_hit_max_chars=external_allowed_search_hit_max_chars,
        external_allowed_search_total_chars=external_allowed_search_total_chars,
    )


def _resolve_work_record_entry_work_id(
    lib,
    entry: dict[str, Any],
    *,
    selections_by_id: dict[str, dict[str, Any]] | _LazySelectionCache | None = None,
) -> str | None:
    """Resolve ``work_id`` for a work-record entry from its ``details`` dict."""
    details = entry.get('details')
    if not isinstance(details, dict):
        return None
    found = resolve_usage_work_id(lib, details, selections_by_id=selections_by_id)
    if found:
        return found
    scope = details.get('scope')
    target_id = details.get('target_id')
    if isinstance(scope, str) and isinstance(target_id, str) and target_id.strip():
        cleaned = target_id.strip()
        if scope == 'work':
            return cleaned
        if scope == 'passage':
            return lookup_passage_work_id(lib, cleaned)
        if scope == 'unit':
            return lookup_unit_work_id(lib, cleaned)
        if scope == 'selection':
            return lookup_selection_work_id(lib, cleaned, selections_by_id=selections_by_id)
        if scope == 'section':
            return lookup_section_work_id(lib, cleaned)
    return None


_USAGE_PROSE_FIELDS: tuple[str, ...] = ('quotation', 'evidence', 'notes')
_WORK_RECORD_DETAIL_PROSE_FIELDS: tuple[str, ...] = (
    'quotation',
    'quote_excerpt',
    'evidence',
    'note',
    'disclosure_text',
    'evidence_preview',
    'description',
    'excerpt',
    'text',
    'page_witness_edition_evidence',
    'page_witness_identity',
    'revision_note',
    'reason',
    'source',
    'source_label',
    'before',
    'after',
    'anchor',
    'context',
    'comment',
    'observed_text',
)


def _clip_text_fields_in_budget(
    container: dict[str, Any],
    fields: tuple[str, ...],
    max_chars: int,
) -> tuple[bool, int]:
    """Share one single character budget across ``fields`` in ``container``.

    Returns ``(any_clipped, chars_used)``.
    """
    remaining = max(0, max_chars)
    used = 0
    any_clipped = False
    for field in fields:
        val = container.get(field)
        if not isinstance(val, str):
            continue
        if not val:
            continue
        if remaining <= 0:
            container[field] = ''
            any_clipped = True
            continue
        clipped, was_clipped = truncate_excerpt(val, remaining)
        container[field] = clipped
        used += len(clipped)
        remaining = max(0, remaining - len(clipped))
        any_clipped = any_clipped or was_clipped
    return any_clipped, used


class AgentCheckpoint:
    """Single checkpoint for Agent CLI bounded excerpts and in-app pointer-only dispatch."""

    def __init__(
        self,
        lib,
        *,
        actor: Actor,
        project: dict[str, Any] | None = None,
        producer: str = CLI_PRODUCER,
        log_refusals: bool = True,
        dispatch_mode: DispatchMode = DISPATCH_MODE_AGENT_CLI,
        persist_pointers: bool = True,
        external_allowed_max_chars: int | None = None,
        external_allowed_max_blocks: int | None = None,
        external_allowed_search_hit_max_chars: int | None = None,
        external_allowed_search_total_chars: int | None = None,
    ) -> None:
        if actor.kind != 'agent':
            raise ValueError('AgentCheckpoint requires an agent actor.')
        self._dispatch_mode: DispatchMode = validate_dispatch_mode(dispatch_mode)
        self._persist_pointers: bool = bool(persist_pointers)
        self.in_app_external_max_chars: int = (
            validate_in_app_limit(
                external_allowed_max_chars,
                name='external_allowed_max_chars',
                maximum=IN_APP_EXTERNAL_MAX_CHARS,
            )
            if external_allowed_max_chars is not None
            else IN_APP_EXTERNAL_MAX_CHARS
        )
        self.in_app_external_max_blocks: int = (
            validate_in_app_limit(
                external_allowed_max_blocks,
                name='external_allowed_max_blocks',
                maximum=IN_APP_EXTERNAL_MAX_BLOCKS,
            )
            if external_allowed_max_blocks is not None
            else IN_APP_EXTERNAL_MAX_BLOCKS
        )
        self.in_app_search_hit_max_chars: int = (
            validate_in_app_limit(
                external_allowed_search_hit_max_chars,
                name='external_allowed_search_hit_max_chars',
                maximum=IN_APP_EXTERNAL_SEARCH_HIT_MAX_CHARS,
            )
            if external_allowed_search_hit_max_chars is not None
            else IN_APP_EXTERNAL_SEARCH_HIT_MAX_CHARS
        )
        self.in_app_search_total_chars: int = (
            validate_in_app_limit(
                external_allowed_search_total_chars,
                name='external_allowed_search_total_chars',
                maximum=IN_APP_EXTERNAL_SEARCH_TOTAL_CHARS,
            )
            if external_allowed_search_total_chars is not None
            else IN_APP_EXTERNAL_SEARCH_TOTAL_CHARS
        )
        self.lib = lib
        self.actor = actor
        self.project = project
        self.producer = producer
        self._log_refusals = log_refusals
        self.agent_settings, self._catalog, self._perm_store = _load_verified_policy_snapshot(
            lib, check_projects=project is not None
        )
        self._acquisitions_by_work: dict[str, list[dict[str, Any]]] = (
            _acquisitions_by_work(self._catalog) if self._catalog is not None else {}
        )
        self._files_by_work: dict[str, list[dict[str, Any]]] = (
            _files_by_work(self._catalog) if self._catalog is not None else {}
        )
        self._unreadable_acquisitions: bool = (
            _has_unreconciled_unreadable_acquisitions(lib.state, self._catalog)
            if self._catalog is not None
            else False
        )
        if project is not None:
            self.effective_restrictions: dict[str, Any] = dict(project['effective_ai_policy_restrictions'])
            self.restriction_sources: dict[str, str] = dict(project['ai_policy_restriction_sources'])
        else:
            self.effective_restrictions = default_restrictions()
            self.restriction_sources = {key: 'none' for key in self.effective_restrictions}
        self._source_cache: dict[str, SourcePolicyDecision] = {}
        self._segment_notes_by_passage: dict[str, set[str]] | None = None
        self._segment_notes_cache_key: tuple[int, int] | None = None
        self._pointer_registry: dict[str, dict[str, Any]] = {}
        self._work_body_index_cache: dict[str, WorkBodyIndex | None] = {}
        self._work_bib_cache: dict[str, dict[str, Any]] = {}
        self._refusal_context: dict[str, Any] = {}

    def set_refusal_context(self, context: Mapping[str, Any] | None = None) -> None:
        """Attach optional wording-free metadata (e.g. chat_id, tool_name) to logged refusals."""
        if not context:
            self._refusal_context = {}
            return
        cleaned: dict[str, Any] = {}
        for key in ('surface', 'chat_id', 'parent_turn_id', 'request_id', 'tool_name', 'step_number'):
            val = context.get(key)
            if val is not None and val != '':
                cleaned[key] = val
        self._refusal_context = cleaned

    @property
    def dispatch_mode(self) -> DispatchMode:
        """Return the immutable dispatch mode for this checkpoint instance."""
        return self._dispatch_mode

    @property
    def is_pointer_mode(self) -> bool:
        """Return True when this checkpoint enforces in-app pointer-only dispatch."""
        return self._dispatch_mode == DISPATCH_MODE_IN_APP_POINTER

    def refresh_policy_state(self) -> None:
        """Reload live source AI permissions, catalog, agent settings, and bound project policy."""
        self.agent_settings, self._catalog, self._perm_store = _load_verified_policy_snapshot(
            self.lib, check_projects=self.project is not None
        )
        self._acquisitions_by_work = (
            _acquisitions_by_work(self._catalog) if self._catalog is not None else {}
        )
        self._files_by_work = (
            _files_by_work(self._catalog) if self._catalog is not None else {}
        )
        self._unreadable_acquisitions = (
            _has_unreconciled_unreadable_acquisitions(self.lib.state, self._catalog)
            if self._catalog is not None
            else False
        )
        self._source_cache.clear()
        self._work_body_index_cache.clear()
        self._work_bib_cache.clear()
        if self.project is not None:
            pid = str(self.project.get('id') or '').strip()
            try:
                refreshed = self.lib.project(pid)
            except (ValueError, KeyError, PolicyConfigurationError, OSError) as exc:
                raise PolicyStateError(
                    f'Refused dispatch because the bound project could not be verified: {_format_policy_error(exc)}'
                ) from None
            if refreshed.get('archived'):
                raise PolicyStateError(f'Refused dispatch because project {pid!r} is archived.')
            self.project = refreshed
            self.effective_restrictions = dict(refreshed['effective_ai_policy_restrictions'])
            self.restriction_sources = dict(refreshed['ai_policy_restriction_sources'])

    def pointer_registry(self) -> dict[str, dict[str, Any]]:
        """Return a defensive copy of opaque Passage pointer targets minted in this session."""
        return copy.deepcopy(self._pointer_registry)

    def resolve_pointer(self, handle: str) -> dict[str, Any]:
        """Resolve an opaque Passage pointer handle locally back to reader or Bookshare handoff."""
        return resolve_passage_pointer(self.lib, handle, registry=self._pointer_registry)

    def _work_body_index(self, work_id: str) -> WorkBodyIndex | None:
        if not isinstance(work_id, str) or not work_id.strip():
            return None
        wid = work_id.strip()
        if wid not in self._work_body_index_cache:
            self._work_body_index_cache[wid] = build_work_body_index(self.lib, wid)
        return self._work_body_index_cache[wid]

    def _work_bib_summary(
        self,
        work_id: str,
        *,
        work_dict: dict[str, Any] | None = None,
        fallback_title: str = '',
        fallback_creator: str = '',
        fallback_edition: Any = None,
    ) -> dict[str, Any]:
        wid = work_id.strip() if isinstance(work_id, str) else ''
        if work_dict is None and wid and wid in self._work_bib_cache:
            cached = copy.deepcopy(self._work_bib_cache[wid])
            if not cached.get('title') and fallback_title:
                cached['title'] = fallback_title
            if not cached.get('creator') and fallback_creator:
                cached['creator'] = fallback_creator
                cached['creators'] = [fallback_creator]
            return cached
        cat_work = None
        if wid and self._catalog is not None and isinstance(self._catalog.get('works'), dict):
            raw_w = self._catalog['works'].get(wid)
            if isinstance(raw_w, dict):
                cat_work = raw_w
        db_work = None
        if wid:
            try:
                from .exact_index import resolve_work_db

                with self.lib._db() as db:
                    target_db = resolve_work_db(db, wid)
                    if target_db is not None:
                        wrow = target_db.execute('SELECT data FROM works WHERE id=?', (wid,)).fetchone()
                        if wrow is not None and wrow[0]:
                            parsed_w = json.loads(wrow[0], parse_constant=reject_json_constant)
                            validate_json_depth(parsed_w, 'Indexed work record')
                            if isinstance(parsed_w, dict):
                                db_work = parsed_w
            except (ValueError, sqlite3.Error, OSError, PolicyConfigurationError):
                db_work = None
        merged: dict[str, Any] = {}
        contrib_keys = ('author', 'authors', 'editors', 'translators', 'contributors')

        def _layer_work(base: dict[str, Any], override: dict[str, Any]) -> None:
            has_contrib_override = any(k in override for k in contrib_keys)
            if has_contrib_override:
                for ck in contrib_keys:
                    base.pop(ck, None)
            base_meta = dict(base['metadata']) if isinstance(base.get('metadata'), dict) else {}
            if has_contrib_override:
                for ck in contrib_keys:
                    base_meta.pop(ck, None)
            for k, v in override.items():
                if k == 'metadata':
                    continue
                if v is not None and (v != '' or k not in base or (has_contrib_override and k in contrib_keys)):
                    base[k] = v
            ov_meta = override.get('metadata') if isinstance(override.get('metadata'), dict) else {}
            if base_meta or ov_meta:
                base['metadata'] = {**base_meta, **ov_meta}

        if isinstance(cat_work, dict):
            merged.update(cat_work)
        if isinstance(db_work, dict):
            _layer_work(merged, db_work)
        if isinstance(work_dict, dict):
            # Prefer effective/curated work_dict fields over indexed/raw intake values.
            _layer_work(merged, work_dict)
        summary = extract_source_bibliographic_summary(
            merged or None,
            fallback_title=fallback_title,
            fallback_creator=fallback_creator,
            fallback_edition=fallback_edition,
        )
        if wid and work_dict is None:
            self._work_bib_cache[wid] = copy.deepcopy(summary)
        return summary

    def _resolve_pointer_locator(
        self,
        work_id: str,
        *,
        passage_id: str | None = None,
        unit_id: str | None = None,
        section_id: str | None = None,
        heading: str = '',
        raw_locator: Any = None,
        body_index: WorkBodyIndex | None = None,
        require_body_index: bool = False,
    ) -> dict[str, Any]:
        if isinstance(raw_locator, dict) and raw_locator:
            return sanitize_pointer_locator(
                raw_locator,
                body_index=body_index,
                require_body_index=require_body_index,
            )
        from . import block_records, citations
        from .exact_index import resolve_work_db

        wid = work_id.strip() if isinstance(work_id, str) else ''
        if wid:
            try:
                with self.lib._db() as db:
                    target_db = resolve_work_db(db, wid)
                    if target_db is not None:
                        w_row = target_db.execute('SELECT data FROM works WHERE id=?', (wid,)).fetchone()
                        work_data = None
                        if w_row is not None and w_row[0]:
                            parsed_w = json.loads(w_row[0], parse_constant=reject_json_constant)
                            validate_json_depth(parsed_w, 'Indexed work record')
                            if isinstance(parsed_w, dict):
                                work_data = parsed_w
                        blk_rows: list[dict[str, Any]] = []
                        sec_dict: dict[str, Any] = {'title': heading} if heading else {}
                        witness_targets: list[tuple[str, str]] = []
                        if isinstance(passage_id, str) and passage_id.strip():
                            pid = passage_id.strip()
                            prow = target_db.execute(
                                'SELECT section_id, first_ordinal, last_ordinal FROM passages WHERE id=? AND work_id=?',
                                (pid, wid),
                            ).fetchone()
                            if prow is not None:
                                blk_rows = block_records.blocks_in_range(
                                    target_db, wid, prow['first_ordinal'], prow['last_ordinal'], limit=200
                                )
                                sid = str(prow['section_id']) if prow['section_id'] else section_id
                                if sid:
                                    srow = target_db.execute('SELECT data FROM sections WHERE id=?', (sid,)).fetchone()
                                    if srow is not None and srow['data']:
                                        parsed_s = json.loads(srow['data'], parse_constant=reject_json_constant)
                                        validate_json_depth(parsed_s, 'Indexed section record')
                                        if isinstance(parsed_s, dict):
                                            sec_dict = parsed_s
                                witness_targets = [('passage', pid)] + ([('section', sid)] if sid else [])
                        elif isinstance(unit_id, str) and unit_id.strip():
                            uid = unit_id.strip()
                            blk_rows = block_records.blocks_for_unit(target_db, uid)[:200]
                            sec_dict = {'title': heading, 'structure_role': 'chapter'}
                            witness_targets = [('unit', uid)]
                        elif isinstance(section_id, str) and section_id.strip():
                            sid = section_id.strip()
                            srow = target_db.execute('SELECT data FROM sections WHERE id=?', (sid,)).fetchone()
                            if srow is not None and srow['data']:
                                parsed_s = json.loads(srow['data'], parse_constant=reject_json_constant)
                                validate_json_depth(parsed_s, 'Indexed section record')
                                if isinstance(parsed_s, dict):
                                    sec_dict = parsed_s
                            blk_rows = block_records.blocks_for_section(target_db, sid, limit=200)
                            witness_targets = [('section', sid)]
                        if blk_rows or sec_dict:
                            blk_file_ids = [
                                str(b['file_id'])
                                for b in blk_rows
                                if isinstance(b, dict) and isinstance(b.get('file_id'), str) and b['file_id'].strip()
                            ]
                            src_hashes = work_source_hashes(
                                self.lib,
                                wid,
                                catalog=self._catalog,
                                file_ids=blk_file_ids or None,
                            )
                            if not src_hashes:
                                src_hashes = work_source_hashes(self.lib, wid, catalog=self._catalog)
                            computed = citations.resolve_locator_ladder(
                                self.lib,
                                blk_rows,
                                sec_dict,
                                warnings=[],
                                work_id=wid,
                                edition_id=work_data.get('edition_id') if isinstance(work_data, dict) else None,
                                source_hashes=src_hashes or None,
                                witness_targets=witness_targets,
                                work=work_data if isinstance(work_data, dict) else None,
                            )
                            return sanitize_pointer_locator(
                                computed,
                                body_index=body_index,
                                require_body_index=require_body_index,
                            )
            except (ValueError, sqlite3.Error, OSError, PolicyConfigurationError):
                pass
        if heading:
            return sanitize_pointer_locator(
                {
                    'type': 'section',
                    'value': heading,
                    'display': f'sec. “{heading}”',
                    'verified': False,
                    'origin': 'indexed_heading',
                    'origin_label': 'Chapter or section heading',
                    'rung': 'chapter_or_section',
                },
                body_index=body_index,
                require_body_index=require_body_index,
            )
        return unavailable_pointer_locator()

    def _flush_pointer_targets(self, targets: list[dict[str, Any]]) -> None:
        if not self._persist_pointers or not targets:
            return
        try:
            persist_pointer_targets(self.lib, targets)
        except (PolicyConfigurationError, OSError) as exc:
            raise PolicyStateError(
                'Refused pointer-mode dispatch because the local passage pointer store could not be safely updated: '
                f'{_format_policy_error(exc)}'
            ) from None

    def _mint_pointer(
        self,
        *,
        scope: PointerScope,
        target_id: str,
        work_id: str,
        decision: SourcePolicyDecision,
        heading: Any = '',
        raw_locator: Any = None,
        work_dict: dict[str, Any] | None = None,
        fallback_title: str = '',
        fallback_creator: str = '',
        fallback_edition: Any = None,
        passage_id: str | None = None,
        unit_id: str | None = None,
        section_id: str | None = None,
        selection_id: str | None = None,
        block_id: str | None = None,
        pending_targets: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        target = build_pointer_target(
            scope=scope,
            target_id=target_id,
            work_id=work_id,
            passage_id=passage_id,
            unit_id=unit_id,
            section_id=section_id,
            selection_id=selection_id,
            block_id=block_id,
        )
        self._pointer_registry[target['handle']] = target
        if pending_targets is not None:
            pending_targets.append(target)
        else:
            self._flush_pointer_targets([target])

        body_index = self._work_body_index(work_id) if decision.pointer_only else None
        if decision.pointer_only:
            safe_heading, heading_withheld = sanitize_pointer_heading(
                heading,
                body_index=body_index,
                require_body_index=True,
            )
        else:
            raw_h = str(heading or '').strip()
            safe_heading, heading_withheld = raw_h[:240], False
        locator = self._resolve_pointer_locator(
            work_id,
            passage_id=passage_id,
            unit_id=unit_id,
            section_id=section_id,
            heading=safe_heading,
            raw_locator=raw_locator,
            body_index=body_index,
            require_body_index=decision.pointer_only,
        )
        source_bib = self._work_bib_summary(
            work_id,
            work_dict=work_dict,
            fallback_title=fallback_title,
            fallback_creator=fallback_creator,
            fallback_edition=fallback_edition,
        )
        if decision.pointer_only:
            clean_creator = sanitize_pointer_attribution(source_bib.get('creator', ''), body_index=body_index)
            clean_creators = [
                c
                for c in (
                    sanitize_pointer_attribution(item, body_index=body_index)
                    for item in (source_bib.get('creators') or [])
                )
                if c
            ]
            source_bib['creator'] = clean_creator or '; '.join(clean_creators)
            source_bib['creators'] = clean_creators
            for role_list_key in ('authors', 'editors', 'translators'):
                if isinstance(source_bib.get(role_list_key), list):
                    source_bib[role_list_key] = [
                        c
                        for c in (
                            sanitize_pointer_attribution(item, body_index=body_index)
                            for item in source_bib[role_list_key]
                        )
                        if c
                    ]
            if isinstance(source_bib.get('contributors'), list):
                clean_role_contribs: list[dict[str, str]] = []
                for entry in source_bib['contributors']:
                    if isinstance(entry, dict):
                        cname = sanitize_pointer_attribution(entry.get('name', ''), body_index=body_index)
                        if cname:
                            clean_role_contribs.append({'name': cname, 'role': str(entry.get('role') or 'contributor')})
                source_bib['contributors'] = clean_role_contribs
        reason = (
            POINTER_ONLY_WITHHELD_REASON
            if decision.source_permission == LOCAL_ONLY
            else POINTER_ONLY_PROJECT_REASON
        ) if decision.pointer_only else None
        return build_passage_pointer(
            handle=target['handle'],
            scope=scope,
            pointer_only=decision.pointer_only,
            source=source_bib,
            heading=safe_heading,
            heading_withheld=heading_withheld,
            locator=locator,
            source_permission=decision.source_permission,
            wording_withheld_reason=reason,
        )

    @staticmethod
    def _sanitize_pointer_heading_fields(
        container: dict[str, Any],
        *,
        body_index: WorkBodyIndex | None = None,
        require_body_index: bool = True,
    ) -> list[tuple[str, str]]:
        """Sanitize heading/title fields on a Local only pointer-mode container."""
        replacements: list[tuple[str, str]] = []
        for key in (
            'heading',
            'section_title',
            'unit_title',
            'contextual_title',
            'contribution_title',
            'contribution_short_title',
        ):
            raw_val = container.get(key)
            if isinstance(raw_val, str) and raw_val.strip():
                safe_val, changed = sanitize_pointer_heading(
                    raw_val,
                    body_index=body_index,
                    require_body_index=require_body_index,
                )
                if changed:
                    replacements.append((raw_val, safe_val))
                container[key] = safe_val
        if isinstance(container.get('heading_path'), list):
            clean_path: list[str] = []
            for seg in container['heading_path']:
                if isinstance(seg, str) and seg.strip():
                    safe_seg, changed = sanitize_pointer_heading(
                        seg,
                        body_index=body_index,
                        require_body_index=require_body_index,
                    )
                    if changed:
                        replacements.append((seg, safe_seg))
                    if safe_seg:
                        clean_path.append(safe_seg)
            container['heading_path'] = clean_path
        return replacements

    @classmethod
    def _sanitize_pointer_attribution_fields(
        cls,
        container: dict[str, Any],
        *,
        body_index: WorkBodyIndex | None = None,
        require_body_index: bool = True,
    ) -> None:
        """Sanitize attribution/credit fields across a container, its source_identity, and component_locators."""
        if isinstance(container.get('attribution'), str):
            container['attribution'] = sanitize_pointer_attribution(
                container['attribution'],
                body_index=body_index,
                require_body_index=require_body_index,
            )
        for ev_key in ('attribution_evidence', 'bibliography_authors_evidence'):
            if isinstance(container.get(ev_key), str):
                container[ev_key] = ''
        if isinstance(container.get('source_identity'), dict):
            cls._sanitize_pointer_attribution_fields(
                container['source_identity'],
                body_index=body_index,
                require_body_index=require_body_index,
            )
        if isinstance(container.get('component_locators'), list):
            for comp_loc in container['component_locators']:
                if not isinstance(comp_loc, dict):
                    continue
                cls._sanitize_pointer_heading_fields(
                    comp_loc,
                    body_index=body_index,
                    require_body_index=require_body_index,
                )
                if isinstance(comp_loc.get('title'), str) and comp_loc['title'].strip():
                    safe_t, _ = sanitize_pointer_heading(
                        comp_loc['title'],
                        body_index=body_index,
                        require_body_index=require_body_index,
                    )
                    comp_loc['title'] = safe_t
                cls._sanitize_pointer_attribution_fields(
                    comp_loc,
                    body_index=body_index,
                    require_body_index=require_body_index,
                )

    @staticmethod
    def _strip_in_app_private_paths(container: dict[str, Any]) -> None:
        """Recursively remove local filesystem paths and personal Bookshare URLs from outgoing in-app payloads."""
        private_keys = (
            'path',
            'folder',
            'root',
            'library_root',
            'state_dir',
            'db_path',
            'catalog_path',
            'stored_path',
            'source_path',
            'archive_path',
            'file_path',
            'previous_paths',
            'source_paths',
            'source_files',
            'missing_files',
            'cache',
            'bookshare_reader_url',
            'bookshare_reader_href',
            'bookshare_reader_scope',
            'bookshare_reader_label',
            'read_url',
            'read_path',
            'cite_url',
            'cite_path',
            'book_path',
            'spot_check_url',
            'local_url',
        )
        private_link_keys = (
            'source_files',
            'local_passage',
            'local_citation',
            'local_unit',
            'local_selection',
            'local_preview',
        )
        stack: list[Any] = [container]
        seen: set[int] = set()
        while stack:
            current = stack.pop()
            obj_id = id(current)
            if obj_id in seen:
                continue
            seen.add(obj_id)
            if isinstance(current, dict):
                for key in private_keys:
                    current.pop(key, None)
                links = current.get('links')
                if isinstance(links, dict):
                    for lkey in private_link_keys:
                        links.pop(lkey, None)
                for key in list(current.keys()):
                    val = current.get(key)
                    if isinstance(val, str) and 'read.bookshare.org' in val.casefold():
                        current.pop(key, None)
                    elif isinstance(val, (dict, list)):
                        stack.append(val)
            elif isinstance(current, list):
                for item in current:
                    if isinstance(item, (dict, list)):
                        stack.append(item)

    @classmethod
    def _filter_static_warnings(cls, warnings: Any) -> list[str]:
        if not isinstance(warnings, list):
            return []
        return [
            w
            for w in warnings
            if isinstance(w, str) and w and cls._is_static_citation_warning(w)
        ]

    @staticmethod
    def _scrub_rendered_citation_strings(
        container: dict[str, Any],
        replacements: list[tuple[str, str]],
    ) -> None:
        """Replace or remove unsanitized heading/locator strings across plain, HTML, and Markdown citation text."""
        if not replacements:
            return

        def _apply_str(text: str, *, is_html: bool = False) -> str:
            updated = text
            for raw_val, safe_val in replacements:
                if not raw_val:
                    continue
                target_raw = html_lib.escape(raw_val, quote=True) if is_html else raw_val
                target_safe = html_lib.escape(safe_val, quote=True) if is_html else safe_val
                for candidate_raw in dict.fromkeys((target_raw, raw_val)):
                    if not candidate_raw or candidate_raw not in updated:
                        continue
                    if target_safe:
                        updated = updated.replace(candidate_raw, target_safe)
                    else:
                        updated = updated.replace(f', {candidate_raw}', '')
                        updated = updated.replace(candidate_raw, '')
            updated = re.sub(r'\s{2,}', ' ', updated).strip()
            updated = re.sub(r',\s*\.', '.', updated)
            return updated

        for key in ('full_note', 'short_note', 'bibliography'):
            if isinstance(container.get(key), str) and container[key]:
                container[key] = _apply_str(container[key], is_html=False)
        for fmt_key, is_html in (('html', True), ('markdown', False)):
            block = container.get(fmt_key)
            if isinstance(block, dict):
                for key in ('full_note', 'short_note', 'bibliography'):
                    if isinstance(block.get(key), str) and block[key]:
                        block[key] = _apply_str(block[key], is_html=is_html)

    def _sanitize_work_for_pointer_mode(
        self,
        book: dict[str, Any],
        decision: SourcePolicyDecision,
        *,
        pending_targets: list[dict[str, Any]] | None = None,
        remaining_chars: int | None = None,
    ) -> dict[str, Any]:
        """Sanitize a book/work dict in ``in_app_pointer`` mode."""
        work_id = decision.work_id
        if decision.pointer_only:
            body_index = self._work_body_index(work_id)
            pointer = self._mint_pointer(
                scope='work',
                target_id=work_id,
                work_id=work_id,
                decision=decision,
                work_dict=book,
                pending_targets=pending_targets,
            )
            src_bib = pointer['source']
            raw_meta = book.get('metadata') if isinstance(book.get('metadata'), dict) else {}
            safe_meta = {
                k: raw_meta[k]
                for k in ('edition', 'publication_year', 'year', 'publisher', 'isbn', 'language')
                if raw_meta.get(k) is not None
            }
            clean_work: dict[str, Any] = {
                'id': work_id,
                'title': src_bib['title'],
                'author': '; '.join(src_bib.get('authors') or []),
                'authors': list(src_bib.get('authors') or []),
                'editors': list(src_bib.get('editors') or []),
                'translators': list(src_bib.get('translators') or []),
                'contributors': list(src_bib.get('contributors') or []),
                'metadata': safe_meta,
                'pointer_only': True,
                'handle': pointer['handle'],
                'passage_pointer': pointer,
                'source_permission': decision.source_permission,
                'bounded': True,
                'bound_reason': decision.bound_reason,
                'bound_scope': decision.bound_scope,
                'max_excerpt_chars': 0,
                'max_excerpt_blocks': 0,
            }
            for safe_id_key in ('edition_id', 'volume_id'):
                if book.get(safe_id_key) is not None:
                    clean_work[safe_id_key] = book[safe_id_key]
            if isinstance(book.get('sections'), list):
                safe_sections: list[dict[str, Any]] = []
                for sec in book['sections']:
                    if not isinstance(sec, dict):
                        continue
                    sec_id = str(sec.get('id') or '').strip()
                    safe_title, title_withheld = sanitize_pointer_heading(
                        sec.get('title'),
                        body_index=body_index,
                        require_body_index=True,
                    )
                    sec_entry: dict[str, Any] = {
                        'id': sec_id,
                        'title': safe_title,
                        'heading_withheld': title_withheld,
                        'attribution': sanitize_pointer_attribution(sec.get('attribution'), body_index=body_index),
                        'pointer_only': True,
                    }
                    if sec_id:
                        sec_ptr = self._mint_pointer(
                            scope='section',
                            target_id=sec_id,
                            work_id=work_id,
                            decision=decision,
                            heading=sec.get('title'),
                            work_dict=book,
                            section_id=sec_id,
                            pending_targets=pending_targets,
                        )
                        sec_entry['handle'] = sec_ptr['handle']
                        sec_entry['passage_pointer'] = sec_ptr
                    safe_sections.append(sec_entry)
                clean_work['sections'] = safe_sections
            return clean_work

        item = copy.deepcopy(book)
        self._strip_in_app_private_paths(item)
        if 'structure' in item:
            item['structure'] = self._scrub_structure_for_pointer_mode(item['structure'])
        if remaining_chars is not None and decision.max_excerpt_chars is not None:
            remaining: int | None = min(max(0, remaining_chars), decision.max_excerpt_chars)
        elif remaining_chars is not None:
            remaining = max(0, remaining_chars)
        else:
            remaining = decision.max_excerpt_chars
        if remaining is not None:
            if isinstance(item.get('notes'), str):
                _, used_notes = _clip_text_fields_in_budget(item, ('notes',), remaining)
                remaining = max(0, remaining - used_notes)
            used_item_meta = self._bound_section_metadata(item, remaining)
            remaining = max(0, remaining - used_item_meta)
            used_cls = self._bound_work_classifications(item, remaining)
            remaining = max(0, remaining - used_cls)
            sections = item.get('sections')
            if isinstance(sections, list):
                for sec in sections:
                    if isinstance(sec, dict):
                        used_sec = self._bound_section_metadata(sec, remaining)
                        remaining = max(0, remaining - used_sec)
        pointer = self._mint_pointer(
            scope='work',
            target_id=work_id,
            work_id=work_id,
            decision=decision,
            work_dict=book,
            pending_targets=pending_targets,
        )
        item['pointer_only'] = False
        item['handle'] = pointer['handle']
        item['passage_pointer'] = pointer
        item['source_permission'] = decision.source_permission
        return item

    def _log_refusal(
        self,
        *,
        command_name: str,
        rule: str,
        scope: Literal['project_policy', 'source_permission'],
        policy_source: str,
        explanation: str,
        override_allowed: bool,
        work_id: str | None = None,
    ) -> tuple[bool, str | None]:
        if not self._log_refusals or self.project is None or not self.project.get('work_record_enabled'):
            return False, None
        details: dict[str, Any] = {
            'cli_command': command_name,
            'rule': rule,
            'scope': scope,
            'policy_source': policy_source,
            'override_allowed': override_allowed,
        }
        if work_id is not None:
            details['work_id'] = work_id
        if self._refusal_context:
            for ctx_key, ctx_val in self._refusal_context.items():
                if ctx_key not in details:
                    details[ctx_key] = ctx_val
        entry = record_project_activity(
            self.lib,
            self.project['id'],
            actor=self.actor,
            entry_type='agent_policy_refusal',
            category='ai_assistance',
            producer=self.producer,
            attestation='system_recorded',
            summary=_clip_line(f'Refused {command_name} under {rule}: {explanation}', 900),
            details=details,
            require_enabled=False,
        )
        if entry is None:
            return False, None
        return True, str(entry['entry_id'])

    def refuse(
        self,
        *,
        command_name: str,
        rule: str,
        scope: Literal['project_policy', 'source_permission'],
        policy_source: str,
        explanation: str,
        override_allowed: bool,
        work_id: str | None = None,
    ) -> None:
        """Log a policy refusal to the Project work record (if enabled) and raise PolicyRefusalError."""
        recorded, entry_id = self._log_refusal(
            command_name=command_name,
            rule=rule,
            scope=scope,
            policy_source=policy_source,
            explanation=explanation,
            override_allowed=override_allowed,
            work_id=work_id,
        )
        raise PolicyRefusalError(
            command=command_name,
            rule=rule,
            scope=scope,
            policy_source=policy_source,
            explanation=explanation,
            override_allowed=override_allowed,
            override_instructions=_override_instructions(
                self.project['id'] if self.project is not None else None,
                rule,
                override_allowed=override_allowed,
            ),
            work_record_recorded=recorded,
            work_record_entry_id=entry_id,
        )

    def _refuse_project_rule(self, command_name: str, rule: str, detail: str | None = None) -> None:
        source = self.restriction_sources.get(rule, 'project')
        if source not in ('course', 'project', 'course_and_project'):
            source = 'project'
        rule_desc = detail or RESTRICTION_DESCRIPTIONS.get(rule, f'Rule {rule} forbids this action.')
        explanation = (
            f"Refused agent command '{command_name}' because the {_policy_source_phrase(source)} "
            f"enforces '{rule}': {rule_desc}"
        )
        self.refuse(
            command_name=command_name,
            rule=rule,
            scope='project_policy',
            policy_source=source,
            explanation=explanation,
            override_allowed=True,
        )

    def enforce_project_policy(
        self,
        command_name: str,
        *,
        exact: bool | None = None,
        with_context: bool = False,
    ) -> None:
        """Enforce live Project AI policy restrictions before executing any service call."""
        if self.project is None:
            return
        eff = self.effective_restrictions
        if eff['forbid_all_ai']:
            self._refuse_project_rule(command_name, 'forbid_all_ai')
        if command_name in ('search', 'scripture passage'):
            if eff['forbid_search']:
                self._refuse_project_rule(command_name, 'forbid_search')
            if exact is False:
                if eff['forbid_semantic_search']:
                    self._refuse_project_rule(
                        command_name,
                        'forbid_semantic_search',
                        'Semantic / non-exact search is forbidden for this project; use --exact for wholly local exact-text search.',
                    )
                if eff['require_local_only']:
                    self._refuse_project_rule(
                        command_name,
                        'require_local_only',
                        'This project requires local-only processing; non-exact semantic search is refused. Use --exact.',
                    )
            if with_context:
                if eff['forbid_reading']:
                    self._refuse_project_rule(
                        command_name,
                        'forbid_reading',
                        'Reading source context via `search --with-context` is forbidden for this project.',
                    )
                if eff['forbid_citation_drafting']:
                    self._refuse_project_rule(
                        command_name,
                        'forbid_citation_drafting',
                        'Drafting citation attachments via `search --with-context` is forbidden for this project.',
                    )
        elif command_name in ('read', 'read-unit', 'selection', 'create-selection'):
            if eff['forbid_reading']:
                self._refuse_project_rule(command_name, 'forbid_reading')
        elif command_name == 'contents':
            if eff['forbid_contents']:
                self._refuse_project_rule(command_name, 'forbid_contents')
        elif command_name in ('cite', 'cite-unit', 'cite-selection', 'zotero'):
            if eff['forbid_citation_drafting']:
                self._refuse_project_rule(command_name, 'forbid_citation_drafting')
        elif command_name in ('snapshot-draft', 'record-proofread', 'reconcile-proofread'):
            if eff['forbid_proofreading']:
                self._refuse_project_rule(command_name, 'forbid_proofreading')
        elif command_name == 'usage_record':
            if eff['forbid_record_use']:
                self._refuse_project_rule(command_name, 'forbid_record_use')
        elif command_name in ('quotation-check', 'quotation-check check'):
            if eff['forbid_search']:
                self._refuse_project_rule(command_name, 'forbid_search')
            if eff['forbid_reading']:
                self._refuse_project_rule(command_name, 'forbid_reading')
        elif command_name == 'work-record pre-submission-check':
            self._enforce_pre_submission_rules(command_name, eff)

    def _enforce_pre_submission_rules(self, command_name: str, eff: dict[str, bool]) -> None:
        if eff.get('forbid_search'):
            self._refuse_project_rule(command_name, 'forbid_search')
        if eff.get('forbid_reading'):
            self._refuse_project_rule(command_name, 'forbid_reading')
        if eff.get('forbid_proofreading'):
            self._refuse_project_rule(command_name, 'forbid_proofreading')

    def recheck_pre_submission_policy_locked(self, live_project: dict[str, Any]) -> None:
        """Recheck Project AI policy inside writer lock without nested locking."""
        raw_eff = live_project.get('effective_ai_policy_restrictions')
        eff = dict(raw_eff) if isinstance(raw_eff, dict) else dict(self.restrictions)
        if eff.get('forbid_all_ai'):
            raise PolicyRefusalError(
                command='work-record pre-submission-check',
                rule='forbid_all_ai',
                scope='project_policy',
                policy_source=self.restriction_sources.get('forbid_all_ai', 'project'),
                explanation="Refused agent command 'work-record pre-submission-check' because 'forbid_all_ai' is enforced.",
                override_allowed=False,
            )
        for rule in ('forbid_search', 'forbid_reading', 'forbid_proofreading'):
            if eff.get(rule):
                raise PolicyRefusalError(
                    command='work-record pre-submission-check',
                    rule=rule,
                    scope='project_policy',
                    policy_source=self.restriction_sources.get(rule, 'project'),
                    explanation=f"Refused agent command 'work-record pre-submission-check' because '{rule}' is enforced.",
                    override_allowed=True,
                )

    def resolve_search_engine(
        self,
        *,
        exact_flag: bool,
        semantic_flag: bool,
        engine_arg: str | None,
        local_candidate_arg: str | None = None,
        with_context: bool = False,
    ) -> tuple[str | None, bool]:
        """Resolve agent search engine safely: default wholly local `--exact`, zero surprise paid calls."""
        if local_candidate_arg is not None:
            if exact_flag or semantic_flag or engine_arg is not None:
                raise ValueError('Do not combine --local-candidate with --exact, --semantic, or --engine.')
            self.enforce_project_policy('search', exact=False, with_context=with_context)
            return None, False
        if exact_flag or (not semantic_flag and engine_arg is None):
            self.enforce_project_policy('search', exact=True, with_context=with_context)
            return 'exact', True

        self.enforce_project_policy('search', exact=False, with_context=with_context)
        try:
            config = read_strict_json_object(self.lib.state / 'config.json', 'Library configuration') or {}
        except (PolicyConfigurationError, OSError) as exc:
            raise PolicyStateError(
                'Refused semantic search because library configuration could not be safely read: '
                f'{_format_policy_error(exc)}'
            ) from None
        sem_raw = config.get('semantic')
        if sem_raw is not None and not isinstance(sem_raw, dict):
            raise PolicyStateError('Library configuration "semantic" section must be a JSON object.')
        sem = sem_raw or {}
        for flag in ('enabled', 'full_build_approved'):
            if flag in sem and type(sem[flag]) is not bool:
                raise PolicyStateError(
                    f'Library configuration "semantic.{flag}" must be true or false.'
                )
        primary_engine = sem.get('engine')
        valid_primary = False
        if sem.get('enabled') is True and sem.get('full_build_approved') is True:
            if primary_engine in ('local', 'openai'):
                valid_primary = True
            elif isinstance(primary_engine, str) and primary_engine.startswith('local:'):
                from .local_embeddings import parse_local_candidate_engine
                try:
                    valid_primary = parse_local_candidate_engine(primary_engine) is not None
                except ValueError:
                    valid_primary = False
            if not valid_primary:
                raise PolicyStateError(
                    'Library configuration "semantic.engine" is not a supported semantic engine.'
                )
        authorized_full = valid_primary
        restricted_raw = config.get('restricted_local_semantic')
        if restricted_raw is not None and not isinstance(restricted_raw, dict):
            raise PolicyStateError(
                'Library configuration "restricted_local_semantic" section must be a JSON object.'
            )
        restricted_enabled = False
        if isinstance(restricted_raw, dict):
            raw_enabled = restricted_raw.get('enabled', False)
            if type(raw_enabled) is not bool:
                raise PolicyStateError(
                    'Library configuration "restricted_local_semantic.enabled" must be true or false.'
                )
            if raw_enabled:
                rcid = restricted_raw.get('candidate_id')
                from .local_embeddings import get_candidate
                try:
                    if not isinstance(rcid, str) or get_candidate(rcid).id != rcid:
                        raise ValueError('invalid candidate_id')
                except ValueError:
                    raise PolicyStateError(
                        'Library configuration "restricted_local_semantic" requires a valid candidate_id.'
                    ) from None
                restricted_enabled = True
        if semantic_flag:
            if not (authorized_full or restricted_enabled):
                raise ValueError(
                    'Semantic search is not enabled and authorized for this library. '
                    'Use --exact for wholly local search, or authorize semantic search first.'
                )
            return None, False
        if engine_arg == 'openai':
            if not (authorized_full and sem.get('engine') == 'openai'):
                raise ValueError(
                    'OpenAI semantic search is not enabled and authorized for this library. '
                    'Use --exact for wholly local search, or authorize OpenAI semantic search first.'
                )
            return 'openai', False
        if engine_arg == 'local':
            return 'local', False
        raise ValueError('Unknown semantic engine.')

    def resolve_source_policy(self, work_id: str) -> SourcePolicyDecision:
        """Live-check ``Library.ai_permission(work_id)`` and combine with project narrowing rules.

        Source permission ALWAYS takes precedence for ``local_only`` works:
        project policy can only narrow the bound further, never broaden it.
        """
        if not isinstance(work_id, str) or not work_id.strip():
            raise PolicyStateError(
                'Cannot verify source AI processing permission because the work identifier is missing.'
            )
        cached = self._source_cache.get(work_id)
        if cached is not None:
            return cached
        try:
            catalog = self._catalog
            if catalog is None:
                raise PolicyConfigurationError(
                    'Private library catalog (catalog.json) is missing; cannot verify source AI processing permission.'
                )
            works = catalog.get('works')
            if not isinstance(works, dict) or work_id not in works or not isinstance(works[work_id], dict):
                raise PolicyConfigurationError(
                    f'Work {work_id!r} is missing from private library catalog (catalog.json); '
                    'cannot verify source AI processing permission.'
                )
            perm = _work_permission_from_store(
                self._perm_store,
                catalog,
                work_id,
                acquisitions_by_work=self._acquisitions_by_work,
                files_by_work=self._files_by_work,
                unreadable_acquisitions=self._unreadable_acquisitions,
            )
        except (PolicyConfigurationError, ValueError, OSError) as exc:
            raise PolicyStateError(
                'Refused agent command because source AI processing permission could not be verified: '
                f'{_format_policy_error(exc)}'
            ) from None

        is_local = bool(perm['is_local_only'])
        source_permission: Literal['local_only', 'external_allowed'] = (
            LOCAL_ONLY if is_local else EXTERNAL_ALLOWED
        )
        source_origin = str(perm.get('origin') or 'default')
        source_origin_label = str(perm.get('origin_label') or source_origin)
        source_reason = str(perm.get('reason') or '')

        lib_chars = self.agent_settings['local_only_max_excerpt_chars']
        lib_blocks = self.agent_settings['local_only_max_blocks']

        eff = self.effective_restrictions
        proj_require_local = bool(eff['require_local_only'])
        proj_chars = eff['max_excerpt_chars']
        proj_blocks = eff['max_excerpt_blocks']

        if self.is_pointer_mode:
            if is_local:
                narrowed_by_project = proj_require_local or proj_chars is not None or proj_blocks is not None
                bound_scope_ptr: Literal[
                    'none',
                    'source_permission',
                    'project_policy',
                    'source_permission_and_project_policy',
                    'in_app_size_limit',
                    'in_app_size_limit_and_project_policy',
                ] = 'source_permission_and_project_policy' if narrowed_by_project else 'source_permission'
                # Keep free-text author source_reason local-only in pointer mode; expose static origin label only.
                origin_display = source_origin_label if source_origin_label and len(source_origin_label) <= 80 else 'Local only'
                decision = SourcePolicyDecision(
                    work_id=work_id,
                    source_permission=source_permission,
                    source_origin=source_origin,
                    source_origin_label=source_origin_label,
                    source_reason=source_reason,
                    excerpt_bounded=True,
                    max_excerpt_chars=0,
                    max_excerpt_blocks=0,
                    bound_reason=(
                        f'Passage pointer only because this source’s AI processing permission is '
                        f'Local only ({origin_display}). Zero source wording is sent to in-app AI providers.'
                    ),
                    bound_scope=bound_scope_ptr,
                    override_allowed=False,
                    pointer_only=True,
                    navigation_restricted=True,
                )
            elif proj_require_local:
                decision = SourcePolicyDecision(
                    work_id=work_id,
                    source_permission=source_permission,
                    source_origin=source_origin,
                    source_origin_label=source_origin_label,
                    source_reason=source_reason,
                    excerpt_bounded=True,
                    max_excerpt_chars=0,
                    max_excerpt_blocks=0,
                    bound_reason=(
                        'Passage pointer only because Project AI policy enforces require_local_only. '
                        'Zero source wording is sent to in-app AI providers.'
                    ),
                    bound_scope='project_policy',
                    override_allowed=True,
                    pointer_only=True,
                    navigation_restricted=True,
                )
            else:
                eff_chars = (
                    min(self.in_app_external_max_chars, proj_chars)
                    if proj_chars is not None
                    else self.in_app_external_max_chars
                )
                eff_blocks = (
                    min(self.in_app_external_max_blocks, proj_blocks)
                    if proj_blocks is not None
                    else self.in_app_external_max_blocks
                )
                has_proj_cap = proj_chars is not None or proj_blocks is not None
                if has_proj_cap:
                    rules_used = [
                        rule
                        for rule, active in (
                            ('max_excerpt_chars', proj_chars is not None),
                            ('max_excerpt_blocks', proj_blocks is not None),
                        )
                        if active
                    ]
                    bound_reason_ext = (
                        f'External AI allowed source bounded by in-app size limits and Project AI policy '
                        f'({", ".join(rules_used)}): at most {eff_chars} characters and {eff_blocks} '
                        f'{"block" if eff_blocks == 1 else "blocks"} per call; continuation is disabled by project policy.'
                    )
                    ext_scope: Literal[
                        'none',
                        'source_permission',
                        'project_policy',
                        'source_permission_and_project_policy',
                        'in_app_size_limit',
                        'in_app_size_limit_and_project_policy',
                    ] = 'in_app_size_limit_and_project_policy'
                else:
                    bound_reason_ext = (
                        f'External AI allowed source bounded by in-app request size limits: '
                        f'at most {eff_chars} characters and {eff_blocks} '
                        f'{"block" if eff_blocks == 1 else "blocks"} per call.'
                    )
                    ext_scope = 'in_app_size_limit'
                decision = SourcePolicyDecision(
                    work_id=work_id,
                    source_permission=source_permission,
                    source_origin=source_origin,
                    source_origin_label=source_origin_label,
                    source_reason=source_reason,
                    excerpt_bounded=True,
                    max_excerpt_chars=eff_chars,
                    max_excerpt_blocks=eff_blocks,
                    bound_reason=bound_reason_ext,
                    bound_scope=ext_scope,
                    override_allowed=True,
                    pointer_only=False,
                    navigation_restricted=has_proj_cap,
                )
            self._source_cache[work_id] = decision
            return decision

        if is_local:
            eff_chars = min(lib_chars, proj_chars) if proj_chars is not None else lib_chars
            eff_blocks = min(lib_blocks, proj_blocks) if proj_blocks is not None else lib_blocks
            narrowed_by_project = (
                (proj_chars is not None and proj_chars < lib_chars)
                or (proj_blocks is not None and proj_blocks < lib_blocks)
            )
            bound_scope: Literal[
                'none',
                'source_permission',
                'project_policy',
                'source_permission_and_project_policy',
                'in_app_size_limit',
                'in_app_size_limit_and_project_policy',
            ] = 'source_permission_and_project_policy' if narrowed_by_project else 'source_permission'
            extra = (
                ' Project AI policy narrows the excerpt cap further.'
                if narrowed_by_project
                else ''
            )
            reason_suffix = f' ({source_origin_label}: {source_reason})' if source_reason else f' ({source_origin_label})'
            bound_reason = (
                f'Bounded excerpt enforced because this source’s AI processing permission is '
                f'Local only{reason_suffix}. At most {eff_chars} characters and {eff_blocks} '
                f'{"block" if eff_blocks == 1 else "blocks"} are returned per agent call; full text '
                f'continuation is disabled.{extra}'
            )
            decision = SourcePolicyDecision(
                work_id=work_id,
                source_permission=source_permission,
                source_origin=source_origin,
                source_origin_label=source_origin_label,
                source_reason=source_reason,
                excerpt_bounded=True,
                max_excerpt_chars=eff_chars,
                max_excerpt_blocks=eff_blocks,
                bound_reason=bound_reason,
                bound_scope=bound_scope,
                override_allowed=False,
                pointer_only=False,
                navigation_restricted=True,
            )
        elif proj_require_local or proj_chars is not None or proj_blocks is not None:
            if proj_require_local:
                eff_chars = min(lib_chars, proj_chars) if proj_chars is not None else lib_chars
                eff_blocks = min(lib_blocks, proj_blocks) if proj_blocks is not None else lib_blocks
            else:
                eff_chars = proj_chars
                eff_blocks = proj_blocks
            parts: list[str] = []
            if eff_chars is not None:
                parts.append(f'at most {eff_chars} characters')
            if eff_blocks is not None:
                parts.append(f'at most {eff_blocks} {"block" if eff_blocks == 1 else "blocks"}')
            cap_phrase = ' and '.join(parts)
            rules_used = [
                rule
                for rule, active in (
                    ('require_local_only', proj_require_local),
                    ('max_excerpt_chars', proj_chars is not None),
                    ('max_excerpt_blocks', proj_blocks is not None),
                )
                if active
            ]
            bound_reason = (
                f'Bounded excerpt enforced by Project AI policy ({", ".join(rules_used)}): '
                f'{cap_phrase} per agent call; full text continuation is disabled.'
            )
            decision = SourcePolicyDecision(
                work_id=work_id,
                source_permission=source_permission,
                source_origin=source_origin,
                source_origin_label=source_origin_label,
                source_reason=source_reason,
                excerpt_bounded=True,
                max_excerpt_chars=eff_chars,
                max_excerpt_blocks=eff_blocks,
                bound_reason=bound_reason,
                bound_scope='project_policy',
                override_allowed=True,
                pointer_only=False,
                navigation_restricted=True,
            )
        else:
            decision = SourcePolicyDecision(
                work_id=work_id,
                source_permission=source_permission,
                source_origin=source_origin,
                source_origin_label=source_origin_label,
                source_reason=source_reason,
                excerpt_bounded=False,
                max_excerpt_chars=None,
                max_excerpt_blocks=None,
                bound_reason=None,
                bound_scope='none',
                override_allowed=True,
                pointer_only=False,
                navigation_restricted=False,
            )

        self._source_cache[work_id] = decision
        return decision

    def enforce_read_navigation(
        self,
        command_name: str,
        source_policy: SourcePolicyDecision,
        *,
        offset: int = 0,
        cursor: int = 0,
        anchor: str | None = None,
    ) -> None:
        """Prevent sequential offset/cursor/anchor extraction past excerpt or pointer-only bounds."""
        restricted = (
            source_policy.navigation_restricted
            if self.is_pointer_mode
            else source_policy.excerpt_bounded
        )
        if not restricted:
            return
        if not (offset > 0 or cursor > 0 or anchor is not None):
            return
        is_source_bound = source_policy.source_permission == LOCAL_ONLY
        if is_source_bound:
            rule = 'local_only_pointer_only' if source_policy.pointer_only else 'local_only_excerpt_bound'
            scope: Literal['project_policy', 'source_permission'] = 'source_permission'
            policy_source = 'source_ai_permission'
            override_allowed = False
        else:
            if self.effective_restrictions['require_local_only']:
                rule = 'require_local_only'
            elif self.effective_restrictions['max_excerpt_chars'] is not None:
                rule = 'max_excerpt_chars'
            else:
                rule = 'max_excerpt_blocks'
            scope = 'project_policy'
            policy_source = self.restriction_sources.get(rule, 'project')
            if policy_source not in ('course', 'project', 'course_and_project'):
                policy_source = 'project'
            override_allowed = True

        if offset > 0:
            action_desc = f'stepping to non-zero passage offset ({offset})'
        elif cursor > 0:
            action_desc = f'stepping to non-zero reading-unit cursor ({cursor})'
        else:
            action_desc = 'jumping to a specific block anchor inside a reading unit'

        boundary_phrase = (
            'restricted to passage pointers only'
            if source_policy.pointer_only
            else 'restricted to bounded excerpts'
        )
        explanation = (
            f'Refused {action_desc} because this source is {boundary_phrase} '
            f'({source_policy.bound_reason})'
        )
        self.refuse(
            command_name=command_name,
            rule=rule,
            scope=scope,
            policy_source=policy_source,
            explanation=explanation,
            override_allowed=override_allowed,
            work_id=source_policy.work_id,
        )

    @staticmethod
    def _bound_blocks(
        blocks: list[dict[str, Any]],
        *,
        max_chars: int | None,
        max_blocks: int | None,
    ) -> tuple[list[dict[str, Any]], bool, int]:
        bounded: list[dict[str, Any]] = []
        remaining = max_chars
        truncated = False
        consumed_chars = 0

        for idx, block in enumerate(blocks):
            if max_blocks is not None and len(bounded) >= max_blocks:
                truncated = True
                break
            if remaining is not None and remaining <= 0:
                truncated = True
                break
            item = copy.deepcopy(block)
            text = str(item.get('text') or '')
            if remaining is not None and len(text) > remaining:
                clipped, _ = truncate_excerpt(text, remaining)
                item['text'] = clipped
                item['fragment'] = True
                item.pop('cells', None)
                _clear_block_extras(item)
                pre_ellipsis = max(0, len(clipped) - (1 if clipped.endswith('…') else 0))
                if isinstance(item.get('ocr'), dict):
                    from .pdf_ocr import slice_block_ocr

                    sliced_ocr = slice_block_ocr(item['ocr'], 0, pre_ellipsis)
                    if sliced_ocr is not None:
                        item['ocr'] = sliced_ocr
                if is_strict_int(item.get('source_char_start')):
                    max_end = item.get('source_length')
                    candidate_end = item['source_char_start'] + pre_ellipsis
                    item['source_char_end'] = (
                        min(candidate_end, max_end) if is_strict_int(max_end) else candidate_end
                    )
                bounded.append(item)
                consumed_chars += len(clipped)
                remaining = 0
                truncated = True
                break
            if item.get('fragment'):
                _clear_block_extras(item)
            block_cost = len(text)
            if 'cells' in item:
                serialized_cells = json.dumps(item['cells'], ensure_ascii=False, separators=(',', ':'))
                if remaining is not None and block_cost + len(serialized_cells) > remaining:
                    item.pop('cells', None)
                    item['fragment'] = True
                    _clear_block_extras(item)
                    truncated = True
                else:
                    block_cost += len(serialized_cells)
            if not item.get('fragment'):
                extras_cost = _block_extras_prose_chars(item)
                if extras_cost > 0:
                    if remaining is not None and block_cost + extras_cost > remaining:
                        _clear_block_extras(item)
                        truncated = True
                    else:
                        block_cost += extras_cost
            bounded.append(item)
            consumed_chars += block_cost
            if remaining is not None:
                remaining -= block_cost
        return bounded, truncated, consumed_chars

    @staticmethod
    def _scrub_structure_for_pointer_mode(value: Any) -> Any:
        """Remove all heading/excerpt/sample evidence from structure diagnostics for in-app pointer mode."""
        if isinstance(value, dict):
            cleaned: dict[str, Any] = {}
            for key, item in value.items():
                if key in ('boundary_samples', 'contents_evidence', 'evidence'):
                    cleaned[key] = []
                elif key in ('excerpt', 'heading', 'label', 'text', 'snippet', 'sample'):
                    continue
                else:
                    cleaned[key] = AgentCheckpoint._scrub_structure_for_pointer_mode(item)
            return cleaned
        if isinstance(value, list):
            return [AgentCheckpoint._scrub_structure_for_pointer_mode(item) for item in value]
        return value

    @staticmethod
    def _scrub_structure_excerpts(value: Any) -> Any:
        """Remove prose excerpts/boundary_samples/contents_evidence embedded in structure diagnostics."""
        if isinstance(value, dict):
            cleaned: dict[str, Any] = {}
            for key, item in value.items():
                if key in ('boundary_samples', 'contents_evidence'):
                    cleaned[key] = []
                elif key == 'excerpt':
                    continue
                else:
                    cleaned[key] = AgentCheckpoint._scrub_structure_excerpts(item)
            return cleaned
        if isinstance(value, list):
            return [AgentCheckpoint._scrub_structure_excerpts(item) for item in value]
        return value

    @staticmethod
    def _strip_read_url_match_params(url: Any) -> Any:
        """Remove stale match-offset query params and block fragments from a bounded hit read_url."""
        if not isinstance(url, str) or not url:
            return url
        without_frag = url.split('#', 1)[0]
        return without_frag.split('?', 1)[0]

    @staticmethod
    def _ranges_from_bounded_blocks(
        blocks: list[dict[str, Any]],
        *,
        max_len: int | None = None,
    ) -> list[dict[str, Any]]:
        """Recompute selection-compatible source_ranges intersected with displayed passage_text extent."""
        ranges: list[dict[str, Any]] = []
        budget = max_len
        for blk in blocks:
            if budget is not None and budget <= 0:
                break
            if not isinstance(blk, dict):
                continue
            blk_id = blk.get('id')
            text = blk.get('text')
            if not isinstance(blk_id, str) or not blk_id or not isinstance(text, str) or not text:
                continue
            raw_len = len(text[:-1] if text.endswith('…') else text)
            if raw_len <= 0:
                continue
            if ranges and budget is not None:
                # Account for the '\n\n' join separator between consecutive blocks in passage_text.
                if budget <= 2:
                    break
                budget -= 2
            if is_strict_int(blk.get('source_char_start')) and is_strict_int(blk.get('source_char_end')):
                start = int(blk['source_char_start'])
                end = int(blk['source_char_end'])
                avail = end - start
                if avail <= 0:
                    continue
                take = min(avail, budget) if budget is not None else avail
                if take <= 0:
                    break
                ranges.append({'block_id': blk_id, 'start': start, 'end': start + take})
                if budget is not None:
                    budget -= take
                continue
            take = min(raw_len, budget) if budget is not None else raw_len
            if take <= 0:
                break
            ranges.append({'block_id': blk_id, 'start': 0, 'end': take})
            if budget is not None:
                budget -= take
        return ranges

    @staticmethod
    def _clip_joined_blocks_prefix(
        text: str,
        ranges: list[dict[str, Any]],
        max_blocks: int,
        *,
        canonical_full: str | None = None,
    ) -> tuple[str, list[dict[str, Any]], bool, int]:
        """Clip a saved `'\\n\\n'`-joined quotation to at most ``max_blocks`` ranges without reading live DB text.

        Verifies range spans against ``canonical_full`` (or ``text``) and never expands a truncated preview.
        Fails closed (returns ``('', [], True, 0)``) if ranges and saved text cannot be reconciled.
        """
        if not isinstance(ranges, list) or not ranges:
            return ('', [], True, 0) if text else ('', [], False, 0)
        spans: list[int] = []
        for rng in ranges:
            if not isinstance(rng, dict):
                return '', [], True, 0
            blk_id = rng.get('block_id')
            start = rng.get('start')
            end = rng.get('end')
            if not isinstance(blk_id, str) or not blk_id or not is_strict_int(start) or not is_strict_int(end):
                return '', [], True, 0
            span = abs(end - start)
            if span <= 0:
                return '', [], True, 0
            spans.append(span)

        canonical_source = canonical_full if canonical_full is not None else text
        expected_total = sum(spans) + 2 * (len(spans) - 1)
        if len(canonical_source) != expected_total:
            return '', [], True, 0
        cursor = 0
        for idx, span in enumerate(spans):
            cursor += span
            if idx < len(spans) - 1:
                if canonical_source[cursor : cursor + 2] != '\n\n':
                    return '', [], True, 0
                cursor += 2

        if text == canonical_source:
            base = text
            lead_strip = 0
        else:
            base = text[:-1] if text.endswith('…') else text
            if canonical_source.startswith(base):
                lead_strip = 0
            else:
                lstripped = canonical_source.lstrip()
                if base and lstripped.startswith(base):
                    lead_strip = len(canonical_source) - len(lstripped)
                else:
                    return '', [], True, 0

        if max_blocks <= 0:
            return '', [], True, 0

        def _blocks_covered(prefix_len: int, cap_blocks: int) -> int:
            if prefix_len <= 0:
                return 0
            count = 0
            pos = 0
            for idx, span in enumerate(spans[:cap_blocks]):
                if pos >= prefix_len:
                    break
                count += 1
                pos += span + (2 if idx < cap_blocks - 1 else 0)
            return count

        if len(ranges) <= max_blocks:
            return text, copy.deepcopy(ranges), False, _blocks_covered(lead_strip + len(base), len(ranges))

        kept = copy.deepcopy(ranges[:max_blocks])
        prefix_len = sum(spans[:max_blocks]) + 2 * (max_blocks - 1)
        if lead_strip + len(base) <= prefix_len:
            # Already within the first max_blocks (e.g. a 500-char work-record preview): never expand.
            return text, kept, True, _blocks_covered(lead_strip + len(base), max_blocks)
        clipped_text = canonical_source[lead_strip:prefix_len]
        return clipped_text, kept, True, _blocks_covered(prefix_len, max_blocks)

    def _bound_selection_quotation_by_blocks(
        self,
        *,
        quotation: Any,
        selection_id: Any,
        expected_work_id: str,
        max_blocks: int,
        selections_by_id: dict[str, dict[str, Any]] | _LazySelectionCache | None = None,
    ) -> tuple[str | None, list[dict[str, Any]] | None, bool, int]:
        """Clip a saved selection quotation to ``max_blocks`` using only its canonical saved record."""
        if max_blocks <= 0:
            return '', [], True, 0
        if not isinstance(selection_id, str) or not selection_id.strip():
            if isinstance(quotation, str) and quotation:
                return '', [], True, 0
            return None, None, False, 0
        rec = _lookup_selection_record(self.lib, selection_id.strip(), selections_by_id=selections_by_id)
        if not isinstance(rec, dict) or rec.get('work_id') != expected_work_id:
            if isinstance(quotation, str) and quotation:
                return '', [], True, 0
            return None, None, False, 0
        canonical_ranges = rec.get('source_ranges')
        canonical_quote = rec.get('quotation')
        if not isinstance(canonical_ranges, list) or not isinstance(canonical_quote, str):
            if isinstance(quotation, str) and quotation:
                return '', [], True, 0
            return None, None, False, 0
        if not isinstance(quotation, str) or not quotation:
            if len(canonical_ranges) > max_blocks:
                return '', copy.deepcopy(canonical_ranges[:max_blocks]), True, 0
            return None, None, False, 0
        return self._clip_joined_blocks_prefix(
            quotation,
            canonical_ranges,
            max_blocks,
            canonical_full=canonical_quote,
        )

    _STATIC_CITATION_WARNINGS_EXACT: frozenset[str] = frozenset(
        {
            'No fixed page marker is available. This citation uses the indexed section heading; verify that heading in the source before submission.',
            'No reliable page or section locator is recorded. Extraction blocks and Word layout pages are not scholarly page numbers.',
            'Ignored an EPUB page marker that refers to an index or layout position rather than a printed page.',
            'Ignored a PDF page label that refers to a PDF page index or layout position rather than a printed page.',
            'A previously recorded page witness for this target does not match the current source file version and was not applied.',
            'A previously recorded page witness no longer matches the current edition metadata and was not applied.',
            'An active page witness exists on the root section only and was not stretched across subordinate sections in this unit; record a unit-level page witness if one edition covers the whole unit.',
            'This passage includes unlabelled text or an ignored layout marker alongside explicit EPUB page markers; printed page coverage is incomplete and requires verification before submission.',
            'Recorded page witnesses could not be loaded; verify page witness state before relying on this locator.',
            'Previewing a non-page locator while printed page evidence is available on this source; prefer printed pages when available.',
            'Locator rung 1 (printed page): uses verified printed page curation checked against this edition.',
            'Locator rung 1 (printed page): uses explicit source page markers from this copy, rather than extraction ordinals or reflowed screen positions.',
            'Locator rung 1 (printed page): uses a recorded same-edition page witness rather than source page markers in this copy; verify the witness identity, edition evidence, and check date before submission.',
            'Locator rung 1 (printed page, pending verification): uses unverified PDF printed page evidence rather than raw PDF page indices.',
            'Locator rung 1 (printed page, unverified): uses an unverified printed page candidate; verify against the source copy or a same-edition page witness.',
            'Locator rung 2 (standard reference): no printed page markers or page witness are available for this copy, so this citation uses an edition-independent standard reference.',
            'Locator rung 2 (standard reference, unverified): no printed page markers or page witness are available for this copy; verify this standard reference against the source text and numbering convention before submission.',
            'Locator rung 3 (chapter or section): neither a printed page (or page witness) nor a standard reference is available for this copy, so this citation falls back to chapter or section identification.',
            'Locator rung unavailable: no printed page, page witness, standard reference, or chapter/section heading is available. Extraction ordinals and reflowed screen positions are never used as citation locators.',
            'Printed page locator comes from PDF page labels and is pending verification against the source copy before submission.',
            'Printed page locator comes from detected printed folios and is pending verification against the source copy before submission.',
            'Printed page locator comes from PDF page labels and detected printed folios and is pending verification against the source copy before submission.',
            'PDF page labels and detected printed folios disagreed on at least one page in this span; verify the actual printed page.',
            'Printed page evidence covers only part of this span; verify complete printed page numbers against the PDF.',
            'No printed page label or folio was detected in this PDF; PDF page indices are not printed pages. This citation uses the indexed section heading; verify that heading in the source before submission.',
            'No printed page label, folio, or section locator is recorded for this PDF. Extraction blocks, Word layout pages, and PDF page indices are not scholarly page numbers.',
            'This passage spans both EPUB page markers and PDF blocks; printed page coverage is incomplete and requires verification against both sources before submission.',
            'This target is not verified as Scripture text only. Separate commentary, quotations, and translation notes before treating this as a citation of the complete passage.',
            'Scripture requires its biblical book, chapter, and verse; a page, heading, or extraction position is not sufficient.',
            'The passage exceeds the source-block inspection limit; verify complete reference coverage.',
            'Scripture is normally cited by biblical book, chapter, verse, and translation in text or notes, without a separate bibliography entry. Cite study notes and commentary separately. Course-specific instructions can override this convention.',
            'This passage contains separately credited material. Choose the Scripture, commentary, or other component you actually used; there is no single citation for all of it.',
            'This component still has an unresolved source type or credit; inspect the recorded evidence before citing it.',
            'The closing byline and contributor list verify this author. Confirm the structured name or intended bibliography name order before academic submission; no surname order was guessed.',
            'The contribution’s container has no verified author/editor credit.',
            'This draft cites the volume as a whole. Add structured section bibliography metadata to cite its chapter, poem, or entry under the actual contributor.',
            'Catalog authors retain their supplied name order. Verify structured names for bibliography inversion and shortened notes.',
            'Catalog editors retain their supplied name order. Verify structured names for bibliography inversion and shortened notes.',
            'Catalog translators retain their supplied name order. Verify structured names for bibliography inversion and shortened notes.',
            'The passage spans more than 2,000 source blocks; locator coverage is incomplete. Supply a verified pinpoint locator.',
            'Verify the listed candidate fields against this copy’s title/copyright pages and the cited passage. A copyright date alone may not identify the consulted edition.',
            'No structured bibliography correction is recorded for this work; catalog details are citation candidates, not certified bibliographic data.',
            'Plain text omits italics; use the HTML or Markdown variants to retain title formatting. Course-specific instructions can override Chicago 18.',
            'Scripture scope requires verification; this target includes other material or has not been confirmed as biblical text only.',
            'Scripture classification is provisional or disputed; verify the complete passage boundary.',
            'Bible translation requires verification; the biblical text is not a commentary contributor’s work.',
            'Passage contributor requires verification; the recorded credit is unknown, provisional, or disputed.',
            'Section contributor requires verification; the recorded credit is unknown, provisional, or disputed.',
            'Section contributor requires verification; the named people edit the volume.',
            'Repeated section has ambiguous identity; editorial corrections do not automatically transfer to changed source versions.',
            'Extraction has warnings; inspect source context.',
            'Text type is provisional or disputed; inspect the source before relying on it.',
            'A described portion still has unresolved text type or attribution; consult its source notes.',
            'This passage contains separately credited portions. Use its component citations for the portion quoted.',
            'The selected text crosses distinct citation scopes. Use the component citations; no single author or locator has been inferred for the combined text.',
            'This selected component still has unresolved source type or contributor credit.',
            'The reading unit’s complete boundaries require review; its source text remains available.',
            'This is a containing-volume citation. The complete unit has no independently verified contribution bibliography; a passage-specific credit does not establish it.',
            'Source components are unavailable; recheck their recorded boundaries.',
            'This saved excerpt retains its original source extent after the book structure was updated.',
            'Reading-unit boundaries require review; open this source excerpt for bounded context.',
            'Text in this cited passage was recognized on-device via OCR; verify exact wording against the original scanned PDF before quoting.',
            'One or more components in this passage contain low-confidence OCR text; verify exact wording against the original scanned PDF.',
            'A printed page folio on one or more components came from low-confidence OCR; verify the printed page against the original scanned PDF.',
            'One or more selected components contain low-confidence OCR text; verify exact wording against the original scanned PDF.',
            'A printed page folio on one or more selected components came from low-confidence OCR; verify the printed page against the original scanned PDF.',
        }
    )

    _STATIC_CITATION_WARNING_PATTERNS: tuple[re.Pattern[str], ...] = (
        re.compile(
            r'^This cited passage contains low-confidence OCR text'
            r'(?: \(lowest confidence (?:100|[1-9]?\d)%\))? from a scanned PDF; '
            r'verify the exact wording against the original scan before quoting or submitting\.$'
        ),
        re.compile(
            r'^A printed page folio on an affected page came from low-confidence OCR'
            r'(?: \(confidence (?:100|[1-9]?\d)%\))?; '
            r'verify the printed page number against the original scanned PDF\.$'
        ),
        re.compile(
            r'^This selection includes low-confidence OCR text'
            r'(?: \(lowest confidence (?:100|[1-9]?\d)%\))?; '
            r'verify exact wording against the original scanned PDF before quoting or citing\.$'
        ),
        re.compile(
            r'^A printed page folio on this selection came from low-confidence OCR'
            r'(?: \(confidence (?:100|[1-9]?\d)%\))?; '
            r'verify the printed page against the original scanned PDF\.$'
        ),
    )

    @classmethod
    def _is_static_citation_warning(cls, warning: str) -> bool:
        return warning in cls._STATIC_CITATION_WARNINGS_EXACT or any(
            pattern.fullmatch(warning) is not None
            for pattern in cls._STATIC_CITATION_WARNING_PATTERNS
        )

    @staticmethod
    def _extract_embedded_warning_notes(payload: dict[str, Any], *, strip: bool = False) -> tuple[set[str], bool]:
        """Collect (and optionally strip) producer-embedded ``_segment_warning_notes`` lists."""
        notes: set[str] = set()
        if not isinstance(payload, dict):
            return notes, False
        has_top = '_segment_warning_notes' in payload
        raw_top = payload.pop('_segment_warning_notes', None) if strip else payload.get('_segment_warning_notes')
        complete = has_top and isinstance(raw_top, list)
        if isinstance(raw_top, list):
            for item in raw_top:
                if isinstance(item, str) and item:
                    notes.add(item)
        components = payload.get('component_citations')
        if isinstance(components, list):
            for comp in components:
                if not isinstance(comp, dict):
                    continue
                has_comp = '_segment_warning_notes' in comp
                raw_comp = comp.pop('_segment_warning_notes', None) if strip else comp.get('_segment_warning_notes')
                if not (has_comp and isinstance(raw_comp, list)):
                    complete = False
                if isinstance(raw_comp, list):
                    for item in raw_comp:
                        if isinstance(item, str) and item:
                            notes.add(item)
        return notes, complete

    def _passage_segment_notes(self, passage_id: str | None) -> tuple[set[str], bool]:
        """Return ``(curated_segment_notes, provenance_verified)`` via strict physical-line JSON parsing.

        Never uses lossy ``storage.jsonl()``, never caches failed/missing reads, and treats
        ``FileNotFoundError`` as unverified so callers fail closed on unclassified warnings if
        ``curation.jsonl`` disappeared after a citation was produced.
        """
        curation_path = self.lib.state / 'curation.jsonl'
        try:
            st = curation_path.stat()
            cache_key: tuple[int, int] = (st.st_mtime_ns, st.st_size)
        except OSError:
            return set(), False

        if self._segment_notes_by_passage is None or self._segment_notes_cache_key != cache_key:
            try:
                raw = read_strict_text(curation_path, 'Curation log')
            except (OSError, ValueError, PolicyConfigurationError):
                return set(), False
            if raw is None:
                return set(), False
            events: list[dict[str, Any]] = []
            for raw_line in raw.split('\n'):
                line = raw_line[:-1] if raw_line.endswith('\r') else raw_line
                if not line.strip():
                    continue
                try:
                    parsed = json.loads(line, parse_constant=reject_json_constant)
                    validate_json_depth(parsed, 'Curation log')
                except (ValueError, RecursionError):
                    return set(), False
                if not isinstance(parsed, dict):
                    return set(), False
                events.append(parsed)
            notes_map: dict[str, set[str]] = {}
            try:
                from .intake_curation import active_curation

                for event in active_curation(events):
                    if not isinstance(event, dict):
                        continue
                    tid = event.get('target_id')
                    if not isinstance(tid, str) or not tid:
                        continue
                    field = event.get('field')
                    val = event.get('value')
                    if field == 'segments' and isinstance(val, list):
                        for seg in val:
                            if isinstance(seg, dict):
                                note = seg.get('notes')
                                if isinstance(note, str) and note:
                                    notes_map.setdefault(tid, set()).add(note)
            except (OSError, ValueError):
                return set(), False
            self._segment_notes_by_passage = notes_map
            self._segment_notes_cache_key = cache_key

        if isinstance(passage_id, str) and passage_id:
            return set(self._segment_notes_by_passage.get(passage_id, ())), True
        return set(), True

    def _resolve_hit_source_ranges(self, hit: dict[str, Any], work_id: str) -> list[dict[str, Any]] | None:
        """Return validated hit ``source_ranges``, falling back to direct DB passage blocks when omitted."""
        raw_ranges = hit.get('source_ranges')
        if isinstance(raw_ranges, list) and raw_ranges:
            all_valid = all(
                isinstance(r, dict)
                and isinstance(r.get('block_id'), str)
                and bool(r['block_id'])
                and is_strict_int(r.get('start'))
                and is_strict_int(r.get('end'))
                and abs(r['end'] - r['start']) > 0
                for r in raw_ranges
            )
            if all_valid:
                return raw_ranges

        passage_id = hit.get('id')
        if not isinstance(passage_id, str) or not passage_id.strip():
            return None
        try:
            from .exact_index import resolve_work_db
            from .unit_reading import _passage_ranges

            with self.lib._db() as db:
                target_db = resolve_work_db(db, work_id) if work_id else db
                if target_db is None:
                    return None
                p = target_db.execute(
                    'SELECT * FROM passages WHERE id=? AND work_id=?',
                    (passage_id.strip(), work_id),
                ).fetchone()
                if p is None:
                    return None
                raw_start = hit.get('excerpt_start')
                raw_offset = hit.get('read_offset')
                start = (
                    int(raw_start)
                    if is_strict_int(raw_start)
                    else (int(raw_offset) if is_strict_int(raw_offset) else 0)
                )
                raw_end = hit.get('excerpt_end')
                end = int(raw_end) if is_strict_int(raw_end) else min(len(p['text']), start + 700)
                if not (0 <= start < end <= len(p['text'])):
                    return None
                ranges = _passage_ranges(target_db, p, start, end)
                return ranges if ranges else None
        except (ValueError, sqlite3.Error, OSError):
            return None

    @staticmethod
    def _block_span_union_size(a: tuple[int, int], b: tuple[int, int]) -> int:
        overlap = max(0, min(a[1], b[1]) - max(a[0], b[0]))
        return (a[1] - a[0]) + (b[1] - b[0]) - overlap

    @classmethod
    def _worst_block_span_union(
        cls,
        event_spans: list[tuple[int, int]],
        wr_spans: list[tuple[int, int]],
        limit: int,
    ) -> int | None:
        """Compute worst-case pairwise union size over sorted spans, returning ``None`` on early exit > ``limit``."""
        if not event_spans or not wr_spans:
            return 0
        wr_by_lo = sorted(wr_spans, key=lambda s: (s[0], s[1]))
        wr_by_hi = sorted(wr_spans, key=lambda s: (s[1], s[0]))
        wr_los = [s[0] for s in wr_by_lo]
        wr_his = [s[1] for s in wr_by_hi]

        prefix_max_by_hi: list[int] = []
        running = 0
        for lo, hi in wr_by_hi:
            span_len = hi - lo
            if span_len > running:
                running = span_len
            prefix_max_by_hi.append(running)

        suffix_max_by_lo: list[int] = [0] * len(wr_by_lo)
        running = 0
        for idx in range(len(wr_by_lo) - 1, -1, -1):
            lo, hi = wr_by_lo[idx]
            span_len = hi - lo
            if span_len > running:
                running = span_len
            suffix_max_by_lo[idx] = running

        best = 0
        for a in event_spans:
            alo, ahi = a
            a_len = ahi - alo
            if a_len > limit:
                return None
            left_idx = bisect.bisect_right(wr_his, alo) - 1
            if left_idx >= 0:
                cand = a_len + prefix_max_by_hi[left_idx]
                if cand > limit:
                    return None
                if cand > best:
                    best = cand
            right_idx = bisect.bisect_left(wr_los, ahi)
            if right_idx < len(wr_by_lo):
                cand = a_len + suffix_max_by_lo[right_idx]
                if cand > limit:
                    return None
                if cand > best:
                    best = cand
            ov_start = bisect.bisect_left(wr_los, max(0, alo - limit + 1))
            ov_end = right_idx
            for b in wr_by_lo[ov_start:ov_end]:
                if b[1] <= alo:
                    continue
                cand = cls._block_span_union_size(a, b)
                if cand > limit:
                    return None
                if cand > best:
                    best = cand
        return best

    def _verify_non_selection_quotation_blocks(
        self,
        *,
        quotation: Any,
        work_id: str,
        passage_id: Any,
        unit_id: Any,
        max_blocks: int,
    ) -> tuple[str, bool, list[tuple[int, int]]]:
        """Verify non-selection quotation block extent against indexed (or historical) target blocks.

        Returns ``(quotation_or_empty, was_clipped, candidate_block_spans)`` using O(log B)
        interval binary search with immediate early exit once any match exceeds ``max_blocks``.
        """
        if not isinstance(quotation, str) or not quotation:
            return '', False, []
        if max_blocks <= 0:
            return '', True, []
        block_texts: list[str] = []
        try:
            from . import block_records, passage_history
            from .exact_index import resolve_work_db

            with self.lib._db() as db:
                if isinstance(passage_id, str) and passage_id.strip():
                    cleaned_pid = passage_id.strip()
                    target_db = resolve_work_db(db, work_id) if work_id else db
                    if target_db is not None:
                        p = target_db.execute(
                            'SELECT * FROM passages WHERE id=? AND work_id=?',
                            (cleaned_pid, work_id),
                        ).fetchone()
                        if p is not None:
                            for b in block_records.iter_block_text_views_in_range(
                                target_db, p['work_id'], p['first_ordinal'], p['last_ordinal']
                            ):
                                if b.text.strip() and b.kind != 'pagebreak':
                                    block_texts.append(b.text)
                        else:
                            # Recoverable historical passage after resegmentation (verified against source bytes).
                            hist = passage_history.resolve(
                                self.lib,
                                cleaned_pid,
                                db=target_db,
                                verify_bytes=True,
                            )
                            if (
                                isinstance(hist, dict)
                                and isinstance(hist.get('passage'), dict)
                                and hist['passage'].get('work_id') == work_id
                            ):
                                for b in hist.get('blocks') or []:
                                    if (
                                        isinstance(b, dict)
                                        and b.get('kind') != 'pagebreak'
                                        and str(b.get('text') or '').strip()
                                    ):
                                        block_texts.append(str(b['text']))
                elif isinstance(unit_id, str) and unit_id.strip():
                    row = db.execute(
                        'SELECT work_id FROM reading_units WHERE id=?',
                        (unit_id.strip(),),
                    ).fetchone()
                    if row is not None and str(row['work_id']) == work_id:
                        for b in block_records.blocks_for_unit(db, unit_id.strip()):
                            if (
                                not b.get('is_boilerplate')
                                and b.get('kind') != 'pagebreak'
                                and str(b.get('text') or '').strip()
                            ):
                                block_texts.append(str(b['text']))
        except (ValueError, sqlite3.Error, OSError):
            return '', True, []

        if not block_texts:
            return '', True, []

        needle = quotation[:-1] if quotation.endswith('…') else quotation
        if not needle:
            return '', True, []

        starts: list[int] = []
        ends: list[int] = []
        pos = 0
        for idx, text in enumerate(block_texts):
            starts.append(pos)
            end = pos + len(text)
            ends.append(end)
            pos = end + (2 if idx < len(block_texts) - 1 else 0)
        joined = '\n\n'.join(block_texts)

        candidate_spans: list[tuple[int, int]] = []
        seen_spans: set[tuple[int, int]] = set()
        search_from = 0
        while True:
            hit_pos = joined.find(needle, search_from)
            if hit_pos == -1:
                break
            hit_end = hit_pos + len(needle)
            lo = bisect.bisect_right(ends, hit_pos)
            hi = bisect.bisect_left(starts, hit_end)
            covered = hi - lo
            if covered <= 0 or covered > max_blocks:
                return '', True, []
            span = (lo, hi)
            if span not in seen_spans:
                seen_spans.add(span)
                candidate_spans.append(span)
            search_from = hit_pos + 1

        if not candidate_spans:
            return '', True, []
        return quotation, False, candidate_spans

    @staticmethod
    def _bound_notes_and_segments(container: dict[str, Any], remaining: int | None) -> int:
        """Bound ``notes`` and ``segments[*].notes`` inside a passage/hit payload within ``remaining`` chars."""
        if remaining is None or not isinstance(container, dict):
            return 0
        used_total = 0
        rem = max(0, remaining)
        if isinstance(container.get('notes'), str):
            _, used = _clip_text_fields_in_budget(container, ('notes',), rem)
            used_total += used
            rem = max(0, rem - used)
        segments = container.get('segments')
        if isinstance(segments, list):
            for seg in segments:
                if isinstance(seg, dict) and isinstance(seg.get('notes'), str):
                    _, used = _clip_text_fields_in_budget(seg, ('notes',), rem)
                    used_total += used
                    rem = max(0, rem - used)
        return used_total

    @staticmethod
    def _bound_curation_event_prose(event: dict[str, Any], remaining: int) -> int:
        """Bound evidence/notes/locator.evidence inside a curation event and its field_events."""
        if not isinstance(event, dict):
            return 0
        used_total = 0
        rem = max(0, remaining)
        for key in ('evidence', 'notes'):
            if isinstance(event.get(key), str):
                _, used = _clip_text_fields_in_budget(event, (key,), rem)
                used_total += used
                rem = max(0, rem - used)
        val = event.get('value')
        if event.get('field') == 'notes' and isinstance(val, str):
            _, used = _clip_text_fields_in_budget(event, ('value',), rem)
            used_total += used
            rem = max(0, rem - used)
        elif isinstance(val, dict):
            val_copy = dict(val)
            changed = False
            if isinstance(val_copy.get('evidence'), str):
                _, used = _clip_text_fields_in_budget(val_copy, ('evidence',), rem)
                used_total += used
                rem = max(0, rem - used)
                changed = True
            if isinstance(val_copy.get('notes'), str):
                _, used = _clip_text_fields_in_budget(val_copy, ('notes',), rem)
                used_total += used
                rem = max(0, rem - used)
                changed = True
            if isinstance(val_copy.get('locator'), dict):
                val_copy['locator'] = dict(val_copy['locator'])
                if isinstance(val_copy['locator'].get('evidence'), str):
                    _, used = _clip_text_fields_in_budget(val_copy['locator'], ('evidence',), rem)
                    used_total += used
                    rem = max(0, rem - used)
                    changed = True
            if changed:
                event['value'] = val_copy
        field_events = event.get('field_events')
        if isinstance(field_events, dict):
            new_fe: dict[str, Any] = {}
            for fk, fv in field_events.items():
                if isinstance(fv, dict):
                    sub = dict(fv)
                    sub.pop('field_events', None)
                    used_sub = AgentCheckpoint._bound_curation_event_prose(sub, rem)
                    used_total += used_sub
                    rem = max(0, rem - used_sub)
                    new_fe[fk] = sub
                else:
                    new_fe[fk] = fv
            event['field_events'] = new_fe
        return used_total

    @staticmethod
    def _bound_section_metadata(section: dict[str, Any], remaining: int | None) -> int:
        """Bound prose evidence fields inside a section metadata dict within ``remaining`` chars."""
        if remaining is None or not isinstance(section, dict):
            return 0
        used_total = 0
        rem = max(0, remaining)
        for field in ('attribution_evidence', 'bibliography_authors_evidence'):
            if isinstance(section.get(field), str):
                _, used = _clip_text_fields_in_budget(section, (field,), rem)
                used_total += used
                rem = max(0, rem - used)
        for bib_key in ('bibliography', 'source_bibliography'):
            bib = section.get(bib_key)
            if isinstance(bib, dict):
                bib_copy = dict(bib)
                changed = False
                for text_key in ('evidence', 'notes'):
                    if isinstance(bib_copy.get(text_key), str):
                        _, used = _clip_text_fields_in_budget(bib_copy, (text_key,), rem)
                        used_total += used
                        rem = max(0, rem - used)
                        changed = True
                if isinstance(bib_copy.get('locator'), dict):
                    bib_copy['locator'] = dict(bib_copy['locator'])
                    if isinstance(bib_copy['locator'].get('evidence'), str):
                        _, used = _clip_text_fields_in_budget(bib_copy['locator'], ('evidence',), rem)
                        used_total += used
                        rem = max(0, rem - used)
                        changed = True
                if changed:
                    section[bib_key] = bib_copy
        sc = section.get('scripture_credit')
        if isinstance(sc, dict) and isinstance(sc.get('event'), dict):
            sc_copy = dict(sc)
            ev_copy = copy.deepcopy(sc['event'])
            used_sc = AgentCheckpoint._bound_curation_event_prose(ev_copy, rem)
            used_total += used_sc
            rem = max(0, rem - used_sc)
            sc_copy['event'] = ev_copy
            section['scripture_credit'] = sc_copy
        return used_total

    def _apply_read_pointer_mode(
        self,
        raw: dict[str, Any],
        source_policy: SourcePolicyDecision,
        *,
        max_chars_override: int | None = None,
        max_blocks_override: int | None = None,
    ) -> dict[str, Any]:
        result = copy.deepcopy(raw)
        pending_targets: list[dict[str, Any]] = []
        passage_raw = result.get('passage') if isinstance(result.get('passage'), dict) else {}
        section_raw = result.get('section') if isinstance(result.get('section'), dict) else {}
        work_raw = result.get('work') if isinstance(result.get('work'), dict) else {}
        passage_id = str(passage_raw.get('id') or '').strip()
        section_id = str(passage_raw.get('section_id') or section_raw.get('id') or '').strip() or None
        raw_blocks = list(result.get('blocks') or [])
        first_block_id = next(
            (
                str(b['id'])
                for b in raw_blocks
                if isinstance(b, dict)
                and isinstance(b.get('id'), str)
                and b['id']
                and b.get('kind') != 'pagebreak'
                and not b.get('is_boilerplate')
            ),
            None,
        )
        raw_heading = passage_raw.get('heading') or section_raw.get('title') or ''

        if source_policy.pointer_only:
            pointer = self._mint_pointer(
                scope='passage' if passage_id else 'work',
                target_id=passage_id or source_policy.work_id,
                work_id=source_policy.work_id,
                decision=source_policy,
                heading=raw_heading,
                work_dict=work_raw or None,
                fallback_title=str(passage_raw.get('title') or work_raw.get('title') or ''),
                fallback_creator=str(work_raw.get('author') or passage_raw.get('attribution') or ''),
                fallback_edition=passage_raw.get('edition'),
                passage_id=passage_id or None,
                section_id=section_id,
                block_id=first_block_id,
                pending_targets=pending_targets,
            )
            body_index = self._work_body_index(source_policy.work_id)
            safe_sec_title, sec_withheld = sanitize_pointer_heading(
                section_raw.get('title'),
                body_index=body_index,
                require_body_index=True,
            )
            safe_passage_attr = sanitize_pointer_attribution(passage_raw.get('attribution'), body_index=body_index)
            safe_sec_attr = sanitize_pointer_attribution(section_raw.get('attribution'), body_index=body_index)
            clean_work = (
                self._sanitize_work_for_pointer_mode(work_raw, source_policy, pending_targets=pending_targets)
                if work_raw
                else {
                    'id': source_policy.work_id,
                    'title': pointer['source']['title'],
                    'author': '; '.join(pointer['source'].get('authors') or []),
                    'authors': list(pointer['source'].get('authors') or []),
                    'editors': list(pointer['source'].get('editors') or []),
                    'translators': list(pointer['source'].get('translators') or []),
                    'contributors': list(pointer['source'].get('contributors') or []),
                    'pointer_only': True,
                    'handle': pointer['handle'],
                }
            )
            self._flush_pointer_targets(pending_targets)
            warnings = self._filter_static_warnings(result.get('warnings'))
            if source_policy.bound_reason and source_policy.bound_reason not in warnings:
                warnings.append(source_policy.bound_reason)
            clean_passage: dict[str, Any] = {
                'id': passage_id,
                'work_id': source_policy.work_id,
                'section_id': section_id,
                'title': pointer['source']['title'],
                'edition': pointer['source'].get('edition'),
                'attribution': safe_passage_attr,
                'heading': pointer['heading'],
                'heading_withheld': pointer['heading_withheld'],
                'locator': pointer['locator'],
                'text': '',
                'limitations': self._filter_static_warnings(passage_raw.get('limitations')),
                'text_type': passage_raw.get('text_type', 'unknown'),
                'text_types': list(passage_raw.get('text_types') or [passage_raw.get('text_type', 'unknown')]),
                'text_type_status': passage_raw.get('text_type_status', 'unknown'),
                'pointer_only': True,
                'handle': pointer['handle'],
                'passage_pointer': pointer,
                'source_permission': source_policy.source_permission,
            }
            return {
                'dispatch_mode': DISPATCH_MODE_IN_APP_POINTER,
                'pointer_only': True,
                'handle': pointer['handle'],
                'passage_pointer': pointer,
                'passage': clean_passage,
                'blocks': [],
                'work': clean_work,
                'section': {
                    'id': section_id,
                    'title': safe_sec_title,
                    'heading_withheld': sec_withheld,
                    'attribution': safe_sec_attr,
                },
                'previous': None,
                'next': None,
                'context_limit': 0,
                'truncated': True,
                'warnings': warnings,
                'offset': 0,
                'next_offset': None,
                'previous_offset': None,
                'passage_chars': 0,
                'max_chars': 0,
                'bounded': True,
                'bound_reason': source_policy.bound_reason,
                'bound_scope': source_policy.bound_scope,
                'source_permission': source_policy.source_permission,
                'max_excerpt_chars': 0,
                'max_excerpt_blocks': 0,
            }

        # External AI allowed in in_app_pointer mode: bounded by documented in-app size limits (narrowable by project policy).
        eff_max_chars = source_policy.max_excerpt_chars
        if max_chars_override is not None and is_strict_int(max_chars_override) and max_chars_override >= 1:
            eff_max_chars = min(eff_max_chars, max_chars_override) if eff_max_chars is not None else max_chars_override
        eff_max_blocks = source_policy.max_excerpt_blocks
        if max_blocks_override is not None and is_strict_int(max_blocks_override) and max_blocks_override >= 1:
            eff_max_blocks = min(eff_max_blocks, max_blocks_override) if eff_max_blocks is not None else max_blocks_override

        has_selected_marker = any(isinstance(b, dict) and 'selected' in b for b in raw_blocks)
        if has_selected_marker:
            selected_indices = [
                idx for idx, b in enumerate(raw_blocks) if isinstance(b, dict) and b.get('selected') is True
            ]
            selected_blocks = [raw_blocks[idx] for idx in selected_indices]
            bounded_selected, selected_truncated, selected_used_chars = self._bound_blocks(
                selected_blocks,
                max_chars=eff_max_chars,
                max_blocks=eff_max_blocks,
            )
            if source_policy.navigation_restricted or selected_truncated or not selected_indices:
                bounded_blocks = bounded_selected
                blocks_truncated = selected_truncated
                blocks_used_chars = selected_used_chars
            else:
                first_sel = selected_indices[0]
                last_sel = selected_indices[-1]
                before_blocks = [b for b in raw_blocks[:first_sel] if isinstance(b, dict)]
                after_blocks = [b for b in raw_blocks[last_sel + 1 :] if isinstance(b, dict)]
                rem_ctx_chars = (
                    max(0, eff_max_chars - selected_used_chars) if eff_max_chars is not None else None
                )
                rem_ctx_blocks = (
                    max(0, eff_max_blocks - len(bounded_selected)) if eff_max_blocks is not None else None
                )
                kept_before: list[dict[str, Any]] = []
                kept_after: list[dict[str, Any]] = []
                ctx_used_chars = 0
                if before_blocks and (rem_ctx_blocks is None or rem_ctx_blocks > 0) and (rem_ctx_chars is None or rem_ctx_chars > 0):
                    # Keep the closest preceding context blocks first, then restore reading order.
                    rev_before, _, used_b = self._bound_blocks(
                        list(reversed(before_blocks)),
                        max_chars=rem_ctx_chars,
                        max_blocks=rem_ctx_blocks,
                    )
                    kept_before = list(reversed(rev_before))
                    ctx_used_chars += used_b
                    if rem_ctx_chars is not None:
                        rem_ctx_chars = max(0, rem_ctx_chars - used_b)
                    if rem_ctx_blocks is not None:
                        rem_ctx_blocks = max(0, rem_ctx_blocks - len(kept_before))
                if after_blocks and (rem_ctx_blocks is None or rem_ctx_blocks > 0) and (rem_ctx_chars is None or rem_ctx_chars > 0):
                    kept_after, _, used_a = self._bound_blocks(
                        after_blocks,
                        max_chars=rem_ctx_chars,
                        max_blocks=rem_ctx_blocks,
                    )
                    ctx_used_chars += used_a
                bounded_blocks = [*kept_before, *bounded_selected, *kept_after]
                blocks_truncated = selected_truncated
                blocks_used_chars = selected_used_chars + ctx_used_chars
            selected_joined = '\n\n'.join(
                str(b.get('text') or '') for b in bounded_selected if str(b.get('text') or '')
            )
            passage_source_text = (
                selected_joined
                if selected_blocks
                else str(passage_raw.get('text') or '')
            )
        else:
            bounded_blocks, blocks_truncated, blocks_used_chars = self._bound_blocks(
                raw_blocks,
                max_chars=eff_max_chars,
                max_blocks=eff_max_blocks,
            )
            joined_text = '\n\n'.join(str(b.get('text') or '') for b in bounded_blocks if str(b.get('text') or ''))
            passage_source_text = joined_text if raw_blocks else str(passage_raw.get('text') or '')

        passage = dict(passage_raw)
        raw_passage_text = str(passage.get('text') or '')
        if eff_max_chars is not None:
            bounded_text, text_clipped = truncate_excerpt(passage_source_text, eff_max_chars)
        else:
            bounded_text, text_clipped = passage_source_text, False
        passage['text'] = bounded_text
        self._strip_in_app_private_paths(passage)

        rem_after_body = (
            max(0, eff_max_chars - max(len(bounded_text), blocks_used_chars))
            if eff_max_chars is not None
            else None
        )
        if rem_after_body is not None:
            used_p_notes = self._bound_notes_and_segments(passage, rem_after_body)
            rem_after_body = max(0, rem_after_body - used_p_notes)
            if isinstance(result.get('segments'), list):
                used_top_segs = self._bound_notes_and_segments({'segments': result['segments']}, rem_after_body)
                rem_after_body = max(0, rem_after_body - used_top_segs)
            if isinstance(result.get('section'), dict):
                used_sec = self._bound_section_metadata(result['section'], rem_after_body)
                rem_after_body = max(0, rem_after_body - used_sec)

        if isinstance(result.get('work'), dict):
            result['work'] = self._sanitize_work_for_pointer_mode(
                result['work'],
                source_policy,
                pending_targets=pending_targets,
                remaining_chars=rem_after_body,
            )

        pointer = self._mint_pointer(
            scope='passage' if passage_id else 'work',
            target_id=passage_id or source_policy.work_id,
            work_id=source_policy.work_id,
            decision=source_policy,
            heading=raw_heading,
            work_dict=work_raw or None,
            fallback_title=str(passage_raw.get('title') or work_raw.get('title') or ''),
            fallback_creator=str(work_raw.get('author') or passage_raw.get('attribution') or ''),
            fallback_edition=passage_raw.get('edition'),
            passage_id=passage_id or None,
            section_id=section_id,
            block_id=first_block_id,
            pending_targets=pending_targets,
        )
        self._flush_pointer_targets(pending_targets)

        passage_chars = int(result.get('passage_chars') or len(raw_passage_text))
        offset_val = int(result.get('offset') or 0)
        pre_ellipsis_len = len(bounded_text[:-1] if bounded_text.endswith('…') else bounded_text)
        leading_nl = len(raw_passage_text) - len(raw_passage_text.lstrip('\n')) if raw_passage_text else 0
        advance = leading_nl + pre_ellipsis_len
        if (
            not text_clipped
            and not bounded_text.endswith('…')
            and advance < len(raw_passage_text)
        ):
            tail = raw_passage_text[advance:]
            sep_nl = len(tail) - len(tail.lstrip('\n'))
            if sep_nl > 0:
                advance += sep_nl
        was_truncated = (
            bool(result.get('truncated'))
            or blocks_truncated
            or text_clipped
            or (offset_val + advance) < passage_chars
        )
        result['dispatch_mode'] = DISPATCH_MODE_IN_APP_POINTER
        result['pointer_only'] = False
        result['handle'] = pointer['handle']
        result['passage_pointer'] = pointer
        result['passage'] = passage
        result['blocks'] = bounded_blocks
        self._strip_in_app_private_paths(result)
        if 'ocr' in result:
            from .pdf_ocr import summarize_blocks_ocr

            bounded_ocr = summarize_blocks_ocr(bounded_blocks)
            if bounded_ocr is not None:
                result['ocr'] = bounded_ocr
            else:
                result.pop('ocr', None)
        result['truncated'] = was_truncated
        if source_policy.navigation_restricted:
            result['previous'] = None
            result['next'] = None
            result['context_limit'] = 0
            result['offset'] = 0
            result['next_offset'] = None
            result['previous_offset'] = None
            warnings = [
                str(w)
                for w in (result.get('warnings') or [])
                if not str(w).startswith(_LOCAL_ONLY_CONTINUATION_WARNING_PREFIXES)
            ]
        else:
            warnings = [str(w) for w in (result.get('warnings') or [])]
            if blocks_truncated or text_clipped:
                result['next_offset'] = (
                    offset_val + advance
                    if (advance > 0 and (offset_val + advance) < passage_chars)
                    else None
                )
            elif not was_truncated:
                result['next_offset'] = None
        if source_policy.bound_reason and source_policy.bound_reason not in warnings:
            warnings.append(source_policy.bound_reason)
        result['warnings'] = warnings
        if eff_max_chars is not None:
            existing_max = result.get('max_chars')
            result['max_chars'] = (
                min(existing_max, eff_max_chars)
                if is_strict_int(existing_max)
                else eff_max_chars
            )
        result['bounded'] = True
        result['bound_reason'] = source_policy.bound_reason
        result['bound_scope'] = source_policy.bound_scope
        result['source_permission'] = source_policy.source_permission
        result['max_excerpt_chars'] = eff_max_chars
        result['max_excerpt_blocks'] = eff_max_blocks
        return result

    def apply_read_bounds(
        self,
        raw: dict[str, Any],
        source_policy: SourcePolicyDecision,
        *,
        max_chars_override: int | None = None,
        max_blocks_override: int | None = None,
    ) -> dict[str, Any]:
        """Apply bounded-excerpt or in-app pointer-only enforcement to a `Library.read` payload."""
        if self.is_pointer_mode:
            return self._apply_read_pointer_mode(
                raw,
                source_policy,
                max_chars_override=max_chars_override,
                max_blocks_override=max_blocks_override,
            )
        result = copy.deepcopy(raw)
        if not source_policy.excerpt_bounded:
            result['bounded'] = False
            result['bound_reason'] = None
            result['bound_scope'] = 'none'
            result['source_permission'] = source_policy.source_permission
            return result

        eff_max_chars = source_policy.max_excerpt_chars
        if max_chars_override is not None:
            if eff_max_chars is not None:
                eff_max_chars = min(eff_max_chars, max_chars_override)
            elif max_chars_override < MIN_HIT_CHARS:
                eff_max_chars = max_chars_override

        eff_max_blocks = source_policy.max_excerpt_blocks
        if max_blocks_override is not None:
            eff_max_blocks = (
                min(eff_max_blocks, max_blocks_override)
                if eff_max_blocks is not None
                else max_blocks_override
            )

        raw_blocks = list(result.get('blocks') or [])
        if any(isinstance(b, dict) and 'selected' in b for b in raw_blocks):
            blocks = [b for b in raw_blocks if isinstance(b, dict) and b.get('selected') is True]
        else:
            blocks = raw_blocks
        bounded_blocks, blocks_truncated, blocks_used_chars = self._bound_blocks(
            blocks,
            max_chars=eff_max_chars,
            max_blocks=eff_max_blocks,
        )
        passage = dict(result.get('passage') or {})
        raw_passage_text = str(passage.get('text') or '')
        joined_text = '\n\n'.join(str(b.get('text') or '') for b in bounded_blocks if str(b.get('text') or ''))
        # Never fall back to full `raw_passage_text` when blocks were present (e.g. leading textless image).
        source_text = joined_text if raw_blocks else raw_passage_text
        if eff_max_chars is not None:
            bounded_text, text_clipped = truncate_excerpt(source_text, eff_max_chars)
        else:
            bounded_text = source_text
            text_clipped = False
        passage['text'] = bounded_text

        rem_after_body = (
            max(0, eff_max_chars - max(len(bounded_text), blocks_used_chars))
            if eff_max_chars is not None
            else None
        )
        if rem_after_body is not None:
            used_p_notes = self._bound_notes_and_segments(passage, rem_after_body)
            rem_after_body = max(0, rem_after_body - used_p_notes)
            if isinstance(result.get('segments'), list):
                used_top_segs = self._bound_notes_and_segments({'segments': result['segments']}, rem_after_body)
                rem_after_body = max(0, rem_after_body - used_top_segs)
            if isinstance(result.get('section'), dict):
                used_sec = self._bound_section_metadata(result['section'], rem_after_body)
                rem_after_body = max(0, rem_after_body - used_sec)

        if isinstance(result.get('work'), dict):
            result['work'] = self.apply_book_structure_bounds(
                result['work'],
                source_policy=source_policy,
                remaining_chars=rem_after_body,
            )

        passage_chars = int(result.get('passage_chars') or len(raw_passage_text))
        was_truncated = (
            bool(result.get('truncated'))
            or blocks_truncated
            or text_clipped
            or len(bounded_text) < passage_chars
        )

        warnings = [
            str(w)
            for w in (result.get('warnings') or [])
            if not str(w).startswith(_LOCAL_ONLY_CONTINUATION_WARNING_PREFIXES)
        ]
        if source_policy.bound_reason and source_policy.bound_reason not in warnings:
            warnings.append(source_policy.bound_reason)

        result['passage'] = passage
        result['blocks'] = bounded_blocks
        if 'ocr' in result:
            from .pdf_ocr import summarize_blocks_ocr

            bounded_ocr = summarize_blocks_ocr(bounded_blocks)
            if bounded_ocr is not None:
                result['ocr'] = bounded_ocr
            else:
                result.pop('ocr', None)
        result['previous'] = None
        result['next'] = None
        result['context_limit'] = 0
        result['truncated'] = was_truncated
        result['warnings'] = warnings
        result['offset'] = 0
        result['next_offset'] = None
        result['previous_offset'] = None
        if eff_max_chars is not None:
            existing_max = result.get('max_chars')
            result['max_chars'] = (
                min(existing_max, eff_max_chars)
                if is_strict_int(existing_max)
                else eff_max_chars
            )
        result['bounded'] = True
        result['bound_reason'] = source_policy.bound_reason
        result['bound_scope'] = source_policy.bound_scope
        result['source_permission'] = source_policy.source_permission
        result['max_excerpt_chars'] = source_policy.max_excerpt_chars
        result['max_excerpt_blocks'] = source_policy.max_excerpt_blocks
        return result

    def _apply_contents_pointer_mode(
        self,
        raw: dict[str, Any],
        source_policy: SourcePolicyDecision,
    ) -> dict[str, Any]:
        result = copy.deepcopy(raw)
        pending_targets: list[dict[str, Any]] = []
        work_raw = result.get('work') if isinstance(result.get('work'), dict) else {}
        work_id = source_policy.work_id
        body_index = self._work_body_index(work_id) if source_policy.pointer_only else None

        def _sanitize_node(node: Any) -> dict[str, Any] | None:
            if not isinstance(node, dict):
                return None
            node_id = str(node.get('id') or '').strip()
            unit_id = str(node.get('unit_id') or '').strip() or None
            section_id = str(node.get('section_id') or '').strip() or None
            raw_title = node.get('title')
            if source_policy.pointer_only:
                safe_title, title_withheld = sanitize_pointer_heading(
                    raw_title,
                    body_index=body_index,
                    require_body_index=True,
                )
            else:
                safe_title, title_withheld = str(raw_title or '').strip()[:240], False
            clean_children: list[dict[str, Any]] = []
            for child in node.get('children') or []:
                cleaned_child = _sanitize_node(child)
                if cleaned_child is not None:
                    clean_children.append(cleaned_child)
            clean_node: dict[str, Any] = {
                'id': node_id,
                'title': safe_title,
                'heading_withheld': title_withheld,
                'parent_id': node.get('parent_id'),
                'depth': node.get('depth'),
                'ordinal': node.get('ordinal'),
                'unit_id': unit_id,
                'has_content': bool(node.get('has_content', bool(unit_id))),
                'continued': bool(node.get('continued', False)),
                'children': clean_children,
                'pointer_only': source_policy.pointer_only,
            }
            if unit_id:
                node_ptr = self._mint_pointer(
                    scope='unit',
                    target_id=unit_id,
                    work_id=work_id,
                    decision=source_policy,
                    heading=raw_title,
                    work_dict=work_raw or None,
                    unit_id=unit_id,
                    section_id=section_id,
                    pending_targets=pending_targets,
                )
                clean_node['handle'] = node_ptr['handle']
                clean_node['passage_pointer'] = node_ptr
            elif section_id:
                node_ptr = self._mint_pointer(
                    scope='section',
                    target_id=section_id,
                    work_id=work_id,
                    decision=source_policy,
                    heading=raw_title,
                    work_dict=work_raw or None,
                    section_id=section_id,
                    pending_targets=pending_targets,
                )
                clean_node['handle'] = node_ptr['handle']
                clean_node['passage_pointer'] = node_ptr
            return clean_node

        clean_nodes = [
            cn
            for cn in (_sanitize_node(n) for n in (result.get('nodes') or []))
            if cn is not None
        ]
        clean_work = (
            self._sanitize_work_for_pointer_mode(work_raw, source_policy, pending_targets=pending_targets)
            if work_raw
            else {'id': work_id, 'pointer_only': source_policy.pointer_only}
        )
        work_pointer = clean_work.get('passage_pointer') or self._mint_pointer(
            scope='work',
            target_id=work_id,
            work_id=work_id,
            decision=source_policy,
            work_dict=work_raw or None,
            pending_targets=pending_targets,
        )
        self._flush_pointer_targets(pending_targets)
        report = (
            self._scrub_structure_for_pointer_mode(result['report'])
            if isinstance(result.get('report'), dict)
            else {}
        )
        self._strip_in_app_private_paths(report)
        return {
            'dispatch_mode': DISPATCH_MODE_IN_APP_POINTER,
            'pointer_only': source_policy.pointer_only,
            'handle': work_pointer['handle'],
            'passage_pointer': work_pointer,
            'work': clean_work,
            'nodes': clean_nodes,
            'report': report,
            'offset': result.get('offset', 0),
            'total_nodes': result.get('total_nodes', len(clean_nodes)),
            'next_offset': result.get('next_offset'),
            'previous_offset': result.get('previous_offset'),
            'bounded': True,
            'bound_reason': source_policy.bound_reason,
            'bound_scope': source_policy.bound_scope,
            'source_permission': source_policy.source_permission,
            'max_excerpt_chars': source_policy.max_excerpt_chars,
            'max_excerpt_blocks': source_policy.max_excerpt_blocks,
        }

    def apply_contents_bounds(
        self,
        raw: dict[str, Any],
        source_policy: SourcePolicyDecision,
    ) -> dict[str, Any]:
        """Strip prose boundary_samples/excerpts and enforce pointer mode on `contents`."""
        if self.is_pointer_mode:
            return self._apply_contents_pointer_mode(raw, source_policy)
        result = copy.deepcopy(raw)
        if not source_policy.excerpt_bounded:
            result['bounded'] = False
            result['bound_reason'] = None
            result['bound_scope'] = 'none'
            result['source_permission'] = source_policy.source_permission
            return result
        if isinstance(result.get('work'), dict):
            result['work'] = self.apply_book_structure_bounds(result['work'], source_policy=source_policy)
        if isinstance(result.get('report'), dict):
            result['report'] = self._scrub_structure_excerpts(result['report'])
        result['bounded'] = True
        result['bound_reason'] = source_policy.bound_reason
        result['bound_scope'] = source_policy.bound_scope
        result['source_permission'] = source_policy.source_permission
        return result

    def _apply_read_unit_pointer_mode(
        self,
        raw: dict[str, Any],
        source_policy: SourcePolicyDecision,
        *,
        max_chars_override: int | None = None,
    ) -> dict[str, Any]:
        result = copy.deepcopy(raw)
        pending_targets: list[dict[str, Any]] = []
        unit_raw = result.get('unit') if isinstance(result.get('unit'), dict) else {}
        work_raw = result.get('work') if isinstance(result.get('work'), dict) else {}
        unit_id = str(unit_raw.get('id') or '').strip()
        work_id = source_policy.work_id
        raw_blocks = list(result.get('blocks') or [])
        first_block_id = next(
            (
                str(b['id'])
                for b in raw_blocks
                if isinstance(b, dict)
                and isinstance(b.get('id'), str)
                and b['id']
                and b.get('kind') != 'pagebreak'
                and not b.get('is_boilerplate')
            ),
            None,
        )

        if source_policy.pointer_only:
            body_index = self._work_body_index(work_id)
            safe_title, title_withheld = sanitize_pointer_heading(
                unit_raw.get('title'),
                body_index=body_index,
                require_body_index=True,
            )
            safe_ctx_title, _ = sanitize_pointer_heading(
                unit_raw.get('contextual_title'),
                body_index=body_index,
                require_body_index=True,
            )
            pointer = self._mint_pointer(
                scope='unit' if unit_id else 'work',
                target_id=unit_id or work_id,
                work_id=work_id,
                decision=source_policy,
                heading=unit_raw.get('title'),
                work_dict=work_raw or None,
                unit_id=unit_id or None,
                block_id=first_block_id,
                pending_targets=pending_targets,
            )
            clean_work = (
                self._sanitize_work_for_pointer_mode(work_raw, source_policy, pending_targets=pending_targets)
                if work_raw
                else {
                    'id': work_id,
                    'title': pointer['source']['title'],
                    'author': '; '.join(pointer['source'].get('authors') or []),
                    'authors': list(pointer['source'].get('authors') or []),
                    'editors': list(pointer['source'].get('editors') or []),
                    'translators': list(pointer['source'].get('translators') or []),
                    'contributors': list(pointer['source'].get('contributors') or []),
                    'pointer_only': True,
                    'handle': pointer['handle'],
                }
            )
            clean_ancestors: list[dict[str, Any]] = []
            for anc in result.get('ancestors') or []:
                if not isinstance(anc, dict):
                    continue
                anc_title, anc_withheld = sanitize_pointer_heading(
                    anc.get('title'),
                    body_index=body_index,
                    require_body_index=True,
                )
                clean_ancestors.append({
                    'id': anc.get('id'),
                    'title': anc_title,
                    'heading_withheld': anc_withheld,
                    'depth': anc.get('depth'),
                    'unit_id': anc.get('unit_id'),
                })
            self._flush_pointer_targets(pending_targets)
            limitations = self._filter_static_warnings(result.get('limitations'))
            if source_policy.bound_reason and source_policy.bound_reason not in limitations:
                limitations.append(source_policy.bound_reason)
            return {
                'dispatch_mode': DISPATCH_MODE_IN_APP_POINTER,
                'pointer_only': True,
                'handle': pointer['handle'],
                'passage_pointer': pointer,
                'unit': {
                    'id': unit_id,
                    'work_id': work_id,
                    'title': safe_title,
                    'heading_withheld': title_withheld,
                    'contextual_title': safe_ctx_title or safe_title,
                    'node_id': unit_raw.get('node_id'),
                    'ordinal': unit_raw.get('ordinal'),
                    'pointer_only': True,
                    'handle': pointer['handle'],
                },
                'work': clean_work,
                'ancestors': clean_ancestors,
                'blocks': [],
                'previous': None,
                'next': None,
                'cursor': 0,
                'next_cursor': None,
                'previous_cursor': None,
                'anchor': None,
                'source_ranges': [],
                'limitations': limitations,
                'total_chars': 0,
                'truncated': True,
                'bounded': True,
                'bound_reason': source_policy.bound_reason,
                'bound_scope': source_policy.bound_scope,
                'source_permission': source_policy.source_permission,
                'max_excerpt_chars': 0,
                'max_excerpt_blocks': 0,
            }

        eff_max_chars = source_policy.max_excerpt_chars
        if max_chars_override is not None and is_strict_int(max_chars_override) and max_chars_override >= 1:
            eff_max_chars = min(eff_max_chars, max_chars_override) if eff_max_chars is not None else max_chars_override
        had_continuation = result.get('next_cursor') is not None
        bounded_blocks, blocks_truncated, blocks_used_chars = self._bound_blocks(
            raw_blocks,
            max_chars=eff_max_chars,
            max_blocks=source_policy.max_excerpt_blocks,
        )
        rem_after_blocks = (
            max(0, eff_max_chars - blocks_used_chars)
            if eff_max_chars is not None
            else None
        )
        if isinstance(result.get('work'), dict):
            result['work'] = self._sanitize_work_for_pointer_mode(
                result['work'],
                source_policy,
                pending_targets=pending_targets,
                remaining_chars=rem_after_blocks,
            )
        pointer = self._mint_pointer(
            scope='unit' if unit_id else 'work',
            target_id=unit_id or work_id,
            work_id=work_id,
            decision=source_policy,
            heading=unit_raw.get('title'),
            work_dict=work_raw or None,
            unit_id=unit_id or None,
            block_id=first_block_id,
            pending_targets=pending_targets,
        )
        self._flush_pointer_targets(pending_targets)
        result['dispatch_mode'] = DISPATCH_MODE_IN_APP_POINTER
        result['pointer_only'] = False
        result['handle'] = pointer['handle']
        result['passage_pointer'] = pointer
        result['blocks'] = bounded_blocks
        self._strip_in_app_private_paths(result)
        if 'ocr' in result:
            from .pdf_ocr import summarize_blocks_ocr

            bounded_ocr = summarize_blocks_ocr(bounded_blocks)
            if bounded_ocr is not None:
                result['ocr'] = bounded_ocr
            else:
                result.pop('ocr', None)
        if source_policy.navigation_restricted:
            limitations = [
                str(item)
                for item in (result.get('limitations') or [])
                if not str(item).startswith(_LOCAL_ONLY_CONTINUATION_WARNING_PREFIXES)
            ]
            result['next_cursor'] = None
            result['previous_cursor'] = None
            result['previous'] = None
            result['next'] = None
        else:
            limitations = [str(item) for item in (result.get('limitations') or [])]
            if blocks_truncated and bounded_blocks:
                cursor_val = int(result.get('cursor') or 0)
                total_chars_val = int(result.get('total_chars') or 0)
                advanced = sum(
                    max(1, len(str(b.get('text') or '').rstrip('…')))
                    for b in bounded_blocks
                )
                candidate_next = cursor_val + max(1, advanced)
                result['next_cursor'] = candidate_next if (not total_chars_val or candidate_next < total_chars_val) else None
        if source_policy.bound_reason and source_policy.bound_reason not in limitations:
            limitations.append(source_policy.bound_reason)
        result['limitations'] = limitations
        result['truncated'] = bool(blocks_truncated or had_continuation)
        result['bounded'] = True
        result['bound_reason'] = source_policy.bound_reason
        result['bound_scope'] = source_policy.bound_scope
        result['source_permission'] = source_policy.source_permission
        result['max_excerpt_chars'] = eff_max_chars
        result['max_excerpt_blocks'] = source_policy.max_excerpt_blocks
        return result

    def apply_read_unit_bounds(
        self,
        raw: dict[str, Any],
        source_policy: SourcePolicyDecision,
        *,
        max_chars_override: int | None = None,
    ) -> dict[str, Any]:
        """Apply bounded-excerpt or in-app pointer-only enforcement to `Library.read_unit`."""
        if self.is_pointer_mode:
            return self._apply_read_unit_pointer_mode(
                raw,
                source_policy,
                max_chars_override=max_chars_override,
            )
        result = copy.deepcopy(raw)
        if not source_policy.excerpt_bounded:
            result['bounded'] = False
            result['bound_reason'] = None
            result['bound_scope'] = 'none'
            result['source_permission'] = source_policy.source_permission
            return result

        eff_max_chars = source_policy.max_excerpt_chars
        if max_chars_override is not None:
            if eff_max_chars is not None:
                eff_max_chars = min(eff_max_chars, max_chars_override)
            elif max_chars_override < MIN_HIT_CHARS:
                eff_max_chars = max_chars_override

        blocks = list(result.get('blocks') or [])
        had_continuation = result.get('next_cursor') is not None
        bounded_blocks, blocks_truncated, blocks_used_chars = self._bound_blocks(
            blocks,
            max_chars=eff_max_chars,
            max_blocks=source_policy.max_excerpt_blocks,
        )
        if isinstance(result.get('work'), dict):
            rem_for_work = (
                max(0, eff_max_chars - blocks_used_chars)
                if eff_max_chars is not None
                else None
            )
            result['work'] = self.apply_book_structure_bounds(
                result['work'],
                source_policy=source_policy,
                remaining_chars=rem_for_work,
            )
        limitations = [
            str(item)
            for item in (result.get('limitations') or [])
            if not str(item).startswith(_LOCAL_ONLY_CONTINUATION_WARNING_PREFIXES)
        ]
        if source_policy.bound_reason and source_policy.bound_reason not in limitations:
            limitations.append(source_policy.bound_reason)
        result['blocks'] = bounded_blocks
        if 'ocr' in result:
            from .pdf_ocr import summarize_blocks_ocr

            bounded_ocr = summarize_blocks_ocr(bounded_blocks)
            if bounded_ocr is not None:
                result['ocr'] = bounded_ocr
            else:
                result.pop('ocr', None)
        result['next_cursor'] = None
        result['previous_cursor'] = None
        result['limitations'] = limitations
        result['truncated'] = bool(blocks_truncated or had_continuation)
        result['bounded'] = True
        result['bound_reason'] = source_policy.bound_reason
        result['bound_scope'] = source_policy.bound_scope
        result['source_permission'] = source_policy.source_permission
        result['max_excerpt_chars'] = source_policy.max_excerpt_chars
        result['max_excerpt_blocks'] = source_policy.max_excerpt_blocks
        return result

    @staticmethod
    def _checkpoint_cite_warnings(bound_reason: str | None) -> frozenset[str]:
        if not bound_reason:
            return frozenset()
        return frozenset(
            {
                f'Segment citation excerpt text was omitted on this bounded source: {bound_reason}',
                f'Citation quotation/excerpt text was bounded: {bound_reason}',
            }
        )

    @classmethod
    def _is_segment_note_warning(
        cls,
        warning: Any,
        seg_notes: set[str],
        *,
        provenance_verified: bool = True,
        ignored_warnings: frozenset[str] | set[str] | None = None,
    ) -> bool:
        if not isinstance(warning, str) or not warning:
            return False
        if ignored_warnings and warning in ignored_warnings:
            return False
        if seg_notes:
            if warning in seg_notes:
                return True
            if warning.endswith('…') and len(warning) > 1:
                prefix = warning[:-1]
                if any(note.startswith(prefix) for note in seg_notes):
                    return True
        if not provenance_verified:
            return not cls._is_static_citation_warning(warning)
        return False

    @classmethod
    def _cite_single_body_chars(
        cls,
        payload: dict[str, Any],
        *,
        segment_notes: set[str] | None = None,
        provenance_verified: bool = True,
        ignored_warnings: frozenset[str] | set[str] | None = None,
    ) -> int:
        total = 0
        for field in ('quotation', 'excerpt', 'segment_notes'):
            val = payload.get(field)
            if isinstance(val, str):
                total += len(val)
        seen_locators: set[int] = set()
        for loc in (
            payload.get('locator'),
            payload['metadata'].get('locator') if isinstance(payload.get('metadata'), dict) else None,
            payload['source_identity'].get('locator') if isinstance(payload.get('source_identity'), dict) else None,
        ):
            if isinstance(loc, dict) and id(loc) not in seen_locators:
                seen_locators.add(id(loc))
                if isinstance(loc.get('evidence'), str):
                    total += len(loc['evidence'])
        provenance = payload.get('provenance')
        if isinstance(provenance, dict):
            for prov in provenance.values():
                if isinstance(prov, dict) and isinstance(prov.get('evidence'), str):
                    total += len(prov['evidence'])
        if segment_notes or not provenance_verified:
            warnings = payload.get('warnings')
            if isinstance(warnings, list):
                for w in warnings:
                    if cls._is_segment_note_warning(
                        w,
                        segment_notes or set(),
                        provenance_verified=provenance_verified,
                        ignored_warnings=ignored_warnings,
                    ):
                        total += len(w)
        return total

    @classmethod
    def _cite_body_chars(
        cls,
        payload: dict[str, Any] | None,
        *,
        segment_notes: set[str] | None = None,
        provenance_verified: bool = True,
        ignored_warnings: frozenset[str] | set[str] | None = None,
    ) -> int:
        if not isinstance(payload, dict):
            return 0
        total = cls._cite_single_body_chars(
            payload,
            segment_notes=segment_notes,
            provenance_verified=provenance_verified,
            ignored_warnings=ignored_warnings,
        )
        components = payload.get('component_citations')
        if isinstance(components, list):
            for comp in components:
                if isinstance(comp, dict):
                    total += cls._cite_single_body_chars(
                        comp,
                        segment_notes=segment_notes,
                        provenance_verified=provenance_verified,
                        ignored_warnings=ignored_warnings,
                    )
        return total

    @staticmethod
    def _cite_exposed_block_ids(payload: dict[str, Any] | None) -> list[str]:
        """Return distinct ``source_block_ids`` from citation containers retaining non-empty prose."""
        if not isinstance(payload, dict):
            return []
        exposed: list[str] = []
        seen: set[str] = set()
        containers: list[dict[str, Any]] = []
        components = payload.get('component_citations')
        if isinstance(components, list) and components:
            containers.extend(c for c in components if isinstance(c, dict))
        else:
            containers.append(payload)
        for container in containers:
            has_prose = (
                (isinstance(container.get('quotation'), str) and bool(container['quotation']))
                or (isinstance(container.get('excerpt'), str) and bool(container['excerpt']))
            )
            if not has_prose:
                continue
            si = container.get('source_identity')
            block_ids = si.get('source_block_ids') if isinstance(si, dict) else None
            if isinstance(block_ids, list):
                for bid in block_ids:
                    if isinstance(bid, str) and bid and bid not in seen:
                        seen.add(bid)
                        exposed.append(bid)
        return exposed

    def _apply_cite_pointer_mode(
        self,
        raw: dict[str, Any],
        source_policy: SourcePolicyDecision,
        *,
        segment_requested: bool = False,
        max_chars_override: int | None = None,
        max_blocks_override: int | None = None,
        already_returned_block_ids: set[str] | None = None,
        passage_id: str | None = None,
        pending_targets: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        result = copy.deepcopy(raw)
        self._extract_embedded_warning_notes(result, strip=True)
        local_pending: list[dict[str, Any]] = []
        target_sink = pending_targets if pending_targets is not None else local_pending

        work_id = source_policy.work_id
        si = result.get('source_identity') if isinstance(result.get('source_identity'), dict) else {}
        res_passage_id = (
            (passage_id.strip() if isinstance(passage_id, str) and passage_id.strip() else None)
            or (str(si['passage_id']).strip() if isinstance(si.get('passage_id'), str) and si['passage_id'].strip() else None)
            or (
                str(result['target_id']).strip()
                if result.get('target_scope') == 'passage'
                and isinstance(result.get('target_id'), str)
                and result['target_id'].strip()
                else None
            )
        )
        res_unit_id = (
            (str(si['unit_id']).strip() if isinstance(si.get('unit_id'), str) and si['unit_id'].strip() else None)
            or (
                str(result['target_id']).strip()
                if result.get('target_scope') == 'unit'
                and isinstance(result.get('target_id'), str)
                and result['target_id'].strip()
                else None
            )
        )
        res_selection_id = (
            (str(result['selection_id']).strip() if isinstance(result.get('selection_id'), str) and result['selection_id'].strip() else None)
            or (
                str(result['target_id']).strip()
                if result.get('target_scope') == 'selection'
                and isinstance(result.get('target_id'), str)
                and result['target_id'].strip()
                else None
            )
        )
        res_section_id = (
            str(si['section_id']).strip()
            if isinstance(si.get('section_id'), str) and si['section_id'].strip()
            else None
        )
        raw_block_ids = si.get('source_block_ids') if isinstance(si.get('source_block_ids'), list) else []
        first_block_id = next((str(b) for b in raw_block_ids if isinstance(b, str) and b.strip()), None)

        if res_selection_id:
            ptr_scope: PointerScope = 'selection'
            ptr_target_id = res_selection_id
        elif res_passage_id:
            ptr_scope = 'passage'
            ptr_target_id = res_passage_id
        elif res_unit_id:
            ptr_scope = 'unit'
            ptr_target_id = res_unit_id
        elif res_section_id:
            ptr_scope = 'section'
            ptr_target_id = res_section_id
        else:
            ptr_scope = 'work'
            ptr_target_id = work_id

        meta_raw = result.get('metadata') if isinstance(result.get('metadata'), dict) else {}
        raw_heading = (
            meta_raw.get('contribution_title')
            or (result['locator'].get('value') if isinstance(result.get('locator'), dict) and result['locator'].get('rung') == 'chapter_or_section' else '')
            or ''
        )

        if source_policy.pointer_only:
            from . import citations as citations_mod

            body_index = self._work_body_index(work_id)
            pointer = self._mint_pointer(
                scope=ptr_scope,
                target_id=ptr_target_id,
                work_id=work_id,
                decision=source_policy,
                heading=raw_heading,
                raw_locator=result.get('locator') if isinstance(result.get('locator'), dict) else None,
                fallback_title=str(meta_raw.get('title') or ''),
                passage_id=res_passage_id,
                unit_id=res_unit_id,
                section_id=res_section_id,
                selection_id=res_selection_id,
                block_id=first_block_id,
                pending_targets=target_sink,
            )

            def _clean_cite_container(container: dict[str, Any]) -> None:
                replacements: list[tuple[str, str]] = []
                for field in ('quotation', 'excerpt', 'segment_notes'):
                    if field in container:
                        container[field] = ''
                raw_loc = container.get('locator') if isinstance(container.get('locator'), dict) else None
                raw_loc_val = str(raw_loc.get('value') or '') if raw_loc else ''
                raw_loc_disp = str(raw_loc.get('display') or '') if raw_loc else ''
                clean_loc = (
                    sanitize_pointer_locator(raw_loc, body_index=body_index, require_body_index=True)
                    if raw_loc is not None
                    else unavailable_pointer_locator()
                )
                if raw_loc_disp and raw_loc_disp != clean_loc.get('display', ''):
                    replacements.append((raw_loc_disp, str(clean_loc.get('display') or '')))
                if raw_loc_val and raw_loc_val != str(clean_loc.get('value') or ''):
                    replacements.append((raw_loc_val, str(clean_loc.get('value') or '')))

                if 'locator' in container:
                    container['locator'] = copy.deepcopy(clean_loc)
                if isinstance(container.get('citation_locator'), dict):
                    container['citation_locator'] = copy.deepcopy(clean_loc)
                replacements.extend(self._sanitize_pointer_heading_fields(container, body_index=body_index))
                if isinstance(container.get('source_identity'), dict):
                    container['source_identity'] = copy.deepcopy(container['source_identity'])
                    if 'locator' in container['source_identity']:
                        container['source_identity']['locator'] = copy.deepcopy(clean_loc)
                    replacements.extend(
                        self._sanitize_pointer_heading_fields(container['source_identity'], body_index=body_index)
                    )
                self._sanitize_pointer_attribution_fields(container, body_index=body_index)
                provenance = container.get('provenance')
                if isinstance(provenance, dict):
                    for prov in provenance.values():
                        if isinstance(prov, dict) and isinstance(prov.get('evidence'), str):
                            prov['evidence'] = ''
                rcpt = container.get('quotation_receipt')
                if isinstance(rcpt, dict):
                    rcpt['bounded'] = True
                    rcpt['pointer_only'] = True
                    rcpt['handle'] = pointer['handle']
                    rcpt['passage_pointer'] = copy.deepcopy(pointer)
                    for prose_key in ('quotation', 'excerpt'):
                        rcpt.pop(prose_key, None)
                    replacements.extend(self._sanitize_pointer_heading_fields(rcpt, body_index=body_index))
                    self._sanitize_pointer_attribution_fields(rcpt, body_index=body_index)
                    if 'locator' in rcpt:
                        rcpt['locator'] = copy.deepcopy(clean_loc)
                    if isinstance(rcpt.get('component_locators'), list):
                        for comp_loc in rcpt['component_locators']:
                            if isinstance(comp_loc, dict) and 'locator' in comp_loc:
                                comp_loc['locator'] = sanitize_pointer_locator(
                                    comp_loc.get('locator'),
                                    body_index=body_index,
                                    require_body_index=True,
                                )
                    if isinstance(rcpt.get('locator_warnings'), list):
                        rcpt['locator_warnings'] = self._filter_static_warnings(rcpt['locator_warnings'])
                if isinstance(container.get('warnings'), list):
                    container['warnings'] = self._filter_static_warnings(container['warnings'])

                meta = container.get('metadata')
                rerendered = False
                if isinstance(meta, dict):
                    meta = copy.deepcopy(meta)
                    meta['locator'] = copy.deepcopy(clean_loc)
                    for title_key in ('contribution_title', 'contribution_short_title'):
                        raw_ct = meta.get(title_key)
                        if isinstance(raw_ct, str) and raw_ct.strip():
                            safe_ct, ct_changed = sanitize_pointer_heading(
                                raw_ct,
                                body_index=body_index,
                                require_body_index=True,
                            )
                            if ct_changed:
                                replacements.append((raw_ct, safe_ct))
                            meta[title_key] = safe_ct
                    container['metadata'] = meta
                    required_render_keys = {
                        'type', 'title', 'short_title', 'contribution_title',
                        'contribution_short_title', 'authors', 'editors',
                        'translators', 'publisher', 'year', 'access', 'locator',
                    }
                    if (
                        meta.get('type') != 'mixed'
                        and isinstance(container.get('full_note'), str)
                        and container['full_note']
                        and (meta.get('type') == 'scripture' or required_render_keys.issubset(meta.keys()))
                    ):
                        render_meta = dict(meta)
                        if render_meta.get('type') not in ('book', 'scripture') and not render_meta.get('contribution_title'):
                            render_meta['type'] = 'book'
                        try:
                            plain_rendered = citations_mod._render(render_meta, 'plain')
                            container['full_note'] = plain_rendered['full_note']
                            container['short_note'] = plain_rendered['short_note']
                            container['bibliography'] = plain_rendered['bibliography']
                            if isinstance(container.get('html'), dict):
                                container['html'] = citations_mod._render(render_meta, 'html')
                            if isinstance(container.get('markdown'), dict):
                                container['markdown'] = citations_mod._render(render_meta, 'markdown')
                            rerendered = True
                        except (KeyError, TypeError, ValueError):
                            rerendered = False
                if replacements and not rerendered:
                    self._scrub_rendered_citation_strings(container, replacements)
                elif replacements:
                    # Belt-and-suspenders scrub in case any extra field retained a raw string.
                    self._scrub_rendered_citation_strings(container, replacements)
                self._strip_in_app_private_paths(container)

            _clean_cite_container(result)
            components = result.get('component_citations')
            if isinstance(components, list):
                for comp in components:
                    if isinstance(comp, dict):
                        _clean_cite_container(comp)

            if source_policy.bound_reason:
                warnings = list(result.get('warnings') or [])
                note = f'Passage pointer only: {source_policy.bound_reason}'
                if note not in warnings:
                    warnings.append(note)
                result['warnings'] = warnings

            if pending_targets is None:
                self._flush_pointer_targets(local_pending)

            result['dispatch_mode'] = DISPATCH_MODE_IN_APP_POINTER
            result['pointer_only'] = True
            result['handle'] = pointer['handle']
            result['passage_pointer'] = pointer
            result['bounded'] = True
            result['bound_reason'] = source_policy.bound_reason
            result['bound_scope'] = source_policy.bound_scope
            result['source_permission'] = source_policy.source_permission
            result['max_excerpt_chars'] = 0
            result['max_excerpt_blocks'] = 0
            return result

        # External AI allowed in pointer mode: apply size-bounded cite enforcement without mutating dispatch_mode.
        bounded = self._apply_cite_bounds_core(
            raw,
            source_policy,
            segment_requested=segment_requested,
            max_chars_override=max_chars_override,
            max_blocks_override=max_blocks_override,
            already_returned_block_ids=already_returned_block_ids,
            passage_id=passage_id,
        )

        pointer = self._mint_pointer(
            scope=ptr_scope,
            target_id=ptr_target_id,
            work_id=work_id,
            decision=source_policy,
            heading=raw_heading,
            raw_locator=bounded.get('locator') if isinstance(bounded.get('locator'), dict) else None,
            fallback_title=str(meta_raw.get('title') or ''),
            passage_id=res_passage_id,
            unit_id=res_unit_id,
            section_id=res_section_id,
            selection_id=res_selection_id,
            block_id=first_block_id,
            pending_targets=target_sink,
        )
        if pending_targets is None:
            self._flush_pointer_targets(local_pending)
        self._strip_in_app_private_paths(bounded)
        if isinstance(bounded.get('component_citations'), list):
            for comp in bounded['component_citations']:
                if isinstance(comp, dict):
                    self._strip_in_app_private_paths(comp)
        bounded['dispatch_mode'] = DISPATCH_MODE_IN_APP_POINTER
        bounded['pointer_only'] = False
        bounded['handle'] = pointer['handle']
        bounded['passage_pointer'] = pointer
        return bounded

    def apply_cite_bounds(
        self,
        raw: dict[str, Any],
        source_policy: SourcePolicyDecision,
        *,
        segment_requested: bool = False,
        max_chars_override: int | None = None,
        max_blocks_override: int | None = None,
        already_returned_block_ids: set[str] | None = None,
        passage_id: str | None = None,
    ) -> dict[str, Any]:
        """Keep bibliographic provenance intact while bounding any source body text in `cite*`.

        Shares one single character budget across top-level ``quotation``/``excerpt``,
        ``locator.evidence``, ``provenance[*].evidence``, segment notes in ``warnings``,
        and every ``component_citations`` entry so total returned prose never exceeds the ceiling.
        Also enforces ``max_excerpt_blocks`` across selections and ``component_citations``.
        """
        if self.is_pointer_mode:
            return self._apply_cite_pointer_mode(
                raw,
                source_policy,
                segment_requested=segment_requested,
                max_chars_override=max_chars_override,
                max_blocks_override=max_blocks_override,
                already_returned_block_ids=already_returned_block_ids,
                passage_id=passage_id,
            )
        return self._apply_cite_bounds_core(
            raw,
            source_policy,
            segment_requested=segment_requested,
            max_chars_override=max_chars_override,
            max_blocks_override=max_blocks_override,
            already_returned_block_ids=already_returned_block_ids,
            passage_id=passage_id,
        )

    def _apply_cite_bounds_core(
        self,
        raw: dict[str, Any],
        source_policy: SourcePolicyDecision,
        *,
        segment_requested: bool = False,
        max_chars_override: int | None = None,
        max_blocks_override: int | None = None,
        already_returned_block_ids: set[str] | None = None,
        passage_id: str | None = None,
    ) -> dict[str, Any]:
        """Shared bounded-excerpt citation enforcement (used by CLI mode and External AI pointer mode)."""
        result = copy.deepcopy(raw)
        embedded_notes, has_embedded_provenance = self._extract_embedded_warning_notes(result, strip=True)
        if not source_policy.excerpt_bounded:
            result['bounded'] = False
            result['bound_reason'] = None
            result['bound_scope'] = 'none'
            result['source_permission'] = source_policy.source_permission
            return result

        max_chars = source_policy.max_excerpt_chars
        if max_chars_override is not None:
            max_chars = min(max_chars, max_chars_override) if max_chars is not None else max_chars_override

        eff_max_blocks = source_policy.max_excerpt_blocks
        if max_blocks_override is not None:
            eff_max_blocks = (
                min(eff_max_blocks, max_blocks_override)
                if eff_max_blocks is not None
                else max_blocks_override
            )

        if has_embedded_provenance:
            seg_notes_set = embedded_notes
            seg_notes_verified = True
        else:
            # Fallback for direct callers without producer provenance: strict curation parse, fail-closed.
            candidate_pids: set[str] = set()
            if isinstance(passage_id, str) and passage_id.strip():
                candidate_pids.add(passage_id.strip())
            if isinstance(result.get('source_identity'), dict):
                top_pid = result['source_identity'].get('passage_id')
                if isinstance(top_pid, str) and top_pid.strip():
                    candidate_pids.add(top_pid.strip())
            if result.get('target_scope') == 'passage' and isinstance(result.get('target_id'), str):
                candidate_pids.add(result['target_id'].strip())
            if isinstance(result.get('component_citations'), list):
                for comp in result['component_citations']:
                    if isinstance(comp, dict) and isinstance(comp.get('source_identity'), dict):
                        cpid = comp['source_identity'].get('passage_id')
                        if isinstance(cpid, str) and cpid.strip():
                            candidate_pids.add(cpid.strip())
            seg_notes_set = set(embedded_notes)
            seg_notes_verified = True
            if candidate_pids:
                for pid in candidate_pids:
                    pid_notes, pid_ok = self._passage_segment_notes(pid)
                    seg_notes_set.update(pid_notes)
                    if not pid_ok:
                        seg_notes_verified = False
            else:
                _, ok_any = self._passage_segment_notes(None)
                if not ok_any:
                    seg_notes_verified = False

        any_clipped = False
        if (
            not segment_requested
            and eff_max_blocks is not None
            and result.get('target_scope') == 'selection'
        ):
            sel_id = result.get('target_id') or result.get('selection_id')
            block_q, kept_ranges, block_clipped, _ = self._bound_selection_quotation_by_blocks(
                quotation=result.get('quotation') or result.get('excerpt'),
                selection_id=sel_id,
                expected_work_id=source_policy.work_id,
                max_blocks=eff_max_blocks,
            )
            if block_clipped:
                if kept_ranges is not None:
                    if 'source_ranges' in result:
                        result['source_ranges'] = copy.deepcopy(kept_ranges)
                    if isinstance(result.get('source_identity'), dict) and 'source_ranges' in result['source_identity']:
                        result['source_identity']['source_ranges'] = copy.deepcopy(kept_ranges)
                if block_q is not None:
                    if isinstance(result.get('quotation'), str):
                        result['quotation'] = block_q
                    if isinstance(result.get('excerpt'), str):
                        result['excerpt'] = block_q
                components = result.get('component_citations')
                if isinstance(components, list):
                    kept_block_ids = {
                        str(r['block_id'])
                        for r in (kept_ranges or [])
                        if isinstance(r, dict) and isinstance(r.get('block_id'), str)
                    }
                    for comp in components:
                        if not isinstance(comp, dict):
                            continue
                        comp_ranges = comp.get('source_ranges')
                        prefix_count = 0
                        prefix_clean = isinstance(comp_ranges, list)
                        if prefix_clean:
                            seen_dropped = False
                            for rng in comp_ranges:
                                blk_id = rng.get('block_id') if isinstance(rng, dict) else None
                                if isinstance(blk_id, str) and blk_id in kept_block_ids:
                                    if seen_dropped:
                                        prefix_clean = False
                                        break
                                    prefix_count += 1
                                else:
                                    seen_dropped = True
                        comp_raw_text = (
                            comp.get('quotation')
                            if isinstance(comp.get('quotation'), str)
                            else (comp.get('excerpt') if isinstance(comp.get('excerpt'), str) else '')
                        )
                        if prefix_clean and isinstance(comp_ranges, list) and prefix_count > 0:
                            comp_text, comp_kept, _, _ = self._clip_joined_blocks_prefix(
                                comp_raw_text,
                                comp_ranges,
                                prefix_count,
                            )
                        else:
                            comp_text, comp_kept = '', []
                        if 'source_ranges' in comp:
                            comp['source_ranges'] = copy.deepcopy(comp_kept)
                        if isinstance(comp.get('source_identity'), dict) and 'source_ranges' in comp['source_identity']:
                            comp['source_identity']['source_ranges'] = copy.deepcopy(comp_kept)
                        if isinstance(comp.get('quotation'), str):
                            comp['quotation'] = comp_text
                        if isinstance(comp.get('excerpt'), str):
                            comp['excerpt'] = comp_text
                if isinstance(result.get('quotation_receipt'), dict):
                    rcpt = result['quotation_receipt']
                    rcpt['bounded'] = True
                    kept_block_ids = {
                        str(r['block_id'])
                        for r in (kept_ranges or [])
                        if isinstance(r, dict) and isinstance(r.get('block_id'), str)
                    }
                    if isinstance(rcpt.get('source_coordinates'), dict) and kept_ranges is not None:
                        rcpt['source_coordinates']['source_ranges'] = copy.deepcopy(kept_ranges)
                        if isinstance(rcpt['source_coordinates'].get('source_anchors'), list):
                            rcpt['source_coordinates']['source_anchors'] = [
                                copy.deepcopy(a)
                                for a in rcpt['source_coordinates']['source_anchors']
                                if isinstance(a, dict) and a.get('block_id') in kept_block_ids
                            ]
                    if isinstance(rcpt.get('component_locators'), list):
                        kept_comp_locs: list[dict[str, Any]] = []
                        for comp_loc in rcpt['component_locators']:
                            if not isinstance(comp_loc, dict):
                                continue
                            cl_ranges = comp_loc.get('source_ranges')
                            if isinstance(cl_ranges, list) and any(
                                isinstance(r, dict) and r.get('block_id') in kept_block_ids for r in cl_ranges
                            ):
                                comp_loc_copy = copy.deepcopy(comp_loc)
                                comp_loc_copy['source_ranges'] = [
                                    r for r in cl_ranges
                                    if isinstance(r, dict) and r.get('block_id') in kept_block_ids
                                ]
                                kept_comp_locs.append(comp_loc_copy)
                        rcpt['component_locators'] = kept_comp_locs
                any_clipped = True
        elif not segment_requested and eff_max_blocks is not None:
            # Enforce eff_max_blocks across component_citations and single-component passage citations.
            seen_block_ids: set[str] = set(already_returned_block_ids or ())
            rem_new_blocks = max(0, eff_max_blocks)
            components = result.get('component_citations')
            block_containers = (
                [c for c in components if isinstance(c, dict)]
                if isinstance(components, list) and components
                else [result]
            )
            for container in block_containers:
                has_prose = (
                    (isinstance(container.get('quotation'), str) and bool(container['quotation']))
                    or (isinstance(container.get('excerpt'), str) and bool(container['excerpt']))
                )
                if not has_prose:
                    continue
                si = container.get('source_identity')
                block_ids = si.get('source_block_ids') if isinstance(si, dict) else None
                if (
                    not isinstance(block_ids, list)
                    or not block_ids
                    or any(not isinstance(b, str) or not b for b in block_ids)
                ):
                    for field in ('quotation', 'excerpt'):
                        if isinstance(container.get(field), str) and container[field]:
                            container[field] = ''
                            any_clipped = True
                    if (seg_notes_set or not seg_notes_verified) and isinstance(container.get('warnings'), list):
                        container['warnings'] = [
                            w
                            for w in container['warnings']
                            if not self._is_segment_note_warning(
                                w, seg_notes_set, provenance_verified=seg_notes_verified
                            )
                        ]
                    continue
                distinct_ids = list(dict.fromkeys(block_ids))
                new_ids = [b for b in distinct_ids if b not in seen_block_ids]
                if len(new_ids) > rem_new_blocks:
                    for field in ('quotation', 'excerpt'):
                        if isinstance(container.get(field), str) and container[field]:
                            container[field] = ''
                            any_clipped = True
                    if (seg_notes_set or not seg_notes_verified) and isinstance(container.get('warnings'), list):
                        container['warnings'] = [
                            w
                            for w in container['warnings']
                            if not self._is_segment_note_warning(
                                w, seg_notes_set, provenance_verified=seg_notes_verified
                            )
                        ]
                else:
                    seen_block_ids.update(new_ids)
                    rem_new_blocks -= len(new_ids)
            # Mixed citations copy component_citations[0] onto top-level result; never leave stale top-level prose.
            if isinstance(components, list) and components:
                first_comp = components[0] if isinstance(components[0], dict) else None
                for field in ('quotation', 'excerpt'):
                    top_val = result.get(field)
                    if isinstance(top_val, str) and top_val:
                        kept_first = first_comp.get(field) if first_comp is not None else ''
                        if not isinstance(kept_first, str) or not kept_first or top_val != kept_first:
                            result[field] = ''
                            any_clipped = True

        def _unlink_locator_copies(container: dict[str, Any]) -> None:
            if isinstance(container.get('locator'), dict):
                container['locator'] = copy.deepcopy(container['locator'])
            if isinstance(container.get('citation_locator'), dict):
                container['citation_locator'] = copy.deepcopy(container['citation_locator'])
            for parent_key in ('metadata', 'source_identity'):
                parent = container.get(parent_key)
                if isinstance(parent, dict) and isinstance(parent.get('locator'), dict):
                    parent['locator'] = copy.deepcopy(parent['locator'])
            rcpt = container.get('quotation_receipt')
            if isinstance(rcpt, dict):
                if isinstance(rcpt.get('locator'), dict):
                    rcpt['locator'] = copy.deepcopy(rcpt['locator'])
                if isinstance(rcpt.get('component_locators'), list):
                    rcpt['component_locators'] = copy.deepcopy(rcpt['component_locators'])

        def _clear_cite_prose(container: dict[str, Any]) -> None:
            nonlocal any_clipped
            _unlink_locator_copies(container)
            for field in ('quotation', 'excerpt', 'segment_notes'):
                if isinstance(container.get(field), str):
                    if container[field]:
                        any_clipped = True
                    container[field] = ''
            for loc in (
                container.get('locator'),
                container['metadata'].get('locator') if isinstance(container.get('metadata'), dict) else None,
                container['source_identity'].get('locator')
                if isinstance(container.get('source_identity'), dict)
                else None,
            ):
                if isinstance(loc, dict):
                    if isinstance(loc.get('evidence'), str):
                        if loc['evidence']:
                            any_clipped = True
                        loc['evidence'] = ''
                    witness = loc.get('witness')
                    if isinstance(witness, dict):
                        for wfield in ('edition_evidence', 'notes'):
                            if isinstance(witness.get(wfield), str):
                                if witness[wfield]:
                                    any_clipped = True
                                witness[wfield] = ''
            provenance = container.get('provenance')
            if isinstance(provenance, dict):
                for prov in provenance.values():
                    if isinstance(prov, dict) and isinstance(prov.get('evidence'), str):
                        if prov['evidence']:
                            any_clipped = True
                        prov['evidence'] = ''
            rcpt = container.get('quotation_receipt')
            if isinstance(rcpt, dict):
                rcpt['bounded'] = True
                for prose_key in ('quotation', 'excerpt'):
                    rcpt.pop(prose_key, None)
                rcpt_loc = rcpt.get('locator')
                if isinstance(rcpt_loc, dict) and isinstance(rcpt_loc.get('evidence'), str):
                    if rcpt_loc['evidence']:
                        any_clipped = True
                    rcpt_loc['evidence'] = ''
                if isinstance(rcpt.get('component_locators'), list):
                    for comp_loc in rcpt['component_locators']:
                        if isinstance(comp_loc, dict) and isinstance(comp_loc.get('locator'), dict):
                            if isinstance(comp_loc['locator'].get('evidence'), str):
                                if comp_loc['locator']['evidence']:
                                    any_clipped = True
                                comp_loc['locator']['evidence'] = ''
                if (seg_notes_set or not seg_notes_verified) and isinstance(rcpt.get('locator_warnings'), list):
                    rcpt['locator_warnings'] = [
                        w
                        for w in rcpt['locator_warnings']
                        if not self._is_segment_note_warning(w, seg_notes_set, provenance_verified=seg_notes_verified)
                    ]
            if (seg_notes_set or not seg_notes_verified) and isinstance(container.get('warnings'), list):
                kept_warnings: list[Any] = []
                for w in container['warnings']:
                    if self._is_segment_note_warning(w, seg_notes_set, provenance_verified=seg_notes_verified):
                        any_clipped = True
                    else:
                        kept_warnings.append(w)
                container['warnings'] = kept_warnings

        if segment_requested or (max_chars is not None and max_chars <= 0):
            _clear_cite_prose(result)
            components = result.get('component_citations')
            if isinstance(components, list):
                for comp in components:
                    if isinstance(comp, dict):
                        _clear_cite_prose(comp)
        elif max_chars is not None:
            remaining = max_chars

            def _clip_field(container: dict[str, Any], key: str) -> None:
                nonlocal remaining, any_clipped
                val = container.get(key)
                if not isinstance(val, str):
                    return
                if remaining <= 0:
                    if val:
                        any_clipped = True
                    container[key] = ''
                    return
                clipped, was_clipped = truncate_excerpt(val, remaining)
                container[key] = clipped
                remaining = max(0, remaining - len(clipped))
                any_clipped = any_clipped or was_clipped

            def _clip_cite_container(container: dict[str, Any]) -> None:
                nonlocal remaining, any_clipped
                _unlink_locator_copies(container)
                for field in ('quotation', 'excerpt', 'segment_notes'):
                    _clip_field(container, field)
                for loc in (
                    container.get('locator'),
                    container['metadata'].get('locator') if isinstance(container.get('metadata'), dict) else None,
                    container['source_identity'].get('locator')
                    if isinstance(container.get('source_identity'), dict)
                    else None,
                ):
                    if isinstance(loc, dict):
                        _clip_field(loc, 'evidence')
                        witness = loc.get('witness')
                        if isinstance(witness, dict):
                            _clip_field(witness, 'edition_evidence')
                            _clip_field(witness, 'notes')
                provenance = container.get('provenance')
                if isinstance(provenance, dict):
                    for prov in provenance.values():
                        if isinstance(prov, dict):
                            _clip_field(prov, 'evidence')
                rcpt = container.get('quotation_receipt')
                if isinstance(rcpt, dict):
                    rcpt['bounded'] = True
                    for prose_key in ('quotation', 'excerpt'):
                        rcpt.pop(prose_key, None)
                    if isinstance(rcpt.get('locator'), dict):
                        _clip_field(rcpt['locator'], 'evidence')
                    if isinstance(rcpt.get('component_locators'), list):
                        for comp_loc in rcpt['component_locators']:
                            if isinstance(comp_loc, dict) and isinstance(comp_loc.get('locator'), dict):
                                _clip_field(comp_loc['locator'], 'evidence')
                    if (seg_notes_set or not seg_notes_verified) and isinstance(rcpt.get('locator_warnings'), list):
                        kept_rw: list[Any] = []
                        for w in rcpt['locator_warnings']:
                            if self._is_segment_note_warning(w, seg_notes_set, provenance_verified=seg_notes_verified):
                                if remaining <= 0:
                                    any_clipped = True
                                else:
                                    clipped_w, was_clipped_w = truncate_excerpt(w, remaining)
                                    remaining = max(0, remaining - len(clipped_w))
                                    any_clipped = any_clipped or was_clipped_w
                                    if clipped_w:
                                        kept_rw.append(clipped_w)
                            else:
                                kept_rw.append(w)
                        rcpt['locator_warnings'] = kept_rw
                if (seg_notes_set or not seg_notes_verified) and isinstance(container.get('warnings'), list):
                    updated_warnings: list[Any] = []
                    for w in container['warnings']:
                        if self._is_segment_note_warning(w, seg_notes_set, provenance_verified=seg_notes_verified):
                            if remaining <= 0:
                                any_clipped = True
                            else:
                                clipped_w, was_clipped_w = truncate_excerpt(w, remaining)
                                remaining = max(0, remaining - len(clipped_w))
                                any_clipped = any_clipped or was_clipped_w
                                if clipped_w:
                                    updated_warnings.append(clipped_w)
                        else:
                            updated_warnings.append(w)
                    container['warnings'] = updated_warnings

            _clip_cite_container(result)

            components = result.get('component_citations')
            if isinstance(components, list):
                for comp in components:
                    if isinstance(comp, dict):
                        _clip_cite_container(comp)

        if any_clipped and source_policy.bound_reason:
            warnings = list(result.get('warnings') or [])
            note = (
                f'Segment citation excerpt text was omitted on this bounded source: {source_policy.bound_reason}'
                if segment_requested
                else f'Citation quotation/excerpt text was bounded: {source_policy.bound_reason}'
            )
            if note not in warnings:
                warnings.append(note)
            result['warnings'] = warnings

        result['bounded'] = True
        result['bound_reason'] = source_policy.bound_reason
        result['bound_scope'] = source_policy.bound_scope
        result['source_permission'] = source_policy.source_permission
        result['max_excerpt_chars'] = max_chars
        return result

    _ZOTERO_STATIC_WARNINGS: frozenset[str] = frozenset({
        'Catalog authors retain their supplied name order. Verify structured names before academic submission.',
        'Catalog editors retain their supplied name order. Verify structured names before academic submission.',
        'Catalog translators retain their supplied name order. Verify structured names before academic submission.',
        'One or more local source files for this book are currently unavailable on disk.',
        'No structured bibliography correction is recorded for this work; catalog details are unverified candidates, not verified bibliographic data.',
    })
    _ZOTERO_SAFE_NOTE_PREFIXES: tuple[str, ...] = (
        'Reading Room passage ID:',
        'Reading Room selection ID:',
        'Reading Room unit ID:',
        'Reading Room section ID:',
        'Reading Room work ID:',
        'Reading Room segment ID:',
        'Reading Room edition:',
        'Reading Room cited page:',
        'Reading Room unverified page locator',
        'Reading Room containing-book DOI',
        'Reading Room unverified DOI',
        'Reading Room unverified URL',
        'Reading Room verification:',
        'Reading Room locator rung:',
        'Reading Room source extent:',
    )

    @classmethod
    def _is_static_zotero_warning(cls, warning: Any) -> bool:
        if not isinstance(warning, str) or not warning:
            return False
        if warning in cls._ZOTERO_STATIC_WARNINGS or cls._is_static_citation_warning(warning):
            return True
        if (
            warning.startswith('This target contains ')
            and warning.endswith(' separately credited components exported as separate CSL-JSON items; their credits were not merged.')
        ):
            return True
        return False

    def _apply_zotero_pointer_mode(
        self,
        raw: dict[str, Any],
        source_policy: SourcePolicyDecision,
    ) -> dict[str, Any]:
        result = copy.deepcopy(raw)
        target = result.get('export') if isinstance(result.get('export'), dict) else result
        self._extract_embedded_warning_notes(target, strip=True)
        if target is not result:
            self._extract_embedded_warning_notes(result, strip=True)

        work_id = source_policy.work_id
        raw_scope = str(target.get('target_scope') or '').strip()
        raw_tid = str(target.get('target_id') or '').strip()
        section_id = str(target.get('section_id') or '').strip() or None
        if raw_scope in ('passage', 'segment') and raw_tid:
            ptr_scope: PointerScope = 'passage'
            ptr_tid = raw_tid
            pid_arg: str | None = raw_tid
            uid_arg: str | None = None
            sid_arg: str | None = None
        elif raw_scope == 'unit' and raw_tid:
            ptr_scope = 'unit'
            ptr_tid = raw_tid
            pid_arg, uid_arg, sid_arg = None, raw_tid, None
        elif raw_scope == 'selection' and raw_tid:
            ptr_scope = 'selection'
            ptr_tid = raw_tid
            pid_arg, uid_arg, sid_arg = None, None, raw_tid
        elif raw_scope == 'section' and raw_tid:
            ptr_scope = 'section'
            ptr_tid = raw_tid
            pid_arg, uid_arg, sid_arg = None, None, None
            section_id = raw_tid
        else:
            ptr_scope = 'work'
            ptr_tid = work_id
            pid_arg, uid_arg, sid_arg = None, None, None

        pointer = self._mint_pointer(
            scope=ptr_scope,
            target_id=ptr_tid,
            work_id=work_id,
            decision=source_policy,
            passage_id=pid_arg,
            unit_id=uid_arg,
            section_id=section_id,
            selection_id=sid_arg,
        )

        if source_policy.pointer_only:
            body_index = self._work_body_index(work_id)
            work_bib = self._work_bib_summary(work_id)
            work_title_norm = work_bib['title'].casefold()

            unverified = target.get('unverified_fields')
            if isinstance(unverified, list):
                for item in unverified:
                    if isinstance(item, dict) and isinstance(item.get('evidence'), str):
                        item['evidence'] = ''
            provenance = target.get('provenance')
            if isinstance(provenance, dict):
                for val in provenance.values():
                    if isinstance(val, dict):
                        if 'evidence' in val and isinstance(val['evidence'], str):
                            val['evidence'] = ''
                        else:
                            for nested in val.values():
                                if isinstance(nested, dict) and isinstance(nested.get('evidence'), str):
                                    nested['evidence'] = ''

            if isinstance(target.get('warnings'), list):
                target['warnings'] = [w for w in target['warnings'] if self._is_static_zotero_warning(w)]

            def _clean_note_lines(text_val: str) -> str:
                kept: list[str] = []
                for line in text_val.splitlines():
                    stripped_line = line.strip()
                    if not stripped_line:
                        continue
                    if stripped_line.startswith('Reading Room warning: '):
                        body = stripped_line[len('Reading Room warning: '):]
                        if self._is_static_zotero_warning(body):
                            kept.append(stripped_line)
                        continue
                    if stripped_line.startswith('Reading Room locator: '):
                        safe_disp = str(pointer['locator'].get('display') or '').strip()
                        if safe_disp:
                            status_suffix = ''
                            m_tail = re.search(r'\(([^()]+)\)\s*$', stripped_line)
                            if m_tail:
                                status_suffix = f' ({m_tail.group(1)})'
                            kept.append(f'Reading Room locator: {safe_disp}{status_suffix}')
                        continue
                    if stripped_line.startswith(self._ZOTERO_SAFE_NOTE_PREFIXES):
                        if body_index is not None and body_index.overlaps(stripped_line):
                            continue
                        kept.append(stripped_line)
                return '\n'.join(kept)

            filename_needs_reset = False
            if isinstance(target.get('items'), list):
                for item in target['items']:
                    if not isinstance(item, dict):
                        continue
                    for drop_key in ('abstract', 'annote'):
                        item.pop(drop_key, None)
                    if isinstance(item.get('note'), str):
                        item['note'] = _clean_note_lines(item['note'])
                    is_chapter = item.get('type') != 'book' or (
                        isinstance(item.get('title'), str)
                        and work_title_norm
                        and item['title'].strip().casefold() != work_title_norm
                    )
                    if is_chapter:
                        for tkey in ('title', 'title-short'):
                            if isinstance(item.get(tkey), str) and item[tkey].strip():
                                safe_t, t_changed = sanitize_pointer_heading(
                                    item[tkey],
                                    body_index=body_index,
                                    require_body_index=True,
                                )
                                if t_changed:
                                    filename_needs_reset = True
                                item[tkey] = safe_t

            if isinstance(target.get('zotero_items'), list):
                for zitem in target['zotero_items']:
                    if not isinstance(zitem, dict):
                        continue
                    zitem.pop('abstractNote', None)
                    if isinstance(zitem.get('extra'), str):
                        zitem['extra'] = _clean_note_lines(zitem['extra'])
                    is_chapter = zitem.get('itemType') != 'book' or (
                        isinstance(zitem.get('title'), str)
                        and work_title_norm
                        and zitem['title'].strip().casefold() != work_title_norm
                    )
                    if is_chapter:
                        for tkey in ('title', 'shortTitle'):
                            if isinstance(zitem.get(tkey), str) and zitem[tkey].strip():
                                safe_t, t_changed = sanitize_pointer_heading(
                                    zitem[tkey],
                                    body_index=body_index,
                                    require_body_index=True,
                                )
                                if t_changed:
                                    filename_needs_reset = True
                                zitem[tkey] = safe_t

            if isinstance(target.get('filename'), str):
                fn_check, fn_changed = sanitize_pointer_heading(
                    target['filename'].replace('-', ' ').replace('_', ' '),
                    body_index=body_index,
                    require_body_index=True,
                )
                if filename_needs_reset or fn_changed or not fn_check:
                    target['filename'] = f"{pointer['handle']}.csl.json"

            for container in (result, target) if target is not result else (result,):
                self._sanitize_pointer_heading_fields(container, body_index=body_index)
                self._sanitize_pointer_attribution_fields(container, body_index=body_index)
                if isinstance(container.get('quotation_receipt'), dict):
                    self._sanitize_pointer_heading_fields(container['quotation_receipt'], body_index=body_index)
                    self._sanitize_pointer_attribution_fields(container['quotation_receipt'], body_index=body_index)
                self._strip_in_app_private_paths(container)
                container['dispatch_mode'] = DISPATCH_MODE_IN_APP_POINTER
                container['pointer_only'] = True
                container['handle'] = pointer['handle']
                container['passage_pointer'] = pointer
                container['bounded'] = True
                container['bound_reason'] = source_policy.bound_reason
                container['bound_scope'] = source_policy.bound_scope
                container['source_permission'] = source_policy.source_permission
                container['max_excerpt_chars'] = 0
                container['max_excerpt_blocks'] = 0
            return result

        # External AI allowed in pointer mode: apply size-bounded Zotero pass without mutating dispatch_mode.
        bounded = self._apply_zotero_bounds_core(raw, source_policy)
        b_target = bounded.get('export') if isinstance(bounded.get('export'), dict) else bounded
        for container in (bounded, b_target) if b_target is not bounded else (bounded,):
            self._strip_in_app_private_paths(container)
            container['dispatch_mode'] = DISPATCH_MODE_IN_APP_POINTER
            container['pointer_only'] = False
            container['handle'] = pointer['handle']
            container['passage_pointer'] = pointer
        return bounded

    def apply_zotero_bounds(
        self,
        raw: dict[str, Any],
        source_policy: SourcePolicyDecision,
    ) -> dict[str, Any]:
        """Keep Zotero CSL-JSON bibliographic records intact while enforcing excerpt or pointer bounds."""
        if self.is_pointer_mode:
            return self._apply_zotero_pointer_mode(raw, source_policy)
        return self._apply_zotero_bounds_core(raw, source_policy)

    def _apply_zotero_bounds_core(
        self,
        raw: dict[str, Any],
        source_policy: SourcePolicyDecision,
    ) -> dict[str, Any]:
        """Shared bounded-excerpt Zotero enforcement (used by CLI mode and External AI pointer mode)."""
        result = copy.deepcopy(raw)
        target = result.get('export') if isinstance(result.get('export'), dict) else result
        embedded_notes, has_embedded = self._extract_embedded_warning_notes(target, strip=True)
        if target is not result:
            top_notes, top_has = self._extract_embedded_warning_notes(result, strip=True)
            embedded_notes.update(top_notes)
            has_embedded = has_embedded or top_has

        if not source_policy.excerpt_bounded:
            result['bounded'] = False
            result['bound_reason'] = None
            result['bound_scope'] = 'none'
            result['source_permission'] = source_policy.source_permission
            if target is not result:
                target['bounded'] = False
                target['bound_reason'] = None
                target['bound_scope'] = 'none'
                target['source_permission'] = source_policy.source_permission
            return result

        if has_embedded:
            seg_notes_set = embedded_notes
            seg_notes_verified = True
        else:
            candidate_pids: set[str] = set()
            if target.get('target_scope') in ('passage', 'segment') and isinstance(target.get('target_id'), str):
                candidate_pids.add(target['target_id'].strip())
            if isinstance(target.get('items'), list):
                for item in target['items']:
                    if isinstance(item, dict) and isinstance(item.get('note'), str):
                        for line in item['note'].splitlines():
                            if line.startswith('Reading Room passage ID:'):
                                pid = line.partition(':')[2].strip()
                                if pid:
                                    candidate_pids.add(pid)
            seg_notes_set = set(embedded_notes)
            seg_notes_verified = True
            for pid in candidate_pids:
                pid_notes, pid_ok = self._passage_segment_notes(pid)
                seg_notes_set.update(pid_notes)
                if not pid_ok:
                    seg_notes_verified = False

        max_chars = source_policy.max_excerpt_chars
        remaining = max_chars

        def _clip_ev(obj: dict[str, Any]) -> None:
            nonlocal remaining
            val = obj.get('evidence')
            if not isinstance(val, str) or remaining is None:
                return
            if remaining <= 0:
                obj['evidence'] = ''
                return
            clipped, _ = truncate_excerpt(val, remaining)
            obj['evidence'] = clipped
            remaining = max(0, remaining - len(clipped))

        unverified = target.get('unverified_fields')
        if isinstance(unverified, list):
            for item in unverified:
                if isinstance(item, dict):
                    _clip_ev(item)
        provenance = target.get('provenance')
        if isinstance(provenance, dict):
            for val in provenance.values():
                if isinstance(val, dict):
                    if 'evidence' in val:
                        _clip_ev(val)
                    else:
                        for nested in val.values():
                            if isinstance(nested, dict):
                                _clip_ev(nested)

        def _is_seg_note(text_val: str) -> bool:
            if not seg_notes_set and seg_notes_verified:
                return False
            if self._is_segment_note_warning(text_val, seg_notes_set, provenance_verified=seg_notes_verified):
                return True
            if seg_notes_set:
                return any(
                    text_val == note[:400] or (len(text_val) > 10 and note.startswith(text_val.rstrip('…')))
                    for note in seg_notes_set
                )
            return False

        if isinstance(target.get('warnings'), list):
            kept_warnings: list[Any] = []
            for w in target['warnings']:
                if isinstance(w, str) and _is_seg_note(w):
                    if remaining is None:
                        kept_warnings.append(w)
                    elif remaining > 0:
                        clipped_w, _ = truncate_excerpt(w, remaining)
                        remaining = max(0, remaining - len(clipped_w))
                        if clipped_w:
                            kept_warnings.append(clipped_w)
                else:
                    kept_warnings.append(w)
            target['warnings'] = kept_warnings

        def _strip_note_block(text_val: str) -> str:
            kept_lines: list[str] = []
            for line in text_val.splitlines():
                if line.startswith('Reading Room warning: '):
                    body = line[len('Reading Room warning: '):]
                    if _is_seg_note(body):
                        continue
                kept_lines.append(line)
            return '\n'.join(kept_lines)

        if seg_notes_set or not seg_notes_verified:
            if isinstance(target.get('items'), list):
                for item in target['items']:
                    if isinstance(item, dict) and isinstance(item.get('note'), str):
                        item['note'] = _strip_note_block(item['note'])
            if isinstance(target.get('zotero_items'), list):
                for zitem in target['zotero_items']:
                    if isinstance(zitem, dict) and isinstance(zitem.get('extra'), str):
                        zitem['extra'] = _strip_note_block(zitem['extra'])

        for container in (result, target) if target is not result else (result,):
            container['bounded'] = True
            container['bound_reason'] = source_policy.bound_reason
            container['bound_scope'] = source_policy.bound_scope
            container['source_permission'] = source_policy.source_permission
            container['max_excerpt_chars'] = max_chars
        return result

    def _apply_snippet_bounds(
        self,
        hit: dict[str, Any],
        decision: SourcePolicyDecision,
        *,
        work_used_chars: dict[str, int],
        work_used_blocks: dict[str, int] | None = None,
    ) -> tuple[dict[str, Any], bool]:
        item = copy.deepcopy(hit)
        work_id = decision.work_id
        item['source_permission'] = decision.source_permission
        snippet_bounded = decision.excerpt_bounded and (
            decision.max_excerpt_chars is not None or decision.max_excerpt_blocks is not None
        )
        item['bounded'] = snippet_bounded
        item['bound_reason'] = decision.bound_reason if snippet_bounded else None
        item['bound_scope'] = decision.bound_scope if snippet_bounded else 'none'
        item['max_excerpt_chars'] = decision.max_excerpt_chars if snippet_bounded else None

        if snippet_bounded:
            raw_text = str(item.get('text') or '')
            used = work_used_chars.get(work_id, 0)
            remaining = (
                max(0, decision.max_excerpt_chars - used)
                if decision.max_excerpt_chars is not None
                else None
            )
            blocks_remaining = (
                max(0, decision.max_excerpt_blocks - work_used_blocks.get(work_id, 0))
                if (work_used_blocks is not None and decision.max_excerpt_blocks is not None)
                else None
            )
            if (remaining is not None and remaining <= 0) or (blocks_remaining is not None and blocks_remaining <= 0):
                item['text'] = ''
                self._bound_notes_and_segments(item, 0)
                if 'excerpt_start' in item:
                    item['excerpt_start'] = None
                if 'excerpt_end' in item:
                    item['excerpt_end'] = None
                if 'source_ranges' in item:
                    item['source_ranges'] = []
                if 'read_url' in item:
                    item['read_url'] = self._strip_read_url_match_params(item['read_url'])
                if decision.bound_reason:
                    item['bound_reason'] = (
                        f'{decision.bound_reason} Cumulative excerpt budget for this source in this search was reached; '
                        'locator and heading metadata are retained without additional body text.'
                    )
            else:
                resolved_ranges = (
                    self._resolve_hit_source_ranges(item, work_id)
                    if blocks_remaining is not None
                    else (
                        item.get('source_ranges')
                        if isinstance(item.get('source_ranges'), list)
                        else None
                    )
                )
                valid_ranges = (
                    [
                        r
                        for r in resolved_ranges
                        if isinstance(r, dict)
                        and isinstance(r.get('block_id'), str)
                        and r['block_id']
                        and is_strict_int(r.get('start'))
                        and is_strict_int(r.get('end'))
                        and abs(r['end'] - r['start']) > 0
                    ]
                    if isinstance(resolved_ranges, list)
                    else []
                )
                distinct_block_ids = list(dict.fromkeys(r['block_id'] for r in valid_ranges))
                excerpt_start = item.get('excerpt_start')
                excerpt_end = item.get('excerpt_end')
                has_coords = is_strict_int(excerpt_start) and is_strict_int(excerpt_end) and excerpt_end > excerpt_start
                expected_span = (excerpt_end - excerpt_start) if has_coords else None
                total_range_span = (
                    sum(abs(r['end'] - r['start']) for r in valid_ranges) + 2 * max(0, len(valid_ranges) - 1)
                    if valid_ranges
                    else None
                )

                def _strip_display_ellipses(text: str) -> tuple[str, str]:
                    has_lead = False
                    if text.startswith('…'):
                        if has_coords:
                            has_lead = int(excerpt_start) > 0
                        elif total_range_span is not None:
                            has_lead = len(text) > total_range_span
                    lead_str = '…' if has_lead else ''
                    inner = text[1:] if has_lead else text
                    if inner.endswith('…'):
                        if expected_span is not None:
                            if len(inner) == expected_span + 1:
                                inner = inner[:-1]
                        elif total_range_span is not None and len(inner) > total_range_span:
                            inner = inner[:-1]
                    return lead_str, inner

                working_text = raw_text
                active_ranges = valid_ranges
                block_was_clipped = False
                if blocks_remaining is not None and raw_text and not valid_ranges:
                    # Unresolvable block boundaries on a block-capped work: fail closed.
                    block_was_clipped = True
                    working_text = ''
                    active_ranges = []
                    if 'excerpt_start' in item:
                        item['excerpt_start'] = None
                    if 'excerpt_end' in item:
                        item['excerpt_end'] = None
                    if 'source_ranges' in item:
                        item['source_ranges'] = []
                    if 'read_url' in item:
                        item['read_url'] = self._strip_read_url_match_params(item['read_url'])
                elif blocks_remaining is not None and len(distinct_block_ids) > blocks_remaining:
                    block_was_clipped = True
                    allowed_ids = set(distinct_block_ids[:blocks_remaining])
                    kept_ranges = [r for r in valid_ranges if r['block_id'] in allowed_ids]
                    lead, body = _strip_display_ellipses(raw_text)
                    lead_nl = len(body) - len(body.lstrip('\n'))
                    trimmed_body = body[lead_nl:]
                    kept_len = sum(abs(r['end'] - r['start']) for r in kept_ranges) + 2 * max(0, len(kept_ranges) - 1)
                    reconcilable = (
                        bool(kept_ranges)
                        and kept_len <= len(trimmed_body)
                        and (kept_len == len(trimmed_body) or trimmed_body[kept_len : kept_len + 2] == '\n\n')
                    )
                    if reconcilable:
                        working_text = lead + body[: lead_nl + kept_len]
                        active_ranges = kept_ranges
                        if 'source_ranges' in item:
                            item['source_ranges'] = copy.deepcopy(kept_ranges)
                        if has_coords:
                            item['excerpt_end'] = min(excerpt_end, excerpt_start + lead_nl + kept_len)
                        if 'read_url' in item:
                            item['read_url'] = self._strip_read_url_match_params(item['read_url'])
                    else:
                        working_text = ''
                        active_ranges = []
                        if 'excerpt_start' in item:
                            item['excerpt_start'] = None
                        if 'excerpt_end' in item:
                            item['excerpt_end'] = None
                        if 'source_ranges' in item:
                            item['source_ranges'] = []
                        if 'read_url' in item:
                            item['read_url'] = self._strip_read_url_match_params(item['read_url'])

                if remaining is not None:
                    clipped, char_was_clipped = truncate_excerpt(working_text, remaining)
                else:
                    clipped, char_was_clipped = working_text, False
                item['text'] = clipped
                used_text_chars = len(clipped)
                used_notes_chars = 0
                if remaining is not None:
                    used_notes_chars = self._bound_notes_and_segments(item, max(0, remaining - used_text_chars))
                work_used_chars[work_id] = used + used_text_chars + used_notes_chars

                if work_used_blocks is not None and clipped:
                    if active_ranges:
                        surv_lead = '…' if (has_coords and int(excerpt_start) > 0 and clipped.startswith('…')) else ''
                        surv_body = clipped[1:] if surv_lead else clipped
                        if char_was_clipped and surv_body.endswith('…'):
                            surv_body = surv_body[:-1]
                        elif not char_was_clipped and not block_was_clipped and surv_body.endswith('…'):
                            if expected_span is not None and len(surv_body) == expected_span + 1:
                                surv_body = surv_body[:-1]
                        surv_body = surv_body.lstrip('\n')
                        covered_ids: list[str] = []
                        pos = 0
                        for idx, rng in enumerate(active_ranges):
                            if pos >= len(surv_body):
                                break
                            if rng['block_id'] not in covered_ids:
                                covered_ids.append(rng['block_id'])
                            pos += abs(rng['end'] - rng['start']) + (2 if idx < len(active_ranges) - 1 else 0)
                        returned_blocks = len(covered_ids) if covered_ids else 1
                    else:
                        returned_blocks = 1
                    work_used_blocks[work_id] = work_used_blocks.get(work_id, 0) + returned_blocks

                if char_was_clipped:
                    if has_coords:
                        surv_lead_len = 1 if (int(excerpt_start) > 0 and clipped.startswith('…')) else 0
                        trail_len = 1 if clipped.endswith('…') else 0
                        pre_ellipsis = max(0, len(clipped) - surv_lead_len - trail_len)
                        item['excerpt_end'] = min(excerpt_end, excerpt_start + max(1, pre_ellipsis))
                    if 'source_ranges' in item:
                        item['source_ranges'] = []
                    if 'read_url' in item:
                        item['read_url'] = self._strip_read_url_match_params(item['read_url'])
                elif block_was_clipped and 'read_url' in item:
                    item['read_url'] = self._strip_read_url_match_params(item['read_url'])
        return item, snippet_bounded

    def _apply_search_pointer_mode(
        self,
        raw: dict[str, Any],
        *,
        query: str = '',
        with_context: bool = False,
        context_passages: int = DEFAULT_CONTEXT_PASSAGES,
        hit_max_chars: int = DEFAULT_HIT_CHARS,
        total_chars: int = DEFAULT_TOTAL_CHARS,
    ) -> dict[str, Any]:
        result = copy.deepcopy(raw)
        pending_targets: list[dict[str, Any]] = []
        work_used_chars: dict[str, int] = {}
        work_used_blocks: dict[str, int] = {}
        work_returned_block_ids: dict[str, set[str]] = {}
        any_bounded = False
        any_pointer_only = False
        bound_reasons: list[str] = []

        clamped_total = min(
            max(1, int(total_chars)) if with_context else self.in_app_search_total_chars,
            self.in_app_search_total_chars,
        )
        per_hit_cap = min(
            max(1, int(hit_max_chars)) if with_context else self.in_app_search_hit_max_chars,
            self.in_app_search_hit_max_chars,
        )
        remaining_total = clamped_total

        for key in ('direct', 'connections'):
            updated_hits: list[dict[str, Any]] = []
            for raw_hit in result.get(key) or []:
                if not isinstance(raw_hit, dict):
                    continue
                work_id = str(raw_hit.get('work_id') or '')
                decision = self.resolve_source_policy(work_id)
                hit_id = str(raw_hit.get('id') or '').strip()
                section_id = str(raw_hit.get('section_id') or '').strip() or None
                unit_id = str(raw_hit.get('unit_id') or '').strip() or None
                raw_ranges = raw_hit.get('source_ranges') if isinstance(raw_hit.get('source_ranges'), list) else []
                first_block_id = next(
                    (
                        str(r['block_id'])
                        for r in raw_ranges
                        if isinstance(r, dict) and isinstance(r.get('block_id'), str) and r['block_id'].strip()
                    ),
                    None,
                )

                pointer = self._mint_pointer(
                    scope='passage' if hit_id else 'work',
                    target_id=hit_id or work_id,
                    work_id=work_id,
                    decision=decision,
                    heading=raw_hit.get('heading'),
                    raw_locator=raw_hit.get('locator') if isinstance(raw_hit.get('locator'), dict) else None,
                    fallback_title=str(raw_hit.get('title') or ''),
                    fallback_creator=str(raw_hit.get('attribution') or ''),
                    fallback_edition=raw_hit.get('edition'),
                    passage_id=hit_id or None,
                    unit_id=unit_id,
                    section_id=section_id,
                    block_id=first_block_id,
                    pending_targets=pending_targets,
                )

                if decision.pointer_only:
                    any_bounded = True
                    any_pointer_only = True
                    if decision.bound_reason and decision.bound_reason not in bound_reasons:
                        bound_reasons.append(decision.bound_reason)
                    reason_text = (
                        'Direct match (Local only — wording withheld; open passage pointer locally to read).'
                        if key == 'direct'
                        else 'Possible connection (Local only — wording withheld; open passage pointer locally to inspect).'
                    )
                    clean_hit: dict[str, Any] = {
                        'id': hit_id,
                        'work_id': work_id,
                        'section_id': section_id,
                        **({'unit_id': unit_id} if unit_id else {}),
                        'handle': pointer['handle'],
                        'passage_pointer': pointer,
                        'pointer_only': True,
                        'title': pointer['source']['title'],
                        'creator': pointer['source']['creator'],
                        'creators': pointer['source']['creators'],
                        'edition': pointer['source'].get('edition'),
                        'heading': pointer['heading'],
                        'heading_withheld': pointer['heading_withheld'],
                        'locator': pointer['locator'],
                        'text': '',
                        'score': raw_hit.get('score', 0),
                        'match_kind': raw_hit.get('match_kind') or ('direct' if key == 'direct' else 'connection'),
                        'reason': reason_text,
                        'limitations': self._filter_static_warnings(raw_hit.get('limitations')),
                        'text_type': raw_hit.get('text_type', 'unknown'),
                        'text_types': list(raw_hit.get('text_types') or [raw_hit.get('text_type', 'unknown')]),
                        'text_type_status': raw_hit.get('text_type_status', 'unknown'),
                        'bounded': True,
                        'bound_reason': decision.bound_reason,
                        'bound_scope': decision.bound_scope,
                        'source_permission': decision.source_permission,
                        'max_excerpt_chars': 0,
                        'max_excerpt_blocks': 0,
                    }
                    if with_context:
                        clean_hit['context'] = {
                            'before': '',
                            'passage': '',
                            'after': '',
                            'chars': 0,
                            'section': pointer['heading'],
                            'location': str(pointer['locator'].get('display') or ''),
                            'truncated': True,
                            'offset': 0,
                            'previous_offset': None,
                            'next_offset': None,
                            'previous_passage': None,
                            'next_passage': None,
                            'warnings': [decision.bound_reason] if decision.bound_reason else [],
                            'bounded': True,
                            'pointer_only': True,
                            'handle': pointer['handle'],
                            'passage_pointer': pointer,
                            'bound_reason': decision.bound_reason,
                            'bound_scope': decision.bound_scope,
                            'source_permission': decision.source_permission,
                            'max_excerpt_chars': 0,
                            'max_excerpt_blocks': 0,
                        }
                        try:
                            try:
                                raw_full_cite = self.lib.cite(hit_id, _include_warning_provenance=True)
                            except TypeError as exc:
                                if '_include_warning_provenance' not in str(exc):
                                    raise
                                raw_full_cite = self.lib.cite(hit_id)
                            bounded_full_cite = self._apply_cite_pointer_mode(
                                raw_full_cite,
                                decision,
                                passage_id=hit_id,
                                pending_targets=pending_targets,
                            )
                            clean_hit['citation'] = self._project_pointer_citation_summary(bounded_full_cite)
                        except ValueError as exc:
                            clean_hit['citation'] = None
                            clean_hit['citation_error'] = str(exc)
                    updated_hits.append(clean_hit)
                    continue

                # External AI allowed hit in pointer mode: enforce per-hit, total, and project policy caps.
                any_bounded = True
                if decision.bound_reason and decision.bound_reason not in bound_reasons:
                    bound_reasons.append(decision.bound_reason)
                hit = copy.deepcopy(raw_hit)
                self._strip_in_app_private_paths(hit)
                hit['pointer_only'] = False
                hit['handle'] = pointer['handle']
                hit['passage_pointer'] = pointer
                hit['source_permission'] = decision.source_permission
                hit['bound_scope'] = decision.bound_scope
                hit['bounded'] = True
                hit['bound_reason'] = decision.bound_reason

                used_before = work_used_chars.get(work_id, 0)
                work_remaining = (
                    max(0, decision.max_excerpt_chars - used_before)
                    if decision.max_excerpt_chars is not None
                    else remaining_total
                )
                hit_allowance = min(per_hit_cap, remaining_total, work_remaining)
                hit['max_excerpt_chars'] = hit_allowance
                hit['max_excerpt_blocks'] = decision.max_excerpt_blocks

                if not with_context:
                    if hit_allowance <= 0:
                        hit['text'] = ''
                        self._bound_notes_and_segments(hit, 0)
                    else:
                        if decision.navigation_restricted:
                            narrow_decision = SourcePolicyDecision(
                                work_id=decision.work_id,
                                source_permission=decision.source_permission,
                                source_origin=decision.source_origin,
                                source_origin_label=decision.source_origin_label,
                                source_reason=decision.source_reason,
                                excerpt_bounded=True,
                                max_excerpt_chars=used_before + hit_allowance,
                                max_excerpt_blocks=decision.max_excerpt_blocks,
                                bound_reason=decision.bound_reason,
                                bound_scope=decision.bound_scope,
                                override_allowed=decision.override_allowed,
                                pointer_only=False,
                                navigation_restricted=True,
                            )
                            hit, _ = self._apply_snippet_bounds(
                                hit,
                                narrow_decision,
                                work_used_chars=work_used_chars,
                                work_used_blocks=work_used_blocks,
                            )
                            self._strip_in_app_private_paths(hit)
                            hit['pointer_only'] = False
                            hit['handle'] = pointer['handle']
                            hit['passage_pointer'] = pointer
                            consumed = max(0, work_used_chars.get(work_id, 0) - used_before)
                            remaining_total = max(0, remaining_total - consumed)
                        else:
                            clipped_text, _ = truncate_excerpt(str(hit.get('text') or ''), hit_allowance)
                            hit['text'] = clipped_text
                            used_notes = self._bound_notes_and_segments(hit, max(0, hit_allowance - len(clipped_text)))
                            consumed = len(clipped_text) + used_notes
                            work_used_chars[work_id] = used_before + consumed
                            remaining_total = max(0, remaining_total - consumed)
                    updated_hits.append(hit)
                    continue

                # with_context=True on External AI allowed hit
                used_blocks_before = work_used_blocks.get(work_id, 0)
                work_blocks_remaining = (
                    max(0, decision.max_excerpt_blocks - used_blocks_before)
                    if decision.max_excerpt_blocks is not None
                    else None
                )
                hit_rem = hit_allowance
                if hit_rem <= 0 or (work_blocks_remaining is not None and work_blocks_remaining <= 0):
                    hit['text'] = ''
                    self._bound_notes_and_segments(hit, 0)
                    hit['context'] = None
                    hit['context_omitted'] = 'The in-app request size budget was used by earlier results.'
                elif decision.navigation_restricted:
                    try:
                        raw_reading = self.lib.read(
                            hit_id,
                            context=0,
                            offset=0,
                            max_chars=max(MIN_HIT_CHARS, min(hit_rem, 45_000)),
                        )
                        bounded_reading = self._apply_read_pointer_mode(
                            raw_reading,
                            decision,
                            max_chars_override=hit_rem,
                            max_blocks_override=work_blocks_remaining,
                        )
                        passage_text = str(bounded_reading['passage'].get('text') or '')
                        hit['text'] = passage_text
                        hit['context'] = {
                            'before': '',
                            'passage': passage_text,
                            'after': '',
                            'chars': len(passage_text),
                            'section': str(bounded_reading.get('section', {}).get('title') or ''),
                            'location': str(pointer['locator'].get('display') or ''),
                            'truncated': bool(bounded_reading.get('truncated', False)),
                            'offset': 0,
                            'previous_offset': None,
                            'next_offset': None,
                            'previous_passage': None,
                            'next_passage': None,
                            'warnings': list(bounded_reading.get('warnings') or []),
                            'bounded': True,
                            'pointer_only': False,
                            'handle': pointer['handle'],
                            'bound_reason': decision.bound_reason,
                            'bound_scope': decision.bound_scope,
                            'source_permission': decision.source_permission,
                            'max_excerpt_chars': hit_allowance,
                            'max_excerpt_blocks': work_blocks_remaining,
                        }
                        # Deduct passage_text once (shared between hit['text'] and context['passage']) + notes.
                        consumed_ctx = len(passage_text)
                        hit_rem = max(0, hit_rem - consumed_ctx)
                        remaining_total = max(0, remaining_total - consumed_ctx)
                        work_used_chars[work_id] = work_used_chars.get(work_id, 0) + consumed_ctx
                        used_hit_notes = self._bound_notes_and_segments(hit, min(hit_rem, remaining_total))
                        hit_rem = max(0, hit_rem - used_hit_notes)
                        work_used_chars[work_id] = work_used_chars.get(work_id, 0) + used_hit_notes
                        remaining_total = max(0, remaining_total - used_hit_notes)
                        returned_blocks = bounded_reading.get('blocks') or []
                        work_used_blocks[work_id] = used_blocks_before + (
                            len(returned_blocks) if returned_blocks else (1 if passage_text else 0)
                        )
                        returned_ids = work_returned_block_ids.setdefault(work_id, set())
                        for blk_obj in returned_blocks:
                            if isinstance(blk_obj, dict) and isinstance(blk_obj.get('id'), str) and blk_obj['id']:
                                returned_ids.add(blk_obj['id'])
                    except ValueError as exc:
                        clipped_text, _ = truncate_excerpt(str(hit.get('text') or ''), min(hit_rem, remaining_total))
                        hit['text'] = clipped_text
                        hit_rem = max(0, hit_rem - len(clipped_text))
                        work_used_chars[work_id] = work_used_chars.get(work_id, 0) + len(clipped_text)
                        remaining_total = max(0, remaining_total - len(clipped_text))
                        used_hit_notes = self._bound_notes_and_segments(hit, min(hit_rem, remaining_total))
                        hit_rem = max(0, hit_rem - used_hit_notes)
                        work_used_chars[work_id] = work_used_chars.get(work_id, 0) + used_hit_notes
                        remaining_total = max(0, remaining_total - used_hit_notes)
                        hit['context'] = None
                        clipped_err, _ = truncate_excerpt(str(exc), min(hit_rem, remaining_total))
                        hit['context_error'] = clipped_err
                        hit_rem = max(0, hit_rem - len(clipped_err))
                        work_used_chars[work_id] = work_used_chars.get(work_id, 0) + len(clipped_err)
                        remaining_total = max(0, remaining_total - len(clipped_err))
                elif hit_rem < MIN_HIT_CHARS:
                    clipped_text, _ = truncate_excerpt(str(hit.get('text') or ''), min(hit_rem, remaining_total))
                    hit['text'] = clipped_text
                    hit_rem = max(0, hit_rem - len(clipped_text))
                    work_used_chars[work_id] = work_used_chars.get(work_id, 0) + len(clipped_text)
                    remaining_total = max(0, remaining_total - len(clipped_text))
                    used_hit_notes = self._bound_notes_and_segments(hit, min(hit_rem, remaining_total))
                    hit_rem = max(0, hit_rem - used_hit_notes)
                    work_used_chars[work_id] = work_used_chars.get(work_id, 0) + used_hit_notes
                    remaining_total = max(0, remaining_total - used_hit_notes)
                    hit['context'] = None
                    hit['context_omitted'] = 'The in-app request size budget was used by earlier results.'
                else:
                    try:
                        offset = _context_offset(hit, query, hit_rem)
                        ctx_payload = source_context(
                            self.lib,
                            hit_id,
                            context=context_passages,
                            max_chars=hit_rem,
                            offset=offset,
                        )
                        end = ctx_payload['next_offset']
                        if end is not None:
                            anchor = _context_anchor(hit, query)
                            if end <= anchor:
                                ctx_payload = source_context(
                                    self.lib,
                                    hit_id,
                                    context=context_passages,
                                    max_chars=hit_rem,
                                    offset=max(offset, anchor - 180),
                                )
                        # Ensure before+passage+after + hit snippet + notes stay strictly within hit_rem & remaining_total.
                        ctx_rem = min(hit_rem, remaining_total)
                        for ck in ('passage', 'before', 'after'):
                            raw_c = str(ctx_payload.get(ck) or '')
                            if ctx_rem <= 0:
                                ctx_payload[ck] = ''
                            elif len(raw_c) > ctx_rem:
                                ctx_payload[ck], _ = truncate_excerpt(raw_c, ctx_rem)
                                ctx_rem = 0
                            else:
                                ctx_rem -= len(raw_c)
                        ctx_chars = sum(len(str(ctx_payload.get(ck) or '')) for ck in ('before', 'passage', 'after'))
                        ctx_payload['chars'] = ctx_chars
                        ctx_payload['bounded'] = True
                        ctx_payload['pointer_only'] = False
                        ctx_payload['handle'] = pointer['handle']
                        ctx_payload['bound_reason'] = decision.bound_reason
                        ctx_payload['bound_scope'] = decision.bound_scope
                        ctx_payload['source_permission'] = decision.source_permission
                        self._strip_in_app_private_paths(ctx_payload)
                        hit['context'] = ctx_payload
                        hit_rem = max(0, hit_rem - ctx_chars)
                        work_used_chars[work_id] = work_used_chars.get(work_id, 0) + ctx_chars
                        remaining_total = max(0, remaining_total - ctx_chars)

                        snip_budget = min(hit_rem, remaining_total)
                        clipped_snip, _ = truncate_excerpt(str(hit.get('text') or ''), snip_budget) if snip_budget > 0 else ('', True)
                        hit['text'] = clipped_snip
                        hit_rem = max(0, hit_rem - len(clipped_snip))
                        work_used_chars[work_id] = work_used_chars.get(work_id, 0) + len(clipped_snip)
                        remaining_total = max(0, remaining_total - len(clipped_snip))

                        used_hit_notes = self._bound_notes_and_segments(hit, min(hit_rem, remaining_total))
                        hit_rem = max(0, hit_rem - used_hit_notes)
                        work_used_chars[work_id] = work_used_chars.get(work_id, 0) + used_hit_notes
                        remaining_total = max(0, remaining_total - used_hit_notes)
                    except ValueError as exc:
                        snip_budget = min(hit_rem, remaining_total)
                        clipped_snip, _ = truncate_excerpt(str(hit.get('text') or ''), snip_budget) if snip_budget > 0 else ('', True)
                        hit['text'] = clipped_snip
                        hit_rem = max(0, hit_rem - len(clipped_snip))
                        work_used_chars[work_id] = work_used_chars.get(work_id, 0) + len(clipped_snip)
                        remaining_total = max(0, remaining_total - len(clipped_snip))
                        used_hit_notes = self._bound_notes_and_segments(hit, min(hit_rem, remaining_total))
                        hit_rem = max(0, hit_rem - used_hit_notes)
                        work_used_chars[work_id] = work_used_chars.get(work_id, 0) + used_hit_notes
                        remaining_total = max(0, remaining_total - used_hit_notes)
                        hit['context'] = None
                        clipped_err, _ = truncate_excerpt(str(exc), min(hit_rem, remaining_total))
                        hit['context_error'] = clipped_err
                        hit_rem = max(0, hit_rem - len(clipped_err))
                        work_used_chars[work_id] = work_used_chars.get(work_id, 0) + len(clipped_err)
                        remaining_total = max(0, remaining_total - len(clipped_err))

                try:
                    try:
                        raw_full_cite = self.lib.cite(hit_id, _include_warning_provenance=True)
                    except TypeError as exc:
                        if '_include_warning_provenance' not in str(exc):
                            raise
                        raw_full_cite = self.lib.cite(hit_id)
                    cite_budget = min(
                        hit_rem,
                        max(0, decision.max_excerpt_chars - work_used_chars.get(work_id, 0))
                        if decision.max_excerpt_chars is not None
                        else remaining_total,
                        remaining_total,
                    )
                    bounded_full_cite = self._apply_cite_pointer_mode(
                        raw_full_cite,
                        decision,
                        max_chars_override=cite_budget,
                        already_returned_block_ids=work_returned_block_ids.get(work_id, set()),
                        passage_id=hit_id,
                        pending_targets=pending_targets,
                    )
                    projected_cite = self._project_pointer_citation_summary(bounded_full_cite)
                    hit['citation'] = projected_cite
                    cite_prose = self._cite_body_chars(projected_cite)
                    hit_rem = max(0, hit_rem - cite_prose)
                    work_used_chars[work_id] = work_used_chars.get(work_id, 0) + cite_prose
                    remaining_total = max(0, remaining_total - cite_prose)
                except ValueError as exc:
                    hit['citation'] = None
                    clipped_cerr, _ = truncate_excerpt(str(exc), min(hit_rem, remaining_total))
                    hit['citation_error'] = clipped_cerr
                    hit_rem = max(0, hit_rem - len(clipped_cerr))
                    work_used_chars[work_id] = work_used_chars.get(work_id, 0) + len(clipped_cerr)
                    remaining_total = max(0, remaining_total - len(clipped_cerr))

                updated_hits.append(hit)
            result[key] = updated_hits

        self._flush_pointer_targets(pending_targets)
        result['dispatch_mode'] = DISPATCH_MODE_IN_APP_POINTER
        result['pointer_only_mode'] = True
        result['has_pointer_only_results'] = any_pointer_only
        result['in_app_budget'] = {
            'total_chars': clamped_total,
            'used_chars': clamped_total - remaining_total,
            'per_hit_chars': per_hit_cap,
        }
        if with_context:
            result['context_budget'] = {
                'total_chars': clamped_total,
                'used_chars': clamped_total - remaining_total,
                'per_hit_chars': per_hit_cap,
                'context_passages': int(context_passages),
            }
        result['bounded'] = any_bounded
        if any_bounded:
            summary_reason = (
                bound_reasons[0]
                if len(bound_reasons) == 1
                else 'Local only search results are returned as passage pointers with zero wording; External AI allowed results are bounded by in-app size limits.'
            )
            result['bound_reason'] = summary_reason
            warnings = list(result.get('warnings') or [])
            if summary_reason not in warnings:
                warnings.append(summary_reason)
            result['warnings'] = warnings
        else:
            result['bound_reason'] = None
        return result

    @staticmethod
    def _project_pointer_citation_summary(bounded_citation: dict[str, Any]) -> dict[str, Any]:
        """Project search-summary citation fields AFTER full pointer-mode sanitization."""
        keep_keys = (
            *CITATION_FIELDS,
            'dispatch_mode',
            'pointer_only',
            'handle',
            'passage_pointer',
            'bounded',
            'bound_reason',
            'bound_scope',
            'source_permission',
            'max_excerpt_chars',
            'max_excerpt_blocks',
        )
        return {k: bounded_citation[k] for k in keep_keys if k in bounded_citation}

    def apply_search_bounds(
        self,
        raw: dict[str, Any],
        *,
        query: str = '',
        with_context: bool = False,
        context_passages: int = DEFAULT_CONTEXT_PASSAGES,
        hit_max_chars: int = DEFAULT_HIT_CHARS,
        total_chars: int = DEFAULT_TOTAL_CHARS,
    ) -> dict[str, Any]:
        """Enforce live per-source and project bounds on `search` (including `--with-context`)."""
        if self.is_pointer_mode:
            return self._apply_search_pointer_mode(
                raw,
                query=query,
                with_context=with_context,
                context_passages=context_passages,
                hit_max_chars=hit_max_chars,
                total_chars=total_chars,
            )
        result = copy.deepcopy(raw)
        work_used_chars: dict[str, int] = {}
        work_used_blocks: dict[str, int] = {}
        work_returned_block_ids: dict[str, set[str]] = {}
        any_bounded = False
        bound_reasons: list[str] = []

        if not with_context:
            for key in ('direct', 'connections'):
                updated_hits: list[dict[str, Any]] = []
                for hit in result.get(key) or []:
                    decision = self.resolve_source_policy(str(hit.get('work_id') or ''))
                    bounded_hit, hit_bounded = self._apply_snippet_bounds(
                        hit,
                        decision,
                        work_used_chars=work_used_chars,
                        work_used_blocks=work_used_blocks,
                    )
                    if hit_bounded:
                        any_bounded = True
                        if decision.bound_reason and decision.bound_reason not in bound_reasons:
                            bound_reasons.append(decision.bound_reason)
                    updated_hits.append(bounded_hit)
                result[key] = updated_hits
        else:
            clamped_total = max(MIN_HIT_CHARS, min(int(total_chars), MAX_TOTAL_CHARS))
            per_hit_cap = max(1, int(hit_max_chars))
            remaining_total = clamped_total
            for key in ('direct', 'connections'):
                updated_hits = []
                for raw_hit in result.get(key) or []:
                    work_id = str(raw_hit.get('work_id') or '')
                    decision = self.resolve_source_policy(work_id)
                    hit = copy.deepcopy(raw_hit)
                    hit['source_permission'] = decision.source_permission
                    hit['bound_scope'] = decision.bound_scope
                    blocks_exhausted_for_cite = False
                    if decision.excerpt_bounded:
                        any_bounded = True
                        if decision.bound_reason and decision.bound_reason not in bound_reasons:
                            bound_reasons.append(decision.bound_reason)
                        hit['bounded'] = True
                        hit['bound_reason'] = decision.bound_reason
                        hit['max_excerpt_chars'] = decision.max_excerpt_chars
                        hit['max_excerpt_blocks'] = decision.max_excerpt_blocks

                        used_before = work_used_chars.get(work_id, 0)
                        work_remaining = (
                            max(0, decision.max_excerpt_chars - used_before)
                            if decision.max_excerpt_chars is not None
                            else None
                        )
                        used_blocks_before = work_used_blocks.get(work_id, 0)
                        work_blocks_remaining = (
                            max(0, decision.max_excerpt_blocks - used_blocks_before)
                            if decision.max_excerpt_blocks is not None
                            else None
                        )
                        exhausted_reason = (
                            f'{decision.bound_reason} Cumulative excerpt budget for this source in this search was reached; '
                            'locator and heading metadata are retained without additional body text.'
                            if decision.bound_reason
                            else 'Cumulative excerpt budget for this source in this search was reached.'
                        )
                        if (
                            (work_remaining is not None and work_remaining <= 0)
                            or (work_blocks_remaining is not None and work_blocks_remaining <= 0)
                        ):
                            blocks_exhausted_for_cite = True
                            hit['text'] = ''
                            self._bound_notes_and_segments(hit, 0)
                            if 'excerpt_start' in hit:
                                hit['excerpt_start'] = None
                            if 'excerpt_end' in hit:
                                hit['excerpt_end'] = None
                            if 'source_ranges' in hit:
                                hit['source_ranges'] = []
                            if 'read_url' in hit:
                                hit['read_url'] = self._strip_read_url_match_params(hit['read_url'])
                            hit['bound_reason'] = exhausted_reason
                            hit['context'] = {
                                'before': '',
                                'passage': '',
                                'after': '',
                                'chars': 0,
                                'section': str(hit.get('heading') or ''),
                                'location': str(hit.get('location') or ''),
                                'truncated': True,
                                'offset': 0,
                                'previous_offset': None,
                                'next_offset': None,
                                'previous_passage': None,
                                'next_passage': None,
                                'warnings': [exhausted_reason],
                                'bounded': True,
                                'bound_reason': exhausted_reason,
                                'bound_scope': decision.bound_scope,
                                'source_permission': decision.source_permission,
                                'max_excerpt_chars': decision.max_excerpt_chars,
                                'max_excerpt_blocks': decision.max_excerpt_blocks,
                            }
                        elif remaining_total <= 0:
                            # Still bound hit['text'] strictly against remaining per-work cap.
                            bounded_hit, _ = self._apply_snippet_bounds(
                                hit,
                                decision,
                                work_used_chars=work_used_chars,
                                work_used_blocks=work_used_blocks,
                            )
                            hit = bounded_hit
                            hit['bounded'] = True
                            if not hit.get('bound_reason'):
                                hit['bound_reason'] = decision.bound_reason
                            hit['context'] = None
                            hit['context_omitted'] = (
                                'The total context budget was used by earlier results.'
                            )
                        else:
                            budget_candidates = [per_hit_cap, remaining_total]
                            if work_remaining is not None:
                                budget_candidates.append(work_remaining)
                            effective_cap = min(budget_candidates)
                            try:
                                raw_reading = self.lib.read(
                                    hit['id'],
                                    context=0,
                                    offset=0,
                                    max_chars=max(MIN_HIT_CHARS, min(effective_cap, 45_000)),
                                )
                                bounded_reading = self.apply_read_bounds(
                                    raw_reading,
                                    decision,
                                    max_chars_override=effective_cap,
                                    max_blocks_override=work_blocks_remaining,
                                )
                                passage_text = str(bounded_reading['passage'].get('text') or '')
                                # Align snippet to the bounded opening excerpt so snippet + context never expose
                                # two disjoint slices exceeding the work's excerpt ceiling.
                                raw_snippet = str(hit.get('text') or '')
                                raw_start = hit.get('excerpt_start')
                                snippet_in_head = (
                                    bool(raw_snippet)
                                    and raw_snippet in passage_text
                                    and (
                                        not is_strict_int(raw_start)
                                        or int(raw_start) + len(raw_snippet) <= len(passage_text)
                                    )
                                )
                                if snippet_in_head:
                                    hit['text'] = raw_snippet
                                else:
                                    hit['text'] = passage_text
                                    pre_ellipsis_len = len(
                                        passage_text[:-1] if passage_text.endswith('…') else passage_text
                                    )
                                    if 'excerpt_start' in hit:
                                        hit['excerpt_start'] = 0 if pre_ellipsis_len > 0 else None
                                    if 'excerpt_end' in hit:
                                        hit['excerpt_end'] = pre_ellipsis_len if pre_ellipsis_len > 0 else None
                                    if 'source_ranges' in hit:
                                        hit['source_ranges'] = self._ranges_from_bounded_blocks(
                                            bounded_reading.get('blocks') or [],
                                            max_len=pre_ellipsis_len,
                                        )
                                    if 'read_url' in hit:
                                        hit['read_url'] = self._strip_read_url_match_params(hit['read_url'])
                                hit['context'] = {
                                    'before': '',
                                    'passage': passage_text,
                                    'after': '',
                                    'chars': len(passage_text),
                                    'section': str(bounded_reading.get('section', {}).get('title') or ''),
                                    'location': str(bounded_reading.get('passage', {}).get('location') or ''),
                                    'truncated': bool(bounded_reading.get('truncated', False)),
                                    'offset': 0,
                                    'previous_offset': None,
                                    'next_offset': None,
                                    'previous_passage': None,
                                    'next_passage': None,
                                    'warnings': list(bounded_reading.get('warnings') or []),
                                    'bounded': True,
                                    'bound_reason': decision.bound_reason,
                                    'bound_scope': decision.bound_scope,
                                    'source_permission': decision.source_permission,
                                    'max_excerpt_chars': effective_cap,
                                    'max_excerpt_blocks': work_blocks_remaining
                                    if work_blocks_remaining is not None
                                    else decision.max_excerpt_blocks,
                                }
                                remaining_total = max(0, remaining_total - len(passage_text))
                                work_used_chars[work_id] = used_before + len(passage_text)
                                notes_cap = (
                                    min(
                                        max(0, decision.max_excerpt_chars - work_used_chars[work_id]),
                                        remaining_total,
                                    )
                                    if decision.max_excerpt_chars is not None
                                    else remaining_total
                                )
                                used_hit_notes = self._bound_notes_and_segments(hit, notes_cap)
                                if used_hit_notes > 0:
                                    work_used_chars[work_id] = work_used_chars.get(work_id, 0) + used_hit_notes
                                    remaining_total = max(0, remaining_total - used_hit_notes)
                                returned_block_objs = bounded_reading.get('blocks') or []
                                returned_blocks = len(returned_block_objs)
                                used_block_delta = returned_blocks if returned_blocks > 0 else (1 if passage_text else 0)
                                work_used_blocks[work_id] = used_blocks_before + used_block_delta
                                returned_ids = work_returned_block_ids.setdefault(work_id, set())
                                for blk_obj in returned_block_objs:
                                    if isinstance(blk_obj, dict) and isinstance(blk_obj.get('id'), str) and blk_obj['id']:
                                        returned_ids.add(blk_obj['id'])
                            except ValueError as exc:
                                bounded_hit, _ = self._apply_snippet_bounds(
                                    hit,
                                    decision,
                                    work_used_chars=work_used_chars,
                                    work_used_blocks=work_used_blocks,
                                )
                                hit = bounded_hit
                                hit['bounded'] = True
                                if not hit.get('bound_reason'):
                                    hit['bound_reason'] = decision.bound_reason
                                hit['context'] = None
                                hit['context_error'] = str(exc)
                                returned_ids = work_returned_block_ids.setdefault(work_id, set())
                                for rng in (hit.get('source_ranges') or []):
                                    if isinstance(rng, dict) and isinstance(rng.get('block_id'), str) and rng['block_id']:
                                        returned_ids.add(rng['block_id'])
                    else:
                        hit['bounded'] = False
                        hit['bound_reason'] = None
                        hit['max_excerpt_chars'] = None
                        if remaining_total < MIN_HIT_CHARS:
                            hit['context'] = None
                            hit['context_omitted'] = (
                                'The total context budget was used by earlier results. '
                                'Use `library read PASSAGE_ID --json`.'
                            )
                        else:
                            try:
                                allowance = min(per_hit_cap, remaining_total)
                                offset = _context_offset(hit, query, allowance)
                                ctx_payload = source_context(
                                    self.lib,
                                    hit['id'],
                                    context=context_passages,
                                    max_chars=allowance,
                                    offset=offset,
                                )
                                end = ctx_payload['next_offset']
                                if end is not None:
                                    anchor = _context_anchor(hit, query)
                                    if end <= anchor:
                                        ctx_payload = source_context(
                                            self.lib,
                                            hit['id'],
                                            context=context_passages,
                                            max_chars=allowance,
                                            offset=max(offset, anchor - 180),
                                        )
                                ctx_payload['bounded'] = False
                                ctx_payload['bound_reason'] = None
                                ctx_payload['bound_scope'] = 'none'
                                ctx_payload['source_permission'] = decision.source_permission
                                hit['context'] = ctx_payload
                            except ValueError as exc:
                                hit['context'] = None
                                hit['context_error'] = str(exc)
                            else:
                                remaining_total = max(0, remaining_total - hit['context']['chars'])

                    cite_budget: int | None = None
                    cite_blocks_override: int | None = None
                    if decision.excerpt_bounded:
                        post_blocks_remaining = (
                            max(0, decision.max_excerpt_blocks - work_used_blocks.get(work_id, 0))
                            if decision.max_excerpt_blocks is not None
                            else None
                        )
                        post_blocks_exhausted = (
                            post_blocks_remaining is not None and post_blocks_remaining <= 0
                        )
                        cite_blocks_override = post_blocks_remaining
                        if blocks_exhausted_for_cite or post_blocks_exhausted:
                            cite_budget = 0
                            cite_blocks_override = 0
                        elif decision.max_excerpt_chars is not None:
                            work_left = max(0, decision.max_excerpt_chars - work_used_chars.get(work_id, 0))
                            cite_budget = min(work_left, remaining_total)
                        else:
                            cite_budget = remaining_total
                    try:
                        try:
                            raw_cite = citation_summary(
                                self.lib,
                                hit['id'],
                                _include_warning_provenance=True,
                            )
                        except TypeError as exc:
                            if '_include_warning_provenance' not in str(exc):
                                raise
                            raw_cite = citation_summary(self.lib, hit['id'])
                        embedded_cite_notes, has_embedded_cite_notes = self._extract_embedded_warning_notes(
                            raw_cite,
                            strip=False,
                        )
                        hit_already_blocks = work_returned_block_ids.get(work_id, set())
                        hit['citation'] = self.apply_cite_bounds(
                            raw_cite,
                            decision,
                            max_chars_override=cite_budget,
                            max_blocks_override=cite_blocks_override,
                            already_returned_block_ids=hit_already_blocks,
                            passage_id=str(hit.get('id') or ''),
                        )
                        if decision.excerpt_bounded:
                            if has_embedded_cite_notes:
                                seg_notes, seg_ok = embedded_cite_notes, True
                            else:
                                seg_notes, seg_ok = self._passage_segment_notes(str(hit.get('id') or ''))
                            cite_chars = self._cite_body_chars(
                                hit['citation'],
                                segment_notes=seg_notes,
                                provenance_verified=seg_ok,
                                ignored_warnings=self._checkpoint_cite_warnings(decision.bound_reason),
                            )
                            if cite_chars > 0:
                                work_used_chars[work_id] = work_used_chars.get(work_id, 0) + cite_chars
                                remaining_total = max(0, remaining_total - cite_chars)
                            exposed_cite_blocks = self._cite_exposed_block_ids(hit['citation'])
                            if exposed_cite_blocks:
                                returned_ids = work_returned_block_ids.setdefault(work_id, set())
                                new_cite_blocks = [b for b in exposed_cite_blocks if b not in returned_ids]
                                if new_cite_blocks:
                                    returned_ids.update(new_cite_blocks)
                                    work_used_blocks[work_id] = work_used_blocks.get(work_id, 0) + len(new_cite_blocks)
                    except ValueError as exc:
                        hit['citation'] = None
                        hit['citation_error'] = str(exc)
                    updated_hits.append(hit)
                result[key] = updated_hits
            result['context_budget'] = {
                'total_chars': clamped_total,
                'used_chars': clamped_total - remaining_total,
                'per_hit_chars': per_hit_cap,
                'context_passages': int(context_passages),
            }

        result['bounded'] = any_bounded
        if any_bounded:
            summary_reason = (
                bound_reasons[0]
                if len(bound_reasons) == 1
                else 'One or more search results come from bounded or local-only sources; excerpts were capped per policy.'
            )
            result['bound_reason'] = summary_reason
            warnings = list(result.get('warnings') or [])
            if summary_reason not in warnings:
                warnings.append(summary_reason)
            result['warnings'] = warnings
        else:
            result['bound_reason'] = None
        return result

    @staticmethod
    def _bound_work_record_entry_dict(entry: dict[str, Any], max_chars: int | None) -> tuple[bool, int]:
        """Share one character budget across prose fields in a work-record entry dict."""
        if max_chars is None or not isinstance(entry, dict):
            return False, 0
        any_clipped = False
        used = 0
        details = entry.get('details')
        if isinstance(details, dict):
            clipped_details, used = _clip_text_fields_in_budget(
                details,
                _WORK_RECORD_DETAIL_PROSE_FIELDS,
                max_chars,
            )
            any_clipped = any_clipped or clipped_details
            raw_outcomes = details.get('outcomes')
            if isinstance(raw_outcomes, list):
                for outcome in raw_outcomes:
                    if isinstance(outcome, dict):
                        out_clipped, out_used = _clip_text_fields_in_budget(
                            outcome,
                            ('observed_text', 'before', 'after'),
                            max(0, max_chars - used),
                        )
                        any_clipped = any_clipped or out_clipped
                        used += out_used
        summary = entry.get('summary')
        if isinstance(summary, str) and len(summary) > max_chars:
            if max_chars <= 0:
                entry['summary'] = ''
                any_clipped = True
            else:
                clipped_sum, was_clipped = truncate_excerpt(summary, max_chars)
                entry['summary'] = clipped_sum
                any_clipped = any_clipped or was_clipped
        return any_clipped, used

    @classmethod
    def _bound_attached_work_record_entry(cls, payload: dict[str, Any], max_chars: int | None) -> tuple[bool, int]:
        """Ensure an attached `work_record_entry` response echo never leaks prose past `max_chars`."""
        if max_chars is None:
            return False, 0
        entry = payload.get('work_record_entry')
        if isinstance(entry, dict):
            return cls._bound_work_record_entry_dict(entry, max_chars)
        return False, 0

    def _work_exists_in_catalog(self, work_id: str) -> bool:
        if self._catalog is None:
            return False
        works = self._catalog.get('works')
        return isinstance(works, dict) and work_id in works and isinstance(works[work_id], dict)

    def _project_excerpt_cap(self) -> int | None:
        eff = self.effective_restrictions
        if eff['require_local_only']:
            if self.is_pointer_mode:
                return 0
            lib_cap = self.agent_settings['local_only_max_excerpt_chars']
            return min(lib_cap, eff['max_excerpt_chars']) if eff['max_excerpt_chars'] is not None else lib_cap
        if self.is_pointer_mode:
            proj_c = eff['max_excerpt_chars']
            return (
                min(self.in_app_search_total_chars, proj_c)
                if proj_c is not None
                else self.in_app_search_total_chars
            )
        return eff['max_excerpt_chars']

    def _clear_work_record_entry_pointer_only(
        self,
        entry: dict[str, Any],
        *,
        work_id: str | None = None,
        pointer: dict[str, Any] | None = None,
        body_index: WorkBodyIndex | None = None,
    ) -> None:
        """Remove all wording from a work-record entry dict in pointer-only mode."""
        details = entry.get('details')
        if isinstance(details, dict):
            for field in _WORK_RECORD_DETAIL_PROSE_FIELDS:
                if isinstance(details.get(field), str):
                    details[field] = ''
            for extra_prose in ('notes', 'query', 'source_path', 'source_record'):
                if extra_prose in details:
                    details[extra_prose] = '' if isinstance(details[extra_prose], str) else None
            for heading_key in ('location', 'unit_title', 'locator_value', 'heading', 'section_title', 'contextual_title'):
                if isinstance(details.get(heading_key), str) and details[heading_key]:
                    safe_h, _ = sanitize_pointer_heading(
                        details[heading_key],
                        body_index=body_index,
                        require_body_index=True,
                    )
                    details[heading_key] = safe_h
            raw_outcomes = details.get('outcomes')
            if isinstance(raw_outcomes, list):
                for outcome in raw_outcomes:
                    if isinstance(outcome, dict):
                        for ok in ('observed_text', 'before', 'after', 'note', 'reason'):
                            if isinstance(outcome.get(ok), str):
                                outcome[ok] = ''
            self._strip_in_app_private_paths(details)
            if pointer is not None:
                details['pointer_only'] = True
                details['handle'] = pointer['handle']
                details['passage_pointer'] = pointer
        etype = str(entry.get('entry_type') or 'work_record_entry')
        if pointer is not None:
            title_part = pointer['source'].get('title') or work_id or 'source'
            entry['summary'] = f'{etype} on “{title_part}” (Local only — wording withheld; handle {pointer["handle"]}).'
            entry['pointer_only'] = True
            entry['handle'] = pointer['handle']
            entry['passage_pointer'] = pointer
        else:
            entry['summary'] = f'{etype} (wording withheld per pointer-only policy).'
            entry['pointer_only'] = True

    def _pointer_for_event_dict(
        self,
        event: dict[str, Any],
        work_id: str,
        decision: SourcePolicyDecision,
        *,
        pending_targets: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        sel_id = event.get('selection_id') or (
            event.get('target_id') if event.get('target_scope') == 'selection' or event.get('scope') == 'selection' else None
        )
        pid = event.get('passage_id') or event.get('source_passage_id') or (
            event.get('target_id') if event.get('target_scope') == 'passage' or event.get('scope') == 'passage' else None
        )
        uid = event.get('unit_id') or (
            event.get('target_id') if event.get('target_scope') == 'unit' or event.get('scope') == 'unit' else None
        )
        sid = event.get('section_id') or (
            event.get('target_id') if event.get('target_scope') == 'section' or event.get('scope') == 'section' else None
        )
        sel_str = str(sel_id).strip() if isinstance(sel_id, str) and sel_id.strip() else None
        pid_str = str(pid).strip() if isinstance(pid, str) and pid.strip() else None
        uid_str = str(uid).strip() if isinstance(uid, str) and uid.strip() else None
        sid_str = str(sid).strip() if isinstance(sid, str) and sid.strip() else None
        if sel_str:
            scope: PointerScope = 'selection'
            tid = sel_str
        elif pid_str:
            scope = 'passage'
            tid = pid_str
        elif uid_str:
            scope = 'unit'
            tid = uid_str
        elif sid_str:
            scope = 'section'
            tid = sid_str
        else:
            scope = 'work'
            tid = work_id
        return self._mint_pointer(
            scope=scope,
            target_id=tid,
            work_id=work_id,
            decision=decision,
            heading=event.get('heading') or event.get('unit_title') or event.get('section_title') or '',
            raw_locator=event.get('locator') if isinstance(event.get('locator'), dict) else None,
            passage_id=pid_str,
            unit_id=uid_str,
            section_id=sid_str,
            selection_id=sel_str,
            pending_targets=pending_targets,
        )

    def _apply_usage_record_pointer_mode(
        self,
        saved_event: dict[str, Any],
        *,
        work_id: str | None = None,
        work_used_chars: dict[str, int] | None = None,
        work_used_blocks: dict[str, int] | None = None,
        selections_by_id: dict[str, dict[str, Any]] | _LazySelectionCache | None = None,
        strict_missing_work: bool = True,
        pending_targets: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        event_copy = copy.deepcopy(saved_event)
        resolved_work_id = (
            work_id
            if (isinstance(work_id, str) and work_id.strip())
            else resolve_usage_work_id(self.lib, event_copy, selections_by_id=selections_by_id)
        )
        missing_in_catalog = (
            bool(resolved_work_id)
            and not strict_missing_work
            and self._catalog is not None
            and not self._work_exists_in_catalog(resolved_work_id)
        )
        if not resolved_work_id or missing_in_catalog:
            # Fail closed to zero wording on any unresolved or missing source in pointer mode.
            has_unresolved = missing_in_catalog or any(
                isinstance(event_copy.get(key), str) and event_copy[key].strip()
                for key in ('work_id', 'passage_id', 'unit_id', 'selection_id', 'target_id')
            )
            must_zero = has_unresolved or bool(self.effective_restrictions['require_local_only'])
            if must_zero:
                for field in _USAGE_PROSE_FIELDS:
                    if isinstance(event_copy.get(field), str):
                        event_copy[field] = ''
                event_copy.pop('source_record', None)
                event_copy.pop('source_path', None)
                self._sanitize_pointer_heading_fields(event_copy, body_index=None, require_body_index=True)
                if isinstance(event_copy.get('title'), str) and event_copy.get('work_title') and event_copy['title'] != event_copy['work_title']:
                    event_copy['title'] = ''
                self._strip_in_app_private_paths(event_copy)
                if isinstance(event_copy.get('location'), str):
                    event_copy['location'] = ''
                if isinstance(event_copy.get('locator'), dict):
                    event_copy['locator'] = unavailable_pointer_locator()
                if isinstance(event_copy.get('work_record_entry'), dict):
                    self._clear_work_record_entry_pointer_only(event_copy['work_record_entry'])
                event_copy['dispatch_mode'] = DISPATCH_MODE_IN_APP_POINTER
                event_copy['pointer_only'] = True
                event_copy['bounded'] = True
                event_copy['bound_reason'] = (
                    POINTER_ONLY_UNRESOLVED_REASON if has_unresolved else POINTER_ONLY_PROJECT_REASON
                )
                event_copy['max_excerpt_chars'] = 0
                event_copy['max_excerpt_blocks'] = 0
                return event_copy
            # Unlinked project-level event with no source reference: cap within in-app total budget.
            cap = self._project_excerpt_cap()
            if cap is not None:
                bucket_key = '__unresolved__'
                remaining = max(0, cap - work_used_chars.get(bucket_key, 0)) if work_used_chars is not None else cap
                _, used = _clip_text_fields_in_budget(event_copy, _USAGE_PROSE_FIELDS, remaining)
                _, entry_used = self._bound_attached_work_record_entry(event_copy, max(0, remaining - used))
                if work_used_chars is not None:
                    work_used_chars[bucket_key] = work_used_chars.get(bucket_key, 0) + used + entry_used
            event_copy.pop('source_path', None)
            self._strip_in_app_private_paths(event_copy)
            event_copy['dispatch_mode'] = DISPATCH_MODE_IN_APP_POINTER
            event_copy['pointer_only'] = False
            event_copy['bounded'] = True
            event_copy['bound_reason'] = f'Bounded by in-app size limit ({cap} characters).'
            return event_copy

        source_policy = self.resolve_source_policy(resolved_work_id)
        local_pending: list[dict[str, Any]] = []
        sink = pending_targets if pending_targets is not None else local_pending
        pointer = self._pointer_for_event_dict(event_copy, resolved_work_id, source_policy, pending_targets=sink)
        if pending_targets is None:
            self._flush_pointer_targets(local_pending)

        if source_policy.pointer_only:
            body_index = self._work_body_index(resolved_work_id)
            for field in _USAGE_PROSE_FIELDS:
                if isinstance(event_copy.get(field), str):
                    event_copy[field] = ''
            event_copy.pop('source_record', None)
            event_copy.pop('source_path', None)
            self._sanitize_pointer_heading_fields(event_copy, body_index=body_index, require_body_index=True)
            self._sanitize_pointer_attribution_fields(event_copy, body_index=body_index, require_body_index=True)
            if (
                isinstance(event_copy.get('title'), str)
                and event_copy['title'].strip()
                and event_copy.get('work_title')
                and event_copy['title'].strip() != str(event_copy['work_title']).strip()
            ):
                safe_t, _ = sanitize_pointer_heading(
                    event_copy['title'],
                    body_index=body_index,
                    require_body_index=True,
                )
                event_copy['title'] = safe_t
            self._strip_in_app_private_paths(event_copy)
            if isinstance(event_copy.get('location'), str):
                event_copy['location'] = str(pointer['locator'].get('display') or '')
            if isinstance(event_copy.get('locator'), dict):
                event_copy['locator'] = copy.deepcopy(pointer['locator'])
            if isinstance(event_copy.get('work_record_entry'), dict):
                self._clear_work_record_entry_pointer_only(
                    event_copy['work_record_entry'],
                    work_id=resolved_work_id,
                    pointer=pointer,
                    body_index=body_index,
                )
            event_copy['dispatch_mode'] = DISPATCH_MODE_IN_APP_POINTER
            event_copy['pointer_only'] = True
            event_copy['handle'] = pointer['handle']
            event_copy['passage_pointer'] = pointer
            event_copy['bounded'] = True
            event_copy['bound_reason'] = source_policy.bound_reason
            event_copy['bound_scope'] = source_policy.bound_scope
            event_copy['source_permission'] = source_policy.source_permission
            event_copy['max_excerpt_chars'] = 0
            event_copy['max_excerpt_blocks'] = 0
            return event_copy

        # External AI allowed usage event: enforce shared per-work block & char caps, strip local paths.
        event_copy.pop('source_path', None)
        self._strip_in_app_private_paths(event_copy)
        self._enforce_usage_event_block_bounds(
            event_copy,
            resolved_work_id,
            source_policy,
            work_used_blocks=work_used_blocks,
            selections_by_id=selections_by_id,
        )
        total_cap = self._project_excerpt_cap()
        work_cap = source_policy.max_excerpt_chars
        eff_cap = min(work_cap, total_cap) if (work_cap is not None and total_cap is not None) else (work_cap or total_cap)
        if eff_cap is not None:
            used_for_work = work_used_chars.get(resolved_work_id, 0) if work_used_chars is not None else 0
            used_total = work_used_chars.get('__in_app_total__', 0) if work_used_chars is not None else 0
            rem = max(0, eff_cap - used_for_work)
            if total_cap is not None:
                rem = min(rem, max(0, total_cap - used_total))
            _, used = _clip_text_fields_in_budget(event_copy, _USAGE_PROSE_FIELDS, rem)
            _, entry_used = self._bound_attached_work_record_entry(event_copy, max(0, rem - used))
            if work_used_chars is not None:
                work_used_chars[resolved_work_id] = used_for_work + used + entry_used
                work_used_chars['__in_app_total__'] = used_total + used + entry_used
        event_copy['dispatch_mode'] = DISPATCH_MODE_IN_APP_POINTER
        event_copy['pointer_only'] = False
        event_copy['handle'] = pointer['handle']
        event_copy['passage_pointer'] = pointer
        event_copy['bounded'] = True
        event_copy['bound_reason'] = source_policy.bound_reason
        event_copy['bound_scope'] = source_policy.bound_scope
        event_copy['source_permission'] = source_policy.source_permission
        return event_copy

    def _enforce_usage_event_block_bounds(
        self,
        event_copy: dict[str, Any],
        resolved_work_id: str,
        source_policy: SourcePolicyDecision,
        *,
        work_used_blocks: dict[str, int] | None = None,
        selections_by_id: dict[str, dict[str, Any]] | _LazySelectionCache | None = None,
    ) -> None:
        """Enforce ``max_excerpt_blocks`` across a usage event and any attached work_record_entry."""
        if source_policy.max_excerpt_blocks is None:
            return
        sel_id = event_copy.get('selection_id') or (
            event_copy.get('target_id') if event_copy.get('target_scope') == 'selection' else None
        )
        blocks_remaining = (
            max(0, source_policy.max_excerpt_blocks - work_used_blocks.get(resolved_work_id, 0))
            if work_used_blocks is not None
            else source_policy.max_excerpt_blocks
        )
        wr_entry = event_copy.get('work_record_entry')
        wr_details = (
            wr_entry.get('details')
            if isinstance(wr_entry, dict) and isinstance(wr_entry.get('details'), dict)
            else None
        )
        if isinstance(sel_id, str) and sel_id.strip():
            local_sel_cache: dict[str, dict[str, Any]] | _LazySelectionCache = (
                selections_by_id
                if selections_by_id is not None
                else _LazySelectionCache(self.lib, target_id=sel_id.strip())
            )
            block_q, kept_ranges, block_clipped, returned_blocks = self._bound_selection_quotation_by_blocks(
                quotation=event_copy.get('quotation'),
                selection_id=sel_id,
                expected_work_id=resolved_work_id,
                max_blocks=blocks_remaining,
                selections_by_id=local_sel_cache,
            )
            if block_clipped:
                if kept_ranges is not None and 'source_ranges' in event_copy:
                    event_copy['source_ranges'] = kept_ranges
                if block_q is not None and isinstance(event_copy.get('quotation'), str):
                    event_copy['quotation'] = block_q
            if wr_details is not None and isinstance(wr_details.get('quotation'), str):
                wr_block_q, _, wr_clipped, wr_blocks = self._bound_selection_quotation_by_blocks(
                    quotation=wr_details.get('quotation'),
                    selection_id=sel_id,
                    expected_work_id=resolved_work_id,
                    max_blocks=blocks_remaining,
                    selections_by_id=local_sel_cache,
                )
                if wr_clipped and wr_block_q is not None:
                    wr_details['quotation'] = wr_block_q
                returned_blocks = max(returned_blocks, wr_blocks)
            if work_used_blocks is not None and returned_blocks > 0:
                work_used_blocks[resolved_work_id] = work_used_blocks.get(resolved_work_id, 0) + returned_blocks
            return

        passage_id = event_copy.get('passage_id') or (
            event_copy.get('target_id') if event_copy.get('target_scope') == 'passage' else None
        )
        unit_id = event_copy.get('unit_id') or (
            event_copy.get('target_id') if event_copy.get('target_scope') == 'unit' else None
        )
        event_spans: list[tuple[int, int]] = []
        kept_event_q = ''
        if isinstance(event_copy.get('quotation'), str) and event_copy['quotation']:
            verified_q, q_clipped, q_spans = self._verify_non_selection_quotation_blocks(
                quotation=event_copy['quotation'],
                work_id=resolved_work_id,
                passage_id=passage_id,
                unit_id=unit_id,
                max_blocks=blocks_remaining,
            )
            if q_clipped:
                event_copy['quotation'] = verified_q
            kept_event_q = verified_q
            event_spans = q_spans
        charged_blocks = max((hi - lo for lo, hi in event_spans), default=0)
        if wr_details is not None and isinstance(wr_details.get('quotation'), str) and wr_details['quotation']:
            raw_wr_q = wr_details['quotation']
            wr_prefix_base = raw_wr_q[:-1] if raw_wr_q.endswith('…') else raw_wr_q
            is_prefix_of_event = bool(kept_event_q) and (
                raw_wr_q == kept_event_q or (bool(wr_prefix_base) and kept_event_q.startswith(wr_prefix_base))
            )
            if not is_prefix_of_event:
                wr_q, wr_q_clipped, wr_spans = self._verify_non_selection_quotation_blocks(
                    quotation=raw_wr_q,
                    work_id=resolved_work_id,
                    passage_id=passage_id,
                    unit_id=unit_id,
                    max_blocks=blocks_remaining,
                )
                if wr_q_clipped or not wr_spans:
                    wr_details['quotation'] = ''
                else:
                    if event_spans:
                        worst_union = self._worst_block_span_union(
                            event_spans,
                            wr_spans,
                            blocks_remaining,
                        )
                    else:
                        worst_union = max(hi - lo for lo, hi in wr_spans)
                    if worst_union is None or worst_union > blocks_remaining:
                        wr_details['quotation'] = ''
                    else:
                        charged_blocks = max(charged_blocks, worst_union)
        if work_used_blocks is not None and charged_blocks > 0:
            work_used_blocks[resolved_work_id] = work_used_blocks.get(resolved_work_id, 0) + charged_blocks

    def _enforce_work_record_entry_block_bounds(
        self,
        details: dict[str, Any],
        resolved_wid: str,
        source_policy: SourcePolicyDecision,
        *,
        block_budget: dict[str, int],
        selections_by_id: dict[str, dict[str, Any]] | _LazySelectionCache,
    ) -> bool:
        """Enforce ``max_excerpt_blocks`` on a work-record entry's quotation; returns True if bounded/charged."""
        if source_policy.max_excerpt_blocks is None:
            return False
        sel_id = details.get('selection_id') or (
            details.get('target_id')
            if details.get('target_scope') == 'selection' or details.get('scope') == 'selection'
            else None
        )
        blocks_remaining = max(0, source_policy.max_excerpt_blocks - block_budget.get(resolved_wid, 0))
        touched = False
        if isinstance(sel_id, str) and sel_id.strip():
            block_q, _, block_clipped, returned_blocks = self._bound_selection_quotation_by_blocks(
                quotation=details.get('quotation'),
                selection_id=sel_id,
                expected_work_id=resolved_wid,
                max_blocks=blocks_remaining,
                selections_by_id=selections_by_id,
            )
            if block_clipped and block_q is not None and isinstance(details.get('quotation'), str):
                details['quotation'] = block_q
                touched = True
            if returned_blocks > 0:
                block_budget[resolved_wid] = block_budget.get(resolved_wid, 0) + returned_blocks
                touched = True
            return touched
        if isinstance(details.get('quotation'), str) and details['quotation']:
            passage_id = details.get('passage_id') or (
                details.get('target_id')
                if details.get('target_scope') == 'passage' or details.get('scope') == 'passage'
                else None
            )
            unit_id = details.get('unit_id') or (
                details.get('target_id')
                if details.get('target_scope') == 'unit' or details.get('scope') == 'unit'
                else None
            )
            verified_q, q_clipped, q_spans = self._verify_non_selection_quotation_blocks(
                quotation=details['quotation'],
                work_id=resolved_wid,
                passage_id=passage_id,
                unit_id=unit_id,
                max_blocks=blocks_remaining,
            )
            if q_clipped:
                details['quotation'] = verified_q
                touched = True
            if q_spans:
                q_block_charge = max(hi - lo for lo, hi in q_spans)
                block_budget[resolved_wid] = block_budget.get(resolved_wid, 0) + q_block_charge
                touched = True
        return touched

    def apply_usage_record_bounds(
        self,
        saved_event: dict[str, Any],
        *,
        work_id: str | None = None,
        work_used_chars: dict[str, int] | None = None,
        work_used_blocks: dict[str, int] | None = None,
        selections_by_id: dict[str, dict[str, Any]] | _LazySelectionCache | None = None,
        strict_missing_work: bool = True,
    ) -> dict[str, Any]:
        """Return a safe agent CLI or in-app response copy of a usage event without leaking unbounded prose.

        Shares one single character budget across ``quotation``, ``evidence``, and ``notes``
        AND any attached ``work_record_entry`` echo, plus enforces cumulative per-work
        character and block budgets when ``work_used_chars`` / ``work_used_blocks`` are supplied.
        """
        if self.is_pointer_mode:
            return self._apply_usage_record_pointer_mode(
                saved_event,
                work_id=work_id,
                work_used_chars=work_used_chars,
                work_used_blocks=work_used_blocks,
                selections_by_id=selections_by_id,
                strict_missing_work=strict_missing_work,
            )
        event_copy = copy.deepcopy(saved_event)
        resolved_work_id = (
            work_id
            if (isinstance(work_id, str) and work_id.strip())
            else resolve_usage_work_id(self.lib, event_copy, selections_by_id=selections_by_id)
        )
        missing_in_catalog = (
            bool(resolved_work_id)
            and not strict_missing_work
            and self._catalog is not None
            and not self._work_exists_in_catalog(resolved_work_id)
        )
        if not resolved_work_id or missing_in_catalog:
            has_prose = any(isinstance(event_copy.get(f), str) and bool(event_copy.get(f)) for f in _USAGE_PROSE_FIELDS)
            entry_details = (
                event_copy['work_record_entry'].get('details')
                if isinstance(event_copy.get('work_record_entry'), dict)
                else None
            )
            has_entry_prose = isinstance(entry_details, dict) and any(
                isinstance(entry_details.get(f), str) and bool(entry_details.get(f))
                for f in _WORK_RECORD_DETAIL_PROSE_FIELDS
            )
            proj_cap = self._project_excerpt_cap()
            has_unresolved_target = missing_in_catalog or any(
                isinstance(event_copy.get(key), str) and event_copy[key].strip()
                for key in ('work_id', 'passage_id', 'unit_id', 'selection_id', 'target_id')
            )
            if (has_prose or has_entry_prose) and (proj_cap is not None or has_unresolved_target):
                cap = proj_cap if proj_cap is not None else self.agent_settings['local_only_max_excerpt_chars']
                if has_unresolved_target and proj_cap is not None:
                    cap = min(proj_cap, self.agent_settings['local_only_max_excerpt_chars'])
                bucket_key = '__unresolved__'
                remaining = max(0, cap - work_used_chars.get(bucket_key, 0)) if work_used_chars is not None else cap
                _, used = _clip_text_fields_in_budget(event_copy, _USAGE_PROSE_FIELDS, remaining)
                _, entry_used = self._bound_attached_work_record_entry(event_copy, max(0, remaining - used))
                if work_used_chars is not None:
                    work_used_chars[bucket_key] = work_used_chars.get(bucket_key, 0) + used + entry_used
                event_copy['bounded'] = True
                event_copy['bound_reason'] = (
                    'Bounded excerpt enforced because the referenced source could not be verified.'
                    if has_unresolved_target
                    else f'Bounded excerpt enforced by Project AI policy: at most {cap} characters per agent call.'
                )
                return event_copy
            event_copy['bounded'] = False
            event_copy['bound_reason'] = None
            return event_copy
        source_policy = self.resolve_source_policy(resolved_work_id)
        if not source_policy.excerpt_bounded:
            event_copy['bounded'] = False
            event_copy['bound_reason'] = None
            event_copy['source_permission'] = source_policy.source_permission
            return event_copy
        self._enforce_usage_event_block_bounds(
            event_copy,
            resolved_work_id,
            source_policy,
            work_used_blocks=work_used_blocks,
            selections_by_id=selections_by_id,
        )
        if source_policy.max_excerpt_chars is not None:
            remaining = (
                max(0, source_policy.max_excerpt_chars - work_used_chars.get(resolved_work_id, 0))
                if work_used_chars is not None
                else source_policy.max_excerpt_chars
            )
            _, used = _clip_text_fields_in_budget(event_copy, _USAGE_PROSE_FIELDS, remaining)
            _, entry_used = self._bound_attached_work_record_entry(event_copy, max(0, remaining - used))
            if work_used_chars is not None:
                work_used_chars[resolved_work_id] = work_used_chars.get(resolved_work_id, 0) + used + entry_used
        event_copy['bounded'] = True
        event_copy['bound_reason'] = source_policy.bound_reason
        event_copy['source_permission'] = source_policy.source_permission
        return event_copy

    def apply_usage_list_bounds(
        self,
        items: list[dict[str, Any]],
        *,
        work_used_chars: dict[str, int] | None = None,
        work_used_blocks: dict[str, int] | None = None,
        selections_by_id: dict[str, dict[str, Any]] | _LazySelectionCache | None = None,
    ) -> list[dict[str, Any]]:
        """Bound a list of usage events sharing cumulative per-work char and block budgets."""
        budget = work_used_chars if work_used_chars is not None else {}
        block_budget = work_used_blocks if work_used_blocks is not None else {}
        sel_cache: dict[str, dict[str, Any]] | _LazySelectionCache = (
            selections_by_id if selections_by_id is not None else _LazySelectionCache(self.lib)
        )
        if self.is_pointer_mode:
            pending_targets: list[dict[str, Any]] = []
            out = [
                self._apply_usage_record_pointer_mode(
                    item,
                    work_id=resolve_usage_work_id(self.lib, item, selections_by_id=sel_cache),
                    work_used_chars=budget,
                    work_used_blocks=block_budget,
                    selections_by_id=sel_cache,
                    strict_missing_work=False,
                    pending_targets=pending_targets,
                )
                for item in items
            ]
            self._flush_pointer_targets(pending_targets)
            return out
        return [
            self.apply_usage_record_bounds(
                item,
                work_id=resolve_usage_work_id(self.lib, item, selections_by_id=sel_cache),
                work_used_chars=budget,
                work_used_blocks=block_budget,
                selections_by_id=sel_cache,
                strict_missing_work=False,
            )
            for item in items
        ]

    def _apply_work_record_pointer_mode(
        self,
        record: dict[str, Any],
        *,
        work_used_chars: dict[str, int] | None = None,
        work_used_blocks: dict[str, int] | None = None,
        selections_by_id: dict[str, dict[str, Any]] | _LazySelectionCache | None = None,
    ) -> dict[str, Any]:
        result = copy.deepcopy(record)
        entries = result.get('entries')
        if not isinstance(entries, list):
            result['dispatch_mode'] = DISPATCH_MODE_IN_APP_POINTER
            result['pointer_only_mode'] = True
            return result
        pending_targets: list[dict[str, Any]] = []
        budget = work_used_chars if work_used_chars is not None else {}
        block_budget = work_used_blocks if work_used_blocks is not None else {}
        sel_cache: dict[str, dict[str, Any]] | _LazySelectionCache = (
            selections_by_id if selections_by_id is not None else _LazySelectionCache(self.lib)
        )
        proj_cap = self._project_excerpt_cap()
        require_local = bool(self.effective_restrictions['require_local_only'])
        any_bounded = False
        any_pointer_only = False
        bound_reasons: list[str] = []

        for entry in entries:
            if not isinstance(entry, dict):
                continue
            details = entry.get('details') if isinstance(entry.get('details'), dict) else {}
            resolved_wid = _resolve_work_record_entry_work_id(self.lib, entry, selections_by_id=sel_cache)
            missing_in_catalog = (
                bool(resolved_wid)
                and self._catalog is not None
                and not self._work_exists_in_catalog(resolved_wid)
            )
            if resolved_wid and not missing_in_catalog:
                source_policy = self.resolve_source_policy(resolved_wid)
                pointer = self._pointer_for_event_dict(
                    details, resolved_wid, source_policy, pending_targets=pending_targets
                )
                if source_policy.pointer_only:
                    any_bounded = True
                    any_pointer_only = True
                    if source_policy.bound_reason and source_policy.bound_reason not in bound_reasons:
                        bound_reasons.append(source_policy.bound_reason)
                    body_index = self._work_body_index(resolved_wid)
                    self._clear_work_record_entry_pointer_only(
                        entry,
                        work_id=resolved_wid,
                        pointer=pointer,
                        body_index=body_index,
                    )
                else:
                    any_bounded = True
                    if source_policy.bound_reason and source_policy.bound_reason not in bound_reasons:
                        bound_reasons.append(source_policy.bound_reason)
                    self._enforce_work_record_entry_block_bounds(
                        details,
                        resolved_wid,
                        source_policy,
                        block_budget=block_budget,
                        selections_by_id=sel_cache,
                    )
                    cap = source_policy.max_excerpt_chars
                    if proj_cap is not None and cap is not None:
                        cap = min(cap, proj_cap)
                    elif proj_cap is not None:
                        cap = proj_cap
                    if cap is not None:
                        rem = max(0, cap - budget.get(resolved_wid, 0))
                        if proj_cap is not None:
                            rem = min(rem, max(0, proj_cap - budget.get('__in_app_total__', 0)))
                        _, used = self._bound_work_record_entry_dict(entry, rem)
                        budget[resolved_wid] = budget.get(resolved_wid, 0) + used
                        budget['__in_app_total__'] = budget.get('__in_app_total__', 0) + used
                    self._strip_in_app_private_paths(details)
                    entry['pointer_only'] = False
                    entry['handle'] = pointer['handle']
                    entry['passage_pointer'] = pointer
            else:
                # Check multi-passage entries (e.g. agent_search listing direct/connection passage IDs).
                search_pids = [
                    pid
                    for list_key in ('direct_passage_ids', 'connection_passage_ids')
                    if isinstance(details.get(list_key), list)
                    for pid in details[list_key]
                    if isinstance(pid, str) and pid.strip()
                ]
                has_local_search_hit = False
                if search_pids:
                    search_pointers: list[dict[str, Any]] = []
                    for pid in search_pids:
                        p_wid = lookup_passage_work_id(self.lib, pid.strip())
                        if p_wid and self._work_exists_in_catalog(p_wid):
                            p_dec = self.resolve_source_policy(p_wid)
                            if p_dec.pointer_only:
                                has_local_search_hit = True
                            p_ptr = self._mint_pointer(
                                scope='passage',
                                target_id=pid.strip(),
                                work_id=p_wid,
                                decision=p_dec,
                                passage_id=pid.strip(),
                                pending_targets=pending_targets,
                            )
                            search_pointers.append(p_ptr)
                        else:
                            has_local_search_hit = True
                    if search_pointers:
                        details['passage_pointers'] = search_pointers

                has_unresolved = missing_in_catalog or bool(details.get('unresolved_target')) or any(
                    isinstance(details.get(key), str) and details[key].strip()
                    for key in (
                        'work_id',
                        'passage_id',
                        'unit_id',
                        'selection_id',
                        'target_id',
                        'source_work_id',
                        'source_passage_id',
                    )
                )
                if has_unresolved or require_local or has_local_search_hit:
                    any_bounded = True
                    any_pointer_only = True
                    reason = (
                        POINTER_ONLY_UNRESOLVED_REASON
                        if has_unresolved
                        else (POINTER_ONLY_PROJECT_REASON if require_local else POINTER_ONLY_WITHHELD_REASON)
                    )
                    if reason not in bound_reasons:
                        bound_reasons.append(reason)
                    self._clear_work_record_entry_pointer_only(entry)
                elif proj_cap is not None:
                    any_bounded = True
                    rem = max(0, proj_cap - budget.get('__in_app_total__', 0))
                    _, used = self._bound_work_record_entry_dict(entry, rem)
                    budget['__in_app_total__'] = budget.get('__in_app_total__', 0) + used
                    self._strip_in_app_private_paths(details)

        # Apply shared in-app / require_local_only cap to latest_fingerprint, proofreading_passes,
        # work_notes, attachments, and submissions.
        remaining_proj = 0 if require_local else max(0, (proj_cap or 0) - budget.get('__in_app_total__', 0))
        latest_fp = result.get('latest_fingerprint')
        if isinstance(latest_fp, dict):
            _, used_fp = _clip_text_fields_in_budget(latest_fp, ('note',), remaining_proj)
            remaining_proj = max(0, remaining_proj - used_fp)
        passes = result.get('proofreading_passes')
        if isinstance(passes, list):
            for p_item in passes:
                if not isinstance(p_item, dict):
                    continue
                for edit_item in p_item.get('edits') or []:
                    if isinstance(edit_item, dict):
                        _, u = _clip_text_fields_in_budget(
                            edit_item,
                            ('before', 'after', 'anchor', 'context', 'note', 'observed_text', 'review_note'),
                            remaining_proj,
                        )
                        remaining_proj = max(0, remaining_proj - u)
                for comment_item in p_item.get('comments') or []:
                    if isinstance(comment_item, dict):
                        _, u = _clip_text_fields_in_budget(
                            comment_item, ('comment', 'anchor', 'topic'), remaining_proj
                        )
                        remaining_proj = max(0, remaining_proj - u)
                rec_targets: list[dict[str, Any]] = []
                if isinstance(p_item.get('reconciliations'), list):
                    rec_targets.extend(r for r in p_item['reconciliations'] if isinstance(r, dict))
                if isinstance(p_item.get('latest_reconciliation'), dict):
                    rec_targets.append(p_item['latest_reconciliation'])
                for rec_item in rec_targets:
                    for outcome in rec_item.get('outcomes') or []:
                        if isinstance(outcome, dict):
                            _, u = _clip_text_fields_in_budget(
                                outcome, ('observed_text', 'before', 'after'), remaining_proj
                            )
                            remaining_proj = max(0, remaining_proj - u)
        for list_key in ('work_notes', 'pending_work_notes'):
            for note_item in result.get(list_key) or []:
                if not isinstance(note_item, dict):
                    continue
                _, u = _clip_text_fields_in_budget(note_item, ('text', 'source', 'dismiss_reason'), remaining_proj)
                remaining_proj = max(0, remaining_proj - u)
                for rev in note_item.get('revisions') or []:
                    if isinstance(rev, dict):
                        _, ur = _clip_text_fields_in_budget(rev, ('text', 'source', 'note'), remaining_proj)
                        remaining_proj = max(0, remaining_proj - ur)
        _, remaining_proj = self._bound_attachment_lists_in_budget(
            result,
            (
                ('evidence_attachments', ('source_label', 'note')),
                ('unlinked_evidence_attachments', ('source_label', 'note', 'unlink_reason')),
                ('evidence_history', ('source_label', 'note', 'reason')),
                ('submissions', ('disclosure_text', 'note')),
            ),
            remaining_proj,
        )
        latest_sub = result.get('latest_submission')
        if isinstance(latest_sub, dict):
            _, us = _clip_text_fields_in_budget(latest_sub, ('disclosure_text', 'note'), remaining_proj)
            remaining_proj = max(0, remaining_proj - us)

        self._flush_pointer_targets(pending_targets)
        result['dispatch_mode'] = DISPATCH_MODE_IN_APP_POINTER
        result['pointer_only_mode'] = True
        result['has_pointer_only_entries'] = any_pointer_only
        result['bounded'] = True
        result['bound_reason'] = (
            bound_reasons[0]
            if len(bound_reasons) == 1
            else (
                'Local only work-record entries carry passage pointers with zero wording; remaining entries are bounded by in-app size limits.'
                if any_pointer_only
                else f'Work-record entries bounded by in-app size limit ({proj_cap} characters).'
            )
        )
        return result

    def apply_work_record_bounds(
        self,
        record: dict[str, Any],
        *,
        work_used_chars: dict[str, int] | None = None,
        work_used_blocks: dict[str, int] | None = None,
        selections_by_id: dict[str, dict[str, Any]] | _LazySelectionCache | None = None,
    ) -> dict[str, Any]:
        """Bound every entry in a Project work-record snapshot under per-work char and block ceilings."""
        if self.is_pointer_mode:
            return self._apply_work_record_pointer_mode(
                record,
                work_used_chars=work_used_chars,
                work_used_blocks=work_used_blocks,
                selections_by_id=selections_by_id,
            )
        result = copy.deepcopy(record)
        entries = result.get('entries')
        if not isinstance(entries, list):
            return result
        budget = work_used_chars if work_used_chars is not None else {}
        block_budget = work_used_blocks if work_used_blocks is not None else {}
        sel_cache: dict[str, dict[str, Any]] | _LazySelectionCache = (
            selections_by_id if selections_by_id is not None else _LazySelectionCache(self.lib)
        )
        proj_cap = self._project_excerpt_cap()
        any_bounded = False
        bound_reasons: list[str] = []

        for entry in entries:
            if not isinstance(entry, dict):
                continue
            details = entry.get('details') if isinstance(entry.get('details'), dict) else {}
            resolved_wid = _resolve_work_record_entry_work_id(self.lib, entry, selections_by_id=sel_cache)
            missing_in_catalog = (
                bool(resolved_wid)
                and self._catalog is not None
                and not self._work_exists_in_catalog(resolved_wid)
            )
            if resolved_wid and not missing_in_catalog:
                source_policy = self.resolve_source_policy(resolved_wid)
                if source_policy.excerpt_bounded:
                    if self._enforce_work_record_entry_block_bounds(
                        details,
                        resolved_wid,
                        source_policy,
                        block_budget=block_budget,
                        selections_by_id=sel_cache,
                    ):
                        any_bounded = True
                        if source_policy.bound_reason and source_policy.bound_reason not in bound_reasons:
                            bound_reasons.append(source_policy.bound_reason)
                    if source_policy.max_excerpt_chars is not None:
                        any_bounded = True
                        if source_policy.bound_reason and source_policy.bound_reason not in bound_reasons:
                            bound_reasons.append(source_policy.bound_reason)
                        remaining = max(0, source_policy.max_excerpt_chars - budget.get(resolved_wid, 0))
                        _, used = self._bound_work_record_entry_dict(entry, remaining)
                        budget[resolved_wid] = budget.get(resolved_wid, 0) + used
            else:
                has_unresolved = missing_in_catalog or bool(details.get('unresolved_target')) or any(
                    isinstance(details.get(key), str) and details[key].strip()
                    for key in (
                        'work_id',
                        'passage_id',
                        'unit_id',
                        'selection_id',
                        'target_id',
                        'source_work_id',
                        'source_passage_id',
                    )
                )
                has_prose = any(
                    isinstance(details.get(f), str) and bool(details.get(f))
                    for f in _WORK_RECORD_DETAIL_PROSE_FIELDS
                )
                if has_prose and (proj_cap is not None or has_unresolved):
                    cap = proj_cap if proj_cap is not None else self.agent_settings['local_only_max_excerpt_chars']
                    if has_unresolved and proj_cap is not None:
                        cap = min(proj_cap, self.agent_settings['local_only_max_excerpt_chars'])
                    any_bounded = True
                    reason = (
                        'Bounded excerpt enforced because the referenced source could not be verified.'
                        if has_unresolved
                        else f'Bounded excerpt enforced by Project AI policy: at most {cap} characters per agent call.'
                    )
                    if reason not in bound_reasons:
                        bound_reasons.append(reason)
                    bucket_key = '__unresolved__'
                    remaining = max(0, cap - budget.get(bucket_key, 0))
                    _, used = self._bound_work_record_entry_dict(entry, remaining)
                    budget[bucket_key] = budget.get(bucket_key, 0) + used

        latest_fp = result.get('latest_fingerprint')
        if isinstance(latest_fp, dict):
            fp_entry_id = latest_fp.get('entry_id')
            fp_entry_seq = latest_fp.get('entry_seq')
            matched_entry = next(
                (
                    entry
                    for entry in entries
                    if isinstance(entry, dict)
                    and (
                        (isinstance(fp_entry_id, str) and fp_entry_id and entry.get('entry_id') == fp_entry_id)
                        or (fp_entry_seq is not None and entry.get('seq') == fp_entry_seq)
                    )
                ),
                None,
            )
            if matched_entry is not None:
                matched_details = matched_entry.get('details')
                latest_fp['note'] = (
                    matched_details.get('note')
                    if isinstance(matched_details, dict) and isinstance(matched_details.get('note'), str)
                    else ''
                )
            elif proj_cap is not None and isinstance(latest_fp.get('note'), str) and latest_fp['note']:
                any_bounded = True
                reason = f'Bounded excerpt enforced by Project AI policy: at most {proj_cap} characters per agent call.'
                if reason not in bound_reasons:
                    bound_reasons.append(reason)
                bucket_key = '__unresolved__'
                remaining = max(0, proj_cap - budget.get(bucket_key, 0))
                _, used = _clip_text_fields_in_budget(latest_fp, ('note',), remaining)
                budget[bucket_key] = budget.get(bucket_key, 0) + used

        passes = result.get('proofreading_passes')
        if isinstance(passes, list) and proj_cap is not None:
            bucket_key = '__unresolved__'
            cap_reason = f'Bounded excerpt enforced by Project AI policy: at most {proj_cap} characters per agent call.'
            for p_item in passes:
                if not isinstance(p_item, dict):
                    continue
                edits_list = p_item.get('edits')
                if isinstance(edits_list, list):
                    for edit_item in edits_list:
                        if not isinstance(edit_item, dict):
                            continue
                        if any(
                            isinstance(edit_item.get(f), str) and edit_item[f]
                            for f in ('before', 'after', 'anchor', 'context', 'note', 'observed_text', 'review_note')
                        ):
                            any_bounded = True
                            if cap_reason not in bound_reasons:
                                bound_reasons.append(cap_reason)
                        rem = max(0, proj_cap - budget.get(bucket_key, 0))
                        _, used = _clip_text_fields_in_budget(
                            edit_item,
                            ('before', 'after', 'anchor', 'context', 'note', 'observed_text', 'review_note'),
                            rem,
                        )
                        budget[bucket_key] = budget.get(bucket_key, 0) + used
                comments_list = p_item.get('comments')
                if isinstance(comments_list, list):
                    for comment_item in comments_list:
                        if not isinstance(comment_item, dict):
                            continue
                        if any(
                            isinstance(comment_item.get(f), str) and comment_item[f]
                            for f in ('comment', 'anchor', 'topic')
                        ):
                            any_bounded = True
                            if cap_reason not in bound_reasons:
                                bound_reasons.append(cap_reason)
                        rem = max(0, proj_cap - budget.get(bucket_key, 0))
                        _, used = _clip_text_fields_in_budget(
                            comment_item,
                            ('comment', 'anchor', 'topic'),
                            rem,
                        )
                        budget[bucket_key] = budget.get(bucket_key, 0) + used
                rec_targets: list[dict[str, Any]] = []
                recs = p_item.get('reconciliations')
                if isinstance(recs, list):
                    rec_targets.extend(r for r in recs if isinstance(r, dict))
                latest_r = p_item.get('latest_reconciliation')
                if isinstance(latest_r, dict):
                    rec_targets.append(latest_r)
                for rec_item in rec_targets:
                    rec_outcomes = rec_item.get('outcomes')
                    if isinstance(rec_outcomes, list):
                        for outcome in rec_outcomes:
                            if not isinstance(outcome, dict):
                                continue
                            if any(
                                isinstance(outcome.get(f), str) and outcome[f]
                                for f in ('observed_text', 'before', 'after')
                            ):
                                any_bounded = True
                                if cap_reason not in bound_reasons:
                                    bound_reasons.append(cap_reason)
                            rem = max(0, proj_cap - budget.get(bucket_key, 0))
                            _, used = _clip_text_fields_in_budget(
                                outcome,
                                ('observed_text', 'before', 'after'),
                                rem,
                            )
                            budget[bucket_key] = budget.get(bucket_key, 0) + used

        if proj_cap is not None:
            remaining_proj = max(0, proj_cap - budget.get('__unresolved__', 0))
            for list_key in ('work_notes', 'pending_work_notes'):
                note_list = result.get(list_key)
                if not isinstance(note_list, list):
                    continue
                for note_item in note_list:
                    if not isinstance(note_item, dict):
                        continue
                    has_note_prose = any(
                        isinstance(note_item.get(f), str) and bool(note_item.get(f))
                        for f in ('text', 'source', 'dismiss_reason')
                    )
                    clipped_note, used_note = _clip_text_fields_in_budget(
                        note_item,
                        ('text', 'source', 'dismiss_reason'),
                        remaining_proj,
                    )
                    remaining_proj = max(0, remaining_proj - used_note)
                    if clipped_note or has_note_prose:
                        any_bounded = True
                    revs = note_item.get('revisions')
                    if isinstance(revs, list):
                        for rev in revs:
                            if isinstance(rev, dict):
                                has_rev_prose = any(
                                    isinstance(rev.get(f), str) and bool(rev.get(f))
                                    for f in ('text', 'source', 'note')
                                )
                                clipped_rev, used_rev = _clip_text_fields_in_budget(
                                    rev,
                                    ('text', 'source', 'note'),
                                    remaining_proj,
                                )
                                remaining_proj = max(0, remaining_proj - used_rev)
                                if clipped_rev or has_rev_prose:
                                    any_bounded = True
            att_bounded, remaining_proj = self._bound_attachment_lists_in_budget(
                result,
                (
                    ('evidence_attachments', ('source_label', 'note')),
                    ('unlinked_evidence_attachments', ('source_label', 'note', 'unlink_reason')),
                    ('evidence_history', ('source_label', 'note', 'reason')),
                ),
                remaining_proj,
            )
            if att_bounded:
                any_bounded = True
            sub_bounded, remaining_proj = self._bound_attachment_lists_in_budget(
                result,
                (('submissions', ('disclosure_text', 'note')),),
                remaining_proj,
            )
            if sub_bounded:
                any_bounded = True
            latest_sub = result.get('latest_submission')
            if isinstance(latest_sub, dict):
                sub_items = result.get('submissions')
                sub_id = latest_sub.get('submission_id')
                sub_seq = latest_sub.get('seq')
                matched_sub = next(
                    (
                        item
                        for item in (sub_items if isinstance(sub_items, list) else ())
                        if isinstance(item, dict)
                        and (
                            (isinstance(sub_id, str) and sub_id and item.get('submission_id') == sub_id)
                            or (sub_seq is not None and item.get('seq') == sub_seq)
                        )
                    ),
                    None,
                )
                if matched_sub is not None:
                    for field in ('disclosure_text', 'note'):
                        if isinstance(matched_sub.get(field), str):
                            latest_sub[field] = matched_sub[field]
                else:
                    has_sub_prose = any(
                        isinstance(latest_sub.get(f), str) and bool(latest_sub.get(f))
                        for f in ('disclosure_text', 'note')
                    )
                    clipped_sub, used_sub = _clip_text_fields_in_budget(
                        latest_sub,
                        ('disclosure_text', 'note'),
                        remaining_proj,
                    )
                    remaining_proj = max(0, remaining_proj - used_sub)
                    if clipped_sub or has_sub_prose:
                        any_bounded = True
            if any_bounded:
                proj_reason = f'Bounded excerpt enforced by Project AI policy: at most {proj_cap} characters per agent call.'
                if proj_reason not in bound_reasons:
                    bound_reasons.append(proj_reason)
        result['bounded'] = any_bounded
        result['bound_reason'] = (
            bound_reasons[0]
            if len(bound_reasons) == 1
            else (
                'One or more work-record entries reference bounded or local-only sources; excerpts were capped per policy.'
                if any_bounded
                else None
            )
        )
        return result

    def apply_proofread_reconciliation_bounds(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Apply Project AI policy and pointer-mode bounds to ``reconcile-proofread`` output."""
        if self.is_pointer_mode:
            result = copy.deepcopy(payload)
            self._strip_in_app_private_paths(result)
            entry = result.get('entry') if isinstance(result.get('entry'), dict) else None
            resolved_wid = (
                _resolve_work_record_entry_work_id(self.lib, entry)
                if entry is not None
                else None
            )
            require_local = bool(self.effective_restrictions['require_local_only'])
            is_pointer_only = require_local
            pointer: dict[str, Any] | None = None
            body_index: WorkBodyIndex | None = None
            bound_reason: str | None = None
            if resolved_wid:
                if not self._work_exists_in_catalog(resolved_wid):
                    is_pointer_only = True
                    bound_reason = POINTER_ONLY_UNRESOLVED_REASON
                else:
                    decision = self.resolve_source_policy(resolved_wid)
                    is_pointer_only = is_pointer_only or decision.pointer_only
                    bound_reason = decision.bound_reason
                    details = entry.get('details') if isinstance(entry, dict) and isinstance(entry.get('details'), dict) else {}
                    pointer = self._pointer_for_event_dict(details, resolved_wid, decision)
                    if is_pointer_only:
                        body_index = self._work_body_index(resolved_wid)
            if is_pointer_only:
                outcomes = result.get('outcomes')
                if isinstance(outcomes, list):
                    for outcome in outcomes:
                        if isinstance(outcome, dict):
                            for ok in ('observed_text', 'before', 'after', 'note', 'reason'):
                                if isinstance(outcome.get(ok), str):
                                    outcome[ok] = ''
                if entry is not None:
                    self._clear_work_record_entry_pointer_only(
                        entry,
                        work_id=resolved_wid,
                        pointer=pointer,
                        body_index=body_index,
                    )
                result['dispatch_mode'] = DISPATCH_MODE_IN_APP_POINTER
                result['pointer_only'] = True
                if pointer is not None:
                    result['handle'] = pointer['handle']
                    result['passage_pointer'] = pointer
                result['bounded'] = True
                result['bound_reason'] = (
                    bound_reason
                    or 'Proofread reconciliation wording withheld under pointer-only policy.'
                )
                return result
            proj_cap = self._project_excerpt_cap()
            cap = proj_cap if proj_cap is not None else self.in_app_external_max_chars
            remaining = cap
            outcomes = result.get('outcomes')
            if isinstance(outcomes, list):
                for outcome in outcomes:
                    if isinstance(outcome, dict):
                        _, used = _clip_text_fields_in_budget(
                            outcome,
                            ('observed_text', 'before', 'after'),
                            remaining,
                        )
                        remaining = max(0, remaining - used)
            if entry is not None:
                _, used = self._bound_work_record_entry_dict(entry, remaining)
                remaining = max(0, remaining - used)
            result['dispatch_mode'] = DISPATCH_MODE_IN_APP_POINTER
            result['pointer_only'] = False
            if pointer is not None:
                result['handle'] = pointer['handle']
                result['passage_pointer'] = pointer
            result['bounded'] = True
            result['bound_reason'] = (
                bound_reason
                or f'Bounded by in-app size limit ({cap} characters).'
            )
            return result

        proj_cap = self._project_excerpt_cap()
        if proj_cap is None:
            return payload
        result = copy.deepcopy(payload)
        remaining = proj_cap
        outcomes = result.get('outcomes')
        if isinstance(outcomes, list):
            for outcome in outcomes:
                if not isinstance(outcome, dict):
                    continue
                _, used = _clip_text_fields_in_budget(
                    outcome,
                    ('observed_text', 'before', 'after'),
                    remaining,
                )
                remaining = max(0, remaining - used)
        entry = result.get('entry')
        if isinstance(entry, dict):
            _, used = self._bound_work_record_entry_dict(entry, remaining)
            remaining = max(0, remaining - used)
        result['bounded'] = True
        result['bound_reason'] = (
            f'Bounded excerpt enforced by Project AI policy: at most {proj_cap} characters per agent call.'
        )
        return result

    @staticmethod
    def _bound_attachment_lists_in_budget(
        container: dict[str, Any],
        list_specs: tuple[tuple[str, tuple[str, ...]], ...],
        remaining: int,
    ) -> tuple[bool, int]:
        """Bound evidence attachment prose fields under a single shared character budget."""
        any_bounded = False
        cur_remaining = max(0, remaining)
        for list_key, fields in list_specs:
            items = container.get(list_key)
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                has_prose = any(isinstance(item.get(f), str) and bool(item.get(f)) for f in fields)
                clipped, used = _clip_text_fields_in_budget(item, fields, cur_remaining)
                cur_remaining = max(0, cur_remaining - used)
                if clipped or has_prose:
                    any_bounded = True
        return any_bounded, cur_remaining

    def apply_attachment_list_bounds(self, result: dict[str, Any]) -> dict[str, Any]:
        """Bound evidence attachment listings returned by ``work-record list-evidence`` under Project AI policy."""
        if self.is_pointer_mode:
            out = copy.deepcopy(result)
            self._strip_in_app_private_paths(out)
            require_local = bool(self.effective_restrictions['require_local_only'])
            proj_cap = self._project_excerpt_cap()
            remaining = proj_cap if proj_cap is not None else self.in_app_external_max_chars
            any_pointer_only = False
            list_specs = (
                ('linked_attachments', ('source_label', 'note')),
                ('unlinked_attachments', ('source_label', 'note', 'unlink_reason')),
                ('history', ('source_label', 'note', 'reason')),
            )
            for list_key, fields in list_specs:
                items = out.get(list_key)
                if not isinstance(items, list):
                    continue
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    wid = resolve_usage_work_id(self.lib, item)
                    is_local = require_local
                    if wid:
                        if not self._work_exists_in_catalog(wid):
                            is_local = True
                        else:
                            is_local = is_local or self.resolve_source_policy(wid).pointer_only
                    if is_local:
                        any_pointer_only = True
                        for fk in (*fields, 'excerpt', 'quotation'):
                            if isinstance(item.get(fk), str):
                                item[fk] = ''
                        item['pointer_only'] = True
                    else:
                        _, used = _clip_text_fields_in_budget(item, fields, remaining)
                        remaining = max(0, remaining - used)
                        item['pointer_only'] = False
            out['dispatch_mode'] = DISPATCH_MODE_IN_APP_POINTER
            out['pointer_only_mode'] = True
            out['has_pointer_only_results'] = any_pointer_only
            out['bounded'] = True
            out['bound_reason'] = (
                'Attachment notes referencing Local only sources were withheld; remaining attachment notes are bounded by in-app size limits.'
                if any_pointer_only
                else f'Attachment notes bounded by in-app size limit ({proj_cap if proj_cap is not None else self.in_app_external_max_chars} characters).'
            )
            return out

        proj_cap = self._project_excerpt_cap()
        if proj_cap is None:
            result['bounded'] = False
            result['bound_reason'] = None
            return result
        any_bounded, _ = self._bound_attachment_lists_in_budget(
            result,
            (
                ('linked_attachments', ('source_label', 'note')),
                ('unlinked_attachments', ('source_label', 'note', 'unlink_reason')),
                ('history', ('source_label', 'note', 'reason')),
            ),
            proj_cap,
        )
        result['bounded'] = any_bounded
        result['bound_reason'] = (
            f'Bounded excerpt enforced by Project AI policy: at most {proj_cap} characters per agent call.'
            if any_bounded
            else None
        )
        return result

    @staticmethod
    def _is_note_field_key(key: Any) -> bool:
        if not isinstance(key, str):
            return False
        norm = key.strip().casefold()
        return norm in ('notes', 'note') or norm.endswith('.notes') or norm.endswith('.note')

    def _resolve_correction_target_work_id(
        self,
        target_id: str | None = None,
        target: dict[str, Any] | None = None,
    ) -> str | None:
        if isinstance(target, dict):
            if isinstance(target.get('work_id'), str) and target['work_id'].strip():
                return target['work_id'].strip()
            tid = target['id'].strip() if isinstance(target.get('id'), str) and target['id'].strip() else None
            scope = target.get('scope')
            if tid:
                if scope == 'work':
                    return tid
                if scope == 'passage':
                    return lookup_passage_work_id(self.lib, tid)
                if scope == 'section':
                    return lookup_section_work_id(self.lib, tid)
        if isinstance(target_id, str) and target_id.strip():
            clean_id = target_id.strip()
            if self._work_exists_in_catalog(clean_id):
                return clean_id
            sec_wid = lookup_section_work_id(self.lib, clean_id)
            if sec_wid:
                return sec_wid
            return lookup_passage_work_id(self.lib, clean_id)
        return None

    def apply_correction_show_bounds(self, raw: dict[str, Any]) -> dict[str, Any]:
        """Enforce single per-work char and block budgets across `correction show` prose and evidence."""
        result = copy.deepcopy(raw)
        target = result.get('target') if isinstance(result.get('target'), dict) else None
        work_id = self._resolve_correction_target_work_id(target=target)
        source_policy = self.resolve_source_policy(work_id or '')
        forbid_reading = bool(self.effective_restrictions.get('forbid_reading'))
        if not source_policy.excerpt_bounded and not forbid_reading:
            result['bounded'] = False
            result['bound_reason'] = None
            result['bound_scope'] = 'none'
            result['source_permission'] = source_policy.source_permission
            return result

        max_blocks = 0 if forbid_reading else source_policy.max_excerpt_blocks
        zero_blocks = max_blocks is not None and max_blocks <= 0
        remaining: int | None = 0 if (forbid_reading or zero_blocks) else source_policy.max_excerpt_chars
        used_block_ids: set[str] = set()
        used_blocks = 0
        any_evidence_block_dropped = False

        def _clip_str(val: str) -> str:
            nonlocal remaining
            if remaining is None or not val:
                return val
            if remaining <= 0:
                return ''
            clipped, was_clipped = truncate_excerpt(val, remaining)
            remaining = 0 if was_clipped else max(0, remaining - len(clipped))
            return clipped

        def _clip_str_list(container: dict[str, Any], key: str) -> None:
            vals = container.get(key)
            if not isinstance(vals, list) or remaining is None:
                return
            clipped_list: list[Any] = []
            for item_val in vals:
                if isinstance(item_val, str):
                    if not item_val:
                        clipped_list.append(item_val)
                        continue
                    clipped_val = _clip_str(item_val)
                    if clipped_val:
                        clipped_list.append(clipped_val)
                else:
                    clipped_list.append(item_val)
            container[key] = clipped_list

        def _clip_nested_dict_prose(obj: dict[str, Any]) -> None:
            if remaining is None:
                return
            for text_key in ('evidence', 'notes'):
                if isinstance(obj.get(text_key), str):
                    obj[text_key] = _clip_str(obj[text_key])
            loc = obj.get('locator')
            if isinstance(loc, dict):
                for loc_key in ('evidence', 'notes'):
                    if isinstance(loc.get(loc_key), str):
                        loc[loc_key] = _clip_str(loc[loc_key])

        def _clip_evidence_value(container: dict[str, Any], key: str = 'evidence') -> None:
            nonlocal used_blocks
            ev_val = container.get(key)
            if isinstance(ev_val, str):
                container[key] = _clip_str(ev_val)
                return
            if not isinstance(ev_val, list):
                return
            for idx, elem in enumerate(ev_val):
                if isinstance(elem, str):
                    ev_val[idx] = _clip_str(elem)
                elif isinstance(elem, dict):
                    has_source_quote = any(
                        isinstance(elem.get(qk), str) and bool(elem.get(qk))
                        for qk in ('quote', 'text', 'excerpt')
                    )
                    if max_blocks is not None and has_source_quote:
                        if remaining is not None and remaining <= 0:
                            for qk in ('quote', 'text', 'excerpt'):
                                if isinstance(elem.get(qk), str):
                                    elem[qk] = ''
                        else:
                            src_id = elem.get('source_id')
                            bkey = (
                                src_id.strip()
                                if isinstance(src_id, str) and src_id.strip()
                                else f'__ref_{id(elem)}_{idx}'
                            )
                            if bkey not in used_block_ids:
                                if used_blocks >= max_blocks:
                                    for qk in ('quote', 'text', 'excerpt'):
                                        if isinstance(elem.get(qk), str):
                                            elem[qk] = ''
                                else:
                                    used_block_ids.add(bkey)
                                    used_blocks += 1
                    for prose_key in ('quote', 'summary', 'text', 'excerpt', 'evidence', 'notes'):
                        if isinstance(elem.get(prose_key), str):
                            elem[prose_key] = _clip_str(elem[prose_key])
                    if isinstance(elem.get('locator'), dict):
                        _clip_nested_dict_prose(elem['locator'])

        def _bound_draft_change_dict(change: dict[str, Any], field_key: Any) -> None:
            _clip_evidence_value(change, 'evidence')
            if isinstance(change.get('notes'), str):
                change['notes'] = _clip_str(change['notes'])
            eff_key = field_key if field_key is not None else (change.get('field') or change.get('key'))
            if self._is_note_field_key(eff_key):
                for val_key in ('value', 'proposed', 'current', 'raw_value', 'display_value'):
                    if isinstance(change.get(val_key), str):
                        change[val_key] = _clip_str(change[val_key])
            elif isinstance(change.get('value'), dict):
                _clip_nested_dict_prose(change['value'])

        def _bound_review_item_dict(item: dict[str, Any], _depth: int = 0) -> None:
            if _depth > 4:
                return
            _clip_evidence_value(item, 'evidence')
            _clip_evidence_value(item, 'saved_evidence')
            if isinstance(item.get('notes'), str):
                item['notes'] = _clip_str(item['notes'])
            field_key = item.get('field') or item.get('key')
            if self._is_note_field_key(field_key):
                for val_key in ('value', 'queued_value', 'saved_value', 'proposed', 'current'):
                    if isinstance(item.get(val_key), str):
                        item[val_key] = _clip_str(item[val_key])
            elif isinstance(item.get('value'), dict):
                _clip_nested_dict_prose(item['value'])
            _clip_str_list(item, 'reasons')
            for dec_key in ('decision', 'previous_decision'):
                dec = item.get(dec_key)
                if isinstance(dec, dict):
                    _clip_evidence_value(dec, 'saved_evidence')
                    if self._is_note_field_key(field_key) and isinstance(dec.get('saved_value'), str):
                        dec['saved_value'] = _clip_str(dec['saved_value'])
                    if isinstance(dec.get('snapshot'), dict):
                        _bound_review_item_dict(dec['snapshot'], _depth + 1)

        evidence_items = result.get('evidence')
        if isinstance(evidence_items, list):
            for idx, ev in enumerate(evidence_items):
                if not isinstance(ev, dict):
                    continue
                text = ev.get('text')
                if not isinstance(text, str) or not text:
                    continue
                ev_id = ev.get('id')
                block_key = ev_id.strip() if isinstance(ev_id, str) and ev_id.strip() else f'__ev_{idx}'
                is_new_block = block_key not in used_block_ids
                if (max_blocks is not None and is_new_block and used_blocks >= max_blocks) or (
                    remaining is not None and remaining <= 0
                ):
                    ev['text'] = ''
                    ev['bounded'] = True
                    any_evidence_block_dropped = True
                    continue
                if remaining is not None:
                    clipped, was_clipped = truncate_excerpt(text, remaining)
                    ev['text'] = clipped
                    remaining = 0 if was_clipped else max(0, remaining - len(clipped))
                    if was_clipped:
                        any_evidence_block_dropped = True
                if is_new_block:
                    used_block_ids.add(block_key)
                    used_blocks += 1
                ev['bounded'] = True

        if target is not None:
            preview_val = target.get('preview')
            if isinstance(preview_val, str) and preview_val:
                preview_exceeds_block_cap = max_blocks is not None and (
                    max_blocks <= 0
                    or any_evidence_block_dropped
                    or (
                        max_blocks < 2
                        and (
                            not isinstance(evidence_items, list)
                            or len(evidence_items) != 1
                            or (
                                is_strict_int(target.get('block_count'))
                                and target['block_count'] > 1
                            )
                        )
                    )
                )
                if forbid_reading or preview_exceeds_block_cap:
                    target['preview'] = ''
                else:
                    target['preview'] = _clip_str(preview_val)
            if isinstance(target.get('headings'), list):
                if forbid_reading or (max_blocks is not None and (max_blocks <= 0 or any_evidence_block_dropped)):
                    target['headings'] = []
                else:
                    if max_blocks is not None and len(target['headings']) > max_blocks:
                        target['headings'] = target['headings'][:max_blocks]
                    _clip_str_list(target, 'headings')
            if isinstance(target.get('notes'), str):
                target['notes'] = _clip_str(target['notes'])
            for bib_key in ('bibliography', 'source_bibliography'):
                if isinstance(target.get(bib_key), dict):
                    _clip_nested_dict_prose(target[bib_key])

        if isinstance(result.get('notes'), str):
            result['notes'] = _clip_str(result['notes'])

        fields_list = result.get('fields')
        if isinstance(fields_list, list):
            for entry in fields_list:
                if not isinstance(entry, dict):
                    continue
                _clip_evidence_value(entry, 'evidence')
                if isinstance(entry.get('notes'), str):
                    entry['notes'] = _clip_str(entry['notes'])
                field_key = entry.get('key') or entry.get('field')
                if self._is_note_field_key(field_key):
                    for val_key in ('value', 'raw_value', 'display_value', 'inherited_value', 'proposed', 'current'):
                        if isinstance(entry.get(val_key), str):
                            entry[val_key] = _clip_str(entry[val_key])
                elif isinstance(entry.get('value'), dict):
                    _clip_nested_dict_prose(entry['value'])

        draft_changes = result.get('draft_changes')
        if isinstance(draft_changes, dict):
            for fk, change in list(draft_changes.items()):
                if isinstance(change, dict):
                    _bound_draft_change_dict(change, fk)
                elif self._is_note_field_key(fk) and isinstance(change, str):
                    draft_changes[fk] = _clip_str(change)
        elif isinstance(draft_changes, list):
            for change in draft_changes:
                if isinstance(change, dict):
                    _bound_draft_change_dict(change, None)

        items_list = result.get('items')
        if isinstance(items_list, list):
            for item in items_list:
                if isinstance(item, dict):
                    _bound_review_item_dict(item)

        recs_list = result.get('recommendations')
        if isinstance(recs_list, list):
            for rec in recs_list:
                if not isinstance(rec, dict):
                    continue
                _clip_evidence_value(rec, 'evidence')
                for rec_key in ('recommendation', 'reason', 'strength_reason', 'notes'):
                    if isinstance(rec.get(rec_key), str):
                        rec[rec_key] = _clip_str(rec[rec_key])
                _clip_str_list(rec, 'reasons')
                if isinstance(rec.get('items'), list):
                    for sub_item in rec['items']:
                        if isinstance(sub_item, dict):
                            _bound_review_item_dict(sub_item)

        for list_key in ('events', 'history', 'curation'):
            entries = result.get(list_key)
            if isinstance(entries, list):
                for ev_entry in entries:
                    if not isinstance(ev_entry, dict):
                        continue
                    if remaining is not None:
                        used_ev = self._bound_curation_event_prose(ev_entry, remaining)
                        remaining = max(0, remaining - used_ev)
                    if self._is_note_field_key(ev_entry.get('field')) and isinstance(ev_entry.get('value'), str):
                        ev_entry['value'] = _clip_str(ev_entry['value'])

        result['bounded'] = True
        result['bound_reason'] = (
            'Reading source excerpts is forbidden by Project AI policy.'
            if forbid_reading
            else source_policy.bound_reason
        )
        result['bound_scope'] = (
            'project_policy'
            if (forbid_reading and source_policy.bound_scope == 'none')
            else source_policy.bound_scope
        )
        result['source_permission'] = source_policy.source_permission
        result['max_excerpt_chars'] = 0 if forbid_reading else source_policy.max_excerpt_chars
        result['max_excerpt_blocks'] = 0 if forbid_reading else source_policy.max_excerpt_blocks
        if self.is_pointer_mode:
            if isinstance(result.get('target'), dict):
                self._strip_in_app_private_paths(result['target'])
                if source_policy.pointer_only:
                    corr_body_index = self._work_body_index(source_policy.work_id)
                    self._sanitize_pointer_heading_fields(result['target'], body_index=corr_body_index)
                    if isinstance(result['target'].get('title'), str):
                        safe_t, _ = sanitize_pointer_heading(
                            result['target']['title'],
                            body_index=corr_body_index,
                            require_body_index=True,
                        )
                        result['target']['title'] = safe_t
            if isinstance(result.get('evidence'), list):
                for ev in result['evidence']:
                    if isinstance(ev, dict):
                        self._strip_in_app_private_paths(ev)
            self._strip_in_app_private_paths(result)
            t_scope_raw = target.get('scope') if isinstance(target, dict) else None
            t_id_raw = str(target.get('id') or '').strip() if isinstance(target, dict) else ''
            if t_scope_raw in ('passage', 'section', 'work') and t_id_raw:
                ptr_scope_c: PointerScope = t_scope_raw
                ptr_tid_c = t_id_raw
            else:
                ptr_scope_c = 'work'
                ptr_tid_c = source_policy.work_id
            pointer = self._mint_pointer(
                scope=ptr_scope_c,
                target_id=ptr_tid_c,
                work_id=source_policy.work_id,
                decision=source_policy,
                passage_id=ptr_tid_c if ptr_scope_c == 'passage' else None,
                section_id=ptr_tid_c if ptr_scope_c == 'section' else None,
            )
            result['dispatch_mode'] = DISPATCH_MODE_IN_APP_POINTER
            result['pointer_only'] = source_policy.pointer_only
            result['handle'] = pointer['handle']
            result['passage_pointer'] = pointer
        return result

    def apply_correction_preview_bounds(self, raw: dict[str, Any], target_id: str) -> dict[str, Any]:
        """Enforce single per-work char budget across `correction preview` note diffs and warnings."""
        result = copy.deepcopy(raw)
        work_id = self._resolve_correction_target_work_id(target_id=target_id)
        source_policy = self.resolve_source_policy(work_id or '')
        forbid_reading = bool(self.effective_restrictions.get('forbid_reading'))
        if not source_policy.excerpt_bounded and not forbid_reading:
            result['bounded'] = False
            result['bound_reason'] = None
            result['bound_scope'] = 'none'
            result['source_permission'] = source_policy.source_permission
            return result

        max_blocks = 0 if forbid_reading else source_policy.max_excerpt_blocks
        zero_blocks = max_blocks is not None and max_blocks <= 0
        remaining: int | None = 0 if (forbid_reading or zero_blocks) else source_policy.max_excerpt_chars

        if remaining is not None:
            changes = result.get('changes')
            if isinstance(changes, list):
                for change in changes:
                    if not isinstance(change, dict) or not self._is_note_field_key(change.get('field')):
                        continue
                    for ck in ('before', 'after'):
                        val = change.get(ck)
                        if isinstance(val, str) and val:
                            if remaining <= 0:
                                change[ck] = ''
                            else:
                                clipped, was_clipped = truncate_excerpt(val, remaining)
                                change[ck] = clipped
                                remaining = 0 if was_clipped else max(0, remaining - len(clipped))
            citation = result.get('citation')
            if isinstance(citation, dict) and isinstance(citation.get('warnings'), list):
                bounded_warnings: list[Any] = []
                for w in citation['warnings']:
                    if isinstance(w, str) and w and not self._is_static_citation_warning(w):
                        if remaining <= 0:
                            continue
                        clipped, was_clipped = truncate_excerpt(w, remaining)
                        remaining = 0 if was_clipped else max(0, remaining - len(clipped))
                        if clipped:
                            bounded_warnings.append(clipped)
                    else:
                        bounded_warnings.append(w)
                citation['warnings'] = bounded_warnings

        result['bounded'] = True
        result['bound_reason'] = (
            'Reading source excerpts is forbidden by Project AI policy.'
            if forbid_reading
            else source_policy.bound_reason
        )
        result['bound_scope'] = (
            'project_policy'
            if (forbid_reading and source_policy.bound_scope == 'none')
            else source_policy.bound_scope
        )
        result['source_permission'] = source_policy.source_permission
        result['max_excerpt_chars'] = 0 if forbid_reading else source_policy.max_excerpt_chars
        result['max_excerpt_blocks'] = 0 if forbid_reading else source_policy.max_excerpt_blocks
        if self.is_pointer_mode:
            if source_policy.pointer_only:
                preview_body_index = self._work_body_index(source_policy.work_id)
                for prose_key in ('evidence', 'notes', 'note', 'excerpt', 'quotation', 'text'):
                    if isinstance(result.get(prose_key), str):
                        result[prose_key] = ''
                self._sanitize_pointer_heading_fields(result, body_index=preview_body_index)
                if isinstance(result.get('target'), dict):
                    self._sanitize_pointer_heading_fields(result['target'], body_index=preview_body_index)
                if isinstance(result.get('changes'), list):
                    for ch in result['changes']:
                        if isinstance(ch, dict):
                            for ck in ('before', 'after', 'evidence', 'notes', 'note'):
                                if isinstance(ch.get(ck), str):
                                    ch[ck] = ''
            if isinstance(result.get('citation'), dict):
                result['citation'] = self._apply_cite_pointer_mode(result['citation'], source_policy)
            self._strip_in_app_private_paths(result)
            clean_tid = target_id.strip() if isinstance(target_id, str) and target_id.strip() else source_policy.work_id
            ptr_scope_p: PointerScope = (
                'work'
                if clean_tid == source_policy.work_id
                else ('section' if lookup_section_work_id(self.lib, clean_tid) else 'passage')
            )
            pointer = self._mint_pointer(
                scope=ptr_scope_p,
                target_id=clean_tid,
                work_id=source_policy.work_id,
                decision=source_policy,
                passage_id=clean_tid if ptr_scope_p == 'passage' else None,
                section_id=clean_tid if ptr_scope_p == 'section' else None,
            )
            result['dispatch_mode'] = DISPATCH_MODE_IN_APP_POINTER
            result['pointer_only'] = source_policy.pointer_only
            result['handle'] = pointer['handle']
            result['passage_pointer'] = pointer
        return result

    def _apply_selection_pointer_mode(
        self,
        raw: dict[str, Any],
        source_policy: SourcePolicyDecision,
    ) -> dict[str, Any]:
        result = copy.deepcopy(raw)
        work_id = source_policy.work_id
        sel_id = str(result.get('id') or result.get('selection_id') or '').strip()
        unit_id = str(result.get('unit_id') or '').strip() or None
        raw_ranges = result.get('source_ranges') if isinstance(result.get('source_ranges'), list) else []
        first_block_id = next(
            (
                str(r['block_id'])
                for r in raw_ranges
                if isinstance(r, dict) and isinstance(r.get('block_id'), str) and r['block_id'].strip()
            ),
            None,
        )
        raw_loc = (
            result.get('locator')
            if isinstance(result.get('locator'), dict)
            else (result.get('citation_locator') if isinstance(result.get('citation_locator'), dict) else None)
        )
        raw_heading = result.get('unit_title') or result.get('title')
        pointer = self._mint_pointer(
            scope='selection' if sel_id else ('unit' if unit_id else 'work'),
            target_id=sel_id or unit_id or work_id,
            work_id=work_id,
            decision=source_policy,
            heading=raw_heading,
            raw_locator=raw_loc,
            unit_id=unit_id,
            selection_id=sel_id or None,
            block_id=first_block_id,
        )

        if source_policy.pointer_only:
            body_index = self._work_body_index(work_id)
            clean_loc = pointer['locator']
            for field in ('quotation', 'excerpt', 'notes'):
                if field in result:
                    result[field] = ''
            self._sanitize_pointer_heading_fields(result, body_index=body_index)
            self._sanitize_pointer_attribution_fields(result, body_index=body_index)
            if isinstance(result.get('title'), str) and result['title'].strip():
                safe_sel_title, _ = sanitize_pointer_heading(
                    result['title'],
                    body_index=body_index,
                    require_body_index=True,
                )
                result['title'] = safe_sel_title
            if isinstance(result.get('source_identity'), dict):
                self._sanitize_pointer_heading_fields(result['source_identity'], body_index=body_index)
            if 'locator' in result:
                result['locator'] = copy.deepcopy(clean_loc)
            if 'citation_locator' in result:
                result['citation_locator'] = copy.deepcopy(clean_loc)
            if isinstance(result.get('component_locators'), list):
                for comp_loc in result['component_locators']:
                    if isinstance(comp_loc, dict) and 'locator' in comp_loc:
                        comp_loc['locator'] = sanitize_pointer_locator(
                            comp_loc.get('locator'),
                            body_index=body_index,
                            require_body_index=True,
                        )
            rcpt = result.get('quotation_receipt')
            if isinstance(rcpt, dict):
                rcpt['bounded'] = True
                rcpt['pointer_only'] = True
                rcpt['handle'] = pointer['handle']
                rcpt['passage_pointer'] = copy.deepcopy(pointer)
                for prose_key in ('quotation', 'excerpt', 'notes'):
                    rcpt.pop(prose_key, None)
                self._sanitize_pointer_heading_fields(rcpt, body_index=body_index)
                self._sanitize_pointer_attribution_fields(rcpt, body_index=body_index)
                if isinstance(rcpt.get('source_identity'), dict):
                    self._sanitize_pointer_heading_fields(rcpt['source_identity'], body_index=body_index)
                if 'locator' in rcpt:
                    rcpt['locator'] = copy.deepcopy(clean_loc)
                if isinstance(rcpt.get('component_locators'), list):
                    for comp_loc in rcpt['component_locators']:
                        if isinstance(comp_loc, dict) and 'locator' in comp_loc:
                            comp_loc['locator'] = sanitize_pointer_locator(
                                comp_loc.get('locator'),
                                body_index=body_index,
                                require_body_index=True,
                            )
                if isinstance(rcpt.get('locator_warnings'), list):
                    rcpt['locator_warnings'] = self._filter_static_warnings(rcpt['locator_warnings'])
            if isinstance(result.get('locator_warnings'), list):
                result['locator_warnings'] = self._filter_static_warnings(result['locator_warnings'])
            if isinstance(result.get('warnings'), list):
                result['warnings'] = self._filter_static_warnings(result['warnings'])
            if isinstance(result.get('work_record_entry'), dict):
                self._clear_work_record_entry_pointer_only(
                    result['work_record_entry'],
                    work_id=work_id,
                    pointer=pointer,
                    body_index=body_index,
                )
            self._strip_in_app_private_paths(result)
            result['dispatch_mode'] = DISPATCH_MODE_IN_APP_POINTER
            result['pointer_only'] = True
            result['handle'] = pointer['handle']
            result['passage_pointer'] = pointer
            result['bounded'] = True
            result['bound_reason'] = source_policy.bound_reason
            result['bound_scope'] = source_policy.bound_scope
            result['source_permission'] = source_policy.source_permission
            result['max_excerpt_chars'] = 0
            result['max_excerpt_blocks'] = 0
            return result

        # External AI allowed in pointer mode: apply size-bounded selection pass without mutating dispatch_mode.
        bounded = self._apply_selection_bounds_core(raw, source_policy)
        self._strip_in_app_private_paths(bounded)
        bounded['dispatch_mode'] = DISPATCH_MODE_IN_APP_POINTER
        bounded['pointer_only'] = False
        bounded['handle'] = pointer['handle']
        bounded['passage_pointer'] = pointer
        return bounded

    def apply_selection_bounds(
        self,
        raw: dict[str, Any],
        source_policy: SourcePolicyDecision,
    ) -> dict[str, Any]:
        """Bound quotation prose returned by `selection` or `create-selection` on bounded works."""
        if self.is_pointer_mode:
            return self._apply_selection_pointer_mode(raw, source_policy)
        return self._apply_selection_bounds_core(raw, source_policy)

    def _apply_selection_bounds_core(
        self,
        raw: dict[str, Any],
        source_policy: SourcePolicyDecision,
    ) -> dict[str, Any]:
        """Shared bounded-excerpt selection enforcement (used by CLI mode and External AI pointer mode)."""
        result = copy.deepcopy(raw)
        if not source_policy.excerpt_bounded:
            result['bounded'] = False
            result['bound_reason'] = None
            result['bound_scope'] = 'none'
            result['source_permission'] = source_policy.source_permission
            return result
        if source_policy.max_excerpt_blocks is not None:
            sel_id = result.get('id')
            wr_entry = result.get('work_record_entry')
            wr_details = (
                wr_entry.get('details')
                if isinstance(wr_entry, dict) and isinstance(wr_entry.get('details'), dict)
                else None
            )
            local_sel_cache = _LazySelectionCache(
                self.lib,
                target_id=sel_id.strip() if isinstance(sel_id, str) and sel_id.strip() else None,
            )
            block_q, kept_ranges, block_clipped, _ = self._bound_selection_quotation_by_blocks(
                quotation=result.get('quotation'),
                selection_id=sel_id,
                expected_work_id=source_policy.work_id,
                max_blocks=source_policy.max_excerpt_blocks,
                selections_by_id=local_sel_cache,
            )
            if block_clipped:
                if kept_ranges is not None:
                    result['source_ranges'] = kept_ranges
                if block_q is not None and isinstance(result.get('quotation'), str):
                    result['quotation'] = block_q
                kept_block_ids = {
                    str(r['block_id'])
                    for r in (kept_ranges or [])
                    if isinstance(r, dict) and isinstance(r.get('block_id'), str)
                }

                def _filter_comp_locs(comp_locs: Any) -> list[dict[str, Any]]:
                    kept_comp_locs: list[dict[str, Any]] = []
                    if not isinstance(comp_locs, list):
                        return kept_comp_locs
                    for comp_loc in comp_locs:
                        if not isinstance(comp_loc, dict):
                            continue
                        cl_ranges = comp_loc.get('source_ranges')
                        if isinstance(cl_ranges, list) and any(
                            isinstance(r, dict) and r.get('block_id') in kept_block_ids for r in cl_ranges
                        ):
                            comp_loc_copy = copy.deepcopy(comp_loc)
                            comp_loc_copy['source_ranges'] = [
                                r for r in cl_ranges
                                if isinstance(r, dict) and r.get('block_id') in kept_block_ids
                            ]
                            kept_comp_locs.append(comp_loc_copy)
                    return kept_comp_locs

                if isinstance(result.get('component_locators'), list):
                    result['component_locators'] = _filter_comp_locs(result['component_locators'])
                if isinstance(result.get('quotation_receipt'), dict):
                    rcpt = result['quotation_receipt']
                    rcpt['bounded'] = True
                    if isinstance(rcpt.get('source_coordinates'), dict) and kept_ranges is not None:
                        rcpt['source_coordinates']['source_ranges'] = copy.deepcopy(kept_ranges)
                        if isinstance(rcpt['source_coordinates'].get('source_anchors'), list):
                            rcpt['source_coordinates']['source_anchors'] = [
                                copy.deepcopy(a)
                                for a in rcpt['source_coordinates']['source_anchors']
                                if isinstance(a, dict) and a.get('block_id') in kept_block_ids
                            ]
                    if isinstance(rcpt.get('component_locators'), list):
                        rcpt['component_locators'] = _filter_comp_locs(rcpt['component_locators'])
            if wr_details is not None and isinstance(wr_details.get('quotation'), str):
                wr_block_q, _, wr_clipped, _ = self._bound_selection_quotation_by_blocks(
                    quotation=wr_details.get('quotation'),
                    selection_id=sel_id,
                    expected_work_id=source_policy.work_id,
                    max_blocks=source_policy.max_excerpt_blocks,
                    selections_by_id=local_sel_cache,
                )
                if wr_clipped and wr_block_q is not None:
                    wr_details['quotation'] = wr_block_q
        if source_policy.max_excerpt_chars is not None:
            remaining = source_policy.max_excerpt_chars

            def _clip_or_clear(val: str) -> str:
                nonlocal remaining
                if remaining <= 0:
                    return ''
                clipped_val, _ = truncate_excerpt(val, remaining)
                remaining = max(0, remaining - len(clipped_val))
                return clipped_val

            if isinstance(result.get('quotation'), str):
                result['quotation'] = _clip_or_clear(result['quotation'])
            _, wr_used = self._bound_attached_work_record_entry(result, remaining)
            remaining = max(0, remaining - wr_used)
            rcpt = result.get('quotation_receipt')
            if isinstance(rcpt, dict):
                rcpt['bounded'] = True
                for prose_key in ('quotation', 'excerpt'):
                    rcpt.pop(prose_key, None)
                if isinstance(rcpt.get('locator'), dict):
                    rcpt['locator'] = copy.deepcopy(rcpt['locator'])
            if isinstance(result.get('locator'), dict):
                result['locator'] = copy.deepcopy(result['locator'])
            if isinstance(result.get('citation_locator'), dict):
                result['citation_locator'] = copy.deepcopy(result['citation_locator'])

            visited_locator_ids: set[int] = set()
            clipped_evidence_cache: dict[str, str] = {}

            def _bound_locator_evidence(loc: Any) -> None:
                if not isinstance(loc, dict) or id(loc) in visited_locator_ids:
                    return
                visited_locator_ids.add(id(loc))
                if isinstance(loc.get('evidence'), str):
                    raw_ev = loc['evidence']
                    if raw_ev not in clipped_evidence_cache:
                        clipped_evidence_cache[raw_ev] = _clip_or_clear(raw_ev)
                    loc['evidence'] = clipped_evidence_cache[raw_ev]

            _bound_locator_evidence(result.get('locator'))
            _bound_locator_evidence(result.get('citation_locator'))
            if isinstance(rcpt, dict):
                _bound_locator_evidence(rcpt.get('locator'))

            comp_source = (
                rcpt['component_locators']
                if isinstance(rcpt, dict) and isinstance(rcpt.get('component_locators'), list)
                else result.get('component_locators')
            )
            if isinstance(comp_source, list):
                for comp_loc in comp_source:
                    if isinstance(comp_loc, dict):
                        _bound_locator_evidence(comp_loc.get('locator'))
                if isinstance(rcpt, dict) and isinstance(rcpt.get('component_locators'), list) and isinstance(
                    result.get('component_locators'), list
                ):
                    result['component_locators'] = copy.deepcopy(rcpt['component_locators'])

            clipped_warnings_cache: dict[str, str] = {}

            def _bound_warning_list(raw_list: Any) -> list[str]:
                kept_w: list[str] = []
                if not isinstance(raw_list, list):
                    return kept_w
                for w in raw_list:
                    if not isinstance(w, str):
                        continue
                    if self._is_static_citation_warning(w):
                        kept_w.append(w)
                        continue
                    if w not in clipped_warnings_cache:
                        clipped_warnings_cache[w] = _clip_or_clear(w)
                    clipped_w = clipped_warnings_cache[w]
                    if clipped_w:
                        kept_w.append(clipped_w)
                return kept_w

            if isinstance(rcpt, dict) and isinstance(rcpt.get('locator_warnings'), list):
                rcpt['locator_warnings'] = _bound_warning_list(rcpt['locator_warnings'])
                if isinstance(result.get('locator_warnings'), list):
                    result['locator_warnings'] = list(rcpt['locator_warnings'])
            elif isinstance(result.get('locator_warnings'), list):
                result['locator_warnings'] = _bound_warning_list(result['locator_warnings'])
            if isinstance(result.get('warnings'), list):
                result['warnings'] = _bound_warning_list(result['warnings'])
        result['bounded'] = True
        result['bound_reason'] = source_policy.bound_reason
        result['bound_scope'] = source_policy.bound_scope
        result['source_permission'] = source_policy.source_permission
        result['max_excerpt_chars'] = source_policy.max_excerpt_chars
        result['max_excerpt_blocks'] = source_policy.max_excerpt_blocks
        return result

    def enforce_selection_creation_bounds(
        self,
        source_policy: SourcePolicyDecision,
        source_ranges: Any,
        *,
        unit_id: str | None = None,
    ) -> None:
        """Prevent agents from extracting beyond excerpt or pointer-only bounds via `create-selection`."""
        if source_policy.pointer_only:
            is_source_bound = source_policy.source_permission == LOCAL_ONLY
            if is_source_bound:
                rule = 'local_only_pointer_only'
                scope_p: Literal['project_policy', 'source_permission'] = 'source_permission'
                policy_source_p = 'source_ai_permission'
                override_allowed_p = False
            else:
                rule = 'require_local_only'
                scope_p = 'project_policy'
                policy_source_p = self.restriction_sources.get(rule, 'project')
                if policy_source_p not in ('course', 'project', 'course_and_project'):
                    policy_source_p = 'project'
                override_allowed_p = True
            self.refuse(
                command_name='create-selection',
                rule=rule,
                scope=scope_p,
                policy_source=policy_source_p,
                explanation=(
                    'Refused creating a quotation selection in pointer-only mode on this restricted source '
                    f'({source_policy.bound_reason}). Direct the author to open the passage pointer locally and select text.'
                ),
                override_allowed=override_allowed_p,
                work_id=source_policy.work_id,
            )
        if not source_policy.excerpt_bounded or not isinstance(source_ranges, list):
            return
        too_many_blocks = (
            source_policy.max_excerpt_blocks is not None
            and len(source_ranges) > source_policy.max_excerpt_blocks
        )
        total_chars = 0
        for item in source_ranges:
            if isinstance(item, dict):
                start = item.get('start')
                end = item.get('end')
                if is_strict_int(start) and is_strict_int(end):
                    total_chars += abs(end - start)
        too_many_chars = (
            source_policy.max_excerpt_chars is not None
            and total_chars > source_policy.max_excerpt_chars
        )

        outside_head_blocks = False
        outside_head_chars = False
        enforce_head_window = (
            source_policy.navigation_restricted
            if self.is_pointer_mode
            else source_policy.excerpt_bounded
        )
        if enforce_head_window and isinstance(unit_id, str) and unit_id.strip():
            selectable_blocks = _unit_selectable_blocks(self.lib, unit_id.strip())
            if selectable_blocks:
                all_block_ids = {str(b['id']) for b in selectable_blocks if isinstance(b.get('id'), str)}
                allowed_end: dict[str, int] = {}
                prefix_chars = 0
                for idx, blk in enumerate(selectable_blocks):
                    if source_policy.max_excerpt_blocks is not None and idx >= source_policy.max_excerpt_blocks:
                        break
                    blk_id = str(blk.get('id') or '')
                    blk_len = len(str(blk.get('text') or ''))
                    if source_policy.max_excerpt_chars is not None:
                        rem = source_policy.max_excerpt_chars - prefix_chars
                        if rem <= 0:
                            break
                        allowed_end[blk_id] = min(blk_len, rem)
                        prefix_chars += blk_len
                    else:
                        allowed_end[blk_id] = blk_len

                for item in source_ranges:
                    if not isinstance(item, dict):
                        continue
                    blk_id = item.get('block_id')
                    if not isinstance(blk_id, str):
                        continue
                    if blk_id in all_block_ids and blk_id not in allowed_end:
                        if (
                            source_policy.max_excerpt_blocks is not None
                            and any(
                                str(b.get('id') or '') == blk_id and idx >= source_policy.max_excerpt_blocks
                                for idx, b in enumerate(selectable_blocks)
                            )
                        ):
                            outside_head_blocks = True
                        else:
                            outside_head_chars = True
                        break
                    if blk_id in allowed_end:
                        start = item.get('start')
                        end = item.get('end')
                        if is_strict_int(start) and is_strict_int(end):
                            lo, hi = (start, end) if start <= end else (end, start)
                            if lo < 0 or hi > allowed_end[blk_id]:
                                outside_head_chars = True
                                break

        if not (too_many_blocks or too_many_chars or outside_head_blocks or outside_head_chars):
            return
        is_source_bound = source_policy.source_permission == LOCAL_ONLY
        if is_source_bound:
            rule = 'local_only_excerpt_bound'
            scope: Literal['project_policy', 'source_permission'] = 'source_permission'
            policy_source = 'source_ai_permission'
            override_allowed = False
        else:
            rule = (
                'require_local_only'
                if self.effective_restrictions['require_local_only']
                else (
                    'max_excerpt_chars'
                    if (too_many_chars or outside_head_chars)
                    else 'max_excerpt_blocks'
                )
            )
            scope = 'project_policy'
            policy_source = self.restriction_sources.get(rule, 'project')
            if policy_source not in ('course', 'project', 'course_and_project'):
                policy_source = 'project'
            override_allowed = True
        explanation = (
            f'Refused creating a selection outside the leading bounded excerpt window on this restricted source '
            f'({source_policy.bound_reason})'
            if (outside_head_blocks or outside_head_chars)
            else f'Refused creating a selection exceeding excerpt bounds on this restricted source '
            f'({source_policy.bound_reason})'
        )
        self.refuse(
            command_name='create-selection',
            rule=rule,
            scope=scope,
            policy_source=policy_source,
            explanation=explanation,
            override_allowed=override_allowed,
            work_id=source_policy.work_id,
        )

    @staticmethod
    def _bound_work_classifications(item: dict[str, Any], remaining: int) -> int:
        """Bound prose evidence and note values inside a work's ``classifications`` list."""
        classifications = item.get('classifications')
        if not isinstance(classifications, list):
            return 0
        used_total = 0
        rem = max(0, remaining)
        for cls_event in classifications:
            if not isinstance(cls_event, dict):
                continue
            _, used_ev = _clip_text_fields_in_budget(cls_event, ('evidence',), rem)
            used_total += used_ev
            rem = max(0, rem - used_ev)
            val = cls_event.get('value')
            if cls_event.get('field') == 'notes' and isinstance(val, str):
                _, used_val = _clip_text_fields_in_budget(cls_event, ('value',), rem)
                used_total += used_val
                rem = max(0, rem - used_val)
            elif isinstance(val, dict):
                if cls_event.get('profile_field') == 'locator' and isinstance(val.get('evidence'), str):
                    cls_event['value'] = dict(val)
                    _, used_loc_val = _clip_text_fields_in_budget(cls_event['value'], ('evidence',), rem)
                    used_total += used_loc_val
                    rem = max(0, rem - used_loc_val)
                elif isinstance(val.get('locator'), dict) and isinstance(val['locator'].get('evidence'), str):
                    cls_event['value'] = dict(val)
                    cls_event['value']['locator'] = dict(val['locator'])
                    _, used_loc_val = _clip_text_fields_in_budget(
                        cls_event['value']['locator'], ('evidence',), rem
                    )
                    used_total += used_loc_val
                    rem = max(0, rem - used_loc_val)
        return used_total

    def apply_book_structure_bounds(
        self,
        book: dict[str, Any],
        *,
        source_policy: SourcePolicyDecision | None = None,
        remaining_chars: int | None = None,
    ) -> dict[str, Any]:
        """Scrub structure prose excerpts and bound curation evidence on bounded works."""
        item = copy.deepcopy(book)
        decision = source_policy
        if decision is None:
            work_id = item.get('id')
            if not isinstance(work_id, str) or not work_id.strip():
                return item
            decision = self.resolve_source_policy(work_id)
        if self.is_pointer_mode:
            return self._sanitize_work_for_pointer_mode(item, decision, remaining_chars=remaining_chars)
        if not decision.excerpt_bounded:
            return item
        if 'structure' in item:
            item['structure'] = self._scrub_structure_excerpts(item['structure'])
        remaining = remaining_chars if remaining_chars is not None else decision.max_excerpt_chars
        if remaining is not None:
            if isinstance(item.get('notes'), str):
                _, used_notes = _clip_text_fields_in_budget(item, ('notes',), remaining)
                remaining = max(0, remaining - used_notes)
            used_item_meta = self._bound_section_metadata(item, remaining)
            remaining = max(0, remaining - used_item_meta)
            used_cls = self._bound_work_classifications(item, remaining)
            remaining = max(0, remaining - used_cls)
            sections = item.get('sections')
            if isinstance(sections, list):
                for sec in sections:
                    if isinstance(sec, dict):
                        used_sec = self._bound_section_metadata(sec, remaining)
                        remaining = max(0, remaining - used_sec)
        return item

    def apply_status_bounds(self, raw: dict[str, Any]) -> dict[str, Any]:
        """Scrub embedded structure prose diagnostics from `library status` for bounded works."""
        result = copy.deepcopy(raw)
        if self.is_pointer_mode:
            for path_key in ('root', 'state', 'path', 'library_root', 'state_dir'):
                result.pop(path_key, None)
            freshness = result.get('freshness')
            if isinstance(freshness, dict):
                for fkey in ('added', 'changed', 'removed'):
                    freshness.pop(fkey, None)
            self._strip_in_app_private_paths(result)
            result['dispatch_mode'] = DISPATCH_MODE_IN_APP_POINTER
        structure = result.get('structure')
        if not isinstance(structure, dict):
            return result
        for list_key in ('reports', 'review_books'):
            reports = structure.get(list_key)
            if not isinstance(reports, list):
                continue
            scrubbed: list[Any] = []
            for report in reports:
                if not isinstance(report, dict):
                    scrubbed.append(report)
                    continue
                work_id = report.get('work_id')
                should_scrub = True
                if self.is_pointer_mode:
                    scrubbed.append(self._scrub_structure_for_pointer_mode(report))
                    continue
                if isinstance(work_id, str) and work_id.strip() and self._work_exists_in_catalog(work_id.strip()):
                    decision = self.resolve_source_policy(work_id.strip())
                    should_scrub = decision.excerpt_bounded
                scrubbed.append(self._scrub_structure_excerpts(report) if should_scrub else report)
            structure[list_key] = scrubbed
        return result

    def apply_witness_bounds(
        self,
        witnesses: list[dict[str, Any]],
        *,
        work_used_chars: dict[str, int] | None = None,
    ) -> dict[str, Any]:
        """Enforce per-work policy and cumulative per-work excerpt bounds on `library page-witness list`."""
        budget = work_used_chars if work_used_chars is not None else {}
        bounded_list: list[dict[str, Any]] = []
        pending_targets: list[dict[str, Any]] = []
        any_bounded = False
        bound_reasons: list[str] = []
        total_cap = self._project_excerpt_cap() if self.is_pointer_mode else None
        for item in witnesses:
            entry = copy.deepcopy(item)
            work_id = entry.get('work_id')
            if isinstance(work_id, str) and work_id.strip():
                wid = work_id.strip()
                decision = self.resolve_source_policy(wid)
            else:
                raise PolicyStateError(
                    'Refused agent page-witness list because a witness record is missing its work_id.'
                )
            if self.is_pointer_mode:
                pointer = self._pointer_for_event_dict(entry, wid, decision, pending_targets=pending_targets)
                self._strip_in_app_private_paths(entry)
                entry['pointer_only'] = decision.pointer_only
                entry['handle'] = pointer['handle']
                entry['passage_pointer'] = pointer
            if decision.excerpt_bounded:
                if decision.max_excerpt_chars is not None:
                    remaining = max(0, decision.max_excerpt_chars - budget.get(wid, 0))
                    if total_cap is not None and not decision.pointer_only:
                        remaining = min(remaining, max(0, total_cap - budget.get('__in_app_total__', 0)))
                    clipped, used = _clip_text_fields_in_budget(
                        entry,
                        ('edition_evidence', 'notes', 'revocation_reason'),
                        remaining,
                    )
                    budget[wid] = budget.get(wid, 0) + used
                    if total_cap is not None and not decision.pointer_only:
                        budget['__in_app_total__'] = budget.get('__in_app_total__', 0) + used
                else:
                    clipped = False
                entry['bounded'] = True
                entry['bound_reason'] = decision.bound_reason
                entry['bound_scope'] = decision.bound_scope
                entry['source_permission'] = decision.source_permission
                entry['max_excerpt_chars'] = decision.max_excerpt_chars
                any_bounded = True
                if clipped or decision.bound_reason:
                    if decision.bound_reason and decision.bound_reason not in bound_reasons:
                        bound_reasons.append(decision.bound_reason)
            else:
                entry['bounded'] = False
                entry['source_permission'] = decision.source_permission
            bounded_list.append(entry)
        if self.is_pointer_mode:
            self._flush_pointer_targets(pending_targets)
        result: dict[str, Any] = {
            **({'dispatch_mode': DISPATCH_MODE_IN_APP_POINTER} if self.is_pointer_mode else {}),
            'witnesses': bounded_list,
            'count': len(bounded_list),
            'bounded': any_bounded,
            'bound_reason': (
                bound_reasons[0]
                if len(bound_reasons) == 1
                else (
                    'One or more page witnesses belong to bounded or local-only sources; witness prose was bounded per policy.'
                    if any_bounded
                    else None
                )
            ),
        }
        return result

    def _apply_scripture_passage_pointer_mode(self, raw: dict[str, Any]) -> dict[str, Any]:
        result = copy.deepcopy(raw)
        pending_targets: list[dict[str, Any]] = []
        any_bounded = False
        any_pointer_only = False
        bound_reasons: list[str] = []
        bounded_books: list[dict[str, Any]] = []
        remaining_total = self._project_excerpt_cap()
        if remaining_total is None:
            remaining_total = self.in_app_search_total_chars

        for raw_book in result.get('books') or []:
            if not isinstance(raw_book, dict):
                continue
            book_entry = copy.deepcopy(raw_book)
            raw_work_id = book_entry.get('work_id')
            if not isinstance(raw_work_id, str) or not raw_work_id.strip():
                raise PolicyStateError(
                    'Refused agent scripture passage query because a matched book entry is missing its work_id.'
                )
            work_id = raw_work_id.strip()
            decision = self.resolve_source_policy(work_id)
            self._strip_in_app_private_paths(book_entry)
            book_entry['source_permission'] = decision.source_permission
            book_entry['bound_scope'] = decision.bound_scope
            book_entry['bounded'] = True
            book_entry['pointer_only'] = decision.pointer_only
            book_entry['bound_reason'] = decision.bound_reason
            book_entry['max_excerpt_chars'] = decision.max_excerpt_chars
            book_entry['max_excerpt_blocks'] = decision.max_excerpt_blocks
            any_bounded = True
            if decision.pointer_only:
                any_pointer_only = True
            if decision.bound_reason and decision.bound_reason not in bound_reasons:
                bound_reasons.append(decision.bound_reason)

            body_index = self._work_body_index(work_id) if decision.pointer_only else None
            used_chars = 0
            seen_blocks: set[str] = set()
            bounded_matches: list[dict[str, Any]] = []

            for raw_match in book_entry.get('matches') or []:
                if not isinstance(raw_match, dict):
                    continue
                match = copy.deepcopy(raw_match)
                pid = str(match.get('passage_id') or '').strip() or None
                uid = str(match.get('unit_id') or '').strip() or None
                sid = str(match.get('section_id') or '').strip() or None
                bid = str(match.get('block_id') or '').strip() or None
                if pid:
                    m_scope: PointerScope = 'passage'
                    m_tid = pid
                elif uid:
                    m_scope = 'unit'
                    m_tid = uid
                elif sid:
                    m_scope = 'section'
                    m_tid = sid
                else:
                    m_scope = 'work'
                    m_tid = work_id
                pointer = self._mint_pointer(
                    scope=m_scope,
                    target_id=m_tid,
                    work_id=work_id,
                    decision=decision,
                    heading=match.get('section_title') or match.get('inferred_from_heading') or '',
                    raw_locator=match.get('locator') if isinstance(match.get('locator'), dict) else None,
                    passage_id=pid,
                    unit_id=uid,
                    section_id=sid,
                    block_id=bid,
                    pending_targets=pending_targets,
                )
                self._strip_in_app_private_paths(match)
                match['source_permission'] = decision.source_permission
                match['bound_scope'] = decision.bound_scope
                match['bounded'] = True
                match['pointer_only'] = decision.pointer_only
                match['handle'] = pointer['handle']
                match['passage_pointer'] = pointer

                if decision.pointer_only:
                    match['raw_text'] = ''
                    safe_sec, _ = sanitize_pointer_heading(
                        match.get('section_title'),
                        body_index=body_index,
                        require_body_index=True,
                    )
                    match['section_title'] = safe_sec
                    if 'inferred_from_heading' in match:
                        safe_inf, _ = sanitize_pointer_heading(
                            match.get('inferred_from_heading'),
                            body_index=body_index,
                            require_body_index=True,
                        )
                        match['inferred_from_heading'] = safe_inf
                    match['locator'] = copy.deepcopy(pointer['locator'])
                    match['bound_reason'] = decision.bound_reason
                    match['max_excerpt_chars'] = 0
                    match['max_excerpt_blocks'] = 0
                    match['excerpt_exhausted'] = True
                else:
                    block_key = str(match.get('block_id') or match.get('id') or len(bounded_matches))
                    blocks_exhausted = False
                    if block_key not in seen_blocks:
                        if decision.max_excerpt_blocks is not None and len(seen_blocks) >= decision.max_excerpt_blocks:
                            blocks_exhausted = True
                        else:
                            seen_blocks.add(block_key)
                    work_rem = (
                        max(0, decision.max_excerpt_chars - used_chars)
                        if decision.max_excerpt_chars is not None
                        else remaining_total
                    )
                    rem_eff = min(work_rem, remaining_total)
                    match['max_excerpt_chars'] = decision.max_excerpt_chars
                    match['max_excerpt_blocks'] = decision.max_excerpt_blocks
                    if blocks_exhausted or rem_eff <= 0:
                        match['raw_text'] = ''
                        match['excerpt_exhausted'] = True
                        match['bound_reason'] = 'In-app request size budget reached for this Scripture passage query.'
                    else:
                        match['excerpt_exhausted'] = False
                        match['bound_reason'] = decision.bound_reason
                        _, used_a = _clip_text_fields_in_budget(
                            match, ('raw_text', 'section_title', 'inferred_from_heading'), rem_eff
                        )
                        used_chars += used_a
                        remaining_total = max(0, remaining_total - used_a)
                        loc = match.get('locator')
                        if isinstance(loc, dict):
                            rem_loc = min(
                                max(0, decision.max_excerpt_chars - used_chars)
                                if decision.max_excerpt_chars is not None
                                else remaining_total,
                                remaining_total,
                            )
                            _, used_b = _clip_text_fields_in_budget(loc, ('evidence',), rem_loc)
                            used_chars += used_b
                            remaining_total = max(0, remaining_total - used_b)
                bounded_matches.append(match)

            book_entry['matches'] = bounded_matches
            if 'text_type_groups' in book_entry:
                from .exact_index import _group_matches_by_text_type

                book_entry['text_type_groups'] = _group_matches_by_text_type(bounded_matches)
            bounded_books.append(book_entry)

        self._flush_pointer_targets(pending_targets)
        result['dispatch_mode'] = DISPATCH_MODE_IN_APP_POINTER
        result['pointer_only_mode'] = True
        result['has_pointer_only_results'] = any_pointer_only
        result['books'] = bounded_books
        result['bounded'] = any_bounded
        result['bound_reason'] = (
            bound_reasons[0]
            if len(bound_reasons) == 1
            else (
                'Local only Scripture matches are returned as passage pointers with zero wording; External AI allowed matches are bounded by in-app size limits.'
                if any_pointer_only
                else (bound_reasons[0] if bound_reasons else None)
            )
        )
        return result

    def apply_scripture_passage_bounds(self, raw: dict[str, Any]) -> dict[str, Any]:
        """Enforce live per-source and project excerpt or pointer-only bounds on `scripture passage`."""
        if self.is_pointer_mode:
            return self._apply_scripture_passage_pointer_mode(raw)
        result = copy.deepcopy(raw)
        any_bounded = False
        bound_reasons: list[str] = []
        bounded_books: list[dict[str, Any]] = []

        for raw_book in result.get('books') or []:
            if not isinstance(raw_book, dict):
                continue
            book_entry = copy.deepcopy(raw_book)
            raw_work_id = book_entry.get('work_id')
            if not isinstance(raw_work_id, str) or not raw_work_id.strip():
                raise PolicyStateError(
                    'Refused agent scripture passage query because a matched book entry is missing its work_id.'
                )
            work_id = raw_work_id.strip()
            decision = self.resolve_source_policy(work_id)
            book_entry['source_permission'] = decision.source_permission
            book_entry['bound_scope'] = decision.bound_scope
            book_entry['bounded'] = decision.excerpt_bounded
            if decision.excerpt_bounded:
                any_bounded = True
                if decision.bound_reason and decision.bound_reason not in bound_reasons:
                    bound_reasons.append(decision.bound_reason)
                book_entry['bound_reason'] = decision.bound_reason
                book_entry['max_excerpt_chars'] = decision.max_excerpt_chars
                book_entry['max_excerpt_blocks'] = decision.max_excerpt_blocks

            used_chars = 0
            seen_blocks: set[str] = set()
            exhausted_reason = (
                f'{decision.bound_reason} Cumulative excerpt budget for this source in this query was reached; '
                'normalized Scripture references and locators are retained without additional prose.'
                if decision.bound_reason
                else 'Cumulative excerpt budget for this source in this query was reached.'
            )
            bounded_matches: list[dict[str, Any]] = []
            for raw_match in book_entry.get('matches') or []:
                if not isinstance(raw_match, dict):
                    continue
                match = copy.deepcopy(raw_match)
                match['source_permission'] = decision.source_permission
                match['bound_scope'] = decision.bound_scope
                if decision.excerpt_bounded:
                    block_key = str(match.get('block_id') or match.get('id') or len(bounded_matches))
                    blocks_exhausted = False
                    if block_key not in seen_blocks:
                        if (
                            decision.max_excerpt_blocks is not None
                            and len(seen_blocks) >= decision.max_excerpt_blocks
                        ):
                            blocks_exhausted = True
                        else:
                            seen_blocks.add(block_key)

                    remaining_chars = (
                        max(0, decision.max_excerpt_chars - used_chars)
                        if decision.max_excerpt_chars is not None
                        else None
                    )
                    chars_exhausted = remaining_chars is not None and remaining_chars <= 0
                    match['bounded'] = True
                    match['max_excerpt_chars'] = decision.max_excerpt_chars
                    match['max_excerpt_blocks'] = decision.max_excerpt_blocks

                    if blocks_exhausted or chars_exhausted:
                        match['raw_text'] = ''
                        match['section_title'] = ''
                        if 'inferred_from_heading' in match and isinstance(match['inferred_from_heading'], str):
                            match['inferred_from_heading'] = ''
                        if 'bookshare_reader_label' in match and isinstance(match['bookshare_reader_label'], str):
                            match['bookshare_reader_label'] = 'Open in Bookshare Reader'
                        loc = match.get('locator')
                        if isinstance(loc, dict):
                            if 'evidence' in loc and isinstance(loc['evidence'], str):
                                loc['evidence'] = ''
                            loc_rung = str(loc.get('rung') or '').strip()
                            if loc_rung not in ('printed_page', 'standard_reference', 'unavailable'):
                                for lfield in ('display', 'value'):
                                    if lfield in loc and isinstance(loc[lfield], str):
                                        loc[lfield] = ''
                            witness = loc.get('witness')
                            if isinstance(witness, dict):
                                for wfield in ('edition_evidence', 'notes', 'revocation_reason'):
                                    if wfield in witness and isinstance(witness[wfield], str):
                                        witness[wfield] = ''
                        match['excerpt_exhausted'] = True
                        match['bound_reason'] = exhausted_reason
                    else:
                        match['excerpt_exhausted'] = False
                        match['bound_reason'] = decision.bound_reason
                        if remaining_chars is not None:
                            _, used_a = _clip_text_fields_in_budget(
                                match,
                                ('raw_text', 'section_title', 'inferred_from_heading'),
                                remaining_chars,
                            )
                            used_chars += used_a
                            rem_after = max(0, decision.max_excerpt_chars - used_chars)
                            if 'bookshare_reader_label' in match and isinstance(match['bookshare_reader_label'], str):
                                _, used_lbl = _clip_text_fields_in_budget(
                                    match,
                                    ('bookshare_reader_label',),
                                    rem_after,
                                )
                                used_chars += used_lbl
                                if not match['bookshare_reader_label']:
                                    match['bookshare_reader_label'] = 'Open in Bookshare Reader'
                                rem_after = max(0, decision.max_excerpt_chars - used_chars)
                            loc = match.get('locator')
                            if isinstance(loc, dict):
                                loc_rung = str(loc.get('rung') or '').strip()
                                loc_fields = (
                                    ('evidence',)
                                    if loc_rung in ('printed_page', 'standard_reference', 'unavailable')
                                    else ('evidence', 'display', 'value')
                                )
                                _, used_b = _clip_text_fields_in_budget(
                                    loc,
                                    loc_fields,
                                    rem_after,
                                )
                                used_chars += used_b
                                rem_after = max(0, decision.max_excerpt_chars - used_chars)
                                witness = loc.get('witness')
                                if isinstance(witness, dict):
                                    _, used_c = _clip_text_fields_in_budget(
                                        witness,
                                        ('edition_evidence', 'notes', 'revocation_reason'),
                                        rem_after,
                                    )
                                    used_chars += used_c
                else:
                    match['bounded'] = False
                bounded_matches.append(match)
            book_entry['matches'] = bounded_matches
            if 'text_type_groups' in book_entry:
                from .exact_index import _group_matches_by_text_type

                book_entry['text_type_groups'] = _group_matches_by_text_type(bounded_matches)
            bounded_books.append(book_entry)

        result['books'] = bounded_books
        result['bounded'] = any_bounded
        result['bound_reason'] = (
            bound_reasons[0]
            if len(bound_reasons) == 1
            else (
                'One or more matched books belong to bounded or local-only sources; excerpts were bounded per policy.'
                if any_bounded
                else None
            )
        )
        return result

    @staticmethod
    def _format_bounded_diff_summary(differences: list[Any], *, omitted_source: bool = False) -> str:
        parts: list[str] = []
        for diff in differences[:6]:
            if not isinstance(diff, dict):
                continue
            kind = str(diff.get('kind') or '')
            src = str(diff.get('source') or '')
            dft = str(diff.get('draft') or '')
            if kind == 'replace':
                if src:
                    parts.append(f'Replaced “{src}” with “{dft}”')
                else:
                    parts.append(f'Replaced source wording with “{dft}”')
            elif kind == 'insert':
                parts.append(f'Inserted “{dft}” not in source')
            elif kind == 'delete':
                if src:
                    parts.append(f'Omitted “{src}” without ellipsis')
                else:
                    parts.append('Omitted source wording without ellipsis')
        if len(differences) > 6:
            parts.append(f'and {len(differences) - 6} more difference(s)')
        if not parts and omitted_source:
            return 'Source wording differences omitted per policy.'
        return '; '.join(parts) + ('.' if parts else '')

    def _allowed_source_text_for_blocks(self, work_id: str, passage_id: str, allowed_block_ids: list[str], fallback_text: str) -> str:
        """Return source wording limited to ``allowed_block_ids`` when a block cap truncates a multi-block match."""
        if not allowed_block_ids or not passage_id:
            return ''
        from . import block_records
        try:
            with self.lib._db() as db:
                row = db.execute(
                    'SELECT work_id, first_ordinal, last_ordinal FROM passages WHERE id = ? AND work_id = ?',
                    (passage_id, work_id),
                ).fetchone()
                if row is None:
                    return ''
                p_blocks = block_records.blocks_in_range(db, work_id, row['first_ordinal'], row['last_ordinal'])
        except (ValueError, KeyError):
            return ''
        allowed_set = set(allowed_block_ids)
        kept = [
            ' '.join(str(b.get('text') or '').split())
            for b in p_blocks
            if b.get('id') in allowed_set and b.get('kind') != 'pagebreak' and not b.get('is_boilerplate')
        ]
        joined = ' '.join(part for part in kept if part).strip()
        if not joined:
            return ''
        return joined if len(joined) <= len(fallback_text) else fallback_text[:len(joined)]

    def _resolve_ack_policy_bucket(
        self,
        ack_entry: dict[str, Any],
        *,
        fallback_work_id: str | None = None,
    ) -> tuple[bool, str, int | None, int | None, str | None, str]:
        """Resolve effective policy bucket and char/block caps for a quotation acknowledgment."""
        eff = self.effective_restrictions
        proj_require_local = bool(eff['require_local_only'])
        proj_chars = eff['max_excerpt_chars']
        proj_blocks = eff['max_excerpt_blocks']
        lib_chars = self.agent_settings['local_only_max_excerpt_chars']
        lib_blocks = self.agent_settings['local_only_max_blocks']

        raw_wid = ack_entry.get('source_work_id') or ack_entry.get('work_id')
        wid_str = raw_wid.strip() if isinstance(raw_wid, str) and raw_wid.strip() else ''
        effective_wid = wid_str or (fallback_work_id.strip() if isinstance(fallback_work_id, str) and fallback_work_id.strip() else '')

        if effective_wid and self._work_exists_in_catalog(effective_wid):
            decision = self.resolve_source_policy(effective_wid)
            return (
                decision.excerpt_bounded,
                effective_wid,
                decision.max_excerpt_chars,
                decision.max_excerpt_blocks,
                decision.bound_reason,
                decision.source_permission,
            )
        if effective_wid:
            if self.is_pointer_mode:
                return (
                    True,
                    '__unresolved__',
                    0,
                    0,
                    POINTER_ONLY_UNRESOLVED_REASON,
                    'local_only',
                )
            init_chars = min(lib_chars, proj_chars) if proj_chars is not None else lib_chars
            init_blocks = min(lib_blocks, proj_blocks) if proj_blocks is not None else lib_blocks
            return (
                True,
                '__unresolved__',
                init_chars,
                init_blocks,
                'Bounded excerpt enforced because the acknowledged work could not be verified in the catalog.',
                'local_only',
            )
        if self.is_pointer_mode:
            if proj_require_local:
                return (
                    True,
                    '__project_fallback__',
                    0,
                    0,
                    POINTER_ONLY_PROJECT_REASON,
                    'local_only',
                )
            in_app_cap = (
                min(self.in_app_search_total_chars, proj_chars)
                if proj_chars is not None
                else self.in_app_search_total_chars
            )
            in_app_blocks = (
                min(self.in_app_external_max_blocks, proj_blocks)
                if proj_blocks is not None
                else self.in_app_external_max_blocks
            )
            return (
                True,
                '__project_fallback__',
                in_app_cap,
                in_app_blocks,
                f'Bounded by in-app size limit ({in_app_cap} characters).',
                'default',
            )
        if proj_require_local or proj_chars is not None or proj_blocks is not None:
            if proj_require_local:
                init_chars = min(lib_chars, proj_chars) if proj_chars is not None else lib_chars
                init_blocks = min(lib_blocks, proj_blocks) if proj_blocks is not None else lib_blocks
            else:
                init_chars = proj_chars
                init_blocks = proj_blocks
            return (
                True,
                '__project_fallback__',
                init_chars,
                init_blocks,
                'Bounded excerpt enforced by Project AI policy.',
                'local_only' if proj_require_local else 'default',
            )
        return (False, '', None, None, None, 'default')

    def _bound_ack_dict_in_budgets(
        self,
        ack_entry: dict[str, Any],
        *,
        char_budgets: dict[str, int | None],
        block_budgets: dict[str, int | None],
        bound_reasons: list[str],
        fallback_work_id: str | None = None,
    ) -> bool:
        """Apply shared per-work char and block budgets to an acknowledgment or expired_acknowledgment dict."""
        is_bounded, bucket_key, init_chars, init_blocks, reason, source_perm = self._resolve_ack_policy_bucket(
            ack_entry,
            fallback_work_id=fallback_work_id,
        )
        has_excerpt = isinstance(ack_entry.get('quote_excerpt'), str) and bool(ack_entry['quote_excerpt'])
        if not is_bounded:
            ack_entry['bounded'] = False
            ack_entry['source_permission'] = source_perm
            return False

        if bucket_key not in char_budgets:
            char_budgets[bucket_key] = init_chars
        if bucket_key not in block_budgets:
            block_budgets[bucket_key] = init_blocks
        rem_chars = char_budgets[bucket_key]
        rem_blocks = block_budgets[bucket_key]
        if rem_blocks is not None and has_excerpt:
            if rem_blocks <= 0:
                ack_entry['quote_excerpt'] = ''
            else:
                block_budgets[bucket_key] = rem_blocks - 1
        if rem_chars is not None and isinstance(ack_entry.get('quote_excerpt'), str) and ack_entry['quote_excerpt']:
            _, used = _clip_text_fields_in_budget(ack_entry, ('quote_excerpt',), rem_chars)
            char_budgets[bucket_key] = max(0, rem_chars - used)
        ack_entry['bounded'] = True
        ack_entry['bound_reason'] = reason
        ack_entry['source_permission'] = source_perm
        ack_entry['max_excerpt_chars'] = init_chars
        ack_entry['max_excerpt_blocks'] = init_blocks
        if reason and reason not in bound_reasons:
            bound_reasons.append(reason)
        return True

    def _apply_quotation_check_pointer_mode(self, raw_report: dict[str, Any]) -> dict[str, Any]:
        report = copy.deepcopy(raw_report)
        items = report.get('items')
        if not isinstance(items, list):
            report['dispatch_mode'] = DISPATCH_MODE_IN_APP_POINTER
            report['pointer_only_mode'] = True
            return report

        pending_targets: list[dict[str, Any]] = []
        any_bounded = False
        any_pointer_only = False
        bound_reasons: list[str] = []
        char_budgets: dict[str, int | None] = {}
        block_budgets: dict[str, int | None] = {}
        remaining_total = self._project_excerpt_cap()
        if remaining_total is None:
            remaining_total = self.in_app_search_total_chars
        require_local = bool(self.effective_restrictions['require_local_only'])

        for item in items:
            if not isinstance(item, dict):
                continue
            src = item.get('source_match')
            wid = (
                src['work_id'].strip()
                if isinstance(src, dict) and isinstance(src.get('work_id'), str) and src['work_id'].strip()
                else ''
            )
            if not wid:
                if require_local:
                    any_bounded = True
                    any_pointer_only = True
                    for qk in ('quote_text', 'context'):
                        if isinstance(item.get(qk), str):
                            item[qk] = ''
                    item['pointer_only'] = True
                else:
                    _, used_unmatched = _clip_text_fields_in_budget(item, ('quote_text', 'context'), remaining_total)
                    remaining_total = max(0, remaining_total - used_unmatched)
                    item['pointer_only'] = False
                item['bounded'] = True
                for nested_key in ('acknowledgment', 'expired_acknowledgment'):
                    nested_ack = item.get(nested_key)
                    if isinstance(nested_ack, dict):
                        if self._bound_ack_dict_in_budgets(
                            nested_ack,
                            char_budgets=char_budgets,
                            block_budgets=block_budgets,
                            bound_reasons=bound_reasons,
                        ):
                            any_bounded = True
                continue

            if not self._work_exists_in_catalog(wid):
                # Unresolved matched work fails closed to zero wording.
                any_bounded = True
                any_pointer_only = True
                if POINTER_ONLY_UNRESOLVED_REASON not in bound_reasons:
                    bound_reasons.append(POINTER_ONLY_UNRESOLVED_REASON)
                self._scrub_quotation_item_pointer_only(item, work_id=wid, pointer=None, body_index=None)
                continue

            decision = self.resolve_source_policy(wid)
            pid = str(src.get('passage_id') or '').strip() if isinstance(src, dict) else ''
            uid = str(src.get('unit_id') or '').strip() if isinstance(src, dict) else ''
            b_ids = src.get('block_ids') if isinstance(src, dict) and isinstance(src.get('block_ids'), list) else []
            first_bid = next((str(b) for b in b_ids if isinstance(b, str) and b.strip()), None)
            raw_loc = (
                item['locator_check'].get('source_locator')
                if isinstance(item.get('locator_check'), dict)
                and isinstance(item['locator_check'].get('source_locator'), dict)
                else None
            )
            pointer = self._mint_pointer(
                scope='passage' if pid else ('unit' if uid else 'work'),
                target_id=pid or uid or wid,
                work_id=wid,
                decision=decision,
                heading=(src.get('heading') or src.get('section_title')) if isinstance(src, dict) else '',
                raw_locator=raw_loc,
                passage_id=pid or None,
                unit_id=uid or None,
                block_id=first_bid,
                pending_targets=pending_targets,
            )

            if decision.pointer_only:
                any_bounded = True
                any_pointer_only = True
                if decision.bound_reason and decision.bound_reason not in bound_reasons:
                    bound_reasons.append(decision.bound_reason)
                body_index = self._work_body_index(wid)
                self._scrub_quotation_item_pointer_only(
                    item, work_id=wid, pointer=pointer, body_index=body_index
                )
                item['bound_reason'] = decision.bound_reason
                item['bound_scope'] = decision.bound_scope
                item['source_permission'] = decision.source_permission
                item['max_excerpt_chars'] = 0
                item['max_excerpt_blocks'] = 0
                continue

            # External AI allowed item in pointer mode: enforce max_excerpt_blocks BEFORE char budgeting & strip local URLs.
            any_bounded = True
            if decision.bound_reason and decision.bound_reason not in bound_reasons:
                bound_reasons.append(decision.bound_reason)
            if isinstance(src, dict):
                self._strip_in_app_private_paths(src)
                src['handle'] = pointer['handle']
            if wid not in block_budgets:
                block_budgets[wid] = decision.max_excerpt_blocks
            rem_blocks = block_budgets[wid]
            block_ids = [
                bid
                for bid in ((src.get('block_ids') if isinstance(src, dict) else None) or [])
                if isinstance(bid, str) and bid
            ]
            wording = item.get('wording_check')
            had_source_text = (
                isinstance(wording, dict)
                and isinstance(wording.get('matched_source_text'), str)
                and bool(wording['matched_source_text'])
            )
            item_blocks = max(1, len(block_ids)) if had_source_text else 0
            source_clipped_by_blocks = False
            block_allowed_source = str(wording.get('matched_source_text') or '') if isinstance(wording, dict) else ''

            if rem_blocks is not None and item_blocks > 0:
                if rem_blocks <= 0:
                    source_clipped_by_blocks = True
                    block_allowed_source = ''
                    if isinstance(wording, dict):
                        wording['matched_source_text'] = ''
                    block_budgets[wid] = 0
                    rem_blocks = 0
                elif item_blocks > rem_blocks:
                    source_clipped_by_blocks = True
                    allowed_ids = block_ids[:rem_blocks]
                    passage_id_m = str(src.get('passage_id') or '').strip() if isinstance(src, dict) else ''
                    block_allowed_source = self._allowed_source_text_for_blocks(
                        wid,
                        passage_id_m,
                        allowed_ids,
                        str(wording.get('matched_source_text') or '') if isinstance(wording, dict) else '',
                    )
                    if isinstance(wording, dict):
                        wording['matched_source_text'] = block_allowed_source
                    block_budgets[wid] = 0
                    rem_blocks = 0
                else:
                    block_budgets[wid] = rem_blocks - item_blocks
                    rem_blocks = block_budgets[wid]

            work_rem = (
                max(0, decision.max_excerpt_chars - char_budgets.get(wid, 0))
                if decision.max_excerpt_chars is not None
                else remaining_total
            )
            eff_rem = min(work_rem, remaining_total)
            used_item = 0
            _, uq = _clip_text_fields_in_budget(item, ('quote_text', 'context'), eff_rem)
            used_item += uq
            eff_rem = max(0, eff_rem - uq)

            if isinstance(wording, dict):
                source_clipped_by_chars = False
                if isinstance(wording.get('matched_source_text'), str):
                    source_clipped_by_chars, uw_src = _clip_text_fields_in_budget(
                        wording, ('matched_source_text',), eff_rem
                    )
                    used_item += uw_src
                    eff_rem = max(0, eff_rem - uw_src)
                diffs = wording.get('differences')
                if isinstance(diffs, list) and diffs:
                    omitted_any_diff_source = False
                    for diff in diffs:
                        if not isinstance(diff, dict):
                            continue
                        if isinstance(diff.get('source'), str) and diff['source']:
                            if source_clipped_by_blocks and (
                                not block_allowed_source or str(diff['source']) not in block_allowed_source
                            ):
                                diff['source'] = ''
                                omitted_any_diff_source = True
                            elif source_clipped_by_chars:
                                diff['source'] = ''
                                omitted_any_diff_source = True
                            else:
                                diff_clipped, ud_s = _clip_text_fields_in_budget(diff, ('source',), eff_rem)
                                used_item += ud_s
                                eff_rem = max(0, eff_rem - ud_s)
                                omitted_any_diff_source = omitted_any_diff_source or diff_clipped
                        if isinstance(diff.get('draft'), str) and diff['draft']:
                            _, ud_d = _clip_text_fields_in_budget(diff, ('draft',), eff_rem)
                            used_item += ud_d
                            eff_rem = max(0, eff_rem - ud_d)
                    if wording.get('diff_summary') or omitted_any_diff_source or source_clipped_by_chars or source_clipped_by_blocks:
                        wording['diff_summary'] = self._format_bounded_diff_summary(
                            diffs,
                            omitted_source=omitted_any_diff_source or source_clipped_by_chars or source_clipped_by_blocks,
                        )
                        _, ud_sum = _clip_text_fields_in_budget(wording, ('diff_summary',), eff_rem)
                        used_item += ud_sum
                        eff_rem = max(0, eff_rem - ud_sum)
                elif isinstance(wording.get('diff_summary'), str) and wording['diff_summary']:
                    if (rem_blocks is not None and rem_blocks <= 0 and source_clipped_by_blocks) or eff_rem == 0:
                        wording['diff_summary'] = 'Source wording differences omitted per policy.'
                    else:
                        _, ud_sum = _clip_text_fields_in_budget(wording, ('diff_summary',), eff_rem)
                        used_item += ud_sum
                        eff_rem = max(0, eff_rem - ud_sum)

            zero_block_cap = decision.max_excerpt_blocks is not None and (
                (block_budgets[wid] == 0 and item_blocks == 0)
                or (
                    rem_blocks == 0
                    and source_clipped_by_blocks
                    and not (isinstance(wording, dict) and wording.get('matched_source_text'))
                )
            )
            loc_check = item.get('locator_check')
            if isinstance(loc_check, dict):
                src_loc = loc_check.get('source_locator')
                if isinstance(src_loc, dict):
                    if zero_block_cap:
                        if isinstance(src_loc.get('evidence'), str):
                            src_loc['evidence'] = ''
                    else:
                        _, u_le = _clip_text_fields_in_budget(src_loc, ('evidence',), eff_rem)
                        used_item += u_le
                        eff_rem = max(0, eff_rem - u_le)
                    witness = src_loc.get('witness')
                    if isinstance(witness, dict):
                        if zero_block_cap:
                            for wf in ('edition_evidence', 'notes'):
                                if isinstance(witness.get(wf), str):
                                    witness[wf] = ''
                        else:
                            _, u_we = _clip_text_fields_in_budget(witness, ('edition_evidence', 'notes'), eff_rem)
                            used_item += u_we
                            eff_rem = max(0, eff_rem - u_we)
            quoted_in = item.get('quoted_in')
            if isinstance(quoted_in, dict):
                if zero_block_cap:
                    if isinstance(quoted_in.get('evidence'), str):
                        quoted_in['evidence'] = ''
                else:
                    _, uqi = _clip_text_fields_in_budget(quoted_in, ('evidence',), eff_rem)
                    used_item += uqi
                    eff_rem = max(0, eff_rem - uqi)
            char_budgets[wid] = char_budgets.get(wid, 0) + used_item
            remaining_total = max(0, remaining_total - used_item)
            for nested_key in ('acknowledgment', 'expired_acknowledgment'):
                nested_ack = item.get(nested_key)
                if isinstance(nested_ack, dict):
                    self._bound_ack_dict_in_budgets(
                        nested_ack,
                        char_budgets=char_budgets,
                        block_budgets=block_budgets,
                        bound_reasons=bound_reasons,
                        fallback_work_id=wid,
                    )
            self._strip_in_app_private_paths(item)
            item['pointer_only'] = False
            item['handle'] = pointer['handle']
            item['passage_pointer'] = pointer
            item['bounded'] = True
            item['bound_reason'] = decision.bound_reason
            item['bound_scope'] = decision.bound_scope
            item['source_permission'] = decision.source_permission
            item['max_excerpt_chars'] = decision.max_excerpt_chars
            item['max_excerpt_blocks'] = decision.max_excerpt_blocks

        self._flush_pointer_targets(pending_targets)
        report['dispatch_mode'] = DISPATCH_MODE_IN_APP_POINTER
        report['pointer_only_mode'] = True
        report['has_pointer_only_results'] = any_pointer_only
        report['bounded'] = any_bounded
        report['bound_reason'] = (
            bound_reasons[0]
            if len(bound_reasons) == 1
            else (
                'Local only quotation-check matches carry passage pointers with zero wording; remaining items are bounded by in-app size limits.'
                if any_pointer_only
                else (bound_reasons[0] if bound_reasons else None)
            )
        )
        return report

    def _scrub_quotation_item_pointer_only(
        self,
        item: dict[str, Any],
        *,
        work_id: str,
        pointer: dict[str, Any] | None,
        body_index: WorkBodyIndex | None,
    ) -> None:
        for qk in ('quote_text', 'context', 'draft_text'):
            if isinstance(item.get(qk), str):
                item[qk] = ''
        src = item.get('source_match')
        if isinstance(src, dict):
            self._strip_in_app_private_paths(src)
            self._sanitize_pointer_heading_fields(src, body_index=body_index)
            self._sanitize_pointer_attribution_fields(src, body_index=body_index)
            if pointer is not None:
                src['pointer_only'] = True
                src['handle'] = pointer['handle']
                src['passage_pointer'] = pointer
        wording = item.get('wording_check')
        if isinstance(wording, dict):
            if 'matched_source_text' in wording:
                wording['matched_source_text'] = ''
            if 'draft_text' in wording:
                wording['draft_text'] = ''
            diffs = wording.get('differences')
            if isinstance(diffs, list):
                for diff in diffs:
                    if isinstance(diff, dict):
                        if 'source' in diff:
                            diff['source'] = ''
                        if 'draft' in diff:
                            diff['draft'] = ''
            if 'diff_summary' in wording:
                wording['diff_summary'] = 'Source wording differences omitted because this source is Local only.'
        loc_check = item.get('locator_check')
        if isinstance(loc_check, dict):
            if isinstance(loc_check.get('source_locator'), dict):
                loc_check['source_locator'] = sanitize_pointer_locator(
                    loc_check['source_locator'],
                    body_index=body_index,
                    require_body_index=True,
                )
            if isinstance(loc_check.get('warnings'), list):
                loc_check['warnings'] = self._filter_static_warnings(loc_check['warnings'])
            if isinstance(loc_check.get('reason'), str) and loc_check['reason']:
                _, reason_changed = sanitize_pointer_heading(
                    loc_check['reason'],
                    body_index=body_index,
                    require_body_index=True,
                )
                if reason_changed:
                    loc_check['reason'] = (
                        'Locator check result summarized without source heading wording (Local only source).'
                    )
        self._strip_in_app_private_paths(item)
        quoted_in = item.get('quoted_in')
        if isinstance(quoted_in, dict) and isinstance(quoted_in.get('evidence'), str):
            quoted_in['evidence'] = ''
        for nested_key in ('acknowledgment', 'expired_acknowledgment'):
            nested_ack = item.get(nested_key)
            if isinstance(nested_ack, dict):
                if isinstance(nested_ack.get('quote_excerpt'), str):
                    nested_ack['quote_excerpt'] = ''
                nested_ack['bounded'] = True
                nested_ack['pointer_only'] = True
        item['bounded'] = True
        item['pointer_only'] = True
        if pointer is not None:
            item['handle'] = pointer['handle']
            item['passage_pointer'] = pointer

    def apply_quotation_check_bounds(self, raw_report: dict[str, Any]) -> dict[str, Any]:
        """Enforce per-work local-only and Project AI policy excerpt or pointer bounds on quotation-check reports."""
        if self.is_pointer_mode:
            return self._apply_quotation_check_pointer_mode(raw_report)
        report = copy.deepcopy(raw_report)
        items = report.get('items')
        if not isinstance(items, list):
            return report
        any_bounded = False
        bound_reasons: list[str] = []
        char_budgets: dict[str, int | None] = {}
        block_budgets: dict[str, int | None] = {}

        for item in items:
            if not isinstance(item, dict):
                continue
            src = item.get('source_match')
            wid = src['work_id'].strip() if isinstance(src, dict) and isinstance(src.get('work_id'), str) and src['work_id'].strip() else ''

            if not wid:
                item['bounded'] = False
                for nested_key in ('acknowledgment', 'expired_acknowledgment'):
                    nested_ack = item.get(nested_key)
                    if isinstance(nested_ack, dict):
                        if self._bound_ack_dict_in_budgets(
                            nested_ack,
                            char_budgets=char_budgets,
                            block_budgets=block_budgets,
                            bound_reasons=bound_reasons,
                        ):
                            any_bounded = True
                            item['bounded'] = True
                continue

            decision = self.resolve_source_policy(wid)
            if not decision.excerpt_bounded:
                item['bounded'] = False
                item['source_permission'] = decision.source_permission
                for nested_key in ('acknowledgment', 'expired_acknowledgment'):
                    nested_ack = item.get(nested_key)
                    if isinstance(nested_ack, dict):
                        if self._bound_ack_dict_in_budgets(
                            nested_ack,
                            char_budgets=char_budgets,
                            block_budgets=block_budgets,
                            bound_reasons=bound_reasons,
                            fallback_work_id=wid,
                        ):
                            any_bounded = True
                            item['bounded'] = True
                continue

            any_bounded = True
            if decision.bound_reason and decision.bound_reason not in bound_reasons:
                bound_reasons.append(decision.bound_reason)
            if wid not in char_budgets:
                char_budgets[wid] = decision.max_excerpt_chars
            if wid not in block_budgets:
                block_budgets[wid] = decision.max_excerpt_blocks

            rem_chars = char_budgets[wid]
            rem_blocks = block_budgets[wid]
            block_ids = [bid for bid in (src.get('block_ids') or []) if isinstance(bid, str) and bid]

            wording = item.get('wording_check')
            had_source_text = isinstance(wording, dict) and isinstance(wording.get('matched_source_text'), str) and bool(wording['matched_source_text'])
            item_blocks = max(1, len(block_ids)) if had_source_text else 0
            source_clipped_by_blocks = False
            block_allowed_source = str(wording.get('matched_source_text') or '') if isinstance(wording, dict) else ''

            if rem_blocks is not None and item_blocks > 0:
                if rem_blocks <= 0:
                    source_clipped_by_blocks = True
                    block_allowed_source = ''
                    if isinstance(wording, dict):
                        wording['matched_source_text'] = ''
                    block_budgets[wid] = 0
                    rem_blocks = 0
                elif item_blocks > rem_blocks:
                    source_clipped_by_blocks = True
                    allowed_ids = block_ids[:rem_blocks]
                    passage_id = str(src.get('passage_id') or '').strip()
                    block_allowed_source = self._allowed_source_text_for_blocks(
                        wid,
                        passage_id,
                        allowed_ids,
                        str(wording.get('matched_source_text') or '') if isinstance(wording, dict) else '',
                    )
                    if isinstance(wording, dict):
                        wording['matched_source_text'] = block_allowed_source
                    block_budgets[wid] = 0
                    rem_blocks = 0
                else:
                    block_budgets[wid] = rem_blocks - item_blocks
                    rem_blocks = block_budgets[wid]

            if isinstance(wording, dict):
                source_clipped_by_chars = False
                if rem_chars is not None and isinstance(wording.get('matched_source_text'), str):
                    source_clipped_by_chars, used = _clip_text_fields_in_budget(wording, ('matched_source_text',), rem_chars)
                    rem_chars = max(0, rem_chars - used)

                diffs = wording.get('differences')
                if isinstance(diffs, list) and diffs:
                    omitted_any_diff_source = False
                    for diff in diffs:
                        if not isinstance(diff, dict):
                            continue
                        if isinstance(diff.get('source'), str) and diff['source']:
                            # Enforce block membership FIRST even when char budget also applies
                            if source_clipped_by_blocks and (
                                not block_allowed_source or str(diff['source']) not in block_allowed_source
                            ):
                                diff['source'] = ''
                                omitted_any_diff_source = True
                                continue
                            if source_clipped_by_chars:
                                diff['source'] = ''
                                omitted_any_diff_source = True
                                continue
                            if rem_chars is not None:
                                diff_clipped, used = _clip_text_fields_in_budget(diff, ('source',), rem_chars)
                                rem_chars = max(0, rem_chars - used)
                                omitted_any_diff_source = omitted_any_diff_source or diff_clipped
                    if wording.get('diff_summary') or omitted_any_diff_source or source_clipped_by_chars or source_clipped_by_blocks:
                        wording['diff_summary'] = self._format_bounded_diff_summary(
                            diffs,
                            omitted_source=omitted_any_diff_source or source_clipped_by_chars or source_clipped_by_blocks,
                        )
                elif isinstance(wording.get('diff_summary'), str) and wording['diff_summary']:
                    if (rem_blocks is not None and rem_blocks <= 0 and source_clipped_by_blocks) or rem_chars == 0:
                        wording['diff_summary'] = 'Source wording differences omitted per policy.'
                    elif rem_chars is not None:
                        _, used = _clip_text_fields_in_budget(wording, ('diff_summary',), rem_chars)
                        rem_chars = max(0, rem_chars - used)

            zero_block_cap = decision.max_excerpt_blocks is not None and (
                (block_budgets[wid] == 0 and item_blocks == 0)
                or (rem_blocks == 0 and source_clipped_by_blocks and not (isinstance(wording, dict) and wording.get('matched_source_text')))
            )

            loc_check = item.get('locator_check')
            if isinstance(loc_check, dict):
                src_loc = loc_check.get('source_locator')
                if isinstance(src_loc, dict):
                    if zero_block_cap:
                        if isinstance(src_loc.get('evidence'), str):
                            src_loc['evidence'] = ''
                    elif rem_chars is not None:
                        _, used = _clip_text_fields_in_budget(src_loc, ('evidence',), rem_chars)
                        rem_chars = max(0, rem_chars - used)
                    witness = src_loc.get('witness')
                    if isinstance(witness, dict):
                        if zero_block_cap:
                            for wf in ('edition_evidence', 'notes'):
                                if isinstance(witness.get(wf), str):
                                    witness[wf] = ''
                        elif rem_chars is not None:
                            _, used = _clip_text_fields_in_budget(witness, ('edition_evidence', 'notes'), rem_chars)
                            rem_chars = max(0, rem_chars - used)

            quoted_in = item.get('quoted_in')
            if isinstance(quoted_in, dict):
                if zero_block_cap:
                    if isinstance(quoted_in.get('evidence'), str):
                        quoted_in['evidence'] = ''
                elif rem_chars is not None:
                    _, used = _clip_text_fields_in_budget(quoted_in, ('evidence',), rem_chars)
                    rem_chars = max(0, rem_chars - used)

            char_budgets[wid] = rem_chars

            for nested_key in ('acknowledgment', 'expired_acknowledgment'):
                nested_ack = item.get(nested_key)
                if isinstance(nested_ack, dict):
                    self._bound_ack_dict_in_budgets(
                        nested_ack,
                        char_budgets=char_budgets,
                        block_budgets=block_budgets,
                        bound_reasons=bound_reasons,
                        fallback_work_id=wid,
                    )

            item['bounded'] = True
            item['bound_reason'] = decision.bound_reason
            item['bound_scope'] = decision.bound_scope
            item['source_permission'] = decision.source_permission
            item['max_excerpt_chars'] = decision.max_excerpt_chars
            item['max_excerpt_blocks'] = decision.max_excerpt_blocks

        report['bounded'] = any_bounded
        report['bound_reason'] = (
            bound_reasons[0]
            if len(bound_reasons) == 1
            else (
                'One or more matched sources are bounded or local-only; returned source excerpts were bounded per policy.'
                if any_bounded
                else None
            )
        )
        return report

    def apply_quotation_acknowledgments_bounds(self, acknowledgments: list[dict[str, Any]]) -> dict[str, Any]:
        """Enforce per-work policy and shared excerpt bounds on `library quotation-check acknowledgments`."""
        bounded_list: list[dict[str, Any]] = []
        any_bounded = False
        bound_reasons: list[str] = []
        char_budgets: dict[str, int | None] = {}
        block_budgets: dict[str, int | None] = {}

        for item in acknowledgments:
            entry = copy.deepcopy(item)
            if self._bound_ack_dict_in_budgets(
                entry,
                char_budgets=char_budgets,
                block_budgets=block_budgets,
                bound_reasons=bound_reasons,
            ):
                any_bounded = True
            if self.is_pointer_mode:
                self._strip_in_app_private_paths(entry)
                entry['pointer_only'] = entry.get('max_excerpt_chars') == 0
            bounded_list.append(entry)
        out: dict[str, Any] = {
            'acknowledgments': bounded_list,
            'count': len(bounded_list),
            'bounded': any_bounded,
            'bound_reason': (
                bound_reasons[0]
                if len(bound_reasons) == 1
                else (
                    'One or more acknowledged items reference bounded or local-only sources; excerpts were bounded per policy.'
                    if any_bounded
                    else None
                )
            ),
        }
        if self.is_pointer_mode:
            out['dispatch_mode'] = DISPATCH_MODE_IN_APP_POINTER
            out['pointer_only_mode'] = True
        return out

    @staticmethod
    def _safe_pointer_footnote_comparisons(raw_comparisons: Any) -> list[dict[str, Any]]:
        """Rebuild footnote field comparisons for Local only sources from a pointer-safe allowlist."""
        safe: list[dict[str, Any]] = []
        if not isinstance(raw_comparisons, list):
            return safe
        for fc in raw_comparisons:
            if not isinstance(fc, dict):
                continue
            safe.append({
                'field': str(fc.get('field') or ''),
                'status': str(fc.get('status') or ''),
                'note_value': '',
                'library_value': '',
                'library_metadata_status': str(fc.get('library_metadata_status') or 'unknown'),
                'library_metadata_label': str(fc.get('library_metadata_label') or ''),
                'message': 'Field comparison details withheld for a Local only source.',
            })
        return safe

    def _safe_pointer_footnote_candidates(self, raw_candidates: Any) -> list[dict[str, Any]]:
        """Rebuild footnote candidates for Local only sources from pointer-safe catalog metadata only."""
        safe: list[dict[str, Any]] = []
        if not isinstance(raw_candidates, list):
            return safe
        for cand in raw_candidates:
            if not isinstance(cand, dict):
                continue
            c_wid = str(cand.get('work_id') or '').strip()
            if not c_wid or not self._work_exists_in_catalog(c_wid):
                safe.append({
                    'work_id': c_wid,
                    'title': '',
                    'author': '',
                    'year': '',
                    'edition': '',
                })
                continue
            c_body_idx = self._work_body_index(c_wid)
            safe_author = sanitize_pointer_attribution(
                str(cand.get('author') or ''),
                body_index=c_body_idx,
                require_body_index=True,
            )
            safe.append({
                'work_id': c_wid,
                'title': str(cand.get('title') or ''),
                'author': safe_author,
                'year': str(cand.get('year') or ''),
                'edition': str(cand.get('edition') or ''),
            })
        return safe

    def _safe_pointer_footnote_source_match(
        self,
        src: dict[str, Any],
        *,
        work_id: str,
        body_index: WorkBodyIndex | None,
    ) -> dict[str, Any]:
        """Rebuild a Local only footnote source_match from an allowlist of pointer-safe fields."""
        in_catalog = bool(work_id and self._work_exists_in_catalog(work_id))
        safe_section_title = ''
        if isinstance(src.get('section_title'), str) and src['section_title'].strip():
            safe_section_title, _ = sanitize_pointer_heading(
                src['section_title'],
                body_index=body_index,
                require_body_index=True,
            )
        safe_contrib_title = ''
        if isinstance(src.get('contribution_title'), str) and src['contribution_title'].strip():
            safe_contrib_title, _ = sanitize_pointer_heading(
                src['contribution_title'],
                body_index=body_index,
                require_body_index=True,
            )
        safe_author = ''
        if in_catalog and isinstance(src.get('work_author'), str) and src['work_author'].strip():
            safe_author = sanitize_pointer_attribution(
                src['work_author'],
                body_index=body_index,
                require_body_index=True,
            )
        safe_src: dict[str, Any] = {
            'work_id': work_id,
            'work_title': str(src.get('work_title') or '') if in_catalog else '',
            'work_author': safe_author,
            'work_year': str(src.get('work_year') or '') if in_catalog else '',
            'work_edition': str(src.get('work_edition') or '') if in_catalog else '',
            'work_formats': [
                str(fmt) for fmt in (src.get('work_formats') or []) if isinstance(fmt, str)
            ] if in_catalog else [],
            'section_id': str(src.get('section_id') or ''),
            'section_title': safe_section_title,
            'contribution_title': safe_contrib_title,
            'passage_id': str(src.get('passage_id') or ''),
            'receipt_id': src.get('receipt_id') if isinstance(src.get('receipt_id'), str) else None,
            'selection_id': src.get('selection_id') if isinstance(src.get('selection_id'), str) else None,
            'book_path': str(src.get('book_path') or ''),
            'read_path': str(src.get('read_path') or ''),
            'cite_path': str(src.get('cite_path') or ''),
            'read_url': str(src.get('read_url') or ''),
            'cite_url': str(src.get('cite_url') or ''),
            'pointer_only': True,
        }
        if self.is_pointer_mode:
            self._strip_in_app_private_paths(safe_src)
        return safe_src

    @staticmethod
    def _safe_pointer_footnote_ack(ack: Any) -> dict[str, Any] | None:
        if not isinstance(ack, dict):
            return None
        out: dict[str, Any] = {
            'acknowledgment_id': str(ack.get('acknowledgment_id') or ''),
            'project_id': str(ack.get('project_id') or ''),
            'finding_kind': str(ack.get('finding_kind') or ''),
            'target_key': str(ack.get('target_key') or ''),
            'target_sha256': str(ack.get('target_sha256') or ''),
            'finding_label': '',
            'reason': '',
            'acknowledged_at': str(ack.get('acknowledged_at') or ''),
            'active': bool(ack.get('active')),
            'revoked_at': ack.get('revoked_at'),
            'revoke_reason': '',
            'bounded': True,
            'pointer_only': True,
        }
        if 'expired' in ack:
            out['expired'] = bool(ack.get('expired'))
        if 'expired_reason' in ack:
            out['expired_reason'] = str(ack.get('expired_reason') or '')
        if isinstance(ack.get('actor'), dict):
            out['actor'] = copy.deepcopy(ack['actor'])
        return out

    def _scrub_local_footnote_item_pointer_only(
        self,
        fn_item: dict[str, Any],
        *,
        primary_wid: str,
    ) -> dict[str, Any]:
        """Rebuild a Local only footnote report item strictly from pointer-safe allowlisted fields."""
        src = fn_item.get('source_match') if isinstance(fn_item.get('source_match'), dict) else None
        body_idx = (
            self._work_body_index(primary_wid)
            if primary_wid and self._work_exists_in_catalog(primary_wid)
            else None
        )
        safe_src = (
            self._safe_pointer_footnote_source_match(src, work_id=primary_wid, body_index=body_idx)
            if src is not None
            else None
        )
        raw_pc = fn_item.get('parsed_citation') if isinstance(fn_item.get('parsed_citation'), dict) else {}
        safe_parsed_citation = {
            'citation_kind': str(raw_pc.get('citation_kind') or 'book'),
            'is_ibid': bool(raw_pc.get('is_ibid')),
            'is_full_note': bool(raw_pc.get('is_full_note')),
            'authors': [],
            'editors': [],
            'translators': [],
            'title': '',
            'contribution_title': '',
            'year': '',
            'edition': '',
            'formats': [],
            'zotero_detected': bool(raw_pc.get('zotero_detected')),
            'quoted_in': bool(raw_pc.get('quoted_in')),
        }
        safe_item: dict[str, Any] = {
            'item_id': str(fn_item.get('item_id') or ''),
            'index': int(fn_item.get('index', 0)),
            'note_type': str(fn_item.get('note_type') or 'footnote'),
            'note_id': str(fn_item.get('note_id') or ''),
            'note_label': str(fn_item.get('note_label') or ''),
            'short_note_label': str(fn_item.get('short_note_label') or ''),
            'note_text': '',
            'note_sha256': str(fn_item.get('note_sha256') or ''),
            'status': str(fn_item.get('status') or ''),
            'status_label': str(fn_item.get('status_label') or ''),
            'severity_rank': int(fn_item.get('severity_rank', 0)),
            'finding_kind': str(fn_item.get('finding_kind') or ''),
            'acknowledgeable': bool(fn_item.get('acknowledgeable')),
            'target_key': str(fn_item.get('target_key') or ''),
            'target_sha256': str(fn_item.get('target_sha256') or ''),
            'match_method': str(fn_item.get('match_method') or ''),
            'match_method_label': str(fn_item.get('match_method_label') or ''),
            'match_reason': 'Footnote check references a Local only source (details withheld).',
            'metadata_verification': str(fn_item.get('metadata_verification') or 'not_applicable'),
            'metadata_verification_label': str(fn_item.get('metadata_verification_label') or ''),
            'summary': 'Footnote check references a Local only source (wording withheld).',
            'parsed_citation': safe_parsed_citation,
            'field_comparisons': self._safe_pointer_footnote_comparisons(fn_item.get('field_comparisons')),
            'mismatched_fields': [
                str(f) for f in (fn_item.get('mismatched_fields') or []) if isinstance(f, str)
            ],
            'source_match': safe_src,
            'candidates': self._safe_pointer_footnote_candidates(fn_item.get('candidates')),
            'acknowledged': bool(fn_item.get('acknowledged')),
            'effective_status': str(fn_item.get('effective_status') or ''),
            'acknowledgment': self._safe_pointer_footnote_ack(fn_item.get('acknowledgment')),
            'expired_acknowledgment': self._safe_pointer_footnote_ack(fn_item.get('expired_acknowledgment')),
            'pointer_only': True,
            'bounded': True,
        }
        return safe_item

    def _scrub_local_footnote_finding_pointer_only(
        self,
        finding: dict[str, Any],
        *,
        f_wid: str | None,
    ) -> None:
        """Rebuild a Local only footnote pre-submission finding target from a pointer-safe allowlist."""
        f_target = finding.get('target') if isinstance(finding.get('target'), dict) else {}
        src_wid = str(f_target.get('source_work_id') or f_wid or '').strip()
        in_catalog = bool(src_wid and self._work_exists_in_catalog(src_wid))
        finding['target'] = {
            'item_id': str(f_target.get('item_id') or ''),
            'note_type': str(f_target.get('note_type') or 'footnote'),
            'note_id': str(f_target.get('note_id') or ''),
            'note_label': str(f_target.get('note_label') or ''),
            'note_text': '',
            'status': str(f_target.get('status') or ''),
            'status_label': str(f_target.get('status_label') or ''),
            'match_method': str(f_target.get('match_method') or ''),
            'match_method_label': str(f_target.get('match_method_label') or ''),
            'metadata_verification': str(f_target.get('metadata_verification') or 'not_applicable'),
            'metadata_verification_label': str(f_target.get('metadata_verification_label') or ''),
            'mismatched_fields': [
                str(f) for f in (f_target.get('mismatched_fields') or []) if isinstance(f, str)
            ],
            'field_comparisons': self._safe_pointer_footnote_comparisons(f_target.get('field_comparisons')),
            'candidates': self._safe_pointer_footnote_candidates(f_target.get('candidates')),
            'source_work_id': src_wid,
            'source_work_title': str(f_target.get('source_work_title') or '') if in_catalog else '',
            'finding_kind': str(f_target.get('finding_kind') or ''),
            'target_key': str(f_target.get('target_key') or ''),
            'target_sha256': str(f_target.get('target_sha256') or ''),
        }
        finding['summary'] = 'Finding references a Local only source (wording withheld).'
        if isinstance(finding.get('acknowledgment'), dict):
            finding['acknowledgment'] = self._safe_pointer_footnote_ack(finding['acknowledgment'])
        if isinstance(finding.get('expired_acknowledgment'), dict):
            finding['expired_acknowledgment'] = self._safe_pointer_footnote_ack(finding['expired_acknowledgment'])
        finding['pointer_only'] = True
        finding['bounded'] = True

    def apply_pre_submission_bounds(self, raw_result: dict[str, Any]) -> dict[str, Any]:
        """Apply source and Project AI policy excerpt or pointer bounds across the entire pre-submission response."""
        result = copy.deepcopy(raw_result)
        sections = result.get('sections')
        if (
            self.is_pointer_mode
            and isinstance(sections, dict)
            and isinstance(sections.get('quotations'), dict)
            and sections['quotations'].get('dispatch_mode') != DISPATCH_MODE_IN_APP_POINTER
        ):
            sections['quotations'] = self.apply_quotation_check_bounds(sections['quotations'])
        shared_work_chars: dict[str, int] = {}
        shared_work_blocks: dict[str, int] = {}
        if (
            self.is_pointer_mode
            and isinstance(sections, dict)
            and isinstance(sections.get('work_record'), dict)
            and sections['work_record'].get('dispatch_mode') != DISPATCH_MODE_IN_APP_POINTER
        ):
            sections['work_record'] = self.apply_work_record_bounds(
                sections['work_record'],
                work_used_chars=shared_work_chars,
                work_used_blocks=shared_work_blocks,
            )
        if (
            self.is_pointer_mode
            and isinstance(sections, dict)
            and isinstance(sections.get('usage'), list)
        ):
            sections['usage'] = self.apply_usage_list_bounds(
                sections['usage'],
                work_used_chars=shared_work_chars,
                work_used_blocks=shared_work_blocks,
            )
        quot_sec = sections.get('quotations') if isinstance(sections, dict) else None
        q_bounded = bool(isinstance(quot_sec, dict) and quot_sec.get('bounded'))
        q_reason = quot_sec.get('bound_reason') if isinstance(quot_sec, dict) else None
        fn_any_bounded = False
        fn_bound_reasons: list[str] = []
        fn_pointer_bound_reason = (
            'Local only footnote-check findings carry pointer-safe status metadata with source and note wording withheld.'
        )

        def _collect_footnote_work_ids(obj: dict[str, Any], *, is_finding: bool) -> tuple[str, list[str]]:
            wids: list[str] = []
            primary = ''
            if is_finding:
                f_t = obj.get('target') if isinstance(obj.get('target'), dict) else {}
                primary = str(resolve_usage_work_id(self.lib, f_t) or '').strip()
                cands = f_t.get('candidates')
            else:
                src_m = obj.get('source_match') if isinstance(obj.get('source_match'), dict) else None
                primary = str(src_m.get('work_id') or '').strip() if src_m else ''
                cands = obj.get('candidates')
            if primary:
                wids.append(primary)
            if isinstance(cands, list):
                for cand in cands:
                    if isinstance(cand, dict):
                        c_wid = str(cand.get('work_id') or '').strip()
                        if c_wid and c_wid not in wids:
                            wids.append(c_wid)
            return primary, wids

        def _clip_parsed_citation_in_budget(pc: Any, budget: int) -> int:
            if not isinstance(pc, dict):
                return 0
            used_total = 0
            rem = max(0, budget)
            _, u_str = _clip_text_fields_in_budget(
                pc,
                ('title', 'contribution_title', 'year', 'edition'),
                rem,
            )
            used_total += u_str
            rem = max(0, rem - u_str)
            for list_key in ('authors', 'editors', 'translators', 'formats'):
                raw_list = pc.get(list_key)
                if not isinstance(raw_list, list):
                    continue
                clipped_list: list[str] = []
                for entry in raw_list:
                    if not isinstance(entry, str):
                        continue
                    if rem <= 0:
                        break
                    if len(entry) <= rem:
                        clipped_list.append(entry)
                        used_total += len(entry)
                        rem -= len(entry)
                    else:
                        clipped_entry, _ = truncate_excerpt(entry, rem)
                        if clipped_entry:
                            clipped_list.append(clipped_entry)
                            used_total += len(clipped_entry)
                        rem = 0
                        break
                pc[list_key] = clipped_list
            return used_total

        if self.is_pointer_mode:
            # Scrub any finding targeting a local-only or unresolved work before applying general cap.
            findings_pre = result.get('findings')
            if isinstance(findings_pre, list):
                for finding in findings_pre:
                    if not isinstance(finding, dict):
                        continue
                    f_target = finding.get('target') if isinstance(finding.get('target'), dict) else {}
                    f_wid = resolve_usage_work_id(self.lib, f_target)
                    is_local_finding = False
                    if f_wid:
                        if not self._work_exists_in_catalog(f_wid):
                            is_local_finding = True
                        else:
                            is_local_finding = self.resolve_source_policy(f_wid).pointer_only
                    if not is_local_finding and isinstance(f_target.get('candidates'), list):
                        for cand in f_target['candidates']:
                            if not isinstance(cand, dict):
                                continue
                            c_wid = str(cand.get('work_id') or '').strip()
                            if not c_wid:
                                continue
                            if not self._work_exists_in_catalog(c_wid) or self.resolve_source_policy(c_wid).pointer_only:
                                is_local_finding = True
                                break
                    if is_local_finding:
                        if finding.get('section') == 'footnotes':
                            fn_any_bounded = True
                            if fn_pointer_bound_reason not in fn_bound_reasons:
                                fn_bound_reasons.append(fn_pointer_bound_reason)
                            self._scrub_local_footnote_finding_pointer_only(finding, f_wid=f_wid)
                            continue
                        for tk in (
                            'quote_text',
                            'cited_locator',
                            'citation_text',
                            'note_text',
                            'before',
                            'after',
                            'text',
                            'source',
                        ):
                            if isinstance(f_target.get(tk), str):
                                f_target[tk] = ''
                        if isinstance(finding.get('summary'), str):
                            finding['summary'] = 'Finding references a Local only source (wording withheld).'
                        finding['pointer_only'] = True
            if isinstance(sections, dict) and isinstance(sections.get('footnotes'), dict):
                fn_section = sections['footnotes']
                fn_items = fn_section.get('items')
                if isinstance(fn_items, list):
                    for fn_idx, fn_item in enumerate(fn_items):
                        if not isinstance(fn_item, dict):
                            continue
                        primary_wid, ref_wids = _collect_footnote_work_ids(fn_item, is_finding=False)
                        is_local_fn = False
                        for rw in ref_wids:
                            if not self._work_exists_in_catalog(rw) or self.resolve_source_policy(rw).pointer_only:
                                is_local_fn = True
                                break
                        if is_local_fn:
                            fn_any_bounded = True
                            if fn_pointer_bound_reason not in fn_bound_reasons:
                                fn_bound_reasons.append(fn_pointer_bound_reason)
                            fn_items[fn_idx] = self._scrub_local_footnote_item_pointer_only(
                                fn_item,
                                primary_wid=primary_wid,
                            )
                    if fn_any_bounded:
                        fn_section['bounded'] = True
                        fn_section['bound_reason'] = fn_pointer_bound_reason
                fn_section['dispatch_mode'] = DISPATCH_MODE_IN_APP_POINTER
                fn_section['pointer_only_mode'] = True
            self._strip_in_app_private_paths(result)
            result['dispatch_mode'] = DISPATCH_MODE_IN_APP_POINTER
            result['pointer_only_mode'] = True
        else:
            # Normal Agent CLI mode: enforce per-source limits (`local_only` / `max_excerpt_chars` /
            # `pointer_only`) across footnote findings and `sections['footnotes']['items']` too!
            fn_char_budgets: dict[str, int] = {}

            def _resolve_fn_source_bounds(ref_wids: list[str]) -> tuple[bool, bool, int | None, list[str], str]:
                """Return ``(is_bounded, zero_scrub, min_cap, bounded_wids, reason)`` across ``ref_wids``."""
                bounded_wids: list[str] = []
                zero_scrub = False
                min_cap: int | None = None
                first_reason = ''
                for rw in ref_wids:
                    if not self._work_exists_in_catalog(rw):
                        zero_scrub = True
                        bounded_wids.append(rw)
                        min_cap = 0
                        if not first_reason:
                            first_reason = POINTER_ONLY_UNRESOLVED_REASON
                        continue
                    dec = self.resolve_source_policy(rw)
                    if dec.pointer_only or (
                        dec.excerpt_bounded and (dec.max_excerpt_chars == 0 or dec.max_excerpt_blocks == 0)
                    ):
                        zero_scrub = True
                        bounded_wids.append(rw)
                        min_cap = 0
                        if dec.bound_reason and not first_reason:
                            first_reason = dec.bound_reason
                    elif dec.excerpt_bounded and dec.max_excerpt_chars is not None:
                        bounded_wids.append(rw)
                        if rw not in fn_char_budgets:
                            fn_char_budgets[rw] = dec.max_excerpt_chars
                        if min_cap is None or dec.max_excerpt_chars < min_cap:
                            min_cap = dec.max_excerpt_chars
                        if dec.bound_reason and not first_reason:
                            first_reason = dec.bound_reason
                if not bounded_wids:
                    return False, False, None, [], ''
                reason = first_reason or (
                    'Footnote check references a Local only or bounded source; returned wording was bounded per policy.'
                )
                return True, zero_scrub, min_cap, bounded_wids, reason

            findings_cli = result.get('findings')
            if isinstance(findings_cli, list):
                for finding in findings_cli:
                    if not isinstance(finding, dict) or finding.get('section') != 'footnotes':
                        continue
                    primary_wid, ref_wids = _collect_footnote_work_ids(finding, is_finding=True)
                    is_bnd, zero_scrub, min_cap, bounded_wids, b_reason = _resolve_fn_source_bounds(ref_wids)
                    if not is_bnd:
                        continue
                    fn_any_bounded = True
                    if b_reason not in fn_bound_reasons:
                        fn_bound_reasons.append(b_reason)
                    if zero_scrub:
                        self._scrub_local_footnote_finding_pointer_only(finding, f_wid=primary_wid)
                        finding['pointer_only'] = any(
                            not self._work_exists_in_catalog(w) or self.resolve_source_policy(w).pointer_only
                            for w in bounded_wids
                        )
                        finding['max_excerpt_chars'] = 0
                        finding['bound_reason'] = b_reason
                    else:
                        avail = min(fn_char_budgets[w] for w in bounded_wids)
                        rem = avail
                        _, u_sum = _clip_text_fields_in_budget(finding, ('summary',), rem)
                        rem = max(0, rem - u_sum)
                        f_target = finding.get('target')
                        if isinstance(f_target, dict):
                            _, u_note = _clip_text_fields_in_budget(f_target, ('note_text',), rem)
                            rem = max(0, rem - u_note)
                            if isinstance(f_target.get('field_comparisons'), list):
                                for fc in f_target['field_comparisons']:
                                    if isinstance(fc, dict):
                                        _, u_fc = _clip_text_fields_in_budget(
                                            fc, ('note_value', 'library_value', 'message'), rem
                                        )
                                        rem = max(0, rem - u_fc)
                        for ack_key in ('acknowledgment', 'expired_acknowledgment'):
                            ack_obj = finding.get(ack_key)
                            if isinstance(ack_obj, dict):
                                _, u_ack = _clip_text_fields_in_budget(ack_obj, ('reason', 'finding_label'), rem)
                                rem = max(0, rem - u_ack)
                        used = max(0, avail - rem)
                        for w in bounded_wids:
                            fn_char_budgets[w] = max(0, fn_char_budgets[w] - used)
                        finding['bounded'] = True
                        finding['max_excerpt_chars'] = min_cap
                        finding['bound_reason'] = b_reason

            if isinstance(sections, dict) and isinstance(sections.get('footnotes'), dict):
                fn_section = sections['footnotes']
                fn_items = fn_section.get('items')
                if isinstance(fn_items, list):
                    for fn_idx, fn_item in enumerate(fn_items):
                        if not isinstance(fn_item, dict):
                            continue
                        primary_wid, ref_wids = _collect_footnote_work_ids(fn_item, is_finding=False)
                        is_bnd, zero_scrub, min_cap, bounded_wids, b_reason = _resolve_fn_source_bounds(ref_wids)
                        if not is_bnd:
                            continue
                        fn_any_bounded = True
                        if b_reason not in fn_bound_reasons:
                            fn_bound_reasons.append(b_reason)
                        if zero_scrub:
                            scrubbed = self._scrub_local_footnote_item_pointer_only(
                                fn_item,
                                primary_wid=primary_wid,
                            )
                            scrubbed['pointer_only'] = any(
                                not self._work_exists_in_catalog(w) or self.resolve_source_policy(w).pointer_only
                                for w in bounded_wids
                            )
                            scrubbed['max_excerpt_chars'] = 0
                            scrubbed['bound_reason'] = b_reason
                            fn_items[fn_idx] = scrubbed
                        else:
                            avail = min(fn_char_budgets[w] for w in bounded_wids)
                            rem = avail
                            _, u_fn = _clip_text_fields_in_budget(
                                fn_item, ('note_text', 'summary', 'match_reason'), rem
                            )
                            rem = max(0, rem - u_fn)
                            u_pc = _clip_parsed_citation_in_budget(fn_item.get('parsed_citation'), rem)
                            rem = max(0, rem - u_pc)
                            if isinstance(fn_item.get('field_comparisons'), list):
                                for fc in fn_item['field_comparisons']:
                                    if isinstance(fc, dict):
                                        _, u_fc = _clip_text_fields_in_budget(
                                            fc, ('note_value', 'library_value', 'message'), rem
                                        )
                                        rem = max(0, rem - u_fc)
                            for ack_key in ('acknowledgment', 'expired_acknowledgment'):
                                ack_obj = fn_item.get(ack_key)
                                if isinstance(ack_obj, dict):
                                    _, u_ack = _clip_text_fields_in_budget(
                                        ack_obj, ('reason', 'finding_label'), rem
                                    )
                                    rem = max(0, rem - u_ack)
                            used = max(0, avail - rem)
                            for w in bounded_wids:
                                fn_char_budgets[w] = max(0, fn_char_budgets[w] - used)
                            fn_item['bounded'] = True
                            fn_item['max_excerpt_chars'] = min_cap
                            fn_item['bound_reason'] = b_reason
                if fn_any_bounded:
                    fn_section['bounded'] = True
                    fn_section['bound_reason'] = ' '.join(fn_bound_reasons)

        proj_cap = self._project_excerpt_cap()
        any_bounded = q_bounded or fn_any_bounded
        reasons: list[str] = []
        if q_bounded and q_reason:
            reasons.append(str(q_reason))
        for br in fn_bound_reasons:
            if br not in reasons:
                reasons.append(br)

        if proj_cap is not None:
            remaining = proj_cap
            findings = result.get('findings')
            if isinstance(findings, list):
                for finding in findings:
                    if not isinstance(finding, dict):
                        continue
                    _, used = _clip_text_fields_in_budget(finding, ('summary',), remaining)
                    remaining = max(0, remaining - used)
                    target = finding.get('target')
                    if isinstance(target, dict):
                        _, t_used = _clip_text_fields_in_budget(
                            target,
                            (
                                'quote_text',
                                'cited_locator',
                                'citation_text',
                                'note_text',
                                'before',
                                'after',
                                'text',
                                'source',
                            ),
                            remaining,
                        )
                        remaining = max(0, remaining - t_used)
                        if isinstance(target.get('field_comparisons'), list):
                            for fc in target['field_comparisons']:
                                if isinstance(fc, dict):
                                    _, fc_used = _clip_text_fields_in_budget(
                                        fc,
                                        ('note_value', 'library_value', 'message'),
                                        remaining,
                                    )
                                    remaining = max(0, remaining - fc_used)

            if isinstance(result.get('spoken_summary'), str):
                _, s_used = _clip_text_fields_in_budget(result, ('spoken_summary',), remaining)
                remaining = max(0, remaining - s_used)

            if isinstance(sections, dict):
                fn_sec = sections.get('footnotes')
                if isinstance(fn_sec, dict) and isinstance(fn_sec.get('items'), list):
                    for fn_item in fn_sec['items']:
                        if not isinstance(fn_item, dict):
                            continue
                        _, fn_used = _clip_text_fields_in_budget(
                            fn_item,
                            ('note_text', 'summary', 'match_reason'),
                            remaining,
                        )
                        remaining = max(0, remaining - fn_used)
                        u_pc_proj = _clip_parsed_citation_in_budget(fn_item.get('parsed_citation'), remaining)
                        remaining = max(0, remaining - u_pc_proj)
                        if isinstance(fn_item.get('field_comparisons'), list):
                            for fc in fn_item['field_comparisons']:
                                if isinstance(fc, dict):
                                    _, fc_used = _clip_text_fields_in_budget(
                                        fc,
                                        ('note_value', 'library_value', 'message'),
                                        remaining,
                                    )
                                    remaining = max(0, remaining - fc_used)
                        for nested_key in ('acknowledgment', 'expired_acknowledgment'):
                            nested_ack = fn_item.get(nested_key)
                            if isinstance(nested_ack, dict):
                                _, na_used = _clip_text_fields_in_budget(
                                    nested_ack,
                                    ('reason', 'finding_label'),
                                    remaining,
                                )
                                remaining = max(0, remaining - na_used)
                pr_sec = sections.get('proofreading')
                if isinstance(pr_sec, dict) and isinstance(pr_sec.get('passes'), list):
                    for p in pr_sec['passes']:
                        if not isinstance(p, dict):
                            continue
                        _, p_used = _clip_text_fields_in_budget(p, ('error',), remaining)
                        remaining = max(0, remaining - p_used)
                        if isinstance(p.get('outcomes'), list):
                            for outcome in p['outcomes']:
                                if isinstance(outcome, dict):
                                    _, o_used = _clip_text_fields_in_budget(
                                        outcome,
                                        ('observed_text', 'before', 'after', 'note', 'reason', 'anchor', 'context'),
                                        remaining,
                                    )
                                    remaining = max(0, remaining - o_used)
                        if isinstance(p.get('edits'), list):
                            for edit_item in p['edits']:
                                if isinstance(edit_item, dict):
                                    _, ed_used = _clip_text_fields_in_budget(
                                        edit_item,
                                        (
                                            'before',
                                            'after',
                                            'anchor',
                                            'context',
                                            'note',
                                            'observed_text',
                                            'reason',
                                            'review_note',
                                        ),
                                        remaining,
                                    )
                                    remaining = max(0, remaining - ed_used)
                        if isinstance(p.get('comments'), list):
                            for comment in p['comments']:
                                if isinstance(comment, dict):
                                    _, c_used = _clip_text_fields_in_budget(
                                        comment,
                                        ('text', 'note', 'comment', 'anchor', 'topic'),
                                        remaining,
                                    )
                                    remaining = max(0, remaining - c_used)
                        rec_targets: list[dict[str, Any]] = []
                        if isinstance(p.get('reconciliations'), list):
                            rec_targets.extend(r for r in p['reconciliations'] if isinstance(r, dict))
                        if isinstance(p.get('latest_reconciliation'), dict):
                            rec_targets.append(p['latest_reconciliation'])
                        for rec_item in rec_targets:
                            _, r_used = _clip_text_fields_in_budget(rec_item, ('note',), remaining)
                            remaining = max(0, remaining - r_used)
                            if isinstance(rec_item.get('outcomes'), list):
                                for rec_out in rec_item['outcomes']:
                                    if isinstance(rec_out, dict):
                                        _, ro_used = _clip_text_fields_in_budget(
                                            rec_out,
                                            ('observed_text', 'before', 'after', 'note', 'reason'),
                                            remaining,
                                        )
                                        remaining = max(0, remaining - ro_used)
                wn_sec = sections.get('work_notes')
                if isinstance(wn_sec, dict) and isinstance(wn_sec.get('pending'), list):
                    for note_item in wn_sec['pending']:
                        if isinstance(note_item, dict):
                            _, n_used = _clip_text_fields_in_budget(
                                note_item,
                                ('text', 'source', 'dismiss_reason', 'confirmation_note'),
                                remaining,
                            )
                            remaining = max(0, remaining - n_used)
                            revs = note_item.get('revisions')
                            if isinstance(revs, list):
                                for rev in revs:
                                    if isinstance(rev, dict):
                                        _, rev_used = _clip_text_fields_in_budget(
                                            rev,
                                            ('text', 'source', 'note'),
                                            remaining,
                                        )
                                        remaining = max(0, remaining - rev_used)
                rc_sec = sections.get('record_completeness')
                if isinstance(rc_sec, dict):
                    _, rc_used = self._bound_attachment_lists_in_budget(
                        rc_sec,
                        (('linked_attachments', ('source_label', 'note')), ('linked_conversations', ('title',))),
                        remaining,
                    )
                    remaining = max(0, rc_used)

            entry = result.get('work_record_entry')
            if isinstance(entry, dict):
                _, e_used = self._bound_work_record_entry_dict(entry, remaining)
                remaining = max(0, remaining - e_used)

            any_bounded = True
            reasons.append(
                f'Bounded excerpt enforced by Project AI policy: at most {proj_cap} characters per agent call.'
            )

        if any_bounded:
            result['bounded'] = True
            result['bound_reason'] = ' '.join(reasons) if reasons else (
                'Returned excerpts were bounded per source or Project AI policy.'
            )
        return result

    @staticmethod
    def _strict_int_kwarg(kwargs: dict[str, Any], key: str, default: int, *, minimum: int = 0) -> int:
        raw_val = kwargs.get(key, default)
        if raw_val is None:
            return default
        if not is_strict_int(raw_val) or raw_val < minimum:
            raise ValueError(f'{key} must be an integer >= {minimum}.')
        return raw_val

    @staticmethod
    def _strict_bool_kwarg(kwargs: dict[str, Any], key: str, default: bool = False) -> bool:
        raw_val = kwargs.get(key, default)
        if raw_val is None:
            return default
        if type(raw_val) is not bool:
            raise ValueError(f'{key} must be a boolean.')
        return raw_val

    def _resolve_target_project_checkpoint(
        self,
        raw_project_id: Any,
        *,
        required: bool = False,
    ) -> tuple[AgentCheckpoint, str | None]:
        """Enforce target project policy whenever a project_id kwarg is supplied to dispatch."""
        if raw_project_id is None or (isinstance(raw_project_id, str) and not raw_project_id.strip()):
            if self.project is not None:
                return self, str(self.project['id'])
            if required:
                raise ValueError('Provide project_id or bind a project to dispatch this tool.')
            return self, None
        if not isinstance(raw_project_id, str):
            raise ValueError('project_id must be a string.')
        pid = raw_project_id.strip()
        if self.project is not None:
            if pid != self.project['id']:
                raise ValueError('Dispatched project_id does not match the checkpoint’s bound project.')
            return self, str(self.project['id'])
        try:
            target_project = self.lib.project(pid)
        except (ValueError, KeyError, PolicyConfigurationError, OSError) as exc:
            raise PolicyStateError(
                f'Refused dispatch because project {pid!r} could not be verified: {_format_policy_error(exc)}'
            ) from None
        if target_project.get('archived'):
            raise PolicyStateError(f'Refused dispatch because project {pid!r} is archived.')
        target_cp = AgentCheckpoint(
            self.lib,
            actor=self.actor,
            project=target_project,
            producer=self.producer,
            log_refusals=self._log_refusals,
            dispatch_mode=self.dispatch_mode,
            persist_pointers=self._persist_pointers,
            external_allowed_max_chars=self.in_app_external_max_chars,
            external_allowed_max_blocks=self.in_app_external_max_blocks,
            external_allowed_search_hit_max_chars=self.in_app_search_hit_max_chars,
            external_allowed_search_total_chars=self.in_app_search_total_chars,
        )
        return target_cp, pid

    def dispatch(self, tool_name: str, **kwargs: Any) -> Any:
        """Execute a library tool through this single checkpoint (policy + bounds or pointer mode).

        Refreshes live source AI permissions and bound project policy on every call so
        reused checkpoints never rely on stale permission snapshots.

        Supports: ``search``, ``read``, ``read_unit``, ``contents``, ``cite``,
        ``cite_unit``, ``cite_selection``, ``selection``, ``create_selection``,
        ``zotero_export``, ``scripture_passage``, ``usage_list``, ``work_record``,
        ``book``, ``books``, ``status``, and ``quotation_check``.
        """
        if not isinstance(tool_name, str) or not tool_name.strip():
            raise ValueError('Provide a valid library tool name to dispatch.')
        tool = tool_name.strip()
        self.refresh_policy_state()

        raw_project_id = kwargs.get('project_id')
        if raw_project_id is not None and not (isinstance(raw_project_id, str) and not raw_project_id.strip()):
            target_cp, _ = self._resolve_target_project_checkpoint(raw_project_id, required=False)
            if target_cp is not self:
                forwarded = dict(kwargs)
                forwarded.pop('project_id', None)
                out = target_cp._dispatch_resolved(tool, forwarded)
                self._pointer_registry.update(target_cp._pointer_registry)
                return out

        return self._dispatch_resolved(tool, kwargs)

    def _dispatch_resolved(self, tool: str, kwargs: dict[str, Any]) -> Any:
        if tool == 'search':
            query = str(kwargs['query'])
            exact_flag = self._strict_bool_kwarg(kwargs, 'exact', False)
            semantic_flag = self._strict_bool_kwarg(kwargs, 'semantic', False)
            engine_arg = kwargs.get('engine')
            with_context = self._strict_bool_kwarg(kwargs, 'with_context', False)
            effective_engine, _ = self.resolve_search_engine(
                exact_flag=exact_flag,
                semantic_flag=semantic_flag,
                engine_arg=engine_arg,
                with_context=with_context,
            )
            raw = self.lib.search(
                query,
                focus=kwargs.get('focus'),
                mode=kwargs.get('mode'),
                filters=kwargs.get('filters'),
                limit=self._strict_int_kwarg(kwargs, 'limit', 12, minimum=1),
                connections=self._strict_int_kwarg(kwargs, 'connections', 5, minimum=0),
                engine=effective_engine,
            )
            return self.apply_search_bounds(
                raw,
                query=query,
                with_context=with_context,
                context_passages=self._strict_int_kwarg(kwargs, 'context_passages', DEFAULT_CONTEXT_PASSAGES, minimum=0),
                hit_max_chars=self._strict_int_kwarg(kwargs, 'hit_max_chars', DEFAULT_HIT_CHARS, minimum=1),
                total_chars=self._strict_int_kwarg(kwargs, 'total_chars', DEFAULT_TOTAL_CHARS, minimum=1),
            )

        if tool == 'read':
            self.enforce_project_policy('read')
            passage_id = str(kwargs['passage_id'])
            offset = self._strict_int_kwarg(kwargs, 'offset', 0, minimum=0)
            context = self._strict_int_kwarg(kwargs, 'context', 3, minimum=0)
            max_chars = kwargs.get('max_chars')
            if max_chars is not None and (not is_strict_int(max_chars) or max_chars < 1):
                raise ValueError('max_chars must be an integer >= 1.')
            work_id = lookup_passage_work_id(self.lib, passage_id)
            source_policy = self.resolve_source_policy(work_id) if work_id is not None else None
            if source_policy is not None:
                self.enforce_read_navigation('read', source_policy, offset=offset)
            read_context = (
                0
                if (source_policy is None or source_policy.navigation_restricted)
                else context
            )
            read_max = (
                MIN_HIT_CHARS
                if (source_policy is not None and source_policy.pointer_only)
                else (max_chars if max_chars is not None else 20_000)
            )
            raw = self.lib.read(passage_id, context=read_context, offset=offset, max_chars=read_max)
            if source_policy is None:
                resolved_wid = str((raw.get('passage') or {}).get('work_id') or (raw.get('work') or {}).get('id') or '')
                source_policy = self.resolve_source_policy(resolved_wid)
                self.enforce_read_navigation('read', source_policy, offset=offset)
            return self.apply_read_bounds(raw, source_policy, max_chars_override=max_chars)

        if tool == 'read_unit':
            self.enforce_project_policy('read-unit')
            unit_id = str(kwargs['unit_id'])
            cursor = self._strict_int_kwarg(kwargs, 'cursor', 0, minimum=0)
            anchor = kwargs.get('anchor')
            max_chars = kwargs.get('max_chars')
            if max_chars is not None and (not is_strict_int(max_chars) or max_chars < 1):
                raise ValueError('max_chars must be an integer >= 1.')
            work_id = lookup_unit_work_id(self.lib, unit_id)
            source_policy = self.resolve_source_policy(work_id) if work_id is not None else None
            if source_policy is not None:
                self.enforce_read_navigation('read-unit', source_policy, cursor=cursor, anchor=anchor)
            read_max = (
                MIN_HIT_CHARS
                if (source_policy is not None and source_policy.pointer_only)
                else (max_chars if max_chars is not None else 200_000)
            )
            raw = self.lib.read_unit(unit_id, anchor=anchor, cursor=cursor, max_chars=read_max)
            if source_policy is None:
                resolved_wid = str((raw.get('unit') or {}).get('work_id') or (raw.get('work') or {}).get('id') or '')
                source_policy = self.resolve_source_policy(resolved_wid)
                self.enforce_read_navigation('read-unit', source_policy, cursor=cursor, anchor=anchor)
            return self.apply_read_unit_bounds(raw, source_policy, max_chars_override=max_chars)

        if tool == 'contents':
            self.enforce_project_policy('contents')
            work_id = str(kwargs['work_id'])
            raw = self.lib.contents(
                work_id,
                offset=self._strict_int_kwarg(kwargs, 'offset', 0, minimum=0),
                limit=self._strict_int_kwarg(kwargs, 'limit', 100, minimum=1),
            )
            resolved_wid = str((raw.get('work') or {}).get('id') or work_id)
            source_policy = self.resolve_source_policy(resolved_wid)
            return self.apply_contents_bounds(raw, source_policy)

        if tool == 'cite':
            self.enforce_project_policy('cite')
            passage_id = str(kwargs['passage_id'])
            locator = kwargs.get('locator')
            segment_id = kwargs.get('segment_id')
            work_id = lookup_passage_work_id(self.lib, passage_id)
            try:
                raw = self.lib.cite(
                    passage_id,
                    locator=locator,
                    segment_id=segment_id,
                    _include_warning_provenance=True,
                )
            except TypeError as exc:
                if '_include_warning_provenance' not in str(exc):
                    raise
                raw = self.lib.cite(passage_id, locator=locator, segment_id=segment_id)
            resolved_wid = work_id or str((raw.get('source_identity') or {}).get('work_id') or '')
            source_policy = self.resolve_source_policy(resolved_wid)
            return self.apply_cite_bounds(
                raw,
                source_policy,
                segment_requested=bool(segment_id),
                passage_id=passage_id,
            )

        if tool == 'cite_unit':
            self.enforce_project_policy('cite-unit')
            unit_id = str(kwargs['unit_id'])
            locator = kwargs.get('locator')
            work_id = lookup_unit_work_id(self.lib, unit_id)
            raw = self.lib.cite_unit(unit_id, locator=locator)
            resolved_wid = work_id or str((raw.get('source_identity') or {}).get('work_id') or '')
            source_policy = self.resolve_source_policy(resolved_wid)
            return self.apply_cite_bounds(raw, source_policy)

        if tool == 'cite_selection':
            self.enforce_project_policy('cite-selection')
            selection_id = str(kwargs['selection_id'])
            locator = kwargs.get('locator')
            work_id = lookup_selection_work_id(self.lib, selection_id)
            raw = self.lib.cite_selection(selection_id, locator=locator)
            resolved_wid = work_id or str((raw.get('source_identity') or {}).get('work_id') or '')
            source_policy = self.resolve_source_policy(resolved_wid)
            return self.apply_cite_bounds(raw, source_policy)

        if tool == 'selection':
            self.enforce_project_policy('selection')
            selection_id = str(kwargs['selection_id'])
            work_id = lookup_selection_work_id(self.lib, selection_id)
            raw = self.lib.selection(selection_id)
            resolved_wid = work_id or str(raw.get('work_id') or '')
            source_policy = self.resolve_source_policy(resolved_wid)
            return self.apply_selection_bounds(raw, source_policy)

        if tool == 'create_selection':
            self.enforce_project_policy('create-selection')
            unit_id = str(kwargs['unit_id'])
            source_ranges = kwargs['source_ranges']
            work_id = lookup_unit_work_id(self.lib, unit_id)
            source_policy = self.resolve_source_policy(work_id) if work_id is not None else None
            if source_policy is not None:
                self.enforce_selection_creation_bounds(source_policy, source_ranges, unit_id=unit_id)
            raw = self.lib.create_selection(
                unit_id,
                source_ranges,
                project_id=self.project['id'] if self.project is not None else None,
                actor=self.actor,
                producer=self.producer,
            )
            if source_policy is None:
                source_policy = self.resolve_source_policy(str(raw.get('work_id') or ''))
                self.enforce_selection_creation_bounds(source_policy, source_ranges, unit_id=unit_id)
            return self.apply_selection_bounds(raw, source_policy)

        if tool == 'zotero_export':
            from .zotero_export import export_csl_json

            self.enforce_project_policy('zotero')
            raw = export_csl_json(
                self.lib,
                str(kwargs['target_id']),
                scope=kwargs.get('scope'),
                locator=kwargs.get('locator'),
                segment_id=kwargs.get('segment_id'),
                _include_warning_provenance=True,
            )
            source_policy = self.resolve_source_policy(str(raw.get('work_id') or ''))
            return self.apply_zotero_bounds(raw, source_policy)

        if tool == 'scripture_passage':
            self.enforce_project_policy('scripture passage', exact=True)
            raw = self.lib.scripture_passage(
                str(kwargs['reference']),
                book=kwargs.get('book'),
                work_id=kwargs.get('work_id'),
                limit=self._strict_int_kwarg(kwargs, 'limit', 100, minimum=1),
                source_kind=kwargs.get('source_kind'),
                text_type=kwargs.get('text_type'),
                resolution_kind=kwargs.get('resolution_kind'),
            )
            return self.apply_scripture_passage_bounds(raw)

        if tool == 'usage_list':
            self.enforce_project_policy('usage')
            pid = str(self.project['id']) if self.project is not None else None
            raw = self.lib.usage(self._strict_int_kwarg(kwargs, 'limit', 50, minimum=1), project_id=pid)
            return self.apply_usage_list_bounds(raw)

        if tool == 'work_record':
            if self.project is None:
                raise ValueError('Provide project_id or bind a project to dispatch this tool.')
            self.enforce_project_policy('work-record')
            raw = self.lib.project_work_record(str(self.project['id']))
            return self.apply_work_record_bounds(raw)

        if tool == 'book':
            self.enforce_project_policy('book')
            raw = self.lib.book(
                str(kwargs['work_id']),
                self._strict_int_kwarg(kwargs, 'section_offset', 0, minimum=0),
                self._strict_int_kwarg(kwargs, 'section_limit', 200, minimum=1),
            )
            return self.apply_book_structure_bounds(raw)

        if tool == 'books':
            self.enforce_project_policy('books')
            raw_books = self.lib.books(
                str(kwargs.get('query', '')),
                limit=self._strict_int_kwarg(kwargs, 'limit', 50, minimum=1),
                offset=self._strict_int_kwarg(kwargs, 'offset', 0, minimum=0),
            )
            return [self.apply_book_structure_bounds(b) for b in raw_books]

        if tool == 'status':
            self.enforce_project_policy('status')
            return self.apply_status_bounds(self.lib.status())

        if tool == 'quotation_check':
            from .quotation_check import check_quotations

            self.enforce_project_policy('quotation-check')
            pid = str(self.project['id']) if self.project is not None else None
            raw = check_quotations(
                self.lib,
                raw_bytes=kwargs.get('raw_bytes'),
                text=kwargs.get('text'),
                fmt=kwargs.get('fmt'),
                filename=str(kwargs.get('filename', 'draft.md')),
                project_id=pid,
            )
            return self.apply_quotation_check_bounds(raw)

        raise ValueError(f'Unsupported checkpoint tool {tool!r}.')
