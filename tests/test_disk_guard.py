"""Pre-build free-space guard tests using synthetic sources and fake free space.

No test fills a real disk, writes to a personal library, or contacts a real API.
"""
from __future__ import annotations

import hashlib
import json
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

    # Post-exact sync: exact estimate tracks actual generation DB size on disk.
    lib = Library(small_root, free_space=lambda _p: 20_000_000_000)
    lib.sync(semantic=False)
    gen_path = lib.state / 'generations' / lib._active()['database']
    first_report = lib.status()['disk']
    first_storage = storage(lib)['disk']
    assert first_report == first_storage
    assert first_report['estimates']['basis']['current_exact_generation_bytes'] == gen_path.stat().st_size

    make_book(small_root / 'Extra' / 'Extra.docx', chapters=14, repeats=20)
    lib.sync(semantic=False)
    bigger_gen_path = lib.state / 'generations' / lib._active()['database']
    assert bigger_gen_path.stat().st_size > gen_path.stat().st_size
    second_report = lib.status()['disk']
    assert second_report['estimates']['basis']['current_exact_generation_bytes'] == bigger_gen_path.stat().st_size
    assert second_report['estimates']['exact_peak_bytes'] > first_report['estimates']['exact_peak_bytes']

    # Semantic build: semantic estimate tracks actual index.usearch and snapshot DB sizes.
    enable_openai_semantic(lib)
    fake_openai(monkeypatch, lib.state)
    sem_info = sem.build_index(lib)
    sem_root = lib.state / 'semantic'
    idx_size = (sem_root / sem_info['index_file']).stat().st_size
    win_size = (sem_root / sem_info['windows_file']).stat().st_size
    sem_report_1 = storage(lib)['disk']
    assert sem_report_1['estimates']['basis']['current_semantic_index_bytes'] == idx_size
    assert sem_report_1['estimates']['basis']['current_semantic_snapshot_bytes'] == win_size
    assert sem_report_1['estimates']['semantic_peak_bytes'] >= idx_size + win_size

    # Adding more books grows actual semantic artifacts and raises the reported estimate.
    make_book(small_root / 'Third' / 'Third.docx', chapters=15, repeats=20)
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

    # Corrupt current.json falls back cleanly to scanning generations/*.sqlite3.
    gen_size = (lib.state / 'generations' / lib._active()['database']).stat().st_size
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



