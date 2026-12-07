# Configuration reference

There are two configuration locations. The checkout's ignored `.reading-room/local.json` remembers the chosen library directory for its launcher. The library's private `.library/config.json` holds its settings and references to credentials. Neither belongs in Git.

Use supported commands for paid-feature settings rather than rewriting the configuration file. They validate values and preserve unrelated settings, authorizations, and accounting history.

## Paths and precedence

For `bin/library` and the bundled skill launcher, library-root precedence is:

1. `--root PATH` before the subcommand.
2. `LIBRARY_ROOT` in the process environment.
3. `library_root` in the checkout's `.reading-room/local.json`.
4. The current user's `~/Documents/Reading Room`.

```sh
./bin/library --root "$HOME/Books/OtherLibrary" status --json
```

A configured missing directory is an error for ordinary commands; it does not silently select another collection. Use `init` to initialize an intended new root. The direct Python `Library` interface accepts an explicit root; code outside the launcher should pass it or set `LIBRARY_ROOT` rather than assume a checkout binding.

## Environment variables

| Variable | Purpose and default |
| --- | --- |
| `LIBRARY_ROOT` | Book directory. Overrides the checkout binding; `--root` takes priority. |
| `LIBRARY_PROJECT` | Active Project ID for Agent CLI work-record logging and Project AI policy enforcement. Explicit `--project` takes priority, except an active `LIBRARY_PROJECT` enforcing `forbid_all_ai` cannot be bypassed with another `--project`. |
| `LIBRARY_AGENT_NAME` | Agent host/identity name (for example `antigravity`, `codex`, or `claude-code`) enabling Agent CLI safeguards (exact-by-default search, `local_only` bounded excerpts, Project AI policy enforcement, author-only governance guards, and agent work-record attribution). Explicit `--agent-name` takes priority on commands that accept it; `LIBRARY_AGENT_NAME` also governs `status`, `books`, `browse`, `book`, `project show`, `work-record show|list-conversations`, `correction`, and author-only CLI mutations. |
| `OPENAI_API_KEY` | Optional server-side OpenAI API key. If nonempty, takes precedence over credential files. It does not enable paid features. |
| `LIBRARY_OPENAI_ENV` | Path to a private environment file containing `OPENAI_API_KEY`. Used when the direct key is absent; overrides `openai_env_file`. |
| `ANTHROPIC_API_KEY` | Optional fallback Anthropic Claude API key for the in-app AI assistant when no Keychain entry is stored for `claude`. Does not enable the assistant. |
| `LIBRARY_ANTHROPIC_ENV` | Path to a private environment file containing `ANTHROPIC_API_KEY`. Used when `ANTHROPIC_API_KEY` and Keychain are absent; overrides `anthropic_env_file`. |
| `GEMINI_API_KEY` | Optional fallback Google Gemini API key for the in-app AI assistant when no Keychain entry is stored for `gemini`. Does not enable the assistant. |
| `LIBRARY_GEMINI_ENV` | Path to a private environment file containing `GEMINI_API_KEY`. Used when `GEMINI_API_KEY` and Keychain are absent; overrides `gemini_env_file`. |

There are no required application environment variables for the local quickstart and no frontend API-key variables. The root `.env.example` is documentation, not a file the application automatically sources. Do not put secrets in `frontend/.env` or `VITE_*` variables; frontend values can become browser code.

Development commands inherit `LIBRARY_ROOT`. Set it explicitly to a disposable library before running the Vite API companion, which does not rely on a shell's activated environment or infer your intended test collection.

## Credentials

Create a private file outside the checkout containing one assignment:

```dotenv
OPENAI_API_KEY=replace-with-your-own-key
```

The example is a placeholder, not a usable key. Restrict the actual file to your user account, then reference its absolute path with `LIBRARY_OPENAI_ENV` or `openai_env_file` in `.library/config.json`. For example, this is a **merge fragment**, not a replacement for an existing configuration:

```json
{
  "openai_env_file": "/absolute/private/path/reading-room.env"
}
```

Keep existing configuration fields when adding it. The key itself stays in the private file, not the JSON. The loader reads a value; it does not execute the file as a shell script. Diagnostics report credential readiness/source without printing the secret.

Credential precedence for semantic search and metadata review is direct `OPENAI_API_KEY` → file named by `LIBRARY_OPENAI_ENV` → configured `openai_env_file`. If a selected credential file is wrong or unreadable, fix that reference rather than expecting a different key source to mask it.

### In-app AI assistant credentials (macOS Keychain + fallback)

For the optional in-app AI assistant (`/settings/ai`), credentials live in the **macOS Keychain** (one entry per provider under service `com.reading-room.ai-provider`, accounts `openai`, `claude`, and `gemini`). Saving a key writes it directly to Keychain without passing the key in process arguments, and Reading Room exposes only presence, active source, and the last four characters. Deleting a key removes only that provider’s Keychain item.

If no Keychain entry is present for the selected provider (or on platforms without macOS Keychain), the assistant falls back to the power-user credential chain for that provider:

- **OpenAI:** `OPENAI_API_KEY` → `LIBRARY_OPENAI_ENV` → `openai_env_file`
- **Claude (Anthropic):** `ANTHROPIC_API_KEY` → `LIBRARY_ANTHROPIC_ENV` → `anthropic_env_file`
- **Gemini (Google):** `GEMINI_API_KEY` → `LIBRARY_GEMINI_ENV` → `gemini_env_file`

The **AI assistant settings** page and `./bin/library assistant status --json` always show which source is active. Saving or configuring a key never enables the assistant on its own; turning the assistant on is a separate recorded consent, switching providers turns the assistant off until you review the new provider’s terms and turn it back on, and assistant spending requires accepting the separate assistant monthly budget (suggested $10/month). API keys use pay-as-you-go developer billing and are separate from consumer chat subscriptions (such as ChatGPT Plus/Pro, Claude Pro/Max, or Google AI Pro/Ultra). API keys are never stored in `.library/config.json` and never accepted as CLI flags.

## Supported settings

| Setting | Meaning / how to change it |
| --- | --- |
| `local_base_url` | HTTP loopback address, default `http://127.0.0.1:18765`. Controls listener and citation links. |
| `openai_env_file` | Optional absolute OpenAI credential-file reference; no key value. |
| `anthropic_env_file` | Optional absolute Anthropic Claude credential-file reference for the in-app AI assistant; no key value. |
| `gemini_env_file` | Optional absolute Google Gemini credential-file reference for the in-app AI assistant; no key value. |
| `budget.initial_usd` | Accepted limit for the initial full-library embedding build; use `budget configure`. |
| `budget.monthly_usd` | Accepted shared monthly limit; use `budget configure`. |
| `budget.timezone` | IANA timezone for calendar-month accounting. New initialization detects the system zone when possible, otherwise UTC; review or choose it explicitly at opt-in. |
| `semantic.enabled` and `semantic.engine` | Semantic authorization and selected engine; use `semantic enable` / `disable`. Public setup supports OpenAI. |
| `metadata_review.enabled` | Remembered automatic-review default for future intake; use `review enable` / `disable`. |
| `assistant` | Optional in-app AI assistant consent (`enabled`, recorded timestamp/evidence), selected provider (`openai`, `claude`, or `gemini`), default curated level (`everyday` or `careful`), and optional custom model pricing settings. Never stores API keys; change via `/settings/ai` or `library assistant ...`. |
| `assistant_budget` | Separate monthly AI assistant spending limit (`monthly_usd`, suggested `$10`, explicitly accepted before spending), persisted accounting `timezone`, approval evidence, and per-question `tool_step_cap` (default `8`, allowed range `1`–`20`). Separate from `budget` and recorded in `.library/assistant-costs.jsonl`; change via `/settings/ai` or `library assistant budget` / `raise-limit` / `step-cap`. |
| `agent_policy.local_only_max_excerpt_chars` | Maximum excerpt characters returned per Agent CLI call for `local_only` sources (default `600`, allowed range `100`–`4000`); author-only change via `agent policy configure --local-only-max-excerpt-chars N`. |
| `agent_policy.local_only_max_blocks` | Maximum source blocks returned per Agent CLI reading call for `local_only` sources (default `3`, allowed range `1`–`10`); author-only change via `agent policy configure --local-only-max-blocks N`. |

The same file also contains schema/version and authorization bookkeeping, including approval evidence/times, accepted-budget records, and semantic initial-build completion. Preserve these fields. They are not a reset switch for spending or a shortcut to authorization.

Fresh paid settings are off. The $10/$10 suggestions become accepted limits only through explicit setup. Older libraries preserve their existing $50 initial / $25 monthly amounts and Chicago accounting unless deliberately changed; their past cost records are not rewritten.

## Port and address

Temporarily override the configured port:

```sh
./bin/library serve --port 18766
```

This process uses matching citation links without changing the saved address. To change the saved address, merge an appropriate `local_base_url` value into the private configuration and restart the service. Only HTTP loopback hosts (`127.0.0.1`, `localhost`, or `::1`) with a valid port and no path or credentials are accepted.

The application is not a remotely hosted or authenticated multi-user service. Binding publicly, tunneling it, or reverse-proxying it is outside the supported configuration. There is no local or remote MCP server in this release; supported agent hosts (Antigravity, Codex, and Claude Code) invoke the zero-dependency local Agent CLI directly with no extra network listeners.

## Useful checks

```sh
./bin/library doctor --json
./bin/library status --json
./bin/library agent policy status --json
./bin/library agent context --project PROJECT_ID --agent-name HOST_NAME --json
./bin/library budget status --json
./bin/library semantic status --json
./bin/library review status --json
./bin/library assistant status --json
./bin/library assistant meter --json
```

Doctor checks installation/configuration. Library status checks source freshness and indexing/metadata coverage. A configured credential is not proof that the provider account can use a model; errors leave local features available.
