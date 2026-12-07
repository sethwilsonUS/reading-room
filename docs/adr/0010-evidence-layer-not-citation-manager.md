# ADR 0010: Evidence layer, not citation manager

Status: accepted (amended in December 2026; see below)

The Reading Room is the authority on what a library source says and exactly where:
verified quotations, locators, edition and format evidence, and scoped contributor
roles. A dedicated citation manager (Zotero) remains the bibliography of record for
style formatting, word-processor integration, and sources outside the library. The
Reading Room therefore exports verified records to the citation manager instead of
growing its own multi-style formatter, and its citation work concentrates on proving
quotations and locators against the source copy actually used (delivered in this release;
see the December 2026 amendment below for planned citation style-check profiles).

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

**Amended (December 2026; planned, not yet implemented in this release):** Courses and
standalone projects will record a required citation style so that the planned in-app
proofreading pass can check style as reviewable notes
([ADR 0021](0021-writing-stays-in-authors-editor-studio.md)). Styles will be data profiles
for that check, not formatters: the existing Chicago drafter remains the only built-in
citation drafter, Zotero handles style formatting in the author's editor, and this decision
stands.
