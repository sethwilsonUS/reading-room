"""Synthetic tests for on-device local semantic search for local-only sources.

All tests use genuinely invented prose in tmp_path, fake OpenAI providers, deterministic
fake local encoders, and socket guards. Zero real library files, zero verbatim quotes,
zero outbound network calls, and zero paid API requests ever occur.
"""
from __future__ import annotations

import errno
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import urllib.request

from fastapi.testclient import TestClient
import numpy as np
import pytest

from book_library import ai_permissions, hybrid, public_config, semantic as provider, semantic_library as sem
from book_library import local_embeddings as le
from book_library.cli import parser as cli_parser, run as cli_run
from book_library.service import Library
from book_library.web import create_app
from test_service import docx

ORIGIN = 'http://127.0.0.1:8765'


def _install_socket_guard(monkeypatch):
    """Fail immediately if any code attempts an outbound network socket or URL fetch."""
    def forbid_network(*_args, **_kwargs):
        raise AssertionError('Unexpected outbound network call during strictly local operation!')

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


def _accept_budget(lib: Library) -> None:
    public_config.accept_budget(
        lib,
        timezone='UTC',
        approval_evidence='Synthetic fixture explicitly accepts spending limits.',
    )


def _unit(vec: np.ndarray) -> np.ndarray:
    norm = float(np.linalg.norm(vec))
    return (vec / norm).astype(np.float32) if norm > 0 else vec.astype(np.float32)


def _vector_at_cosine_distance(dims: int, base_axis: int, orth_axis: int, distance: float) -> np.ndarray:
    """Construct a unit vector whose cosine distance to e_{base_axis} equals `distance`."""
    cos_sim = max(-1.0, min(1.0, 1.0 - float(distance)))
    sin_val = float(np.sqrt(max(0.0, 1.0 - cos_sim * cos_sim)))
    vec = np.zeros(dims, dtype=np.float32)
    vec[base_axis] = cos_sim
    vec[orth_axis] = sin_val
    return _unit(vec)


class ConfigurableFakeLocalEncoder:
    """Deterministic on-device 1024-dim encoder with controllable cosine distances for rank-fusion tests."""

    local_only = True
    device = 'cpu-synthetic'

    def __init__(
        self,
        spec: le.LocalCandidateSpec,
        *,
        keyword_distances: dict[str, tuple[int, int, float]] | None = None,
        query_axes: dict[str, int] | None = None,
    ) -> None:
        self.spec = spec
        self.candidate_id = spec.id
        self.model_id = spec.model_id
        self.revision = spec.revision
        self.dimensions = spec.dimensions
        self.max_seq_length = spec.max_seq_length
        self.keyword_distances = keyword_distances or {}
        self.query_axes = query_axes or {}
        self.passage_calls: list[list[str]] = []
        self.query_calls: list[list[str]] = []

    def _encode_one(self, raw: str, *, is_query: bool) -> np.ndarray:
        low = raw.lower()
        if is_query:
            for needle, axis in self.query_axes.items():
                if needle in low:
                    vec = np.zeros(self.dimensions, dtype=np.float32)
                    vec[axis] = 1.0
                    return vec
        for needle, (base_axis, orth_axis, dist) in self.keyword_distances.items():
            if needle in low:
                return _vector_at_cosine_distance(self.dimensions, base_axis, orth_axis, dist)
        # Default fallback orthogonal to test axes 0..7
        vec = np.zeros(self.dimensions, dtype=np.float32)
        digest = hashlib.sha256(low.encode('utf-8')).digest()
        vec[40 + (digest[0] % 32)] = 1.0
        vec[80 + (digest[1] % 32)] = 0.25
        return _unit(vec)

    def encode_passages(self, texts, *, batch_size: int = 32) -> np.ndarray:
        items = list(texts)
        self.passage_calls.append(items)
        return np.vstack([self._encode_one(t, is_query=False) for t in items]).astype(np.float32)

    def encode_queries(self, queries) -> np.ndarray:
        items = list(queries)
        self.query_calls.append(items)
        return np.vstack([self._encode_one(q, is_query=True) for q in items]).astype(np.float32)


def _install_fake_openai(
    monkeypatch,
    *,
    keyword_distances: dict[str, tuple[int, int, float]] | None = None,
    query_axes: dict[str, int] | None = None,
):
    """Install a recording fake OpenAI embedding function with controllable cosine distances."""
    calls: list[dict] = []
    kw = keyword_distances or {}
    qaxes = query_axes or {}

    def embed_openai(state, texts, scope='pilot', *, source_work_ids=None, source_file_ids=None):
        if source_work_ids or source_file_ids:
            ai_permissions.require_sources_external_allowed(
                state,
                work_ids=source_work_ids,
                file_ids=source_file_ids,
                operation='external OpenAI semantic embedding',
            )
        items = list(texts)
        calls.append({'texts': items, 'scope': scope, 'source_file_ids': source_file_ids})
        rows = []
        for raw in items:
            low = raw.lower()
            matched_vec = None
            for needle, axis in qaxes.items():
                if needle in low:
                    v = np.zeros(provider.OPENAI_DIMENSIONS, dtype=np.float32)
                    v[axis] = 1.0
                    matched_vec = v
                    break
            if matched_vec is None:
                for needle, (base_axis, orth_axis, dist) in kw.items():
                    if needle in low:
                        matched_vec = _vector_at_cosine_distance(provider.OPENAI_DIMENSIONS, base_axis, orth_axis, dist)
                        break
            if matched_vec is None:
                v = np.zeros(provider.OPENAI_DIMENSIONS, dtype=np.float32)
                digest = hashlib.sha256(low.encode('utf-8')).digest()
                v[40 + (digest[0] % 32)] = 1.0
                v[80 + (digest[1] % 32)] = 0.25
                matched_vec = _unit(v)
            rows.append(matched_vec)
        return np.vstack(rows).astype(np.float32)

    monkeypatch.setattr(provider, 'embed_openai', embed_openai)
    return calls


def _build_mixed_four_book_library(tmp_path: Path):
    """Create a synthetic 4-book library: 2 external_allowed + 2 local_only."""
    root = tmp_path / 'mixed-books'
    docx(
        root / 'OpenAlpha' / 'OpenAlpha.docx',
        [
            ('Heading1', 'Tidal Lanterns'),
            'OPEN_CANARY_ALPHA Brass compass needles steady mariners crossing quiet estuaries at dusk.',
        ],
    )
    docx(
        root / 'OpenBeta' / 'OpenBeta.docx',
        [
            ('Heading1', 'Stone Bridges'),
            'OPEN_CANARY_BETA Weathered limestone arches carry travelers safely over winter creeks.',
        ],
    )
    docx(
        root / 'RestrictedGamma' / 'RestrictedGamma.docx',
        [
            ('Heading1', 'Harbor Hospitality'),
            'SECRET_LOCAL_CANARY_GAMMA Coastal watchtowers shelter weary sailors when autumn squalls gather.',
        ],
    )
    docx(
        root / 'RestrictedDelta' / 'RestrictedDelta.docx',
        [
            ('Heading1', 'Cedar Groves'),
            'SECRET_LOCAL_CANARY_DELTA Shaded timber pathways guide pilgrims upward toward tranquil alpine springs.',
        ],
    )
    lib = Library(root)
    lib.sync(semantic=False)
    by_title = {b['title']: b['id'] for b in lib.books()}
    alpha_id = by_title['OpenAlpha']
    beta_id = by_title['OpenBeta']
    gamma_id = by_title['RestrictedGamma']
    delta_id = by_title['RestrictedDelta']
    lib.set_ai_permission(
        gamma_id,
        'local_only',
        reason='Licensed library e-resource; institutional license prohibits external AI processing.',
        origin='institutional_license',
    )
    lib.set_ai_permission(
        delta_id,
        'local_only',
        reason='User choice to keep this volume strictly on-device.',
        origin='user_choice',
    )
    return lib, {'alpha': alpha_id, 'beta': beta_id, 'gamma': gamma_id, 'delta': delta_id}


def test_local_only_indexing_zero_provider_and_network_calls_and_paid_cache_immutable(tmp_path, monkeypatch):
    lib, ids = _build_mixed_four_book_library(tmp_path)
    _accept_budget(lib)
    sem.configure_engine(lib, 'openai', approval_evidence='Synthetic OpenAI approval for mixed library')

    openai_calls = _install_fake_openai(monkeypatch)

    # Estimate and build OpenAI index — must exclude BOTH local_only works completely.
    est = sem.estimate_index(lib, engine='openai')
    assert est['local_only_skipped_books'] == 2
    assert est['eligible_books'] == 2

    built_openai = sem.build_index(lib)
    assert built_openai['coverage_books'] == 2
    assert built_openai['local_only_skipped_books'] == 2
    all_openai_text = '\n'.join(t for call in openai_calls for t in call['texts'])
    assert 'OPEN_CANARY_ALPHA' in all_openai_text
    assert 'OPEN_CANARY_BETA' in all_openai_text
    assert 'SECRET_LOCAL_CANARY_GAMMA' not in all_openai_text
    assert 'SECRET_LOCAL_CANARY_DELTA' not in all_openai_text

    # Snapshot every paid / pilot artifact BEFORE any local-only indexing.
    pilot_dir = lib.state / 'pilot' / 'synthetic_sentinel'
    pilot_dir.mkdir(parents=True, exist_ok=True)
    (pilot_dir / 'sentinel.json').write_text('{"frozen": true}\n', encoding='utf-8')
    costs_path = lib.state / 'costs.jsonl'
    if not costs_path.exists():
        costs_path.write_text('{"kind": "sentinel"}\n', encoding='utf-8')

    paid_cache_before = _tree_hashes(lib.state / 'semantic' / 'cache')
    sem_current_before = hashlib.sha256((lib.state / 'semantic' / 'current.json').read_bytes()).hexdigest()
    costs_before = hashlib.sha256(costs_path.read_bytes()).hexdigest()
    pilot_before = _tree_hashes(lib.state / 'pilot')

    # Hard security guard: forbid ALL sockets AND ALL OpenAI calls during local-only indexing!
    _install_socket_guard(monkeypatch)
    monkeypatch.setattr(provider, 'embed_openai', lambda *a, **kw: pytest.fail('OpenAI called during local-only build!'))

    qwen_enc = ConfigurableFakeLocalEncoder(le.get_candidate('qwen3-embedding-0.6b'))
    with le.use_local_encoder('qwen3-embedding-0.6b', qwen_enc):
        est_local = cli_run(cli_parser().parse_args([
            '--root', str(lib.root), 'local-embed', 'estimate', 'qwen3-embedding-0.6b', '--local-only', '--json',
        ]))
        assert est_local['scope'] == le.RESTRICTED_LOCAL_SCOPE
        assert est_local['restricted_only'] is True
        assert est_local['total_works'] == 2
        assert est_local['scoped_work_ids'] == sorted([ids['gamma'], ids['delta']])
        assert est_local['paid_requests_made'] == 0

        built_local = cli_run(cli_parser().parse_args([
            '--root', str(lib.root), 'local-embed', 'build', 'qwen3-embedding-0.6b', '--local-only', '--json',
        ]))
        assert built_local['changed'] is True
        assert built_local['scope'] == le.RESTRICTED_LOCAL_SCOPE
        assert built_local['scoped_work_ids'] == sorted([ids['gamma'], ids['delta']])
        assert built_local['coverage_books'] == 2
        assert built_local['paid_requests_made'] == 0
        assert built_local['restricted_local_enabled'] is True

        # Verify ONLY local_only works were encoded locally (zero duplicate encoding of OpenAI works).
        encoded_local_text = '\n'.join(t for batch in qwen_enc.passage_calls for t in batch)
        assert 'SECRET_LOCAL_CANARY_GAMMA' in encoded_local_text
        assert 'SECRET_LOCAL_CANARY_DELTA' in encoded_local_text
        assert 'OPEN_CANARY_ALPHA' not in encoded_local_text
        assert 'OPEN_CANARY_BETA' not in encoded_local_text

        # Repeat build -> clean no-op with zero new encodings.
        prior_calls = len(qwen_enc.passage_calls)
        second = cli_run(cli_parser().parse_args([
            '--root', str(lib.root), 'local-embed', 'build', 'qwen3-embedding-0.6b', '--local-only', '--json',
        ]))
        assert second['changed'] is False
        assert len(qwen_enc.passage_calls) == prior_calls

    # Paid cache, OpenAI current pointer, cost ledger, and frozen pilot remain byte-for-byte untouched!
    assert _tree_hashes(lib.state / 'semantic' / 'cache') == paid_cache_before
    assert hashlib.sha256((lib.state / 'semantic' / 'current.json').read_bytes()).hexdigest() == sem_current_before
    assert hashlib.sha256(costs_path.read_bytes()).hexdigest() == costs_before
    assert _tree_hashes(lib.state / 'pilot') == pilot_before


@pytest.mark.parametrize(
    ('openai_dists', 'local_dists', 'expected_top_two_titles', 'expected_beaten_title'),
    [
        # Case 1: OpenAI raw distances are TINY (0.01, 0.02) while Local raw distances are HUGE (0.85, 0.90).
        # Pure rank fusion MUST place Local rank #1 (RestrictedGamma) strictly ahead of OpenAI rank #2 (OpenBeta)!
        ((0.01, 0.02), (0.85, 0.90), {'OpenAlpha', 'RestrictedGamma'}, 'OpenBeta'),
        # Case 2 (mirror): Local raw distances are TINY (0.01, 0.02) while OpenAI raw distances are HUGE (0.85, 0.90).
        # Pure rank fusion MUST place OpenAI rank #1 (OpenAlpha) strictly ahead of Local rank #2 (RestrictedDelta)!
        ((0.85, 0.90), (0.01, 0.02), {'OpenAlpha', 'RestrictedGamma'}, 'RestrictedDelta'),
    ],
)
def test_mixed_library_rank_fusion_without_raw_distance_calibration_standard_and_hybrid_rerank(
    tmp_path,
    monkeypatch,
    openai_dists,
    local_dists,
    expected_top_two_titles,
    expected_beaten_title,
):
    lib, ids = _build_mixed_four_book_library(tmp_path)
    _accept_budget(lib)
    sem.configure_engine(lib, 'openai', approval_evidence='Synthetic OpenAI approval')

    query_phrase = 'wayfarers sanctuary horizon'  # Zero lexical overlap with any book prose!
    openai_calls = _install_fake_openai(
        monkeypatch,
        keyword_distances={
            'open_canary_alpha': (0, 1, openai_dists[0]),
            'open_canary_beta': (0, 2, openai_dists[1]),
        },
        query_axes={query_phrase: 0},
    )
    sem.build_index(lib)

    local_enc = ConfigurableFakeLocalEncoder(
        le.get_candidate('qwen3-embedding-0.6b'),
        keyword_distances={
            'secret_local_canary_gamma': (0, 1, local_dists[0]),
            'secret_local_canary_delta': (0, 2, local_dists[1]),
        },
        query_axes={query_phrase: 0},
    )

    with le.use_local_encoder('qwen3-embedding-0.6b', local_enc):
        le.build_local_only_index(lib, 'qwen3-embedding-0.6b', activate=True)

        # 1. Standard combined search (hybrid=False) merges OpenAI + Local purely by rank!
        openai_calls.clear()
        std_res = lib.search(query_phrase, limit=10, connections=5, hybrid=False)
        assert std_res['direct'] == []  # Semantic-only hits NEVER enter direct!
        std_titles = [h['title'] for h in std_res['connections']]
        assert len(std_titles) == 4
        assert set(std_titles[:2]) == expected_top_two_titles
        assert std_titles.index(expected_beaten_title) >= 2
        by_title_std = {h['title']: h for h in std_res['connections']}
        assert by_title_std['OpenAlpha']['semantic_engine'] == 'openai'
        assert by_title_std['OpenAlpha']['semantic_rank'] == 1
        assert by_title_std['RestrictedGamma']['semantic_engine'] == 'local:qwen3-embedding-0.6b'
        assert by_title_std['RestrictedGamma']['semantic_rank'] == 1
        assert set(std_res['coverage']['semantic']['engines_used']) == {'openai', 'local:qwen3-embedding-0.6b'}

        # Verify OpenAI received ONLY the query string — ZERO restricted prose!
        assert len(openai_calls) == 1
        assert openai_calls[0]['texts'] == [query_phrase]
        sent_text = '\n'.join(t for call in openai_calls for t in call['texts'])
        assert 'SECRET_LOCAL_CANARY_GAMMA' not in sent_text
        assert 'SECRET_LOCAL_CANARY_DELTA' not in sent_text

        # 2. Hybrid RRF search (hybrid=True, rerank=False) merges purely by rank too!
        hyb_res = lib.search(query_phrase, limit=10, connections=5, hybrid=True, rerank=False)
        assert hyb_res['direct'] == []
        hyb_titles = [h['title'] for h in hyb_res['connections']]
        assert set(hyb_titles[:2]) == expected_top_two_titles
        assert hyb_titles.index(expected_beaten_title) >= 2
        assert all(h['match_kind'] == 'connection' for h in hyb_res['connections'])
        by_title_hyb = {h['title']: h for h in hyb_res['connections']}
        assert by_title_hyb['OpenAlpha']['fusion']['semantic_engine'] == 'openai'
        assert by_title_hyb['RestrictedGamma']['fusion']['semantic_engine'] == 'local:qwen3-embedding-0.6b'
        assert set(hyb_res['hybrid']['fusion']['semantic_engines']) == {'openai', 'local:qwen3-embedding-0.6b'}
        assert hyb_res['hybrid']['fusion']['semantic_candidates_by_engine'] == {
            'openai': 2,
            'local:qwen3-embedding-0.6b': 2,
        }

        # 3. Hybrid + on-device local reranker preserves match honesty and engine provenance!
        rerank_res = lib.search(query_phrase, limit=10, connections=5, hybrid=True, rerank=True, reranker='lexical')
        assert rerank_res['direct'] == []
        assert len(rerank_res['connections']) == 4
        assert all(h['match_kind'] == 'connection' for h in rerank_res['connections'])
        assert rerank_res['hybrid']['rerank']['enabled'] is True
        assert rerank_res['hybrid']['rerank']['local_only'] is True
        assert any(h['semantic_engine'] == 'local:qwen3-embedding-0.6b' for h in rerank_res['connections'])
        assert any(h['semantic_engine'] == 'openai' for h in rerank_res['connections'])

        # 4. Exact direct match on a restricted work keeps match_kind='direct' AND records local semantic_engine!
        direct_local = lib.search('Coastal watchtowers shelter weary sailors', hybrid=True, rerank=False)
        assert len(direct_local['direct']) == 1
        assert direct_local['direct'][0]['work_id'] == ids['gamma']
        assert direct_local['direct'][0]['match_kind'] == 'direct'
        assert direct_local['direct'][0]['semantic_engine'] == 'local:qwen3-embedding-0.6b'

        # 5. Searching with a filter narrowing eligibility strictly to a local_only work makes ZERO OpenAI calls!
        _install_socket_guard(monkeypatch)
        monkeypatch.setattr(provider, 'embed_openai', lambda *a, **kw: pytest.fail('OpenAI called when only local_only books are eligible!'))
        filtered_only_local = lib.search(
            'autumn squalls harbor refuge',
            filters={'book': ids['gamma']},
            hybrid=True,
            rerank=False,
        )
        assert filtered_only_local['coverage']['semantic']['engines_used'] == ['local:qwen3-embedding-0.6b']

        # 6. `--exact` calls NEITHER OpenAI NOR the local embedding encoder!
        local_q_before = len(local_enc.query_calls)
        exact_res = lib.search('Coastal watchtowers', engine='exact')
        assert len(local_enc.query_calls) == local_q_before
        assert exact_res['coverage']['semantic']['engines_used'] == []
        assert len(exact_res['direct']) == 1


def test_per_source_coverage_reporting_across_status_search_book_cli_and_http(tmp_path, monkeypatch):
    lib, ids = _build_mixed_four_book_library(tmp_path)

    # Phase 0: semantic search disabled -> every source reports `exact_only`.
    off_status = lib.status()['semantic']
    assert off_status['by_engine'] == {'exact_only': 4}
    assert all(src['engine'] == 'exact_only' for src in off_status['sources'])

    # Phase 1: OpenAI enabled & built; restricted local NOT enabled -> restricted works report `restricted_uncovered`.
    _accept_budget(lib)
    sem.configure_engine(lib, 'openai', approval_evidence='Synthetic OpenAI approval')
    _install_fake_openai(monkeypatch)
    sem.build_index(lib)

    pre_local = lib.status()['semantic']
    pre_by_id = {s['work_id']: s for s in pre_local['sources']}
    assert pre_by_id[ids['alpha']]['engine'] == 'openai'
    assert pre_by_id[ids['beta']]['engine'] == 'openai'
    assert pre_by_id[ids['gamma']]['engine'] == 'restricted_uncovered'
    assert pre_by_id[ids['delta']]['engine'] == 'restricted_uncovered'
    assert pre_local['provider_covered_books'] == 2
    assert pre_local['local_covered_books'] == 0
    assert pre_local['local_only_uncovered_books'] == 2
    assert pre_local['by_engine'] == {'openai': 2, 'restricted_uncovered': 2}

    # Phase 2: Build local-only semantic coverage for restricted works -> mixed coverage!
    local_enc = ConfigurableFakeLocalEncoder(le.get_candidate('qwen3-embedding-0.6b'))
    with le.use_local_encoder('qwen3-embedding-0.6b', local_enc):
        le.build_local_only_index(lib, 'qwen3-embedding-0.6b', activate=True)

        # Add two new books (1 open, 1 restricted) and run exact-only sync so pending states are also covered!
        docx(
            lib.root / 'OpenPending' / 'OpenPending.docx',
            [('Heading1', 'New Open'), 'New unrestricted text awaiting OpenAI semantic update.'],
        )
        docx(
            lib.root / 'RestrictedPending' / 'RestrictedPending.docx',
            [('Heading1', 'New Local'), 'New licensed text awaiting local semantic update.'],
        )
        lib.sync(semantic=False)
        all_books = {b['title']: b['id'] for b in lib.books()}
        open_pending_id = all_books['OpenPending']
        rest_pending_id = all_books['RestrictedPending']
        lib.set_ai_permission(
            rest_pending_id,
            'local_only',
            reason='Licensed library e-resource.',
            origin='institutional_license',
        )

        # Now rebuild BOTH so alpha/beta/open_pending are openai, gamma/delta/rest_pending are local:qwen3-embedding-0.6b,
        # then verify fresh mixed state first, then verify pending state!
        pending_status = lib.status()['semantic']
        p_map = {s['work_id']: s for s in pending_status['sources']}
        # Exact generation advanced -> stale works report pending with accurate target_engine!
        assert p_map[open_pending_id]['engine'] == 'pending'
        assert p_map[open_pending_id]['target_engine'] == 'openai'
        assert p_map[rest_pending_id]['engine'] == 'pending'
        assert p_map[rest_pending_id]['target_engine'] == 'local:qwen3-embedding-0.6b'

        # Run full sync (updates OpenAI for open works + local candidate for restricted works!).
        sync_res = lib.sync(semantic=True)
        assert sync_res['semantic']['coverage_books'] == 3
        assert sync_res['restricted_local_semantic']['coverage_books'] == 3

        ready_status = lib.status()['semantic']
        r_map = {s['work_id']: s for s in ready_status['sources']}
        assert r_map[ids['alpha']]['engine'] == 'openai'
        assert r_map[ids['beta']]['engine'] == 'openai'
        assert r_map[open_pending_id]['engine'] == 'openai'
        assert r_map[ids['gamma']]['engine'] == 'local:qwen3-embedding-0.6b'
        assert r_map[ids['delta']]['engine'] == 'local:qwen3-embedding-0.6b'
        assert r_map[rest_pending_id]['engine'] == 'local:qwen3-embedding-0.6b'
        assert ready_status['provider_covered_books'] == 3
        assert ready_status['local_covered_books'] == 3
        assert ready_status['local_only_covered_books'] == 3
        assert ready_status['local_only_uncovered_books'] == 0
        assert ready_status['total_semantic_covered_books'] == 6
        assert ready_status['by_engine'] == {'local:qwen3-embedding-0.6b': 3, 'openai': 3}

        # Book detail reports its exact per-source engine!
        assert lib.book(ids['alpha'])['semantic_coverage']['engine'] == 'openai'
        assert lib.book(ids['gamma'])['semantic_coverage']['engine'] == 'local:qwen3-embedding-0.6b'

        # CLI `local-embed restricted` status reports identical per-source coverage!
        cli_restricted = cli_run(cli_parser().parse_args([
            '--root', str(lib.root), 'local-embed', 'restricted', '--json',
        ]))
        assert cli_restricted['enabled'] is True
        assert cli_restricted['candidate_id'] == 'qwen3-embedding-0.6b'
        assert cli_restricted['by_engine'] == {'local:qwen3-embedding-0.6b': 3, 'openai': 3}

        # HTTP TestClient end-to-end verification: /api/ui/status, /api/ui/books/{id}, POST /api/ui/search!
        app = create_app(lib, enable_intake_worker=False)
        client = TestClient(app, base_url=ORIGIN)

        status_resp = client.get('/api/ui/status')
        assert status_resp.status_code == 200
        http_sem = status_resp.json()['data']['status']['semantic']
        assert http_sem['by_engine'] == {'local:qwen3-embedding-0.6b': 3, 'openai': 3}
        assert len(http_sem['sources']) == 6

        book_resp = client.get(f"/api/ui/books/{ids['gamma']}")
        assert book_resp.status_code == 200
        book_data = book_resp.json()['data']
        assert book_data['semantic_coverage']['engine'] == 'local:qwen3-embedding-0.6b'
        assert book_data['semantic_coverage']['ai_permission'] == 'local_only'

        boot = client.get('/api/ui/bootstrap')
        csrf = boot.json()['csrf']
        search_resp = client.post(
            '/api/ui/search',
            json={'fields': {'q': 'watchtowers estuaries', 'engine': ''}},
            headers={'origin': ORIGIN, 'x-csrf-token': csrf},
        )
        assert search_resp.status_code == 200
        search_result = search_resp.json()['data']['result']
        assert search_result['coverage']['semantic']['by_engine'] == {
            'local:qwen3-embedding-0.6b': 3,
            'openai': 3,
        }


def test_engine_agnostic_local_default_and_legacy_local_zero_duplicate_indexing(tmp_path, monkeypatch):
    """Works whether OpenAI is default OR an on-device local engine is the library default."""
    lib, ids = _build_mixed_four_book_library(tmp_path)

    # Hard guard: ZERO OpenAI budget accepted, ZERO network sockets, ZERO OpenAI calls!
    _install_socket_guard(monkeypatch)
    monkeypatch.setattr(provider, 'embed_openai', lambda *a, **kw: pytest.fail('OpenAI called with local default!'))

    # Enable modern local candidate as the primary library default WITHOUT accepting paid OpenAI budget!
    enabled = cli_run(cli_parser().parse_args([
        '--root', str(lib.root),
        'semantic', 'enable',
        '--engine', 'local:qwen3-embedding-0.6b',
        '--approval-evidence', 'Owner chose on-device local default.',
        '--json',
    ]))
    assert enabled['engine'] == 'local:qwen3-embedding-0.6b'
    assert public_config.settings_status(lib)['budget_accepted'] is False

    # Even if a separate restricted_local_semantic candidate was previously configured,
    # the local default supersedes it with ZERO duplicate indexing and ZERO duplicate search!
    le.configure_restricted_local(lib, 'arctic-embed-l-v2', enabled=True)
    arctic_enc = ConfigurableFakeLocalEncoder(le.get_candidate('arctic-embed-l-v2'))
    qwen_enc = ConfigurableFakeLocalEncoder(
        le.get_candidate('qwen3-embedding-0.6b'),
        keyword_distances={
            'open_canary_alpha': (0, 1, 0.05),
            'secret_local_canary_gamma': (0, 2, 0.10),
        },
        query_axes={'sanctuary horizon': 0},
    )

    with le.use_local_encoder('qwen3-embedding-0.6b', qwen_enc), le.use_local_encoder('arctic-embed-l-v2', arctic_enc):
        # Estimate works locally with zero paid spend.
        est = cli_run(cli_parser().parse_args([
            '--root', str(lib.root), 'semantic', 'estimate', '--json',
        ]))
        assert est['engine'] == 'local:qwen3-embedding-0.6b'
        assert est['estimated_api_dollars'] == 0
        assert est['local_only_skipped_books'] == 0

        # Sync builds ONE single whole-library local index covering all 4 books (open + local_only)!
        sync_res = lib.sync(semantic=True)
        assert sync_res['semantic']['coverage_books'] == 4
        assert sync_res['semantic']['local_only_skipped_books'] == 0
        assert 'restricted_local_semantic' not in sync_res
        assert arctic_enc.passage_calls == []  # Zero duplicate indexing!

        st = lib.status()['semantic']
        assert st['state'] == 'ready'
        assert st['engine'] == 'local:qwen3-embedding-0.6b'
        assert st['coverage_books'] == 4
        assert st['local_only_skipped_books'] == 0
        assert st['local_only_covered_books'] == 2
        assert st['provider_covered_books'] == 0
        assert st['local_covered_books'] == 4
        assert st['by_engine'] == {'local:qwen3-embedding-0.6b': 4}
        assert st['restricted_local']['active'] is False
        assert st['restricted_local']['state'] == 'superseded_by_local_default'

        # Calling build_local_only_index on the primary default candidate MUST NOT narrow the whole-library index!
        res_local_only = le.build_local_only_index(lib, 'qwen3-embedding-0.6b', activate=False)
        assert res_local_only['already_covered_by_default_local_engine'] is True
        assert res_local_only['coverage_books'] == 4  # All 4 works preserved!

        # Both standard search AND hybrid+rerank search query qwen once (never arctic!) and return open + restricted!
        std = lib.search('sanctuary horizon', hybrid=False)
        assert std['coverage']['semantic']['engines_used'] == ['local:qwen3-embedding-0.6b']
        assert arctic_enc.query_calls == []
        titles = {h['title'] for h in std['connections']}
        assert {'OpenAlpha', 'RestrictedGamma'}.issubset(titles)
        assert all(h['semantic_engine'] == 'local:qwen3-embedding-0.6b' for h in std['connections'])

        hyb = lib.search('sanctuary horizon', hybrid=True, rerank=True, reranker='lexical')
        assert hyb['direct'] == []
        assert all(h['match_kind'] == 'connection' for h in hyb['connections'])
        assert hyb['hybrid']['fusion']['semantic_engines'] == ['local:qwen3-embedding-0.6b']

    # Sub-case C: Primary semantic engine disabled, ONLY restricted local enabled -> local_only works still searchable!
    sem.disable_engine(lib)
    le.configure_restricted_local(lib, 'qwen3-embedding-0.6b', enabled=True)
    with le.use_local_encoder('qwen3-embedding-0.6b', qwen_enc):
        only_r = lib.search('sanctuary horizon', hybrid=False)
        assert only_r['coverage']['semantic']['engines_used'] == ['local:qwen3-embedding-0.6b']
        # Only local_only works are queried via restricted_local when primary semantic is off!
        returned_work_ids = {h['work_id'] for h in only_r['connections']}
        assert returned_work_ids.issubset({ids['gamma'], ids['delta']})
        assert ids['gamma'] in returned_work_ids
        s_map = {s['work_id']: s['engine'] for s in only_r['coverage']['semantic']['sources']}
        assert s_map[ids['alpha']] == 'exact_only'
        assert s_map[ids['gamma']] == 'local:qwen3-embedding-0.6b'

    # Sub-case B: Legacy `'local'` primary engine end-to-end -> zero duplicate indexing, per-source reports `'local'`.
    legacy_lib, legacy_ids = _build_mixed_four_book_library(tmp_path / 'legacy_local')

    class _FakeLegacyTokenizer:
        def __init__(self):
            self.words: dict[str, int] = {}
            self.by_id: dict[int, str] = {}

        def __call__(self, text, add_special_tokens=True, truncation=False, return_offsets_mapping=False):
            tokens = []
            offsets = []
            for m in re.finditer(r'\S+', text):
                word = m.group(0)
                if word not in self.words:
                    n = len(self.words) + 1
                    self.words[word] = n
                    self.by_id[n] = word
                tokens.append(self.words[word])
                offsets.append((m.start(), m.end()))
            out = {'input_ids': ([0] if add_special_tokens else []) + tokens + ([0] if add_special_tokens else [])}
            if return_offsets_mapping:
                out['offset_mapping'] = offsets
            return out

        def decode(self, tokens):
            return ' '.join(self.by_id.get(t, '') for t in tokens)

    monkeypatch.setattr(provider, 'local_model', lambda: type('FakeLegacyModel', (), {'tokenizer': _FakeLegacyTokenizer()})())
    monkeypatch.setattr(provider, 'local_revision', lambda: 'synthetic-legacy-rev-1')

    def fake_embed_local(texts, *, kind='passage', batch_size=64):
        rows = []
        for raw in texts:
            low = raw.lower()
            if kind == 'query' and 'sanctuary horizon' in low:
                vec = np.zeros(provider.LOCAL_DIMENSIONS, dtype=np.float32)
                vec[0] = 1.0
            elif 'open_canary_alpha' in low:
                vec = _vector_at_cosine_distance(provider.LOCAL_DIMENSIONS, 0, 1, 0.05)
            elif 'secret_local_canary_gamma' in low:
                vec = _vector_at_cosine_distance(provider.LOCAL_DIMENSIONS, 0, 2, 0.09)
            else:
                vec = np.zeros(provider.LOCAL_DIMENSIONS, dtype=np.float32)
                digest = hashlib.sha256(low.encode('utf-8')).digest()
                vec[40 + (digest[0] % 32)] = 1.0
                vec = _unit(vec)
            rows.append(vec)
        return np.vstack(rows).astype(np.float32)

    monkeypatch.setattr(provider, 'embed_local', fake_embed_local)
    sem.configure_engine(legacy_lib, 'local', approval_evidence='Owner chose legacy local primary engine.')
    le.configure_restricted_local(legacy_lib, 'arctic-embed-l-v2', enabled=True)
    legacy_arctic = ConfigurableFakeLocalEncoder(le.get_candidate('arctic-embed-l-v2'))
    with le.use_local_encoder('arctic-embed-l-v2', legacy_arctic):
        legacy_sync = legacy_lib.sync(semantic=True)
        assert legacy_sync['semantic']['engine'] == 'local'
        assert legacy_sync['semantic']['coverage_books'] == 4
        assert legacy_sync['semantic']['local_only_skipped_books'] == 0
        assert 'restricted_local_semantic' not in legacy_sync
        assert legacy_arctic.passage_calls == []

        legacy_lo = le.build_local_only_index(legacy_lib, 'arctic-embed-l-v2', activate=False)
        assert legacy_lo['already_covered_by_default_local_engine'] is True
        assert legacy_lo['primary_engine'] == 'local'
        assert legacy_lo['changed'] is False
        assert legacy_arctic.passage_calls == []

        legacy_st = legacy_lib.status()['semantic']
        assert legacy_st['state'] == 'ready'
        assert legacy_st['engine'] == 'local'
        assert legacy_st['by_engine'] == {'local': 4}
        assert legacy_st['local_covered_books'] == 4
        assert legacy_st['local_only_covered_books'] == 2
        assert legacy_st['provider_covered_books'] == 0
        assert legacy_st['restricted_local']['active'] is False
        assert legacy_st['restricted_local']['state'] == 'superseded_by_local_default'

        legacy_search = legacy_lib.search('sanctuary horizon', hybrid=False)
        assert legacy_search['coverage']['semantic']['engines_used'] == ['local']
        assert legacy_arctic.query_calls == []
        legacy_titles = {h['title'] for h in legacy_search['connections']}
        assert {'OpenAlpha', 'RestrictedGamma'}.issubset(legacy_titles)
        assert all(h['semantic_engine'] == 'local' for h in legacy_search['connections'])
        assert all(s['engine'] == 'local' for s in legacy_search['coverage']['semantic']['sources'])
        assert legacy_ids['gamma'] in {h['work_id'] for h in legacy_search['connections']}


def test_permission_flips_disable_reenable_and_zero_restricted_works_lifecycle(tmp_path, monkeypatch):
    lib, ids = _build_mixed_four_book_library(tmp_path)
    _accept_budget(lib)
    sem.configure_engine(lib, 'openai', approval_evidence='Synthetic OpenAI approval')
    openai_calls = _install_fake_openai(monkeypatch)
    local_enc = ConfigurableFakeLocalEncoder(le.get_candidate('qwen3-embedding-0.6b'))

    with le.use_local_encoder('qwen3-embedding-0.6b', local_enc):
        sem.build_index(lib)
        le.build_local_only_index(lib, 'qwen3-embedding-0.6b', activate=True)

        # Flip OpenBeta from external_allowed -> local_only!
        lib.set_ai_permission(
            ids['beta'],
            'local_only',
            reason='License updated to institutional restriction.',
            origin='institutional_license',
        )

        # Immediately BEFORE rebuild: OpenBeta is NOT reported as covered by openai (pending local build)!
        mid_map = {s['work_id']: s for s in lib.status()['semantic']['sources']}
        assert mid_map[ids['beta']]['engine'] == 'pending'
        assert mid_map[ids['beta']]['target_engine'] == 'local:qwen3-embedding-0.6b'

        # Sync updates OpenAI (excluding OpenBeta!) and incrementally adds ONLY OpenBeta's local shard!
        openai_calls.clear()
        local_enc.passage_calls.clear()
        sync_res = lib.sync(semantic=True)
        assert sync_res['semantic']['coverage_books'] == 1
        assert sync_res['restricted_local_semantic']['coverage_books'] == 3
        assert sync_res['restricted_local_semantic']['reused_works'] == 2
        assert sync_res['restricted_local_semantic']['rebuilt_works'] == 1
        openai_sent = '\n'.join(t for call in openai_calls for t in call['texts'])
        assert 'OPEN_CANARY_BETA' not in openai_sent
        local_sent = '\n'.join(t for batch in local_enc.passage_calls for t in batch)
        assert 'OPEN_CANARY_BETA' in local_sent
        assert 'SECRET_LOCAL_CANARY_GAMMA' not in local_sent  # Unchanged shard reused!

        # Disable restricted local -> shards preserved, per-source honestly switches to restricted_uncovered.
        dis = cli_run(cli_parser().parse_args([
            '--root', str(lib.root), 'local-embed', 'restricted', '--disable', '--json',
        ]))
        assert dis['enabled'] is False
        assert dis['by_engine'] == {'openai': 1, 'restricted_uncovered': 3}

        # Re-enable restricted local -> coverage returns immediately without rebuilding!
        reen = cli_run(cli_parser().parse_args([
            '--root', str(lib.root), 'local-embed', 'restricted', 'qwen3-embedding-0.6b', '--json',
        ]))
        assert reen['enabled'] is True
        assert reen['by_engine'] == {'local:qwen3-embedding-0.6b': 3, 'openai': 1}

        # Flip ALL restricted works to external_allowed (with explicit confirmation) -> 0 local_only works!
        for wid in (ids['beta'], ids['gamma'], ids['delta']):
            lib.set_ai_permission(
                wid,
                'external_allowed',
                reason='Confirmed public-domain edition.',
                origin='user_choice',
                confirm_less_restrictive=True,
            )
        empty_build = le.build_local_only_index(lib, 'qwen3-embedding-0.6b', activate=False)
        assert empty_build['changed'] is True
        assert empty_build['coverage_books'] == 0
        assert empty_build['scoped_work_ids'] == []
        assert empty_build['scope'] == le.RESTRICTED_LOCAL_SCOPE


@pytest.mark.parametrize(
    'corrupt_payload',
    [
        'null',
        '[]',
        '"local_only"',
        '{not valid json',
        '{"works": null}',
        '{"works": []}',
        '{"acquisitions": []}',
        '{"works": {"work_x": null}}',
        '{"works": {"work_x": "local_only"}}',
        '{"works": {"work_x": {"reason": "missing permission"}}}',
        '{"works": {"work_x": {"permission": "bogus"}}}',
    ],
)
def test_fail_closed_on_corrupt_ai_permissions_store(tmp_path, monkeypatch, corrupt_payload):
    lib, ids = _build_mixed_four_book_library(tmp_path)
    _accept_budget(lib)
    sem.configure_engine(lib, 'openai', approval_evidence='Synthetic OpenAI approval')
    _install_fake_openai(monkeypatch)
    sem.build_index(lib)

    # Forbid ANY OpenAI call once permission store is corrupt!
    monkeypatch.setattr(provider, 'embed_openai', lambda *a, **kw: pytest.fail('OpenAI called with corrupt permissions!'))

    perm_path = lib.state / 'ai-permissions.json'
    perm_path.write_text(corrupt_payload, encoding='utf-8')

    with pytest.raises(ValueError):
        ai_permissions.local_only_work_ids(lib)
    with pytest.raises(ValueError):
        ai_permissions.require_sources_external_allowed(lib.state, work_ids=[ids['alpha']])
    with pytest.raises(ValueError):
        sem.estimate_index(lib, engine='openai')
    with pytest.raises(ValueError):
        sem.build_index(lib, force=True)
    with pytest.raises(ValueError):
        sem.search(lib, 'fresh query never cached')
    with pytest.raises(ValueError):
        le.build_local_only_index(lib, 'qwen3-embedding-0.6b')


def test_fail_closed_on_symlinks_unreadable_dirs_and_corrupt_local_manifests(tmp_path, monkeypatch):
    lib, ids = _build_mixed_four_book_library(tmp_path)
    _accept_budget(lib)
    sem.configure_engine(lib, 'openai', approval_evidence='Synthetic OpenAI approval')
    _install_fake_openai(monkeypatch)
    sem.build_index(lib)

    local_enc = ConfigurableFakeLocalEncoder(le.get_candidate('qwen3-embedding-0.6b'))
    with le.use_local_encoder('qwen3-embedding-0.6b', local_enc):
        le.build_local_only_index(lib, 'qwen3-embedding-0.6b', activate=True)

    # 1. Symlinked ai-permissions.json fails closed!
    perm_path = lib.state / 'ai-permissions.json'
    saved_perm = perm_path.read_text(encoding='utf-8')
    decoy = tmp_path / 'decoy-perm.json'
    decoy.write_text('{"schema_version": 1, "works": {}, "acquisitions": {}}\n', encoding='utf-8')
    perm_path.unlink()
    perm_path.symlink_to(decoy)
    try:
        with pytest.raises(ValueError, match='symbolic link'):
            ai_permissions.local_only_work_ids(lib)
    finally:
        perm_path.unlink()
        perm_path.write_text(saved_perm, encoding='utf-8')

    # 2. Unreadable intakes/ directory fails closed via os.scandir (never silently skipped on Python 3.13+)!
    intakes_dir = lib.state / 'intakes'
    intakes_dir.mkdir(exist_ok=True)
    os.chmod(intakes_dir, 0o000)
    try:
        if os.geteuid() != 0:
            with pytest.raises(ValueError, match=r'could not be read|unreadable'):
                ai_permissions._iter_json_dir(intakes_dir, label='Intake directory')
    finally:
        os.chmod(intakes_dir, 0o755)

    # 3. Corrupt restricted_local_semantic config (JSON null, non-dict, traversal candidate_id) fails closed!
    cfg_path = lib.state / 'config.json'
    saved_cfg = cfg_path.read_text(encoding='utf-8')
    for bad_cfg in (
        'null',
        json.dumps({'restricted_local_semantic': None}),
        json.dumps({'restricted_local_semantic': []}),
        json.dumps({'restricted_local_semantic': {'enabled': 'yes', 'candidate_id': 'qwen3-embedding-0.6b'}}),
        json.dumps({'restricted_local_semantic': {'enabled': True}}),
        json.dumps({'restricted_local_semantic': {'enabled': True, 'candidate_id': '../evil'}}),
    ):
        cfg_path.write_text(bad_cfg, encoding='utf-8')
        with pytest.raises(ValueError):
            le.restricted_local_settings(lib.state)
    cfg_path.write_text(saved_cfg, encoding='utf-8')

    # 4. Corrupt local candidate current.json (`null` & non-dict) fails closed on build/estimate,
    #    and search stays safe (reports error warning, never crashes exact search, never leaks to OpenAI)!
    cand_current = lib.state / 'semantic' / 'local-candidates' / 'qwen3-embedding-0.6b' / 'current.json'
    saved_manifest = cand_current.read_text(encoding='utf-8')
    try:
        for bad_manifest in ('null', '[]', '{"works": null}'):
            cand_current.write_text(bad_manifest, encoding='utf-8')
            with pytest.raises(ValueError):
                le.estimate_local_only_disk(lib, 'qwen3-embedding-0.6b')
            with pytest.raises(ValueError):
                le.build_local_only_index(lib, 'qwen3-embedding-0.6b')

            res = lib.search('Coastal watchtowers', hybrid=False)
            assert res['coverage']['semantic']['restricted_local']['state'] == 'error'
            assert any('unreadable or corrupt' in w for w in res['warnings'])
            assert len(res['direct']) == 1  # Exact search remains healthy!
    finally:
        cand_current.write_text(saved_manifest, encoding='utf-8')

    # 5. Unreadable candidate directory (`chmod 0o000`) fails closed on coverage, estimate, AND search!
    cand_dir = lib.state / 'semantic' / 'local-candidates' / 'qwen3-embedding-0.6b'
    os.chmod(cand_dir, 0o000)
    try:
        if os.geteuid() != 0:
            cov = le.local_candidate_coverage(lib, 'qwen3-embedding-0.6b')
            assert cov['state'] == 'error'
            with pytest.raises(ValueError):
                le.estimate_local_only_disk(lib, 'qwen3-embedding-0.6b')
            with pytest.raises(ValueError, match='unreadable'):
                le.search_local_candidate(lib, 'watchtowers', candidate_id='qwen3-embedding-0.6b')
    finally:
        os.chmod(cand_dir, 0o755)


def test_local_default_intake_scope_cached_only_and_filtered_coverage(tmp_path, monkeypatch):
    """Phase-2 regressions: intake scope on local:<cand>, cached_only, semantic.json refresh, filtered counts."""
    lib, ids = _build_mixed_four_book_library(tmp_path)
    fake_enc = ConfigurableFakeLocalEncoder(le.get_candidate('qwen3-embedding-0.6b'))

    with le.use_local_encoder('qwen3-embedding-0.6b', fake_enc):
        # 1. Configure local:<cand> as primary engine and run intake-scoped build_index for ONE file only.
        sem.configure_engine(
            lib,
            'local:qwen3-embedding-0.6b',
            approval_evidence='Explicit test choice of on-device local default',
        )
        cat = lib._catalog()
        alpha_files = [fid for fid, rec in cat['files'].items() if rec.get('work_id') == ids['alpha']]
        assert len(alpha_files) == 1
        scoped_build = sem.build_index(
            lib,
            allowed_file_ids=alpha_files,
            source_bindings={alpha_files[0]: {'sha256': cat['files'][alpha_files[0]]['sha256']}},
        )
        # Must index ONLY alpha (respecting intake authorization boundary), NOT unauthorized sibling works!
        assert scoped_build['work_ids'] == [ids['alpha']]
        assert scoped_build['coverage_books'] == 1

        # 2. semantic_library.search(..., cached_only=True) raises CachedQueryMissing before caching, succeeds after.
        with pytest.raises(sem.CachedQueryMissing):
            sem.search(lib, 'uncached harbor query', cached_only=True)
        live_hits = sem.search(lib, 'uncached harbor query', cached_only=False)
        assert isinstance(live_hits, list)
        cached_hits = sem.search(lib, 'uncached harbor query', cached_only=True)
        assert [h['passage_id'] for h in cached_hits] == [h['passage_id'] for h in live_hits]

        # 3. build_local_only_index while primary is local:<same_cand> preserves whole-library index AND updates semantic.json!
        full_res = le.build_local_only_index(lib, 'qwen3-embedding-0.6b')
        assert full_res['already_covered_by_default_local_engine'] is True
        assert full_res['coverage_books'] == 4
        sem_meta = json.loads((lib.state / 'semantic.json').read_text(encoding='utf-8'))
        assert sem_meta['coverage_books'] == 4
        assert sem_meta['engine'] == 'local:qwen3-embedding-0.6b'

        # 4. Filtered search keeps coverage['semantic'] counts strictly scoped to the filtered work!
        filtered = lib.search('harbor', filters={'book': ids['gamma']}, hybrid=False)
        sem_cov = filtered['coverage']['semantic']
        assert len(sem_cov['sources']) == 1
        assert sem_cov['sources'][0]['work_id'] == ids['gamma']
        assert sem_cov['local_only_books'] == 1
        assert sem_cov['local_covered_books'] == 1
        assert sem_cov['provider_covered_books'] == 0

    # 5. Enabled restricted_local with not_built index + primary OpenAI emits ONE clean warning (no double-warn).
    lib2, _ids2 = _build_mixed_four_book_library(tmp_path / 'second')
    _accept_budget(lib2)
    sem.configure_engine(lib2, 'openai', approval_evidence='Synthetic OpenAI approval')
    _install_fake_openai(monkeypatch)
    sem.build_index(lib2)
    le.configure_restricted_local(lib2, 'qwen3-embedding-0.6b', enabled=True)
    res_not_built = lib2.search('watchtowers', hybrid=False)
    restricted_warnings = [w for w in res_not_built['warnings'] if 'local-only' in w]
    assert len(restricted_warnings) == 1
    assert res_not_built['coverage']['semantic']['restricted_local']['state'] == 'not_built'


def test_cli_validation_guards_for_local_only_restricted_and_semantic_engine(tmp_path):
    lib, ids = _build_mixed_four_book_library(tmp_path)

    # Reject combining --local-only with --work-id on build & estimate.
    with pytest.raises(ValueError, match='Do not combine'):
        cli_run(cli_parser().parse_args([
            '--root', str(lib.root), 'local-embed', 'build', 'qwen3-embedding-0.6b',
            '--local-only', '--work-id', ids['gamma'],
        ]))
    with pytest.raises(ValueError, match='Do not combine'):
        cli_run(cli_parser().parse_args([
            '--root', str(lib.root), 'local-embed', 'estimate', 'qwen3-embedding-0.6b',
            '--local-only', '--work-id', ids['gamma'],
        ]))

    # Reject --local-only on read-only / download / restricted actions.
    with pytest.raises(ValueError):
        cli_run(cli_parser().parse_args(['--root', str(lib.root), 'local-embed', 'status', '--local-only']))
    with pytest.raises(ValueError):
        cli_run(cli_parser().parse_args([
            '--root', str(lib.root), 'local-embed', 'download', 'qwen3-embedding-0.6b',
            '--confirm-download', '--local-only',
        ]))

    # Reject --disable outside restricted or combined with a candidate ID.
    with pytest.raises(ValueError):
        cli_run(cli_parser().parse_args(['--root', str(lib.root), 'local-embed', 'status', '--disable']))
    with pytest.raises(ValueError):
        cli_run(cli_parser().parse_args([
            '--root', str(lib.root), 'local-embed', 'restricted', 'qwen3-embedding-0.6b', '--disable',
        ]))

    # Reject budget flags with local engine on `semantic enable`.
    with pytest.raises(ValueError, match='omit budget flags'):
        cli_run(cli_parser().parse_args([
            '--root', str(lib.root), 'semantic', 'enable',
            '--engine', 'local:qwen3-embedding-0.6b', '--accept-budget',
        ]))

    # Reject invalid engine BEFORE mutating budget/config.json!
    with pytest.raises(ValueError):
        cli_run(cli_parser().parse_args([
            '--root', str(lib.root), 'semantic', 'enable',
            '--engine', 'bogus-engine', '--accept-budget',
        ]))
    assert public_config.settings_status(lib)['budget_accepted'] is False

    # Pure unit check on hybrid.merge_semantic_rankings & reciprocal_rank_fusion validation.
    merged = hybrid.merge_semantic_rankings({
        'openai': ['p_open_1', 'p_open_2'],
        'local:qwen3-embedding-0.6b': ['p_loc_1', 'p_loc_2'],
    })
    assert {m['passage_id'] for m in merged[:2]} == {'p_open_1', 'p_loc_1'}
    assert {m['passage_id'] for m in merged[2:]} == {'p_open_2', 'p_loc_2'}
    with pytest.raises(ValueError, match='not both'):
        hybrid.reciprocal_rank_fusion(
            ['e1'], ['s1'], direct_ids={'e1'}, semantic_lists={'openai': ['s1']},
        )


def test_fail_closed_cached_only_empty_scope_subject_and_pending_counts(
    tmp_path, monkeypatch
):
    """Regressions for fail-closed engine parsing, cached-only queries, empty scope, subject filters, and pending counts."""
    # Unknown or traversal local:<id> fails closed in is_external_semantic_engine & build_local_only_index.
    assert ai_permissions.is_external_semantic_engine('local:../evil') is True
    assert ai_permissions.is_external_semantic_engine('local:unknown-candidate') is True
    assert ai_permissions.is_external_semantic_engine('local:qwen3-embedding-0.6b') is False
    assert ai_permissions.is_external_semantic_engine('local') is False

    lib, ids = _build_mixed_four_book_library(tmp_path / 'd1')
    le.configure_restricted_local(lib, 'qwen3-embedding-0.6b', enabled=True)
    cfg_path = lib.state / 'config.json'
    cfg = json.loads(cfg_path.read_text(encoding='utf-8'))
    cfg['semantic'] = {'enabled': True, 'full_build_approved': True, 'engine': 'local:../evil'}
    cfg_path.write_text(json.dumps(cfg, indent=2) + '\n', encoding='utf-8')
    with pytest.raises(ValueError):
        le.build_local_only_index(lib, 'qwen3-embedding-0.6b')
    sync_invalid = lib.sync(semantic=True)
    assert sync_invalid['semantic']['state'] == 'pending'
    assert sync_invalid['semantic']['exact_search_available'] is True
    assert sync_invalid['restricted_local_semantic']['state'] == 'pending'
    assert sync_invalid['restricted_local_semantic']['exact_search_available'] is True
    assert not (lib.state / 'semantic' / 'local-candidates' / 'qwen3-embedding-0.6b' / 'current.json').exists()

    # Primary local:<cand> empty allowed_file_ids, cached_only_queries(), and pending_update counts.
    lib2, _ids2 = _build_mixed_four_book_library(tmp_path / 'd237')
    fake_enc = ConfigurableFakeLocalEncoder(le.get_candidate('qwen3-embedding-0.6b'))
    with le.use_local_encoder('qwen3-embedding-0.6b', fake_enc):
        sem.configure_engine(
            lib2, 'local:qwen3-embedding-0.6b', approval_evidence='Explicit local default'
        )
        # Empty allowed_file_ids=[] returns an empty no-op build without crashing.
        empty_build = sem.build_index(lib2, allowed_file_ids=[], source_bindings={})
        assert empty_build['coverage_books'] == 0
        assert empty_build['work_ids'] == []
        assert empty_build['windows'] == 0
        assert empty_build['changed'] is False

        # Full build, then cached_only_queries(True) context manager blocks uncached query encoding.
        sem.build_index(lib2)
        q_dir = lib2.state / 'semantic' / 'local-candidates' / 'qwen3-embedding-0.6b' / 'queries'
        before_q_calls = len(fake_enc.query_calls)
        before_q_files = sorted(q_dir.rglob('*.npy')) if q_dir.exists() else []
        with pytest.raises(sem.CachedQueryMissing):
            with sem.cached_only_queries(True):
                sem.search(lib2, 'context-manager uncached query')
        assert len(fake_enc.query_calls) == before_q_calls
        assert (sorted(q_dir.rglob('*.npy')) if q_dir.exists() else []) == before_q_files

        # After adding a 5th book via exact-only sync (pending_update), status() counts remain self-consistent.
        docx(
            lib2.root / 'EpsilonExtra' / 'EpsilonExtra.docx',
            [
                ('Heading1', 'Chapter 1'),
                'Fresh harbor ledger entries recorded after the local build.',
            ],
        )
        lib2.sync(semantic=False)
        st_pending = sem.status(lib2)
        assert st_pending['state'] == 'pending_update'
        assert st_pending['coverage_books'] == 4
        assert st_pending['local_covered_books'] == 4
        assert st_pending['total_semantic_covered_books'] == 4
        assert st_pending['eligible_unindexed_books'] == 1
        assert st_pending['by_engine'] == {'local:qwen3-embedding-0.6b': 4, 'pending': 1}
        by_id_p = {s['work_id']: s for s in st_pending['sources']}
        eps_id = next(b['id'] for b in lib2.books() if b['title'] == 'EpsilonExtra')
        assert by_id_p[eps_id]['engine'] == 'pending'
        assert by_id_p[eps_id]['covered'] is False
        assert all(by_id_p[wid]['stale'] is False and by_id_p[wid]['covered'] is True for wid in _ids2.values())

    # Disjoint work_ids short-circuit, engines_used accuracy, subject/form scope, and local_only_books.
    lib3, ids3 = _build_mixed_four_book_library(tmp_path / 'd56')
    lib3.annotate(
        ids3['gamma'],
        {
            'field': 'profile',
            'value': {'subjects': ['maritime'], 'forms': ['chronicle']},
            'evidence': 'Synthetic test profile',
        },
    )
    lib3.sync(semantic=False, rebuild=True)
    _accept_budget(lib3)
    sem.configure_engine(lib3, 'openai', approval_evidence='Synthetic OpenAI approval')
    openai_calls = _install_fake_openai(monkeypatch)
    sem.build_index(lib3)

    local_enc3 = ConfigurableFakeLocalEncoder(le.get_candidate('qwen3-embedding-0.6b'))
    with le.use_local_encoder('qwen3-embedding-0.6b', local_enc3):
        le.build_local_only_index(lib3, 'qwen3-embedding-0.6b', activate=True)

        # Subject/form filter matching only local_only work `gamma` makes ZERO OpenAI calls and scopes coverage.
        openai_before = len(openai_calls)
        subj_res = lib3.search('watchtowers', filters={'subject': 'maritime'}, hybrid=False)
        assert len(openai_calls) == openai_before
        subj_cov = subj_res['coverage']['semantic']
        assert [s['work_id'] for s in subj_cov['sources']] == [ids3['gamma']]
        assert subj_cov['engines_used'] == ['local:qwen3-embedding-0.6b']

        # Explicit local_candidate search includes local_only_books.
        cand_res = lib3.search('watchtowers', local_candidate='qwen3-embedding-0.6b', hybrid=False)
        assert cand_res['coverage']['semantic']['local_only_books'] == 2

        # Newly restricted unbuilt work does not trigger local query encoding/caching or false engines_used.
        ai_permissions.set_work_permission(
            lib3, ids3['alpha'], ai_permissions.LOCAL_ONLY, origin='user_choice', reason='Now restricted'
        )
        q_dir3 = lib3.state / 'semantic' / 'local-candidates' / 'qwen3-embedding-0.6b' / 'queries'
        calls_before = len(local_enc3.query_calls)
        files_before = sorted(q_dir3.rglob('*.npy')) if q_dir3.exists() else []
        assert le.search_local_candidate(
            lib3, 'unbuilt restricted query', candidate_id='qwen3-embedding-0.6b', work_ids=[ids3['alpha']]
        ) == []
        assert len(local_enc3.query_calls) == calls_before
        assert (sorted(q_dir3.rglob('*.npy')) if q_dir3.exists() else []) == files_before

        unbuilt_res = lib3.search('harbor', filters={'book': ids3['alpha']}, hybrid=False)
        assert len(local_enc3.query_calls) == calls_before
        assert (sorted(q_dir3.rglob('*.npy')) if q_dir3.exists() else []) == files_before
        assert 'local:qwen3-embedding-0.6b' not in unbuilt_res['coverage']['semantic']['engines_used']


def test_privacy_fail_closed_pause_toctou_fifo_and_scoped_counts(
    tmp_path, monkeypatch
):
    """End-to-end regressions for privacy scoping, fail-closed stores, pause, TOCTOU, symlinks, and FIFOs."""
    # text_type filter, all-restricted OpenAI index, unindexed external filter, empty eligibility.
    lib, ids = _build_mixed_four_book_library(tmp_path / 'd1_privacy')
    with lib._db() as db:
        gamma_pid = db.execute('SELECT id FROM passages WHERE work_id=?', (ids['gamma'],)).fetchone()['id']
    lib.annotate(
        gamma_pid,
        {'field': 'text_type', 'value': 'commentary', 'evidence': 'Synthetic commentary passage'},
    )
    lib.sync(semantic=False, rebuild=True)
    _accept_budget(lib)
    sem.configure_engine(lib, 'openai', approval_evidence='Synthetic OpenAI approval')
    openai_calls = _install_fake_openai(monkeypatch)
    sem.build_index(lib)

    qwen_enc = ConfigurableFakeLocalEncoder(le.get_candidate('qwen3-embedding-0.6b'))
    with le.use_local_encoder('qwen3-embedding-0.6b', qwen_enc):
        le.build_local_only_index(lib, 'qwen3-embedding-0.6b', activate=True)

        # text_type filter matching ONLY local_only work `gamma` -> ZERO OpenAI calls.
        oa_before = len(openai_calls)
        tt_res = lib.search('watchtowers', filters={'text_type': 'commentary'}, hybrid=False)
        assert len(openai_calls) == oa_before
        tt_cov = tt_res['coverage']['semantic']
        assert tt_cov['engines_used'] == ['local:qwen3-embedding-0.6b']
        assert [s['work_id'] for s in tt_cov['sources']] == [ids['gamma']]
        assert tt_cov['total_books'] == 1
        assert tt_cov['restricted_local']['local_only_books'] == 1
        assert tt_cov['restricted_local']['coverage_books'] == 1

        # cached_only_queries(True) blocks local query encoding across mixed & local_candidate search.
        q_before = len(qwen_enc.query_calls)
        with sem.cached_only_queries(True):
            cached_mixed = lib.search('brand new uncached mixed query', hybrid=False)
            assert len(qwen_enc.query_calls) == q_before
            assert any('unavailable' in w for w in cached_mixed['warnings'])
            cached_cand = lib.search(
                'brand new uncached cand query', local_candidate='qwen3-embedding-0.6b', hybrid=False
            )
            assert len(qwen_enc.query_calls) == q_before
            assert any('unavailable' in w for w in cached_cand['warnings'])

        # Adding an unindexed external book via sync --exact keeps OpenAI pending_update counts consistent,
        # AND filtering to that unindexed external book makes ZERO OpenAI calls and omits 'openai' from engines_used.
        docx(
            lib.root / 'OpenUnindexed' / 'OpenUnindexed.docx',
            [('Heading1', 'New Shore'), 'Fresh estuary survey notes awaiting semantic build.'],
        )
        lib.sync(semantic=False)
        unindexed_id = next(b['id'] for b in lib.books() if b['title'] == 'OpenUnindexed')
        oa_status = sem.status(lib)
        assert oa_status['state'] == 'pending_update'
        assert oa_status['coverage_books'] == 2
        assert oa_status['provider_covered_books'] == 2
        assert oa_status['local_covered_books'] == 2
        assert oa_status['total_semantic_covered_books'] == 4
        assert oa_status['eligible_unindexed_books'] == 1
        assert oa_status['by_engine'] == {'local:qwen3-embedding-0.6b': 2, 'openai': 2, 'pending': 1}

        oa_before = len(openai_calls)
        filt_unindexed = lib.search('estuary', filters={'book': unindexed_id}, hybrid=False)
        assert len(openai_calls) == oa_before
        assert 'openai' not in filt_unindexed['coverage']['semantic']['engines_used']
        assert filt_unindexed['coverage']['semantic']['total_books'] == 1
        assert filt_unindexed['coverage']['semantic']['restricted_local']['local_only_books'] == 0

        # Flipping ALL OpenAI-indexed works (`alpha`, `beta`) to local_only -> direct sem.search makes ZERO OpenAI calls.
        ai_permissions.set_work_permission(lib, ids['alpha'], ai_permissions.LOCAL_ONLY, origin='user_choice', reason='Restricted')
        ai_permissions.set_work_permission(lib, ids['beta'], ai_permissions.LOCAL_ONLY, origin='user_choice', reason='Restricted')
        oa_before = len(openai_calls)
        assert sem.search(lib, 'completely restricted openai index query') == []
        assert len(openai_calls) == oa_before

    # Local primary engine with empty eligibility (`filters={'book': 'nonexistent'}`) -> ZERO local encoding & empty engines_used.
    lib_loc, _ = _build_mixed_four_book_library(tmp_path / 'd1_loc_empty')
    loc_enc = ConfigurableFakeLocalEncoder(le.get_candidate('qwen3-embedding-0.6b'))
    with le.use_local_encoder('qwen3-embedding-0.6b', loc_enc):
        sem.configure_engine(lib_loc, 'local:qwen3-embedding-0.6b', approval_evidence='Local default')
        sem.build_index(lib_loc)
        q_before = len(loc_enc.query_calls)
        empty_elig = lib_loc.search('harbor', filters={'book': 'nonexistent-book-xyz'}, hybrid=False)
        assert len(loc_enc.query_calls) == q_before
        assert empty_elig['coverage']['semantic']['engines_used'] == []
        assert empty_elig['coverage']['semantic']['total_books'] == 0

    # JSON null sentinel for semantic/metadata_review & invalid primary engine.
    lib_cfg, _ = _build_mixed_four_book_library(tmp_path / 'd2_cfg')
    cfg_path = lib_cfg.state / 'config.json'
    saved_cfg = cfg_path.read_text(encoding='utf-8')
    try:
        for bad_cfg in (
            json.dumps({'semantic': None}),
            json.dumps({'metadata_review': None}),
            json.dumps({'semantic': {'enabled': True, 'full_build_approved': True, 'engine': 'bogus'}}),
            '{"semantic": {"enabled": true, "bad": NaN}}',
            '{"restricted_local_semantic": {"enabled": false, "bad": Infinity}}',
        ):
            cfg_path.write_text(bad_cfg, encoding='utf-8')
            if 'metadata_review' in bad_cfg:
                with pytest.raises(ValueError, match='metadata_review'):
                    public_config.settings_status(lib_cfg)
            elif 'restricted_local_semantic' in bad_cfg:
                with pytest.raises(ValueError):
                    public_config.read_settings(lib_cfg.state)
                with pytest.raises(ValueError):
                    le.restricted_local_settings(lib_cfg.state)
            else:
                with pytest.raises(ValueError):
                    sem.status(lib_cfg)
                with pytest.raises(ValueError):
                    sem.source_coverage(lib_cfg)
                with pytest.raises(ValueError):
                    lib_cfg.search('harbor', hybrid=False)
    finally:
        cfg_path.write_text(saved_cfg, encoding='utf-8')

    # Corrupt ai-permissions origin/version/surrogate/NaN/invalid-UTF8 + symlinked readers.lock.
    perm_path = lib_cfg.state / 'ai-permissions.json'
    saved_perm = perm_path.read_text(encoding='utf-8')
    try:
        for bad_perm_payload in (
            json.dumps({'works': {'w1': {'permission': 'local_only', 'origin': ['bad']}}, 'acquisitions': {}}),
            json.dumps({'works': {'w1': {'permission': 'local_only', 'version': None}}, 'acquisitions': {}}),
            json.dumps({'works': {'w1': {'permission': 'local_only', 'version': True}}, 'acquisitions': {}}),
            json.dumps({'works': {'w1': {'permission': 'local_only', 'version': -1}}, 'acquisitions': {}}),
            json.dumps({'works': {'w1': {'permission': 'local_only', 'reason': 123}}, 'acquisitions': {}}),
            '{"works": {"w1": {"permission": "local_only", "extra": NaN}}, "acquisitions": {}}',
        ):
            perm_path.write_text(bad_perm_payload, encoding='utf-8')
            with pytest.raises(ValueError):
                ai_permissions.local_only_work_ids(lib_cfg)
        # Invalid UTF-8 bytes fail closed as ValueError (not UnicodeDecodeError).
        perm_path.write_bytes(b'\xff\xfeinvalid')
        with pytest.raises(ValueError):
            ai_permissions.local_only_work_ids(lib_cfg)
        # Lone UTF-16 surrogates rejected in normalize_reason & restricted_local_settings.updated_at.
        with pytest.raises(ValueError, match='Unicode'):
            ai_permissions.normalize_reason('bad\ud800surrogate')
    finally:
        perm_path.write_text(saved_perm, encoding='utf-8')

    cfg_path.write_text('{"restricted_local_semantic": {"enabled": false, "updated_at": "\\ud800"}}', encoding='utf-8')
    try:
        with pytest.raises(ValueError, match=r'Unicode|UTF-8|surrogate'):
            le.restricted_local_settings(lib_cfg.state)
        with pytest.raises(ValueError, match=r'Unicode|UTF-8|surrogate'):
            public_config.read_settings(lib_cfg.state)
    finally:
        cfg_path.write_text(saved_cfg, encoding='utf-8')

    # Symlinked readers.lock rejected via O_NOFOLLOW.
    cand_dir = lib_cfg.state / 'semantic' / 'local-candidates' / 'qwen3-embedding-0.6b'
    cand_dir.mkdir(parents=True, exist_ok=True)
    decoy_lock = tmp_path / 'decoy-readers.lock'
    decoy_lock.write_text('', encoding='utf-8')
    (cand_dir / 'readers.lock').symlink_to(decoy_lock)
    with pytest.raises(ValueError, match=r'ordinary (?:regular )?file'):
        with le._candidate_reader(cand_dir, create=False):
            pass

    # Ancestor symlink check on restricted_local_status(..., cache_dir=...) fails closed even when disabled.
    outside_cache = tmp_path / 'outside_cache_target'
    outside_cache.mkdir()
    sym_parent = tmp_path / 'sym_cache_parent'
    sym_parent.symlink_to(outside_cache)
    with pytest.raises(ValueError, match='symbolic link'):
        le.restricted_local_status(lib_cfg, cache_dir=sym_parent / 'nested' / 'hf')

    # Empty allowed_file_ids never writes ready semantic.json, corrupt local manifest fails closed, pause raises SemanticPaused.
    lib_d5, _ = _build_mixed_four_book_library(tmp_path / 'd5_pause')
    enc_d5 = ConfigurableFakeLocalEncoder(le.get_candidate('qwen3-embedding-0.6b'))
    with le.use_local_encoder('qwen3-embedding-0.6b', enc_d5):
        sem.configure_engine(lib_d5, 'local:qwen3-embedding-0.6b', approval_evidence='Local default')
        sem_json_path = lib_d5.state / 'semantic.json'
        if sem_json_path.exists():
            sem_json_path.unlink()
        empty_b = sem.build_index(lib_d5, allowed_file_ids=[], source_bindings={})
        assert empty_b['generation'] is None
        assert not sem_json_path.exists()

        # Pause raises SemanticPaused (NOT plain RuntimeError).
        with pytest.raises(sem.SemanticPaused):
            sem.build_index(lib_d5, should_continue=lambda: False)

        # Corrupt local candidate manifest fails closed during intake-scoped build_index instead of swallowing.
        d5_cand_dir = lib_d5.state / 'semantic' / 'local-candidates' / 'qwen3-embedding-0.6b'
        d5_cand_dir.mkdir(parents=True, exist_ok=True)
        (d5_cand_dir / 'current.json').write_text('null', encoding='utf-8')
        with pytest.raises(ValueError):
            sem.build_index(lib_d5, allowed_file_ids=[], source_bindings={})

    # Concurrent primary promotion to local default during local_only build fails closed under writer lock.
    lib_d6, _ = _build_mixed_four_book_library(tmp_path / 'd6_toctou')
    _accept_budget(lib_d6)
    sem.configure_engine(lib_d6, 'openai', approval_evidence='Initial OpenAI')

    class PromotingEncoder(ConfigurableFakeLocalEncoder):
        def encode_passages(self, texts, *, batch_size: int = 32):
            # Simulate concurrent promotion of local:<cand> to primary default mid-build.
            sem.configure_engine(lib_d6, 'local:qwen3-embedding-0.6b', approval_evidence='Concurrent promotion')
            return super().encode_passages(texts, batch_size=batch_size)

    promo_enc = PromotingEncoder(le.get_candidate('qwen3-embedding-0.6b'))
    with le.use_local_encoder('qwen3-embedding-0.6b', promo_enc):
        with pytest.raises(ValueError, match='Primary semantic engine changed'):
            le.build_local_only_index(lib_d6, 'qwen3-embedding-0.6b', activate=False)

    # Symlinked primary local candidate degrades to exact search + no spurious pending warning + FIFO O_NONBLOCK.
    lib_r2, _ = _build_mixed_four_book_library(tmp_path / 'r2_symlink')
    # Unbuilt local_candidate search must NOT emit a spurious "has pending changes" warning.
    unbuilt_cand_res = lib_r2.search('estuaries', local_candidate='qwen3-embedding-0.6b', hybrid=False)
    assert len(unbuilt_cand_res['direct']) == 1
    assert not any('has pending changes' in w for w in unbuilt_cand_res['warnings'])
    assert any('Semantic search unavailable' in w for w in unbuilt_cand_res['warnings'])

    # Symlinked primary local:<cand> directory -> status='error' AND search degrades cleanly to exact search.
    sem.configure_engine(lib_r2, 'local:qwen3-embedding-0.6b', approval_evidence='Local primary test')
    lc_base = lib_r2.state / 'semantic' / 'local-candidates'
    lc_base.mkdir(parents=True, exist_ok=True)
    decoy_dir = tmp_path / 'decoy-cand-dir'
    decoy_dir.mkdir()
    (lc_base / 'qwen3-embedding-0.6b').symlink_to(decoy_dir)
    assert sem.status(lib_r2)['state'] == 'error'
    fallback_res = lib_r2.search('estuaries', hybrid=False)
    assert len(fallback_res['direct']) == 1
    assert any('Semantic search unavailable; exact search remains active' in w for w in fallback_res['warnings'])

    # Named FIFOs on permission/config/manifest/lock files fail closed immediately (O_NONBLOCK, no hang).
    fifo_dir = tmp_path / 'fifo_state'
    fifo_dir.mkdir()
    os.mkfifo(fifo_dir / 'ai-permissions.json')
    os.mkfifo(fifo_dir / 'config.json')
    os.mkfifo(fifo_dir / 'current.json')
    os.mkfifo(fifo_dir / 'readers.lock')
    with pytest.raises(ValueError, match=r'(?:ordinary|regular) (?:regular )?file'):
        ai_permissions._read_store(fifo_dir)
    with pytest.raises(ValueError, match=r'ordinary (?:regular )?file'):
        public_config.read_settings(fifo_dir)
    with pytest.raises(ValueError, match=r'ordinary (?:regular )?file'):
        le._read_json_strict_dict(fifo_dir / 'current.json')
    with pytest.raises(ValueError, match=r'ordinary (?:regular )?file'):
        with le._candidate_reader(fifo_dir, create=False):
            pass

    # _fsync_dir ignores unsupported-fsync errnos (including macOS ENOTSUP) and propagates real I/O errors.
    real_fsync = os.fsync
    for ignored_code in (errno.EINVAL, errno.EOPNOTSUPP, errno.ENOTSUP):
        monkeypatch.setattr(os, 'fsync', lambda _fd, c=ignored_code: (_ for _ in ()).throw(OSError(c, 'unsupported')))
        ai_permissions._fsync_dir(fifo_dir)
        le._fsync_dir(fifo_dir)
    for fatal_code in (errno.EIO, errno.ENOSPC):
        monkeypatch.setattr(os, 'fsync', lambda _fd, c=fatal_code: (_ for _ in ()).throw(OSError(c, 'io error')))
        with pytest.raises(OSError) as exc_info:
            ai_permissions._fsync_dir(fifo_dir)
        assert exc_info.value.errno == fatal_code
        with pytest.raises(OSError) as le_exc_info:
            le._fsync_dir(fifo_dir)
        assert le_exc_info.value.errno == fatal_code
    monkeypatch.setattr(os, 'fsync', real_fsync)


def test_hybrid_fusion_truthfulness_across_mixed_local_primary_fallback_and_punctuation(
    tmp_path, monkeypatch
):
    """hybrid.hybrid_fusion is True only when at least one semantic engine actually ran."""
    lib, ids = _build_mixed_four_book_library(tmp_path / 'hybrid_truth')
    _accept_budget(lib)

    # 1. Unconfigured semantic + hybrid=True -> hybrid_fusion is False.
    unconf = lib.search('estuaries', hybrid=True)
    assert unconf['hybrid']['enabled'] is True
    assert unconf['hybrid']['hybrid_fusion'] is False
    assert unconf['hybrid']['fusion']['semantic_engines'] == []

    # 2. Restricted-local enabled before building -> hybrid_fusion is False.
    le.configure_restricted_local(lib, 'qwen3-embedding-0.6b', enabled=True)
    unbuilt_rl = lib.search('watchtowers', hybrid=True)
    assert unbuilt_rl['hybrid']['hybrid_fusion'] is False
    assert unbuilt_rl['hybrid']['fusion']['semantic_engines'] == []

    # 3. Build restricted-local (primary still off): True when restricted work in scope, False when filtered to external-only.
    qwen_enc = ConfigurableFakeLocalEncoder(le.get_candidate('qwen3-embedding-0.6b'))
    with le.use_local_encoder('qwen3-embedding-0.6b', qwen_enc):
        le.build_local_only_index(lib, 'qwen3-embedding-0.6b', activate=True)
        rl_only = lib.search('watchtowers', hybrid=True)
        assert rl_only['hybrid']['hybrid_fusion'] is True
        assert rl_only['hybrid']['fusion']['semantic_engines'] == ['local:qwen3-embedding-0.6b']

        ext_filtered = lib.search('estuaries', filters={'book': ids['alpha']}, hybrid=True)
        assert ext_filtered['hybrid']['hybrid_fusion'] is False
        assert ext_filtered['hybrid']['fusion']['semantic_engines'] == []

    # 4. Mixed OpenAI + local-for-restricted:
    sem.configure_engine(lib, 'openai', approval_evidence='Synthetic OpenAI approval')
    _install_fake_openai(monkeypatch)
    sem.build_index(lib)
    with le.use_local_encoder('qwen3-embedding-0.6b', qwen_enc):
        mixed_ok = lib.search('harbor', hybrid=True)
        assert mixed_ok['hybrid']['hybrid_fusion'] is True
        assert mixed_ok['hybrid']['fusion']['semantic_engines'] == ['openai', 'local:qwen3-embedding-0.6b']

        # Punctuation-only query -> hybrid_fusion is False with complete fusion shape.
        punct = lib.search('???!!!', hybrid=True)
        assert punct['hybrid']['hybrid_fusion'] is False
        assert punct['hybrid']['fusion']['semantic_engines'] == []
        assert punct['hybrid']['fusion']['semantic_candidates_by_engine'] == {}

        # Primary OpenAI raises, restricted-local still succeeds -> hybrid_fusion stays True (local ran).
        with monkeypatch.context() as mp:
            mp.setattr(sem, 'search', lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError('openai down')))
            partial_fail = lib.search('watchtowers', hybrid=True)
            assert partial_fail['hybrid']['hybrid_fusion'] is True
            assert partial_fail['hybrid']['fusion']['semantic_engines'] == ['local:qwen3-embedding-0.6b']

            # Both OpenAI AND restricted-local raise -> hybrid_fusion is False.
            mp.setattr(le, 'search_local_candidate', lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError('local down')))
            both_fail = lib.search('watchtowers', hybrid=True)
            assert both_fail['hybrid']['hybrid_fusion'] is False
            assert both_fail['hybrid']['fusion']['semantic_engines'] == []

    # 5. Primary local:<candidate_id>: True when built & in scope; False on symlink error fallback & punctuation-only.
    lib_p, _ = _build_mixed_four_book_library(tmp_path / 'hybrid_local_primary')
    enc_p = ConfigurableFakeLocalEncoder(le.get_candidate('qwen3-embedding-0.6b'))
    with le.use_local_encoder('qwen3-embedding-0.6b', enc_p):
        sem.configure_engine(lib_p, 'local:qwen3-embedding-0.6b', approval_evidence='Local default')
        sem.build_index(lib_p)
        ok_primary = lib_p.search('estuaries', hybrid=True)
        assert ok_primary['hybrid']['hybrid_fusion'] is True
        assert ok_primary['hybrid']['fusion']['semantic_engines'] == ['local:qwen3-embedding-0.6b']

        punct_primary = lib_p.search('...', hybrid=True)
        assert punct_primary['hybrid']['hybrid_fusion'] is False
        assert punct_primary['hybrid']['fusion']['semantic_engines'] == []

        # Replace candidate directory with symlink -> exception fallback to exact-only sets hybrid_fusion=False.
        cand_path = lib_p.state / 'semantic' / 'local-candidates' / 'qwen3-embedding-0.6b'
        backup_path = tmp_path / 'backup_cand_dir'
        cand_path.rename(backup_path)
        cand_path.symlink_to(backup_path)
        fallback_primary = lib_p.search('estuaries', hybrid=True)
        assert fallback_primary['hybrid']['hybrid_fusion'] is False
        assert fallback_primary['hybrid']['fusion']['semantic_engines'] == []
        assert any('Semantic search unavailable' in w for w in fallback_primary['warnings'])


def test_config_mutation_atomic_preguard_leaves_config_unchanged_on_corrupt_prerequisites(tmp_path):
    """Failed configure_restricted_local / configure_engine / disable_engine never mutates config.json."""
    lib, _ = _build_mixed_four_book_library(tmp_path / 'preguard')
    cfg_path = lib.state / 'config.json'
    perm_path = lib.state / 'ai-permissions.json'
    saved_perm = perm_path.read_bytes()

    # 1. Corrupt ai-permissions.json -> configure_restricted_local leaves config.json byte-unchanged.
    cfg_before = cfg_path.read_bytes()
    perm_path.write_text('{"works": null}', encoding='utf-8')
    try:
        with pytest.raises(ValueError):
            le.configure_restricted_local(lib, 'qwen3-embedding-0.6b', enabled=True)
        assert cfg_path.read_bytes() == cfg_before

        # 2. Corrupt ai-permissions.json -> sem.configure_engine leaves config.json byte-unchanged.
        with pytest.raises(ValueError):
            sem.configure_engine(lib, 'local:qwen3-embedding-0.6b', approval_evidence='Synthetic approval')
        assert cfg_path.read_bytes() == cfg_before

        # 3. Corrupt ai-permissions.json -> sem.disable_engine leaves config.json byte-unchanged.
        with pytest.raises(ValueError):
            sem.disable_engine(lib)
        assert cfg_path.read_bytes() == cfg_before
    finally:
        perm_path.write_bytes(saved_perm)

    # 4. config.json with `"semantic": null` -> configure_restricted_local leaves config.json byte-unchanged.
    saved_cfg = cfg_path.read_bytes()
    cfg_path.write_text('{"semantic": null}\n', encoding='utf-8')
    bad_cfg_bytes = cfg_path.read_bytes()
    try:
        with pytest.raises(ValueError, match='semantic'):
            le.configure_restricted_local(lib, 'qwen3-embedding-0.6b', enabled=True)
        assert cfg_path.read_bytes() == bad_cfg_bytes
    finally:
        cfg_path.write_bytes(saved_cfg)


def test_symlinked_catalog_and_semantic_json_fail_closed_and_no_ready_on_none_generation(
    tmp_path, monkeypatch
):
    """Symlinked catalog.json and semantic.json fail closed without modifying link targets."""
    lib, _ = _build_mixed_four_book_library(tmp_path / 'sym_state_files')
    cat_path = lib.state / 'catalog.json'
    outside_cat = tmp_path / 'outside-catalog.json'
    outside_cat.write_bytes(cat_path.read_bytes())
    saved_cat_bytes = outside_cat.read_bytes()
    cat_path.unlink()
    cat_path.symlink_to(outside_cat)

    cfg_path = lib.state / 'config.json'
    cfg_before = cfg_path.read_bytes()
    qwen_enc = ConfigurableFakeLocalEncoder(le.get_candidate('qwen3-embedding-0.6b'))
    try:
        with pytest.raises(ValueError, match='symbolic link'):
            le.configure_restricted_local(lib, 'qwen3-embedding-0.6b', enabled=True)
        assert cfg_path.read_bytes() == cfg_before
        assert cat_path.is_symlink()
        assert outside_cat.read_bytes() == saved_cat_bytes

        with pytest.raises(ValueError, match='symbolic link'):
            sem.configure_engine(lib, 'local:qwen3-embedding-0.6b', approval_evidence='Local default')
        assert cfg_path.read_bytes() == cfg_before

        with le.use_local_encoder('qwen3-embedding-0.6b', qwen_enc):
            with pytest.raises(ValueError, match='symbolic link'):
                le.build_local_only_index(lib, 'qwen3-embedding-0.6b', activate=False)
        assert cat_path.is_symlink()
        assert outside_cat.read_bytes() == saved_cat_bytes
    finally:
        cat_path.unlink()
        cat_path.write_bytes(saved_cat_bytes)

    # Symlinked semantic.json fails closed in both sem.build_index(local:<cand>) and build_local_only_index(primary=local:<same>).
    sem.configure_engine(lib, 'local:qwen3-embedding-0.6b', approval_evidence='Local default')
    sem_json_path = lib.state / 'semantic.json'
    outside_sem = tmp_path / 'outside-semantic.json'
    outside_sem.write_text('{"sentinel": true}\n', encoding='utf-8')
    if sem_json_path.exists() or sem_json_path.is_symlink():
        sem_json_path.unlink()
    sem_json_path.symlink_to(outside_sem)
    try:
        with le.use_local_encoder('qwen3-embedding-0.6b', qwen_enc):
            with pytest.raises(ValueError, match='symbolic link'):
                sem.build_index(lib)
            assert sem_json_path.is_symlink()
            assert outside_sem.read_text(encoding='utf-8') == '{"sentinel": true}\n'

            with pytest.raises(ValueError, match='symbolic link'):
                le.build_local_only_index(lib, 'qwen3-embedding-0.6b', activate=False)
            assert sem_json_path.is_symlink()
            assert outside_sem.read_text(encoding='utf-8') == '{"sentinel": true}\n'
    finally:
        sem_json_path.unlink()

    # build_local_only_index on primary local:<same> never writes state='ready' when generation is None.
    assert not sem_json_path.exists()
    with monkeypatch.context() as mp:
        mp.setattr(
            le,
            'build_local_candidate_index',
            lambda *_a, **_kw: {
                'generation': None,
                'coverage_books': 0,
                'windows': 0,
                'scope': 'whole library',
                'changed': True,
            },
        )
        res = le.build_local_only_index(lib, 'qwen3-embedding-0.6b', activate=False)
        assert res['generation'] is None
        assert not sem_json_path.exists()


def test_require_semantic_raises_when_active_scope_has_no_semantic_coverage(tmp_path, monkeypatch):
    """_require_semantic=True raises instead of silently returning exact-only hybrid_fusion=False."""
    lib, ids = _build_mixed_four_book_library(tmp_path / 'req_sem')
    _accept_budget(lib)
    sem.configure_engine(lib, 'openai', approval_evidence='Synthetic OpenAI approval')
    _install_fake_openai(monkeypatch)
    sem.build_index(lib)

    # 1. OpenAI primary, restricted_local disabled, scoped strictly to local_only work -> must raise.
    with pytest.raises(ValueError):
        lib.search('watchtowers', filters={'book': ids['gamma']}, hybrid=True, _require_semantic=True)

    # 2a. OpenAI primary, restricted_local enabled but NOT built, scoped to local_only work -> must raise.
    le.configure_restricted_local(lib, 'qwen3-embedding-0.6b', enabled=True)
    with pytest.raises(ValueError):
        lib.search('watchtowers', filters={'book': ids['gamma']}, hybrid=True, _require_semantic=True)

    # 2b. OpenAI primary, restricted_local in error state (corrupt manifest), scoped to local_only work -> must raise.
    qwen_enc = ConfigurableFakeLocalEncoder(le.get_candidate('qwen3-embedding-0.6b'))
    with le.use_local_encoder('qwen3-embedding-0.6b', qwen_enc):
        le.build_local_only_index(lib, 'qwen3-embedding-0.6b', activate=True)
        # Positive control: covered local_only work succeeds with _require_semantic=True!
        ok_res = lib.search('watchtowers', filters={'book': ids['gamma']}, hybrid=True, _require_semantic=True)
        assert ok_res['hybrid']['hybrid_fusion'] is True

        # Explicit local_candidate ready ONLY on restricted works, filtered to unindexed open work -> must raise.
        with pytest.raises(ValueError):
            lib.search(
                'estuaries',
                filters={'book': ids['alpha']},
                local_candidate='qwen3-embedding-0.6b',
                hybrid=True,
                _require_semantic=True,
            )

        # Corrupt restricted candidate manifest -> scoped to local_only work must raise.
        cur_path = lib.state / 'semantic' / 'local-candidates' / 'qwen3-embedding-0.6b' / 'current.json'
        saved_cur = cur_path.read_bytes()
        try:
            cur_path.write_text('null', encoding='utf-8')
            with pytest.raises(ValueError):
                lib.search('watchtowers', filters={'book': ids['gamma']}, hybrid=True, _require_semantic=True)
        finally:
            cur_path.write_bytes(saved_cur)

    # 3. Primary local:<cand> with partial work coverage, filtered to an unindexed work -> must raise.
    lib_p, ids_p = _build_mixed_four_book_library(tmp_path / 'req_sem_partial')
    enc_p = ConfigurableFakeLocalEncoder(le.get_candidate('qwen3-embedding-0.6b'))
    with le.use_local_encoder('qwen3-embedding-0.6b', enc_p):
        sem.configure_engine(lib_p, 'local:qwen3-embedding-0.6b', approval_evidence='Local default')
        le.build_local_candidate_index(lib_p, 'qwen3-embedding-0.6b', work_ids=[ids_p['alpha']])
        # Positive control on indexed work:
        ok_p = lib_p.search('estuaries', filters={'book': ids_p['alpha']}, hybrid=True, _require_semantic=True)
        assert ok_p['hybrid']['hybrid_fusion'] is True
        # Filtered to unindexed work `beta` -> must raise!
        with pytest.raises(ValueError):
            lib_p.search('lighthouse', filters={'book': ids_p['beta']}, hybrid=True, _require_semantic=True)


def test_agent_cli_policy_governance_and_local_only_bounds_with_local_semantic(
    tmp_path, monkeypatch, capsys
):
    """Agent CLI keeps exact-by-default, enforces Project AI policy, guards mutations, and bounds local-only hits."""
    import sys
    from book_library import cli

    def _run_cli(root: Path, argv: list[str], *, env: dict[str, str] | None = None, expect_code: int = 0):
        for key in ('LIBRARY_AGENT_NAME', 'LIBRARY_PROJECT'):
            monkeypatch.delenv(key, raising=False)
        for key, value in (env or {}).items():
            monkeypatch.setenv(key, value)
        monkeypatch.setattr(sys, 'argv', ['library', '--root', str(root), *argv, '--json'])
        capsys.readouterr()
        rc = cli.main()
        assert (rc or 0) == expect_code
        captured = capsys.readouterr()
        if expect_code == 0:
            return json.loads(captured.out)
        return json.loads(captured.err or captured.out)

    # Create a mixed library with long local-only prose to verify excerpt bounding.
    root = tmp_path / 'agent_books'
    docx(
        root / 'OpenShore' / 'OpenShore.docx',
        [
            ('Heading1', 'Open Chapter'),
            'Open coastal navigation log mentioning lighthouse anchorage and tidal currents.',
        ],
    )
    long_restricted = ' '.join(
        f'Licensed sanctuary watchtower paragraph sentence {i} secret_agent_local_canary.'
        for i in range(40)
    )
    docx(
        root / 'LicensedKeep' / 'LicensedKeep.docx',
        [
            ('Heading1', 'Licensed Chapter'),
            long_restricted,
        ],
    )
    lib = Library(root)
    lib.sync(semantic=False)
    by_title = {b['title']: b['id'] for b in lib.books()}
    open_id = by_title['OpenShore']
    restricted_id = by_title['LicensedKeep']
    ai_permissions.set_work_permission(
        lib,
        restricted_id,
        ai_permissions.LOCAL_ONLY,
        origin='institutional_license',
        reason='Licensed e-resource restricted to local processing.',
    )

    _accept_budget(lib)
    sem.configure_engine(lib, 'openai', approval_evidence='Synthetic OpenAI approval')
    openai_calls = _install_fake_openai(monkeypatch)
    sem.build_index(lib)

    qwen_enc = ConfigurableFakeLocalEncoder(le.get_candidate('qwen3-embedding-0.6b'))
    with le.use_local_encoder('qwen3-embedding-0.6b', qwen_enc):
        le.build_local_only_index(lib, 'qwen3-embedding-0.6b', activate=True)

        # 1. Agent-mode author-only governance guards refuse mutating `local-embed restricted` and `semantic enable --engine local:...`
        refused_cfg = _run_cli(
            root,
            ['local-embed', 'restricted', 'qwen3-embedding-0.6b'],
            env={'LIBRARY_AGENT_NAME': 'codex'},
            expect_code=1,
        )
        assert refused_cfg['code'] == 'policy_refused'
        assert refused_cfg['policy_refusal']['rule'] == 'author_only_governance'

        refused_dis = _run_cli(
            root,
            ['local-embed', 'restricted', '--disable'],
            env={'LIBRARY_AGENT_NAME': 'codex'},
            expect_code=1,
        )
        assert refused_dis['code'] == 'policy_refused'
        assert refused_dis['policy_refusal']['rule'] == 'author_only_governance'

        refused_sem = _run_cli(
            root,
            ['semantic', 'enable', '--engine', 'local:qwen3-embedding-0.6b'],
            env={'LIBRARY_AGENT_NAME': 'codex'},
            expect_code=1,
        )
        assert refused_sem['code'] == 'policy_refused'
        assert refused_sem['policy_refusal']['rule'] == 'author_only_governance'

        # Read-only `local-embed restricted` succeeds in agent mode when policy allows it.
        ro_status = _run_cli(
            root,
            ['local-embed', 'restricted'],
            env={'LIBRARY_AGENT_NAME': 'codex'},
        )
        assert ro_status['enabled'] is True
        assert ro_status['candidate_id'] == 'qwen3-embedding-0.6b'

        # 2. Agent CLI search defaults to wholly local --exact (ZERO OpenAI calls AND ZERO local semantic calls).
        oa_before = len(openai_calls)
        loc_before = len(qwen_enc.query_calls)
        exact_res = _run_cli(
            root,
            ['search', 'watchtower'],
            env={'LIBRARY_AGENT_NAME': 'codex'},
        )
        assert len(openai_calls) == oa_before
        assert len(qwen_enc.query_calls) == loc_before
        assert exact_res['coverage']['semantic']['engines_used'] == []
        assert exact_res['bounded'] is True

        # 3. Project AI policy (`forbid_semantic_search`, `require_local_only`, `forbid_all_ai`) refuses `--semantic` BEFORE any call.
        for rule_name in ('forbid_semantic_search', 'require_local_only', 'forbid_all_ai'):
            course = lib.create_course(
                term='Spring 2027',
                title=f'Course {rule_name}',
                ai_policy_restrictions={rule_name: True},
            )
            proj = lib.create_project(title=f'Project {rule_name}', course_id=course['id'])
            oa_before = len(openai_calls)
            loc_before = len(qwen_enc.query_calls)
            denied = _run_cli(
                root,
                ['search', 'watchtower', '--semantic', '--project', proj['id']],
                env={'LIBRARY_AGENT_NAME': 'codex'},
                expect_code=1,
            )
            assert denied['code'] == 'policy_refused'
            assert denied['policy_refusal']['rule'] == rule_name
            assert len(openai_calls) == oa_before
            assert len(qwen_enc.query_calls) == loc_before

        # 4. Permitted project + explicit `--semantic` runs BOTH OpenAI (open) and local (local_only) AND bounds local_only excerpts!
        open_proj = lib.create_project(title='Permitted Mixed Research')
        oa_before = len(openai_calls)
        loc_before = len(qwen_enc.query_calls)
        mixed_agent = _run_cli(
            root,
            ['search', 'sanctuary beacon', '--semantic', '--project', open_proj['id']],
            env={'LIBRARY_AGENT_NAME': 'codex'},
        )
        assert len(openai_calls) > oa_before
        assert len(qwen_enc.query_calls) > loc_before
        assert all('secret_agent_local_canary' not in txt for batch in openai_calls for txt in batch)
        assert set(mixed_agent['coverage']['semantic']['engines_used']) == {
            'openai',
            'local:qwen3-embedding-0.6b',
        }
        assert mixed_agent['bounded'] is True
        all_hits = [*mixed_agent['direct'], *mixed_agent['connections']]
        local_hits = [h for h in all_hits if h['work_id'] == restricted_id]
        assert local_hits
        assert all(h['semantic_engine'] == 'local:qwen3-embedding-0.6b' for h in local_hits)
        assert all(len(h['text']) <= 620 for h in local_hits)
        assert all(h.get('work_id') != open_id or h.get('semantic_engine') in (None, 'openai') for h in all_hits)

        # 5. Primary engine `local:<candidate_id>` also works with `--semantic` in Agent CLI, makes ZERO OpenAI calls, and bounds local_only hits!
        sem.configure_engine(lib, 'local:qwen3-embedding-0.6b', approval_evidence='Primary local test')
        sem.build_index(lib)
        oa_before = len(openai_calls)
        loc_before = len(qwen_enc.query_calls)
        primary_local_agent = _run_cli(
            root,
            ['search', 'primary local agent query', '--semantic', '--project', open_proj['id']],
            env={'LIBRARY_AGENT_NAME': 'codex'},
        )
        assert len(openai_calls) == oa_before
        assert len(qwen_enc.query_calls) > loc_before
        assert primary_local_agent['coverage']['semantic']['engines_used'] == ['local:qwen3-embedding-0.6b']
        assert primary_local_agent['bounded'] is True
        all_primary_hits = [*primary_local_agent['direct'], *primary_local_agent['connections']]
        local_primary_hits = [h for h in all_primary_hits if h['work_id'] == restricted_id]
        assert local_primary_hits
        assert all(len(h['text']) <= 620 for h in local_primary_hits)


def _invoke_cli(
    monkeypatch,
    capsys,
    root: Path,
    argv: list[str],
    *,
    env: dict[str, str] | None = None,
    expect_code: int = 0,
):
    import sys
    from book_library import cli

    for key in ('LIBRARY_AGENT_NAME', 'LIBRARY_PROJECT'):
        monkeypatch.delenv(key, raising=False)
    for key, value in (env or {}).items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(sys, 'argv', ['library', '--root', str(root), *argv, '--json'])
    capsys.readouterr()
    rc = cli.main()
    assert (rc or 0) == expect_code
    captured = capsys.readouterr()
    if expect_code == 0:
        return json.loads(captured.out)
    return json.loads(captured.err or captured.out)


def test_malformed_semantic_approval_flags_fail_closed(tmp_path, monkeypatch, capsys):
    """Non-boolean semantic approval flags fail closed everywhere without invoking paid providers."""
    from book_library import disk_guard, public_config
    from book_library.agent_checkpoint import Actor, AgentCheckpoint, PolicyStateError

    lib, _ids = _build_mixed_four_book_library(tmp_path / 'malformed_flags')
    le.configure_restricted_local(lib, 'qwen3-embedding-0.6b', enabled=True)
    cfg_path = lib.state / 'config.json'
    cfg = json.loads(cfg_path.read_text(encoding='utf-8'))
    cfg['semantic'] = {
        'enabled': 'false',
        'full_build_approved': 'false',
        'engine': 'openai',
    }
    cfg_path.write_text(json.dumps(cfg, indent=2) + '\n', encoding='utf-8')

    def _forbid_openai(*_args, **_kwargs):
        raise AssertionError('Paid OpenAI embedding request must never run on malformed approval flags!')

    monkeypatch.setattr(provider, 'embed_openai', _forbid_openai)

    cp = AgentCheckpoint(lib, actor=Actor(kind='agent', id='codex', name='codex'))
    with pytest.raises(PolicyStateError, match='true or false'):
        cp.resolve_search_engine(exact_flag=False, semantic_flag=True, engine_arg=None)

    denied = _invoke_cli(
        monkeypatch,
        capsys,
        lib.root,
        ['search', 'watchtowers', '--semantic'],
        env={'LIBRARY_AGENT_NAME': 'codex'},
        expect_code=1,
    )
    assert denied['code'] == 'policy_state_error'

    for fn in (
        lambda: public_config.settings_status(lib),
        lambda: sem.status(lib),
        lambda: sem._approved(lib),
        lambda: lib.search('watchtowers'),
        lambda: le.configure_restricted_local(lib, 'qwen3-embedding-0.6b', enabled=True),
        lambda: le.build_local_only_index(lib, 'qwen3-embedding-0.6b', activate=False),
    ):
        with pytest.raises(ValueError, match='true or false'):
            fn()

    assert disk_guard.disk_space_report(lib)['estimates']['semantic_enabled'] is False


def test_local_primary_intake_respects_file_scope_and_hash_bindings(tmp_path):
    """Scoped intake on a primary local candidate filters passages by file and drops changed prior works."""
    from test_service import seed

    root = tmp_path / 'intake_local_primary'
    a1 = docx(
        root / 'SplitAlpha' / '01.docx',
        [('Heading1', 'Part One'), 'alpha_authorized_token sanctuary beacon lantern.'],
    )
    a2 = docx(
        root / 'SplitAlpha' / '02.docx',
        [('Heading1', 'Part Two'), 'alpha_unauthorized_sibling_token secret vault.'],
    )
    b_path = docx(
        root / 'BetaBook' / 'BetaBook.docx',
        [('Heading1', 'Chapter 1'), 'beta_original_token harbor voyage.'],
    )
    c_path = docx(
        root / 'GammaBook' / 'GammaBook.docx',
        [('Heading1', 'Chapter 1'), 'gamma_stable_token cedar orchard.'],
    )
    lib = seed(
        root,
        [
            {'title': 'SplitAlpha', 'paths': [a1, a2]},
            {'title': 'BetaBook', 'paths': [b_path]},
            {'title': 'GammaBook', 'paths': [c_path]},
        ],
    )
    cat = lib._catalog()
    files_by_path = {Path(rec['path']).resolve(): fid for fid, rec in cat['files'].items()}
    f_a1 = files_by_path[a1.resolve()]
    f_a2 = files_by_path[a2.resolve()]
    f_b = files_by_path[b_path.resolve()]
    f_c = files_by_path[c_path.resolve()]
    w_a = cat['files'][f_a1]['work_id']
    w_b = cat['files'][f_b]['work_id']
    w_c = cat['files'][f_c]['work_id']
    assert w_a == cat['files'][f_a2]['work_id']

    enc = ConfigurableFakeLocalEncoder(le.get_candidate('qwen3-embedding-0.6b'))
    with le.use_local_encoder('qwen3-embedding-0.6b', enc):
        sem.configure_engine(lib, 'local:qwen3-embedding-0.6b', approval_evidence='Primary local intake test')
        first_bindings = {
            f_b: {'sha256': cat['files'][f_b]['sha256']},
            f_c: {'sha256': cat['files'][f_c]['sha256']},
        }
        first = sem.build_index(lib, allowed_file_ids=[f_b, f_c], source_bindings=first_bindings)
        assert set(first['work_ids']) == {w_b, w_c}

        # Modify BetaBook on disk and exact-sync so its hash no longer matches prior authorization.
        docx(
            b_path,
            [('Heading1', 'Chapter 1'), 'beta_modified_unauthorized_token rewritten text.'],
        )
        lib.sync(semantic=False)
        cat_after = lib._catalog()
        assert cat_after['files'][f_b]['sha256'] != first_bindings[f_b]['sha256']

        enc.passage_calls.clear()
        second = sem.build_index(
            lib,
            allowed_file_ids=[f_a1],
            source_bindings={f_a1: {'sha256': cat_after['files'][f_a1]['sha256']}},
        )
        assert second['reused_works'] == 1
        assert second['rebuilt_works'] == 1
        assert second['removed_works'] == 1
        assert set(second['work_ids']) == {w_a, w_c}
        assert w_b not in second['work_ids']

        encoded_blob = '\n'.join(txt for batch in enc.passage_calls for txt in batch)
        assert 'alpha_authorized_token' in encoded_blob
        assert 'alpha_unauthorized_sibling_token' not in encoded_blob
        assert 'beta_modified_unauthorized_token' not in encoded_blob

        # Authorized file of SplitAlpha is searchable; unauthorized sibling is absent.
        hits = sem.search(lib, 'alpha_authorized_token', limit=10)
        assert any(h['work_id'] == w_a for h in hits)
        for h in hits:
            if h['work_id'] == w_a:
                passage = lib.read(h['passage_id'], context=0)['passage']
                assert 'alpha_unauthorized_sibling_token' not in passage['text']

        st = sem.status(lib)
        assert st['source_scope'] == 'intake'
        assert st['excluded_source_files'] == 2
        assert st['state'] == 'pending_update'
        by_id = {item['work_id']: item for item in st['sources']}
        assert by_id[w_c]['covered'] is True
        assert by_id[w_c]['state'] == 'ready'
        assert by_id[w_a]['covered'] is False
        assert by_id[w_a]['state'] == 'pending'
        assert by_id[w_b]['covered'] is False
        assert by_id[w_b]['state'] == 'pending'


def test_evaluation_primary_openai_arms_exclude_restricted_local_hits(tmp_path, monkeypatch):
    """OpenAI evaluation arms score primary OpenAI retrieval only without mixing restricted-local hits."""
    from book_library import evaluation as ev
    from book_library.public_config import accept_budget

    lib, ids = _build_mixed_four_book_library(tmp_path / 'eval_openai_isolation')
    _install_fake_openai(
        monkeypatch,
        keyword_distances={'open_canary_alpha': (0, 1, 0.1), 'open_canary_beta': (0, 2, 0.2)},
        query_axes={'sanctuary': 0},
    )
    accept_budget(lib, approval_evidence='Test OpenAI budget')
    sem.configure_engine(lib, 'openai', approval_evidence='Primary OpenAI')
    sem.build_index(lib)

    qwen_enc = ConfigurableFakeLocalEncoder(
        le.get_candidate('qwen3-embedding-0.6b'),
        keyword_distances={'secret_local_canary_gamma': (0, 1, 0.05), 'secret_local_canary_delta': (0, 2, 0.15)},
        query_axes={'sanctuary': 0},
    )
    with le.use_local_encoder('qwen3-embedding-0.6b', qwen_enc):
        le.build_local_only_index(lib, 'qwen3-embedding-0.6b', activate=True)

        # Normal mixed Library.search retains both OpenAI and restricted local retrieval.
        with sem.paid_queries_allowed(True):
            normal = lib.search('sanctuary beacon', hybrid=True, rerank=False)
        assert set(normal['coverage']['semantic']['engines_used']) == {
            'openai',
            'local:qwen3-embedding-0.6b',
        }
        normal_wids = {h['work_id'] for h in [*normal['direct'], *normal['connections']]}
        assert ids['gamma'] in normal_wids or ids['delta'] in normal_wids

        from book_library import budget

        restricted_set = {ids['gamma'], ids['delta']}
        with sem.paid_queries_allowed(True), budget.paid_requests_allowed(True):
            h_resp = ev._run_hybrid_search(lib, 'sanctuary beacon', 10, {'allow_paid': True}, rerank=False)
            hr_resp = ev._run_hybrid_search(
                lib,
                'sanctuary beacon',
                10,
                {'allow_paid': True, 'reranker': 'lexical'},
                rerank=True,
            )
            c_resp = ev._run_combined_engine(lib, 'sanctuary beacon', 10, {'allow_paid': True})

        assert h_resp.metadata['semantic_engine'] == 'openai'
        assert hr_resp.metadata['semantic_engine'] == 'openai'
        for resp in (h_resp, hr_resp, c_resp):
            assert all(hit.work_id not in restricted_set for hit in resp.hits)


def test_stale_local_works_reported_pending_while_fresh_siblings_stay_ready(tmp_path):
    """Edited local works report pending/covered=False across coverage, status, and acquisitions while fresh siblings stay ready."""
    lib, ids = _build_mixed_four_book_library(tmp_path / 'stale_local_freshness')
    enc = ConfigurableFakeLocalEncoder(le.get_candidate('qwen3-embedding-0.6b'))
    with le.use_local_encoder('qwen3-embedding-0.6b', enc):
        le.build_local_only_index(lib, 'qwen3-embedding-0.6b', activate=True)
        w_priv1 = ids['gamma']
        w_priv2 = ids['delta']

        # Edit w_priv1 on disk and run exact sync.
        cat = lib._catalog()
        priv1_path = next(
            Path(rec['path']) for rec in cat['files'].values() if rec.get('work_id') == w_priv1
        )
        docx(
            priv1_path,
            [('Heading1', 'Edited Chapter'), 'Revised restricted diary entry after indexing.'],
        )
        lib.sync(semantic=False)

        # 1. Restricted-local path
        cov_priv1 = sem.source_coverage(lib, work_ids=[w_priv1])['sources'][0]
        cov_priv2 = sem.source_coverage(lib, work_ids=[w_priv2])['sources'][0]
        assert cov_priv1['engine'] == 'pending'
        assert cov_priv1['state'] == 'pending'
        assert cov_priv1['covered'] is False
        assert cov_priv1['stale'] is True
        assert cov_priv2['engine'] == 'local:qwen3-embedding-0.6b'
        assert cov_priv2['state'] == 'ready'
        assert cov_priv2['covered'] is True
        assert cov_priv2['stale'] is False

        assert le.search_local_candidate(lib, 'sanctuary', candidate_id='qwen3-embedding-0.6b', work_ids=[w_priv1]) == []
        assert le.search_local_candidate(lib, 'sanctuary', candidate_id='qwen3-embedding-0.6b', work_ids=[w_priv2])

        st_r = sem.status(lib)
        assert st_r['local_only_covered_books'] == 1
        assert st_r['local_only_uncovered_books'] == 1
        assert st_r['restricted_local']['state'] == 'pending_update'
        cat_acq = lib._catalog()
        for fid, frec in cat_acq['files'].items():
            if frec.get('work_id') in (w_priv1, w_priv2):
                aid = f'acq_{frec["work_id"]}'
                frec['acquisition_id'] = aid
                cat_acq.setdefault('acquisitions', {})[aid] = {'id': aid, 'work_id': frec['work_id']}
        sem.refresh_acquisition_statuses(lib, cat_acq)
        acq_by_work = {a['work_id']: a for a in cat_acq['acquisitions'].values()}
        assert acq_by_work[w_priv1]['semantic_status'] == 'pending'
        assert acq_by_work[w_priv2]['semantic_status'] == 'ready'

        # 2. Explicit local_candidate_override path
        ov1 = sem.source_coverage(lib, work_ids=[w_priv1], local_candidate_override='qwen3-embedding-0.6b')['sources'][0]
        ov2 = sem.source_coverage(lib, work_ids=[w_priv2], local_candidate_override='qwen3-embedding-0.6b')['sources'][0]
        assert ov1['state'] == 'pending' and ov1['covered'] is False and ov1['stale'] is True
        assert ov2['state'] == 'ready' and ov2['covered'] is True and ov2['stale'] is False

        # 3. Primary local:<candidate_id> path
        sem.configure_engine(lib, 'local:qwen3-embedding-0.6b', approval_evidence='Primary local freshness test')
        sem.build_index(lib)
        docx(
            priv1_path,
            [('Heading1', 'Second Edit'), 'Another revised diary entry after primary local build.'],
        )
        lib.sync(semantic=False)
        st_p = sem.status(lib)
        assert st_p['state'] == 'pending_update'
        assert st_p['coverage_books'] == 3
        assert st_p['local_covered_books'] == 3
        by_id_p = {item['work_id']: item for item in st_p['sources']}
        assert by_id_p[w_priv1]['state'] == 'pending' and by_id_p[w_priv1]['covered'] is False and by_id_p[w_priv1]['stale'] is True
        assert by_id_p[w_priv2]['state'] == 'ready' and by_id_p[w_priv2]['covered'] is True and by_id_p[w_priv2]['stale'] is False
        cat_acq_p = lib._catalog()
        for fid, frec in cat_acq_p['files'].items():
            if frec.get('work_id') in (w_priv1, w_priv2):
                aid = f'acq_{frec["work_id"]}'
                frec['acquisition_id'] = aid
                cat_acq_p.setdefault('acquisitions', {})[aid] = {'id': aid, 'work_id': frec['work_id']}
        sem.refresh_acquisition_statuses(lib, cat_acq_p)
        acq_by_work_p = {a['work_id']: a for a in cat_acq_p['acquisitions'].values()}
        assert acq_by_work_p[w_priv1]['semantic_status'] == 'pending'
        assert acq_by_work_p[w_priv2]['semantic_status'] == 'ready'


def test_exact_search_survives_invalid_semantic_or_restricted_config(tmp_path):
    """Explicit --exact search succeeds with a warning even when semantic or restricted-local config is corrupt."""
    lib, _ids = _build_mixed_four_book_library(tmp_path / 'exact_resilient')
    cfg_path = lib.state / 'config.json'

    cfg = json.loads(cfg_path.read_text(encoding='utf-8'))
    cfg['restricted_local_semantic'] = {'enabled': True, 'candidate_id': 'nonexistent-model'}
    cfg_path.write_text(json.dumps(cfg, indent=2) + '\n', encoding='utf-8')

    exact_res = lib.search('watchtowers', engine='exact')
    assert exact_res['direct']
    assert exact_res['coverage']['semantic']['engines_used'] == []
    assert any('unavailable' in w.lower() for w in exact_res['warnings'])
    with pytest.raises(ValueError):
        lib.search('watchtowers')

    cfg['restricted_local_semantic'] = {'enabled': False, 'candidate_id': None}
    cfg['semantic'] = {'enabled': 'false', 'full_build_approved': 'false', 'engine': 'openai'}
    cfg_path.write_text(json.dumps(cfg, indent=2) + '\n', encoding='utf-8')

    exact_res2 = lib.search('watchtowers', engine='exact')
    assert exact_res2['direct']
    assert any('unavailable' in w.lower() for w in exact_res2['warnings'])
    with pytest.raises(ValueError, match='true or false'):
        lib.search('watchtowers')


def test_single_book_lookup_hashes_only_requested_local_shard(tmp_path, monkeypatch):
    """Cold Library.book(id) verifies shard SHA-256 only for the requested book, never unrelated shards."""
    lib, ids = _build_mixed_four_book_library(tmp_path / 'scoped_shard_hashing')
    enc = ConfigurableFakeLocalEncoder(le.get_candidate('qwen3-embedding-0.6b'))
    with le.use_local_encoder('qwen3-embedding-0.6b', enc):
        le.build_local_only_index(lib, 'qwen3-embedding-0.6b', activate=True)

        hashed: list[Path] = []
        orig_sha = le._sha256_file

        def _spy_sha(path: Path) -> str:
            hashed.append(path)
            return orig_sha(path)

        monkeypatch.setattr(le, '_sha256_file', _spy_sha)

        # Public book under restricted-local mode hashes 0 shards on a cold process.
        with le._SHARD_VERIFY_LOCK:
            le._VERIFIED_SHARD_CACHE.clear()
        hashed.clear()
        pub_book = lib.book(ids['alpha'])
        assert pub_book['semantic_coverage']['state'] == 'exact_only'
        assert len(hashed) == 0

        # Single restricted book hashes ONLY its own shard (1, not 2).
        with le._SHARD_VERIFY_LOCK:
            le._VERIFIED_SHARD_CACHE.clear()
        hashed.clear()
        priv_book = lib.book(ids['gamma'])
        assert priv_book['semantic_coverage']['covered'] is True
        assert len(hashed) == 1

        # Primary local:<cand> with 4 shards hashes ONLY the requested book's shard (1, not 4).
        sem.configure_engine(lib, 'local:qwen3-embedding-0.6b', approval_evidence='Primary local scoped lookup')
        sem.build_index(lib)
        with le._SHARD_VERIFY_LOCK:
            le._VERIFIED_SHARD_CACHE.clear()
        hashed.clear()
        pub_primary = lib.book(ids['alpha'])
        assert pub_primary['semantic_coverage']['covered'] is True
        assert len(hashed) == 1


def test_cli_semantic_defaults_and_legacy_local_offline_guard(tmp_path, monkeypatch, capsys):
    """CLI semantic estimate/enable inherit saved local:<cand>, reject bare --engine local, and keep legacy estimate offline."""
    lib, _ids = _build_mixed_four_book_library(tmp_path / 'cli_semantic_defaults')
    sem.configure_engine(lib, 'local:qwen3-embedding-0.6b', approval_evidence='Initial local choice')
    sem.disable_engine(lib)

    est_out = _invoke_cli(monkeypatch, capsys, lib.root, ['semantic', 'estimate'])
    assert est_out['engine'] == 'local:qwen3-embedding-0.6b'
    assert est_out['estimated_api_dollars'] == 0

    en_out = _invoke_cli(
        monkeypatch,
        capsys,
        lib.root,
        ['semantic', 'enable', '--approval-evidence', 'Re-enable saved local candidate'],
    )
    assert en_out['engine'] == 'local:qwen3-embedding-0.6b'
    assert en_out['full_build_approved'] is True

    # Bare `--engine local` is disallowed on both CLI enable and estimate.
    est_legacy_cli = _invoke_cli(
        monkeypatch, capsys, lib.root, ['semantic', 'estimate', '--engine', 'local'], expect_code=1
    )
    assert 'local:<candidate_id>' in est_legacy_cli['error']
    en_legacy_cli = _invoke_cli(
        monkeypatch,
        capsys,
        lib.root,
        ['semantic', 'enable', '--engine', 'local', '--approval-evidence', 'Try legacy'],
        expect_code=1,
    )
    assert 'local:<candidate_id>' in en_legacy_cli['error']

    # Saved legacy 'local' estimation runs strictly offline and never initiates an online download.
    cfg_path = lib.state / 'config.json'
    cfg = json.loads(cfg_path.read_text(encoding='utf-8'))
    cfg['semantic'] = {'enabled': False, 'full_build_approved': True, 'engine': 'local'}
    cfg_path.write_text(json.dumps(cfg, indent=2) + '\n', encoding='utf-8')

    import sys
    import types

    monkeypatch.setattr(provider, '_MODEL', None)
    monkeypatch.setattr(provider, '_LOCAL_REVISION', None)
    fake_hf = types.ModuleType('huggingface_hub')
    fake_hf.try_to_load_from_cache = lambda *_args, **_kwargs: None
    monkeypatch.setitem(sys.modules, 'huggingface_hub', fake_hf)
    fake_st = types.ModuleType('sentence_transformers')

    def _forbid_st(*_args, **_kwargs):
        raise AssertionError('SentenceTransformer must never be invoked to download uncached legacy model!')

    fake_st.SentenceTransformer = _forbid_st
    monkeypatch.setitem(sys.modules, 'sentence_transformers', fake_st)

    with pytest.raises(ValueError, match='not cached locally'):
        sem.estimate_index(lib, engine='local')


def test_local_only_estimate_and_build_match_primary_local_engine_truthfully(tmp_path):
    """estimate_local_only_disk and build_local_only_index agree on scope and report real coverage on other local primaries."""
    # Case 1: Primary is local:qwen3-embedding-0.6b with 0 restricted works -> both estimate and build cover whole library.
    root1 = tmp_path / 'same_local_primary'
    docx(root1 / 'One' / 'One.docx', [('Heading1', 'Ch 1'), 'First open library volume.'])
    docx(root1 / 'Two' / 'Two.docx', [('Heading1', 'Ch 1'), 'Second open library volume.'])
    lib1 = Library(root1)
    lib1.sync(semantic=False)
    sem.configure_engine(lib1, 'local:qwen3-embedding-0.6b', approval_evidence='Primary qwen')
    qwen_enc = ConfigurableFakeLocalEncoder(le.get_candidate('qwen3-embedding-0.6b'))
    with le.use_local_encoder('qwen3-embedding-0.6b', qwen_enc):
        est1 = le.estimate_local_only_disk(lib1, 'qwen3-embedding-0.6b')
        assert est1['scope'] == 'whole library'
        assert est1['total_works'] == 2
        assert est1['rebuilt_works'] == 2
        built1 = le.build_local_only_index(lib1, 'qwen3-embedding-0.6b', activate=False)
        assert built1['scope'] == 'whole library'
        assert built1['coverage_books'] == 2
        assert built1['already_covered_by_default_local_engine'] is True

    # Case 2: Primary is ANOTHER local candidate (arctic), initially unbuilt -> both report not covered yet.
    lib2, ids2 = _build_mixed_four_book_library(tmp_path / 'other_local_primary')
    sem.configure_engine(lib2, 'local:arctic-embed-l-v2', approval_evidence='Primary arctic')
    restricted_expected = sorted([ids2['gamma'], ids2['delta']])

    est_unbuilt = le.estimate_local_only_disk(lib2, 'qwen3-embedding-0.6b')
    assert est_unbuilt['noop'] is True
    assert est_unbuilt['skipped_duplicate_indexing'] is True
    assert est_unbuilt['already_covered_by_default_local_engine'] is False
    assert est_unbuilt['primary_build_needed'] is True
    assert est_unbuilt['uncovered_local_only_work_ids'] == restricted_expected

    res_unbuilt = le.build_local_only_index(lib2, 'qwen3-embedding-0.6b', activate=False)
    assert res_unbuilt['changed'] is False
    assert res_unbuilt['skipped_duplicate_indexing'] is True
    assert res_unbuilt['already_covered_by_default_local_engine'] is False
    assert res_unbuilt['primary_build_needed'] is True
    assert res_unbuilt['uncovered_local_only_work_ids'] == restricted_expected

    # Once primary arctic is built, both accurately report covered without building qwen.
    arctic_enc = ConfigurableFakeLocalEncoder(le.get_candidate('arctic-embed-l-v2'))
    with le.use_local_encoder('arctic-embed-l-v2', arctic_enc):
        sem.build_index(lib2)
        est_built = le.estimate_local_only_disk(lib2, 'qwen3-embedding-0.6b')
        assert est_built['already_covered_by_default_local_engine'] is True
        assert est_built['primary_build_needed'] is False
        assert est_built['uncovered_local_only_work_ids'] == []

        res_built = le.build_local_only_index(lib2, 'qwen3-embedding-0.6b', activate=False)
        assert res_built['changed'] is False
        assert res_built['already_covered_by_default_local_engine'] is True
        assert res_built['primary_build_needed'] is False
        assert res_built['uncovered_local_only_work_ids'] == []


def test_disk_guard_and_evaluation_support_primary_local_candidate(tmp_path, monkeypatch):
    """disk_guard and evaluation combined/metrics paths handle primary local:<candidate_id> without coercing to OpenAI."""
    from book_library import disk_guard, evaluation as ev

    lib, _ids = _build_mixed_four_book_library(tmp_path / 'disk_guard_eval_local_primary')
    sem.configure_engine(lib, 'local:qwen3-embedding-0.6b', approval_evidence='Primary local candidate')

    report_before = disk_guard.disk_space_report(lib)
    assert report_before['estimates']['semantic_engine'] == 'local:qwen3-embedding-0.6b'
    assert report_before['estimates']['semantic_enabled'] is True
    assert report_before['estimates']['semantic_peak_bytes'] > 0
    assert disk_guard.semantic_build_needed(lib) is True
    sync_space_before = disk_guard.check_sync_space(lib, semantic=True)
    assert sync_space_before is not None
    assert sync_space_before['build'] == 'semantic'
    assert sync_space_before['estimates']['semantic_engine'] == 'local:qwen3-embedding-0.6b'

    enc = ConfigurableFakeLocalEncoder(le.get_candidate('qwen3-embedding-0.6b'))
    with le.use_local_encoder('qwen3-embedding-0.6b', enc):
        sem.build_index(lib)

        report_after = disk_guard.disk_space_report(lib)
        assert report_after['estimates']['semantic_engine'] == 'local:qwen3-embedding-0.6b'
        assert report_after['estimates']['semantic_peak_bytes'] == 0
        assert disk_guard.semantic_build_needed(lib) is False
        assert disk_guard.check_sync_space(lib, semantic=True) is None

        # Verify Library.sync invokes check_sync_space for primary local:<candidate_id>.
        sync_space_calls: list[bool] = []
        orig_check_sync = disk_guard.check_sync_space

        def _spy_check_sync(*args, **kwargs):
            sync_space_calls.append(True)
            return orig_check_sync(*args, **kwargs)

        monkeypatch.setattr(disk_guard, 'check_sync_space', _spy_check_sync)
        lib.sync(semantic=True)
        assert sync_space_calls == [True]

        # Evaluation combined early-return guard and index metrics work for primary local:<candidate_id>.
        punct = ev._run_combined_engine(lib, '???', 5, {'allow_paid': False})
        assert list(punct.hits) == []
        metrics = ev._collect_engine_index_metrics(
            lib, ev.EngineSpec(name='combined', description='Combined', runner=ev._run_combined_engine)
        )
        assert metrics is not None
        assert metrics['engine_kind'] == 'local_candidate'
        assert metrics['candidate_id'] == 'qwen3-embedding-0.6b'
        assert metrics['coverage_books'] == 4
        assert metrics['local_only'] is True


def test_concurrent_sync_and_local_intake_preserves_all_indexed_works(tmp_path, monkeypatch):
    """Scoped local-primary intake merges the latest manifest inside _candidate_writer so concurrent builds never lose coverage."""
    import contextlib

    # Case 1: Concurrent whole-library sync completes right before intake acquires _candidate_writer.
    root1 = tmp_path / 'concurrent_sync_wins'
    a1 = docx(root1 / 'Alpha' / 'Alpha.docx', [('Heading1', 'Ch 1'), 'Alpha coastal ledger passage.'])
    docx(root1 / 'Beta' / 'Beta.docx', [('Heading1', 'Ch 1'), 'Beta orchard chronicle passage.'])
    docx(root1 / 'Gamma' / 'Gamma.docx', [('Heading1', 'Ch 1'), 'Gamma mountain survey passage.'])
    lib1 = Library(root1)
    lib1.sync(semantic=False)
    cat1 = lib1._catalog()
    f_alpha1 = next(fid for fid, rec in cat1['files'].items() if Path(rec['path']).resolve() == a1.resolve())
    all_wids1 = set(cat1['works'])
    assert len(all_wids1) == 3

    sem.configure_engine(lib1, 'local:qwen3-embedding-0.6b', approval_evidence='Primary local concurrent test')
    enc1 = ConfigurableFakeLocalEncoder(le.get_candidate('qwen3-embedding-0.6b'))
    orig_writer = le._candidate_writer
    injected = {'done': False}

    @contextlib.contextmanager
    def _race_sync_before_lock(cand_root: Path):
        if not injected['done']:
            injected['done'] = True
            # Simulate a concurrent whole-library sync publishing while intake waited on _candidate_writer.
            sem.build_index(lib1)
        with orig_writer(cand_root):
            yield

    with le.use_local_encoder('qwen3-embedding-0.6b', enc1):
        monkeypatch.setattr(le, '_candidate_writer', _race_sync_before_lock)
        res1 = sem.build_index(
            lib1,
            allowed_file_ids=[f_alpha1],
            source_bindings={f_alpha1: {'sha256': cat1['files'][f_alpha1]['sha256']}},
        )
        monkeypatch.setattr(le, '_candidate_writer', orig_writer)

        assert injected['done'] is True
        assert set(res1['work_ids']) == all_wids1
        assert res1['source_scope'] == 'whole_library'
        assert res1['changed'] is False
        st1 = sem.status(lib1)
        assert st1['state'] == 'ready'
        assert st1['coverage_books'] == 3

    # Case 2: Concurrent scoped intake for Beta finishes right before Alpha intake acquires _candidate_writer.
    root2 = tmp_path / 'concurrent_intake_merge'
    a2 = docx(root2 / 'Alpha' / 'Alpha.docx', [('Heading1', 'Ch 1'), 'Alpha intake concurrent prose.'])
    b2 = docx(root2 / 'Beta' / 'Beta.docx', [('Heading1', 'Ch 1'), 'Beta intake concurrent prose.'])
    docx(root2 / 'Gamma' / 'Gamma.docx', [('Heading1', 'Ch 1'), 'Gamma unindexed prose.'])
    lib2 = Library(root2)
    lib2.sync(semantic=False)
    cat2 = lib2._catalog()
    f_alpha2 = next(fid for fid, rec in cat2['files'].items() if Path(rec['path']).resolve() == a2.resolve())
    f_beta2 = next(fid for fid, rec in cat2['files'].items() if Path(rec['path']).resolve() == b2.resolve())
    w_alpha2 = cat2['files'][f_alpha2]['work_id']
    w_beta2 = cat2['files'][f_beta2]['work_id']

    sem.configure_engine(lib2, 'local:qwen3-embedding-0.6b', approval_evidence='Primary local concurrent intake test')
    enc2 = ConfigurableFakeLocalEncoder(le.get_candidate('qwen3-embedding-0.6b'))
    injected2 = {'done': False}
    post_lock_scopes: list[list[str] | None] = []
    orig_check_space = le.check_local_candidate_space

    def _spy_check_space(*args, **kwargs):
        if kwargs.get('post_lock'):
            post_lock_scopes.append(list(kwargs['allowed_file_ids']) if kwargs.get('allowed_file_ids') is not None else None)
        return orig_check_space(*args, **kwargs)

    @contextlib.contextmanager
    def _race_intake_before_lock(cand_root: Path):
        if not injected2['done']:
            injected2['done'] = True
            sem.build_index(
                lib2,
                allowed_file_ids=[f_beta2],
                source_bindings={f_beta2: {'sha256': cat2['files'][f_beta2]['sha256']}},
            )
        with orig_writer(cand_root):
            yield

    with le.use_local_encoder('qwen3-embedding-0.6b', enc2):
        monkeypatch.setattr(le, '_candidate_writer', _race_intake_before_lock)
        monkeypatch.setattr(le, 'check_local_candidate_space', _spy_check_space)
        res2 = sem.build_index(
            lib2,
            allowed_file_ids=[f_alpha2],
            source_bindings={f_alpha2: {'sha256': cat2['files'][f_alpha2]['sha256']}},
        )
        monkeypatch.setattr(le, '_candidate_writer', orig_writer)
        monkeypatch.setattr(le, 'check_local_candidate_space', orig_check_space)

        assert injected2['done'] is True
        assert set(res2['work_ids']) == {w_alpha2, w_beta2}
        assert res2['reused_works'] == 1
        assert res2['rebuilt_works'] == 1
        assert post_lock_scopes[-1] == sorted([f_alpha2, f_beta2])
        manifest2 = le.read_local_candidate_manifest(lib2, 'qwen3-embedding-0.6b')
        assert manifest2 is not None
        assert set(manifest2['work_ids']) == {w_alpha2, w_beta2}
        assert set(manifest2['allowed_file_ids']) == {f_alpha2, f_beta2}


def test_openai_edited_source_reported_pending_while_unchanged_sibling_stays_ready(tmp_path, monkeypatch):
    """Edited OpenAI-indexed sources report pending/covered=False after sync --exact while unchanged siblings stay ready."""
    from book_library.public_config import accept_budget

    lib, ids = _build_mixed_four_book_library(tmp_path / 'openai_edit_freshness')
    _install_fake_openai(monkeypatch)
    accept_budget(lib, approval_evidence='OpenAI freshness budget')
    sem.configure_engine(lib, 'openai', approval_evidence='Primary OpenAI freshness test')
    sem.build_index(lib)

    w_alpha = ids['alpha']
    w_beta = ids['beta']
    cat = lib._catalog()
    alpha_path = next(Path(rec['path']) for rec in cat['files'].values() if rec.get('work_id') == w_alpha)
    beta_path = next(Path(rec['path']) for rec in cat['files'].values() if rec.get('work_id') == w_beta)

    # Edit OpenAlpha and run exact-only sync.
    docx(
        alpha_path,
        [('Heading1', 'Revised Tidal Lanterns'), 'Updated estuary charts after OpenAI build.'],
    )
    lib.sync(semantic=False)

    cov_alpha = sem.source_coverage(lib, work_ids=[w_alpha])['sources'][0]
    cov_beta = sem.source_coverage(lib, work_ids=[w_beta])['sources'][0]
    assert cov_alpha['engine'] == 'pending'
    assert cov_alpha['state'] == 'pending'
    assert cov_alpha['covered'] is False
    assert cov_alpha['stale'] is True
    assert cov_beta['engine'] == 'openai'
    assert cov_beta['state'] == 'ready'
    assert cov_beta['covered'] is True
    assert cov_beta['stale'] is False

    st = sem.status(lib)
    assert st['state'] == 'pending_update'
    assert st['pending'] is True
    assert st['coverage_books'] == 1
    assert st['eligible_unindexed_books'] == 1
    assert st['provider_covered_books'] == 1
    assert st['by_engine']['openai'] == 1
    assert st['by_engine']['pending'] == 1

    cat_acq = lib._catalog()
    for fid, frec in cat_acq['files'].items():
        if frec.get('work_id') in (w_alpha, w_beta):
            aid = f'acq_{frec["work_id"]}'
            frec['acquisition_id'] = aid
            cat_acq.setdefault('acquisitions', {})[aid] = {'id': aid, 'work_id': frec['work_id']}
    sem.refresh_acquisition_statuses(lib, cat_acq)
    acq_by_work = {a['work_id']: a for a in cat_acq['acquisitions'].values()}
    assert acq_by_work[w_alpha]['semantic_status'] == 'pending'
    assert acq_by_work[w_beta]['semantic_status'] == 'ready'

    # Editing OpenBeta on disk BEFORE sync --exact also marks it pending immediately.
    docx(
        beta_path,
        [('Heading1', 'Unsynced Edit'), 'Modified stone bridge notes not yet synchronized.'],
    )
    cov_beta_unsynced = sem.source_coverage(lib, work_ids=[w_beta])['sources'][0]
    assert cov_beta_unsynced['engine'] == 'pending'
    assert cov_beta_unsynced['state'] == 'pending'
    assert cov_beta_unsynced['covered'] is False
    assert cov_beta_unsynced['stale'] is True
    assert sem.status(lib)['coverage_books'] == 0
