"""Local stdio MCP server for The Reading Room (ADR 0013).

Built on the pinned official `mcp` Python SDK (`mcp.server.lowlevel.Server` +
`mcp.server.stdio.stdio_server`), targeting protocol revision 2026-07-28
(stateless requests, `server/discover`, `resultType`, deterministic tool order)
with automatic dual-era support for older clients using the legacy `initialize`
handshake.

Invariants enforced here:
- Stdio transport ONLY; zero HTTP/SSE/Streamable-HTTP or TCP listeners.
- Zero deprecated capabilities (no Roots, Sampling, Logging, or HTTP+SSE).
- Diagnostics go strictly to `stderr`; `stdout` is reserved exclusively for
  JSON-RPC frames.
- Every library tool call requires a server-issued, HMAC-signed `project_handle`.
- `search` delegates directly to `Library.search`, defaulting to wholly local
  exact-text search (`exact=True`) and never triggering unapproved paid calls.
- Actions under an enabled Project work record append hash-chained entries
  attributed to the named agent (`Actor.agent(...)`).
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, version as package_version
import json
import logging
import sys
from typing import Any

import anyio
from mcp import types
from mcp.server.caching import CacheHint
from mcp.server.context import ServerRequestContext
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp.shared.exceptions import MCPError
from pydantic import BaseModel, ValidationError

from ..projects import ProjectNotFoundError, _clean_id as validate_project_store_id
from ..work_record import Actor, WorkRecordIntegrityError
from ..work_record.models import MAX_ACTOR_NAME
from ..work_records import prepare_project_work_record, record_project_entry_if_enabled
from .handles import (
    VerifiedProjectHandle,
    issue_project_handle,
    issue_search_continuation,
    load_search_snapshot,
    save_search_snapshot,
    verify_project_handle,
    verify_search_continuation,
)
from .schemas import (
    ActorOutput,
    ContinueSearchInput,
    ListProjectsInput,
    ListProjectsOutput,
    MCPToolError,
    OpenProjectInput,
    OpenProjectOutput,
    SearchHitOutput,
    SearchInput,
    SearchOutput,
    SearchPaginationOutput,
    project_summary_from_record,
    search_hit_from_service,
)

SERVER_NAME = 'reading-room'
SERVER_TITLE = 'The Reading Room'
MCP_PRODUCER = 'reading_room_mcp'
TOOL_ORDER: tuple[str, ...] = (
    'continue_search',
    'list_projects',
    'open_project',
    'search',
)

SERVER_DESCRIPTION = (
    'Local, single-user stdio MCP server for The Reading Room research library. '
    'Provides project-scoped, source-grounded library search without network listeners.'
)

SERVER_INSTRUCTIONS = (
    '1. Call list_projects to discover active Reading Room projects, then call open_project '
    'with a project_id to obtain a server-issued project_handle.\n'
    '2. Pass project_handle on every library tool call (search, continue_search).\n'
    '3. Library tool calls on a project with Project work record enabled are recorded '
    'automatically in that project work record attributed to your agent identity.\n'
    '4. search defaults to wholly local exact-text search (exact=true) and distinguishes '
    'direct matches from possible connections; inspect source passages and resolve citation '
    'warnings before quoting.'
)


def _stderr_logger() -> logging.Logger:
    logger = logging.getLogger('book_library.mcp_server')
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter('%(levelname)s [reading-room-mcp] %(message)s'))
        logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    return logger


logger = _stderr_logger()


def _server_version() -> str:
    try:
        return package_version('reading-room-library')
    except PackageNotFoundError:
        return '0.1.0'


def _sanitize_client_agent_name(raw: str | None) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = ''.join(
        ch if ord(ch) >= 32 and ord(ch) != 127 and not (0xD800 <= ord(ch) <= 0xDFFF) else ' '
        for ch in raw
    ).strip()
    cleaned = ' '.join(cleaned.split())
    if not cleaned:
        return None
    result = cleaned[:MAX_ACTOR_NAME]
    result.encode('utf-8')
    return result


def _extract_client_meta(ctx: ServerRequestContext[Any, Any]) -> dict[str, str | None]:
    params = ctx.session.client_params
    client_info = params.client_info if params is not None else None
    if client_info is None:
        return {'client_name': None, 'client_version': None}
    return {
        'client_name': _sanitize_client_agent_name(client_info.name),
        'client_version': _sanitize_client_agent_name(client_info.version),
    }


def _resolve_actor(
    ctx: ServerRequestContext[Any, Any],
    *,
    explicit_agent_name: str | None,
    default_agent_name: str | None,
) -> tuple[Actor, dict[str, str | None]]:
    client_meta = _extract_client_meta(ctx)
    if explicit_agent_name is not None:
        try:
            return Actor.agent(explicit_agent_name), client_meta
        except ValueError as exc:
            raise MCPToolError('invalid_arguments', str(exc), fields=['agent_name']) from None
    if default_agent_name is not None:
        return Actor.agent(default_agent_name), client_meta
    if client_meta['client_name']:
        return Actor.agent(client_meta['client_name']), client_meta
    return Actor.agent('MCP agent'), client_meta


def _resolve_live_project(lib, handle: VerifiedProjectHandle) -> dict[str, Any]:
    try:
        project = prepare_project_work_record(lib, handle.project_id)
    except ProjectNotFoundError:
        raise MCPToolError(
            'project_not_found',
            'The project referenced by project_handle is no longer in this library. Call list_projects and open_project again.',
        ) from None
    if project.get('archived'):
        raise MCPToolError(
            'project_archived',
            'The project referenced by project_handle is archived. Restore it or call open_project on an active project.',
        )
    return project


def _current_index_generation(lib) -> str | None:
    active = lib._active()
    if isinstance(active, dict):
        gen = active.get('generation')
        if isinstance(gen, str) and gen.strip():
            return gen
    return None


def _hit_char_cost(hit: SearchHitOutput) -> int:
    return len(json.dumps(hit.model_dump(mode='json'), ensure_ascii=False, separators=(',', ':'), allow_nan=False))


def _slice_search_page(
    direct_all: list[dict[str, Any]],
    connections_all: list[dict[str, Any]],
    *,
    direct_offset: int,
    connections_offset: int,
    page_index: int,
    page_size: int,
    max_chars: int,
) -> tuple[list[SearchHitOutput], list[SearchHitOutput], SearchPaginationOutput, int, int]:
    page_direct: list[SearchHitOutput] = []
    page_connections: list[SearchHitOutput] = []
    used_chars = 0
    returned = 0

    next_direct = direct_offset
    while next_direct < len(direct_all) and returned < page_size:
        hit = search_hit_from_service(direct_all[next_direct], match_kind='direct')
        cost = _hit_char_cost(hit)
        if returned > 0 and used_chars + cost > max_chars:
            break
        page_direct.append(hit)
        used_chars += cost
        returned += 1
        next_direct += 1

    next_connections = connections_offset
    if next_direct == len(direct_all):
        while next_connections < len(connections_all) and returned < page_size:
            hit = search_hit_from_service(connections_all[next_connections], match_kind='possible_connection')
            cost = _hit_char_cost(hit)
            if returned > 0 and used_chars + cost > max_chars:
                break
            page_connections.append(hit)
            used_chars += cost
            returned += 1
            next_connections += 1

    has_more = next_direct < len(direct_all) or next_connections < len(connections_all)
    pagination = SearchPaginationOutput(
        page_index=page_index,
        page_size=page_size,
        max_chars=max_chars,
        used_chars=used_chars,
        returned_direct=len(page_direct),
        total_direct=len(direct_all),
        returned_connections=len(page_connections),
        total_connections=len(connections_all),
        direct_offset=direct_offset,
        connections_offset=connections_offset,
        has_more=has_more,
    )
    return page_direct, page_connections, pagination, next_direct, next_connections


def _single_line_query_summary(query: str, *, limit: int = 160) -> str:
    compact = ' '.join(query.split())
    if len(compact) <= limit:
        return compact
    return compact[: limit - 1].rstrip() + '…'


def _verify_work_record_before_action(lib, project: dict[str, Any]) -> None:
    if not project.get('work_record_enabled'):
        return
    verification = lib.verify_work_record(project['id'])
    if not verification.get('valid'):
        issues = verification.get('issues') or []
        detail = issues[0].get('message') if issues and isinstance(issues[0], dict) else 'Hash-chain verification failed.'
        raise MCPToolError(
            'work_record_integrity_error',
            f'Project work record failed integrity verification and refused this call: {detail}',
        )


def _record_search_action(
    lib,
    project: dict[str, Any],
    handle: VerifiedProjectHandle,
    *,
    tool_name: str,
    query: str,
    focus: str | None,
    mode: str | None,
    filters: dict[str, str],
    exact: bool,
    limit: int,
    connections: int,
    pagination: SearchPaginationOutput,
    page_direct: list[SearchHitOutput],
    page_connections: list[SearchHitOutput],
    protocol_version: str,
    client_meta: dict[str, str | None],
) -> tuple[bool, str | None]:
    query_preview = _single_line_query_summary(query)
    if tool_name == 'continue_search':
        summary = (
            f'Continued library search for "{query_preview}" '
            f'(page {pagination.page_index + 1}: {pagination.returned_direct} direct, '
            f'{pagination.returned_connections} connections).'
        )
    else:
        engine_label = 'exact' if exact else 'default'
        summary = (
            f'Searched library ({engine_label}) for "{query_preview}" '
            f'({pagination.total_direct} direct, {pagination.total_connections} connections).'
        )
    details: dict[str, Any] = {
        'tool': tool_name,
        'query': query,
        'focus': focus,
        'mode': mode,
        'filters': filters,
        'exact': exact,
        'limit': limit,
        'connections': connections,
        'page_index': pagination.page_index,
        'returned_direct': pagination.returned_direct,
        'total_direct': pagination.total_direct,
        'returned_connections': pagination.returned_connections,
        'total_connections': pagination.total_connections,
        'has_more': pagination.has_more,
        'direct_passage_ids': [hit.id for hit in page_direct],
        'connection_passage_ids': [hit.id for hit in page_connections],
        'protocol_version': protocol_version,
    }
    if client_meta.get('client_name'):
        details['client_name'] = client_meta['client_name']
    if client_meta.get('client_version'):
        details['client_version'] = client_meta['client_version']
    try:
        entry = record_project_entry_if_enabled(
            lib,
            project['id'],
            actor=handle.actor,
            entry_type='agent_search',
            category='ai_assistance',
            producer=MCP_PRODUCER,
            attestation='system_recorded',
            summary=summary,
            details=details,
        )
    except ProjectNotFoundError:
        raise MCPToolError(
            'project_not_found',
            'The project referenced by project_handle is no longer in this library. Call list_projects and open_project again.',
        ) from None
    except ValueError as exc:
        if 'archived project' in str(exc).lower():
            raise MCPToolError(
                'project_archived',
                'The project referenced by project_handle is archived. Restore it or call open_project on an active project.',
            ) from None
        raise
    if entry is None:
        return False, None
    return True, str(entry['entry_id'])


def _format_projects_text(output: ListProjectsOutput) -> str:
    if not output.projects:
        return 'No projects found in this Reading Room library.'
    lines = [
        f'Showing {len(output.projects)} of {output.total} projects (offset {output.offset}):'
    ]
    for project in output.projects:
        scope = (
            f'Course: {project.parent_title} ({project.parent_term})'
            if project.parent_type == 'course' and project.parent_term
            else f'Course: {project.parent_title}'
            if project.parent_type == 'course'
            else f'Series: {project.parent_title}'
            if project.parent_type == 'series'
            else 'Standalone project'
        )
        wr = 'work record on' if project.work_record_enabled else 'work record off'
        archived = ', archived' if project.archived else ''
        lines.append(f'- {project.id}: {project.title} [{scope}; {wr}{archived}]')
    if output.has_more:
        lines.append(f'More projects available at offset {output.offset + len(output.projects)}.')
    return '\n'.join(lines)


def _format_open_project_text(output: OpenProjectOutput) -> str:
    wr = 'enabled' if output.project.work_record_enabled else 'disabled'
    lines = [
        f'Opened project "{output.project.title}" ({output.project.id}).',
        f'Actor attribution: {output.actor.name} ({output.actor.id}).',
        f'Project work record: {wr} ({output.project.work_record_source}).',
    ]
    if output.project.effective_ai_policy:
        lines.append('Project AI policy is attached in structuredContent.project.effective_ai_policy.')
    lines.append('Pass structuredContent.project_handle on subsequent library tool calls.')
    return '\n'.join(lines)


def _format_search_text(output: SearchOutput) -> str:
    lines: list[str] = [
        f'Search for "{_single_line_query_summary(output.query)}" '
        f'(page {output.pagination.page_index + 1}; '
        f'{output.pagination.returned_direct}/{output.pagination.total_direct} direct, '
        f'{output.pagination.returned_connections}/{output.pagination.total_connections} possible connections):'
    ]
    if output.holdings_gap:
        lines.append(f'Holdings gap: {output.holdings_gap}')
    if output.direct:
        lines.append('Direct results:')
        for idx, hit in enumerate(output.direct, output.pagination.direct_offset + 1):
            locator = hit.location or hit.heading
            lines.append(f'{idx}. {hit.title} — {hit.attribution} ({locator}) [{hit.id}]')
            lines.append(f'   Reason: {hit.reason}')
    if output.connections:
        lines.append('Possible connections (not direct evidence):')
        for idx, hit in enumerate(output.connections, output.pagination.connections_offset + 1):
            locator = hit.location or hit.heading
            lines.append(f'{idx}. {hit.title} — {hit.attribution} ({locator}) [{hit.id}]')
            lines.append(f'   Reason: {hit.reason}')
    if output.pagination.has_more:
        lines.append('More hits available; call continue_search with project_handle and structuredContent.continuation.')
    for warning in output.warnings:
        lines.append(f'Warning: {warning}')
    return '\n'.join(lines)


@dataclass(frozen=True)
class _ToolSpec:
    name: str
    title: str
    description: str
    input_model: type[BaseModel]
    output_model: type[BaseModel]
    annotations: types.ToolAnnotations
    handler: Callable[[ServerRequestContext[Any, Any], Any], tuple[BaseModel, str]]

    def to_mcp_tool(self) -> types.Tool:
        return types.Tool(
            name=self.name,
            title=self.title,
            description=self.description,
            input_schema=self.input_model.model_json_schema(),
            output_schema=self.output_model.model_json_schema(),
            annotations=self.annotations,
        )


def _safe_error_text(text: str) -> str:
    try:
        text.encode('utf-8')
        return text
    except UnicodeEncodeError:
        return text.encode('utf-8', errors='replace').decode('utf-8')


def _error_result(error: MCPToolError) -> types.CallToolResult:
    safe_message = _safe_error_text(error.message)
    safe_fields = [_safe_error_text(field) for field in error.fields] if error.fields else None
    payload = MCPToolError(error.code, safe_message, fields=safe_fields).to_payload()
    return types.CallToolResult(
        content=[types.TextContent(type='text', text=f'Error ({error.code}): {safe_message}')],
        structured_content=payload,
        is_error=True,
    )


def _validation_error_to_tool_error(tool_name: str, exc: ValidationError) -> MCPToolError:
    errors = exc.errors()
    fields = sorted({
        '.'.join(str(part) for part in item.get('loc', ())) or 'arguments'
        for item in errors
    })
    for item in errors:
        if item.get('loc') == ('project_handle',) and item.get('type') == 'missing':
            return MCPToolError(
                'missing_project_handle',
                'A server-issued project_handle is required on every library tool call. '
                'Call list_projects and open_project first.',
                fields=['project_handle'],
            )
    parts: list[str] = []
    for item in errors[:5]:
        loc = '.'.join(str(part) for part in item.get('loc', ())) or 'arguments'
        msg = str(item.get('msg') or 'invalid value')
        parts.append(f'{loc}: {msg}')
    return MCPToolError(
        'invalid_arguments',
        f'Invalid arguments for {tool_name}: ' + '; '.join(parts),
        fields=fields,
    )


def create_mcp_server(
    lib,
    *,
    default_agent_name: str | None = None,
) -> Server[Any]:
    """Build the local stdio Reading Room MCP `Server` for `lib`."""
    validated_default_agent: str | None = None
    if default_agent_name is not None:
        validated_default_agent = Actor.agent(default_agent_name).name

    def handle_list_projects(
        ctx: ServerRequestContext[Any, Any],
        args: ListProjectsInput,
    ) -> tuple[ListProjectsOutput, str]:
        del ctx
        if args.course_id is not None:
            try:
                validate_project_store_id(args.course_id, 'course')
            except ValueError as exc:
                raise MCPToolError('invalid_arguments', str(exc), fields=['course_id']) from None
        if args.series_id is not None:
            try:
                validate_project_store_id(args.series_id, 'series')
            except ValueError as exc:
                raise MCPToolError('invalid_arguments', str(exc), fields=['series_id']) from None
        all_projects = lib.list_projects(
            include_archived=args.include_archived,
            course_id=args.course_id,
            series_id=args.series_id,
            standalone=args.standalone,
        )
        sliced = all_projects[args.offset : args.offset + args.limit]
        output = ListProjectsOutput(
            projects=[project_summary_from_record(item) for item in sliced],
            total=len(all_projects),
            offset=args.offset,
            limit=args.limit,
            has_more=(args.offset + len(sliced)) < len(all_projects),
        )
        return output, _format_projects_text(output)

    def handle_open_project(
        ctx: ServerRequestContext[Any, Any],
        args: OpenProjectInput,
    ) -> tuple[OpenProjectOutput, str]:
        try:
            validate_project_store_id(args.project_id, 'project')
        except ValueError as exc:
            raise MCPToolError('invalid_arguments', str(exc), fields=['project_id']) from None
        try:
            project = prepare_project_work_record(lib, args.project_id)
        except ProjectNotFoundError:
            raise MCPToolError(
                'project_not_found',
                f'Project {args.project_id!r} was not found in this library. Call list_projects first.',
                fields=['project_id'],
            ) from None
        if project.get('archived'):
            raise MCPToolError(
                'project_archived',
                f'Project {args.project_id!r} is archived. Restore it or select an active project.',
                fields=['project_id'],
            )
        actor, _ = _resolve_actor(
            ctx,
            explicit_agent_name=args.agent_name,
            default_agent_name=validated_default_agent,
        )
        token, issued_at = issue_project_handle(lib, project_id=project['id'], actor=actor)
        output = OpenProjectOutput(
            project_handle=token,
            project=project_summary_from_record(project),
            actor=ActorOutput(kind='agent', id=actor.id, name=actor.name),
            issued_at=issued_at,
        )
        return output, _format_open_project_text(output)

    def handle_search(
        ctx: ServerRequestContext[Any, Any],
        args: SearchInput,
    ) -> tuple[SearchOutput, str]:
        verified = verify_project_handle(lib, args.project_handle)
        project = _resolve_live_project(lib, verified)
        _verify_work_record_before_action(lib, project)
        filters_dict = args.filters.to_service_dict() if args.filters is not None else {}
        engine = 'exact' if args.exact else None
        try:
            raw_result = lib.search(
                args.query,
                focus=args.focus,
                mode=args.mode,
                filters=filters_dict,
                limit=args.limit,
                connections=args.connections,
                engine=engine,
            )
        except ValueError as exc:
            raise MCPToolError('search_error', str(exc)) from None
        direct_all = list(raw_result.get('direct') or [])
        connections_all = list(raw_result.get('connections') or [])
        page_direct, page_connections, pagination, next_direct, next_connections = _slice_search_page(
            direct_all,
            connections_all,
            direct_offset=0,
            connections_offset=0,
            page_index=0,
            page_size=args.page_size,
            max_chars=args.max_chars,
        )
        query_text = str(raw_result.get('query', args.query))
        focus_val = raw_result.get('focus', args.focus)
        mode_val = raw_result.get('mode', args.mode)
        coverage = dict(raw_result.get('coverage') or {})
        warnings_list = [str(w) for w in raw_result.get('warnings') or []]
        holdings_gap = raw_result.get('holdings_gap')
        if holdings_gap is not None:
            holdings_gap = str(holdings_gap)

        # Validate the complete output payload AND wire-UTF-8/finite JSON encodability
        # BEFORE persisting any snapshot or appending to the append-only Project work record.
        draft_output = SearchOutput(
            project_id=project['id'],
            query=query_text,
            focus=focus_val,
            mode=mode_val,
            direct=page_direct,
            connections=page_connections,
            coverage=coverage,
            warnings=warnings_list,
            holdings_gap=holdings_gap,
            pagination=pagination,
            continuation=None,
            work_record_recorded=False,
            work_record_entry_id=None,
        )
        json.dumps(draft_output.model_dump(mode='json'), ensure_ascii=False, allow_nan=False).encode('utf-8')

        continuation_token: str | None = None
        if pagination.has_more:
            snapshot_payload = {
                'query': query_text,
                'focus': focus_val,
                'mode': mode_val,
                'filters': filters_dict,
                'exact': args.exact,
                'limit': args.limit,
                'connections_limit': args.connections,
                'direct': direct_all,
                'connections': connections_all,
                'coverage': coverage,
                'warnings': warnings_list,
                'holdings_gap': holdings_gap,
            }
            snapshot_id = save_search_snapshot(
                lib,
                project_id=project['id'],
                actor_id=verified.actor.id,
                index_generation=_current_index_generation(lib),
                search_payload=snapshot_payload,
            )
            continuation_token = issue_search_continuation(
                lib,
                project_id=project['id'],
                actor_id=verified.actor.id,
                snapshot_id=snapshot_id,
                direct_offset=next_direct,
                connections_offset=next_connections,
                page_index=1,
                page_size=args.page_size,
                max_chars=args.max_chars,
            )

        recorded, entry_id = _record_search_action(
            lib,
            project,
            verified,
            tool_name='search',
            query=query_text,
            focus=focus_val,
            mode=mode_val,
            filters=filters_dict,
            exact=args.exact,
            limit=args.limit,
            connections=args.connections,
            pagination=pagination,
            page_direct=page_direct,
            page_connections=page_connections,
            protocol_version=ctx.protocol_version,
            client_meta=_extract_client_meta(ctx),
        )
        output = draft_output.model_copy(
            update={
                'continuation': continuation_token,
                'work_record_recorded': recorded,
                'work_record_entry_id': entry_id,
            }
        )
        return output, _format_search_text(output)

    def handle_continue_search(
        ctx: ServerRequestContext[Any, Any],
        args: ContinueSearchInput,
    ) -> tuple[SearchOutput, str]:
        verified = verify_project_handle(lib, args.project_handle)
        project = _resolve_live_project(lib, verified)
        _verify_work_record_before_action(lib, project)
        cont = verify_search_continuation(
            lib,
            args.continuation,
            expected_project_id=project['id'],
            expected_actor_id=verified.actor.id,
        )
        snapshot = load_search_snapshot(lib, cont)
        payload = snapshot['search_payload']
        direct_all = list(payload['direct'])
        connections_all = list(payload['connections'])
        try:
            page_direct, page_connections, pagination, next_direct, next_connections = _slice_search_page(
                direct_all,
                connections_all,
                direct_offset=cont.direct_offset,
                connections_offset=cont.connections_offset,
                page_index=cont.page_index,
                page_size=cont.page_size,
                max_chars=cont.max_chars,
            )
            warnings_list = [str(w) for w in payload.get('warnings') or []]
            saved_gen = snapshot.get('index_generation')
            query_text = str(payload['query'])
            focus_val = payload.get('focus')
            mode_val = payload.get('mode')
            filters_dict = dict(payload.get('filters') or {})
            exact_flag = bool(payload.get('exact', True))
            limit_val = int(payload.get('limit', 12))
            connections_val = int(payload.get('connections_limit', 5))
            holdings_gap = payload.get('holdings_gap')
            # Validate output BEFORE appending to the append-only Project work record.
            draft_output = SearchOutput(
                project_id=project['id'],
                query=query_text,
                focus=focus_val,
                mode=mode_val,
                direct=page_direct,
                connections=page_connections,
                coverage=dict(payload.get('coverage') or {}),
                warnings=warnings_list,
                holdings_gap=holdings_gap,
                pagination=pagination,
                continuation=None,
                work_record_recorded=False,
                work_record_entry_id=None,
            )
            json.dumps(draft_output.model_dump(mode='json'), ensure_ascii=False, allow_nan=False).encode('utf-8')
        except (KeyError, TypeError, ValueError, ValidationError, UnicodeEncodeError):
            raise MCPToolError(
                'continuation_expired',
                'That search continuation is corrupted. Run search again.',
            ) from None

        # Read active index generation outside the snapshot-corruption handler so corrupt
        # library metadata (e.g. current.json) is never misattributed to continuation_expired.
        current_gen = _current_index_generation(lib)
        if saved_gen != current_gen:
            warnings_list.append(
                'Library index changed since this search began; re-run search for refreshed results.'
            )
            draft_output = draft_output.model_copy(update={'warnings': list(warnings_list)})

        continuation_token: str | None = None
        if pagination.has_more:
            continuation_token = issue_search_continuation(
                lib,
                project_id=project['id'],
                actor_id=verified.actor.id,
                snapshot_id=cont.snapshot_id,
                direct_offset=next_direct,
                connections_offset=next_connections,
                page_index=cont.page_index + 1,
                page_size=cont.page_size,
                max_chars=cont.max_chars,
            )
        recorded, entry_id = _record_search_action(
            lib,
            project,
            verified,
            tool_name='continue_search',
            query=query_text,
            focus=focus_val,
            mode=mode_val,
            filters=filters_dict,
            exact=exact_flag,
            limit=limit_val,
            connections=connections_val,
            pagination=pagination,
            page_direct=page_direct,
            page_connections=page_connections,
            protocol_version=ctx.protocol_version,
            client_meta=_extract_client_meta(ctx),
        )
        output = draft_output.model_copy(
            update={
                'continuation': continuation_token,
                'work_record_recorded': recorded,
                'work_record_entry_id': entry_id,
            }
        )
        return output, _format_search_text(output)

    raw_specs = [
        _ToolSpec(
            name='list_projects',
            title='List projects',
            description=(
                'List private Reading Room Projects (with Course/Series parents and work-record status) '
                'so you can select an active project_id for open_project.'
            ),
            input_model=ListProjectsInput,
            output_model=ListProjectsOutput,
            annotations=types.ToolAnnotations(
                title='List projects',
                read_only_hint=True,
                destructive_hint=False,
                idempotent_hint=True,
                open_world_hint=False,
            ),
            handler=handle_list_projects,
        ),
        _ToolSpec(
            name='open_project',
            title='Open project',
            description=(
                'Validate an active Project and issue a server-signed project_handle required on every '
                'library tool call. Returns the project metadata, AI policy text, and agent attribution.'
            ),
            input_model=OpenProjectInput,
            output_model=OpenProjectOutput,
            annotations=types.ToolAnnotations(
                title='Open project',
                read_only_hint=True,
                destructive_hint=False,
                idempotent_hint=True,
                open_world_hint=False,
            ),
            handler=handle_open_project,
        ),
        _ToolSpec(
            name='search',
            title='Search library',
            description=(
                'Search the local Reading Room library through the same service layer as the CLI. '
                'Requires a server-issued project_handle. Defaults to wholly local exact-text search '
                '(exact=true), distinguishes direct matches from possible connections, records the call '
                'when the Project work record is enabled, and returns a continuation handle when more hits remain.'
            ),
            input_model=SearchInput,
            output_model=SearchOutput,
            annotations=types.ToolAnnotations(
                title='Search library',
                read_only_hint=True,
                destructive_hint=False,
                idempotent_hint=False,
                open_world_hint=False,
            ),
            handler=handle_search,
        ),
        _ToolSpec(
            name='continue_search',
            title='Continue search results',
            description=(
                'Fetch the next page of a bounded search result using a server-issued continuation handle '
                'and its matching project_handle, without re-running the query or triggering provider calls.'
            ),
            input_model=ContinueSearchInput,
            output_model=SearchOutput,
            annotations=types.ToolAnnotations(
                title='Continue search results',
                read_only_hint=True,
                destructive_hint=False,
                idempotent_hint=False,
                open_world_hint=False,
            ),
            handler=handle_continue_search,
        ),
    ]
    # Deterministic lexicographical tool order for prompt-cache stability (MCP 2026-07-28, ADR 0013).
    ordered_specs = tuple(sorted(raw_specs, key=lambda spec: spec.name))
    assert tuple(spec.name for spec in ordered_specs) == TOOL_ORDER
    specs_by_name = {spec.name: spec for spec in ordered_specs}
    mcp_tools = [spec.to_mcp_tool() for spec in ordered_specs]
    input_schemas = {spec.name: spec.input_model.model_json_schema() for spec in ordered_specs}

    async def on_list_tools(
        ctx: ServerRequestContext[Any, Any],
        params: types.PaginatedRequestParams | None,
    ) -> types.ListToolsResult:
        del ctx
        if params is not None and params.cursor is not None:
            raise MCPError(code=types.INVALID_PARAMS, message='Invalid pagination cursor.')
        return types.ListToolsResult(tools=list(mcp_tools))

    async def on_call_tool(
        ctx: ServerRequestContext[Any, Any],
        params: types.CallToolRequestParams,
    ) -> types.CallToolResult:
        spec = specs_by_name.get(params.name)
        if spec is None:
            raise MCPError(code=types.INVALID_PARAMS, message=f'Unknown tool: {_safe_error_text(params.name)}')
        raw_arguments: Any = {} if params.arguments is None else params.arguments
        if not isinstance(raw_arguments, dict):
            return _error_result(
                MCPToolError('invalid_arguments', f'Arguments for {params.name} must be a JSON object.')
            )
        try:
            validated_args = spec.input_model.model_validate(raw_arguments)
        except ValidationError as exc:
            err = _validation_error_to_tool_error(params.name, exc)
            logger.info('Tool %r rejected arguments (%s): %r', params.name, err.code, err.fields)
            return _error_result(err)
        try:
            output_model, summary_text = await anyio.to_thread.run_sync(spec.handler, ctx, validated_args)
            try:
                validated_output = spec.output_model.model_validate(output_model)
                structured = validated_output.model_dump(mode='json')
                summary_text.encode('utf-8')
                json.dumps(structured, ensure_ascii=False, allow_nan=False).encode('utf-8')
            except (ValidationError, UnicodeEncodeError, ValueError, TypeError):
                logger.exception('Internal output validation failure executing MCP tool %r', params.name)
                return _error_result(
                    MCPToolError('internal_error', f'Unexpected internal error executing {params.name}.')
                )
            return types.CallToolResult(
                content=[types.TextContent(type='text', text=summary_text)],
                structured_content=structured,
                is_error=False,
            )
        except MCPToolError as exc:
            logger.info('Tool %r failed (%s): %s', params.name, exc.code, exc.message)
            return _error_result(exc)
        except WorkRecordIntegrityError as exc:
            logger.warning('Work record integrity failure during tool %r: %s', params.name, exc)
            return _error_result(MCPToolError('work_record_integrity_error', str(exc)))
        except (ValidationError, UnicodeEncodeError):
            logger.exception('Internal output validation failure executing MCP tool %r', params.name)
            return _error_result(
                MCPToolError('internal_error', f'Unexpected internal error executing {params.name}.')
            )
        except ValueError as exc:
            logger.info('Tool %r domain error: %s', params.name, exc)
            return _error_result(MCPToolError('tool_error', str(exc)))
        except Exception:
            logger.exception('Unexpected failure executing MCP tool %r', params.name)
            return _error_result(
                MCPToolError('internal_error', f'Unexpected internal error executing {params.name}.')
            )

    return Server(
        name=SERVER_NAME,
        version=_server_version(),
        title=SERVER_TITLE,
        description=SERVER_DESCRIPTION,
        instructions=SERVER_INSTRUCTIONS,
        cache_hints={
            'server/discover': CacheHint(ttl_ms=60_000, scope='private'),
            'tools/list': CacheHint(ttl_ms=60_000, scope='private'),
        },
        get_tool_input_schema=input_schemas.get,
        on_list_tools=on_list_tools,
        on_call_tool=on_call_tool,
    )


async def run_stdio_server_async(
    lib,
    *,
    default_agent_name: str | None = None,
) -> None:
    """Serve the Reading Room MCP server over stdio until EOF."""
    if (lib.root.exists() or lib.root.is_symlink()) and not lib.root.is_dir():
        raise ValueError('Library root must be a directory.')
    server = create_mcp_server(lib, default_agent_name=default_agent_name)
    async with stdio_server() as (read_stream, write_stream):
        await server.run(
            read_stream,
            write_stream,
            server.create_initialization_options(),
        )


def run_stdio_server(
    lib,
    *,
    default_agent_name: str | None = None,
) -> None:
    """Synchronous entrypoint for `library mcp` over stdio (no network listener)."""
    if (lib.root.exists() or lib.root.is_symlink()) and not lib.root.is_dir():
        raise ValueError('Library root must be a directory.')
    if default_agent_name is not None:
        Actor.agent(default_agent_name)
    anyio.run(lambda: run_stdio_server_async(lib, default_agent_name=default_agent_name))
