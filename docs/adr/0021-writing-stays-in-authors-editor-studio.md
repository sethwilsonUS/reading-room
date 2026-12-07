# ADR 0021: Writing stays in the author's editor, checked in a studio

Status: accepted (planned; not yet implemented in this release)

Builds on [ADR 0015](0015-local-snapshot-diff-proofreading-byo-agent.md) and keeps
[ADR 0010](0010-evidence-layer-not-citation-manager.md).

A built-in editor would yield the strongest evidence of the author's own work—automatic
drafting history, unambiguous accept/reject decisions, and receipts attached at insertion—but
an accessible rich-text editor in WebKit, academic footnote formatting, and `.docx` export
fidelity would make it the largest and riskiest item on the roadmap, and final formatting
would still happen in a word processor. Drafting therefore stays in the author's editor
(Google Docs, with its version history and Zotero integration, or Word or Markdown), and the
Reading Room will add a **Check & Proofread Studio** for exported drafts.

## Decision

Planned for future releases (not yet implemented in this release; the underlying quotation
check, draft snapshots, BYO-agent proofreading reconciliation, Chicago citation drafter, and
Zotero export are already delivered):

- **Studio flow.** The author drops in an exported `.docx` or `.md` (or picks the latest one
  in Downloads). The studio runs the local quotation check; when the project's work record is
  enabled, it can then take a draft snapshot, run in-app proofreading at the Careful level
  with Withheld quotations ([ADR 0018](0018-local-only-text-never-sent-by-reading-room.md)),
  and present structured proposals one at a time, reconciling the final export against them
  before the pre-submission check and seal. Taking a draft snapshot and running recorded
  proofreading require an enabled work record: when recording is off, the studio offers the
  local quotation check alone or asks the author to enable the project's work record
  explicitly before snapshotting or proofreading (dropping a file never implicitly enables
  recording).
- **Evidence first, style second.** The studio's citation check combines a deterministic local
  **evidence check**—the existing quotation and locator comparison plus a comparison of each
  note's author, title, year, and edition with the library's verified record—and a **style
  check** inside the proofreading pass whose findings are reviewable notes, never silent
  rewrites. Sources outside the library are reported as not checked, never as passing.
- **One style at launch.** Courses gain a required citation style setting (standalone projects
  choose their own) that ships with Chicago 18 notes-bibliography only. Each style is a data
  profile—name, rule links, style-check guidance, and synthetic test examples—so adding
  Turabian, SBL, or another style requires no new interface and no new formatter: the
  existing Chicago drafter remains the only built-in citation drafter, and Zotero handles
  style formatting in the author's editor.
- **Citation generation** stays evidence-led: the assistant drafts notes with the Chicago
  drafter and offers export to Zotero for insertion through its word-processor plugin.

## Consequences

- The work record has no automatic in-app drafting history. Google Docs version history and
  per-pass draft snapshots partly cover it, and exports state the limit plainly.
- A plain-text drafting desk is deferred; see [deferred work](../deferred.md).
