---
name: library-search
description: "Search a local Reading Room book library for passages, context, and interdisciplinary connections; read and verify results, maintain research focuses and evidence-backed metadata, and record source use. Use for book-based research, teaching, and writing."
---

# Shared Library Search

Prefer usable local sources in the configured library. Resolve the absolute
path of [scripts/library](scripts/library) relative to this SKILL.md's location
provided by the agent host (Antigravity, Codex, or Claude Code). Invoke that
launcher; every `library` command below is shorthand for its absolute path, not
a command assumed to be on PATH. It finds the checkout and virtual environment
even through installed skill symlinks. For the other two sibling skills, use
`../library-search/scripts/library`.

There is **no local or remote MCP server** in this release. Do not look for a
`library mcp` command or MCP host configuration; the zero-dependency Agent CLI
(`scripts/library`) is the supported host-agnostic interface.

Run `library doctor --json` to confirm the configured root and setup. Root
precedence is explicit `--root` before the command, `LIBRARY_ROOT`, the checkout's
saved setup binding, then `~/Documents/Reading Room`. Do not guess a personal path. The index
is shared across projects; a book's original purpose does not restrict later
use. Leave original books unchanged. Private records live in the root's `.library`.

The interface normally uses `http://127.0.0.1:18765`; consult diagnostics for a
custom address. Login startup is optional. Intake work needs a running service:
reuse an existing one, or start `library serve` (browser) or `library app`
(native window, which reuses a running server), avoiding duplicate servers.
Search, reading, citations, and corrections work without it. Neither skill
invocation nor an available key authorizes AI setup.

## Agent CLI session workflow

Follow this workflow in Antigravity (Gemini), Codex, Claude Code, and any other
local agent host:

1. **Start every project-backed session read-only:** export `LIBRARY_PROJECT`
   and `LIBRARY_AGENT_NAME` (using a clear host identity such as `antigravity`,
   `codex`, or `claude-code`), then run
   `library agent context --project PROJECT_ID --agent-name HOST_NAME --json`.
   `agent context` is a stateless, strictly read-only snapshot (it does **not**
   persist session identity across separate commands and creates no work-record
   directories or entries) returning active project metadata, inherited and
   effective code-enforced Course/Project AI policy restrictions, active author
   overrides, `local_only_excerpt_bounds`, work-record status and verification
   state, `agent_defaults`, and a clearly labeled `instructions` section
   carrying the effective chat-activity rules (Brainstorming and Q&A, Outlining,
   Feedback on your draft, Writing text for your paper), required citation style
   (`chicago_18`; more styles planned), and pasted syllabus AI statement. Follow
   those `instructions` in conversation and quote the syllabus statement when
   declining a disallowed activity; remember that external hosts receive them as
   instructions only (in Reading Room itself, they are active in project chats
   now and planned for course chats when they arrive) and they never weaken
   code-enforced `forbid_all_ai` or `forbid_proofreading`.
2. **Keep `--project` / `LIBRARY_PROJECT` and `--agent-name` / `LIBRARY_AGENT_NAME`
   active on every library command:** export `LIBRARY_PROJECT` and
   `LIBRARY_AGENT_NAME` in the session environment or pass `--project PROJECT_ID`
   and `--agent-name HOST_NAME` on `search`, `scripture passage`, `read`, `contents`, `read-unit`,
   `cite`, `cite-unit`, `cite-selection`, `create-selection`, `selection`,
   `annotate`, `quotation-check check`, `quotation-check acknowledgments`, `usage record`, `usage list`, and agent-dictated `work-record add-note`. Explicit flags override
   environment variables when both are supplied, except that an active
   `LIBRARY_PROJECT` enforcing `forbid_all_ai` cannot be bypassed by passing a
   different `--project`.
   - `search`, `scripture passage`, `read`, `contents`, `read-unit`, `cite`, `cite-unit`,
     `cite-selection`, `create-selection`, `selection`, `selection resolve`,
     `annotate` (`--origin codex --status provisional`), `quotation-check check`,
     `usage record`, and agent-dictated `work-record add-note` (attributed as
     `recorded by agent, pending author confirmation`) automatically append
     attributed `ai_assistance` entries (and checkpoint
     `agent_policy_refusal` entries) when the project's work record is enabled.
   - Exporting `LIBRARY_PROJECT` and `LIBRARY_AGENT_NAME` also binds `status`,
     `books`, `browse`, `book`, `project show`, `work-record show`,
     `work-record list-conversations`, `work-record list-evidence`, `usage list`,
     `correction show|preview|set|evidence`, and author-only governance guards;
     those inspection/draft commands enforce Project AI policy and bound
     restricted excerpts without appending allowed timeline entries.
3. **Exact-by-default agent search:** when `--agent-name` or `LIBRARY_AGENT_NAME`
   is set, `library search` defaults to wholly local exact-text search (`--exact`)
   with zero paid API calls, even when semantic search is enabled for the library.
   Pass `--semantic` or `--engine openai` only when the user explicitly requests
   semantic search, the library has authorized it, and Project AI policy allows it.
4. **Honor `local_only` bounded excerpts and `policy_refused` errors — never
   bypass:**
   - Sources with `local_only` AI processing permission (and projects with
     narrowing Project AI policy caps) are capped to `max_excerpt_chars` and
     `max_excerpt_blocks` (default 600 characters / 3 blocks), with continuation
     (`--offset`, `--cursor`, `--anchor`) and oversized `create-selection` calls
     refused. Top-level `bounded: true` / `bound_reason` markers appear on
     `search`, `scripture passage`, `read`, `read-unit`, `contents`, `cite*`, `create-selection`,
     `selection`, `usage record`, `work-record show`, `correction show`,
     `quotation-check check`, `quotation-check acknowledgments`, and
     `correction preview` (and on the refreshed `review` object from
     `correction set|evidence`); `status`, `books`/`browse`/`book`, `usage list`
     (per-item), and `project show` (nested `usage_entries`/`work_record`)
     scrub or bound nested fields without adding a top-level `bounded` key.
   - When any command exits with status `1` and `code: "policy_refused"` (printed
     as JSON on stderr with `--json`), report the `policy_refusal` details
     (`rule`, `policy_source`, `explanation`, and `override_instructions`) to the
     user and stop that action. Active Project work records automatically log
     checkpoint refusals as `agent_policy_refusal` entries.
   - **Never bypass** bounded excerpts or `policy_refused` errors by reading raw
     `.epub`, `.docx`, `.pdf`, `.library`, or index files directly from disk, fetching
     localhost `read_url` / web reader endpoints directly as an agent, stepping
     around caps, or unsetting/clearing `LIBRARY_AGENT_NAME` or omitting
     `--agent-name`.
5. **Respect author-only governance commands:** when `LIBRARY_AGENT_NAME` (or
   `--agent-name` on commands that accept it) is set, author-only governance,
   author-attestation, and paid-authorization commands fail closed with
   `code: "policy_refused"` (`rule: "author_only_governance"`):
   `agent policy configure`, all `course`/`project` mutations
   (`create`, `rename`, `update` including `--retain-until`/`--clear-retain-until`,
   `archive`, `unarchive`, `reading-*`, `override-add`, `override-revoke`),
   `work-record` author-only mutations and export (`enable`, `disable`, `default`,
   `mark-read`, `verify-quotation`, `confirm-note`, `edit-note`, `dismiss-note`,
   `attach-evidence`, `unlink-evidence`, `add-manual`, `add-entry`,
   `import-conversation`, `link-conversation`, `unlink-conversation`,
   `redact`, `unredact`, `confirm-proofread`, `acknowledge-ready-to-submit`, `acknowledge-pre-submission`, `unacknowledge-ready-to-submit`, `unacknowledge-pre-submission`, `seal-submission`, `export-packet`, `export-bundle`, `delete`, `export`), `ai-permission set`,
   `budget configure`, `semantic enable|disable`, `review enable|disable`,
   `intake` mutations (`add`, `review`, `pause`, `resume`, `undo`),
   `sync` without `--exact`, `focus set`, `taxonomy set`, `usage import`,
   `usage migrate-*` (`migrate-status`, `migrate-propose`, `migrate-validate`,
   `migrate-apply`, `migrate-rollback`),
   `annotate` unless `--origin codex --status provisional`, `quotation-check acknowledge|unacknowledge`, and `correction`
   `unset|decide|recommendation|apply|discard|rebase` (or `--verified yes` /
   editing an already author-verified draft change). Only the author runs those
   directly without `--agent-name` or `LIBRARY_AGENT_NAME` set.

## Search a changing shelf

1. Run `library status --json` at the start of a research session (after
   `library agent context` when working inside a Project). Review
   freshness, extraction failures, pending metadata, semantic coverage, and
   structural outcomes. Normal sync checks structure automatically;
   `needs_review` indicates uncertain boundaries, not necessarily missing text.
   Run `library sync --exact --json` when freshness indicates additions, changes,
   removals, pending curation/index changes, or an absent index (plain `sync`
   without `--exact` is author-only when `LIBRARY_AGENT_NAME` is set so agent
   sessions do not start paid semantic builds). Do not reopen
   every original or read the entire catalog on every query. Synchronization does not require the acquisition
   audit or retained download archives.
2. Search the actual question using a suitable focus and mode. Begin with
   direct concepts or a precise phrase, then try meaningful synonyms or an
   exploratory question when useful. Use explicit filters only when the user
   or question requires exclusions; focus preferences rank rather than exclude.
   In agent mode (`--agent-name` or `LIBRARY_AGENT_NAME`), `search` defaults to
   wholly local exact-text search with zero paid requests; opt into authorized
   semantic retrieval only with explicit `--semantic` or `--engine openai` when
   the user asks and Project AI policy allows it. Outside agent mode, ordinary
   search combines exact text with an explicitly enabled OpenAI large semantic
   index, or uses `--exact` for wholly local retrieval. Check actual indexed
   coverage; a selected engine does not mean every new or changed book is already
   embedded.
3. Prefer `search ... --with-context --json` to get each hit's surrounding
   source text and citation draft in one call (see
   [commands](references/commands.md#search-with-context-in-one-call)).
   Share a search result’s `read_url` as a local browser link for the
   author/user—never fetch or open `read_url` directly as an agent to bypass
   CLI bounds. When a Bookshare title carries a valid numeric `bookshare_id`,
   `search`, `read`, `read-unit`, and `book` outputs also include
   `bookshare_reader_url` (an OPF-relative spine/anchor deep link for EPUBs,
   or book-level fallback for Bookshare DOCX; omitted for non-Bookshare works).
   You may surface `bookshare_reader_url` for the user's convenience reading,
   never as a scholarly citation URL. In agent sessions, always read through the policy-checked CLI
   using `library read-unit UNIT_ID --project PROJECT_ID --agent-name HOST_NAME --json`
   for a unit and `library contents WORK_ID --project PROJECT_ID --agent-name HOST_NAME --json`
   for the hierarchy. Follow explicit continuation cursors on unbounded
   (`external_allowed`) sources; one returned page may not contain the whole unit.
   On bounded (`bounded: true`) sources, continuation cursors and offsets are
   intentionally disabled and must be honored without bypassing. For unresolved
   boundaries, use the labeled excerpt through
   `library read ID --context 3 --project PROJECT_ID --agent-name HOST_NAME --json`.
   Inspect the original only for permitted (`external_allowed`) sources when
   extraction, attribution, pagination, notes, or images remain uncertain and no
   Project AI policy forbids it. A snippet, generated profile, or similarity score
   is not evidence.

For newly acquired or explicitly selected existing EPUB, Word, or PDF books (text-layer or scanned on macOS), follow
[source-neutral intake](references/intake.md). It owns registration, automatic
provisional enrichment, progress, and resumption. Ordinary research and sync do
not authorize a new intake or an existing-library backfill.

At new-book intake, after structural extraction changes, or when a book's
contents look implausible, use the bounded [structure check](references/structure.md).
A substantial book indexed entirely as “Front matter,” or with far fewer
sections than its printed contents, needs inspection even when freshness,
text extraction, and semantic coverage are healthy. Do not repeat this audit
on every ordinary search.

Use the absolute skill-relative launcher described above. Read
[commands and curation](references/commands.md) for invocation examples,
research-focus editing, classifications, and usage recording.

Use `library focus list --json` to discover the user's actual research focuses.
Do not assume optional example focuses have been installed. Inspect each saved
focus rather than assuming its preferences never change.
Use `focused`, `balanced`, or `exploratory` to suit the question. The default
result budget is up to twelve direct hits and five possible connections;
request further bounded searches when they materially help.

## Verify meaning and attribution

Keep direct results and **possible connections** distinct. Explain a proposed
connection in terms of the actual passages and its limits. Semantic proximity
does not establish historical influence, authorial intention, shared doctrine,
or primary commentary coverage. Incidental verse mentions are not commentary
on that passage. Unknown metadata should prompt inspection, not exclusion.

Verify author or contributor, title, edition or volume, translation, and source
location. Anthology editors are not automatically the authors of poems or
essays; commentary contributors may differ by section. Read surrounding
argument and consequential notes, including across split Word files. Preserve
poetry lineation when checking wording. Do not turn extraction ordinals or
reflowed pages into printed-page citations.

For edited collections, uncertain credits, or new-book intake, follow
[finding and preserving contributors](references/contributors.md): check
opening and closing bylines, contents, rosters, and credits; establish the
contribution's boundaries and record evidence-backed attribution. Use bounded
checks of the material at hand. Unknown contributors remain visible as gaps,
without preventing text research or requiring a whole-book audit per query.

Use [text types and mixed passages](references/text-types.md) when Scripture,
commentary, poems, captions, or editorial material need distinct labels or
credits within one result. Classification is partial: unknown material stays
searchable, and a text-type filter can exclude unclassified relevant material.

Use `library cite-unit UNIT_ID --json` for a whole reading unit. **Every
verbatim quotation placed by an agent requires a quotation receipt created
through an explicit selection—never quote from raw search snippets, memory, or
unverified text, and always label paraphrase explicitly as paraphrase.**
Create a selection using source block IDs and Unicode code-point ranges via
`library create-selection UNIT_ID --ranges ... --project PROJECT_ID --agent-name HOST_NAME --json`
(or `--file`), confirm its reconstructed `quotation` and returned
`quotation_receipt` (`receipt_id`, `selection_id`, `content_fingerprint.quotation_sha256`,
`source_coordinates`, and `locator`), and cite it with
`library cite-selection SELECTION_ID --project PROJECT_ID --agent-name HOST_NAME --json`.
Attach or record the `quotation_receipt` (`receipt_id` and `selection_id`)
alongside every verbatim quotation placed in notes or drafts, and verify/re-check
receipts deterministically with
`library selection resolve RECEIPT_OR_JSON --project PROJECT_ID --agent-name HOST_NAME --json`
(or in the Reading Room UI). If resolving a receipt reports
`resolved: false` / `status: "unresolved"`, the source or target changed—do
not silently relocate the selection or treat the quotation as verified.
Paraphrased summaries or syntheses must be explicitly labelled as paraphrase
and must never carry a verbatim quotation receipt as though they were exact
source wording. Browser highlighting provides explicit citation and recording actions.
Never locate a saved quotation by matching text or reuse the first retrieval
chunk’s credit as the whole chapter’s credit. See [commands and curation](references/commands.md)
for selection and receipt examples. Existing passage references remain supported through
`library cite PASSAGE_ID --json`. Each citation operation returns a
Chicago notes/bibliography full note, shortened note, and bibliography entry,
with missing-field and locator-ladder warnings (preferring printed page, then
standard reference, then chapter or section—never extraction ordinals). Resolve
those warnings from the actual edition before treating a draft citation as
ready. When a copy lacks printed page markers, only an author-recorded
same-edition page witness (`library page-witness record`) can establish a
printed page; page witnesses are labeled distinctly from source page markers
and different editions are rejected. Bibliographic completeness
is separate from subject-profile completeness. Never replace a missing
contributor, publisher, edition year, or printed page with a plausible guess.
Keep chapter/poem authors, volume editors, and translators distinct; an
accessible export's download date or Bookshare notice is not its edition year.

Use the output in the task's requested citation format, retaining descriptive
absolute local-file links labeled as the user's library. Chicago is the library's
academic default, not a requirement to turn every lesson or Substack brief into
a footnoted paper. Honor an instructor's specified Chicago/Turabian edition,
SBL, or other style. Index IDs and local reader links help resume research;
they do not replace scholarly attribution or become public source URLs.
Retain stronger canonical-source and rights requirements. Keep copyrighted
excerpts brief, and do not distribute source books.

Use https://app.logos.com for missing resources, additional perspectives,
original-language tools, or unresolved questions. Prefer its web interface with
Limited View enabled; use the desktop app for a specific web gap. A separate
Logos pass or duplicate lookup is unnecessary when local sources meet the need.
The local shelf need not be exhausted before pursuing a useful external lead.
Use authoritative current, institutional, and primary sources where appropriate.

## Coverage, curation, and research memory

An empty result can mean a holdings gap, unsupported extraction, stale data, or
an unsuccessful query. Check status and sensible synonyms before reporting the
distinction. Never manufacture direct support from lateral results. A topic
such as Enneagram may honestly have no dedicated local books yet.

The supported optional semantic model is OpenAI `text-embedding-3-large`.
Ordinary `sync` updates exact search and an explicitly configured semantic index;
use its stage/coverage report to distinguish text-ready material from semantic
work still pending. Resume failed indexing without reacquiring the book.
Requests remain subject to the user's accepted application spending limits.
New setup offers $10 initial-build and $10 monthly limits for explicit acceptance;
existing libraries may have different limits. Do not bypass those limits with
ad hoc embedding calls. API failure or a ceiling must leave exact search,
reading, and citations available. The frozen pilot remains a separate comparison
record; report live full-library coverage rather than assuming pilot coverage.

Classifications generated by an agent are provisional, supported by inspected
front matter, contents, and selected passages (use `--origin codex --status provisional`
in `annotate`; other `--origin` or `--status` values are author-only in agent mode).
For intake, use the shared intake pipeline rather than direct annotations.
Outside intake, use `annotate` for explicitly requested, evidence-backed
provisional proposals, preserving user corrections and uncertainty.
`library correction` runs the interface's review workflow; in agent mode,
agents may inspect (`show`, `preview`) and draft unverified field changes or
evidence (`set`, `evidence` without `--verified yes`), while `unset`, `decide`,
`recommendation`, `apply`, `discard`, `rebase`, and `--verified yes` are
author-only ([commands](references/commands.md#review-and-correct-metadata)).
Taxonomy terms can overlap; do not move books into subject folders. The browser
interface offers the same focuses and editing operations as the command.

Record meaningful research use separately from source content, with an explicit
`target_scope` of `unit`, `selection`, or legacy `passage`. Opening or highlighting
text alone does not record use. Use the events
`inspected`, `offered`, `recommended`, `selected`, and `used` accurately, with
`--project` / `LIBRARY_PROJECT`, `--agent-name` / `LIBRARY_AGENT_NAME`, and
evidence links. A suggestion is not a selection; a selected item
is not proof that it was taught or published. Recent use informs discovery
without banning worthwhile repetition. Preserve each project's own research
record and approval gates.

If the command or index is temporarily unavailable, report the material limit
and continue with other available sources. Never fall back to reading raw book
files to bypass a `policy_refused` error, a `local_only` excerpt bound, or a
Project AI policy restriction; inspect raw permitted (`external_allowed`) files
only with bounded format-aware reads when no policy forbids it. Do not claim
that an unavailable index was searched.
