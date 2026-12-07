# ADR 0016: Agent-ready local CLI instead of stdio MCP server

Status: accepted (amended in December 2026; see below)

Supersedes [ADR 0013](0013-local-stdio-mcp-agent-interface.md).

## Context

[ADR 0013](0013-local-stdio-mcp-agent-interface.md) planned a local Model Context
Protocol (MCP) server over stdio so agents would have a single checkpoint for project
scope, work-record logging, `local_only` excerpt bounds, and Project AI policy
enforcement.

Implementing and supporting that server would require adding an MCP SDK and 16 extra
runtime dependencies to the Python environment, building stateless HMAC session-handle
machinery across calls, and maintaining a third API surface alongside the HTTP `/api/`
routes and the CLI. Meanwhile, every supported local agent host in active use—
Antigravity (Gemini), Codex, and Claude Code—already runs local shell commands and
discovers bundled `skills/` directly.

## Decision

Decommission the planned local stdio MCP server and standardize on a **zero-dependency
Agent CLI** as the single host-agnostic agent interface (implemented in the current
release):

- Expose a stateless, read-only `agent context` command (`--project`, `--agent-name`,
  `--json`) returning active project metadata, effective Course/Project AI policy
  restrictions, active overrides, `local_only_excerpt_bounds`, and work-record status
  without creating record entries or session files.
- Bind session-wide project scope and agent attribution through `LIBRARY_PROJECT` and
  `LIBRARY_AGENT_NAME` across the CLI (governing policy checks, bounded excerpts, and
  author-only governance guards on inspection and research commands alike, including
  `status`, `books`, `browse`, `book`, `project show`, `work-record`, and `correction`).
  Supply explicit `--project` and `--agent-name` flags on `agent context` and
  research/usage commands (`search`, `read`, `contents`, `read-unit`, `cite`,
  `cite-unit`, `cite-selection`, `create-selection`, `selection`, `annotate`, `usage`);
  `correction` and `work-record` accept `--project` only. Research and usage
  mutations (`search`, `read`, `contents`, `read-unit`, `cite`, `cite-unit`,
  `cite-selection`, `create-selection`, `selection`, `annotate`, `usage record`)
  automatically append attributed `ai_assistance` (and `agent_policy_refusal`)
  entries to enabled project work records.
- Default `search` to wholly local exact-text search (`--exact`) whenever `--agent-name`
  or `LIBRARY_AGENT_NAME` is active so agents never trigger surprise paid API queries
  unless explicitly requested and permitted.
- Enforce per-source `local_only` bounded excerpts (`max_excerpt_chars` /
  `max_excerpt_blocks`), Course/Project AI policies (`policy_refused`), and
  author-only governance guards (`author_only_governance`) directly in the shared CLI
  and service layer.
- Ship bundled host-agnostic `skills/` (`library-search`, `bookshare-find`,
  `bookshare-download`) pointing to one launcher script (`skills/library-search/scripts/library`)
  and one command contract across Antigravity, Codex, and Claude Code.

## Considered options

- Build and maintain the stdio MCP server ([ADR 0013](0013-local-stdio-mcp-agent-interface.md)):
  rejected because of 16 extra runtime dependencies, HMAC session-handle complexity,
  and maintaining a third API surface when all target hosts already execute the CLI.
- WebMCP tools in the web interface: remains deferred ([deferred work](../deferred.md))
  because cross-engine support is unavailable in the native WebKit window.

## Consequences

- Keeps the Python runtime free of MCP SDK dependencies and removes a redundant API
  surface, while preserving the localhost-only boundary with zero network listeners.
- Leaves skill instructions and policy guards as the primary checkpoint for agents;
  because local agents with shell access could inspect files directly outside the CLI,
  skill rules prohibit bypassing the checkpoint, `LIBRARY_PROJECT` with
  `forbid_all_ai` cannot be overridden by `--project`, and planned quotation checks and
  work-record verification remain the backstop.
- Revisit a local stdio MCP server ([deferred work](../deferred.md)) only if shell-free
  host integration (such as shell-free Claude Desktop) becomes genuinely needed.

## Amendment (December 2026)

The Agent CLI remains the power-user lane alongside the planned in-app assistant
([ADR 0017](0017-in-app-ai-assistant-byo-provider-keys.md)) and keeps its bounded
**Local only** excerpts, because the agent host rather than the Reading Room sends them
([ADR 0018](0018-local-only-text-never-sent-by-reading-room.md)). `agent context --json`
also reports the project's chat-activity rules, required citation style, and pasted syllabus
AI statement ([ADR 0019](0019-native-assistant-chats-in-work-records.md),
[ADR 0021](0021-writing-stays-in-authors-editor-studio.md)) in a clearly labeled
`instructions` section as instructions only for the host; the Reading Room cannot enforce
chat-activity rules inside a host's own conversation, and those activity rules will take
effect in native chat when the planned in-app assistant ships.
