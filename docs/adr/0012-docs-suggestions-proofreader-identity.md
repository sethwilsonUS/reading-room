# ADR 0012: Google Docs suggestions from a dedicated proofreader identity

Status: superseded by ADR-0015

Superseded by [ADR 0015: Local snapshot-and-diff proofreading via bring-your-own agent](0015-local-snapshot-diff-proofreading-byo-agent.md).

Course papers and other recorded writing, such as lessons and articles, are written in
Google Docs, the author's preferred and most reliable editor. Writing stays there; the
Reading Room plans to act as a pre-submission desk (not yet implemented in this
release). It will snapshot a draft before AI involvement, send AI proofreading as
Google Docs suggestions through the Docs API's `SUGGEST` write mode, record the
returned suggestion IDs as AI revisions, and later record which suggestions were
accepted. Suggestions and comments will be made by a dedicated service-account
identity shared on the document, never the author's own account, so the document
itself attributes AI changes. By default the proofreader will edit only mechanics
(spelling, grammar, punctuation, Turabian formatting). Substantive observations will
become comments, never edits.

## Considered options

- Word tracked changes: workable and familiar to instructors, but Word for Mac has
  been unreliable for the author, and Docs now supports programmatic suggestions.
- AI suggestions under the author's own account, with IDs logged: rejected because
  the document would show AI changes as the author's, leaving attribution solely in
  the Reading Room's record.
- A second personal Google account: it works, but means maintaining a fictitious
  person; a service account is an explicit machine identity.

## Consequences

Each paper will need to be shared with the proofreader identity before proofreading.
Docs version history will supplement draft snapshots as process evidence, and the
planned pre-submission check will archive the document's available Drive API revision
list (times, authors, and revision text where export is available) into the project
work record so archived entries do not depend on the document's continued existence in
Google. Because the Drive API can omit or merge older revisions on frequently edited
documents, and deleting the Google Doc before archiving makes its history unavailable,
the archived revision list is potentially incomplete rather than complete authorship
evidence. Zotero's Docs integration works through the browser connector, and
submission requires a copy with unlinked citations exported to Word or PDF. Editing
assistants built into Docs leave no importable record. The author has chosen to keep
Gemini writing features off generally and to request writing help only through
recorded agents; any exception will require a manual AI entry.
