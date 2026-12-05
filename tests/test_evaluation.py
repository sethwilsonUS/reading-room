"""Synthetic tests for private golden sets, candidate extraction, pilot baseline reference, and evaluation harness.

All tests use invented sources in tmp_path and fake/local providers only.
No real library files or paid API calls are ever used.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import numpy as np
import pytest

from book_library import evaluation as ev
from book_library import evaluation_cli
from book_library import semantic as provider
from book_library import semantic_library as sem
from book_library.cli import main as cli_main, parser, run as cli_run
from book_library.storage import atomic_json, read_json
from test_semantic import fake_openai
from test_semantic_library import REV, Tokenizer, approve
from test_service import docx, seed


@pytest.fixture
def synthetic_library(tmp_path, monkeypatch):
    root = tmp_path / 'synthetic-books'
    book_a = docx(root / 'RiverBook' / 'RiverBook.docx', [
        ('Heading1', 'Water and memory'),
        'Copper birds gather beside the river and carry communal memory across seasons.',
        ('Heading1', 'Matthew 5:3-12'),
        'In Matthew 5:3-12 the Beatitudes open a quiet horizon of mercy and humility.',
    ])
    book_b = docx(root / 'WorkshopBook' / 'WorkshopBook.docx', [
        ('Heading1', 'Liturgy and attention'),
        'How does liturgy shape communal memory? Repeated rhythms train quiet attention and shared hope.',
        ('Heading1', 'Julian of Norwich'),
        'Julian of Norwich writes that hazelnut creation endures because it is loved and kept.',
    ])
    lib = seed(root, [
        {'title': 'River Voices', 'author': 'A. Example', 'paths': [book_a]},
        {'title': 'Quiet Rhythms', 'author': 'B. Example', 'paths': [book_b]},
    ])
    tokenizer = Tokenizer()
    model = type('Model', (), {'tokenizer': tokenizer})()
    monkeypatch.setattr(provider, 'local_model', lambda: model)
    monkeypatch.setattr(provider, 'local_revision', lambda: REV)

    def embed_local(texts, kind='passage'):
        vectors = np.zeros((len(texts), 384), dtype=np.float32)
        for i, text in enumerate(texts):
            lower = text.lower()
            if 'copper' in lower or 'river' in lower:
                vectors[i, 0] = 1.0
            elif 'matthew' in lower or 'beatitudes' in lower:
                vectors[i, 1] = 1.0
            elif 'liturgy' in lower or 'rhythms' in lower:
                vectors[i, 2] = 1.0
            elif 'julian' in lower or 'hazelnut' in lower:
                vectors[i, 3] = 1.0
            else:
                vectors[i, 4] = 1.0
        return vectors

    monkeypatch.setattr(provider, 'embed_local', embed_local)
    passages = {}
    with lib._db() as db:
        for row in db.execute('SELECT id, work_id, section_id, heading, text FROM passages WHERE boilerplate=0'):
            passages[row['heading']] = dict(row)
    return lib, passages


def _snapshot_tree(folder: Path) -> dict[str, tuple[int, str]]:
    return {
        str(p.relative_to(folder)): (p.stat().st_mtime_ns, hashlib.sha256(p.read_bytes()).hexdigest())
        for p in sorted(folder.rglob('*'))
        if p.is_file() and not p.is_symlink()
    }


def _write_synthetic_pilot(lib) -> Path:
    pilot_dir = lib.state / 'pilot'
    pilot_dir.mkdir(parents=True, exist_ok=True)
    queries = [
        {'id': f'pq_{i}', 'query': f'synthetic pilot question {i}', 'kind': 'direct' if i < 12 else 'connection',
         'expected_passage_ids': [f'passage_pilot_{i}'], 'expected_section_ids': [f'section_pilot_{i}'], 'work_id': f'work_{i % 12}'}
        for i in range(22)
    ] + [
        {'id': 'pq_ns_1', 'query': 'synthetic unanswerable pilot one', 'kind': 'no_support', 'expected_passage_ids': [], 'expected_section_ids': [], 'work_id': None},
        {'id': 'pq_ns_2', 'query': 'synthetic unanswerable pilot two', 'kind': 'no_support', 'expected_passage_ids': [], 'expected_section_ids': [], 'work_id': None},
    ]
    manifest = {
        'schema_version': 1,
        'frozen': True,
        'created_at': '2026-10-30T12:00:00+00:00',
        'generation': 'gen_synthetic_pilot',
        'work_ids': [f'work_{i}' for i in range(12)],
        'query_count': 24,
        'judgment_policy': 'Source-grounded known anchors fixed before evaluation.',
    }
    details = []
    # Exact: rank 1 for 14, rank 2 for 4, miss for 4 -> MRR = (14 + 2)/22 = 0.7273 (~0.73)
    # Local: rank 1 for 10, rank 4 for 5, miss for 7 -> MRR = (10 + 1.25)/22 = 0.5114 (~0.51)
    # OpenAI: rank 1 for 13, rank 2 for 5, miss for 4 -> MRR = (13 + 2.5)/22 = 0.7045 (~0.70)
    rank_plans = {
        'exact': [1] * 14 + [2] * 4 + [None] * 4,
        'local': [1] * 10 + [4] * 5 + [None] * 7,
        'openai': [1] * 13 + [2] * 5 + [None] * 4,
    }
    for engine, ranks in rank_plans.items():
        for idx, q in enumerate(queries):
            if q['kind'] == 'no_support':
                details.append({'engine': engine, 'query_id': q['id'], 'query': q['query'], 'kind': 'no_support', 'latency_ms': 4.0, 'known_anchor_rank': None, 'results': []})
            else:
                details.append({'engine': engine, 'query_id': q['id'], 'query': q['query'], 'kind': q['kind'], 'latency_ms': 5.0 + idx * 0.1, 'known_anchor_rank': ranks[idx], 'results': []})
    evaluation = {
        'frozen_manifest_sha256': ev._canonical_hash(manifest),
        'generation': 'gen_synthetic_pilot',
        'evaluated_at': '2026-10-30T13:00:00+00:00',
        'limitations': manifest['judgment_policy'],
        'metrics': {
            'exact': {'known_anchor_hit_at_5': 18 / 22, 'known_section_hit_at_5': 19 / 22, 'mrr_at_10': 0.73, 'answerable_queries': 22, 'no_support_queries': 2, 'query_latency_ms_median': 6.0, 'query_latency_ms_p95': 9.0},
            'local': {'known_anchor_hit_at_5': 15 / 22, 'known_section_hit_at_5': 16 / 22, 'mrr_at_10': 0.51, 'answerable_queries': 22, 'no_support_queries': 2, 'query_latency_ms_median': 18.0, 'query_latency_ms_p95': 25.0},
            'openai': {'known_anchor_hit_at_5': 18 / 22, 'known_section_hit_at_5': 19 / 22, 'mrr_at_10': 0.70, 'answerable_queries': 22, 'no_support_queries': 2, 'query_latency_ms_median': 42.0, 'query_latency_ms_p95': 88.0},
        },
        'details': details,
    }
    atomic_json(pilot_dir / 'queries.json', queries)
    atomic_json(pilot_dir / 'manifest.json', manifest)
    atomic_json(pilot_dir / 'evaluation.json', evaluation)
    return pilot_dir


def test_query_cache_records_metadata_and_enforces_cached_only(synthetic_library, monkeypatch):
    lib, _ = synthetic_library
    calls = fake_openai(monkeypatch, lib.state)
    approve(lib, 'openai')
    sem.build_index(lib)
    before = len(calls)

    # First OpenAI query caches vector + metadata sidecar.
    first = sem.search(lib, 'copper birds beside the river')
    assert first
    assert len(calls) == before + 1
    info = ev.inspect_query_cache(lib)
    assert info['cached_vector_files'] == 1
    assert info['indexed_query_records'] == 1
    assert info['unindexed_cached_vectors'] == 0

    # Cached-only search succeeds for the cached query with zero API calls.
    monkeypatch.setattr(provider, 'embed_openai', lambda *a, **kw: pytest.fail('Paid OpenAI API called during cached-only search'))
    cached_hits = sem.search(lib, 'copper birds beside the river', cached_only=True)
    assert cached_hits == first

    # Cached-only search raises CachedQueryMissing for an uncached query without calling OpenAI.
    with pytest.raises(sem.CachedQueryMissing, match='cached-only'):
        sem.search(lib, 'brand new uncached query', cached_only=True)

    # Context manager also blocks Library.search from issuing paid calls.
    with sem.cached_only_queries(True):
        result = lib.search('brand new uncached query')
    assert any('unavailable' in w.lower() or 'cached-only' in w.lower() for w in result['warnings'])


def test_candidate_extraction_deduplicates_tracks_unindexed_and_preserves_judgments(synthetic_library, tmp_path, monkeypatch):
    lib, passages = synthetic_library
    approve(lib, 'local')
    sem.build_index(lib)
    sem.search(lib, 'copper birds beside the river')
    sem.search(lib, 'Matthew 5:3-12')

    # Add a synthetic pre-existing hash-only .npy vector without metadata sidecar.
    queries_root = lib.state / 'semantic' / 'queries'
    config_dir = next(p for p in queries_root.iterdir() if p.is_dir())
    orphan_vec = config_dir / ('0' * 64 + '.npy')
    provider._save_vectors(orphan_vec, np.ones((1, 384), dtype=np.float32))

    # Add an external local text/jsonl source with duplicates and new questions.
    txt_file = tmp_path / 'more_queries.txt'
    txt_file.write_text('# comment\n  Copper   Birds beside the river \nHow does liturgy shape communal memory?\nJulian of Norwich\n', encoding='utf-8')

    # Prove candidate extraction makes zero paid OpenAI calls.
    monkeypatch.setattr(provider, 'embed_openai', lambda *a, **kw: pytest.fail('Candidate extraction made paid API call'))

    summary = ev.extract_candidates(lib, sources=[txt_file], limit=100, seed=42)
    assert summary['added'] == 4
    assert summary['candidates_discovered'] == 4
    assert summary['cache_inspection']['unindexed_cached_vectors'] == 1
    assert summary['cache_inspection']['indexed_query_records'] == 2

    listing = ev.list_queries(lib, status='all')
    by_text = {q['query']: q for q in listing['queries']}
    assert by_text['Matthew 5:3-12']['query_type'] == 'scripture'
    assert by_text['How does liturgy shape communal memory?']['query_type'] == 'conceptual'
    assert by_text['Julian of Norwich']['query_type'] == 'entity'
    assert by_text['copper birds beside the river']['has_cached_embedding'] is True
    assert by_text['copper birds beside the river']['candidates']

    # Approve one judgment, then re-run extract_candidates(merge=True) and confirm nothing is overwritten.
    target = by_text['copper birds beside the river']
    ev.update_judgment(
        lib,
        target['id'],
        add_relevant=[passages['Water and memory']['id']],
        status='approved',
        notes='Spot-checked by reviewer.',
    )
    second = ev.extract_candidates(lib, sources=[txt_file], limit=100, seed=42, merge=True)
    assert second['added'] == 0
    assert second['skipped_existing'] == 4
    reloaded = ev.get_query(lib, target['id'])['query']
    assert reloaded['status'] == 'approved'
    assert reloaded['notes'] == 'Spot-checked by reviewer.'
    assert reloaded['relevant_passage_ids'] == [passages['Water and memory']['id']]


def test_judgment_validation_mutual_exclusion_and_optimistic_concurrency(synthetic_library):
    lib, passages = synthetic_library
    water_id = passages['Water and memory']['id']
    liturgy_id = passages['Liturgy and attention']['id']

    added = ev.add_query(lib, 'copper birds beside the river')
    qid = added['query']['id']
    v1 = added['version']

    # Cannot approve answerable query with zero relevant passages.
    with pytest.raises(ValueError, match='relevant passage'):
        ev.update_judgment(lib, qid, status='approved', expected_version=v1)

    # Mark water relevant, liturgy not relevant; then flip water to not_relevant -> mutual exclusion.
    step2 = ev.update_judgment(lib, qid, add_relevant=[water_id], add_not_relevant=[liturgy_id], expected_version=v1)
    assert step2['query']['relevant_passage_ids'] == [water_id]
    assert step2['query']['not_relevant_passage_ids'] == [liturgy_id]
    assert step2['query']['relevant_section_ids'] == [passages['Water and memory']['section_id']]

    # Stale version raises EvaluationConflictError.
    with pytest.raises(ev.EvaluationConflictError):
        ev.update_judgment(lib, qid, notes='Stale edit', expected_version=v1)

    step3 = ev.update_judgment(lib, qid, add_not_relevant=[water_id], expected_version=step2['version'])
    assert step3['query']['relevant_passage_ids'] == []
    assert water_id in step3['query']['not_relevant_passage_ids']

    # Approving a no_support question requires empty relevant_passage_ids.
    ns = ev.add_query(lib, 'quantum horticulture in medieval Spain', query_type='no_support')
    with pytest.raises(ValueError, match='no_support'):
        ev.update_judgment(lib, ns['query']['id'], add_relevant=[water_id])
    approved_ns = ev.update_judgment(lib, ns['query']['id'], status='approved', expected_version=ns['version'])
    assert approved_ns['query']['status'] == 'approved'
    assert approved_ns['query']['relevant_passage_ids'] == []


def test_pilot_baseline_import_is_strictly_readonly_and_omits_private_queries(synthetic_library):
    lib, _ = synthetic_library
    pilot_dir = _write_synthetic_pilot(lib)
    before = _snapshot_tree(pilot_dir)

    baseline = ev.import_pilot_baseline(lib, save=True, resamples=200, seed=7)
    assert _snapshot_tree(pilot_dir) == before
    assert baseline['frozen_pilot_untouched'] is True
    assert baseline['engines']['exact']['reported_metrics']['mrr_at_10'] == pytest.approx(0.73)
    assert baseline['engines']['local']['reported_metrics']['mrr_at_10'] == pytest.approx(0.51)
    assert baseline['engines']['openai']['reported_metrics']['mrr_at_10'] == pytest.approx(0.70)
    assert baseline['engines']['exact']['derived_overall']['mrr']['mean'] == pytest.approx((14 + 2) / 22, abs=1e-5)
    assert set(baseline['engines']['exact']['by_query_type']) == {'direct', 'connection'}

    saved_text = (lib.state / 'evaluation' / 'baseline-pilot.json').read_text(encoding='utf-8')
    assert 'synthetic pilot question' not in saved_text
    assert ev.load_pilot_baseline(lib)['source_sha256'] == baseline['source_sha256']

    # Extracting with include_pilot=True also leaves pilot_dir completely untouched.
    ev.extract_candidates(lib, include_pilot=True, limit=50, populate_candidates=False)
    assert _snapshot_tree(pilot_dir) == before


def test_harness_metrics_bootstrap_cis_per_type_and_paired_comparisons(synthetic_library):
    lib, passages = synthetic_library
    p_water = passages['Water and memory']['id']
    p_matt = passages['Matthew 5:3-12']['id']
    p_lit = passages['Liturgy and attention']['id']
    p_jul = passages['Julian of Norwich']['id']

    for text_q, qtype, rel in [
        ('copper birds beside the river', 'direct', [p_water]),
        ('Matthew 5:3-12 beatitudes', 'scripture', [p_matt]),
        ('how does liturgy shape communal memory', 'conceptual', [p_lit]),
        ('Julian of Norwich hazelnut', 'entity', [p_jul]),
        ('unanswerable topic absent from books', 'no_support', []),
    ]:
        ev.add_query(lib, text_q, query_type=qtype, relevant_passage_ids=rel, status='approved', populate_candidates=False)

    # Engine A: hits direct@1, scripture@2, conceptual@5, entity=miss, no_support=1 direct hit
    # -> Answerable MRR = (1 + 0.5 + 0.2 + 0) / 4 = 0.425
    # -> Hit@1 = 0.25, Hit@3 = 0.50, Hit@5 = 0.75, Hit@10 = 0.75
    def engine_a(_lib, query, top_k, _opts):
        if 'copper' in query:
            return ev.RetrievalResponse(hits=[ev.RetrievalHit(p_water), ev.RetrievalHit(p_lit)], direct_count=2)
        if 'Matthew' in query:
            return ev.RetrievalResponse(hits=[ev.RetrievalHit(p_water), ev.RetrievalHit(p_matt)], direct_count=2)
        if 'liturgy' in query:
            return ev.RetrievalResponse(hits=[ev.RetrievalHit(p_water), ev.RetrievalHit(p_matt), ev.RetrievalHit(p_jul), ev.RetrievalHit('other_1'), ev.RetrievalHit(p_lit)], direct_count=5)
        if 'Julian' in query:
            return ev.RetrievalResponse(hits=[ev.RetrievalHit(p_water)], direct_count=1)
        return ev.RetrievalResponse(hits=[ev.RetrievalHit(p_water)], direct_count=1)

    # Engine B (simulating hybrid fusion + rerank): hits all 4 at rank 1, abstains on no_support!
    def engine_b(_lib, query, top_k, _opts):
        if 'copper' in query:
            return ev.RetrievalResponse(hits=[ev.RetrievalHit(p_water)], direct_count=1)
        if 'Matthew' in query:
            return ev.RetrievalResponse(hits=[ev.RetrievalHit(p_matt)], direct_count=1)
        if 'liturgy' in query:
            return ev.RetrievalResponse(hits=[ev.RetrievalHit(p_lit)], direct_count=1)
        if 'Julian' in query:
            return ev.RetrievalResponse(hits=[ev.RetrievalHit(p_jul)], direct_count=1)
        return ev.RetrievalResponse(hits=[], direct_count=0)

    _write_synthetic_pilot(lib)
    ev.import_pilot_baseline(lib, save=True, resamples=100, seed=11)

    custom = {
        'baseline_a': ev.EngineSpec('baseline_a', 'Synthetic baseline A', engine_a, local_only=True),
        'candidate_b': ev.EngineSpec('candidate_b', 'Synthetic hybrid reranker B', engine_b, local_only=True, metadata={'reranker': 'synthetic-v1'}),
    }
    report1 = ev.evaluate_golden_set(lib, engines=['baseline_a', 'candidate_b'], custom_engines=custom, resamples=500, seed=12345)
    report2 = ev.evaluate_golden_set(lib, engines=['baseline_a', 'candidate_b'], custom_engines=custom, resamples=500, seed=12345)

    a_overall = report1['engines']['baseline_a']['overall']
    assert a_overall['answerable_queries'] == 4
    assert a_overall['evaluated_queries'] == 4
    assert a_overall['mrr']['mean'] == pytest.approx(0.425)
    assert a_overall['hit_at']['1']['mean'] == pytest.approx(0.25)
    assert a_overall['hit_at']['3']['mean'] == pytest.approx(0.50)
    assert a_overall['hit_at']['5']['mean'] == pytest.approx(0.75)
    assert a_overall['hit_at']['10']['mean'] == pytest.approx(0.75)
    assert 0.0 <= a_overall['mrr']['ci_low'] <= a_overall['mrr']['mean'] <= a_overall['mrr']['ci_high'] <= 1.0
    assert report1['engines']['baseline_a']['no_support']['abstain_rate']['mean'] == pytest.approx(0.0)
    assert report1['engines']['candidate_b']['overall']['mrr']['mean'] == pytest.approx(1.0)
    assert report1['engines']['candidate_b']['no_support']['abstain_rate']['mean'] == pytest.approx(1.0)

    # Deterministic seed gives identical CIs across runs.
    assert report1['engines']['baseline_a']['overall']['mrr'] == report2['engines']['baseline_a']['overall']['mrr']
    assert report1['comparisons'][0]['mrr_delta'] == report2['comparisons'][0]['mrr_delta']
    assert report1['comparisons'][0]['mrr_delta']['mean'] == pytest.approx(0.575)
    assert report1['comparisons'][0]['mrr_wins'] == 3
    assert report1['comparisons'][0]['mrr_ties'] == 1
    assert report1['comparisons'][0]['mrr_losses'] == 0

    # Per-query-type breakdowns present for every answerable query type.
    assert set(report1['engines']['baseline_a']['by_query_type']) == {'direct', 'scripture', 'conceptual', 'entity'}
    assert report1['baseline_reference']['engines']['exact']['reported_metrics']['mrr_at_10'] == pytest.approx(0.73)
    assert report1['paid_requests_made'] == 0

    # Private report storage and path-traversal rejection.
    assert Path(report1['report_path']).parent == lib.state / 'evaluation' / 'reports'
    assert ev.load_report(lib)['report_id'] == report2['report_id']
    assert ev.load_report(lib, report1['report_id'])['report_id'] == report1['report_id']
    assert len(ev.list_reports(lib)) == 2
    with pytest.raises(ValueError, match='Invalid evaluation report ID'):
        ev.load_report(lib, '../golden-set')


def test_harness_never_makes_paid_openai_calls_by_default(synthetic_library, monkeypatch):
    lib, passages = synthetic_library
    fake_openai(monkeypatch, lib.state)
    approve(lib, 'openai')
    sem.build_index(lib)
    # Cache only ONE of two queries.
    sem.search(lib, 'copper birds beside the river')

    ev.add_query(lib, 'copper birds beside the river', query_type='direct', relevant_passage_ids=[passages['Water and memory']['id']], status='approved', populate_candidates=False)
    ev.add_query(lib, 'uncached evaluation query', query_type='direct', relevant_passage_ids=[passages['Julian of Norwich']['id']], status='approved', populate_candidates=False)

    monkeypatch.setattr(provider, 'embed_openai', lambda *a, **kw: pytest.fail('Evaluation harness made an unexpected paid OpenAI call'))
    report = ev.evaluate_golden_set(lib, engines=['exact', 'semantic', 'combined'], resamples=100, seed=9)
    assert report['paid_requests_made'] == 0
    assert report['engines']['exact']['overall']['evaluated_queries'] == 2
    assert report['engines']['semantic']['overall']['evaluated_queries'] == 1
    assert report['engines']['semantic']['overall']['uncached_queries'] == 1
    assert report['engines']['combined']['overall']['evaluated_queries'] == 1
    assert report['engines']['combined']['overall']['uncached_queries'] == 1
    assert any('uncached' in w.lower() for w in report['warnings'])

    with pytest.raises(sem.CachedQueryMissing):
        ev.evaluate_golden_set(lib, engines=['semantic'], strict=True, save=False)


def test_bootstrap_ci_edge_cases():
    empty = ev.bootstrap_ci([])
    assert empty['mean'] is None and empty['ci_low'] is None and empty['n'] == 0
    single = ev.bootstrap_ci([0.5])
    assert single['mean'] == 0.5 and single['ci_low'] == 0.5 and single['ci_high'] == 0.5 and single['n'] == 1
    assert ev.bootstrap_ci([0.0, 1.0, 0.5, 1.0], resamples=500, seed=99) == ev.bootstrap_ci([0.0, 1.0, 0.5, 1.0], resamples=500, seed=99)
    with pytest.raises(ValueError):
        ev.bootstrap_ci([0.5, 1.0], resamples=True)
    with pytest.raises(ValueError):
        ev._dedupe_ids([None], 'relevant passage ID')  # type: ignore[list-item]
    with pytest.raises(ValueError):
        ev._dedupe_ids([True], 'relevant passage ID')  # type: ignore[list-item]


def test_cli_eval_commands_and_interactive_review(synthetic_library, capsys):
    lib, passages = synthetic_library
    _write_synthetic_pilot(lib)

    def run_cmd(*args):
        return cli_run(parser().parse_args(['--root', str(lib.root), 'eval', *args, '--json']))

    st = run_cmd('status')
    assert st['total_queries'] == 0
    assert st['cache']['pilot_baseline_available'] is True

    imported = run_cmd('baseline', '--import', '--resamples', '100')
    assert imported['engines']['openai']['reported_metrics']['mrr_at_10'] == pytest.approx(0.70)

    added = run_cmd('add', 'copper birds beside the river', '--query-type', 'direct')
    qid = added['query']['id']
    shown = run_cmd('show', qid)
    assert shown['query']['candidates']

    # Exercise accessible keyboard interactive review loop.
    answers = iter(['r 1', 'm Verified in CLI review', 'a'])
    transcript: list[str] = []
    review_result = evaluation_cli.interactive_review(
        lib,
        status='pending',
        input_fn=lambda _prompt: next(answers),
        output_fn=transcript.append,
    )
    assert review_result['approved'] == 1
    assert any('Copper birds' in line or 'River Voices' in line for line in transcript)

    report = run_cmd('run', '--engine', 'exact', '--resamples', '100')
    assert report['engines']['exact']['overall']['evaluated_queries'] == 1
    assert report['engines']['exact']['overall']['hit_at']['1']['mean'] == pytest.approx(1.0)
    assert report['paid_requests_made'] == 0

    listed_reports = run_cmd('report', '--list')
    assert len(listed_reports['reports']) == 1

    # Human-readable plain-text report works cleanly via CLI main without --json.
    import sys
    old_argv = sys.argv
    try:
        sys.argv = ['library', '--root', str(lib.root), 'eval', 'report']
        assert cli_main() == 0
    finally:
        sys.argv = old_argv
    out = capsys.readouterr().out
    assert 'Evaluation report' in out
    assert 'Engine exact' in out
    assert 'Frozen pilot baseline reference' in out


def test_explicit_sections_preserved_and_approval_validated_on_final_judgments(synthetic_library):
    lib, passages = synthetic_library
    p_water = passages['Water and memory']['id']
    s_water = passages['Water and memory']['section_id']
    s_explicit = passages['Julian of Norwich']['section_id']

    # Explicit section judgment S1 survives adding a relevant passage in section S2.
    added = ev.add_query(lib, 'explicit section test', relevant_section_ids=[s_explicit], status='approved', populate_candidates=False)
    qid = added['query']['id']
    updated = ev.update_judgment(lib, qid, add_relevant=[p_water], expected_version=added['version'])
    assert s_explicit in updated['query']['explicit_relevant_section_ids']
    assert set(updated['query']['relevant_section_ids']) == {s_explicit, s_water}

    # Removing the passage leaves the explicit section valid for approval.
    kept_section = ev.update_judgment(lib, qid, remove_relevant=[p_water], expected_version=updated['version'])
    assert kept_section['query']['status'] == 'approved'
    assert kept_section['query']['relevant_section_ids'] == [s_explicit]

    # Removing the ONLY relevant passage (no explicit section) from an approved question must fail.
    passage_only = ev.add_query(lib, 'passage only approval', relevant_passage_ids=[p_water], status='approved', populate_candidates=False)
    with pytest.raises(ValueError, match='relevant passage or section'):
        ev.update_judgment(lib, passage_only['query']['id'], remove_relevant=[p_water], expected_version=passage_only['version'])
    assert ev.get_query(lib, passage_only['query']['id'])['query']['relevant_passage_ids'] == [p_water]


def test_non_finite_pilot_metrics_rejected_preserving_existing_baseline(synthetic_library, tmp_path):
    lib, _ = synthetic_library
    _write_synthetic_pilot(lib)
    first = ev.import_pilot_baseline(lib, save=True, resamples=50, seed=1)
    bad_path = tmp_path / 'bad-pilot.json'
    bad_path.write_text('{"metrics": {"exact": {"mrr_at_10": NaN, "answerable_queries": 22}}}', encoding='utf-8')
    with pytest.raises(ValueError, match='finite'):
        ev.import_pilot_baseline(lib, source_path=bad_path, save=True)
    assert ev.load_pilot_baseline(lib)['source_sha256'] == first['source_sha256']


def test_cutoff_exceeding_engine_limit_non_merge_version_and_section_rank_alignment(synthetic_library, tmp_path):
    lib, passages = synthetic_library
    p_water = passages['Water and memory']['id']
    s_julian = passages['Julian of Norwich']['section_id']

    src = tmp_path / 'qs.txt'
    src.write_text('copper birds beside the river\n', encoding='utf-8')
    first = ev.extract_candidates(lib, sources=[src], populate_candidates=False)
    assert first['version'] == 1
    replaced = ev.extract_candidates(lib, sources=[src], populate_candidates=False, merge=False)
    assert replaced['version'] == 2
    qid = ev.list_queries(lib, status='all')['queries'][0]['id']
    with pytest.raises(ev.EvaluationConflictError):
        ev.update_judgment(lib, qid, notes='stale', expected_version=1)

    ev.update_judgment(lib, qid, relevant_section_ids=[s_julian], status='approved', expected_version=replaced['version'])
    # Cutoff k=50 exceeds exact engine's supported limit (30).
    with pytest.raises(ValueError, match='supported limit'):
        ev.evaluate_golden_set(lib, engines=['exact'], ks=(1, 50), save=False)

    # First hit has no section_id, second hit has gold section -> rank MUST be 2 (Hit@1=0, MRR=0.5).
    def sparse_sections(_lib, _query, _top_k, _opts):
        return ev.RetrievalResponse(hits=[
            ev.RetrievalHit(passage_id=p_water, section_id=None),
            ev.RetrievalHit(passage_id='passage_rank2', section_id=s_julian),
        ])

    report = ev.evaluate_golden_set(
        lib,
        engines=['sparse'],
        custom_engines={'sparse': ev.EngineSpec('sparse', 'Sparse sections', sparse_sections, local_only=True)},
        resamples=100,
        save=False,
    )
    overall = report['engines']['sparse']['overall']
    assert overall['hit_at']['1']['mean'] == pytest.approx(0.0)
    assert overall['hit_at']['3']['mean'] == pytest.approx(1.0)
    assert overall['mrr']['mean'] == pytest.approx(0.5)


def test_sidecar_oserror_does_not_break_semantic_search_and_exact_spacing_preserved(synthetic_library, monkeypatch):
    lib, passages = synthetic_library
    approve(lib, 'local')
    sem.build_index(lib)

    # Sidecar OSError must not fail retrieval or drop the saved .npy vector.
    orig_atomic = sem.atomic_json
    sidecar_fault_hit = False

    def fail_sidecar(path, data):
        nonlocal sidecar_fault_hit
        if Path(path).suffix == '.json' and 'queries' in Path(path).parts:
            sidecar_fault_hit = True
            raise OSError('Simulated read-only sidecar')
        return orig_atomic(path, data)

    monkeypatch.setattr(sem, 'atomic_json', fail_sidecar)
    hits = sem.search(lib, 'copper  birds')
    assert hits
    assert sidecar_fault_hit is True

    # Restore atomic_json so sidecar records exact double-spaced query string.
    monkeypatch.setattr(sem, 'atomic_json', orig_atomic)
    assert sem.search(lib, 'copper  birds') == hits
    extracted = ev.extract_candidates(lib, cached_only_candidates=True, populate_candidates=False)
    assert extracted['added'] == 1
    saved_q = ev.list_queries(lib, status='all')['queries'][0]
    assert saved_q['query'] == 'copper  birds'
    assert saved_q['has_cached_embedding'] is True


def test_combined_fallback_engine_switch_concurrent_budget_and_generation_change(synthetic_library, monkeypatch):
    import threading
    from book_library.budget import Budget
    from book_library.public_config import accept_budget

    lib, passages = synthetic_library
    p_water = passages['Water and memory']['id']
    ev.add_query(lib, 'copper birds beside the river', query_type='direct', relevant_passage_ids=[p_water], status='approved', populate_candidates=False)

    # Concurrent budget reservation on another thread must NOT inflate exact evaluation's paid_requests_made.
    accept_budget(lib, initial_usd='10', monthly_usd='10', timezone='America/Chicago', approval_evidence='Test')

    def exact_with_concurrent_ledger(library, query, top_k, options):
        t = threading.Thread(target=lambda: Budget(library.state).reserve(100, 'monthly'))
        t.start()
        t.join()
        return ev._run_exact_engine(library, query, top_k, options)

    rep_concurrent = ev.evaluate_golden_set(
        lib,
        engines=['concurrent'],
        custom_engines={'concurrent': ev.EngineSpec('concurrent', 'Concurrent ledger check', exact_with_concurrent_ledger, local_only=True)},
        resamples=50,
        save=False,
    )
    assert rep_concurrent['paid_requests_made'] == 0

    # Mid-run index rebuild must record multiple observed generations and warn instead of misattributing.
    def exact_with_rebuild(library, query, top_k, options):
        res = ev._run_exact_engine(library, query, top_k, options)
        library.sync(rebuild=True, semantic=False)
        return res

    rep_gen = ev.evaluate_golden_set(
        lib,
        engines=['gen_shift'],
        custom_engines={'gen_shift': ev.EngineSpec('gen_shift', 'Generation shift', exact_with_rebuild, local_only=True)},
        resamples=50,
        save=False,
    )
    assert rep_gen['exact_generation'] is None
    assert len(rep_gen['observed_exact_generations']) == 2
    assert any('generation changed' in w.lower() for w in rep_gen['warnings'])

    # Missing ANN file on approved semantic index must fail combined row (never score exact-only fallback as ok).
    fake_openai(monkeypatch, lib.state)
    approve(lib, 'openai')
    info = sem.build_index(lib)
    assert sem.is_sharded_generation(info)
    first_index = next(iter(info['works'].values()))['index_file']
    (lib.state / 'semantic' / first_index).unlink()
    monkeypatch.setattr(provider, 'embed_openai', lambda *a, **kw: pytest.fail('Paid OpenAI called'))
    rep_broken = ev.evaluate_golden_set(lib, engines=['combined'], resamples=50, save=False)
    assert rep_broken['engines']['combined']['overall']['evaluated_queries'] == 0
    assert rep_broken['engines']['combined']['overall']['errored_queries'] == 1
    assert rep_broken['paid_requests_made'] == 0

    # paid_queries_allowed(False) overrides allow_paid=True inside semantic_library.search and blocks uncached OpenAI calls.
    sem.build_index(lib, force=True)
    with sem.paid_queries_allowed(False):
        with pytest.raises(sem.CachedQueryMissing):
            sem.search(lib, 'brand new query under guard', allow_paid=True)


def test_explicit_sections_preserved_on_import_and_clearable_via_cli_and_review(synthetic_library, tmp_path):
    lib, passages = synthetic_library
    p_water = passages['Water and memory']['id']
    s_water = passages['Water and memory']['section_id']
    s_julian = passages['Julian of Norwich']['section_id']
    s_liturgy = passages['Liturgy and attention']['section_id']

    # Imported query with BOTH a relevant passage (in s_water) and an extra non-derived section (s_julian)
    # must preserve s_julian in explicit_relevant_section_ids across normalization and subsequent edits.
    ext = tmp_path / 'imported-mixed.json'
    ext.write_text(json.dumps([
        {
            'query': 'mixed passage and section evidence',
            'query_type': 'direct',
            'relevant_passage_ids': [p_water],
            'relevant_section_ids': [s_water, s_julian],
        },
        {
            'query': 'section only imported question',
            'query_type': 'conceptual',
            'relevant_passage_ids': [],
            'relevant_section_ids': [s_julian],
        },
    ]), encoding='utf-8')
    ev.extract_candidates(lib, sources=[ext], populate_candidates=False)
    queries = {q['query']: q for q in ev.list_queries(lib, status='all')['queries']}
    mixed = queries['mixed passage and section evidence']
    assert mixed['explicit_relevant_section_ids'] == [s_julian]
    assert set(mixed['relevant_section_ids']) == {s_water, s_julian}

    # First edit (notes only) must NOT drop s_julian, and removing p_water must keep s_julian while clearing s_water.
    v = ev.load_golden_set(lib)['version']
    after_note = ev.update_judgment(lib, mixed['id'], notes='Checked once', expected_version=v)
    assert after_note['query']['explicit_relevant_section_ids'] == [s_julian]
    after_rm_passage = ev.update_judgment(lib, mixed['id'], remove_relevant=[p_water], expected_version=after_note['version'])
    assert after_rm_passage['query']['relevant_passage_ids'] == []
    assert after_rm_passage['query']['explicit_relevant_section_ids'] == [s_julian]
    assert after_rm_passage['query']['relevant_section_ids'] == [s_julian]

    # CLI `eval judge --relevant-section` is additive, and `--clear-relevant-section` removes explicit sections.
    args_add_sec = parser().parse_args([
        '--root', str(lib.root), 'eval', 'judge', mixed['id'],
        '--relevant-section', s_liturgy,
        '--json',
    ])
    res_add_sec = cli_run(args_add_sec)
    assert res_add_sec['query']['explicit_relevant_section_ids'] == [s_julian, s_liturgy]

    args_clear_sec = parser().parse_args([
        '--root', str(lib.root), 'eval', 'judge', mixed['id'],
        '--clear-relevant-section', s_julian,
        '--clear-relevant-section', s_liturgy,
        '--query-type', 'no_support',
        '--status', 'approved',
        '--json',
    ])
    res_clear_sec = cli_run(args_clear_sec)
    assert res_clear_sec['query']['explicit_relevant_section_ids'] == []
    assert res_clear_sec['query']['relevant_section_ids'] == []
    assert res_clear_sec['query']['query_type'] == 'no_support'
    assert res_clear_sec['query']['status'] == 'approved'

    # Interactive terminal review displays explicit sections and supports `cs` to clear them before `t no_support`.
    sec_only = queries['section only imported question']
    commands = iter(['cs', 't no_support', 'a'])
    transcript: list[str] = []
    summary = evaluation_cli.interactive_review(
        lib,
        status='pending',
        input_fn=lambda _: next(commands),
        output_fn=transcript.append,
    )
    assert summary['approved'] == 1
    assert any(s_julian in line for line in transcript)
    updated_sec = ev.get_query(lib, sec_only['id'])['query']
    assert updated_sec['explicit_relevant_section_ids'] == []
    assert updated_sec['query_type'] == 'no_support'
    assert updated_sec['status'] == 'approved'


def test_baseline_validation_symlink_rejection_and_no_support_error_rows(synthetic_library, tmp_path):
    lib, passages = synthetic_library
    pilot_dir = _write_synthetic_pilot(lib)

    # Invalid ks, resamples, confidence_level must be rejected cleanly by import_pilot_baseline.
    for bad_ks in ((), (0,), (-5,), (201,), (True,)):
        with pytest.raises(ValueError, match='Top-k cutoffs'):
            ev.import_pilot_baseline(lib, ks=bad_ks, save=False)
    with pytest.raises(ValueError, match='Confidence level'):
        ev.import_pilot_baseline(lib, confidence_level=1.0, save=False)
    with pytest.raises(ValueError, match='Bootstrap resamples'):
        ev.import_pilot_baseline(lib, resamples=-1, save=False)

    # Metrics object whose values are all non-dicts must raise ValueError (never save empty engines).
    bad_metrics = tmp_path / 'bad-metrics.json'
    bad_metrics.write_text(json.dumps({'metrics': {'exact': 'invalid', 'openai': 123}}), encoding='utf-8')
    with pytest.raises(ValueError, match='no valid engine metric'):
        ev.import_pilot_baseline(lib, source_path=bad_metrics, save=False)

    # Symlinks must be rejected BEFORE `.resolve()` across external source, pilot baseline, and report loader.
    real_source = tmp_path / 'real-queries.txt'
    real_source.write_text('copper birds beside the river\n', encoding='utf-8')
    symlink_source = tmp_path / 'link-queries.txt'
    symlink_source.symlink_to(real_source)
    with pytest.raises(ValueError, match='ordinary file'):
        ev.extract_candidates(lib, sources=[symlink_source], populate_candidates=False)

    symlink_pilot = tmp_path / 'link-pilot.json'
    symlink_pilot.symlink_to(pilot_dir / 'evaluation.json')
    with pytest.raises(ValueError, match='symbolic link'):
        ev.import_pilot_baseline(lib, source_path=symlink_pilot, save=False)

    # Saved report loader must also reject a symlink inside `.library/evaluation/reports/`.
    ev.add_query(
        lib,
        'copper birds beside the river',
        query_type='direct',
        relevant_passage_ids=[passages['Water and memory']['id']],
        status='approved',
        populate_candidates=False,
    )
    saved_report = ev.evaluate_golden_set(lib, engines=['exact'], resamples=20, save=True)
    real_report_path = lib.state / 'evaluation' / 'reports' / f"{saved_report['report_id']}.json"
    symlink_report_id = 'eval_0123456789abcdef0123'
    (lib.state / 'evaluation' / 'reports' / f'{symlink_report_id}.json').symlink_to(real_report_path)
    with pytest.raises(ev.EvaluationNotFoundError):
        ev.load_report(lib, symlink_report_id)

    # Uncached and errored `no_support` detail rows must set `'abstained': None` (never `True`).
    ev.add_query(lib, 'completely absent topic', query_type='no_support', status='approved', populate_candidates=False)

    def uncached_engine(library, query, top_k, options):
        raise sem.CachedQueryMissing('Query vector not cached.')

    def failing_engine(library, query, top_k, options):
        raise RuntimeError('Simulated retrieval error.')

    rep = ev.evaluate_golden_set(
        lib,
        engines=['uncached_eng', 'failing_eng'],
        custom_engines={
            'uncached_eng': ev.EngineSpec('uncached_eng', 'Uncached test', uncached_engine, local_only=False),
            'failing_eng': ev.EngineSpec('failing_eng', 'Failing test', failing_engine, local_only=True),
        },
        query_types=('no_support',),
        resamples=20,
        save=False,
    )
    by_engine = {row['engine']: row for row in rep['details']}
    assert by_engine['uncached_eng']['status'] == 'uncached'
    assert by_engine['uncached_eng']['abstained'] is None
    assert by_engine['failing_eng']['status'] == 'error'
    assert by_engine['failing_eng']['abstained'] is None
    assert rep['engines']['uncached_eng']['no_support']['evaluated_queries'] == 0
    assert rep['engines']['uncached_eng']['no_support']['uncached_queries'] == 1
    assert rep['engines']['failing_eng']['no_support']['errored_queries'] == 1


def test_custom_engine_paid_guard_nested_tracking_and_runner_edge_cases(synthetic_library, monkeypatch):
    from book_library.budget import Budget, track_requests
    from book_library.public_config import accept_budget

    lib, passages = synthetic_library
    p_water = passages['Water and memory']['id']
    p_julian = passages['Julian of Norwich']['id']

    # Nested track_requests() increments BOTH outer and inner counters cleanly.
    accept_budget(lib, initial_usd='10', monthly_usd='10', timezone='America/Chicago', approval_evidence='Test')
    with track_requests() as outer:
        with track_requests() as inner:
            Budget(lib.state).reserve(50, 'monthly')
    assert inner['requests'] == 1
    assert outer['requests'] == 1

    # Custom engines running inside evaluate_golden_set(allow_paid=False) have paid_queries_allowed(False) enforced.
    fake_openai(monkeypatch, lib.state)
    approve(lib, 'openai')
    sem.build_index(lib)
    monkeypatch.setattr(provider, 'embed_openai', lambda *a, **kw: pytest.fail('Custom engine triggered paid OpenAI'))

    ev.add_query(lib, 'brand new uncached custom question', query_type='direct', relevant_passage_ids=[p_water], status='approved', populate_candidates=False)
    ev.add_query(lib, 'absent topic for default direct count', query_type='no_support', status='approved', populate_candidates=False)

    observed_guard: list[bool] = []

    def custom_semantic_caller(library, query, top_k, options):
        observed_guard.append(sem._ALLOW_PAID_QUERIES.get())
        hits = sem.search(library, query, limit=top_k, allow_paid=True)
        return [item['passage_id'] for item in hits]

    rep_guard = ev.evaluate_golden_set(
        lib,
        engines=['custom_sem'],
        custom_engines={'custom_sem': ev.EngineSpec('custom_sem', 'Custom semantic', custom_semantic_caller, local_only=False)},
        resamples=20,
        allow_paid=False,
        save=False,
    )
    assert observed_guard and all(flag is False for flag in observed_guard)
    assert rep_guard['paid_requests_made'] == 0
    assert rep_guard['engines']['custom_sem']['overall']['uncached_queries'] == 1

    # Enclosing paid_queries_allowed(False) cannot be weakened by evaluate_golden_set(..., allow_paid=True).
    observed_nested: list[bool] = []
    with sem.paid_queries_allowed(False):
        ev.evaluate_golden_set(
            lib,
            engines=['nested_guard'],
            custom_engines={'nested_guard': ev.EngineSpec('nested_guard', 'Nested guard', lambda _l, _q, _k, opts: (observed_nested.append(sem._ALLOW_PAID_QUERIES.get()), [])[1])},
            resamples=0,
            allow_paid=True,
            save=False,
        )
    assert observed_nested and all(flag is False for flag in observed_nested)

    # Default RetrievalResponse(hits=[]) with direct_count=None works on no_support without TypeError.
    rep_ns = ev.evaluate_golden_set(
        lib,
        engines=['default_ns'],
        custom_engines={'default_ns': ev.EngineSpec('default_ns', 'Default direct_count', lambda _l, _q, _k, _o: ev.RetrievalResponse(hits=[]))},
        query_types=('no_support',),
        resamples=0,
        save=False,
    )
    ns_summary = rep_ns['engines']['default_ns']['no_support']
    assert ns_summary['evaluated_queries'] == 1
    assert ns_summary['mean_direct_hits'] == pytest.approx(0.0)
    assert ns_summary['abstain_rate']['mean'] == pytest.approx(1.0)

    # Unjudged pending answerable query must NOT call spec.runner and must raise under strict=True.
    ev.add_query(lib, 'unjudged pending question', query_type='direct', status='pending', populate_candidates=False)
    runner_calls = 0

    def counting_runner(_l, _q, _k, _o):
        nonlocal runner_calls
        runner_calls += 1
        return [p_water]

    rep_pending = ev.evaluate_golden_set(
        lib,
        engines=['counter'],
        custom_engines={'counter': ev.EngineSpec('counter', 'Counter', counting_runner)},
        statuses=('pending',),
        resamples=0,
        save=False,
    )
    assert runner_calls == 0
    assert rep_pending['engines']['counter']['overall']['errored_queries'] == 1
    with pytest.raises(ValueError, match='no relevant passage or section'):
        ev.evaluate_golden_set(
            lib,
            engines=['counter'],
            custom_engines={'counter': ev.EngineSpec('counter', 'Counter', counting_runner)},
            statuses=('pending',),
            strict=True,
            resamples=0,
            save=False,
        )
    assert runner_calls == 0

    # _run_combined_engine must only classify exact CachedQueryMissing phrasing as uncached, not arbitrary "cached-only" paths.
    monkeypatch.setattr(
        lib,
        'search',
        lambda *a, **kw: {
            'direct': [],
            'connections': [],
            'warnings': ['Semantic search unavailable: corrupt cache at /tmp/cached-only/index.npy'],
        },
    )
    with pytest.raises(RuntimeError, match='corrupt cache'):
        ev._run_combined_engine(lib, 'copper birds', 5, {'allow_paid': False})

    # _coerce_response deduplicates passage IDs BEFORE slicing to top_k.
    coerced = ev._coerce_response([p_water, p_water, p_julian], top_k=2)
    assert [h.passage_id for h in coerced.hits] == [p_water, p_julian]

    # Non-finite latency_ms or metadata is rejected (never writes NaN/Inf to saved JSON).
    rep_nan = ev.evaluate_golden_set(
        lib,
        engines=['nan_lat', 'inf_meta'],
        custom_engines={
            'nan_lat': ev.EngineSpec('nan_lat', 'NaN latency', lambda _l, _q, _k, _o: ev.RetrievalResponse(hits=[], latency_ms=float('nan'))),
            'inf_meta': ev.EngineSpec('inf_meta', 'Inf metadata', lambda _l, _q, _k, _o: ev.RetrievalResponse(hits=[], metadata={'bad': float('inf')})),
        },
        query_types=('direct',),
        resamples=0,
        save=True,
    )
    assert rep_nan['engines']['nan_lat']['overall']['errored_queries'] == 1
    assert rep_nan['engines']['inf_meta']['overall']['errored_queries'] == 1
    # Verify saved JSON contains zero NaN/Infinity tokens.
    raw_saved = (lib.state / 'evaluation' / 'latest-report.json').read_text(encoding='utf-8')
    parsed_strict = json.loads(raw_saved, parse_constant=lambda c: (_ for _ in ()).throw(ValueError(c)))
    assert parsed_strict['report_id'] == rep_nan['report_id']

    # Negative seed is rejected upfront across all entry points.
    with pytest.raises(ValueError, match='nonnegative integer'):
        ev.bootstrap_ci([0.5, 1.0], seed=-1)
    with pytest.raises(ValueError, match='nonnegative integer'):
        ev.extract_candidates(lib, seed=-1, populate_candidates=False)
    with pytest.raises(ValueError, match='nonnegative integer'):
        ev.evaluate_golden_set(lib, engines=['exact'], seed=-1, save=False)
    with pytest.raises(ValueError, match='nonnegative integer'):
        ev.import_pilot_baseline(lib, seed=-1, save=False)


def test_corrupt_sidecars_malformed_golden_set_surrogates_symlinks_and_cli_review_recovery(synthetic_library, tmp_path):
    lib, passages = synthetic_library
    p_water = passages['Water and memory']['id']

    # extract_candidates(include_pilot=True) must NOT report pilot_queries_available=True when .library/pilot is absent.
    ext_no_pilot = ev.extract_candidates(lib, include_pilot=True, populate_candidates=False)
    assert ext_no_pilot['cache_inspection']['pilot_queries_available'] is False

    # Lone UTF-16 surrogates rejected cleanly with ValueError (never raw UnicodeEncodeError).
    with pytest.raises(ValueError, match='UTF-8'):
        ev.add_query(lib, 'bad surrogate \ud800 query', populate_candidates=False)
    added = ev.add_query(lib, 'copper birds beside the river', relevant_passage_ids=[p_water], status='approved', populate_candidates=False)
    qid = added['query']['id']
    with pytest.raises(ValueError, match='UTF-8'):
        ev.update_judgment(lib, qid, notes='bad \ud800 note')

    # Corrupt optional sidecars (truncated baseline-pilot.json, null/missing-report_id/null-config latest-report.json)
    # raise ValueError on direct load, but evaluation_status / list_reports / evaluate_golden_set do NOT crash.
    eval_dir = lib.state / 'evaluation'
    (eval_dir / 'baseline-pilot.json').write_text('{truncated', encoding='utf-8')
    (eval_dir / 'latest-report.json').write_text('{"config": null}', encoding='utf-8')
    with pytest.raises(ValueError):
        ev.load_pilot_baseline(lib)
    with pytest.raises(ValueError):
        ev.load_report(lib)
    status = ev.evaluation_status(lib)
    assert status['baseline_imported'] is False
    assert status['baseline_error']
    assert status['latest_report_summary'] is None
    assert status['latest_report_error']
    assert len(status['warnings']) == 2

    # JSON null/[] in optional sidecars also rejected by direct loaders (not silently treated as absent).
    (eval_dir / 'baseline-pilot.json').write_text('null', encoding='utf-8')
    (eval_dir / 'latest-report.json').write_text('[]', encoding='utf-8')
    with pytest.raises(ValueError):
        ev.load_pilot_baseline(lib)
    with pytest.raises(ValueError):
        ev.load_report(lib)

    # evaluate_golden_set(include_baseline=True) degrades with warning on corrupt baseline instead of crashing.
    rep = ev.evaluate_golden_set(lib, engines=['exact'], resamples=0, include_baseline=True, save=False)
    assert rep['baseline_reference'] is None
    assert any('baseline reference' in w.lower() for w in rep['warnings'])

    # format_report_text omits fake [mean, mean] brackets when resamples=0 or n=1.
    text_no_ci = evaluation_cli.format_report_text(rep)
    assert '[' not in text_no_ci
    assert 'MRR=1.000' in text_no_ci

    # Corrupt report inside reports/ with config=null does not crash list_reports.
    reports_dir = eval_dir / 'reports'
    reports_dir.mkdir(parents=True, exist_ok=True)
    (reports_dir / 'eval_aaaaaaaaaaaaaaaaaaaa.json').write_text('{"report_id": "eval_aaaaaaaaaaaaaaaaaaaa", "config": null}', encoding='utf-8')
    listed = ev.list_reports(lib)
    assert listed and listed[0]['engines'] == []

    # Invalid UTF-8 .jsonl and traversal query_hash sidecar under semantic/queries/ handled safely.
    qcache = lib.state / 'semantic' / 'queries' / 'cfg1'
    qcache.mkdir(parents=True, exist_ok=True)
    (qcache / 'bad.jsonl').write_bytes(b'\xff\xfe\x00invalid-utf8\n')
    (lib.state / 'semantic' / 'queries' / 'escape.npy').write_bytes(b'dummy')
    (qcache / ('a' * 64 + '.json')).write_text(
        json.dumps({'query': 'traversal check', 'query_hash': '../escape'}),
        encoding='utf-8',
    )
    recs, _ = ev._iter_cached_query_records(lib)
    trav = [r for r in recs if r['query'] == 'traversal check']
    assert len(trav) == 1
    assert trav[0]['has_vector'] is False

    # Symlinked writer.lock rejected before opening.
    real_lock = tmp_path / 'outside.lock'
    real_lock.write_text('', encoding='utf-8')
    lock_path = eval_dir / 'writer.lock'
    if lock_path.exists():
        lock_path.unlink()
    lock_path.symlink_to(real_lock)
    with pytest.raises(ValueError, match='symbolic link'):
        ev.update_judgment(lib, qid, notes='blocked by symlink lock')
    lock_path.unlink()

    # Interactive review recovers cleanly from EvaluationConflictError and rejects empty `r`/`n`.
    ev.update_judgment(lib, qid, status='pending')
    ev.refresh_query_candidates(lib, qid)
    did_conflict = False
    prompts = iter(['r', 'm first try', 'a'])
    transcript: list[str] = []

    def scripted_input(_prompt: str) -> str:
        nonlocal did_conflict
        cmd = next(prompts)
        if cmd == 'm first try' and not did_conflict:
            did_conflict = True
            # Simulate concurrent edit from another session to force EvaluationConflictError.
            ev.update_judgment(lib, qid, notes='external edit')
        return cmd

    summary = evaluation_cli.interactive_review(lib, status='pending', input_fn=scripted_input, output_fn=transcript.append)
    assert summary['approved'] == 1
    assert any('Conflict:' in line for line in transcript)
    assert any('Provide one or more candidate numbers' in line for line in transcript)
    assert ev.get_query(lib, qid)['query']['status'] == 'approved'

    # Corrupt golden-set.json with null id/query or non-list candidates or null schema_version raises ValueError.
    gs_path = eval_dir / 'golden-set.json'
    gs_path.write_text(json.dumps({'schema_version': None, 'version': 1, 'queries': []}), encoding='utf-8')
    with pytest.raises(ValueError, match='schema_version'):
        ev.load_golden_set(lib)
    gs_path.write_text(json.dumps({'schema_version': 1, 'version': 1, 'queries': [{'id': None, 'query': None}]}), encoding='utf-8')
    with pytest.raises(ValueError, match='Invalid query ID'):
        ev.load_golden_set(lib)
    gs_path.write_text(json.dumps({'schema_version': 1, 'version': 1, 'queries': [{'id': 'evalq_1', 'query': 'ok', 'candidates': 'not-a-list'}]}), encoding='utf-8')
    with pytest.raises(ValueError, match='candidates must be a list'):
        ev.load_golden_set(lib)

    # Duplicate query IDs in golden-set.json (and in-memory golden_set) are rejected.
    dup_queries = [
        {'id': 'evalq_dup', 'query': 'first copy', 'status': 'approved', 'relevant_passage_ids': [p_water]},
        {'id': 'evalq_dup', 'query': 'second copy', 'status': 'approved', 'relevant_passage_ids': [p_water]},
    ]
    gs_path.write_text(json.dumps({'schema_version': 1, 'version': 1, 'queries': dup_queries}), encoding='utf-8')
    with pytest.raises(ValueError, match='duplicate query ID'):
        ev.load_golden_set(lib)
    with pytest.raises(ValueError, match='duplicate query ID'):
        ev.evaluate_golden_set(lib, engines=['exact'], golden_set={'version': 1, 'queries': dup_queries}, resamples=0, save=False)

    # Lone UTF-16 surrogates from \ud800 JSON escapes in timestamps or baseline sidecars are rejected cleanly.
    gs_path.write_text(
        '{"schema_version": 1, "version": 1, "created_at": "\\ud800", "queries": [{"id": "evalq_s1", "query": "copper birds", "status": "approved", "relevant_passage_ids": ["' + p_water + '"]}]}',
        encoding='utf-8',
    )
    with pytest.raises(ValueError, match='UTF-8'):
        ev.load_golden_set(lib)
    with pytest.raises(ValueError, match='UTF-8'):
        ev.evaluate_golden_set(
            lib,
            engines=['exact'],
            golden_set={'version': 1, 'queries': [{'id': 'evalq_s2', 'query': 'copper birds', 'status': 'approved', 'relevant_passage_ids': [p_water], 'created_at': '\ud800'}]},
            resamples=0,
            save=False,
        )
    (eval_dir / 'baseline-pilot.json').write_text(
        '{"engines": {"exact": {"label": "\\ud800"}}}',
        encoding='utf-8',
    )
    with pytest.raises(ValueError, match='UTF-8'):
        ev.load_pilot_baseline(lib)
    gs_path.write_text(
        json.dumps({'schema_version': 1, 'version': 1, 'queries': [{'id': 'evalq_clean', 'query': 'copper birds', 'status': 'approved', 'relevant_passage_ids': [p_water]}]}),
        encoding='utf-8',
    )
    rep_bad_base = ev.evaluate_golden_set(lib, engines=['exact'], resamples=0, include_baseline=True, save=True)
    assert rep_bad_base['baseline_reference'] is None
    assert any('baseline reference' in w.lower() for w in rep_bad_base['warnings'])


def test_strict_identifier_control_chars_schema_sharded_batch_and_symlink_cache_guards(synthetic_library, tmp_path):
    lib, passages = synthetic_library
    p_water = passages['Water and memory']['id']
    w_water = passages['Water and memory']['work_id']
    p_julian = passages['Julian of Norwich']['id']
    w_julian = passages['Julian of Norwich']['work_id']

    # Dot-segment and leading-dot IDs are rejected across query, passage, and engine boundaries.
    for bad_id in ('.', '..', '.hidden', 'a..b', '../escape'):
        with pytest.raises(ValueError):
            ev.get_query(lib, bad_id)
        with pytest.raises(ValueError):
            ev.add_query(lib, 'valid query text', relevant_passage_ids=[bad_id], populate_candidates=False)
        with pytest.raises(ValueError):
            ev.register_engine(ev.EngineSpec(bad_id, 'Invalid name', lambda *_a: []))
        with pytest.raises(ValueError):
            ev.evaluate_golden_set(
                lib,
                engines=[bad_id],
                custom_engines={bad_id: lambda *_a: []},
                golden_set={'version': 1, 'queries': [{'id': 'evalq_ok', 'query': 'copper birds', 'status': 'approved', 'relevant_passage_ids': [p_water]}]},
                resamples=0,
                save=False,
            )

    # Control characters including DEL (0x7f) are rejected; CRLF in notes is normalized to LF.
    with pytest.raises(ValueError, match='control characters'):
        ev.add_query(lib, 'bad\x00query', populate_candidates=False)
    with pytest.raises(ValueError, match='control characters'):
        ev.add_query(lib, 'bad\x7fquery', populate_candidates=False)
    added = ev.add_query(
        lib,
        'copper birds beside the river',
        notes='Line one\r\nLine two\rLine three',
        relevant_passage_ids=[p_water],
        status='approved',
        populate_candidates=False,
    )
    assert added['query']['notes'] == 'Line one\nLine two\nLine three'
    with pytest.raises(ValueError, match='control characters'):
        ev.update_judgment(lib, added['query']['id'], notes='bad\x7fnote')

    # Strict schema validation rejects JSON null / wrong types instead of silently coercing or dropping.
    gs_path = lib.state / 'evaluation' / 'golden-set.json'
    bad_payloads = [
        {'schema_version': 1, 'version': 1, 'queries': [{'id': 'evalq_1', 'query': 'ok', 'query_type': None}]},
        {'schema_version': 1, 'version': 1, 'queries': [{'id': 'evalq_1', 'query': 'ok', 'status': 'typo'}]},
        {'schema_version': 1, 'version': 1, 'queries': [{'id': 'evalq_1', 'query': 'ok', 'has_cached_embedding': 'false'}]},
        {'schema_version': 1, 'version': 1, 'queries': [{'id': 'evalq_1', 'query': 'ok', 'candidates': [None]}]},
        {'schema_version': 1, 'version': 1, 'queries': [{'id': 'evalq_1', 'query': 'ok', 'created_at': 12345}]},
    ]
    for payload in bad_payloads:
        gs_path.write_text(json.dumps(payload), encoding='utf-8')
        with pytest.raises(ValueError):
            ev.load_golden_set(lib)

    # Boolean values in bootstrap_ci are rejected cleanly.
    with pytest.raises(ValueError, match='finite numbers'):
        ev.bootstrap_ci([True, False])  # type: ignore[list-item]

    # Batched _passage_metadata resolves both hinted and unhinted/stale-hint passages across works.
    meta = ev._passage_metadata(
        lib,
        [p_water, p_julian, p_water, 'passage_missing'],
        work_hints={p_water: w_water, p_julian: 'work_stale_hint'},
    )
    assert set(meta) == {p_water, p_julian}
    assert meta[p_water]['work_id'] == w_water
    assert meta[p_julian]['work_id'] == w_julian

    # Semantic search rejects lone UTF-16 surrogates cleanly and refuses symlinked query cache dirs.
    approve(lib, 'local')
    sem.build_index(lib)
    with pytest.raises(ValueError, match='UTF-8'):
        sem.search(lib, 'surrogate \ud800 query')
    queries_root = lib.state / 'semantic' / 'queries'
    outside_dir = tmp_path / 'outside-qcache'
    outside_dir.mkdir()
    if queries_root.exists():
        import shutil
        shutil.rmtree(queries_root)
    queries_root.symlink_to(outside_dir)
    with pytest.raises(ValueError, match='ordinary directory'):
        sem.search(lib, 'copper birds beside the river')
    with pytest.raises(ValueError, match='ordinary directory'):
        sem.search(lib, 'copper birds beside the river', cached_only=True)
    queries_root.unlink()
    sem.search(lib, 'copper birds beside the river')
    config_cache = next(p for p in queries_root.iterdir() if p.is_dir())
    lock_file = config_cache / 'writer.lock'
    outside_lock = tmp_path / 'outside-qcache.lock'
    outside_lock.write_text('', encoding='utf-8')
    lock_file.unlink()
    lock_file.symlink_to(outside_lock)
    with pytest.raises(ValueError, match='lock file'):
        sem.search(lib, 'another query blocked by symlink lock')
    lock_file.unlink()


def test_fsync_dir_propagation_sidecar_engine_validation_and_derived_dotdot_filtering(synthetic_library, tmp_path, monkeypatch):
    import errno as errno_mod
    import os as os_mod

    lib, passages = synthetic_library
    p_water = passages['Water and memory']['id']

    # _fsync_dir propagates ELOOP on symlink directories and real EIO errors, while ignoring EINVAL.
    real_dir = tmp_path / 'real-dir'
    real_dir.mkdir()
    link_dir = tmp_path / 'link-dir'
    link_dir.symlink_to(real_dir)
    with pytest.raises(OSError) as exc_info:
        ev._fsync_dir(link_dir)
    assert exc_info.value.errno in (errno_mod.ELOOP, errno_mod.ENOTDIR)

    eio_called = False

    def fail_eio(_fd):
        nonlocal eio_called
        eio_called = True
        raise OSError(errno_mod.EIO, 'Simulated disk I/O error')

    monkeypatch.setattr(os_mod, 'fsync', fail_eio)
    with pytest.raises(OSError) as eio_info:
        ev._fsync_dir(real_dir)
    assert eio_called is True
    assert eio_info.value.errno == errno_mod.EIO

    einval_called = False

    def fail_einval(_fd):
        nonlocal einval_called
        einval_called = True
        raise OSError(errno_mod.EINVAL, 'Directory fsync unsupported')

    monkeypatch.setattr(os_mod, 'fsync', fail_einval)
    ev._fsync_dir(real_dir)
    assert einval_called is True
    monkeypatch.undo()

    # Malformed engine fields in cached-query sidecars neither crash nor pollute cached_embedding_engines.
    qcache = lib.state / 'semantic' / 'queries' / 'cfg_sidecar_test'
    qcache.mkdir(parents=True, exist_ok=True)
    cases = [
        ('1' * 64, {'query': 'blank engine query', 'engine': '   '}),
        ('2' * 64, {'query': 'list engine query', 'engine': ['openai']}),
        ('3' * 64, {'query': 'dotdot engine query', 'engine': 'bad..engine'}),
        ('4' * 64, {'query': 'trimmed valid engine query', 'engine': ' local '}),
    ]
    for stem, payload in cases:
        (qcache / f'{stem}.npy').write_bytes(b'vec')
        (qcache / f'{stem}.json').write_text(json.dumps(payload), encoding='utf-8')
    extracted = ev.extract_candidates(lib, populate_candidates=False)
    assert extracted['added'] == 4
    by_q = {q['query']: q for q in ev.list_queries(lib, status='all')['queries']}
    assert by_q['blank engine query']['cached_embedding_engines'] == []
    assert by_q['list engine query']['cached_embedding_engines'] == []
    assert by_q['dotdot engine query']['cached_embedding_engines'] == []
    assert by_q['trimmed valid engine query']['cached_embedding_engines'] == ['local']

    # Derived section/work IDs containing '..' on candidates are filtered out cleanly in update_judgment.
    gs_path = lib.state / 'evaluation' / 'golden-set.json'
    gs = ev.load_golden_set(lib)
    target_id = 'evalq_dotdot_cand'
    gs['queries'].append({
        'id': target_id,
        'query': 'candidate dotdot section test',
        'query_type': 'direct',
        'status': 'pending',
        'relevant_passage_ids': [],
        'not_relevant_passage_ids': [],
        'explicit_relevant_section_ids': [],
        'relevant_section_ids': [],
        'relevant_work_ids': [],
        'candidates': [{
            'passage_id': 'passage_synthetic_only',
            'work_id': 'work..bad',
            'section_id': 'sec..1',
            'title': 'Synthetic',
            'attribution': 'Author',
            'heading': 'Heading',
            'location': 'Loc',
            'excerpt': 'Synthetic text.',
            'candidate_engines': ['exact'],
            'candidate_rank': 1,
        }],
        'notes': '',
    })
    gs_path.write_text(json.dumps(gs), encoding='utf-8')
    updated = ev.update_judgment(lib, target_id, add_relevant=['passage_synthetic_only'], status='approved')
    assert updated['query']['relevant_passage_ids'] == ['passage_synthetic_only']
    assert updated['query']['relevant_section_ids'] == []
    assert updated['query']['relevant_work_ids'] == []
    assert p_water not in updated['query']['relevant_passage_ids']


def test_ancestor_symlink_walk_unreadable_dirs_fifo_locks_and_strict_passage_json(synthetic_library, tmp_path, monkeypatch):
    import os as os_mod

    lib, passages = synthetic_library
    p_water = passages['Water and memory']['id']

    # 1. _eval_writer refuses symlinked ancestors (direct and nested) BEFORE creating any directory outside sandbox.
    outside = tmp_path / 'outside-sandbox'
    outside.mkdir()
    sym_root = tmp_path / 'sym-root'
    sym_root.symlink_to(outside)
    for bad_state, bad_root in (
        (sym_root / '.library', lib.root),
        (sym_root / 'sub' / '.library', lib.root),
        (sym_root / 'pre' / '.library', sym_root),
    ):
        if bad_root == sym_root:
            (outside / 'pre').mkdir(exist_ok=True)
        fake_lib = type('FakeLib', (), {'root': bad_root, 'state': bad_state})()
        with pytest.raises(ValueError, match='ordinary directory'):
            with ev._eval_writer(fake_lib):
                pass
    assert not (outside / '.library').exists()
    assert not (outside / 'sub').exists()
    assert not (outside / 'pre' / '.library').exists()

    # 2a. PermissionError on evaluation/reports directories raises safe ValueError (root-safe, never leaks paths).
    import errno as errno_mod

    ev.add_query(lib, 'copper birds beside the river', relevant_passage_ids=[p_water], status='approved', populate_candidates=False)
    rep = ev.evaluate_golden_set(lib, engines=['exact'], resamples=0, save=True)
    eval_dir = lib.state / 'evaluation'
    reports_dir = eval_dir / 'reports'
    real_scandir = os_mod.scandir
    real_open = os_mod.open
    real_lstat = os_mod.lstat

    def _is_under(candidate, blocked_root: Path) -> bool:
        try:
            p = Path(candidate)
        except TypeError:
            return False
        return p == blocked_root or blocked_root in p.parents

    reports_faults = 0

    def deny_reports_scandir(path='.'):
        nonlocal reports_faults
        if _is_under(path, reports_dir):
            reports_faults += 1
            raise PermissionError(errno_mod.EACCES, 'Permission denied', str(path))
        return real_scandir(path)

    def deny_reports_open(path, *a, **kw):
        nonlocal reports_faults
        if _is_under(path, reports_dir):
            reports_faults += 1
            raise PermissionError(errno_mod.EACCES, 'Permission denied', str(path))
        return real_open(path, *a, **kw)

    with monkeypatch.context() as mp:
        mp.setattr(os_mod, 'scandir', deny_reports_scandir)
        mp.setattr(os_mod, 'open', deny_reports_open)
        with pytest.raises(ValueError, match='not accessible') as rep_list_err:
            ev.list_reports(lib)
        assert str(tmp_path) not in str(rep_list_err.value)
        with pytest.raises(ValueError, match='not accessible') as rep_load_err:
            ev.load_report(lib, rep['report_id'])
        assert str(tmp_path) not in str(rep_load_err.value)
    assert reports_faults >= 2

    eval_faults = 0

    def deny_eval_lstat(path, *a, **kw):
        nonlocal eval_faults
        if _is_under(path, eval_dir):
            eval_faults += 1
            raise PermissionError(errno_mod.EACCES, 'Permission denied', str(path))
        return real_lstat(path, *a, **kw)

    with monkeypatch.context() as mp:
        mp.setattr(os_mod, 'lstat', deny_eval_lstat)
        for fn in (
            lambda: ev.load_golden_set(lib),
            lambda: ev.evaluation_status(lib),
            lambda: ev.list_reports(lib),
            lambda: ev.load_report(lib),
            lambda: ev.load_pilot_baseline(lib),
            lambda: ev.add_query(lib, 'blocked by denied dir', populate_candidates=False),
        ):
            before = eval_faults
            with pytest.raises(ValueError, match='not accessible') as err:
                fn()
            assert eval_faults > before
            assert str(tmp_path) not in str(err.value)

    # 2b. ENOTDIR path traversal through a regular file raises ValueError (never raw NotADirectoryError).
    reg_file = tmp_path / 'plain-file.txt'
    reg_file.write_text('not a directory', encoding='utf-8')
    with pytest.raises(ValueError, match='ordinary file'):
        ev._read_external_query_source(reg_file / 'q.json')

    # 2c. FIFO writer.lock rejected cleanly with ValueError in both evaluation and semantic query cache.
    eval_lock = eval_dir / 'writer.lock'
    if eval_lock.exists():
        eval_lock.unlink()
    os_mod.mkfifo(eval_lock)
    try:
        with pytest.raises(ValueError, match='ordinary file'):
            with ev._eval_writer(lib):
                pass
    finally:
        eval_lock.unlink()

    approve(lib, 'local')
    sem.build_index(lib)
    sem.search(lib, 'copper birds beside the river')
    q_cfg_dir = next(p for p in (lib.state / 'semantic' / 'queries').iterdir() if p.is_dir())
    sem_lock = q_cfg_dir / 'writer.lock'
    sem_lock.unlink()
    os_mod.mkfifo(sem_lock)
    try:
        with pytest.raises(ValueError, match='ordinary file'):
            sem.search(lib, 'fifo blocked semantic query')
    finally:
        sem_lock.unlink()

    # 3. _passage_metadata rejects non-finite NaN/Infinity JSON constants in passage metadata.
    class _NanRow(dict):
        pass

    class _NanCursor:
        def fetchall(self):
            return [_NanRow(
                id=p_water,
                work_id='work_1',
                section_id='sec_1',
                text='Copper birds.',
                heading='H1',
                attribution='A',
                data='{"location": "Ch 1", "x": NaN}',
                title='River Voices',
            )]

    class _NanDb:
        def __enter__(self):
            return self
        def __exit__(self, *_a):
            return False
        def execute(self, *_a, **_kw):
            return _NanCursor()

    monkeypatch.setattr(lib, '_db', lambda: _NanDb())
    with pytest.raises(ValueError, match='Non-finite JSON constant'):
        ev._passage_metadata(lib, [p_water])


def test_cached_only_evaluation_works_on_sharded_and_legacy_monolithic_generations(synthetic_library, monkeypatch):
    import shutil

    lib, passages = synthetic_library
    p_water = passages['Water and memory']['id']
    w_water = passages['Water and memory']['work_id']

    fake_openai(monkeypatch, lib.state)
    approve(lib, 'openai')
    sharded_info = sem.build_index(lib)
    assert sem.is_sharded_generation(sharded_info)

    # Cache exactly ONE query vector while leaving the second uncached.
    cached_hits_sharded = sem.search(lib, 'copper birds beside the river')
    assert cached_hits_sharded
    ev.add_query(lib, 'copper birds beside the river', query_type='direct', relevant_passage_ids=[p_water], status='approved', populate_candidates=False)
    ev.add_query(lib, 'uncached sharded and legacy question', query_type='direct', relevant_passage_ids=[p_water], status='approved', populate_candidates=False)

    monkeypatch.setattr(provider, 'embed_openai', lambda *a, **kw: pytest.fail('Unexpected paid OpenAI call in cached-only mode'))

    # 1. Sharded sharded_v1 generation: cached query succeeds with 0 spend; uncached fails closed with CachedQueryMissing.
    assert sem.search(lib, 'copper birds beside the river', cached_only=True) == cached_hits_sharded
    with pytest.raises(sem.CachedQueryMissing):
        sem.search(lib, 'uncached sharded and legacy question', cached_only=True)
    rep_sharded = ev.evaluate_golden_set(lib, engines=['semantic', 'combined'], resamples=0, save=False)
    assert rep_sharded['paid_requests_made'] == 0
    assert rep_sharded['engines']['semantic']['overall']['evaluated_queries'] == 1
    assert rep_sharded['engines']['semantic']['overall']['uncached_queries'] == 1
    assert rep_sharded['engines']['combined']['overall']['evaluated_queries'] == 1
    assert rep_sharded['engines']['combined']['overall']['uncached_queries'] == 1

    # 2. Convert to a valid legacy monolithic generation (schema_version=1, is_sharded_generation=False)
    #    and verify identical cached-only retrieval and fail-closed CachedQueryMissing behavior.
    sem_root = lib.state / 'semantic'
    entry_w = sharded_info['works'][w_water]
    legacy_id = 'sem_' + '7' * 20
    legacy_dir = sem_root / 'generations' / legacy_id
    legacy_dir.mkdir(parents=True)
    shutil.copyfile(sem_root / entry_w['index_file'], legacy_dir / 'index.usearch')
    snap_dir = sem_root / 'snapshots'
    snap_dir.mkdir(parents=True, exist_ok=True)
    snap_id = '7' * 64
    shutil.copyfile(sem_root / entry_w['windows_file'], snap_dir / f'{snap_id}.sqlite3')
    legacy_meta = {
        'schema_version': 1,
        'generation': legacy_id,
        'snapshot_id': snap_id,
        'exact_generation': sharded_info['exact_generation'],
        'engine': 'openai',
        'config': sharded_info['config'],
        'index_file': f'generations/{legacy_id}/index.usearch',
        'windows_file': f'snapshots/{snap_id}.sqlite3',
        'windows': entry_w['windows'],
        'work_ids': [w_water],
        'coverage_books': 1,
        'built_at': sharded_info['built_at'],
    }
    assert not sem.is_sharded_generation(legacy_meta)
    atomic_json(legacy_dir / 'generation.json', legacy_meta)
    atomic_json(sem_root / 'current.json', legacy_meta)

    legacy_hits = sem.search(lib, 'copper birds beside the river', cached_only=True)
    assert any(h['passage_id'] == p_water for h in legacy_hits)
    with pytest.raises(sem.CachedQueryMissing):
        sem.search(lib, 'uncached sharded and legacy question', cached_only=True)
    rep_legacy = ev.evaluate_golden_set(lib, engines=['semantic', 'combined'], resamples=0, save=False)
    assert rep_legacy['paid_requests_made'] == 0
    assert rep_legacy['engines']['semantic']['overall']['evaluated_queries'] == 1
    assert rep_legacy['engines']['semantic']['overall']['uncached_queries'] == 1
    assert rep_legacy['engines']['combined']['overall']['evaluated_queries'] == 1
    assert rep_legacy['engines']['combined']['overall']['uncached_queries'] == 1


def test_fsync_dir_propagates_ebadf_erofs_and_tolerates_unsupported_errnos(tmp_path, monkeypatch):
    import errno as errno_mod
    import os as os_mod

    target = tmp_path / 'sync-dir'
    target.mkdir()

    for prop_errno in (errno_mod.EBADF, errno_mod.EROFS):
        called = False

        def fail_propagate(_fd, _err=prop_errno):
            nonlocal called
            called = True
            raise OSError(_err, 'Simulated fsync failure', str(target))

        monkeypatch.setattr(os_mod, 'fsync', fail_propagate)
        with pytest.raises(OSError) as exc_info:
            ev._fsync_dir(target)
        assert called is True
        assert exc_info.value.errno == prop_errno

    unsupported_errnos = [
        err for name in ('EINVAL', 'EOPNOTSUPP', 'ENOTSUP')
        if (err := getattr(errno_mod, name, None)) is not None
    ]
    assert unsupported_errnos
    for ok_errno in unsupported_errnos:
        called = False

        def fail_unsupported(_fd, _err=ok_errno):
            nonlocal called
            called = True
            raise OSError(_err, 'Directory fsync unsupported')

        monkeypatch.setattr(os_mod, 'fsync', fail_unsupported)
        ev._fsync_dir(target)
        assert called is True


def test_jsonl_physical_newline_splitting_and_oserror_path_redaction(synthetic_library, tmp_path, monkeypatch):
    import errno as errno_mod

    lib, passages = synthetic_library
    p_water = passages['Water and memory']['id']

    # 1. External JSONL source containing literal U+2028, U+2029, and U+0085 inside JSON strings
    #    must split strictly on physical LF/CRLF boundaries without fracturing rows.
    ext_jsonl = tmp_path / 'unicode-lines.jsonl'
    raw_ext = (
        '{"query": "cedar\u2028lantern\u2029harbor", "notes": "note\u0085kept intact"}\r\n'
        '{"query": "stone archway\u2028courtyard", "query_type": "direct"}\n'
    )
    ext_jsonl.write_bytes(raw_ext.encode('utf-8'))

    # 2. Cached query JSONL inside .library/semantic/queries/<cfg>/ must likewise split strictly on physical LF/CRLF.
    qcache_dir = lib.state / 'semantic' / 'queries' / 'cfg_unicode_jsonl'
    qcache_dir.mkdir(parents=True, exist_ok=True)
    raw_cache = '{"query": "bronze\u2028bell\u2029terrace", "query_type": "conceptual"}\r\n'
    (qcache_dir / 'cached.jsonl').write_bytes(raw_cache.encode('utf-8'))

    extracted = ev.extract_candidates(lib, sources=[ext_jsonl], populate_candidates=False)
    assert extracted['added'] == 3
    loaded = ev.load_golden_set(lib)
    queries_by_text = {q['query']: q for q in loaded['queries']}
    assert 'cedar lantern harbor' in queries_by_text
    assert 'note\u0085kept intact' == queries_by_text['cedar lantern harbor']['notes']
    assert 'stone archway courtyard' in queries_by_text
    assert 'bronze bell terrace' in queries_by_text

    # 3. OSError surfaced from baseline/report loaders or engine runners uses strerror without leaking OS paths.
    secret_path = '/private/secret/eval-hidden/store.json'
    baseline_fault_hit = False
    report_fault_hit = False

    def fail_baseline(_lib):
        nonlocal baseline_fault_hit
        baseline_fault_hit = True
        raise OSError(errno_mod.EACCES, 'Permission denied', secret_path)

    def fail_report(_lib, _report_id=None):
        nonlocal report_fault_hit
        report_fault_hit = True
        raise OSError(errno_mod.EIO, 'Input/output error', secret_path)

    monkeypatch.setattr(ev, 'load_pilot_baseline', fail_baseline)
    monkeypatch.setattr(ev, 'load_report', fail_report)
    snap = ev.evaluation_view_snapshot(lib)
    assert baseline_fault_hit is True
    assert report_fault_hit is True
    assert 'Permission denied' in snap['status']['baseline_error']
    assert secret_path not in snap['status']['baseline_error']
    assert 'Input/output error' in snap['status']['latest_report_error']
    assert secret_path not in snap['status']['latest_report_error']
    assert all(secret_path not in w for w in snap['status']['warnings'])

    approved = ev.add_query(
        lib,
        'copper lantern river',
        query_type='direct',
        relevant_passage_ids=[p_water],
        status='approved',
        populate_candidates=False,
    )['query']

    runner_fault_hit = False

    def fail_runner(_lib, _query, _top_k, _opts):
        nonlocal runner_fault_hit
        runner_fault_hit = True
        raise OSError(errno_mod.EACCES, 'Permission denied', secret_path)

    spec = ev.EngineSpec(name='oserror_probe', description='Fault probe', runner=fail_runner, local_only=True)
    report = ev.evaluate_golden_set(
        lib,
        engines=['oserror_probe'],
        custom_engines={'oserror_probe': spec},
        statuses=('approved',),
        resamples=0,
        include_baseline=True,
        save=False,
    )
    assert runner_fault_hit is True
    assert report['engines']['oserror_probe']['overall']['errored_queries'] == 1
    row = next(r for r in report['details'] if r['query_id'] == approved['id'])
    assert row['error'] == 'Permission denied'
    assert secret_path not in row['error']
    assert any('Permission denied' in w for w in report['warnings'])
    assert all(secret_path not in w for w in report['warnings'])

    # 4. Plain-text CLI report formatter tolerates malformed optional field types without crashing.
    from book_library import evaluation_cli

    malformed_report = {
        'report_id': 'eval_malformed',
        'query_count': 1,
        'answerable_query_count': 1,
        'no_support_query_count': 0,
        'paid_requests_made': 0,
        'config': {'ks': 'not-a-list'},
        'engines': {
            'exact': {
                'overall': {'mrr': 'bad', 'hit_at': 'bad', 'latency_ms': {'median': True, 'p95': 'bad'}},
                'by_query_type': {'direct': 'not-a-dict'},
            },
            'broken': 'not-a-dict',
        },
        'comparisons': ['not-a-dict'],
        'baseline_reference': {'engines': {'exact': {'reported_metrics': {'mrr_at_10': True, 'known_anchor_hit_at_5': False}}}},
        'warnings': 'not-a-list',
    }
    rendered = evaluation_cli.format_report_text(malformed_report)
    assert 'Evaluation report eval_malformed' in rendered
    assert 'MRR@10=n/a' in rendered


def test_combined_punctuation_queries_fail_closed_without_ready_semantic_index(synthetic_library, monkeypatch):
    lib, passages = synthetic_library
    p_water = passages['Water and memory']['id']

    ev.add_query(lib, '???', query_type='no_support', status='approved', populate_candidates=False)
    ev.add_query(
        lib,
        '---',
        query_type='direct',
        relevant_passage_ids=[p_water],
        status='approved',
        populate_candidates=False,
    )

    # 1. With NO semantic engine configured, punctuation-only queries must fail closed (never status='ok').
    rep_unconfigured = ev.evaluate_golden_set(
        lib,
        engines=['combined'],
        statuses=('approved',),
        resamples=0,
        save=False,
    )
    assert rep_unconfigured['engines']['combined']['overall']['evaluated_queries'] == 0
    assert rep_unconfigured['engines']['combined']['overall']['errored_queries'] == 1
    assert rep_unconfigured['engines']['combined']['no_support']['evaluated_queries'] == 0
    assert rep_unconfigured['engines']['combined']['no_support']['errored_queries'] == 1
    assert all(row['status'] == 'error' for row in rep_unconfigured['details'])
    assert all(row['abstained'] is None for row in rep_unconfigured['details'] if row['query_type'] == 'no_support')

    # 2. With an approved semantic engine whose index is NOT yet built, punctuation-only queries still fail closed.
    fake_openai(monkeypatch, lib.state)
    approve(lib, 'openai')
    rep_unbuilt = ev.evaluate_golden_set(
        lib,
        engines=['combined'],
        statuses=('approved',),
        resamples=0,
        save=False,
    )
    assert rep_unbuilt['engines']['combined']['overall']['evaluated_queries'] == 0
    assert rep_unbuilt['engines']['combined']['overall']['errored_queries'] == 1
    assert rep_unbuilt['engines']['combined']['no_support']['evaluated_queries'] == 0
    assert rep_unbuilt['engines']['combined']['no_support']['errored_queries'] == 1

    # 3. Positive control: once the approved semantic index is built and ready, punctuation-only no_support
    #    abstains cleanly with zero paid requests.
    info = sem.build_index(lib)
    monkeypatch.setattr(provider, 'embed_openai', lambda *a, **kw: pytest.fail('Paid OpenAI called'))
    rep_ready = ev.evaluate_golden_set(
        lib,
        engines=['combined'],
        statuses=('approved',),
        query_types=('no_support',),
        resamples=0,
        save=False,
    )
    assert rep_ready['paid_requests_made'] == 0
    assert rep_ready['engines']['combined']['no_support']['evaluated_queries'] == 1
    assert rep_ready['engines']['combined']['no_support']['errored_queries'] == 0
    assert rep_ready['details'][0]['status'] == 'ok'
    assert rep_ready['details'][0]['abstained'] is True

    # 4. If a shard index file disappears on an otherwise approved semantic index, punctuation-only
    #    combined evaluation fails closed again instead of reporting status='ok'.
    first_index = next(iter(info['works'].values()))['index_file']
    (lib.state / 'semantic' / first_index).unlink()
    rep_corrupt = ev.evaluate_golden_set(
        lib,
        engines=['combined'],
        statuses=('approved',),
        query_types=('no_support',),
        resamples=0,
        save=False,
    )
    assert rep_corrupt['engines']['combined']['no_support']['evaluated_queries'] == 0
    assert rep_corrupt['engines']['combined']['no_support']['errored_queries'] == 1
    assert rep_corrupt['details'][0]['status'] == 'error'
    assert rep_corrupt['details'][0]['abstained'] is None


def test_latest_report_preguard_golden_version_validation_and_strict_cli_flags(synthetic_library, tmp_path):
    lib, passages = synthetic_library
    p_water = passages['Water and memory']['id']
    _write_synthetic_pilot(lib)

    q = ev.add_query(
        lib,
        'copper birds beside the river',
        query_type='direct',
        relevant_passage_ids=[p_water],
        status='approved',
        populate_candidates=False,
    )['query']

    # 1a. Pre-existing symlink at latest-report.json fails BEFORE running engines or creating reports/eval_*.json.
    eval_dir = lib.state / 'evaluation'
    eval_dir.mkdir(parents=True, exist_ok=True)
    decoy = tmp_path / 'decoy-latest.json'
    decoy.write_text('{"decoy": true}\n', encoding='utf-8')
    latest_link = eval_dir / 'latest-report.json'
    latest_link.symlink_to(decoy)

    runner_calls = 0

    def counting_runner(_lib, _query, _top_k, _opts):
        nonlocal runner_calls
        runner_calls += 1
        return [p_water]

    spec = ev.EngineSpec(name='preguard_probe', description='Probe', runner=counting_runner, local_only=True)
    with pytest.raises(ValueError, match='ordinary file'):
        ev.evaluate_golden_set(
            lib,
            engines=['preguard_probe'],
            custom_engines={'preguard_probe': spec},
            statuses=('approved',),
            resamples=0,
            save=True,
        )
    assert runner_calls == 0
    reports_dir = eval_dir / 'reports'
    assert not reports_dir.exists() or list(reports_dir.glob('eval_*.json')) == []
    assert decoy.read_text(encoding='utf-8') == '{"decoy": true}\n'
    latest_link.unlink()

    # 1b. Even if latest-report.json becomes a symlink mid-run (TOCTOU before lock acquisition),
    #     the in-lock pre-guard aborts BEFORE writing reports/eval_<id>.json.
    toctou_hook_hit = False

    def toctou_runner(_lib, _query, _top_k, _opts):
        nonlocal toctou_hook_hit
        toctou_hook_hit = True
        latest_link.symlink_to(decoy)
        return [p_water]

    toctou_spec = ev.EngineSpec(name='toctou_probe', description='TOCTOU probe', runner=toctou_runner, local_only=True)
    with pytest.raises(ValueError, match='ordinary file'):
        ev.evaluate_golden_set(
            lib,
            engines=['toctou_probe'],
            custom_engines={'toctou_probe': toctou_spec},
            statuses=('approved',),
            resamples=0,
            save=True,
        )
    assert toctou_hook_hit is True
    assert not reports_dir.exists() or list(reports_dir.glob('eval_*.json')) == []
    assert decoy.read_text(encoding='utf-8') == '{"decoy": true}\n'
    latest_link.unlink()

    # 2. Invalid golden_set['version'] values are each rejected BEFORE any engine runner executes.
    valid_query = ev.load_golden_set(lib)['queries'][0]
    for bad_version in (float('nan'), float('inf'), True, False, -1, '1', [{}], None):
        bad_calls = 0

        def bad_ver_runner(_lib, _query, _top_k, _opts):
            nonlocal bad_calls
            bad_calls += 1
            return [p_water]

        vspec = ev.EngineSpec(name='ver_probe', description='Version probe', runner=bad_ver_runner, local_only=True)
        with pytest.raises(ValueError, match='invalid version'):
            ev.evaluate_golden_set(
                lib,
                engines=['ver_probe'],
                custom_engines={'ver_probe': vspec},
                golden_set={'version': bad_version, 'queries': [valid_query]},
                statuses=('approved',),
                resamples=0,
                save=False,
            )
        assert bad_calls == 0

    ok_rep = ev.evaluate_golden_set(
        lib,
        engines=['exact'],
        golden_set={'version': 7, 'queries': [valid_query]},
        statuses=('approved',),
        resamples=0,
        save=False,
    )
    assert ok_rep['golden_set_version'] == 7

    # 3. CLI `eval baseline --import --no-save` honors --no-save without writing baseline-pilot.json,
    #    and every unsupported/contradictory eval CLI flag combination is rejected cleanly.
    def run_cmd(*cmd_args):
        return cli_run(parser().parse_args(['--root', str(lib.root), 'eval', *cmd_args, '--json']))

    baseline_path = lib.state / 'evaluation' / 'baseline-pilot.json'
    assert not baseline_path.exists()
    dry_baseline = run_cmd('baseline', '--import', '--no-save', '--resamples', '50')
    assert dry_baseline['engines']['openai']['reported_metrics']['mrr_at_10'] == pytest.approx(0.70)
    assert not baseline_path.exists()

    saved_rep = run_cmd('run', '--engine', 'exact', '--resamples', '0')
    rep_id = saved_rep['report_id']

    bad_cli_cases = [
        ('show', q['id'], '--status', 'approved', '--relevant', p_water),
        ('show', q['id'], '--candidates', '3'),
        ('report', rep_id, '--list'),
        ('report', rep_id, '--limit', '5'),
        ('status', '--allow-paid'),
        ('status', '--offset', '0'),
        ('status', 'unexpected_target'),
        ('judge', q['id'], '--refresh-candidates'),
        ('add', 'lantern by the pier', '--not-relevant', p_water),
        ('add', 'lantern by the pier', '--no-populate', '--candidates', '3'),
        ('baseline', '--resamples', '50'),
        ('baseline', '--no-save'),
    ]
    for bad_args in bad_cli_cases:
        with pytest.raises(ValueError, match='Unsupported option|does not accept a positional target'):
            run_cmd(*bad_args)


def test_deep_json_recursion_guard_and_local_only_permission_interoperability(synthetic_library, tmp_path, monkeypatch):
    from book_library import ai_permissions

    lib, passages = synthetic_library
    p_water = passages['Water and memory']['id']
    w_water = passages['Water and memory']['work_id']
    p_julian = passages['Julian of Norwich']['id']

    # 1. Excessively nested JSON raises ValueError (never uncaught RecursionError) on decode and metadata validation.
    deep_json = ('[' * 200) + '0' + (']' * 200)
    with pytest.raises(ValueError, match='nesting depth'):
        ev._loads_strict_json(deep_json)

    recursion_fault_hit = False

    def raise_recursion(*_a, **_kw):
        nonlocal recursion_fault_hit
        recursion_fault_hit = True
        raise RecursionError('maximum recursion depth exceeded')

    with monkeypatch.context() as mp:
        mp.setattr(json, 'loads', raise_recursion)
        with pytest.raises(ValueError, match='nesting depth'):
            ev._loads_strict_json('{}')
    assert recursion_fault_hit is True

    deep_source = tmp_path / 'deep.json'
    deep_source.write_text(deep_json, encoding='utf-8')
    with pytest.raises(ValueError, match='Invalid JSON'):
        ev._read_external_query_source(deep_source)

    nested_meta = 'leaf'
    for _ in range(200):
        nested_meta = {'nested': nested_meta}
    with pytest.raises(ValueError, match='nesting depth'):
        ev._ensure_finite_json_value(nested_meta, 'engine metadata')

    # 2. Local-only AI permission excludes restricted works from external semantic evaluation
    #    while keeping wholly-local exact evaluation intact and never spending paid requests.
    ev.add_query(
        lib,
        'copper birds beside the river',
        query_type='direct',
        relevant_passage_ids=[p_water],
        status='approved',
        populate_candidates=False,
    )
    ev.add_query(
        lib,
        'hazelnut creation endures',
        query_type='direct',
        relevant_passage_ids=[p_julian],
        status='approved',
        populate_candidates=False,
    )
    ev.add_query(
        lib,
        '???',
        query_type='no_support',
        status='approved',
        populate_candidates=False,
    )

    fake_openai(monkeypatch, lib.state)
    approve(lib, 'openai')
    sem.build_index(lib)
    # Seed cached query vectors for both answerable queries before blocking outbound OpenAI calls.
    sem.search(lib, 'copper birds beside the river', limit=5)
    sem.search(lib, 'hazelnut creation endures', limit=5)
    monkeypatch.setattr(provider, 'embed_openai', lambda *a, **kw: pytest.fail('Paid OpenAI called'))

    ai_permissions.set_work_permission(
        lib,
        w_water,
        ai_permissions.LOCAL_ONLY,
        reason='Keep this synthetic source local-only during evaluation.',
    )
    rep_restricted = ev.evaluate_golden_set(
        lib,
        engines=['exact', 'semantic', 'combined'],
        statuses=('approved',),
        resamples=0,
        save=False,
    )
    assert rep_restricted['paid_requests_made'] == 0
    assert rep_restricted['engines']['exact']['overall']['evaluated_queries'] == 2
    assert rep_restricted['engines']['exact']['overall']['hit_at']['1']['mean'] == pytest.approx(1.0)
    sem_water_row = next(
        r for r in rep_restricted['details']
        if r['engine'] == 'semantic' and r['query_type'] == 'direct' and p_water not in r['top_passage_ids']
        and r['first_relevant_rank'] is None
    )
    assert sem_water_row['status'] == 'ok'
    assert p_water not in sem_water_row['top_passage_ids']
    # Non-restricted work remains retrievable semantically.
    assert any(
        r['engine'] == 'semantic' and p_julian in r['top_passage_ids']
        for r in rep_restricted['details']
    )

    # 3. Corrupt ai-permissions.json leaves wholly-local exact evaluation working cleanly while
    #    external semantic and combined (including punctuation-only '???') fail closed.
    perm_path = lib.state / 'ai-permissions.json'
    perm_path.write_text('{corrupt json', encoding='utf-8')
    rep_corrupt_perm = ev.evaluate_golden_set(
        lib,
        engines=['exact', 'semantic', 'combined'],
        statuses=('approved',),
        resamples=0,
        save=False,
    )
    assert rep_corrupt_perm['paid_requests_made'] == 0
    assert rep_corrupt_perm['engines']['exact']['overall']['evaluated_queries'] == 2
    assert rep_corrupt_perm['engines']['exact']['overall']['errored_queries'] == 0
    assert rep_corrupt_perm['engines']['semantic']['overall']['evaluated_queries'] == 0
    assert rep_corrupt_perm['engines']['semantic']['overall']['errored_queries'] == 2
    assert rep_corrupt_perm['engines']['combined']['overall']['evaluated_queries'] == 0
    assert rep_corrupt_perm['engines']['combined']['overall']['errored_queries'] == 2
    assert rep_corrupt_perm['engines']['combined']['no_support']['evaluated_queries'] == 0
    assert rep_corrupt_perm['engines']['combined']['no_support']['errored_queries'] == 1


def test_eval_cli_enforces_author_only_and_agent_policy_checkpoint(synthetic_library, tmp_path, monkeypatch, capsys):
    import sys
    from book_library.agent_checkpoint import PolicyRefusalError

    lib, passages = synthetic_library
    p_water = passages['Water and memory']['id']
    _write_synthetic_pilot(lib)
    pilot_file = lib.state / 'pilot' / 'evaluation.json'

    # Seed one golden-set query, baseline, and report as the author (no LIBRARY_AGENT_NAME).
    monkeypatch.delenv('LIBRARY_AGENT_NAME', raising=False)
    monkeypatch.delenv('LIBRARY_PROJECT', raising=False)
    added = ev.add_query(
        lib,
        'copper birds beside the river',
        query_type='direct',
        relevant_passage_ids=[p_water],
        status='approved',
        populate_candidates=True,
    )['query']
    ev.import_pilot_baseline(lib, save=True, resamples=0)
    saved_rep = ev.evaluate_golden_set(lib, engines=['exact'], statuses=('approved',), resamples=0, save=True)
    version_before = ev.load_golden_set(lib)['version']

    def run_cmd(*cmd_args):
        return cli_run(parser().parse_args(['--root', str(lib.root), 'eval', *cmd_args, '--json']))

    # 1. Under LIBRARY_AGENT_NAME, every mutating, paid-capable, or excerpt/query-reading eval action
    #    is refused as author-only BEFORE touching files or mutating state.
    monkeypatch.setenv('LIBRARY_AGENT_NAME', 'research-agent')
    author_only_invocations = [
        ('extract', '--limit', '5'),
        ('list',),
        ('show', added['id']),
        ('show', added['id'], '--refresh-candidates'),
        ('add', 'agent attempted question'),
        ('judge', added['id'], '--status', 'skipped'),
        ('review',),
        ('baseline', '--import', '--resamples', '0'),
        ('baseline', '--from-file', str(pilot_file), '--resamples', '0'),
        ('run', '--engine', 'exact', '--resamples', '0'),
        ('run', '--engine', 'openai', '--allow-paid', '--resamples', '0'),
    ]
    for inv in author_only_invocations:
        with pytest.raises(PolicyRefusalError) as refusal:
            run_cmd(*inv)
        assert refusal.value.refusal['rule'] == 'author_only_governance'
        assert refusal.value.refusal['override_allowed'] is False

    # Confirm zero golden-set mutations occurred.
    assert ev.load_golden_set(lib)['version'] == version_before

    # Verify CLI main() exits 1 with structured JSON policy_refused payload.
    old_argv = sys.argv
    try:
        sys.argv = ['library', '--root', str(lib.root), 'eval', 'run', '--engine', 'exact', '--json']
        assert cli_main() == 1
    finally:
        sys.argv = old_argv
    err_payload = json.loads(capsys.readouterr().err)
    assert err_payload['code'] == 'policy_refused'
    assert err_payload['policy_refusal']['rule'] == 'author_only_governance'

    # 2. Aggregate read-only eval commands (status, baseline, report, report --list) succeed in Agent CLI mode
    #    when no project forbids AI and expose zero private query text or book excerpts.
    course_ok = lib.create_course(term='Spring 2027', title='Open Seminar')
    proj_ok = lib.create_project(title='Allowed Study', course_id=course_ok['id'])
    monkeypatch.setenv('LIBRARY_PROJECT', proj_ok['id'])

    st = run_cmd('status')
    assert st['total_queries'] == 1
    assert 'copper birds beside the river' not in json.dumps(st)
    bl = run_cmd('baseline')
    assert bl['imported'] is True
    assert 'copper birds beside the river' not in json.dumps(bl)
    rep_list = run_cmd('report', '--list')
    assert len(rep_list['reports']) == 1
    rep_one = run_cmd('report', saved_rep['report_id'])
    assert rep_one['report_id'] == saved_rep['report_id']
    assert 'copper birds beside the river' not in json.dumps(rep_one)

    # 3. When the active project's Course/Project AI policy sets forbid_all_ai, even read-only
    #    aggregate eval commands are refused with rule='forbid_all_ai'.
    course_ban = lib.create_course(
        term='Fall 2027',
        title='No-AI Seminar',
        ai_policy_restrictions={'forbid_all_ai': True},
    )
    proj_ban = lib.create_project(title='Author-Only Paper', course_id=course_ban['id'])
    monkeypatch.setenv('LIBRARY_PROJECT', proj_ban['id'])
    for ro_inv in (
        ('status',),
        ('baseline',),
        ('report',),
        ('report', '--list'),
    ):
        with pytest.raises(PolicyRefusalError) as ban_err:
            run_cmd(*ro_inv)
        assert ban_err.value.refusal['rule'] == 'forbid_all_ai'


def test_atomic_write_size_cap_and_non_finite_json_rejection(synthetic_library, tmp_path, monkeypatch):
    lib, _passages = synthetic_library
    ev.add_query(lib, 'copper birds beside the river', populate_candidates=False)
    golden_path = ev._golden_set_path(lib)
    original_bytes = golden_path.read_bytes()

    # Direct atomic write rejects oversized payloads before replacing an existing file.
    with pytest.raises(ValueError, match='exceeds 128 bytes'):
        ev._atomic_json_strict(golden_path, {'blob': 'x' * 500}, label='Golden query set', max_bytes=128)
    assert golden_path.read_bytes() == original_bytes
    assert not [p for p in golden_path.parent.iterdir() if p.name.startswith('.golden-set.json')]

    # Golden-set save enforces the configured byte limit before replacing golden-set.json.
    monkeypatch.setattr(ev, 'MAX_STATE_FILE_BYTES', 200)
    with pytest.raises(ValueError, match='exceeds 200 bytes'):
        ev.add_query(lib, 'lanterns along the northern ridge', populate_candidates=False)
    assert golden_path.read_bytes() == original_bytes

    # Overflowing JSON numbers (parsed as +/-inf by json.loads) are rejected strictly.
    for bad_json in ('{"score": 1e309}', '{"score": -1e309}', '[1e400]'):
        with pytest.raises(ValueError, match='Non-finite JSON number'):
            ev._loads_strict_json(bad_json)
    bad_pilot = tmp_path / 'overflow-pilot.json'
    bad_pilot.write_text(
        '{"metrics": {"exact": {"mrr_at_10": 1e309, "known_anchor_hit_at_5": 0.5, "answerable_queries": 1}}}',
        encoding='utf-8',
    )
    with pytest.raises(ValueError, match='Non-finite JSON number'):
        ev.import_pilot_baseline(lib, source_path=bad_pilot, save=False, resamples=0)


def test_no_paid_guard_blocks_shared_budget_and_openai_paths(synthetic_library, monkeypatch):
    from book_library.budget import Budget, PaidRequestsDisabledError, paid_requests_are_allowed
    from book_library.public_config import accept_budget

    lib, passages = synthetic_library
    p_water = passages['Water and memory']['id']
    accept_budget(lib, initial_usd='10', monthly_usd='5', timezone='America/Chicago', approval_evidence='Test')
    ev.add_query(
        lib,
        'copper birds beside the river',
        query_type='direct',
        relevant_passage_ids=[p_water],
        status='approved',
        populate_candidates=False,
    )

    # Ensure no real OpenAI client is ever constructed even if a runner calls embed_openai directly.
    import openai as openai_mod

    def fail_client(*_args, **_kwargs):
        raise AssertionError('OpenAI client must not be constructed in no-paid mode')

    monkeypatch.setattr(openai_mod, 'OpenAI', fail_client)
    dispatched_calls = 0

    def fake_embed(*_args, **_kwargs):
        nonlocal dispatched_calls
        dispatched_calls += 1
        return np.ones((1, provider.OPENAI_DIMENSIONS), dtype=np.float32)

    blocked: list[str] = []

    def reserve_runner(lib_arg, _query, _top_k, _opts):
        try:
            Budget(lib_arg.state).reserve(100, 'monthly')
        except PaidRequestsDisabledError:
            blocked.append('reserve')
            raise
        return []

    def reserve_review_runner(lib_arg, _query, _top_k, _opts):
        try:
            Budget(lib_arg.state).reserve_review()
        except PaidRequestsDisabledError:
            blocked.append('reserve_review')
            raise
        return []

    def direct_embed_runner(lib_arg, query, _top_k, _opts):
        try:
            provider.embed_openai(lib_arg.state, [query], scope='monthly')
        except PaidRequestsDisabledError:
            blocked.append('embed_openai')
            raise
        return []

    def dispatch_embed_runner(lib_arg, query, _top_k, _opts):
        try:
            provider.dispatch_embed_openai(fake_embed, lib_arg.state, [query], scope='monthly')
        except PaidRequestsDisabledError:
            blocked.append('dispatch_embed_openai')
            raise
        return []

    costs_path = lib.state / 'costs.jsonl'
    costs_before = costs_path.read_text(encoding='utf-8') if costs_path.exists() else ''

    report = ev.evaluate_golden_set(
        lib,
        custom_engines={
            'r_reserve': ev.EngineSpec(name='r_reserve', description='Reserve probe', runner=reserve_runner, local_only=False),
            'r_review': ev.EngineSpec(name='r_review', description='Review probe', runner=reserve_review_runner, local_only=False),
            'r_embed': ev.EngineSpec(name='r_embed', description='Embed probe', runner=direct_embed_runner, local_only=False),
            'r_dispatch': ev.EngineSpec(name='r_dispatch', description='Dispatch probe', runner=dispatch_embed_runner, local_only=False),
        },
        engines=['r_reserve', 'r_review', 'r_embed', 'r_dispatch'],
        statuses=('approved',),
        allow_paid=False,
        resamples=0,
        save=False,
    )
    assert set(blocked) == {'reserve', 'reserve_review', 'embed_openai', 'dispatch_embed_openai'}
    assert dispatched_calls == 0
    assert report['paid_requests_made'] == 0
    for name in ('r_reserve', 'r_review', 'r_embed', 'r_dispatch'):
        assert report['engines'][name]['overall']['errored_queries'] == 1
        assert report['engines'][name]['overall']['evaluated_queries'] == 0
    costs_after = costs_path.read_text(encoding='utf-8') if costs_path.exists() else ''
    assert costs_after == costs_before
    assert paid_requests_are_allowed() is True


def test_unreadable_or_symlinked_pilot_cache_fails_closed_before_openai_billing(synthetic_library, tmp_path, monkeypatch):
    import errno as errno_mod
    import os as os_mod

    lib, _passages = synthetic_library
    approve(lib, 'openai')
    openai_calls = fake_openai(monkeypatch, lib.state)
    sem.build_index(lib)
    openai_calls.clear()  # Reset after initial index build; watch query-time billing only.

    query_text = 'copper birds beside the river'
    config = sem._current(lib)['config']
    config_hash = provider.canonical_hash(config)
    key = provider.canonical_hash({'query': query_text, 'kind': 'query', 'config': config}) + '.npy'

    pilot_qdir = lib.state / 'pilot' / 'openai' / 'queries' / config_hash
    pilot_qdir.mkdir(parents=True, exist_ok=True)
    pilot_file = pilot_qdir / key

    # Case A: Symlinked pilot query cache file raises ValueError before calling embed_openai.
    outside_vec = tmp_path / 'outside.npy'
    outside_vec.write_bytes(b'not-a-valid-cache')
    pilot_file.symlink_to(outside_vec)
    with pytest.raises(ValueError, match='Pilot query cache file must be an ordinary file'):
        sem.search(lib, query_text, cached_only=False, allow_paid=True)
    assert len(openai_calls) == 0

    # Case B: Unreadable pilot query cache (PermissionError on lstat) fails closed before billing.
    pilot_file.unlink()
    pilot_file.write_bytes(b'placeholder')
    real_lstat = os_mod.lstat
    fault_hit = False

    def deny_pilot_lstat(path, *args, **kwargs):
        nonlocal fault_hit
        if Path(path) == pilot_file:
            fault_hit = True
            raise PermissionError(errno_mod.EACCES, 'Permission denied', str(path))
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(os_mod, 'lstat', deny_pilot_lstat)
    with pytest.raises(ValueError, match='Pilot query cache file is not accessible'):
        sem.search(lib, query_text, cached_only=False, allow_paid=True)
    assert fault_hit is True
    assert len(openai_calls) == 0

    # Case C: Confirmed FileNotFoundError (pilot cache absent) allows normal paid OpenAI embedding.
    monkeypatch.setattr(os_mod, 'lstat', real_lstat)
    pilot_file.unlink()
    hits = sem.search(lib, query_text, cached_only=False, allow_paid=True)
    assert len(openai_calls) == 1
    assert len(hits) >= 1


def test_cached_local_pooling_skips_local_revision_and_survives_missing_optional_deps(synthetic_library, monkeypatch):
    lib, passages = synthetic_library
    p_water = passages['Water and memory']['id']
    approve(lib, 'local')
    sem.build_index(lib)
    # Seed cached query embedding for the local semantic index while local_revision is available.
    sem.search(lib, 'copper birds beside the river')

    rev_calls: list[int] = []

    def missing_local_deps():
        rev_calls.append(1)
        raise ModuleNotFoundError("No module named 'sentence_transformers'")

    monkeypatch.setattr(provider, 'local_revision', missing_local_deps)

    # Cached-only search and local candidate pooling must NOT invoke local_revision().
    cached_hits = sem.search(lib, 'copper birds beside the river', cached_only=True)
    assert cached_hits
    assert rev_calls == []

    pooled = ev.pool_local_candidates(lib, 'copper birds beside the river', include_semantic_cached=True)
    assert any(c['passage_id'] == p_water for c in pooled)
    assert any('semantic_cached' in c['candidate_engines'] for c in pooled)
    assert rev_calls == []

    # Even if semantic_library.search raises ImportError directly, exact pooling still succeeds.
    import_hit = False

    def broken_semantic_search(*_args, **_kwargs):
        nonlocal import_hit
        import_hit = True
        raise ModuleNotFoundError("No module named 'torch'")

    monkeypatch.setattr(sem, 'search', broken_semantic_search)
    exact_only = ev.pool_local_candidates(lib, 'copper birds beside the river', include_semantic_cached=True)
    assert import_hit is True
    assert any(c['passage_id'] == p_water and c['candidate_engines'] == ['exact'] for c in exact_only)
    added = ev.add_query(lib, 'copper birds beside the river', populate_candidates=True)['query']
    assert any(c['passage_id'] == p_water for c in added['candidates'])
    refreshed = ev.refresh_query_candidates(lib, added['id'])['query']
    assert any(c['passage_id'] == p_water for c in refreshed['candidates'])


def test_semantic_window_offset_retained_in_candidate_excerpt_and_read_offset(tmp_path, monkeypatch):
    root = tmp_path / 'long-passage-books'
    prefix = ('Quiet coastal stones line the outer harbor walkway. ' * 22).strip()
    marker = 'Amber lighthouse beacon glows softly above the northern shoals at midnight.'
    suffix = (' Distant gulls circle the harbor pilings until sunrise.' * 6).strip()
    long_text = f'{prefix} {marker} {suffix}'
    marker_start = long_text.index(marker)
    assert marker_start > 900

    book = docx(root / 'HarborBook' / 'HarborBook.docx', [
        ('Heading1', 'Northern Shoals'),
        long_text,
    ])
    lib = seed(root, [{'title': 'Harbor Notes', 'author': 'C. Example', 'paths': [book]}])
    hit = lib.search('amber lighthouse beacon', engine='exact')['direct'][0]
    pid = hit['id']
    work_id = hit['work_id']

    monkeypatch.setattr(
        sem,
        'search',
        lambda *_a, **_kw: [{
            'passage_id': pid,
            'work_id': work_id,
            'char_start': marker_start,
            'char_end': marker_start + len(marker),
            'score': 0.91,
        }],
    )
    # Query has zero exact matches so pooling relies on the cached semantic window hit.
    pooled = ev.pool_local_candidates(lib, 'solitary maritime night signal', include_semantic_cached=True)
    assert len(pooled) == 1
    cand = pooled[0]
    expected_offset = marker_start - 180
    assert cand['read_offset'] == expected_offset
    assert cand['excerpt'].startswith('…')
    assert marker in cand['excerpt']

    added = ev.add_query(lib, 'solitary maritime night signal', populate_candidates=True)['query']
    reloaded = ev.get_query(lib, added['id'])['query']
    assert reloaded['candidates'][0]['read_offset'] == expected_offset
    assert marker in reloaded['candidates'][0]['excerpt']

    for bad_offset in (-1, True, '10'):
        with pytest.raises(ValueError, match='read_offset'):
            ev._normalize_candidate({'passage_id': pid, 'read_offset': bad_offset})


def test_extract_dedupe_preserves_explicit_query_types_and_no_support(synthetic_library, tmp_path):
    lib, passages = synthetic_library
    p_water = passages['Water and memory']['id']

    # Seed two cached semantic query sidecars (no explicit query_type in cache metadata).
    qdir = lib.state / 'semantic' / 'queries' / 'cfg_explicit'
    qdir.mkdir(parents=True, exist_ok=True)
    for stem, qtext in (
        ('a' * 64, 'Does the harbor mention obsidian towers?'),
        ('b' * 64, 'Quiet bells across winter valleys'),
    ):
        (qdir / f'{stem}.npy').write_bytes(b'vec')
        atomic_json(qdir / f'{stem}.json', {
            'query': qtext,
            'query_hash': stem,
            'engine': 'openai',
            'config_hash': 'cfg_explicit',
            'cached_at': '2026-01-01T00:00:00Z',
        })

    # Seed source JSONL with explicit query_type labels colliding with the cached queries,
    # plus a positive-ID query followed by a conflicting no_support duplicate.
    src = tmp_path / 'explicit-queries.jsonl'
    src.write_text(
        '\n'.join([
            json.dumps({
                'query': 'does the harbor mention obsidian towers?',
                'query_type': 'no_support',
                'notes': 'Out-of-corpus verification',
            }),
            json.dumps({
                'query': 'quiet bells across winter valleys',
                'query_type': 'conceptual',
            }),
            json.dumps({
                'query': 'copper birds beside the river',
                'query_type': 'direct',
                'relevant_passage_ids': [p_water],
            }),
            json.dumps({
                'query': 'Copper Birds Beside The River',
                'query_type': 'no_support',
            }),
        ]) + '\n',
        encoding='utf-8',
    )

    ev.extract_candidates(lib, sources=[src], populate_candidates=False)
    golden = ev.load_golden_set(lib)
    by_norm = {ev._normalize_query(q['query']): q for q in golden['queries']}

    nosup = by_norm[ev._normalize_query('Does the harbor mention obsidian towers?')]
    assert nosup['query'] == 'Does the harbor mention obsidian towers?'
    assert nosup['query_type'] == 'no_support'
    assert nosup['has_cached_embedding'] is True
    assert nosup['cached_embedding_engines'] == ['openai']
    assert nosup['notes'] == 'Out-of-corpus verification'
    assert '_explicit_query_type' not in nosup

    conc = by_norm[ev._normalize_query('Quiet bells across winter valleys')]
    assert conc['query'] == 'Quiet bells across winter valleys'
    assert conc['query_type'] == 'conceptual'
    assert conc['has_cached_embedding'] is True

    positive = by_norm[ev._normalize_query('copper birds beside the river')]
    assert positive['query_type'] == 'direct'
    assert positive['relevant_passage_ids'] == [p_water]


def test_pilot_baseline_cutoff_limit_and_manifest_hash_verification(synthetic_library, tmp_path):
    lib, _passages = synthetic_library
    _write_synthetic_pilot(lib)

    # Cutoffs beyond the frozen pilot's top-10 record must be rejected.
    for bad_ks in ((1, 5, 11), (1, 5, 20)):
        with pytest.raises(ValueError, match='between 1 and 10'):
            ev.import_pilot_baseline(lib, ks=bad_ks, save=False, resamples=0)
    ok_baseline = ev.import_pilot_baseline(lib, ks=(1, 3, 5, 10), save=False, resamples=0)
    assert ok_baseline['manifest_verified'] is True
    assert ok_baseline['coverage_books'] == 12

    # Case A: Standalone pilot evaluation file with no adjacent manifest.json.
    standalone_dir = tmp_path / 'standalone-pilot'
    standalone_dir.mkdir()
    standalone_eval = standalone_dir / 'evaluation.json'
    base_payload = {
        'evaluated_at': '2026-04-12T00:00:00Z',
        'generation': 'gen_standalone',
        'frozen_manifest_sha256': 'a' * 64,
        'metrics': {
            'exact': {'mrr_at_10': 0.5, 'known_anchor_hit_at_5': 0.6, 'answerable_queries': 7},
        },
        'details': [],
    }
    atomic_json(standalone_eval, base_payload)
    unverified = ev.import_pilot_baseline(lib, source_path=standalone_eval, save=False, resamples=0)
    assert unverified['manifest_verified'] is False
    assert unverified['coverage_books'] is None
    assert 'corpus book count unverified' in unverified['comparability_note']
    assert '12-book' not in unverified['comparability_note']
    assert '7 answerable queries' in unverified['comparability_note']

    # Case B: Adjacent manifest.json whose digest does NOT match frozen_manifest_sha256 is ignored.
    wrong_manifest = {'generation': 'gen_other', 'work_ids': ['w1', 'w2', 'w3'], 'query_count': 99}
    atomic_json(standalone_dir / 'manifest.json', wrong_manifest)
    mismatched = ev.import_pilot_baseline(lib, source_path=standalone_eval, save=False, resamples=0)
    assert mismatched['manifest_verified'] is False
    assert mismatched['coverage_books'] is None
    assert mismatched['query_count'] is None
    assert 'corpus book count unverified' in mismatched['comparability_note']

    # Case C: Adjacent manifest.json matching frozen_manifest_sha256 verifies exact book count.
    matching_manifest = {'generation': 'gen_standalone', 'work_ids': ['w1', 'w2', 'w3', 'w4'], 'query_count': 7}
    base_payload['frozen_manifest_sha256'] = ev._canonical_hash(matching_manifest)
    atomic_json(standalone_eval, base_payload)
    atomic_json(standalone_dir / 'manifest.json', matching_manifest)
    verified = ev.import_pilot_baseline(lib, source_path=standalone_eval, save=False, resamples=0)
    assert verified['manifest_verified'] is True
    assert verified['coverage_books'] == 4
    assert '4-book pilot' in verified['comparability_note']

    # Case D: Pilot report WITHOUT frozen_manifest_sha256 (or with blank digest) never trusts
    # an adjacent manifest.json; coverage remains unverified.
    for missing_sha_payload in (
        {k: v for k, v in base_payload.items() if k != 'frozen_manifest_sha256'},
        {**base_payload, 'frozen_manifest_sha256': '   '},
    ):
        atomic_json(standalone_eval, missing_sha_payload)
        no_hash = ev.import_pilot_baseline(lib, source_path=standalone_eval, save=False, resamples=0)
        assert no_hash['manifest_verified'] is False
        assert no_hash['frozen_manifest_sha256'] is None
        assert no_hash['coverage_books'] is None
        assert no_hash['query_count'] is None
        assert 'corpus book count unverified' in no_hash['comparability_note']
        assert '4-book' not in no_hash['comparability_note']

    # CLI report formatter reflects verified vs unverified baseline coverage honestly.
    text_unverified = evaluation_cli.format_report_text({
        'report_id': 'rep_1',
        'generated_at': '2026-04-12T00:00:00Z',
        'answerable_query_count': 0,
        'no_support_query_count': 0,
        'paid_requests_made': 0,
        'engines': {},
        'baseline_reference': unverified,
    })
    assert 'corpus book count unverified' in text_unverified
    assert '12 books' not in text_unverified
    text_verified = evaluation_cli.format_report_text({
        'report_id': 'rep_2',
        'generated_at': '2026-04-12T00:00:00Z',
        'answerable_query_count': 0,
        'no_support_query_count': 0,
        'paid_requests_made': 0,
        'engines': {},
        'baseline_reference': verified,
    })
    assert '4 books, historical reference only' in text_verified


def test_report_warnings_propagation_no_support_cli_format_and_review_pagination(synthetic_library, monkeypatch):
    lib, passages = synthetic_library
    p_water = passages['Water and memory']['id']

    ev.add_query(
        lib,
        'copper birds beside the river',
        query_type='direct',
        relevant_passage_ids=[p_water],
        status='approved',
        populate_candidates=False,
    )
    ev.add_query(
        lib,
        'clockwork zeppelins on distant moons',
        query_type='no_support',
        status='approved',
        populate_candidates=False,
    )

    coverage_msg = '1 source is local-only and excluded from external semantic search.'

    def warning_runner(_lib_arg, query, _top_k, _opts):
        if 'copper' in query:
            return ev.RetrievalResponse(
                hits=[ev.RetrievalHit(passage_id=p_water)],
                direct_count=1,
                warnings=(coverage_msg, coverage_msg),
            )
        return ev.RetrievalResponse(hits=[], direct_count=0, warnings=(coverage_msg,))

    report = ev.evaluate_golden_set(
        lib,
        custom_engines={
            'warn_eng': ev.EngineSpec(name='warn_eng', description='Warning probe', runner=warning_runner, local_only=True),
        },
        engines=['warn_eng'],
        statuses=('approved',),
        resamples=0,
        save=False,
    )
    assert report['engines']['warn_eng']['warnings'] == [coverage_msg]
    assert f'Engine "warn_eng": {coverage_msg}' in report['warnings']
    assert all(row.get('warnings') == [coverage_msg] for row in report['details'])

    formatted = evaluation_cli.format_report_text(report)
    assert coverage_msg in formatted
    assert 'no_support (evaluated 1/1): abstain_rate=1.000; mean_direct_hits=0.00' in formatted

    # Interactive review paginates beyond the first 500-item page rather than truncating.
    q1 = ev.add_query(lib, 'page one first question', populate_candidates=False)['query']
    q2 = ev.add_query(lib, 'page one second question', populate_candidates=False)['query']
    q3 = ev.add_query(lib, 'page two third question', populate_candidates=False)['query']
    requested_offsets: list[int] = []

    def paged_list_queries(_lib_arg, *, status='all', query_type=None, limit=500, offset=0):
        requested_offsets.append(offset)
        if offset == 0:
            return {'queries': [q1, q2], 'total': 3, 'has_more': True}
        if offset == 2:
            return {'queries': [q3], 'total': 3, 'has_more': False}
        return {'queries': [], 'total': 3, 'has_more': False}

    monkeypatch.setattr(ev, 'list_queries', paged_list_queries)
    responses = iter(['s', 's', 's'])
    lines: list[str] = []
    summary = evaluation_cli.interactive_review(
        lib,
        status='pending',
        input_fn=lambda _prompt: next(responses),
        output_fn=lines.append,
    )
    assert requested_offsets == [0, 2]
    assert summary['skipped'] == 3
    assert summary['reviewed'] == 3
    assert summary['remaining'] == 0
    assert any('Question 3 of 3' in line for line in lines)


def test_semantic_engine_reports_coverage_counts_and_warnings_for_pending_and_local_only(synthetic_library, tmp_path, monkeypatch):
    from book_library.ai_permissions import set_work_permission

    lib, passages = synthetic_library
    p_water = passages['Water and memory']['id']
    w_quiet = passages['Julian of Norwich']['work_id']

    set_work_permission(lib, w_quiet, 'local_only', reason='Keep synthetic volume local only')
    approve(lib, 'openai')
    fake_openai(monkeypatch, lib.state)
    sem.build_index(lib)
    # Cache the evaluation query vector so evaluation runs strictly at $0.00 (allow_paid=False).
    sem.search(lib, 'copper birds beside the river', cached_only=False, allow_paid=True)

    ev.add_query(
        lib,
        'copper birds beside the river',
        query_type='direct',
        relevant_passage_ids=[p_water],
        status='approved',
        populate_candidates=False,
    )

    rep_local_only = ev.evaluate_golden_set(
        lib,
        engines=['semantic'],
        statuses=('approved',),
        allow_paid=False,
        resamples=0,
        save=False,
    )
    sem_meta = rep_local_only['engines']['semantic']['metadata']
    assert sem_meta['semantic_engine'] == 'openai'
    assert sem_meta['coverage_books'] == 1
    assert sem_meta['total_books'] == 2
    assert sem_meta['eligible_books'] == 1
    assert sem_meta['eligible_unindexed_books'] == 0
    assert sem_meta['local_only_books'] == 1
    assert sem_meta['local_only_skipped_books'] == 1
    assert sem_meta['pending'] is False
    assert any('1 local-only source is excluded from external semantic search' in w for w in rep_local_only['engines']['semantic']['warnings'])
    assert any('Engine "semantic": 1 local-only source is excluded' in w for w in rep_local_only['warnings'])

    formatted_local = evaluation_cli.format_report_text(rep_local_only)
    assert 'coverage: 1/2 books indexed (1 local-only excluded)' in formatted_local
    assert '1 local-only source is excluded from external semantic search' in formatted_local

    # Add a third book and re-index exact text without rebuilding the semantic index
    # so semantic_library.status genuinely reports pending=True and 1 eligible unindexed book.
    book_c = docx(lib.root / 'HarborBook' / 'HarborBook.docx', [
        ('Heading1', 'Tidal Lanterns'),
        'Tidal lanterns shimmer across the winter pier at dusk.',
    ])
    catalog = read_json(lib.root / '.catalog' / 'library.json')
    catalog['books'].append({
        'folder': str(book_c.parent),
        'title': 'Harbor Lights',
        'author': 'C. Example',
        'files': [{'path': str(book_c)}],
    })
    atomic_json(lib.root / '.catalog' / 'library.json', catalog)
    lib.sync(semantic=False)

    rep_pending = ev.evaluate_golden_set(
        lib,
        engines=['semantic'],
        statuses=('approved',),
        allow_paid=False,
        resamples=0,
        save=False,
    )
    pending_meta = rep_pending['engines']['semantic']['metadata']
    assert pending_meta['coverage_books'] == 1
    assert pending_meta['total_books'] == 3
    assert pending_meta['eligible_books'] == 2
    assert pending_meta['eligible_unindexed_books'] == 1
    assert pending_meta['local_only_skipped_books'] == 1
    assert pending_meta['pending'] is True
    sem_warnings = rep_pending['engines']['semantic']['warnings']
    assert any('pending changes (1 eligible book is not yet indexed)' in w for w in sem_warnings)
    assert any('1 local-only source is excluded from external semantic search' in w for w in sem_warnings)

    formatted_pending = evaluation_cli.format_report_text(rep_pending)
    assert 'coverage: 1/3 books indexed (1 pending, 1 local-only excluded)' in formatted_pending
    assert 'pending changes (1 eligible book is not yet indexed)' in formatted_pending
