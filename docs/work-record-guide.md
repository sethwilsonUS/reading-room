# Guide to Project Work Records and Record Packets

A **Project work record** is an append-only account of how a paper, workshop, or lesson was produced. It puts the author's own reading, notes, quotation checks, and editorial decisions first, followed by any AI assistance that was recorded or logged.

It is evidence of diligence, not surveillance and not proof that AI was never used.

For technical format details and trust boundaries, see [Record packet format](work-record-bundle-format.md), [the glossary](../GLOSSARY.md), and [Known limitations](limitations.md).

## For students

### Your privacy and your control

Your stored **Project work record** stays in private storage on your own computer (inside `.library/work-records/`). Exported reports and **Record packets** are saved wherever you choose—such as your browser downloads folder or the path you pass to `--output` or `--output-dir`—so save them in a private, non-synced folder if you do not want a cloud-synced or shared folder to copy them. The Reading Room itself never uploads, syncs, or sends your work record, reports, or **Record packets**; sharing happens only when you choose to send an export yourself.

Only if you explicitly turn on and invoke an optional cloud AI feature—such as an in-app **Assistant chat**, the project-context tool that shares author-confirmed **Work notes**, or a **Check & Proofread Studio** AI proofreading pass—does the checked prompt, confirmed note, or draft text for that specific request leave your computer to your configured AI provider (with matched wording from indexed **Local only** sources withheld locally before sending).

Sharing a **Record stamp** (labeled **work record reference** in the app) reveals none of your notes, book titles, project titles, drafts, or chat transcripts. It shares only an opaque record tag (`rec=`, which lets a reader tell whether two stamps came from the same work record), the sequence number (`seq=`), the SHA-256 verification code (`sha256=`), and the UTC time (`utc=`).

### Assistive technology is not generative AI

Tools that support reading, access, or writing without generating content are **assistive technology**, not generative AI assistance. That includes:

- **Read-aloud** (text-to-speech)
- **On-device text recognition (OCR)** on scanned pages
- **Screen readers** and **screen magnification**
- **Speech-to-text** dictation of your own words

These tools are never counted as AI assistance in a **Ready-to-submit check** or in disclosure drafts. Your AI disclosure never needs to name a disability, diagnosis, or accommodation. An optional, neutral assistive-technology sentence is off by default and appears in a disclosure draft only if you choose to turn it on for a Project.

### Keeping a Project work record as you work

**Course projects** turn the **Project work record** on automatically. Standalone **Projects** ask whether you want to keep a work record (off by default) and can turn recording on or pause it at any time under **Courses & projects** or from the terminal:

```sh
./bin/library work-record enable PROJECT_ID --json
```

As you research, draft in your preferred editor (such as Google Docs or Word), and revise, record your own work alongside any AI assistance:

1. **Reading, selections, and quotation verifications:** In an enabled Project, explicitly mark finished sections read (`mark-read`), save source selections (`create-selection`), and verify quotations (`verify-quotation`). Passive page views are never logged as reading.
2. **Work notes for work outside the app:** Record reading, drafting, research, or discussion notes (`add-note`). If you dictate a **Work note** through a local agent (`--agent-name`), it stays provisional under AI assistance until you explicitly confirm (`confirm-note`), edit, or dismiss it.
3. **Native Assistant chats (Project chats recorded live, plus linked Course and Private chats):** When you turn on the optional in-app AI assistant on your own API key, **Project chats** inside an enabled Project append every prompt, library tool step, policy refusal, and reply to the work record as it happens—including provider, model, level (**Everyday** or **Careful**), and instruction version. **Edit and resend** and **Regenerate** add new branch turns without rewriting or erasing earlier ones. There is no off-the-record mode inside a Project; use **Private chat** outside any Project for personal conversations that do not belong in a work record.
   - **Course chats and whole-chat linking:** Before you start a specific paper, you can open a **Course chat** inside a Course for ideation under that course's AI policy and retention window (unlinked Course chats stay protected from deletion until the course's retention date passes). Later, you can attach an earlier **Course chat** or **Private chat** to a Project using **Start a project from this chat** or **Link to a project…**. Linking always attaches the **whole chat**—individual turns can never be cherry-picked—and preserves every original turn timestamp alongside the link date.
   - **In-app library research tools, Passage pointers, and suggested selections:** Inside chat, the assistant can search your local library (exact search by default), inspect book contents and Scripture references, draft Chicago 18 citations with verification warnings (never including personal Bookshare reader links, with **Send to Zotero** or CSL-JSON export), read this Project's saved selections and author-confirmed **Work notes**, and pause at your configured tool-step cap to ask whether to continue, answer now, or stop. For sources marked **Local only**, the assistant receives only an opaque **Passage pointer** (title, creator, structural heading, citation locator, and handle such as `pp_...`) with **zero source wording** so you can open and read the passage locally. The assistant never creates a Selection directly: when it calls `suggest_selection`, you preview the exact wording locally (even for **Local only** sources) and confirm or dismiss it yourself—confirmed selections are recorded as yours with provenance `"suggested by the assistant, accepted by the author"`.
   - **Activity rules vs. tool rules:** Course and Project policies include four chat-activity rules (**Brainstorming and Q&A**, **Outlining**, **Feedback on your draft**, and **Writing text for your paper**; Course projects default to no outlining and no writing paper text). Activity rules are labeled honestly as **Instruction the assistant follows**; structured declines are recorded as policy refusals and every turn is recorded either way. Tool rules such as `forbid_all_ai`, `forbid_proofreading`, `forbid_search`, `forbid_semantic_search`, `forbid_reading`, `forbid_contents`, and `forbid_citation_drafting` are **Enforced in code**.
4. **Check & Proofread Studio (for exported drafts):** Open **Check & Proofread Studio** from your Project page to bring in an exported `.docx`, `.md`, or `.txt` draft. The Studio runs local quotation and footnote bibliographic-fact checks, saves a private **Draft snapshot**, and offers an optional in-app **Proofread with AI** pass at the **Careful** level (with Chicago 18 reviewable style notes—never silent rewrites). Before anything leaves your computer, matched quotations from indexed **Local only** sources are replaced with placeholders (`[Quotation 1, kept on this computer]`) with no "send anyway" bypass and restored locally afterward. You review proposals one at a time (**Accept**, **Reject**, **I'll rewrite it**, or **Mark note reviewed**) and reconcile your revised export locally so your editorial decisions stay recorded. Power users can also run the same snapshot, proposal, and reconciliation workflow with an external local agent over the Agent CLI (`snapshot-draft`, `record-proofread`, `reconcile-proofread`, `confirm-proofread`).
5. **External tools, Evidence attachments, and Manual AI entries:** Attach outlines or external chat exports (`attach-evidence`) as unchanged files (`process_evidence` for your own work, or `external_chat` for outside chats), import whole supported Antigravity or Codex transcripts (`import-conversation`) without silent excerpts, or log an uncaptured tool session with `add-manual`.

```sh
./bin/library work-record mark-read PROJECT_ID --unit UNIT_ID --note 'Read closely for seminar.' --json
./bin/library work-record add-note PROJECT_ID --category reading --date 2026-12-01 --source 'Bookshare Web Reader' --text 'Compared sections 1 and 2.' --json
./bin/library work-record add-note PROJECT_ID --agent-name codex --category drafting --date 2026-12-01 --source 'Outline notebook' --text 'Pending note dictated during outline session.' --json
./bin/library work-record confirm-note PROJECT_ID --note-id NOTE_ID --json
./bin/library work-record attach-evidence PROJECT_ID --file /path/to/outline.md --kind process_evidence --source 'Working outline' --date 2026-12-01 --json
./bin/library work-record import-conversation --file /path/to/transcript_full.jsonl --project PROJECT_ID --json
./bin/library work-record add-manual PROJECT_ID --date 2026-12-01 --tool 'Web assistant' --description 'Checked paragraph transitions.' --json
```

### Visible export redactions

If an entry, chat turn, or `.md`/`.txt` attachment contains a personal detail you should keep private—such as a family reminder or health note unrelated to coursework—record a visible export redaction before exporting. A global redaction (`--export-scope all`, the default) applies to every export:

```sh
./bin/library work-record redact PROJECT_ID --entry ENTRY_ID --field details.description --start 0 --end 14 --reason 'Personal detail' --export-scope all --json
```

To hide a detail only for a specific audience—such as an instructor copy—pass a named scope instead (for example, `--export-scope instructor-share`), and make sure you select that matching export scope when saving the **Record packet**.

Export redaction never alters or deletes the original entry or archived file in your private record. In an exported **Record packet**, redacted items are withheld and replaced by their SHA-256 hashes and the visible notice `"present in the record; content withheld in this bundle; not checkable here"`. Because the integrity links stay intact, a verifier can still check every unredacted entry around each redacted gap.

### Walking through Finish and submit

When your draft is nearly ready, open **Finish and submit** from your Project page. Your progress saves locally so you can leave and come back anytime. The checklist follows five steps in order:

1. **Ready-to-submit check:** Checks quotations, citation locators, and footnote bibliographic facts in your `.docx`, `.md`, or `.txt` draft against your library, lists any undecided proofreading suggestions or unconfirmed agent-dictated **Work notes**, and summarizes recorded **Assistant chats**. It is a soft check and never blocks sealing or exporting. You can run the same check from the terminal:

   ```sh
   ./bin/library work-record ready-to-submit-check --project PROJECT_ID --draft /path/to/final.docx
   ```

2. **AI disclosure (local template, no AI call):** Fills a plain-language disclosure draft locally from your recorded project facts—opening with your own work first, then summarizing recorded AI assistance (activities used, Assistant chats, providers/models/levels, and proofreading edits accepted, rewritten, or rejected), and stating the limits of what the record covers. Review and edit the wording yourself (use **Select disclosure text** for Speak Selection or on-device **Read disclosure aloud**), then save your final wording.
3. **Protect your record's timing with a Record stamp (optional):** A hash chain shows entry order, but on its own it cannot prove when entries were created. Taking a pre-seal **Record stamp** creates a single line—`Work record reference: RRFP1 ...`—that protects you if timing is ever questioned, while instructors need do nothing unless they choose to check it later. Paste that one line at the end of the AI disclosure inside your paper before exporting your final `.docx` or `.pdf` (so your course submission system's clock anchors it), or choose **Email it to yourself** (an offline `mailto:` draft with zero network calls from Reading Room). You can also take a stamp at earlier milestones (such as after finishing your outline) from the Project page or terminal:

   ```sh
   ./bin/library work-record stamp PROJECT_ID --note 'Paper 1 AI disclosure'
   ```

4. **Seal the file you're turning in (Submission seal):** Select the exact exported `.docx` or `.pdf` you plan to upload (or seal without a file if your assignment has no uploaded document). Reading Room records a **Submission seal** with your finalized disclosure and the file's SHA-256 fingerprint, reminding you: *"Upload this exact file. If you change it, seal it again."*
5. **Save the Record packet:** Export a self-contained `.zip` **Record packet** containing the readable report (`index.html` and `index.md`), a plain-language `how-to-check.html` companion page, `manifest.json`, unredacted attachments, and your sealed submission copy. If you recorded any scope-specific redactions (such as `instructor-share`), select that matching export scope before exporting—the default (**All exports (global redactions only)**) applies only global redactions—and inspect the exported report before sharing it. Keep the packet on your computer and share it only if an instructor asks to see your process; if you share it, you can also download the standalone offline verifier (`work-record-verifier.html`) separately so the **Record packet** itself stays completely free of scripts.

From the terminal, Steps 4 and 5 use:

```sh
./bin/library work-record seal-submission PROJECT_ID --file /path/to/final.docx --disclosure 'Finalized AI disclosure statement.' --json
./bin/library work-record export-packet PROJECT_ID --export-scope instructor-share --output record-packet.zip --json
./bin/library work-record verify-packet record-packet.zip --json
```

To confirm append-only continuity against a **Record stamp** you saved earlier, add `--against 'RRFP1 ...'` with your saved stamp string. (Legacy aliases `fingerprint`, `pre-submission-check`, `export-bundle`, and `verify-bundle` remain supported.)

### What a work record cannot prove

> A valid Record packet shows that its unredacted entries and included files match their recorded integrity checks—and, when matched against a previously shared Record stamp (work record reference), that the stamped entries existed in that state by the time the stamp was shared and still start this record. It does not prove that no AI was used outside the record, where ideas originated, that the record is complete, that entries added after a shared Record stamp were never replaced, or (without an externally timestamped Record stamp) when the record was created or that the entire record was not rebuilt from scratch.

## For instructors

### What a Record packet shows

A **Record packet** is a self-contained folder (or `.zip` archive) that you can read and verify offline in any web browser without installing Python or the Reading Room. It does not judge writing quality or assign grades. It brings together seven kinds of recorded process evidence:

1. **The author's own work first:** Part 1 opens with the author's reading, saved selections, quotation verifications, confirmed **Work notes**, draft snapshots, editorial decisions, and process-evidence attachments before summarizing AI assistance.
2. **Native Assistant chats and external AI assistance:** Complete live-recorded in-app **Project chats**—preserving every **Edit and resend** or **Regenerate** branch, every structured activity-rule decline, wording-free library research tool steps and **Passage pointers**, and assistant-suggested selections confirmed by the author (`"suggested by the assistant, accepted by the author"`)—plus any earlier **Course chats** or **Private chats** linked **whole** after the fact (clearly labeled with both original turn timestamps and link date), alongside any attributed Agent CLI actions, whole imported external conversations, external chat attachments, and author-attested **Manual AI entries**.
3. **Quotation and citation checks:** Local comparisons of draft quotations, citation locators, and footnote bibliographic facts against copies in the author's library (plus any reason-carrying acknowledgments; sources outside the library are marked as not checked rather than passing).
4. **Editorial decisions on AI revisions:** Reconciled proofreading passes—whether from the in-app **Check & Proofread Studio** or an external bring-your-own-agent pass—showing each proposed mechanics edit as accepted (`adopted`), `rewritten`, `rejected`, or `ambiguous`, kept separate from reviewable style and substantive notes.
5. **Order and integrity of entries and files:** Recorded entries, archived attachments, and sealed submission copies are linked by SHA-256 integrity checks so altering, deleting, or reordering unredacted items causes verification to fail. Note that `index.html`, `index.md`, and `how-to-check.html` are rendered when the packet is exported and verified against `manifest.files` rather than hashed inside `chain.entries`: a passing file check confirms those pages match the supplied manifest and safety rules, while Part 2 and `manifest.json` expose the underlying chained entries directly.
6. **Independent timing from a shared Record stamp:** A student's paper disclosure may end with a single line such as `Work record reference: RRFP1 ...` (or the student may have emailed it to themselves). **Instructors need do nothing with that line** unless a question about process or timing ever comes up; if you do check it against the **Record packet**, a match shows that the stamped entries existed in that exact state by the time the paper or email was timestamped.
7. **Visible limits and any withheld gaps:** Every exported packet includes the fixed statement of what a work record cannot prove and marks any redacted entries or attachments explicitly.

### Privacy and assistive technology

- **Author-controlled sharing:** A student's **Project work record** stays on the student's own computer unless the student chooses to export and share a **Record packet**.
- **Visible, recorded redactions:** If a student withheld personal details for export, those items are never silently removed. They stay in the record's sequence with their SHA-256 hashes and a visible notice (`"present in the record; content withheld in this bundle; not checkable here"` in the manifest, shown in the verifier as `"present in the record; content withheld in this Record packet; not checkable here"`).
- **Assistive technology:** Reading, access, and authoring-support tools—**read-aloud**, **on-device text recognition (OCR)**, **screen readers**, **magnification**, and **speech-to-text of the author's own words**—are never counted as generative AI assistance. A student's AI disclosure never needs to name a disability, diagnosis, or accommodation.

### The two-minute review path

1. **Read the one-page Hybrid Process Summary:** Unzip the `.zip` archive first, open `index.md` as plain text, and read Part 1—the author's own work first, compact recorded AI tallies (including the latest path of any native **Assistant chats** and proofreading edit counts), and the finalized AI disclosure statement. The folder also includes a brief plain-language `how-to-check.html` page. For an unfamiliar packet, wait to open `index.html` or `how-to-check.html` in a browser until Step 2 verifies that both files contain zero scripts and zero external URLs.
2. **Open the no-install verifier page and pick the Record packet folder:** Open [`examples/work-record-verifier.html`](../examples/work-record-verifier.html) (or the copy downloaded separately from Reading Room) directly in Safari, Chrome, or Firefox (`file://` — zero installation and zero network access). Choose or drag-and-drop the unzipped **Record packet** folder containing `manifest.json`. Once verification passes, `index.html` and `how-to-check.html` are confirmed script-free and safe to open in your browser.
3. **Optionally paste the work record reference (Record stamp) from the paper's AI disclosure:** If the student's paper ends its AI disclosure with `Work record reference: RRFP1 ...` (or the student shared a stamp by email), paste the `RRFP1 ...` string into the optional **Record stamp (work record reference)** box and choose **Verify Record packet** to check append-only continuity since that moment.
4. **Open the Evidence Appendix only if a question remains:** Part 2 of `index.md` (or verified `index.html`) holds the complete chronological evidence—Submission seal metadata, Ready-to-submit check and quotation/footnote details, Studio and external proofreading diffs and author decisions, confirmed Work notes, Evidence attachments, full native **Assistant chats** (including linked-after-the-fact Course or Private chats with preserved original timestamps, wording-free research tool steps and Passage pointers, every edited prompt, regenerated reply, and activity-rule decline), imported conversations, and every chronological entry.

### Reading the verifier's verdicts and causes

Both [`examples/work-record-verifier.html`](../examples/work-record-verifier.html) and `./bin/library work-record verify-packet` report the same seven sections in plain language (with SHA-256 hashes and technical diagnostics tucked inside collapsible **Technical details**):

1. **Overall result:**
   - `PASS`: The record integrity checks, all included files (`index.html`, `index.md`, optional `how-to-check.html`, unredacted attachments, and any sealed submitted copy), HTML safety rules, seals, and any pasted **Record stamp** all verified cleanly. (When visible redactions exist, the headline states plainly how many redacted items were withheld and not checkable here.)
   - `PASS (manifest and record only — included files not checked)`: Appears only in manifest-only checks where included file bytes were not supplied; always verify the full unzipped folder or `.zip` so file contents are checked.
   - `FAIL`: At least one check failed; every failure lists its plain-language cause below.
2. **Record integrity:**
   - `PASS`: Every entry from `#1` through the head verified intact.
   - `PASS (with redacted gaps)`: Every unredacted entry and every integrity link across visibly redacted entries verified intact.
   - `FAIL`: An entry, integrity link, chat branch reference, or checkpoint broke.
3. **Seal and submitted file:**
   - `PASS`: The sealed `.docx` or `.pdf` copy in `submitted/` matches its recorded SHA-256 hash and size (or the seal explicitly recorded `no_file_attached`). `PASS (metadata only)` appears only when file bytes were not supplied.
   - `WITHHELD`: The Submission seal was visibly redacted for export (`not checkable here`).
   - `No Submission seal is recorded in this Record packet (not in this Record packet)`: No seal entry exists in the packet.
   - `FAIL`: The sealed file or seal metadata is missing or altered.
4. **Each attachment:**
   - `PASS`: The included attachment matches its recorded SHA-256 hash and byte size (`PASS (metadata only)` if file bytes were not supplied).
   - `WITHHELD`: The attachment was visibly redacted for export and omitted from `attachments/`.
   - `FAIL`: The attachment is missing or altered.
5. **Optional pasted Record stamp:**
   - Not supplied: Notes that no **Record stamp** was provided, so continuity against an externally shared timestamp was not checked.
   - `PASS`: Clean append-only match (`Append-only since sequence #N ...; K entries added since then`).
   - `PASS (across N redacted gap(s))`: The recorded digest and integrity links match at sequence `#N`, qualified because `N` redacted entries sit at or before `#N` whose payloads were withheld and cannot be recomputed from the packet alone.
   - `FAIL`: The stamp belongs to another record, its sequence is missing, or the record was rebuilt or altered.
6. **What could not be checked:** Lists every redacted entry or attachment (`present in the record; content withheld in this Record packet; not checkable here`), any missing file, or a note when no external **Record stamp** was supplied.
7. **What this Record packet cannot prove:** Always displays the fixed limitations statement below.

Whenever a check fails (or an item is withheld or absent), the verifier names one of four plain-language causes:

- **`altered`:** An entry, manifest field, HTML safety rule, or included file does not match its recorded integrity check or schema (also reported with issue code `source_record_tampered` if the source record itself failed integrity checks at export and withheld its content).
- **`missing`:** A required file (`manifest.json`, `index.html`, `index.md`, an unredacted attachment, or a sealed submitted copy) or a stamped sequence number is absent from the Record packet.
- **`rebuilt`:** A valid-looking record exists, but its digest at a pasted **Record stamp** sequence does not match the stamp shared earlier—meaning the record was rebuilt or altered after that stamp was shared.
- **`not in this Record packet`** (wire cause **`not in this bundle`** in JSON output): Either a pasted **Record stamp** belongs to a different work record, no Submission seal is present, or an entry/attachment was visibly redacted for export.

### What a work record cannot prove

> A valid Record packet shows that its unredacted entries and included files match their recorded integrity checks—and, when matched against a previously shared Record stamp (work record reference), that the stamped entries existed in that state by the time the stamp was shared and still start this record. It does not prove that no AI was used outside the record, where ideas originated, that the record is complete, that entries added after a shared Record stamp were never replaced, or (without an externally timestamped Record stamp) when the record was created or that the entire record was not rebuilt from scratch.

## Try the synthetic sample Record packet

This repository includes a 100% synthetic sample **Record packet** built from wholly invented sources (*The River and the Thread* and a **Local only** demonstration copy of *Harbor Guide*), invented confirmed **Work notes**, an assistive read-aloud session, an earlier **Course chat** linked whole after the fact with its original timestamps preserved, a live-recorded native **Project Assistant chat** (with an Outlining activity-rule decline quoting the Course syllabus AI statement, in-app library research tools returning a wording-free **Passage pointer** for the **Local only** source, an assistant-suggested selection confirmed locally by the author, a Chicago 18 citation draft, and a **Regenerate** branch), a **Check & Proofread Studio** quotation/footnote check and Careful-level proofreading pass (with one withheld **Local only** quotation, a Chicago 18 style note, and accepted/rewritten/rejected editorial decisions), a **Ready-to-submit check**, two visible export redactions (one Manual AI entry span and one external chat attachment), an earlier milestone **Record stamp**, a pre-seal `Work record reference` pasted into the finalized AI disclosure, and a **Submission seal**:

- Sample report: [`examples/work-record-sample-packet/index.html`](../examples/work-record-sample-packet/index.html) (and [`index.md`](../examples/work-record-sample-packet/index.md))
- Companion check guide inside packet: [`examples/work-record-sample-packet/how-to-check.html`](../examples/work-record-sample-packet/how-to-check.html)
- Packet manifest: [`examples/work-record-sample-packet/manifest.json`](../examples/work-record-sample-packet/manifest.json)
- No-install browser verifier: [`examples/work-record-verifier.html`](../examples/work-record-verifier.html)

To try the checked-in sample **Record packet** in your browser without installing anything:

1. Open [`examples/work-record-verifier.html`](../examples/work-record-verifier.html) locally in Safari, Chrome, or Firefox.
2. Select the `examples/work-record-sample-packet` folder.
3. Optionally paste either sample **Record stamp** below:
   - Earlier milestone Record stamp (before redactions — clean append-only `PASS`):
     `RRFP1 rec=7548d8121ffeab2a seq=9 sha256=031587290e305ac2b71fc784d7ed63f71d60fc07191cb88bb96fb8ff7ca11a40 utc=2026-12-07T20:16:34Z`
   - Paper AI disclosure work record reference (taken right before sealing — qualified `PASS` across 1 redacted gap):
     `RRFP1 rec=7548d8121ffeab2a seq=48 sha256=bf23eb106849e7e5196d574c32b9598fd85601fe0b905a8bf0aa738d4c853a16 utc=2026-12-07T20:16:36Z`

To verify the checked-in sample **Record packet** from the terminal:

```sh
./bin/library work-record verify-packet examples/work-record-sample-packet --against 'RRFP1 rec=7548d8121ffeab2a seq=9 sha256=031587290e305ac2b71fc784d7ed63f71d60fc07191cb88bb96fb8ff7ca11a40 utc=2026-12-07T20:16:34Z' --json
```

To generate a fresh synthetic sample **Record packet** and a deliberately tampered copy in a temporary folder (zero network calls, zero Keychain access, and zero reads from any real library):

```sh
./bin/library work-record sample-packet --output-dir /tmp/work-record-sample --tampered-dir /tmp/work-record-sample-tampered
./bin/library work-record verify-packet /tmp/work-record-sample-tampered
```

Or make a fresh one-line tampered copy directly from the checked-in sample **Record packet** without modifying the repository:

```sh
d="$(mktemp -d)/sample-tampered" && cp -R examples/work-record-sample-packet "$d" && .venv/bin/python -c "import json, sys; from pathlib import Path; p=Path(sys.argv[1])/'manifest.json'; obj=json.loads(p.read_text(encoding='utf-8')); obj['chain']['entries'][0]['entry']['summary']+=' (tampered)'; p.write_text(json.dumps(obj,indent=2,ensure_ascii=False)+'\n',encoding='utf-8')" "$d" && ./bin/library work-record verify-packet "$d"
```

Opening that new `sample-tampered` folder in `examples/work-record-verifier.html` or running `verify-packet` immediately reports `FAIL` with cause `altered` because entry `#1`'s SHA-256 integrity hash no longer matches its tampered summary.
