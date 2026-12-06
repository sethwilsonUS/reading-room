"""Synthetic tests for modern local embedding candidates, per-work shards, disk guard, and 3-config harness.

All tests use invented sources in tmp_path, fake OpenAI providers, and deterministic
fake local encoders. Zero real library files, zero network calls, zero model weight
downloads, and zero paid API requests ever occur.
"""
from __future__ import annotations

import builtins
import contextlib
import errno
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import socket
import stat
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
from book_library.storage import open_sqlite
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

    # Work-ID subset indexing (supporting restricted local-only subsets) covers only requested works.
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

    # CLI returns exit code 1 with structured insufficient_disk_space JSON error payload!
    monkeypatch.setattr(le, 'free_space_bytes', lambda *_a, **_kw: tight_free)
    monkeypatch.setattr(sys, 'argv', ['library', '--root', str(lib.root), 'local-embed', 'build', 'qwen3-embedding-0.6b', '--json'])
    with le.use_local_encoder('qwen3-embedding-0.6b', enc):
        # Capture stderr to verify exact JSON contract.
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
        # Pre-cache OpenAI query vector once (simulating existing cached searches).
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
        assert plan_cfg['partial'] is False
        assert plan_cfg['status'] == 'complete'
        assert plan_cfg['openai_only'] == {
            'label': 'OpenAI-only',
            'engine': 'semantic',
            'included': True,
            'status': 'complete',
            'succeeded': True,
            'partial': False,
            'evaluated_queries': 6,
            'total_queries': 6,
            'uncached_queries': 0,
            'errored_queries': 0,
        }
        assert plan_cfg['openai_hybrid_rerank'] == {
            'label': 'OpenAI + fusion + rerank',
            'engine': 'hybrid_rerank',
            'included': True,
            'status': 'complete',
            'succeeded': True,
            'partial': False,
            'evaluated_queries': 6,
            'total_queries': 6,
            'uncached_queries': 0,
            'errored_queries': 0,
        }
        assert plan_cfg['local_hybrid_rerank']['engines'] == [
            'local_hybrid_rerank:qwen3-embedding-0.6b',
            'local_hybrid_rerank:arctic-embed-l-v2',
        ]
        assert plan_cfg['local_hybrid_rerank']['succeeded'] is True
        assert plan_cfg['local_hybrid_rerank']['succeeded_engines'] == [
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

        # No private query text leaks into comparisons or formatted report text.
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

        # Runtime truth beats static spec: a lower runtime model.max_seq_length is enforced.
        le.clear_encoder_cache()
        class ClampedSentenceTransformer(FakeSentenceTransformer):
            def __init__(self, path, **kwargs):
                super().__init__(path, **kwargs)
                self.max_seq_length = 6

        monkeypatch.setattr(fake_st, 'SentenceTransformer', ClampedSentenceTransformer)
        clamped_enc = le.SentenceTransformersLocalEncoder(spec, cache_dir=cache_dir)
        with pytest.raises(ValueError, match='6 tokens'):
            clamped_enc.encode_passages(['one two three four five six seven'])
        assert clamped_enc.max_seq_length == 6
    finally:
        le.clear_encoder_cache()


def test_reader_lock_active_immediately_after_build_and_unbuilt_is_zero_write(tmp_path, monkeypatch):
    _install_socket_guard(monkeypatch)
    root = tmp_path / 'lock-books'
    b1 = docx(root / 'B1' / 'B1.docx', [('Heading1', 'Ch 1'), 'River stones and clear water.'])
    lib = seed(root, [{'title': 'Lock Book', 'author': 'A. Example', 'paths': [b1]}])

    # Unbuilt candidate reader must create zero directories or lock files.
    cand_root = lib.state / 'semantic' / 'local-candidates' / 'qwen3-embedding-0.6b'
    with le._candidate_reader(cand_root, create=False):
        assert not cand_root.exists()

    enc = FakeLocalEncoder(le.get_candidate('qwen3-embedding-0.6b'))
    le.build_local_candidate_index(lib, 'qwen3-embedding-0.6b', encoder=enc)
    # Build creates ordinary readers.lock immediately before publication.
    assert (cand_root / 'readers.lock').is_file() and not (cand_root / 'readers.lock').is_symlink()

    # Holding _candidate_reader right after first build MUST hold LOCK_SH and defer compaction.
    with le._candidate_reader(cand_root, create=False):
        res = le.compact_local_candidates(lib, apply=True)
        assert res['candidates']['qwen3-embedding-0.6b']['applied'] is False
        assert 'readers' in res['candidates']['qwen3-embedding-0.6b']['deferred'].lower()


def test_search_eval_and_storage_never_scan_full_db(tmp_path, monkeypatch):
    lib, passages, _ = _synthetic_benchmark_library(tmp_path, monkeypatch)
    q = 'copper birds beside the river'
    sem.search(lib, q, limit=5)
    ev.add_query(lib, q, query_type='direct', relevant_passage_ids=[passages['Water and communal memory']['id']], status='approved', populate_candidates=False)

    _install_socket_guard(monkeypatch)
    monkeypatch.setattr(provider, 'embed_openai', lambda *a, **kw: pytest.fail('No paid requests'))
    qwen_enc = FakeLocalEncoder(le.get_candidate('qwen3-embedding-0.6b'))
    le.build_local_candidate_index(lib, 'qwen3-embedding-0.6b', encoder=qwen_enc)

    scan_calls = 0
    orig_collect = le._collect_work_inputs

    def spy_collect(*args, **kwargs):
        nonlocal scan_calls
        scan_calls += 1
        return orig_collect(*args, **kwargs)

    monkeypatch.setattr(le, '_collect_work_inputs', spy_collect)

    with le.use_local_encoder('qwen3-embedding-0.6b', qwen_enc):
        res = lib.search(q, local_candidate='qwen3-embedding-0.6b', hybrid=True, rerank=True, reranker='lexical')
        assert res['direct']
        rep = ev.compare_plan_configurations(lib, local_candidates=['qwen3-embedding-0.6b'], reranker='lexical', resamples=50, save=False)
        assert rep['plan_configurations']['complete'] is True
        st_report = storage_maintenance.storage(lib, compact=False)
        assert st_report['local_candidates']['initialized'] is True
        assert scan_calls == 0


def test_adr0009_retention_journals_force_immutability_retitled_and_isolation(tmp_path, monkeypatch):
    _install_socket_guard(monkeypatch)
    root = tmp_path / 'adr-books'
    b1 = docx(root / 'B1' / 'B1.docx', [('Heading1', 'River'), 'Copper birds gather beside the river.'])
    b2 = docx(root / 'B2' / 'B2.docx', [('Heading1', 'Liturgy'), 'Repeated liturgy trains shared attention.'])
    lib = seed(root, [
        {'title': 'Book One', 'author': 'A. Example', 'paths': [b1]},
        {'title': 'Book Two', 'author': 'B. Example', 'paths': [b2]},
    ])
    enc = FakeLocalEncoder(le.get_candidate('qwen3-embedding-0.6b'))
    first = le.build_local_candidate_index(lib, 'qwen3-embedding-0.6b', encoder=enc)
    sids_first = {e['shard_id'] for e in first['works'].values()}
    cand_root = lib.state / 'semantic' / 'local-candidates' / 'qwen3-embedding-0.6b'

    # Retitling ONE book rebuilds ONLY the retitled work while reusing the unchanged book's shard!
    wid1 = sorted(first['works'])[0]
    wid2 = sorted(first['works'])[1]
    lib.annotate(wid1, {'field': 'title', 'value': 'Book One Retitled', 'evidence': 'Synthetic title edit', 'origin': 'user', 'status': 'confirmed'})
    lib.sync(semantic=False)
    retitled = le.build_local_candidate_index(lib, 'qwen3-embedding-0.6b', encoder=enc)
    assert retitled['reused_works'] == 1
    assert retitled['rebuilt_works'] == 1
    assert retitled['works'][wid2]['shard_id'] == first['works'][wid2]['shard_id']
    assert retitled['works'][wid1]['shard_id'] != first['works'][wid1]['shard_id']

    # force=True allocates fresh immutable shard IDs and NEVER overwrites previous_generation shards!
    sids_before_force = {e['shard_id'] for e in retitled['works'].values()}
    forced = le.build_local_candidate_index(lib, 'qwen3-embedding-0.6b', encoder=enc, force=True)
    sids_after_force = {e['shard_id'] for e in forced['works'].values()}
    assert sids_before_force.isdisjoint(sids_after_force)
    for sid in sids_before_force:
        assert (cand_root / 'shards' / f'{sid}.usearch').is_file()

    # Unjournaled stray locshard_* file is NEVER deleted; preserved in skipped_paths!
    # Meanwhile, a journaled failed-build shard (with pending files) IS scheduled and cleaned up.
    stray = cand_root / 'shards' / f'locshard_{"0" * 24}.usearch'
    stray.write_bytes(b'unjournaled synthetic shard')
    crashed_sid = f'locshard_{"a" * 24}'
    crashed_pending = cand_root / 'shards' / f'{crashed_sid}.pending.usearch'
    crashed_pending.write_bytes(b'interrupted pending shard')
    le._begin_local_op(cand_root, 'shard', crashed_sid, action='build', scope='all')
    plan = le._plan_candidate_retention(cand_root)
    assert str(stray) not in plan['shard_paths']
    assert str(stray) in plan['skipped_paths']
    assert str(crashed_pending) in plan['shard_paths']

    # Corrupt sibling generation sets uncertain=True and prevents deleting ANY older gen or shard!
    bad_gen = cand_root / 'generations' / ('lsem_' + 'f' * 20)
    bad_gen.mkdir(parents=True)
    (bad_gen / 'generation.json').write_text('{"corrupt": true}', encoding='utf-8')
    uncertain_plan = le._plan_candidate_retention(cand_root)
    assert uncertain_plan['uncertain'] is True
    assert uncertain_plan['removed_generation_ids'] == []
    assert uncertain_plan['shard_paths'] == []
    (bad_gen / 'generation.json').unlink()
    bad_gen.rmdir()

    # Active generation with malformed works=null fails closed!
    active_gen_path = cand_root / 'generations' / forced['generation'] / 'generation.json'
    orig_active_bytes = active_gen_path.read_bytes()
    tampered = json.loads(orig_active_bytes)
    tampered['works'] = None
    active_gen_path.write_text(json.dumps(tampered), encoding='utf-8')
    with pytest.raises(ValueError, match='missing or corrupt'):
        le._plan_candidate_retention(cand_root)
    active_gen_path.write_bytes(orig_active_bytes)

    # Sibling candidate symlinked does NOT discard applied compaction of qwen3-embedding-0.6b!
    outside = tmp_path / 'outside-sibling'
    outside.mkdir()
    arctic_link = lib.state / 'semantic' / 'local-candidates' / 'arctic-embed-l-v2'
    arctic_link.symlink_to(outside, target_is_directory=True)
    comp = storage_maintenance.storage(lib, compact=True)
    assert comp['local_candidates']['retention']['candidates']['qwen3-embedding-0.6b']['applied'] is True
    assert not (cand_root / 'generations' / first['generation']).exists()
    assert not (cand_root / 'shards' / f'{first["works"][wid1]["shard_id"]}.usearch').exists()
    assert not crashed_pending.exists()
    assert not (cand_root / 'operations' / f'shard-{crashed_sid}.json').exists()
    for sid in sids_before_force | sids_after_force:
        assert (cand_root / 'shards' / f'{sid}.usearch').is_file()
    assert stray.exists()  # Stray unjournaled shard still untouched!
    arctic_entry = next(c for c in comp['local_candidates']['candidates'] if c['candidate_id'] == 'arctic-embed-l-v2')
    assert arctic_entry['state'] == 'error'
    arctic_link.unlink()

    # Non-file directory at readers.lock defers cleanly instead of crashing with IsADirectoryError!
    rlock = cand_root / 'readers.lock'
    rlock.unlink()
    rlock.mkdir()
    res_dir_lock = le.compact_local_candidates(lib, apply=True)
    assert res_dir_lock['applied'] is False
    assert res_dir_lock['candidates']['qwen3-embedding-0.6b']['applied'] is False
    assert 'ordinary file' in res_dir_lock['candidates']['qwen3-embedding-0.6b']['deferred'].lower()
    rlock.rmdir()


def test_corrupt_manifest_null_types_and_non_noop_disk_floor(tmp_path, monkeypatch):
    _install_socket_guard(monkeypatch)
    root = tmp_path / 'edge-books'
    b1 = docx(root / 'B1' / 'B1.docx', [('Heading1', 'One'), 'Alpha synthetic river text.'])
    b2 = docx(root / 'B2' / 'B2.docx', [('Heading1', 'Two'), 'Beta synthetic liturgy text.'])
    lib = seed(root, [
        {'title': 'Book One', 'author': 'A. Example', 'paths': [b1]},
        {'title': 'Book Two', 'author': 'B. Example', 'paths': [b2]},
    ])
    enc = FakeLocalEncoder(le.get_candidate('qwen3-embedding-0.6b'))
    built = le.build_local_candidate_index(lib, 'qwen3-embedding-0.6b', encoder=enc)
    wids = sorted(built['works'])

    # True no-op has estimated_peak_bytes == 0 and fits even with 0 bytes above margin.
    zero_avail = le.DEFAULT_SAFETY_MARGIN_BYTES
    noop_est = le.estimate_local_candidate_disk(lib, 'qwen3-embedding-0.6b', free_space=lambda _p: zero_avail)
    assert noop_est['noop'] is True
    assert noop_est['estimated_peak_bytes'] == 0
    assert noop_est['fits'] is True

    # Narrowing --work-id to one unchanged work is NOT a no-op -> non-zero disk floor -> refuses with 0 bytes available!
    narrow_est = le.estimate_local_candidate_disk(
        lib, 'qwen3-embedding-0.6b', work_ids=[wids[0]], free_space=lambda _p: zero_avail
    )
    assert narrow_est['noop'] is False
    assert narrow_est['rebuilt_works'] == 0
    assert narrow_est['estimated_peak_bytes'] > 0
    assert narrow_est['fits'] is False
    with pytest.raises(le.InsufficientDiskSpace):
        le.build_local_candidate_index(lib, 'qwen3-embedding-0.6b', encoder=enc, work_ids=[wids[0]], free_space=lambda _p: zero_avail)

    # Corrupt current.json null/wrong-type checks fail closed without TypeError or AttributeError.
    curr_path = lib.state / 'semantic' / 'local-candidates' / 'qwen3-embedding-0.6b' / 'current.json'
    original = json.loads(curr_path.read_text(encoding='utf-8'))

    for mutator in (
        lambda d: d['works'][wids[0]].__setitem__('window_count', None),
        lambda d: d.__setitem__('metrics', None),
        lambda d: d.__setitem__('config', []),
        lambda d: d.__setitem__('coverage_books', None),
        lambda d: d.__setitem__('windows', None),
    ):
        corrupted = json.loads(json.dumps(original))
        mutator(corrupted)
        curr_path.write_text(json.dumps(corrupted), encoding='utf-8')
        st = le.local_candidate_status(lib, 'qwen3-embedding-0.6b', check_download=False)
        assert st['state'] == 'error' and st['error']
        with pytest.raises(ValueError):
            le.search_local_candidate(lib, 'alpha river', candidate_id='qwen3-embedding-0.6b', encoder=enc)

    # Corrupt works=null raises ValueError cleanly in estimate_local_candidate_disk.
    bad_works = json.loads(json.dumps(original))
    bad_works['works'] = None
    curr_path.write_text(json.dumps(bad_works), encoding='utf-8')
    with pytest.raises(ValueError, match='Corrupt local semantic manifest'):
        le.estimate_local_candidate_disk(lib, 'qwen3-embedding-0.6b', free_space=lambda _p: 50_000_000_000)


def test_plan_configurations_honesty_work_ids_normalization_and_subset_scope(tmp_path, monkeypatch):
    lib, passages, _ = _synthetic_benchmark_library(tmp_path, monkeypatch)
    q = 'copper birds beside the river'
    sem.search(lib, q, limit=5)
    ev.add_query(lib, q, query_type='direct', relevant_passage_ids=[passages['Water and communal memory']['id']], status='approved', populate_candidates=False)

    _install_socket_guard(monkeypatch)
    monkeypatch.setattr(provider, 'embed_openai', lambda *a, **kw: pytest.fail('No paid requests'))

    # 1. Bare string work_ids MUST be rejected (never split into characters); whitespace padded IDs normalize cleanly.
    wid = sorted(lib._catalog()['works'])[0]
    enc = FakeLocalEncoder(le.get_candidate('qwen3-embedding-0.6b'))
    with pytest.raises(ValueError, match='list or sequence'):
        le.build_local_candidate_index(lib, 'qwen3-embedding-0.6b', encoder=enc, work_ids=wid)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match='list or sequence'):
        le.estimate_local_candidate_disk(lib, 'qwen3-embedding-0.6b', work_ids=wid)  # type: ignore[arg-type]
    subset = le.build_local_candidate_index(lib, 'qwen3-embedding-0.6b', encoder=enc, work_ids=[f' {wid} '])
    assert subset['scoped_work_ids'] == [wid]
    assert subset['scope'] == 'selected works'
    with pytest.raises(ValueError, match='list or sequence'):
        le.search_local_candidate(lib, q, candidate_id='qwen3-embedding-0.6b', encoder=enc, work_ids=wid)  # type: ignore[arg-type]

    # 2. Auto-discovery in compare_plan_configurations excludes subset-only local indexes!
    with pytest.raises(ValueError, match='Only work-subset'):
        ev.compare_plan_configurations(lib, reranker='lexical', resamples=50, save=False)

    # Explicit subset comparison warns clearly and exposes scope/scoped_work_ids in index_metrics.
    with le.use_local_encoder('qwen3-embedding-0.6b', enc):
        sub_rep = ev.compare_plan_configurations(lib, local_candidates=['qwen3-embedding-0.6b'], reranker='lexical', resamples=50, save=False)
        assert any('work subset' in w for w in sub_rep['warnings'])
        q_idx = sub_rep['engines']['local_hybrid_rerank:qwen3-embedding-0.6b']['index_metrics']
        assert q_idx['scope'] == 'selected works'
        assert q_idx['scoped_work_ids'] == [wid]

    # 3. When engines fail (0 evaluated queries, strict=False), plan_configurations['complete'] MUST be False!
    sem.disable_engine(lib)
    failed_rep = ev.evaluate_golden_set(
        lib,
        engines=['semantic', 'hybrid_rerank', 'local_hybrid_rerank:arctic-embed-l-v2'],
        strict=False,
        save=False,
        resamples=20,
    )
    pc = failed_rep['plan_configurations']
    assert pc['complete'] is False
    assert pc['openai_only']['succeeded'] is False
    assert pc['openai_hybrid_rerank']['succeeded'] is False
    assert pc['local_hybrid_rerank']['succeeded'] is False

    # 4. format_report_text ignores bool/NaN index_metrics cleanly without crashing.
    bad_fmt_rep = {
        'report_id': 'eval_test',
        'query_count': 0,
        'answerable_query_count': 0,
        'no_support_query_count': 0,
        'paid_requests_made': 0,
        'config': {'ks': [1, 5]},
        'engines': {
            'local_hybrid_rerank:qwen3-embedding-0.6b': {
                'overall': {'evaluated_queries': 0, 'answerable_queries': 0, 'mrr': {'mean': None}, 'hit_at': {}, 'latency_ms': {}},
                'index_metrics': {'indexing_seconds': float('nan'), 'index_size_bytes': True, 'peak_rss_bytes': False},
            }
        },
    }
    rendered = evaluation_cli.format_report_text(bad_fmt_rep)
    assert 'index time' not in rendered and 'index size' not in rendered and 'build peak RSS' not in rendered


def test_nan_inf_zero_norm_vectors_rejected_before_writes(tmp_path, monkeypatch):
    _install_socket_guard(monkeypatch)
    root = tmp_path / 'badvec-books'
    b1 = docx(root / 'B1' / 'B1.docx', [('Heading1', 'One'), 'Synthetic river passage for vector validation.'])
    lib = seed(root, [{'title': 'Vector Book', 'author': 'A. Example', 'paths': [b1]}])
    spec = le.get_candidate('qwen3-embedding-0.6b')
    cand_root = lib.state / 'semantic' / 'local-candidates' / 'qwen3-embedding-0.6b'

    class BadVectorEncoder(FakeLocalEncoder):
        def __init__(self, spec_obj, bad_kind: str):
            super().__init__(spec_obj)
            self.bad_kind = bad_kind

        def _bad_matrix(self, n: int) -> np.ndarray:
            arr = np.zeros((n, self.dimensions), dtype=np.float32)
            if self.bad_kind == 'nan':
                arr[:, 0] = np.nan
            elif self.bad_kind == 'inf':
                arr[:, 0] = np.inf
            return arr

        def encode_passages(self, texts, *, batch_size: int = 32) -> np.ndarray:
            return self._bad_matrix(len(texts))

        def encode_queries(self, queries) -> np.ndarray:
            return self._bad_matrix(len(queries))

    for bad_kind in ('nan', 'inf', 'zero'):
        with pytest.raises(ValueError):
            le.build_local_candidate_index(lib, 'qwen3-embedding-0.6b', encoder=BadVectorEncoder(spec, bad_kind))
        # No shard, no current.json, and zero vectors cached in content.sqlite3!
        assert not (cand_root / 'current.json').exists()
        shards_dir = cand_root / 'shards'
        assert not shards_dir.exists() or list(shards_dir.iterdir()) == []
        cache_db = cand_root / 'cache' / 'content.sqlite3'
        if cache_db.exists():
            with open_sqlite(cache_db) as db:
                assert db.execute('SELECT COUNT(*) FROM vectors').fetchone()[0] == 0

    # Build cleanly with a valid encoder, then verify bad query vectors never write to queries/!
    good_enc = FakeLocalEncoder(spec)
    le.build_local_candidate_index(lib, 'qwen3-embedding-0.6b', encoder=good_enc)
    for bad_kind in ('nan', 'inf', 'zero'):
        with pytest.raises(ValueError):
            le.search_local_candidate(
                lib,
                f'bad query {bad_kind}',
                candidate_id='qwen3-embedding-0.6b',
                encoder=BadVectorEncoder(spec, bad_kind),
            )
    queries_dir = cand_root / 'queries'
    assert not queries_dir.exists() or list(queries_dir.rglob('*.npy')) == []


def test_shard_integrity_checksum_corrupt_sqlite_swapped_usearch_and_mtime_tolerance(tmp_path, monkeypatch):
    _install_socket_guard(monkeypatch)
    root = tmp_path / 'integrity-books'
    # Two works with identical single-window counts so their .usearch files have identical byte length!
    b1 = docx(root / 'B1' / 'B1.docx', [('Heading1', 'River'), 'Copper birds gather beside the river bank.'])
    b2 = docx(root / 'B2' / 'B2.docx', [('Heading1', 'Liturgy'), 'Repeated liturgy trains shared human attention.'])
    lib = seed(root, [
        {'title': 'Work Alpha', 'author': 'A. Example', 'paths': [b1]},
        {'title': 'Work Beta', 'author': 'B. Example', 'paths': [b2]},
    ])
    spec = le.get_candidate('qwen3-embedding-0.6b')
    enc = FakeLocalEncoder(spec)
    built = le.build_local_candidate_index(lib, 'qwen3-embedding-0.6b', encoder=enc)
    cand_root = lib.state / 'semantic' / 'local-candidates' / 'qwen3-embedding-0.6b'
    wid_a, wid_b = sorted(built['works'])
    entry_a = built['works'][wid_a]
    entry_b = built['works'][wid_b]

    # Verify index_sha256 is recorded in both manifest and SQLite shard metadata.
    assert len(entry_a['index_sha256']) == 64
    with open_sqlite(cand_root / entry_a['windows_file']) as wdb:
        meta = dict(wdb.execute('SELECT key, value FROM metadata').fetchall())
        assert meta['index_sha256'] == entry_a['index_sha256']

    # 1. Intact shard whose mtime changes STILL passes coverage, reuse, and search!
    idx_a = cand_root / entry_a['index_file']
    idx_b = cand_root / entry_b['index_file']
    os.utime(idx_a, (1_700_000_000, 1_700_000_000))
    assert le.local_candidate_coverage(lib, 'qwen3-embedding-0.6b')['state'] == 'ready'
    assert le.estimate_local_candidate_disk(lib, 'qwen3-embedding-0.6b')['noop'] is True
    assert le.search_local_candidate(lib, 'copper birds', candidate_id='qwen3-embedding-0.6b', encoder=enc)

    # 2. Same-size swapped .usearch from Work B into Work A fails across search, coverage, estimate, and auto-repairs without --force!
    assert idx_a.stat().st_size == idx_b.stat().st_size
    idx_a.write_bytes(idx_b.read_bytes())
    assert le.local_candidate_coverage(lib, 'qwen3-embedding-0.6b')['state'] == 'error'
    est_swapped = le.estimate_local_candidate_disk(lib, 'qwen3-embedding-0.6b')
    assert est_swapped['noop'] is False
    assert est_swapped['rebuilt_works'] == 1
    assert est_swapped['reused_works'] == 1
    assert est_swapped['estimated_peak_bytes'] > 0
    # Search fails BEFORE encoding/caching an uncached query vector!
    q_dir = cand_root / 'queries'
    before_q_files = set(q_dir.rglob('*.npy')) if q_dir.exists() else set()
    with pytest.raises(ValueError, match='checksum'):
        le.search_local_candidate(lib, 'brand new uncached query swap test', candidate_id='qwen3-embedding-0.6b', encoder=enc)
    after_q_files = set(q_dir.rglob('*.npy')) if q_dir.exists() else set()
    assert after_q_files == before_q_files
    # Rebuild without --force auto-repairs ONLY Work A while reusing Work B!
    repaired = le.build_local_candidate_index(lib, 'qwen3-embedding-0.6b', encoder=enc)
    assert repaired['changed'] is True
    assert repaired['rebuilt_works'] == 1
    assert repaired['reused_works'] == 1
    assert repaired['works'][wid_b]['shard_id'] == entry_b['shard_id']
    assert repaired['works'][wid_a]['shard_id'] != entry_a['shard_id']
    assert le.local_candidate_coverage(lib, 'qwen3-embedding-0.6b')['state'] == 'ready'

    # 3. Same-length zeroed/corrupted .windows.sqlite3 fails cleanly (ValueError, NOT sqlite3.Error) and auto-repairs!
    win_a = cand_root / repaired['works'][wid_a]['windows_file']
    orig_win_size = win_a.stat().st_size
    win_a.write_bytes(b'\x00' * orig_win_size)
    assert win_a.stat().st_size == orig_win_size
    assert le.local_candidate_coverage(lib, 'qwen3-embedding-0.6b')['state'] == 'error'
    est_corrupt_db = le.estimate_local_candidate_disk(lib, 'qwen3-embedding-0.6b')
    assert est_corrupt_db['noop'] is False
    assert est_corrupt_db['rebuilt_works'] == 1
    with pytest.raises(ValueError):
        le.search_local_candidate(lib, 'copper birds', candidate_id='qwen3-embedding-0.6b', encoder=enc)
    repaired2 = le.build_local_candidate_index(lib, 'qwen3-embedding-0.6b', encoder=enc)
    assert repaired2['changed'] is True
    assert repaired2['rebuilt_works'] == 1
    assert repaired2['reused_works'] == 1

    # 4. Same-length zeroed .usearch also fails cleanly and auto-repairs!
    idx_a2 = cand_root / repaired2['works'][wid_a]['index_file']
    idx_a2.write_bytes(b'\x00' * idx_a2.stat().st_size)
    assert le.local_candidate_coverage(lib, 'qwen3-embedding-0.6b')['state'] == 'error'
    with pytest.raises(ValueError, match='checksum'):
        le.search_local_candidate(lib, 'copper birds', candidate_id='qwen3-embedding-0.6b', encoder=enc)
    repaired3 = le.build_local_candidate_index(lib, 'qwen3-embedding-0.6b', encoder=enc)
    assert repaired3['changed'] is True
    assert le.local_candidate_coverage(lib, 'qwen3-embedding-0.6b')['state'] == 'ready'

    # 5. Tampered meta_file path traversal fails _validate_generation_manifest and _verify_shard_integrity!
    bad_meta_entry = {**repaired3['works'][wid_a], 'meta_file': '../escape.json'}
    ok_meta, _ = le._verify_shard_integrity(
        cand_root, bad_meta_entry, work_id=wid_a, spec=spec, config_hash=repaired3['config_hash']
    )
    assert ok_meta is False
    bad_manifest = json.loads(json.dumps(repaired3))
    bad_manifest['works'][wid_a]['meta_file'] = '../escape.json'
    with pytest.raises(ValueError, match='traversal'):
        le._validate_generation_manifest(cand_root, bad_manifest, spec=spec)


def test_nofollow_writer_lock_query_cache_and_cache_sidecar_symlinks(tmp_path, monkeypatch):
    _install_socket_guard(monkeypatch)
    root = tmp_path / 'nofollow-books'
    b1 = docx(root / 'B1' / 'B1.docx', [('Heading1', 'One'), 'Synthetic river passage for symlink guards.'])
    lib = seed(root, [{'title': 'Lock Book', 'author': 'A. Example', 'paths': [b1]}])
    spec = le.get_candidate('qwen3-embedding-0.6b')
    enc = FakeLocalEncoder(spec)
    le.build_local_candidate_index(lib, 'qwen3-embedding-0.6b', encoder=enc)
    cand_root = lib.state / 'semantic' / 'local-candidates' / 'qwen3-embedding-0.6b'

    # 1. Symlinked writer.lock is NEVER followed during build or compaction!
    sentinel = tmp_path / 'outside_lock_target'
    wlock = cand_root / 'writer.lock'
    wlock.unlink()
    wlock.symlink_to(sentinel)
    with pytest.raises(ValueError, match='ordinary regular file'):
        le.build_local_candidate_index(lib, 'qwen3-embedding-0.6b', encoder=enc, force=True)
    assert not sentinel.exists()
    comp_res = le.compact_local_candidates(lib, apply=True)
    assert comp_res['applied'] is False
    assert comp_res['candidates']['qwen3-embedding-0.6b']['applied'] is False
    assert not sentinel.exists()
    wlock.unlink()

    # 2. Non-regular q_path (directory) and symlinked q_cache_dir/writer.lock are rejected cleanly!
    cfg = le.candidate_config(spec)
    cfg_hash = provider.canonical_hash(cfg)
    q_dir = cand_root / 'queries' / cfg_hash
    q_dir.mkdir(parents=True, exist_ok=True)
    q_text = 'directory collision query'
    q_stem = provider.canonical_hash({'query': q_text, 'kind': 'query', 'config': cfg})
    bad_q_path = q_dir / f'{q_stem}.npy'
    bad_q_path.mkdir()
    with pytest.raises(ValueError, match='ordinary regular file'):
        le.search_local_candidate(lib, q_text, candidate_id='qwen3-embedding-0.6b', encoder=enc)
    bad_q_path.rmdir()

    q_wlock = q_dir / 'writer.lock'
    q_wlock.symlink_to(sentinel)
    with pytest.raises(ValueError, match='ordinary regular file'):
        le.search_local_candidate(lib, q_text, candidate_id='qwen3-embedding-0.6b', encoder=enc)
    assert not sentinel.exists()
    q_wlock.unlink()

    # 3. Symlinked cache SQLite -wal sidecar is rejected cleanly!
    wal_path = cand_root / 'cache' / 'content.sqlite3-wal'
    wal_path.unlink(missing_ok=True)
    wal_path.symlink_to(sentinel)
    with pytest.raises(ValueError, match='ordinary file'):
        le.build_local_candidate_index(lib, 'qwen3-embedding-0.6b', encoder=enc, force=True)
    assert not sentinel.exists()
    wal_path.unlink()


def test_first_publish_lock_sh_race_and_retention_hardlinks_crash_recovery(tmp_path, monkeypatch):
    _install_socket_guard(monkeypatch)
    root = tmp_path / 'race-books'
    b1 = docx(root / 'B1' / 'B1.docx', [('Heading1', 'River'), 'Copper birds beside the clear river.'])
    lib = seed(root, [{'title': 'Race Book', 'author': 'A. Example', 'paths': [b1]}])
    spec = le.get_candidate('qwen3-embedding-0.6b')
    enc = FakeLocalEncoder(spec)
    cand_root = lib.state / 'semantic' / 'local-candidates' / 'qwen3-embedding-0.6b'

    # 1. First-publish TOCTOU: cand_root appears concurrently AFTER _candidate_reader yields False!
    # Verify both search_local_candidate and local_candidate_coverage re-enter and acquire LOCK_SH before reading.
    real_reader = le._candidate_reader
    lock_events: list[bool] = []
    published_once = {'done': False}

    @contextlib.contextmanager
    def racing_reader(path: Path, *, create: bool = False):
        with real_reader(path, create=create) as locked:
            lock_events.append(locked)
            if not locked and not published_once['done']:
                published_once['done'] = True
                le.build_local_candidate_index(lib, 'qwen3-embedding-0.6b', encoder=enc)
            yield locked

    monkeypatch.setattr(le, '_candidate_reader', racing_reader)
    cov = le.local_candidate_coverage(lib, 'qwen3-embedding-0.6b')
    assert cov['state'] == 'ready'
    assert lock_events == [False, True]

    # Reset cand_root and verify the exact same retry-with-LOCK_SH in search_local_candidate!
    shutil.rmtree(cand_root)
    lock_events.clear()
    published_once['done'] = False
    hits = le.search_local_candidate(lib, 'copper birds', candidate_id='qwen3-embedding-0.6b', encoder=enc)
    assert hits
    assert lock_events == [False, True]
    monkeypatch.setattr(le, '_candidate_reader', real_reader)

    # 2. Hardlink st_nlink accounting: external hardlink => 0 reclaimable for that shard!
    g2 = le.build_local_candidate_index(lib, 'qwen3-embedding-0.6b', encoder=enc, force=True)
    g3 = le.build_local_candidate_index(lib, 'qwen3-embedding-0.6b', encoder=enc, force=True)
    plan_base = le._plan_candidate_retention(cand_root)
    assert len(plan_base['removed_generation_ids']) == 1
    obsolete_usearch = next(Path(p) for p in plan_base['shard_paths'] if p.endswith('.usearch'))
    usearch_size = obsolete_usearch.stat().st_size

    ext_link = tmp_path / 'external_hardlink.usearch'
    os.link(obsolete_usearch, ext_link)
    plan_ext = le._plan_candidate_retention(cand_root)
    assert plan_ext['reclaimable_bytes'] == plan_base['reclaimable_bytes'] - usearch_size
    ext_link.unlink()

    # If TWO scheduled-for-deletion paths share one inode (st_nlink == 2), reclaimable_bytes counts it ONCE!
    obsolete_meta = next(Path(p) for p in plan_base['shard_paths'] if p.endswith('.json'))
    obsolete_journal = Path(str(obsolete_usearch).replace('.usearch', '.windows.sqlite3-journal'))
    os.link(obsolete_meta, obsolete_journal)
    plan_dup = le._plan_candidate_retention(cand_root)
    assert plan_dup['reclaimable_bytes'] == plan_base['reclaimable_bytes']
    obsolete_journal.unlink()

    # 3. Interrupted .generation.json* temp file inside a journaled non-retained gen dir
    #    + orphaned non-retained generation journal (missing dir) both clean up cleanly!
    interrupted_gid = 'lsem_' + '1' * 20
    interrupted_dir = cand_root / 'generations' / interrupted_gid
    interrupted_dir.mkdir(parents=True)
    (interrupted_dir / '.generation.jsonabc123').write_text('{partial', encoding='utf-8')
    le._begin_local_op(cand_root, 'generation', interrupted_gid, action='build')
    orphan_gid = 'lsem_' + '2' * 20
    le._begin_local_op(cand_root, 'generation', orphan_gid, action='delete')
    plan_recover = le._plan_candidate_retention(cand_root)
    assert plan_recover['uncertain'] is False
    assert interrupted_gid in plan_recover['removed_generation_ids']
    assert orphan_gid in plan_recover['removed_generation_ids']

    # 4. Corrupt current.json ({} and {"generation": null}) fails closed; zero deletions!
    curr_path = cand_root / 'current.json'
    orig_curr = curr_path.read_bytes()
    for bad_payload in ('{}\n', '{"generation": null}\n'):
        curr_path.write_text(bad_payload, encoding='utf-8')
        with pytest.raises(ValueError):
            le._plan_candidate_retention(cand_root)
        res_bad = le.compact_local_candidates(lib, apply=True)
        assert res_bad['applied'] is False
        assert interrupted_dir.exists()
        assert obsolete_usearch.exists()
    curr_path.write_bytes(orig_curr)

    # 5. Under uncertain=True, completed build journals are NOT deleted and applied is False!
    stale_op = le._local_op_path(cand_root, 'generation', g3['generation'])
    le._begin_local_op(cand_root, 'generation', g3['generation'], action='build')
    bad_sibling = cand_root / 'generations' / ('lsem_' + '9' * 20)
    bad_sibling.mkdir(parents=True)
    (bad_sibling / 'generation.json').write_text('{"bad": true}', encoding='utf-8')
    res_unc = le.compact_local_candidates(lib, apply=True)
    assert res_unc['applied'] is False
    assert res_unc['candidates']['qwen3-embedding-0.6b']['uncertain'] is True
    assert stale_op.exists()
    (bad_sibling / 'generation.json').unlink()
    bad_sibling.rmdir()

    # 6. Now compact cleanly: interrupted temp dir, orphan journal, stale build journal, and g1 all cleaned!
    res_ok = le.compact_local_candidates(lib, apply=True)
    assert res_ok['applied'] is True
    assert not interrupted_dir.exists()
    assert not le._local_op_path(cand_root, 'generation', interrupted_gid).exists()
    assert not le._local_op_path(cand_root, 'generation', orphan_gid).exists()
    assert not stale_op.exists()
    assert (cand_root / 'generations' / g2['generation']).is_dir()
    assert (cand_root / 'generations' / g3['generation']).is_dir()

    # 7. If rmdir() fails during Step 2, the delete journal MUST remain intact and applied is False!
    g4 = le.build_local_candidate_index(lib, 'qwen3-embedding-0.6b', encoder=enc, force=True)
    assert g4['changed'] is True
    orig_rmdir = Path.rmdir
    rmdir_injected = [False]

    def failing_rmdir(self: Path):
        if self.name == g2['generation']:
            rmdir_injected[0] = True
            raise OSError('simulated rmdir failure')
        return orig_rmdir(self)

    monkeypatch.setattr(Path, 'rmdir', failing_rmdir)
    res_rmdir = le.compact_local_candidates(lib, apply=True)
    assert rmdir_injected[0] is True
    assert res_rmdir['applied'] is False
    assert le._local_op_path(cand_root, 'generation', g2['generation']).is_file()
    monkeypatch.setattr(Path, 'rmdir', orig_rmdir)
    res_retry = le.compact_local_candidates(lib, apply=True)
    assert res_retry['applied'] is True
    assert not (cand_root / 'generations' / g2['generation']).exists()
    assert not le._local_op_path(cand_root, 'generation', g2['generation']).exists()


def test_multi_work_manifest_disk_estimate_partial_eval_report_and_surrogates(tmp_path, monkeypatch):
    _install_socket_guard(monkeypatch)
    # 1. Multi-work manifest peak estimate >= actual published generation.json + current.json bytes!
    root = tmp_path / 'multi-books'
    items = []
    for i in range(10):
        p = docx(root / f'B{i:02d}' / f'B{i:02d}.docx', [('Heading1', f'Section {i}'), f'Synthetic passage text number {i} about rivers and liturgy.'])
        items.append({'title': f'Multi Book {i:02d}', 'author': f'Author {i}', 'paths': [p]})
    lib = seed(root, items)
    spec = le.get_candidate('qwen3-embedding-0.6b')
    enc = FakeLocalEncoder(spec)
    full = le.build_local_candidate_index(lib, 'qwen3-embedding-0.6b', encoder=enc)
    subset_wids = sorted(full['works'])[:9]
    est = le.estimate_local_candidate_disk(lib, 'qwen3-embedding-0.6b', work_ids=subset_wids)
    assert est['noop'] is False
    assert est['rebuilt_works'] == 0
    narrowed = le.build_local_candidate_index(lib, 'qwen3-embedding-0.6b', encoder=enc, work_ids=subset_wids)
    cand_root = lib.state / 'semantic' / 'local-candidates' / 'qwen3-embedding-0.6b'
    actual_manifest_writes = (
        (cand_root / 'generations' / narrowed['generation'] / 'generation.json').stat().st_size
        + (cand_root / 'current.json').stat().st_size
    )
    assert est['estimated_peak_bytes'] >= actual_manifest_writes

    # 2. Unpaired UTF-16 surrogates rejected cleanly with ValueError across query, work_ids, spec, and JSON manifests!
    with pytest.raises(ValueError, match='unpaired surrogate'):
        le.search_local_candidate(lib, 'bad \ud800 query', candidate_id='qwen3-embedding-0.6b', encoder=enc)
    with pytest.raises(ValueError, match='unpaired surrogate'):
        le.estimate_local_candidate_disk(lib, 'qwen3-embedding-0.6b', work_ids=['bad_\ud800_wid'])
    bad_spec = le.LocalCandidateSpec(**{**spec.to_dict(), 'mrl_dimensions': spec.mrl_dimensions, 'query_prefix': 'bad\ud800:'})
    with pytest.raises(ValueError, match='unpaired surrogate'):
        le._validate_spec(bad_spec)

    curr_path = cand_root / 'current.json'
    orig_curr = curr_path.read_text(encoding='utf-8')
    curr_path.write_text(orig_curr.replace('"selected works"', '"selected \\uD800 works"'), encoding='utf-8')
    st_surr = le.local_candidate_coverage(lib, 'qwen3-embedding-0.6b')
    assert st_surr['state'] == 'error' and 'surrogate' in (st_surr['error'] or '').lower()
    with pytest.raises(ValueError, match='surrogate'):
        le.search_local_candidate(lib, 'rivers', candidate_id='qwen3-embedding-0.6b', encoder=enc)
    curr_path.write_text(orig_curr, encoding='utf-8')

    # 3. Bare-string local_candidates rejected by compare_plan_configurations!
    with pytest.raises(ValueError, match='not a single string'):
        ev.compare_plan_configurations(lib, local_candidates='qwen3-embedding-0.6b', save=False)  # type: ignore[arg-type]

    # 4. Subset warning fires for local:* and local_hybrid:* too (not just local_hybrid_rerank:*)!
    lib2, passages2, _ = _synthetic_benchmark_library(tmp_path / 'sub-warn', monkeypatch)
    q = 'copper birds beside the river'
    sem.search(lib2, q, limit=5)
    ev.add_query(lib2, q, query_type='direct', relevant_passage_ids=[passages2['Water and communal memory']['id']], status='approved', populate_candidates=False)
    monkeypatch.setattr(provider, 'embed_openai', lambda *a, **kw: pytest.fail('No paid requests'))
    wid_only = sorted(lib2._catalog()['works'])[0]
    le.build_local_candidate_index(lib2, 'qwen3-embedding-0.6b', encoder=enc, work_ids=[wid_only])
    with le.use_local_encoder('qwen3-embedding-0.6b', enc):
        rep_sub = ev.evaluate_golden_set(
            lib2,
            engines=['semantic', 'local:qwen3-embedding-0.6b', 'local_hybrid:qwen3-embedding-0.6b'],
            reranker='lexical',
            resamples=20,
            save=False,
        )
    warn_text = '\n'.join(rep_sub['warnings'])
    assert 'local:qwen3-embedding-0.6b' in warn_text
    assert 'local_hybrid:qwen3-embedding-0.6b' in warn_text

    # 5. Partial-failure format_report_text lists ONLY succeeded_engines and calls out failed local candidate!
    partial_rep = {
        'report_id': 'eval_partial',
        'query_count': 1,
        'answerable_query_count': 1,
        'no_support_query_count': 0,
        'paid_requests_made': 0,
        'config': {'ks': [1, 5]},
        'plan_configurations': {
            'openai_only': {'label': 'OpenAI-only', 'engine': 'semantic', 'included': True, 'succeeded': True},
            'openai_hybrid_rerank': {'label': 'OpenAI + fusion + rerank', 'engine': 'hybrid_rerank', 'included': True, 'succeeded': True},
            'local_hybrid_rerank': {
                'label': 'Local + fusion + rerank',
                'engines': ['local_hybrid_rerank:qwen3-embedding-0.6b', 'local_hybrid_rerank:arctic-embed-l-v2'],
                'succeeded_engines': ['local_hybrid_rerank:qwen3-embedding-0.6b'],
                'included': True,
                'succeeded': True,
            },
            'complete': True,
        },
        'engines': {},
    }
    text_out = evaluation_cli.format_report_text(partial_rep)
    assert 'Local + fusion + rerank (local_hybrid_rerank:qwen3-embedding-0.6b) (failed: local_hybrid_rerank:arctic-embed-l-v2)' in text_out


def test_fsync_dir_errnos_private_file_modes_and_fifo_rejection(tmp_path, monkeypatch):
    _install_socket_guard(monkeypatch)
    target_dir = tmp_path / 'fsync-dir'
    target_dir.mkdir()

    # 1. _fsync_dir ignores unsupported-fsync errnos (including ENOTSUP & EOPNOTSUPP separately on macOS)
    #    while NEVER swallowing EBADF, EROFS, EIO, ENOSPC, ELOOP, or ENOTDIR!
    for ignorable_name in ('EINVAL', 'EOPNOTSUPP', 'ENOTSUP'):
        err_no = getattr(errno, ignorable_name, None)
        if err_no is None:
            continue
        monkeypatch.setattr(os, 'fsync', lambda _fd, code=err_no: (_ for _ in ()).throw(OSError(code, ignorable_name)))
        le._fsync_dir(target_dir)

    for fatal_code in (errno.EBADF, errno.EROFS, errno.EIO, errno.ENOSPC):
        monkeypatch.setattr(os, 'fsync', lambda _fd, code=fatal_code: (_ for _ in ()).throw(OSError(code, 'fatal')))
        with pytest.raises(OSError) as exc_info:
            le._fsync_dir(target_dir)
        assert exc_info.value.errno == fatal_code
    monkeypatch.undo()
    _install_socket_guard(monkeypatch)

    symlink_dir = tmp_path / 'dir-link'
    symlink_dir.symlink_to(target_dir, target_is_directory=True)
    with pytest.raises(ValueError, match='ordinary directory'):
        le._fsync_dir(symlink_dir)

    plain_file = tmp_path / 'not-a-dir.txt'
    plain_file.write_text('hello', encoding='utf-8')
    with pytest.raises(ValueError, match='ordinary directory'):
        le._fsync_dir(plain_file)

    # 2. Every newly created private file under local-candidates/<id> has strict 0o600 permissions!
    root = tmp_path / 'mode-books'
    b1 = docx(root / 'B1' / 'B1.docx', [('Heading1', 'River'), 'Copper birds beside the quiet river.'])
    lib = seed(root, [{'title': 'Mode Book', 'author': 'A. Example', 'paths': [b1]}])
    spec = le.get_candidate('qwen3-embedding-0.6b')
    enc = FakeLocalEncoder(spec)
    le.build_local_candidate_index(lib, 'qwen3-embedding-0.6b', encoder=enc)
    assert le.search_local_candidate(lib, 'copper birds', candidate_id='qwen3-embedding-0.6b', encoder=enc)

    cand_root = lib.state / 'semantic' / 'local-candidates' / 'qwen3-embedding-0.6b'
    checked_files: list[str] = []
    for item in sorted(cand_root.rglob('*')):
        if item.is_file() and not item.is_symlink():
            mode = stat.S_IMODE(item.lstat().st_mode)
            assert mode == 0o600, f'Expected 0o600 on {item.relative_to(cand_root)}, got {oct(mode)}'
            checked_files.append(item.name)
    assert 'writer.lock' in checked_files
    assert 'readers.lock' in checked_files
    assert 'content.sqlite3' in checked_files
    assert 'current.json' in checked_files
    assert 'generation.json' in checked_files
    assert any(name.endswith('.usearch') for name in checked_files)
    assert any(name.endswith('.windows.sqlite3') for name in checked_files)
    assert any(name.endswith('.npy') for name in checked_files)

    # 3. FIFO at current.json or writer.lock is rejected immediately via O_NOFOLLOW|O_NONBLOCK + S_ISREG (no hang!).
    fifo_path = tmp_path / 'pipe-node'
    os.mkfifo(fifo_path)
    with pytest.raises(ValueError, match='ordinary regular file'):
        le._read_json_strict_dict(fifo_path)
    with pytest.raises(ValueError, match='ordinary regular file'):
        le._open_regular_nofollow(fifo_path, os.O_WRONLY)


def test_control_chars_malformed_journals_usearch_keys_and_fsync_before_journal_delete(tmp_path, monkeypatch):
    _install_socket_guard(monkeypatch)
    root = tmp_path / 'hardened-books'
    b1 = docx(root / 'B1' / 'B1.docx', [('Heading1', 'River'), 'Copper birds gather beside the river.'])
    lib = seed(root, [{'title': 'Hardened Book', 'author': 'A. Example', 'paths': [b1]}])
    spec = le.get_candidate('qwen3-embedding-0.6b')
    enc = FakeLocalEncoder(spec)
    built = le.build_local_candidate_index(lib, 'qwen3-embedding-0.6b', encoder=enc)
    cand_root = lib.state / 'semantic' / 'local-candidates' / 'qwen3-embedding-0.6b'
    wid = sorted(built['works'])[0]

    # 1. Control characters (< 32 and DEL 127) rejected across IDs, specs, encoders, queries, work_ids, device, and eval.
    for bad_id in ('qwen3\x00bad', 'qwen3\x7fbad', 'qwen3\nbad', 'a..b'):
        with pytest.raises(ValueError):
            le.get_candidate(bad_id)
    for bad_model in ('Qwen/Bad\x07Model', 'Qwen/Bad\x7fModel', '\nQwen/GoodModel'):
        with pytest.raises(ValueError):
            le._validate_model_id(bad_model)
    with pytest.raises(ValueError, match='control characters'):
        le._validate_spec(le.LocalCandidateSpec(**{**spec.__dict__, 'license': 'Apache\x7f2.0'}))
    with pytest.raises(ValueError, match='control characters'):
        le.search_local_candidate(lib, 'copper\x00birds', candidate_id='qwen3-embedding-0.6b', encoder=enc)
    with pytest.raises(ValueError, match='control characters'):
        le.search_local_candidate(lib, 'copper\x7fbirds', candidate_id='qwen3-embedding-0.6b', encoder=enc)
    with pytest.raises(ValueError, match='control characters'):
        le.build_local_candidate_index(lib, 'qwen3-embedding-0.6b', encoder=enc, work_ids=[f'{wid}\x07'])
    with pytest.raises(ValueError, match='control characters'):
        le.build_local_candidate_index(lib, 'qwen3-embedding-0.6b', encoder=enc, device='cpu\x7f')
    with pytest.raises(ValueError, match='control characters'):
        ev.compare_plan_configurations(lib, local_candidates=['qwen3-embedding-0.6b\n'], save=False)

    bad_dev_enc = FakeLocalEncoder(spec)
    bad_dev_enc.device = 'cpu\x00bad'
    with pytest.raises(ValueError, match='control characters'):
        le._validate_encoder_for_spec(bad_dev_enc, spec)

    # 2. Malformed journal inside operations/ fails closed in BOTH estimate and build (including force=True)!
    ops_dir = cand_root / 'operations'
    ops_dir.mkdir(exist_ok=True)
    bad_journal = ops_dir / 'corrupt-journal.json'
    bad_journal.write_text('{not json', encoding='utf-8')
    with pytest.raises(ValueError, match='invalid or unreadable journals'):
        le.estimate_local_candidate_disk(lib, 'qwen3-embedding-0.6b')
    with pytest.raises(ValueError, match='invalid or unreadable journals'):
        le.build_local_candidate_index(lib, 'qwen3-embedding-0.6b', encoder=enc, force=True)
    bad_journal.unlink()

    # 3. Tampered USearch index with shifted keys (key 99 instead of 0) and matching SHA-256 fails _verify_shard_integrity!
    from usearch.index import Index

    entry = dict(built['works'][wid])
    idx_path = cand_root / entry['index_file']
    win_path = cand_root / entry['windows_file']
    orig_idx_bytes = idx_path.read_bytes()
    shifted = Index(ndim=spec.dimensions, metric='cos', dtype='f32')
    shifted.add(np.array([99], dtype=np.uint64), np.ones((1, spec.dimensions), dtype=np.float32) / np.sqrt(spec.dimensions))
    shifted.save(str(idx_path))
    shifted.reset()
    shifted_sha = le._sha256_file(idx_path)
    shifted_entry = {**entry, 'index_bytes': idx_path.stat().st_size, 'index_sha256': shifted_sha}
    with open_sqlite(win_path) as wdb:
        orig_meta_sha = wdb.execute("SELECT value FROM metadata WHERE key='index_sha256'").fetchone()[0]
        wdb.execute("UPDATE metadata SET value=? WHERE key='index_sha256'", (shifted_sha,))
        wdb.commit()
    ok_keys, key_err = le._verify_shard_integrity(cand_root, shifted_entry, work_id=wid, spec=spec, config_hash=built['config_hash'])
    assert ok_keys is False and 'ordinal range' in (key_err or '')
    # Restore intact shard bytes and SQLite metadata.
    idx_path.write_bytes(orig_idx_bytes)
    with open_sqlite(win_path) as wdb:
        wdb.execute("UPDATE metadata SET value=? WHERE key='index_sha256'", (orig_meta_sha,))
        wdb.commit()
    # Non-canonical shard path in manifest is also rejected!
    noncanon = {**entry, 'index_file': 'shards/other.usearch'}
    ok_canon, canon_err = le._verify_shard_integrity(cand_root, noncanon, work_id=wid, spec=spec, config_hash=built['config_hash'])
    assert ok_canon is False and 'disagree with shard_id' in (canon_err or '')

    # 4. Compaction calls _fsync_dir on gens_dir and shards_dir AFTER removing the obsolete gen dir
    #    and ALL paired shard files (.usearch, .windows.sqlite3, .json) and BEFORE removing deletion journals,
    #    and skips traversal-like directory names (a..b) under local-candidates/.
    le.build_local_candidate_index(lib, 'qwen3-embedding-0.6b', encoder=enc, force=True)
    le.build_local_candidate_index(lib, 'qwen3-embedding-0.6b', encoder=enc, force=True)
    obsolete_gid = built['generation']
    obsolete_sid = built['works'][wid]['shard_id']
    obsolete_gen_dir = cand_root / 'generations' / obsolete_gid
    obsolete_shard_files = (
        cand_root / 'shards' / f'{obsolete_sid}.usearch',
        cand_root / 'shards' / f'{obsolete_sid}.windows.sqlite3',
        cand_root / 'shards' / f'{obsolete_sid}.json',
    )
    assert obsolete_gen_dir.is_dir()
    assert all(p.is_file() for p in obsolete_shard_files)

    traversal_dir = lib.state / 'semantic' / 'local-candidates' / 'a..b'
    traversal_dir.mkdir(exist_ok=True)
    events: list[tuple[str, str, bool | str]] = []
    real_fsync_dir = le._fsync_dir
    real_finish = le._finish_local_op

    def spy_fsync_dir(path: Path) -> None:
        real_fsync_dir(path)
        if path == cand_root / 'generations':
            events.append(('fsync_dir', 'generations', not obsolete_gen_dir.exists()))
        elif path == cand_root / 'shards':
            events.append(('fsync_dir', 'shards', all(not p.exists() for p in obsolete_shard_files)))
        else:
            events.append(('fsync_dir', path.name, True))

    def spy_finish(root_p: Path, kind: str, identity: str) -> None:
        events.append(('finish_op', kind, identity))
        real_finish(root_p, kind, identity)

    monkeypatch.setattr(le, '_fsync_dir', spy_fsync_dir)
    monkeypatch.setattr(le, '_finish_local_op', spy_finish)
    comp = le.compact_local_candidates(lib, apply=True)
    assert comp['applied'] is True
    assert comp['candidates']['a..b'] == {'applied': False, 'skipped': True}
    gen_finish_idx = events.index(('finish_op', 'generation', obsolete_gid))
    shard_finish_idx = events.index(('finish_op', 'shard', obsolete_sid))
    assert ('fsync_dir', 'generations', True) in events[:gen_finish_idx]
    assert ('fsync_dir', 'shards', True) in events[:shard_finish_idx]
    traversal_dir.rmdir()


def test_local_candidate_hybrid_fusion_truthfulness_sharded_exact_metrics_and_cli_flags(tmp_path, monkeypatch):
    _install_socket_guard(monkeypatch)
    root = tmp_path / 'truth-books'
    b1 = docx(root / 'B1' / 'B1.docx', [('Heading1', 'River'), 'Copper birds gather beside the river at dawn.'])
    lib = seed(root, [{'title': 'Truth Book', 'author': 'A. Example', 'paths': [b1]}])

    # 1. Unbuilt --local-candidate with hybrid=True falls back to exact-only AND reports hybrid_fusion=False!
    res_unbuilt = lib.search('copper birds', local_candidate='qwen3-embedding-0.6b', hybrid=True, rerank=True, reranker='lexical')
    assert res_unbuilt['hybrid']['enabled'] is True
    assert res_unbuilt['hybrid']['hybrid_fusion'] is False
    assert res_unbuilt['coverage']['semantic']['candidate_id'] == 'qwen3-embedding-0.6b'
    assert any('Semantic search unavailable' in w for w in res_unbuilt['warnings'])

    # CLI text output prints "Exact-only rank fusion" on unbuilt fallback.
    monkeypatch.setattr(
        sys,
        'argv',
        ['library', '--root', str(lib.root), 'search', 'copper birds', '--local-candidate', 'qwen3-embedding-0.6b', '--hybrid'],
    )
    out_buf = io.StringIO()
    monkeypatch.setattr(sys, 'stdout', out_buf)
    assert cli_main() == 0
    assert 'Exact-only rank fusion' in out_buf.getvalue()

    # With _require_semantic=True, unbuilt local candidate raises directly without silent fallback!
    with pytest.raises(ValueError, match='has not been built'):
        lib.search('copper birds', local_candidate='qwen3-embedding-0.6b', hybrid=True, _require_semantic=True)

    # 2. Build local candidate -> hybrid_fusion=True on normal query, False on punctuation-only query, omitted when hybrid=False.
    spec = le.get_candidate('qwen3-embedding-0.6b')
    enc = FakeLocalEncoder(spec)
    le.build_local_candidate_index(lib, 'qwen3-embedding-0.6b', encoder=enc)
    with le.use_local_encoder('qwen3-embedding-0.6b', enc):
        res_built = lib.search('copper birds', local_candidate='qwen3-embedding-0.6b', hybrid=True, rerank=True, reranker='lexical')
        assert res_built['hybrid']['enabled'] is True
        assert res_built['hybrid']['hybrid_fusion'] is True

        res_punct = lib.search('??? !!!', local_candidate='qwen3-embedding-0.6b', hybrid=True, rerank=True, reranker='lexical')
        assert res_punct['hybrid']['enabled'] is True
        assert res_punct['hybrid']['hybrid_fusion'] is False

        res_no_hybrid = lib.search('copper birds', local_candidate='qwen3-embedding-0.6b', hybrid=False)
        assert 'hybrid' not in res_no_hybrid

    # 3. Sharded exact index reports non-zero index_size_bytes in evaluation index_metrics!
    exact_spec = next(s for s in ev._resolve_engines(['exact'], None))
    exact_metrics = ev._collect_engine_index_metrics(lib, exact_spec)
    assert exact_metrics is not None
    assert exact_metrics['storage_layout'] == 'sharded_v1'
    assert exact_metrics['index_size_bytes'] > 0

    # 4. local-embed CLI rejects inapplicable flags across read-only & download actions.
    for bad_argv in (
        ['--root', str(lib.root), 'local-embed', 'candidates', '--device', 'cpu'],
        ['--root', str(lib.root), 'local-embed', 'status', '--batch-size', '8'],
        ['--root', str(lib.root), 'local-embed', 'estimate', 'qwen3-embedding-0.6b', '--batch-size', '8'],
        ['--root', str(lib.root), 'local-embed', 'download', 'qwen3-embedding-0.6b', '--confirm-download', '--device', 'cpu'],
    ):
        with pytest.raises(ValueError):
            cli_run(parser().parse_args(bad_argv))


def test_manifest_config_parity_shard_entry_bindings_and_nested_symlink_cache_dir(tmp_path, monkeypatch):
    _install_socket_guard(monkeypatch)
    root = tmp_path / 'parity-books'
    b1 = docx(root / 'B1' / 'B1.docx', [('Heading1', 'River'), 'Copper birds gather beside the river at dawn.'])
    lib = seed(root, [{'title': 'Parity Book', 'author': 'A. Example', 'paths': [b1]}])

    custom_spec = le.LocalCandidateSpec(
        id='prefix-drift-candidate',
        model_id='example/prefix-drift',
        revision='b' * 40,
        license='Apache-2.0',
        dimensions=64,
        mrl_dimensions=(32, 64),
        max_seq_length=512,
        window_max_tokens=128,
        window_overlap_tokens=16,
        architecture='TestModel',
        model_type='test',
        pooling='mean',
        parameters=1000,
        weight_format='safetensors',
        weight_dtype='float32',
        weight_bytes=4096,
        estimated_model_memory_bytes=8192,
        query_prefix='A: ',
    )

    class SmallEncoder(FakeLocalEncoder):
        def _vectorize(self, texts: list[str], *, is_query: bool) -> np.ndarray:
            arr = np.ones((len(texts), self.dimensions), dtype=np.float32)
            return arr / np.linalg.norm(arr, axis=1, keepdims=True)

    le.register_candidate(custom_spec, replace=True)
    try:
        enc_a = SmallEncoder(custom_spec)
        built = le.build_local_candidate_index(lib, custom_spec.id, encoder=enc_a)
        cand_root = lib.state / 'semantic' / 'local-candidates' / custom_spec.id
        curr_path = cand_root / 'current.json'
        orig_curr = json.loads(curr_path.read_text(encoding='utf-8'))
        wid = sorted(built['works'])[0]

        # 1a. Tampered config_hash in current.json MUST fail coverage, search, and retention!
        bad_hash = json.loads(json.dumps(orig_curr))
        bad_hash['config_hash'] = '0' * 64
        curr_path.write_text(json.dumps(bad_hash), encoding='utf-8')
        st_hash = le.local_candidate_coverage(lib, custom_spec.id)
        assert st_hash['state'] == 'error' and 'config_hash' in (st_hash['error'] or '')
        with pytest.raises(ValueError, match='config_hash'):
            le.search_local_candidate(lib, 'copper birds', candidate_id=custom_spec.id, encoder=enc_a)
        with pytest.raises(ValueError, match='config_hash'):
            le._plan_candidate_retention(cand_root)
        curr_path.write_text(json.dumps(orig_curr), encoding='utf-8')

        # 1b. Changing candidate query_prefix ("A: " -> "B: ") MUST invalidate manifest parity until rebuilt!
        drifted_spec = le.LocalCandidateSpec(**{**custom_spec.__dict__, 'query_prefix': 'B: '})
        le.register_candidate(drifted_spec, replace=True)
        enc_b = SmallEncoder(drifted_spec)
        st_drift = le.local_candidate_coverage(lib, drifted_spec.id)
        assert st_drift['state'] == 'error' and 'pinned candidate configuration' in (st_drift['error'] or '')
        with pytest.raises(ValueError, match='pinned candidate configuration'):
            le.search_local_candidate(lib, 'copper birds', candidate_id=drifted_spec.id, encoder=enc_b)
        rebuilt_b = le.build_local_candidate_index(lib, drifted_spec.id, encoder=enc_b)
        assert rebuilt_b['changed'] is True and rebuilt_b['rebuilt_works'] == 1
        assert le.local_candidate_coverage(lib, drifted_spec.id)['state'] == 'ready'

        # 2. Tampered shard path or entry-field bindings MUST fail _validate_generation_manifest (spec=spec & spec=None)
        #    and trigger uncertain=True in _plan_candidate_retention for sibling generations!
        valid_manifest = json.loads(curr_path.read_text(encoding='utf-8'))
        entry_mutations = (
            lambda d: d['works'][wid].__setitem__('index_file', 'shards/evil_other.usearch'),
            lambda d: d['works'][wid].__setitem__('windows_file', 'shards/evil_other.windows.sqlite3'),
            lambda d: d['works'][wid].__setitem__('meta_file', 'shards/evil_other.json'),
            lambda d: d['works'][wid].__setitem__('work_id', 'work_different'),
            lambda d: d['works'][wid].__setitem__('candidate_id', 'other-candidate'),
            lambda d: d['works'][wid].__setitem__('config_hash', '0' * 64),
            lambda d: d['works'][wid].__setitem__('dimensions', 32),
        )
        for mutate in entry_mutations:
            tampered = json.loads(json.dumps(valid_manifest))
            mutate(tampered)
            with pytest.raises(ValueError):
                le._validate_generation_manifest(cand_root, tampered, spec=drifted_spec)
            with pytest.raises(ValueError):
                le._validate_generation_manifest(cand_root, tampered, spec=None)

        # Tampering an older sibling generation's shard path forces retention into uncertain=True (zero deletions).
        sib_gid = built['generation']
        sib_path = cand_root / 'generations' / sib_gid / 'generation.json'
        orig_sib = sib_path.read_bytes()
        tampered_sib = json.loads(orig_sib)
        tampered_sib['works'][wid]['index_file'] = 'shards/evil_other.usearch'
        sib_path.write_text(json.dumps(tampered_sib), encoding='utf-8')
        plan_unc = le._plan_candidate_retention(cand_root)
        assert plan_unc['uncertain'] is True
        assert plan_unc['removed_generation_ids'] == []
        sib_path.write_bytes(orig_sib)
    finally:
        le.unregister_candidate(custom_spec.id)

    # 3. Symlinked parent directory (and dangling/file parent) with non-existent nested cache leaf MUST fail closed!
    outside_hf = tmp_path / 'outside-hf'
    outside_hf.mkdir()
    sym_parent = tmp_path / 'sym-hf-parent'
    sym_parent.symlink_to(outside_hf, target_is_directory=True)
    dangling_parent = tmp_path / 'dangling-hf-parent'
    dangling_parent.symlink_to(tmp_path / 'does-not-exist')
    file_parent = tmp_path / 'file-hf-parent'
    file_parent.write_text('not a dir', encoding='utf-8')

    hub_called = {'count': 0}
    fake_hub = ModuleType('huggingface_hub')

    def spy_download(**_kwargs):
        hub_called['count'] += 1
        raise AssertionError('snapshot_download must never be called for symlinked/non-dir cache ancestors!')

    fake_hub.snapshot_download = spy_download  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, 'huggingface_hub', fake_hub)
    monkeypatch.setattr(le, '_package_available', lambda _name: True)

    for bad_cache in (
        sym_parent / 'nested_cache',
        sym_parent / 'deep' / 'nested_cache',
        dangling_parent / 'nested_cache',
        file_parent / 'nested_cache',
    ):
        with pytest.raises(ValueError, match='ordinary directory'):
            le._validate_cache_dir(bad_cache)
        with pytest.raises(ValueError, match='ordinary directory'):
            le.download_candidate_model(
                'qwen3-embedding-0.6b',
                confirm_download=True,
                cache_dir=bad_cache,
                free_space=lambda _p: 50_000_000_000,
            )
    # Default HF_HUB_CACHE env var pointing beneath a symlinked parent is ALSO rejected before contacting Hub!
    monkeypatch.setenv('HF_HUB_CACHE', str(sym_parent / 'env_nested_cache'))
    with pytest.raises(ValueError, match='ordinary directory'):
        le.download_candidate_model(
            'qwen3-embedding-0.6b',
            confirm_download=True,
            free_space=lambda _p: 50_000_000_000,
        )
    assert hub_called['count'] == 0


def test_unreadable_dir_no_permission_leak_tampered_shard_sizes_and_streaming_strict_json(tmp_path, monkeypatch):
    _install_socket_guard(monkeypatch)
    root = tmp_path / 'delta-books'
    b1 = docx(root / 'B1' / 'B1.docx', [('Heading1', 'River'), 'Copper birds gather beside the river at dawn.'])
    b2 = docx(root / 'B2' / 'B2.docx', [('Heading1', 'Liturgy'), 'Repeated liturgy trains shared attention through silence.'])
    lib = seed(root, [
        {'title': 'Delta One', 'author': 'A. Example', 'paths': [b1]},
        {'title': 'Delta Two', 'author': 'B. Example', 'paths': [b2]},
    ])
    spec = le.get_candidate('qwen3-embedding-0.6b')
    enc = FakeLocalEncoder(spec)
    built = le.build_local_candidate_index(lib, 'qwen3-embedding-0.6b', encoder=enc)
    cand_root = lib.state / 'semantic' / 'local-candidates' / 'qwen3-embedding-0.6b'
    wid = sorted(built['works'])[0]

    # 1. chmod 0o000 on cand_root MUST NOT leak raw PermissionError from coverage, status, search, or estimate!
    if os.geteuid() != 0:
        os.chmod(cand_root, 0o000)
        try:
            cov_unreadable = le.local_candidate_coverage(lib, 'qwen3-embedding-0.6b')
            assert cov_unreadable['state'] == 'error' and cov_unreadable['error']
            st_unreadable = le.local_candidate_status(lib, 'qwen3-embedding-0.6b', check_download=False)
            assert st_unreadable['state'] == 'error' and st_unreadable['error']
            with pytest.raises(ValueError):
                le.search_local_candidate(lib, 'copper birds', candidate_id='qwen3-embedding-0.6b', encoder=enc)
            with pytest.raises(ValueError):
                le.estimate_local_candidate_disk(lib, 'qwen3-embedding-0.6b')
        finally:
            os.chmod(cand_root, 0o700)

    # 2. Tampering manifest index_bytes=1, windows_bytes=1 on a large (~2 MB) on-disk shard MUST NOT
    #    shrink estimate_local_candidate_disk below actual on-disk empirical size!
    idx_path = cand_root / built['works'][wid]['index_file']
    orig_idx_bytes = idx_path.read_bytes()
    curr_path = cand_root / 'current.json'
    orig_curr_text = curr_path.read_text(encoding='utf-8')
    try:
        # Pad the on-disk shard to ~2 MB and compare honest manifest estimate vs tampered tiny manifest.
        padded_bytes = orig_idx_bytes + b'\x00' * (2_000_000 - len(orig_idx_bytes))
        idx_path.write_bytes(padded_bytes)
        honest_manifest = json.loads(orig_curr_text)
        honest_manifest['works'][wid]['index_bytes'] = len(padded_bytes)
        curr_path.write_text(json.dumps(honest_manifest), encoding='utf-8')
        est_honest = le.estimate_local_candidate_disk(lib, 'qwen3-embedding-0.6b', force=True)

        tampered_manifest = json.loads(orig_curr_text)
        tampered_manifest['works'][wid]['index_bytes'] = 1
        tampered_manifest['works'][wid]['windows_bytes'] = 1
        curr_path.write_text(json.dumps(tampered_manifest), encoding='utf-8')
        est_tampered = le.estimate_local_candidate_disk(lib, 'qwen3-embedding-0.6b', force=True)
        assert est_tampered['estimated_shard_bytes'] == est_honest['estimated_shard_bytes']
        assert est_tampered['estimated_shard_bytes'] >= 2_000_000
    finally:
        idx_path.write_bytes(orig_idx_bytes)
        curr_path.write_text(orig_curr_text, encoding='utf-8')

    # 3. Streaming cursor (zero .fetchall()), text-free estimate inputs, and strict non-finite JSON checks!
    _, text_free_works, _ = le._collect_work_inputs(lib, include_text=False, window_max_tokens=spec.window_max_tokens)
    _, full_text_works, _ = le._collect_work_inputs(lib, include_text=True, window_max_tokens=spec.window_max_tokens)
    assert set(text_free_works) == set(full_text_works)
    for w_key in text_free_works:
        assert 'passages' not in text_free_works[w_key]
        assert text_free_works[w_key]['fingerprint'] == full_text_works[w_key]['fingerprint']
        assert text_free_works[w_key]['estimated_windows'] >= 1

    # Verify estimate_local_candidate_disk and build_local_candidate_index NEVER call cursor.fetchall().
    orig_db_fn = lib._db

    class NoFetchAllCursor:
        def __init__(self, inner):
            self._inner = inner

        def __iter__(self):
            return iter(self._inner)

        def fetchall(self):
            raise AssertionError('Local embedding collection/build must stream cursor rows without fetchall()!')

        def __getattr__(self, name):
            return getattr(self._inner, name)

    class NoFetchAllDb:
        def __init__(self, inner):
            self._inner = inner

        def __enter__(self):
            self._inner.__enter__()
            return self

        def __exit__(self, *args):
            return self._inner.__exit__(*args)

        def execute(self, sql, params=()):
            return NoFetchAllCursor(self._inner.execute(sql, params))

    monkeypatch.setattr(lib, '_db', lambda: NoFetchAllDb(orig_db_fn()))
    est_stream = le.estimate_local_candidate_disk(lib, 'qwen3-embedding-0.6b', force=True)
    assert est_stream['rebuilt_works'] == 2
    built_stream = le.build_local_candidate_index(lib, 'qwen3-embedding-0.6b', encoder=enc, force=True)
    assert built_stream['changed'] is True and built_stream['rebuilt_works'] == 2
    monkeypatch.setattr(lib, '_db', orig_db_fn)

    # Non-finite JSON (NaN) in cached segmentation row is rejected cleanly by _window_passage!
    cache = le._open_local_cache(cand_root)
    try:
        title = 'Delta One'
        heading = 'River'
        text = 'Copper birds gather beside the river at dawn.'
        sig = provider.canonical_hash({
            'title': title,
            'heading': heading,
            'text': text,
            'window_max_tokens': spec.window_max_tokens,
            'window_overlap_tokens': spec.window_overlap_tokens,
            'passage_prefix': spec.passage_prefix,
            'tokenizer': le.OFFLINE_TOKENIZER_REVISION,
        })
        cache.execute('INSERT OR REPLACE INTO segmentation VALUES(?, ?)', (sig, '[{"char_start": NaN}]'))
        cache.commit()
        with pytest.raises(ValueError, match='Non-finite JSON constant'):
            le._window_passage(cache, spec, enc, title, heading, text)
    finally:
        cache.close()

    # Non-finite JSON (Infinity) in passage row['data'] is rejected cleanly by _collect_work_inputs!
    class NaNPassageDb:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, _sql, _params=()):
            return iter([{
                'id': 'p_bad',
                'work_id': wid,
                'section_id': 's_bad',
                'heading': 'Bad',
                'text': 'Some text',
                'data': '{"file_ids": [], "score": Infinity}',
                'title': 'Bad Title',
            }])

    monkeypatch.setattr(lib, '_db', lambda: NaNPassageDb())
    with pytest.raises(ValueError, match='Non-finite JSON constant'):
        le._collect_work_inputs(lib, include_text=False)
    monkeypatch.setattr(lib, '_db', orig_db_fn)


def test_reconciliation_agent_cli_eval_parity_two_pass_retention_deep_json_and_root_safe_errors(
    tmp_path, monkeypatch, capsys
):
    from book_library import ai_permissions
    from book_library.agent_checkpoint import PolicyRefusalError

    _install_socket_guard(monkeypatch)
    monkeypatch.delenv('LIBRARY_AGENT_NAME', raising=False)
    monkeypatch.delenv('LIBRARY_PROJECT', raising=False)

    root = tmp_path / 'reconcile-books'
    long_text = (
        'Copper birds gather beside the quiet river at dawn and sing over the stones. ' * 25
    ).strip()
    b1 = docx(root / 'B1' / 'B1.docx', [('Heading1', 'River'), long_text])
    b2 = docx(root / 'B2' / 'B2.docx', [('Heading1', 'Lantern'), 'Silver lanterns light the narrow bridge at dusk.'])
    lib = seed(root, [
        {'title': 'River Study', 'author': 'A. Example', 'paths': [b1]},
        {'title': 'Bridge Study', 'author': 'B. Example', 'paths': [b2]},
    ])
    spec = le.get_candidate('qwen3-embedding-0.6b')
    enc = FakeLocalEncoder(spec)
    le.build_local_candidate_index(lib, spec.id, encoder=enc)
    cand_root = lib.state / 'semantic' / 'local-candidates' / spec.id

    # 1. Library.search rejects conflicting engine + local_candidate in Python API too.
    with pytest.raises(ValueError, match='Do not combine local_candidate'):
        lib.search('copper birds', engine='exact', local_candidate=spec.id)

    # 2. Eval parity: local_hybrid:* and local_hybrid_rerank:* enforce max_k=30 (matching exact/hybrid)
    #    and use post-selection _hits_from_search_result + fail closed when hybrid_fusion is False.
    engines_map = ev._local_candidate_engine_specs()
    assert engines_map[f'local_hybrid:{spec.id}'].max_k == 30
    assert engines_map[f'local_hybrid_rerank:{spec.id}'].max_k == 30

    with le.use_local_encoder(spec.id, enc):
        res_search = lib.search('copper birds', local_candidate=spec.id, hybrid=True, rerank=True, reranker='lexical')
        expected_hits, expected_direct = ev._hits_from_search_result(res_search, 10)
        p_id = expected_hits[0].passage_id
        ev.add_query(
            lib,
            'copper birds',
            query_type='direct',
            relevant_passage_ids=[p_id],
            status='approved',
            populate_candidates=False,
        )
        with pytest.raises(ValueError, match='exceeds engine.*limit of 30'):
            ev.evaluate_golden_set(
                lib,
                engines=[f'local_hybrid_rerank:{spec.id}'],
                ks=(1, 31),
                resamples=0,
                save=False,
            )
        rep = ev.evaluate_golden_set(
            lib,
            engines=[f'local_hybrid_rerank:{spec.id}'],
            ks=(1, 5),
            resamples=0,
            strict=True,
            save=False,
        )
        eng_rep = rep['engines'][f'local_hybrid_rerank:{spec.id}']
        assert eng_rep['metadata']['coverage_books'] == 2
        assert eng_rep['metadata']['total_books'] == 2
        assert rep['details'][0]['top_passage_ids'] == [h.passage_id for h in expected_hits[:5]]
        assert rep['details'][0]['direct_count'] == expected_direct

        # Hybrid fallback with hybrid_fusion=False MUST fail closed in local hybrid runner.
        orig_search = lib.search
        monkeypatch.setattr(
            lib,
            'search',
            lambda *a, **kw: {'direct': [], 'connections': [], 'warnings': [], 'hybrid': {'enabled': True, 'hybrid_fusion': False}},
        )
        with pytest.raises(ValueError, match='active semantic fusion'):
            engines_map[f'local_hybrid_rerank:{spec.id}'].runner(lib, 'copper birds', 5, {})
        monkeypatch.setattr(lib, 'search', orig_search)

    # 3. eval CLI _forbid_unsupported rejects --plan-comparison and --local-candidate on non-run actions.
    with pytest.raises(ValueError, match='--plan-comparison'):
        cli_run(parser().parse_args(['--root', str(lib.root), 'eval', 'status', '--plan-comparison']))
    with pytest.raises(ValueError, match='--local-candidate'):
        cli_run(parser().parse_args(['--root', str(lib.root), 'eval', 'baseline', '--local-candidate', spec.id]))

    # 4. Agent CLI governance for local-embed and search --local-candidate.
    works = lib.books()
    river_wid = next(w['id'] for w in works if w['title'] == 'River Study')
    ai_permissions.set_work_permission(
        lib,
        river_wid,
        'local_only',
        reason='Synthetic license restriction for excerpt bounding test.',
        origin='user_choice',
    )
    course_open = lib.create_course(term='Spring 2027', title='Open Seminar')
    proj_open = lib.create_project(title='Open Study', course_id=course_open['id'])
    course_no_sem = lib.create_course(
        term='Spring 2027',
        title='Exact Only Seminar',
        ai_policy_restrictions={'forbid_semantic_search': True},
    )
    proj_no_sem = lib.create_project(title='Exact Only Study', course_id=course_no_sem['id'])
    course_local = lib.create_course(
        term='Spring 2027',
        title='Local Only Seminar',
        ai_policy_restrictions={'require_local_only': True},
    )
    proj_local = lib.create_project(title='Local Only Study', course_id=course_local['id'])
    course_ban = lib.create_course(
        term='Spring 2027',
        title='No AI Seminar',
        ai_policy_restrictions={'forbid_all_ai': True},
    )
    proj_ban = lib.create_project(title='No AI Study', course_id=course_ban['id'])

    monkeypatch.setenv('LIBRARY_AGENT_NAME', 'codex')
    monkeypatch.setenv('LIBRARY_PROJECT', proj_open['id'])

    # Mutating local-embed actions are strictly author-only in Agent CLI mode.
    for mut_args in (
        ['local-embed', 'download', spec.id, '--confirm-download'],
        ['local-embed', 'build', spec.id],
    ):
        with pytest.raises(PolicyRefusalError) as refusal:
            cli_run(parser().parse_args(['--root', str(lib.root), *mut_args]))
        assert refusal.value.refusal['rule'] == 'author_only_governance'
        assert refusal.value.refusal['override_allowed'] is False

    # Read-only local-embed actions work when project policy allows AI.
    cand_out = cli_run(parser().parse_args(['--root', str(lib.root), 'local-embed', 'candidates']))
    assert len(cand_out['candidates']) >= 2
    st_out = cli_run(parser().parse_args(['--root', str(lib.root), 'local-embed', 'status', spec.id]))
    assert st_out['state'] == 'ready'
    est_out = cli_run(parser().parse_args(['--root', str(lib.root), 'local-embed', 'estimate', spec.id]))
    assert est_out['candidate_id'] == spec.id

    # search --local-candidate works when permitted and STILL enforces local_only excerpt bounds!
    with le.use_local_encoder(spec.id, enc):
        agent_search = cli_run(
            parser().parse_args(['--root', str(lib.root), 'search', 'copper birds', '--local-candidate', spec.id, '--hybrid'])
        )
        assert agent_search['bounded'] is True
        assert agent_search['hybrid']['hybrid_fusion'] is True

        # Refused under forbid_semantic_search and require_local_only!
        monkeypatch.setenv('LIBRARY_PROJECT', proj_no_sem['id'])
        with pytest.raises(PolicyRefusalError) as sem_refusal:
            cli_run(parser().parse_args(['--root', str(lib.root), 'search', 'copper birds', '--local-candidate', spec.id]))
        assert sem_refusal.value.refusal['rule'] == 'forbid_semantic_search'

        monkeypatch.setenv('LIBRARY_PROJECT', proj_local['id'])
        with pytest.raises(PolicyRefusalError) as loc_refusal:
            cli_run(parser().parse_args(['--root', str(lib.root), 'search', 'copper birds', '--local-candidate', spec.id]))
        assert loc_refusal.value.refusal['rule'] == 'require_local_only'

    # Even read-only local-embed actions are refused under forbid_all_ai!
    monkeypatch.setenv('LIBRARY_PROJECT', proj_ban['id'])
    for ro_args in (
        ['local-embed', 'candidates'],
        ['local-embed', 'status', spec.id],
        ['local-embed', 'estimate', spec.id],
    ):
        with pytest.raises(PolicyRefusalError) as ban_refusal:
            cli_run(parser().parse_args(['--root', str(lib.root), *ro_args]))
        assert ban_refusal.value.refusal['rule'] == 'forbid_all_ai'
    monkeypatch.delenv('LIBRARY_AGENT_NAME', raising=False)
    monkeypatch.delenv('LIBRARY_PROJECT', raising=False)

    # 5. Deeply nested JSON raises ValueError (never RecursionError) on depth limit or RecursionError!
    deep_file = tmp_path / 'deep.json'
    deep_file.write_text('{"a":' * 200 + '1' + '}' * 200, encoding='utf-8')
    with pytest.raises(ValueError, match='nesting depth'):
        le._read_json_strict_dict(deep_file)

    with monkeypatch.context() as mp:
        mp.setattr(json, 'loads', lambda *_a, **_kw: (_ for _ in ()).throw(RecursionError('too deep')))
        small_file = tmp_path / 'small.json'
        small_file.write_text('{}', encoding='utf-8')
        with pytest.raises(ValueError, match='unreadable'):
            le._read_json_strict_dict(small_file)

    nested_ok: object = 'clean'
    for _ in range(64):
        nested_ok = [nested_ok]
    le._assert_no_surrogates(nested_ok, context='deep-ok')
    nested_bad: object = '\ud800'
    for _ in range(64):
        nested_bad = [nested_bad]
    with pytest.raises(ValueError, match='unpaired surrogate'):
        le._assert_no_surrogates(nested_bad, context='deep-bad')

    # 6. Two-pass retention child check: if an unrecognized file appears in an obsolete generation dir
    #    before unlinking begins, NEITHER generation.json NOR the deletion journal is removed!
    le.build_local_candidate_index(lib, spec.id, encoder=enc, force=True)
    le.build_local_candidate_index(lib, spec.id, encoder=enc, force=True)
    le.build_local_candidate_index(lib, spec.id, encoder=enc, force=True)
    plan_before = le._plan_candidate_retention(cand_root)
    assert plan_before['removed_generation_ids']
    obsolete_gid = plan_before['removed_generation_ids'][0]
    obsolete_gdir = cand_root / 'generations' / obsolete_gid
    stray_file = obsolete_gdir / 'user-notes.txt'
    real_begin_op = le._begin_local_op

    def inject_stray_on_gen_delete(root_p, kind, identity, **kwargs):
        res = real_begin_op(root_p, kind, identity, **kwargs)
        if kind == 'generation' and identity == obsolete_gid and kwargs.get('action') == 'delete':
            stray_file.write_text('do not delete', encoding='utf-8')
        return res

    monkeypatch.setattr(le, '_begin_local_op', inject_stray_on_gen_delete)
    comp_two_pass = le.compact_local_candidates(lib, apply=True)
    monkeypatch.setattr(le, '_begin_local_op', real_begin_op)
    assert comp_two_pass['candidates'][spec.id]['applied'] is False
    assert 'deferred' in comp_two_pass['candidates'][spec.id]
    # Both generation.json and the stray file and the deletion journal MUST remain intact!
    assert (obsolete_gdir / 'generation.json').is_file()
    assert stray_file.is_file()
    assert le._local_op_path(cand_root, 'generation', obsolete_gid).is_file()
    stray_file.unlink()

    # 7. Root-safe monkeypatched PermissionError & EIO checks (run identically even as root in containers).
    real_lstat = os.lstat
    orphan_gid = le.uid('lsem')
    orphan_gdir = cand_root / 'generations' / orphan_gid
    le._begin_local_op(cand_root, 'generation', orphan_gid, action='delete')

    def inject_eio_on_orphan(path, *a, **kw):
        if Path(path) == orphan_gdir:
            raise OSError(errno.EIO, 'Input/output error', str(path))
        return real_lstat(path, *a, **kw)

    monkeypatch.setattr(os, 'lstat', inject_eio_on_orphan)
    plan_eio = le._plan_candidate_retention(cand_root)
    assert plan_eio['uncertain'] is True
    assert orphan_gid not in plan_eio['removed_generation_ids']
    assert le._local_op_path(cand_root, 'generation', orphan_gid).is_file()
    monkeypatch.setattr(os, 'lstat', real_lstat)
    le._finish_local_op(cand_root, 'generation', orphan_gid)

    # Root-safe PermissionError simulating chmod 0o000 on cand_root (lstat of children raises EACCES)
    # does not leak raw PermissionError or OS filename!
    def inject_eacces_inside_cand(path, *a, **kw):
        p = Path(path)
        if p.parent == cand_root:
            raise PermissionError(errno.EACCES, 'Permission denied', str(path))
        return real_lstat(path, *a, **kw)

    monkeypatch.setattr(os, 'lstat', inject_eacces_inside_cand)
    cov_perm = le.local_candidate_coverage(lib, spec.id)
    assert cov_perm['state'] == 'error'
    assert str(cand_root) not in str(cov_perm['error'])
    st_perm = le.local_candidate_status(lib, spec.id, check_download=False)
    assert st_perm['state'] == 'error'
    assert str(cand_root) not in str(st_perm['error'])
    with pytest.raises(ValueError) as search_perm:
        le.search_local_candidate(lib, 'copper birds', candidate_id=spec.id, encoder=enc)
    assert str(cand_root) not in str(search_perm.value)
    with pytest.raises(ValueError) as est_perm:
        le.estimate_local_candidate_disk(lib, spec.id)
    assert str(cand_root) not in str(est_perm.value)
    monkeypatch.setattr(os, 'lstat', real_lstat)
    _ = capsys


def test_p1_download_patterns_cold_offline_tokenizer_sharded_streaming_cjk_estimate_and_paused_journal(
    tmp_path, monkeypatch
):
    from book_library import exact_index

    _install_socket_guard(monkeypatch)
    spec = le.get_candidate('arctic-embed-l-v2')

    # 1. Required file patterns exclude unused ONNX/bin exports consistently across download, offline check, and load.
    hub_calls: list[dict] = []
    cache_dir = tmp_path / 'custom-hf-cache'
    snap_dir = cache_dir / 'snapshots' / spec.revision

    fake_hub = ModuleType('huggingface_hub')

    def fake_snapshot_download(**kwargs):
        hub_calls.append(dict(kwargs))
        if kwargs.get('local_files_only'):
            if snap_dir.is_dir():
                return str(snap_dir)
            raise FileNotFoundError('missing')
        snap_dir.mkdir(parents=True, exist_ok=True)
        return str(snap_dir)

    fake_hub.snapshot_download = fake_snapshot_download  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, 'huggingface_hub', fake_hub)
    monkeypatch.setattr(le, '_package_available', lambda _name: True)

    dl = le.download_candidate_model(
        spec.id,
        confirm_download=True,
        cache_dir=cache_dir,
        free_space=lambda _p: 50_000_000_000,
    )
    assert dl['downloaded'] is True
    assert le.is_candidate_downloaded(spec.id, cache_dir=cache_dir) is True
    assert len(hub_calls) >= 2
    for call in hub_calls:
        assert call['cache_dir'] == str(cache_dir)
        assert '*.safetensors' in call['allow_patterns']
        assert 'onnx/*' in call['ignore_patterns']
        assert '*.onnx' in call['ignore_patterns']
        assert '*.onnx_data' in call['ignore_patterns']
    assert hub_calls[0]['allow_patterns'] == hub_calls[1]['allow_patterns']
    assert hub_calls[0]['ignore_patterns'] == hub_calls[1]['ignore_patterns']

    # 2. Cold TIKTOKEN_CACHE_DIR + blocked sockets: both _window_passage fallback AND slow SentenceTransformer tokenizer stay strictly offline.
    cold_tiktoken = tmp_path / 'empty-tiktoken-cache'
    cold_tiktoken.mkdir()
    monkeypatch.setenv('TIKTOKEN_CACHE_DIR', str(cold_tiktoken))
    for bad_mode in ('raise', 'none'):
        class _ColdSlowTokenizer:
            def __call__(self, text, add_special_tokens=True, return_offsets_mapping=False, truncation=False, _m=bad_mode):
                if return_offsets_mapping:
                    if _m == 'raise':
                        raise NotImplementedError('no fast offsets')
                    return {'input_ids': [1, 2], 'offset_mapping': None}
                return {'input_ids': list(range(max(1, len(text.split()))))}

        st_enc = le.SentenceTransformersLocalEncoder(spec, cache_dir=cache_dir)
        st_enc._model = type('_FakeModel', (), {'tokenizer': _ColdSlowTokenizer()})()
        cold_offsets = st_enc.token_offsets('山川 river dawn')
        assert cold_offsets and cold_offsets[0][0] == 0 and cold_offsets[-1][1] == len('山川 river dawn')

    root = tmp_path / 'p1-books'
    cjk_text = '山川河流与古典注疏的细致阅读。' * 4000  # 60,000 CJK chars!
    b1 = docx(root / 'B1' / 'B1.docx', [('Heading1', 'CJK'), cjk_text])
    b2 = docx(root / 'B2' / 'B2.docx', [('Heading1', 'River'), 'Copper birds gather beside the river at dawn.'])
    b3 = docx(root / 'B3' / 'B3.docx', [('Heading1', 'Bridge'), 'Silver lanterns light the narrow stone bridge.'])
    lib = seed(root, [
        {'title': 'CJK Treatise', 'author': 'A. Example', 'paths': [b1]},
        {'title': 'River Notes', 'author': 'B. Example', 'paths': [b2]},
        {'title': 'Bridge Notes', 'author': 'C. Example', 'paths': [b3]},
    ])
    enc = FakeLocalEncoder(spec)
    works = sorted(lib.books(), key=lambda w: w['title'])
    cjk_wid = next(w['id'] for w in works if w['title'] == 'CJK Treatise')
    river_wid = next(w['id'] for w in works if w['title'] == 'River Notes')

    # 3. Direct sharded streaming: estimate/build on a single work NEVER calls ShardedConnection.execute()!
    orig_sharded_execute = exact_index.ShardedConnection.execute

    def forbid_sharded_full_execute(self, sql, params=()):
        raise AssertionError(f'Local embeddings must stream work shards directly, not call ShardedConnection.execute: {sql}')

    monkeypatch.setattr(exact_index.ShardedConnection, 'execute', forbid_sharded_full_execute)
    est_cjk = le.estimate_local_candidate_disk(lib, spec.id, work_ids=[cjk_wid])
    # 4. CJK window & peak disk estimate MUST NOT underestimate actual built windows or final storage!
    built_cjk = le.build_local_candidate_index(lib, spec.id, encoder=enc, work_ids=[cjk_wid])
    monkeypatch.setattr(exact_index.ShardedConnection, 'execute', orig_sharded_execute)

    actual_cjk_windows = built_cjk['windows']
    actual_cjk_storage = built_cjk['metrics']['total_storage_bytes']
    assert actual_cjk_windows >= 50
    assert est_cjk['estimated_windows'] >= actual_cjk_windows
    assert est_cjk['estimated_peak_bytes'] >= actual_cjk_storage

    # Live post-windowing disk check refuses before shard/cache commit if free space shrinks mid-build.
    free_calls = {'n': 0}

    def shrinking_free_space(_p):
        free_calls['n'] += 1
        # First two preflight checks pass; third check inside work loop after windowing triggers InsufficientDiskSpace!
        if free_calls['n'] <= 2:
            return 50_000_000_000
        return le.DEFAULT_SAFETY_MARGIN_BYTES + 1024

    with pytest.raises(le.InsufficientDiskSpace):
        le.build_local_candidate_index(
            lib,
            spec.id,
            encoder=enc,
            work_ids=[river_wid],
            force=True,
            free_space=shrinking_free_space,
        )

    # 5. ADR 0009: pausing build after work 1 writes its shard MUST keep work 1's shard build journal
    #    so compact_local_candidates(apply=True) cleanly reclaims the orphaned shard (never leaving it unowned)!
    qwen_spec = le.get_candidate('qwen3-embedding-0.6b')
    qwen_enc = FakeLocalEncoder(qwen_spec)
    qwen_root = lib.state / 'semantic' / 'local-candidates' / qwen_spec.id
    pause_state = {'checks': 0}

    def pause_after_first_work():
        pause_state['checks'] += 1
        # Work 1 passes pre-work check + batch check; pause right as work 2 starts (after work 1's shard is written).
        return pause_state['checks'] <= 2

    with pytest.raises(RuntimeError, match='paused'):
        le.build_local_candidate_index(
            lib,
            qwen_spec.id,
            encoder=qwen_enc,
            work_ids=[river_wid, next(w['id'] for w in works if w['title'] == 'Bridge Notes')],
            should_continue=pause_after_first_work,
        )
    # Work 1's shard files AND its operations/shard-*.json journal exist while current.json does not!
    assert not (qwen_root / 'current.json').exists()
    # Finding 12 check: read-only status/coverage after interrupted first build MUST NOT create readers.lock!
    assert not (qwen_root / 'readers.lock').exists()
    cov_interrupted = le.local_candidate_coverage(lib, qwen_spec.id)
    assert cov_interrupted['state'] == 'not_built'
    assert not (qwen_root / 'readers.lock').exists()

    orphan_shards_before = list((qwen_root / 'shards').glob('locshard_*.usearch'))
    orphan_ops_before = list((qwen_root / 'operations').glob('shard-*.json'))
    assert len(orphan_shards_before) == 1
    assert len(orphan_ops_before) == 1

    comp_reclaim = le.compact_local_candidates(lib, apply=True)
    assert comp_reclaim['candidates'][qwen_spec.id]['applied'] is True
    assert list((qwen_root / 'shards').glob('locshard_*')) == []
    assert list((qwen_root / 'operations').glob('shard-*.json')) == []


def test_p2_integrity_cache_stale_exclusion_subset_unavailability_cache_dir_hub_env_ancestors_ro_lock_and_work_record(
    tmp_path, monkeypatch
):
    _install_socket_guard(monkeypatch)
    monkeypatch.delenv('LIBRARY_AGENT_NAME', raising=False)
    monkeypatch.delenv('LIBRARY_PROJECT', raising=False)
    le.clear_shard_verification_cache()

    # 10 & 11. Ancestor symlink check rejects link/leaf even when leaf exists; Hub env precedence honored!
    real_base = tmp_path / 'real-cache-base'
    (real_base / 'leaf').mkdir(parents=True)
    link_parent = tmp_path / 'link-parent'
    link_parent.symlink_to(real_base, target_is_directory=True)
    with pytest.raises(ValueError, match='ordinary directory'):
        le._validate_cache_dir(link_parent / 'leaf')

    monkeypatch.delenv('HF_HUB_CACHE', raising=False)
    monkeypatch.delenv('HUGGINGFACE_HUB_CACHE', raising=False)
    monkeypatch.delenv('HF_HOME', raising=False)
    monkeypatch.delenv('XDG_CACHE_HOME', raising=False)
    xdg_dir = tmp_path / 'xdg-cache'
    xdg_dir.mkdir()
    monkeypatch.setenv('XDG_CACHE_HOME', str(xdg_dir))
    assert le._default_hf_cache_dir() == xdg_dir / 'huggingface' / 'hub'
    hf_home = tmp_path / 'hf-home'
    hf_home.mkdir()
    monkeypatch.setenv('HF_HOME', str(hf_home))
    assert le._default_hf_cache_dir() == hf_home / 'hub'
    legacy_hub = tmp_path / 'legacy-hub'
    legacy_hub.mkdir()
    monkeypatch.setenv('HUGGINGFACE_HUB_CACHE', str(legacy_hub))
    assert le._default_hf_cache_dir() == legacy_hub
    probed_paths: list[Path] = []
    hub_calls: list[dict] = []
    spec = le.get_candidate('qwen3-embedding-0.6b')
    snap_legacy = legacy_hub / 'snapshots' / spec.revision
    fake_hub = ModuleType('huggingface_hub')

    def spy_snapshot_download(**kwargs):
        hub_calls.append(dict(kwargs))
        if kwargs.get('local_files_only'):
            if snap_legacy.is_dir():
                return str(snap_legacy)
            raise FileNotFoundError('missing')
        snap_legacy.mkdir(parents=True, exist_ok=True)
        return str(snap_legacy)

    fake_hub.snapshot_download = spy_snapshot_download  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, 'huggingface_hub', fake_hub)
    monkeypatch.setattr(le, '_package_available', lambda _name: True)

    def spy_free(path):
        probed_paths.append(Path(path))
        return 50_000_000_000

    le.download_candidate_model(spec.id, confirm_download=True, free_space=spy_free)
    assert probed_paths[-1] == legacy_hub
    assert hub_calls[-1]['cache_dir'] == str(legacy_hub)

    # Seed 2-book synthetic library for Findings 6, 7, 8, 9, 12, 13, 14!
    root = tmp_path / 'p2-books'
    b1 = docx(root / 'B1' / 'B1.docx', [('Heading1', 'River'), 'Copper birds gather beside the river at dawn.'])
    b2 = docx(root / 'B2' / 'B2.docx', [('Heading1', 'Bridge'), 'Silver lanterns glow over the stone bridge at dusk.'])
    lib = seed(root, [
        {'title': 'River Chronicle', 'author': 'A. Example', 'paths': [b1]},
        {'title': 'Bridge Chronicle', 'author': 'B. Example', 'paths': [b2]},
    ])
    enc = FakeLocalEncoder(spec)
    custom_cache = tmp_path / 'persisted-cache'
    custom_cache.mkdir()
    built = le.build_local_candidate_index(lib, spec.id, encoder=enc, cache_dir=custom_cache)
    cand_root = lib.state / 'semantic' / 'local-candidates' / spec.id
    assert built['model_cache_dir'] == str(custom_cache)
    wid1 = next(w['id'] for w in lib.books() if w['title'] == 'River Chronicle')
    wid2 = next(w['id'] for w in lib.books() if w['title'] == 'Bridge Chronicle')

    # 6. Verified shard integrity stamp cache: repeated coverage + search only SHA-256 hashes each shard ONCE!
    le.clear_shard_verification_cache()
    hash_calls = {'n': 0}
    real_sha256 = le._sha256_file

    def counting_sha256(path):
        hash_calls['n'] += 1
        return real_sha256(path)

    monkeypatch.setattr(le, '_sha256_file', counting_sha256)
    assert le.local_candidate_coverage(lib, spec.id)['state'] == 'ready'
    assert hash_calls['n'] == 2
    assert le.local_candidate_coverage(lib, spec.id)['state'] == 'ready'
    assert le.search_local_candidate(lib, 'copper birds', candidate_id=spec.id, encoder=enc)
    assert le.search_local_candidate(lib, 'silver lanterns', candidate_id=spec.id, encoder=enc)
    assert hash_calls['n'] == 2  # Zero redundant full-file re-hashes!
    # Touching mtime invalidates stamp cache and triggers re-verification!
    idx1 = cand_root / built['works'][wid1]['index_file']
    os.utime(idx1, (1_700_000_000, 1_700_000_000))
    assert le.local_candidate_coverage(lib, spec.id)['state'] == 'ready'
    assert hash_calls['n'] == 3
    monkeypatch.setattr(le, '_sha256_file', real_sha256)

    # 9. Persisted & explicit --cache-dir propagation through search and eval CLI!
    seen_cache_dirs: list[Path | None] = []
    orig_resolve_enc = le.resolve_encoder

    def spy_resolve_enc(cid, *, encoder=None, device=None, cache_dir=None):
        seen_cache_dirs.append(cache_dir)
        return orig_resolve_enc(cid, encoder=enc, device=device, cache_dir=cache_dir)

    monkeypatch.setattr(le, 'resolve_encoder', spy_resolve_enc)
    # First uncached query without explicit --cache-dir inherits persisted model_cache_dir from current.json!
    cli_run(parser().parse_args(['--root', str(lib.root), 'search', 'persisted cache query', '--local-candidate', spec.id]))
    assert seen_cache_dirs[-1] == custom_cache
    # Explicit --cache-dir overrides persisted model_cache_dir on search and eval run!
    explicit_cache = tmp_path / 'explicit-cache'
    explicit_cache.mkdir()
    cli_run(parser().parse_args([
        '--root', str(lib.root), 'search', 'explicit cache query',
        '--local-candidate', spec.id, '--cache-dir', str(explicit_cache),
    ]))
    assert seen_cache_dirs[-1] == explicit_cache
    with pytest.raises(ValueError, match='--local-candidate'):
        cli_run(parser().parse_args(['--root', str(lib.root), 'search', 'bad cache flag', '--cache-dir', str(explicit_cache)]))
    with pytest.raises(ValueError, match='--cache-dir'):
        cli_run(parser().parse_args(['--root', str(lib.root), 'eval', 'status', '--cache-dir', str(explicit_cache)]))

    p_river = lib.search('copper birds', engine='exact')['direct'][0]['id']
    ev.add_query(lib, 'eval explicit cache query', query_type='direct', relevant_passage_ids=[p_river], status='approved', populate_candidates=False)
    cli_run(parser().parse_args([
        '--root', str(lib.root), 'eval', 'run',
        '--engine', f'local_hybrid_rerank:{spec.id}',
        '--cache-dir', str(explicit_cache),
        '--resamples', '0', '--no-save', '--json',
    ]))
    assert seen_cache_dirs[-1] == explicit_cache
    monkeypatch.setattr(le, 'resolve_encoder', orig_resolve_enc)

    # 12. Read-only readers.lock (O_RDONLY) succeeds even on a read-only cand_root + read-only readers.lock!
    if os.geteuid() != 0:
        rlock = cand_root / 'readers.lock'
        os.chmod(rlock, 0o400)
        os.chmod(cand_root, 0o500)
        try:
            with le._candidate_reader(cand_root, create=False) as locked:
                assert locked is True
            assert le.local_candidate_coverage(lib, spec.id)['state'] == 'ready'
        finally:
            os.chmod(cand_root, 0o700)
            os.chmod(rlock, 0o600)

    # 14. Work record persists local_candidate in details + summary AND supports surgical export redaction!
    course = lib.create_course(term='Spring 2027', title='Local Search Seminar')
    proj = lib.create_project(title='Local Candidate Project', course_id=course['id'])
    lib.set_project_work_record(proj['id'], enabled=True)
    with le.use_local_encoder(spec.id, enc):
        cli_run(parser().parse_args([
            '--root', str(lib.root), 'search', 'SecretLocalQuery99',
            '--local-candidate', spec.id, '--hybrid', '--project', proj['id'],
        ]))
        cli_run(parser().parse_args([
            '--root', str(lib.root), 'search', 'plain exact query',
            '--exact', '--project', proj['id'],
        ]))
    wr_entries = lib.project_work_record(proj['id'])['entries']
    lc_entry = next(e for e in wr_entries if e['details'].get('query') == 'SecretLocalQuery99')
    ex_entry = next(e for e in wr_entries if e['details'].get('query') == 'plain exact query')
    assert lc_entry['details']['local_candidate'] == spec.id
    assert f'local:{spec.id}' in lc_entry['summary']
    assert 'local_candidate' not in ex_entry['details']

    # Surgical export redaction of details.query AND details.local_candidate hides only targeted tokens!
    q_val = lc_entry['details']['query']
    lib.redact_work_record_entry(
        proj['id'],
        entry_id=lc_entry['entry_id'],
        field='details.query',
        start=0,
        end=len(q_val),
        reason='Hide private local search query',
        export_scope='redacted',
    )
    lib.redact_work_record_entry(
        proj['id'],
        entry_id=lc_entry['entry_id'],
        field='details.local_candidate',
        start=0,
        end=len(spec.id),
        reason='Hide model identifier',
        export_scope='redacted',
    )
    exp_html = lib.export_work_record(proj['id'], fmt='html', export_scope='redacted')['content']
    exp_md = lib.export_work_record(proj['id'], fmt='markdown', export_scope='redacted')['content']
    for rendered in (exp_html, exp_md):
        assert 'SecretLocalQuery99' not in rendered
        assert spec.id not in rendered
        assert 'CLI search (local:' in rendered  # Surgical redaction preserved surrounding template!

    # 7. Retitling Book 1 + sync(semantic=False) excludes stale Book 1 hits while keeping unchanged Book 2 searchable!
    lib.annotate(wid1, {'field': 'title', 'value': 'River Chronicle Revised', 'evidence': 'Title update', 'origin': 'user', 'status': 'confirmed'})
    lib.sync(semantic=False)
    assert le.local_candidate_coverage(lib, spec.id)['state'] == 'pending_update'
    hits_after_retitle = le.search_local_candidate(lib, 'copper birds and silver lanterns', candidate_id=spec.id, encoder=enc)
    assert hits_after_retitle
    assert all(h['work_id'] == wid2 for h in hits_after_retitle)
    assert all(h['work_id'] != wid1 for h in hits_after_retitle)

    # 8 & 13. Subset built ONLY on wid1: once wid1 becomes stale/retitled, local hybrid search MUST NOT
    #         claim hybrid_fusion=True on remaining books and eval MUST fail closed; also subset warning
    #         reports actual provider status (never assuming OpenAI covers the whole library when disabled!).
    le.build_local_candidate_index(lib, spec.id, encoder=enc, work_ids=[wid1])
    with le.use_local_encoder(spec.id, enc):
        rep_subset = ev.evaluate_golden_set(
            lib,
            engines=['semantic', f'local_hybrid_rerank:{spec.id}'],
            ks=(1, 5),
            resamples=0,
            strict=False,
            save=False,
        )
        subset_warns = ' '.join(rep_subset['warnings'])
        assert 'while OpenAI covers the whole library' not in subset_warns
        assert 'did not complete evaluation' in subset_warns

    # Now retitle wid1 again so the ONLY book in the built subset is stale!
    lib.annotate(wid1, {'field': 'title', 'value': 'River Chronicle Third', 'evidence': 'Title update 2', 'origin': 'user', 'status': 'confirmed'})
    lib.sync(semantic=False)
    with le.use_local_encoder(spec.id, enc):
        res_stale_subset = lib.search('silver lanterns', local_candidate=spec.id, hybrid=True, rerank=True, reranker='lexical')
        assert res_stale_subset['direct']  # Exact search still finds Book 2!
        assert res_stale_subset['hybrid']['hybrid_fusion'] is False
        assert any('no usable up-to-date indexed works' in w for w in res_stale_subset['warnings'])
        with pytest.raises(ValueError, match='no usable up-to-date indexed works'):
            ev.evaluate_golden_set(
                lib,
                engines=[f'local_hybrid_rerank:{spec.id}'],
                ks=(1, 5),
                resamples=0,
                strict=True,
                save=False,
            )


def test_relative_cache_dir_persists_absolute_and_rebuild_inherits_saved_cache(tmp_path, monkeypatch):
    _install_socket_guard(monkeypatch)
    spec = le.get_candidate('qwen3-embedding-0.6b')
    fake_enc = FakeLocalEncoder(spec)

    work_cwd = tmp_path / 'build-cwd'
    other_cwd = tmp_path / 'search-cwd'
    work_cwd.mkdir()
    other_cwd.mkdir()
    rel_cache = Path('models') / 'cache'
    abs_cache = (work_cwd / rel_cache).resolve()
    abs_cache.mkdir(parents=True)
    fake_snap = abs_cache / 'snap-ready'
    fake_snap.mkdir()

    # Relative paths traversing symlinks MUST still be rejected before abspath normalization!
    sym_target = tmp_path / 'outside-dir'
    sym_target.mkdir()
    sym_link = work_cwd / 'link-dir'
    sym_link.symlink_to(sym_target, target_is_directory=True)
    monkeypatch.chdir(work_cwd)
    with pytest.raises(ValueError, match='ordinary directory'):
        le._validate_cache_dir('link-dir/../models/cache')
    with pytest.raises(ValueError, match='ordinary directory'):
        le._validate_cache_dir('link-dir/nested')

    root = tmp_path / 'relcache-books'
    b1 = docx(root / 'B1' / 'B1.docx', [('Heading1', 'River'), 'Copper birds gather beside the river at dawn.'])
    lib = seed(root, [{'title': 'River Book', 'author': 'A. Example', 'paths': [b1]}])

    snapshot_checks: list[Path | None] = []
    encoder_cache_dirs: list[str | None] = []

    def fake_resolve_snapshot(s, *, cache_dir=None):
        resolved_dir, _ = le._resolve_hf_cache_dir(cache_dir)
        snapshot_checks.append(resolved_dir)
        return fake_snap if resolved_dir == abs_cache else None

    def fake_st_encode_passages(self, texts, *, batch_size=32):
        encoder_cache_dirs.append(self._cache_dir)
        assert self._cache_dir == str(abs_cache)
        return fake_enc.encode_passages(texts, batch_size=batch_size)

    def fake_st_encode_queries(self, queries, *, batch_size=32):
        encoder_cache_dirs.append(self._cache_dir)
        assert self._cache_dir == str(abs_cache)
        return fake_enc.encode_queries(queries)

    monkeypatch.setattr(le, '_package_available', lambda _name: True)
    monkeypatch.setattr(le, '_resolve_cached_snapshot', fake_resolve_snapshot)
    monkeypatch.setattr(le.SentenceTransformersLocalEncoder, 'encode_passages', fake_st_encode_passages)
    monkeypatch.setattr(le.SentenceTransformersLocalEncoder, 'encode_queries', fake_st_encode_queries)
    monkeypatch.setattr(le.SentenceTransformersLocalEncoder, 'count_tokens', lambda self, text: le._offline_count_tokens(text))
    monkeypatch.setattr(le.SentenceTransformersLocalEncoder, 'token_offsets', lambda self, text: le._offline_token_offsets(text))

    # 1. Build using a relative --cache-dir from work_cwd: saved model_cache_dir MUST be absolute!
    built = le.build_local_candidate_index(lib, spec.id, cache_dir=str(rel_cache))
    assert built['changed'] is True
    assert built['model_cache_dir'] == str(abs_cache)
    assert Path(built['model_cache_dir']).is_absolute()
    cand_root = lib.state / 'semantic' / 'local-candidates' / spec.id
    saved_cur = json.loads((cand_root / 'current.json').read_text(encoding='utf-8'))
    assert saved_cur['model_cache_dir'] == str(abs_cache)

    # 2. Switch to a completely different working directory where `models/cache` does NOT exist!
    monkeypatch.chdir(other_cwd)
    assert not (other_cwd / rel_cache).exists()

    # Uncached search without --cache-dir MUST inherit the saved absolute model_cache_dir!
    hits = le.search_local_candidate(lib, 'copper birds from another directory', candidate_id=spec.id)
    assert hits
    assert encoder_cache_dirs[-1] == str(abs_cache)

    # Status without --cache-dir MUST also see downloaded=True via the saved absolute model_cache_dir!
    st = le.local_candidate_status(lib, spec.id)
    assert st['downloaded'] is True
    assert snapshot_checks[-1] == abs_cache

    # 3. Unchanged rebuild without --cache-dir MUST inherit saved model_cache_dir (not raise LocalModelNotDownloadedError)!
    noop = le.build_local_candidate_index(lib, spec.id)
    assert noop['changed'] is False
    assert noop['model_cache_dir'] == str(abs_cache)
    assert snapshot_checks[-1] == abs_cache

    # 4. Incremental rebuild after adding a second book without --cache-dir MUST inherit saved model_cache_dir!
    docx(root / 'B2' / 'B2.docx', [('Heading1', 'Bridge'), 'Silver lanterns glow over the stone bridge at dusk.'])
    lib.sync(semantic=False)
    rebuilt = le.build_local_candidate_index(lib, spec.id)
    assert rebuilt['changed'] is True
    assert rebuilt['reused_works'] == 1
    assert rebuilt['rebuilt_works'] == 1
    assert rebuilt['model_cache_dir'] == str(abs_cache)
    assert encoder_cache_dirs[-1] == str(abs_cache)

    # 5. Tampered symlink model_cache_dir in current.json fails closed when rebuilding with cache_dir=None!
    bad_cur = dict(json.loads((cand_root / 'current.json').read_text(encoding='utf-8')))
    bad_cur['model_cache_dir'] = str(sym_link)
    (cand_root / 'current.json').write_text(json.dumps(bad_cur), encoding='utf-8')
    with pytest.raises(ValueError, match='ordinary directory'):
        le.build_local_candidate_index(lib, spec.id)


def test_query_memory_reports_cumulative_process_scope_and_clears_cache_between_candidates(tmp_path, monkeypatch):
    lib, passages, _ = _synthetic_benchmark_library(tmp_path, monkeypatch)
    q = 'copper birds beside the river'
    sem.search(lib, q, limit=5)
    ev.add_query(
        lib,
        q,
        query_type='direct',
        relevant_passage_ids=[passages['Water and communal memory']['id']],
        status='approved',
        populate_candidates=False,
    )

    _install_socket_guard(monkeypatch)
    monkeypatch.setattr(provider, 'embed_openai', lambda *a, **kw: pytest.fail('No paid requests'))

    enc_qwen = FakeLocalEncoder(le.get_candidate('qwen3-embedding-0.6b'))
    enc_arctic = FakeLocalEncoder(le.get_candidate('arctic-embed-l-v2'))
    le.build_local_candidate_index(lib, 'qwen3-embedding-0.6b', encoder=enc_qwen)
    le.build_local_candidate_index(lib, 'arctic-embed-l-v2', encoder=enc_arctic)

    # Seed _ST_MODEL_CACHE with a sentinel and verify evaluate_golden_set clears it between distinct local candidates!
    clear_calls = {'n': 0}
    orig_clear = le.clear_encoder_cache

    def spy_clear():
        clear_calls['n'] += 1
        orig_clear()

    le._ST_MODEL_CACHE[('sentinel', '0' * 40, 'cpu', None)] = ('fake-model', 'cpu', 1024)
    monkeypatch.setattr(le, 'clear_encoder_cache', spy_clear)

    with le.use_local_encoder('qwen3-embedding-0.6b', enc_qwen), le.use_local_encoder('arctic-embed-l-v2', enc_arctic):
        report = ev.compare_plan_configurations(
            lib,
            local_candidates=['qwen3-embedding-0.6b', 'arctic-embed-l-v2'],
            reranker='lexical',
            resamples=0,
            save=False,
        )

    assert clear_calls['n'] >= 1
    assert ('sentinel', '0' * 40, 'cpu', None) not in le._ST_MODEL_CACHE

    for eng_name, eng_data in report['engines'].items():
        q_mem = eng_data['query_memory']
        assert q_mem['measurement_scope'] == 'cumulative_process_rss', eng_name
        assert 'cumulative' in q_mem['note'].lower()
        assert 'not an isolated' in q_mem['note'].lower()
        assert isinstance(q_mem['peak_rss_bytes'], int) and q_mem['peak_rss_bytes'] > 0

    rendered = evaluation_cli.format_report_text(report)
    assert 'query memory (cumulative process RSS, not isolated per engine):' in rendered
    assert 'Memory note:' in rendered
    assert 'not an isolated per-engine memory measurement' in rendered

    # Malformed bool/negative query_memory values must never crash format_report_text.
    bad_mem_rep = {
        'report_id': 'eval_bad_mem',
        'query_count': 0,
        'answerable_query_count': 0,
        'no_support_query_count': 0,
        'paid_requests_made': 0,
        'config': {'ks': [1, 5]},
        'engines': {
            'exact': {
                'overall': {'evaluated_queries': 0, 'answerable_queries': 0, 'mrr': {'mean': None}, 'hit_at': {}, 'latency_ms': {}},
                'query_memory': {
                    'peak_rss_bytes': True,
                    'peak_rss_delta_bytes': -5,
                    'tracemalloc_peak_bytes': False,
                    'mps_driver_allocated_bytes': 'bad',
                },
            }
        },
    }
    bad_rendered = evaluation_cli.format_report_text(bad_mem_rep)
    assert 'query memory' not in bad_rendered


def test_plan_configurations_distinguishes_partial_and_complete_across_uncached_and_no_support(tmp_path, monkeypatch):
    lib, passages, _ = _synthetic_benchmark_library(tmp_path, monkeypatch)
    fake_openai_embed = provider.embed_openai
    q1 = 'copper birds beside the river'
    q2 = 'silver lanterns over the stone bridge'
    q_ns = 'quantum superconducting turbine specs'

    # Pre-cache ONLY q1 in OpenAI query cache; leave q2 uncached initially!
    sem.search(lib, q1, limit=5)

    ev.add_query(
        lib,
        q1,
        query_type='direct',
        relevant_passage_ids=[passages['Water and communal memory']['id']],
        status='approved',
        populate_candidates=False,
    )
    ev.add_query(
        lib,
        q2,
        query_type='conceptual',
        relevant_passage_ids=[passages['Rhythms of communal lament']['id']],
        status='approved',
        populate_candidates=False,
    )

    enc_qwen = FakeLocalEncoder(le.get_candidate('qwen3-embedding-0.6b'))
    le.build_local_candidate_index(lib, 'qwen3-embedding-0.6b', encoder=enc_qwen)

    _install_socket_guard(monkeypatch)
    monkeypatch.setattr(provider, 'embed_openai', lambda *a, **kw: pytest.fail('No paid requests in cached-only mode'))

    # (a) 1 cached + 1 uncached OpenAI query -> plan_configurations MUST be partial (complete=False)!
    with le.use_local_encoder('qwen3-embedding-0.6b', enc_qwen):
        rep_uncached = ev.compare_plan_configurations(
            lib,
            local_candidates=['qwen3-embedding-0.6b'],
            reranker='lexical',
            resamples=0,
            strict=False,
            save=False,
        )
    pc_a = rep_uncached['plan_configurations']
    assert pc_a['complete'] is False
    assert pc_a['partial'] is True
    assert pc_a['status'] == 'partial'
    assert pc_a['openai_only']['status'] == 'partial'
    assert pc_a['openai_only']['succeeded'] is False
    assert pc_a['openai_only']['partial'] is True
    assert pc_a['openai_only']['evaluated_queries'] == 1
    assert pc_a['openai_only']['total_queries'] == 2
    assert pc_a['openai_only']['uncached_queries'] == 1
    assert pc_a['openai_only']['errored_queries'] == 0
    assert pc_a['openai_hybrid_rerank']['status'] == 'partial'
    assert pc_a['openai_hybrid_rerank']['succeeded'] is False
    assert pc_a['openai_hybrid_rerank']['evaluated_queries'] == 1
    assert pc_a['openai_hybrid_rerank']['uncached_queries'] == 1
    assert pc_a['local_hybrid_rerank']['status'] == 'complete'
    assert pc_a['local_hybrid_rerank']['succeeded'] is True
    assert pc_a['local_hybrid_rerank']['partial'] is False
    assert pc_a['local_hybrid_rerank']['succeeded_engines'] == ['local_hybrid_rerank:qwen3-embedding-0.6b']

    text_a = evaluation_cli.format_report_text(rep_uncached)
    assert 'Plan configurations (partial' in text_a
    assert 'partial 1/2' in text_a

    # (b) Cache q2 so ALL answerable queries pass, then add an uncached no_support query -> STILL partial!
    monkeypatch.setattr(provider, 'embed_openai', fake_openai_embed)
    sem.search(lib, q2, limit=5)
    monkeypatch.setattr(provider, 'embed_openai', lambda *a, **kw: pytest.fail('No paid requests in cached-only mode'))
    ev.add_query(lib, q_ns, query_type='no_support', status='approved', populate_candidates=False)

    with le.use_local_encoder('qwen3-embedding-0.6b', enc_qwen):
        rep_ns_uncached = ev.compare_plan_configurations(
            lib,
            local_candidates=['qwen3-embedding-0.6b'],
            reranker='lexical',
            resamples=0,
            strict=False,
            save=False,
        )
    pc_b = rep_ns_uncached['plan_configurations']
    assert rep_ns_uncached['engines']['semantic']['overall']['evaluated_queries'] == 2
    assert rep_ns_uncached['engines']['semantic']['no_support']['evaluated_queries'] == 0
    assert rep_ns_uncached['engines']['semantic']['no_support']['uncached_queries'] == 1
    assert pc_b['complete'] is False
    assert pc_b['partial'] is True
    assert pc_b['status'] == 'partial'
    assert pc_b['openai_only']['status'] == 'partial'
    assert pc_b['openai_only']['succeeded'] is False
    assert pc_b['openai_only']['evaluated_queries'] == 2
    assert pc_b['openai_only']['total_queries'] == 3
    assert pc_b['openai_only']['uncached_queries'] == 1
    assert any('uncached no_support' in w for w in rep_ns_uncached['warnings'])

    # (b2) Cache q_ns for OpenAI, then inject a runtime failure on the no_support query for local -> STILL partial!
    monkeypatch.setattr(provider, 'embed_openai', fake_openai_embed)
    sem.search(lib, q_ns, limit=5)
    monkeypatch.setattr(provider, 'embed_openai', lambda *a, **kw: pytest.fail('No paid requests in cached-only mode'))

    orig_search_local = le.search_local_candidate

    def fail_on_ns(lib_arg, query_arg, **kwargs):
        if query_arg == q_ns:
            raise RuntimeError('Simulated no_support query failure')
        return orig_search_local(lib_arg, query_arg, **kwargs)

    monkeypatch.setattr(le, 'search_local_candidate', fail_on_ns)
    with le.use_local_encoder('qwen3-embedding-0.6b', enc_qwen):
        rep_ns_err = ev.compare_plan_configurations(
            lib,
            local_candidates=['qwen3-embedding-0.6b'],
            reranker='lexical',
            resamples=0,
            strict=False,
            save=False,
        )
    pc_b2 = rep_ns_err['plan_configurations']
    assert pc_b2['complete'] is False
    assert pc_b2['partial'] is True
    assert pc_b2['openai_only']['succeeded'] is True
    assert pc_b2['openai_hybrid_rerank']['succeeded'] is True
    assert pc_b2['local_hybrid_rerank']['status'] == 'partial'
    assert pc_b2['local_hybrid_rerank']['succeeded'] is False
    assert pc_b2['local_hybrid_rerank']['partial'] is True
    assert pc_b2['local_hybrid_rerank']['partial_engines'] == ['local_hybrid_rerank:qwen3-embedding-0.6b']
    assert pc_b2['local_hybrid_rerank']['engine_counts']['local_hybrid_rerank:qwen3-embedding-0.6b']['errored_queries'] == 1
    assert any('could not evaluate 1 no_support' in w for w in rep_ns_err['warnings'])
    monkeypatch.setattr(le, 'search_local_candidate', orig_search_local)

    # (c) When ALL selected queries (answerable + no_support) succeed on all plans -> complete=True!
    with le.use_local_encoder('qwen3-embedding-0.6b', enc_qwen):
        rep_complete = ev.compare_plan_configurations(
            lib,
            local_candidates=['qwen3-embedding-0.6b'],
            reranker='lexical',
            resamples=0,
            strict=False,
            save=False,
        )
    pc_c = rep_complete['plan_configurations']
    assert pc_c['complete'] is True
    assert pc_c['partial'] is False
    assert pc_c['status'] == 'complete'
    assert pc_c['openai_only']['evaluated_queries'] == 3
    assert pc_c['openai_hybrid_rerank']['evaluated_queries'] == 3
    assert pc_c['local_hybrid_rerank']['succeeded'] is True

    # (d) 2 local candidates requested where 1 succeeds completely and 1 is unbuilt -> partial, NOT complete!
    with le.use_local_encoder('qwen3-embedding-0.6b', enc_qwen):
        rep_mixed_local = ev.compare_plan_configurations(
            lib,
            local_candidates=['qwen3-embedding-0.6b', 'arctic-embed-l-v2'],
            reranker='lexical',
            resamples=0,
            strict=False,
            save=False,
        )
    pc_d = rep_mixed_local['plan_configurations']
    assert pc_d['complete'] is False
    assert pc_d['partial'] is True
    assert pc_d['status'] == 'partial'
    assert pc_d['local_hybrid_rerank']['status'] == 'partial'
    assert pc_d['local_hybrid_rerank']['succeeded'] is False
    assert pc_d['local_hybrid_rerank']['succeeded_engines'] == ['local_hybrid_rerank:qwen3-embedding-0.6b']
    assert pc_d['local_hybrid_rerank']['failed_engines'] == ['local_hybrid_rerank:arctic-embed-l-v2']
