"""Synthetic tests for Ticket 25: modern local embedding candidates, per-work shards, disk guard, and 3-config harness.

All tests use invented sources in tmp_path, fake OpenAI providers, and deterministic
fake local encoders. Zero real library files, zero network calls, zero model weight
downloads, and zero paid API requests ever occur.
"""
from __future__ import annotations

import builtins
import fcntl
import hashlib
import json
from pathlib import Path
import socket
import sys
from types import ModuleType
import urllib.request

import numpy as np
import pytest

from book_library import evaluation as ev
from book_library import evaluation_cli
from book_library import local_embeddings as le
from book_library import semantic as provider
from book_library import semantic_library as sem
from book_library import storage_maintenance
from book_library.cli import main as cli_main, parser, run as cli_run
from test_hybrid_rerank import _synthetic_benchmark_library
from test_service import docx, seed


class FakeLocalEncoder:
    """Deterministic on-device 1024-dim synthetic encoder for offline CI tests (Python 3.12–3.15)."""

    local_only = True
    device = 'cpu-synthetic'

    def __init__(self, spec: le.LocalCandidateSpec, *, quality_profile: str = 'strong') -> None:
        self.spec = spec
        self.candidate_id = spec.id
        self.model_id = spec.model_id
        self.revision = spec.revision
        self.dimensions = spec.dimensions
        self.max_seq_length = spec.max_seq_length
        self.quality_profile = quality_profile
        self.passage_calls: list[list[str]] = []
        self.query_calls: list[list[str]] = []

    def _vectorize(self, texts: list[str], *, is_query: bool) -> np.ndarray:
        vecs = np.zeros((len(texts), self.dimensions), dtype=np.float32)
        for i, raw in enumerate(texts):
            low = raw.lower()
            # Cluster 0: river/water/copper/memory
            if 'copper birds gather beside the river' in low:
                vecs[i, 0] = 0.96 if self.quality_profile == 'strong' else 0.88
                vecs[i, 10] = 0.28 if self.quality_profile == 'strong' else 0.47
            elif 'river songs' in low or 'quiet voices speak of water' in low:
                vecs[i, 0] = 0.92; vecs[i, 10] = 0.39
            elif 'copper lanterns' in low:
                vecs[i, 0] = 0.85; vecs[i, 10] = 0.52
            elif 'copper birds' in low or ('river' in low and 'memory' in low):
                vecs[i, 0] = 0.99; vecs[i, 10] = 0.14
            # Cluster 1: Beatitudes / Matthew 5:3-12
            elif 'matthew 5:3-12' in low and 'peacemaking' in low:
                vecs[i, 1] = 0.97 if self.quality_profile == 'strong' else 0.90
                vecs[i, 11] = 0.24 if self.quality_profile == 'strong' else 0.43
            elif 'sermon echoes' in low or 'prophetic hopes for mercy' in low:
                vecs[i, 1] = 0.93; vecs[i, 11] = 0.36
            elif 'matthew 5:3-12' in low or 'beatitudes' in low:
                vecs[i, 1] = 0.99; vecs[i, 11] = 0.14
            # Cluster 2: liturgy / shared attention
            elif 'repeated liturgy trains shared attention' in low:
                vecs[i, 2] = 0.95; vecs[i, 12] = 0.31
            elif 'embodied practice' in low or 'daily habits, shared meals' in low:
                vecs[i, 2] = 0.91; vecs[i, 12] = 0.41
            elif 'liturgy' in low or 'shared attention' in low:
                vecs[i, 2] = 0.98; vecs[i, 12] = 0.19
            # Cluster 3: grief / sorrow / lament (paraphrased conceptual query)
            elif 'communal lament' in low or 'hold sorrow' in low:
                vecs[i, 3] = 0.99; vecs[i, 13] = 0.10
            elif 'bereavement' in low or 'mourning together' in low:
                vecs[i, 3] = 0.99; vecs[i, 13] = 0.10
            # Cluster 4: Julian of Norwich / hazelnut
            elif 'hazelnut' in low and 'julian of norwich' in low:
                vecs[i, 4] = 0.96 if self.quality_profile == 'strong' else 0.89
                vecs[i, 14] = 0.28 if self.quality_profile == 'strong' else 0.45
            elif 'medieval anchorites' in low or 'pastoral letters of consolation' in low:
                vecs[i, 4] = 0.94; vecs[i, 14] = 0.34
            elif 'julian of norwich' in low:
                vecs[i, 4] = 0.99; vecs[i, 14] = 0.14
            # Cluster 5: watershed / ecology
            elif 'watershed' in low or 'tributaries' in low:
                vecs[i, 5] = 0.99; vecs[i, 15] = 0.10
            # Cluster 6: astronomy / telescopes (incremental 6th book)
            elif 'starlight' in low or 'observatory' in low or 'constellations' in low:
                vecs[i, 7] = 0.99; vecs[i, 17] = 0.10
            else:
                vecs[i, 6] = 1.0
            # Tiny deterministic hash perturbation on unused high slots to avoid exact zero ties
            digest_bytes = hashlib.sha256(low.encode('utf-8')).digest()
            vecs[i, 32] = (digest_bytes[0] / 255.0) * 0.01
            vecs[i, 33] = (digest_bytes[1] / 255.0) * 0.01
        norms = np.linalg.norm(vecs, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        return (vecs / norms).astype(np.float32)

    def encode_passages(self, texts, *, batch_size: int = 32) -> np.ndarray:
        items = list(texts)
        self.passage_calls.append(items)
        return self._vectorize(items, is_query=False)

    def encode_queries(self, queries) -> np.ndarray:
        items = list(queries)
        self.query_calls.append(items)
        return self._vectorize(items, is_query=True)


def _install_socket_guard(monkeypatch):
    """Fail immediately if any code attempts to open an outbound network socket or URL."""
    def forbid_network(*_args, **_kwargs):
        raise AssertionError('Local embedding operation attempted an outbound network call!')

    monkeypatch.setattr(socket, 'socket', forbid_network)
    monkeypatch.setattr(socket, 'create_connection', forbid_network)
    monkeypatch.setattr(urllib.request, 'urlopen', forbid_network)


def _tree_hashes(root: Path) -> dict[str, str]:
    if not root.exists():
        return {}
    out: dict[str, str] = {}
    for path in sorted(root.rglob('*')):
        if path.is_file() and not path.is_symlink():
            out[str(path.relative_to(root))] = hashlib.sha256(path.read_bytes()).hexdigest()
    return out


def test_candidate_registry_provenance_and_validation(tmp_path):
    reg = le.candidate_registry()
    assert reg['schema_version'] == 1
    assert 'M2 Max' in reg['target_hardware']
    ids = [c['id'] for c in reg['candidates']]
    assert ids == ['qwen3-embedding-0.6b', 'arctic-embed-l-v2']

    qwen = le.get_candidate('qwen3-embedding-0.6b')
    assert qwen.model_id == 'Qwen/Qwen3-Embedding-0.6B'
    assert qwen.revision == '97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3'
    assert qwen.license == 'Apache-2.0'
    assert qwen.dimensions == 1024
    assert qwen.max_seq_length == 32768
    assert qwen.trust_remote_code is False
    assert qwen.local_only is True
    assert qwen.gated is False

    arctic = le.get_candidate('arctic-embed-l-v2')
    assert arctic.model_id == 'Snowflake/snowflake-arctic-embed-l-v2.0'
    assert arctic.revision == 'ac6544c8a46e00af67e330e85a9028c66b8cfd9a'
    assert arctic.license == 'Apache-2.0'
    assert arctic.dimensions == 1024
    assert arctic.max_seq_length == 8192
    assert arctic.trust_remote_code is False
    assert arctic.local_only is True

    # CLI candidates listing works cleanly on an uninitialized directory without creating .library.
    cli_out = cli_run(parser().parse_args(['--root', str(tmp_path), 'local-embed', 'candidates', '--json']))
    assert [c['id'] for c in cli_out['candidates']] == ['qwen3-embedding-0.6b', 'arctic-embed-l-v2']
    assert not (tmp_path / '.library').exists()

    # Negative validation: floating revision, trust_remote_code=True, traversal ID, bool dimensions.
    base = qwen.to_dict()
    with pytest.raises(ValueError, match='40–64 hex'):
        le.register_candidate(le.LocalCandidateSpec(**{**qwen.__dict__, 'id': 'bad-rev', 'revision': 'main'}))
    with pytest.raises(ValueError, match='trust_remote_code=False'):
        le.register_candidate(le.LocalCandidateSpec(**{**qwen.__dict__, 'id': 'bad-trc', 'trust_remote_code': True}))
    with pytest.raises(ValueError, match='local_only=True'):
        le.register_candidate(le.LocalCandidateSpec(**{**qwen.__dict__, 'id': 'bad-loc', 'local_only': False}))
    with pytest.raises(ValueError, match='candidate ID'):
        le.get_candidate('../escape')
    with pytest.raises(ValueError, match='dimensions'):
        le.register_candidate(le.LocalCandidateSpec(**{**qwen.__dict__, 'id': 'bad-dim', 'dimensions': True}))  # type: ignore[arg-type]
    with pytest.raises(ValueError, match='cannot be unregistered'):
        le.unregister_candidate('qwen3-embedding-0.6b')
    assert base['revision'] == qwen.revision


def test_explicit_download_required_no_silent_downloads_and_lazy_dep_errors(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    src = docx(root / 'One' / 'One.docx', [('Heading1', 'Chapter 1'), 'Synthetic passage text for download guard.'])
    lib = seed(root, [{'title': 'Book One', 'author': 'A. Author', 'paths': [src]}])

    # 1. Downloading without explicit confirmation fails immediately without touching HF Hub.
    with pytest.raises(ValueError, match='confirm_download=True'):
        le.download_candidate_model('qwen3-embedding-0.6b')

    # 2. Fake huggingface_hub verifies pinned revision, disk guard before network, and zero silent downloads on build.
    hub_calls: list[dict] = []
    cache_dir = tmp_path / 'hf-cache'
    snapshot_dir = cache_dir / 'snapshots' / '97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3'

    fake_hub = ModuleType('huggingface_hub')

    def fake_snapshot_download(**kwargs):
        hub_calls.append(dict(kwargs))
        if kwargs.get('local_files_only'):
            if snapshot_dir.is_dir():
                return str(snapshot_dir)
            raise FileNotFoundError('Not cached locally')
        snapshot_dir.mkdir(parents=True, exist_ok=True)
        return str(snapshot_dir)

    fake_hub.snapshot_download = fake_snapshot_download  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, 'huggingface_hub', fake_hub)
    monkeypatch.setattr(le, '_package_available', lambda name: True)

    # Build BEFORE download fails closed with LocalModelNotDownloadedError, zero writes, zero network calls.
    _install_socket_guard(monkeypatch)
    with pytest.raises(le.LocalModelNotDownloadedError, match='Nothing was downloaded automatically'):
        le.build_local_candidate_index(lib, 'qwen3-embedding-0.6b', cache_dir=cache_dir)
    assert all(call['local_files_only'] is True for call in hub_calls)
    assert not (lib.state / 'semantic' / 'local-candidates').exists()

    # Explicit download checks disk space BEFORE contacting Hub.
    before_calls = len(hub_calls)
    with pytest.raises(le.InsufficientDiskSpace) as exc_info:
        le.download_candidate_model(
            'qwen3-embedding-0.6b',
            confirm_download=True,
            cache_dir=cache_dir,
            free_space=lambda _p: le.DEFAULT_SAFETY_MARGIN_BYTES + 1024,
        )
    assert exc_info.value.shortfall_bytes > 0
    assert 'Nothing was downloaded' in str(exc_info.value)
    assert len(hub_calls) == before_calls  # Hub was never contacted!

    # Explicit confirmed download with sufficient space pins exact 40-hex commit SHA.
    res = le.download_candidate_model(
        'qwen3-embedding-0.6b',
        confirm_download=True,
        cache_dir=cache_dir,
        free_space=lambda _p: 50_000_000_000,
    )
    assert res['downloaded'] is True
    assert res['revision'] == '97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3'
    assert hub_calls[-1]['repo_id'] == 'Qwen/Qwen3-Embedding-0.6B'
    assert hub_calls[-1]['revision'] == '97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3'
    assert hub_calls[-1]['local_files_only'] is False

    # 3. Missing optional ML dependencies raise a clean actionable error while read-only inspection keeps working.
    real_import = builtins.__import__

    def block_ml(name, *args, **kwargs):
        if name in ('sentence_transformers', 'huggingface_hub', 'torch') or name.startswith(('sentence_transformers.', 'huggingface_hub.', 'torch.')):
            raise ImportError(f'Blocked optional ML dep {name}')
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(le, '_package_available', lambda name: False)
    monkeypatch.setattr(builtins, '__import__', block_ml)
    with pytest.raises(le.LocalModelDependencyError, match=r'\.\[local-embeddings\]'):
        le.build_local_candidate_index(lib, 'qwen3-embedding-0.6b')
    with pytest.raises(le.LocalModelDependencyError, match=r'\.\[local-embeddings\]'):
        le.download_candidate_model('qwen3-embedding-0.6b', confirm_download=True)
    # Read-only candidate listing, status, estimate, and storage still work with zero ML packages!
    listed = le.list_candidates(lib)
    assert len(listed) == 2 and all(item['dependency_available'] is False for item in listed)
    est = le.estimate_local_candidate_disk(lib, 'qwen3-embedding-0.6b', free_space=lambda _p: 50_000_000_000)
    assert est['fits'] is True and est['estimated_peak_bytes'] > 0


def test_local_build_and_search_socket_guard_and_paid_cache_untouched(tmp_path, monkeypatch):
    lib, passages, _ = _synthetic_benchmark_library(tmp_path, monkeypatch)

    # Plant synthetic frozen pilot files and a synthetic cost ledger entry to prove
    # both remain untouched byte-for-byte across local candidate builds and queries.
    pilot_dir = lib.state / 'pilot'
    pilot_dir.mkdir(parents=True, exist_ok=True)
    (pilot_dir / 'manifest.json').write_text(json.dumps({'frozen': True, 'sentinel': 'keep'}), encoding='utf-8')
    costs_path = lib.state / 'costs.jsonl'
    if not costs_path.exists():
        costs_path.write_text(json.dumps({'kind': 'synthetic_sentinel', 'tokens': 0}) + '\n', encoding='utf-8')

    # Snapshot every paid OpenAI / pilot / config / cost artifact BEFORE any local candidate work.
    paid_cache_before = _tree_hashes(lib.state / 'semantic' / 'cache')
    sem_current_before = hashlib.sha256((lib.state / 'semantic' / 'current.json').read_bytes()).hexdigest()
    costs_before = hashlib.sha256(costs_path.read_bytes()).hexdigest()
    config_before = hashlib.sha256((lib.state / 'config.json').read_bytes()).hexdigest()
    pilot_before = _tree_hashes(pilot_dir)

    # Forbid ALL network sockets AND all OpenAI provider calls!
    _install_socket_guard(monkeypatch)
    monkeypatch.setattr(provider, 'embed_openai', lambda *a, **kw: pytest.fail('Paid OpenAI called during local candidate run!'))

    qwen_enc = FakeLocalEncoder(le.get_candidate('qwen3-embedding-0.6b'), quality_profile='strong')
    arctic_enc = FakeLocalEncoder(le.get_candidate('arctic-embed-l-v2'), quality_profile='moderate')

    built_qwen = le.build_local_candidate_index(lib, 'qwen3-embedding-0.6b', encoder=qwen_enc)
    built_arctic = le.build_local_candidate_index(lib, 'arctic-embed-l-v2', encoder=arctic_enc)

    for built in (built_qwen, built_arctic):
        assert built['changed'] is True
        assert built['local_only'] is True
        assert built['paid_requests_made'] == 0
        assert built['format'] == le.LOCAL_GENERATION_FORMAT
        assert built['coverage_books'] == 5
        assert built['shard_count'] == 5
        assert built['rebuilt_works'] == 5
        assert built['reused_works'] == 0
        assert built['windows'] > 0
        m = built['metrics']
        assert m['indexing_seconds'] >= 0.0
        assert m['index_size_bytes'] > 0
        assert m['shard_index_bytes'] > 0
        assert m['shard_windows_bytes'] > 0
        assert m['cache_size_bytes'] > 0
        assert m['total_storage_bytes'] >= m['index_size_bytes']
        assert m['peak_rss_bytes'] > 0
        assert m['tracemalloc_peak_bytes'] > 0
        assert m['device'] == 'cpu-synthetic'

    # Query strictly on-device via search_local_candidate and Library.search(local_candidate=..., hybrid=True, rerank=True).
    with le.use_local_encoder('qwen3-embedding-0.6b', qwen_enc):
        hits = le.search_local_candidate(lib, 'bereavement and mourning together', candidate_id='qwen3-embedding-0.6b', limit=5)
        assert hits
        assert hits[0]['passage_id'] == passages['Rhythms of communal lament']['id']
        assert hits[0]['local_only'] is True

        # Second identical query uses local query vector cache (no extra encode_queries call!).
        q_calls_before = len(qwen_enc.query_calls)
        hits_cached = le.search_local_candidate(lib, 'bereavement and mourning together', candidate_id='qwen3-embedding-0.6b', limit=5)
        assert len(qwen_enc.query_calls) == q_calls_before
        assert [h['passage_id'] for h in hits_cached] == [h['passage_id'] for h in hits]

        # Hybrid + rerank over local candidate preserves match honesty: conceptual semantic-only hit stays 'connection'!
        res = lib.search(
            'bereavement and mourning',
            local_candidate='qwen3-embedding-0.6b',
            hybrid=True,
            rerank=True,
            reranker='lexical',
        )
        assert res['direct'] == []
        assert res['connections']
        assert res['connections'][0]['id'] == passages['Rhythms of communal lament']['id']
        assert res['connections'][0]['match_kind'] == 'connection'
        assert res['hybrid']['enabled'] is True
        assert res['hybrid']['rerank']['local_only'] is True

        # Cannot combine --exact or --engine with local_candidate.
        with pytest.raises(ValueError, match='Do not combine local_candidate'):
            lib.search('river', engine='exact', local_candidate='qwen3-embedding-0.6b')
        with pytest.raises(ValueError, match='Do not combine local_candidate'):
            lib.search('river', engine='openai', local_candidate='qwen3-embedding-0.6b')

    # Byte-for-byte immutability proof for paid cache, OpenAI current pointer, costs ledger, config, and frozen pilot!
    assert _tree_hashes(lib.state / 'semantic' / 'cache') == paid_cache_before
    assert hashlib.sha256((lib.state / 'semantic' / 'current.json').read_bytes()).hexdigest() == sem_current_before
    assert hashlib.sha256((lib.state / 'costs.jsonl').read_bytes()).hexdigest() == costs_before
    assert hashlib.sha256((lib.state / 'config.json').read_bytes()).hexdigest() == config_before
    assert _tree_hashes(pilot_dir) == pilot_before


def test_per_work_incremental_shards_work_subset_and_storage_compaction(tmp_path, monkeypatch):
    _install_socket_guard(monkeypatch)
    root = tmp_path / 'inc-books'
    b1 = docx(root / 'B1' / 'B1.docx', [('Heading1', 'River'), 'Copper birds gather beside the river at dawn.'])
    b2 = docx(root / 'B2' / 'B2.docx', [('Heading1', 'Beatitudes'), 'In Matthew 5:3-12, mercy and peacemaking shape kingdom life.'])
    b3 = docx(root / 'B3' / 'B3.docx', [('Heading1', 'Liturgy'), 'Repeated liturgy trains shared attention through silence.'])
    lib = seed(root, [
        {'title': 'Book One', 'author': 'A. Example', 'paths': [b1]},
        {'title': 'Book Two', 'author': 'B. Example', 'paths': [b2]},
        {'title': 'Book Three', 'author': 'C. Example', 'paths': [b3]},
    ])

    enc = FakeLocalEncoder(le.get_candidate('qwen3-embedding-0.6b'))
    first = le.build_local_candidate_index(lib, 'qwen3-embedding-0.6b', encoder=enc)
    assert first['changed'] is True
    assert first['rebuilt_works'] == 3 and first['reused_works'] == 0 and first['shard_count'] == 3

    # Idempotent no-op when nothing changed.
    calls_after_first = len(enc.passage_calls)
    noop = le.build_local_candidate_index(lib, 'qwen3-embedding-0.6b', encoder=enc)
    assert noop['changed'] is False
    assert len(enc.passage_calls) == calls_after_first

    # Add a 4th book and rebuild: 3 unchanged work shards MUST be reused with zero re-embedding!
    docx(root / 'B4' / 'B4.docx', [('Heading1', 'Observatory'), 'Starlight and constellations shimmer above the observatory dome.'])
    lib.sync(semantic=False)
    second = le.build_local_candidate_index(lib, 'qwen3-embedding-0.6b', encoder=enc)
    assert second['changed'] is True
    assert second['reused_works'] == 3
    assert second['rebuilt_works'] == 1
    assert second['shard_count'] == 4
    assert second['written_bytes'] < second['shared_bytes']
    assert len(enc.passage_calls) == calls_after_first + 1  # Only the 4th book's windows were embedded!

    # Modify the 4th book twice to create 4 generations total (so 2 older generations & 1 obsolete shard become reclaimable).
    for rev_i in (1, 2):
        docx(
            root / 'B4' / 'B4.docx',
            [('Heading1', 'Observatory'), f'Starlight revision {rev_i} and constellations above the observatory dome.'],
        )
        lib.sync(semantic=False)
        le.build_local_candidate_index(lib, 'qwen3-embedding-0.6b', encoder=enc)

    # Plant an unknown file in shards/ and verify compaction preserves it in skipped_paths (ADR 0009).
    cand_root = lib.state / 'semantic' / 'local-candidates' / 'qwen3-embedding-0.6b'
    unknown_file = cand_root / 'shards' / 'keep-unknown.txt'
    unknown_file.write_text('user note', encoding='utf-8')

    # Storage report is read-only and reports local candidate sizes & reclaimable bytes.
    report = storage_maintenance.storage(lib, compact=False)
    assert report['components']['semantic/local-candidates']['logical_bytes'] > 0
    assert report['local_candidates']['initialized'] is True
    assert report['local_candidates']['total_bytes'] > 0
    q_ret = report['local_candidates']['retention']['candidates']['qwen3-embedding-0.6b']
    assert q_ret['applied'] is False
    assert len(q_ret['retained_generations']) == 2
    assert len(q_ret['removed_generation_ids']) == 2
    assert q_ret['reclaimable_bytes'] > 0
    assert str(unknown_file) in q_ret['skipped_paths']

    # Active reader lock defers compaction cleanly without deleting anything!
    with (cand_root / 'readers.lock').open('a+') as rlock:
        fcntl.flock(rlock, fcntl.LOCK_SH)
        try:
            deferred = le.compact_local_candidates(lib, apply=True)
            assert deferred['candidates']['qwen3-embedding-0.6b']['applied'] is False
            assert 'readers' in deferred['candidates']['qwen3-embedding-0.6b']['deferred'].lower()
        finally:
            fcntl.flock(rlock, fcntl.LOCK_UN)

    # With no active readers, `storage compact` reclaims obsolete generations & shards while preserving unknown files.
    compacted = storage_maintenance.storage(lib, compact=True)
    comp_q = compacted['local_candidates']['retention']['candidates']['qwen3-embedding-0.6b']
    assert comp_q['applied'] is True
    assert len(comp_q['removed_paths']) >= 2
    assert unknown_file.read_text(encoding='utf-8') == 'user note'
    # Published index still queries cleanly after compaction!
    hits = le.search_local_candidate(lib, 'starlight observatory', candidate_id='qwen3-embedding-0.6b', encoder=enc, limit=3)
    assert hits and 'Observatory' in lib.read(hits[0]['passage_id'])['passage']['heading']

    # Work-ID subset indexing (foundation for Ticket 27 local-only sources) covers only requested works.
    work_ids = sorted(lib._catalog()['works'])
    subset_enc = FakeLocalEncoder(le.get_candidate('arctic-embed-l-v2'))
    subset_built = le.build_local_candidate_index(lib, 'arctic-embed-l-v2', encoder=subset_enc, work_ids=[work_ids[0]])
    assert subset_built['scope'] == 'selected works'
    assert subset_built['coverage_books'] == 1
    assert subset_built['work_ids'] == [work_ids[0]]


def test_disk_guard_refuses_before_writing_and_corrupt_symlink_guards(tmp_path, monkeypatch):
    _install_socket_guard(monkeypatch)
    root = tmp_path / 'disk-books'
    b1 = docx(root / 'Small' / 'Small.docx', [('Heading1', 'Small'), 'Short synthetic chapter text.'])
    lib = seed(root, [{'title': 'Small Book', 'author': 'A. Example', 'paths': [b1]}])

    est_small = le.estimate_local_candidate_disk(lib, 'qwen3-embedding-0.6b', free_space=lambda _p: 50_000_000_000)
    assert est_small['fits'] is True
    assert est_small['estimated_peak_bytes'] > 0
    assert not (lib.state / 'semantic').exists()  # Estimate is strictly read-only!

    # Adding a significantly larger book increases the derived estimate (not a hardcoded constant).
    docx(root / 'Large' / 'Large.docx', [('Heading1', 'Large'), ('Synthetic theological prose paragraph. ' * 400)])
    lib.sync(semantic=False)
    est_large = le.estimate_local_candidate_disk(lib, 'qwen3-embedding-0.6b', free_space=lambda _p: 50_000_000_000)
    assert est_large['estimated_peak_bytes'] > est_small['estimated_peak_bytes']
    assert not (lib.state / 'semantic').exists()

    # Low free space: refuse BEFORE creating any directory, lockfile, or calling the encoder!
    tight_free = le.DEFAULT_SAFETY_MARGIN_BYTES + 4096
    enc = FakeLocalEncoder(le.get_candidate('qwen3-embedding-0.6b'))
    with pytest.raises(le.InsufficientDiskSpace) as exc_info:
        le.build_local_candidate_index(
            lib,
            'qwen3-embedding-0.6b',
            encoder=enc,
            free_space=lambda _p: tight_free,
        )
    exc = exc_info.value
    assert exc.free_bytes == tight_free
    assert exc.safety_margin_bytes == le.DEFAULT_SAFETY_MARGIN_BYTES
    assert exc.available_for_build_bytes == 4096
    assert exc.shortfall_bytes > 0
    assert 'Nothing was written' in str(exc)
    assert not (lib.state / 'semantic').exists()
    assert enc.passage_calls == []

    # CLI returns exit code 1 with structured Ticket-03-compatible JSON error payload!
    monkeypatch.setattr(le, 'free_space_bytes', lambda *_a, **_kw: tight_free)
    monkeypatch.setattr(sys, 'argv', ['library', '--root', str(lib.root), 'local-embed', 'build', 'qwen3-embedding-0.6b', '--json'])
    with le.use_local_encoder('qwen3-embedding-0.6b', enc):
        # Capture stderr to verify exact JSON contract.
        import io
        buf = io.StringIO()
        monkeypatch.setattr(sys, 'stderr', buf)
        rc = cli_main()
        assert rc == 1
        err_payload = json.loads(buf.getvalue())
        assert err_payload['code'] == 'insufficient_disk_space'
        assert err_payload['disk']['fits'] is False
        assert not (lib.state / 'semantic').exists()

    # Symlink & JSON-null corruption guards fail closed!
    outside = tmp_path / 'outside'
    outside.mkdir()
    sem_dir = lib.state / 'semantic'
    sem_dir.mkdir(parents=True, exist_ok=True)
    (sem_dir / 'local-candidates').symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match='ordinary local-candidates'):
        le.local_candidate_status(lib, 'qwen3-embedding-0.6b')
    with pytest.raises(ValueError, match='ordinary local-candidates'):
        storage_maintenance.storage(lib, compact=False)
    (sem_dir / 'local-candidates').unlink()

    bad_dir = sem_dir / 'local-candidates' / 'qwen3-embedding-0.6b'
    bad_dir.mkdir(parents=True, exist_ok=True)
    (bad_dir / 'current.json').write_text('null\n', encoding='utf-8')
    with pytest.raises(ValueError, match='JSON object'):
        le.search_local_candidate(lib, 'test query', candidate_id='qwen3-embedding-0.6b', encoder=enc)


def test_non_truncating_query_and_passage_token_guards(tmp_path, monkeypatch):
    _install_socket_guard(monkeypatch)
    root = tmp_path / 'tok-books'
    src = docx(root / 'One' / 'One.docx', [('Heading1', 'Short'), 'Short valid text.'])
    lib = seed(root, [{'title': 'Tok Book', 'author': 'A. Example', 'paths': [src]}])

    tiny_spec = le.LocalCandidateSpec(
        id='tiny-test-candidate',
        model_id='example/tiny-embed',
        revision='a' * 40,
        license='Apache-2.0',
        dimensions=16,
        mrl_dimensions=(8, 16),
        max_seq_length=64,
        window_max_tokens=64,
        window_overlap_tokens=4,
        architecture='TestModel',
        model_type='test',
        pooling='mean',
        parameters=1000,
        weight_format='safetensors',
        weight_dtype='float32',
        weight_bytes=4096,
        estimated_model_memory_bytes=8192,
    )

    class WordCountEncoder(FakeLocalEncoder):
        def count_tokens(self, text: str) -> int:
            return len(text.split())

        def token_offsets(self, text: str) -> list[tuple[int, int]]:
            import re
            return [(m.start(), m.end()) for m in re.finditer(r'\S+', text)]

        def _vectorize(self, texts: list[str], *, is_query: bool) -> np.ndarray:
            arr = np.ones((len(texts), self.dimensions), dtype=np.float32)
            return arr / np.linalg.norm(arr, axis=1, keepdims=True)

    le.register_candidate(tiny_spec, replace=True)
    try:
        enc = WordCountEncoder(tiny_spec)
        le.build_local_candidate_index(lib, tiny_spec.id, encoder=enc)
        # Query exceeding max_seq_length (64 tokens) MUST fail rather than silently truncating!
        long_query = ' '.join(['word'] * 70)
        with pytest.raises(ValueError, match='max sequence length'):
            le.search_local_candidate(lib, long_query, candidate_id=tiny_spec.id, encoder=enc)
    finally:
        le.unregister_candidate(tiny_spec.id)


def test_three_configuration_plan_comparison_report_and_cli(tmp_path, monkeypatch):
    lib, passages, openai_calls = _synthetic_benchmark_library(tmp_path, monkeypatch)

    # Create a 6-question synthetic golden set spanning all answerable query types + no_support.
    golden_items = [
        ('copper birds beside the river', 'direct', passages['Water and communal memory']['id']),
        ('Matthew 5:3-12 Beatitudes', 'scripture', passages['Matthew 5:3-12']['id']),
        ('Julian of Norwich hazelnut', 'entity', passages['Julian of Norwich']['id']),
        ('bereavement and mourning', 'conceptual', passages['Rhythms of communal lament']['id']),
        ('liturgy and shared attention', 'connection', passages['Liturgy and shared attention']['id']),
    ]
    for q_text, q_type, pid in golden_items:
        # Pre-cache OpenAI query vector once (simulating Seth's existing cached searches).
        sem.search(lib, q_text, limit=5)
        ev.add_query(lib, q_text, query_type=q_type, relevant_passage_ids=[pid], status='approved', populate_candidates=False)
    sem.search(lib, 'quantum superconducting magnet calibration', limit=5)
    ev.add_query(lib, 'quantum superconducting magnet calibration', query_type='no_support', status='approved', populate_candidates=False)

    # Lock out ALL paid OpenAI requests AND ALL network sockets from this point forward!
    calls_before_eval = len(openai_calls)
    monkeypatch.setattr(provider, 'embed_openai', lambda *a, **kw: pytest.fail('Zero new paid requests permitted during comparison!'))
    _install_socket_guard(monkeypatch)

    # Before building local candidates, evaluating local_hybrid_rerank MUST fail closed (never score exact-only fallback!).
    with pytest.raises(ValueError, match='is not built'):
        ev.evaluate_golden_set(lib, engines=['local_hybrid_rerank:qwen3-embedding-0.6b'], strict=True, save=False)

    # Build BOTH modern local candidates on-device.
    qwen_enc = FakeLocalEncoder(le.get_candidate('qwen3-embedding-0.6b'), quality_profile='strong')
    arctic_enc = FakeLocalEncoder(le.get_candidate('arctic-embed-l-v2'), quality_profile='moderate')
    le.build_local_candidate_index(lib, 'qwen3-embedding-0.6b', encoder=qwen_enc)
    le.build_local_candidate_index(lib, 'arctic-embed-l-v2', encoder=arctic_enc)

    # Run the full 3-configuration plan comparison (OpenAI-only, OpenAI + fusion + rerank, Local + fusion + rerank).
    with le.use_local_encoder('qwen3-embedding-0.6b', qwen_enc), le.use_local_encoder('arctic-embed-l-v2', arctic_enc):
        report = ev.compare_plan_configurations(
            lib,
            local_candidates=['qwen3-embedding-0.6b', 'arctic-embed-l-v2'],
            reranker='lexical',
            ks=(1, 3, 5, 10),
            resamples=200,
            seed=42,
            save=True,
        )

        # Verify zero paid requests!
        assert report['paid_requests_made'] == 0
        assert len(openai_calls) == calls_before_eval

        # Verify all three plan configurations are explicitly reported.
        plan_cfg = report['plan_configurations']
        assert plan_cfg['complete'] is True
        assert plan_cfg['openai_only'] == {'label': 'OpenAI-only', 'engine': 'semantic', 'included': True}
        assert plan_cfg['openai_hybrid_rerank'] == {'label': 'OpenAI + fusion + rerank', 'engine': 'hybrid_rerank', 'included': True}
        assert plan_cfg['local_hybrid_rerank']['engines'] == [
            'local_hybrid_rerank:qwen3-embedding-0.6b',
            'local_hybrid_rerank:arctic-embed-l-v2',
        ]

        # Verify metrics, per-query-type breakdowns, CIs, latency p50/p95, index_metrics, and query_memory!
        for eng_name in (
            'semantic',
            'hybrid_rerank',
            'local_hybrid_rerank:qwen3-embedding-0.6b',
            'local_hybrid_rerank:arctic-embed-l-v2',
        ):
            eng = report['engines'][eng_name]
            assert eng['overall']['evaluated_queries'] == 5
            assert eng['overall']['mrr']['mean'] is not None
            assert eng['overall']['mrr']['ci_low'] <= eng['overall']['mrr']['mean'] <= eng['overall']['mrr']['ci_high']
            assert eng['overall']['latency_ms']['p50'] is not None
            assert eng['overall']['latency_ms']['p95'] is not None
            assert set(eng['by_query_type']) == {'direct', 'scripture', 'entity', 'conceptual', 'connection'}
            assert eng['index_metrics'] is not None
            assert eng['index_metrics']['index_size_bytes'] > 0
            assert eng['index_metrics']['indexing_seconds'] >= 0.0
            assert eng['query_memory']['peak_rss_bytes'] > 0
            assert eng['query_memory']['tracemalloc_peak_bytes'] >= 0

        # Local candidate engines carry full candidate provenance & build memory measurements!
        qwen_idx = report['engines']['local_hybrid_rerank:qwen3-embedding-0.6b']['index_metrics']
        assert qwen_idx['model_id'] == 'Qwen/Qwen3-Embedding-0.6B'
        assert qwen_idx['revision'] == '97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3'
        assert qwen_idx['license'] == 'Apache-2.0'
        assert qwen_idx['dimensions'] == 1024
        assert qwen_idx['max_seq_length'] == 32768
        assert qwen_idx['peak_rss_bytes'] > 0
        assert qwen_idx['tracemalloc_peak_bytes'] > 0
        assert report['engines']['local_hybrid_rerank:qwen3-embedding-0.6b']['local_only'] is True

        # Local + fusion + rerank achieves full MRR=1.000 and no_support abstain_rate=1.000 on synthetic fixture.
        assert report['engines']['local_hybrid_rerank:qwen3-embedding-0.6b']['overall']['mrr']['mean'] == pytest.approx(1.0)
        assert report['engines']['local_hybrid_rerank:qwen3-embedding-0.6b']['no_support']['abstain_rate']['mean'] == pytest.approx(1.0)
        assert report['engines']['semantic']['overall']['mrr']['mean'] < 1.0

        # Paired comparisons cover BOTH vs OpenAI-only AND direct vs OpenAI + fusion + rerank!
        comp_pairs = {(c['reference_engine'], c['candidate_engine']) for c in report['comparisons']}
        assert ('semantic', 'hybrid_rerank') in comp_pairs
        assert ('semantic', 'local_hybrid_rerank:qwen3-embedding-0.6b') in comp_pairs
        assert ('hybrid_rerank', 'local_hybrid_rerank:qwen3-embedding-0.6b') in comp_pairs
        assert ('hybrid_rerank', 'local_hybrid_rerank:arctic-embed-l-v2') in comp_pairs

        # Invariant 1: no private query text leaks into comparisons or formatted report text!
        rendered = evaluation_cli.format_report_text(report)
        assert 'Plan configurations: OpenAI-only (semantic)' in rendered
        assert 'Qwen/Qwen3-Embedding-0.6B' in rendered
        assert 'index size' in rendered
        assert 'build peak RSS' in rendered
        for q_text, _, _ in golden_items:
            assert q_text not in json.dumps(report['comparisons'])
            assert q_text not in rendered

        # CLI `--plan-comparison` works end-to-end and rejects ambiguous flag combinations.
        cli_rep = cli_run(parser().parse_args([
            '--root', str(lib.root),
            'eval', 'run',
            '--plan-comparison',
            '--local-candidate', 'qwen3-embedding-0.6b',
            '--reranker', 'lexical',
            '--resamples', '100',
            '--no-save',
            '--json',
        ]))
        assert cli_rep['plan_configurations']['complete'] is True
        assert cli_rep['paid_requests_made'] == 0

        with pytest.raises(ValueError, match='Do not combine'):
            cli_run(parser().parse_args([
                '--root', str(lib.root),
                'eval', 'run',
                '--plan-comparison',
                '--engine', 'exact',
            ]))
        with pytest.raises(ValueError, match='--plan-comparison'):
            cli_run(parser().parse_args([
                '--root', str(lib.root),
                'eval', 'run',
                '--local-candidate', 'qwen3-embedding-0.6b',
            ]))
        with pytest.raises(ValueError, match='separate steps'):
            cli_run(parser().parse_args([
                '--root', str(lib.root),
                'local-embed', 'build', 'qwen3-embedding-0.6b', '--confirm-download',
            ]))


def test_sentence_transformers_encoder_offline_load_prefixes_and_mps_measurement(tmp_path, monkeypatch):
    _install_socket_guard(monkeypatch)
    le.clear_encoder_cache()
    spec = le.get_candidate('qwen3-embedding-0.6b')
    cache_dir = tmp_path / 'hf-cache'
    snapshot_dir = cache_dir / 'snapshots' / spec.revision
    snapshot_dir.mkdir(parents=True)

    init_calls: list[dict] = []
    encode_inputs: list[list[str]] = []

    class FakeTokenizer:
        def __call__(self, text, add_special_tokens=True, return_offsets_mapping=False, truncation=False):
            if return_offsets_mapping:
                raise NotImplementedError('Slow tokenizer fallback check')
            return {'input_ids': list(range(len(text.split()) + 2))}

    class FakeSentenceTransformer:
        def __init__(self, path, **kwargs):
            init_calls.append({'path': path, **kwargs})
            self.max_seq_length = spec.max_seq_length
            self.tokenizer = FakeTokenizer()

        def encode(self, texts, **kwargs):
            encode_inputs.append(list(texts))
            arr = np.ones((len(texts), spec.dimensions), dtype=np.float32)
            return arr / np.linalg.norm(arr, axis=1, keepdims=True)

    fake_hub = ModuleType('huggingface_hub')
    fake_hub.snapshot_download = lambda **kw: str(snapshot_dir) if kw.get('local_files_only') else pytest.fail('Must stay offline')  # type: ignore[attr-defined]
    fake_st = ModuleType('sentence_transformers')
    fake_st.SentenceTransformer = FakeSentenceTransformer  # type: ignore[attr-defined]
    fake_torch = ModuleType('torch')
    fake_torch.backends = type('Backends', (), {'mps': type('MPS', (), {'is_available': staticmethod(lambda: True)})()})()  # type: ignore[attr-defined]
    fake_torch.mps = type('MPSMod', (), {'driver_allocated_memory': staticmethod(lambda: 123_456_789)})()  # type: ignore[attr-defined]
    fake_torch.set_num_threads = lambda _n: None  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, 'huggingface_hub', fake_hub)
    monkeypatch.setitem(sys.modules, 'sentence_transformers', fake_st)
    monkeypatch.setitem(sys.modules, 'torch', fake_torch)

    try:
        enc = le.SentenceTransformersLocalEncoder(spec, cache_dir=cache_dir)
        p_vecs = enc.encode_passages(['passage body'])
        q_vecs = enc.encode_queries(['search question'])
        assert p_vecs.shape == (1, spec.dimensions)
        assert q_vecs.shape == (1, spec.dimensions)
        assert enc.device == 'mps'
        assert len(init_calls) == 1
        assert init_calls[0]['path'] == str(snapshot_dir)
        assert init_calls[0]['device'] == 'mps'
        assert init_calls[0]['trust_remote_code'] is False
        assert init_calls[0]['local_files_only'] is True
        assert encode_inputs[0] == ['passage body']
        assert encode_inputs[1] == [spec.query_prefix + 'search question']
        # Slow tokenizer fallback preserves exact Unicode offsets without crashing.
        offsets = enc.token_offsets('Alpha beta')
        assert offsets and offsets[0][0] == 0 and offsets[-1][1] == len('Alpha beta')
        # MPS memory hook captures allocated driver bytes when torch is loaded.
        with le.measure_memory() as mem:
            _ = enc.encode_queries(['another query'])
        assert mem['mps_driver_allocated_bytes'] == 123_456_789
    finally:
        le.clear_encoder_cache()

