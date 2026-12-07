# ADR 0011: Complete, tamper-evident work records for projects

Status: accepted (amended to reflect [ADR 0015](0015-local-snapshot-diff-proofreading-byo-agent.md), [ADR 0016](0016-agent-ready-local-cli-instead-of-stdio-mcp.md), and the December 2026 amendment below)

## Context

Required course syllabus statements can direct students to keep timestamped records of
AI chats and agentic AI work and warn that credit may be lost if those records cannot
be produced, while honor-code guidance can treat deleting AI histories to conceal use
as impeding an investigation. A record of AI assistance alone, however, documents what
the author did not do while leaving the author's own work implicit. The **project work
record** therefore gives the author's work and the AI assistance equal standing, and
presents the author's work first.

The same evidence is valuable outside coursework, for example when a congregation or
editor asks how a lesson or article was prepared or when a published piece discloses AI
assistance. The work record is built as a standalone, reusable component
(`book_library.work_record`) with its own schema and interface rather than a
course-only feature. It is on by default for course projects and can be enabled for any
other project or series. Writing stays in the author's chosen editor (such as Google
Docs or local Word/Markdown), with local `.docx`/`.md` exports checked and proofread
before submission and the actually submitted `.docx` or `.pdf` export sealed locally
([ADR 0015](0015-local-snapshot-diff-proofreading-byo-agent.md)).
The Reading Room's CLI, web interface, and Agent CLI ([ADR 0016](0016-agent-ready-local-cli-instead-of-stdio-mcp.md))
are its primary producers, while external tools and scripts can write to the same
format.

## Implementation status

- **Delivered in this release:** standalone hash-chained `work_record` package,
  course-default governance and configurable retention with explicit confirmed deletion,
  explicit author library actions (`mark-read`, selections, quotation and citation
  verifications, notes, and manual AI entries), hybrid **Work notes** (reading,
  drafting, research, discussion) with `pending_confirmation` holding and non-mutating
  revision entries for agent-dictated notes, byte-identical **Evidence attachments**
  (`.md`, `.txt`, `.json`, `.html`, `.pdf` archived at `0o600` as `process_evidence` or
  `external_chat`), attributed Agent CLI logging across local agent hosts, whole
  byte-identical Antigravity and Codex conversation imports linked across projects,
  visible chained export redactions (on entries, conversation turns, and `.md`/`.txt`
  attachments, global or export-scoped), paste-ready **Record fingerprints** with offline
  verification of append-only growth, and screen-reader-friendly HTML and Markdown
  timeline exports presenting the author's work first, local `.docx`/`.md`
  snapshot-and-diff proofreading reconciliation
  ([ADR 0015](0015-local-snapshot-diff-proofreading-byo-agent.md)), lean
  pre-submission checks, local offline **Submission seals** on optional
  `.docx`/`.pdf` exports with paired post-seal **Record fingerprints**, and
  self-contained script-free submission bundles with data-only `manifest.json`
  honoring redactions as hash-only gaps.
- **Planned (December 2026 amendment; not yet implemented in this release):** removing
  Series, native in-app assistant chats, plain-language interface renames (**Record
  stamp** / "work record reference", **Record packet**, and "Ready-to-submit check"),
  and the guided finish-and-submit flow.

## Decision

The author's work:

- Attribute every library action to its actor, the author or a named agent. Record the
  author's own reading, read-aloud sessions, selections, verifications, and notes for
  the project.
- Record human work outside the Reading Room—such as reading physical books, outlining,
  or offline drafting—as explicit **Work notes**. When a Work note is dictated
  through an agent, store it in a **pending-confirmation** state until the author
  explicitly confirms, edits (appending a revision entry), or dismisses it, so
  unconfirmed agent transcription is never presented as confirmed author work.
- Record pre-pass `.docx`/`.md` **draft snapshots** and compare final exported drafts
  against structured proofreading proposals to record the author's **editorial
  decisions**—each proposed AI edit accepted, rejected, or rewritten, and each
  acknowledgment with its reason, keeping ambiguous diff matches provisional until
  confirmed by the author ([ADR 0015](0015-local-snapshot-diff-proofreading-byo-agent.md),
  planned).
- Never classify assistive technology (such as screen readers, magnifiers,
  text-to-speech, or accessibility dictation) as AI assistance.

The AI assistance:

- Capture attributed Agent CLI actions (searches, reads, selections, citation drafts,
  and policy refusals) with the declaring project at the time they occur
  ([ADR 0016](0016-agent-ready-local-cli-instead-of-stdio-mcp.md)).
- Import supported agent conversations unchanged and whole, so the author's prompts and
  direction are preserved alongside the responses. A conversation that also covers
  other work is retained entire and may be linked to several projects; it is never
  silently excerpted.
- Preserve external chats, process logs, and receipts from platforms without a
  dedicated importer as byte-identical **Evidence attachments**, without
  fragile per-vendor scraping or silent excerpting.
- Record local bring-your-own-agent proofreading and copy-editing as **AI revisions**
  ([ADR 0015](0015-local-snapshot-diff-proofreading-byo-agent.md), planned): the
  `.docx`/`.md` draft snapshot before and after, the structured edit proposals, and the
  author's decision on each, linked to the session or conversation that produced them.
  Uncaptured editing tools that leave no importable record require a **Manual AI entry**
  or an **Evidence attachment**.

Integrity, retention, and export:

- Chain entries with SHA-256 hashes so later alteration, deletion, or reordering is
  detectable. Links, unlinks, confirmations, dismissals, manual entries, and redactions
  are themselves recorded entries.
- Permit redaction for export only as a visible, recorded redaction; the original
  remains in the record.
- On `.docx` or `.pdf` submission export, create a local offline **Submission seal**
  (planned): a SHA-256 fingerprint of the actually submitted `.docx` or `.pdf` file
  together with the work record's state at that moment.
- Generate paste-ready **Record fingerprints** so the author can anchor the
  record's state in external systems without network calls from the library.
- Never delete records automatically. For course projects, retain them at least
  through the end of the term and any appeal period. Deletion is always an explicit
  user act.
- Export in this order: a process summary of the author's work (research, work notes,
  draft snapshots, and editorial decisions), then the AI assistance, then the complete
  evidence appendix. Any draft disclosure opens with an evidence-based authorship
  statement and then describes the AI assistance; the author finalizes its wording.
  Exports are readable with a screen reader.
- Keep the component's interface independent of library internals so local writing tools,
  scripts, and agents can record into the same format without coupling to Reading Room
  storage internals.

## Trust model

- **Tamper-evident, not tamper-proof:** The work record uses an unkeyed SHA-256 hash
  chain. Once a fingerprint or checkpoint is known, the chain detects altered, removed,
  or reordered entries, but on its own it cannot prove when the record was created or
  that the entire chain was not rebuilt from scratch.
- **Evidence of diligence, not proof that no AI was used:** The record documents the
  author's recorded work, decisions, and disclosed AI assistance; it cannot prove that
  no unrecorded AI was used outside the record, nor can it establish where ideas
  originated.
- **Independent time via Record fingerprints:** Independent timing comes from
  **Record fingerprints** that the author pastes into external systems with
  their own clocks (such as a learning-management-system submission comment or an email).
  This keeps sealing and verification wholly offline and avoids external timestamping
  services unless needed later ([deferred work](../deferred.md)). A fingerprint commits
  to the prefix up through the fingerprinted sequence (`1..N`), proving that prefix
  existed by the external timestamp and still starts the current valid chain; it does not
  rule out replacing subsequent entries (`N+1..M`) unless a newer fingerprint commits to
  them.
- **Author-controlled disclosure:** The author keeps the work record's contents in
  private local storage and reveals them only when asked. Sharing or pasting a
  fingerprint reveals no record contents.
- **Honest status scope:** Local snapshot-and-diff proofreading reconciliation and
  local `.docx`/`.pdf` **Submission seals** remain **planned** until implemented in
  subsequent releases.

## Considered options

- An AI-only log: rejected because it documents assistance without documenting
  authorship, which is what process and authorship questions are ultimately about.
- Summaries instead of transcripts or byte-identical attachments: rejected because
  disclosures often concern the prompts and responses themselves, and summaries are
  only as reliable as their summarizer.
- Relying on each application's own history or scraping remote Drive revision lists:
  rejected because external histories are scattered, may omit or merge older revisions,
  and cannot show completeness on their own.
- Networked cryptographic timestamping (RFC 3161 / OpenTimestamps) at launch: deferred
  in favor of offline pasted Record fingerprints ([deferred work](../deferred.md)).

## Consequences

- Records consume private storage and contain sensitive process data (including reading
  activity and notes for recorded projects), so they stay in private local state, are
  included in backups, and never enter public repositories or reports.
- Reading activity is recorded only within projects that have the work record enabled.
- Agents must declare the active project (`--project` / `LIBRARY_PROJECT`) and agent
  identity (`--agent-name` / `LIBRARY_AGENT_NAME`) for automatic capture; unlinked work
  must be linked or recorded afterwards, and linking is visible in the record. Projects
  without the work record enabled keep only the lighter research-use history.
- The record evidences diligence and recorded process rather than complete authorship or
  idea origin: external drafting and offline work are visible only to the extent the
  author records them via **Work notes**, **draft snapshots**, **Evidence attachments**,
  or **Manual AI entries**, and exports state those limits plainly.

## Amendment (December 2026)

The changes below are accepted and planned; they are not yet implemented in this release:

- **Academic first.** Coursework is the lead use case
  ([ADR 0020](0020-academic-first-projects-without-series.md)); standalone projects cover
  other work where provenance matters. Once Series is removed, the record will be enabled
  by default for course projects or optionally per standalone project.
- **Native assistant chats** from the in-app assistant will become a primary producer,
  recorded turn by turn as they happen when a project's work record is enabled
  ([ADR 0019](0019-native-assistant-chats-in-work-records.md)). Imports and evidence
  attachments remain for external tools.
- **Plain names.** The Record fingerprint will be renamed the **Record stamp** and appear
  in the interface as a "work record reference"; the shareable submission bundle will be
  called the **Record packet**; and the pre-submission check will be labeled
  "Ready-to-submit check". The `RRFP1` line format and bundle format remain unchanged.
- **Where the stamp goes.** The planned guided finish flow will suggest one line at the end
  of the AI disclosure in the submitted paper, so the submission system's own clock anchors
  it, with emailing it to oneself as the alternative. The stamp will be taken before
  sealing, so it covers the work that led to the submission; the seal then records the file
  turned in. Pasting a bare stamp into a submission comment will no longer be suggested.
- **Disclosure drafts** continue to be filled locally from recorded facts by a template,
  without an AI call; the author edits the final wording.
- **Redaction** keeps its existing backend, CLI, and web form, and the first release of the
  in-app assistant will add no new redaction interface; per-sentence commitments that would
  keep the rest of a partly hidden turn checkable are deferred
  ([deferred work](../deferred.md)).
