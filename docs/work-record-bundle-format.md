# Work-Record Chain, Stamp (Fingerprint), and Packet (Bundle) Format (v1)

This specification documents the public **Project work record** hash-chain format (`schema_version = 1`), **Record stamp** / **Record fingerprint** line format (`RRFP1`), **Submission seal** metadata, and offline **Record packet** / **submission bundle** format (`bundle_format_version = 1`). It pairs with the self-contained no-install browser verifier ([`examples/work-record-verifier.html`](../examples/work-record-verifier.html)) and the shared synthetic test vectors ([`tests/vectors/work_record_bundle_vectors.json`](../tests/vectors/work_record_bundle_vectors.json)).

For domain terminology and trust boundaries, see [the glossary](../GLOSSARY.md), [ADR 0011](adr/0011-project-work-records.md), [the student and instructor guide](work-record-guide.md), the [synthetic sample Record packet](../examples/work-record-sample-packet/index.html), and [known limitations](limitations.md).

## Plain-language terminology mapping

Everyday UI copy, CLI help text, and the no-install browser verifier use plain-language names while preserving all v1 wire formats, JSON field names, file layouts, and CLI commands unchanged:

| Plain-language name (UI / everyday docs) | Technical / wire name (v1 format & legacy CLI) | Wire & CLI details |
| --- | --- | --- |
| **Record stamp** (labeled **work record reference** in the app) | Record fingerprint | Single-line `RRFP1 rec=... seq=... sha256=... utc=...`, entry type `record_fingerprint_shared`, manifest field `post_seal_fingerprint`, CLI `work-record stamp` (alias of `work-record fingerprint`) |
| **Record packet** | Submission / export bundle | `bundle_format_version = 1`, `manifest.json`, `index.html`, `index.md`, `how-to-check.html`, `attachments/`, `submitted/`, wire cause `not in this bundle`, CLI `work-record export-packet` / `verify-packet` (aliases of `export-bundle` / `verify-bundle`) |
| **Ready-to-submit check** | Pre-submission check | Entry types `pre_submission_check`, `pre_submission_acknowledged`, `pre_submission_acknowledgment_revoked`, CLI `work-record ready-to-submit-check` / `acknowledge-ready-to-submit` / `unacknowledge-ready-to-submit` (aliases of `pre-submission-check` / `acknowledge-pre-submission` / `unacknowledge-pre-submission`) |

## 1. Canonical JSON serialization and number rules

Digest computation across entries, checkpoints, and bundle manifests uses **one canonical JSON byte representation**:

1. Keys of every JSON object are sorted strictly in ascending **Unicode code-point order** (Python `sort_keys=True`; note that JavaScript's default `<` compares UTF-16 code units, which differs for keys mixing `U+E000..U+FFFF` with astral-plane characters `>= U+10000`).
2. Compact separators are used with zero extra whitespace: `separators=(',', ':')` (`,` between items, `:` between key and value).
3. Non-ASCII Unicode characters are preserved verbatim (`ensure_ascii=False`), including `U+2028` and `U+2029` line/paragraph separators and astral-plane emoji. Standard JSON escapes (`\"`, `\\`, `\b`, `\f`, `\n`, `\r`, `\t`, and `\u00xx` for remaining control characters `< 0x20`) match RFC 8259 / Python `json.dumps`.
4. `NaN`, `Infinity`, and `-Infinity` are forbidden everywhere (`allow_nan=False`).
5. Strings and keys must encode to strict **UTF-8**; unpaired UTF-16 surrogates are rejected.

**Canonical serialization is part of the format.** Any change to key ordering, whitespace, escaping, or number formatting alters SHA-256 digests and requires incrementing `schema_version` / `bundle_format_version`.

### Number rule (Python and JavaScript parity)

Because Python distinguishes `int` and `float` while JavaScript `JSON.parse` / `JSON.stringify` collapses numbers into IEEE-754 float64 (dropping `.0` on `1.0`, corrupting integers `> 2^53 - 1`, and formatting `1e-5` / `1e16` differently), the v1 format pins numbers explicitly:

- **Structural fields must be strict integers:** Outside `entry.details`, every numeric field (`schema_version`, `bundle_format_version`, `seq`, `entry_count`, `head_seq`, `byte_size`, `start`, `end`, `span_length`, `turn_index`, `sealed_head_seq`, `seal_seq`, `fingerprinted_seq`, etc.) MUST be a strict integer (not a boolean, and never a float—even a whole-valued float such as `1.0` or `0.0` is rejected outside `entry.details`).
- **Entry `details` numbers:** Inside `entry.details`, arbitrary-precision integers and finite IEEE-754 floats are permitted (`NaN` and `±Infinity` remain forbidden):
  - **Integers** serialize as exact base-10 integers without `.0` or scientific notation (`-0` serializes as `0`, and integers beyond `2^53 - 1` serialize with full precision).
  - **Finite floats** serialize using CPython's shortest round-trip IEEE-754 representation (`repr(float)`): `-0.0` preserves its sign (`-0.0`), values with `1e-4 <= |x| < 1e16` use fixed-point notation (appending `.0` when integer-valued), and values outside that range use lowercase scientific notation `e+dd` / `e-dd` with a sign and at least two exponent digits (for example, `1e-05`, `1e+16`).
- **Strict JSON parsing:** Duplicate JSON object keys, trailing garbage, `NaN`/`Infinity` constants, and nesting deeper than `64` levels (`MAX_JSON_DEPTH`) are rejected. External JS implementations MUST use a strict parser that distinguishes integer tokens from float tokens (e.g. `BigInt` for integers and `Number` for finite floats) rather than raw `JSON.parse`.

## 2. Entry schema and chaining (`entries.jsonl` and `head.json`)

Each line in private `.library/work-records/<record_id>/entries.jsonl` (split strictly on physical `\n`, never Unicode line separators) is one canonical JSON object terminated by `\n`.

### Entry fields (`schema_version = 1`)

| Field | Type | Constraints / meaning |
| --- | --- | --- |
| `schema_version` | strict int | Always `1` |
| `record_id` | string | `^[A-Za-z0-9][A-Za-z0-9_.:-]{0,159}$` |
| `seq` | strict int | `1`-based contiguous sequence (`1, 2, ...`) |
| `entry_id` | string | Unique within record (`_ID_RE`, e.g. `wre_<20 hex>`) |
| `timestamp` | string | Valid ISO-8601 timestamp with explicit timezone offset |
| `actor` | object | Exact keys `kind` (`"user"` \| `"agent"`), `id` (`_ID_RE`), `name` (1–160 chars, single-line) |
| `producer` | string | `^[A-Za-z0-9][A-Za-z0-9_.:-]{0,119}$` |
| `category` | string | `"author_work"`, `"ai_assistance"`, or `"record_event"` |
| `entry_type` | string | `^[a-z][a-z0-9_.-]{1,80}$` |
| `attestation` | string | `"system_recorded"` or `"user_attested"` |
| `summary` | string | Non-empty single-line text, max 1,000 chars, no control chars |
| `details` | object | JSON object, max nesting depth 8, max 64,000 canonical UTF-8 bytes (`262,144` bytes for `assistant_chat_linked`, `assistant_chat_user_turn`, and `assistant_chat_assistant_turn`) |
| `prev_hash` | string | 64-char lowercase hex SHA-256 (`000...000` for `seq = 1`, else previous `content_hash`) |
| `content_hash` | string | 64-char lowercase hex SHA-256 of `canonical_json(entry without content_hash)` |

Genesis and chaining rules:
- `GENESIS_HASH` is 64 ASCII `'0'` characters (`0000000000000000000000000000000000000000000000000000000000000000`).
- Entry `#1` MUST have `seq == 1` and `prev_hash == GENESIS_HASH`.
- Entry `#k` (`k > 1`) MUST have `seq == k` and `prev_hash == entry[k - 1].content_hash`.
- For every unredacted entry, `sha256(utf8(canonical_json(entry without content_hash))) == entry.content_hash`.

### Head checkpoint (`head.json`)

| Field | Type | Constraints / meaning |
| --- | --- | --- |
| `schema_version` | strict int | Always `1` |
| `record_id` | string | Matches the record |
| `entry_count` | strict int | Non-negative count equal to `head_seq` |
| `head_seq` | strict int | Sequence number of final entry (`0` when empty) |
| `head_hash` | string | `GENESIS_HASH` when `0`, else final entry's `content_hash` |
| `updated_at` | string | ISO-8601 timestamp with timezone offset |
| `checkpoint_hash` | string | 64-char lowercase hex SHA-256 of `canonical_json(head without checkpoint_hash)` |

The checkpoint detects tail truncation or tail insertion when the private store or an unwithheld bundle manifest is verified.

### Project assistant-chat turn entries (`assistant_chat_user_turn`, `assistant_chat_assistant_turn`)

Live-recorded project chats append each turn directly into the project work record as it happens while keeping `schema_version = 1` and `bundle_format_version = 1` backward compatible with older records and Record packets:

- **Shared metadata:** Both entry types MUST use `category = "ai_assistance"` and `attestation = "system_recorded"`, and may carry up to **262,144 canonical UTF-8 bytes** in `details` (up to 100,000 Unicode code points in `details.content`, rejecting ASCII control characters other than tab/newline/carriage return) so long prompts and replies stay whole without silent excerpting. Required `details` fields on both types are `chat_id` (`^chat_[a-f0-9]{20}$`), `turn_id` (`^turn_[a-f0-9]{20}$`, unique across the chain), `turn_index` (strict integer `>= 1`), `chat_title` (single-line, 1–200 chars), `provider` (`_ID_RE`), `model` (single-line, 1–200 chars), `requested_model` (single-line, 1–200 chars), `level` (`"everyday"` \| `"careful"` \| `"custom"`), `instruction_version` (`_ID_RE`, e.g. `reading-room-project-v4` or earlier `reading-room-project-v3` / `reading-room-project-v2` / `reading-room-project-v1`), and `request_id` (`_ID_RE`). When the assistant records a structured activity-rule decline via `record_activity_rule_decline`, one `agent_policy_refusal` entry attributed to the assistant (carrying `chat_id`, `turn_id`, `rule`, `rule_label`, `policy_source`, `enforcement`, `reason`, and syllabus-quoting metadata) is appended directly before the `assistant_chat_assistant_turn` entry, and the turn entry references only opaque `policy_decline_entry_ids` so redacting a refusal entry never leaks its reason through the turn entry.
- **`assistant_chat_user_turn`:** Recorded at send BEFORE provider network I/O. MUST have `actor.kind = "user"`, `details.role = "user"`, `details.status = "sent"`, and non-empty `details.content` (using withheld placeholders such as `[Quotation 1, kept on this computer]` when Local only quotations were withheld so restricted wording never enters the work record). Optional `parent_turn_id` (an earlier `assistant` turn in the same `chat_id`) and optional `replaces_turn_id` (an earlier `user` turn in the same `chat_id` sharing the same `parent_turn_id` for **Edit and resend** branches); `regenerates_turn_id` MUST be absent or `null`.
- **`assistant_chat_assistant_turn`:** Recorded at completion, early stop, provider error, or interruption. MUST have `actor.kind = "agent"`, `details.role = "assistant"`, required `parent_turn_id` (the earlier `user` turn in the same `chat_id`), optional `regenerates_turn_id` (an earlier `assistant` turn in the same `chat_id` sharing the same `parent_turn_id` for **Regenerate** branches), and `replaces_turn_id` absent or `null`. May include optional opaque, wording-free `details.tool_calls` (step number, tool name, status, pointer count, and linked `agent_search` / `agent_read` / `agent_policy_refusal` `work_record_entry_id` / `work_record_seq` references without mirroring queries, titles, or summaries) and opaque `details.passage_pointers` (opaque pointer `handle`, `scope`, `source_permission`, `pointer_only`, and match/Scripture provenance labels, with zero **Local only** passage wording and zero mirrored source titles/locators; display metadata is hydrated at export time from unredacted linked tool entries so redacting a tool entry never leaks its query, title, or location through the turn entry). `details.status` MUST be `"completed"`, `"stopped"`, `"failed"`, or `"interrupted"`, paired with boolean `details.reply_received`:
  - `"completed"` requires `reply_received = true` and non-empty `content`.
  - `"stopped"`, `"failed"`, and `"interrupted"` require non-empty single-line `status_reason` (max 1,000 chars); `reply_received = true` requires non-empty `content`, while `reply_received = false` requires exact empty `content` (`""`).
- **Outgoing-check metadata (`details.outgoing_check`):** Optional JSON object recording wording-free match/withhold/remove counts and linked `outgoing_check_match_found` / `outgoing_text_withheld` / `outgoing_text_removed` entry IDs. Restricted source-text keys (`excerpt`, `matched_source_text`, `matched_text`, `original_text`, `passage_text`, `quotation`, `quote`, `quote_text`, `raw_text`, `restored_text`, `snippet`, `source_text`, matched case-insensitively) are forbidden anywhere inside `details.outgoing_check`.
- **Whole-chat linking (`assistant_chat_linked` and linked-after-the-fact turns):** Linking a course chat or private chat into a project work record appends one chained `assistant_chat_linked` entry (`actor.kind = "user"`, `category = "ai_assistance"`, `attestation = "system_recorded"`, `entry.timestamp = details.linked_at`, up to 262,144 canonical UTF-8 bytes in `details`) followed immediately by every turn of the whole chat in order (along with any `agent_policy_refusal` entries directly preceding their assistant turns). Selected turns are never linked.
  - Required `assistant_chat_linked` fields: `chat_id`, `chat_title`, `source_home_kind` (`"course"` \| `"private"`), `source_course_id` (required for `"course"`, absent/`null` for `"private"`), optional `source_course_title` (`"course"` only), `linked_at` (matching `entry.timestamp`), `chat_created_at`, `turn_count` (strict int `>= 0`), `turn_ids` (ordered unique `turn_...` list of length `turn_count`), `first_turn_timestamp` and `last_turn_timestamp` (required when `turn_count > 0`, absent/`null` when `0`), boolean `started_project_from_chat`, and `request_id`.
  - Each turn attached by that link preserves its original `created_at` timestamp on `entry.timestamp` and carries `details.linked_after_the_fact = true`, `details.linked_at`, `details.link_entry_id`, `details.source_home_kind`, and (for course chats) `details.source_course_id`. Subsequent live turns sent in that chat after linking omit `linked_after_the_fact` and those link-only fields.
- **Suggested selection entries (`selection_suggested`, `selection_suggestion_dismissed`) and provenance on `selection_created`:** When the assistant proposes a passage via `suggest_selection`, a wording-free `selection_suggested` entry (`actor.kind = "agent"`, `category = "ai_assistance"`, `attestation = "system_recorded"`, carrying `suggestion_id`, `work_id`, `unit_id`, and forbidding restricted source-text keys) is appended; no Selection is created yet. When the author confirms the suggestion, the created `selection_created` entry is attributed to the author (`actor.kind = "user"`, `category = "author_work"`, `attestation = "user_attested"`) with `details.provenance = "suggested by the assistant, accepted by the author"` and `details.suggestion_id`. When the author dismisses the suggestion, a wording-free `selection_suggestion_dismissed` entry (`actor.kind = "user"`, `category = "record_event"`, `attestation = "user_attested"`, carrying `suggestion_id` and forbidding restricted source-text keys) is appended.
- **Cross-entry branch, link, and redaction-gap verification:** Verifiers check that unredacted assistant-chat `turn_id` values never duplicate (`duplicate_chat_turn_id`), that `parent_turn_id`, `replaces_turn_id`, and `regenerates_turn_id` never reference future turns, wrong roles, other chats, or mismatched parents (`invalid_chat_turn_reference`), that no `chat_id` is linked twice (`duplicate_chat_link`), and that every unredacted `assistant_chat_linked` entry matches its timestamp, declared `turn_ids` order, linked-turn metadata, and visible first/last turn timestamps (`invalid_chat_link_reference`). When chain entries are visibly redacted (withheld as hash-only gaps in a Record packet), every visible linked turn and visible first/last turn timestamp is still verified strictly, and missing declared turns are permitted only when enough redacted chain entries sit in the exact sequence interval(s) between the surrounding visible anchors (and before any later live turn for that chat) to account for them.
- **Export views:** HTML and Markdown work-record exports and Record packets present the **latest branch/path** in the Part 1 AI-assistance summary and **all recorded branches whole** (with explicit branch references, linked-after-the-fact provenance showing original turn timestamps alongside link times, and honest failure/stop outcomes) in the Part 2 detailed appendix (`Project assistant chats`).

## 3. Submission seal fields

A **Submission seal** is recorded as a `submission_seal` entry (`category = "record_event"`, `attestation = "user_attested"`, `actor.kind = "user"`). Its `details` contain:

- `submission_id`: `sub_<24 lowercase hex>`
- `sealed_head_seq` (strict int `>= 0`) and `sealed_head_hash` (64-hex): the chain head immediately before the seal entry
- `has_submitted_file` (boolean) and `submission_mode` (`"file_attached"` or `"no_file_attached"`)
- `disclosure_text` (non-empty multiline text, max 8,000 chars) and optional `note` (max 2,000 chars)
- When `has_submitted_file` is `true`: `extension` (`".docx"` or `".pdf"`), `file_sha256` (64-hex), `byte_size` (strict int `1..52,428,800`), and `raw_filename` (leaf filename, max 255 chars). When `false`, those four fields are absent / `null` in manifest views.

In `manifest.json`, `submission_seals` lists each seal (ordered chronologically) with derived fields `seal_seq`, `seal_entry_id`, `seal_hash`, `timestamp`, `bundle_path` (`submitted/<submission_id>/<safe_leaf>` when attached and unredacted, else `null`), `archive_verified`, `integrity_error`, `redacted`, and optional paired `post_seal_fingerprint` (populated from the chained `record_fingerprint_shared` entry). `manifest.submission_seal` equals `submission_seals[-1]` (or `null` when empty).

## 4. Record fingerprint line format (`RRFP1`)

A **Record fingerprint** is a single-line, printable-ASCII string (max 512 chars):

```text
RRFP1 rec=<16-hex-tag> seq=<positive-int> sha256=<64-hex-hash> utc=<YYYY-MM-DDTHH:MM:SSZ>
```

- `rec`: first 16 lowercase hex characters of `sha256(utf8("work-record:" + record_id))` (opaque label revealing no project title or record ID).
- `seq`: positive integer chain sequence (`1..999999999999`, no leading zero).
- `sha256`: 64-character lowercase hex `content_hash` at `seq`.
- `utc`: UTC timestamp normalized to `YYYY-MM-DDTHH:MM:SSZ`.
- Spoken summary format: `Sequence <seq>, <Month> <day>, <year> at <HH:MM:SS> UTC`.

Verification against a chain or bundle checks:
1. `rec` matches `compute_record_tag(record_id)` (mismatch means the fingerprint belongs to another work record: *not in this bundle*).
2. The chain itself is intact (`valid`).
3. `seq <= entry_count` (otherwise *missing* / truncated) and `entry[seq].content_hash == sha256` (otherwise *rebuilt* / altered).
4. `entries_added_since = entry_count - seq`, proving the current chain extends the fingerprinted prefix append-only.
5. **Redacted chain gaps at or before `seq`:** when any redacted chain entry has sequence `<= seq`, the match verifies the recorded digest and hash links across withheld payloads rather than recomputing those redacted entry payloads inside the bundle. Verifiers qualify that match (`crossed_redacted_gaps = true`, reporting how many redacted gaps sit at or before `seq`) instead of giving an unqualified `Append-only since sequence #N` statement.

## 5. Bundle directory layout and `manifest.json` (`bundle_format_version = 1`)

An exported submission bundle (`.zip` or directory) contains:

```text
submission-bundle-<slug>/
  index.html                             # Self-contained report (Part 1 summary -> Part 2 appendix; 0 <script> tags)
  index.md                               # Matching Markdown report in the same Part 1 -> Part 2 order
  how-to-check.html                      # Plain-language "How to check" guide explaining the work record reference (0 <script> tags)
  manifest.json                          # Data-only machine-readable manifest (v1)
  attachments/<attachment_id>/<filename> # Unredacted Evidence attachment files
  submitted/<submission_id>/<filename>   # Unredacted sealed .docx or .pdf copy (when attached)
```

Bundle safety invariants:
- `index.html` and `how-to-check.html` contain **zero `<script>` tags**, zero external URLs (`http://`, `https://`, `//`, CSS `url()`/`@import`), allowed semantic tags/attributes only, and `<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">`.
- The standalone interactive verifier ([`examples/work-record-verifier.html`](../examples/work-record-verifier.html)) is shipped in this repository (and downloadable separately from the **Finish and submit** page) for recipients to open locally via `file://` and is **never** included inside exported bundles.
- No symbolic links or directory traversal segments (`..`, `\`, leading `/`) are allowed in directories or `.zip` archives.
- Every file other than `manifest.json` is listed in `manifest.files` (`path`, `role`, `media_type`, `byte_size`, `sha256`), and both `index.html` and `index.md` are required (`how-to-check.html` has `role: "how_to_check"` and is produced on all new exports while remaining optional in v1 readers for backward compatibility with earlier v1 bundles). No unindexed stray files are permitted.

## 6. Redacted material in exported bundles

Visible export redactions never modify the underlying work record, and redacted items in an exported bundle preserve hash visibility without leaking withheld plaintext or files:

- **Wrapper and entry invariants:** every chain entry wrapper `entry_id` must be non-empty and unique across the bundle, and unredacted entries must match their payload `entry.entry_id`, `record_id`, `seq`, `prev_hash`, `content_hash`, and Unicode code-point length limits (`[...str].length` in JS, `len(str)` in Python). Unredacted `submission_seal` entries must also match their chain predecessor (`sealed_head_seq == seq - 1` and `sealed_head_hash == prev_hash`), and unredacted `manifest.attachments` metadata (`kind`, `raw_filename`, `source_label`, `event_date`, `extension`, `archived_at`, `content_sha256`, `byte_size`, `attached_seq`, and `attachments/<attachment_id>/...` path) must match its chained `evidence_attached` entry.
- **Redacted chain entry** in `manifest.chain.entries`:
  ```json
  {
    "seq": 1,
    "entry_id": "wre_...",
    "redacted": true,
    "prev_hash": "0000...0000",
    "content_hash": "<64-hex>",
    "redaction_notice": "present in the record; content withheld in this bundle; not checkable here",
    "redaction_ids": ["wre_..."]
  }
  ```
  The `entry` field is omitted. Verifiers confirm `prev_hash` -> `content_hash` link continuity across the gap and (when `content_withheld` is `false`) verify that `redaction_ids` correspond to active in-scope `redaction` entries in the verified chain targeting that exact `entry_id`—and that no unredacted chain entry or attachment remains exposed when covered by an active in-scope redaction. Any redacted chain gap lacking a direct active in-scope `redaction` entry targeting its own `entry_id` fails verification with `unjustified_redaction_gap`.
- **Redacted attachment** in `manifest.attachments`: carries `attachment_id`, `kind`, `content_sha256`, `byte_size`, `"bundle_path": null`, `"redacted": true`, `"redaction_notice": "present in the record; content withheld in this bundle; not checkable here"`, and `redaction_ids`. Its file is omitted from `attachments/`.
- **Redacted submission seal / post-seal fingerprint**: carries `"redacted": true`, `"bundle_path": null`, `"redaction_notice"`, `redaction_ids`, and hashes only; disclosure text, note, and submitted file copy are omitted.
- **Tampered source chain at export (`content_withheld = true`)**: when the source work record fails verification during export, active redactions cannot be cryptographically trusted, so all entries, attachments, and seals are withheld as hash-only gaps, `chain.head` is `null`, and verification reports `source_record_tampered`.

## 7. Verification tools and what a Record packet cannot prove

Recipients can verify an unzipped Record packet folder without installing Python or Reading Room by opening [`examples/work-record-verifier.html`](../examples/work-record-verifier.html) directly via `file://` in Safari, Chrome, or Firefox. Reading Room users can also run (using either `verify-packet` or the legacy alias `verify-bundle`):

```sh
./bin/library work-record verify-packet /path/to/packet_or_zip --json
./bin/library work-record verify-packet /path/to/packet_or_zip --against 'RRFP1 rec=... seq=... sha256=... utc=...'
```

Both the CLI and the standalone HTML verifier report the same 7 sections (1. Overall result, 2. Record integrity, 3. Seal and submitted file, 4. Each attachment, 5. Optional pasted Record stamp, 6. What could not be checked, and 7. What this Record packet cannot prove), naming every failure's cause (`altered`, `missing`, `rebuilt`, or wire cause `not in this bundle`, shown in plain language as `not in this Record packet`).

**Fixed statement of what a Record packet cannot prove:**

> A valid Record packet shows that its unredacted entries and included files match their recorded integrity checks—and, when matched against a previously shared Record stamp (work record reference), that the stamped entries existed in that state by the time the stamp was shared and still start this record. It does not prove that no AI was used outside the record, where ideas originated, that the record is complete, that entries added after a shared Record stamp were never replaced, or (without an externally timestamped Record stamp) when the record was created or that the entire record was not rebuilt from scratch.
