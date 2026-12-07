# Operations and troubleshooting

These commands run from the checkout. They do not require activating `.venv`. The saved checkout binding selects your library unless you explicitly override it.

## Start and stop

Double-click **Reading Room.app** in the checkout folder, or run:

```sh
./bin/library doctor --json
./bin/library app
```

The window shows the same interface and address as the browser version. If no Reading Room server is running, the window starts one and stops it when you close the window or press **Control-C** in its terminal; the authorized intake worker stops with it. If this library's server is already running (for example the login service), the window reuses it and leaves it running. It refuses to open over a different library's server or an unrelated program on the port.

The app's first launch may ask for permission to open files in your Documents folder; choose **Allow**. If it was denied, enable **Reading Room** under System Settings → Privacy & Security → Files and Folders. The launcher records its last run in `.reading-room/app.log` and shows an alert if it cannot start. Setup regenerates the app only when its sources change, which keeps that permission. `.venv/bin/python scripts/build_mac_app.py` rebuilds it manually. The app finds its checkout by location, so it keeps working if you move the whole checkout folder, but not if you move the app out of it.

For a browser tab instead:

```sh
./bin/library serve
```

Open the printed loopback address. Stop a foreground server with **Control-C** in its terminal. Closing the browser does not stop the server or its authorized intake worker.

If another instance uses the default port, inspect it before starting a duplicate. For a deliberately separate manual instance, use `serve --port 18766` or `app --port 18766`; the generated citation links follow that override.

## Start at login

First confirm manual startup works, then stop that foreground server with **Control-C** so the login service can use its port. Install the optional user LaunchAgent:

```sh
./bin/library autostart status --json
./bin/library autostart install --json
```

The agent uses absolute executable and library paths. If paid features are enabled, configure the private `openai_env_file` reference first: a login service does not inherit the key exported in your terminal. See [credentials](configuration.md#credentials).

Installation reports existing service and port conflicts instead of replacing unrelated services. Status reports the managed service and paths for inspection. After moving the checkout, remove and reinstall its managed agent so it does not point to the old location.

To stop and remove this installation's login service:

```sh
./bin/library autostart remove --json
```

This leaves books and library state intact. A pre-existing service from an older installation is not silently removed; inspect the reported conflict and manage that service deliberately.

## Update

1. Make a current backup as described below.
2. Stop the foreground server, or remove this installation's optional login service.
3. Update the application while keeping your existing books folder and settings:

   - **Guided installation:** re-run the one-line installer from the [quickstart](quickstart.md#1-install-with-one-command). It preserves your books folder, `.library` settings and records, `.reading-room/local.json`, and unchanged `Reading Room.app` permissions.
   - **Developer Git checkout:** pull and rebuild from source:

     ```sh
     git pull --ff-only
     ./bin/setup --root "/absolute/path/to/your/books" --non-interactive --confirm-downloads --frontend build
     ./bin/library doctor --json
     ```

4. Restart manually, verify the shelves and status, then reinstall login startup if you use it.

If Git reports local modifications or divergent history, stop and review them; do not reset away your work. Developer source checkouts rebuild the frontend with `--frontend build` after frontend edits; guided installs verify and unpack the release's prebuilt frontend archive. The skill symlinks follow the updated checkout automatically, but Codex may need to refresh discovery.

Read release notes before restoring an older application version against newer private state. Rebuilding an index is not the same as rolling back a state-format migration.

### Continue an older semantic index

New OpenAI semantic indexes use the runtime's `tiktoken` tokenizer and do not need a local language model or PyTorch. Older installations may have an OpenAI index built with the earlier E5 windowing tokenizer. Existing vectors, cached work, and query access remain usable; updating the application does not automatically split the text differently or pay to re-embed it.

To extend or rebuild an older E5-windowed index, install the optional compatibility tokenizer from this checkout:

```sh
.venv/bin/python -m pip install -e '.[legacy-tokenizer]'
```

This adds Transformers and SentencePiece, not PyTorch or a local embedding model. First use may download the pinned public tokenizer assets needed by that index. It does not grant permission to send source text or start a paid build. Keep the old index's recorded tokenizer revision and caches; do not delete them to force the new windowing scheme. Ordinary querying of the existing OpenAI index does not need this compatibility installation.

## Inspect and compact local storage

```sh
./bin/library storage --json
./bin/library storage compact --json
```

The first command is read-only. It reports logical and allocated disk usage,
current free space, the 1 GB safety margin, projected exact and semantic build
peaks derived from the current artifacts on disk, recognized obsolete indexes,
legacy structure caches eligible for compression, and paths that cannot safely
be classified. `library status --json` and the **Library status** page report
the same free-space and build-peak numbers. Measurements are a point-in-time
view; concurrent indexing may change them. `reclaimable_bytes` counts known
disposable files, while `compressible_bytes` is the input size of eligible
legacy caches, not a promise of compression savings.

Before an exact or semantic build stage writes its derived files or reserves
paid requests, the library checks whether the projected peak fits inside current
free space minus the safety margin. When space is insufficient, the CLI, the
Reading Room interface, and intake jobs refuse to start that build stage and
report the free space, safety margin, available space, estimated peak, and
shortfall. The refused stage writes no index files and reserves no paid funds;
if `library sync` already published the exact index earlier in the same run and
only the semantic stage is refused, that exact index remains available while the
refused semantic stage writes nothing and reserves no paid funds. Free disk
space or run `library storage compact` (or run `library sync --exact` if only
text indexing fits), then retry or resume.

`storage compact` takes the publication locks and replans before changing
anything. It removes obsolete exact generations and unreferenced per-book
shards, compresses recognized legacy structure caches losslessly, and removes
eligible obsolete structure caches, semantic generations, unreferenced semantic
shards, and retired legacy snapshots. Exact and semantic cleanup defer while
active searches or readers are using their files. Deferred work and unknown
paths remain visible in the command output; retry after active work finishes.
Missing or inconsistent ownership information is preserved for review. This
command neither rebuilds an index nor makes paid requests.

Exact indexing keeps its current and previous generation using immutable
per-book shards under `.library/generations/shards/` referenced by lightweight
generation manifests. Adding, changing, or removing one book updates only that
book's shard, while the retained rollback generation shares unchanged books
without duplicating them. Within each shard, paragraph text is stored once
(without duplicating it inside per-block metadata) and repeated file paths,
heading paths, locator members, and section defaults live once per file,
section, or book. Older single-file exact generations remain readable until a
normal sync replaces them and normal generation retention retires the older
copy. `storage` reports shared and unique exact usage without double-counting
shared or hardlinked files. Structure caches use gzip and retain references from
the retained exact generations; maintenance also runs after a successful or
unchanged exact sync.

Semantic indexing likewise keeps its current and previous generation using
immutable per-book semantic shards under `.library/semantic/shards/` (each pair
holding one book's USearch vector index and compact window lookup table without
duplicating passage text) referenced by lightweight generation manifests.
Adding, editing, retitling, or removing a book embeds only new or changed
windows (reusing cached paid vectors without repeating paid requests) and
updates only the affected book's shard while the retained rollback generation
shares unchanged books without duplicating them. The pre-build free-space guard
likewise budgets only new or changed shards (plus manifest and cache growth)
for incremental sharded updates, while forced full rebuilds budget all target
shards. Non-semantic metadata edits
and verified renames reuse unchanged semantic shards directly. `storage`
reports shared and unique semantic usage without double-counting shared or
hardlinked files along with a pre-build incremental peak disk estimate
(`estimated_peak_disk_bytes`); semantic build results report measured
`written_bytes`, `shared_bytes`, `reused_works`, and `rebuilt_works`, together
with `estimated_peak_disk_bytes` (the pre-build estimate) and `peak_disk_bytes`
(a conservative build-time upper-bound estimate derived from measured written
files, cache growth, and largest single-shard temporary overhead). Older monolithic
semantic generations (whether using shared `snapshots/*.sqlite3` maps or
generation-local `windows.sqlite3` files) remain readable and cleanly
upgradeable from the paid embedding cache without repeat paid requests, and are
retired through normal generation retention once superseded.

Interrupted exact and semantic builds and deletions record their owned temporary
files, so later maintenance can resume cleanup. Unrecognized legacy leftovers
are not automatically treated as disposable. Cleanup preserves original books,
paid embedding and query caches, the frozen pilot, permissions, cost records,
curation, selections, citation history, and research-use records. Extraction
caches are outside this compaction command's scope.

For obsolete optional development dependencies, see
[recreating the development environment](development.md). Do not delete the
whole `.library` directory to reclaim space.

## Back up and restore

Stop the server before taking a consistent backup. Back up the **whole books directory, including hidden `.library` state**, plus retained downloads/provenance stored elsewhere. Preserve your credential file separately in appropriate private storage. The source checkout alone is not a library backup.

Important durable records include catalog and acquisition identities, intake permissions/results/receipts, curation, saved selections, passage history, courses and projects, research-use events, focuses, taxonomy, review drafts, configuration, and the cost ledger. Paid embedding caches should also be retained: they avoid unnecessary repeat charges.

To restore:

1. Stop the server and keep a copy of the current state.
2. Restore the book directory and its matching `.library` backup together, ideally at their original absolute paths. Durable provenance and source identities can contain paths.
3. Restore or update the credential-file reference without copying a key into configuration.
4. Run `doctor`, then `status`. If necessary, rebuild local indexes:

   ```sh
   ./bin/library sync --rebuild --exact --json
   ```

5. Inspect the result before deliberately resuming paid work.

The exact rebuild preserves original books and durable editorial history. Do not delete `.library` to fix an index: that would discard much more than a cache. Restoring onto different paths can require explicit reconciliation; do not bulk-edit identity/provenance records or assume old links transferred correctly.

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| `bin/library` cannot find Python | Run setup and check that `.venv/bin/python` exists. A moved or deleted checkout also breaks installed skill links. |
| UI says the frontend is missing | Run `./bin/setup --confirm-downloads` to install the verified prebuilt release assets, or `npm --prefix frontend ci` and `npm --prefix frontend run build` in a developer checkout, then restart. |
| Library path is missing or wrong | Run `doctor`; check `--root`, `LIBRARY_ROOT`, and `.reading-room/local.json` in that precedence order. |
| Address already in use | Check `autostart status`; stop the intended process or choose another loopback port. Do not kill an unknown process blindly. `library app` reuses a server already running for the same library. |
| Reading Room.app does nothing or shows an alert | Read `.reading-room/app.log`. If the log says “Operation not permitted”, allow **Reading Room** under Privacy & Security → Files and Folders. Rerun `./bin/setup` if the app is missing. |
| Intake remains queued | Keep the Reading Room open (Reading Room.app, `library app`, or `serve`). The development API and demo do not run production intake work. Refresh status explicitly. |
| Text works but semantic results are absent | Check `semantic status`, coverage, authorization, credential readiness, and accepted budget. Enablement alone does not build the index. |
| Review did not run | Check the intake's saved permission, not only the current future-import default. Use `intake review INTAKE_ID` for a deliberate later review. |
| Budget/provider pause persists | Inspect the reason and remaining allowance; fix the cause and explicitly resume. A new month does not automatically resume a paused job. |
| Sync or intake refused for low disk space | Check `library storage --json` or **Library status** for current free space, the safety margin, and the projected build peak. Free disk space or run `library storage compact`, then retry or resume. The refused build stage writes no index files and reserves no paid funds; if `library sync` already published the exact index before the semantic stage was refused, that exact index remains available. |
| API key works in terminal but not at login | Configure `openai_env_file`; `launchd` does not inherit interactive shell exports. |
| A citation has missing metadata | Read the source and correct/verify the appropriate scope. Reindexing does not establish an unknown author or page number. |
| A skill installer reports a conflict | Preserve the existing skill; inspect its source and choose deliberately. Installation never merges or replaces customized skills. |

Provider access errors do not trigger an automatic model substitution. Exact search, reading, and manual editing remain available. Do not paste full logs into an issue without checking them for paths, excerpts, identifiers, and credentials.

## Uninstall

Remove the managed login service and global skill links first:

```sh
./bin/library autostart remove --json
.venv/bin/python scripts/manage_skills.py uninstall
```

Stop any manually started server. You can then remove the checkout and its `.venv`/frontend dependencies. These commands do not remove books, private library records, original downloads, or credentials. Keep those unless you separately choose to delete them after verifying a backup.
