"""Retention removes only historical generated state and preserves recovery."""
from __future__ import annotations

from types import SimpleNamespace
from pathlib import Path

import pytest

from book_library import semantic_library as sem
from book_library.semantic_retention import begin_operation, prune_semantic_state, semantic_reader
from book_library.storage import atomic_json, read_json
from test_semantic_library import approve, library


def generation(lib, number, *, exact=None):
    root = lib.state / 'semantic'
    name = f'sem_{number:020x}'
    snapshot = f'{number:064x}'
    folder = root / 'generations' / name
    folder.mkdir(parents=True)
    (root / 'snapshots').mkdir(exist_ok=True)
    info = {'generation': name, 'snapshot_id': snapshot,
            'exact_generation': exact or f'exact-{number}',
            'index_file': f'generations/{name}/index.usearch',
            'windows_file': f'generations/{name}/windows.sqlite3',
            'built_at': f'2026-11-{number:02d}T12:00:00+00:00',
            'created_at': f'2026-11-{number:02d}T11:00:00+00:00'}
    atomic_json(folder / 'generation.json', info)
    (folder / 'index.usearch').write_bytes(b'index')
    (folder / 'windows.sqlite3').write_bytes(b'windows')
    atomic_json(root / 'snapshots' / f'{snapshot}.json', info)
    (root / 'snapshots' / f'{snapshot}.sqlite3').write_bytes(b'snapshot')
    return info


@pytest.fixture
def state(tmp_path):
    lib = SimpleNamespace(state=tmp_path / '.library', _active=lambda: {'generation': 'exact-4'})
    entries = [generation(lib, n) for n in range(1, 5)]
    atomic_json(lib.state / 'semantic' / 'current.json', entries[-1])
    return lib, entries


def test_dry_run_then_prune_preserves_current_rollback_and_durable_state(state):
    lib, entries = state
    durable = ['semantic/cache/paid.sqlite3', 'pilot/frozen.json', 'curation.jsonl',
               'usage.jsonl', 'passage-history.sqlite3', 'section-identities.json']
    for name in durable:
        path = lib.state / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'keep unchanged')
    plan = prune_semantic_state(lib)
    assert plan['retained_generations'] == [row['generation'] for row in entries[-2:]]
    assert len(plan['generation_paths']) == 2 and len(plan['snapshot_paths']) == 4
    assert len(list((lib.state / 'semantic/generations').iterdir())) == 4
    result = prune_semantic_state(lib, apply=True)
    assert result['applied'] and len(result['removed_paths']) == 6
    assert sorted(p.name for p in (lib.state / 'semantic/generations').iterdir()) == plan['retained_generations']
    assert len(list((lib.state / 'semantic/snapshots').iterdir())) == 4
    assert all((lib.state / name).read_bytes() == b'keep unchanged' for name in durable)
    assert prune_semantic_state(lib, apply=True)['removed_paths'] == []


def test_active_reader_defers_deletion(state):
    lib, _ = state
    with semantic_reader(lib.state / 'semantic'):
        result = prune_semantic_state(lib, apply=True)
    assert not result['applied'] and 'readers' in result['deferred']
    assert len(list((lib.state / 'semantic/generations').iterdir())) == 4


def test_finder_metadata_does_not_disable_snapshot_cleanup(state):
    lib, _ = state
    metadata = lib.state / 'semantic/generations/.DS_Store'
    metadata.write_bytes(b'finder state')
    result = prune_semantic_state(lib, apply=True)
    assert str(metadata) in result['skipped_paths']
    assert metadata.read_bytes() == b'finder state'
    assert len(list((lib.state / 'semantic/snapshots').iterdir())) == 4


def test_symlinked_or_unknown_generation_is_never_deleted(state, tmp_path):
    lib, entries = state
    oldest = lib.state / 'semantic/generations' / entries[0]['generation']
    target = tmp_path / 'important-source'
    target.write_bytes(b'original')
    (oldest / 'index.usearch').unlink()
    (oldest / 'index.usearch').symlink_to(target)
    result = prune_semantic_state(lib, apply=True)
    assert str(oldest) in result['skipped_paths']
    assert oldest.exists() and target.read_bytes() == b'original'
    assert len(list((lib.state / 'semantic/snapshots').iterdir())) == 8


def test_invalid_current_aborts_before_deleting_anything(state):
    lib, entries = state
    current = {**entries[-1], 'windows_file': '../elsewhere.sqlite3'}
    atomic_json(lib.state / 'semantic/current.json', current)
    with pytest.raises(ValueError, match='inconsistent'):
        prune_semantic_state(lib, apply=True)
    assert len(list((lib.state / 'semantic/generations').iterdir())) == 4


@pytest.mark.parametrize('previous', [[], '../source', 7])
def test_invalid_previous_pointer_aborts_before_deleting_anything(state, previous):
    lib, entries = state
    atomic_json(lib.state / 'semantic/current.json', {**entries[-1], 'previous_generation': previous})
    with pytest.raises(ValueError, match='previous semantic generation'):
        prune_semantic_state(lib, apply=True)
    assert len(list((lib.state / 'semantic/generations').iterdir())) == 4


def test_pending_exact_snapshot_and_newer_unpublished_generation_are_preserved(state):
    lib, entries = state
    newer = generation(lib, 5, exact='pending-exact')
    lib._active = lambda: {'generation': 'exact-1'}
    result = prune_semantic_state(lib, apply=True)
    assert newer['generation'] in result['retained_generations']
    assert (lib.state / 'semantic/snapshots' / (entries[0]['snapshot_id'] + '.sqlite3')).exists()


def test_successful_rebuilds_bound_history_without_reembedding(library):
    lib, _, calls, _ = library
    approve(lib)
    built = []
    for number in range(4):
        if number:
            lib.annotate(lib.books()[0]['id'], {'field': 'notes', 'value': f'Note {number}',
                         'evidence': 'Test review', 'origin': 'user', 'status': 'confirmed'})
            lib.sync(semantic=False)
        built.append(sem.build_index(lib))
    assert len(calls) == 1
    root = lib.state / 'semantic'
    assert sorted(p.name for p in (root / 'generations').iterdir()) == sorted(row['generation'] for row in built[-2:])
    expected_shard_files = {
        Path(entry[key]).name
        for row in built[-2:]
        for entry in row['works'].values()
        for key in ('index_file', 'windows_file')
    }
    actual_shard_files = {p.name for p in (root / 'shards').iterdir()}
    assert actual_shard_files == expected_shard_files
    assert not (root / 'snapshots').exists() or not list((root / 'snapshots').glob('*.json'))
    assert built[-1]['previous_generation'] == built[-2]['generation']
    assert built[-1]['retention']['applied']
    assert sem.search(lib, 'river memory')
    assert sem.status(lib)['state'] == 'ready'


def test_unchanged_sync_retries_cleanup_deferred_by_a_reader(library):
    lib, _, calls, _ = library
    approve(lib)
    root = lib.state / 'semantic'
    built = [sem.build_index(lib), sem.build_index(lib, force=True)]
    with semantic_reader(root):
        third = sem.build_index(lib, force=True)
    assert not third['retention']['applied']
    assert len(list((root / 'generations').iterdir())) == 3
    result = sem.build_index(lib)
    assert not result['changed'] and result['retention']['applied']
    assert sorted(p.name for p in (root / 'generations').iterdir()) == sorted([built[-1]['generation'], third['generation']])
    assert len(calls) == 1


def test_failed_publication_keeps_prior_generations_snapshots_and_cached_vectors(library, monkeypatch):
    lib, _, _, _ = library
    approve(lib)
    built = [sem.build_index(lib), sem.build_index(lib, force=True)]
    root = lib.state / 'semantic'
    cached_files = [path for path in (root / 'cache').rglob('*') if path.is_file()]
    write = sem.atomic_json

    def fail_publication(path, value):
        if path == root / 'current.json':
            raise OSError('Simulated publication failure')
        return write(path, value)

    monkeypatch.setattr(sem, 'atomic_json', fail_publication)
    with pytest.raises(OSError, match='publication failure'):
        sem.build_index(lib, force=True)
    for info in built:
        assert (root / 'generations' / info['generation'] / 'generation.json').is_file()
        for entry in info['works'].values():
            assert (root / entry['index_file']).is_file()
            assert (root / entry['windows_file']).is_file()
    expected_shard_files = {
        Path(entry[key]).name
        for info in built
        for entry in info['works'].values()
        for key in ('index_file', 'windows_file')
    }
    actual_shard_files = {p.name for p in (root / 'shards').iterdir()}
    assert actual_shard_files == expected_shard_files
    assert all(path.exists() for path in cached_files)
    assert sem._current(lib)['generation'] == built[-1]['generation']
    assert len(list((root / 'generations').iterdir())) == 2
    assert not list((root / 'operations').iterdir())


@pytest.mark.parametrize('failure_file', ['generation.json', 'index.usearch'])
def test_interrupted_generation_deletion_is_retryable(state, monkeypatch, failure_file):
    lib, entries = state
    root = lib.state / 'semantic'
    oldest = root / 'generations' / entries[0]['generation']
    original = Path.unlink

    def interrupted(path, *args, **kwargs):
        if path == oldest / failure_file:
            raise OSError('Synthetic interrupted deletion')
        return original(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, 'unlink', interrupted)
        with pytest.raises(OSError, match='interrupted deletion'):
            prune_semantic_state(lib, apply=True)
    assert list((root / 'operations').glob('generation-*.json'))
    result = prune_semantic_state(lib, apply=True)
    assert not result['skipped_paths']
    assert not oldest.exists()
    assert len(list((root / 'snapshots').iterdir())) == 4
    assert not list((root / 'operations').iterdir())


def test_interrupted_snapshot_deletion_is_retryable_after_database_removed(state, monkeypatch):
    lib, entries = state
    root = lib.state / 'semantic'
    metadata = root / 'snapshots' / (entries[0]['snapshot_id'] + '.json')
    original = Path.unlink

    def interrupted(path, *args, **kwargs):
        if path == metadata:
            raise OSError('Synthetic interrupted deletion')
        return original(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, 'unlink', interrupted)
        with pytest.raises(OSError, match='interrupted deletion'):
            prune_semantic_state(lib, apply=True)
    assert metadata.exists() and not metadata.with_suffix('.sqlite3').exists()
    result = prune_semantic_state(lib, apply=True)
    assert not result['skipped_paths']
    assert not metadata.exists()
    assert len(list((root / 'snapshots').iterdir())) == 4
    assert not list((root / 'operations').iterdir())


def test_owned_empty_directory_recovers_after_interrupted_rmdir(state, monkeypatch):
    lib, entries = state
    root = lib.state / 'semantic'
    oldest = root / 'generations' / entries[0]['generation']
    original = Path.rmdir

    def interrupted(path):
        if path == oldest:
            raise OSError('Synthetic interrupted rmdir')
        return original(path)

    with monkeypatch.context() as patch:
        patch.setattr(Path, 'rmdir', interrupted)
        with pytest.raises(OSError, match='interrupted rmdir'):
            prune_semantic_state(lib, apply=True)
    assert oldest.exists() and not list(oldest.iterdir())
    prune_semantic_state(lib, apply=True)
    assert not oldest.exists()
    assert not list((root / 'operations').iterdir())


def test_owned_unpublished_generation_does_not_freeze_snapshot_cleanup(state):
    lib, entries = state
    root = lib.state / 'semantic'
    staged = 'sem_' + 'f' * 20
    begin_operation(root, 'generation', staged, snapshot_id='f' * 64)
    folder = root / 'generations' / staged
    folder.mkdir()
    (folder / 'index.usearch').write_bytes(b'Interrupted index')
    result = prune_semantic_state(lib, apply=True)
    assert not result['skipped_paths']
    assert not folder.exists()
    assert len(list((root / 'snapshots').iterdir())) == 4


def test_owned_directory_with_unknown_file_or_symlink_is_preserved(state, tmp_path):
    lib, entries = state
    root = lib.state / 'semantic'
    staged = 'sem_' + 'f' * 20
    begin_operation(root, 'generation', staged, snapshot_id='f' * 64)
    folder = root / 'generations' / staged
    folder.mkdir()
    original = tmp_path / 'original'
    original.write_bytes(b'Keep')
    (folder / 'index.usearch').symlink_to(original)
    result = prune_semantic_state(lib, apply=True)
    assert str(folder) in result['skipped_paths']
    assert original.read_bytes() == b'Keep'
    assert folder.exists()
    assert len(list((root / 'snapshots').iterdir())) == 8


def test_snapshot_journal_cannot_delete_shared_current_map(state):
    lib, entries = state
    root = lib.state / 'semantic'
    active = entries[-1]
    folder = root / 'generations' / active['generation']
    (folder / 'windows.sqlite3').unlink()
    active['windows_file'] = f"snapshots/{active['snapshot_id']}.sqlite3"
    atomic_json(folder / 'generation.json', active)
    atomic_json(root / 'current.json', active)
    begin_operation(root, 'snapshot', active['snapshot_id'], action='delete')
    result = prune_semantic_state(lib, apply=True)
    assert active['snapshot_id'] in result['retained_snapshot_ids']
    assert (root / active['windows_file']).read_bytes() == b'snapshot'
    # A contradictory deletion journal is preserved for diagnosis.
    assert list((root / 'operations').glob('snapshot-*.json'))


def test_invalid_operation_identity_and_snapshot_symlink_are_preserved(state, tmp_path):
    lib, entries = state
    root = lib.state / 'semantic'
    bad = root / 'operations' / 'generation-invalid.json'
    atomic_json(bad, {'version': 1, 'kind': 'generation', 'identity': '../source',
                      'snapshot_id': '1' * 64, 'action': 'delete'})
    target = tmp_path / 'original'
    target.write_bytes(b'Keep')
    sid = 'f' * 64
    begin_operation(root, 'snapshot', sid)
    (root / 'snapshots' / f'{sid}.pending.sqlite3').symlink_to(target)
    result = prune_semantic_state(lib, apply=True)
    assert str(bad) in result['skipped_paths']
    assert bad.exists() and target.read_bytes() == b'Keep'
    assert (root / 'snapshots' / f'{sid}.pending.sqlite3').is_symlink()
    assert len(list((root / 'snapshots').glob('*.json'))) == 4


def test_current_generation_with_build_journal_is_never_deleted(state):
    lib, entries = state
    root = lib.state / 'semantic'
    active = entries[-1]
    begin_operation(root, 'generation', active['generation'], snapshot_id=active['snapshot_id'])
    result = prune_semantic_state(lib, apply=True)
    assert active['generation'] in result['retained_generations']
    assert (root / active['index_file']).is_file()
    assert not list((root / 'operations').iterdir())


def test_unpublished_initial_generation_recovers_after_crash(library, monkeypatch):
    from usearch.index import Index
    lib, _, calls, _ = library
    approve(lib)
    root = lib.state / 'semantic'
    original = Index.save

    def interrupted(index, path, *args, **kwargs):
        original(index, path, *args, **kwargs)
        raise SystemExit('Synthetic power loss')

    with monkeypatch.context() as patch:
        patch.setattr(Index, 'save', interrupted)
        with pytest.raises(SystemExit, match='power loss'):
            sem.build_index(lib)
    assert len(list((root / 'generations').iterdir())) == 1
    result = prune_semantic_state(lib, apply=True)
    assert result['current_generation'] is None
    assert not list((root / 'generations').iterdir())
    assert not list((root / 'operations').iterdir())
    result = sem.build_index(lib)
    assert result['embedded_windows'] == 0 and len(calls) == 1
    assert sem.search(lib, 'river memory')


def test_failed_snapshot_metadata_publication_cleans_owned_database(library, monkeypatch):
    lib, _, calls, _ = library
    approve(lib)
    root = lib.state / 'semantic'
    original = sem.atomic_json

    def interrupted_legacy(path, value):
        if path.parent == root / 'snapshots':
            raise OSError('Synthetic snapshot publication failure')
        return original(path, value)

    # Legacy monolithic _snapshot failure leaves an owned journal that retention cleans.
    config = sem._build_config('local', lib)
    with monkeypatch.context() as patch:
        patch.setattr(sem, 'atomic_json', interrupted_legacy)
        with sem._cache(root, config) as cache:
            with pytest.raises(OSError, match='snapshot publication failure'):
                sem._snapshot(lib, config, cache, sharded=False)
    prune_semantic_state(lib, apply=True)
    assert not list((root / 'snapshots').iterdir())
    assert not list((root / 'operations').iterdir())

    # Sharded generation.json publication failure cleans uncommitted shards and generation dir.
    def interrupted_sharded(path, value):
        if path.name == 'generation.json':
            raise OSError('Synthetic generation publication failure')
        return original(path, value)

    with monkeypatch.context() as patch:
        patch.setattr(sem, 'atomic_json', interrupted_sharded)
        with pytest.raises(OSError, match='generation publication failure'):
            sem.build_index(lib)
    assert not (root / 'shards').exists() or not list((root / 'shards').iterdir())
    assert not (root / 'generations').exists() or not list((root / 'generations').iterdir())
    assert not list((root / 'operations').iterdir())
    assert sem.build_index(lib)['coverage_books'] == 2


def test_failed_tokenizer_cleans_owned_outputs(library, monkeypatch):
    lib, _, calls, _ = library
    approve(lib)
    root = lib.state / 'semantic'

    def unavailable():
        raise RuntimeError('Synthetic unavailable tokenizer')

    with monkeypatch.context() as patch:
        patch.setattr(sem.provider, 'local_model', unavailable)
        with pytest.raises(RuntimeError, match='unavailable tokenizer'):
            sem.build_index(lib)
    for folder_name in ('snapshots', 'shards', 'generations', 'operations'):
        folder = root / folder_name
        assert not folder.exists() or not list(folder.iterdir())
    assert not calls


def test_failure_after_current_publication_preserves_new_active_generation(library, monkeypatch):
    lib, _, _, _ = library
    approve(lib)
    before = sem.build_index(lib)
    root = lib.state / 'semantic'
    original = sem.atomic_json

    def interrupted(path, value):
        if path == lib.state / 'semantic.json':
            raise OSError('Synthetic status update failure')
        return original(path, value)

    with monkeypatch.context() as patch:
        patch.setattr(sem, 'atomic_json', interrupted)
        with pytest.raises(OSError, match='status update failure'):
            sem.build_index(lib, force=True)
    active = read_json(root / 'current.json')
    assert active['generation'] != before['generation']
    assert active['works']
    for entry in active['works'].values():
        assert (root / entry['index_file']).is_file()
        assert (root / entry['windows_file']).is_file()
    assert sem.search(lib, 'river memory')


def test_prune_locked_fsyncs_deleted_target_dirs_before_finish_operation_and_propagates_errors(
    library, monkeypatch
):
    import errno
    import json
    import os
    from book_library import semantic_retention as ret
    from test_service import docx

    lib, sources, _, _ = library
    approve(lib)
    root = lib.state / 'semantic'

    # Build 3 generations, editing the first book each time so gen1 and its unique shard retire.
    gen1 = sem.build_index(lib)
    alpha_wid = next(
        wid for wid, entry in gen1['works'].items()
        if any(rec.get('path') == str(sources[0]) for fid in entry['file_ids'] for rec in [lib._catalog()['files'].get(fid, {})])
    )
    obsolete_shard = gen1['works'][alpha_wid]['shard_id']

    docx(sources[0], [('Heading1', 'Water and memory'), 'Revised harbor lantern passage for generation two.'])
    lib.sync(semantic=False)
    sem.build_index(lib)
    docx(sources[0], [('Heading1', 'Water and memory'), 'Revised harbor lantern passage for generation three.'])
    lib.sync(semantic=False)
    # Build gen3 while suppressing automatic prune so we can observe prune_semantic_state directly.
    with monkeypatch.context() as patch:
        patch.setattr(sem, '_retain_generations', lambda _lib: {'applied': False})
        sem.build_index(lib)

    # Plant an obsolete legacy snapshot older than active_time so all three target kinds run in prune_locked.
    obsolete_snap = 'd' * 64
    snap_dir = root / 'snapshots'
    snap_dir.mkdir(parents=True, exist_ok=True)
    (snap_dir / f'{obsolete_snap}.sqlite3').write_bytes(b'obsolete-snapshot-db')
    (snap_dir / f'{obsolete_snap}.json').write_text(
        json.dumps(
            {
                'snapshot_id': obsolete_snap,
                'exact_generation': 'gen_obsolete_older',
                'created_at': '2020-01-01T00:00:00+00:00',
            }
        )
    )
    gen_dir = root / 'generations'
    shards_dir = root / 'shards'
    gen_dir_ident = (gen_dir.lstat().st_dev, gen_dir.lstat().st_ino)
    shards_dir_ident = (shards_dir.lstat().st_dev, shards_dir.lstat().st_ino)
    snap_dir_ident = (snap_dir.lstat().st_dev, snap_dir.lstat().st_ino)

    # 1. Fail-closed propagation: os.fsync error on shards/ must propagate BEFORE finish_operation
    # so the shard deletion journal stays intact on disk for the next cleanup.
    real_fsync = os.fsync
    fail_once = [True]

    def fail_shards_fsync(fd):
        st = os.fstat(fd)
        if fail_once[0] and (st.st_dev, st.st_ino) == shards_dir_ident:
            fail_once[0] = False
            raise OSError(errno.EIO, 'synthetic shards dir fsync failure')
        return real_fsync(fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, 'fsync', fail_shards_fsync)
        with pytest.raises(OSError, match='shards dir fsync failure'):
            prune_semantic_state(lib, apply=True)

    # Obsolete shard files were unlinked, yet the deletion journal MUST still exist!
    shard_journal = root / 'operations' / f'shard-{obsolete_shard}.json'
    assert shard_journal.is_file()
    assert not (shards_dir / f'{obsolete_shard}.usearch').exists()
    assert not (shards_dir / f'{obsolete_shard}.sqlite3').exists()

    # 2. Retry succeeds and records strict deletion -> directory-fsync -> finish_operation ordering!
    # Also plant one fresh obsolete generation dir and one fresh obsolete shard pair (owned via journals)
    # so this pass genuinely unlinks all three target kinds before syncing each target directory.
    extra_gen = 'sem_' + 'e' * 20
    begin_operation(root, 'generation', extra_gen, snapshot_id='e' * 64, action='delete')
    extra_folder = gen_dir / extra_gen
    extra_folder.mkdir()
    (extra_folder / 'generation.json').write_text('{}')

    extra_shard = 'semshard_' + 'b' * 20
    begin_operation(root, 'shard', extra_shard, action='delete', scope='final')
    extra_shard_idx = shards_dir / f'{extra_shard}.usearch'
    extra_shard_win = shards_dir / f'{extra_shard}.sqlite3'
    extra_shard_idx.write_bytes(b'obsolete-extra-shard-index')
    extra_shard_win.write_bytes(b'obsolete-extra-shard-windows')

    events: list[str] = []
    real_finish = ret.finish_operation

    def traced_fsync(fd):
        res = real_fsync(fd)
        st = os.fstat(fd)
        ident = (st.st_dev, st.st_ino)
        if ident == gen_dir_ident and not extra_folder.exists():
            events.append(f'fsync:generations:absent:{extra_gen}')
        elif ident == shards_dir_ident:
            if not (shards_dir / f'{obsolete_shard}.usearch').exists() and not (shards_dir / f'{obsolete_shard}.sqlite3').exists():
                events.append(f'fsync:shards:absent:{obsolete_shard}')
            if not extra_shard_idx.exists() and not extra_shard_win.exists():
                events.append(f'fsync:shards:absent:{extra_shard}')
        elif ident == snap_dir_ident and not (snap_dir / f'{obsolete_snap}.sqlite3').exists() and not (snap_dir / f'{obsolete_snap}.json').exists():
            events.append(f'fsync:snapshots:absent:{obsolete_snap}')
        return res

    def traced_finish(r, kind, identity):
        events.append(f'finish:{kind}:{identity}')
        return real_finish(r, kind, identity)

    with monkeypatch.context() as patch:
        patch.setattr(os, 'fsync', traced_fsync)
        patch.setattr(ret, 'finish_operation', traced_finish)
        result = prune_semantic_state(lib, apply=True)

    assert not result['skipped_paths']
    assert not shard_journal.exists()
    assert not extra_folder.exists()
    assert not extra_shard_idx.exists() and not extra_shard_win.exists()
    assert not (snap_dir / f'{obsolete_snap}.sqlite3').exists()
    assert f'finish:generation:{extra_gen}' in events
    assert f'finish:shard:{obsolete_shard}' in events
    assert f'finish:shard:{extra_shard}' in events
    assert f'finish:snapshot:{obsolete_snap}' in events
    # Every finish_operation must be preceded by a successful real fsync observing target absence.
    gen_fin_idx = events.index(f'finish:generation:{extra_gen}')
    shard_fin_idx = events.index(f'finish:shard:{obsolete_shard}')
    extra_shard_fin_idx = events.index(f'finish:shard:{extra_shard}')
    snap_fin_idx = events.index(f'finish:snapshot:{obsolete_snap}')
    assert f'fsync:generations:absent:{extra_gen}' in events[:gen_fin_idx]
    assert f'fsync:shards:absent:{obsolete_shard}' in events[:shard_fin_idx]
    assert f'fsync:shards:absent:{extra_shard}' in events[:extra_shard_fin_idx]
    assert f'fsync:snapshots:absent:{obsolete_snap}' in events[:snap_fin_idx]

    # 3. Sibling _cleanup_uncommitted_build must ALSO keep shard build journal when shards/ fsync fails.
    uncommitted_sid = 'semshard_' + 'c' * 20
    begin_operation(root, 'shard', uncommitted_sid, action='build')
    pending_file = shards_dir / f'{uncommitted_sid}.pending.usearch'
    pending_file.write_bytes(b'uncommitted-shard')

    cleanup_fsync_injected = [False]

    def always_fail_shards_fsync(fd):
        st = os.fstat(fd)
        if (st.st_dev, st.st_ino) == shards_dir_ident:
            cleanup_fsync_injected[0] = True
            raise OSError(errno.EIO, 'synthetic cleanup shards fsync failure')
        return real_fsync(fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, 'fsync', always_fail_shards_fsync)
        sem._cleanup_uncommitted_build(root, None, [uncommitted_sid])

    assert cleanup_fsync_injected[0] is True
    assert not pending_file.exists()
    assert (root / 'operations' / f'shard-{uncommitted_sid}.json').is_file()
    # Maintenance cleans up the retained journal once fsync succeeds again.
    cleanup_res = prune_semantic_state(lib, apply=True)
    assert not cleanup_res['skipped_paths']
    assert not (root / 'operations' / f'shard-{uncommitted_sid}.json').exists()
