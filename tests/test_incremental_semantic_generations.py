"""Comprehensive tests for incremental sharded semantic generations.

All fixtures use invented synthetic sources and deterministic fake embedding
providers. No real books or external APIs are ever touched.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from book_library import intake, public_config
from book_library import semantic as provider
from book_library import semantic_library as sem
from book_library.budget import Budget, BudgetExceeded
from book_library.semantic_retention import (
    begin_operation,
    prune_semantic_state,
    semantic_reader,
    validate_sharded_manifest,
)
from book_library.service import Library
from book_library.storage import atomic_json, open_sqlite, read_json
from book_library.storage_maintenance import storage
from test_service import annotate, docx, seed


def _dense_vector(text: str, dimensions: int) -> np.ndarray:
    """Deterministic unit-L2 dense vector seeded by token-level features so
    shared topic words yield genuinely high cosine similarity without ties."""
    vec = np.zeros(dimensions, dtype=np.float32)
    tokens = [tok.strip('.,;:!?()[]{}"\'').lower() for tok in text.split()]
    tokens = [tok for tok in tokens if len(tok) >= 3]
    if not tokens:
        tokens = ['fallback']
    for tok in tokens:
        digest = hashlib.sha256(tok.encode('utf-8')).digest()
        for k in range(4):
            idx = int.from_bytes(digest[k * 4:(k + 1) * 4], 'little') % dimensions
            sign = 1.0 if (digest[16 + k] & 1) else -1.0
            vec[idx] += sign
    norm = float(np.linalg.norm(vec))
    if norm <= 0.0:
        vec[0] = 1.0
        return vec
    return (vec / norm).astype(np.float32)


def _install_fake_openai(monkeypatch, state: Path, *, behavior: str = 'success'):
    """Install a deterministic fake OpenAI SDK client tracking every submitted text."""
    calls: list[dict] = []

    def factory(**options):
        assert options['max_retries'] == 0
        assert options['base_url'] == 'https://api.openai.com/v1'

        class Embeddings:
            def create(self, **request):
                texts = list(request['input'])
                calls.append({
                    'texts': texts,
                    'dimensions': request['dimensions'],
                    'ledger_requests': Budget(state).report()['requests'],
                })
                if behavior == 'timeout':
                    raise TimeoutError('Synthetic timeout secret-must-not-leak')
                if callable(behavior):
                    behavior(len(calls), texts)
                rows = []
                dims = int(request['dimensions'])
                for i, text in enumerate(texts):
                    vec = _dense_vector(text, dims).tolist()
                    rows.append(SimpleNamespace(index=i, embedding=vec))
                return SimpleNamespace(
                    data=rows,
                    usage=SimpleNamespace(total_tokens=max(1, sum(len(t.split()) for t in texts))),
                )

        return SimpleNamespace(embeddings=Embeddings(), close=lambda: None)

    monkeypatch.setitem(sys.modules, 'openai', SimpleNamespace(OpenAI=factory))
    monkeypatch.setattr(provider, 'api_key', lambda _state: 'fake-key-never-sent')
    return calls


def _enable_openai(lib: Library, *, initial_usd: str = '50', monthly_usd: str = '25') -> None:
    public_config.accept_budget(
        lib,
        initial_usd=initial_usd,
        monthly_usd=monthly_usd,
        timezone='UTC',
        approval_evidence='Synthetic test accepts budget.',
    )
    sem.configure_engine(
        lib,
        'openai',
        approval_evidence='Synthetic test explicitly authorizes OpenAI embeddings.',
    )


def _add_catalog_book(root: Path, title: str, slug: str, paragraphs: list[str | tuple[str, str]]) -> Path:
    path = docx(root / slug / f'{slug}.docx', paragraphs)
    manifest_path = root / '.catalog' / 'library.json'
    if manifest_path.exists():
        manifest = read_json(manifest_path)
        manifest.setdefault('books', []).append({
            'title': title,
            'author': 'Elena Vesper',
            'folder': str(path.parent),
            'files': [{'path': str(path), 'name': path.name, 'format': 'docx'}],
        })
        atomic_json(manifest_path, manifest)
    return path


def _semantic_shard_snapshot(lib: Library) -> dict[str, tuple[str, int, int, int, str, int, int, int, str]]:
    """Capture (shard_id, idx_ino, idx_size, idx_mtime, idx_sha, win_ino, win_size, win_mtime, win_sha)."""
    root = sem._root(lib)
    cur = sem._current(lib)
    snap = {}
    for wid, entry in cur['works'].items():
        ip = root / entry['index_file']
        wp = root / entry['windows_file']
        ist = ip.lstat()
        wst = wp.lstat()
        snap[wid] = (
            entry['shard_id'],
            ist.st_ino, ist.st_size, ist.st_mtime_ns, hashlib.sha256(ip.read_bytes()).hexdigest(),
            wst.st_ino, wst.st_size, wst.st_mtime_ns, hashlib.sha256(wp.read_bytes()).hexdigest(),
        )
    return snap


def _seed_five_books(root: Path) -> tuple[Library, dict[str, Path]]:
    specs = [
        ('Glasswork Primer', 'Glasswork', [
            ('Heading1', 'Kiln Annealing'),
            'Borosilicate goblets require gradual furnace cooling across amber thermal zones.',
            ('Heading1', 'Optical Lenses'),
            'Optical prism lenses depend on cobalt crucible purity and patient annealing schedules.',
        ]),
        ('Coastal Cartography', 'Cartography', [
            ('Heading1', 'Tidal Soundings'),
            'Brass sextant bearings chart granite shoals along the northern estuary.',
            ('Heading1', 'Bathymetry Tables'),
            'Leadline bathymetry tables document spring ebb currents across rocky channels.',
        ]),
        ('Botanical Dyeing', 'Botanical', [
            ('Heading1', 'Mordant Baths'),
            'Madder root infusions bind crimson pigment to mordanted linen fibers.',
            ('Heading1', 'Indigo Reduction'),
            'Woad vat fermentation produces deep indigo cloth through alkaline reduction.',
        ]),
        ('Horology Notes', 'Horology', [
            ('Heading1', 'Escapement Geometry'),
            'Anchor escapement pallets regulate pendulum amplitude inside mahogany longcase clocks.',
            ('Heading1', 'Marine Chronometers'),
            'Temperature compensated bimetallic balance wheels stabilize marine chronometer accuracy.',
        ]),
        ('Alpine Glaciology', 'Glaciology', [
            ('Heading1', 'Firn Stratigraphy'),
            'Firn recrystallization compacts seasonal alpine snowpack into dense glacial blue ice.',
            ('Heading1', 'Terminal Moraines'),
            'Terminal moraine ridges preserve granite erratics deposited during holocene retreat.',
        ]),
    ]
    paths = {}
    seed_list = []
    for title, slug, paras in specs:
        p = docx(root / slug / f'{slug}.docx', paras)
        paths[title] = p
        seed_list.append({'title': title, 'paths': [p]})
    lib = seed(root, seed_list)
    return lib, paths


def test_adding_one_book_embeds_only_new_windows_and_shares_unchanged_shards_openai(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    lib, _ = _seed_five_books(root)
    calls = _install_fake_openai(monkeypatch, lib.state)
    _enable_openai(lib)

    gen1 = sem.build_index(lib)
    assert gen1['format'] == sem.GENERATION_FORMAT
    assert gen1['budget_scope'] == 'initial'
    assert gen1['coverage_books'] == 5
    assert gen1['rebuilt_works'] == 5
    assert gen1['reused_works'] == 0
    assert gen1['embedded_windows'] == 10
    assert len(calls) == 1
    assert len(calls[0]['texts']) == 10

    snap1 = _semantic_shard_snapshot(lib)
    gen1_work_ids = set(gen1['works'])
    calls.clear()

    # Add 1 new synthetic book with 3 distinct sections (3 windows).
    _add_catalog_book(
        root,
        'Observatory Optics',
        'Observatory',
        [
            ('Heading1', 'Meridian Mirrors'),
            'Silvered parabolic mirrors resolve faint binary stars above high desert plateaus.',
            ('Heading1', 'Achromatic Refractors'),
            'Achromatic doublet refractors minimize violet fringe dispersion during transit timing.',
            ('Heading1', 'Equatorial Drives'),
            'Equatorial clock drives track sidereal drift smoothly across winter constellations.',
        ],
    )
    lib.sync(semantic=False)

    est = sem.estimate_update_disk(lib)
    assert est['incremental'] is True
    assert est['reusable_works'] == 5
    assert est['rebuild_works'] == 1
    assert est['removed_works'] == 0
    assert est['estimated_peak_disk_bytes'] > 0

    gen2 = sem.build_index(lib)
    # Fake OpenAI provider MUST have embedded ONLY the 3 new windows from the 1 new book.
    assert len(calls) == 1
    assert len(calls[0]['texts']) == 3
    assert all('Observatory Optics' in t for t in calls[0]['texts'])
    assert gen2['budget_scope'] == 'monthly'
    assert gen2['coverage_books'] == 6
    assert gen2['reused_works'] == 5
    assert gen2['rebuilt_works'] == 1
    assert gen2['removed_works'] == 0
    assert gen2['embedded_windows'] == 3
    assert gen2['cached_windows'] == 10
    assert gen2['previous_generation'] == gen1['generation']

    # Unchanged 5 works kept identical shard_id, inode, size, mtime_ns, and bytes.
    snap2 = _semantic_shard_snapshot(lib)
    for wid in gen1_work_ids:
        assert snap2[wid] == snap1[wid]

    new_wid = next(iter(set(gen2['works']) - gen1_work_ids))
    new_entry = gen2['works'][new_wid]
    sem_root = sem._root(lib)
    gen2_manifest_bytes = (sem_root / 'generations' / gen2['generation'] / 'generation.json').lstat().st_size
    expected_written = new_entry['index_bytes'] + new_entry['windows_bytes'] + gen2_manifest_bytes
    expected_shared = sum(
        gen1['works'][wid]['index_bytes'] + gen1['works'][wid]['windows_bytes']
        for wid in gen1_work_ids
    )
    assert gen2['written_bytes'] == expected_written
    assert gen2['shared_bytes'] == expected_shared
    assert gen2['peak_disk_bytes'] >= gen2['written_bytes']
    assert gen2['written_bytes'] < expected_shared * 0.45

    # Storage report deduplicates shared shards and accurately separates shared vs unique bytes.
    report = storage(lib)
    sem_report = report['semantic']
    assert sem_report['retained_generations'] == sorted([gen1['generation'], gen2['generation']])
    assert set(sem_report['shared_shard_ids']) == {gen1['works'][wid]['shard_id'] for wid in gen1_work_ids}
    assert sem_report['unique_shard_ids'] == [new_entry['shard_id']]
    assert sem_report['shared_bytes'] == expected_shared
    gen1_manifest_bytes = (sem_root / 'generations' / gen1['generation'] / 'generation.json').lstat().st_size
    assert sem_report['unique_bytes'] == new_entry['index_bytes'] + new_entry['windows_bytes'] + gen1_manifest_bytes + gen2_manifest_bytes
    assert sem_report['estimated_peak_disk_bytes'] == 0
    assert report['components']['semantic/shards']['files'] == 12  # 6 works * (.usearch + .sqlite3)

    # Repeat build is an exact no-op with zero API calls and zero written bytes.
    calls.clear()
    noop = sem.build_index(lib)
    assert noop['changed'] is False
    assert noop['written_bytes'] == 0
    assert noop['peak_disk_bytes'] == 0
    assert noop['rebuilt_works'] == 0
    assert noop['reused_works'] == 6
    assert calls == []


def test_editing_retitling_renaming_notes_and_removing_one_book(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    lib, paths = _seed_five_books(root)
    calls = _install_fake_openai(monkeypatch, lib.state)
    _enable_openai(lib)
    sem.build_index(lib)
    books_by_title = {b['title']: b['id'] for b in lib.books()}

    # 1. Edit 1 chapter of Botanical Dyeing while keeping chapter 1 unchanged.
    calls.clear()
    snap_before = _semantic_shard_snapshot(lib)
    docx(paths['Botanical Dyeing'], [
        ('Heading1', 'Mordant Baths'),
        'Madder root infusions bind crimson pigment to mordanted linen fibers.',
        ('Heading1', 'Indigo Reduction'),
        'Weld blossoms yield luminous yellow wool after alum pre-treatment.',
    ])
    lib.sync(semantic=False)
    res_edit = sem.build_index(lib)
    assert res_edit['reused_works'] == 4 and res_edit['rebuilt_works'] == 1
    assert res_edit['embedded_windows'] == 1  # Only the 1 changed paragraph; unchanged paragraph hit paid cache!
    assert len(calls) == 1 and len(calls[0]['texts']) == 1
    assert 'Weld blossoms' in calls[0]['texts'][0]
    snap_after_edit = _semantic_shard_snapshot(lib)
    for title, wid in books_by_title.items():
        if title != 'Botanical Dyeing':
            assert snap_after_edit[wid] == snap_before[wid]
        else:
            assert snap_after_edit[wid][0] != snap_before[wid][0]

    # 2. Retitle 1 book via curation -> segment headers include title -> ONLY retitled book rebuilds.
    calls.clear()
    horology_id = books_by_title['Horology Notes']
    annotate(lib, horology_id, 'Clockmaking Treatise', field='title')
    lib.sync(semantic=False)
    res_retitle = sem.build_index(lib)
    assert res_retitle['reused_works'] == 4 and res_retitle['rebuilt_works'] == 1
    assert res_retitle['embedded_windows'] == 2
    assert len(calls) == 1 and len(calls[0]['texts']) == 2
    assert all(t.startswith('Clockmaking Treatise · ') for t in calls[0]['texts'])
    snap_after_retitle = _semantic_shard_snapshot(lib)
    for wid in snap_after_edit:
        if wid != horology_id:
            assert snap_after_retitle[wid] == snap_after_edit[wid]
        else:
            assert snap_after_retitle[wid][0] != snap_after_edit[wid][0]

    # 3. Non-semantic curation (notes) + verified file rename -> 0 rebuilds, 0 API calls!
    calls.clear()
    annotate(lib, books_by_title['Glasswork Primer'], 'Editorial note for seminar.', field='notes')
    renamed = paths['Coastal Cartography'].with_name('Coastal-Charts-Renamed.docx')
    paths['Coastal Cartography'].rename(renamed)
    paths['Coastal Cartography'] = renamed
    lib.sync(semantic=False)
    res_meta = sem.build_index(lib)
    assert res_meta['changed'] is True
    assert res_meta['reused_works'] == 5 and res_meta['rebuilt_works'] == 0
    assert res_meta['embedded_windows'] == 0
    assert calls == []
    assert _semantic_shard_snapshot(lib) == snap_after_retitle

    # 4. Remove 1 book -> 0 new shards written, 0 API calls, old shard preserved for rollback.
    calls.clear()
    glacier_id = books_by_title['Alpine Glaciology']
    glacier_shard_id = res_meta['works'][glacier_id]['shard_id']
    glacier_bytes = paths['Alpine Glaciology'].read_bytes()
    paths['Alpine Glaciology'].unlink()
    lib.sync(semantic=False)
    res_remove = sem.build_index(lib)
    assert res_remove['reused_works'] == 4 and res_remove['rebuilt_works'] == 0
    assert res_remove['removed_works'] == 1
    assert res_remove['embedded_windows'] == 0
    assert calls == []
    assert glacier_id not in res_remove['works']
    # Removed book's shard stays on disk because previous generation (res_meta) references it!
    assert (sem._root(lib) / f'shards/{glacier_shard_id}.usearch').is_file()
    assert (sem._root(lib) / f'shards/{glacier_shard_id}.sqlite3').is_file()
    assert all(hit['work_id'] != glacier_id for hit in sem.search(lib, 'firn moraine glacier', limit=20))

    # 5. Re-add the identical removed book -> ZERO repeat paid calls (cache preserved!).
    calls.clear()
    paths['Alpine Glaciology'].write_bytes(glacier_bytes)
    lib.sync(semantic=False)
    res_readd = sem.build_index(lib)
    assert res_readd['reused_works'] == 4 and res_readd['rebuilt_works'] == 1
    assert res_readd['embedded_windows'] == 0
    assert calls == []
    assert glacier_id in res_readd['works']


def test_corpus_wide_top_k_search_parity_and_filters_vs_full_rebuild(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    lib, paths = _seed_five_books(root)
    calls = _install_fake_openai(monkeypatch, lib.state)
    _enable_openai(lib)
    sem.build_index(lib)

    # Apply multi-step incremental mutations: add a 6th book, retitle 1, edit 1, annotate a subject facet.
    _add_catalog_book(
        root,
        'Ceramic Kilns',
        'Ceramics',
        [
            ('Heading1', 'Stoneware Glazes'),
            'Wood-ash stoneware glazes melt cleanly across high-fire kiln chambers.',
            'Porcelain clay bodies vitrify alongside amber borosilicate thermal zones.',
            'Reduction firing deepens celadon iron pigments on wheel-thrown bowls.',
        ],
    )
    lib.sync(semantic=False)
    sem.build_index(lib)

    books = {b['title']: b['id'] for b in lib.books()}
    annotate(lib, books['Glasswork Primer'], {'subjects': ['pyrotechnology']}, field='profile')
    annotate(lib, books['Ceramic Kilns'], {'subjects': ['pyrotechnology']}, field='profile')
    annotate(lib, books['Horology Notes'], 'Precision Horology', field='title')
    docx(paths['Botanical Dyeing'], [
        ('Heading1', 'Mordant Baths'),
        'Madder root infusions bind crimson pigment to mordanted linen fibers.',
        'Indigo vat fermentation and stoneware kiln ash share alkaline chemistry.',
    ])
    lib.sync(semantic=False)
    inc_gen = sem.build_index(lib)
    assert inc_gen['reused_works'] == 4 and inc_gen['rebuilt_works'] == 2

    queries = [
        'amber borosilicate kiln thermal zones stoneware',  # spans Glasswork + Ceramics
        'pendulum anchor escapement marine chronometer balance',  # concentrated in retitled Horology
        'alkaline indigo madder pigment chemistry',  # spans edited Botanical + Ceramics
    ]
    inc_results = {q: sem.search(lib, q, limit=15) for q in queries}
    inc_filtered = lib.search('amber kiln glaze thermal', filters={'subject': 'pyrotechnology'})

    # Full rebuild from cache (0 API calls) must match incremental top-k exactly.
    calls.clear()
    full_gen = sem.build_index(lib, force=True)
    assert full_gen['reused_works'] == 0 and full_gen['rebuilt_works'] == 6
    assert full_gen['embedded_windows'] == 0 and calls == []

    for q in queries:
        full_hits = sem.search(lib, q, limit=15)
        inc_hits = inc_results[q]
        assert len(full_hits) == len(inc_hits) and len(full_hits) > 0
        for a, b in zip(inc_hits, full_hits):
            assert (a['passage_id'], a['work_id'], a['window_id'], a['char_start'], a['char_end']) == (
                b['passage_id'], b['work_id'], b['window_id'], b['char_start'], b['char_end']
            )
            assert abs(a['distance'] - b['distance']) < 1e-5

    full_filtered = lib.search('amber kiln glaze thermal', filters={'subject': 'pyrotechnology'})
    assert [h['id'] for h in full_filtered['connections']] == [h['id'] for h in inc_filtered['connections']]

    # Deleting a file without syncing hides its passages immediately while returning remaining books.
    paths['Alpine Glaciology'].unlink()
    glacier_id = books['Alpine Glaciology']
    stale_hits = sem.search(lib, 'firn moraine glacier borosilicate', limit=15)
    assert stale_hits and all(h['work_id'] != glacier_id for h in stale_hits)


def test_working_rollback_normal_interrupted_and_journal_rejection(tmp_path, monkeypatch):
    from usearch.index import Index

    root = tmp_path / 'books'
    lib, _ = _seed_five_books(root)
    calls = _install_fake_openai(monkeypatch, lib.state)
    _enable_openai(lib)

    gen1 = sem.build_index(lib)
    snap1 = _semantic_shard_snapshot(lib)

    _add_catalog_book(
        root,
        'Weaving Looms',
        'Weaving',
        [('Heading1', 'Shuttle Tension'), 'Countermarch looms weave twill herringbone wool fabrics cleanly.'],
    )
    lib.sync(semantic=False)
    gen2 = sem.build_index(lib)
    assert gen2['reused_works'] == 5 and gen2['rebuilt_works'] == 1
    new_wid = next(iter(set(gen2['works']) - set(gen1['works'])))
    assert any(h['work_id'] == new_wid for h in sem.search(lib, 'countermarch twill herringbone', limit=10))

    # 1. Roll back to gen1: active generation switches cleanly, gen1 queries work, book 6 absent.
    rolled = sem.rollback_semantic_generation(lib)
    assert rolled['generation'] == gen1['generation']
    assert sem._current(lib)['generation'] == gen1['generation']
    assert all(h['work_id'] != new_wid for h in sem.search(lib, 'countermarch twill herringbone', limit=10))
    assert sem.search(lib, 'borosilicate amber furnace', limit=5)

    # Roll forward explicitly back to gen2.
    forward = sem.rollback_semantic_generation(lib, target_generation=gen2['generation'])
    assert forward['generation'] == gen2['generation']
    assert any(h['work_id'] == new_wid for h in sem.search(lib, 'countermarch twill herringbone', limit=10))

    # 2. Interrupted update (hard crash during Index.save on book 7) leaves gen2 working & recoverable.
    _add_catalog_book(
        root,
        'Bookbinding Craft',
        'Bookbinding',
        [('Heading1', 'Linen Signatures'), 'Kettle stitches bind folded rag paper signatures onto hemp cords.'],
    )
    lib.sync(semantic=False)
    calls.clear()
    orig_save = Index.save

    def crash_save(index, path, *args, **kwargs):
        orig_save(index, path, *args, **kwargs)
        raise SystemExit('Synthetic power loss during shard save')

    with monkeypatch.context() as patch:
        patch.setattr(Index, 'save', crash_save)
        with pytest.raises(SystemExit, match='power loss'):
            sem.build_index(lib)

    # Active generation gen2 and rollback gen1 remain intact and searchable!
    assert sem._current(lib)['generation'] == gen2['generation']
    assert sem.search(lib, 'countermarch twill herringbone', limit=5)
    assert len(calls) == 1  # Book 7's window was embedded and durably cached before crash.

    # Retention cleans ONLY the uncommitted generation + uncommitted shard, preserving gen1 + gen2 shards.
    cleaned = prune_semantic_state(lib, apply=True)
    assert cleaned['applied'] is True
    assert cleaned['retained_generations'] == sorted([gen1['generation'], gen2['generation']])
    assert not list((sem._root(lib) / 'operations').iterdir())
    for wid, before in snap1.items():
        assert _semantic_shard_snapshot(lib)[wid] == before

    # Resuming after crash embeds ZERO windows (paid cache preserved!) and publishes cleanly.
    calls.clear()
    gen3 = sem.build_index(lib)
    assert gen3['embedded_windows'] == 0 and calls == []
    assert gen3['reused_works'] == 6 and gen3['rebuilt_works'] == 1
    assert any('Bookbinding Craft' == lib.book(h['work_id'])['title'] for h in sem.search(lib, 'kettle stitches signatures', limit=10))

    # 3. Active operation journal on target generation OR referenced shard blocks rollback!
    sem_root = sem._root(lib)
    begin_operation(sem_root, 'generation', gen2['generation'], snapshot_id=gen2['snapshot_id'], action='delete')
    with pytest.raises(ValueError, match='incomplete operation journal'):
        sem.rollback_semantic_generation(lib, target_generation=gen2['generation'])
    (sem_root / 'operations' / f"generation-{gen2['generation']}.json").unlink()

    target_shard_id = gen2['works'][new_wid]['shard_id']
    begin_operation(sem_root, 'shard', target_shard_id, action='delete')
    with pytest.raises(ValueError, match='incomplete operation journal'):
        sem.rollback_semantic_generation(lib, target_generation=gen2['generation'])
    (sem_root / 'operations' / f'shard-{target_shard_id}.json').unlink()

    # 4. Corrupt shard blocks rollback cleanly without altering current.json.
    corrupt_shard = sem_root / gen2['works'][new_wid]['index_file']
    saved_bytes = corrupt_shard.read_bytes()
    corrupt_shard.write_bytes(b'corrupted-usearch-bytes')
    with pytest.raises((ValueError, RuntimeError)):
        sem.rollback_semantic_generation(lib, target_generation=gen2['generation'])
    assert sem._current(lib)['generation'] == gen3['generation']
    corrupt_shard.write_bytes(saved_bytes)
    assert sem.rollback_semantic_generation(lib, target_generation=gen2['generation'])['generation'] == gen2['generation']


def test_retention_protects_shared_shards_locks_symlinks_and_deduplicates_hardlinks(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    lib, paths = _seed_five_books(root)
    _install_fake_openai(monkeypatch, lib.state)
    _enable_openai(lib)

    gen1 = sem.build_index(lib)
    books = {b['title']: b['id'] for b in lib.books()}
    glass_id = books['Glasswork Primer']
    bot_id = books['Botanical Dyeing']
    gen1_glass_shard = gen1['works'][glass_id]['shard_id']

    # Gen2 edits Glasswork -> shares 4 shards with Gen1, creates new Glasswork shard.
    docx(paths['Glasswork Primer'], [
        ('Heading1', 'Kiln Annealing'),
        'Revised lead-free crystal stemware cooling schedule for studio kilns.',
    ])
    lib.sync(semantic=False)
    gen2 = sem.build_index(lib)
    gen2_glass_shard = gen2['works'][glass_id]['shard_id']
    assert gen2_glass_shard != gen1_glass_shard
    sem_root = sem._root(lib)
    # Gen1's old Glasswork shard MUST still exist because Gen1 is rollback!
    assert (sem_root / f'shards/{gen1_glass_shard}.usearch').is_file()

    # Active reader lock defers pruning when Gen3 publishes!
    docx(paths['Botanical Dyeing'], [
        ('Heading1', 'Mordant Baths'),
        'Logwood heartwood extract dyes silk purple in neutral water baths.',
    ])
    lib.sync(semantic=False)
    with semantic_reader(sem_root):
        gen3 = sem.build_index(lib)
        assert gen3['retention']['applied'] is False
        assert 'readers' in gen3['retention']['deferred']
        # Gen1 and its shard are still on disk while reader is active.
        assert (sem_root / f'shards/{gen1_glass_shard}.usearch').is_file()

    # Contradictory delete journal on a shard referenced by Gen2 (rollback) NEVER deletes it!
    gen2_bot_shard = gen2['works'][bot_id]['shard_id']
    begin_operation(sem_root, 'shard', gen2_bot_shard, action='delete')
    compact_res = storage(lib, compact=True)
    assert compact_res['semantic']['applied'] is True
    # Gen1 retired -> gen1_glass_shard deleted!
    assert not (sem_root / f'shards/{gen1_glass_shard}.usearch').exists()
    assert not (sem_root / f'shards/{gen1_glass_shard}.sqlite3').exists()
    # Gen2's shard (protected rollback) survived despite contradictory delete journal!
    assert (sem_root / f'shards/{gen2_bot_shard}.usearch').is_file()
    assert (sem_root / f'shards/{gen2_bot_shard}.sqlite3').is_file()
    assert (sem_root / 'operations' / f'shard-{gen2_bot_shard}.json').is_file()
    (sem_root / 'operations' / f'shard-{gen2_bot_shard}.json').unlink()

    # Hardlink deduplication: hardlinking an extra filename in semantic/ does not double-count usage.
    sample_shard = sem_root / f'shards/{gen2_glass_shard}.usearch'
    before_usage = storage(lib)['usage']['logical_bytes']
    hardlink = sem_root / 'generations' / '.hardlink_check'
    hardlink.hardlink_to(sample_shard)
    try:
        assert storage(lib)['usage']['logical_bytes'] == before_usage
    finally:
        hardlink.unlink()

    # Symlink checks on readers.lock and shard directory refuse safely without touching target.
    outside = tmp_path / 'outside-secret.txt'
    outside.write_bytes(b'precious')
    readers_lock = sem_root / 'readers.lock'
    readers_lock.unlink(missing_ok=True)
    readers_lock.symlink_to(outside)
    try:
        with pytest.raises(ValueError, match='ordinary'):
            with semantic_reader(sem_root):
                pass
        with pytest.raises(ValueError, match='ordinary'):
            prune_semantic_state(lib, apply=True)
        assert outside.read_bytes() == b'precious'
    finally:
        readers_lock.unlink()
        readers_lock.touch()


def test_legacy_monolithic_generations_readable_upgradeable_without_repay_and_rollbackable(tmp_path, monkeypatch):
    from usearch.index import Index

    root = tmp_path / 'books'
    lib, paths = _seed_five_books(root)
    calls = _install_fake_openai(monkeypatch, lib.state)
    _enable_openai(lib)

    # Seed the paid vector cache using a normal build, then replace generations/current with
    # an authentic legacy monolithic generation (shared snapshots/<sid>.sqlite3).
    seeded = sem.build_index(lib)
    sem_root = sem._root(lib)
    config = seeded['config']
    dims = config['dimensions']

    # Clear sharded generations & shards while keeping the paid cache intact!
    for folder_name in ('generations', 'shards'):
        folder = sem_root / folder_name
        if folder.exists():
            for child in list(folder.rglob('*')):
                if child.is_file():
                    child.unlink()
            for child in sorted(folder.rglob('*'), reverse=True):
                if child.is_dir():
                    child.rmdir()

    with sem._cache(sem_root, config) as cache:
        legacy_snap, snap_path = sem._snapshot(lib, config, cache, sharded=False)
        with open_sqlite(snap_path) as wdb:
            rows = wdb.execute('SELECT ordinal, text_hash FROM windows ORDER BY ordinal').fetchall()
        vecs = np.vstack([sem._get_vector(cache, th, dims) for _, th in rows])
    idx = Index(ndim=dims, metric='cos', dtype='f32', connectivity=16, expansion_add=128, expansion_search=128)
    idx.add(np.asarray([o for o, _ in rows], dtype=np.uint64), vecs)

    legacy_gen_id = 'sem_' + '1' * 20
    legacy_folder = sem_root / 'generations' / legacy_gen_id
    legacy_folder.mkdir(parents=True, exist_ok=True)
    idx.save(str(legacy_folder / 'index.usearch'))
    idx.reset()
    legacy_info = {
        **legacy_snap,
        **config,
        'generation': legacy_gen_id,
        'engine': 'openai',
        'scope': 'whole library',
        'coverage_books': len(legacy_snap['work_ids']),
        'total_books': 5,
        'built_at': '2026-11-01T12:00:00+00:00',
        'budget_scope': 'initial',
        'initial_build_completed': True,
        'index_file': f'generations/{legacy_gen_id}/index.usearch',
        'windows_file': f"snapshots/{legacy_snap['snapshot_id']}.sqlite3",
    }
    atomic_json(legacy_folder / 'generation.json', legacy_info)
    atomic_json(sem_root / 'current.json', legacy_info)

    # 1. Legacy monolithic generation is readable and searchable.
    assert sem.status(lib)['state'] == 'ready'
    legacy_hits = sem.search(lib, 'borosilicate amber furnace', limit=5)
    assert legacy_hits

    # 2. Add 1 new book -> upgrades to sharded_v1 while embedding ONLY the 1 new book (0 repeat paid calls!).
    calls.clear()
    _add_catalog_book(
        root,
        'Papermaking Notes',
        'Papermaking',
        [('Heading1', 'Cotton Rag Pulp'), 'Hollander beaters macerate linen rags into deckle-edged archival sheets.'],
    )
    lib.sync(semantic=False)
    upgraded = sem.build_index(lib)
    assert upgraded['format'] == sem.GENERATION_FORMAT
    assert upgraded['previous_generation'] == legacy_gen_id
    assert upgraded['embedded_windows'] == 1
    assert len(calls) == 1 and len(calls[0]['texts']) == 1
    assert 'Papermaking Notes' in calls[0]['texts'][0]
    assert upgraded['coverage_books'] == 6

    # Legacy monolithic generation AND its snapshot are preserved as working rollback!
    assert (legacy_folder / 'index.usearch').is_file()
    assert snap_path.is_file()
    rolled_legacy = sem.rollback_semantic_generation(lib)
    assert rolled_legacy['generation'] == legacy_gen_id
    assert sem.search(lib, 'borosilicate amber furnace', limit=5) == legacy_hits

    # Roll forward to upgraded sharded gen and publish one more sharded gen -> legacy gen & snapshot retire!
    sem.rollback_semantic_generation(lib, target_generation=upgraded['generation'])
    annotate(lib, lib.books()[0]['id'], 'Triggering retirement of legacy rollback.', field='notes')
    lib.sync(semantic=False)
    calls.clear()
    gen_next = sem.build_index(lib)
    assert gen_next['embedded_windows'] == 0 and calls == []
    assert not legacy_folder.exists()
    assert not snap_path.exists()


def test_budget_accounting_uncertain_reservations_and_local_only_isolation_unchanged(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    first = docx(root / 'PrivateBook' / 'PrivateBook.docx', [
        ('Heading1', 'Local Only'),
        'STRICT_LOCAL_ONLY_SENTINEL must never leave this computer.',
    ])
    lib = Library(root)
    _enable_openai(lib, initial_usd='50', monthly_usd='0.01')

    # Local-only intake never invokes provider.
    calls = _install_fake_openai(monkeypatch, lib.state)
    local_job = lib.intake(first.parent, local_only=True)
    for _ in range(30):
        if not intake.run_next(lib):
            break
    assert not calls and lib.intake_status(local_job['id'])['readiness']['semantic'] == 'not_requested'

    # Approved intake embeds ONLY approved book; never uploads local-only book.
    second = docx(root / 'ApprovedBook' / 'ApprovedBook.docx', [
        ('Heading1', 'Approved'),
        'APPROVED_TOPIC_SENTINEL enters the sharded semantic index.',
    ])
    app_job = lib.intake(second.parent)
    for _ in range(30):
        if not intake.run_next(lib):
            break
    assert lib.intake_status(app_job['id'])['readiness']['semantic'] == 'ready'
    submitted = '\n'.join(t for c in calls for t in c['texts'])
    assert 'APPROVED_TOPIC_SENTINEL' in submitted
    assert 'STRICT_LOCAL_ONLY_SENTINEL' not in submitted

    # Timeout during next incremental build retains uncertain reservation & active generation.
    active_before = sem._current(lib)['generation']
    third = _add_catalog_book(
        root,
        'TimeoutBook',
        'TimeoutBook',
        [('Heading1', 'Timeout Chapter'), 'A third book that experiences a simulated timeout.'],
    )
    lib.sync(semantic=False)
    _install_fake_openai(monkeypatch, lib.state, behavior='timeout')
    with pytest.raises(RuntimeError, match='reservation is retained'):
        sem.build_index(lib, budget_scope='monthly')
    assert Budget(lib.state).report()['uncertain_reservations'] == 1
    assert sem._current(lib)['generation'] == active_before

    # BudgetExceeded preserves active sharded generation and exact search.
    public_config.accept_budget(
        lib,
        initial_usd='50',
        monthly_usd='0.00',
        timezone='UTC',
        approval_evidence='Zero monthly allowance test.',
    )
    _install_fake_openai(monkeypatch, lib.state)
    with pytest.raises(BudgetExceeded):
        sem.build_index(lib, budget_scope='monthly')
    assert sem._current(lib)['generation'] == active_before
    assert lib.search('simulated timeout', engine='exact')['direct']


def test_peak_disk_estimation_scales_from_artifacts_is_read_only_and_reported_in_storage(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    lib, paths = _seed_five_books(root)
    _install_fake_openai(monkeypatch, lib.state)
    _enable_openai(lib)

    # Read-only check before semantic/ even exists.
    assert not (lib.state / 'semantic').exists()
    est_initial = sem.estimate_update_disk(lib, engine='openai')
    assert not (lib.state / 'semantic').exists()  # Strictly read-only!
    assert est_initial['rebuild_works'] == 5 and est_initial['reusable_works'] == 0
    assert est_initial['estimated_peak_disk_bytes'] > 0

    sem.build_index(lib)
    # Up-to-date library estimates 0 peak disk bytes.
    assert sem.estimate_update_disk(lib)['estimated_peak_disk_bytes'] == 0
    assert storage(lib)['semantic']['estimated_peak_disk_bytes'] == 0

    # Add 1 small book -> incremental estimate << force=True full rebuild estimate.
    _add_catalog_book(
        root,
        'Small Appendix',
        'SmallAppendix',
        [('Heading1', 'Brief Note'), 'One short synthetic addendum paragraph.'],
    )
    lib.sync(semantic=False)
    est_inc = sem.estimate_update_disk(lib)
    est_force = sem.estimate_update_disk(lib, force=True)
    assert est_inc['incremental'] is True and est_inc['reusable_works'] == 5 and est_inc['rebuild_works'] == 1
    assert est_force['incremental'] is False and est_force['rebuild_works'] == 6
    assert 0 < est_inc['estimated_peak_disk_bytes'] < est_force['estimated_peak_disk_bytes']

    # Existing book growth scales estimated_peak_disk_bytes upward.
    docx(paths['Glasswork Primer'], [
        ('Heading1', 'Expanded Treatise'),
        *[f'Expanded kiln annealing study paragraph number {i} with detailed measurements.' for i in range(40)],
    ])
    lib.sync(semantic=False)
    est_grown = sem.estimate_update_disk(lib)
    assert est_grown['rebuild_works'] == 2 and est_grown['reusable_works'] == 4
    assert est_grown['estimated_peak_disk_bytes'] > est_inc['estimated_peak_disk_bytes']

    # Reported consistently in storage() and estimate_index().
    assert storage(lib)['semantic']['estimated_peak_disk_bytes'] == est_grown['estimated_peak_disk_bytes']
    idx_est = sem.estimate_index(lib, engine='openai')
    assert idx_est['estimated_peak_disk_bytes'] == est_grown['estimated_peak_disk_bytes']


def test_sharded_manifest_strict_boundary_validation():
    base_shard = {
        'shard_id': 'semshard_' + 'a' * 20,
        'index_file': 'shards/semshard_' + 'a' * 20 + '.usearch',
        'windows_file': 'shards/semshard_' + 'a' * 20 + '.sqlite3',
        'index_sha256': 'd' * 64,
        'work_signature': 'b' * 64,
        'windows': 3,
        'unique_text_hashes': 3,
        'index_bytes': 1024,
        'windows_bytes': 2048,
    }
    valid = {
        'format': 'sharded_v1',
        'schema_version': 2,
        'generation': 'sem_' + '1' * 20,
        'snapshot_id': 'c' * 64,
        'built_at': '2026-12-01T12:00:00+00:00',
        'windows': 3,
        'work_order': ['work_1'],
        'works': {'work_1': base_shard},
    }
    assert validate_sharded_manifest(valid, expected_gen=valid['generation']) == valid

    bad_cases = [
        {**valid, 'format': 'legacy'},
        {**valid, 'schema_version': 1},
        {**valid, 'windows': True},  # bool must not pass strict int check!
        {**valid, 'windows': 99},  # window sum mismatch
        {**valid, 'built_at': '2026-12-01T12:00:00'},  # naive timestamp
        {**valid, 'work_order': ['work_1', 'work_2']},
        {**valid, 'works': {'work_1': {**base_shard, 'windows': True}}},
        {**valid, 'works': {'work_1': {**base_shard, 'windows': 0}}},
        {**valid, 'works': {'work_1': {**base_shard, 'index_file': '../escape.usearch'}}},
        {**valid, 'works': {'work_1': {**base_shard, 'windows_file': 'snapshots/bad.sqlite3'}}},
        {**valid, 'works': {'work_1': {k: v for k, v in base_shard.items() if k != 'index_sha256'}}},
        {**valid, 'works': {'work_1': {**base_shard, 'index_sha256': 'D' * 64}}},
        {**valid, 'works': {'work_1': {**base_shard, 'index_sha256': 'not-a-sha256'}}},
        {**valid, 'works': {'work_1': {**base_shard, 'files': ['not-a-dict']}}},
        {**valid, 'works': {'work_1': {**base_shard, 'files': {'f1': {'sha256': 123}}}}},
        {**valid, 'windows': 6, 'work_order': ['work_1', 'work_2'], 'works': {'work_1': base_shard, 'work_2': base_shard}},  # duplicate shard_id
    ]
    for bad in bad_cases:
        with pytest.raises(ValueError):
            validate_sharded_manifest(bad)


def test_empty_library_and_removing_last_book_with_rollback(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    first = docx(root / 'One' / 'One.docx', [('Heading1', 'First'), 'Cobalt harbor lanterns shine brightly.'])
    second = docx(root / 'Two' / 'Two.docx', [('Heading1', 'Second'), 'Granite seawalls calm winter surf.'])
    lib = seed(root, [{'title': 'One', 'paths': [first]}, {'title': 'Two', 'paths': [second]}])
    calls = _install_fake_openai(monkeypatch, lib.state)
    _enable_openai(lib)

    gen1 = sem.build_index(lib)
    assert gen1['coverage_books'] == 2 and gen1['windows'] == 2

    # Delete every book.
    calls.clear()
    first.unlink()
    second.unlink()
    lib.sync(semantic=False)
    gen_empty = sem.build_index(lib)
    assert gen_empty['windows'] == 0
    assert gen_empty['coverage_books'] == 0
    assert gen_empty['works'] == {}
    assert gen_empty['removed_works'] == 2
    assert calls == []
    assert sem.search(lib, 'cobalt harbor') == []
    assert calls == []

    # Rollback to the 2-book semantic generation succeeds (even though files are absent on disk,
    # generation metadata & shards are intact).
    rolled = sem.rollback_semantic_generation(lib)
    assert rolled['generation'] == gen1['generation']


def test_many_books_bounded_open_fds_during_sharded_search(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    seed_list = []
    for i in range(20):
        title = f'Synthetic Volume {i:02d}'
        p = docx(
            root / f'Vol{i:02d}' / f'Vol{i:02d}.docx',
            [('Heading1', f'Chapter {i}'), f'Shared celestial observatory motif number {i} with meridian notes.'],
        )
        seed_list.append({'title': title, 'paths': [p]})
    lib = seed(root, seed_list)
    _install_fake_openai(monkeypatch, lib.state)
    _enable_openai(lib)

    gen = sem.build_index(lib)
    assert gen['coverage_books'] == 20
    # Track simultaneous open shard window-map SQLite connections during search.
    shards_dir = str((sem._root(lib) / 'shards').resolve())
    real_open_sqlite = sem.open_sqlite
    open_now = 0
    peak_open = 0
    total_shard_opens = 0

    class _TrackedConn:
        def __init__(self, inner):
            self._inner = inner
            self._closed = False

        def _mark_closed(self):
            nonlocal open_now
            if not self._closed:
                self._closed = True
                open_now -= 1

        def close(self):
            try:
                return self._inner.close()
            finally:
                self._mark_closed()

        def __enter__(self):
            self._inner.__enter__()
            return self

        def __exit__(self, exc_type, exc, tb):
            try:
                return self._inner.__exit__(exc_type, exc, tb)
            finally:
                self._mark_closed()

        def __getattr__(self, name):
            return getattr(self._inner, name)

    def tracked_open(database, **kwargs):
        nonlocal open_now, peak_open, total_shard_opens
        from urllib.parse import unquote, urlparse

        conn = real_open_sqlite(database, **kwargs)
        db_str = str(database)
        parsed = urlparse(db_str)
        resolved_path = unquote(parsed.path) if parsed.scheme == 'file' else db_str
        if shards_dir in resolved_path and resolved_path.endswith('.sqlite3'):
            open_now += 1
            total_shard_opens += 1
            peak_open = max(peak_open, open_now)
            return _TrackedConn(conn)
        return conn

    monkeypatch.setattr(sem, 'open_sqlite', tracked_open)
    # Query returns hits from all 20 books (> MAX_OPEN_WINDOW_SHARDS = 16) cleanly
    # while bounding simultaneously open window-map connections.
    hits = sem.search(lib, 'celestial observatory meridian notes', limit=20)
    assert len(hits) == 20
    assert len({h['work_id'] for h in hits}) == 20
    assert total_shard_opens >= 20
    assert 0 < peak_open <= sem.MAX_OPEN_WINDOW_SHARDS
    assert open_now == 0


def test_corrupt_sqlite_shard_refuses_query_before_charging_and_heals_from_cache(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    lib, _ = _seed_five_books(root)
    calls = _install_fake_openai(monkeypatch, lib.state)
    _enable_openai(lib)

    gen1 = sem.build_index(lib)
    snap1 = _semantic_shard_snapshot(lib)
    sem_root = sem._root(lib)
    damaged_wid = next(iter(gen1['works']))
    damaged_entry = gen1['works'][damaged_wid]
    win_path = sem_root / damaged_entry['windows_file']

    # Corrupt one book's SQLite shard -> query fails BEFORE charging for an uncached query!
    calls.clear()
    win_path.write_bytes(b'not-a-valid-sqlite-database')
    with pytest.raises(ValueError, match='does not match'):
        sem.search(lib, 'brand new uncached query about starlight')
    assert calls == []

    # Re-running build_index heals ONLY the damaged shard from the paid cache (0 API calls)
    # and reuses all 4 intact shards!
    healed = sem.build_index(lib)
    assert healed['reused_works'] == 4
    assert healed['rebuilt_works'] == 1
    assert healed['embedded_windows'] == 0
    assert calls == []
    snap2 = _semantic_shard_snapshot(lib)
    for wid, before in snap1.items():
        if wid != damaged_wid:
            assert snap2[wid] == before
        else:
            assert snap2[wid][0] != before[0]
    assert sem.search(lib, 'borosilicate amber furnace', limit=5)


def test_symlinked_shards_current_pointer_and_corrupt_journals_handled_conservatively(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    lib, _ = _seed_five_books(root)
    calls = _install_fake_openai(monkeypatch, lib.state)
    _enable_openai(lib)

    gen1 = sem.build_index(lib)
    _add_catalog_book(
        root,
        'Extra Volume',
        'ExtraVol',
        [('Heading1', 'Addendum'), 'Silver compass needles settle along magnetic meridians.'],
    )
    lib.sync(semantic=False)
    gen2 = sem.build_index(lib)
    sem_root = sem._root(lib)
    outside = tmp_path / 'outside-protected.dat'
    outside.write_bytes(b'never touch')

    # 1. Corrupt (non-JSON) shard journal blocks rollback to gen1!
    sample_sid = next(iter(gen1['works'].values()))['shard_id']
    corrupt_journal = sem_root / 'operations' / f'shard-{sample_sid}.json'
    corrupt_journal.parent.mkdir(parents=True, exist_ok=True)
    corrupt_journal.write_text('{truncated')
    try:
        with pytest.raises(ValueError, match='incomplete operation journal'):
            sem.rollback_semantic_generation(lib, target_generation=gen1['generation'])
    finally:
        corrupt_journal.unlink()

    # 2. Unjournaled lone shard file with no manifest reference is preserved in skipped_paths (ADR 0009),
    # while a journaled uncommitted shard is frozen by an unrecognized generation dir and cleaned once removed.
    lone_sid = 'semshard_' + 'f' * 20
    lone_idx = sem_root / 'shards' / f'{lone_sid}.usearch'
    lone_idx.write_bytes(b'unknown-unjournaled-shard')
    orphan_sid = 'semshard_' + 'e' * 20
    orphan_idx = sem_root / 'shards' / f'{orphan_sid}.usearch'
    orphan_db = sem_root / 'shards' / f'{orphan_sid}.sqlite3'
    begin_operation(sem_root, 'shard', orphan_sid, action='build')
    orphan_idx.write_bytes(b'orphan-index')
    orphan_db.write_bytes(b'orphan-db')
    rogue_dir = sem_root / 'generations' / 'unrecognized_dir'
    rogue_dir.mkdir()
    try:
        res_frozen = prune_semantic_state(lib, apply=True)
        assert str(rogue_dir) in res_frozen['skipped_paths']
        assert orphan_idx.is_file() and orphan_db.is_file()
        assert lone_idx.is_file()
    finally:
        rogue_dir.rmdir()
    # Once rogue dir is gone, the journaled shard cleans up while the unjournaled lone shard stays skipped.
    res_clean = prune_semantic_state(lib, apply=True)
    assert not orphan_idx.exists() and not orphan_db.exists()
    assert lone_idx.is_file() and str(lone_idx) in res_clean['skipped_paths']
    lone_idx.unlink()

    # 3. Symlinked shard file is preserved in skipped_paths and target is untouched.
    sym_sid = 'semshard_' + 'd' * 20
    sym_shard = sem_root / 'shards' / f'{sym_sid}.usearch'
    sym_shard.symlink_to(outside)
    try:
        res_sym = prune_semantic_state(lib, apply=True)
        assert str(sym_shard) in res_sym['skipped_paths']
        assert sym_shard.is_symlink()
        assert outside.read_bytes() == b'never touch'
    finally:
        sym_shard.unlink()

    # 4. Symlinked current.json refuses retention/rollback and degrades status/search safely without charging.
    pointer = sem_root / 'current.json'
    saved_pointer = pointer.read_bytes()
    pointer.unlink()
    pointer.symlink_to(outside)
    calls.clear()
    try:
        assert sem.status(lib)['pending'] is True
        with pytest.raises(ValueError, match='not ready'):
            sem.search(lib, 'never charge on symlinked pointer')
        assert calls == []
        with pytest.raises(ValueError, match='ordinary'):
            prune_semantic_state(lib, apply=True)
        with pytest.raises(ValueError, match='ordinary'):
            sem.rollback_semantic_generation(lib)
        assert outside.read_bytes() == b'never touch'
    finally:
        pointer.unlink()
        pointer.write_bytes(saved_pointer)


def test_local_engine_incremental_update_reuses_shards_and_skips_tokenization(tmp_path, monkeypatch):
    from test_semantic_library import REV, Tokenizer, approve

    root = tmp_path / 'books'
    lib, _ = _seed_five_books(root)
    tokenizer = Tokenizer()
    monkeypatch.setattr(provider, 'local_model', lambda: SimpleNamespace(tokenizer=tokenizer))
    monkeypatch.setattr(provider, 'local_revision', lambda: REV)
    calls = []

    def fake_local(texts, kind='passage'):
        calls.append((kind, list(texts)))
        return np.vstack([_dense_vector(t, 384) for t in texts])

    monkeypatch.setattr(provider, 'embed_local', fake_local)
    approve(lib, 'local')

    gen1 = sem.build_index(lib)
    assert gen1['rebuilt_works'] == 5 and gen1['embedded_windows'] == 10
    snap1 = _semantic_shard_snapshot(lib)
    reused_titles = [b['title'] for b in lib.books()]
    assert len(reused_titles) == 5
    calls.clear()
    seg_inputs: list[tuple[str, str, str]] = []
    real_segments = sem._segments

    def spy_segments(cache, tok, title, heading, text):
        seg_inputs.append((title, heading, text))
        return real_segments(cache, tok, title, heading, text)

    monkeypatch.setattr(sem, '_segments', spy_segments)
    tok_before = tokenizer.calls

    _add_catalog_book(
        root,
        'Acoustics Manual',
        'Acoustics',
        [('Heading1', 'Resonance'), 'Spruce soundboards project harmonic overtones across timber halls.'],
    )
    lib.sync(semantic=False)
    gen2 = sem.build_index(lib)
    assert gen2['reused_works'] == 5 and gen2['rebuilt_works'] == 1
    assert gen2['embedded_windows'] == 1
    assert len(calls) == 1 and len(calls[0][1]) == 1
    assert 'Acoustics Manual' in calls[0][1][0]
    assert tokenizer.calls > tok_before  # Only the new book needed tokenization
    segmented_titles = {title for title, _h, _t in seg_inputs}
    assert segmented_titles == {'Acoustics Manual'}
    assert not (segmented_titles & set(reused_titles))
    snap2 = _semantic_shard_snapshot(lib)
    for wid, before in snap1.items():
        assert snap2[wid] == before

    # Rollback to gen1 restores 5-book local generation cleanly.
    rolled = sem.rollback_semantic_generation(lib)
    assert rolled['generation'] == gen1['generation']
    assert sem.search(lib, 'borosilicate amber furnace', limit=5)


def test_rollback_preserves_initial_completion_and_rejects_empty_windows_table(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    first = docx(root / 'First' / 'First.docx', [('Heading1', 'One'), 'First synthetic copper chronicle.'])
    second = docx(root / 'Second' / 'Second.docx', [('Heading1', 'Two'), 'Second synthetic amber ledger.'])
    lib = Library(root)
    _enable_openai(lib)
    calls = _install_fake_openai(monkeypatch, lib.state)

    # 1. Intake build for First only (does NOT complete whole-library initial build).
    lib.intake(first.parent)
    for _ in range(30):
        if not intake.run_next(lib):
            break
    gen_intake = sem._current(lib)
    assert gen_intake['source_scope'] == 'intake'
    assert not read_json(lib.state / 'config.json')['semantic'].get('openai_initial_complete')

    # 2. Whole-library build completes initial scope; simulate crash before saving config flag.
    lib.sync(semantic=False)
    gen_whole = sem.build_index(lib)
    assert gen_whole['budget_scope'] == 'initial' and gen_whole['initial_build_completed'] is True
    cfg = read_json(lib.state / 'config.json')
    cfg['semantic'].pop('openai_initial_complete', None)
    atomic_json(lib.state / 'config.json', cfg)

    # Rolling back to the earlier intake generation MUST persist openai_initial_complete first!
    rolled = sem.rollback_semantic_generation(lib, target_generation=gen_intake['generation'])
    assert rolled['generation'] == gen_intake['generation']
    assert read_json(lib.state / 'config.json')['semantic'].get('openai_initial_complete') is True
    # Subsequent default build uses monthly scope, NOT initial again.
    next_build = sem.build_index(lib)
    assert next_build['budget_scope'] == 'monthly'

    # 3. Shard with intact metadata + USearch index but missing windows rows is rejected on rollback.
    sem_root = sem._root(lib)
    target_wid = next(iter(gen_intake['works']))
    target_db = sem_root / gen_intake['works'][target_wid]['windows_file']
    saved_db = target_db.read_bytes()
    with open_sqlite(target_db) as sdb:
        sdb.execute('DELETE FROM windows')
        sdb.commit()
    try:
        with pytest.raises(ValueError, match='mapping incomplete'):
            sem.rollback_semantic_generation(lib, target_generation=gen_intake['generation'])
        assert sem._current(lib)['generation'] == next_build['generation']
    finally:
        target_db.write_bytes(saved_db)


def test_truncated_sqlite_header_incomplete_reuse_entry_force_cache_growth_and_deferred_shards_file(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    lib, paths = _seed_five_books(root)
    calls = _install_fake_openai(monkeypatch, lib.state)
    _enable_openai(lib)

    gen1 = sem.build_index(lib)
    sem_root = sem._root(lib)

    # 1. Same-length damaged SQLite shard keeping its 16-byte header reaches SQLite validation
    # and fails BEFORE spending a paid query call.
    wid = next(iter(gen1['works']))
    win_path = sem_root / gen1['works'][wid]['windows_file']
    saved_win = win_path.read_bytes()
    calls.clear()
    same_len_damaged = b'SQLite format 3\x00' + b'\x00' * (len(saved_win) - 16)
    assert len(same_len_damaged) == len(saved_win)
    win_path.write_bytes(same_len_damaged)
    try:
        with pytest.raises(ValueError, match='does not match'):
            sem.search(lib, 'uncached query hitting same-length damaged sqlite shard')
        assert calls == []
    finally:
        win_path.write_bytes(saved_win)

    # 2. Incomplete reused work entry lacking index_bytes/windows_bytes rebuilds cleanly from cache (no KeyError).
    stripped_cur = json.loads((sem_root / 'current.json').read_text())
    stripped_cur['works'][wid].pop('index_bytes', None)
    stripped_cur['works'][wid].pop('windows_bytes', None)
    atomic_json(sem_root / 'generations' / gen1['generation'] / 'generation.json', stripped_cur)
    atomic_json(sem_root / 'current.json', stripped_cur)
    annotate(lib, wid, 'Notes edit triggering incremental check.', field='notes')
    lib.sync(semantic=False)
    calls.clear()
    repaired = sem.build_index(lib)
    assert repaired['rebuilt_works'] == 1 and repaired['reused_works'] == 4
    assert repaired['embedded_windows'] == 0 and calls == []
    assert repaired['works'][wid]['index_bytes'] > 0 and repaired['works'][wid]['windows_bytes'] > 0

    # 3. estimate_update_disk(force=True) includes cache growth for newly added uncached book.
    est_force_cached = sem.estimate_update_disk(lib, force=True)
    assert est_force_cached['estimated_cache_growth_bytes'] == 0
    _add_catalog_book(
        root,
        'Uncached New Book',
        'UncachedNew',
        [('Heading1', 'Fresh Chapter'), 'Fresh uncached synthetic treatise requiring vector cache storage.'],
    )
    lib.sync(semantic=False)
    est_force_with_new = sem.estimate_update_disk(lib, force=True)
    assert est_force_with_new['estimated_cache_growth_bytes'] > 0

    # 4. Interrupted prune crashing between obsolete generation removal and shard removal recovers via journal.
    glass_id = next(b['id'] for b in lib.books() if b['title'] == 'Glasswork Primer')
    old_glass_sid = repaired['works'][glass_id]['shard_id']
    docx(paths['Glasswork Primer'], [('Heading1', 'Kiln Annealing'), 'Updated glasswork text for third gen.'])
    lib.sync(semantic=False)
    gen3 = sem.build_index(lib)
    assert gen3['works'][glass_id]['shard_id'] != old_glass_sid
    # Build gen4 while reader holds lock so obsolete repaired-gen (the sole owner of old_glass_sid) stays for prune.
    docx(paths['Botanical Dyeing'], [('Heading1', 'Mordant Baths'), 'Updated botanical text for fourth gen.'])
    lib.sync(semantic=False)
    with semantic_reader(sem_root):
        sem.build_index(lib)
    assert (sem_root / f'shards/{old_glass_sid}.usearch').is_file()
    orig_unlink = Path.unlink

    def crash_on_shard(path_self, *args, **kwargs):
        if path_self.name.startswith(old_glass_sid):
            raise OSError('Simulated crash after obsolete manifest deletion')
        return orig_unlink(path_self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, 'unlink', crash_on_shard)
        with pytest.raises(OSError, match='Simulated crash'):
            prune_semantic_state(lib, apply=True)
    # Journal for old_glass_sid was persisted BEFORE obsolete manifest deletion, so retry cleans it cleanly!
    assert (sem_root / 'operations' / f'shard-{old_glass_sid}.json').is_file()
    retried = prune_semantic_state(lib, apply=True)
    assert retried['applied'] is True
    assert not (sem_root / f'shards/{old_glass_sid}.usearch').exists()
    assert not (sem_root / f'shards/{old_glass_sid}.sqlite3').exists()

    # 5. Unexpected regular file at semantic/shards defers semantic maintenance without aborting exact maintenance.
    lib2 = seed(tmp_path / 'books2', [
        {'title': 'Plain Book', 'paths': [docx(tmp_path / 'books2/Plain/Plain.docx', ['Plain prose.'])]},
    ])
    bad_shards = lib2.state / 'semantic' / 'shards'
    bad_shards.parent.mkdir(parents=True, exist_ok=True)
    bad_shards.write_bytes(b'unexpected file')
    rep = storage(lib2)
    assert rep['semantic']['applied'] is False and 'deferred' in rep['semantic']
    assert rep['exact']['current_generation'] == lib2._active()['generation']
    compacted = storage(lib2, compact=True)
    assert compacted['semantic']['applied'] is False and 'deferred' in compacted['semantic']
    assert compacted['exact']['applied'] is True
    assert bad_shards.read_bytes() == b'unexpected file'


def test_uncertain_generation_preserves_older_sharded_manifest_until_cleared(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    lib, paths = _seed_five_books(root)
    _install_fake_openai(monkeypatch, lib.state)
    _enable_openai(lib)

    gen1 = sem.build_index(lib)
    glass_id = next(b['id'] for b in lib.books() if b['title'] == 'Glasswork Primer')
    s1 = gen1['works'][glass_id]['shard_id']

    docx(paths['Glasswork Primer'], [('Heading1', 'Kiln Annealing'), 'Updated glasswork chapter for gen2.'])
    lib.sync(semantic=False)
    gen2 = sem.build_index(lib)
    assert gen2['works'][glass_id]['shard_id'] != s1

    sem_root = sem._root(lib)
    rogue_dir = sem_root / 'generations' / 'unrecognized_dir'
    rogue_dir.mkdir()
    try:
        docx(paths['Botanical Dyeing'], [('Heading1', 'Mordant Baths'), 'Updated botanical chapter for gen3.'])
        lib.sync(semantic=False)
        gen3 = sem.build_index(lib)
        # While rogue_dir keeps generation state uncertain, gen1 manifest and unique shard s1 MUST both survive!
        assert (sem_root / 'generations' / gen1['generation'] / 'generation.json').is_file()
        assert (sem_root / f'shards/{s1}.usearch').is_file()
        assert (sem_root / f'shards/{s1}.sqlite3').is_file()
        assert gen1['generation'] in gen3['retention']['retained_generations']
    finally:
        rogue_dir.rmdir()

    # Once uncertainty clears, prune retires BOTH gen1 and its unique shard s1 together (zero permanent orphan!).
    cleaned = prune_semantic_state(lib, apply=True)
    assert cleaned['applied'] is True
    assert cleaned['skipped_paths'] == []
    assert not (sem_root / 'generations' / gen1['generation']).exists()
    assert not (sem_root / f'shards/{s1}.usearch').exists()
    assert not (sem_root / f'shards/{s1}.sqlite3').exists()


def test_unjournaled_pending_temp_beside_obsolete_shard_survives_while_final_pair_retires(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    lib, paths = _seed_five_books(root)
    _install_fake_openai(monkeypatch, lib.state)
    _enable_openai(lib)

    gen1 = sem.build_index(lib)
    glass_id = next(b['id'] for b in lib.books() if b['title'] == 'Glasswork Primer')
    s1 = gen1['works'][glass_id]['shard_id']

    docx(paths['Glasswork Primer'], [('Heading1', 'Kiln Annealing'), 'Updated glasswork chapter for gen2.'])
    lib.sync(semantic=False)
    sem.build_index(lib)

    sem_root = sem._root(lib)
    docx(paths['Botanical Dyeing'], [('Heading1', 'Mordant Baths'), 'Updated botanical chapter for gen3.'])
    lib.sync(semantic=False)
    with semantic_reader(sem_root):
        sem.build_index(lib)

    # Plant an unjournaled .pending.usearch beside obsolete shard s1.
    unowned_pending = sem_root / 'shards' / f'{s1}.pending.usearch'
    unowned_pending.write_bytes(b'unowned-pending-file')

    dry = prune_semantic_state(lib, apply=False)
    assert str(unowned_pending) in dry['skipped_paths']
    assert str(unowned_pending) not in dry['shard_paths']
    assert str(sem_root / f'shards/{s1}.usearch') in dry['shard_paths']
    assert str(sem_root / f'shards/{s1}.sqlite3') in dry['shard_paths']

    applied = prune_semantic_state(lib, apply=True)
    assert applied['applied'] is True
    assert not (sem_root / f'shards/{s1}.usearch').exists()
    assert not (sem_root / f'shards/{s1}.sqlite3').exists()
    assert unowned_pending.is_file() and unowned_pending.read_bytes() == b'unowned-pending-file'
    unowned_pending.unlink()

    # Meanwhile an interrupted build journal (scope='all') still cleans its owned .pending.usearch even across retry.
    interrupted_sid = 'semshard_' + '9' * 20
    begin_operation(sem_root, 'shard', interrupted_sid, action='build')
    owned_pending = sem_root / 'shards' / f'{interrupted_sid}.pending.usearch'
    owned_db = sem_root / 'shards' / f'{interrupted_sid}.sqlite3'
    owned_pending.write_bytes(b'owned-pending')
    owned_db.write_bytes(b'owned-db')
    orig_unlink = Path.unlink

    def crash_on_pending(path_self, *args, **kwargs):
        if path_self == owned_pending:
            raise OSError('Simulated crash deleting build pending file')
        return orig_unlink(path_self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, 'unlink', crash_on_pending)
        with pytest.raises(OSError, match='Simulated crash'):
            prune_semantic_state(lib, apply=True)
    assert owned_pending.is_file()
    retried = prune_semantic_state(lib, apply=True)
    assert retried['applied'] is True
    assert not owned_pending.exists() and not owned_db.exists()


def test_estimate_update_disk_merges_intake_scope_for_resume_and_expansion(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    first = docx(root / 'One' / 'One.docx', [('Heading1', 'One'), 'First synthetic intake volume.'])
    second = docx(root / 'Two' / 'Two.docx', [('Heading1', 'Two'), 'Second synthetic intake volume.'])
    lib = Library(root)
    _enable_openai(lib)
    _install_fake_openai(monkeypatch, lib.state)

    for src in (first, second):
        lib.intake(src.parent)
        for _ in range(30):
            if not intake.run_next(lib):
                break

    cat_files = lib._catalog()['files']
    f1 = next(fid for fid, rec in cat_files.items() if rec['path'] == str(first))
    f2 = next(fid for fid, rec in cat_files.items() if rec['path'] == str(second))
    b1 = {f1: {'sha256': cat_files[f1]['sha256']}}

    # 1. Covered intake resume: merges prior [f1, f2] -> zero peak disk, zero removed works!
    est_resume = sem.estimate_update_disk(lib, allowed_file_ids=[f1], source_bindings=b1)
    assert est_resume['estimated_peak_disk_bytes'] == 0
    assert est_resume['removed_works'] == 0
    assert est_resume['reusable_works'] == 2

    # 2. Same covered files with source_bindings=None -> zero peak disk!
    est_nobind = sem.estimate_update_disk(lib, allowed_file_ids=[f1, f2])
    assert est_nobind['estimated_peak_disk_bytes'] == 0
    assert est_nobind['removed_works'] == 0

    # 3. Adding a 3rd intake file merges prior [f1, f2] -> reuses 2, rebuilds 1, removes 0!
    third = docx(root / 'Three' / 'Three.docx', [('Heading1', 'Three'), 'Third synthetic intake volume.'])
    lib.sync(third.parent, semantic=False)
    cat_files = lib._catalog()['files']
    f3 = next(fid for fid, rec in cat_files.items() if rec['path'] == str(third))
    b3 = {f3: {'sha256': cat_files[f3]['sha256']}}
    est_add = sem.estimate_update_disk(lib, allowed_file_ids=[f3], source_bindings=b3)
    assert est_add['reusable_works'] == 2
    assert est_add['rebuild_works'] == 1
    assert est_add['removed_works'] == 0
    assert est_add['estimated_peak_disk_bytes'] > 0


def test_rollback_rejects_size_mismatched_sqlite_shard(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    lib, paths = _seed_five_books(root)
    _install_fake_openai(monkeypatch, lib.state)
    _enable_openai(lib)

    gen1 = sem.build_index(lib)
    docx(paths['Glasswork Primer'], [('Heading1', 'Kiln Annealing'), 'Updated glasswork chapter for gen2.'])
    lib.sync(semantic=False)
    gen2 = sem.build_index(lib)

    sem_root = sem._root(lib)
    glass_id = next(b['id'] for b in lib.books() if b['title'] == 'Glasswork Primer')
    rollback_db = sem_root / gen1['works'][glass_id]['windows_file']
    saved_bytes = rollback_db.read_bytes()
    # Add an extra table so PRAGMA quick_check, metadata, and windows ordinals still pass,
    # but file byte size no longer matches manifest windows_bytes.
    with open_sqlite(rollback_db) as sdb:
        sdb.execute('CREATE TABLE extra_padding(payload TEXT)')
        sdb.execute('INSERT INTO extra_padding VALUES(?)', ('x' * 8192,))
        sdb.commit()
    try:
        assert rollback_db.lstat().st_size != gen1['works'][glass_id]['windows_bytes']
        with pytest.raises(ValueError, match='size mismatch'):
            sem.rollback_semantic_generation(lib, target_generation=gen1['generation'])
        assert sem._current(lib)['generation'] == gen2['generation']
    finally:
        rollback_db.write_bytes(saved_bytes)


def test_build_index_refuses_symlinked_current_pointer_and_long_single_paragraph_estimate_is_conservative(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    long_text = ' '.join(f'synthetic_term_{i % 300} meridian calibration' for i in range(9500))
    long_book = docx(root / 'LongMono' / 'LongMono.docx', [('Heading1', 'Single Long Chapter'), long_text])
    lib = seed(root, [{'title': 'Long Monograph', 'paths': [long_book]}])
    _install_fake_openai(monkeypatch, lib.state)
    _enable_openai(lib)

    # Pre-build estimate on a long single-paragraph book must conservatively cover actual peak_disk_bytes!
    est = sem.estimate_update_disk(lib, engine='openai')
    built = sem.build_index(lib)
    assert built['windows'] > 40
    assert est['estimated_peak_disk_bytes'] >= built['peak_disk_bytes']

    # Symlinked semantic/current.json must be refused by build_index without altering target.
    sem_root = sem._root(lib)
    outside = tmp_path / 'outside-pointer.json'
    outside.write_text('{"untouched": true}\n')
    pointer = sem_root / 'current.json'
    saved = pointer.read_bytes()
    pointer.unlink()
    pointer.symlink_to(outside)
    try:
        with pytest.raises(ValueError, match='ordinary file'):
            sem.build_index(lib)
        assert pointer.is_symlink()
        assert outside.read_text() == '{"untouched": true}\n'
    finally:
        pointer.unlink()
        pointer.write_bytes(saved)


def test_same_length_damaged_shard_heals_on_build_index_without_repeating_paid_calls(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    lib, _ = _seed_five_books(root)
    calls = _install_fake_openai(monkeypatch, lib.state)
    _enable_openai(lib)

    gen1 = sem.build_index(lib)
    snap1 = _semantic_shard_snapshot(lib)
    sem_root = sem._root(lib)
    damaged_wid = next(iter(gen1['works']))
    win_path = sem_root / gen1['works'][damaged_wid]['windows_file']
    orig_win_st = win_path.lstat()

    # Corrupt SQLite shard in-place keeping the EXACT byte size AND preserving mtime_ns.
    same_len_corrupt = b'SQLite format 3\x00' + b'\x00' * (orig_win_st.st_size - 16)
    assert len(same_len_corrupt) == orig_win_st.st_size
    win_path.write_bytes(same_len_corrupt)
    os.utime(win_path, ns=(orig_win_st.st_atime_ns, orig_win_st.st_mtime_ns))

    calls.clear()
    healed = sem.build_index(lib)
    assert healed['changed'] is True
    assert healed['rebuilt_works'] == 1
    assert healed['reused_works'] == 4
    assert healed['embedded_windows'] == 0
    assert calls == []
    snap2 = _semantic_shard_snapshot(lib)
    for wid, before in snap1.items():
        if wid != damaged_wid:
            assert snap2[wid] == before
        else:
            assert snap2[wid][0] != before[0]

    # Also test same-length USearch header corruption with preserved mtime_ns.
    idx_path = sem_root / healed['works'][damaged_wid]['index_file']
    orig_idx_st = idx_path.lstat()
    idx_path.write_bytes(b'\x00' * orig_idx_st.st_size)
    os.utime(idx_path, ns=(orig_idx_st.st_atime_ns, orig_idx_st.st_mtime_ns))

    healed2 = sem.build_index(lib)
    assert healed2['changed'] is True
    assert healed2['rebuilt_works'] == 1
    assert healed2['reused_works'] == 4
    assert healed2['embedded_windows'] == 0
    assert calls == []
    assert sem.search(lib, 'borosilicate amber furnace', limit=5)


def test_peak_disk_bytes_includes_publication_manifest_and_current_pointer(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    lib, paths = _seed_five_books(root)
    _install_fake_openai(monkeypatch, lib.state)
    _enable_openai(lib)

    gen1 = sem.build_index(lib)
    assert gen1['peak_disk_bytes'] >= gen1['written_bytes']

    # Remove 1 book -> 0 shards rebuilt (max_transient_bytes == 0); publication still writes
    # both generation.json and current.json, so peak_disk_bytes >= 2 * manifest_bytes.
    next(iter(paths.values())).unlink()
    lib.sync(semantic=False)
    gen2 = sem.build_index(lib)
    assert gen2['rebuilt_works'] == 0
    manifest_bytes = (sem._root(lib) / gen2['manifest_file']).stat().st_size
    assert gen2['written_bytes'] == manifest_bytes
    assert gen2['peak_disk_bytes'] >= manifest_bytes * 2


def test_search_rejects_incomplete_windows_ordinal_map_before_charging(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    lib, paths = _seed_five_books(root)
    calls = _install_fake_openai(monkeypatch, lib.state)
    _enable_openai(lib)

    gen1 = sem.build_index(lib)
    sem_root = sem._root(lib)
    wid = next(w for w, e in gen1['works'].items() if e['windows'] >= 2)
    win_path = sem_root / gen1['works'][wid]['windows_file']
    saved = win_path.read_bytes()

    # Delete ordinal 1 while keeping ordinal 0 intact -> must fail BEFORE charging for query!
    with open_sqlite(win_path) as sdb:
        sdb.execute('DELETE FROM windows WHERE ordinal = 1')
        sdb.commit()
    # Keep manifest windows_bytes aligned to ensure ordinal-map validation catches it (not size check).
    cur = json.loads((sem_root / 'current.json').read_text())
    cur['works'][wid]['windows_bytes'] = win_path.stat().st_size
    atomic_json(sem_root / 'current.json', cur)
    calls.clear()
    try:
        with pytest.raises(ValueError, match='does not match'):
            sem.search(lib, 'uncached query hitting missing ordinal 1')
        assert calls == []
    finally:
        win_path.write_bytes(saved)
        atomic_json(sem_root / 'current.json', gen1)

    # Empty generation (0 books) still returns [] with zero paid calls.
    for p in paths.values():
        p.unlink()
    lib.sync(semantic=False)
    empty_gen = sem.build_index(lib)
    assert empty_gen['windows'] == 0
    calls.clear()
    assert sem.search(lib, 'uncached query on empty generation') == []
    assert calls == []


def test_symlinked_semantic_root_and_writer_lock_rejected_before_locking(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    lib, _ = _seed_five_books(root)
    _install_fake_openai(monkeypatch, lib.state)
    _enable_openai(lib)

    gen1 = sem.build_index(lib)
    lib.annotate(lib.books()[0]['id'], {'field': 'notes', 'value': 'v2', 'evidence': 'test', 'origin': 'user', 'status': 'confirmed'})
    lib.sync(semantic=False)
    sem.build_index(lib)
    sem_root = sem._root(lib)

    # 1. Symlinked writer.lock inside semantic/ is refused without touching external target.
    outside_lock = tmp_path / 'outside-lock.txt'
    outside_lock.write_text('untouched-lock')
    lock_path = sem_root / 'writer.lock'
    lock_path.unlink(missing_ok=True)
    lock_path.symlink_to(outside_lock)
    try:
        with pytest.raises(ValueError, match='ordinary file'):
            sem.rollback_semantic_generation(lib)
        assert outside_lock.read_text() == 'untouched-lock'
    finally:
        lock_path.unlink()

    # 2. Symlinked semantic/ directory is refused BEFORE writer(root) creates any lock outside!
    outside_dir = tmp_path / 'outside-semantic-dir'
    outside_dir.mkdir()
    backup_dir = tmp_path / 'backup-semantic-dir'
    shutil.move(str(sem_root), str(backup_dir))
    sem_root.symlink_to(outside_dir)
    try:
        with pytest.raises(ValueError, match='ordinary directory'):
            sem.rollback_semantic_generation(lib)
        assert not (outside_dir / 'writer.lock').exists()
        assert list(outside_dir.iterdir()) == []
    finally:
        sem_root.unlink()
        shutil.move(str(backup_dir), str(sem_root))
    assert sem._current(lib)['generation'] != gen1['generation']


def test_rollback_rejects_engine_mismatch_automatically_and_explicitly(tmp_path, monkeypatch):
    from test_semantic_library import REV, Tokenizer, approve

    root = tmp_path / 'books'
    lib, _ = _seed_five_books(root)
    tokenizer = Tokenizer()
    monkeypatch.setattr(provider, 'local_model', lambda: SimpleNamespace(tokenizer=tokenizer))
    monkeypatch.setattr(provider, 'local_revision', lambda: REV)
    monkeypatch.setattr(provider, 'embed_local', lambda texts, kind='passage': np.vstack([_dense_vector(t, 384) for t in texts]))
    approve(lib, 'local')

    local_gen = sem.build_index(lib)
    assert local_gen['engine'] == 'local'

    # Switch approved engine to openai and publish an openai generation (whose previous_generation is local_gen).
    _install_fake_openai(monkeypatch, lib.state)
    _enable_openai(lib)
    openai_gen = sem.build_index(lib)
    assert openai_gen['engine'] == 'openai'
    assert openai_gen['previous_generation'] == local_gen['generation']

    cfg_before = read_json(lib.state / 'config.json')
    # Automatic rollback must NOT silently fall back to the wrong-engine local generation.
    with pytest.raises(ValueError, match='No retained rollback semantic generation'):
        sem.rollback_semantic_generation(lib)
    # Explicit rollback to wrong-engine target is rejected without mutating config.json or current.json.
    with pytest.raises(ValueError, match='does not match approved engine'):
        sem.rollback_semantic_generation(lib, target_generation=local_gen['generation'])
    assert sem._current(lib)['generation'] == openai_gen['generation']
    assert read_json(lib.state / 'config.json')['semantic']['engine'] == cfg_before['semantic']['engine'] == 'openai'


def test_reclaimable_bytes_counts_hardlinked_inodes_only_when_all_links_removed(tmp_path, monkeypatch):
    from book_library.semantic_retention import _plan, begin_operation

    root = tmp_path / 'books'
    lib, _ = _seed_five_books(root)
    _install_fake_openai(monkeypatch, lib.state)
    _enable_openai(lib)
    sem.build_index(lib)
    sem_root = sem._root(lib)
    shards_dir = sem_root / 'shards'

    # Case 1: obsolete journaled shard file with an external hardlink (st_nlink == 2, only 1 link removed).
    sid_ext = 'semshard_11111111111111111111'
    orphan_ext = shards_dir / f'{sid_ext}.pending.usearch'
    orphan_ext.write_bytes(b'x' * 65536)
    external_link = tmp_path / 'external-hardlink.usearch'
    os.link(orphan_ext, external_link)
    begin_operation(sem_root, 'shard', sid_ext, action='build')

    plan_ext = _plan(lib)
    assert plan_ext['reclaimable_bytes'] == 0

    # Case 2: two obsolete journaled files sharing one inode (st_nlink == 2, BOTH links removed -> counted once!).
    external_link.unlink()
    sid_pair = 'semshard_22222222222222222222'
    orphan_pair = shards_dir / f'{sid_pair}.pending.usearch'
    os.link(orphan_ext, orphan_pair)
    begin_operation(sem_root, 'shard', sid_pair, action='build')
    expected_alloc = orphan_ext.lstat().st_blocks * 512
    assert expected_alloc > 0
    assert orphan_ext.lstat().st_nlink == 2

    plan_pair = _plan(lib)
    assert plan_pair['reclaimable_bytes'] == expected_alloc


def test_storage_reports_deferred_disk_estimate_without_losing_compaction_result(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    lib, _ = _seed_five_books(root)
    _install_fake_openai(monkeypatch, lib.state)
    _enable_openai(lib)
    sem.build_index(lib)
    sem.build_index(lib, force=True)

    def broken_estimate(_lib, **_kwargs):
        raise OSError('Simulated disk estimate failure')

    monkeypatch.setattr(sem, 'estimate_update_disk', broken_estimate)

    report = storage(lib)
    assert 'disk_estimate_deferred' in report['semantic']
    assert 'OSError' in report['semantic']['disk_estimate_deferred']
    assert 'estimated_peak_disk_bytes' not in report['semantic']

    compacted = storage(lib, compact=True)
    assert compacted['semantic']['applied'] is True
    assert 'disk_estimate_deferred' in compacted['semantic']
    assert 'OSError' in compacted['semantic']['disk_estimate_deferred']


def test_damaged_shard_still_recovers_openai_initial_complete_on_build_and_rollback(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    first = docx(root / 'First' / 'First.docx', [('Heading1', 'One'), 'First synthetic copper chronicle.'])
    docx(root / 'Second' / 'Second.docx', [('Heading1', 'Two'), 'Second synthetic amber ledger.'])
    lib = Library(root)
    _enable_openai(lib)
    calls = _install_fake_openai(monkeypatch, lib.state)

    # 1. Intake build for First only (does not complete initial scope).
    lib.intake(first.parent)
    for _ in range(30):
        if not intake.run_next(lib):
            break
    gen_intake = sem._current(lib)
    assert not read_json(lib.state / 'config.json')['semantic'].get('openai_initial_complete')

    # 2. Whole-library initial build completes, then simulate lost flag AND damaged shard payload
    # on a work exclusive to gen_whole (not shared with gen_intake).
    lib.sync(semantic=False)
    gen_whole = sem.build_index(lib)
    assert gen_whole['budget_scope'] == 'initial' and gen_whole['initial_build_completed'] is True
    sem_root = sem._root(lib)
    damaged_wid = next(w for w in gen_whole['works'] if w not in gen_intake['works'])
    win_path = sem_root / gen_whole['works'][damaged_wid]['windows_file']
    orig_win = win_path.read_bytes()
    orig_st = win_path.lstat()

    cfg = read_json(lib.state / 'config.json')
    cfg['semantic'].pop('openai_initial_complete', None)
    atomic_json(lib.state / 'config.json', cfg)
    win_path.write_bytes(b'SQLite format 3\x00' + b'\x00' * (len(orig_win) - 16))
    os.utime(win_path, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))

    # Rollback MUST still restore openai_initial_complete from the committed manifest despite shard damage.
    rolled = sem.rollback_semantic_generation(lib, target_generation=gen_intake['generation'])
    assert rolled['generation'] == gen_intake['generation']
    assert read_json(lib.state / 'config.json')['semantic'].get('openai_initial_complete') is True

    # 3. Also verify _build_settings during build_index recovers openai_initial_complete despite shard damage!
    atomic_json(sem_root / 'current.json', gen_whole)
    cfg = read_json(lib.state / 'config.json')
    cfg['semantic'].pop('openai_initial_complete', None)
    atomic_json(lib.state / 'config.json', cfg)
    calls.clear()
    healed = sem.build_index(lib)
    assert healed['changed'] is True
    assert healed['budget_scope'] == 'monthly'
    assert read_json(lib.state / 'config.json')['semantic'].get('openai_initial_complete') is True
    assert healed['embedded_windows'] == 0 and calls == []

    # 4. Corrupt SQLite on the retained rollback target (gen_whole) raises a clean ValueError
    # rather than leaking raw sqlite3.DatabaseError.
    with pytest.raises(ValueError, match='failed integrity check'):
        sem.rollback_semantic_generation(lib, target_generation=gen_whole['generation'])


def test_estimate_update_disk_counts_empty_work_authorized_files(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    p_normal = docx(root / 'Normal' / 'Normal.docx', [('Heading1', 'One'), 'Substantive botanical field notes.'])
    p_empty = docx(root / 'Blank' / 'Blank.docx', [])
    lib = seed(root, [
        {'title': 'Normal Volume', 'paths': [p_normal]},
        {'title': 'Blank Volume', 'paths': [p_empty]},
    ])
    _install_fake_openai(monkeypatch, lib.state)
    _enable_openai(lib)

    cat = lib._catalog()
    normal_fid = next(fid for fid, rec in cat['files'].items() if rec['path'].endswith('Normal.docx'))
    empty_fid = next(fid for fid, rec in cat['files'].items() if rec['path'].endswith('Blank.docx'))
    assert cat['files'][empty_fid]['state'] == 'ready' and cat['files'][empty_fid]['available']

    # Before building, compare whole-library vs normal-only authorization (identical shards,
    # differing only in the extra empty-work authorized_files binding).
    est_all = sem.estimate_update_disk(lib)
    est_normal_only = sem.estimate_update_disk(
        lib,
        allowed_file_ids=[normal_fid],
        source_bindings={normal_fid: {'sha256': cat['files'][normal_fid]['sha256']}},
    )
    assert est_all['rebuild_works'] == est_normal_only['rebuild_works'] == 1
    assert est_all['estimated_written_bytes'] > est_normal_only['estimated_written_bytes']

    # Also verify after building (with a non-semantic notes edit so an update is planned)
    # that removing the empty file reduces the planned manifest estimate.
    sem.build_index(lib)
    annotate(lib, lib.books()[0]['id'], 'Manifest update check.', field='notes')
    lib.sync(semantic=False)
    est_with_empty = sem.estimate_update_disk(lib)
    p_empty.unlink()
    lib.sync(semantic=False)
    est_without_empty = sem.estimate_update_disk(lib)
    assert est_with_empty['reusable_works'] == est_without_empty['reusable_works'] == 1
    assert est_with_empty['estimated_written_bytes'] > est_without_empty['estimated_written_bytes']


def test_search_rejects_mismatched_shard_id_and_work_id_metadata_before_charging(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    lib, paths = _seed_five_books(root)
    calls = _install_fake_openai(monkeypatch, lib.state)
    _enable_openai(lib)

    gen1 = sem.build_index(lib)
    sem_root = sem._root(lib)
    wid = next(iter(gen1['works']))
    win_path = sem_root / gen1['works'][wid]['windows_file']
    saved = win_path.read_bytes()

    for bad_key, bad_value in (('shard_id', 'semshard_deadbeefdeadbeef0000'), ('work_id', 'work_wrong_identity')):
        with open_sqlite(win_path) as sdb:
            sdb.execute('UPDATE metadata SET value=? WHERE key=?', (bad_value, bad_key))
            sdb.commit()
        cur = json.loads((sem_root / 'current.json').read_text())
        cur['works'][wid]['windows_bytes'] = win_path.stat().st_size
        atomic_json(sem_root / 'current.json', cur)
        calls.clear()
        try:
            with pytest.raises(ValueError, match='does not match'):
                sem.search(lib, f'uncached query hitting bad {bad_key}')
            assert calls == []
        finally:
            win_path.write_bytes(saved)
            atomic_json(sem_root / 'current.json', gen1)

    # Empty generation preserves early no-charge return.
    for p in paths.values():
        p.unlink()
    lib.sync(semantic=False)
    empty_gen = sem.build_index(lib)
    assert empty_gen['windows'] == 0
    calls.clear()
    assert sem.search(lib, 'uncached query on empty generation') == []
    assert calls == []


def test_forged_current_pointer_initial_flag_rejected_when_committed_manifest_is_intake(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    first = docx(root / 'First' / 'First.docx', [('Heading1', 'One'), 'First synthetic copper chronicle.'])
    docx(root / 'Second' / 'Second.docx', [('Heading1', 'Two'), 'Second synthetic amber ledger.'])
    lib = Library(root)
    _enable_openai(lib)
    _install_fake_openai(monkeypatch, lib.state)

    # Publish an intake-only generation (committed generation.json has initial_build_completed=False).
    lib.intake(first.parent)
    for _ in range(30):
        if not intake.run_next(lib):
            break
    gen_intake = sem._current(lib)
    assert gen_intake['source_scope'] == 'intake'
    assert gen_intake['initial_build_completed'] is False
    assert not read_json(lib.state / 'config.json')['semantic'].get('openai_initial_complete')

    # Forge initial_build_completed=True ONLY in current.json (committed generation.json stays honest).
    sem_root = sem._root(lib)
    forged_pointer = {**gen_intake, 'initial_build_completed': True}
    atomic_json(sem_root / 'current.json', forged_pointer)

    assert sem._generation_manifest_committed(sem_root, forged_pointer, require_openai_initial_complete=True) is False
    # _build_settings must NOT trust the forged pointer flag!
    lib.sync(semantic=False)
    built = sem.build_index(lib)
    assert built['budget_scope'] == 'initial'

    # Also verify rollback ignores a forged pointer flag on the outgoing generation.
    cfg = read_json(lib.state / 'config.json')
    cfg['semantic'].pop('openai_initial_complete', None)
    atomic_json(lib.state / 'config.json', cfg)
    atomic_json(sem_root / 'current.json', forged_pointer)
    # Build a clean second intake generation to have a valid rollback target, then roll back from forged pointer.
    rolled = sem.rollback_semantic_generation(lib, target_generation=built['generation'])
    assert rolled['generation'] == built['generation']
    assert not read_json(lib.state / 'config.json')['semantic'].get('openai_initial_complete')


def test_backup_restored_mtime_changed_shard_passes_both_rollback_and_readiness(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    lib, _ = _seed_five_books(root)
    calls = _install_fake_openai(monkeypatch, lib.state)
    _enable_openai(lib)

    gen1 = sem.build_index(lib)
    gen2 = sem.build_index(lib, force=True)
    assert gen2['generation'] != gen1['generation']

    # Shift mtime_ns on every gen1 shard (simulating backup/restore without changing content or size).
    sem_root = sem._root(lib)
    for entry in gen1['works'].values():
        for key in ('index_file', 'windows_file'):
            p = sem_root / entry[key]
            st = p.lstat()
            os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))

    # Rollback, readiness, status, and reuse MUST all agree that the intact mtime-shifted shards are healthy!
    rolled = sem.rollback_semantic_generation(lib, target_generation=gen1['generation'])
    assert rolled['generation'] == gen1['generation']
    assert sem._generation_ready(sem_root, rolled) is True
    assert sem.status(lib)['state'] == 'ready'
    calls.clear()
    noop_build = sem.build_index(lib)
    assert noop_build['changed'] is False
    assert noop_build['reused_works'] == 5
    annotate(lib, lib.books()[0]['id'], 'Notes edit checking reuse after mtime shift.', field='notes')
    lib.sync(semantic=False)
    reused_build = sem.build_index(lib)
    assert reused_build['reused_works'] == 5
    assert reused_build['rebuilt_works'] == 0
    assert calls == []


def test_swapped_same_size_usearch_shard_rejected_across_search_readiness_reuse_and_rollback(tmp_path, monkeypatch):
    from book_library.disk_guard import disk_space_report

    root = tmp_path / 'books'
    p_alpha = docx(
        root / 'Alpha' / 'Alpha.docx',
        [('Heading1', 'Glass'), 'Borosilicate furnace glasswork cools inside annealed kiln chambers.'],
    )
    p_beta = docx(
        root / 'Beta' / 'Beta.docx',
        [('Heading1', 'Harbor'), 'Granite breakwater stones shelter coastal lighthouses during winter tides.'],
    )
    lib = seed(root, [
        {'title': 'Alpha Treatise', 'paths': [p_alpha]},
        {'title': 'Beta Treatise', 'paths': [p_beta]},
    ])
    calls = _install_fake_openai(monkeypatch, lib.state)
    _enable_openai(lib)

    gen1 = sem.build_index(lib)
    sem_root = sem._root(lib)
    alpha_wid, beta_wid = sorted(gen1['works'])
    alpha_entry = gen1['works'][alpha_wid]
    beta_entry = gen1['works'][beta_wid]
    alpha_idx = sem_root / alpha_entry['index_file']
    beta_idx = sem_root / beta_entry['index_file']
    alpha_bytes = alpha_idx.read_bytes()
    beta_bytes = beta_idx.read_bytes()

    # Identical 1-window shards produce identical .usearch byte length, dims, and count_present,
    # but distinct SHA-256 content hashes.
    assert len(alpha_bytes) == len(beta_bytes)
    assert alpha_entry['index_sha256'] != beta_entry['index_sha256']
    assert alpha_entry['index_sha256'] == hashlib.sha256(alpha_bytes).hexdigest()

    healthy_peak = disk_space_report(lib)['estimates']['semantic_peak_bytes']

    # Swap Beta's valid .usearch file into Alpha's path (keeping exact size & mtime_ns!).
    orig_st = alpha_idx.lstat()
    alpha_idx.write_bytes(beta_bytes)
    os.utime(alpha_idx, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))

    # 1. Search rejects swapped .usearch BEFORE spending a paid query call!
    calls.clear()
    with pytest.raises(ValueError, match='does not match'):
        sem.search(lib, 'brand new uncached query against swapped shard')
    assert calls == []

    # 2. Readiness rejects swapped .usearch and disk_guard budgets Alpha's replacement (not reusing Alpha).
    assert sem._generation_ready(sem_root, gen1) is False
    swapped_peak = disk_space_report(lib)['estimates']['semantic_peak_bytes']
    assert swapped_peak > healthy_peak

    # 3. build_index refuses to reuse Alpha's swapped shard and self-heals ONLY Alpha from cache (0 API calls).
    healed = sem.build_index(lib)
    assert healed['changed'] is True
    assert healed['rebuilt_works'] == 1
    assert healed['reused_works'] == 1
    assert healed['embedded_windows'] == 0
    assert calls == []
    assert healed['works'][beta_wid]['shard_id'] == beta_entry['shard_id']
    assert healed['works'][alpha_wid]['shard_id'] != alpha_entry['shard_id']

    # 4. Rollback to gen1 (which still references the swapped alpha_idx) rejects on index checksum mismatch
    # and leaves the healed generation active!
    with pytest.raises(ValueError, match='index checksum mismatch'):
        sem.rollback_semantic_generation(lib, target_generation=gen1['generation'])
    assert sem._current(lib)['generation'] == healed['generation']

    # 5. Restoring Alpha's original bytes with a shifted mtime_ns passes rollback, readiness, search, and reuse!
    alpha_idx.write_bytes(alpha_bytes)
    os.utime(alpha_idx, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns + 5_000_000_000))
    rolled = sem.rollback_semantic_generation(lib, target_generation=gen1['generation'])
    assert rolled['generation'] == gen1['generation']
    assert sem._generation_ready(sem_root, rolled) is True
    assert sem.search(lib, 'borosilicate furnace glasswork', limit=2)
    assert sem.build_index(lib)['changed'] is False


def test_abandoned_operation_staging_file_does_not_block_retry_and_compacts_cleanly(tmp_path, monkeypatch):
    from book_library.disk_guard import check_build_space, disk_space_report
    from book_library.semantic_retention import _STAGING_DIR_NAME, _operations, begin_operation

    root = tmp_path / 'books'
    lib, _ = _seed_five_books(root)
    calls = _install_fake_openai(monkeypatch, lib.state)
    _enable_openai(lib)

    gen1 = sem.build_index(lib)
    sem_root = sem._root(lib)
    staging_dir = sem_root / _STAGING_DIR_NAME
    assert staging_dir.is_dir()

    # Leave an abandoned pre-rename staging file in .operations-staging/ (simulating crash mid-begin_operation).
    abandoned = staging_dir / f".shard-semshard_{'a' * 20}.json.abandoned"
    abandoned.write_text('{partial-write')
    assert abandoned.is_file()

    # Abandoned staging file must NOT block _operations, disk_space_report, or build retries!
    ops, skipped = _operations(sem_root)
    assert ops == {} and skipped == []
    rep = disk_space_report(lib)
    assert rep['estimates']['semantic_peak_bytes'] is not None
    assert check_build_space(lib, 'semantic')['fits'] is True

    calls.clear()
    retried = sem.build_index(lib, force=True)
    assert retried['changed'] is True
    assert retried['embedded_windows'] == 0
    assert calls == []  # Vector cache preserved; zero repeat paid calls!
    assert str(abandoned) in retried['retention']['removed_paths']
    assert not abandoned.exists()

    # Standalone compaction cleans up a newly abandoned staging file while preserving foreign ordinary files.
    abandoned2 = staging_dir / f".shard-semshard_{'b' * 20}.json.abandoned2"
    abandoned2.write_text('{partial-write-2')
    foreign = staging_dir / 'user-notes.txt'
    foreign.write_text('keep me')
    compacted = prune_semantic_state(lib, apply=True)
    assert compacted['applied'] is True
    assert str(abandoned2) in compacted['removed_paths']
    assert not abandoned2.exists()
    assert str(foreign) in compacted['skipped_paths']
    assert foreign.exists()
    foreign.unlink()

    # A symlinked file INSIDE .operations-staging/ MUST fail closed everywhere!
    outside = tmp_path / 'outside-staging'
    outside.mkdir()
    outside_secret = outside / 'secret.txt'
    outside_secret.write_text('outside')
    bad_link = staging_dir / f".shard-semshard_{'c' * 20}.json.link"
    bad_link.symlink_to(outside_secret)
    try:
        with pytest.raises(ValueError, match='ordinary files'):
            _operations(sem_root)
        with pytest.raises(ValueError, match='ordinary files'):
            begin_operation(sem_root, 'shard', 'semshard_' + 'd' * 20)
        rep_link = disk_space_report(lib)
        assert rep_link['estimates']['semantic_peak_bytes'] is None
        with pytest.raises(ValueError, match='operation journals'):
            check_build_space(lib, 'semantic')
        with pytest.raises(ValueError, match='operation journals'):
            sem.build_index(lib, force=True)
        with pytest.raises(ValueError, match='ordinary files'):
            prune_semantic_state(lib, apply=True)
    finally:
        bad_link.unlink()

    # Replacing .operations-staging with a symlink MUST fail closed everywhere!
    shutil.rmtree(staging_dir)
    staging_dir.symlink_to(outside)
    try:
        with pytest.raises(ValueError, match='ordinary directory'):
            _operations(sem_root)
        with pytest.raises(ValueError, match='ordinary directory'):
            begin_operation(sem_root, 'shard', 'semshard_' + 'b' * 20)
        rep_sym = disk_space_report(lib)
        assert rep_sym['estimates']['semantic_peak_bytes'] is None
        with pytest.raises(ValueError, match='operation journals'):
            check_build_space(lib, 'semantic')
        with pytest.raises(ValueError, match='operation journals'):
            sem.build_index(lib, force=True)
        with pytest.raises(ValueError, match='ordinary directory'):
            prune_semantic_state(lib, apply=True)
        assert sorted(p.name for p in outside.iterdir()) == ['secret.txt']
    finally:
        staging_dir.unlink()


def test_verified_sha256_cache_reuses_settled_digests_and_rehashes_same_size_mtime_swap(tmp_path, monkeypatch):
    import time as _time

    root = tmp_path / 'books'
    p_alpha = docx(
        root / 'Alpha' / 'Alpha.docx',
        [('Heading1', 'Glass'), 'Borosilicate furnace glasswork cools inside annealed kiln chambers.'],
    )
    p_beta = docx(
        root / 'Beta' / 'Beta.docx',
        [('Heading1', 'Harbor'), 'Granite breakwater stones shelter coastal lighthouses during winter tides.'],
    )
    lib = seed(root, [
        {'title': 'Alpha Treatise', 'paths': [p_alpha]},
        {'title': 'Beta Treatise', 'paths': [p_beta]},
    ])
    calls = _install_fake_openai(monkeypatch, lib.state)
    _enable_openai(lib)

    gen1 = sem.build_index(lib)
    sem_root = sem._root(lib)
    alpha_wid, beta_wid = sorted(gen1['works'])
    alpha_idx = sem_root / gen1['works'][alpha_wid]['index_file']
    beta_idx = sem_root / gen1['works'][beta_wid]['index_file']
    beta_bytes = beta_idx.read_bytes()
    assert alpha_idx.stat().st_size == len(beta_bytes)

    # Direct security invariants on _verified_file_sha256 / _file_sha256:
    # refuse symlinks (no target caching under symlink lstat) and refuse FIFOs without blocking.
    sym_idx = tmp_path / 'sym-shard.usearch'
    sym_idx.symlink_to(alpha_idx)
    try:
        with pytest.raises(ValueError, match='ordinary file'):
            sem._verified_file_sha256(sym_idx)
        with pytest.raises(ValueError, match='ordinary file'):
            sem._file_sha256(sym_idx)
    finally:
        sym_idx.unlink()

    if hasattr(os, 'mkfifo'):
        fifo_idx = tmp_path / 'fifo-shard.usearch'
        os.mkfifo(fifo_idx)
        try:
            with pytest.raises(ValueError, match='ordinary file'):
                sem._verified_file_sha256(fifo_idx)
            with pytest.raises(ValueError, match='ordinary file'):
                sem._file_sha256(fifo_idx)
        finally:
            fifo_idx.unlink()

    with sem._SHA256_CACHE_LOCK:
        sem._SHA256_CACHE.clear()

    real_stream = sem._stream_sha256_fd
    hash_reads: list[tuple[int, int]] = []

    def spy_stream(fd: int) -> str:
        st = os.fstat(fd)
        hash_reads.append((st.st_dev, st.st_ino))
        return real_stream(fd)

    monkeypatch.setattr(sem, '_stream_sha256_fd', spy_stream)
    real_time_ns = _time.time_ns

    # 1. Fresh (<2s) files MUST NOT populate or hit the cache.
    monkeypatch.setattr(sem.time, 'time_ns', lambda: alpha_idx.lstat().st_ctime_ns + 500_000_000)
    assert sem.search(lib, 'borosilicate furnace glasswork', limit=2)
    assert len(hash_reads) == 2
    hash_reads.clear()
    assert sem.search(lib, 'borosilicate furnace glasswork', limit=2)
    assert len(hash_reads) == 2

    # 2. Negative clock-skew (now_ns < st_ctime_ns) MUST NOT populate or hit the cache.
    hash_reads.clear()
    monkeypatch.setattr(sem.time, 'time_ns', lambda: alpha_idx.lstat().st_ctime_ns - 10_000_000_000)
    assert sem.search(lib, 'borosilicate furnace glasswork', limit=2)
    assert len(hash_reads) == 2

    # 3. Settled (>=2s) files hash once and then reuse verified digests with 0 reads!
    hash_reads.clear()
    monkeypatch.setattr(sem.time, 'time_ns', lambda: real_time_ns() + 5_000_000_000)
    hits1 = sem.search(lib, 'borosilicate furnace glasswork', limit=2)
    assert hits1
    assert len(hash_reads) == 2

    hash_reads.clear()
    hits2 = sem.search(lib, 'borosilicate furnace glasswork', limit=2)
    assert hits2 == hits1
    assert hash_reads == []

    # 4. Restore REAL clock before swapping Beta's bytes into Alpha's .usearch preserving
    # exact st_size AND st_mtime_ns — real racy-clean guard + changed ctime both force rehash!
    monkeypatch.setattr(sem.time, 'time_ns', real_time_ns)
    orig_st = alpha_idx.lstat()
    alpha_idx.write_bytes(beta_bytes)
    os.utime(alpha_idx, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))
    for _ in range(20):
        if alpha_idx.lstat().st_ctime_ns != orig_st.st_ctime_ns:
            break
        _time.sleep(0.01)
        os.utime(alpha_idx, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))
    alpha_ident = (alpha_idx.lstat().st_dev, alpha_idx.lstat().st_ino)

    calls.clear()
    hash_reads.clear()
    with pytest.raises(ValueError, match='does not match'):
        sem.search(lib, 'uncached query detecting same-size mtime swap')
    assert alpha_ident in hash_reads
    assert calls == []

    # 5. Even once settled (+5s post-swap), bumped st_ctime_ns prevents stale pre-swap cache hit!
    monkeypatch.setattr(sem.time, 'time_ns', lambda: real_time_ns() + 5_000_000_000)
    hash_reads.clear()
    with pytest.raises(ValueError, match='does not match'):
        sem.search(lib, 'settled query after same-size mtime swap')
    assert alpha_ident in hash_reads
    assert calls == []


def test_verified_sha256_cache_preserves_hits_across_oversized_generation_scans(tmp_path, monkeypatch):
    import time as _time

    shard_dir = tmp_path / 'shards'
    shard_dir.mkdir()
    cap = 16
    files = []
    for idx in range(cap + 1):
        p = shard_dir / f'semshard_{idx:020x}.usearch'
        p.write_bytes(f'synthetic-shard-payload-{idx}-'.encode('utf-8') * 32)
        files.append(p)

    monkeypatch.setattr(sem, '_SHA256_CACHE_MAX', cap)
    real_time_ns = _time.time_ns
    # Advance clock past the 2 s racy-clean settlement window.
    monkeypatch.setattr(sem.time, 'time_ns', lambda: real_time_ns() + 5_000_000_000)

    with sem._SHA256_CACHE_LOCK:
        sem._SHA256_CACHE.clear()

    real_stream = sem._stream_sha256_fd
    hash_reads: list[tuple[int, int]] = []

    def spy_stream(fd: int) -> str:
        st = os.fstat(fd)
        hash_reads.append((st.st_dev, st.st_ino))
        return real_stream(fd)

    monkeypatch.setattr(sem, '_stream_sha256_fd', spy_stream)
    expected = {p: sem._file_sha256(p) for p in files}
    hash_reads.clear()

    # Pass 1 over cap+1 settled files hashes all cap+1 and keeps cache bounded at cap.
    for p in files:
        assert sem._verified_file_sha256(p) == expected[p]
    assert len(hash_reads) == cap + 1
    assert len(sem._SHA256_CACHE) == cap

    # Repeated full-generation scans in the same order MUST retain most digest hits (pure LRU
    # would suffer cap+1 misses on every single pass).
    for _pass in range(4):
        hash_reads.clear()
        for p in files:
            assert sem._verified_file_sha256(p) == expected[p]
        assert len(hash_reads) <= 4
        assert len(sem._SHA256_CACHE) == cap

    # Working-set turnover: a brand-new generation of cap shards evicts stale entries and
    # converges to 100% cache hits rather than being pinned out by the previous generation.
    new_files = []
    for idx in range(cap):
        p = shard_dir / f'semshard_b{idx:019x}.usearch'
        p.write_bytes(f'replacement-shard-payload-{idx}-'.encode('utf-8') * 32)
        new_files.append(p)
    new_expected = {p: sem._file_sha256(p) for p in new_files}
    for _pass in range(20):
        hash_reads.clear()
        for p in new_files:
            assert sem._verified_file_sha256(p) == new_expected[p]
        if not hash_reads:
            break
    assert hash_reads == []
    assert len(sem._SHA256_CACHE) == cap

    # Modifying a cached file in place (same size, bumped ctime) MUST still rehash and return
    # the updated digest without reusing the stale cached entry.
    target = new_files[0]
    orig_st = target.lstat()
    updated_bytes = b'Z' * orig_st.st_size
    assert updated_bytes != target.read_bytes()
    target.write_bytes(updated_bytes)
    os.utime(target, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))
    for _ in range(20):
        if target.lstat().st_ctime_ns != orig_st.st_ctime_ns:
            break
        _time.sleep(0.01)
        os.utime(target, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))
    updated_expected = sem._file_sha256(target)
    assert updated_expected != new_expected[target]
    hash_reads.clear()
    assert sem._verified_file_sha256(target) == updated_expected
    assert (target.lstat().st_dev, target.lstat().st_ino) in hash_reads


def test_estimate_update_disk_budgets_replacement_shard_when_manifest_sizes_omitted(tmp_path, monkeypatch):
    books = tmp_path / 'books'
    alpha_paras: list[str | tuple[str, str]] = []
    beta_paras: list[str | tuple[str, str]] = []
    for idx in range(10):
        alpha_paras.extend([
            ('Heading1', f'Alpha Section {idx}'),
            f'Cedar kiln pottery glaze batch {idx} cools slowly inside the brick vault.',
        ])
        beta_paras.extend([
            ('Heading1', f'Beta Section {idx}'),
            f'Maple timber joinery bench {idx} holds mortise chisels beside planed boards.',
        ])
    alpha_doc = docx(books / 'Alpha' / 'Alpha.docx', alpha_paras)
    beta_doc = docx(books / 'Beta' / 'Beta.docx', beta_paras)
    lib = seed(books, [{'title': 'Alpha Treatise', 'paths': [alpha_doc]}, {'title': 'Beta Treatise', 'paths': [beta_doc]}])
    _enable_openai(lib)
    _install_fake_openai(monkeypatch, lib.state)

    gen1 = sem.build_index(lib)
    sem_root = lib.state / 'semantic'
    alpha_wid, beta_wid = sorted(gen1['works'])
    alpha_entry = gen1['works'][alpha_wid]
    beta_entry = gen1['works'][beta_wid]
    alpha_idx = sem_root / alpha_entry['index_file']
    alpha_win = sem_root / alpha_entry['windows_file']
    idx_size = alpha_idx.stat().st_size
    win_size = alpha_win.stat().st_size
    beta_size = beta_entry['index_bytes'] + beta_entry['windows_bytes']
    saved_idx = alpha_idx.read_bytes()
    saved_win = alpha_win.read_bytes()

    # Strip recorded index_bytes and windows_bytes from Alpha in committed manifest + current pointer
    # so Alpha fails reuse whenever a rebuild runs while same_exact remains True.
    stripped = json.loads((sem_root / 'current.json').read_text())
    stripped['works'][alpha_wid].pop('index_bytes', None)
    stripped['works'][alpha_wid].pop('windows_bytes', None)
    (sem_root / gen1['manifest_file']).write_text(json.dumps(stripped))
    (sem_root / 'current.json').write_text(json.dumps(stripped))

    dims = gen1['config']['dimensions']
    est_windows = alpha_entry['windows']
    generic_idx = est_windows * (int(dims * 4 * 1.35) + 128) + 4096
    generic_win = max(8192, est_windows * 512 + 4096)

    # Case A1: no-op path (intact generation, matching exact_generation) still measures Alpha's shared bytes on disk
    # consistently in BOTH estimate_update_disk AND build_index(changed=False)!
    est_noop = sem.estimate_update_disk(lib)
    assert est_noop['rebuild_works'] == 0
    assert est_noop['shared_bytes'] == idx_size + win_size + beta_size
    build_noop = sem.build_index(lib)
    assert build_noop['changed'] is False
    assert build_noop['shared_bytes'] == idx_size + win_size + beta_size

    # Case A2: forced rebuild with intact on-disk artifacts budgets Alpha from measured/generic sizes (never 0).
    est_force = sem.estimate_update_disk(lib, force=True)
    assert est_force['rebuild_works'] == 2
    assert est_force['estimated_written_bytes'] >= max(idx_size, generic_idx) + max(win_size, generic_win) + beta_size

    # Case A3: disproved positive manifest sizes (index_bytes=1, windows_bytes=1 on larger intact files)
    # MUST NOT budget 2 bytes — both estimate_update_disk and disk_space_report fall back to max(measured, generic).
    from book_library.disk_guard import disk_space_report

    disproved = json.loads((sem_root / 'current.json').read_text())
    disproved['works'][alpha_wid]['index_bytes'] = 1
    disproved['works'][alpha_wid]['windows_bytes'] = 1
    (sem_root / gen1['manifest_file']).write_text(json.dumps(disproved))
    (sem_root / 'current.json').write_text(json.dumps(disproved))
    est_disproved = sem.estimate_update_disk(lib)
    assert est_disproved['rebuild_works'] == 1
    assert est_disproved['reusable_works'] == 1
    assert est_disproved['estimated_written_bytes'] >= max(idx_size, generic_idx) + max(win_size, generic_win)
    assert est_disproved['estimated_peak_disk_bytes'] >= max(idx_size, generic_idx) + max(win_size, generic_win)
    guard_disproved = disk_space_report(lib)['estimates']['semantic_peak_bytes']
    assert guard_disproved >= max(idx_size, generic_idx) + max(win_size, generic_win)

    # Case A4: matching-but-implausible manifest and file size (index_bytes=1 on a 1-byte file)
    # MUST NOT bypass the generic floor in either estimator.
    alpha_idx.write_bytes(b'x')
    try:
        est_implausible = sem.estimate_update_disk(lib)
        assert est_implausible['rebuild_works'] == 1
        assert est_implausible['estimated_written_bytes'] >= generic_idx + max(win_size, generic_win)
        guard_implausible = disk_space_report(lib)['estimates']['semantic_peak_bytes']
        assert guard_implausible >= generic_idx + max(win_size, generic_win)
    finally:
        alpha_idx.write_bytes(saved_idx)

    # Restore omitted-size manifest for Cases B and C.
    (sem_root / gen1['manifest_file']).write_text(json.dumps(stripped))
    (sem_root / 'current.json').write_text(json.dumps(stripped))

    # Case B: on-disk .usearch truncated to 10 bytes -> non-forced repair runs, does NOT trust
    # truncated 10 bytes, and uses the generic index floor while reusing Beta!
    alpha_idx.write_bytes(b'short10byt')
    try:
        est_truncated = sem.estimate_update_disk(lib)
        assert est_truncated['rebuild_works'] == 1
        assert est_truncated['reusable_works'] == 1
        assert est_truncated['estimated_written_bytes'] >= generic_idx + max(win_size, generic_win)
        assert est_truncated['estimated_peak_disk_bytes'] >= generic_idx + max(win_size, generic_win)
    finally:
        alpha_idx.write_bytes(saved_idx)

    # Case C: both on-disk shard files absent -> falls back to generic rebuild estimate (not 0 / 8 KiB)
    # and bounds the actual replacement build.
    alpha_idx.unlink()
    alpha_win.unlink()
    try:
        est_missing = sem.estimate_update_disk(lib)
        assert est_missing['rebuild_works'] == 1
        assert est_missing['reusable_works'] == 1
        assert est_missing['estimated_written_bytes'] >= generic_idx + generic_win
        assert est_missing['estimated_peak_disk_bytes'] >= generic_idx + generic_win
        rebuilt = sem.build_index(lib)
        assert est_missing['estimated_written_bytes'] >= rebuilt['written_bytes']
        assert est_missing['estimated_peak_disk_bytes'] >= rebuilt['peak_disk_bytes']
    finally:
        if not alpha_idx.exists():
            alpha_idx.write_bytes(saved_idx)
        if not alpha_win.exists():
            alpha_win.write_bytes(saved_win)


def test_sharded_planning_and_estimate_stream_without_retaining_window_text(tmp_path, monkeypatch):
    books = tmp_path / 'books'
    shared_para = 'Shared masonry arch geometry repeats identically across companion volumes.'
    alpha_doc = docx(
        books / 'Alpha' / 'Alpha.docx',
        [
            ('Heading1', 'Arch'),
            shared_para,
            ('Heading1', 'Kiln'),
            'Alpha kiln clay composition stays unique to volume one.',
        ],
    )
    beta_doc = docx(
        books / 'Beta' / 'Beta.docx',
        [
            ('Heading1', 'Arch'),
            shared_para,
            ('Heading1', 'Foundry'),
            'Beta bronze foundry alloy stays unique to volume two.',
        ],
    )
    lib = seed(books, [{'title': 'Shared Title', 'paths': [alpha_doc]}, {'title': 'Shared Title', 'paths': [beta_doc]}])
    _enable_openai(lib)
    calls = _install_fake_openai(monkeypatch, lib.state)

    # 1. _plan_sharded_snapshot streams rebuilt windows via callback before loading the next rebuilt work,
    # without retaining window lists in work_plans.
    cfg = sem._build_config('openai', lib)
    cache = sem._cache(sem._root(lib), cfg)
    streamed_count = [0]
    plan_events: list[tuple[str, str]] = []
    real_load = sem._load_eligible_work_passages

    def spy_load(source, is_sharded_exact, cat, wid, allowed):
        plan_events.append(('load', wid))
        return real_load(source, is_sharded_exact, cat, wid, allowed)

    def on_window(row):
        streamed_count[0] += 1
        plan_events.append(('window', row[2]))

    try:
        with monkeypatch.context() as patch:
            patch.setattr(sem, '_load_eligible_work_passages', spy_load)
            meta, plans = sem._plan_sharded_snapshot(
                lib,
                cfg,
                cache,
                on_rebuilt_window=on_window,
            )
    finally:
        cache.close()
    assert len(plans) == 2
    assert all(p['action'] == 'rebuild' for p in plans)
    assert all('windows' not in p for p in plans)
    assert streamed_count[0] == meta['windows'] == 4
    first_wid = plans[0]['work_id']
    second_wid = plans[1]['work_id']
    first_load_idx = plan_events.index(('load', first_wid))
    second_load_idx = plan_events.index(('load', second_wid))
    first_win_idxs = [i for i, ev in enumerate(plan_events) if ev == ('window', first_wid)]
    second_win_idxs = [i for i, ev in enumerate(plan_events) if ev == ('window', second_wid)]
    assert len(first_win_idxs) == plans[0]['windows_count'] == 2
    assert len(second_win_idxs) == plans[1]['windows_count'] == 2
    assert first_load_idx < min(first_win_idxs)
    assert max(first_win_idxs) < second_load_idx < min(second_win_idxs)

    # 2. estimate_index deduplicates identical window text across works via seen_hashes (3 unique out of 4).
    est1 = sem.estimate_index(lib, engine='openai')
    assert est1['windows'] == 4
    assert est1['uncached_unique_windows'] == 3
    assert est1['uncached_tokens'] > 0
    assert calls == []

    # 3. Build generation 1, reusing one pinned exact reader per pass across rebuilt works, then add a 3rd book:
    # estimate_index skips unchanged shards from segmentation.
    loaded_sources: list[object] = []
    real_verified_load = sem._load_verified_rebuilt_work_passages

    def spy_verified_load(l_arg, snap, plan, conf, allowed, *, source=None, cat=None):
        loaded_sources.append(source)
        return real_verified_load(l_arg, snap, plan, conf, allowed, source=source, cat=cat)

    with monkeypatch.context() as patch:
        patch.setattr(sem, '_load_verified_rebuilt_work_passages', spy_verified_load)
        gen1 = sem.build_index(lib)
    assert len(loaded_sources) == 4  # 2 rebuilt works x 2 build passes
    assert all(src is not None for src in loaded_sources)
    assert loaded_sources[0] is loaded_sources[1]  # Phase 2 shares one pinned exact reader
    assert loaded_sources[2] is loaded_sources[3]  # Phase 3 shares one pinned exact reader
    assert loaded_sources[0] is not loaded_sources[2]  # Distinct readers closed between passes
    assert gen1['windows'] == 4
    assert len(calls) == 1
    assert len(calls[0]['texts']) == 3  # deduplicated cross-work!

    gamma_doc = _add_catalog_book(
        books,
        'Gamma Notes',
        'Gamma',
        [('Heading1', 'Stone'), 'Gamma quarry slate cleavage planes are wholly new.'],
    )
    assert gamma_doc.is_file()
    lib.sync(semantic=False)

    segmented_titles: list[str] = []
    real_seg = sem._segment_passage

    def spy_seg(c, conf, tbox, title, heading, text):
        segmented_titles.append(title)
        return real_seg(c, conf, tbox, title, heading, text)

    monkeypatch.setattr(sem, '_segment_passage', spy_seg)
    est2 = sem.estimate_index(lib, engine='openai')
    assert est2['windows'] == 5
    assert est2['uncached_unique_windows'] == 1
    assert segmented_titles == ['Gamma Notes']

    # Incremental build reuses Alpha & Beta shards and builds only Gamma with streaming phases.
    calls.clear()
    gen2 = sem.build_index(lib)
    assert gen2['reused_works'] == 2
    assert gen2['rebuilt_works'] == 1
    assert len(calls) == 1
    assert len(calls[0]['texts']) == 1
    assert sem.search(lib, 'quarry slate cleavage', limit=2)


def test_legacy_intake_estimate_does_not_credit_newly_included_work_files(tmp_path, monkeypatch):
    books = tmp_path / 'books'
    part_a = docx(
        books / 'Compiled' / 'PartA.docx',
        [('Heading1', 'Part A'), 'Part A botanical herbarium monograph covers alpine mosses.'],
    )
    part_b = docx(
        books / 'Compiled' / 'PartB.docx',
        [
            ('Heading1', 'Part B1'),
            'Part B coastal lighthouse optics catalog describes fresnel prism rings.',
            ('Heading1', 'Part B2'),
            'Part B maritime barometer calibration tables track winter storm fronts.',
        ],
    )
    lib = seed(books, [{'title': 'Compiled Volume', 'paths': [part_a, part_b]}])
    _enable_openai(lib)
    _install_fake_openai(monkeypatch, lib.state)

    cat = lib._catalog()
    fid_a = next(fid for fid, rec in cat['files'].items() if rec['path'].endswith('PartA.docx'))
    fid_b = next(fid for fid, rec in cat['files'].items() if rec['path'].endswith('PartB.docx'))
    assert cat['files'][fid_a]['work_id'] == cat['files'][fid_b]['work_id']
    wid = cat['files'][fid_a]['work_id']

    # Build a sharded intake generation for Part A ONLY so Part A's vectors are cached in content.sqlite3,
    # then convert that published generation into a valid legacy monolithic intake generation covering ONLY Part A.
    intake_gen = sem.build_index(lib, allowed_file_ids=[fid_a])
    sem_root = lib.state / 'semantic'
    entry_a = intake_gen['works'][wid]
    legacy_id = 'sem_' + '6' * 20
    legacy_dir = sem_root / 'generations' / legacy_id
    legacy_dir.mkdir(parents=True)
    shutil.copyfile(sem_root / entry_a['index_file'], legacy_dir / 'index.usearch')
    snap_dir = sem_root / 'snapshots'
    snap_dir.mkdir(parents=True, exist_ok=True)
    snap_id = '6' * 64
    shutil.copyfile(sem_root / entry_a['windows_file'], snap_dir / f'{snap_id}.sqlite3')

    legacy_meta = {
        'schema_version': 1,
        'generation': legacy_id,
        'snapshot_id': snap_id,
        'exact_generation': intake_gen['exact_generation'],
        'engine': 'openai',
        'config': intake_gen['config'],
        'index_file': f'generations/{legacy_id}/index.usearch',
        'windows_file': f'snapshots/{snap_id}.sqlite3',
        'windows': entry_a['windows'],
        'work_ids': [wid],
        'coverage_books': 1,
        'allowed_file_ids': [fid_a],
        'files': {fid_a: {'sha256': cat['files'][fid_a]['sha256']}},
        'authorized_files': {fid_a: {'sha256': cat['files'][fid_a]['sha256']}},
        'built_at': intake_gen['built_at'],
    }
    (legacy_dir / 'generation.json').write_text(json.dumps(legacy_meta))
    (sem_root / 'current.json').write_text(json.dumps(legacy_meta))

    # Whole-library estimate expands the work to include uncached Part B -> MUST NOT grant 0 cache growth!
    whole_est = sem.estimate_update_disk(lib)
    assert whole_est['rebuild_works'] == 1
    assert whole_est['estimated_cache_growth_bytes'] > 0

    # Positive control: forced rebuild scoped ONLY to already-covered Part A keeps 0 cache growth.
    same_scope_est = sem.estimate_update_disk(lib, force=True, allowed_file_ids=[fid_a])
    assert same_scope_est['rebuild_works'] == 1
    assert same_scope_est['estimated_cache_growth_bytes'] == 0


def test_build_index_cleans_up_uncommitted_artifacts_and_propagates_error_when_pending_progress_fails(
    tmp_path, monkeypatch
):
    import errno

    books = tmp_path / 'books'
    alpha_doc = docx(
        books / 'Alpha' / 'Alpha.docx',
        [('Heading1', 'One'), 'Alpha limestone quarry strata preserve fossil shells cleanly.'],
    )
    beta_doc = docx(
        books / 'Beta' / 'Beta.docx',
        [('Heading1', 'Two'), 'Beta granite headland beacon guides vessels through coastal fog.'],
    )
    lib = seed(books, [{'title': 'Alpha Book', 'paths': [alpha_doc]}, {'title': 'Beta Book', 'paths': [beta_doc]}])
    _enable_openai(lib)
    _install_fake_openai(monkeypatch, lib.state)

    sem_root = sem._root(lib)
    real_build_shard = sem._build_semantic_shard
    real_progress = sem._progress
    built_shards: list[str] = []
    pending_progress_failed = [False]

    def fail_second_shard(root, shard_id, plan, windows, cache, config):
        if len(built_shards) == 1:
            raise RuntimeError('synthetic shard build failure')
        built_shards.append(shard_id)
        return real_build_shard(root, shard_id, plan, windows, cache, config)

    def fail_pending_progress(l_arg, engine, status, **kwargs):
        if status == 'pending':
            pending_progress_failed[0] = True
            raise OSError(errno.ENOSPC, 'synthetic disk full during pending progress write')
        return real_progress(l_arg, engine, status, **kwargs)

    # 1. Pre-publication build failure: pending progress OSError MUST NOT skip cleanup or mask original error.
    with monkeypatch.context() as patch:
        patch.setattr(sem, '_build_semantic_shard', fail_second_shard)
        patch.setattr(sem, '_progress', fail_pending_progress)
        with pytest.raises(RuntimeError, match='synthetic shard build failure'):
            sem.build_index(lib)

    assert len(built_shards) == 1
    assert pending_progress_failed[0] is True
    assert not (sem_root / 'current.json').exists()
    assert not list((sem_root / 'generations').glob('sem_*'))
    assert not list((sem_root / 'shards').glob(f'{built_shards[0]}*'))
    assert not list((sem_root / 'operations').glob('*.json'))

    # 2. Post-publication failure: published guard preserves active generation and shards even if pending progress fails.
    real_atomic_json = sem.atomic_json
    pending_progress_failed[0] = False

    def fail_after_publish(path, data):
        if path.name == 'semantic.json':
            raise RuntimeError('synthetic post-publish failure')
        return real_atomic_json(path, data)

    with monkeypatch.context() as patch:
        patch.setattr(sem, 'atomic_json', fail_after_publish)
        patch.setattr(sem, '_progress', fail_pending_progress)
        with pytest.raises(RuntimeError, match='synthetic post-publish failure'):
            sem.build_index(lib)

    assert pending_progress_failed[0] is True
    active = json.loads((sem_root / 'current.json').read_text())
    assert (sem_root / active['manifest_file']).is_file()
    for entry in active['works'].values():
        assert (sem_root / entry['index_file']).is_file()
        assert (sem_root / entry['windows_file']).is_file()
    assert sem.search(lib, 'coastal fog', limit=2)


def test_cleanup_uncommitted_build_preserves_error_and_cleans_shards_when_gen_dir_iterdir_fails(
    tmp_path, monkeypatch
):
    import errno

    books = tmp_path / 'books'
    alpha_doc = docx(
        books / 'Alpha' / 'Alpha.docx',
        [('Heading1', 'One'), 'Alpha chalk cliffs erode slowly along northern tidal flats.'],
    )
    beta_doc = docx(
        books / 'Beta' / 'Beta.docx',
        [('Heading1', 'Two'), 'Beta basalt columns rise cleanly beside cold harbor inlets.'],
    )
    lib = seed(books, [{'title': 'Alpha Book', 'paths': [alpha_doc]}, {'title': 'Beta Book', 'paths': [beta_doc]}])
    _enable_openai(lib)
    _install_fake_openai(monkeypatch, lib.state)

    sem_root = sem._root(lib)
    gen_root = sem_root / 'generations'
    real_build_shard = sem._build_semantic_shard
    real_iterdir = Path.iterdir
    built_shards: list[str] = []
    iterdir_fault_injected = [False]

    def fail_second_shard(root, shard_id, plan, windows, cache, config):
        if len(built_shards) == 1:
            raise RuntimeError('synthetic second shard failure')
        built_shards.append(shard_id)
        return real_build_shard(root, shard_id, plan, windows, cache, config)

    def fail_gen_folder_iterdir(self):
        if self.parent == gen_root and self.name.startswith('sem_'):
            iterdir_fault_injected[0] = True
            raise OSError(errno.EACCES, 'synthetic generation folder iterdir failure')
        return real_iterdir(self)

    with monkeypatch.context() as patch:
        patch.setattr(sem, '_build_semantic_shard', fail_second_shard)
        patch.setattr(Path, 'iterdir', fail_gen_folder_iterdir)
        with pytest.raises(RuntimeError, match='synthetic second shard failure'):
            sem.build_index(lib)

    assert len(built_shards) == 1
    assert iterdir_fault_injected[0] is True
    assert not (sem_root / 'current.json').exists()
    # Unlisted generation directory and its journal MUST stay intact for later repair/cleanup.
    remaining_gen_dirs = list(gen_root.glob('sem_*'))
    assert len(remaining_gen_dirs) == 1
    gen_id = remaining_gen_dirs[0].name
    assert (sem_root / 'operations' / f'generation-{gen_id}.json').is_file()
    # Independently tracked 1st shard and its journal MUST still have been cleaned up.
    assert not list((sem_root / 'shards').glob(f'{built_shards[0]}*'))
    assert not (sem_root / 'operations' / f'shard-{built_shards[0]}.json').exists()
    # Pending progress still ran after cleanup rather than being skipped.
    progress = json.loads((sem_root / 'progress.json').read_text())
    assert progress['state'] == 'pending'
    assert 'synthetic second shard failure' in progress['error']


def test_build_index_stops_before_next_rebuilt_shard_when_exact_generation_changes(
    tmp_path, monkeypatch
):
    books = tmp_path / 'books'
    alpha_doc = docx(
        books / 'Alpha' / 'Alpha.docx',
        [('Heading1', 'One'), 'Alpha timber joinery uses mortise pegs across seasoned oak beams.'],
    )
    beta_doc = docx(
        books / 'Beta' / 'Beta.docx',
        [('Heading1', 'Two'), 'Beta stone arches distribute vault thrusts down broad piers.'],
    )
    lib = seed(books, [{'title': 'Alpha Book', 'paths': [alpha_doc]}, {'title': 'Beta Book', 'paths': [beta_doc]}])
    _enable_openai(lib)
    _install_fake_openai(monkeypatch, lib.state)

    sem_root = sem._root(lib)
    real_build_shard = sem._build_semantic_shard
    shards_started: list[str] = []
    exact_changed = [False]

    def build_and_advance_exact(root, shard_id, plan, windows, cache, config):
        shards_started.append(shard_id)
        result = real_build_shard(root, shard_id, plan, windows, cache, config)
        if not exact_changed[0]:
            _add_catalog_book(
                books,
                'Gamma Addendum',
                'Gamma',
                [('Heading1', 'Three'), 'Gamma copper roofing sheets oxidize to pale green patina.'],
            )
            lib.sync(semantic=False)
            exact_changed[0] = True
        return result

    with monkeypatch.context() as patch:
        patch.setattr(sem, '_build_semantic_shard', build_and_advance_exact)
        with pytest.raises(ValueError, match='exact index changed during semantic processing'):
            sem.build_index(lib)

    assert exact_changed[0] is True
    # Phase 3 MUST stop before starting the 2nd rebuilt shard once the active exact generation changed.
    assert len(shards_started) == 1
    assert not (sem_root / 'current.json').exists()
    assert not list((sem_root / 'generations').glob('sem_*'))
    assert not list((sem_root / 'shards').glob(f'{shards_started[0]}*'))
    assert not list((sem_root / 'operations').glob('*.json'))


def test_build_and_cleanup_refuse_symlinked_generations_and_shards_parents(tmp_path, monkeypatch):
    from book_library.semantic_retention import begin_operation

    books = tmp_path / 'books'
    alpha_doc = docx(
        books / 'Alpha' / 'Alpha.docx',
        [('Heading1', 'One'), 'Alpha slate tiles channel rainwater cleanly into cisterns.'],
    )
    lib = seed(books, [{'title': 'Alpha Book', 'paths': [alpha_doc]}])
    _enable_openai(lib)
    calls = _install_fake_openai(monkeypatch, lib.state)

    sem_root = sem._root(lib)
    sem_root.mkdir(parents=True, exist_ok=True)
    outside_gens = tmp_path / 'outside_gens'
    outside_gens.mkdir()
    outside_shards = tmp_path / 'outside_shards'
    outside_shards.mkdir()

    # 1. build_index rejects symlinked generations/ before making any paid requests or writing through the link.
    (sem_root / 'generations').symlink_to(outside_gens)
    with pytest.raises(ValueError, match='Semantic generations require an ordinary directory'):
        sem.build_index(lib)
    assert calls == []
    assert list(outside_gens.iterdir()) == []
    assert not (sem_root / 'operations').exists() or not list((sem_root / 'operations').glob('*.json'))
    (sem_root / 'generations').unlink()

    # 2. build_index rejects symlinked shards/ before making any paid requests or writing through the link.
    (sem_root / 'shards').symlink_to(outside_shards)
    with pytest.raises(ValueError, match='Semantic shards require an ordinary directory'):
        sem.build_index(lib)
    assert calls == []
    assert list(outside_shards.iterdir()) == []
    (sem_root / 'shards').unlink()

    # 3. _cleanup_uncommitted_build skips symlinked generations/ (keeping outside files and generation journal)
    # while still cleaning validated ordinary shards/.
    gen_sym = 'sem_' + 'a' * 20
    shard_ok = 'semshard_' + 'b' * 20
    outside_gen_folder = outside_gens / gen_sym
    outside_gen_folder.mkdir()
    sentinel_gen = outside_gen_folder / 'sentinel.txt'
    sentinel_gen.write_text('do-not-delete')
    (sem_root / 'generations').symlink_to(outside_gens)
    (sem_root / 'shards').mkdir()
    (sem_root / 'shards' / f'{shard_ok}.usearch').write_bytes(b'shard-idx')
    (sem_root / 'shards' / f'{shard_ok}.sqlite3').write_bytes(b'shard-win')
    begin_operation(sem_root, 'generation', gen_sym, snapshot_id='a' * 64, action='build')
    begin_operation(sem_root, 'shard', shard_ok, action='build')

    sem._cleanup_uncommitted_build(sem_root, gen_sym, [shard_ok])

    assert sentinel_gen.is_file() and sentinel_gen.read_text() == 'do-not-delete'
    assert (sem_root / 'operations' / f'generation-{gen_sym}.json').is_file()
    assert not list((sem_root / 'shards').glob(f'{shard_ok}*'))
    assert not (sem_root / 'operations' / f'shard-{shard_ok}.json').exists()
    (sem_root / 'generations').unlink()
    (sem_root / 'operations' / f'generation-{gen_sym}.json').unlink()

    # 4. Symmetric: _cleanup_uncommitted_build skips symlinked shards/ (keeping outside files and shard journal)
    # while still cleaning validated ordinary generations/.
    gen_ok = 'sem_' + 'c' * 20
    shard_sym = 'semshard_' + 'd' * 20
    (sem_root / 'generations').mkdir()
    (sem_root / 'generations' / gen_ok).mkdir()
    (sem_root / 'generations' / gen_ok / '.generation.json.tmp').write_text('{}')
    (sem_root / 'shards').rmdir()
    sentinel_shard = outside_shards / f'{shard_sym}.usearch'
    sentinel_shard.write_bytes(b'keep-outside')
    (sem_root / 'shards').symlink_to(outside_shards)
    begin_operation(sem_root, 'generation', gen_ok, snapshot_id='c' * 64, action='build')
    begin_operation(sem_root, 'shard', shard_sym, action='build')

    sem._cleanup_uncommitted_build(sem_root, gen_ok, [shard_sym])

    assert sentinel_shard.is_file() and sentinel_shard.read_bytes() == b'keep-outside'
    assert (sem_root / 'operations' / f'shard-{shard_sym}.json').is_file()
    assert not (sem_root / 'generations' / gen_ok).exists()
    assert not (sem_root / 'operations' / f'generation-{gen_ok}.json').exists()


def test_cleanup_uncommitted_build_preserves_journal_on_lstat_eio_while_cleaning_other_artifacts(
    tmp_path, monkeypatch
):
    import errno
    import os
    from book_library.semantic_retention import begin_operation

    sem_root = tmp_path / 'semantic'
    gen_dir = sem_root / 'generations'
    shards_dir = sem_root / 'shards'
    gen_dir.mkdir(parents=True)
    shards_dir.mkdir(parents=True)

    # 1. os.lstat EIO on generation folder MUST preserve generation journal (never treat EIO as absent)
    # while still cleaning independently tracked shards.
    gen_eio = 'sem_' + '1' * 20
    shard_ok1 = 'semshard_' + '2' * 20
    gen_folder = gen_dir / gen_eio
    gen_folder.mkdir()
    (gen_folder / 'generation.json').write_text('{}')
    (shards_dir / f'{shard_ok1}.usearch').write_bytes(b'idx1')
    (shards_dir / f'{shard_ok1}.sqlite3').write_bytes(b'win1')
    begin_operation(sem_root, 'generation', gen_eio, snapshot_id='1' * 64, action='build')
    begin_operation(sem_root, 'shard', shard_ok1, action='build')

    real_lstat = os.lstat
    gen_eio_injected = [False]

    def lstat_fail_gen(path, *args, **kwargs):
        if Path(path) == gen_folder:
            gen_eio_injected[0] = True
            raise OSError(errno.EIO, 'synthetic generation folder lstat EIO')
        return real_lstat(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, 'lstat', lstat_fail_gen)
        sem._cleanup_uncommitted_build(sem_root, gen_eio, [shard_ok1])

    assert gen_eio_injected[0] is True
    assert gen_folder.is_dir()
    assert (sem_root / 'operations' / f'generation-{gen_eio}.json').is_file()
    assert not list(shards_dir.glob(f'{shard_ok1}*'))
    assert not (sem_root / 'operations' / f'shard-{shard_ok1}.json').exists()

    # 2. os.lstat EIO on one shard file MUST preserve that shard's journal while still cleaning
    # the validated generation folder and sibling shards.
    gen_ok2 = 'sem_' + '3' * 20
    shard_eio = 'semshard_' + '4' * 20
    shard_ok2 = 'semshard_' + '5' * 20
    gen_folder2 = gen_dir / gen_ok2
    gen_folder2.mkdir()
    (gen_folder2 / 'generation.json').write_text('{}')
    bad_shard_file = shards_dir / f'{shard_eio}.usearch'
    bad_shard_file.write_bytes(b'bad-shard')
    (shards_dir / f'{shard_ok2}.usearch').write_bytes(b'idx2')
    (shards_dir / f'{shard_ok2}.sqlite3').write_bytes(b'win2')
    begin_operation(sem_root, 'generation', gen_ok2, snapshot_id='3' * 64, action='build')
    begin_operation(sem_root, 'shard', shard_eio, action='build')
    begin_operation(sem_root, 'shard', shard_ok2, action='build')

    shard_eio_injected = [False]

    def lstat_fail_shard(path, *args, **kwargs):
        if Path(path) == bad_shard_file:
            shard_eio_injected[0] = True
            raise OSError(errno.EIO, 'synthetic shard file lstat EIO')
        return real_lstat(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, 'lstat', lstat_fail_shard)
        sem._cleanup_uncommitted_build(sem_root, gen_ok2, [shard_eio, shard_ok2])

    assert shard_eio_injected[0] is True
    assert bad_shard_file.is_file()
    assert (sem_root / 'operations' / f'shard-{shard_eio}.json').is_file()
    assert not gen_folder2.exists()
    assert not (sem_root / 'operations' / f'generation-{gen_ok2}.json').exists()
    assert not list(shards_dir.glob(f'{shard_ok2}*'))
    assert not (sem_root / 'operations' / f'shard-{shard_ok2}.json').exists()


def test_cleanup_uncommitted_build_preserves_unrecognized_generation_files_and_cleans_shards(tmp_path):
    from book_library.semantic_retention import begin_operation

    sem_root = tmp_path / 'semantic'
    gen_dir = sem_root / 'generations'
    shards_dir = sem_root / 'shards'
    gen_dir.mkdir(parents=True)
    shards_dir.mkdir(parents=True)

    gen_id = 'sem_' + '7' * 20
    shard_id = 'semshard_' + '8' * 20
    gen_folder = gen_dir / gen_id
    gen_folder.mkdir()
    owned_manifest = gen_folder / 'generation.json'
    owned_tmp = gen_folder / '.generation.json.tmp123'
    operator_notes = gen_folder / 'operator-notes.txt'
    owned_manifest.write_text('{}')
    owned_tmp.write_text('{}')
    operator_notes.write_text('keep-operator-notes')

    pending_idx = shards_dir / f'{shard_id}.pending.usearch'
    pending_win = shards_dir / f'{shard_id}.pending.sqlite3'
    pending_idx.write_bytes(b'pending-idx')
    pending_win.write_bytes(b'pending-win')

    begin_operation(sem_root, 'generation', gen_id, snapshot_id='7' * 64, action='build')
    begin_operation(sem_root, 'shard', shard_id, action='build')

    # Unrecognized operator-notes.txt MUST leave ALL children, the generation folder, and its journal intact,
    # while independent pending shard cleanup still succeeds.
    sem._cleanup_uncommitted_build(sem_root, gen_id, [shard_id])

    assert operator_notes.is_file() and operator_notes.read_text() == 'keep-operator-notes'
    assert owned_manifest.is_file()
    assert owned_tmp.is_file()
    assert gen_folder.is_dir()
    assert (sem_root / 'operations' / f'generation-{gen_id}.json').is_file()
    assert not pending_idx.exists() and not pending_win.exists()
    assert not (sem_root / 'operations' / f'shard-{shard_id}.json').exists()

    # Positive control: once only owned generation artifacts remain, cleanup removes the folder and journal.
    operator_notes.unlink()
    sem._cleanup_uncommitted_build(sem_root, gen_id, [])

    assert not gen_folder.exists()
    assert not (sem_root / 'operations' / f'generation-{gen_id}.json').exists()
