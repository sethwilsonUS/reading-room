# Guide to Project Work Records and Submission Bundles

A **Project work record** is an append-only record of how a paper, sermon, or lesson was produced. It puts the author's own reading, notes, quotation checks, and editorial decisions first, followed by any AI assistance that was recorded or logged.

It is evidence of diligence, not surveillance and not proof that AI was never used.

For exact technical rules, see [Work-record bundle format](work-record-bundle-format.md), [the glossary](../GLOSSARY.md), and [Known limitations](limitations.md).

## For students

### Your privacy and your control

Your Project work record stays in private storage on your own computer (inside `.library/work-records/`). Nothing is uploaded, synced, or shared unless you choose to export a report or submission bundle and send it yourself.

Sharing a **Record fingerprint** reveals none of your notes, book titles, project titles, or chat transcripts. It shares only an opaque record tag (`rec=`, which lets a recipient tell whether two fingerprints came from the same work record), the sequence number (`seq=`), the head SHA-256 hash (`sha256=`), and the UTC timestamp (`utc=`).

### Assistive technology is not generative AI

Reading, access, and authoring-support tools are **assistive technology**, not generative AI assistance. That includes:

- **Read-aloud** (text-to-speech)
- **On-device text recognition (OCR)** on scanned pages
- **Screen readers** and **screen magnification**
- **Speech-to-text** dictation of your own words

These tools are never counted as AI assistance in pre-submission checks or disclosure drafts. Your AI disclosure never needs to name a disability, diagnosis, or accommodation. An optional, neutral assistive-technology sentence is off by default and appears in a disclosure draft only if you choose to enable it for a Project.

### Keeping a Project work record as you work

**Course projects** turn the Project work record on automatically. Standalone **Projects** and **Series** start with recording off and can enable it at any time in **Courses & projects** or from the terminal:

```sh
./bin/library work-record enable PROJECT_ID --json
```

As you research and draft, record your own work alongside any AI assistance:

1. **Reading, selections, and quotation checks:** In an enabled Project, mark finished sections read (`mark-read`), save source selections (`create-selection`), and record verified quotations (`verify-quotation`).
2. **Work notes for off-app reading and drafting:** Record reading, drafting, research, or discussion notes (`add-note`). If you dictate a Work note through a local agent (`--agent-name`), it stays in a pending state under AI assistance until you confirm (`confirm-note`), edit, or dismiss it.
3. **Evidence attachments:** Attach outlines, handwritten scan notes, or exported external chats (`attach-evidence`) as unchanged files (`process_evidence` for your own work, or `external_chat` for outside AI chats).
4. **Linked agent conversations and manual AI entries:** Import whole supported Antigravity or Codex transcripts (`import-conversation`) without silent excerpts, or log an uncaptured web assistant session with `add-manual`.
5. **Local proofreading passes:** Snapshot your exported `.docx`, `.md`, or `.txt` draft (`snapshot-draft`), let your chosen local agent record proposed mechanics edits and comments (`record-proofread`), compare against your revised draft (`reconcile-proofread`), and confirm your decisions (`confirm-proofread`).

```sh
./bin/library work-record mark-read PROJECT_ID --unit UNIT_ID --note 'Read closely for seminar.' --json
./bin/library work-record add-note PROJECT_ID --category reading --date 2026-12-01 --source 'Bookshare Web Reader' --text 'Compared sections 1 and 2.' --json
./bin/library work-record add-note PROJECT_ID --agent-name codex --category drafting --date 2026-12-01 --source 'Outline notebook' --text 'Pending note dictated during outline session.' --json
./bin/library work-record confirm-note PROJECT_ID --note-id NOTE_ID --json
./bin/library work-record attach-evidence PROJECT_ID --file /path/to/outline.md --kind process_evidence --source 'Working outline' --date 2026-12-01 --json
./bin/library work-record import-conversation --file /path/to/transcript_full.jsonl --project PROJECT_ID --json
./bin/library work-record add-manual PROJECT_ID --date 2026-12-01 --tool 'Web assistant' --description 'Checked paragraph transitions.' --json
```

### When and why to share a Record fingerprint

A hash chain can show the order of entries, but on its own it cannot prove when entries were created. Independent timing comes from pasting a **Record fingerprint** into a system that already has its own clock—such as a learning-management-system (LMS) submission comment, a milestone check-in, or an email to yourself.

Generate a single-line `RRFP1` fingerprint from the Project page or with:

```sh
./bin/library work-record fingerprint PROJECT_ID --note 'Milestone 1 outline complete'
```

Sharing a fingerprint at key milestones (such as after finishing your outline and again right after sealing your final paper) shows that the fingerprinted prefix existed in that state by the external timestamp.

### Running the pre-submission check

Before you turn in a `.docx`, `.md`, or `.txt` draft, run the pre-submission check from the Project page or in the terminal:

```sh
./bin/library work-record pre-submission-check --project PROJECT_ID --draft /path/to/final.docx
```

The check reviews draft quotations and citation locators (body and footnotes), reconciled proofreading edits (`adopted`, `rejected`, `rewritten`, `ambiguous`), unconfirmed agent-dictated Work notes, and missing chat or evidence links, then builds an editable 2–4 sentence AI disclosure draft that echoes any explicit Course AI-use level wording verbatim. It is a soft check and never blocks sealing or exporting.

### Visible export redactions

If a Work note, entry field, conversation turn, or `.md`/`.txt` attachment contains a personal detail you should keep private, record a visible export redaction before exporting:

```sh
./bin/library work-record redact PROJECT_ID --entry ENTRY_ID --field details.description --start 0 --end 14 --reason 'Personal detail' --export-scope instructor-share --json
```

Export redaction never edits or deletes the original entry or file in your private record. In the exported bundle, redacted items are withheld and replaced by their SHA-256 hashes and a visible placeholder: `"present in the record; content withheld in this bundle; not checkable here"`. Because the hash links stay intact, a verifier can still check the unredacted chain around each redacted gap.

### Sealing and exporting a submission bundle

When your paper is ready, seal the submitted `.docx` or `.pdf` copy (or pass `--no-file` if you are sealing without an attached file) together with your finalized AI disclosure statement, then export and verify your bundle:

```sh
./bin/library work-record seal-submission PROJECT_ID --file /path/to/final.docx --disclosure 'Finalized AI disclosure statement.' --json
./bin/library work-record export-bundle PROJECT_ID --export-scope instructor-share --output submission-bundle.zip --json
./bin/library work-record verify-bundle submission-bundle.zip --json
```

To also confirm append-only continuity against a fingerprint you saved earlier, add `--against 'RRFP1 ...'` using your own pasted fingerprint. `seal-submission` prints a post-seal **Record fingerprint** right away so you can paste it into your LMS submission comment. Keep your exported `.zip` (or unzipped bundle folder) ready to share if an instructor asks to see your process.

### What a work record cannot prove

> A valid bundle shows that its unredacted entries and bundled files match their recorded SHA-256 hashes and chain links—and, when matched against a previously shared Record fingerprint, that the fingerprinted prefix existed in that state by the time it was shared and still anchors this chain. It does not prove that no AI was used outside the record, where ideas originated, that the record is complete, that entries appended after a shared Record fingerprint were never replaced, or (without an externally timestamped Record fingerprint) when the record was created or that the entire chain was not rebuilt from scratch.

## For instructors

### What a submission bundle shows

A submission bundle is a self-contained folder (or `.zip` archive) that you can inspect offline in any browser without installing Python or Reading Room. It does not evaluate writing quality or assign grades. Instead, it brings together seven kinds of process evidence:

1. **The author's own work first:** Part 1 opens with the author's reading, source selections, verified quotations, confirmed **Work notes**, and process evidence attachments before summarizing AI activity.
2. **AI assistance from any tool:** Attributed Agent CLI lookups, complete unexcerpted imported agent conversations, external chat **Evidence attachments**, and author-attested **Manual AI entries** for tools that left no importable log.
3. **Quotation checks:** Whether quotations and citation locators in the draft matched source copies in the author's library (plus any reason-carrying acknowledgments).
4. **Editorial decisions on AI edits:** Reconciled local proofreading passes showing each proposed edit as `adopted`, `rejected`, `rewritten`, or `ambiguous`, kept separate from substantive comments.
5. **Order and integrity of entries:** Every recorded entry and bundled attachment/submission file is SHA-256 hash-chained so altering, deleting, or reordering unredacted items fails verification. Note that `index.html` and `index.md` are rendered when the bundle is exported and checked against `manifest.files` rather than hashed inside `chain.entries`: a passing file check confirms those report bytes match the supplied manifest, not that the rendered summary text itself was independently fingerprinted.
6. **External time from shared Record fingerprints:** When a student shared an `RRFP1` fingerprint earlier (such as in an LMS submission comment or milestone email), matching it against the bundle shows that the chain up through that sequence existed in that state by that external timestamp.

### Privacy and assistive technology

- **Author-controlled sharing:** A student's Project work record stays on the student's own computer unless the student chooses to export and share a bundle.
- **Visible, recorded redactions:** If a student withheld personal details for export, those items are never silently omitted. They remain in the hash chain with their SHA-256 hashes and the notice `"present in the record; content withheld in this bundle; not checkable here"`.
- **Assistive technology:** Tools that support reading or writing without generating content—**read-aloud**, **on-device text recognition (OCR)**, **screen readers**, **magnification**, and **speech-to-text of the author's own words**—are never counted as generative AI assistance, and student disclosures never need to name a disability, diagnosis, or accommodation.

### The two-minute review path

1. **Read the one-page Hybrid Process Summary:** Unzip the `.zip` archive first, open `index.md` as plain text, and read Part 1—the author's own work, compact recorded AI tallies, and the finalized AI disclosure statement. For an unfamiliar bundle, wait to open `index.html` in a browser until Step 2 verifies that it has zero scripts and zero external URLs.
2. **Open the verifier and pick the unzipped bundle folder:** Open [`examples/work-record-verifier.html`](../examples/work-record-verifier.html) directly in Safari, Chrome, or Firefox (`file://`—zero installation and zero network access), then choose or drag-and-drop the unzipped bundle folder containing `manifest.json`. Once verification passes, `index.html` is safe to open in a browser if you prefer formatted HTML.
3. **Optionally paste the Record fingerprint the student shared earlier:** Paste the single-line `RRFP1 ...` fingerprint from the student's LMS comment or milestone email into the fingerprint field and click **Verify bundle** to check append-only continuity since that moment.
4. **Open the Full Evidence Appendix only if a question remains:** Part 2 of `index.md` (or verified `index.html`) provides the complete chronological evidence—submission seal metadata, pre-submission check details, proofreading diffs and editorial decisions, evidence attachments, full unexcerpted conversations, and the chained timeline entries (letting you inspect the underlying chain directly, since `index.html` and `index.md` are rendered at export rather than hashed inside `chain.entries`).

### Reading the verifier's seven sections and causes

Both [`examples/work-record-verifier.html`](../examples/work-record-verifier.html) and `./bin/library work-record verify-bundle` report the exact same seven sections:

1. **Overall result:** `PASS` when the chain, bundled files (confirming `index.html`, `index.md`, attachments, and submitted copies match `manifest.files` and safety rules), seals, attachments, and any supplied fingerprint verify cleanly; `FAIL` when any check breaks.
2. **Chain:** `PASS` when all entries verify from genesis to head; `PASS (with redacted gaps)` when unredacted entries and hash links verify across visible redacted entries; `FAIL` when an entry or link breaks.
3. **Seal and submitted file:** `PASS` when the sealed `.docx` or `.pdf` copy matches its recorded SHA-256 hash (or when the seal explicitly recorded `no_file_attached`), `WITHHELD` when the seal was redacted, `not in this bundle` when no seal was recorded, or `FAIL` if altered or missing.
4. **Each attachment:** `PASS` when the bundled attachment matches its recorded SHA-256 hash and byte size, `WITHHELD` when redacted, or `FAIL` if altered or missing.
5. **Optional pasted Record fingerprint:**
   - `PASS`: The fingerprinted sequence matches cleanly and shows how many entries were added append-only since then.
   - `PASS (across N redacted gap(s))`: The recorded digest and hash links match at the fingerprinted sequence, qualified because `N` redacted entries sit at or before that sequence with withheld payloads that cannot be recomputed from the bundle alone.
   - `FAIL`: The fingerprint does not match this record, its sequence is missing, or the chain was rebuilt or altered.
6. **What could not be checked:** Lists every redacted entry or attachment (`"present in the record; content withheld in this bundle; not checkable here"`), any missing file, or a note when no external fingerprint was supplied.
7. **What this bundle cannot prove:** The fixed limitations statement below.

Whenever verification fails (or an item is withheld), the verifier names one of four plain-language causes:

- **`altered`:** An entry, manifest field, `index.html` safety rule, or bundled file does not match its recorded SHA-256 hash or schema (also shown as `source_record_tampered` if the source record itself failed integrity checks at export and withheld its content).
- **`missing`:** A required bundle file (`manifest.json`, `index.html`, `index.md`, an unredacted attachment, or a sealed submitted copy) or a fingerprinted sequence number is absent from the bundle.
- **`rebuilt`:** A valid-looking chain exists, but its hash at a shared **Record fingerprint** sequence does not match the fingerprint the student shared earlier—meaning the chain was rebuilt or altered after that fingerprint was shared.
- **`not in this bundle`:** Either a pasted **Record fingerprint** belongs to a different work record, no Submission seal is present, or an entry/attachment was visibly redacted for export (`"present in the record; content withheld in this bundle; not checkable here"`).

### What a work record cannot prove

> A valid bundle shows that its unredacted entries and bundled files match their recorded SHA-256 hashes and chain links—and, when matched against a previously shared Record fingerprint, that the fingerprinted prefix existed in that state by the time it was shared and still anchors this chain. It does not prove that no AI was used outside the record, where ideas originated, that the record is complete, that entries appended after a shared Record fingerprint were never replaced, or (without an externally timestamped Record fingerprint) when the record was created or that the entire chain was not rebuilt from scratch.

## Try the synthetic sample bundle

This repository includes a 100% synthetic sample bundle built from invented sources (*The River and the Thread* and *Harbor Guide*), invented Work notes, an assistive read-aloud session, a linked synthetic conversation, a reconciled proofreading pass, a verified quotation check, two visible export redactions (one entry span and one external chat attachment), an earlier milestone Record fingerprint, and a Submission seal:

- Sample report: [`examples/work-record-sample-bundle/index.html`](../examples/work-record-sample-bundle/index.html) (and [`index.md`](../examples/work-record-sample-bundle/index.md))
- Bundle manifest: [`examples/work-record-sample-bundle/manifest.json`](../examples/work-record-sample-bundle/manifest.json)
- No-install browser verifier: [`examples/work-record-verifier.html`](../examples/work-record-verifier.html)

To try the checked-in sample bundle in the browser verifier:

1. Open [`examples/work-record-verifier.html`](../examples/work-record-verifier.html) locally in your browser.
2. Select the `examples/work-record-sample-bundle` folder.
3. Optionally paste either sample **Record fingerprint** below:
   - Earlier milestone fingerprint (before redactions, clean append-only):
     `RRFP1 rec=9a3afd9790810239 seq=9 sha256=20516dcf1b81d453dac56145d541b4fef6e22ed69f24b4a7aab3cb827f4522c8 utc=2026-12-06T11:10:37Z`
   - Post-seal fingerprint (crosses one redacted entry gap, showing qualified continuity):
     `RRFP1 rec=9a3afd9790810239 seq=25 sha256=630d127bd11c2b8e003de7f6e76f55fc7dcefa37d632b30ba884e7844836bb9f utc=2026-12-06T11:10:38Z`

To verify the checked-in sample bundle from the terminal:

```sh
./bin/library work-record verify-bundle examples/work-record-sample-bundle --against 'RRFP1 rec=9a3afd9790810239 seq=9 sha256=20516dcf1b81d453dac56145d541b4fef6e22ed69f24b4a7aab3cb827f4522c8 utc=2026-12-06T11:10:37Z' --json
```

To generate a fresh synthetic sample bundle and a deliberately tampered copy in a temporary folder:

```sh
./bin/library work-record sample-bundle --output-dir /tmp/work-record-sample --tampered-dir /tmp/work-record-sample-tampered
./bin/library work-record verify-bundle /tmp/work-record-sample-tampered
```

Or make a fresh one-line tampered copy directly from the checked-in sample bundle without modifying the repository:

```sh
d="$(mktemp -d)/sample-tampered" && cp -R examples/work-record-sample-bundle "$d" && .venv/bin/python -c "import json, sys; from pathlib import Path; p=Path(sys.argv[1])/'manifest.json'; obj=json.loads(p.read_text(encoding='utf-8')); obj['chain']['entries'][0]['entry']['summary']+=' (tampered)'; p.write_text(json.dumps(obj,indent=2,ensure_ascii=False)+'\n',encoding='utf-8')" "$d" && ./bin/library work-record verify-bundle "$d"
```

Opening that new `sample-tampered` folder in `examples/work-record-verifier.html` or running `verify-bundle` immediately reports `FAIL` with cause `altered` because entry #1's SHA-256 content hash no longer matches its tampered summary.
