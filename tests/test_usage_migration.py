"""Synthetic end-to-end and adversarial tests for legacy research-use label migration."""
from __future__ import annotations

import errno
import hashlib
import json
import os
from pathlib import Path
import sys

import pytest

from book_library.cli import main, parser, run
from book_library.projects import STORE_FILENAME as PROJECTS_STORE_FILENAME
from book_library.service import Library
from book_library.storage import append_jsonl
from book_library.storage_maintenance import storage
from book_library.usage_import import import_usage
from book_library.usage_migration import (
    BACKUPS_DIRNAME,
    HISTORY_FILENAME,
    MIGRATIONS_DIRNAME,
    PENDING_ROLLBACK_FILENAME,
    USAGE_FILENAME,
)
from test_service import docx, seed


def _cmd(root: Path, *args: str):
    return run(parser().parse_args(['--root', str(root), *args]))


def _seed_events(lib: Library, events: list[dict]) -> None:
    for event in events:
        append_jsonl(lib.state / USAGE_FILENAME, event)


def _file_hash(path: Path) -> str | None:
    if not path.exists():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_read_only_status_and_dry_run_proposal_do_not_mutate_library_state(tmp_path):
    lib = Library(tmp_path / 'books')
    # Read-only status on an uninitialized library creates nothing on disk.
    empty_status = lib.usage_migration_status()
    assert empty_status['events']['total'] == 0
    assert empty_status['plans'] == []
    assert not lib.state.exists()

    # Seed synthetic legacy events covering bare names, colon slugs, dates, paths,
    # acronyms, destination-only, unlabeled, and unusual labels.
    _seed_events(lib, [
        {'id': 'u1', 'kind': 'used', 'project': 'harbor-journal', 'evidence': 'Note 1'},
        {'id': 'u2', 'kind': 'selected', 'project': 'harbor-journal:2026-03-14', 'evidence': 'Note 2'},
        {'id': 'u3', 'kind': 'offered', 'project': 'harbor-journal:2026-03-14-notes', 'evidence': 'Note 3'},
        {'id': 'u4', 'kind': 'recommended', 'project': 'harbor-journal-2026-03-14', 'evidence': 'Note 4'},
        {'id': 'u4b', 'kind': 'recommended', 'project': 'harbor-journal-notes-2026-03-14', 'evidence': 'Note 4b'},
        {'id': 'u4c', 'kind': 'recommended', 'project': '2026-03-14-harbor-journal-outline', 'evidence': 'Note 4c'},
        {'id': 'u5', 'kind': 'used', 'project': '/tmp/work/harbor-journal/2026-03-14-spring', 'evidence': 'Note 5'},
        {'id': 'u6', 'kind': 'offered', 'project': '/tmp/work/harbor-journal/lessons/2026-03-21-reading', 'evidence': 'Note 6'},
        {'id': 'u7', 'kind': 'used', 'project': '2026-03-28-harbor-journal', 'evidence': 'Note 7'},
        {'id': 'u8', 'kind': 'used', 'project': '/Users/sampleuser/dev/harbor-journal/2026-04-04-draft', 'evidence': 'Note 8'},
        {'id': 'u9', 'kind': 'inspected', 'project': 'ARC', 'evidence': 'Note 9'},
        {'id': 'u10', 'kind': 'used', 'project': 'arc:session-1', 'evidence': 'Note 10'},
        {'id': 'u11', 'kind': 'used', 'project': 'arc-year-2', 'evidence': 'Note 11'},
        {'id': 'u12', 'kind': 'inspected', 'project': 'art', 'evidence': 'Note 12'},
        {'id': 'u13', 'kind': 'inspected', 'project': 'article-review', 'evidence': 'Note 13'},
        {'id': 'u14', 'kind': 'used', 'project': 'seminar-fall', 'evidence': 'Note 14'},
        {'id': 'u15', 'kind': 'inspected', 'destination': 'harbor-journal:2026-03-21', 'evidence': 'Note 15'},
        {'id': 'u16', 'kind': 'inspected', 'evidence': 'Note 16 (unlabeled)'},
        {'id': 'u17', 'kind': 'inspected', 'project': '   ', 'evidence': 'Note 17 (blank label)'},
        {'id': 'u18', 'kind': 'inspected', 'project': '/Users/sampleuser/2026-04-11', 'evidence': 'Note 18'},
        {'id': 'u19', 'kind': 'inspected', 'project': '/tmp/work/lessons/2026-04-18-generic', 'evidence': 'Note 19'},
        {'id': 'u20', 'kind': 'inspected', 'project': '2026-04-25-guest-lecture', 'evidence': 'Note 20'},
        {'id': 'u21', 'kind': 'inspected', 'project': 'harbor-journal:2026-02-30', 'evidence': 'Note 21 (invalid date)'},
        {'id': 'u22', 'kind': 'inspected', 'project': '---', 'evidence': 'Note 22 (punctuation only)'},
        {'id': 'u23', 'kind': 'inspected', 'project': 'https://example.test/notes', 'evidence': 'Note 23 (url)'},
        {'id': 'u24', 'kind': 'inspected', 'project': 'line1\nline2', 'evidence': 'Note 24 (control char)'},
    ])

    usage_hash_before = _file_hash(lib.state / USAGE_FILENAME)
    assert not (lib.state / PROJECTS_STORE_FILENAME).exists()

    proposal = lib.propose_usage_migration()
    assert proposal['dry_run'] is True
    assert proposal['mutated_library_state'] is False
    # Neither usage.jsonl nor projects.json was created or touched.
    assert _file_hash(lib.state / USAGE_FILENAME) == usage_hash_before
    assert not (lib.state / PROJECTS_STORE_FILENAME).exists()

    plan_path = Path(proposal['plan_path'])
    md_path = Path(proposal['review_markdown_path'])
    assert plan_path.is_file() and plan_path.is_relative_to(lib.state / MIGRATIONS_DIRNAME)
    assert md_path.is_file() and md_path.is_relative_to(lib.state / MIGRATIONS_DIRNAME)
    md_text = md_path.read_text(encoding='utf-8')
    assert '# Research-use label migration review' in md_text
    assert 'Harbor Journal' in md_text

    plan = json.loads(plan_path.read_text(encoding='utf-8'))
    assert plan['status'] == 'proposed'
    assert plan['source_snapshot']['usage_events_total'] == 26
    assert plan['source_snapshot']['unmigrated_events'] == 26
    by_label = {m['legacy_label']: m for m in plan['mappings']}

    # All six 2026-03-14 Harbor Journal variants collapse into one standalone dated Project.
    for variant in (
        'harbor-journal:2026-03-14',
        'harbor-journal:2026-03-14-notes',
        'harbor-journal-2026-03-14',
        'harbor-journal-notes-2026-03-14',
        '2026-03-14-harbor-journal-outline',
        '/tmp/work/harbor-journal/2026-03-14-spring',
    ):
        entry = by_label[variant]
        assert entry['action'] == 'map'
        assert entry['target']['parent_type'] == 'standalone'
        assert 'series_id' not in entry['target']
        assert 'series_title' not in entry['target']
        assert entry['target']['project_title'] == 'Harbor Journal — 2026-03-14'
        assert entry['target']['project_date'] == '2026-03-14'

    # Path through transparent `lessons/` and destination-only label both match Harbor Journal 2026-03-21.
    for variant in ('/tmp/work/harbor-journal/lessons/2026-03-21-reading', 'harbor-journal:2026-03-21'):
        assert by_label[variant]['target']['parent_type'] == 'standalone'
        assert by_label[variant]['target']['project_title'] == 'Harbor Journal — 2026-03-21'
    assert by_label['harbor-journal:2026-03-21']['label_fields'] == ['destination']

    # Date-prefixed variant and `/Users/<username>/dev/harbor-journal/...` both map to standalone dated projects.
    assert by_label['2026-03-28-harbor-journal']['target']['parent_type'] == 'standalone'
    assert by_label['2026-03-28-harbor-journal']['target']['project_title'] == 'Harbor Journal — 2026-03-28'
    assert by_label['/Users/sampleuser/dev/harbor-journal/2026-04-04-draft']['target']['parent_type'] == 'standalone'
    assert by_label['/Users/sampleuser/dev/harbor-journal/2026-04-04-draft']['target']['project_title'] == 'Harbor Journal — 2026-04-04'

    # Bare recurring stem label becomes a general standalone project flagged for review.
    bare_hj = by_label['harbor-journal']
    assert bare_hj['target']['parent_type'] == 'standalone'
    assert bare_hj['target']['project_title'] == 'Harbor Journal (general)'
    assert bare_hj['confidence'] == 'needs_review'

    # Mixed-case acronym ARC formats `ARC`, `arc:session-1`, and `arc-year-2` consistently as standalone projects.
    assert by_label['ARC']['target']['parent_type'] == 'standalone'
    assert by_label['ARC']['target']['project_title'] == 'ARC (general)'
    assert by_label['arc:session-1']['target']['parent_type'] == 'standalone'
    assert by_label['arc:session-1']['target']['project_title'] == 'ARC — Session 1'
    assert by_label['arc-year-2']['target']['parent_type'] == 'standalone'
    assert by_label['arc-year-2']['target']['project_title'] == 'ARC — Year 2'

    # Delimiter boundary check: `art` does NOT swallow `article-review`.
    assert by_label['art']['target']['parent_type'] == 'standalone'
    assert by_label['art']['target']['project_title'] == 'Art'
    assert by_label['article-review']['target']['parent_type'] == 'standalone'
    assert by_label['article-review']['target']['project_title'] == 'Article Review'

    # Single bare label stays standalone.
    assert by_label['seminar-fall']['target']['parent_type'] == 'standalone'
    assert by_label['seminar-fall']['target']['project_title'] == 'Seminar Fall'

    # `/Users/sampleuser/2026-04-11` NEVER invents a project prefix named after the username.
    home_dated = by_label['/Users/sampleuser/2026-04-11']
    assert home_dated['target']['parent_type'] == 'standalone'
    assert home_dated['target']['project_title'] == '2026-04-11'
    assert home_dated['confidence'] == 'needs_review'

    # Generic transparent parent folder `lessons/` flags for review.
    generic_path = by_label['/tmp/work/lessons/2026-04-18-generic']
    assert generic_path['target']['parent_type'] == 'standalone'
    assert generic_path['target']['project_title'] == 'Lessons — 2026-04-18'
    assert generic_path['confidence'] == 'needs_review'

    # Isolated date-prefixed label becomes standalone dated project.
    guest = by_label['2026-04-25-guest-lecture']
    assert guest['target']['parent_type'] == 'standalone'
    assert guest['target']['project_title'] == '2026-04-25 — Guest Lecture'
    assert guest['target']['project_date'] == '2026-04-25'

    # Impossible calendar date `2026-02-30` is NOT parsed as project_date and is flagged for review.
    bad_date = by_label['harbor-journal:2026-02-30']
    assert bad_date['target']['project_date'] is None
    assert bad_date['confidence'] == 'needs_review'
    assert 'not a valid calendar date' in bad_date['review_note']

    # Unlabeled, punctuation-only, and URL labels are explicitly surfaced (never silently dropped).
    assert by_label['']['unlabeled'] is True
    assert by_label['']['event_count'] == 2
    assert by_label['']['action'] == 'unassigned'
    assert by_label['---']['action'] == 'unassigned'
    assert by_label['https://example.test/notes']['action'] == 'unassigned'

    # Control-char legacy label gets sanitized title and flagged for review.
    assert by_label['line1\nline2']['target']['project_title'] == 'Line1 Line2'
    assert by_label['line1\nline2']['confidence'] == 'needs_review'


def test_configurable_rules_and_existing_projects_reuse(tmp_path):
    lib = Library(tmp_path / 'books')
    existing_project = lib.create_project(title='Harbor Journal — 2026-03-14')
    archived_project = lib.create_project(title='Old Circle — Week 1')
    lib.archive_project(archived_project['id'])

    _seed_events(lib, [
        {'id': 'r1', 'kind': 'used', 'project': 'hj:2026-03-14', 'evidence': 'Alias to existing project'},
        {'id': 'r2', 'kind': 'used', 'project': 'hj:2026-03-21', 'evidence': 'Alias to new standalone project'},
        {'id': 'r3', 'kind': 'inspected', 'project': 'scratch-note', 'evidence': 'Rule unassigned'},
        {'id': 'r4', 'kind': 'inspected', 'project': 'solo-essay', 'evidence': 'Rule standalone'},
        {'id': 'r5', 'kind': 'inspected', 'project': 'old-circle:week-1', 'evidence': 'Collides with archived'},
        {'id': 'r6', 'kind': 'inspected', 'project': '/vault/custom-bucket/harbor-journal/2026-03-28', 'evidence': 'Custom ignored segment'},
    ])

    rules_file = tmp_path / 'rules.json'
    rules_file.write_text(json.dumps({
        'series_aliases': {'hj': 'Harbor Journal'},
        'unassigned_labels': ['scratch-note'],
        'standalone_labels': ['solo-essay'],
        'ignore_path_segments': ['vault', 'custom-bucket'],
    }), encoding='utf-8')

    proposal = lib.propose_usage_migration(rules_path=rules_file, out='custom-plan.json')
    plan = json.loads(Path(proposal['plan_path']).read_text(encoding='utf-8'))
    by_label = {m['legacy_label']: m for m in plan['mappings']}

    assert by_label['hj:2026-03-14']['target']['parent_type'] == 'standalone'
    assert by_label['hj:2026-03-14']['target']['project_id'] == existing_project['id']
    assert by_label['hj:2026-03-21']['target']['parent_type'] == 'standalone'
    assert by_label['hj:2026-03-21']['target']['project_id'] is None
    assert by_label['hj:2026-03-21']['target']['project_title'] == 'Harbor Journal — 2026-03-21'
    assert by_label['scratch-note']['action'] == 'unassigned'
    assert by_label['solo-essay']['target']['parent_type'] == 'standalone'
    assert by_label['old-circle:week-1']['target']['project_id'] is None
    assert 'archived Project' in by_label['old-circle:week-1']['review_note']
    assert by_label['/vault/custom-bucket/harbor-journal/2026-03-28']['target']['project_title'] == 'Harbor Journal — 2026-03-28'

    # Applying reuses existing project without duplicating it and writes zero Series records.
    applied = lib.apply_usage_migration(proposal['plan_relative_path'], confirm=True, confirmed_by='Reviewer')
    assert applied['applied'] is True
    assert existing_project['id'] in applied['receipt']['reused_project_ids']
    assert len([p for p in lib.list_projects() if p['title'] == 'Harbor Journal — 2026-03-14']) == 1
    persisted_store = json.loads((lib.state / PROJECTS_STORE_FILENAME).read_text(encoding='utf-8'))
    assert 'series' not in persisted_store


def test_confirmation_gate_hand_edits_coverage_fidelity_idempotency_and_rollback(tmp_path):
    lib = Library(tmp_path / 'books')
    course = lib.create_course(term='Spring 2027', title='Ethics Seminar')
    modern_project = lib.create_project(title='Already Linked Paper', course_id=course['id'])
    lib.record_usage({
        'id': 'use_modern_1',
        'kind': 'used',
        'project_id': modern_project['id'],
        'evidence': 'Modern event recorded before migration',
    })
    _seed_events(lib, [
        {'id': 'use_old_1', 'kind': 'used', 'project': 'harbor-journal:2026-03-14', 'evidence': 'E1'},
        {'id': 'use_old_2', 'kind': 'selected', 'project': '/tmp/work/harbor-journal/2026-03-14-notes', 'evidence': 'E2'},
        {'id': 'use_old_3', 'kind': 'inspected', 'project': 'ethics-prep', 'destination': 'alt-dest', 'evidence': 'E3'},
        {'id': 'use_old_4', 'kind': 'offered', 'project': 'scratch-pad', 'evidence': 'E4'},
        {'id': 'use_old_5', 'kind': 'inspected', 'evidence': 'E5 unlabeled'},
        # Legacy event without an `id` field must also migrate without being dropped.
        {'kind': 'inspected', 'destination': 'harbor-journal:2026-03-14', 'evidence': 'E6 no id'},
    ])

    usage_before_bytes = (lib.state / USAGE_FILENAME).read_bytes()
    projects_before_bytes = (lib.state / PROJECTS_STORE_FILENAME).read_bytes()

    proposal = lib.propose_usage_migration()
    plan_path = Path(proposal['plan_path'])

    # Confirmation gate: calling apply without confirm=True MUST fail and mutate nothing.
    with pytest.raises(ValueError, match='explicit confirmation'):
        lib.apply_usage_migration(plan_path, confirm=False)
    assert (lib.state / USAGE_FILENAME).read_bytes() == usage_before_bytes
    assert (lib.state / PROJECTS_STORE_FILENAME).read_bytes() == projects_before_bytes

    # Hand-edit the plan: customize project title, route `ethics-prep` into the existing Course, mark `scratch-pad` unassigned.
    plan_data = json.loads(plan_path.read_text(encoding='utf-8'))
    for entry in plan_data['mappings']:
        if entry['legacy_label'] in ('harbor-journal:2026-03-14', '/tmp/work/harbor-journal/2026-03-14-notes'):
            entry['target']['project_title'] = 'The Harbor Journal — 2026-03-14'
        elif entry['legacy_label'] == 'ethics-prep':
            entry['target'] = {
                'parent_type': 'course',
                'course_id': course['id'],
                'project_id': None,
                'project_title': 'Ethics Preparation',
                'project_date': None,
            }
        elif entry['legacy_label'] == 'scratch-pad':
            entry['action'] = 'unassigned'
            entry['target'] = None
            entry['reason'] = 'Temporary scratch query.'
    plan_data['status'] = 'confirmed'
    plan_path.write_text(json.dumps(plan_data, indent=2) + '\n', encoding='utf-8')

    # Recording a brand-new project-linked event while reviewing does NOT invalidate legacy snapshot.
    lib.record_usage({
        'id': 'use_modern_2',
        'kind': 'inspected',
        'project_id': modern_project['id'],
        'evidence': 'Added while reviewing plan',
    })
    usage_before_apply_bytes = (lib.state / USAGE_FILENAME).read_bytes()

    check = lib.validate_usage_migration(plan_path)
    assert check['valid'] is True
    assert check['mapped_events'] == 4
    assert check['unassigned_events'] == 2

    applied = lib.apply_usage_migration(
        plan_path,
        confirm=True,
        confirmed_by='Researcher',
        confirmation_note='Reviewed every label group.',
    )
    assert applied['applied'] is True
    assert applied['no_op'] is False
    receipt = applied['receipt']
    assert receipt['confirmed'] is True
    assert receipt['confirmed_by'] == 'Researcher'
    assert receipt['confirmation_note'] == 'Reviewed every label group.'
    assert receipt['counts']['migrated_to_project'] == 4
    assert receipt['counts']['marked_unassigned'] == 2
    assert receipt['counts']['already_assigned'] == 2
    assert receipt['counts']['total_events'] == 8

    # Verify durable confirmation receipt recorded in history.jsonl.
    history_lines = [
        json.loads(line)
        for line in (lib.state / MIGRATIONS_DIRNAME / HISTORY_FILENAME).read_text(encoding='utf-8').split('\n')
        if line.strip()
    ]
    assert len(history_lines) == 1
    assert history_lines[0]['receipt_id'] == receipt['receipt_id']

    # Full coverage & original label preservation on disk and via Library.usage().
    raw_events = [
        json.loads(line)
        for line in (lib.state / USAGE_FILENAME).read_text(encoding='utf-8').split('\n')
        if line.strip()
    ]
    assert len(raw_events) == 8
    store_projects = {p['id']: p for p in lib.list_projects(include_archived=True)}
    for ev in raw_events:
        if 'project_id' in ev:
            assert ev['project_id'] in store_projects
        else:
            assert ev['project_migration']['status'] == 'unassigned'

    by_id = {ev.get('id'): ev for ev in raw_events}
    # Original labels untouched on disk.
    assert by_id['use_old_1']['project'] == 'harbor-journal:2026-03-14'
    assert by_id['use_old_2']['project'] == '/tmp/work/harbor-journal/2026-03-14-notes'
    assert by_id['use_old_1']['project_id'] == by_id['use_old_2']['project_id']
    assert by_id['use_old_3']['project'] == 'ethics-prep'
    assert by_id['use_old_3']['destination'] == 'alt-dest'
    assert by_id['use_old_4']['project'] == 'scratch-pad'
    assert 'project_id' not in by_id['use_old_4']
    assert by_id['use_old_4']['project_migration']['reason'] == 'Temporary scratch query.'
    assert 'project_id' not in by_id['use_old_5']
    assert by_id['use_old_5']['project_migration']['status'] == 'unassigned'
    # Legacy event without `id` also mapped to the same Harbor Journal project.
    no_id_event = next(ev for ev in raw_events if 'id' not in ev)
    assert no_id_event['project_id'] == by_id['use_old_1']['project_id']
    assert no_id_event['destination'] == 'harbor-journal:2026-03-14'

    # Enriched reading + live rename propagation works through stable project_id.
    hj_project_id = by_id['use_old_1']['project_id']
    hj_events = lib.usage(limit=50, project_id=hj_project_id)
    assert len(hj_events) == 3
    assert all(e['project_summary']['parent_type'] is None for e in hj_events)
    assert all(e['project_summary']['title'] == 'The Harbor Journal — 2026-03-14' for e in hj_events)
    lib.rename_project(hj_project_id, 'Harbor Journal Session 1')
    assert all(
        e['project_summary']['title'] == 'Harbor Journal Session 1'
        for e in lib.usage(limit=50, project_id=hj_project_id)
    )

    # Restore exact post-apply title before testing clean idempotency & rollback (first rename back? No, let's test
    # idempotency first, and test rollback divergence guard!).
    # Idempotency: re-running apply with the exact same confirmed plan is a clean no-op!
    usage_after_apply = (lib.state / USAGE_FILENAME).read_bytes()
    projects_after_rename = (lib.state / PROJECTS_STORE_FILENAME).read_bytes()
    backups_before = sorted((lib.state / MIGRATIONS_DIRNAME / BACKUPS_DIRNAME).iterdir())

    replay = lib.apply_usage_migration(plan_path, confirm=True)
    assert replay['applied'] is False
    assert replay['already_applied'] is True
    assert replay['no_op'] is True
    assert (lib.state / USAGE_FILENAME).read_bytes() == usage_after_apply
    assert (lib.state / PROJECTS_STORE_FILENAME).read_bytes() == projects_after_rename
    assert sorted((lib.state / MIGRATIONS_DIRNAME / BACKUPS_DIRNAME).iterdir()) == backups_before
    assert len(lib.usage_migration_status()['history']) == 1

    # Rollback guard: because we renamed a project after migration, rollback without --force refuses.
    with pytest.raises(ValueError, match='Pass --force'):
        lib.rollback_usage_migration(applied['backup_id'], force=False)

    # Forced rollback restores exact pre-apply snapshots byte-for-byte.
    rolled = lib.rollback_usage_migration(applied['backup_id'], force=True)
    assert rolled['rolled_back'] is True
    assert rolled['forced'] is True
    assert (lib.state / USAGE_FILENAME).read_bytes() == usage_before_apply_bytes
    assert (lib.state / PROJECTS_STORE_FILENAME).read_bytes() == projects_before_bytes

    # Repeating rollback is an idempotent no-op.
    rolled_again = lib.rollback_usage_migration(applied['backup_id'])
    assert rolled_again['rolled_back'] is False
    assert rolled_again['already_rolled_back'] is True
    assert rolled_again['no_op'] is True

    # Re-applying the same confirmed plan AFTER rollback succeeds cleanly!
    reapplied = lib.apply_usage_migration(plan_path, confirm=True)
    assert reapplied['applied'] is True
    # Clean rollback without intervening changes needs no --force.
    clean_rollback = lib.rollback_usage_migration()
    assert clean_rollback['rolled_back'] is True
    assert clean_rollback['forced'] is False
    assert (lib.state / USAGE_FILENAME).read_bytes() == usage_before_apply_bytes
    assert (lib.state / PROJECTS_STORE_FILENAME).read_bytes() == projects_before_bytes


def test_rollback_removes_projects_json_when_absent_before_migration(tmp_path):
    lib = Library(tmp_path / 'books')
    _seed_events(lib, [{'id': 'solo1', 'kind': 'used', 'project': 'harbor-journal:2026-03-14', 'evidence': 'E1'}])
    assert not (lib.state / PROJECTS_STORE_FILENAME).exists()

    proposal = lib.propose_usage_migration()
    applied = lib.apply_usage_migration(proposal['plan_path'], confirm=True)
    assert applied['applied'] is True
    assert (lib.state / PROJECTS_STORE_FILENAME).is_file()

    rolled = lib.rollback_usage_migration()
    assert rolled['rolled_back'] is True
    assert not (lib.state / PROJECTS_STORE_FILENAME).exists()


def test_strict_validation_rejects_corrupt_plans_bad_dates_paths_and_symlinks(tmp_path):
    lib = Library(tmp_path / 'books')
    course = lib.create_course(term='Spring 2027', title='Ethics')
    archived_project = lib.create_project(title='Archived Work')
    lib.archive_project(archived_project['id'])
    _seed_events(lib, [
        {'id': 'v1', 'kind': 'used', 'project': 'harbor-journal:2026-03-14', 'evidence': 'E1'},
        {'id': 'v2', 'kind': 'used', 'project': 'seminar-fall', 'evidence': 'E2'},
    ])

    proposal = lib.propose_usage_migration()
    plan_path = Path(proposal['plan_path'])
    base_plan = json.loads(plan_path.read_text(encoding='utf-8'))

    def _write_mutated(mutator):
        data = json.loads(json.dumps(base_plan))
        mutator(data)
        bad_path = lib.state / MIGRATIONS_DIRNAME / 'bad-plan.json'
        bad_path.write_text(json.dumps(data, indent=2), encoding='utf-8')
        return bad_path

    # Corrupt JSON & non-UTF-8
    corrupt_path = lib.state / MIGRATIONS_DIRNAME / 'corrupt.json'
    corrupt_path.write_text('{not valid json', encoding='utf-8')
    with pytest.raises(ValueError, match='invalid JSON'):
        lib.validate_usage_migration(corrupt_path)

    bad_utf8 = lib.state / MIGRATIONS_DIRNAME / 'bad-utf8.json'
    bad_utf8.write_bytes(b'\xff\xfe\x00')
    with pytest.raises(ValueError, match='valid UTF-8'):
        lib.validate_usage_migration(bad_utf8)

    # Boolean disguised as schema_version int
    with pytest.raises(ValueError, match='schema_version'):
        lib.validate_usage_migration(_write_mutated(lambda d: d.__setitem__('schema_version', True)))

    # Unknown top-level key & unknown plan status
    with pytest.raises(ValueError, match='unrecognized field'):
        lib.validate_usage_migration(_write_mutated(lambda d: d.__setitem__('extra', 1)))
    with pytest.raises(ValueError, match='status'):
        lib.validate_usage_migration(_write_mutated(lambda d: d.__setitem__('status', 'auto-approved')))

    # Unknown mapping action & typo key
    with pytest.raises(ValueError, match='invalid action'):
        lib.validate_usage_migration(_write_mutated(lambda d: d['mappings'][0].__setitem__('action', 'delete')))
    with pytest.raises(ValueError, match='unrecognized field'):
        lib.validate_usage_migration(_write_mutated(lambda d: d['mappings'][0].__setitem__('typo_field', 'x')))

    # Non-null target on unassigned action
    def _unassigned_with_target(d):
        d['mappings'][0]['action'] = 'unassigned'
    with pytest.raises(ValueError, match='set target to null'):
        lib.validate_usage_migration(_write_mutated(_unassigned_with_target))

    # Invalid calendar dates (non-existent day, bad month, wrong format)
    for bad_date in ('2026-02-30', '2026-13-01', '2026-3-14', 'March 14, 2026'):
        with pytest.raises(ValueError, match='YYYY-MM-DD|valid calendar date'):
            lib.validate_usage_migration(
                _write_mutated(lambda d, bd=bad_date: d['mappings'][0]['target'].__setitem__('project_date', bd))
            )

    # Invalid names (blank, control-char-only, control char, overlong) and corrupt metadata types.
    with pytest.raises(ValueError, match='non-empty project_title'):
        lib.validate_usage_migration(_write_mutated(lambda d: d['mappings'][0]['target'].__setitem__('project_title', '   ')))
    with pytest.raises(ValueError, match='control characters'):
        lib.validate_usage_migration(_write_mutated(lambda d: d['mappings'][0]['target'].__setitem__('project_title', '\n\t')))
    with pytest.raises(ValueError, match='control characters'):
        lib.validate_usage_migration(_write_mutated(lambda d: d['mappings'][0]['target'].__setitem__('series_title', 'Bad\nName')))
    with pytest.raises(ValueError, match='at most 240'):
        lib.validate_usage_migration(_write_mutated(lambda d: d['mappings'][0]['target'].__setitem__('project_title', 'A' * 241)))
    with pytest.raises(ValueError, match='list of strings'):
        lib.validate_usage_migration(_write_mutated(lambda d: d['mappings'][0].__setitem__('sample_event_ids', 'not-a-list')))
    with pytest.raises(ValueError, match='non-negative integer'):
        lib.validate_usage_migration(_write_mutated(lambda d: d['summary'].__setitem__('mapped_labels', True)))
    with pytest.raises(ValueError, match='review_note.*must be text'):
        lib.validate_usage_migration(_write_mutated(lambda d: d['mappings'][0].__setitem__('review_note', 123)))

    # Directory obstructing the companion Markdown review path fails cleanly.
    blocking_md_dir = lib.state / MIGRATIONS_DIRNAME / 'blocked-review.md'
    blocking_md_dir.mkdir(parents=True, exist_ok=True)
    with pytest.raises(ValueError, match='ordinary regular file'):
        lib.propose_usage_migration(out='blocked-plan.json')
    blocking_md_dir.rmdir()

    # Conflicting course + legacy series dual parent (and standalone + course_id mismatch)
    def _dual_parent(d):
        d['mappings'][0]['target']['parent_type'] = 'series'
        d['mappings'][0]['target']['course_id'] = course['id']
    with pytest.raises(ValueError, match='both a course and a series'):
        lib.validate_usage_migration(_write_mutated(_dual_parent))

    def _standalone_with_course(d):
        d['mappings'][0]['target']['course_id'] = course['id']
    with pytest.raises(ValueError, match='standalone.*cannot set course_id'):
        lib.validate_usage_migration(_write_mutated(_standalone_with_course))

    # Archived target project & unknown target project
    def _archived_target(d):
        d['mappings'][0]['target'] = {'parent_type': 'standalone', 'project_id': archived_project['id']}
    with pytest.raises(ValueError, match='archived project'):
        lib.validate_usage_migration(_write_mutated(_archived_target))

    def _unknown_target(d):
        d['mappings'][0]['target'] = {'parent_type': 'standalone', 'project_id': 'project_missing'}
    with pytest.raises(ValueError, match='unknown project_id'):
        lib.validate_usage_migration(_write_mutated(_unknown_target))

    # Duplicate legacy_label entries
    with pytest.raises(ValueError, match='Duplicate mapping entry'):
        lib.validate_usage_migration(_write_mutated(lambda d: d['mappings'].append(dict(d['mappings'][0]))))

    # Missing coverage (drop one label from plan)
    with pytest.raises(ValueError, match='does not cover every legacy label'):
        lib.validate_usage_migration(_write_mutated(lambda d: d['mappings'].pop()))

    # Path traversal & escaping .library
    for bad_path in ('../projects.json', '../../etc/passwd', str(tmp_path / 'outside.json')):
        with pytest.raises(ValueError, match='traversal|inside'):
            lib.validate_usage_migration(bad_path)
    with pytest.raises(ValueError, match='traversal|inside'):
        lib.propose_usage_migration(out='../escape.json')
    with pytest.raises(ValueError, match='backup identifier'):
        lib.rollback_usage_migration('../escape')

    # Symlink rejection on plan file & rules file
    outside = tmp_path / 'outside.json'
    outside.write_text(json.dumps(base_plan), encoding='utf-8')
    link_plan = lib.state / MIGRATIONS_DIRNAME / 'linked-plan.json'
    link_plan.symlink_to(outside)
    with pytest.raises(ValueError, match='symbolic link'):
        lib.validate_usage_migration(link_plan)

    rules_target = tmp_path / 'rules-real.json'
    rules_target.write_text('{}', encoding='utf-8')
    rules_link = tmp_path / 'rules-link.json'
    rules_link.symlink_to(rules_target)
    with pytest.raises(ValueError, match='symbolic link'):
        lib.propose_usage_migration(rules_path=rules_link)

    # Stale plan detection when a new unmigrated legacy event is added after propose.
    _seed_events(lib, [{'id': 'v3', 'kind': 'used', 'project': 'harbor-journal:2026-03-14', 'evidence': 'Late arrival'}])
    with pytest.raises(ValueError, match='changed since this migration plan'):
        lib.apply_usage_migration(plan_path, confirm=True)


def test_symlinked_state_dir_tampered_backup_corrupt_usage_and_partial_write_recovery(tmp_path, monkeypatch):
    # 1. Symlinked .library directory rejected.
    outside = tmp_path / 'outside_state'
    outside.mkdir()
    root_link = tmp_path / 'linked_books'
    root_link.mkdir()
    (root_link / '.library').symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match='ordinary .library directory'):
        Library(root_link).propose_usage_migration()

    # 2. Corrupt JSON line in usage.jsonl fails explicitly instead of silently dropping records.
    lib = Library(tmp_path / 'books')
    lib.state.mkdir(parents=True)
    (lib.state / USAGE_FILENAME).write_text('{"id":"ok","project":"alpha"}\n{broken\n', encoding='utf-8')
    with pytest.raises(ValueError, match='line 2 contains invalid JSON'):
        lib.propose_usage_migration()

    # 3. Non-text legacy label in usage.jsonl fails explicitly.
    (lib.state / USAGE_FILENAME).write_text('{"id":"bad","project":["list"]}\n', encoding='utf-8')
    with pytest.raises(ValueError, match="field 'project' must be text"):
        lib.propose_usage_migration()

    # 4. Partial write failure restores projects.json automatically.
    (lib.state / USAGE_FILENAME).write_text('{"id":"g1","kind":"used","project":"harbor-journal:2026-03-14","evidence":"E1"}\n', encoding='utf-8')
    proposal = lib.propose_usage_migration()
    from book_library import usage_migration as um
    real_atomic_bytes = um._atomic_bytes

    def fail_on_usage(path: Path, data: bytes) -> None:
        if path == lib.state / USAGE_FILENAME:
            raise OSError('Simulated disk failure writing usage.jsonl')
        real_atomic_bytes(path, data)

    monkeypatch.setattr(um, '_atomic_bytes', fail_on_usage)
    with pytest.raises(OSError, match='Simulated disk failure'):
        lib.apply_usage_migration(proposal['plan_path'], confirm=True)
    monkeypatch.setattr(um, '_atomic_bytes', real_atomic_bytes)
    assert not (lib.state / PROJECTS_STORE_FILENAME).exists()
    # A failed_reverted backup refuses rollback without --force.
    failed_backups = sorted((lib.state / MIGRATIONS_DIRNAME / BACKUPS_DIRNAME).iterdir())
    assert len(failed_backups) == 1
    with pytest.raises(ValueError, match='Pass --force'):
        lib.rollback_usage_migration(failed_backups[0].name, force=False)

    # 5. Tampered backup file fails SHA-256 verification before touching live state.
    applied = lib.apply_usage_migration(proposal['plan_path'], confirm=True)
    backup_usage = lib.state / MIGRATIONS_DIRNAME / BACKUPS_DIRNAME / applied['backup_id'] / USAGE_FILENAME
    backup_usage.write_text('tampered\n', encoding='utf-8')
    with pytest.raises(ValueError, match='SHA-256 integrity'):
        lib.rollback_usage_migration(applied['backup_id'])


def test_re_migrating_unassigned_events_with_include_unassigned(tmp_path):
    lib = Library(tmp_path / 'books')
    _seed_events(lib, [
        {'id': 'u1', 'kind': 'inspected', 'evidence': 'Unlabeled first pass'},
    ])
    first_prop = lib.propose_usage_migration()
    lib.apply_usage_migration(first_prop['plan_path'], confirm=True)
    assert lib.usage_migration_status()['events']['explicitly_unassigned'] == 1
    assert lib.usage_migration_status()['events']['unmigrated'] == 0

    # Default second proposal skips already-unassigned events (0 targets).
    noop_prop = lib.propose_usage_migration()
    assert noop_prop['source_snapshot']['target_events'] == 0

    # With include_unassigned=True, user can assign previously unassigned events to a Project.
    revisit = lib.propose_usage_migration(include_unassigned=True)
    assert revisit['source_snapshot']['target_events'] == 1
    plan_path = Path(revisit['plan_path'])
    data = json.loads(plan_path.read_text(encoding='utf-8'))
    data['mappings'][0]['action'] = 'map'
    data['mappings'][0]['target'] = {
        'parent_type': 'standalone',
        'course_id': None,
        'series_id': None,
        'series_title': None,
        'project_id': None,
        'project_title': 'Recovered Notes',
        'project_date': None,
    }
    plan_path.write_text(json.dumps(data, indent=2), encoding='utf-8')
    applied = lib.apply_usage_migration(plan_path, confirm=True)
    assert applied['applied'] is True
    assert lib.usage_migration_status()['events']['assigned'] == 1
    assert lib.usage_migration_status()['events']['explicitly_unassigned'] == 0


def test_cli_end_to_end_durability_and_usage_import_compatibility(tmp_path, monkeypatch, capsys):
    root = tmp_path / 'books'
    source = docx(root / 'Synthetic' / 'Source.docx', [('Heading1', 'Chapter 1'), 'Copper birds by the river.'])
    lib = seed(root, [{'title': 'River Notes', 'author': 'J. Author', 'paths': [source]}])

    # Import synthetic structured lesson records (creates absolute path legacy labels).
    lessons = tmp_path / 'harbor-journal'
    lesson = lessons / '2026-03-14-opening'
    lesson.mkdir(parents=True)
    (lesson / 'art-manifest.json').write_text(json.dumps({
        'quotations': [{'id': 'q1', 'local_source_path': str(source), 'exact_text': 'Copper birds by the river.'}],
        'recommended_quotation_ids': ['q1'],
        'assets': [],
    }), encoding='utf-8')
    (lesson / 'status.json').write_text(json.dumps({'approved_quotation_ids': ['q1'], 'approved_art_ids': []}), encoding='utf-8')
    imported = import_usage(lib, lessons)
    assert imported['imported'] == 3

    # CLI propose -> validate -> apply without confirm (error) -> apply with confirm -> status -> rebuild/compact -> rollback.
    proposal = _cmd(root, 'usage', 'migrate-propose')
    assert proposal['dry_run'] is True
    assert proposal['source_snapshot']['target_events'] == 3

    validated = _cmd(root, 'usage', 'migrate-validate', '--plan', proposal['migration_id'])
    assert validated['valid'] is True

    with pytest.raises(ValueError, match='explicit confirmation'):
        _cmd(root, 'usage', 'migrate-apply', '--plan', proposal['migration_id'])

    # Misplaced options fail cleanly instead of being silently ignored.
    with pytest.raises(ValueError, match='Unsupported option'):
        _cmd(root, 'usage', 'migrate-propose', '--confirm')
    with pytest.raises(ValueError, match='Unsupported option'):
        _cmd(root, 'usage', 'list', '--confirm')

    applied = _cmd(
        root, 'usage', 'migrate-apply',
        '--plan', proposal['migration_id'],
        '--confirm',
        '--confirmed-by', 'CLI Tester',
        '--note', 'Verified synthetic lessons',
    )
    assert applied['applied'] is True

    # Re-importing the same lesson directory deduplicates against migrated events without losing project_id!
    reimported = import_usage(lib, lessons)
    assert reimported['imported'] == 0
    all_usage = lib.usage(limit=50)
    assert len(all_usage) == 3
    assert all(e.get('project_id') for e in all_usage)
    assert all(e['project_summary']['parent_type'] is None for e in all_usage)
    assert all(e['project_summary']['title'] == 'Harbor Journal — 2026-03-14' for e in all_usage)

    # Full rebuild and storage compaction preserve migrated records, confirmation receipts, and backups.
    lib.sync(rebuild=True, semantic=False)
    storage(lib, compact=True)
    status_after = _cmd(root, 'usage', 'migrate-status')
    assert status_after['events']['assigned'] == 3
    assert status_after['events']['unmigrated'] == 0
    assert len(status_after['history']) == 1
    assert len(status_after['backups']) == 1

    # CLI `main()` JSON output & exit code check for rollback.
    monkeypatch.setattr(sys, 'argv', ['library', '--root', str(root), 'usage', 'migrate-rollback', '--json'])
    assert main() == 0
    rolled = json.loads(capsys.readouterr().out)
    assert rolled['rolled_back'] is True
    assert lib.usage_migration_status()['events']['unmigrated'] == 3


def test_case_drifted_titles_and_punctuation_path_segments_propose_cleanly(tmp_path):
    lib = Library(tmp_path / 'books')
    _seed_events(lib, [
        {'id': 'c1', 'kind': 'used', 'project': 'seminar-fall', 'evidence': 'Case drift standalone 1'},
        {'id': 'c2', 'kind': 'used', 'project': 'SEMINAR-FALL', 'evidence': 'Case drift standalone 2'},
        {'id': 'c3', 'kind': 'used', 'project': 'notes-on-ethics', 'evidence': 'Minor word lower'},
        {'id': 'c4', 'kind': 'used', 'project': 'Notes On Ethics', 'evidence': 'Minor word upper'},
        {'id': 'c5', 'kind': 'used', 'project': 'arc:session-1', 'evidence': 'Series sub lower'},
        {'id': 'c6', 'kind': 'used', 'project': 'arc:SESSION-1', 'evidence': 'Series sub upper'},
        {'id': 'c7', 'kind': 'inspected', 'project': '/tmp/work/---', 'evidence': 'Punctuation path leaf'},
        {'id': 'c8', 'kind': 'inspected', 'project': '/tmp/work/harbor-journal/---/2026-03-14', 'evidence': 'Punctuation ancestor'},
    ])

    proposal = lib.propose_usage_migration()
    plan = json.loads(Path(proposal['plan_path']).read_text(encoding='utf-8'))
    by_label = {m['legacy_label']: m for m in plan['mappings']}

    # Each case-drifted pair collapses to a single deterministic title without failing self-validation.
    assert by_label['seminar-fall']['target']['project_title'] == 'Seminar Fall'
    assert by_label['SEMINAR-FALL']['target']['project_title'] == 'Seminar Fall'
    assert by_label['notes-on-ethics']['target']['project_title'] == 'Notes on Ethics'
    assert by_label['Notes On Ethics']['target']['project_title'] == 'Notes on Ethics'
    assert by_label['arc:session-1']['target']['project_title'] == 'Arc — Session 1'
    assert by_label['arc:SESSION-1']['target']['project_title'] == 'Arc — Session 1'

    # Punctuation-only path leaf degrades cleanly to unassigned; punctuation-only intermediate segment is skipped.
    assert by_label['/tmp/work/---']['action'] == 'unassigned'
    assert by_label['/tmp/work/---']['confidence'] == 'needs_review'
    assert by_label['/tmp/work/harbor-journal/---/2026-03-14']['target']['parent_type'] == 'standalone'
    assert by_label['/tmp/work/harbor-journal/---/2026-03-14']['target']['project_title'] == 'Harbor Journal — 2026-03-14'

    # Applying succeeds cleanly and merges each case-drifted pair onto the exact same Project ID.
    applied = lib.apply_usage_migration(proposal['plan_path'], confirm=True)
    assert applied['applied'] is True
    by_id = {e['id']: e for e in lib.usage(limit=50)}
    assert by_id['c1']['project_id'] == by_id['c2']['project_id']
    assert by_id['c3']['project_id'] == by_id['c4']['project_id']
    assert by_id['c5']['project_id'] == by_id['c6']['project_id']
    assert 'project_id' not in by_id['c7']
    assert by_id['c7']['project_migration']['status'] == 'unassigned'


def test_series_aliases_on_fresh_library_and_alias_prefix_clustering(tmp_path):
    # (a) Alias title beats ALL-CAPS surface forms on a fresh library and maps to standalone projects.
    lib_a = Library(tmp_path / 'books_a')
    _seed_events(lib_a, [
        {'id': 'a1', 'kind': 'used', 'project': 'hj:2026-03-14', 'evidence': 'Alias'},
        {'id': 'a2', 'kind': 'used', 'project': 'HARBOR-JOURNAL:2026-03-14', 'evidence': 'Upper 1'},
        {'id': 'a3', 'kind': 'used', 'project': 'HARBOR-JOURNAL:2026-03-21', 'evidence': 'Upper 2'},
        {'id': 'a4', 'kind': 'used', 'project': 'HARBOR-JOURNAL:2026-03-28', 'evidence': 'Upper 3'},
    ])
    prop_a = lib_a.propose_usage_migration(rules={'series_aliases': {'hj': 'Harbor-Journal'}})
    plan_a = json.loads(Path(prop_a['plan_path']).read_text(encoding='utf-8'))
    for entry in plan_a['mappings']:
        assert entry['target']['parent_type'] == 'standalone'
        assert entry['target']['project_title'].startswith('Harbor-Journal — ')

    # (b) Alias keys cluster bare, hyphen-prefixed, dated-suffix, and dated-prefix variants as standalone projects.
    lib_b = Library(tmp_path / 'books_b')
    _seed_events(lib_b, [
        {'id': 'b1', 'kind': 'used', 'project': 'hj:2026-03-14', 'evidence': 'Colon date'},
        {'id': 'b2', 'kind': 'used', 'project': 'hj-year-2', 'evidence': 'Hyphen bare'},
        {'id': 'b3', 'kind': 'used', 'project': 'hj-notes-2026-03-14', 'evidence': 'Dated suffix'},
        {'id': 'b4', 'kind': 'used', 'project': '2026-03-14-hj-outline', 'evidence': 'Dated prefix'},
    ])
    prop_b = lib_b.propose_usage_migration(rules={'series_aliases': {'hj': 'The Harbor Journal'}})
    plan_b = json.loads(Path(prop_b['plan_path']).read_text(encoding='utf-8'))
    by_label = {m['legacy_label']: m for m in plan_b['mappings']}
    for variant in ('hj:2026-03-14', 'hj-notes-2026-03-14', '2026-03-14-hj-outline'):
        assert by_label[variant]['target']['parent_type'] == 'standalone'
        assert by_label[variant]['target']['project_title'] == 'The Harbor Journal — 2026-03-14'
    assert by_label['hj-year-2']['target']['parent_type'] == 'standalone'
    assert by_label['hj-year-2']['target']['project_title'] == 'The Harbor Journal — Year 2'

    # Conflicting canonical titles in series_aliases are rejected explicitly.
    with pytest.raises(ValueError, match='Conflicting series_aliases'):
        lib_b.propose_usage_migration(
            rules={'series_aliases': {'hj': 'Harbor-Journal', 'harbor': 'Harbor Journal'}}
        )


def test_rollback_to_earlier_backup_invalidates_later_applies_and_external_restore(tmp_path):
    lib = Library(tmp_path / 'books')
    existing_project = lib.create_project(title='Shared Target')

    # Plan A: alpha -> existing_project
    _seed_events(lib, [{'id': 'e_alpha', 'kind': 'used', 'project': 'alpha', 'evidence': 'Alpha'}])
    prop_a = lib.propose_usage_migration(out='plan-a.json')
    plan_a_path = Path(prop_a['plan_path'])
    plan_a = json.loads(plan_a_path.read_text(encoding='utf-8'))
    plan_a['mappings'][0]['target'] = {
        'parent_type': 'standalone',
        'course_id': None,
        'series_id': None,
        'series_title': None,
        'project_id': existing_project['id'],
        'project_title': existing_project['title'],
        'project_date': None,
    }
    plan_a_path.write_text(json.dumps(plan_a, indent=2), encoding='utf-8')
    applied_a = lib.apply_usage_migration(plan_a_path, confirm=True)

    # Plan B: append beta -> existing_project
    _seed_events(lib, [{'id': 'e_beta', 'kind': 'used', 'project': 'beta', 'evidence': 'Beta'}])
    prop_b = lib.propose_usage_migration(out='plan-b.json')
    plan_b_path = Path(prop_b['plan_path'])
    plan_b = json.loads(plan_b_path.read_text(encoding='utf-8'))
    plan_b['mappings'][0]['target'] = {
        'parent_type': 'standalone',
        'course_id': None,
        'series_id': None,
        'series_title': None,
        'project_id': existing_project['id'],
        'project_title': existing_project['title'],
        'project_date': None,
    }
    plan_b_path.write_text(json.dumps(plan_b, indent=2), encoding='utf-8')
    applied_b = lib.apply_usage_migration(plan_b_path, confirm=True)
    assert applied_b['applied'] is True

    # Roll back to Plan A's backup (bak_1), undoing BOTH Plan A and Plan B.
    rolled = lib.rollback_usage_migration(applied_a['backup_id'], force=True)
    assert rolled['rolled_back'] is True

    # Plan B MUST NOT falsely report already_applied / no_op!
    with pytest.raises(ValueError, match='does not cover every legacy label|changed since this migration plan'):
        lib.validate_usage_migration(plan_b_path)
    with pytest.raises(ValueError, match='does not cover every legacy label|changed since this migration plan'):
        lib.apply_usage_migration(plan_b_path, confirm=True)

    # Plan A is now valid to re-apply (not already_applied) and succeeds cleanly.
    val_a = lib.validate_usage_migration(plan_a_path)
    assert val_a['valid'] is True and val_a['already_applied'] is False
    pre_a_usage = (lib.state / USAGE_FILENAME).read_bytes()
    reapplied_a = lib.apply_usage_migration(plan_a_path, confirm=True)
    assert reapplied_a['applied'] is True

    # External restore of usage.jsonl back to pre-A bytes must also prevent false already_applied.
    (lib.state / USAGE_FILENAME).write_bytes(pre_a_usage)
    val_after_external = lib.validate_usage_migration(plan_a_path)
    assert val_after_external['already_applied'] is False
    assert lib.apply_usage_migration(plan_a_path, confirm=True)['applied'] is True


def test_split_existing_series_casing_and_partial_write_revert_status(tmp_path, monkeypatch):
    lib = Library(tmp_path / 'books')
    lib.create_project(title='Harbor Journal')
    _seed_events(lib, [
        {'id': 's1', 'kind': 'used', 'project': 'label-one', 'evidence': 'E1'},
        {'id': 's2', 'kind': 'used', 'project': 'label-two', 'evidence': 'E2'},
    ])
    proposal = lib.propose_usage_migration()
    plan_path = Path(proposal['plan_path'])
    data = json.loads(plan_path.read_text(encoding='utf-8'))
    by_label = {m['legacy_label']: m for m in data['mappings']}
    # Conflicting project capitalization under the same legacy series parent fails validation.
    by_label['label-one']['target'] = {
        'parent_type': 'series',
        'course_id': None,
        'series_id': 'series_legacy_1',
        'series_title': 'Harbor Journal',
        'project_id': None,
        'project_title': 'Session 1',
        'project_date': None,
    }
    by_label['label-two']['target'] = {
        'parent_type': 'series',
        'course_id': None,
        'series_id': 'series_legacy_1',
        'series_title': 'Harbor Journal',
        'project_id': None,
        'project_title': 'SESSION 1',
        'project_date': None,
    }
    plan_path.write_text(json.dumps(data, indent=2), encoding='utf-8')

    with pytest.raises(ValueError, match='Conflicting capitalization for new project title'):
        lib.validate_usage_migration(plan_path)

    # Fix casing to test partial-write failure when projects_changed=False vs revert error.
    by_label['label-one']['action'] = 'unassigned'
    by_label['label-one']['target'] = None
    by_label['label-two']['action'] = 'unassigned'
    by_label['label-two']['target'] = None
    plan_path.write_text(json.dumps(data, indent=2), encoding='utf-8')

    from book_library import usage_migration as um
    real_atomic_bytes = um._atomic_bytes
    touched_projects = []

    def fail_usage_track_projects(path: Path, payload: bytes) -> None:
        if path == lib.state / PROJECTS_STORE_FILENAME:
            touched_projects.append(path)
        if path == lib.state / USAGE_FILENAME:
            raise OSError('Simulated usage write failure')
        real_atomic_bytes(path, payload)

    monkeypatch.setattr(um, '_atomic_bytes', fail_usage_track_projects)
    with pytest.raises(OSError, match='Simulated usage write failure'):
        lib.apply_usage_migration(plan_path, confirm=True)
    monkeypatch.setattr(um, '_atomic_bytes', real_atomic_bytes)
    assert touched_projects == []

    # When projects_changed=True and reverting projects.json also fails, status records failed_revert_error.
    by_label['label-one']['action'] = 'map'
    by_label['label-one']['target'] = {
        'parent_type': 'standalone',
        'course_id': None,
        'series_id': None,
        'series_title': None,
        'project_id': None,
        'project_title': 'Brand New Project',
        'project_date': None,
    }
    plan_path.write_text(json.dumps(data, indent=2), encoding='utf-8')
    before_backups = set(p.name for p in (lib.state / MIGRATIONS_DIRNAME / BACKUPS_DIRNAME).iterdir())

    project_writes = 0

    def fail_usage_and_revert(path: Path, payload: bytes) -> None:
        nonlocal project_writes
        if path == lib.state / PROJECTS_STORE_FILENAME:
            project_writes += 1
            if project_writes >= 2:
                raise OSError('Simulated revert failure on projects.json')
            real_atomic_bytes(path, payload)
            return
        if path == lib.state / USAGE_FILENAME:
            raise OSError('Simulated double failure')
        real_atomic_bytes(path, payload)

    monkeypatch.setattr(um, '_atomic_bytes', fail_usage_and_revert)
    with pytest.raises(OSError, match='Simulated double failure'):
        lib.apply_usage_migration(plan_path, confirm=True)
    monkeypatch.setattr(um, '_atomic_bytes', real_atomic_bytes)
    assert project_writes == 2

    new_backups = [p for p in (lib.state / MIGRATIONS_DIRNAME / BACKUPS_DIRNAME).iterdir() if p.name not in before_backups]
    assert len(new_backups) == 1
    manifest = json.loads((new_backups[0] / 'manifest.json').read_text(encoding='utf-8'))
    assert manifest['status'] == 'failed_revert_error'


def test_work_record_governance_flush_course_init_and_lock_ordering(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from book_library import usage_migration as um
    from book_library.work_record.store import WorkRecordStore

    lib = Library(tmp_path / 'books')
    course = lib.create_course(term='Spring 2027', title='Ethics Seminar')
    course_two = lib.create_course(term='Fall 2027', title='Church History')
    standalone = lib.create_project(title='Pending Toggle Project')

    # Stage an interrupted work_record_pending_event directly in projects.json (simulating crash mid-toggle).
    projects_path = lib.state / PROJECTS_STORE_FILENAME
    store_raw = json.loads(projects_path.read_text(encoding='utf-8'))
    store_raw['projects'][standalone['id']]['work_record_pending_event'] = {
        'entry_id': 'wre_pending_001',
        'entry_type': 'work_record_enabled',
        'producer': 'reading_room',
        'summary': 'Enabled Project work record.',
        'details': {'enabled': True, 'source': 'project'},
        'target_updates': {'work_record_enabled': True, 'updated_at': '2026-12-01T10:00:00+00:00'},
    }
    projects_path.write_text(json.dumps(store_raw, indent=2) + '\n', encoding='utf-8')

    _seed_events(lib, [
        {'id': 'wr1', 'kind': 'used', 'project': 'ethics-paper', 'evidence': 'Course project event'},
        {'id': 'wr2', 'kind': 'used', 'project': 'history-paper', 'evidence': 'Second course project event'},
    ])
    proposal = lib.propose_usage_migration()
    plan_path = Path(proposal['plan_path'])
    plan = json.loads(plan_path.read_text(encoding='utf-8'))
    for entry in plan['mappings']:
        if entry['legacy_label'] == 'ethics-paper':
            entry['target'] = {
                'parent_type': 'course',
                'course_id': course['id'],
                'project_id': None,
                'project_title': 'Ethics Essay',
                'project_date': None,
            }
        elif entry['legacy_label'] == 'history-paper':
            entry['target'] = {
                'parent_type': 'course',
                'course_id': course_two['id'],
                'project_id': None,
                'project_title': 'History Essay',
                'project_date': None,
            }
    plan_path.write_text(json.dumps(plan, indent=2) + '\n', encoding='utf-8')

    # Spy on actual writer lock entry (__enter__/__exit__) and WorkRecordStore.append lock ordering.
    lock_depth = 0
    append_lock_depths: list[tuple[str, int]] = []
    real_writer = um.writer
    real_append = WorkRecordStore.append

    @contextmanager
    def spy_writer(state):
        nonlocal lock_depth
        with real_writer(state):
            lock_depth += 1
            try:
                yield
            finally:
                lock_depth -= 1

    def spy_append(self, project_id, *args, **kwargs):
        append_lock_depths.append((project_id, lock_depth))
        return real_append(self, project_id, *args, **kwargs)

    monkeypatch.setattr(um, 'writer', spy_writer)
    monkeypatch.setattr(WorkRecordStore, 'append', spy_append)

    applied = lib.apply_usage_migration(plan_path, confirm=True)
    assert applied['applied'] is True

    # Every work-record flush and initialization ran strictly INSIDE writer(lib.state).
    assert len(append_lock_depths) == 3
    assert all(depth == 1 for _, depth in append_lock_depths)
    assert append_lock_depths[0] == (standalone['id'], 1)
    assert {pid for pid, _ in append_lock_depths[1:3]} == set(applied['receipt']['created_project_ids'])

    # Pending governance on existing project was flushed cleanly and cleared in live AND backed-up projects.json.
    refreshed_standalone = lib.project(standalone['id'])
    assert refreshed_standalone['work_record_enabled'] is True
    assert lib.verify_work_record(standalone['id'])['valid'] is True
    assert lib.verify_work_record(standalone['id'])['entry_count'] == 1
    backup_projects = json.loads(
        (lib.state / MIGRATIONS_DIRNAME / BACKUPS_DIRNAME / applied['backup_id'] / PROJECTS_STORE_FILENAME).read_text(encoding='utf-8')
    )
    assert backup_projects['projects'][standalone['id']]['work_record_pending_event'] is None
    assert backup_projects['projects'][standalone['id']]['work_record_enabled'] is True

    # Newly created Course project and enabled-Series project both initialized verified work records.
    created_projects = [lib.project(pid) for pid in applied['receipt']['created_project_ids']]
    assert len(created_projects) == 2
    for proj in created_projects:
        assert proj['work_record_enabled'] is True
        vr = lib.verify_work_record(proj['id'])
        assert vr['valid'] is True
        assert vr['entry_count'] == 1

    # Stage a post-migration pending governance event.
    live_raw = json.loads(projects_path.read_text(encoding='utf-8'))
    live_raw['projects'][standalone['id']]['work_record_pending_event'] = {
        'entry_id': 'wre_pending_002',
        'entry_type': 'work_record_disabled',
        'producer': 'reading_room',
        'summary': 'Paused Project work record. Existing entries remain intact.',
        'details': {'enabled': False, 'retained': True},
        'target_updates': {'work_record_enabled': False, 'updated_at': '2026-12-01T11:00:00+00:00'},
    }
    staged_projects_bytes = (json.dumps(live_raw, indent=2) + '\n').encode('utf-8')
    projects_path.write_bytes(staged_projects_bytes)

    # An incomplete backup (status != 'applied') must be refused with force=False BEFORE flushing pending events.
    incomplete_dir = lib.state / MIGRATIONS_DIRNAME / BACKUPS_DIRNAME / 'bak_incomplete'
    incomplete_dir.mkdir(parents=True)
    orig_manifest = json.loads(
        (lib.state / MIGRATIONS_DIRNAME / BACKUPS_DIRNAME / applied['backup_id'] / 'manifest.json').read_text(encoding='utf-8')
    )
    for fname in (USAGE_FILENAME, PROJECTS_STORE_FILENAME):
        src = lib.state / MIGRATIONS_DIRNAME / BACKUPS_DIRNAME / applied['backup_id'] / fname
        if src.exists():
            (incomplete_dir / fname).write_bytes(src.read_bytes())
    (incomplete_dir / 'manifest.json').write_text(
        json.dumps({**orig_manifest, 'backup_id': 'bak_incomplete', 'status': 'failed_reverted', 'post_apply_files': None}, indent=2) + '\n',
        encoding='utf-8',
    )
    with pytest.raises(ValueError, match='completed post-apply snapshot'):
        lib.rollback_usage_migration('bak_incomplete', force=False)
    assert len(append_lock_depths) == 3
    assert projects_path.read_bytes() == staged_projects_bytes
    assert lib.verify_work_record(standalone['id'])['entry_count'] == 1

    # Without --force on the valid applied backup, rollback flushes the pending event inside writer(lib.state)
    # and triggers divergence refusal (while preserving the flushed audit entry!).
    with pytest.raises(ValueError, match='Pass --force'):
        lib.rollback_usage_migration(applied['backup_id'], force=False)
    assert len(append_lock_depths) == 4
    assert append_lock_depths[3] == (standalone['id'], 1)
    assert lib.verify_work_record(standalone['id'])['entry_count'] == 2

    # With --force, rollback restores projects.json/usage.jsonl without deleting append-only work records.
    rolled = lib.rollback_usage_migration(applied['backup_id'], force=True)
    assert rolled['rolled_back'] is True
    assert len(append_lock_depths) == 4
    assert lib.verify_work_record(standalone['id'])['entry_count'] == 2


def test_no_clobber_outputs_backup_collision_writer_lock_symlink_null_and_surrogates(tmp_path, monkeypatch):
    from book_library import usage_migration as um

    lib = Library(tmp_path / 'books')
    _seed_events(lib, [{'id': 'nc1', 'kind': 'used', 'project': 'harbor-journal:2026-03-14', 'evidence': 'E1'}])

    # 1. No-clobber on --out plan and companion review Markdown.
    first = lib.propose_usage_migration(out='fixed-plan.json')
    first_bytes = Path(first['plan_path']).read_bytes()
    with pytest.raises(ValueError, match='already exists'):
        lib.propose_usage_migration(out='fixed-plan.json')
    assert Path(first['plan_path']).read_bytes() == first_bytes

    # Existing review Markdown blocks creating a new plan sharing that Markdown name.
    (lib.state / MIGRATIONS_DIRNAME / 'clash-review.md').write_text('existing review\n', encoding='utf-8')
    with pytest.raises(ValueError, match='already exists'):
        lib.propose_usage_migration(out='clash-plan.json')
    assert not (lib.state / MIGRATIONS_DIRNAME / 'clash-plan.json').exists()

    # 2. Backup directory collision never overwrites an existing backup snapshot.
    existing_bak = lib.state / MIGRATIONS_DIRNAME / BACKUPS_DIRNAME / 'bak_collision'
    existing_bak.mkdir(parents=True)
    (existing_bak / 'manifest.json').write_text('{"sentinel": true}\n', encoding='utf-8')
    real_uid = um.uid
    monkeypatch.setattr(um, 'uid', lambda prefix: 'bak_collision' if prefix == 'bak' else real_uid(prefix))
    with pytest.raises(FileExistsError):
        lib.apply_usage_migration(first['plan_path'], confirm=True)
    monkeypatch.setattr(um, 'uid', real_uid)
    assert json.loads((existing_bak / 'manifest.json').read_text(encoding='utf-8')) == {'sentinel': True}

    # Broken backup dirs (invalid schema or missing manifest.json) are surfaced honestly as valid=False in status.
    broken_bak = lib.state / MIGRATIONS_DIRNAME / BACKUPS_DIRNAME / 'bak_missing_manifest'
    broken_bak.mkdir(parents=True)
    status = lib.usage_migration_status()
    by_bak = {b['backup_id']: b for b in status['backups']}
    assert by_bak['bak_collision']['valid'] is False
    assert by_bak['bak_missing_manifest']['valid'] is False

    # 3. Symlinked writer.lock is rejected BEFORE opening the lock (target outside .library untouched).
    outside_lock = tmp_path / 'outside-lock.txt'
    lock_path = lib.state / 'writer.lock'
    if lock_path.exists():
        lock_path.unlink()
    lock_path.symlink_to(outside_lock)
    with pytest.raises(ValueError, match="writer.lock.*ordinary regular file"):
        lib.apply_usage_migration(first['plan_path'], confirm=True)
    with pytest.raises(ValueError, match="writer.lock.*ordinary regular file"):
        lib.rollback_usage_migration()
    assert not outside_lock.exists()
    (lib.state / 'writer.lock').unlink()

    # 4. JSON `null` sentinels fail closed for projects.json and rules.json.
    (lib.state / PROJECTS_STORE_FILENAME).write_text('null\n', encoding='utf-8')
    with pytest.raises(ValueError, match='JSON object'):
        lib.usage_migration_status()
    with pytest.raises(ValueError, match='JSON object'):
        lib.propose_usage_migration()
    with pytest.raises(ValueError, match='JSON object'):
        lib.apply_usage_migration(first['plan_path'], confirm=True)
    (lib.state / PROJECTS_STORE_FILENAME).unlink()

    null_rules = tmp_path / 'null-rules.json'
    null_rules.write_text('null\n', encoding='utf-8')
    with pytest.raises(ValueError, match='JSON object, not null'):
        lib.propose_usage_migration(rules_path=null_rules)

    # 5. Unpaired UTF-16 surrogates rejected in timestamps (CPython fromisoformat trap), plans, rules, and usage.jsonl.
    plan_data = json.loads(Path(first['plan_path']).read_text(encoding='utf-8'))
    bad_ts_plan = lib.state / MIGRATIONS_DIRNAME / 'surrogate-ts-plan.json'
    surrogate_ts = json.dumps({**plan_data, 'created_at': '2026-12-01X12:00:00+00:00'}).replace('X', '\\ud800')
    bad_ts_plan.write_text(surrogate_ts, encoding='utf-8')
    with pytest.raises(ValueError, match='surrogate'):
        lib.validate_usage_migration(bad_ts_plan)

    with pytest.raises(ValueError, match='surrogate'):
        lib.apply_usage_migration(first['plan_path'], confirm=True, confirmed_by='Bad\ud800User')

    bad_usage = Library(tmp_path / 'books_surrogate')
    bad_usage.state.mkdir(parents=True)
    (bad_usage.state / USAGE_FILENAME).write_text('{"id":"s1","project":"bad\\ud800label"}\n', encoding='utf-8')
    with pytest.raises(ValueError, match='surrogate'):
        bad_usage.propose_usage_migration()



def test_fsync_inodes_error_propagation_and_no_clobber_fallback_ordering(tmp_path, monkeypatch):
    from book_library import usage_migration as um

    # 1. Verify exact (st_dev, st_ino) fsync calls for _mkdir_durable, _atomic_bytes, and _atomic_bytes_no_clobber.
    synced_inodes: list[tuple[int, int]] = []
    real_fsync = os.fsync

    def spy_fsync(fd: int) -> None:
        st = os.fstat(fd)
        synced_inodes.append((st.st_dev, st.st_ino))
        real_fsync(fd)

    monkeypatch.setattr(um.os, 'fsync', spy_fsync)

    nested_dir = tmp_path / 'dur_root' / 'sub'
    um._mkdir_durable(nested_dir, exist_ok=False)
    root_st = os.stat(tmp_path)
    dur_root_st = os.stat(tmp_path / 'dur_root')
    assert (root_st.st_dev, root_st.st_ino) in synced_inodes
    assert (dur_root_st.st_dev, dur_root_st.st_ino) in synced_inodes

    synced_inodes.clear()
    atomic_target = nested_dir / 'data.bin'
    um._atomic_bytes(atomic_target, b'hello atomic\n')
    target_st = os.stat(atomic_target)
    dir_st = os.stat(nested_dir)
    assert synced_inodes == [(target_st.st_dev, target_st.st_ino), (dir_st.st_dev, dir_st.st_ino)]

    # 2. Verify os.link path unlinks temp file BEFORE _fsync_dir(path.parent) and fsyncs file + dir inodes.
    synced_inodes.clear()
    events_order: list[str] = []
    real_unlink = os.unlink
    real_fsync_dir = um._fsync_dir

    def spy_unlink(p):
        events_order.append('unlink')
        real_unlink(p)

    def spy_fsync_dir(p: Path) -> None:
        events_order.append('fsync_dir')
        real_fsync_dir(p)

    monkeypatch.setattr(um.os, 'unlink', spy_unlink)
    monkeypatch.setattr(um, '_fsync_dir', spy_fsync_dir)

    nc_target = nested_dir / 'created.bin'
    um._atomic_bytes_no_clobber(nc_target, b'no clobber\n', label='Test output')
    nc_st = os.stat(nc_target)
    assert synced_inodes == [(nc_st.st_dev, nc_st.st_ino), (dir_st.st_dev, dir_st.st_ino)]
    assert events_order == ['unlink', 'fsync_dir']
    assert sorted(p.name for p in nested_dir.iterdir()) == ['created.bin', 'data.bin']

    monkeypatch.setattr(um.os, 'unlink', real_unlink)
    monkeypatch.setattr(um, '_fsync_dir', real_fsync_dir)
    monkeypatch.setattr(um.os, 'fsync', real_fsync)

    # 3. Verify _fsync_dir propagates EINVAL, EBADF, EOPNOTSUPP, and EROFS without swallowing,
    # redacts host paths, and always closes dir_fd.
    for err_no in (errno.EINVAL, errno.EBADF, errno.EOPNOTSUPP, errno.EROFS):
        opened_fds: list[int] = []
        closed_fds: list[int] = []
        real_open = os.open
        real_close = os.close

        def spy_open(path, flags, *args, **kwargs):
            fd = real_open(path, flags, *args, **kwargs)
            opened_fds.append(fd)
            return fd

        def spy_close(fd: int) -> None:
            closed_fds.append(fd)
            real_close(fd)

        def fail_fsync(fd: int, _err=err_no) -> None:
            raise OSError(_err, os.strerror(_err))

        monkeypatch.setattr(um.os, 'open', spy_open)
        monkeypatch.setattr(um.os, 'close', spy_close)
        monkeypatch.setattr(um.os, 'fsync', fail_fsync)
        with pytest.raises(OSError) as exc_info:
            um._fsync_dir(nested_dir)
        assert exc_info.value.errno == err_no
        assert str(tmp_path) not in str(exc_info.value)
        assert opened_fds and closed_fds == opened_fds
        monkeypatch.setattr(um.os, 'open', real_open)
        monkeypatch.setattr(um.os, 'close', real_close)
        monkeypatch.setattr(um.os, 'fsync', real_fsync)

    # 4. Filesystem-independent fallback stub tests for _atomic_bytes_no_clobber when os.link -> EOPNOTSUPP.
    def fail_link(src, dst):
        raise OSError(errno.EOPNOTSUPP, 'Operation not supported')

    monkeypatch.setattr(um.os, 'link', fail_link)

    rename_calls: list[tuple[str, Path]] = []

    def stub_rename_ok(src: str, dst: Path) -> None:
        rename_calls.append((src, dst))
        os.replace(src, dst)

    monkeypatch.setattr(um, '_atomic_rename_no_clobber', stub_rename_ok)
    fallback_target = nested_dir / 'fallback-ok.bin'
    um._atomic_bytes_no_clobber(fallback_target, b'via rename\n', label='Fallback output')
    assert fallback_target.read_bytes() == b'via rename\n'
    assert len(rename_calls) == 1
    assert not any(p.name.startswith('.fallback-ok.bin.') for p in nested_dir.iterdir())

    # Fallback FileExistsError maps cleanly to ValueError and cleans up temp file.
    def stub_rename_exists(src: str, dst: Path) -> None:
        raise FileExistsError(errno.EEXIST, 'File exists', str(dst))

    monkeypatch.setattr(um, '_atomic_rename_no_clobber', stub_rename_exists)
    race_target = nested_dir / 'fallback-race.bin'
    with pytest.raises(ValueError, match='already exists'):
        um._atomic_bytes_no_clobber(race_target, b'race\n', label='Race output')
    assert not race_target.exists()
    assert not any(p.name.startswith('.fallback-race.bin.') for p in nested_dir.iterdir())

    # Unsupported filesystem errno on fallback raises clean ValueError with zero leftover temp files.
    for unsupported_err in (errno.EOPNOTSUPP, errno.ENOSYS, errno.EINVAL):
        def stub_rename_unsupported(src: str, dst: Path, _err=unsupported_err) -> None:
            raise OSError(_err, os.strerror(_err))

        monkeypatch.setattr(um, '_atomic_rename_no_clobber', stub_rename_unsupported)
        unsup_target = nested_dir / f'fallback-unsup-{unsupported_err}.bin'
        with pytest.raises(ValueError, match='Cannot atomically write'):
            um._atomic_bytes_no_clobber(unsup_target, b'nope\n', label='Unsupported output')
        assert not unsup_target.exists()
        assert not any(p.name.startswith(f'.{unsup_target.name}.') for p in nested_dir.iterdir())


def test_crash_recovery_for_interrupted_apply_and_rollback(tmp_path, monkeypatch):
    from book_library import usage_migration as um

    # --- Case 1: Hard crash during apply BETWEEN projects.json and usage.jsonl (no projects.json existed before). ---
    lib1 = Library(tmp_path / 'books_crash_mid_apply')
    _seed_events(lib1, [
        {'id': 'cm1', 'kind': 'used', 'project': 'harbor-journal:2026-03-14', 'evidence': 'E1'},
    ])
    p1 = lib1.propose_usage_migration()
    real_atomic_bytes = um._atomic_bytes

    def crash_before_usage(path: Path, data: bytes) -> None:
        if path == lib1.state / USAGE_FILENAME:
            raise BaseException('Simulated SIGKILL between projects.json and usage.jsonl')
        real_atomic_bytes(path, data)

    monkeypatch.setattr(um, '_atomic_bytes', crash_before_usage)
    with pytest.raises(BaseException, match='Simulated SIGKILL'):
        lib1.apply_usage_migration(p1['plan_path'], confirm=True)
    monkeypatch.setattr(um, '_atomic_bytes', real_atomic_bytes)

    # Verify crashed state: projects.json exists (orphaned), usage.jsonl untouched, manifest stuck in 'applying'.
    assert (lib1.state / PROJECTS_STORE_FILENAME).exists()
    bak_dirs = list((lib1.state / MIGRATIONS_DIRNAME / BACKUPS_DIRNAME).iterdir())
    assert len(bak_dirs) == 1
    crashed_bak_id = bak_dirs[0].name
    assert json.loads((bak_dirs[0] / 'manifest.json').read_text(encoding='utf-8'))['status'] == 'applying'
    assert not (lib1.state / MIGRATIONS_DIRNAME / HISTORY_FILENAME).exists()

    # Retry apply recovers cleanly: removes orphaned projects.json, marks crashed backup failed_reverted, then applies!
    recovered_apply = lib1.apply_usage_migration(p1['plan_path'], confirm=True)
    assert recovered_apply['applied'] is True
    assert recovered_apply['backup_id'] != crashed_bak_id
    assert json.loads((bak_dirs[0] / 'manifest.json').read_text(encoding='utf-8'))['status'] == 'failed_reverted'
    # Only the single real project exists (zero orphaned projects from the crashed attempt!).
    assert len(lib1.list_projects()) == 1
    assert lib1.usage_migration_status()['events']['unmigrated'] == 0

    # --- Case 1b: Hard crash between projects.json and usage.jsonl when projects.json ALREADY existed before. ---
    lib1b = Library(tmp_path / 'books_crash_mid_apply_existing_store')
    existing_p = lib1b.create_project(title='Preexisting Project')
    _seed_events(lib1b, [
        {'id': 'cm1b', 'kind': 'used', 'project': 'harbor-journal:2026-03-14', 'evidence': 'E1'},
    ])
    p1b = lib1b.propose_usage_migration()

    def crash_before_usage_1b(path: Path, data: bytes) -> None:
        if path == lib1b.state / USAGE_FILENAME:
            raise BaseException('Simulated SIGKILL between projects.json and usage.jsonl (existing store)')
        real_atomic_bytes(path, data)

    monkeypatch.setattr(um, '_atomic_bytes', crash_before_usage_1b)
    with pytest.raises(BaseException, match='Simulated SIGKILL'):
        lib1b.apply_usage_migration(p1b['plan_path'], confirm=True)
    monkeypatch.setattr(um, '_atomic_bytes', real_atomic_bytes)

    recovered_1b = lib1b.apply_usage_migration(p1b['plan_path'], confirm=True)
    assert recovered_1b['applied'] is True
    # Only the preexisting project + newly created Harbor Journal project exist (zero orphaned duplicates!).
    project_ids = {p['id'] for p in lib1b.list_projects()}
    assert existing_p['id'] in project_ids
    assert len(project_ids) == 2

    # --- Case 2: Crash AFTER both live files committed in apply, BEFORE history.jsonl / manifest='applied'. ---
    lib2 = Library(tmp_path / 'books_crash_after_apply')
    _seed_events(lib2, [
        {'id': 'ca1', 'kind': 'used', 'project': 'harbor-journal:2026-03-14', 'evidence': 'E1'},
    ])
    p2 = lib2.propose_usage_migration()
    real_append_history = um._append_history_atomic

    def fail_history_once(lib_arg, record, *, dedup=False):
        raise OSError('Simulated crash writing history.jsonl after live apply')

    monkeypatch.setattr(um, '_append_history_atomic', fail_history_once)
    with pytest.raises(OSError, match='Simulated crash writing history.jsonl'):
        lib2.apply_usage_migration(p2['plan_path'], confirm=True)
    monkeypatch.setattr(um, '_append_history_atomic', real_append_history)

    # Retry apply finalizes history.jsonl + manifest='applied' and returns clean already_applied no-op!
    retry_apply = lib2.apply_usage_migration(p2['plan_path'], confirm=True)
    assert retry_apply['already_applied'] is True
    assert retry_apply['no_op'] is True
    status2 = lib2.usage_migration_status()
    assert len(status2['history']) == 1
    assert status2['history'][0]['action'] == 'apply'
    assert status2['backups'][0]['status'] == 'applied'

    # Also test default rollback() immediately after a post-commit apply crash (no prior retry apply).
    lib2b = Library(tmp_path / 'books_crash_after_apply_then_rb')
    _seed_events(lib2b, [
        {'id': 'cab1', 'kind': 'used', 'project': 'harbor-journal:2026-03-14', 'evidence': 'E1'},
    ])
    orig_usage_2b = (lib2b.state / USAGE_FILENAME).read_bytes()
    p2b = lib2b.propose_usage_migration()
    monkeypatch.setattr(um, '_append_history_atomic', fail_history_once)
    with pytest.raises(OSError, match='Simulated crash writing history.jsonl'):
        lib2b.apply_usage_migration(p2b['plan_path'], confirm=True)
    monkeypatch.setattr(um, '_append_history_atomic', real_append_history)

    rb2b = lib2b.rollback_usage_migration()
    assert rb2b['rolled_back'] is True
    assert (lib2b.state / USAGE_FILENAME).read_bytes() == orig_usage_2b
    assert not (lib2b.state / PROJECTS_STORE_FILENAME).exists()

    # --- Case 3: Partial rollback failure on projects.json NEVER rewrites untouched usage.jsonl. ---
    lib3 = Library(tmp_path / 'books_partial_rb')
    lib3.create_project(title='Existing Harbor')
    _seed_events(lib3, [
        {'id': 'pr1', 'kind': 'used', 'project': 'harbor-journal:2026-03-14', 'evidence': 'E1'},
    ])
    p3 = lib3.propose_usage_migration()
    app3 = lib3.apply_usage_migration(p3['plan_path'], confirm=True)
    applied_usage_bytes = (lib3.state / USAGE_FILENAME).read_bytes()
    applied_projects_bytes = (lib3.state / PROJECTS_STORE_FILENAME).read_bytes()

    touched_usage = []

    def fail_projects_restore(path: Path, data: bytes) -> None:
        if path == lib3.state / USAGE_FILENAME:
            touched_usage.append(path)
        if path == lib3.state / PROJECTS_STORE_FILENAME:
            raise OSError('Simulated projects restore failure')
        real_atomic_bytes(path, data)

    monkeypatch.setattr(um, '_atomic_bytes', fail_projects_restore)
    with pytest.raises(OSError, match='Simulated projects restore failure'):
        lib3.rollback_usage_migration(app3['backup_id'])
    monkeypatch.setattr(um, '_atomic_bytes', real_atomic_bytes)

    assert touched_usage == []
    assert (lib3.state / USAGE_FILENAME).read_bytes() == applied_usage_bytes
    assert (lib3.state / PROJECTS_STORE_FILENAME).read_bytes() == applied_projects_bytes
    assert not (lib3.state / MIGRATIONS_DIRNAME / PENDING_ROLLBACK_FILENAME).exists()

    # --- Case 4: Crash AFTER both files restored in rollback, BEFORE history.jsonl append. ---
    monkeypatch.setattr(um, '_append_history_atomic', fail_history_once)
    with pytest.raises(OSError, match='Simulated crash writing history.jsonl'):
        lib3.rollback_usage_migration(app3['backup_id'])
    monkeypatch.setattr(um, '_append_history_atomic', real_append_history)
    assert (lib3.state / MIGRATIONS_DIRNAME / PENDING_ROLLBACK_FILENAME).exists()

    # Retry rollback(force=False) recovers .pending-rollback.json and returns clean already_rolled_back no-op!
    rb3_retry = lib3.rollback_usage_migration(app3['backup_id'], force=False)
    assert rb3_retry['already_rolled_back'] is True
    assert rb3_retry['no_op'] is True
    assert not (lib3.state / MIGRATIONS_DIRNAME / PENDING_ROLLBACK_FILENAME).exists()
    assert len(lib3.usage_migration_status()['history']) == 2

    # --- Case 5: Hard crash during rollback BETWEEN restoring projects.json and restoring usage.jsonl. ---
    app3_again = lib3.apply_usage_migration(p3['plan_path'], confirm=True)
    pre_usage_again = (lib3.state / MIGRATIONS_DIRNAME / BACKUPS_DIRNAME / app3_again['backup_id'] / USAGE_FILENAME).read_bytes()

    def crash_before_usage_restore(path: Path, data: bytes) -> None:
        if path == lib3.state / USAGE_FILENAME:
            raise BaseException('Simulated SIGKILL during rollback before usage.jsonl restore')
        real_atomic_bytes(path, data)

    monkeypatch.setattr(um, '_atomic_bytes', crash_before_usage_restore)
    with pytest.raises(BaseException, match='Simulated SIGKILL during rollback'):
        lib3.rollback_usage_migration(app3_again['backup_id'])
    monkeypatch.setattr(um, '_atomic_bytes', real_atomic_bytes)
    assert (lib3.state / MIGRATIONS_DIRNAME / PENDING_ROLLBACK_FILENAME).exists()

    # Next rollback finishes restoring usage.jsonl from SHA-256-verified backup and finalizes history!
    rb3_recovered = lib3.rollback_usage_migration(app3_again['backup_id'], force=False)
    assert rb3_recovered['already_rolled_back'] is True
    assert (lib3.state / USAGE_FILENAME).read_bytes() == pre_usage_again
    assert not (lib3.state / MIGRATIONS_DIRNAME / PENDING_ROLLBACK_FILENAME).exists()

    # --- Case 6: Crash between apply `_append_history_atomic` and manifest='applied', followed by normal usage event. ---
    lib6 = Library(tmp_path / 'books_crash_apply_post_history')
    _seed_events(lib6, [
        {'id': 'ph1', 'kind': 'used', 'project': 'harbor-journal:2026-03-14', 'evidence': 'E1'},
    ])
    p6 = lib6.propose_usage_migration(out='p6.json')
    real_atomic_json_fsync = um._atomic_json_fsync

    def crash_on_manifest_applied(path: Path, data) -> None:
        if path.name == 'manifest.json' and isinstance(data, dict) and data.get('status') == 'applied':
            raise OSError('Simulated crash after history commit before manifest applied update')
        real_atomic_json_fsync(path, data)

    monkeypatch.setattr(um, '_atomic_json_fsync', crash_on_manifest_applied)
    with pytest.raises(OSError, match='before manifest applied update'):
        lib6.apply_usage_migration(p6['plan_path'], confirm=True)
    monkeypatch.setattr(um, '_atomic_json_fsync', real_atomic_json_fsync)

    bak6_dirs = list((lib6.state / MIGRATIONS_DIRNAME / BACKUPS_DIRNAME).iterdir())
    assert len(bak6_dirs) == 1
    assert json.loads((bak6_dirs[0] / 'manifest.json').read_text(encoding='utf-8'))['status'] == 'applying'

    # Legitimately record a post-apply usage event so live usage.jsonl diverges from post_apply_files.
    lib6.record_usage({'kind': 'used', 'project': 'post-apply-note', 'evidence': 'E_post_apply'})

    # Next apply cleanly finalizes manifest='applied' via committed receipt_id without wedging!
    p6_replay = lib6.apply_usage_migration(p6['plan_path'], confirm=True)
    assert p6_replay['already_applied'] is True
    manifest6 = json.loads((bak6_dirs[0] / 'manifest.json').read_text(encoding='utf-8'))
    assert manifest6['status'] == 'applied'
    assert 'pending_receipt' not in manifest6
    assert any(ev.get('project') == 'post-apply-note' for ev in lib6.usage(limit=50))

    # --- Case 7: Crash between rollback `_append_history_atomic` and unlinking `.pending-rollback.json` + post-event. ---
    lib7 = Library(tmp_path / 'books_crash_rb_post_history')
    _seed_events(lib7, [
        {'id': 'prb1', 'kind': 'used', 'project': 'harbor-journal:2026-03-14', 'evidence': 'E1'},
    ])
    p7 = lib7.propose_usage_migration(out='p7.json')
    app7 = lib7.apply_usage_migration(p7['plan_path'], confirm=True)
    real_unlink_durable = um._unlink_if_exists_durable

    def crash_on_unlink_pending_rb(path: Path) -> None:
        if path.name == PENDING_ROLLBACK_FILENAME:
            raise OSError('Simulated crash after rollback history commit before unlinking pending marker')
        real_unlink_durable(path)

    monkeypatch.setattr(um, '_unlink_if_exists_durable', crash_on_unlink_pending_rb)
    with pytest.raises(OSError, match='before unlinking pending marker'):
        lib7.rollback_usage_migration(app7['backup_id'])
    monkeypatch.setattr(um, '_unlink_if_exists_durable', real_unlink_durable)
    assert (lib7.state / MIGRATIONS_DIRNAME / PENDING_ROLLBACK_FILENAME).exists()

    # Record a post-rollback usage event so live usage.jsonl diverges from expected_restored_files.
    lib7.record_usage({'kind': 'used', 'project': 'post-rb-note', 'evidence': 'E_post_rb'})

    # Next proposal + apply unlinks .pending-rollback.json cleanly via committed receipt_id & preserves post-rb event!
    p7_after = lib7.propose_usage_migration(out='p7-after.json')
    app7_after = lib7.apply_usage_migration(p7_after['plan_path'], confirm=True)
    assert app7_after['applied'] is True
    assert not (lib7.state / MIGRATIONS_DIRNAME / PENDING_ROLLBACK_FILENAME).exists()
    assert any(ev.get('project') == 'post-rb-note' for ev in lib7.usage(limit=50))

    # --- Case 8: Forced rollback of diverged 'applying' backup crashes before flipping manifest + post-event. ---
    lib8 = Library(tmp_path / 'books_crash_force_rb_applying')
    _seed_events(lib8, [
        {'id': 'frb1', 'kind': 'used', 'project': 'harbor-journal:2026-03-14', 'evidence': 'E1'},
    ])
    p8 = lib8.propose_usage_migration(out='p8.json')

    def crash_mid_apply_8(path: Path, data: bytes) -> None:
        if path == lib8.state / USAGE_FILENAME:
            raise BaseException('Simulated mid-apply crash')
        real_atomic_bytes(path, data)

    monkeypatch.setattr(um, '_atomic_bytes', crash_mid_apply_8)
    with pytest.raises(BaseException, match='Simulated mid-apply crash'):
        lib8.apply_usage_migration(p8['plan_path'], confirm=True)
    monkeypatch.setattr(um, '_atomic_bytes', real_atomic_bytes)

    bak8_dir = next((lib8.state / MIGRATIONS_DIRNAME / BACKUPS_DIRNAME).iterdir())
    # Externally append to usage.jsonl (out-of-band edit) so bak8 is a diverged 'applying' backup requiring --force rollback.
    _seed_events(lib8, [{'id': 'div_ext_8', 'kind': 'used', 'project': 'diverged-edit', 'evidence': 'E_div'}])

    def crash_on_manifest_failed_reverted(path: Path, data) -> None:
        if path.name == 'manifest.json' and isinstance(data, dict) and data.get('status') == 'failed_reverted':
            raise OSError('Simulated crash before flipping applying manifest to failed_reverted')
        real_atomic_json_fsync(path, data)

    monkeypatch.setattr(um, '_atomic_json_fsync', crash_on_manifest_failed_reverted)
    with pytest.raises(OSError, match='flipping applying manifest'):
        lib8.rollback_usage_migration(bak8_dir.name, force=True)
    monkeypatch.setattr(um, '_atomic_json_fsync', real_atomic_json_fsync)
    assert json.loads((bak8_dir / 'manifest.json').read_text(encoding='utf-8'))['status'] == 'applying'

    # Record a post-rollback event, then verify next apply flips bak8 via rolled_back_only_backups cleanly!
    lib8.record_usage({'kind': 'used', 'project': 'post-force-rb', 'evidence': 'E_post_frb'})
    p8_after = lib8.propose_usage_migration(out='p8-after.json')
    app8_after = lib8.apply_usage_migration(p8_after['plan_path'], confirm=True)
    assert app8_after['applied'] is True
    assert json.loads((bak8_dir / 'manifest.json').read_text(encoding='utf-8'))['status'] == 'failed_reverted'
    assert any(ev.get('project') == 'post-force-rb' for ev in lib8.usage(limit=50))

    # --- Case 9: Staged pending_receipt missing receipt_id fails closed with ValueError. ---
    pending_path = lib8.state / MIGRATIONS_DIRNAME / PENDING_ROLLBACK_FILENAME
    pending_path.write_text(
        json.dumps({
            'schema_version': 1,
            'backup_id': bak8_dir.name,
            'created_at': '2026-12-01T12:00:00+00:00',
            'expected_restored_files': {
                USAGE_FILENAME: {'existed': False, 'sha256': None, 'size': 0},
                PROJECTS_STORE_FILENAME: {'existed': False, 'sha256': None, 'size': 0},
            },
            'live_before_files': {
                USAGE_FILENAME: {'existed': False, 'sha256': None, 'size': 0},
                PROJECTS_STORE_FILENAME: {'existed': False, 'sha256': None, 'size': 0},
            },
            'pending_receipt': {
                'action': 'rollback',
                'backup_id': bak8_dir.name,
                'plan_sha256': 'a' * 64,
            },
        }) + '\n',
        encoding='utf-8',
    )
    with pytest.raises(ValueError, match='non-empty receipt_id'):
        lib8.rollback_usage_migration()


def test_multi_plan_default_rollback_stack_and_explicit_backup_after_newer_apply(tmp_path):
    lib = Library(tmp_path / 'books')
    _seed_events(lib, [
        {'id': 'mp1', 'kind': 'used', 'project': 'alpha-work', 'evidence': 'E1'},
    ])
    orig_usage = (lib.state / USAGE_FILENAME).read_bytes()
    plan_a = lib.propose_usage_migration(out='plan-a.json')
    app_a = lib.apply_usage_migration(plan_a['plan_path'], confirm=True)

    # Apply Plan B on top of Plan A.
    _seed_events(lib, [
        {'id': 'mp2', 'kind': 'used', 'project': 'beta-work', 'evidence': 'E2'},
    ])
    plan_b = lib.propose_usage_migration(out='plan-b.json')
    app_b = lib.apply_usage_migration(plan_b['plan_path'], confirm=True)

    # Force-rollback to bak_A, invalidating BOTH bak_A and bak_B.
    rb_a = lib.rollback_usage_migration(app_a['backup_id'], force=True)
    assert rb_a['rolled_back'] is True
    assert (lib.state / USAGE_FILENAME).read_bytes() == orig_usage

    # Default rollback() while still matching bak_A returns already_rolled_back for bak_A (never picks bak_B!).
    default_again = lib.rollback_usage_migration()
    assert default_again['already_rolled_back'] is True
    assert default_again['backup_id'] == app_a['backup_id']

    # After live files change, default rollback() (BOTH force=False and force=True) MUST refuse
    # and NEVER resurrect or roll forward into invalidated bak_B!
    _seed_events(lib, [
        {'id': 'mp3', 'kind': 'used', 'project': 'gamma-work', 'evidence': 'E3'},
    ])
    edited_usage = (lib.state / USAGE_FILENAME).read_bytes()
    with pytest.raises(ValueError, match='No active applied migration backup'):
        lib.rollback_usage_migration(force=False)
    with pytest.raises(ValueError, match='No active applied migration backup'):
        lib.rollback_usage_migration(force=True)
    assert (lib.state / USAGE_FILENAME).read_bytes() == edited_usage

    # Explicit backup_id idempotency must NOT trigger when a newer apply happened after its rollback.
    lib2 = Library(tmp_path / 'books_newer_apply')
    _seed_events(lib2, [
        {'id': 'na1', 'kind': 'used', 'project': 'alpha-work', 'evidence': 'E1'},
    ])
    pre_usage_2 = (lib2.state / USAGE_FILENAME).read_bytes()
    pa2 = lib2.propose_usage_migration(out='pa2.json')
    apply_1 = lib2.apply_usage_migration(pa2['plan_path'], confirm=True)
    rb_1 = lib2.rollback_usage_migration(apply_1['backup_id'])
    assert rb_1['rolled_back'] is True
    apply_2 = lib2.apply_usage_migration(pa2['plan_path'], confirm=True)
    assert apply_2['applied'] is True

    # Manually revert live files to match bak_1 without recording a rollback of apply_2.
    (lib2.state / USAGE_FILENAME).write_bytes(pre_usage_2)
    (lib2.state / PROJECTS_STORE_FILENAME).unlink()

    # Calling rollback(bak_1, force=False) MUST NOT treat bak_1 as already_rolled_back (apply_2 is newer!).
    with pytest.raises(ValueError, match='Library file\\(s\\) changed after migration'):
        lib2.rollback_usage_migration(apply_1['backup_id'], force=False)

    # Calling rollback(bak_1, force=True) records a new rollback receipt so apply_2 is pruned from active stack!
    rb_forced = lib2.rollback_usage_migration(apply_1['backup_id'], force=True)
    assert rb_forced['rolled_back'] is True
    assert rb_forced['already_rolled_back'] is False


def test_symlink_and_path_hardening_mkdir_casefold_and_uppercase_json(tmp_path):
    from book_library import usage_migration as um

    # 1. _mkdir_durable rejects symlinked path, symlinked ancestor, and non-directory path/ancestor.
    outside_dir = tmp_path / 'outside_dir'
    outside_dir.mkdir()
    sym_dir = tmp_path / 'sym_dir'
    sym_dir.symlink_to(outside_dir)
    with pytest.raises(ValueError, match='symbolic link'):
        um._mkdir_durable(sym_dir, exist_ok=True)
    with pytest.raises(ValueError, match='symbolic link'):
        um._mkdir_durable(sym_dir / 'nested', exist_ok=True)

    regular_file = tmp_path / 'not_a_dir'
    regular_file.write_text('hello', encoding='utf-8')
    with pytest.raises(ValueError, match='must be a directory'):
        um._mkdir_durable(regular_file, exist_ok=True)
    with pytest.raises(ValueError, match='must be a directory'):
        um._mkdir_durable(regular_file / 'nested', exist_ok=True)

    # 2. Case-insensitive BACKUPS blocklist, non-directory/symlinked --out parent, surrogates, and uppercase .JSON.
    lib = Library(tmp_path / 'books')
    _seed_events(lib, [
        {'id': 'sh1', 'kind': 'used', 'project': 'harbor-journal:2026-03-14', 'evidence': 'E1'},
    ])
    mig_dir = lib.state / MIGRATIONS_DIRNAME
    mig_dir.mkdir(parents=True, exist_ok=True)

    with pytest.raises(ValueError, match='backup snapshots'):
        lib.propose_usage_migration(out='usage-migrations/BACKUPS/evil.json')
    with pytest.raises(ValueError, match='internal state'):
        lib.propose_usage_migration(out='.pending-rollback.json')
    with pytest.raises(ValueError, match='surrogate'):
        lib.propose_usage_migration(out='bad-\ud800-plan.json')

    blocker = mig_dir / 'file_parent'
    blocker.write_text('plain file', encoding='utf-8')
    with pytest.raises(ValueError, match='must be a directory'):
        lib.propose_usage_migration(out='usage-migrations/file_parent/plan.json')

    sym_parent = mig_dir / 'sym_parent'
    sym_parent.symlink_to(outside_dir)
    with pytest.raises(ValueError, match='symbolic link'):
        lib.propose_usage_migration(out='usage-migrations/sym_parent/plan.json')
    sym_parent.unlink()
    blocker.unlink()

    # Uppercase .JSON extension works consistently across propose, status, validate, and apply.
    upper = lib.propose_usage_migration(out='CUSTOM-PLAN.JSON')
    assert Path(upper['plan_path']).name == 'CUSTOM-PLAN.JSON'
    assert Path(upper['review_markdown_path']).name == 'CUSTOM-review.md'
    assert 'usage-migrations/CUSTOM-PLAN.JSON' in lib.usage_migration_status()['plans']
    assert lib.validate_usage_migration('CUSTOM-PLAN.JSON')['valid'] is True
    applied = lib.apply_usage_migration('CUSTOM-PLAN.JSON', confirm=True)
    assert applied['applied'] is True

    # 3. Symlinked backups/, history.jsonl, usage.jsonl, and projects.json are all rejected fail-closed.
    outside_file = tmp_path / 'outside.txt'
    outside_file.write_text('{}\n', encoding='utf-8')

    # Symlinked backups/
    backups_dir = mig_dir / BACKUPS_DIRNAME
    backups_saved = mig_dir / 'backups_saved'
    backups_dir.rename(backups_saved)
    backups_dir.symlink_to(outside_dir)
    with pytest.raises(ValueError, match='backups directory'):
        lib.usage_migration_status()
    backups_dir.unlink()
    backups_saved.rename(backups_dir)

    # Symlinked history.jsonl
    history_path = mig_dir / HISTORY_FILENAME
    history_bytes = history_path.read_bytes()
    history_path.unlink()
    history_path.symlink_to(outside_file)
    with pytest.raises(ValueError, match='history log'):
        lib.usage_migration_status()
    with pytest.raises(ValueError, match='history log'):
        lib.rollback_usage_migration()
    history_path.unlink()
    history_path.write_bytes(history_bytes)

    # Symlinked usage.jsonl
    usage_path = lib.state / USAGE_FILENAME
    usage_bytes = usage_path.read_bytes()
    usage_path.unlink()
    usage_path.symlink_to(outside_file)
    with pytest.raises(ValueError, match="usage.jsonl.*ordinary regular file"):
        lib.usage_migration_status()
    usage_path.unlink()
    usage_path.write_bytes(usage_bytes)

    # Symlinked projects.json
    projects_path = lib.state / PROJECTS_STORE_FILENAME
    projects_bytes = projects_path.read_bytes()
    projects_path.unlink()
    projects_path.symlink_to(outside_file)
    with pytest.raises(ValueError, match="projects.json.*ordinary regular file"):
        lib.usage_migration_status()
    projects_path.unlink()
    projects_path.write_bytes(projects_bytes)


def test_uninitialized_library_zero_write_purity_and_corrupt_history_schema(tmp_path):
    # 1. Uninitialized library: missing-plan apply and rollback create ZERO files (no .library or writer.lock).
    uninit = Library(tmp_path / 'uninitialized_books')
    assert not uninit.state.exists()
    with pytest.raises(ValueError, match='does not exist'):
        uninit.apply_usage_migration('missing-plan.json', confirm=True)
    assert not uninit.state.exists()
    with pytest.raises(ValueError, match='No active applied migration backup'):
        uninit.rollback_usage_migration()
    assert not uninit.state.exists()
    with pytest.raises(ValueError, match='was not found'):
        uninit.rollback_usage_migration('bak_missing')
    assert not uninit.state.exists()

    # 2. Corrupt history.jsonl schema raises ValueError (never TypeError).
    lib = Library(tmp_path / 'corrupt_history_books')
    _seed_events(lib, [
        {'id': 'ch1', 'kind': 'used', 'project': 'harbor-journal:2026-03-14', 'evidence': 'E1'},
    ])
    prop = lib.propose_usage_migration()
    history_path = lib.state / MIGRATIONS_DIRNAME / HISTORY_FILENAME
    fake_sha = 'a' * 64
    malformed_entries = [
        {
            'action': 'apply',
            'backup_id': 'bak_001',
            'plan_sha256': fake_sha,
            'created_series_ids': [],
            'reused_series_ids': [],
            'created_project_ids': None,
            'reused_project_ids': [],
        },
        {
            'action': 'apply',
            'backup_id': 'bak_001',
            'plan_sha256': fake_sha,
            'created_series_ids': [],
            'reused_series_ids': [],
            'created_project_ids': [['bad']],
            'reused_project_ids': [],
        },
        {
            'action': 'unknown_action',
            'backup_id': 'bak_001',
            'plan_sha256': fake_sha,
        },
        {
            'action': 'rollback',
            'backup_id': '../escape',
            'plan_sha256': fake_sha,
        },
    ]
    for bad_entry in malformed_entries:
        history_path.write_text(json.dumps(bad_entry) + '\n', encoding='utf-8')
        with pytest.raises(ValueError):
            lib.usage_migration_status()
        with pytest.raises(ValueError):
            lib.validate_usage_migration(prop['plan_path'])
        with pytest.raises(ValueError):
            lib.apply_usage_migration(prop['plan_path'], confirm=True)
        with pytest.raises(ValueError):
            lib.rollback_usage_migration()


def test_cli_forbid_rejects_empty_confirmed_by_note_and_unsupported_limit(tmp_path):
    root = tmp_path / 'books'
    lib = Library(root)
    _seed_events(lib, [
        {'id': 'cf1', 'kind': 'used', 'project': 'harbor-journal:2026-03-14', 'evidence': 'E1'},
    ])
    prop = _cmd(root, 'usage', 'migrate-propose')

    # Empty --confirmed-by "" and --note "" must still be caught by _forbid on non-apply actions.
    with pytest.raises(ValueError, match='--confirmed-by'):
        _cmd(root, 'usage', 'migrate-status', '--confirmed-by', '')
    with pytest.raises(ValueError, match='--note'):
        _cmd(root, 'usage', 'migrate-status', '--note', '')
    with pytest.raises(ValueError, match='--confirmed-by'):
        _cmd(root, 'usage', 'list', '--confirmed-by', '')
    with pytest.raises(ValueError, match='--note'):
        _cmd(root, 'usage', 'migrate-propose', '--note', '')

    # --limit must be rejected on non-list actions and allowed on `usage list`.
    with pytest.raises(ValueError, match='--limit'):
        _cmd(root, 'usage', 'migrate-status', '--limit', '10')
    with pytest.raises(ValueError, match='--limit'):
        _cmd(root, 'usage', 'migrate-validate', '--plan', prop['plan_relative_path'], '--limit', '10')
    with pytest.raises(ValueError, match='--limit'):
        _cmd(root, 'usage', 'migrate-apply', '--plan', prop['plan_relative_path'], '--confirm', '--limit', '10')
    with pytest.raises(ValueError, match='--limit'):
        _cmd(root, 'usage', 'record', '--event', '{"kind":"used"}', '--limit', '5')

    # `usage list --limit 1` works cleanly and `migrate-apply --confirmed-by "" --note ""` applies defaults cleanly.
    listed = _cmd(root, 'usage', 'list', '--limit', '1')
    assert len(listed) == 1
    applied = _cmd(
        root,
        'usage',
        'migrate-apply',
        '--plan',
        prop['plan_relative_path'],
        '--confirm',
        '--confirmed-by',
        '',
        '--note',
        '',
    )
    assert applied['applied'] is True
    assert applied['receipt']['confirmed_by'] == 'user'
    assert applied['receipt']['confirmation_note'] == ''


def test_post_replace_dir_fsync_failure_unassigned_replay_and_boundary_guards(tmp_path, monkeypatch):
    from book_library import usage_migration as um

    # 1. Post-os.replace _fsync_dir failure on projects.json or usage.jsonl reverts both files cleanly.
    for fail_on_call_number, folder in ((1, 'fsync_after_projects'), (2, 'fsync_after_usage')):
        lib = Library(tmp_path / folder)
        _seed_events(lib, [
            {'id': 'fs1', 'kind': 'used', 'project': 'harbor-journal:2026-03-14', 'evidence': 'E1'},
        ])
        usage_before = (lib.state / USAGE_FILENAME).read_bytes()
        prop = lib.propose_usage_migration(out='plan.json')

        real_fsync_dir = um._fsync_dir
        state_fsync_count = 0
        observed_replaced_on_failure = False

        def fail_once_on_state_dir(path: Path, _target=fail_on_call_number, _lib=lib, _usage_before=usage_before) -> None:
            nonlocal state_fsync_count, observed_replaced_on_failure
            if path == _lib.state:
                state_fsync_count += 1
                if state_fsync_count == _target:
                    if _target == 1:
                        observed_replaced_on_failure = (_lib.state / PROJECTS_STORE_FILENAME).is_file()
                    else:
                        observed_replaced_on_failure = (
                            (_lib.state / PROJECTS_STORE_FILENAME).is_file()
                            and (_lib.state / USAGE_FILENAME).read_bytes() != _usage_before
                        )
                    raise OSError('Simulated directory fsync failure after os.replace')
            real_fsync_dir(path)

        monkeypatch.setattr(um, '_fsync_dir', fail_once_on_state_dir)
        with pytest.raises(OSError, match='Simulated directory fsync failure'):
            lib.apply_usage_migration(prop['plan_path'], confirm=True)
        monkeypatch.setattr(um, '_fsync_dir', real_fsync_dir)

        assert observed_replaced_on_failure is True
        assert state_fsync_count >= fail_on_call_number
        assert (lib.state / USAGE_FILENAME).read_bytes() == usage_before
        assert not (lib.state / PROJECTS_STORE_FILENAME).exists()
        baks = list((lib.state / MIGRATIONS_DIRNAME / BACKUPS_DIRNAME).iterdir())
        assert len(baks) == 1
        manifest = json.loads((baks[0] / 'manifest.json').read_text(encoding='utf-8'))
        assert manifest['status'] == 'failed_reverted'

    # 2. Re-applying an include_unassigned plan that keeps unassigned events unassigned is idempotent.
    lib_u = Library(tmp_path / 'unassigned_replay')
    _seed_events(lib_u, [
        {'id': 'ur1', 'kind': 'inspected', 'evidence': 'Unlabeled event'},
    ])
    p_init = lib_u.propose_usage_migration(out='init.json')
    lib_u.apply_usage_migration(p_init['plan_path'], confirm=True)
    pre_revisit_usage = (lib_u.state / USAGE_FILENAME).read_bytes()

    p_revisit = lib_u.propose_usage_migration(out='revisit.json', include_unassigned=True)
    revisit_path = Path(p_revisit['plan_path'])
    revisit_data = json.loads(revisit_path.read_text(encoding='utf-8'))
    revisit_data['mappings'][0]['reason'] = 'Confirmed scratch note.'
    revisit_path.write_text(json.dumps(revisit_data, indent=2) + '\n', encoding='utf-8')

    first_revisit = lib_u.apply_usage_migration(revisit_path, confirm=True)
    assert first_revisit['applied'] is True
    usage_after_revisit = (lib_u.state / USAGE_FILENAME).read_bytes()
    backups_after_first = sorted((lib_u.state / MIGRATIONS_DIRNAME / BACKUPS_DIRNAME).iterdir())
    history_count_first = len(lib_u.usage_migration_status()['history'])

    assert lib_u.validate_usage_migration(revisit_path)['already_applied'] is True
    second_revisit = lib_u.apply_usage_migration(revisit_path, confirm=True)
    assert second_revisit['applied'] is False
    assert second_revisit['already_applied'] is True
    assert second_revisit['no_op'] is True
    assert (lib_u.state / USAGE_FILENAME).read_bytes() == usage_after_revisit
    assert sorted((lib_u.state / MIGRATIONS_DIRNAME / BACKUPS_DIRNAME).iterdir()) == backups_after_first
    assert len(lib_u.usage_migration_status()['history']) == history_count_first

    # External restore of usage.jsonl to pre-revisit bytes clears already_applied so re-apply works.
    (lib_u.state / USAGE_FILENAME).write_bytes(pre_revisit_usage)
    assert lib_u.validate_usage_migration(revisit_path)['already_applied'] is False
    reapplied = lib_u.apply_usage_migration(revisit_path, confirm=True)
    assert reapplied['applied'] is True

    # 3. Tampered backup manifest size (even with valid SHA-256) fails integrity check on rollback.
    bak_id = reapplied['backup_id']
    manifest_path = lib_u.state / MIGRATIONS_DIRNAME / BACKUPS_DIRNAME / bak_id / 'manifest.json'
    orig_manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    tampered_manifest = json.loads(json.dumps(orig_manifest))
    tampered_manifest['files'][USAGE_FILENAME]['size'] += 1
    manifest_path.write_text(json.dumps(tampered_manifest, indent=2) + '\n', encoding='utf-8')
    with pytest.raises(ValueError, match='SHA-256 integrity'):
        lib_u.rollback_usage_migration(bak_id)
    manifest_path.write_text(json.dumps(orig_manifest, indent=2) + '\n', encoding='utf-8')

    # 4. Platform ENOTSUP on os.link / fallback rename and non-string API inputs fail cleanly.
    enotsup = getattr(errno, 'ENOTSUP', errno.EOPNOTSUPP)
    real_link = um.os.link
    real_rename_nc = um._atomic_rename_no_clobber
    monkeypatch.setattr(um.os, 'link', lambda _s, _d: (_ for _ in ()).throw(OSError(enotsup, 'Not supported')))
    enotsup_dir = tmp_path / 'enotsup_dir'
    enotsup_dir.mkdir()
    monkeypatch.setattr(um, '_atomic_rename_no_clobber', lambda src, dst: os.replace(src, dst))
    enotsup_ok = enotsup_dir / 'ok.bin'
    um._atomic_bytes_no_clobber(enotsup_ok, b'fallback\n', label='Output')
    assert enotsup_ok.read_bytes() == b'fallback\n'
    monkeypatch.setattr(um, '_atomic_rename_no_clobber', lambda _s, _d: (_ for _ in ()).throw(OSError(enotsup, 'Not supported')))
    unsup_path = enotsup_dir / 'enotsup-out.bin'
    with pytest.raises(ValueError, match='Cannot atomically write'):
        um._atomic_bytes_no_clobber(unsup_path, b'data\n', label='Output')
    assert not unsup_path.exists()
    assert not any(p.name.startswith('.enotsup-out.bin.') for p in enotsup_dir.iterdir())
    monkeypatch.setattr(um.os, 'link', real_link)
    monkeypatch.setattr(um, '_atomic_rename_no_clobber', real_rename_nc)

    with pytest.raises(ValueError, match='Invalid backup identifier'):
        lib_u.rollback_usage_migration(123)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match='confirmed_by must be text'):
        lib_u.apply_usage_migration(revisit_path, confirm=True, confirmed_by=0)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match='confirmation_note must be text'):
        lib_u.apply_usage_migration(revisit_path, confirm=True, confirmation_note=False)  # type: ignore[arg-type]

    # 5. Unreadable backup manifest in usage_migration_status degrades that entry to valid=False.
    real_read_bounded = um._read_bounded_json_file

    def fail_manifest_oserror(path: Path, **kwargs):
        if path == manifest_path:
            raise PermissionError(errno.EACCES, 'Permission denied', str(path))
        return real_read_bounded(path, **kwargs)

    monkeypatch.setattr(um, '_read_bounded_json_file', fail_manifest_oserror)
    status = lib_u.usage_migration_status()
    monkeypatch.setattr(um, '_read_bounded_json_file', real_read_bounded)
    by_bak = {b['backup_id']: b for b in status['backups']}
    assert by_bak[bak_id] == {'backup_id': bak_id, 'valid': False}


def test_failed_revert_error_recovery_prior_active_stack_and_snapshot_counts(tmp_path, monkeypatch):
    from book_library import usage_migration as um

    real_atomic_bytes = um._atomic_bytes
    real_fsync_dir = um._fsync_dir

    # 1A. failed_revert_error in (pre_usage, post_projects) with pre-existing projects.json recovers cleanly.
    lib_a = Library(tmp_path / 'failed_revert_pre_usage_post_projects')
    existing_project = lib_a.create_project(title='Preexisting Project')
    _seed_events(lib_a, [
        {'id': 'fra1', 'kind': 'used', 'project': 'harbor-journal:2026-03-14', 'evidence': 'E1'},
    ])
    p_a = lib_a.propose_usage_migration(out='pa.json')
    proj_writes = 0

    def fail_usage_and_proj_revert(path: Path, data: bytes) -> None:
        nonlocal proj_writes
        if path == lib_a.state / PROJECTS_STORE_FILENAME:
            proj_writes += 1
            if proj_writes >= 2:
                raise OSError('Simulated projects revert failure')
            real_atomic_bytes(path, data)
            return
        if path == lib_a.state / USAGE_FILENAME:
            raise OSError('Simulated usage failure')
        real_atomic_bytes(path, data)

    monkeypatch.setattr(um, '_atomic_bytes', fail_usage_and_proj_revert)
    with pytest.raises(OSError, match='Simulated usage failure'):
        lib_a.apply_usage_migration(p_a['plan_path'], confirm=True)
    monkeypatch.setattr(um, '_atomic_bytes', real_atomic_bytes)

    bak_a_dir = next((lib_a.state / MIGRATIONS_DIRNAME / BACKUPS_DIRNAME).iterdir())
    bak_a_manifest = json.loads((bak_a_dir / 'manifest.json').read_text(encoding='utf-8'))
    assert bak_a_manifest['status'] == 'failed_revert_error'
    assert bak_a_manifest['post_apply_files'] is not None
    assert bak_a_manifest['pending_receipt']['backup_id'] == bak_a_dir.name

    # Subsequent apply recovers orphaned projects.json first, marks bak_a failed_reverted, then applies once.
    recovered_a = lib_a.apply_usage_migration(p_a['plan_path'], confirm=True)
    assert recovered_a['applied'] is True
    assert json.loads((bak_a_dir / 'manifest.json').read_text(encoding='utf-8'))['status'] == 'failed_reverted'
    assert {p['id'] for p in lib_a.list_projects()} >= {existing_project['id']}
    assert len(lib_a.list_projects()) == 2
    assert lib_a.usage_migration_status()['events']['dangling_project'] == 0

    # 1B. failed_revert_error in (post_usage, pre_projects) with dangling project_id recovers cleanly.
    lib_b = Library(tmp_path / 'failed_revert_post_usage_pre_projects')
    _seed_events(lib_b, [
        {'id': 'frb1', 'kind': 'used', 'project': 'harbor-journal:2026-03-14', 'evidence': 'E1'},
    ])
    p_b = lib_b.propose_usage_migration(out='pb.json')
    state_fsyncs_b = 0
    usage_writes_b = 0

    def fail_usage_fsync_b(path: Path) -> None:
        nonlocal state_fsyncs_b
        if path == lib_b.state:
            state_fsyncs_b += 1
            if state_fsyncs_b == 2:
                raise OSError('Simulated usage dir fsync failure')
        real_fsync_dir(path)

    def fail_usage_revert_b(path: Path, data: bytes) -> None:
        nonlocal usage_writes_b
        if path == lib_b.state / USAGE_FILENAME:
            usage_writes_b += 1
            if usage_writes_b >= 2:
                raise OSError('Simulated usage revert failure')
        real_atomic_bytes(path, data)

    monkeypatch.setattr(um, '_fsync_dir', fail_usage_fsync_b)
    monkeypatch.setattr(um, '_atomic_bytes', fail_usage_revert_b)
    with pytest.raises(OSError, match='Simulated usage dir fsync failure'):
        lib_b.apply_usage_migration(p_b['plan_path'], confirm=True)
    monkeypatch.setattr(um, '_fsync_dir', real_fsync_dir)
    monkeypatch.setattr(um, '_atomic_bytes', real_atomic_bytes)

    # Disk is left split-brain: usage.jsonl migrated (dangling project_id), projects.json absent.
    assert not (lib_b.state / PROJECTS_STORE_FILENAME).exists()
    assert lib_b.usage_migration_status()['events']['dangling_project'] == 1
    bak_b_dir = next((lib_b.state / MIGRATIONS_DIRNAME / BACKUPS_DIRNAME).iterdir())
    assert json.loads((bak_b_dir / 'manifest.json').read_text(encoding='utf-8'))['status'] == 'failed_revert_error'

    # Next apply restores usage.jsonl from backup, marks bak_b failed_reverted, then cleanly applies.
    recovered_b = lib_b.apply_usage_migration(p_b['plan_path'], confirm=True)
    assert recovered_b['applied'] is True
    assert recovered_b['no_op'] is False
    assert json.loads((bak_b_dir / 'manifest.json').read_text(encoding='utf-8'))['status'] == 'failed_reverted'
    assert lib_b.usage_migration_status()['events']['dangling_project'] == 0
    assert lib_b.usage_migration_status()['events']['unmigrated'] == 0
    assert len(lib_b.list_projects()) == 1

    # 1C. failed_revert_error in (post_usage, post_projects) finalizes pending_receipt on next apply.
    lib_c = Library(tmp_path / 'failed_revert_both_post')
    _seed_events(lib_c, [
        {'id': 'frc1', 'kind': 'used', 'project': 'harbor-journal:2026-03-14', 'evidence': 'E1'},
    ])
    p_c = lib_c.propose_usage_migration(out='pc.json')
    state_fsyncs_c = 0
    real_restore_file = um._restore_file

    def fail_usage_fsync_c(path: Path) -> None:
        nonlocal state_fsyncs_c
        if path == lib_c.state:
            state_fsyncs_c += 1
            if state_fsyncs_c == 2:
                raise OSError('Simulated usage dir fsync failure both')
        real_fsync_dir(path)

    def fail_all_restores(target: Path, payload: bytes | None) -> None:
        raise OSError('Simulated total revert failure')

    monkeypatch.setattr(um, '_fsync_dir', fail_usage_fsync_c)
    monkeypatch.setattr(um, '_restore_file', fail_all_restores)
    with pytest.raises(OSError, match='Simulated usage dir fsync failure both'):
        lib_c.apply_usage_migration(p_c['plan_path'], confirm=True)
    monkeypatch.setattr(um, '_fsync_dir', real_fsync_dir)
    monkeypatch.setattr(um, '_restore_file', real_restore_file)

    bak_c_dir = next((lib_c.state / MIGRATIONS_DIRNAME / BACKUPS_DIRNAME).iterdir())
    assert json.loads((bak_c_dir / 'manifest.json').read_text(encoding='utf-8'))['status'] == 'failed_revert_error'
    finalized_c = lib_c.apply_usage_migration(p_c['plan_path'], confirm=True)
    assert finalized_c['already_applied'] is True
    assert finalized_c['no_op'] is True
    assert json.loads((bak_c_dir / 'manifest.json').read_text(encoding='utf-8'))['status'] == 'applied'
    assert len(lib_c.usage_migration_status()['history']) == 1

    # 1D. Interrupted rollback leaving (live_usage == exp_usage, live_projects == pre_projects) finishes cleanly.
    pre_usage_c = (bak_c_dir / USAGE_FILENAME).read_bytes()
    rb_fsyncs = 0
    rb_usage_writes = 0

    def fail_rb_usage_fsync(path: Path) -> None:
        nonlocal rb_fsyncs
        if path == lib_c.state:
            rb_fsyncs += 1
            if rb_fsyncs == 2:
                raise OSError('Simulated rollback usage dir fsync failure')
        real_fsync_dir(path)

    def fail_rb_usage_revert(path: Path, data: bytes) -> None:
        nonlocal rb_usage_writes
        if path == lib_c.state / USAGE_FILENAME:
            rb_usage_writes += 1
            if rb_usage_writes >= 2:
                raise OSError('Simulated rollback usage revert failure')
        real_atomic_bytes(path, data)

    monkeypatch.setattr(um, '_fsync_dir', fail_rb_usage_fsync)
    monkeypatch.setattr(um, '_atomic_bytes', fail_rb_usage_revert)
    with pytest.raises(OSError, match='Simulated rollback usage dir fsync failure'):
        lib_c.rollback_usage_migration(bak_c_dir.name)
    monkeypatch.setattr(um, '_fsync_dir', real_fsync_dir)
    monkeypatch.setattr(um, '_atomic_bytes', real_atomic_bytes)

    assert (lib_c.state / MIGRATIONS_DIRNAME / PENDING_ROLLBACK_FILENAME).exists()
    assert (lib_c.state / PROJECTS_STORE_FILENAME).is_file()
    assert (lib_c.state / USAGE_FILENAME).read_bytes() == pre_usage_c
    rb_c_done = lib_c.rollback_usage_migration(bak_c_dir.name)
    assert rb_c_done['already_rolled_back'] is True
    assert not (lib_c.state / PROJECTS_STORE_FILENAME).exists()
    assert not (lib_c.state / MIGRATIONS_DIRNAME / PENDING_ROLLBACK_FILENAME).exists()

    # 2A. Rolling back a crashed/failed backup taken after an active apply preserves the earlier active apply.
    lib_s = Library(tmp_path / 'prior_active_stack')
    _seed_events(lib_s, [
        {'id': 'ps1', 'kind': 'used', 'project': 'alpha-work', 'evidence': 'E1'},
    ])
    orig_usage_s = (lib_s.state / USAGE_FILENAME).read_bytes()
    p1 = lib_s.propose_usage_migration(out='p1.json')
    app1 = lib_s.apply_usage_migration(p1['plan_path'], confirm=True)
    bak1_id = app1['backup_id']

    _seed_events(lib_s, [
        {'id': 'ps2', 'kind': 'used', 'project': 'beta-work', 'evidence': 'E2'},
    ])
    p2 = lib_s.propose_usage_migration(out='p2.json')

    def crash_mid_p2(path: Path, data: bytes) -> None:
        if path == lib_s.state / USAGE_FILENAME:
            raise BaseException('Simulated mid-apply crash on plan 2')
        real_atomic_bytes(path, data)

    monkeypatch.setattr(um, '_atomic_bytes', crash_mid_p2)
    with pytest.raises(BaseException, match='Simulated mid-apply crash on plan 2'):
        lib_s.apply_usage_migration(p2['plan_path'], confirm=True)
    monkeypatch.setattr(um, '_atomic_bytes', real_atomic_bytes)

    bak2_id = next(
        p.name for p in (lib_s.state / MIGRATIONS_DIRNAME / BACKUPS_DIRNAME).iterdir() if p.name != bak1_id
    )
    bak2_manifest = json.loads(
        (lib_s.state / MIGRATIONS_DIRNAME / BACKUPS_DIRNAME / bak2_id / 'manifest.json').read_text(encoding='utf-8')
    )
    assert bak2_manifest['prior_active_backup_id'] == bak1_id

    # Diverge live files so bak2 requires --force rollback.
    lib_s.record_usage({'kind': 'used', 'project': 'diverged-note', 'evidence': 'E_div'})
    rb2 = lib_s.rollback_usage_migration(bak2_id, force=True)
    assert rb2['rolled_back'] is True
    assert rb2['receipt']['prior_active_backup_id'] == bak1_id
    assert json.loads(
        (lib_s.state / MIGRATIONS_DIRNAME / BACKUPS_DIRNAME / bak2_id / 'manifest.json').read_text(encoding='utf-8')
    )['status'] == 'failed_reverted'

    # Plan 1 remains active: validate reports already_applied=True and default rollback targets bak1!
    val_p1 = lib_s.validate_usage_migration(p1['plan_path'])
    assert val_p1['valid'] is True
    assert val_p1['already_applied'] is True
    rb_default = lib_s.rollback_usage_migration(force=True)
    assert rb_default['rolled_back'] is True
    assert rb_default['backup_id'] == bak1_id
    assert (lib_s.state / USAGE_FILENAME).read_bytes() == orig_usage_s
    assert not (lib_s.state / PROJECTS_STORE_FILENAME).exists()

    # 2B. Rolling back an older pre-active backup (prior_active_backup_id=None) still clears later active applies.
    app_old = lib_s.apply_usage_migration(p1['plan_path'], confirm=True)
    bak_old = app_old['backup_id']
    lib_s.rollback_usage_migration(bak_old)
    app_new = lib_s.apply_usage_migration(p1['plan_path'], confirm=True)
    assert app_new['applied'] is True
    rb_to_old = lib_s.rollback_usage_migration(bak_old, force=True)
    assert rb_to_old['rolled_back'] is True
    assert rb_to_old['receipt']['prior_active_backup_id'] is None
    assert lib_s.validate_usage_migration(p1['plan_path'])['already_applied'] is False
    # After mutating usage.jsonl, default rollback refuses rather than resurrecting app_new.
    _seed_events(lib_s, [{'id': 'ps3', 'kind': 'used', 'project': 'gamma-work', 'evidence': 'E3'}])
    with pytest.raises(ValueError, match='No active applied migration backup'):
        lib_s.rollback_usage_migration(force=True)

    # Invalid prior_active_backup_id in manifest or history is rejected cleanly.
    bad_manifest_path = lib_s.state / MIGRATIONS_DIRNAME / BACKUPS_DIRNAME / bak_old / 'manifest.json'
    good_manifest = json.loads(bad_manifest_path.read_text(encoding='utf-8'))
    bad_manifest_path.write_text(
        json.dumps({**good_manifest, 'prior_active_backup_id': '../escape'}, indent=2) + '\n',
        encoding='utf-8',
    )
    with pytest.raises(ValueError, match='prior_active_backup_id'):
        lib_s.rollback_usage_migration(bak_old, force=True)
    bad_manifest_path.write_text(json.dumps(good_manifest, indent=2) + '\n', encoding='utf-8')

    # 3. Hand-edited source_snapshot target_events/target_labels are rejected, and external restore defeats tampered target_events=0.
    lib_t = Library(tmp_path / 'snapshot_count_validation')
    _seed_events(lib_t, [
        {'id': 'sc1', 'kind': 'used', 'project': 'harbor-journal:2026-03-14', 'evidence': 'E1'},
    ])
    pre_usage_t = (lib_t.state / USAGE_FILENAME).read_bytes()
    p_t = lib_t.propose_usage_migration(out='pt.json')
    p_t_path = Path(p_t['plan_path'])
    p_t_orig = json.loads(p_t_path.read_text(encoding='utf-8'))

    bad_events_path = lib_t.state / MIGRATIONS_DIRNAME / 'bad-target-events.json'
    bad_events_data = json.loads(json.dumps(p_t_orig))
    bad_events_data['source_snapshot']['target_events'] = 0
    bad_events_path.write_text(json.dumps(bad_events_data, indent=2) + '\n', encoding='utf-8')
    with pytest.raises(ValueError, match='source_snapshot counts'):
        lib_t.validate_usage_migration(bad_events_path)
    with pytest.raises(ValueError, match='source_snapshot counts'):
        lib_t.apply_usage_migration(bad_events_path, confirm=True)

    bad_labels_path = lib_t.state / MIGRATIONS_DIRNAME / 'bad-target-labels.json'
    bad_labels_data = json.loads(json.dumps(p_t_orig))
    bad_labels_data['source_snapshot']['target_labels'] = 99
    bad_labels_path.write_text(json.dumps(bad_labels_data, indent=2) + '\n', encoding='utf-8')
    with pytest.raises(ValueError, match='source_snapshot counts'):
        lib_t.validate_usage_migration(bad_labels_path)

    # Even if an existing active receipt's parsed plan carries target_events=0, external restore still invalidates already_applied.
    app_t = lib_t.apply_usage_migration(p_t_path, confirm=True)
    assert app_t['applied'] is True
    (lib_t.state / USAGE_FILENAME).write_bytes(pre_usage_t)
    history_t = um._read_history_strict(lib_t)
    store_t = um._load_projects_store_strict(lib_t)
    events_t, _ = um._read_usage_events_strict(lib_t)
    assert um._active_already_applied_receipt(
        history_t,
        app_t['plan_sha256'],
        bad_events_data,
        store_t,
        events_t,
    ) is None


def test_non_finite_json_constants_and_unreadable_state_dirs_fail_closed(tmp_path):
    from book_library import usage_migration as um

    # 1. Non-standard JSON constants (NaN / Infinity) are rejected across all JSON inputs and writers.
    lib = Library(tmp_path / 'nan_checks')
    _seed_events(lib, [
        {'id': 'n1', 'kind': 'used', 'project': 'harbor-journal:2026-03-14', 'evidence': 'E1'},
    ])
    prop = lib.propose_usage_migration(out='valid-plan.json')
    applied = lib.apply_usage_migration(prop['plan_path'], confirm=True)
    bak_id = applied['backup_id']
    usage_path = lib.state / USAGE_FILENAME
    projects_path = lib.state / PROJECTS_STORE_FILENAME
    history_path = lib.state / MIGRATIONS_DIRNAME / HISTORY_FILENAME
    manifest_path = lib.state / MIGRATIONS_DIRNAME / BACKUPS_DIRNAME / bak_id / 'manifest.json'

    saved_usage = usage_path.read_bytes()
    saved_projects = projects_path.read_bytes()
    saved_history = history_path.read_bytes()
    saved_manifest = manifest_path.read_bytes()

    # 1a. usage.jsonl containing NaN / Infinity fails closed (never rewrites invalid JSON).
    for token in ('NaN', 'Infinity', '-Infinity'):
        usage_path.write_text(
            f'{{"id":"n_bad","kind":"used","project":"harbor-journal:2026-03-14","score":{token},"evidence":"E"}}\n',
            encoding='utf-8',
        )
        with pytest.raises(ValueError, match='non-standard JSON constant'):
            lib.usage_migration_status()
        with pytest.raises(ValueError, match='non-standard JSON constant'):
            lib.propose_usage_migration()
        with pytest.raises(ValueError, match='non-standard JSON constant'):
            lib.apply_usage_migration(prop['plan_path'], confirm=True)
    usage_path.write_bytes(saved_usage)

    # 1b. projects.json containing NaN fails closed.
    projects_path.write_text('{"schema_version": 1, "courses": {}, "series": {}, "projects": {}, "bad": NaN}\n', encoding='utf-8')
    with pytest.raises(ValueError, match='non-standard JSON constant'):
        lib.usage_migration_status()
    with pytest.raises(ValueError, match='non-standard JSON constant'):
        lib.propose_usage_migration()
    projects_path.write_bytes(saved_projects)

    # 1c. Plan file and rules file containing NaN / Infinity fail closed.
    bad_plan = lib.state / MIGRATIONS_DIRNAME / 'nan-plan.json'
    bad_plan.write_text('{"schema_version": 1, "bad": Infinity}\n', encoding='utf-8')
    with pytest.raises(ValueError, match='non-standard JSON constant'):
        lib.validate_usage_migration(bad_plan)
    with pytest.raises(ValueError, match='non-standard JSON constant'):
        lib.apply_usage_migration(bad_plan, confirm=True)

    bad_rules = tmp_path / 'nan-rules.json'
    bad_rules.write_text('{"series_aliases": {}, "extra": NaN}\n', encoding='utf-8')
    with pytest.raises(ValueError, match='non-standard JSON constant'):
        lib.propose_usage_migration(rules_path=bad_rules)

    # 1d. history.jsonl containing NaN fails closed.
    history_path.write_text(saved_history.decode('utf-8').replace('"confirmed": true', '"confirmed": NaN'), encoding='utf-8')
    with pytest.raises(ValueError, match='non-standard JSON constant'):
        lib.usage_migration_status()
    with pytest.raises(ValueError, match='non-standard JSON constant'):
        lib.validate_usage_migration(prop['plan_path'])
    with pytest.raises(ValueError, match='non-standard JSON constant'):
        lib.rollback_usage_migration()
    history_path.write_bytes(saved_history)

    # 1e. Backup manifest containing NaN degrades to valid=False in status and fails rollback cleanly.
    manifest_path.write_text(saved_manifest.decode('utf-8').replace('"schema_version": 1', '"schema_version": NaN'), encoding='utf-8')
    by_bak = {b['backup_id']: b for b in lib.usage_migration_status()['backups']}
    assert by_bak[bak_id] == {'backup_id': bak_id, 'valid': False}
    with pytest.raises(ValueError, match='non-standard JSON constant'):
        lib.rollback_usage_migration(bak_id)
    manifest_path.write_bytes(saved_manifest)

    # 1f. Serialization refuses non-finite floats via allow_nan=False.
    with pytest.raises(ValueError):
        um._atomic_json_fsync(tmp_path / 'out-nan.json', {'bad': float('nan')})
    with pytest.raises(ValueError):
        um._atomic_json_fsync(tmp_path / 'out-inf.json', {'bad': float('inf')})
    assert not (tmp_path / 'out-nan.json').exists()
    assert not (tmp_path / 'out-inf.json').exists()

    # 2. Unreadable 0o000 directories map OSError to clean ValueError (never raw PermissionError).
    if hasattr(os, 'geteuid') and os.geteuid() != 0:
        # 2a. Unreadable .library directory in _check_state_dir and all public entry points.
        os.chmod(lib.state, 0o000)
        try:
            with pytest.raises(ValueError, match='cannot be accessed safely'):
                um._check_state_dir(lib)
            with pytest.raises(ValueError, match='cannot be accessed safely'):
                lib.usage_migration_status()
            with pytest.raises(ValueError, match='cannot be accessed safely'):
                lib.propose_usage_migration()
            with pytest.raises(ValueError, match='cannot be accessed safely'):
                lib.validate_usage_migration(prop['plan_relative_path'])
            with pytest.raises(ValueError, match='cannot be accessed safely'):
                lib.apply_usage_migration(prop['plan_relative_path'], confirm=True)
            with pytest.raises(ValueError, match='cannot be accessed safely'):
                lib.rollback_usage_migration()
        finally:
            os.chmod(lib.state, 0o755)

        # 2b. Unreadable subdirectory inside usage-migrations in _check_no_symlinks_under.
        locked_sub = lib.state / MIGRATIONS_DIRNAME / 'locked_sub'
        locked_sub.mkdir(parents=True, exist_ok=True)
        (locked_sub / 'hidden-plan.json').write_text('{}\n', encoding='utf-8')
        os.chmod(locked_sub, 0o000)
        try:
            with pytest.raises(ValueError, match='cannot be accessed safely'):
                um._check_no_symlinks_under(
                    lib.state,
                    Path(MIGRATIONS_DIRNAME) / 'locked_sub' / 'hidden-plan.json',
                    'Migration plan',
                )
            with pytest.raises(ValueError, match='cannot be accessed safely'):
                lib.validate_usage_migration('usage-migrations/locked_sub/hidden-plan.json')
            with pytest.raises(ValueError, match='cannot be accessed safely'):
                lib.propose_usage_migration(out='usage-migrations/locked_sub/new-plan.json')
        finally:
            os.chmod(locked_sub, 0o755)

        # 2c. Unreadable individual backup directory degrades to valid=False in status without raising PermissionError.
        bak_dir = lib.state / MIGRATIONS_DIRNAME / BACKUPS_DIRNAME / bak_id
        os.chmod(bak_dir, 0o000)
        try:
            status_locked_bak = lib.usage_migration_status()
            by_bak_locked = {b['backup_id']: b for b in status_locked_bak['backups']}
            assert by_bak_locked[bak_id] == {'backup_id': bak_id, 'valid': False}
        finally:
            os.chmod(bak_dir, 0o755)


def test_jsonl_unicode_line_separators_path_redaction_eio_and_pending_activity_flush(tmp_path, monkeypatch):
    """JSONL splits strictly on LF, OS errors redact host paths, EIO never skips recovery, and pending work-record activities flush before rollback."""
    import book_library.usage_migration as um
    from book_library import work_records
    from book_library.work_record import WorkRecordStore

    # 1. Unescaped Unicode line/paragraph separators (U+2028 / U+2029) in usage.jsonl and history.jsonl
    #    must not split physical JSONL records during propose, validate, apply, status, or rollback.
    lib = Library(tmp_path / 'unicode_sep')
    sep_note = 'Line A\u2028Line B\u2029End'
    # Write unescaped U+2028/U+2029 directly into usage.jsonl (valid UTF-8 JSON with ensure_ascii=False).
    _seed_events(lib, [
        {
            'id': 'use_sep_1',
            'kind': 'inspected',
            'title': 'Synthetic Study',
            'project': 'seminar-notes',
            'purpose': 'Lecture prep',
            'note': sep_note,
        },
    ])
    raw_usage_before = (lib.state / USAGE_FILENAME).read_text(encoding='utf-8')
    assert '\u2028' in raw_usage_before and '\u2029' in raw_usage_before

    prop = lib.propose_usage_migration()
    val = lib.validate_usage_migration(prop['plan_relative_path'])
    assert val['valid'] is True
    assert val['target_events'] == 1

    # Include unescaped U+2028/U+2029 in confirmation_note written to history.jsonl.
    applied = lib.apply_usage_migration(
        prop['plan_relative_path'],
        confirm=True,
        confirmed_by='Tester',
        confirmation_note='Checked\u2028items\u2029carefully',
    )
    assert applied['applied'] is True
    raw_history = (lib.state / MIGRATIONS_DIRNAME / HISTORY_FILENAME).read_text(encoding='utf-8')
    assert '\u2028' in raw_history and '\u2029' in raw_history

    st = lib.usage_migration_status()
    assert st['events']['assigned'] == 1
    assert st['history'][-1]['confirmation_note'] == 'Checked\u2028items\u2029carefully'
    migrated_events = lib.usage(limit=10)
    assert migrated_events[0]['note'] == sep_note

    rb = lib.rollback_usage_migration()
    assert rb['rolled_back'] is True
    assert (lib.state / USAGE_FILENAME).read_text(encoding='utf-8') == raw_usage_before

    # 2. Path redaction on OS errors and strict symlink / EIO rejection on migration directories.
    lib_err = Library(tmp_path / 'err_redact')
    _seed_events(lib_err, [
        {'id': 'use_e1', 'kind': 'inspected', 'title': 'Work A', 'project': 'alpha-group'},
    ])
    p_err = lib_err.propose_usage_migration()
    lib_err.apply_usage_migration(p_err['plan_relative_path'], confirm=True)

    # EIO on .pending-rollback.json during recovery raises ValueError instead of silently skipping.
    pending_rb_path = lib_err.state / MIGRATIONS_DIRNAME / PENDING_ROLLBACK_FILENAME
    real_lstat = os.lstat

    def fail_eio_on_pending_rb(path, *args, **kwargs):
        if Path(path) == pending_rb_path:
            raise OSError(errno.EIO, os.strerror(errno.EIO), str(path))
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(um.os, 'lstat', fail_eio_on_pending_rb)
    with pytest.raises(ValueError, match='cannot be accessed safely') as eio_exc:
        lib_err.rollback_usage_migration()
    assert str(tmp_path) not in str(eio_exc.value)
    monkeypatch.setattr(um.os, 'lstat', real_lstat)

    # Symlinked usage-migrations and backups directories are rejected by status and rollback BEFORE creating writer.lock.
    lib_sym = Library(tmp_path / 'sym_mig_dir')
    outside_dir = tmp_path / 'outside_mig'
    outside_dir.mkdir()
    lib_sym.state.mkdir(parents=True, exist_ok=True)
    os.symlink(outside_dir, lib_sym.state / MIGRATIONS_DIRNAME)
    with pytest.raises(ValueError, match='ordinary directory|symbolic link'):
        lib_sym.usage_migration_status()
    with pytest.raises(ValueError, match='ordinary directory|symbolic link'):
        lib_sym.rollback_usage_migration()
    assert not (lib_sym.state / 'writer.lock').exists()

    lib_sym_bak = Library(tmp_path / 'sym_bak_dir')
    (lib_sym_bak.state / MIGRATIONS_DIRNAME).mkdir(parents=True, exist_ok=True)
    os.symlink(outside_dir, lib_sym_bak.state / MIGRATIONS_DIRNAME / BACKUPS_DIRNAME)
    with pytest.raises(ValueError, match='ordinary directory|symbolic link'):
        lib_sym_bak.usage_migration_status()
    with pytest.raises(ValueError, match='ordinary directory|symbolic link'):
        lib_sym_bak.rollback_usage_migration()
    assert not (lib_sym_bak.state / 'writer.lock').exists()

    if hasattr(os, 'geteuid') and os.geteuid() != 0:
        locked_dir = tmp_path / 'locked_dir_redact'
        locked_dir.mkdir()
        (locked_dir / 'secret.json').write_text('{}\n', encoding='utf-8')
        os.chmod(locked_dir, 0o000)
        try:
            with pytest.raises(ValueError, match='cannot be listed safely') as list_exc:
                um._scandir_sorted(locked_dir, label='Test directory')
            assert str(tmp_path) not in str(list_exc.value)

            with pytest.raises(OSError) as read_exc:
                um._read_regular_bytes_nofollow(locked_dir / 'secret.json', label='Test file')
            assert str(tmp_path) not in str(read_exc.value)

            with pytest.raises(ValueError, match='cannot be accessed safely') as mk_exc:
                um._mkdir_durable(locked_dir / 'child')
            assert str(tmp_path) not in str(mk_exc.value)

            with pytest.raises(OSError) as fsync_exc:
                um._fsync_dir(locked_dir)
            assert str(tmp_path) not in str(fsync_exc.value)
        finally:
            os.chmod(locked_dir, 0o755)

    # 3. Pending dual-log work-record activity committed in usage.jsonl is flushed into
    #    work-records before rollback --force reverts usage.jsonl.
    lib_wr = Library(tmp_path / 'pending_activity_flush')
    course = lib_wr.create_course(term='Fall 2027', title='Historical Methods')
    proj = lib_wr.create_project(title='Seminar Paper', course_id=course['id'])
    _seed_events(lib_wr, [
        {'id': 'use_pre', 'kind': 'inspected', 'title': 'Early Source', 'project': 'legacy-group'},
    ])
    p_wr = lib_wr.propose_usage_migration()
    a_wr = lib_wr.apply_usage_migration(p_wr['plan_relative_path'], confirm=True)
    assert a_wr['applied'] is True

    real_append = WorkRecordStore.append
    fired = {'flag': False}

    def fail_append_once(self, *args, **kwargs):
        if not fired['flag']:
            fired['flag'] = True
            raise OSError('Simulated work-record write failure')
        return real_append(self, *args, **kwargs)

    monkeypatch.setattr(WorkRecordStore, 'append', fail_append_once)
    with pytest.raises(OSError, match='Simulated work-record write failure'):
        lib_wr.record_usage({
            'kind': 'inspected',
            'title': 'Post-Migration Check',
            'evidence': 'Verified before forced rollback.',
            'project_id': proj['id'],
        })
    assert fired['flag'] is True
    pending_file = work_records.pending_activities_path(lib_wr, proj['id'])
    assert pending_file.exists()
    monkeypatch.setattr(WorkRecordStore, 'append', real_append)

    rb_wr = lib_wr.rollback_usage_migration(force=True)
    assert rb_wr['rolled_back'] is True
    assert not pending_file.exists()
    wr_entries = lib_wr.project_work_record(proj['id'])['entries']
    assert any('Post-Migration Check' in e['summary'] or 'Verified before forced rollback.' in str(e.get('details', '')) for e in wr_entries)
    assert lib_wr.verify_work_record(proj['id'])['valid'] is True

    # 4. Corrupt usage.jsonl with a leftover pending activity file must NOT block rollback --force.
    p_wr2 = lib_wr.propose_usage_migration()
    lib_wr.apply_usage_migration(p_wr2['plan_relative_path'], confirm=True)
    pending_file.parent.mkdir(parents=True, exist_ok=True)
    pending_file.write_text('{corrupt pending json\n', encoding='utf-8')
    (lib_wr.state / USAGE_FILENAME).write_text('{corrupt usage json\n', encoding='utf-8')
    rb_rescue = lib_wr.rollback_usage_migration(force=True)
    assert rb_rescue['rolled_back'] is True
    assert lib_wr.usage_migration_status()['events']['unmigrated'] == 1

    # 5. Tampered work-record entries.jsonl (WorkRecordIntegrityError) with a pending dual-log activity
    #    raises on normal rollback, but rollback --force skips the tampered project and still flushes healthy siblings.
    from book_library.work_record.models import WorkRecordIntegrityError

    lib_tamper_act = Library(tmp_path / 'tamper_pending_activity')
    c_act = lib_tamper_act.create_course(term='Spring 2028', title='Archival Studies')
    proj_bad = lib_tamper_act.create_project(title='Tampered Project', course_id=c_act['id'])
    proj_good = lib_tamper_act.create_project(title='Healthy Project', course_id=c_act['id'])
    _seed_events(lib_tamper_act, [
        {'id': 'use_ta_pre', 'kind': 'inspected', 'title': 'Source One', 'project': 'archive-legacy'},
    ])
    p_ta = lib_tamper_act.propose_usage_migration()
    lib_tamper_act.apply_usage_migration(p_ta['plan_relative_path'], confirm=True)

    for target_proj, title_text in ((proj_bad, 'Bad Pending Usage'), (proj_good, 'Good Pending Usage')):
        fired_local = {'flag': False}

        def fail_once(self, *args, _f=fired_local, **kwargs):
            if not _f['flag']:
                _f['flag'] = True
                raise OSError('Simulated write error')
            return real_append(self, *args, **kwargs)

        monkeypatch.setattr(WorkRecordStore, 'append', fail_once)
        with pytest.raises(OSError, match='Simulated write error'):
            lib_tamper_act.record_usage({
                'kind': 'inspected',
                'title': title_text,
                'evidence': f'Evidence for {title_text}.',
                'project_id': target_proj['id'],
            })
        monkeypatch.setattr(WorkRecordStore, 'append', real_append)

    bad_log_path = lib_tamper_act.state / work_records.WORK_RECORDS_DIRNAME / proj_bad['id'] / 'entries.jsonl'
    bad_rows = [json.loads(line) for line in bad_log_path.read_text(encoding='utf-8').split('\n') if line.strip()]
    bad_rows[0]['summary'] = 'Tampered summary breaking hash chain'
    bad_log_path.write_text('\n'.join(json.dumps(r) for r in bad_rows) + '\n', encoding='utf-8')

    with pytest.raises(WorkRecordIntegrityError):
        lib_tamper_act.rollback_usage_migration(force=False)

    rb_ta = lib_tamper_act.rollback_usage_migration(force=True)
    assert rb_ta['rolled_back'] is True
    assert lib_tamper_act.usage_migration_status()['events']['unmigrated'] == 1
    assert not work_records.pending_activities_path(lib_tamper_act, proj_good['id']).exists()
    good_entries = lib_tamper_act.project_work_record(proj_good['id'])['entries']
    assert any('Good Pending Usage' in e['summary'] for e in good_entries)
    assert lib_tamper_act.verify_work_record(proj_good['id'])['valid'] is True

    # 6. Tampered work-record entries.jsonl (WorkRecordIntegrityError) with a staged governance event
    #    raises on normal rollback, but rollback --force skips the tampered project and still flushes healthy siblings.
    lib_tamper_gov = Library(tmp_path / 'tamper_pending_gov')
    c_gov = lib_tamper_gov.create_course(term='Fall 2028', title='Textual Criticism')
    proj_bad_g = lib_tamper_gov.create_project(title='Tampered Gov Project', course_id=c_gov['id'])
    proj_good_g = lib_tamper_gov.create_project(title='Healthy Gov Project', course_id=c_gov['id'])
    _seed_events(lib_tamper_gov, [
        {'id': 'use_tg_pre', 'kind': 'inspected', 'title': 'Source Two', 'project': 'textual-legacy'},
    ])
    p_tg = lib_tamper_gov.propose_usage_migration()
    lib_tamper_gov.apply_usage_migration(p_tg['plan_relative_path'], confirm=True)

    gov_projects_path = lib_tamper_gov.state / PROJECTS_STORE_FILENAME
    gov_store_raw = json.loads(gov_projects_path.read_text(encoding='utf-8'))
    for idx, pid in enumerate((proj_bad_g['id'], proj_good_g['id']), start=1):
        gov_store_raw['projects'][pid]['work_record_pending_event'] = {
            'entry_id': f'wre_tamper_gov_{idx:03d}',
            'entry_type': 'work_record_disabled',
            'producer': 'reading_room',
            'summary': f'Paused work record {idx}.',
            'details': {'enabled': False, 'retained': True},
            'target_updates': {'work_record_enabled': False, 'updated_at': '2026-12-02T10:00:00+00:00'},
        }
    gov_projects_path.write_text(json.dumps(gov_store_raw, indent=2) + '\n', encoding='utf-8')

    bad_gov_log = lib_tamper_gov.state / work_records.WORK_RECORDS_DIRNAME / proj_bad_g['id'] / 'entries.jsonl'
    bad_gov_rows = [json.loads(line) for line in bad_gov_log.read_text(encoding='utf-8').split('\n') if line.strip()]
    bad_gov_rows[0]['summary'] = 'Tampered governance log breaking hash chain'
    bad_gov_log.write_text('\n'.join(json.dumps(r) for r in bad_gov_rows) + '\n', encoding='utf-8')

    with pytest.raises(WorkRecordIntegrityError):
        lib_tamper_gov.rollback_usage_migration(force=False)

    rb_tg = lib_tamper_gov.rollback_usage_migration(force=True)
    assert rb_tg['rolled_back'] is True
    assert lib_tamper_gov.usage_migration_status()['events']['unmigrated'] == 1
    good_gov_entries = lib_tamper_gov.project_work_record(proj_good_g['id'])['entries']
    assert any(e['entry_id'] == 'wre_tamper_gov_002' for e in good_gov_entries)
    assert lib_tamper_gov.verify_work_record(proj_good_g['id'])['valid'] is True


def test_dot_segment_id_traversal_and_plan_path_resolution_guards(tmp_path):
    """Dot/dot-dot IDs cannot escape backups/ and dot/reserved plan paths raise ValueError instead of IndexError or misresolution."""
    import book_library.usage_migration as um

    # 1. Craft real pre-migration state + decoy manifest/usage directly inside usage-migrations/ and backups/.
    lib = Library(tmp_path / 'dot_escape')
    _seed_events(lib, [
        {'id': 'u_orig', 'kind': 'inspected', 'title': 'Original Work', 'project': 'legacy-alpha'},
    ])
    prop = lib.propose_usage_migration()
    applied = lib.apply_usage_migration(prop['plan_relative_path'], confirm=True)
    assert applied['applied'] is True
    live_usage_after_apply = (lib.state / USAGE_FILENAME).read_bytes()
    real_bak_id = applied['backup_id']
    mig_dir = lib.state / MIGRATIONS_DIRNAME
    backups_dir = mig_dir / BACKUPS_DIRNAME
    real_manifest = json.loads((backups_dir / real_bak_id / 'manifest.json').read_text(encoding='utf-8'))

    decoy_usage = b'{"id":"decoy","kind":"inspected","title":"Decoy"}\n'
    decoy_usage_info = {
        'existed': True,
        'sha256': hashlib.sha256(decoy_usage).hexdigest(),
        'size': len(decoy_usage),
    }
    no_projects_info = {'existed': False, 'sha256': None, 'size': 0}

    # 1a. Decoy manifest in usage-migrations/ with backup_id=".." + history.jsonl pointing to ".." must fail closed.
    (mig_dir / USAGE_FILENAME).write_bytes(decoy_usage)
    decoy_parent_manifest = {
        **real_manifest,
        'backup_id': '..',
        'files': {USAGE_FILENAME: decoy_usage_info, PROJECTS_STORE_FILENAME: no_projects_info},
    }
    (mig_dir / 'manifest.json').write_text(json.dumps(decoy_parent_manifest, indent=2) + '\n', encoding='utf-8')
    history_path = mig_dir / HISTORY_FILENAME
    orig_history_bytes = history_path.read_bytes()
    escaped_history_entry = {
        **applied['receipt'],
        'backup_id': '..',
    }
    history_path.write_text(json.dumps(escaped_history_entry) + '\n', encoding='utf-8')
    with pytest.raises(ValueError, match='backup_id is invalid'):
        lib.rollback_usage_migration(force=True)
    assert (lib.state / USAGE_FILENAME).read_bytes() == live_usage_after_apply
    history_path.write_bytes(orig_history_bytes)

    # 1b. Decoy .pending-rollback.json with backup_id=".." must be rejected by recovery without modifying live usage.jsonl.
    pending_rb_path = mig_dir / PENDING_ROLLBACK_FILENAME
    live_usage_info = {
        'existed': True,
        'sha256': hashlib.sha256(live_usage_after_apply).hexdigest(),
        'size': len(live_usage_after_apply),
    }
    pending_rb_payload = {
        'schema_version': real_manifest['schema_version'],
        'backup_id': '..',
        'created_at': real_manifest['created_at'],
        'expected_restored_files': {
            USAGE_FILENAME: decoy_usage_info,
            PROJECTS_STORE_FILENAME: no_projects_info,
        },
        'live_before_files': {
            USAGE_FILENAME: live_usage_info,
            PROJECTS_STORE_FILENAME: real_manifest['post_apply_files'][PROJECTS_STORE_FILENAME],
        },
        'pending_receipt': {
            'receipt_id': 'receipt_decoy_rb',
            'action': 'rollback',
            'migration_id': real_manifest['migration_id'],
            'backup_id': '..',
            'plan_sha256': real_manifest['plan_sha256'],
        },
    }
    pending_rb_path.write_text(json.dumps(pending_rb_payload, indent=2) + '\n', encoding='utf-8')
    with pytest.raises(ValueError, match='invalid backup_id'):
        lib.rollback_usage_migration(force=True)
    assert (lib.state / USAGE_FILENAME).read_bytes() == live_usage_after_apply
    pending_rb_path.unlink()

    # 1c. Decoy backups/manifest.json with backup_id="." must be rejected by explicit rollback and _load_and_verify_backup.
    (backups_dir / USAGE_FILENAME).write_bytes(decoy_usage)
    decoy_dot_manifest = {
        **real_manifest,
        'backup_id': '.',
        'files': {USAGE_FILENAME: decoy_usage_info, PROJECTS_STORE_FILENAME: no_projects_info},
    }
    (backups_dir / 'manifest.json').write_text(json.dumps(decoy_dot_manifest, indent=2) + '\n', encoding='utf-8')
    for bad_id in ('.', '..', 'a..b', '.hidden', ' bak_001', 'bak_001 '):
        with pytest.raises(ValueError, match='Invalid backup identifier'):
            lib.rollback_usage_migration(backup_id=bad_id, force=True)
        with pytest.raises(ValueError, match='Invalid backup identifier'):
            um._load_and_verify_backup(lib, bad_id)
    assert (lib.state / USAGE_FILENAME).read_bytes() == live_usage_after_apply

    # 1d. Manifest/history prior_active_backup_id and migration_id reject dot/dot-dot IDs.
    for bad_id in ('.', '..', 'a..b', '.hidden'):
        with pytest.raises(ValueError, match='migration_id is invalid'):
            um._validate_backup_manifest({**real_manifest, 'migration_id': bad_id}, expected_backup_id=real_bak_id)
        with pytest.raises(ValueError, match='prior_active_backup_id is invalid'):
            um._validate_backup_manifest(
                {**real_manifest, 'prior_active_backup_id': bad_id},
                expected_backup_id=real_bak_id,
            )
        with pytest.raises(ValueError, match='prior_active_backup_id is invalid'):
            um._validate_history_entry(
                {**applied['receipt'], 'prior_active_backup_id': bad_id},
                label='Test history',
            )
        with pytest.raises(ValueError, match='migration_id is invalid'):
            um._validate_history_entry(
                {**applied['receipt'], 'migration_id': bad_id},
                label='Test history',
            )

    # 1e. Plan document migration_id rejects ".", "..", "a..b", and ".hidden".
    lib_plan = Library(tmp_path / 'bad_plan_id')
    _seed_events(lib_plan, [
        {'id': 'u_p1', 'kind': 'inspected', 'title': 'Plan Check', 'project': 'legacy-beta'},
    ])
    p_good = lib_plan.propose_usage_migration()
    raw_plan = json.loads(Path(p_good['plan_path']).read_text(encoding='utf-8'))
    for idx, bad_mig_id in enumerate(('.', '..', 'a..b', '.hidden')):
        bad_plan_path = lib_plan.state / MIGRATIONS_DIRNAME / f'bad-mig-{idx}.json'
        bad_plan_path.write_text(json.dumps({**raw_plan, 'migration_id': bad_mig_id}, indent=2) + '\n', encoding='utf-8')
        with pytest.raises(ValueError, match='Invalid migration identifier'):
            lib_plan.validate_usage_migration(f'{MIGRATIONS_DIRNAME}/bad-mig-{idx}.json')

    # 2. _resolve_plan_path rejects ".", "./", "usage-migrations/.", reserved directory names, and "a..b"
    #    with ValueError (never IndexError, never silently creating usage-migrations-plan.json).
    bad_plan_inputs = (
        '.',
        './',
        './/.',
        '..',
        '../plan.json',
        'usage-migrations/.',
        'usage-migrations/./plan.json',
        '.library/usage-migrations/.',
        'usage-migrations',
        'usage-migrations/',
        '.library',
        '.library/',
        'backups',
        'a..b',
        '.hidden',
        'valid-id/',
    )
    for bad_input in bad_plan_inputs:
        with pytest.raises(ValueError):
            lib_plan.propose_usage_migration(out=bad_input)
        with pytest.raises(ValueError):
            lib_plan.validate_usage_migration(bad_input)
        with pytest.raises(ValueError):
            lib_plan.apply_usage_migration(bad_input, confirm=True)

    assert not (lib_plan.state / MIGRATIONS_DIRNAME / 'usage-migrations-plan.json').exists()
    assert not (lib_plan.state / MIGRATIONS_DIRNAME / 'backups-plan.json').exists()

    # Positive control: valid bare migration ID and relative path continue to resolve cleanly.
    good_out = lib_plan.propose_usage_migration(out='mig_safe_01')
    assert good_out['plan_relative_path'] == f'{MIGRATIONS_DIRNAME}/mig_safe_01-plan.json'
    assert lib_plan.validate_usage_migration('mig_safe_01')['valid'] is True


def test_deep_json_recursion_error_markdown_escaping_and_root_safe_permission_errors(tmp_path, monkeypatch):
    """Deeply nested JSON maps to ValueError across Python 3.12-3.15, review Markdown escapes untrusted punctuation, and PermissionError handling runs root-safely."""
    import book_library.usage_migration as um
    from book_library.ai_policy import MAX_JSON_DEPTH

    depth = max(sys.getrecursionlimit() * 10, 10_000)
    deep_json = '[' * depth + ']' * depth
    moderate_over_depth = MAX_JSON_DEPTH + 10
    over_depth_obj = '{"a":' * moderate_over_depth + '0' + '}' * moderate_over_depth
    depth_err_re = r'excessively nested JSON|maximum JSON nesting depth'

    # 1a. Real deeply nested JSON (both pathologically deep arrays and MAX_JSON_DEPTH+10 objects)
    #     in plan, rules, history.jsonl, projects.json, and usage.jsonl raises ValueError (never RecursionError)
    #     regardless of whether CPython's json.loads parses recursively (3.12) or iteratively (3.15).
    lib = Library(tmp_path / 'deep_json')
    _seed_events(lib, [
        {'id': 'u_d1', 'kind': 'inspected', 'title': 'Work 1', 'project': 'legacy-depth'},
    ])
    mig_dir = lib.state / MIGRATIONS_DIRNAME
    mig_dir.mkdir(parents=True, exist_ok=True)
    for payload_idx, payload in enumerate((deep_json, over_depth_obj)):
        deep_plan = mig_dir / f'deep-plan-{payload_idx}.json'
        deep_plan.write_text(payload, encoding='utf-8')
        with pytest.raises(ValueError, match=depth_err_re):
            lib.validate_usage_migration(f'{MIGRATIONS_DIRNAME}/deep-plan-{payload_idx}.json')
        with pytest.raises(ValueError, match=depth_err_re):
            lib.apply_usage_migration(f'{MIGRATIONS_DIRNAME}/deep-plan-{payload_idx}.json', confirm=True)
        deep_plan.unlink()

        deep_rules = tmp_path / f'deep-rules-{payload_idx}.json'
        deep_rules.write_text(payload, encoding='utf-8')
        with pytest.raises(ValueError, match=depth_err_re):
            lib.propose_usage_migration(rules_path=deep_rules)

        deep_history = mig_dir / HISTORY_FILENAME
        deep_history.write_text(payload + '\n', encoding='utf-8')
        with pytest.raises(ValueError, match=depth_err_re):
            lib.usage_migration_status()
        deep_history.unlink()

        (lib.state / PROJECTS_STORE_FILENAME).write_text(payload, encoding='utf-8')
        with pytest.raises(ValueError, match=depth_err_re):
            lib.usage_migration_status()
        (lib.state / PROJECTS_STORE_FILENAME).unlink()

        orig_usage = (lib.state / USAGE_FILENAME).read_bytes()
        (lib.state / USAGE_FILENAME).write_text(payload + '\n', encoding='utf-8')
        with pytest.raises(ValueError, match=depth_err_re):
            lib.usage_migration_status()
        (lib.state / USAGE_FILENAME).write_bytes(orig_usage)

    # 1b. Deterministically verify RecursionError -> ValueError mapping across all 5 JSON loaders
    #     even on runtimes where json.loads never hits Python's recursion limit.
    rec_plan = mig_dir / 'rec-plan.json'
    rec_plan.write_text('{}\n', encoding='utf-8')
    rec_rules = tmp_path / 'rec-rules.json'
    rec_rules.write_text('{}\n', encoding='utf-8')
    real_json_loads = um.json.loads

    def raise_recursion_error(*args, **kwargs):
        raise RecursionError('simulated parser stack overflow')

    monkeypatch.setattr(um.json, 'loads', raise_recursion_error)
    try:
        with pytest.raises(ValueError, match='excessively nested JSON'):
            lib.validate_usage_migration(f'{MIGRATIONS_DIRNAME}/rec-plan.json')
        with pytest.raises(ValueError, match='excessively nested JSON'):
            lib.apply_usage_migration(f'{MIGRATIONS_DIRNAME}/rec-plan.json', confirm=True)
        with pytest.raises(ValueError, match='excessively nested JSON'):
            lib.propose_usage_migration(rules_path=rec_rules)

        rec_history = mig_dir / HISTORY_FILENAME
        rec_history.write_text('{}\n', encoding='utf-8')
        with pytest.raises(ValueError, match='excessively nested JSON'):
            lib.usage_migration_status()
        rec_history.unlink()

        (lib.state / PROJECTS_STORE_FILENAME).write_text('{}\n', encoding='utf-8')
        with pytest.raises(ValueError, match='excessively nested JSON'):
            lib.usage_migration_status()
        (lib.state / PROJECTS_STORE_FILENAME).unlink()

        with pytest.raises(ValueError, match='excessively nested JSON'):
            lib.usage_migration_status()
    finally:
        monkeypatch.setattr(um.json, 'loads', real_json_loads)
    rec_plan.unlink()

    # 2. Review Markdown escapes untrusted inline Markdown punctuation and safely fences backticks.
    lib_md = Library(tmp_path / 'md_escape')
    tricky_label = 'scratch `ticks` [click](https://example.invalid)'
    _seed_events(lib_md, [
        {'id': 'u_md1', 'kind': 'inspected', 'title': 'MD Source 1', 'project': 'notes:2026-04-04'},
        {'id': 'u_md2', 'kind': 'inspected', 'title': 'MD Source 2', 'project': tricky_label},
    ])
    md_prop = lib_md.propose_usage_migration(
        rules={'series_aliases': {'notes': 'Series [Link](https://example.invalid) *Star*'}},
    )
    md_text = Path(md_prop['review_markdown_path']).read_text(encoding='utf-8')
    assert f'``{tricky_label}``' in md_text
    assert 'Series \\[Link\\]\\(https://example.invalid\\) \\*Star\\*' in md_text
    assert '[Link](https://example.invalid)' not in md_text

    # 3. Root-safe deterministic PermissionError injection (runs even under UID 0) with explicit fault flags and path redaction.
    lib_perm = Library(tmp_path / 'root_safe_perm')
    _seed_events(lib_perm, [
        {'id': 'u_p1', 'kind': 'inspected', 'title': 'Perm Source', 'project': 'perm-group'},
    ])
    p_perm = lib_perm.propose_usage_migration()
    a_perm = lib_perm.apply_usage_migration(p_perm['plan_relative_path'], confirm=True)
    bak_id = a_perm['backup_id']
    bak_manifest_path = lib_perm.state / MIGRATIONS_DIRNAME / BACKUPS_DIRNAME / bak_id / 'manifest.json'
    target_dir = tmp_path / 'perm_target_dir'
    target_dir.mkdir()
    target_file = target_dir / 'item.json'
    target_file.write_text('{}\n', encoding='utf-8')

    real_lstat = os.lstat
    real_scandir = os.scandir
    real_open = os.open

    # 3a. PermissionError on os.lstat for an individual backup manifest degrades to valid=False in status.
    lstat_hits = {'count': 0}

    def fail_lstat_eacces(path, *args, **kwargs):
        if Path(path) in (bak_manifest_path, target_file):
            lstat_hits['count'] += 1
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(path))
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(um.os, 'lstat', fail_lstat_eacces)
    st_perm = lib_perm.usage_migration_status()
    assert lstat_hits['count'] >= 1
    assert {b['backup_id']: b for b in st_perm['backups']}[bak_id] == {'backup_id': bak_id, 'valid': False}
    with pytest.raises(ValueError, match='cannot be accessed safely') as lstat_exc:
        um._lstat_optional(target_file, label='Target file')
    assert str(tmp_path) not in str(lstat_exc.value)
    monkeypatch.setattr(um.os, 'lstat', real_lstat)

    # 3b. PermissionError on os.scandir and os.open map cleanly without leaking host paths.
    scandir_hits = {'count': 0}

    def fail_scandir_eacces(path, *args, **kwargs):
        if Path(path) == target_dir:
            scandir_hits['count'] += 1
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(path))
        return real_scandir(path, *args, **kwargs)

    monkeypatch.setattr(um.os, 'scandir', fail_scandir_eacces)
    with pytest.raises(ValueError, match='cannot be listed safely') as scan_exc:
        um._scandir_sorted(target_dir, label='Target directory')
    assert scandir_hits['count'] == 1
    assert str(tmp_path) not in str(scan_exc.value)
    monkeypatch.setattr(um.os, 'scandir', real_scandir)

    open_hits = {'count': 0}

    def fail_open_eacces(path, flags, *args, **kwargs):
        if Path(path) in (target_dir, target_file):
            open_hits['count'] += 1
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(path))
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(um.os, 'open', fail_open_eacces)
    with pytest.raises(PermissionError) as read_perm_exc:
        um._read_regular_bytes_nofollow(target_file, label='Target file')
    assert str(tmp_path) not in str(read_perm_exc.value)
    with pytest.raises(PermissionError) as fsync_perm_exc:
        um._fsync_dir(target_dir)
    assert str(tmp_path) not in str(fsync_perm_exc.value)
    assert open_hits['count'] == 2
    monkeypatch.setattr(um.os, 'open', real_open)


def test_author_only_cli_json_depth_and_retention_pending_delete_interop(tmp_path, monkeypatch, capsys):
    """Migration CLI commands enforce author-only governance, honor JSON depth limits and PolicyConfigurationError, and flush pending work-record deletions while preserving retention metadata."""
    from book_library import work_records
    from book_library.ai_policy import MAX_JSON_DEPTH, PolicyConfigurationError
    from book_library.storage import writer

    # 1. Every usage migrate-* CLI command is refused in Agent CLI sessions (both env var and --agent-name)
    #    BEFORE creating or mutating any files.
    lib = Library(tmp_path / 'agent_gate')
    _seed_events(lib, [
        {'id': 'u_ag1', 'kind': 'inspected', 'title': 'Source A', 'project': 'legacy-seminar'},
    ])
    prop = lib.propose_usage_migration()
    usage_before = (lib.state / USAGE_FILENAME).read_bytes()
    mig_dir = lib.state / MIGRATIONS_DIRNAME
    mig_files_before = sorted(p.name for p in mig_dir.iterdir())

    def _run_cli_error(argv: list[str], *, env_agent: str | None = None) -> dict:
        if env_agent is not None:
            monkeypatch.setenv('LIBRARY_AGENT_NAME', env_agent)
        else:
            monkeypatch.delenv('LIBRARY_AGENT_NAME', raising=False)
        monkeypatch.setattr(sys, 'argv', ['library', '--root', str(lib.root), *argv, '--json'])
        rc = main()
        captured = capsys.readouterr()
        assert rc == 1
        assert captured.out == ''
        return json.loads(captured.err)

    agent_blocked_commands = [
        ['usage', 'migrate-status'],
        ['usage', 'migrate-propose', '--out', 'agent-blocked.json'],
        ['usage', 'migrate-validate', '--plan', prop['plan_relative_path']],
        ['usage', 'migrate-apply', '--plan', prop['plan_relative_path'], '--confirm'],
        ['usage', 'migrate-rollback', '--force'],
    ]
    for argv in agent_blocked_commands:
        err_env = _run_cli_error(argv, env_agent='Codex')
        assert err_env['code'] == 'policy_refused'
        assert err_env['policy_refusal']['rule'] == 'author_only_governance'

        err_flag = _run_cli_error([*argv, '--agent-name', 'Codex'], env_agent=None)
        assert err_flag['code'] == 'policy_refused'
        assert err_flag['policy_refusal']['rule'] == 'author_only_governance'

    monkeypatch.delenv('LIBRARY_AGENT_NAME', raising=False)
    assert (lib.state / USAGE_FILENAME).read_bytes() == usage_before
    assert not (lib.state / PROJECTS_STORE_FILENAME).exists()
    assert sorted(p.name for p in mig_dir.iterdir()) == mig_files_before

    # 2. JSON nesting deeper than MAX_JSON_DEPTH (well below Python's recursion limit) raises
    #    PolicyConfigurationError and maps to policy_state_error in CLI --json output.
    over_depth = MAX_JSON_DEPTH + 5
    over_nested_json = '[' * over_depth + ']' * over_depth
    assert isinstance(json.loads(over_nested_json), list)

    over_plan = mig_dir / 'over-depth-plan.json'
    over_plan.write_text(over_nested_json, encoding='utf-8')
    with pytest.raises(PolicyConfigurationError, match='maximum JSON nesting depth'):
        lib.validate_usage_migration(f'{MIGRATIONS_DIRNAME}/over-depth-plan.json')
    err_depth = _run_cli_error(['usage', 'migrate-validate', '--plan', f'{MIGRATIONS_DIRNAME}/over-depth-plan.json'])
    assert err_depth['code'] == 'policy_state_error'
    over_plan.unlink()

    over_rules = tmp_path / 'over-depth-rules.json'
    over_rules.write_text(over_nested_json, encoding='utf-8')
    with pytest.raises(PolicyConfigurationError, match='maximum JSON nesting depth'):
        lib.propose_usage_migration(rules_path=over_rules)

    # Corrupt projects.json raises PolicyConfigurationError on status and non-forced rollback,
    # while rollback --force still rescues cleanly.
    applied_ok = lib.apply_usage_migration(prop['plan_relative_path'], confirm=True)
    assert applied_ok['applied'] is True
    (lib.state / PROJECTS_STORE_FILENAME).write_text('{"schema_version": 999, "courses": {}, "series": {}, "projects": {}}\n', encoding='utf-8')
    with pytest.raises(PolicyConfigurationError):
        lib.usage_migration_status()
    with pytest.raises(PolicyConfigurationError):
        lib.rollback_usage_migration(force=False)
    err_store = _run_cli_error(['usage', 'migrate-status'])
    assert err_store['code'] == 'policy_state_error'
    rescued = lib.rollback_usage_migration(force=True)
    assert rescued['rolled_back'] is True

    # 3. Retention dates, work_record_generation, and staged work_record_pending_delete interop.
    lib_ret = Library(tmp_path / 'retention_delete')
    course = lib_ret.create_course(
        term='Spring 2029',
        title='Archival Seminar',
        retain_until='2029-06-30',
    )
    proj_keep = lib_ret.create_project(
        title='Kept Project',
        course_id=course['id'],
        retain_until='2028-12-31',
    )
    proj_del = lib_ret.create_project(
        title='Pending Delete Project',
        course_id=course['id'],
    )
    del_log = lib_ret.state / work_records.WORK_RECORDS_DIRNAME / proj_del['id'] / 'entries.jsonl'
    keep_log = lib_ret.state / work_records.WORK_RECORDS_DIRNAME / proj_keep['id'] / 'entries.jsonl'
    assert del_log.is_file() and keep_log.is_file()

    # Stage an interrupted work_record_pending_delete + stale pending activity on proj_del.
    with writer(lib_ret.state):
        work_records.stage_pending_activity_locked(
            lib_ret,
            kind='usage',
            project_id=proj_del['id'],
            entry_id='wre_stale_del_001',
            primary_key={'usage_id': 'u_stale_del'},
            prepared={
                'actor': {'kind': 'user', 'id': 'local_user', 'name': 'Author'},
                'entry_type': 'usage_recorded',
                'category': 'author_work',
                'summary': 'Stale activity on deleted work record.',
                'details': {},
                'producer': 'reading_room',
                'attestation': 'system_recorded',
            },
        )
    pending_del_act = work_records.pending_activities_path(lib_ret, proj_del['id'])
    assert pending_del_act.is_file()

    projects_path = lib_ret.state / PROJECTS_STORE_FILENAME
    store_raw = json.loads(projects_path.read_text(encoding='utf-8'))
    store_raw['projects'][proj_del['id']]['work_record_pending_delete'] = {
        'target_generation': 1,
        'expected_chain': None,
    }
    projects_path.write_text(json.dumps(store_raw, indent=2) + '\n', encoding='utf-8')

    _seed_events(lib_ret, [
        {'id': 'u_ret1', 'kind': 'inspected', 'title': 'Archive Text', 'project': 'course-paper-draft'},
    ])
    p_ret = lib_ret.propose_usage_migration()
    plan_doc = json.loads(Path(p_ret['plan_path']).read_text(encoding='utf-8'))
    plan_doc['mappings'][0]['target'] = {
        'parent_type': 'course',
        'course_id': course['id'],
        'project_title': 'Migrated Course Paper',
    }
    Path(p_ret['plan_path']).write_text(json.dumps(plan_doc, indent=2) + '\n', encoding='utf-8')

    applied_ret = lib_ret.apply_usage_migration(p_ret['plan_relative_path'], confirm=True)
    assert applied_ret['applied'] is True

    # Staged pending delete was completed before snapshotting; retention and generation preserved.
    assert not del_log.exists()
    assert not pending_del_act.exists()
    live_after = json.loads(projects_path.read_text(encoding='utf-8'))
    assert live_after['projects'][proj_del['id']]['work_record_pending_delete'] is None
    assert live_after['projects'][proj_del['id']]['work_record_generation'] == 1
    assert live_after['courses'][course['id']]['retain_until'] == '2029-06-30'
    assert live_after['projects'][proj_keep['id']]['retain_until'] == '2028-12-31'

    backup_projects = json.loads(
        (lib_ret.state / MIGRATIONS_DIRNAME / BACKUPS_DIRNAME / applied_ret['backup_id'] / PROJECTS_STORE_FILENAME).read_text(encoding='utf-8')
    )
    assert backup_projects['projects'][proj_del['id']]['work_record_pending_delete'] is None
    assert backup_projects['projects'][proj_del['id']]['work_record_generation'] == 1

    created_pid = applied_ret['receipt']['created_project_ids'][0]
    created_raw = live_after['projects'][created_pid]
    assert created_raw['retain_until'] is None
    assert isinstance(created_raw['ai_policy_restrictions'], dict)
    assert created_raw['ai_policy_restrictions']['forbid_all_ai'] is False
    assert created_raw['ai_policy_overrides'] == []
    created_dec = lib_ret.project(created_pid)
    assert created_dec['effective_retain_until'] == '2029-06-30'

    # Post-migration staged pending delete on proj_keep flushes cleanly during rollback check,
    # refuses non-forced rollback due to divergence, and allows forced rollback.
    live_after['projects'][proj_keep['id']]['work_record_pending_delete'] = {
        'target_generation': 1,
        'expected_chain': None,
    }
    projects_path.write_text(json.dumps(live_after, indent=2) + '\n', encoding='utf-8')

    with pytest.raises(ValueError, match='Pass --force'):
        lib_ret.rollback_usage_migration(force=False)
    assert not keep_log.exists()
    after_flush = json.loads(projects_path.read_text(encoding='utf-8'))
    assert after_flush['projects'][proj_keep['id']]['work_record_pending_delete'] is None
    assert after_flush['projects'][proj_keep['id']]['work_record_generation'] == 1

    rb_ret = lib_ret.rollback_usage_migration(force=True)
    assert rb_ret['rolled_back'] is True


def test_rollback_generation_monotonicity_orphan_guard_and_write_path_recovery(tmp_path, monkeypatch):
    """Forced rollback preserves monotonic work_record_generation, ordinary rollback guards migration-created work records, and ordinary writes recover interrupted migrations."""
    import book_library.usage_migration as um
    from book_library.work_record import Actor

    # 1. Forced rollback preserves work_record_generation monotonically so retrying a pre-deletion
    #    tracked usage event never resurrects a confirmed deleted work record.
    lib_gen = Library(tmp_path / 'monotonic_gen')
    c_gen = lib_gen.create_course(term='Fall 2027', title='Ethics')
    p_gen = lib_gen.create_project(title='Tracked Essay', course_id=c_gen['id'])
    tracked_event = {
        'kind': 'inspected',
        'title': 'Primary Source',
        'evidence': 'Initial tracked use.',
        'project_id': p_gen['id'],
        'request_id': 'req_monotonic_001',
    }
    first_use = lib_gen.record_usage(tracked_event)
    assert first_use.get('work_record_entry') is not None
    _seed_events(lib_gen, [
        {'id': 'u_leg_gen', 'kind': 'inspected', 'title': 'Legacy Note', 'project': 'old-seminar'},
    ])
    prop_gen = lib_gen.propose_usage_migration()
    app_gen = lib_gen.apply_usage_migration(prop_gen['plan_relative_path'], confirm=True)
    assert app_gen['applied'] is True

    # Confirm work-record deletion on p_gen -> increments work_record_generation to 1.
    deleted = lib_gen.delete_work_record(
        p_gen['id'],
        confirm=True,
        confirm_project_id=p_gen['id'],
        acknowledge_retention_risk=True,
    )
    assert deleted['deleted'] is True
    store_before_rb = json.loads((lib_gen.state / PROJECTS_STORE_FILENAME).read_text(encoding='utf-8'))
    assert store_before_rb['projects'][p_gen['id']]['work_record_generation'] == 1

    # Forced rollback restores pre-migration usage.jsonl & projects.json while preserving work_record_generation == 1.
    rb_gen = lib_gen.rollback_usage_migration(force=True)
    assert rb_gen['rolled_back'] is True
    store_after_rb = json.loads((lib_gen.state / PROJECTS_STORE_FILENAME).read_text(encoding='utf-8'))
    assert store_after_rb['projects'][p_gen['id']]['work_record_generation'] == 1

    # Idempotent repeat rollback still returns already_rolled_back=True when generation was preserved.
    rb_gen_repeat = lib_gen.rollback_usage_migration()
    assert rb_gen_repeat['already_rolled_back'] is True

    # Retrying the original tracked usage request MUST NOT resurrect the deleted work-record entry.
    retried = lib_gen.record_usage(tracked_event)
    assert retried.get('duplicate') is True
    assert retried.get('work_record_entry') is None
    assert lib_gen.project_work_record(p_gen['id'])['entries'] == []
    assert not (lib_gen.state / 'work-records' / p_gen['id'] / 'entries.jsonl').exists()

    # 2. Ordinary rollback refuses to remove a migration-created project that has subsequent work-record activity.
    lib_orph = Library(tmp_path / 'orphan_guard')
    c_orph = lib_orph.create_course(term='Spring 2028', title='History')
    _seed_events(lib_orph, [
        {'id': 'u_o1', 'kind': 'inspected', 'title': 'Draft Source', 'project': 'course-draft-label'},
    ])
    prop_orph = lib_orph.propose_usage_migration()
    plan_orph = json.loads(Path(prop_orph['plan_path']).read_text(encoding='utf-8'))
    plan_orph['mappings'][0]['target'] = {
        'parent_type': 'course',
        'course_id': c_orph['id'],
        'project_title': 'Created Course Project',
    }
    Path(prop_orph['plan_path']).write_text(json.dumps(plan_orph, indent=2) + '\n', encoding='utf-8')
    app_orph = lib_orph.apply_usage_migration(prop_orph['plan_relative_path'], confirm=True)
    created_pid = app_orph['receipt']['created_project_ids'][0]

    # Positive control: pristine migration-created project (only opening work_record_enabled) rolls back cleanly.
    rb_pristine = lib_orph.rollback_usage_migration(force=False)
    assert rb_pristine['rolled_back'] is True

    # Re-apply and add a Manual AI entry on the created project (projects.json & usage.jsonl untouched).
    app_orph2 = lib_orph.apply_usage_migration(prop_orph['plan_relative_path'], confirm=True)
    created_pid2 = app_orph2['receipt']['created_project_ids'][0]
    lib_orph.add_manual_ai_entry(
        created_pid2,
        event_date='2026-04-02',
        tool='Assistant',
        description='Brainstormed outline questions.',
    )
    with pytest.raises(ValueError, match='subsequent work-record activity'):
        lib_orph.rollback_usage_migration(force=False)
    assert lib_orph.project(created_pid2)['id'] == created_pid2
    assert lib_orph.verify_work_record(created_pid2)['valid'] is True
    # Explicit --force still succeeds.
    assert lib_orph.rollback_usage_migration(force=True)['rolled_back'] is True

    # 3. Ordinary writes (record_usage, create_project, add_manual_ai_entry) recover an interrupted
    #    mid-apply crash before committing on top of split-brain state.
    real_atomic_bytes = um._atomic_bytes
    for label_suffix, trigger_fn in (
        (
            'via_usage',
            lambda lib_obj, _existing_pid: lib_obj.record_usage(
                {'kind': 'inspected', 'title': 'New Event', 'evidence': 'After crash'}
            ),
        ),
        (
            'via_project',
            lambda lib_obj, _existing_pid: lib_obj.create_project(title='Unrelated New Project'),
        ),
        (
            'via_work_record',
            lambda lib_obj, existing_pid: lib_obj.add_manual_ai_entry(
                existing_pid,
                event_date='2026-04-02',
                tool='Assistant',
                description='Work record write after crash.',
            ),
        ),
    ):
        lib_rec = Library(tmp_path / f'recover_{label_suffix}')
        c_rec = lib_rec.create_course(term='Fall 2028', title='Methods')
        existing_proj = lib_rec.create_project(title='Preexisting Project', course_id=c_rec['id'])
        _seed_events(lib_rec, [
            {'id': f'u_r_{label_suffix}', 'kind': 'used', 'project': 'harbor-journal:2026-04-01', 'evidence': 'E1'},
        ])
        p_rec = lib_rec.propose_usage_migration()

        def crash_before_usage(path: Path, data: bytes, _target=lib_rec.state / USAGE_FILENAME) -> None:
            if path == _target:
                raise BaseException('Simulated SIGKILL mid-apply')
            real_atomic_bytes(path, data)

        monkeypatch.setattr(um, '_atomic_bytes', crash_before_usage)
        with pytest.raises(BaseException, match='Simulated SIGKILL mid-apply'):
            lib_rec.apply_usage_migration(p_rec['plan_relative_path'], confirm=True)
        monkeypatch.setattr(um, '_atomic_bytes', real_atomic_bytes)

        # Split-brain state present: .pending-apply.json exists and projects.json contains orphaned project.
        assert (lib_rec.state / MIGRATIONS_DIRNAME / um.PENDING_APPLY_FILENAME).exists()
        assert len(lib_rec.list_projects()) == 2

        # Ordinary write triggers recovery FIRST: orphaned migration project reverted, marker cleared, new write succeeds.
        trigger_fn(lib_rec, existing_proj['id'])
        assert not (lib_rec.state / MIGRATIONS_DIRNAME / um.PENDING_APPLY_FILENAME).exists()
        project_titles = {p['title'] for p in lib_rec.list_projects()}
        assert 'Harbor Journal — 2026-04-01' not in project_titles
        assert 'Preexisting Project' in project_titles
        bak_dir = next((lib_rec.state / MIGRATIONS_DIRNAME / BACKUPS_DIRNAME).iterdir())
        assert json.loads((bak_dir / 'manifest.json').read_text(encoding='utf-8'))['status'] == 'failed_reverted'


def test_replay_verification_ancestry_rebuild_payload_status_ambiguity_unicode_size_quoting_and_nested_plans(
    tmp_path, monkeypatch
):
    """Covers replay decision verification, inactive backup ancestry rebuild, payload status checks, ambiguous titles, Unicode slugs, plan size cap, shell quoting, and nested plans."""
    import book_library.usage_migration as um

    # 4. Replay verification rejects partial restore + new legacy event instead of falsely reporting already_applied.
    lib_rep = Library(tmp_path / 'replay_check')
    _seed_events(lib_rep, [
        {'id': 'r1', 'kind': 'used', 'project': 'alpha-notes', 'evidence': 'E1'},
        {'id': 'r2', 'kind': 'used', 'project': 'beta-notes', 'evidence': 'E2'},
    ])
    p_rep = lib_rep.propose_usage_migration()
    app_rep = lib_rep.apply_usage_migration(p_rep['plan_relative_path'], confirm=True)
    assert app_rep['applied'] is True

    # Positive control: adding an unrelated new legacy event still recognizes Plan P as already applied.
    _seed_events(lib_rep, [
        {'id': 'r3_new', 'kind': 'used', 'project': 'gamma-new', 'evidence': 'E3'},
    ])
    assert lib_rep.validate_usage_migration(p_rep['plan_relative_path'])['already_applied'] is True
    assert lib_rep.apply_usage_migration(p_rep['plan_relative_path'], confirm=True)['already_applied'] is True

    # Partial restore (revert r1 back to unmigrated while r2 stays migrated and r3_new exists):
    # live_fp != expected_fp, yet r1 is unmigrated -> MUST NOT report already_applied.
    rows = [
        json.loads(line)
        for line in (lib_rep.state / USAGE_FILENAME).read_text(encoding='utf-8').split('\n')
        if line.strip()
    ]
    rows[0] = {'id': 'r1', 'kind': 'used', 'project': 'alpha-notes', 'evidence': 'E1'}
    (lib_rep.state / USAGE_FILENAME).write_text(
        '\n'.join(json.dumps(r) for r in rows) + '\n',
        encoding='utf-8',
    )
    with pytest.raises(ValueError, match='does not cover every legacy label|changed since this migration plan'):
        lib_rep.validate_usage_migration(p_rep['plan_relative_path'])
    with pytest.raises(ValueError, match='does not cover every legacy label|changed since this migration plan'):
        lib_rep.apply_usage_migration(p_rep['plan_relative_path'], confirm=True)

    # 5. Restoring an inactive backup reconstructs active migration ancestry via prior_active_backup_id.
    lib_anc = Library(tmp_path / 'ancestry_rebuild')
    _seed_events(lib_anc, [
        {'id': 'a1', 'kind': 'used', 'project': 'series-a:2026-01-01', 'evidence': 'EA'},
        {'id': 'b1', 'kind': 'used', 'project': '---', 'evidence': 'EB'},
    ])
    plan_a = lib_anc.propose_usage_migration(out='plan-a.json')
    app_a = lib_anc.apply_usage_migration(plan_a['plan_relative_path'], confirm=True)

    # Plan B revisits the unassigned event so B's backup equals A's exact post-apply state.
    plan_b = lib_anc.propose_usage_migration(out='plan-b.json', include_unassigned=True)
    plan_b_doc = json.loads(Path(plan_b['plan_path']).read_text(encoding='utf-8'))
    plan_b_doc['mappings'][0]['action'] = 'map'
    plan_b_doc['mappings'][0]['target'] = {'parent_type': 'standalone', 'project_title': 'Revisited Note'}
    Path(plan_b['plan_path']).write_text(json.dumps(plan_b_doc, indent=2) + '\n', encoding='utf-8')
    app_b = lib_anc.apply_usage_migration(plan_b['plan_relative_path'], confirm=True)

    # Force-restore A's backup (back to pre-A), then force-restore B's backup (restores post-A state!).
    assert lib_anc.rollback_usage_migration(app_a['backup_id'], force=True)['rolled_back'] is True
    assert lib_anc.rollback_usage_migration(app_b['backup_id'], force=True)['rolled_back'] is True

    # Plan A is recognized as active again, and default non-forced rollback selects app_a['backup_id'].
    assert lib_anc.validate_usage_migration(plan_a['plan_relative_path'])['already_applied'] is True
    default_rb = lib_anc.rollback_usage_migration()
    assert default_rb['rolled_back'] is True
    assert default_rb['backup_id'] == app_a['backup_id']

    # 6. usage_migration_status verifies backup payload SHA-256 digests, not only manifest.json.
    st_ok = lib_anc.usage_migration_status()
    by_bak_ok = {b['backup_id']: b for b in st_ok['backups']}
    assert by_bak_ok[app_a['backup_id']]['valid'] is True

    bak_usage_path = lib_anc.state / MIGRATIONS_DIRNAME / BACKUPS_DIRNAME / app_a['backup_id'] / USAGE_FILENAME
    orig_bak_usage = bak_usage_path.read_bytes()
    bak_usage_path.write_bytes(orig_bak_usage + b' ')
    by_bak_tampered = {b['backup_id']: b for b in lib_anc.usage_migration_status()['backups']}
    assert by_bak_tampered[app_a['backup_id']] == {'backup_id': app_a['backup_id'], 'valid': False}

    bak_usage_path.unlink()
    by_bak_missing = {b['backup_id']: b for b in lib_anc.usage_migration_status()['backups']}
    assert by_bak_missing[app_a['backup_id']] == {'backup_id': app_a['backup_id'], 'valid': False}
    bak_usage_path.write_bytes(orig_bak_usage)

    # 7. Ambiguous colliding active titles prefer unique exact match and flag unresolved collisions with candidate IDs.
    lib_amb = Library(tmp_path / 'ambiguous_titles')
    p_hyphen = lib_amb.create_project(title='Field-Notes')
    p_space = lib_amb.create_project(title='Field Notes')
    p_alpha_hyphen = lib_amb.create_project(title='Alpha-Track — 2026-04-01')
    p_alpha_dot = lib_amb.create_project(title='Alpha.Track — 2026-04-01')
    _seed_events(lib_amb, [
        {'id': 'amb1', 'kind': 'used', 'project': 'Field Notes', 'evidence': 'Exact space match'},
        {'id': 'amb2', 'kind': 'used', 'project': 'field_notes', 'evidence': 'Ambiguous underscore'},
        {'id': 'amb3', 'kind': 'used', 'project': 'alpha_track:2026-04-01', 'evidence': 'Ambiguous dated project'},
    ])
    prop_amb = lib_amb.propose_usage_migration()
    amb_plan = json.loads(Path(prop_amb['plan_path']).read_text(encoding='utf-8'))
    amb_by_label = {m['legacy_label']: m for m in amb_plan['mappings']}

    assert amb_by_label['Field Notes']['target']['project_id'] == p_space['id']
    assert amb_by_label['field_notes']['target']['project_id'] is None
    assert amb_by_label['field_notes']['confidence'] == 'needs_review'
    assert p_hyphen['id'] in amb_by_label['field_notes']['review_note']
    assert p_space['id'] in amb_by_label['field_notes']['review_note']

    assert amb_by_label['alpha_track:2026-04-01']['target']['parent_type'] == 'standalone'
    assert amb_by_label['alpha_track:2026-04-01']['target']['project_id'] is None
    assert amb_by_label['alpha_track:2026-04-01']['confidence'] == 'needs_review'
    assert p_alpha_hyphen['id'] in amb_by_label['alpha_track:2026-04-01']['review_note']
    assert p_alpha_dot['id'] in amb_by_label['alpha_track:2026-04-01']['review_note']

    # 8. Unicode letters/digits are retained for matching (CJK and accented Latin), while punctuation stays unusable.
    lib_uni = Library(tmp_path / 'unicode_labels')
    proj_cjk = lib_uni.create_project(title='研究')
    proj_fr = lib_uni.create_project(title='Études bibliques — 2026-04-05')
    _seed_events(lib_uni, [
        {'id': 'uni1', 'kind': 'used', 'project': '研究', 'evidence': 'CJK label'},
        {'id': 'uni2', 'kind': 'used', 'project': 'Études bibliques:2026-04-05', 'evidence': 'Accented dated label'},
        {'id': 'uni3', 'kind': 'used', 'project': '---!!!---', 'evidence': 'Punctuation only'},
    ])
    prop_uni = lib_uni.propose_usage_migration()
    uni_plan = json.loads(Path(prop_uni['plan_path']).read_text(encoding='utf-8'))
    uni_by_label = {m['legacy_label']: m for m in uni_plan['mappings']}
    assert uni_by_label['研究']['action'] == 'map'
    assert uni_by_label['研究']['target']['project_id'] == proj_cjk['id']
    assert uni_by_label['Études bibliques:2026-04-05']['action'] == 'map'
    assert uni_by_label['Études bibliques:2026-04-05']['target']['parent_type'] == 'standalone'
    assert uni_by_label['Études bibliques:2026-04-05']['target']['project_id'] == proj_fr['id']
    assert uni_by_label['Études bibliques:2026-04-05']['target']['project_title'] == 'Études bibliques — 2026-04-05'
    assert uni_by_label['---!!!---']['action'] == 'unassigned'

    # 9. MAX_PLAN_BYTES enforced before writing plan or review Markdown, and alternate_labels capped.
    lib_cap = Library(tmp_path / 'plan_size_cap')
    _seed_events(lib_cap, [
        {'id': f'cap_{i}', 'kind': 'used', 'project': 'shared-label', 'destination': f'alt-dest-{i}', 'evidence': 'E'}
        for i in range(25)
    ])
    cap_prop = lib_cap.propose_usage_migration(out='capped-alts.json')
    cap_plan = json.loads(Path(cap_prop['plan_path']).read_text(encoding='utf-8'))
    assert len(cap_plan['mappings'][0]['alternate_labels']) == um.MAX_ALTERNATE_LABELS

    monkeypatch.setattr(um, 'MAX_PLAN_BYTES', 256)
    with pytest.raises(ValueError, match='exceeds the maximum allowed size'):
        lib_cap.propose_usage_migration(out='oversized.json')
    monkeypatch.undo()
    assert not (lib_cap.state / MIGRATIONS_DIRNAME / 'oversized.json').exists()
    assert not (lib_cap.state / MIGRATIONS_DIRNAME / 'oversized-review.md').exists()

    # 10. Shell-quoted plan paths in review_instructions and Markdown Next steps, plus nested plan listing.
    lib_nest = Library(tmp_path / 'nested_and_quoted')
    _seed_events(lib_nest, [
        {'id': 'nq1', 'kind': 'used', 'project': 'notes-item', 'evidence': 'E1'},
    ])
    spaced_prop = lib_nest.propose_usage_migration(out='December review.json')
    spaced_plan = json.loads(Path(spaced_prop['plan_path']).read_text(encoding='utf-8'))
    spaced_md = Path(spaced_prop['review_markdown_path']).read_text(encoding='utf-8')
    assert "'usage-migrations/December review.json'" in spaced_plan['review_instructions']
    assert "'usage-migrations/December review.json'" in spaced_md

    nested_prop = lib_nest.propose_usage_migration(out='usage-migrations/reviews/sub/plan.json')
    assert nested_prop['plan_relative_path'] == 'usage-migrations/reviews/sub/plan.json'
    # Hidden files and symlinked files/dirs under nested folders are skipped cleanly.
    (lib_nest.state / MIGRATIONS_DIRNAME / 'reviews' / '.hidden.json').write_text('{}\n', encoding='utf-8')
    outside_json = tmp_path / 'outside.json'
    outside_json.write_text('{}\n', encoding='utf-8')
    os.symlink(outside_json, lib_nest.state / MIGRATIONS_DIRNAME / 'reviews' / 'linked.json')
    listed_plans = lib_nest.usage_migration_status()['plans']
    assert 'usage-migrations/December review.json' in listed_plans
    assert 'usage-migrations/reviews/sub/plan.json' in listed_plans
    assert 'usage-migrations/reviews/.hidden.json' not in listed_plans
    assert 'usage-migrations/reviews/linked.json' not in listed_plans

    # Overflowing float literal (1e309 -> inf) is rejected on JSON load before later serialization.
    overflow_plan = lib_nest.state / MIGRATIONS_DIRNAME / 'overflow.json'
    overflow_plan.write_text('{"schema_version": 1, "bad": 1e309}\n', encoding='utf-8')
    with pytest.raises(ValueError, match='non-finite'):
        lib_nest.validate_usage_migration('usage-migrations/overflow.json')


def _write_synthetic_epub(path: Path) -> Path:
    """Create a tiny synthetic one-chapter EPUB for writer-held activity tests."""
    import zipfile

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
            '<dc:title>Synthetic Study Manual</dc:title><dc:creator>A. Synthetic</dc:creator>'
            '</metadata><manifest>'
            '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
            '<item id="c1" href="ch1.xhtml" media-type="application/xhtml+xml"/>'
            '</manifest><spine><itemref idref="c1"/></spine></package>',
        )
        archive.writestr(
            'OEBPS/nav.xhtml',
            '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">'
            '<body><nav epub:type="toc"><ol>'
            '<li><a href="ch1.xhtml#ch1">Chapter One</a></li>'
            '</ol></nav></body></html>',
        )
        archive.writestr(
            'OEBPS/ch1.xhtml',
            '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops"><body>'
            '<h1 id="ch1">Chapter One</h1>'
            '<p>Careful synthetic prose provides a stable block for selections and annotations.</p>'
            '</body></html>',
        )
    return path


def test_pending_migration_recovery_runs_before_writer_held_activity_paths(tmp_path, monkeypatch):
    """Interrupted migration applies recover before writer-held annotation, selection, review, and work-record writes."""
    from book_library import usage_migration as um
    from book_library import work_records
    from book_library.projects import ProjectNotFoundError
    from book_library.storage import writer

    real_atomic_bytes = um._atomic_bytes

    def _setup_half_applied(name: str, *, save_review_draft: bool = False) -> dict:
        root = tmp_path / name
        epub_path = _write_synthetic_epub(root / 'synthetic_manual.epub')
        lib = seed(
            root,
            [{'title': 'Synthetic Study Manual', 'author': 'A. Synthetic', 'paths': [epub_path]}],
        )
        work_id = lib.books()[0]['id']
        unit_id = next(n['unit_id'] for n in lib.contents(work_id)['nodes'] if n.get('unit_id'))
        unit_blocks = lib.read_unit(unit_id)['blocks']
        body_block = next(b for b in unit_blocks if 'Careful synthetic prose' in b['text'])

        course = lib.create_course(term='Fall 2029', title='Methods Seminar')
        existing_proj = lib.create_project(title='Existing Seminar Essay', course_id=course['id'])
        assert existing_proj['work_record_enabled'] is True

        draft_ctx = None
        draft_version = None
        if save_review_draft:
            draft = lib.review_draft(work_id)
            draft_ctx = lib.review_context(work_id)
            lib.save_review_draft(
                work_id,
                {
                    'bibliography.publisher': {
                        'value': 'Synthetic Academic Press',
                        'evidence': 'Verified on synthetic title page.',
                        'verified': True,
                    },
                },
                revision=draft_ctx['revision'],
                expected_version=draft['version'],
            )
            draft_version = draft['version'] + 1

        _seed_events(lib, [
            {'id': 'u_half_1', 'kind': 'used', 'project': 'half-applied-topic', 'evidence': 'Seeded legacy event'},
        ])
        prop = lib.propose_usage_migration()
        plan_path = Path(prop['plan_path'])
        plan_doc = json.loads(plan_path.read_text(encoding='utf-8'))
        plan_doc['mappings'][0]['action'] = 'map'
        plan_doc['mappings'][0]['target'] = {
            'parent_type': 'course',
            'course_id': course['id'],
            'project_title': 'Half Applied Project',
        }
        plan_path.write_text(json.dumps(plan_doc, indent=2) + '\n', encoding='utf-8')

        def hard_crash_on_usage(path, data):
            if Path(path).name == USAGE_FILENAME:
                raise KeyboardInterrupt('simulated hard crash before usage.jsonl replace')
            return real_atomic_bytes(path, data)

        monkeypatch.setattr(um, '_atomic_bytes', hard_crash_on_usage)
        try:
            with pytest.raises(KeyboardInterrupt, match='simulated hard crash'):
                lib.apply_usage_migration(prop['plan_relative_path'], confirm=True)
        finally:
            monkeypatch.setattr(um, '_atomic_bytes', real_atomic_bytes)

        backups_root = lib.state / MIGRATIONS_DIRNAME / BACKUPS_DIRNAME
        bak_dir = next(backups_root.iterdir())
        manifest = json.loads((bak_dir / 'manifest.json').read_text(encoding='utf-8'))
        assert manifest['status'] == 'applying'
        pending_apply_path = lib.state / MIGRATIONS_DIRNAME / um.PENDING_APPLY_FILENAME
        assert pending_apply_path.is_file()
        mig_pid = manifest['pending_receipt']['created_project_ids'][0]
        live_projects = json.loads((lib.state / PROJECTS_STORE_FILENAME).read_text(encoding='utf-8'))
        assert mig_pid in live_projects['projects']
        return {
            'lib': lib,
            'work_id': work_id,
            'unit_id': unit_id,
            'block_id': body_block['id'],
            'existing_proj': existing_proj,
            'mig_pid': mig_pid,
            'bak_dir': bak_dir,
            'pending_apply_path': pending_apply_path,
            'draft_ctx': draft_ctx,
            'draft_version': draft_version,
        }

    def _assert_recovered(env: dict) -> None:
        assert not env['pending_apply_path'].exists()
        manifest = json.loads((env['bak_dir'] / 'manifest.json').read_text(encoding='utf-8'))
        assert manifest['status'] == 'failed_reverted'
        live_projects = json.loads((env['lib'].state / PROJECTS_STORE_FILENAME).read_text(encoding='utf-8'))
        assert env['mig_pid'] not in live_projects['projects']
        assert env['existing_proj']['id'] in live_projects['projects']
        entries = work_records.work_record_store(env['lib']).entries(env['mig_pid'])
        assert [e.entry_type for e in entries] == ['work_record_enabled']

    # 1. Library.annotate targeting the half-applied migration project recovers first and refuses cleanly.
    env_ann = _setup_half_applied('half_annotate_mig')
    with pytest.raises(ProjectNotFoundError):
        env_ann['lib'].annotate(
            env_ann['work_id'],
            {'field': 'notes', 'value': 'Should not attach to reverted project.', 'evidence': 'Check'},
            project_id=env_ann['mig_pid'],
        )
    _assert_recovered(env_ann)
    assert not (env_ann['lib'].state / 'curation.jsonl').exists()

    # 2. Library.annotate targeting a pre-existing project recovers first, then records normally.
    env_ann_ok = _setup_half_applied('half_annotate_existing')
    ann_res = env_ann_ok['lib'].annotate(
        env_ann_ok['work_id'],
        {'field': 'notes', 'value': 'Attached after pending migration recovery.', 'evidence': 'Check'},
        project_id=env_ann_ok['existing_proj']['id'],
    )
    _assert_recovered(env_ann_ok)
    assert ann_res['work_record_entry']['record_id'] == env_ann_ok['existing_proj']['id']

    # 3. Library.recover_annotation_request triggers pending migration recovery inside its writer lock.
    env_rec = _setup_half_applied('half_recover_ann')
    assert env_rec['lib'].recover_annotation_request(env_rec['work_id'], 'req-nonexistent-001') is None
    _assert_recovered(env_rec)

    # 4. Library.create_selection recovers first and rejects the reverted migration project.
    env_sel = _setup_half_applied('half_selection')
    with pytest.raises(ProjectNotFoundError):
        env_sel['lib'].create_selection(
            env_sel['unit_id'],
            [{'block_id': env_sel['block_id'], 'start': 0, 'end': 17}],
            project_id=env_sel['mig_pid'],
        )
    _assert_recovered(env_sel)
    assert not (env_sel['lib'].state / 'selections.jsonl').exists()

    # 5. Library.apply_review recovers first and rejects the reverted migration project without mutating curation.
    env_rev = _setup_half_applied('half_review', save_review_draft=True)
    with pytest.raises(ProjectNotFoundError):
        env_rev['lib'].apply_review(
            env_rev['work_id'],
            ['bibliography.publisher'],
            revision=env_rev['draft_ctx']['revision'],
            expected_version=env_rev['draft_version'],
            request_id='req-half-review-001',
            project_id=env_rev['mig_pid'],
            producer='reading_room_ui',
        )
    _assert_recovered(env_rev)
    assert not (env_rev['lib'].state / 'curation.jsonl').exists()

    # 6. Defense-in-depth: direct _writer_held=True calls into work_records preflight & record recover first.
    env_pre = _setup_half_applied('half_preflight_direct')
    with writer(env_pre['lib'].state):
        with pytest.raises(ProjectNotFoundError):
            work_records.preflight_project_activity(
                env_pre['lib'],
                env_pre['mig_pid'],
                _writer_held=True,
            )
    _assert_recovered(env_pre)

    env_act = _setup_half_applied('half_record_direct')
    with writer(env_act['lib'].state):
        with pytest.raises(ProjectNotFoundError):
            work_records.record_project_activity(
                env_act['lib'],
                env_act['mig_pid'],
                actor={'kind': 'user', 'id': 'local_user', 'name': 'Author'},
                entry_type='author_note',
                summary='Should recover before touching half-applied project.',
                entry_id='wre_direct_half_001',
                _writer_held=True,
                _idempotent=True,
            )
    _assert_recovered(env_act)


def test_duplicate_active_titles_create_new_record_instead_of_arbitrary_reuse(tmp_path):
    """When 2+ active Projects or Series share a title and the plan omits an explicit ID, apply creates one new record instead of picking arbitrarily by store order."""
    from book_library.storage import jsonl

    # 1. Duplicate active standalone Projects both titled "Field Notes".
    lib_proj = Library(tmp_path / 'dup_projects')
    p1 = lib_proj.create_project(title='Field Notes')
    p2 = lib_proj.create_project(title='Field Notes')
    _seed_events(lib_proj, [
        {'id': 'dp1', 'kind': 'used', 'project': 'Field Notes', 'evidence': 'E1'},
        {'id': 'dp2', 'kind': 'used', 'project': 'field_notes', 'evidence': 'E2'},
    ])
    prop_proj = lib_proj.propose_usage_migration()
    plan_proj = json.loads(Path(prop_proj['plan_path']).read_text(encoding='utf-8'))
    by_label = {m['legacy_label']: m for m in plan_proj['mappings']}
    for lbl in ('Field Notes', 'field_notes'):
        assert by_label[lbl]['target']['project_id'] is None
        assert by_label[lbl]['confidence'] == 'needs_review'
        assert p1['id'] in by_label[lbl]['review_note']
        assert p2['id'] in by_label[lbl]['review_note']

    applied_proj = lib_proj.apply_usage_migration(prop_proj['plan_relative_path'], confirm=True)
    assert applied_proj['applied'] is True
    proj_receipt = applied_proj['receipt']
    assert len(proj_receipt['created_project_ids']) == 1
    assert proj_receipt['reused_project_ids'] == []
    new_pid = proj_receipt['created_project_ids'][0]
    assert new_pid not in (p1['id'], p2['id'])
    migrated_events = jsonl(lib_proj.state / USAGE_FILENAME)
    assert {e['project_id'] for e in migrated_events} == {new_pid}

    # 2. Duplicate active standalone dated Projects both titled "Shared Track — 2026-04-01".
    lib_dated = Library(tmp_path / 'dup_dated_projects')
    d1 = lib_dated.create_project(title='Shared Track — 2026-04-01')
    d2 = lib_dated.create_project(title='Shared Track — 2026-04-01')
    _seed_events(lib_dated, [
        {'id': 'ds1', 'kind': 'used', 'project': 'shared_track:2026-04-01', 'evidence': 'E1'},
        {'id': 'ds2', 'kind': 'used', 'project': 'shared_track:2026-04-02', 'evidence': 'E2'},
    ])
    prop_dated = lib_dated.propose_usage_migration()
    plan_dated = json.loads(Path(prop_dated['plan_path']).read_text(encoding='utf-8'))
    dated_by_label = {m['legacy_label']: m for m in plan_dated['mappings']}
    assert dated_by_label['shared_track:2026-04-01']['target']['project_id'] is None
    assert dated_by_label['shared_track:2026-04-01']['confidence'] == 'needs_review'
    assert d1['id'] in dated_by_label['shared_track:2026-04-01']['review_note']
    assert d2['id'] in dated_by_label['shared_track:2026-04-01']['review_note']

    applied_dated = lib_dated.apply_usage_migration(prop_dated['plan_relative_path'], confirm=True)
    assert applied_dated['applied'] is True
    dated_receipt = applied_dated['receipt']
    assert dated_receipt['reused_project_ids'] == []
    assert len(dated_receipt['created_project_ids']) == 2
    assert set(dated_receipt['created_project_ids']).isdisjoint({d1['id'], d2['id']})
    store_after = json.loads((lib_dated.state / PROJECTS_STORE_FILENAME).read_text(encoding='utf-8'))
    assert 'series' not in store_after
    for pid in dated_receipt['created_project_ids']:
        assert store_after['projects'][pid]['course_id'] is None
        assert 'series_id' not in store_after['projects'][pid]

    # Conflicting capitalization under the same legacy series parent fails validation,
    # whereas distinct legacy series parents keep independent target identities.
    lib_val = Library(tmp_path / 'dup_standalone_val')
    _seed_events(lib_val, [
        {'id': 'dv1', 'kind': 'used', 'project': 'shared_track:session-a', 'evidence': 'E1'},
        {'id': 'dv2', 'kind': 'used', 'project': 'shared_track:session-b', 'evidence': 'E2'},
    ])
    prop_val = lib_val.propose_usage_migration()
    val_path = Path(prop_val['plan_path'])
    val_doc = json.loads(val_path.read_text(encoding='utf-8'))
    val_doc['mappings'][0]['target'] = {'parent_type': 'series', 'series_title': 'Shared Track', 'project_title': 'Session Alpha'}
    val_doc['mappings'][1]['target'] = {'parent_type': 'series', 'series_title': 'Shared Track', 'project_title': 'session alpha'}
    val_path.write_text(json.dumps(val_doc, indent=2) + '\n', encoding='utf-8')
    with pytest.raises(ValueError, match='Conflicting capitalization for new project title'):
        lib_val.validate_usage_migration(prop_val['plan_relative_path'])
    val_doc['mappings'][1]['target'] = {'parent_type': 'series', 'series_title': 'Other Track', 'project_title': 'session alpha'}
    val_path.write_text(json.dumps(val_doc, indent=2) + '\n', encoding='utf-8')
    assert lib_val.validate_usage_migration(prop_val['plan_relative_path'])['valid'] is True

    # 3. Duplicate active course-scoped Projects both titled "Reading Response".
    lib_course = Library(tmp_path / 'dup_course_projects')
    course = lib_course.create_course(term='Spring 2029', title='Textual Seminar')
    cp1 = lib_course.create_project(title='Reading Response', course_id=course['id'])
    cp2 = lib_course.create_project(title='Reading Response', course_id=course['id'])
    _seed_events(lib_course, [
        {'id': 'dc1', 'kind': 'used', 'project': 'resp-one', 'evidence': 'E1'},
        {'id': 'dc2', 'kind': 'used', 'project': 'resp-two', 'evidence': 'E2'},
    ])
    prop_course = lib_course.propose_usage_migration()
    course_plan_path = Path(prop_course['plan_path'])
    course_plan = json.loads(course_plan_path.read_text(encoding='utf-8'))
    for entry in course_plan['mappings']:
        entry['action'] = 'map'
        entry['target'] = {
            'parent_type': 'course',
            'course_id': course['id'],
            'project_title': 'Reading Response',
        }
    course_plan_path.write_text(json.dumps(course_plan, indent=2) + '\n', encoding='utf-8')
    applied_course = lib_course.apply_usage_migration(prop_course['plan_relative_path'], confirm=True)
    course_receipt = applied_course['receipt']
    assert len(course_receipt['created_project_ids']) == 1
    assert course_receipt['reused_project_ids'] == []
    new_cpid = course_receipt['created_project_ids'][0]
    assert new_cpid not in (cp1['id'], cp2['id'])
    assert {e['project_id'] for e in jsonl(lib_course.state / USAGE_FILENAME)} == {new_cpid}

    # 4. Positive control: strictly one active Project (even with archived duplicates) still reuses,
    #    and a legacy parent_type='series' target maps cleanly to a standalone Project.
    lib_uniq = Library(tmp_path / 'unique_active_reuse')
    p_uniq = lib_uniq.create_project(title='Solo Notes')
    p_arch = lib_uniq.create_project(title='Solo Notes')
    lib_uniq.archive_project(p_arch['id'])
    _seed_events(lib_uniq, [
        {'id': 'uq1', 'kind': 'used', 'project': 'solo-proj-legacy', 'evidence': 'E1'},
        {'id': 'uq2', 'kind': 'used', 'project': 'solo-ser-legacy', 'evidence': 'E2'},
    ])
    prop_uniq = lib_uniq.propose_usage_migration()
    uniq_plan_path = Path(prop_uniq['plan_path'])
    uniq_plan = json.loads(uniq_plan_path.read_text(encoding='utf-8'))
    uniq_by_label = {m['legacy_label']: m for m in uniq_plan['mappings']}
    uniq_by_label['solo-proj-legacy']['action'] = 'map'
    uniq_by_label['solo-proj-legacy']['target'] = {'parent_type': 'standalone', 'project_title': 'Solo Notes'}
    uniq_by_label['solo-ser-legacy']['action'] = 'map'
    uniq_by_label['solo-ser-legacy']['target'] = {
        'parent_type': 'series',
        'series_title': 'Solo Series',
        'project_title': 'Opening Talk',
    }
    uniq_plan_path.write_text(json.dumps(uniq_plan, indent=2) + '\n', encoding='utf-8')
    applied_uniq = lib_uniq.apply_usage_migration(prop_uniq['plan_relative_path'], confirm=True)
    uniq_receipt = applied_uniq['receipt']
    assert uniq_receipt['reused_project_ids'] == [p_uniq['id']]
    assert len(uniq_receipt['created_project_ids']) == 1
    created_from_legacy = lib_uniq.project(uniq_receipt['created_project_ids'][0])
    assert created_from_legacy['title'] == 'Opening Talk'
    assert created_from_legacy['parent_type'] is None


def test_long_titles_preserve_distinguishing_suffixes_and_never_merge_distinct_projects(tmp_path):
    """Long prefixes reserve room for date/subtitle suffixes, and any remaining post-truncation collisions are disambiguated and flagged for review."""
    from book_library.projects import MAX_TITLE
    from book_library.storage import jsonl

    # 1. 228-character stem with :2026-04-01 and :2026-04-02 preserves both full dates
    #    and materializes two distinct standalone Projects.
    lib_dates = Library(tmp_path / 'long_series_dates')
    long_stem = 's' * 228
    lbl_d1 = f'{long_stem}:2026-04-01'
    lbl_d2 = f'{long_stem}:2026-04-02'
    _seed_events(lib_dates, [
        {'id': 'ld1', 'kind': 'used', 'project': lbl_d1, 'evidence': 'E1'},
        {'id': 'ld2', 'kind': 'used', 'project': lbl_d2, 'evidence': 'E2'},
    ])
    prop_dates = lib_dates.propose_usage_migration()
    plan_dates = json.loads(Path(prop_dates['plan_path']).read_text(encoding='utf-8'))
    by_lbl = {m['legacy_label']: m for m in plan_dates['mappings']}
    t1 = by_lbl[lbl_d1]['target']['project_title']
    t2 = by_lbl[lbl_d2]['target']['project_title']
    assert len(t1) <= MAX_TITLE and len(t2) <= MAX_TITLE
    assert t1.endswith(' — 2026-04-01')
    assert t2.endswith(' — 2026-04-02')
    assert t1 != t2

    applied_dates = lib_dates.apply_usage_migration(prop_dates['plan_relative_path'], confirm=True)
    receipt_dates = applied_dates['receipt']
    assert len(receipt_dates['created_project_ids']) == 2
    ev_by_id = {e['id']: e for e in jsonl(lib_dates.state / USAGE_FILENAME)}
    assert ev_by_id['ld1']['project_id'] != ev_by_id['ld2']['project_id']

    # 2. Long truncated standalone labels AND long truncated sub-project titles that collide past
    #    MAX_TITLE are disambiguated and marked needs_review so apply never silently merges them.
    lib_coll = Library(tmp_path / 'long_truncated_collisions')
    long_shared_standalone = 'topic-' + ('x' * 245)
    s_lbl_1 = f'{long_shared_standalone}-alpha'
    s_lbl_2 = f'{long_shared_standalone}-beta'
    long_sub_base = 'detail-' + ('y' * 235)
    sub_lbl_1 = f'{long_stem}:{long_sub_base}-one'
    sub_lbl_2 = f'{long_stem}:{long_sub_base}-two'
    _seed_events(lib_coll, [
        {'id': 'lc1', 'kind': 'used', 'project': s_lbl_1, 'evidence': 'E1'},
        {'id': 'lc2', 'kind': 'used', 'project': s_lbl_2, 'evidence': 'E2'},
        {'id': 'lc3', 'kind': 'used', 'project': sub_lbl_1, 'evidence': 'E3'},
        {'id': 'lc4', 'kind': 'used', 'project': sub_lbl_2, 'evidence': 'E4'},
    ])
    prop_coll = lib_coll.propose_usage_migration()
    plan_coll = json.loads(Path(prop_coll['plan_path']).read_text(encoding='utf-8'))
    coll_by_lbl = {m['legacy_label']: m for m in plan_coll['mappings']}
    for lbl in (s_lbl_1, s_lbl_2, sub_lbl_1, sub_lbl_2):
        assert coll_by_lbl[lbl]['confidence'] == 'needs_review'
        assert 'truncated' in coll_by_lbl[lbl]['review_note'].lower()
        assert len(coll_by_lbl[lbl]['target']['project_title']) <= MAX_TITLE
    assert coll_by_lbl[s_lbl_1]['target']['project_title'] != coll_by_lbl[s_lbl_2]['target']['project_title']
    assert coll_by_lbl[sub_lbl_1]['target']['project_title'] != coll_by_lbl[sub_lbl_2]['target']['project_title']

    applied_coll = lib_coll.apply_usage_migration(prop_coll['plan_relative_path'], confirm=True)
    assert len(applied_coll['receipt']['created_project_ids']) == 4
    coll_events = {e['id']: e['project_id'] for e in jsonl(lib_coll.state / USAGE_FILENAME)}
    assert len(set(coll_events.values())) == 4

    # 3. Standalone dated_suffix labels with >227-char prefixes and the same date never merge.
    lib_sd = Library(tmp_path / 'long_standalone_dated_suffix')
    sd_lbl_1 = ('Echo ' + 'e' * 223) + ' Alpha 2026-04-01'
    sd_lbl_2 = ('Echo ' + 'e' * 223) + ' Beta 2026-04-01'
    _seed_events(lib_sd, [
        {'id': 'sd1', 'kind': 'used', 'project': sd_lbl_1, 'evidence': 'E1'},
        {'id': 'sd2', 'kind': 'used', 'project': sd_lbl_2, 'evidence': 'E2'},
    ])
    prop_sd = lib_sd.propose_usage_migration()
    plan_sd = json.loads(Path(prop_sd['plan_path']).read_text(encoding='utf-8'))
    sd_by_lbl = {m['legacy_label']: m for m in plan_sd['mappings']}
    for lbl in (sd_lbl_1, sd_lbl_2):
        assert sd_by_lbl[lbl]['confidence'] == 'needs_review'
        assert len(sd_by_lbl[lbl]['target']['project_title']) <= MAX_TITLE
    assert sd_by_lbl[sd_lbl_1]['target']['project_title'] != sd_by_lbl[sd_lbl_2]['target']['project_title']
    applied_sd = lib_sd.apply_usage_migration(prop_sd['plan_relative_path'], confirm=True)
    assert len(applied_sd['receipt']['created_project_ids']) == 2
    sd_pids = {e['id']: e['project_id'] for e in jsonl(lib_sd.state / USAGE_FILENAME)}
    assert sd_pids['sd1'] != sd_pids['sd2']

    # 4. A single truncated Project label colliding with an existing 240-char active Project
    #    never silently merges into the existing Project.
    lib_ex_proj = Library(tmp_path / 'single_truncated_vs_existing_project')
    existing_standalone_title = 'Alpha ' + ('a' * 234)
    assert len(existing_standalone_title) == MAX_TITLE
    ex_standalone = lib_ex_proj.create_project(title=existing_standalone_title)

    existing_child_title = 'Study — ' + ('c' * 232)
    assert len(existing_child_title) == MAX_TITLE
    ex_child = lib_ex_proj.create_project(title=existing_child_title)

    trunc_standalone_lbl = existing_standalone_title + ' Completely Different Topic'
    trunc_child_lbl = 'Study:' + ('c' * 232) + ' Completely Different Subtitle'
    _seed_events(lib_ex_proj, [
        {'id': 'ep1', 'kind': 'used', 'project': trunc_standalone_lbl, 'evidence': 'E1'},
        {'id': 'ep2', 'kind': 'used', 'project': trunc_child_lbl, 'evidence': 'E2'},
    ])
    prop_ep = lib_ex_proj.propose_usage_migration()
    plan_ep = json.loads(Path(prop_ep['plan_path']).read_text(encoding='utf-8'))
    ep_by_lbl = {m['legacy_label']: m for m in plan_ep['mappings']}
    for lbl, ex_title in (
        (trunc_standalone_lbl, existing_standalone_title),
        (trunc_child_lbl, existing_child_title),
    ):
        assert ep_by_lbl[lbl]['target']['project_id'] is None
        assert ep_by_lbl[lbl]['confidence'] == 'needs_review'
        assert ep_by_lbl[lbl]['target']['project_title'].casefold() != ex_title.casefold()
        assert len(ep_by_lbl[lbl]['target']['project_title']) <= MAX_TITLE

    applied_ep = lib_ex_proj.apply_usage_migration(prop_ep['plan_relative_path'], confirm=True)
    assert applied_ep['receipt']['reused_project_ids'] == []
    assert len(applied_ep['receipt']['created_project_ids']) == 2
    ep_pids = {e['id']: e['project_id'] for e in jsonl(lib_ex_proj.state / USAGE_FILENAME)}
    assert ep_pids['ep1'] != ex_standalone['id']
    assert ep_pids['ep2'] != ex_child['id']

    # 5. Equivalent long labels resolving to the same full untruncated Project identity
    #    stay unified as ONE entity rather than splitting by raw label string.
    lib_equiv = Library(tmp_path / 'equivalent_long_labels')
    long_sub = 'x' * 235
    eq_colon = f'Study:{long_sub}'
    eq_path = f'/tmp/Study/{long_sub}'
    _seed_events(lib_equiv, [
        {'id': 'eq1', 'kind': 'used', 'project': eq_colon, 'evidence': 'E1'},
        {'id': 'eq2', 'kind': 'used', 'project': eq_path, 'evidence': 'E2'},
    ])
    prop_eq = lib_equiv.propose_usage_migration()
    plan_eq = json.loads(Path(prop_eq['plan_path']).read_text(encoding='utf-8'))
    eq_by_lbl = {m['legacy_label']: m for m in plan_eq['mappings']}
    assert eq_by_lbl[eq_colon]['target']['project_title'] == eq_by_lbl[eq_path]['target']['project_title']
    assert len(eq_by_lbl[eq_colon]['target']['project_title']) <= MAX_TITLE
    applied_eq = lib_equiv.apply_usage_migration(prop_eq['plan_relative_path'], confirm=True)
    assert len(applied_eq['receipt']['created_project_ids']) == 1
    eq_pids = {e['id']: e['project_id'] for e in jsonl(lib_equiv.state / USAGE_FILENAME)}
    assert eq_pids['eq1'] == eq_pids['eq2']

    # 6. Equivalent long labels unify under ONE shared disambiguated title when colliding with a
    #    distinct long subtitle OR an existing 240-char Project, while distinct suffixes stay separate.
    lib_mix = Library(tmp_path / 'equivalent_long_with_collision')
    existing_240_sub = lib_mix.create_project(
        title='Study — ' + ('X' + 'x' * 231),
    )
    mix_a_colon = f'Study:{long_sub}A'
    mix_a_path = f'/tmp/Study/{long_sub}A'
    mix_b_colon = f'Study:{long_sub}B'
    _seed_events(lib_mix, [
        {'id': 'ma1', 'kind': 'used', 'project': mix_a_colon, 'evidence': 'E1'},
        {'id': 'ma2', 'kind': 'used', 'project': mix_a_path, 'evidence': 'E2'},
        {'id': 'mb1', 'kind': 'used', 'project': mix_b_colon, 'evidence': 'E3'},
    ])
    prop_mix = lib_mix.propose_usage_migration()
    plan_mix = json.loads(Path(prop_mix['plan_path']).read_text(encoding='utf-8'))
    mix_by_lbl = {m['legacy_label']: m for m in plan_mix['mappings']}
    assert mix_by_lbl[mix_a_colon]['target']['project_title'] == mix_by_lbl[mix_a_path]['target']['project_title']
    assert mix_by_lbl[mix_a_colon]['target']['project_title'] != mix_by_lbl[mix_b_colon]['target']['project_title']
    for lbl in (mix_a_colon, mix_a_path, mix_b_colon):
        assert mix_by_lbl[lbl]['confidence'] == 'needs_review'
        assert mix_by_lbl[lbl]['target']['project_id'] is None
        assert len(mix_by_lbl[lbl]['target']['project_title']) <= MAX_TITLE
    applied_mix = lib_mix.apply_usage_migration(prop_mix['plan_relative_path'], confirm=True)
    assert applied_mix['receipt']['reused_project_ids'] == []
    assert len(applied_mix['receipt']['created_project_ids']) == 2
    mix_pids = {e['id']: e['project_id'] for e in jsonl(lib_mix.state / USAGE_FILENAME)}
    assert mix_pids['ma1'] == mix_pids['ma2']
    assert mix_pids['ma1'] != mix_pids['mb1']
    assert existing_240_sub['id'] not in mix_pids.values()

    # 7. Equivalent long prefixes (colon vs path) with distinct dates produce two distinct standalone projects.
    lib_eq_ser = Library(tmp_path / 'equivalent_long_prefixes')
    long_gamma = 'Gamma ' + ('g' * 234) + ' Extended'
    ser_eq_1 = f'{long_gamma}:2026-04-01'
    ser_eq_2 = f'/tmp/{long_gamma}/2026-04-02'
    _seed_events(lib_eq_ser, [
        {'id': 'gs1', 'kind': 'used', 'project': ser_eq_1, 'evidence': 'E1'},
        {'id': 'gs2', 'kind': 'used', 'project': ser_eq_2, 'evidence': 'E2'},
    ])
    prop_gs = lib_eq_ser.propose_usage_migration()
    plan_gs = json.loads(Path(prop_gs['plan_path']).read_text(encoding='utf-8'))
    gs_by_lbl = {m['legacy_label']: m for m in plan_gs['mappings']}
    assert gs_by_lbl[ser_eq_1]['target']['parent_type'] == 'standalone'
    assert gs_by_lbl[ser_eq_2]['target']['parent_type'] == 'standalone'
    assert gs_by_lbl[ser_eq_1]['target']['project_title'].endswith(' — 2026-04-01')
    assert gs_by_lbl[ser_eq_2]['target']['project_title'].endswith(' — 2026-04-02')
    applied_gs = lib_eq_ser.apply_usage_migration(prop_gs['plan_relative_path'], confirm=True)
    assert len(applied_gs['receipt']['created_project_ids']) == 2
    gs_pids = {e['id']: e['project_id'] for e in jsonl(lib_eq_ser.state / USAGE_FILENAME)}
    assert gs_pids['gs1'] != gs_pids['gs2']


def test_durable_generation_floor_prevents_resurrection_after_project_removal_and_restore(tmp_path):
    """Deleting a work record persists a monotonic generation floor so forced rollback removing the Project and later forced restore cannot resurrect deleted entries."""
    from book_library import work_records
    from book_library.work_record import Actor

    lib = Library(tmp_path / 'durable_floor')
    course = lib.create_course(term='Spring 2029', title='Historical Methods')

    # Migration A creates an enabled Course project P at generation 0.
    _seed_events(lib, [
        {'id': 'u_a1', 'kind': 'used', 'project': 'legacy-a', 'evidence': 'EA'},
    ])
    prop_a = lib.propose_usage_migration(out='plan-a.json')
    plan_a_path = Path(prop_a['plan_path'])
    plan_a = json.loads(plan_a_path.read_text(encoding='utf-8'))
    plan_a['mappings'][0]['action'] = 'map'
    plan_a['mappings'][0]['target'] = {
        'parent_type': 'course',
        'course_id': course['id'],
        'project_title': 'Migration A Essay',
    }
    plan_a_path.write_text(json.dumps(plan_a, indent=2) + '\n', encoding='utf-8')
    app_a = lib.apply_usage_migration(prop_a['plan_relative_path'], confirm=True)
    proj_a_id = app_a['receipt']['created_project_ids'][0]

    # Record tracked usage U on P (capturing decision.work_record_generation == 0).
    tracked_req = {
        'kind': 'inspected',
        'project_id': proj_a_id,
        'title': 'Synthetic Archive',
        'evidence': 'Checked primary text',
        'request_id': 'req-durable-floor-001',
    }
    recorded = lib.record_usage(tracked_req, actor=Actor.user(), producer='reading_room_ui')
    assert recorded['work_record_entry']['record_id'] == proj_a_id

    # Migration B backs up projects.json containing P at generation 0.
    _seed_events(lib, [
        {'id': 'u_b1', 'kind': 'used', 'project': 'legacy-b', 'evidence': 'EB'},
    ])
    prop_b = lib.propose_usage_migration(out='plan-b.json')
    app_b = lib.apply_usage_migration(prop_b['plan_relative_path'], confirm=True)

    # Confirm deleting P's work record (generation increments 0 -> 1 and persists to durable floor).
    lib.delete_work_record(
        proj_a_id,
        confirm=True,
        confirm_project_id=proj_a_id,
        acknowledge_retention_risk=True,
    )
    wr_log = lib.state / work_records.WORK_RECORDS_DIRNAME / proj_a_id / 'entries.jsonl'
    assert not wr_log.exists()

    # Forced rollback to A removes P completely from live projects.json.
    rb_a = lib.rollback_usage_migration(app_a['backup_id'], force=True)
    assert rb_a['rolled_back'] is True
    live_after_a = json.loads((lib.state / PROJECTS_STORE_FILENAME).read_text(encoding='utf-8'))
    assert proj_a_id not in live_after_a['projects']

    # Forced restore of B brings P back from backup_B (where P had generation 0 in snapshot),
    # yet durable floor enforces work_record_generation >= 1!
    rb_b = lib.rollback_usage_migration(app_b['backup_id'], force=True)
    assert rb_b['rolled_back'] is True
    live_after_b = json.loads((lib.state / PROJECTS_STORE_FILENAME).read_text(encoding='utf-8'))
    assert proj_a_id in live_after_b['projects']
    assert live_after_b['projects'][proj_a_id]['work_record_generation'] >= 1

    # Retrying the original usage request never resurrects the deleted work record.
    retried = lib.record_usage(tracked_req, actor=Actor.user(), producer='reading_room_ui')
    assert retried['duplicate'] is True
    assert 'work_record_entry' not in retried
    assert not wr_log.exists()


def test_early_apply_crashes_before_live_mutation_recover_without_blocking_later_work(tmp_path, monkeypatch):
    """Publishing .pending-apply.json before the applying manifest ensures pre-mutation crashes self-recover on ordinary writes without discarding later work or blocking later migrations."""
    import book_library.usage_migration as um

    real_atomic_json = um._atomic_json_fsync
    real_atomic_bytes = um._atomic_bytes

    # 1. Hard crash AFTER writing .pending-apply.json, BEFORE writing backup manifest.json.
    lib_early = Library(tmp_path / 'crash_before_manifest')
    _seed_events(lib_early, [
        {'id': 'e1', 'kind': 'used', 'project': 'early-topic', 'evidence': 'E1'},
    ])
    prop_early = lib_early.propose_usage_migration(out='early-plan.json')

    def crash_on_manifest(path, data):
        if Path(path).name == 'manifest.json':
            raise KeyboardInterrupt('simulated crash before manifest.json publish')
        return real_atomic_json(path, data)

    monkeypatch.setattr(um, '_atomic_json_fsync', crash_on_manifest)
    try:
        with pytest.raises(KeyboardInterrupt, match='simulated crash'):
            lib_early.apply_usage_migration(prop_early['plan_relative_path'], confirm=True)
    finally:
        monkeypatch.setattr(um, '_atomic_json_fsync', real_atomic_json)

    pending_path = lib_early.state / MIGRATIONS_DIRNAME / um.PENDING_APPLY_FILENAME
    assert pending_path.is_file()
    # Ordinary write triggers recovery, clears stale marker, and preserves the new usage event.
    new_ev = lib_early.record_usage({'kind': 'inspected', 'title': 'Follow-up Book', 'evidence': 'Check'})
    assert not pending_path.exists()
    assert new_ev['id'] in {e['id'] for e in lib_early.usage(limit=20)}
    # Subsequent propose + apply succeeds cleanly with zero blockage.
    prop_next = lib_early.propose_usage_migration(out='next-plan.json')
    assert lib_early.apply_usage_migration(prop_next['plan_relative_path'], confirm=True)['applied'] is True

    # 2. Hard crash AFTER publishing BOTH .pending-apply.json AND applying manifest.json,
    #    BEFORE projects.json or usage.jsonl is mutated.
    lib_pre_mut = Library(tmp_path / 'crash_after_manifest_before_mutation')
    _seed_events(lib_pre_mut, [
        {'id': 'pm1', 'kind': 'used', 'project': 'pre-mut-topic', 'evidence': 'E1'},
    ])
    prop_pm = lib_pre_mut.propose_usage_migration(out='pm-plan.json')

    def crash_before_projects(path, data):
        if Path(path).name == PROJECTS_STORE_FILENAME:
            raise KeyboardInterrupt('simulated crash before projects.json mutation')
        return real_atomic_bytes(path, data)

    monkeypatch.setattr(um, '_atomic_bytes', crash_before_projects)
    try:
        with pytest.raises(KeyboardInterrupt, match='simulated crash'):
            lib_pre_mut.apply_usage_migration(prop_pm['plan_relative_path'], confirm=True)
    finally:
        monkeypatch.setattr(um, '_atomic_bytes', real_atomic_bytes)

    pm_pending = lib_pre_mut.state / MIGRATIONS_DIRNAME / um.PENDING_APPLY_FILENAME
    assert pm_pending.is_file()
    pm_bak_dir = next((lib_pre_mut.state / MIGRATIONS_DIRNAME / BACKUPS_DIRNAME).iterdir())
    assert json.loads((pm_bak_dir / 'manifest.json').read_text(encoding='utf-8'))['status'] == 'applying'

    # Ordinary write recovers FIRST, marks untouched applying backup failed_reverted, and keeps the new event.
    later_ev = lib_pre_mut.record_usage({'kind': 'inspected', 'title': 'Post-Crash Book', 'evidence': 'Check'})
    assert not pm_pending.exists()
    assert json.loads((pm_bak_dir / 'manifest.json').read_text(encoding='utf-8'))['status'] == 'failed_reverted'
    assert later_ev['id'] in {e['id'] for e in lib_pre_mut.usage(limit=20)}

    # Later migration succeeds cleanly without discarding later_ev.
    prop_pm2 = lib_pre_mut.propose_usage_migration(out='pm-plan-2.json')
    app_pm2 = lib_pre_mut.apply_usage_migration(prop_pm2['plan_relative_path'], confirm=True)
    assert app_pm2['applied'] is True
    assert later_ev['id'] in {e['id'] for e in lib_pre_mut.usage(limit=20)}


def test_legacy_series_plan_maps_to_standalone_and_writes_zero_series(tmp_path):
    """A legacy migration plan targeting parent_type='series' maps cleanly to standalone projects and never writes Series records."""
    lib = Library(tmp_path / 'legacy_series_plan')
    lib.state.mkdir(parents=True, exist_ok=True)
    # Seed an older projects.json that still contains a legacy Series and a child project inheriting work_record_enabled=True.
    legacy_store = {
        'schema_version': 1,
        'courses': {},
        'series': {
            'series_old': {
                'id': 'series_old',
                'title': 'Evening Study',
                'description': '',
                'work_record_enabled': True,
                'archived': False,
                'created_at': '2026-10-01T12:00:00+00:00',
                'updated_at': '2026-10-01T12:00:00+00:00',
            },
        },
        'projects': {
            'project_existing': {
                'id': 'project_existing',
                'title': 'Evening Study — Session 1',
                'description': '',
                'course_id': None,
                'series_id': 'series_old',
                'ai_policy': '',
                'work_record_enabled': None,
                'archived': False,
                'created_at': '2026-10-01T12:05:00+00:00',
                'updated_at': '2026-10-01T12:05:00+00:00',
            },
        },
    }
    (lib.state / PROJECTS_STORE_FILENAME).write_text(json.dumps(legacy_store, indent=2) + '\n', encoding='utf-8')
    _seed_events(lib, [
        {'id': 'ls1', 'kind': 'used', 'project': 'evening-study:session-1', 'evidence': 'Existing legacy project'},
        {'id': 'ls2', 'kind': 'used', 'project': 'evening-study:session-2', 'evidence': 'New standalone from legacy series plan'},
    ])

    prop = lib.propose_usage_migration(out='legacy-series-plan.json')
    plan_path = Path(prop['plan_path'])
    plan = json.loads(plan_path.read_text(encoding='utf-8'))
    by_label = {m['legacy_label']: m for m in plan['mappings']}
    # Hand-craft legacy parent_type='series' entries (with series_id and series_title).
    by_label['evening-study:session-1']['target'] = {
        'parent_type': 'series',
        'course_id': None,
        'series_id': 'series_old',
        'series_title': 'Evening Study',
        'project_id': 'project_existing',
        'project_title': 'Evening Study — Session 1',
        'project_date': None,
    }
    by_label['evening-study:session-2']['target'] = {
        'parent_type': 'series',
        'course_id': None,
        'series_id': 'series_old',
        'series_title': 'Evening Study',
        'project_id': None,
        'project_title': 'Evening Study — Session 2',
        'project_date': None,
    }
    plan_path.write_text(json.dumps(plan, indent=2) + '\n', encoding='utf-8')

    validated = lib.validate_usage_migration(plan_path)
    assert validated['valid'] is True
    assert validated['mapped_events'] == 2

    applied = lib.apply_usage_migration(plan_path, confirm=True)
    assert applied['applied'] is True
    assert applied['receipt']['reused_project_ids'] == ['project_existing']
    assert len(applied['receipt']['created_project_ids']) == 1
    assert 'created_series_ids' not in applied['receipt']
    assert 'reused_series_ids' not in applied['receipt']

    persisted = json.loads((lib.state / PROJECTS_STORE_FILENAME).read_text(encoding='utf-8'))
    assert 'series' not in persisted
    assert persisted['projects']['project_existing']['course_id'] is None
    assert 'series_id' not in persisted['projects']['project_existing']
    assert persisted['projects']['project_existing']['work_record_enabled'] is True
    assert 'Formerly in series: Evening Study' in persisted['projects']['project_existing']['description']

    new_pid = applied['receipt']['created_project_ids'][0]
    assert persisted['projects'][new_pid]['title'] == 'Evening Study — Session 2'
    assert persisted['projects'][new_pid]['course_id'] is None
    assert 'series_id' not in persisted['projects'][new_pid]
    assert 'Formerly in series: Evening Study' in persisted['projects'][new_pid]['description']
    assert lib.project(new_pid)['parent_type'] is None

    # Authored legacy Series metadata was archived privately at 0o600 before removing `series`.
    import stat as _stat
    from book_library.projects import LEGACY_SERIES_ARCHIVE_FILENAME
    archive_path = lib.state / LEGACY_SERIES_ARCHIVE_FILENAME
    assert archive_path.is_file()
    assert _stat.S_IMODE(os.stat(archive_path).st_mode) == 0o600
    archive_doc = json.loads(archive_path.read_text(encoding='utf-8'))
    assert archive_doc['snapshots'][0]['series']['series_old']['title'] == 'Evening Study'


def test_legacy_series_plan_preserves_distinct_series_targets_and_never_hijacks_standalone(tmp_path):
    """Two legacy Series mapping to the same project_title stay separate standalone projects and never hijack an unrelated standalone project."""
    from book_library.storage import jsonl

    lib = Library(tmp_path / 'distinct_legacy_series_targets')
    unrelated_standalone = lib.create_project(title='Introduction')
    _seed_events(lib, [
        {'id': 'da1', 'kind': 'used', 'project': 'alpha-intro-1', 'evidence': 'Alpha 1'},
        {'id': 'da2', 'kind': 'used', 'project': 'alpha-intro-2', 'evidence': 'Alpha 2'},
        {'id': 'db1', 'kind': 'used', 'project': 'beta-intro-1', 'evidence': 'Beta 1'},
    ])
    prop = lib.propose_usage_migration(out='distinct-legacy-series.json')
    plan_path = Path(prop['plan_path'])
    plan = json.loads(plan_path.read_text(encoding='utf-8'))
    by_label = {m['legacy_label']: m for m in plan['mappings']}
    for lbl in ('alpha-intro-1', 'alpha-intro-2'):
        by_label[lbl]['target'] = {
            'parent_type': 'series',
            'course_id': None,
            'series_id': None,
            'series_title': 'Series Alpha',
            'project_id': None,
            'project_title': 'Introduction',
            'project_date': None,
        }
    by_label['beta-intro-1']['target'] = {
        'parent_type': 'series',
        'course_id': None,
        'series_id': None,
        'series_title': 'Series Beta',
        'project_id': None,
        'project_title': 'Introduction',
        'project_date': None,
    }
    plan_path.write_text(json.dumps(plan, indent=2) + '\n', encoding='utf-8')

    assert lib.validate_usage_migration(plan_path)['valid'] is True
    applied = lib.apply_usage_migration(plan_path, confirm=True)
    assert applied['applied'] is True
    assert applied['receipt']['reused_project_ids'] == []
    assert len(applied['receipt']['created_project_ids']) == 2

    migrated = {ev['id']: ev['project_id'] for ev in jsonl(lib.state / USAGE_FILENAME)}
    assert migrated['da1'] == migrated['da2']
    assert migrated['da1'] != migrated['db1']
    assert unrelated_standalone['id'] not in migrated.values()

    alpha_proj = lib.project(migrated['da1'])
    beta_proj = lib.project(migrated['db1'])
    assert alpha_proj['parent_type'] is None
    assert beta_proj['parent_type'] is None
    assert 'Formerly in series: Series Alpha' in alpha_proj['description']
    assert 'Formerly in series: Series Beta' in beta_proj['description']
    persisted = json.loads((lib.state / PROJECTS_STORE_FILENAME).read_text(encoding='utf-8'))
    assert 'series' not in persisted


def test_legacy_series_plan_reuses_already_migrated_projects_without_duplicates(tmp_path):
    """Applying a reviewed legacy Series plan after an ordinary write already migrated projects.json reuses the migrated project without creating duplicates."""
    from book_library.storage import jsonl

    lib = Library(tmp_path / 'post_migration_legacy_plan')
    lib.state.mkdir(parents=True, exist_ok=True)
    legacy_store = {
        'schema_version': 1,
        'courses': {},
        'series': {
            'series_old': {
                'id': 'series_old',
                'title': 'Evening Study',
                'description': 'Legacy study series',
                'work_record_enabled': True,
                'archived': False,
                'created_at': '2026-09-01T10:00:00+00:00',
                'updated_at': '2026-09-01T10:00:00+00:00',
            },
        },
        'projects': {
            'project_existing': {
                'id': 'project_existing',
                'title': 'Session 1',
                'description': 'Existing outline.',
                'course_id': None,
                'series_id': 'series_old',
                'ai_policy': '',
                'work_record_enabled': None,
                'archived': False,
                'created_at': '2026-09-01T10:05:00+00:00',
                'updated_at': '2026-09-01T10:05:00+00:00',
            },
        },
    }
    (lib.state / PROJECTS_STORE_FILENAME).write_text(json.dumps(legacy_store, indent=2) + '\n', encoding='utf-8')
    _seed_events(lib, [
        {'id': 'pm1', 'kind': 'used', 'project': 'evening:id-only', 'evidence': 'Matches by series_id'},
        {'id': 'pm2', 'kind': 'used', 'project': 'evening:title-only', 'evidence': 'Matches by series_title'},
        {'id': 'pm3', 'kind': 'used', 'project': 'evening:new-session', 'evidence': 'Creates new standalone project'},
    ])

    prop = lib.propose_usage_migration(out='reviewed-legacy-series-plan.json')
    plan_path = Path(prop['plan_path'])
    plan = json.loads(plan_path.read_text(encoding='utf-8'))
    by_label = {m['legacy_label']: m for m in plan['mappings']}
    by_label['evening:id-only']['target'] = {
        'parent_type': 'series',
        'course_id': None,
        'series_id': 'series_old',
        'series_title': None,
        'project_id': None,
        'project_title': 'Session 1',
        'project_date': None,
    }
    by_label['evening:title-only']['target'] = {
        'parent_type': 'series',
        'course_id': None,
        'series_id': None,
        'series_title': 'Evening Study',
        'project_id': None,
        'project_title': 'Session 1',
        'project_date': None,
    }
    by_label['evening:new-session']['target'] = {
        'parent_type': 'series',
        'course_id': None,
        'series_id': 'series_old',
        'series_title': None,
        'project_id': None,
        'project_title': 'Session 2',
        'project_date': None,
    }
    plan_path.write_text(json.dumps(plan, indent=2) + '\n', encoding='utf-8')

    # Trigger an ordinary write that migrates projects.json BEFORE applying the reviewed legacy plan.
    unrelated = lib.create_project(title='Session 1')
    persisted_pre = json.loads((lib.state / PROJECTS_STORE_FILENAME).read_text(encoding='utf-8'))
    assert 'series' not in persisted_pre
    assert 'series_id' not in persisted_pre['projects']['project_existing']

    validated = lib.validate_usage_migration(plan_path)
    assert validated['valid'] is True

    applied = lib.apply_usage_migration(plan_path, confirm=True)
    assert applied['applied'] is True
    assert applied['receipt']['reused_project_ids'] == ['project_existing']
    assert len(applied['receipt']['created_project_ids']) == 1

    migrated = {ev['id']: ev['project_id'] for ev in jsonl(lib.state / USAGE_FILENAME)}
    assert migrated['pm1'] == 'project_existing'
    assert migrated['pm2'] == 'project_existing'
    assert migrated['pm3'] == applied['receipt']['created_project_ids'][0]
    assert unrelated['id'] not in migrated.values()

    new_proj = lib.project(migrated['pm3'])
    assert new_proj['title'] == 'Session 2'
    assert 'Formerly in series: Evening Study' in new_proj['description']

    # Fallback without an archive file: migrated standalone project carrying the visible
    # "Formerly in series: <title>" note is still reused instead of creating a duplicate.
    lib_no_arch = Library(tmp_path / 'post_migration_no_archive')
    lib_no_arch.state.mkdir(parents=True, exist_ok=True)
    migrated_store = {
        'schema_version': 1,
        'courses': {},
        'projects': {
            'project_migrated': {
                'id': 'project_migrated',
                'title': 'Session 1',
                'description': 'Existing notes.\n\nFormerly in series: Evening Study',
                'course_id': None,
                'ai_policy': '',
                'work_record_enabled': True,
                'archived': False,
                'created_at': '2026-09-01T10:05:00+00:00',
                'updated_at': '2026-09-01T10:05:00+00:00',
            },
        },
    }
    (lib_no_arch.state / PROJECTS_STORE_FILENAME).write_text(json.dumps(migrated_store, indent=2) + '\n', encoding='utf-8')
    _seed_events(lib_no_arch, [
        {'id': 'na1', 'kind': 'used', 'project': 'evening:no-archive', 'evidence': 'Reuse via note fallback'},
    ])
    prop_na = lib_no_arch.propose_usage_migration(out='no-archive-plan.json')
    plan_na_path = Path(prop_na['plan_path'])
    plan_na = json.loads(plan_na_path.read_text(encoding='utf-8'))
    plan_na['mappings'][0]['target'] = {
        'parent_type': 'series',
        'course_id': None,
        'series_id': 'series_old',
        'series_title': 'Evening Study',
        'project_id': None,
        'project_title': 'Session 1',
        'project_date': None,
    }
    plan_na_path.write_text(json.dumps(plan_na, indent=2) + '\n', encoding='utf-8')
    applied_na = lib_no_arch.apply_usage_migration(plan_na_path, confirm=True)
    assert applied_na['applied'] is True
    assert applied_na['receipt']['reused_project_ids'] == ['project_migrated']
    assert applied_na['receipt']['created_project_ids'] == []


def test_interrupted_series_move_migration_recovery_uses_destination_owner_in_legacy_plans(tmp_path):
    """Interrupted Series A -> B and Series A -> standalone moves follow the committed destination after migration and recovery."""
    from book_library.projects import LEGACY_SERIES_ARCHIVE_FILENAME, migrate_series_store
    from book_library.storage import jsonl

    lib = Library(tmp_path / 'interrupted_series_move_lookup')
    lib.state.mkdir(parents=True, exist_ok=True)
    legacy_store = {
        'schema_version': 1,
        'courses': {},
        'series': {
            'series_a': {
                'id': 'series_a',
                'title': 'Series Alpha',
                'description': 'Original series',
                'work_record_enabled': False,
                'archived': False,
            },
            'series_b': {
                'id': 'series_b',
                'title': 'Series Beta',
                'description': 'Destination series',
                'work_record_enabled': True,
                'archived': False,
            },
        },
        'projects': {
            'proj_moved_ab': {
                'id': 'proj_moved_ab',
                'title': 'Shared Session',
                'description': 'Initial notes.',
                'course_id': None,
                'series_id': 'series_a',
                'ai_policy': '',
                'work_record_enabled': None,
                'work_record_pending_event': {
                    'entry_id': 'wre_move_ab',
                    'entry_type': 'work_record_enabled',
                    'producer': 'reading_room',
                    'summary': 'Enabled Project work record.',
                    'details': {'enabled': True, 'source': 'series_default'},
                    'target_updates': {
                        'series_id': 'series_b',
                        'updated_at': '2026-10-02T12:00:00+00:00',
                    },
                },
                'archived': False,
                'created_at': '2026-10-01T12:00:00+00:00',
                'updated_at': '2026-10-01T12:00:00+00:00',
            },
            'proj_left_a': {
                'id': 'proj_left_a',
                'title': 'Detached Session',
                'description': 'Leaving series.',
                'course_id': None,
                'series_id': 'series_a',
                'ai_policy': '',
                'work_record_enabled': True,
                'work_record_pending_event': {
                    'entry_id': 'wre_leave_a',
                    'entry_type': 'work_record_disabled',
                    'producer': 'reading_room',
                    'summary': 'Paused Project work record. Existing entries remain intact.',
                    'details': {'enabled': False, 'retained': True},
                    'target_updates': {
                        'series_id': None,
                        'work_record_enabled': None,
                        'updated_at': '2026-10-02T12:05:00+00:00',
                    },
                },
                'archived': False,
                'created_at': '2026-10-01T12:05:00+00:00',
                'updated_at': '2026-10-01T12:05:00+00:00',
            },
        },
    }
    (lib.state / PROJECTS_STORE_FILENAME).write_text(json.dumps(legacy_store, indent=2) + '\n', encoding='utf-8')
    _seed_events(lib, [
        {'id': 'ev_a_shared', 'kind': 'used', 'project': 'alpha:shared', 'evidence': 'Old Series A target'},
        {'id': 'ev_b_id', 'kind': 'used', 'project': 'beta:id-target', 'evidence': 'Series B target by ID'},
        {'id': 'ev_b_title', 'kind': 'used', 'project': 'beta:title-target', 'evidence': 'Series B target by title'},
        {'id': 'ev_a_detached', 'kind': 'used', 'project': 'alpha:detached', 'evidence': 'Old Series A detached target'},
    ])

    prop = lib.propose_usage_migration(out='interrupted-move-plan.json')
    plan_path = Path(prop['plan_path'])
    plan = json.loads(plan_path.read_text(encoding='utf-8'))
    by_label = {m['legacy_label']: m for m in plan['mappings']}
    by_label['alpha:shared']['target'] = {
        'parent_type': 'series',
        'course_id': None,
        'series_id': 'series_a',
        'series_title': 'Series Alpha',
        'project_id': None,
        'project_title': 'Shared Session',
        'project_date': None,
    }
    by_label['beta:id-target']['target'] = {
        'parent_type': 'series',
        'course_id': None,
        'series_id': 'series_b',
        'series_title': None,
        'project_id': None,
        'project_title': 'Shared Session',
        'project_date': None,
    }
    by_label['beta:title-target']['target'] = {
        'parent_type': 'series',
        'course_id': None,
        'series_id': None,
        'series_title': 'Series Beta',
        'project_id': None,
        'project_title': 'Shared Session',
        'project_date': None,
    }
    by_label['alpha:detached']['target'] = {
        'parent_type': 'series',
        'course_id': None,
        'series_id': 'series_a',
        'series_title': 'Series Alpha',
        'project_id': None,
        'project_title': 'Detached Session',
        'project_date': None,
    }
    plan_path.write_text(json.dumps(plan, indent=2) + '\n', encoding='utf-8')

    # 1. Migrate legacy Series BEFORE recovery runs.
    mig = migrate_series_store(lib)
    assert mig['migrated'] is True
    archive_doc = json.loads((lib.state / LEGACY_SERIES_ARCHIVE_FILENAME).read_text(encoding='utf-8'))
    snap = archive_doc['snapshots'][0]
    assert snap['project_series'] == {'proj_moved_ab': 'series_a', 'proj_left_a': 'series_a'}
    assert snap['pending_project_series'] == {'proj_moved_ab': 'series_b', 'proj_left_a': None}

    # 2. Recover both projects (committing B onto proj_moved_ab and standalone onto proj_left_a).
    recovered_ab = lib.update_project('proj_moved_ab', title='Shared Session')
    assert 'Formerly in series: Series Beta' in recovered_ab['description']
    assert 'Formerly in series: Series Alpha' not in recovered_ab['description']
    assert recovered_ab['work_record_enabled'] is True
    recovered_left = lib.update_project('proj_left_a', title='Detached Session')
    assert recovered_left['work_record_enabled'] is False

    # 3. Apply the previously reviewed legacy plan: Series B reuses proj_moved_ab;
    #    Series A targets do NOT attach to proj_moved_ab or proj_left_a.
    assert lib.validate_usage_migration(plan_path)['valid'] is True
    applied = lib.apply_usage_migration(plan_path, confirm=True)
    assert applied['applied'] is True
    assert applied['receipt']['reused_project_ids'] == ['proj_moved_ab']
    assert len(applied['receipt']['created_project_ids']) == 2

    migrated = {ev['id']: ev['project_id'] for ev in jsonl(lib.state / USAGE_FILENAME)}
    assert migrated['ev_b_id'] == 'proj_moved_ab'
    assert migrated['ev_b_title'] == 'proj_moved_ab'
    assert migrated['ev_a_shared'] != 'proj_moved_ab'
    assert migrated['ev_a_detached'] != 'proj_left_a'
    assert 'Formerly in series: Series Alpha' in lib.project(migrated['ev_a_shared'])['description']
    assert 'Formerly in series: Series Alpha' in lib.project(migrated['ev_a_detached'])['description']

    # 4. Back-compat: if an older archive lacks `pending_project_series` (only has stale
    #    `project_series: {pid: series_a}`), an explicit post-recovery `"Formerly in series: Series Beta"`
    #    note in description still prevents archived A from hijacking the project moved to B.
    lib_old_arch = Library(tmp_path / 'older_archive_without_pending_map')
    lib_old_arch.state.mkdir(parents=True, exist_ok=True)
    (lib_old_arch.state / PROJECTS_STORE_FILENAME).write_text(
        json.dumps({
            'schema_version': 1,
            'courses': {},
            'projects': {
                'proj_moved_ab': {
                    'id': 'proj_moved_ab',
                    'title': 'Shared Session',
                    'description': 'Initial notes.\n\nFormerly in series: Series Beta',
                    'course_id': None,
                    'ai_policy': '',
                    'work_record_enabled': True,
                    'archived': False,
                    'created_at': '2026-10-01T12:00:00+00:00',
                    'updated_at': '2026-10-02T12:00:00+00:00',
                },
            },
        }, indent=2) + '\n',
        encoding='utf-8',
    )
    (lib_old_arch.state / LEGACY_SERIES_ARCHIVE_FILENAME).write_text(
        json.dumps({
            'schema_version': 1,
            'snapshots': [{
                'archived_at': '2026-10-02T11:00:00+00:00',
                'series': {
                    'series_a': {'id': 'series_a', 'title': 'Series Alpha', 'archived': False},
                    'series_b': {'id': 'series_b', 'title': 'Series Beta', 'archived': False},
                },
                'project_series': {'proj_moved_ab': 'series_a'},
            }],
        }, indent=2) + '\n',
        encoding='utf-8',
    )
    _seed_events(lib_old_arch, [
        {'id': 'oa1', 'kind': 'used', 'project': 'old-alpha', 'evidence': 'Series A target'},
        {'id': 'oa2', 'kind': 'used', 'project': 'old-beta', 'evidence': 'Series B target'},
    ])
    prop_oa = lib_old_arch.propose_usage_migration(out='old-archive-plan.json')
    plan_oa_path = Path(prop_oa['plan_path'])
    plan_oa = json.loads(plan_oa_path.read_text(encoding='utf-8'))
    oa_by_label = {m['legacy_label']: m for m in plan_oa['mappings']}
    oa_by_label['old-alpha']['target'] = {
        'parent_type': 'series',
        'course_id': None,
        'series_id': 'series_a',
        'series_title': 'Series Alpha',
        'project_id': None,
        'project_title': 'Shared Session',
        'project_date': None,
    }
    oa_by_label['old-beta']['target'] = {
        'parent_type': 'series',
        'course_id': None,
        'series_id': 'series_b',
        'series_title': 'Series Beta',
        'project_id': None,
        'project_title': 'Shared Session',
        'project_date': None,
    }
    plan_oa_path.write_text(json.dumps(plan_oa, indent=2) + '\n', encoding='utf-8')
    applied_oa = lib_old_arch.apply_usage_migration(plan_oa_path, confirm=True)
    assert applied_oa['applied'] is True
    assert applied_oa['receipt']['reused_project_ids'] == ['proj_moved_ab']
    assert len(applied_oa['receipt']['created_project_ids']) == 1
    oa_migrated = {ev['id']: ev['project_id'] for ev in jsonl(lib_old_arch.state / USAGE_FILENAME)}
    assert oa_migrated['oa2'] == 'proj_moved_ab'
    assert oa_migrated['oa1'] != 'proj_moved_ab'
