# Commands and curation

Executable: resolve `../scripts/library` relative to this reference's location,
or `scripts/library` relative to the host-provided library-search SKILL.md path.
Use `--help` for current options rather than inventing flags. Examples below
use `library` as shorthand for that absolute path. JSON output is bounded for
agentic use; keep source excerpts out of unnecessary conversational dumps.
There is no local or remote MCP server in this release; the zero-dependency
Agent CLI is the supported host-agnostic interface across Antigravity (Gemini),
Codex, and Claude Code.

```sh
export LIBRARY_PROJECT=PROJECT_ID
export LIBRARY_AGENT_NAME=antigravity   # or codex, or claude-code
library agent context --project "$LIBRARY_PROJECT" --agent-name "$LIBRARY_AGENT_NAME" --json
library agent policy status --json
library status --json
library sync --exact --json
library search 'water and belonging' --project "$LIBRARY_PROJECT" --agent-name "$LIBRARY_AGENT_NAME" --mode balanced --json
library scripture passage "Rom 8:25" --project "$LIBRARY_PROJECT" --agent-name "$LIBRARY_AGENT_NAME" --json
library scripture passage "Rom 8:25" --text-type commentary --resolution-kind inferred --json
library search 'group dynamics' --mode exploratory --json
library search 'exact words from a passage' --filter form=poem --json
library read PASSAGE_ID --project "$LIBRARY_PROJECT" --agent-name "$LIBRARY_AGENT_NAME" --context 3 --json
library cite PASSAGE_ID --project "$LIBRARY_PROJECT" --agent-name "$LIBRARY_AGENT_NAME" --json
library cite PASSAGE_ID --segment BLOCK_ID --json
library zotero export TARGET_ID --output record.csl.json
library zotero export TARGET_ID --json
library zotero status --json
library zotero send TARGET_ID --json
library search 'beatitudes' --filter text_type=commentary --json
library search 'water and belonging' --exact --json
library search 'water and belonging' --with-context --json
library search 'water and belonging' --with-context --context 3 --max-chars 8000 --json
library browse --sort creator --json
library browse 'psalms' --filter subject=poetry --json
library browse --classification themes=water --json
library correction show TARGET_ID --json
library focus list --json
library focus show FOCUS_ID --json
library course list --json
library course show COURSE_ID --with-holdings --json
library project list --json
library project ai-policy PROJECT_ID --json
library work-record show PROJECT_ID --json
library work-record verify PROJECT_ID --json
library usage list --project "$LIBRARY_PROJECT" --agent-name "$LIBRARY_AGENT_NAME" --json
library hybrid status --json
library local-embed candidates --json
library local-embed status --json
library local-embed estimate qwen3-embedding-0.6b --json
library local-embed estimate qwen3-embedding-0.6b --local-only --json
library local-embed download qwen3-embedding-0.6b --confirm-download --json
library local-embed build qwen3-embedding-0.6b --json
library local-embed build qwen3-embedding-0.6b --local-only --json
library local-embed restricted --json
library local-embed restricted --disable --json
library semantic enable --engine local:qwen3-embedding-0.6b --json
library eval status --json
library quotation-check check --file draft.docx --project "$LIBRARY_PROJECT" --agent-name "$LIBRARY_AGENT_NAME" --json
library quotation-check acknowledgments --project "$LIBRARY_PROJECT" --agent-name "$LIBRARY_AGENT_NAME" --json
library eval run --engine semantic --engine hybrid --engine hybrid_rerank --json
library eval run --plan-comparison --local-candidate qwen3-embedding-0.6b --reranker lexical --json
library serve
```

## Agent CLI session and policy enforcement

Start every project-backed agent session by exporting `LIBRARY_PROJECT` and
`LIBRARY_AGENT_NAME` (or passing `--project` and `--agent-name` on every call),
then run a read-only context snapshot:

```sh
export LIBRARY_PROJECT=PROJECT_ID
export LIBRARY_AGENT_NAME=antigravity   # or codex, or claude-code
library agent context --project "$LIBRARY_PROJECT" --agent-name "$LIBRARY_AGENT_NAME" --json
```

- `agent context` is a stateless, strictly read-only snapshot: it does **not**
  persist session identity across separate commands, creates no work-record
  directories or entries, and returns `project`, `actor`, `ai_policy`
  (inherited and effective code-enforced tool restrictions, restriction sources,
  active author overrides, `local_only_excerpt_bounds`, and
  `source_permission_precedence`), `work_record` (enabled state, verification
  status, counts, and summary), `agent_defaults`, and `instructions` (effective
  chat-activity rules, per-rule sources, honest `"Instruction the assistant
  follows"` labeling, citation style, and pasted syllabus AI statement, supplied
  strictly as instructions for the host without altering existing fields). It
  fails if the target Project is archived.
- **Session tracking flags, logging scope, and environment variables:** pass
  `--project` / `LIBRARY_PROJECT` and `--agent-name` / `LIBRARY_AGENT_NAME` on
  `search`, `scripture passage`, `read`, `contents`, `read-unit`, `cite`, `cite-unit`,
  `cite-selection`, `create-selection`, `selection`, `annotate`
  (`--origin codex --status provisional`), `usage record`, and `usage list`
  (and on `agent context`). Explicit CLI flags override environment variables,
  except that an active `LIBRARY_PROJECT` with `forbid_all_ai` cannot be
  bypassed by passing another `--project`.
  - **Automatically logged to enabled Project work records:** `search`, `scripture passage`, `read`,
    `contents`, `read-unit`, `cite`, `cite-unit`, `cite-selection`,
    `create-selection`, `selection`, `selection resolve`, `annotate`,
    `quotation-check check`, and `usage record` append attributed
    `ai_assistance` entries (and checkpoint `agent_policy_refusal` entries when
    refused) whenever the project's work record is enabled.
  - **Policy-checked and excerpt-bounded without appending allowed timeline
    entries:** exporting `LIBRARY_PROJECT` and `LIBRARY_AGENT_NAME` also binds
    `status`, `books`, `browse`, `book`, `project show`, `work-record show`,
    `work-record list-conversations`, `work-record list-evidence`, `usage list`, `hybrid status`,
    `local-embed candidates|status|estimate`, read-only `local-embed restricted`,
    `eval status`, read-only `eval baseline`, `eval report`,
    `correction show|preview|set|evidence` (`correction` also accepts
    `--project`), and author-only governance guards. These commands enforce
    Project AI policy (logging `agent_policy_refusal` on checkpoint refusals
    when enabled) and bound restricted excerpts without appending allowed
    timeline entries.
- **Exact-by-default agent search:** whenever `--agent-name` or
  `LIBRARY_AGENT_NAME` is active, `search` defaults to wholly local `--exact`
  retrieval with zero paid API calls, even if semantic search is configured for
  the library. Pass `--semantic` or `--engine openai` only when the user asks,
  the library has authorized semantic search, and Project AI policy permits it
  (`--engine local` is also available when local semantic indexing is explicitly
  requested and permitted). Outside agent mode, ordinary search combines
  keyword/phrase matching with an explicitly enabled OpenAI large semantic index
  when configured, or uses `--exact` for wholly local text search. Feature-flagged
  Reciprocal Rank Fusion (`--hybrid`) and on-device local reranking (`--rerank`,
  `--reranker lexical|fastembed|cross-encoder`) are **off by default**; enabling
  them never grants paid semantic permission, never bypasses exact-by-default
  agent mode or `local_only` bounds, and never mislabels a semantic-only
  connection as a direct match. Optional on-device local embedding candidates
  (`library local-embed`, searchable with
  `library search QUERY --local-candidate CANDIDATE_ID --hybrid --rerank`) use
  pinned revisions (`trust_remote_code=False`, `local_files_only=True`), require
  explicit `--confirm-download` before fetching weights, check free disk space
  before building per-work shards, and leave the paid OpenAI cache untouched.
  `local-embed build CANDIDATE_ID --local-only` embeds strictly `local-only`
  sources on-device with zero provider calls; mixed libraries merge OpenAI and
  local-only semantic hits purely by rank (Reciprocal Rank Fusion), record
  `semantic_engine` on hits, and report per-source engine coverage across
  `status`, `search`, and `book` (whether OpenAI or a local engine is the
  configured library default) without bypassing exact-by-default agent mode or
  `local_only` excerpt bounds.
- **`local_only` bounded excerpts:** in agent mode, sources with `local_only` AI
  processing permission (and projects with narrowing Project AI policy caps)
  are capped to `max_excerpt_chars` and `max_excerpt_blocks` (defaults: 600
  characters and 3 blocks, configurable by the author via `agent policy configure`
  within 100–4000 characters and 1–10 blocks). Continuation (`read --offset`,
  `read-unit --cursor`, `read-unit --anchor`) and oversized `create-selection`
  requests are refused with `code: "policy_refused"`.
  - **Top-level `bounded` / `bound_reason` markers:** emitted directly on
    `search`, `scripture passage`, `read`, `read-unit`, `contents`, `cite`, `cite-unit`,
    `cite-selection`, `create-selection`, `selection`, `usage record`,
    `work-record show`, `correction show`, `quotation-check check`,
    `quotation-check acknowledgments`, and `correction preview` (and on the
    refreshed `review` object returned by `correction set` and
    `correction evidence`).
  - **Nested scrubbing/bounding (no top-level `bounded` key):** `status`
    (scrubs `structure.reports` and `structure.review_books`), `books` /
    `browse` / `book` (scrubs structure diagnostics and bounds curation
    notes/evidence), `usage list` (marks each returned row with `bounded` /
    `bound_reason`), and `project show` (bounds nested `usage_entries` and
    `work_record`, sharing one per-work char and block budget).
  Shared character and block budgets apply across snippets, passage context,
  citation excerpts and component citations, curated notes and evidence,
  stored quotations, attached `work_record_entry` echoes, and review payloads.
- **Policy refusals and state errors:** when Project AI policy or source
  permission blocks an agent command, the CLI exits with status `1` and writes a
  JSON error object to stderr (with `--json`) containing `code: "policy_refused"`
  and `policy_refusal` (`command`, `rule`, `scope`, `policy_source`,
  `explanation`, `override_allowed`, `override_instructions`,
  `work_record_recorded`, `work_record_entry_id`). Corrupt, unreadable, or
  symlinked private policy/permission state fails closed with
  `code: "policy_state_error"` (exit `1`). Never bypass a refusal or bound by
  reading raw book or `.library` files directly or by clearing
  `LIBRARY_AGENT_NAME`.
- **Author-only governance commands:** when `LIBRARY_AGENT_NAME` (or
  `--agent-name` on commands that accept it) is set, the CLI refuses author-only
  mutations and attestations with `code: "policy_refused"`
  (`rule: "author_only_governance"`, `override_allowed: false`):
  `agent policy configure`, all `course` mutations (everything except `list` and
  `show`), all `project` mutations (everything except `list`, `show`, and `ai-policy`),
  `work-record` author-only mutations and export (`enable`, `disable`, `default`,
  `mark-read`, `verify-quotation`, `confirm-note`, `edit-note`, `dismiss-note`,
  `attach-evidence`, `unlink-evidence`, `add-manual`, `add-entry`,
  `import-conversation`, `link-conversation`, `unlink-conversation`, `redact`,
  `unredact`, `delete`, `export`),
  `ai-permission set`, `budget configure`, `semantic enable|disable`,
  `local-embed download|build`, mutating `local-embed restricted <candidate_id>|--disable`,
  `hybrid enable|disable`, `review enable|disable`, `intake` mutations (`add`,
  `review`, `pause`, `resume`, `undo`), `sync` without `--exact`, `focus set`,
  `taxonomy set`, `usage import`, `eval extract|list|show|add|judge|review|run`,
  `eval baseline --import|--from-file`, `quotation-check acknowledge|unacknowledge`, `annotate` unless `--origin codex --status provisional`, and
  `correction unset|decide|recommendation|apply|discard|rebase` (plus
  `correction set|evidence --verified yes` and modifying an already
  author-verified draft field). Use `library sync --exact --json` inside an
  agent session for local exact-index refreshes.

Inspect actual semantic coverage and pending updates rather than assuming engine
selection guarantees complete coverage. Review each result's reason and
limitations. Explicit filters narrow eligibility; they can exclude books with
unknown metadata, so omit them when merely expressing a preference.

## Search with context in one call

`--with-context` returns the same hits, order, reasons, limitations, and
warnings as the interface's search. Each hit also gets a `context` object:
`before`, `passage` (the matched text), and `after` are plain source text.
`section`, `location`, and `previous_passage`/`next_passage` are included for
navigation (along with `bookshare_reader_url` for Bookshare books carrying a
valid numeric `bookshare_id`: OPF-relative EPUB deep link or DOCX book-level
fallback; omitted for non-Bookshare works and never placed inside `citation`). On unbounded (`external_allowed`) sources, context follows the
matching excerpt within a long passage, and `offset`, `previous_offset`, and
`next_offset` identify source-character positions for continuing with
`library read PASSAGE_ID --offset OFFSET --json`. On bounded (`bounded: true`)
sources in agent mode, neighboring passages and continuation offsets are
disabled (`before`/`after` are empty and `next_offset` is `null`), and a single
per-work character cap is shared across returned passage context and citation
excerpts. Each hit also gets a `citation` object with the full note, short
note, bibliography, `ready`, `needs_review`, `missing_fields`, and `warnings`.
It is a draft until those warnings are resolved. In agent mode, `--with-context`
defaults to `--exact` and checks both `forbid_reading` and
`forbid_citation_drafting`; outside agent mode, engine defaults follow ordinary
search (add `--exact` for wholly local retrieval).

Output is bounded: `--context` neighboring passages per side (0–8, default 2),
`--max-chars` per hit (default 6000), and `--total-chars` across hits (default
60000). Direct hits are filled first. A hit past the total budget has
`context: null` and `context_omitted`. A hit whose source changed after the
search has `context_error` and, usually, `citation_error`; synchronize before
relying on it. Use `library read` or `library read-unit` for more text.

## Passage citations

Run `library cite PASSAGE_ID --json` after reading and verifying its context.
The same citation is available from the browser's passage view. Use the full
note for a first footnote/endnote, the shortened note for subsequent references,
and the bibliography entry for the source list. Keep the returned style/version
and readiness warnings visible in research notes until resolved. The command
is local and does not call an AI provider.

A citation cites the edition actually inspected. Verify publisher, publication
year, edition/volume, and distinct author/editor/translator roles in its title
and copyright pages. A copyright date, acquisition date, and edition year may
differ. Generated catalog display titles and filename separators may not be the
publisher's title. Use evidence-backed bibliography corrections, preserving user
edits; `annotate --help` and the metadata editor expose supported fields.

For essay, chapter, poem, note, or artwork credits, follow the shared
[contributor evidence workflow](contributors.md). It covers source boundaries,
distinct roles, unresolved names, and section- or passage-level bibliography
annotations. A study-note contributor does not author neighboring Scripture;
an indexed section can contain both.

Citations follow the locator ladder strictly: (1) **printed page** (explicit
source page markers, an author-recorded same-edition **page witness**, or PDF
page evidence pending verification), (2) **standard reference**, then (3)
**chapter or section** heading. Do not turn extraction block numbers, Word
layout breaks, PDF page indices, or reflowed pagination into print pages.
Inspect recorded page witnesses with `library page-witness list --json`
(author-only mutations `page-witness record` and `page-witness revoke` are
refused in Agent CLI mode, and different editions are rejected). A local
reading link aids resumption, while a catalog link identifies an edition; neither
proves a claim without the inspected passage. Respect task-specific output and
instructor style requirements; the library's Chicago default does not change
existing lesson gates or class-sharing conventions.

### Zotero CSL-JSON export and local send

`library zotero export TARGET_ID` accepts a work, section, reading unit,
selection, or passage ID (auto-detected, or set `--scope`). Without `--json` or
`--output`, stdout emits a standard top-level CSL-JSON array (`[ { ... } ]`)
ready for Zotero's **File → Import**, while review warnings print to stderr.
`--output` writes atomically to a new file path and refuses to overwrite an
existing file. `--json` returns the structured envelope with `items`,
`verification_state`, `unverified_fields`, `missing_fields`, `provenance`, and
`warnings`. Scoped contributor roles (`author`, `editor`, `translator`,
`container-author`), edition, book format read, and Reading Room verification
state are preserved; unverified, provisional, or disputed values are explicitly
marked and never silently exported as verified fact.

`--project` and `--agent-name` (or `LIBRARY_PROJECT` / `LIBRARY_AGENT_NAME`)
work across `library zotero`: agent mode honors `forbid_all_ai` and
`forbid_citation_drafting`, enforces `local_only` evidence bounds, and records
Project work-record entries when enabled.

`library zotero status` and `library zotero send TARGET_ID` communicate strictly
with Zotero desktop's loopback connector (`http://127.0.0.1:23119`, configurable
only to loopback addresses via `--zotero-url`), never external servers. When
Zotero is not running, `send` reports a graceful fallback message (exit code 1)
without modifying Zotero or library records.

## Evidence-backed metadata

Use the target work, section, or passage ID returned by the library. Submit an annotation
with the field, JSON value, evidence, origin, and status. For example:

```sh
library annotate WORK_ID --field profile --value '{"subjects":["ecology"],"forms":["poem"],"themes":["water"]}' --evidence 'Contents and the inspected water poems; precise section IDs recorded in research notes.' --origin codex --status provisional
```

When `annotate` reports `index_refresh_required`, run `library sync --exact --json`
(or author-only `library sync --json` outside an agent session when semantic
indexing is authorized) to publish those edits into search. Replace that evidence with actual inspected
locations. A broad book profile is
an aid to discovery, not a claim that every section has every label. Add
section-level labels when the inspected text supports them. Record competing
interpretations and uncertain attribution explicitly. Reserve `origin=user`
for the user's edits or an explicit correction they give; use `--origin codex`
(the CLI's agent-origin value) for agent-proposed provisional annotations rather
than presenting an agent inference as the user's confirmed classification.
Regeneration preserves user edits.

Passage IDs accept `bibliography`, `attribution`, `notes`, `text_type`, and
`segments`. Use passage bibliography when the entire verified passage has a
narrower credit than its containing section. Use evidence-backed segments when
different portions need distinct credits; see [text types and mixed passages](text-types.md).
These annotations do not automatically classify the rest of the library.
Unchanged bibliography fields inherit the section, while passage corrections
override matching fields. `cite` reads the latest corrections immediately;
search and reading need the reported synchronization. A source change can make
a passage correction inactive: review `orphaned_passage_curation_count` in
`status`, inspect the new source span, and deliberately reapply only supported
corrections. See [the contributor guide](contributors.md) for the scoped example.

## Review and correct metadata

`library correction` is the interface's **Review and edit information** page
for a book, section, or passage ID. It uses the same draft, so work started in
either place continues in the other. It applies the same rules: inherited
fields are read-only on a section, a changed value loses its verification, and
a stale `--version` is refused.

```sh
library correction show TARGET_ID --json
library correction set TARGET_ID --field bibliography.authors --value $'First Author\nSecond Author' --evidence 'Opening byline of the section.' --json
library correction evidence TARGET_ID --field bibliography.authors --evidence 'Byline and contents page.' --json
library correction decide TARGET_ID --item ITEM_ID --decision keep --json
library correction preview TARGET_ID --item RECOMMENDATION_ID --json
library correction recommendation TARGET_ID --item RECOMMENDATION_ID --decision accept --json
library correction apply TARGET_ID --field bibliography.authors --json
library correction discard TARGET_ID --json
```

`show` lists each field's key, kind, current value, status, and whether it is
editable. It also lists the pending draft, review items, recommendations, and
bounded source evidence. Pass its `revision` and `version` back with
`--revision`/`--version` to refuse a write if the review changed meanwhile.
Name fields take one person per line; tag fields are comma-separated. Only
`apply` changes library information. It saves the selected draft fields as
the **user's** corrections: `provisional` unless verified, `confirmed` if
verified. Repeating a `--request-id` never saves twice.

In agent mode (`LIBRARY_AGENT_NAME` set), agents may inspect (`show`, `preview`,
subject to `forbid_reading`, `forbid_citation_drafting`, and bounded excerpts)
and prepare unverified draft proposals (`set` and `evidence` without
`--verified yes`, and without modifying already author-verified draft fields).
`unset`, `decide`, `recommendation`, `apply`, `discard`, `rebase`, and
`--verified yes` are author-only and fail closed with `code: "policy_refused"`
in agent mode so the author makes final review decisions and saves corrections
directly (either in the terminal without `LIBRARY_AGENT_NAME` or in the Reading
Room interface). For an agent's own provisional annotation outside the review
draft, use `annotate --origin codex --status provisional` (with `--project` /
`--agent-name` when inside a Project). Requesting paid AI suggestions remains an
interface-only action; suggestions already generated appear in `show` as items
and recommendations.

## Browse the shelves

`library browse` matches the interface's shelves. It takes an optional title
or creator query, `--filter subject=…`, `form=…` or `author=…`,
`--sort title|creator`, and paging. `--classification FACET=VALUE` lists every
available book with one classification from `taxonomy list` (for example
`themes=water` or `people=Julian of Norwich`), like **Subjects & connections**.

Research focuses contain a name, description, preferred subjects, forms and
books, and breadth (`focused`, `balanced`, or `exploratory`). Inspect the current
record with `focus list` / `focus show`; `focus set` is author-only when
`LIBRARY_AGENT_NAME` is set (run it directly as the author or edit focuses in
the local interface). Shared focuses should express reusable preferences, not
hardcoded current inventories.

## Vocabulary and faceted browsing

Use the Reading Room’s **Subjects & connections** page to browse overlapping
classifications, including labels on individual sections. Counts are distinct
available books, not repeated labels. The vocabulary editor keeps aliases and
broader, narrower, or related terms together; these are discovery relationships,
not evidence of historical influence.

```sh
library taxonomy list --query poetry --json
library taxonomy set haiku --value '{"label":"Haiku","aliases":["hokku"],"broader":["poetry"],"related":["ecology"],"origin":"codex","status":"provisional","evidence":"An explicit discovery vocabulary proposal; verify against inspected source usage."}' --json
```

`taxonomy list` works in agent sessions; `taxonomy set` is author-only when
`LIBRARY_AGENT_NAME` is set. Create a missing relationship target before linking
to it. Vocabulary updates do not relabel source books or require re-extraction;
annotate the actual work or section separately when its text supports a
classification. Preserve user corrections and use provisional agent origin
(`"origin":"codex"`, the CLI's agent-origin value) for agent-generated proposals.

## Complete units and exact selections

```sh
library contents WORK_ID --project PROJECT_ID --agent-name HOST_NAME --json
library read-unit UNIT_ID --project PROJECT_ID --agent-name HOST_NAME --json
library read-unit UNIT_ID --cursor NEXT_CURSOR --project PROJECT_ID --agent-name HOST_NAME --json
library cite-unit UNIT_ID --project PROJECT_ID --agent-name HOST_NAME --json
library create-selection UNIT_ID --file /absolute/path/to/source-ranges.json --project PROJECT_ID --agent-name HOST_NAME --json
library selection SELECTION_ID --project PROJECT_ID --agent-name HOST_NAME --json
library selection resolve RECEIPT_ID --project PROJECT_ID --agent-name HOST_NAME --json
library selection resolve --file /absolute/path/to/quotation-receipt.json --project PROJECT_ID --agent-name HOST_NAME --json
library cite-selection SELECTION_ID --project PROJECT_ID --agent-name HOST_NAME --json
```

The ranges file is a JSON list such as
`[{"block_id":"BLOCK_ID","start":4,"end":27}]` (or pass `--ranges` inline).
Offsets count Unicode code points in original block text; end is exclusive.
Include every intervening source block for a contiguous multi-paragraph
selection. Use returned source coordinates, not quotation searching. Every
verbatim quotation placed by an agent must come from an explicit selection and
carry its returned **quotation receipt** (`quotation_receipt`, including
`receipt_id`, `selection_id`, `content_fingerprint.quotation_sha256`,
`source_coordinates`, and `locator`); label any paraphrase explicitly as
paraphrase rather than presenting it as a verbatim quotation. Confirm
`quotation` before citing or recording. Resolve receipts deterministically via
`library selection resolve RECEIPT_ID --json` (or `--file` / inline JSON
receipt, or `/selections/resolve` in the UI). Source changes or receipt
mismatches leave the receipt explicitly **unresolved** (`resolved: false`,
`status: "unresolved"`) with diagnostics instead of silently moving it to
different text. Mixed credits return component citations or
warnings; exact anchoring does not verify a printed page. For Bookshare books
with a valid numeric `bookshare_id`, `read-unit` and `read` outputs include
`bookshare_reader_url` in navigation metadata (strictly excluded from `cite`,
`cite-unit`, and `cite-selection`). Whole-unit citations

resolve their own scope. In agent mode on bounded (`local_only` or
policy-capped) sources, `--cursor` / `--anchor` stepping and oversized
`create-selection` ranges are refused with `code: "policy_refused"`, and
returned `quotation` prose in `selection`, `selection resolve`, and
`cite-selection` stays bounded.

```sh
library usage record --project PROJECT_ID --agent-name HOST_NAME --event '{"kind":"used","target_scope":"selection","target_id":"SELECTION_ID","evidence":"/absolute/path/to/research-note.md"}' --json
library usage record --project PROJECT_ID --agent-name HOST_NAME --event '{"kind":"inspected","target_scope":"unit","target_id":"UNIT_ID","evidence":"/absolute/path/to/research-note.md"}' --json
```

## Courses and Projects

Courses and Projects live in the library's private `.library` state. A Course holds a term, title, required citation style (`chicago_18` / Chicago 18 notes-bibliography in this release; more styles planned), pasted syllabus AI statement (`--syllabus-ai-statement` / `--ai-policy`), four chat-activity rules (`brainstorming_and_qa`, `outlining`, `draft_feedback`, `writing_paper_text`), optional code-enforced tool AI policy restrictions, and a required/recommended reading list (expectations, not holdings evidence). A Project is a single piece of work—either inside a Course or standing alone—that research-use events reference by stable `project_id`; standalone projects choose their own citation style (`chicago_18` in this release), while Course projects inherit their Course's required citation style. Course-to-Project inheritance is strictly narrowing for both code-enforced tool restrictions (boolean OR; numeric `min()`) and chat-activity rules (Course defaults disallow `outlining` and `writing_paper_text`; standalone projects default to all four allowed; Project policy can narrow allowed rules to disallowed, never broaden a Course rule without a recorded author override), and a source's `local_only` AI processing permission always takes precedence over Project AI policy and author overrides. Chat-activity rules are instructions the assistant follows (active in project chats now, planned for course chats when they arrive, and reported to external agent hosts under `agent context` `instructions` as instructions only); they never weaken code-enforced `forbid_all_ai` or `forbid_proofreading`.

Supported `--ai-restrictions` / `--ai-restrictions-file` keys (enforced in code) are boolean flags (`forbid_all_ai`, `forbid_search`, `forbid_semantic_search`, `forbid_reading`, `forbid_contents`, `forbid_citation_drafting`, `forbid_proofreading`, `forbid_record_use`, `require_local_only`) and numeric caps (`max_excerpt_chars` 100–4000, `max_excerpt_blocks` 1–10). Supported `--activity-rules` / `--activity-rules-file` keys (instructions the assistant follows) are `brainstorming_and_qa`, `outlining`, `draft_feedback`, and `writing_paper_text`: passing JSON via `--activity-rules` / `--activity-rules-file` replaces the stored rule map (reverting omitted keys to Course or Project defaults), while individual flags (`--brainstorming`, `--outlining`, `--draft-feedback`, `--writing-paper-text` using `allow` or `disallow`) perform partial updates without resetting other stored rules. `project override-add --rule` accepts both tool restriction keys and activity rule keys (never `local_only`).

```sh
library course create --term 'Spring 2027' --title 'Ethics Seminar' --citation-style chicago_18 --syllabus-ai-statement 'Keep work records. No AI outlining or drafting.' --ai-restrictions '{"forbid_semantic_search":true}' --outlining disallow --writing-paper-text disallow --json
library course update COURSE_ID --draft-feedback allow --json
library course show COURSE_ID --json
library course show COURSE_ID --with-holdings --json
library course rename COURSE_ID --title 'Christian Ethics Seminar' --json
library course reading-add COURSE_ID --title 'Moral Foundations' --author 'A. Scholar' --edition '2nd ed.' --isbn '978-0-00-000500-1' --requirement required --json
library course reading-update COURSE_ID --reading-id READING_ID --requirement recommended --json
library course reading-remove COURSE_ID --reading-id READING_ID --json
library course archive COURSE_ID --json
library course create --term 'Spring 2027' --title 'Moral Theology' --retain-until 2027-06-30 --json
library course update COURSE_ID --clear-retain-until --json
library project create --title 'Midterm Essay' --course COURSE_ID --draft-feedback disallow --json
library project create --title 'Community Workshop' --citation-style chicago_18 --json
library project update PROJECT_ID --retain-until 2027-07-15 --json
library project list --course COURSE_ID --json
library project ai-policy PROJECT_ID --json
library project override-add PROJECT_ID --rule forbid_semantic_search --reason 'Author approved semantic search for this project.' --json
library project override-add PROJECT_ID --rule outlining --reason 'Instructor approved outline feedback for capstone proposal.' --json
library project override-revoke PROJECT_ID --override-id OVERRIDE_ID --reason 'No longer needed.' --json
library project rename PROJECT_ID --title 'Final Ethics Essay' --json
library project archive PROJECT_ID --json
```

`course show COURSE_ID --with-holdings --json` compares the Course's reading list against current local holdings strictly read-only by normalized ISBN or title+author and reports matched work formats, printed-page presence (`has_printed_pages`), `bookshare_id`, and `ai_processing_permission`—with zero re-acquisition queue or DASS exporter. All `course` and `project` mutations (`create`, `rename`, `update` including `--retain-until`/`--clear-retain-until`, `archive`, `unarchive`, `reading-*`, `override-add`, and `override-revoke`) are author-only and fail closed with `code: "policy_refused"` when `LIBRARY_AGENT_NAME` is set. `course list|show`, `project list|show`, and `project ai-policy` remain readable in agent mode (`project show` bounds embedded usage and work-record excerpts).

## Project work records

Project work records live under private `.library/work-records/` state, are on by default for Course projects, and are optional (off by default, prompted interactively) for standalone Projects (`--work-record` / `--no-work-record` on `project`, or author-only `work-record enable|disable|default`). Entries are append-only, SHA-256 hash-chained, and never deleted automatically. Projects without the record enabled record nothing and create no work-record files. Courses and Projects accept an optional `--retain-until YYYY-MM-DD` retention end date (clearable with `--clear-retain-until`).

Author reading is never inferred from passive `read`, `read-unit`, `cite`, or page views: use explicit `work-record mark-read` scoped strictly to one `--unit` or `--passage` (never a whole book). Passing `--project PROJECT_ID` (without an agent name) to `create-selection`, `annotate`, `correction apply`, `usage record`, or a verified `cite` / `cite-unit` / `cite-selection --locator '{"verified":true,...}'` routes through the same shared recording function and records an author-attributed entry when the project's work record is enabled. `work-record add-note` records `reading`, `drafting`, `research`, or `discussion` Work notes: direct author calls attribute `attested by author`, whereas Agent CLI calls (`--agent-name` / `LIBRARY_AGENT_NAME`) record `recorded by agent, pending author confirmation` under `ai_assistance` until the author confirms, edits, or dismisses the note. In Agent CLI mode (`--project` / `LIBRARY_PROJECT` with `--agent-name` / `LIBRARY_AGENT_NAME`), library commands (`search`, `read`, `contents`, `read-unit`, `cite`, `cite-unit`, `cite-selection`, `create-selection`, `selection`, `selection resolve`, `annotate`, `usage record`, and `work-record add-note`) automatically log attributed `ai_assistance` entries (and checkpoint `agent_policy_refusal` entries) whenever the project's work record is enabled; policy-checked inspection commands (`status`, `books`, `browse`, `book`, `project show`, `work-record show`, `work-record list-conversations`, `work-record list-evidence`, `usage list`, and `correction show|preview|set|evidence`) enforce policy and excerpt bounds without appending allowed timeline entries.

```sh
library work-record show PROJECT_ID --json
library work-record enable PROJECT_ID --json
library work-record disable PROJECT_ID --json
library work-record mark-read PROJECT_ID --unit UNIT_ID --note 'Read section closely.' --json
library work-record mark-read PROJECT_ID --passage PASSAGE_ID --json
library work-record verify-quotation PROJECT_ID --selection SELECTION_ID --evidence 'Checked printed page 42.' --json
library work-record verify-quotation PROJECT_ID --passage PASSAGE_ID --segment SEGMENT_ID --evidence 'Checked component wording.' --json
library work-record add-note PROJECT_ID --category reading --date 2026-12-01 --source 'Bookshare Web Reader' --text 'Compared chapters 1 and 2.' --json
library work-record confirm-note PROJECT_ID --note-id NOTE_ID --json
library work-record edit-note PROJECT_ID --note-id NOTE_ID --text 'Revised reading note.' --note 'Updated scope' --json
library work-record dismiss-note PROJECT_ID --note-id NOTE_ID --reason 'Duplicate dictation' --json
library work-record attach-evidence PROJECT_ID --file /path/to/outline.md --kind process_evidence --source 'Google Docs outline' --date 2026-12-01 --json
library work-record list-evidence PROJECT_ID --json
library work-record unlink-evidence PROJECT_ID --attachment ATTACHMENT_ID --reason 'Superseded draft' --json
library work-record add-manual PROJECT_ID --date 2026-12-01 --tool 'Web assistant' --description 'Reviewed draft structure.' --json
library work-record add-entry PROJECT_ID --type author_note --category author_work --summary 'Reviewed primary chapter notes.' --json
library work-record import-conversation --file /path/to/transcript_full.jsonl --format auto --project PROJECT_ID --json
library work-record link-conversation --conversation CONVERSATION_ID --project PROJECT_ID --project OTHER_PROJECT_ID [--resume] --json
library work-record unlink-conversation --conversation CONVERSATION_ID --project PROJECT_ID --reason 'Optional reason' [--resume] --json
library work-record list-conversations [PROJECT_ID] --json
library work-record redact PROJECT_ID --entry ENTRY_ID --field details.description --start 0 --end 14 --reason 'Optional reason' --export-scope all --json
library work-record redact PROJECT_ID --conversation CONVERSATION_ID --turn 1 --field text --start 20 --end 32 --reason 'Optional reason' --export-scope instructor-share --json
library work-record redact PROJECT_ID --attachment ATTACHMENT_ID --field content --start 0 --end 18 --reason 'Private contact detail' --export-scope instructor-share --json
library work-record unredact PROJECT_ID --redaction REDACTION_ID --reason 'Optional reason' --json
library work-record stamp PROJECT_ID [--note 'Optional note'] [--agent-name HOST_NAME] --json
library work-record snapshot-draft PROJECT_ID --draft /path/to/draft.docx --json
library work-record record-proofread PROJECT_ID --agent-name HOST_NAME --draft /path/to/draft.docx --edits '{"edits":[{"edit_id":"edit_001","category":"spelling","before":"teh","after":"the"}],"comments":[]}' --json
library work-record reconcile-proofread PROJECT_ID --draft /path/to/revised.docx --pass PASS_ID --json
library work-record confirm-proofread PROJECT_ID --pass PASS_ID --decisions '{"edit_001":"adopted"}' --json
library work-record ready-to-submit-check --project PROJECT_ID --draft /path/to/final.docx --json
library work-record verify PROJECT_ID [--against 'RRFP1 ...'] [--agent-name HOST_NAME] --json
library work-record export PROJECT_ID --format html --export-scope instructor-share --output /tmp/work-record.html --json
library work-record export PROJECT_ID --format markdown --json
library work-record seal-submission PROJECT_ID [--file /path/to/final.docx | --no-file] --disclosure 'Final AI disclosure statement.' --json
library work-record export-packet PROJECT_ID --output /tmp/record-packet.zip [--output-dir /tmp/record-packet] [--export-scope instructor-share] --json
library work-record verify-packet /tmp/record-packet.zip [--against 'RRFP1 ...'] --json
library work-record delete PROJECT_ID --confirm-delete PROJECT_ID --acknowledge-retention-risk --json
```

`verify` exits non-zero and reports exact issues if any entry was altered, removed, inserted, or reordered, or if an archived draft snapshot, linked archived conversation transcript, or evidence attachment file is missing or tampered. Passing `--against "<work-record-reference>"` verifies the full current record, confirms the entry at the stamped sequence carries that exact recorded verification code, and reports how many entries currently follow it; it distinguishes malformed stamps, unknown/other records, sequences beyond the current head, mismatches (rebuilt/altered records), entry tampering, and linked archive verification failures. `stamp` (legacy alias `fingerprint`) produces a single-line, ASCII-only, paste-safe **Record stamp** (labeled **work record reference** in the app: fixed `RRFP1` prefix, opaque record label, sequence number, verification code, and UTC time—no titles or personal data) together with a short spoken summary, and appends a `record_fingerprint_shared` entry *after* the stamped head so the stamp remains valid. Agents may request a Record stamp with `--agent-name` / `LIBRARY_AGENT_NAME`; the entry is attributed to the agent with `delivery_claimed: false`, never claiming delivery (the author still pastes it manually). A Record stamp shows the stamped entries existed in that state by the time it was shared and still start this valid record; it does not prove what the record contains, that the record is complete, that entries after that sequence could not have been replaced since sharing, that no AI was used outside the record, or where ideas came from. `ready-to-submit-check` (legacy alias `pre-submission-check`) runs the soft-gate review; `export-packet` / `verify-packet` (legacy aliases `export-bundle` / `verify-bundle`, accepting `--packet` or `--bundle`) build and verify self-contained offline **Record packets**. `record-proofread` checks Project AI policy first (`forbid_proofreading` or `forbid_all_ai` fails closed with `policy_refused` unless the author has recorded an explicit override with reason), archives a dated, byte-identical `.docx`, `.md`, or `.txt` **Draft snapshot** under private `.library/work-records/_snapshots/` (also pre-capturable via `snapshot-draft` and referenced with `--snapshot`), and records structured **AI revision** mechanics edits (`spelling`, `grammar`, `punctuation`, `turabian`) separately from substantive `comments`; `reconcile-proofread` classifies proposed edits as `adopted`, `rejected`, `rewritten`, or `ambiguous` against an updated draft (recording `editorial_decision` when run by the author, or a provisional `ai_revision` observation when run by an agent so ambiguous matches stay unresolved until author confirmation via `confirm-proofread`). `attach-evidence` archives `.md`, `.txt`, `.json`, `.html`, and `.pdf` files byte-identically under private `.library/work-records/_attachments/` (`0o600`, no symlinks) as `process_evidence` (exported under Author's work) or `external_chat` (exported under AI assistance), rendering escaped `.md`/`.txt` files inline and referencing `.json`/`.html`/`.pdf` files by verified file digest; `unlink-evidence` appends an unlink entry while preserving the archived bytes. `import-conversation` archives full Antigravity transcripts (`transcript_full.jsonl`; compact logs carrying `truncated_fields` are rejected) and Codex session logs byte-for-byte under private `.library/work-records/_conversations/` without modifying the source file; one conversation can link to several projects, and `unlink-conversation` appends an unlink entry without deleting the archived copy. `redact` appends a visible export redaction referencing a validated span (entry `summary` or `details.<key>`, conversation turn `text`, `thinking`, or `tool_call.<index>.args`, or inline `.md`/`.txt` attachment `content`) without altering original bytes; `unredact` appends a `redaction_removed` entry. `delete` requires explicit confirmation (`--confirm-delete PROJECT_ID`, or interactive typed confirmation on a TTY) and `--acknowledge-retention-risk` for Course projects inside a configured retention window or with no retention date set; it deletes only that project's record files while keeping the Project and shared archived conversations intact. Author-only work-record actions (`enable`, `disable`, `default`, `mark-read`, `verify-quotation`, `confirm-note`, `edit-note`, `dismiss-note`, `attach-evidence`, `unlink-evidence`, `add-manual`, `add-entry`, `import-conversation`, `link-conversation`, `unlink-conversation`, `redact`, `unredact`, `confirm-proofread`, `acknowledge-ready-to-submit`, `acknowledge-pre-submission`, `unacknowledge-ready-to-submit`, `unacknowledge-pre-submission`, `seal-submission`, `export-packet`, `export-bundle`, `delete`, and `export`) fail closed with `code: "policy_refused"` when `LIBRARY_AGENT_NAME` is set. Manual AI entries are labelled as attested by the author, not verified by the library. Exports place the process summary of the author's own work (including confirmed Work notes and `process_evidence` attachments) before AI assistance (including unconfirmed agent-dictated notes and `external_chat` attachments), followed by full unexcerpted linked conversations (distinguishing author prompts from assistant responses and harness-injected context) and the complete timeline appendix.

## Usage history

```sh
library usage record --project PROJECT_ID --agent-name HOST_NAME --event '{"kind":"inspected","work_id":"WORK_ID","passage_id":"PASSAGE_ID","evidence":"/absolute/path/to/research-note.md"}' --json
library usage list --project PROJECT_ID --agent-name HOST_NAME --json
library usage migrate-status --json
library usage migrate-propose --json
library usage migrate-validate --plan PLAN_PATH --json
library usage migrate-apply --plan PLAN_PATH --confirm --json
library usage migrate-rollback --json
```

Prefer stable `project_id` references (via `--project PROJECT_ID` or `"project_id"` inside `--event`) for new research-use events rather than free-text `project` labels. Legacy free-text labels remain readable until migrated. To migrate historical free-text labels into Projects, start with `library usage migrate-propose` (optionally `--rules RULES.json`, `--out NAME.json`, or `--include-unassigned`), which writes a private review plan and Markdown summary inside `.library/usage-migrations/` without modifying library state. Nothing changes until the user reviews the plan and explicitly confirms `library usage migrate-apply --plan PLAN_PATH --confirm` (optionally `--confirmed-by` and `--note`). Every event maps to a verified `project_id` or is explicitly marked `unassigned`, original legacy labels are preserved alongside, re-running apply with the same confirmed plan is a no-op, and `library usage migrate-rollback` (optionally `--backup BACKUP_ID` or `--force`) restores the verified pre-migration snapshot. All five usage migration commands (`migrate-status`, `migrate-propose`, `migrate-validate`, `migrate-apply`, `migrate-rollback`) are author-only and fail closed with `code: "policy_refused"` when `LIBRARY_AGENT_NAME` (or `--agent-name`) is set. Only record events that actually occurred. Prefer stable source IDs and exact
evidence links. Historical imports use `library usage import PATH --json` with
the supported lesson or supplement source, preserving ambiguous matches and
deduplicating repeated imports. Do not import entire personal-writing text
as searchable book material. Keep research usage separate from the API budget
ledger, which accounts for reservations, retries, and actual paid usage.

## Acquisition handoff

`bookshare-download` owns authorization, strong EPUB format preference (for printed pages and chapter/page Bookshare Web Reader deep links), `inspect_book.py` pre-intake inspection, mandatory numeric `provider_id` provenance, and meaningful filenames. After verified placement, follow [source-neutral intake](intake.md):
prepare the placed book folder and `/absolute/context.json`, then hand off the
exact `library intake --path /absolute/book/folder --context /absolute/context.json --run-exact --json`
command (adding `--ai-permission local-only` for SMU Libraries / institutional
licenses or explicit `--ai-permission` for non-interactive PDFs) for the author
to submit directly without `LIBRARY_AGENT_NAME` (or via the Reading Room UI),
because `intake` mutations are author-only in agent mode.
Once submitted, the agent can track progress with
`library intake status INTAKE_ID --json` (checking `worker_active`, `readiness`,
`needs_ocr`, `skipped_local_only`, and `reason_code` such as `disk_space`) or run
synchronous zero-paid `library intake run INTAKE_ID --exact-only --json`, then
verify via Agent CLI (`agent context`, `book`, `search --exact --with-context`,
`read`, and `cite`, keeping `read.bookshare.org` out of citations).
The job snapshots the user's semantic and metadata-review permissions. New
libraries use local processing unless paid capabilities have been authorized.
Use `--local-only` when explicitly requested for one job without permanently
marking the source `local_only`; do not directly annotate generated
profiles as a parallel intake path. Inspect the outline and perform the bounded
[structure check](structure.md); successful extraction alone does not establish
chapter boundaries. Verify a distinctive passage and citation before calling it
ready for research. Resume incomplete stages without downloading again.

Normal sync uses the application's metered semantic pipeline only when approved. Download
success, exact-search readiness, structural quality, bibliography readiness,
and semantic readiness are separate states. Preserve stage outcomes and resume only incomplete work.
A citation draft with missing publication details is not a completed bibliography.
The application enforces spending limits; a skill invocation does not override
them, and paid-processing failures do not disable local text research.
