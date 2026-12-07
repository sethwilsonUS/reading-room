# Shared research library

The library preserves source evidence while helping a researcher browse, read, cite,
and record meaningful research use.

## Language

**Acquisition**: Obtaining a particular local copy and preserving where it came
from, which files belong to it, and what the source claimed about it. Having
the files does not establish that they are readable, fully indexed, or verified.

**Intake**: Preparing an explicitly selected acquisition or existing book for
reading, searching, and optional evidence-backed review. Its stages can finish at
different times; useful text need not wait for every metadata question.

**Intake authorization**: Permission for particular preparation stages on the
selected source copy. A future-import preference does not retroactively grant
permission to an earlier intake.

**Local-only intake**: Preparation that omits external semantic processing and
AI metadata review for that intake. It does not prohibit a later separately
authorized operation from processing the same book.

**Intake context**: Source information and inspection findings supplied with a
book, including identifiers, file order, evidence, and discrepancies. A claim
from a provider remains distinguishable from a fact observed in the actual copy.

**Intake coverage**: The account of which book details and indexed headings
were considered, how much source text was inspected, and what remains
unresolved. Unrequested review is not completed review, and a processed heading
is not necessarily fully inspected or verified.

**Outline node**: A source-supported heading or grouping within a book. It may
organize other nodes, contain readable text, or do both.

**Reading unit**: A complete chapter, contribution, or other coherent section
opened for reading, including its supported internal headings and source notes.

**Contribution**: An individual essay, poem, or similar work within a larger
book. Establishing its boundary does not, by itself, verify its authorship.

**Scripture reading**: A biblical text being discussed, such as Jeremiah
15:15–21, distinct from the commentary written about it.
_Avoid_: Passage when the distinction from an indexed passage matters.

**Indexed passage**: A bounded chunk used to retrieve source text. It need not
correspond to a chapter, contribution, or other meaningful source division.
_Avoid_: Chapter, contribution, reading unit.

**Citation locator**: The reader-facing position a citation gives for cited text.
In order of preference: printed page, standard reference, then chapter or
section. Extraction ordinals and reflowed screen positions are never locators.
_Avoid_: Location, position, page (unless it is a printed page).

**Printed page**: A page label that the source copy itself attributes to its
print pagination, such as an EPUB page list. A layout break or reflowed screen
page is not a printed page.

**Recognized text (OCR)**: Derived text produced locally from a scanned page
image, together with its recognition confidence. It leaves the original scan
unchanged, stays distinct from verified transcription, and requires checking
low-confidence wording and detected printed folios against the source image
before quoting.

**Standard reference**: An edition-independent division used to cite classic
and ancient texts, such as a book, chapter, and section number. It locates the
same text across editions and translations that share its numbering convention,
or across conventions where a mapping exists, without implying a printed page.
_Avoid_: Canonical citation, classical reference.

**Page witness**: Another identified copy of the same edition, consulted to
establish a printed page for text in a copy that lacks page labels. A witness of
a different edition or format pagination does not establish the page.

**Selection**: An exact range of source text chosen for citation or recording
research use. Its wording and source location remain distinct from the scope
and provenance of its bibliographic credit.

**Quotation receipt**: A reference from a quotation in notes or a draft to the
selection it reproduces. A quotation without a receipt is unverified, however
plausible its wording.

**Quotation check**: A comparison of a draft's quotations and citation locators
against the source copies they cite, reported per quotation. Acknowledging a
reported discrepancy closes it without verifying it.

**Embedded quotation**: Text that a source itself quotes from another person or
work. Citing it credits both the original speaker and the source in which it was
found, unless the original was consulted directly.
_Avoid_: Attributing embedded wording to the surrounding book's author.

**AI processing permission**: Whether text from a particular source may be sent
to an external AI provider, as determined by that source's license or terms. It
follows the source into every project.

**Project AI policy**: The rules governing AI assistance within a project, such as
a course syllabus AI statement, chat-activity rules (instructions the assistant
follows), code-enforced tool restrictions, or an approved author override. It can
narrow, but never broaden, what a source's AI processing permission allows.

**Passage pointer**: What an AI assistant receives instead of text from a source
whose AI processing permission keeps it on this computer: the source, structural
heading, and citation locator of a passage, with none of its wording. The author
reads the passage itself before relying on it.
_Avoid_: Excerpt, reference (which means a Scripture reference).

**Withheld quotation**: A quoted span from a source that may not be sent to an
external AI provider, replaced by a placeholder before the surrounding draft or
message leaves this computer and restored afterward. Withholding protects the
source's text; it does not verify the quotation.

**Assistive technology**: Reading, access, or authoring-support tools—such as
read-aloud, on-device text recognition, screen readers, magnification, and
speech-to-text of a person's own words—that support reading or writing without
generating content.
_Avoid_: AI assistance (for these tools).

**Project work record**: The complete, timestamped account of how a project was
produced. It covers the author's own work (drafting history, reading, work notes,
verifications, and editorial decisions) and the AI assistance (agent actions, linked
conversations in full, evidence attachments, AI revisions, and manual entries), each
attributed to its actor. Visible redaction for export does not remove the original
from the record.
_Avoid_: AI log, AI record (both omit the author's work), chat history.

**Work note**: A person's own record of research, reading, outlining, or drafting done
outside the library for a project. A note dictated through an assistant stays
provisional until the person explicitly confirms it.
_Avoid_: reading log, journal entry.

**Evidence attachment**: An unchanged external file—such as a chat export, process
log, or receipt—attached to a project work record as preserved process evidence. It
records what the attached file contained without automatically verifying or interpreting
its contents.
_Avoid_: external log, misc file.

**Submission seal**: The fingerprint of the file actually submitted, together with
the state of the project work record at that moment. It shows what was turned in and
the record behind it, not that the submission was received or graded.

**Record stamp**: A shared fingerprint of the project work record's state at a
moment. Kept somewhere with its own clock, such as a submitted paper or a sent
email, it shows the record existed in that state by then, and anyone holding the
record packet can verify it to confirm the match. It does not prove what the
record contains or that it is complete. Planned app label: "work record reference"
(currently "Record fingerprint" in this release).
_Avoid_: Record fingerprint (former name), checkpoint (the internal head record),
commitment, anchor, timestamp.

**Record packet**: A shareable copy of a project work record for a reader such as
an instructor: a readable report honoring visible redactions, any submission seal
and submitted file, and what a reader needs to check them. A packet shows hidden
material only as marked gaps and leaves the private record unchanged.
_Avoid_: Bundle, export (in user-facing language).

**Assistant chat**: A conversation with the Reading Room's own AI assistant, kept
whole and attributed turn by turn to the author or the assistant. A chat started in
a project with an enabled work record becomes part of that record as it happens;
one started in a course is kept for that course's retention period until linked to
a project.
_Avoid_: Linked conversation (an imported chat from another tool), session.

**Private chat**: An assistant chat outside any course or project. It is not part
of any work record and remains deletable until the author links it to a project,
after which the whole chat belongs to that project (and its work record, when
enabled).

**Manual AI entry**: A person's own account of AI use on a platform that left no
importable record. It is attested by the person, not verified by the library.

**AI revision**: An AI-proposed change to a person's own draft, recorded with the
text before and after and whether the person accepted it. Accepting a revision
does not make its wording the AI's authored work, nor the person's unassisted work.

**Draft snapshot**: A dated copy of a person's draft taken before an AI pass. It
establishes what the draft contained, not that every word was unassisted.

**Pre-submission check**: The combined review of a draft before it is submitted:
its quotation check, AI revisions, project work record, and disclosure draft.
Planned app label: "Ready-to-submit check".

**Course**: A term-bound class with its own reading list. Its required and
recommended readings are expectations to satisfy, not evidence that the library
holds or has inspected them.

**Project**: A single piece of work being produced, such as a paper or a workshop.
It may belong to a course or stand alone, and is the scope of its drafts,
quotation checks, and research-use history.
_Avoid_: Free-text project labels that vary by path or spelling; series (deprecated
grouping; removal planned).

**Structural review**: A check of supported boundaries and relationships in a
book. Readable text, complete semantic coverage, and verified bibliography do
not independently establish structural completeness.

**Correction scope**: The book, section, or indexed passage whose information
an edit changes. A reading unit or quotation can have a different extent from
the information that supplies its citation.
Book details, including ISBN relationships, publication dates, publishers, and
editions, belong to the book review. A section review concerns that section and
links to its book details when needed.

**Review recommendation**: An explained course of action for a review question.
It can propose related changes or recommend keeping the current information.
Choosing a recommendation queues any changes; a final save applies them.

**Book format**: The form in which a publication is supplied, such as hardback,
paperback, EPUB, or PDF. Different formats can have different ISBNs without
different contents. An accessible export describes the copy being read and need
not be the same product as a commercial e-book listing.

**Edition**: A published version of a work, sometimes identified by an explicit
edition statement or revision. A change in format or download date alone does
not establish a new edition or a change in text.

**AI support**: An explanation of how strongly the available evidence supports
an AI recommendation, including what remains uncertain. It is distinct from a
person's verification and does not by itself make a citation ready.

**Proposed correction**: An unsaved alternative to recorded information,
accompanied by a reason or source evidence. A proposal does not change what the
library uses, even when its evidence appears convincing.
_Avoid_: Provisional annotation, saved correction.

**Accepted correction**: A proposed correction selected for a final save. It
remains unsaved and does not yet change the library's recorded information.
_Avoid_: Saved correction, verified correction.

**Saved correction**: A change explicitly saved into the library's recorded
information. It can remain provisional while its evidence awaits verification.

**Automatic correction**: A correction saved by authorized intake after its
evidence passes the automatic eligibility rules. It is provisional assistant
work, not a person's acceptance or verification. It can be undone without
overwriting later edits.

**Review decision**: A person's choice about a suggested correction or an
unanswered question. Accepting, rejecting, keeping current information, or
deferring an item does not by itself verify metadata. Keeping current
information closes the question without asserting that the current value is
correct or that an unknown value is absent.

**Deferred question**: An unanswered question set aside for later. It remains
outstanding and can be resumed without starting a new AI review.

**Investigation lead**: A source location or external record that may help
answer a review question. A lead is not supporting evidence until its relevance,
edition, and scope have been checked.

**Verification**: A person's explicit confirmation that identified evidence
supports a particular value, role, edition, and correction scope. Accepting a
suggestion does not by itself verify it or other fields.

**Golden query set**: A private collection of real research questions and
checked relevance judgments used to measure retrieval engines consistently. It
stays inside local library state and never enters public repositories or test
fixtures.

**Relevance judgment**: A person's explicit decision on whether an indexed
passage answers a golden-set question, or whether the library has no supporting
holding. Candidate passages pooled by search engines remain provisional until
reviewed and approved.

**Direct match**: A search result whose indexed source text, heading, or
recorded credit directly matches the wording of a query and satisfies
applicable coverage limits. Ranking or reranking a semantic-only candidate
never turns it into a direct match.

**Possible connection**: A search lead suggested by partial wording overlap,
vocabulary relationships, or semantic similarity rather than direct wording
support. Even when ranked highly, it is a suggestion to inspect in context,
not evidence that a source makes the query's argument.
