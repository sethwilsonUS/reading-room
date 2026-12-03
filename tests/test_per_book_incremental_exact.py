"""Comprehensive verification for per-book incremental exact shards.

All tests use invented synthetic prose, synthetic EPUB/DOCX packages, and fake
providers. Never reads or modifies any real library.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
from pathlib import Path
import sqlite3

import pytest

from book_library import block_records, disk_guard, exact_index, form_options, passage_history, structure_cache
from book_library.cli import parser, run
from book_library.service import INDEX_VERSION, Library
from book_library.storage import SCHEMA, append_jsonl, atomic_json, now, open_sqlite, uid
from book_library.storage_maintenance import storage
from book_library.structure import STRUCTURE_SCHEMA
from test_block_records_characterization import _synthetic_docx
from test_semantic import fake_openai
from test_semantic_library import approve
from test_service import annotate, docx, seed
from test_store_each_fact_once import _build_multi_book_synthetic_fixture


def _add_synthetic_book(root: Path, title: str, slug: str, paragraphs: list[str | tuple[str, str]]) -> Path:
    book_path = _synthetic_docx(root / slug / f'{slug}.docx', paragraphs)
    catalog_path = root / '.catalog' / 'library.json'
    if catalog_path.exists():
        catalog = json.loads(catalog_path.read_text(encoding='utf-8'))
        catalog.setdefault('books', []).append({
            'title': title,
            'author': 'Nadia Lindholm',
            'folder': str(book_path.parent),
            'files': [{'path': str(book_path), 'name': book_path.name, 'format': 'docx'}],
        })
        catalog_path.write_text(json.dumps(catalog), encoding='utf-8')
    return book_path


def _shard_snapshot(lib: Library) -> dict[str, tuple[int, int, int, str]]:
    """Capture (ino, size, mtime_ns, sha256) for every shard in the active generation."""
    manifest = exact_index.load_active_manifest(lib)
    snap: dict[str, tuple[int, int, int, str]] = {}
    for wid, entry in manifest['works'].items():
        path = lib.state / 'generations' / entry['shard_file']
        st = path.lstat()
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        snap[wid] = (st.st_ino, st.st_size, st.st_mtime_ns, digest)
    return snap


def test_adding_one_book_updates_only_that_book_and_shares_unchanged_shards(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    lib = _build_multi_book_synthetic_fixture(root)
    gen1_active = lib._active()
    gen1_manifest = exact_index.load_active_manifest(lib)
    assert gen1_active['format'] == exact_index.GENERATION_FORMAT
    assert gen1_active['index_version'] == INDEX_VERSION
    assert len(gen1_manifest['works']) == 5

    before_shards = _shard_snapshot(lib)
    before_shard_ids = {wid: entry['shard_id'] for wid, entry in gen1_manifest['works'].items()}

    # Add 1 synthetic book and spy on _index_work to prove ONLY the new book is indexed.
    added_path = _add_synthetic_book(
        root,
        'Synthetic Observatory Almanac',
        'Synthetic Observatory Almanac',
        [
            ('Heading1', 'Winter Meridian Notes'),
            'The synthetic astrolabe recorded cobalt starlight over the northern pier.',
            'Careful meridian bearings calibrated every lantern gauge in the harbor.',
        ],
    )
    indexed_work_ids: list[str] = []
    original_index_work = lib._index_work

    def spy_index_work(db, w, files, edits):
        indexed_work_ids.append(w['id'])
        return original_index_work(db, w, files, edits)

    monkeypatch.setattr(lib, '_index_work', spy_index_work)
    result = lib.sync(semantic=False)

    assert result['changed'] is True
    assert result['rebuilt_works'] == 1
    assert result['reused_works'] == 5
    assert len(indexed_work_ids) == 1
    new_work_id = indexed_work_ids[0]
    assert new_work_id not in before_shard_ids

    gen2_manifest = exact_index.load_active_manifest(lib)
    assert gen2_manifest['previous_generation'] == gen1_active['generation']
    assert len(gen2_manifest['works']) == 6

    # Unchanged books keep exact same shard_id, inode, size, mtime_ns, and bytes.
    after_shards = _shard_snapshot(lib)
    for wid, before_info in before_shards.items():
        assert gen2_manifest['works'][wid]['shard_id'] == before_shard_ids[wid]
        assert after_shards[wid] == before_info

    # New book is searchable and readable alongside unchanged books.
    hit = lib.search('cobalt starlight', engine='exact')['direct'][0]
    assert hit['work_id'] == new_work_id
    assert hit['source_paths'] == [str(added_path)]
    assert lib.search('harbor beacon', engine='exact')['direct']

    # Storage report accurately distinguishes shared vs unique bytes without double-counting.
    report = storage(lib)
    exact_report = report['exact']
    assert exact_report['retained_generations'] == sorted([gen1_active['generation'], result['generation']])
    assert set(exact_report['shared_shard_ids']) == set(before_shard_ids.values())
    assert exact_report['unique_shard_ids'] == [gen2_manifest['works'][new_work_id]['shard_id']]

    expected_shared = sum(
        (lib.state / 'generations' / f'shards/{sid}.sqlite3').lstat().st_size
        for sid in exact_report['shared_shard_ids']
    )
    new_shard_path = lib.state / 'generations' / gen2_manifest['works'][new_work_id]['shard_file']
    gen1_manifest_path = lib.state / 'generations' / gen1_active['generation'] / 'generation.json'
    gen2_manifest_path = lib.state / 'generations' / result['generation'] / 'generation.json'
    expected_unique = (
        new_shard_path.lstat().st_size
        + gen1_manifest_path.lstat().st_size
        + gen2_manifest_path.lstat().st_size
    )
    assert exact_report['shared_bytes'] == expected_shared
    assert exact_report['unique_bytes'] == expected_unique
    # Total generations usage never double-counts shared shards.
    gen_files = [p for p in (lib.state / 'generations').rglob('*') if p.is_file() and not p.is_symlink()]
    assert report['components']['generations']['logical_bytes'] == sum(p.lstat().st_size for p in gen_files)
    # Adding 1 book wrote only 1 shard + tiny manifest (well under half the unchanged books' total).
    written_exact_bytes = new_shard_path.lstat().st_size + gen2_manifest_path.lstat().st_size
    assert written_exact_bytes < expected_shared * 0.25

    # Repeat sync is a clean no-op.
    assert lib.sync(semantic=False)['changed'] is False


def test_editing_book_or_curation_updates_only_affected_book(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    first = docx(root / 'Alpha' / 'Alpha.docx', [('Heading1', 'Tide'), 'Alpha brass tidewater ledger.'])
    second = docx(root / 'Beta' / 'Beta.docx', [('Heading1', 'Beacon'), 'Beta amber lighthouse journal.'])
    third = docx(root / 'Gamma' / 'Gamma.docx', [('Heading1', 'Anchor'), 'Gamma cedar pier notebook.'])
    lib = seed(root, [
        {'title': 'Alpha Volume', 'paths': [first]},
        {'title': 'Beta Volume', 'paths': [second]},
        {'title': 'Gamma Volume', 'paths': [third]},
    ])
    books = {b['title']: b['id'] for b in lib.books()}
    alpha_id, beta_id, gamma_id = books['Alpha Volume'], books['Beta Volume'], books['Gamma Volume']

    # 1. Edit only Beta's source file.
    snap1 = _shard_snapshot(lib)
    m1 = exact_index.load_active_manifest(lib)
    docx(second, [('Heading1', 'Beacon'), 'Beta revised obsidian lighthouse chronicle.'])
    r1 = lib.sync(semantic=False)
    assert r1['rebuilt_works'] == 1 and r1['reused_works'] == 2
    snap2 = _shard_snapshot(lib)
    m2 = exact_index.load_active_manifest(lib)
    assert snap2[alpha_id] == snap1[alpha_id]
    assert snap2[gamma_id] == snap1[gamma_id]
    assert m2['works'][beta_id]['shard_id'] != m1['works'][beta_id]['shard_id']
    # Old Beta shard stays on disk because Gen 1 (rollback) still references it!
    old_beta_shard = lib.state / 'generations' / m1['works'][beta_id]['shard_file']
    assert old_beta_shard.is_file()
    assert lib.search('obsidian lighthouse', engine='exact')['direct']
    assert not lib.search('"amber lighthouse"', engine='exact')['direct']
    assert not lib.search('amber', engine='exact')['direct']

    # 2. Annotate a passage in Alpha -> ONLY Alpha rebuilds.
    alpha_hit = lib.search('brass tidewater', engine='exact')['direct'][0]
    annotate(lib, alpha_hit['id'], 'Verified Coastal Archivist', field='attribution')
    r2 = lib.sync(semantic=False)
    assert r2['rebuilt_works'] == 1 and r2['reused_works'] == 2
    snap3 = _shard_snapshot(lib)
    assert snap3[beta_id] == snap2[beta_id]
    assert snap3[gamma_id] == snap2[gamma_id]
    assert snap3[alpha_id] != snap2[alpha_id]
    assert lib.search('brass tidewater', engine='exact')['direct'][0]['attribution'] == 'Verified Coastal Archivist'
    # Gen 1 is now 3rd-oldest and retired, so old_beta_shard (referenced ONLY by Gen 1) is cleaned up!
    assert not old_beta_shard.exists()

    # 3. Annotate a section in Gamma -> ONLY Gamma rebuilds.
    gamma_hit = lib.search('cedar pier', engine='exact')['direct'][0]
    annotate(lib, gamma_hit['section_id'], {'subjects': ['maritime-history']}, field='profile')
    r3 = lib.sync(semantic=False)
    assert r3['rebuilt_works'] == 1 and r3['reused_works'] == 2
    snap4 = _shard_snapshot(lib)
    assert snap4[alpha_id] == snap3[alpha_id]
    assert snap4[beta_id] == snap3[beta_id]
    assert snap4[gamma_id] != snap3[gamma_id]
    assert lib.search('cedar pier', filters={'subject': 'maritime-history'}, engine='exact')['direct']

    # 4. Removing Gamma's curation edit rebuilds ONLY Gamma and clears the facet.
    curation_path = lib.state / 'curation.jsonl'
    kept_lines = [
        line for line in curation_path.read_text(encoding='utf-8').splitlines()
        if gamma_hit['section_id'] not in line
    ]
    curation_path.write_text('\n'.join(kept_lines) + '\n', encoding='utf-8')
    r4 = lib.sync(semantic=False)
    assert r4['rebuilt_works'] == 1 and r4['reused_works'] == 2
    snap5 = _shard_snapshot(lib)
    assert snap5[alpha_id] == snap4[alpha_id]
    assert snap5[beta_id] == snap4[beta_id]
    assert snap5[gamma_id] != snap4[gamma_id]
    assert not lib.search('cedar pier', filters={'subject': 'maritime-history'}, engine='exact')['direct']


def test_interruption_after_first_new_shard_cleans_all_uncommitted_shards(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    base = docx(root / 'Base' / 'Base.docx', [('Heading1', 'Base'), 'Base steady harbor prose.'])
    lib = seed(root, [{'title': 'Base', 'paths': [base]}])
    gen1 = lib._active()['generation']
    base_snap = _shard_snapshot(lib)
    shards_before = set((lib.state / 'generations' / 'shards').iterdir())

    _add_synthetic_book(root, 'Added One', 'Added One', [('Heading1', 'One'), 'Added one prose.'])
    _add_synthetic_book(root, 'Added Two', 'Added Two', [('Heading1', 'Two'), 'Added two prose.'])
    original_index = lib._index_work
    calls = {'n': 0}

    def fail_on_second(db, w, files, edits):
        calls['n'] += 1
        if calls['n'] == 2:
            raise OSError('Simulated disk error on second new shard')
        return original_index(db, w, files, edits)

    monkeypatch.setattr(lib, '_index_work', fail_on_second)
    with pytest.raises(OSError, match='second new shard'):
        lib.sync(semantic=False)
    monkeypatch.setattr(lib, '_index_work', original_index)

    assert lib._active()['generation'] == gen1
    assert _shard_snapshot(lib) == base_snap
    assert set((lib.state / 'generations' / 'shards').iterdir()) == shards_before
    assert not list((lib.state / 'generations' / 'operations').iterdir())
    # Recovery succeeds cleanly on next sync.
    recovered = lib.sync(semantic=False)
    assert recovered['rebuilt_works'] == 2 and recovered['reused_works'] == 1
    assert len(lib.books()) == 3


def test_removal_and_rename_preserve_tombstones_previous_paths_and_unchanged_shards(tmp_path):
    root = tmp_path / 'books'
    first = docx(root / 'Alpha' / 'Original.docx', [('Heading1', 'Memory'), 'Alpha quartz shoreline witness.'])
    second = docx(root / 'Beta' / 'Stable.docx', [('Heading1', 'Harbor'), 'Beta stable granite harbor witness.'])
    lib = seed(root, [
        {'title': 'Alpha Study', 'paths': [first]},
        {'title': 'Beta Study', 'paths': [second]},
    ])
    books = {b['title']: b['id'] for b in lib.books()}
    alpha_id, beta_id = books['Alpha Study'], books['Beta Study']
    alpha_hit = lib.search('quartz shoreline', engine='exact')['direct'][0]
    annotate(lib, alpha_id, {'themes': ['coastal-memory']})
    annotate(lib, alpha_hit['section_id'], 'Archive Editor', field='attribution')
    lib.sync(semantic=False)

    # Save a durable selection in Alpha before rename.
    alpha_unit = lib.contents(alpha_id)['nodes'][0]['unit_id']
    unit_blocks = lib.read_unit(alpha_unit)['blocks']
    target_block = next(b for b in unit_blocks if 'quartz shoreline' in b['text'])
    saved_sel = lib.create_selection(
        alpha_unit,
        [{'block_id': target_block['id'], 'start': 0, 'end': len(target_block['text'])}],
    )
    sel_bytes_before = (lib.state / 'selections.jsonl').read_bytes()

    beta_snap_before = _shard_snapshot(lib)[beta_id]
    beta_shard_id = exact_index.load_active_manifest(lib)['works'][beta_id]['shard_id']

    # Rename Alpha file into a new filename (same folder).
    renamed = first.with_name('Renamed-Shoreline.docx')
    first.rename(renamed)
    assert lib.search('quartz shoreline', engine='exact')['direct'] == []  # stale path withheld
    rename_res = lib.sync(semantic=False)
    assert rename_res['rebuilt_works'] == 1 and rename_res['reused_works'] == 1
    assert _shard_snapshot(lib)[beta_id] == beta_snap_before
    assert exact_index.load_active_manifest(lib)['works'][beta_id]['shard_id'] == beta_shard_id

    # Verify Alpha identity, previous_paths, section ID, attribution, and selection survived rename.
    after_hit = lib.search('quartz shoreline', engine='exact')['direct'][0]
    assert after_hit['work_id'] == alpha_id
    assert after_hit['id'] == alpha_hit['id']
    assert after_hit['section_id'] == alpha_hit['section_id']
    assert after_hit['attribution'] == 'Archive Editor'
    assert after_hit['source_paths'] == [str(renamed)]
    alpha_book = lib.book(alpha_id)
    assert str(first) in alpha_book['files'][0]['previous_paths']
    assert alpha_book['profile']['themes'] == ['coastal-memory']
    assert lib.selection(saved_sel['id'])['available'] is True
    assert (lib.state / 'selections.jsonl').read_bytes() == sel_bytes_before

    # Remove Alpha file -> tombstone recorded, Beta shard still completely untouched.
    renamed.unlink()
    assert lib.search('quartz shoreline', engine='exact')['direct'] == []
    remove_res = lib.sync(semantic=False)
    assert remove_res['rebuilt_works'] == 1 and remove_res['reused_works'] == 1
    assert _shard_snapshot(lib)[beta_id] == beta_snap_before
    assert exact_index.load_active_manifest(lib)['works'][beta_id]['shard_id'] == beta_shard_id
    assert lib.status()['missing_files'] == [str(renamed)]
    tombstoned = lib.book(alpha_id)
    assert tombstoned['available'] is False
    assert tombstoned['files'][0]['state'] == 'missing'
    assert str(first) in tombstoned['files'][0]['previous_paths']
    assert tombstoned['profile']['themes'] == ['coastal-memory']
    assert lib.search('granite harbor', engine='exact')['direct']


def test_rollback_works_after_normal_update_and_after_interrupted_update(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    first = docx(root / 'One' / 'One.docx', [('Heading1', 'Opening'), 'First harbor lantern record.'])
    second = docx(root / 'Two' / 'Two.docx', [('Heading1', 'Second'), 'Second granite breakwater chronicle.'])
    lib = seed(root, [
        {'title': 'Book One', 'paths': [first]},
        {'title': 'Book Two', 'paths': [second]},
    ])
    gen1 = lib._active()['generation']
    m1 = exact_index.load_active_manifest(lib)

    # Gen 2: add Book Three.
    third = _add_synthetic_book(
        root, 'Book Three', 'Three',
        [('Heading1', 'Third'), 'Third emerald compass observation.'],
    )
    res2 = lib.sync(semantic=False)
    gen2 = res2['generation']
    assert res2['rebuilt_works'] == 1 and res2['reused_works'] == 2
    assert lib.search('emerald compass', engine='exact')['direct']

    # Interrupted Gen 3 (in-process exception mid-build after adding Book Four).
    fourth = _add_synthetic_book(
        root, 'Book Four', 'Four',
        [('Heading1', 'Fourth'), 'Fourth silver estuary journal.'],
    )
    original_index = lib._index_work

    def interrupt(db, w, files, edits):
        raise KeyboardInterrupt('Simulated mid-write crash')

    monkeypatch.setattr(lib, '_index_work', interrupt)
    with pytest.raises(KeyboardInterrupt):
        lib.sync(semantic=False)
    monkeypatch.setattr(lib, '_index_work', original_index)

    # Gen 2 is still active and clean; no leaked journals or partial shards remain.
    assert lib._active()['generation'] == gen2
    assert not list((lib.state / 'generations' / 'operations').iterdir())
    assert lib.search('emerald compass', engine='exact')['direct']
    assert not lib.search('silver estuary', engine='exact')['direct']

    # Roll back from Gen 2 to Gen 1 even after Gen 3 was interrupted!
    rolled = exact_index.rollback_exact_generation(lib)
    assert rolled['generation'] == gen1
    assert lib._active()['generation'] == gen1
    assert len(lib.books()) == 2
    assert lib.search('harbor lantern', engine='exact')['direct']
    assert lib.search('granite breakwater', engine='exact')['direct']
    assert not lib.search('emerald compass', engine='exact')['direct']
    hit1 = lib.search('harbor lantern', engine='exact')['direct'][0]
    assert 'First harbor lantern' in lib.read(hit1['id'], context=0)['passage']['text']
    cited1 = lib.cite(hit1['id'])
    assert cited1['source_identity']['generation'] == gen1
    assert cited1['full_note']

    # Gen 1's original shard files are intact and storage compact right after rollback does not break Gen 1 or Gen 2.
    compact_after_rollback = storage(lib, compact=True)
    assert gen1 in compact_after_rollback['exact']['retained_generations']
    assert gen2 in compact_after_rollback['exact']['retained_generations']
    assert all((lib.state / 'generations' / e['shard_file']).is_file() for e in m1['works'].values())

    # Subsequent sync resumes cleanly and indexes Books Three and Four.
    res_resume = lib.sync(semantic=False)
    assert res_resume['changed'] is True
    assert lib.search('emerald compass', engine='exact')['direct']
    assert lib.search('silver estuary', engine='exact')['direct']
    assert len(lib.books()) == 4
    assert third.exists() and fourth.exists()


def test_hard_crash_recovery_and_interrupted_deletion_via_adr0009_journals(tmp_path):
    root = tmp_path / 'books'
    first = docx(root / 'One' / 'One.docx', [('Heading1', 'One'), 'Harbor sounding ledger one.'])
    second = docx(root / 'Two' / 'Two.docx', [('Heading1', 'Two'), 'Harbor sounding ledger two.'])
    lib = seed(root, [
        {'title': 'Ledger One', 'paths': [first]},
        {'title': 'Ledger Two', 'paths': [second]},
    ])
    gen1 = lib._active()['generation']
    m1 = exact_index.load_active_manifest(lib)
    retained_shards = {e['shard_id'] for e in m1['works'].values()}

    gen_root = lib.state / 'generations'
    # Simulate a hard power-loss crash mid-build (no Python finally/except ran):
    # - uncommitted gen dir with partial temp file + build journal
    # - uncommitted pending shard + completed uncommitted shard + build journals
    crashed_gen = 'gen_' + '9' * 20
    crashed_pending_shard = 'shard_' + '8' * 20
    crashed_final_shard = 'shard_' + '7' * 20
    exact_index.begin_operation(gen_root, 'generation', crashed_gen, action='build')
    (gen_root / crashed_gen).mkdir(parents=True)
    (gen_root / crashed_gen / '.generation.json.tmp').write_text('partial', encoding='utf-8')
    exact_index.begin_operation(gen_root, 'shard', crashed_pending_shard, action='build')
    (gen_root / 'shards' / f'{crashed_pending_shard}.pending.sqlite3').write_bytes(b'partial sqlite')
    exact_index.begin_operation(gen_root, 'shard', crashed_final_shard, action='build')
    (gen_root / 'shards' / f'{crashed_final_shard}.sqlite3').write_bytes(b'uncommitted shard')

    # Simulate an interrupted deletion of a retired obsolete shard.
    interrupted_del_shard = 'shard_' + '6' * 20
    exact_index.begin_operation(gen_root, 'shard', interrupted_del_shard, action='delete')
    (gen_root / 'shards' / f'{interrupted_del_shard}.sqlite3').write_bytes(b'obsolete shard')

    # Active generation still serves reads cleanly despite crash leftovers.
    assert lib._active()['generation'] == gen1
    assert lib.search('sounding ledger one', engine='exact')['direct']

    # Read-only storage report detects all crashed/interrupted artifacts without mutating disk.
    plan = storage(lib)
    assert plan['mode'] == 'report'
    assert plan['exact']['reclaimable_bytes'] > 0
    assert (gen_root / crashed_gen).exists()
    assert (gen_root / 'shards' / f'{crashed_pending_shard}.pending.sqlite3').exists()

    # storage compact cleans up ONLY the journaled crashed/obsolete artifacts and keeps Gen 1 intact.
    compacted = storage(lib, compact=True)
    assert compacted['exact']['applied'] is True
    assert not (gen_root / crashed_gen).exists()
    assert not (gen_root / 'shards' / f'{crashed_pending_shard}.pending.sqlite3').exists()
    assert not (gen_root / 'shards' / f'{crashed_final_shard}.sqlite3').exists()
    assert not (gen_root / 'shards' / f'{interrupted_del_shard}.sqlite3').exists()
    assert not list((gen_root / 'operations').iterdir())
    for sid in retained_shards:
        assert (gen_root / 'shards' / f'{sid}.sqlite3').is_file()
    assert lib.search('sounding ledger two', engine='exact')['direct']


def test_adr0009_retention_protects_shared_shards_defers_for_readers_and_unknown_files(tmp_path):
    root = tmp_path / 'books'
    a = docx(root / 'A' / 'A.docx', [('Heading1', 'A'), 'Alpha coastal survey notes.'])
    b = docx(root / 'B' / 'B.docx', [('Heading1', 'B'), 'Beta coastal survey notes.'])
    lib = seed(root, [{'title': 'A', 'paths': [a]}, {'title': 'B', 'paths': [b]}])
    gen1 = lib._active()['generation']
    m1 = exact_index.load_active_manifest(lib)
    books = {bk['title']: bk['id'] for bk in lib.books()}
    a_shard_1 = m1['works'][books['A']]['shard_id']
    b_shard_1 = m1['works'][books['B']]['shard_id']

    # Gen 2: edit B only (A is shared with Gen 1, B gets b_shard_2).
    docx(b, [('Heading1', 'B'), 'Beta coastal survey revision two.'])
    gen2 = lib.sync(semantic=False)['generation']
    m2 = exact_index.load_active_manifest(lib)
    b_shard_2 = m2['works'][books['B']]['shard_id']
    assert m2['works'][books['A']]['shard_id'] == a_shard_1
    assert b_shard_2 != b_shard_1

    # While an exact reader is open on Gen 2, Gen 3 defers pruning Gen 1 and b_shard_1!
    with lib._db() as active_reader:
        docx(b, [('Heading1', 'B'), 'Beta coastal survey revision three.'])
        res3 = lib.sync(semantic=False)
        gen3 = res3['generation']
        assert res3['exact_retention']['applied'] is False
        assert 'readers' in res3['exact_retention']['deferred'].lower()
        assert (lib.state / 'generations' / gen1).is_dir()
        assert (lib.state / 'generations' / 'shards' / f'{b_shard_1}.sqlite3').is_file()
        # Reader on Gen 2 keeps reading cleanly!
        assert active_reader.execute('SELECT count(*) FROM passages').fetchone()[0] > 0

    # After reader closes, compact prunes Gen 1 + b_shard_1 ONLY; keeps Gen 2, Gen 3, a_shard_1 (shared!), b_shard_2, b_shard_3!
    m3 = exact_index.load_active_manifest(lib)
    b_shard_3 = m3['works'][books['B']]['shard_id']
    compacted = storage(lib, compact=True)
    assert compacted['exact']['applied'] is True
    assert compacted['exact']['retained_generations'] == sorted([gen2, gen3])
    assert set(compacted['exact']['shared_shard_ids']) == {a_shard_1}
    assert set(compacted['exact']['unique_shard_ids']) == {b_shard_2, b_shard_3}
    assert not (lib.state / 'generations' / gen1).exists()
    assert not (lib.state / 'generations' / 'shards' / f'{b_shard_1}.sqlite3').exists()
    assert (lib.state / 'generations' / 'shards' / f'{a_shard_1}.sqlite3').is_file()
    assert (lib.state / 'generations' / 'shards' / f'{b_shard_2}.sqlite3').is_file()
    assert (lib.state / 'generations' / 'shards' / f'{b_shard_3}.sqlite3').is_file()

    # Unknown file/dir in generations/ sets uncertain_generation and defers ALL shard deletion + preserves unknown file.
    unknown_gen = lib.state / 'generations' / 'unrecognized-backup'
    unknown_gen.mkdir()
    (unknown_gen / 'note.txt').write_text('keep me', encoding='utf-8')
    orphan_shard = lib.state / 'generations' / 'shards' / ('shard_' + 'e' * 20 + '.sqlite3')
    orphan_shard.write_bytes(b'do not delete while uncertain')
    unknown_shard = lib.state / 'generations' / 'shards' / 'random-file.bin'
    unknown_shard.write_bytes(b'unknown shard file')
    external = tmp_path / 'external-target.txt'
    external.write_text('outside target', encoding='utf-8')
    symlink_shard = lib.state / 'generations' / 'shards' / ('shard_' + 'f' * 20 + '.sqlite3')
    symlink_shard.symlink_to(external)

    cautious = storage(lib, compact=True)
    assert str(unknown_gen) in cautious['exact']['skipped_paths']
    assert str(unknown_shard) in cautious['exact']['skipped_paths']
    assert str(symlink_shard) in cautious['exact']['skipped_paths']
    assert orphan_shard.read_bytes() == b'do not delete while uncertain'
    assert unknown_shard.read_bytes() == b'unknown shard file'
    assert external.read_text(encoding='utf-8') == 'outside target'
    assert symlink_shard.is_symlink()
    assert cautious['structure']['deferred']


def test_storage_deduplicates_hardlinked_shared_files_and_is_read_only(tmp_path):
    root = tmp_path / 'books'
    first = docx(root / 'One' / 'One.docx', [('Heading1', 'One'), 'Harbor limestone survey.'])
    lib = seed(root, [{'title': 'One', 'paths': [first]}])
    second = _add_synthetic_book(root, 'Two', 'Two', [('Heading1', 'Two'), 'Estuary granite survey.'])
    lib.sync(semantic=False)

    # Hardlink one shared shard into an extra path inside .library/generations to prove zero double-counting.
    m = exact_index.load_active_manifest(lib)
    first_wid = next(b['id'] for b in lib.books() if b['title'] == 'One')
    shared_path = lib.state / 'generations' / m['works'][first_wid]['shard_file']
    before_report = storage(lib)
    before_bytes = before_report['components']['generations']['logical_bytes']
    hardlink = lib.state / 'generations' / 'hardlink-alias.bin'
    hardlink.hardlink_to(shared_path)

    # Snapshot all files before read-only report.
    snap_before = {
        str(p.relative_to(root)): (p.lstat().st_mtime_ns, p.lstat().st_size)
        for p in root.rglob('*')
        if p.is_file() and not p.is_symlink()
    }
    cli_report = run(parser().parse_args(['--root', str(root), 'storage', '--json']))
    snap_after = {
        str(p.relative_to(root)): (p.lstat().st_mtime_ns, p.lstat().st_size)
        for p in root.rglob('*')
        if p.is_file() and not p.is_symlink()
    }
    assert snap_after == snap_before
    # Hardlinked inode is counted ONCE, not twice.
    assert cli_report['components']['generations']['logical_bytes'] == before_bytes
    assert second.exists()


def test_sharded_corpus_wide_bm25_matches_monolithic_single_db_ranking(tmp_path):
    root = tmp_path / 'books'
    lib = _build_multi_book_synthetic_fixture(root)
    # Add diverse vocabulary density across books and facets to exercise multi-term BM25 + filters.
    _add_synthetic_book(
        root,
        'Focused Beacon Monograph',
        'Focused Beacon Monograph',
        [
            ('Heading1', 'Beacon Resonance'),
            'Beacon resonance beacon resonance lantern harbor acoustic signal.',
            ('Heading1', 'Granite Breakwater'),
            'Granite breakwater measures winter tidewater along the estuary.',
        ],
    )
    lib.sync(semantic=False)
    books = {b['title']: b['id'] for b in lib.books()}
    annotate(lib, books['Focused Beacon Monograph'], {'subjects': ['acoustics'], 'forms': ['monograph']})
    lib.sync(semantic=False)

    # Materialize a monolithic single-DB copy containing the exact same rows from all shards.
    mono_root = tmp_path / 'mono'
    mono_root.mkdir()
    mono_lib = Library(mono_root)
    (mono_lib.state / 'generations').mkdir(parents=True)
    # Copy catalog and taxonomy so metadata/filtering matches.
    for fname in ('catalog.json', 'taxonomy.json', 'curation.jsonl', 'usage.jsonl'):
        src = lib.state / fname
        if src.exists():
            (mono_lib.state / fname).write_bytes(src.read_bytes())
    (mono_lib.state / 'focuses').mkdir(exist_ok=True)
    for f in (lib.state / 'focuses').glob('*.json'):
        (mono_lib.state / 'focuses' / f.name).write_bytes(f.read_bytes())

    mono_gen = 'gen_' + 'c' * 20
    mono_db_path = mono_lib.state / 'generations' / f'{mono_gen}.sqlite3'
    with lib._db() as src_db, open_sqlite(mono_db_path) as dst:
        dst.executescript(SCHEMA)
        dst.executescript(STRUCTURE_SCHEMA)
        for table in (
            'works', 'sections', 'blocks', 'block_files', 'block_sections',
            'block_heading_paths', 'block_members', 'passages', 'facets',
            'outline_nodes', 'reading_units', 'unit_blocks',
        ):
            for _wid, sdb in src_db.iter_work_shards():
                rows = sdb.execute(f'SELECT * FROM "{table}"').fetchall()
                if rows:
                    ph = ','.join('?' for _ in rows[0])
                    dst.executemany(f'INSERT INTO "{table}" VALUES({ph})', [tuple(r) for r in rows])
        dst.execute("INSERT INTO passage_fts(passage_fts) VALUES('rebuild')")
        dst.execute('INSERT INTO metadata VALUES(?,?)', ('generation', mono_gen))
        dst.execute('INSERT INTO metadata VALUES(?,?)', ('block_format', 'normalized_v1'))
        dst.commit()
    atomic_json(mono_lib.state / 'current.json', {'generation': mono_gen, 'database': f'{mono_gen}.sqlite3'})

    queries = [
        ('beacon', None),
        ('beacon resonance lantern', None),
        ('"beacon resonance"', None),
        ('harbor granite winter tidewater', None),
        ('beacon resonance', {'subject': 'acoustics'}),
        ('beacon resonance', {'form': 'monograph'}),
        ('beacon', {'book': books['Focused Beacon Monograph']}),
    ]
    for q, flt in queries:
        sharded_res = lib.search(q, filters=flt, engine='exact')
        mono_res = mono_lib.search(q, filters=flt, engine='exact')
        assert [(h['id'], h['score']) for h in sharded_res['direct']] == [
            (h['id'], h['score']) for h in mono_res['direct']
        ], f'Ranking mismatch for query={q!r}, filters={flt!r}'
        assert [(h['id'], h['score']) for h in sharded_res['connections']] == [
            (h['id'], h['score']) for h in mono_res['connections']
        ], f'Connection ranking mismatch for query={q!r}, filters={flt!r}'


def test_legacy_v7_monolithic_generation_reads_upgrades_and_rolls_back_cleanly(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    first = docx(root / 'One' / 'One.docx', [('Heading1', 'Harbor'), 'Synthetic v7 legacy harbor prose.'])
    lib = seed(root, [{'title': 'Legacy V7 Book', 'paths': [first]}])

    # Build a legacy v7 monolithic single-DB generation from the sharded generation.
    legacy_gen = 'gen_' + 'd' * 20
    legacy_path = lib.state / 'generations' / f'{legacy_gen}.sqlite3'
    with lib._db() as src, open_sqlite(legacy_path) as dst:
        dst.executescript(SCHEMA)
        dst.executescript(STRUCTURE_SCHEMA)
        for table in (
            'works', 'sections', 'blocks', 'block_files', 'block_sections',
            'block_heading_paths', 'block_members', 'passages', 'facets',
            'outline_nodes', 'reading_units', 'unit_blocks',
        ):
            rows = src.execute(f'SELECT * FROM "{table}"').fetchall()
            if rows:
                ph = ','.join('?' for _ in rows[0])
                dst.executemany(f'INSERT INTO "{table}" VALUES({ph})', [tuple(r) for r in rows])
        dst.execute("INSERT INTO passage_fts(passage_fts) VALUES('rebuild')")
        dst.execute('INSERT INTO metadata VALUES(?,?)', ('generation', legacy_gen))
        dst.execute('INSERT INTO metadata VALUES(?,?)', ('block_format', 'normalized_v1'))
        dst.commit()

    # Remove sharded generation so only legacy v7 exists.
    import shutil
    active = lib._active()
    for item in list((lib.state / 'generations').iterdir()):
        if item == legacy_path:
            continue
        if item.is_dir():
            shutil.rmtree(item)
        else:
            item.unlink()
    atomic_json(lib.state / 'current.json', {
        'generation': legacy_gen,
        'database': legacy_path.name,
        'built_at': active['built_at'],
        'curation_hash': active['curation_hash'],
        'source_signature': active['source_signature'],
        'extract_version': active['extract_version'],
        'index_version': '7',
        'structure_version': active['structure_version'],
    })

    # Readable on v7 and flagged index_pending=True.
    assert lib.status()['index_pending'] is True
    v7_hit = lib.search('legacy harbor', engine='exact')['direct'][0]

    # Zero paid requests during normal upgrade sync.
    monkeypatch.setattr(
        'book_library.semantic.embed_openai',
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError('No paid calls during exact upgrade')),
    )
    upgraded = lib.sync(semantic=False)
    assert upgraded['changed'] is True
    assert lib._active()['format'] == exact_index.GENERATION_FORMAT
    assert lib._active()['previous_generation'] == legacy_gen
    assert legacy_path.is_file()
    assert lib.search('legacy harbor', engine='exact')['direct'][0]['id'] == v7_hit['id']

    # Rollback to the retained legacy v7 monolithic DB works cleanly!
    rolled = exact_index.rollback_exact_generation(lib)
    assert rolled['generation'] == legacy_gen
    assert rolled['database'] == legacy_path.name
    assert lib.search('legacy harbor', engine='exact')['direct'][0]['id'] == v7_hit['id']


def test_empty_library_and_manifest_boundary_validation(tmp_path):
    # 0-book empty library works across sync, status, books, search, storage report/compact.
    root = tmp_path / 'empty'
    root.mkdir()
    lib = Library(root)
    res = lib.sync(semantic=False)
    assert res['changed'] is True
    assert res['rebuilt_works'] == 0 and res['reused_works'] == 0
    assert lib.books() == []
    assert lib.status()['passages'] == 0
    assert lib.search('harbor', engine='exact')['direct'] == []
    assert storage(lib)['exact']['retained_shard_ids'] == []
    assert storage(lib, compact=True)['exact']['applied'] is True

    # Negative boundary validation: valid outer manifest with one invalid/missing field must fail closed.
    valid = exact_index.load_active_manifest(lib)
    bad_cases = [
        {**valid, 'version': 2},
        {**valid, 'format': 'legacy'},
        {**valid, 'generation': 'bad_id'},
        {**valid, 'previous_generation': '../escape'},
        {**valid, 'built_at': '2026-12-01T12:00:00'},  # missing timezone
        {**valid, 'totals': {**valid['totals'], 'works': True}},  # bool instead of strict int
        {**valid, 'totals': {**valid['totals'], 'passages': -1}},
        {**valid, 'work_order': ['work_missing']},
        {
            **valid,
            'totals': {**valid['totals'], 'works': 1},
            'work_order': ['work_1'],
            'works': {
                'work_1': {
                    'shard_id': 'shard_' + 'a' * 20,
                    'shard_file': '../escape.sqlite3',
                    'work_signature': 'a' * 64,
                    'structure_signature': None,
                    'title': 'T',
                    'author': 'A',
                    'available': True,
                    'passages': 0,
                    'nonboilerplate_passages': 0,
                    'sections': 0,
                    'fts_total_tokens': 0,
                }
            },
        },
    ]
    for payload in bad_cases:
        with pytest.raises(ValueError):
            exact_index.validate_manifest(payload)


def test_incremental_add_makes_zero_paid_calls_when_semantic_cache_exists(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    first = docx(root / 'One' / 'One.docx', [('Heading1', 'One'), 'Alpha harbor signal notes.'])
    lib = seed(root, [{'title': 'One', 'paths': [first]}])
    calls = fake_openai(monkeypatch, lib.state)
    approve(lib, 'openai')
    lib.sync(semantic=True)
    initial_calls = len(calls)
    assert initial_calls > 0

    # Adding a book with semantic=False makes ZERO paid requests and preserves costs.jsonl byte-for-byte.
    costs_before = (lib.state / 'costs.jsonl').read_bytes()
    _add_synthetic_book(root, 'Two', 'Two', [('Heading1', 'Two'), 'Beta coastal compass notes.'])
    res = lib.sync(semantic=False)
    assert res['rebuilt_works'] == 1 and res['reused_works'] == 1
    assert len(calls) == initial_calls
    assert (lib.state / 'costs.jsonl').read_bytes() == costs_before


def test_adversarial_edge_cases_duplicate_shard_distinct_count_and_journaled_rollback(tmp_path):
    root = tmp_path / 'books'
    one = docx(root / 'One' / 'One.docx', [('Heading1', 'Ch1'), 'First shared author prose.'])
    two = docx(root / 'Two' / 'Two.docx', [('Heading1', 'Ch2'), 'Second shared author prose.'])
    lib = seed(root, [
        {'title': 'Book One', 'author': 'Shared Synthetic Author', 'paths': [one]},
        {'title': 'Book Two', 'author': 'Shared Synthetic Author', 'paths': [two]},
    ])

    # COUNT(DISTINCT attribution) across 2 shards with the same author must return a single row [(1,)].
    with lib._db() as db:
        distinct_rows = [tuple(r) for r in db.execute('SELECT COUNT(DISTINCT attribution) FROM passages').fetchall()]
        total_rows = [tuple(r) for r in db.execute('SELECT COUNT(*) FROM passages').fetchall()]
    assert distinct_rows == [(1,)]
    assert total_rows == [(2,)]

    # Duplicate shard_id inside a single manifest must fail validation.
    m = exact_index.load_active_manifest(lib)
    wids = list(m['works'])
    dup_manifest = {
        **m,
        'works': {
            wids[0]: m['works'][wids[0]],
            wids[1]: {**m['works'][wids[1]], 'shard_id': m['works'][wids[0]]['shard_id'], 'shard_file': m['works'][wids[0]]['shard_file']},
        },
    }
    with pytest.raises(ValueError, match='Duplicate shard'):
        exact_index.validate_manifest(dup_manifest)

    # Rollback refuses a generation that carries an active operation journal.
    crashed_gen = 'gen_' + 'a' * 20
    gen_root = lib.state / 'generations'
    exact_index.begin_operation(gen_root, 'generation', crashed_gen, action='build')
    (gen_root / crashed_gen).mkdir()
    atomic_json(gen_root / crashed_gen / 'generation.json', {**m, 'generation': crashed_gen})
    with pytest.raises(ValueError, match='incomplete operation journal'):
        exact_index.rollback_exact_generation(lib, target_generation=crashed_gen)
    # Fallback rollback also ignores the journaled generation instead of rolling back to it.
    with pytest.raises(ValueError, match='No retained rollback'):
        exact_index.rollback_exact_generation(lib)


def test_sharded_multi_shard_aggregates_subqueries_and_compound_queries(tmp_path):
    root = tmp_path / 'books'
    one = docx(
        root / 'One' / 'One.docx',
        [('Heading1', 'Ch1a'), 'First prose.', ('Heading1', 'Ch1b'), 'Second prose.'],
    )
    two = docx(root / 'Two' / 'Two.docx', [('Heading1', 'Ch2a'), 'Third prose.'])
    three = docx(
        root / 'Three' / 'Three.docx',
        [
            ('Heading1', 'Ch3a'), 'Fourth prose.',
            ('Heading1', 'Ch3b'), 'Fifth prose.',
            ('Heading1', 'Ch3c'), 'Sixth prose.',
        ],
    )
    lib = seed(root, [
        {'title': 'Book One', 'author': 'Shared Author', 'paths': [one]},
        {'title': 'Book Two', 'author': 'Shared Author', 'paths': [two]},
        {'title': 'Book Three', 'author': 'Distinct Author', 'paths': [three]},
    ])
    by_title = {b['title']: b['id'] for b in lib.books()}
    wids = [by_title['Book One'], by_title['Book Two'], by_title['Book Three']]
    assert len(wids) == 3

    with lib._db() as db:
        # Multi-shard aggregates must return exactly one corpus-wide aggregated row.
        assert [tuple(r) for r in db.execute('SELECT COUNT(DISTINCT attribution) FROM passages').fetchall()] == [(2,)]
        agg_rows = [
            tuple(r)
            for r in db.execute(
                'SELECT COUNT(*), MIN(ordinal), MAX(ordinal), AVG(ordinal), TOTAL(ordinal) FROM passages'
            ).fetchall()
        ]
        assert len(agg_rows) == 1
        assert agg_rows[0][0] == 6
        assert agg_rows[0][1] == 1
        assert agg_rows[0][2] == 3
        assert agg_rows[0][4] == pytest.approx(10.0)
        assert agg_rows[0][3] == pytest.approx(10.0 / 6.0)

        gc_rows = [tuple(r) for r in db.execute('SELECT GROUP_CONCAT(id) FROM works').fetchall()]
        assert len(gc_rows) == 1
        assert set(gc_rows[0][0].split(',')) == set(wids)

        assert [tuple(r) for r in db.execute('SELECT COUNT(*) FROM passages LIMIT 1').fetchall()] == [(6,)]

        # Compound queries (UNION, EXCEPT, INTERSECT) must span all shards, never route to one shard.
        union_ids = {
            r[0]
            for r in db.execute(
                'SELECT id FROM works WHERE id=? UNION SELECT id FROM works WHERE id=?',
                (wids[0], wids[1]),
            ).fetchall()
        }
        assert union_ids == {wids[0], wids[1]}

        except_ids = {
            r[0]
            for r in db.execute(
                'SELECT id FROM works EXCEPT SELECT id FROM works WHERE id=?',
                (wids[0],),
            ).fetchall()
        }
        assert except_ids == {wids[1], wids[2]}

        intersect_ids = {
            r[0]
            for r in db.execute(
                'SELECT id FROM works INTERSECT SELECT id FROM works WHERE id IN (?, ?)',
                (wids[0], wids[2]),
            ).fetchall()
        }
        assert intersect_ids == {wids[0], wids[2]}

        # Cross-shard subquery, CTE, and window function must compute across the whole corpus.
        subquery_ids = {
            r[0]
            for r in db.execute(
                'SELECT id FROM works WHERE author IN (SELECT author FROM works WHERE id=?)',
                (wids[0],),
            ).fetchall()
        }
        assert subquery_ids == {wids[0], wids[1]}

        cte_rows = [tuple(r) for r in db.execute('WITH all_w AS (SELECT id FROM works) SELECT COUNT(*) FROM all_w').fetchall()]
        assert cte_rows == [(3,)]

        win_rows = [tuple(r) for r in db.execute('SELECT id, ROW_NUMBER() OVER (ORDER BY id) FROM works').fetchall()]
        assert [r[1] for r in win_rows] == [1, 2, 3]

        # Normalized block_sections.default_flags and compact !br:1: framing survive multi-shard merge queries.
        sec_rows = db.execute(
            'SELECT section_id, work_id, default_flags FROM block_sections ORDER BY section_id'
        ).fetchall()
        assert len(sec_rows) == 6
        assert all(isinstance(r['default_flags'], int) and r['default_flags'] > 0 for r in sec_rows)

        # Legacy JSON rows containing a literal '_v' key still decode cleanly across sharded queries.
        sample_block = db.execute('SELECT id, work_id, section_id, ordinal, file_id, text, data FROM blocks LIMIT 1').fetchone()
        assert sample_block['data'].startswith(
            f'{block_records.COMPACT_RECORD_PREFIX}{block_records.NORMALIZED_BLOCK_VERSION}:'
        )
        legacy_row = {
            **dict(sample_block),
            'data': json.dumps({
                'id': sample_block['id'],
                'work_id': sample_block['work_id'],
                'section_id': sample_block['section_id'],
                'global_ordinal': sample_block['ordinal'],
                'file_id': sample_block['file_id'],
                'text': sample_block['text'],
                'kind': 'paragraph',
                '_v': 'literal-legacy-field',
            }),
        }
        decoded_legacy = block_records.decode_block_row(legacy_row, db=db)
        assert decoded_legacy['_v'] == 'literal-legacy-field'
        assert decoded_legacy['text'] == sample_block['text']


def test_single_shard_and_conjunct_splitting_and_fast_work_id_routing(tmp_path, monkeypatch):
    # Direct unit tests for top-level AND splitting after alphanumeric/punctuation tokens.
    assert exact_index._split_top_level_and('boilerplate=0 AND work_id=?') == ['boilerplate=0', 'work_id=?']
    assert exact_index._split_top_level_and('(a=1)AND(work_id=?)') == ['(a=1)', '(work_id=?)']
    assert exact_index._split_top_level_and("command=1 AND title='a and b' AND work_id=?") == [
        'command=1',
        "title='a and b'",
        'work_id=?',
    ]
    assert exact_index._has_top_level_or('(id=?)OR(id=?)') is True
    assert exact_index._has_top_level_or("title='x or y' AND order_num=1") is False

    root = tmp_path / 'books'
    one = docx(root / 'One' / 'One.docx', [('Heading1', 'Ch1'), 'Alpha ledger entry.'])
    two = docx(root / 'Two' / 'Two.docx', [('Heading1', 'Ch2'), 'Beta ledger entry.'])
    lib = seed(root, [
        {'title': 'Book One', 'paths': [one]},
        {'title': 'Book Two', 'paths': [two]},
    ])
    wids = [b['id'] for b in lib.books()]

    with lib._db() as db:
        first_pid = db.execute('SELECT id FROM passages WHERE work_id=? LIMIT 1', (wids[0],)).fetchone()['id']

        touched: list[str] = []
        orig_shard_for_work = db.shard_for_work

        def spy_shard_for_work(work_id: str):
            touched.append(work_id)
            return orig_shard_for_work(work_id)

        monkeypatch.setattr(db, 'shard_for_work', spy_shard_for_work)
        monkeypatch.setattr(
            db,
            'find_owner',
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError('find_owner should not run when work_id=? is present')),
        )

        # WHERE boilerplate=0 AND work_id=? must route directly to wids[0] only.
        rows = db.execute(
            'SELECT id FROM passages WHERE boilerplate=0 AND work_id=? ORDER BY ordinal',
            (wids[0],),
        ).fetchall()
        assert [r['id'] for r in rows] == [first_pid]
        assert touched == [wids[0]]

        # WHERE id=? AND work_id=? must prefer O(1) work_id routing without calling find_owner.
        touched.clear()
        row = db.execute(
            'SELECT id FROM passages WHERE id=? AND work_id=?',
            (first_pid, wids[0]),
        ).fetchone()
        assert row is not None and row['id'] == first_pid
        assert touched == [wids[0]]

        # Top-level OR without spaces must not misroute to a single shard.
        or_rows = {
            r[0]
            for r in db.execute('SELECT id FROM works WHERE (id=?)OR(id=?)', (wids[0], wids[1])).fetchall()
        }
        assert or_rows == set(wids)


def test_rollback_refuses_generation_with_active_shard_operation_journal(tmp_path):
    root = tmp_path / 'books'
    one = docx(root / 'One' / 'One.docx', [('Heading1', 'Ch1'), 'Genesis harbor signal.'])
    lib = seed(root, [{'title': 'Book One', 'paths': [one]}])
    gen1 = lib._active()['generation']
    m1 = exact_index.load_active_manifest(lib)
    shard1 = next(iter(m1['works'].values()))['shard_id']

    _add_synthetic_book(root, 'Book Two', 'Two', [('Heading1', 'Ch2'), 'Second harbor signal.'])
    lib.sync(semantic=False)
    gen2 = lib._active()['generation']
    assert lib._active()['previous_generation'] == gen1

    gen_root = lib.state / 'generations'
    for action in ('delete', 'build'):
        exact_index.begin_operation(gen_root, 'shard', shard1, action=action)
        try:
            with pytest.raises(ValueError, match='incomplete operation journal'):
                exact_index.rollback_exact_generation(lib, target_generation=gen1)
            with pytest.raises(ValueError, match='No retained rollback'):
                exact_index.rollback_exact_generation(lib)
            assert lib._active()['generation'] == gen2
        finally:
            exact_index.finish_operation(gen_root, 'shard', shard1)

    # Once the shard journal is cleared, rollback to Gen 1 succeeds cleanly.
    rolled = exact_index.rollback_exact_generation(lib)
    assert rolled['generation'] == gen1
    assert lib._active()['generation'] == gen1


def test_reader_lock_acquired_before_active_read_refuses_symlinks_and_releases_on_error(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    one = docx(root / 'One' / 'One.docx', [('Heading1', 'Ch1'), 'Anchor harbor signal.'])
    lib = seed(root, [{'title': 'Book One', 'paths': [one]}])
    wid = lib.books()[0]['id']
    gen_root = lib.state / 'generations'
    lock_path = gen_root / 'readers.lock'
    assert lock_path.is_file()

    def _try_exclusive_lock() -> bool:
        with lock_path.open('rb+') as probe:
            try:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            fcntl.flock(probe, fcntl.LOCK_UN)
            return True

    # Verify LOCK_SH is already held BEFORE lib._active() reads current.json.
    orig_active = lib._active
    lock_held_during_active: list[bool] = []

    def spy_active():
        lock_held_during_active.append(not _try_exclusive_lock())
        return orig_active()

    monkeypatch.setattr(lib, '_active', spy_active)

    with exact_index.open_exact_db(lib) as db:
        assert lock_held_during_active == [True]
        assert db.execute('SELECT COUNT(*) FROM works').fetchone()[0] == 1
        assert _try_exclusive_lock() is False
    assert _try_exclusive_lock() is True

    lock_held_during_active.clear()
    with exact_index.open_work_shard_connection(lib, wid) as sdb:
        assert lock_held_during_active == [True]
        assert sdb.execute('SELECT COUNT(*) FROM works').fetchone()[0] == 1
        assert _try_exclusive_lock() is False
    assert _try_exclusive_lock() is True

    monkeypatch.setattr(lib, '_active', orig_active)

    # Failed open_work_shard_connection and failed open_exact_db must release lock without double-close errors.
    with pytest.raises(ValueError, match='Unknown book'):
        exact_index.open_work_shard_connection(lib, 'work_missing')
    assert _try_exclusive_lock() is True

    manifest_path = gen_root / lib._active()['manifest']
    saved_manifest = manifest_path.read_bytes()
    try:
        manifest_path.write_text('{corrupt', encoding='utf-8')
        with pytest.raises(json.JSONDecodeError):
            exact_index.open_exact_db(lib)
        assert _try_exclusive_lock() is True
    finally:
        manifest_path.write_bytes(saved_manifest)

    # Symlinked readers.lock must be refused (never silently skipped) by both entry points.
    real_target = tmp_path / 'external-lock'
    real_target.write_bytes(b'')
    lock_path.unlink()
    lock_path.symlink_to(real_target)
    try:
        with pytest.raises(ValueError, match='readers lock'):
            exact_index.open_exact_db(lib)
        with pytest.raises(ValueError, match='readers lock'):
            exact_index.open_work_shard_connection(lib, wid)
    finally:
        lock_path.unlink()
        lock_path.touch()


def test_colliding_sharded_and_legacy_generation_ids_fail_closed(tmp_path):
    root = tmp_path / 'books'
    one = docx(root / 'One' / 'One.docx', [('Heading1', 'Ch1'), 'First beacon prose.'])
    lib = seed(root, [{'title': 'Book One', 'paths': [one]}])
    gen1 = lib._active()['generation']

    _add_synthetic_book(root, 'Book Two', 'Two', [('Heading1', 'Ch2'), 'Second beacon prose.'])
    lib.sync(semantic=False)
    gen2 = lib._active()['generation']
    assert lib._active()['previous_generation'] == gen1

    # Add a colliding legacy <gen1>.sqlite3 beside the sharded <gen1>/ directory.
    gen_root = lib.state / 'generations'
    colliding_legacy = gen_root / f'{gen1}.sqlite3'
    with open_sqlite(colliding_legacy) as db:
        db.executescript(SCHEMA)
        db.execute('INSERT INTO metadata VALUES (?, ?)', ('generation', gen1))
        db.commit()

    plan = exact_index.plan_exact_retention(lib)
    assert str(gen_root / gen1) in plan['skipped_paths']
    assert str(colliding_legacy) in plan['skipped_paths']
    assert plan['shard_paths'] == []
    assert plan['generation_paths'] == []
    assert plan['operations'] == []

    # Rollback refuses colliding representations both explicitly and on fallback.
    with pytest.raises(ValueError, match='conflicting generation representations'):
        exact_index.rollback_exact_generation(lib, target_generation=gen1)
    with pytest.raises(ValueError, match='No retained rollback'):
        exact_index.rollback_exact_generation(lib)
    assert lib._active()['generation'] == gen2

    # Structure cache retention also defers conservatively on colliding representations.
    sc = structure_cache.maintain_structure_cache(lib, apply=False)
    if (lib.state / 'structure-analysis').exists():
        assert 'Conflicting exact generation representations' in sc.get('deferred', '')


def test_publish_journal_unlink_failure_retains_published_generation(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    one = docx(root / 'One' / 'One.docx', [('Heading1', 'Ch1'), 'Harbor beacon one.'])
    lib = seed(root, [{'title': 'Book One', 'paths': [one]}])
    _add_synthetic_book(root, 'Book Two', 'Two', [('Heading1', 'Ch2'), 'Harbor beacon two.'])

    # Case 1: OSError while clearing post-publish journals must keep published generation intact,
    # leaving leftover build journals for maintenance (which clears them on sync/compact).
    orig_finish = exact_index.finish_operation

    def fail_unlink(gen_root, kind, identity):
        raise PermissionError('simulated journal unlink failure')

    monkeypatch.setattr(exact_index, 'finish_operation', fail_unlink)
    res = lib.sync(semantic=False)
    assert res['changed'] is True
    published_gen = res['generation']
    assert lib._active()['generation'] == published_gen
    assert exact_index.active_shards_intact(lib)
    assert len(lib.search('beacon', engine='exact')['direct']) == 2
    # Maintenance at end of sync already reconciled the leftover build journals without deleting the generation.
    ops_dir = lib.state / 'generations' / 'operations'
    assert list(ops_dir.glob('*.json')) == []

    # Also verify a non-OSError raised inside finish_operation AFTER current.json replacement
    # does NOT run _cleanup_failed_build on the newly published generation, leaving journals for maintenance.
    _add_synthetic_book(root, 'Book Three', 'Three', [('Heading1', 'Ch3'), 'Harbor beacon three.'])

    def boom_after_publish(gen_root, kind, identity):
        raise RuntimeError('unexpected post-publish failure')

    monkeypatch.setattr(exact_index, 'finish_operation', boom_after_publish)
    with pytest.raises(RuntimeError, match='unexpected post-publish failure'):
        lib.sync(semantic=False)
    gen3 = lib._active()['generation']
    assert gen3 != published_gen
    assert exact_index.active_shards_intact(lib)
    assert len(lib.search('beacon', engine='exact')['direct']) == 3
    assert list(ops_dir.glob('*.json')), 'Leftover build journals should remain until maintenance runs'

    monkeypatch.setattr(exact_index, 'finish_operation', orig_finish)
    compacted = storage(lib, compact=True)['exact']
    assert compacted['applied'] is True
    assert gen3 in compacted['retained_generations']
    assert exact_index.active_shards_intact(lib)
    assert list(ops_dir.glob('*.json')) == []


def test_rollback_refuses_shard_with_unreadable_passages_table(tmp_path):
    root = tmp_path / 'books'
    one = docx(root / 'One' / 'One.docx', [('Heading1', 'Ch1'), 'First harbor watch.'])
    lib = seed(root, [{'title': 'Book One', 'paths': [one]}])
    gen1 = lib._active()['generation']
    m1 = exact_index.load_active_manifest(lib)
    shard1_path = lib.state / 'generations' / next(iter(m1['works'].values()))['shard_file']

    # Modify Book One so Gen 2 builds a new shard while Gen 1 retains shard1.
    docx(root / 'One' / 'One.docx', [('Heading1', 'Ch1'), 'Updated second harbor watch.'])
    lib.sync(semantic=False)
    gen2 = lib._active()['generation']
    assert lib._active()['previous_generation'] == gen1

    # Damage Gen 1's shard by dropping its passages table while keeping metadata intact.
    with open_sqlite(shard1_path) as sdb:
        sdb.execute('DROP TABLE passages')
        sdb.commit()

    with pytest.raises(sqlite3.Error):
        exact_index.rollback_exact_generation(lib, target_generation=gen1)
    assert lib._active()['generation'] == gen2
    with pytest.raises(sqlite3.Error):
        exact_index.rollback_exact_generation(lib)
    assert lib._active()['generation'] == gen2
    assert 'Updated second harbor watch' in lib.search('Updated second', engine='exact')['direct'][0]['text']


def test_temporary_sqlite_connections_closed_on_setup_failure(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    one = docx(root / 'One' / 'One.docx', [('Heading1', 'Ch1'), 'Alpha ledger.'])
    lib = seed(root, [{'title': 'Book One', 'paths': [one]}])

    opened: list[object] = []
    closed_flags: list[bool] = []
    orig_open_sqlite = exact_index.open_sqlite

    class _TrackedConn:
        def __init__(self, inner):
            self._inner = inner
            self.closed = False

        def close(self):
            self.closed = True
            closed_flags.append(True)
            self._inner.close()

        def __getattr__(self, name):
            return getattr(self._inner, name)

    def spy_open_sqlite(target, *args, **kwargs):
        wrapped = _TrackedConn(orig_open_sqlite(target, *args, **kwargs))
        opened.append(wrapped)
        return wrapped

    with lib._db() as db:
        monkeypatch.setattr(exact_index, 'open_sqlite', spy_open_sqlite)
        monkeypatch.setattr(
            db,
            '_populate_metadata',
            lambda _conn: (_ for _ in ()).throw(RuntimeError('simulated metadata setup failure')),
        )
        with pytest.raises(RuntimeError, match='simulated metadata setup failure'):
            db._get_empty_db()
        assert db._empty_db is None
        with pytest.raises(RuntimeError, match='simulated metadata setup failure'):
            db._get_metadata_db()
        assert db._metadata_db is None
    assert len(opened) == 2
    assert len(closed_flags) == 2
    assert all(c.closed for c in opened)


def test_exact_fts_search_hydrates_only_top_limit_rows_with_exact_bm25(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    one = docx(
        root / 'One' / 'One.docx',
        [
            ('Heading1', 'Ch1a'), 'Harbor beacon lantern signal one.',
            ('Heading1', 'Ch1b'), 'Harbor signal two with calm tide.',
            ('Heading1', 'Ch1c'), 'Harbor beacon beacon beacon strong signal.',
            ('Heading1', 'Ch1d'), 'Harbor channel four notes.',
        ],
    )
    two = docx(
        root / 'Two' / 'Two.docx',
        [
            ('Heading1', 'Ch2a'), 'Harbor beacon five watchtower.',
            ('Heading1', 'Ch2b'), 'Harbor six shore log.',
            ('Heading1', 'Ch2c'), 'Beacon seven coastal harbor entry.',
            ('Heading1', 'Ch2d'), 'Harbor eight quiet reef.',
        ],
    )
    three = docx(
        root / 'Three' / 'Three.docx',
        [
            ('Heading1', 'Ch3a'), 'Harbor beacon nine headland.',
            ('Heading1', 'Ch3b'), 'Harbor ten shoal mark.',
            ('Heading1', 'Ch3c'), 'Beacon eleven harbor beacon alert.',
            ('Heading1', 'Ch3d'), 'Harbor twelve anchorage.',
        ],
    )
    lib = seed(root, [
        {'title': 'Book One', 'paths': [one]},
        {'title': 'Book Two', 'paths': [two]},
        {'title': 'Book Three', 'paths': [three]},
    ])

    with lib._db() as db:
        full_top = db.search_passages_fts(['"harbor"', '"beacon"'], limit=20)
        assert len(full_top) == 12

        hydrated_count = 0
        saw_select_p_star_during_fts = False
        orig_shard_for_work = db.shard_for_work

        class _SpyShard:
            def __init__(self, inner):
                self._inner = inner

            def execute(self, sql, params=()):
                nonlocal hydrated_count, saw_select_p_star_during_fts
                cur = self._inner.execute(sql, params)
                if 'FROM passage_fts' in sql and 'p.*' in sql:
                    saw_select_p_star_during_fts = True
                if 'FROM passages WHERE rowid IN' in sql:
                    rows = cur.fetchall()
                    hydrated_count += len(rows)
                    return iter(rows)
                return cur

            def __getattr__(self, name):
                return getattr(self._inner, name)

        monkeypatch.setattr(db, 'shard_for_work', lambda wid: _SpyShard(orig_shard_for_work(wid)))
        limited = db.search_passages_fts(['"harbor"', '"beacon"'], limit=3)

    assert saw_select_p_star_during_fts is False
    assert hydrated_count == 3
    assert [r['id'] for r in limited] == [r['id'] for r in full_top[:3]]


def test_corpus_wide_subquery_with_outer_work_filter_uses_corpus_fallback(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    a = docx(root / 'A' / 'A.docx', [('Heading1', 'ChA'), 'Alpha prose.'])
    b = docx(root / 'B' / 'B.docx', [('Heading1', 'ChB'), 'Beta prose.'])
    c = docx(root / 'C' / 'C.docx', [('Heading1', 'ChC'), 'Gamma prose.'])
    lib = seed(root, [
        {'title': 'Book A', 'author': 'Shared Author', 'paths': [a]},
        {'title': 'Book B', 'author': 'Shared Author', 'paths': [b]},
        {'title': 'Book C', 'author': 'Unique Author', 'paths': [c]},
    ])
    by_title = {book['title']: book['id'] for book in lib.books()}
    wa, wb, wc = by_title['Book A'], by_title['Book B'], by_title['Book C']

    with lib._db() as db:
        # Outer work filter + cross-shard subquery must NOT route to wa's shard alone.
        rows = db.execute(
            'SELECT id FROM works WHERE id=? AND author IN (SELECT author FROM works WHERE id=?)',
            (wa, wb),
        ).fetchall()
        assert [r['id'] for r in rows] == [wa]

        no_rows = db.execute(
            'SELECT id FROM works WHERE id=? AND author IN (SELECT author FROM works WHERE id=?)',
            (wa, wc),
        ).fetchall()
        assert no_rows == []

        # Correlated cross-shard EXISTS on non-entity column (author) must also use corpus fallback.
        corr_rows = db.execute(
            'SELECT id FROM works w WHERE id=? AND EXISTS (SELECT 1 FROM works w2 WHERE w2.author=w.author AND w2.id!=w.id)',
            (wa,),
        ).fetchall()
        assert [r['id'] for r in corr_rows] == [wa]
        corr_none = db.execute(
            'SELECT id FROM works w WHERE id=? AND EXISTS (SELECT 1 FROM works w2 WHERE w2.author=w.author AND w2.id!=w.id)',
            (wc,),
        ).fetchall()
        assert corr_none == []

        # Proven shard-local correlated subqueries (like Library.book section listing) stay O(1) single-shard.
        touched: list[str] = []
        orig_shard_for_work = db.shard_for_work

        def spy_shard_for_work(work_id: str):
            touched.append(work_id)
            return orig_shard_for_work(work_id)

        monkeypatch.setattr(db, 'shard_for_work', spy_shard_for_work)
        sec_rows = db.execute(
            'SELECT s.id, s.title, '
            '(SELECT id FROM passages WHERE section_id=s.id AND boilerplate=0 ORDER BY ordinal LIMIT 1) passage_id, '
            '(SELECT count(*) FROM passages WHERE section_id=s.id AND boilerplate=0) count '
            'FROM sections s WHERE work_id=? ORDER BY ordinal LIMIT ? OFFSET ?',
            (wa, 10, 0),
        ).fetchall()
        assert len(sec_rows) >= 1
        assert any(r['title'] == 'ChA' for r in sec_rows)
        assert touched == [wa]


def test_form_options_batches_edited_targets_per_open_shard_without_rescanning(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    books_spec = []
    paths = []
    for idx in range(18):
        p = docx(
            root / f'Vol{idx:02d}' / f'Vol{idx:02d}.docx',
            [('Heading1', f'Chapter {idx:02d}'), f'Synthetic maritime log entry number {idx:02d}.'],
        )
        paths.append(p)
        books_spec.append({'title': f'Volume {idx:02d}', 'author': f'Author {idx:02d}', 'paths': [p]})
    lib = seed(root, books_spec)

    # Save passage and section attributions across multiple works, including one we will remove.
    by_title = {b['title']: b['id'] for b in lib.books()}
    with lib._db() as db:
        p0 = db.execute('SELECT id FROM passages WHERE work_id=? LIMIT 1', (by_title['Volume 00'],)).fetchone()['id']
        s5 = db.execute(
            "SELECT id FROM sections WHERE work_id=? AND title='Chapter 05' LIMIT 1",
            (by_title['Volume 05'],),
        ).fetchone()['id']
        p17 = db.execute('SELECT id FROM passages WHERE work_id=? LIMIT 1', (by_title['Volume 17'],)).fetchone()['id']
        p_removed = db.execute('SELECT id FROM passages WHERE work_id=? LIMIT 1', (by_title['Volume 16'],)).fetchone()['id']

    lib.annotate(p0, {'field': 'attribution', 'value': 'Active Passage Contributor Zero', 'status': 'confirmed', 'evidence': 'Byline.'})
    lib.annotate(s5, {'field': 'attribution', 'value': 'Active Section Contributor Five', 'status': 'confirmed', 'evidence': 'Heading.'})
    lib.annotate(p17, {'field': 'attribution', 'value': 'Active Passage Contributor Seventeen', 'status': 'confirmed', 'evidence': 'Colophon.'})
    lib.annotate(p_removed, {'field': 'attribution', 'value': 'Removed Book Contributor Sixteen', 'status': 'confirmed', 'evidence': 'Old copy.'})
    paths[16].unlink()
    lib.sync(semantic=False)

    shard_opens: dict[str, int] = {}
    orig_shard_for_work = exact_index.ShardedConnection.shard_for_work

    def spy_shard_for_work(self, work_id: str):
        shard_opens[work_id] = shard_opens.get(work_id, 0) + 1
        return orig_shard_for_work(self, work_id)

    monkeypatch.setattr(exact_index.ShardedConnection, 'shard_for_work', spy_shard_for_work)
    monkeypatch.setattr(
        exact_index.ShardedConnection,
        'find_owner',
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError('form_options should batch lookups per open shard')),
    )

    opts = form_options.suggestions(lib, 'authors', limit=100)
    author_values = {item['value'] for item in opts['options']}
    assert 'Active Passage Contributor Zero' in author_values
    assert 'Active Section Contributor Five' in author_values
    assert 'Active Passage Contributor Seventeen' in author_values
    assert 'Removed Book Contributor Sixteen' not in author_values
    assert all(count == 1 for count in shard_opens.values())
    assert len(shard_opens) == 17


def test_historical_read_pins_generation_and_rechecks_checksum_before_rendering(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    book_file = docx(
        root / 'One' / 'One.docx',
        [('Heading1', 'Chapter One'), 'Original verified historical sentence for checksum test.'],
    )
    lib = seed(root, [{'title': 'Book One', 'paths': [book_file]}])
    with lib._db() as db:
        row = db.execute('SELECT id, work_id FROM passages LIMIT 1').fetchone()
        pid, wid = row['id'], row['work_id']
    passage_history.snapshot(lib, work_ids={wid})

    # Part 1: even if a newer generation swaps active shards mid-historical_read, the pinned
    # connection holds the validated shard from verification through rendering.
    orig_resolve = passage_history.resolve

    def swap_active_generation_after_resolve(*args, **kwargs):
        rec = orig_resolve(*args, **kwargs)
        assert rec is not None
        # Mutate a fresh copy of the shard and publish it as a newer generation while historical_read is open.
        m = exact_index.load_active_manifest(lib)
        old_shard = lib.state / 'generations' / m['works'][wid]['shard_file']
        alt_shard_id = 'shard_' + 'f' * 20
        alt_shard = lib.state / 'generations' / 'shards' / f'{alt_shard_id}.sqlite3'
        alt_shard.write_bytes(old_shard.read_bytes())
        with open_sqlite(alt_shard) as sdb:
            sdb.execute("UPDATE blocks SET text='Tampered text that fails checksum' WHERE work_id=?", (wid,))
            sdb.commit()
        alt_gen = 'gen_' + 'f' * 20
        (lib.state / 'generations' / alt_gen).mkdir()
        alt_manifest = {
            **m,
            'generation': alt_gen,
            'previous_generation': m['generation'],
            'works': {
                wid: {
                    **m['works'][wid],
                    'shard_id': alt_shard_id,
                    'shard_file': f'shards/{alt_shard_id}.sqlite3',
                    'shard_bytes': alt_shard.stat().st_size,
                    'shard_mtime_ns': alt_shard.stat().st_mtime_ns,
                }
            },
        }
        atomic_json(lib.state / 'generations' / alt_gen / 'generation.json', alt_manifest)
        atomic_json(lib.state / 'current.json', {**lib._active(), 'generation': alt_gen, 'manifest': f'{alt_gen}/generation.json'})
        return rec

    monkeypatch.setattr(passage_history, 'resolve', swap_active_generation_after_resolve)
    result = passage_history.historical_read(lib, pid)
    assert 'Original verified historical sentence' in result['passage']['text']
    assert all('Tampered text' not in b['text'] for b in result['blocks'])

    # Part 2: direct unpinned HistoricalLibrary against the tampered active generation must refuse to render.
    monkeypatch.setattr(passage_history, 'resolve', orig_resolve)
    saved = passage_history._load_extent_record(lib, pid)
    assert saved is not None
    with pytest.raises(ValueError, match='Saved passage is unavailable'):
        passage_history.HistoricalLibrary(lib, saved)._db()


def test_normal_sync_repairs_missing_active_shard_without_rewriting_healthy_shards(tmp_path):
    root = tmp_path / 'books'
    one = docx(root / 'One' / 'One.docx', [('Heading1', 'Ch1'), 'First intact book prose.'])
    two = docx(root / 'Two' / 'Two.docx', [('Heading1', 'Ch2'), 'Second intact book prose.'])
    lib = seed(root, [
        {'title': 'Book One', 'paths': [one]},
        {'title': 'Book Two', 'paths': [two]},
    ])
    by_title = {b['title']: b['id'] for b in lib.books()}
    w1, w2 = by_title['Book One'], by_title['Book Two']
    with lib._db() as db:
        p1 = db.execute('SELECT id FROM passages WHERE work_id=? LIMIT 1', (w1,)).fetchone()['id']
    lib.annotate(p1, {'field': 'attribution', 'value': 'Verified Author One', 'status': 'confirmed', 'evidence': 'Title page.'})
    lib.sync(semantic=False)
    assert disk_guard.exact_build_needed(lib) is False

    before = _shard_snapshot(lib)
    m = exact_index.load_active_manifest(lib)
    missing_shard = lib.state / 'generations' / m['works'][w1]['shard_file']
    missing_shard.unlink()
    assert not missing_shard.exists()

    # Disk guard and normal sync both detect the missing shard and repair ONLY Book One.
    assert disk_guard.exact_build_needed(lib) is True
    repaired = lib.sync(semantic=False)
    assert repaired['changed'] is True
    assert repaired['rebuilt_works'] == 1
    assert repaired['reused_works'] == 1
    after = _shard_snapshot(lib)
    assert after[w2] == before[w2], 'Healthy Book Two shard must not be rewritten'
    assert after[w1] != before[w1]

    hit = lib.search('First intact book', engine='exact')['direct'][0]
    assert hit['attribution'] == 'Verified Author One'
    assert disk_guard.exact_build_needed(lib) is False
    assert lib.sync(semantic=False)['changed'] is False


def test_restored_book_passage_edit_included_in_signature_and_revocation_rebuilds(tmp_path):
    root = tmp_path / 'books'
    one = docx(root / 'One' / 'One.docx', [('Heading1', 'Ch1'), 'Restorable harbor signal sentence.'])
    two = docx(root / 'Two' / 'Two.docx', [('Heading1', 'Ch2'), 'Unchanged companion volume sentence.'])
    saved_one_bytes = one.read_bytes()
    lib = seed(root, [
        {'title': 'Book One', 'author': 'Original Volume Author', 'paths': [one]},
        {'title': 'Book Two', 'author': 'Companion Author', 'paths': [two]},
    ])
    by_title = {b['title']: b['id'] for b in lib.books()}
    w1, w2 = by_title['Book One'], by_title['Book Two']
    with lib._db() as db:
        p1 = db.execute('SELECT id FROM passages WHERE work_id=? LIMIT 1', (w1,)).fetchone()['id']

    edit_rec = lib.annotate(
        p1,
        {'field': 'attribution', 'value': 'Custom Passage Credit', 'status': 'confirmed', 'evidence': 'Margin note.'},
    )
    lib.sync(semantic=False)
    assert lib.read(p1)['passage']['attribution'] == 'Custom Passage Credit'

    # Remove Book One -> tombstone generation has 0 passages for Book One.
    one.unlink()
    tomb = lib.sync(semantic=False)
    assert tomb['changed'] is True and tomb['rebuilt_works'] == 1 and tomb['reused_works'] == 1

    # Restore exact same bytes -> passage ID returns and saved passage attribution is reapplied.
    one.write_bytes(saved_one_bytes)
    restored = lib.sync(semantic=False)
    assert restored['changed'] is True and restored['rebuilt_works'] == 1 and restored['reused_works'] == 1
    assert lib.read(p1)['passage']['attribution'] == 'Custom Passage Credit'
    snap_after_restore = _shard_snapshot(lib)

    # Touching Book Two keeps restored Book One's shard reused (proving signature matches resolve_edit_owners).
    lib.annotate(w2, {'field': 'notes', 'value': 'Companion note.', 'status': 'confirmed', 'evidence': 'Catalog.'})
    other_sync = lib.sync(semantic=False)
    assert other_sync['rebuilt_works'] == 1 and other_sync['reused_works'] == 1
    assert _shard_snapshot(lib)[w1] == snap_after_restore[w1]

    # Retract the restored passage attribution -> Book One MUST rebuild (not reuse!) and clear the revoked credit.
    snap_before_revoke = _shard_snapshot(lib)
    append_jsonl(
        lib.state / 'curation.jsonl',
        {'id': uid('edit'), 'operation': 'retract', 'retracts': [edit_rec['id']], 'origin': 'user', 'created_at': now()},
    )
    revoked_sync = lib.sync(semantic=False)
    assert revoked_sync['changed'] is True
    assert revoked_sync['rebuilt_works'] == 1
    assert revoked_sync['reused_works'] == 1
    assert _shard_snapshot(lib)[w2] == snap_before_revoke[w2]
    assert _shard_snapshot(lib)[w1] != snap_before_revoke[w1]
    assert lib.read(p1)['passage']['attribution'] == 'Original Volume Author'


def test_rollback_refuses_shard_with_missing_fts_table(tmp_path):
    root = tmp_path / 'books'
    one = docx(root / 'One' / 'One.docx', [('Heading1', 'Ch1'), 'First harbor watch.'])
    lib = seed(root, [{'title': 'Book One', 'paths': [one]}])
    gen1 = lib._active()['generation']
    m1 = exact_index.load_active_manifest(lib)
    shard1_path = lib.state / 'generations' / next(iter(m1['works'].values()))['shard_file']

    docx(root / 'One' / 'One.docx', [('Heading1', 'Ch1'), 'Updated second harbor watch.'])
    lib.sync(semantic=False)
    gen2 = lib._active()['generation']
    assert lib._active()['previous_generation'] == gen1

    # Drop only passage_fts while keeping metadata and passages intact.
    with open_sqlite(shard1_path) as sdb:
        sdb.execute('DROP TABLE passage_fts')
        sdb.commit()

    with pytest.raises(sqlite3.Error):
        exact_index.rollback_exact_generation(lib, target_generation=gen1)
    assert lib._active()['generation'] == gen2
    with pytest.raises(sqlite3.Error):
        exact_index.rollback_exact_generation(lib)
    assert lib._active()['generation'] == gen2


def test_cross_work_joins_use_corpus_fallback_while_work_key_joins_stay_per_shard(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    a = docx(root / 'A' / 'A.docx', [('Heading1', 'ChA'), 'Alpha harbor note.'])
    b = docx(root / 'B' / 'B.docx', [('Heading1', 'ChB'), 'Beta harbor note.'])
    lib = seed(root, [
        {'title': 'Book A', 'author': 'Author A', 'paths': [a]},
        {'title': 'Book B', 'author': 'Author B', 'paths': [b]},
    ])
    by_title = {book['title']: book['id'] for book in lib.books()}
    wa, wb = by_title['Book A'], by_title['Book B']
    expected_pairs = {(wa, wa), (wa, wb), (wb, wa), (wb, wb)}

    with lib._db() as db:
        cross_pairs = {
            (r[0], r[1])
            for r in db.execute('SELECT a.id, b.id FROM works a CROSS JOIN works b').fetchall()
        }
        assert cross_pairs == expected_pairs

        cross_count = db.execute('SELECT COUNT(*) FROM works a CROSS JOIN works b').fetchone()[0]
        assert cross_count == 4

        comma_pairs = {
            (r[0], r[1])
            for r in db.execute('SELECT a.id, b.id FROM works a, works b').fetchall()
        }
        assert comma_pairs == expected_pairs

        filtered_cross = {
            (r[0], r[1])
            for r in db.execute(
                'SELECT a.id, b.id FROM works a CROSS JOIN works b WHERE a.id=?',
                (wa,),
            ).fetchall()
        }
        assert filtered_cross == {(wa, wa), (wa, wb)}

        # Verified work-key join still uses the single-shard fast path.
        touched: list[str] = []
        orig_shard = db.shard_for_work

        def spy_shard(wid: str):
            touched.append(wid)
            return orig_shard(wid)

        monkeypatch.setattr(db, 'shard_for_work', spy_shard)
        joined = db.execute(
            'SELECT s.id, w.title FROM sections s JOIN works w ON w.id = s.work_id WHERE w.id=?',
            (wa,),
        ).fetchall()
        assert joined and all(r['title'] == 'Book A' for r in joined)
        assert touched == [wa]


def test_first_sharded_publish_race_acquires_reader_lock_and_rereads_pointer(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    one = docx(root / 'One' / 'One.docx', [('Heading1', 'Ch1'), 'First beacon prose.'])
    lib = seed(root, [{'title': 'Book One', 'paths': [one]}])
    wid = lib.books()[0]['id']
    gen1_pointer = dict(lib._active())

    # Publish a second generation so gen1 and gen2 are distinct sharded pointers.
    docx(root / 'One' / 'One.docx', [('Heading1', 'Ch1'), 'Second beacon prose.'])
    lib.sync(semantic=False)
    gen2_pointer = dict(lib._active())
    assert gen2_pointer['generation'] != gen1_pointer['generation']

    lock_path = lib.state / 'generations' / 'readers.lock'

    def _try_exclusive_lock() -> bool:
        with lock_path.open('rb+') as probe:
            try:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            fcntl.flock(probe, fcntl.LOCK_UN)
            return True

    # Simulate first sharded publish racing between initial lock probe (None) and _active():
    # first _acquire_reader_lock returns None, first _active() returns stale gen1_pointer,
    # then retry acquires LOCK_SH and second _active() returns current gen2_pointer.
    orig_acquire = exact_index._acquire_reader_lock
    for opener in (
        lambda: exact_index.open_exact_db(lib),
        lambda: exact_index.open_work_shard_connection(lib, wid),
    ):
        acquire_calls = [0]
        active_calls = [0]

        def scripted_acquire(gen_root):
            acquire_calls[0] += 1
            if acquire_calls[0] == 1:
                return None
            return orig_acquire(gen_root)

        def scripted_active():
            active_calls[0] += 1
            if active_calls[0] == 1:
                return gen1_pointer
            assert _try_exclusive_lock() is False, 'Re-read of current.json must happen under LOCK_SH'
            return gen2_pointer

        monkeypatch.setattr(exact_index, '_acquire_reader_lock', scripted_acquire)
        monkeypatch.setattr(lib, '_active', scripted_active)
        with opener() as conn:
            assert acquire_calls[0] == 2
            assert active_calls[0] == 2
            assert _try_exclusive_lock() is False
            text = conn.execute('SELECT text FROM passages WHERE work_id=?', (wid,)).fetchone()['text']
            assert 'Second beacon prose' in text
        assert _try_exclusive_lock() is True


def test_form_options_skips_missing_shard_keeps_later_shards_and_skips_caching_partial(tmp_path):
    root = tmp_path / 'books'
    a = docx(root / 'A' / 'A.docx', [('Heading1', 'ChA'), 'Alpha prose.'])
    b = docx(root / 'B' / 'B.docx', [('Heading1', 'ChB'), 'Beta prose.'])
    c = docx(root / 'C' / 'C.docx', [('Heading1', 'ChC'), 'Gamma prose.'])
    d = docx(root / 'D' / 'D.docx', [('Heading1', 'ChD'), 'Delta prose.'])
    lib = seed(root, [
        {'title': 'Book A', 'author': 'Author Alpha', 'paths': [a]},
        {'title': 'Book B', 'author': 'Author Beta', 'paths': [b]},
        {'title': 'Book C', 'author': 'Author Gamma', 'paths': [c]},
        {'title': 'Book D', 'author': 'Author Delta', 'paths': [d]},
    ])
    d.unlink()
    lib.sync(semantic=False)

    by_title = {book['title']: book['id'] for book in lib.books()}
    m = exact_index.load_active_manifest(lib)
    b_shard = lib.state / 'generations' / m['works'][by_title['Book B']]['shard_file']
    b_shard_bytes = b_shard.read_bytes()
    b_shard.unlink()

    cache_key = str(lib.state.resolve())
    form_options._CACHE.pop(cache_key, None)
    partial_authors = {item['value'] for item in form_options.suggestions(lib, 'authors', limit=100)['options']}
    assert 'Author Alpha' in partial_authors
    assert 'Author Gamma' in partial_authors
    assert 'Author Beta' not in partial_authors
    assert 'Author Delta' not in partial_authors
    assert cache_key not in form_options._CACHE, 'Partial form_options build must not be cached'

    # Restoring B's shard under the same manifest signature now yields complete suggestions and caches them.
    b_shard.write_bytes(b_shard_bytes)
    full_authors = {item['value'] for item in form_options.suggestions(lib, 'authors', limit=100)['options']}
    assert {'Author Alpha', 'Author Beta', 'Author Gamma'} <= full_authors
    assert 'Author Delta' not in full_authors
    assert cache_key in form_options._CACHE


def test_semantic_snapshot_streams_shard_passages_without_fetchall(tmp_path, monkeypatch):
    from book_library import semantic_library

    root = tmp_path / 'books'
    one = docx(root / 'One' / 'One.docx', [('Heading1', 'Ch1'), 'First streamed passage.', ('Heading1', 'Ch2'), 'Second streamed passage.'])
    lib = seed(root, [{'title': 'Book One', 'paths': [one]}])
    fake_openai(monkeypatch, lib.state)
    approve(lib, 'openai')

    orig_shard_for_work = exact_index.ShardedConnection.shard_for_work
    intercepted = [0]
    iterated = [0]

    class _NoFetchallCursor:
        def __init__(self, inner):
            self._inner = inner

        def __iter__(self):
            iterated[0] += 1
            return iter(self._inner)

        def fetchall(self):
            raise AssertionError('Streaming snapshot must not call fetchall() on shard passages cursor')

        def __getattr__(self, name):
            return getattr(self._inner, name)

    class _StreamingSpyShard:
        def __init__(self, inner):
            self._inner = inner

        def execute(self, sql, params=()):
            cur = self._inner.execute(sql, params)
            norm_sql = ' '.join(sql.split()).lower()
            if 'from passages p join works w' in norm_sql:
                intercepted[0] += 1
                return _NoFetchallCursor(cur)
            return cur

        def __getattr__(self, name):
            return getattr(self._inner, name)

    monkeypatch.setattr(
        exact_index.ShardedConnection,
        'shard_for_work',
        lambda self, wid: _StreamingSpyShard(orig_shard_for_work(self, wid)),
    )
    built = semantic_library.build_index(lib)
    assert built['windows'] == 2
    assert intercepted[0] >= 1
    assert iterated[0] >= 1


def test_sync_rebuilds_truncated_and_corrupt_active_shard_preserving_durable_history(tmp_path):
    root = tmp_path / 'books'
    one = docx(root / 'One' / 'One.docx', [('Heading1', 'Ch1'), 'Book One intact source text.'])
    two = docx(root / 'Two' / 'Two.docx', [('Heading1', 'Ch2'), 'Book Two initial source text.'])
    lib = seed(root, [
        {'title': 'Book One', 'paths': [one]},
        {'title': 'Book Two', 'paths': [two]},
    ])
    by_title = {b['title']: b['id'] for b in lib.books()}
    w1, w2 = by_title['Book One'], by_title['Book Two']
    with lib._db() as db:
        p1 = db.execute('SELECT id FROM passages WHERE work_id=? LIMIT 1', (w1,)).fetchone()['id']
        p2 = db.execute('SELECT id FROM passages WHERE work_id=? LIMIT 1', (w2,)).fetchone()['id']

    # Seed existing durable history record for p1.
    passage_history.snapshot(lib, work_ids={w1})
    history_path = lib.state / 'passage-history.sqlite3'
    with open_sqlite(history_path) as hdb:
        assert hdb.execute('SELECT id FROM extents WHERE id=?', (p1,)).fetchone() is not None

    # Truncate Book One's active shard to 0 bytes AND modify Book Two so both are rebuilt.
    m = exact_index.load_active_manifest(lib)
    shard1 = lib.state / 'generations' / m['works'][w1]['shard_file']
    shard1.write_bytes(b'')
    docx(root / 'Two' / 'Two.docx', [('Heading1', 'Ch2'), 'Book Two revised source text.'])

    res = lib.sync(semantic=False)
    assert res['changed'] is True and res['rebuilt_works'] == 2
    assert 'Book One intact source text' in lib.search('Book One intact', engine='exact')['direct'][0]['text']
    # Existing durable history for p1 stays intact AND readable Book Two's extent p2 was snapshotted.
    with open_sqlite(history_path) as hdb:
        extents = {row[0] for row in hdb.execute('SELECT id FROM extents')}
    assert {p1, p2} <= extents

    # Overwrite Book One's active shard with corrupt non-SQLite bytes and run sync(rebuild=True).
    m2 = exact_index.load_active_manifest(lib)
    shard1_b = lib.state / 'generations' / m2['works'][w1]['shard_file']
    shard1_b.write_bytes(b'corrupted-derived-shard-bytes' * 20)
    rebuilt = lib.sync(rebuild=True, semantic=False)
    assert rebuilt['changed'] is True and rebuilt['rebuilt_works'] == 2
    assert 'Book One intact source text' in lib.search('Book One intact', engine='exact')['direct'][0]['text']
    with open_sqlite(history_path) as hdb:
        assert {p1, p2} <= {row[0] for row in hdb.execute('SELECT id FROM extents')}

    # Durable history write errors must NEVER be suppressed: keep history DB readable, add an
    # uncaptured extent, reject INSERT via a SQLite BEFORE INSERT trigger, then drop & persist.
    _add_synthetic_book(root, 'Book Three', 'Three', [('Heading1', 'Ch3'), 'Book Three fresh uncaptured extent.'])
    lib.sync(semantic=False)
    w3 = {b['title']: b['id'] for b in lib.books()}['Book Three']
    with lib._db() as db:
        p3 = db.execute('SELECT id FROM passages WHERE work_id=? LIMIT 1', (w3,)).fetchone()['id']
    with open_sqlite(history_path) as hdb:
        assert hdb.execute('SELECT id FROM extents WHERE id=?', (p3,)).fetchone() is None
        hdb.execute(
            "CREATE TRIGGER block_extents_insert BEFORE INSERT ON extents "
            "BEGIN SELECT RAISE(ABORT, 'simulated durable history write failure'); END"
        )
        hdb.commit()
    with pytest.raises(sqlite3.IntegrityError, match='simulated durable history write failure'):
        passage_history.snapshot(lib, work_ids={w3})
    with open_sqlite(history_path) as hdb:
        hdb.execute('DROP TRIGGER block_extents_insert')
        hdb.commit()
    passage_history.snapshot(lib, work_ids={w3})
    with open_sqlite(history_path) as hdb:
        assert hdb.execute('SELECT id FROM extents WHERE id=?', (p3,)).fetchone() is not None


def test_resolve_edit_owners_shard_read_error_forces_rebuild_and_applies_correction(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    one = docx(root / 'One' / 'One.docx', [('Heading1', 'Ch1'), 'First correction prose.'])
    two = docx(root / 'Two' / 'Two.docx', [('Heading1', 'Ch2'), 'Second unchanged prose.'])
    lib = seed(root, [
        {'title': 'Book One', 'author': 'Initial Author One', 'paths': [one]},
        {'title': 'Book Two', 'author': 'Initial Author Two', 'paths': [two]},
    ])
    by_title = {b['title']: b['id'] for b in lib.books()}
    w1, w2 = by_title['Book One'], by_title['Book Two']
    with lib._db() as db:
        p1 = db.execute('SELECT id FROM passages WHERE work_id=? LIMIT 1', (w1,)).fetchone()['id']

    lib.annotate(
        p1,
        {'field': 'attribution', 'value': 'Verified Passage Contributor One', 'status': 'confirmed', 'evidence': 'Byline.'},
    )
    snap_before = _shard_snapshot(lib)

    # Simulate a transient read failure on w1's shard ONLY during resolve_edit_owners
    # (while w1's shard file on disk still matches shard_bytes/shard_mtime_ns).
    orig_resolve = exact_index.resolve_edit_owners
    orig_shard_for_work = exact_index.ShardedConnection.shard_for_work

    def flaky_resolve(lib_arg, old_conn, edits, cat, section_registry=None, *, unreadable_works=None):
        def failing_w1(self, work_id: str):
            if work_id == w1:
                raise sqlite3.OperationalError('simulated transient shard read error')
            return orig_shard_for_work(self, work_id)

        monkeypatch.setattr(exact_index.ShardedConnection, 'shard_for_work', failing_w1)
        try:
            return orig_resolve(lib_arg, old_conn, edits, cat, section_registry, unreadable_works=unreadable_works)
        finally:
            monkeypatch.setattr(exact_index.ShardedConnection, 'shard_for_work', orig_shard_for_work)

    monkeypatch.setattr(exact_index, 'resolve_edit_owners', flaky_resolve)
    res = lib.sync(semantic=False)
    assert res['changed'] is True
    assert res['rebuilt_works'] == 1
    assert res['reused_works'] == 1
    assert _shard_snapshot(lib)[w2] == snap_before[w2]
    assert _shard_snapshot(lib)[w1] != snap_before[w1]
    assert lib.read(p1)['passage']['attribution'] == 'Verified Passage Contributor One'


def test_rollback_refuses_shard_with_missing_fts_docsize_table(tmp_path):
    root = tmp_path / 'books'
    one = docx(root / 'One' / 'One.docx', [('Heading1', 'Ch1'), 'First docsize watch.'])
    lib = seed(root, [{'title': 'Book One', 'paths': [one]}])
    gen1 = lib._active()['generation']
    m1 = exact_index.load_active_manifest(lib)
    shard1_path = lib.state / 'generations' / next(iter(m1['works'].values()))['shard_file']

    docx(root / 'One' / 'One.docx', [('Heading1', 'Ch1'), 'Second docsize watch.'])
    lib.sync(semantic=False)
    gen2 = lib._active()['generation']
    assert lib._active()['previous_generation'] == gen1

    # Remove passage_fts_docsize shadow table entry while keeping metadata & passages intact.
    with open_sqlite(shard1_path) as sdb:
        sdb.execute('PRAGMA writable_schema=ON')
        sdb.execute("DELETE FROM sqlite_master WHERE name='passage_fts_docsize'")
        sdb.commit()

    with pytest.raises(sqlite3.Error):
        exact_index.rollback_exact_generation(lib, target_generation=gen1)
    assert lib._active()['generation'] == gen2


def test_subquery_cross_join_and_between_join_use_corpus_fallback(tmp_path):
    root = tmp_path / 'books'
    a = docx(root / 'A' / 'A.docx', [('Heading1', 'ChA'), 'Alpha entry.'])
    b = docx(root / 'B' / 'B.docx', [('Heading1', 'ChB'), 'Beta entry.'])
    lib = seed(root, [
        {'title': 'Book A', 'author': 'Author A', 'paths': [a]},
        {'title': 'Book B', 'author': 'Author B', 'paths': [b]},
    ])
    by_title = {book['title']: book['id'] for book in lib.books()}
    wa, wb = by_title['Book A'], by_title['Book B']

    with lib._db() as db:
        # Subquery with one correlated table + a second cross-joined table must use corpus fallback.
        rows = db.execute(
            'SELECT w.id FROM works w WHERE w.id=? '
            'AND EXISTS (SELECT 1 FROM passages p CROSS JOIN works w2 WHERE p.work_id=w.id AND w2.id!=w.id)',
            (wa,),
        ).fetchall()
        assert [r['id'] for r in rows] == [wa]

        # Join predicate containing BETWEEN declines the per-shard fast path cleanly.
        assert exact_index._tables_proven_shard_local(
            'SELECT a.id, b.id FROM works a JOIN works b ON a.id BETWEEN b.id AND b.id',
            [('works', 'a'), ('works', 'b')],
        ) is False
        between_pairs = {
            (r[0], r[1])
            for r in db.execute(
                'SELECT a.id, b.id FROM works a JOIN works b ON a.title BETWEEN ? AND ? AND a.id!=b.id',
                ('A', 'Z'),
            ).fetchall()
        }
        assert between_pairs == {(wa, wb), (wb, wa)}


def test_form_options_cache_invalidates_on_disappeared_shard_and_generation_mismatch(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    a = docx(root / 'A' / 'A.docx', [('Heading1', 'ChA'), 'Alpha cache prose.'])
    b = docx(root / 'B' / 'B.docx', [('Heading1', 'ChB'), 'Beta cache prose.'])
    c = docx(root / 'C' / 'C.docx', [('Heading1', 'ChC'), 'Gamma cache prose.'])
    lib = seed(root, [
        {'title': 'Book A', 'author': 'Author Alpha', 'paths': [a]},
        {'title': 'Book B', 'author': 'Author Beta', 'paths': [b]},
        {'title': 'Book C', 'author': 'Author Gamma', 'paths': [c]},
    ])
    by_title = {book['title']: book['id'] for book in lib.books()}
    cache_key = str(lib.state.resolve())
    form_options._CACHE.pop(cache_key, None)

    # Warm complete cache.
    initial = {item['value'] for item in form_options.suggestions(lib, 'authors', limit=100)['options']}
    assert {'Author Alpha', 'Author Beta', 'Author Gamma'} <= initial
    assert cache_key in form_options._CACHE

    # Delete B's shard without touching generation.json -> _CACHE must treat it as a miss!
    m = exact_index.load_active_manifest(lib)
    b_shard = lib.state / 'generations' / m['works'][by_title['Book B']]['shard_file']
    b_bytes = b_shard.read_bytes()
    b_shard.unlink()

    after_unlink = {item['value'] for item in form_options.suggestions(lib, 'authors', limit=100)['options']}
    assert {'Author Alpha', 'Author Gamma'} <= after_unlink
    assert 'Author Beta' not in after_unlink

    # Restore B's shard and test generation mismatch between sampled signature and opened DB.
    b_shard.write_bytes(b_bytes)
    form_options._CACHE.pop(cache_key, None)
    orig_build = form_options._build_with_status

    def mismatched_gen_build(lib_arg):
        result, complete, _opened_gen, opened_path, stamps = orig_build(lib_arg)
        return result, complete, 'gen_' + '0' * 20, opened_path, stamps

    monkeypatch.setattr(form_options, '_build_with_status', mismatched_gen_build)
    opts = form_options.suggestions(lib, 'authors', limit=100)
    assert opts['options']
    assert cache_key not in form_options._CACHE


def test_passage_history_snapshot_inserts_per_shard_before_later_shard_read(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    one = docx(root / 'One' / 'One.docx', [('Heading1', 'Ch1'), 'First shard extent.'])
    two = docx(root / 'Two' / 'Two.docx', [('Heading1', 'Ch2'), 'Second shard extent.'])
    lib = seed(root, [
        {'title': 'Book One', 'paths': [one]},
        {'title': 'Book Two', 'paths': [two]},
    ])
    m = exact_index.load_active_manifest(lib)
    w1, w2 = m['work_order'][0], m['work_order'][1]
    history_path = lib.state / 'passage-history.sqlite3'
    events: list[str] = []
    orig_shard_for_work = exact_index.ShardedConnection.shard_for_work

    def spy_shard_for_work(self, wid: str):
        events.append(f'read:{wid}')
        if wid == w2:
            # Verify shard 1's extent was already inserted before shard 2 is read.
            with open_sqlite(history_path) as check:
                count = check.execute('SELECT count(*) FROM extents WHERE work_id=?', (w1,)).fetchone()[0]
            events.append(f'w1_committed_or_pending:{count}')
        return orig_shard_for_work(self, wid)

    # Also spy on history INSERT order vs shard reads.
    orig_open_sqlite = passage_history.open_sqlite

    class _SpyHistory:
        def __init__(self, inner):
            self._inner = inner

        def __enter__(self):
            self._inner.__enter__()
            return self

        def __exit__(self, *args):
            return self._inner.__exit__(*args)

        def execute(self, sql, params=()):
            if sql.startswith('INSERT INTO extents'):
                events.append(f'insert:{params[1]}')
            return self._inner.execute(sql, params)

    monkeypatch.setattr(exact_index.ShardedConnection, 'shard_for_work', spy_shard_for_work)
    monkeypatch.setattr(passage_history, 'open_sqlite', lambda target, *a, **kw: _SpyHistory(orig_open_sqlite(target, *a, **kw)))
    passage_history.snapshot(lib, work_ids={w1, w2})
    assert events.index(f'insert:{w1}') < events.index(f'read:{w2}')
    assert events.index(f'read:{w2}') < events.index(f'insert:{w2}')


def test_legacy_semantic_snapshot_raises_on_generation_mismatch(tmp_path, monkeypatch):
    from book_library import semantic_library

    root = tmp_path / 'books'
    one = docx(root / 'One' / 'One.docx', [('Heading1', 'Ch1'), 'Legacy snapshot generation check prose.'])
    lib = seed(root, [{'title': 'Book One', 'paths': [one]}])
    fake_openai(monkeypatch, lib.state)
    approve(lib, 'openai')

    # Materialize two legacy monolithic generation DBs (gen_a active, gen_b returned on open).
    gen_root = lib.state / 'generations'
    gen_a = 'gen_' + 'a' * 20
    gen_b = 'gen_' + 'b' * 20
    db_a = gen_root / f'{gen_a}.sqlite3'
    db_b = gen_root / f'{gen_b}.sqlite3'
    for gid, path in ((gen_a, db_a), (gen_b, db_b)):
        with open_sqlite(path) as db:
            db.executescript(SCHEMA)
            db.execute('INSERT INTO metadata VALUES(?,?)', ('generation', gid))
            db.commit()
    atomic_json(lib.state / 'current.json', {
        'generation': gen_a,
        'database': db_a.name,
        'built_at': now(),
        'curation_hash': '',
        'source_signature': '',
        'index_version': '7',
        'structure_version': STRUCTURE_SCHEMA,
    })

    from book_library import openai_windowing

    monkeypatch.setattr(lib, '_db', lambda: exact_index.connect(db_b))
    cfg = openai_windowing.config()
    cache = semantic_library._cache(semantic_library._root(lib), cfg)
    try:
        with pytest.raises(semantic_library.ExactGenerationChanged):
            semantic_library._snapshot(lib, cfg, cache, expected_generation=gen_a)
    finally:
        cache.close()


def test_form_options_shards_unchanged_treats_stat_oserror_as_cache_miss(tmp_path, monkeypatch):
    from book_library import form_options

    root = tmp_path / 'books'
    one = docx(root / 'One' / 'One.docx', [('Heading1', 'Ch1'), 'First cached author prose.'])
    two = docx(root / 'Two' / 'Two.docx', [('Heading1', 'Ch2'), 'Second cached author prose.'])
    lib = seed(root, [
        {'title': 'Book One', 'author': 'Author Alpha', 'paths': [one]},
        {'title': 'Book Two', 'author': 'Author Beta', 'paths': [two]},
    ])
    by_title = {b['title']: b['id'] for b in lib.books()}
    w1 = by_title['Book One']
    m = exact_index.load_active_manifest(lib)
    shard1_path = lib.state / 'generations' / m['works'][w1]['shard_file']

    form_options._CACHE.clear()
    warm = form_options.suggestions(lib, 'authors')['options']
    assert {item['value'] for item in warm} >= {'Author Alpha', 'Author Beta'}
    cache_key = str(Path(lib.state).resolve())
    cached_stamps = form_options._CACHE[cache_key][1]
    cached_authors = form_options._CACHE[cache_key][2]['authors']
    assert any(path == shard1_path for path, _ in cached_stamps)

    orig_stamp = form_options._stamp
    orig_shard_for_work = exact_index.ShardedConnection.shard_for_work

    def blocked_stamp(path):
        if Path(path) == shard1_path:
            raise PermissionError('simulated inaccessible shard parent directory')
        return orig_stamp(path)

    def blocked_shard(self, wid):
        if wid == w1:
            raise PermissionError('simulated inaccessible shard parent directory')
        return orig_shard_for_work(self, wid)

    monkeypatch.setattr(form_options, '_stamp', blocked_stamp)
    monkeypatch.setattr(exact_index.ShardedConnection, 'shard_for_work', blocked_shard)

    assert form_options._shards_unchanged(cached_stamps) is False
    recovered = form_options.suggestions(lib, 'authors')['options']
    recovered_values = {item['value'] for item in recovered}
    assert 'Author Beta' in recovered_values
    # Partial recovery must not overwrite the previously cached complete snapshot.
    assert form_options._CACHE[cache_key][2]['authors'] == cached_authors


def test_sync_aborts_before_publication_when_changed_work_history_capture_fails(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    one = docx(root / 'One' / 'One.docx', [('Heading1', 'Ch1'), 'Original saved passage text in book one.'])
    two = docx(root / 'Two' / 'Two.docx', [('Heading1', 'Ch2'), 'Companion text in book two.'])
    lib = seed(root, [
        {'title': 'Book One', 'paths': [one]},
        {'title': 'Book Two', 'paths': [two]},
    ])
    by_title = {b['title']: b['id'] for b in lib.books()}
    w1, w2 = by_title['Book One'], by_title['Book Two']
    gen1 = lib._active()['generation']
    m1 = exact_index.load_active_manifest(lib)
    shard1_path = lib.state / 'generations' / m1['works'][w1]['shard_file']
    shard1_bytes = shard1_path.read_bytes()
    with lib._db() as db:
        p1 = db.execute('SELECT id FROM passages WHERE work_id=? LIMIT 1', (w1,)).fetchone()['id']
    lib.record_usage({
        'passage_id': p1,
        'work_id': w1,
        'title': 'Book One',
        'purpose': 'Lesson notes',
        'kind': 'selected',
        'evidence': 'Saved before revision.',
    })

    # Modify Book One so p1 will be retired on the next sync.
    docx(root / 'One' / 'One.docx', [('Heading1', 'Ch1'), 'Completely revised passage text replacing original.'])

    # Subcase A: transient read error during snapshot aborts sync before publication.
    orig_shard_for_work = exact_index.ShardedConnection.shard_for_work

    def failing_w1(self, wid):
        if wid == w1:
            raise sqlite3.OperationalError('simulated transient capture failure')
        return orig_shard_for_work(self, wid)

    monkeypatch.setattr(exact_index.ShardedConnection, 'shard_for_work', failing_w1)
    with pytest.raises(sqlite3.OperationalError, match='simulated transient capture failure'):
        lib.sync(semantic=False)
    assert lib._active()['generation'] == gen1

    # Subcase B: truncated 0-byte shard on a changed work also aborts before publication.
    monkeypatch.setattr(exact_index.ShardedConnection, 'shard_for_work', orig_shard_for_work)
    shard1_path.write_bytes(b'')
    with pytest.raises(ValueError, match='Cannot capture passage history'):
        lib.sync(semantic=False)
    assert lib._active()['generation'] == gen1

    # Subcase C: once the shard is readable, sync captures p1 in passage-history and publishes cleanly.
    shard1_path.write_bytes(shard1_bytes)
    res = lib.sync(semantic=False)
    assert res['changed'] is True
    assert lib._active()['generation'] != gen1
    with open_sqlite(lib.state / 'passage-history.sqlite3') as hdb:
        assert hdb.execute('SELECT id FROM extents WHERE id=?', (p1,)).fetchone() is not None

    # Subcase D: direct snapshot() call without allow_unreadable_work_ids refuses truncated shards.
    m2 = exact_index.load_active_manifest(lib)
    shard2_path = lib.state / 'generations' / m2['works'][w2]['shard_file']
    shard2_path.write_bytes(b'')
    with pytest.raises(ValueError, match='Cannot capture passage history'):
        passage_history.snapshot(lib, work_ids={w2})






