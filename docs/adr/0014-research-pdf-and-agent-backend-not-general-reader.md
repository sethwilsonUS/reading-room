# ADR 0014: Research, PDF, and agent backend—not a general e-reader

Status: accepted

## Context

The Reading Room initially planned a richer built-in book reader alongside its
indexing, citation, and research-record capabilities, including continuous whole-book
reading, in-place reader notes, listen-mark-cite workflows, audio/EPUB exports, and
casual browsing shelves. Real-world evaluation showed that **Bookshare Web Reader**
already provides a dedicated, accessible reading experience for Bookshare books, with
visual customization, speech playback, navigation, and reading synchronization across
devices. Maintaining a competing general e-reader inside the Reading Room duplicates
effort without improving research rigor.

## Decision

- Define the Reading Room's boundary as a **local research engine, PDF reader,
  zero-dependency Agent CLI backend, and hybrid project work-record and verification
  desk**—not a general-purpose e-reader.
- Keep the built-in reader interface (themes, text scaling, and sentence-highlighted
  read-aloud already implemented in this release) scoped to **PDF sources** (text-layer
  and on-device OCR) and **citation spot-checking** (verifying exact passage wording,
  locators, and selections in context).
- Hand off whole-book, chapter/reading-unit, and printed-page reading for Bookshare
  titles to **Bookshare Web Reader** via deep links (planned; not yet implemented in
  this release), falling back to book-level links when a format lacks structural or page
  anchors. Keep personal Bookshare reader links strictly out of scholarly citations
  ([ADR 0010](0010-evidence-layer-not-citation-manager.md)).
- Defer full e-reader and casual reading features—notes-in-place, continuous whole-book
  reading, BookPlayer/EPUB export, listen-mark-cite, collected-works browsing,
  commonplace book, and daily shelves—as recorded in [deferred work](../deferred.md).

## Considered options

- Build a full e-reader inside the Reading Room: rejected because it duplicates
  Bookshare Web Reader's reading surface and diverts work from retrieval quality,
  locator verification, and project work records.
- Remove the built-in reader entirely: rejected because local PDFs (including scanned
  reserves) and exact quotation spot-checking still require an accessible, local
  context view.

## Consequences

- The Reading Room avoids ongoing UI complexity for leisure reading, custom reader
  exports, and continuous cross-device reading sync.
- General reading of Bookshare acquisitions depends on Bookshare Web Reader, with deep
  links remaining convenience navigation rather than durable citation targets.
- The active domain [glossary](../../GLOSSARY.md) drops **Commonplace book** alongside
  the deferred casual-reading features.
