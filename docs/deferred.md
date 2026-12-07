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
- **External cryptographic timestamping (RFC 3161 / OpenTimestamps).** **Record stamps**
  (currently shipped as **Record fingerprints**, with a planned rename and guided placement
  into the AI disclosure of a submitted paper or an email) establish timing without network
  calls from the library. Revisit if a reader questions timing that a shared stamp cannot
  answer.
- **A standalone work-record package.** Keeping the work-record engine inside this
  repository serves single-author use without separate packaging and release overhead.
  The public format specification, test vectors, and no-install verifier already let an
  instructor or school IT office verify a Record stamp against a Record packet (currently
  labeled Record fingerprint and submission bundle in this release). Revisit when someone
  other than the author uses work records regularly or a reader asks for an independently
  released verifier.
- **Per-vendor chat importers and browser chat capture.** Planned byte-identical
  **Evidence attachments** preserve external chats and process receipts without
  chasing brittle vendor export formats or browser DOM changes. Revisit if attaching
  exported files proves too clumsy for another regular user.
- **Learning-management-system integration, disclosure-standard work, and any hosted or
  paid service.** The library is local single-user research software, not a hosted
  product or institutional platform. Revisit only if a pilot with real instructors asks
  for them.
- **Redaction that preserves chain continuity in exported bundles (per-sentence seals).**
  Hashing entry bodies separately so redacted content can be withheld while hash links remain
  checkable adds format complexity for a rare case. The considered design for assistant
  chats splits each turn into sentences when it is recorded and gives each sentence a salted
  commitment (so a short hidden sentence cannot be guessed), letting a Record packet verify
  every visible sentence of a partly hidden turn. Commitments must be computed when a turn is
  written, so they would cover only chats recorded after they ship. Today, redacted entries
  are withheld whole as hash-only gaps labelled as not checkable in that packet (currently
  exported as a submission bundle). Revisit if packets with redactions prove hard for
  readers to trust or redaction becomes common.
- **A Review for sharing interface for visible redaction.** The December 2026 review
  settled its shape so it need not be redesigned: one screen for assistant chats, imported
  conversations, and text attachments, each turn a headed section; sentence-level hiding as
  the only control; turns never hidden (speaker, time, model, and the occurrence of tool calls
  stay visible with "Hidden by the author" markers); plain reasons (personal, unrelated to
  this project, someone else's private information, or custom); hiding applied to every
  export; and a preview of exactly what an instructor will see. Find-and-hide, local
  personal-detail suggestions, per-export scope, sub-sentence selection, and AI-suggested
  redactions were set aside as further refinements. Deferred because planned project chats
  will happen where the focus is already research and personal material belongs in planned
  private chats; the existing redaction backend, CLI, and web form remain. Revisit when
  redacting from the existing form becomes a regular chore.

## In-app AI assistant

Deferred from the first release of the in-app assistant
([ADR 0017](adr/0017-in-app-ai-assistant-byo-provider-keys.md)):

- **A "Short quotes allowed" permission tier.** A per-source opt-in letting the assistant
  read short excerpts from sources that otherwise keep their text local
  ([ADR 0018](adr/0018-local-only-text-never-sent-by-reading-room.md)). Revisit if
  pointers-only regularly blocks useful research.
- **Web search.** Provider web tools differ in behavior and data handling, send queries to
  search engines, and bring unverified sources into a citation-focused tool. Revisit with a
  per-chat "include the web" choice once library-only research proves out.
- **Background research jobs.** Long-running multi-step research memos cost more, are hard
  to review by ear, and are easy to over-trust. Revisit after interactive research is in
  regular use.
- **Bookshare finding and downloading in the app.** It involves the user's Bookshare account
  and stays in agent hosts through the bundled skills. Revisit if the skills prove too
  awkward for non-technical users.
- **Local models as a built-in provider.** On-device models avoid cost and could read
  restricted sources in full, but downloads, memory limits, and research quality make them a
  poor default. The initial custom-model setting takes a custom model ID on a configured
  provider; connecting OpenAI-compatible local endpoints is deferred to a later extension of
  that setting ([ADR 0017](adr/0017-in-app-ai-assistant-byo-provider-keys.md)). Revisit if
  local model quality and setup improve enough for non-technical users.
- **Polishing the AI disclosure with AI.** The disclosure draft is filled from recorded facts
  without an AI call. Revisit if authors regularly want wording help.

## Writing and citations

- **A plain-text drafting desk.** An in-app writing surface would give automatic drafting
  history, unambiguous decisions on AI suggestions, and receipts attached at insertion, at
  the cost of editor accessibility work, academic formatting, and `.docx` export
  ([ADR 0021](adr/0021-writing-stays-in-authors-editor-studio.md)). Revisit if Google Docs
  proves painful for serious academic work or reconciling AI suggestions is often ambiguous.
- **Citation styles beyond Chicago 18 notes-bibliography.** Under
  [ADR 0021](adr/0021-writing-stays-in-authors-editor-studio.md), each style is planned as a
  data profile (name, rule links, style-check guidance, and synthetic test examples) for the
  planned in-app proofreading style check; Zotero does the formatting. Add Turabian, SBL, or
  another style when a course requires it.

## Distribution

- **A signed, notarized macOS application with automatic updates.** It needs an Apple
  Developer account, a packaging toolchain, update infrastructure, and a new home for
  checkout-local state ([ADR 0008](adr/0008-native-desktop-window.md)). The planned one-paste
  guided install ([ADR 0006](adr/0006-public-distribution-boundary.md)) will serve the
  current goal. Revisit when people other than the author install the Reading Room regularly.
