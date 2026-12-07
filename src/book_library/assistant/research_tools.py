"""Library research tool definitions, pointer-mode execution, work-record logging, and step-cap loop.

Exposes the library research, suggested-selection, citation-drafting, and project-context
tools to the in-app AI assistant across OpenAI, Anthropic Claude, and Google Gemini behind
one shared provider interface:
- ``search_library`` (wholly local exact search by default; semantic only when ADR 0007
  authorized and not forbidden by Project or Course AI policy)
- ``read_passage`` (passage or reading-unit read by ``passage_id``, ``unit_id``, or
  opaque Passage pointer ``handle``)
- ``get_book_contents`` (book outline lookup by ``work_id`` or opaque ``handle``)
- ``lookup_scripture_passage`` (Scripture passage index preserving explicit vs. inferred
  reference provenance)
- ``suggest_selection`` (queues a confirmation card for the author to preview locally and
  confirm or dismiss; never creates a Selection directly)
- ``draft_citation`` (drafts Chicago 18 notes via the existing citation drafter, respecting
  ``forbid_citation_drafting``, carrying verification warnings, and never including personal
  Bookshare reader links)
- ``list_project_selections`` (Project chats only; pointer-only with zero wording for Local
  only sources or ``require_local_only``)
- ``list_project_work_notes`` (Project chats only; confirmed Work notes only, checked
  through local outgoing-text checks before leaving this computer)

Invariants (ADRs 0007, 0017, 0018, 0019, 0021):
- Every tool executes exclusively through ``AgentCheckpoint`` in explicit
  ``dispatch_mode='in_app_pointer'`` so **Local only** sources emit zero wording (only
  Passage pointers) and **External AI allowed** sources stay within in-app size limits.
- Code-enforced tool rules (``forbid_all_ai``, ``forbid_search``, ``forbid_semantic_search``,
  ``forbid_reading``, ``forbid_contents``, ``forbid_citation_drafting``, ``require_local_only``)
  are hard-enforced and recorded as ``agent_policy_refusal`` entries in project work records
  (when enabled).
- Successful tool calls in recorded project chats append attributed work-record entries
  (``agent_search``, ``agent_read``, ``agent_citation``, ``selection_suggested``) without
  storing restricted source wording.
- Every question enforces ``ToolStepCap`` and returns a resumable ``ask_to_continue``
  pause when the step limit is reached; each provider round reserves conservatively and
  settles honestly against ``AssistantBudget``.
"""
from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
import copy
import dataclasses
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import re
import secrets
import threading
from typing import Any, Literal

from ..agent_checkpoint import (
    AgentCheckpoint,
    PolicyRefusalError,
    PolicyStateError,
    _policy_source_phrase,
    resolve_in_app_checkpoint,
)
from ..ai_policy import (
    PolicyConfigurationError,
    RESTRICTION_DESCRIPTIONS,
)
from ..budget import PaidRequestsDisabledError, require_paid_requests_allowed
from ..passage_pointers import (
    POINTER_HANDLE_RE,
    lookup_pointer_target,
    resolve_passage_pointer,
    resolve_passage_pointers_batch,
    validate_pointer_handle,
)
from ..storage import now, stable
from ..work_record.models import (
    MAX_DETAILS_BYTES,
    MAX_SUMMARY,
    Actor,
    is_strict_int,
    validate_details,
)
from .budget import (
    AssistantBudget,
    AssistantBudgetExceededError,
    AssistantBudgetReservation,
    AssistantBudgetSettlement,
    ResolvedRequestPricing,
    _is_confirmed_non_billed_provider_error,
    resolve_request_pricing,
    validate_sendable_completion_request,
)
from .catalog import get_provider_info
from .provider import (
    AssistantDisabledError,
    ChatMessage,
    ChatRequestCancelledError,
    CompletionRequest,
    CompletionResponse,
    ProviderAdapter,
    ProviderContinuationItem,
    ProviderError,
    ProviderResponseError,
    TokenUsage,
    ToolCall,
    ToolDefinition,
)
from .settings import active_model_selection, read_assistant_config
from .step_cap import MAX_TOTAL_STEPS_PER_QUESTION, StepCapDecision, ToolStepCap

RESEARCH_TOOL_PRODUCER = 'in_app_assistant'
RESEARCH_TOOL_SURFACE = 'in_app_assistant_chat'
MAX_RECORDED_POINTERS_PER_ENTRY = 40
MAX_RECORDED_POINTERS_PER_TURN = 60
MAX_COLLECTED_POINTERS_IN_LOOP = 600
MAX_RECORDED_TOOL_CALLS_PER_TURN = 100
MAX_LOGGED_PASSAGE_IDS = 100

_HANDLE_IN_TEXT_RE = re.compile(r'\bpp_[0-9a-f]{24}\b')
_PLACEHOLDER_NUM_RE = re.compile(r'\[Quotation (\d+), kept on this computer\]')
_BOOKSHARE_URL_IN_TEXT_RE = re.compile(r'https?://[^\s<>"\')]*bookshare\.org[^\s<>"\')]*', re.IGNORECASE)

TOOL_SEARCH_LIBRARY = 'search_library'
TOOL_READ_PASSAGE = 'read_passage'
TOOL_GET_BOOK_CONTENTS = 'get_book_contents'
TOOL_LOOKUP_SCRIPTURE_PASSAGE = 'lookup_scripture_passage'
TOOL_SUGGEST_SELECTION = 'suggest_selection'
TOOL_DRAFT_CITATION = 'draft_citation'
TOOL_LIST_PROJECT_SELECTIONS = 'list_project_selections'
TOOL_LIST_PROJECT_WORK_NOTES = 'list_project_work_notes'

MAX_SUGGESTED_SELECTIONS_PER_TURN = 20
MAX_CITATION_DRAFTS_PER_TURN = 20
_SUGGESTION_ID_RE = re.compile(r'^sugs_[0-9a-f]{20}$')

RESEARCH_TOOL_NAMES: frozenset[str] = frozenset({
    TOOL_SEARCH_LIBRARY,
    TOOL_READ_PASSAGE,
    TOOL_GET_BOOK_CONTENTS,
    TOOL_LOOKUP_SCRIPTURE_PASSAGE,
    TOOL_SUGGEST_SELECTION,
    TOOL_DRAFT_CITATION,
})

PROJECT_CONTEXT_TOOL_NAMES: frozenset[str] = frozenset({
    TOOL_LIST_PROJECT_SELECTIONS,
    TOOL_LIST_PROJECT_WORK_NOTES,
})

ALL_CHAT_TOOL_NAMES: frozenset[str] = RESEARCH_TOOL_NAMES | PROJECT_CONTEXT_TOOL_NAMES

LIBRARY_RESEARCH_TOOL_DEFINITIONS: tuple[ToolDefinition, ...] = (
    ToolDefinition(
        name=TOOL_SEARCH_LIBRARY,
        description=(
            'Search the author’s local research library. Defaults to wholly local exact-text search '
            '(mode="exact"). Use mode="semantic" only when conceptual search is helpful and enabled '
            'and allowed by policy. Returns direct matches ("Direct match") separately from possible '
            'connections ("Possible connection"). Local only sources arrive strictly as Passage '
            'pointers with zero source wording.'
        ),
        parameters={
            'type': 'object',
            'properties': {
                'query': {
                    'type': 'string',
                    'description': 'Search words or phrase (1 to 1500 characters).',
                },
                'mode': {
                    'type': 'string',
                    'enum': ['exact', 'semantic'],
                    'description': 'Search mode: "exact" (default, wholly local) or "semantic" (requires authorization and policy permission).',
                },
                'limit': {
                    'type': 'integer',
                    'description': 'Maximum direct matches to return (1 to 20; default 8).',
                    'minimum': 1,
                    'maximum': 20,
                },
                'connections': {
                    'type': 'integer',
                    'description': 'Maximum possible connections to return (0 to 10; default 4).',
                    'minimum': 0,
                    'maximum': 10,
                },
                'focus': {
                    'type': 'string',
                    'description': 'Optional research focus ID or name.',
                },
                'book': {
                    'type': 'string',
                    'description': 'Optional book title or work_id filter.',
                },
                'author': {
                    'type': 'string',
                    'description': 'Optional author name filter.',
                },
                'subject': {
                    'type': 'string',
                    'description': 'Optional subject filter.',
                },
                'scripture': {
                    'type': 'string',
                    'description': 'Optional Scripture reference filter (for example, "Jeremiah 31").',
                },
                'text_type': {
                    'type': 'string',
                    'description': 'Optional text type filter (for example, "commentary", "primary_source", "scripture").',
                },
            },
            'required': ['query'],
            'additionalProperties': False,
        },
    ),
    ToolDefinition(
        name=TOOL_READ_PASSAGE,
        description=(
            'Read a passage or reading unit from the author’s library by passage_id, unit_id, or '
            'opaque Passage pointer handle (pp_...). External AI allowed sources return bounded '
            'source text within in-app size limits. Local only sources return only a Passage pointer '
            'with zero wording so the author can open and read the passage locally.'
        ),
        parameters={
            'type': 'object',
            'properties': {
                'passage_id': {
                    'type': 'string',
                    'description': 'Indexed passage identifier from search_library or lookup_scripture_passage.',
                },
                'unit_id': {
                    'type': 'string',
                    'description': 'Reading unit identifier from get_book_contents or search results.',
                },
                'handle': {
                    'type': 'string',
                    'description': 'Opaque Passage pointer handle (pp_<24hex>) from an earlier tool result.',
                },
                'offset': {
                    'type': 'integer',
                    'description': 'Character continuation offset for passage_id reads (default 0).',
                    'minimum': 0,
                },
                'cursor': {
                    'type': 'integer',
                    'description': 'Character continuation cursor for unit_id reads (default 0).',
                    'minimum': 0,
                },
                'context': {
                    'type': 'integer',
                    'description': 'Number of surrounding passages on each side for External AI allowed reads (0 to 10; default 2).',
                    'minimum': 0,
                    'maximum': 10,
                },
                'max_chars': {
                    'type': 'integer',
                    'description': 'Optional character cap for External AI allowed text (1 to 12000).',
                    'minimum': 1,
                    'maximum': 12000,
                },
            },
            'additionalProperties': False,
        },
    ),
    ToolDefinition(
        name=TOOL_GET_BOOK_CONTENTS,
        description=(
            'Look up the structural table of contents (outline nodes) for a book by work_id or '
            'opaque Passage pointer handle (pp_...). For Local only books, headings that quote '
            'source body wording are withheld and each node returns an opaque Passage pointer handle.'
        ),
        parameters={
            'type': 'object',
            'properties': {
                'work_id': {
                    'type': 'string',
                    'description': 'Library book work_id from search_library or lookup_scripture_passage.',
                },
                'handle': {
                    'type': 'string',
                    'description': 'Opaque Passage pointer handle (pp_<24hex>) referencing a work or passage.',
                },
                'offset': {
                    'type': 'integer',
                    'description': 'Outline node offset for pagination (default 0).',
                    'minimum': 0,
                },
                'limit': {
                    'type': 'integer',
                    'description': 'Maximum outline nodes to return (1 to 100; default 50).',
                    'minimum': 1,
                    'maximum': 100,
                },
            },
            'additionalProperties': False,
        },
    ),
    ToolDefinition(
        name=TOOL_LOOKUP_SCRIPTURE_PASSAGE,
        description=(
            'Consult the library’s Scripture index for books and passages referencing a biblical text '
            '(for example, "Jeremiah 31:31-34" or "Romans 8:1-4"). Preserves the distinction between '
            'explicit Scripture references and contextually inferred references, and returns Passage '
            'pointers with zero source wording for Local only sources.'
        ),
        parameters={
            'type': 'object',
            'properties': {
                'reference': {
                    'type': 'string',
                    'description': 'Biblical Scripture reference (for example, "Jeremiah 31:31-34" or "Rom 8").',
                },
                'book': {
                    'type': 'string',
                    'description': 'Optional library book title or slug filter.',
                },
                'work_id': {
                    'type': 'string',
                    'description': 'Optional specific work_id filter.',
                },
                'text_type': {
                    'type': 'string',
                    'description': 'Optional text type filter (for example, "commentary", "scripture").',
                },
                'resolution_kind': {
                    'type': 'string',
                    'enum': ['all', 'explicit', 'inferred'],
                    'description': 'Filter by explicit references, contextually inferred references, or all (default "all").',
                },
                'limit': {
                    'type': 'integer',
                    'description': 'Maximum Scripture matches to return (1 to 50; default 20).',
                    'minimum': 1,
                    'maximum': 50,
                },
            },
            'required': ['reference'],
            'additionalProperties': False,
        },
    ),
    ToolDefinition(
        name=TOOL_SUGGEST_SELECTION,
        description=(
            'Propose a library passage or reading unit for the author to save as a Selection. '
            'Never creates a selection directly: queues a confirmation card so the author can '
            'preview the exact wording locally (even for Local only sources) and confirm or '
            'dismiss with one action. Confirmed selections are recorded as the author’s with '
            'provenance “suggested by the assistant, accepted by the author”.'
        ),
        parameters={
            'type': 'object',
            'properties': {
                'handle': {
                    'type': 'string',
                    'description': 'Opaque Passage pointer handle (pp_<24hex>) from an earlier tool result.',
                },
                'passage_id': {
                    'type': 'string',
                    'description': 'Indexed passage identifier from search_library or lookup_scripture_passage.',
                },
                'unit_id': {
                    'type': 'string',
                    'description': 'Reading unit identifier from get_book_contents or read_passage.',
                },
                'block_ids': {
                    'type': 'array',
                    'items': {'type': 'string'},
                    'description': 'Optional contiguous subset of block identifiers within the reading unit.',
                },
                'reason': {
                    'type': 'string',
                    'description': 'Brief plain-language explanation of why this passage is worth selecting (max 600 chars).',
                },
            },
            'additionalProperties': False,
        },
    ),
    ToolDefinition(
        name=TOOL_DRAFT_CITATION,
        description=(
            'Draft a Chicago 18 notes-and-bibliography citation using the Reading Room’s citation '
            'drafter, carrying all verification warnings and missing/review fields. Respects '
            'forbid_citation_drafting in project chats, keeps Local only sources wording-free, '
            'and never includes personal Bookshare reader links.'
        ),
        parameters={
            'type': 'object',
            'properties': {
                'handle': {
                    'type': 'string',
                    'description': 'Opaque Passage pointer handle (pp_<24hex>) referencing a passage, reading unit, selection, or section.',
                },
                'passage_id': {
                    'type': 'string',
                    'description': 'Indexed passage identifier to cite.',
                },
                'unit_id': {
                    'type': 'string',
                    'description': 'Reading unit identifier to cite.',
                },
                'selection_id': {
                    'type': 'string',
                    'description': 'Saved Selection identifier to cite.',
                },
                'locator': {
                    'type': 'string',
                    'description': 'Optional candidate locator note (treated as unverified unless verified in library metadata).',
                },
                'segment_id': {
                    'type': 'string',
                    'description': 'Optional component segment identifier for multi-component passages.',
                },
            },
            'additionalProperties': False,
        },
    ),
)

PROJECT_CONTEXT_TOOL_DEFINITIONS: tuple[ToolDefinition, ...] = (
    ToolDefinition(
        name=TOOL_LIST_PROJECT_SELECTIONS,
        description=(
            'List the current project’s saved Selections and their quotation receipts. '
            'Selections from Local only sources (or when project policy requires local-only '
            'handling) return strictly as Passage pointers with zero source wording; selections '
            'from External AI allowed sources return bounded quotation text.'
        ),
        parameters={
            'type': 'object',
            'properties': {
                'limit': {
                    'type': 'integer',
                    'description': 'Maximum saved selections to return (1 to 50; default 20).',
                    'minimum': 1,
                    'maximum': 50,
                },
                'selection_id': {
                    'type': 'string',
                    'description': 'Optional specific selection_id linked to this project.',
                },
            },
            'additionalProperties': False,
        },
    ),
    ToolDefinition(
        name=TOOL_LIST_PROJECT_WORK_NOTES,
        description=(
            'List the current project’s author-confirmed Work notes. Never returns pending '
            'agent-dictated notes or dismissed notes. Every note passes through the local '
            'outgoing-text check so matched Local only quotations are withheld as placeholders '
            'before leaving this computer.'
        ),
        parameters={
            'type': 'object',
            'properties': {
                'limit': {
                    'type': 'integer',
                    'description': 'Maximum confirmed Work notes to return (1 to 50; default 20).',
                    'minimum': 1,
                    'maximum': 50,
                },
                'category': {
                    'type': 'string',
                    'enum': ['reading', 'drafting', 'research', 'discussion'],
                    'description': 'Optional Work note category filter.',
                },
            },
            'additionalProperties': False,
        },
    ),
)

PROJECT_CHAT_TOOL_DEFINITIONS: tuple[ToolDefinition, ...] = (
    *LIBRARY_RESEARCH_TOOL_DEFINITIONS,
    *PROJECT_CONTEXT_TOOL_DEFINITIONS,
)


def _clip_line(value: Any, max_len: int = 240) -> str:
    if value is None:
        return ''
    text = ' '.join(str(value).split()).strip()
    if len(text) <= max_len:
        return text
    return text[: max(1, max_len - 1)].rstrip() + '…'


def _clean_text_arg(
    args: Mapping[str, Any],
    key: str,
    *,
    required: bool = False,
    max_len: int = 500,
) -> str | None:
    raw = args.get(key)
    if raw is None:
        if required:
            raise ValueError(f'{key} is required.')
        return None
    if not isinstance(raw, str):
        raise ValueError(f'{key} must be a string.')
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise ValueError(f'{key} cannot contain control characters.')
    try:
        raw.encode('utf-8')
    except UnicodeEncodeError as exc:
        raise ValueError(f'{key} contains invalid Unicode.') from exc
    cleaned = raw.strip()
    if not cleaned:
        if required:
            raise ValueError(f'{key} must not be empty.')
        return None
    if len(cleaned) > max_len:
        raise ValueError(f'{key} must be at most {max_len} characters.')
    return cleaned


def _clean_int_arg(
    args: Mapping[str, Any],
    key: str,
    *,
    default: int | None,
    minimum: int,
    maximum: int,
) -> int | None:
    raw = args.get(key)
    if raw is None:
        return default
    if not is_strict_int(raw):
        raise ValueError(f'{key} must be an integer between {minimum} and {maximum}.')
    if raw < minimum or raw > maximum:
        raise ValueError(f'{key} must be between {minimum} and {maximum}.')
    return int(raw)


def _round_ledger_request_id(base_request_id: str, round_index: int) -> str:
    """Derive a deterministic <=160-char budget ledger request_id for provider round ``round_index``."""
    if round_index <= 0:
        return base_request_id
    suffix = f':s{round_index + 1}'
    if len(base_request_id) + len(suffix) <= 160:
        return f'{base_request_id}{suffix}'
    digest = hashlib.sha256(f'{base_request_id}:{round_index + 1}'.encode('utf-8')).hexdigest()[:32]
    return f'chat_step_{digest}{suffix}'


def _merge_usage(left: TokenUsage, right: TokenUsage | None) -> TokenUsage:
    if right is None:
        return left
    return TokenUsage(
        input_tokens=left.input_tokens + right.input_tokens,
        output_tokens=left.output_tokens + right.output_tokens,
        total_tokens=left.total_tokens + right.total_tokens,
        cached_input_tokens=left.cached_input_tokens + right.cached_input_tokens,
        cache_creation_input_tokens=left.cache_creation_input_tokens + right.cache_creation_input_tokens,
        reasoning_tokens=left.reasoning_tokens + right.reasoning_tokens,
        complete=bool(left.complete and right.complete),
    )


def _combine_cost_basis(bases: Sequence[str]) -> str | None:
    non_empty = [b for b in bases if isinstance(b, str) and b.strip()]
    if not non_empty:
        return None
    for uncertain in (
        'uncertain_timeout',
        'uncertain_network',
        'uncertain_response',
        'uncertain_incomplete_usage',
        'uncertain_error',
    ):
        if uncertain in non_empty:
            return uncertain
    if 'estimated_hold' in non_empty:
        return 'estimated_hold'
    if 'actual' in non_empty:
        return 'actual'
    return non_empty[-1]


def _extract_work_title_safely(lib: Any, work_id: str | None) -> str:
    if not work_id or not isinstance(work_id, str):
        return ''
    try:
        cat = lib._catalog()
        works = cat.get('works') if isinstance(cat, Mapping) else None
        if isinstance(works, Mapping):
            w = works.get(work_id)
            if isinstance(w, Mapping) and isinstance(w.get('title'), str) and w['title'].strip():
                return _clip_line(w['title'], 80)
    except Exception:
        return ''
    return ''


def tool_step_status_line(
    lib: Any,
    tool_name: str,
    arguments: Mapping[str, Any],
    *,
    checkpoint: AgentCheckpoint | None = None,
) -> str:
    """Return a calm, plain-language status line for one tool step (never leaks restricted wording)."""
    args = arguments if isinstance(arguments, Mapping) else {}
    if tool_name == TOOL_SEARCH_LIBRARY:
        query = _clip_line(args.get('query'), 80)
        mode = str(args.get('mode') or 'exact').strip().lower()
        if query:
            if mode == 'semantic':
                return f'Searching your library semantically for “{query}”…'
            return f'Searching your library for “{query}”…'
        return 'Searching your library…'
    if tool_name == TOOL_LOOKUP_SCRIPTURE_PASSAGE:
        ref = _clip_line(args.get('reference'), 80)
        if ref:
            return f'Checking Scripture index for “{ref}”…'
        return 'Checking Scripture index…'
    if tool_name == TOOL_GET_BOOK_CONTENTS:
        wid = args.get('work_id') if isinstance(args.get('work_id'), str) else None
        if not wid and isinstance(args.get('handle'), str) and POINTER_HANDLE_RE.fullmatch(args['handle'].strip()):
            try:
                target = lookup_pointer_target(
                    lib,
                    args['handle'].strip(),
                    registry=checkpoint.pointer_registry() if checkpoint is not None else None,
                )
                if isinstance(target, Mapping) and isinstance(target.get('work_id'), str):
                    wid = target['work_id']
            except Exception:
                wid = None
        title = _extract_work_title_safely(lib, wid)
        if title:
            return f'Looking up contents of “{title}”…'
        return 'Looking up book contents…'
    if tool_name == TOOL_READ_PASSAGE:
        wid: str | None = None
        if isinstance(args.get('handle'), str) and POINTER_HANDLE_RE.fullmatch(args['handle'].strip()):
            try:
                target = lookup_pointer_target(
                    lib,
                    args['handle'].strip(),
                    registry=checkpoint.pointer_registry() if checkpoint is not None else None,
                )
                if isinstance(target, Mapping) and isinstance(target.get('work_id'), str):
                    wid = target['work_id']
            except Exception:
                wid = None
        title = _extract_work_title_safely(lib, wid)
        if title:
            return f'Reading passage in “{title}”…'
        return 'Reading passage from your library…'
    if tool_name == TOOL_SUGGEST_SELECTION:
        wid = None
        if isinstance(args.get('handle'), str) and POINTER_HANDLE_RE.fullmatch(args['handle'].strip()):
            try:
                target = lookup_pointer_target(
                    lib,
                    args['handle'].strip(),
                    registry=checkpoint.pointer_registry() if checkpoint is not None else None,
                )
                if isinstance(target, Mapping) and isinstance(target.get('work_id'), str):
                    wid = target['work_id']
            except Exception:
                wid = None
        title = _extract_work_title_safely(lib, wid)
        if title:
            return f'Preparing suggested selection in “{title}”…'
        return 'Preparing suggested selection…'
    if tool_name == TOOL_DRAFT_CITATION:
        wid = None
        if isinstance(args.get('handle'), str) and POINTER_HANDLE_RE.fullmatch(args['handle'].strip()):
            try:
                target = lookup_pointer_target(
                    lib,
                    args['handle'].strip(),
                    registry=checkpoint.pointer_registry() if checkpoint is not None else None,
                )
                if isinstance(target, Mapping) and isinstance(target.get('work_id'), str):
                    wid = target['work_id']
            except Exception:
                wid = None
        title = _extract_work_title_safely(lib, wid)
        if title:
            return f'Drafting Chicago 18 citation for “{title}”…'
        return 'Drafting Chicago 18 citation…'
    if tool_name == TOOL_LIST_PROJECT_SELECTIONS:
        return 'Checking this project’s saved selections…'
    if tool_name == TOOL_LIST_PROJECT_WORK_NOTES:
        return 'Checking this project’s confirmed work notes…'
    return f'Running library tool “{_clip_line(tool_name, 48)}”…'


def _compact_locator(raw_loc: Any) -> dict[str, Any]:
    if not isinstance(raw_loc, Mapping):
        return {
            'rung': 'unavailable',
            'display': 'Locator unavailable',
            'value': '',
            'origin': 'unavailable',
            'origin_label': 'Unavailable',
            'verified': False,
        }
    return {
        'rung': _clip_line(raw_loc.get('rung') or 'unavailable', 40),
        'display': _clip_line(raw_loc.get('display') or raw_loc.get('value') or 'Locator unavailable', 160),
        'value': _clip_line(raw_loc.get('value') or '', 120),
        'origin': _clip_line(raw_loc.get('origin') or 'unavailable', 60),
        'origin_label': _clip_line(raw_loc.get('origin_label') or 'Unavailable', 80),
        'verified': bool(raw_loc.get('verified', False)),
    }


def format_step_cap_decision(decision: StepCapDecision | Mapping[str, Any]) -> dict[str, Any]:
    """Serialize a ``StepCapDecision`` to the canonical HTTP/OpenAPI wire schema."""
    raw = decision.to_dict() if isinstance(decision, StepCapDecision) else dict(decision)
    steps_taken = int(raw.get('steps_taken') or 0)
    step_limit = int(raw.get('step_limit') or 1)
    active_ceiling = int(raw.get('active_ceiling') or step_limit)
    hard_limit = int(raw.get('hard_limit') or raw.get('max_total_steps') or MAX_TOTAL_STEPS_PER_QUESTION)
    can_continue = bool(raw.get('can_continue', steps_taken < hard_limit))
    ask = bool(raw.get('ask_to_continue', raw.get('status') == 'ask_to_continue'))
    return {
        'allowed': bool(raw.get('allowed', not ask)),
        'ask_to_continue': ask,
        'can_continue': can_continue,
        'hard_limit_reached': bool(
            raw.get('hard_limit_reached', steps_taken >= hard_limit or not can_continue)
        ),
        'next_step_number': int(raw.get('next_step_number') or (steps_taken + 1)),
        'steps_taken': steps_taken,
        'step_limit': step_limit,
        'active_ceiling': active_ceiling,
        'continuations_granted': int(
            raw.get('continuations_granted', raw.get('continuation_round') or 0)
        ),
        'max_total_steps': hard_limit,
        'remaining_in_window': int(
            raw.get(
                'remaining_in_window',
                raw.get('remaining_steps', max(0, active_ceiling - steps_taken)),
            )
        ),
        'remaining_total': int(raw.get('remaining_total', max(0, hard_limit - steps_taken))),
        'prompt_message': str(raw.get('prompt_message') or ''),
    }


def _compact_pointer_record(
    raw_pointer: Mapping[str, Any],
    *,
    work_id: str | None = None,
    match_kind: str | None = None,
    glossary_label: str | None = None,
    resolution_kind: str | None = None,
    normalized_ref: str | None = None,
    inferred_from_ref: str | None = None,
    tool_name: str | None = None,
) -> dict[str, Any] | None:
    """Build a strictly wording-free Passage pointer summary safe for SQLite and work records."""
    raw_handle = raw_pointer.get('handle')
    if not isinstance(raw_handle, str) or POINTER_HANDLE_RE.fullmatch(raw_handle) is None:
        return None
    source = raw_pointer.get('source') if isinstance(raw_pointer.get('source'), Mapping) else {}
    resolved_wid = _clip_line(work_id or source.get('work_id') or '', 160)
    loc = _compact_locator(raw_pointer.get('locator'))
    pointer_only = bool(raw_pointer.get('pointer_only', True))
    src_perm = str(raw_pointer.get('source_permission') or ('local_only' if pointer_only else 'external_allowed'))
    if src_perm not in ('local_only', 'external_allowed'):
        src_perm = 'local_only'
    record: dict[str, Any] = {
        'handle': raw_handle,
        'scope': _clip_line(raw_pointer.get('scope') or 'passage', 32),
        'work_id': resolved_wid,
        'source_title': _clip_line(source.get('title') or '', 200),
        'source_creator': _clip_line(source.get('creator') or '', 160),
        'heading': _clip_line(raw_pointer.get('heading') or '', 160),
        'heading_withheld': bool(raw_pointer.get('heading_withheld', False)),
        'locator': loc,
        'source_permission': src_perm,
        'pointer_only': pointer_only,
        'match_kind': _clip_line(match_kind or '', 40) or None,
        'glossary_label': _clip_line(glossary_label or '', 80) or None,
        'tool_name': _clip_line(tool_name or '', 64) or None,
        'referenced_in_reply': False,
    }
    if resolution_kind in ('explicit', 'inferred'):
        record['resolution_kind'] = resolution_kind
    if normalized_ref:
        record['normalized_ref'] = _clip_line(normalized_ref, 120)
    if inferred_from_ref:
        record['inferred_from_ref'] = _clip_line(inferred_from_ref, 120)
    return record


def _work_record_pointer_summary(pointer: Mapping[str, Any]) -> dict[str, Any]:
    """Flatten a wording-free pointer record for compact work-record storage (depth <= 3)."""
    loc = pointer.get('locator') if isinstance(pointer.get('locator'), Mapping) else {}
    item: dict[str, Any] = {
        'handle': str(pointer['handle']),
        'scope': str(pointer.get('scope') or 'passage'),
        'work_id': str(pointer.get('work_id') or ''),
        'source_title': _clip_line(pointer.get('source_title') or '', 160),
        'source_creator': _clip_line(pointer.get('source_creator') or '', 120),
        'heading': _clip_line(pointer.get('heading') or '', 140),
        'heading_withheld': bool(pointer.get('heading_withheld', False)),
        'locator_display': _clip_line(loc.get('display') or '', 120),
        'locator_rung': _clip_line(loc.get('rung') or 'unavailable', 32),
        'source_permission': str(pointer.get('source_permission') or 'local_only'),
        'pointer_only': bool(pointer.get('pointer_only', True)),
    }
    if pointer.get('match_kind'):
        item['match_kind'] = str(pointer['match_kind'])
    if pointer.get('resolution_kind') in ('explicit', 'inferred'):
        item['resolution_kind'] = str(pointer['resolution_kind'])
    if pointer.get('normalized_ref'):
        item['normalized_ref'] = _clip_line(pointer['normalized_ref'], 100)
    return item


def _extract_pointers_from_tool_result(
    tool_name: str,
    payload: Mapping[str, Any],
) -> list[dict[str, Any]]:
    pointers: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _add(item: dict[str, Any] | None) -> None:
        if item is None:
            return
        h = item['handle']
        if h in seen:
            return
        seen.add(h)
        pointers.append(item)

    if tool_name == TOOL_SEARCH_LIBRARY:
        for key, kind, label in (
            ('direct', 'direct', 'Direct match'),
            ('connections', 'connection', 'Possible connection'),
        ):
            for hit in payload.get(key) or []:
                if not isinstance(hit, Mapping):
                    continue
                raw_ptr = hit.get('passage_pointer')
                if isinstance(raw_ptr, Mapping):
                    _add(
                        _compact_pointer_record(
                            raw_ptr,
                            work_id=str(hit.get('work_id') or ''),
                            match_kind=kind,
                            glossary_label=label,
                            tool_name=tool_name,
                        )
                    )
    elif tool_name == TOOL_READ_PASSAGE:
        raw_ptr = payload.get('passage_pointer')
        wid = (
            str((payload.get('passage') or {}).get('work_id') or '')
            if isinstance(payload.get('passage'), Mapping)
            else ''
        ) or (
            str((payload.get('unit') or {}).get('work_id') or '')
            if isinstance(payload.get('unit'), Mapping)
            else ''
        ) or (
            str((payload.get('work') or {}).get('id') or '')
            if isinstance(payload.get('work'), Mapping)
            else ''
        )
        if isinstance(raw_ptr, Mapping):
            _add(
                _compact_pointer_record(
                    raw_ptr,
                    work_id=wid,
                    match_kind='reading',
                    glossary_label='Passage read',
                    tool_name=tool_name,
                )
            )
    elif tool_name == TOOL_GET_BOOK_CONTENTS:
        wid = (
            str((payload.get('work') or {}).get('id') or '')
            if isinstance(payload.get('work'), Mapping)
            else ''
        )
        raw_ptr = payload.get('passage_pointer')
        if isinstance(raw_ptr, Mapping):
            _add(
                _compact_pointer_record(
                    raw_ptr,
                    work_id=wid,
                    match_kind='contents',
                    glossary_label='Book contents',
                    tool_name=tool_name,
                )
            )

        def _walk_nodes(nodes: Any) -> None:
            if not isinstance(nodes, list):
                return
            for node in nodes:
                if len(pointers) >= MAX_COLLECTED_POINTERS_IN_LOOP:
                    return
                if not isinstance(node, Mapping):
                    continue
                n_ptr = node.get('passage_pointer')
                if isinstance(n_ptr, Mapping):
                    _add(
                        _compact_pointer_record(
                            n_ptr,
                            work_id=wid,
                            match_kind='contents',
                            glossary_label='Book section',
                            tool_name=tool_name,
                        )
                    )
                _walk_nodes(node.get('children'))

        _walk_nodes(payload.get('nodes'))
    elif tool_name == TOOL_LOOKUP_SCRIPTURE_PASSAGE:
        for book_entry in payload.get('books') or []:
            if not isinstance(book_entry, Mapping):
                continue
            wid = str(book_entry.get('work_id') or '')
            for match in book_entry.get('matches') or []:
                if not isinstance(match, Mapping):
                    continue
                raw_ptr = match.get('passage_pointer')
                if not isinstance(raw_ptr, Mapping):
                    continue
                rk = str(match.get('resolution_kind') or 'explicit')
                is_inf = rk == 'inferred'
                _add(
                    _compact_pointer_record(
                        raw_ptr,
                        work_id=wid,
                        match_kind='scripture_inferred' if is_inf else 'scripture_explicit',
                        glossary_label=(
                            'Inferred Scripture reference'
                            if is_inf
                            else 'Explicit Scripture reference'
                        ),
                        resolution_kind='inferred' if is_inf else 'explicit',
                        normalized_ref=str(match.get('normalized_ref') or ''),
                        inferred_from_ref=str(match.get('inferred_from_ref') or '') if is_inf else None,
                        tool_name=tool_name,
                    )
                )
    elif tool_name == TOOL_SUGGEST_SELECTION:
        raw_ptr = payload.get('passage_pointer')
        wid = str(payload.get('work_id') or '')
        if isinstance(raw_ptr, Mapping):
            _add(
                _compact_pointer_record(
                    raw_ptr,
                    work_id=wid,
                    match_kind='suggested_selection',
                    glossary_label='Suggested selection',
                    tool_name=tool_name,
                )
            )
    elif tool_name == TOOL_DRAFT_CITATION:
        raw_ptr = payload.get('passage_pointer')
        si = payload.get('source_identity') if isinstance(payload.get('source_identity'), Mapping) else {}
        wid = str(si.get('work_id') or payload.get('work_id') or '')
        if isinstance(raw_ptr, Mapping):
            _add(
                _compact_pointer_record(
                    raw_ptr,
                    work_id=wid,
                    match_kind='citation_draft',
                    glossary_label='Citation draft',
                    tool_name=tool_name,
                )
            )
    elif tool_name == TOOL_LIST_PROJECT_SELECTIONS:
        for sel in payload.get('selections') or []:
            if not isinstance(sel, Mapping):
                continue
            raw_ptr = sel.get('passage_pointer')
            wid = str(sel.get('work_id') or '')
            if isinstance(raw_ptr, Mapping):
                _add(
                    _compact_pointer_record(
                        raw_ptr,
                        work_id=wid,
                        match_kind='project_selection',
                        glossary_label='Project selection',
                        tool_name=tool_name,
                    )
                )
    return pointers


def _strip_bookshare_urls_from_citation(
    payload: Mapping[str, Any],
    *,
    strip_local_links: bool = False,
) -> dict[str, Any]:
    """Return a deep copy of a citation payload with zero personal Bookshare URLs."""
    from ..intake_registration import is_bookshare_url

    cleaned = copy.deepcopy(dict(payload))

    def _scrub_str(text: Any) -> tuple[str, bool]:
        if not isinstance(text, str):
            return '', False
        if not _BOOKSHARE_URL_IN_TEXT_RE.search(text):
            return text, False
        scrubbed = _BOOKSHARE_URL_IN_TEXT_RE.sub('', text)
        scrubbed = re.sub(r'[ \t]{2,}', ' ', scrubbed).strip()
        return scrubbed, True

    def _clean_container(obj: dict[str, Any]) -> None:
        stripped_any = False
        links = obj.get('links')
        if isinstance(links, dict):
            new_links: dict[str, Any] = {}
            for k, v in links.items():
                if strip_local_links and k in ('local_passage', 'local_citation', 'source_files'):
                    continue
                if isinstance(v, str):
                    if is_bookshare_url(v):
                        stripped_any = True
                        continue
                    new_links[k] = v
                elif isinstance(v, list):
                    kept = [item for item in v if not (isinstance(item, str) and is_bookshare_url(item))]
                    if len(kept) != len(v):
                        stripped_any = True
                    new_links[k] = kept
                else:
                    new_links[k] = v
            obj['links'] = new_links

        meta = obj.get('metadata')
        if isinstance(meta, dict):
            for mk in ('canonical_url', 'source_url', 'url', 'reader_url', 'bookshare_reader_url'):
                mv = meta.get(mk)
                if isinstance(mv, str) and is_bookshare_url(mv):
                    meta[mk] = ''
                    stripped_any = True

        for key in ('full_note', 'short_note', 'bibliography'):
            if isinstance(obj.get(key), str):
                new_val, changed = _scrub_str(obj[key])
                if changed:
                    obj[key] = new_val
                    stripped_any = True
        for fmt_key in ('html', 'markdown'):
            fmt_obj = obj.get(fmt_key)
            if isinstance(fmt_obj, dict):
                for key in ('full_note', 'short_note', 'bibliography'):
                    if isinstance(fmt_obj.get(key), str):
                        new_val, changed = _scrub_str(fmt_obj[key])
                        if changed:
                            fmt_obj[key] = new_val
                            stripped_any = True

        if stripped_any:
            warnings = list(obj.get('warnings') or [])
            notice = 'Personal Bookshare reader links are never included in citation drafts.'
            if notice not in warnings:
                warnings.append(notice)
            obj['warnings'] = warnings

        comps = obj.get('component_citations')
        if isinstance(comps, list):
            for comp in comps:
                if isinstance(comp, dict):
                    _clean_container(comp)

    _clean_container(cleaned)
    return cleaned


_CITATION_WORDING_KEYS: frozenset[str] = frozenset({
    'quotation',
    'excerpt',
    'segment_notes',
    'text',
    'content',
    'snippet',
    'blocks',
})


def _strip_source_wording_from_citation_tool_output(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Strip source-prose fields from ``draft_citation`` tool output so citation drafting
    cannot leak reading prose (for example under ``forbid_reading=True``)."""
    cleaned = copy.deepcopy(dict(payload))

    def _clean_obj(obj: dict[str, Any]) -> None:
        for key in list(obj.keys()):
            if key in _CITATION_WORDING_KEYS:
                obj.pop(key, None)

        prov = obj.get('provenance')
        if isinstance(prov, dict):
            for pval in prov.values():
                if isinstance(pval, dict):
                    pval.pop('evidence', None)

        loc = obj.get('locator')
        if isinstance(loc, dict):
            loc.pop('evidence', None)

        rcpt = obj.get('quotation_receipt')
        if isinstance(rcpt, dict):
            for rkey in ('quotation', 'excerpt', 'text', 'snippet'):
                rcpt.pop(rkey, None)
            rcpt_cite = rcpt.get('citation')
            if isinstance(rcpt_cite, dict):
                _clean_obj(rcpt_cite)

        comps = obj.get('component_citations')
        if isinstance(comps, list):
            for comp in comps:
                if isinstance(comp, dict):
                    _clean_obj(comp)

    _clean_obj(cleaned)
    return cleaned


def _local_citation_route_url(target_scope: str, target_id: str, segment_id: str | None = None) -> str:
    from urllib.parse import quote

    enc_id = quote(target_id, safe='')
    if target_scope == 'unit':
        base = f'/cite/unit/{enc_id}'
    elif target_scope == 'selection':
        base = f'/cite/selection/{enc_id}'
    else:
        base = f'/cite/{enc_id}'
    if segment_id:
        return f'{base}?segment={quote(segment_id, safe="")}'
    return base


def _extract_citation_draft_record(
    payload: Mapping[str, Any],
    *,
    target_scope: str,
    target_id: str,
    segment_id: str | None = None,
    supplied_locator: str | None = None,
) -> dict[str, Any]:
    """Build a compact, Bookshare-link-free Chicago 18 citation draft card for chat persistence/UI."""
    ptr = payload.get('passage_pointer') if isinstance(payload.get('passage_pointer'), Mapping) else {}
    ptr_src = ptr.get('source') if isinstance(ptr.get('source'), Mapping) else {}
    si = payload.get('source_identity') if isinstance(payload.get('source_identity'), Mapping) else {}
    meta = payload.get('metadata') if isinstance(payload.get('metadata'), Mapping) else {}
    loc = _compact_locator(payload.get('locator') or ptr.get('locator'))
    wire_locator = (
        {
            'kind': str(loc.get('rung') or ''),
            'value': str(loc.get('value') or ''),
            'display': str(loc.get('display') or ''),
        }
        if loc.get('rung') and loc.get('rung') != 'unavailable'
        else None
    )
    work_id = _clip_line(si.get('work_id') or ptr_src.get('work_id') or payload.get('work_id') or '', 160)
    work_title = _clip_line(
        ptr_src.get('title') or meta.get('title') or payload.get('work_title') or 'Untitled source',
        200,
    )
    handle = str(ptr.get('handle') or payload.get('handle') or '')
    if POINTER_HANDLE_RE.fullmatch(handle) is None:
        handle = ''

    components_out: list[dict[str, Any]] = []
    for comp in payload.get('component_citations') or []:
        if not isinstance(comp, Mapping):
            continue
        components_out.append({
            'citation_id': _clip_line(comp.get('citation_id') or '', 80),
            'segment_id': _clip_line(comp.get('segment_id') or '', 160) or None,
            'full_note': str(comp.get('full_note') or ''),
            'short_note': str(comp.get('short_note') or ''),
            'bibliography': str(comp.get('bibliography') or ''),
            'ready': bool(comp.get('ready', False)),
            'needs_review': bool(comp.get('needs_review', True)),
            'missing_fields': [
                _clip_line(f, 80) for f in (comp.get('missing_fields') or []) if isinstance(f, str) and f.strip()
            ][:20],
            'review_fields': [
                _clip_line(f, 80) for f in (comp.get('review_fields') or []) if isinstance(f, str) and f.strip()
            ][:20],
            'warnings': [
                _clip_line(w, 400) for w in (comp.get('warnings') or []) if isinstance(w, str) and w.strip()
            ][:20],
        })

    return {
        'citation_id': _clip_line(payload.get('citation_id') or stable('cdraft', target_scope, target_id), 80),
        'style': _clip_line(payload.get('style') or 'chicago-18-notes-bibliography', 64),
        'style_name': _clip_line(
            payload.get('style_name') or 'Chicago 18th edition (Notes and Bibliography)',
            120,
        ),
        'target_scope': target_scope,
        'target_id': target_id,
        'segment_id': segment_id,
        'work_id': work_id,
        'work_title': work_title,
        'pointer_handle': handle or None,
        'pointer_only': bool(payload.get('pointer_only', False)),
        'full_note': str(payload.get('full_note') or ''),
        'short_note': str(payload.get('short_note') or ''),
        'bibliography': str(payload.get('bibliography') or ''),
        'ready': bool(payload.get('ready', False)),
        'needs_review': bool(payload.get('needs_review', True)),
        'missing_fields': [
            _clip_line(f, 80) for f in (payload.get('missing_fields') or []) if isinstance(f, str) and f.strip()
        ][:30],
        'review_fields': [
            _clip_line(f, 80) for f in (payload.get('review_fields') or []) if isinstance(f, str) and f.strip()
        ][:30],
        'warnings': [
            _clip_line(w, 500) for w in (payload.get('warnings') or []) if isinstance(w, str) and w.strip()
        ][:30],
        'locator': wire_locator,
        'supplied_locator': _clip_line(supplied_locator, 160) if supplied_locator else None,
        'local_citation_url': _local_citation_route_url(target_scope, target_id, segment_id),
        'total_component_count': len(components_out),
        'components_truncated': len(components_out) > 12,
        'components': components_out[:12],
    }


def _next_placeholder_number_from_text(text: str) -> int:
    highest = 0
    if text:
        for m in _PLACEHOLDER_NUM_RE.finditer(text):
            try:
                num = int(m.group(1))
            except ValueError:
                continue
            if num > highest:
                highest = num
    return highest + 1


def _next_placeholder_number_from_messages(messages: Sequence[ChatMessage]) -> int:
    highest = 0
    for msg in messages:
        if not msg.content:
            continue
        candidate = _next_placeholder_number_from_text(msg.content) - 1
        if candidate > highest:
            highest = candidate
    return highest + 1


def _resolve_section_first_passage_or_unit(lib: Any, work_id: str, section_id: str) -> tuple[str | None, str | None]:
    """Resolve a section_id to its first indexed passage_id or reading unit_id."""
    from ..exact_index import resolve_work_db

    try:
        with lib._db() as db:
            target_db = resolve_work_db(db, work_id) if work_id else db
            if target_db is not None:
                prow = target_db.execute(
                    'SELECT id FROM passages WHERE section_id = ? ORDER BY first_ordinal LIMIT 1',
                    (section_id,),
                ).fetchone()
                if prow is not None and prow[0]:
                    return str(prow[0]), None
    except Exception:
        pass
    try:
        units = lib.reading_units(work_id) if work_id else []
        for u in units or []:
            if isinstance(u, Mapping) and (
                u.get('section_id') == section_id
                or section_id in (u.get('section_ids') or [])
            ):
                uid = u.get('id')
                if isinstance(uid, str) and uid.strip():
                    return None, uid.strip()
    except Exception:
        pass
    return None, None


def merge_pointer_records(
    existing: list[dict[str, Any]],
    incoming: Sequence[Mapping[str, Any]],
    *,
    limit: int = MAX_RECORDED_POINTERS_PER_TURN,
) -> list[dict[str, Any]]:
    """Merge wording-free Passage pointer records, preserving order and upgrading specificity."""
    by_handle: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for item in existing:
        if not isinstance(item, Mapping):
            continue
        h = item.get('handle')
        if isinstance(h, str) and POINTER_HANDLE_RE.fullmatch(h):
            by_handle[h] = dict(item)
            order.append(h)

    for raw in incoming:
        if not isinstance(raw, Mapping):
            continue
        h = raw.get('handle')
        if not isinstance(h, str) or POINTER_HANDLE_RE.fullmatch(h) is None:
            continue
        if h not in by_handle:
            if len(order) >= limit:
                continue
            by_handle[h] = dict(raw)
            order.append(h)
        else:
            cur = by_handle[h]
            # Preserve direct/scripture provenance over generic 'contents'/'reading' if already set.
            if not cur.get('match_kind') and raw.get('match_kind'):
                cur['match_kind'] = raw['match_kind']
                cur['glossary_label'] = raw.get('glossary_label')
            if not cur.get('resolution_kind') and raw.get('resolution_kind'):
                cur['resolution_kind'] = raw['resolution_kind']
            if not cur.get('normalized_ref') and raw.get('normalized_ref'):
                cur['normalized_ref'] = raw['normalized_ref']
            if raw.get('referenced_in_reply'):
                cur['referenced_in_reply'] = True

    return [by_handle[h] for h in order]


def mark_referenced_pointers(
    pointers: Sequence[Mapping[str, Any]],
    reply_text: str,
) -> list[dict[str, Any]]:
    """Mark pointers cited in ``reply_text`` and sort cited pointers first."""
    cited = set(_HANDLE_IN_TEXT_RE.findall(reply_text or ''))
    result: list[dict[str, Any]] = []
    for item in pointers:
        cloned = dict(item)
        h = str(cloned.get('handle') or '')
        if h in cited:
            cloned['referenced_in_reply'] = True
        result.append(cloned)
    result.sort(key=lambda item: (0 if item.get('referenced_in_reply') else 1))
    return result


def resolve_turn_passage_pointers(
    lib: Any,
    raw_pointers: Sequence[Mapping[str, Any]] | None,
    *,
    reply_text: str = '',
    resolved_cache: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Locally resolve stored wording-free Passage pointers to fresh reader/Bookshare handoff links.

    Never returns source body wording and never sends local URLs to external providers.
    Reply-cited handles are prioritized ahead of uncited handles before applying the per-turn cap.
    """
    items_by_handle: dict[str, dict[str, Any]] = {}
    stored_order: list[str] = []
    for raw in raw_pointers or []:
        if not isinstance(raw, Mapping):
            continue
        h = raw.get('handle')
        if not isinstance(h, str) or POINTER_HANDLE_RE.fullmatch(h) is None:
            continue
        if h not in items_by_handle:
            items_by_handle[h] = dict(raw)
            stored_order.append(h)

    cited_handles: list[str] = []
    cited_set: set[str] = set()
    for handle in _HANDLE_IN_TEXT_RE.findall(reply_text or ''):
        if POINTER_HANDLE_RE.fullmatch(handle) is None or handle in cited_set:
            continue
        cited_set.add(handle)
        cited_handles.append(handle)
        if handle not in items_by_handle:
            items_by_handle[handle] = {
                'handle': handle,
                'scope': 'passage',
                'work_id': '',
                'source_title': '',
                'source_creator': '',
                'heading': '',
                'heading_withheld': False,
                'locator': _compact_locator(None),
                'source_permission': 'local_only',
                'pointer_only': True,
                'match_kind': None,
                'glossary_label': None,
                'referenced_in_reply': True,
            }

    # Prioritize reply-cited handles before uncited stored handles so cited handles never get clipped by the cap.
    ordered_handles: list[str] = []
    seen_ordered: set[str] = set()
    for h in cited_handles:
        if h not in seen_ordered:
            seen_ordered.add(h)
            ordered_handles.append(h)
    for h in stored_order:
        if h not in seen_ordered:
            seen_ordered.add(h)
            ordered_handles.append(h)

    if not ordered_handles:
        return []

    cache = resolved_cache if resolved_cache is not None else {}
    missing_handles = [h for h in ordered_handles if h not in cache]
    if missing_handles:
        try:
            batch_resolved = resolve_passage_pointers_batch(lib, missing_handles)
        except Exception:
            batch_resolved = {}
        for h in missing_handles:
            if h in batch_resolved:
                cache[h] = batch_resolved[h]
            else:
                item = items_by_handle[h]
                cache[h] = {
                    'handle': h,
                    'resolved': False,
                    'available': False,
                    'unavailable_reason': 'Passage pointer could not be resolved right now.',
                    'scope': item.get('scope'),
                    'work_id': item.get('work_id') or None,
                    'passage_id': None,
                    'unit_id': None,
                    'section_id': None,
                    'block_id': None,
                    'read_url': None,
                    'bookshare_reader_url': None,
                    'handoff': None,
                    'source_title': item.get('source_title') or '',
                    'source_creator': item.get('source_creator') or '',
                    'heading': item.get('heading') or '',
                    'heading_withheld': bool(item.get('heading_withheld', False)),
                    'locator': _compact_locator(item.get('locator')),
                    'source_permission': item.get('source_permission') or 'local_only',
                }

    out: list[dict[str, Any]] = []
    for raw_h in ordered_handles:
        if len(out) >= MAX_RECORDED_POINTERS_PER_TURN:
            break
        item = items_by_handle[raw_h]
        live = cache[raw_h]
        # Skip cited-only handles that do not exist in the local pointer store at all.
        if not live.get('resolved') and not item.get('source_title') and not item.get('work_id'):
            continue
        live_perm = str(live.get('source_permission') or item.get('source_permission') or 'local_only')
        if live_perm not in ('local_only', 'external_allowed'):
            live_perm = 'local_only'
        pointer_only = bool(item.get('pointer_only', False) or live_perm == 'local_only')
        live_loc = live.get('locator') if isinstance(live.get('locator'), Mapping) else None
        stored_loc = item.get('locator') if isinstance(item.get('locator'), Mapping) else None
        effective_loc = (
            _compact_locator(live_loc)
            if live_loc and live_loc.get('rung') != 'unavailable'
            else _compact_locator(stored_loc or live_loc)
        )
        wire_locator = (
            {
                'kind': str(effective_loc.get('rung') or ''),
                'value': str(effective_loc.get('value') or ''),
                'display': str(effective_loc.get('display') or ''),
            }
            if effective_loc.get('rung') and effective_loc.get('rung') != 'unavailable'
            else None
        )
        creator = str(live.get('source_creator') or item.get('source_creator') or '').strip()
        authors = [creator] if creator else []
        heading_raw = str(live.get('heading') if live.get('resolved') else (item.get('heading') or '')).strip()
        heading_withheld = bool(
            live.get('heading_withheld') if live.get('resolved') else item.get('heading_withheld', False)
        )
        rk = item.get('resolution_kind')
        scripture_provenance = str(rk) if rk in ('explicit', 'inferred') else None
        scripture_label = (
            'Inferred Scripture reference (from context)'
            if scripture_provenance == 'inferred'
            else ('Explicit Scripture reference' if scripture_provenance == 'explicit' else None)
        )
        match_kind = str(item['match_kind']) if item.get('match_kind') else None
        match_label = (
            str(item['glossary_label'])
            if item.get('glossary_label')
            else (
                'Direct match'
                if match_kind == 'direct'
                else ('Possible connection' if match_kind == 'connection' else None)
            )
        )
        out.append({
            'handle': raw_h,
            'target_kind': str(live.get('scope') or item.get('scope') or 'passage'),
            'work_id': str(live.get('work_id') or item.get('work_id') or ''),
            'passage_id': str(live['passage_id']) if live.get('passage_id') else None,
            'unit_id': str(live['unit_id']) if live.get('unit_id') else None,
            'selection_id': str(live['selection_id']) if live.get('selection_id') else None,
            'section_id': str(live['section_id']) if live.get('section_id') else None,
            'title': str(live.get('source_title') or item.get('source_title') or 'Untitled source'),
            'authors': authors,
            'heading': None if heading_withheld or not heading_raw else heading_raw,
            'locator': wire_locator,
            'ai_permission': live_perm,
            'pointer_only': pointer_only,
            'match_kind': match_kind,
            'match_label': match_label,
            'scripture_provenance': scripture_provenance,
            'scripture_label': scripture_label,
            'tool_name': str(item['tool_name']) if item.get('tool_name') else None,
            'referenced_in_reply': bool(item.get('referenced_in_reply') or raw_h in cited_set),
            'available_locally': bool(live.get('available', False)),
            'read_url': str(live['read_url']) if live.get('read_url') else None,
            'bookshare_reader_url': (
                str(live['bookshare_reader_url']) if live.get('bookshare_reader_url') else None
            ),
            'bookshare_id': str(live['bookshare_id']) if live.get('bookshare_id') else None,
        })

    out.sort(key=lambda entry: (0 if entry.get('referenced_in_reply') else 1))
    return out


def _annotate_tool_payload_glossary(tool_name: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Ensure explicit glossary labels on search and Scripture payloads sent to the model."""
    result = copy.deepcopy(payload)
    if tool_name == TOOL_SEARCH_LIBRARY:
        for hit in result.get('direct') or []:
            if isinstance(hit, dict):
                hit['match_kind'] = 'direct'
                hit['glossary_category'] = 'Direct match'
        for hit in result.get('connections') or []:
            if isinstance(hit, dict):
                hit['match_kind'] = 'connection'
                hit['glossary_category'] = 'Possible connection'
        result['glossary_distinction'] = (
            'Items in "direct" are Direct matches (direct wording support). '
            'Items in "connections" are Possible connections (leads to inspect in context, '
            'never direct evidence that a source makes the query’s argument).'
        )
    elif tool_name == TOOL_LOOKUP_SCRIPTURE_PASSAGE:
        for book_entry in result.get('books') or []:
            if not isinstance(book_entry, dict):
                continue
            for match in book_entry.get('matches') or []:
                if not isinstance(match, dict):
                    continue
                rk = str(match.get('resolution_kind') or 'explicit')
                match['resolution_label'] = (
                    'Inferred Scripture reference (from context)'
                    if rk == 'inferred'
                    else 'Explicit Scripture reference'
                )
        result['glossary_distinction'] = (
            'Matches with resolution_kind="explicit" cite the passage directly. '
            'Matches with resolution_kind="inferred" were inferred from surrounding context or '
            'section headings and MUST be labeled as inferred when mentioned.'
        )
    return result


def _opaque_turn_pointer_ref(pointer: Mapping[str, Any]) -> dict[str, Any]:
    """Build an opaque, title/locator-free pointer reference for ``assistant_chat_assistant_turn.details``.

    Display metadata (``source_title``, ``locator_display``, ``heading``, ``work_id``) lives on the
    linked ``agent_search`` / ``agent_read`` work-record entry and is hydrated at export time only
    when that entry is unredacted, so redacting a research-tool entry never leaks its query, title,
    or location through the assistant turn entry.
    """
    item: dict[str, Any] = {
        'handle': str(pointer['handle']),
        'scope': str(pointer.get('scope') or 'passage'),
        'source_permission': str(pointer.get('source_permission') or 'local_only'),
        'pointer_only': bool(pointer.get('pointer_only', True)),
    }
    if pointer.get('match_kind'):
        item['match_kind'] = str(pointer['match_kind'])
    if pointer.get('resolution_kind') in ('explicit', 'inferred'):
        item['resolution_kind'] = str(pointer['resolution_kind'])
    if pointer.get('tool_name'):
        item['tool_name'] = _clip_line(pointer['tool_name'], 64)
    if isinstance(pointer.get('referenced_in_reply'), bool):
        item['referenced_in_reply'] = pointer['referenced_in_reply']
    return item


def fit_assistant_turn_research_details(
    details: dict[str, Any],
    tool_calls: Sequence[Mapping[str, Any]] | None,
    passage_pointers: Sequence[Mapping[str, Any]] | None,
    *,
    max_bytes: int,
) -> None:
    """Attach bounded opaque ``tool_calls`` and ``passage_pointers`` references to an assistant turn work-record entry.

    Tool summaries, queries, book titles, headings, and locators are recorded on the linked
    ``agent_search`` / ``agent_read`` / ``agent_policy_refusal`` entries rather than duplicated here,
    so redacting any linked tool entry withholds only that entry with zero leakage into the turn entry.
    """
    if tool_calls:
        compact_tools: list[dict[str, Any]] = []
        for tc in list(tool_calls)[-MAX_RECORDED_TOOL_CALLS_PER_TURN:]:
            entry: dict[str, Any] = {
                'step_number': int(tc.get('step_number') or 0),
                'tool_name': _clip_line(tc.get('tool_name') or '', 80),
                'status': _clip_line(tc.get('status') or 'completed', 40),
                'pointer_count': int(tc.get('pointer_count') or 0),
            }
            if tc.get('mode'):
                entry['mode'] = _clip_line(tc.get('mode'), 24)
            if tc.get('rule'):
                entry['rule'] = _clip_line(tc.get('rule'), 80)
            if tc.get('work_record_entry_id'):
                entry['work_record_entry_id'] = _clip_line(tc.get('work_record_entry_id'), 160)
            if isinstance(tc.get('work_record_seq'), int) and not isinstance(tc.get('work_record_seq'), bool):
                entry['work_record_seq'] = int(tc['work_record_seq'])
            compact_tools.append(entry)
        kept_tools = list(compact_tools)
        tools_truncated = len(tool_calls) > len(kept_tools)
        while kept_tools:
            details['tool_calls'] = kept_tools
            if tools_truncated:
                details['tool_calls_truncated'] = True
            try:
                validate_details(details, max_bytes=max_bytes)
                break
            except ValueError:
                kept_tools.pop()
                tools_truncated = True
        else:
            details.pop('tool_calls', None)
            details['tool_calls_truncated'] = True

    if passage_pointers:
        compact_ptrs = [
            _opaque_turn_pointer_ref(p)
            for p in list(passage_pointers)[:MAX_RECORDED_POINTERS_PER_TURN]
            if isinstance(p, Mapping) and isinstance(p.get('handle'), str) and p['handle']
        ]
        kept_ptrs = list(compact_ptrs)
        ptrs_truncated = len(passage_pointers) > len(kept_ptrs)
        while kept_ptrs:
            details['passage_pointers'] = kept_ptrs
            if ptrs_truncated:
                details['passage_pointers_truncated'] = True
            try:
                validate_details(details, max_bytes=max_bytes)
                break
            except ValueError:
                kept_ptrs.pop()
                ptrs_truncated = True
        else:
            details.pop('passage_pointers', None)
            details['passage_pointers_truncated'] = True


def _fit_work_record_pointers(
    details: dict[str, Any],
    pointers: list[dict[str, Any]],
) -> None:
    """Attach compact wording-free ``passage_pointers`` to ``details`` safely within MAX_DETAILS_BYTES."""
    if not pointers:
        return
    compact_all = [_work_record_pointer_summary(p) for p in pointers[:MAX_RECORDED_POINTERS_PER_ENTRY]]
    truncated = len(pointers) > len(compact_all)
    kept = list(compact_all)
    while kept:
        details['passage_pointers'] = kept
        if truncated:
            details['passage_pointers_truncated'] = True
        try:
            validate_details(details, max_bytes=MAX_DETAILS_BYTES)
            return
        except ValueError:
            kept.pop()
            truncated = True
    details.pop('passage_pointers', None)
    details['passage_pointers_truncated'] = True


def _record_assistant_tool_work_record_entry(
    lib: Any,
    *,
    project_id: str,
    actor: Actor,
    action: Literal[
        'search',
        'read',
        'read-unit',
        'contents',
        'scripture passage',
        'suggest-selection',
        'draft-citation',
        'project-selections',
        'project-work-notes',
    ],
    tool_name: str,
    result: Mapping[str, Any],
    context: Mapping[str, Any],
    pointers: list[dict[str, Any]],
    chat_id: str,
    parent_turn_id: str | None,
    request_id: str,
    step_number: int,
    pinned_record_in_work_record: bool | None,
    pinned_work_record_generation: int | None,
) -> tuple[str | None, int | None]:
    """Append an attributed work-record entry for one executed in-app assistant library tool."""
    if pinned_record_in_work_record is False:
        return None, None

    from ..work_records import (
        _preflight_project_activity_locked,
        _work_records_writer,
        project_work_record_generation_locked,
        work_record_store,
    )

    wr_store = work_record_store(lib)
    pointer_only_count = sum(1 for p in pointers if p.get('pointer_only'))

    if action == 'search':
        entry_type = 'agent_search'
        query = _clip_line(context.get('query') or result.get('query') or '', 2_000)
        query_preview = _clip_line(query, 160)
        direct = result.get('direct') or []
        connections = result.get('connections') or []
        exact = bool(context.get('exact', True))
        cov_info = result.get('coverage') if isinstance(result.get('coverage'), Mapping) else {}
        sem_info = (
            cov_info.get('semantic')
            if isinstance(cov_info.get('semantic'), Mapping)
            else (result.get('semantic') if isinstance(result.get('semantic'), Mapping) else {})
        )
        engines_used = sem_info.get('engines_used') if isinstance(sem_info.get('engines_used'), list) else []
        semantic_active = bool(engines_used)
        engine_label = 'exact' if exact else (str(engines_used[0]) if engines_used else 'exact')
        summary = _clip_line(
            f'Assistant search ({engine_label}) for "{query_preview}" '
            f'({len(direct)} direct, {len(connections)} connections).',
            900,
        )
        all_direct_ids = [_clip_line(h['id'], 160) for h in direct if isinstance(h, Mapping) and h.get('id')]
        all_conn_ids = [_clip_line(h['id'], 160) for h in connections if isinstance(h, Mapping) and h.get('id')]
        raw_filters = context.get('filters') if isinstance(context.get('filters'), Mapping) else {}
        clean_filters = {
            _clip_line(k, 80): _clip_line(v, 240)
            for k, v in raw_filters.items()
            if _clip_line(k, 80)
        }
        details: dict[str, Any] = {
            'cli_command': 'search',
            'surface': RESEARCH_TOOL_SURFACE,
            'tool_name': tool_name,
            'step_number': step_number,
            'chat_id': chat_id,
            'parent_turn_id': parent_turn_id,
            'request_id': request_id,
            'dispatch_mode': 'in_app_pointer',
            'query': query,
            'focus': _clip_line(context.get('focus'), 120) or None,
            'filters': clean_filters,
            'exact': exact,
            'semantic_requested': not exact,
            'semantic_active': semantic_active,
            'engine': engine_label,
            'with_context': False,
            'direct_count': len(direct),
            'connections_count': len(connections),
            'direct_passage_ids': all_direct_ids[:MAX_LOGGED_PASSAGE_IDS],
            'connection_passage_ids': all_conn_ids[:MAX_LOGGED_PASSAGE_IDS],
            'bounded': bool(result.get('bounded', True)),
            'pointer_only_count': pointer_only_count,
        }
        if len(all_direct_ids) > MAX_LOGGED_PASSAGE_IDS:
            details['direct_passage_ids_truncated'] = True
        if len(all_conn_ids) > MAX_LOGGED_PASSAGE_IDS:
            details['connection_passage_ids_truncated'] = True
    elif action == 'read':
        entry_type = 'agent_read'
        passage = result.get('passage') if isinstance(result.get('passage'), Mapping) else {}
        ptr = result.get('passage_pointer') if isinstance(result.get('passage_pointer'), Mapping) else {}
        ptr_src = ptr.get('source') if isinstance(ptr.get('source'), Mapping) else {}
        ptr_loc = ptr.get('locator') if isinstance(ptr.get('locator'), Mapping) else {}
        passage_id = _clip_line(passage.get('id') or context.get('passage_id') or '', 160)
        work_id = _clip_line(passage.get('work_id') or ptr_src.get('work_id') or '', 160)
        title_text = _clip_line(ptr_src.get('title') or passage.get('title') or work_id, 160)
        loc_text = _clip_line(ptr_loc.get('display') or '', 160)
        offset = int(result.get('offset', context.get('offset', 0)) or 0)
        loc_part = f' ({loc_text}, offset {offset})' if loc_text else f' (offset {offset})'
        summary = _clip_line(f'Assistant read passage {passage_id} from "{title_text}"{loc_part}.', 900)
        details = {
            'cli_command': 'read',
            'surface': RESEARCH_TOOL_SURFACE,
            'tool_name': tool_name,
            'step_number': step_number,
            'chat_id': chat_id,
            'parent_turn_id': parent_turn_id,
            'request_id': request_id,
            'dispatch_mode': 'in_app_pointer',
            'passage_id': passage_id,
            'work_id': work_id,
            'title': _clip_line(ptr_src.get('title') or passage.get('title') or '', 240),
            'location': loc_text,
            'offset': offset,
            'next_offset': result.get('next_offset'),
            'truncated': bool(result.get('truncated', False)),
            'block_count': len(result.get('blocks') or []),
            'bounded': bool(result.get('bounded', True)),
            'pointer_only': bool(result.get('pointer_only', False)),
            'pointer_only_count': pointer_only_count,
        }
    elif action == 'read-unit':
        entry_type = 'agent_read'
        unit = result.get('unit') if isinstance(result.get('unit'), Mapping) else {}
        work = result.get('work') if isinstance(result.get('work'), Mapping) else {}
        ptr = result.get('passage_pointer') if isinstance(result.get('passage_pointer'), Mapping) else {}
        ptr_src = ptr.get('source') if isinstance(ptr.get('source'), Mapping) else {}
        unit_id = _clip_line(unit.get('id') or context.get('unit_id') or '', 160)
        work_id = _clip_line(unit.get('work_id') or work.get('id') or ptr_src.get('work_id') or '', 160)
        unit_title = _clip_line(ptr.get('heading') or unit.get('title') or unit_id, 160)
        work_title = _clip_line(ptr_src.get('title') or work.get('title') or work_id, 160)
        cursor = int(result.get('cursor', context.get('cursor', 0)) or 0)
        blocks = result.get('blocks') or []
        summary = _clip_line(
            f'Assistant read unit "{unit_title}" in "{work_title}" ({unit_id}; cursor {cursor}, {len(blocks)} blocks).',
            900,
        )
        details = {
            'cli_command': 'read-unit',
            'surface': RESEARCH_TOOL_SURFACE,
            'tool_name': tool_name,
            'step_number': step_number,
            'chat_id': chat_id,
            'parent_turn_id': parent_turn_id,
            'request_id': request_id,
            'dispatch_mode': 'in_app_pointer',
            'unit_id': unit_id,
            'work_id': work_id,
            'unit_title': _clip_line(ptr.get('heading') or unit.get('title') or '', 240),
            'work_title': _clip_line(ptr_src.get('title') or work.get('title') or '', 240),
            'cursor': cursor,
            'next_cursor': result.get('next_cursor'),
            'block_count': len(blocks),
            'bounded': bool(result.get('bounded', True)),
            'pointer_only': bool(result.get('pointer_only', False)),
            'pointer_only_count': pointer_only_count,
        }
    elif action == 'contents':
        entry_type = 'agent_read'
        work = result.get('work') if isinstance(result.get('work'), Mapping) else {}
        ptr = result.get('passage_pointer') if isinstance(result.get('passage_pointer'), Mapping) else {}
        ptr_src = ptr.get('source') if isinstance(ptr.get('source'), Mapping) else {}
        work_id = _clip_line(work.get('id') or context.get('work_id') or '', 160)
        work_title = _clip_line(ptr_src.get('title') or work.get('title') or work_id, 160)
        offset = int(result.get('offset', context.get('offset', 0)) or 0)
        total_nodes = int(result.get('total_nodes', 0) or 0)
        summary = _clip_line(
            f'Assistant listed contents of "{work_title}" ({work_id}; offset {offset}, {total_nodes} outline nodes).',
            900,
        )
        details = {
            'cli_command': 'contents',
            'surface': RESEARCH_TOOL_SURFACE,
            'tool_name': tool_name,
            'step_number': step_number,
            'chat_id': chat_id,
            'parent_turn_id': parent_turn_id,
            'request_id': request_id,
            'dispatch_mode': 'in_app_pointer',
            'work_id': work_id,
            'title': _clip_line(ptr_src.get('title') or work.get('title') or '', 240),
            'offset': offset,
            'limit': context.get('limit'),
            'total_nodes': total_nodes,
            'returned_root_nodes': len(result.get('nodes') or []),
            'next_offset': result.get('next_offset'),
            'bounded': bool(result.get('bounded', True)),
            'pointer_only': bool(result.get('pointer_only', False)),
            'pointer_only_count': pointer_only_count,
        }
    elif action == 'suggest-selection':
        entry_type = 'selection_suggested'
        suggestion_id = _clip_line(result.get('suggestion_id') or context.get('suggestion_id') or '', 80)
        work_id = _clip_line(result.get('work_id') or context.get('work_id') or '', 160)
        unit_id = _clip_line(result.get('unit_id') or context.get('unit_id') or '', 160)
        passage_id = _clip_line(result.get('passage_id') or context.get('passage_id') or '', 160) or None
        ptr = result.get('passage_pointer') if isinstance(result.get('passage_pointer'), Mapping) else {}
        ptr_src = ptr.get('source') if isinstance(ptr.get('source'), Mapping) else {}
        ptr_loc = ptr.get('locator') if isinstance(ptr.get('locator'), Mapping) else {}
        work_title = _clip_line(ptr_src.get('title') or work_id, 160)
        loc_text = _clip_line(ptr_loc.get('display') or '', 160)
        loc_part = f' ({loc_text})' if loc_text else ''
        summary = _clip_line(
            f'Assistant suggested selection {suggestion_id} from "{work_title}"{loc_part} '
            '(awaiting author confirmation).',
            900,
        )
        details = {
            'surface': RESEARCH_TOOL_SURFACE,
            'tool_name': tool_name,
            'step_number': step_number,
            'chat_id': chat_id,
            'parent_turn_id': parent_turn_id,
            'request_id': request_id,
            'dispatch_mode': 'in_app_pointer',
            'suggestion_id': suggestion_id,
            'work_id': work_id,
            'unit_id': unit_id,
            'passage_id': passage_id,
            'work_title': _clip_line(ptr_src.get('title') or '', 240),
            'location': loc_text,
            'block_count': int(result.get('block_count') or 0),
            'char_count': int(result.get('char_count') or 0),
            'pointer_handle': _clip_line(result.get('handle') or ptr.get('handle') or '', 64) or None,
            'pointer_only': bool(result.get('pointer_only', True)),
            'source_permission': str(result.get('source_permission') or 'local_only'),
            'reason': _clip_line(context.get('reason') or '', 600),
            'selection_created': False,
            'pointer_only_count': pointer_only_count,
        }
    elif action == 'draft-citation':
        entry_type = 'agent_citation'
        target_scope = _clip_line(context.get('target_scope') or result.get('target_scope') or 'passage', 40)
        target_id = _clip_line(context.get('target_id') or result.get('target_id') or '', 160)
        si = result.get('source_identity') if isinstance(result.get('source_identity'), Mapping) else {}
        work_id = _clip_line(si.get('work_id') or context.get('work_id') or '', 160)
        warnings_list = result.get('warnings') if isinstance(result.get('warnings'), list) else []
        ready_flag = bool(result.get('ready', False))
        ready_str = 'yes' if ready_flag else 'no'
        summary = _clip_line(
            f'Assistant drafted Chicago 18 citation for {target_scope} {target_id} '
            f'(ready: {ready_str}, warnings: {len(warnings_list)}).',
            900,
        )
        details = {
            'cli_command': (
                'cite-selection'
                if target_scope == 'selection'
                else ('cite-unit' if target_scope == 'unit' else 'cite')
            ),
            'surface': RESEARCH_TOOL_SURFACE,
            'tool_name': tool_name,
            'step_number': step_number,
            'chat_id': chat_id,
            'parent_turn_id': parent_turn_id,
            'request_id': request_id,
            'dispatch_mode': 'in_app_pointer',
            'citation_id': _clip_line(result.get('citation_id') or '', 80),
            'style': _clip_line(result.get('style') or 'chicago-18-notes-bibliography', 64),
            'target_scope': target_scope,
            'target_id': target_id,
            'segment_id': _clip_line(context.get('segment_id') or '', 160) or None,
            'work_id': work_id,
            'ready': ready_flag,
            'needs_review': bool(result.get('needs_review', not ready_flag)),
            'warning_count': len(warnings_list),
            'missing_fields': [
                _clip_line(f, 80) for f in (result.get('missing_fields') or []) if isinstance(f, str)
            ][:30],
            'review_fields': [
                _clip_line(f, 80) for f in (result.get('review_fields') or []) if isinstance(f, str)
            ][:30],
            'pointer_only': bool(result.get('pointer_only', False)),
            'pointer_only_count': pointer_only_count,
        }
    elif action == 'project-selections':
        entry_type = 'agent_read'
        selections_list = result.get('selections') if isinstance(result.get('selections'), list) else []
        sel_ids = [
            _clip_line(s.get('id') or '', 160)
            for s in selections_list
            if isinstance(s, Mapping) and s.get('id')
        ]
        summary = _clip_line(
            f'Assistant listed project selections ({len(selections_list)} returned, '
            f'{pointer_only_count} pointer-only).',
            900,
        )
        details = {
            'cli_command': 'project-selections',
            'surface': RESEARCH_TOOL_SURFACE,
            'tool_name': tool_name,
            'step_number': step_number,
            'chat_id': chat_id,
            'parent_turn_id': parent_turn_id,
            'request_id': request_id,
            'dispatch_mode': 'in_app_pointer',
            'project_id': project_id,
            'selection_count': len(selections_list),
            'selection_ids': sel_ids[:MAX_LOGGED_PASSAGE_IDS],
            'requested_selection_id': _clip_line(context.get('selection_id') or '', 160) or None,
            'bounded': bool(result.get('bounded', True)),
            'pointer_only_count': pointer_only_count,
        }
    elif action == 'project-work-notes':
        entry_type = 'agent_read'
        notes_list = result.get('work_notes') if isinstance(result.get('work_notes'), list) else []
        note_ids = [
            _clip_line(n.get('note_id') or '', 160)
            for n in notes_list
            if isinstance(n, Mapping) and n.get('note_id')
        ]
        excluded_unconfirmed = int(result.get('excluded_unconfirmed_count') or 0)
        withheld_quotes = int(result.get('withheld_quote_count') or 0)
        summary = _clip_line(
            f'Assistant read {len(notes_list)} confirmed project Work note(s) '
            f'({excluded_unconfirmed} unconfirmed excluded; {withheld_quotes} Local only quote(s) withheld).',
            900,
        )
        details = {
            'cli_command': 'project-work-notes',
            'surface': RESEARCH_TOOL_SURFACE,
            'tool_name': tool_name,
            'step_number': step_number,
            'chat_id': chat_id,
            'parent_turn_id': parent_turn_id,
            'request_id': request_id,
            'dispatch_mode': 'in_app_pointer',
            'project_id': project_id,
            'returned_note_count': len(notes_list),
            'total_confirmed_count': int(result.get('total_confirmed_count') or len(notes_list)),
            'excluded_unconfirmed_count': excluded_unconfirmed,
            'withheld_quote_count': withheld_quotes,
            'note_ids': note_ids[:MAX_LOGGED_PASSAGE_IDS],
            'category_filter': _clip_line(context.get('category') or '', 40) or None,
        }
    else:  # scripture passage
        entry_type = 'agent_search'
        query_obj = result.get('query') if isinstance(result.get('query'), Mapping) else {}
        ref_text = _clip_line(
            context.get('reference') or query_obj.get('normalized_ref') or query_obj.get('raw_text') or '',
            300,
        )
        ref_preview = _clip_line(ref_text, 160)
        total_matches = int(result.get('total_matches') or 0)
        explicit_matches = int(result.get('explicit_matches') or 0)
        inferred_matches = int(result.get('inferred_matches') or 0)
        total_books = int(result.get('total_books') or 0)
        books = result.get('books') or []
        work_ids = [
            _clip_line(b['work_id'], 160)
            for b in books
            if isinstance(b, Mapping) and b.get('work_id')
        ]
        passage_ids: list[str] = []
        seen_pids: set[str] = set()
        for b in books:
            if not isinstance(b, Mapping):
                continue
            for m in b.get('matches') or []:
                if not isinstance(m, Mapping):
                    continue
                pid = _clip_line(m.get('passage_id') or '', 160)
                if pid and pid not in seen_pids:
                    seen_pids.add(pid)
                    passage_ids.append(pid)
        summary = _clip_line(
            f'Assistant scripture passage lookup for "{ref_preview}" '
            f'({total_matches} match(es) across {total_books} book(s); '
            f'{explicit_matches} explicit, {inferred_matches} inferred).',
            900,
        )
        details = {
            'cli_command': 'scripture passage',
            'surface': RESEARCH_TOOL_SURFACE,
            'tool_name': tool_name,
            'step_number': step_number,
            'chat_id': chat_id,
            'parent_turn_id': parent_turn_id,
            'request_id': request_id,
            'dispatch_mode': 'in_app_pointer',
            'reference': ref_text,
            'book': _clip_line(context.get('book'), 200) or None,
            'work_id': _clip_line(context.get('work_id'), 160) or None,
            'text_type': _clip_line(context.get('text_type'), 60) or None,
            'resolution_kind': _clip_line(context.get('resolution_kind') or 'all', 20),
            'total_matches': total_matches,
            'explicit_matches': explicit_matches,
            'inferred_matches': inferred_matches,
            'total_books': total_books,
            'work_ids': work_ids[:MAX_LOGGED_PASSAGE_IDS],
            'passage_ids': passage_ids[:MAX_LOGGED_PASSAGE_IDS],
            'bounded': bool(result.get('bounded', True)),
            'pointer_only_count': pointer_only_count,
        }

    _fit_work_record_pointers(details, pointers)

    with _work_records_writer(lib):
        decorated = _preflight_project_activity_locked(
            lib,
            project_id,
            wr_store,
            require_enabled=False,
            return_disabled=True,
        )
        if decorated is None:
            return None, None
        current_gen = project_work_record_generation_locked(lib, project_id)
        if pinned_work_record_generation is not None and current_gen != pinned_work_record_generation:
            return None, None
        if pinned_record_in_work_record is None and not decorated.get('work_record_enabled'):
            return None, None
        entry = wr_store.append(
            project_id,
            actor=actor,
            entry_type=entry_type,
            category='ai_assistance',
            attestation='system_recorded',
            summary=summary[:MAX_SUMMARY],
            details=details,
            producer=RESEARCH_TOOL_PRODUCER,
            timestamp=now(),
        )
        return entry.entry_id, entry.seq


def record_forbid_all_ai_chat_refusal(
    lib: Any,
    project: Mapping[str, Any],
    *,
    provider: str,
    chat_id: str | None = None,
    parent_turn_id: str | None = None,
    request_id: str | None = None,
    action_label: str = 'assistant-chat',
) -> tuple[bool, str | None]:
    """Record an attributed ``agent_policy_refusal`` when ``forbid_all_ai`` blocks a project chat action."""
    if not project.get('work_record_enabled') or project.get('archived'):
        return False, None
    from ..work_records import (
        _preflight_project_activity_locked,
        _work_records_writer,
        work_record_store,
    )

    sources = project.get('ai_policy_restriction_sources')
    source = str(sources.get('forbid_all_ai') or 'project') if isinstance(sources, Mapping) else 'project'
    if source not in ('course', 'project', 'course_and_project'):
        source = 'project'
    provider_display = get_provider_info(provider).display_name if provider in ('openai', 'claude', 'gemini') else provider
    actor = Actor.agent(f'Reading Room Assistant ({provider_display})', actor_id=f'assistant_{provider}')
    rule_desc = RESTRICTION_DESCRIPTIONS.get('forbid_all_ai', 'Rule forbid_all_ai forbids this action.')
    explanation = (
        f"Refused agent command '{action_label}' because the {_policy_source_phrase(source)} "
        f"enforces 'forbid_all_ai': {rule_desc}"
    )
    details: dict[str, Any] = {
        'cli_command': action_label,
        'surface': RESEARCH_TOOL_SURFACE,
        'rule': 'forbid_all_ai',
        'scope': 'project_policy',
        'policy_source': source,
        'override_allowed': True,
    }
    if chat_id:
        details['chat_id'] = chat_id
    if parent_turn_id:
        details['parent_turn_id'] = parent_turn_id
    if request_id:
        details['request_id'] = request_id

    wr_store = work_record_store(lib)
    with _work_records_writer(lib):
        decorated = _preflight_project_activity_locked(
            lib,
            str(project['id']),
            wr_store,
            require_enabled=False,
            return_disabled=True,
        )
        if decorated is None or not decorated.get('work_record_enabled') or decorated.get('archived'):
            return False, None
        entry = wr_store.append(
            str(project['id']),
            actor=actor,
            entry_type='agent_policy_refusal',
            category='ai_assistance',
            attestation='system_recorded',
            summary=_clip_line(f'Refused {action_label} under forbid_all_ai: {explanation}', 900),
            details=details,
            producer=RESEARCH_TOOL_PRODUCER,
            timestamp=now(),
        )
        return True, entry.entry_id


def execute_research_tool(
    lib: Any,
    checkpoint: AgentCheckpoint,
    tool_call: ToolCall,
    *,
    chat_id: str,
    parent_turn_id: str | None,
    request_id: str,
    step_number: int,
    status_line: str,
    project_id: str | None = None,
    pinned_record_in_work_record: bool | None = None,
    pinned_work_record_generation: int | None = None,
    next_placeholder_number: int = 1,
    provider_id: str = '',
    model_id: str = '',
) -> tuple[str, dict[str, Any], list[dict[str, Any]], bool, dict[str, Any]]:
    """Execute one library research or project-context tool through ``AgentCheckpoint`` in pointer-only mode.

    Returns ``(tool_output_json, tool_call_record, extracted_pointers, abort_forbid_all_ai, extra_turn_items)``.
    """
    from ..outgoing_check import OutgoingCheckPermissionError
    from ..work_record.models import WorkRecordIntegrityError

    tool_name = tool_call.name
    args = tool_call.arguments if isinstance(tool_call.arguments, Mapping) else {}
    checkpoint.set_refusal_context({
        'surface': RESEARCH_TOOL_SURFACE,
        'chat_id': chat_id,
        'parent_turn_id': parent_turn_id,
        'request_id': request_id,
        'tool_name': tool_name,
        'step_number': step_number,
    })

    # Verify work-record generation before allowing checkpoint to log refusals.
    if project_id is not None and pinned_record_in_work_record is True and pinned_work_record_generation is not None:
        from ..work_records import _work_records_writer, project_work_record_generation_locked

        with _work_records_writer(lib):
            current_gen = project_work_record_generation_locked(lib, project_id)
        if current_gen != pinned_work_record_generation:
            raise PolicyStateError(
                'Project work record generation changed while this assistant request was running.'
            )

    try:
        if tool_name not in ALL_CHAT_TOOL_NAMES:
            err_payload = {
                'error': f'Unsupported tool "{tool_name}". Only approved library and project-context tools are available.',
                'code': 'unsupported_tool',
            }
            rec = {
                'step_number': step_number,
                'tool_name': tool_name,
                'call_id': tool_call.id,
                'status': 'error',
                'status_line': status_line,
                'summary': f'Unsupported tool "{tool_name}".',
                'pointer_count': 0,
                'work_record_entry_id': None,
                'work_record_seq': None,
            }
            return json.dumps(err_payload, ensure_ascii=False), rec, [], False, {}

        if tool_name in PROJECT_CONTEXT_TOOL_NAMES and project_id is None:
            err_payload = {
                'error': f'Tool "{tool_name}" is only available inside a Project chat.',
                'code': 'project_chat_required',
            }
            rec = {
                'step_number': step_number,
                'tool_name': tool_name,
                'call_id': tool_call.id,
                'status': 'error',
                'status_line': status_line,
                'summary': f'Tool "{tool_name}" requires a Project chat.',
                'pointer_count': 0,
                'work_record_entry_id': None,
                'work_record_seq': None,
            }
            return json.dumps(err_payload, ensure_ascii=False), rec, [], False, {}

        if tool_name == TOOL_SEARCH_LIBRARY:
            query = _clean_text_arg(args, 'query', required=True, max_len=1500)
            assert query is not None
            raw_mode = _clean_text_arg(args, 'mode', required=False, max_len=32) or 'exact'
            mode_clean = raw_mode.lower()
            if mode_clean not in ('exact', 'semantic'):
                raise ValueError('mode must be "exact" or "semantic".')
            limit = _clean_int_arg(args, 'limit', default=8, minimum=1, maximum=20)
            connections = _clean_int_arg(args, 'connections', default=4, minimum=0, maximum=10)
            focus = _clean_text_arg(args, 'focus', required=False, max_len=120)
            filters: dict[str, str] = {}
            for fk in ('book', 'author', 'subject', 'scripture', 'text_type'):
                fv = _clean_text_arg(args, fk, required=False, max_len=240)
                if fv is not None:
                    filters[fk] = fv

            exact_flag = mode_clean == 'exact'
            semantic_flag = mode_clean == 'semantic'
            raw_res = checkpoint.dispatch(
                'search',
                query=query,
                exact=exact_flag,
                semantic=semantic_flag,
                limit=limit,
                connections=connections,
                focus=focus,
                filters=filters or None,
                with_context=False,
            )
            annotated = _annotate_tool_payload_glossary(tool_name, raw_res)
            cov_info = annotated.get('coverage') if isinstance(annotated.get('coverage'), Mapping) else {}
            sem_info = (
                cov_info.get('semantic')
                if isinstance(cov_info.get('semantic'), Mapping)
                else (annotated.get('semantic') if isinstance(annotated.get('semantic'), Mapping) else {})
            )
            engines_used = sem_info.get('engines_used') if isinstance(sem_info.get('engines_used'), list) else []
            semantic_active = bool(engines_used)
            annotated['search_mode_requested'] = mode_clean
            annotated['semantic_active'] = semantic_active
            pointers = _extract_pointers_from_tool_result(tool_name, annotated)
            direct_count = len(annotated.get('direct') or [])
            connections_count = len(annotated.get('connections') or [])
            wr_entry_id, wr_seq = (
                _record_assistant_tool_work_record_entry(
                    lib,
                    project_id=project_id,
                    actor=checkpoint.actor,
                    action='search',
                    tool_name=tool_name,
                    result=annotated,
                    context={
                        'query': query,
                        'exact': exact_flag,
                        'focus': focus,
                        'filters': filters,
                    },
                    pointers=pointers,
                    chat_id=chat_id,
                    parent_turn_id=parent_turn_id,
                    request_id=request_id,
                    step_number=step_number,
                    pinned_record_in_work_record=pinned_record_in_work_record,
                    pinned_work_record_generation=pinned_work_record_generation,
                )
                if project_id is not None
                else (None, None)
            )
            mode_note = 'semantic' if semantic_active else 'exact'
            rec = {
                'step_number': step_number,
                'tool_name': tool_name,
                'call_id': tool_call.id,
                'status': 'completed',
                'status_line': status_line,
                'summary': (
                    f'Searched library ({mode_note}) for “{_clip_line(query, 80)}”: '
                    f'{direct_count} direct {("match" if direct_count == 1 else "matches")}, '
                    f'{connections_count} possible {("connection" if connections_count == 1 else "connections")}.'
                ),
                'mode': mode_clean,
                'semantic_active': semantic_active,
                'direct_count': direct_count,
                'connections_count': connections_count,
                'pointer_count': len(pointers),
                'work_record_entry_id': wr_entry_id,
                'work_record_seq': wr_seq,
            }
            return json.dumps(annotated, ensure_ascii=False), rec, pointers, False, {}

        if tool_name == TOOL_READ_PASSAGE:
            # Enforce policy fail-closed BEFORE inspecting handle or validating target args.
            checkpoint.refresh_policy_state()
            checkpoint.enforce_project_policy('read')
            passage_id = _clean_text_arg(args, 'passage_id', required=False, max_len=160)
            unit_id = _clean_text_arg(args, 'unit_id', required=False, max_len=160)
            handle = _clean_text_arg(args, 'handle', required=False, max_len=64)
            offset = _clean_int_arg(args, 'offset', default=0, minimum=0, maximum=10_000_000) or 0
            cursor = _clean_int_arg(args, 'cursor', default=0, minimum=0, maximum=10_000_000) or 0
            context_n = _clean_int_arg(args, 'context', default=2, minimum=0, maximum=10)
            max_chars = _clean_int_arg(args, 'max_chars', default=None, minimum=1, maximum=12_000)

            if not passage_id and not unit_id and handle:
                clean_h = validate_pointer_handle(handle)
                target = lookup_pointer_target(lib, clean_h, registry=checkpoint.pointer_registry())
                if target is None:
                    raise ValueError(f'Unknown passage pointer handle {clean_h!r}.')
                if target.get('passage_id'):
                    passage_id = str(target['passage_id'])
                elif target.get('unit_id'):
                    unit_id = str(target['unit_id'])
                elif target.get('scope') == 'passage' and target.get('target_id'):
                    passage_id = str(target['target_id'])
                elif target.get('scope') == 'unit' and target.get('target_id'):
                    unit_id = str(target['target_id'])
                else:
                    raise ValueError(
                        'That pointer refers to a book or section rather than a specific passage or unit. '
                        'Call get_book_contents to inspect its outline first.'
                    )

            if not passage_id and not unit_id:
                raise ValueError('Provide passage_id, unit_id, or a passage pointer handle.')

            if unit_id and not passage_id:
                dispatch_kwargs: dict[str, Any] = {'unit_id': unit_id, 'cursor': cursor}
                if max_chars is not None:
                    dispatch_kwargs['max_chars'] = max_chars
                raw_res = checkpoint.dispatch('read_unit', **dispatch_kwargs)
                action_kind: Literal['read', 'read-unit'] = 'read-unit'
                action_ctx: dict[str, Any] = {'unit_id': unit_id, 'cursor': cursor, 'max_chars': max_chars}
            else:
                assert passage_id is not None
                dispatch_kwargs = {'passage_id': passage_id, 'offset': offset, 'context': context_n}
                if max_chars is not None:
                    dispatch_kwargs['max_chars'] = max_chars
                raw_res = checkpoint.dispatch('read', **dispatch_kwargs)
                action_kind = 'read'
                action_ctx = {'passage_id': passage_id, 'offset': offset, 'context': context_n, 'max_chars': max_chars}

            pointers = _extract_pointers_from_tool_result(tool_name, raw_res)
            wr_entry_id, wr_seq = (
                _record_assistant_tool_work_record_entry(
                    lib,
                    project_id=project_id,
                    actor=checkpoint.actor,
                    action=action_kind,
                    tool_name=tool_name,
                    result=raw_res,
                    context=action_ctx,
                    pointers=pointers,
                    chat_id=chat_id,
                    parent_turn_id=parent_turn_id,
                    request_id=request_id,
                    step_number=step_number,
                    pinned_record_in_work_record=pinned_record_in_work_record,
                    pinned_work_record_generation=pinned_work_record_generation,
                )
                if project_id is not None
                else (None, None)
            )
            ptr_src = (
                raw_res.get('passage_pointer', {}).get('source', {})
                if isinstance(raw_res.get('passage_pointer'), Mapping)
                else {}
            )
            title_lbl = _clip_line(ptr_src.get('title') or 'source', 80)
            is_ptr_only = bool(raw_res.get('pointer_only', False))
            rec = {
                'step_number': step_number,
                'tool_name': tool_name,
                'call_id': tool_call.id,
                'status': 'completed',
                'status_line': status_line,
                'summary': (
                    f'Returned Passage pointer for “{title_lbl}” (Local only — zero wording sent).'
                    if is_ptr_only
                    else f'Read passage from “{title_lbl}”.'
                ),
                'pointer_count': len(pointers),
                'work_record_entry_id': wr_entry_id,
                'work_record_seq': wr_seq,
            }
            return json.dumps(raw_res, ensure_ascii=False), rec, pointers, False, {}

        if tool_name == TOOL_GET_BOOK_CONTENTS:
            checkpoint.refresh_policy_state()
            checkpoint.enforce_project_policy('contents')
            work_id = _clean_text_arg(args, 'work_id', required=False, max_len=160)
            handle = _clean_text_arg(args, 'handle', required=False, max_len=64)
            offset = _clean_int_arg(args, 'offset', default=0, minimum=0, maximum=100_000) or 0
            limit = _clean_int_arg(args, 'limit', default=50, minimum=1, maximum=100) or 50

            if not work_id and handle:
                clean_h = validate_pointer_handle(handle)
                target = lookup_pointer_target(lib, clean_h, registry=checkpoint.pointer_registry())
                if target is None or not target.get('work_id'):
                    raise ValueError(f'Unknown passage pointer handle {clean_h!r}.')
                work_id = str(target['work_id'])
            if not work_id:
                raise ValueError('Provide work_id or a passage pointer handle to look up book contents.')

            raw_res = checkpoint.dispatch('contents', work_id=work_id, offset=offset, limit=limit)
            pointers = _extract_pointers_from_tool_result(tool_name, raw_res)
            wr_entry_id, wr_seq = (
                _record_assistant_tool_work_record_entry(
                    lib,
                    project_id=project_id,
                    actor=checkpoint.actor,
                    action='contents',
                    tool_name=tool_name,
                    result=raw_res,
                    context={'work_id': work_id, 'offset': offset, 'limit': limit},
                    pointers=pointers,
                    chat_id=chat_id,
                    parent_turn_id=parent_turn_id,
                    request_id=request_id,
                    step_number=step_number,
                    pinned_record_in_work_record=pinned_record_in_work_record,
                    pinned_work_record_generation=pinned_work_record_generation,
                )
                if project_id is not None
                else (None, None)
            )
            work_info = raw_res.get('work') if isinstance(raw_res.get('work'), Mapping) else {}
            title_lbl = _clip_line(work_info.get('title') or work_id, 80)
            total_nodes = int(raw_res.get('total_nodes', 0) or 0)
            rec = {
                'step_number': step_number,
                'tool_name': tool_name,
                'call_id': tool_call.id,
                'status': 'completed',
                'status_line': status_line,
                'summary': f'Looked up contents of “{title_lbl}” ({total_nodes} outline nodes).',
                'pointer_count': len(pointers),
                'work_record_entry_id': wr_entry_id,
                'work_record_seq': wr_seq,
            }
            return json.dumps(raw_res, ensure_ascii=False), rec, pointers, False, {}

        if tool_name == TOOL_LOOKUP_SCRIPTURE_PASSAGE:
            reference = _clean_text_arg(args, 'reference', required=True, max_len=240)
            assert reference is not None
            book_filter = _clean_text_arg(args, 'book', required=False, max_len=200)
            work_id_filter = _clean_text_arg(args, 'work_id', required=False, max_len=160)
            text_type_filter = _clean_text_arg(args, 'text_type', required=False, max_len=60)
            resolution_kind = _clean_text_arg(args, 'resolution_kind', required=False, max_len=20) or 'all'
            if resolution_kind not in ('all', 'explicit', 'inferred'):
                raise ValueError('resolution_kind must be "all", "explicit", or "inferred".')
            limit = _clean_int_arg(args, 'limit', default=20, minimum=1, maximum=50) or 20

            raw_res = checkpoint.dispatch(
                'scripture_passage',
                reference=reference,
                book=book_filter,
                work_id=work_id_filter,
                text_type=text_type_filter,
                resolution_kind=resolution_kind,
                limit=limit,
            )
            annotated = _annotate_tool_payload_glossary(tool_name, raw_res)
            pointers = _extract_pointers_from_tool_result(tool_name, annotated)
            total_matches = int(annotated.get('total_matches') or 0)
            explicit_matches = int(annotated.get('explicit_matches') or 0)
            inferred_matches = int(annotated.get('inferred_matches') or 0)
            wr_entry_id, wr_seq = (
                _record_assistant_tool_work_record_entry(
                    lib,
                    project_id=project_id,
                    actor=checkpoint.actor,
                    action='scripture passage',
                    tool_name=tool_name,
                    result=annotated,
                    context={
                        'reference': reference,
                        'book': book_filter,
                        'work_id': work_id_filter,
                        'text_type': text_type_filter,
                        'resolution_kind': resolution_kind,
                    },
                    pointers=pointers,
                    chat_id=chat_id,
                    parent_turn_id=parent_turn_id,
                    request_id=request_id,
                    step_number=step_number,
                    pinned_record_in_work_record=pinned_record_in_work_record,
                    pinned_work_record_generation=pinned_work_record_generation,
                )
                if project_id is not None
                else (None, None)
            )
            rec = {
                'step_number': step_number,
                'tool_name': tool_name,
                'call_id': tool_call.id,
                'status': 'completed',
                'status_line': status_line,
                'summary': (
                    f'Checked Scripture index for “{_clip_line(reference, 80)}”: '
                    f'{total_matches} {("match" if total_matches == 1 else "matches")} '
                    f'({explicit_matches} explicit, {inferred_matches} inferred).'
                ),
                'explicit_matches': explicit_matches,
                'inferred_matches': inferred_matches,
                'pointer_count': len(pointers),
                'work_record_entry_id': wr_entry_id,
                'work_record_seq': wr_seq,
            }
            return json.dumps(annotated, ensure_ascii=False), rec, pointers, False, {}

        if tool_name == TOOL_SUGGEST_SELECTION:
            from .. import unit_citations
            from ..work_record.models import SELECTION_SUGGESTED_ACCEPTED_PROVENANCE

            checkpoint.refresh_policy_state()
            checkpoint.enforce_project_policy('suggest-selection')
            handle = _clean_text_arg(args, 'handle', required=False, max_len=64)
            passage_id = _clean_text_arg(args, 'passage_id', required=False, max_len=160)
            unit_id = _clean_text_arg(args, 'unit_id', required=False, max_len=160)
            reason = _clean_text_arg(args, 'reason', required=False, max_len=600) or ''
            raw_block_ids = args.get('block_ids')
            block_ids: list[str] | None = None
            if raw_block_ids is not None:
                if not isinstance(raw_block_ids, list) or not raw_block_ids:
                    raise ValueError('block_ids must be a non-empty list of block identifiers.')
                if len(raw_block_ids) > 40:
                    raise ValueError('block_ids cannot include more than 40 blocks.')
                block_ids = []
                for idx_b, raw_bid in enumerate(raw_block_ids):
                    if not isinstance(raw_bid, str) or not raw_bid.strip() or len(raw_bid.strip()) > 160:
                        raise ValueError(f'block_ids[{idx_b}] must be a valid block identifier.')
                    block_ids.append(raw_bid.strip())

            if not passage_id and not unit_id and handle:
                clean_h = validate_pointer_handle(handle)
                target = lookup_pointer_target(lib, clean_h, registry=checkpoint.pointer_registry())
                if target is None:
                    raise ValueError(f'Unknown passage pointer handle {clean_h!r}.')
                if target.get('selection_id') or target.get('scope') == 'selection':
                    sel_ref = str(target.get('selection_id') or target.get('target_id') or '')
                    raise ValueError(
                        f'Pointer {clean_h} already refers to saved Selection {sel_ref}. '
                        'Only suggest passages or reading units that are not yet saved.'
                    )
                if target.get('passage_id'):
                    passage_id = str(target['passage_id'])
                elif target.get('unit_id'):
                    unit_id = str(target['unit_id'])
                elif target.get('scope') == 'passage' and target.get('target_id'):
                    passage_id = str(target['target_id'])
                elif target.get('scope') == 'unit' and target.get('target_id'):
                    unit_id = str(target['target_id'])
                elif target.get('section_id') and target.get('work_id'):
                    sec_pid, sec_uid = _resolve_section_first_passage_or_unit(
                        lib,
                        str(target['work_id']),
                        str(target['section_id']),
                    )
                    passage_id, unit_id = sec_pid, sec_uid
                if not passage_id and not unit_id:
                    raise ValueError(
                        'That pointer does not refer to a selectable passage or reading unit. '
                        'Pass a passage or reading-unit pointer handle, passage_id, or unit_id.'
                    )

            if not passage_id and not unit_id:
                raise ValueError('Provide handle, passage_id, or unit_id to suggest a selection.')

            coords = unit_citations.resolve_passage_selection_coordinates(
                lib,
                passage_id=passage_id,
                unit_id=unit_id,
                block_ids=block_ids,
            )
            source_policy = checkpoint.resolve_source_policy(coords['work_id'])
            first_block_id = str(coords['source_ranges'][0]['block_id']) if coords['source_ranges'] else None
            ptr_scope: Literal['passage', 'unit'] = 'passage' if coords.get('passage_id') else 'unit'
            ptr_target = str(coords['passage_id'] or coords['unit_id'])
            pointer = checkpoint._mint_pointer(
                scope=ptr_scope,
                target_id=ptr_target,
                work_id=coords['work_id'],
                decision=source_policy,
                heading=coords.get('unit_title') or '',
                fallback_title=coords.get('work_title') or '',
                passage_id=coords.get('passage_id'),
                unit_id=coords['unit_id'],
                block_id=first_block_id,
            )
            suggestion_id = f'sugs_{secrets.token_hex(10)}'
            model_payload: dict[str, Any] = {
                'suggested': True,
                'selection_created': False,
                'requires_author_confirmation': True,
                'suggestion_id': suggestion_id,
                'work_id': coords['work_id'],
                'unit_id': coords['unit_id'],
                'passage_id': coords.get('passage_id'),
                'source_ranges': coords['source_ranges'],
                'block_count': coords['block_count'],
                'char_count': coords['char_count'],
                'handle': pointer['handle'],
                'passage_pointer': pointer,
                'pointer_only': bool(source_policy.pointer_only),
                'source_permission': source_policy.source_permission,
                'reason': reason,
                'provenance_if_confirmed': SELECTION_SUGGESTED_ACCEPTED_PROVENANCE,
                'message': (
                    'Queued a suggested-selection confirmation card for the author. '
                    'No Selection has been created yet; the author can preview the exact passage locally '
                    'and confirm or dismiss with one action.'
                ),
            }
            pointers = _extract_pointers_from_tool_result(tool_name, model_payload)
            wr_entry_id, wr_seq = (
                _record_assistant_tool_work_record_entry(
                    lib,
                    project_id=project_id,
                    actor=checkpoint.actor,
                    action='suggest-selection',
                    tool_name=tool_name,
                    result=model_payload,
                    context={'reason': reason},
                    pointers=pointers,
                    chat_id=chat_id,
                    parent_turn_id=parent_turn_id,
                    request_id=request_id,
                    step_number=step_number,
                    pinned_record_in_work_record=pinned_record_in_work_record,
                    pinned_work_record_generation=pinned_work_record_generation,
                )
                if project_id is not None
                else (None, None)
            )
            title_lbl = _clip_line((pointer.get('source') or {}).get('title') or coords.get('work_title') or 'source', 80)
            rec = {
                'step_number': step_number,
                'tool_name': tool_name,
                'call_id': tool_call.id,
                'status': 'completed',
                'status_line': status_line,
                'summary': f'Suggested selection from “{title_lbl}” (awaiting author confirmation).',
                'pointer_count': len(pointers),
                'work_record_entry_id': wr_entry_id,
                'work_record_seq': wr_seq,
            }
            suggestion_record = {
                'id': suggestion_id,
                'work_id': coords['work_id'],
                'unit_id': coords['unit_id'],
                'passage_id': coords.get('passage_id'),
                'source_ranges': coords['source_ranges'],
                'block_count': coords['block_count'],
                'char_count': coords['char_count'],
                'pointer_handle': pointer['handle'],
                'pointer_only': bool(source_policy.pointer_only),
                'source_permission': source_policy.source_permission,
                'reason': reason,
                'suggested_by_provider': provider_id,
                'suggested_by_model': model_id,
                'work_record_entry_id': wr_entry_id,
                'work_record_seq': wr_seq,
            }
            return (
                json.dumps(model_payload, ensure_ascii=False),
                rec,
                pointers,
                False,
                {'suggested_selection': suggestion_record},
            )

        if tool_name == TOOL_DRAFT_CITATION:
            checkpoint.refresh_policy_state()
            checkpoint.enforce_project_policy('cite')
            handle = _clean_text_arg(args, 'handle', required=False, max_len=64)
            selection_id = _clean_text_arg(args, 'selection_id', required=False, max_len=160)
            passage_id = _clean_text_arg(args, 'passage_id', required=False, max_len=160)
            unit_id = _clean_text_arg(args, 'unit_id', required=False, max_len=160)
            locator_arg = _clean_text_arg(args, 'locator', required=False, max_len=160)
            segment_id = _clean_text_arg(args, 'segment_id', required=False, max_len=160)

            if not selection_id and not passage_id and not unit_id and handle:
                clean_h = validate_pointer_handle(handle)
                target = lookup_pointer_target(lib, clean_h, registry=checkpoint.pointer_registry())
                if target is None:
                    raise ValueError(f'Unknown passage pointer handle {clean_h!r}.')
                if target.get('selection_id'):
                    selection_id = str(target['selection_id'])
                elif target.get('scope') == 'selection' and target.get('target_id'):
                    selection_id = str(target['target_id'])
                elif target.get('passage_id'):
                    passage_id = str(target['passage_id'])
                elif target.get('scope') == 'passage' and target.get('target_id'):
                    passage_id = str(target['target_id'])
                elif target.get('unit_id'):
                    unit_id = str(target['unit_id'])
                elif target.get('scope') == 'unit' and target.get('target_id'):
                    unit_id = str(target['target_id'])
                elif target.get('section_id') and target.get('work_id'):
                    sec_pid, sec_uid = _resolve_section_first_passage_or_unit(
                        lib,
                        str(target['work_id']),
                        str(target['section_id']),
                    )
                    passage_id, unit_id = sec_pid, sec_uid
                if not selection_id and not passage_id and not unit_id:
                    raise ValueError(
                        'That pointer refers to a whole book without a specific passage, unit, or selection. '
                        'Pass a passage, unit, or selection pointer handle or identifier.'
                    )

            if not selection_id and not passage_id and not unit_id:
                raise ValueError('Provide handle, selection_id, passage_id, or unit_id to draft a citation.')

            if selection_id:
                raw_res = checkpoint.dispatch('cite_selection', selection_id=selection_id, locator=locator_arg)
                target_scope = 'selection'
                target_id = selection_id
            elif passage_id:
                raw_res = checkpoint.dispatch(
                    'cite',
                    passage_id=passage_id,
                    locator=locator_arg,
                    segment_id=segment_id,
                )
                target_scope = 'passage'
                target_id = passage_id
            else:
                assert unit_id is not None
                raw_res = checkpoint.dispatch('cite_unit', unit_id=unit_id, locator=locator_arg)
                target_scope = 'unit'
                target_id = unit_id

            sanitized = _strip_bookshare_urls_from_citation(raw_res, strip_local_links=True)
            sanitized = _strip_source_wording_from_citation_tool_output(sanitized)
            sanitized['target_scope'] = target_scope
            sanitized['target_id'] = target_id
            if segment_id:
                sanitized['segment_id'] = segment_id
            citation_draft = _extract_citation_draft_record(
                sanitized,
                target_scope=target_scope,
                target_id=target_id,
                segment_id=segment_id,
                supplied_locator=locator_arg,
            )
            pointers = _extract_pointers_from_tool_result(tool_name, sanitized)
            wr_entry_id, wr_seq = (
                _record_assistant_tool_work_record_entry(
                    lib,
                    project_id=project_id,
                    actor=checkpoint.actor,
                    action='draft-citation',
                    tool_name=tool_name,
                    result=sanitized,
                    context={
                        'target_scope': target_scope,
                        'target_id': target_id,
                        'segment_id': segment_id,
                        'work_id': citation_draft['work_id'],
                    },
                    pointers=pointers,
                    chat_id=chat_id,
                    parent_turn_id=parent_turn_id,
                    request_id=request_id,
                    step_number=step_number,
                    pinned_record_in_work_record=pinned_record_in_work_record,
                    pinned_work_record_generation=pinned_work_record_generation,
                )
                if project_id is not None
                else (None, None)
            )
            warn_count = len(citation_draft['warnings'])
            ready_label = 'ready to double-check' if citation_draft['ready'] else 'needs verification'
            rec = {
                'step_number': step_number,
                'tool_name': tool_name,
                'call_id': tool_call.id,
                'status': 'completed',
                'status_line': status_line,
                'summary': (
                    f'Drafted Chicago 18 citation for “{_clip_line(citation_draft["work_title"], 80)}” '
                    f'({ready_label}; {warn_count} {("warning" if warn_count == 1 else "warnings")}).'
                ),
                'pointer_count': len(pointers),
                'work_record_entry_id': wr_entry_id,
                'work_record_seq': wr_seq,
            }
            return (
                json.dumps(sanitized, ensure_ascii=False),
                rec,
                pointers,
                False,
                {'citation_draft': citation_draft},
            )

        if tool_name == TOOL_LIST_PROJECT_SELECTIONS:
            from .. import unit_citations
            from ..ai_policy import truncate_excerpt

            assert project_id is not None
            checkpoint.refresh_policy_state()
            checkpoint.enforce_project_policy('selection')
            limit = _clean_int_arg(args, 'limit', default=20, minimum=1, maximum=50) or 20
            requested_sel_id = _clean_text_arg(args, 'selection_id', required=False, max_len=160)

            raw_selections = unit_citations.list_project_selections(
                lib,
                project_id,
                limit=limit,
                selection_id=requested_sel_id,
            )
            raw_selections = raw_selections[:limit]

            eff_restrictions = (
                checkpoint.effective_restrictions if checkpoint.project is not None else {}
            )
            proj_max_chars = eff_restrictions.get('max_excerpt_chars')
            proj_max_blocks = eff_restrictions.get('max_excerpt_blocks')
            remaining_total_chars = int(checkpoint.in_app_search_total_chars)
            if isinstance(proj_max_chars, int) and not isinstance(proj_max_chars, bool) and proj_max_chars >= 0:
                remaining_total_chars = min(remaining_total_chars, proj_max_chars)
            remaining_total_blocks: int | None = (
                proj_max_blocks
                if isinstance(proj_max_blocks, int) and not isinstance(proj_max_blocks, bool) and proj_max_blocks >= 0
                else None
            )

            def _strip_selection_side_wording(obj: Any, *, keep_quotation: bool) -> Any:
                if not isinstance(obj, Mapping):
                    return obj
                out = copy.deepcopy(dict(obj))
                loc_val = out.get('locator')
                if isinstance(loc_val, dict):
                    loc_val.pop('evidence', None)
                if not keep_quotation:
                    for rk in ('quotation', 'excerpt', 'text', 'snippet'):
                        out.pop(rk, None)
                return out

            sanitized_items: list[dict[str, Any]] = []
            for raw_sel in raw_selections:
                wid = str(raw_sel.get('work_id') or '').strip()
                source_policy = checkpoint.resolve_source_policy(wid)
                effective_policy = source_policy
                if not source_policy.pointer_only:
                    budget_exhausted = remaining_total_chars <= 0 or (
                        remaining_total_blocks is not None and remaining_total_blocks <= 0
                    )
                    if budget_exhausted:
                        effective_policy = dataclasses.replace(
                            source_policy,
                            pointer_only=True,
                            excerpt_bounded=True,
                            max_excerpt_chars=0,
                            max_excerpt_blocks=0,
                            bound_reason='Shared per-call excerpt limit reached across returned project selections.',
                        )
                    else:
                        item_chars = (
                            min(source_policy.max_excerpt_chars, remaining_total_chars)
                            if source_policy.max_excerpt_chars is not None
                            else remaining_total_chars
                        )
                        if remaining_total_blocks is not None:
                            item_blocks: int | None = (
                                min(source_policy.max_excerpt_blocks, remaining_total_blocks)
                                if source_policy.max_excerpt_blocks is not None
                                else remaining_total_blocks
                            )
                        else:
                            item_blocks = source_policy.max_excerpt_blocks
                        effective_policy = dataclasses.replace(
                            source_policy,
                            excerpt_bounded=True,
                            max_excerpt_chars=item_chars,
                            max_excerpt_blocks=item_blocks,
                        )
                bounded_sel = checkpoint.apply_selection_bounds(dict(raw_sel), effective_policy)
                ptr_only = bool(bounded_sel.get('pointer_only', effective_policy.pointer_only))
                if not ptr_only and isinstance(bounded_sel.get('quotation'), str):
                    if remaining_total_chars <= 0:
                        bounded_sel['quotation'] = ''
                        bounded_sel['bounded'] = True
                        ptr_only = True
                    else:
                        clipped_q, was_clipped = truncate_excerpt(bounded_sel['quotation'], remaining_total_chars)
                        bounded_sel['quotation'] = clipped_q
                        remaining_total_chars = max(0, remaining_total_chars - len(clipped_q))
                        if was_clipped:
                            bounded_sel['bounded'] = True
                    if remaining_total_blocks is not None and str(bounded_sel.get('quotation') or '').strip():
                        kept_ranges = bounded_sel.get('source_ranges')
                        if isinstance(kept_ranges, list) and kept_ranges:
                            used_blocks = len(kept_ranges)
                        else:
                            used_blocks = max(
                                1,
                                len([p for p in str(bounded_sel.get('quotation') or '').split('\n\n') if p.strip()]),
                            )
                        remaining_total_blocks = max(0, remaining_total_blocks - used_blocks)

                raw_loc = bounded_sel.get('locator') or bounded_sel.get('citation_locator')
                safe_loc = copy.deepcopy(dict(raw_loc)) if isinstance(raw_loc, Mapping) else raw_loc
                if isinstance(safe_loc, dict):
                    safe_loc.pop('evidence', None)
                safe_receipt = _strip_selection_side_wording(
                    bounded_sel.get('quotation_receipt'),
                    keep_quotation=False,
                )

                item_out: dict[str, Any] = {
                    'id': str(bounded_sel.get('id') or ''),
                    'work_id': wid,
                    'unit_id': str(bounded_sel.get('unit_id') or ''),
                    'work_title': str(bounded_sel.get('work_title') or ''),
                    'title': str(bounded_sel.get('title') or ''),
                    'created_at': str(bounded_sel.get('created_at') or ''),
                    'provenance': bounded_sel.get('provenance'),
                    'locator': safe_loc,
                    'quotation': '' if ptr_only else str(bounded_sel.get('quotation') or ''),
                    'pointer_only': ptr_only,
                    'source_permission': str(bounded_sel.get('source_permission') or source_policy.source_permission),
                    'bounded': bool(bounded_sel.get('bounded', True)),
                    'bound_reason': bounded_sel.get('bound_reason'),
                    'handle': bounded_sel.get('handle'),
                    'passage_pointer': bounded_sel.get('passage_pointer'),
                    'quotation_receipt': safe_receipt,
                }
                sanitized_items.append(item_out)

            payload_out: dict[str, Any] = {
                'project_id': project_id,
                'selection_count': len(sanitized_items),
                'requested_selection_id': requested_sel_id,
                'found': bool(sanitized_items) if requested_sel_id else True,
                'bounded': True,
                'selections': sanitized_items,
            }
            pointers = _extract_pointers_from_tool_result(tool_name, payload_out)
            pointer_only_count = sum(1 for item in sanitized_items if item.get('pointer_only'))
            wr_entry_id, wr_seq = _record_assistant_tool_work_record_entry(
                lib,
                project_id=project_id,
                actor=checkpoint.actor,
                action='project-selections',
                tool_name=tool_name,
                result=payload_out,
                context={'selection_id': requested_sel_id, 'limit': limit},
                pointers=pointers,
                chat_id=chat_id,
                parent_turn_id=parent_turn_id,
                request_id=request_id,
                step_number=step_number,
                pinned_record_in_work_record=pinned_record_in_work_record,
                pinned_work_record_generation=pinned_work_record_generation,
            )
            rec = {
                'step_number': step_number,
                'tool_name': tool_name,
                'call_id': tool_call.id,
                'status': 'completed',
                'status_line': status_line,
                'summary': (
                    f'Listed {len(sanitized_items)} project '
                    f'{("selection" if len(sanitized_items) == 1 else "selections")} '
                    f'({pointer_only_count} pointer-only).'
                ),
                'pointer_count': len(pointers),
                'work_record_entry_id': wr_entry_id,
                'work_record_seq': wr_seq,
            }
            return json.dumps(payload_out, ensure_ascii=False), rec, pointers, False, {}

        # TOOL_LIST_PROJECT_WORK_NOTES
        from ..outgoing_check import prepare_outgoing_text
        from ..work_record.hybrid import derive_work_notes
        from ..work_record.models import validate_work_note_category
        from ..work_records import work_record_store

        assert project_id is not None
        checkpoint.refresh_policy_state()
        checkpoint.enforce_project_policy('work-record')
        limit = _clean_int_arg(args, 'limit', default=20, minimum=1, maximum=50) or 20
        raw_cat = _clean_text_arg(args, 'category', required=False, max_len=40)
        category_filter = validate_work_note_category(raw_cat) if raw_cat is not None else None

        wr_store = work_record_store(lib)
        ver = wr_store.verify(project_id)
        if ver.entry_count > 0 and not ver.valid:
            first_msg = ver.issues[0].message if ver.issues else 'Hash-chain verification failed.'
            raise WorkRecordIntegrityError(
                f'Project work record failed integrity verification: {first_msg}',
                verification=ver,
            )
        entries = wr_store.entries(project_id) if ver.entry_count > 0 else []
        notes_state = derive_work_notes(entries)
        # Strictly confirmed author Work notes ONLY — never pending agent-dictated or dismissed notes.
        confirmed_all = list(notes_state.get('confirmed') or [])
        excluded_unconfirmed = len(notes_state.get('pending') or [])
        if category_filter is not None:
            confirmed_filtered = [n for n in confirmed_all if n.get('note_category') == category_filter]
        else:
            confirmed_filtered = confirmed_all
        confirmed_sorted = sorted(
            confirmed_filtered,
            key=lambda n: int(n.get('latest_seq') or 0),
            reverse=True,
        )
        selected_notes = confirmed_sorted[:limit]

        cur_ph = max(1, int(next_placeholder_number))
        total_withheld_quotes = 0
        checked_notes: list[dict[str, Any]] = []
        record_outgoing_events = bool(pinned_record_in_work_record is True)
        proj_require_local = bool(
            checkpoint.project is not None and checkpoint.effective_restrictions.get('require_local_only')
        )

        for note in selected_notes:
            note_id = str(note.get('note_id') or '')
            raw_text = str(note.get('text') or '')
            raw_source = str(note.get('source') or '')

            prep_text = prepare_outgoing_text(
                lib,
                text=raw_text,
                input_kind='work_note',
                decision='withhold',
                project_id=project_id,
                record_events=record_outgoing_events,
                request_id=stable('ogcwn', request_id, str(step_number), note_id, 'text'),
                producer=RESEARCH_TOOL_PRODUCER,
                min_placeholder_number=cur_ph,
                include_all_works=proj_require_local,
            )
            cov_t = prep_text['check'].get('coverage') if isinstance(prep_text.get('check'), Mapping) else {}
            if (
                cov_t.get('incomplete')
                or int(cov_t.get('unindexed_local_only_work_count') or 0) > 0
                or int(cov_t.get('stale_local_only_work_count') or 0) > 0
                or (cov_t.get('index_available') is False and int(cov_t.get('local_only_work_count') or 0) > 0)
            ):
                raise OutgoingCheckPermissionError(
                    'Cannot send confirmed Work notes because one or more restricted sources are not '
                    'indexed or up to date for outgoing-text verification.'
                )
            withheld_here = int(prep_text.get('withheld_count') or 0)
            prepared_note_text = str(prep_text.get('prepared_text') or '')
            cur_ph = max(
                cur_ph + withheld_here,
                _next_placeholder_number_from_text(prepared_note_text),
            )
            safe_source = ''
            if raw_source.strip():
                prep_src = prepare_outgoing_text(
                    lib,
                    text=raw_source,
                    input_kind='work_note',
                    decision='withhold',
                    project_id=project_id,
                    record_events=record_outgoing_events,
                    request_id=stable('ogcwn', request_id, str(step_number), note_id, 'source'),
                    producer=RESEARCH_TOOL_PRODUCER,
                    min_placeholder_number=cur_ph,
                    include_all_works=proj_require_local,
                )
                cov_s = prep_src['check'].get('coverage') if isinstance(prep_src.get('check'), Mapping) else {}
                if (
                    cov_s.get('incomplete')
                    or int(cov_s.get('unindexed_local_only_work_count') or 0) > 0
                    or int(cov_s.get('stale_local_only_work_count') or 0) > 0
                    or (cov_s.get('index_available') is False and int(cov_s.get('local_only_work_count') or 0) > 0)
                ):
                    raise OutgoingCheckPermissionError(
                        'Cannot send confirmed Work notes because one or more restricted sources are not '
                        'indexed or up to date for outgoing-text verification.'
                    )
                src_wh = int(prep_src.get('withheld_count') or 0)
                withheld_here += src_wh
                safe_source = str(prep_src.get('prepared_text') or '')
                cur_ph = max(
                    cur_ph + src_wh,
                    _next_placeholder_number_from_text(safe_source),
                )

            total_withheld_quotes += withheld_here
            checked_notes.append({
                'note_id': note_id,
                'status': 'confirmed',
                'attribution': str(note.get('attribution') or 'attested by author'),
                'note_date': str(note.get('note_date') or ''),
                'note_category': str(note.get('note_category') or ''),
                'note_category_label': str(note.get('note_category_label') or ''),
                'text': prepared_note_text,
                'source': safe_source,
                'confirmed_at': note.get('confirmed_at'),
                'withheld_quote_count': withheld_here,
            })

        payload_out = {
            'project_id': project_id,
            'confirmed_only': True,
            'total_confirmed_count': len(confirmed_filtered),
            'returned_count': len(checked_notes),
            'truncated': len(confirmed_filtered) > len(checked_notes),
            'excluded_unconfirmed_count': excluded_unconfirmed,
            'withheld_quote_count': total_withheld_quotes,
            'category_filter': category_filter,
            'work_notes': checked_notes,
            'note': (
                'Only author-confirmed Work notes are included; pending agent-dictated notes and '
                'dismissed notes are never returned as confirmed work. Local only quotations matched '
                'by the outgoing-text check are withheld as placeholders.'
            ),
        }
        wr_entry_id, wr_seq = _record_assistant_tool_work_record_entry(
            lib,
            project_id=project_id,
            actor=checkpoint.actor,
            action='project-work-notes',
            tool_name=tool_name,
            result=payload_out,
            context={'category': category_filter, 'limit': limit},
            pointers=[],
            chat_id=chat_id,
            parent_turn_id=parent_turn_id,
            request_id=request_id,
            step_number=step_number,
            pinned_record_in_work_record=pinned_record_in_work_record,
            pinned_work_record_generation=pinned_work_record_generation,
        )
        rec = {
            'step_number': step_number,
            'tool_name': tool_name,
            'call_id': tool_call.id,
            'status': 'completed',
            'status_line': status_line,
            'summary': (
                f'Read {len(checked_notes)} confirmed project Work '
                f'{("note" if len(checked_notes) == 1 else "notes")}'
                + (
                    f' ({total_withheld_quotes} Local only quote'
                    f'{"" if total_withheld_quotes == 1 else "s"} withheld).'
                    if total_withheld_quotes
                    else '.'
                )
            ),
            'pointer_count': 0,
            'work_record_entry_id': wr_entry_id,
            'work_record_seq': wr_seq,
        }
        return (
            json.dumps(payload_out, ensure_ascii=False),
            rec,
            [],
            False,
            {'next_placeholder_number': cur_ph},
        )

    except PolicyRefusalError as exc:
        ref = exc.refusal if isinstance(getattr(exc, 'refusal', None), Mapping) else {}
        rule = str(ref.get('rule') or '')
        scope = str(ref.get('scope') or 'project_policy')
        policy_source = str(ref.get('policy_source') or 'project')
        explanation = str(ref.get('explanation') or str(exc))
        override_allowed = bool(ref.get('override_allowed', False))
        wr_entry_id = ref.get('work_record_entry_id')
        refusal_payload = {
            'refused': True,
            'rule': rule,
            'scope': scope,
            'policy_source': policy_source,
            'message': explanation,
            'override_allowed': override_allowed,
        }
        rec = {
            'step_number': step_number,
            'tool_name': tool_name,
            'call_id': tool_call.id,
            'status': 'refused',
            'status_line': status_line,
            'summary': f'Refused by policy ({rule}): {_clip_line(explanation, 220)}',
            'mode': (
                str(args.get('mode') or 'exact').strip().lower()
                if tool_name == TOOL_SEARCH_LIBRARY
                else None
            ),
            'semantic_active': False if tool_name == TOOL_SEARCH_LIBRARY else None,
            'rule': rule or None,
            'policy_source': policy_source or None,
            'pointer_count': 0,
            'work_record_entry_id': str(wr_entry_id) if wr_entry_id else None,
            'work_record_seq': None,
        }
        abort_all_ai = rule == 'forbid_all_ai'
        return json.dumps(refusal_payload, ensure_ascii=False), rec, [], abort_all_ai, {}

    except (PolicyStateError, PolicyConfigurationError, OutgoingCheckPermissionError, WorkRecordIntegrityError):
        raise

    except (ValueError, KeyError, PaidRequestsDisabledError) as exc:
        err_payload = {
            'error': str(exc),
            'code': 'tool_error',
        }
        rec = {
            'step_number': step_number,
            'tool_name': tool_name,
            'call_id': tool_call.id,
            'status': 'error',
            'status_line': status_line,
            'summary': f'Tool error: {_clip_line(str(exc), 220)}',
            'mode': (
                str(args.get('mode') or 'exact').strip().lower()
                if tool_name == TOOL_SEARCH_LIBRARY
                else None
            ),
            'semantic_active': False if tool_name == TOOL_SEARCH_LIBRARY else None,
            'pointer_count': 0,
            'work_record_entry_id': None,
            'work_record_seq': None,
        }
        return json.dumps(err_payload, ensure_ascii=False), rec, [], False, {}
    finally:
        checkpoint.set_refusal_context(None)


def serialize_chat_messages(messages: Sequence[ChatMessage]) -> list[dict[str, Any]]:
    """Serialize provider-safe ``ChatMessage`` history for durable step-cap continuation."""
    out: list[dict[str, Any]] = []
    for msg in messages:
        entry: dict[str, Any] = {
            'role': msg.role,
            'content': msg.content,
        }
        if msg.tool_calls:
            entry['tool_calls'] = [
                {
                    'id': tc.id,
                    'name': tc.name,
                    'arguments': tc.arguments,
                    'raw_arguments': tc.raw_arguments,
                }
                for tc in msg.tool_calls
            ]
        if msg.tool_call_id is not None:
            entry['tool_call_id'] = msg.tool_call_id
        if msg.tool_name is not None:
            entry['tool_name'] = msg.tool_name
        if msg.continuation_items:
            entry['continuation_items'] = [
                {
                    'provider': item.provider,
                    'payload': item.payload,
                    'after_tool_call_id': item.after_tool_call_id,
                }
                for item in msg.continuation_items
            ]
        out.append(entry)
    return out


def deserialize_chat_messages(raw_messages: Any) -> list[ChatMessage]:
    """Reconstruct ``ChatMessage`` sequence from persisted step-cap continuation state."""
    if not isinstance(raw_messages, list) or not raw_messages:
        raise ValueError('Serialized continuation messages must be a non-empty list.')
    out: list[ChatMessage] = []
    for item in raw_messages:
        if not isinstance(item, Mapping):
            raise ValueError('Serialized continuation message must be a JSON object.')
        tcs: list[ToolCall] = []
        for raw_tc in item.get('tool_calls') or []:
            if not isinstance(raw_tc, Mapping):
                raise ValueError('Serialized tool call must be a JSON object.')
            tcs.append(
                ToolCall(
                    id=str(raw_tc['id']),
                    name=str(raw_tc['name']),
                    arguments=dict(raw_tc.get('arguments') or {}),
                    raw_arguments=str(raw_tc.get('raw_arguments') or ''),
                )
            )
        conts: list[ProviderContinuationItem] = []
        for raw_cont in item.get('continuation_items') or []:
            if not isinstance(raw_cont, Mapping):
                raise ValueError('Serialized continuation item must be a JSON object.')
            conts.append(
                ProviderContinuationItem(
                    provider=str(raw_cont['provider']),
                    payload=dict(raw_cont.get('payload') or {}),
                    after_tool_call_id=(
                        str(raw_cont['after_tool_call_id'])
                        if raw_cont.get('after_tool_call_id') is not None
                        else None
                    ),
                )
            )
        out.append(
            ChatMessage(
                role=item['role'],  # type: ignore[arg-type]
                content=str(item.get('content') or ''),
                tool_calls=tuple(tcs),
                tool_call_id=str(item['tool_call_id']) if item.get('tool_call_id') is not None else None,
                tool_name=str(item['tool_name']) if item.get('tool_name') is not None else None,
                continuation_items=tuple(conts),
            )
        )
    return out


def serialize_tool_calls(calls: Sequence[ToolCall]) -> list[dict[str, Any]]:
    return [
        {
            'id': tc.id,
            'name': tc.name,
            'arguments': tc.arguments,
            'raw_arguments': tc.raw_arguments,
        }
        for tc in calls
    ]


def deserialize_tool_calls(raw_calls: Any) -> list[ToolCall]:
    if not isinstance(raw_calls, list):
        raise ValueError('Serialized pending tool calls must be a list.')
    out: list[ToolCall] = []
    for raw_tc in raw_calls:
        if not isinstance(raw_tc, Mapping):
            raise ValueError('Serialized pending tool call must be a JSON object.')
        out.append(
            ToolCall(
                id=str(raw_tc['id']),
                name=str(raw_tc['name']),
                arguments=dict(raw_tc.get('arguments') or {}),
                raw_arguments=str(raw_tc.get('raw_arguments') or ''),
            )
        )
    return out


_WORDING_PAYLOAD_KEYS: frozenset[str] = frozenset({
    'excerpt',
    'snippet',
    'text',
    'quotation',
    'blocks',
    'passages',
    'context_before',
    'context_after',
})


def _payload_item_has_wording(item: Mapping[str, Any]) -> bool:
    if item.get('pointer_only') is False:
        return True
    for k in _WORDING_PAYLOAD_KEYS:
        val = item.get(k)
        if isinstance(val, str) and val.strip():
            return True
        if isinstance(val, list) and len(val) > 0:
            return True
    return False


def _work_id_from_item(item: Mapping[str, Any]) -> str:
    direct_wid = item.get('work_id')
    if isinstance(direct_wid, str) and direct_wid.strip():
        return direct_wid.strip()
    si = item.get('source_identity')
    if isinstance(si, Mapping) and isinstance(si.get('work_id'), str) and si['work_id'].strip():
        return si['work_id'].strip()
    ptr = item.get('passage_pointer')
    if isinstance(ptr, Mapping):
        src = ptr.get('source')
        if isinstance(src, Mapping) and isinstance(src.get('work_id'), str) and src['work_id'].strip():
            return src['work_id'].strip()
    for nested_key in ('passage', 'unit', 'work'):
        nested = item.get(nested_key)
        if isinstance(nested, Mapping):
            wid = nested.get('work_id') or nested.get('id')
            if isinstance(wid, str) and wid.strip():
                return wid.strip()
    return ''


def _extract_wording_source_work_ids(
    tool_name: str,
    payload: Mapping[str, Any],
) -> tuple[list[str], bool]:
    """Return ``(work_ids, has_unattributed_wording)`` for any wording-bearing tool output."""
    if payload.get('refused') is True or payload.get('stopped_at_step_cap') is True or 'error' in payload:
        return [], False
    if tool_name == TOOL_SUGGEST_SELECTION or payload.get('suggested') is True:
        return [], False
    if tool_name == TOOL_LIST_PROJECT_WORK_NOTES or 'work_notes' in payload:
        return [], False

    work_ids: list[str] = []
    seen: set[str] = set()
    unattributed = False

    def _record(wid: str) -> None:
        nonlocal unattributed
        if wid:
            if wid not in seen:
                seen.add(wid)
                work_ids.append(wid)
        else:
            unattributed = True

    if tool_name == TOOL_LIST_PROJECT_SELECTIONS or 'selections' in payload:
        for sel in payload.get('selections') or []:
            if isinstance(sel, Mapping) and _payload_item_has_wording(sel):
                _record(_work_id_from_item(sel))
        return work_ids, unattributed

    if tool_name == TOOL_SEARCH_LIBRARY or ('direct' in payload or 'connections' in payload):
        for group_key in ('direct', 'connections'):
            for hit in payload.get(group_key) or []:
                if isinstance(hit, Mapping) and _payload_item_has_wording(hit):
                    _record(_work_id_from_item(hit))
        return work_ids, unattributed

    if tool_name == TOOL_LOOKUP_SCRIPTURE_PASSAGE or 'books' in payload:
        for book_entry in payload.get('books') or []:
            if not isinstance(book_entry, Mapping):
                continue
            b_wid = str(book_entry.get('work_id') or '').strip()
            for match in book_entry.get('matches') or []:
                if isinstance(match, Mapping) and _payload_item_has_wording(match):
                    _record(_work_id_from_item(match) or b_wid)
        return work_ids, unattributed

    if tool_name == TOOL_GET_BOOK_CONTENTS or 'nodes' in payload:
        # Outline headings are withheld for Local only sources when pointer_only=True; if an
        # external_allowed outline was cached and the source later flips to Local only, fail closed.
        if payload.get('pointer_only') is False or _payload_item_has_wording(payload):
            _record(_work_id_from_item(payload))
        return work_ids, unattributed

    if _payload_item_has_wording(payload):
        _record(_work_id_from_item(payload))
    return work_ids, unattributed


def _extract_wording_work_ids_from_messages(
    messages: Sequence[ChatMessage],
) -> tuple[list[str], bool]:
    """Inspect cached ``role='tool'`` messages for any wording-bearing source ``work_id``s."""
    work_ids: list[str] = []
    seen: set[str] = set()
    unattributed = False
    for msg in messages:
        if msg.role != 'tool' or not msg.content or not msg.content.strip():
            continue
        try:
            parsed = json.loads(msg.content)
        except ValueError:
            unattributed = True
            continue
        if not isinstance(parsed, Mapping):
            unattributed = True
            continue
        wids, item_unattr = _extract_wording_source_work_ids(msg.tool_name or '', parsed)
        if item_unattr:
            unattributed = True
        for wid in wids:
            if wid not in seen:
                seen.add(wid)
                work_ids.append(wid)
    return work_ids, unattributed


def _extract_cached_work_note_texts_from_messages(
    messages: Sequence[ChatMessage],
) -> tuple[list[str], bool]:
    """Extract cached ``list_project_work_notes`` text/source strings for live outgoing re-check."""
    texts: list[str] = []
    malformed = False
    for msg in messages:
        if msg.role != 'tool' or not msg.content or not msg.content.strip():
            continue
        try:
            parsed = json.loads(msg.content)
        except ValueError:
            continue
        if not isinstance(parsed, Mapping):
            continue
        if parsed.get('refused') is True or parsed.get('stopped_at_step_cap') is True or 'error' in parsed:
            continue
        if msg.tool_name != TOOL_LIST_PROJECT_WORK_NOTES and 'work_notes' not in parsed:
            continue
        raw_notes = parsed.get('work_notes')
        if not isinstance(raw_notes, list):
            malformed = True
            continue
        for item in raw_notes:
            if not isinstance(item, Mapping):
                malformed = True
                continue
            for field in ('text', 'source'):
                val = item.get(field)
                if val is not None and not isinstance(val, str):
                    malformed = True
                elif isinstance(val, str) and val.strip():
                    texts.append(val)
    return texts, malformed


def assert_wording_sources_still_allowed(
    lib: Any,
    wording_work_ids: Sequence[str] = (),
    *,
    messages: Sequence[ChatMessage] | None = None,
    project_id: str | None = None,
) -> None:
    """Fail closed before replaying cached wording-bearing tool results if source permissions
    or project ``require_local_only`` narrowed since the tool call ran (Invariant 5)."""
    from ..outgoing_check import OutgoingCheckPermissionError, check_outgoing_text
    from .chat import PrivateChatConflictError

    all_wids: list[str] = []
    seen: set[str] = set()
    for raw_wid in wording_work_ids:
        if isinstance(raw_wid, str) and raw_wid.strip() and raw_wid.strip() not in seen:
            seen.add(raw_wid.strip())
            all_wids.append(raw_wid.strip())
    unattributed = False
    cached_work_note_texts: list[str] = []
    notes_malformed = False
    if messages:
        msg_wids, unattributed = _extract_wording_work_ids_from_messages(messages)
        for wid in msg_wids:
            if wid not in seen:
                seen.add(wid)
                all_wids.append(wid)
        cached_work_note_texts, notes_malformed = _extract_cached_work_note_texts_from_messages(messages)

    if unattributed or notes_malformed:
        raise PrivateChatConflictError(
            'Cached library tool results could not be verified against current Local only permissions. '
            'Choose Stop here and send a new message so no Local only text leaves this computer.',
            code='local_only_changed_during_pause',
        )
    if not all_wids and not cached_work_note_texts:
        return

    project_require_local_only = False
    if project_id is not None:
        from ..projects import get_project

        try:
            proj = get_project(lib, project_id)
        except (KeyError, ValueError) as exc:
            raise PolicyStateError(f'Could not verify current project AI policy: {exc}') from None
        restrictions = proj.get('effective_ai_policy_restrictions')
        if isinstance(restrictions, Mapping) and restrictions.get('require_local_only'):
            project_require_local_only = True
            if all_wids:
                raise PrivateChatConflictError(
                    'This project’s AI policy now enforces Local only handling (require_local_only). '
                    'Choose Stop here and send a new message so no cached source wording leaves this computer.',
                    code='local_only_changed_during_pause',
                )

    for wid in all_wids:
        try:
            perm_info = lib.ai_permission(wid)
        except Exception as exc:
            raise PolicyStateError(
                f'Could not verify current AI permission for source {wid!r}: {exc}'
            ) from None
        effective_perm = (
            str(perm_info.get('permission') or '')
            if isinstance(perm_info, Mapping)
            else str(perm_info or '')
        )
        if effective_perm != 'external_allowed':
            raise PrivateChatConflictError(
                'A source read during earlier research steps is now marked Local only. '
                'Choose Stop here and send a new message so no Local only text leaves this computer.',
                code='local_only_changed_during_pause',
            )

    for snippet in cached_work_note_texts:
        try:
            chk = check_outgoing_text(
                lib,
                text=snippet,
                input_kind='work_note',
                include_all_works=project_require_local_only,
            )
        except OutgoingCheckPermissionError as exc:
            raise PolicyStateError(str(exc)) from None
        cov = chk.get('coverage') if isinstance(chk.get('coverage'), Mapping) else {}
        if (
            int(chk.get('match_count') or 0) > 0
            or cov.get('incomplete')
            or int(cov.get('unindexed_local_only_work_count') or 0) > 0
            or int(cov.get('stale_local_only_work_count') or 0) > 0
            or (cov.get('index_available') is False and int(cov.get('local_only_work_count') or 0) > 0)
        ):
            raise PrivateChatConflictError(
                'Cached confirmed Work notes now match a Local only source or project Local only policy. '
                'Choose Stop here and send a new message so no restricted text leaves this computer.',
                code='local_only_changed_during_pause',
            )


def run_research_tool_loop(
    lib: Any,
    *,
    chat_id: str,
    project_id: str | None,
    parent_turn_id: str | None,
    request_id: str,
    budget_request_id: str,
    provider_id: str,
    requested_model_id: str,
    level_label: str,
    target_level: str,
    system_prompt: str,
    max_output_tokens: int,
    messages: list[ChatMessage],
    pending_tool_calls: list[ToolCall],
    step_cap: ToolStepCap,
    provider_adapter: ProviderAdapter,
    secret: str,
    cfg: Mapping[str, Any],
    active_settings_model: Any,
    active_budget: AssistantBudget,
    dispatch_fn: Callable[..., Iterator[dict[str, Any] | tuple[str, CompletionResponse]]],
    active_req: Any,
    is_cancelled: Callable[[], bool],
    stream: bool,
    streamed_parts: list[str],
    check_project_policy_before_round: Callable[[], None] | None = None,
    record_forbid_all_ai_refusal: Callable[[Mapping[str, Any]], None] | None = None,
    extra_tools: tuple[ToolDefinition, ...] = (),
    outbound_policy: Mapping[str, Any] | None = None,
    prior_declines: Sequence[Mapping[str, Any]] = (),
    initial_reservation: AssistantBudgetReservation | None = None,
    initial_pricing: ResolvedRequestPricing | None = None,
    starting_round: int = 0,
    finish_without_more_tools: bool = False,
    prior_tool_calls: Sequence[Mapping[str, Any]] = (),
    prior_pointers: Sequence[Mapping[str, Any]] = (),
    prior_suggested_selections: Sequence[Mapping[str, Any]] = (),
    prior_citation_drafts: Sequence[Mapping[str, Any]] = (),
    prior_wording_work_ids: Sequence[str] = (),
    prior_usage: TokenUsage | None = None,
    prior_cost_usd: Decimal = Decimal('0'),
    prior_cost_bases: Sequence[str] = (),
    pinned_record_in_work_record: bool | None = None,
    pinned_work_record_generation: int | None = None,
    on_active_reservation_change: Callable[
        [AssistantBudgetReservation | None, ResolvedRequestPricing | None], None
    ] | None = None,
    on_state_checkpoint: Callable[[dict[str, Any]], None] | None = None,
) -> Iterator[dict[str, Any] | tuple[str, dict[str, Any]]]:
    """Run or resume the multi-step pointer-only research tool loop.

    Yields status/tool_step/tool_result/delta UI events, and concludes by yielding
    either ``('__completed__', outcome_dict)`` or ``('__ask_to_continue__', pause_dict)``.
    """
    state_dir = Path(lib.state)
    provider_display = (
        get_provider_info(provider_id).display_name
        if provider_id in ('openai', 'claude', 'gemini')
        else provider_id
    )
    log_refusals = bool(
        project_id is not None and pinned_record_in_work_record is not False
    )
    checkpoint = resolve_in_app_checkpoint(
        lib,
        project_id=project_id,
        agent_name=f'Reading Room Assistant ({provider_display})',
        actor_id=f'assistant_{provider_id}',
        producer=RESEARCH_TOOL_PRODUCER,
        log_refusals=log_refusals,
        persist_pointers=True,
    )

    working_messages: list[ChatMessage] = list(messages)
    pending_calls: list[ToolCall] = list(pending_tool_calls)
    recorded_tool_calls: list[dict[str, Any]] = [dict(t) for t in prior_tool_calls]
    recorded_declines: list[dict[str, Any]] = [dict(d) for d in prior_declines]
    seen_decline_rules: set[str] = {
        str(d.get('rule') or '') for d in recorded_declines if isinstance(d.get('rule'), str) and d.get('rule')
    }
    decline_only_rounds_used = 0
    last_decline_fallback_text = ''
    collected_pointers: list[dict[str, Any]] = merge_pointer_records(
        [],
        prior_pointers,
        limit=MAX_COLLECTED_POINTERS_IN_LOOP,
    )
    collected_suggestions: list[dict[str, Any]] = [
        dict(s) for s in prior_suggested_selections if isinstance(s, Mapping)
    ][:MAX_SUGGESTED_SELECTIONS_PER_TURN]
    collected_citation_drafts: list[dict[str, Any]] = [
        dict(c) for c in prior_citation_drafts if isinstance(c, Mapping)
    ][:MAX_CITATION_DRAFTS_PER_TURN]
    next_placeholder_number = _next_placeholder_number_from_messages(working_messages)
    wording_work_ids: set[str] = {
        str(wid).strip() for wid in prior_wording_work_ids if isinstance(wid, str) and wid.strip()
    }
    msg_init_wids, _ = _extract_wording_work_ids_from_messages(working_messages)
    wording_work_ids.update(msg_init_wids)
    total_usage = prior_usage or TokenUsage(
        input_tokens=0, output_tokens=0, total_tokens=0, complete=True
    )
    total_cost_usd = Decimal(prior_cost_usd)
    cost_bases: list[str] = list(prior_cost_bases)
    last_settlement: AssistantBudgetSettlement | None = None
    last_reported_model = requested_model_id
    round_index = int(starting_round)
    next_initial_res = initial_reservation
    next_initial_pricing = initial_pricing

    def _maybe_record_deferred_forbid_all_ai(exc: BaseException) -> None:
        proj_obj = getattr(exc, '_forbid_all_ai_refusal_project', None)
        if proj_obj is not None and record_forbid_all_ai_refusal is not None:
            setattr(exc, '_forbid_all_ai_refusal_project', None)
            record_forbid_all_ai_refusal(proj_obj)

    def _set_active_res(
        res: AssistantBudgetReservation | None,
        prc: ResolvedRequestPricing | None,
    ) -> None:
        if on_active_reservation_change is not None:
            on_active_reservation_change(res, prc)

    def _settle_round(
        res: AssistantBudgetReservation,
        prc: ResolvedRequestPricing,
        *,
        action: Literal['settle', 'release', 'uncertain'],
        usage: TokenUsage | None = None,
        cost_basis: Any = 'uncertain_error',
        note: str = '',
    ) -> AssistantBudgetSettlement:
        if action == 'settle' and usage is not None:
            out = active_budget.settle(res, prc, usage)
        elif action == 'release':
            out = active_budget.release(res, cost_basis=cost_basis, note=note)
        else:
            out = active_budget.mark_uncertain(res, cost_basis=cost_basis, note=note)
        _set_active_res(None, None)
        return out

    def _attach_accumulated(exc: BaseException) -> BaseException:
        setattr(exc, 'accumulated_tool_calls', list(recorded_tool_calls))
        setattr(exc, 'accumulated_pointers', list(collected_pointers))
        setattr(exc, 'accumulated_suggested_selections', list(collected_suggestions))
        setattr(exc, 'accumulated_citation_drafts', list(collected_citation_drafts))
        setattr(exc, 'accumulated_declines', list(recorded_declines))
        setattr(exc, 'accumulated_usage', total_usage)
        setattr(exc, 'accumulated_cost_usd', format(total_cost_usd, 'f') if cost_bases else None)
        setattr(exc, 'accumulated_cost_basis', _combine_cost_basis(cost_bases))
        setattr(exc, 'last_settlement', last_settlement)
        return exc

    def _emit_checkpoint() -> None:
        if on_state_checkpoint is None:
            return
        try:
            on_state_checkpoint(
                {
                    'tool_calls': [dict(t) for t in recorded_tool_calls],
                    'passage_pointers': [dict(p) for p in collected_pointers],
                    'suggested_selections': [dict(s) for s in collected_suggestions],
                    'citation_drafts': [dict(c) for c in collected_citation_drafts],
                    'policy_declines': [dict(d) for d in recorded_declines],
                    'usage': total_usage.to_dict() if total_usage.total_tokens > 0 else None,
                    'cost_usd': format(total_cost_usd, 'f') if cost_bases else None,
                    'cost_basis': _combine_cost_basis(cost_bases),
                    'reported_model': last_reported_model,
                    'provider_round': round_index,
                }
            )
        except BaseException as exc:
            raise _attach_accumulated(exc)

    def _build_loop_state_payload(
        remaining_calls: list[ToolCall],
        *,
        pause_reason: str = 'step_cap',
    ) -> dict[str, Any]:
        return {
            'messages': serialize_chat_messages(working_messages),
            'pending_tool_calls': serialize_tool_calls(remaining_calls),
            'step_cap': step_cap.to_dict(),
            'tool_calls': recorded_tool_calls[-MAX_RECORDED_TOOL_CALLS_PER_TURN:],
            'passage_pointers': collected_pointers[:MAX_COLLECTED_POINTERS_IN_LOOP],
            'suggested_selections': collected_suggestions[:MAX_SUGGESTED_SELECTIONS_PER_TURN],
            'citation_drafts': collected_citation_drafts[:MAX_CITATION_DRAFTS_PER_TURN],
            'policy_declines': list(recorded_declines),
            'wording_source_work_ids': sorted(wording_work_ids),
            'usage_totals': total_usage.to_dict(),
            'cost_usd_total': format(total_cost_usd, 'f'),
            'cost_bases': cost_bases,
            'provider_round': round_index,
            'reported_model': last_reported_model,
            'pause_reason': pause_reason,
        }

    # If the user chose "Answer with what you have" at a step-cap pause, close any
    # unexecuted pending tool calls with a clear non-executing notice before one final reply.
    if finish_without_more_tools and pending_calls:
        for tc in pending_calls:
            working_messages.append(
                ChatMessage(
                    role='tool',
                    content=json.dumps(
                        {
                            'stopped_at_step_cap': True,
                            'message': (
                                'The author stopped additional library tool calls at the step cap and '
                                'asked you to answer now using only the sources already gathered.'
                            ),
                        },
                        ensure_ascii=False,
                    ),
                    tool_call_id=tc.id,
                    tool_name=tc.name,
                )
            )
        pending_calls = []

    while True:
        # Phase A: execute any pending tool calls from the latest assistant message.
        if pending_calls:
            idx = 0
            while idx < len(pending_calls):
                tc = pending_calls[idx]
                if is_cancelled():
                    raise _attach_accumulated(
                        ChatRequestCancelledError(
                            'Stopped while running library research tools.',
                            dispatched=True,
                            partial_text=''.join(streamed_parts),
                            usage=total_usage if (total_usage.total_tokens > 0 and total_usage.complete) else None,
                            reported_model=last_reported_model,
                        )
                    )

                if outbound_policy is not None:
                    from .chat_policy import (
                        DECLINE_ACTIVITY_TOOL_NAME,
                        validate_activity_decline_tool_call,
                    )

                    if tc.name == DECLINE_ACTIVITY_TOOL_NAME:
                        decline_rec, decline_payload = validate_activity_decline_tool_call(tc, outbound_policy)
                        if decline_rec is not None:
                            rule_key = str(decline_rec['rule'])
                            if rule_key not in seen_decline_rules:
                                seen_decline_rules.add(rule_key)
                                recorded_declines.append(decline_rec)
                            else:
                                decline_payload = {**decline_payload, 'duplicate': True}
                        working_messages.append(
                            ChatMessage(
                                role='tool',
                                content=json.dumps(decline_payload, ensure_ascii=False),
                                tool_call_id=tc.id,
                                tool_name=tc.name,
                            )
                        )
                        idx += 1
                        continue

                decision: StepCapDecision = step_cap.check_next_step()
                if decision.ask_to_continue:
                    remaining_calls = pending_calls[idx:]
                    yield (
                        '__ask_to_continue__',
                        {
                            'decision': format_step_cap_decision(decision),
                            'step_cap': step_cap.to_dict(),
                            'tool_calls': list(recorded_tool_calls),
                            'passage_pointers': list(collected_pointers),
                            'suggested_selections': list(collected_suggestions),
                            'citation_drafts': list(collected_citation_drafts),
                            'usage': total_usage.to_dict(),
                            'cost_usd': format(total_cost_usd, 'f') if cost_bases else None,
                            'cost_basis': _combine_cost_basis(cost_bases),
                            'settlement': last_settlement,
                            'reported_model': last_reported_model,
                            'continuation_state': _build_loop_state_payload(remaining_calls),
                        },
                    )
                    return

                try:
                    status_line = tool_step_status_line(lib, tc.name, tc.arguments, checkpoint=checkpoint)
                except BaseException as exc:
                    raise _attach_accumulated(exc)
                step_num = decision.next_step_number
                yield {
                    'type': 'tool_step',
                    'stage': 'tool_call',
                    'step_number': step_num,
                    'step_limit': decision.step_limit,
                    'active_ceiling': decision.active_ceiling,
                    'tool_name': tc.name,
                    'message': status_line,
                    'request_id': request_id,
                }
                step_cap.record_step(tc.name, summary=status_line)

                if tc.name == TOOL_SUGGEST_SELECTION and len(collected_suggestions) >= MAX_SUGGESTED_SELECTIONS_PER_TURN:
                    cap_msg = (
                        f'Reached the limit of {MAX_SUGGESTED_SELECTIONS_PER_TURN} suggested selections for this turn. '
                        'Let the author review the existing suggestions first.'
                    )
                    tool_json = json.dumps(
                        {
                            'error': cap_msg,
                            'cap_reached': True,
                            'limit': MAX_SUGGESTED_SELECTIONS_PER_TURN,
                            'selection_created': False,
                        },
                        ensure_ascii=False,
                    )
                    tool_rec = {
                        'step_number': step_num,
                        'tool_name': tc.name,
                        'call_id': tc.id,
                        'status': 'error',
                        'status_line': status_line,
                        'summary': cap_msg,
                        'pointer_count': 0,
                        'work_record_entry_id': None,
                        'work_record_seq': None,
                    }
                    extracted_ptrs = []
                    abort_forbid_all = False
                    extra_items = {}
                elif tc.name == TOOL_DRAFT_CITATION and len(collected_citation_drafts) >= MAX_CITATION_DRAFTS_PER_TURN:
                    cap_msg = (
                        f'Reached the limit of {MAX_CITATION_DRAFTS_PER_TURN} citation drafts for this turn. '
                        'Let the author review the existing citation drafts first.'
                    )
                    tool_json = json.dumps(
                        {
                            'error': cap_msg,
                            'cap_reached': True,
                            'limit': MAX_CITATION_DRAFTS_PER_TURN,
                        },
                        ensure_ascii=False,
                    )
                    tool_rec = {
                        'step_number': step_num,
                        'tool_name': tc.name,
                        'call_id': tc.id,
                        'status': 'error',
                        'status_line': status_line,
                        'summary': cap_msg,
                        'pointer_count': 0,
                        'work_record_entry_id': None,
                        'work_record_seq': None,
                    }
                    extracted_ptrs = []
                    abort_forbid_all = False
                    extra_items = {}
                else:
                    try:
                        tool_json, tool_rec, extracted_ptrs, abort_forbid_all, extra_items = execute_research_tool(
                            lib,
                            checkpoint,
                            tc,
                            chat_id=chat_id,
                            parent_turn_id=parent_turn_id,
                            request_id=request_id,
                            step_number=step_num,
                            status_line=status_line,
                            project_id=project_id,
                            pinned_record_in_work_record=pinned_record_in_work_record,
                            pinned_work_record_generation=pinned_work_record_generation,
                            next_placeholder_number=next_placeholder_number,
                            provider_id=provider_id,
                            model_id=last_reported_model,
                        )
                    except BaseException as exc:
                        raise _attach_accumulated(exc)
                recorded_tool_calls.append(tool_rec)
                if extracted_ptrs:
                    collected_pointers = merge_pointer_records(
                        collected_pointers,
                        extracted_ptrs,
                        limit=MAX_COLLECTED_POINTERS_IN_LOOP,
                    )
                if isinstance(extra_items.get('suggested_selection'), Mapping):
                    if len(collected_suggestions) < MAX_SUGGESTED_SELECTIONS_PER_TURN:
                        collected_suggestions.append(dict(extra_items['suggested_selection']))
                if isinstance(extra_items.get('citation_draft'), Mapping):
                    if len(collected_citation_drafts) < MAX_CITATION_DRAFTS_PER_TURN:
                        collected_citation_drafts.append(dict(extra_items['citation_draft']))
                if isinstance(extra_items.get('next_placeholder_number'), int):
                    next_placeholder_number = max(
                        next_placeholder_number,
                        int(extra_items['next_placeholder_number']),
                    )
                try:
                    parsed_tool_out = json.loads(tool_json)
                except ValueError:
                    parsed_tool_out = None
                if isinstance(parsed_tool_out, Mapping):
                    step_wids, _ = _extract_wording_source_work_ids(tc.name, parsed_tool_out)
                    wording_work_ids.update(step_wids)

                _emit_checkpoint()

                yield {
                    'type': 'tool_result',
                    'step_number': step_num,
                    'tool_name': tc.name,
                    'status': tool_rec['status'],
                    'summary': tool_rec['summary'],
                    'pointer_count': tool_rec['pointer_count'],
                    'rule': tool_rec.get('rule'),
                    'request_id': request_id,
                }

                if abort_forbid_all:
                    from .chat import PrivateChatConflictError

                    err = PrivateChatConflictError(
                        'Assistant chat was stopped because this project’s AI policy now enforces '
                        '“No AI assistance permitted” (forbid_all_ai).',
                        code='ai_policy_forbidden',
                    )
                    raise _attach_accumulated(err)

                working_messages.append(
                    ChatMessage(
                        role='tool',
                        content=tool_json,
                        tool_call_id=tc.id,
                        tool_name=tc.name,
                    )
                )
                idx += 1
            pending_calls = []

        # Phase B: check cancellation, live consent, and project policy before next provider call.
        if is_cancelled():
            raise _attach_accumulated(
                ChatRequestCancelledError(
                    'Stopped before sending next research step to the provider.',
                    dispatched=bool(round_index > 0 or active_req.dispatched),
                    partial_text=''.join(streamed_parts),
                    usage=total_usage if (total_usage.total_tokens > 0 and total_usage.complete) else None,
                    reported_model=last_reported_model,
                )
            )

        if check_project_policy_before_round is not None:
            try:
                check_project_policy_before_round()
            except BaseException as exc:
                _maybe_record_deferred_forbid_all_ai(exc)
                raise _attach_accumulated(exc)

        # Invariant 5: before replaying ANY cached tool results to the provider, verify that no
        # wording-bearing source flipped to Local only and no project policy activated require_local_only.
        if wording_work_ids or any(m.role == 'tool' for m in working_messages):
            try:
                assert_wording_sources_still_allowed(
                    lib,
                    sorted(wording_work_ids),
                    messages=working_messages,
                    project_id=project_id,
                )
            except BaseException as exc:
                raise _attach_accumulated(exc)

        has_tool_history = any(
            m.role == 'tool' or bool(m.tool_calls) for m in working_messages
        )
        default_tool_defs = (
            PROJECT_CHAT_TOOL_DEFINITIONS if project_id is not None else LIBRARY_RESEARCH_TOOL_DEFINITIONS
        )
        base_tools = (*default_tool_defs, *extra_tools)
        # Keep tool definitions present whenever tool_use/tool_result blocks appear in history
        # (Anthropic Claude Messages API rejects tool_use/tool_result blocks if top-level tools is omitted).
        round_tools = (
            base_tools
            if (not finish_without_more_tools or has_tool_history)
            else ()
        )
        round_tool_choice: Literal['auto', 'none'] | None = (
            'none' if (finish_without_more_tools and round_tools) else None
        )
        completion_request = CompletionRequest(
            model=requested_model_id,
            messages=tuple(working_messages),
            system_prompt=system_prompt,
            tools=round_tools,
            tool_choice=round_tool_choice,
            structured_output=None,
            max_output_tokens=max_output_tokens,
        )
        try:
            validate_fn = getattr(provider_adapter, 'validate_request', None)
            if callable(validate_fn):
                validate_fn(completion_request)
            validate_sendable_completion_request(completion_request)
        except BaseException as exc:
            raise _attach_accumulated(exc)

        # Acquire budget reservation for this provider round (reuse caller's initial reservation on round 0).
        if next_initial_res is not None and next_initial_pricing is not None:
            round_res = next_initial_res
            round_pricing = next_initial_pricing
            next_initial_res = None
            next_initial_pricing = None
            _set_active_res(round_res, round_pricing)
        else:
            try:
                latest_cfg = read_assistant_config(state_dir)
                if latest_cfg['enabled'] is not True:
                    raise AssistantDisabledError(
                        'The in-app AI assistant is turned off. Turn it on in AI assistant settings '
                        'before sending assistant requests.'
                    )
                if latest_cfg['provider'] != cfg['provider']:
                    from .chat import PrivateChatError

                    raise PrivateChatError(
                        'AI assistant provider settings changed while preparing the next step. Please try again.'
                    )
                latest_settings_model = active_model_selection(latest_cfg)
                expected_pricing = resolve_request_pricing(latest_cfg, latest_settings_model, completion_request)
            except BaseException as exc:
                raise _attach_accumulated(exc)

            def _recheck_round() -> None:
                if is_cancelled():
                    raise ChatRequestCancelledError('Stopped before sending.', dispatched=bool(round_index > 0))
                require_paid_requests_allowed('In-app AI assistant request')
                if check_project_policy_before_round is not None:
                    check_project_policy_before_round()
                if wording_work_ids or any(m.role == 'tool' for m in working_messages):
                    assert_wording_sources_still_allowed(
                        lib,
                        sorted(wording_work_ids),
                        messages=working_messages,
                        project_id=project_id,
                    )
                re_cfg = read_assistant_config(state_dir)
                if re_cfg['enabled'] is not True:
                    raise AssistantDisabledError(
                        'The in-app AI assistant is turned off. Turn it on in AI assistant settings '
                        'before sending assistant requests.'
                    )
                if re_cfg['provider'] != cfg['provider']:
                    from .chat import PrivateChatError

                    raise PrivateChatError(
                        'AI assistant provider settings changed while preparing the next step. Please try again.'
                    )
                re_pricing = resolve_request_pricing(
                    re_cfg,
                    active_model_selection(re_cfg),
                    completion_request,
                )
                if re_pricing != expected_pricing:
                    from .chat import PrivateChatError

                    raise PrivateChatError(
                        'AI assistant model pricing changed while preparing the next step. Please try again.'
                    )

            from .chat import _inspect_prior_ledger_request, _retry_ledger_prefix

            base_round_req_id = _round_ledger_request_id(budget_request_id, round_index)
            prior_round_outcome, next_round_attempt = _inspect_prior_ledger_request(
                state_dir, base_round_req_id
            )
            round_req_id = (
                f'{_retry_ledger_prefix(base_round_req_id)}{next_round_attempt}'
                if prior_round_outcome == 'released'
                else base_round_req_id
            )
            try:
                round_res, round_pricing = active_budget.reserve(
                    latest_cfg,
                    latest_settings_model,
                    completion_request,
                    request_id=round_req_id,
                    before_reserve=_recheck_round,
                )
            except AssistantBudgetExceededError as exc:
                if bool(recorded_tool_calls):
                    honest = AssistantBudgetExceededError(
                        'Earlier library research steps for this question already settled, '
                        'and the next step would exceed this month’s assistant budget limit. '
                        'Raise this month’s limit if you want to continue.',
                        period=exc.period,
                        limit_usd=exc.limit_usd,
                        spent_or_reserved_usd=exc.spent_or_reserved_usd,
                        remaining_usd=exc.remaining_usd,
                        required_usd=exc.required_usd,
                        suggested_raise_usd=exc.suggested_raise_usd,
                        can_raise=exc.can_raise,
                        raise_endpoint=exc.raise_endpoint,
                    )
                    setattr(
                        honest,
                        'resumable_continuation_state',
                        _build_loop_state_payload(pending_calls, pause_reason='budget_exceeded'),
                    )
                    raise _attach_accumulated(honest) from None
                if round_index > 0:
                    honest_followup = AssistantBudgetExceededError(
                        (
                            'The initial assistant step was sent and settled, but the follow-up reply '
                            'exceeded this month’s assistant budget limit. Raise this month’s limit or try again next month.'
                        ),
                        period=exc.period,
                        limit_usd=exc.limit_usd,
                        spent_or_reserved_usd=exc.spent_or_reserved_usd,
                        remaining_usd=exc.remaining_usd,
                        required_usd=exc.required_usd,
                        suggested_raise_usd=exc.suggested_raise_usd,
                        can_raise=exc.can_raise,
                        raise_endpoint=exc.raise_endpoint,
                    )
                    raise _attach_accumulated(honest_followup) from None
                raise _attach_accumulated(exc)
            except BaseException as exc:
                _maybe_record_deferred_forbid_all_ai(exc)
                raise _attach_accumulated(exc)
            _set_active_res(round_res, round_pricing)

        if is_cancelled():
            _settle_round(
                round_res,
                round_pricing,
                action='release',
                cost_basis='released_pre_dispatch',
                note='Stopped by user before sending round to provider.',
            )
            raise _attach_accumulated(
                ChatRequestCancelledError(
                    'Stopped before sending to provider.',
                    dispatched=bool(round_index > 0),
                    partial_text=''.join(streamed_parts),
                    usage=total_usage if (total_usage.total_tokens > 0 and total_usage.complete) else None,
                    reported_model=last_reported_model,
                )
            )

        try:
            require_paid_requests_allowed('In-app AI assistant request')
        except BaseException as exc:
            _settle_round(
                round_res,
                round_pricing,
                action='release',
                cost_basis='released_pre_dispatch',
                note=str(exc),
            )
            raise _attach_accumulated(exc)
        if round_index > 0:
            yield {
                'type': 'status',
                'stage': 'waiting',
                'message': (
                    f'Writing reply with Assistant ({level_label})…'
                    if (finish_without_more_tools or not recorded_tool_calls)
                    else f'Reviewing library results with Assistant ({level_label})…'
                ),
                'request_id': request_id,
                'provider': provider_id,
                'model': requested_model_id,
                'level': target_level,
                'level_label': level_label,
            }

        round_streamed: list[str] = []
        response: CompletionResponse | None = None
        try:
            for item in dispatch_fn(
                provider_adapter=provider_adapter,
                completion_request=completion_request,
                secret=secret,
                stream=stream,
                active_req=active_req,
                is_cancelled=is_cancelled,
                streamed_parts=round_streamed,
                level_label=level_label,
                clean_req_id=request_id,
                provider_id=provider_id,
                requested_model_id=requested_model_id,
            ):
                if isinstance(item, tuple) and item[0] == '__response__':
                    response = item[1]
                else:
                    assert isinstance(item, dict)
                    if item.get('type') == 'delta' and isinstance(item.get('text'), str):
                        streamed_parts.append(item['text'])
                    yield item
        except ChatRequestCancelledError as exc:
            if not exc.dispatched:
                released_settlement = _settle_round(
                    round_res,
                    round_pricing,
                    action='release',
                    cost_basis='released_pre_dispatch',
                    note='Stopped by user before sending to provider.',
                )
                if last_settlement is None:
                    last_settlement = released_settlement
                if round_index > 0:
                    exc = ChatRequestCancelledError(
                        str(exc),
                        dispatched=True,
                        partial_text=exc.partial_text,
                        usage=exc.usage,
                        reported_model=exc.reported_model,
                    )
            elif isinstance(exc.usage, TokenUsage) and exc.usage.complete:
                last_settlement = _settle_round(round_res, round_pricing, action='settle', usage=exc.usage)
                total_usage = _merge_usage(total_usage, exc.usage)
                total_cost_usd += last_settlement.dollars
                cost_bases.append(last_settlement.cost_basis)
            else:
                last_settlement = _settle_round(
                    round_res,
                    round_pricing,
                    action='uncertain',
                    cost_basis='uncertain_error',
                    note='Stopped by user during generation; conservative reservation retained.',
                )
                total_cost_usd += last_settlement.dollars
                cost_bases.append(last_settlement.cost_basis)
            raise _attach_accumulated(exc)
        except ProviderError as exc:
            confirmed_free, basis = _is_confirmed_non_billed_provider_error(exc)
            if confirmed_free:
                last_settlement = _settle_round(
                    round_res,
                    round_pricing,
                    action='release',
                    cost_basis=basis,
                    note=str(exc),
                )
            elif isinstance(exc.usage, TokenUsage) and exc.usage.complete and not exc.uncertain_cost:
                last_settlement = _settle_round(round_res, round_pricing, action='settle', usage=exc.usage)
                total_usage = _merge_usage(total_usage, exc.usage)
                total_cost_usd += last_settlement.dollars
                cost_bases.append(last_settlement.cost_basis)
            else:
                last_settlement = _settle_round(
                    round_res,
                    round_pricing,
                    action='uncertain',
                    cost_basis=basis,
                    note=str(exc),
                )
                total_cost_usd += last_settlement.dollars
                cost_bases.append(last_settlement.cost_basis)
            raise _attach_accumulated(exc)
        except BaseException as exc:
            last_settlement = _settle_round(
                round_res,
                round_pricing,
                action='uncertain',
                cost_basis='uncertain_error',
                note=f'Interrupted ({type(exc).__name__}); conservative reservation retained.',
            )
            total_cost_usd += last_settlement.dollars
            cost_bases.append(last_settlement.cost_basis)
            raise _attach_accumulated(exc)

        if not isinstance(response, CompletionResponse):
            last_settlement = _settle_round(
                round_res,
                round_pricing,
                action='uncertain',
                cost_basis='uncertain_response',
                note='Provider returned an unreadable reply.',
            )
            total_cost_usd += last_settlement.dollars
            cost_bases.append(last_settlement.cost_basis)
            raise _attach_accumulated(
                ProviderResponseError(
                    'The provider returned an unreadable reply.',
                    provider=provider_id,
                    model=requested_model_id,
                    uncertain_cost=True,
                )
            )

        # Settle this round immediately.
        last_settlement = _settle_round(
            round_res,
            round_pricing,
            action='settle',
            usage=response.usage,
        )
        total_usage = _merge_usage(total_usage, response.usage)
        total_cost_usd += last_settlement.dollars
        cost_bases.append(last_settlement.cost_basis)
        last_reported_model = response.model or requested_model_id
        round_index += 1
        _emit_checkpoint()

        if finish_without_more_tools and response.tool_calls:
            # Never save a tool-call preamble (e.g. "Let me run one more search...") as a completed answer.
            err = ProviderResponseError(
                'The provider requested another tool call instead of answering with the sources already gathered.',
                provider=response.provider or provider_id,
                model=last_reported_model,
                uncertain_cost=False,
                usage=total_usage,
            )
            raise _attach_accumulated(err)

        if response.tool_calls and not finish_without_more_tools:
            if outbound_policy is not None:
                from .chat_policy import (
                    DECLINE_ACTIVITY_TOOL_NAME,
                    build_fallback_decline_reply,
                    validate_activity_decline_tool_call,
                )

                decline_calls = [tc for tc in response.tool_calls if tc.name == DECLINE_ACTIVITY_TOOL_NAME]
                research_calls = [tc for tc in response.tool_calls if tc.name != DECLINE_ACTIVITY_TOOL_NAME]
                if decline_calls and not research_calls:
                    tool_result_msgs: list[ChatMessage] = []
                    all_calls_valid_declines = True
                    for tc in decline_calls:
                        decline_rec, decline_payload = validate_activity_decline_tool_call(tc, outbound_policy)
                        if decline_rec is not None:
                            rule_key = str(decline_rec['rule'])
                            if rule_key not in seen_decline_rules:
                                seen_decline_rules.add(rule_key)
                                recorded_declines.append(decline_rec)
                            else:
                                decline_payload = {**decline_payload, 'duplicate': True}
                        else:
                            all_calls_valid_declines = False
                        tool_result_msgs.append(
                            ChatMessage(
                                role='tool',
                                tool_call_id=tc.id,
                                tool_name=tc.name,
                                content=json.dumps(decline_payload, ensure_ascii=False),
                            )
                        )
                    _emit_checkpoint()

                    # Single-turn completion shortcut or bounded Call 2 follow-up completion.
                    shortcut_complete = (
                        all_calls_valid_declines
                        and bool(recorded_declines)
                        and bool(response.text.strip())
                        and response.finish_reason != 'tool_calls'
                    )
                    if shortcut_complete or decline_only_rounds_used >= 1:
                        reply_out = response.text
                        if not reply_out.strip() and last_decline_fallback_text.strip():
                            reply_out = last_decline_fallback_text
                        if not reply_out.strip() and recorded_declines:
                            reply_out = build_fallback_decline_reply(recorded_declines, outbound_policy)
                        if not reply_out.strip() and response.refusal:
                            reply_out = response.refusal
                        if not reply_out.strip():
                            err = ProviderResponseError(
                                'The provider returned an empty reply.',
                                provider=response.provider or provider_id,
                                model=last_reported_model,
                                uncertain_cost=False,
                                usage=total_usage,
                            )
                            raise _attach_accumulated(err)
                        if stream and not streamed_parts and reply_out:
                            streamed_parts.append(reply_out)
                            yield {
                                'type': 'status',
                                'stage': 'receiving',
                                'message': f'Receiving reply from Assistant ({level_label})…',
                                'request_id': request_id,
                            }
                            yield {'type': 'delta', 'text': reply_out}
                        final_pointers = mark_referenced_pointers(collected_pointers, reply_out)
                        yield (
                            '__completed__',
                            {
                                'response': response,
                                'provider_reply_text': reply_out,
                                'reported_model': last_reported_model,
                                'finish_reason': response.finish_reason,
                                'usage': total_usage.to_dict(),
                                'cost_usd': format(total_cost_usd, 'f') if cost_bases else None,
                                'cost_basis': _combine_cost_basis(cost_bases),
                                'settlement': last_settlement,
                                'tool_calls': recorded_tool_calls[-MAX_RECORDED_TOOL_CALLS_PER_TURN:],
                                'passage_pointers': final_pointers[:MAX_RECORDED_POINTERS_PER_TURN],
                                'suggested_selections': collected_suggestions[:MAX_SUGGESTED_SELECTIONS_PER_TURN],
                                'citation_drafts': collected_citation_drafts[:MAX_CITATION_DRAFTS_PER_TURN],
                                'policy_declines': list(recorded_declines),
                                'steps_taken': step_cap.steps_taken,
                            },
                        )
                        return

                    if is_cancelled():
                        raise _attach_accumulated(
                            ChatRequestCancelledError(
                                'Stopped after recording decline tool call.',
                                dispatched=True,
                                partial_text=response.text,
                                usage=None,
                                reported_model=last_reported_model,
                            )
                        )
                    decline_only_rounds_used += 1
                    last_decline_fallback_text = response.text
                    yield {
                        'type': 'status',
                        'stage': 'declining',
                        'message': (
                            'Recording activity-rule decline and preparing reply…'
                            if recorded_declines
                            else 'Checking policy rules and preparing reply…'
                        ),
                        'request_id': request_id,
                    }
                    working_messages.append(response.to_assistant_message())
                    working_messages.extend(tool_result_msgs)
                    streamed_parts.clear()
                    continue

            # Preserve exact assistant message (including provider continuation items & tool_calls).
            working_messages.append(response.to_assistant_message())
            pending_calls = list(response.tool_calls)
            streamed_parts.clear()
            continue

        # Final reply reached.
        provider_reply_text = response.text
        if not provider_reply_text.strip() and last_decline_fallback_text.strip():
            provider_reply_text = last_decline_fallback_text
        if not provider_reply_text.strip() and recorded_declines and outbound_policy is not None:
            from .chat_policy import build_fallback_decline_reply

            provider_reply_text = build_fallback_decline_reply(recorded_declines, outbound_policy)
        if not provider_reply_text.strip() and response.refusal:
            provider_reply_text = response.refusal
        if not provider_reply_text.strip():
            err = ProviderResponseError(
                'The provider returned an empty reply.',
                provider=response.provider or provider_id,
                model=last_reported_model,
                uncertain_cost=False,
                usage=total_usage,
            )
            raise _attach_accumulated(err)
        if stream and not streamed_parts and provider_reply_text:
            streamed_parts.append(provider_reply_text)
            yield {
                'type': 'status',
                'stage': 'receiving',
                'message': f'Receiving reply from Assistant ({level_label})…',
                'request_id': request_id,
            }
            yield {'type': 'delta', 'text': provider_reply_text}

        final_pointers = mark_referenced_pointers(collected_pointers, provider_reply_text)
        yield (
            '__completed__',
            {
                'response': response,
                'provider_reply_text': provider_reply_text,
                'reported_model': last_reported_model,
                'finish_reason': response.finish_reason,
                'usage': total_usage.to_dict(),
                'cost_usd': format(total_cost_usd, 'f') if cost_bases else None,
                'cost_basis': _combine_cost_basis(cost_bases),
                'settlement': last_settlement,
                'tool_calls': recorded_tool_calls[-MAX_RECORDED_TOOL_CALLS_PER_TURN:],
                'passage_pointers': final_pointers[:MAX_RECORDED_POINTERS_PER_TURN],
                'suggested_selections': collected_suggestions[:MAX_SUGGESTED_SELECTIONS_PER_TURN],
                'citation_drafts': collected_citation_drafts[:MAX_CITATION_DRAFTS_PER_TURN],
                'policy_declines': list(recorded_declines),
                'steps_taken': step_cap.steps_taken,
            },
        )
        return
