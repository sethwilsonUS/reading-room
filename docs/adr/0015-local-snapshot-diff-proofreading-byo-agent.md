# ADR 0015: Local snapshot-and-diff proofreading via bring-your-own agent

Status: accepted

Supersedes [ADR 0012](0012-docs-suggestions-proofreader-identity.md).

## Context

[ADR 0012](0012-docs-suggestions-proofreader-identity.md) proposed running AI
proofreading by configuring a Google Cloud service account, sharing each paper with
that identity, posting suggestions through the Google Docs API (`SUGGEST` write mode),
and archiving the Google Drive API revision list into the project work record.

In practice, that design introduces heavy credential and sharing setup for every
document while still yielding incomplete history because the Drive API can omit or
merge older revisions on frequently edited documents. Meanwhile, the author already
uses local agent hosts (Antigravity, Codex, and Claude Code) through the Reading
Room's Agent CLI ([ADR 0016](0016-agent-ready-local-cli-instead-of-stdio-mcp.md)) and
can export `.docx` or `.md` drafts directly from any writing editor.

## Decision

Replace the planned Google Docs API `SUGGEST`-mode proofreader and Drive API revision
scraping with a **local snapshot-and-diff proofreading workflow** via a bring-your-own
(BYO) local agent (planned; not yet implemented in this release):

- Keep authoring in the writer's chosen editor (such as Google Docs with its built-in
  Version History, or a local Markdown/Word workflow), with built-in unlogged editor
  writing assistants kept off.
- Before a proofreading pass, take a dated local **draft snapshot** of the exported
  `.docx` or `.md` draft inside the project's work record.
- Run proofreading through the author's BYO local agent (Antigravity, Codex, or Claude
  Code) operating on the local draft and Agent CLI. By default the pass targets
  mechanics (spelling, grammar, punctuation, and formatting) and produces structured
  edit proposals rather than silent rewrites, recording them as **AI revisions**;
  substantive observations stay as non-rewriting notes.
- After the author reviews, accepts, rewrites, or rejects suggestions in their working
  document and exports the final `.docx` or `.md` file, reconcile the final draft
  against the pre-pass snapshot and proposed edits via local diff reconciliation,
  recording the author's **editorial decisions**.

## Considered options

- Keep the Google Docs service-account proofreader and Drive revision archiving
  ([ADR 0012](0012-docs-suggestions-proofreader-identity.md)): rejected because of
  Google Cloud project/credential overhead, per-paper sharing friction, and Drive API
  revision truncation and merging limits.
- Build an in-app LLM proofreading client inside the Reading Room: rejected to avoid
  separate LLM API billing and provider lock-in when the user already has authorized
  local BYO agent hosts.

## Consequences

- Requires zero Google Cloud projects, zero OAuth/service-account credentials, zero
  document-sharing steps, and zero Reading Room proofreading LLM charges.
- Moves proofreading and pre-submission checking onto explicit local `.docx`/`.md`
  exports rather than live remote Google Docs state.
- Preserves honest provenance boundaries: snapshot-and-diff reconciliation records
  the exported snapshots and logged agent proposals, and cannot automatically detect
  external edits made between snapshots without a **Work note**, **Manual AI entry**,
  or **Evidence attachment**.
- Existing Zotero unlinked-citation workflow reminders for submitted `.docx`/`.pdf`
  exports remain unchanged.
