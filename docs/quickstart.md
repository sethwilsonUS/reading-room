# Quickstart

The Reading Room runs locally on your Mac. Your books, reading notes, citations, and work records stay on your computer, and no account or API key is needed to start.

You do **not** need to install Python, Node.js, Git, or Xcode. You only need a Mac and an internet connection for the initial download.

> Looking to modify the code or build from source? Skip down to [For developers: build from source](#for-developers-build-from-source).

## 1. Install with one command

1. Open **Terminal** on your Mac: press **Command-Space**, type **Terminal**, and press **Return**.
2. Paste this one line into the Terminal window and press **Return**:

   ```sh
   sh -c "$(curl -fsSL https://raw.githubusercontent.com/sethwilsonUS/reading-room/main/scripts/install.sh)"
   ```

   You can inspect [`scripts/install.sh`](../scripts/install.sh) in the repository before running it.

3. Answer three short questions:
   - **Where to put the Reading Room app:** press **Return** to accept `~/Applications/Reading Room`, or type another folder.
   - **Where to keep your books:** press **Return** to accept `~/Documents/Reading Room`, or type another folder outside the app folder.
   - **Confirm downloads:** before downloading anything, the installer lists every item it plans to fetch and asks **Download these files and install The Reading Room? [y/N]**. Type **y** and press **Return** to continue, or press **Return** to cancel without changing anything.

Here is what the installer downloads once you confirm:

- **The Reading Room application files** for the current release (verified with a published SHA-256 checksum).
- **`uv`** (if not already installed), a small helper stored in `~/.local/bin` that manages Python without touching system software or your shell profile.
- **Python 3.12**, fetched automatically by `uv` so everything installs from ready-made packages with no Python installer and no Xcode prompt.
- **The Reading Room's Python packages**, kept inside the app folder's private environment.
- **The prebuilt Reading Room interface** from the GitHub release (verified with a SHA-256 checksum), so you never need Node.js.

When setup finishes, it creates **Reading Room.app** inside your app folder and opens **The Reading Room** automatically.

- **First-launch welcome tour:** on a brand-new library, the app opens a short, skippable **Welcome** tour to confirm or change your books folder, pick a theme and text size, see the five main places (Library, Projects, Chat, Check & Proofread Studio, and Finish and submit), try the read-only demonstration book in-app, and optionally open **AI assistant** settings. No welcome step turns on paid AI features, existing configured libraries are never interrupted, and you can reopen the tour anytime from **Help**.
- **First-launch permission:** macOS may ask whether **Reading Room** can access files in your **Documents** folder. Choose **Allow** so the app can read your books folder.
- **Opening the app later:** open Finder, go to `~/Applications/Reading Room`, and double-click **Reading Room.app**. Keep **Reading Room.app** inside that folder; you can drag it onto your Dock for one-click access.
- **Updating or re-running later:** pasting the same command again updates or repairs the app while preserving your existing books, settings, notes, citations, and work records. Setup never moves or scans your books, never adds login startup, starts new libraries with all paid AI features off, and preserves any existing library permissions and settings.

## 2. Try the demonstration library (optional)

If you want to explore the interface before adding your own books, run the built-in demonstration from Terminal:

```sh
"$HOME/Applications/Reading Room/bin/library" demo
```

Open the printed address in your browser, normally [http://127.0.0.1:18768](http://127.0.0.1:18768). Search for **copper birds**, open the match, read it in context, and inspect its citation draft. The demonstration prose and book details are invented examples, not quotations from a real book.

The results page shows one direct match from *The River and the Thread*, a notice that the query ran locally, and a link to read the passage in context. The screenshot below illustrates that state; all instructions also appear in text.

![Synthetic demo results for copper birds: one direct match from The River and the Thread, a local exact-search notice, and a link to read the passage in context.](images/demo-search.png)

The demo uses a temporary, read-only library with all paid AI features turned off. Press **Control-C** in Terminal to stop it; its temporary files disappear automatically. If port 18768 is busy, pick another:

```sh
"$HOME/Applications/Reading Room/bin/library" demo --port 18769
```

## Add your first book

Use a local EPUB, DOCX, or PDF (text-layer or scanned on macOS) that you are permitted to use. Bookshare users can also follow the [Bookshare workflow](codex.md#bookshare-workflow).

1. Keep your original download safe, and place a byte-identical copy in its own folder inside your books folder (for example, `~/Documents/Reading Room/Example Book/`).
2. Open **The Reading Room** by double-clicking **Reading Room.app** inside `~/Applications/Reading Room`. Keep the window open while your book is prepared.
3. In Terminal, queue the book for local-only indexing (replace the example path with your actual book folder):

   ```sh
   "$HOME/Applications/Reading Room/bin/library" intake --path "$HOME/Documents/Reading Room/Example Book" --local-only --json
   ```

   For a non-licensed PDF, choose its durable AI permission explicitly, such as `--ai-permission local-only` (or `--ai-permission external-allowed`):

   ```sh
   "$HOME/Applications/Reading Room/bin/library" intake --path "$HOME/Documents/Reading Room/Example Book" --ai-permission local-only --local-only --json
   ```

4. In the Reading Room window, open **Intake** to check progress (refresh to see updates), then find the book on the shelves.
5. Search for a distinctive phrase from the book, read the passage in context, and inspect the citation warnings.

You can also check queue and library status from Terminal:

```sh
"$HOME/Applications/Reading Room/bin/library" intake status --json
"$HOME/Applications/Reading Room/bin/library" status --json
```

If you want immediate local exact indexing without queuing an intake record, run `"$HOME/Applications/Reading Room/bin/library" sync --exact`. See [acquisition and intake](intake.md) for split books, provenance, and review options.

## Next steps

- [Learn everyday search, reading, citations, and work records](using-the-library.md).
- [Read the student and instructor guide to work records and try the sample Record packet](work-record-guide.md).
- [Understand optional AI features, privacy, and spending limits](ai-and-privacy.md) before turning on any cloud AI assistant or semantic search.
- [Set up the Agent CLI and skills](codex.md) if you use Antigravity, Codex, or Claude Code.
- [Back up your library](operations.md#back-up-and-restore) or [configure start at login](operations.md#start-at-login).

Closing the **Reading Room** window stops the local server it started; it never deletes your books or library records.

---

## For developers: build from source

Developers keep the full source-checkout and local frontend build path.

### Prerequisites

- **macOS** (Linux works for testing with `--allow-experimental-platform`, without `Reading Room.app`).
- **Git** and **Python 3.12–3.15** (or `uv`, which provides pinned Python **3.12** automatically after confirmation). On Python 3.15, one locked dependency (`numkong`, used by the vector index) builds from source and requires the Xcode Command Line Tools (`xcode-select --install`); Python 3.12 avoids source builds.
- **Node.js** (only needed to build the web interface locally): **24.15.0+ within 24.x** is recommended. Locked frontend dependencies support **22.22.2+ within 22.x**, **24.15.0+ within 24.x**, or **26.0.0+**.

### Clone and build locally

```sh
git clone https://github.com/sethwilsonUS/reading-room.git
cd reading-room
./bin/setup --frontend build
```

Or specify the books directory non-interactively (including explicit download confirmation):

```sh
./bin/setup --root "$HOME/Books/ReadingRoom" --non-interactive --confirm-downloads --frontend build
```

How `./bin/setup` handles Python and the web interface:

- **Python (`uv` or local interpreter):** `bin/setup` prefers an already-installed `uv`-managed Python `3.12`, then `python3.12` through `python3.15` on `PATH`. It never downloads Python or packages unattended; in interactive mode it lists planned downloads and asks before proceeding, and unattended `--non-interactive` runs require `--confirm-downloads`. Pass `--no-uv` to use the active interpreter and `pip` instead of `uv`.
- **Web interface (`--frontend auto|prebuilt|build`):**
  - `--frontend auto` (default): inside a developer Git checkout (`.git` present, without explicit release overrides), builds locally from source so local UI/API edits are never masked; in a release install folder, tries to download and SHA-256-verify the release's prebuilt frontend archive when downloads are confirmed (or from `--frontend-release-dir`), and falls back to a local `npm` build **only** when a supported Node.js installation is present. Any checksum or archive verification failure stops immediately without falling back.
  - `--frontend prebuilt`: installs only verified prebuilt release assets (never needs Node.js).
  - `--frontend build`: always runs `npm ci`, `npm run types`, and `npm run build` locally.
- **Local state:** setup creates `.venv`, stores your chosen books folder in ignored `.reading-room/local.json`, links [`skills/`](../skills/README.md) into ignored `.agents/skills`, builds **Reading Room.app** on macOS, and initializes `.library` inside your books folder without enabling paid features. Re-running preserves existing library records and settings.

Verify the checkout:

```sh
./bin/library doctor --json
./bin/library demo
./bin/library app
```

Continue to [Development](development.md) to install locked test/lint dependencies (`requirements-dev.lock.txt`) and run the verification suite.
