# Reading Room skills

Browse the complete skills here, including their reference guides and helper scripts. You can read them without installing the application.

| Skill | What it does |
| --- | --- |
| [bookshare-find](bookshare-find/SKILL.md) | Checks local holdings and read-only Course reading lists (`library course show COURSE_ID --with-holdings --json`), then compares Bookshare editions—strongly preferring print-page-bearing EPUBs—before downloading. |
| [bookshare-download](bookshare-download/SKILL.md) | Guides authorized browser downloads, inspects EPUB page-list/deep-link readiness with `inspect_book.py`, requires numeric `provider_id` (`bookshare_reader_url` never enters citations), and hands off `--run-exact` / `--ai-permission` / `--local-only` intake before Agent CLI verification. |
| [library-search](library-search/SKILL.md) | Runs the zero-dependency Agent CLI to inspect active-project policy, search exact text, read bounded or permitted passages, check attribution, and draft citations. |

## Agent CLI workflow (Antigravity, Codex, and Claude Code)

All three skills operate over Reading Room's zero-dependency **Agent CLI** ([`library-search/scripts/library`](library-search/scripts/library)). There is **no local or remote MCP server** in this release; do not configure an MCP host or look for a `library mcp` command.

Every project-backed agent session follows the same host-agnostic protocol:

1. Export `LIBRARY_PROJECT` and `LIBRARY_AGENT_NAME` (for example `antigravity`, `codex`, or `claude-code`), then start read-only with `library agent context --project PROJECT_ID --agent-name HOST_NAME --json`. `agent context` is stateless (it does not persist identity across commands), creates no work-record directory or entries, and returns active project metadata, Course/Project AI policy restrictions, `local_only_excerpt_bounds`, work-record status, and `agent_defaults`.
2. Pass `--project` / `LIBRARY_PROJECT` and `--agent-name` / `LIBRARY_AGENT_NAME` on every library command (`search`, `read`, `contents`, `read-unit`, `cite`, `cite-unit`, `cite-selection`, `create-selection`, `selection`, `annotate`, `usage record`, `usage list`, and agent-dictated `work-record add-note`). Of those, all except `usage list` automatically append attributed `ai_assistance` entries (where `work-record add-note` stays `pending_confirmation` until Seth confirms or edits it) and checkpoint `agent_policy_refusal` entries when the project's work record is enabled; exporting both variables also binds `status`, `books`, `browse`, `book`, `project show`, `work-record show`, `work-record list-conversations`, `work-record list-evidence`, `usage list`, `correction show|preview|set|evidence`, and author-only governance guards (policy-checked and excerpt-bounded without appending allowed timeline entries).
3. Rely on exact-by-default agent search (zero paid API calls unless explicitly opted into with `--semantic` or `--engine openai` when authorized and permitted).
4. Honor `local_only` bounded excerpts (top-level `bounded: true` / `bound_reason` on `search`, `read`, `read-unit`, `contents`, `cite*`, `create-selection`, `selection`, `usage record`, `work-record show`, and `correction show|preview`; nested scrubbing/bounding on `status`, `books`/`browse`/`book`, `usage list`, and `project show`) and `policy_refused` errors (exit `1`) without bypassing via raw book/index file reads, direct `read_url` fetches, or clearing `LIBRARY_AGENT_NAME`.
5. Keep quotation verification and attribution strict: create verbatim quotations only through selections with quotation receipts (labelling paraphrase explicitly as paraphrase), never invent printed pages, conflate volume editors with essay/poem authors, or treat possible connections as direct evidence.

## Installing skill links

`./bin/setup` creates project discovery links under `.agents/skills/`, pointing to these folders. Those generated links stay outside Git and source packages. Edit the files here; there is no second copy to keep in sync.

For use across projects (Antigravity, Codex, or another `.agents/skills`-aware host), install user-level links into `~/.agents/skills`:

```sh
.venv/bin/python scripts/manage_skills.py install
```

For Claude Code or another explicit skills directory, pass `--destination`:

```sh
.venv/bin/python scripts/manage_skills.py install --destination "$HOME/.claude/skills"
```

Both installers preserve customized skills and report conflicts. See [Agent CLI and skills](../docs/codex.md) for host setup, discovery, installation/removal, browser sign-in, and example prompts. The skills use the checkout's application environment and library configuration; copying one skill folder alone does not install the backend.
