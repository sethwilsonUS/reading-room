"""Local stdio Model Context Protocol server for The Reading Room (ADR 0013)."""
from __future__ import annotations

from .schemas import MCPToolError
from .server import (
    MCP_PRODUCER,
    SERVER_NAME,
    SERVER_TITLE,
    TOOL_ORDER,
    create_mcp_server,
    run_stdio_server,
    run_stdio_server_async,
)

__all__ = [
    'MCPToolError',
    'MCP_PRODUCER',
    'SERVER_NAME',
    'SERVER_TITLE',
    'TOOL_ORDER',
    'create_mcp_server',
    'run_stdio_server',
    'run_stdio_server_async',
]
