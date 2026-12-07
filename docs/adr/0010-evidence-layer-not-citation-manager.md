# ADR 0010: Evidence layer, not citation manager

Status: accepted

The Reading Room is the authority on what a library source says and exactly where:
verified quotations, locators, edition and format evidence, and scoped contributor
roles. A dedicated citation manager (Zotero) remains the bibliography of record for
style formatting, word-processor integration, and sources outside the library. The
Reading Room will therefore export verified records to the citation manager instead of
growing its own multi-style formatter, and its citation work will concentrate on proving
quotations and locators against the source copy actually used (planned; not yet
implemented in this release).

## Considered options

- Make the Reading Room a full citation manager: rejected because duplicating CSL
  formatting, word-processor plugins, and non-library source management is large,
  ongoing work that existing tools already do well.
- Keep copy-paste Chicago drafts without integration: rejected because hand transfer
  loses contributor scope, edition evidence, and verification state.

## Consequences

Chicago drafts remain useful previews, but exported records, not pasted text, are the
intended route into papers. The Reading Room's distinctive obligation becomes checking
quotations and locators, which no citation manager performs against source text.

**Amended (December 2026):** Courses and standalone projects record a required citation
style so that the proofreading pass can check style as reviewable notes
([ADR 0021](0021-writing-stays-in-authors-editor-studio.md)). Styles are data profiles for
that check, not formatters: the Chicago drafter remains the only formatter, Zotero formats
every other style, and this decision stands.
