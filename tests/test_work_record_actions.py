"""Tests for capturing author reading, selections, verifications, and notes in Project work records."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import zipfile

from fastapi.testclient import TestClient
import pytest

from book_library import work_records
from book_library.cli import main as cli_main, parser as cli_parser, run as cli_run
from book_library.service import Library
from book_library.web import create_app
from book_library.work_record import Actor, LOG_FILENAME, WorkRecordIntegrityError
from book_library.work_records import WORK_RECORDS_DIRNAME
from test_service import docx, seed


def _run_cli(root, *argv):
    return cli_run(cli_parser().parse_args(['--root', str(root), *argv, '--json']))


def _cli_main(monkeypatch, capsys, root, *argv):
    monkeypatch.setattr(sys, 'argv', ['library', '--root', str(root), *argv])
    code = cli_main()
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _csrf_headers(client: TestClient) -> dict[str, str]:
    boot = client.get('/api/ui/bootstrap')
    assert boot.status_code == 200
    token = boot.json()['csrf']
    return {
        'Origin': 'http://localhost',
        'X-CSRF-Token': token,
        'Content-Type': 'application/json',
    }


def _paged_epub(path: Path) -> Path:
    """Create a synthetic two-chapter EPUB with explicit printed page markers (42, 43, 55)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr('mimetype', 'application/epub+zip')
        archive.writestr(
            'META-INF/container.xml',
            '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>'
            '</container>',
        )
        archive.writestr(
            'OEBPS/content.opf',
            '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            '<dc:title>Synthetic Paged Treatise</dc:title><dc:creator>J. Synthetic</dc:creator>'
            '</metadata><manifest>'
            '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
            '<item id="c1" href="ch1.xhtml" media-type="application/xhtml+xml"/>'
            '<item id="c2" href="ch2.xhtml" media-type="application/xhtml+xml"/>'
            '</manifest><spine><itemref idref="c1"/><itemref idref="c2"/></spine></package>',
        )
        archive.writestr(
            'OEBPS/nav.xhtml',
            '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">'
            '<body><nav epub:type="toc"><ol>'
            '<li><a href="ch1.xhtml#ch1">Chapter One: First Principles</a></li>'
            '<li><a href="ch2.xhtml#ch2">Chapter Two: Second Reflections</a></li>'
            '</ol></nav></body></html>',
        )
        archive.writestr(
            'OEBPS/ch1.xhtml',
            '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops"><body>'
            '<h1 id="ch1">Chapter One: First Principles</h1>'
            '<span epub:type="pagebreak" title="42" id="p42"/>'
            '<p>Copper birds gather beside the bright river at dawn.</p>'
            '<span epub:type="pagebreak" title="43" id="p43"/>'
            '<p>Careful readers inspect the source wording before quoting it.</p>'
            '</body></html>',
        )
        archive.writestr(
            'OEBPS/ch2.xhtml',
            '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops"><body>'
            '<h1 id="ch2">Chapter Two: Second Reflections</h1>'
            '<span epub:type="pagebreak" title="55" id="p55"/>'
            '<p>Silver lanterns shine along the quiet ridge after dusk.</p>'
            '</body></html>',
        )
    return path


def _seed_library(tmp_path: Path):
    root = tmp_path / 'books'
    epub_path = _paged_epub(root / 'Paged' / 'Treatise.epub')
    docx_path = docx(
        root / 'Unpaged' / 'Notes.docx',
        [
            ('Heading1', 'Opening Section'),
            'Amber leaves drift across the stone courtyard.',
            ('Heading1', 'Closing Section'),
            'Quiet footpaths wind around the valley.',
        ],
    )
    lib = seed(
        root,
        [
            {'title': 'Synthetic Paged Treatise', 'author': 'J. Synthetic', 'paths': [epub_path]},
            {'title': 'Synthetic Unpaged Notes', 'author': 'M. Synthetic', 'paths': [docx_path]},
        ],
    )
    paged_work = next(w for w in lib.books() if w['title'] == 'Synthetic Paged Treatise')
    unpaged_work = next(w for w in lib.books() if w['title'] == 'Synthetic Unpaged Notes')
    paged_units = [n['unit_id'] for n in lib.contents(paged_work['id'])['nodes'] if n.get('unit_id')]
    unpaged_units = [n['unit_id'] for n in lib.contents(unpaged_work['id'])['nodes'] if n.get('unit_id')]
    paged_passage = lib.search('copper birds', engine='exact')['direct'][0]['id']
    unpaged_passage = lib.search('amber leaves', engine='exact')['direct'][0]['id']
    return {
        'root': root,
        'lib': lib,
        'paged_work': paged_work,
        'unpaged_work': unpaged_work,
        'paged_unit_1': paged_units[0],
        'paged_unit_2': paged_units[1],
        'unpaged_unit_1': unpaged_units[0],
        'paged_passage': paged_passage,
        'unpaged_passage': unpaged_passage,
    }


def test_passive_views_and_reads_never_record_reading_activity(tmp_path):
    """Opening pages, reading via API/service, or viewing citations creates ZERO entries."""
    env = _seed_library(tmp_path)
    lib = env['lib']
    course = lib.create_course(term='Spring 2027', title='Ethics Seminar')
    project = lib.create_project(title='Midterm Essay', course_id=course['id'])
    assert project['work_record_enabled'] is True

    before = lib.project_work_record(project['id'])
    assert before['verification']['entry_count'] == 1
    assert before['summary']['author_work_count'] == 0

    # Direct service reads & citation drafts must be 100% passive.
    lib.read(env['paged_passage'])
    lib.read_unit(env['paged_unit_1'])
    lib.cite(env['paged_passage'])
    lib.cite_unit(env['paged_unit_1'])
    lib.contents(env['paged_work']['id'])
    lib.book(env['paged_work']['id'])

    # Passive HTTP GET requests across UI & JSON endpoints must create ZERO entries.
    app = create_app(lib, enable_intake_worker=False)
    with TestClient(app, base_url='http://localhost') as client:
        for path in [
            f"/api/ui/read/{env['paged_passage']}",
            f"/api/ui/units/{env['paged_unit_1']}",
            f"/api/ui/cite/{env['paged_passage']}",
            f"/api/ui/cite/unit/{env['paged_unit_1']}",
            f"/api/read/{env['paged_passage']}",
            f"/api/units/{env['paged_unit_1']}",
            f"/api/cite/{env['paged_passage']}",
            f"/api/cite/unit/{env['paged_unit_1']}",
            f"/api/ui/books/{env['paged_work']['id']}",
        ]:
            resp = client.get(path)
            assert resp.status_code == 200, path

        # Previewing a citation WITHOUT locator_verified='yes' records nothing even with project_id.
        headers = _csrf_headers(client)
        unverified_preview = client.post(
            f"/api/ui/cite/{env['paged_passage']}/preview",
            headers=headers,
            json={
                'fields': {
                    'locator_type': 'page',
                    'locator_value': '42',
                    'locator_verified': '',
                    'locator_evidence': '',
                    'project_id': project['id'],
                },
            },
        )
        assert unverified_preview.status_code == 200

    after = lib.project_work_record(project['id'])
    assert after['verification']['entry_count'] == 1
    assert after['summary']['author_work_count'] == 0


def test_explicit_mark_as_read_strict_unit_and_passage_granularity_with_printed_pages(tmp_path):
    """Explicit Mark as read captures strictly one unit or passage (never a whole book) with exact locators."""
    env = _seed_library(tmp_path)
    lib = env['lib']
    root = env['root']
    course = lib.create_course(term='Spring 2027', title='Systematic Theology')
    project = lib.create_project(title='Seminar Paper', course_id=course['id'])

    # 1. CLI mark-read on Chapter One reading unit (with printed pages 42-43).
    cli_res = _run_cli(
        root,
        'work-record',
        'mark-read',
        project['id'],
        '--unit',
        env['paged_unit_1'],
        '--note',
        'Read Chapter One closely for opening argument.',
    )
    assert cli_res['recorded'] is True
    assert cli_res['scope'] == 'unit'
    assert cli_res['target_id'] == env['paged_unit_1']
    unit_entry = cli_res['entry']
    assert unit_entry['actor']['kind'] == 'user'
    assert unit_entry['category'] == 'author_work'
    assert unit_entry['entry_type'] == 'reading_marked'
    assert unit_entry['attestation'] == 'system_recorded'
    assert unit_entry['producer'] == 'reading_room_cli'
    assert unit_entry['details']['verified_by_library'] is True
    assert unit_entry['details']['scope'] == 'unit'
    assert unit_entry['details']['work_id'] == env['paged_work']['id']
    assert unit_entry['details']['work_title'] == 'Synthetic Paged Treatise'
    assert unit_entry['details']['unit_id'] == env['paged_unit_1']
    assert unit_entry['details']['printed_page'] == '42–43'
    assert unit_entry['details']['note'] == 'Read Chapter One closely for opening argument.'
    # Strictly scoped to Chapter One — never claims Chapter Two or the whole book.
    assert env['paged_unit_2'] not in json.dumps(unit_entry)
    assert 'whole book' not in unit_entry['summary'].lower()

    # 2. UI POST mark-read on a specific passage in the unpaged DOCX (must NEVER fabricate printed pages or ordinals).
    app = create_app(lib, enable_intake_worker=False)
    with TestClient(app, base_url='http://localhost') as client:
        headers = _csrf_headers(client)
        ui_res = client.post(
            f"/api/projects/{project['id']}/work-record/mark-read",
            headers=headers,
            json={
                'fields': {
                    'scope': 'passage',
                    'target_id': env['unpaged_passage'],
                    'note': 'Checked courtyard imagery passage.',
                },
            },
        )
        assert ui_res.status_code == 200
        body = ui_res.json()
        assert body['recorded'] is True
        assert body['scope'] == 'passage'
        passage_entry = body['entry']
        assert passage_entry['actor']['kind'] == 'user'
        assert passage_entry['category'] == 'author_work'
        assert passage_entry['entry_type'] == 'reading_marked'
        assert passage_entry['attestation'] == 'system_recorded'
        assert passage_entry['producer'] == 'reading_room_ui'
        assert passage_entry['details']['scope'] == 'passage'
        assert passage_entry['details']['work_id'] == env['unpaged_work']['id']
        assert passage_entry['details']['passage_id'] == env['unpaged_passage']
        assert 'printed_page' not in passage_entry['details']
        assert 'block ' not in passage_entry['details'].get('locator', '').lower()

        # Whole-book scope MUST be rejected explicitly.
        bad_scope = client.post(
            f"/api/projects/{project['id']}/work-record/mark-read",
            headers=headers,
            json={'fields': {'scope': 'work', 'target_id': env['paged_work']['id']}},
        )
        assert bad_scope.status_code == 400
        bad_scope_book = client.post(
            f"/api/projects/{project['id']}/work-record/mark-read",
            headers=headers,
            json={'fields': {'scope': 'book', 'target_id': env['paged_work']['id']}},
        )
        assert bad_scope_book.status_code == 400

    # Service/CLI reject neither or both --unit and --passage upfront.
    with pytest.raises(ValueError, match='exactly one reading unit'):
        lib.mark_read(project['id'])
    with pytest.raises(ValueError, match='exactly one reading unit'):
        lib.mark_read(project['id'], unit_id=env['paged_unit_1'], passage_id=env['paged_passage'])

    # Both entries verify intact and appear in Author's work BEFORE AI assistance in exports.
    verified = lib.verify_work_record(project['id'])
    assert verified['valid'] is True
    assert verified['entry_count'] == 3  # enabled + 2 mark-read entries

    html_export = lib.export_work_record(project['id'], fmt='html')['content']
    md_export = lib.export_work_record(project['id'], fmt='markdown')['content']
    assert html_export.index('id="authors-work"') < html_export.index('id="ai-assistance"')
    assert 'Marked as read' in html_export
    assert '42–43' in html_export
    assert html_export.index('42–43') < html_export.index('id="ai-assistance"')
    assert md_export.index("## Process summary: Author's work") < md_export.index('## AI assistance')
    assert md_export.index('Marked reading unit as read') < md_export.index('## AI assistance')


def test_disabled_project_records_nothing_and_creates_no_directory_across_all_paths(tmp_path):
    """Core invariant: a project with work_record_enabled == False records NOTHING across every path."""
    env = _seed_library(tmp_path)
    lib = env['lib']
    standalone = lib.create_project(title='Private Reflection')
    assert standalone['work_record_enabled'] is False
    record_dir = lib.state / WORK_RECORDS_DIRNAME / standalone['id']
    assert not record_dir.exists()

    # 1. mark_read (unit & passage)
    mr_unit = lib.mark_read(standalone['id'], unit_id=env['paged_unit_1'], note='Ignored for disabled project')
    assert mr_unit['recorded'] is False
    assert mr_unit['entry'] is None
    assert mr_unit['work_record_enabled'] is False

    mr_passage = lib.mark_read(standalone['id'], passage_id=env['paged_passage'])
    assert mr_passage['recorded'] is False
    assert mr_passage['entry'] is None

    # 2. create_selection with project_id
    unit_read = lib.read_unit(env['paged_unit_1'])
    body_block = next(b for b in unit_read['blocks'] if 'Copper birds' in b['text'])
    sel = lib.create_selection(
        env['paged_unit_1'],
        [{'block_id': body_block['id'], 'start': 0, 'end': 12}],
        project_id=standalone['id'],
    )
    assert sel['quotation'] == 'Copper birds'
    assert 'work_record_entry' not in sel

    # 3. record_quotation_verification
    qv = lib.record_quotation_verification(standalone['id'], selection_id=sel['id'], note='Verified wording')
    assert qv['recorded'] is False
    assert qv['entry'] is None

    # 4. record_usage & record_target_usage
    u1 = lib.record_usage({
        'kind': 'inspected',
        'passage_id': env['paged_passage'],
        'work_id': env['paged_work']['id'],
        'project_id': standalone['id'],
        'notes': 'Useful background note.',
        'evidence': 'Checked passage.',
    })
    assert 'work_record_entry' not in u1
    u2 = lib.record_target_usage(
        'selection',
        sel['id'],
        {'kind': 'selected', 'project_id': standalone['id'], 'notes': 'Selection note.'},
    )
    assert 'work_record_entry' not in u2

    # 5. annotate & apply_review
    ann = lib.annotate(
        env['paged_work']['id'],
        {'field': 'notes', 'value': 'General work note.', 'evidence': 'Checked title page.', 'origin': 'user', 'status': 'confirmed'},
        project_id=standalone['id'],
    )
    assert 'work_record_entry' not in ann

    # 6. Direct record_project_activity with simulated MCP agent actor
    agent_res = lib.record_project_activity(
        standalone['id'],
        actor=Actor.agent('Local MCP Agent'),
        entry_type='agent_search',
        summary='Searched disabled project.',
        producer='reading_room_mcp',
    )
    assert agent_res is None

    # 7. HTTP POST routes targeting the disabled project
    app = create_app(lib, enable_intake_worker=False)
    with TestClient(app, base_url='http://localhost') as client:
        headers = _csrf_headers(client)
        r_mark = client.post(
            f"/api/projects/{standalone['id']}/work-record/mark-read",
            headers=headers,
            json={'fields': {'scope': 'unit', 'target_id': env['paged_unit_1']}},
        )
        assert r_mark.status_code == 200
        assert r_mark.json()['recorded'] is False
        assert r_mark.json()['entry'] is None

        r_ver = client.post(
            f"/api/projects/{standalone['id']}/work-record/verify-quotation",
            headers=headers,
            json={'fields': {'scope': 'selection', 'target_id': sel['id']}},
        )
        assert r_ver.status_code == 200
        assert r_ver.json()['recorded'] is False
        assert r_ver.json()['entry'] is None

    # CRITICAL INVARIANT: directory was NEVER created and entry count is ZERO.
    assert not record_dir.exists()
    wr = lib.project_work_record(standalone['id'])
    assert wr['enabled'] is False
    assert wr['verification']['status'] == 'empty'
    assert wr['verification']['entry_count'] == 0


def test_ui_cli_and_simulated_mcp_share_single_recording_function_with_distinct_actors(tmp_path, monkeypatch):
    """Prove UI, CLI, and simulated MCP paths all route through record_project_activity with distinct actors."""
    env = _seed_library(tmp_path)
    lib = env['lib']
    root = env['root']
    course = lib.create_course(term='Spring 2027', title='Church History')
    project = lib.create_project(title='Primary Source Essay', course_id=course['id'])

    # Spy on the single shared recording function while preserving full real execution.
    observed: list[dict] = []
    real_record = work_records.record_project_activity

    def spy_record(lib_arg, project_id_arg, **kwargs):
        result = real_record(lib_arg, project_id_arg, **kwargs)
        observed.append({
            'project_id': project_id_arg,
            'actor': kwargs['actor'].to_dict() if isinstance(kwargs['actor'], Actor) else kwargs['actor'],
            'entry_type': kwargs['entry_type'],
            'producer': kwargs.get('producer', 'reading_room'),
            'recorded': result is not None,
        })
        return result

    monkeypatch.setattr(work_records, 'record_project_activity', spy_record)

    unit_read = lib.read_unit(env['paged_unit_1'])
    body_block = next(b for b in unit_read['blocks'] if 'Copper birds' in b['text'])
    ranges = [{'block_id': body_block['id'], 'start': 0, 'end': 12}]

    # --- UI paths ---
    app = create_app(lib, enable_intake_worker=False)
    with TestClient(app, base_url='http://localhost') as client:
        headers = _csrf_headers(client)

        # 1. UI Mark as read (unit)
        r1 = client.post(
            f"/api/projects/{project['id']}/work-record/mark-read",
            headers=headers,
            json={'fields': {'scope': 'unit', 'target_id': env['paged_unit_1'], 'note': 'UI unit read'}},
        )
        assert r1.status_code == 200 and r1.json()['recorded'] is True

        # 2. UI Selection created in project context
        r2 = client.post(
            '/api/selections',
            headers=headers,
            json={
                'fields': {
                    'unit_id': env['paged_unit_1'],
                    'source_ranges': json.dumps(ranges),
                    'action': 'cite',
                    'project_id': project['id'],
                },
            },
        )
        assert r2.status_code == 200
        selection_id = r2.json()['id']
        assert r2.json()['work_record_entry']['entry_type'] == 'selection_created'
        assert f"project_id={project['id']}" in r2.json()['preview_url']

        # 3. UI Quotation verification
        r3 = client.post(
            f"/api/projects/{project['id']}/work-record/verify-quotation",
            headers=headers,
            json={'fields': {'scope': 'selection', 'target_id': selection_id, 'note': 'Checked exact quotation'}},
        )
        assert r3.status_code == 200 and r3.json()['recorded'] is True

        # 4. UI Research note (passage usage)
        r4 = client.post(
            '/api/ui/usage',
            headers=headers,
            json={
                'fields': {
                    'passage_id': env['paged_passage'],
                    'purpose': 'class-prep',
                    'kind': 'selected',
                    'project_id': project['id'],
                    'notes': 'UI passage research note.',
                },
            },
        )
        assert r4.status_code == 200

        # 5. UI Citation preview with verified locator
        r5 = client.post(
            f"/api/ui/cite/{env['paged_passage']}/preview",
            headers=headers,
            json={
                'fields': {
                    'locator_type': 'page',
                    'locator_value': '42',
                    'locator_verified': 'yes',
                    'locator_evidence': 'Printed page 42 in synthetic copy.',
                    'project_id': project['id'],
                },
            },
        )
        assert r5.status_code == 200
        assert 'Recorded verification' in r5.json()['data']['message']

        # 6. UI Bibliography verification
        r6 = client.post(
            f"/api/ui/bibliography/{env['paged_work']['id']}",
            headers=headers,
            json={
                'fields': {
                    'title': 'Synthetic Paged Treatise',
                    'publisher': 'Synthetic Academic Press',
                    'year': '2025',
                    'authors': 'J. Synthetic',
                    'evidence': 'Verified on synthetic title page.',
                    'project_id': project['id'],
                },
            },
        )
        assert r6.status_code == 200

        # 7. UI Metadata note
        r7 = client.post(
            f"/api/ui/metadata/{env['paged_work']['id']}",
            headers=headers,
            json={
                'fields': {
                    'work_id': env['paged_work']['id'],
                    'section_offset': '0',
                    'field': 'notes',
                    'value': 'UI note recorded for seminar project.',
                    'evidence': 'Author reading notes.',
                    'project_id': project['id'],
                },
            },
        )
        assert r7.status_code == 200

    # --- CLI paths ---
    # 8. CLI mark-read (passage)
    c1 = _run_cli(root, 'work-record', 'mark-read', project['id'], '--passage', env['paged_passage'])
    assert c1['recorded'] is True

    # 9. CLI create-selection with --project
    c2 = _run_cli(
        root,
        'create-selection',
        env['paged_unit_1'],
        '--ranges',
        json.dumps([{'block_id': body_block['id'], 'start': 0, 'end': 19}]),
        '--project',
        project['id'],
    )
    assert c2['work_record_entry']['entry_type'] == 'selection_created'
    assert c2['work_record_entry']['producer'] == 'reading_room_cli'

    # 10. CLI verify-quotation & cite-selection --project with verified locator
    c3 = _run_cli(
        root,
        'work-record',
        'verify-quotation',
        project['id'],
        '--selection',
        c2['id'],
        '--evidence',
        'Checked against printed page 42.',
    )
    assert c3['recorded'] is True
    c4 = _run_cli(
        root,
        'cite-selection',
        c2['id'],
        '--project',
        project['id'],
        '--locator',
        json.dumps({'type': 'page', 'value': '42', 'verified': True, 'evidence': 'Checked p. 42'}),
    )
    assert c4['work_record_entry']['entry_type'] == 'quotation_verified'

    # 11. CLI annotate with --project
    c5 = _run_cli(
        root,
        'annotate',
        env['unpaged_work']['id'],
        '--field',
        'notes',
        '--value',
        json.dumps('CLI seminar note.'),
        '--evidence',
        'Reviewed opening section.',
        '--project',
        project['id'],
    )
    assert c5['work_record_entry']['entry_type'] == 'author_note'
    assert c5['work_record_entry']['producer'] == 'reading_room_cli'

    # 12. CLI correction apply with --project
    _run_cli(
        root,
        'correction',
        'set',
        env['unpaged_work']['id'],
        '--field',
        'bibliography.publisher',
        '--value',
        'Synthetic Courtyard Press',
        '--evidence',
        'Checked synthetic title page.',
        '--verified',
        'yes',
    )
    c6 = _run_cli(
        root,
        'correction',
        'apply',
        env['unpaged_work']['id'],
        '--all',
        '--project',
        project['id'],
    )
    assert c6['receipt']['work_record_entry']['entry_type'] == 'citation_verified'
    assert c6['receipt']['work_record_entry']['producer'] == 'reading_room_cli'

    # 13. CLI usage record with --project
    c7 = _run_cli(
        root,
        'usage',
        'record',
        '--project',
        project['id'],
        '--event',
        json.dumps({
            'kind': 'used',
            'target_scope': 'selection',
            'target_id': c2['id'],
            'notes': 'CLI selection usage note.',
        }),
    )
    assert c7['work_record_entry']['entry_type'] == 'author_note'
    assert c7['work_record_entry']['producer'] == 'reading_room_cli'

    # --- Simulated future MCP path ---
    # 14. Simulated MCP tool calling the exact same shared function with Actor.agent(...)
    mcp_entry = work_records.record_project_activity(
        lib,
        project['id'],
        actor=Actor.agent('Local MCP Agent'),
        entry_type='agent_search',
        summary='Searched library for copper birds on behalf of project.',
        details={'query': 'copper birds', 'hits': 1},
        producer='reading_room_mcp',
    )
    assert mcp_entry is not None
    assert mcp_entry['actor']['kind'] == 'agent'
    assert mcp_entry['actor']['name'] == 'Local MCP Agent'
    assert mcp_entry['category'] == 'ai_assistance'

    # Verify ALL 15 calls went through the SINGLE shared recording function!
    assert len(observed) == 15
    ui_calls = [c for c in observed if c['producer'] == 'reading_room_ui']
    cli_calls = [c for c in observed if c['producer'] == 'reading_room_cli']
    mcp_calls = [c for c in observed if c['producer'] == 'reading_room_mcp']
    assert len(ui_calls) == 7
    assert len(cli_calls) == 7
    assert len(mcp_calls) == 1
    assert all(c['actor']['kind'] == 'user' for c in ui_calls + cli_calls)
    assert all(c['actor']['kind'] == 'agent' for c in mcp_calls)

    # Verify chain integrity, summary counts, and export ordering (Author's work FIRST!).
    wr = lib.project_work_record(project['id'])
    assert wr['verification']['valid'] is True
    assert wr['verification']['entry_count'] == 16  # 1 work_record_enabled + 14 author + 1 agent
    assert wr['summary']['author_work_count'] == 14
    assert wr['summary']['ai_assistance_count'] == 1
    assert wr['summary']['agent_action_count'] == 1
    assert wr['summary']['manual_ai_count'] == 0

    exported = lib.export_work_record(project['id'], fmt='html')['content']
    assert exported.index('id="authors-work"') < exported.index('id="ai-assistance"')
    assert 'Local MCP Agent' in exported
    assert exported.index('UI unit read') < exported.index('id="ai-assistance"')
    assert exported.index('id="ai-assistance"') < exported.index('Local MCP Agent')


def test_csrf_403_and_origin_enforcement_on_new_post_routes(tmp_path):
    """New work-record POST routes reject missing/bad CSRF tokens and cross-origin requests with 403."""
    env = _seed_library(tmp_path)
    lib = env['lib']
    course = lib.create_course(term='Spring 2027', title='Ethics')
    project = lib.create_project(title='Paper', course_id=course['id'])
    app = create_app(lib, enable_intake_worker=False)

    with TestClient(app, base_url='http://localhost') as client:
        headers = _csrf_headers(client)
        routes = [
            (
                f"/api/projects/{project['id']}/work-record/mark-read",
                {'scope': 'unit', 'target_id': env['paged_unit_1']},
            ),
            (
                f"/api/projects/{project['id']}/work-record/verify-quotation",
                {'scope': 'passage', 'target_id': env['paged_passage']},
            ),
        ]
        for path, fields in routes:
            no_csrf = client.post(
                path,
                headers={'Origin': 'http://localhost', 'Content-Type': 'application/json'},
                json={'fields': fields},
            )
            assert no_csrf.status_code == 403, f'Missing CSRF must return 403 on {path}'

            wrong_csrf = client.post(
                path,
                headers={**headers, 'X-CSRF-Token': '0' * 64},
                json={'fields': fields},
            )
            assert wrong_csrf.status_code == 403, f'Bad CSRF must return 403 on {path}'

            bad_origin = client.post(
                path,
                headers={**headers, 'Origin': 'https://evil.example'},
                json={'fields': fields},
            )
            assert bad_origin.status_code == 403, f'Cross-origin must return 403 on {path}'

    # Rejected requests must not have added any entries.
    assert lib.project_work_record(project['id'])['verification']['entry_count'] == 1


def test_tampered_work_record_blocks_author_actions_cleanly_without_partial_writes(tmp_path):
    """Tampered chains are surfaced visibly (409 / WorkRecordIntegrityError) and never mutated or partially written."""
    env = _seed_library(tmp_path)
    lib = env['lib']
    course = lib.create_course(term='Spring 2027', title='History')
    project = lib.create_project(title='Term Paper', course_id=course['id'])

    # Tamper with the project's work-record log on disk.
    log_path = lib.state / WORK_RECORDS_DIRNAME / project['id'] / LOG_FILENAME
    tampered_bytes = '{"tampered": true}\n'
    log_path.write_text(tampered_bytes, encoding='utf-8')

    unit_read = lib.read_unit(env['paged_unit_1'])
    body_block = next(b for b in unit_read['blocks'] if 'Copper birds' in b['text'])
    ranges = [{'block_id': body_block['id'], 'start': 0, 'end': 12}]

    selections_before = (lib.state / 'selections.jsonl').read_text() if (lib.state / 'selections.jsonl').exists() else ''
    usage_before = (lib.state / 'usage.jsonl').read_text() if (lib.state / 'usage.jsonl').exists() else ''
    curation_before = (lib.state / 'curation.jsonl').read_text() if (lib.state / 'curation.jsonl').exists() else ''

    # Service calls refuse cleanly BEFORE mutating selections/usage/curation.
    with pytest.raises(WorkRecordIntegrityError):
        lib.mark_read(project['id'], unit_id=env['paged_unit_1'])
    with pytest.raises(WorkRecordIntegrityError):
        lib.record_quotation_verification(project['id'], passage_id=env['paged_passage'])
    with pytest.raises(WorkRecordIntegrityError):
        lib.create_selection(env['paged_unit_1'], ranges, project_id=project['id'])
    with pytest.raises(WorkRecordIntegrityError):
        lib.record_usage({
            'kind': 'inspected',
            'passage_id': env['paged_passage'],
            'project_id': project['id'],
            'evidence': 'Should fail cleanly.',
        })
    with pytest.raises(WorkRecordIntegrityError):
        lib.annotate(
            env['paged_work']['id'],
            {'field': 'notes', 'value': 'Blocked note', 'evidence': 'Check', 'origin': 'user', 'status': 'confirmed'},
            project_id=project['id'],
        )

    assert ((lib.state / 'selections.jsonl').read_text() if (lib.state / 'selections.jsonl').exists() else '') == selections_before
    assert ((lib.state / 'usage.jsonl').read_text() if (lib.state / 'usage.jsonl').exists() else '') == usage_before
    assert ((lib.state / 'curation.jsonl').read_text() if (lib.state / 'curation.jsonl').exists() else '') == curation_before

    # HTTP routes surface 409 Conflict visibly without overwriting the tampered log.
    app = create_app(lib, enable_intake_worker=False)
    with TestClient(app, base_url='http://localhost') as client:
        headers = _csrf_headers(client)
        r_mark = client.post(
            f"/api/projects/{project['id']}/work-record/mark-read",
            headers=headers,
            json={'fields': {'scope': 'unit', 'target_id': env['paged_unit_1']}},
        )
        assert r_mark.status_code == 409
        assert 'tampered' in r_mark.json()['error'].lower()

        r_ver = client.post(
            f"/api/projects/{project['id']}/work-record/verify-quotation",
            headers=headers,
            json={'fields': {'scope': 'passage', 'target_id': env['paged_passage']}},
        )
        assert r_ver.status_code == 409

        r_sel = client.post(
            '/api/selections',
            headers=headers,
            json={
                'fields': {
                    'unit_id': env['paged_unit_1'],
                    'source_ranges': json.dumps(ranges),
                    'action': 'cite',
                    'project_id': project['id'],
                },
            },
        )
        assert r_sel.status_code == 409

        r_usage = client.post(
            '/api/ui/usage',
            headers=headers,
            json={
                'fields': {
                    'passage_id': env['paged_passage'],
                    'purpose': 'research',
                    'kind': 'inspected',
                    'project_id': project['id'],
                    'notes': 'Blocked by tamper.',
                },
            },
        )
        assert r_usage.status_code == 409

    # Tampered log remains untouched (never silently overwritten).
    assert log_path.read_text(encoding='utf-8') == tampered_bytes


def test_upfront_validation_rejects_bad_inputs_before_state_mutation(tmp_path, monkeypatch, capsys):
    """Invalid producers, non-object JSON locators, archived projects, and unverified cite --project fail upfront."""
    env = _seed_library(tmp_path)
    lib = env['lib']
    root = env['root']
    course = lib.create_course(term='Spring 2027', title='Ethics')
    project = lib.create_project(title='Paper', course_id=course['id'])

    # Invalid producer rejected before writing anything.
    with pytest.raises(ValueError, match='Producer'):
        lib.mark_read(project['id'], unit_id=env['paged_unit_1'], producer='bad producer!')
    with pytest.raises(ValueError, match='Producer'):
        lib.record_usage(
            {'kind': 'inspected', 'project_id': project['id'], 'evidence': 'Check'},
            producer='bad producer!',
        )
    assert lib.usage(project_id=project['id']) == []

    # CLI cite --project without verified locator fails cleanly with exit code 1.
    code, _, err = _cli_main(
        monkeypatch,
        capsys,
        root,
        'cite',
        env['paged_passage'],
        '--project',
        project['id'],
        '--json',
    )
    assert code == 1
    assert 'verified --locator' in err

    # CLI verify-quotation with non-object --locator fails cleanly.
    with pytest.raises(ValueError, match='JSON object'):
        _run_cli(
            root,
            'work-record',
            'verify-quotation',
            project['id'],
            '--passage',
            env['paged_passage'],
            '--locator',
            'null',
        )

    # Archived project refuses mark-read even if previously enabled.
    lib.archive_project(project['id'])
    with pytest.raises(ValueError, match='archived project'):
        lib.mark_read(project['id'], unit_id=env['paged_unit_1'])

    # Chain remains untouched (only initial work_record_enabled entry).
    assert lib.project_work_record(project['id'])['verification']['entry_count'] == 1


def test_unverified_supplied_locator_overrides_rejected_across_service_cli_and_http(tmp_path):
    """Unverified locator overrides cannot be recorded as quotation_verified, and missing evidence returns specific 400."""
    env = _seed_library(tmp_path)
    lib = env['lib']
    root = env['root']
    course = lib.create_course(term='Spring 2027', title='Ethics')
    project = lib.create_project(title='Locator Provenance Check', course_id=course['id'])

    # Service rejects verified=False supplied override.
    with pytest.raises(ValueError, match='verified=true'):
        lib.record_quotation_verification(
            project['id'],
            passage_id=env['paged_passage'],
            locator={'type': 'page', 'value': '999', 'verified': False},
        )

    # Service rejects verified=True without source evidence.
    with pytest.raises(ValueError, match='source evidence'):
        lib.record_quotation_verification(
            project['id'],
            passage_id=env['paged_passage'],
            locator={'type': 'page', 'value': '999', 'verified': True, 'evidence': ''},
        )

    # CLI rejects verified=False supplied override.
    with pytest.raises(ValueError, match='verified=true'):
        _run_cli(
            root,
            'work-record',
            'verify-quotation',
            project['id'],
            '--passage',
            env['paged_passage'],
            '--locator',
            json.dumps({'type': 'page', 'value': '999', 'verified': False}),
        )

    # HTTP verify-quotation rejects unverified supplied override, and preview routes preserve specific 400 text.
    app = create_app(lib, enable_intake_worker=False)
    with TestClient(app, base_url='http://localhost') as client:
        headers = _csrf_headers(client)
        r_unverified = client.post(
            f"/api/projects/{project['id']}/work-record/verify-quotation",
            headers=headers,
            json={
                'fields': {
                    'scope': 'passage',
                    'target_id': env['paged_passage'],
                    'locator_type': 'page',
                    'locator_value': '888',
                    'locator_verified': 'no',
                    'locator_evidence': '',
                },
            },
        )
        assert r_unverified.status_code == 400
        assert 'verified=true' in r_unverified.json()['error']

        r_passage_preview = client.post(
            f"/api/ui/cite/{env['paged_passage']}/preview",
            headers=headers,
            json={
                'fields': {
                    'locator_type': 'page',
                    'locator_value': '42',
                    'locator_verified': 'yes',
                    'locator_evidence': '',
                    'project_id': project['id'],
                },
            },
        )
        assert r_passage_preview.status_code == 400
        assert 'source evidence' in r_passage_preview.json()['error'].lower()

        r_unit_preview = client.post(
            f"/api/ui/cite/unit/{env['paged_unit_1']}/preview",
            headers=headers,
            json={
                'fields': {
                    'locator_type': 'page',
                    'locator_value': '42',
                    'locator_verified': 'yes',
                    'locator_evidence': '',
                    'project_id': project['id'],
                },
            },
        )
        assert r_unit_preview.status_code == 400
        assert 'source evidence' in r_unit_preview.json()['error'].lower()

    # Zero quotation_verified entries were written.
    wr = lib.project_work_record(project['id'])
    assert wr['verification']['entry_count'] == 1
    assert wr['summary']['author_work_count'] == 0


def test_guided_review_web_apply_exposes_projects_records_enabled_skips_disabled_and_surfaces_409(tmp_path):
    """Guided Review UI exposes projects, records when enabled, skips when disabled, and returns 409 on tamper."""
    env = _seed_library(tmp_path)
    lib = env['lib']
    work_id = env['paged_work']['id']
    course = lib.create_course(term='Spring 2027', title='Church History')
    enabled_proj = lib.create_project(title='Guided Review Enabled', course_id=course['id'])
    disabled_proj = lib.create_project(title='Guided Review Off')
    tampered_proj = lib.create_project(title='Guided Review Tampered', course_id=course['id'])

    app = create_app(lib, enable_intake_worker=False)
    with TestClient(app, base_url='http://localhost') as client:
        headers = _csrf_headers(client)

        # GET /api/ui/review/{work_id} exposes active projects.
        r_get = client.get(f'/api/ui/review/{work_id}')
        assert r_get.status_code == 200
        proj_ids = {p['id'] for p in r_get.json()['data']['projects']}
        assert {enabled_proj['id'], disabled_proj['id'], tampered_proj['id']}.issubset(proj_ids)

        # Save a verified bibliography publisher draft, then apply with enabled project.
        draft = lib.review_draft(work_id)
        ctx = lib.review_context(work_id)
        lib.save_review_draft(
            work_id,
            {
                'bibliography.publisher': {
                    'value': 'Synthetic Press',
                    'evidence': 'Checked title page.',
                    'verified': True,
                },
            },
            revision=ctx['revision'],
            expected_version=draft['version'],
        )
        r_before = client.get(f'/api/ui/review/{work_id}').json()['data']
        r_apply_on = client.post(
            f'/api/ui/review/{work_id}/apply',
            headers=headers,
            json={
                'fields': {
                    'request_id': r_before['request_id'],
                    'revision': r_before['review']['revision'],
                    'version': str(r_before['draft']['version']),
                    'count': '1',
                    'field_0': 'bibliography.publisher',
                    'selected_0': 'yes',
                    'project_id': enabled_proj['id'],
                },
            },
        )
        assert r_apply_on.status_code == 200
        assert 'Project work record' in r_apply_on.json()['data']['message']
        wr_on = lib.project_work_record(enabled_proj['id'])
        assert wr_on['verification']['entry_count'] == 2
        assert wr_on['entries'][-1]['entry_type'] == 'citation_verified'
        assert wr_on['entries'][-1]['producer'] == 'reading_room_ui'
        assert wr_on['entries'][-1]['actor']['kind'] == 'user'

        # Apply another draft with disabled project -> curation saved, ZERO work-record entries or dir.
        draft2 = lib.review_draft(work_id)
        ctx2 = lib.review_context(work_id)
        lib.save_review_draft(
            work_id,
            {
                'bibliography.year': {
                    'value': '2026',
                    'evidence': 'Checked copyright page.',
                    'verified': True,
                },
            },
            revision=ctx2['revision'],
            expected_version=draft2['version'],
        )
        r_before2 = client.get(f'/api/ui/review/{work_id}').json()['data']
        r_apply_off = client.post(
            f'/api/ui/review/{work_id}/apply',
            headers=headers,
            json={
                'fields': {
                    'request_id': r_before2['request_id'],
                    'revision': r_before2['review']['revision'],
                    'version': str(r_before2['draft']['version']),
                    'count': '1',
                    'field_0': 'bibliography.year',
                    'selected_0': 'yes',
                    'project_id': disabled_proj['id'],
                },
            },
        )
        assert r_apply_off.status_code == 200
        assert not (lib.state / WORK_RECORDS_DIRNAME / disabled_proj['id']).exists()

        # Tamper tampered_proj and attempt apply -> HTTP 409, curation.jsonl unmutated, draft preserved.
        tampered_log = lib.state / WORK_RECORDS_DIRNAME / tampered_proj['id'] / LOG_FILENAME
        tampered_log.write_text('{"tampered": true}\n', encoding='utf-8')
        draft3 = lib.review_draft(work_id)
        ctx3 = lib.review_context(work_id)
        lib.save_review_draft(
            work_id,
            {
                'bibliography.edition': {
                    'value': '2nd ed.',
                    'evidence': 'Checked edition statement.',
                    'verified': True,
                },
            },
            revision=ctx3['revision'],
            expected_version=draft3['version'],
        )
        curation_before = (lib.state / 'curation.jsonl').read_text(encoding='utf-8')
        r_before3 = client.get(f'/api/ui/review/{work_id}').json()['data']
        r_apply_tampered = client.post(
            f'/api/ui/review/{work_id}/apply',
            headers=headers,
            json={
                'fields': {
                    'request_id': r_before3['request_id'],
                    'revision': r_before3['review']['revision'],
                    'version': str(r_before3['draft']['version']),
                    'count': '1',
                    'field_0': 'bibliography.edition',
                    'selected_0': 'yes',
                    'project_id': tampered_proj['id'],
                },
            },
        )
        assert r_apply_tampered.status_code == 409
        assert 'tampered' in r_apply_tampered.json()['data']['error'].lower()
        assert (lib.state / 'curation.jsonl').read_text(encoding='utf-8') == curation_before
        assert 'bibliography.edition' in lib.review_draft(work_id)['changes']


def test_record_usage_sanitizes_control_chars_and_never_leaves_partial_writes(tmp_path, monkeypatch):
    """Control chars in usage fields never crash after writing, and pre-write payload failure leaves usage.jsonl intact."""
    env = _seed_library(tmp_path)
    lib = env['lib']
    course = lib.create_course(term='Spring 2027', title='Ethics')
    project = lib.create_project(title='Atomicity Check', course_id=course['id'])

    # Control characters in passage_id/notes are sanitized cleanly and both usage + work record stay valid.
    res = lib.record_usage({
        'kind': 'inspected',
        'evidence': 'Checked source\x00carefully.',
        'notes': 'Note\x07line',
        'project_id': project['id'],
        'passage_id': 'bad\x00id',
    })
    assert res['work_record_entry']['entry_type'] == 'author_note'
    assert '\x00' not in json.dumps(res['work_record_entry'])
    assert '\x07' not in json.dumps(res['work_record_entry'])
    assert lib.verify_work_record(project['id'])['valid'] is True

    # If upfront payload validation raises, usage.jsonl must NOT be partially mutated.
    usage_before = (lib.state / 'usage.jsonl').read_text(encoding='utf-8')

    def fail_prepare(*args, **kwargs):
        raise ValueError('Simulated payload rejection before write.')

    monkeypatch.setattr(work_records, 'prepare_usage_activity', fail_prepare)
    with pytest.raises(ValueError, match='Simulated payload rejection'):
        lib.record_usage({
            'kind': 'inspected',
            'evidence': 'Should fail before usage.jsonl write.',
            'project_id': project['id'],
        })
    assert (lib.state / 'usage.jsonl').read_text(encoding='utf-8') == usage_before


def test_multi_component_passage_verification_requires_explicit_segment(tmp_path):
    """Verifying a multi-component passage requires choosing a specific --segment."""
    env = _seed_library(tmp_path)
    lib = env['lib']
    root = env['root']
    passage_id = env['paged_passage']

    # Split the passage's blocks into two separately credited segments.
    reading = lib.read(passage_id, context=0)
    blocks = reading['blocks']
    assert len(blocks) >= 2
    segments = [
        {
            'first_block_id': blocks[0]['id'],
            'last_block_id': blocks[0]['id'],
            'text_type': 'editorial',
            'attribution': 'Editorial Heading',
            'bibliography': {'type': 'entry', 'title': 'Opening Heading', 'authors': []},
        },
        {
            'first_block_id': blocks[1]['id'],
            'last_block_id': blocks[-1]['id'],
            'text_type': 'prose',
            'attribution': 'J. Synthetic',
            'bibliography': {
                'type': 'chapter',
                'title': 'Chapter One Body',
                'authors': [{'given': 'J.', 'family': 'Synthetic'}],
            },
        },
    ]
    lib.annotate(
        passage_id,
        {
            'field': 'segments',
            'value': segments,
            'origin': 'user',
            'status': 'confirmed',
            'evidence': 'Verified two separately credited components.',
        },
    )
    cit = lib.cite(passage_id)
    assert len(cit['component_citations']) == 2
    chosen_segment_id = cit['component_citations'][1]['segment_id']

    course = lib.create_course(term='Spring 2027', title='Exegesis')
    project = lib.create_project(title='Multi-Component Paper', course_id=course['id'])

    # Without segment_id: service and HTTP both reject cleanly and record ZERO entries.
    with pytest.raises(ValueError, match='--segment'):
        lib.record_quotation_verification(project['id'], passage_id=passage_id)

    # Mixed / multi-component selection spanning both segments MUST also be refused by service and HTTP.
    unit_blocks = lib.read_unit(env['paged_unit_1'])['blocks']
    mixed_sel = lib.create_selection(
        env['paged_unit_1'],
        [
            {'block_id': unit_blocks[0]['id'], 'start': 0, 'end': len(unit_blocks[0]['text'])},
            {'block_id': unit_blocks[1]['id'], 'start': 0, 'end': min(20, len(unit_blocks[1]['text']))},
        ],
    )
    mixed_cit = lib.cite_selection(mixed_sel['id'])
    assert mixed_cit['metadata_scope'] == 'mixed'
    assert len(mixed_cit['component_citations']) == 2
    with pytest.raises(ValueError, match='multiple separately credited source components'):
        lib.record_quotation_verification(project['id'], selection_id=mixed_sel['id'])

    app = create_app(lib, enable_intake_worker=False)
    with TestClient(app, base_url='http://localhost') as client:
        headers = _csrf_headers(client)
        r_bad = client.post(
            f"/api/projects/{project['id']}/work-record/verify-quotation",
            headers=headers,
            json={'fields': {'scope': 'passage', 'target_id': passage_id}},
        )
        assert r_bad.status_code == 400
        assert '--segment' in r_bad.json()['error']

        r_mixed = client.post(
            f"/api/projects/{project['id']}/work-record/verify-quotation",
            headers=headers,
            json={'fields': {'scope': 'selection', 'target_id': mixed_sel['id']}},
        )
        assert r_mixed.status_code == 400
        assert 'multiple separately credited source components' in r_mixed.json()['error']

    assert lib.project_work_record(project['id'])['verification']['entry_count'] == 1

    # With explicit --segment via CLI: succeeds and captures segment_id + full_note.
    cli_ok = _run_cli(
        root,
        'work-record',
        'verify-quotation',
        project['id'],
        '--passage',
        passage_id,
        '--segment',
        chosen_segment_id,
        '--evidence',
        'Checked prose component wording.',
    )
    assert cli_ok['recorded'] is True
    assert cli_ok['entry']['details']['segment_id'] == chosen_segment_id
    assert cli_ok['entry']['details']['full_note']
    assert lib.verify_work_record(project['id'])['valid'] is True


def test_pending_governance_flushes_before_author_activity_and_enforces_writer_lock_order(tmp_path, monkeypatch):
    """Interrupted work_record_pending_event flushes atomically under writer(lib.state) before WorkRecordStore locks."""
    from contextlib import contextmanager
    from book_library import service as service_mod
    from book_library.work_record.store import WorkRecordStore

    env = _seed_library(tmp_path)
    lib = env['lib']
    course = lib.create_course(term='Spring 2027', title='Ethics')
    pausing_proj = lib.create_project(title='Originally Enabled', course_id=course['id'])
    enabling_proj = lib.create_project(title='Originally Off')
    usage_proj = lib.create_project(title='Usage Before Flush')

    projects_path = lib.state / 'projects.json'
    store_data = json.loads(projects_path.read_text(encoding='utf-8'))

    # Simulate an interrupted pause toggle on pausing_proj (old enabled state still committed, pending pause staged).
    store_data['projects'][pausing_proj['id']]['work_record_pending_event'] = {
        'entry_id': 'wre_pending_pause_001',
        'entry_type': 'work_record_disabled',
        'producer': 'reading_room_ui',
        'summary': 'Paused Project work record. Existing entries remain intact.',
        'details': {'enabled': False, 'retained': True},
        'target_updates': {
            'work_record_enabled': False,
            'title': 'Paused After Pending Flush',
        },
    }
    # Simulate an interrupted enable toggle on enabling_proj (old off state still committed, pending enable staged).
    store_data['projects'][enabling_proj['id']]['work_record_pending_event'] = {
        'entry_id': 'wre_pending_enable_001',
        'entry_type': 'work_record_enabled',
        'producer': 'reading_room_ui',
        'summary': 'Enabled Project work record.',
        'details': {'enabled': True, 'source': 'project'},
        'target_updates': {
            'work_record_enabled': True,
            'title': 'Enabled After Pending Flush',
        },
    }
    # Simulate an interrupted enable toggle on usage_proj to prove record_usage enriches from post-flush projects.json.
    store_data['projects'][usage_proj['id']]['work_record_pending_event'] = {
        'entry_id': 'wre_pending_usage_001',
        'entry_type': 'work_record_enabled',
        'producer': 'reading_room_ui',
        'summary': 'Enabled Project work record.',
        'details': {'enabled': True, 'source': 'project'},
        'target_updates': {
            'work_record_enabled': True,
            'title': 'Usage Enriched After Flush',
        },
    }
    projects_path.write_text(json.dumps(store_data, indent=2) + '\n', encoding='utf-8')

    # Spy on ACTUAL __enter__/__exit__ lock ordering for writer(lib.state) vs WorkRecordStore locks.
    orig_wr_writer = work_records.writer
    orig_svc_writer = service_mod.writer
    orig_write_lock = WorkRecordStore._write_lock
    orig_read_lock = WorkRecordStore._read_lock
    writer_depth = 0
    lock_events: list[tuple[str, str, int]] = []

    @contextmanager
    def tracked_writer(orig_fn, state_dir):
        nonlocal writer_depth
        with orig_fn(state_dir):
            writer_depth += 1
            lock_events.append(('writer', 'enter', writer_depth))
            try:
                yield
            finally:
                lock_events.append(('writer', 'exit', writer_depth))
                writer_depth -= 1

    @contextmanager
    def tracked_wr_lock(orig_fn, label, self, record_dir):
        with orig_fn(self, record_dir):
            lock_events.append((label, 'enter', writer_depth))
            try:
                yield
            finally:
                lock_events.append((label, 'exit', writer_depth))

    monkeypatch.setattr(work_records, 'writer', lambda state_dir: tracked_writer(orig_wr_writer, state_dir))
    monkeypatch.setattr(service_mod, 'writer', lambda state_dir: tracked_writer(orig_svc_writer, state_dir))
    monkeypatch.setattr(
        WorkRecordStore,
        '_write_lock',
        lambda self, record_dir: tracked_wr_lock(orig_write_lock, 'wr_write_lock', self, record_dir),
    )
    monkeypatch.setattr(
        WorkRecordStore,
        '_read_lock',
        lambda self, record_dir: tracked_wr_lock(orig_read_lock, 'wr_read_lock', self, record_dir),
    )

    # 1. mark_read on pausing_proj flushes pause FIRST, commits disabled state, and records NO reading entry.
    paused_res = lib.mark_read(pausing_proj['id'], unit_id=env['paged_unit_1'])
    assert paused_res['recorded'] is False
    assert paused_res['work_record_enabled'] is False
    assert paused_res['project_title'] == 'Paused After Pending Flush'

    # 2. mark_read on enabling_proj flushes enable FIRST, then appends the author entry using the flushed title.
    enabled_res = lib.mark_read(enabling_proj['id'], unit_id=env['paged_unit_1'])
    assert enabled_res['recorded'] is True
    assert enabled_res['work_record_enabled'] is True
    assert enabled_res['project_title'] == 'Enabled After Pending Flush'
    assert 'Enabled After Pending Flush' in enabled_res['message']

    # 3. record_quotation_verification & direct record_project_activity also acquire writer before WorkRecordStore.
    qv_res = lib.record_quotation_verification(enabling_proj['id'], unit_id=env['paged_unit_1'])
    assert qv_res['recorded'] is True
    direct_res = lib.record_project_activity(
        enabling_proj['id'],
        actor=Actor.user(),
        entry_type='author_note',
        summary='Direct lock-order check.',
        producer='reading_room_cli',
    )
    assert direct_res is not None

    # 4. record_usage on usage_proj flushes pending enable AND enriches response from post-flush projects.json.
    usage_res = lib.record_usage({
        'work_id': env['paged_work']['id'],
        'passage_id': env['paged_passage'],
        'project_id': usage_proj['id'],
        'kind': 'inspected',
        'evidence': 'Checked after pending governance flush.',
    })
    assert usage_res['work_record_entry']['entry_type'] == 'author_note'
    assert usage_res['project_summary']['title'] == 'Usage Enriched After Flush'
    assert usage_res['project_summary']['work_record_enabled'] is True

    # Verify strict writer -> WorkRecordStore lock ordering across EVERY write-path lock acquisition.
    wr_lock_enters = [
        depth for kind, phase, depth in lock_events if kind in ('wr_write_lock', 'wr_read_lock') and phase == 'enter'
    ]
    wr_write_enters = [depth for kind, phase, depth in lock_events if kind == 'wr_write_lock' and phase == 'enter']
    assert len(wr_write_enters) >= 5
    assert len(wr_lock_enters) >= 5
    assert all(depth > 0 for depth in wr_lock_enters), f'Out-of-order lock events: {lock_events}'
    assert writer_depth == 0

    # Stop tracking read-only verification calls below.
    monkeypatch.undo()

    wr_paused = lib.project_work_record(pausing_proj['id'])
    assert wr_paused['verification']['valid'] is True
    assert [e['entry_type'] for e in wr_paused['entries']] == ['work_record_enabled', 'work_record_disabled']
    assert wr_paused['entries'][-1]['entry_id'] == 'wre_pending_pause_001'
    assert lib.project(pausing_proj['id'])['work_record_enabled'] is False

    wr_enabled = lib.project_work_record(enabling_proj['id'])
    assert wr_enabled['verification']['valid'] is True
    assert [e['entry_type'] for e in wr_enabled['entries']] == [
        'work_record_enabled',
        'reading_marked',
        'quotation_verified',
        'author_note',
    ]
    assert wr_enabled['entries'][0]['entry_id'] == 'wre_pending_enable_001'

    wr_usage = lib.project_work_record(usage_proj['id'])
    assert wr_usage['verification']['valid'] is True
    assert [e['entry_type'] for e in wr_usage['entries']] == ['work_record_enabled', 'author_note']
    assert wr_usage['entries'][0]['entry_id'] == 'wre_pending_usage_001'


def test_semantic_validation_unpaired_surrogates_and_mixed_provisional_review_fields(tmp_path):
    """Semantic invariants, agent rejection on author-only APIs, surrogates, review replay, and facet labels."""
    env = _seed_library(tmp_path)
    lib = env['lib']
    work_id = env['paged_work']['id']
    course = lib.create_course(term='Spring 2027', title='Theology')
    enabled_proj = lib.create_project(title='Hardened Record', course_id=course['id'])
    disabled_proj = lib.create_project(title='Disabled Record')

    # 1. validate_entry_semantics rejects forbidden actor/category/attestation combinations upfront even on disabled project.
    with pytest.raises(ValueError, match='author_work'):
        lib.record_project_activity(
            disabled_proj['id'],
            actor=Actor.agent('Local MCP Agent'),
            entry_type='agent_action',
            category='author_work',
            summary='Invalid category for agent.',
        )
    with pytest.raises(ValueError, match='user_attested'):
        lib.record_project_activity(
            disabled_proj['id'],
            actor=Actor.user(),
            entry_type='manual_ai_entry',
            category='ai_assistance',
            attestation='system_recorded',
            summary='Manual entry missing user attestation.',
        )
    assert not (lib.state / WORK_RECORDS_DIRNAME / disabled_proj['id']).exists()

    # 1b. Author-only helpers (mark_read & record_quotation_verification) refuse Actor.agent upfront and write nothing.
    count_before_agent = lib.project_work_record(enabled_proj['id'])['verification']['entry_count']
    with pytest.raises(ValueError, match='user actor'):
        lib.mark_read(enabled_proj['id'], unit_id=env['paged_unit_1'], actor=Actor.agent('MCP Bot'))
    with pytest.raises(ValueError, match='user actor'):
        lib.record_quotation_verification(
            enabled_proj['id'], unit_id=env['paged_unit_1'], actor=Actor.agent('MCP Bot')
        )
    assert lib.project_work_record(enabled_proj['id'])['verification']['entry_count'] == count_before_agent

    # 2. Unpaired UTF-16 surrogates are rejected upfront in explicit mark_read notes and sanitized in activity builders.
    with pytest.raises(ValueError, match='unpaired Unicode surrogate'):
        lib.mark_read(enabled_proj['id'], unit_id=env['paged_unit_1'], note='Bad\ud800note')
    usage_entry = work_records.record_usage_activity(
        lib,
        enabled_proj['id'],
        {
            'id': 'use_surrogate_001',
            'kind': 'inspected',
            'evidence': 'Checked\ud800source text.',
            'notes': 'Draft\udfffnote.',
            'passage_id': 'bad\ud800id',
        },
        producer='reading_room_ui',
    )
    assert usage_entry is not None
    assert usage_entry['entry_type'] == 'author_note'
    assert lib.verify_work_record(enabled_proj['id'])['valid'] is True
    exported_utf8 = lib.export_work_record(enabled_proj['id'], fmt='html')['content'].encode('utf-8')
    assert b'Draftnote.' in exported_utf8

    # 3. Mixed verified + provisional Guided Review apply never labels provisional fields as verified,
    #    and persists work_record_entry into the draft receipt so duplicate replays preserve it without double-appending.
    draft = lib.review_draft(work_id)
    ctx = lib.review_context(work_id)
    lib.save_review_draft(
        work_id,
        {
            'bibliography.publisher': {
                'value': 'Verified Synthetic Press',
                'evidence': 'Checked synthetic title page.',
                'verified': True,
            },
            'bibliography.year': {
                'value': '2026',
                'evidence': 'Catalog clue awaiting verification.',
                'verified': False,
            },
        },
        revision=ctx['revision'],
        expected_version=draft['version'],
    )
    receipt = lib.apply_review(
        work_id,
        ['bibliography.publisher', 'bibliography.year'],
        revision=ctx['revision'],
        expected_version=draft['version'] + 1,
        request_id='req-mixed-001',
        project_id=enabled_proj['id'],
        producer='reading_room_ui',
    )
    entry = receipt['work_record_entry']
    assert entry['entry_type'] == 'citation_verified'
    assert entry['details']['status'] == 'mixed'
    assert entry['details']['verified_fields'] == ['bibliography.publisher']
    assert entry['details']['provisional_fields'] == ['bibliography.year']
    assert 'provisional bibliography.year' in entry['summary']

    count_after_apply = lib.project_work_record(enabled_proj['id'])['verification']['entry_count']
    replay = lib.apply_review(
        work_id,
        ['bibliography.publisher', 'bibliography.year'],
        revision=ctx['revision'],
        expected_version=draft['version'] + 1,
        request_id='req-mixed-001',
        project_id=enabled_proj['id'],
        producer='reading_room_ui',
    )
    assert replay['duplicate'] is True
    assert replay['work_record_entry'] == entry
    assert lib.project_work_record(enabled_proj['id'])['verification']['entry_count'] == count_after_apply

    html_export = lib.export_work_record(enabled_proj['id'], fmt='html')['content']
    assert 'Verified fields' in html_export
    assert 'Provisional fields' in html_export

    # 4. Guided Review confirming ONLY non-citation facets (e.g. profile.subjects) records author_note, NOT citation_verified.
    draft2 = lib.review_draft(work_id)
    ctx2 = lib.review_context(work_id)
    lib.save_review_draft(
        work_id,
        {
            'profile.subjects': {
                'value': ['Synthetic ethics', 'River studies'],
                'evidence': 'Confirmed topics from table of contents.',
                'verified': True,
            },
        },
        revision=ctx2['revision'],
        expected_version=draft2['version'],
    )
    facet_receipt = lib.apply_review(
        work_id,
        ['profile.subjects'],
        revision=ctx2['revision'],
        expected_version=draft2['version'] + 1,
        request_id='req-facet-only-001',
        project_id=enabled_proj['id'],
        producer='reading_room_ui',
    )
    facet_entry = facet_receipt['work_record_entry']
    assert facet_entry['entry_type'] == 'author_note'
    assert facet_entry['details']['status'] == 'confirmed'
    assert facet_entry['details']['verified_fields'] == ['profile.subjects']
    assert lib.verify_work_record(enabled_proj['id'])['valid'] is True


def test_corrupt_projects_store_never_breaks_citation_bibliography_metadata_or_review_views(tmp_path):
    """Corrupt projects.json surfaces projects_error cleanly on optional project-picker views."""
    env = _seed_library(tmp_path)
    lib = env['lib']
    work_id = env['paged_work']['id']
    course = lib.create_course(term='Spring 2027', title='Ethics')
    proj = lib.create_project(title='Healthy Before Corruption', course_id=course['id'])

    # Corrupt .library/projects.json on disk.
    (lib.state / 'projects.json').write_text('{not valid json', encoding='utf-8')

    app = create_app(lib, enable_intake_worker=False)
    with TestClient(app, base_url='http://localhost') as client:
        for path in [
            f"/api/ui/read/{env['paged_passage']}",
            f"/api/ui/units/{env['paged_unit_1']}",
            f"/api/ui/cite/{env['paged_passage']}",
            f"/api/ui/cite/unit/{env['paged_unit_1']}",
            f"/api/ui/bibliography/{work_id}",
            f"/api/ui/metadata/{work_id}?work={work_id}",
            f"/api/ui/review/{work_id}",
        ]:
            resp = client.get(path)
            assert resp.status_code == 200, path
            data = resp.json()['data']
            assert data['projects'] == []
            assert 'projects store' in data['projects_error'].lower()

        # Linked write targeting a project MUST still fail closed (400) rather than silently succeeding.
        headers = _csrf_headers(client)
        r_mark = client.post(
            f"/api/projects/{proj['id']}/work-record/mark-read",
            headers=headers,
            json={'fields': {'scope': 'unit', 'target_id': env['paged_unit_1']}},
        )
        assert r_mark.status_code == 400


def test_boundary_validation_rejects_non_passage_segment_surrogate_locators_and_falsy_non_strings(tmp_path):
    """Fail-closed boundaries: reject --segment on unit/selection, surrogates in locators, non-string fields, and ordinal locators."""
    env = _seed_library(tmp_path)
    lib = env['lib']
    course = lib.create_course(term='Spring 2027', title='Boundary Checks')
    proj = lib.create_project(title='Strict Validation', course_id=course['id'])

    unit_blocks = lib.read_unit(env['paged_unit_1'])['blocks']
    sel = lib.create_selection(
        env['paged_unit_1'],
        [{'block_id': unit_blocks[1]['id'], 'start': 0, 'end': 12}],
    )
    count_before = lib.project_work_record(proj['id'])['verification']['entry_count']

    # 1. --segment is rejected on non-passage scopes across service and HTTP.
    with pytest.raises(ValueError, match='--segment applies only to passage'):
        lib.record_quotation_verification(proj['id'], unit_id=env['paged_unit_1'], segment_id='seg_1')
    with pytest.raises(ValueError, match='--segment applies only to passage'):
        lib.record_quotation_verification(proj['id'], selection_id=sel['id'], segment_id='seg_1')

    app = create_app(lib, enable_intake_worker=False)
    with TestClient(app, base_url='http://localhost') as client:
        headers = _csrf_headers(client)
        r_seg = client.post(
            f"/api/projects/{proj['id']}/work-record/verify-quotation",
            headers=headers,
            json={'fields': {'scope': 'unit', 'target_id': env['paged_unit_1'], 'segment_id': 'seg_1'}},
        )
        assert r_seg.status_code == 400
        assert '--segment applies only to passage' in r_seg.json()['error']

    # 2. Unpaired UTF-16 surrogates in supplied locator value/evidence fail closed upfront.
    with pytest.raises(ValueError, match='unpaired Unicode surrogate'):
        lib.record_quotation_verification(
            proj['id'],
            unit_id=env['paged_unit_1'],
            locator={'type': 'page', 'value': '\ud800', 'verified': True, 'evidence': 'Checked title page.'},
        )
    with pytest.raises(ValueError, match='unpaired Unicode surrogate'):
        lib.record_quotation_verification(
            proj['id'],
            unit_id=env['paged_unit_1'],
            locator={'type': 'page', 'value': '42', 'verified': True, 'evidence': 'Page 42\udfff note.'},
        )

    # 3. Falsy non-strings (0, [], False) are rejected instead of silently coerced to empty strings or None.
    with pytest.raises(ValueError, match='must be text'):
        lib.mark_read(proj['id'], unit_id=env['paged_unit_1'], note=0)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match='must be text'):
        lib.record_quotation_verification(proj['id'], unit_id=env['paged_unit_1'], evidence=[])  # type: ignore[arg-type]
    with pytest.raises(ValueError, match='Invalid project identifier'):
        work_records.prepare_usage_activity(lib, [], {'kind': 'inspected'})  # type: ignore[arg-type]
    assert work_records.prepare_usage_activity(lib, '   ', {'kind': 'inspected'}) is None

    # 4. Parenthesized block ordinals are never recorded as citation locators; blank/surrogate review evidence is omitted.
    usage_payload = work_records.prepare_usage_activity(
        lib,
        proj['id'],
        {'id': 'use_ord', 'kind': 'inspected', 'location': 'Chapter 1 (block 12)', 'evidence': 'Checked.'},
    )
    assert usage_payload is not None
    assert 'locator' not in usage_payload['details']

    review_payload = work_records.prepare_review_apply_activity(
        lib,
        proj['id'],
        env['paged_work']['id'],
        [
            {'field': 'bibliography', 'review_field': 'bibliography.publisher', 'status': 'confirmed', 'evidence': '\ud800'},
            {'field': 'bibliography', 'review_field': 'bibliography.year', 'status': 'confirmed', 'evidence': 'Title page.'},
        ],
    )
    assert review_payload is not None
    assert review_payload['details']['evidence'] == 'Title page.'

    assert lib.project_work_record(proj['id'])['verification']['entry_count'] == count_before


def test_agent_annotations_and_review_entries_never_claim_author_verification(tmp_path):
    """Agent-attributed annotations and review batches record under ai_assistance without 'Verified' summaries."""
    env = _seed_library(tmp_path)
    lib = env['lib']
    root = env['root']
    work_id = env['paged_work']['id']
    course = lib.create_course(term='Spring 2027', title='Attribution Honesty')
    proj = lib.create_project(title='Agent Citation Check', course_id=course['id'])

    # 1. CLI annotate with --origin codex and default --status confirmed records agent_citation without 'Verified'.
    cli_res = _run_cli(
        root,
        'annotate',
        work_id,
        '--field',
        'bibliography',
        '--value',
        json.dumps({'publisher': 'Synthetic Agent Press'}),
        '--evidence',
        'Parsed from title page scan.',
        '--origin',
        'codex',
        '--project',
        proj['id'],
    )
    agent_entry = cli_res['work_record_entry']
    assert agent_entry['actor'] == {'kind': 'agent', 'id': 'agent_codex', 'name': 'Codex'}
    assert agent_entry['category'] == 'ai_assistance'
    assert agent_entry['entry_type'] == 'agent_citation'
    assert 'verified' not in agent_entry['summary'].lower()
    assert 'Recorded bibliography annotation' in agent_entry['summary']

    # 2. Agent-attributed prepare_review_apply_activity also never emits 'Verified' summary or verified_fields.
    review_payload = work_records.prepare_review_apply_activity(
        lib,
        proj['id'],
        work_id,
        [
            {
                'field': 'bibliography',
                'review_field': 'bibliography.publisher',
                'status': 'confirmed',
                'evidence': 'Agent-parsed publisher.',
            },
        ],
        actor=Actor.agent('Codex'),
        producer='reading_room_cli',
    )
    assert review_payload is not None
    assert review_payload['entry_type'] == 'agent_citation'
    assert review_payload['category'] == 'ai_assistance'
    assert 'verified' not in review_payload['summary'].lower()
    assert 'verified_fields' not in review_payload['details']
    assert review_payload['details']['fields'] == ['bibliography.publisher']


def test_post_commit_work_record_confirmation_preserved_on_disk_guard_warnings(tmp_path, monkeypatch):
    """Post-commit disk-guard refresh warnings preserve the committed work-record entry confirmation."""
    from book_library.disk_guard import InsufficientDiskSpace

    env = _seed_library(tmp_path)
    lib = env['lib']
    work_id = env['paged_work']['id']
    course = lib.create_course(term='Spring 2027', title='Disk Guard Honesty')
    proj = lib.create_project(title='Disk Guard Confirmation', course_id=course['id'])

    # 1. Guided Review apply: disk_guard refresh_error preserves committed work_record_entry notice.
    draft = lib.review_draft(work_id)
    ctx = lib.review_context(work_id)
    lib.save_review_draft(
        work_id,
        {
            'title': {
                'value': 'Synthetic Paged Treatise Revised',
                'evidence': 'Checked title page.',
                'verified': True,
            },
        },
        revision=ctx['revision'],
        expected_version=draft['version'],
    )

    real_apply = lib.apply_review

    def apply_with_disk_guard(*args, **kwargs):
        receipt = real_apply(*args, **kwargs)
        return {
            **receipt,
            'refresh_pending': True,
            'disk_guard': True,
            'refresh_error': 'Selected corrections saved to the library, but search refresh could not start due to low disk space.',
        }

    monkeypatch.setattr(lib, 'apply_review', apply_with_disk_guard)

    app = create_app(lib, enable_intake_worker=False)
    with TestClient(app, base_url='http://localhost') as client:
        headers = _csrf_headers(client)
        r_before = client.get(f'/api/ui/review/{work_id}').json()['data']
        r_apply = client.post(
            f'/api/ui/review/{work_id}/apply',
            headers=headers,
            json={
                'fields': {
                    'request_id': r_before['request_id'],
                    'revision': r_before['review']['revision'],
                    'version': str(r_before['draft']['version']),
                    'count': '1',
                    'field_0': 'title',
                    'selected_0': 'yes',
                    'project_id': proj['id'],
                },
            },
        )
        assert r_apply.status_code == 200
        msg = r_apply.json()['data']['message']
        assert 'low disk space' in msg
        assert 'Recorded in Project work record (entry #2).' in msg

        # 2. Metadata save: InsufficientDiskSpace during post-save sync also preserves work-record confirmation.
        def fail_sync(*args, **kwargs):
            raise InsufficientDiskSpace(
                'Need more free disk space.',
                build='exact',
                free_bytes=1024,
                safety_margin_bytes=2048,
                available_for_build_bytes=0,
                estimated_peak_bytes=4096,
                shortfall_bytes=4096,
                details={'exact_published': False},
            )

        monkeypatch.setattr(lib, 'sync', fail_sync)
        r_meta = client.post(
            f'/api/ui/metadata/{work_id}',
            headers=headers,
            json={
                'fields': {
                    'work_id': work_id,
                    'section_offset': '0',
                    'field': 'notes',
                    'value': 'Saved note before disk guard.',
                    'evidence': 'Checked preface.',
                    'project_id': proj['id'],
                },
            },
        )
        assert r_meta.status_code == 507
        err_msg = r_meta.json()['error']
        assert 'Your correction was saved' in err_msg
        assert 'Recorded in Project work record (entry #3).' in err_msg
        assert 'Need more free disk space.' in err_msg
