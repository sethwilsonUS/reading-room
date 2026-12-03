"""End-to-end tests for the local stdio Reading Room MCP server (ADR 0013)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import warnings

import anyio
import jsonschema
from mcp import types
from mcp.client import Client
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.shared.exceptions import MCPDeprecationWarning, MCPError
import pytest

from book_library.cli import main as cli_main, parser as cli_parser, run as cli_run
from book_library.mcp_server import (
    MCP_PRODUCER,
    SERVER_NAME,
    SERVER_TITLE,
    TOOL_ORDER,
    create_mcp_server,
)
from book_library.mcp_server.handles import (
    CONTINUATIONS_DIRNAME,
    MAX_CONTINUATION_SNAPSHOTS,
    MCP_STATE_DIRNAME,
    SIGNING_KEY_FILENAME,
    issue_search_continuation,
    save_search_snapshot,
    verify_project_handle,
    verify_search_continuation,
)
from book_library.service import Library
from book_library.work_record import LOG_FILENAME
from book_library.work_records import WORK_RECORDS_DIRNAME
from test_service import docx, seed

REPO_ROOT = Path(__file__).resolve().parents[1]


def _seed_synthetic_library(root: Path) -> Library:
    """Create a multi-book synthetic library with direct and connection matches."""
    p1 = docx(
        root / 'River Studies' / 'river-studies.docx',
        [
            ('Heading1', 'Morning River'),
            'Copper birds gather beside the bright river at dawn while travelers note the current.',
            ('Heading1', 'Harbor Lanterns'),
            'Copper birds circle above the harbor lanterns and quiet timber docks in winter.',
            ('Heading1', 'Estuary Tides'),
            'Estuary water shifts slowly across tidal marshland without mentioning any metal birds.',
        ],
    )
    p2 = docx(
        root / 'Bridge Notes' / 'bridge-notes.docx',
        [
            ('Heading1', 'Stone Bridge'),
            'Copper birds rest along the stone bridge arches after summer rainstorms.',
            ('Heading1', 'Hillside Bells'),
            'Copper bells ring across the valley whenever travelers cross the eastern pass.',
        ],
    )
    p3 = docx(
        root / 'Meadow Almanac' / 'meadow-almanac.docx',
        [
            ('Heading1', 'Reed Marshes'),
            'Copper birds return to the reed marshes every autumn beside clear water.',
            ('Heading1', 'Dry Orchard'),
            'Only copper coins and dry parchment remained inside the cedar chest.',
        ],
    )
    p4 = docx(
        root / 'Lantern Essays' / 'lantern-essays.docx',
        [
            ('Heading1', 'Shoreline Watch'),
            'Copper birds sweep above the shoreline watchtower at twilight.',
            ('Heading1', 'Tidal Reflections'),
            'Water memory and ecology shape how communities care for coastal watersheds.',
        ],
    )
    return seed(
        root,
        [
            {'title': 'River Studies', 'author': 'M. Finch', 'paths': [p1]},
            {'title': 'Bridge Notes', 'author': 'A. Wren', 'paths': [p2]},
            {'title': 'Meadow Almanac', 'author': 'R. Lark', 'paths': [p3]},
            {'title': 'Lantern Essays', 'author': 'S. Heron', 'paths': [p4]},
        ],
    )


def _stdio_params(root: Path, *extra_args: str, extra_env: dict[str, str] | None = None) -> StdioServerParameters:
    env = {
        'PATH': os.environ.get('PATH', '/usr/bin:/bin'),
        'PYTHONPATH': str(REPO_ROOT / 'src'),
    }
    if extra_env:
        env.update(extra_env)
    return StdioServerParameters(
        command=sys.executable,
        args=['-m', 'book_library.cli', '--root', str(root), 'mcp', *extra_args],
        env=env,
        cwd=str(REPO_ROOT),
    )


def _cli_search_json(root: Path, query: str, *extra_args: str) -> dict:
    args = cli_parser().parse_args(['--root', str(root), 'search', query, *extra_args, '--json'])
    return cli_run(args)


def _send_raw_jsonrpc(root: Path, messages: list[dict], *extra_args: str) -> tuple[list[dict], str, int]:
    """Run the real stdio server subprocess with interactive newline-delimited JSON-RPC frames."""
    env = {
        'PATH': os.environ.get('PATH', '/usr/bin:/bin'),
        'PYTHONPATH': str(REPO_ROOT / 'src'),
    }
    with subprocess.Popen(
        [sys.executable, '-m', 'book_library.cli', '--root', str(root), 'mcp', *extra_args],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        cwd=str(REPO_ROOT),
    ) as proc:
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
        responses: list[dict] = []
        try:
            for msg in messages:
                proc.stdin.write(json.dumps(msg, separators=(',', ':')) + '\n')
                proc.stdin.flush()
                if 'id' in msg:
                    line = proc.stdout.readline()
                    assert line, f'EOF waiting for response to request id={msg["id"]!r}'
                    assert line.strip(), 'Empty blank line leaked onto stdout'
                    responses.append(json.loads(line))
            proc.stdin.close()
            trailing = proc.stdout.read()
            assert trailing == '', f'Unexpected trailing bytes on stdout: {trailing!r}'
            stderr_text = proc.stderr.read()
            rc = proc.wait(timeout=15)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
    return responses, stderr_text, rc


def test_modern_discovery_capabilities_tool_order_and_legacy_compatibility(tmp_path):
    """Verify 2026-07-28 server/discover, resultType, deterministic tool order, and legacy initialize."""
    root = tmp_path / 'books'
    lib = _seed_synthetic_library(root)
    course = lib.create_course(
        term='Spring 2027',
        title='Christian Ethics',
        ai_policy='Keep project work records and verify quotations.',
    )
    proj = lib.create_project(title='River Metaphors Essay', course_id=course['id'])

    # 1. Raw 2026-07-28 wire check: server/discover, resultType, capabilities, deprecated methods, stderr-only logs.
    envelope = {
        'io.modelcontextprotocol/protocolVersion': '2026-07-28',
        'io.modelcontextprotocol/clientCapabilities': {},
        'io.modelcontextprotocol/clientInfo': {'name': 'WireProbe', 'version': '2.0'},
    }
    responses, stderr_text, rc = _send_raw_jsonrpc(
        root,
        [
            {'jsonrpc': '2.0', 'id': 1, 'method': 'server/discover', 'params': {'_meta': envelope}},
            {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list', 'params': {'_meta': envelope}},
            {'jsonrpc': '2.0', 'id': 3, 'method': 'logging/setLevel', 'params': {'level': 'info', '_meta': envelope}},
            {'jsonrpc': '2.0', 'id': 4, 'method': 'resources/list', 'params': {'_meta': envelope}},
            {'jsonrpc': '2.0', 'id': 5, 'method': 'prompts/list', 'params': {'_meta': envelope}},
            {'jsonrpc': '2.0', 'id': 6, 'method': 'tools/list', 'params': {'cursor': 'bogus', '_meta': envelope}},
            {'jsonrpc': '2.0', 'id': 7, 'method': 'tools/call', 'params': {'name': 'nonexistent_tool', 'arguments': {}, '_meta': envelope}},
            {'jsonrpc': '2.0', 'id': 8, 'method': 'tools/call', 'params': {'name': 'search', 'arguments': {'query': 'copper birds'}, '_meta': envelope}},
        ],
    )
    assert rc == 0, stderr_text
    by_id = {item['id']: item for item in responses}

    discover = by_id[1]['result']
    assert discover['resultType'] == 'complete'
    assert '2026-07-28' in discover['supportedVersions']
    assert discover['cacheScope'] == 'private'
    assert discover['ttlMs'] == 60_000
    assert discover['capabilities'] == {'tools': {'listChanged': False}}
    assert discover['_meta']['io.modelcontextprotocol/serverInfo']['name'] == SERVER_NAME
    assert discover['_meta']['io.modelcontextprotocol/serverInfo']['title'] == SERVER_TITLE
    assert 'project_handle' in (discover.get('instructions') or '')

    listed = by_id[2]['result']
    assert listed['resultType'] == 'complete'
    assert listed['cacheScope'] == 'private'
    assert [tool['name'] for tool in listed['tools']] == list(TOOL_ORDER)
    for tool in listed['tools']:
        assert tool['inputSchema']['type'] == 'object'
        assert tool['inputSchema'].get('additionalProperties') is False
        assert tool['outputSchema']['type'] == 'object'

    # Deprecated & unused protocol methods return JSON-RPC -32601 Method not found.
    for req_id in (3, 4, 5):
        assert by_id[req_id]['error']['code'] == -32601
    # Bogus cursor and unknown tool return JSON-RPC -32602 Invalid params.
    assert by_id[6]['error']['code'] == -32602
    assert by_id[7]['error']['code'] == -32602

    # Missing project_handle on search returns structured isError result with resultType=complete; diagnostics on stderr.
    missing_handle = by_id[8]['result']
    assert missing_handle['resultType'] == 'complete'
    assert missing_handle['isError'] is True
    assert missing_handle['structuredContent']['error']['code'] == 'missing_project_handle'
    assert 'missing_project_handle' in stderr_text

    # 2. Official SDK Client over stdio in BOTH mode='auto' (2026-07-28) and mode='legacy' (initialize).
    async def exercise_clients() -> None:
        params = _stdio_params(root)
        async with Client(
            stdio_client(params),
            client_info=types.Implementation(name='ModernAgent', version='1.2'),
            mode='auto',
        ) as modern:
            assert modern.protocol_version == '2026-07-28'
            assert modern.server_info is not None and modern.server_info.name == SERVER_NAME
            assert modern.server_capabilities.tools == types.ToolsCapability(list_changed=False)
            assert modern.server_capabilities.logging is None
            assert modern.server_capabilities.prompts is None
            assert modern.server_capabilities.resources is None
            assert modern.server_capabilities.completions is None

            tools_a = await modern.list_tools()
            tools_b = await modern.list_tools()
            assert [t.name for t in tools_a.tools] == list(TOOL_ORDER)
            assert [t.name for t in tools_b.tools] == list(TOOL_ORDER)

            opened = await modern.call_tool('open_project', {'project_id': proj['id']})
            assert not opened.is_error
            assert opened.structured_content is not None
            assert opened.structured_content['actor'] == {
                'kind': 'agent',
                'id': 'agent_modernagent',
                'name': 'ModernAgent',
            }
            assert 'Keep project work records' in opened.structured_content['project']['effective_ai_policy']

        async with Client(
            stdio_client(params),
            client_info=types.Implementation(name='LegacyAgent', version='0.8'),
            mode='legacy',
        ) as legacy:
            assert legacy.protocol_version == '2025-11-25'
            legacy_tools = await legacy.list_tools()
            assert [t.name for t in legacy_tools.tools] == list(TOOL_ORDER)
            opened = await legacy.call_tool('open_project', {'project_id': proj['id']})
            assert not opened.is_error
            handle = opened.structured_content['project_handle']
            result = await legacy.call_tool('search', {'project_handle': handle, 'query': 'copper birds'})
            assert not result.is_error
            assert len(result.structured_content['direct']) >= 4

    anyio.run(exercise_clients)

    # 3. Raw legacy 2024-11-05 handshake compatibility probe.
    legacy_responses, legacy_err, legacy_rc = _send_raw_jsonrpc(
        root,
        [
            {
                'jsonrpc': '2.0',
                'id': 1,
                'method': 'initialize',
                'params': {
                    'protocolVersion': '2024-11-05',
                    'capabilities': {},
                    'clientInfo': {'name': 'OldClient', 'version': '0.1'},
                },
            },
            {'jsonrpc': '2.0', 'method': 'notifications/initialized'},
            {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list', 'params': {}},
        ],
    )
    assert legacy_rc == 0, legacy_err
    legacy_by_id = {item['id']: item for item in legacy_responses}
    assert legacy_by_id[1]['result']['protocolVersion'] == '2024-11-05'
    assert legacy_by_id[1]['result']['capabilities'] == {'tools': {'listChanged': False}}
    assert [t['name'] for t in legacy_by_id[2]['result']['tools']] == list(TOOL_ORDER)

    # 4. Real `bin/library` shell launcher over stdio (when checkout .venv is present).
    launcher = REPO_ROOT / 'bin' / 'library'
    if (REPO_ROOT / '.venv' / 'bin' / 'python').is_file():
        async def exercise_bin_launcher() -> None:
            bin_params = StdioServerParameters(
                command=str(launcher),
                args=['--root', str(root), 'mcp'],
                env={
                    'PATH': os.environ.get('PATH', '/usr/bin:/bin'),
                    'PYTHONPATH': str(REPO_ROOT / 'src'),
                },
                cwd=str(REPO_ROOT),
            )
            async with Client(
                stdio_client(bin_params),
                client_info=types.Implementation(name='BinLauncherProbe', version='1.0'),
                mode='auto',
            ) as bin_client:
                assert bin_client.protocol_version == '2026-07-28'
                tools_res = await bin_client.list_tools()
                assert [t.name for t in tools_res.tools] == list(TOOL_ORDER)

        anyio.run(exercise_bin_launcher)


def test_stdio_only_no_network_listener_and_no_deprecation_warnings(tmp_path, monkeypatch):
    """Server never binds/listens on network sockets, uses zero HTTP transports, and emits zero deprecation warnings."""
    import ast

    root = tmp_path / 'books'
    lib = _seed_synthetic_library(root)
    project = lib.create_project(title='Socket Guard Project')

    def forbidden_network(*args, **kwargs):
        raise AssertionError('MCP stdio server must never bind or listen on a network socket.')

    monkeypatch.setattr(socket.socket, 'bind', forbidden_network)
    monkeypatch.setattr(socket.socket, 'listen', forbidden_network)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter('always', MCPDeprecationWarning)
        server = create_mcp_server(lib)

        async def run_inproc_session() -> None:
            async with Client(
                server,
                client_info=types.Implementation(name='NoSocketAgent', version='1.0'),
                mode='auto',
            ) as client:
                await client.list_tools()
                opened = await client.call_tool('open_project', {'project_id': project['id']})
                assert not opened.is_error
                handle = opened.structured_content['project_handle']
                searched = await client.call_tool('search', {'project_handle': handle, 'query': 'copper birds'})
                assert not searched.is_error

        anyio.run(run_inproc_session)

    assert not [w for w in caught if issubclass(w.category, MCPDeprecationWarning)]
    caps = server.get_capabilities(protocol_version='2026-07-28')
    assert caps.tools == types.ToolsCapability(list_changed=False)
    assert caps.logging is None
    assert caps.resources is None
    assert caps.prompts is None

    # Confirm our MCP server package never imports HTTP/SSE transports or undeclared mcp_types directly,
    # and avoids Path.glob() in favor of fail-closed os.scandir().
    forbidden_prefixes = (
        'uvicorn',
        'fastapi',
        'starlette',
        'sse_starlette',
        'mcp.server.sse',
        'mcp.server.streamable_http',
        'mcp_types',
    )
    for py_file in (REPO_ROOT / 'src' / 'book_library' / 'mcp_server').glob('*.py'):
        tree = ast.parse(py_file.read_text(encoding='utf-8'), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith(forbidden_prefixes), f'{py_file.name} imports {alias.name}'
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith(forbidden_prefixes), f'{py_file.name} imports from {node.module}'
            elif isinstance(node, ast.Attribute) and node.attr in ('glob', 'rglob'):
                raise AssertionError(f'{py_file.name} uses .{node.attr}() instead of os.scandir()')


def test_search_cli_parity_and_stateless_cross_process_continuation(tmp_path):
    """MCP search matches CLI identically; continuation pages cleanly across separate server processes."""
    root = tmp_path / 'books'
    lib = _seed_synthetic_library(root)
    course = lib.create_course(term='Spring 2027', title='Seminar')
    project = lib.create_project(title='Parity Project', course_id=course['id'])

    # 3-term query produces BOTH direct matches (>=2 terms) and possible connections (1 term).
    parity_query = 'copper birds lanterns'
    cli_exact = _cli_search_json(root, parity_query, '--exact', '--limit', '12', '--connections', '5')
    assert len(cli_exact['direct']) >= 4
    assert len(cli_exact['connections']) >= 2

    # Also test CLI with author filter and mode=exploratory.
    cli_filtered = _cli_search_json(
        root,
        parity_query,
        '--exact',
        '--filter',
        'author=Finch',
        '--mode',
        'exploratory',
    )
    assert len(cli_filtered['direct']) >= 1

    # Also test CLI default (no --exact, semantic disabled).
    cli_default = _cli_search_json(root, parity_query, '--limit', '12', '--connections', '5')

    async def exercise_parity() -> None:
        params = _stdio_params(root)
        # Process 1: discover, open project, run full-page search, filtered search, exact=False, and page 1 of paged search.
        async with Client(
            stdio_client(params),
            client_info=types.Implementation(name='ParityBot', version='1.0'),
            mode='auto',
        ) as client:
            tools_res = await client.list_tools()
            schemas = {t.name: t.output_schema for t in tools_res.tools}

            opened = await client.call_tool('open_project', {'project_id': project['id']})
            assert not opened.is_error
            jsonschema.validate(opened.structured_content, schemas['open_project'])
            handle = opened.structured_content['project_handle']

            # Unpaged search matching CLI `--exact`.
            mcp_exact = await client.call_tool(
                'search',
                {
                    'project_handle': handle,
                    'query': parity_query,
                    'limit': 12,
                    'connections': 5,
                    'exact': True,
                    'page_size': 20,
                    'max_chars': 100_000,
                },
            )
            assert not mcp_exact.is_error
            sc = mcp_exact.structured_content
            jsonschema.validate(sc, schemas['search'])
            assert sc['continuation'] is None
            assert sc['pagination']['has_more'] is False
            assert sc['coverage'] == cli_exact['coverage']
            assert sc['warnings'] == cli_exact['warnings']
            assert sc['holdings_gap'] == cli_exact['holdings_gap']

            comparable_fields = (
                'id',
                'work_id',
                'section_id',
                'title',
                'attribution',
                'attribution_scope',
                'location',
                'heading',
                'text',
                'reason',
                'limitations',
                'score',
                'text_type',
                'text_types',
                'unit_id',
                'source_ranges',
                'matched_terms',
            )
            assert len(sc['direct']) == len(cli_exact['direct'])
            for mcp_hit, cli_hit in zip(sc['direct'], cli_exact['direct'], strict=True):
                assert mcp_hit['match_kind'] == 'direct'
                for field in comparable_fields:
                    assert mcp_hit.get(field) == cli_hit.get(field), f'direct mismatch on {field}'

            assert len(sc['connections']) == len(cli_exact['connections'])
            for mcp_hit, cli_hit in zip(sc['connections'], cli_exact['connections'], strict=True):
                assert mcp_hit['match_kind'] == 'possible_connection'
                for field in comparable_fields:
                    assert mcp_hit.get(field) == cli_hit.get(field), f'connection mismatch on {field}'

            # Filtered + exploratory parity.
            mcp_filtered = await client.call_tool(
                'search',
                {
                    'project_handle': handle,
                    'query': parity_query,
                    'filters': {'author': 'Finch'},
                    'mode': 'exploratory',
                    'exact': True,
                },
            )
            assert not mcp_filtered.is_error
            assert [h['id'] for h in mcp_filtered.structured_content['direct']] == [
                h['id'] for h in cli_filtered['direct']
            ]
            assert [h['location'] for h in mcp_filtered.structured_content['direct']] == [
                h['location'] for h in cli_filtered['direct']
            ]

            # exact=False parity on local library (semantic disabled).
            mcp_default = await client.call_tool(
                'search',
                {
                    'project_handle': handle,
                    'query': parity_query,
                    'limit': 12,
                    'connections': 5,
                    'exact': False,
                    'page_size': 20,
                    'max_chars': 100_000,
                },
            )
            assert not mcp_default.is_error
            assert mcp_default.structured_content['warnings'] == cli_default['warnings']
            assert [h['id'] for h in mcp_default.structured_content['direct']] == [
                h['id'] for h in cli_default['direct']
            ]

            # Start a bounded paged search (page_size=2) and keep the continuation handle across process exit!
            page1 = await client.call_tool(
                'search',
                {
                    'project_handle': handle,
                    'query': parity_query,
                    'limit': 12,
                    'connections': 5,
                    'exact': True,
                    'page_size': 2,
                    'max_chars': 100_000,
                },
            )
            assert not page1.is_error
            p1 = page1.structured_content
            assert p1['pagination']['page_index'] == 0
            assert p1['pagination']['has_more'] is True
            assert p1['continuation'] is not None
            collected_direct = list(p1['direct'])
            collected_connections = list(p1['connections'])
            next_token = p1['continuation']

        # Process 2 (fresh stdio server process!): resume continuation statelessly until exhausted!
        async with Client(
            stdio_client(params),
            client_info=types.Implementation(name='ParityBot', version='1.0'),
            mode='auto',
        ) as client2:
            await client2.list_tools()
            expected_page = 1
            while next_token is not None:
                res = await client2.call_tool(
                    'continue_search',
                    {'project_handle': handle, 'continuation': next_token},
                )
                assert not res.is_error, res.content
                page_data = res.structured_content
                assert page_data['pagination']['page_index'] == expected_page
                collected_direct.extend(page_data['direct'])
                collected_connections.extend(page_data['connections'])
                next_token = page_data['continuation']
                expected_page += 1
            assert expected_page >= 3  # 4 direct + >=1 connection with page_size=2 -> at least 3 pages

            assert [h['id'] for h in collected_direct] == [h['id'] for h in cli_exact['direct']]
            assert [h['id'] for h in collected_connections] == [h['id'] for h in cli_exact['connections']]

            # Also verify tight max_chars budget forces pagination while guaranteeing >=1 hit per page.
            tight = await client2.call_tool(
                'search',
                {
                    'project_handle': handle,
                    'query': 'copper birds',
                    'limit': 12,
                    'connections': 5,
                    'exact': True,
                    'page_size': 20,
                    'max_chars': 500,
                },
            )
            assert not tight.is_error
            tsc = tight.structured_content
            assert tsc['pagination']['returned_direct'] == 1
            assert tsc['pagination']['has_more'] is True
            assert tsc['continuation'] is not None

            # Verify holdings_gap / empty searchable words query.
            no_words = await client2.call_tool(
                'search',
                {'project_handle': handle, 'query': '!!!'},
            )
            assert not no_words.is_error
            assert no_words.structured_content['holdings_gap'] == 'No searchable words.'
            assert no_words.structured_content['direct'] == []

    anyio.run(exercise_parity)


def test_project_handle_validation_scope_isolation_and_continuation_guards(tmp_path):
    """Reject missing, forged, cross-library, archived, and cross-project handles cleanly."""
    root_a = tmp_path / 'library-a'
    root_b = tmp_path / 'library-b'
    lib_a = _seed_synthetic_library(root_a)
    lib_b = _seed_synthetic_library(root_b)

    course_a = lib_a.create_course(term='Spring 2027', title='Course A')
    proj_a1 = lib_a.create_project(title='Project A1', course_id=course_a['id'])
    proj_a2 = lib_a.create_project(title='Project A2', course_id=course_a['id'])
    archived_proj = lib_a.create_project(title='Archived Project')
    lib_a.archive_project(archived_proj['id'])

    proj_b = lib_b.create_project(title='Project B')

    async def exercise_security() -> None:
        async with Client(
            stdio_client(_stdio_params(root_b)),
            client_info=types.Implementation(name='OtherLibAgent', version='1.0'),
            mode='auto',
        ) as client_b:
            await client_b.list_tools()
            opened_b = await client_b.call_tool('open_project', {'project_id': proj_b['id']})
            assert not opened_b.is_error
            handle_from_b = opened_b.structured_content['project_handle']

        async with Client(
            stdio_client(_stdio_params(root_a)),
            client_info=types.Implementation(name='AgentOne', version='1.0'),
            mode='auto',
        ) as client_a:
            await client_a.list_tools()

            # list_projects rejects conflicting filters & unknown extra fields.
            bad_filter = await client_a.call_tool(
                'list_projects',
                {'course_id': course_a['id'], 'standalone': True},
            )
            assert bad_filter.is_error
            assert bad_filter.structured_content['error']['code'] == 'invalid_arguments'

            extra_arg = await client_a.call_tool('list_projects', {'unexpected': 123})
            assert extra_arg.is_error
            assert extra_arg.structured_content['error']['code'] == 'invalid_arguments'

            # Strict integer validation: bool must not coerce to int.
            bool_limit = await client_a.call_tool('list_projects', {'limit': True})
            assert bool_limit.is_error
            assert bool_limit.structured_content['error']['code'] == 'invalid_arguments'

            # open_project rejects unknown, malformed, and archived projects.
            unknown = await client_a.call_tool('open_project', {'project_id': 'project_missing'})
            assert unknown.is_error
            assert unknown.structured_content['error']['code'] == 'project_not_found'

            malformed = await client_a.call_tool('open_project', {'project_id': 'bad project!'})
            assert malformed.is_error
            assert malformed.structured_content['error']['code'] == 'invalid_arguments'

            archived = await client_a.call_tool('open_project', {'project_id': archived_proj['id']})
            assert archived.is_error
            assert archived.structured_content['error']['code'] == 'project_archived'

            # Open valid handles for A1 (AgentOne), A1 (AgentTwo), and A2 (AgentOne).
            h_a1 = (await client_a.call_tool('open_project', {'project_id': proj_a1['id']})).structured_content['project_handle']
            h_a1_other_agent = (
                await client_a.call_tool('open_project', {'project_id': proj_a1['id'], 'agent_name': 'AgentTwo'})
            ).structured_content['project_handle']
            h_a2 = (await client_a.call_tool('open_project', {'project_id': proj_a2['id']})).structured_content['project_handle']

            # Missing handle rejected.
            missing = await client_a.call_tool('search', {'query': 'copper birds'})
            assert missing.is_error
            assert missing.structured_content['error']['code'] == 'missing_project_handle'

            # Forged, tampered, and cross-library handles rejected.
            flipped_handle = h_a1[:-1] + ('A' if h_a1[-1] != 'A' else 'B')
            for bad_handle in ('not-a-handle', flipped_handle, handle_from_b):
                res = await client_a.call_tool('search', {'project_handle': bad_handle, 'query': 'copper birds'})
                assert res.is_error
                assert res.structured_content['error']['code'] == 'invalid_project_handle'

            # Produce a continuation on A1 (AgentOne).
            paged = await client_a.call_tool(
                'search',
                {'project_handle': h_a1, 'query': 'copper birds', 'page_size': 1},
            )
            assert not paged.is_error
            cont = paged.structured_content['continuation']
            assert cont is not None

            # Cross-project continuation replay rejected!
            cross_proj = await client_a.call_tool('continue_search', {'project_handle': h_a2, 'continuation': cont})
            assert cross_proj.is_error
            assert cross_proj.structured_content['error']['code'] == 'continuation_scope_mismatch'

            # Cross-agent continuation replay rejected!
            cross_agent = await client_a.call_tool(
                'continue_search',
                {'project_handle': h_a1_other_agent, 'continuation': cont},
            )
            assert cross_agent.is_error
            assert cross_agent.structured_content['error']['code'] == 'continuation_scope_mismatch'

            # Tampered continuation rejected!
            flipped_cont = cont[:-1] + ('A' if cont[-1] != 'A' else 'B')
            tampered_cont = await client_a.call_tool(
                'continue_search',
                {'project_handle': h_a1, 'continuation': flipped_cont},
            )
            assert tampered_cont.is_error
            assert tampered_cont.structured_content['error']['code'] == 'invalid_continuation'

            # Archive A1 live -> existing handle is now rejected!
            lib_a.archive_project(proj_a1['id'])
            after_archive = await client_a.call_tool('search', {'project_handle': h_a1, 'query': 'copper birds'})
            assert after_archive.is_error
            assert after_archive.structured_content['error']['code'] == 'project_archived'

            after_archive_cont = await client_a.call_tool(
                'continue_search',
                {'project_handle': h_a1, 'continuation': cont},
            )
            assert after_archive_cont.is_error
            assert after_archive_cont.structured_content['error']['code'] == 'project_archived'

            # Unarchive A1 and delete the continuation snapshot -> continuation_expired!
            lib_a.unarchive_project(proj_a1['id'])
            cont_dir = lib_a.state / MCP_STATE_DIRNAME / CONTINUATIONS_DIRNAME
            for snap in cont_dir.glob('*.json'):
                snap.unlink()
            expired = await client_a.call_tool('continue_search', {'project_handle': h_a1, 'continuation': cont})
            assert expired.is_error
            assert expired.structured_content['error']['code'] == 'continuation_expired'

    anyio.run(exercise_security)


def test_work_record_attribution_live_toggle_export_and_tamper_refusal(tmp_path):
    """Enabled projects record attributed agent_search entries; disabled record nothing; tampered fails closed."""
    root = tmp_path / 'books'
    lib = _seed_synthetic_library(root)
    course = lib.create_course(term='Spring 2027', title='Biblical Interpretation')
    course_project = lib.create_project(title='Exegesis Paper', course_id=course['id'])
    standalone_project = lib.create_project(title='Personal Notes')

    assert course_project['work_record_enabled'] is True
    assert standalone_project['work_record_enabled'] is False

    async def exercise_work_records() -> None:
        params = _stdio_params(root, '--agent-name', 'Codex CLI')
        async with Client(
            stdio_client(params),
            client_info=types.Implementation(name='IgnoredWhenDefaultSet', version='1.0'),
            mode='auto',
        ) as client:
            await client.list_tools()

            # Standalone project (work record OFF): zero entries created!
            h_standalone = (
                await client.call_tool('open_project', {'project_id': standalone_project['id']})
            ).structured_content['project_handle']
            res_off = await client.call_tool(
                'search',
                {'project_handle': h_standalone, 'query': 'copper birds', 'page_size': 1},
            )
            assert not res_off.is_error
            assert res_off.structured_content['work_record_recorded'] is False
            assert res_off.structured_content['work_record_entry_id'] is None
            standalone_dir = lib.state / WORK_RECORDS_DIRNAME / standalone_project['id']
            assert not standalone_dir.exists()

            # Enable standalone work record live -> next call with same handle records!
            lib.set_project_work_record(standalone_project['id'], enabled=True)
            res_on = await client.call_tool(
                'continue_search',
                {'project_handle': h_standalone, 'continuation': res_off.structured_content['continuation']},
            )
            assert not res_on.is_error
            assert res_on.structured_content['work_record_recorded'] is True
            assert res_on.structured_content['work_record_entry_id'] is not None
            assert lib.verify_work_record(standalone_project['id'])['valid'] is True

            # Course project (work record ON by default): search + continue_search both recorded and attributed!
            opened_course = await client.call_tool('open_project', {'project_id': course_project['id']})
            assert opened_course.structured_content['actor'] == {
                'kind': 'agent',
                'id': 'agent_codex-cli',
                'name': 'Codex CLI',
            }
            h_course = opened_course.structured_content['project_handle']
            s1 = await client.call_tool(
                'search',
                {'project_handle': h_course, 'query': 'copper birds', 'page_size': 2},
            )
            assert not s1.is_error
            assert s1.structured_content['work_record_recorded'] is True
            s2 = await client.call_tool(
                'continue_search',
                {'project_handle': h_course, 'continuation': s1.structured_content['continuation']},
            )
            assert not s2.is_error
            assert s2.structured_content['work_record_recorded'] is True

            # Verify intact hash chain and readable exports.
            wr = lib.project_work_record(course_project['id'])
            assert wr['verification']['valid'] is True
            assert wr['verification']['entry_count'] == 3  # enabled + search + continue_search
            agent_entries = [e for e in wr['entries'] if e['entry_type'] == 'agent_search']
            assert len(agent_entries) == 2
            for entry in agent_entries:
                assert entry['actor'] == {'kind': 'agent', 'id': 'agent_codex-cli', 'name': 'Codex CLI'}
                assert entry['producer'] == MCP_PRODUCER
                assert entry['category'] == 'ai_assistance'
                assert entry['attestation'] == 'system_recorded'

            html_export = lib.export_work_record(course_project['id'], fmt='html')['content']
            md_export = lib.export_work_record(course_project['id'], fmt='markdown')['content']
            assert 'Codex CLI' in html_export and 'copper birds' in html_export
            assert 'Codex CLI' in md_export and 'copper birds' in md_export

            # Tamper with the work-record log -> MCP search must fail closed!
            log_path = lib.state / WORK_RECORDS_DIRNAME / course_project['id'] / LOG_FILENAME
            tampered_text = log_path.read_text(encoding='utf-8').replace('copper birds', 'altered query', 1)
            log_path.write_text(tampered_text, encoding='utf-8')
            refused = await client.call_tool('search', {'project_handle': h_course, 'query': 'stone bridge'})
            assert refused.is_error
            assert refused.structured_content['error']['code'] == 'work_record_integrity_error'

    anyio.run(exercise_work_records)


def test_no_unapproved_paid_calls_and_zero_replay_on_continuation(tmp_path, monkeypatch):
    """Invariant 4: exact=True stays wholly local; continue_search never replays search/semantic calls."""
    root = tmp_path / 'books'
    lib = _seed_synthetic_library(root)
    project = lib.create_project(title='Budget Guard Project')

    # Configure fake approved semantic settings to verify exact=True ignores it and continue_search never replays it.
    config_path = lib.state / 'config.json'
    config = json.loads(config_path.read_text(encoding='utf-8')) if config_path.exists() else {}
    config['semantic'] = {'enabled': True, 'full_build_approved': True, 'engine': 'openai'}
    config_path.write_text(json.dumps(config), encoding='utf-8')

    semantic_calls: list[str] = []

    def fake_semantic_search(_lib, query, limit=60):
        semantic_calls.append(query)
        return []

    import book_library.semantic_library as sem_lib

    monkeypatch.setattr(sem_lib, 'search', fake_semantic_search)
    monkeypatch.setenv('OPENAI_API_KEY', 'not-a-real-key')

    server = create_mcp_server(lib)

    async def exercise_inproc() -> None:
        async with Client(
            server,
            client_info=types.Implementation(name='BudgetGuardAgent', version='1.0'),
            mode='auto',
        ) as client:
            await client.list_tools()
            handle = (
                await client.call_tool('open_project', {'project_id': project['id']})
            ).structured_content['project_handle']

            # Default exact=True must NEVER call semantic_library.search even when semantic is enabled!
            res_exact = await client.call_tool('search', {'project_handle': handle, 'query': 'copper birds'})
            assert not res_exact.is_error
            assert semantic_calls == []

            # Explicit exact=False calls semantic_library.search ONCE on search, and ZERO times on continue_search!
            res_p1 = await client.call_tool(
                'search',
                {'project_handle': handle, 'query': 'copper birds', 'exact': False, 'page_size': 1},
            )
            assert not res_p1.is_error
            assert len(semantic_calls) == 1
            cont = res_p1.structured_content['continuation']
            assert cont is not None

            res_p2 = await client.call_tool(
                'continue_search',
                {'project_handle': handle, 'continuation': cont},
            )
            assert not res_p2.is_error
            assert len(semantic_calls) == 1  # Zero replay on continuation!

    anyio.run(exercise_inproc)
    assert not (lib.state / 'costs.jsonl').exists()


def test_continuation_staleness_warning_and_snapshot_pruning(tmp_path):
    """Index changes surface a warning on continuation; snapshot directory stays pruned and 0600."""
    root = tmp_path / 'books'
    lib = _seed_synthetic_library(root)
    project = lib.create_project(title='Staleness Check')
    server = create_mcp_server(lib)

    async def exercise_stale() -> None:
        async with Client(
            server,
            client_info=types.Implementation(name='StaleAgent', version='1.0'),
            mode='auto',
        ) as client:
            await client.list_tools()
            handle = (
                await client.call_tool('open_project', {'project_id': project['id']})
            ).structured_content['project_handle']
            p1 = await client.call_tool(
                'search',
                {'project_handle': handle, 'query': 'copper birds', 'page_size': 1},
            )
            assert not p1.is_error
            cont = p1.structured_content['continuation']
            assert cont is not None

            # Force an index rebuild to advance generation ID.
            lib.sync(rebuild=True, semantic=False)

            p2 = await client.call_tool(
                'continue_search',
                {'project_handle': handle, 'continuation': cont},
            )
            assert not p2.is_error
            assert any('index changed' in w.lower() for w in p2.structured_content['warnings'])

    anyio.run(exercise_stale)

    # Check key permissions and snapshot pruning cap.
    key_path = lib.state / MCP_STATE_DIRNAME / SIGNING_KEY_FILENAME
    assert key_path.is_file()
    assert (key_path.stat().st_mode & 0o777) == 0o600

    for i in range(MAX_CONTINUATION_SNAPSHOTS + 6):
        save_search_snapshot(
            lib,
            project_id=project['id'],
            actor_id='agent_pruner',
            index_generation='gen-1',
            search_payload={'query': f'q{i}', 'direct': [], 'connections': []},
            now_ts=1_700_000_000.0 + i,
        )
    cont_dir = lib.state / MCP_STATE_DIRNAME / CONTINUATIONS_DIRNAME
    snapshots = list(cont_dir.glob('*.json'))
    assert len(snapshots) <= MAX_CONTINUATION_SNAPSHOTS
    for snap in snapshots:
        assert (snap.stat().st_mode & 0o777) == 0o600


def test_handle_negative_boundaries_and_cli_startup_errors(tmp_path, monkeypatch, capsys):
    """Negative boundary tests for handles/continuations, passage notes, symlinks, and CLI startup stderr hygiene."""
    root = tmp_path / 'books'
    lib = _seed_synthetic_library(root)
    project = lib.create_project(title='Boundary Project')

    # Verify handle fails when no signing key exists yet.
    with pytest.raises(Exception) as exc_info:
        verify_project_handle(lib, 'rrph1.abc.def')
    assert exc_info.value.code == 'invalid_project_handle'

    # Passage with a string `notes` annotation must serialize cleanly with full CLI parity.
    first_hit = lib.search('copper birds', engine='exact')['direct'][0]
    lib.annotate(
        first_hit['id'],
        {
            'field': 'notes',
            'value': 'Synthetic passage research note verifying string notes field.',
            'evidence': 'Synthetic test fixture note.',
            'origin': 'user',
            'status': 'confirmed',
        },
    )
    lib.sync(semantic=False)
    cli_with_note = _cli_search_json(root, 'copper birds', '--exact')
    noted_cli_hit = next(h for h in cli_with_note['direct'] if h['id'] == first_hit['id'])
    assert noted_cli_hit['notes'] == 'Synthetic passage research note verifying string notes field.'

    server = create_mcp_server(lib)

    async def exercise_notes_and_corrupt_snapshot() -> None:
        async with Client(
            server,
            client_info=types.Implementation(name='BoundaryAgent', version='1.0'),
            mode='auto',
        ) as client:
            await client.list_tools()
            handle = (
                await client.call_tool('open_project', {'project_id': project['id']})
            ).structured_content['project_handle']
            res = await client.call_tool('search', {'project_handle': handle, 'query': 'copper birds', 'page_size': 20})
            assert not res.is_error
            noted_mcp_hit = next(h for h in res.structured_content['direct'] if h['id'] == first_hit['id'])
            assert noted_mcp_hit['notes'] == noted_cli_hit['notes']

            # Corrupt a saved continuation snapshot on disk (valid outer fields, wrong-typed `warnings`).
            paged = await client.call_tool('search', {'project_handle': handle, 'query': 'copper birds', 'page_size': 1})
            assert not paged.is_error
            cont = paged.structured_content['continuation']
            assert cont is not None
            cont_dir = lib.state / MCP_STATE_DIRNAME / CONTINUATIONS_DIRNAME
            snap_files = list(cont_dir.glob('*.json'))
            assert snap_files
            for snap in snap_files:
                data = json.loads(snap.read_text(encoding='utf-8'))
                data['search_payload']['warnings'] = 'not-a-list'
                snap.write_text(json.dumps(data), encoding='utf-8')
            corrupt_res = await client.call_tool('continue_search', {'project_handle': handle, 'continuation': cont})
            assert corrupt_res.is_error
            assert corrupt_res.structured_content['error']['code'] == 'continuation_expired'

    anyio.run(exercise_notes_and_corrupt_snapshot)

    # Continuation with offset (0, 0) must be rejected.
    snap_id = save_search_snapshot(
        lib,
        project_id=project['id'],
        actor_id='agent_test',
        index_generation=None,
        search_payload={'query': 'test', 'direct': [{'id': 'p1'}], 'connections': []},
    )
    bad_zero_token = issue_search_continuation(
        lib,
        project_id=project['id'],
        actor_id='agent_test',
        snapshot_id=snap_id,
        direct_offset=0,
        connections_offset=0,
        page_index=1,
        page_size=5,
        max_chars=5000,
    )
    with pytest.raises(Exception) as cont_exc:
        verify_search_continuation(
            lib,
            bad_zero_token,
            expected_project_id=project['id'],
            expected_actor_id='agent_test',
        )
    assert cont_exc.value.code == 'invalid_continuation'

    # Symlinked signing key must be refused without following the link.
    outside_key = tmp_path / 'outside.key'
    outside_key.write_bytes(b'x' * 32)
    key_path = lib.state / MCP_STATE_DIRNAME / SIGNING_KEY_FILENAME
    key_path.unlink()
    key_path.symlink_to(outside_key)
    with pytest.raises(ValueError, match='ordinary file'):
        verify_project_handle(lib, 'rrph1.abc.def')

    # CLI rejects invalid --agent-name and regular-file --root on stderr with zero stdout!
    monkeypatch.setattr(sys, 'argv', ['library', '--root', str(root), 'mcp', '--agent-name', 'bad\nagent'])
    rc = cli_main()
    captured = capsys.readouterr()
    assert rc == 1
    assert captured.out == ''
    assert 'Agent name' in captured.err

    regular_file = tmp_path / 'not-a-dir.txt'
    regular_file.write_text('hello', encoding='utf-8')
    monkeypatch.setattr(sys, 'argv', ['library', '--root', str(regular_file), 'mcp'])
    rc2 = cli_main()
    captured2 = capsys.readouterr()
    assert rc2 == 1
    assert captured2.out == ''
    assert 'directory' in captured2.err.lower()

    dangling_root = tmp_path / 'dangling-root'
    dangling_root.symlink_to(tmp_path / 'nonexistent-target')
    monkeypatch.setattr(sys, 'argv', ['library', '--root', str(dangling_root), 'mcp'])
    rc3 = cli_main()
    captured3 = capsys.readouterr()
    assert rc3 == 1
    assert captured3.out == ''
    assert 'directory' in captured3.err.lower()


def test_verifier_regressions_symlinks_corrupt_snapshots_and_eviction(tmp_path, capsys):
    """Regression coverage for same-dir snapshot symlinks, corrupt snapshot fields, work-record purity, and non-self-eviction."""
    root = tmp_path / 'books'
    lib = _seed_synthetic_library(root)
    course = lib.create_course(term='Spring 2027', title='Verification Seminar')
    project = lib.create_project(title='Snapshot Guard Project', course_id=course['id'])
    assert project['work_record_enabled'] is True

    server = create_mcp_server(lib)
    cont_dir = lib.state / MCP_STATE_DIRNAME / CONTINUATIONS_DIRNAME

    async def exercise_regressions() -> None:
        async with Client(
            server,
            client_info=types.Implementation(name='RegressionAgent', version='1.0'),
            mode='auto',
        ) as client:
            tools_res = await client.list_tools()
            open_tool = next(t for t in tools_res.tools if t.name == 'open_project')
            agent_desc = open_tool.input_schema['properties']['agent_name']['description']
            assert '--agent-name' in agent_desc and 'clientInfo.name' in agent_desc

            handle = (
                await client.call_tool('open_project', {'project_id': project['id']})
            ).structured_content['project_handle']
            paged = await client.call_tool(
                'search',
                {'project_handle': handle, 'query': 'copper birds', 'page_size': 1},
            )
            assert not paged.is_error
            cont = paged.structured_content['continuation']
            assert cont is not None

            wr_before = lib.verify_work_record(project['id'])
            assert wr_before['valid'] is True
            before_count = wr_before['entry_count']

            snap_files = list(cont_dir.glob('*.json'))
            assert len(snap_files) == 1
            snap_path = snap_files[0]
            valid_snapshot = json.loads(snap_path.read_text(encoding='utf-8'))

            # 1. Corrupt snapshot mutations must fail cleanly with continuation_expired,
            # never leak pydantic.dev URLs, and never pollute the append-only work record.
            mutations = [
                lambda d: d.__setitem__('schema_version', True),
                lambda d: d['search_payload'].__setitem__('focus', 123),
                lambda d: d['search_payload'].__setitem__('mode', 'bogus-mode'),
                lambda d: d['search_payload'].__setitem__('direct', [{'id': 'p1'}, {'id': 'p2'}]),
                lambda d: d['search_payload'].__setitem__('warnings', [123]),
                lambda d: d['search_payload'].__setitem__('filters', {'author': 'bad\nfilter'}),
                lambda d: d['search_payload'].__setitem__('query', 'bad\x00query'),
                lambda d: d['search_payload'].__setitem__('holdings_gap', 999),
                lambda d: d.__setitem__('index_generation', 42),
            ]
            for mutate in mutations:
                mutated = json.loads(json.dumps(valid_snapshot))
                mutate(mutated)
                snap_path.write_text(json.dumps(mutated), encoding='utf-8')
                res = await client.call_tool(
                    'continue_search',
                    {'project_handle': handle, 'continuation': cont},
                )
                assert res.is_error is True
                assert res.structured_content['error']['code'] == 'continuation_expired'
                assert 'pydantic.dev' not in res.content[0].text
                wr_now = lib.verify_work_record(project['id'])
                assert wr_now['valid'] is True
                assert wr_now['entry_count'] == before_count

            # 2. Same-directory symlink (to decoy file and dangling) must be refused without following.
            decoy = cont_dir / 'decoy.tmp'
            decoy.write_text(json.dumps(valid_snapshot), encoding='utf-8')
            snap_path.unlink()
            snap_path.symlink_to(decoy.name)
            same_dir_link_res = await client.call_tool(
                'continue_search',
                {'project_handle': handle, 'continuation': cont},
            )
            assert same_dir_link_res.is_error is True
            assert same_dir_link_res.structured_content['error']['code'] == 'tool_error'
            assert 'ordinary file' in same_dir_link_res.structured_content['error']['message']

            decoy.unlink()  # Now snap_path is a dangling same-directory symlink.
            dangling_link_res = await client.call_tool(
                'continue_search',
                {'project_handle': handle, 'continuation': cont},
            )
            assert dangling_link_res.is_error is True
            assert dangling_link_res.structured_content['error']['code'] == 'tool_error'
            assert 'ordinary file' in dangling_link_res.structured_content['error']['message']
            assert lib.verify_work_record(project['id'])['entry_count'] == before_count
            snap_path.unlink()

    anyio.run(exercise_regressions)

    # 3. CLI help accurately documents --agent-name precedence over clientInfo.name.
    with pytest.raises(SystemExit) as help_exit:
        cli_parser().parse_args(['mcp', '--help'])
    assert help_exit.value.code == 0
    mcp_help = capsys.readouterr().out
    assert 'overrides clientInfo.name' in mcp_help

    # 4. save_search_snapshot must NEVER self-evict the newly written snapshot even when
    # 64 existing live snapshots have future mtimes / tied timestamps.
    base_ts = 1_800_000_000.0
    for i in range(MAX_CONTINUATION_SNAPSHOTS):
        sid = save_search_snapshot(
            lib,
            project_id=project['id'],
            actor_id='agent_burst',
            index_generation='gen-1',
            search_payload={'query': f'burst {i}', 'direct': [], 'connections': []},
            now_ts=base_ts,
        )
        p = cont_dir / f'{sid}.json'
        os.utime(p, (base_ts + 3600, base_ts + 3600))

    newest = save_search_snapshot(
        lib,
        project_id=project['id'],
        actor_id='agent_burst',
        index_generation='gen-1',
        search_payload={'query': 'newest', 'direct': [], 'connections': []},
        now_ts=base_ts,
    )
    assert (cont_dir / f'{newest}.json').is_file()
    assert len(list(cont_dir.glob('*.json'))) == MAX_CONTINUATION_SNAPSHOTS


def test_coderabbit_preemption_surrogates_pending_governance_locks_and_corrupt_store(tmp_path):
    """Verify unpaired surrogates, pending governance/work-record crash recovery, lock symlinks, and corrupt store isolation."""
    from book_library.mcp_server.handles import CONTINUATIONS_LOCK_FILENAME, SIGNING_LOCK_FILENAME
    from book_library.projects import STORE_FILENAME
    from book_library.work_record.chain import build_entry, build_pending, canonical_json
    from book_library.work_record.models import Actor
    from book_library.work_record.store import PENDING_FILENAME

    root = tmp_path / 'books'
    lib = _seed_synthetic_library(root)
    course = lib.create_course(term='Spring 2027', title='Recovery Seminar')
    course_proj = lib.create_project(title='Pending Pause Project', course_id=course['id'])
    standalone_proj = lib.create_project(title='Pending Enable Project')
    pending_log_proj = lib.create_project(title='Pending Crash Log Project', course_id=course['id'])

    server = create_mcp_server(lib)
    projects_path = lib.state / STORE_FILENAME

    async def exercise_preemption() -> None:
        async with Client(
            server,
            client_info=types.Implementation(name='PreemptAgent', version='1.0'),
            mode='auto',
        ) as client:
            await client.list_tools()

            # 1. Unpaired UTF-16 surrogates rejected cleanly at tool input boundary.
            bad_agent = await client.call_tool(
                'open_project',
                {'project_id': course_proj['id'], 'agent_name': 'Bad\ud800Agent'},
            )
            assert bad_agent.is_error is True
            assert bad_agent.structured_content['error']['code'] == 'invalid_arguments'

            h_course = (
                await client.call_tool('open_project', {'project_id': course_proj['id']})
            ).structured_content['project_handle']
            h_standalone = (
                await client.call_tool('open_project', {'project_id': standalone_proj['id']})
            ).structured_content['project_handle']
            h_pending_log = (
                await client.call_tool('open_project', {'project_id': pending_log_proj['id']})
            ).structured_content['project_handle']

            bad_query = await client.call_tool(
                'search',
                {'project_handle': h_course, 'query': 'copper \ud800 birds'},
            )
            assert bad_query.is_error is True
            assert bad_query.structured_content['error']['code'] == 'invalid_arguments'

            # Snapshot with unpaired surrogate inside warnings/holdings_gap fails cleanly as continuation_expired.
            paged = await client.call_tool(
                'search',
                {'project_handle': h_standalone, 'query': 'copper birds', 'page_size': 1},
            )
            assert not paged.is_error
            cont = paged.structured_content['continuation']
            cont_dir = lib.state / MCP_STATE_DIRNAME / CONTINUATIONS_DIRNAME
            snap_path = next(cont_dir.glob('*.json'))
            raw_snap = json.loads(snap_path.read_text(encoding='utf-8'))
            raw_snap['search_payload']['warnings'] = ['bad\ud800warning']
            snap_path.write_text(json.dumps(raw_snap, ensure_ascii=True), encoding='utf-8')
            bad_snap = await client.call_tool(
                'continue_search',
                {'project_handle': h_standalone, 'continuation': cont},
            )
            assert bad_snap.is_error is True
            assert bad_snap.structured_content['error']['code'] == 'continuation_expired'

            # 2. Pending governance event (False -> True) on standalone_proj flushes before search & records!
            store_data = json.loads(projects_path.read_text(encoding='utf-8'))
            store_data['projects'][standalone_proj['id']]['work_record_pending_event'] = {
                'entry_id': 'wre_pendingenable0001',
                'entry_type': 'work_record_enabled',
                'producer': 'reading_room',
                'summary': 'Enabled Project work record.',
                'details': {'enabled': True, 'source': 'project'},
                'target_updates': {'work_record_enabled': True},
            }
            projects_path.write_text(json.dumps(store_data), encoding='utf-8')

            res_en = await client.call_tool(
                'search',
                {'project_handle': h_standalone, 'query': 'copper birds'},
            )
            assert not res_en.is_error, res_en.content
            assert res_en.structured_content['work_record_recorded'] is True
            wr_en = lib.project_work_record(standalone_proj['id'])
            assert wr_en['enabled'] is True
            assert wr_en['verification']['valid'] is True
            assert [e['entry_type'] for e in wr_en['entries']] == ['work_record_enabled', 'agent_search']

            # 3. Pending governance event (True -> False) on course_proj flushes cleanly; search succeeds without recording!
            store_data = json.loads(projects_path.read_text(encoding='utf-8'))
            store_data['projects'][course_proj['id']]['work_record_pending_event'] = {
                'entry_id': 'wre_pendingpause0001',
                'entry_type': 'work_record_disabled',
                'producer': 'reading_room',
                'summary': 'Paused Project work record. Existing entries remain intact.',
                'details': {'enabled': False, 'retained': True},
                'target_updates': {'work_record_enabled': False},
            }
            projects_path.write_text(json.dumps(store_data), encoding='utf-8')

            res_dis = await client.call_tool(
                'search',
                {'project_handle': h_course, 'query': 'copper birds'},
            )
            assert not res_dis.is_error, res_dis.content
            assert res_dis.structured_content['work_record_recorded'] is False
            assert res_dis.structured_content['work_record_entry_id'] is None
            wr_dis = lib.project_work_record(course_proj['id'])
            assert wr_dis['enabled'] is False
            assert wr_dis['verification']['valid'] is True
            assert wr_dis['entries'][-1]['entry_type'] == 'work_record_disabled'

            # 4. Staged crash-recovery pending.json in work-records/ recovers cleanly during MCP search!
            rec_dir = lib.state / WORK_RECORDS_DIRNAME / pending_log_proj['id']
            existing = lib.project_work_record(pending_log_proj['id'])['entries']
            assert len(existing) == 1
            staged_entry = build_entry(
                record_id=pending_log_proj['id'],
                seq=2,
                prev_hash=existing[-1]['content_hash'],
                actor=Actor.user(),
                entry_type='author_note',
                category='author_work',
                producer='reading_room',
                attestation='system_recorded',
                summary='Staged before simulated crash.',
                details={},
                entry_id='wre_stagedbeforemcp01',
            )
            pending_payload = build_pending(
                record_id=pending_log_proj['id'],
                expected_entry_count=1,
                expected_head_seq=1,
                expected_head_hash=existing[-1]['content_hash'],
                entry=staged_entry,
            )
            (rec_dir / PENDING_FILENAME).write_text(json.dumps(pending_payload), encoding='utf-8')
            with (rec_dir / LOG_FILENAME).open('ab') as log_f:
                log_f.write((canonical_json(staged_entry.to_dict()) + '\n').encode('utf-8'))

            res_rec = await client.call_tool(
                'search',
                {'project_handle': h_pending_log, 'query': 'copper birds'},
            )
            assert not res_rec.is_error, res_rec.content
            assert res_rec.structured_content['work_record_recorded'] is True
            wr_rec = lib.project_work_record(pending_log_proj['id'])
            assert wr_rec['verification']['valid'] is True
            assert [e['entry_type'] for e in wr_rec['entries']] == [
                'work_record_enabled',
                'author_note',
                'agent_search',
            ]
            assert not (rec_dir / PENDING_FILENAME).exists()

            # 5. Corrupt projects.json reports tool_error (not invalid_arguments misblaming project_id),
            # while core Library.search remains unaffected.
            saved_projects = projects_path.read_text(encoding='utf-8')
            projects_path.write_text('{"corrupt": true, "projects": "not-an-object"}', encoding='utf-8')
            try:
                corrupt_open = await client.call_tool('open_project', {'project_id': course_proj['id']})
                assert corrupt_open.is_error is True
                assert corrupt_open.structured_content['error']['code'] == 'tool_error'
                corrupt_list = await client.call_tool('list_projects', {})
                assert corrupt_list.is_error is True
                assert corrupt_list.structured_content['error']['code'] == 'tool_error'
                assert len(lib.search('copper birds', engine='exact')['direct']) >= 4
            finally:
                projects_path.write_text(saved_projects, encoding='utf-8')

            # 6. Symlinked lock files inside .library/mcp/ are refused without following.
            mcp_dir = lib.state / MCP_STATE_DIRNAME
            outside_target = tmp_path / 'outside-lock.txt'
            outside_target.write_text('do-not-touch', encoding='utf-8')

            cont_lock = mcp_dir / CONTINUATIONS_LOCK_FILENAME
            if cont_lock.exists():
                cont_lock.unlink()
            cont_lock.symlink_to(outside_target)
            wr_before_lock_refusal = lib.project_work_record(pending_log_proj['id'])['verification']['entry_count']
            try:
                lock_refused = await client.call_tool(
                    'search',
                    {'project_handle': h_pending_log, 'query': 'copper birds', 'page_size': 1},
                )
                assert lock_refused.is_error is True
                assert 'ordinary file' in lock_refused.structured_content['error']['message']
            finally:
                cont_lock.unlink()
            assert lib.project_work_record(pending_log_proj['id'])['verification']['entry_count'] == wr_before_lock_refusal

            sign_lock = mcp_dir / SIGNING_LOCK_FILENAME
            if sign_lock.exists():
                sign_lock.unlink()
            sign_lock.symlink_to(outside_target)
            try:
                sign_refused = await client.call_tool('open_project', {'project_id': pending_log_proj['id']})
                assert sign_refused.is_error is True
                assert 'ordinary file' in sign_refused.structured_content['error']['message']
            finally:
                sign_lock.unlink()

            assert outside_target.read_text(encoding='utf-8') == 'do-not-touch'

    anyio.run(exercise_preemption)


def test_open_project_flushes_pending_governance_and_tampered_pending_blocks_before_search(tmp_path):
    """open_project flushes staged pending governance; tampered pending enable blocks BEFORE lib.search runs."""
    root = tmp_path / 'books'
    lib = _seed_synthetic_library(root)
    proj_flush = lib.create_project(
        title='Original Title',
        ai_policy='Original policy.',
        work_record_enabled=False,
    )
    proj_tamper = lib.create_project(
        title='Tampered Pending Project',
        work_record_enabled=True,
    )
    lib.set_project_work_record(proj_tamper['id'], enabled=False)

    projects_path = lib.state / 'projects.json'

    # 1. Stage pending governance event with target_updates on proj_flush, then call open_project over live stdio.
    store_data = json.loads(projects_path.read_text(encoding='utf-8'))
    store_data['projects'][proj_flush['id']]['work_record_pending_event'] = {
        'entry_id': 'wre_openflush00001',
        'entry_type': 'work_record_enabled',
        'producer': 'reading_room',
        'summary': 'Enabled Project work record.',
        'details': {'enabled': True, 'source': 'project'},
        'target_updates': {
            'work_record_enabled': True,
            'title': 'Flushed Essay Title',
            'ai_policy': 'Updated AI policy after flush.',
        },
    }
    projects_path.write_text(json.dumps(store_data), encoding='utf-8')

    async def exercise_open_flush():
        async with Client(
            _stdio_params(root, '--agent-name', 'FlushAgent'),
            client_info=types.Implementation(name='FlushClient', version='1.0'),
        ) as client:
            opened = await client.call_tool('open_project', {'project_id': proj_flush['id']})
            assert not opened.is_error, opened.content
            proj_out = opened.structured_content['project']
            assert proj_out['work_record_enabled'] is True
            assert proj_out['title'] == 'Flushed Essay Title'
            assert proj_out['ai_policy'] == 'Updated AI policy after flush.'
            assert proj_out['effective_ai_policy'] == 'Updated AI policy after flush.'

            # Also open a handle for proj_tamper before tampering its work record on disk.
            tamper_opened = await client.call_tool('open_project', {'project_id': proj_tamper['id']})
            assert not tamper_opened.is_error, tamper_opened.content
            return tamper_opened.structured_content['project_handle']

    h_tamper = anyio.run(exercise_open_flush)

    # Confirm raw projects.json on disk cleared work_record_pending_event and work record is valid.
    flushed_store = json.loads(projects_path.read_text(encoding='utf-8'))
    assert flushed_store['projects'][proj_flush['id']].get('work_record_pending_event') is None
    assert flushed_store['projects'][proj_flush['id']]['title'] == 'Flushed Essay Title'
    wr_flush = lib.project_work_record(proj_flush['id'])
    assert wr_flush['enabled'] is True
    assert wr_flush['verification']['valid'] is True
    assert [e['entry_type'] for e in wr_flush['entries']] == ['work_record_enabled']

    # 2. Tamper proj_tamper's work record on disk AND stage a pending False -> True governance event.
    log_path = lib.state / WORK_RECORDS_DIRNAME / proj_tamper['id'] / LOG_FILENAME
    lines = log_path.read_text(encoding='utf-8').splitlines()
    first = json.loads(lines[0])
    first['summary'] = 'Tampered history.'
    lines[0] = json.dumps(first)
    log_path.write_text('\n'.join(lines) + '\n', encoding='utf-8')

    store_data = json.loads(projects_path.read_text(encoding='utf-8'))
    store_data['projects'][proj_tamper['id']]['work_record_pending_event'] = {
        'entry_id': 'wre_tamperpending001',
        'entry_type': 'work_record_enabled',
        'producer': 'reading_room',
        'summary': 'Enabled Project work record.',
        'details': {'enabled': True, 'source': 'project'},
        'target_updates': {'work_record_enabled': True},
    }
    projects_path.write_text(json.dumps(store_data), encoding='utf-8')

    # Spy on lib.search and verify MCP search fails closed with work_record_integrity_error BEFORE calling lib.search!
    search_calls = 0
    real_search = lib.search

    def spy_search(*args, **kwargs):
        nonlocal search_calls
        search_calls += 1
        return real_search(*args, **kwargs)

    lib.search = spy_search  # type: ignore[method-assign]

    async def exercise_tamper_spy():
        server = create_mcp_server(lib, default_agent_name='SpyAgent')
        async with Client(server, client_info=types.Implementation(name='SpyClient', version='1.0')) as client:
            res = await client.call_tool(
                'search',
                {'project_handle': h_tamper, 'query': 'copper birds'},
            )
            assert res.is_error is True
            assert res.structured_content['error']['code'] == 'work_record_integrity_error'

    anyio.run(exercise_tamper_spy)
    assert search_calls == 0


def test_stdio_wire_resilience_against_surrogate_client_info_and_corrupt_snapshots(tmp_path):
    """Real-stdio & MCP Server tests for untrusted surrogate clientInfo and corrupt/NaN/wrong-typed snapshots."""
    root = tmp_path / 'books'
    lib = _seed_synthetic_library(root)
    proj = lib.create_project(title='Wire Resilience Essay', work_record_enabled=True)

    # 1a. Untrusted clientInfo with unpaired UTF-16 surrogates delivered to create_mcp_server (no --agent-name):
    #     sanitized cleanly in open_project and in search work-record details without raising!
    async def exercise_surrogate_client_info():
        server = create_mcp_server(lib)
        async with Client(
            server,
            client_info=types.Implementation(name='Wire\ud800Agent', version='1.\ud8000'),
        ) as client:
            opened = await client.call_tool('open_project', {'project_id': proj['id']})
            assert not opened.is_error, opened.content
            assert opened.structured_content['actor']['name'] == 'Wire Agent'
            handle = opened.structured_content['project_handle']

            searched = await client.call_tool(
                'search',
                {'project_handle': handle, 'query': 'copper birds', 'page_size': 1},
            )
            assert not searched.is_error, searched.content
            assert searched.structured_content['work_record_recorded'] is True
            cont = searched.structured_content['continuation']
            assert cont is not None

        # All-surrogate clientInfo falls back cleanly to 'MCP agent'.
        server_fallback = create_mcp_server(lib)
        async with Client(
            server_fallback,
            client_info=types.Implementation(name='\ud800\udfff', version='\ud800'),
        ) as client_fallback:
            opened_fb = await client_fallback.call_tool('open_project', {'project_id': proj['id']})
            assert not opened_fb.is_error, opened_fb.content
            assert opened_fb.structured_content['actor']['name'] == 'MCP agent'

            # Unknown extra argument key containing a lone surrogate returns UTF-8-safe invalid_arguments.
            bad_key_res = await client_fallback.call_tool('list_projects', {'bad\ud800key': 1})
            assert bad_key_res.is_error is True
            assert bad_key_res.structured_content['error']['code'] == 'invalid_arguments'
            json.dumps(bad_key_res.structured_content, ensure_ascii=False, allow_nan=False).encode('utf-8')

        return handle, cont

    handle, cont = anyio.run(exercise_surrogate_client_info)

    wr = lib.project_work_record(proj['id'])
    assert wr['verification']['valid'] is True
    assert wr['entries'][-1]['actor']['name'] == 'Wire Agent'
    assert wr['entries'][-1]['details']['client_name'] == 'Wire Agent'
    assert wr['entries'][-1]['details']['client_version'] == '1. 0'

    # 1b. Over real stdio, a malformed raw JSON-RPC frame carrying a lone \ud800 escape does NOT crash
    #     the server; subsequent valid requests succeed cleanly with rc == 0.
    clean_env = {
        'io.modelcontextprotocol/protocolVersion': '2026-07-28',
        'io.modelcontextprotocol/clientCapabilities': {},
        'io.modelcontextprotocol/clientInfo': {'name': 'WireProbe', 'version': '2.0'},
    }
    bad_surrogate_frame = {
        'jsonrpc': '2.0',
        'id': 900,
        'method': 'tools/call',
        'params': {
            '_meta': {
                'io.modelcontextprotocol/protocolVersion': '2026-07-28',
                'io.modelcontextprotocol/clientCapabilities': {},
                'io.modelcontextprotocol/clientInfo': {'name': 'Wire\ud800Agent', 'version': '1.\ud8000'},
            },
            'name': 'open_project',
            'arguments': {'project_id': proj['id']},
        },
    }
    good_frame = {
        'jsonrpc': '2.0',
        'id': 901,
        'method': 'tools/call',
        'params': {
            '_meta': clean_env,
            'name': 'list_projects',
            'arguments': {},
        },
    }
    env = {
        'PATH': os.environ.get('PATH', '/usr/bin:/bin'),
        'PYTHONPATH': str(REPO_ROOT / 'src'),
    }
    with subprocess.Popen(
        [sys.executable, '-m', 'book_library.cli', '--root', str(root), 'mcp'],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        cwd=str(REPO_ROOT),
    ) as proc:
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
        proc.stdin.write(json.dumps(bad_surrogate_frame, separators=(',', ':')) + '\n')
        proc.stdin.write(json.dumps(good_frame, separators=(',', ':')) + '\n')
        proc.stdin.flush()
        good_line = proc.stdout.readline()
        proc.stdin.close()
        trailing = proc.stdout.read()
        proc.stderr.read()
        rc = proc.wait(timeout=15)
    assert rc == 0
    assert trailing == ''
    good_resp = json.loads(good_line)
    assert good_resp['id'] == 901
    assert good_resp['result']['isError'] is False

    # 2. Mutate the saved snapshot with deep lone surrogates, raw NaN, and wrong-typed hit fields,
    #    then call continue_search over REAL stdio subprocess: zero crash (rc == 0), clean
    #    continuation_expired, and zero work-record pollution!
    cont_dir = lib.state / MCP_STATE_DIRNAME / CONTINUATIONS_DIRNAME
    snap_path = next(cont_dir.glob('*.json'))
    pristine_snap = json.loads(snap_path.read_text(encoding='utf-8'))
    wr_before = lib.project_work_record(proj['id'])['verification']['entry_count']

    def mutate_and_serialize(label: str) -> str:
        snap = json.loads(json.dumps(pristine_snap))
        sp = snap['search_payload']
        if label == 'coverage_surrogate':
            sp['coverage'] = {'note': 'bad\ud800coverage'}
        elif label == 'hit_text_surrogate':
            sp['direct'][0]['text'] = 'bad\ud800text'
        elif label == 'hit_id_surrogate':
            sp['direct'][0]['id'] = 'bad\ud800id'
        elif label == 'hit_segments_surrogate':
            sp['direct'][0]['segments'] = [{'text': 'bad\ud800seg'}]
        elif label == 'raw_nan_score':
            sp['direct'][0]['score'] = '__NAN_SENTINEL__'
            return json.dumps(snap, ensure_ascii=True).replace('"__NAN_SENTINEL__"', 'NaN')
        elif label == 'limitations_str':
            sp['direct'][0]['limitations'] = 'abc'
        elif label == 'score_bool':
            sp['direct'][0]['score'] = True
        elif label == 'title_int':
            sp['direct'][0]['title'] = 123
        elif label == 'excerpt_start_bool':
            sp['direct'][0]['excerpt_start'] = True
        elif label == 'segments_dict':
            sp['direct'][0]['segments'] = {}
        elif label == 'hit_id_control_char':
            sp['direct'][1]['id'] = 'p2\x00bad'
        elif label == 'hit_id_oversized':
            sp['direct'][1]['id'] = 'p' * 300
        elif label == 'filter_null_value':
            sp['filters'] = {'author': None}
        else:
            raise AssertionError(f'Unexpected case: {label}')
        return json.dumps(snap, ensure_ascii=True)

    for case_idx, label in enumerate(
        (
            'coverage_surrogate',
            'hit_text_surrogate',
            'hit_id_surrogate',
            'hit_segments_surrogate',
            'raw_nan_score',
            'limitations_str',
            'score_bool',
            'title_int',
            'excerpt_start_bool',
            'segments_dict',
            'hit_id_control_char',
            'hit_id_oversized',
            'filter_null_value',
        ),
        start=10,
    ):
        snap_path.write_text(mutate_and_serialize(label), encoding='utf-8')
        resp_list, _, rc = _send_raw_jsonrpc(
            root,
            [
                {
                    'jsonrpc': '2.0',
                    'id': case_idx,
                    'method': 'tools/call',
                    'params': {
                        '_meta': clean_env,
                        'name': 'continue_search',
                        'arguments': {'project_handle': handle, 'continuation': cont},
                    },
                },
            ],
        )
        assert rc == 0, f'{label} crashed stdio server with rc={rc}'
        assert len(resp_list) == 1, label
        result = resp_list[0]['result']
        assert result['isError'] is True, f'{label} should fail cleanly'
        assert result['structuredContent']['error']['code'] == 'continuation_expired', label
        wr_after = lib.project_work_record(proj['id'])
        assert wr_after['verification']['entry_count'] == wr_before, f'{label} polluted work record'
        assert wr_after['verification']['valid'] is True, label


def test_fsync_durability_pruner_safety_fifo_refusal_and_index_generation_checks(tmp_path, monkeypatch):
    """Verify inode-level dir fsyncs, pruner OSError safety, non-blocking FIFO refusal, and current.json handling."""
    import errno
    import time
    from book_library.mcp_server import handles as mcp_handles

    root = tmp_path / 'books'
    lib = _seed_synthetic_library(root)
    proj = lib.create_project(title='Durability Essay', work_record_enabled=True)

    # 1. Inode-verified os.fsync spy covering _load_or_create_signing_key and save_search_snapshot.
    fsynced_inodes: list[tuple[int, int]] = []
    real_fsync = os.fsync

    def spy_fsync(fd: int) -> None:
        st = os.fstat(fd)
        fsynced_inodes.append((st.st_dev, st.st_ino))
        real_fsync(fd)

    monkeypatch.setattr(os, 'fsync', spy_fsync)

    mcp_handles._load_or_create_signing_key(lib)
    state_st = os.stat(lib.state)
    mcp_dir = lib.state / MCP_STATE_DIRNAME
    mcp_st = os.stat(mcp_dir)
    assert (state_st.st_dev, state_st.st_ino) in fsynced_inodes
    assert (mcp_st.st_dev, mcp_st.st_ino) in fsynced_inodes

    base_payload = {
        'query': 'copper birds',
        'focus': None,
        'mode': None,
        'filters': {},
        'exact': True,
        'limit': 12,
        'connections_limit': 5,
        'direct': list(lib.search('copper birds', engine='exact')['direct']),
        'connections': [],
        'coverage': {},
        'warnings': [],
        'holdings_gap': None,
    }
    fsynced_inodes.clear()
    save_search_snapshot(
        lib,
        project_id=proj['id'],
        actor_id='agent_durability',
        index_generation='gen-1',
        search_payload=base_payload,
        now_ts=1_700_000_000.0,
    )
    cont_dir = mcp_dir / CONTINUATIONS_DIRNAME
    cont_st = os.stat(cont_dir)
    cont_inode = (cont_st.st_dev, cont_st.st_ino)
    assert fsynced_inodes.count(cont_inode) >= 1

    # Add an expired snapshot and verify save_search_snapshot unlinks it AND fsyncs cont_dir again after pruning.
    expired_snap = cont_dir / ('e' * 32 + '.json')
    expired_snap.write_text(json.dumps({'expires_at': 1.0, 'created_at': 0.0}), encoding='utf-8')
    fsynced_inodes.clear()
    save_search_snapshot(
        lib,
        project_id=proj['id'],
        actor_id='agent_durability',
        index_generation='gen-1',
        search_payload=base_payload,
        now_ts=1_700_000_010.0,
    )
    assert not expired_snap.exists()
    assert fsynced_inodes.count(cont_inode) >= 2

    monkeypatch.setattr(os, 'fsync', real_fsync)

    # 2. _prune_snapshots_unlocked must NOT unlink live snapshots on transient OSError (e.g. EACCES / EMFILE).
    live_snap = cont_dir / ('f' * 32 + '.json')
    live_snap.write_text(json.dumps({'expires_at': time.time() + 3600.0, 'created_at': time.time()}), encoding='utf-8')

    def fail_transient_open(*args, **kwargs):
        raise PermissionError(errno.EACCES, 'transient permission error')

    monkeypatch.setattr(mcp_handles, '_open_regular_nofollow', fail_transient_open)
    try:
        did_unlink = mcp_handles._prune_snapshots_unlocked(cont_dir, now_ts=time.time())
        assert did_unlink is False
        assert live_snap.exists()
    finally:
        monkeypatch.undo()

    # 3. _open_regular_nofollow rejects a FIFO immediately without hanging (including TOCTOU race past _assert_ordinary_file).
    fifo_path = tmp_path / 'blocking.fifo'
    os.mkfifo(fifo_path)
    with pytest.raises(ValueError, match='ordinary file'):
        mcp_handles._open_regular_nofollow(fifo_path, os.O_RDONLY, 'FIFO test')
    monkeypatch.setattr(mcp_handles, '_assert_ordinary_file', lambda path, label: None)
    try:
        with pytest.raises(ValueError, match='ordinary file'):
            mcp_handles._open_regular_nofollow(fifo_path, os.O_RDONLY, 'FIFO TOCTOU read')
        with pytest.raises(ValueError, match='ordinary file'):
            mcp_handles._open_regular_nofollow(fifo_path, os.O_WRONLY, 'FIFO TOCTOU write')
    finally:
        monkeypatch.undo()

    # 3b. _read_snapshot_synchronized retries under LOCK_SH if continuations.lock appears mid-read.
    lock_path = mcp_dir / mcp_handles.CONTINUATIONS_LOCK_FILENAME
    if lock_path.exists():
        lock_path.unlink()
    real_read_raw = mcp_handles._read_snapshot_raw_unlocked
    snap_id = next(p.stem for p in cont_dir.glob('*.json') if p != live_snap)
    read_attempts = 0

    def racing_read_raw(cdir, sid):
        nonlocal read_attempts
        read_attempts += 1
        data = real_read_raw(cdir, sid)
        if read_attempts == 1:
            lock_path.write_bytes(b'')
        return data

    monkeypatch.setattr(mcp_handles, '_read_snapshot_raw_unlocked', racing_read_raw)
    try:
        synced = mcp_handles._read_snapshot_synchronized(lib, snap_id)
        assert synced['snapshot_id'] == snap_id
        assert read_attempts == 2
    finally:
        monkeypatch.undo()

    # 4. handle_continue_search emits staleness warning when current_gen transitions to None,
    #    and does NOT misattribute corrupt current.json to continuation_expired.
    async def exercise_index_generation():
        server = create_mcp_server(lib, default_agent_name='GenAgent')
        async with Client(server, client_info=types.Implementation(name='GenClient', version='1.0')) as client:
            h = (await client.call_tool('open_project', {'project_id': proj['id']})).structured_content['project_handle']
            paged = await client.call_tool(
                'search',
                {'project_handle': h, 'query': 'copper birds', 'page_size': 1},
            )
            assert not paged.is_error
            cont = paged.structured_content['continuation']
            assert cont is not None

            current_json = lib.state / 'current.json'
            saved_current = current_json.read_text(encoding='utf-8')
            try:
                # Removing current.json (saved_gen != None, current_gen == None) emits staleness warning.
                current_json.unlink()
                stale_res = await client.call_tool('continue_search', {'project_handle': h, 'continuation': cont})
                assert not stale_res.is_error, stale_res.content
                assert any('index changed' in w.lower() for w in stale_res.structured_content['warnings'])

                # Corrupt current.json must NOT be misattributed to continuation_expired and must not pollute WR.
                wr_before_corrupt = lib.project_work_record(proj['id'])['verification']['entry_count']
                current_json.write_text('{corrupt-json', encoding='utf-8')
                corrupt_res = await client.call_tool('continue_search', {'project_handle': h, 'continuation': cont})
                assert corrupt_res.is_error is True
                assert corrupt_res.structured_content['error']['code'] != 'continuation_expired'
                assert lib.project_work_record(proj['id'])['verification']['entry_count'] == wr_before_corrupt
            finally:
                current_json.write_text(saved_current, encoding='utf-8')

    anyio.run(exercise_index_generation)
