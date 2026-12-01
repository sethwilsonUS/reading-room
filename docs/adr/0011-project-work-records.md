# ADR 0011: Complete, tamper-evident work records for projects

Status: accepted

SMU's required syllabus statement directs students to keep timestamped records of
AI chats and agentic AI work and warns that credit may be lost if they cannot be
produced. SMU's honor-code guidance treats deleting AI histories to conceal use as
impeding an investigation. A record of AI assistance alone, however, documents what
the author did not do while leaving the author's own work implicit. The planned
project work record (not yet implemented in this release) will therefore give the
author's work and the AI assistance equal standing, and present the author's work
first.

The same evidence is valuable outside coursework, for example when a church asks how
a lesson was prepared or when a published article discloses AI assistance. The work
record will therefore be built as a reusable component with its own interface rather
than a course-only feature. It will be on by default for course projects and can be
enabled for any other project or series. Google Docs is the intended writing surface
throughout. The Reading Room will be the component's first producer, not its only
one.

## Decision

The author's work:

- Archive the document's available version history at each pre-submission check
  (revision times, authors, and revision text where export is available) and derive a
  drafting timeline: sessions, dates, and growth of the draft. Because the Google
  Drive API can omit or merge older revisions on frequently edited documents, and
  deleting the Google Doc before archiving makes its history unavailable, mark the
  archived history and derived timeline as potentially incomplete rather than
  complete authorship evidence.
- Measure the origin of the final text by distinguishing the author's revisions from
  accepted proofreader suggestions, labelled as a measure of textual origin, not of
  ideas or argument.
- Attribute every library action to its actor, the author or a named agent. Record
  the author's own reading, read-aloud sessions, selections, verifications, and notes
  for the project.
- Record the author's editorial decisions: each AI suggestion accepted, rejected, or
  rewritten, and each acknowledgment with its reason.

The AI assistance:

- Capture agent library actions (searches, reads, selections, citation drafts) with
  the declaring project at the time they occur.
- Import linked conversations unchanged and whole, so the author's prompts and
  direction are preserved alongside the responses. A conversation that also covers
  other work is retained entire and may be linked to several projects; it is never
  silently excerpted.
- Record AI proofreading and copy-editing as AI revisions: the draft before and
  after, the specific changes, and the author's decision on each, linked to the
  conversation that produced them. Editing tools that leave no importable trace,
  including Gemini editing inside Google Docs, whose version history does not
  distinguish it from the author's typing, require a manual entry.

Integrity, retention, and export:

- Chain entries so later alteration is detectable. Links, unlinks, manual entries,
  and redactions are themselves recorded entries.
- Permit redaction for export only as a visible, recorded redaction; the original
  remains in the record.
- On submission, create a submission seal: a fingerprint of the submitted file and
  the record's state at that moment.
- Never delete records automatically. For course projects, retain them at least
  through the end of the term and any appeal period. Deletion is always an explicit
  user act.
- Export in this order: a process summary of the author's work (drafting timeline,
  textual origin, research, and decisions), then the AI assistance, then the complete
  evidence appendix. The draft disclosure opens with an evidence-based authorship
  statement and then describes the AI assistance; the author finalizes its wording.
  Exports are readable with a screen reader.
- Keep the component's interface independent of library internals, so that writing
  pipelines and agents outside the Reading Room can record into it.

## Considered options

- An AI-only log: rejected because it documents assistance without documenting
  authorship, which is what an instructor's question is ultimately about.
- Summaries instead of transcripts: rejected because the requirement concerns the
  chats themselves, and summaries are only as reliable as their summarizer.
- Relying on each application's own history: rejected because those histories are
  scattered, may be pruned by the application, and cannot show they are complete.

## Consequences

Once implemented, records will consume storage and contain private material, including
the author's reading activity for recorded projects, so they will stay in private
state, be included in backups, and never enter public reports. Reading activity will
be recorded only within projects that have the record enabled. Agents will have to
declare the active project for automatic capture; unlinked work will need to be
linked afterwards, and the linking will be visible in the record. Projects that have
not enabled the record will keep the lighter research-use history. The record
evidences process rather than complete authorship: Drive revision lists can omit or
merge older revisions (and deleting a Google Doc before archiving removes its
history), the record cannot prove the origin of ideas, and its drafting timeline and
textual-origin measure will be presented with those limits.
