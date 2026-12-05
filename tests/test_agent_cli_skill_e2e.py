"""End-to-end synthetic Agent CLI smoke tests through the skill launcher across multiple hosts."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tomllib
import zipfile

import pytest

from book_library.ai_policy import (
    DEFAULT_LOCAL_ONLY_MAX_BLOCKS,
    DEFAULT_LOCAL_ONLY_MAX_EXCERPT_CHARS,
)
from book_library.service import Library

CHECKOUT = Path(__file__).resolve().parents[1]

FAKE_TIKTOKEN_SOURCE = """from __future__ import annotations
import re


class _OfflineEncoding:
    def __init__(self) -> None:
        self._to_id: dict[bytes, int] = {}
        self._to_bytes: dict[int, bytes] = {}

    def encode(self, text: str, disallowed_special=()) -> list[int]:
        tokens: list[int] = []
        for piece in re.findall(r'\\S+\\s*|\\s+', text):
            raw = piece.encode('utf-8')
            tid = self._to_id.get(raw)
            if tid is None:
                tid = len(self._to_id) + 1
                self._to_id[raw] = tid
                self._to_bytes[tid] = raw
            tokens.append(tid)
        return tokens

    def decode_single_token_bytes(self, token: int) -> bytes:
        return self._to_bytes[token]


_ENCODING = _OfflineEncoding()


def get_encoding(_name: str) -> _OfflineEncoding:
    return _ENCODING
"""

FAKE_OPENAI_SOURCE = """from __future__ import annotations
import json
import os
from pathlib import Path
from types import SimpleNamespace


class _FakeEmbeddings:
    def create(self, **request):
        log_file = os.environ.get('READING_ROOM_FAKE_OPENAI_LOG')
        if log_file:
            with open(log_file, 'a', encoding='utf-8') as handle:
                handle.write(json.dumps({
                    'model': request.get('model'),
                    'dimensions': request.get('dimensions'),
                    'input': list(request.get('input') or []),
                }) + '\\n')
        dims = int(request.get('dimensions') or 3072)
        rows = []
        total_tokens = 0
        for idx, text in enumerate(request.get('input') or []):
            vec = [0.0] * dims
            vec[idx % dims] = 1.0
            rows.append(SimpleNamespace(index=idx, embedding=vec))
            total_tokens += max(1, len(str(text).split()))
        return SimpleNamespace(
            data=rows,
            usage=SimpleNamespace(total_tokens=total_tokens),
        )


class OpenAI:
    def __init__(self, **_options) -> None:
        self.embeddings = _FakeEmbeddings()

    def close(self) -> None:
        return None
"""


def _make_synthetic_epub(
    path: Path,
    title: str,
    author: str,
    chapters: list[tuple[str, list[str]]],
) -> None:
    """Create a disposable synthetic EPUB containing only invented prose."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, 'w') as zf:
        zf.writestr('mimetype', 'application/epub+zip')
        zf.writestr(
            'META-INF/container.xml',
            '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>'
            '</container>',
        )
        manifest_items = [
            '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
        ]
        spine_items = []
        nav_links = []
        for idx, (heading, paragraphs) in enumerate(chapters, 1):
            cid = f'c{idx}'
            href = f'{cid}.xhtml'
            manifest_items.append(
                f'<item id="{cid}" href="{href}" media-type="application/xhtml+xml"/>'
            )
            spine_items.append(f'<itemref idref="{cid}"/>')
            nav_links.append(f'<li><a href="{href}">{heading}</a></li>')
            body_html = ''.join(f'<p>{p}</p>' for p in paragraphs)
            zf.writestr(
                f'OEBPS/{href}',
                f'<html xmlns="http://www.w3.org/1999/xhtml"><head><title>{heading}</title></head>'
                f'<body><h1>{heading}</h1>{body_html}</body></html>',
            )
        zf.writestr(
            'OEBPS/nav.xhtml',
            '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">'
            f'<body><nav epub:type="toc"><ol>{"".join(nav_links)}</ol></nav></body></html>',
        )
        zf.writestr(
            'OEBPS/content.opf',
            '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            f'<dc:title>{title}</dc:title><dc:creator>{author}</dc:creator><dc:language>en</dc:language>'
            '</metadata>'
            f'<manifest>{"".join(manifest_items)}</manifest>'
            f'<spine>{"".join(spine_items)}</spine></package>',
        )


def _stage_skill_checkout(tmp_path: Path) -> dict[str, Path]:
    """Stage the repository's real skill launcher chain in a path containing spaces."""
    staged = tmp_path / 'reading room checkout'
    skill_scripts = staged / 'skills' / 'library-search' / 'scripts'
    skill_scripts.mkdir(parents=True)
    (staged / 'bin').mkdir(parents=True)
    (staged / 'scripts').mkdir(parents=True)
    (staged / '.venv' / 'bin').mkdir(parents=True)

    shutil.copy2(CHECKOUT / 'pyproject.toml', staged / 'pyproject.toml')
    shutil.copy2(CHECKOUT / 'bin' / 'library', staged / 'bin' / 'library')
    shutil.copy2(CHECKOUT / 'scripts' / 'run_library.py', staged / 'scripts' / 'run_library.py')
    shutil.copy2(
        CHECKOUT / 'skills' / 'library-search' / 'scripts' / 'library',
        skill_scripts / 'library',
    )
    (staged / 'bin' / 'library').chmod(0o755)
    (skill_scripts / 'library').chmod(0o755)

    # Lightweight exec shim so the real bin/library invokes the active test interpreter
    # even inside worktrees without a checkout-local .venv.
    py_shim = staged / '.venv' / 'bin' / 'python'
    py_shim.write_text(
        f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n',
        encoding='utf-8',
    )
    py_shim.chmod(0o755)

    # Host-specific skill link shapes (all with spaces in parent paths):
    # 1. Directory symlink (Antigravity / Codex ~/.agents/skills style)
    antigravity_skills = tmp_path / 'antigravity skills'
    antigravity_skills.mkdir()
    (antigravity_skills / 'library-search').symlink_to(
        staged / 'skills' / 'library-search',
        target_is_directory=True,
    )

    # 2. Direct file symlink (Claude Code / standalone launcher link style)
    claude_bin = tmp_path / 'claude tools'
    claude_bin.mkdir()
    claude_launcher = claude_bin / 'library-launcher'
    claude_launcher.symlink_to(skill_scripts / 'library')

    # Offline fake provider directory prepended to PYTHONPATH in subprocesses.
    fake_providers = tmp_path / 'fake providers'
    fake_providers.mkdir()
    (fake_providers / 'tiktoken.py').write_text(FAKE_TIKTOKEN_SOURCE, encoding='utf-8')
    (fake_providers / 'openai.py').write_text(FAKE_OPENAI_SOURCE, encoding='utf-8')

    return {
        'staged_checkout': staged,
        'checkout_launcher': skill_scripts / 'library',
        'antigravity_launcher': antigravity_skills / 'library-search' / 'scripts' / 'library',
        'claude_launcher': claude_launcher,
        'fake_providers': fake_providers,
    }


def _subprocess_env(
    *,
    fake_providers: Path,
    openai_log: Path,
    library_root: Path | None = None,
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k
        not in (
            'LIBRARY_ROOT',
            'LIBRARY_PROJECT',
            'LIBRARY_AGENT_NAME',
            'OPENAI_API_KEY',
            'LIBRARY_OPENAI_ENV',
            'READING_ROOM_ROOT_SOURCE',
        )
    }
    py_entries = [str(fake_providers), str(CHECKOUT / 'src')]
    if env.get('PYTHONPATH'):
        py_entries.append(env['PYTHONPATH'])
    env['PYTHONPATH'] = os.pathsep.join(py_entries)
    env['READING_ROOM_FAKE_OPENAI_LOG'] = str(openai_log)
    if library_root is not None:
        env['LIBRARY_ROOT'] = str(library_root)
    if extra:
        env.update(extra)
    return env


def _run_launcher(
    launcher: Path,
    argv: list[str],
    *,
    env: dict[str, str],
    cwd: Path,
    expect_code: int = 0,
) -> tuple[int, dict | list | None, str, str]:
    proc = subprocess.run(
        [str(launcher), *argv],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == expect_code, (
        f'Expected exit {expect_code} from {launcher} {argv}, got {proc.returncode}\n'
        f'stdout={proc.stdout!r}\nstderr={proc.stderr!r}'
    )
    raw = proc.stdout if proc.returncode == 0 else proc.stderr
    parsed = json.loads(raw) if raw.strip().startswith(('{', '[')) else None
    return proc.returncode, parsed, proc.stdout, proc.stderr


def _read_openai_log(log_path: Path) -> list[dict]:
    if not log_path.exists():
        return []
    return [
        json.loads(line)
        for line in log_path.read_text(encoding='utf-8').splitlines()
        if line.strip()
    ]


@pytest.fixture
def e2e_env(tmp_path: Path):
    """Build a disposable synthetic library with one local-only book and one external-allowed book."""
    staged = _stage_skill_checkout(tmp_path)
    root = tmp_path / 'synthetic library books'
    workdir = tmp_path / 'caller workspace'
    workdir.mkdir()
    openai_log = tmp_path / 'openai-calls.jsonl'

    local_tail = 'SENTINEL_CLOCKWORK_LOCAL_ONLY_TAIL_UNEXPOSED'
    ext_tail = 'SENTINEL_SALTMARSH_EXTERNAL_TAIL_VISIBLE'

    local_paras = [
        'Tidal clockwork gearboxes coordinate harbor sluice gates during spring equinox currents. '
        + ('Brass escapements regulate tidal clockwork pendulums along stone pier vaults. ' * 4),
        'Second chapter notes trace bronze pinions, cedar pulleys, and salt-resistant lubricants. '
        + ('Watchmakers inspect each tidal clockwork pinion after coastal autumn storms. ' * 6),
        'Third paragraph details slate counterweight wells built beneath the southern lighthouse quay. '
        + ('Counterweight chains balance tidal clockwork drums across rising estuary water. ' * 6),
        'Fourth paragraph records workshop tolerances for hand-cut bevel wheels and copper bushings. '
        + ('Apprentices calibrate bevel wheels with ivory gauges before winter tides return. ' * 5),
        f'Fifth closing paragraph preserves the restricted boundary marker {local_tail} in private notes.',
    ]
    local_epub = root / 'Nadia Sterling - Tidal Clockwork Treatise' / 'tidal-clockwork.epub'
    _make_synthetic_epub(
        local_epub,
        'Tidal Clockwork Treatise',
        'Nadia Sterling',
        [('Chapter 1: Harbor Gearboxes', local_paras)],
    )

    ext_paras = [
        'Saltmarsh carpentry uses seasoned oak pegs alongside tidal clockwork sluice timber frames. '
        + ('Boatbuilders plane curved cypress ribs over copper steam boxes near the creek. ' * 4),
        'Second paragraph describes mortise joints, tarred hemp caulking, and dovetail deck hatches. '
        + ('Joiners tighten wooden wedges whenever dry summer winds shrink planks along the dock. ' * 6),
        'Third paragraph documents timber seasoning racks sheltered behind reed windbreaks. '
        + ('Carpenters stamp annual tally marks onto seasoned planks before winter repairs begin. ' * 6),
        f'Fourth closing paragraph ends with {ext_tail} for unbounded continuation checks.',
    ]
    ext_epub = root / 'Owen Mercer - Saltmarsh Carpentry Primer' / 'saltmarsh-carpentry.epub'
    _make_synthetic_epub(
        ext_epub,
        'Saltmarsh Carpentry Primer',
        'Owen Mercer',
        [('Chapter 1: Marsh Joinery', ext_paras)],
    )

    local_bytes_before = local_epub.read_bytes()
    ext_bytes_before = ext_epub.read_bytes()

    (root / '.catalog').mkdir(parents=True, exist_ok=True)
    (root / '.catalog' / 'library.json').write_text(
        json.dumps({
            'books': [
                {
                    'title': 'Tidal Clockwork Treatise',
                    'author': 'Nadia Sterling',
                    'folder': str(local_epub.parent),
                    'files': [{'path': str(local_epub), 'name': local_epub.name, 'format': 'epub'}],
                },
                {
                    'title': 'Saltmarsh Carpentry Primer',
                    'author': 'Owen Mercer',
                    'folder': str(ext_epub.parent),
                    'files': [{'path': str(ext_epub), 'name': ext_epub.name, 'format': 'epub'}],
                },
            ]
        }),
        encoding='utf-8',
    )

    lib = Library(root)
    lib.sync(semantic=False)
    books = {b['title']: b['id'] for b in lib.books()}
    local_work_id = books['Tidal Clockwork Treatise']
    ext_work_id = books['Saltmarsh Carpentry Primer']

    lib.set_ai_permission(
        local_work_id,
        'local_only',
        reason='Synthetic institutional license forbids external AI processing.',
        origin='institutional_license',
    )

    with lib._db() as db:
        local_passage_id = db.execute(
            'SELECT id FROM passages WHERE work_id=? AND boilerplate=0 ORDER BY ordinal LIMIT 1',
            (local_work_id,),
        ).fetchone()['id']
        ext_passage_id = db.execute(
            'SELECT id FROM passages WHERE work_id=? AND boilerplate=0 ORDER BY ordinal LIMIT 1',
            (ext_work_id,),
        ).fetchone()['id']
        local_unit_id = db.execute(
            'SELECT id FROM reading_units WHERE work_id=? ORDER BY ordinal LIMIT 1',
            (local_work_id,),
        ).fetchone()['id']
        ext_unit_id = db.execute(
            'SELECT id FROM reading_units WHERE work_id=? ORDER BY ordinal LIMIT 1',
            (ext_work_id,),
        ).fetchone()['id']

    local_unit_read = lib.read_unit(local_unit_id)
    local_body_blocks = [
        b for b in local_unit_read['blocks'] if b['kind'] == 'paragraph' and b['text'].strip()
    ]
    ext_unit_read = lib.read_unit(ext_unit_id)
    ext_body_blocks = [
        b for b in ext_unit_read['blocks'] if b['kind'] == 'paragraph' and b['text'].strip()
    ]

    return {
        **staged,
        'root': root,
        'workdir': workdir,
        'openai_log': openai_log,
        'lib': lib,
        'local_epub': local_epub,
        'ext_epub': ext_epub,
        'local_bytes_before': local_bytes_before,
        'ext_bytes_before': ext_bytes_before,
        'local_work_id': local_work_id,
        'ext_work_id': ext_work_id,
        'local_passage_id': local_passage_id,
        'ext_passage_id': ext_passage_id,
        'local_unit_id': local_unit_id,
        'ext_unit_id': ext_unit_id,
        'local_body_blocks': local_body_blocks,
        'ext_body_blocks': ext_body_blocks,
        'local_tail': local_tail,
        'ext_tail': ext_tail,
    }


def test_skill_launcher_uses_worktree_source_and_handles_multi_host_agent_cli_workflow(
    e2e_env,
):
    """End-to-end Antigravity, Codex, and Claude Code workflow via the real skill launcher."""
    root = e2e_env['root']
    workdir = e2e_env['workdir']
    openai_log = e2e_env['openai_log']
    fake_providers = e2e_env['fake_providers']
    lib: Library = e2e_env['lib']

    # Confirm the repository's real launchers are executable and that subprocesses resolve
    # book_library from this checkout's src/ tree.
    repo_skill_launcher = CHECKOUT / 'skills' / 'library-search' / 'scripts' / 'library'
    repo_bin_launcher = CHECKOUT / 'bin' / 'library'
    assert os.access(repo_skill_launcher, os.X_OK)
    assert os.access(repo_bin_launcher, os.X_OK)

    probe_env = _subprocess_env(
        fake_providers=fake_providers,
        openai_log=openai_log,
        library_root=root,
    )
    probe = subprocess.run(
        [
            str(e2e_env['staged_checkout'] / '.venv' / 'bin' / 'python'),
            '-c',
            'import book_library; print(book_library.__file__)',
        ],
        cwd=workdir,
        env=probe_env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert Path(probe.stdout.strip()).resolve().is_relative_to((CHECKOUT / 'src').resolve())

    # 1. Create a standalone project (work record OFF) and verify `agent context --json` is
    #    strictly read-only and creates NO work-record directory.
    standalone = lib.create_project(title='Standalone Notes')
    assert standalone['work_record_enabled'] is False
    standalone_wr_dir = lib.state / 'work-records' / standalone['id']
    assert not standalone_wr_dir.exists()

    _, standalone_ctx, _, _ = _run_launcher(
        e2e_env['antigravity_launcher'],
        [
            '--root',
            str(root),
            'agent',
            'context',
            '--project',
            standalone['id'],
            '--agent-name',
            'antigravity',
            '--json',
        ],
        env=_subprocess_env(fake_providers=fake_providers, openai_log=openai_log),
        cwd=workdir,
    )
    assert isinstance(standalone_ctx, dict)
    assert standalone_ctx['project']['id'] == standalone['id']
    assert standalone_ctx['actor']['kind'] == 'agent'
    assert standalone_ctx['actor']['name'] == 'antigravity'
    assert standalone_ctx['work_record']['enabled'] is False
    assert standalone_ctx['work_record']['entry_count'] == 0
    assert standalone_ctx['agent_defaults']['search_default_engine'] == 'exact'
    assert standalone_ctx['agent_defaults']['local_only_bounded_excerpts'] is True
    assert not standalone_wr_dir.exists()

    # Also invoke the repository's in-place skill launcher directly when .venv exists (e.g., CI).
    if (CHECKOUT / '.venv' / 'bin' / 'python').is_file():
        _, direct_ctx, _, _ = _run_launcher(
            repo_skill_launcher,
            [
                '--root',
                str(root),
                'agent',
                'context',
                '--project',
                standalone['id'],
                '--agent-name',
                'codex',
                '--json',
            ],
            env=_subprocess_env(fake_providers=fake_providers, openai_log=openai_log),
            cwd=workdir,
        )
        assert isinstance(direct_ctx, dict)
        assert direct_ctx['actor']['name'] == 'codex'
        assert not standalone_wr_dir.exists()

    # 2. Authorize OpenAI semantic indexing in the disposable library using offline fake providers
    #    so exact-by-default agent search is proven against a live authorized semantic index.
    author_env = _subprocess_env(
        fake_providers=fake_providers,
        openai_log=openai_log,
        library_root=root,
        extra={'OPENAI_API_KEY': 'dummy-never-used-provider-key'},
    )
    _run_launcher(
        e2e_env['checkout_launcher'],
        ['budget', 'configure', '--accept-budget', '--timezone', 'UTC', '--json'],
        env=author_env,
        cwd=workdir,
    )
    _run_launcher(
        e2e_env['checkout_launcher'],
        ['semantic', 'enable', '--json'],
        env=author_env,
        cwd=workdir,
    )
    _run_launcher(
        e2e_env['checkout_launcher'],
        ['sync', '--json'],
        env=author_env,
        cwd=workdir,
    )
    build_calls = _read_openai_log(openai_log)
    assert build_calls, 'Expected offline fake OpenAI provider to index the external_allowed book'
    # Verify local_only book prose never entered the paid semantic build either.
    assert e2e_env['local_tail'] not in json.dumps(build_calls)
    assert 'Tidal Clockwork Treatise' not in json.dumps(build_calls)
    # Clear the spy log before agent sessions begin.
    openai_log.write_text('', encoding='utf-8')
    costs_before_agents = (lib.state / 'costs.jsonl').read_text(encoding='utf-8')

    # 3. Create a Course + Project (work record ON by default) for multi-host agent research.
    course = lib.create_course(
        term='Spring 2027',
        title='Maritime History Seminar',
        ai_policy='Log all research lookups and respect local-only library sources.',
    )
    project = lib.create_project(title='Harbor Engineering Essay', course_id=course['id'])
    pid = project['id']
    assert project['work_record_enabled'] is True

    # ------------------------------------------------------------------
    # Host 1: Antigravity (directory-symlinked launcher, env vars)
    # ------------------------------------------------------------------
    antigravity_env = _subprocess_env(
        fake_providers=fake_providers,
        openai_log=openai_log,
        library_root=root,
        extra={
            'LIBRARY_PROJECT': pid,
            'LIBRARY_AGENT_NAME': 'antigravity',
            'OPENAI_API_KEY': 'dummy-never-used-provider-key',
        },
    )
    _, ag_ctx, _, _ = _run_launcher(
        e2e_env['antigravity_launcher'],
        ['agent', 'context', '--json'],
        env=antigravity_env,
        cwd=workdir,
    )
    assert ag_ctx['actor']['name'] == 'antigravity'
    assert ag_ctx['work_record']['enabled'] is True
    assert ag_ctx['work_record']['entry_count'] == 1  # opening governance entry only

    # Non-vacuous `status` redaction check: seed structure diagnostics on both works, verify author
    # mode exposes both canaries in reports & review_books, then prove agent `status` scrubs the
    # local_only canary while preserving the external_allowed canary.
    from book_library import exact_index
    from book_library.storage import open_sqlite

    local_status_canary = 'STATUS_LOCAL_STRUCTURE_CANARY_E2E_701'
    ext_status_canary = 'STATUS_EXTERNAL_STRUCTURE_CANARY_E2E_702'
    with lib._db() as db:
        if getattr(db, 'is_sharded', False):
            status_targets = [
                (db.shard_path(e2e_env['local_work_id']), e2e_env['local_work_id'], local_status_canary),
                (db.shard_path(e2e_env['ext_work_id']), e2e_env['ext_work_id'], ext_status_canary),
            ]
        else:
            mono_path = exact_index.generations_root(lib) / lib._active()['database']
            status_targets = [
                (mono_path, e2e_env['local_work_id'], local_status_canary),
                (mono_path, e2e_env['ext_work_id'], ext_status_canary),
            ]
    for db_path, wid, canary in status_targets:
        with open_sqlite(db_path) as db:
            row = db.execute('SELECT data FROM works WHERE id=?', (wid,)).fetchone()
            assert row is not None
            data = json.loads(row[0])
            data['structure'] = {
                'state': 'needs_review',
                'boundary_samples': [{'heading': 'Chapter 1', 'excerpt': canary, 'text': canary}],
                'contents_evidence': [{'label': 'TOC', 'excerpt': canary}],
            }
            db.execute('UPDATE works SET data=? WHERE id=?', (json.dumps(data, ensure_ascii=False), wid))

    _, author_status, _, _ = _run_launcher(
        e2e_env['checkout_launcher'],
        ['status', '--json'],
        env=author_env,
        cwd=workdir,
    )
    assert local_status_canary in json.dumps(author_status['structure']['reports'])
    assert local_status_canary in json.dumps(author_status['structure']['review_books'])
    assert ext_status_canary in json.dumps(author_status['structure']['reports'])

    _, ag_status, _, _ = _run_launcher(
        e2e_env['antigravity_launcher'],
        ['status', '--json'],
        env=antigravity_env,
        cwd=workdir,
    )
    assert isinstance(ag_status, dict)
    assert 'bounded' not in ag_status
    assert local_status_canary not in json.dumps(ag_status['structure']['reports'])
    assert local_status_canary not in json.dumps(ag_status['structure']['review_books'])
    assert ext_status_canary in json.dumps(ag_status['structure']['reports'])
    assert ext_status_canary in json.dumps(ag_status['structure']['review_books'])

    # Exact-by-default search (NO --exact flag) on a semantic-enabled library makes ZERO paid calls.
    _, ag_search, _, _ = _run_launcher(
        e2e_env['antigravity_launcher'],
        ['search', 'clockwork', '--json'],
        env=antigravity_env,
        cwd=workdir,
    )
    assert ag_search['direct']
    assert ag_search['bounded'] is True
    assert ag_search['bound_reason']
    assert any('processed locally' in w for w in ag_search['warnings'])
    assert _read_openai_log(openai_log) == []
    assert (lib.state / 'costs.jsonl').read_text(encoding='utf-8') == costs_before_agents
    assert e2e_env['local_tail'] not in json.dumps(ag_search)

    # Local-only read is bounded and disables continuation.
    _, ag_read, _, _ = _run_launcher(
        e2e_env['antigravity_launcher'],
        ['read', e2e_env['local_passage_id'], '--json'],
        env=antigravity_env,
        cwd=workdir,
    )
    assert ag_read['bounded'] is True
    assert ag_read['source_permission'] == 'local_only'
    assert ag_read['bound_scope'] == 'source_permission'
    assert ag_read['bound_reason']
    assert len(ag_read['passage']['text']) <= DEFAULT_LOCAL_ONLY_MAX_EXCERPT_CHARS
    assert len(ag_read['blocks']) <= DEFAULT_LOCAL_ONLY_MAX_BLOCKS
    assert ag_read['next_offset'] is None
    assert ag_read['previous'] is None
    assert ag_read['next'] is None
    assert e2e_env['local_tail'] not in json.dumps(ag_read)

    # Stepping bypass (`--offset > 0`) on local_only fails closed with policy_refused and logs refusal.
    _, ag_step_refusal, _, _ = _run_launcher(
        e2e_env['antigravity_launcher'],
        ['read', e2e_env['local_passage_id'], '--offset', '120', '--json'],
        env=antigravity_env,
        cwd=workdir,
        expect_code=1,
    )
    assert ag_step_refusal['code'] == 'policy_refused'
    assert ag_step_refusal['policy_refusal']['rule'] == 'local_only_excerpt_bound'
    assert ag_step_refusal['policy_refusal']['override_allowed'] is False
    assert ag_step_refusal['policy_refusal']['work_record_recorded'] is True
    assert ag_step_refusal['policy_refusal']['work_record_entry_id']

    # ------------------------------------------------------------------
    # Host 2: Codex (checkout launcher, explicit --project / --agent-name)
    # ------------------------------------------------------------------
    # Set a different LIBRARY_AGENT_NAME in env to prove explicit --agent-name takes precedence.
    codex_env = _subprocess_env(
        fake_providers=fake_providers,
        openai_log=openai_log,
        library_root=root,
        extra={
            'LIBRARY_AGENT_NAME': 'ambient-placeholder',
            'OPENAI_API_KEY': 'dummy-never-used-provider-key',
        },
    )
    _, codex_contents, _, _ = _run_launcher(
        e2e_env['checkout_launcher'],
        ['contents', e2e_env['local_work_id'], '--project', pid, '--agent-name', 'codex', '--json'],
        env=codex_env,
        cwd=workdir,
    )
    assert codex_contents['bounded'] is True
    assert codex_contents['source_permission'] == 'local_only'

    _, codex_unit, _, _ = _run_launcher(
        e2e_env['checkout_launcher'],
        ['read-unit', e2e_env['local_unit_id'], '--project', pid, '--agent-name', 'codex', '--json'],
        env=codex_env,
        cwd=workdir,
    )
    assert codex_unit['bounded'] is True
    assert codex_unit['next_cursor'] is None
    assert len(codex_unit['blocks']) <= DEFAULT_LOCAL_ONLY_MAX_BLOCKS
    assert sum(len(b['text']) for b in codex_unit['blocks']) <= DEFAULT_LOCAL_ONLY_MAX_EXCERPT_CHARS
    assert e2e_env['local_tail'] not in json.dumps(codex_unit)

    # Stepping bypass (`--cursor` and `--anchor`) on local_only unit is refused.
    _, codex_cursor_refusal, _, _ = _run_launcher(
        e2e_env['checkout_launcher'],
        [
            'read-unit',
            e2e_env['local_unit_id'],
            '--cursor',
            '1',
            '--project',
            pid,
            '--agent-name',
            'codex',
            '--json',
        ],
        env=codex_env,
        cwd=workdir,
        expect_code=1,
    )
    assert codex_cursor_refusal['code'] == 'policy_refused'
    assert codex_cursor_refusal['policy_refusal']['override_allowed'] is False

    _, codex_anchor_refusal, _, _ = _run_launcher(
        e2e_env['checkout_launcher'],
        [
            'read-unit',
            e2e_env['local_unit_id'],
            '--anchor',
            e2e_env['local_body_blocks'][2]['id'],
            '--project',
            pid,
            '--agent-name',
            'codex',
            '--json',
        ],
        env=codex_env,
        cwd=workdir,
        expect_code=1,
    )
    assert codex_anchor_refusal['code'] == 'policy_refused'
    assert codex_anchor_refusal['policy_refusal']['override_allowed'] is False

    # Citation on local_only keeps bibliographic fields while remaining bounded.
    _, codex_cite, _, _ = _run_launcher(
        e2e_env['checkout_launcher'],
        ['cite', e2e_env['local_passage_id'], '--project', pid, '--agent-name', 'codex', '--json'],
        env=codex_env,
        cwd=workdir,
    )
    assert codex_cite['bounded'] is True
    assert codex_cite['full_note']

    # Unbounded external_allowed source remains readable in full and citable.
    _, codex_ext_read, _, _ = _run_launcher(
        e2e_env['checkout_launcher'],
        ['read', e2e_env['ext_passage_id'], '--project', pid, '--agent-name', 'codex', '--json'],
        env=codex_env,
        cwd=workdir,
    )
    assert codex_ext_read['bounded'] is False
    assert codex_ext_read['source_permission'] == 'external_allowed'
    assert e2e_env['ext_tail'] in codex_ext_read['passage']['text']

    _, codex_cite_unit, _, _ = _run_launcher(
        e2e_env['checkout_launcher'],
        ['cite-unit', e2e_env['ext_unit_id'], '--project', pid, '--agent-name', 'codex', '--json'],
        env=codex_env,
        cwd=workdir,
    )
    assert codex_cite_unit['bounded'] is False
    assert codex_cite_unit['full_note']

    # Positive control: explicit `--semantic` on an authorized project DOES reach the fake OpenAI spy
    # (proving the earlier zero-call exact-by-default check is not vacuous).
    _, codex_sem, _, _ = _run_launcher(
        e2e_env['checkout_launcher'],
        [
            'search',
            'saltmarsh joinery',
            '--semantic',
            '--project',
            pid,
            '--agent-name',
            'codex',
            '--json',
        ],
        env=codex_env,
        cwd=workdir,
    )
    assert codex_sem['direct']
    sem_calls = _read_openai_log(openai_log)
    assert len(sem_calls) == 1
    assert sem_calls[0]['input'] == ['saltmarsh joinery']
    openai_log.write_text('', encoding='utf-8')

    # ------------------------------------------------------------------
    # Host 3: Claude Code (direct file-symlinked launcher, env vars)
    # ------------------------------------------------------------------
    claude_env = _subprocess_env(
        fake_providers=fake_providers,
        openai_log=openai_log,
        library_root=root,
        extra={
            'LIBRARY_PROJECT': pid,
            'LIBRARY_AGENT_NAME': 'claude-code',
            'OPENAI_API_KEY': 'dummy-never-used-provider-key',
        },
    )
    _, claude_ctx_search, _, _ = _run_launcher(
        e2e_env['claude_launcher'],
        ['search', 'clockwork', '--with-context', '--json'],
        env=claude_env,
        cwd=workdir,
    )
    assert claude_ctx_search['bounded'] is True
    assert _read_openai_log(openai_log) == []
    assert e2e_env['local_tail'] not in json.dumps(claude_ctx_search)
    local_ctx_hits = [
        h for h in claude_ctx_search['direct'] if h['work_id'] == e2e_env['local_work_id']
    ]
    assert local_ctx_hits
    assert all(
        h['bounded'] is True
        and h['context']['before'] == ''
        and h['context']['after'] == ''
        and h['context']['next_offset'] is None
        and h['context']['chars'] <= DEFAULT_LOCAL_ONLY_MAX_EXCERPT_CHARS
        for h in local_ctx_hits
    )

    # Create, inspect, and cite a bounded selection on external_allowed; record & list usage.
    ext_block0 = e2e_env['ext_body_blocks'][0]
    ext_ranges = json.dumps([{'block_id': ext_block0['id'], 'start': 0, 'end': 75}])
    _, claude_sel, _, _ = _run_launcher(
        e2e_env['claude_launcher'],
        ['create-selection', e2e_env['ext_unit_id'], '--ranges', ext_ranges, '--json'],
        env=claude_env,
        cwd=workdir,
    )
    assert claude_sel['bounded'] is False
    sel_id = claude_sel['id']

    _, claude_sel_read, _, _ = _run_launcher(
        e2e_env['claude_launcher'],
        ['selection', sel_id, '--json'],
        env=claude_env,
        cwd=workdir,
    )
    assert claude_sel_read['id'] == sel_id

    _, claude_sel_cite, _, _ = _run_launcher(
        e2e_env['claude_launcher'],
        ['cite-selection', sel_id, '--json'],
        env=claude_env,
        cwd=workdir,
    )
    assert claude_sel_cite['full_note']

    usage_event = json.dumps({
        'kind': 'selected',
        'target_scope': 'selection',
        'target_id': sel_id,
        'evidence': 'Verified saltmarsh carpentry excerpt via Agent CLI.',
    })
    _, claude_usage_rec, _, _ = _run_launcher(
        e2e_env['claude_launcher'],
        ['usage', 'record', '--event', usage_event, '--json'],
        env=claude_env,
        cwd=workdir,
    )
    assert claude_usage_rec['project_id'] == pid
    assert claude_usage_rec['id']

    _, claude_usage_list, _, _ = _run_launcher(
        e2e_env['claude_launcher'],
        ['usage', 'list', '--json'],
        env=claude_env,
        cwd=workdir,
    )
    assert isinstance(claude_usage_list, list) and len(claude_usage_list) == 1
    assert claude_usage_list[0]['id'] == claude_usage_rec['id']
    assert claude_usage_list[0]['project_id'] == pid
    assert claude_usage_list[0]['target_id'] == sel_id

    # Oversized selection creation on local_only is refused with policy_refused.
    oversized_local_ranges = json.dumps([
        {'block_id': blk['id'], 'start': 0, 'end': len(blk['text'])}
        for blk in e2e_env['local_body_blocks'][:4]
    ])
    _, claude_oversized_refusal, _, _ = _run_launcher(
        e2e_env['claude_launcher'],
        ['create-selection', e2e_env['local_unit_id'], '--ranges', oversized_local_ranges, '--json'],
        env=claude_env,
        cwd=workdir,
        expect_code=1,
    )
    assert claude_oversized_refusal['code'] == 'policy_refused'
    assert claude_oversized_refusal['policy_refusal']['override_allowed'] is False

    # Non-vacuous `correction show` and `work-record show` redaction checks:
    # Seed (a) a long author-confirmed note on the local_only passage ending with `local_tail`
    # and (b) a long author-created multi-block selection on the local_only work logged into `pid`
    # whose saved quotation includes `local_tail`. Assert author mode exposes `local_tail` FIRST,
    # then prove agent mode bounds both responses with `bounded: true` and omits `local_tail`.
    long_local_note = ('Archival harbor note padding for bounded review inspection. ' * 15) + e2e_env['local_tail']
    _run_launcher(
        e2e_env['checkout_launcher'],
        [
            'annotate',
            e2e_env['local_passage_id'],
            '--field',
            'notes',
            '--value',
            json.dumps(long_local_note),
            '--evidence',
            'Author archival verification.',
            '--origin',
            'user',
            '--status',
            'confirmed',
            '--json',
        ],
        env=author_env,
        cwd=workdir,
    )
    full_local_sel_ranges = json.dumps([
        {'block_id': blk['id'], 'start': 0, 'end': len(blk['text'])}
        for blk in e2e_env['local_body_blocks']
    ])
    _, author_local_sel, _, _ = _run_launcher(
        e2e_env['checkout_launcher'],
        [
            'create-selection',
            e2e_env['local_unit_id'],
            '--ranges',
            full_local_sel_ranges,
            '--project',
            pid,
            '--json',
        ],
        env=author_env,
        cwd=workdir,
    )
    assert e2e_env['local_tail'] in author_local_sel['quotation']
    _run_launcher(
        e2e_env['checkout_launcher'],
        [
            'work-record',
            'verify-quotation',
            pid,
            '--selection',
            author_local_sel['id'],
            '--evidence',
            ('Author verified printed edition text: ' + ('harbor gearbox check ' * 35) + e2e_env['local_tail']),
            '--json',
        ],
        env=author_env,
        cwd=workdir,
    )

    _, author_corr_show, _, _ = _run_launcher(
        e2e_env['checkout_launcher'],
        ['correction', 'show', e2e_env['local_passage_id'], '--json'],
        env=author_env,
        cwd=workdir,
    )
    assert e2e_env['local_tail'] in json.dumps(author_corr_show)

    _, author_wr_before_agent, _, _ = _run_launcher(
        e2e_env['checkout_launcher'],
        ['work-record', 'show', pid, '--json'],
        env=author_env,
        cwd=workdir,
    )
    assert 'bounded' not in author_wr_before_agent
    assert e2e_env['local_tail'] in json.dumps(author_wr_before_agent)

    # Agent-mode `correction show`, `work-record show`, and `work-record list-conversations`
    # remain readable while bounding restricted local_only source prose.
    _, claude_corr_show, _, _ = _run_launcher(
        e2e_env['claude_launcher'],
        ['correction', 'show', e2e_env['local_passage_id'], '--json'],
        env=claude_env,
        cwd=workdir,
    )
    assert isinstance(claude_corr_show, dict)
    assert claude_corr_show['bounded'] is True
    assert claude_corr_show['bound_reason']
    assert e2e_env['local_tail'] not in json.dumps(claude_corr_show)

    _, claude_wr_show, _, _ = _run_launcher(
        e2e_env['claude_launcher'],
        ['work-record', 'show', pid, '--json'],
        env=claude_env,
        cwd=workdir,
    )
    assert isinstance(claude_wr_show, dict)
    assert claude_wr_show['bounded'] is True
    assert claude_wr_show['bound_reason']
    assert e2e_env['local_tail'] not in json.dumps(claude_wr_show)

    _, claude_convs, _, _ = _run_launcher(
        e2e_env['claude_launcher'],
        ['work-record', 'list-conversations', pid, '--json'],
        env=claude_env,
        cwd=workdir,
    )
    assert isinstance(claude_convs, dict)

    # Author-only mutations fail closed with exit 1 and code=policy_refused when LIBRARY_AGENT_NAME is set.
    author_only_attempts = [
        ['agent', 'policy', 'configure', '--local-only-max-excerpt-chars', '4000', '--json'],
        ['work-record', 'disable', pid, '--json'],
        ['work-record', 'mark-read', pid, '--unit', e2e_env['local_unit_id'], '--json'],
        [
            'work-record',
            'redact',
            pid,
            '--entry',
            'wre_000001',
            '--field',
            'summary',
            '--start',
            '0',
            '--end',
            '4',
            '--json',
        ],
        ['work-record', 'unredact', pid, '--redaction', 'red_000001', '--json'],
        [
            'work-record',
            'delete',
            pid,
            '--confirm-delete',
            pid,
            '--acknowledge-retention-risk',
            '--json',
        ],
        ['work-record', 'export', pid, '--format', 'markdown', '--json'],
        ['work-record', 'import-conversation', '--file', str(workdir / 'missing.jsonl'), '--project', pid, '--json'],
        ['course', 'update', course['id'], '--clear-retain-until', '--json'],
        ['project', 'update', pid, '--retain-until', '2027-07-15', '--json'],
        ['project', 'override-add', pid, '--rule', 'forbid_reading', '--reason', 'Agent attempt', '--json'],
        ['project', 'create', '--title', 'Agent Created Project', '--json'],
        [
            'ai-permission',
            'set',
            e2e_env['local_work_id'],
            '--permission',
            'external-allowed',
            '--reason',
            'Agent attempt',
            '--confirm-less-restrictive',
            '--json',
        ],
        ['budget', 'configure', '--initial-usd', '99', '--json'],
        ['focus', 'set', 'agent-focus', '--value', '{}', '--json'],
        ['taxonomy', 'set', 'agent-term', '--value', '{}', '--json'],
        ['correction', 'apply', e2e_env['local_passage_id'], '--all', '--json'],
        [
            'annotate',
            e2e_env['ext_work_id'],
            '--field',
            'notes',
            '--value',
            '"Agent confirmed note"',
            '--evidence',
            'Synthetic check.',
            '--origin',
            'user',
            '--status',
            'confirmed',
            '--json',
        ],
        ['sync', '--json'],
    ]
    for argv in author_only_attempts:
        _, refused, _, _ = _run_launcher(
            e2e_env['claude_launcher'],
            argv,
            env=claude_env,
            cwd=workdir,
            expect_code=1,
        )
        assert refused['code'] == 'policy_refused', f'Expected policy_refused for {argv}, got {refused}'
        assert refused['policy_refusal']['rule'] == 'author_only_governance'
        assert refused['policy_refusal']['override_allowed'] is False

    # Local-only `sync --exact` remains allowed inside an agent session and makes zero paid calls.
    _, claude_sync_exact, _, _ = _run_launcher(
        e2e_env['claude_launcher'],
        ['sync', '--exact', '--json'],
        env=claude_env,
        cwd=workdir,
    )
    assert isinstance(claude_sync_exact, dict)
    assert _read_openai_log(openai_log) == []

    # Policy restriction `forbid_semantic_search` refuses `--semantic` with ZERO paid calls.
    restricted_course = lib.create_course(
        term='Spring 2027',
        title='Exact-Only Seminar',
        ai_policy_restrictions={'forbid_semantic_search': True},
    )
    restricted_project = lib.create_project(title='Exact Paper', course_id=restricted_course['id'])
    _, restricted_sem_refusal, _, _ = _run_launcher(
        e2e_env['claude_launcher'],
        [
            'search',
            'saltmarsh',
            '--semantic',
            '--project',
            restricted_project['id'],
            '--agent-name',
            'claude-code',
            '--json',
        ],
        env=claude_env,
        cwd=workdir,
        expect_code=1,
    )
    assert restricted_sem_refusal['code'] == 'policy_refused'
    assert restricted_sem_refusal['policy_refusal']['rule'] == 'forbid_semantic_search'
    assert _read_openai_log(openai_log) == []

    # ------------------------------------------------------------------
    # 4. Final work-record verify & multi-host attribution integrity check
    # ------------------------------------------------------------------
    _, verified, _, _ = _run_launcher(
        e2e_env['checkout_launcher'],
        ['work-record', 'verify', pid, '--json'],
        env=author_env,
        cwd=workdir,
    )
    assert verified['valid'] is True
    assert verified['status'] == 'valid'
    assert verified['issues'] == []

    _, wr_show, _, _ = _run_launcher(
        e2e_env['checkout_launcher'],
        ['work-record', 'show', pid, '--json'],
        env=author_env,
        cwd=workdir,
    )
    entries = wr_show['entries']
    agent_entries = [e for e in entries if e['actor']['kind'] == 'agent']
    observed_hosts = {e['actor']['name'] for e in agent_entries}
    assert observed_hosts == {'antigravity', 'codex', 'claude-code'}
    assert all(e['category'] == 'ai_assistance' for e in agent_entries)

    observed_types = {e['entry_type'] for e in agent_entries}
    assert {
        'agent_search',
        'agent_read',
        'agent_citation',
        'agent_selection',
        'agent_action',
        'agent_policy_refusal',
    }.issubset(observed_types)

    # Confirm original synthetic books were never altered.
    assert e2e_env['local_epub'].read_bytes() == e2e_env['local_bytes_before']
    assert e2e_env['ext_epub'].read_bytes() == e2e_env['ext_bytes_before']


def test_skill_launcher_rejects_dangling_and_cyclic_symlinks_cleanly(tmp_path: Path):
    """Launcher fails closed with a clear message on broken or cyclic file symlinks."""
    staged = _stage_skill_checkout(tmp_path)
    workdir = tmp_path / 'caller'
    workdir.mkdir()

    dangling = tmp_path / 'dangling-library'
    dangling.symlink_to(tmp_path / 'nonexistent' / 'scripts' / 'library')
    launcher_body = staged['checkout_launcher'].read_text(encoding='utf-8')
    proc_dangling = subprocess.run(
        ['/bin/sh', '-c', launcher_body, str(dangling)],
        cwd=workdir,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert proc_dangling.returncode == 1
    assert 'cannot locate its source checkout' in proc_dangling.stderr

    # Dangling symlink whose parent directory is a valid scripts/ folder must fail closed too.
    valid_scripts_dir = staged['staged_checkout'] / 'skills' / 'library-search' / 'scripts'
    dangling_valid_dir = tmp_path / 'dangling-in-valid-dir'
    dangling_valid_dir.symlink_to(valid_scripts_dir / 'missing-launcher')
    proc_dangling_valid = subprocess.run(
        ['/bin/sh', '-c', launcher_body, str(dangling_valid_dir), '--help'],
        cwd=workdir,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert proc_dangling_valid.returncode == 1
    assert 'cannot locate its source checkout' in proc_dangling_valid.stderr

    # Symlink targeting a directory inside scripts/ must fail closed rather than exec bin/library.
    subdir = valid_scripts_dir / 'subdir'
    subdir.mkdir()
    dir_link = tmp_path / 'dir-link'
    dir_link.symlink_to(subdir, target_is_directory=True)
    proc_dir_link = subprocess.run(
        ['/bin/sh', '-c', launcher_body, str(dir_link), '--help'],
        cwd=workdir,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert proc_dir_link.returncode == 1
    assert 'cannot locate its source checkout' in proc_dir_link.stderr

    # Orphan copy outside a valid checkout exits 1 with a clear message.
    orphan_dir = tmp_path / 'orphan skill' / 'scripts'
    orphan_dir.mkdir(parents=True)
    orphan_launcher = orphan_dir / 'library'
    shutil.copy2(CHECKOUT / 'skills' / 'library-search' / 'scripts' / 'library', orphan_launcher)
    orphan_launcher.chmod(0o755)
    proc_orphan = subprocess.run(
        [str(orphan_launcher), 'status', '--json'],
        cwd=workdir,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_orphan.returncode == 1
    assert 'cannot locate its source checkout' in proc_orphan.stderr

    # Relative symlink pointing at the real staged launcher resolves cleanly even with spaces.
    rel_dir = tmp_path / 'relative link dir'
    rel_dir.mkdir()
    rel_link = rel_dir / 'library-rel'
    rel_link.symlink_to(os.path.relpath(staged['checkout_launcher'], rel_dir))
    proc_help = subprocess.run(
        [str(rel_link), '--help'],
        cwd=workdir,
        env=_subprocess_env(
            fake_providers=staged['fake_providers'],
            openai_log=tmp_path / 'unused.jsonl',
        ),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_help.returncode == 0
    assert 'agent' in proc_help.stdout

    # Circular symlink loop exits 1 cleanly instead of hanging.
    loop_a = tmp_path / 'loop-a'
    loop_b = tmp_path / 'loop-b'
    loop_a.symlink_to(loop_b)
    loop_b.symlink_to(loop_a)
    proc_guard = subprocess.run(
        ['/bin/sh', '-c', launcher_body, str(loop_a)],
        cwd=workdir,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert proc_guard.returncode == 1
    assert 'too many symlink levels' in proc_guard.stderr


def test_pyproject_has_zero_mcp_runtime_or_optional_dependencies():
    """Confirm no MCP runtime or optional dependencies exist in pyproject.toml."""
    pyproject = tomllib.loads((CHECKOUT / 'pyproject.toml').read_text(encoding='utf-8'))
    deps = list(pyproject['project'].get('dependencies', []))
    for extra_deps in pyproject['project'].get('optional-dependencies', {}).values():
        deps.extend(extra_deps)
    lowered = [d.lower() for d in deps]
    assert not any(
        name.startswith(('mcp', 'fastmcp', 'modelcontextprotocol'))
        or 'mcp' in name.split(';', 1)[0]
        for name in lowered
    ), f'Unexpected MCP dependency found: {deps}'
