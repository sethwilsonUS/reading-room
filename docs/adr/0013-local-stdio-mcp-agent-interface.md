# ADR 0013: Local stdio MCP server as the agent interface

Status: superseded by ADR-0016

Superseded by [ADR 0016: Agent-ready local CLI instead of stdio MCP server](0016-agent-ready-local-cli-instead-of-stdio-mcp.md).

Agents need one checkpoint through which project scope, work-record capture, source
AI-processing permission, and quotation receipts are applied consistently. The
Reading Room therefore plans to provide a local Model Context Protocol server (not yet
included in this release), launched by the agent host over stdio with no network
listener, which preserves the localhost-only, single-user boundary. It will not be a
remote connector or hosted endpoint.

## Decision

- Target the current MCP revision (2026-07-28: stateless requests, `server/discover`,
  required `resultType`, deterministic tool order) through the official Python SDK at
  a pinned version, supporting older clients by accepting their legacy `initialize`
  handshake (distinct from the compatibility probe newer clients use to detect older
  servers).
- Keep the tool set small and stable. Tools will call the same service layer as the CLI
  and web interface, with parity tests among the three. Inputs and outputs will use
  validated JSON Schema with structured content; long results will return continuation
  handles rather than truncating silently.
- Carry project scope as an explicit, server-issued handle argument on each call,
  consistent with the stateless revision's guidance on cross-call state. Library
  actions taken with a course-project handle will be written to that project's work
  record.
- Enforce source AI-processing permission and project AI policy inside the tools:
  quotations will come from selections with receipts, and restricted sources will
  yield bounded excerpts.
- Do not adopt deprecated features (Roots, Sampling, Logging, HTTP+SSE). Diagnostics
  will go to stderr and the work record, not a protocol log channel.
- Exclude paid, destructive, and long-running operations (intake, sync, metadata
  review, deletion) from the initial tool set.
- Acceptance requires the official inspector or conformance tooling and successful
  use from the agent hosts actually in use.

## Considered options

- CLI with skill instructions only: retained for scripts and people, but it cannot
  require project scope or apply policy at a single point.
- WebMCP tools in the web interface: deferred. The proposal is experimental, limited to
  Chromium trials, and unsupported by the WebKit engine behind the native window.
- A network MCP endpoint: rejected because it would require authentication and break
  the localhost-only boundary.

## Consequences

Once implemented, agents with shell access will still be able to bypass the server;
the planned quotation check will remain the backstop. Specification revisions will be
tracked deliberately: SDK upgrades will be pinned changes with parity tests, not
automatic.
