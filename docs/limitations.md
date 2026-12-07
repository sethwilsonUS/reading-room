# Support and known limitations

This is a source-installed macOS technical preview, maintained as a personal project. The [release record](release.md) distinguishes automated results from manual verification. There is no response-time guarantee or claim that every source package renders perfectly.

## Supported scope

- Guided macOS installation via `scripts/install.sh` uses `uv` to fetch pinned Python 3.12 (avoiding source builds such as Python 3.15's `numkong`) and installs SHA-256-verified prebuilt web-interface assets from GitHub Releases so end users never need Node.js or Xcode Command Line Tools. Developer source builds support Python 3.12–3.15 and Node.js 22.22.2+ within 22.x, 24.15.0+ within 24.x (recommended), or 26.0.0+. Normal use runs the Python server.
- Local EPUB, DOCX (including supported split Word exports), and PDF sources (text-layer PDFs on all supported platforms, plus strictly on-device macOS Vision OCR for image-only PDF scans on macOS).
- Exact-text retrieval and optional OpenAI `text-embedding-3-large` semantic retrieval (still the supported full-library default), plus optional pinned on-device local embedding candidates (`library local-embed`, requiring optional extra `.[local-embeddings]` on Python <3.15 and explicit `--confirm-download`) for local indexing, private three-configuration evaluation comparisons, and on-device semantic coverage of `local-only` sources (`--local-only`) merged by rank fusion with provider-embedded sources (or serving the whole library when a local candidate is selected as primary) without altering paid caches.
- Optional evidence-backed metadata review, with provisional corrections and manual verification.
- Native macOS window (`library app` / Reading Room.app), browser UI, and zero-dependency Agent CLI with bundled skills for Antigravity (Gemini), Codex, and Claude Code.
- The window runs under the Python runtime, so its Dock icon and menu-bar name are Python's rather than the Reading Room's. A packaged, signed application is not part of this preview.

Other operating systems are experimental. Native Windows is not supported: the current locking and launchers use Unix facilities. The older local embedding/pilot paths remain internal compatibility functionality, not a second supported setup route. Public repository tests verify local embedding candidate indexing and harness comparisons on synthetic fixtures only; real-library measurements run privately on the user's own hardware.

## Accessibility

The UI uses semantic landmarks, labeled controls, keyboard focus states, and announced status feedback. Automated checks cover representative navigation, focus, reflow, enlarged text, and accessible-name behavior. These checks do not establish comprehensive WCAG conformance or replace screen-reader listening.

**Exact quotation selection currently requires mouse highlighting.** A dedicated keyboard/screen-reader range-selection interface is deferred. Use passage or whole-reading-unit citation actions instead when appropriate; these identify different scopes and are not a substitute for verifying the wording you quote.

The targeted Safari keyboard pass covered search, contextual reading, whole-unit citation, and intake navigation. **VoiceOver speech/listening has not been verified and remains a follow-up for this technical preview.** No screen-reader or comprehensive accessibility conformance is claimed. See the [release verification record](release.md#verification-record) for tested versions and exact coverage. Bug reports should describe the task, control, browser, and assistive technology involved; a synthetic example is preferred to private source content.

## Source fidelity and citations

The reader presents structured extracted text, not a full facsimile or general-purpose ebook or PDF reader. Word headers/footers, complex layout, PDF tables, marginalia, footnotes, image text inside EPUB/DOCX, and unsupported package parts may require consulting the original. On-device OCR for image-only PDF scans runs exclusively on macOS through Apple's built-in Vision framework (requiring macOS Command Line Tools or Xcode; never a cloud service), with explicit limits of 200 image-only pages per PDF, 20 seconds per page, and 300 seconds total per PDF pass. Non-macOS platforms report on-device OCR as unavailable (`status: "unavailable"`, `limits_hit: ["platform_unavailable"]`) without falling back to cloud OCR. Handwritten notes, heavily skewed or faded pages, dense multi-column apparatus, and scripts outside macOS Vision's supported models (such as polytonic Greek or Biblical Hebrew) may yield low-confidence text or unrecognized regions; low-confidence blocks (< 75% confidence) are flagged in reading views and citation drafts, and all OCR wording should be checked against the original PDF before quoting. There is no DRM removal, PDF decryption, or automatic interpretation of illustrations in this release.

PDF page labels (`/PageLabels`) and detected printed folios are stored as unverified page evidence pending verification, separate from 1-based PDF page indices. Citations never present a raw PDF page index as a printed page, and PDF page evidence requires verification against the copy you consulted before submission.

Source structure and contributor detection retain uncertainty. A detector supported by one book's byline pattern is not a universal authorship rule. Missing or ambiguous metadata does not make otherwise healthy text unavailable.

Citations are drafts. They follow the locator ladder (printed page, then standard reference, then chapter or section), explain in warnings which rung was used and why, label same-edition page witnesses distinctly from source page markers, and reject witnesses from a different edition. They do not invent page numbers from extraction ordinals, silently credit anthology editors as authors, or treat a related format's ISBN as proof of edition equivalence. Resolve warnings against the copy you actually used and follow your required citation style.

Saved selections and old passage links rely on identifiable source text. Changed source bytes may leave a correction or selection unresolved. Preserving uncertainty is preferable to transferring it to a nearby passage by guesswork.

## Workflow and integration

- The server is localhost-only, single-user software. There is no hosted deployment, remote sharing, authentication system, or multi-user access control.
- There is no local or remote MCP server, hosted deployment, or direct ordinary-ChatGPT connector in this release. Local agents (Antigravity, Codex, and Claude Code) use the zero-dependency Agent CLI with local file/command access; Bookshare acquisition additionally needs a supported signed-in browser workflow.
- Bookshare workflows depend on the site's current UI and the user's account permissions. Manual download followed by local intake is the fallback.
- Intake progress updates require explicit refresh; automatic polling is deferred.
- The synthetic demo is read-only and disposable. It cannot be used to test paid review or editing.
- Project work records, **Record packets**, and **Record stamps** (work record references) document recorded process: A valid Record packet shows that its unredacted entries and included files match their recorded integrity checks—and, when matched against a previously shared Record stamp (work record reference), that the stamped entries existed in that state by the time the stamp was shared and still start this record. It does not prove that no AI was used outside the record, where ideas originated, that the record is complete, that entries added after a shared Record stamp were never replaced, or (without an externally timestamped Record stamp) when the record was created or that the entire record was not rebuilt from scratch. See [the work-record guide](work-record-guide.md) and [Record packet format](work-record-bundle-format.md).
- Metadata review may fail if the configured provider account cannot use the model. The app does not choose another model automatically.
- Changing the automatic-review default affects future imports, not already-authorized jobs. Pause existing jobs explicitly.
- The outgoing-text check and **Withheld quotation** safeguard ([AI and privacy](ai-and-privacy.md#outgoing-text-check-and-withheld-quotations)) checks **indexed Local only sources only** and detects **quotation-length exact and near-exact matches, not paraphrase**. Sources outside the library or not yet indexed in the local exact index are not checked, and withholding protects restricted text without verifying quotation accuracy.

Books, private writing, research histories, and original downloads are not part of the public repository. Personal-writing search, general cloud storage sync, and media narration are outside the preview.
