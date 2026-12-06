# Acquisition and intake

**Acquisition** is obtaining a particular copy and recording where it came from. **Intake** prepares that copy for reading, search, and any authorized review. Downloaded, readable, semantically indexed, and metadata-verified are separate states.

The supported source formats are **EPUB**, **DOCX**, and **PDF** (both text-layer PDFs and, on macOS, image-only PDF scans via on-device text recognition). Keep books outside the application checkout, inside your configured library root. Original package bytes are not changed by intake, OCR, indexing, or correction.

## Manual intake

Keep the original download and place a byte-identical copy in a separate folder for that book. For example:

```text
ReadingRoom/
  Example Book/
    Example Book.epub
  .library/              private application state
```

With the Reading Room open (Reading Room.app, `./bin/library app`, or `./bin/library serve`), request intake from a terminal:

```sh
./bin/library intake --path "$HOME/Documents/Reading Room/Example Book" --local-only --json
```

Replace this path with the book folder under the root you selected during setup. `--path` selects one book file or folder, not the entire library. The result includes the intake ID and status URL.

When the local server is closed (or you want text searchable immediately in milliseconds without running paid stages), pass `--run-exact` on `intake` or run exact indexing synchronously on an existing queued intake:

```sh
./bin/library intake --path "$HOME/Documents/Reading Room/Example Book" --local-only --run-exact --json
./bin/library intake run INTAKE_ID --exact-only --json
```

Both options acquire the worker lock safely, run per-book incremental exact indexing synchronously (`readiness.text: "ready"` when readable), and leave any authorized paid semantic or metadata-review stages queued without spending unless/until the worker runs them.

The worker prepares text first, then runs any authorized paid stages. A stopped server leaves work queued; closing the Reading Room window stops the server it started. Open **Intake** in the window or browser, or use:

```sh
./bin/library intake status --json
./bin/library intake status INTAKE_ID --json
```

Replace `INTAKE_ID` with the actual returned identifier. `intake status` includes `worker_active` (`true` when the background worker or an active intake step holds the worker lock; `false` otherwise). Refresh explicitly for updated progress; this preview does not poll automatically.

## Choose processing for an import

| Command option | Effect on this intake |
| --- | --- |
| No processing override | Use the semantic authorization and automatic-review default recorded for the library when the job is created. |
| `--review-metadata` | Request automatic metadata review for this intake, even if the future-import default is off. Accepted spending limits are required. |
| `--no-review-metadata` | Skip automatic metadata review; already-enabled semantic indexing may still run. |
| `--local-only` | Skip both paid stages for this intake. Do not combine it with review overrides. |
| `--ai-permission local-only` / `external-allowed` | Record a durable per-source **AI processing permission** (optional `--ai-permission-reason` overrides the planner's default reason; optional `--ai-permission-origin` records the origin). |
| `--confirm-less-restrictive` | Explicitly confirm overriding a licensed-library `local-only` default or changing an existing `local-only` source to `external-allowed`. |

`--local-only` is an operation choice (**local-only intake**), not a permanent prohibition on indexing that book. A later explicitly requested full-library semantic sync can include it. Another book's intake does not silently pull an earlier local-only import into paid processing: its semantic stage covers the selected book plus unchanged files already represented in the published authorized index.

By contrast, `--ai-permission local-only` sets the source's durable **AI processing permission**. Licensed library e-resources (including institutional library, SMU Libraries, Bridwell, interlibrary-loan, ProQuest, EBSCO, HathiTrust, and course-reserve/reading acquisitions) default safely to `local-only` (`institutional_license`) on intake. Personal Bookshare acquisitions (`provider: "bookshare"`) are distinguished from institutional library licenses: mentioning a course or institution in Bookshare `format_reason` or `source_label` does not force `institutional_license`, while explicit `--ai-permission local-only`, `context.ai_processing_permission`, or `licensed_library: true` always takes precedence. Local-only sources are skipped by external semantic indexing and AI metadata review regardless of library defaults, and changing a source from `local-only` to `external-allowed` requires explicit confirmation. See [AI setup](ai-and-privacy.md#per-source-ai-processing-permission) before opting in.

## PDF intake and on-device OCR

PDF intake supports **text-layer PDFs** (accessible interlibrary-loan scans, HathiTrust downloads, publisher chapters, and course readings) and, on macOS, **image-only or partially scanned PDFs** via strictly on-device text recognition.

- **Layout and structure:** Extraction handles single-column and two-column reading order and recovers headings from PDF outlines (`/Outlines`) or clear standalone heading typography (marked provisional when inferred from typography alone). On partially scanned PDFs, pages with an existing text layer keep their native text while image-only pages are sent to on-device OCR and merged in reading order.
- **Strictly on-device macOS Vision OCR:** On macOS (with Command Line Tools or Xcode available for the bundled Swift helper), image-only PDF pages are recognized locally with Apple's built-in **Vision** framework (`VNRecognizeTextRequest`, accurate level with language correction; falling back strictly on-device to Vision fast recognition if accurate mode times out in a restricted execution environment). **OCR never calls any network or cloud service**, including for `local-only` or SMU Libraries scans. Original PDF files are never modified; derived OCR text and confidence artifacts are stored privately under `.library/ocr/` (reported by `library storage`) and reused across rebuilds when the PDF bytes are unchanged.
- **Confidence and provenance:** Every OCR block records its recognition origin (`text_source: "ocr"`) and confidence score. Regions with recognition confidence below **75%** are flagged visibly in passage and reading-unit views and add `ocr.low_confidence` warnings and review requirements to citation drafts (`cite`, `cite-unit`, `cite-selection`, and selection previews).
- **Processing time and limits:** Intake status and coverage (`intake status INTAKE_ID --json` and the Intake page) report OCR processing duration (`ocr_duration_ms` / seconds), pages recognized, low-confidence page and block counts, and active limits: up to **200 image-only pages per PDF**, **20 seconds per page**, and **300 seconds total** per PDF pass. On non-macOS platforms (or when macOS Vision tooling is unavailable), image-only PDFs report OCR as unavailable (`status: "unavailable"`, `limits_hit: ["platform_unavailable"]`, intake `reason_code: "needs_ocr"` / `"partial_ocr"`) honestly without crashing or falling back to a cloud service. Encrypted or password-protected PDFs are not decrypted.
- **Printed page evidence vs. PDF page index:** Printed page numbers come only from explicit PDF page labels (`/PageLabels`) or detected top/bottom margin folios (including folios recognized via OCR), and are stored as **page evidence pending verification** — strictly distinct from 1-based PDF page indices. Citations never present a raw PDF page index as a printed page; if no page label or folio is detected, citation drafts fall back to the indexed section heading or report no reliable locator.
- **AI processing permission on PDFs:** Licensed or institutional library PDFs infer `local-only` automatically from acquisition context. On-device OCR runs locally on `local-only` scans while keeping them strictly excluded from external semantic indexing and external AI metadata review. For a new PDF whose acquisition does not declare a licensed source, an interactive terminal prompts for its durable AI processing permission (defaulting to `local-only`), while non-interactive or `--json` calls require `--ai-permission local-only` or `--ai-permission external-allowed` (or acquisition context). A PDF indexed outside intake without a recorded permission also stays `local-only` until you explicitly confirm otherwise.

Each job records its resolved permissions. Changing a library default does not silently upgrade earlier imports. Request metadata review later for an existing intake with:

```sh
./bin/library intake review INTAKE_ID --json
```

This reuses the intake identity and completed results. It is not a reason to download the book again.

## Supply context when it helps

An optional JSON context file can carry provider claims, ordered files, retained-source provenance, and inspection evidence. It is private acquisition data; do not commit it to this repository.

A small local-copy example is:

```json
{
  "provider": "local",
  "source_label": "My local copy",
  "metadata": {
    "title": "Example Book",
    "authors": ["Example Author"]
  }
}
```

```sh
./bin/library intake --path "/absolute/library/Example Book" --context "/absolute/private/context.json" --local-only --json
```

Supplied metadata is a claim, not automatic verification. The [intake reference](../skills/library-search/references/intake.md) documents richer context, including file mappings and evidence.

For a split DOCX export, keep all parts of the selected copy together and supply their exact order when names are insufficient. Do not mix an EPUB and DOCX alternative or multiple editions in one intake. Ambiguous copies and unexpected adjacent files need an explicit selection; the library does not guess which to merge.

The [inspection helper](../skills/bookshare-download/scripts/inspect_book.py) can examine DOCX, EPUB, and download ZIP packages without modifying them. A ZIP download is a container: place its supported book members before intake, preserving their relationship to the retained archive. The helper alone does not place files or establish that every page is complete.

## Bookshare-assisted intake and provenance

Use the [Bookshare skills](codex.md#bookshare-workflow) to find a copy, authorize a download, inspect the actual export, and prepare intake context. A catalog title or ISBN may describe a related print format rather than the accessible copy; preserve discrepancies instead of silently replacing the book's own evidence.

When `provider` is `"bookshare"`, acquisition registration requires a clean numeric `provider_id` (`^[0-9]+$` after stripping surrounding whitespace), rejects URLs, ISBNs, and non-numeric identifiers, and rejects mismatches against any Bookshare `metadata.source_url` (`bookshare.org` or `read.bookshare.org`). Bookshare catalog and Web Reader URLs are kept strictly in acquisition provenance and are never promoted into scholarly `bibliography.url` fields during metadata review or citation drafting. When multiple acquisition records describe the same work, catalog bootstrap resolves them deterministically so explicit provider records carrying `provider_id` take precedence over bare `local` records regardless of filename order.

Contributor checking has its own [guide](../skills/library-search/references/contributors.md). Look at bylines, contents, contributor keys, and scoped credits. A volume editor is not automatically the author of a chapter, poem, or commentary. Missing credits do not block healthy text indexing.

To inspect existing holdings for missing `bookshare_id` or printed-page markers and backfill verified Bookshare provenance without duplicating intake jobs, mutating original files, or starting paid processing:

```sh
./bin/library intake provenance audit --json
./bin/library intake provenance set WORK_ID --provider bookshare --provider-id 123456 --json
```

`intake provenance audit` is read-only (also available at `GET /api/intake/provenance`); `intake provenance set` is author-only (also available via CSRF-protected `POST /api/intake/provenance/{work_id}`) and preserves existing AI processing permissions.

## Pause, recover, and undo

```sh
./bin/library intake pause INTAKE_ID --json
./bin/library intake resume INTAKE_ID --json
./bin/library intake undo INTAKE_ID --json
```

Pause takes effect between bounded stages; an already-sent request cannot be recalled. Resume does not grant new permissions. Budget and provider pauses require explicit resume, including after the calendar month changes. Uncertain interrupted requests retain their cost reservations rather than silently replaying.

Provider requests have a 50-second timeout and share a 110-second active-review allowance across saved continuations. Local checkpoint and budget-ledger waits do not consume that allowance. If those waits leave too little time in the current 110-second foreground window, intake queues a clean continuation before sending another request. Completed responses are reused, unstarted stages incur no charge, and existing authorization and spending limits still apply. Older checkpoints retain their recorded elapsed time conservatively; unknown requests are never converted into clean continuations.

Undo reverses eligible automatic corrections while preserving later user edits. It does not delete the book, undo charges, or erase research history. Some findings need evidence and remain in the guided review rather than being applied automatically.

Changed source files require review of the job's scope. Preserve originals and investigate the change; do not repair an indexing problem by redownloading or directly annotating around the intake workflow.

For an indexing pause, `intake status INTAKE_ID --json` includes `indexing_error` with the failed stage, exception type, and time. `exact_sync` includes extraction, index construction, and publication; it does not establish that the source file is damaged. `review_targets` means the text-sync step finished before preparing review targets failed. Diagnostics omit exception messages and source text, and clear after indexing succeeds.

## Intake versus sync

`sync --exact` discovers and indexes local text without paid work. Ordinary `sync` also updates the configured semantic index when authorized. Neither command creates permission for automatic metadata review. Intake adds acquisition context, a scoped job, and an explicit account of processing progress.

Text readiness does not imply complete semantic coverage or a verified citation. Check status and read the source before using a result.
