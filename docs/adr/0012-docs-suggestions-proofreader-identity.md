# ADR 0012: Google Docs suggestions from a dedicated proofreader identity

Status: accepted

Course papers and other recorded writing, such as lessons and articles, are written in
Google Docs, the author's preferred and most reliable editor. Writing stays there; the
Reading Room acts as a pre-submission desk. It
snapshots a draft before AI involvement, has AI proofreading arrive as Google Docs
suggestions through the Docs API's `SUGGEST` write mode, records the returned
suggestion IDs as AI revisions, and later records which suggestions were accepted.
Suggestions and comments are made by a dedicated service-account identity shared on
the document, never the author's own account, so the document itself attributes AI
changes. By default the proofreader edits only mechanics (spelling, grammar,
punctuation, Turabian formatting). Substantive observations become comments, never
edits.

## Considered options

- Word tracked changes: workable and familiar to instructors, but Word for Mac has
  been unreliable for the author, and Docs now supports programmatic suggestions.
- AI suggestions under the author's own account, with IDs logged: rejected because
  the document would show AI changes as the author's, leaving attribution solely in
  the Reading Room's record.
- A second personal Google account: it works, but means maintaining a fictitious
  person; a service account is an explicit machine identity.

## Consequences

Each paper must be shared with the proofreader identity before proofreading. Docs
version history supplements draft snapshots as evidence of authorship, and the
pre-submission check archives the document's revision list (times, authors, and
revision text where export is available) into the project work record, so that the
evidence does not depend on the document's continued existence in Google. Zotero's Docs
integration works through the browser connector, and submission requires a copy with
unlinked citations exported to Word or PDF. Editing assistants built into Docs leave
no importable record. The author has chosen to keep Gemini writing features off
generally and to request writing help only through recorded agents; any exception
requires a manual AI entry.
