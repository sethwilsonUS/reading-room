# Everyday use

The Reading Room separates finding a passage from verifying what it supports. Search is a starting point: read the surrounding argument, check the actual contributor and edition, and resolve citation warnings before quoting.

On a brand-new library, the first launch opens a short, skippable **Welcome** tour (`/welcome`) for confirming your books folder, choosing a theme and reading text size, reviewing the main places, trying the read-only demonstration book, and optionally linking to **AI assistant** settings (without enabling any paid feature). After completion or skip it does not reappear unprompted, and it can always be reopened from **Help** (`/help`).

## Search and browse

Open the shelves to browse books by title or recorded creator. Creator search includes book-level authors, editors, and translators; it does not make every chapter contributor a book author.

Use a specific phrase for a direct wording search. With semantic search enabled, ordinary search also finds related ideas and reports its actual coverage. Results distinguish direct matches from possible connections. A plausible connection is not evidence that a source makes your exact argument.

```sh
./bin/library status --json
./bin/library search 'memory and place' --exact --json
./bin/library books 'poetry' --json
./bin/library browse --classification themes=water --json
```

For agents and scripts, `--with-context` returns the same results as the interface's search, each with its surrounding source text and a citation draft, in one bounded JSON response:

```sh
./bin/library search 'memory and place' --project PROJECT_ID --agent-name codex --with-context --json
```

In agent mode (`--agent-name` or `LIBRARY_AGENT_NAME`), `search` defaults to wholly local exact-text search (`--exact`) with zero paid API calls and enforces per-source `local_only` excerpt bounds and active Project AI policy restrictions. Each hit's `context` separates the matched `passage` from the text `before` and `after` it (on bounded `local_only` sources, neighboring passages and continuation offsets are disabled). Its `citation` carries the notes, bibliography entry, and the warnings and missing fields to resolve before submission. See the [command reference](../skills/library-search/references/commands.md#search-with-context-in-one-call) for the size limits.

Status checks file size and modification time without rereading every original. Synchronize after adding, changing, or removing files. Stale candidate passages are hidden rather than presented as current evidence.

### Query Scripture passages and contextual references

During exact indexing, the library extracts and normalizes explicit Scripture references from headings and paragraphs (covering the 66 Protestant canonical books and standard Episcopal/NRSV Apocrypha/Deuterocanonical books across full names, SBL, Chicago, and traditional abbreviations, ranges, lists, single-chapter books, and Roman numerals), as well as contextual references (`v. 25`, `vv. 19–31`, `verse 12`, `verses 4–8`, `ch. 5`, `chap. 8:1–4`) resolved from the nearest preceding unambiguous heading or chapter/book anchor within the same section or reading unit. Open **Scripture** (`/scripture`) in the Reading Room interface or query via CLI:

```sh
./bin/library scripture passage "John 3:16" --json
./bin/library scripture passage "Rom 8:28-30" --book WORK_ID --limit 50 --json
./bin/library scripture passage "Rom 8:25" --text-type commentary --resolution-kind inferred --json
./bin/library scripture passage "Isa 40" --source-kind heading --json
./bin/library scripture passage "Rom 8:25" --project PROJECT_ID --agent-name codex --json
```

Queries use **English** Bible chapter and verse numbering (`versification: "english"`) and state that Hebrew and Septuagint versification mapping remains deferred. Explicit references (`resolution_kind: "explicit"`) and contextual references (`resolution_kind: "inferred"`, carrying `inferred_from_ref`, `inferred_from_block_id`, and `inferred_from_heading` provenance) stay distinct; unmarked Scripture allusions remain deferred. Results group matches by book and source/text type (`scripture`, `commentary`, etc.), and each match returns its honest citation locator (printed page, standard reference, or chapter/section heading—never a raw extraction ordinal), a local Reading Room spot-check link, and—for Bookshare titles with a valid numeric `bookshare_id`—a separate `bookshare_reader_url` convenience link (never placed inside scholarly citation fields). Automated browser accessibility checks supplement, rather than replace, manual screen-reader and keyboard verification.

Search submission is explicit. Returning to a prior search restores available results without repeating a paid request. If the browser cannot retain that state, submit the search again intentionally.

## Read in context

Open a result to read its surrounding section. Supported books provide expandable contents and complete reading units with internal headings and verified note links. When boundaries are uncertain, the app preserves a labeled excerpt view rather than pretending it found a complete chapter.

The CLI exposes the same source context. Replace the uppercase identifiers with IDs from the previous result:

```sh
./bin/library read PASSAGE_ID --context 3 --json
./bin/library book WORK_ID --json
./bin/library contents WORK_ID --json
./bin/library read-unit UNIT_ID --json
```

For long units, follow the returned continuation information. Source structure, text availability, semantic coverage, and verified bibliography are separate measurements. An exported heading does not prove authorship, and a source mention does not necessarily mean sustained coverage of a subject.

### Open in Bookshare Reader

For Bookshare books with a valid numeric `bookshare_id`, the book, reading-unit, passage, and search-result views include an **Open in Bookshare Reader** link (`bookshare_reader_url` in CLI/JSON outputs) that opens in a fresh browser tab (`target="_blank" rel="noopener noreferrer"`):

- **Bookshare EPUBs:** book views link to `https://read.bookshare.org/?bookshareId=<id>`, while reading-unit, passage, printed-page, and search-result views add `&href=<url_encoded_opf_relative_member_and_optional_anchor>` using the extracted OPF-relative spine path and heading, element, or printed-page anchor ID.
- **Bookshare Word (`.docx`) copies:** fall back to the book-level URL (`https://read.bookshare.org/?bookshareId=<id>`) alongside the existing human-readable chapter or section cue.
- **Non-Bookshare PDFs and local works:** omit `bookshare_reader_url`.
- **Scholarly citations stay separate:** `bookshare_reader_url` is strictly a personal navigation convenience link and is never included in Chicago citation drafts or exported citation fields.

### Reading themes and display scaling

Use the **Appearance** control in the header or **Display options** inside a reading view to choose between **System** (follows macOS light or dark appearance by default), **Paper**, **Dark**, and **High contrast** themes. Reading views also provide in-app controls for text size (90%–270%), font family (Book serif, Clean sans, or locally bundled Atkinson Hyperlegible under SIL OFL 1.1), line spacing, and line length. Preferences are stored locally in the browser or desktop window and reflow reading text inside the window without horizontal panning; automated contrast and reflow checks supplement, rather than replace, manual zoom and screen-reader listening checks.

### Read aloud

Reading units and passage views include **Read aloud** controls and a **Read from here** button above every readable heading, paragraph, table, and source note. As speech plays, the current sentence is highlighted with theme-matched contrast and scrolled toward the vertical centre of the window (using instant scroll without animation when **Reduce motion** is enabled).

- **Keyboard controls:** Every action is tabbable in the **Read aloud** bar (`Read aloud` / `Pause` / `Resume`, `Stop`, `Previous sentence`, `Next sentence`, `Previous paragraph`, `Next paragraph`, and `Read-aloud options`). Modifier-key shortcuts (`Alt+Shift+P` / `Option+Shift+P` to start, pause, or resume; `Alt+Shift+S` to stop; `Alt+Shift+Left/Right` for sentences; `Alt+Shift+Up/Down` for paragraphs) work outside text inputs and form fields, and status changes announce through a permanently mounted live region.
- **Local voices by default:** Read-aloud uses local on-device system voices (`localService`) by default so source text does not leave your machine. Any non-local (cloud) voice option stays off by default and is disabled and refused for sources marked local-only.
- **Reading order and unit boundaries:** Headings and body paragraphs are read in document order, followed by source notes after the main text (controlled by **Include source notes** in **Read-aloud options**; starting directly from a note reads from that note). Reaching the end of a reading unit or continuation page stops cleanly without silently looping or moving focus, announces the boundary, and offers explicit links to continue the unit, open the next reading unit, or read again from the start. Navigating away stops playback immediately. Automated browser checks supplement, rather than replace, manual listening checks at your zoom level.

## Create citation drafts

Choose **Cite this passage** or a reading unit's citation action for Chicago notes-and-bibliography drafts. The app provides a full note, shortened note, and bibliography entry. Copy or export plain text, Markdown, JSON, or CSL-JSON for Zotero.

```sh
./bin/library cite PASSAGE_ID --json
./bin/library cite PASSAGE_ID --format note
./bin/library cite-unit UNIT_ID --json
./bin/library page-witness record --passage PASSAGE_ID --page 42 --witness-identity "Logos Bible Software" --witness-kind logos --edition-evidence "Confirmed identical 2024 edition text and imprint." --same-edition --checked-by "Reader Name" --json
./bin/library page-witness list --passage PASSAGE_ID --json
```

Citation drafts follow the locator ladder strictly in order of preference: (1) **printed page** (explicit source page markers, a recorded same-edition **page witness**, or PDF page evidence pending verification), (2) **standard reference** (edition-independent numbering such as `3.21.5`), and (3) **chapter or section** heading. Extraction block numbers, Word layout breaks, PDF page indices, and reflowed screen positions are navigation aids, never citation locators. Warnings explain which rung of the ladder was used and why.

A **page witness** (such as Logos or same-edition search-inside) records witness identity, same-edition evidence, who checked, and the check date, and is labeled distinctly from source page markers in CLI output, API payloads, exports, citation views, and Project work records. A witness from a different edition is strictly rejected.

Read the warnings. Unknown contributors, provisional publication facts, and missing page locators remain visible. An editor is not automatically the author of an essay.

Verify the edition you used. Where an edition has no printed page markers or same-edition page witness, use a standard reference or a supported chapter or section locator rather than inventing a page. The [contributor guide](../skills/library-search/references/contributors.md) explains scoped credits; the [glossary](../GLOSSARY.md) distinguishes a reading unit, indexed passage, citation locator, page witness, and contribution.

### Export verified records to Zotero

The Reading Room is the evidence layer; Zotero remains your bibliography of record. Export any book, section, reading unit, selection, or passage as standard CSL-JSON (`File → Import` in Zotero) or send it directly to a locally running Zotero desktop instance (`http://127.0.0.1:23119`):

```sh
./bin/library zotero export WORK_ID --output record.csl.json
./bin/library zotero export SECTION_ID --json
./bin/library zotero status --json
./bin/library zotero send WORK_ID
```

Exports preserve distinct contributor roles (`author`, `editor`, `translator`, and `container-author` / Zotero `bookAuthor`), the edition and book format actually read, and Reading Room verification status in Zotero's `Extra` field. An edited volume's editors are never turned into chapter authors. Unverified, provisional, or disputed fields stay clearly marked rather than exported as verified fact, and unverified DOIs, URLs, catalog ISBNs, or page locators are kept in notes rather than placed in verified bibliographic fields. `--output` writes to a new file path and refuses to overwrite an existing file.

Direct send talks strictly to Zotero on localhost (`127.0.0.1`, `localhost`, or `::1`), creates new items in Zotero's currently selected collection without altering existing entries, and returns a clear fallback message to import CSL-JSON when Zotero is not running. Both **Download CSL-JSON for Zotero** and **Send to Zotero** are available on book pages and citation views in the Reading Room.

Exact quotation selection currently uses mouse highlighting in the interface (or `create-selection` in the CLI). Select contiguous source text, choose **Cite selected text**, and confirm the reconstructed quotation and its **quotation receipt** (`receipt_id`, saved wording check, source coordinates, and citation locator). Saved selections preserve source coordinates and saved wording checks; a changed source leaves the selection and receipt explicitly **unresolved** (verify via `selection resolve RECEIPT` or `/selections/resolve` in the interface) instead of silently moving it to similar wording. A dedicated keyboard/screen-reader range-selection workflow is not part of this preview. Passage and whole-unit citations remain separate routes.

## Check quotations in drafts

Open **Check draft quotations** from any Project page (`/projects/PROJECT_ID/quotation-check`) or run `library quotation-check` to compare a `.docx` draft (including exported Google Docs files with body paragraphs, footnotes/endnotes, and rendered/unlinked Zotero citations), a Markdown draft, or a plain-text draft against matched copies in the library:

```sh
./bin/library quotation-check check --file draft.docx --project PROJECT_ID --json
./bin/library quotation-check acknowledge --project PROJECT_ID --quote "Quoted sentence." --locator "42" --status wording_drift --reason "Retained emphasis from seminar handout." --json
./bin/library quotation-check acknowledgments --project PROJECT_ID --json
./bin/library quotation-check unacknowledge ACK_ID --project PROJECT_ID --json
```

Matching runs strictly locally without paid API calls, tolerates permitted scholarly alterations (smart quotes, ellipses, and bracketed insertions), and reports any other wording differences precisely. Locators are checked against the citation locator ladder (`printed page` → `standard reference` → `chapter/section`, with recorded same-edition **page witnesses** labelled distinctly and extraction ordinals/PDF page indices rejected). Embedded quotations detected from a source's own quotation and attribution evidence are reported as `"quoted in"` cases. Results are ordered worst-first (`not in library`, `embedded quotation`, `locator mismatch`, `wording drift`, `verified`). Recording a reason-carrying acknowledgment closes a discrepancy against the Project without verifying it and expires automatically whenever the quoted text or cited locator changes.

## Check & Proofread Studio

Open **Open Check & Proofread Studio** from any Project page (`/projects/PROJECT_ID/studio`) to bring an exported draft into one workspace without leaving your writing editor ([ADR 0021](adr/0021-writing-stays-in-authors-editor-studio.md)):

- **Bring in a draft** by dragging and dropping a `.docx`, `.md`, or `.txt` file, using the keyboard-accessible file picker, or choosing **Latest draft in Downloads** to preview the newest `.docx` or `.md` export (showing its name, format, size, and modified time before use). On macOS, if folder permission for Downloads is declined, the Studio explains how to grant access in **System Settings → Privacy & Security → Files and Folders** while keeping the drop zone and file picker available.
- **Run the quotation and footnote bibliographic-fact check** locally on the chosen file using the same upload size limits (up to 20 MiB for `.docx`, 5 MiB for `.md` or `.txt`), labels, and expiring project discrepancy acknowledgments. For footnotes and endnotes, the check conservatively matches notes to library copies (quotation receipts and quotation-check matches first, then bibliographic matching; uncertain matches are reported as uncertain rather than errors), compares author (keeping contributors, volume editors, and translators distinct), title, year, and edition against the library copy actually quoted or cited without treating book format differences (hardback, paperback, EPUB, PDF) as edition errors, distinguishes verified library metadata from recorded-but-unverified metadata on every finding, and reports outside sources as `"Not checked: not in your library"`. Footnote acknowledgments share the project's pre-submission acknowledgment store and expire automatically whenever the note text, status, or recorded library metadata changes.
- **Save draft snapshot** stores a byte-identical private copy (`0o600`) in `.library/work-records/_snapshots/` and appends a hash-chained `draft_snapshot` entry to the project work record (when recording is active).
- **Optional in-app AI proofreading pass (`Proofread with AI`):** When you have turned on the in-app AI assistant in **AI assistant settings**, accepted your separate monthly assistant budget, and enabled the project's work record, you can request an in-app proofreading pass directly in the Studio (alongside the existing bring-your-own-agent lane through the Agent CLI):
  - **Policy enforcement:** Project AI policy rules `forbid_proofreading` and `forbid_all_ai` block the pass in code and record an `agent_policy_refusal` entry in enabled work records without contacting any provider (unless you record an explicit author override with reason).
  - **Withheld quotations (no bypass):** Before sending, Reading Room takes a private **Draft snapshot** and runs the local outgoing-text check against indexed **Local only** sources. Matched restricted quotations are replaced with numbered placeholders (`[Quotation 1, kept on this computer]`) with no `"send anyway"` option, and restored cleanly inside returned proposals on your computer. Returned mechanics proposals never edit inside withheld quotations, inline direct quotations, or blockquotes.
  - **Model level, chunking, and budget:** Proofreading defaults to the **Careful** model level (with **Everyday** selectable), chunks long drafts within provider context limits without splitting or losing footnotes, and reserves and settles cost through the separate monthly **Assistant budget**. Every pass records structured **AI revision** entries carrying provider, model, level, and instruction version (`proofread-v1`).
  - **Extensible Chicago 18 style notes:** When the Course or Project uses **Chicago 18 notes-bibliography** (`chicago_18`), citation checks use the data-driven style profile and attach findings strictly as reviewable notes with official reference links—never silent rewrites. Additional citation styles can be added as data profiles without code changes.
- **Review proposals one at a time:** Inspect before/after wording for each mechanics proposal and read reviewable citation-style or substantive notes one item at a time. Use **Select text** (for macOS Speak Selection, `Option+Escape`) or local on-device **Read aloud**, record keyboard decisions (**Accept**, **Reject**, **I'll rewrite it**, or **Mark note reviewed**), hear announced progress, and resume where you left off after reloading or closing the page.
- **Reconcile final exported draft and confirm decisions:** After applying your chosen edits in your writing editor and bringing in the updated export, run local diff reconciliation against any earlier pass—in-app AI studio passes as well as bring-your-own-agent Agent CLI passes. Ambiguous matches remain provisional until you explicitly confirm your editorial decisions.

Quotation checks, draft snapshots, one-at-a-time proposal review, and final export diff reconciliation run strictly locally on this computer. Only an explicitly requested **Proofread with AI** pass sends sanitized text to your configured AI provider.

## Correct information and verify evidence

Use **Review and edit information** from a book, section, or citation. The review explains what a change affects and shows its evidence. Book publication details belong to the book review; a section's contributor belongs to that section's scope.

The guided view presents recommendations one at a time. Navigation does not accept a suggestion. Add chosen changes to the draft, then use **Save changes** to apply the selected batch. The full editor is available under **View and edit all information**.

Keep these distinctions:

- A proposed correction is unsaved.
- A saved correction can still be provisional.
- Verification records that you checked evidence for a particular value and scope.
- An automatic intake correction is assistant work, not your personal verification.

The same review is available in the terminal as `library correction` (`show`, `set`, `evidence`, `preview`, `decide`, `apply`, and others; see the [command reference](../skills/library-search/references/commands.md#review-and-correct-metadata)). It shares the draft with the interface, so you can, for example, let an agent prepare unverified draft changes (`set`, `evidence`) and then decide, verify, and save them directly in the window or outside agent mode (`decide`, `recommendation`, `unset`, `apply`, `discard`, `rebase`, and `--verified yes` are author-only when `LIBRARY_AGENT_NAME` is set). Requesting paid AI suggestions is interface-only.

Manual drafts survive navigation separately from effective library metadata. Changed source material or intervening edits require rechecking them. Undo preserves later user work. AI suggestions are optional; manual editing remains available without paid features.

## Focus a research session

A research focus boosts preferred subjects or forms. It does not exclude other books; use explicit filters when you want a restriction.

```sh
./bin/library focus list --json
./bin/library search 'memory and place' --focus general-research --exact --json
./bin/library search 'memory' --filter form=poem --exact --json
```

The initial focuses are general-purpose. Optional theology/teaching examples live in [examples/focuses](../examples/focuses):

```sh
./bin/library focus set bible-study --file examples/focuses/bible-study.json --json
```

You can edit focuses and classifications in the interface. Existing user edits are retained; missing deleted focuses are not repeatedly reinstated as defaults. The **Subjects & connections** view also browses classified books and sections. A classification is a discovery aid, not a new factual claim about a source.

## Organize Courses and Projects

Use **Courses & projects** in the interface (or `library course` and `library project`) to keep private work structures separate from source books:

- A **Course** is a term-bound class with its required citation style (`chicago_18` / Chicago 18 notes-bibliography in this release; more styles are planned), pasted **Syllabus AI statement**, four chat-activity rules, optional code-enforced tool restrictions, and reading list (`title`, `author`, `edition`, `isbn`, and `required` or `recommended`). Required and recommended readings are expectations for the Course, not evidence that the library holds or has inspected those copies.
- A **Project** is a single piece of work—either inside a Course or standing alone—referenced by a stable `project_id` in research-use events. Standalone projects choose their own citation style (`chicago_18` in this release; more styles planned), while Course projects inherit their Course's required citation style.
- **Chat-activity rules vs. tool rules:** Course and Project policies include four plain-language chat-activity rules: **Brainstorming and Q&A**, **Outlining**, **Feedback on your draft**, and **Writing text for your paper**. Course projects default to outlining and writing text not allowed (brainstorming/Q&A and feedback allowed); standalone projects default to all four allowed. Project policy can narrow a Course policy, never broaden it, and recorded author overrides (`project override-add`) work the same way as for existing tool rules. Each activity rule is honestly labeled as **Instruction the assistant follows**—distinct from code-enforced tool rules (**Enforced in code**: `forbid_all_ai`, `forbid_proofreading`, `forbid_search`, etc.), which activity rules never weaken. In **Course chats** (`/courses/<course_id>/chat`) and **Project chats** (`/projects/<project_id>/chat`), the chat header displays the effective rules and enforcement labels, supplies the current rules and Course syllabus AI statement to the assistant on every turn, applies mid-chat rule changes to the next turn, records structured declines through the `record_activity_rule_decline` tool (recorded as `agent_policy_refusal` entries in project work records live or when a course chat is linked whole, never inferred from prose), and blocks sends and regenerations in code whenever `forbid_all_ai` is active. External agent hosts continue to receive activity rules through `agent context` as instructions only.

```sh
./bin/library course create --term 'Spring 2027' --title 'Ethics Seminar' --citation-style chicago_18 --syllabus-ai-statement 'Disclose proofreading. No AI outlining or drafting.' --outlining disallow --writing-paper-text disallow --json
./bin/library course update COURSE_ID --draft-feedback allow --json
./bin/library course reading-add COURSE_ID --title 'Moral Foundations' --author 'A. Scholar' --edition '2nd ed.' --isbn '978-0-00-000500-1' --requirement required --json
./bin/library project create --title 'Midterm Essay' --course COURSE_ID --draft-feedback disallow --json
./bin/library project create --title 'Community Workshop' --citation-style chicago_18 --json
./bin/library project ai-policy PROJECT_ID --json
./bin/library project override-add PROJECT_ID --rule outlining --reason 'Instructor approved outline feedback for capstone proposal.' --json
./bin/library project rename PROJECT_ID --title 'Final Ethics Essay' --json
./bin/library project archive PROJECT_ID --json
```

All Course and Project records stay in your library's private `.library` state and are included in backups. Archiving hides an item from active lists without deleting its projects or research history.

## Keep a Project work record

A **Project work record** is a private, append-only, tamper-evident log stored under `.library/work-records/`. It attributes every entry to its actor (the author or a named agent), puts a process summary of the author's own work before AI assistance in exports, and is never deleted automatically. See the [Work-record guide](work-record-guide.md) for a plain-language student and instructor walkthrough and the [synthetic sample Record packet](../examples/work-record-sample-packet/index.html).

- **Course projects** enable the Project work record by default.
- **Standalone Projects** ask `"Keep a work record for this project?"` when created (off by default) and can enable or pause recording at any time. Projects with recording off record no library activity.
- **Explicit “Mark as read” (unit or passage scope only):** Opening a page, reading in context, or starting read-aloud never records reading automatically. Select an active Project with recording enabled on a reading unit or passage page—or run `library work-record mark-read`—to mark that specific reading unit or passage as read with its exact source locator (never marking a whole book from one section or passage).
- **Selections, verifications, and notes in a Project context:** When you create a source selection, verify a quotation or citation locator, save verified citation/bibliography details, or record a research note linked to an enabled Project, the library appends a library-recorded entry under **Author's work** attributed to the author.
- **Work notes (off-app work & agent-dictated notes):** Record reading, drafting, research, and discussion notes (`reading`, `drafting`, `research`, `discussion`) with a date, concise text, and an optional source/surface (such as `Bookshare Web Reader`, `Logos`, or `Google Docs`). Notes recorded in the browser UI or directly by the author CLI are attested by the author and appear under **Author's work**. Notes dictated through an Agent CLI session (`--agent-name` or `LIBRARY_AGENT_NAME`) are attributed as **recorded by agent, pending author confirmation** under **AI assistance** until Seth explicitly confirms, edits (appending a revision entry without altering earlier versions), or dismisses them in the UI or author CLI.
- **Evidence attachments:** Archive supporting `.md`, `.txt`, `.json`, `.html`, or `.pdf` files byte-identically into private `.library/work-records/_attachments/` storage (`0o600`, no symlinks) with a source label, date, byte size, integrity check, and kind: `process_evidence` (listed under **Author's work**) or `external_chat` (listed under **AI assistance**). Markdown and plain-text attachments are escaped and rendered inline in exports (honoring any visible export redactions on `content`), while JSON, HTML, and PDF files are listed with a verified file reference. Unlinking appends an `evidence_unlinked` entry while keeping archived bytes intact.
- A **Manual AI entry** records AI use on a platform that left no importable trace (date, tool, and description). It is explicitly labelled as attested by the author, not verified by the library.
- **Linked agent conversations** import whole Antigravity full transcripts (`transcript_full.jsonl`; compact `transcript.jsonl` logs carrying `truncated_fields` are rejected so conversations are never silently excerpted) or Codex session logs (`*.jsonl`) byte-for-byte into private `.library/work-records/_conversations/` storage with source path, integrity verification, byte size, and UTC import time. One archived conversation can link to several projects; unlinking appends an unlink entry without deleting the archived copy. Exports include every currently linked conversation in full with author prompts visually and structurally distinguished from assistant responses and harness-injected context.
- **Visible export redactions** append a `redaction` entry referencing an exact character span on an existing entry (`summary` or `details.<key>`), linked conversation turn (`text`, `thinking`, or `tool_call.<index>.args`), or inline `.md`/`.txt` evidence attachment (`content`), with an optional reason and export scope (`all` or a named export label such as `instructor-share`). Original bytes stay intact in the record and archived files, `verify` still passes, and exports replace only the redacted span with a visible screen-reader-readable marker (such as `[Redacted by Author: reason]`). Removing a redaction appends a `redaction_removed` entry without altering earlier entries.
- **Record stamps (work record references, offline and paste-ready):** From the Project page or `library work-record stamp PROJECT_ID` (legacy alias: `fingerprint`), produce a single-line, ASCII-only **Record stamp** (labeled **work record reference** in the app) containing a fixed format prefix (`RRFP1`), an opaque record label, the current sequence number, a verification code, and the UTC time—with no project title, course name, book text, or other personal data. Producing a Record stamp appends a `record_fingerprint_shared` entry (with your optional note, which is omitted from the stamp itself and included in work-record exports unless redacted) *after* the entry it stamps so the stamp remains valid; agents may request a Record stamp through the Agent CLI (`--agent-name` / `LIBRARY_AGENT_NAME`), which attributes the entry to the agent while never claiming delivery (you still copy and paste it yourself). Paste the work record reference into your paper's AI disclosure or email to supply an independent clock, and verify later with `library work-record verify PROJECT_ID --against "..."` or the Project page field to confirm full current work-record integrity, exact match at the stamped sequence, and how many entries currently follow it. A valid Record packet shows that its unredacted entries and included files match their recorded integrity checks—and, when matched against a previously shared Record stamp (work record reference), that the stamped entries existed in that state by the time the stamp was shared and still start this record. It does not prove that no AI was used outside the record, where ideas originated, that the record is complete, that entries added after a shared Record stamp were never replaced, or (without an externally timestamped Record stamp) when the record was created or that the entire record was not rebuilt from scratch.
- **Local diff proofreading passes and reconciliation (`record-proofread`, `reconcile-proofread`, `confirm-proofread`):** Checks Project AI policy first (`forbid_proofreading` or `forbid_all_ai` refuses with `policy_refused` unless the author recorded an explicit override with reason — an agent run cannot record an override on the author’s behalf). Archives a dated, byte-identical **Draft snapshot** (`0o600` in private `.library/work-records/_snapshots/`) of the exported `.docx`, `.md`, or `.txt` draft, then records structured **AI revision** entries with mechanics edits (`spelling`, `grammar`, `punctuation`, or `turabian`) kept strictly separate from substantive `comments`. Comparing an updated draft via `reconcile-proofread` classifies proposed edits conservatively as `adopted`, `rejected`, `rewritten`, or `ambiguous` (leaving ambiguous overlaps or duplicate matches provisional until the author records an **Editorial decision** via `confirm-proofread` or the Project page). These Agent CLI and Project-page diff commands perform no external LLM, cloud, or MCP calls from Reading Room; for optional in-app AI proofreading using the same snapshot, revision, and reconciliation records, see [Check & Proofread Studio](#check--proofread-studio).
- **Ready-to-submit check (`ready-to-submit-check`, legacy alias `pre-submission-check`):** Runs from the Project page or `library work-record ready-to-submit-check --project PROJECT_ID --draft /path/to/draft.docx --json` across `.docx`, `.md`, and `.txt` exports. Produces a severity-ordered, listenable report covering body and footnote quotation/citation-locator issues, footnote/endnote bibliographic-fact findings (comparing author, title, year, and edition against the quoted or matched library copy while keeping contributor roles distinct, never treating book format differences as edition errors, distinguishing verified from recorded-but-unverified metadata, reporting uncertain matches as uncertain, and reporting outside sources as `"Not checked: not in your library"`), reconciled proofreading pass outcomes (`adopted`/`rejected`/`rewritten`/`ambiguous`), unconfirmed agent-dictated **Work notes**, record-completeness reminders (whether agent chats or external **Evidence attachments** are linked when Agent CLI or proofreading activity occurred), and an editable 2–4 sentence **AI disclosure** draft grounded in actual recorded activity and Course AI policy (echoing any explicit Course AI-use level wording verbatim without inferring a taxonomy or score). **Ready** is a soft gate (`ready` when no unacknowledged blocking findings or pending Work notes remain) and never blocks exporting or submitting. Assistive technology (read-aloud, on-device text recognition, screen readers, magnification, and speech-to-text of your own words) is never counted as generative AI; an optional neutral assistive-technology sentence is off by default and remembered per Project only when you enable it. Running the check appends an attributed `pre_submission_check` entry to enabled Project work records and fails closed on archived projects or tampered records.
- **Offline submission seals & self-contained Record packets (`seal-submission`, `export-packet`, `verify-packet`):** Marking a project submitted from the Project page or `library work-record seal-submission PROJECT_ID --file /path/to/final.docx --disclosure '...' --json` (or `--no-file` when submitting without an attached `.docx`/`.pdf` file) archives a byte-identical `0o600` copy under private `.library/work-records/_submissions/`, appends a `submission_seal` entry (recording the pre-seal state, submitted file integrity metadata when attached, and your finalized disclosure text), and immediately produces a post-seal **Record stamp** (work record reference, `RRFP1 ...`) ready to paste into a separately timestamped submission comment or email (do not edit a sealed paper after sealing; to include a work record reference inside the paper itself, create a pre-seal Record stamp first). `work-record verify` checks both the work record and every archived submitted file. `library work-record export-packet PROJECT_ID --output record-packet.zip --json` (legacy alias `export-bundle`; also supports `--output-dir DIR`) exports a self-contained offline **Record packet** containing script-free, external-URL-free `index.html` + `index.md` ordered strictly with the 1-page **Hybrid Process Summary** first (author's work, compact recorded AI tallies, finalized disclosure statement) followed by the **Full Evidence Appendix**, a plain-language **How to check** page (`how-to-check.html`) explaining the work record reference, unredacted attachments, archived submitted copy, and a data-only `manifest.json`. Verify any exported Record packet folder or `.zip` archive with `library work-record verify-packet PATH` (legacy alias `verify-bundle`, optionally `--against 'RRFP1 ...'`), or share [`examples/work-record-verifier.html`](../examples/work-record-verifier.html) so a recipient can verify an unzipped Record packet folder directly via `file://` in a browser without installing anything; see [Record packet format](work-record-bundle-format.md) for the exact canonical JSON, number, seal, and stamp rules. Both `seal-submission` and `export-packet` / `export-bundle` are strictly author-only.
- **Guided "Finish and submit" checklist (`/projects/PROJECT_ID/finish`):** Opens from any Project page and saves progress locally per project under private `.library/finish-submit/` so you can leave and resume anytime. Each of the five headed steps displays a plain-text status (`done`, `needs attention`, or `skipped`) and walks through the `stamp → paste → export → seal` order:
  1. **Ready-to-submit check:** summarizes quotation and citation results, AI proofreading suggestions still undecided, unconfirmed agent-dictated Work notes (with inline Confirm/Dismiss controls), and project chats, and lets you check an exported `.docx`, `.md`, or `.txt` draft directly.
  2. **AI disclosure:** fills a deterministic local template from recorded project facts (**no AI call**), opening with your own work first, then recorded AI assistance (activities used, assistant chat count, providers/models/levels, and proofreading suggestions accepted, rewritten, or rejected), and explicitly stating the limits of what the record covers. Includes **Select disclosure text** (for Speak Selection or manual copy) and on-device **Read disclosure aloud**, and saves your edited wording as the final disclosure (`ai_disclosure_finalized` when the work record is on).
  3. **Protect your record's timing (optional):** creates a pre-seal **Record stamp** with a one-sentence explanation that it protects timing if questioned and instructors need do nothing, offers **Copy line for your disclosure** (`Work record reference: RRFP1 ...`) and an offline **Email it to yourself** `mailto:` handoff (zero network calls from Reading Room).
  4. **Seal the file you're turning in:** selects the exact exported `.docx` or `.pdf` file, reminds you `"Upload this exact file. If you change it, seal it again."`, and flags when resealing is recommended after later edits.
  5. **Save the Record packet:** exports your `.zip` Record packet (including the readable report and plain-language `how-to-check.html` page) and provides a separate download link for the standalone no-install checker (`work-record-verifier.html`) so the packet itself remains script-free.
- **Retention and explicit deletion:** Project work records are never deleted automatically, and index rebuilds, storage compaction, backups, pausing, and archiving never prune them. You can set an optional `retain_until` date (`YYYY-MM-DD`) on a Course (inherited by its projects) or on an individual Project to track the end of a term and appeal window. Deleting a work record always requires explicit confirmation (typing the project ID in the UI dialog or passing `--confirm-delete PROJECT_ID` in the CLI); for Course projects inside a configured retention window—or when no retention end date is set yet—confirmation names the specific academic-record risk and requires explicit acknowledgment. Deleting a project's work record removes only that project's chain files while keeping the Project itself and any shared archived conversations intact.
- Pausing a Project work record stops new recording while keeping all existing entries and archived conversations intact, verifiable, and exportable.

```sh
./bin/library course update COURSE_ID --retain-until 2027-06-30 --json
./bin/library work-record show PROJECT_ID --json
./bin/library work-record enable PROJECT_ID --json
./bin/library work-record mark-read PROJECT_ID --unit UNIT_ID --note 'Read closely for seminar.' --json
./bin/library work-record mark-read PROJECT_ID --passage PASSAGE_ID --json
./bin/library work-record verify-quotation PROJECT_ID --selection SELECTION_ID --evidence 'Checked against printed page 42.' --json
./bin/library work-record add-note PROJECT_ID --category reading --date 2026-12-01 --source 'Bookshare Web Reader' --text 'Compared sections 1 and 2.' --json
./bin/library work-record confirm-note PROJECT_ID --note-id NOTE_ID --json
./bin/library work-record edit-note PROJECT_ID --note-id NOTE_ID --text 'Revised note after re-reading section 2.' --note 'Clarified scope' --json
./bin/library work-record dismiss-note PROJECT_ID --note-id NOTE_ID --reason 'Duplicate dictation' --json
./bin/library work-record attach-evidence PROJECT_ID --file /path/to/outline.md --kind process_evidence --source 'Google Docs outline' --date 2026-12-01 --json
./bin/library work-record list-evidence PROJECT_ID --json
./bin/library work-record unlink-evidence PROJECT_ID --attachment ATTACHMENT_ID --reason 'Superseded draft' --json
./bin/library work-record add-manual PROJECT_ID --date 2026-12-01 --tool 'Web assistant' --description 'Checked outline flow.' --json
./bin/library work-record import-conversation --file /path/to/transcript_full.jsonl --project PROJECT_ID --json
./bin/library work-record link-conversation --conversation CONVERSATION_ID --project PROJECT_ID --project OTHER_PROJECT_ID --json
./bin/library work-record unlink-conversation --conversation CONVERSATION_ID --project PROJECT_ID --reason 'Moved to other essay' --json
./bin/library work-record list-conversations PROJECT_ID --json
./bin/library work-record redact PROJECT_ID --entry ENTRY_ID --field details.description --start 0 --end 14 --reason 'Personal detail' --export-scope all --json
./bin/library work-record redact PROJECT_ID --conversation CONVERSATION_ID --turn 1 --field text --start 20 --end 32 --reason 'Private callback' --export-scope instructor-share --json
./bin/library work-record redact PROJECT_ID --attachment ATTACHMENT_ID --field content --start 0 --end 18 --reason 'Private address' --export-scope instructor-share --json
./bin/library work-record unredact PROJECT_ID --redaction REDACTION_ID --reason 'Safe to share' --json
./bin/library work-record stamp PROJECT_ID --note 'Paper 1 AI disclosure' --json
./bin/library work-record snapshot-draft PROJECT_ID --draft /path/to/draft.docx --json
./bin/library work-record record-proofread PROJECT_ID --agent-name codex --draft /path/to/draft.docx --edits '{"edits":[{"edit_id":"edit_001","category":"spelling","before":"teh","after":"the"}],"comments":[]}' --json
./bin/library work-record reconcile-proofread PROJECT_ID --draft /path/to/revised.docx --json
./bin/library work-record confirm-proofread PROJECT_ID --pass PASS_ID --decisions '{"edit_001":"adopted"}' --json
./bin/library work-record ready-to-submit-check --project PROJECT_ID --draft /path/to/final.docx --json
./bin/library work-record verify PROJECT_ID --json
./bin/library work-record verify PROJECT_ID --against 'RRFP1 rec=0123456789abcdef seq=1 sha256=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa utc=2026-12-06T03:00:00Z' --json
./bin/library work-record export PROJECT_ID --format html --export-scope instructor-share --output work-record.html --json
./bin/library work-record export PROJECT_ID --format markdown --output work-record.md --json
./bin/library work-record seal-submission PROJECT_ID --file /path/to/final.docx --disclosure 'Final AI disclosure statement.' --json
./bin/library work-record export-packet PROJECT_ID --export-scope instructor-share --output record-packet.zip --json
./bin/library work-record verify-packet record-packet.zip --against 'RRFP1 rec=0123456789abcdef seq=1 sha256=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa utc=2026-12-06T03:00:00Z' --json
./bin/library work-record sample-packet --output-dir /tmp/work-record-sample --tampered-dir /tmp/work-record-sample-tampered
./bin/library work-record delete PROJECT_ID --confirm-delete PROJECT_ID --acknowledge-retention-risk --json
```

You can also pass `--project PROJECT_ID` on `create-selection`, `annotate`, `correction apply`, `usage record`, and verified `cite` / `cite-unit` / `cite-selection` commands to record those author actions when the project's work record is enabled. You can manage the same controls—selecting an active project while reading or citing, adding/confirming/editing/dismissing Work notes, archiving or unlinking evidence attachments, toggling recording, importing and linking or unlinking agent conversations, adding Manual AI entries, recording or removing visible export redactions, producing, copying, and verifying Record stamps (work record references), running Ready-to-submit checks, verifying the work record, exporting Record packets or HTML/Markdown timelines (with an optional export scope), and explicitly deleting a work record with a confirmation dialog—in the browser interface under **Courses & projects**. All legacy CLI names (`fingerprint`, `pre-submission-check`, `acknowledge-pre-submission`, `unacknowledge-pre-submission`, `export-bundle`, `verify-bundle`) remain supported alongside the plain-language names. Work records, archived transcripts, and archived attachments remain in private `.library` state, survive rebuilds and storage compaction, and are included when you back up your books directory and `.library`.

## Use the Agent CLI across hosts

Local agents—including **Antigravity (Gemini)**, **Codex**, and **Claude Code**—work with the library through the zero-dependency **Agent CLI** (`./bin/library` or `skills/library-search/scripts/library`). There is no local or remote MCP server in this release.

1. Start every project-backed agent session by exporting `LIBRARY_PROJECT` and `LIBRARY_AGENT_NAME` (for example `antigravity`, `codex`, or `claude-code`) and running a stateless, read-only context snapshot (creates no work-record directory or entries and does not persist session state across processes; includes code-enforced tool rules under `ai_policy` and a clearly labeled `instructions` section carrying the effective chat-activity rules, citation style, and syllabus AI statement as instructions only for the host):

   ```sh
   export LIBRARY_PROJECT=PROJECT_ID
   export LIBRARY_AGENT_NAME=antigravity   # or codex, or claude-code
   ./bin/library agent context --project "$LIBRARY_PROJECT" --agent-name "$LIBRARY_AGENT_NAME" --json
   ```

2. Keep `LIBRARY_PROJECT` and `LIBRARY_AGENT_NAME` exported—or pass `--project` and `--agent-name`—on `search`, `read`, `contents`, `read-unit`, `cite`, `cite-unit`, `cite-selection`, `create-selection`, `selection`, `annotate` (`--origin codex --status provisional`), `usage record`, `usage list`, and agent-dictated `work-record add-note`. Of those, `search`, `read`, `contents`, `read-unit`, `cite*`, `create-selection`, `selection`, `annotate`, `usage record`, and `work-record add-note` automatically log attributed `ai_assistance` entries (where agent-dictated `add-note` entries stay `pending_confirmation` until Seth confirms or edits them) plus checkpoint `agent_policy_refusal` entries when the project's work record is enabled; exporting both variables also binds `status`, `books`, `browse`, `book`, `project show`, `work-record show`, `work-record list-conversations`, `work-record list-evidence`, `usage list`, `hybrid status`, `local-embed candidates|status|estimate`, read-only aggregate `eval status|baseline|report`, `correction show|preview|set|evidence`, and author-only governance guards (policy-checked and excerpt-bounded without appending allowed timeline entries).
3. Agent-mode search defaults to wholly local exact-text retrieval (`--exact`) with zero paid requests unless `--semantic`, `--engine openai`, or `--local-candidate` is explicitly requested, authorized, and permitted by Project AI policy.
4. Sources marked **Local only** (and projects with narrowing `--ai-restrictions` caps) are capped to `max_excerpt_chars` / `max_excerpt_blocks` (default 600 characters / 3 blocks, configurable by the author via `./bin/library agent policy configure`) and refuse continuation offsets/cursors or oversized selections with exit code `1` and `code: "policy_refused"`. Top-level `bounded: true` / `bound_reason` markers appear on `search`, `read`, `read-unit`, `contents`, `cite*`, `create-selection`, `selection`, `usage record`, `work-record show`, `correction show`, and `correction preview` (and on the refreshed `review` returned by `correction set|evidence`); `status`, `books`/`browse`/`book`, `usage list` (per-item), and `project show` (nested `usage_entries`/`work_record`) scrub or bound nested fields without adding a top-level `bounded` key.
5. Governance, author-attestation, and paid-authorization commands (`agent policy configure`, all `course`/`project` mutations including `--retain-until`/`--clear-retain-until`, author-only `work-record` mutations and `export` including `confirm-note`, `edit-note`, `dismiss-note`, `attach-evidence`, `unlink-evidence`, `redact`, `unredact`, `acknowledge-ready-to-submit` / `acknowledge-pre-submission`, `unacknowledge-ready-to-submit` / `unacknowledge-pre-submission`, `seal-submission`, `export-packet` / `export-bundle`, and `delete` — while allowing `work-record show|list-conversations|list-evidence|verify|verify-packet|verify-bundle`, agent-dictated `work-record add-note` which records `pending_confirmation`, and agent-requested `work-record stamp` / `fingerprint` recorded with `delivery_claimed: false` while the author pastes it manually — `ai-permission set`, `budget configure`, `semantic|review enable|disable`, `local-embed download|build`, `hybrid enable|disable`, `intake` mutations, `sync` without `--exact`, `focus set`, `taxonomy set`, `usage import`, `usage migrate-*`, `eval extract|list|show|add|judge|review|run`, `eval baseline --import|--from-file`, non-provisional `annotate`, and `correction unset|decide|recommendation|apply|discard|rebase` or `--verified yes`) are author-only and fail closed with `code: "policy_refused"` when `LIBRARY_AGENT_NAME` (or `--agent-name`) is set. Inspect effective project rules with `./bin/library project ai-policy PROJECT_ID --json`, and verify multi-host attribution with `./bin/library work-record verify PROJECT_ID --json`.

See [Agent CLI and skills](codex.md) for host-specific skill setup and rules.

## Record research use deliberately

Reading or highlighting a passage does not record that you taught, quoted, or published it. Use the app's record-use action when meaningful use occurs. The states `inspected`, `offered`, `recommended`, `selected`, and `used` have different meanings.

Associate new research-use events with a stable **Project** identity rather than a free-text label. Existing historical events with legacy free-text labels remain readable in history and CLI output.

A CLI example for an inspected work linked to a Project:

```sh
./bin/library usage record --project PROJECT_ID --event '{"kind":"inspected","work_id":"WORK_ID","evidence":"Checked chapter 2 for the workshop"}' --json
./bin/library usage list --project PROJECT_ID --json
```

To map existing free-text project labels into **Projects** (or mark them explicitly unassigned) without losing original labels, use the reviewable migration workflow:

```sh
./bin/library usage migrate-status --json
./bin/library usage migrate-propose --json
./bin/library usage migrate-validate --plan PLAN_PATH --json
./bin/library usage migrate-apply --plan PLAN_PATH --confirm --json
./bin/library usage migrate-rollback --json
```

`migrate-propose` is a dry run: it writes a private JSON plan and Markdown review summary inside `.library/usage-migrations/` without changing `usage.jsonl` or `projects.json`. Edit the plan as needed, validate it, and pass `--confirm` to `migrate-apply` only when you are ready. Applying automatically saves a verified pre-migration backup snapshot, preserves original legacy labels alongside the new `project_id` or explicit `unassigned` status, records the confirmation receipt in private state, and is idempotent if repeated with the same confirmed plan. Migration commands are author-only and are refused in Agent CLI sessions.

Keep this history separate from book content and metadata. It is private research information, included in your library backup and excluded from public bug reports.

## Evaluate retrieval privately

You can maintain a private golden query set inside your library's `.library/evaluation/` directory to compare search engines consistently without exposing private queries or triggering unexpected paid API calls:

```sh
./bin/library eval status --json
./bin/library eval extract --limit 100 --json
./bin/library eval review
./bin/library eval baseline --import --json
./bin/library eval run --engine exact --json
./bin/library eval report
```

`eval extract` gathers candidate questions from private query-cache metadata (and optional `--include-pilot` or local `--source` files) and pools local candidate passages without making paid provider requests. You can spot-check and approve relevance judgments either in the terminal (`library eval review`) or in the Reading Room interface at **Library status → Open retrieval evaluation** (`/evaluation`). Both share the same private golden-set file.

`eval baseline --import` imports aggregate metrics from an existing frozen pilot (`pilot/evaluation.json`) strictly read-only without modifying pilot files or rerunning pilot models. `eval run` reports top-k hit rates, Recall@k, nDCG@k, MRR, per-query-type breakdowns, deterministic bootstrap confidence intervals, paired rank deltas, and total plus local reranking latency (p50/p95), defaulting to cached-only mode so OpenAI evaluations make zero new paid requests unless `--allow-paid` is passed explicitly.

### Feature-flagged hybrid rank fusion and local reranking

Exact + semantic Reciprocal Rank Fusion (RRF) and on-device local reranking are **off by default** until evaluation comparisons settle the library default. You can opt in per search, compare engines in the evaluation harness, or toggle the local feature flag without changing paid permissions:

```sh
./bin/library hybrid status --json
./bin/library search 'memory and place' --hybrid --rerank --reranker lexical --json
./bin/library eval run --engine semantic --engine hybrid --engine hybrid_rerank --reranker lexical
```

Rank fusion combines exact and semantic ranks without raw score calibration assumptions and preserves honest match labels: direct matches stay distinct from possible connections even if a semantic-only candidate is reranked to #1. `--exact` remains wholly local and skips semantic retrieval. The built-in `lexical` reranker runs offline with no extra packages; optional on-device neural cross-encoders (`fastembed` via `.[rerank]` on Python <3.15, or `cross-encoder` via `.[rerank-cross-encoder]`) can be installed separately and default to locally cached model files (`local_files_only=True`) without initiating silent network downloads.

### On-device local embedding candidates and three-configuration comparison

You can test modern, pinned open embedding models completely on-device without modifying your existing OpenAI embedding cache, active semantic engine, or spending limits. Candidate metadata (model ID, pinned Hugging Face commit revision, licence, dimensions, max sequence length, and estimated memory) is stored in a machine-readable registry and never downloads weights silently:

```sh
./bin/library local-embed candidates --json
./bin/library local-embed estimate qwen3-embedding-0.6b --json
./bin/library local-embed download qwen3-embedding-0.6b --confirm-download --json
./bin/library local-embed build qwen3-embedding-0.6b --json
./bin/library storage report --json
./bin/library eval run --plan-comparison --local-candidate qwen3-embedding-0.6b --reranker lexical
```

`local-embed download` requires explicit `--confirm-download` confirmation, pins strictly to the recorded commit hash with `trust_remote_code=False`, and checks free disk space before contacting Hugging Face Hub. `local-embed build` checks free disk space before writing anything, runs strictly offline (`local_files_only=True`), writes incremental per-work shards under `.library/semantic/local-candidates/<candidate_id>/` (leaving `.library/semantic/cache/`, `.library/semantic/current.json`, `.library/costs.jsonl`, and `.library/pilot/` untouched), and records indexing time, index size, and peak memory. Optional neural model dependencies install separately with `pip install -e ".[local-embeddings]"` (Python <3.15).

`eval run --plan-comparison` compares all three planned configurations—**OpenAI-only** (`semantic`), **OpenAI + fusion + rerank** (`hybrid_rerank`), and **Local + fusion + rerank** (`local_hybrid_rerank:<candidate_id>`)—with per-query-type breakdowns, bootstrap 95% confidence intervals, latency p50/p95, paired rank deltas, and build/query resource metrics, defaulting to cached-only mode so zero new paid requests occur. Repository checks validate this workflow on synthetic corpora only; real-library measurements run privately on your own machine after review. OpenAI `text-embedding-3-large` remains the supported full-library semantic default until a later decision updates it.

### Local semantic search for local-only sources

Sources whose [AI processing permission](ai-and-privacy.md#per-source-ai-processing-permission) is **Local only** are never sent to an external provider. You can still give those restricted sources meaning-based search on-device using a downloaded local embedding candidate:

```sh
./bin/library local-embed estimate qwen3-embedding-0.6b --local-only --json
./bin/library local-embed build qwen3-embedding-0.6b --local-only --json
./bin/library local-embed restricted --json
./bin/library local-embed restricted --disable --json
```

`local-embed build <candidate_id> --local-only` embeds strictly the library's `local-only` works on-device (making zero external provider or network calls and leaving the paid OpenAI cache and spending ledger untouched) and enables that local candidate for restricted sources. When searching a mixed library with OpenAI covering `external-allowed` works and the local candidate covering `local-only` works, both ordinary combined search and `--hybrid` / `--rerank` merge results across engines purely by ordinal rank (Reciprocal Rank Fusion — never calibrating raw cosine distances across models). Semantic-only leads from either engine remain labeled as **Possible connections**, each hit records its `semantic_engine` (`openai` or `local:<candidate_id>`), and coverage reports in `library status`, `library search`, `library book`, and the web interface show per source which engine covers it (`openai`, `local:<candidate_id>`, `exact_only`, `pending`, or `restricted_uncovered`).

This workflow is independent of which engine is the library default: if a local candidate is configured as the primary semantic engine (`library semantic enable --engine local:<candidate_id>`), all works—including `local-only` sources—are covered by that single on-device index without duplicate indexing or external provider calls. `--exact` remains wholly exact-text and skips both provider and local semantic retrieval.

## Private chat with the in-app assistant

Open **Chat** (`/chat`) in the main navigation for private conversations with your configured AI assistant outside any course or project. Setup happens first on **AI assistant settings** (`/settings/ai`), where you store an API key, explicitly enable the assistant, and accept the separate monthly assistant budget.

- **Real scope:** Private chat supports local library research tools (`search_library`, `read_passage`, `get_book_contents`, `lookup_scripture_passage`), suggested selections (`suggest_selection`), and Chicago 18 citation drafting (`draft_citation`) in pointer-only mode: **Local only** sources return **Passage pointers** with zero wording, exact search is the default (semantic search obeys ADR 0007 authorization and bills the semantic budget), results keep **Direct match** vs. **Possible connection** and **inferred Scripture reference** labels, the configured **tool-step cap** pauses with an explicit choice to continue, answer now, or stop, suggested selections appear as keyboard-operable, announced confirmation cards where you can preview the exact passage locally (even for **Local only** sources) and confirm or dismiss with one action (creating the Selection as yours with provenance `"suggested by the assistant, accepted by the author"`), citation drafts use the Chicago 18 drafter with verification warnings and never include personal Bookshare reader links, each cited source and citation draft offers **Send to Zotero** (with CSL-JSON download fallback when Zotero is not running), and passage links open the reader or Bookshare Web Reader and restore your chat scroll position and focus when you return. Unlinked private chats belong to no project work record and stay deletable after explicit confirmation; you can link a private chat whole to an existing project or use **Start a project from this chat** (once linked, it becomes non-deletable individually). For course-scoped chats governed by a course's AI policy and retention window, open **Course chats** from any course page (`/courses/<course_id>/chat`). For project-scoped chats recorded live in a project work record (adding project Selections and confirmed Work notes context, effective chat-activity rules, syllabus AI statement instructions, structured declines, and policy-enforced library tools), open **Project chats** from any project page (`/projects/<project_id>/chat`).
- **Durable private storage:** Private chats are stored locally in `.library/assistant-chats.sqlite3` (mode `0o600`), survive exact/semantic rebuilds and storage compaction, and are excluded from Git and public source packages. Every turn records the provider, model, level (`Everyday`, `Careful`, or configured custom model), the Reading Room's [versioned base instructions](assistant-instructions.md) (`reading-room-base-v3`; earlier turns preserve `reading-room-base-v2` and `reading-room-base-v1`), and wording-free research tool steps, **Passage pointers**, suggested selection records, and Chicago 18 citation drafts.
- **Outgoing-text check before sending:** Every message passes the local outgoing-text check against indexed **Local only** sources before any budget reservation or provider request. When a quotation matches a **Local only** source, Reading Room pauses sending and asks you to **Withhold matched quotations** (replacing them with `[Quotation N, kept on this computer]`, never sending restricted wording on this turn or follow-up turns) or **Remove matched text**—there is no "send anyway" bypass.
- **Separate budget, per-chat level, and Stop:** Sending reserves conservatively against the separate assistant monthly budget and settles honestly to actual usage (or retains conservative holds on timeouts or mid-flight stops). You can switch levels per chat (`Everyday` vs. `Careful`, with the Careful relative cost note displayed), pause cleanly at the monthly limit with an explicit recorded limit increase, and press **Stop** to cancel an active reply. Unavailable or retired models are reported plainly and never silently retried on another model.
- **Accessibility, magnification, and listening:**
  - **Layout and replies:** Opens in a calm **full-page** single-column layout by default (with an optional **side-by-side** layout toggle) and delivers replies **all at once** by default (with an opt-in **Stream as it arrives** setting). A steady progress bar shows request status without jittery animations.
  - **Dictation-friendly message box:** Uses a native `<textarea>` where `Return` inserts a new line and **Send** (or `Command+Return` / `Ctrl+Return`) sends.
  - **Turn headings, Select reply, and Read aloud:** Each turn is a headed section (for example, `"You, 3:14 PM"` or `"Assistant, Everyday, 3:15 PM"`) with fully selectable text. Every reply provides **Select reply** (selects the complete reply text so macOS **Speak Selection**, `Option+Escape`, reads it cleanly) and **Read aloud** (reuses the Reading Room's on-device voice playback).
  - **Live announcements and non-VoiceOver shortcuts:** Status updates and a single `"Assistant replied."` announcement per completed reply go through a permanently mounted `role="status"` live region (never fragment-by-fragment). Keyboard shortcuts avoid macOS VoiceOver (`Control+Option`) and Speak Selection (`Option+Escape`): `Option+Shift+L` jumps to the latest reply, `Option+Shift+Up`/`K` and `Option+Shift+Down`/`J` move between turns, `Option+Shift+M` focuses the message box, and `Option+Shift+X` (or `Escape` while generating) stops. Automated accessibility checks supplement, rather than replace, manual Zoom, Speak Selection, and VoiceOver checks.

## Project chats recorded live

Open **Project chats** (`/projects/<project_id>/chat`) from any project page to converse with your configured AI assistant inside that project:

- **Live work-record persistence, project context, and policy-enforced library tools:** When the project's work record is enabled, each author prompt is appended to the work record at send (before contacting the provider), each library tool call (`agent_search`, `agent_read`, `agent_citation`, `selection_suggested`) or code-enforced policy refusal (`agent_policy_refusal`) is appended as it runs, author confirmation or dismissal of suggested selections records `selection_created` (as the author with provenance `"suggested by the assistant, accepted by the author"`) or `selection_suggestion_dismissed`, and each assistant reply is appended at completion with wording-free tool summaries and supplied **Passage pointers**. Project chats also allow the assistant to inspect the project's saved Selections (`list_project_selections`, pointer-only with zero wording for **Local only** sources or `require_local_only`) and author-confirmed Work notes (`list_project_work_notes`, confirmed notes only—never pending agent-dictated or dismissed notes—checked locally through the outgoing-text check before sending). Project and Course AI policy tool rules (`forbid_search`, `forbid_semantic_search`, `forbid_reading`, `forbid_contents`, `forbid_citation_drafting`, `forbid_all_ai`) are hard-enforced before tool execution. If a request is stopped early, fails with a provider error, or is interrupted before a reply arrives, the work record records that honestly (prompt sent, no reply or partial reply, and the reason) while keeping the hash chain intact even if the app quits mid-chat.
- **Edit and resend, Regenerate, and branches:** Turns are never edited or deleted in place. **Edit and resend** creates a new prompt turn referencing the earlier prompt; **Regenerate** keeps every earlier response and appends a new response referencing the earlier one. The chat view displays the latest branch by default (with **Previous** / **Next** branch controls and **Return to latest path**), while the work record and detailed exports preserve every branch whole. Opening a passage link from any branch restores your branch selection, scroll position, and focus when you return to the chat.
- **No off-the-record toggle and deletion safety:** There is no off-the-record mode inside a project—use **Private chat** (`/chat`) for unrecorded conversations. Project chats cannot be deleted individually while the project's work record is on (or when a chat contains recorded work-record turns); removal happens only through explicit work-record deletion on the project page. In a project whose work record is off, project chats stay with the project, state plainly that they are unrecorded, and remain deletable after confirmation.
- **Exports, Record packets, and visible redaction:** HTML and Markdown work-record exports and Record packets include project chats whole (latest path in the summary view and all branches in the detailed appendix), along with wording-free library research tool steps, supplied **Passage pointers**, suggested selection provenance and dismissals, any recorded `agent_policy_refusal` activity-rule declines linked to their turns, and any linked-after-the-fact course or private chats (`assistant_chat_linked` with preserved original turn timestamps), using the [project base instruction version](assistant-instructions.md) (`reading-room-project-v4`; earlier chats preserve `reading-room-project-v3`, `reading-room-project-v2`, and `reading-room-project-v1`). Existing visible export redaction (`./bin/library work-record redact`) works on recorded chat turns, link entries, tool activity, suggested selection dismissals, and policy refusal entries and withholds redacted entries cleanly as hash-only gaps in Record packets. Automated checks supplement, rather than replace, manual VoiceOver, Zoom, and Speak Selection verification.

## Course chats and linking

Open **Course chats** (`/courses/<course_id>/chat`) from any course page—or browse them directly in the **Course chats** section on the course page—for course-scoped conversations before you start a specific paper or project:

- **Course policy and retention protection:** Course chats follow the course's AI policy, four chat-activity rules (with structured decline recording), syllabus AI statement, and code-enforced `forbid_all_ai` rule, using the [course base instruction version](assistant-instructions.md) (`reading-room-course-v1`). Unlinked course chats are protected from deletion until the course's configured retention date (`retain_until`) has elapsed—if no retention date is set, deletion stays blocked—and once elapsed they are deleted only after explicit confirmation (never automatically).
- **Whole-chat linking and starting a project:** From any unlinked course chat or private chat, choose **Start a project from this chat** or **Link to a project…**. When creating a new project inside a course that has existing unlinked course chats, the new-project flow also offers those course chats in an accessible dialog. Linking always attaches the whole chat (selected turns can never be linked): when the target project's work record is enabled, Reading Room appends a chained `assistant_chat_linked` entry at the link time followed by every turn with its original timestamp preserved and marked as linked after the fact. Linked chats become non-deletable individually (a linked course chat returns cleanly to its course if the project's work record is later deleted), and exports and Record packets display their origin, link date, and original turn timestamps clearly.
