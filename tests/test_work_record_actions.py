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
    work_records_dir = lib.state / WORK_RECORDS_DIRNAME
    record_dir = work_records_dir / standalone['id']
    assert not work_records_dir.exists()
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

    # CRITICAL INVARIANT: neither the shared work-records directory nor the Project subdirectory is ever created.
    assert not work_records_dir.exists()
    assert not record_dir.exists()
    wr = lib.project_work_record(standalone['id'])
    assert wr['enabled'] is False
    assert wr['verification']['status'] == 'empty'
    assert wr['verification']['entry_count'] == 0
    assert not work_records_dir.exists()
    assert not record_dir.exists()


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

    # Tampered log and primary event logs all remain untouched after the rejected HTTP requests.
    assert log_path.read_text(encoding='utf-8') == tampered_bytes
    assert ((lib.state / 'selections.jsonl').read_text() if (lib.state / 'selections.jsonl').exists() else '') == selections_before
    assert ((lib.state / 'usage.jsonl').read_text() if (lib.state / 'usage.jsonl').exists() else '') == usage_before
    assert ((lib.state / 'curation.jsonl').read_text() if (lib.state / 'curation.jsonl').exists() else '') == curation_before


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
        assert lib.bibliography_record(work_id)['record'].get('year') == '2026'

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

    # Control characters in notes/evidence are stripped cleanly, and invalid source IDs are
    # omitted and flagged as unresolved rather than rewritten into different identifiers.
    res = lib.record_usage({
        'kind': 'inspected',
        'evidence': 'Checked source\x00carefully.',
        'notes': 'Note\x07line',
        'project_id': project['id'],
        'passage_id': 'bad\x00id',
    })
    entry = res['work_record_entry']
    details = entry['details']
    assert entry['entry_type'] == 'author_note'
    assert details['note'] == 'Noteline'
    assert details['evidence'] == 'Checked sourcecarefully.'
    assert 'passage_id' not in details
    assert 'target_id' not in details
    assert details['unresolved_target'] is True
    assert details['verified_by_library'] is False
    assert lib.verify_work_record(project['id'])['valid'] is True

    # Valid source identifiers are preserved verbatim with verified_by_library=True.
    valid_res = lib.record_usage({
        'kind': 'inspected',
        'evidence': 'Verified valid source passage.',
        'notes': 'Clean note.',
        'project_id': project['id'],
        'work_id': env['paged_work']['id'],
        'passage_id': env['paged_passage'],
    })
    valid_details = valid_res['work_record_entry']['details']
    assert valid_details['passage_id'] == env['paged_passage']
    assert valid_details['target_id'] == env['paged_passage']
    assert valid_details['work_id'] == env['paged_work']['id']
    assert valid_details['verified_by_library'] is True
    assert 'unresolved_target' not in valid_details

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
    assert lib.selection_has_multiple_components(mixed_sel['id']) is True
    assert lib.unit_has_multiple_components(env['paged_unit_1']) is True
    assert lib.unit_has_multiple_components(env['unpaged_unit_1']) is False
    with pytest.raises(ValueError, match='multiple separately credited source components'):
        lib.record_quotation_verification(project['id'], selection_id=mixed_sel['id'])
    # Multi-component reading unit MUST also be refused by service, CLI, and HTTP.
    with pytest.raises(ValueError, match='separately credited source components'):
        lib.record_quotation_verification(project['id'], unit_id=env['paged_unit_1'])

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

        r_unit_multi = client.post(
            f"/api/projects/{project['id']}/work-record/verify-quotation",
            headers=headers,
            json={'fields': {'scope': 'unit', 'target_id': env['paged_unit_1']}},
        )
        assert r_unit_multi.status_code == 400
        assert 'separately credited source components' in r_unit_multi.json()['error']

        # UI payloads expose multiple_components so SelectionPage and CitationPage hide impossible verify controls.
        r_sel_page = client.get(f"/api/ui/selections/{mixed_sel['id']}")
        assert r_sel_page.status_code == 200
        assert r_sel_page.json()['data']['multiple_components'] is True

        r_unit_cite_page = client.get(f"/api/ui/cite/unit/{env['paged_unit_1']}")
        assert r_unit_cite_page.status_code == 200
        assert r_unit_cite_page.json()['data']['multiple_components'] is True

        r_plain_unit_cite = client.get(f"/api/ui/cite/unit/{env['unpaged_unit_1']}")
        assert r_plain_unit_cite.status_code == 200
        assert r_plain_unit_cite.json()['data']['multiple_components'] is False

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

    # Verify both work-record entries persisted intact on disk at the reported sequence numbers.
    persisted = lib.project_work_record(proj['id'])
    assert persisted['verification']['valid'] is True
    assert persisted['verification']['entry_count'] == 3
    by_seq = {entry['seq']: entry for entry in persisted['entries']}
    assert by_seq[2]['entry_type'] == 'citation_verified'
    assert by_seq[2]['details']['confirmed_title'] == 'Synthetic Paged Treatise Revised'
    assert by_seq[3]['entry_type'] == 'author_note'
    assert by_seq[3]['details']['note'] == 'Saved note before disk guard.'


def test_shared_recorder_enforces_author_only_entry_types_and_cli_openapi_contracts(
    tmp_path, monkeypatch, capsys
):
    """Shared recorder rejects agent actors for author-only types, CLI rejects inapplicable mark-read options, and OpenAPI documents actual error shapes."""
    env = _seed_library(tmp_path)
    lib = env['lib']
    root = env['root']
    course = lib.create_course(term='Spring 2027', title='Church History')
    proj = lib.create_project(title='Contract Checks', course_id=course['id'])

    # 1. Shared recorder rejects Agent actor for all author-only entry types while allowing agent_citation.
    for author_only_type in (
        'quotation_verified',
        'reading_marked',
        'citation_verified',
        'selection_created',
        'author_note',
    ):
        with pytest.raises(ValueError, match='user actor'):
            lib.record_project_activity(
                proj['id'],
                actor=Actor.agent('Codex'),
                entry_type=author_only_type,
                summary=f'Attempted agent {author_only_type}.',
                producer='mcp_server',
            )
    assert lib.project_work_record(proj['id'])['verification']['entry_count'] == 1

    agent_entry = lib.record_project_activity(
        proj['id'],
        actor=Actor.agent('Codex'),
        entry_type='agent_citation',
        summary='Drafted candidate Chicago citation for review.',
        producer='mcp_server',
    )
    assert agent_entry is not None
    assert agent_entry['category'] == 'ai_assistance'
    assert agent_entry['entry_type'] == 'agent_citation'

    # 2. CLI mark-read rejects --selection, --segment, --locator, and --evidence before recording.
    unit_blocks = lib.read_unit(env['paged_unit_1'])['blocks']
    body_block = next(b for b in unit_blocks if 'Copper birds' in b['text'])
    sel = lib.create_selection(
        env['paged_unit_1'],
        [{'block_id': body_block['id'], 'start': 0, 'end': 12}],
    )
    count_before = lib.project_work_record(proj['id'])['verification']['entry_count']
    for bad_args, expected_flag in (
        (['--unit', env['paged_unit_1'], '--selection', sel['id']], '--selection'),
        (['--passage', env['paged_passage'], '--segment', 'seg_1'], '--segment'),
        (['--unit', env['paged_unit_1'], '--locator', '42'], '--locator'),
        (['--unit', env['paged_unit_1'], '--evidence', 'Checked page'], '--evidence'),
    ):
        code, _, err = _cli_main(
            monkeypatch,
            capsys,
            root,
            'work-record',
            'mark-read',
            proj['id'],
            *bad_args,
        )
        assert code == 1
        assert expected_flag in err
    assert lib.project_work_record(proj['id'])['verification']['entry_count'] == count_before

    # 3. OpenAPI schema declares actual 400/403/404/409 UiError responses and omits inapplicable 422.
    app = create_app(lib, enable_intake_worker=False)
    schema = app.openapi()
    for path in (
        '/api/projects/{project_id}/work-record/mark-read',
        '/api/projects/{project_id}/work-record/verify-quotation',
    ):
        responses = schema['paths'][path]['post']['responses']
        assert '422' not in responses
        for status_code in ('400', '403', '404', '409'):
            assert status_code in responses
            ref = responses[status_code]['content']['application/json']['schema']['$ref']
            assert ref == '#/components/schemas/UiError'


def test_confirmed_title_and_untyped_usage_location_provenance(tmp_path):
    """Confirmed title annotations capture the new title, and untyped usage locations stay separate from citation locators."""
    env = _seed_library(tmp_path)
    lib = env['lib']
    work_id = env['paged_work']['id']
    old_title = env['paged_work']['title']
    course = lib.create_course(term='Spring 2027', title='Exegesis')
    proj = lib.create_project(title='Provenance Study', course_id=course['id'])

    # 1. Replacing Old Title with New Confirmed Title records confirmed_title and names it in summary & export.
    ann = lib.annotate(
        work_id,
        {
            'field': 'title',
            'value': 'Confirmed Revised Title',
            'origin': 'user',
            'status': 'confirmed',
            'evidence': 'Verified on title page.',
        },
        project_id=proj['id'],
        producer='reading_room_ui',
    )
    entry = ann['work_record_entry']
    assert entry['entry_type'] == 'citation_verified'
    assert entry['details']['confirmed_title'] == 'Confirmed Revised Title'
    assert 'Confirmed Revised Title' in entry['summary']
    assert old_title in entry['summary']

    # Provisional title update uses updated_title, not confirmed_title.
    prov_ann = lib.annotate(
        work_id,
        {
            'field': 'title',
            'value': 'Draft Working Title',
            'origin': 'user',
            'status': 'provisional',
            'evidence': 'Tentative catalog check.',
        },
        project_id=proj['id'],
    )
    assert prov_ann['work_record_entry']['entry_type'] == 'author_note'
    assert prov_ann['work_record_entry']['details']['updated_title'] == 'Draft Working Title'
    assert 'confirmed_title' not in prov_ann['work_record_entry']['details']

    # 2. Untyped usage location ("Character offset 120") stays in usage_location, NEVER details['locator'].
    offset_usage = lib.record_usage({
        'kind': 'inspected',
        'work_id': work_id,
        'location': 'Character offset 120',
        'evidence': 'Inspected passage text.',
        'project_id': proj['id'],
    })
    offset_details = offset_usage['work_record_entry']['details']
    assert 'locator' not in offset_details
    assert offset_details['usage_location'] == 'Character offset 120'

    # 3. Supported typed locator from record_target_usage populates details['locator'] and printed_page.
    paged_usage = lib.record_target_usage(
        'unit',
        env['paged_unit_1'],
        {'kind': 'used', 'project_id': proj['id'], 'notes': 'Cited paged EPUB unit.'},
    )
    paged_details = paged_usage['work_record_entry']['details']
    assert paged_details['locator']
    assert paged_details['locator_type'] == 'page'
    assert paged_details['printed_page']
    assert 'usage_location' not in paged_details

    html_export = lib.export_work_record(proj['id'], fmt='html')['content']
    assert 'Confirmed title' in html_export
    assert 'Confirmed Revised Title' in html_export
    assert 'Source context' in html_export
    assert 'Character offset 120' in html_export
    assert lib.verify_work_record(proj['id'])['valid'] is True


def test_dual_log_crash_recovery_prevents_orphaned_entries_and_duplicates(tmp_path, monkeypatch):
    """Simulated work-record append failures across review apply, annotate, usage, and selections recover idempotently without losing entries or duplicating rows."""
    from book_library import review as review_mod
    from book_library.work_record import WorkRecordStore

    env = _seed_library(tmp_path)
    lib = env['lib']
    work_id = env['paged_work']['id']
    course = lib.create_course(term='Spring 2027', title='Systematic Theology')
    proj = lib.create_project(title='Crash Recovery Paper', course_id=course['id'])
    pending_file = work_records.pending_activities_path(lib, proj['id'])

    real_append = WorkRecordStore.append

    def fail_append_once():
        state = {'fired': False}

        def wrapped(self, *args, **kwargs):
            if not state['fired']:
                state['fired'] = True
                raise OSError('Simulated work-record disk write failure.')
            return real_append(self, *args, **kwargs)

        return state, wrapped

    # 1. Guided Review apply_review: failure during work-record append leaves curation saved,
    #    does NOT save draft receipt, and retries recover the missing entry once (even without project_id).
    draft = lib.review_draft(work_id)
    ctx = lib.review_context(work_id)
    lib.save_review_draft(
        work_id,
        {
            'bibliography.publisher': {
                'value': 'Crash Safe Press',
                'evidence': 'Verified on imprint page.',
                'verified': True,
            },
        },
        revision=ctx['revision'],
        expected_version=draft['version'],
    )
    draft_after = lib.review_draft(work_id)
    ctx_after = lib.review_context(work_id)
    fault1, wrapped1 = fail_append_once()
    monkeypatch.setattr(WorkRecordStore, 'append', wrapped1)
    with pytest.raises(OSError, match='Simulated work-record disk write failure'):
        lib.apply_review(
            work_id,
            ['bibliography.publisher'],
            revision=ctx_after['revision'],
            expected_version=draft_after['version'],
            request_id='req_crash_recover_1',
            project_id=proj['id'],
            producer='reading_room_ui',
        )
    assert fault1['fired'] is True
    assert pending_file.exists()
    assert not any(
        r.get('request_id') == 'req_crash_recover_1'
        for r in lib.review_draft(work_id).get('applications', [])
    )

    # Persistent failure on retry MUST still raise and NEVER report success or save draft receipt.
    def always_fail(self, *args, **kwargs):
        raise OSError('Persistent work-record write failure.')

    monkeypatch.setattr(WorkRecordStore, 'append', always_fail)
    with pytest.raises(OSError, match='Persistent work-record write failure'):
        lib.apply_review(
            work_id,
            ['bibliography.publisher'],
            revision=ctx_after['revision'],
            expected_version=draft_after['version'],
            request_id='req_crash_recover_1',
            project_id=proj['id'],
            producer='reading_room_ui',
        )
    assert not any(
        r.get('request_id') == 'req_crash_recover_1'
        for r in lib.review_draft(work_id).get('applications', [])
    )

    # Restoring WorkRecordStore.append lets retry recover the missing entry once (even if project_id omitted).
    monkeypatch.setattr(WorkRecordStore, 'append', real_append)
    recovered_receipt = lib.apply_review(
        work_id,
        ['bibliography.publisher'],
        revision=ctx_after['revision'],
        expected_version=draft_after['version'],
        request_id='req_crash_recover_1',
        producer='reading_room_ui',
    )
    assert recovered_receipt['duplicate'] is True
    assert recovered_receipt['work_record_entry']['entry_type'] == 'citation_verified'
    assert recovered_receipt['work_record_entry']['details']['verified_fields'] == ['bibliography.publisher']
    assert not pending_file.exists()

    # Repeated replay returns same work_record_entry without duplicating entries.
    count_after_review = lib.project_work_record(proj['id'])['verification']['entry_count']
    replay_receipt = lib.apply_review(
        work_id,
        ['bibliography.publisher'],
        revision=ctx_after['revision'],
        expected_version=draft_after['version'],
        request_id='req_crash_recover_1',
        project_id=proj['id'],
        producer='reading_room_ui',
    )
    assert replay_receipt['duplicate'] is True
    assert replay_receipt['work_record_entry']['entry_id'] == recovered_receipt['work_record_entry']['entry_id']
    assert lib.project_work_record(proj['id'])['verification']['entry_count'] == count_after_review

    # 2. Library.record_usage with stable id: failure during work-record append recovers on duplicate-id retry.
    fault2, wrapped2 = fail_append_once()
    monkeypatch.setattr(WorkRecordStore, 'append', wrapped2)
    with pytest.raises(OSError, match='Simulated work-record disk write failure'):
        lib.record_usage({
            'id': 'use_crash_stable_1',
            'kind': 'selected',
            'work_id': work_id,
            'evidence': 'Selected for seminar outline.',
            'project_id': proj['id'],
        })
    assert fault2['fired'] is True
    assert pending_file.exists()
    monkeypatch.setattr(WorkRecordStore, 'append', real_append)

    usage_retry = lib.record_usage({
        'id': 'use_crash_stable_1',
        'kind': 'selected',
        'work_id': work_id,
        'evidence': 'Selected for seminar outline.',
        'project_id': proj['id'],
    })
    assert usage_retry['duplicate'] is True
    assert usage_retry['work_record_entry']['entry_type'] == 'author_note'
    assert usage_retry['work_record_entry']['details']['usage_id'] == 'use_crash_stable_1'
    assert not pending_file.exists()
    count_after_usage = lib.project_work_record(proj['id'])['verification']['entry_count']

    # Second duplicate retry adds zero extra work-record entries and leaves one usage.jsonl row.
    usage_retry_2 = lib.record_usage({
        'id': 'use_crash_stable_1',
        'kind': 'selected',
        'work_id': work_id,
        'evidence': 'Selected for seminar outline.',
        'project_id': proj['id'],
    })
    assert usage_retry_2['duplicate'] is True
    assert lib.project_work_record(proj['id'])['verification']['entry_count'] == count_after_usage
    from book_library.storage import jsonl as read_jsonl
    assert len([r for r in read_jsonl(lib.state / 'usage.jsonl') if r.get('id') == 'use_crash_stable_1']) == 1

    # 3. Library.annotate: failure during work-record append recovers on retry without duplicating curation.jsonl.
    curation_count_before = len(lib._curation())
    fault3, wrapped3 = fail_append_once()
    monkeypatch.setattr(WorkRecordStore, 'append', wrapped3)
    with pytest.raises(OSError, match='Simulated work-record disk write failure'):
        lib.annotate(
            work_id,
            {'field': 'notes', 'value': 'Crash-safe note.', 'status': 'confirmed', 'evidence': 'Checked.'},
            project_id=proj['id'],
        )
    assert fault3['fired'] is True
    assert pending_file.exists()
    assert len(lib._curation()) == curation_count_before + 1
    monkeypatch.setattr(WorkRecordStore, 'append', real_append)

    ann_retry = lib.annotate(
        work_id,
        {'field': 'notes', 'value': 'Crash-safe note.', 'status': 'confirmed', 'evidence': 'Checked.'},
        project_id=proj['id'],
    )
    assert ann_retry['duplicate'] is True
    assert ann_retry['work_record_entry']['details']['note'] == 'Crash-safe note.'
    assert len(lib._curation()) == curation_count_before + 1
    assert not pending_file.exists()

    # 4. create_selection: failure during work-record append recovers on retry without duplicating entries.
    unit_blocks = lib.read_unit(env['paged_unit_1'])['blocks']
    body_block = next(b for b in unit_blocks if 'Copper birds' in b['text'])
    sel_ranges = [{'block_id': body_block['id'], 'start': 0, 'end': 15}]
    fault4, wrapped4 = fail_append_once()
    monkeypatch.setattr(WorkRecordStore, 'append', wrapped4)
    with pytest.raises(OSError, match='Simulated work-record disk write failure'):
        lib.create_selection(env['paged_unit_1'], sel_ranges, project_id=proj['id'])
    assert fault4['fired'] is True
    assert pending_file.exists()
    monkeypatch.setattr(WorkRecordStore, 'append', real_append)

    count_before_sel_retry = lib.project_work_record(proj['id'])['verification']['entry_count']
    sel_retry = lib.create_selection(env['paged_unit_1'], sel_ranges, project_id=proj['id'])
    assert sel_retry['work_record_entry']['entry_type'] == 'selection_created'
    assert not pending_file.exists()
    assert lib.project_work_record(proj['id'])['verification']['entry_count'] == count_before_sel_retry + 1
    assert len([r for r in read_jsonl(lib.state / 'selections.jsonl') if r.get('id') == sel_retry['id']]) == 1

    # 5. Crash BEFORE primary log write discards uncommitted pending marker with ZERO phantom entries.
    from book_library import service as service_mod

    real_append_jsonl = service_mod.append_jsonl
    pre_primary_fired = False

    def fail_primary_append(*args, **kwargs):
        nonlocal pre_primary_fired
        pre_primary_fired = True
        raise OSError('Simulated primary curation write failure.')

    monkeypatch.setattr(service_mod, 'append_jsonl', fail_primary_append)
    count_before_phantom = lib.project_work_record(proj['id'])['verification']['entry_count']
    with pytest.raises(OSError, match='Simulated primary curation write failure'):
        lib.annotate(
            work_id,
            {'field': 'notes', 'value': 'Never committed.', 'status': 'confirmed', 'evidence': 'Never written.'},
            project_id=proj['id'],
        )
    assert pre_primary_fired is True
    assert pending_file.exists()
    monkeypatch.setattr(service_mod, 'append_jsonl', real_append_jsonl)

    recovery = lib.recover_work_record(proj['id'])
    assert recovery['valid'] is True
    assert recovery['recovered_entries'] == []
    assert not pending_file.exists()
    assert lib.project_work_record(proj['id'])['verification']['entry_count'] == count_before_phantom

    # 6. Crash AFTER work-record append and BEFORE draft atomic_json save recovers receipt without duplicating work-record entry.
    work2_id = env['unpaged_work']['id']
    draft2 = lib.review_draft(work2_id)
    ctx2 = lib.review_context(work2_id)
    lib.save_review_draft(
        work2_id,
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
    draft2_after = lib.review_draft(work2_id)
    ctx2_after = lib.review_context(work2_id)
    real_atomic_json = review_mod.atomic_json
    draft_fault = False

    def fail_draft_write_once(*args, **kwargs):
        nonlocal draft_fault
        if not draft_fault:
            draft_fault = True
            raise OSError('Simulated draft save crash after work-record append.')
        return real_atomic_json(*args, **kwargs)

    count_before_draft_crash = lib.project_work_record(proj['id'])['verification']['entry_count']
    monkeypatch.setattr(review_mod, 'atomic_json', fail_draft_write_once)
    with pytest.raises(OSError, match='Simulated draft save crash'):
        lib.apply_review(
            work2_id,
            ['bibliography.year'],
            revision=ctx2_after['revision'],
            expected_version=draft2_after['version'],
            request_id='req_draft_crash_2',
            project_id=proj['id'],
        )
    assert draft_fault is True
    assert pending_file.exists()
    assert lib.project_work_record(proj['id'])['verification']['entry_count'] == count_before_draft_crash + 1
    monkeypatch.setattr(review_mod, 'atomic_json', real_atomic_json)

    retry_after_draft_crash = lib.apply_review(
        work2_id,
        ['bibliography.year'],
        revision=ctx2_after['revision'],
        expected_version=draft2_after['version'],
        request_id='req_draft_crash_2',
        project_id=proj['id'],
    )
    assert retry_after_draft_crash['duplicate'] is True
    assert retry_after_draft_crash['work_record_entry']['entry_type'] == 'citation_verified'
    assert not pending_file.exists()
    assert lib.project_work_record(proj['id'])['verification']['entry_count'] == count_before_draft_crash + 1

    # 7. Corrupt or symlinked pending activity file fails closed.
    pending_file.write_text('{"schema_version": 1, "items": null}\n', encoding='utf-8')
    with pytest.raises(ValueError, match='list'):
        lib.recover_work_record(proj['id'])
    pending_file.unlink()

    outside = tmp_path / 'outside.json'
    outside.write_text('{"schema_version": 1, "items": []}\n', encoding='utf-8')
    pending_file.symlink_to(outside)
    with pytest.raises(ValueError, match='ordinary file'):
        lib.recover_work_record(proj['id'])
    pending_file.unlink()
    assert lib.verify_work_record(proj['id'])['valid'] is True


def test_usage_target_verification_pending_io_safety_and_transition_recovery(tmp_path, monkeypatch):
    """Unindexed libraries and spoofed source_identity never overclaim verification, pending I/O maps errors without path leaks, selection recovery is idempotent, and pause/archive/series transitions flush pending entries."""
    import os
    from book_library.service import Library
    from book_library.work_record import WorkRecordStore

    # 1. Unindexed fresh library does not crash on record_usage with an unknown passage_id,
    #    and spoofed caller source_identity never sets verified_by_library=True.
    empty_root = tmp_path / 'unindexed_books'
    empty_root.mkdir()
    empty_lib = Library(empty_root)
    empty_course = empty_lib.create_course(term='Spring 2027', title='Fresh Library')
    empty_proj = empty_lib.create_project(title='Pre-Sync Notes', course_id=empty_course['id'])
    unindexed_res = empty_lib.record_usage({
        'kind': 'inspected',
        'evidence': 'Manual pre-sync note.',
        'project_id': empty_proj['id'],
        'passage_id': 'passage_does_not_exist',
    })
    assert unindexed_res['work_record_entry']['details']['verified_by_library'] is False
    assert unindexed_res['work_record_entry']['details']['unresolved_target'] is True

    env = _seed_library(tmp_path / 'indexed')
    lib = env['lib']
    work_id = env['paged_work']['id']
    course = lib.create_course(term='Spring 2027', title='Historical Theology')
    proj = lib.create_project(title='Primary Project', course_id=course['id'])
    proj2 = lib.create_project(title='Secondary Project', course_id=course['id'])

    spoofed_res = lib.record_usage({
        'kind': 'inspected',
        'evidence': 'Spoofed identity check.',
        'project_id': proj['id'],
        'passage_id': 'passage_fake_123',
        'source_identity': {'fake': 'yes'},
    })
    assert spoofed_res['work_record_entry']['details']['verified_by_library'] is False
    assert spoofed_res['work_record_entry']['details']['unresolved_target'] is True

    # 2. Pending activity I/O maps permission errors (0o000), directories (EISDIR), and oversized files
    #    to safe ValueErrors without leaking private filesystem paths.
    wr_dir = lib.state / WORK_RECORDS_DIRNAME
    pending_file = work_records.pending_activities_path(lib, proj['id'])
    pending_file_proj2 = work_records.pending_activities_path(lib, proj2['id'])

    # Directory in place of pending file -> path-free ValueError.
    pending_file.mkdir(parents=True, exist_ok=True)
    with pytest.raises(ValueError, match='ordinary file') as dir_exc:
        lib.recover_work_record(proj['id'])
    assert str(lib.state) not in str(dir_exc.value)
    pending_file.rmdir()

    # Oversized pending file -> bounded read rejects cleanly without path leak.
    pending_file.write_text('{"schema_version": 1, "items": []}\n', encoding='utf-8')
    monkeypatch.setattr(work_records, 'MAX_PENDING_ACTIVITIES_BYTES', 16)
    with pytest.raises(ValueError, match='maximum allowed size') as size_exc:
        lib.recover_work_record(proj['id'])
    assert str(lib.state) not in str(size_exc.value)
    monkeypatch.undo()
    pending_file.unlink()

    # Inaccessible work-records directory (0o000) -> path-free permission ValueError (skip if root).
    if hasattr(os, 'geteuid') and os.geteuid() != 0:
        original_mode = wr_dir.stat().st_mode & 0o777
        try:
            os.chmod(wr_dir, 0o000)
            with pytest.raises(ValueError, match='filesystem permissions') as perm_exc:
                lib.recover_work_record(proj['id'])
            assert str(lib.state) not in str(perm_exc.value)
        finally:
            os.chmod(wr_dir, original_mode)

    real_append = WorkRecordStore.append

    def fail_append_once():
        state = {'fired': False}

        def wrapped(self, *args, **kwargs):
            if not state['fired']:
                state['fired'] = True
                raise OSError('Simulated work-record append error.')
            return real_append(self, *args, **kwargs)

        return state, wrapped

    # 3. create_selection crash -> recover_work_record -> retry create_selection in same project is idempotent
    #    (zero duplicates), while creating the same selection in a second project still records cleanly.
    unit_blocks = lib.read_unit(env['paged_unit_1'])['blocks']
    body_block = next(b for b in unit_blocks if 'Copper birds' in b['text'])
    sel_ranges = [{'block_id': body_block['id'], 'start': 0, 'end': 18}]
    count_before_sel = lib.project_work_record(proj['id'])['verification']['entry_count']
    fault_sel, wrapped_sel = fail_append_once()
    monkeypatch.setattr(WorkRecordStore, 'append', wrapped_sel)
    with pytest.raises(OSError, match='Simulated work-record append error'):
        lib.create_selection(env['paged_unit_1'], sel_ranges, project_id=proj['id'])
    assert fault_sel['fired'] is True
    assert pending_file.exists()
    monkeypatch.setattr(WorkRecordStore, 'append', real_append)

    rec_sel = lib.recover_work_record(proj['id'])
    assert len(rec_sel['recovered_entries']) == 1
    assert not pending_file.exists()
    assert lib.project_work_record(proj['id'])['verification']['entry_count'] == count_before_sel + 1

    # Retrying create_selection in the same project must NOT create a duplicate selection_created entry.
    retried_sel = lib.create_selection(env['paged_unit_1'], sel_ranges, project_id=proj['id'])
    assert retried_sel['work_record_entry']['entry_id'] == rec_sel['recovered_entries'][0]['entry_id']
    assert lib.project_work_record(proj['id'])['verification']['entry_count'] == count_before_sel + 1

    # Selecting the same span in a different project records a distinct entry in proj2.
    other_proj_sel = lib.create_selection(env['paged_unit_1'], sel_ranges, project_id=proj2['id'])
    assert other_proj_sel['work_record_entry']['entry_type'] == 'selection_created'
    assert lib.project_work_record(proj2['id'])['verification']['entry_count'] == 2

    # 4. apply_review crash -> pause project (flushes committed entry & disables) -> retry apply_review
    #    still attaches the durable work_record_entry onto the recovered receipt without duplicating.
    draft = lib.review_draft(work_id)
    ctx = lib.review_context(work_id)
    lib.save_review_draft(
        work_id,
        {
            'bibliography.publisher': {
                'value': 'Paused Recovery Press',
                'evidence': 'Checked title page.',
                'verified': True,
            },
        },
        revision=ctx['revision'],
        expected_version=draft['version'],
    )
    draft_after = lib.review_draft(work_id)
    ctx_after = lib.review_context(work_id)
    fault_rev, wrapped_rev = fail_append_once()
    monkeypatch.setattr(WorkRecordStore, 'append', wrapped_rev)
    with pytest.raises(OSError, match='Simulated work-record append error'):
        lib.apply_review(
            work_id,
            ['bibliography.publisher'],
            revision=ctx_after['revision'],
            expected_version=draft_after['version'],
            request_id='req_pause_recover_1',
            project_id=proj['id'],
        )
    assert fault_rev['fired'] is True
    assert pending_file.exists()
    monkeypatch.setattr(WorkRecordStore, 'append', real_append)

    lib.update_project(proj['id'], work_record_enabled=False)
    assert not pending_file.exists()
    entries_after_pause = lib.project_work_record(proj['id'])['entries']
    assert entries_after_pause[-2]['entry_type'] == 'citation_verified'
    assert entries_after_pause[-1]['entry_type'] == 'work_record_disabled'
    count_after_pause = len(entries_after_pause)

    recovered_after_pause = lib.apply_review(
        work_id,
        ['bibliography.publisher'],
        revision=ctx_after['revision'],
        expected_version=draft_after['version'],
        request_id='req_pause_recover_1',
        project_id=proj['id'],
    )
    assert recovered_after_pause['duplicate'] is True
    assert recovered_after_pause['work_record_entry']['entry_id'] == entries_after_pause[-2]['entry_id']
    assert lib.project_work_record(proj['id'])['verification']['entry_count'] == count_after_pause

    # 5. archive_project and update_series(work_record_enabled=False) both flush committed pending activities.
    fault_arch, wrapped_arch = fail_append_once()
    monkeypatch.setattr(WorkRecordStore, 'append', wrapped_arch)
    with pytest.raises(OSError, match='Simulated work-record append error'):
        lib.annotate(
            work_id,
            {'field': 'notes', 'value': 'Note before archive.', 'status': 'confirmed', 'evidence': 'Checked.'},
            project_id=proj2['id'],
        )
    assert fault_arch['fired'] is True
    assert pending_file_proj2.exists()
    monkeypatch.setattr(WorkRecordStore, 'append', real_append)

    lib.archive_project(proj2['id'])
    assert not pending_file_proj2.exists()
    assert any(
        e['details'].get('note') == 'Note before archive.'
        for e in lib.project_work_record(proj2['id'])['entries']
    )

    series = lib.create_series(title='Study Series', work_record_enabled=True)
    series_proj = lib.create_project(title='Series Essay', series_id=series['id'])
    pending_file_series = work_records.pending_activities_path(lib, series_proj['id'])
    fault_ser, wrapped_ser = fail_append_once()
    monkeypatch.setattr(WorkRecordStore, 'append', wrapped_ser)
    with pytest.raises(OSError, match='Simulated work-record append error'):
        lib.annotate(
            work_id,
            {'field': 'notes', 'value': 'Note before series toggle.', 'status': 'confirmed', 'evidence': 'Checked.'},
            project_id=series_proj['id'],
        )
    assert fault_ser['fired'] is True
    assert pending_file_series.exists()
    monkeypatch.setattr(WorkRecordStore, 'append', real_append)

    lib.update_series(series['id'], work_record_enabled=False)
    assert not pending_file_series.exists()
    assert any(
        e['details'].get('note') == 'Note before series toggle.'
        for e in lib.project_work_record(series_proj['id'])['entries']
    )
    assert lib.verify_work_record(proj['id'])['valid'] is True
    assert lib.verify_work_record(proj2['id'])['valid'] is True
    assert lib.verify_work_record(series_proj['id'])['valid'] is True


def test_per_project_pending_isolation_and_fsync_durability(tmp_path, monkeypatch):
    """A corrupt pending activity file isolates only its own project, durable writes fsync directories, and real directory fsync errors propagate."""
    import errno
    import os
    from book_library import storage as storage_mod

    env = _seed_library(tmp_path)
    lib = env['lib']
    work_id = env['paged_work']['id']
    course = lib.create_course(term='Spring 2027', title='Isolation Seminar')
    proj_a = lib.create_project(title='Isolated Broken Project', course_id=course['id'])
    proj_b = lib.create_project(title='Healthy Unrelated Project', course_id=course['id'])

    # Corrupt Project A's per-project pending journal.
    pending_a = work_records.pending_activities_path(lib, proj_a['id'])
    pending_a.parent.mkdir(parents=True, exist_ok=True)
    pending_a.write_text('{not valid json\n', encoding='utf-8')

    # Project A fails closed on recovery/updates.
    with pytest.raises(ValueError, match='corrupt'):
        lib.recover_work_record(proj_a['id'])
    with pytest.raises(ValueError, match='corrupt'):
        lib.update_project(proj_a['id'], title='Blocked Rename')

    # Unrelated Project B stays completely unaffected across rename, update, archive, unarchive, usage, and annotate.
    renamed_b = lib.update_project(proj_b['id'], title='Healthy Renamed Project')
    assert renamed_b['title'] == 'Healthy Renamed Project'
    usage_b = lib.record_usage({
        'kind': 'inspected',
        'work_id': work_id,
        'evidence': 'Unrelated project note.',
        'project_id': proj_b['id'],
    })
    assert usage_b['work_record_entry']['entry_type'] == 'author_note'
    lib.archive_project(proj_b['id'])
    lib.unarchive_project(proj_b['id'])
    assert lib.verify_work_record(proj_b['id'])['valid'] is True
    pending_a.unlink()

    # Durable storage helpers invoke fsync_dir on append_jsonl_batch, atomic_json, and first-create append_jsonl.
    fsynced_dirs: list[str] = []
    real_fsync_dir = storage_mod.fsync_dir

    def spy_fsync_dir(path):
        fsynced_dirs.append(str(path))
        return real_fsync_dir(path)

    monkeypatch.setattr(storage_mod, 'fsync_dir', spy_fsync_dir)
    scratch_dir = tmp_path / 'durability_probe'
    scratch_dir.mkdir()
    storage_mod.append_jsonl(scratch_dir / 'fresh.jsonl', {'seq': 1})
    assert str(scratch_dir) in fsynced_dirs
    fsynced_dirs.clear()
    storage_mod.append_jsonl_batch(scratch_dir / 'batch.jsonl', [{'seq': 1}, {'seq': 2}])
    assert str(scratch_dir) in fsynced_dirs
    fsynced_dirs.clear()
    storage_mod.atomic_json(scratch_dir / 'atomic.json', {'ok': True})
    assert str(scratch_dir) in fsynced_dirs
    monkeypatch.setattr(storage_mod, 'fsync_dir', real_fsync_dir)

    # _fsync_dir_safe propagates real filesystem errors (EBADF, EROFS) while tolerating EINVAL/EOPNOTSUPP.
    real_os_fsync = os.fsync
    for err_code in (errno.EBADF, errno.EROFS):
        fault_fired = False

        def fail_fsync(fd, _code=err_code):
            nonlocal fault_fired
            fault_fired = True
            raise OSError(_code, os.strerror(_code))

        monkeypatch.setattr(os, 'fsync', fail_fsync)
        with pytest.raises(OSError) as exc_info:
            work_records._fsync_dir_safe(scratch_dir, 'Scratch directory')
        assert fault_fired is True
        assert exc_info.value.errno == err_code
        assert str(scratch_dir) not in str(exc_info.value)

    einval_fired = False

    def einval_fsync(fd):
        nonlocal einval_fired
        einval_fired = True
        raise OSError(errno.EINVAL, 'unsupported')

    monkeypatch.setattr(os, 'fsync', einval_fsync)
    work_records._fsync_dir_safe(scratch_dir, 'Scratch directory')
    assert einval_fired is True
    monkeypatch.setattr(os, 'fsync', real_os_fsync)


def test_review_apply_refresh_pending_and_persisted_decision_invariants(tmp_path, monkeypatch):
    """Cleanup failure before sync leaves refresh_pending durable without replaying sync, and retries honor original recording decisions."""
    from book_library import review as review_mod

    env = _seed_library(tmp_path)
    lib = env['lib']
    work_id = env['paged_work']['id']
    work2_id = env['unpaged_work']['id']
    course = lib.create_course(term='Spring 2027', title='Decision Invariants')
    proj_on = lib.create_project(title='Enabled Project', course_id=course['id'], work_record_enabled=True)
    proj_off = lib.create_project(title='Initially Disabled Project', course_id=course['id'], work_record_enabled=False)

    # 1. Cleanup failure after draft receipt save (before lib.sync) keeps refresh_pending=True on retry and never replays sync.
    draft = lib.review_draft(work_id)
    ctx = lib.review_context(work_id)
    lib.save_review_draft(
        work_id,
        {
            'title': {
                'value': 'Refresh Pending Durable Title',
                'evidence': 'Verified on title page.',
                'verified': True,
            },
        },
        revision=ctx['revision'],
        expected_version=draft['version'],
    )
    draft_after = lib.review_draft(work_id)
    ctx_after = lib.review_context(work_id)

    sync_calls = 0
    real_sync = lib.sync

    def spy_sync(*args, **kwargs):
        nonlocal sync_calls
        sync_calls += 1
        return real_sync(*args, **kwargs)

    cleanup_fired = False
    real_clear = work_records.clear_pending_activity_locked

    def fail_clear_once(target_lib, pid, pending_id):
        nonlocal cleanup_fired
        if not cleanup_fired:
            cleanup_fired = True
            raise OSError('Simulated pending-marker cleanup failure before sync.')
        return real_clear(target_lib, pid, pending_id)

    monkeypatch.setattr(lib, 'sync', spy_sync)
    monkeypatch.setattr(work_records, 'clear_pending_activity_locked', fail_clear_once)
    with pytest.raises(OSError, match='Simulated pending-marker cleanup failure'):
        lib.apply_review(
            work_id,
            ['title'],
            revision=ctx_after['revision'],
            expected_version=draft_after['version'],
            request_id='req_refresh_pending_1',
            project_id=proj_on['id'],
        )
    assert cleanup_fired is True
    assert sync_calls == 0
    assert work_records.pending_activities_path(lib, proj_on['id']).exists()

    monkeypatch.setattr(work_records, 'clear_pending_activity_locked', real_clear)
    retry_receipt = lib.apply_review(
        work_id,
        ['title'],
        revision=ctx_after['revision'],
        expected_version=draft_after['version'],
        request_id='req_refresh_pending_1',
        project_id=proj_on['id'],
    )
    assert retry_receipt['duplicate'] is True
    assert retry_receipt['refresh_required'] is True
    assert retry_receipt['refresh_pending'] is True
    assert retry_receipt['work_record_entry']['entry_type'] == 'citation_verified'
    assert sync_calls == 0
    assert not work_records.pending_activities_path(lib, proj_on['id']).exists()
    monkeypatch.setattr(lib, 'sync', real_sync)

    # 2. Disabled-project apply_review crashes before draft write -> project enabled later -> retry MUST NOT fabricate a retroactive entry.
    draft2 = lib.review_draft(work2_id)
    ctx2 = lib.review_context(work2_id)
    lib.save_review_draft(
        work2_id,
        {
            'bibliography.publisher': {
                'value': 'Disabled Then Enabled Press',
                'evidence': 'Checked colophon.',
                'verified': True,
            },
        },
        revision=ctx2['revision'],
        expected_version=draft2['version'],
    )
    draft2_after = lib.review_draft(work2_id)
    ctx2_after = lib.review_context(work2_id)

    real_atomic_json = review_mod.atomic_json
    draft_crash_fired = False

    def fail_draft_once(*args, **kwargs):
        nonlocal draft_crash_fired
        if not draft_crash_fired:
            draft_crash_fired = True
            raise OSError('Simulated draft save failure on disabled project.')
        return real_atomic_json(*args, **kwargs)

    monkeypatch.setattr(review_mod, 'atomic_json', fail_draft_once)
    with pytest.raises(OSError, match='Simulated draft save failure'):
        lib.apply_review(
            work2_id,
            ['bibliography.publisher'],
            revision=ctx2_after['revision'],
            expected_version=draft2_after['version'],
            request_id='req_disabled_commit_1',
            project_id=proj_off['id'],
        )
    assert draft_crash_fired is True
    monkeypatch.setattr(review_mod, 'atomic_json', real_atomic_json)

    # Enable proj_off BEFORE retrying the previously committed disabled-project apply.
    lib.update_project(proj_off['id'], work_record_enabled=True)
    off_count_before = lib.project_work_record(proj_off['id'])['verification']['entry_count']
    disabled_retry = lib.apply_review(
        work2_id,
        ['bibliography.publisher'],
        revision=ctx2_after['revision'],
        expected_version=draft2_after['version'],
        request_id='req_disabled_commit_1',
        project_id=proj_off['id'],
    )
    assert disabled_retry['duplicate'] is True
    assert 'work_record_entry' not in disabled_retry
    assert lib.project_work_record(proj_off['id'])['verification']['entry_count'] == off_count_before

    # 3. Unlinked apply_review crashes before draft write -> retry WITH an enabled project_id MUST stay unlinked.
    draft3 = lib.review_draft(work2_id)
    ctx3 = lib.review_context(work2_id)
    lib.save_review_draft(
        work2_id,
        {
            'bibliography.year': {
                'value': '2025',
                'evidence': 'Copyright page.',
                'verified': True,
            },
        },
        revision=ctx3['revision'],
        expected_version=draft3['version'],
    )
    draft3_after = lib.review_draft(work2_id)
    ctx3_after = lib.review_context(work2_id)
    unlinked_crash_fired = False

    def fail_unlinked_draft_once(*args, **kwargs):
        nonlocal unlinked_crash_fired
        if not unlinked_crash_fired:
            unlinked_crash_fired = True
            raise OSError('Simulated draft save failure on unlinked apply.')
        return real_atomic_json(*args, **kwargs)

    monkeypatch.setattr(review_mod, 'atomic_json', fail_unlinked_draft_once)
    with pytest.raises(OSError, match='Simulated draft save failure'):
        lib.apply_review(
            work2_id,
            ['bibliography.year'],
            revision=ctx3_after['revision'],
            expected_version=draft3_after['version'],
            request_id='req_unlinked_commit_1',
        )
    assert unlinked_crash_fired is True
    monkeypatch.setattr(review_mod, 'atomic_json', real_atomic_json)

    on_count_before = lib.project_work_record(proj_on['id'])['verification']['entry_count']
    unlinked_retry = lib.apply_review(
        work2_id,
        ['bibliography.year'],
        revision=ctx3_after['revision'],
        expected_version=draft3_after['version'],
        request_id='req_unlinked_commit_1',
        project_id=proj_on['id'],
    )
    assert unlinked_retry['duplicate'] is True
    assert 'work_record_entry' not in unlinked_retry
    assert lib.project_work_record(proj_on['id'])['verification']['entry_count'] == on_count_before


def test_request_id_idempotency_across_annotate_and_target_usage_after_recovery(tmp_path, monkeypatch):
    """Request-ID idempotency prevents duplicate curation/usage rows even after pending-marker cleanup, and honors disabled decisions."""
    from fastapi.testclient import TestClient
    from book_library.storage import jsonl as read_jsonl
    from book_library.web import create_app
    from book_library.work_record import WorkRecordStore

    env = _seed_library(tmp_path)
    lib = env['lib']
    work_id = env['paged_work']['id']
    work2_id = env['unpaged_work']['id']
    unit_id = env['paged_unit_1']
    course = lib.create_course(term='Spring 2027', title='Request ID Seminar')
    proj = lib.create_project(title='Idempotent Actions', course_id=course['id'], work_record_enabled=True)
    proj_off = lib.create_project(title='Off Then On', course_id=course['id'], work_record_enabled=False)

    real_append = WorkRecordStore.append

    def fail_once():
        fired = {'flag': False}

        def wrapped(self, *args, **kwargs):
            if not fired['flag']:
                fired['flag'] = True
                raise OSError('Simulated append interruption.')
            return real_append(self, *args, **kwargs)

        return fired, wrapped

    # 1. Library.annotate with request_id: crash -> recover_work_record clears marker -> retry STILL deduplicates.
    curation_before = len(lib._curation())
    fired_ann, wrapped_ann = fail_once()
    monkeypatch.setattr(WorkRecordStore, 'append', wrapped_ann)
    with pytest.raises(OSError, match='Simulated append interruption'):
        lib.annotate(
            work_id,
            {'field': 'notes', 'value': 'Post-recovery idempotent note.', 'status': 'confirmed', 'evidence': 'Checked.'},
            project_id=proj['id'],
            request_id='req_ann_post_recovery_1',
        )
    assert fired_ann['flag'] is True
    monkeypatch.setattr(WorkRecordStore, 'append', real_append)

    rec = lib.recover_work_record(proj['id'])
    assert len(rec['recovered_entries']) == 1
    assert not work_records.pending_activities_path(lib, proj['id']).exists()
    count_after_recover = lib.project_work_record(proj['id'])['verification']['entry_count']

    ann_retry = lib.annotate(
        work_id,
        {'field': 'notes', 'value': 'Post-recovery idempotent note.', 'status': 'confirmed', 'evidence': 'Checked.'},
        project_id=proj['id'],
        request_id='req_ann_post_recovery_1',
    )
    assert ann_retry['duplicate'] is True
    assert ann_retry['work_record_entry']['entry_id'] == rec['recovered_entries'][0]['entry_id']
    assert 'work_record_decision' not in ann_retry
    assert len(lib._curation()) == curation_before + 1
    assert lib.project_work_record(proj['id'])['verification']['entry_count'] == count_after_recover

    # Reusing the same request_id for a different target OR a different payload fails closed.
    with pytest.raises(ValueError, match='different target'):
        lib.annotate(
            work2_id,
            {'field': 'notes', 'value': 'Wrong target.', 'status': 'confirmed', 'evidence': 'Checked.'},
            project_id=proj['id'],
            request_id='req_ann_post_recovery_1',
        )
    with pytest.raises(ValueError, match='different annotation'):
        lib.annotate(
            work_id,
            {'field': 'author', 'value': 'Different Author', 'status': 'confirmed', 'evidence': 'Checked.'},
            project_id=proj['id'],
            request_id='req_ann_post_recovery_1',
        )

    # A fresh request_id records an intentional second annotation.
    ann_second = lib.annotate(
        work_id,
        {'field': 'notes', 'value': 'Intentional follow-up note.', 'status': 'confirmed', 'evidence': 'Checked.'},
        project_id=proj['id'],
        request_id='req_ann_post_recovery_2',
    )
    assert ann_second.get('duplicate') is not True
    assert len(lib._curation()) == curation_before + 2

    # 2. record_target_usage and POST /usage/target with request_id deduplicate across crashes and post-recovery retries.
    fired_use, wrapped_use = fail_once()
    monkeypatch.setattr(WorkRecordStore, 'append', wrapped_use)
    with pytest.raises(OSError, match='Simulated append interruption'):
        lib.record_target_usage(
            'unit',
            unit_id,
            {
                'kind': 'selected',
                'purpose': 'research',
                'project_id': proj['id'],
                'request_id': 'req_target_usage_1',
                'notes': 'Retry-safe target usage.',
                'evidence': 'Retry-safe target usage.',
            },
            producer='reading_room_ui',
        )
    assert fired_use['flag'] is True
    monkeypatch.setattr(WorkRecordStore, 'append', real_append)

    rec_use = lib.recover_work_record(proj['id'])
    assert len(rec_use['recovered_entries']) == 1
    count_after_use_rec = lib.project_work_record(proj['id'])['verification']['entry_count']

    # Reusing a usage request_id for a different work or different payload fails closed.
    lib.record_usage({
        'work_id': work_id,
        'kind': 'inspected',
        'evidence': 'First work note.',
        'request_id': 'req_usage_conflict_1',
    })
    with pytest.raises(ValueError, match='different usage event'):
        lib.record_usage({
            'work_id': work2_id,
            'kind': 'inspected',
            'evidence': 'First work note.',
            'request_id': 'req_usage_conflict_1',
        })
    with pytest.raises(ValueError, match='different usage event'):
        lib.record_usage({
            'work_id': work_id,
            'kind': 'used',
            'evidence': 'Changed kind/evidence.',
            'request_id': 'req_usage_conflict_1',
        })

    app = create_app(lib, enable_intake_worker=False)
    with TestClient(app, base_url='http://localhost') as client:
        headers = _csrf_headers(client)
        resp = client.post(
            '/api/ui/usage/target',
            headers=headers,
            json={
                'fields': {
                    'scope': 'unit',
                    'target_id': unit_id,
                    'purpose': 'research',
                    'kind': 'selected',
                    'project_id': proj['id'],
                    'request_id': 'req_target_usage_1',
                    'notes': 'Retry-safe target usage.',
                },
            },
        )
        assert resp.status_code == 200
        meta_resp_1 = client.post(
            f'/api/ui/metadata/{work_id}',
            headers=headers,
            json={
                'fields': {
                    'work_id': work_id,
                    'section_offset': '0',
                    'field': 'notes',
                    'value': 'HTTP idempotent metadata note.',
                    'evidence': 'Checked title page.',
                    'project_id': proj['id'],
                    'request_id': 'req_http_meta_1',
                },
            },
        )
        assert meta_resp_1.status_code == 200
        count_after_http_meta = lib.project_work_record(proj['id'])['verification']['entry_count']
        curation_after_http_meta = len(lib._curation())
        meta_resp_2 = client.post(
            f'/api/ui/metadata/{work_id}',
            headers=headers,
            json={
                'fields': {
                    'work_id': work_id,
                    'section_offset': '0',
                    'field': 'notes',
                    'value': 'HTTP idempotent metadata note.',
                    'evidence': 'Checked title page.',
                    'project_id': proj['id'],
                    'request_id': 'req_http_meta_1',
                },
            },
        )
        assert meta_resp_2.status_code == 200
        assert len(lib._curation()) == curation_after_http_meta
        assert lib.project_work_record(proj['id'])['verification']['entry_count'] == count_after_http_meta

        # Bibliography crash during work-record append -> retry MUST recover pending entry and redirect to saved=true (NOT unchanged=true).
        fired_bib, wrapped_bib = fail_once()
        monkeypatch.setattr(WorkRecordStore, 'append', wrapped_bib)
        bib_crash_fields = {
            'title': 'Synthetic Paged Treatise',
            'publisher': 'Idempotent Bib Press',
            'evidence': 'Verified title page.',
            'project_id': proj['id'],
            'request_id': 'req_http_bib_1',
        }
        with pytest.raises(OSError, match='Simulated append interruption'):
            client.post(
                f'/api/ui/bibliography/{work_id}',
                headers=headers,
                json={'fields': bib_crash_fields},
            )
        assert fired_bib['flag'] is True
        assert work_records.pending_activities_path(lib, proj['id']).exists()
        assert lib.project_work_record(proj['id'])['verification']['entry_count'] == count_after_http_meta
        monkeypatch.setattr(WorkRecordStore, 'append', real_append)

        # Retry exact same POST: even though live bibliography now reflects the saved curation row (patch == {}),
        # recovery completes the work-record entry, clears the pending marker, and reports saved=true.
        bib_retry_1 = client.post(
            f'/api/ui/bibliography/{work_id}',
            headers=headers,
            json={'fields': bib_crash_fields},
        )
        assert bib_retry_1.status_code == 200
        assert 'saved=true' in bib_retry_1.json().get('redirect', '')
        assert 'unchanged=true' not in bib_retry_1.json().get('redirect', '')
        assert not work_records.pending_activities_path(lib, proj['id']).exists()
        count_after_http_bib = lib.project_work_record(proj['id'])['verification']['entry_count']
        curation_after_http_bib = len(lib._curation())
        assert count_after_http_bib == count_after_http_meta + 1

        # Replaying the exact same bibliography POST after a dropped 303 still redirects to saved=true without duplicating.
        bib_retry_2 = client.post(
            f'/api/ui/bibliography/{work_id}',
            headers=headers,
            json={'fields': bib_crash_fields},
        )
        assert bib_retry_2.status_code == 200
        assert 'saved=true' in bib_retry_2.json().get('redirect', '')
        assert len(lib._curation()) == curation_after_http_bib
        assert lib.project_work_record(proj['id'])['verification']['entry_count'] == count_after_http_bib

        # A brand-new request_id with genuinely unchanged bibliography fields still redirects to unchanged=true.
        bib_noop = client.post(
            f'/api/ui/bibliography/{work_id}',
            headers=headers,
            json={'fields': {**bib_crash_fields, 'request_id': 'req_http_bib_noop_2'}},
        )
        assert bib_noop.status_code == 200
        assert 'unchanged=true' in bib_noop.json().get('redirect', '')

        # Reusing req_http_bib_1 on a different target with no changes rejects with HTTP 400.
        bib_wrong_target = client.post(
            f'/api/ui/bibliography/{work2_id}',
            headers=headers,
            json={
                'fields': {
                    'title': 'Synthetic Unpaged Notes',
                    'evidence': 'Verified title page.',
                    'project_id': proj['id'],
                    'request_id': 'req_http_bib_1',
                },
            },
        )
        assert bib_wrong_target.status_code == 400

    matching_usage = [r for r in read_jsonl(lib.state / 'usage.jsonl') if r.get('request_id') == 'req_target_usage_1']
    assert len(matching_usage) == 1
    assert lib.project_work_record(proj['id'])['verification']['entry_count'] == count_after_http_bib
    assert count_after_http_meta == count_after_use_rec + 1
    assert count_after_http_bib == count_after_http_meta + 1

    # 3. Disabled-project annotate & usage with request_id do NOT gain retroactive entries after project is enabled.
    lib.annotate(
        work_id,
        {'field': 'notes', 'value': 'Saved while disabled.', 'status': 'confirmed', 'evidence': 'Checked.'},
        project_id=proj_off['id'],
        request_id='req_off_ann_1',
    )
    lib.record_usage({
        'kind': 'inspected',
        'work_id': work_id,
        'evidence': 'Usage while disabled.',
        'project_id': proj_off['id'],
        'request_id': 'req_off_use_1',
    })
    lib.update_project(proj_off['id'], work_record_enabled=True)
    off_entries_before = lib.project_work_record(proj_off['id'])['verification']['entry_count']

    retry_off_ann = lib.annotate(
        work_id,
        {'field': 'notes', 'value': 'Saved while disabled.', 'status': 'confirmed', 'evidence': 'Checked.'},
        project_id=proj_off['id'],
        request_id='req_off_ann_1',
    )
    retry_off_use = lib.record_usage({
        'kind': 'inspected',
        'work_id': work_id,
        'evidence': 'Usage while disabled.',
        'project_id': proj_off['id'],
        'request_id': 'req_off_use_1',
    })
    assert retry_off_ann['duplicate'] is True
    assert 'work_record_entry' not in retry_off_ann
    assert retry_off_use['duplicate'] is True
    assert 'work_record_entry' not in retry_off_use
    assert lib.project_work_record(proj_off['id'])['verification']['entry_count'] == off_entries_before


def test_actor_scoped_selections_legacy_agent_compat_jsonl_separators_and_usage_cross_checks(tmp_path, monkeypatch):
    """Selections stay distinct per actor, legacy schema-v1 logs remain readable while blocking new invalid agent types, U+2028/U+2029 survive JSONL recovery, and mismatched usage IDs fail closed."""
    from book_library.storage import jsonl as read_jsonl
    from book_library.work_record import Actor, WorkRecordStore
    from book_library.work_record.chain import build_head, canonical_json, compute_content_hash
    from book_library.work_record.models import GENESIS_HASH, WorkRecordEntry
    from book_library.work_record.store import HEAD_FILENAME, LOG_FILENAME

    env = _seed_library(tmp_path)
    lib = env['lib']
    work_a = env['paged_work']['id']
    work_b = env['unpaged_work']['id']
    unit_a = env['paged_unit_1']
    unit_b = env['unpaged_unit_1']
    course = lib.create_course(term='Spring 2027', title='Actor And Consistency Checks')
    proj = lib.create_project(title='Actor & Consistency Project', course_id=course['id'])

    # 1. Agent creates selection S, then Author selects the exact same span S -> two distinct actor entries; same-actor retry is idempotent.
    unit_blocks = lib.read_unit(unit_a)['blocks']
    body_block = next(b for b in unit_blocks if 'Copper birds' in b['text'])
    ranges = [{'block_id': body_block['id'], 'start': 0, 'end': 14}]

    agent_sel = lib.create_selection(unit_a, ranges, project_id=proj['id'], actor=Actor.agent('Codex'))
    assert agent_sel['work_record_entry']['entry_type'] == 'agent_selection'
    assert agent_sel['work_record_entry']['category'] == 'ai_assistance'

    user_sel = lib.create_selection(unit_a, ranges, project_id=proj['id'], actor=Actor.user())
    assert user_sel['id'] == agent_sel['id']
    assert user_sel['work_record_entry']['entry_type'] == 'selection_created'
    assert user_sel['work_record_entry']['category'] == 'author_work'
    assert user_sel['work_record_entry']['entry_id'] != agent_sel['work_record_entry']['entry_id']

    count_after_both = lib.project_work_record(proj['id'])['verification']['entry_count']
    user_sel_retry = lib.create_selection(unit_a, ranges, project_id=proj['id'], actor=Actor.user())
    assert user_sel_retry['work_record_entry']['entry_id'] == user_sel['work_record_entry']['entry_id']
    assert lib.project_work_record(proj['id'])['verification']['entry_count'] == count_after_both
    assert len([r for r in read_jsonl(lib.state / 'selections.jsonl') if r.get('id') == agent_sel['id']]) == 1

    # 2. Legacy schema-v1 log with an historical agent reading_opened under ai_assistance still verifies & reads cleanly,
    #    while new agent author-only writes are rejected.
    legacy_store = WorkRecordStore(tmp_path / 'legacy_wr')
    legacy_pid = 'proj_legacy_compat'
    legacy_entry_body = {
        'schema_version': 1,
        'record_id': legacy_pid,
        'entry_id': 'wre_legacy_agent_read_1',
        'seq': 1,
        'timestamp': '2026-01-01T12:00:00Z',
        'actor': Actor.agent('LegacyAssistant').to_dict(),
        'entry_type': 'reading_opened',
        'category': 'ai_assistance',
        'summary': 'Historical agent reading entry from schema v1.',
        'details': {},
        'producer': 'reading_room',
        'attestation': 'system_recorded',
        'prev_hash': GENESIS_HASH,
    }
    legacy_hash = compute_content_hash(legacy_entry_body)
    legacy_entry = {**legacy_entry_body, 'content_hash': legacy_hash}
    legacy_obj = WorkRecordEntry.from_dict(legacy_entry)
    assert legacy_obj.entry_type == 'reading_opened'
    legacy_dir = tmp_path / 'legacy_wr' / legacy_pid
    legacy_dir.mkdir(parents=True, exist_ok=True)
    (legacy_dir / LOG_FILENAME).write_text(canonical_json(legacy_entry) + '\n', encoding='utf-8')
    legacy_head = build_head(
        record_id=legacy_pid,
        entry_count=1,
        head_seq=1,
        head_hash=legacy_hash,
        updated_at='2026-01-01T12:00:00Z',
    )
    (legacy_dir / HEAD_FILENAME).write_text(json.dumps(legacy_head, indent=2) + '\n', encoding='utf-8')
    assert legacy_store.verify(legacy_pid).valid is True
    assert len(legacy_store.entries(legacy_pid)) == 1
    appended_after_legacy = legacy_store.append(
        legacy_pid,
        actor=Actor.user(),
        entry_type='author_note',
        summary='New author note appended cleanly after legacy entry.',
    )
    assert appended_after_legacy.seq == 2
    assert legacy_store.verify(legacy_pid).valid is True

    log_before = (legacy_dir / LOG_FILENAME).read_bytes()
    head_before = (legacy_dir / HEAD_FILENAME).read_bytes()
    for forbidden_type in ('reading_opened', 'quotation_verified'):
        with pytest.raises(ValueError, match='Author-only'):
            legacy_store.append(
                legacy_pid,
                actor=Actor.agent('Codex'),
                entry_type=forbidden_type,
                category='ai_assistance',
                summary='Must be rejected for new agent entries.',
            )
    assert (legacy_dir / LOG_FILENAME).read_bytes() == log_before
    assert (legacy_dir / HEAD_FILENAME).read_bytes() == head_before
    assert legacy_store.verify(legacy_pid).valid is True

    # 3. U+2028 / U+2029 inside usage notes never split JSONL rows during storage.jsonl() or crash recovery.
    real_append = WorkRecordStore.append
    sep_fault_fired = False

    def fail_sep_once(self, *args, **kwargs):
        nonlocal sep_fault_fired
        if not sep_fault_fired:
            sep_fault_fired = True
            raise OSError('Simulated separator crash.')
        return real_append(self, *args, **kwargs)

    monkeypatch.setattr(WorkRecordStore, 'append', fail_sep_once)
    sep_note = 'Line one\u2028Line two\u2029Line three'
    with pytest.raises(OSError, match='Simulated separator crash'):
        lib.record_usage({
            'kind': 'inspected',
            'work_id': work_a,
            'notes': sep_note,
            'evidence': sep_note,
            'project_id': proj['id'],
            'request_id': 'req_sep_jsonl_1',
        })
    assert sep_fault_fired is True
    monkeypatch.setattr(WorkRecordStore, 'append', real_append)

    parsed_usage = read_jsonl(lib.state / 'usage.jsonl')
    sep_rows = [r for r in parsed_usage if r.get('request_id') == 'req_sep_jsonl_1']
    assert len(sep_rows) == 1
    assert sep_rows[0]['notes'] == sep_note
    rec_sep = lib.recover_work_record(proj['id'])
    assert len(rec_sep['recovered_entries']) == 1
    assert rec_sep['recovered_entries'][0]['details']['note'] == sep_note

    # 4. Cross-ID usage reference consistency: mismatched/mixed IDs fail closed; coherent IDs verify cleanly.
    passage_a = env['paged_passage']
    passage_b = env['unpaged_passage']

    mismatched_book_passage = lib.record_usage({
        'kind': 'inspected',
        'work_id': work_a,
        'passage_id': passage_b,
        'evidence': 'Cross-book mismatch test.',
        'project_id': proj['id'],
    })
    assert mismatched_book_passage['work_record_entry']['details']['verified_by_library'] is False
    assert mismatched_book_passage['work_record_entry']['details']['unresolved_target'] is True

    mismatched_bogus_target = lib.record_usage({
        'kind': 'inspected',
        'work_id': work_a,
        'target_id': 'target_does_not_exist',
        'evidence': 'Valid work with nonexistent target_id.',
        'project_id': proj['id'],
    })
    assert mismatched_bogus_target['work_record_entry']['details']['verified_by_library'] is False
    assert mismatched_bogus_target['work_record_entry']['details']['unresolved_target'] is True

    mismatched_work_unit = lib.record_usage({
        'kind': 'inspected',
        'work_id': work_a,
        'unit_id': unit_b,
        'evidence': 'Cross-book unit mismatch.',
        'project_id': proj['id'],
    })
    assert mismatched_work_unit['work_record_entry']['details']['verified_by_library'] is False
    assert mismatched_work_unit['work_record_entry']['details']['unresolved_target'] is True

    mismatched_scope = lib.record_usage({
        'kind': 'inspected',
        'work_id': work_a,
        'target_scope': 'work',
        'target_id': passage_a,
        'evidence': 'Scope claims work while target_id is a passage.',
        'project_id': proj['id'],
    })
    assert mismatched_scope['work_record_entry']['details']['verified_by_library'] is False
    assert mismatched_scope['work_record_entry']['details']['unresolved_target'] is True

    coherent_usage = lib.record_usage({
        'kind': 'inspected',
        'work_id': work_a,
        'passage_id': passage_a,
        'target_scope': 'passage',
        'target_id': passage_a,
        'evidence': 'Coherent work and passage IDs.',
        'project_id': proj['id'],
    })
    assert coherent_usage['work_record_entry']['details']['verified_by_library'] is True
    assert 'unresolved_target' not in coherent_usage['work_record_entry']['details']

    # Same-book section↔unit and section↔selection containment mismatches fail closed,
    # and fine-grained declared target_scope with only work_id fails closed.
    from book_library import block_records as br_mod

    unit_a_2 = env['paged_unit_2']
    with lib._db() as db:
        u1_blocks = br_mod.blocks_for_unit(db, unit_a)
        u2_blocks = br_mod.blocks_for_unit(db, unit_a_2)
    sec_ch1 = next(b['section_id'] for b in u1_blocks if b.get('id') == body_block['id'])
    sec_ch2 = next(b['section_id'] for b in u2_blocks if b.get('section_id') and b['section_id'] != sec_ch1)

    mismatched_sec_unit = lib.record_usage({
        'kind': 'inspected',
        'work_id': work_a,
        'target_scope': 'section',
        'target_id': sec_ch1,
        'unit_id': unit_a_2,
        'evidence': 'Chapter 1 section paired with Chapter 2 unit in same book.',
        'project_id': proj['id'],
    })
    assert mismatched_sec_unit['work_record_entry']['details']['verified_by_library'] is False
    assert mismatched_sec_unit['work_record_entry']['details']['unresolved_target'] is True

    mismatched_sec_sel = lib.record_usage({
        'kind': 'inspected',
        'work_id': work_a,
        'target_scope': 'section',
        'target_id': sec_ch2,
        'selection_id': agent_sel['id'],
        'evidence': 'Chapter 2 section paired with Chapter 1 selection in same book.',
        'project_id': proj['id'],
    })
    assert mismatched_sec_sel['work_record_entry']['details']['verified_by_library'] is False
    assert mismatched_sec_sel['work_record_entry']['details']['unresolved_target'] is True

    for missing_scope in ('passage', 'unit', 'selection', 'section'):
        missing_entity = lib.record_usage({
            'kind': 'inspected',
            'work_id': work_a,
            'target_scope': missing_scope,
            'evidence': f'Declared {missing_scope} scope without resolving a {missing_scope} entity.',
            'project_id': proj['id'],
        })
        assert missing_entity['work_record_entry']['details']['verified_by_library'] is False
        assert missing_entity['work_record_entry']['details']['unresolved_target'] is True

    coherent_sec_sel_unit = lib.record_usage({
        'kind': 'inspected',
        'work_id': work_a,
        'target_scope': 'section',
        'target_id': sec_ch1,
        'unit_id': unit_a,
        'selection_id': agent_sel['id'],
        'evidence': 'Coherent Chapter 1 section, unit, and selection.',
        'project_id': proj['id'],
    })
    assert coherent_sec_sel_unit['work_record_entry']['details']['verified_by_library'] is True
    assert 'unresolved_target' not in coherent_sec_sel_unit['work_record_entry']['details']
    assert lib.verify_work_record(proj['id'])['valid'] is True


def test_durability_barriers_jsonl_corruption_selection_ops_and_replay_edge_cases(tmp_path, monkeypatch):
    """Covers directory-barrier recovery gating, JSONL UTF-8/torn-line boundaries, selection operation IDs and actor keys, concurrent bibliography and removed-source retries, series child isolation, explicit usage target/locator checks, work-only scan skipping, and resolved usage scope."""
    import errno
    from fastapi.testclient import TestClient
    from book_library import storage as storage_mod
    from book_library import unit_citations as uc_mod
    from book_library.web import create_app
    from book_library.work_record import Actor, WorkRecordStore

    env = _seed_library(tmp_path)
    lib = env['lib']
    work_a = env['paged_work']['id']
    unit_a = env['paged_unit_1']
    passage_a = env['paged_passage']
    course = lib.create_course(term='Spring 2027', title='Durability & Replay Seminar')
    proj = lib.create_project(title='Durability Project', course_id=course['id'])
    real_append = WorkRecordStore.append

    def fail_append_once():
        fired = {'flag': False}

        def wrapped(self, *args, **kwargs):
            if not fired['flag']:
                fired['flag'] = True
                raise OSError('Simulated work-record append interruption.')
            return real_append(self, *args, **kwargs)

        return fired, wrapped

    # 1. JSONL reader reports invalid UTF-8 in completed rows, while tolerating
    #    torn trailing UTF-8 and interrupted JSON fragments.
    probe_jsonl = tmp_path / 'probe.jsonl'
    probe_jsonl.write_bytes(b'{"ok":1}\n\xff\xfe{"bad":2}\n{"ok":3}\n')
    with pytest.raises(UnicodeDecodeError):
        storage_mod.jsonl(probe_jsonl)
    probe_jsonl.write_bytes(b'{"ok":1}\n{"torn":')
    assert storage_mod.jsonl(probe_jsonl) == [{'ok': 1}]
    probe_jsonl.write_bytes(b'{"ok":1}\n\xff\xfe')
    assert storage_mod.jsonl(probe_jsonl) == [{'ok': 1}]

    # 2. First-create append_jsonl directory-fsync failure writes zero rows and never completes a Project entry.
    usage_log = lib.state / 'usage.jsonl'
    assert not usage_log.exists()
    real_fsync_dir = storage_mod.fsync_dir
    dir_fault_usage = False

    def fail_state_dir_fsync(path):
        nonlocal dir_fault_usage
        if Path(path) == lib.state:
            dir_fault_usage = True
            raise OSError(errno.EIO, 'Simulated state directory fsync failure.')
        return real_fsync_dir(path)

    count_before_dir_fault = lib.project_work_record(proj['id'])['verification']['entry_count']
    monkeypatch.setattr(storage_mod, 'fsync_dir', fail_state_dir_fsync)
    with pytest.raises(OSError, match='Simulated state directory fsync failure'):
        lib.record_usage({
            'kind': 'inspected',
            'work_id': work_a,
            'evidence': 'Must not survive failed dir fsync.',
            'project_id': proj['id'],
            'request_id': 'req_dir_barrier_usage_1',
        })
    assert dir_fault_usage is True
    assert not usage_log.exists()
    monkeypatch.setattr(storage_mod, 'fsync_dir', real_fsync_dir)
    rec_after_first_create_fail = lib.recover_work_record(proj['id'])
    assert rec_after_first_create_fail['recovered_entries'] == []
    assert lib.project_work_record(proj['id'])['verification']['entry_count'] == count_before_dir_fault

    # 3. append_jsonl_batch directory-fsync failure blocks recovery from completing a Project entry
    #    until the directory barrier actually succeeds.
    draft = lib.review_draft(work_a)
    ctx = lib.review_context(work_a)
    lib.save_review_draft(
        work_a,
        {'bibliography.publisher': {'value': 'Barrier Checked Press', 'evidence': 'Imprint.', 'verified': True}},
        revision=ctx['revision'],
        expected_version=draft['version'],
    )
    draft_after = lib.review_draft(work_a)
    ctx_after = lib.review_context(work_a)
    barrier_calls = 0

    def fail_state_dir_for_batch(path):
        nonlocal barrier_calls
        if Path(path) == lib.state:
            barrier_calls += 1
            raise OSError(errno.EIO, 'Persistent state dir fsync error.')
        return real_fsync_dir(path)

    monkeypatch.setattr(storage_mod, 'fsync_dir', fail_state_dir_for_batch)
    with pytest.raises(OSError, match='Persistent state dir fsync error'):
        lib.apply_review(
            work_a,
            ['bibliography.publisher'],
            revision=ctx_after['revision'],
            expected_version=draft_after['version'],
            request_id='req_dir_barrier_batch_1',
            project_id=proj['id'],
        )
    assert barrier_calls == 1
    assert work_records.pending_activities_path(lib, proj['id']).exists()
    assert lib.project_work_record(proj['id'])['verification']['entry_count'] == count_before_dir_fault

    # While directory fsync still fails, recover_work_record MUST raise and MUST NOT write a Project entry or clear the marker.
    with pytest.raises(OSError) as rec_barrier_exc:
        lib.recover_work_record(proj['id'])
    assert rec_barrier_exc.value.errno == errno.EIO
    assert barrier_calls >= 2
    assert work_records.pending_activities_path(lib, proj['id']).exists()
    assert lib.project_work_record(proj['id'])['verification']['entry_count'] == count_before_dir_fault

    # Once directory fsync heals, recovery barriers lib.state and completes the Project entry cleanly.
    monkeypatch.setattr(storage_mod, 'fsync_dir', real_fsync_dir)
    healed_rec = lib.recover_work_record(proj['id'])
    assert len(healed_rec['recovered_entries']) == 1
    assert not work_records.pending_activities_path(lib, proj['id']).exists()
    assert lib.project_work_record(proj['id'])['verification']['entry_count'] == count_before_dir_fault + 1

    # 4a. Same-value Series save never touches child governance, tampered logs, or unreadable child journals.
    import os as _os
    series_rename = lib.create_series(title='Original Series Title', work_record_enabled=True)
    child_rename_override = lib.create_project(
        title='Overridden Child Rename', series_id=series_rename['id'], work_record_enabled=True
    )
    bad_rename_pending = work_records.pending_activities_path(lib, child_rename_override['id'])
    bad_rename_pending.parent.mkdir(parents=True, exist_ok=True)
    bad_rename_pending.write_text('{corrupt\n', encoding='utf-8')
    store_path = lib.state / 'projects.json'
    rename_store = json.loads(store_path.read_text(encoding='utf-8'))
    stuck_governance = {
        'entry_id': 'wre_stuck_gov_1',
        'entry_type': 'work_record_disabled',
        'producer': 'reading_room',
        'summary': 'Paused Project work record.',
        'details': {'enabled': False, 'source': 'project'},
        'target_updates': {'work_record_enabled': False},
    }
    rename_store['projects'][child_rename_override['id']]['work_record_pending_event'] = stuck_governance
    storage_mod.atomic_json(store_path, rename_store)
    child_log = lib.state / WORK_RECORDS_DIRNAME / child_rename_override['id'] / 'entries.jsonl'
    tampered_child_log = child_log.read_bytes() + b'{"tampered":true}\n'
    child_log.write_bytes(tampered_child_log)
    renamed_series = lib.update_series(series_rename['id'], title='Renamed Series Title', work_record_enabled=True)
    assert renamed_series['title'] == 'Renamed Series Title'
    # Verify persisted Series title and untouched broken child governance/log/journal from disk.
    assert lib.series(series_rename['id'])['title'] == 'Renamed Series Title'
    persisted_rename_store = json.loads(store_path.read_text(encoding='utf-8'))
    assert persisted_rename_store['series'][series_rename['id']]['title'] == 'Renamed Series Title'
    assert persisted_rename_store['projects'][child_rename_override['id']]['work_record_pending_event'] == stuck_governance
    assert child_log.read_bytes() == tampered_child_log
    assert bad_rename_pending.read_text(encoding='utf-8') == '{corrupt\n'

    # 4b. Actual Series toggle uses an independent fixture: flushes inheriting children while leaving
    #     an overridden child and its corrupt pending activity journal untouched on disk.
    series_toggle = lib.create_series(title='Toggle Series', work_record_enabled=True)
    child_toggle_override = lib.create_project(
        title='Overridden Child Toggle', series_id=series_toggle['id'], work_record_enabled=True
    )
    child_toggle_inherit = lib.create_project(title='Inheriting Child Toggle', series_id=series_toggle['id'])
    bad_toggle_pending = work_records.pending_activities_path(lib, child_toggle_override['id'])
    bad_toggle_pending.parent.mkdir(parents=True, exist_ok=True)
    bad_toggle_pending.write_text('{corrupt\n', encoding='utf-8')
    toggled_series = lib.update_series(series_toggle['id'], work_record_enabled=False)
    assert toggled_series['work_record_enabled'] is False
    assert lib.series(series_toggle['id'])['work_record_enabled'] is False
    assert lib.project(child_toggle_inherit['id'])['work_record_enabled'] is False
    assert lib.project(child_toggle_override['id'])['work_record_enabled'] is True
    assert bad_toggle_pending.read_text(encoding='utf-8') == '{corrupt\n'
    bad_toggle_pending.unlink()
    bad_rename_pending.unlink()

    # Non-regular file (FIFO) in place of primary log fails closed without blocking or leaking private filesystem paths.
    if hasattr(_os, 'mkfifo'):
        fifo_dir = tmp_path / 'fifo_probe' / '.library'
        fifo_dir.mkdir(parents=True)
        fifo_curation = fifo_dir / 'curation.jsonl'
        _os.mkfifo(fifo_curation)

        class _FifoLib:
            state = fifo_dir

        with pytest.raises(ValueError, match='Library curation log must be an ordinary file') as fifo_exc:
            work_records.ensure_primary_log_durable_locked(_FifoLib(), 'annotation')
        assert str(fifo_dir) not in str(fifo_exc.value)

    # 5. Unambiguous pending-selection actor key + operation-id matching against unlinked selection writes.
    actor_ab_c = Actor.agent('c', actor_id='a:b')
    actor_a_bc = Actor.agent('b:c', actor_id='a')
    assert work_records.selection_actor_key(actor_ab_c) != work_records.selection_actor_key(actor_a_bc)

    unit_blocks = lib.read_unit(unit_a)['blocks']
    body_block = next(b for b in unit_blocks if 'Copper birds' in b['text'])
    ranges_unlinked = [{'block_id': body_block['id'], 'start': 0, 'end': 10}]
    ranges_agent = [{'block_id': body_block['id'], 'start': 0, 'end': 16}]

    # Project-linked selection fails BEFORE selections.jsonl write -> unlinked caller writes same span ->
    # recover_work_record MUST NOT attribute the unlinked write to proj.
    real_uc_append = uc_mod.append_jsonl
    sel_write_failed = False

    def fail_selection_write(*args, **kwargs):
        nonlocal sel_write_failed
        sel_write_failed = True
        raise OSError('Simulated selections.jsonl pre-write crash.')

    count_before_sel_op = lib.project_work_record(proj['id'])['verification']['entry_count']
    monkeypatch.setattr(uc_mod, 'append_jsonl', fail_selection_write)
    with pytest.raises(OSError, match='Simulated selections.jsonl pre-write crash'):
        lib.create_selection(unit_a, ranges_unlinked, project_id=proj['id'])
    assert sel_write_failed is True
    assert work_records.pending_activities_path(lib, proj['id']).exists()
    monkeypatch.setattr(uc_mod, 'append_jsonl', real_uc_append)

    unlinked_sel = lib.create_selection(unit_a, ranges_unlinked)
    assert 'selection_operation_id' not in unlinked_sel
    rec_sel_op = lib.recover_work_record(proj['id'])
    assert rec_sel_op['recovered_entries'] == []
    assert not work_records.pending_activities_path(lib, proj['id']).exists()
    assert lib.project_work_record(proj['id'])['verification']['entry_count'] == count_before_sel_op

    # Ambiguous-colon agents cannot hijack each other's pending selection marker.
    fired_ag, wrapped_ag = fail_append_once()
    monkeypatch.setattr(WorkRecordStore, 'append', wrapped_ag)
    with pytest.raises(OSError, match='Simulated work-record append interruption'):
        lib.create_selection(unit_a, ranges_agent, project_id=proj['id'], actor=actor_ab_c)
    assert fired_ag['flag'] is True
    monkeypatch.setattr(WorkRecordStore, 'append', real_append)

    sel_other_agent = lib.create_selection(unit_a, ranges_agent, project_id=proj['id'], actor=actor_a_bc)
    assert sel_other_agent['work_record_entry']['actor'] == actor_a_bc.to_dict()
    # Both distinct agents now have their own distinct entries (actor_ab_c flushed + actor_a_bc recorded).
    agent_entries = [
        e for e in lib.project_work_record(proj['id'])['entries']
        if e['entry_type'] == 'agent_selection'
    ]
    assert {tuple(e['actor'].items()) for e in agent_entries} >= {
        tuple(actor_ab_c.to_dict().items()),
        tuple(actor_a_bc.to_dict().items()),
    }

    # 6. Explicit target_id preserved with passage_id, locator included in usage replay identity,
    #    work-only usage skips selections.jsonl scan, and bare unit target_id records scope='unit'.
    bogus_with_passage = lib.record_usage({
        'kind': 'inspected',
        'passage_id': passage_a,
        'target_id': 'nonexistent_target_id',
        'evidence': 'Explicit mismatched target alongside passage_id.',
        'project_id': proj['id'],
    })
    assert bogus_with_passage['target_id'] == 'nonexistent_target_id'
    assert bogus_with_passage['work_record_entry']['details']['verified_by_library'] is False
    assert bogus_with_passage['work_record_entry']['details']['unresolved_target'] is True

    valid_passage_only = lib.record_usage({
        'kind': 'inspected',
        'passage_id': passage_a,
        'evidence': 'Passage-only request defaults target_id cleanly.',
        'project_id': proj['id'],
    })
    assert valid_passage_only['target_id'] == passage_a
    assert valid_passage_only['work_record_entry']['details']['verified_by_library'] is True

    loc_first = lib.record_usage({
        'kind': 'used',
        'work_id': work_a,
        'locator': {'type': 'page', 'value': '42', 'verified': True},
        'evidence': 'Checked p. 42.',
        'request_id': 'req_locator_replay_1',
    })
    assert loc_first.get('duplicate') is not True
    loc_exact_replay = lib.record_usage({
        'kind': 'used',
        'work_id': work_a,
        'locator': {'type': 'page', 'value': '42', 'verified': True},
        'evidence': 'Checked p. 42.',
        'request_id': 'req_locator_replay_1',
    })
    assert loc_exact_replay['duplicate'] is True
    with pytest.raises(ValueError, match='different usage event'):
        lib.record_usage({
            'kind': 'used',
            'work_id': work_a,
            'locator': {'type': 'page', 'value': '43', 'verified': True},
            'evidence': 'Checked p. 42.',
            'request_id': 'req_locator_replay_1',
        })

    # Explicit target_scope='work' skips scanning selections.jsonl.
    real_wr_jsonl = work_records.jsonl
    selections_scanned = False

    def spy_wr_jsonl(path):
        nonlocal selections_scanned
        if Path(path).name == 'selections.jsonl':
            selections_scanned = True
        return real_wr_jsonl(path)

    monkeypatch.setattr(work_records, 'jsonl', spy_wr_jsonl)
    work_only_usage = lib.record_usage({
        'kind': 'inspected',
        'target_scope': 'work',
        'work_id': work_a,
        'evidence': 'Whole-work note.',
        'project_id': proj['id'],
    })
    monkeypatch.setattr(work_records, 'jsonl', real_wr_jsonl)
    assert selections_scanned is False
    assert work_only_usage['work_record_entry']['details']['verified_by_library'] is True
    assert work_only_usage['work_record_entry']['details']['scope'] == 'work'

    # Bare target_id pointing to an indexed unit stores resolved scope='unit' in details and summary.
    bare_unit_usage = lib.record_usage({
        'kind': 'inspected',
        'target_id': unit_a,
        'evidence': 'Bare unit target_id.',
        'project_id': proj['id'],
    })
    assert bare_unit_usage['work_record_entry']['details']['verified_by_library'] is True
    assert bare_unit_usage['work_record_entry']['details']['scope'] == 'unit'
    assert 'reading unit' in bare_unit_usage['work_record_entry']['summary']

    # 7. Concurrent bibliography edit does NOT break an unchanged retry with the same request_id.
    app = create_app(lib, enable_intake_worker=False)
    with TestClient(app, base_url='http://localhost') as client:
        headers = _csrf_headers(client)
        fired_bib, wrapped_bib = fail_append_once()
        monkeypatch.setattr(WorkRecordStore, 'append', wrapped_bib)
        orig_bib_fields = {
            'title': 'Concurrent Safe Title',
            'publisher': 'Barrier Checked Press',
            'evidence': 'Checked title page.',
            'project_id': proj['id'],
            'request_id': 'req_bib_concurrent_1',
        }
        with pytest.raises(OSError, match='Simulated work-record append interruption'):
            client.post(
                f'/api/ui/bibliography/{work_a}',
                headers=headers,
                json={'fields': orig_bib_fields},
            )
        assert fired_bib['flag'] is True
        monkeypatch.setattr(WorkRecordStore, 'append', real_append)

        # Concurrent edit changes publisher to a newer value before the first request retries.
        lib.annotate(
            work_a,
            {'field': 'bibliography', 'value': {'publisher': 'Newer Concurrent Press'}, 'origin': 'user', 'status': 'confirmed', 'evidence': 'Later imprint check.'},
        )
        bib_retry = client.post(
            f'/api/ui/bibliography/{work_a}',
            headers=headers,
            json={'fields': orig_bib_fields},
        )
        assert bib_retry.status_code == 200
        assert 'saved=true' in bib_retry.json().get('redirect', '')
        assert not work_records.pending_activities_path(lib, proj['id']).exists()
        # Concurrent publisher edit is preserved (not overwritten back to Barrier Checked Press).
        assert lib.bibliography_record(work_a)['record']['publisher'] == 'Newer Concurrent Press'

    # 8. Target-usage and annotate exact replays succeed even after source/target removal, while new writes fail.
    fired_tu, wrapped_tu = fail_append_once()
    monkeypatch.setattr(WorkRecordStore, 'append', wrapped_tu)
    tu_event = {
        'kind': 'selected',
        'purpose': 'research',
        'project_id': proj['id'],
        'request_id': 'req_removed_source_usage_1',
        'notes': 'Captured before source removal.',
    }
    with pytest.raises(OSError, match='Simulated work-record append interruption'):
        lib.record_target_usage('unit', unit_a, tu_event, producer='reading_room_ui')
    assert fired_tu['flag'] is True
    monkeypatch.setattr(WorkRecordStore, 'append', real_append)

    # Remove the underlying EPUB file so rereading/citing the unit would fail.
    epub_file = env['root'] / 'Paged' / 'Treatise.epub'
    epub_file.unlink()

    tu_replay = lib.record_target_usage('unit', unit_a, tu_event, producer='reading_room_ui')
    assert tu_replay['duplicate'] is True
    assert tu_replay['work_record_entry']['entry_type'] == 'author_note'
    with pytest.raises(ValueError, match='different usage event'):
        lib.record_target_usage('unit', unit_a, {**tu_event, 'notes': 'Changed note'}, producer='reading_room_ui')
    with pytest.raises(ValueError):
        lib.record_target_usage('unit', unit_a, {**tu_event, 'request_id': 'req_removed_source_usage_2'}, producer='reading_room_ui')

    # Annotate replay after target disappears from catalog: exact replay recovers, new request fails validation.
    fired_ann_gone, wrapped_ann_gone = fail_append_once()
    monkeypatch.setattr(WorkRecordStore, 'append', wrapped_ann_gone)
    ann_payload = {'field': 'notes', 'value': 'Saved before catalog removal.', 'status': 'confirmed', 'evidence': 'Checked.'}
    with pytest.raises(OSError, match='Simulated work-record append interruption'):
        lib.annotate(work_a, ann_payload, project_id=proj['id'], request_id='req_gone_target_ann_1')
    assert fired_ann_gone['flag'] is True
    monkeypatch.setattr(WorkRecordStore, 'append', real_append)

    cat_path = lib.state / 'catalog.json'
    cat_data = json.loads(cat_path.read_text(encoding='utf-8'))
    cat_data['works'].pop(work_a, None)
    storage_mod.atomic_json(cat_path, cat_data)

    ann_replay = lib.annotate(work_a, ann_payload, project_id=proj['id'], request_id='req_gone_target_ann_1')
    assert ann_replay['duplicate'] is True
    assert ann_replay['work_record_entry']['details']['note'] == 'Saved before catalog removal.'
    with pytest.raises(ValueError, match='different annotation'):
        lib.annotate(work_a, {**ann_payload, 'value': 'Modified'}, project_id=proj['id'], request_id='req_gone_target_ann_1')
    with pytest.raises(ValueError, match='Unknown work'):
        lib.annotate(work_a, ann_payload, project_id=proj['id'], request_id='req_gone_target_ann_2')
    assert lib.verify_work_record(proj['id'])['valid'] is True


def test_preview_messages_form_signatures_review_safety_jsonl_repair_and_recovery_guards(tmp_path, monkeypatch):
    """Verify citation preview messages, form signatures, review recovery/actor safety, JSONL repair, SQLite lifecycle, and flush authorization."""
    import sqlite3
    from book_library import citations as citations_mod
    from book_library import review as review_mod
    from book_library import service as service_mod
    from book_library import storage as storage_mod
    from book_library import unit_citations as uc_mod
    from book_library.review import ReviewConflict
    from book_library.work_record import WorkRecordStore

    env = _seed_library(tmp_path)
    lib = env['lib']
    work_a = env['paged_work']['id']
    unit_a = env['paged_unit_1']
    passage_a = env['paged_passage']
    with lib._db() as db:
        row_a = db.execute('SELECT section_id FROM passages WHERE id=?', (passage_a,)).fetchone()
        section_a = row_a['section_id']
        other_sec_row = db.execute('SELECT id FROM sections WHERE id != ? LIMIT 1', (section_a,)).fetchone()
        other_section_id = other_sec_row['id']

    course = lib.create_course(term='Spring 2027', title='Edge Hardening')
    proj = lib.create_project(title='Enabled Edge Project', course_id=course['id'])
    proj_off = lib.create_project(title='Disabled Edge Project')

    real_append = WorkRecordStore.append

    def fail_append_once():
        fired = {'flag': False}

        def wrapped(self, *args, **kwargs):
            if not fired['flag']:
                fired['flag'] = True
                raise OSError('Simulated work-record append interruption.')
            return real_append(self, *args, **kwargs)

        return fired, wrapped

    # 1. Citation previews pass through recorder message even when recorded=False; passive previews stay quiet.
    app = create_app(lib, enable_intake_worker=False)
    with TestClient(app, base_url='http://localhost') as client:
        headers = _csrf_headers(client)
        r_passage_off = client.post(
            f'/api/ui/cite/{passage_a}/preview',
            headers=headers,
            json={
                'fields': {
                    'project_id': proj_off['id'],
                    'locator_type': 'page',
                    'locator_value': '42',
                    'locator_verified': 'yes',
                    'locator_evidence': 'Checked printed page 42.',
                },
            },
        )
        assert r_passage_off.status_code == 200
        assert 'is off' in r_passage_off.json()['data']['message'].lower()
        assert 'nothing was recorded' in r_passage_off.json()['data']['message'].lower()

        r_unit_off = client.post(
            f'/api/ui/cite/unit/{unit_a}/preview',
            headers=headers,
            json={
                'fields': {
                    'project_id': proj_off['id'],
                    'locator_type': 'page',
                    'locator_value': '42',
                    'locator_verified': 'yes',
                    'locator_evidence': 'Checked printed page 42.',
                },
            },
        )
        assert r_unit_off.status_code == 200
        assert 'is off' in r_unit_off.json()['data']['message'].lower()
        assert 'nothing was recorded' in r_unit_off.json()['data']['message'].lower()

        r_passive = client.post(
            f'/api/ui/cite/{passage_a}/preview',
            headers=headers,
            json={
                'fields': {
                    'project_id': proj_off['id'],
                    'locator_type': 'page',
                    'locator_value': '42',
                    'locator_verified': '',
                },
            },
        )
        assert r_passive.status_code == 200
        assert r_passive.json()['data']['message'] == ''
        r_unit_passive = client.post(
            f'/api/ui/cite/unit/{unit_a}/preview',
            headers=headers,
            json={
                'fields': {
                    'project_id': proj_off['id'],
                    'locator_type': 'page',
                    'locator_value': '42',
                    'locator_verified': '',
                },
            },
        )
        assert r_unit_passive.status_code == 200
        assert r_unit_passive.json()['data']['message'] == ''
        assert lib.project_work_record(proj_off['id'])['verification']['entry_count'] == 0

        # 2. Bibliography form retries compare a contributor-independent form signature.
        lib.annotate(
            work_a,
            {
                'field': 'bibliography',
                'value': {
                    'authors': [{'given': 'Jane', 'family': 'Doe', 'suffix': 'Jr.'}],
                    'publisher': 'Seed Structured Press',
                    'edition': '1st ed.',
                },
                'origin': 'user',
                'status': 'confirmed',
                'evidence': 'Seeded structured author.',
            },
        )
        fired_sig, wrapped_sig = fail_append_once()
        monkeypatch.setattr(WorkRecordStore, 'append', wrapped_sig)
        struct_form = {
            'title': 'Synthetic Paged Treatise',
            'authors': 'Jane Doe, Jr.',
            'publisher': 'Seed Structured Press',
            'edition': '1st ed.',
            'verify_unchanged': 'yes',
            'evidence': 'Verified structured author on title page.',
            'project_id': proj['id'],
            'request_id': 'req_bib_struct_sig_1',
        }
        with pytest.raises(OSError, match='Simulated work-record append interruption'):
            client.post(f'/api/ui/bibliography/{work_a}', headers=headers, json={'fields': struct_form})
        assert fired_sig['flag'] is True
        monkeypatch.setattr(WorkRecordStore, 'append', real_append)

        # request_signature is persisted internally on disk but stripped from effective curation.
        raw_bib_row = next(e for e in lib._curation() if e.get('request_id') == 'req_bib_struct_sig_1')
        assert raw_bib_row.get('request_signature', '').startswith('bibform_')
        assert raw_bib_row['value']['authors'] == [{'given': 'Jane', 'family': 'Doe', 'suffix': 'Jr.'}]
        _, eff_edits = lib._effective(lib._catalog())
        assert 'request_signature' not in eff_edits[(work_a, 'bibliography')]
        assert 'work_record_decision' not in eff_edits[(work_a, 'bibliography')]

        # A concurrent edit replaces the structured author before the form retries.
        lib.annotate(
            work_a,
            {
                'field': 'bibliography',
                'value': {'authors': [{'given': 'John', 'family': 'Smith'}]},
                'origin': 'user',
                'status': 'confirmed',
                'evidence': 'Concurrent author correction.',
            },
        )
        # Identical retry succeeds despite changed contributor data and preserves the concurrent edit.
        r_sig_retry = client.post(f'/api/ui/bibliography/{work_a}', headers=headers, json={'fields': struct_form})
        assert r_sig_retry.status_code == 200
        assert 'saved=true' in r_sig_retry.json().get('redirect', '')
        assert not work_records.pending_activities_path(lib, proj['id']).exists()
        assert lib.bibliography_record(work_a)['record']['authors'] == [{'given': 'John', 'family': 'Smith'}]

        # Save a partial diff (edition is unchanged -> omitted from saved patch), then alter the omitted field on retry -> 400.
        partial_form = {
            'title': 'Synthetic Paged Treatise',
            'authors': 'John Smith',
            'publisher': 'Partial Patch Press',
            'edition': '1st ed.',
            'evidence': 'Checked imprint.',
            'project_id': proj['id'],
            'request_id': 'req_bib_partial_sig_2',
        }
        r_partial = client.post(f'/api/ui/bibliography/{work_a}', headers=headers, json={'fields': partial_form})
        assert r_partial.status_code == 200
        assert 'saved=true' in r_partial.json().get('redirect', '')
        partial_row = next(e for e in lib._curation() if e.get('request_id') == 'req_bib_partial_sig_2')
        assert 'edition' not in partial_row['value']
        r_altered_omitted = client.post(
            f'/api/ui/bibliography/{work_a}',
            headers=headers,
            json={'fields': {**partial_form, 'edition': '2nd ed.'}},
        )
        assert r_altered_omitted.status_code == 400
        r_altered_verify = client.post(
            f'/api/ui/bibliography/{work_a}',
            headers=headers,
            json={'fields': {**partial_form, 'verify_unchanged': 'yes'}},
        )
        assert r_altered_verify.status_code == 400
        r_altered_project = client.post(
            f'/api/ui/bibliography/{work_a}',
            headers=headers,
            json={'fields': {**struct_form, 'project_id': proj_off['id']}},
        )
        assert r_altered_project.status_code == 400

    # 3. Review recovery keeps draft revision unchanged when unapplied changes remain, preventing stale overwrites.
    ctx_r3 = lib.review_context(work_a)
    draft_r3 = lib.review_draft(work_a)
    saved_r3 = lib.save_review_draft(
        work_a,
        {
            'bibliography.title': {'value': 'Recovered Draft Title', 'evidence': 'Title page.', 'verified': True},
            'bibliography.publisher': {'value': 'Stale Draft Press', 'evidence': 'Imprint.', 'verified': True},
        },
        revision=ctx_r3['revision'],
        expected_version=draft_r3['version'],
    )
    fired_rev, wrapped_rev = fail_append_once()
    monkeypatch.setattr(WorkRecordStore, 'append', wrapped_rev)
    with pytest.raises(OSError, match='Simulated work-record append interruption'):
        lib.apply_review(
            work_a,
            ['bibliography.title'],
            revision=saved_r3['revision'],
            expected_version=saved_r3['version'],
            request_id='req_rev_stale_guard_1',
            project_id=proj['id'],
        )
    assert fired_rev['flag'] is True
    monkeypatch.setattr(WorkRecordStore, 'append', real_append)

    # Concurrent correction updates publisher before the interrupted apply retries.
    lib.annotate(
        work_a,
        {
            'field': 'bibliography',
            'value': {'publisher': 'Newer Live Press'},
            'origin': 'user',
            'status': 'confirmed',
            'evidence': 'Later check.',
        },
    )
    rec_rev = lib.apply_review(
        work_a,
        ['bibliography.title'],
        revision=saved_r3['revision'],
        expected_version=saved_r3['version'],
        request_id='req_rev_stale_guard_1',
        project_id=proj['id'],
    )
    assert rec_rev['duplicate'] is True
    assert rec_rev['work_record_entry']['entry_type'] == 'citation_verified'
    draft_after_rec = lib.review_draft(work_a)
    assert draft_after_rec['stale'] is True
    assert draft_after_rec['revision'] == saved_r3['revision']
    assert 'bibliography.publisher' in draft_after_rec['changes']
    latest_ctx = lib.review_context(work_a)
    with pytest.raises(ReviewConflict, match='Current information changed'):
        lib.apply_review(
            work_a,
            ['bibliography.publisher'],
            revision=latest_ctx['revision'],
            expected_version=draft_after_rec['version'],
            request_id='req_rev_stale_guard_2',
        )
    assert lib.bibliography_record(work_a)['record']['publisher'] == 'Newer Live Press'

    # 4. apply_review rejects agent actors before writing, while author apply preserves origin='user' and ai_provenance.
    rebased = lib.rebase_review_draft(work_a, expected_version=draft_after_rec['version'])
    ctx_r4 = lib.review_context(work_a)
    saved_r4 = lib.save_review_draft(
        work_a,
        {
            'bibliography.edition': {
                'value': '3rd ed.',
                'evidence': 'Author verified AI suggestion on title page.',
                'verified': True,
                'ai_provenance': {'model': 'synthetic-reviewer', 'proposal_id': 'prop_1'},
            },
        },
        revision=ctx_r4['revision'],
        expected_version=rebased['version'],
    )
    curation_before_agent = len(lib._curation())
    entries_before_agent = lib.project_work_record(proj['id'])['verification']['entry_count']
    with pytest.raises(ValueError, match='author'):
        lib.apply_review(
            work_a,
            ['bibliography.edition'],
            revision=saved_r4['revision'],
            expected_version=saved_r4['version'],
            request_id='req_rev_agent_reject_1',
            project_id=proj['id'],
            actor=Actor.agent('Codex'),
        )
    assert len(lib._curation()) == curation_before_agent
    assert lib.project_work_record(proj['id'])['verification']['entry_count'] == entries_before_agent

    author_applied = lib.apply_review(
        work_a,
        ['bibliography.edition'],
        revision=saved_r4['revision'],
        expected_version=saved_r4['version'],
        request_id='req_rev_author_ok_1',
        project_id=proj['id'],
        actor=Actor.user(),
    )
    assert author_applied['saved'] is True
    applied_row = next(e for e in lib._curation() if e.get('review_request_id') == 'req_rev_author_ok_1')
    assert applied_row['origin'] == 'user'
    assert applied_row['ai_provenance'] == {'model': 'synthetic-reviewer', 'proposal_id': 'prop_1'}
    assert author_applied['work_record_entry']['category'] == 'author_work'

    # 5. record_usage leaves target_scope unset when caller provides target_id alongside passage_id.
    sec_and_passage = lib.record_usage({
        'kind': 'inspected',
        'target_id': section_a,
        'passage_id': passage_a,
        'evidence': 'Section target containing the cited passage.',
        'project_id': proj['id'],
    })
    assert 'target_scope' not in sec_and_passage
    assert sec_and_passage['work_record_entry']['details']['verified_by_library'] is True
    assert 'unresolved_target' not in sec_and_passage['work_record_entry']['details']

    wrong_sec_and_passage = lib.record_usage({
        'kind': 'inspected',
        'target_id': other_section_id,
        'passage_id': passage_a,
        'evidence': 'Mismatched section target alongside passage.',
        'project_id': proj['id'],
    })
    assert wrong_sec_and_passage['work_record_entry']['details']['verified_by_library'] is False
    assert wrong_sec_and_passage['work_record_entry']['details']['unresolved_target'] is True

    # 6. append_jsonl and append_jsonl_batch repair torn UTF-8 tails without corrupting readable history,
    #    preserve valid unterminated rows, and still report invalid UTF-8 on completed rows.
    torn_single = tmp_path / 'torn_single.jsonl'
    storage_mod.append_jsonl(torn_single, {'id': 'row_1', 'text': 'Healthy first row'})
    with torn_single.open('ab') as fh:
        fh.write(b'{"id":"torn","text":"' + '—'.encode('utf-8')[:2])
    assert [r['id'] for r in storage_mod.jsonl(torn_single)] == ['row_1']
    storage_mod.append_jsonl(torn_single, {'id': 'row_2', 'text': 'Recovered second row'})
    assert [r['id'] for r in storage_mod.jsonl(torn_single)] == ['row_1', 'row_2']

    torn_batch = tmp_path / 'torn_batch.jsonl'
    storage_mod.append_jsonl(torn_batch, {'id': 'b_1'})
    with torn_batch.open('ab') as fh:
        fh.write(b'{"id":"torn_b","text":"' + 'é'.encode('utf-8')[:1])
    storage_mod.append_jsonl_batch(torn_batch, [{'id': 'b_2'}, {'id': 'b_3'}])
    assert [r['id'] for r in storage_mod.jsonl(torn_batch)] == ['b_1', 'b_2', 'b_3']

    no_nl_single = tmp_path / 'no_nl_single.jsonl'
    no_nl_single.write_bytes(b'{"id":"n_1"}\n{"id":"n_2"}')
    storage_mod.append_jsonl(no_nl_single, {'id': 'n_3'})
    assert [r['id'] for r in storage_mod.jsonl(no_nl_single)] == ['n_1', 'n_2', 'n_3']

    no_nl_batch = tmp_path / 'no_nl_batch.jsonl'
    no_nl_batch.write_bytes(b'{"id":"nb_1"}\n{"id":"nb_2"}')
    storage_mod.append_jsonl_batch(no_nl_batch, [{'id': 'nb_3'}])
    assert [r['id'] for r in storage_mod.jsonl(no_nl_batch)] == ['nb_1', 'nb_2', 'nb_3']

    completed_bad_utf8 = tmp_path / 'completed_bad_utf8.jsonl'
    completed_bad_utf8.write_bytes(b'{"id":"ok"}\n\xff\xfe\n')
    storage_mod.append_jsonl(completed_bad_utf8, {'id': 'after'})
    with pytest.raises(UnicodeDecodeError):
        storage_mod.jsonl(completed_bad_utf8)
    storage_mod.append_jsonl_batch(completed_bad_utf8, [{'id': 'after_batch'}])
    with pytest.raises(UnicodeDecodeError):
        storage_mod.jsonl(completed_bad_utf8)

    only_torn = tmp_path / 'only_torn.jsonl'
    only_torn.write_bytes(b'{"id":"torn_only","text":"' + '—'.encode('utf-8')[:2])
    storage_mod.append_jsonl(only_torn, {'id': 'fresh_first'})
    assert [r['id'] for r in storage_mod.jsonl(only_torn)] == ['fresh_first']

    # 7. _render_extent closes its open_sqlite connection even when setup raises before _cite_passage.
    captured_conns: list[sqlite3.Connection] = []
    real_uc_open_sqlite = uc_mod.open_sqlite

    def spy_open_sqlite(database, **kwargs):
        conn = real_uc_open_sqlite(database, **kwargs)
        captured_conns.append(conn)
        return conn

    real_locator = citations_mod._locator
    monkeypatch.setattr(uc_mod, 'open_sqlite', spy_open_sqlite)
    monkeypatch.setattr(citations_mod, '_locator', lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError('Locator boom')))
    with pytest.raises(RuntimeError, match='Locator boom'):
        lib.cite_unit(unit_a)
    assert len(captured_conns) == 1
    with pytest.raises(sqlite3.ProgrammingError):
        captured_conns[0].execute('SELECT 1')
    monkeypatch.setattr(uc_mod, 'open_sqlite', real_uc_open_sqlite)
    monkeypatch.setattr(citations_mod, '_locator', real_locator)

    # 8. Pending review_apply and deterministic-request_id usage flush refuses rows whose decision did not authorize proj.
    ctx_r8 = lib.review_context(work_a)
    draft_r8 = lib.review_draft(work_a)
    saved_r8 = lib.save_review_draft(
        work_a,
        {'bibliography.short_title': {'value': 'Unlinked Short', 'evidence': 'Short title.', 'verified': True}},
        revision=ctx_r8['revision'],
        expected_version=draft_r8['version'],
    )
    real_batch = review_mod.append_jsonl_batch
    monkeypatch.setattr(
        review_mod,
        'append_jsonl_batch',
        lambda *_a, **_kw: (_ for _ in ()).throw(OSError('Pre-write curation failure')),
    )
    count_before_r8 = lib.project_work_record(proj['id'])['verification']['entry_count']
    with pytest.raises(OSError, match='Pre-write curation failure'):
        lib.apply_review(
            work_a,
            ['bibliography.short_title'],
            revision=saved_r8['revision'],
            expected_version=saved_r8['version'],
            request_id='req_unauth_rev_flush_1',
            project_id=proj['id'],
        )
    monkeypatch.setattr(review_mod, 'append_jsonl_batch', real_batch)
    assert work_records.pending_activities_path(lib, proj['id']).exists()

    # Same request_id now saves WITHOUT a Project (work_record_decision.authorized == False).
    unlinked_rev = lib.apply_review(
        work_a,
        ['bibliography.short_title'],
        revision=saved_r8['revision'],
        expected_version=saved_r8['version'],
        request_id='req_unauth_rev_flush_1',
    )
    assert unlinked_rev['saved'] is True
    assert 'work_record_entry' not in unlinked_rev
    rec_unauth_rev = lib.recover_work_record(proj['id'])
    assert rec_unauth_rev['recovered_entries'] == []
    assert not work_records.pending_activities_path(lib, proj['id']).exists()
    assert lib.project_work_record(proj['id'])['verification']['entry_count'] == count_before_r8

    # Same guard for deterministic-request_id usage: pre-write failure with proj -> unlinked commit -> flush does NOT append.
    real_svc_append = service_mod.append_jsonl
    monkeypatch.setattr(
        service_mod,
        'append_jsonl',
        lambda *_a, **_kw: (_ for _ in ()).throw(OSError('Pre-write usage failure')),
    )
    with pytest.raises(OSError, match='Pre-write usage failure'):
        lib.record_usage({
            'kind': 'inspected',
            'work_id': work_a,
            'evidence': 'Usage pre-write crash.',
            'project_id': proj['id'],
            'request_id': 'req_unauth_usage_flush_1',
        })
    monkeypatch.setattr(service_mod, 'append_jsonl', real_svc_append)
    assert work_records.pending_activities_path(lib, proj['id']).exists()

    lib.record_usage({
        'kind': 'inspected',
        'work_id': work_a,
        'evidence': 'Usage pre-write crash.',
        'request_id': 'req_unauth_usage_flush_1',
    })
    rec_unauth_use = lib.recover_work_record(proj['id'])
    assert rec_unauth_use['recovered_entries'] == []
    assert not work_records.pending_activities_path(lib, proj['id']).exists()
    assert lib.project_work_record(proj['id'])['verification']['entry_count'] == count_before_r8

    # Legacy review_apply curation rows without a work_record_decision still recover via staged marker.
    legacy_req_id = 'req_legacy_rev_recover_1'
    legacy_entry_id = storage_mod.stable('wre_rev', proj['id'], work_a, legacy_req_id)
    with storage_mod.writer(lib.state):
        storage_mod.append_jsonl(
            lib.state / 'curation.jsonl',
            {
                'id': storage_mod.uid('edit'),
                'target_id': work_a,
                'field': 'bibliography',
                'value': {'volume': '1'},
                'origin': 'user',
                'status': 'confirmed',
                'evidence': 'Legacy review row.',
                'review_request_id': legacy_req_id,
                'review_field': 'bibliography.volume',
                'created_at': storage_mod.now(),
            },
        )
        legacy_prepared = work_records.prepare_review_apply_activity(
            lib,
            proj['id'],
            work_a,
            [{'field': 'bibliography', 'review_field': 'bibliography.volume', 'status': 'confirmed', 'evidence': 'Legacy review row.'}],
        )
        assert legacy_prepared is not None
        work_records.stage_pending_activity_locked(
            lib,
            kind='review_apply',
            project_id=proj['id'],
            entry_id=legacy_entry_id,
            primary_key={'target_id': work_a, 'request_id': legacy_req_id},
            prepared=legacy_prepared,
        )
    rec_legacy = lib.recover_work_record(proj['id'])
    assert len(rec_legacy['recovered_entries']) == 1
    assert rec_legacy['recovered_entries'][0]['entry_id'] == legacy_entry_id

    # 9. Unhashable locator types do not crash usage saves and raise ValueError on quotation verification.
    for bad_type in (['page'], {'nested': 'dict'}):
        bad_loc_usage = lib.record_usage({
            'kind': 'inspected',
            'work_id': work_a,
            'locator': {'type': bad_type, 'value': '12'},
            'evidence': 'Direct usage with malformed locator type.',
            'project_id': proj['id'],
        })
        assert 'work_record_entry' in bad_loc_usage
        assert 'locator' not in bad_loc_usage['work_record_entry']['details']

    with pytest.raises(ValueError, match='locator type'):
        lib.record_quotation_verification(
            proj['id'],
            unit_id=unit_a,
            locator={'type': ['page'], 'value': '12', 'verified': True, 'evidence': 'Checked.'},
        )
    assert lib.verify_work_record(proj['id'])['valid'] is True


def test_append_jsonl_syncs_parent_dir_for_zero_length_leftover_and_preview_verification_idempotency(tmp_path, monkeypatch):
    """Prove zero-length JSONL leftovers sync their parent directory and verified previews/verifications are idempotent by request_id."""
    import errno
    from book_library import storage as storage_mod

    # 1. append_jsonl syncs path.parent BEFORE writing the first row to a 0-byte leftover file.
    real_fsync_dir = storage_mod.fsync_dir
    synced_dirs: list[Path] = []
    injected_zero_fault = {'fail_next': False, 'fired': False}

    def spy_fsync_dir(path):
        synced_dirs.append(Path(path))
        if injected_zero_fault['fail_next']:
            injected_zero_fault['fail_next'] = False
            injected_zero_fault['fired'] = True
            raise OSError(errno.EIO, 'Simulated empty-log directory sync failure')
        return real_fsync_dir(path)

    monkeypatch.setattr(storage_mod, 'fsync_dir', spy_fsync_dir)

    zero_single = tmp_path / 'zero_leftover' / 'usage.jsonl'
    zero_single.parent.mkdir(parents=True, exist_ok=True)
    zero_single.write_bytes(b'')
    synced_dirs.clear()
    injected_zero_fault['fail_next'] = True
    with pytest.raises(OSError, match='Simulated empty-log directory sync failure'):
        storage_mod.append_jsonl(zero_single, {'id': 'first_after_zero'})
    assert injected_zero_fault['fired'] is True
    assert zero_single.parent in synced_dirs
    assert zero_single.stat().st_size == 0
    assert storage_mod.jsonl(zero_single) == []

    # After directory sync heals, retrying appends exactly one row cleanly.
    synced_dirs.clear()
    storage_mod.append_jsonl(zero_single, {'id': 'first_after_zero'})
    assert zero_single.parent in synced_dirs
    assert storage_mod.jsonl(zero_single) == [{'id': 'first_after_zero'}]

    # Subsequent append to an already non-empty newline-terminated file does not redundantly fsync_dir.
    synced_dirs.clear()
    storage_mod.append_jsonl(zero_single, {'id': 'second_row'})
    assert zero_single.parent not in synced_dirs
    assert [r['id'] for r in storage_mod.jsonl(zero_single)] == ['first_after_zero', 'second_row']

    # append_jsonl_batch writes and syncs a temporary file, replaces the destination, then syncs path.parent.
    zero_batch = tmp_path / 'zero_leftover_batch' / 'curation.jsonl'
    zero_batch.parent.mkdir(parents=True, exist_ok=True)
    zero_batch.write_bytes(b'')
    synced_dirs.clear()
    storage_mod.append_jsonl_batch(zero_batch, [{'id': 'batch_after_zero'}])
    assert zero_batch.parent in synced_dirs
    assert storage_mod.jsonl(zero_batch) == [{'id': 'batch_after_zero'}]
    monkeypatch.setattr(storage_mod, 'fsync_dir', real_fsync_dir)

    # 2. Idempotent quotation verification with semantic conflict detection across service and HTTP preview/API routes.
    env = _seed_library(tmp_path)
    lib = env['lib']
    unit_a = env['paged_unit_1']
    passage_a = env['paged_passage']
    course = lib.create_course(term='Spring 2027', title='Preview Idempotency')
    proj = lib.create_project(title='Idempotent Verification Project', course_id=course['id'])
    unit_blocks = lib.read_unit(unit_a)['blocks']
    body_block = next(b for b in unit_blocks if 'Copper birds' in b['text'])
    sel_a = lib.create_selection(unit_a, [{'block_id': body_block['id'], 'start': 0, 'end': 12}])

    # Invalid request_id rejected upfront.
    with pytest.raises(ValueError, match='Invalid request identifier'):
        lib.record_quotation_verification(proj['id'], unit_id=unit_a, request_id='bad id!')

    # Service-level idempotency and conflict guards.
    loc_42 = {'type': 'page', 'value': '42', 'verified': True, 'evidence': 'Checked printed page 42.'}
    count_0 = lib.project_work_record(proj['id'])['verification']['entry_count']
    first = lib.record_quotation_verification(
        proj['id'],
        passage_id=passage_a,
        locator=loc_42,
        evidence='Checked printed page 42.',
        note='First check.',
        request_id='req_qv_svc_1',
    )
    assert first['recorded'] is True
    assert lib.project_work_record(proj['id'])['verification']['entry_count'] == count_0 + 1

    # Exact retry returns the same entry without duplicating.
    replay = lib.record_quotation_verification(
        proj['id'],
        passage_id=passage_a,
        locator=loc_42,
        evidence='Checked printed page 42.',
        note='First check.',
        request_id='req_qv_svc_1',
    )
    assert replay['recorded'] is True
    assert replay['entry']['entry_id'] == first['entry']['entry_id']
    assert replay['entry']['seq'] == first['entry']['seq']
    assert lib.project_work_record(proj['id'])['verification']['entry_count'] == count_0 + 1

    # Reusing the same request_id for a different target, locator, evidence, or note raises ValueError.
    with pytest.raises(ValueError, match='different quotation verification'):
        lib.record_quotation_verification(
            proj['id'],
            passage_id=passage_a,
            locator={'type': 'page', 'value': '43', 'verified': True, 'evidence': 'Checked printed page 42.'},
            evidence='Checked printed page 42.',
            note='First check.',
            request_id='req_qv_svc_1',
        )
    with pytest.raises(ValueError, match='different quotation verification'):
        lib.record_quotation_verification(
            proj['id'],
            passage_id=passage_a,
            locator={'type': 'section', 'value': '42', 'verified': True, 'evidence': 'Checked printed page 42.'},
            evidence='Checked printed page 42.',
            note='First check.',
            request_id='req_qv_svc_1',
        )
    with pytest.raises(ValueError, match='different quotation verification'):
        lib.record_quotation_verification(
            proj['id'],
            passage_id=passage_a,
            locator=loc_42,
            evidence='Different evidence.',
            note='First check.',
            request_id='req_qv_svc_1',
        )
    with pytest.raises(ValueError, match='different quotation verification'):
        lib.record_quotation_verification(
            proj['id'],
            passage_id=passage_a,
            locator=loc_42,
            evidence='Checked printed page 42.',
            note='Different note.',
            request_id='req_qv_svc_1',
        )
    with pytest.raises(ValueError, match='different quotation verification'):
        lib.record_quotation_verification(
            proj['id'],
            unit_id=unit_a,
            locator=loc_42,
            evidence='Checked printed page 42.',
            note='First check.',
            request_id='req_qv_svc_1',
        )
    assert lib.project_work_record(proj['id'])['verification']['entry_count'] == count_0 + 1

    # A distinct intentional request_id records a separate entry.
    second = lib.record_quotation_verification(
        proj['id'],
        passage_id=passage_a,
        locator=loc_42,
        evidence='Checked printed page 42.',
        note='First check.',
        request_id='req_qv_svc_2',
    )
    assert second['entry']['entry_id'] != first['entry']['entry_id']
    assert second['entry']['seq'] == first['entry']['seq'] + 1
    assert lib.project_work_record(proj['id'])['verification']['entry_count'] == count_0 + 2

    # HTTP citation preview routes (passage, unit, selection) and direct verify-quotation API route.
    app = create_app(lib, enable_intake_worker=False)
    with TestClient(app, base_url='http://localhost') as client:
        headers = _csrf_headers(client)
        count_before_http = lib.project_work_record(proj['id'])['verification']['entry_count']

        passage_preview_fields = {
            'project_id': proj['id'],
            'locator_type': 'page',
            'locator_value': '42',
            'locator_verified': 'yes',
            'locator_evidence': 'Verified on p. 42.',
            'request_id': 'citeprev_passage_1',
        }
        r_p1 = client.post(f'/api/ui/cite/{passage_a}/preview', headers=headers, json={'fields': passage_preview_fields})
        assert r_p1.status_code == 200
        msg_p1 = r_p1.json()['data']['message']
        assert 'Recorded verification' in msg_p1
        assert lib.project_work_record(proj['id'])['verification']['entry_count'] == count_before_http + 1

        # Exact resubmit returns the same entry message and adds zero duplicate entries.
        r_p1_retry = client.post(f'/api/ui/cite/{passage_a}/preview', headers=headers, json={'fields': passage_preview_fields})
        assert r_p1_retry.status_code == 200
        assert r_p1_retry.json()['data']['message'] == msg_p1
        assert lib.project_work_record(proj['id'])['verification']['entry_count'] == count_before_http + 1

        # Reusing the same request_id with a changed locator or different target returns HTTP 400.
        r_p1_conflict = client.post(
            f'/api/ui/cite/{passage_a}/preview',
            headers=headers,
            json={'fields': {**passage_preview_fields, 'locator_value': '43'}},
        )
        assert r_p1_conflict.status_code == 400
        r_cross_target = client.post(
            f'/api/ui/cite/unit/{unit_a}/preview',
            headers=headers,
            json={'fields': passage_preview_fields},
        )
        assert r_cross_target.status_code == 400
        assert lib.project_work_record(proj['id'])['verification']['entry_count'] == count_before_http + 1

        # Unit preview idempotency, conflict 400, and distinct intentional verification.
        unit_preview_fields = {
            'project_id': proj['id'],
            'locator_type': 'page',
            'locator_value': '42',
            'locator_verified': 'yes',
            'locator_evidence': 'Unit page check.',
            'request_id': 'citeprev_unit_1',
        }
        r_u1 = client.post(f'/api/ui/cite/unit/{unit_a}/preview', headers=headers, json={'fields': unit_preview_fields})
        assert r_u1.status_code == 200
        msg_u1 = r_u1.json()['data']['message']
        assert lib.project_work_record(proj['id'])['verification']['entry_count'] == count_before_http + 2

        r_u1_retry = client.post(f'/api/ui/cite/unit/{unit_a}/preview', headers=headers, json={'fields': unit_preview_fields})
        assert r_u1_retry.status_code == 200
        assert r_u1_retry.json()['data']['message'] == msg_u1
        assert lib.project_work_record(proj['id'])['verification']['entry_count'] == count_before_http + 2

        r_u1_conflict = client.post(
            f'/api/ui/cite/unit/{unit_a}/preview',
            headers=headers,
            json={'fields': {**unit_preview_fields, 'locator_evidence': 'Changed evidence.'}},
        )
        assert r_u1_conflict.status_code == 400

        r_u2 = client.post(
            f'/api/ui/cite/unit/{unit_a}/preview',
            headers=headers,
            json={'fields': {**unit_preview_fields, 'request_id': 'citeprev_unit_2'}},
        )
        assert r_u2.status_code == 200
        assert r_u2.json()['data']['message'] != msg_u1
        assert lib.project_work_record(proj['id'])['verification']['entry_count'] == count_before_http + 3

        # Selection preview idempotency.
        sel_preview_fields = {
            'project_id': proj['id'],
            'locator_type': 'page',
            'locator_value': '42',
            'locator_verified': 'yes',
            'locator_evidence': 'Selection page check.',
            'request_id': 'citeprev_sel_1',
        }
        r_s1 = client.post(f'/api/ui/cite/selection/{sel_a["id"]}/preview', headers=headers, json={'fields': sel_preview_fields})
        assert r_s1.status_code == 200
        r_s1_retry = client.post(f'/api/ui/cite/selection/{sel_a["id"]}/preview', headers=headers, json={'fields': sel_preview_fields})
        assert r_s1_retry.status_code == 200
        assert r_s1_retry.json()['data']['message'] == r_s1.json()['data']['message']
        assert lib.project_work_record(proj['id'])['verification']['entry_count'] == count_before_http + 4

        # Direct JSON verify-quotation endpoint supports optional request_id idempotency & conflict 400.
        api_qv_fields = {
            'scope': 'selection',
            'target_id': sel_a['id'],
            'note': 'API verification note.',
            'request_id': 'req_api_qv_1',
        }
        r_api_1 = client.post(
            f"/api/projects/{proj['id']}/work-record/verify-quotation",
            headers=headers,
            json={'fields': api_qv_fields},
        )
        assert r_api_1.status_code == 200
        r_api_retry = client.post(
            f"/api/projects/{proj['id']}/work-record/verify-quotation",
            headers=headers,
            json={'fields': api_qv_fields},
        )
        assert r_api_retry.status_code == 200
        assert r_api_retry.json()['entry']['entry_id'] == r_api_1.json()['entry']['entry_id']
        assert lib.project_work_record(proj['id'])['verification']['entry_count'] == count_before_http + 5

        r_api_conflict = client.post(
            f"/api/projects/{proj['id']}/work-record/verify-quotation",
            headers=headers,
            json={'fields': {**api_qv_fields, 'note': 'Different note.'}},
        )
        assert r_api_conflict.status_code == 400
        assert lib.project_work_record(proj['id'])['verification']['entry_count'] == count_before_http + 5

        # 3. Unclipped 500-char locator conflict detection & bibliography-change exact replay without override.
        long_prefix = 'Section ' + ('A' * 491)
        loc_500_a = {'type': 'section', 'value': long_prefix + '1', 'verified': True, 'evidence': 'Checked long section 1.'}
        loc_500_b = {'type': 'section', 'value': long_prefix + '2', 'verified': True, 'evidence': 'Checked long section 1.'}
        assert len(loc_500_a['value']) == 500 and len(loc_500_b['value']) == 500
        long_first = lib.record_quotation_verification(
            proj['id'],
            passage_id=passage_a,
            locator=loc_500_a,
            evidence='Checked long section 1.',
            request_id='req_long_loc_500',
        )
        assert long_first['recorded'] is True
        long_replay = lib.record_quotation_verification(
            proj['id'],
            passage_id=passage_a,
            locator=loc_500_a,
            evidence='Checked long section 1.',
            request_id='req_long_loc_500',
        )
        assert long_replay['entry']['entry_id'] == long_first['entry']['entry_id']
        with pytest.raises(ValueError, match='different quotation verification'):
            lib.record_quotation_verification(
                proj['id'],
                passage_id=passage_a,
                locator=loc_500_b,
                evidence='Checked long section 1.',
                request_id='req_long_loc_500',
            )

        # Exports omit internal request_fingerprint metadata cleanly.
        html_exp = lib.export_work_record(proj['id'], fmt='html')['content']
        md_exp = lib.export_work_record(proj['id'], fmt='markdown')['content']
        assert 'request_fingerprint' not in html_exp and 'qvfp_' not in html_exp
        assert 'request_fingerprint' not in md_exp and 'qvfp_' not in md_exp

        # Omitted locator override: updating the passage section's bibliography locator changes
        # the live derived citation locator, yet exact retry with no override still returns the
        # original entry and saved locator while supplying an override conflicts.
        no_override_first = lib.record_quotation_verification(
            proj['id'],
            passage_id=passage_a,
            note='Checked source page markers.',
            request_id='req_no_override_1',
        )
        assert no_override_first['recorded'] is True
        saved_derived_locator = no_override_first['entry']['details']['locator']
        assert saved_derived_locator
        with lib._db() as db:
            passage_section_id = db.execute('SELECT section_id FROM passages WHERE id=?', (passage_a,)).fetchone()['section_id']
        lib.annotate(
            passage_section_id,
            {
                'field': 'bibliography',
                'value': {
                    'locator': {
                        'type': 'section',
                        'value': '7.2',
                        'verified': True,
                        'evidence': 'Updated section bibliography locator.',
                    },
                },
                'origin': 'user',
                'status': 'confirmed',
                'evidence': 'Updated section bibliography locator.',
            },
        )
        fresh_citation = lib.cite(passage_a)
        assert fresh_citation['locator']['display'] == 'sec. 7.2'
        assert fresh_citation['locator']['display'] != saved_derived_locator
        no_override_replay = lib.record_quotation_verification(
            proj['id'],
            passage_id=passage_a,
            note='Checked source page markers.',
            request_id='req_no_override_1',
        )
        assert no_override_replay['entry']['entry_id'] == no_override_first['entry']['entry_id']
        assert no_override_replay['entry']['details']['locator'] == saved_derived_locator
        with pytest.raises(ValueError, match='different quotation verification'):
            lib.record_quotation_verification(
                proj['id'],
                passage_id=passage_a,
                locator=loc_42,
                note='Checked source page markers.',
                request_id='req_no_override_1',
            )

        # 4. Paused-project retry returns the earlier saved verification separately from current paused state,
        #    while conflicting retries reject (400) and unmatched requests remain blocked.
        lib.set_project_work_record(proj['id'], enabled=False)
        count_when_paused = lib.project_work_record(proj['id'])['verification']['entry_count']
        paused_replay = lib.record_quotation_verification(
            proj['id'],
            passage_id=passage_a,
            locator=loc_42,
            evidence='Checked printed page 42.',
            note='First check.',
            request_id='req_qv_svc_1',
        )
        assert paused_replay['recorded'] is True
        assert paused_replay['work_record_enabled'] is False
        assert paused_replay['entry']['entry_id'] == first['entry']['entry_id']
        assert 'currently off' in paused_replay['message'].lower()
        assert lib.project_work_record(proj['id'])['verification']['entry_count'] == count_when_paused

        with pytest.raises(ValueError, match='different quotation verification'):
            lib.record_quotation_verification(
                proj['id'],
                passage_id=passage_a,
                locator={'type': 'page', 'value': '99', 'verified': True, 'evidence': 'p. 99'},
                evidence='p. 99',
                request_id='req_qv_svc_1',
            )
        paused_unmatched = lib.record_quotation_verification(
            proj['id'],
            passage_id=passage_a,
            locator=loc_42,
            evidence='Checked printed page 42.',
            request_id='req_qv_unmatched_while_paused',
        )
        assert paused_unmatched['recorded'] is False
        assert paused_unmatched['work_record_enabled'] is False
        assert paused_unmatched['entry'] is None
        assert lib.project_work_record(proj['id'])['verification']['entry_count'] == count_when_paused

        # If another operation re-enables the Project after record_project_activity returns None,
        # the response still reports recorded=False alongside current work_record_enabled=True.
        real_record_activity = work_records.record_project_activity
        raced_enable = {'fired': False}

        def record_then_enable(*args, **kwargs):
            out = real_record_activity(*args, **kwargs)
            if out is None and not raced_enable['fired']:
                raced_enable['fired'] = True
                lib.set_project_work_record(proj['id'], enabled=True)
            return out

        monkeypatch.setattr(work_records, 'record_project_activity', record_then_enable)
        raced_res = lib.record_quotation_verification(
            proj['id'],
            passage_id=passage_a,
            locator=loc_42,
            evidence='Checked printed page 42.',
            request_id='req_qv_raced_enable',
        )
        monkeypatch.setattr(work_records, 'record_project_activity', real_record_activity)
        assert raced_enable['fired'] is True
        assert raced_res['recorded'] is False
        assert raced_res['work_record_enabled'] is True
        assert raced_res['entry'] is None
        assert 'was off' in raced_res['message'].lower()
        assert 'nothing was recorded' in raced_res['message'].lower()

        # Re-enable (already enabled by raced_enable above) before testing removed-source recovery.
        assert lib.project(proj['id'])['work_record_enabled'] is True
        epub_path = env['root'] / 'Paged' / 'Treatise.epub'
        epub_path.unlink()

        # 5. Exact retry after source removal recovers saved entry BEFORE lib.read() on service, API, and preview routes.
        gone_svc = lib.record_quotation_verification(
            proj['id'],
            passage_id=passage_a,
            locator=loc_42,
            evidence='Checked printed page 42.',
            note='First check.',
            request_id='req_qv_svc_1',
        )
        assert gone_svc['recorded'] is True
        assert gone_svc['entry']['entry_id'] == first['entry']['entry_id']

        gone_api = client.post(
            f"/api/projects/{proj['id']}/work-record/verify-quotation",
            headers=headers,
            json={'fields': api_qv_fields},
        )
        assert gone_api.status_code == 200
        assert gone_api.json()['recorded'] is True
        assert gone_api.json()['entry']['entry_id'] == r_api_1.json()['entry']['entry_id']

        gone_passage_preview = client.post(
            f'/api/ui/cite/{passage_a}/preview',
            headers=headers,
            json={'fields': passage_preview_fields},
        )
        assert gone_passage_preview.status_code == 200
        assert gone_passage_preview.json()['data']['message'] == msg_p1
        assert gone_passage_preview.json()['data']['citation']['warnings']
        assert str(tmp_path) not in json.dumps(gone_passage_preview.json())

        gone_unit_preview = client.post(
            f'/api/ui/cite/unit/{unit_a}/preview',
            headers=headers,
            json={'fields': unit_preview_fields},
        )
        assert gone_unit_preview.status_code == 200
        assert gone_unit_preview.json()['data']['message'] == msg_u1
        assert gone_unit_preview.json()['data']['citation']['warnings']
        assert str(tmp_path) not in json.dumps(gone_unit_preview.json())

        # Conflicting retry and brand-new request_id after source removal still reject cleanly (HTTP 400).
        gone_conflict = client.post(
            f'/api/ui/cite/{passage_a}/preview',
            headers=headers,
            json={'fields': {**passage_preview_fields, 'locator_value': '44'}},
        )
        assert gone_conflict.status_code == 400
        gone_new = client.post(
            f"/api/projects/{proj['id']}/work-record/verify-quotation",
            headers=headers,
            json={'fields': {**api_qv_fields, 'request_id': 'req_api_qv_after_delete'}},
        )
        assert gone_new.status_code == 400

    assert lib.verify_work_record(proj['id'])['valid'] is True
