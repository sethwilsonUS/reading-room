# Development

The supported development environment is macOS, Python 3.12–3.15 (Python 3.12 avoids source builds such as Python 3.15's `numkong`), and Node.js 24.15.0 or newer within 24.x (recommended). The locked frontend also permits 22.22.2+ within 22.x or 26.0.0 and newer, matching the package engine range. Start with [developer setup](quickstart.md#for-developers-build-from-source) (`./bin/setup --frontend build`), then install the locked development dependencies using the commands below.

## Architecture

```text
Agent skills (Antigravity, Codex, Claude Code) / Agent CLI / Reading Room UI
                                |
                          Python service
                                |
 acquisition → extraction → source structure → exact index
                                |                 |
                       durable corrections   optional embeddings
                                |
                        reading and citations

 optional review → proposals / eligible provisional corrections
```

`src/book_library` owns the service, storage, extraction, attribution, citations, intake worker, paid-request accounting, per-source AI permissions, Project work records, and the zero-dependency Agent CLI and in-app pointer-only checkpoint (`agent_checkpoint.py`, `agent_cli.py`, `ai_policy.py`, `passage_pointers.py`). `frontend` owns the React/TypeScript interface. FastAPI serves the built assets and typed page APIs on loopback. Skills orchestrate acquisition and research through the same CLI/service boundary rather than maintaining another index or running an MCP server.

Original book packages are immutable inputs. Durable records under the selected library's `.library` are separate from derived text/index generations. A writer lock serializes publication of durable changes; completed index generations publish atomically. Review proposals, saved corrections, personal verification, and usage history have distinct meanings. Read the [glossary](../GLOSSARY.md) and [architectural decisions](adr/0001-source-structure-overlay.md) before changing those relationships.

The complete skill sources live in [`skills/`](../skills/README.md). Setup creates ignored relative links under `.agents/skills` for project skill discovery, and `scripts/manage_skills.py` installs managed links for user-wide (`~/.agents/skills`) or custom host skill folders (`--destination`). Edit the originals; keep generated discovery links out of Git and source archives.

## Install development dependencies

```sh
.venv/bin/python -m pip install -r requirements-dev.lock.txt
```

The normal lock excludes the experimental local embedding stack. Historical pilot code remains for compatibility, outside the supported setup. Do not run a benchmark or pilot against a personal library as a test fixture.

### Refresh an older environment

Setup updates installed dependencies but does not uninstall old optional packages. An environment used for the historical local-model pilot can therefore retain PyTorch and related packages that normal OpenAI search no longer needs.

To replace that environment, first stop the Reading Room window/server and any [managed login service](operations.md#start-at-login). From the checkout, move the old environment into ignored local work storage before running setup again:

```sh
mkdir -p _work/environment-backup &&
test ! -e _work/environment-backup/.venv &&
mv .venv _work/environment-backup/.venv &&
./bin/setup --non-interactive --confirm-downloads --frontend build &&
.venv/bin/python -m pip install -r requirements-dev.lock.txt &&
./bin/library doctor --json
```

Stop if the move or setup fails. The backup destination must be unused; never overwrite an earlier backup. Keep `.reading-room/local.json`, the books directory and its `.library`, and credential/tokenizer caches in place. Setup reuses the saved library location and permissions. Existing indexes built with the legacy tokenizer still need the [compatibility extra](operations.md#continue-an-older-semantic-index) before extending them; do not change their tokenizer or re-embed as part of environment cleanup.

Keep the old environment until diagnostics, tests, and a local reading check pass, then remove only `_work/environment-backup/.venv` to reclaim its space. To roll back a failed refresh, move the newly created `.venv` aside and restore the backup to its original `.venv` path; virtual environments are not usable at arbitrary relocated paths. This procedure does not clean or rebuild library indexes.

## Run checks

```sh
.venv/bin/python -m pytest -n auto -q
npm --prefix frontend run types
npm --prefix frontend run typecheck
npm --prefix frontend run lint
npm --prefix frontend test
npm --prefix frontend run build
npm --prefix frontend exec -- playwright install chromium
npm --prefix frontend run test:browser
.venv/bin/python scripts/check_docs.py
.venv/bin/python scripts/check_public_release.py --candidates
```

Python tests construct temporary synthetic EPUB/DOCX sources and mock providers. Use `-n auto` (`pytest-xdist`, included in `requirements-dev.lock.txt`) for parallel full-suite runs, or omit `-n auto` when running a single file or using `--pdb`/`-s`. Pytest treats `ResourceWarning` as an error: open SQLite through `book_library.storage.open_sqlite` (or `connect` for read-only index generations) inside a `with` block, which closes the connection. The standard `sqlite3.connect` context manager only commits. Browser tests run a disposable server on port 18767 with paid work and the production intake worker disabled. They must not use real books or keys. Automated accessibility checks supplement, rather than replace, keyboard and screen-reader review.

`library app` (`src/book_library/desktop.py`) wraps the same server in a pywebview window; see [ADR 0008](adr/0008-native-desktop-window.md). `Reading Room.app` is generated from `macos/` by `scripts/build_mac_app.py` during setup and is not committed. Rebuild it with `--force` after editing those sources if setup has not run.

API type generation is offline: it exports the FastAPI schema without opening a real library or starting the worker. Commit the generated OpenAPI/TypeScript contracts with relevant API changes. Frontend build output under `src/book_library/frontend_dist` is generated locally and excluded from Git.

### Continuous integration

The Verify workflow runs on `ubuntu-latest` for Python 3.12 and 3.15, the oldest and newest supported interpreters, executing the Python test suite in parallel (`pytest -n auto`). `Linux source release (Python 3.12)` runs developer source setup (`scripts/setup.py --allow-experimental-platform --confirm-downloads --frontend build --no-uv`, including `npm run types` and `npm run build` with typecheck), public boundary and documentation checks, the Python suite, frontend lint/unit/OpenAPI-drift checks, headless Playwright browser checks (`--with-deps chromium --only-shell`), the installed-source smoke test, and release-archive (`scripts/package_release.py` source + prebuilt frontend + `SHA256SUMS.txt`), sdist, and wheel content checks. The [Release workflow](../.github/workflows/release.yml) runs on `v*` tags to build, audit, verify, and publish the source archive, prebuilt frontend archive, and `SHA256SUMS.txt` to GitHub Releases. `Linux Python compatibility (Python 3.15)` installs the Python dependencies and runs the Python suite without repeating that shared release work. Because GitHub Actions runs on Linux, macOS-only launcher and applet checks (`Reading Room.app`, `tests/test_mac_app.py`, desktop window checks, and VoiceOver checks) run locally on macOS. Pip downloads and built wheels are cached per OS, architecture, interpreter, and lockfiles (with prefix fallback so dev-only lock updates keep compiled runtime wheels), npm downloads by the frontend lockfile, and Playwright's headless shell (`~/.cache/ms-playwright`) by Playwright version; installed environments are recreated for every job. New pushes cancel superseded runs for the same branch or pull request.

## Run the development servers

Stop the production server or remove the managed login agent first; Vite needs port 18765. Select a disposable library explicitly. In one terminal:

```sh
LIBRARY_ROOT="/absolute/path/to/disposable-library" npm --prefix frontend run dev:api
```

In another:

```sh
npm --prefix frontend run dev
```

Open [http://127.0.0.1:18765](http://127.0.0.1:18765). Vite proxies to a worker-disabled API on 18766 while preserving the public address and request-origin checks. Do not substitute `library serve --port 18766`: that starts the production intake worker and changes generated links.

Stop both processes, rebuild, and restart your normal service after frontend changes.

## CLI and HTTP interfaces

`library --help` and each subcommand's `--help` document accepted arguments. `--root` precedes the command; `--json` is available on service commands for agent use. There is no local or remote MCP server in this release: Antigravity, Codex, and Claude Code use the zero-dependency Agent CLI (`agent context`, `--project`/`LIBRARY_PROJECT`, `--agent-name`/`LIBRARY_AGENT_NAME`), which enforces exact-by-default search, `local_only` bounded excerpts, Course/Project AI policy, attributed Project work-record logging, and author-only governance guards. Prefer service methods and CLI JSON over reading private JSONL or SQLite internals directly.

The `/api/ui/` routes provide typed UI page data; existing `/api/` reading and citation contracts remain supported. Read-only GET routes must not enqueue work or make paid calls. Mutations use protected JSON actions; preserve loopback Host/Origin and CSRF checks. HTML/XML extracted from a book is untrusted data: escape it and never execute scripts or load source network resources.

Search submissions and paid reviews are explicit. Navigation, browser history restoration, automatic query retries, focus changes, and reconnects must not replay paid operations. Local review-draft autosave is distinct from applying a correction.

## Publication boundary

The repository and source package use explicit inclusion rules. Keep book files, retained downloads, `.library`, `.catalog`, `.reading-room`, credentials, reports, `_work`, and personal curation scripts out of both Git and packages. `.gitignore` alone does not prove a package is safe.

Run the repository's documentation/public-content checks before release, and inspect the actual archive contents. `--candidates` checks the working-tree allowlist before staging. With no flag, the check reads the **Git index's staged blob contents and file modes**, not the current working-tree files: stage the intended release first and check again after any staged changes. Unresolved entries and non-regular files are rejected. Use `--archive /absolute/path/to/archive` to inspect a built source package or wheel. Synthetic fixtures must be clearly labeled; never make a real book excerpt into a test or screenshot for convenience. See [release procedure](release.md) and [contributing](../CONTRIBUTING.md).
