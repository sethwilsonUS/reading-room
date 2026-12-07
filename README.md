# The Reading Room

A local research library for finding passages, reading them in context, and keeping track of what the sources actually support.

The Reading Room combines a Python indexing service, a browser interface, and a zero-dependency **Agent CLI** with bundled skills for Antigravity (Gemini), Codex, and Claude Code. It preserves contributor roles, source locations, uncertain metadata, per-source AI processing permissions, and your corrections instead of treating every search result as a verified citation.

Browse the complete [skills and their reference guides](skills/README.md) directly in the repository. Setup links them under `.agents/skills` for project discovery, and `scripts/manage_skills.py` can install links for user-wide or custom host skill folders. There is **no local or remote MCP server** in this release; the Agent CLI is the supported host-agnostic interface.

**The Reading Room is a local macOS application.** Books and private library records stay on your Mac, outside this repository. No books, Bookshare membership, agent-host access, or AI provider usage are included.

## Install and try it

On macOS, open **Terminal** and paste one line (no Python installer, Node.js, Git, or Xcode needed):

```sh
sh -c "$(curl -fsSL https://raw.githubusercontent.com/sethwilsonUS/reading-room/main/scripts/install.sh)"
```

The installer shows everything it will download (`uv`, pinned Python 3.12, the verified release files, and verified prebuilt web-interface assets) and asks before downloading. It creates **Reading Room.app** in your app folder (default `~/Applications/Reading Room`), preserves existing libraries and settings on re-run, and opens the app. See the [quickstart](docs/quickstart.md) for step-by-step plain-language instructions.

Developers who want to clone and build the web interface from source can follow [For developers: build from source](docs/quickstart.md#for-developers-build-from-source) (`git clone`, `./bin/setup --frontend build`, Python 3.12–3.15, and Node.js 24.15.0+ recommended).

To try the built-in demonstration library first (invented text in a temporary read-only folder, with paid processing disabled):

```sh
"$HOME/Applications/Reading Room/bin/library" demo
```

Open the address printed by the demo, normally [http://127.0.0.1:18768](http://127.0.0.1:18768), and search for **copper birds**. Press Control-C in Terminal to stop it.

To open your own library afterward, double-click **Reading Room.app** inside your app folder, or run `"$HOME/Applications/Reading Room/bin/library" app` (or `./bin/library app` inside a source checkout).

The library opens in its own window; closing the window stops the server it started. The first launch may ask for permission to open files in your Documents folder. Prefer a browser tab? `bin/library serve` serves the same interface at [http://127.0.0.1:18765](http://127.0.0.1:18765). Follow [your first book](docs/quickstart.md#add-your-first-book) to add a permitted EPUB, DOCX, or PDF (text-layer or scanned on macOS). The server listens on your computer only.

## What works locally

- Exact-text search, shelves, structured reading, book contents, and Scripture reference indexing (`library scripture passage` and the `/scripture` passage view supporting explicit citations and bounded contextual references using English versification; Hebrew/LXX mapping and unmarked allusions remain deferred).
- Chicago notes-and-bibliography citation drafts, with missing or uncertain information marked for review.
- A zero-dependency **Agent CLI** for Antigravity (Gemini), Codex, and Claude Code: read-only `library agent context --project PROJECT_ID --agent-name HOST_NAME --json`, exact-by-default agent search (`--with-context --json` attaches source text and citation drafts), attributed Project work-record capture via `--project`/`LIBRARY_PROJECT` and `--agent-name`/`LIBRARY_AGENT_NAME`, per-source `local_only` bounded excerpts, Course/Project AI policy enforcement, and author-only governance guards. No MCP server or MCP SDK is required or included.
- Editable metadata, research focuses, classifications, and separate research-use history.
- Private Courses (term, pasted syllabus Project AI policy, machine-readable AI policy restrictions, and required/recommended reading list) and Projects (inside a Course or standalone) referenced by stable identity from research-use history, with a reviewable, reversible migration workflow for legacy free-text labels.
- Tamper-evident, append-only Project work records (on by default for Course projects, optional and off by default for standalone Projects), capturing explicit author actions in enabled projects (unit- or passage-scoped “Mark as read”, source selections, quotation/citation verifications, and notes—never inferred from passive page views), live-recorded **Project Assistant chats** and whole linked **Course** or **Private chats**, **Check & Proofread Studio** quotation/footnote checks and proofreading passes, automatic attributed Agent CLI logging, Manual AI entries, whole byte-identical Antigravity and Codex conversation imports linked across one or more projects, visible export redactions (global or export-scoped without altering originals), configurable retention dates with explicit confirmed deletion (never auto-deleted), integrity verification, paste-ready **Record stamps** (work record references) with offline continuity verification, **Ready-to-submit checks**, a resumable guided **Finish and submit** checklist (local AI disclosure template, optional pre-seal Record stamp, submission sealing, and Record packet export with a plain-language "How to check" page), self-contained **Record packets**, and screen-reader-friendly HTML and Markdown timeline exports that present the author's own work first.
- Durable source selections and corrections that survive index rebuilds.
- Local storage reporting and cache compaction without rebuilding indexes or making paid requests.

Optional OpenAI features add **semantic search** and **metadata review**. They have separate opt-ins and share configured spending controls. A fresh installation makes no paid requests, even if an API key is already in your environment. [Understand AI, privacy, and costs](docs/ai-and-privacy.md) before enabling either feature.

## Choose a guide

| I want to… | Start here |
| --- | --- |
| Install and try the app | [Quickstart](docs/quickstart.md) |
| Use Antigravity, Codex, or Claude Code with my library or Bookshare | [Agent CLI and skills](docs/codex.md) |
| Add a local book or accessible export | [Acquisition and intake](docs/intake.md) |
| Search, read, cite, and correct information | [Everyday use](docs/using-the-library.md) |
| Keep or review a Project work record and sample Record packet | [Work-record guide](docs/work-record-guide.md) and [sample Record packet](examples/work-record-sample-packet/index.html) |
| Verify a Record packet or inspect the offline verifier | [Record packet format](docs/work-record-bundle-format.md) and [offline verifier](examples/work-record-verifier.html) |
| Set paths, keys, limits, or ports | [Configuration reference](docs/configuration.md) |
| Understand optional paid processing | [AI, privacy, and costs](docs/ai-and-privacy.md) |
| Start at login, update, back up, or troubleshoot | [Operations](docs/operations.md) |
| Change the code or contribute | [Development](docs/development.md) and [Contributing](CONTRIBUTING.md) |
| Check support and accessibility boundaries | [Known limitations](docs/limitations.md) |

## Project status

This is a personal open-source project by Seth Wilson. Issues and contributions are welcome; response times and ongoing support are best effort. The supported preview is macOS, source installation, and local Agent CLI workflows across Antigravity, Codex, and Claude Code. Other operating systems, hosted access, a local or remote MCP server, and a direct ordinary-ChatGPT connection are outside this release.

Keyboard and screen-reader access matter here. Exact quotation selection in the UI currently depends on mouse highlighting; passage and whole-section citation routes are available separately. Read the [accessibility limitations](docs/limitations.md#accessibility) rather than assuming a comprehensive conformance claim.

Original code, skills, and documentation use the [MIT license](LICENSE). Books remain subject to their own rights. Third-party components retain their own licenses; see [dependency and asset notices](NOTICE.md). The project is independent of Bookshare and OpenAI.
