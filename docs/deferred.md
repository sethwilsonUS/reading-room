# Deferred work

Capabilities deliberately postponed during the December 2026 design reviews, with the
reason each was deferred and what would justify starting it. They are not commitments
or release promises. Delivered items move to the user guides; abandoned items record
why.

## Intake formats and acquisition

- **DAISY text.** Bookshare's other text format, which usually carries print page
  markers. It would let a preference for page-bearing copies reach many titles whose
  EPUB or Word exports lack printed pages. Deferred behind PDF intake, which serves more
  readings directly.
- **Public-domain scholarly texts.** TEI or HTML from collections such as CCEL,
  Perseus, and Project Gutenberg, carrying their own standard references (book,
  chapter, and section numbering). This supports primary sources, their apparatus,
  and leisure reading of complete collected works. First decide which collections
  matter.
- **Re-acquisition queue and disability-services format-request exporter.** Queuing
  books that lack printed page markers for re-download or generating disability-services
  accommodation request bundles. Replaced for now by a concise preference in the
  Bookshare skills for EPUB editions with explicit print page markers; revisit only if
  manual requests become frequent enough to justify queue and export machinery.

## Search and storage

- **Scripture allusions and unmarked quotations.** Planned indexing of explicit
  references and references implied by context comes first. Detecting passages that
  quote or echo Scripture without citing it requires a public-domain Bible text in the
  library and fuzzier matching, so results need to be labeled as possible allusions.
- **Versification mapping.** Planned Scripture reference indexing will start with
  English Bible chapter and verse numbering. Hebrew and Septuagint numbering differ in
  places, such as some Psalm superscriptions. Mapping between the systems is deferred
  until sources that use them are common in the library.
- **Tier-2 lossy vector compression.** Reducing semantic embedding storage through
  lower-precision quantization or dimensionality reduction after lossless storage
  deduplication. Deferred unless semantic index disk usage becomes tight; revisit only
  if measured storage pressure requires smaller vectors and evaluation confirms retrieval
  quality holds.

## Reader and casual features

Per [ADR 0014](adr/0014-research-pdf-and-agent-backend-not-general-reader.md),
Bookshare Web Reader owns general reading of Bookshare titles, while the Reading Room
keeps its built-in reader focused on PDFs and citation spot-checking:

- **Notes-in-place.** Inline margin notes and reader annotations inside the built-in
  reader. Revisit only if PDF research requires inline annotations beyond selections
  and project notes.
- **Continuous whole-book reading.** Extending the built-in reader from PDF and
  spot-checking views into a continuous whole-book reading environment. Revisit only if
  Bookshare Web Reader or dedicated PDF viewers stop meeting reading needs.
- **BookPlayer and EPUB export.** Packaging library text into audio or rewritten EPUB
  exports for external readers. Revisit only if existing accessible reading apps stop
  serving offline listening or reading needs.
- **Listen-mark-cite.** Marking passages during read-aloud playback for later citation
  inside the reader. Revisit only if read-aloud is expanded beyond PDF and citation
  spot-checking.
- **Collected-works browsing.** Unified leisure and reference browsing across
  multi-volume collected works. Revisit only after primary-source TEI/HTML collections
  are adopted.
- **Commonplace book.** A personal favorites list of passages kept for reflection rather
  than citation. Removed from the active domain glossary; revisit only if casual
  non-project reading becomes a priority.
- **Daily shelves.** Rotating daily reading shelves for leisure browsing. Revisit only
  if the library expands beyond project-centered research.

## Access and agent interfaces

- **Local stdio MCP server.** Superseded by the zero-dependency Agent CLI
  ([ADR 0016](adr/0016-agent-ready-local-cli-instead-of-stdio-mcp.md)), avoiding 16
  extra runtime dependencies, HMAC session-handle machinery, and a third API surface.
  Revisit only if shell-free host integration (such as shell-free Claude Desktop)
  becomes genuinely needed.
- **Live access from an iPad.** General remote reading uses external accessible apps
  (such as Bookshare Web Reader, [ADR 0014](adr/0014-research-pdf-and-agent-backend-not-general-reader.md))
  rather than hosting the library over a network. Live access would need a private
  network and real authentication, reversing the localhost-only boundary. Revisit only
  if local files and external readers prove insufficient.
- **WebMCP tools in the web interface.** The proposal is experimental and limited to
  Chromium trials. The WebKit engine behind the native window has not supported it.
  Revisit if it gains stable cross-engine support.

## Work records

- **Google Docs API proofreader service account and Drive revision scraping.**
  Superseded by local `.docx`/`.md` snapshot-and-diff proofreading via a
  bring-your-own local agent ([ADR 0015](adr/0015-local-snapshot-diff-proofreading-byo-agent.md)).
  Setting up a cloud service account, sharing each paper, and archiving Drive API
  revision lists (which can omit or merge older revisions) adds fragile overhead.
  Revisit only if programmatic in-place Google Docs suggestions become indispensable and
  Drive history limits are acceptable.
- **Importing Gemini activity.** Gemini editing inside Google Docs is not attributed in
  document version history. If Gemini is used for recorded work, its activity
  elsewhere in the Google account may be importable instead of entered by hand. Revisit
  if a stable, inspectable export format becomes available and attachments prove
  insufficient.
- **External cryptographic timestamping (RFC 3161 / OpenTimestamps).** Planned
  **Record fingerprints** pasted into systems that already carry independent clocks
  (such as a learning-management-system comment or an email) establish timing without
  network calls from the library. Revisit if a reader questions timing that a shared
  fingerprint cannot answer.
- **A standalone work-record package.** Keeping the work-record engine inside this
  repository serves single-author use without separate packaging and release overhead.
  Revisit when someone other than the author uses work records regularly.
- **Per-vendor chat importers and browser chat capture.** Planned byte-identical
  **Evidence attachments** preserve external chats and process receipts without
  chasing brittle vendor export formats or browser DOM changes. Revisit if attaching
  exported files proves too clumsy for another regular user.
- **Learning-management-system integration, disclosure-standard work, and any hosted or
  paid service.** The library is local single-user research software, not a hosted
  product or institutional platform. Revisit only if a pilot with real instructors asks
  for them.
- **Redaction that preserves chain continuity in exported bundles.** Hashing entry
  bodies separately so redacted content can be withheld while hash links remain
  checkable adds format complexity for a rare case. In the current release, redacted
  entries emit redaction markers alongside private-record verification status; under
  the planned shared-bundle export, redacted items will be labelled as not checkable
  in that bundle. Revisit if bundles with redactions prove hard for readers to trust.
