# Source-neutral library intake

Use this workflow when the user asks to add EPUB, Word, or PDF material (text-layer or scanned), whether obtained
through Bookshare or supplied as local files. Intake uses independently approved
semantic settings and the saved automatic-review default for future imports.
New libraries have both off. A request to acquire a book does not itself grant
permission to enable paid features or accept spending limits. Merely
searching, opening a book, or synchronizing does not authorize intake. Never
backfill existing holdings unless the user explicitly selects them.

## Prepare one book

Check existing holdings before copying. Reuse a usable byte-identical copy;
inspect possible title/edition/ISBN matches rather than silently merging,
replacing, or discarding a different format or edition. Keep original files
unchanged. Place the selected book in a descriptive folder under the configured library root,
preserving every source part and its actual reading order. Stage outside the
library. Source-specific skills own acquisition, access, and package inspection;
the library owns registration and subsequent review.

The current formats are EPUB, DOCX, and PDF (text-layer PDFs everywhere, plus strictly on-device macOS Vision OCR for image-only scans on macOS). Strongly prefer EPUB over DOCX whenever comparable—especially EPUB editions with explicit print page markers—because EPUB enables both verified printed-page citations and exact chapter/page Bookshare Web Reader deep links (`read.bookshare.org/?bookshareId=<id>&href=...`), whereas DOCX lacks printed pages and falls back to book-level Web Reader links. When on-device OCR is unavailable or leaves pages unrecognized, image-only scans are reported explicitly as needing OCR (`readiness.text: "needs_ocr"`, `job.needs_ocr: true`, with timing, low-confidence counts, and limits in `ocr_coverage` / `ocr_report`); do not call unrecognized scans or unsupported formats indexed or reviewed. New PDF intakes in non-interactive or `--json` mode require explicit `--ai-permission` (`local-only` or `external-allowed`) unless acquisition context identifies an institutional license (such as SMU Libraries, which defaults fail-closed to `local-only`). Bookshare books default to `external-allowed` unless restricted. Keep distinct books in separate folders. Several EPUBs or PDFs, mixed formats, or source parts in multiple folders require an explicit list of
the ordered files belonging to one book; unselected adjacent books are rejected
to prevent accidental merging.

## Supply context without claiming verification

Write a bounded JSON context outside individual book folders. Use this shape,
replacing illustrative paths and values with observed ones:

```json
{
  "provider": "publisher",
  "provider_id": "optional-record-id",
  "source_label": "Publisher download",
  "metadata": {
    "title": "Observed book title",
    "publisher": "Observed publisher",
    "publication_year": "2026",
    "source_url": "https://example.org/actual-record"
  },
  "files": [
    {"path": "/absolute/library/book/Book.epub", "sequence": 0}
  ],
  "provenance": {
    "source_file": "/absolute/original-download/Book.epub"
  },
  "inspection_evidence": [],
  "discrepancies": []
}
```

Use `provider: "local"` when the origin is unknown; a provider ID is optional.
Bookshare requires `provider: "bookshare"` and a **mandatory positive numeric**
`provider_id` (digits only, matching `bookshare.org/browse/book/<id>` or
`read.bookshare.org/?bookshareId=<id>`, never an ISBN or URL; if `source_url` is
supplied, its Bookshare ID must match `provider_id`). Never promote
`bookshare.org` or `read.bookshare.org` links into `bibliography.url`, scholarly
citations, or Zotero CSL-JSON exports. Supplied metadata
is imported candidate information. Preserve distinct authors/editors/translators
when the source establishes their roles; a combined catalog credit is only a
display candidate. Different print and digital ISBNs need comparison, not an
assumed edition conflict.

Files may also provide `sha256`, `bytes`, `scope`, `source_path`, and
`original_zip_member`. Hashes and sizes are checked against the actual files.
For an outer archive, provide `provenance.archive_path` and optional
`archive_sha256`; map every book member exactly once through the file entries.
Do not supply both archive and direct-source provenance. Originals, member
coverage, and placed bytes are validated without rewriting them.

Inspection evidence entries may contain `path`, `sha256`, `locator`, `quote`,
`field`, and `value`. Keep quotations short (at most 2,000 characters each).
Use actual source member/location information; do not invent extraction IDs.
Only hints that match an indexed source hash, location, and quotation become
model-facing investigation leads. An assistant's assertion of verification is
not itself evidence. Do not include credentials or private research notes.

## Enqueue, inspect, and resume

Resolve `library` to the absolute [skill-relative launcher](../scripts/library).
Check `library doctor --json` for the root, capability settings, and accepted limits.

```sh
library intake --path /absolute/book/folder --context /absolute/context.json --json
library intake --path /absolute/book/folder --context /absolute/context.json --run-exact --json
library intake run INTAKE_ID --exact-only --json
library intake status INTAKE_ID --json
library intake provenance audit --missing-only --json
library intake provenance set WORK_ID --provider bookshare --provider-id 456789 --source-url https://www.bookshare.org/browse/book/456789 --json
library intake pause INTAKE_ID --json
library intake resume INTAKE_ID --json
library intake --path /absolute/book/folder --local-only --json
library intake --path /absolute/book/folder --ai-permission local-only --ai-permission-reason 'Licensed library copy' --ai-permission-origin institutional_license --json
library intake --path /absolute/book/folder --ai-permission external-allowed --json
library intake --path /absolute/book/folder --review-metadata --json
library intake --path /absolute/book/folder --no-review-metadata --json
library intake review INTAKE_ID --json
```

`intake status`, `intake provenance audit`, and synchronous zero-paid
`intake run INTAKE_ID --exact-only` work in agent sessions, while `intake`
mutations (`add`, `review`, `pause`, `resume`, `undo`) and
`intake provenance set` are author-only when `LIBRARY_AGENT_NAME` is set and
fail closed with `code: "policy_refused"` so an agent session cannot alter
intake authorizations or source AI processing permissions directly. In an agent
session, prepare the verified book folder and `/absolute/context.json`, present
the exact `library intake --path ... --context ... --run-exact --json` command
for the author to run directly without `LIBRARY_AGENT_NAME` (or submit in the
Reading Room UI), and then track progress with
`library intake status INTAKE_ID --json`. `--run-exact` runs per-book
incremental exact indexing synchronously without paid processing, making text
immediately searchable even when `worker_active` is `false`. `--context` is
optional for an existing local book. The path must select one
book file or folder inside the library, not the entire library root. Repeating
the request reuses its stable intake. JSON includes work identities as they
become available, independent readiness, `worker_active`, counts, and
progress/review URLs. Distinguish `--local-only` (skips paid stages for this
intake job only) from `--ai-permission local-only` (durable per-source
restriction—used for SMU Libraries and institutional licenses, producing
`skipped_local_only` on external metadata review/semantic stages, and required
explicitly alongside `--ai-permission external-allowed` for non-interactive
PDFs without institutional-license context; relaxing a `local_only` source
requires `--confirm-less-restrictive`). Also surface `reason_code` when paused
(such as `disk_space` when free space is below the safety floor) and
`needs_ocr` for image-only scans.
Summarize those fields; do not dump thousands of target records into the chat.
The original acquisition context is retained. A repeat with different supplied
metadata or evidence is rejected explicitly; use the existing guided review to
correct information rather than silently replacing that provenance record.

Overrides apply to this intake only; the saved default applies to later imports.
Changing a default never upgrades previously local-only jobs. Use `intake review`
to explicitly request later metadata review without creating another job; paid
work still needs accepted spending limits. Existing jobs can be paused separately.

The running local service processes authorized jobs sequentially. Healthy exact
text becomes available before review completes; semantic indexing uses the
approved OpenAI large pipeline separately. Book details are reviewed first,
then every indexed heading receives an outcome. Heading-only, incomplete,
ambiguous, and failed cases stay explicitly labeled. A bounded review is not
proof that every word was inspected. Source changes require resumption against
the refreshed source; source-bound corrections are not silently transferred.

When requested, review uses `gpt-6-luna`, low reasoning, the existing key loader,
and the user's accepted shared monthly ledger. Section reviews are local-evidence-only; publication web
research belongs to the book. Budget and provider pauses preserve results and
require explicit Resume. A new month does not resume paused work. Never issue
unmetered calls, silently retry uncertain paid attempts, or redownload a book
to fix indexing/review.

Eligible facts and helpful labels are saved as provisional assistant changes.
User edits, confirmed values, manual drafts, and prior human decisions are
protected. Automatic changes retain evidence and Undo; personal verification
remains separate. Uncertain questions link to the guided review. Use its book
scope for ISBN/edition/publication information and the relevant section scope
for contribution information.

```sh
library intake undo INTAKE_ID --json
library intake undo INTAKE_ID --event EVENT_ID --json
```

Undo preserves subsequent edits and restores the previous information and its
provenance. It does not edit original books. Direct `annotate` is not a second
automatic intake path.

Report acquired files, exact-search readiness, semantic readiness, review
progress, `worker_active`, `skipped_local_only` / `needs_ocr` / `disk_space`
states, changes saved, and questions remaining separately. Include the progress
link. If the worker is still running, say so; the download conversation does not
need to stay open. In an Agent CLI session (`--project` / `LIBRARY_PROJECT` and
`--agent-name` / `LIBRARY_AGENT_NAME`, starting with `library agent context`),
verify the indexed book when text is ready using `library book WORK_ID --json`
(confirming `ai_processing_permission` and `bookshare_reader_url`),
`library search QUERY --exact --with-context --json`, `library read PASSAGE_ID --json`,
and `library cite PASSAGE_ID --json`, retaining honest contributor and locator
warnings and keeping `read.bookshare.org` out of citations.
