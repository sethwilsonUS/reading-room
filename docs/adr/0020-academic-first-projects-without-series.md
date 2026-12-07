# ADR 0020: Academic-first projects without Series

Status: accepted (planned; not yet implemented in this release, aside from updating the glossary)

The Reading Room is built first for academic research and writing: courses, papers, and the
provenance of their AI assistance. Series existed for recurring non-course work such as
lesson series and study groups, which their author now prefers to do in external agent hosts
without work records, and every extra grouping is a concept a new user must learn. Series
will therefore be removed. Courses group term-bound projects, and standalone projects cover
any other work where provenance matters, such as a church workshop.

## Decision

Planned for future releases (not yet implemented in code, web interface, CLI, or tests in
this release; the glossary entry is removed now):

- Remove Series from the data model, web interface, CLI, glossary, and tests.
- Preserve existing data on migration: each Series' projects become standalone projects with
  a visible "Formerly in series" note, migration persists each detached project's effective
  `work_record_enabled` setting (including settings inherited from its Series) while leaving
  explicit overrides intact, their work records are untouched, the store validator still
  reads older Series records so older libraries open, and the legacy project-label migration
  maps a `series` parent to `standalone`.
- When a standalone project is created, ask in plain language whether to keep a work record
  for it (default off); course projects keep the record on by default as in
  [ADR 0011](0011-project-work-records.md).
- Agent CLI research without a project stays untracked, as before.

## Consequences

- Recurring non-course work can still be organized as standalone projects but gets no
  shared grouping or shared default.
