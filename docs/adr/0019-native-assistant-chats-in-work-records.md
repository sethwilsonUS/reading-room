# ADR 0019: Native assistant chats in project work records

Status: accepted (planned; not yet implemented in this release)

Extends [ADR 0011](0011-project-work-records.md).

Assistant chats replace most manual transcript exports and imports, so they must meet the
same standard as imported conversations—kept whole, attributed, never silently excerpted—
while raising questions imports never did: where a chat belongs before a project exists,
what happens when a prompt is edited or a response regenerated, and whether anything can be
said off the record. Each chat is recorded as it happens in the place its rules come from,
history is never rewritten, and nothing inside a project is off the record.

## Decision

Planned for future releases (not yet implemented in this release):

- **Three homes.**
  - A **project chat** follows the effective Course and Project AI policy. When the project's
    work record is enabled, each turn is appended to the record as it happens and is deleted
    only by explicit deletion of the record; in any project whose work record is disabled
    (standalone projects by default, or a course project whose work record was explicitly
    disabled), project chats still follow the effective Course and Project AI policy, stay
    with the project unrecorded and deletable, and say so plainly in the interface.
  - A **course chat** covers ideation before a project exists. It follows the Course policy,
    is kept privately, cannot be deleted during the course's record retention period, and is
    offered for linking when a project is created in that course.
  - A **private chat** sits outside any course or project, follows library defaults, belongs
    to no record, and stays deletable until the author links it to a project.
- **Linking is whole and visible.** "Start a project from this chat" or a later link attaches
  the entire chat, with the link date shown; selected turns are never linked.
- **No rewriting.** "Edit and resend" adds a turn that points to the one it replaces;
  "Regenerate" keeps every response. The default view shows the latest path; the record and
  detailed exports keep every branch.
- **No off-the-record mode inside a project.** Course rules can require complete records and
  treat deleting histories as concealment, so an in-project "incognito" switch would be a
  concealment feature. Personal material belongs in private chats.
- **What a turn records.** The author's and assistant's words in full; provider, model, and
  level; every tool call, recorded like Agent CLI actions; every Passage pointer supplied;
  policy declines; outgoing-text-check events; and the version of the Reading Room's
  instructions to the model, whose text is published in the documentation.
- **Activity rules.** The Course and Project AI policy gains four activity rules: brainstorming
  and Q&A, outlining, feedback on the author's draft, and writing text for the paper.
  Proofreading stays under the existing proofreading rule, and the all-AI prohibition still
  disables everything. Course projects default to **no outlining and no writing text for the
  paper**; standalone projects default to all four allowed. A pasted syllabus AI statement is
  given to the assistant, which quotes it when declining.
- **Honest enforcement labels.** Tool rules are enforced in code. Activity rules are
  instructions the assistant follows, which a determined prompt can sometimes defeat; the
  interface and documentation say so, declines are recorded as policy refusals, and every
  turn is recorded either way. Agent CLI hosts will see activity rules in `agent context` as
  instructions only.
- **Suggested, not made, selections.** The assistant proposes selections; the author confirms
  each one, and the record shows it as assistant-suggested and author-accepted.

## Considered options

- **An off-the-record aside inside projects:** rejected as a concealment feature.
- **Freely deletable course chats:** rejected because brainstorming a graded paper there and
  deleting it would reopen the same loophole through a side door.
- **No activity rules:** rejected because the record would have no stated policy to measure
  chats against.
- **An AI classifier reviewing every response:** rejected as costly, opaque, and still not
  enforcement.

## Consequences

- Visible export redaction keeps its existing backend, CLI, and web form, but the first
  release of the in-app assistant adds no new redaction interface; see
  [deferred work](../deferred.md).
- A course chat can outlive the paper it inspired; its retention follows the course.
