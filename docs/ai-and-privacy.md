# Optional AI, privacy, and costs

You can read, browse, perform exact-text searches, edit metadata, and create citation drafts without an API key. A fresh library has semantic search and automatic metadata review off. Merely finding a key in the environment does not authorize either feature.

## Two independent choices

| Feature | Purpose | What goes to OpenAI |
| --- | --- | --- |
| Semantic search | Retrieve passages related to a query, alongside exact matches. | Extracted passage text for embeddings and query text for query embeddings. A full build processes the library's indexable text in bounded requests. |
| Metadata review | Suggest evidence-backed corrections to book/section information. | Bounded source evidence and bibliographic information; unresolved publication questions may use limited web research. |

Original EPUB/DOCX packages remain local. That does **not** mean all book content stays local when AI is enabled: extracted text is transmitted as described above. Bibliographic web queries use identifiers and publication facts rather than private filesystem paths or research notes. Local corrections and research-use history are separate from the source corpus.

External agent hosts (Antigravity, Codex, and Claude Code) are separate tools with their own data handling. In Agent CLI mode (`--agent-name` or `LIBRARY_AGENT_NAME`), Reading Room defaults to wholly local exact-text search, enforces code-enforced Project AI policy tool rules (including `forbid_proofreading` and `forbid_all_ai` before reading local drafts), and caps excerpts from **Local only** sources (default 600 characters / 3 blocks, with continuation disabled). `agent context --json` also includes a clearly labeled `instructions` section carrying the project's effective chat-activity rules (Brainstorming and Q&A, Outlining, Feedback on your draft, Writing text for your paper), required citation style (`chicago_18`, with more styles planned), and pasted syllabus AI statement as instructions only for the agent host—distinct from code-enforced tool rules, which activity rules never weaken. Chat-activity rules are active in course chats and project chats now. Local diff proofreading (`work-record record-proofread`, `reconcile-proofread`, `confirm-proofread`) stores byte-identical draft snapshots strictly in private `.library/work-records/_snapshots/` with zero external LLM, cloud, or MCP calls from Reading Room. Any permitted or bounded excerpt returned to a cloud-hosted agent—or draft text supplied directly to an external agent host outside Reading Room—still enters that agent host's context; the library cannot control what an external host does after receiving CLI output or local files.

The application is a local service, not a cloud library account. Review OpenAI’s current [API data controls](https://developers.openai.com/api/docs/guides/your-data) and the rights that apply to your own materials before enabling external processing.

## Optional in-app AI assistant setup and budget

The **AI assistant** settings page (`/settings/ai`, also linked from **Library status**) lets you configure the optional in-app AI assistant using your own **OpenAI**, **Claude (Anthropic)**, or **Gemini (Google)** API key behind one shared provider interface, accept a separate monthly assistant budget, inspect the plain-language spending meter, and configure the per-question tool-step limit ([ADR 0017](adr/0017-in-app-ai-assistant-byo-provider-keys.md)). Provider-only features (hosted search, grounding, URL context, code execution, file stores, computer use) stay off. Once you have saved a key, turned the assistant on, and accepted the monthly assistant budget, you can open **Chat** (`/chat`) for private library-assisted conversation (including author-confirmed suggested selections, Chicago 18 citation drafts, and Send to Zotero), open **Course chats** (`/courses/<course_id>/chat`) from any course page (governed by the course's AI policy, chat-activity rules, and retention period, and linkable whole into a project), open **Project chats** (`/projects/<project_id>/chat`) from any project page (adding project Selections and confirmed Work notes context, effective chat-activity rules, Course syllabus AI statement instructions, structured decline recording, and code-enforced `forbid_all_ai` and `forbid_citation_drafting`), or run an optional **in-app proofreading pass** in [Check & Proofread Studio](using-the-library.md#check--proofread-studio). Finishing setup on `/settings/ai` verifies your key, records your preferences, and sets up your budget without spending money.

- **Keychain storage and fallback:** On macOS, saving an API key stores one item per provider in your login Keychain (`com.reading-room.ai-provider`, accounts `openai`, `claude`, and `gemini`) without passing the key in process arguments. Afterward, the interface and APIs show only whether a key is present, which source is active, and the last four characters. Deleting a saved key removes only that provider’s Keychain item. Power-user environment and credential-file fallbacks (`OPENAI_API_KEY` / `LIBRARY_OPENAI_ENV` / `openai_env_file`, `ANTHROPIC_API_KEY` / `LIBRARY_ANTHROPIC_ENV` / `anthropic_env_file`, `GEMINI_API_KEY` / `LIBRARY_GEMINI_ENV` / `gemini_env_file`) remain supported only when no Keychain entry is stored for that provider (or on platforms without macOS Keychain); if macOS Keychain is locked or unreadable, Reading Room reports the error and does not automatically switch to a fallback credential. The settings page always states which source is active.
- **Separate consent:** Saving or having an API key makes the assistant *ready*, not *allowed*. Turning the assistant on is a separate recorded choice, turning it off immediately stops all assistant requests while keeping your saved key, and switching to a different provider turns the assistant off so you can review the new provider’s billing and data-use terms before turning it back on.
- **Separate assistant monthly budget and meter:** Assistant requests use their own monthly allowance (`assistant_budget` in `.library/config.json` and `.library/assistant-costs.jsonl`), completely separate from the semantic search and metadata review budget. Setup suggests **$10 per month** in the library's persisted accounting timezone; you explicitly accept or edit it before any billable assistant request can run. Accepting the semantic/review budget never accepts the assistant budget, and nothing raises automatically.
  - **Conservative reservations and settlement:** Before each assistant request is sent, Reading Room reserves conservatively using the input token estimate plus the maximum response length at curated prices (or, for a custom model, your entered prices or the conservative $0.50 flat hold). When the request completes cleanly with token usage, the reservation settles to actual provider-reported cost; for an unpriced custom model using a flat hold, the flat hold is retained as an explicitly labeled estimate; on a timeout or ambiguous network failure, the conservative hold is retained so uncertain costs are never silently dropped or replayed.
  - **Plain-language meter and pause at limit:** The meter (`AI assistant this month: $1.24 of $10`) is shown in **AI assistant settings**, summarized on **Library status**, and available on demand via `GET /api/assistant/meter` or `library assistant meter`. Screen readers are notified once at 80% and once at 100% through a permanently mounted live region, never repeated on every message. Any request that would exceed the remaining monthly allowance is refused before sending with a plain explanation and a one-click **Raise this month's limit** option (`POST`, protected by localhost Host, Origin, and CSRF checks). Every increase is recorded with timestamp and amount for the current accounting month; the next calendar month resets cleanly to your ongoing monthly limit.
- **API billing and data use (including Gemini free-tier caveat):** API billing is pay-as-you-go and separate from consumer chat subscriptions (ChatGPT, Claude Pro/Max, or Google AI Pro/Ultra).
  - **OpenAI:** states that standard API traffic is not used to train models by default unless you opt in to share data, though abuse-monitoring logs may be retained. Review [OpenAI’s API data-use terms](https://developers.openai.com/api/docs/guides/your-data).
  - **Claude (Anthropic):** [Anthropic’s Commercial Terms](https://www.anthropic.com/legal/commercial-terms) state that Claude API traffic is not used to train generative models by default.
  - **Gemini (Google) free-tier training caveat:** under [Google’s Gemini API Terms of Service](https://ai.google.dev/gemini-api/terms), requests sent on the unpaid free tier may be used by Google to improve products and train machine learning models (including human review) outside regions covered by paid-service terms (EEA, Switzerland, UK). Paid-tier API projects are not used to train models; use a paid billing tier for private research notes or drafts.
- **Curated levels, relative cost, and no silent substitution:** Reading Room ships a versioned curated model list with confirmed tool-call and structured-output support across all three providers:
  - **OpenAI** (checked against [official OpenAI pricing](https://developers.openai.com/api/docs/pricing) on 2026-12-06):
    - **Everyday** (`gpt-6.2-sol`, GPT-6.2 Sol): $2.00 / 1M input tokens, $10.00 / 1M output tokens.
    - **Careful** (`gpt-6.2-astra`, GPT-6.2 Astra): $8.00 / 1M input tokens, $40.00 / 1M output tokens (**about 4× the cost per message** compared to Everyday; displayed whenever you switch to Careful).
  - **Claude (Anthropic)** (checked against [official Claude Platform pricing](https://platform.claude.com/docs/en/about-claude/pricing) on 2026-12-07):
    - **Everyday** (`claude-sonnet-5-5`, Claude Sonnet 5.5): $2.00 / 1M input tokens, $10.00 / 1M output tokens.
    - **Careful** (`claude-opus-5-5`, Claude Opus 5.5): $4.00 / 1M input tokens, $20.00 / 1M output tokens (**about 2× the cost per message** compared to Everyday).
  - **Gemini (Google)** (checked against [official Gemini API pricing](https://ai.google.dev/gemini-api/docs/pricing) on 2026-12-07):
    - **Everyday** (`gemini-4-hydrogen`, Gemini 4 Hydrogen): $1.50 / 1M input tokens, $7.50 / 1M output tokens (includes thinking tokens).
    - **Careful** (`gemini-4-carbon`, Gemini 4 Carbon; paid API tier required): $4.00 / 1M input tokens, $20.00 / 1M output tokens (**about 2.7× the cost per message** compared to Everyday; includes thinking tokens).
  - An optional **Advanced: custom model identifier** disclosure lets power users enter another model ID only after supplying input and output prices or explicitly accepting a conservative $0.50 per-request hold enforced by the assistant budget ledger.
  - If a configured model is unavailable or retired on your account, Reading Room reports that plainly and offers the other curated level—it never switches models automatically.
- **Per-question tool-step limit:** A configurable **tool-step cap** (default **8**, bounded between **1** and **20**) limits how many library tool calls the assistant may run on a single question before stopping and asking whether you want to continue.
- **Non-billable connection check:** Pressing **Test connection** (an explicit `POST` action protected by localhost Host, Origin, and CSRF checks) lists available models (`GET /v1/models` for OpenAI/Claude, `GET /v1beta/models` via `x-goog-api-key` header for Gemini) without sending library text or incurring charges, and reports clear outcomes (verified, key rejected, model unavailable, or network unavailable).

### API billing vs. consumer chat subscriptions

Using your own API key in Reading Room is billed separately from consumer chat subscriptions:

- **A consumer subscription does not cover API usage.** Subscriptions such as ChatGPT Plus/Pro, Claude Pro/Max, or consumer Gemini plans pay for those vendors' web and mobile chat apps. They do not include developer API credits, and API calls made with your key will not draw from a consumer chat subscription.
- **API billing is pay-as-you-go.** You add a payment method or prepaid credit on the provider's developer billing page and pay only for the tokens actually sent and received. Because Reading Room's assistant budget is a per-library accounting ledger rather than a provider-enforced cap, consider setting a monthly spend limit in your provider's developer billing dashboard as well.
- **Data-use terms differ by provider and tier.** Some AI providers use requests on free or promotional API tiers to train their models (for example, Google’s unpaid Gemini API tier outside EEA/Switzerland/UK). Review [OpenAI’s API data-use terms](https://developers.openai.com/api/docs/guides/your-data), [Anthropic’s Commercial Terms](https://www.anthropic.com/legal/commercial-terms), or [Google’s Gemini API Terms of Service](https://ai.google.dev/gemini-api/terms) before enabling the assistant.

You can also inspect or manage non-secret assistant settings, budget, meter, and tool-step cap from the command line (API keys are never accepted as CLI arguments):

```sh
./bin/library assistant status --json
./bin/library assistant meter --json
./bin/library assistant budget --accept-budget --timezone America/Chicago --json
./bin/library assistant raise-limit --amount-usd 5 --reason "Seminar paper week" --json
./bin/library assistant step-cap --tool-step-cap 8 --json
./bin/library assistant model --provider claude --level careful --json
./bin/library assistant enable --json
./bin/library assistant test --json
./bin/library assistant disable --json
```

**How the in-app AI features and Agent CLI handle Local only sources ([ADR 0018](adr/0018-local-only-text-never-sent-by-reading-room.md), [ADR 0019](adr/0019-native-assistant-chats-in-work-records.md)):**

- **Private chat with library research tools, suggested selections, and citation drafts (available now):** Private chats (`/chat`) live outside any course or project in `.library/assistant-chats.sqlite3` (mode `0o600`, durable across rebuilds and compaction, never committed or exported publicly, belonging to no project work record, and deletable after confirmation unless linked to a project). Every outgoing user message runs through the local outgoing-text check before reserving budget or contacting the provider (requiring explicit **Withhold** or **Remove** on a match, with no "send anyway" bypass), reserves and settles against the separate assistant monthly budget, and records provider, model, level, and the [base instruction version](assistant-instructions.md) (`reading-room-base-v3`; earlier turns preserve `reading-room-base-v2` and `reading-room-base-v1`) on every turn. The assistant can call local library tools (`search_library`, `read_passage`, `get_book_contents`, `lookup_scripture_passage`, `suggest_selection`, and `draft_citation`) through the shared pointer-only checkpoint (`dispatch_mode="in_app_pointer"`), defaulting to exact search (semantic queries obey ADR 0007 authorization and bill the semantic budget), preserving **Direct match** vs. **Possible connection** and **inferred Scripture reference** labels, stopping at the configured **tool-step cap** to ask whether to continue, and resolving **Passage pointers** locally to **Open passage**, **Open in Bookshare Reader**, and **Send to Zotero** actions without ever sending **Local only** wording to an external provider. The assistant never creates Selections directly: `suggest_selection` queues an announced confirmation card where you can preview the exact wording locally (even for **Local only** sources) and confirm or dismiss with one action; confirmed selections are saved as yours with provenance `"suggested by the assistant, accepted by the author"`. Citation drafts use the existing Chicago 18 drafter, carry all verification warnings and missing/review fields, offer **Send to Zotero** and **Download CSL-JSON**, and never include personal Bookshare reader links. When a withheld quotation placeholder is restored locally for reading an assistant reply, conversation history sent on subsequent turns keeps only the placeholder so **Local only** wording never leaves your computer. If you link a private chat to a project (or use **Start a project from this chat**), the whole chat moves into that project with original timestamps preserved and becomes non-deletable.
- **Course chats and whole-chat linking (available now):** Course chats (`/courses/<course_id>/chat`, also listed on each course page) are scoped to one course, use the [course base instruction version](assistant-instructions.md) (`reading-room-course-v1`), follow the course's AI policy, four chat-activity rules, syllabus AI statement, and code-enforced `forbid_all_ai` rule, and check messages, history, course title, and syllabus statement against **Local only** sources before sending. Unlinked course chats are protected from deletion while the course's configured retention period (`retain_until`) is active or unset, and become deletable after explicit confirmation only once that retention date has passed (never deleted automatically). You can link a course chat or private chat into a project—either from the chat via **Link to a project…** or **Start a project from this chat**, or when creating a new project inside a course that has existing course chats. Linking always attaches the **whole chat** (selected turns can never be linked): when the target project's work record is enabled, Reading Room appends a chained `assistant_chat_linked` entry at the link time followed immediately by all turns with their original timestamps preserved and marked as linked after the fact (keeping withheld **Local only** quotations as placeholders). Linked chats become non-deletable individually and appear with their origin and timestamps in HTML/Markdown exports and Record packets.
- **Project chats recorded live with policy-enforced library tools, project context, and chat-activity rules (available now):** Inside a project with an enabled work record, every turn and every library tool call or policy refusal is appended to the project work record as it happens—the author prompt (`assistant_chat_user_turn`) at send before provider network I/O, each tool call (`agent_search`, `agent_read`, `agent_citation`, `selection_suggested`) or code-enforced policy refusal (`agent_policy_refusal`) during research, author decisions on suggested selections (`selection_created` with provenance `"suggested by the assistant, accepted by the author"`, or `selection_suggestion_dismissed` on dismissal), and the assistant reply (`assistant_chat_assistant_turn`, including wording-free tool summaries, supplied **Passage pointers**, and any linked activity-rule declines) at completion (or an honest stopped, failed, or interrupted record with reason and no reply wording when none arrived). Project chats also expose two project-context tools: `list_project_selections` (returning pointer-only entries with zero wording for **Local only** sources or when `require_local_only` is active, and bounded excerpts for **External AI allowed** sources) and `list_project_work_notes` (returning author-confirmed Work notes only—never pending agent-dictated or dismissed notes—and running every note through the local outgoing-text check before sending). Every turn records provider, model, level, the [project base instruction version](assistant-instructions.md) (`reading-room-project-v4`; earlier chats preserve `reading-room-project-v3`, `reading-room-project-v2`, and `reading-room-project-v1`), and wording-free outgoing-check events; withheld Local only quotations remain placeholders in the work record and exported Record packets while still restoring locally for reading. Effective **chat-activity rules** (`brainstorming_and_qa`, `outlining`, `draft_feedback`, `writing_paper_text`) and any Course syllabus AI statement are displayed in the chat header with the honest label **Instruction the assistant follows** and supplied to the assistant on every turn; changing a rule or author override mid-chat applies on the next turn and appears in the record through `policy_override_recorded` / `policy_override_revoked`. When the assistant declines a disallowed activity using the structured `record_activity_rule_decline` tool, Reading Room records an `agent_policy_refusal` entry attributed to the assistant (declines are never inferred from prose). By contrast, **tool rules** (`forbid_all_ai`, `forbid_proofreading`, `forbid_search`, `forbid_semantic_search`, `forbid_reading`, `forbid_contents`, `forbid_citation_drafting`) are **Enforced in code** before tool execution or provider requests. **Edit and resend** and **Regenerate** append new branch turns referencing the turn they replace or regenerate instead of editing or deleting turns in place, and there is no off-the-record mode inside a project. Recorded project chats cannot be deleted individually—removal happens only through explicit project work-record deletion. In a project whose work record is off, project chats stay with the project, state plainly that they are unrecorded, and remain deletable after confirmation.
- **In-app proofreading in Check & Proofread Studio (available now):** Before an exported draft leaves your computer during an explicitly requested **Proofread with AI** pass, the local outgoing-text check compares it against indexed **Local only** sources for quotations, automatically withholding matched restricted quotations (`[Quotation N, kept on this computer]`) with no `"send anyway"` bypass and restoring them locally in returned proposals; this check covers indexed quotations only and cannot automatically detect unindexed copies or paraphrase.
- **Agent CLI with an external agent host (current and continuing):** the bounded excerpts described above continue to be returned to your agent host, which may send them to its provider.

## Per-source AI processing permission

Every source has an effective **AI processing permission** (`local-only` or `external-allowed`). An ordinary source without a saved choice resolves to `external-allowed` (`recorded: false`, `version: 0`), while recorded choices—together with their origin (for example, `institutional_license`, `publisher_terms`, or `user_choice`) and reason—are stored in durable private state and follow the source across index rebuilds, storage compaction, and migrations.

Sources marked **Local only** are never sent to an external AI provider — neither for external semantic embeddings, AI metadata review, nor cloud read-aloud voices — regardless of library defaults or saved authorizations. In Agent CLI mode (`--agent-name` or `LIBRARY_AGENT_NAME`), **Local only** sources also return only bounded excerpts (`bounded: true`, default 600 characters / 3 blocks, with sequential stepping refused), and Project AI policy or author overrides can narrow—never broaden—that boundary. Local reading, on-device read-aloud voices, exact-text search, manual editing, and citation verification remain available. You can also give local-only sources on-device semantic search via `library local-embed build <candidate_id> --local-only` (after explicitly downloading the pinned model), which embeds only restricted works locally with zero provider calls and merges their results by rank with provider-embedded works. Coverage reports in `library status`, `library semantic status`, `library search`, `library book`, and the Reading Room **Search**, **Library status**, and **Book** screens report per source which engine covers it (`openai`, `local:<candidate_id>`, `exact_only`, `pending`, or `restricted_uncovered`); **Library status** and **Book intake** also distinguish skipped local-only sources from eligible unindexed or unreviewed books.

New intakes of licensed library e-resources (such as institutional library copies, interlibrary loans, or licensed library database downloads) default safely to **Local only**. You can inspect or change a source's AI processing permission on its **Book** page, on its **Book intake** page, or from the command line:

```sh
./bin/library ai-permission status --json
./bin/library ai-permission set WORK_ID --permission local-only --origin institutional_license --reason "Licensed library e-resource" --json
```

Changing a source from **Local only** to **External AI allowed** is less restrictive and requires explicit confirmation (the confirmation step in the interface, or `--confirm-less-restrictive` on the command line). Allowing external AI on a source never starts paid processing automatically; semantic indexing and metadata review still require separate feature authorization and accepted spending limits. Existing authorizations and cached embeddings are preserved when permissions change.

### Pointer-only checkpoint mode (in-app library research tools)

The shared checkpoint (`agent_checkpoint.py` and `passage_pointers.py`) enforces pointer-only dispatch mode (`dispatch_mode="in_app_pointer"`) for in-app library research tools inside Private chat (`/chat`) and Project chats (`/projects/<project_id>/chat`) while leaving the existing Agent CLI mode (`dispatch_mode="agent_cli"`) unchanged:

- **Local only sources (zero wording):** Across every payload kind the checkpoint handles (search, read, read-unit, contents, citations, selections and quotation receipts, Zotero records, Scripture passage matches, usage and work-record payloads, book and status views, page witnesses, corrections, quotation checks, and pre-submission reports), **Local only** and unresolved sources return **Passage pointers** with zero source wording — only bibliographic metadata (source title and creator), a structural heading (headings that quote or repeat body or note wording are withheld), a wording-free citation locator following the locator ladder, and an opaque handle (`pp_...`). Private filesystem paths and personal Bookshare Web Reader URLs are also withheld from outgoing payloads.
- **Local handle resolution:** Opaque handles are mapped privately inside `.library/passage-pointers.sqlite3` without storing passage wording and resolve locally back to the passage in the Reading Room reader or the Bookshare Web Reader handoff for the author's own reading.
- **External AI allowed size limits:** In pointer-only mode, **External AI allowed** sources are returned in full within documented per-request bounds: at most **12,000 characters** and **40 blocks** per `read` or `read-unit` call (preserving explicit continuation when permitted), and at most **2,000 characters per hit** / **16,000 characters total** across multi-result queries such as `search`.
- **Project AI policy narrowing and refusals:** Project and Course AI policies are enforced fail-closed before tool execution (`forbid_search`, `forbid_semantic_search`, `forbid_reading`, `forbid_contents`, `forbid_all_ai`), recording code-enforced refusals as `agent_policy_refusal` entries when the project work record is on. Policy can also narrow allowed reads (for example, `require_local_only` reduces **External AI allowed** results to pointer-only as well, and `max_excerpt_chars` / `max_excerpt_blocks` tighten **External AI allowed** bounds and disable continuation) and never broadens **Local only**.
- **Step-cap pause and resume safety:** If a chat pauses at the **tool-step cap** and a source's permission is changed to **Local only** before you continue, Reading Room re-checks pending tool messages before resuming so **Local only** wording cannot leave your computer.

### Outgoing-text check and withheld quotations

The local outgoing-text check service and HTTP API (`/api/outgoing-check/check`, `/api/outgoing-check/prepare`, `/api/outgoing-check/restore`, and `/api/projects/{project_id}/outgoing-check/events`) enforce the safeguard described in [ADR 0018](adr/0018-local-only-text-never-sent-by-reading-room.md) on every private chat message (`/chat`), every course chat message (`/courses/<course_id>/chat`), every project chat message (`/projects/<project_id>/chat`), and every optional in-app proofreading pass in **Check & Proofread Studio**. Before author-supplied text—chat messages, work notes supplied as context, or `.docx` (body and footnotes), `.md`, and `.txt` drafts—leaves the computer, the check compares it locally against indexed **Local only** source text using the quotation-matching engine's normalization and locator ladder.

- **Explicit choice, no bypass:** Each match reports its source, citation locator, and span in the author's supplied text without adding any wording from the **Local only** source. The author must either remove the matched text or withhold it before sending; there is no "send anyway" option.
- **Withheld quotations and local restore:** Withholding replaces each matched span with a numbered placeholder such as `[Quotation 1, kept on this computer]` and produces a local restore map so returned text and structured proposals (including proposals referencing character positions) round-trip locally. Events (`outgoing_check_match_found`, `outgoing_text_removed`, and `outgoing_text_withheld`) can be recorded in a project work record without storing **Local only** source wording.
- **Plain scope:** The outgoing-text check covers **indexed sources only**—specifically books marked **Local only** that are present in the local exact index. Books outside the library, books not yet indexed by `sync`, and **External AI allowed** sources are not flagged. It matches **quotation-length exact and near-exact passages, not paraphrase**, summary, or short ordinary phrases, and withholding protects restricted text rather than verifying quotation accuracy.

## Configure credentials

Use your own OpenAI API key. Reading Room checks `OPENAI_API_KEY`, then the file named by `LIBRARY_OPENAI_ENV`, then `openai_env_file` in the library's private configuration. See the [configuration reference](configuration.md#credentials) for safe file setup and precedence.

The server needs access to that credential source. A macOS login service does not inherit your interactive shell exports; use the private credential-file reference for automatic startup. For the optional in-app AI assistant, you can enter your OpenAI, Claude, or Gemini key directly on the local **AI assistant settings** screen (`/settings/ai`), which stores one entry per provider in your macOS Keychain (never in `config.json`, logs, or process arguments) and displays only the last four characters afterward. Never paste a key into an issue, screenshot, committed configuration, or shared chat.

## Accept spending limits

The suggested limits are **$10 for the initial full-library embedding build** and **$10 per calendar month for shared updates, searches, and reviews**. They are separate allowances. Intake embeddings use the monthly allowance even when a full initial build has not finished.

These are application accounting limits for one library. They are not account-wide OpenAI limits or a provider-enforced billing cap. Actual provider charges, pricing changes, other applications, and uncertain requests can differ from this ledger.

Accept the suggestions or choose explicit amounts and a timezone:

```sh
./bin/library budget configure --accept-budget --timezone America/Chicago
# Or choose your own limits:
./bin/library budget configure --initial-usd 5 --monthly-usd 15 --timezone Europe/London
./bin/library budget status --json
```

Use your own IANA timezone rather than copying an example unintentionally. The monthly boundary follows the saved timezone. Later feature opt-ins reuse accepted limits rather than resetting them; existing libraries retain their previous amounts and accounting history.

Before each paid request, the library reserves a conservative amount. Completed usage reconciles the reservation; an uncertain timeout keeps it. Cached embeddings and saved review stages avoid paying again for completed work. An exhausted allowance leaves local reading, exact search, and manual editing available. Increasing a limit is a deliberate configuration change, not an automatic retry.

## Enable semantic search

First build the local text index, then inspect a local estimate:

```sh
./bin/library sync --exact
./bin/library semantic estimate --json
./bin/library semantic enable --accept-budget --timezone America/Chicago
```

The estimate makes no provider request and grants no permission. Enabling records permission but does not itself build the semantic index. After reviewing the estimate and limits, explicitly start the build:

```sh
./bin/library sync --json
./bin/library semantic status --json
```

The supported semantic model is `text-embedding-3-large`. Fresh indexes use the included `tiktoken` tokenizer, without downloading a local embedding model. First use may fetch public tokenizer data; the local estimate sends no book text and makes no paid provider request. Existing indexes retain their recorded windowing configuration and cached vectors; [older E5-windowed indexes](operations.md#continue-an-older-semantic-index) need an optional tokenizer only when extending or rebuilding them. Ordinary search combines exact and semantic retrieval; query embeddings may incur a small charge. For a wholly local query:

```sh
./bin/library search 'a distinctive phrase' --exact --json
```

To prevent subsequent semantic provider requests while retaining cached work:

```sh
./bin/library semantic disable
```

An in-flight request may finish and settle normally. Re-enabling does not reset the initial-build allowance or discard completed embeddings. Status reports actual coverage; an incomplete index is never equivalent to a fully indexed collection.

## Enable metadata review

To remember automatic review for future imports:

```sh
./bin/library review enable --accept-budget --timezone America/Chicago
./bin/library review status --json
```

This sets the future-import default. It does not review existing books automatically. Each new intake records its resolved permission; use `--no-review-metadata` to skip review for one import or `--local-only` to skip both paid stages. See [intake choices](intake.md#choose-processing-for-an-import).

To turn off the future-import default:

```sh
./bin/library review disable
```

**This does not cancel already-authorized jobs.** Pause them explicitly on the Intake page or with `intake pause INTAKE_ID`. You can still explicitly request a one-off review when the automatic default is off. The browser's manual AI-review action is also a separate request and requires accepted spending limits.

Automatic review examines bounded evidence and can apply eligible corrections as provisional assistant work. It preserves user edits and verification; uncertain findings remain for your review. Accepting a suggestion, saving a correction, and verifying it against source evidence are different actions.

Review currently uses `gpt-6-luna` with bounded requests. A complete review reserves up to $0.75 conservatively; this is not its expected price. The implementation limits model requests and web-tool use, keeps uncertain costs, and does not silently switch to another model when access fails. See the [release verification record](release.md) for the model-contract and pricing verification status.

The price table was checked against [official OpenAI pricing](https://developers.openai.com/api/docs/pricing) on 2026-11-09: large embeddings cost $0.13 per million tokens; standard review-model input/output rates are $0.10/$0.50 per million tokens, with separately accounted cached input, cache writes, and web-search use. Pricing can change; the ledger uses the application's recorded rates and conservative reservations rather than a live provider bill.

## What the spending controls do not cover

Reading Room's ledger covers its own API calls. It does not account for agent host subscriptions (Antigravity, Codex, or Claude Code), Bookshare subscriptions, other applications sharing the key, or provider charges unrelated to this library. The local service and key are under your account's control; do not expose the server on a network or place credentials in frontend environment variables.
