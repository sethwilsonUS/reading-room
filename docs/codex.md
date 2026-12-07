# Agent CLI and skills (Antigravity, Codex, and Claude Code)

The Reading Room supports local agent workflows across **Antigravity (Gemini)**, **Codex**, and **Claude Code**—plus any other local assistant with terminal access—through one zero-dependency **Agent CLI** and bundled skill set. Reading Room itself does not require an agent host: its window, browser interface, and CLI work independently.

There is **no local or remote MCP server** in this release. Do not configure an MCP host or look for a `library mcp` command; all supported agent hosts invoke the local CLI directly through the skill launcher (`skills/library-search/scripts/library` or `./bin/library`).

There are three separate sign-ins or credentials:

| Credential | Purpose |
| --- | --- |
| Agent host sign-in | Run Antigravity, Codex, or Claude Code with local file and command access. |
| Bookshare sign-in | Search/download the accessible copies your account can obtain. |
| OpenAI API key | Optional Reading Room semantic search and metadata review, billed through the API account. |

Signing into an agent host does not configure an API key in Reading Room. Signing into Bookshare does not enable paid processing.

## Agent CLI workflow

Every project-backed agent session follows the same host-agnostic workflow, regardless of whether the host is Antigravity (`antigravity`), Codex (`codex`), or Claude Code (`claude-code`):

1. **Start read-only with `agent context`:**

   ```sh
   export LIBRARY_PROJECT=PROJECT_ID
   export LIBRARY_AGENT_NAME=antigravity   # or codex, or claude-code
   ./bin/library agent context --project "$LIBRARY_PROJECT" --agent-name "$LIBRARY_AGENT_NAME" --json
   ```

   `agent context` is a stateless, read-only snapshot: it does **not** persist session identity across commands, creates no work-record directory or entries, and returns active project metadata, inherited and effective code-enforced Course/Project AI policy restrictions (`ai_policy`), active author overrides, `local_only_excerpt_bounds`, work-record verification status, `agent_defaults`, and a clearly labeled `instructions` section containing the effective chat-activity rules (instructions for the host to follow—not enforced in code inside an external host), required citation style (`chicago_18`, more styles planned), and pasted syllabus AI statement. Chat-activity rules are active in project chats now (and planned for course chats when they arrive); external hosts receive them only as instructions, and they never weaken `forbid_all_ai` or `forbid_proofreading`.

2. **Keep `--project` / `LIBRARY_PROJECT` and `--agent-name` / `LIBRARY_AGENT_NAME` active on every library command:**
   Pass `--project` and `--agent-name`—or export `LIBRARY_PROJECT` and `LIBRARY_AGENT_NAME` in the shell environment—when calling `search`, `read`, `contents`, `read-unit`, `cite`, `cite-unit`, `cite-selection`, `create-selection`, `selection`, `annotate` (`--origin codex --status provisional`), `usage record`, `usage list`, and agent-dictated `work-record add-note`. Explicit CLI flags override environment variables, except that an active `LIBRARY_PROJECT` enforcing `forbid_all_ai` cannot be bypassed with a different `--project`.
   - **Automatically logged to enabled Project work records:** `search`, `read`, `contents`, `read-unit`, `cite`, `cite-unit`, `cite-selection`, `create-selection`, `selection`, `selection resolve`, `annotate`, `usage record`, and agent-dictated `work-record add-note` (attributed as `recorded by agent, pending author confirmation`) append attributed `ai_assistance` entries (and checkpoint `agent_policy_refusal` entries when refused) in `.library/work-records/`.
   - **Policy-checked and excerpt-bounded without appending allowed timeline entries:** exporting both variables also binds `status`, `books`, `browse`, `book`, `project show`, `work-record show`, `work-record list-conversations`, `work-record list-evidence`, `usage list`, `correction show|preview|set|evidence`, and author-only governance guards (logging `agent_policy_refusal` on checkpoint refusals when enabled, without writing entries for allowed inspection/draft calls).

3. **Exact-by-default search (zero surprise paid queries):**
   Whenever `--agent-name` or `LIBRARY_AGENT_NAME` is active, `library search` defaults to wholly local exact-text search (`--exact`) and makes zero paid API calls—even if semantic search is enabled for the library. Opt into semantic retrieval only with explicit `--semantic` or `--engine openai` when the user asks, the library has authorized it, and Project AI policy allows it.

4. **Honor `local_only` bounded excerpts and `policy_refused` errors:**
   - Sources marked `local_only` (and projects with narrowing Project AI policy caps) are capped to `max_excerpt_chars` and `max_excerpt_blocks` (default 600 characters / 3 blocks), with continuation (`read --offset`, `read-unit --cursor`, `read-unit --anchor`) and oversized `create-selection` calls refused. Top-level `bounded: true` / `bound_reason` markers appear on `search`, `read`, `read-unit`, `contents`, `cite*`, `create-selection`, `selection`, `usage record`, `work-record show`, `correction show`, and `correction preview` (plus refreshed `review` payloads from `correction set|evidence`); `status`, `books`/`browse`/`book`, `usage list` (per-item), and `project show` (nested `usage_entries`/`work_record`) scrub or bound nested fields without adding a top-level `bounded` key.
   - Blocked commands exit with status `1` and print a structured `code: "policy_refused"` JSON error on stderr (when `--json` is passed), including `rule`, `policy_source`, `explanation`, and `override_instructions`.
   - **Never bypass** bounded excerpts or policy refusals by reading raw `.epub`, `.docx`, `.pdf`, or `.library` files directly, fetching localhost `read_url` / web reader endpoints directly as an agent, or clearing `LIBRARY_AGENT_NAME`.

5. **Author-only governance commands:**
   When `LIBRARY_AGENT_NAME` (or `--agent-name` on commands that accept it) is set, governance, author-attestation, and paid-authorization commands fail closed with `code: "policy_refused"` (`rule: "author_only_governance"`): `agent policy configure`, all `course`/`project` mutations (`create`, `rename`, `update` including `--retain-until`/`--clear-retain-until`, `archive`, `unarchive`, `reading-*`, `override-add`, `override-revoke`), author-only `work-record` mutations and export (`enable`, `disable`, `default`, `mark-read`, `verify-quotation`, `confirm-note`, `edit-note`, `dismiss-note`, `attach-evidence`, `unlink-evidence`, `add-manual`, `add-entry`, `import-conversation`, `link-conversation`, `unlink-conversation`, `redact`, `unredact`, `acknowledge-ready-to-submit`, `acknowledge-pre-submission`, `unacknowledge-ready-to-submit`, `unacknowledge-pre-submission`, `delete`, `seal-submission`, `export-packet`, `export-bundle`, `export` — while `work-record show|list-conversations|list-evidence|verify|verify-packet|verify-bundle|stamp|fingerprint` and agent-dictated `work-record add-note` stay available under Project AI policy, with `add-note` marked `pending_confirmation`), `ai-permission set`, `budget configure`, `semantic enable|disable`, `review enable|disable`, `intake` mutations (`add`, `review`, `pause`, `resume`, `undo`), `sync` without `--exact`, `focus set`, `taxonomy set`, `usage import`, `usage migrate-*` (`migrate-status`, `migrate-propose`, `migrate-validate`, `migrate-apply`, `migrate-rollback`), `annotate` unless `--origin codex --status provisional`, and `correction unset|decide|recommendation|apply|discard|rebase` (plus `--verified yes` or editing an already author-verified draft field). Use `library sync --exact --json` inside an agent session for local text refreshes; only the author runs governance, Work-note confirmation/editing/dismissal, evidence attachment archiving, conversation archiving, redaction/deletion, or paid commands directly without `--agent-name` or `LIBRARY_AGENT_NAME` set.

6. **Verify attribution afterward:**
   Run `./bin/library work-record verify PROJECT_ID --json` and `./bin/library work-record show PROJECT_ID --json` to confirm an intact work record with every host (`antigravity`, `codex`, `claude-code`) attributed distinctly. To archive a complete Antigravity (`transcript_full.jsonl`) or Codex session transcript alongside the record, run `./bin/library work-record import-conversation --file PATH --project PROJECT_ID --json` directly as the author.

## Set up skills by host

The complete, browsable originals live in [`skills/`](../skills/README.md). Each includes its reference material; the download skill also includes a package-inspection helper. Their launcher (`skills/library-search/scripts/library`) resolves both file and directory symlinks physically and finds this checkout's Python environment and saved library path without requiring shell activation.

### Codex

1. Complete the [quickstart](quickstart.md).
2. Install or open the desktop app that provides Codex and sign in. The current [official desktop getting-started guide](https://learn.chatgpt.com/docs/app) describes installing ChatGPT, then choosing **Codex**; existing releases may use a Codex-branded app.
3. Open the Reading Room checkout as a local Codex project (setup creates relative links under `.agents/skills` for project discovery) or install user-wide links under `~/.agents/skills` (see below).
4. Allow the file access needed for this checkout and your books directory when Codex asks.
5. Look for `bookshare-find`, `bookshare-download`, and `library-search` in the skill picker. Restart or refresh skill discovery if newly added skills are not visible.

Codex's [official skill documentation](https://learn.chatgpt.com/docs/build-skills#where-codex-loads-local-skills) describes project and user discovery, including symlinked skill folders.

### Antigravity (Gemini)

1. Complete the [quickstart](quickstart.md).
2. Install user-level links into `~/.agents/skills` (`.venv/bin/python scripts/manage_skills.py install`), or install into another explicit Antigravity skill root with `--destination /absolute/path/to/skills`.
3. Grant workspace/terminal access to this checkout and your books directory, and instruct Antigravity to use `library-search` with `LIBRARY_AGENT_NAME=antigravity` (or `--agent-name antigravity`) and `--project PROJECT_ID` / `LIBRARY_PROJECT`.

### Claude Code

1. Complete the [quickstart](quickstart.md).
2. Install managed symlinks into Claude Code's skills folder:

   ```sh
   .venv/bin/python scripts/manage_skills.py install --destination "$HOME/.claude/skills"
   ```

   You can also point Claude Code directly at `skills/library-search/SKILL.md` in this checkout.
3. Run Claude Code with `LIBRARY_AGENT_NAME=claude-code` (or pass `--agent-name claude-code`) and `--project PROJECT_ID` / `LIBRARY_PROJECT` on library commands.

### Manage project and user skill links

To inspect or recreate just the checkout-local `.agents/skills` links without rerunning dependency installation:

```sh
.venv/bin/python scripts/manage_skills.py status --project
.venv/bin/python scripts/manage_skills.py install --project
```

Project links are generated local state, excluded from Git and source packages. Existing customized project skills are reported as conflicts and preserved. Edit the originals in `skills/` when contributing changes.

Try a prompt such as:

> Use library-search for project PROJECT_ID with agent name codex (or antigravity / claude-code). Start with `agent context`, check library status, then find passages about memory and place. Read the strongest results in context, honor any bounded excerpts or policy refusals, and distinguish direct support from possible connections. Do not enable paid features.

In agent mode (`--agent-name` or `LIBRARY_AGENT_NAME`), `search` defaults to wholly local exact-text search with zero paid calls. Ask explicitly for semantic search only when the library has authorized it and Project AI policy allows it.

Agents can get each result's surrounding source text and citation draft in one call with `library search QUERY --project PROJECT_ID --agent-name HOST_NAME --with-context --json`, prepare metadata corrections with `library correction`, and browse the shelves with `library browse`; see the [command reference](../skills/library-search/references/commands.md).

## Use the skills across projects

From this checkout:

```sh
.venv/bin/python scripts/manage_skills.py status
.venv/bin/python scripts/manage_skills.py install
```

The installer uses sibling symlinks in `~/.agents/skills` by default. It checks the whole bundle before changing anything, including older user-skill names under `~/.codex/skills`. Existing files, customized skills, or links to another checkout are conflicts, not permission to overwrite them. Resolve the reported conflict deliberately; do not delete a personal skill just to make installation succeed.

For an explicitly chosen skill directory (such as `$HOME/.claude/skills`), add `--destination /absolute/path/to/skills`. Avoid installing duplicate copies under different skill roots read by the same host.

Updating this checkout updates its linked skills. When updating from the initial preview layout, rerun setup (or `install --project`) first; it restores discovery paths used by older user-level links. After moving the checkout, reinstall the user-level links deliberately. Project links use relative paths and move with the checkout. To remove only this installation's managed user-level links:

```sh
.venv/bin/python scripts/manage_skills.py uninstall
```

Pass `--destination /absolute/path/to/skills` with `uninstall` to remove managed links from a custom directory. Uninstall leaves the checkout, books, private records, and unrelated skills intact.

## Bookshare workflow

Bookshare acquisition uses normal signed-in browser controls. The skills are instructions and local inspection tools, not a Bookshare API client or an independent downloader.

Use your host's supported browser control and sign into Bookshare yourself. A built-in browser has its own profile; an existing sign-in in another browser may not carry over. Browser permissions and UI labels can vary by app version. For Codex, follow the [official Browser guide](https://learn.chatgpt.com/docs/browser) or, for an existing Chrome profile, the [Chrome extension setup](https://learn.chatgpt.com/docs/chrome-extension#set-up-the-chrome-extension).

Example prompts:

> Use bookshare-find to check my Course reading list (`library course show COURSE_ID --with-holdings --json`) and local holdings, then find accessible editions of missing titles—preferring EPUBs with explicit print page markers—and give me a shortlist before downloading.

> Use bookshare-download to download the edition I selected. Retain the original, inspect the actual files with `inspect_book.py` (including EPUB page-list and Bookshare Web Reader deep-link readiness), place a byte-identical copy in my configured library with intake context JSON (`provider: "bookshare"` and mandatory numeric `provider_id`), and give me the exact `library intake --run-exact` command to run directly so you can track it with `intake status` and verify via Agent CLI.

The download skill strongly prefers EPUB over Word/DOCX whenever comparable (especially EPUB editions with explicit print page markers, enabling both printed-page citations and exact chapter/page Bookshare Web Reader deep links, while keeping `read.bookshare.org` out of citations). It inspects the actual edition with [`inspect_book.py`](../skills/bookshare-download/scripts/inspect_book.py), records discrepancies, and prepares source-neutral intake context (`provider: "bookshare"` requires a positive numeric `provider_id`, never an ISBN or URL; `--local-only` skips paid stages for that single intake, whereas `--ai-permission local-only` sets a durable per-source restriction for SMU Libraries / institutional licenses and is required explicitly on non-interactive PDFs without institutional context). Because `intake` mutations (`add`, `review`, `pause`, `resume`, `undo`) and `intake provenance set` are author-only when `LIBRARY_AGENT_NAME` is set, the agent hands off the exact `library intake --path ... --context ... --run-exact --json` command for you to submit directly without `LIBRARY_AGENT_NAME` (or in the Reading Room UI), tracks progress via `library intake status INTAKE_ID --json` (checking `worker_active`, `readiness.text` / `needs_ocr`, `skipped_local_only`, and `reason_code` such as `disk_space`), and runs Agent CLI post-intake verification (`agent context`, `book`, `search --exact --with-context`, `read`, and `cite`). It does not request your password, extract browser credentials, bypass access restrictions, or assume an MCP server or connector exists. A Bookshare account is needed for this acquisition route, not for using local books from other sources.

If agent browser access or download handling is unavailable, download manually through Bookshare and follow [manual intake](intake.md#manual-intake). Local research remains available through the CLI.

## Agent hosts, ChatGPT, and the local server

This preview supports local agent workflows (Antigravity, Codex, and Claude Code) with local filesystem and command access. Current OpenAI documentation may describe Codex within the ChatGPT desktop app; labels differ between releases. A normal web ChatGPT, Claude, or Gemini conversation does not gain access to your localhost library merely because you share a URL.

There is **no local or remote MCP server**, ChatGPT connector, or hosted endpoint in this release. Do not expose the local HTTP server publicly to work around that boundary. The zero-dependency Agent CLI (`bin/library` / `skills/library-search/scripts/library`) is the supported host-agnostic interface, preserving the localhost-only, single-user boundary without extra network listeners or MCP runtime dependencies. You can manually copy a citation or a permitted excerpt into another tool, but that is a separate data-sharing action.
