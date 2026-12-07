"""Tests for the zero-dependency Agent CLI checkpoint: project logging, local-only bounds, and policy enforcement."""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import zipfile

from fastapi.testclient import TestClient
import pytest

from book_library import cli
from book_library.ai_policy import (
    DEFAULT_LOCAL_ONLY_MAX_BLOCKS,
    DEFAULT_LOCAL_ONLY_MAX_EXCERPT_CHARS,
    PolicyConfigurationError,
    truncate_excerpt,
)
from book_library.service import Library
from book_library.web import create_app


def _make_epub(path: Path, title: str, author: str, chapters: list[tuple[str, list[str]]]) -> None:
    """Create a synthetic multi-chapter EPUB with genuinely invented prose."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, 'w') as zf:
        zf.writestr('mimetype', 'application/epub+zip')
        zf.writestr(
            'META-INF/container.xml',
            '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>'
            '</container>',
        )
        manifest_items = ['<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>']
        spine_items = []
        nav_links = []
        for idx, (heading, paragraphs) in enumerate(chapters, 1):
            cid = f'c{idx}'
            href = f'{cid}.xhtml'
            manifest_items.append(f'<item id="{cid}" href="{href}" media-type="application/xhtml+xml"/>')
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


def _run_cli(
    monkeypatch,
    capsys,
    root: Path,
    argv: list[str],
    *,
    env: dict[str, str | None] | None = None,
) -> tuple[int, str, str]:
    for key in ('LIBRARY_PROJECT', 'LIBRARY_AGENT_NAME'):
        monkeypatch.delenv(key, raising=False)
    if env:
        for key, value in env.items():
            if value is None:
                monkeypatch.delenv(key, raising=False)
            else:
                monkeypatch.setenv(key, value)
    monkeypatch.setattr('sys.argv', ['library', '--root', str(root), *argv])
    code = cli.main()
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _run_json(
    monkeypatch,
    capsys,
    root: Path,
    argv: list[str],
    *,
    env: dict[str, str | None] | None = None,
    expect_code: int = 0,
) -> dict:
    code, out, err = _run_cli(monkeypatch, capsys, root, [*argv, '--json'], env=env)
    assert code == expect_code, f'Unexpected exit code {code}: stdout={out!r} stderr={err!r}'
    raw = out if code == 0 else err
    return json.loads(raw)


@pytest.fixture
def synth_library(tmp_path: Path):
    """Build a disposable library with one local-only book and one external-allowed book."""
    root = tmp_path / 'books'
    local_tail = 'SENTINEL_LOCAL_TAIL_DO_NOT_EXPOSE_TO_AGENT'
    external_tail = 'SENTINEL_EXTERNAL_TAIL_VISIBLE_ON_CONTINUATION'

    # Local-only book: long multi-paragraph chapter with repeated keyword and distinct tail sentinel.
    local_paras = [
        'Lantern telemetry begins at the harbor pier where brass compasses calibrate each watch. '
        + ('Harbor notebooks record every tidal lantern signal across the northern jetty. ' * 4),
        'Second paragraph on lantern optics explains glass prisms and storm shutters in careful detail. '
        + ('Prisms bend the amber lantern beam steadily through coastal fog and winter spray. ' * 6),
        'Third paragraph describes brass wick regulators and oil reservoirs inside the stone tower. '
        + ('Regulators keep the lantern flame even whenever gale gusts rattle the gallery rails. ' * 6),
        'Fourth paragraph documents archival maintenance logs for the outer beacon keeper. '
        + ('Maintenance ledgers note spare lenses and copper chimneys kept in cedar crates. ' * 5),
        f'Fifth closing paragraph holds the restricted archival marker {local_tail} for boundary testing.',
    ]
    local_ch2 = [
        'Second chapter on lantern signaling covers coastal bells and seasonal fog charts. '
        + ('Bell towers answer the harbor lantern whenever visibility drops past the sandbar. ' * 4),
        f'Closing note of second chapter contains {local_tail}_CH2.',
    ]
    local_epub = root / 'Clara Vance - Harbor Lantern Manual' / 'licensed-harbor.epub'
    _make_epub(
        local_epub,
        'Harbor Lantern Manual',
        'Clara Vance',
        [('Chapter 1: Harbor Optics', local_paras), ('Chapter 2: Fog Signals', local_ch2)],
    )

    # External-allowed book: long multi-paragraph chapter with shared keyword and tail sentinel.
    ext_paras = [
        'Lantern craftsmanship in rural workshops pairs hammered tin with hand-blown amber glass. '
        + ('Workshop apprentices measure lantern vents carefully before soldering each seam. ' * 4),
        'Second workshop paragraph explains handle rivets, hinged doors, and brass reflectors. '
        + ('Reflectors double the usable lantern light along gravel lanes after sunset. ' * 6),
        'Third workshop paragraph records winter repair habits across three mountain valleys. '
        + ('Travelers carry spare lantern glass wrapped in oiled wool inside their saddlebags. ' * 6),
        f'Fourth workshop paragraph ends with {external_tail} for continuation verification.',
    ]
    ext_epub = root / 'Martin Hale - Workshop Lantern Notes' / 'open-workshop.epub'
    _make_epub(
        ext_epub,
        'Workshop Lantern Notes',
        'Martin Hale',
        [('Chapter 1: Tinwork Basics', ext_paras)],
    )

    (root / '.catalog').mkdir(parents=True, exist_ok=True)
    (root / '.catalog' / 'library.json').write_text(
        json.dumps({
            'books': [
                {
                    'title': 'Harbor Lantern Manual',
                    'author': 'Clara Vance',
                    'folder': str(local_epub.parent),
                    'files': [{'path': str(local_epub), 'name': local_epub.name, 'format': 'epub'}],
                },
                {
                    'title': 'Workshop Lantern Notes',
                    'author': 'Martin Hale',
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
    local_work_id = books['Harbor Lantern Manual']
    ext_work_id = books['Workshop Lantern Notes']

    lib.set_ai_permission(
        local_work_id,
        'local_only',
        reason='Synthetic institutional library license prohibits external AI processing.',
        origin='institutional_license',
    )

    with lib._db() as db:
        local_passages = [
            r['id']
            for r in db.execute(
                'SELECT id FROM passages WHERE work_id=? AND boilerplate=0 ORDER BY ordinal',
                (local_work_id,),
            )
        ]
        ext_passages = [
            r['id']
            for r in db.execute(
                'SELECT id FROM passages WHERE work_id=? AND boilerplate=0 ORDER BY ordinal',
                (ext_work_id,),
            )
        ]
        local_units = [
            r['id']
            for r in db.execute(
                'SELECT id FROM reading_units WHERE work_id=? ORDER BY ordinal',
                (local_work_id,),
            )
        ]
        ext_units = [
            r['id']
            for r in db.execute(
                'SELECT id FROM reading_units WHERE work_id=? ORDER BY ordinal',
                (ext_work_id,),
            )
        ]

    # Create a long saved selection on the local-only book (spanning multiple paragraphs).
    local_unit_read = lib.read_unit(local_units[0])
    local_body_blocks = [b for b in local_unit_read['blocks'] if b['kind'] == 'paragraph' and b['text'].strip()]
    local_sel_ranges = [
        {'block_id': b['id'], 'start': 0, 'end': len(b['text'])}
        for b in local_body_blocks[:4]
    ]
    local_selection = lib.create_selection(local_units[0], local_sel_ranges)

    ext_unit_read = lib.read_unit(ext_units[0])
    ext_body_blocks = [b for b in ext_unit_read['blocks'] if b['kind'] == 'paragraph' and b['text'].strip()]
    ext_selection = lib.create_selection(
        ext_units[0],
        [{'block_id': ext_body_blocks[0]['id'], 'start': 0, 'end': 80}],
    )

    return {
        'root': root,
        'lib': lib,
        'local_work_id': local_work_id,
        'ext_work_id': ext_work_id,
        'local_passage_id': local_passages[0],
        'ext_passage_id': ext_passages[0],
        'local_unit_id': local_units[0],
        'ext_unit_id': ext_units[0],
        'local_selection_id': local_selection['id'],
        'ext_selection_id': ext_selection['id'],
        'local_anchor_block_id': local_body_blocks[2]['id'],
        'local_tail': local_tail,
        'external_tail': external_tail,
    }


# ---------------------------------------------------------------------------
# AC 1: Active-project CLI attribution, logging, isolation, and fail-closed
# ---------------------------------------------------------------------------

def test_non_project_human_cli_is_byte_identical_and_side_effect_free(synth_library, monkeypatch, capsys):
    root = synth_library['root']
    lib = synth_library['lib']
    assert not (lib.state / 'projects.json').exists()
    assert not (lib.state / 'work-records').exists()

    search_out = _run_json(monkeypatch, capsys, root, ['search', 'lantern', '--exact'])
    assert 'bounded' not in search_out
    assert search_out['direct']

    ctx_out = _run_json(monkeypatch, capsys, root, ['search', 'lantern', '--exact', '--with-context'])
    assert 'bounded' not in ctx_out
    assert all('bounded' not in h for h in ctx_out['direct'])

    read_out = _run_json(monkeypatch, capsys, root, ['read', synth_library['local_passage_id']])
    assert 'bounded' not in read_out
    assert len(read_out['passage']['text']) > DEFAULT_LOCAL_ONLY_MAX_EXCERPT_CHARS
    assert synth_library['local_tail'] in '\n'.join(b['text'] for b in read_out['blocks'])

    unit_out = _run_json(monkeypatch, capsys, root, ['read-unit', synth_library['local_unit_id']])
    assert 'bounded' not in unit_out
    combined_unit_text = '\n'.join(b['text'] for b in unit_out['blocks'])
    assert synth_library['local_tail'] in combined_unit_text

    contents_out = _run_json(monkeypatch, capsys, root, ['contents', synth_library['local_work_id']])
    assert 'bounded' not in contents_out

    cite_out = _run_json(monkeypatch, capsys, root, ['cite', synth_library['local_passage_id']])
    assert 'bounded' not in cite_out

    cite_unit_out = _run_json(monkeypatch, capsys, root, ['cite-unit', synth_library['local_unit_id']])
    assert 'bounded' not in cite_unit_out

    cite_sel_out = _run_json(monkeypatch, capsys, root, ['cite-selection', synth_library['local_selection_id']])
    assert 'bounded' not in cite_sel_out
    assert len(cite_sel_out['quotation']) > DEFAULT_LOCAL_ONLY_MAX_EXCERPT_CHARS

    # Still no projects.json or work-records directory created.
    assert not (lib.state / 'projects.json').exists()
    assert not (lib.state / 'work-records').exists()


def test_active_project_cli_logs_all_eight_commands_with_actor_attribution(synth_library, monkeypatch, capsys):
    root = synth_library['root']
    lib = synth_library['lib']
    course = lib.create_course(term='Spring 2027', title='Coastal Studies')
    project = lib.create_project(title='Optics Research Paper', course_id=course['id'])
    pid = project['id']

    # Exercise all 8 commands via env vars + explicit flag override.
    env = {'LIBRARY_PROJECT': pid, 'LIBRARY_AGENT_NAME': 'Codex'}
    _run_json(monkeypatch, capsys, root, ['search', 'lantern'], env=env)
    _run_json(monkeypatch, capsys, root, ['search', 'lantern', '--with-context'], env=env)
    _run_json(monkeypatch, capsys, root, ['read', synth_library['ext_passage_id']], env=env)
    _run_json(monkeypatch, capsys, root, ['contents', synth_library['ext_work_id']], env=env)
    _run_json(monkeypatch, capsys, root, ['read-unit', synth_library['ext_unit_id']], env=env)
    _run_json(monkeypatch, capsys, root, ['cite', synth_library['ext_passage_id']], env=env)
    _run_json(monkeypatch, capsys, root, ['cite-unit', synth_library['ext_unit_id']], env=env)
    _run_json(monkeypatch, capsys, root, ['cite-selection', synth_library['ext_selection_id']], env=env)

    # Explicit --agent-name overrides LIBRARY_AGENT_NAME.
    usage_event = json.dumps({
        'id': 'use_agent_1',
        'kind': 'selected',
        'work_id': synth_library['ext_work_id'],
        'evidence': 'Recorded during lantern workshop verification.',
    })
    rec = _run_json(
        monkeypatch,
        capsys,
        root,
        ['usage', 'record', '--event', usage_event, '--agent-name', 'Antigravity'],
        env=env,
    )
    assert rec['project_id'] == pid
    assert not rec.get('duplicate')

    # Duplicate usage record does NOT append another work-record entry.
    dup = _run_json(
        monkeypatch,
        capsys,
        root,
        ['usage', 'record', '--event', usage_event, '--agent-name', 'Antigravity'],
        env=env,
    )
    assert dup.get('duplicate') is True

    # Human project call (no agent name) logs under user / author_work.
    _run_json(
        monkeypatch,
        capsys,
        root,
        ['read', synth_library['local_passage_id'], '--project', pid],
    )

    verified = lib.verify_work_record(pid)
    assert verified['valid'] is True
    record = lib.project_work_record(pid)
    entries = record['entries']
    # 1 opening governance entry + 9 agent entries + 1 human entry = 11
    assert len(entries) == 11

    agent_entries = [e for e in entries if e['actor']['kind'] == 'agent']
    assert len(agent_entries) == 9
    assert [e['details']['cli_command'] for e in agent_entries[:-1]] == [
        'search',
        'search',
        'read',
        'contents',
        'read-unit',
        'cite',
        'cite-unit',
        'cite-selection',
    ]
    assert agent_entries[-1]['details']['usage_id'] == 'use_agent_1'
    assert agent_entries[-1]['details']['usage_kind'] == 'selected'
    assert agent_entries[-1]['producer'] == 'reading_room_cli'
    assert [e['entry_type'] for e in agent_entries] == [
        'agent_search',
        'agent_search',
        'agent_read',
        'agent_read',
        'agent_read',
        'agent_citation',
        'agent_citation',
        'agent_citation',
        'agent_action',
    ]
    assert all(e['category'] == 'ai_assistance' for e in agent_entries)
    assert all(e['actor']['name'] == 'Codex' for e in agent_entries[:-1])
    assert agent_entries[-1]['actor']['name'] == 'Antigravity'

    human_entries = [e for e in entries if e['entry_type'] == 'author_action']
    assert len(human_entries) == 1
    assert human_entries[0]['actor']['kind'] == 'user'
    assert human_entries[0]['category'] == 'author_work'
    assert human_entries[0]['details']['cli_command'] == 'read'


def test_disabled_project_records_nothing_and_creates_no_directory(synth_library, monkeypatch, capsys):
    root = synth_library['root']
    lib = synth_library['lib']
    standalone = lib.create_project(title='Private Notes')
    assert standalone['work_record_enabled'] is False
    wr_dir = lib.state / 'work-records' / standalone['id']
    assert not wr_dir.exists()

    env = {'LIBRARY_PROJECT': standalone['id'], 'LIBRARY_AGENT_NAME': 'Claude Code'}
    _run_json(monkeypatch, capsys, root, ['search', 'lantern'], env=env)
    _run_json(monkeypatch, capsys, root, ['read', synth_library['ext_passage_id']], env=env)
    _run_json(
        monkeypatch,
        capsys,
        root,
        ['usage', 'record', '--event', json.dumps({'kind': 'inspected', 'evidence': 'Checked lantern reference.'})],
        env=env,
    )
    assert not wr_dir.exists()
    assert not (lib.state / 'work-records').exists()


def test_invalid_archived_and_tampered_projects_fail_closed_before_read_or_usage_mutation(
    synth_library, monkeypatch, capsys
):
    root = synth_library['root']
    lib = synth_library['lib']
    usage_path = lib.state / 'usage.jsonl'
    assert not usage_path.exists()

    course = lib.create_course(term='Spring 2027', title='Navigation')
    archived = lib.create_project(title='Archived Essay', course_id=course['id'])
    lib.archive_project(archived['id'])

    tampered = lib.create_project(title='Tampered Essay', course_id=course['id'])
    log_path = lib.state / 'work-records' / tampered['id'] / 'entries.jsonl'
    log_path.write_text(log_path.read_text(encoding='utf-8').replace('Enabled', 'Altered'), encoding='utf-8')

    ev = json.dumps({'kind': 'used', 'evidence': 'Must not persist when preflight fails.'})
    for bad_pid in ('project_does_not_exist', '../escape', '   ', archived['id'], tampered['id']):
        err_read = _run_json(
            monkeypatch,
            capsys,
            root,
            ['read', synth_library['ext_passage_id'], '--project', bad_pid, '--agent-name', 'Codex'],
            expect_code=1,
        )
        assert 'error' in err_read
        assert 'Lantern craftsmanship' not in json.dumps(err_read)

        err_use = _run_json(
            monkeypatch,
            capsys,
            root,
            ['usage', 'record', '--project', bad_pid, '--agent-name', 'Codex', '--event', ev],
            expect_code=1,
        )
        assert 'error' in err_use
        assert not usage_path.exists()

    # Conflicting project IDs between LIBRARY_PROJECT and --event also fail before mutating usage.jsonl.
    active = lib.create_project(title='Active Essay', course_id=course['id'])
    other = lib.create_project(title='Other Essay', course_id=course['id'])
    conflict_ev = json.dumps({'kind': 'used', 'evidence': 'Conflict check', 'project_id': other['id']})
    err_conflict = _run_json(
        monkeypatch,
        capsys,
        root,
        ['usage', 'record', '--event', conflict_ev],
        env={'LIBRARY_PROJECT': active['id'], 'LIBRARY_AGENT_NAME': 'Codex'},
        expect_code=1,
    )
    assert 'Conflicting project_id' in err_conflict['error']
    assert not usage_path.exists()


def test_lock_ordering_acquires_writer_before_work_record_store_append(synth_library, monkeypatch):
    lib = synth_library['lib']
    course = lib.create_course(term='Spring 2027', title='Lock Order Seminar')
    project = lib.create_project(title='Lock Order Paper', course_id=course['id'])

    import book_library.work_records as wr_mod

    events: list[str] = []
    real_writer = wr_mod.writer
    real_append = wr_mod.WorkRecordStore.append

    class SpyWriter:
        def __init__(self, state):
            self._inner = real_writer(state)

        def __enter__(self):
            res = self._inner.__enter__()
            events.append('writer_enter')
            return res

        def __exit__(self, *exc):
            events.append('writer_exit')
            return self._inner.__exit__(*exc)

    def spy_append(self, *args, **kwargs):
        events.append('work_record_append')
        return real_append(self, *args, **kwargs)

    monkeypatch.setattr(wr_mod, 'writer', SpyWriter)
    monkeypatch.setattr(wr_mod.WorkRecordStore, 'append', spy_append)

    wr_mod.record_cli_project_activity(
        lib,
        project['id'],
        action='contents',
        result={'work': {'id': synth_library['ext_work_id'], 'title': 'Workshop Lantern Notes'}, 'nodes': [], 'total_nodes': 1, 'offset': 0},
        actor={'kind': 'agent', 'id': 'agent_codex', 'name': 'Codex'},
    )
    assert events == ['writer_enter', 'work_record_append', 'writer_exit']


# ---------------------------------------------------------------------------
# AC 2: Read-only `library agent context`
# ---------------------------------------------------------------------------

def test_agent_context_returns_project_policy_and_work_record_read_only(synth_library, monkeypatch, capsys):
    root = synth_library['root']
    lib = synth_library['lib']
    course = lib.create_course(
        term='Spring 2027',
        title='Maritime History',
        ai_policy='Use local exact search only; no automated drafting.',
        ai_policy_restrictions={'forbid_semantic_search': True, 'max_excerpt_chars': 400},
    )
    project = lib.create_project(
        title='Beacon Paper',
        course_id=course['id'],
        ai_policy='Keep excerpts under two blocks.',
        ai_policy_restrictions={'max_excerpt_blocks': 2},
    )
    before_count = lib.project_work_record(project['id'])['verification']['entry_count']

    ctx = _run_json(
        monkeypatch,
        capsys,
        root,
        ['agent', 'context', '--project', project['id'], '--agent-name', 'Codex'],
    )
    assert ctx['project']['id'] == project['id']
    assert ctx['project']['parent_type'] == 'course'
    assert ctx['project']['parent_title'] == 'Maritime History'
    assert ctx['project']['parent_term'] == 'Spring 2027'
    assert ctx['actor'] == {'kind': 'agent', 'id': 'agent_codex', 'name': 'Codex'}
    assert 'Use local exact search only' in ctx['ai_policy']['ai_policy_text']
    assert 'Keep excerpts under two blocks.' in ctx['ai_policy']['ai_policy_text']
    assert ctx['ai_policy']['effective_restrictions']['forbid_semantic_search'] is True
    assert ctx['ai_policy']['effective_restrictions']['max_excerpt_chars'] == 400
    assert ctx['ai_policy']['effective_restrictions']['max_excerpt_blocks'] == 2
    assert ctx['ai_policy']['restriction_sources']['forbid_semantic_search'] == 'course'
    assert ctx['ai_policy']['restriction_sources']['max_excerpt_blocks'] == 'project'
    assert ctx['work_record']['enabled'] is True
    assert ctx['work_record']['valid'] is True
    assert ctx['work_record']['entry_count'] == before_count
    assert ctx['agent_defaults']['search_default_engine'] == 'exact'

    # Strictly read-only: entry count did not increase.
    assert lib.project_work_record(project['id'])['verification']['entry_count'] == before_count

    # Also works with parent-level --json placement and env vars, and creates no dir for disabled projects.
    disabled = lib.create_project(
        title='Locked Project',
        ai_policy_restrictions={'forbid_all_ai': True},
    )
    code, out, err = _run_cli(
        monkeypatch,
        capsys,
        root,
        ['agent', '--json', 'context'],
        env={'LIBRARY_PROJECT': disabled['id'], 'LIBRARY_AGENT_NAME': 'Gemini'},
    )
    assert code == 0, err
    ctx_disabled = json.loads(out)
    assert ctx_disabled['ai_policy']['effective_restrictions']['forbid_all_ai'] is True
    assert ctx_disabled['work_record']['enabled'] is False
    assert not (lib.state / 'work-records' / disabled['id']).exists()

    # Archived project fails closed on agent context.
    lib.archive_project(disabled['id'])
    err_arch = _run_json(
        monkeypatch,
        capsys,
        root,
        ['agent', 'context', '--project', disabled['id'], '--agent-name', 'Codex'],
        expect_code=1,
    )
    assert 'archived' in err_arch['error'].lower()

    # Tampered work record is honestly reported read-only by agent context.
    log_path = lib.state / 'work-records' / project['id'] / 'entries.jsonl'
    log_path.write_text(log_path.read_text(encoding='utf-8').replace('Enabled', 'Tampered'), encoding='utf-8')
    tampered_ctx = _run_json(
        monkeypatch,
        capsys,
        root,
        ['agent', 'context', '--project', project['id'], '--agent-name', 'Codex'],
    )
    assert tampered_ctx['work_record']['valid'] is False
    assert tampered_ctx['work_record']['status'] == 'tampered'
    assert tampered_ctx['work_record']['issues']


# ---------------------------------------------------------------------------
# AC 3: Fail-closed local_only bounded excerpts in agent mode vs full human/UI
# ---------------------------------------------------------------------------

def test_local_only_bounded_excerpts_across_read_read_unit_search_cite_and_usage(
    synth_library, monkeypatch, capsys
):
    root = synth_library['root']
    lib = synth_library['lib']
    tail = synth_library['local_tail']

    # Works in agent mode even WITHOUT --project (source permission follows source everywhere).
    agent_env = {'LIBRARY_AGENT_NAME': 'Codex'}

    # 1. `read` on local_only source: bounded to 600 chars / 3 blocks, no neighbors/continuation.
    read_local = _run_json(
        monkeypatch,
        capsys,
        root,
        ['read', synth_library['local_passage_id']],
        env=agent_env,
    )
    assert read_local['bounded'] is True
    assert read_local['source_permission'] == 'local_only'
    assert read_local['bound_scope'] == 'source_permission'
    assert 'Local only' in read_local['bound_reason']
    assert len(read_local['passage']['text']) <= DEFAULT_LOCAL_ONLY_MAX_EXCERPT_CHARS
    assert len(read_local['blocks']) <= DEFAULT_LOCAL_ONLY_MAX_BLOCKS
    assert tail not in json.dumps(read_local)
    assert read_local['previous'] is None
    assert read_local['next'] is None
    assert read_local['next_offset'] is None
    assert read_local['previous_offset'] is None
    assert read_local['context_limit'] == 0

    # Stepping past offset=0 is refused with structured policy_refused and override_allowed=False.
    offset_refusal = _run_json(
        monkeypatch,
        capsys,
        root,
        ['read', synth_library['local_passage_id'], '--offset', '200'],
        env=agent_env,
        expect_code=1,
    )
    assert offset_refusal['code'] == 'policy_refused'
    assert offset_refusal['policy_refusal']['rule'] == 'local_only_excerpt_bound'
    assert offset_refusal['policy_refusal']['scope'] == 'source_permission'
    assert offset_refusal['policy_refusal']['override_allowed'] is False

    # 2. `read-unit` on local_only source: bounded excerpt, cursor/anchor navigation refused.
    unit_local = _run_json(
        monkeypatch,
        capsys,
        root,
        ['read-unit', synth_library['local_unit_id']],
        env=agent_env,
    )
    assert unit_local['bounded'] is True
    assert unit_local['source_permission'] == 'local_only'
    assert len(unit_local['blocks']) <= DEFAULT_LOCAL_ONLY_MAX_BLOCKS
    assert sum(len(b['text']) for b in unit_local['blocks']) <= DEFAULT_LOCAL_ONLY_MAX_EXCERPT_CHARS
    assert unit_local['next_cursor'] is None
    assert unit_local['previous_cursor'] is None
    assert tail not in json.dumps(unit_local)

    for nav_args in (['--cursor', '120'], ['--anchor', synth_library['local_anchor_block_id']]):
        nav_refusal = _run_json(
            monkeypatch,
            capsys,
            root,
            ['read-unit', synth_library['local_unit_id'], *nav_args],
            env=agent_env,
            expect_code=1,
        )
        assert nav_refusal['code'] == 'policy_refused'
        assert nav_refusal['policy_refusal']['override_allowed'] is False

    # 3. `search --with-context`: local_only hits strictly bounded (cumulative per work), external hits full.
    search_ctx = _run_json(
        monkeypatch,
        capsys,
        root,
        ['search', 'lantern', '--with-context'],
        env=agent_env,
    )
    assert search_ctx['bounded'] is True
    assert tail not in json.dumps(search_ctx)
    local_hits = [h for h in search_ctx['direct'] if h['work_id'] == synth_library['local_work_id']]
    ext_hits = [h for h in search_ctx['direct'] if h['work_id'] == synth_library['ext_work_id']]
    assert len(local_hits) >= 2  # Both chapters match "lantern"
    assert len(ext_hits) >= 1

    total_local_ctx_chars = sum(h['context']['chars'] for h in local_hits if h.get('context'))
    total_local_snippet_chars = sum(len(h['text']) for h in local_hits)
    assert total_local_ctx_chars <= DEFAULT_LOCAL_ONLY_MAX_EXCERPT_CHARS
    assert total_local_snippet_chars <= DEFAULT_LOCAL_ONLY_MAX_EXCERPT_CHARS
    for h in local_hits:
        assert h['bounded'] is True
        assert h['source_permission'] == 'local_only'
        assert h['context']['bounded'] is True
        assert h['context']['before'] == ''
        assert h['context']['after'] == ''
        assert h['context']['next_offset'] is None
        assert h['context']['previous_passage'] is None
        assert h['context']['next_passage'] is None

    for h in ext_hits:
        assert h['bounded'] is False
        assert h['source_permission'] == 'external_allowed'
        assert h['context']['bounded'] is False
        assert synth_library['external_tail'] in h['context']['passage']

    # 4. `cite-selection` & `usage record` bound returned quotation on local_only sources.
    cite_sel = _run_json(
        monkeypatch,
        capsys,
        root,
        ['cite-selection', synth_library['local_selection_id']],
        env=agent_env,
    )
    assert cite_sel['bounded'] is True
    assert len(cite_sel['quotation']) <= DEFAULT_LOCAL_ONLY_MAX_EXCERPT_CHARS
    assert tail not in json.dumps(cite_sel)

    use_sel = _run_json(
        monkeypatch,
        capsys,
        root,
        [
            'usage',
            'record',
            '--event',
            json.dumps({
                'kind': 'selected',
                'target_scope': 'selection',
                'target_id': synth_library['local_selection_id'],
                'evidence': 'Agent recorded selection.',
            }),
        ],
        env=agent_env,
    )
    assert use_sel['bounded'] is True
    assert len(use_sel['quotation']) <= DEFAULT_LOCAL_ONLY_MAX_EXCERPT_CHARS
    assert tail not in json.dumps(use_sel)

    # 5. Configurable excerpt bounds via author `library agent policy configure`.
    configured = _run_json(
        monkeypatch,
        capsys,
        root,
        ['agent', 'policy', 'configure', '--local-only-max-excerpt-chars', '220', '--local-only-max-blocks', '1'],
    )
    assert configured == {'local_only_max_excerpt_chars': 220, 'local_only_max_blocks': 1}
    read_narrowed = _run_json(
        monkeypatch,
        capsys,
        root,
        ['read', synth_library['local_passage_id']],
        env=agent_env,
    )
    assert read_narrowed['bounded'] is True
    assert len(read_narrowed['passage']['text']) <= 220
    assert len(read_narrowed['blocks']) <= 1

    # 6. Human CLI (no agent name) and local Web UI still read FULL chapters of local_only books.
    human_unit = _run_json(monkeypatch, capsys, root, ['read-unit', synth_library['local_unit_id']])
    assert tail in '\n'.join(b['text'] for b in human_unit['blocks'])

    app = create_app(lib, enable_intake_worker=False)
    with TestClient(app, base_url='http://127.0.0.1:18765') as client:
        ui_read = client.get(f"/api/read/{synth_library['local_passage_id']}")
        assert ui_read.status_code == 200
        assert len(ui_read.json()['passage']['text']) > DEFAULT_LOCAL_ONLY_MAX_EXCERPT_CHARS
        assert tail in '\n'.join(b['text'] for b in ui_read.json()['blocks'])
        ui_unit = client.get(f"/api/units/{synth_library['local_unit_id']}")
        assert ui_unit.status_code == 200
        assert tail in '\n'.join(b['text'] for b in ui_unit.json()['blocks'])


def test_truncate_excerpt_respects_combining_marks_and_block_extras_budget(synth_library):
    # Combining marks must stay attached to their base character and total length <= max_chars.
    composed = 'a' + 'e\u0301' + 'z'
    clipped, truncated = truncate_excerpt(composed, 3)
    assert truncated is True
    assert len(clipped) <= 3
    assert not clipped.endswith('\u0301…')
    assert clipped == 'a…'

    # Table cells and link extras cannot smuggle text past max_excerpt_chars.
    from book_library.agent_checkpoint import AgentCheckpoint
    from book_library.work_record import Actor

    cp = AgentCheckpoint(synth_library['lib'], actor=Actor.agent('Codex'), project=None)
    decision = cp.resolve_source_policy(synth_library['local_work_id'])
    raw = {
        'passage': {'id': 'p1', 'work_id': synth_library['local_work_id'], 'text': 'Short table intro.'},
        'passage_chars': 18,
        'blocks': [
            {
                'id': 'b1',
                'kind': 'table',
                'text': 'Short table intro.',
                'selected': True,
                'cells': [['Row ' + ('X' * 1500)]],
                'links': [{'label': 'Link ' + ('Y' * 1500)}],
            }
        ],
        'warnings': [],
        'truncated': False,
        'offset': 0,
        'max_chars': 20000,
    }
    bounded = cp.apply_read_bounds(raw, decision)
    assert bounded['bounded'] is True
    assert 'cells' not in bounded['blocks'][0]
    assert bounded['blocks'][0]['links'] == []
    assert 'XXXX' not in json.dumps(bounded)
    assert 'YYYY' not in json.dumps(bounded)


# ---------------------------------------------------------------------------
# AC 4: Project AI policy enforcement, narrowing, refusals, author overrides
# ---------------------------------------------------------------------------

def test_project_policy_narrowing_refusals_and_author_only_overrides(synth_library, monkeypatch, capsys):
    root = synth_library['root']
    lib = synth_library['lib']

    # Course restricts reading and sets 500-char cap; Project tries broader 3000-char cap and forbids contents/cite/use.
    course = lib.create_course(
        term='Spring 2027',
        title='Ethics Seminar',
        ai_policy='No agent reading or citation drafting without explicit override.',
        ai_policy_restrictions={
            'forbid_reading': True,
            'max_excerpt_chars': 500,
        },
    )
    project = lib.create_project(
        title='Final Paper',
        course_id=course['id'],
        ai_policy_restrictions={
            'forbid_reading': False,  # Cannot silently relax Course prohibition!
            'forbid_contents': True,
            'forbid_citation_drafting': True,
            'forbid_record_use': True,
            'max_excerpt_chars': 3000,  # Cannot broaden Course 500-char cap or local_only 600-char cap!
        },
    )
    pid = project['id']
    assert project['effective_ai_policy_restrictions']['forbid_reading'] is True
    assert project['effective_ai_policy_restrictions']['max_excerpt_chars'] == 500

    env = {'LIBRARY_PROJECT': pid, 'LIBRARY_AGENT_NAME': 'Codex'}

    # 1. Refused commands return structured policy_refused JSON + non-zero exit + work-record refusal entry.
    for argv, expected_rule in (
        (['read', synth_library['ext_passage_id']], 'forbid_reading'),
        (['read-unit', synth_library['ext_unit_id']], 'forbid_reading'),
        (['search', 'lantern', '--with-context'], 'forbid_reading'),
        (['contents', synth_library['ext_work_id']], 'forbid_contents'),
        (['cite', synth_library['ext_passage_id']], 'forbid_citation_drafting'),
        (['cite-unit', synth_library['ext_unit_id']], 'forbid_citation_drafting'),
        (['cite-selection', synth_library['ext_selection_id']], 'forbid_citation_drafting'),
        (
            ['usage', 'record', '--event', json.dumps({'kind': 'used', 'evidence': 'Should be refused'})],
            'forbid_record_use',
        ),
    ):
        err = _run_json(monkeypatch, capsys, root, argv, env=env, expect_code=1)
        assert err['code'] == 'policy_refused'
        assert err['policy_refusal']['rule'] == expected_rule
        assert err['policy_refusal']['scope'] == 'project_policy'
        assert err['policy_refusal']['override_allowed'] is True
        assert err['policy_refusal']['work_record_recorded'] is True
        assert err['policy_refusal']['work_record_entry_id']

    # usage.jsonl was NOT created/mutated when forbid_record_use refused!
    assert not (lib.state / 'usage.jsonl').exists()

    # 2. Agent session CANNOT grant itself an override, change restrictions, disable work record, or relax ai-permission!
    for forbidden_admin_argv in (
        ['project', 'override-add', pid, '--rule', 'forbid_reading', '--reason', 'Agent attempting self-override'],
        ['project', 'update', pid, '--ai-restrictions', json.dumps({'forbid_contents': False})],
        ['course', 'update', course['id'], '--ai-restrictions', json.dumps({'forbid_reading': False})],
        ['agent', 'policy', 'configure', '--local-only-max-excerpt-chars', '4000'],
        ['work-record', 'disable', pid],
        [
            'ai-permission',
            'set',
            synth_library['local_work_id'],
            '--permission',
            'external-allowed',
            '--reason',
            'Agent attempting relaxation',
            '--confirm-less-restrictive',
        ],
    ):
        refused = _run_json(monkeypatch, capsys, root, forbidden_admin_argv, env=env, expect_code=1)
        assert refused['code'] == 'policy_refused'
        assert refused['policy_refusal']['override_allowed'] is False

    # 3. Author cannot override source-level local_only permission or omit reason.
    bad_source_override = _run_json(
        monkeypatch,
        capsys,
        root,
        ['project', 'override-add', pid, '--rule', 'local_only', '--reason', 'Cannot broaden source'],
        expect_code=1,
    )
    assert 'cannot be overridden' in bad_source_override['error'].lower()

    missing_reason = _run_json(
        monkeypatch,
        capsys,
        root,
        ['project', 'override-add', pid, '--rule', 'forbid_reading', '--reason', '   '],
        expect_code=1,
    )
    assert 'reason' in missing_reason['error'].lower()

    # 4. Author records explicit overrides with reasons (no LIBRARY_AGENT_NAME set).
    ov_read = _run_json(
        monkeypatch,
        capsys,
        root,
        [
            'project',
            'override-add',
            pid,
            '--rule',
            'forbid_reading',
            '--reason',
            'Instructor approved bounded source verification for this seminar paper.',
        ],
    )
    assert ov_read['override']['recorded_by'] == 'user'
    assert ov_read['override']['actor']['kind'] == 'user'
    assert ov_read['work_record_recorded'] is True

    # Reading external_allowed book now succeeds, still narrowed by Course's 500-char cap!
    ext_read_capped = _run_json(
        monkeypatch,
        capsys,
        root,
        ['read', synth_library['ext_passage_id']],
        env=env,
    )
    assert ext_read_capped['bounded'] is True
    assert ext_read_capped['bound_scope'] == 'project_policy'
    assert len(ext_read_capped['passage']['text']) <= 500

    # Author overrides max_excerpt_chars -> external_allowed book becomes UNBOUNDED,
    # while local_only book STILL stays bounded to library local_only cap (600 chars)!
    ov_chars = _run_json(
        monkeypatch,
        capsys,
        root,
        [
            'project',
            'override-add',
            pid,
            '--rule',
            'max_excerpt_chars',
            '--reason',
            'Full chapter reading permitted for open sources.',
        ],
    )
    assert ov_chars['override']['active'] is True

    ext_read_full = _run_json(
        monkeypatch,
        capsys,
        root,
        ['read', synth_library['ext_passage_id']],
        env=env,
    )
    assert ext_read_full['bounded'] is False
    assert synth_library['external_tail'] in ext_read_full['passage']['text']

    local_read_still_bounded = _run_json(
        monkeypatch,
        capsys,
        root,
        ['read', synth_library['local_passage_id']],
        env=env,
    )
    assert local_read_still_bounded['bounded'] is True
    assert local_read_still_bounded['source_permission'] == 'local_only'
    assert len(local_read_still_bounded['passage']['text']) <= DEFAULT_LOCAL_ONLY_MAX_EXCERPT_CHARS
    assert synth_library['local_tail'] not in json.dumps(local_read_still_bounded)

    # 5. Author revokes forbid_reading override -> reading is blocked again!
    revoked = _run_json(
        monkeypatch,
        capsys,
        root,
        [
            'project',
            'override-revoke',
            pid,
            '--override-id',
            ov_read['override']['id'],
            '--reason',
            'Verification pass finished.',
        ],
    )
    assert revoked['override']['active'] is False
    assert revoked['work_record_recorded'] is True

    reblocked = _run_json(
        monkeypatch,
        capsys,
        root,
        ['read', synth_library['ext_passage_id']],
        env=env,
        expect_code=1,
    )
    assert reblocked['code'] == 'policy_refused'
    assert reblocked['policy_refusal']['rule'] == 'forbid_reading'

    # Work record contains all refusals + override record/revoke events and verifies cleanly.
    wr = lib.project_work_record(pid)
    assert wr['verification']['valid'] is True
    entry_types = [e['entry_type'] for e in wr['entries']]
    assert 'agent_policy_refusal' in entry_types
    assert 'policy_override_recorded' in entry_types
    assert 'policy_override_revoked' in entry_types


def test_disabled_work_record_project_still_enforces_project_ai_policy(synth_library, monkeypatch, capsys):
    root = synth_library['root']
    lib = synth_library['lib']
    standalone = lib.create_project(
        title='Disabled Record Restricted Project',
        ai_policy_restrictions={'forbid_all_ai': True},
    )
    assert standalone['work_record_enabled'] is False

    err = _run_json(
        monkeypatch,
        capsys,
        root,
        ['search', 'lantern', '--project', standalone['id'], '--agent-name', 'Codex'],
        expect_code=1,
    )
    assert err['code'] == 'policy_refused'
    assert err['policy_refusal']['rule'] == 'forbid_all_ai'
    assert err['policy_refusal']['work_record_recorded'] is False
    assert not (lib.state / 'work-records' / standalone['id']).exists()


def test_tampered_work_record_blocks_override_before_saving_projects_json(synth_library):
    lib = synth_library['lib']
    course = lib.create_course(
        term='Spring 2027',
        title='Integrity Course',
        ai_policy_restrictions={'forbid_reading': True},
    )
    project = lib.create_project(title='Tampered Override Test', course_id=course['id'])
    before_bytes = (lib.state / 'projects.json').read_bytes()

    log_path = lib.state / 'work-records' / project['id'] / 'entries.jsonl'
    log_path.write_text(log_path.read_text(encoding='utf-8').replace('Enabled', 'Corrupted'), encoding='utf-8')

    from book_library.work_record import WorkRecordIntegrityError

    with pytest.raises(WorkRecordIntegrityError):
        lib.record_project_ai_override(
            project['id'],
            rule='forbid_reading',
            reason='Should fail because audit chain is tampered.',
        )
    assert (lib.state / 'projects.json').read_bytes() == before_bytes


# ---------------------------------------------------------------------------
# AC 5: Safe agent defaults (exact by default, zero surprise paid calls),
#       explicit continuation cursors, zero new deps, fail-closed I/O security
# ---------------------------------------------------------------------------

def test_agent_search_defaults_to_exact_and_never_triggers_surprise_paid_calls(
    synth_library, monkeypatch, capsys
):
    root = synth_library['root']
    lib = synth_library['lib']

    # Enable OpenAI semantic search in config.json and instrument semantic_library.search with a spy.
    config_path = lib.state / 'config.json'
    config = json.loads(config_path.read_text(encoding='utf-8')) if config_path.exists() else {}
    config['semantic'] = {'enabled': True, 'full_build_approved': True, 'engine': 'openai'}
    config_path.write_text(json.dumps(config), encoding='utf-8')

    import book_library.semantic_library as sem_lib

    semantic_calls: list[str] = []

    def fake_semantic_search(library, query, limit=60):
        semantic_calls.append(query)
        return []

    monkeypatch.setattr(sem_lib, 'search', fake_semantic_search)

    # 1. Agent search WITHOUT --exact / --semantic / --engine defaults to wholly local exact (ZERO paid calls).
    res_default = _run_json(
        monkeypatch,
        capsys,
        root,
        ['search', 'lantern'],
        env={'LIBRARY_AGENT_NAME': 'Codex'},
    )
    assert semantic_calls == []
    assert any('processed locally' in w for w in res_default['warnings'])

    # 2. Agent search WITH explicit --semantic when authorized AND allowed invokes semantic search.
    _run_json(
        monkeypatch,
        capsys,
        root,
        ['search', 'lantern', '--semantic'],
        env={'LIBRARY_AGENT_NAME': 'Codex'},
    )
    assert semantic_calls == ['lantern']

    # 3. Project policy `forbid_semantic_search` / `require_local_only` refuses --semantic / --engine openai BEFORE paid call!
    semantic_calls.clear()
    course = lib.create_course(
        term='Spring 2027',
        title='Local Only Course',
        ai_policy_restrictions={'forbid_semantic_search': True},
    )
    project = lib.create_project(title='Local Essay', course_id=course['id'])
    refused = _run_json(
        monkeypatch,
        capsys,
        root,
        ['search', 'lantern', '--engine', 'openai', '--project', project['id'], '--agent-name', 'Codex'],
        expect_code=1,
    )
    assert refused['code'] == 'policy_refused'
    assert refused['policy_refusal']['rule'] == 'forbid_semantic_search'
    assert semantic_calls == []

    # Default agent search (no flag) on the same project SUCCEEDS because agent mode defaults to --exact!
    allowed_exact = _run_json(
        monkeypatch,
        capsys,
        root,
        ['search', 'lantern', '--project', project['id'], '--agent-name', 'Codex'],
    )
    assert allowed_exact['direct']
    assert semantic_calls == []

    # 4. When OpenAI semantic search is NOT authorized in config.json, explicit --engine openai / --semantic fails closed with ZERO paid calls.
    config['semantic'] = {'enabled': False, 'full_build_approved': False, 'engine': 'openai'}
    config_path.write_text(json.dumps(config), encoding='utf-8')
    for flag in (['--engine', 'openai'], ['--semantic']):
        denied = _run_json(
            monkeypatch,
            capsys,
            root,
            ['search', 'lantern', *flag, '--agent-name', 'Codex'],
            expect_code=1,
        )
        assert 'not enabled and authorized' in denied['error'].lower()
        assert semantic_calls == []


def test_unbounded_external_allowed_preserves_explicit_continuation_cursors_in_agent_mode(
    synth_library, monkeypatch, capsys
):
    root = synth_library['root']
    env = {'LIBRARY_AGENT_NAME': 'Codex'}

    first_slice = _run_json(
        monkeypatch,
        capsys,
        root,
        ['read', synth_library['ext_passage_id'], '--max-chars', '500'],
        env=env,
    )
    assert first_slice['bounded'] is False
    assert first_slice['offset'] == 0
    assert isinstance(first_slice['next_offset'], int) and first_slice['next_offset'] > 0

    second_slice = _run_json(
        monkeypatch,
        capsys,
        root,
        ['read', synth_library['ext_passage_id'], '--offset', str(first_slice['next_offset']), '--max-chars', '2000'],
        env=env,
    )
    assert second_slice['bounded'] is False
    assert second_slice['offset'] == first_slice['next_offset']
    assert second_slice['previous_offset'] == 0
    assert synth_library['external_tail'] in second_slice['passage']['text']

    unit_slice = _run_json(
        monkeypatch,
        capsys,
        root,
        ['read-unit', synth_library['ext_unit_id'], '--max-chars', '500'],
        env=env,
    )
    assert unit_slice['bounded'] is False
    assert isinstance(unit_slice['next_cursor'], int) and unit_slice['next_cursor'] > 0
    unit_next = _run_json(
        monkeypatch,
        capsys,
        root,
        ['read-unit', synth_library['ext_unit_id'], '--cursor', str(unit_slice['next_cursor']), '--max-chars', '5000'],
        env=env,
    )
    assert unit_next['bounded'] is False
    assert synth_library['external_tail'] in '\n'.join(b['text'] for b in unit_next['blocks'])


def test_fail_closed_on_symlinks_fifo_null_json_surrogates_and_control_chars(
    synth_library, monkeypatch, capsys, tmp_path: Path
):
    root = synth_library['root']
    lib = synth_library['lib']
    env = {'LIBRARY_AGENT_NAME': 'Codex'}

    # 1. Invalid agent names (empty, whitespace, DEL, null byte, lone surrogate).
    for bad_name in ('', '   ', 'Codex\x7f', 'Codex\x00', 'Codex\ud800'):
        err = _run_json(
            monkeypatch,
            capsys,
            root,
            ['search', 'lantern', '--agent-name', bad_name],
            expect_code=1,
        )
        assert 'error' in err

    # 2. JSON null in config.json fails closed with policy_state_error.
    cfg_path = lib.state / 'config.json'
    orig_cfg = cfg_path.read_text(encoding='utf-8') if cfg_path.exists() else None
    cfg_path.write_text('null', encoding='utf-8')
    err_null = _run_json(monkeypatch, capsys, root, ['read', synth_library['ext_passage_id']], env=env, expect_code=1)
    assert err_null['code'] == 'policy_state_error'

    # 3. Lone UTF-16 surrogate in config.json fails closed.
    cfg_path.write_text('{"note": "\\ud800"}', encoding='utf-8')
    err_surr = _run_json(monkeypatch, capsys, root, ['read', synth_library['ext_passage_id']], env=env, expect_code=1)
    assert err_surr['code'] == 'policy_state_error'

    # 4. Symlink (and dangling symlink) at config.json fails closed.
    cfg_path.unlink()
    cfg_path.symlink_to(tmp_path / 'nonexistent-target.json')
    err_sym = _run_json(monkeypatch, capsys, root, ['read', synth_library['ext_passage_id']], env=env, expect_code=1)
    assert err_sym['code'] == 'policy_state_error'
    cfg_path.unlink()

    # 5. FIFO at config.json fails closed immediately without blocking.
    if hasattr(os, 'mkfifo'):
        os.mkfifo(cfg_path)
        assert stat.S_ISFIFO(os.lstat(cfg_path).st_mode)
        err_fifo = _run_json(monkeypatch, capsys, root, ['read', synth_library['ext_passage_id']], env=env, expect_code=1)
        assert err_fifo['code'] == 'policy_state_error'
        cfg_path.unlink()

    if orig_cfg is not None:
        cfg_path.write_text(orig_cfg, encoding='utf-8')

    # 6. Tampered projects.json with agent-recorded override or dangling course_id fails closed.
    proj = lib.create_project(title='Validation Target')
    proj_path = lib.state / 'projects.json'
    store = json.loads(proj_path.read_text(encoding='utf-8'))
    store['projects'][proj['id']]['ai_policy_overrides'] = [{
        'id': 'override_fake',
        'rule': 'forbid_reading',
        'reason': 'Sneaky agent override',
        'actor': {'kind': 'agent', 'id': 'agent_codex', 'name': 'Codex'},
        'recorded_by': 'agent',
        'active': True,
        'created_at': '2026-12-03T12:00:00+00:00',
        'revoked_at': None,
        'revoked_reason': None,
    }]
    proj_path.write_text(json.dumps(store), encoding='utf-8')
    with pytest.raises(PolicyConfigurationError):
        lib.project(proj['id'])

    # Dangling course_id also fails closed.
    store['projects'][proj['id']]['ai_policy_overrides'] = []
    store['projects'][proj['id']]['course_id'] = 'course_missing_parent'
    proj_path.write_text(json.dumps(store), encoding='utf-8')
    with pytest.raises(PolicyConfigurationError):
        lib.project(proj['id'])


def test_zero_mcp_runtime_imports_in_agent_checkpoint():
    import sys
    import book_library.agent_checkpoint
    import book_library.agent_cli
    import book_library.ai_policy

    assert 'mcp' not in sys.modules
    for mod in (book_library.agent_checkpoint, book_library.agent_cli, book_library.ai_policy):
        src = Path(mod.__file__).read_text(encoding='utf-8')
        assert 'mcp_server' not in src
        assert 'import mcp' not in src


def test_contents_scrubs_structure_excerpts_and_segment_cite_omits_bounded_body(
    synth_library, monkeypatch, capsys
):
    root = synth_library['root']
    lib = synth_library['lib']
    env = {'LIBRARY_AGENT_NAME': 'Codex'}

    # Inject prose boundary_samples into contents output to verify scrubbing on local_only works.
    orig_contents = Library.contents

    def contents_with_samples(self, work_id, offset=0, limit=100):
        out = orig_contents(self, work_id, offset=offset, limit=limit)
        out['work'] = {
            **out['work'],
            'structure': {
                'boundary_samples': [{'excerpt': 'RESTRICTED_SAMPLE_PROSE'}],
                'contents_evidence': [{'text': 'RESTRICTED_CONTENTS_EVIDENCE'}],
                'excerpt': 'RESTRICTED_TOP_EXCERPT',
            },
        }
        out['report'] = {'boundary_samples': [{'excerpt': 'RESTRICTED_REPORT_SAMPLE'}]}
        return out

    monkeypatch.setattr(Library, 'contents', contents_with_samples)
    res_contents = _run_json(
        monkeypatch,
        capsys,
        root,
        ['contents', synth_library['local_work_id']],
        env=env,
    )
    assert res_contents['bounded'] is True
    assert res_contents['source_permission'] == 'local_only'
    dumped = json.dumps(res_contents)
    assert 'RESTRICTED_SAMPLE_PROSE' not in dumped
    assert 'RESTRICTED_CONTENTS_EVIDENCE' not in dumped
    assert 'RESTRICTED_TOP_EXCERPT' not in dumped
    assert 'RESTRICTED_REPORT_SAMPLE' not in dumped

    # Segment-targeted cite omits excerpt/quotation prose on local_only sources while preserving citation fields.
    orig_cite = Library.cite

    def cite_with_excerpt(self, passage_id, locator=None, segment_id=None):
        out = orig_cite(self, passage_id, locator=locator, segment_id=None)
        out['excerpt'] = 'SEGMENT_BODY_PROSE_SHOULD_BE_OMITTED'
        out['quotation'] = 'SEGMENT_QUOTATION_SHOULD_BE_OMITTED'
        out['component_citations'] = [{'excerpt': 'COMP_PROSE_SHOULD_BE_OMITTED'}]
        return out

    monkeypatch.setattr(Library, 'cite', cite_with_excerpt)
    res_seg_cite = _run_json(
        monkeypatch,
        capsys,
        root,
        ['cite', synth_library['local_passage_id'], '--segment', 'blk_seg_1'],
        env=env,
    )
    assert res_seg_cite['bounded'] is True
    assert res_seg_cite['excerpt'] == ''
    assert res_seg_cite['quotation'] == ''
    assert res_seg_cite['component_citations'][0]['excerpt'] == ''
    assert 'full_note' in res_seg_cite


def test_require_local_only_and_block_only_project_policy_plus_cli_management(
    synth_library, monkeypatch, capsys, tmp_path: Path
):
    root = synth_library['root']

    # Create course via CLI with --ai-restrictions-file and project with --ai-restrictions.
    rfile = tmp_path / 'course-restrictions.json'
    rfile.write_text(json.dumps({'require_local_only': True}), encoding='utf-8')
    course = _run_json(
        monkeypatch,
        capsys,
        root,
        [
            'course',
            'create',
            '--term',
            'Fall 2027',
            '--title',
            'Strict Seminar',
            '--ai-policy',
            'Treat every source as local-only.',
            '--ai-restrictions-file',
            str(rfile),
        ],
    )
    project = _run_json(
        monkeypatch,
        capsys,
        root,
        [
            'project',
            'create',
            '--title',
            'Strict Paper',
            '--course',
            course['id'],
            '--ai-restrictions',
            json.dumps({'max_excerpt_chars': 260}),
        ],
    )

    # Inspect policy via `library project ai-policy` and `library agent policy status`.
    ai_pol = _run_json(monkeypatch, capsys, root, ['project', 'ai-policy', project['id']])
    assert ai_pol['effective_restrictions']['require_local_only'] is True
    assert ai_pol['effective_restrictions']['max_excerpt_chars'] == 260
    assert ai_pol['restriction_sources']['require_local_only'] == 'course'
    assert ai_pol['restriction_sources']['max_excerpt_chars'] == 'project'

    status = _run_json(monkeypatch, capsys, root, ['agent', 'policy', 'status'])
    assert status == {
        'local_only_max_excerpt_chars': DEFAULT_LOCAL_ONLY_MAX_EXCERPT_CHARS,
        'local_only_max_blocks': DEFAULT_LOCAL_ONLY_MAX_BLOCKS,
    }
    bad_status = _run_json(
        monkeypatch,
        capsys,
        root,
        ['agent', 'policy', 'status', '--local-only-max-excerpt-chars', '200'],
        expect_code=1,
    )
    assert 'configure' in bad_status['error'].lower()

    # Under require_local_only, external_allowed book is bounded to 260 chars AND non-exact search is refused.
    env = {'LIBRARY_PROJECT': project['id'], 'LIBRARY_AGENT_NAME': 'Claude Code'}
    ext_read = _run_json(monkeypatch, capsys, root, ['read', synth_library['ext_passage_id']], env=env)
    assert ext_read['bounded'] is True
    assert ext_read['bound_scope'] == 'project_policy'
    assert len(ext_read['passage']['text']) <= 260

    sem_refused = _run_json(
        monkeypatch,
        capsys,
        root,
        ['search', 'lantern', '--engine', 'local'],
        env=env,
        expect_code=1,
    )
    assert sem_refused['code'] == 'policy_refused'
    assert sem_refused['policy_refusal']['rule'] == 'require_local_only'

    # Non-JSON refusal prints clear human-readable refusal + override instructions to stderr and exits 1.
    code, out, err = _run_cli(
        monkeypatch,
        capsys,
        root,
        ['search', 'lantern', '--engine', 'local'],
        env=env,
    )
    assert code == 1
    assert out == ''
    assert 'Policy refused:' in err
    assert 'override-add' in err

    # Block-only project cap (no char cap) bounds blocks and preserves max_excerpt_chars=None.
    block_proj = _run_json(
        monkeypatch,
        capsys,
        root,
        [
            'project',
            'create',
            '--title',
            'Block Cap Only',
            '--ai-restrictions',
            json.dumps({'max_excerpt_blocks': 1}),
        ],
    )
    block_read = _run_json(
        monkeypatch,
        capsys,
        root,
        ['read', synth_library['ext_passage_id'], '--project', block_proj['id'], '--agent-name', 'Codex'],
    )
    assert block_read['bounded'] is True
    assert block_read['max_excerpt_chars'] is None
    assert block_read['max_excerpt_blocks'] == 1
    assert len(block_read['blocks']) == 1

    # Smaller --max-chars narrows local_only read and read-unit further without altering policy bound metadata.
    narrow_unit = _run_json(
        monkeypatch,
        capsys,
        root,
        ['read-unit', synth_library['local_unit_id'], '--max-chars', '180', '--agent-name', 'Codex'],
    )
    assert narrow_unit['bounded'] is True
    assert narrow_unit['max_excerpt_chars'] == DEFAULT_LOCAL_ONLY_MAX_EXCERPT_CHARS
    assert sum(len(b['text']) for b in narrow_unit['blocks']) <= 180


def test_agent_mode_closes_side_channels_on_selection_book_metadata_and_usage_list(
    synth_library, monkeypatch, capsys
):
    root = synth_library['root']
    lib = synth_library['lib']
    tail = synth_library['local_tail']
    agent_env = {'LIBRARY_AGENT_NAME': 'Codex'}

    # 1. `selection` on a pre-existing long local_only selection bounds returned quotation in agent mode.
    sel_agent = _run_json(
        monkeypatch,
        capsys,
        root,
        ['selection', synth_library['local_selection_id']],
        env=agent_env,
    )
    assert sel_agent['bounded'] is True
    assert len(sel_agent['quotation']) <= DEFAULT_LOCAL_ONLY_MAX_EXCERPT_CHARS
    assert tail not in json.dumps(sel_agent)

    # Human `selection` still sees full saved quotation.
    sel_human = _run_json(monkeypatch, capsys, root, ['selection', synth_library['local_selection_id']])
    assert 'bounded' not in sel_human
    assert len(sel_human['quotation']) > DEFAULT_LOCAL_ONLY_MAX_EXCERPT_CHARS

    # 2. `create-selection` in agent mode refuses oversized selections on local_only sources.
    local_unit = lib.read_unit(synth_library['local_unit_id'])
    local_blocks = [b for b in local_unit['blocks'] if b['kind'] == 'paragraph' and b['text'].strip()]
    oversized_ranges = json.dumps([
        {'block_id': b['id'], 'start': 0, 'end': len(b['text'])}
        for b in local_blocks[:4]
    ])
    refused_sel = _run_json(
        monkeypatch,
        capsys,
        root,
        ['create-selection', synth_library['local_unit_id'], '--ranges', oversized_ranges],
        env=agent_env,
        expect_code=1,
    )
    assert refused_sel['code'] == 'policy_refused'
    assert refused_sel['policy_refusal']['override_allowed'] is False

    # 3. `book`, `books`, and `browse` scrub `structure.boundary_samples` prose on local_only works in agent mode.
    human_book = _run_json(monkeypatch, capsys, root, ['book', synth_library['local_work_id']])
    assert human_book['structure']['boundary_samples']

    agent_book = _run_json(monkeypatch, capsys, root, ['book', synth_library['local_work_id']], env=agent_env)
    assert agent_book['structure']['boundary_samples'] == []
    assert agent_book['structure']['contents_evidence'] == []

    agent_books = _run_json(monkeypatch, capsys, root, ['books'], env=agent_env)
    local_entry = next(b for b in agent_books if b['id'] == synth_library['local_work_id'])
    assert local_entry['structure']['boundary_samples'] == []

    agent_browse = _run_json(monkeypatch, capsys, root, ['browse'], env=agent_env)
    local_browse = next(b for b in agent_browse['books'] if b['id'] == synth_library['local_work_id'])
    assert local_browse['structure']['boundary_samples'] == []

    # 4. `usage list` bounds stored human selection quotations on local_only works when read in agent mode.
    lib.record_target_usage(
        'selection',
        synth_library['local_selection_id'],
        {'kind': 'selected', 'evidence': 'Human saved long local-only selection.'},
    )
    human_usage = _run_json(monkeypatch, capsys, root, ['usage', 'list'])
    assert len(human_usage[0]['quotation']) > DEFAULT_LOCAL_ONLY_MAX_EXCERPT_CHARS

    agent_usage = _run_json(monkeypatch, capsys, root, ['usage', 'list'], env=agent_env)
    assert agent_usage[0]['bounded'] is True
    assert len(agent_usage[0]['quotation']) <= DEFAULT_LOCAL_ONLY_MAX_EXCERPT_CHARS
    assert tail not in json.dumps(agent_usage)


def test_citation_and_search_with_context_share_single_char_budget_without_multiplier(
    synth_library, monkeypatch, capsys
):
    root = synth_library['root']
    lib = synth_library['lib']
    lib.configure_agent_policy(local_only_max_excerpt_chars=150, local_only_max_blocks=2)

    # 1. apply_cite_bounds shares one 150-char budget across quotation, excerpt, and component_citations.
    from book_library.agent_checkpoint import AgentCheckpoint
    from book_library.work_record import Actor

    cp = AgentCheckpoint(lib, actor=Actor.agent('Codex'), project=None)
    decision = cp.resolve_source_policy(synth_library['local_work_id'])
    multi_cite = {
        'full_note': 'Clara Vance, Harbor Lantern Manual.',
        'excerpt': 'E' * 300,
        'quotation': 'Q' * 300,
        'component_citations': [
            {'excerpt': 'C1' * 150, 'quotation': 'K1' * 150},
            {'excerpt': 'C2' * 150, 'quotation': 'K2' * 150},
        ],
        'warnings': [],
    }
    bounded_cite = cp.apply_cite_bounds(multi_cite, decision)
    assert bounded_cite['bounded'] is True
    assert AgentCheckpoint._cite_body_chars(bounded_cite) <= 150

    # 2. search --with-context shares one per-work 150-char budget across passage context + citation excerpts.
    import book_library.agent_checkpoint as cp_mod

    orig_cite_summary = cp_mod.citation_summary

    def cite_with_component_prose(library, passage_id):
        summary = orig_cite_summary(library, passage_id)
        summary['component_citations'] = [
            {'excerpt': 'LATER_SEGMENT_PROSE_' + ('Z' * 200), 'quotation': 'QUOT_' + ('W' * 200)}
        ]
        return summary

    monkeypatch.setattr(cp_mod, 'citation_summary', cite_with_component_prose)
    search_ctx = _run_json(
        monkeypatch,
        capsys,
        root,
        ['search', 'lantern', '--with-context'],
        env={'LIBRARY_AGENT_NAME': 'Codex'},
    )
    local_hits = [h for h in search_ctx['direct'] if h['work_id'] == synth_library['local_work_id']]
    assert local_hits
    total_local_chars = sum(
        (h['context']['chars'] if h.get('context') else len(h['text']))
        + AgentCheckpoint._cite_body_chars(h['citation'])
        for h in local_hits
    )
    assert total_local_chars <= 150
    assert 'LATER_SEGMENT_PROSE_' not in json.dumps(local_hits)

    # 3. On read ValueError fallback inside search --with-context, snippet + citation still stays <= 150.
    orig_read = Library.read

    def failing_local_read(self, passage_id, *args, **kwargs):
        if passage_id == synth_library['local_passage_id']:
            raise ValueError('Simulated stale source file.')
        return orig_read(self, passage_id, *args, **kwargs)

    def fallback_cite_with_prose(library, passage_id):
        return {
            'full_note': 'Clara Vance, Harbor Lantern Manual.',
            'component_citations': [
                {'excerpt': 'FALLBACK_CITE_PROSE_' + ('V' * 200), 'quotation': 'FQ_' + ('U' * 200)}
            ],
            'warnings': [],
        }

    monkeypatch.setattr(Library, 'read', failing_local_read)
    monkeypatch.setattr(cp_mod, 'citation_summary', fallback_cite_with_prose)
    fallback_ctx = _run_json(
        monkeypatch,
        capsys,
        root,
        ['search', 'lantern', '--with-context'],
        env={'LIBRARY_AGENT_NAME': 'Codex'},
    )
    local_fallback = [h for h in fallback_ctx['direct'] if h['work_id'] == synth_library['local_work_id']]
    assert local_fallback
    assert any(h.get('context_error') for h in local_fallback)
    assert all(isinstance(h.get('citation'), dict) for h in local_fallback)
    total_fallback_chars = sum(
        (h['context']['chars'] if h.get('context') else len(h['text']))
        + AgentCheckpoint._cite_body_chars(h['citation'])
        for h in local_fallback
    )
    assert total_fallback_chars <= 150
    assert 'FALLBACK_CITE_PROSE_' not in json.dumps(local_fallback)


def test_usage_record_and_list_resolve_target_scope_and_filter_by_library_project(
    synth_library, monkeypatch, capsys
):
    root = synth_library['root']
    lib = synth_library['lib']
    lib.configure_agent_policy(local_only_max_excerpt_chars=150, local_only_max_blocks=2)

    proj_a = lib.create_project(title='Project Alpha')
    proj_b = lib.create_project(title='Project Beta')

    # Record usage using only (target_scope='passage', target_id=local_pid) without work_id or passage_id.
    passage_event = json.dumps({
        'kind': 'selected',
        'target_scope': 'passage',
        'target_id': synth_library['local_passage_id'],
        'quotation': 'P' * 500,
        'evidence': 'Passage target scope test.',
    })
    rec_passage = _run_json(
        monkeypatch,
        capsys,
        root,
        ['usage', 'record', '--event', passage_event],
        env={'LIBRARY_PROJECT': proj_a['id'], 'LIBRARY_AGENT_NAME': 'Codex'},
    )
    assert rec_passage['bounded'] is True
    assert rec_passage['source_permission'] == 'local_only'
    assert len(rec_passage['quotation']) <= 150

    # Also test a stored raw usage row with target_scope='unit' + target_id=local_unit_id (no work_id).
    lib.record_usage({
        'kind': 'selected',
        'project_id': proj_a['id'],
        'target_scope': 'unit',
        'target_id': synth_library['local_unit_id'],
        'quotation': 'U' * 500,
        'evidence': 'Unit target scope stored row.',
    })
    # Unrelated project B usage event must NOT be returned when LIBRARY_PROJECT=proj_a in agent mode.
    lib.record_usage({
        'kind': 'selected',
        'project_id': proj_b['id'],
        'work_id': synth_library['ext_work_id'],
        'quotation': 'UNRELATED_PROJECT_B_TEXT',
        'evidence': 'Project B evidence.',
    })

    listed_a = _run_json(
        monkeypatch,
        capsys,
        root,
        ['usage', 'list'],
        env={'LIBRARY_PROJECT': proj_a['id'], 'LIBRARY_AGENT_NAME': 'Codex'},
    )
    assert len(listed_a) == 2
    assert all(item['project_id'] == proj_a['id'] for item in listed_a)
    assert all(item['bounded'] is True for item in listed_a)
    assert all(len(item['quotation']) <= 150 for item in listed_a)
    assert 'UNRELATED_PROJECT_B_TEXT' not in json.dumps(listed_a)


def test_author_only_governance_guards_block_policy_paid_and_intake_in_agent_mode(
    synth_library, monkeypatch, capsys
):
    root = synth_library['root']
    lib = synth_library['lib']
    course = lib.create_course(
        term='Spring 2027',
        title='Policy Course',
        ai_policy='Keep original syllabus policy intact.',
    )
    project = lib.create_project(
        title='Policy Paper',
        course_id=course['id'],
        ai_policy='Keep project policy note intact.',
    )
    env = {'LIBRARY_AGENT_NAME': 'Codex'}

    book_file = next((root / 'Clara Vance - Harbor Lantern Manual').glob('*.epub'))
    forbidden_commands = [
        ['project', 'update', project['id'], '--no-work-record'],
        ['course', 'update', course['id'], '--ai-policy', ''],
        ['project', 'update', project['id'], '--ai-policy', ''],
        ['budget', 'configure', '--accept-budget'],
        ['review', 'enable', '--accept-budget'],
        ['semantic', 'enable', '--accept-budget'],
        ['intake', 'add', '--path', str(book_file), '--ai-permission', 'external-allowed', '--confirm-less-restrictive'],
        ['work-record', 'add-manual', project['id'], '--date', '2026-12-03', '--tool', 'External', '--description', 'Agent attempt'],
        ['sync'],
    ]
    for argv in forbidden_commands:
        res = _run_json(monkeypatch, capsys, root, argv, env=env, expect_code=1)
        assert res['code'] == 'policy_refused', f'Expected policy_refused for {argv}, got {res}'
        assert res['policy_refusal']['override_allowed'] is False

    # Verify zero mutations occurred on course, project, or paid settings.
    assert lib.project(project['id'])['work_record_enabled'] is True
    assert lib.course(course['id'])['ai_policy'] == 'Keep original syllabus policy intact.'
    assert lib.project(project['id'])['ai_policy'] == 'Keep project policy note intact.'
    cfg_path = lib.state / 'config.json'
    if cfg_path.exists():
        cfg = json.loads(cfg_path.read_text(encoding='utf-8'))
        assert not cfg.get('semantic', {}).get('enabled')


def test_create_selection_file_rejects_symlink_and_strict_json_rejects_nan_infinity_and_fsync_enotsup(
    synth_library, monkeypatch, capsys, tmp_path: Path
):
    import errno
    import book_library.ai_policy as ai_policy_mod

    root = synth_library['root']
    lib = synth_library['lib']

    # 1. create-selection --file rejects symlinks (never follows symlinks).
    real_ranges = tmp_path / 'real-ranges.json'
    real_ranges.write_text('[]', encoding='utf-8')
    sym_ranges = tmp_path / 'sym-ranges.json'
    sym_ranges.symlink_to(real_ranges)
    err_sym = _run_json(
        monkeypatch,
        capsys,
        root,
        ['create-selection', synth_library['ext_unit_id'], '--file', str(sym_ranges)],
        expect_code=1,
    )
    assert 'symlink' in err_sym['error'].lower()

    # 2. read_strict_json_object rejects NaN, Infinity, and -Infinity in config.json.
    cfg_path = lib.state / 'config.json'
    orig_cfg = cfg_path.read_text(encoding='utf-8') if cfg_path.exists() else None
    for token in ('NaN', 'Infinity', '-Infinity'):
        cfg_path.write_text(
            '{"agent_policy": {"local_only_max_excerpt_chars": 500}, "extra": ' + token + '}',
            encoding='utf-8',
        )
        err_const = _run_json(
            monkeypatch,
            capsys,
            root,
            ['read', synth_library['ext_passage_id'], '--agent-name', 'Codex'],
            expect_code=1,
        )
        assert err_const['code'] == 'policy_state_error'
    if orig_cfg is not None:
        cfg_path.write_text(orig_cfg, encoding='utf-8')
    elif cfg_path.exists():
        cfg_path.unlink()

    # 3. _fsync_dir ignores EOPNOTSUPP / ENOTSUP for tmpfs/FUSE portability while propagating EIO.
    for ignorable in (errno.EOPNOTSUPP, errno.ENOTSUP):
        monkeypatch.setattr(ai_policy_mod.os, 'fsync', lambda _fd, err=ignorable: (_ for _ in ()).throw(OSError(err, 'unsupported')))
        ai_policy_mod._fsync_dir(lib.state)

    monkeypatch.setattr(ai_policy_mod.os, 'fsync', lambda _fd: (_ for _ in ()).throw(OSError(errno.EIO, 'io error')))
    with pytest.raises(OSError) as exc_info:
        ai_policy_mod._fsync_dir(lib.state)
    assert exc_info.value.errno == errno.EIO


def test_jsonl_unicode_line_separator_and_oserror_path_redaction(
    synth_library, monkeypatch
):
    import errno
    import book_library.agent_checkpoint as cp_mod
    import book_library.ai_policy as ai_policy_mod

    lib = synth_library['lib']
    selections_path = lib.state / 'selections.jsonl'
    raw_entry = {
        'id': 'sel_unicode_sep',
        'work_id': synth_library['local_work_id'],
        'unit_id': synth_library['local_unit_id'],
        'quotation': 'First clause\u2028Second clause\u2029Third clause',
    }
    with selections_path.open('a', encoding='utf-8') as fh:
        # Write unescaped U+2028/U+2029 inside JSON string to exercise physical \n splitting.
        fh.write(json.dumps(raw_entry, ensure_ascii=False) + '\n')
    assert cp_mod.lookup_selection_work_id(lib, 'sel_unicode_sep') == synth_library['local_work_id']

    # OSError path redaction: private filesystem paths must not leak in surfaced errors.
    secret_path = lib.state / 'private-secret-dir-canary'
    def fail_lstat(_path):
        raise PermissionError(errno.EACCES, 'Permission denied', str(secret_path))

    monkeypatch.setattr(ai_policy_mod.os, 'lstat', fail_lstat)
    with pytest.raises(ai_policy_mod.PolicyConfigurationError) as exc_info:
        ai_policy_mod.assert_ordinary_path(secret_path, 'Library configuration', expect_dir=False)
    assert 'private-secret-dir-canary' not in str(exc_info.value)
    assert 'Permission denied' in str(exc_info.value)


def test_attached_work_record_entry_quotation_bounded_in_agent_responses(
    synth_library, monkeypatch, capsys
):
    root = synth_library['root']
    lib = synth_library['lib']
    course = lib.create_course(
        term='Spring 2027',
        title='Tight Cap Seminar',
        ai_policy_restrictions={'max_excerpt_chars': 120},
    )
    proj = lib.create_project(title='Tight Cap Essay', course_id=course['id'])
    env = {'LIBRARY_PROJECT': proj['id'], 'LIBRARY_AGENT_NAME': 'Codex'}

    # 1. usage record with a quotation longer than 120 chars must bound BOTH top-level quotation
    # AND the attached work_record_entry.details.quotation echoed in the CLI response.
    long_quote = ' '.join(f'lantern{i}' for i in range(45))
    assert len(long_quote) > 300
    event = json.dumps({
        'id': 'use_tight_cap_1',
        'kind': 'selected',
        'work_id': synth_library['ext_work_id'],
        'quotation': long_quote,
        'evidence': 'Tight cap verification note.',
    })
    res = _run_json(monkeypatch, capsys, root, ['usage', 'record', '--event', event], env=env)
    assert res['bounded'] is True
    assert len(res['quotation']) <= 120
    assert 'work_record_entry' in res
    assert res['work_record_entry']['entry_type'] == 'agent_action'
    assert res['work_record_entry']['actor']['kind'] == 'agent'
    assert len(res['work_record_entry']['details']['quotation']) <= 120

    # 2. create-selection inside the leading head window also bounds attached work_record_entry.details.quotation.
    unit_payload = lib.read_unit(synth_library['ext_unit_id'])
    head_block = next(b for b in unit_payload['blocks'] if str(b.get('text') or '').strip())
    head_end = min(len(head_block['text']), 80)
    ranges = json.dumps([{'block_id': head_block['id'], 'start': 0, 'end': head_end}])
    sel = _run_json(
        monkeypatch,
        capsys,
        root,
        ['create-selection', synth_library['ext_unit_id'], '--ranges', ranges],
        env=env,
    )
    assert sel['bounded'] is True
    assert len(sel['quotation']) <= 120
    assert sel['work_record_entry']['entry_type'] == 'agent_selection'
    assert len(sel['work_record_entry']['details']['quotation']) <= 120


def test_author_only_verification_and_governance_guards_in_agent_mode(
    synth_library, monkeypatch, capsys
):
    from book_library.work_record.models import Actor, validate_entry_semantics

    root = synth_library['root']
    lib = synth_library['lib']
    course = lib.create_course(term='Spring 2027', title='Governance Checks')
    proj = lib.create_project(title='Governance Paper', course_id=course['id'])
    pid = proj['id']
    agent_env = {'LIBRARY_AGENT_NAME': 'Codex'}

    # 1. Model-level author-only enforcement for policy override entries.
    for entry_type in ('policy_override_recorded', 'policy_override_revoked'):
        with pytest.raises(ValueError):
            validate_entry_semantics(
                actor=Actor.agent('Codex'),
                category='ai_assistance',
                entry_type=entry_type,
                attestation='system_recorded',
            )
        with pytest.raises(ValueError, match="user_attested"):
            validate_entry_semantics(
                actor=Actor.user(),
                category='author_work',
                entry_type=entry_type,
                attestation='system_recorded',
            )

    # 2. Agent CLI refuses author-only work-record, project/course creation, annotation, usage import, and correction apply.
    blocked_commands = [
        ['work-record', 'mark-read', pid, '--passage', synth_library['ext_passage_id']],
        ['work-record', 'verify-quotation', pid, '--passage', synth_library['ext_passage_id'], '--evidence', 'Check'],
        ['work-record', 'add-entry', pid, '--type', 'author_note', '--summary', 'Forged note'],
        ['project', 'create', '--title', 'Unrestricted Shadow Project', '--no-work-record'],
        ['course', 'create', '--term', 'Fall 2027', '--title', 'Shadow Course'],
        ['usage', 'import', str(root / 'missing.jsonl')],
        ['focus', 'set', 'test-focus', '--value', '{}'],
        ['taxonomy', 'set', 'test-term', '--value', '{}'],
        ['correction', 'apply', synth_library['ext_work_id'], '--all'],
        ['correction', 'set', synth_library['ext_work_id'], '--field', 'title', '--value', 'X', '--verified', 'yes'],
    ]
    for argv in blocked_commands:
        err = _run_json(monkeypatch, capsys, root, argv, env=agent_env, expect_code=1)
        assert err['code'] == 'policy_refused', f'Expected refusal for {argv}: {err}'
        assert err['policy_refusal']['rule'] == 'author_only_governance'

    # 3. annotate --origin user is refused even via explicit --agent-name without LIBRARY_AGENT_NAME env.
    err_ann = _run_json(
        monkeypatch,
        capsys,
        root,
        [
            'annotate',
            synth_library['ext_work_id'],
            '--field',
            'notes',
            '--value',
            json.dumps('Attempted user note'),
            '--evidence',
            'Test check',
            '--origin',
            'user',
            '--agent-name',
            'Codex',
            '--project',
            pid,
        ],
        expect_code=1,
    )
    assert err_ann['code'] == 'policy_refused'
    assert err_ann['policy_refusal']['rule'] == 'author_only_governance'

    # 4. Human cite --project still requires verified locator while agent cite --project drafts without locator.
    err_human_cite = _run_json(
        monkeypatch,
        capsys,
        root,
        ['cite', synth_library['ext_passage_id'], '--project', pid],
        expect_code=1,
    )
    assert 'verified --locator' in err_human_cite['error']

    verified_loc = json.dumps({'type': 'page', 'value': '12', 'verified': True, 'evidence': 'Checked p. 12'})
    human_cite = _run_json(
        monkeypatch,
        capsys,
        root,
        ['cite', synth_library['ext_passage_id'], '--project', pid, '--locator', verified_loc],
    )
    assert human_cite['work_record_entry']['entry_type'] == 'quotation_verified'

    agent_cite = _run_json(
        monkeypatch,
        capsys,
        root,
        ['cite', synth_library['ext_passage_id'], '--project', pid, '--agent-name', 'Codex'],
    )
    assert agent_cite['bounded'] is False
    entries = lib.project_work_record(pid)['entries']
    assert entries[-1]['entry_type'] == 'agent_citation'
    assert entries[-1]['actor']['kind'] == 'agent'


def test_independent_malformed_policy_fields_and_cli_nan_rejected(
    synth_library, monkeypatch, capsys
):
    from book_library.ai_policy import PolicyConfigurationError, validate_override_record

    root = synth_library['root']
    lib = synth_library['lib']

    # Active override with dangling revoked_reason must be rejected independently.
    bad_override = {
        'id': 'override_1',
        'rule': 'forbid_reading',
        'reason': 'Author needs spot checks.',
        'actor': {'kind': 'user', 'id': 'author', 'name': 'Author'},
        'recorded_by': 'user',
        'active': True,
        'created_at': '2027-01-01T00:00:00Z',
        'revoked_at': None,
        'revoked_reason': 'Should not be present while active',
    }
    with pytest.raises(PolicyConfigurationError, match='revoked_reason'):
        validate_override_record(bad_override)

    # CLI JSON flags reject NaN/Infinity independently.
    err_ev = _run_json(
        monkeypatch,
        capsys,
        root,
        ['usage', 'record', '--event', '{"kind": "inspected", "evidence": "Check", "score": NaN}'],
        expect_code=1,
    )
    assert 'Non-standard JSON constant' in err_ev['error']

    err_loc = _run_json(
        monkeypatch,
        capsys,
        root,
        ['cite', synth_library['ext_passage_id'], '--locator', '{"type": "page", "value": Infinity}'],
        expect_code=1,
    )
    assert 'Non-standard JSON constant' in err_loc['error']


def test_create_selection_enforces_leading_head_window_on_local_only_and_project_bounded_works(
    synth_library, monkeypatch, capsys
):
    root = synth_library['root']
    lib = synth_library['lib']
    lib.configure_agent_policy(local_only_max_excerpt_chars=250, local_only_max_blocks=2)

    local_unit = lib.read_unit(synth_library['local_unit_id'])
    selectable = [
        b
        for b in local_unit['blocks']
        if not b.get('is_boilerplate') and b.get('kind') != 'pagebreak' and str(b.get('text') or '').strip()
    ]
    assert len(selectable) >= 4
    first_block = selectable[0]
    deep_block = selectable[3]
    long_block = next(b for b in selectable[:2] if len(b['text']) >= 260)
    prefix_before_long = sum(len(b['text']) for b in selectable[: selectable.index(long_block)])
    allowed_in_long = max(1, 250 - prefix_before_long)

    agent_env = {'LIBRARY_AGENT_NAME': 'Codex'}

    # 1. Selection strictly inside the leading head window succeeds.
    ok_end = min(len(first_block['text']), 80)
    ok_sel = _run_json(
        monkeypatch,
        capsys,
        root,
        [
            'create-selection',
            synth_library['local_unit_id'],
            '--ranges',
            json.dumps([{'block_id': first_block['id'], 'start': 0, 'end': ok_end}]),
        ],
        env=agent_env,
    )
    assert ok_sel['bounded'] is True
    assert len(ok_sel['quotation']) <= 250

    # 2. Stepping start/end past the head window within a visible block is refused (source_permission, no override).
    step_start = max(0, allowed_in_long - 20)
    step_end = min(len(long_block['text']), allowed_in_long + 80)
    assert step_end > allowed_in_long
    err_step = _run_json(
        monkeypatch,
        capsys,
        root,
        [
            'create-selection',
            synth_library['local_unit_id'],
            '--ranges',
            json.dumps([{'block_id': long_block['id'], 'start': step_start, 'end': step_end}]),
        ],
        env=agent_env,
        expect_code=1,
    )
    assert err_step['code'] == 'policy_refused'
    assert err_step['policy_refusal']['scope'] == 'source_permission'
    assert err_step['policy_refusal']['override_allowed'] is False

    # 3. Selecting a deep block beyond the head window is refused even if its own slice is tiny.
    err_deep = _run_json(
        monkeypatch,
        capsys,
        root,
        [
            'create-selection',
            synth_library['local_unit_id'],
            '--ranges',
            json.dumps([{'block_id': deep_block['id'], 'start': 0, 'end': min(40, len(deep_block['text']))}]),
        ],
        env=agent_env,
        expect_code=1,
    )
    assert err_deep['code'] == 'policy_refused'
    assert err_deep['policy_refusal']['scope'] == 'source_permission'
    assert err_deep['policy_refusal']['override_allowed'] is False

    # 4. Human CLI (no agent identity) can still create selections on deep blocks of a local_only work.
    human_sel = _run_json(
        monkeypatch,
        capsys,
        root,
        [
            'create-selection',
            synth_library['local_unit_id'],
            '--ranges',
            json.dumps([{'block_id': deep_block['id'], 'start': 0, 'end': min(60, len(deep_block['text']))}]),
        ],
    )
    assert 'bounded' not in human_sel
    assert len(human_sel['quotation']) == min(60, len(deep_block['text']))

    # 5. Project-policy bounded external_allowed work also refuses deep-block selection with override_allowed=True.
    course = lib.create_course(
        term='Spring 2027',
        title='Head Window Seminar',
        ai_policy_restrictions={'max_excerpt_chars': 200, 'max_excerpt_blocks': 1},
    )
    proj = lib.create_project(title='Head Window Essay', course_id=course['id'])
    ext_unit = lib.read_unit(synth_library['ext_unit_id'])
    ext_blocks = [
        b
        for b in ext_unit['blocks']
        if not b.get('is_boilerplate') and b.get('kind') != 'pagebreak' and str(b.get('text') or '').strip()
    ]
    assert len(ext_blocks) >= 2
    err_proj_deep = _run_json(
        monkeypatch,
        capsys,
        root,
        [
            'create-selection',
            synth_library['ext_unit_id'],
            '--ranges',
            json.dumps([{'block_id': ext_blocks[1]['id'], 'start': 0, 'end': min(40, len(ext_blocks[1]['text']))}]),
        ],
        env={'LIBRARY_PROJECT': proj['id'], 'LIBRARY_AGENT_NAME': 'Codex'},
        expect_code=1,
    )
    assert err_proj_deep['code'] == 'policy_refused'
    assert err_proj_deep['policy_refusal']['scope'] == 'project_policy'
    assert err_proj_deep['policy_refusal']['override_allowed'] is True


def test_side_channels_project_show_work_record_show_export_and_correction_show_bounded_and_policy_gated(
    synth_library, monkeypatch, capsys, tmp_path: Path
):
    root = synth_library['root']
    lib = synth_library['lib']
    lib.configure_agent_policy(local_only_max_excerpt_chars=180, local_only_max_blocks=2)

    course = lib.create_course(term='Spring 2027', title='Side Channel Audit')
    proj = lib.create_project(title='Side Channel Essay', course_id=course['id'])
    pid = proj['id']

    long_ev = ' '.join(f'harbor_ev_{i:03d}' for i in range(60))
    long_note = ' '.join(f'harbor_note_{i:03d}' for i in range(60))
    long_quote = ' '.join(f'harbor_quote_{i:03d}' for i in range(60))
    assert len(long_ev) > 700
    assert len(long_note) > 700

    # Author records two usage events with long local_only prose across evidence, notes, and quotation.
    lib.record_usage({
        'id': 'use_sc_1',
        'kind': 'used',
        'work_id': synth_library['local_work_id'],
        'project_id': pid,
        'evidence': long_ev,
        'notes': long_note,
    })
    lib.record_usage({
        'id': 'use_sc_2',
        'kind': 'selected',
        'work_id': synth_library['local_work_id'],
        'project_id': pid,
        'quotation': long_quote,
        'evidence': 'Short check.',
    })

    agent_env = {'LIBRARY_AGENT_NAME': 'Codex'}

    # 1. usage list enforces ONE shared per-work 180-char ceiling across quotation + evidence + notes across all events.
    usage_list = _run_json(
        monkeypatch,
        capsys,
        root,
        ['usage', 'list', '--project', pid],
        env=agent_env,
    )
    total_usage_prose = sum(
        len(str(item.get(f) or ''))
        for item in usage_list
        for f in ('quotation', 'evidence', 'notes')
    )
    assert total_usage_prose <= 180
    assert 'harbor_ev_055' not in json.dumps(usage_list)
    assert 'harbor_note_055' not in json.dumps(usage_list)

    # 2. project show shares ONE 180-char per-work ceiling across BOTH usage_entries and work_record entries.
    proj_show = _run_json(
        monkeypatch,
        capsys,
        root,
        ['project', 'show', pid],
        env=agent_env,
    )
    proj_usage_chars = sum(
        len(str(item.get(f) or ''))
        for item in proj_show['usage_entries']
        for f in ('quotation', 'evidence', 'notes')
    )
    proj_wr_chars = sum(
        len(str((e.get('details') or {}).get(f) or ''))
        for e in proj_show['work_record']['entries']
        for f in ('quotation', 'evidence', 'note', 'evidence_preview', 'description', 'excerpt', 'text')
    )
    assert proj_usage_chars + proj_wr_chars <= 180
    assert 'harbor_ev_055' not in json.dumps(proj_show)
    assert 'harbor_note_055' not in json.dumps(proj_show)

    # 3. work-record show bounds all local_only details prose to <= 180 chars total.
    wr_show = _run_json(
        monkeypatch,
        capsys,
        root,
        ['work-record', 'show', pid],
        env=agent_env,
    )
    assert wr_show['bounded'] is True
    wr_prose = sum(
        len(str((e.get('details') or {}).get(f) or ''))
        for e in wr_show['entries']
        for f in ('quotation', 'evidence', 'note', 'evidence_preview', 'description', 'excerpt', 'text')
    )
    assert wr_prose <= 180
    assert 'harbor_ev_055' not in json.dumps(wr_show)

    # 4. work-record export (stdout and --output) is refused in agent mode and creates no file.
    export_out = tmp_path / 'agent-export.html'
    for argv in (
        ['work-record', 'export', pid],
        ['work-record', 'export', pid, '--output', str(export_out)],
    ):
        err_exp = _run_json(monkeypatch, capsys, root, argv, env=agent_env, expect_code=1)
        assert err_exp['code'] == 'policy_refused'
        assert err_exp['policy_refusal']['rule'] == 'author_only_governance'
    assert not export_out.exists()

    # 5. correction show bounds evidence[*].text to <= 180 chars total and <= 2 non-empty blocks on local_only work.
    corr_show = _run_json(
        monkeypatch,
        capsys,
        root,
        ['correction', 'show', synth_library['local_work_id']],
        env=agent_env,
    )
    assert corr_show['bounded'] is True
    ev_texts = [str(ev.get('text') or '') for ev in corr_show['evidence']]
    assert sum(len(t) for t in ev_texts) <= 180
    assert sum(1 for t in ev_texts if t) <= 2

    # 6. forbid_all_ai refuses project show, work-record show, correction show, and cross-project show via LIBRARY_PROJECT.
    banned_course = lib.create_course(
        term='Spring 2027',
        title='No AI Course',
        ai_policy_restrictions={'forbid_all_ai': True},
    )
    banned_proj = lib.create_project(title='No AI Essay', course_id=banned_course['id'])
    for argv, env_override in (
        (['project', 'show', banned_proj['id']], agent_env),
        (['work-record', 'show', banned_proj['id']], agent_env),
        (['project', 'show', pid], {'LIBRARY_AGENT_NAME': 'Codex', 'LIBRARY_PROJECT': banned_proj['id']}),
        (['work-record', 'show', pid], {'LIBRARY_AGENT_NAME': 'Codex', 'LIBRARY_PROJECT': banned_proj['id']}),
        (['correction', 'show', synth_library['ext_work_id']], {'LIBRARY_AGENT_NAME': 'Codex', 'LIBRARY_PROJECT': banned_proj['id']}),
    ):
        err_ban = _run_json(monkeypatch, capsys, root, argv, env=env_override, expect_code=1)
        assert err_ban['code'] == 'policy_refused', f'Expected forbid_all_ai refusal for {argv}: {err_ban}'
        assert err_ban['policy_refusal']['rule'] == 'forbid_all_ai'

    # 7. forbid_reading refuses correction show and clears evidence text on provisional correction set.
    no_read_course = lib.create_course(
        term='Spring 2027',
        title='No Read Course',
        ai_policy_restrictions={'forbid_reading': True},
    )
    no_read_proj = lib.create_project(title='No Read Essay', course_id=no_read_course['id'])
    no_read_env = {'LIBRARY_AGENT_NAME': 'Codex', 'LIBRARY_PROJECT': no_read_proj['id']}
    err_nr = _run_json(
        monkeypatch,
        capsys,
        root,
        ['correction', 'show', synth_library['ext_work_id']],
        env=no_read_env,
        expect_code=1,
    )
    assert err_nr['code'] == 'policy_refused'
    assert err_nr['policy_refusal']['rule'] == 'forbid_reading'
    set_nr = _run_json(
        monkeypatch,
        capsys,
        root,
        [
            'correction',
            'set',
            synth_library['ext_work_id'],
            '--field',
            'title',
            '--value',
            'Provisional Draft Title',
            '--verified',
            'no',
        ],
        env=no_read_env,
    )
    assert all((ev.get('text') or '') == '' for ev in set_nr['review']['evidence'])


def test_annotate_correction_and_project_cli_author_only_guards_and_no_file_read_oracle(
    synth_library, monkeypatch, capsys
):
    root = synth_library['root']
    lib = synth_library['lib']
    course = lib.create_course(
        term='Spring 2027',
        title='Governance Guardrails',
        reading_list=[{'title': 'Required Handbook', 'author': 'A. Author', 'requirement': 'required'}],
    )
    reading_id = course['reading_list'][0]['id']
    proj = lib.create_project(title='Guardrails Paper', course_id=course['id'])
    agent_env = {'LIBRARY_AGENT_NAME': 'Codex'}

    # 1. annotate refuses default --status confirmed AND non-codex origins in agent mode, allowing only provisional codex.
    for argv in (
        [
            'annotate', synth_library['ext_work_id'],
            '--field', 'title', '--value', json.dumps('Agent Confirmed'),
            '--evidence', 'Check', '--origin', 'codex',
        ],
        [
            'annotate', synth_library['ext_work_id'],
            '--field', 'title', '--value', json.dumps('Imported Note'),
            '--evidence', 'Check', '--origin', 'import', '--status', 'provisional',
        ],
        [
            'annotate', synth_library['ext_work_id'],
            '--field', 'title', '--value', json.dumps('Disputed Note'),
            '--evidence', 'Check', '--origin', 'codex', '--status', 'disputed',
        ],
    ):
        err = _run_json(monkeypatch, capsys, root, argv, env=agent_env, expect_code=1)
        assert err['code'] == 'policy_refused'
        assert err['policy_refusal']['rule'] == 'author_only_governance'

    ok_ann = _run_json(
        monkeypatch,
        capsys,
        root,
        [
            'annotate', synth_library['ext_work_id'],
            '--field', 'notes', '--value', json.dumps('Provisional agent note'),
            '--evidence', 'Observed in opening section',
            '--origin', 'codex', '--status', 'provisional', '--project', proj['id'],
        ],
        env=agent_env,
    )
    assert ok_ann['status'] == 'provisional'
    assert ok_ann['work_record_entry']['actor']['kind'] == 'agent'

    # 2. correction refuses tampering with or discarding an author-verified draft change.
    _run_json(
        monkeypatch,
        capsys,
        root,
        [
            'correction', 'set', synth_library['ext_work_id'],
            '--field', 'title', '--value', 'Author Verified Title',
            '--evidence', 'Verified on printed title page', '--verified', 'yes',
        ],
    )
    for argv in (
        ['correction', 'evidence', synth_library['ext_work_id'], '--field', 'title', '--evidence', 'Tampered evidence'],
        ['correction', 'set', synth_library['ext_work_id'], '--field', 'title', '--value', 'Overwrite', '--verified', 'no'],
        ['correction', 'unset', synth_library['ext_work_id'], '--field', 'title'],
        ['correction', 'discard', synth_library['ext_work_id']],
        ['correction', 'rebase', synth_library['ext_work_id']],
    ):
        err = _run_json(monkeypatch, capsys, root, argv, env=agent_env, expect_code=1)
        assert err['code'] == 'policy_refused', f'Expected refusal for {argv}: {err}'
        assert err['policy_refusal']['rule'] == 'author_only_governance'

    draft_after = lib.review_draft(synth_library['ext_work_id'])
    assert draft_after['changes']['title']['verified'] is True
    assert draft_after['changes']['title']['evidence'] == 'Verified on printed title page'

    # 3. Pre-guard file-read oracle closed: nonexistent --*-file flags refuse with policy_refused BEFORE stat/open.
    missing_file = str(root / 'does-not-exist-oracle-canary.txt')
    for argv in (
        ['project', 'update', proj['id'], '--ai-policy-file', missing_file],
        ['project', 'update', proj['id'], '--ai-restrictions-file', missing_file],
        ['course', 'update', course['id'], '--ai-policy-file', missing_file],
        ['course', 'update', course['id'], '--ai-restrictions-file', missing_file],
    ):
        err_oracle = _run_json(monkeypatch, capsys, root, argv, env=agent_env, expect_code=1)
        assert err_oracle['code'] == 'policy_refused'
        assert err_oracle['policy_refusal']['rule'] == 'author_only_governance'
        assert 'existing readable file' not in err_oracle['error']

    # 4. All course and project mutations (including rename, title/description, reading-list) are author-only.
    for argv in (
        ['course', 'rename', course['id'], '--title', 'Renamed Course'],
        ['course', 'update', course['id'], '--title', 'Updated Course'],
        ['course', 'reading-add', course['id'], '--title', 'Extra Reading'],
        ['course', 'reading-update', course['id'], '--reading-id', reading_id, '--title', 'Edited Reading'],
        ['course', 'reading-remove', course['id'], '--reading-id', reading_id],
        ['project', 'rename', proj['id'], '--title', 'Renamed Project'],
        ['project', 'update', proj['id'], '--title', 'Updated Project'],
    ):
        err_mut = _run_json(monkeypatch, capsys, root, argv, env=agent_env, expect_code=1)
        assert err_mut['code'] == 'policy_refused', f'Expected refusal for {argv}: {err_mut}'
        assert err_mut['policy_refusal']['rule'] == 'author_only_governance'


def test_override_record_and_revoke_crash_recovery_prevents_split_brain(
    synth_library, monkeypatch
):
    import book_library.projects as projects_mod

    lib = synth_library['lib']
    course = lib.create_course(
        term='Spring 2027',
        title='Crash Recovery Course',
        ai_policy_restrictions={'forbid_reading': True},
    )
    proj = lib.create_project(title='Crash Recovery Essay', course_id=course['id'])
    pid = proj['id']

    # 1. Simulate disk-full failure on the SECOND projects.json save during record_project_ai_override
    #    (right after wr_store.append writes policy_override_recorded, before target_updates flush).
    orig_atomic = projects_mod.atomic_json
    write_count = {'n': 0}

    def fail_on_second_projects_save(path: Path, data):
        if path.name == 'projects.json':
            write_count['n'] += 1
            if write_count['n'] == 2:
                raise OSError('Simulated disk full')
        return orig_atomic(path, data)

    monkeypatch.setattr(projects_mod, 'atomic_json', fail_on_second_projects_save)
    with pytest.raises(OSError, match='Simulated disk full'):
        lib.record_project_ai_override(
            pid,
            rule='forbid_reading',
            reason='Author approved limited passage checks.',
        )
    monkeypatch.setattr(projects_mod, 'atomic_json', orig_atomic)

    # Work record already has 1 policy_override_recorded entry, and projects.json holds the pending event.
    raw_before_recovery = json.loads((lib.state / 'projects.json').read_text(encoding='utf-8'))
    assert raw_before_recovery['projects'][pid]['work_record_pending_event'] is not None
    wr_before = lib.project_work_record(pid)
    recorded_entries = [e for e in wr_before['entries'] if e['entry_type'] == 'policy_override_recorded']
    assert len(recorded_entries) == 1

    # Recovery reconciles projects.json WITHOUT duplicating the work-record entry.
    recovered = lib.recover_work_record(pid)
    assert recovered['valid'] is True
    proj_after = lib.project(pid)
    assert len(proj_after['active_ai_policy_overrides']) == 1
    assert proj_after['effective_ai_policy_restrictions']['forbid_reading'] is False
    raw_after = json.loads((lib.state / 'projects.json').read_text(encoding='utf-8'))
    assert raw_after['projects'][pid]['work_record_pending_event'] is None
    wr_after = lib.project_work_record(pid)
    assert len([e for e in wr_after['entries'] if e['entry_type'] == 'policy_override_recorded']) == 1

    override_id = proj_after['active_ai_policy_overrides'][0]['id']

    # 2. Repeat the same simulated crash during revoke_project_ai_override.
    write_count['n'] = 0
    monkeypatch.setattr(projects_mod, 'atomic_json', fail_on_second_projects_save)
    with pytest.raises(OSError, match='Simulated disk full'):
        lib.revoke_project_ai_override(
            pid,
            override_id,
            reason='Override no longer needed.',
        )
    monkeypatch.setattr(projects_mod, 'atomic_json', orig_atomic)

    raw_rev_before = json.loads((lib.state / 'projects.json').read_text(encoding='utf-8'))
    assert raw_rev_before['projects'][pid]['work_record_pending_event'] is not None
    wr_rev_before = lib.project_work_record(pid)
    assert len([e for e in wr_rev_before['entries'] if e['entry_type'] == 'policy_override_revoked']) == 1

    # Recovery finishes applying the revocation in projects.json with zero duplicate work-record entries.
    recovered_rev = lib.recover_work_record(pid)
    assert recovered_rev['valid'] is True
    proj_rev_after = lib.project(pid)
    assert proj_rev_after['active_ai_policy_overrides'] == []
    assert proj_rev_after['effective_ai_policy_restrictions']['forbid_reading'] is True
    raw_rev_after = json.loads((lib.state / 'projects.json').read_text(encoding='utf-8'))
    assert raw_rev_after['projects'][pid]['work_record_pending_event'] is None
    wr_rev_after = lib.project_work_record(pid)
    assert len([e for e in wr_rev_after['entries'] if e['entry_type'] == 'policy_override_revoked']) == 1
    assert lib.verify_work_record(pid)['valid'] is True


def test_conversation_cli_guards_reserved_override_entries_and_deep_json_nesting(
    synth_library, monkeypatch, capsys
):
    from book_library.work_record.models import Actor

    root = synth_library['root']
    lib = synth_library['lib']
    banned_course = lib.create_course(
        term='Spring 2027',
        title='No AI Conversations Course',
        ai_policy_restrictions={'forbid_all_ai': True},
    )
    banned_proj = lib.create_project(title='No AI Conversations Essay', course_id=banned_course['id'])
    pid = banned_proj['id']
    agent_env = {'LIBRARY_AGENT_NAME': 'Codex'}

    # 1. Conversation import/link/unlink are author-only (zero file-read oracle on missing --file).
    missing_transcript = str(root / 'missing-transcript-canary.jsonl')
    for argv in (
        ['work-record', 'import-conversation', '--file', missing_transcript, '--project', pid],
        ['work-record', 'link-conversation', '--conversation', 'conv_1', '--project', pid],
        ['work-record', 'unlink-conversation', '--conversation', 'conv_1', '--project', pid],
    ):
        err = _run_json(monkeypatch, capsys, root, argv, env=agent_env, expect_code=1)
        assert err['code'] == 'policy_refused', f'Expected refusal for {argv}: {err}'
        assert err['policy_refusal']['rule'] == 'author_only_governance'

    # 2. list-conversations enforces forbid_all_ai in agent mode (both explicit project and LIBRARY_PROJECT).
    for argv, env_override in (
        (['work-record', 'list-conversations', pid], agent_env),
        (['work-record', 'list-conversations'], {'LIBRARY_AGENT_NAME': 'Codex', 'LIBRARY_PROJECT': pid}),
    ):
        err_list = _run_json(monkeypatch, capsys, root, argv, env=env_override, expect_code=1)
        assert err_list['code'] == 'policy_refused'
        assert err_list['policy_refusal']['rule'] == 'forbid_all_ai'

    # 3. Generic record_work_entry rejects reserved policy override entry types.
    for reserved in ('policy_override_recorded', 'policy_override_revoked'):
        with pytest.raises(ValueError, match='override-add or override-revoke'):
            lib.record_work_entry(
                pid,
                actor=Actor.user(),
                entry_type=reserved,
                category='author_work',
                attestation='user_attested',
                summary='Attempted direct override entry.',
            )

    # 4. Excessively nested JSON (RecursionError from json.loads) returns clean exit code 1 JSON errors.
    def raise_recursion(*_args, **_kwargs):
        raise RecursionError('maximum recursion depth exceeded')

    for argv in (
        ['usage', 'record', '--event', '{"kind": "inspected"}'],
        ['cite', synth_library['ext_passage_id'], '--locator', '{"type": "page"}'],
        ['project', 'update', pid, '--ai-restrictions', '{}'],
    ):
        with monkeypatch.context() as mp:
            mp.setattr(json, 'loads', raise_recursion)
            code, _, err_text = _run_cli(monkeypatch, capsys, root, [*argv, '--json'])
        assert code == 1
        err_deep = json.loads(err_text)
        assert 'valid JSON' in err_deep['error']


def test_agent_cli_flag_usage_import_and_env_forbid_all_ai_override_guard(
    synth_library, monkeypatch, capsys
):
    root = synth_library['root']
    lib = synth_library['lib']

    # 1. `usage import --agent-name` refuses author-only governance even without LIBRARY_AGENT_NAME env,
    # before attempting to open the input file (no FileNotFoundError oracle).
    missing_import = str(root / 'nonexistent-bulk-usage.jsonl')
    err_imp = _run_json(
        monkeypatch,
        capsys,
        root,
        ['usage', 'import', missing_import, '--agent-name', 'Codex'],
        expect_code=1,
    )
    assert err_imp['code'] == 'policy_refused'
    assert err_imp['policy_refusal']['rule'] == 'author_only_governance'

    # 2. When LIBRARY_PROJECT has forbid_all_ai, passing --project <other_project> still refuses
    # across project-scoped CLI commands.
    banned_course = lib.create_course(
        term='Spring 2027',
        title='Strict No-AI Course',
        ai_policy_restrictions={'forbid_all_ai': True},
    )
    banned_proj = lib.create_project(title='Strict No-AI Essay', course_id=banned_course['id'])
    open_course = lib.create_course(term='Spring 2027', title='Open Seminar')
    open_proj = lib.create_project(title='Open Seminar Essay', course_id=open_course['id'])

    cross_env = {'LIBRARY_AGENT_NAME': 'Codex', 'LIBRARY_PROJECT': banned_proj['id']}
    for argv in (
        ['search', 'lantern', '--project', open_proj['id']],
        ['read', synth_library['ext_passage_id'], '--project', open_proj['id']],
        ['contents', synth_library['ext_work_id'], '--project', open_proj['id']],
        ['read-unit', synth_library['ext_unit_id'], '--project', open_proj['id']],
        ['cite', synth_library['ext_passage_id'], '--project', open_proj['id']],
        [
            'usage',
            'record',
            '--project',
            open_proj['id'],
            '--event',
            json.dumps({'kind': 'inspected', 'work_id': synth_library['ext_work_id'], 'evidence': 'Checked.'}),
        ],
    ):
        err_cross = _run_json(monkeypatch, capsys, root, argv, env=cross_env, expect_code=1)
        assert err_cross['code'] == 'policy_refused', f'Expected forbid_all_ai refusal for {argv}: {err_cross}'
        assert err_cross['policy_refusal']['rule'] == 'forbid_all_ai'

    # Non-forbid_all_ai env project does NOT block an explicit --project override for a different project.
    no_read_course = lib.create_course(
        term='Spring 2027',
        title='No Read Course',
        ai_policy_restrictions={'forbid_reading': True},
    )
    no_read_proj = lib.create_project(title='No Read Essay', course_id=no_read_course['id'])
    allowed_read = _run_json(
        monkeypatch,
        capsys,
        root,
        ['read', synth_library['ext_passage_id'], '--project', open_proj['id']],
        env={'LIBRARY_AGENT_NAME': 'Codex', 'LIBRARY_PROJECT': no_read_proj['id']},
    )
    assert allowed_read['passage']['id'] == synth_library['ext_passage_id']


def test_agent_status_scrubs_structure_prose_and_enforces_forbid_all_ai(
    synth_library, monkeypatch, capsys
):
    from book_library import exact_index
    from book_library.storage import open_sqlite

    root = synth_library['root']
    lib = synth_library['lib']
    local_wid = synth_library['local_work_id']
    ext_wid = synth_library['ext_work_id']
    local_canary = 'STATUS_LOCAL_STRUCTURE_PROSE_CANARY_991'
    ext_canary = 'STATUS_EXTERNAL_STRUCTURE_PROSE_VISIBLE_992'

    # Inject realistic structure reports with boundary_samples & contents_evidence on both works
    # and mark both as needs_review so they appear in BOTH structure.reports and structure.review_books.
    with lib._db() as db:
        if getattr(db, 'is_sharded', False):
            db_targets = [(db.shard_path(local_wid), local_wid, local_canary), (db.shard_path(ext_wid), ext_wid, ext_canary)]
        else:
            mono_path = exact_index.generations_root(lib) / lib._active()['database']
            db_targets = [(mono_path, local_wid, local_canary), (mono_path, ext_wid, ext_canary)]
    for db_path, wid, canary in db_targets:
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

    # Human CLI keeps full structure diagnostics.
    human_status = _run_json(monkeypatch, capsys, root, ['status'])
    assert local_canary in json.dumps(human_status['structure']['reports'])
    assert local_canary in json.dumps(human_status['structure']['review_books'])
    assert ext_canary in json.dumps(human_status['structure']['reports'])

    # Agent CLI scrubs structure prose on local_only works in BOTH reports and review_books,
    # while leaving external_allowed works intact.
    agent_status = _run_json(
        monkeypatch,
        capsys,
        root,
        ['status'],
        env={'LIBRARY_AGENT_NAME': 'Codex'},
    )
    assert local_canary not in json.dumps(agent_status['structure']['reports'])
    assert local_canary not in json.dumps(agent_status['structure']['review_books'])
    assert ext_canary in json.dumps(agent_status['structure']['reports'])
    assert ext_canary in json.dumps(agent_status['structure']['review_books'])

    # Agent status refuses when LIBRARY_PROJECT sets forbid_all_ai.
    banned_course = lib.create_course(
        term='Spring 2027',
        title='Status Ban Course',
        ai_policy_restrictions={'forbid_all_ai': True},
    )
    banned_proj = lib.create_project(title='Status Ban Essay', course_id=banned_course['id'])
    err_status = _run_json(
        monkeypatch,
        capsys,
        root,
        ['status'],
        env={'LIBRARY_AGENT_NAME': 'Codex', 'LIBRARY_PROJECT': banned_proj['id']},
        expect_code=1,
    )
    assert err_status['code'] == 'policy_refused'
    assert err_status['policy_refusal']['rule'] == 'forbid_all_ai'


def test_agent_curation_evidence_bounded_across_book_contents_read_unit_and_cite(
    synth_library, monkeypatch, capsys
):
    from book_library.agent_checkpoint import AgentCheckpoint

    root = synth_library['root']
    lib = synth_library['lib']
    lib.configure_agent_policy(local_only_max_excerpt_chars=180, local_only_max_blocks=2)

    local_wid = synth_library['local_work_id']
    local_pid = synth_library['local_passage_id']
    local_uid = synth_library['local_unit_id']

    long_ev = ('Curated work evidence excerpt about brass harbor lenses. ' * 16) + 'CURATED_EV_TAIL_CANARY'
    long_notes = ('Curated work note quoting archival harbor notebooks. ' * 16) + 'CURATED_NOTES_TAIL_CANARY'
    long_bib_ev = ('Bibliography provenance quotation from title verso. ' * 16) + 'BIB_PROV_TAIL_CANARY'
    long_bib_loc_ev = ('Bibliography locator quotation from colophon plate. ' * 16) + 'BIB_LOC_TAIL_CANARY'
    long_loc_ev = ('Verified page locator quotation from footer marker. ' * 16) + 'LOC_EV_TAIL_CANARY'
    long_passage_notes = ('Curated passage note quoting harbor watch manuscript. ' * 16) + 'PASSAGE_NOTES_TAIL_CANARY'
    assert len(long_ev) > 700
    assert len(long_notes) > 700

    # Human records long curation evidence on the local_only work and passage, then syncs so indexed
    # book/contents/read/read-unit/search payloads genuinely contain the curated prose.
    lib.annotate(
        local_wid,
        {
            'field': 'title',
            'value': 'Harbor Lantern Manual',
            'evidence': long_ev,
            'origin': 'user',
            'status': 'confirmed',
        },
    )
    lib.annotate(
        local_wid,
        {
            'field': 'notes',
            'value': long_notes,
            'evidence': long_ev,
            'origin': 'user',
            'status': 'confirmed',
        },
    )
    lib.annotate(
        local_wid,
        {
            'field': 'bibliography',
            'value': {
                'type': 'book',
                'title': 'Harbor Lantern Manual',
                'authors': [{'family': 'Vance', 'given': 'Clara'}],
                'publisher': 'Coastal Press',
                'year': '2024',
                'locator': {
                    'type': 'page',
                    'value': '12',
                    'verified': True,
                    'evidence': long_bib_loc_ev,
                },
            },
            'evidence': long_bib_ev,
            'origin': 'user',
            'status': 'confirmed',
        },
    )
    lib.annotate(
        local_pid,
        {
            'field': 'notes',
            'value': long_passage_notes,
            'evidence': 'Editorial note on harbor watch passage.',
            'origin': 'user',
            'status': 'confirmed',
        },
    )
    lib.sync(semantic=False)

    # First prove the test is non-vacuous: unbounded human CLI payloads DO carry all curation canaries.
    human_book = _run_json(monkeypatch, capsys, root, ['book', local_wid])
    human_contents = _run_json(monkeypatch, capsys, root, ['contents', local_wid])
    human_read = _run_json(monkeypatch, capsys, root, ['read', local_pid])
    human_read_unit = _run_json(monkeypatch, capsys, root, ['read-unit', local_uid])
    human_search = _run_json(monkeypatch, capsys, root, ['search', 'lantern', '--filter', f'book={local_wid}'])
    for label, payload in (
        ('human book', human_book),
        ('human contents', human_contents),
        ('human read-unit', human_read_unit),
    ):
        dumped_human = json.dumps(payload)
        assert 'CURATED_EV_TAIL_CANARY' in dumped_human, f'Expected curation evidence canary in {label}'
        assert 'CURATED_NOTES_TAIL_CANARY' in dumped_human, f'Expected curation notes canary in {label}'
        assert 'BIB_LOC_TAIL_CANARY' in dumped_human, f'Expected bibliography locator.evidence canary in {label}'
    assert 'PASSAGE_NOTES_TAIL_CANARY' in json.dumps(human_read)
    assert 'PASSAGE_NOTES_TAIL_CANARY' in json.dumps(human_search)

    agent_env = {'LIBRARY_AGENT_NAME': 'Codex'}

    # 1. book, books, browse, contents, read, read-unit, and search all bound work/passage curation prose.
    book_out = _run_json(monkeypatch, capsys, root, ['book', local_wid], env=agent_env)
    books_out = _run_json(monkeypatch, capsys, root, ['books'], env=agent_env)
    browse_out = _run_json(monkeypatch, capsys, root, ['browse'], env=agent_env)
    contents_out = _run_json(monkeypatch, capsys, root, ['contents', local_wid], env=agent_env)
    read_out = _run_json(monkeypatch, capsys, root, ['read', local_pid], env=agent_env)
    read_unit_out = _run_json(monkeypatch, capsys, root, ['read-unit', local_uid], env=agent_env)
    search_out = _run_json(monkeypatch, capsys, root, ['search', 'lantern', '--filter', f'book={local_wid}'], env=agent_env)
    search_ctx_out = _run_json(
        monkeypatch,
        capsys,
        root,
        ['search', 'lantern', '--with-context', '--filter', f'book={local_wid}'],
        env=agent_env,
    )

    for label, payload in (
        ('book', book_out),
        ('books', books_out),
        ('browse', browse_out),
        ('contents', contents_out),
        ('read', read_out),
        ('read-unit', read_unit_out),
        ('search', search_out),
        ('search --with-context', search_ctx_out),
    ):
        dumped = json.dumps(payload)
        assert 'CURATED_EV_TAIL_CANARY' not in dumped, f'Leaked curation evidence in {label}'
        assert 'CURATED_NOTES_TAIL_CANARY' not in dumped, f'Leaked curation notes in {label}'
        assert 'BIB_PROV_TAIL_CANARY' not in dumped, f'Leaked bibliography evidence in {label}'
        assert 'BIB_LOC_TAIL_CANARY' not in dumped, f'Leaked bibliography locator.evidence in {label}'
        assert 'PASSAGE_NOTES_TAIL_CANARY' not in dumped, f'Leaked passage notes in {label}'

    # read shares ONE 180-char ceiling across passage text, passage notes, and work metadata prose.
    read_body_len = len(str(read_out['passage'].get('text') or ''))
    read_p_notes_len = len(str(read_out['passage'].get('notes') or ''))
    assert read_body_len + read_p_notes_len <= 180

    # read-unit shares ONE 180-char ceiling across returned blocks AND embedded work metadata prose.
    unit_block_chars = sum(len(str(b.get('text') or '')) for b in read_unit_out['blocks'])
    unit_work = read_unit_out.get('work') or {}
    unit_meta_chars = len(str(unit_work.get('notes') or ''))
    unit_bib_loc = (unit_work.get('bibliography') or {}).get('locator')
    if isinstance(unit_bib_loc, dict) and isinstance(unit_bib_loc.get('evidence'), str):
        unit_meta_chars += len(unit_bib_loc['evidence'])
    for cls_ev in unit_work.get('classifications') or []:
        if isinstance(cls_ev, dict):
            unit_meta_chars += len(str(cls_ev.get('evidence') or ''))
            val = cls_ev.get('value')
            if cls_ev.get('field') == 'notes' and isinstance(val, str):
                unit_meta_chars += len(val)
            elif isinstance(val, dict) and cls_ev.get('profile_field') == 'locator' and isinstance(val.get('evidence'), str):
                unit_meta_chars += len(val['evidence'])
    assert unit_block_chars + unit_meta_chars <= 180

    # 2. cite and cite-unit bound provenance[*].evidence AND locator.evidence (including metadata/source_identity copies)
    # while preserving non-prose provenance fields (annotation_id, origin, status).
    locator_arg = json.dumps({
        'type': 'page',
        'value': '14',
        'verified': True,
        'evidence': long_loc_ev,
    })
    cite_out = _run_json(
        monkeypatch,
        capsys,
        root,
        ['cite', local_pid, '--locator', locator_arg],
        env=agent_env,
    )
    cite_unit_out = _run_json(
        monkeypatch,
        capsys,
        root,
        ['cite-unit', local_uid, '--locator', locator_arg],
        env=agent_env,
    )
    for label, cited in (('cite', cite_out), ('cite-unit', cite_unit_out)):
        assert cited['bounded'] is True
        assert AgentCheckpoint._cite_body_chars(cited) <= 180, f'{label} exceeded shared 180-char cite budget'
        dumped = json.dumps(cited)
        assert 'BIB_PROV_TAIL_CANARY' not in dumped, f'{label} leaked provenance evidence'
        assert 'LOC_EV_TAIL_CANARY' not in dumped, f'{label} leaked locator evidence'
        title_prov = cited['provenance']['title']
        assert title_prov['origin'] == 'user'
        assert title_prov['status'] == 'confirmed'
        assert title_prov.get('annotation_id')


def test_agent_multi_block_selection_clipped_under_block_only_cap(
    synth_library, monkeypatch, capsys
):
    root = synth_library['root']
    lib = synth_library['lib']

    # Course restricts max_excerpt_blocks=1 with NO max_excerpt_chars cap.
    course = lib.create_course(
        term='Spring 2027',
        title='Single Block Seminar',
        ai_policy_restrictions={'max_excerpt_blocks': 1},
    )
    proj = lib.create_project(title='Single Block Essay', course_id=course['id'], work_record_enabled=True)
    pid = proj['id']

    ext_uid = synth_library['ext_unit_id']
    ext_unit = lib.read_unit(ext_uid)
    blocks = [
        b
        for b in ext_unit['blocks']
        if not b.get('is_boilerplate') and b.get('kind') != 'pagebreak' and str(b.get('text') or '').strip()
    ]
    assert len(blocks) >= 3
    block0_marker = blocks[0]['text'][:30]
    block1_marker = blocks[1]['text'][:30]
    block2_marker = blocks[2]['text'][:30]
    assert block1_marker not in blocks[0]['text']
    assert block2_marker not in blocks[0]['text']

    # Author creates a 3-block saved selection and records selection usage on the project.
    ranges = [{'block_id': b['id'], 'start': 0, 'end': len(b['text'])} for b in blocks[:3]]
    saved_sel = lib.create_selection(ext_uid, ranges, project_id=pid)
    sel_id = saved_sel['id']
    assert block0_marker in saved_sel['quotation']
    assert block1_marker in saved_sel['quotation']
    assert block2_marker in saved_sel['quotation']

    lib.record_target_usage(
        'selection',
        sel_id,
        {'kind': 'selected', 'project_id': pid, 'evidence': 'Author recorded 3-block selection.'},
    )

    agent_env = {'LIBRARY_AGENT_NAME': 'Codex', 'LIBRARY_PROJECT': pid}

    # 1. selection CLI clips source_ranges to 1 block and omits blocks 2 & 3.
    sel_out = _run_json(monkeypatch, capsys, root, ['selection', sel_id], env=agent_env)
    assert sel_out['bounded'] is True
    assert len(sel_out['source_ranges']) == 1
    assert block0_marker in sel_out['quotation']
    assert block1_marker not in sel_out['quotation']
    assert block2_marker not in sel_out['quotation']

    # 2. cite-selection clips source_ranges and omits blocks 2 & 3 from quotation & excerpt.
    cite_sel_out = _run_json(monkeypatch, capsys, root, ['cite-selection', sel_id], env=agent_env)
    assert cite_sel_out['bounded'] is True
    assert len(cite_sel_out['source_ranges']) == 1
    assert len(cite_sel_out['source_identity']['source_ranges']) == 1
    assert block0_marker in cite_sel_out['quotation']
    assert block1_marker not in json.dumps(cite_sel_out)
    assert block2_marker not in json.dumps(cite_sel_out)

    # 3. selection-targeted usage record clips both top-level and work_record_entry quotation.
    usage_rec = _run_json(
        monkeypatch,
        capsys,
        root,
        [
            'usage',
            'record',
            '--event',
            json.dumps({'kind': 'inspected', 'target_scope': 'selection', 'target_id': sel_id, 'evidence': 'Checked.'}),
        ],
        env=agent_env,
    )
    assert usage_rec['bounded'] is True
    assert usage_rec.get('work_record_entry') is not None
    assert block0_marker in usage_rec['quotation']
    assert block1_marker not in json.dumps(usage_rec)
    assert block2_marker not in json.dumps(usage_rec)

    # 4. usage list & work-record show omit blocks 2 & 3 on the pre-existing 3-block selection entries.
    usage_list = _run_json(monkeypatch, capsys, root, ['usage', 'list', '--project', pid], env=agent_env)
    assert block1_marker not in json.dumps(usage_list)
    assert block2_marker not in json.dumps(usage_list)

    wr_show = _run_json(monkeypatch, capsys, root, ['work-record', 'show', pid], env=agent_env)
    assert wr_show['entries']
    assert wr_show['bounded'] is True
    assert block1_marker not in json.dumps(wr_show)
    assert block2_marker not in json.dumps(wr_show)


def test_usage_record_fails_closed_before_mutation_and_legacy_missing_work_bounds_safely(
    synth_library, monkeypatch, capsys
):
    root = synth_library['root']
    lib = synth_library['lib']
    lib.configure_agent_policy(local_only_max_excerpt_chars=160)

    proj = lib.create_project(title='Missing Work Resilience', work_record_enabled=True)
    pid = proj['id']
    usage_path = lib.state / 'usage.jsonl'
    usage_before = usage_path.read_text(encoding='utf-8') if usage_path.exists() else ''
    wr_count_before = len(lib.project_work_record(pid)['entries'])

    # 1. Agent usage record referencing a work_id absent from catalog.json fails closed BEFORE any write.
    err = _run_json(
        monkeypatch,
        capsys,
        root,
        [
            'usage',
            'record',
            '--project',
            pid,
            '--agent-name',
            'Codex',
            '--event',
            json.dumps({'kind': 'used', 'work_id': 'work_missing_999', 'evidence': 'Must not persist.'}),
        ],
        expect_code=1,
    )
    assert err['code'] == 'policy_state_error'
    usage_after = usage_path.read_text(encoding='utf-8') if usage_path.exists() else ''
    assert usage_after == usage_before
    assert len(lib.project_work_record(pid)['entries']) == wr_count_before

    # 2. A pre-existing legacy usage row referencing a deleted/missing work does not break
    # agent usage list or work-record show; instead it bounds fail-closed to local_only_max_excerpt_chars.
    long_legacy_ev = ('Legacy deleted-book research note before re-index. ' * 15) + 'LEGACY_MISSING_TAIL'
    long_legacy_quote = ('Legacy deleted-book quotation text from prior edition. ' * 15) + 'LEGACY_QUOTE_TAIL'
    assert len(long_legacy_ev) > 600
    lib.record_usage({
        'id': 'use_legacy_missing_1',
        'kind': 'used',
        'work_id': 'work_deleted_legacy_42',
        'project_id': pid,
        'evidence': long_legacy_ev,
        'quotation': long_legacy_quote,
    })

    agent_env = {'LIBRARY_AGENT_NAME': 'Codex'}
    listed = _run_json(monkeypatch, capsys, root, ['usage', 'list', '--project', pid], env=agent_env)
    assert len(listed) == 1
    assert listed[0]['bounded'] is True
    assert len(listed[0]['evidence']) + len(listed[0]['quotation']) <= 160
    assert 'LEGACY_MISSING_TAIL' not in json.dumps(listed)
    assert 'LEGACY_QUOTE_TAIL' not in json.dumps(listed)

    wr_show = _run_json(monkeypatch, capsys, root, ['work-record', 'show', pid], env=agent_env)
    assert wr_show['bounded'] is True
    assert 'LEGACY_MISSING_TAIL' not in json.dumps(wr_show)
    assert 'LEGACY_QUOTE_TAIL' not in json.dumps(wr_show)


def test_search_with_context_recomputes_ranges_strips_read_url_and_enforces_cumulative_block_cap(
    synth_library, monkeypatch, capsys
):
    from book_library.agent_checkpoint import AgentCheckpoint

    root = synth_library['root']
    lib = synth_library['lib']
    local_wid = synth_library['local_work_id']

    # 1. Late match inside a long local_only passage: search --with-context replaces the snippet with
    # the bounded opening excerpt, recomputes excerpt_start/excerpt_end/source_ranges to match that
    # opening excerpt, and strips ?anchor=...&match=...#... from read_url.
    # ('storm shutters' is in paragraph 2 of local_passages[0], well past the 160-char head window.)
    lib.configure_agent_policy(local_only_max_excerpt_chars=160, local_only_max_blocks=1)
    late_search = _run_json(
        monkeypatch,
        capsys,
        root,
        ['search', 'storm shutters', '--with-context', '--filter', f'book={local_wid}'],
        env={'LIBRARY_AGENT_NAME': 'Codex'},
    )
    assert late_search['direct']
    hit0 = late_search['direct'][0]
    assert hit0['work_id'] == local_wid
    assert hit0['bounded'] is True
    assert 'storm shutters' not in hit0['text']
    assert 'storm shutters' not in hit0['context']['passage']
    assert hit0['text'] == hit0['context']['passage']
    expected_end = len(hit0['text'][:-1] if hit0['text'].endswith('…') else hit0['text'])
    assert hit0['excerpt_start'] == 0
    assert hit0['excerpt_end'] == expected_end
    assert '?' not in hit0['read_url']
    assert '#' not in hit0['read_url']
    assert hit0['source_ranges']
    assert len(hit0['source_ranges']) == 1
    assert hit0['source_ranges'][0]['start'] == 0
    assert hit0['source_ranges'][0]['end'] == expected_end

    # 2. Cumulative per-work block cap across 2 hits from the SAME work (both chapters of local_work_id
    # match 'lantern'): even with a generous char cap (4000 chars), max_blocks=1 exhausts blocks on hit 1
    # so hit 2 returns empty text, empty context.passage, empty source_ranges, stripped read_url, and
    # zero citation prose (both with --with-context and plain search).
    lib.configure_agent_policy(local_only_max_excerpt_chars=4000, local_only_max_blocks=1)
    multi_ctx = _run_json(
        monkeypatch,
        capsys,
        root,
        ['search', 'lantern', '--with-context', '--filter', f'book={local_wid}'],
        env={'LIBRARY_AGENT_NAME': 'Codex'},
    )
    local_hits = [h for h in multi_ctx['direct'] if h['work_id'] == local_wid]
    assert len(local_hits) >= 2
    assert local_hits[0]['context']['passage']
    assert local_hits[1]['text'] == ''
    assert local_hits[1]['context']['passage'] == ''
    assert local_hits[1]['source_ranges'] == []
    assert '?' not in local_hits[1]['read_url']
    assert '#' not in local_hits[1]['read_url']
    assert AgentCheckpoint._cite_body_chars(local_hits[1]['citation']) == 0

    multi_plain = _run_json(
        monkeypatch,
        capsys,
        root,
        ['search', 'lantern', '--filter', f'book={local_wid}'],
        env={'LIBRARY_AGENT_NAME': 'Codex'},
    )
    plain_hits = [h for h in multi_plain['direct'] if h['work_id'] == local_wid]
    assert len(plain_hits) >= 2
    assert plain_hits[0]['text']
    assert plain_hits[1]['text'] == ''
    assert plain_hits[1]['source_ranges'] == []
    assert '?' not in plain_hits[1]['read_url']


def test_shared_budget_across_top_level_and_attached_work_record_entry(
    synth_library, monkeypatch, capsys
):
    root = synth_library['root']
    lib = synth_library['lib']
    lib.configure_agent_policy(local_only_max_excerpt_chars=120, local_only_max_blocks=1)

    proj = lib.create_project(title='Shared Echo Budget Essay', work_record_enabled=True)
    pid = proj['id']
    agent_env = {'LIBRARY_AGENT_NAME': 'Codex', 'LIBRARY_PROJECT': pid}
    wr_prose_fields = ('quotation', 'evidence', 'note', 'evidence_preview', 'description', 'excerpt', 'text')

    # 1. Agent usage record shares ONE 120-char budget across top-level prose AND attached work_record_entry.
    long_q = 'Harbor brass lantern signal carefully logged by the lighthouse keeper during winter watch. ' * 4
    usage_res = _run_json(
        monkeypatch,
        capsys,
        root,
        [
            'usage',
            'record',
            '--event',
            json.dumps({
                'kind': 'used',
                'work_id': synth_library['local_work_id'],
                'quotation': long_q,
                'evidence': 'Additional evidence prose.',
            }),
        ],
        env=agent_env,
    )
    assert usage_res['bounded'] is True
    assert usage_res.get('work_record_entry') is not None
    top_chars = sum(len(str(usage_res.get(f) or '')) for f in ('quotation', 'evidence', 'notes'))
    wr_details = (usage_res.get('work_record_entry') or {}).get('details') or {}
    echo_chars = sum(len(str(wr_details.get(f) or '')) for f in wr_prose_fields)
    assert top_chars + echo_chars <= 120

    # 2. Agent create-selection also shares ONE 120-char budget across quotation AND work_record_entry.
    lib.configure_agent_policy(local_only_max_excerpt_chars=120, local_only_max_blocks=2)
    local_uid = synth_library['local_unit_id']
    sel_blocks = [
        b
        for b in lib.read_unit(local_uid)['blocks']
        if not b.get('is_boilerplate') and b.get('kind') != 'pagebreak' and str(b.get('text') or '').strip()
    ]
    assert len(sel_blocks) >= 2
    b0, b1 = sel_blocks[0], sel_blocks[1]
    b1_take = max(1, min(80, 110 - len(b0['text']), len(b1['text'])))
    sel_res = _run_json(
        monkeypatch,
        capsys,
        root,
        [
            'create-selection',
            local_uid,
            '--ranges',
            json.dumps([
                {'block_id': b0['id'], 'start': 0, 'end': len(b0['text'])},
                {'block_id': b1['id'], 'start': 0, 'end': b1_take},
            ]),
        ],
        env=agent_env,
    )
    assert sel_res['bounded'] is True
    assert sel_res.get('work_record_entry') is not None
    sel_top = len(str(sel_res.get('quotation') or ''))
    sel_wr_details = (sel_res.get('work_record_entry') or {}).get('details') or {}
    sel_echo = sum(len(str(sel_wr_details.get(f) or '')) for f in wr_prose_fields)
    assert sel_top + sel_echo <= 120


def test_history_passage_lookup_schema_v1_validation_reserved_activity_and_real_deep_json(
    synth_library, monkeypatch, capsys, tmp_path: Path
):
    from book_library import projects as projects_mod
    from book_library import work_records as work_records_mod
    from book_library.agent_checkpoint import lookup_passage_work_id
    from book_library.storage import open_sqlite
    from book_library.work_record.models import Actor, validate_entry_semantics

    root = synth_library['root']
    lib = synth_library['lib']
    proj = lib.create_project(title='Core Safety Invariants', work_record_enabled=True)
    pid = proj['id']

    # 1. lookup_passage_work_id reads passage-history.sqlite3 without Row-indexing TypeError.
    history_path = lib.state / 'passage-history.sqlite3'
    with open_sqlite(history_path) as history:
        history.execute('CREATE TABLE IF NOT EXISTS extents(id TEXT PRIMARY KEY, work_id TEXT, data TEXT)')
        history.execute(
            'INSERT OR REPLACE INTO extents(id, work_id, data) VALUES(?, ?, ?)',
            ('passage_hist_only_01', synth_library['local_work_id'], '{}'),
        )
    assert lookup_passage_work_id(lib, 'passage_hist_only_01') == synth_library['local_work_id']

    # 2. validate_entry_semantics allows historical strict_author_types=False while enforcing strict=True.
    validate_entry_semantics(
        actor=Actor.user(),
        entry_type='policy_override_recorded',
        category='author_work',
        attestation='system_recorded',
        strict_author_types=False,
    )
    with pytest.raises(ValueError, match='user_attested'):
        validate_entry_semantics(
            actor=Actor.user(),
            entry_type='policy_override_recorded',
            category='author_work',
            attestation='system_recorded',
            strict_author_types=True,
        )

    # 3. Direct work_records.record_project_activity also rejects reserved override entry types.
    before_len = len(lib.project_work_record(pid)['entries'])
    for reserved in ('policy_override_recorded', 'policy_override_revoked'):
        with pytest.raises(ValueError, match='override-add or override-revoke'):
            work_records_mod.record_project_activity(
                lib,
                pid,
                actor=Actor.user(),
                entry_type=reserved,
                category='author_work',
                attestation='user_attested',
                summary='Direct activity bypass attempt.',
            )
    assert len(lib.project_work_record(pid)['entries']) == before_len

    # 4. Real (unmocked) depth-1500 nested JSON fails cleanly without RecursionError across
    # projects.json loading and all CLI JSON parsers.
    deep_root = tmp_path / 'deep-json-lib'
    deep_root.mkdir()
    deep_lib = Library(deep_root)
    deep_lib.state.mkdir(parents=True, exist_ok=True)
    deep_array = '[' * 1500 + ']' * 1500
    deep_obj = '{"a":' * 1500 + '1' + '}' * 1500
    (deep_lib.state / 'projects.json').write_text('{"projects":' + deep_array + '}', encoding='utf-8')
    with pytest.raises(PolicyConfigurationError, match='nesting depth'):
        projects_mod.load_store(deep_lib)

    for argv in (
        ['usage', 'record', '--event', deep_obj],
        ['cite', synth_library['ext_passage_id'], '--locator', deep_obj],
        ['project', 'update', pid, '--ai-restrictions', deep_obj],
        ['work-record', 'add-entry', pid, '--type', 'note_added', '--category', 'author_work', '--summary', 'x', '--details', deep_obj],
    ):
        code, _, err_text = _run_cli(monkeypatch, capsys, root, [*argv, '--json'])
        assert code == 1, f'Expected clean exit code 1 for real deep JSON on {argv}'
        parsed_err = json.loads(err_text)
        assert parsed_err.get('error')


def test_selection_block_clipping_never_substitutes_live_text_or_expands_preview(
    synth_library, monkeypatch, capsys
):
    from book_library import exact_index
    from book_library.agent_checkpoint import AgentCheckpoint
    from book_library.storage import open_sqlite
    from book_library.work_record.models import Actor

    root = synth_library['root']
    lib = synth_library['lib']
    local_wid = synth_library['local_work_id']
    ext_wid = synth_library['ext_work_id']
    ext_uid = synth_library['ext_unit_id']

    course = lib.create_course(
        term='Spring 2027',
        title='Canonical Selection Seminar',
        ai_policy_restrictions={'max_excerpt_blocks': 1},
    )
    proj = lib.create_project(title='Canonical Selection Essay', course_id=course['id'], work_record_enabled=True)
    pid = proj['id']

    ext_blocks = [
        b
        for b in lib.read_unit(ext_uid)['blocks']
        if not b.get('is_boilerplate') and b.get('kind') != 'pagebreak' and str(b.get('text') or '').strip()
    ]
    # Pick two long body paragraphs (skip heading) so block 0 is > 300 chars and total > 600 chars.
    long_blocks = [b for b in ext_blocks if len(b['text']) >= 300]
    assert len(long_blocks) >= 2
    b0, b1 = long_blocks[0], long_blocks[1]
    sel = lib.create_selection(
        ext_uid,
        [
            {'block_id': b0['id'], 'start': 0, 'end': len(b0['text'])},
            {'block_id': b1['id'], 'start': 0, 'end': len(b1['text'])},
        ],
        project_id=pid,
    )
    sel_id = sel['id']

    # 1. Cross-work forgery: untrusted usage event pairing local_wid with ext_wid's selection_id/unit_id
    # must NOT reconstruct live prose from ext_wid; it must withhold quotation fail-closed.
    cp = AgentCheckpoint(lib, actor=Actor.agent('Codex'), project=lib.project(pid))
    forged = {
        'id': 'use_forged_cross_work',
        'kind': 'used',
        'work_id': local_wid,
        'selection_id': sel_id,
        'unit_id': ext_uid,
        'source_ranges': sel['source_ranges'],
        'quotation': 'Forged cross-work quotation text.',
    }
    bounded_forged = cp.apply_usage_record_bounds(forged, work_id=local_wid)
    assert bounded_forged['quotation'] == ''
    assert b0['text'][:25] not in json.dumps(bounded_forged)

    # 2. Truncated 500-char work-record preview must NEVER expand beyond its stored preview length
    # even when block 0 alone is longer than 500 chars or when clipping blocks.
    short_preview = sel['quotation'][:120] + '…'
    wr_payload = {
        'entries': [
            {
                'entry_id': 'wre_preview_1',
                'entry_type': 'selection_created',
                'summary': 'Saved selection',
                'details': {
                    'work_id': ext_wid,
                    'unit_id': ext_uid,
                    'selection_id': sel_id,
                    'quotation': short_preview,
                },
            }
        ]
    }
    bounded_wr = cp.apply_work_record_bounds(wr_payload)
    returned_preview = bounded_wr['entries'][0]['details']['quotation']
    assert returned_preview == short_preview
    assert len(returned_preview) == len(short_preview)

    # 3. Stale/drifted live DB blocks must NEVER be substituted into saved selection quotations.
    live_drift_canary = 'LIVE_DRIFT_CANARY_MUST_NOT_REPLACE_SAVED_SELECTION'
    with lib._db() as db:
        db_path = db.shard_path(ext_wid) if getattr(db, 'is_sharded', False) else (exact_index.generations_root(lib) / lib._active()['database'])
    with open_sqlite(db_path) as db:
        db.execute('UPDATE blocks SET text=? WHERE id=?', (live_drift_canary + ' ' + b0['text'], b0['id']))

    sel_out = _run_json(
        monkeypatch,
        capsys,
        root,
        ['selection', sel_id],
        env={'LIBRARY_AGENT_NAME': 'Codex', 'LIBRARY_PROJECT': pid},
    )
    assert sel_out['bounded'] is True
    assert sel_out['quotation'] == b0['text']
    assert live_drift_canary not in sel_out['quotation']
    assert b1['text'][:25] not in sel_out['quotation']


def test_snippet_block_counting_and_post_context_citation_block_recheck(
    synth_library, monkeypatch
):
    from book_library.agent_checkpoint import AgentCheckpoint
    from book_library.work_record.models import Actor

    lib = synth_library['lib']
    ext_wid = synth_library['ext_work_id']
    ext_pid = synth_library['ext_passage_id']

    # 1. Multi-block plain search snippets count actual distinct blocks (and clip when exceeding blocks_remaining).
    course_b1 = lib.create_course(
        term='Spring 2027',
        title='Snippet Block 1 Seminar',
        ai_policy_restrictions={'max_excerpt_blocks': 1},
    )
    proj_b1 = lib.create_project(title='Snippet Block 1 Essay', course_id=course_b1['id'])
    cp_b1 = AgentCheckpoint(lib, actor=Actor.agent('Codex'), project=lib.project(proj_b1['id']))

    blk_a_text = 'First snippet paragraph about hammered tin lanterns.'
    blk_b_text = 'Second snippet paragraph about brass reflector rivets.'
    two_block_text = blk_a_text + '\n\n' + blk_b_text
    raw_search = {
        'direct': [
            {
                'id': ext_pid,
                'work_id': ext_wid,
                'heading': 'Chapter 1',
                'location': 'Ch. 1',
                'text': two_block_text,
                'excerpt_start': 0,
                'excerpt_end': len(two_block_text),
                'source_ranges': [
                    {'block_id': 'blk_a', 'start': 0, 'end': len(blk_a_text)},
                    {'block_id': 'blk_b', 'start': 0, 'end': len(blk_b_text)},
                ],
                'read_url': '/units/u1?anchor=blk_a&match=p1&start=0&end=100#blk_a',
            },
            {
                'id': ext_pid,
                'work_id': ext_wid,
                'heading': 'Chapter 1',
                'location': 'Ch. 1',
                'text': 'Second hit single block text.',
                'excerpt_start': 0,
                'excerpt_end': 29,
                'source_ranges': [{'block_id': 'blk_c', 'start': 0, 'end': 29}],
                'read_url': '/units/u1?anchor=blk_c&match=p2#blk_c',
            },
        ],
        'connections': [],
    }
    res_b1 = cp_b1.apply_search_bounds(raw_search, query='lantern', with_context=False)
    assert res_b1['direct'][0]['text'] == blk_a_text
    assert len(res_b1['direct'][0]['source_ranges']) == 1
    assert '?' not in res_b1['direct'][0]['read_url']
    assert res_b1['direct'][1]['text'] == ''

    # Under max_excerpt_blocks=2, Hit 1 returns BOTH blocks and charges 2 blocks (not 1), so Hit 2 is blanked.
    course_b2 = lib.create_course(
        term='Spring 2027',
        title='Snippet Block 2 Seminar',
        ai_policy_restrictions={'max_excerpt_blocks': 2},
    )
    proj_b2 = lib.create_project(title='Snippet Block 2 Essay', course_id=course_b2['id'])
    cp_b2 = AgentCheckpoint(lib, actor=Actor.agent('Codex'), project=lib.project(proj_b2['id']))
    res_b2 = cp_b2.apply_search_bounds(raw_search, query='lantern', with_context=False)
    assert res_b2['direct'][0]['text'] == two_block_text
    assert res_b2['direct'][1]['text'] == ''

    # 2. Post-context citation block re-check: when Hit 1's context spends the last allowed block
    # (max_excerpt_blocks=1 with generous char budget), citation prose/component_citations are omitted (budget=0).
    from book_library import agent_checkpoint as ac_mod

    fake_cite = {
        'full_note': 'Martin Hale, Workshop Lantern Notes.',
        'quotation': 'Should be cleared once block allowance is spent.',
        'locator': {'type': 'page', 'value': '4', 'verified': True, 'evidence': 'Footer marker prose.'},
        'provenance': {'title': {'origin': 'user', 'status': 'confirmed', 'evidence': 'Title page prose.'}},
        'component_citations': [
            {
                'quotation': 'Component prose from another block.',
                'excerpt': 'Component excerpt from another block.',
            }
        ],
    }
    monkeypatch.setattr(ac_mod, 'citation_summary', lambda _lib, _pid: dict(fake_cite))
    res_ctx = cp_b1.apply_search_bounds(
        {'direct': [raw_search['direct'][0]], 'connections': []},
        query='lantern',
        with_context=True,
    )
    assert res_ctx['direct'][0]['context']['passage']
    assert AgentCheckpoint._cite_body_chars(res_ctx['direct'][0]['citation']) == 0


def test_shared_per_work_block_allowance_across_usage_list_work_record_and_project_show(
    synth_library, monkeypatch, capsys
):
    root = synth_library['root']
    lib = synth_library['lib']
    ext_uid = synth_library['ext_unit_id']

    course = lib.create_course(
        term='Spring 2027',
        title='Shared Block Cap Seminar',
        ai_policy_restrictions={'max_excerpt_blocks': 1},
    )
    proj = lib.create_project(title='Shared Block Cap Essay', course_id=course['id'], work_record_enabled=True)
    pid = proj['id']

    ext_blocks = [
        b
        for b in lib.read_unit(ext_uid)['blocks']
        if not b.get('is_boilerplate') and b.get('kind') != 'pagebreak' and str(b.get('text') or '').strip()
    ]
    body_blocks = [b for b in ext_blocks if len(b['text']) >= 120]
    assert len(body_blocks) >= 2
    sel_a = lib.create_selection(
        ext_uid,
        [{'block_id': body_blocks[0]['id'], 'start': 0, 'end': len(body_blocks[0]['text'])}],
        project_id=pid,
    )
    sel_b = lib.create_selection(
        ext_uid,
        [{'block_id': body_blocks[1]['id'], 'start': 0, 'end': len(body_blocks[1]['text'])}],
        project_id=pid,
    )
    lib.record_target_usage('selection', sel_a['id'], {'kind': 'selected', 'project_id': pid, 'evidence': 'First.'})
    lib.record_target_usage('selection', sel_b['id'], {'kind': 'selected', 'project_id': pid, 'evidence': 'Second.'})

    agent_env = {'LIBRARY_AGENT_NAME': 'Codex', 'LIBRARY_PROJECT': pid}

    # 1. usage list shares 1 block per work across both selection usage events.
    usage_list = _run_json(monkeypatch, capsys, root, ['usage', 'list', '--project', pid], env=agent_env)
    non_empty_usage_quotes = [u['quotation'] for u in usage_list if u.get('quotation')]
    assert len(non_empty_usage_quotes) == 1

    # 2. work-record show shares 1 block per work across all selection entries.
    wr_show = _run_json(monkeypatch, capsys, root, ['work-record', 'show', pid], env=agent_env)
    assert wr_show['bounded'] is True
    non_empty_wr_quotes = [
        (e.get('details') or {}).get('quotation')
        for e in wr_show['entries']
        if (e.get('details') or {}).get('quotation')
    ]
    assert len(non_empty_wr_quotes) == 1

    # 3. project show shares ONE 1-block allowance across BOTH usage_entries AND work_record entries combined.
    proj_show = _run_json(monkeypatch, capsys, root, ['project', 'show', pid], env=agent_env)
    proj_usage_quotes = [u['quotation'] for u in proj_show['usage_entries'] if u.get('quotation')]
    proj_wr_quotes = [
        (e.get('details') or {}).get('quotation')
        for e in proj_show['work_record']['entries']
        if (e.get('details') or {}).get('quotation')
    ]
    assert len(proj_usage_quotes) + len(proj_wr_quotes) == 1


def test_block_table_link_spend_and_multiblock_search_source_ranges_intersection(
    synth_library
):
    from book_library.agent_checkpoint import AgentCheckpoint
    from book_library.work_record.models import Actor

    lib = synth_library['lib']
    local_wid = synth_library['local_work_id']
    lib.configure_agent_policy(local_only_max_excerpt_chars=180, local_only_max_blocks=2)

    cp = AgentCheckpoint(lib, actor=Actor.agent('Codex'))
    policy = cp.resolve_source_policy(local_wid)

    # 1. _bound_blocks full spend (text + serialized table cells + link extras) is deducted BEFORE
    # allocating remaining chars to work metadata on apply_read_unit_bounds.
    raw_unit = {
        'work': {
            'id': local_wid,
            'notes': 'W' * 200,
            'classifications': [],
        },
        'blocks': [
            {
                'id': 'blk_tbl_1',
                'text': 'A' * 40,
                'cells': [['CellAlpha' * 4, 'CellBeta' * 4]],
                'links': [{'label': 'LinkLabelText', 'href': '/local'}],
            }
        ],
        'next_cursor': None,
        'previous_cursor': None,
        'limitations': [],
    }
    bounded_unit = cp.apply_read_unit_bounds(raw_unit, policy)
    returned_blk = bounded_unit['blocks'][0]
    cells_cost = len(json.dumps(returned_blk['cells'], ensure_ascii=False, separators=(',', ':'))) if 'cells' in returned_blk else 0
    links_cost = sum(len(str(lk.get('label') or '')) for lk in (returned_blk.get('links') or []))
    block_total_spend = len(returned_blk['text']) + cells_cost + links_cost
    work_notes_len = len(str(bounded_unit['work'].get('notes') or ''))
    assert cells_cost > 0
    assert block_total_spend + work_notes_len <= 180

    # 2. _ranges_from_bounded_blocks intersects multi-block ranges with exact pre-ellipsis passage_text extent
    # (accounting for '\n\n' join separator between consecutive blocks).
    b1_text = 'X' * 100
    b2_text = 'Y' * 100
    bounded_blocks = [
        {'id': 'blk_1', 'text': b1_text, 'source_char_start': 0, 'source_char_end': 100},
        {'id': 'blk_2', 'text': b2_text, 'source_char_start': 0, 'source_char_end': 100},
    ]
    pre_ellipsis_len = 149
    ranges = AgentCheckpoint._ranges_from_bounded_blocks(bounded_blocks, max_len=pre_ellipsis_len)
    assert ranges == [
        {'block_id': 'blk_1', 'start': 0, 'end': 100},
        {'block_id': 'blk_2', 'start': 0, 'end': 47},
    ]
    reconstructed_span = sum(r['end'] - r['start'] for r in ranges) + 2 * (len(ranges) - 1)
    assert reconstructed_span == pre_ellipsis_len

    # End-to-end through apply_search_bounds(--with-context) on a multi-block passage where
    # joined blocks exceed max_excerpt_chars by the '\n\n' join separator.
    lib.configure_agent_policy(local_only_max_excerpt_chars=150, local_only_max_blocks=2)
    cp_live = AgentCheckpoint(lib, actor=Actor.agent('Codex'))
    raw_late = lib.search('storm shutters', filters={'book': local_wid}, engine='exact')
    bounded_live = cp_live.apply_search_bounds(raw_late, query='storm shutters', with_context=True)
    live_hit = bounded_live['direct'][0]
    live_text = live_hit['text']
    live_pre_ellipsis = len(live_text[:-1] if live_text.endswith('…') else live_text)
    live_ranges = live_hit['source_ranges']
    assert len(live_ranges) >= 1
    live_span = sum(r['end'] - r['start'] for r in live_ranges) + 2 * (len(live_ranges) - 1)
    assert live_span == live_hit['excerpt_end'] == live_pre_ellipsis


def test_snippet_bounds_without_source_ranges_and_literal_ellipsis(synth_library):
    from book_library.agent_checkpoint import AgentCheckpoint
    from book_library.work_record.models import Actor

    lib = synth_library['lib']
    ext_wid = synth_library['ext_work_id']
    ext_pid = synth_library['ext_passage_id']

    course = lib.create_course(
        term='Spring 2027',
        title='Snippet Boundary Seminar',
        ai_policy_restrictions={'max_excerpt_blocks': 1},
    )
    proj = lib.create_project(title='Snippet Boundary Essay', course_id=course['id'])
    cp = AgentCheckpoint(lib, actor=Actor.agent('Codex'), project=lib.project(proj['id']))

    # 1. Missing source_ranges (as on needs_review reading units): resolves passage blocks directly
    # from the exact DB and clips to 1 block instead of returning all paragraphs as 1 block.
    reading = lib.read(ext_pid, context=0, max_chars=4000)
    full_text = reading['passage']['text']
    assert '\n\n' in full_text
    first_para, second_para = full_text.split('\n\n', 1)
    raw_without_ranges = {
        'direct': [
            {
                'id': ext_pid,
                'work_id': ext_wid,
                'heading': 'Chapter 1',
                'location': 'Ch. 1',
                'text': full_text[:700] + ('…' if len(full_text) > 700 else ''),
                'excerpt_start': 0,
                'excerpt_end': min(700, len(full_text)),
                'read_url': f'/read/{ext_pid}',
            }
        ],
        'connections': [],
    }
    bounded_no_ranges = cp.apply_search_bounds(raw_without_ranges, query='lantern', with_context=False)
    hit0 = bounded_no_ranges['direct'][0]
    assert hit0['text'] == first_para
    assert second_para[:30] not in hit0['text']

    # Unresolvable passage without source_ranges fails closed under max_excerpt_blocks.
    raw_unresolvable = {
        'direct': [
            {
                'id': 'passage_nonexistent_999',
                'work_id': ext_wid,
                'heading': 'Unknown',
                'location': 'Unknown',
                'text': 'Para A line one.\n\nPara B line two.\n\nPara C line three.',
                'excerpt_start': 0,
                'excerpt_end': 54,
            }
        ],
        'connections': [],
    }
    bounded_unres = cp.apply_search_bounds(raw_unresolvable, query='Para', with_context=False)
    assert bounded_unres['direct'][0]['text'] == ''

    # 2. Literal source ellipsis at offset 0 (or block end) is distinguished from display-only search ellipses.
    literal_lead_raw = {
        'direct': [
            {
                'id': ext_pid,
                'work_id': ext_wid,
                'heading': 'Chapter 1',
                'location': 'Ch. 1',
                'text': '…Wait\n\nNext',
                'excerpt_start': 0,
                'excerpt_end': 11,
                'source_ranges': [
                    {'block_id': 'blk_ell_1', 'start': 0, 'end': 5},
                    {'block_id': 'blk_ell_2', 'start': 0, 'end': 4},
                ],
                'read_url': '/units/u1?anchor=blk_ell_1#blk_ell_1',
            }
        ],
        'connections': [],
    }
    bounded_lead = cp.apply_search_bounds(literal_lead_raw, query='Wait', with_context=False)
    assert bounded_lead['direct'][0]['text'] == '…Wait'
    assert bounded_lead['direct'][0]['excerpt_end'] == 5
    assert bounded_lead['direct'][0]['source_ranges'] == [{'block_id': 'blk_ell_1', 'start': 0, 'end': 5}]

    literal_trail_raw = {
        'direct': [
            {
                'id': ext_pid,
                'work_id': ext_wid,
                'heading': 'Chapter 1',
                'location': 'Ch. 1',
                'text': 'Wait…\n\nNext',
                'excerpt_start': 0,
                'excerpt_end': 11,
                'source_ranges': [
                    {'block_id': 'blk_ell_1', 'start': 0, 'end': 5},
                    {'block_id': 'blk_ell_2', 'start': 0, 'end': 4},
                ],
                'read_url': '/units/u1?anchor=blk_ell_1#blk_ell_1',
            }
        ],
        'connections': [],
    }
    bounded_trail = cp.apply_search_bounds(literal_trail_raw, query='Wait', with_context=False)
    assert bounded_trail['direct'][0]['text'] == 'Wait…'
    assert bounded_trail['direct'][0]['excerpt_end'] == 5


def test_citation_component_block_budget_and_segment_notes_in_warnings(
    synth_library, monkeypatch, capsys
):
    from book_library.agent_checkpoint import AgentCheckpoint

    root = synth_library['root']
    lib = synth_library['lib']
    local_wid = synth_library['local_work_id']
    local_pid = synth_library['local_passage_id']

    reading = lib.read(local_pid, context=0, max_chars=8000)
    selected_blocks = [
        b for b in reading['blocks'] if b.get('selected') and str(b.get('text') or '').strip()
    ]
    assert len(selected_blocks) >= 4
    seg1_note = ('Segment one editorial commentary note about optics. ' * 8) + 'CANARY_SEG1_WARN_NOTE'
    seg2_note = ('Segment two editorial commentary note about regulators. ' * 8) + 'CANARY_SEG2_WARN_NOTE'
    lib.annotate(
        local_pid,
        {
            'field': 'segments',
            'value': [
                {
                    'first_block_id': selected_blocks[0]['id'],
                    'last_block_id': selected_blocks[1]['id'],
                    'text_type': 'commentary',
                    'attribution': 'Clara Vance',
                    'bibliography': {'type': 'chapter', 'title': 'Harbor Optics'},
                    'notes': seg1_note,
                },
                {
                    'first_block_id': selected_blocks[2]['id'],
                    'last_block_id': selected_blocks[-1]['id'],
                    'text_type': 'commentary',
                    'attribution': 'Harbor Editor',
                    'bibliography': {'type': 'chapter', 'title': 'Harbor Regulators'},
                    'notes': seg2_note,
                },
            ],
            'evidence': 'Annotated two segments for boundary testing.',
            'origin': 'user',
            'status': 'confirmed',
        },
    )
    lib.sync(semantic=False)

    # First prove non-vacuity: unbounded human cite exposes both segment notes in warnings and both excerpts.
    human_cite = _run_json(monkeypatch, capsys, root, ['cite', local_pid])
    assert len(human_cite['component_citations']) == 2
    assert 'CANARY_SEG1_WARN_NOTE' in json.dumps(human_cite)
    assert 'CANARY_SEG2_WARN_NOTE' in json.dumps(human_cite)
    assert human_cite['component_citations'][1]['excerpt']

    agent_env = {'LIBRARY_AGENT_NAME': 'Codex'}

    # 1. Direct agent cite with max_chars=180 & max_blocks=2 bounds segment notes in warnings
    # and withholds component 2 (blocks 2 & 3 exceed the 2-block allowance already spent by component 1).
    lib.configure_agent_policy(local_only_max_excerpt_chars=180, local_only_max_blocks=2)
    agent_cite = _run_json(monkeypatch, capsys, root, ['cite', local_pid], env=agent_env)
    assert 'CANARY_SEG1_WARN_NOTE' not in json.dumps(agent_cite)
    assert 'CANARY_SEG2_WARN_NOTE' not in json.dumps(agent_cite)
    assert agent_cite['component_citations'][1]['excerpt'] == ''
    assert AgentCheckpoint._cite_body_chars(agent_cite, segment_notes={seg1_note, seg2_note}) <= 180

    # 2. search --with-context under max_blocks=2 (generous char cap, tiny hit_max_chars so Hit 0
    # context returns only block 0, leaving 1 block): component 1 (blocks 0,1 -> 1 new block) fits and
    # charges +1 block (total 2), component 2 (blocks 2,3) is withheld, and Hit 1 from the same work gets ''.
    lib.configure_agent_policy(local_only_max_excerpt_chars=4000, local_only_max_blocks=2)
    search_ctx = _run_json(
        monkeypatch,
        capsys,
        root,
        ['search', 'lantern', '--with-context', '--max-chars', '40', '--filter', f'book={local_wid}'],
        env=agent_env,
    )
    hits = [h for h in search_ctx['direct'] if h['work_id'] == local_wid]
    assert len(hits) >= 2
    hit0_comps = hits[0]['citation']['component_citations']
    assert hit0_comps[1]['excerpt'] == ''
    assert 'CANARY_SEG2_WARN_NOTE' not in json.dumps(hits[0]['citation'])
    assert hits[1]['context']['passage'] == ''
    assert hits[1]['text'] == ''

    # 3. When cite_budget == 0 (all chars/blocks spent on Hit 0 context), ZERO segment notes leak in warnings.
    lib.configure_agent_policy(local_only_max_excerpt_chars=180, local_only_max_blocks=1)
    search_spent = _run_json(
        monkeypatch,
        capsys,
        root,
        ['search', 'lantern', '--with-context', '--filter', f'book={local_wid}'],
        env=agent_env,
    )
    assert 'CANARY_SEG1_WARN_NOTE' not in json.dumps(search_spent)
    assert 'CANARY_SEG2_WARN_NOTE' not in json.dumps(search_spent)


def test_scripture_credit_and_source_bibliography_evidence_bounded_on_read(
    synth_library, monkeypatch, capsys
):
    root = synth_library['root']
    lib = synth_library['lib']
    local_pid = synth_library['local_passage_id']
    lib.configure_agent_policy(local_only_max_excerpt_chars=180, local_only_max_blocks=2)

    human_before = lib.read(local_pid, context=0)
    section_id = human_before['section']['id']

    long_bib_ev = ('Scripture bibliography evidence citing archival translation preface. ' * 10) + 'CANARY_SCRIPTURE_BIB_EV'
    long_loc_ev = ('Scripture locator evidence citing printed marginal chapter heading. ' * 10) + 'CANARY_SCRIPTURE_LOC_EV'
    lib.annotate(
        section_id,
        {
            'field': 'bibliography',
            'value': {
                'type': 'scripture',
                'scripture_scope': 'text_only',
                'bible_translation': 'Synthetic Revised Translation',
                'bible_translation_short': 'SRT',
                'locator': {
                    'type': 'verse',
                    'value': 'Ps. 23:1',
                    'verified': True,
                    'evidence': long_loc_ev,
                },
            },
            'evidence': long_bib_ev,
            'origin': 'user',
            'status': 'confirmed',
        },
    )
    lib.sync(semantic=False)

    # First prove non-vacuity: unbounded human read exposes both canaries inside section.scripture_credit.event.
    human_read = _run_json(monkeypatch, capsys, root, ['read', local_pid])
    sc_dump = json.dumps(human_read['section'].get('scripture_credit') or {})
    assert 'CANARY_SCRIPTURE_BIB_EV' in sc_dump
    assert 'CANARY_SCRIPTURE_LOC_EV' in sc_dump

    # Agent read bounds scripture_credit.event and source_bibliography evidence within the shared 180-char cap.
    agent_read = _run_json(
        monkeypatch,
        capsys,
        root,
        ['read', local_pid],
        env={'LIBRARY_AGENT_NAME': 'Codex'},
    )
    agent_dump = json.dumps(agent_read)
    assert 'CANARY_SCRIPTURE_BIB_EV' not in agent_dump
    assert 'CANARY_SCRIPTURE_LOC_EV' not in agent_dump


def test_non_selection_block_verification_independent_wr_preview_and_single_pass_selections(
    synth_library, monkeypatch, capsys
):
    from book_library import agent_checkpoint as ac_mod
    from book_library.agent_checkpoint import AgentCheckpoint
    from book_library.work_record.models import Actor

    root = synth_library['root']
    lib = synth_library['lib']
    ext_wid = synth_library['ext_work_id']
    ext_pid = synth_library['ext_passage_id']
    ext_uid = synth_library['ext_unit_id']

    course = lib.create_course(
        term='Spring 2027',
        title='Block Verification Seminar',
        ai_policy_restrictions={'max_excerpt_blocks': 1},
    )
    proj = lib.create_project(title='Block Verification Essay', course_id=course['id'], work_record_enabled=True)
    pid = proj['id']

    # 1. Non-selection quotations under max_excerpt_blocks=1 (no char cap):
    # multi-block and unverified quotations are withheld; verified single-block quotation is allowed and charged.
    ext_read = lib.read(ext_pid, context=0, max_chars=8000)
    paras = ext_read['passage']['text'].split('\n\n')
    assert len(paras) >= 3
    one_block_q = paras[1][:90]
    two_block_q = paras[0] + '\n\n' + paras[1]
    fake_three_para_q = 'First fabricated para.\n\nSecond fabricated para.\n\nThird fabricated para.'

    lib.record_usage({
        'id': 'use_non_sel_multi',
        'kind': 'used',
        'work_id': ext_wid,
        'passage_id': ext_pid,
        'project_id': pid,
        'quotation': two_block_q,
        'evidence': 'Two-block passage quote.',
    })
    lib.record_usage({
        'id': 'use_non_sel_fake',
        'kind': 'used',
        'work_id': ext_wid,
        'passage_id': ext_pid,
        'project_id': pid,
        'quotation': fake_three_para_q,
        'evidence': 'Unverified quote.',
    })
    lib.record_usage({
        'id': 'use_non_sel_ok1',
        'kind': 'used',
        'work_id': ext_wid,
        'passage_id': ext_pid,
        'project_id': pid,
        'quotation': one_block_q,
        'evidence': 'Verified 1-block quote.',
    })
    lib.record_usage({
        'id': 'use_non_sel_ok2',
        'kind': 'used',
        'work_id': ext_wid,
        'passage_id': ext_pid,
        'project_id': pid,
        'quotation': paras[2][:80],
        'evidence': 'Second 1-block quote after budget spent.',
    })

    agent_env = {'LIBRARY_AGENT_NAME': 'Codex', 'LIBRARY_PROJECT': pid}
    usage_list = _run_json(monkeypatch, capsys, root, ['usage', 'list', '--project', pid], env=agent_env)
    by_id = {u['id']: u for u in usage_list}
    assert by_id['use_non_sel_multi']['quotation'] == ''
    assert by_id['use_non_sel_fake']['quotation'] == ''
    # Exactly ONE of the verified single-block quotations survives (cumulative max_excerpt_blocks=1).
    kept_non_sel = [by_id[k]['quotation'] for k in ('use_non_sel_ok1', 'use_non_sel_ok2') if by_id[k]['quotation']]
    assert len(kept_non_sel) == 1

    wr_show = _run_json(monkeypatch, capsys, root, ['work-record', 'show', pid], env=agent_env)
    wr_quotes = [
        (e.get('details') or {}).get('quotation')
        for e in wr_show['entries']
        if (e.get('details') or {}).get('quotation')
    ]
    assert len(wr_quotes) == 1
    assert 'First fabricated para.' not in json.dumps(wr_show)

    # 2. Attached work_record_entry.details.quotation preview (<= 500 chars) is clipped independently
    # and NEVER expanded to block 0's full length (> 500 chars) under max_excerpt_blocks=1.
    ext_blocks = [
        b
        for b in lib.read_unit(ext_uid)['blocks']
        if not b.get('is_boilerplate') and b.get('kind') != 'pagebreak' and str(b.get('text') or '').strip()
    ]
    long_b0_idx = next(i for i, b in enumerate(ext_blocks[:-1]) if len(b['text']) > 510)
    b0, b1 = ext_blocks[long_b0_idx], ext_blocks[long_b0_idx + 1]
    assert len(b0['text']) > 510
    long_sel = lib.create_selection(
        ext_uid,
        [
            {'block_id': b0['id'], 'start': 0, 'end': len(b0['text'])},
            {'block_id': b1['id'], 'start': 0, 'end': len(b1['text'])},
        ],
    )
    rec_out = _run_json(
        monkeypatch,
        capsys,
        root,
        [
            'usage',
            'record',
            '--event',
            json.dumps({
                'kind': 'inspected',
                'target_scope': 'selection',
                'target_id': long_sel['id'],
                'evidence': 'Preview check.',
            }),
        ],
        env=agent_env,
    )
    assert rec_out['quotation'] == b0['text']
    wr_echo_q = rec_out['work_record_entry']['details']['quotation']
    assert len(wr_echo_q) <= 500
    assert len(wr_echo_q) < len(b0['text'])

    # 3. Single-pass selections.jsonl loading (no O(N) rescans) and zero-read short-circuit when blocks_remaining=0.
    proj_perf = lib.create_project(title='Single Pass Perf', course_id=course['id'], work_record_enabled=True)
    pid_perf = proj_perf['id']
    for idx in range(6):
        lib.record_target_usage(
            'selection',
            long_sel['id'],
            {'kind': 'selected', 'project_id': pid_perf, 'evidence': f'Row {idx}.'},
        )

    read_calls = {'n': 0}
    orig_read_strict = ac_mod.read_strict_text

    def counted_read_strict(path, label, *args, **kwargs):
        if Path(path).name == 'selections.jsonl':
            read_calls['n'] += 1
        return orig_read_strict(path, label, *args, **kwargs)

    monkeypatch.setattr(ac_mod, 'read_strict_text', counted_read_strict)

    cp_perf = AgentCheckpoint(lib, actor=Actor.agent('Codex'), project=lib.project(pid_perf))
    read_calls['n'] = 0
    cp_perf.apply_usage_list_bounds(lib.usage(limit=50, project_id=pid_perf))
    assert read_calls['n'] == 1, f'Expected 1 selections.jsonl read across 6 usage rows, got {read_calls["n"]}'

    read_calls['n'] = 0
    _run_json(
        monkeypatch,
        capsys,
        root,
        ['project', 'show', pid_perf],
        env={'LIBRARY_AGENT_NAME': 'Codex', 'LIBRARY_PROJECT': pid_perf},
    )
    assert read_calls['n'] == 1, f'Expected 1 selections.jsonl read across project show, got {read_calls["n"]}'

    read_calls['n'] = 0
    q_zero, ranges_zero, clipped_zero, blocks_zero = cp_perf._bound_selection_quotation_by_blocks(
        quotation='anything',
        selection_id=long_sel['id'],
        expected_work_id=ext_wid,
        max_blocks=0,
    )
    assert read_calls['n'] == 0
    assert (q_zero, ranges_zero, clipped_zero, blocks_zero) == ('', [], True, 0)


def test_mixed_citation_top_level_excerpt_cleared_and_curation_provenance_fails_closed(
    synth_library, monkeypatch, capsys
):
    from book_library.agent_checkpoint import AgentCheckpoint
    from book_library.work_record.models import Actor

    root = synth_library['root']
    lib = synth_library['lib']
    local_wid = synth_library['local_work_id']
    local_pid = synth_library['local_passage_id']

    reading = lib.read(local_pid, context=0, max_chars=8000)
    selected_blocks = [
        b for b in reading['blocks'] if b.get('selected') and str(b.get('text') or '').strip()
    ]
    assert len(selected_blocks) >= 4
    seg1_note = ('Unverified provenance canary note one. ' * 6) + 'CANARY_UNVERIFIED_SEG_NOTE'
    seg2_note = ('Second component note two. ' * 6) + 'CANARY_SEG2_MIXED_NOTE'
    lib.annotate(
        local_pid,
        {
            'field': 'segments',
            'value': [
                {
                    'first_block_id': selected_blocks[0]['id'],
                    'last_block_id': selected_blocks[1]['id'],
                    'text_type': 'commentary',
                    'attribution': 'Clara Vance',
                    'bibliography': {'type': 'chapter', 'title': 'Harbor Optics'},
                    'notes': seg1_note,
                },
                {
                    'first_block_id': selected_blocks[2]['id'],
                    'last_block_id': selected_blocks[-1]['id'],
                    'text_type': 'commentary',
                    'attribution': 'Harbor Editor',
                    'bibliography': {'type': 'chapter', 'title': 'Harbor Regulators'},
                    'notes': seg2_note,
                },
            ],
            'evidence': 'Mixed citation segments for top-level excerpt test.',
            'origin': 'user',
            'status': 'confirmed',
        },
    )
    lib.sync(semantic=False)

    # First prove non-vacuity: human mixed cite has top-level excerpt copied from component_citations[0].
    # First prove non-vacuity: human mixed cite has top-level excerpt copied from component_citations[0]
    # and does NOT expose internal warning provenance keys.
    human_cite = _run_json(monkeypatch, capsys, root, ['cite', local_pid])
    assert human_cite.get('excerpt')
    assert selected_blocks[1]['text'][:25] in human_cite['excerpt']
    assert '_segment_warning_notes' not in human_cite
    assert all('_segment_warning_notes' not in c for c in human_cite['component_citations'])

    # 1. Under max_excerpt_blocks=1 (generous chars), component_citations[0] spans 2 blocks -> cleared,
    # AND top-level result['excerpt'] MUST also be cleared (no leak of component 0's 2-block excerpt).
    lib.configure_agent_policy(local_only_max_excerpt_chars=4000, local_only_max_blocks=1)
    agent_cite = _run_json(
        monkeypatch,
        capsys,
        root,
        ['cite', local_pid],
        env={'LIBRARY_AGENT_NAME': 'Codex'},
    )
    assert agent_cite['component_citations'][0]['excerpt'] == ''
    assert agent_cite['component_citations'][1]['excerpt'] == ''
    assert agent_cite.get('excerpt', '') == ''
    assert selected_blocks[1]['text'][:25] not in json.dumps(agent_cite)
    assert '_segment_warning_notes' not in json.dumps(agent_cite)

    # 2. Producer-side snapshot provenance survives curation.jsonl deletion, AND fallback without
    # producer provenance fails closed on missing/malformed curation.jsonl (rejecting even notes
    # starting with 'Catalog ' or 'Conflicting ' — exact static diagnostic messages only!).
    curation_path = lib.state / 'curation.jsonl'
    curation_backup = curation_path.read_text(encoding='utf-8')
    raw_with_prov = lib.cite(local_pid, _include_warning_provenance=True)
    raw_without_prov = lib.cite(local_pid)
    # Inject a prefix-spoofed segment note into raw_without_prov to prove loose prefixes never bypass.
    raw_without_prov['component_citations'][0]['warnings'].append('Catalog note spoofed prefix CANARY_SPOOF_CATALOG')
    raw_without_prov['component_citations'][1]['warnings'].append('Conflicting note spoofed prefix CANARY_SPOOF_CONFLICT')

    cp = AgentCheckpoint(lib, actor=Actor.agent('Codex'))
    policy = cp.resolve_source_policy(local_wid)

    try:
        # 2a. Delete curation.jsonl after cite(): producer provenance still strips exact notes + internal key.
        curation_path.unlink()
        bounded_prov = cp.apply_cite_bounds(raw_with_prov, policy, max_chars_override=0, passage_id=local_pid)
        assert 'CANARY_UNVERIFIED_SEG_NOTE' not in json.dumps(bounded_prov)
        assert 'CANARY_SEG2_MIXED_NOTE' not in json.dumps(bounded_prov)
        assert '_segment_warning_notes' not in json.dumps(bounded_prov)

        # 2b. Missing curation.jsonl without producer provenance is treated as UNVERIFIED (fail closed),
        # stripping both real segment notes AND loose-prefix spoofed notes while preserving exact static warnings
        # (including service.py contributor/limitation diagnostics, but never spoofed notes sharing their prefix).
        raw_without_prov['component_citations'][0]['warnings'].append(
            'Section contributor requires verification; the named people edit the volume.'
        )
        raw_without_prov['component_citations'][0]['warnings'].append(
            'Section contributor requires verification; spoofed note CANARY_SPOOF_SECTION_CONTRIB'
        )
        notes_missing, ok_missing = cp._passage_segment_notes(local_pid)
        assert ok_missing is False
        assert notes_missing == set()
        bounded_missing = cp.apply_cite_bounds(raw_without_prov, policy, max_chars_override=0, passage_id=local_pid)
        missing_dump = json.dumps(bounded_missing)
        assert 'CANARY_UNVERIFIED_SEG_NOTE' not in missing_dump
        assert 'CANARY_SEG2_MIXED_NOTE' not in missing_dump
        assert 'CANARY_SPOOF_CATALOG' not in missing_dump
        assert 'CANARY_SPOOF_CONFLICT' not in missing_dump
        assert 'CANARY_SPOOF_SECTION_CONTRIB' not in missing_dump
        assert 'Section contributor requires verification; the named people edit the volume.' in (
            bounded_missing['component_citations'][0]['warnings']
        )
        assert any('separately credited' in str(w) for w in bounded_missing.get('warnings', []))

        # 2c. Checkpoint-appended bounding diagnostics are excluded from _cite_body_chars() even when
        # curation provenance is unverified (and do not inflate search context_budget['used_chars']).
        assert (
            AgentCheckpoint._cite_body_chars(
                bounded_missing,
                segment_notes=set(),
                provenance_verified=False,
                ignored_warnings=AgentCheckpoint._checkpoint_cite_warnings(policy.bound_reason),
            )
            == 0
        )

        # 2d. Malformed JSON line AND torn invalid raw UTF-8 bytes in curation.jsonl both return (set(), False)
        # cleanly without raising PolicyConfigurationError.
        curation_path.write_text(curation_backup + '{malformed json line\n', encoding='utf-8')
        notes_corrupt, ok_corrupt = cp._passage_segment_notes(local_pid)
        assert ok_corrupt is False
        assert notes_corrupt == set()

        curation_path.write_bytes(curation_backup.encode('utf-8') + b'\xff\xfe\x00invalid-utf8\n')
        notes_bad_utf8, ok_bad_utf8 = cp._passage_segment_notes(local_pid)
        assert ok_bad_utf8 is False
        assert notes_bad_utf8 == set()
        bounded_bad_utf8 = cp.apply_cite_bounds(raw_without_prov, policy, max_chars_override=0, passage_id=local_pid)
        assert 'CANARY_UNVERIFIED_SEG_NOTE' not in json.dumps(bounded_bad_utf8)
    finally:
        curation_path.write_text(curation_backup, encoding='utf-8')

    # Once curation.jsonl is restored on the SAME checkpoint instance, strict parsing verifies cleanly.
    notes_recovered, ok_recovered = cp._passage_segment_notes(local_pid)
    assert ok_recovered is True
    assert seg1_note in notes_recovered


def test_usage_distinct_block_union_historical_passage_fallback_and_lazy_selection_cache(
    synth_library, monkeypatch, capsys
):
    from book_library import agent_checkpoint as ac_mod
    from book_library import passage_history
    from book_library.agent_checkpoint import AgentCheckpoint
    from book_library.storage import open_sqlite
    from book_library.work_record.models import Actor

    root = synth_library['root']
    lib = synth_library['lib']
    ext_wid = synth_library['ext_work_id']
    ext_pid = synth_library['ext_passage_id']

    ext_read = lib.read(ext_pid, context=0, max_chars=8000)
    paras = ext_read['passage']['text'].split('\n\n')
    assert len(paras) >= 3
    p0_quote = paras[0]
    p1_quote = paras[1][:80]

    # 1. Distinct-block union across event['quotation'] and attached work_record_entry.details.quotation.
    course_b1 = lib.create_course(
        term='Spring 2027',
        title='Union Block 1 Seminar',
        ai_policy_restrictions={'max_excerpt_blocks': 1},
    )
    proj_b1 = lib.create_project(title='Union Block 1 Essay', course_id=course_b1['id'])
    cp_b1 = AgentCheckpoint(lib, actor=Actor.agent('Codex'), project=lib.project(proj_b1['id']))

    disjoint_event = {
        'id': 'use_disjoint_1',
        'kind': 'used',
        'work_id': ext_wid,
        'passage_id': ext_pid,
        'quotation': p0_quote,
        'work_record_entry': {
            'entry_id': 'wre_disjoint_1',
            'summary': 'Disjoint quote',
            'details': {'work_id': ext_wid, 'passage_id': ext_pid, 'quotation': p1_quote},
        },
    }
    blocks_b1: dict[str, int] = {}
    res_b1 = cp_b1.apply_usage_record_bounds(disjoint_event, work_id=ext_wid, work_used_blocks=blocks_b1)
    assert res_b1['quotation'] == p0_quote
    assert res_b1['work_record_entry']['details']['quotation'] == ''
    assert blocks_b1[ext_wid] == 1

    # Under max_excerpt_blocks=2, both disjoint blocks fit AND charge 2 blocks (not 1).
    course_b2 = lib.create_course(
        term='Spring 2027',
        title='Union Block 2 Seminar',
        ai_policy_restrictions={'max_excerpt_blocks': 2},
    )
    proj_b2 = lib.create_project(title='Union Block 2 Essay', course_id=course_b2['id'])
    cp_b2 = AgentCheckpoint(lib, actor=Actor.agent('Codex'), project=lib.project(proj_b2['id']))
    blocks_b2: dict[str, int] = {}
    res_b2 = cp_b2.apply_usage_record_bounds(disjoint_event, work_id=ext_wid, work_used_blocks=blocks_b2)
    assert res_b2['quotation'] == p0_quote
    assert res_b2['work_record_entry']['details']['quotation'] == p1_quote
    assert blocks_b2[ext_wid] == 2

    # When wr_details['quotation'] IS a truncated prefix of event['quotation'], both survive under max=1 (cost 1).
    prefix_event = {
        'id': 'use_prefix_1',
        'kind': 'used',
        'work_id': ext_wid,
        'passage_id': ext_pid,
        'quotation': p1_quote,
        'work_record_entry': {
            'entry_id': 'wre_prefix_1',
            'summary': 'Prefix quote',
            'details': {'work_id': ext_wid, 'passage_id': ext_pid, 'quotation': p1_quote[:30] + '…'},
        },
    }
    blocks_pref: dict[str, int] = {}
    res_pref = cp_b1.apply_usage_record_bounds(prefix_event, work_id=ext_wid, work_used_blocks=blocks_pref)
    assert res_pref['quotation'] == p1_quote
    assert res_pref['work_record_entry']['details']['quotation'] == p1_quote[:30] + '…'
    assert blocks_pref[ext_wid] == 1

    # Order-independent worst-case block union for ambiguous repeated phrases:
    # 'lantern' occurs in BOTH paras[1] and paras[2]; pairing unique paras[1] quote with non-prefix 'lantern'
    # evaluates worst-case union {1} | {2} (size 2), withholding under max=1 and charging 2 under max=2.
    assert 'lantern' in paras[1] and 'lantern' in paras[2]
    ambiguous_event = {
        'id': 'use_ambig_1',
        'kind': 'used',
        'work_id': ext_wid,
        'passage_id': ext_pid,
        'quotation': paras[1][:60],
        'work_record_entry': {
            'entry_id': 'wre_ambig_1',
            'summary': 'Ambiguous quote',
            'details': {'work_id': ext_wid, 'passage_id': ext_pid, 'quotation': 'lantern'},
        },
    }
    blocks_amb1: dict[str, int] = {}
    res_amb1 = cp_b1.apply_usage_record_bounds(ambiguous_event, work_id=ext_wid, work_used_blocks=blocks_amb1)
    assert res_amb1['quotation'] == paras[1][:60]
    assert res_amb1['work_record_entry']['details']['quotation'] == ''
    assert blocks_amb1[ext_wid] == 1

    blocks_amb2: dict[str, int] = {}
    res_amb2 = cp_b2.apply_usage_record_bounds(ambiguous_event, work_id=ext_wid, work_used_blocks=blocks_amb2)
    assert res_amb2['quotation'] == paras[1][:60]
    assert res_amb2['work_record_entry']['details']['quotation'] == 'lantern'
    assert blocks_amb2[ext_wid] == 2

    # Direct equivalence & early-exit check for O((|A|+|B|) log |B|) _worst_block_span_union.
    sample_a = [(0, 2), (5, 7), (10, 11), (18, 20)]
    sample_b = [(1, 3), (4, 6), (10, 12), (25, 26)]
    brute_max = max(AgentCheckpoint._block_span_union_size(a, b) for a in sample_a for b in sample_b)
    assert AgentCheckpoint._worst_block_span_union(sample_a, sample_b, limit=10) == brute_max
    assert AgentCheckpoint._worst_block_span_union(sample_a, sample_b, limit=brute_max - 1) is None
    many_a = [(i * 3, i * 3 + 1) for i in range(400)]
    many_b = [(i * 3 + 1, i * 3 + 2) for i in range(400)]
    assert AgentCheckpoint._worst_block_span_union(many_a, many_b, limit=2) == 2
    assert AgentCheckpoint._worst_block_span_union(many_a, many_b, limit=1) is None

    # 2. Historical passage fallback: a retired passage present only in passage-history.sqlite3
    # still verifies valid single-block quotations and rejects multi-block quotations.
    passage_history.snapshot(lib, work_ids={ext_wid})
    hist_path = lib.state / 'passage-history.sqlite3'
    retired_pid = 'passage_retired_hist_verify_01'
    with open_sqlite(hist_path) as hdb:
        row = hdb.execute('SELECT work_id, data FROM extents WHERE id=?', (ext_pid,)).fetchone()
        assert row is not None
        rec = json.loads(row[1])
        rec['passage']['id'] = retired_pid
        hdb.execute(
            'INSERT OR REPLACE INTO extents(id, work_id, data) VALUES(?, ?, ?)',
            (retired_pid, row[0], json.dumps(rec, ensure_ascii=False)),
        )
    hist_ok = cp_b1.apply_usage_record_bounds(
        {'id': 'use_hist_ok', 'kind': 'used', 'work_id': ext_wid, 'passage_id': retired_pid, 'quotation': p1_quote},
        work_id=ext_wid,
    )
    assert hist_ok['quotation'] == p1_quote
    hist_multi = cp_b1.apply_usage_record_bounds(
        {
            'id': 'use_hist_multi',
            'kind': 'used',
            'work_id': ext_wid,
            'passage_id': retired_pid,
            'quotation': paras[0] + '\n\n' + paras[1],
        },
        work_id=ext_wid,
    )
    assert hist_multi['quotation'] == ''

    # 3. Single-ID lazy selection memo streams physical lines via open_strict_lines and stops at
    # the matching row (surviving invalid raw UTF-8 bytes appended AFTER saved_single without reading them!).
    ext_uid = synth_library['ext_unit_id']
    sel_blocks = [
        b
        for b in lib.read_unit(ext_uid)['blocks']
        if not b.get('is_boilerplate') and b.get('kind') != 'pagebreak' and str(b.get('text') or '').strip()
    ]
    saved_single = lib.create_selection(
        ext_uid,
        [{'block_id': sel_blocks[0]['id'], 'start': 0, 'end': len(sel_blocks[0]['text'])}],
    )
    sel_path = lib.state / 'selections.jsonl'
    # Append invalid raw UTF-8 bytes AFTER saved_single; streaming lookup stops at saved_single and succeeds!
    sel_path.write_bytes(
        sel_path.read_bytes().rstrip(b'\n') + b'\n\xff\xfeinvalid-raw-utf8-after-match\n',
    )
    full_map_calls = {'n': 0}
    orig_load_map = ac_mod._load_selection_records_map

    def counted_load_map(target_lib):
        full_map_calls['n'] += 1
        return orig_load_map(target_lib)

    with monkeypatch.context() as mp:
        mp.setattr(ac_mod, '_load_selection_records_map', counted_load_map)
        bounded_single_sel = cp_b1.apply_selection_bounds(
            {
                **saved_single,
                'work_record_entry': {
                    'entry_id': 'wre_single_memo',
                    'summary': 'Saved selection',
                    'details': {'work_id': ext_wid, 'selection_id': saved_single['id'], 'quotation': saved_single['quotation']},
                },
            },
            cp_b1.resolve_source_policy(ext_wid),
        )
    assert full_map_calls['n'] == 0
    assert bounded_single_sel['quotation'] == saved_single['quotation']

    # 4. Lazy selection cache: persist a real selection-tagged usage row on open_proj BEFORE corrupting
    # selections.jsonl, then confirm apply_usage_list_bounds, exhausted rows, AND non-vacuous project show
    # all succeed with 0 selections.jsonl reads (across both read_strict_text and open_strict_lines).
    open_proj = lib.create_project(title='Open Unrestricted Listing', work_record_enabled=True)
    lib.record_usage({
        'id': 'use_open_sel_persisted',
        'kind': 'used',
        'work_id': ext_wid,
        'project_id': open_proj['id'],
        'selection_id': saved_single['id'],
        'target_scope': 'selection',
        'target_id': saved_single['id'],
        'quotation': 'Unrestricted persisted external quote.',
        'evidence': 'Persisted selection-tagged usage row.',
    })
    sel_path.write_text('{corrupt unrelated json line\n', encoding='utf-8')
    read_calls = {'n': 0}
    orig_read_strict = ac_mod.read_strict_text
    orig_open_lines = ac_mod.open_strict_lines

    def counted_read(path, label, *args, **kwargs):
        if Path(path).name == 'selections.jsonl':
            read_calls['n'] += 1
        return orig_read_strict(path, label, *args, **kwargs)

    def counted_open_lines(path, label, *args, **kwargs):
        if Path(path).name == 'selections.jsonl':
            read_calls['n'] += 1
        return orig_open_lines(path, label, *args, **kwargs)

    monkeypatch.setattr(ac_mod, 'read_strict_text', counted_read)
    monkeypatch.setattr(ac_mod, 'open_strict_lines', counted_open_lines)

    cp_open = AgentCheckpoint(lib, actor=Actor.agent('Codex'), project=lib.project(open_proj['id']))
    open_items = lib.usage(limit=50, project_id=open_proj['id'])
    assert any(item['id'] == 'use_open_sel_persisted' for item in open_items)
    listed_open = cp_open.apply_usage_list_bounds(open_items)
    assert read_calls['n'] == 0
    assert listed_open[0]['quotation'] == 'Unrestricted persisted external quote.'

    # Exhausted bounded row also performs 0 selections.jsonl reads and returns quotation == ''.
    listed_exhausted = cp_b1.apply_usage_list_bounds(open_items, work_used_blocks={ext_wid: 1})
    assert read_calls['n'] == 0
    assert listed_exhausted[0]['quotation'] == ''

    # Non-vacuous project show: persisted selection-tagged usage row IS returned with 0 selections.jsonl reads.
    proj_show = _run_json(
        monkeypatch,
        capsys,
        root,
        ['project', 'show', open_proj['id']],
        env={'LIBRARY_AGENT_NAME': 'Codex', 'LIBRARY_PROJECT': open_proj['id']},
    )
    assert proj_show['id'] == open_proj['id']
    assert any(u['id'] == 'use_open_sel_persisted' for u in proj_show['usage_entries'])
    assert read_calls['n'] == 0


def test_correction_show_and_preview_bound_saved_notes_drafts_items_recommendations_and_target_preview(
    synth_library, monkeypatch, capsys
):
    """Saved notes, draft changes, review items, recommendations, target preview, and preview diffs share one budget."""
    from book_library.agent_checkpoint import AgentCheckpoint
    from book_library.work_record import Actor

    lib = synth_library['lib']
    root = synth_library['root']
    local_wid = synth_library['local_work_id']
    ext_wid = synth_library['ext_work_id']

    long_saved_note = ('SAVED_NOTE_QUOTE ' + ('alpha beta gamma delta epsilon ' * 14)).strip()
    long_saved_ev = ('SAVED_NOTE_EVIDENCE ' + ('zeta eta theta iota kappa ' * 10)).strip()
    long_loc_ev = ('BIB_LOCATOR_EVIDENCE ' + ('lambda mu nu xi omicron ' * 10)).strip()
    long_draft_note = ('DRAFT_NOTE_QUOTE ' + ('pi rho sigma tau upsilon ' * 14)).strip()
    long_draft_ev = ('DRAFT_NOTE_EVIDENCE ' + ('phi chi psi omega alpha ' * 10)).strip()
    long_sugg_note = ('SUGGESTED_NOTE_QUOTE ' + ('beta gamma delta epsilon zeta ' * 14)).strip()
    long_rationale = ('ITEM_RATIONALE_PROSE ' + ('eta theta iota kappa lambda ' * 10)).strip()

    # Save real editorial notes + bibliography locator evidence on the local_only work.
    lib.annotate(
        local_wid,
        {
            'field': 'notes',
            'value': long_saved_note,
            'evidence': long_saved_ev,
            'status': 'confirmed',
            'origin': 'user',
        },
    )
    lib.annotate(
        local_wid,
        {
            'field': 'bibliography',
            'value': {'locator': {'type': 'page', 'value': '12', 'evidence': long_loc_ev}},
            'evidence': 'Locator evidence check',
            'status': 'confirmed',
            'origin': 'user',
        },
    )

    # Create a real pending review draft on `notes`, plus stored suggestions/findings that populate items & recommendations.
    ctx = lib.review_context(local_wid)
    assert ctx['evidence'], 'Expected source evidence blocks on local_only work'
    body_blocks = [b for b in ctx['evidence'] if len(b.get('text') or '') >= 40]
    assert len(body_blocks) >= 1, 'Expected at least one long body evidence block on local_only work'
    first_block = body_blocks[0]
    second_block = body_blocks[1] if len(body_blocks) > 1 else ctx['evidence'][0]
    quote_from_block = first_block['text'][:180]
    quote_from_second = second_block['text'][:180]
    assert len(quote_from_block) >= 40

    lib.save_review_draft(
        local_wid,
        {'notes': {'value': long_draft_note, 'evidence': long_draft_ev, 'verified': False}},
        revision=ctx['revision'],
        expected_version=0,
    )
    draft_path = lib.state / 'reviews' / f'{local_wid}.json'
    draft_doc = json.loads(draft_path.read_text(encoding='utf-8'))
    draft_doc['suggestions'] = [
        {
            'id': 'prop_notes_1',
            'field': 'notes',
            'value': long_sugg_note,
            'rationale': long_rationale,
            'strength': 'likely',
            'stale': False,
            'evidence': [
                {'source_id': first_block['id'], 'quote': quote_from_block, 'read_url': first_block['read_url']},
                {'source_id': second_block['id'], 'quote': quote_from_second, 'read_url': second_block['read_url']},
            ],
            'reported_facts': [],
        }
    ]
    draft_path.write_text(json.dumps(draft_doc, ensure_ascii=False, indent=2), encoding='utf-8')

    # 1. Human mode `correction show` remains completely unchanged and exposes full saved note, draft, preview, items, and recs.
    human_show = _run_json(monkeypatch, capsys, root, ['correction', 'show', local_wid])
    assert 'bounded' not in human_show
    human_notes_field = next(f for f in human_show['fields'] if f['key'] == 'notes')
    assert human_notes_field['value'] == long_saved_note
    assert human_notes_field['evidence'] == long_saved_ev
    assert human_show['draft_changes']['notes']['value'] == long_draft_note
    assert human_show['draft_changes']['notes']['evidence'] == long_draft_ev
    assert human_show['target']['preview']
    assert human_show['target']['bibliography']['locator']['evidence'] == long_loc_ev
    notes_items = [it for it in human_show['items'] if it['field'] == 'notes']
    assert len(notes_items) == 1
    assert notes_items[0]['value'] == long_sugg_note
    assert any(ref.get('quote') == quote_from_block for ref in notes_items[0]['evidence'])
    notes_recs = [r for r in human_show['recommendations'] if 'notes' in r.get('fields', [])]
    assert len(notes_recs) == 1
    assert long_draft_note in notes_recs[0]['recommendation'] or long_sugg_note in notes_recs[0]['recommendation']
    rec_id = notes_recs[0]['id']

    # Human `correction preview` exposes full before/after editorial note values.
    human_prev = _run_json(
        monkeypatch,
        capsys,
        root,
        ['correction', 'preview', local_wid, '--item', rec_id],
    )
    assert 'bounded' not in human_prev
    human_note_diff = next(c for c in human_prev['changes'] if c['field'] == 'notes')
    assert human_note_diff['before'] == long_saved_note
    assert human_note_diff['after'] == long_sugg_note

    # 2a. Agent mode under tight cap (max_excerpt_chars=120, max_excerpt_blocks=2):
    # `evidence` consumes all 120 chars across the heading + first body block, so EVERY saved note,
    # draft note, item note/quote/reason, recommendation, target preview, and locator evidence is cleared.
    cap = 120
    tight_course = lib.create_course(
        term='Spring 2027',
        title='Tight Correction Bounds Course',
        ai_policy_restrictions={'max_excerpt_chars': cap, 'max_excerpt_blocks': 2},
    )
    tight_proj = lib.create_project(title='Tight Correction Bounds Essay', course_id=tight_course['id'])
    agent_env = {'LIBRARY_AGENT_NAME': 'Codex', 'LIBRARY_PROJECT': tight_proj['id']}

    def _total_correction_show_prose(payload: dict) -> int:
        total = 0
        for ev in payload.get('evidence') or []:
            if isinstance(ev, dict) and isinstance(ev.get('text'), str):
                total += len(ev['text'])
        tgt = payload.get('target') or {}
        if isinstance(tgt.get('preview'), str):
            total += len(tgt['preview'])
        for h in tgt.get('headings') or []:
            if isinstance(h, str):
                total += len(h)
        if isinstance(tgt.get('notes'), str):
            total += len(tgt['notes'])
        bib = tgt.get('bibliography') or {}
        if isinstance(bib.get('evidence'), str):
            total += len(bib['evidence'])
        if isinstance(bib.get('notes'), str):
            total += len(bib['notes'])
        if isinstance(bib.get('locator'), dict) and isinstance(bib['locator'].get('evidence'), str):
            total += len(bib['locator']['evidence'])
        if isinstance(payload.get('notes'), str):
            total += len(payload['notes'])
        for f in payload.get('fields') or []:
            if isinstance(f.get('evidence'), str):
                total += len(f['evidence'])
            if f.get('key') == 'notes' and isinstance(f.get('value'), str):
                total += len(f['value'])
        dc = payload.get('draft_changes')
        if isinstance(dc, dict):
            for fk, ch in dc.items():
                if isinstance(ch, dict):
                    if isinstance(ch.get('evidence'), str):
                        total += len(ch['evidence'])
                    if fk == 'notes':
                        for k in ('value', 'proposed', 'current', 'notes'):
                            if isinstance(ch.get(k), str):
                                total += len(ch[k])
        elif isinstance(dc, list):
            for ch in dc:
                if isinstance(ch, dict):
                    if isinstance(ch.get('evidence'), str):
                        total += len(ch['evidence'])
                    if (ch.get('field') or ch.get('key')) == 'notes':
                        for k in ('value', 'proposed', 'current', 'notes'):
                            if isinstance(ch.get(k), str):
                                total += len(ch[k])
        for it in payload.get('items') or []:
            if it.get('field') == 'notes' and isinstance(it.get('value'), str):
                total += len(it['value'])
            for r in it.get('reasons') or []:
                if isinstance(r, str):
                    total += len(r)
            ev_val = it.get('evidence')
            if isinstance(ev_val, str):
                total += len(ev_val)
            elif isinstance(ev_val, list):
                for ref in ev_val:
                    if isinstance(ref, str):
                        total += len(ref)
                    elif isinstance(ref, dict):
                        for pk in ('quote', 'summary', 'text', 'excerpt', 'evidence', 'notes'):
                            if isinstance(ref.get(pk), str):
                                total += len(ref[pk])
        for rec in payload.get('recommendations') or []:
            for rk in ('recommendation', 'reason', 'strength_reason', 'notes'):
                if isinstance(rec.get(rk), str):
                    total += len(rec[rk])
            for r in rec.get('reasons') or []:
                if isinstance(r, str):
                    total += len(r)
        return total

    agent_show = _run_json(
        monkeypatch,
        capsys,
        root,
        ['correction', 'show', local_wid],
        env=agent_env,
    )
    assert agent_show['bounded'] is True
    assert agent_show['max_excerpt_chars'] == cap
    assert agent_show['max_excerpt_blocks'] == 2
    assert sum(1 for ev in agent_show['evidence'] if ev.get('text')) == 2
    ev_len = sum(len(ev.get('text') or '') for ev in agent_show['evidence'])
    assert 0 < ev_len <= cap
    assert _total_correction_show_prose(agent_show) == ev_len
    assert _total_correction_show_prose(agent_show) <= cap
    assert agent_show['target']['preview'] == ''
    assert agent_show['target']['headings'] == []
    assert agent_show['target']['bibliography']['locator']['evidence'] == ''
    agent_notes_field = next(f for f in agent_show['fields'] if f['key'] == 'notes')
    assert agent_notes_field['value'] == ''
    assert agent_notes_field['evidence'] == ''
    assert agent_notes_field['status'] == 'confirmed'
    assert agent_notes_field['origin'] == 'user'
    assert agent_show['draft_changes']['notes']['value'] == ''
    assert agent_show['draft_changes']['notes']['evidence'] == ''
    assert agent_show['draft_changes']['notes']['verified'] is False
    agent_notes_item = next(it for it in agent_show['items'] if it['field'] == 'notes')
    assert agent_notes_item['value'] == ''
    assert agent_notes_item['reasons'] == []
    assert all((ref.get('quote') or '') == '' for ref in agent_notes_item['evidence'])
    agent_notes_rec = next(r for r in agent_show['recommendations'] if r['id'] == rec_id)
    assert agent_notes_rec['recommendation'] == ''
    assert agent_notes_rec['reason'] == ''
    assert agent_notes_rec['strength_reason'] == ''
    # Structural metadata stays intact.
    assert agent_show['target']['id'] == local_wid
    assert agent_show['target']['work_id'] == local_wid
    assert agent_notes_rec['fields'] == ['notes']

    # 2b. Single-block cap (max_excerpt_chars=120, max_excerpt_blocks=1):
    # `evidence[0]` is a short heading (< 120 chars), yet `target['preview']` MUST STILL be cleared
    # (cannot leak the 2nd body block!) and the remaining char budget is shared strictly <= 120.
    one_blk_course = lib.create_course(
        term='Spring 2027',
        title='Single Block Correction Course',
        ai_policy_restrictions={'max_excerpt_chars': cap, 'max_excerpt_blocks': 1},
    )
    one_blk_proj = lib.create_project(title='Single Block Correction Essay', course_id=one_blk_course['id'])
    one_blk_show = _run_json(
        monkeypatch,
        capsys,
        root,
        ['correction', 'show', local_wid],
        env={'LIBRARY_AGENT_NAME': 'Codex', 'LIBRARY_PROJECT': one_blk_proj['id']},
    )
    assert one_blk_show['bounded'] is True
    assert sum(1 for ev in one_blk_show['evidence'] if ev.get('text')) == 1
    assert one_blk_show['target']['preview'] == ''
    assert one_blk_show['target']['headings'] == []
    assert _total_correction_show_prose(one_blk_show) <= cap

    # 3. Agent `correction preview` bounds `before`/`after` note values within the same cap and refuses under forbid_reading.
    agent_prev = _run_json(
        monkeypatch,
        capsys,
        root,
        ['correction', 'preview', local_wid, '--item', rec_id],
        env=agent_env,
    )
    assert agent_prev['bounded'] is True
    agent_note_diff = next(c for c in agent_prev['changes'] if c['field'] == 'notes')
    assert len(agent_note_diff['before']) + len(agent_note_diff['after']) <= cap
    assert agent_note_diff['before'].endswith('…')
    assert agent_note_diff['after'] == ''

    no_read_course = lib.create_course(
        term='Spring 2027',
        title='No Read Preview Course',
        ai_policy_restrictions={'forbid_reading': True},
    )
    no_read_proj = lib.create_project(title='No Read Preview Essay', course_id=no_read_course['id'])
    err_prev_nr = _run_json(
        monkeypatch,
        capsys,
        root,
        ['correction', 'preview', local_wid, '--item', rec_id],
        env={'LIBRARY_AGENT_NAME': 'Codex', 'LIBRARY_PROJECT': no_read_proj['id']},
        expect_code=1,
    )
    assert err_prev_nr['code'] == 'policy_refused'
    assert err_prev_nr['policy_refusal']['rule'] == 'forbid_reading'

    # 4. Agent `correction set` on `notes` also returns a bounded refreshed `review` strictly within cap.
    set_res = _run_json(
        monkeypatch,
        capsys,
        root,
        [
            'correction',
            'set',
            local_wid,
            '--field',
            'notes',
            '--value',
            'UPDATED_DRAFT_NOTE ' + ('omega psi chi phi ' * 15),
            '--evidence',
            'UPDATED_DRAFT_EVIDENCE ' + ('upsilon tau sigma ' * 12),
            '--verified',
            'no',
        ],
        env=agent_env,
    )
    assert set_res['review']['bounded'] is True
    assert _total_correction_show_prose(set_res['review']) <= cap

    # 5. Partial-budget sharing when `evidence` is empty (tests partial clipping on `notes`, list-shaped `draft_changes`,
    # top-level `notes`, and `events`), PLUS block-only cap on an ai_allowed work.
    cp_tight = AgentCheckpoint(lib, actor=Actor.agent('Codex'), project=lib.project(tight_proj['id']))
    partial_raw = {
        'target': {
            'id': local_wid,
            'work_id': local_wid,
            'scope': 'work',
            'preview': '',
            'headings': [],
            'bibliography': {'locator': {'evidence': 'L' * 40}},
        },
        'notes': 'T' * 40,
        'evidence': [],
        'fields': [
            {'key': 'notes', 'value': 'N' * 200, 'evidence': 'E' * 20, 'status': 'confirmed', 'origin': 'user'},
        ],
        'draft_changes': [
            {'field': 'notes', 'value': 'D' * 200, 'proposed': 'P' * 200, 'current': 'C' * 200, 'evidence': 'X' * 50},
        ],
        'items': [
            {'id': 'it_1', 'field': 'notes', 'value': 'I' * 200, 'reasons': ['R' * 100], 'evidence': [{'source_id': 'b1', 'quote': 'Q' * 100}]},
        ],
        'recommendations': [
            {'id': 'rec_1', 'fields': ['notes'], 'recommendation': 'Use “' + ('M' * 200) + '”.', 'reason': 'Y' * 100, 'strength_reason': 'Z' * 100},
        ],
        'events': [
            {'field': 'notes', 'value': 'V' * 100, 'evidence': 'W' * 100},
        ],
    }
    bounded_partial = cp_tight.apply_correction_show_bounds(partial_raw)
    assert bounded_partial['bounded'] is True
    # 40 (locator.evidence) + 40 (top-level notes) + 20 (field evidence) + 20 (partial field notes value) == 120; rest exhausted.
    assert len(bounded_partial['fields'][0]['value']) == 20
    assert bounded_partial['fields'][0]['value'].endswith('…')
    assert bounded_partial['draft_changes'][0]['value'] == ''
    assert bounded_partial['draft_changes'][0]['proposed'] == ''
    assert bounded_partial['draft_changes'][0]['current'] == ''
    assert bounded_partial['draft_changes'][0]['evidence'] == ''
    assert bounded_partial['items'][0]['value'] == ''
    assert bounded_partial['items'][0]['reasons'] == []
    assert bounded_partial['items'][0]['evidence'][0]['quote'] == ''
    assert bounded_partial['recommendations'][0]['recommendation'] == ''
    assert bounded_partial['events'][0]['value'] == ''
    assert bounded_partial['events'][0]['evidence'] == ''
    assert _total_correction_show_prose(bounded_partial) == cap

    # Block-only policy cap (`max_excerpt_blocks=1`, `max_excerpt_chars=None`) on ai_allowed work blocks 2nd block
    # across evidence, target.preview, target.headings, and items[*].evidence quotes.
    block_only_course = lib.create_course(
        term='Spring 2027',
        title='Block Only Correction Course',
        ai_policy_restrictions={'max_excerpt_blocks': 1},
    )
    block_only_proj = lib.create_project(title='Block Only Correction Essay', course_id=block_only_course['id'])
    cp_block_only = AgentCheckpoint(lib, actor=Actor.agent('Codex'), project=lib.project(block_only_proj['id']))
    block_only_raw = {
        'target': {
            'id': ext_wid,
            'work_id': ext_wid,
            'scope': 'work',
            'block_count': 2,
            'preview': 'First block text Second block text',
            'headings': ['Heading 1', 'Heading 2'],
        },
        'evidence': [
            {'id': 'blk_a', 'in_target': True, 'text': 'First block text'},
            {'id': 'blk_b', 'in_target': True, 'text': 'Second block text'},
        ],
        'items': [
            {
                'id': 'it_blk',
                'field': 'title',
                'value': 'Title',
                'evidence': [
                    {'source_id': 'blk_a', 'quote': 'First block'},
                    {'source_id': 'blk_b', 'quote': 'Second block'},
                ],
            }
        ],
    }
    bounded_blk = cp_block_only.apply_correction_show_bounds(block_only_raw)
    assert bounded_blk['bounded'] is True
    assert bounded_blk['evidence'][0]['text'] == 'First block text'
    assert bounded_blk['evidence'][1]['text'] == ''
    assert bounded_blk['target']['preview'] == ''
    assert bounded_blk['target']['headings'] == []
    assert bounded_blk['items'][0]['evidence'][0]['quote'] == 'First block'
    assert bounded_blk['items'][0]['evidence'][1]['quote'] == ''


def test_agent_quotation_receipt_resolve_enforces_local_only_bounds_policy_and_unresolved_change(
    synth_library, monkeypatch, capsys
):
    from book_library.exact_index import work_shard_path
    from book_library.storage import open_sqlite

    root = synth_library['root']
    lib = synth_library['lib']
    tail = synth_library['local_tail']
    course = lib.create_course(term='Spring 2027', title='Receipt Policy Seminar')
    proj = lib.create_project(title='Receipt Policy Essay', course_id=course['id'])
    pid = proj['id']
    agent_env = {'LIBRARY_AGENT_NAME': 'codex', 'LIBRARY_PROJECT': pid}

    # 1. Resolving a pre-existing long local_only selection by receipt_id bounds returned prose & receipt.
    local_human = _run_json(
        monkeypatch,
        capsys,
        root,
        ['selection', synth_library['local_selection_id']],
    )
    local_receipt_id = local_human['receipt_id']
    assert local_receipt_id.startswith('receipt_')
    assert len(local_human['quotation']) > DEFAULT_LOCAL_ONLY_MAX_EXCERPT_CHARS
    omitted_suffix = local_human['quotation'][DEFAULT_LOCAL_ONLY_MAX_EXCERPT_CHARS + 20:]
    assert omitted_suffix

    resolved_agent = _run_json(
        monkeypatch,
        capsys,
        root,
        ['selection', 'resolve', local_receipt_id],
        env=agent_env,
    )
    assert resolved_agent['bounded'] is True
    assert resolved_agent['resolved'] is True
    assert resolved_agent['receipt_id'] == local_receipt_id
    assert resolved_agent['quotation_sha256'] == local_human['quotation_sha256']
    assert len(resolved_agent['quotation']) <= DEFAULT_LOCAL_ONLY_MAX_EXCERPT_CHARS
    assert omitted_suffix not in json.dumps(resolved_agent)

    # 2. Project AI policy `forbid_reading` refuses `selection resolve`.
    forbidden_course = lib.create_course(
        term='Spring 2027',
        title='No Reading Policy',
        ai_policy_restrictions={'forbid_reading': True},
    )
    forbidden_proj = lib.create_project(title='Locked Paper', course_id=forbidden_course['id'])
    refused = _run_json(
        monkeypatch,
        capsys,
        root,
        ['selection', 'resolve', local_receipt_id],
        env={'LIBRARY_AGENT_NAME': 'codex', 'LIBRARY_PROJECT': forbidden_proj['id']},
        expect_code=1,
    )
    assert refused['code'] == 'policy_refused'
    assert refused['policy_refusal']['rule'] == 'forbid_reading'

    # 3. Source change leaves receipt explicitly unresolved in agent mode while still bounding prose.
    with open_sqlite(work_shard_path(lib, synth_library['local_work_id'])) as db:
        first_bid = local_human['source_ranges'][0]['block_id']
        changed_text = 'Modified text replacing original paragraph.'
        db.execute('UPDATE blocks SET text=? WHERE id=?', (changed_text, first_bid))

    unresolved_agent = _run_json(
        monkeypatch,
        capsys,
        root,
        ['selection', 'resolve', local_receipt_id],
        env=agent_env,
    )
    assert unresolved_agent['bounded'] is True
    assert unresolved_agent['resolved'] is False
    assert unresolved_agent['status'] == 'unresolved'
    assert unresolved_agent['unresolved_reason'] in {'anchors_changed', 'coordinates_invalid'}
    assert tail not in json.dumps(unresolved_agent)


def test_agent_selection_resolve_canonical_policy_lookup_and_all_bounded_evidence_copies(
    synth_library, monkeypatch, capsys
):
    import copy
    from book_library.agent_checkpoint import Actor, AgentCheckpoint, lookup_receipt_work_id

    root = synth_library['root']
    lib = synth_library['lib']
    ext_sel_id = synth_library['ext_selection_id']
    local_sel_id = synth_library['local_selection_id']
    local_wid = synth_library['local_work_id']

    course = lib.create_course(term='Spring 2027', title='Receipt Bounds Audit')
    proj = lib.create_project(title='Receipt Bounds Essay', course_id=course['id'])
    agent_env = {'LIBRARY_AGENT_NAME': 'codex', 'LIBRARY_PROJECT': proj['id']}

    # 1. Bounded CLI `selection` payload round-trips cleanly through `selection resolve --file`.
    bounded_sel = _run_json(
        monkeypatch,
        capsys,
        root,
        ['selection', local_sel_id],
        env=agent_env,
    )
    assert bounded_sel['bounded'] is True
    bounded_file = root / 'bounded_sel.json'
    bounded_file.write_text(json.dumps(bounded_sel), encoding='utf-8')
    resolved_from_bounded = _run_json(
        monkeypatch,
        capsys,
        root,
        ['selection', 'resolve', '--file', str(bounded_file)],
        env=agent_env,
    )
    assert resolved_from_bounded['resolved'] is True
    assert resolved_from_bounded['bounded'] is True

    # 2. Precedence on wrapped payload matches resolver: nested `selection_id` wins over outer `id` / `receipt_id`.
    local_human = _run_json(monkeypatch, capsys, root, ['selection', local_sel_id])
    mixed_payload = {
        'id': ext_sel_id,
        'work_id': synth_library['ext_work_id'],
        'quotation_receipt': {
            **copy.deepcopy(local_human['quotation_receipt']),
        },
    }
    assert lookup_receipt_work_id(lib, mixed_payload) == local_wid
    mixed_file = root / 'mixed_sel.json'
    mixed_file.write_text(json.dumps(mixed_payload), encoding='utf-8')
    resolved_mixed = _run_json(
        monkeypatch,
        capsys,
        root,
        ['selection', 'resolve', '--file', str(mixed_file)],
        env=agent_env,
    )
    assert resolved_mixed['bounded'] is True
    assert resolved_mixed['work_id'] == local_wid
    assert resolved_mixed['resolved'] is False
    assert resolved_mixed['unresolved_reason'] == 'receipt_mismatch'

    # Preliminary/returned work_id disagreement fails closed in agent mode.
    with monkeypatch.context() as mp:
        mp.setattr(
            'book_library.agent_checkpoint.lookup_receipt_work_id',
            lambda _lib, _receipt: synth_library['ext_work_id'],
        )
        disagreed = _run_json(
            monkeypatch,
            capsys,
            root,
            ['selection', 'resolve', local_sel_id],
            env=agent_env,
            expect_code=1,
        )
    assert disagreed['code'] == 'policy_state_error'

    # 3. `apply_selection_bounds` clips top-level `citation_locator`, `component_locators`,
    #    `locator_warnings`, and non-static `warnings` alongside `locator` and `quotation_receipt`.
    cp = AgentCheckpoint(lib, actor=Actor.agent('codex'), project=lib.project(proj['id']))
    local_policy = cp.resolve_source_policy(local_wid)
    secret_ev = 'Curated secret folio note ' + ('z' * 500)
    secret_warn = 'Segment notes on chapter 1: ' + ('w' * 500)
    synthetic_raw = {
        **copy.deepcopy(local_human),
        'locator': {'type': 'page', 'value': '12', 'verified': True, 'evidence': secret_ev},
        'citation_locator': {'type': 'page', 'value': '12', 'verified': True, 'evidence': secret_ev},
        'component_locators': [
            {
                'metadata_scope': 'segment',
                'text_type': 'prose',
                'attribution': 'Author',
                'locator_verified': True,
                'locator': {'type': 'page', 'value': '12', 'verified': True, 'evidence': secret_ev},
                'source_ranges': copy.deepcopy(local_human['source_ranges']),
            }
        ],
        'locator_warnings': [secret_warn],
        'warnings': [secret_warn],
        'quotation_receipt': {
            **copy.deepcopy(local_human['quotation_receipt']),
            'locator': {'type': 'page', 'value': '12', 'verified': True, 'evidence': secret_ev},
            'component_locators': [
                {
                    'metadata_scope': 'segment',
                    'text_type': 'prose',
                    'attribution': 'Author',
                    'locator_verified': True,
                    'locator': {'type': 'page', 'value': '12', 'verified': True, 'evidence': secret_ev},
                    'source_ranges': copy.deepcopy(local_human['source_ranges']),
                }
            ],
            'locator_warnings': [secret_warn],
        },
    }
    bounded_all = cp.apply_selection_bounds(synthetic_raw, local_policy)
    dumped = json.dumps(bounded_all)
    assert 'z' * 80 not in dumped
    assert 'w' * 80 not in dumped
    assert bounded_all['citation_locator']['evidence'] == bounded_all['locator']['evidence']
    assert bounded_all['component_locators'] == bounded_all['quotation_receipt']['component_locators']
    assert bounded_all['locator_warnings'] == bounded_all['quotation_receipt']['locator_warnings']
    assert bounded_all['quotation_receipt']['bounded'] is True

    # 4. Tight char budget that exhausts `remaining` mid-way through `locator.evidence` keeps
    #    `locator`, `citation_locator`, and `quotation_receipt.locator` identical and round-trips.
    short_human = lib.create_selection(
        local_human['unit_id'],
        [
            {
                'block_id': local_human['source_ranges'][0]['block_id'],
                'start': 0,
                'end': 85,
            }
        ],
    )
    assert len(short_human['locator']['evidence']) > 25
    tight_budget = 100
    tight_course = lib.create_course(
        term='Spring 2027',
        title='Tight Locator Budget',
        ai_policy_restrictions={'max_excerpt_chars': tight_budget},
    )
    tight_proj = lib.create_project(title='Tight Budget Essay', course_id=tight_course['id'])
    tight_env = {'LIBRARY_AGENT_NAME': 'codex', 'LIBRARY_PROJECT': tight_proj['id']}

    tight_sel = _run_json(
        monkeypatch,
        capsys,
        root,
        ['selection', short_human['id']],
        env=tight_env,
    )
    assert tight_sel['bounded'] is True
    assert tight_sel['locator']['evidence']
    assert tight_sel['citation_locator']['evidence'] == tight_sel['locator']['evidence']
    assert tight_sel['quotation_receipt']['locator']['evidence'] == tight_sel['locator']['evidence']

    tight_file = root / 'tight_sel.json'
    tight_file.write_text(json.dumps(tight_sel), encoding='utf-8')
    tight_resolved = _run_json(
        monkeypatch,
        capsys,
        root,
        ['selection', 'resolve', '--file', str(tight_file)],
        env=tight_env,
    )
    assert tight_resolved['resolved'] is True
    assert tight_resolved['bounded'] is True
    assert tight_resolved['citation_locator']['evidence'] == tight_resolved['locator']['evidence']
    assert tight_resolved['quotation_receipt']['locator']['evidence'] == tight_resolved['locator']['evidence']


def test_agent_context_instructions_section_and_hard_rule_non_weakening(synth_library, monkeypatch, capsys, tmp_path):
    root = synth_library['root']
    lib = synth_library['lib']

    course = lib.create_course(
        term='Spring 2027',
        title='Historical Theology',
        syllabus_ai_statement='No AI outlining or drafting. Brainstorming is permitted with disclosure.',
        citation_style='chicago_18',
        ai_policy_restrictions={'forbid_proofreading': True},
    )
    course_proj = lib.create_project(
        title='Seminar Research Paper',
        course_id=course['id'],
        ai_policy='Keep quotations grounded in verified selections.',
        ai_activity_rule_updates={'draft_feedback': False},
    )
    standalone = lib.create_project(
        title='Standalone Lecture Prep',
        citation_style='chicago_18',
    )

    # 1. `agent context --json` keeps all existing top-level & nested fields intact and adds `instructions`.
    ctx = _run_json(
        monkeypatch,
        capsys,
        root,
        ['agent', 'context', '--project', course_proj['id'], '--agent-name', 'codex'],
    )
    assert set(ctx.keys()) == {'project', 'actor', 'ai_policy', 'work_record', 'agent_defaults', 'instructions'}
    assert set(ctx['ai_policy'].keys()) == {
        'ai_policy_text',
        'course_ai_policy_text',
        'project_ai_policy_text',
        'course_restrictions',
        'project_restrictions',
        'inherited_restrictions',
        'effective_restrictions',
        'restriction_sources',
        'active_overrides',
        'local_only_excerpt_bounds',
        'source_permission_precedence',
    }
    instr = ctx['instructions']
    assert instr['enforcement'] == 'instructions_only'
    assert instr['enforcement_label'] == 'Instruction the assistant follows'
    assert 'instructions' in instr['enforcement_note'].lower()
    assert instr['activity_rules'] == {
        'brainstorming_and_qa': True,
        'outlining': False,
        'draft_feedback': False,
        'writing_paper_text': False,
    }
    assert instr['activity_rule_sources'] == {
        'brainstorming_and_qa': 'course',
        'outlining': 'course',
        'draft_feedback': 'project',
        'writing_paper_text': 'course',
    }
    assert len(instr['activity_rule_details']) == 4
    assert all(
        item['enforcement_label'] == 'Instruction the assistant follows'
        for item in instr['activity_rule_details']
    )
    assert instr['citation_style']['id'] == 'chicago_18'
    assert instr['citation_style']['label'] == 'Chicago 18 notes-bibliography'
    assert instr['citation_style']['source'] == 'course'
    assert 'planned' in instr['citation_style']['planned_note'].lower()
    assert instr['syllabus_ai_statement'] == 'No AI outlining or drafting. Brainstorming is permitted with disclosure.'
    assert instr['project_ai_policy_note'] == 'Keep quotations grounded in verified selections.'
    assert instr['blocked_by_forbid_all_ai'] is False
    assert instr['proofreading_enforced_in_code']['forbid_proofreading'] is True
    assert instr['proofreading_enforced_in_code']['forbid_all_ai'] is False

    # 2. Standalone project defaults all 4 activity rules allowed and citation_style source == 'project'.
    standalone_ctx = _run_json(
        monkeypatch,
        capsys,
        root,
        ['agent', 'context', '--project', standalone['id'], '--agent-name', 'antigravity'],
    )
    assert standalone_ctx['instructions']['activity_rules'] == {
        'brainstorming_and_qa': True,
        'outlining': True,
        'draft_feedback': True,
        'writing_paper_text': True,
    }
    assert standalone_ctx['instructions']['activity_rule_sources'] == {
        'brainstorming_and_qa': 'project',
        'outlining': 'project',
        'draft_feedback': 'project',
        'writing_paper_text': 'project',
    }
    assert standalone_ctx['instructions']['citation_style']['source'] == 'project'
    assert standalone_ctx['instructions']['syllabus_ai_statement'] == ''

    # 3. Allowing draft_feedback NEVER weakens code-enforced `forbid_proofreading`.
    lib.update_project(course_proj['id'], ai_activity_rule_updates={'draft_feedback': True})
    draft_path = tmp_path / 'sample-draft.md'
    draft_path.write_text('# Draft\n\nA synthetic draft paragraph.\n', encoding='utf-8')
    proofread_refusal = _run_json(
        monkeypatch,
        capsys,
        root,
        [
            'work-record', 'record-proofread', course_proj['id'],
            '--agent-name', 'codex',
            '--draft', str(draft_path),
            '--edits', json.dumps({'edits': [], 'comments': []}),
        ],
        expect_code=1,
    )
    assert proofread_refusal['code'] == 'policy_refused'
    assert proofread_refusal['policy_refusal']['rule'] == 'forbid_proofreading'

    # 4. Author override on outlining appears cleanly in `agent context` `instructions` as source='overridden',
    #    and enabling `forbid_all_ai` still blocks ALL activity rules AND all agent commands in code.
    lib.record_project_ai_override(
        course_proj['id'],
        rule='outlining',
        reason='Instructor approved outline review.',
        producer='reading_room_test',
    )
    ctx_ovr = _run_json(
        monkeypatch,
        capsys,
        root,
        ['agent', 'context', '--project', course_proj['id'], '--agent-name', 'codex'],
    )
    assert ctx_ovr['instructions']['activity_rules']['outlining'] is True
    assert ctx_ovr['instructions']['activity_rule_sources']['outlining'] == 'overridden'

    lib.update_course(course['id'], ai_policy_restrictions={'forbid_all_ai': True, 'forbid_proofreading': True})
    ctx_all_ban = _run_json(
        monkeypatch,
        capsys,
        root,
        ['agent', 'context', '--project', course_proj['id'], '--agent-name', 'codex'],
    )
    assert ctx_all_ban['instructions']['blocked_by_forbid_all_ai'] is True
    assert all(val is False for val in ctx_all_ban['instructions']['activity_rules'].values())
    assert ctx_all_ban['instructions']['proofreading_enforced_in_code']['forbid_all_ai'] is True

    search_refusal = _run_json(
        monkeypatch,
        capsys,
        root,
        ['search', 'lantern', '--exact'],
        env={'LIBRARY_PROJECT': course_proj['id'], 'LIBRARY_AGENT_NAME': 'codex'},
        expect_code=1,
    )
    assert search_refusal['code'] == 'policy_refused'
    assert search_refusal['policy_refusal']['rule'] == 'forbid_all_ai'
