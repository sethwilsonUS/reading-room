"""Synthetic tests for hybrid exact + semantic rank fusion, local reranking, and harness comparison.

All tests use invented sources in tmp_path, fake providers, and local/fake rerankers.
Zero real library files, zero network calls, and zero paid API calls are ever used.
"""
from __future__ import annotations

import builtins
import errno
import math
import os
import sys
from types import ModuleType, SimpleNamespace

from fastapi.testclient import TestClient
import numpy as np
import pytest

from book_library import evaluation as ev
from book_library import evaluation_cli
from book_library import hybrid
from book_library import public_config
from book_library import rerank as rr
from book_library import semantic as provider
from book_library import semantic_library as sem
from book_library.cli import main as cli_main, parser, run as cli_run
from book_library.ui_models import PAGE_ADAPTER
from book_library.web import create_app
from test_semantic import fake_openai
from test_semantic_library import approve
from test_service import docx, seed

ORIGIN = 'http://127.0.0.1:18765'


def _synthetic_benchmark_library(tmp_path, monkeypatch):
    """Build a synthetic 5-book corpus with realistic semantic-cluster ambiguity for testing fusion + reranking."""
    root = tmp_path / 'synthetic-hybrid-books'
    book_1 = docx(root / 'RiverBook' / 'RiverBook.docx', [
        ('Heading1', 'Water and communal memory'),
        'Copper birds gather beside the river at dawn and carry communal memory across winter floodplains.',
        ('Heading1', 'Table of Contents'),
        'Water and communal memory\nCopper birds\nRiver songs\nWinter floodplains',
        ('Heading1', 'River songs'),
        'Long after dusk, quiet voices speak of water, shorelines, and distant birds near the bend.',
    ])
    book_2 = docx(root / 'GospelBook' / 'GospelBook.docx', [
        ('Heading1', 'Matthew 5:3-12'),
        'In Matthew 5:3-12, the Beatitudes name mercy, meekness, and peacemaking as hallmarks of kingdom life.',
        ('Heading1', 'Sermon echoes'),
        'Readers compare the Beatitudes with prophetic hopes for mercy across several ancient commentaries.',
        ('Heading1', 'Table of Contents'),
        'Matthew 5:3-12\nSermon echoes\nNotes',
    ])
    book_3 = docx(root / 'LiturgyBook' / 'LiturgyBook.docx', [
        ('Heading1', 'Liturgy and shared attention'),
        'Repeated liturgy trains shared attention through silence, song, and embodied gestures in community.',
        ('Heading1', 'Rhythms of communal lament'),
        'When communities grieve profound loss, shared lament practices hold sorrow without rushing toward easy answers.',
        ('Heading1', 'Embodied practice'),
        'Attention grows slowly through daily habits, shared meals, and patient listening in worship.',
    ])
    book_4 = docx(root / 'MysticBook' / 'MysticBook.docx', [
        ('Heading1', 'Julian of Norwich'),
        'Julian of Norwich contemplates a small hazelnut and declares that creation endures because it is loved and kept.',
        ('Heading1', 'Medieval anchorites'),
        'Anchorites in Norwich kept daily prayers and wrote pastoral letters of consolation.',
    ])
    book_5 = docx(root / 'PoetryBook' / 'PoetryBook.docx', [
        ('Heading1', 'Copper lanterns in autumn'),
        'Copper lanterns glow on the porch while autumn rain gathers along the stone path.',
        ('Heading1', 'Ecological stewardship'),
        'Watershed stewardship asks neighbors to notice upstream tributaries and downstream habitats together.',
    ])

    lib = seed(root, [
        {'title': 'River Voices', 'author': 'A. Example', 'paths': [book_1]},
        {'title': 'Gospel Studies', 'author': 'B. Example', 'paths': [book_2]},
        {'title': 'Quiet Rhythms', 'author': 'C. Example', 'paths': [book_3]},
        {'title': 'Norwich Letters', 'author': 'D. Example', 'paths': [book_4]},
        {'title': 'Lantern and Field', 'author': 'E. Example', 'paths': [book_5]},
    ])

    # Controlled fake OpenAI embeddings: captures semantic clusters cleanly,
    # including realistic near-neighbor ambiguity where dense vectors alone rank
    # a topically adjacent distractor slightly above the exact gold passage.
    calls: list[list[str]] = []

    def fake_embed_openai(state, texts, scope='pilot'):
        calls.append(list(texts))
        vecs = np.zeros((len(texts), provider.OPENAI_DIMENSIONS), dtype=np.float32)
        for i, raw in enumerate(texts):
            low = raw.lower()
            # Cluster 0: river/water/copper/memory
            if 'river songs' in low or 'quiet voices speak of water' in low:
                vecs[i, 0] = 0.99; vecs[i, 10] = 0.14
            elif 'copper birds gather beside the river' in low:
                vecs[i, 0] = 0.90; vecs[i, 10] = 0.43
            elif 'copper lanterns' in low:
                vecs[i, 0] = 0.94; vecs[i, 10] = 0.34
            elif 'copper birds' in low or ('river' in low and 'memory' in low):
                vecs[i, 0] = 0.99; vecs[i, 10] = 0.14
            # Cluster 1: Beatitudes / Matthew 5:3-12
            elif 'sermon echoes' in low or 'prophetic hopes for mercy' in low:
                vecs[i, 1] = 0.99; vecs[i, 11] = 0.14
            elif 'matthew 5:3-12' in low and 'peacemaking' in low:
                vecs[i, 1] = 0.91; vecs[i, 11] = 0.41
            elif 'matthew 5:3-12' in low or 'beatitudes' in low:
                vecs[i, 1] = 0.99; vecs[i, 11] = 0.14
            # Cluster 2: liturgy / attention / embodied worship
            elif 'embodied practice' in low or 'daily habits, shared meals' in low:
                vecs[i, 2] = 0.98; vecs[i, 12] = 0.19
            elif 'repeated liturgy trains shared attention' in low:
                vecs[i, 2] = 0.93; vecs[i, 12] = 0.36
            elif 'liturgy' in low or 'shared attention' in low:
                vecs[i, 2] = 0.98; vecs[i, 12] = 0.19
            # Cluster 3: grief / sorrow / lament (purely conceptual / paraphrased query!)
            elif 'communal lament' in low or 'hold sorrow' in low:
                vecs[i, 3] = 0.99; vecs[i, 13] = 0.10
            elif 'bereavement' in low or 'mourning together' in low:
                vecs[i, 3] = 0.99; vecs[i, 13] = 0.10
            # Cluster 4: Julian of Norwich / hazelnut
            elif 'medieval anchorites' in low or 'pastoral letters of consolation' in low:
                vecs[i, 4] = 0.99; vecs[i, 14] = 0.14
            elif 'hazelnut' in low and 'julian of norwich' in low:
                vecs[i, 4] = 0.92; vecs[i, 14] = 0.39
            elif 'julian of norwich' in low:
                vecs[i, 4] = 0.99; vecs[i, 14] = 0.14
            # Cluster 5: watershed / ecology
            elif 'watershed' in low or 'tributaries' in low:
                vecs[i, 5] = 0.99; vecs[i, 15] = 0.10
            else:
                vecs[i, 6] = 1.0
        norms = np.linalg.norm(vecs, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        return (vecs / norms).astype(np.float32)

    monkeypatch.setattr(provider, 'embed_openai', fake_embed_openai)
    approve(lib, 'openai')
    sem.build_index(lib)

    passages: dict[str, dict] = {}
    with lib._db() as db:
        for row in db.execute('SELECT id, work_id, section_id, heading, text FROM passages WHERE boilerplate=0'):
            key = f"{row['heading']}::{row['text'][:24]}"
            passages[key] = dict(row)
            passages.setdefault(row['heading'], dict(row))
    return lib, passages, calls


def test_feature_flag_off_by_default_and_never_grants_paid_permission(tmp_path, monkeypatch):
    root = tmp_path / 'fresh-books'
    source = docx(root / 'River' / 'River.docx', [
        ('Heading1', 'Opening'),
        'Copper birds gather beside the river at dawn.',
    ])
    lib = seed(root, [{'title': 'River Notes', 'author': 'A. Example', 'paths': [source]}])
    monkeypatch.setenv('OPENAI_API_KEY', 'sk-test-never-used')
    monkeypatch.setattr(provider, 'embed_openai', lambda *a, **kw: pytest.fail('Paid OpenAI called unexpectedly'))

    # Off by default on fresh libraries.
    cfg = hybrid.hybrid_settings(lib.state)
    assert cfg['enabled'] is False
    assert cfg['rerank'] is False
    assert cfg['reranker'] == 'lexical'
    assert cfg['rrf_k'] == 60
    assert cfg['rerank_top_n'] == 25
    assert public_config.settings_status(lib)['hybrid_search']['enabled'] is False

    # Default search keeps exact pre-existing shape (no 'hybrid' key, no 'fusion' provenance).
    default_res = lib.search('copper birds')
    assert 'hybrid' not in default_res
    assert default_res['direct']
    assert 'fusion' not in default_res['direct'][0]

    # Enabling the local hybrid feature flag NEVER grants paid semantic permission or creates cost records.
    enabled = hybrid.configure_hybrid(lib, enabled=True, rerank=True, reranker='lexical', rrf_k=50, rerank_top_n=20)
    assert enabled['enabled'] is True
    assert enabled['rerank'] is True
    assert enabled['rrf_k'] == 50
    assert enabled['rerank_top_n'] == 20
    assert public_config.settings_status(lib)['semantic_enabled'] is False
    assert public_config.settings_status(lib)['budget_accepted'] is False
    assert not (lib.state / 'costs.jsonl').exists()

    # Searching with hybrid enabled when semantic is NOT configured stays wholly local with zero paid calls.
    hybrid_res = lib.search('copper birds')
    assert hybrid_res['hybrid']['enabled'] is True
    assert hybrid_res['hybrid']['hybrid_fusion'] is False
    assert hybrid_res['hybrid']['fusion']['rrf_k'] == 50
    assert hybrid_res['hybrid']['rerank']['enabled'] is True
    assert hybrid_res['hybrid']['rerank']['backend'] == 'lexical'
    assert hybrid_res['hybrid']['rerank']['latency_ms'] >= 0.0
    assert hybrid_res['direct'][0]['match_kind'] == 'direct'
    assert hybrid_res['direct'][0]['fusion']['exact_rank'] == 1
    assert hybrid_res['direct'][0]['fusion']['semantic_rank'] is None
    assert not (lib.state / 'costs.jsonl').exists()

    # CLI `hybrid status / enable / disable` work and reject invalid flags.
    st = cli_run(parser().parse_args(['--root', str(lib.root), 'hybrid', 'status', '--json']))
    assert st['enabled'] is True and st['default_enabled'] is False
    assert any(item['name'] == 'lexical' and item['available'] is True for item in st['available_rerankers'])

    disabled = cli_run(parser().parse_args(['--root', str(lib.root), 'hybrid', 'disable', '--json']))
    assert disabled['enabled'] is False and disabled['rerank'] is False

    # Validation rejects booleans as ints, out-of-range parameters, and unknown rerankers.
    with pytest.raises(ValueError):
        hybrid.configure_hybrid(lib, enabled='yes')  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        hybrid.configure_hybrid(lib, rrf_k=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        hybrid.configure_hybrid(lib, rrf_k=0)
    with pytest.raises(ValueError):
        hybrid.configure_hybrid(lib, rerank_top_n=101)
    with pytest.raises(ValueError):
        hybrid.configure_hybrid(lib, reranker='unknown-backend')
    with pytest.raises(ValueError):
        hybrid.configure_hybrid(lib, reranker_model='invalid model name!')


def test_reciprocal_rank_fusion_is_rank_only_deterministic_and_honest():
    # Pure rank fusion: item p_both at exact #2 + semantic #2 beats exact-only #1 (1/61 vs 2/62).
    fused, fusion_ms = hybrid.reciprocal_rank_fusion(
        exact_ids=['p_exact1', 'p_both', 'p_partial', 'p_exact1'],  # duplicate ignored after first rank
        semantic_ids=['p_sem1', 'p_both', 'p_partial'],
        direct_ids={'p_exact1', 'p_both', 'p_sem1'},  # p_sem1 deliberately injected; MUST still be 'connection'!
        vocab_ids=['p_vocab1', 'p_partial'],
        rrf_k=60,
    )
    assert fusion_ms >= 0.0
    by_id = {c.passage_id: c for c in fused}
    assert fused[0].passage_id == 'p_both'
    assert fused[0].match_kind == 'direct'
    assert fused[0].exact_rank == 2
    assert fused[0].semantic_rank == 2
    assert fused[0].rrf_score == pytest.approx(1 / 62 + 1 / 62, abs=1e-6)
    assert fused[0].sources == ('exact', 'semantic')

    # Semantic-only hit NEVER becomes 'direct' even if erroneously present in direct_ids.
    assert by_id['p_sem1'].match_kind == 'connection'
    assert by_id['p_sem1'].exact_rank is None
    assert by_id['p_sem1'].semantic_rank == 1
    assert by_id['p_sem1'].sources == ('semantic',)

    # Exact partial + semantic fuses both ranks (partial weight 0.35 + semantic weight 1.0) while staying 'connection'.
    assert by_id['p_partial'].match_kind == 'connection'
    assert by_id['p_partial'].exact_rank == 3
    assert by_id['p_partial'].semantic_rank == 3
    assert by_id['p_partial'].rrf_score == pytest.approx(1.35 / 63, abs=1e-6)
    assert 'exact_partial' in by_id['p_partial'].sources and 'semantic' in by_id['p_partial'].sources

    # Vocabulary-only hit stays 'connection' with lower lateral weight.
    assert by_id['p_vocab1'].match_kind == 'connection'
    assert by_id['p_vocab1'].sources == ('vocabulary',)
    assert by_id['p_vocab1'].rrf_score == pytest.approx(0.25 / 61, abs=1e-6)

    with pytest.raises(ValueError):
        hybrid.reciprocal_rank_fusion([], [], direct_ids=set(), exact_weight=-1.0)
    with pytest.raises(ValueError):
        hybrid.reciprocal_rank_fusion([], [], direct_ids=set(), rrf_k=0)


def test_local_reranker_lexical_optional_backends_and_validation(monkeypatch):
    candidates = [
        rr.RerankCandidate(
            passage_id='toc',
            heading='Table of Contents',
            title='River Voices',
            text='Copper birds\nRiver memory\nIndex',
            match_kind='direct',
            fused_rank=1,
        ),
        rr.RerankCandidate(
            passage_id='scattered',
            heading='Notes',
            title='River Voices',
            text='Copper coins are traded in markets. ' + ('filler word ' * 40) + 'Birds fly north in autumn.',
            match_kind='direct',
            fused_rank=2,
        ),
        rr.RerankCandidate(
            passage_id='tight_phrase',
            heading='Water and memory',
            title='River Voices',
            text='Copper birds gather beside the river and carry communal memory across winter floodplains.',
            match_kind='direct',
            fused_rank=3,
        ),
    ]
    res = rr.rerank_candidates('copper birds beside the river', candidates, reranker='lexical')
    assert res.backend == 'lexical'
    assert res.local_only is True
    assert res.candidates_scored == 3
    assert res.latency_ms >= 0.0
    assert res.hits[0].passage_id == 'tight_phrase'
    assert res.hits[-1].passage_id == 'toc'

    # Zero-overlap semantic candidates keep their original fused rank order deterministically.
    semantic_only = [
        rr.RerankCandidate(passage_id='s_first', text='Quiet evening prayer in autumn.', fused_rank=1),
        rr.RerankCandidate(passage_id='s_second', text='Ancient stones along the courtyard.', fused_rank=2),
    ]
    tied = rr.rerank_candidates('bereavement and mourning', semantic_only, reranker='lexical')
    assert [h.passage_id for h in tied.hits] == ['s_first', 's_second']

    # Custom reranker registration, validation, and non-local / NaN / wrong-length rejections.
    class FakeLocalReranker:
        name = 'fake_custom'
        model = 'fake-v1'
        local_only = True

        def score(self, query, cands):
            return [float(i) for i in range(len(cands))]

    rr.register_reranker('fake_custom', lambda model=None: FakeLocalReranker(), description='Fake test reranker', default_model='fake-v1')
    try:
        custom_res = rr.rerank_candidates('river', semantic_only, reranker='fake_custom')
        assert [h.passage_id for h in custom_res.hits] == ['s_second', 's_first']
    finally:
        rr.unregister_reranker('fake_custom')

    with pytest.raises(ValueError, match='cannot be unregistered'):
        rr.unregister_reranker('lexical')

    class RemoteReranker:
        name = 'remote_bad'
        model = 'remote'
        local_only = False

        def score(self, query, cands):
            return [1.0 for _ in cands]

    with pytest.raises(ValueError, match='strictly on-device'):
        rr.rerank_candidates('river', semantic_only, reranker=RemoteReranker())

    class BadScoreReranker:
        name = 'bad_scores'
        model = 'bad'
        local_only = True

        def score(self, query, cands):
            return [float('nan') for _ in cands]

    with pytest.raises(ValueError, match='non-finite'):
        rr.rerank_candidates('river', semantic_only, reranker=BadScoreReranker())

    class ShortScoreReranker:
        name = 'short_scores'
        model = 'short'
        local_only = True

        def score(self, query, cands):
            return [1.0]

    with pytest.raises(ValueError, match='returned 1 scores'):
        rr.rerank_candidates('river', semantic_only, reranker=ShortScoreReranker())

    # Optional fastembed backend: missing import gives clear actionable error; fake module caches & scores.
    rr.clear_reranker_cache()
    real_import = builtins.__import__

    def block_optional(name, *args, **kwargs):
        if name.startswith(('fastembed', 'sentence_transformers', 'torch')):
            raise ImportError(f'blocked {name}')
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, '__import__', block_optional)
    with pytest.raises(ValueError, match=r'\.\[rerank\]'):
        rr.rerank_candidates('river', semantic_only, reranker='fastembed')
    with pytest.raises(ValueError, match=r'\.\[rerank-cross-encoder\]'):
        rr.rerank_candidates('river', semantic_only, reranker='cross-encoder')
    monkeypatch.setattr(builtins, '__import__', real_import)

    # Inject fake fastembed.rerank.cross_encoder.TextCrossEncoder.
    fe_init_calls = []

    class FakeTextCrossEncoder:
        def __init__(self, **kwargs):
            fe_init_calls.append(kwargs)

        def rerank(self, query, documents):
            return [0.2 if idx == 0 else 0.9 for idx, _ in enumerate(documents)]

    fe_mod = ModuleType('fastembed')
    fe_rerank = ModuleType('fastembed.rerank')
    fe_ce = ModuleType('fastembed.rerank.cross_encoder')
    fe_ce.TextCrossEncoder = FakeTextCrossEncoder  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, 'fastembed', fe_mod)
    monkeypatch.setitem(sys.modules, 'fastembed.rerank', fe_rerank)
    monkeypatch.setitem(sys.modules, 'fastembed.rerank.cross_encoder', fe_ce)

    try:
        r1 = rr.rerank_candidates('river', semantic_only, reranker='fastembed', model='Xenova/ms-marco-MiniLM-L-6-v2')
        r2 = rr.rerank_candidates('river', semantic_only, reranker='fastembed', model='Xenova/ms-marco-MiniLM-L-6-v2')
        assert [h.passage_id for h in r1.hits] == ['s_second', 's_first']
        assert r2.hits[0].passage_id == 's_second'
        assert len(fe_init_calls) == 1  # cached across queries!
        assert fe_init_calls[0]['local_files_only'] is True

        # Inject fake torch + sentence_transformers.CrossEncoder.
        st_init_calls = []

        class FakeCrossEncoder:
            def __init__(self, model_name, **kwargs):
                st_init_calls.append((model_name, kwargs))

            def predict(self, pairs, show_progress_bar=False):
                assert show_progress_bar is False
                return [0.1, 0.95][:len(pairs)]

        fake_torch = ModuleType('torch')
        fake_torch.backends = SimpleNamespace(mps=SimpleNamespace(is_available=lambda: False))  # type: ignore[attr-defined]
        fake_st = ModuleType('sentence_transformers')
        fake_st.CrossEncoder = FakeCrossEncoder  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, 'torch', fake_torch)
        monkeypatch.setitem(sys.modules, 'sentence_transformers', fake_st)

        st_res = rr.rerank_candidates('river', semantic_only, reranker='cross-encoder')
        assert [h.passage_id for h in st_res.hits] == ['s_second', 's_first']
        assert st_init_calls[0][1]['trust_remote_code'] is False
        assert st_init_calls[0][1]['local_files_only'] is True
        assert st_init_calls[0][1]['device'] == 'cpu'

        # Torch build without backends.mps must fall back cleanly to CPU without AttributeError.
        rr.clear_reranker_cache()
        fake_torch_no_mps = ModuleType('torch')
        fake_torch_no_mps.backends = SimpleNamespace()  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, 'torch', fake_torch_no_mps)
        st_res2 = rr.rerank_candidates('river', semantic_only, reranker='cross-encoder')
        assert [h.passage_id for h in st_res2.hits] == ['s_second', 's_first']
        assert st_init_calls[-1][1]['device'] == 'cpu'
        assert st_init_calls[-1][1]['local_files_only'] is True
    finally:
        rr.clear_reranker_cache()


def test_hybrid_search_preserves_match_honesty_even_when_semantic_reranked_first(tmp_path, monkeypatch):
    lib, passages, _ = _synthetic_benchmark_library(tmp_path, monkeypatch)
    lament_id = passages['Rhythms of communal lament']['id']
    water_id = passages['Water and communal memory']['id']

    # Custom reranker that deliberately puts a semantic-only passage at score 100.0 (rerank #1)
    # and the exact gold passage highest among direct matches.
    class PromoteSemanticOnlyReranker:
        name = 'promote_semantic'
        model = 'test-promote-v1'
        local_only = True

        def score(self, query, cands):
            scores = []
            for c in cands:
                if c.exact_rank is None and c.semantic_rank is not None:
                    scores.append(100.0)
                elif c.passage_id == water_id:
                    scores.append(5.0)
                else:
                    scores.append(1.0)
            return scores

    res = lib.search(
        'copper birds beside the river',
        hybrid=True,
        rerank=True,
        reranker=PromoteSemanticOnlyReranker(),
    )
    assert res['hybrid']['enabled'] is True
    assert res['hybrid']['rerank']['enabled'] is True
    assert res['hybrid']['rerank']['backend'] == 'promote_semantic'
    assert res['hybrid']['rerank']['latency_ms'] >= 0.0

    # Top unified ranked_id IS a semantic/connection hit reranked to #1,
    # YET its match_kind MUST remain 'connection' and NEVER appear in result['direct']!
    top_unified = res['hybrid']['ranked_ids'][0]
    assert top_unified['rerank_rank'] == 1
    assert top_unified['match_kind'] == 'connection'

    assert res['direct']
    assert all(hit['match_kind'] == 'direct' for hit in res['direct'])
    assert water_id in [hit['id'] for hit in res['direct']]
    assert all(hit['id'] != top_unified['id'] for hit in res['direct'])

    assert res['connections']
    assert all(hit['match_kind'] == 'connection' for hit in res['connections'])
    assert res['connections'][0]['id'] == top_unified['id']
    assert res['connections'][0]['fusion']['rerank_rank'] == 1
    assert 'not a direct text match' in res['connections'][0]['reason'].lower()

    # Purely conceptual query with zero exact matches: direct MUST be empty + holdings_gap set!
    conceptual = lib.search('bereavement and mourning', hybrid=True, rerank=True, reranker='lexical')
    assert conceptual['direct'] == []
    assert conceptual['holdings_gap'] is not None
    assert conceptual['connections']
    assert conceptual['connections'][0]['id'] == lament_id
    assert conceptual['connections'][0]['match_kind'] == 'connection'
    assert conceptual['connections'][0]['fusion']['exact_rank'] is None
    assert conceptual['connections'][0]['fusion']['semantic_rank'] == 1


def test_exact_flag_stays_wholly_local_even_when_hybrid_config_enabled(tmp_path, monkeypatch):
    lib, _, _ = _synthetic_benchmark_library(tmp_path, monkeypatch)
    hybrid.configure_hybrid(lib, enabled=True, rerank=True, reranker='lexical')

    # Block semantic search completely; --exact MUST never call it or OpenAI!
    monkeypatch.setattr(provider, 'embed_openai', lambda *a, **kw: pytest.fail('OpenAI called in --exact mode'))
    monkeypatch.setattr(sem, 'search', lambda *a, **kw: pytest.fail('Semantic search called in --exact mode'))

    res = lib.search('copper birds beside the river', engine='exact', hybrid=True, rerank=True)
    assert res['direct']
    assert res['hybrid']['fusion']['semantic_candidates'] == 0
    assert res['hybrid']['rerank']['enabled'] is True
    assert res['hybrid']['rerank']['latency_ms'] >= 0.0
    assert any('processed locally' in w.lower() for w in res['warnings'])
    assert any('skipped in exact-only mode' in w.lower() for w in res['warnings'])

    # CLI `--exact --hybrid --rerank` also stays wholly local and supports `--with-context`.
    cli_res = cli_run(parser().parse_args([
        '--root', str(lib.root), 'search', 'copper birds beside the river',
        '--exact', '--hybrid', '--rerank', '--reranker', 'lexical', '--with-context', '--json',
    ]))
    assert cli_res['direct']
    assert cli_res['direct'][0]['context']['passage']
    assert cli_res['hybrid']['fusion']['semantic_candidates'] == 0


def test_web_search_contract_and_filters_with_hybrid_rerank(tmp_path, monkeypatch):
    lib, passages, _ = _synthetic_benchmark_library(tmp_path, monkeypatch)
    # Pre-warm query cache then forbid OpenAI calls.
    sem.search(lib, 'copper birds beside the river')
    monkeypatch.setattr(provider, 'embed_openai', lambda *a, **kw: pytest.fail('Uncached OpenAI called'))

    with TestClient(create_app(lib, enable_intake_worker=False), base_url=ORIGIN) as client:
        csrf = client.get('/api/ui/bootstrap').json()['csrf']
        headers = {'Origin': ORIGIN, 'X-CSRF-Token': csrf}

        # Invalid hybrid/rerank/reranker fields fail fast with 400.
        for bad in ({'hybrid': 'maybe'}, {'rerank': '1'}, {'reranker': 'bogus'}):
            resp = client.post('/api/ui/search', json={'fields': {'q': 'copper birds', **bad}}, headers=headers)
            assert resp.status_code == 400

        # Explicit opt-in POST /api/ui/search returns validated SearchPage with fusion provenance.
        ok = client.post(
            '/api/ui/search',
            json={'fields': {'q': 'copper birds beside the river', 'hybrid': 'true', 'rerank': 'true', 'reranker': 'lexical', 'book': 'River Voices'}},
            headers=headers,
        )
        assert ok.status_code == 200, ok.text
        payload = ok.json()
        PAGE_ADAPTER.validate_python(payload)
        result = payload['data']['result']
        assert result['hybrid']['enabled'] is True
        assert result['hybrid']['rerank']['backend'] == 'lexical'
        assert result['direct']
        assert all(hit['title'] == 'River Voices' for hit in [*result['direct'], *result['connections']])
        assert result['direct'][0]['match_kind'] == 'direct'
        assert result['direct'][0]['fusion']['rerank_rank'] == 1

        # GET /api/search stays strictly exact-only.
        monkeypatch.setattr(sem, 'search', lambda *a, **kw: pytest.fail('GET /api/search invoked semantic'))
        legacy = client.get('/api/search', params={'q': 'copper birds'})
        assert legacy.status_code == 200
        assert legacy.json()['direct']


def test_eval_harness_compares_openai_only_vs_hybrid_and_hybrid_rerank_end_to_end(tmp_path, monkeypatch):
    lib, passages, _ = _synthetic_benchmark_library(tmp_path, monkeypatch)

    p_river = passages['Water and communal memory']['id']
    p_matt = passages['Matthew 5:3-12']['id']
    p_liturgy = passages['Liturgy and shared attention']['id']
    p_embodied = passages['Embodied practice']['id']
    p_lament = passages['Rhythms of communal lament']['id']
    p_julian = passages['Julian of Norwich']['id']
    p_water_sec = passages['Water and communal memory']['section_id']

    golden_queries = [
        ('copper birds beside the river', 'direct', [p_river]),
        ('Matthew 5:3-12 Beatitudes', 'scripture', [p_matt]),
        ('how does liturgy shape shared attention', 'conceptual', [p_liturgy, p_embodied]),
        ('Julian of Norwich hazelnut creation', 'entity', [p_julian]),
        ('bereavement and mourning', 'connection', [p_lament]),
        ('quantum horticulture in medieval Spain', 'no_support', []),
    ]
    for qtext, qtype, rel in golden_queries:
        # Warm semantic query cache using the fake OpenAI embedder first.
        sem.search(lib, qtext, limit=20)
        ev.add_query(lib, qtext, query_type=qtype, relevant_passage_ids=rel, status='approved', populate_candidates=False)

    # Also test section-only deduplicated nDCG/Recall bounds (must stay <= 1.0 even with multiple hits in one section).
    rec, ndcg = ev._recall_and_ndcg([p_water_sec, p_water_sec], {p_water_sec}, (1, 3))
    assert rec['3'] == pytest.approx(1.0)
    assert ndcg['3'] == pytest.approx(1.0)

    # Multi-relevant exact math check (G=2 at ranks 1 and 3).
    rec2, ndcg2 = ev._recall_and_ndcg(['a', 'x', 'b'], {'a', 'b'}, (1, 3))
    assert rec2['1'] == pytest.approx(0.5)
    assert rec2['3'] == pytest.approx(1.0)
    assert ndcg2['1'] == pytest.approx(1.0)
    expected_ndcg3 = (1.0 + 1.0 / math.log2(4)) / (1.0 + 1.0 / math.log2(3))
    assert ndcg2['3'] == pytest.approx(expected_ndcg3, abs=1e-5)

    # Now forbid ALL paid OpenAI calls during evaluation (cached-only!).
    monkeypatch.setattr(provider, 'embed_openai', lambda *a, **kw: pytest.fail('Paid OpenAI called during cached-only eval'))

    report = ev.evaluate_golden_set(
        lib,
        engines=['semantic', 'hybrid', 'hybrid_rerank'],
        ks=(1, 3, 5, 10),
        reranker='lexical',
        resamples=200,
        seed=42,
        save=True,
    )
    assert report['paid_requests_made'] == 0
    assert report['config']['engines'] == ['semantic', 'hybrid', 'hybrid_rerank']
    assert report['config']['reranker'] == 'lexical'

    sem_eng = report['engines']['semantic']
    hyb_eng = report['engines']['hybrid']
    rr_eng = report['engines']['hybrid_rerank']

    # All 5 answerable queries evaluated cleanly across all 3 engines.
    assert sem_eng['overall']['evaluated_queries'] == 5
    assert hyb_eng['overall']['evaluated_queries'] == 5
    assert rr_eng['overall']['evaluated_queries'] == 5

    # On this synthetic benchmark with near-neighbor dense distractors, both hybrid and hybrid_rerank
    # improve strongly over OpenAI-only on post-selection results (direct + connections).
    assert hyb_eng['overall']['mrr']['mean'] > sem_eng['overall']['mrr']['mean']
    assert rr_eng['overall']['mrr']['mean'] >= hyb_eng['overall']['mrr']['mean']
    assert rr_eng['overall']['mrr']['mean'] > sem_eng['overall']['mrr']['mean']
    assert rr_eng['overall']['hit_at']['1']['mean'] > sem_eng['overall']['hit_at']['1']['mean']
    assert rr_eng['overall']['ndcg_at']['10']['mean'] > sem_eng['overall']['ndcg_at']['10']['mean']
    assert rr_eng['overall']['recall_at']['5']['mean'] >= sem_eng['overall']['recall_at']['5']['mean']

    # Reranking latency is measured and reported for hybrid_rerank (and not for non-reranked engines).
    assert sem_eng['overall']['rerank_latency_ms']['measured_queries'] == 0
    assert hyb_eng['overall']['rerank_latency_ms']['measured_queries'] == 0
    assert rr_eng['overall']['rerank_latency_ms']['measured_queries'] == 5
    assert rr_eng['rerank_latency_ms']['measured_queries'] == 6  # 5 answerable + 1 no_support
    assert rr_eng['overall']['rerank_latency_ms']['p50'] >= 0.0
    assert rr_eng['overall']['rerank_latency_ms']['p95'] >= rr_eng['overall']['rerank_latency_ms']['p50']
    assert hyb_eng['overall']['fusion_latency_ms']['measured_queries'] == 5

    # No-support abstention: hybrid_rerank honestly abstains (direct_count == 0); semantic-only does not!
    assert rr_eng['no_support']['abstain_rate']['mean'] == pytest.approx(1.0)
    assert sem_eng['no_support']['abstain_rate']['mean'] == pytest.approx(0.0)

    # Match honesty preserved in details: conceptual semantic-only query has match_kind == 'connection'.
    conn_detail = next(
        d for d in report['details']
        if d['engine'] == 'hybrid_rerank' and d['query_type'] == 'connection'
    )
    assert conn_detail['top_passage_ids'][0] == p_lament
    assert conn_detail['top_match_kinds'][0] == 'connection'
    assert conn_detail['direct_count'] == 0
    assert conn_detail['rerank_ms'] is not None

    # Paired comparisons (candidate vs OpenAI-only reference) include MRR, Recall, nDCG, latency, and rank deltas.
    comp_rr = next(c for c in report['comparisons'] if c['candidate_engine'] == 'hybrid_rerank')
    assert comp_rr['reference_engine'] == 'semantic'
    assert comp_rr['mrr_delta']['mean'] > 0
    assert comp_rr['ndcg_at_delta']['10']['mean'] > 0
    assert comp_rr['rank_deltas']['improved'] >= 2
    assert comp_rr['rank_deltas']['worsened'] == 0
    assert comp_rr['latency_delta_ms']['measured_queries'] == 5
    # Privacy boundary: no private query text leaks into comparisons.
    assert 'copper birds' not in str(comp_rr)

    # CLI eval run + format_report_text show nDCG, rerank latency, and rank deltas.
    rendered = evaluation_cli.format_report_text(report)
    assert 'hybrid_rerank' in rendered
    assert 'nDCG@10=' in rendered
    assert 'rerank p50' in rendered
    assert 'ranks improved=' in rendered

    cli_eval = cli_run(parser().parse_args([
        '--root', str(lib.root), 'eval', 'run',
        '--engine', 'semantic', '--engine', 'hybrid_rerank',
        '--reranker', 'lexical', '--resamples', '50', '--no-save', '--json',
    ]))
    assert cli_eval['paid_requests_made'] == 0
    assert set(cli_eval['engines']) == {'semantic', 'hybrid_rerank'}

    # Fail-closed check: uncached query in hybrid_rerank marks row as 'uncached' with 0 paid calls.
    ev.add_query(lib, 'brand new uncached copper question', query_type='direct', relevant_passage_ids=[p_river], status='approved', populate_candidates=False)
    uncached_rep = ev.evaluate_golden_set(lib, engines=['hybrid_rerank'], resamples=20, save=False)
    assert uncached_rep['paid_requests_made'] == 0
    assert uncached_rep['engines']['hybrid_rerank']['overall']['uncached_queries'] == 1

    # Disabled semantic index fails closed (status='error', never silently scores exact-only as hybrid!).
    sem.disable_engine(lib)
    disabled_rep = ev.evaluate_golden_set(lib, engines=['hybrid', 'hybrid_rerank'], resamples=20, save=False)
    assert disabled_rep['engines']['hybrid']['overall']['evaluated_queries'] == 0
    assert disabled_rep['engines']['hybrid']['overall']['errored_queries'] == 6
    assert disabled_rep['engines']['hybrid_rerank']['overall']['evaluated_queries'] == 0
    assert disabled_rep['engines']['hybrid_rerank']['overall']['errored_queries'] == 6


def test_adversarial_edge_cases_numpy_scores_disable_cascade_and_no_support_rerank_latency(tmp_path):
    # 1. Custom LocalReranker returning NumPy float32 array scores must validate cleanly.
    class NumpyFloat32Reranker:
        name = 'np_float32'
        model = 'np-f32-v1'
        local_only = True

        def score(self, query, cands):
            return np.asarray([0.2, 0.9], dtype=np.float32)[:len(cands)]

    cands = [
        rr.RerankCandidate(passage_id='a', text='first'),
        rr.RerankCandidate(passage_id='b', text='second'),
    ]
    np_res = rr.rerank_candidates('query', cands, reranker=NumpyFloat32Reranker())
    assert [h.passage_id for h in np_res.hits] == ['b', 'a']

    # 2. Disabling hybrid via configure_hybrid(enabled=False) automatically disables rerank unless explicitly kept.
    root = tmp_path / 'edge-books'
    src = docx(root / 'Book' / 'Book.docx', [('Heading1', 'Ch 1'), 'Copper birds gather by the river.'])
    lib = seed(root, [{'title': 'Edge Book', 'author': 'A. Example', 'paths': [src]}])
    hybrid.configure_hybrid(lib, enabled=True, rerank=True)
    after_disable = hybrid.configure_hybrid(lib, enabled=False)
    assert after_disable['enabled'] is False
    assert after_disable['rerank'] is False

    # 3. Invalid reranker name fails fast in Library.search even when rerank=False.
    with pytest.raises(ValueError, match='Unknown local reranker'):
        lib.search('copper birds', hybrid=True, rerank=False, reranker='nonexistent')

    # 4. format_report_text falls back to engine-level rerank_latency_ms on no_support-only reports.
    no_support_report = {
        'report_id': 'eval_nosupport_00000001',
        'query_count': 1,
        'answerable_query_count': 0,
        'no_support_query_count': 1,
        'paid_requests_made': 0,
        'config': {'ks': [1, 3, 5, 10]},
        'engines': {
            'hybrid_rerank': {
                'overall': {
                    'answerable_queries': 0,
                    'evaluated_queries': 0,
                    'mrr': {'mean': None, 'ci_low': None, 'ci_high': None},
                    'hit_at': {},
                    'latency_ms': {'median': None, 'p95': None},
                    'rerank_latency_ms': {'mean': None, 'median': None, 'p50': None, 'p95': None, 'measured_queries': 0},
                },
                'rerank_latency_ms': {'mean': 0.55, 'median': 0.55, 'p50': 0.55, 'p95': 0.55, 'measured_queries': 1},
                'by_query_type': {},
            },
        },
        'comparisons': [],
        'warnings': [],
    }
    text_out = evaluation_cli.format_report_text(no_support_report)
    assert 'rerank p50 0.55 ms, p95 0.55 ms' in text_out


def test_baseline_isolation_flag_cascades_path_and_phrase_boundaries(tmp_path, monkeypatch):
    lib, passages, _ = _synthetic_benchmark_library(tmp_path, monkeypatch)
    p_river = passages['Water and communal memory']['id']
    sem.search(lib, 'copper birds beside the river', limit=20)
    ev.add_query(
        lib,
        'copper birds beside the river',
        query_type='direct',
        relevant_passage_ids=[p_river],
        status='approved',
        populate_candidates=False,
    )

    # Eval baselines (`exact`, `combined`) and `pool_local_candidates` must NOT be contaminated
    # when `config.json['hybrid_search']` is enabled.
    hybrid.configure_hybrid(lib, enabled=True, rerank=True, reranker='lexical')
    orig_fuse = hybrid.fuse_and_rerank
    monkeypatch.setattr(hybrid, 'fuse_and_rerank', lambda *a, **kw: pytest.fail('Baseline called fuse_and_rerank'))
    monkeypatch.setattr(provider, 'embed_openai', lambda *a, **kw: pytest.fail('Paid OpenAI called'))

    pooled = ev.pool_local_candidates(lib, 'copper birds beside the river', limit=5)
    assert pooled
    baseline_rep = ev.evaluate_golden_set(lib, engines=['exact', 'combined'], resamples=20, save=False)
    assert baseline_rep['engines']['exact']['overall']['evaluated_queries'] == 1
    assert baseline_rep['engines']['combined']['overall']['evaluated_queries'] == 1
    assert baseline_rep['paid_requests_made'] == 0
    # Plain `engine='exact'` without explicit hybrid/rerank also stays pure exact search.
    pure_exact = lib.search('copper birds beside the river', engine='exact')
    assert 'hybrid' not in pure_exact
    monkeypatch.setattr(hybrid, 'fuse_and_rerank', orig_fuse)

    # `hybrid=False` cascades rerank off; contradictory `{enabled: False, rerank: True}` rejected.
    disabled_call = lib.search('copper birds beside the river', hybrid=False)
    assert 'hybrid' not in disabled_call
    cli_no_hybrid = cli_run(parser().parse_args([
        '--root', str(lib.root), 'search', 'copper birds beside the river', '--no-hybrid', '--json',
    ]))
    assert 'hybrid' not in cli_no_hybrid

    with pytest.raises(ValueError, match='hybrid=False'):
        lib.search('copper birds beside the river', hybrid=False, rerank=True)
    with pytest.raises(ValueError, match='Enable hybrid search'):
        hybrid.configure_hybrid(lib, enabled=False, rerank=True)
    hybrid.configure_hybrid(lib, enabled=False)
    with pytest.raises(ValueError, match='Enable hybrid search'):
        hybrid.configure_hybrid(lib, rerank=True)

    # Explicit `rerank=True` with `hybrid=None` turns on coherent hybrid+rerank (no contradictory hybrid_fusion=False).
    rerank_only = lib.search('copper birds beside the river', rerank=True)
    assert rerank_only['hybrid']['enabled'] is True
    assert rerank_only['hybrid']['hybrid_fusion'] is True
    assert rerank_only['hybrid']['rerank']['enabled'] is True

    # Web POST /api/ui/search rejects contradictory hybrid=false + rerank=true and disables hybrid on hybrid=false.
    hybrid.configure_hybrid(lib, enabled=True, rerank=True, reranker='lexical')
    with TestClient(create_app(lib, enable_intake_worker=False), base_url=ORIGIN) as client:
        csrf = client.get('/api/ui/bootstrap').json()['csrf']
        headers = {'Origin': ORIGIN, 'X-CSRF-Token': csrf}
        bad_combo = client.post(
            '/api/ui/search',
            json={'fields': {'q': 'copper birds beside the river', 'hybrid': 'false', 'rerank': 'true'}},
            headers=headers,
        )
        assert bad_combo.status_code == 400
        off_res = client.post(
            '/api/ui/search',
            json={'fields': {'q': 'copper birds beside the river', 'hybrid': 'false'}},
            headers=headers,
        )
        assert off_res.status_code == 200
        assert off_res.json()['data']['result']['hybrid'] is None

    # Corrupt persisted config `{enabled: False, rerank: True}` is rejected by hybrid_settings.
    cfg_path = lib.state / 'config.json'
    raw_cfg = public_config.read_settings(lib.state)
    raw_cfg['hybrid_search'] = {'enabled': False, 'rerank': True, 'reranker': 'lexical', 'rrf_k': 60, 'rerank_top_n': 25}
    from book_library.storage import atomic_json
    atomic_json(cfg_path, raw_cfg)
    with pytest.raises(ValueError, match='while hybrid search is disabled'):
        hybrid.hybrid_settings(lib.state)
    raw_cfg['hybrid_search'] = {'enabled': False, 'rerank': False, 'reranker': 'fastembed', 'rrf_k': 60, 'rerank_top_n': 25}
    atomic_json(cfg_path, raw_cfg)

    # `evaluate_golden_set(reranker=None, reranker_model=...)` resolves configured reranker consistently.
    rep_cfg_rr = ev.evaluate_golden_set(
        lib,
        engines=['exact'],
        reranker=None,
        reranker_model='Xenova/ms-marco-MiniLM-L-6-v2',
        resamples=20,
        save=False,
    )
    assert rep_cfg_rr['config']['reranker'] == 'fastembed'

    # Negative or zero `connections` in hybrid mode returns 0 connections (never 1).
    neg_conn = lib.search('copper birds beside the river', hybrid=True, rerank=False, connections=-1)
    assert neg_conn['connections'] == []
    zero_conn = lib.search('copper birds beside the river', hybrid=True, rerank=False, connections=0)
    assert zero_conn['connections'] == []

    # `_validate_model_name` & `LexicalLocalReranker` reject path traversal and absolute paths.
    for bad_model in ('../../etc/passwd', '/etc/passwd', '..', '.', 'org/..', 'org/model..evil', 'a/b/c', './local', 'org\\model', 'org/'):
        with pytest.raises(ValueError):
            rr._validate_model_name(bad_model)
        with pytest.raises(ValueError):
            rr.LexicalLocalReranker(model=bad_model)
    assert rr._validate_model_name('Xenova/ms-marco-MiniLM-L-6-v2') == 'Xenova/ms-marco-MiniLM-L-6-v2'
    assert rr._validate_model_name('BAAI/bge-reranker-v2-m3') == 'BAAI/bge-reranker-v2-m3'

    # `LexicalLocalReranker` phrase and heading bonuses enforce whole-token boundaries.
    lex = rr.LexicalLocalReranker()
    false_phrase = lex.score('"car art"', [
        rr.RerankCandidate(passage_id='false', text='Scar artist paints quietly.'),
        rr.RerankCandidate(passage_id='none', text='Quiet evening sky.'),
    ])
    assert false_phrase == [0.0, 0.0]
    false_unquoted = lex.score('car art', [
        rr.RerankCandidate(passage_id='false', text='Scar artist paints quietly.'),
        rr.RerankCandidate(passage_id='none', text='Quiet evening sky.'),
    ])
    assert false_unquoted == [0.0, 0.0]
    false_heading = lex.score('art', [
        rr.RerankCandidate(passage_id='false', heading='Artist notes', text='Quiet evening sky.'),
        rr.RerankCandidate(passage_id='none', heading='Notes', text='Quiet evening sky.'),
    ])
    assert false_heading == [0.0, 0.0]
    true_phrase = lex.score('"car art"', [
        rr.RerankCandidate(passage_id='true', text='A car art exhibit opened today.'),
        rr.RerankCandidate(passage_id='none', text='Quiet evening sky.'),
    ])
    assert true_phrase[0] > true_phrase[1]


def test_offline_neural_reranker_defaults_and_colon_model_rejection(tmp_path, monkeypatch):
    # Optional neural rerankers default to local_files_only=True and convert offline OSError -> ValueError / HTTP 400.
    assert rr.FastEmbedCrossEncoderReranker().local_files_only is True
    assert rr.SentenceTransformersCrossEncoderReranker().local_files_only is True

    class OfflineTextCrossEncoder:
        def __init__(self, **kwargs):
            assert kwargs.get('local_files_only') is True
            raise OSError('LocalEntryNotFoundError: model not in local cache')

    class OfflineCrossEncoder:
        def __init__(self, model_name, **kwargs):
            assert kwargs.get('local_files_only') is True
            assert kwargs.get('trust_remote_code') is False
            raise OSError('LocalEntryNotFoundError: model not in local cache')

    fe_mod = ModuleType('fastembed')
    fe_rerank = ModuleType('fastembed.rerank')
    fe_ce = ModuleType('fastembed.rerank.cross_encoder')
    fe_ce.TextCrossEncoder = OfflineTextCrossEncoder  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, 'fastembed', fe_mod)
    monkeypatch.setitem(sys.modules, 'fastembed.rerank', fe_rerank)
    monkeypatch.setitem(sys.modules, 'fastembed.rerank.cross_encoder', fe_ce)

    fake_torch = ModuleType('torch')
    fake_torch.backends = SimpleNamespace()  # also verifies missing mps attribute
    fake_st = ModuleType('sentence_transformers')
    fake_st.CrossEncoder = OfflineCrossEncoder  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, 'torch', fake_torch)
    monkeypatch.setitem(sys.modules, 'sentence_transformers', fake_st)

    rr.clear_reranker_cache()
    try:
        cands = [rr.RerankCandidate(passage_id='p1', text='Copper birds gather beside the river.')]
        with pytest.raises(ValueError, match='not available locally.*fastembed.*lexical'):
            rr.rerank_candidates('copper birds', cands, reranker='fastembed')
        with pytest.raises(ValueError, match='not available locally.*cross-encoder.*lexical'):
            rr.rerank_candidates('copper birds', cands, reranker='cross-encoder')

        # Web POST /api/ui/search returns HTTP 400 (never 500) when local model files are missing.
        root = tmp_path / 'offline-books'
        src = docx(root / 'Book' / 'Book.docx', [('Heading1', 'Ch 1'), 'Copper birds gather beside the river.'])
        lib = seed(root, [{'title': 'Offline Book', 'author': 'A. Example', 'paths': [src]}])
        with TestClient(create_app(lib, enable_intake_worker=False), base_url=ORIGIN) as client:
            csrf = client.get('/api/ui/bootstrap').json()['csrf']
            headers = {'Origin': ORIGIN, 'X-CSRF-Token': csrf}
            for backend in ('fastembed', 'cross-encoder'):
                resp = client.post(
                    '/api/ui/search',
                    json={'fields': {'q': 'copper birds', 'hybrid': 'true', 'rerank': 'true', 'reranker': backend}},
                    headers=headers,
                )
                assert resp.status_code == 400, f'Expected 400 for offline {backend}, got {resp.status_code}'
    finally:
        rr.clear_reranker_cache()

    # Colon / drive-letter / scheme-like paths rejected by _validate_model_name.
    for bad_colon in ('C:/Windows', 'C:foo', 'file:passwd', 'http:/evil', 'org/model:latest'):
        with pytest.raises(ValueError):
            rr._validate_model_name(bad_colon)
        with pytest.raises(ValueError):
            rr.LexicalLocalReranker(model=bad_colon)


def test_config_validation_model_isolation_exact_cascades_and_uncached_shortcircuit(tmp_path, monkeypatch):
    lib, passages, _ = _synthetic_benchmark_library(tmp_path, monkeypatch)
    p_river = passages['Water and communal memory']['id']
    cfg_path = lib.state / 'config.json'

    # Explicit JSON `null` and non-string / lone-surrogate `updated_at` fail closed.
    raw_cfg = public_config.read_settings(lib.state)
    saved_backup = dict(raw_cfg)
    try:
        cfg_path.write_text('{"hybrid_search": null}', encoding='utf-8')
        with pytest.raises(ValueError, match='JSON object'):
            hybrid.hybrid_settings(lib.state)

        cfg_path.write_text(
            '{"hybrid_search": {"enabled": false, "rerank": false, "reranker": "lexical", "rrf_k": 60, "rerank_top_n": 25, "updated_at": ["bad"]}}',
            encoding='utf-8',
        )
        with pytest.raises(ValueError, match='updated_at'):
            hybrid.hybrid_settings(lib.state)

        cfg_path.write_text(
            '{"hybrid_search": {"enabled": false, "rerank": false, "reranker": "lexical", "rrf_k": 60, "rerank_top_n": 25, "updated_at": "\\ud800"}}',
            encoding='utf-8',
        )
        with pytest.raises(ValueError, match='surrogate|UTF-8'):
            hybrid.hybrid_settings(lib.state)
        with pytest.raises(ValueError, match='UTF-8'):
            hybrid._parse_hybrid_settings({'hybrid_search': {'enabled': False, 'rerank': False, 'updated_at': '\ud800'}})
    finally:
        from book_library.storage import atomic_json
        atomic_json(cfg_path, saved_backup)

    # Pre-warm query cache then forbid paid OpenAI calls.
    sem.search(lib, 'copper birds beside the river', limit=20)
    monkeypatch.setattr(provider, 'embed_openai', lambda *a, **kw: pytest.fail('Paid OpenAI called'))

    # Switching reranker clears incompatible configured reranker_model and never leaks across backends.
    hybrid.configure_hybrid(
        lib,
        enabled=True,
        rerank=True,
        reranker='fastembed',
        reranker_model='Xenova/ms-marco-MiniLM-L-6-v2',
    )
    # Overriding reranker in search does NOT leak FastEmbed's model into lexical!
    lex_override = lib.search('copper birds beside the river', hybrid=True, rerank=True, reranker='lexical')
    assert lex_override['hybrid']['rerank']['backend'] == 'lexical'
    assert lex_override['hybrid']['rerank']['model'] == 'lexical-bm25-proximity-v1'

    # Switching configured reranker in configure_hybrid resets reranker_model to None when not explicitly supplied.
    switched = hybrid.configure_hybrid(lib, enabled=True, rerank=True, reranker='cross-encoder')
    assert switched['reranker'] == 'cross-encoder'
    assert switched['reranker_model'] is None

    # Reverse direction: configured lexical custom model must NOT pass into fastembed in search or eval run.
    hybrid.configure_hybrid(lib, enabled=True, rerank=True, reranker='lexical', reranker_model='custom-lex-v2')
    captured_fe_models: list[str] = []

    class CaptureFastEmbed:
        def __init__(self, **kwargs):
            captured_fe_models.append(kwargs['model_name'])

        def rerank(self, query, documents):
            return [1.0 / (idx + 1) for idx, _ in enumerate(documents)]

    fe_mod = ModuleType('fastembed')
    fe_rerank = ModuleType('fastembed.rerank')
    fe_ce = ModuleType('fastembed.rerank.cross_encoder')
    fe_ce.TextCrossEncoder = CaptureFastEmbed  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, 'fastembed', fe_mod)
    monkeypatch.setitem(sys.modules, 'fastembed.rerank', fe_rerank)
    monkeypatch.setitem(sys.modules, 'fastembed.rerank.cross_encoder', fe_ce)
    rr.clear_reranker_cache()
    try:
        fe_override = lib.search('copper birds beside the river', hybrid=True, rerank=True, reranker='fastembed')
        assert fe_override['hybrid']['rerank']['backend'] == 'fastembed'
        assert fe_override['hybrid']['rerank']['model'] == rr.DEFAULT_FASTEMBED_MODEL
        assert captured_fe_models == [rr.DEFAULT_FASTEMBED_MODEL]

        # Same isolation inside evaluate_golden_set when config has a lexical custom model and eval overrides reranker.
        ev.add_query(
            lib,
            'copper birds beside the river',
            query_type='direct',
            relevant_passage_ids=[p_river],
            status='pending',
            populate_candidates=False,
        )
        rr.clear_reranker_cache()
        fe_eval = ev.evaluate_golden_set(
            lib,
            engines=['hybrid_rerank'],
            statuses=('pending',),
            reranker='fastembed',
            resamples=20,
            save=False,
        )
        assert fe_eval['engines']['hybrid_rerank']['overall']['evaluated_queries'] == 1
        assert fe_eval['engines']['hybrid_rerank']['metadata']['reranker'] == 'fastembed'
        assert fe_eval['engines']['hybrid_rerank']['metadata']['reranker_model'] == rr.DEFAULT_FASTEMBED_MODEL
        assert captured_fe_models == [rr.DEFAULT_FASTEMBED_MODEL, rr.DEFAULT_FASTEMBED_MODEL]
    finally:
        rr.clear_reranker_cache()

    # engine='exact' flag cascades, skip warning, hybrid_fusion=False, and punctuation-only metadata.
    hybrid.configure_hybrid(lib, enabled=True, rerank=True, reranker='lexical')
    orig_sem_search = sem.search
    monkeypatch.setattr(sem, 'search', lambda *a, **kw: pytest.fail('Semantic search called in exact mode'))

    # `--exact --no-rerank` must NOT inherit hybrid_cfg['enabled']=True!
    exact_no_rerank = lib.search('copper birds beside the river', engine='exact', rerank=False)
    assert 'hybrid' not in exact_no_rerank
    assert exact_no_rerank['direct']

    # `--exact --rerank` skips semantic search, emits skip warning, and sets hybrid_fusion=False.
    exact_rerank = lib.search('copper birds beside the river', engine='exact', rerank=True)
    assert exact_rerank['hybrid']['enabled'] is True
    assert exact_rerank['hybrid']['hybrid_fusion'] is False
    assert exact_rerank['hybrid']['rerank']['enabled'] is True
    assert exact_rerank['hybrid']['fusion']['semantic_candidates'] == 0
    assert any('skipped in exact-only mode' in w.lower() for w in exact_rerank['warnings'])

    # `--exact --hybrid --rerank` also reports hybrid_fusion=False.
    exact_hybrid = lib.search('copper birds beside the river', engine='exact', hybrid=True, rerank=True)
    assert exact_hybrid['hybrid']['hybrid_fusion'] is False
    assert any('skipped in exact-only mode' in w.lower() for w in exact_hybrid['warnings'])

    # Punctuation-only query with rerank=False must NOT leak backend/model metadata and never claims hybrid_fusion.
    punct_no_rerank = lib.search('???', hybrid=True, rerank=False, reranker='lexical')
    assert punct_no_rerank['hybrid']['hybrid_fusion'] is False
    assert punct_no_rerank['hybrid']['rerank']['enabled'] is False
    assert punct_no_rerank['hybrid']['rerank']['backend'] is None
    assert punct_no_rerank['hybrid']['rerank']['model'] is None
    assert punct_no_rerank['hybrid']['rerank']['latency_ms'] is None

    punct_exact_rerank = lib.search('???', engine='exact', rerank=True, reranker='lexical')
    assert punct_exact_rerank['hybrid']['hybrid_fusion'] is False
    assert punct_exact_rerank['hybrid']['rerank']['enabled'] is True
    assert punct_exact_rerank['hybrid']['rerank']['backend'] == 'lexical'

    monkeypatch.setattr(sem, 'search', orig_sem_search)

    # Uncached semantic query in cached-only hybrid_rerank eval short-circuits BEFORE reranker!
    ev.add_query(
        lib,
        'never cached maritime question',
        query_type='direct',
        relevant_passage_ids=[p_river],
        status='approved',
        populate_candidates=False,
    )

    class FailIfCalledReranker:
        name = 'fail_if_called'
        model = 'spy-v1'
        local_only = True

        def score(self, query, cands):
            pytest.fail('Reranker must never be invoked on an uncached semantic query!')

    # 1) Custom spy reranker proves score() is never called.
    uncached_spy = ev.evaluate_golden_set(
        lib,
        engines=['hybrid_rerank'],
        reranker=FailIfCalledReranker(),
        resamples=20,
        save=False,
    )
    assert uncached_spy['engines']['hybrid_rerank']['overall']['uncached_queries'] == 1
    assert uncached_spy['engines']['hybrid_rerank']['overall']['errored_queries'] == 0
    assert uncached_spy['paid_requests_made'] == 0

    # 2) Unavailable fastembed backend STILL reports uncached_queries=1, errored_queries=0 (never masks CachedQueryMissing!).
    real_import = builtins.__import__

    def block_fastembed(name, *args, **kwargs):
        if name.startswith('fastembed'):
            raise ImportError('no fastembed')
        return real_import(name, *args, **kwargs)

    monkeypatch.delitem(sys.modules, 'fastembed', raising=False)
    monkeypatch.delitem(sys.modules, 'fastembed.rerank', raising=False)
    monkeypatch.delitem(sys.modules, 'fastembed.rerank.cross_encoder', raising=False)
    monkeypatch.setattr(builtins, '__import__', block_fastembed)
    rr.clear_reranker_cache()
    try:
        uncached_fe = ev.evaluate_golden_set(
            lib,
            engines=['hybrid_rerank'],
            reranker='fastembed',
            resamples=20,
            save=False,
        )
        assert uncached_fe['engines']['hybrid_rerank']['overall']['uncached_queries'] == 1
        assert uncached_fe['engines']['hybrid_rerank']['overall']['errored_queries'] == 0
        assert uncached_fe['paid_requests_made'] == 0
    finally:
        monkeypatch.setattr(builtins, '__import__', real_import)


def test_rank_only_score_invariance_rrf_edge_cases_and_semantic_default_parity(tmp_path, monkeypatch):
    lib, passages, _ = _synthetic_benchmark_library(tmp_path, monkeypatch)
    # Pre-warm query cache, then forbid paid OpenAI calls.
    sem.search(lib, 'copper birds beside the river', limit=20)
    monkeypatch.setattr(provider, 'embed_openai', lambda *a, **kw: pytest.fail('Paid OpenAI called'))

    # Default-off parity on a semantic-enabled library (full dict equality).
    assert hybrid.hybrid_settings(lib.state)['enabled'] is False
    default_res = lib.search('copper birds beside the river')
    explicit_off = lib.search('copper birds beside the river', hybrid=False, rerank=False)
    assert default_res == explicit_off
    assert 'hybrid' not in default_res
    assert default_res['direct']
    assert default_res['connections']  # verifies semantic search ran on the default path
    assert all('fusion' not in h and 'match_kind' not in h for h in [*default_res['direct'], *default_res['connections']])

    # Raw semantic distance magnitude invariance in Library.search(..., hybrid=True).
    ordered_pids = [
        passages['River songs']['id'],
        passages['Copper lanterns in autumn']['id'],
        passages['Water and communal memory']['id'],
        passages['Rhythms of communal lament']['id'],
    ]
    fake_distances = [0.001, 0.002, 0.003, 0.004]
    monkeypatch.setattr(
        sem,
        'search',
        lambda _lib, _q, limit=60: [
            {'passage_id': pid, 'distance': dist}
            for pid, dist in zip(ordered_pids, fake_distances)
        ],
    )
    res_small = lib.search('copper birds beside the river', hybrid=True, rerank=False)
    res_small_rr = lib.search('copper birds beside the river', hybrid=True, rerank=True, reranker='lexical')

    # Rescale raw semantic distances dramatically while keeping identical rank order.
    fake_distances[:] = [0.991, 0.995, 0.998, 0.999]
    res_large = lib.search('copper birds beside the river', hybrid=True, rerank=False)
    res_large_rr = lib.search('copper birds beside the river', hybrid=True, rerank=True, reranker='lexical')

    assert res_small['hybrid']['ranked_ids'] == res_large['hybrid']['ranked_ids']
    assert [(h['id'], h['score'], h['fusion']) for h in res_small['direct']] == [
        (h['id'], h['score'], h['fusion']) for h in res_large['direct']
    ]
    assert [(h['id'], h['score'], h['fusion']) for h in res_small['connections']] == [
        (h['id'], h['score'], h['fusion']) for h in res_large['connections']
    ]
    assert res_small_rr['hybrid']['ranked_ids'] == res_large_rr['hybrid']['ranked_ids']

    # reciprocal_rank_fusion empty/single-sided lists, deterministic tie-breaking, and strict validation.
    empty_fused, empty_ms = hybrid.reciprocal_rank_fusion([], [], direct_ids=set())
    assert empty_fused == []
    assert empty_ms >= 0.0

    exact_only, _ = hybrid.reciprocal_rank_fusion(['e1', 'e2'], [], direct_ids={'e1'})
    assert [(c.passage_id, c.match_kind, c.sources) for c in exact_only] == [
        ('e1', 'direct', ('exact',)),
        ('e2', 'connection', ('exact_partial',)),
    ]

    sem_only, _ = hybrid.reciprocal_rank_fusion([], ['s1', 's2'], direct_ids={'s1'})
    assert [(c.passage_id, c.match_kind, c.sources) for c in sem_only] == [
        ('s1', 'connection', ('semantic',)),
        ('s2', 'connection', ('semantic',)),
    ]

    vocab_only, _ = hybrid.reciprocal_rank_fusion([], [], vocab_ids=['v1', 'v2'], direct_ids={'v1'})
    assert [(c.passage_id, c.match_kind, c.sources) for c in vocab_only] == [
        ('v1', 'connection', ('vocabulary',)),
        ('v2', 'connection', ('vocabulary',)),
    ]

    # Equal-RRF deterministic tie-breaking: exact #1 beats semantic #1 regardless of passage_id order.
    tied_cross, _ = hybrid.reciprocal_rank_fusion(['z_exact'], ['a_sem'], direct_ids={'z_exact'}, rrf_k=60)
    assert tied_cross[0].rrf_score == tied_cross[1].rrf_score
    assert [c.passage_id for c in tied_cross] == ['z_exact', 'a_sem']

    # Symmetric overlap tie: exact #1 + sem #2 vs exact #2 + sem #1 -> better exact_rank wins deterministically.
    tied_sym, _ = hybrid.reciprocal_rank_fusion(['p_z', 'p_a'], ['p_a', 'p_z'], direct_ids={'p_z', 'p_a'}, rrf_k=60)
    assert tied_sym[0].rrf_score == tied_sym[1].rrf_score
    assert [c.passage_id for c in tied_sym] == ['p_z', 'p_a']

    # Strict parameter validation for rrf_k and all 4 fusion weights.
    for bad_k in (True, False, -1, 0, 1001, 60.5):
        with pytest.raises(ValueError):
            hybrid.reciprocal_rank_fusion([], [], direct_ids=set(), rrf_k=bad_k)  # type: ignore[arg-type]
    for weight_name in ('exact_weight', 'partial_exact_weight', 'semantic_weight', 'vocab_weight'):
        for bad_w in (float('nan'), float('inf'), float('-inf'), -0.1, True, False):
            with pytest.raises(ValueError):
                hybrid.reciprocal_rank_fusion([], [], direct_ids=set(), **{weight_name: bad_w})  # type: ignore[arg-type]


def test_strict_io_fsync_dir_control_chars_response_coercion_and_paid_context_gate(tmp_path, monkeypatch, capsys):
    # 1. _coerce_response preserves valid fusion_ms/rerank_ms and rejects negative/NaN/bool values.
    ok_resp = ev._coerce_response(
        ev.RetrievalResponse(
            hits=[ev.RetrievalHit(passage_id='p1', match_kind='direct')],
            direct_count=1,
            latency_ms=4.2,
            fusion_ms=0.5,
            rerank_ms=1.25,
        ),
        top_k=5,
    )
    assert ok_resp.fusion_ms == pytest.approx(0.5)
    assert ok_resp.rerank_ms == pytest.approx(1.25)

    for bad_ms in (-0.1, float('nan'), float('inf'), True):
        with pytest.raises(ValueError, match='fusion_ms'):
            ev._coerce_response(ev.RetrievalResponse(hits=[], fusion_ms=bad_ms), top_k=5)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match='rerank_ms'):
            ev._coerce_response(ev.RetrievalResponse(hits=[], rerank_ms=bad_ms), top_k=5)  # type: ignore[arg-type]

    # 2. _fsync_dir propagates os.open errors (EIO/ELOOP) and non-unsupported os.fsync errors,
    # while ignoring only unsupported dir-fsync errnos (ENOTSUP/EOPNOTSUPP/EINVAL).
    real_open = os.open
    real_fsync = os.fsync
    open_called = False

    def fail_open_eloop(*a, **kw):
        nonlocal open_called
        open_called = True
        raise OSError(errno.ELOOP, 'symlink')

    monkeypatch.setattr(os, 'open', fail_open_eloop)
    with pytest.raises(OSError) as exc_open:
        hybrid._fsync_dir(tmp_path)
    assert open_called is True
    assert exc_open.value.errno == errno.ELOOP
    monkeypatch.setattr(os, 'open', real_open)

    eio_called = False

    def fail_fsync_eio(_fd):
        nonlocal eio_called
        eio_called = True
        raise OSError(errno.EIO, 'io error')

    monkeypatch.setattr(os, 'fsync', fail_fsync_eio)
    with pytest.raises(OSError) as exc_fsync:
        hybrid._fsync_dir(tmp_path)
    assert eio_called is True
    assert exc_fsync.value.errno == errno.EIO

    unsupported_errnos = list(dict.fromkeys(
        err for name in ('ENOTSUP', 'EOPNOTSUPP', 'EINVAL')
        if (err := getattr(errno, name, None)) is not None
    ))
    for unsup_errno in unsupported_errnos:
        unsup_called = False

        def fail_fsync_unsupported(_fd, *, _err=unsup_errno):
            nonlocal unsup_called
            unsup_called = True
            raise OSError(_err, 'unsupported')

        monkeypatch.setattr(os, 'fsync', fail_fsync_unsupported)
        hybrid._fsync_dir(tmp_path)  # must not raise
        assert unsup_called is True
    monkeypatch.setattr(os, 'fsync', real_fsync)

    # 3. configure_hybrid fsyncs lib.state (verified by (st_dev, st_ino)) and rejects symlinks/FIFOs/NaN/DEL.
    root = tmp_path / 'strict-io-books'
    src = docx(root / 'Book' / 'Book.docx', [('Heading1', 'Ch 1'), 'Copper birds gather by the river.'])
    lib = seed(root, [{'title': 'Strict Book', 'author': 'A. Example', 'paths': [src]}])
    state_stat = os.stat(lib.state)
    fsynced_inodes: list[tuple[int, int]] = []

    def spy_fsync(fd: int) -> None:
        st = os.fstat(fd)
        fsynced_inodes.append((st.st_dev, st.st_ino))
        real_fsync(fd)

    monkeypatch.setattr(os, 'fsync', spy_fsync)
    hybrid.configure_hybrid(lib, enabled=True, rerank=False)
    monkeypatch.setattr(os, 'fsync', real_fsync)
    assert (state_stat.st_dev, state_stat.st_ino) in fsynced_inodes

    cfg_path = lib.state / 'config.json'
    backup_bytes = cfg_path.read_bytes()
    try:
        # Reject JSON NaN constant.
        cfg_path.write_text('{"hybrid_search": {"enabled": false, "rerank": false, "rrf_k": NaN}}', encoding='utf-8')
        with pytest.raises(ValueError, match='non-finite'):
            hybrid.hybrid_settings(lib.state)

        # Reject DEL (\x7f) and CRLF control chars in updated_at.
        cfg_path.write_text(
            '{"hybrid_search": {"enabled": false, "rerank": false, "reranker": "lexical", "rrf_k": 60, "rerank_top_n": 25, "updated_at": "2026-12-03\\u007f"}}',
            encoding='utf-8',
        )
        with pytest.raises(ValueError, match='control characters'):
            hybrid.hybrid_settings(lib.state)

        # Reject symlinked config.json via O_NOFOLLOW.
        outside = tmp_path / 'outside.json'
        outside.write_text('{}', encoding='utf-8')
        cfg_path.unlink()
        cfg_path.symlink_to(outside)
        with pytest.raises(ValueError, match='ordinary file'):
            hybrid.hybrid_settings(lib.state)
        with pytest.raises(ValueError, match='ordinary file'):
            hybrid.configure_hybrid(lib, enabled=False)

        # Reject FIFO config.json without blocking (O_NONBLOCK + S_ISREG).
        cfg_path.unlink()
        os.mkfifo(cfg_path)
        with pytest.raises(ValueError, match='ordinary file'):
            hybrid.hybrid_settings(lib.state)
    finally:
        if cfg_path.exists() or cfg_path.is_symlink():
            cfg_path.unlink()
        cfg_path.write_bytes(backup_bytes)

    # Reject symlinked writer.lock before acquiring lock.
    lock_path = lib.state / 'writer.lock'
    lock_target = tmp_path / 'evil.lock'
    lock_target.write_text('', encoding='utf-8')
    if lock_path.exists() or lock_path.is_symlink():
        lock_path.unlink()
    lock_path.symlink_to(lock_target)
    try:
        with pytest.raises(ValueError, match='ordinary file'):
            hybrid.configure_hybrid(lib, enabled=False)
    finally:
        lock_path.unlink()

    # 4. Control chars / CRLF / DEL / lone surrogates / empty model string rejected across reranker backends.
    for bad_model in ('Xenova/model\r\n', 'Xenova/model\n', 'Xenova/model\x7f', 'Xenova/\ud800', ''):
        with pytest.raises(ValueError):
            rr._validate_model_name(bad_model)
        with pytest.raises(ValueError):
            rr.FastEmbedCrossEncoderReranker(model=bad_model)
        with pytest.raises(ValueError):
            rr.SentenceTransformersCrossEncoderReranker(model=bad_model)

    with pytest.raises(ValueError, match='UTF-8'):
        rr.rerank_candidates('query \ud800', [rr.RerankCandidate(passage_id='p1', text='hello')])

    # Custom instance still validates an explicitly passed invalid model argument.
    with pytest.raises(ValueError):
        rr.get_reranker(rr.LexicalLocalReranker(), model='../../etc/passwd')

    # Inference-time OSError inside optional neural rerankers maps to ValueError.
    class InferenceOfflineFastEmbed:
        def __init__(self, **kwargs):
            pass

        def rerank(self, query, documents):
            raise OSError('missing local tokenizer asset')

    class InferenceOfflineCrossEncoder:
        def __init__(self, model_name, **kwargs):
            pass

        def predict(self, pairs, show_progress_bar=False):
            raise OSError('missing local weights asset')

    fe_mod = ModuleType('fastembed')
    fe_rerank = ModuleType('fastembed.rerank')
    fe_ce = ModuleType('fastembed.rerank.cross_encoder')
    fe_ce.TextCrossEncoder = InferenceOfflineFastEmbed  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, 'fastembed', fe_mod)
    monkeypatch.setitem(sys.modules, 'fastembed.rerank', fe_rerank)
    monkeypatch.setitem(sys.modules, 'fastembed.rerank.cross_encoder', fe_ce)

    fake_torch = ModuleType('torch')
    fake_torch.backends = SimpleNamespace()  # type: ignore[attr-defined]
    fake_st = ModuleType('sentence_transformers')
    fake_st.CrossEncoder = InferenceOfflineCrossEncoder  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, 'torch', fake_torch)
    monkeypatch.setitem(sys.modules, 'sentence_transformers', fake_st)

    rr.clear_reranker_cache()
    try:
        sample_cands = [rr.RerankCandidate(passage_id='p1', text='Copper birds gather beside the river.')]
        with pytest.raises(ValueError, match='not available locally.*fastembed'):
            rr.rerank_candidates('copper birds', sample_cands, reranker='fastembed')
        with pytest.raises(ValueError, match='not available locally.*cross-encoder'):
            rr.rerank_candidates('copper birds', sample_cands, reranker='cross-encoder')
    finally:
        rr.clear_reranker_cache()

    # 5. _run_hybrid_search honors outer paid_queries_allowed(False) even if options['allow_paid']=True.
    bench_lib, _, _ = _synthetic_benchmark_library(tmp_path / 'paid-gate', monkeypatch)
    monkeypatch.setattr(provider, 'embed_openai', lambda *a, **kw: pytest.fail('Paid OpenAI called under paid_queries_allowed(False)'))
    with sem.paid_queries_allowed(False):
        with pytest.raises(sem.CachedQueryMissing):
            ev._run_hybrid_search(bench_lib, 'uncached paid gate test query', 5, {'allow_paid': True}, rerank=True)

    # 6. format_report_text handles partial latency objects (median present, p95 None) cleanly,
    # and CLI human search output labels exact-only rank fusion honestly and ignores hybrid=None.
    partial_rep = {
        'report_id': 'eval_partial_lat',
        'query_count': 1,
        'answerable_query_count': 1,
        'no_support_query_count': 0,
        'paid_requests_made': 0,
        'config': {'ks': [1, 5]},
        'engines': {
            'hybrid_rerank': {
                'overall': {
                    'answerable_queries': 1,
                    'evaluated_queries': 1,
                    'mrr': {'mean': 1.0, 'n': 1, 'resamples': 0},
                    'hit_at': {'1': {'mean': 1.0, 'n': 1, 'resamples': 0}},
                    'latency_ms': {'median': 3.5, 'p95': None},
                    'rerank_latency_ms': {'median': 0.25, 'p95': None},
                },
                'by_query_type': {},
            },
        },
        'comparisons': [],
        'warnings': [],
    }
    formatted = evaluation_cli.format_report_text(partial_rep)
    assert 'p50 3.5 ms (rerank p50 0.25 ms)' in formatted

    monkeypatch.setattr(
        sys,
        'argv',
        ['library', '--root', str(lib.root), 'search', 'copper birds', '--exact', '--rerank'],
    )
    cli_main()
    out = capsys.readouterr().out
    assert 'Exact-only rank fusion' in out
    assert 'local reranker lexical' in out

    # 7. hybrid_fusion stays False when semantic is unconfigured, fails over to exact-only, or never runs.
    unconfigured = lib.search('copper birds', hybrid=True, rerank=False)
    assert unconfigured['hybrid']['enabled'] is True
    assert unconfigured['hybrid']['hybrid_fusion'] is False
    monkeypatch.setattr(
        sys,
        'argv',
        ['library', '--root', str(lib.root), 'search', 'copper birds', '--hybrid'],
    )
    cli_main()
    unconfigured_out = capsys.readouterr().out
    assert 'Exact-only rank fusion' in unconfigured_out
    assert 'Hybrid rank fusion' not in unconfigured_out

    orig_sem_search = sem.search
    monkeypatch.setattr(sem, 'search', lambda *a, **kw: (_ for _ in ()).throw(RuntimeError('semantic unavailable')))
    try:
        fallback_res = bench_lib.search('copper birds beside the river', hybrid=True, rerank=False)
        assert fallback_res['hybrid']['enabled'] is True
        assert fallback_res['hybrid']['hybrid_fusion'] is False
        assert fallback_res['hybrid']['fusion']['semantic_candidates'] == 0
        assert any('semantic search unavailable' in w.lower() for w in fallback_res['warnings'])
    finally:
        monkeypatch.setattr(sem, 'search', orig_sem_search)

    punct_sem = bench_lib.search('???', hybrid=True, rerank=False)
    assert punct_sem['hybrid']['enabled'] is True
    assert punct_sem['hybrid']['hybrid_fusion'] is False

    # 8. Custom LocalReranker instances and factories reject control chars and empty/whitespace name or model,
    # and rerank_candidates rejects NUL/DEL control chars in query.
    class CustomMetaReranker:
        local_only = True

        def __init__(self, name: str, model: str) -> None:
            self.name = name
            self.model = model

        def score(self, query, cands):
            return [1.0 for _ in cands]

    for bad_name in ('', '   ', 'bad\nname', 'bad\x00name', 'bad\x7fname', 'bad\rname'):
        with pytest.raises(ValueError, match='Reranker name'):
            rr.get_reranker(CustomMetaReranker(bad_name, 'valid-model'))
    for bad_model in ('', '   ', 'bad\nmodel', 'bad\x00model', 'bad\x7fmodel', 'bad\rmodel'):
        with pytest.raises(ValueError, match='Reranker model'):
            rr.get_reranker(CustomMetaReranker('valid_name', bad_model))

    rr.register_reranker(
        'bad_factory_meta',
        lambda model=None: CustomMetaReranker('valid_name', 'bad\x00model'),
        description='Factory returning invalid model metadata',
        default_model='valid-default',
    )
    try:
        with pytest.raises(ValueError, match='Reranker model'):
            rr.get_reranker('bad_factory_meta')
    finally:
        rr.unregister_reranker('bad_factory_meta')

    for bad_query in ('river\x00birds', 'river\x7fbirds'):
        with pytest.raises(ValueError, match='control characters'):
            rr.rerank_candidates(bad_query, [rr.RerankCandidate(passage_id='p1', text='Copper birds.')])

    # 9. Ancestor symlink traversal rejected BEFORE creating any directories or files outside sandbox.
    outside1 = tmp_path / 'outside1'
    outside1.mkdir()
    sym_root1 = tmp_path / 'sym_root1'
    sym_root1.symlink_to(outside1)
    sym_lib1 = SimpleNamespace(root=sym_root1, state=sym_root1 / '.library')
    with pytest.raises(ValueError, match='ordinary directory'):
        hybrid.configure_hybrid(sym_lib1, enabled=True, rerank=False)
    assert not (outside1 / '.library').exists()

    outside2 = tmp_path / 'outside2'
    outside2.mkdir()
    sym_root2 = tmp_path / 'sym_root2'
    sym_root2.symlink_to(outside2)
    sym_lib2 = SimpleNamespace(root=sym_root2, state=sym_root2 / 'sub' / '.library')
    with pytest.raises(ValueError, match='ordinary directory'):
        hybrid.configure_hybrid(sym_lib2, enabled=True, rerank=False)
    assert not (outside2 / 'sub').exists()

    outside3 = tmp_path / 'outside3'
    (outside3 / 'sub').mkdir(parents=True)
    real_root3 = tmp_path / 'real_root3'
    real_root3.mkdir()
    (real_root3 / 'sym_sub').symlink_to(outside3 / 'sub')
    sym_lib3 = SimpleNamespace(root=real_root3, state=real_root3 / 'sym_sub' / '.library')
    with pytest.raises(ValueError, match='ordinary directory'):
        hybrid.configure_hybrid(sym_lib3, enabled=True, rerank=False)
    assert not (outside3 / 'sub' / '.library').exists()

    # 10. Pre-guard validation leaves zero disk side effects (no .library/ or writer.lock) and enforces allow_nan=False.
    fresh_root = tmp_path / 'fresh-uncreated'
    fresh_root.mkdir()
    fresh_lib = SimpleNamespace(root=fresh_root, state=fresh_root / '.library')
    with pytest.raises(ValueError, match='Enable hybrid search'):
        hybrid.configure_hybrid(fresh_lib, enabled=False, rerank=True)
    assert not fresh_lib.state.exists()
    with pytest.raises(ValueError, match='Enable hybrid search'):
        hybrid.configure_hybrid(fresh_lib, rerank=True)
    assert not fresh_lib.state.exists()

    corrupt_root = tmp_path / 'corrupt-preflight'
    corrupt_state = corrupt_root / '.library'
    corrupt_state.mkdir(parents=True)
    (corrupt_state / 'config.json').write_text('{"hybrid_search": {"rrf_k": NaN}}', encoding='utf-8')
    corrupt_lib = SimpleNamespace(root=corrupt_root, state=corrupt_state)
    with pytest.raises(ValueError, match='non-finite'):
        hybrid.configure_hybrid(corrupt_lib, enabled=True)
    assert not (corrupt_state / 'writer.lock').exists()

    with pytest.raises(ValueError):
        hybrid._atomic_json_strict(corrupt_state / 'nan-test.json', {'bad': float('nan')})
    assert not (corrupt_state / 'nan-test.json').exists()

    # 11. PermissionError (both via chmod 0o000 when non-root and direct fault injection) maps to safe ValueError without leaking paths.
    perm_root = tmp_path / 'perm-books'
    perm_state = perm_root / '.library'
    perm_state.mkdir(parents=True)
    (perm_state / 'config.json').write_text('{}', encoding='utf-8')
    perm_lib = SimpleNamespace(root=perm_root, state=perm_state)
    open_denied_called = {'count': 0}
    real_os_open = os.open

    def _deny_config_open(path, flags, *a, **kw):
        if str(path) == str(perm_state / 'config.json'):
            open_denied_called['count'] += 1
            raise PermissionError(errno.EACCES, 'Permission denied', str(path))
        return real_os_open(path, flags, *a, **kw)

    monkeypatch.setattr(os, 'open', _deny_config_open)
    try:
        for fn in (
            lambda: hybrid.hybrid_settings(perm_state),
            lambda: hybrid.hybrid_status(perm_lib),
            lambda: hybrid.configure_hybrid(perm_lib, enabled=True),
        ):
            with pytest.raises(ValueError) as perm_exc:
                fn()
            assert str(tmp_path) not in str(perm_exc.value)
        assert open_denied_called['count'] == 3
    finally:
        monkeypatch.setattr(os, 'open', real_os_open)

    if os.geteuid() != 0:
        try:
            os.chmod(perm_state, 0o000)
            for fn in (
                lambda: hybrid.hybrid_settings(perm_state),
                lambda: hybrid.hybrid_status(perm_lib),
                lambda: hybrid.configure_hybrid(perm_lib, enabled=True),
            ):
                with pytest.raises(ValueError) as perm_exc:
                    fn()
                assert str(tmp_path) not in str(perm_exc.value)
        finally:
            os.chmod(perm_state, 0o700)

        try:
            os.chmod(perm_root, 0o000)
            for fn in (
                lambda: hybrid.hybrid_settings(perm_state),
                lambda: hybrid.hybrid_status(perm_lib),
                lambda: hybrid.configure_hybrid(perm_lib, enabled=True),
            ):
                with pytest.raises(ValueError) as perm_exc:
                    fn()
                assert str(tmp_path) not in str(perm_exc.value)
        finally:
            os.chmod(perm_root, 0o700)

    # 11b. Deep JSON nesting (depth > 128 and RecursionError) and lone UTF-16 surrogates fail closed as ValueError.
    nested_state = tmp_path / 'nested-config-books' / '.library'
    nested_state.mkdir(parents=True)
    nested_lib = SimpleNamespace(root=nested_state.parent, state=nested_state)
    (nested_state / 'config.json').write_text(('{"a":' * 150) + '1' + ('}' * 150), encoding='utf-8')
    with pytest.raises(ValueError, match='nesting depth'):
        hybrid.hybrid_settings(nested_state)
    (nested_state / 'config.json').write_text(('{"a":' * 2000) + '1' + ('}' * 2000), encoding='utf-8')
    with pytest.raises(ValueError, match='nesting depth'):
        hybrid.hybrid_settings(nested_state)
    (nested_state / 'config.json').write_text('{"hybrid_search": {"enabled": false}, "bad": "\\ud800"}', encoding='utf-8')
    with pytest.raises(ValueError, match='surrogate'):
        hybrid.configure_hybrid(nested_lib, enabled=True)
    assert not (nested_state / 'writer.lock').exists()

    # 12. _require_semantic=True fails closed on punctuation-only queries and any exact-only hybrid_fusion=False payload.
    with pytest.raises(ValueError, match='No searchable words'):
        bench_lib.search('???', hybrid=True, _require_semantic=True)
    with pytest.raises(ValueError, match='No searchable words'):
        ev._run_hybrid_search(bench_lib, '???', 5, {}, rerank=False)

    orig_lib_search = bench_lib.search
    monkeypatch.setattr(
        bench_lib,
        'search',
        lambda *a, **kw: {
            'direct': [],
            'connections': [],
            'warnings': [],
            'hybrid': {'enabled': True, 'hybrid_fusion': False, 'ranked_ids': []},
        },
    )
    try:
        with pytest.raises(ValueError, match='active semantic fusion'):
            ev._run_hybrid_search(bench_lib, 'copper birds', 5, {}, rerank=False)
    finally:
        monkeypatch.setattr(bench_lib, 'search', orig_lib_search)


def test_agent_cli_hybrid_governance_exact_default_and_local_only_bounds(tmp_path, monkeypatch):
    """Agent CLI refuses hybrid config mutations, enforces forbid_all_ai on hybrid status, and keeps agent search exact-by-default & bounded."""
    from book_library.agent_checkpoint import PolicyRefusalError

    lib, _, calls = _synthetic_benchmark_library(tmp_path, monkeypatch)
    # Add a long synthetic local-only book to verify excerpt bounding under --hybrid --rerank in agent mode.
    long_body = 'Copper birds gather beside the river at dawn. ' * 40
    local_doc = docx(lib.root / 'LocalOnlyBook' / 'LocalOnlyBook.docx', [
        ('Heading1', 'Local-only river archive'),
        long_body,
    ])
    lib.intake(local_doc, {'title': 'Local River Archive', 'author': 'L. Example'}, ai_permission='local_only', ai_permission_origin='institutional_license', ai_permission_reason='Synthetic institutional license.')
    lib.sync(semantic=False)
    books = {b['title']: b['id'] for b in lib.books()}
    assert lib.ai_permission(books['Local River Archive'])['permission'] == 'local_only'

    # 1. Agent sessions cannot run hybrid enable or disable (author-only governance).
    monkeypatch.setenv('LIBRARY_AGENT_NAME', 'TestAgent')
    for argv in (
        ['--root', str(lib.root), 'hybrid', 'enable', '--rerank'],
        ['--root', str(lib.root), 'hybrid', 'disable'],
    ):
        with pytest.raises(PolicyRefusalError) as exc_info:
            cli_run(parser().parse_args(argv))
        assert exc_info.value.refusal['rule'] == 'author_only_governance'

    # 2. hybrid status works in agent mode when no forbidding project is set.
    status_res = cli_run(parser().parse_args(['--root', str(lib.root), 'hybrid', 'status']))
    assert status_res['enabled'] is False

    # 3. hybrid status refuses when LIBRARY_PROJECT sets forbid_all_ai.
    locked = lib.create_project(title='No AI Project', ai_policy_restrictions={'forbid_all_ai': True})
    monkeypatch.setenv('LIBRARY_PROJECT', locked['id'])
    with pytest.raises(PolicyRefusalError) as locked_exc:
        cli_run(parser().parse_args(['--root', str(lib.root), 'hybrid', 'status']))
    assert locked_exc.value.refusal['rule'] == 'forbid_all_ai'

    # 4. Agent search with --hybrid --rerank stays wholly local (exact-only) and bounds local_only excerpts.
    monkeypatch.delenv('LIBRARY_PROJECT')
    calls_before = len(calls)
    res = cli_run(
        parser().parse_args([
            '--root', str(lib.root), 'search', 'copper birds river',
            '--hybrid', '--rerank', '--reranker', 'lexical',
            '--agent-name', 'TestAgent',
        ])
    )
    assert len(calls) == calls_before
    assert res['hybrid']['enabled'] is True
    assert res['hybrid']['hybrid_fusion'] is False
    assert res['hybrid']['rerank']['enabled'] is True
    assert any('Hybrid semantic fusion skipped in exact-only mode' in w for w in res['warnings'])

    local_hits = [h for h in [*res['direct'], *res['connections']] if h['work_id'] == books['Local River Archive']]
    assert local_hits, 'Expected local-only work to appear in local exact+rerank search.'
    for hit in local_hits:
        assert hit.get('source_permission') == 'local_only'
        assert hit.get('bounded') is True
        assert len(hit.get('text', '')) <= int(hit['max_excerpt_chars']) + 2


def test_hybrid_eval_local_only_isolation_coverage_warnings_paid_gate_and_cli_flags(tmp_path, monkeypatch):
    """Hybrid eval keeps local_only works out of external providers, propagates coverage & warnings, honors paid_requests_allowed(False), and rejects bad CLI flags."""
    from book_library import budget

    root = tmp_path / 'local-only-hybrid-eval'
    ext_doc = docx(root / 'ExternalBook' / 'ExternalBook.docx', [
        ('Heading1', 'Harbor beacons'),
        'Amber harbor beacons guide returning fishing boats past northern shoals at twilight.',
    ])
    local_doc = docx(root / 'RestrictedBook' / 'RestrictedBook.docx', [
        ('Heading1', 'Private lighthouse notes'),
        'SECRET_LOCAL_ONLY_PHRASE harbor beacons private notes never transmitted externally.',
    ])
    lib = seed(root, [
        {'title': 'Harbor Almanac', 'author': 'E. Example', 'paths': [ext_doc]},
        {'title': 'Private Lighthouse Ledger', 'author': 'P. Example', 'paths': [local_doc]},
    ])
    books = {b['title']: b['id'] for b in lib.books()}
    lib.set_ai_permission(
        books['Private Lighthouse Ledger'],
        'local_only',
        reason='Synthetic license restricts external processing.',
        origin='institutional_license',
    )

    calls: list[list[str]] = []

    def fake_embed_openai(state, texts, scope='pilot'):
        calls.append(list(texts))
        vecs = np.zeros((len(texts), provider.OPENAI_DIMENSIONS), dtype=np.float32)
        for idx, raw in enumerate(texts):
            if 'harbor' in raw.lower() or 'beacon' in raw.lower():
                vecs[idx, 0] = 1.0
            else:
                vecs[idx, 1] = 1.0
        return vecs

    monkeypatch.setattr(provider, 'embed_openai', fake_embed_openai)
    monkeypatch.setenv('OPENAI_API_KEY', 'test-synthetic-key')
    approve(lib, 'openai')
    sem.build_index(lib)
    # Verify local-only text was never embedded externally during build.
    assert all('SECRET_LOCAL_ONLY_PHRASE' not in txt for batch in calls for txt in batch)

    # Cache one query vector via semantic search.
    sem.search(lib, 'harbor beacons', limit=5)
    calls_before_eval = len(calls)

    with lib._db() as db:
        ext_pid = db.execute(
            'SELECT id FROM passages WHERE work_id=? AND boilerplate=0 LIMIT 1',
            (books['Harbor Almanac'],),
        ).fetchone()['id']

    ev.add_query(
        lib,
        'harbor beacons',
        query_type='direct',
        relevant_passage_ids=[ext_pid],
        status='approved',
        populate_candidates=False,
    )

    # 1. Cached-only eval across semantic, hybrid, hybrid_rerank propagates coverage & local-only warnings cleanly.
    report = ev.evaluate_golden_set(
        lib,
        engines=['semantic', 'hybrid', 'hybrid_rerank'],
        ks=(1, 5),
        resamples=0,
        allow_paid=False,
        save=False,
    )
    assert len(calls) == calls_before_eval
    assert report['paid_requests_made'] == 0
    for eng_name in ('semantic', 'hybrid', 'hybrid_rerank'):
        meta = report['engines'][eng_name]['metadata']
        assert meta['coverage_books'] == 1
        assert meta['total_books'] == 2
        assert meta['local_only_skipped_books'] == 1
        assert any(
            f'Engine "{eng_name}"' in w and 'local-only' in w
            for w in report['warnings']
        )

    rendered = evaluation_cli.format_report_text(report)
    assert '- Engine hybrid (' in rendered
    assert '- Engine hybrid_rerank (' in rendered
    assert rendered.count('coverage: 1/2 books indexed') == 3
    assert rendered.count('1 local-only excluded') == 3

    # 2. paid_requests_allowed(False) overrides allow_paid=True so uncached queries never hit the external provider.
    ev.add_query(
        lib,
        'uncached northern shoals query',
        query_type='conceptual',
        relevant_passage_ids=[ext_pid],
        status='approved',
        populate_candidates=False,
    )
    with budget.paid_requests_allowed(False):
        gated_report = ev.evaluate_golden_set(
            lib,
            engines=['hybrid'],
            ks=(1, 5),
            resamples=0,
            allow_paid=True,
            save=False,
        )
    assert gated_report['config']['allow_paid'] is False
    assert gated_report['paid_requests_made'] == 0
    assert len(calls) == calls_before_eval
    assert gated_report['engines']['hybrid']['overall']['uncached_queries'] == 1

    # 3. _forbid_unsupported rejects hybrid-only eval flags on non-run eval subcommands.
    for bad_argv in (
        ['--root', str(lib.root), 'eval', 'status', '--reranker', 'lexical'],
        ['--root', str(lib.root), 'eval', 'report', '--rrf-k', '60'],
        ['--root', str(lib.root), 'eval', 'list', '--rerank-top-n', '10'],
    ):
        with pytest.raises(ValueError, match='Unsupported option'):
            cli_run(parser().parse_args(bad_argv))


def test_skipped_semantic_search_is_not_scored_as_hybrid(tmp_path, monkeypatch):
    """When semantic search is skipped due to zero coverage, all-local-only books, or unreadable permissions, hybrid_fusion stays False and hybrid evaluation refuses to score exact-only hits."""
    root_empty = tmp_path / 'zero-eligible-books'
    doc_a = docx(root_empty / 'OnlyLocal' / 'OnlyLocal.docx', [
        ('Heading1', 'Harbor twilight'),
        'Copper lanterns illuminate the harbor wall at twilight.',
    ])
    lib_empty = seed(root_empty, [{'title': 'Harbor Notes', 'author': 'A. Example', 'paths': [doc_a]}])
    wid_empty = lib_empty.books()[0]['id']
    lib_empty.set_ai_permission(
        wid_empty,
        'local_only',
        reason='Synthetic local-only restriction.',
        origin='institutional_license',
    )
    calls_empty: list[list[str]] = []
    monkeypatch.setattr(provider, 'embed_openai', lambda state, texts, scope='pilot': (calls_empty.append(list(texts)), np.ones((len(texts), provider.OPENAI_DIMENSIONS), dtype=np.float32))[1])
    monkeypatch.setenv('OPENAI_API_KEY', 'test-synthetic-key')
    approve(lib_empty, 'openai')
    sem.build_index(lib_empty)

    # Zero eligible indexed windows: interactive hybrid reports hybrid_fusion=False and emits skipped warning.
    res_empty = lib_empty.search('copper lanterns harbor', hybrid=True, rerank=False)
    assert len(res_empty['direct']) >= 1
    assert res_empty['hybrid']['enabled'] is True
    assert res_empty['hybrid']['hybrid_fusion'] is False
    assert any('Hybrid semantic fusion skipped' in w for w in res_empty['warnings'])
    assert calls_empty == []

    # Hybrid evaluation refuses to score exact-only hits when no eligible books are indexed.
    with lib_empty._db() as db:
        pid_empty = db.execute('SELECT id FROM passages WHERE boilerplate=0 LIMIT 1').fetchone()['id']
    ev.add_query(lib_empty, 'copper lanterns harbor', query_type='direct', relevant_passage_ids=[pid_empty], status='approved', populate_candidates=False)
    rep_empty = ev.evaluate_golden_set(lib_empty, engines=['hybrid', 'hybrid_rerank'], ks=(1, 5), resamples=0, allow_paid=False, save=False)
    assert rep_empty['engines']['hybrid']['overall']['evaluated_queries'] == 0
    assert rep_empty['engines']['hybrid']['overall']['errored_queries'] == 1
    assert rep_empty['engines']['hybrid_rerank']['overall']['evaluated_queries'] == 0
    assert rep_empty['engines']['hybrid_rerank']['overall']['errored_queries'] == 1

    # Case 2: built index whose indexed works later ALL become local_only (windows > 0, eligible_work_order == []).
    root_all = tmp_path / 'all-restricted-after-build'
    doc_b = docx(root_all / 'RiverBook' / 'RiverBook.docx', [
        ('Heading1', 'River shore'),
        'Quiet river birds gather along the stone shore at dawn.',
    ])
    lib_all = seed(root_all, [{'title': 'River Shore', 'author': 'B. Example', 'paths': [doc_b]}])
    calls_all: list[list[str]] = []
    monkeypatch.setattr(provider, 'embed_openai', lambda state, texts, scope='pilot': (calls_all.append(list(texts)), np.ones((len(texts), provider.OPENAI_DIMENSIONS), dtype=np.float32))[1])
    approve(lib_all, 'openai')
    sem.build_index(lib_all)
    calls_after_build = len(calls_all)
    wid_all = lib_all.books()[0]['id']
    lib_all.set_ai_permission(
        wid_all,
        'local_only',
        reason='Synthetic license tightened after build.',
        origin='institutional_license',
    )

    res_all = lib_all.search('quiet river birds', hybrid=True, rerank=False)
    assert len(res_all['direct']) >= 1
    assert res_all['hybrid']['hybrid_fusion'] is False
    assert len(calls_all) == calls_after_build

    with lib_all._db() as db:
        pid_all = db.execute('SELECT id FROM passages WHERE boilerplate=0 LIMIT 1').fetchone()['id']
    ev.add_query(lib_all, 'quiet river birds', query_type='direct', relevant_passage_ids=[pid_all], status='approved', populate_candidates=False)
    rep_all = ev.evaluate_golden_set(lib_all, engines=['hybrid'], ks=(1, 5), resamples=0, allow_paid=False, save=False)
    assert rep_all['engines']['hybrid']['overall']['evaluated_queries'] == 0
    assert rep_all['engines']['hybrid']['overall']['errored_queries'] == 1
    assert len(calls_all) == calls_after_build

    # Case 3: unreadable ai-permissions.json fails closed for hybrid evaluation and sets hybrid_fusion=False.
    (lib_all.state / 'ai-permissions.json').write_text('{corrupt json', encoding='utf-8')
    res_corrupt = lib_all.search('quiet river birds', hybrid=True, rerank=False)
    assert res_corrupt['hybrid']['hybrid_fusion'] is False
    rep_corrupt = ev.evaluate_golden_set(lib_all, engines=['hybrid'], ks=(1, 5), resamples=0, allow_paid=False, save=False)
    assert rep_corrupt['engines']['hybrid']['overall']['evaluated_queries'] == 0
    assert rep_corrupt['engines']['hybrid']['overall']['errored_queries'] == 1


def test_pilot_baseline_omits_recall_ndcg_and_retrieval_response_positional_compat(tmp_path):
    """Pilot baseline import never fabricates Recall@k/nDCG@k from known_anchor_rank alone, and RetrievalResponse preserves positional construction."""
    import json

    # 1. Positional constructor compatibility: (hits, direct_count, latency_ms, warnings, metadata).
    pos_resp = ev.RetrievalResponse(
        [ev.RetrievalHit('passage_1')],
        1,
        12.5,
        ('example warning',),
        {'source': 'custom'},
    )
    assert len(pos_resp.hits) == 1
    assert pos_resp.direct_count == 1
    assert pos_resp.latency_ms == 12.5
    assert pos_resp.warnings == ('example warning',)
    assert pos_resp.metadata == {'source': 'custom'}
    assert pos_resp.fusion_ms is None
    assert pos_resp.rerank_ms is None

    # 2. Frozen pilot baseline import leaves recall_at and ndcg_at as None instead of inferring from known_anchor_rank.
    root = tmp_path / 'pilot-baseline-books'
    doc = docx(root / 'Book' / 'Book.docx', [('Heading1', 'Chapter 1'), 'Synthetic passage text.'])
    lib = seed(root, [{'title': 'Sample Book', 'author': 'A. Example', 'paths': [doc]}])
    pilot_dir = lib.state / 'pilot'
    pilot_dir.mkdir(parents=True, exist_ok=True)
    pilot_payload = {
        'evaluated_at': '2026-01-01T00:00:00Z',
        'metrics': {
            'exact': {
                'mrr_at_10': 0.5,
                'known_anchor_hit_at_5': 0.5,
                'answerable_queries': 2,
                'no_support_queries': 0,
            },
        },
        'details': [
            {'engine': 'exact', 'kind': 'direct', 'known_anchor_rank': 1, 'latency_ms': 3.5},
            {'engine': 'exact', 'kind': 'conceptual', 'known_anchor_rank': None, 'latency_ms': 4.0},
        ],
    }
    (pilot_dir / 'evaluation.json').write_text(json.dumps(pilot_payload), encoding='utf-8')
    baseline = ev.import_pilot_baseline(lib, ks=(1, 5), resamples=0, save=False)
    derived = baseline['engines']['exact']['derived_overall']
    assert derived['hit_at']['1']['mean'] == pytest.approx(0.5)
    assert derived['mrr']['mean'] == pytest.approx(0.5)
    assert derived['recall_at'] is None
    assert derived['ndcg_at'] is None
    for qmetrics in baseline['engines']['exact']['by_query_type'].values():
        assert qmetrics['recall_at'] is None
        assert qmetrics['ndcg_at'] is None


def test_rerank_query_validation_before_paid_semantic_and_unicode_and_window_centering(tmp_path, monkeypatch):
    """Reranking validates queries before paid semantic retrieval, tokenizes Unicode scripts, centers long-passage windows, and preserves focus/exploratory preferences."""
    lib, passages, calls = _synthetic_benchmark_library(tmp_path, monkeypatch)

    # 1. Control-character / lone-surrogate rerank queries fail fast BEFORE any paid semantic request.
    calls_before = len(calls)
    with pytest.raises(ValueError, match='control characters'):
        lib.search('copper birds\x7f', hybrid=True, rerank=True)
    with pytest.raises(ValueError, match='UTF-8'):
        lib.search('copper birds\ud800', hybrid=True, rerank=True)
    assert len(calls) == calls_before

    # 2. Unicode-aware tokenization in LexicalLocalReranker matches Greek, Hebrew (with niqqud), and Cyrillic.
    lex = rr.LexicalLocalReranker()
    greek_scores = lex.score(
        'λόγος ἀγάπη',
        [
            rr.RerankCandidate(passage_id='p_distractor', text='Ordinary unrelated prose about weather.', fused_rank=1),
            rr.RerankCandidate(passage_id='p_greek', text='Ancient reflections on λογος and αγαπη in philosophy.', fused_rank=2),
        ],
    )
    assert greek_scores[1] > greek_scores[0]
    hebrew_scores = lex.score(
        'חֶסֶד שָׁלוֹם',
        [
            rr.RerankCandidate(passage_id='p_distractor', text='Unrelated notes about architecture.', fused_rank=1),
            rr.RerankCandidate(passage_id='p_hebrew', text='Commentary examining חסד and שלום in wisdom poetry.', fused_rank=2),
        ],
    )
    assert hebrew_scores[1] > hebrew_scores[0]
    cyrillic_scores = lex.score(
        'память река',
        [
            rr.RerankCandidate(passage_id='p_distractor', text='Plain filler text without overlap.', fused_rank=1),
            rr.RerankCandidate(passage_id='p_cyrillic', text='Заметки о том, как память и река связаны.', fused_rank=2),
        ],
    )
    assert cyrillic_scores[1] > cyrillic_scores[0]

    # 3. Focus preferences and exploratory recent-usage diversity apply when reranking is enabled,
    # while leaving raw rerank provenance intact and neutral no-focus reranker order unchanged.
    books = {b['title']: b['id'] for b in lib.books()}
    lib.save_focus('focus-river', {'name': 'River focus', 'breadth': 'balanced', 'books': [books['River Voices']]})
    lib.save_focus('focus-lantern', {'name': 'Lantern focus', 'breadth': 'balanced', 'books': [books['Lantern and Field']]})
    res_river_focus = lib.search('copper', focus='focus-river', engine='exact', hybrid=True, rerank=True)
    res_lantern_focus = lib.search('copper', focus='focus-lantern', engine='exact', hybrid=True, rerank=True)
    assert res_river_focus['direct'][0]['work_id'] == books['River Voices']
    assert res_lantern_focus['direct'][0]['work_id'] == books['Lantern and Field']
    assert res_river_focus['direct'][0]['fusion']['rerank_rank'] is not None
    assert res_river_focus['direct'][0]['fusion']['rerank_score'] is not None

    # Exploratory recent-usage diversity nudges a fresh book ahead of a repeatedly-used book on tied rerank scores.
    class _TieReranker:
        name = 'tie-local'
        model = 'tie-v1'
        local_only = True

        def score(self, query, candidates):
            return [1.0 for _ in candidates]

    neutral_res = lib.search('copper', mode='balanced', engine='exact', hybrid=True, rerank=True, reranker=_TieReranker())
    top_work_id = neutral_res['direct'][0]['work_id']
    for idx in range(5):
        lib.record_usage({'kind': 'used', 'work_id': top_work_id, 'evidence': f'Synthetic usage {idx}'})
    expl_res = lib.search('copper', mode='exploratory', engine='exact', hybrid=True, rerank=True, reranker=_TieReranker())
    assert expl_res['direct'][0]['work_id'] != top_work_id

    # 4. Long passages (>2000 chars) center rerank_texts around the matched excerpt for exact and vocabulary hits.
    long_root = tmp_path / 'long-passage-books'
    filler = ('Neutral opening landscape description without query keywords. ' * 55)  # >3200 chars
    exact_long_text = filler + 'Twilight harbor sanctuary bells chime softly over the jetty. ' + ('Closing note. ' * 20)
    vocab_long_text = filler + 'Longstanding pastoral companionship sustains the community. ' + ('Closing note. ' * 20)
    sem_prefix = ('Opening historical overview of wooden boatbuilding along the bay. ' * 20)  # ~1280 chars (>700)
    sem_target = 'Deepest lantern contemplation illuminates silent evening prayer.'
    sem_long_text = sem_prefix + sem_target + ' ' + ('Additional coastal reflections continue quietly. ' * 25)
    long_doc = docx(long_root / 'LongBook' / 'LongBook.docx', [
        ('Heading1', 'Long exact chapter'),
        exact_long_text,
        ('Heading1', 'Long vocab chapter'),
        vocab_long_text,
        ('Heading1', 'Long semantic chapter'),
        sem_long_text,
    ])
    long_lib = seed(long_root, [{'title': 'Long Volume', 'author': 'L. Example', 'paths': [long_doc]}])
    # Add a taxonomy relation from 'solitude' -> 'companionship' so the second passage enters via vocabulary expansion.
    from book_library.taxonomy import save_term
    save_term(long_lib, 'companionship', {'label': 'companionship', 'evidence': 'Synthetic vocabulary term.'})
    save_term(long_lib, 'solitude', {'label': 'solitude', 'related': ['companionship'], 'evidence': 'Synthetic vocabulary relation.'})

    captured: list[rr.RerankCandidate] = []

    class _CaptureReranker:
        name = 'capture-local'
        model = 'capture-v1'
        local_only = True

        def score(self, query, candidates):
            captured.extend(candidates)
            return [float(len(candidates) - idx) for idx in range(len(candidates))]

    long_lib.search('twilight harbor sanctuary', engine='exact', hybrid=True, rerank=True, reranker=_CaptureReranker())
    assert captured
    assert any('twilight harbor sanctuary' in c.text.lower() for c in captured)
    assert all(len(c.text) <= rr.MAX_RERANK_TEXT_CHARS for c in captured)

    captured.clear()
    long_lib.search('solitude', engine='exact', hybrid=True, rerank=True, reranker=_CaptureReranker())
    assert captured
    assert any('companionship' in c.text.lower() for c in captured)
    assert all(len(c.text) <= rr.MAX_RERANK_TEXT_CHARS for c in captured)

    # Semantic-only hit preserves raw semantic-window text past the 700-char display excerpt.
    with long_lib._db() as db:
        sem_row = db.execute(
            "SELECT id, text FROM passages WHERE heading='Long semantic chapter' AND boilerplate=0 LIMIT 1"
        ).fetchone()
    assert sem_row is not None
    target_idx = sem_row['text'].index('Deepest lantern contemplation')
    assert target_idx > 1000
    approve(long_lib, 'openai')
    with monkeypatch.context() as mp:
        mp.setattr(
            sem,
            'search',
            lambda *a, **kw: [{
                'passage_id': sem_row['id'],
                'window_id': 'win_sem_long',
                'char_start': max(0, target_idx - 700),
                'char_end': min(len(sem_row['text']), target_idx + 700),
                'distance': 0.12,
            }],
        )
        captured.clear()
        sem_res = long_lib.search('unmatched conceptual phrasing', hybrid=True, rerank=True, reranker=_CaptureReranker())
    assert sem_res['hybrid']['hybrid_fusion'] is True
    assert captured
    sem_cand = next(c for c in captured if c.passage_id == sem_row['id'])
    assert len(sem_cand.text) > 700
    assert len(sem_cand.text) <= rr.MAX_RERANK_TEXT_CHARS
    assert 'deepest lantern contemplation' in sem_cand.text.lower()


def test_atomic_config_size_cap_and_project_work_record_hybrid_persistence(tmp_path, monkeypatch):
    """Oversized config writes fail before os.replace leaving disk state intact, and project search work records persist effective hybrid/rerank settings with clean redaction."""
    lib, _, _ = _synthetic_benchmark_library(tmp_path, monkeypatch)

    # 1. Oversized config write fails before os.replace, preserving existing readable config.json.
    cfg_path = lib.state / 'config.json'
    original_bytes = cfg_path.read_bytes()
    with monkeypatch.context() as mp:
        mp.setattr(hybrid, '_MAX_CONFIG_BYTES', max(16, len(original_bytes) + 10))
        # Existing config fits; adding hybrid_search pushes payload above the cap.
        with pytest.raises(ValueError, match='maximum supported size'):
            hybrid.configure_hybrid(lib, enabled=True, rerank=True)
    assert cfg_path.read_bytes() == original_bytes

    # 2. Project work records keep non-hybrid search unchanged and persist effective hybrid/rerank metadata (both flag-driven and config-driven).
    project = lib.create_project(title='Hybrid Research Project', work_record_enabled=True)
    pid = project['id']

    # Non-hybrid search: no hybrid key in details, unchanged summary format.
    cli_run(parser().parse_args(['--root', str(lib.root), 'search', 'copper birds', '--exact', '--project', pid]))
    rec_after_plain = lib.project_work_record(pid)
    plain_entry = rec_after_plain['entries'][-1]
    assert 'hybrid' not in plain_entry['details']
    assert plain_entry['summary'].startswith('CLI search (exact) for "copper birds"')

    # Flag-driven hybrid + rerank search: persists effective hybrid/rerank details and summary labels.
    cli_run(parser().parse_args([
        '--root', str(lib.root), 'search', 'copper birds',
        '--hybrid', '--rerank', '--reranker', 'lexical',
        '--project', pid,
    ]))
    rec_after_flag = lib.project_work_record(pid)
    flag_entry = rec_after_flag['entries'][-1]
    assert flag_entry['details']['hybrid'] is True
    assert flag_entry['details']['hybrid_fusion'] is True
    assert flag_entry['details']['rrf_k'] == 60
    assert flag_entry['details']['rerank'] is True
    assert flag_entry['details']['reranker'] == 'lexical'
    assert flag_entry['details']['reranker_model'] == 'lexical-bm25-proximity-v1'
    assert 'hybrid, rerank=lexical' in flag_entry['summary']

    # Config-driven hybrid + rerank search (without CLI --hybrid/--rerank flags) is also persisted from result['hybrid'].
    hybrid.configure_hybrid(lib, enabled=True, rerank=True, reranker='lexical')
    cli_run(parser().parse_args(['--root', str(lib.root), 'search', 'copper birds', '--project', pid]))
    rec_after_cfg = lib.project_work_record(pid)
    cfg_entry = rec_after_cfg['entries'][-1]
    assert cfg_entry['details']['hybrid'] is True
    assert cfg_entry['details']['hybrid_fusion'] is True
    assert cfg_entry['details']['rerank'] is True
    assert cfg_entry['details']['reranker'] == 'lexical'
    assert 'hybrid, rerank=lexical' in cfg_entry['summary']

    # Query redaction on a hybrid/rerank search projects cleanly onto ONLY the query text in summary.
    lib.redact_work_record_entry(
        pid,
        entry_id=flag_entry['entry_id'],
        field='details.query',
        start=0,
        end=len('copper birds'),
        reason='Synthetic query privacy redaction.',
    )
    exported = lib.export_work_record(pid, fmt='markdown')
    assert 'hybrid, rerank=lexical' in exported['content']
    assert r'CLI search (default, hybrid, rerank=lexical) for "\[Redacted' in exported['content']
    exported_html = lib.export_work_record(pid, fmt='html')
    assert 'CLI search (default, hybrid, rerank=lexical) for &quot;' in exported_html['content']
    assert '[Redacted by ' in exported_html['content']


def test_eval_hybrid_applies_same_post_selection_per_book_limits_and_reranks_direct_order(tmp_path, monkeypatch):
    """Hybrid and hybrid_rerank evaluations score post-selection direct+connections with the exact same per-book limits and max_k as exact/combined, while still reflecting genuine reranker gains within returned results."""
    root = tmp_path / 'apples-to-apples-eval'
    book_three = docx(root / 'ThreeMatch' / 'ThreeMatch.docx', [
        ('Heading1', 'Section one'),
        'Emerald shoreline beacon shines brightly across the northern cove.',
        ('Heading1', 'Section two'),
        'Emerald shoreline beacon marks the tidal reef at low water.',
        ('Heading1', 'Section three'),
        'Emerald shoreline beacon steadies every night watch along the pier.',
    ])
    book_scattered = docx(root / 'Scattered' / 'Scattered.docx', [
        ('Heading1', 'Harbor notes and lantern records'),
        'Amber glass rests on a quiet desk; later a distant lantern glows far outside the old harbor. Separate amber lamps and harbor walls are cataloged beside another lantern.',
    ])
    book_phrase = docx(root / 'Phrase' / 'Phrase.docx', [
        ('Heading1', 'Night navigation'),
        'An amber harbor lantern guides returning boats safely through the misty channel.',
    ])
    lib = seed(root, [
        {'title': 'Beacon Chronicles', 'author': 'A. Example', 'paths': [book_three]},
        {'title': 'Scattered Observations', 'author': 'B. Example', 'paths': [book_scattered]},
        {'title': 'Channel Watch', 'author': 'C. Example', 'paths': [book_phrase]},
    ])

    def fake_embed_openai(state, texts, scope='pilot'):
        vecs = np.zeros((len(texts), provider.OPENAI_DIMENSIONS), dtype=np.float32)
        for idx, raw in enumerate(texts):
            low = raw.lower()
            if 'emerald shoreline beacon' in low:
                vecs[idx, 0] = 1.0
            elif 'scattered note' in low or 'amber glass rests' in low:
                vecs[idx, 1] = 0.99; vecs[idx, 2] = 0.14
            elif 'amber harbor lantern guides' in low:
                vecs[idx, 1] = 0.85; vecs[idx, 2] = 0.52
            elif 'amber harbor lantern' in low:
                vecs[idx, 1] = 0.99; vecs[idx, 2] = 0.14
            else:
                vecs[idx, 3] = 1.0
        norms = np.linalg.norm(vecs, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        return (vecs / norms).astype(np.float32)

    monkeypatch.setattr(provider, 'embed_openai', fake_embed_openai)
    monkeypatch.setenv('OPENAI_API_KEY', 'test-synthetic-key')
    approve(lib, 'openai')
    sem.build_index(lib)

    # Warm semantic cache for both queries, then forbid paid provider calls.
    sem.search(lib, 'emerald shoreline beacon', limit=20)
    sem.search(lib, 'amber harbor lantern', limit=20)
    monkeypatch.setattr(provider, 'embed_openai', lambda *a, **kw: pytest.fail('Paid OpenAI called during cached-only eval'))

    books = {b['title']: b['id'] for b in lib.books()}
    with lib._db() as db:
        three_pids = [
            row['id']
            for row in db.execute(
                'SELECT id FROM passages WHERE work_id=? AND boilerplate=0 ORDER BY ordinal',
                (books['Beacon Chronicles'],),
            )
        ]
        phrase_pid = db.execute(
            'SELECT id FROM passages WHERE work_id=? AND boilerplate=0 LIMIT 1',
            (books['Channel Watch'],),
        ).fetchone()['id']
    assert len(three_pids) == 3

    # Verify raw hybrid.ranked_ids sees all 3 passages while Library.search caps direct to 2 per book.
    raw_hybrid = lib.search('emerald shoreline beacon', hybrid=True, rerank=False)
    assert len(raw_hybrid['direct']) == 2
    assert len([e for e in raw_hybrid['hybrid']['ranked_ids'] if e['work_id'] == books['Beacon Chronicles']]) == 3

    # 1. Per-book limit parity: all 4 Library.search-backed engines credit only the 2 returned passages (Recall@5 == 2/3).
    q_cap = ev.add_query(
        lib,
        'emerald shoreline beacon',
        query_type='direct',
        relevant_passage_ids=three_pids,
        status='approved',
        populate_candidates=False,
    )
    q_cap_id = q_cap['query']['id']
    cap_report = ev.evaluate_golden_set(
        lib,
        engines=['exact', 'combined', 'hybrid', 'hybrid_rerank'],
        ks=(1, 3, 5),
        resamples=0,
        allow_paid=False,
        save=False,
    )
    for eng_name in ('exact', 'combined', 'hybrid', 'hybrid_rerank'):
        eng = cap_report['engines'][eng_name]
        assert eng['overall']['recall_at']['5']['mean'] == pytest.approx(2.0 / 3.0, abs=1e-5)
        detail = next(d for d in cap_report['details'] if d['engine'] == eng_name and d['query_id'] == q_cap_id)
        assert len([p for p in detail['top_passage_ids'] if p in set(three_pids)]) == 2

    # 2. Cutoff max_k=30 parity across exact, combined, hybrid, and hybrid_rerank.
    for eng_name in ('hybrid', 'hybrid_rerank'):
        with pytest.raises(ValueError, match='supported limit of 30'):
            ev.evaluate_golden_set(lib, engines=[eng_name], ks=(1, 35), resamples=0, allow_paid=False, save=False)

    # 3. Genuine post-selection reranker improvement: within returned direct hits, exact phrase beats scattered wording.
    q_phrase = ev.add_query(
        lib,
        'amber harbor lantern',
        query_type='direct',
        relevant_passage_ids=[phrase_pid],
        status='approved',
        populate_candidates=False,
    )
    q_phrase_id = q_phrase['query']['id']
    phrase_report = ev.evaluate_golden_set(
        lib,
        engines=['hybrid', 'hybrid_rerank'],
        ks=(1, 3),
        resamples=0,
        allow_paid=False,
        save=False,
    )
    hyb_phrase = next(d for d in phrase_report['details'] if d['engine'] == 'hybrid' and d['query_id'] == q_phrase_id)
    rr_phrase = next(d for d in phrase_report['details'] if d['engine'] == 'hybrid_rerank' and d['query_id'] == q_phrase_id)
    assert hyb_phrase['first_relevant_rank'] == 2
    assert rr_phrase['first_relevant_rank'] == 1
    assert phrase_report['engines']['hybrid_rerank']['overall']['mrr']['mean'] > phrase_report['engines']['hybrid']['overall']['mrr']['mean']
