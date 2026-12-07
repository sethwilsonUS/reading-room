# ADR 0018: The Reading Room never sends Local only text

Status: accepted (planned for the in-app assistant; not yet implemented in this release)

A source marked **Local only** carries a license, platform term, or personal choice that
keeps its text away from external AI providers, and the privacy guide promises that it is
never sent to one. The Agent CLI's bounded 600-character excerpts are compatible with that
promise only because the user's agent host, not the Reading Room, makes the provider request.
The in-app assistant ([ADR 0017](0017-in-app-ai-assistant-byo-provider-keys.md)) makes that
request itself, so the Reading Room must choose. It keeps the strict promise: in-app requests
contain no wording from Local only sources. Starting strict and loosening later on evidence
is easier to defend than the reverse.

## Decision

Planned for the in-app assistant (not yet implemented in this release; the Agent CLI lane is
already implemented):

- **Passage pointers instead of text.** The assistant searches locally across every source,
  but for Local only sources it receives only a **Passage pointer**—bibliographic metadata,
  ordinary structural heading, citation locator, and an opaque handle—never the passage
  wording. Because extracted heading paths can sometimes carry verbatim body or quoted text
  (such as a poem's opening line), headings containing quoted or source body wording are
  withheld or resolved locally rather than sent to the provider. The assistant can direct the
  author to a passage; the author opens, hears, and selects it. External AI allowed sources
  are read in full within size and cost limits. Project AI policy can narrow either case,
  never broaden it.
- **Outgoing-text check.** Before any chat message or draft leaves the computer, the local
  quotation-matching engine compares it with indexed Local only text. On a match the author
  removes the text or sends a version with it withheld; nothing is silently sent and nothing
  is silently blocked. The event is recorded.
- **Withheld quotations in drafts.** When a draft is sent for proofreading or feedback, quoted
  spans from Local only sources are replaced with placeholders and restored afterward, carrying
  out [ADR 0015](0015-local-snapshot-diff-proofreading-byo-agent.md)'s "omit or redact
  restricted source text before the handoff" automatically.
- **Two lanes, two plain sentences.** The privacy guide states that the Reading Room itself
  never sends retrieved passage body wording from Local only sources (including in the
  planned in-app assistant, where author-supplied messages and drafts are also checked
  against indexed Local only quotations), and separately that the Agent CLI hands bounded
  excerpts to the user's agent host, which may send them. The Agent CLI lane is unchanged.

## Considered options

- **The Agent CLI's bounded excerpts in the app:** rejected. The privacy promise would become
  false in the Reading Room's own voice, and a license that forbids AI tools is not satisfied
  by a character limit.
- **A third permission tier ("Short quotes allowed"):** deferred. It would let the assistant
  read short excerpts from opted-in sources but adds a permission most users cannot evaluate.
  Revisit if pointers-only regularly blocks useful research.

## Consequences

- The assistant cannot summarize or argue with Local only texts directly; it acts as a
  research librarian that points to passages the author reads.
- The outgoing check covers indexed text only and matches quotations, not paraphrase.
