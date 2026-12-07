# ADR 0015: Local snapshot-and-diff proofreading via bring-your-own agent

Status: accepted (amended by [ADR 0017](0017-in-app-ai-assistant-byo-provider-keys.md) and [ADR 0021](0021-writing-stays-in-authors-editor-studio.md))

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
(BYO) local agent (delivered in this release; see the December 2026 amendment below for
the planned in-app studio lane):

- Keep authoring in the writer's chosen editor (such as Google Docs with its built-in
  Version History, or a local Markdown/Word workflow), with built-in unlogged editor
  writing assistants kept off.
- Before sharing or opening an exported `.docx` or `.md` draft with an external BYO
  local agent (whose host model can receive opened file contents before the Agent CLI
  runs; see [AI and privacy](../ai-and-privacy.md)), verify that the Project AI policy
  (such as `forbid_all_ai` or proofreading restrictions) permits the pass and check
  whether the draft quotes or embeds material from `local_only` sources. Omit or
  redact restricted source text before the handoff, or skip external proofreading when
  policy or source permission forbids it.
- Before an allowed proofreading pass, take a dated local **draft snapshot** of the
  exported `.docx` or `.md` draft inside the project's work record.
- Run proofreading through the author's BYO local agent (Antigravity, Codex, or Claude
  Code) operating on the local draft and Agent CLI. By default the pass targets
  mechanics (spelling, grammar, punctuation, and formatting) and produces structured
  edit proposals rather than silent rewrites, recording them as **AI revisions**;
  substantive observations stay as non-rewriting notes.
- After the author reviews, accepts, rewrites, or rejects suggestions in their working
  document and exports the final `.docx` or `.md` file, compare the final draft
  against the pre-pass snapshot and proposed edits via local diff reconciliation.
  Because diffing alone only observes whether proposed wording appears in the final
  draft—and cannot distinguish accepting a proposal from rejecting it and making the
  same edit independently—treat ambiguous diff matches as provisional or unresolved
  until the author confirms the **editorial decisions**.

## Considered options

- Keep the Google Docs service-account proofreader and Drive revision archiving
  ([ADR 0012](0012-docs-suggestions-proofreader-identity.md)): rejected because of
  Google Cloud project/credential overhead, per-paper sharing friction, and Drive API
  revision truncation and merging limits.
- Build an in-app LLM proofreading client inside the Reading Room: rejected to avoid
  separate LLM API billing and provider lock-in when the user already has authorized
  local BYO agent hosts. **Reversed (December 2026):** the in-app assistant on the
  user's own provider keys ([ADR 0017](0017-in-app-ai-assistant-byo-provider-keys.md))
  addresses billing with an explicitly accepted assistant budget and lock-in with
  provider parity.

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

## Amendment (December 2026)

Proofreading will gain a second lane (planned; not yet implemented in this release). The
planned **Check & Proofread Studio**
([ADR 0021](0021-writing-stays-in-authors-editor-studio.md)) will run the same
snapshot-and-diff workflow in the web interface with the in-app assistant at the Careful
level (using the user's own provider key under the explicitly accepted assistant budget,
[ADR 0017](0017-in-app-ai-assistant-byo-provider-keys.md)), replacing quoted text from
**Local only** sources with withheld-quotation placeholders automatically
([ADR 0018](0018-local-only-text-never-sent-by-reading-room.md)). The BYO-agent lane
described above (delivered in this release, with zero Reading Room LLM charges) remains
available. Drafting still happens in the author's chosen editor.
