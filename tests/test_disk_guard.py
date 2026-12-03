"""Pre-build free-space guard tests using synthetic sources and fake free space.

No test fills a real disk, writes to a personal library, or contacts a real API.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import math
import shutil
import sys
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from book_library import cli, disk_guard, intake
from book_library import semantic_library as sem
from book_library.budget import Budget
from book_library.disk_guard import (
    DEFAULT_SAFETY_MARGIN_BYTES,
    InsufficientDiskSpace,
    check_build_space,
    disk_space_report,
    format_bytes,
)
from book_library.public_config import accept_budget, set_review_default
from book_library.service import Library
from book_library.storage_maintenance import storage
from book_library.web import create_app
from test_semantic import fake_openai
from test_service import docx

ORIGIN = 'http://127.0.0.1:18765'


def tree_snapshot(root: Path) -> dict[str, tuple[int, str]]:
    if not root.exists():
        return {}
    return {
        str(p.relative_to(root)): (p.stat().st_mtime_ns, hashlib.sha256(p.read_bytes()).hexdigest())
        for p in sorted(root.rglob('*'))
        if p.is_file() and not p.is_symlink()
    }


def make_book(path: Path, *, chapters: int = 2, repeats: int = 3) -> Path:
    paragraphs: list = []
    for i in range(1, chapters + 1):
        paragraphs.append(('Heading1', f'Chapter {i}: Synthetic River Study'))
        for j in range(1, 5):
            paragraphs.append(
                f'Chapter {i} note {j}. '
                + ('Copper birds and quiet reeds mark this synthetic test passage. ' * repeats)
            )
    return docx(path, paragraphs)


def enable_openai_semantic(lib: Library) -> None:
    accept_budget(
        lib,
        initial_usd='50',
        monthly_usd='25',
        timezone='America/Chicago',
        approval_evidence='Synthetic fixture accepts limits.',
    )
    sem.configure_engine(lib, 'openai', approval_evidence='Synthetic fixture authorizes OpenAI semantic search.')


def test_format_bytes_readable_across_scales():
    assert format_bytes(None) == 'Unavailable'
    assert format_bytes(0) == '0 bytes'
    assert format_bytes(1) == '1 byte'
    assert format_bytes(512) == '512 bytes'
    assert format_bytes(1_500) == '1.5 KB'
    assert format_bytes(724_992) == '725 KB'
    assert format_bytes(1_250_000) == '1.25 MB'
    assert format_bytes(1_000_000_000) == '1 GB'
    assert format_bytes(92_400_000_000) == '92.4 GB'


def test_free_space_provider_validation_and_nonexistent_state(tmp_path):
    lib = Library(tmp_path / 'books')
    for bad in (-1, True, False, '100', 1.5):
        with pytest.raises(ValueError, match='nonnegative integer'):
            disk_guard.free_space_bytes(lib, free_space=lambda _p, value=bad: value)
    # Probing an uninitialized root never creates directories.
    assert not (tmp_path / 'books').exists()
    assert disk_guard.free_space_bytes(lib, free_space=lambda _p: 42) == 42
    assert not (tmp_path / 'books').exists()


def test_margin_boundary_exact_fit_and_exceed_by_one_byte(tmp_path):
    root = tmp_path / 'books'
    make_book(root / 'Alpha' / 'Alpha.docx')
    lib = Library(root, free_space=lambda _p: 50_000_000_000)
    lib.sync(semantic=False)
    report = disk_space_report(lib)
    peak = report['estimates']['exact_peak_bytes']
    margin = DEFAULT_SAFETY_MARGIN_BYTES
    assert peak > 0

    # Exact fit: projected peak == free - margin -> allowed.
    ok = check_build_space(lib, 'exact', free_space=lambda _p: peak + margin)
    assert ok['fits'] is True
    assert ok['shortfall_bytes'] == 0

    # Exceeds by 1 byte -> refused with clear numbers.
    with pytest.raises(InsufficientDiskSpace) as exc_info:
        check_build_space(lib, 'exact', free_space=lambda _p: peak + margin - 1)
    exc = exc_info.value
    assert exc.build == 'exact'
    assert exc.free_bytes == peak + margin - 1
    assert exc.safety_margin_bytes == margin
    assert exc.available_for_build_bytes == peak - 1
    assert exc.estimated_peak_bytes == peak
    assert exc.shortfall_bytes == 1
    assert format_bytes(peak) in str(exc)
    assert format_bytes(margin) in str(exc)
    assert 'Nothing was written' in str(exc)

    # Free space below margin alone -> available_for_build is 0 (never negative).
    with pytest.raises(InsufficientDiskSpace) as low_info:
        check_build_space(lib, 'exact', free_space=lambda _p: 250_000_000)
    low = low_info.value
    assert low.available_for_build_bytes == 0
    assert low.shortfall_bytes == peak + margin - 250_000_000
    assert '0 bytes' in str(low)


def test_estimates_derive_from_actual_artifact_sizes_and_appear_in_storage_and_status(tmp_path, monkeypatch):
    # Uninitialized directory: storage and status report disk without creating .library.
    empty = tmp_path / 'empty'
    empty.mkdir()
    empty_lib = Library(empty, free_space=lambda _p: 8_000_000_000)
    empty_storage = storage(empty_lib)
    empty_status = empty_lib.status()
    assert not (empty / '.library').exists()
    assert empty_storage['disk']['free_bytes'] == 8_000_000_000
    assert empty_status['disk']['free_bytes'] == 8_000_000_000
    assert empty_storage['disk']['estimates']['exact_peak_bytes'] == empty_status['disk']['estimates']['exact_peak_bytes']

    # Pre-sync: estimate scales with actual source sizes rather than staying constant.
    small_root = tmp_path / 'small'
    make_book(small_root / 'Small' / 'Small.docx', chapters=1, repeats=1)
    large_root = tmp_path / 'large'
    make_book(large_root / 'Large' / 'Large.docx', chapters=12, repeats=20)
    small_pre = disk_space_report(Library(small_root, free_space=lambda _p: 8_000_000_000))
    large_pre = disk_space_report(Library(large_root, free_space=lambda _p: 8_000_000_000))
    assert large_pre['estimates']['exact_peak_bytes'] > small_pre['estimates']['exact_peak_bytes']

    # Post-exact sync: exact estimate tracks actual generation size on disk.
    from book_library import exact_index

    def _active_exact_bytes(library: Library) -> int:
        active = library._active()
        gen_root = library.state / 'generations'
        if exact_index.is_sharded_active(active):
            manifest = exact_index.load_active_manifest(library, active)
            total = (gen_root / active['manifest']).stat().st_size
            for entry in manifest['works'].values():
                total += (gen_root / entry['shard_file']).stat().st_size
            return total
        return (gen_root / active['database']).stat().st_size

    lib = Library(small_root, free_space=lambda _p: 20_000_000_000)
    lib.sync(semantic=False)
    first_gen_bytes = _active_exact_bytes(lib)
    first_report = lib.status()['disk']
    first_storage = storage(lib)['disk']
    assert first_report == first_storage
    assert first_report['estimates']['basis']['current_exact_generation_bytes'] == first_gen_bytes

    make_book(small_root / 'Extra' / 'Extra.docx', chapters=14, repeats=20)
    lib.sync(semantic=False)
    bigger_gen_bytes = _active_exact_bytes(lib)
    assert bigger_gen_bytes > first_gen_bytes
    second_report = lib.status()['disk']
    assert second_report['estimates']['basis']['current_exact_generation_bytes'] == bigger_gen_bytes
    assert second_report['estimates']['exact_peak_bytes'] > first_report['estimates']['exact_peak_bytes']

    # Semantic build: semantic estimate tracks actual index and window-map artifact sizes.
    enable_openai_semantic(lib)
    fake_openai(monkeypatch, lib.state)
    sem_info = sem.build_index(lib)
    sem_root = lib.state / 'semantic'

    def _active_semantic_sizes(info: dict) -> tuple[int, int]:
        if sem.is_sharded_generation(info):
            return (
                sum((sem_root / entry['index_file']).stat().st_size for entry in info['works'].values()),
                sum((sem_root / entry['windows_file']).stat().st_size for entry in info['works'].values()),
            )
        return (
            (sem_root / info['index_file']).stat().st_size,
            (sem_root / info['windows_file']).stat().st_size,
        )

    idx_size, win_size = _active_semantic_sizes(sem_info)
    sem_report_1 = storage(lib)['disk']
    assert sem_report_1['estimates']['basis']['current_semantic_index_bytes'] == idx_size
    assert sem_report_1['estimates']['basis']['current_semantic_snapshot_bytes'] == win_size
    if sem.is_sharded_generation(sem_info):
        # Incremental sharded generations reuse unchanged shards instead of budgeting full duplication;
        # force=True still budgets the full rebuild.
        assert sem_report_1['estimates']['semantic_peak_bytes'] < idx_size + win_size
        assert disk_space_report(lib, force=True)['estimates']['semantic_peak_bytes'] >= idx_size + win_size
    else:
        assert sem_report_1['estimates']['semantic_peak_bytes'] >= idx_size + win_size

    # Adding more books grows actual semantic artifacts and raises the reported estimate.
    make_book(small_root / 'Third' / 'Third.docx', chapters=15, repeats=20)
    pending_report = lib.status()['disk']
    assert pending_report['estimates']['semantic_peak_bytes'] > sem_report_1['estimates']['semantic_peak_bytes']
    lib.sync(semantic=True)
    sem_report_2 = lib.status()['disk']
    assert sem_report_2['estimates']['basis']['current_semantic_index_bytes'] > idx_size
    assert sem_report_2['estimates']['semantic_peak_bytes'] > sem_report_1['estimates']['semantic_peak_bytes']
    assert sem_report_2 == storage(lib)['disk']


def test_exact_build_refused_before_writing_anything_fresh_and_existing(tmp_path):
    # Fresh library: refuses before creating .library or writer.lock.
    root = tmp_path / 'fresh'
    make_book(root / 'Alpha' / 'Alpha.docx')
    before_fresh = tree_snapshot(root)
    fresh_lib = Library(root, free_space=lambda _p: 500_000_000)
    with pytest.raises(InsufficientDiskSpace, match='exact index build'):
        fresh_lib.sync(semantic=False)
    assert not (root / '.library').exists()
    assert tree_snapshot(root) == before_fresh

    # Build cleanly with plenty of space, then verify existing library refuses rebuild & new book with 0 writes.
    space = [50_000_000_000]
    lib = Library(root, free_space=lambda _p: space[0])
    first = lib.sync(semantic=False)
    assert first['changed'] is True

    # Test --rebuild refusal.
    before_rebuild = tree_snapshot(root)
    space[0] = 500_000_000
    with pytest.raises(InsufficientDiskSpace) as exc_info:
        lib.sync(rebuild=True, semantic=False)
    assert tree_snapshot(root) == before_rebuild
    assert format_bytes(500_000_000) in str(exc_info.value)

    # Test new book addition refusal.
    make_book(root / 'Beta' / 'Beta.docx', chapters=3, repeats=5)
    before_add = tree_snapshot(root)
    with pytest.raises(InsufficientDiskSpace):
        lib.sync(semantic=False)
    assert tree_snapshot(root) == before_add

    # Freeing space allows the exact build to succeed.
    space[0] = 50_000_000_000
    recovered = lib.sync(semantic=False)
    assert recovered['changed'] is True
    assert len(lib.books()) == 2


def test_semantic_build_refused_before_writing_or_budget_reservations(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    make_book(root / 'Alpha' / 'Alpha.docx', chapters=3, repeats=6)
    space = [50_000_000_000]
    lib = Library(root, free_space=lambda _p: space[0])
    lib.sync(semantic=False)
    enable_openai_semantic(lib)

    openai_calls = fake_openai(monkeypatch, lib.state)
    reserve_calls = []
    original_reserve = Budget.reserve

    def spy_reserve(self, *args, **kwargs):
        reserve_calls.append((args, kwargs))
        return original_reserve(self, *args, **kwargs)

    monkeypatch.setattr(Budget, 'reserve', spy_reserve)

    # First semantic build refused on low disk -> 0 files written, 0 reservations, 0 API calls.
    before_first = tree_snapshot(lib.state)
    space[0] = 500_000_000
    with pytest.raises(InsufficientDiskSpace, match='no paid requests were started'):
        sem.build_index(lib)
    assert tree_snapshot(lib.state) == before_first
    assert not (lib.state / 'semantic').exists()
    assert not (lib.state / 'costs.jsonl').exists()
    assert reserve_calls == []
    assert openai_calls == []
    assert Budget(lib.state).report()['requests'] == 0

    # Succeed with enough space so a real semantic generation exists on disk.
    space[0] = 50_000_000_000
    first_sem = sem.build_index(lib)
    assert first_sem['changed'] is True
    assert len(reserve_calls) >= 1
    assert len(openai_calls) >= 1

    # Add a second book, sync exact only, then drop free space below semantic peak + margin.
    make_book(root / 'Beta' / 'Beta.docx', chapters=4, repeats=6)
    lib.sync(semantic=False)
    before_second = tree_snapshot(lib.state)
    budget_before = Budget(lib.state).report()
    reserves_before = len(reserve_calls)
    openai_before = len(openai_calls)

    peak = disk_space_report(lib)['estimates']['semantic_peak_bytes']
    space[0] = DEFAULT_SAFETY_MARGIN_BYTES + peak - 1
    with pytest.raises(InsufficientDiskSpace, match='semantic index build'):
        sem.build_index(lib)

    assert tree_snapshot(lib.state) == before_second
    assert len(reserve_calls) == reserves_before
    assert len(openai_calls) == openai_before
    assert Budget(lib.state).report() == budget_before
    # Existing semantic index remains healthy and searchable.
    assert sem.search(lib, 'synthetic river study')


def test_combined_sync_refuses_before_any_writes_while_exact_only_fits(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    make_book(root / 'Alpha' / 'Alpha.docx', chapters=3, repeats=6)
    space = [50_000_000_000]
    lib = Library(root, free_space=lambda _p: space[0])
    lib.sync(semantic=False)
    enable_openai_semantic(lib)
    openai_calls = fake_openai(monkeypatch, lib.state)
    sem.build_index(lib)

    make_book(root / 'Beta' / 'Beta.docx', chapters=3, repeats=6)
    report = disk_space_report(lib)
    exact_peak = report['estimates']['exact_peak_bytes']
    combined_peak = report['estimates']['combined_peak_bytes']
    assert combined_peak > exact_peak

    # Pick free space that holds exact alone, but NOT exact + semantic combined.
    space[0] = DEFAULT_SAFETY_MARGIN_BYTES + exact_peak + 10_000
    assert space[0] - DEFAULT_SAFETY_MARGIN_BYTES < combined_peak
    before = tree_snapshot(root)
    calls_before = len(openai_calls)

    with pytest.raises(InsufficientDiskSpace) as exc_info:
        lib.sync(semantic=True)
    assert 'library sync --exact' in str(exc_info.value)
    assert tree_snapshot(root) == before
    assert len(openai_calls) == calls_before

    # Exact-only sync succeeds within the same free space!
    exact_result = lib.sync(semantic=False)
    assert exact_result['changed'] is True
    assert len(lib.books()) == 2
    assert len(openai_calls) == calls_before


def test_cli_refuses_low_disk_and_reports_disk_in_status_and_storage(tmp_path, monkeypatch, capsys):
    root = tmp_path / 'books'
    make_book(root / 'Alpha' / 'Alpha.docx')
    space = [500_000_000]
    monkeypatch.setattr(disk_guard, 'default_free_space', lambda _p: space[0])

    # CLI sync --exact --json refuses with exit code 1 and structured JSON on stderr.
    monkeypatch.setattr(sys, 'argv', ['library', '--root', str(root), 'sync', '--exact', '--json'])
    assert cli.main() == 1
    captured = capsys.readouterr()
    assert captured.out == ''
    err_payload = json.loads(captured.err)
    assert err_payload['code'] == 'insufficient_disk_space'
    assert err_payload['disk']['free_bytes'] == 500_000_000
    assert err_payload['disk']['safety_margin_bytes'] == DEFAULT_SAFETY_MARGIN_BYTES
    assert 'Nothing was written' in err_payload['error']
    assert not (root / '.library').exists()

    # Plain-text CLI sync also prints readable explanation with numbers.
    monkeypatch.setattr(sys, 'argv', ['library', '--root', str(root), 'sync', '--exact'])
    assert cli.main() == 1
    captured = capsys.readouterr()
    assert 'Error: Not enough free disk space' in captured.err
    assert '500 MB' in captured.err
    assert '1 GB' in captured.err

    # Allow sync, then verify CLI status --json and storage --json both report disk estimates.
    space[0] = 50_000_000_000
    monkeypatch.setattr(sys, 'argv', ['library', '--root', str(root), 'sync', '--exact', '--json'])
    assert cli.main() == 0
    capsys.readouterr()

    monkeypatch.setattr(sys, 'argv', ['library', '--root', str(root), 'status', '--json'])
    assert cli.main() == 0
    status_out = json.loads(capsys.readouterr().out)
    assert status_out['disk']['free_bytes'] == 50_000_000_000
    assert status_out['disk']['estimates']['exact_peak_bytes'] > 0
    assert status_out['disk']['estimates']['semantic_peak_bytes'] > 0

    monkeypatch.setattr(sys, 'argv', ['library', '--root', str(root), 'storage', '--json'])
    assert cli.main() == 0
    storage_out = json.loads(capsys.readouterr().out)
    assert storage_out['disk'] == status_out['disk']


def test_web_interface_refuses_sync_and_metadata_refresh_with_507(tmp_path):
    root = tmp_path / 'books'
    make_book(root / 'Alpha' / 'Alpha.docx')
    space = [50_000_000_000]
    lib = Library(root, free_space=lambda _p: space[0])
    lib.sync(semantic=False)
    work_id = lib.books()[0]['id']

    with TestClient(create_app(lib, enable_intake_worker=False), base_url=ORIGIN) as client:
        status_page = client.get('/api/ui/status')
        assert status_page.status_code == 200
        status_data = status_page.json()['data']
        assert status_data['status']['disk']['free_bytes'] == 50_000_000_000
        assert status_data['status']['disk']['readable']['safety_margin'] == '1 GB'

        # Add a new book and drop free space so POST /api/ui/sync refuses with 507.
        make_book(root / 'Beta' / 'Beta.docx')
        before = tree_snapshot(root)
        space[0] = 400_000_000
        csrf = client.get('/api/ui/bootstrap').json()['csrf']
        headers = {'Origin': ORIGIN, 'X-CSRF-Token': csrf}

        refused = client.post('/api/ui/sync', json={'fields': {}}, headers=headers)
        assert refused.status_code == 507
        payload = refused.json()
        assert payload['page'] == 'status'
        assert payload['data']['synced'] is False
        assert 'Not enough free disk space' in payload['data']['error']
        assert '400 MB' in payload['data']['error']
        assert payload['data']['status']['disk']['free_bytes'] == 400_000_000
        assert tree_snapshot(root) == before

        # Metadata edit saves durable curation, then returns 507 explaining refresh refusal.
        meta_refused = client.post(
            f'/api/ui/metadata/{work_id}',
            json={
                'fields': {
                    'work_id': work_id,
                    'section_offset': '0',
                    'field': 'notes',
                    'value': 'Durable editorial note.',
                    'evidence': 'Verified on opening page.',
                }
            },
            headers=headers,
        )
        assert meta_refused.status_code == 507
        assert 'correction was saved' in meta_refused.json()['error']
        assert 'Not enough free disk space' in meta_refused.json()['error']
        assert len(lib._curation()) == 1


def test_intake_jobs_refuse_exact_semantic_and_refresh_without_writing_or_reserving(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    source = make_book(root / 'Alpha' / 'Alpha.docx', chapters=2, repeats=4)
    space = [500_000_000]
    lib = Library(root, free_space=lambda _p: space[0])
    accept_budget(
        lib,
        initial_usd='50',
        monthly_usd='25',
        timezone='America/Chicago',
        approval_evidence='Synthetic fixture accepts limits.',
    )
    set_review_default(lib, True)
    sem.configure_engine(lib, 'openai', approval_evidence='Synthetic fixture authorizes OpenAI.')

    openai_calls = fake_openai(monkeypatch, lib.state)
    reserve_calls = []
    original_reserve = Budget.reserve

    def spy_reserve(self, *args, **kwargs):
        reserve_calls.append((args, kwargs))
        return original_reserve(self, *args, **kwargs)

    monkeypatch.setattr(Budget, 'reserve', spy_reserve)

    job = intake.enqueue_intake(lib, source.parent, {'provider': 'local', 'metadata': {'title': 'Alpha'}})

    # Stage 1: exact indexing refused on low disk -> job pauses with readable numbers, 0 index files written.
    assert intake.run_next(lib) is True
    paused_exact = intake.intake_status(lib, job['id'])
    assert paused_exact['status'] == 'paused'
    assert paused_exact['reason_code'] == 'disk_space'
    assert 'Not enough free disk space' in paused_exact['reason']
    assert '500 MB' in paused_exact['reason']
    assert paused_exact['disk_guard']['build'] == 'exact'
    assert not lib._active()
    assert not list((lib.state / 'generations').glob('*.sqlite3')) if (lib.state / 'generations').exists() else True
    assert reserve_calls == []
    assert openai_calls == []

    # Resuming via API or web while disk is still too low immediately refuses with 507.
    with pytest.raises(InsufficientDiskSpace):
        intake.resume_intake(lib, job['id'], paused_exact['version'])
    with TestClient(create_app(lib, enable_intake_worker=False), base_url=ORIGIN) as client:
        csrf = client.get('/api/ui/bootstrap').json()['csrf']
        web_resume = client.post(
            f"/api/ui/intake/{job['id']}/resume",
            json={'fields': {'version': str(paused_exact['version'])}},
            headers={'Origin': ORIGIN, 'X-CSRF-Token': csrf},
        )
        assert web_resume.status_code == 507
        assert web_resume.json()['page'] == 'intake_detail'
        assert 'Not enough free disk space' in web_resume.json()['data']['error']

    # Free enough space for exact build; resume and run exact indexing stage.
    space[0] = 50_000_000_000
    resumed = intake.resume_intake(lib, job['id'], paused_exact['version'])
    assert resumed['status'] == 'queued'
    assert intake.run_next(lib) is True
    after_exact = intake.intake_status(lib, job['id'])
    assert after_exact['readiness']['text'] == 'ready'
    assert after_exact['stage'] == 'semantic'

    # Stage 2: drop free space before semantic indexing -> refused before writing or reserving paid funds!
    space[0] = 500_000_000
    assert intake.run_next(lib) is True
    paused_sem = intake.intake_status(lib, job['id'])
    assert paused_sem['status'] == 'paused'
    assert paused_sem['reason_code'] == 'disk_space'
    assert paused_sem['readiness']['text'] == 'ready'
    assert paused_sem['readiness']['semantic'] == 'pending'
    assert 'semantic index build' in paused_sem['reason']
    assert 'no paid requests were started' in paused_sem['reason']
    assert not (lib.state / 'semantic').exists()
    assert reserve_calls == []
    assert openai_calls == []
    assert Budget(lib.state).report()['requests'] == 0
    # Worker does not spin-retry a disk-paused job.
    assert intake.run_next(lib) is False

    # Free space -> resume -> semantic stage completes!
    space[0] = 50_000_000_000
    intake.resume_intake(lib, job['id'], paused_sem['version'])
    assert intake.run_next(lib) is True
    after_sem = intake.intake_status(lib, job['id'])
    assert after_sem['readiness']['semantic'] == 'ready'
    assert after_sem['stage'] == 'reviewing'
    assert len(openai_calls) >= 1

    # Stage 3: refresh after saved review changes refuses cleanly on low disk without losing changes.
    monkeypatch.setattr(
        'book_library.review_ai.suggest',
        lambda *_a, **_kw: {'status': 'complete', 'suggestions': [], 'unresolved': [], 'assessments': [], 'warnings': [], 'model': 'fixture', 'cost': None},
    )
    # Mark refresh_pending directly after a curation edit to test _refresh guard deterministically.
    lib.annotate(
        after_sem['work_ids'][0],
        {'field': 'notes', 'value': 'Saved intake review note.', 'evidence': 'Checked fixture.', 'origin': 'user', 'status': 'confirmed'},
    )
    job_path = intake._path(lib, job['id'])
    stored = json.loads(job_path.read_text())
    stored['refresh_pending'] = True
    stored['reviewed_since_refresh'] = intake.REFRESH_BATCH_SIZE
    job_path.write_text(json.dumps(stored))

    space[0] = 500_000_000
    assert intake.run_next(lib) is True
    paused_refresh = intake.intake_status(lib, job['id'])
    assert paused_refresh['status'] == 'paused'
    assert paused_refresh['reason_code'] == 'disk_space'
    assert 'Saved changes are retained' in paused_refresh['reason']
    assert paused_refresh['refresh_error']
    assert len(lib._curation()) == 1
    assert intake.run_next(lib) is False


def test_review_apply_retains_correction_and_reports_disk_refusal(tmp_path):
    root = tmp_path / 'books'
    make_book(root / 'Alpha' / 'Alpha.docx')
    space = [50_000_000_000]
    lib = Library(root, free_space=lambda _p: space[0])
    lib.sync(semantic=False)
    work_id = lib.books()[0]['id']
    ctx = lib.review_context(work_id)
    draft = lib.save_review_draft(
        work_id,
        {'title': {'value': 'Revised Synthetic Title', 'evidence': 'Title page.', 'verified': True}},
        revision=ctx['revision'],
        expected_version=0,
    )

    space[0] = 500_000_000
    receipt = lib.apply_review(
        work_id,
        ['title'],
        revision=draft['revision'],
        expected_version=draft['version'],
        request_id='req-disk-refusal-1',
    )
    assert receipt['saved'] is True
    assert receipt['refresh_pending'] is True
    assert 'Not enough free disk space' in receipt['refresh_error']
    assert receipt['disk_guard']['free_bytes'] == 500_000_000
    assert len(lib._curation()) == 1


def test_estimate_index_refuses_on_low_disk_and_oserror_handled_cleanly(tmp_path):
    root = tmp_path / 'books'
    make_book(root / 'Alpha' / 'Alpha.docx')
    space = [50_000_000_000]
    lib = Library(root, free_space=lambda _p: space[0])
    lib.sync(semantic=False)

    # Low disk refuses estimate_index before creating semantic/ directory or cache.
    before = tree_snapshot(lib.state)
    space[0] = 500_000_000
    with pytest.raises(InsufficientDiskSpace, match='semantic snapshot preparation'):
        sem.estimate_index(lib, engine='openai')
    assert not (lib.state / 'semantic').exists()
    assert tree_snapshot(lib.state) == before

    # Unchanged library no-op sync succeeds without writing even when disk is low.
    unchanged = lib.sync(semantic=False)
    assert unchanged['changed'] is False
    assert tree_snapshot(lib.state) == before

    # OSError from OS disk probe degrades cleanly in read-only reports and blocks builds.
    def failing_probe(_path):
        raise OSError('Simulated unavailable filesystem')

    broken = Library(root, free_space=failing_probe)
    report = broken.status()['disk']
    assert report['free_bytes'] is None
    assert report['estimates']['exact_fits'] is None
    assert report['readable']['free'] == 'Unavailable'
    assert 'could not be read' in report['error']
    assert storage(broken)['disk'] == report
    with pytest.raises(OSError):
        check_build_space(broken, 'exact')


def test_corrupt_pointers_symlink_traversal_and_engine_scaling(tmp_path):
    root = tmp_path / 'books'
    make_book(root / 'Alpha' / 'Alpha.docx', chapters=4, repeats=8)
    lib = Library(root, free_space=lambda _p: 50_000_000_000)
    lib.sync(semantic=False)

    # OpenAI (3072-dim) initial semantic estimate exceeds local (384-dim) estimate.
    openai_est = disk_space_report(lib, engine='openai')['estimates']['semantic_peak_bytes']
    local_est = disk_space_report(lib, engine='local')['estimates']['semantic_peak_bytes']
    assert openai_est > local_est

    # Corrupt current.json falls back cleanly to scanning retained generations on disk.
    from book_library import exact_index

    active = lib._active()
    gen_root = lib.state / 'generations'
    if exact_index.is_sharded_active(active):
        manifest = exact_index.load_active_manifest(lib, active)
        gen_size = (gen_root / active['manifest']).stat().st_size + sum(
            (gen_root / entry['shard_file']).stat().st_size for entry in manifest['works'].values()
        )
    else:
        gen_size = (gen_root / active['database']).stat().st_size
    (lib.state / 'current.json').write_text('{corrupt')
    fallback = disk_space_report(lib)
    assert fallback['estimates']['basis']['current_exact_generation_bytes'] == gen_size

    # Path traversal and symlinks in semantic/current.json are ignored safely.
    outside = tmp_path / 'outside.bin'
    outside.write_bytes(b'x' * 5_000_000)
    sem_root = lib.state / 'semantic'
    (sem_root / 'generations' / 'sem_0123456789abcdef0123').mkdir(parents=True)
    link_index = sem_root / 'generations' / 'sem_0123456789abcdef0123' / 'index.usearch'
    link_index.symlink_to(outside)
    (sem_root / 'current.json').write_text(
        json.dumps({'index_file': '../outside.bin', 'windows_file': 'generations/sem_0123456789abcdef0123/index.usearch'})
    )
    safe_report = disk_space_report(lib)
    assert safe_report['estimates']['basis']['current_semantic_index_bytes'] == 0
    assert safe_report['estimates']['basis']['current_semantic_snapshot_bytes'] == 0


def test_initial_semantic_peak_includes_pending_sources_and_blocks_combined_sync(tmp_path):
    root = tmp_path / 'books'
    make_book(root / 'Alpha' / 'Alpha.docx', chapters=1, repeats=1)
    space = [50_000_000_000]
    lib = Library(root, free_space=lambda _p: space[0])
    lib.sync(semantic=False)
    enable_openai_semantic(lib)

    before_pending = disk_space_report(lib)['estimates']
    assert before_pending['basis']['current_semantic_index_bytes'] == 0

    # Add a much larger unindexed book before any semantic index exists.
    make_book(root / 'Large' / 'Large.docx', chapters=18, repeats=25)
    after_pending = disk_space_report(lib)['estimates']
    assert after_pending['basis']['pending_source_bytes'] > 0
    assert after_pending['semantic_peak_bytes'] > before_pending['semantic_peak_bytes'] * 2

    # Combined sync refuses before writing anything when space only fits the old small estimate.
    space[0] = DEFAULT_SAFETY_MARGIN_BYTES + after_pending['combined_peak_bytes'] - 1
    before_files = tree_snapshot(root)
    with pytest.raises(InsufficientDiskSpace, match='exact and semantic index build'):
        lib.sync(semantic=True)
    assert tree_snapshot(root) == before_files


def test_engine_switch_does_not_reuse_smaller_engine_artifacts(tmp_path):
    root = tmp_path / 'books'
    make_book(root / 'Alpha' / 'Alpha.docx', chapters=6, repeats=10)
    lib = Library(root, free_space=lambda _p: 50_000_000_000)
    lib.sync(semantic=False)

    baseline_openai = disk_space_report(lib, engine='openai')['estimates']['semantic_peak_bytes']

    # Publish a tiny synthetic local semantic generation (384-dim).
    sem_root = lib.state / 'semantic'
    gen_dir = sem_root / 'generations' / 'sem_0123456789abcdef0123'
    snap_dir = sem_root / 'snapshots'
    cache_dir = sem_root / 'cache' / 'localhash'
    gen_dir.mkdir(parents=True)
    snap_dir.mkdir(parents=True)
    cache_dir.mkdir(parents=True)
    (gen_dir / 'index.usearch').write_bytes(b'x' * 10_000)
    (snap_dir / ('a' * 64 + '.sqlite3')).write_bytes(b'y' * 5_000)
    (cache_dir / 'content.sqlite3').write_bytes(b'z' * 10_000)
    (sem_root / 'current.json').write_text(
        json.dumps(
            {
                'generation': 'sem_0123456789abcdef0123',
                'engine': 'local',
                'index_file': 'generations/sem_0123456789abcdef0123/index.usearch',
                'windows_file': 'snapshots/' + 'a' * 64 + '.sqlite3',
                'coverage_books': 1,
            }
        )
    )

    # Requesting openai must NOT reuse the 10 KB local index or local cache.
    switched_openai = disk_space_report(lib, engine='openai')['estimates']['semantic_peak_bytes']
    assert switched_openai == baseline_openai
    assert switched_openai > 100_000

    # Requesting local still derives from the published local artifacts.
    same_local = disk_space_report(lib, engine='local')['estimates']['semantic_peak_bytes']
    assert 15_000 <= same_local < switched_openai


def test_sync_with_invalid_semantic_engine_config_keeps_exact_working(tmp_path):
    root = tmp_path / 'books'
    make_book(root / 'Alpha' / 'Alpha.docx')
    lib = Library(root, free_space=lambda _p: 50_000_000_000)
    lib.sync(semantic=False)

    cfg_path = lib.state / 'config.json'
    cfg = json.loads(cfg_path.read_text()) if cfg_path.exists() else {}
    cfg['semantic'] = {'enabled': True, 'full_build_approved': True, 'engine': 'unsupported-engine'}
    cfg_path.write_text(json.dumps(cfg))

    # Up-to-date exact + invalid semantic engine must not crash sync().
    unchanged = lib.sync(semantic=True)
    assert unchanged['changed'] is False
    assert unchanged['semantic']['state'] == 'pending'
    assert unchanged['semantic']['exact_search_available'] is True

    # New book + invalid semantic engine still completes exact indexing and reports semantic error.
    make_book(root / 'Beta' / 'Beta.docx')
    updated = lib.sync(semantic=True)
    assert updated['changed'] is True
    assert len(lib.books()) == 2
    assert updated['semantic']['state'] == 'pending'
    assert updated['semantic']['exact_search_available'] is True


def make_distinct_book(path: Path, *, chapters: int = 16, words_per_para: int = 40, seed: str = 'river') -> Path:
    paragraphs: list = []
    for i in range(1, chapters + 1):
        paragraphs.append(('Heading1', f'Chapter {i}: Synthetic {seed.title()} Study'))
        for j in range(1, 5):
            words = ' '.join(f'{seed}{i}_{j}_{k} copper heron willow timber stone' for k in range(words_per_para))
            paragraphs.append(f'Chapter {i} section {j}. {words}.')
    return docx(path, paragraphs)


def test_semantic_estimate_tracks_changed_existing_book_after_exact_sync_and_preserves_reuse(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    alpha = make_book(root / 'Alpha' / 'Alpha.docx', chapters=1, repeats=1)
    beta = make_book(root / 'Beta' / 'Beta.docx', chapters=1, repeats=1)
    space = [50_000_000_000]
    lib = Library(root, free_space=lambda _p: space[0])
    lib.sync(semantic=False)
    enable_openai_semantic(lib)
    openai_calls = fake_openai(monkeypatch, lib.state)
    reserve_calls = []
    original_reserve = Budget.reserve

    def spy_reserve(self, *args, **kwargs):
        reserve_calls.append((args, kwargs))
        return original_reserve(self, *args, **kwargs)

    monkeypatch.setattr(Budget, 'reserve', spy_reserve)

    first_sem = sem.build_index(lib)
    assert first_sem['coverage_books'] == 2
    covered_report = disk_space_report(lib)['estimates']
    # Fully covered books reuse existing index/snapshot with zero cache growth.
    idx_bytes = covered_report['basis']['current_semantic_index_bytes']
    snap_bytes = covered_report['basis']['current_semantic_snapshot_bytes']
    assert covered_report['semantic_peak_bytes'] <= int((idx_bytes + snap_bytes) * 1.2) + 16

    # Replace Beta in place with substantially more text and run an exact-only sync.
    # Now pending_source_bytes == 0 and ready_works == coverage_books == 2.
    make_distinct_book(beta, chapters=18, words_per_para=35, seed='meadow')
    lib.sync(semantic=False)
    changed_report = disk_space_report(lib)['estimates']
    assert changed_report['basis']['pending_source_bytes'] == 0
    assert len(lib.books()) == 2
    assert changed_report['semantic_peak_bytes'] > covered_report['semantic_peak_bytes'] * 5

    # Leaving Alpha unchanged preserves reuse: growing Beta alone estimates strictly
    # less than replacing both Alpha and Beta with equally large books.
    peak_after_beta_growth = changed_report['semantic_peak_bytes']
    before_refusal = tree_snapshot(lib.state)
    reserves_before = len(reserve_calls)
    calls_before = len(openai_calls)
    space[0] = DEFAULT_SAFETY_MARGIN_BYTES + covered_report['semantic_peak_bytes'] + 50_000
    assert space[0] - DEFAULT_SAFETY_MARGIN_BYTES < peak_after_beta_growth
    with pytest.raises(InsufficientDiskSpace, match='semantic index build'):
        sem.build_index(lib)
    assert tree_snapshot(lib.state) == before_refusal
    assert len(reserve_calls) == reserves_before
    assert len(openai_calls) == calls_before

    # Replacing Alpha too raises the estimate further since neither book is reusable now.
    space[0] = 50_000_000_000
    make_distinct_book(alpha, chapters=18, words_per_para=35, seed='harbor')
    lib.sync(semantic=False)
    both_changed_report = disk_space_report(lib)['estimates']
    assert both_changed_report['semantic_peak_bytes'] > peak_after_beta_growth


def test_intake_semantic_estimate_includes_newly_authorized_book_and_excludes_unrelated_books(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    make_book(root / 'Alpha' / 'Alpha.docx', chapters=1, repeats=1)
    space = [50_000_000_000]
    lib = Library(root, free_space=lambda _p: space[0])
    lib.sync(semantic=False)
    enable_openai_semantic(lib)
    openai_calls = fake_openai(monkeypatch, lib.state)
    reserve_calls = []
    original_reserve = Budget.reserve

    def spy_reserve(self, *args, **kwargs):
        reserve_calls.append((args, kwargs))
        return original_reserve(self, *args, **kwargs)

    monkeypatch.setattr(Budget, 'reserve', spy_reserve)

    # Publish a small semantic generation covering Alpha only.
    sem.build_index(lib)
    alpha_only_peak = disk_space_report(lib)['estimates']['semantic_peak_bytes']

    # Add an unrelated large exact-only book AND a newly authorized intake book.
    make_distinct_book(root / 'Unrelated' / 'Unrelated.docx', chapters=22, words_per_para=40, seed='quarry')
    incoming = make_distinct_book(root / 'Incoming' / 'Incoming.docx', chapters=14, words_per_para=35, seed='orchard')
    job = intake.enqueue_intake(lib, incoming.parent, {'provider': 'local', 'metadata': {'title': 'Incoming'}})

    # Stage 1: exact indexing completes; pending_source_bytes is now 0.
    assert intake.run_next(lib) is True
    after_exact = intake.intake_status(lib, job['id'])
    assert after_exact['stage'] == 'semantic'

    incoming_fids = sem.intake_file_ids(lib, after_exact['files'])
    intake_peak = disk_space_report(lib, engine='openai', scope='intake', allowed_file_ids=incoming_fids)['estimates']['semantic_peak_bytes']
    whole_peak = disk_space_report(lib, engine='openai', scope='whole_library')['estimates']['semantic_peak_bytes']
    assert intake_peak > alpha_only_peak * 4
    assert intake_peak < whole_peak

    # Free space above the old Alpha-only peak, but below the new intake peak -> refused!
    space[0] = DEFAULT_SAFETY_MARGIN_BYTES + alpha_only_peak + 50_000
    assert space[0] - DEFAULT_SAFETY_MARGIN_BYTES < intake_peak
    reserves_before = len(reserve_calls)
    calls_before = len(openai_calls)
    assert intake.run_next(lib) is True
    paused = intake.intake_status(lib, job['id'])
    assert paused['status'] == 'paused'
    assert paused['reason_code'] == 'disk_space'
    assert 'semantic index build' in paused['reason']
    assert len(reserve_calls) == reserves_before
    assert len(openai_calls) == calls_before

    # Resuming while space is still below intake_peak immediately refuses too.
    with pytest.raises(InsufficientDiskSpace, match='semantic index build'):
        intake.resume_intake(lib, job['id'], paused['version'])

    # Controlled known-weight projection: assert exact closed-form bytes from Alpha
    # and Incoming alone, and verify Unrelated contributes zero bytes even when scaled 10x.
    def controlled_intake_peak(unrelated_weight: int) -> tuple[int, int]:
        ctrl_root = tmp_path / f'ctrl_{unrelated_weight}'
        ctrl_root.mkdir()
        ctrl_lib = Library(ctrl_root, free_space=lambda _p: 50_000_000_000)
        state = ctrl_lib.state
        ext = state / 'extractions'
        gens = state / 'generations'
        sem_root = state / 'semantic'
        gen_dir = sem_root / 'generations' / 'sem_ctrl01'
        snap_dir = sem_root / 'snapshots'
        cfg = {'engine': 'openai', 'model': 'text-embedding-3-large', 'dimensions': 3072}
        cache_dir = sem_root / 'cache' / disk_guard._canonical_hash(cfg)
        for folder in (ext, gens, gen_dir, snap_dir, cache_dir):
            folder.mkdir(parents=True)

        alpha_w, incoming_w = 1_000, 4_000
        total_w = alpha_w + incoming_w + unrelated_weight
        exact_bytes_per_weight = 100
        (ext / 'sha_a-v2.json.gz').write_bytes(b'a' * alpha_w)
        (ext / 'sha_i-v2.json.gz').write_bytes(b'i' * incoming_w)
        files_map = {
            'f_alpha': {'id': 'f_alpha', 'work_id': 'w_alpha', 'path': str(ctrl_root / 'Alpha.docx'), 'size': alpha_w, 'sha256': 'sha_a', 'cache': 'sha_a-v2.json.gz', 'available': True, 'state': 'ready'},
            'f_incoming': {'id': 'f_incoming', 'work_id': 'w_incoming', 'path': str(ctrl_root / 'Incoming.docx'), 'size': incoming_w, 'sha256': 'sha_i', 'cache': 'sha_i-v2.json.gz', 'available': True, 'state': 'ready'},
        }
        if unrelated_weight > 0:
            (ext / 'sha_u-v2.json.gz').write_bytes(b'u' * unrelated_weight)
            files_map['f_unrelated'] = {'id': 'f_unrelated', 'work_id': 'w_unrelated', 'path': str(ctrl_root / 'Unrelated.docx'), 'size': unrelated_weight, 'sha256': 'sha_u', 'cache': 'sha_u-v2.json.gz', 'available': True, 'state': 'ready'}
        (state / 'catalog.json').write_text(json.dumps({'files': files_map, 'works': {}}))
        (gens / 'gen_ctrl.sqlite3').write_bytes(b'g' * (total_w * exact_bytes_per_weight))
        (state / 'current.json').write_text(json.dumps({'generation': 'gen_ctrl', 'database': 'gen_ctrl.sqlite3', 'curation_hash': ''}))
        (gen_dir / 'index.usearch').write_bytes(b'x' * 50_000)
        from book_library.storage import open_sqlite

        with open_sqlite(snap_dir / 'snap_ctrl.sqlite3') as sdb:
            sdb.execute('CREATE TABLE windows(ordinal INTEGER PRIMARY KEY, work_id TEXT, text_hash TEXT)')
            sdb.execute('INSERT INTO windows VALUES(?, ?, ?)', (0, 'w_alpha', 'hash_alpha_001'))
            sdb.commit()
        with open_sqlite(cache_dir / 'content.sqlite3') as cdb:
            cdb.execute('CREATE TABLE vectors(text_hash TEXT PRIMARY KEY, dimensions INTEGER, vector BLOB, origin TEXT)')
            cdb.execute('INSERT INTO vectors VALUES(?, ?, ?, ?)', ('hash_alpha_001', 3072, b'\x00' * 12288, 'test'))
            cdb.commit()
        snap_ctrl_bytes = (snap_dir / 'snap_ctrl.sqlite3').stat().st_size
        (sem_root / 'current.json').write_text(
            json.dumps(
                {
                    'generation': 'sem_ctrl01',
                    'exact_generation': 'gen_ctrl',
                    'engine': 'openai',
                    'config': cfg,
                    'index_file': 'generations/sem_ctrl01/index.usearch',
                    'windows_file': 'snapshots/snap_ctrl.sqlite3',
                    'windows': 1,
                    'authorized_files': {'f_alpha': {'sha256': 'sha_a'}},
                    'coverage_books': 1,
                }
            )
        )
        intake_est = disk_space_report(ctrl_lib, engine='openai', scope='intake', allowed_file_ids=['f_incoming'])['estimates']['semantic_peak_bytes']
        whole_est = disk_space_report(ctrl_lib, engine='openai', scope='whole_library')['estimates']['semantic_peak_bytes']
        return intake_est, whole_est, snap_ctrl_bytes

    # Exact closed-form peak for Alpha (reused, cached in content.sqlite3) + Incoming (400 KB exact share, 4x Alpha),
    # including the sharded manifest written on upgrade (generation.json + current.json):
    # reused: idx=50_000, snap=snap_ctrl_bytes, cache_growth=0
    # uncovered Incoming: exact=400_000, ratios=(0.65, 0.25, 0.85) -> (260_000, 100_000, 340_000)
    intake_no_unrelated, whole_no_unrelated, snap_bytes = controlled_intake_peak(0)
    manifest_budget = sem._estimate_sharded_manifest_bytes(2, ['f_alpha', 'f_incoming']) * 2
    expected_alpha_plus_incoming = (
        math.ceil((50_000 + 260_000) * disk_guard.SEMANTIC_INDEX_PEAK_MULTIPLIER)
        + math.ceil((snap_bytes + 100_000) * disk_guard.SEMANTIC_SNAPSHOT_PEAK_MULTIPLIER)
        + manifest_budget
        + 340_000
    )
    intake_small_unrelated, whole_small_unrelated, _ = controlled_intake_peak(5_000)
    intake_huge_unrelated, whole_huge_unrelated, _ = controlled_intake_peak(50_000)
    assert intake_no_unrelated == expected_alpha_plus_incoming
    assert intake_small_unrelated == expected_alpha_plus_incoming
    assert intake_huge_unrelated == expected_alpha_plus_incoming
    assert whole_huge_unrelated > whole_small_unrelated > whole_no_unrelated


def test_exact_sync_at_exact_fit_does_not_abort_after_extraction_writes(tmp_path):
    root = tmp_path / 'books'
    make_book(root / 'Alpha' / 'Alpha.docx', chapters=2, repeats=4)
    lib = Library(root, free_space=lambda _p: 50_000_000_000)
    lib.sync(semantic=False)

    # Add a new book and measure its pre-write exact peak.
    make_distinct_book(root / 'Beta' / 'Beta.docx', chapters=8, words_per_para=20, seed='cedar')
    peak = disk_space_report(lib)['estimates']['exact_peak_bytes']
    baseline_state_bytes = sum(p.stat().st_size for p in lib.state.rglob('*') if p.is_file())
    initial_free = DEFAULT_SAFETY_MARGIN_BYTES + peak

    # Simulate a real filesystem whose free space drops as extraction writes files.
    def shrinking_free_space(_path):
        current_state_bytes = sum(p.stat().st_size for p in lib.state.rglob('*') if p.is_file())
        consumed = max(0, current_state_bytes - baseline_state_bytes)
        return max(0, initial_free - consumed)

    tight_lib = Library(root, free_space=shrinking_free_space)
    result = tight_lib.sync(semantic=False)
    assert result['changed'] is True
    assert len(tight_lib.books()) == 2


def test_combined_sync_post_exact_semantic_refusal_reports_exact_published_truthfully(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    make_book(root / 'Alpha' / 'Alpha.docx', chapters=2, repeats=4)
    space = [50_000_000_000]
    lib = Library(root, free_space=lambda _p: space[0])
    lib.sync(semantic=False)
    enable_openai_semantic(lib)
    openai_calls = fake_openai(monkeypatch, lib.state)
    reserve_calls = []
    original_reserve = Budget.reserve

    def spy_reserve(self, *args, **kwargs):
        reserve_calls.append((args, kwargs))
        return original_reserve(self, *args, **kwargs)

    monkeypatch.setattr(Budget, 'reserve', spy_reserve)

    sem.build_index(lib)
    first_exact_gen = lib._active()['generation']
    make_book(root / 'Beta' / 'Beta.docx', chapters=3, repeats=5)

    # Allow combined pre-check and exact publication, then drop free space once the
    # new exact generation is published (simulating concurrent disk consumption).
    def drop_after_exact_publish(_path):
        current_gen = lib._active().get('generation')
        if current_gen and current_gen != first_exact_gen:
            return 500_000_000
        return 50_000_000_000

    dynamic_lib = Library(root, free_space=drop_after_exact_publish)
    semantic_before = tree_snapshot(lib.state / 'semantic')
    reserves_before = len(reserve_calls)
    calls_before = len(openai_calls)
    with pytest.raises(InsufficientDiskSpace) as exc_info:
        dynamic_lib.sync(semantic=True)

    exc = exc_info.value
    message = str(exc)
    assert 'exact index remains available' in message
    assert 'Nothing was written' not in message
    assert 'No semantic files were written, and no paid requests were started.' in message
    assert exc.details.get('exact_published') is True
    assert dynamic_lib._active()['generation'] != first_exact_gen
    assert len(dynamic_lib.books()) == 2
    assert tree_snapshot(lib.state / 'semantic') == semantic_before
    assert len(reserve_calls) == reserves_before
    assert len(openai_calls) == calls_before


def test_retitled_book_after_exact_sync_budgets_vector_cache_growth(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    make_distinct_book(root / 'Alpha' / 'Alpha.docx', chapters=8, words_per_para=20, seed='alder')
    make_distinct_book(root / 'Beta' / 'Beta.docx', chapters=8, words_per_para=20, seed='birch')
    space = [50_000_000_000]
    lib = Library(root, free_space=lambda _p: space[0])
    lib.sync(semantic=False)
    enable_openai_semantic(lib)
    openai_calls = fake_openai(monkeypatch, lib.state)
    reserve_calls = []
    original_reserve = Budget.reserve

    def spy_reserve(self, *args, **kwargs):
        reserve_calls.append((args, kwargs))
        return original_reserve(self, *args, **kwargs)

    monkeypatch.setattr(Budget, 'reserve', spy_reserve)

    first_sem = sem.build_index(lib)
    covered_peak = disk_space_report(lib)['estimates']['semantic_peak_bytes']
    books = {b['title']: b['id'] for b in lib.books()}
    alpha_id, beta_id = books['Alpha'], books['Beta']

    # Non-embedding curation (notes) + exact-only sync preserves reuse (no spurious cache growth).
    lib.annotate(beta_id, {'field': 'notes', 'value': 'Editorial note only.', 'evidence': 'Fixture.', 'origin': 'user', 'status': 'confirmed'})
    lib.sync(semantic=False)
    assert disk_space_report(lib)['estimates']['semantic_peak_bytes'] == covered_peak

    # Re-publish semantic on the current exact generation so the published exact generation is retained
    # alongside the post-retitle exact generation, allowing a real Path A vs Path B comparison.
    baseline_sem = sem.build_index(lib)
    baseline_exact_dir = lib.state / 'generations' / baseline_sem['exact_generation']
    baseline_exact_file = lib.state / 'generations' / f"{baseline_sem['exact_generation']}.sqlite3"
    baseline_exact_artifact = baseline_exact_dir if baseline_exact_dir.is_dir() else baseline_exact_file
    assert baseline_exact_artifact.exists()
    covered_peak = disk_space_report(lib)['estimates']['semantic_peak_bytes']

    # Retitling Beta changes window headers -> detected before exact sync (pending curation)
    # AND after exact-only sync even though Beta.docx sha256 is unchanged.
    lib.annotate(beta_id, {'field': 'title', 'value': 'Renamed Beta River Volume', 'evidence': 'Title page.', 'origin': 'user', 'status': 'confirmed'})
    pending_retitle_peak = disk_space_report(lib)['estimates']['semantic_peak_bytes']
    assert pending_retitle_peak > covered_peak

    lib.sync(semantic=False)
    # Path A: previous exact generation is still present on disk and compared directly.
    assert baseline_exact_artifact.exists()
    retitled_report = disk_space_report(lib)['estimates']
    assert retitled_report['basis']['pending_source_bytes'] == 0
    retitled_peak = retitled_report['semantic_peak_bytes']
    assert retitled_peak > covered_peak

    # Path B: remove the retained baseline exact generation and confirm
    # published snapshot header comparison independently detects the same retitle.
    if baseline_exact_artifact.is_dir():
        shutil.rmtree(baseline_exact_artifact)
    else:
        baseline_exact_artifact.unlink()
    assert not baseline_exact_artifact.exists()
    assert disk_space_report(lib)['estimates']['semantic_peak_bytes'] == retitled_peak

    # Space that only held the old covered peak refuses the semantic build before writing or reserving.
    before_refusal = tree_snapshot(lib.state)
    reserves_before = len(reserve_calls)
    calls_before = len(openai_calls)
    space[0] = DEFAULT_SAFETY_MARGIN_BYTES + covered_peak
    with pytest.raises(InsufficientDiskSpace, match='semantic index build'):
        sem.build_index(lib)
    assert tree_snapshot(lib.state) == before_refusal
    assert len(reserve_calls) == reserves_before
    assert len(openai_calls) == calls_before

    # Retitling Alpha too raises the peak further, proving Alpha stayed reused while only Beta changed.
    space[0] = 50_000_000_000
    lib.annotate(alpha_id, {'field': 'title', 'value': 'Renamed Alpha River Volume', 'evidence': 'Title page.', 'origin': 'user', 'status': 'confirmed'})
    lib.sync(semantic=False)
    assert disk_space_report(lib)['estimates']['semantic_peak_bytes'] > retitled_peak


def test_empty_semantic_snapshot_after_removing_last_book_enforces_floor(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    alpha = make_book(root / 'Alpha' / 'Alpha.docx', chapters=2, repeats=3)
    space = [50_000_000_000]
    lib = Library(root, free_space=lambda _p: space[0])
    lib.sync(semantic=False)
    enable_openai_semantic(lib)
    fake_openai(monkeypatch, lib.state)
    sem.build_index(lib)

    # Remove the last indexed book and run exact-only sync; old semantic index stays on disk.
    alpha.unlink()
    lib.sync(semantic=False)
    assert all(not b['available'] for b in lib.books())

    floor = disk_guard.EMPTY_SEMANTIC_SNAPSHOT_BYTES
    est = disk_space_report(lib)['estimates']
    assert est['semantic_snapshot_peak_bytes'] == floor
    assert est['semantic_peak_bytes'] >= floor

    # Snapshot guard fits at exact floor and refuses 1 byte below it.
    assert check_build_space(lib, 'semantic_snapshot', free_space=lambda _p: DEFAULT_SAFETY_MARGIN_BYTES + floor)['fits'] is True
    with pytest.raises(InsufficientDiskSpace, match='semantic snapshot preparation'):
        check_build_space(lib, 'semantic_snapshot', free_space=lambda _p: DEFAULT_SAFETY_MARGIN_BYTES + floor - 1)
    with pytest.raises(InsufficientDiskSpace, match='semantic index build'):
        check_build_space(lib, 'semantic', free_space=lambda _p: DEFAULT_SAFETY_MARGIN_BYTES + floor - 1)

    # estimate_index refuses 1 byte below the floor without writing any snapshot files.
    before = tree_snapshot(lib.state)
    space[0] = DEFAULT_SAFETY_MARGIN_BYTES + floor - 1
    with pytest.raises(InsufficientDiskSpace, match='semantic snapshot preparation'):
        sem.estimate_index(lib, engine='openai')
    assert tree_snapshot(lib.state) == before


def test_unrelated_retained_cache_never_reduces_target_cache_growth(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    book_a = make_distinct_book(root / 'BookA' / 'BookA.docx', chapters=14, words_per_para=30, seed='granite')
    lib = Library(root, free_space=lambda _p: 50_000_000_000)
    lib.sync(semantic=False)
    enable_openai_semantic(lib)
    fake_openai(monkeypatch, lib.state)
    sem.build_index(lib)

    # Simulate an interrupted first build that saved BookA's cache, snapshot, and even an
    # unpublished index.usearch without publishing semantic/current.json.
    sem_root = lib.state / 'semantic'
    (sem_root / 'current.json').unlink()
    cache_before = tree_snapshot(sem_root / 'cache')
    assert cache_before

    # Replace BookA with unrelated BookB and exact-sync.
    book_a.unlink()
    make_distinct_book(root / 'BookB' / 'BookB.docx', chapters=10, words_per_para=25, seed='basalt')
    lib.sync(semantic=False)

    # An unpublished index.usearch must NOT bypass reuse validation or zero out BookB's cache growth.
    report = disk_space_report(lib)['estimates']
    assert report['basis']['current_semantic_index_bytes'] > 0
    assert report['basis']['current_semantic_cache_bytes'] > 0
    exact_bytes = report['basis']['current_exact_generation_bytes']
    ratios = disk_guard._INITIAL_SEMANTIC_RATIOS['openai']
    ready_fids = [
        fid
        for fid, rec in lib._catalog()['files'].items()
        if rec.get('available') and rec.get('state') == 'ready'
    ]
    manifest_budget = sem._estimate_sharded_manifest_bytes(1, ready_fids) * 2
    expected_full_peak = (
        math.ceil(math.ceil(exact_bytes * ratios['index']) * disk_guard.SEMANTIC_INDEX_PEAK_MULTIPLIER)
        + math.ceil(math.ceil(exact_bytes * ratios['snapshot']) * disk_guard.SEMANTIC_SNAPSHOT_PEAK_MULTIPLIER)
        + manifest_budget
        + math.ceil(exact_bytes * ratios['cache'])
    )
    assert report['semantic_peak_bytes'] == expected_full_peak
    # Removing the unpublished generations/ folder yields the exact same full peak.
    shutil.rmtree(sem_root / 'generations')
    assert disk_space_report(lib)['estimates']['semantic_peak_bytes'] == expected_full_peak
    # Read-only inspection neither deleted the retained cache nor created -shm/-wal files.
    assert tree_snapshot(sem_root / 'cache') == cache_before

    # Positive reuse: if a verified snapshot and matching cached vectors DO exist for BookB,
    # resuming BookB credits only its own matching cached vectors (and still writes no -shm/-wal).
    sem.build_index(lib)
    (sem_root / 'current.json').unlink()
    shutil.rmtree(sem_root / 'generations')
    cache_with_b = tree_snapshot(sem_root / 'cache')
    resumed_report = disk_space_report(lib)['estimates']
    assert resumed_report['semantic_peak_bytes'] < expected_full_peak
    assert tree_snapshot(sem_root / 'cache') == cache_with_b


def test_semantic_in_writer_refusal_skips_config_repair_and_pins_exact_generation(tmp_path, monkeypatch):
    # Part 1: in-writer disk refusal must not rewrite config.json to repair openai_initial_complete.
    root = tmp_path / 'repair'
    make_book(root / 'Alpha' / 'Alpha.docx', chapters=2, repeats=4)
    probes: list[int] = [50_000_000_000]
    call_index = [0]

    def scripted_free_space(_path):
        idx = min(call_index[0], len(probes) - 1)
        call_index[0] += 1
        return probes[idx]

    lib = Library(root, free_space=scripted_free_space)
    lib.sync(semantic=False)
    enable_openai_semantic(lib)
    fake_openai(monkeypatch, lib.state)
    sem.build_index(lib)

    # Simulate crash after publishing current.json before persisting openai_initial_complete.
    cfg_path = lib.state / 'config.json'
    cfg = json.loads(cfg_path.read_text())
    cfg['semantic'].pop('openai_initial_complete', None)
    cfg_path.write_text(json.dumps(cfg))

    make_book(root / 'Beta' / 'Beta.docx', chapters=2, repeats=4)
    probes[:] = [50_000_000_000]
    call_index[0] = 0
    lib.sync(semantic=False)

    # First probe (pre-lock in build_index) passes; second probe (in-writer) refuses!
    cfg_before = cfg_path.read_bytes()
    probes[:] = [50_000_000_000, 500_000_000]
    call_index[0] = 0
    with pytest.raises(InsufficientDiskSpace, match='semantic index build'):
        sem.build_index(lib)
    assert cfg_path.read_bytes() == cfg_before
    assert 'openai_initial_complete' not in json.loads(cfg_path.read_text())['semantic']

    # Once space passes, _build_settings repairs openai_initial_complete and selects monthly scope.
    probes[:] = [50_000_000_000]
    call_index[0] = 0
    built = sem.build_index(lib)
    assert built['budget_scope'] == 'monthly'
    assert json.loads(cfg_path.read_text())['semantic']['openai_initial_complete'] is True

    # Part 2: concurrent exact sync publishing a larger generation between check_build_space
    # and _snapshot triggers a re-check against the new generation and refuses if it no longer fits
    # (or raises ExactGenerationChanged if the generation keeps changing) before any paid calls.
    race_root = tmp_path / 'race'
    make_book(race_root / 'Small' / 'Small.docx', chapters=1, repeats=1)
    race_space = [50_000_000_000]
    race_lib = Library(race_root, free_space=lambda _p: race_space[0])
    race_lib.sync(semantic=False)
    enable_openai_semantic(race_lib)
    race_calls = fake_openai(monkeypatch, race_lib.state)
    race_reserves = []
    original_reserve = Budget.reserve

    def spy_reserve(self, *args, **kwargs):
        race_reserves.append((args, kwargs))
        return original_reserve(self, *args, **kwargs)

    monkeypatch.setattr(Budget, 'reserve', spy_reserve)

    # 2a: Concurrent sync publishes a larger G2 right before _snapshot while free space fits only G1.
    # Attempt 0 catches ExactGenerationChanged; Attempt 1 re-checks G2 and raises InsufficientDiskSpace.
    small_peak = disk_space_report(race_lib)['estimates']['semantic_peak_bytes']
    original_build_config = sem._build_config
    triggered = [False]
    race_space[0] = DEFAULT_SAFETY_MARGIN_BYTES + small_peak + 50_000

    def inject_new_book_and_sync(engine, target_lib=None):
        result = original_build_config(engine, target_lib)
        if not triggered[0] and target_lib is race_lib:
            triggered[0] = True
            make_distinct_book(race_root / 'Big' / 'Big.docx', chapters=16, words_per_para=30, seed='quartz')
            saved_space = race_space[0]
            race_space[0] = 50_000_000_000
            race_lib.sync(semantic=False)
            race_space[0] = saved_space
        return result

    monkeypatch.setattr(sem, '_build_config', inject_new_book_and_sync)
    with pytest.raises(InsufficientDiskSpace) as retry_exc:
        sem.build_index(race_lib)
    # Pre-cache generation validation caught the change before writing cache, progress, or marker files,
    # and because writer(root) created semantic/writer.lock on this first attempt, the message accurately
    # states that no semantic snapshot, index, cache preparation, or paid requests were started.
    assert 'Nothing was written' not in str(retry_exc.value)
    assert 'No semantic snapshot, index, cache preparation, or paid requests were started.' in str(retry_exc.value)
    assert retry_exc.value.details.get('lock_created') is True
    assert not (race_lib.state / 'semantic' / 'snapshots').exists()
    assert not (race_lib.state / 'semantic' / 'cache').exists()
    assert not (race_lib.state / 'semantic' / 'progress.json').exists()
    assert not (race_lib.state / 'semantic' / 'windowing-openai.json').exists()
    assert race_reserves == []
    assert race_calls == []

    # 2a-late: Even if G2 replaces G1 AFTER _cache and _progress('preparing') already ran,
    # the interrupted attempt finalizes progress.json to 'pending' and the refused retry
    # reports truthfully that preparation files remain (never claiming 'Nothing was written').
    monkeypatch.setattr(sem, '_build_config', original_build_config)
    original_snapshot = sem._snapshot
    late_triggered = [False]
    current_peak = disk_space_report(race_lib)['estimates']['semantic_peak_bytes']
    race_space[0] = DEFAULT_SAFETY_MARGIN_BYTES + current_peak + 50_000

    def inject_sync_inside_snapshot(target_lib, config, cache, **kwargs):
        if not late_triggered[0] and target_lib is race_lib:
            late_triggered[0] = True
            make_distinct_book(race_root / 'HugeLate' / 'HugeLate.docx', chapters=20, words_per_para=35, seed='onyx')
            saved_space = race_space[0]
            race_space[0] = 50_000_000_000
            race_lib.sync(semantic=False)
            race_space[0] = saved_space
        return original_snapshot(target_lib, config, cache, **kwargs)

    monkeypatch.setattr(sem, '_snapshot', inject_sync_inside_snapshot)
    with pytest.raises(InsufficientDiskSpace) as late_exc:
        sem.build_index(race_lib)
    late_msg = str(late_exc.value)
    assert 'Nothing was written' not in late_msg
    assert 'Preparation files from an interrupted attempt remain' in late_msg
    assert late_exc.value.details.get('preparation_artifacts_retained') is True
    progress_record = json.loads((race_lib.state / 'semantic' / 'progress.json').read_text())
    assert progress_record['state'] == 'pending'
    assert not (race_lib.state / 'semantic' / 'snapshots').exists()
    assert race_reserves == []
    assert race_calls == []
    monkeypatch.setattr(sem, '_snapshot', original_snapshot)

    # 2b: Sustained concurrent exact-generation change raises ExactGenerationChanged (never a provider
    # failure in intake!), and sibling estimate_index also rejects stale generations.
    race_space[0] = 50_000_000_000
    sync_counter = [0]

    def always_sync_before_snapshot(engine, target_lib=None):
        result = original_build_config(engine, target_lib)
        if target_lib is race_lib:
            sync_counter[0] += 1
            make_book(race_root / f'Burst{sync_counter[0]}' / f'Burst{sync_counter[0]}.docx', chapters=1, repeats=1)
            race_lib.sync(semantic=False)
        return result

    monkeypatch.setattr(sem, '_build_config', always_sync_before_snapshot)
    with pytest.raises(sem.ExactGenerationChanged, match='exact index changed before semantic indexing started'):
        sem.build_index(race_lib)
    assert not (race_lib.state / 'semantic' / 'snapshots').exists()
    assert race_reserves == []
    assert race_calls == []

    with pytest.raises(sem.ExactGenerationChanged, match='exact index changed before semantic snapshot preparation started'):
        sem.estimate_index(race_lib, engine='openai')
    assert not (race_lib.state / 'semantic' / 'snapshots').exists()

    # 2c: Intake _semantic classifies ExactGenerationChanged as 'exact_index_changed' (not 'provider').
    monkeypatch.setattr(sem, '_build_config', original_build_config)
    intake_src = make_book(race_root / 'IntakeBook' / 'IntakeBook.docx', chapters=1, repeats=2)
    job = intake.enqueue_intake(race_lib, intake_src.parent, {'provider': 'local', 'metadata': {'title': 'IntakeBook'}})
    assert intake.run_next(race_lib) is True  # exact stage
    monkeypatch.setattr(sem, '_build_config', always_sync_before_snapshot)
    assert intake.run_next(race_lib) is True  # semantic stage hits ExactGenerationChanged
    paused = intake.intake_status(race_lib, job['id'])
    assert paused['status'] == 'paused'
    assert paused['reason_code'] == 'exact_index_changed'
    assert race_reserves == []
    assert race_calls == []


def test_resume_intake_allows_semantic_stage_when_already_covered_on_low_disk(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    source = make_book(root / 'Alpha' / 'Alpha.docx', chapters=2, repeats=4)
    space = [50_000_000_000]
    lib = Library(root, free_space=lambda _p: space[0])
    enable_openai_semantic(lib)
    fake_openai(monkeypatch, lib.state)

    job = intake.enqueue_intake(lib, source.parent, {'provider': 'local', 'metadata': {'title': 'Alpha'}})
    assert intake.run_next(lib) is True  # exact stage -> moves to semantic
    after_exact = intake.intake_status(lib, job['id'])
    assert after_exact['stage'] == 'semantic'

    # Publish a semantic index that already covers this intake's exact authorized scope.
    bindings = sem.intake_source_bindings(lib, after_exact['files'])
    published = sem.build_index(lib, allowed_file_ids=sorted(bindings), source_bindings=bindings)
    assert published['changed'] is True

    # Pause the intake at stage='semantic', then drop free space well below the 1 GB margin.
    paused = intake.pause_intake(lib, job['id'], after_exact['version'])
    assert paused['status'] == 'paused'
    assert paused['stage'] == 'semantic'

    space[0] = 500_000_000
    # Because semantic_build_needed is False for this already-covered scope, resume succeeds!
    resumed = intake.resume_intake(lib, job['id'], paused['version'])
    assert resumed['status'] == 'queued'
    assert intake.run_next(lib) is True
    finished = intake.intake_status(lib, job['id'])
    assert finished['readiness']['semantic'] == 'ready'


def test_estimate_index_budgets_segmentation_and_compatible_pilot_cache_writes(tmp_path):
    from book_library import openai_windowing

    root = tmp_path / 'books'
    make_distinct_book(root / 'Alpha' / 'Alpha.docx', chapters=8, words_per_para=20, seed='cedar')
    space = [50_000_000_000]
    lib = Library(root, free_space=lambda _p: space[0])
    lib.sync(semantic=False)

    est_no_pilot = disk_space_report(lib, engine='openai')['estimates']
    exact_bytes = est_no_pilot['basis']['current_exact_generation_bytes']
    raw_snap_only = math.ceil(
        math.ceil(exact_bytes * disk_guard._INITIAL_SEMANTIC_RATIOS['openai']['snapshot'])
        * disk_guard.SEMANTIC_SNAPSHOT_PEAK_MULTIPLIER
    )
    # Snapshot estimate already includes uncached segmentation cache writes beyond the raw snapshot DB.
    assert est_no_pilot['semantic_snapshot_peak_bytes'] > raw_snap_only

    # Add a valid manifest-bound frozen pilot with a real loadable float32 NumPy batch.
    import numpy as np

    pilot_root = lib.state / 'pilot'
    pilot_dir = pilot_root / 'openai'
    fp = 'pilotfp001'
    builds_dir = pilot_dir / 'builds' / fp
    builds_dir.mkdir(parents=True)
    work_ids = [f'work_pilot_{i:02d}' for i in range(12)]
    queries = [{'id': f'q_{i:02d}', 'query': f'Synthetic query {i}'} for i in range(24)]
    windows = [{'id': f'win_{i:02d}', 'work_id': wid, 'text': f'Synthetic pilot window {i}'} for i, wid in enumerate(work_ids)]
    manifest = {
        'frozen': True,
        'query_count': 24,
        'queries_sha256': disk_guard._canonical_hash(queries),
        'work_ids': work_ids,
        'windows_sha256': disk_guard._canonical_hash(windows),
        'tokenizer_revision': 'pinned-rev-001',
    }
    (pilot_root / 'queries.json').write_text(json.dumps(queries))
    (pilot_root / 'windows.json').write_text(json.dumps(windows))
    (pilot_root / 'manifest.json').write_text(json.dumps(manifest))
    cfg = openai_windowing.config()
    engine_info = {
        **cfg,
        'cache_fingerprint': fp,
        'manifest_hash': disk_guard._canonical_hash(manifest),
        'windows_sha256': manifest['windows_sha256'],
    }
    (pilot_dir / 'engine.json').write_text(json.dumps(engine_info))
    batch_key = disk_guard._canonical_hash({'binding': fp, 'offset': 0, 'windows': windows})
    batch_path = builds_dir / f'batch-{batch_key}.npy'
    vectors = np.full((len(windows), cfg['dimensions']), 1.0 / math.sqrt(cfg['dimensions']), dtype=np.float32)
    np.save(batch_path, vectors)
    batch_bytes = batch_path.stat().st_size

    est_with_pilot = disk_space_report(lib, engine='openai')['estimates']
    expected_pilot_budget = math.ceil(batch_bytes * 1.15)
    assert est_with_pilot['semantic_snapshot_peak_bytes'] == est_no_pilot['semantic_snapshot_peak_bytes'] + expected_pilot_budget
    assert est_with_pilot['semantic_peak_bytes'] == est_no_pilot['semantic_peak_bytes'] + expected_pilot_budget

    # Free space that covers snapshot + segmentation without the pilot import refuses before writing cache/.
    before = tree_snapshot(lib.state)
    space[0] = DEFAULT_SAFETY_MARGIN_BYTES + est_no_pilot['semantic_snapshot_peak_bytes']
    with pytest.raises(InsufficientDiskSpace, match='semantic snapshot preparation'):
        sem.estimate_index(lib, engine='openai')
    assert not (lib.state / 'semantic').exists()
    assert tree_snapshot(lib.state) == before

    # Sufficient-space control: estimate_index actually imports all 12 pilot vectors into cache.
    space[0] = 50_000_000_000
    est_result = sem.estimate_index(lib, engine='openai')
    assert est_result['pilot_vectors_imported'] == len(windows)
    assert est_result['local_cache_writes'] is True
    # Once imported, the pilot marker suppresses re-budgeting those pilot batches.
    assert disk_guard._pilot_import_bytes(lib, 'openai', {}) == 0

    # Reset semantic/ and corrupt manifest_hash: a stale/unbound pilot adds zero budget and imports 0 vectors.
    shutil.rmtree(lib.state / 'semantic')
    (pilot_dir / 'engine.json').write_text(json.dumps({**engine_info, 'manifest_hash': 'stale-hash'}))
    est_stale_pilot = disk_space_report(lib, engine='openai')['estimates']
    assert est_stale_pilot['semantic_snapshot_peak_bytes'] == est_no_pilot['semantic_snapshot_peak_bytes']
    assert est_stale_pilot['semantic_peak_bytes'] == est_no_pilot['semantic_peak_bytes']
    stale_result = sem.estimate_index(lib, engine='openai')
    assert stale_result['pilot_vectors_imported'] == 0


def test_estimate_index_in_writer_refusal_after_lock_creation_does_not_claim_nothing_written(tmp_path):
    root = tmp_path / 'books'
    make_book(root / 'Alpha' / 'Alpha.docx', chapters=2, repeats=3)
    probes = [50_000_000_000]
    call_index = [0]

    def scripted_space(_path):
        idx = min(call_index[0], len(probes) - 1)
        call_index[0] += 1
        return probes[idx]

    lib = Library(root, free_space=scripted_space)
    lib.sync(semantic=False)
    assert not (lib.state / 'semantic').exists()

    # Probe 1 (pre-lock) passes; writer(semantic/) creates semantic/writer.lock; probe 2 refuses.
    probes[:] = [50_000_000_000, 500_000_000]
    call_index[0] = 0
    with pytest.raises(InsufficientDiskSpace) as exc_info:
        sem.estimate_index(lib, engine='openai')
    message = str(exc_info.value)
    assert 'Nothing was written' not in message
    assert 'No snapshot, cache preparation, or paid requests were started.' in message
    assert exc_info.value.details.get('lock_created') is True
    assert (lib.state / 'semantic' / 'writer.lock').exists()
    assert not (lib.state / 'semantic' / 'snapshots').exists()
    assert not (lib.state / 'semantic' / 'cache').exists()

    # Sibling check for exact sync: pre-lock probe passes, writer(.library) creates writer.lock,
    # and the in-writer probe refuses without claiming 'Nothing was written'.
    fresh_root = tmp_path / 'fresh-books'
    make_book(fresh_root / 'Beta' / 'Beta.docx', chapters=2, repeats=3)
    exact_probes = [50_000_000_000, 500_000_000]
    exact_idx = [0]

    def exact_scripted(_path):
        idx = min(exact_idx[0], len(exact_probes) - 1)
        exact_idx[0] += 1
        return exact_probes[idx]

    fresh_lib = Library(fresh_root, free_space=exact_scripted)
    assert not (fresh_lib.state / 'writer.lock').exists()
    with pytest.raises(InsufficientDiskSpace) as exact_exc:
        fresh_lib.sync(semantic=False)
    exact_msg = str(exact_exc.value)
    assert 'Nothing was written' not in exact_msg
    assert 'No index files were written; your existing index and source books were not changed.' in exact_msg
    assert exact_exc.value.details.get('lock_created') is True
    assert (fresh_lib.state / 'writer.lock').exists()
    assert not (fresh_lib.state / 'generations').exists()


def test_sync_preserves_semantic_stage_reassurance_when_exact_published(tmp_path, monkeypatch):
    # Part 1: exact sync publishes, build_index writes preparation files on attempt 0,
    # a concurrent exact sync changes the generation, and the semantic retry refuses
    # with preparation_artifacts_retained=True. Library.sync must preserve that retained-
    # preparation wording instead of claiming "No semantic files were written".
    root = tmp_path / 'books-prep'
    make_book(root / 'Alpha' / 'Alpha.docx', chapters=2, repeats=3)
    space = [50_000_000_000]
    lib = Library(root, free_space=lambda _p: space[0])
    lib.sync(semantic=False)
    enable_openai_semantic(lib)
    calls = fake_openai(monkeypatch, lib.state)
    reserves = []
    original_reserve = Budget.reserve

    def spy_reserve(self, *args, **kwargs):
        reserves.append((args, kwargs))
        return original_reserve(self, *args, **kwargs)

    monkeypatch.setattr(Budget, 'reserve', spy_reserve)

    make_book(root / 'Beta' / 'Beta.docx', chapters=2, repeats=3)
    original_snapshot = sem._snapshot
    triggered = [False]

    def change_exact_and_shrink_disk(target_lib, config, cache, **kwargs):
        if not triggered[0] and target_lib is lib:
            triggered[0] = True
            make_distinct_book(root / 'Gamma' / 'Gamma.docx', chapters=8, words_per_para=20, seed='birch')
            lib.sync(semantic=False)
            space[0] = 500_000_000
        return original_snapshot(target_lib, config, cache, **kwargs)

    monkeypatch.setattr(sem, '_snapshot', change_exact_and_shrink_disk)
    with pytest.raises(InsufficientDiskSpace) as prep_exc:
        lib.sync(semantic=True)
    monkeypatch.setattr(sem, '_snapshot', original_snapshot)

    prep_msg = str(prep_exc.value)
    assert prep_exc.value.details.get('exact_published') is True
    assert prep_exc.value.details.get('preparation_artifacts_retained') is True
    assert 'Text search indexing finished and its exact index remains available' in prep_msg
    assert 'after the exact index changed' in prep_msg
    assert 'Preparation files from an interrupted attempt remain, but no semantic snapshot, index, or paid requests were started.' in prep_msg
    assert 'No semantic files were written' not in prep_msg
    assert 'Nothing was written' not in prep_msg
    assert (lib.state / 'semantic' / 'progress.json').exists()
    assert not (lib.state / 'semantic' / 'snapshots').exists()
    assert reserves == []
    assert calls == []

    # Part 2: exact sync publishes, build_index passes its pre-lock check, writer(semantic/)
    # creates semantic/writer.lock, and the in-writer check refuses with lock_created=True.
    # Library.sync must preserve the lock-created reassurance instead of claiming no semantic files were written.
    lock_root = tmp_path / 'books-lock'
    make_book(lock_root / 'Delta' / 'Delta.docx', chapters=2, repeats=3)
    lock_space = [50_000_000_000]
    lock_lib = Library(lock_root, free_space=lambda _p: lock_space[0])
    lock_lib.sync(semantic=False)
    enable_openai_semantic(lock_lib)
    lock_calls = fake_openai(monkeypatch, lock_lib.state)
    assert not (lock_lib.state / 'semantic').exists()

    make_book(lock_root / 'Epsilon' / 'Epsilon.docx', chapters=2, repeats=3)
    original_writer = sem.writer

    @contextlib.contextmanager
    def shrink_after_semantic_lock(state_dir):
        with original_writer(state_dir):
            if state_dir == lock_lib.state / 'semantic':
                lock_space[0] = 500_000_000
            yield

    monkeypatch.setattr(sem, 'writer', shrink_after_semantic_lock)
    with pytest.raises(InsufficientDiskSpace) as lock_exc:
        lock_lib.sync(semantic=True)
    monkeypatch.setattr(sem, 'writer', original_writer)

    lock_msg = str(lock_exc.value)
    assert lock_exc.value.details.get('exact_published') is True
    assert lock_exc.value.details.get('lock_created') is True
    assert 'Text search indexing finished and its exact index remains available' in lock_msg
    assert 'No semantic snapshot, index, cache preparation, or paid requests were started.' in lock_msg
    assert 'No semantic files were written' not in lock_msg
    assert 'Nothing was written' not in lock_msg
    assert (lock_lib.state / 'semantic' / 'writer.lock').exists()
    assert not (lock_lib.state / 'semantic' / 'snapshots').exists()
    assert not (lock_lib.state / 'semantic' / 'cache').exists()
    assert reserves == []
    assert lock_calls == []


def test_sharded_semantic_incremental_update_fits_tight_disk_while_force_rebuild_refuses(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    for idx in range(6):
        make_distinct_book(root / f'Vol{idx}' / f'Vol{idx}.docx', chapters=10, words_per_para=30, seed=f'pine{idx}')
    space = [50_000_000_000]
    lib = Library(root, free_space=lambda _p: space[0])
    lib.sync(semantic=False)
    enable_openai_semantic(lib)
    openai_calls = fake_openai(monkeypatch, lib.state)

    initial = sem.build_index(lib)
    assert initial['format'] == 'sharded_v1'
    assert initial['coverage_books'] == 6
    calls_after_initial = len(openai_calls)
    assert calls_after_initial > 0

    # Add 1 small book and exact-sync; only this 1 book needs new semantic shards.
    make_distinct_book(root / 'Seventh' / 'Seventh.docx', chapters=1, words_per_para=15, seed='clover')
    lib.sync(semantic=False)

    inc_report = disk_space_report(lib)['estimates']
    force_report = disk_space_report(lib, force=True)['estimates']
    inc_peak = inc_report['semantic_peak_bytes']
    force_peak = force_report['semantic_peak_bytes']
    assert inc_peak < force_peak * 0.5

    # Tight free space fits the incremental +1 book update but NOT a full force rebuild.
    space[0] = DEFAULT_SAFETY_MARGIN_BYTES + inc_peak + 10_000
    assert space[0] - DEFAULT_SAFETY_MARGIN_BYTES < force_peak
    before_force = tree_snapshot(lib.state)
    with pytest.raises(InsufficientDiskSpace, match='semantic index build'):
        sem.build_index(lib, force=True)
    assert tree_snapshot(lib.state) == before_force
    assert len(openai_calls) == calls_after_initial

    # Normal incremental build succeeds on the same tight space, reusing all 6 unchanged shards.
    updated = sem.build_index(lib)
    assert updated['changed'] is True
    assert updated['reused_works'] == 6
    assert updated['rebuilt_works'] == 1
    assert updated['reused_windows'] == initial['windows']
    assert updated['embedded_windows'] == updated['rebuilt_windows']
    assert updated['peak_disk_bytes'] <= inc_peak


def test_sharded_semantic_disk_guard_rejects_symlinked_shard_and_corrupt_size(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    make_book(root / 'Alpha' / 'Alpha.docx', chapters=2, repeats=2)
    lib = Library(root, free_space=lambda _p: 50_000_000_000)
    lib.sync(semantic=False)
    enable_openai_semantic(lib)
    fake_openai(monkeypatch, lib.state)

    info = sem.build_index(lib)
    sem_root = lib.state / 'semantic'
    entry = next(iter(info['works'].values()))
    idx_path = sem_root / entry['index_file']
    original_bytes = idx_path.read_bytes()

    # Healthy sharded generation is recognized as published and up to date.
    assert disk_guard.semantic_build_needed(lib) is False
    idx_b, win_b, _cache_b, _cur, has_pub = disk_guard._current_semantic_artifact_bytes(lib)
    assert has_pub is True
    assert idx_b == len(original_bytes)
    assert win_b > 0

    # Corrupt/truncated shard size fails closed (not treated as published or ready).
    idx_path.write_bytes(original_bytes[:-4])
    assert disk_guard.semantic_build_needed(lib) is True
    idx_b, _win_b, _cache_b, _cur, has_pub = disk_guard._current_semantic_artifact_bytes(lib)
    assert has_pub is False
    assert idx_b == 0

    # Symlinked shard fails closed without following the target outside semantic/.
    outside = tmp_path / 'outside.usearch'
    outside.write_bytes(original_bytes)
    idx_path.unlink()
    idx_path.symlink_to(outside)
    assert disk_guard.semantic_build_needed(lib) is True
    idx_b, _win_b, _cache_b, _cur, has_pub = disk_guard._current_semantic_artifact_bytes(lib)
    assert has_pub is False
    assert idx_b == 0


def test_sharded_fallback_sizing_order_independent(tmp_path):
    root = tmp_path / 'books'
    root.mkdir()
    lib = Library(root, free_space=lambda _p: 50_000_000_000)
    sem_root = lib.state / 'semantic'
    shards_dir = sem_root / 'shards'
    shards_dir.mkdir(parents=True)

    # Gen A: larger index (80 KB), smaller window map (12 KB).
    # Gen B: smaller index (20 KB), larger window map (60 KB).
    def write_gen(gen_id: str, shard_id: str, idx_size: int, win_size: int):
        idx_file = shards_dir / f'{shard_id}.usearch'
        win_file = shards_dir / f'{shard_id}.sqlite3'
        idx_file.write_bytes(b'i' * idx_size)
        win_file.write_bytes(b'w' * win_size)
        gdir = sem_root / 'generations' / gen_id
        gdir.mkdir(parents=True)
        meta = {
            'format': 'sharded_v1',
            'schema_version': 2,
            'generation': gen_id,
            'snapshot_id': '0' * 64,
            'built_at': '2026-01-01T00:00:00+00:00',
            'engine': 'openai',
            'windows': 1,
            'work_order': ['work_a'],
            'works': {
                'work_a': {
                    'shard_id': shard_id,
                    'index_file': f'shards/{shard_id}.usearch',
                    'windows_file': f'shards/{shard_id}.sqlite3',
                    'index_sha256': '1' * 64,
                    'windows': 1,
                    'index_bytes': idx_size,
                    'windows_bytes': win_size,
                    'work_signature': 'a' * 64,
                },
            },
        }
        (gdir / 'generation.json').write_text(json.dumps(meta))

    # Order 1: larger-index gen sorts BEFORE larger-windows gen.
    write_gen('sem_00000000000000000001', 'semshard_00000000000000000001', 80_000, 12_000)
    write_gen('sem_ffffffffffffffffffff', 'semshard_00000000000000000002', 20_000, 60_000)
    idx_1, win_1, _, _, has_pub_1 = disk_guard._current_semantic_artifact_bytes(lib)
    assert has_pub_1 is False
    assert (idx_1, win_1) == (80_000, 60_000)

    # Order 2: swap names so larger-windows gen sorts BEFORE larger-index gen.
    shutil.rmtree(sem_root / 'generations')
    write_gen('sem_00000000000000000001', 'semshard_00000000000000000002', 20_000, 60_000)
    write_gen('sem_ffffffffffffffffffff', 'semshard_00000000000000000001', 80_000, 12_000)
    idx_2, win_2, _, _, has_pub_2 = disk_guard._current_semantic_artifact_bytes(lib)
    assert has_pub_2 is False
    assert (idx_2, win_2) == (80_000, 60_000)


def test_sharded_manifest_budget_scales_with_authorized_files_and_counts_both_copies(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    p1 = make_book(root / 'Multi' / 'Part1.docx', chapters=1, repeats=1)
    lib = Library(root, free_space=lambda _p: 50_000_000_000)
    lib.sync(semantic=False)
    enable_openai_semantic(lib)
    fake_openai(monkeypatch, lib.state)

    first_info = sem.build_index(lib)
    sem_root = lib.state / 'semantic'
    one_file_actual_manifests = (
        (sem_root / first_info['manifest_file']).stat().st_size
        + (sem_root / 'current.json').stat().st_size
    )
    one_file_peak = disk_space_report(lib)['estimates']['semantic_peak_bytes']
    assert one_file_peak >= one_file_actual_manifests

    # Add a second file into the SAME work so work count stays 1 while authorized file count rises to 2.
    work_id = lib.books()[0]['id']
    p2 = make_book(root / 'Multi' / 'Part2.docx', chapters=1, repeats=1)
    lib.sync(semantic=False)
    cat_path = lib.state / 'catalog.json'
    cat = json.loads(cat_path.read_text())
    f2 = next(fid for fid, rec in cat['files'].items() if rec['path'].endswith('Part2.docx'))
    old_w = cat['files'][f2]['work_id']
    if old_w != work_id:
        cat['files'][f2]['work_id'] = work_id
        cat['works'].pop(old_w, None)
        cat_path.write_text(json.dumps(cat, indent=2))
        lib.sync(rebuild=True, semantic=False)
    second_info = sem.build_index(lib)
    assert len(lib.books()) == 1
    two_file_actual_manifests = (
        (sem_root / second_info['manifest_file']).stat().st_size
        + (sem_root / 'current.json').stat().st_size
    )
    two_file_peak = disk_space_report(lib)['estimates']['semantic_peak_bytes']
    assert two_file_peak >= two_file_actual_manifests
    assert two_file_peak > one_file_peak
    assert p1.exists() and p2.exists()


def test_sharded_multi_file_work_rebuilds_all_work_files_while_excluding_unchanged_works(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    make_distinct_book(root / 'Multi' / 'Part1.docx', chapters=12, words_per_para=30, seed='cedar')
    make_distinct_book(root / 'Steady' / 'Steady.docx', chapters=16, words_per_para=35, seed='granite')
    space = [50_000_000_000]
    lib = Library(root, free_space=lambda _p: space[0])
    lib.sync(semantic=False)
    enable_openai_semantic(lib)
    fake_openai(monkeypatch, lib.state)

    initial = sem.build_index(lib)
    books_by_title = {b['title']: b['id'] for b in lib.books()}
    multi_wid = next(wid for title, wid in books_by_title.items() if 'Part1' in title or 'Multi' in title)
    steady_wid = next(wid for wid in books_by_title.values() if wid != multi_wid)
    multi_initial_bytes = initial['works'][multi_wid]['index_bytes'] + initial['works'][multi_wid]['windows_bytes']

    # Add a small Part2 into the SAME Multi work while leaving large Steady completely untouched.
    make_distinct_book(root / 'Multi' / 'Part2.docx', chapters=1, words_per_para=15, seed='clover')
    lib.sync(semantic=False)
    cat_path = lib.state / 'catalog.json'
    cat = json.loads(cat_path.read_text())
    f2 = next(fid for fid, rec in cat['files'].items() if rec['path'].endswith('Part2.docx'))
    old_w = cat['files'][f2]['work_id']
    if old_w != multi_wid:
        cat['files'][f2]['work_id'] = multi_wid
        cat['works'].pop(old_w, None)
        cat_path.write_text(json.dumps(cat, indent=2))
        lib.sync(rebuild=True, semantic=False)

    inc_peak = disk_space_report(lib)['estimates']['semantic_peak_bytes']
    force_peak = disk_space_report(lib, force=True)['estimates']['semantic_peak_bytes']
    # Incremental estimate MUST cover Part1's covered shard bytes (because Multi's shard is rebuilt in full)
    # while STILL excluding separate unchanged Steady's shard bytes.
    assert inc_peak >= multi_initial_bytes
    assert inc_peak < force_peak

    # Build succeeds on tight disk and reuses Steady while rebuilding Multi.
    space[0] = DEFAULT_SAFETY_MARGIN_BYTES + inc_peak + 10_000
    assert space[0] - DEFAULT_SAFETY_MARGIN_BYTES < force_peak
    updated = sem.build_index(lib)
    assert updated['reused_works'] == 1
    assert updated['rebuilt_works'] == 1
    assert updated['works'][steady_wid]['shard_id'] == initial['works'][steady_wid]['shard_id']
    assert updated['peak_disk_bytes'] <= inc_peak

    # Removing Part2 from Multi still requires rebuilding Multi's shard (Part1 only),
    # so incremental estimate budgets Multi's covered file while keeping Steady excluded.
    space[0] = 50_000_000_000
    (root / 'Multi' / 'Part2.docx').unlink()
    lib.sync(semantic=False)
    shrink_peak = disk_space_report(lib)['estimates']['semantic_peak_bytes']
    shrink_force_peak = disk_space_report(lib, force=True)['estimates']['semantic_peak_bytes']
    assert shrink_peak >= multi_initial_bytes
    assert shrink_peak < shrink_force_peak


def test_sharded_same_size_corrupted_shard_budgets_replacement_under_tight_space(tmp_path, monkeypatch):
    import os

    root = tmp_path / 'books'
    make_distinct_book(root / 'Alpha' / 'Alpha.docx', chapters=12, words_per_para=30, seed='alder')
    make_distinct_book(root / 'Beta' / 'Beta.docx', chapters=12, words_per_para=30, seed='birch')
    space = [50_000_000_000]
    lib = Library(root, free_space=lambda _p: space[0])
    lib.sync(semantic=False)
    enable_openai_semantic(lib)
    openai_calls = fake_openai(monkeypatch, lib.state)

    initial = sem.build_index(lib)
    healthy_peak = disk_space_report(lib)['estimates']['semantic_peak_bytes']
    sem_root = lib.state / 'semantic'
    damaged_wid, healthy_wid = list(initial['works'])
    damaged_entry = initial['works'][damaged_wid]
    damaged_bytes = damaged_entry['index_bytes'] + damaged_entry['windows_bytes']

    # Corrupt Alpha's SQLite shard in-place with the EXACT same byte size and preserved mtime_ns.
    win_path = sem_root / damaged_entry['windows_file']
    orig_st = win_path.lstat()
    same_len_corrupt = b'SQLite format 3\x00' + b'\x00' * (orig_st.st_size - 16)
    assert len(same_len_corrupt) == orig_st.st_size
    win_path.write_bytes(same_len_corrupt)
    os.utime(win_path, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))

    damaged_peak = disk_space_report(lib)['estimates']['semantic_peak_bytes']
    force_peak = disk_space_report(lib, force=True)['estimates']['semantic_peak_bytes']
    # Damaged shard MUST budget replacement bytes while keeping healthy Beta's reuse credit.
    assert damaged_peak > healthy_peak
    assert damaged_peak >= damaged_bytes
    assert damaged_peak < force_peak

    # Constrained space that only fits the healthy manifest peak refuses before writing or charging.
    calls_before = len(openai_calls)
    before_refusal = tree_snapshot(lib.state)
    space[0] = DEFAULT_SAFETY_MARGIN_BYTES + healthy_peak + 10_000
    assert space[0] - DEFAULT_SAFETY_MARGIN_BYTES < damaged_peak
    with pytest.raises(InsufficientDiskSpace, match='semantic index build'):
        sem.build_index(lib)
    assert tree_snapshot(lib.state) == before_refusal
    assert len(openai_calls) == calls_before

    # Tight space fitting the single-shard replacement (still below full 2-book force rebuild) succeeds.
    space[0] = DEFAULT_SAFETY_MARGIN_BYTES + damaged_peak + 10_000
    assert space[0] - DEFAULT_SAFETY_MARGIN_BYTES < force_peak
    healed = sem.build_index(lib)
    assert healed['changed'] is True
    assert healed['rebuilt_works'] == 1
    assert healed['reused_works'] == 1
    assert healed['embedded_windows'] == 0
    assert len(openai_calls) == calls_before
    assert healed['works'][healthy_wid]['shard_id'] == initial['works'][healthy_wid]['shard_id']
    assert healed['peak_disk_bytes'] <= damaged_peak


def test_disk_space_report_marks_semantic_unavailable_when_journals_unreadable(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    make_book(root / 'Alpha' / 'Alpha.docx', chapters=2, repeats=2)
    lib = Library(root, free_space=lambda _p: 50_000_000_000)
    lib.sync(semantic=False)
    enable_openai_semantic(lib)
    fake_openai(monkeypatch, lib.state)
    sem.build_index(lib)

    sem_root = lib.state / 'semantic'
    ops_dir = sem_root / 'operations'
    outside = tmp_path / 'outside-ops'
    outside.mkdir()
    if ops_dir.exists():
        shutil.rmtree(ops_dir)
    ops_dir.symlink_to(outside)
    try:
        report = disk_space_report(lib)
        assert report['free_bytes'] == 50_000_000_000
        assert report['estimates']['exact_peak_bytes'] > 0
        assert report['estimates']['exact_fits'] is True
        assert report['estimates']['semantic_peak_bytes'] is None
        assert report['estimates']['semantic_snapshot_peak_bytes'] is None
        assert report['estimates']['combined_peak_bytes'] is None
        assert report['estimates']['semantic_fits'] is None
        assert report['estimates']['combined_fits'] is None
        assert report['estimates']['semantic_error']
        assert report['readable']['semantic_peak'] == 'Unavailable'
        assert report['readable']['combined_peak'] == 'Unavailable'

        # Exact disk guard still works, while semantic & combined fail closed.
        assert check_build_space(lib, 'exact')['fits'] is True
        with pytest.raises(ValueError, match='operation journals'):
            check_build_space(lib, 'semantic')
        with pytest.raises(ValueError, match='operation journals'):
            check_build_space(lib, 'combined')
    finally:
        ops_dir.unlink()


def test_sharded_rebuilt_floor_measures_on_disk_files_when_byte_fields_omitted(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    make_distinct_book(root / 'Alpha' / 'Alpha.docx', chapters=10, words_per_para=30, seed='cedar')
    make_distinct_book(root / 'Beta' / 'Beta.docx', chapters=10, words_per_para=30, seed='maple')
    lib = Library(root, free_space=lambda _p: 50_000_000_000)
    lib.sync(semantic=False)
    enable_openai_semantic(lib)
    fake_openai(monkeypatch, lib.state)

    initial = sem.build_index(lib)
    sem_root = lib.state / 'semantic'
    target_wid = next(iter(initial['works']))
    idx_size = (sem_root / initial['works'][target_wid]['index_file']).stat().st_size
    win_size = (sem_root / initial['works'][target_wid]['windows_file']).stat().st_size

    # Strip recorded index_bytes and windows_bytes from one work entry so it is non-reusable
    # and forces the rebuilt-work floor to fall back to measured on-disk shard file sizes.
    stripped = json.loads((sem_root / 'current.json').read_text())
    stripped['works'][target_wid].pop('index_bytes', None)
    stripped['works'][target_wid].pop('windows_bytes', None)
    (sem_root / 'generations' / initial['generation'] / 'generation.json').write_text(json.dumps(stripped))
    (sem_root / 'current.json').write_text(json.dumps(stripped))

    est = disk_space_report(lib)['estimates']
    assert est['semantic_peak_bytes'] >= idx_size + win_size


def test_sharded_manifest_budget_covers_long_file_ids_and_empty_vs_sharded_works():
    short_fid = 'file_' + 'a' * 24
    long_fid = 'file_' + 'b' * 240
    est_short = sem._estimate_sharded_manifest_bytes(1, [short_fid], [])
    est_long = sem._estimate_sharded_manifest_bytes(1, [long_fid], [])
    est_empty_long = sem._estimate_sharded_manifest_bytes(0, [], [long_fid])
    assert est_long > est_short
    # Sharded-work file appears in top-level + per-work bindings, exceeding empty-work allowance.
    assert (est_long - sem._estimate_sharded_manifest_bytes(1, [], [])) > (
        est_empty_long - sem._estimate_sharded_manifest_bytes(0, [], [])
    )
    # Verify actual serialized manifest with a 245-char file_id fits inside the estimate.
    sample_manifest = {
        'format': 'sharded_v1',
        'schema_version': 2,
        'generation': 'sem_' + '1' * 20,
        'snapshot_id': '0' * 64,
        'built_at': '2026-01-01T00:00:00+00:00',
        'allowed_file_ids': [long_fid],
        'authorized_files': {long_fid: {'sha256': 'f' * 64}},
        'files': {long_fid: {'sha256': 'f' * 64}},
        'work_order': ['work_' + 'c' * 24],
        'works': {
            'work_' + 'c' * 24: {
                'shard_id': 'semshard_' + '2' * 20,
                'index_file': 'shards/semshard_' + '2' * 20 + '.usearch',
                'windows_file': 'shards/semshard_' + '2' * 20 + '.sqlite3',
                'index_sha256': 'd' * 64,
                'windows': 4,
                'index_bytes': 123456,
                'windows_bytes': 12345,
                'work_signature': 'e' * 64,
                'file_ids': [long_fid],
                'files': {long_fid: {'sha256': 'f' * 64}},
                'authorized_work_files': {long_fid: {'sha256': 'f' * 64}},
            },
        },
    }
    actual_bytes = len((json.dumps(sample_manifest, ensure_ascii=False, indent=2) + '\n').encode('utf-8'))
    assert est_long >= actual_bytes


def test_disk_guard_and_build_refuse_symlinked_and_malformed_journals_across_first_forced_and_incremental_builds(tmp_path, monkeypatch):
    # 1. First-time semantic build (no published generation yet): both symlinked operations/
    # and a malformed journal file inside ordinary operations/ block semantic builds without paid calls.
    first_root = tmp_path / 'first'
    make_book(first_root / 'Alpha' / 'Alpha.docx', chapters=2, repeats=2)
    first_lib = Library(first_root, free_space=lambda _p: 50_000_000_000)
    first_lib.sync(semantic=False)
    enable_openai_semantic(first_lib)
    first_calls = fake_openai(monkeypatch, first_lib.state)

    sem_root = first_lib.state / 'semantic'
    ops_dir = sem_root / 'operations'
    outside = tmp_path / 'outside-first-ops'
    outside.mkdir()
    sem_root.mkdir(parents=True)
    ops_dir.symlink_to(outside)
    try:
        rep = disk_space_report(first_lib)
        assert rep['estimates']['exact_peak_bytes'] > 0
        assert rep['estimates']['exact_fits'] is True
        assert rep['estimates']['semantic_peak_bytes'] is None
        assert rep['estimates']['semantic_error']
        assert check_build_space(first_lib, 'exact')['fits'] is True
        with pytest.raises(ValueError, match='operation journals'):
            check_build_space(first_lib, 'semantic')
        with pytest.raises(ValueError, match='operation journals'):
            check_build_space(first_lib, 'combined')
        with pytest.raises(ValueError, match='operation journals'):
            sem.build_index(first_lib)
        assert first_calls == []
    finally:
        ops_dir.unlink()

    ops_dir.mkdir(parents=True)
    bad_journal = ops_dir / 'shard-corrupt.json'
    bad_journal.write_text('{broken-json')
    try:
        rep_bad = disk_space_report(first_lib)
        assert rep_bad['estimates']['exact_peak_bytes'] > 0
        assert rep_bad['estimates']['semantic_peak_bytes'] is None
        assert rep_bad['estimates']['semantic_error']
        assert check_build_space(first_lib, 'exact')['fits'] is True
        with pytest.raises(ValueError, match='unreadable or invalid'):
            check_build_space(first_lib, 'semantic')
        with pytest.raises(ValueError, match='unreadable or invalid'):
            sem.build_index(first_lib)
        assert first_calls == []
    finally:
        bad_journal.unlink()

    # 2. Published library: forced (force=True) and incremental builds both fail closed on
    # malformed journals AND symlinked operations/ without spending paid calls.
    sem.build_index(first_lib)
    calls_after_build = len(first_calls)
    make_book(first_root / 'Beta' / 'Beta.docx', chapters=1, repeats=1)
    first_lib.sync(semantic=False)

    bad_journal.write_text('{malformed')
    try:
        for is_force in (False, True):
            rep_pub = disk_space_report(first_lib, force=is_force)
            assert rep_pub['estimates']['exact_peak_bytes'] > 0
            assert rep_pub['estimates']['semantic_peak_bytes'] is None
            assert rep_pub['estimates']['semantic_error']
            with pytest.raises(ValueError, match='unreadable or invalid'):
                check_build_space(first_lib, 'semantic', force=is_force)
            with pytest.raises(ValueError, match='unreadable or invalid'):
                sem.build_index(first_lib, force=is_force)
        assert check_build_space(first_lib, 'exact')['fits'] is True
        assert len(first_calls) == calls_after_build
    finally:
        bad_journal.unlink()

    shutil.rmtree(ops_dir)
    ops_dir.symlink_to(outside)
    try:
        for is_force in (False, True):
            rep_sym = disk_space_report(first_lib, force=is_force)
            assert rep_sym['estimates']['exact_peak_bytes'] > 0
            assert rep_sym['estimates']['semantic_peak_bytes'] is None
            assert rep_sym['estimates']['semantic_error']
            with pytest.raises(ValueError, match='operation journals'):
                check_build_space(first_lib, 'semantic', force=is_force)
            with pytest.raises(ValueError, match='operation journals'):
                sem.build_index(first_lib, force=is_force)
        assert check_build_space(first_lib, 'exact')['fits'] is True
        assert len(first_calls) == calls_after_build
    finally:
        ops_dir.unlink()


def test_vanished_operation_journal_after_listing_is_ignored_while_invalid_journal_fails(tmp_path, monkeypatch):
    from book_library.semantic_retention import _operations, begin_operation

    root = tmp_path / 'books'
    make_book(root / 'Alpha' / 'Alpha.docx', chapters=2, repeats=2)
    lib = Library(root, free_space=lambda _p: 50_000_000_000)
    lib.sync(semantic=False)
    enable_openai_semantic(lib)
    fake_openai(monkeypatch, lib.state)
    sem.build_index(lib)

    sem_root = lib.state / 'semantic'
    vanishing_sid = 'semshard_' + 'a' * 20
    begin_operation(sem_root, 'shard', vanishing_sid, action='build')
    vanishing_path = sem_root / 'operations' / f'shard-{vanishing_sid}.json'
    assert vanishing_path.is_file()

    real_lstat = Path.lstat

    def lstat_after_concurrent_finish(self, *args, **kwargs):
        if self == vanishing_path and self.exists():
            self.unlink()
        return real_lstat(self, *args, **kwargs)

    monkeypatch.setattr(Path, 'lstat', lstat_after_concurrent_finish)
    ops, skipped = _operations(sem_root)
    assert ops == {} and skipped == []
    assert not vanishing_path.exists()

    # Re-create and verify vanishing BETWEEN lstat() and os.open() is also ignored cleanly.
    import os as _os
    begin_operation(sem_root, 'shard', vanishing_sid, action='build')
    monkeypatch.setattr(Path, 'lstat', real_lstat)
    real_os_open = _os.open

    def open_after_concurrent_finish(path, *args, **kwargs):
        if Path(path) == vanishing_path and vanishing_path.exists():
            vanishing_path.unlink()
        return real_os_open(path, *args, **kwargs)

    monkeypatch.setattr(_os, 'open', open_after_concurrent_finish)
    rep = disk_space_report(lib)
    assert rep['estimates']['semantic_peak_bytes'] is not None
    assert 'semantic_error' not in rep['estimates']
    assert check_build_space(lib, 'semantic')['fits'] is True
    assert not vanishing_path.exists()

    # Real malformed journal that remains on disk still fails closed.
    monkeypatch.setattr(_os, 'open', real_os_open)
    bad = sem_root / 'operations' / 'shard-invalid.json'
    bad.write_text('{not-json')
    try:
        ops_bad, skipped_bad = _operations(sem_root)
        assert str(bad) in skipped_bad
        rep_bad = disk_space_report(lib)
        assert rep_bad['estimates']['semantic_peak_bytes'] is None
        assert rep_bad['estimates']['semantic_error']
        with pytest.raises(ValueError, match='unreadable or invalid'):
            check_build_space(lib, 'semantic')
    finally:
        bad.unlink()

    # Replacing a listed journal with a FIFO between lstat() and os.open() must fail closed immediately without blocking!
    if hasattr(_os, 'mkfifo'):
        begin_operation(sem_root, 'shard', vanishing_sid, action='build')
        fifo_path = sem_root / 'operations' / f'shard-{vanishing_sid}.json'

        def open_after_fifo_swap(path, *args, **kwargs):
            if Path(path) == fifo_path and fifo_path.is_file():
                fifo_path.unlink()
                _os.mkfifo(fifo_path)
            return real_os_open(path, *args, **kwargs)

        monkeypatch.setattr(_os, 'open', open_after_fifo_swap)
        try:
            ops_fifo, skipped_fifo = _operations(sem_root)
            assert ops_fifo == {}
            assert str(fifo_path) in skipped_fifo
        finally:
            monkeypatch.setattr(_os, 'open', real_os_open)
            fifo_path.unlink(missing_ok=True)


def test_legacy_generation_forced_rebuild_budgets_sharded_manifest_and_empty_work_files(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    make_book(root / 'Alpha' / 'Alpha.docx', chapters=1, repeats=1)
    # Create 15 valid empty DOCX files (0 non-boilerplate passages, authorized in catalog).
    for idx in range(15):
        ep = root / 'EmptyDocs' / f'Empty_{idx:02d}.docx'
        docx(ep, [])

    lib = Library(root, free_space=lambda _p: 50_000_000_000)
    lib.sync(semantic=False)
    enable_openai_semantic(lib)
    fake_openai(monkeypatch, lib.state)

    # First build a real sharded generation so cache + vectors exist, then synthesize an equivalent
    # legacy monolithic current.json covering Alpha + all 15 empty authorized files.
    sharded_gen = sem.build_index(lib)
    sem_root = lib.state / 'semantic'
    alpha_wid = next(iter(sharded_gen['works']))
    alpha_entry = sharded_gen['works'][alpha_wid]
    legacy_gen_id = 'sem_' + '9' * 20
    legacy_dir = sem_root / 'generations' / legacy_gen_id
    legacy_dir.mkdir(parents=True)
    legacy_idx = legacy_dir / 'index.usearch'
    legacy_idx.write_bytes((sem_root / alpha_entry['index_file']).read_bytes())
    snap_dir = sem_root / 'snapshots'
    snap_dir.mkdir(parents=True, exist_ok=True)
    legacy_win = snap_dir / ('9' * 64 + '.sqlite3')
    shutil.copyfile(sem_root / alpha_entry['windows_file'], legacy_win)

    legacy_meta = {
        'schema_version': 1,
        'generation': legacy_gen_id,
        'snapshot_id': '9' * 64,
        'exact_generation': sharded_gen['exact_generation'],
        'engine': 'openai',
        'config': sharded_gen['config'],
        'index_file': f'generations/{legacy_gen_id}/index.usearch',
        'windows_file': f"snapshots/{'9' * 64}.sqlite3",
        'windows': sharded_gen['windows'],
        'work_ids': [alpha_wid],
        'coverage_books': 1,
        'files': sharded_gen['files'],
        'authorized_files': sharded_gen['authorized_files'],
        'built_at': sharded_gen['built_at'],
    }
    (legacy_dir / 'generation.json').write_text(json.dumps(legacy_meta))
    (sem_root / 'current.json').write_text(json.dumps(legacy_meta))

    force_peak_with_empties = disk_space_report(lib, force=True)['estimates']['semantic_peak_bytes']
    idx_sz = legacy_idx.stat().st_size
    win_sz = legacy_win.stat().st_size
    base_without_manifest = (
        math.ceil(idx_sz * disk_guard.SEMANTIC_INDEX_PEAK_MULTIPLIER)
        + math.ceil(win_sz * disk_guard.SEMANTIC_SNAPSHOT_PEAK_MULTIPLIER)
    )
    # Forced rebuild of a legacy generation writes a sharded manifest (generation.json + current.json)
    # serializing Alpha plus all 15 empty authorized files.
    sharded_fids = sorted(sharded_gen['files'])
    empty_fids = sorted(fid for fid in sharded_gen['authorized_files'] if fid not in sharded_gen['files'])
    assert len(empty_fids) == 15
    target_work_count = len({
        rec['work_id']
        for rec in lib._catalog()['files'].values()
        if rec.get('available') and rec.get('state') == 'ready' and rec.get('work_id')
    })
    expected_manifest_bytes = sem._estimate_sharded_manifest_bytes(target_work_count, sharded_fids, empty_fids) * 2
    manifest_without_empties = sem._estimate_sharded_manifest_bytes(target_work_count, sharded_fids, []) * 2
    assert expected_manifest_bytes > manifest_without_empties
    assert force_peak_with_empties == base_without_manifest + expected_manifest_bytes
    upgraded = sem.build_index(lib, force=True)
    assert upgraded['format'] == 'sharded_v1'
    actual_manifests = (
        (sem_root / upgraded['manifest_file']).stat().st_size
        + (sem_root / 'current.json').stat().st_size
    )
    assert force_peak_with_empties >= base_without_manifest + actual_manifests
    assert force_peak_with_empties >= upgraded['written_bytes'] + actual_manifests


def test_missing_vector_cache_budgets_cache_growth_for_forced_and_rebuilt_covered_works(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    make_distinct_book(root / 'Alpha' / 'Alpha.docx', chapters=10, words_per_para=30, seed='cedar')
    make_distinct_book(root / 'Beta' / 'Beta.docx', chapters=10, words_per_para=30, seed='maple')
    space = [50_000_000_000]
    lib = Library(root, free_space=lambda _p: space[0])
    lib.sync(semantic=False)
    enable_openai_semantic(lib)
    openai_calls = fake_openai(monkeypatch, lib.state)

    initial = sem.build_index(lib)
    sem_root = lib.state / 'semantic'
    # With healthy content.sqlite3, force=True credits present vectors (0 cache growth).
    assert sem.estimate_update_disk(lib, force=True)['estimated_cache_growth_bytes'] == 0
    force_peak_cached = disk_space_report(lib, force=True)['estimates']['semantic_peak_bytes']

    # Simulate a restore omitting semantic/cache/*/content.sqlite3.
    cache_dbs = list((sem_root / 'cache').glob('*/content.sqlite3'))
    assert len(cache_dbs) == 1
    saved_cache = cache_dbs[0].read_bytes()
    cache_dbs[0].unlink()

    force_peak_missing = disk_space_report(lib, force=True)['estimates']['semantic_peak_bytes']
    assert force_peak_missing > force_peak_cached
    assert sem.estimate_update_disk(lib, force=True)['estimated_cache_growth_bytes'] > 0

    # Space fitting only the cached force rebuild now refuses before calling provider!
    calls_before = len(openai_calls)
    space[0] = DEFAULT_SAFETY_MARGIN_BYTES + force_peak_cached + 5_000
    assert space[0] - DEFAULT_SAFETY_MARGIN_BYTES < force_peak_missing
    with pytest.raises(InsufficientDiskSpace, match='semantic index build'):
        sem.build_index(lib, force=True)
    assert len(openai_calls) == calls_before

    # Non-forced rebuilt_covered_fids (one work's .usearch swapped/corrupted while other stays intact):
    # with cache present -> 0 cache growth; with cache missing -> budgets that work's missing cache.
    space[0] = 50_000_000_000
    alpha_wid, _beta_wid = sorted(initial['works'])
    alpha_idx = sem_root / initial['works'][alpha_wid]['index_file']
    saved_alpha_idx = alpha_idx.read_bytes()
    # Flip bytes inside alpha_idx keeping exact size so SQLite windows remain readable while checksum fails.
    flipped = bytearray(saved_alpha_idx)
    flipped[-1] ^= 0xFF
    alpha_idx.write_bytes(bytes(flipped))
    try:
        cache_dbs[0].write_bytes(saved_cache)
        rebuilt_peak_with_cache = disk_space_report(lib)['estimates']['semantic_peak_bytes']
        assert sem.estimate_update_disk(lib)['estimated_cache_growth_bytes'] == 0

        cache_dbs[0].unlink()
        rebuilt_peak_without_cache = disk_space_report(lib)['estimates']['semantic_peak_bytes']
        assert rebuilt_peak_without_cache > rebuilt_peak_with_cache
        assert sem.estimate_update_disk(lib)['estimated_cache_growth_bytes'] > 0
        # Still less than full 2-book forced rebuild because Beta stays reused.
        assert rebuilt_peak_without_cache < force_peak_missing
    finally:
        alpha_idx.write_bytes(saved_alpha_idx)
        cache_dbs[0].write_bytes(saved_cache)

    # Verify force_peak_missing actually covers the real force=True rebuild peak when cache is absent!
    cache_dbs[0].unlink()
    try:
        actual_rebuilt = sem.build_index(lib, force=True)
        assert force_peak_missing >= actual_rebuilt['peak_disk_bytes']
    finally:
        cache_dbs[0].write_bytes(saved_cache)

    # Verify _missing_cached_windows_by_work fails conservatively on:
    # (1) symlinked sem_root, (2) missing/unknown expected dimensions, (3) -journal sidecar,
    # (4) TEXT vector blob / wrong dimensions type, (5) NULL text_hash in windows,
    # and (6) published_bindings=None fallback with empty schema-only content.sqlite3.
    from book_library.storage import open_sqlite

    cur = sem._current(lib)
    all_wids = set(cur['works'])
    assert sem._missing_cached_windows_by_work(sem_root, cur, all_wids) == {wid: (0, cur['works'][wid]['windows']) for wid in all_wids}

    # (1) Symlinked sem_root fails conservatively.
    sym_root = tmp_path / 'sym-sem-root'
    sym_root.symlink_to(sem_root)
    try:
        assert sem._missing_cached_windows_by_work(sym_root, cur, all_wids) == {wid: (1, 1) for wid in all_wids}
    finally:
        sym_root.unlink()

    # (2) Missing/unknown expected dimensions fails conservatively instead of accepting corrupt vectors.
    no_dims_cur = {**cur, 'engine': 'custom', 'config': {**cur['config'], 'dimensions': None}}
    assert sem._missing_cached_windows_by_work(sem_root, no_dims_cur, all_wids) == {wid: (1, 1) for wid in all_wids}

    # (3) Hot -journal sidecar on windows DB fails conservatively for that work.
    alpha_win_path = sem_root / cur['works'][alpha_wid]['windows_file']
    journal_sidecar = Path(f'{alpha_win_path}-journal')
    journal_sidecar.write_bytes(b'hot-journal')
    try:
        res_journal = sem._missing_cached_windows_by_work(sem_root, cur, all_wids)
        assert res_journal[alpha_wid] == (1, 1)
    finally:
        journal_sidecar.unlink()

    # (4) TEXT vector column of matching length is rejected by typeof(vector)='blob'.
    with open_sqlite(cache_dbs[0]) as cdb:
        cdb.execute("UPDATE vectors SET vector = printf('%.*c', 12288, 'a')")
        cdb.commit()
    try:
        res_text = sem._missing_cached_windows_by_work(sem_root, cur, all_wids)
        assert all(miss == tot and tot > 0 for miss, tot in res_text.values())
    finally:
        cache_dbs[0].write_bytes(saved_cache)

    # (5) NULL text_hash row in a windows DB marks that work unverifiable (1, 1).
    saved_alpha_win = alpha_win_path.read_bytes()
    with open_sqlite(alpha_win_path) as wdb:
        wdb.execute('UPDATE windows SET text_hash = NULL WHERE ordinal = 0')
        wdb.commit()
    try:
        res_null = sem._missing_cached_windows_by_work(sem_root, cur, all_wids)
        assert res_null[alpha_wid] == (1, 1)
    finally:
        alpha_win_path.write_bytes(saved_alpha_win)

    # (6) published_bindings=None fallback with empty schema-only content.sqlite3 (>0 bytes, 0 rows)
    # still budgets full vector-cache growth.
    saved_current_raw = (sem_root / 'current.json').read_text()
    no_bindings_cur = {k: v for k, v in cur.items() if k not in ('files', 'authorized_files')}
    (sem_root / 'current.json').write_text(json.dumps(no_bindings_cur))
    with open_sqlite(cache_dbs[0]) as cdb:
        cdb.execute('DELETE FROM vectors')
        cdb.commit()
    try:
        assert cache_dbs[0].stat().st_size > 0
        fallback_peak_empty = disk_space_report(lib, force=True)['estimates']['semantic_peak_bytes']
        assert fallback_peak_empty >= actual_rebuilt['peak_disk_bytes']
    finally:
        (sem_root / 'current.json').write_text(saved_current_raw)
        cache_dbs[0].write_bytes(saved_cache)


def test_initial_and_engine_switch_peak_include_sharded_manifest_bytes(tmp_path):
    # Initial semantic builds and engine switches always publish generation.json + current.json.
    # Use a large set of empty-work authorized files so exact_base stays tiny while manifest_bytes
    # exceeds the 256 KB EMPTY_EXACT_SCHEMA_BYTES floor.
    root = tmp_path / 'books'
    root.mkdir()
    space = [50_000_000_000]
    lib = Library(root, free_space=lambda _p: space[0])
    state = lib.state
    gens = state / 'generations'
    gens.mkdir(parents=True)

    file_count = 350
    files_map = {}
    works_map = {}
    exact_works = {}
    for idx in range(file_count):
        fid = f'file_{idx:024d}'
        wid = f'work_{idx:020d}'
        files_map[fid] = {
            'id': fid,
            'work_id': wid,
            'path': str(root / f'Empty_{idx:04d}.docx'),
            'size': 200,
            'sha256': f'{idx:064x}',
            'available': True,
            'state': 'ready',
        }
        works_map[wid] = {'id': wid, 'title': f'Synthetic Work {idx}'}
        exact_works[wid] = {
            'shard_id': f'exactshard_{idx:020d}',
            'shard_file': f'shards/exactshard_{idx:020d}.sqlite3',
            'nonboilerplate_passages': 0,
        }
    (state / 'catalog.json').write_text(json.dumps({'files': files_map, 'works': works_map}))

    # Compute expected manifest bytes for all 350 ready files (exact_works absent -> sharded fids).
    expected_manifest = sem._estimate_sharded_manifest_bytes(file_count, list(files_map)) * 2
    assert expected_manifest > disk_guard.EMPTY_EXACT_SCHEMA_BYTES

    initial_est = disk_space_report(lib, engine='openai')['estimates']
    ratios = disk_guard._INITIAL_SEMANTIC_RATIOS['openai']
    exact_base = disk_guard.EMPTY_EXACT_SCHEMA_BYTES
    expected_initial = (
        math.ceil(math.ceil(exact_base * ratios['index']) * disk_guard.SEMANTIC_INDEX_PEAK_MULTIPLIER)
        + math.ceil(math.ceil(exact_base * ratios['snapshot']) * disk_guard.SEMANTIC_SNAPSHOT_PEAK_MULTIPLIER)
        + expected_manifest
        + math.ceil(exact_base * ratios['cache'])
    )
    assert initial_est['semantic_peak_bytes'] == expected_initial
    assert initial_est['semantic_peak_bytes'] > expected_initial - expected_manifest

    # Space that only covers the non-manifest terms + 256 KB floor must refuse the initial build.
    space[0] = DEFAULT_SAFETY_MARGIN_BYTES + (expected_initial - expected_manifest)
    with pytest.raises(InsufficientDiskSpace, match='semantic index build'):
        check_build_space(lib, 'semantic', engine='openai')

    # Engine switch (published local generation -> requesting openai) takes the same branch and
    # must include the exact same sharded manifest term.
    space[0] = 50_000_000_000
    sem_root = state / 'semantic'
    local_dir = sem_root / 'generations' / 'sem_0123456789abcdef0123'
    local_dir.mkdir(parents=True)
    (local_dir / 'index.usearch').write_bytes(b'x' * 8_192)
    (sem_root / 'current.json').write_text(
        json.dumps(
            {
                'generation': 'sem_0123456789abcdef0123',
                'engine': 'local',
                'index_file': 'generations/sem_0123456789abcdef0123/index.usearch',
                'coverage_books': 1,
            }
        )
    )
    switched_est = disk_space_report(lib, engine='openai')['estimates']
    assert switched_est['semantic_peak_bytes'] == expected_initial


def test_no_bindings_fallback_does_not_undercount_asymmetric_missing_windows(tmp_path, monkeypatch):
    from book_library.storage import open_sqlite

    root = tmp_path / 'books'
    # One large work (~30 distinct windows) and one tiny work (1-2 distinct windows).
    make_distinct_book(root / 'Large' / 'Large.docx', chapters=15, words_per_para=30, seed='obsidian')
    make_distinct_book(root / 'Tiny' / 'Tiny.docx', chapters=1, words_per_para=18, seed='pebble')
    lib = Library(root, free_space=lambda _p: 50_000_000_000)
    lib.sync(semantic=False)
    enable_openai_semantic(lib)
    fake_openai(monkeypatch, lib.state)

    initial = sem.build_index(lib)
    sem_root = lib.state / 'semantic'
    works_sorted = sorted(initial['works'].items(), key=lambda item: item[1]['windows'])
    tiny_wid, tiny_entry = works_sorted[0]
    large_wid, large_entry = works_sorted[-1]
    assert large_entry['windows'] >= tiny_entry['windows'] * 10

    # Strip files/authorized_files from current.json to exercise the published_bindings=None fallback.
    saved_cur = (sem_root / 'current.json').read_text()
    no_bindings = {k: v for k, v in initial.items() if k not in ('files', 'authorized_files')}
    (sem_root / 'current.json').write_text(json.dumps(no_bindings))

    cache_dbs = list((sem_root / 'cache').glob('*/content.sqlite3'))
    assert len(cache_dbs) == 1
    saved_cache = cache_dbs[0].read_bytes()

    # Baseline: both works fully cached -> 0 missing cache growth added.
    cached_peak = disk_space_report(lib, force=True)['estimates']['semantic_peak_bytes']

    # Delete ONLY Large's vectors from content.sqlite3 while keeping Tiny fully cached.
    with open_sqlite(sem_root / large_entry['windows_file']) as wdb:
        large_hashes = [row[0] for row in wdb.execute('SELECT DISTINCT text_hash FROM windows')]
    assert len(large_hashes) == large_entry['windows']
    with open_sqlite(cache_dbs[0]) as cdb:
        cdb.executemany('DELETE FROM vectors WHERE text_hash=?', [(h,) for h in large_hashes])
        cdb.commit()

    try:
        asymmetric_peak = disk_space_report(lib, force=True)['estimates']['semantic_peak_bytes']
        dims = initial['config']['dimensions']
        vec_floor_per_win = int(dims * 4 * 1.6) + 1024
        # Full missing-window floor for Large alone must be budgeted (not averaged down to ~50%).
        expected_large_floor = large_entry['windows'] * vec_floor_per_win
        half_averaged_floor = math.ceil(initial['windows'] * 0.5) * vec_floor_per_win
        assert expected_large_floor > half_averaged_floor
        assert asymmetric_peak - cached_peak >= expected_large_floor

        # Verify legacy monolithic without bindings AND missing content.sqlite3 STILL budgets all
        # known_win_total windows instead of collapsing to len(fallback_works) == 2.
        legacy_id = 'sem_' + '8' * 20
        legacy_dir = sem_root / 'generations' / legacy_id
        legacy_dir.mkdir(parents=True)
        (legacy_dir / 'index.usearch').write_bytes(b'x' * 4_096)
        snap_dir = sem_root / 'snapshots'
        snap_dir.mkdir(parents=True, exist_ok=True)
        (snap_dir / ('8' * 64 + '.sqlite3')).write_bytes(b'not-a-valid-sqlite-db')
        legacy_no_bindings = {
            'schema_version': 1,
            'generation': legacy_id,
            'snapshot_id': '8' * 64,
            'exact_generation': initial['exact_generation'],
            'engine': 'openai',
            'config': initial['config'],
            'index_file': f'generations/{legacy_id}/index.usearch',
            'windows_file': f"snapshots/{'8' * 64}.sqlite3",
            'windows': initial['windows'],
            'work_ids': [tiny_wid, large_wid],
            'coverage_books': 2,
            'built_at': initial['built_at'],
        }
        (sem_root / 'current.json').write_text(json.dumps(legacy_no_bindings))
        cache_dbs[0].unlink()
        unverifiable_peak = disk_space_report(lib, force=True)['estimates']['semantic_peak_bytes']
        assert unverifiable_peak >= initial['windows'] * vec_floor_per_win
    finally:
        (sem_root / 'current.json').write_text(saved_cur)
        cache_dbs[0].write_bytes(saved_cache)


def test_missing_cached_windows_rejects_partial_window_map_while_crediting_intact_map_with_damaged_index(
    tmp_path, monkeypatch
):
    from book_library.storage import open_sqlite

    root = tmp_path / 'books'
    make_distinct_book(root / 'Alpha' / 'Alpha.docx', chapters=6, words_per_para=25, seed='quartz')
    make_distinct_book(root / 'Beta' / 'Beta.docx', chapters=6, words_per_para=25, seed='flint')
    lib = Library(root, free_space=lambda _p: 50_000_000_000)
    lib.sync(semantic=False)
    enable_openai_semantic(lib)
    fake_openai(monkeypatch, lib.state)

    initial = sem.build_index(lib)
    sem_root = lib.state / 'semantic'
    alpha_wid, beta_wid = sorted(initial['works'])
    alpha_entry = initial['works'][alpha_wid]
    alpha_idx = sem_root / alpha_entry['index_file']
    alpha_win = sem_root / alpha_entry['windows_file']
    saved_idx = alpha_idx.read_bytes()
    saved_win = alpha_win.read_bytes()
    saved_cur = (sem_root / 'current.json').read_text()
    gen_manifest_path = sem_root / initial['manifest_file']
    saved_gen_manifest = gen_manifest_path.read_text()

    try:
        # 1. Positive control: damaged .usearch ONLY with complete intact windows.sqlite3 keeps 0 cache growth.
        flipped = bytearray(saved_idx)
        flipped[-1] ^= 0xFF
        alpha_idx.write_bytes(bytes(flipped))
        assert sem._missing_cached_windows_by_work(sem_root, initial, {alpha_wid, beta_wid}) == {
            alpha_wid: (0, alpha_entry['windows']),
            beta_wid: (0, initial['works'][beta_wid]['windows']),
        }
        assert sem.estimate_update_disk(lib)['estimated_cache_growth_bytes'] == 0

        # 2. Partial sharded window map (1 row deleted; hold replacement artifact estimate constant by
        # stripping windows_bytes and keeping the same damaged .usearch in both baseline and partial runs):
        # must mark Alpha unverifiable (1, 1) and budget Alpha's full vector cache floor in BOTH estimators!
        no_win_size = json.loads(saved_cur)
        no_win_size['works'][alpha_wid].pop('windows_bytes', None)
        (sem_root / 'current.json').write_text(json.dumps(no_win_size))
        gen_manifest_path.write_text(json.dumps(no_win_size))

        dims = initial['config']['dimensions']
        alpha_full_cache_floor = alpha_entry['windows'] * (int(dims * 4 * 1.6) + 1024)
        assert alpha_entry['windows'] >= 4
        assert sem.estimate_update_disk(lib)['estimated_cache_growth_bytes'] == 0
        intact_map_baseline_peak = disk_space_report(lib)['estimates']['semantic_peak_bytes']

        with open_sqlite(alpha_win) as wdb:
            wdb.execute('DELETE FROM windows WHERE ordinal = ?', (alpha_entry['windows'] - 1,))
            wdb.commit()

        res_partial = sem._missing_cached_windows_by_work(sem_root, no_win_size, {alpha_wid, beta_wid})
        assert res_partial[alpha_wid] == (1, 1)
        assert res_partial[beta_wid] == (0, initial['works'][beta_wid]['windows'])
        assert sem.estimate_update_disk(lib)['estimated_cache_growth_bytes'] == alpha_full_cache_floor
        partial_peak = disk_space_report(lib)['estimates']['semantic_peak_bytes']
        assert partial_peak - intact_map_baseline_peak >= alpha_full_cache_floor
        alpha_idx.write_bytes(saved_idx)

        # 3. Same row count as manifest but shifted ordinal range (1..N instead of 0..N-1) -> (1, 1).
        alpha_win.write_bytes(saved_win)
        with open_sqlite(alpha_win) as wdb:
            # Shift ordinals upward without collision (descending order).
            for old_ord in range(alpha_entry['windows'] - 1, -1, -1):
                wdb.execute('UPDATE windows SET ordinal = ? WHERE ordinal = ?', (old_ord + 1, old_ord))
            wdb.commit()
        res_shifted = sem._missing_cached_windows_by_work(sem_root, no_win_size, {alpha_wid})
        assert res_shifted[alpha_wid] == (1, 1)

        # 4. Swapped shard windows DB (mismatched shard_id/work_id metadata) -> (1, 1).
        alpha_win.write_bytes(saved_win)
        with open_sqlite(alpha_win) as wdb:
            wdb.execute("UPDATE metadata SET value = ? WHERE key = 'work_id'", (beta_wid,))
            wdb.commit()
        res_swapped = sem._missing_cached_windows_by_work(sem_root, no_win_size, {alpha_wid})
        assert res_swapped[alpha_wid] == (1, 1)

        # 5. Legacy monolithic partial windows map (1 row deleted) -> (1, 1).
        alpha_win.write_bytes(saved_win)
        legacy_win = sem_root / 'snapshots' / ('7' * 64 + '.sqlite3')
        legacy_win.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(alpha_win, legacy_win)
        with open_sqlite(legacy_win) as wdb:
            wdb.execute('DELETE FROM windows WHERE ordinal = ?', (alpha_entry['windows'] - 1,))
            wdb.commit()
        legacy_meta = {
            'schema_version': 1,
            'generation': 'sem_' + '7' * 20,
            'engine': 'openai',
            'config': initial['config'],
            'windows_file': f"snapshots/{'7' * 64}.sqlite3",
            'windows': alpha_entry['windows'],
        }
        assert sem._missing_cached_windows_by_work(sem_root, legacy_meta, {alpha_wid}) == {alpha_wid: (1, 1)}
    finally:
        alpha_idx.write_bytes(saved_idx)
        alpha_win.write_bytes(saved_win)
        (sem_root / 'current.json').write_text(saved_cur)
        gen_manifest_path.write_text(saved_gen_manifest)


def test_missing_current_pointer_rejects_partial_retained_shard_cache_credit_while_crediting_complete_map(
    tmp_path, monkeypatch
):
    from book_library.storage import open_sqlite

    root = tmp_path / 'books'
    make_distinct_book(root / 'Alpha' / 'Alpha.docx', chapters=10, words_per_para=30, seed='larch')
    lib = Library(root, free_space=lambda _p: 50_000_000_000)
    lib.sync(semantic=False)
    enable_openai_semantic(lib)
    fake_openai(monkeypatch, lib.state)

    initial = sem.build_index(lib)
    sem_root = lib.state / 'semantic'
    alpha_wid = next(iter(initial['works']))
    alpha_entry = initial['works'][alpha_wid]
    assert alpha_entry['windows'] >= 4
    alpha_idx = sem_root / alpha_entry['index_file']
    alpha_win = sem_root / alpha_entry['windows_file']
    saved_win = alpha_win.read_bytes()

    # Remove current.json AND delete the .usearch index while keeping the complete windows.sqlite3
    # and content.sqlite3 cache (crash-resume scenario where index must be rebuilt).
    (sem_root / 'current.json').unlink()
    shutil.rmtree(sem_root / 'generations')
    alpha_idx.unlink()

    # Baseline without any retained shard or cache credit (full initial peak).
    alpha_win.unlink()
    uncached_peak = disk_space_report(lib)['estimates']['semantic_peak_bytes']
    alpha_win.write_bytes(saved_win)

    # 1. Complete retained window map keeps cache credit even when .usearch is missing.
    credited_peak = disk_space_report(lib)['estimates']['semantic_peak_bytes']
    assert credited_peak < uncached_peak

    # 2. Partial retained window map (1 row deleted; remaining hashes still in content.sqlite3)
    # MUST NOT be credited as a complete cache hit -> falls back to full uncached peak.
    with open_sqlite(alpha_win) as wdb:
        wdb.execute('DELETE FROM windows WHERE ordinal = ?', (alpha_entry['windows'] - 1,))
        wdb.commit()
    partial_peak = disk_space_report(lib)['estimates']['semantic_peak_bytes']
    assert partial_peak == uncached_peak

    # 3. Same row count as metadata but shifted ordinal range (1..N) MUST NOT be credited.
    alpha_win.write_bytes(saved_win)
    with open_sqlite(alpha_win) as wdb:
        for old_ord in range(alpha_entry['windows'] - 1, -1, -1):
            wdb.execute('UPDATE windows SET ordinal = ? WHERE ordinal = ?', (old_ord + 1, old_ord))
        wdb.commit()
    shifted_peak = disk_space_report(lib)['estimates']['semantic_peak_bytes']
    assert shifted_peak == uncached_peak

    # 4. NULL text_hash row inside retained shard MUST NOT be credited.
    alpha_win.write_bytes(saved_win)
    with open_sqlite(alpha_win) as wdb:
        wdb.execute('UPDATE windows SET text_hash = NULL WHERE ordinal = 0')
        wdb.commit()
    null_hash_peak = disk_space_report(lib)['estimates']['semantic_peak_bytes']
    assert null_hash_peak == uncached_peak


def test_intake_semantic_malformed_journal_pauses_with_journal_reason_not_provider(tmp_path, monkeypatch):
    from book_library.semantic_retention import SemanticJournalError

    root = tmp_path / 'books'
    make_book(root / 'Alpha' / 'Alpha.docx', chapters=1, repeats=1)
    lib = Library(root, free_space=lambda _p: 50_000_000_000)
    lib.sync(semantic=False)
    enable_openai_semantic(lib)
    openai_calls = fake_openai(monkeypatch, lib.state)
    sem.build_index(lib)

    incoming = make_distinct_book(root / 'Incoming' / 'Incoming.docx', chapters=3, words_per_para=20, seed='hazel')
    job = intake.enqueue_intake(lib, incoming.parent, {'provider': 'local', 'metadata': {'title': 'Incoming'}})
    assert intake.run_next(lib) is True
    assert intake.intake_status(lib, job['id'])['stage'] == 'semantic'

    # Plant a malformed semantic operation journal before the semantic intake stage runs.
    ops_dir = lib.state / 'semantic' / 'operations'
    ops_dir.mkdir(parents=True, exist_ok=True)
    bad_journal = ops_dir / 'shard-corrupt.json'
    bad_journal.write_text('{not-json')

    calls_before = len(openai_calls)
    assert intake.run_next(lib) is True
    paused = intake.intake_status(lib, job['id'])
    assert paused['status'] == 'paused'
    assert paused['reason_code'] == 'semantic_journal'
    assert paused['reason_code'] != 'provider'
    assert paused['reason_code'] != 'budget'
    assert 'journal' in paused['reason'].lower()
    assert 'existing text remains available' in paused['reason'].lower()
    assert 'uncertain provider charges remain reserved' in paused['reason'].lower()
    assert 'no paid requests were started' not in paused['reason'].lower()
    assert 'budget' not in paused['reason'].lower()
    assert str(lib.state) not in paused['reason']
    assert str(lib.state) not in paused.get('semantic_reason', '')
    assert len(openai_calls) == calls_before

    # Resuming while the malformed journal remains on disk raises SemanticJournalError (a ValueError).
    with pytest.raises(SemanticJournalError, match='unreadable or invalid'):
        intake.resume_intake(lib, job['id'], paused['version'])

    # Once repaired, resuming and running completes the semantic intake stage cleanly.
    bad_journal.unlink()
    intake.resume_intake(lib, job['id'], paused['version'])
    assert intake.run_next(lib) is True
    after_resume = intake.intake_status(lib, job['id'])
    assert after_resume['readiness']['semantic'] == 'ready'
