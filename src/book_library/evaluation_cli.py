"""`library eval`: private golden query set, candidate extraction, pilot baseline reference, and retrieval evaluation."""
from __future__ import annotations

import json
import math
from pathlib import Path
import sys
from typing import Any, Callable

from . import evaluation as ev

ACTIONS = ('status', 'extract', 'list', 'show', 'add', 'judge', 'review', 'baseline', 'run', 'report')


def add_parser(subparsers):
    command = subparsers.add_parser(
        'eval',
        help='Manage private golden evaluation queries, judgments, pilot baseline, and retrieval metrics',
    )
    command.add_argument('action', choices=ACTIONS, nargs='?', default='status')
    command.add_argument('target', nargs='?', help='Query ID (show/judge), query text (add), or report ID (report)')
    command.add_argument('--source', action='append', default=[], type=Path, help='extract: local JSON/JSONL/text file of candidate queries (repeatable)')
    command.add_argument('--include-pilot', action='store_true', help='extract: include frozen pilot queries read-only as review candidates')
    command.add_argument('--cached-only-candidates', action='store_true', help='extract: keep only queries with an existing cached semantic vector')
    command.add_argument('--limit', type=int, default=None, help='extract/list/report --list: maximum items to select or list (default 100; 25 for report --list)')
    command.add_argument('--offset', type=int, default=None, help='list: pagination offset (default 0)')
    command.add_argument('--candidates', type=int, default=None, help='extract/add/show --refresh-candidates: local candidate passages per query (default 5)')
    command.add_argument('--no-populate', action='store_true', help='extract/add: do not populate local candidate passages')
    command.add_argument('--refresh-candidates', action='store_true', help='show: refresh local candidate passages before displaying')
    command.add_argument('--status', default=None, choices=['all', *ev.QUERY_STATUSES], help='Filter or set review status')
    command.add_argument('--query-type', action='append', default=[], choices=list(ev.QUERY_TYPES), help='Filter or set query type')
    command.add_argument('--relevant', action='append', default=[], help='judge/add: mark passage ID relevant (repeatable)')
    command.add_argument('--not-relevant', action='append', default=[], help='judge: mark passage ID not relevant (repeatable)')
    command.add_argument('--clear-relevant', action='append', default=[], help='judge: remove passage ID from relevant set (repeatable)')
    command.add_argument('--clear-not-relevant', action='append', default=[], help='judge: remove passage ID from not-relevant set (repeatable)')
    command.add_argument('--relevant-section', action='append', default=[], help='judge/add: mark section ID relevant (repeatable)')
    command.add_argument('--clear-relevant-section', action='append', default=[], help='judge: remove explicit section ID from relevant set (repeatable)')
    command.add_argument('--notes', default=None, help='judge/add: reviewer note (up to 4,000 characters)')
    command.add_argument('--version', type=int, default=None, help='judge/add: optimistic-lock golden-set version')
    command.add_argument('--import', dest='import_baseline', action='store_true', help='baseline: import frozen pilot results read-only')
    command.add_argument('--from-file', type=Path, default=None, help='baseline: explicit path to a pilot evaluation.json file')
    command.add_argument('--engine', action='append', default=[], help='run: registered engine name to evaluate (repeatable; default exact)')
    command.add_argument('--plan-comparison', action='store_true', help='run: compare all three planned configurations (OpenAI-only, OpenAI + fusion + rerank, Local + fusion + rerank)')
    command.add_argument('--local-candidate', action='append', default=[], help='run (with --plan-comparison): local embedding candidate ID to evaluate (repeatable)')
    command.add_argument('--cache-dir', type=Path, default=None, help='run: optional local Hugging Face cache directory for local embedding candidate weights')
    command.add_argument('--k', default=None, help='run/baseline: comma-separated top-k cutoffs (default 1,3,5,10)')
    command.add_argument('--reranker', default=None, help='run: local reranker backend for hybrid_rerank (default: lexical; optional: fastembed, cross-encoder)')
    command.add_argument('--reranker-model', default=None, help='run: override local reranker model identifier')
    command.add_argument('--rrf-k', type=int, default=None, help='run: Reciprocal Rank Fusion constant k (default 60)')
    command.add_argument('--rerank-top-n', type=int, default=None, help='run: top fused candidates sent to the local reranker (default 25)')
    command.add_argument('--resamples', type=int, default=None, help='run/baseline: bootstrap resamples (default 2000)')
    command.add_argument('--confidence', type=float, default=None, help='run/baseline: confidence level (default 0.95)')
    command.add_argument('--seed', type=int, default=None, help='extract/run/baseline: deterministic random seed')
    command.add_argument('--allow-paid', action='store_true', help='run: permit paid provider queries when uncached (default: cached-only)')
    command.add_argument('--strict', action='store_true', help='run: fail immediately if any query is uncached or errors')
    command.add_argument('--no-save', action='store_true', help='run/baseline --import: return result without writing under .library/evaluation')
    command.add_argument('--list', dest='list_reports', action='store_true', help='report: list saved private evaluation reports')
    return command


_FLAG_NAMES: dict[str, str] = {
    'source': '--source',
    'include_pilot': '--include-pilot',
    'cached_only_candidates': '--cached-only-candidates',
    'limit': '--limit',
    'offset': '--offset',
    'candidates': '--candidates',
    'no_populate': '--no-populate',
    'refresh_candidates': '--refresh-candidates',
    'status': '--status',
    'query_type': '--query-type',
    'relevant': '--relevant',
    'not_relevant': '--not-relevant',
    'clear_relevant': '--clear-relevant',
    'clear_not_relevant': '--clear-not-relevant',
    'relevant_section': '--relevant-section',
    'clear_relevant_section': '--clear-relevant-section',
    'notes': '--notes',
    'version': '--version',
    'import_baseline': '--import',
    'from_file': '--from-file',
    'engine': '--engine',
    'plan_comparison': '--plan-comparison',
    'local_candidate': '--local-candidate',
    'cache_dir': '--cache-dir',
    'k': '--k',
    'reranker': '--reranker',
    'reranker_model': '--reranker-model',
    'rrf_k': '--rrf-k',
    'rerank_top_n': '--rerank-top-n',
    'resamples': '--resamples',
    'confidence': '--confidence',
    'seed': '--seed',
    'allow_paid': '--allow-paid',
    'strict': '--strict',
    'no_save': '--no-save',
    'list_reports': '--list',
}


def _option_supplied(args, attr: str) -> bool:
    value = getattr(args, attr, None)
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    if isinstance(value, list):
        return len(value) > 0
    return True


def _forbid_unsupported(
    args,
    allowed_flags: set[str],
    *,
    allow_target: bool = False,
    action_label: str | None = None,
) -> None:
    label = action_label or f'eval {args.action}'
    if not allow_target and getattr(args, 'target', None) is not None:
        raise ValueError(f'`library {label}` does not accept a positional target argument.')
    bad = [
        flag
        for attr, flag in _FLAG_NAMES.items()
        if attr not in allowed_flags and _option_supplied(args, attr)
    ]
    if bad:
        raise ValueError(f'Unsupported option(s) for `library {label}`: {", ".join(bad)}.')


def _parse_ks(raw: str) -> tuple[int, ...]:
    parts = [part.strip() for part in str(raw).split(',') if part.strip()]
    if not parts:
        raise ValueError('Provide at least one positive integer cutoff for --k.')
    try:
        values = tuple(int(part) for part in parts)
    except ValueError:
        raise ValueError('Top-k cutoffs (--k) must be comma-separated integers, e.g. 1,3,5,10.') from None
    return values


def _parse_indices(spec: str, maximum: int) -> list[int]:
    if maximum <= 0:
        raise ValueError('No candidate passages are available to select; use "f" to refresh or "p <passage_id>".')
    indices: list[int] = []
    for token in spec.replace(',', ' ').split():
        try:
            num = int(token)
        except ValueError:
            raise ValueError(f'Expected candidate numbers between 1 and {maximum}, got "{token}".') from None
        if not 1 <= num <= maximum:
            raise ValueError(f'Candidate number {num} is out of range (1..{maximum}).')
        if num - 1 not in indices:
            indices.append(num - 1)
    if not indices:
        raise ValueError(f'Provide one or more candidate numbers between 1 and {maximum}.')
    return indices


def interactive_review(
    lib,
    *,
    status: str = 'pending',
    query_type: str = '',
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
) -> dict[str, Any]:
    """Accessible, keyboard-only terminal review flow for spot-checking golden-set judgments.

    Never makes paid provider calls. Saves every decision immediately to the
    shared `.library/evaluation/golden-set.json` so CLI and web review stay in sync.
    """
    queue_ids: list[str] = []
    offset = 0
    while True:
        listing = ev.list_queries(lib, status=status, query_type=query_type, limit=500, offset=offset)
        batch = listing['queries']
        if not batch:
            break
        queue_ids.extend(item['id'] for item in batch)
        if not listing.get('has_more'):
            break
        offset += len(batch)
    if not queue_ids:
        output_fn('No golden-set questions match that filter.')
        return {'reviewed': 0, 'approved': 0, 'skipped': 0, 'remaining': 0}

    reviewed = approved = skipped = 0
    pos = 0
    while 0 <= pos < len(queue_ids):
        qid = queue_ids[pos]
        try:
            record = ev.get_query(lib, qid)
        except ev.EvaluationNotFoundError:
            output_fn(f'Question {qid} is no longer in the golden set; advancing.')
            pos += 1
            continue
        item = record['query']
        version = record['version']
        candidates = item['candidates']
        output_fn('')
        output_fn(f'Question {pos + 1} of {len(queue_ids)} ({item["id"]})')
        output_fn(f'Query: {item["query"]}')
        output_fn(f'Type: {item["query_type"]} | Status: {item["status"]} | Cached embedding: {"yes" if item["has_cached_embedding"] else "no"}')
        if item['notes']:
            output_fn(f'Notes: {item["notes"]}')
        if item.get('explicit_relevant_section_ids'):
            output_fn(f'Explicit relevant sections: {", ".join(item["explicit_relevant_section_ids"])}')
        if candidates:
            output_fn('Candidate passages:')
            for idx, cand in enumerate(candidates, start=1):
                pid = cand['passage_id']
                mark = 'RELEVANT' if pid in item['relevant_passage_ids'] else ('NOT RELEVANT' if pid in item['not_relevant_passage_ids'] else 'UNJUDGED')
                output_fn(f'  {idx}. [{mark}] {cand["title"]} — {cand["attribution"]} ({cand["heading"]}) [{pid}]')
                excerpt = ' '.join(cand['excerpt'].split())[:260]
                if excerpt:
                    output_fn(f'     {excerpt}')
        else:
            output_fn('Candidate passages: none pooled yet. Enter "f" to search locally.')
        output_fn('Commands: r <nums> (relevant), n <nums> (not relevant), p <passage_id> (add relevant ID), cs [section_id] (clear explicit sections), t <type>, m <note>, f (refresh local candidates), a (approve & next), s (skip & next), next, prev, q (quit)')

        while True:
            try:
                raw_cmd = input_fn('review> ').strip()
            except EOFError:
                raw_cmd = 'q'
            if not raw_cmd:
                continue
            parts = raw_cmd.split(None, 1)
            verb = parts[0].lower()
            arg = parts[1].strip() if len(parts) > 1 else ''
            try:
                if verb == 'q':
                    return {'reviewed': reviewed, 'approved': approved, 'skipped': skipped, 'remaining': len(queue_ids) - pos}
                if verb in ('next', 'j'):
                    pos += 1
                    break
                if verb in ('prev', 'b', 'k'):
                    pos = max(0, pos - 1)
                    break
                if verb == 'f':
                    refreshed = ev.refresh_query_candidates(lib, qid, expected_version=version)
                    version = refreshed['version']
                    output_fn(f'Refreshed {len(refreshed["query"]["candidates"])} local candidate passages.')
                    break
                if verb == 'r':
                    idxs = _parse_indices(arg, len(candidates))
                    pids = [candidates[i]['passage_id'] for i in idxs]
                    res = ev.update_judgment(lib, qid, add_relevant=pids, expected_version=version)
                    version = res['version']
                    output_fn(f'Marked relevant: {", ".join(pids)}')
                    break
                if verb == 'n':
                    idxs = _parse_indices(arg, len(candidates))
                    pids = [candidates[i]['passage_id'] for i in idxs]
                    res = ev.update_judgment(lib, qid, add_not_relevant=pids, expected_version=version)
                    version = res['version']
                    output_fn(f'Marked not relevant: {", ".join(pids)}')
                    break
                if verb == 'p':
                    if not arg:
                        raise ValueError('Provide a passage ID after "p".')
                    res = ev.update_judgment(lib, qid, add_relevant=[arg], expected_version=version)
                    version = res['version']
                    output_fn(f'Added relevant passage: {arg}')
                    break
                if verb == 'cs':
                    if arg:
                        res = ev.update_judgment(lib, qid, remove_relevant_sections=[arg], expected_version=version)
                        output_fn(f'Removed explicit relevant section: {arg}')
                    else:
                        res = ev.update_judgment(lib, qid, relevant_section_ids=[], expected_version=version)
                        output_fn('Cleared explicit relevant sections.')
                    version = res['version']
                    break
                if verb == 't':
                    if arg not in ev.QUERY_TYPES:
                        raise ValueError(f'Choose one of: {", ".join(ev.QUERY_TYPES)}.')
                    res = ev.update_judgment(lib, qid, query_type=arg, expected_version=version)
                    version = res['version']
                    output_fn(f'Query type set to: {arg}')
                    break
                if verb == 'm':
                    res = ev.update_judgment(lib, qid, notes=arg, expected_version=version)
                    version = res['version']
                    output_fn('Note saved.')
                    break
                if verb == 'a':
                    ev.update_judgment(lib, qid, status='approved', expected_version=version)
                    reviewed += 1
                    approved += 1
                    output_fn('Approved.')
                    pos += 1
                    break
                if verb == 's':
                    ev.update_judgment(lib, qid, status='skipped', expected_version=version)
                    reviewed += 1
                    skipped += 1
                    output_fn('Skipped.')
                    pos += 1
                    break
                output_fn('Unknown command. Use r, n, p, cs, t, m, f, a, s, next, prev, or q.')
            except ev.EvaluationConflictError as exc:
                output_fn(f'Conflict: {exc} Reloading latest saved question.')
                break
            except ValueError as exc:
                output_fn(f'Error: {exc}')

    return {'reviewed': reviewed, 'approved': approved, 'skipped': skipped, 'remaining': 0}


def _format_ci_metric(metric: dict[str, Any], *, signed: bool = False) -> str:
    mean = metric.get('mean')
    if not isinstance(mean, (int, float)) or isinstance(mean, bool):
        return 'n/a'
    fmt = '{:+.3f}' if signed else '{:.3f}'
    n = metric.get('n', 0)
    resamples = metric.get('resamples', 0)
    ci_low = metric.get('ci_low')
    ci_high = metric.get('ci_high')
    if (
        isinstance(n, int) and not isinstance(n, bool) and n >= 2
        and isinstance(resamples, int) and not isinstance(resamples, bool) and resamples > 0
        and isinstance(ci_low, (int, float)) and not isinstance(ci_low, bool)
        and isinstance(ci_high, (int, float)) and not isinstance(ci_high, bool)
    ):
        return f'{fmt.format(mean)} [{fmt.format(ci_low)}, {fmt.format(ci_high)}]'
    return fmt.format(mean)


def format_report_text(report: dict[str, Any]) -> str:
    """Plain-text summary of an evaluation report friendly to terminal reading and screen readers."""
    from .local_embeddings import format_bytes

    lines = [
        f'Evaluation report {report.get("report_id", "")}',
        f'Queries: {report.get("query_count", 0)} total ({report.get("answerable_query_count", 0)} answerable, {report.get("no_support_query_count", 0)} no_support)',
        f'Paid requests made: {report.get("paid_requests_made", 0)}',
    ]
    plan_cfg = report.get('plan_configurations')
    if isinstance(plan_cfg, dict) and plan_cfg.get('complete'):
        openai_only_cfg = plan_cfg.get('openai_only') if isinstance(plan_cfg.get('openai_only'), dict) else {}
        openai_hr_cfg = plan_cfg.get('openai_hybrid_rerank') if isinstance(plan_cfg.get('openai_hybrid_rerank'), dict) else {}
        local_cfg = plan_cfg.get('local_hybrid_rerank') if isinstance(plan_cfg.get('local_hybrid_rerank'), dict) else {}
        requested_local = list(local_cfg.get('engines') or []) if isinstance(local_cfg.get('engines'), list) else []
        succeeded_local = (
            list(local_cfg.get('succeeded_engines') or [])
            if isinstance(local_cfg.get('succeeded_engines'), list)
            else requested_local
        )
        failed_local = [e for e in requested_local if e not in succeeded_local]
        local_list = ', '.join(str(e) for e in succeeded_local)
        failed_note = f' (failed: {", ".join(str(e) for e in failed_local)})' if failed_local else ''
        lines.append(
            f'Plan configurations: OpenAI-only ({openai_only_cfg.get("engine")}), '
            f'OpenAI + fusion + rerank ({openai_hr_cfg.get("engine")}), '
            f'Local + fusion + rerank ({local_list}){failed_note}'
        )
    elif isinstance(plan_cfg, dict) and (plan_cfg.get('partial') or plan_cfg.get('status') == 'partial'):
        openai_only_cfg = plan_cfg.get('openai_only') if isinstance(plan_cfg.get('openai_only'), dict) else {}
        openai_hr_cfg = plan_cfg.get('openai_hybrid_rerank') if isinstance(plan_cfg.get('openai_hybrid_rerank'), dict) else {}
        local_cfg = plan_cfg.get('local_hybrid_rerank') if isinstance(plan_cfg.get('local_hybrid_rerank'), dict) else {}

        def _fmt_plan_entry(label: str, entry: dict[str, Any]) -> str:
            eng = entry.get('engine')
            st = str(entry.get('status') or ('complete' if entry.get('succeeded') else ('partial' if entry.get('partial') else 'failed')))
            ev_n = entry.get('evaluated_queries')
            tot_n = entry.get('total_queries')
            if type(ev_n) is int and type(tot_n) is int and tot_n > 0:
                return f'{label} ({eng}: {st} {ev_n}/{tot_n})'
            return f'{label} ({eng}: {st})'

        req_local = list(local_cfg.get('engines') or []) if isinstance(local_cfg.get('engines'), list) else []
        ok_local = list(local_cfg.get('succeeded_engines') or []) if isinstance(local_cfg.get('succeeded_engines'), list) else []
        part_local = list(local_cfg.get('partial_engines') or []) if isinstance(local_cfg.get('partial_engines'), list) else []
        fail_local = (
            list(local_cfg.get('failed_engines') or [])
            if isinstance(local_cfg.get('failed_engines'), list)
            else [e for e in req_local if e not in ok_local and e not in part_local]
        )
        local_bits: list[str] = []
        if ok_local:
            local_bits.append(', '.join(str(e) for e in ok_local))
        if part_local:
            local_bits.append(f'partial: {", ".join(str(e) for e in part_local)}')
        if fail_local:
            local_bits.append(f'failed: {", ".join(str(e) for e in fail_local)}')
        local_summary = '; '.join(local_bits) if local_bits else 'none'
        lines.append(
            'Plan configurations (partial — not all selected queries completed): '
            f'{_fmt_plan_entry("OpenAI-only", openai_only_cfg)}, '
            f'{_fmt_plan_entry("OpenAI + fusion + rerank", openai_hr_cfg)}, '
            f'Local + fusion + rerank ({local_summary})'
        )
    cfg = report.get('config') if isinstance(report.get('config'), dict) else {}
    raw_ks = cfg.get('ks')
    ks = [k for k in raw_ks if isinstance(k, int) and not isinstance(k, bool) and k > 0] if isinstance(raw_ks, list) else list(ev.DEFAULT_KS)
    if not ks:
        ks = list(ev.DEFAULT_KS)
    max_k_key = str(max(ks))
    engines = report.get('engines') if isinstance(report.get('engines'), dict) else {}
    memory_notes: list[str] = []
    for name, engine in engines.items():
        if not isinstance(engine, dict):
            continue
        overall = engine.get('overall') if isinstance(engine.get('overall'), dict) else {}
        mrr_obj = overall.get('mrr') if isinstance(overall.get('mrr'), dict) else {}
        mrr_str = _format_ci_metric(mrr_obj)
        hit_at = overall.get('hit_at') if isinstance(overall.get('hit_at'), dict) else {}
        hits = []
        for k in ks:
            h = hit_at.get(str(k))
            if isinstance(h, dict) and isinstance(h.get('mean'), (int, float)) and not isinstance(h.get('mean'), bool):
                hits.append(f'Hit@{k}={_format_ci_metric(h)}')
        ndcg_map = overall.get('ndcg_at') if isinstance(overall.get('ndcg_at'), dict) else {}
        recall_map = overall.get('recall_at') if isinstance(overall.get('recall_at'), dict) else {}
        ndcg_top = ndcg_map.get(max_k_key) if isinstance(ndcg_map.get(max_k_key), dict) else {}
        recall_top = recall_map.get(max_k_key) if isinstance(recall_map.get(max_k_key), dict) else {}
        extra_metrics = []
        if isinstance(recall_top.get('mean'), (int, float)) and not isinstance(recall_top.get('mean'), bool):
            extra_metrics.append(f"Recall@{max_k_key}={recall_top['mean']:.3f}")
        if isinstance(ndcg_top.get('mean'), (int, float)) and not isinstance(ndcg_top.get('mean'), bool):
            extra_metrics.append(f'nDCG@{max_k_key}={_format_ci_metric(ndcg_top)}')
        lat = overall.get('latency_ms') if isinstance(overall.get('latency_ms'), dict) else {}
        lat_med = lat.get('median')
        lat_p95 = lat.get('p95')
        if isinstance(lat_med, (int, float)) and not isinstance(lat_med, bool):
            lat_str = f'p50 {lat_med:.1f} ms'
            if isinstance(lat_p95, (int, float)) and not isinstance(lat_p95, bool):
                lat_str += f', p95 {lat_p95:.1f} ms'
        else:
            lat_str = 'n/a'
        rr_lat = overall.get('rerank_latency_ms') if isinstance(overall.get('rerank_latency_ms'), dict) else {}
        if not (isinstance(rr_lat.get('median'), (int, float)) and not isinstance(rr_lat.get('median'), bool)):
            rr_lat = engine.get('rerank_latency_ms') if isinstance(engine.get('rerank_latency_ms'), dict) else {}
        rr_med = rr_lat.get('median')
        rr_p95 = rr_lat.get('p95')
        if isinstance(rr_med, (int, float)) and not isinstance(rr_med, bool):
            rr_part = f'rerank p50 {rr_med:.2f} ms'
            if isinstance(rr_p95, (int, float)) and not isinstance(rr_p95, bool):
                rr_part += f', p95 {rr_p95:.2f} ms'
            lat_str += f' ({rr_part})'
        evaluated_q = overall.get('evaluated_queries', 0)
        answerable_q = overall.get('answerable_queries', 0)
        metrics_parts = [f'MRR={mrr_str}', *hits, *extra_metrics]
        lines.append(f'- Engine {name} (evaluated {evaluated_q}/{answerable_q}): ' + '; '.join(metrics_parts) + f'; latency {lat_str}')
        meta = engine.get('metadata') if isinstance(engine.get('metadata'), dict) else {}
        cov_books = meta.get('coverage_books')
        tot_books = meta.get('total_books')
        if (
            isinstance(cov_books, int) and not isinstance(cov_books, bool)
            and isinstance(tot_books, int) and not isinstance(tot_books, bool)
        ):
            cov_notes: list[str] = []
            unindexed = meta.get('eligible_unindexed_books')
            if isinstance(unindexed, int) and not isinstance(unindexed, bool) and unindexed > 0:
                cov_notes.append(f'{unindexed} pending')
            elif meta.get('pending'):
                cov_notes.append('pending update')
            skipped_local = meta.get('local_only_skipped_books')
            if isinstance(skipped_local, int) and not isinstance(skipped_local, bool) and skipped_local > 0:
                cov_notes.append(f'{skipped_local} local-only excluded')
            if meta.get('permission_store_unavailable'):
                cov_notes.append('permissions unavailable')
            cov_suffix = f' ({", ".join(cov_notes)})' if cov_notes else ''
            lines.append(f'    coverage: {cov_books}/{tot_books} books indexed{cov_suffix}')
        idx_m = engine.get('index_metrics')
        if isinstance(idx_m, dict):
            idx_bits: list[str] = []
            if idx_m.get('model_id'):
                rev = str(idx_m.get('revision') or '')
                rev_tag = f'@{rev[:12]}' if len(rev) >= 40 else ''
                dim_tag = f', {idx_m["dimensions"]}d' if idx_m.get('dimensions') else ''
                idx_bits.append(f'model {idx_m["model_id"]}{rev_tag}{dim_tag}')
            idx_sec = idx_m.get('indexing_seconds')
            if isinstance(idx_sec, (int, float)) and not isinstance(idx_sec, bool) and math.isfinite(float(idx_sec)):
                idx_bits.append(f'index time {float(idx_sec):.2f} s')
            idx_size = idx_m.get('index_size_bytes')
            if type(idx_size) is int:
                idx_bits.append(f'index size {format_bytes(idx_size)}')
            peak_rss = idx_m.get('peak_rss_bytes')
            if type(peak_rss) is int:
                idx_bits.append(f'build peak RSS {format_bytes(peak_rss)}')
            if idx_bits:
                lines.append('    index: ' + '; '.join(idx_bits))
        q_mem = engine.get('query_memory')
        if isinstance(q_mem, dict):
            q_bits: list[str] = []
            q_rss = q_mem.get('peak_rss_bytes')
            if type(q_rss) is int and q_rss >= 0:
                q_bits.append(f'cumulative process peak RSS {format_bytes(q_rss)}')
            q_delta = q_mem.get('peak_rss_delta_bytes')
            if type(q_delta) is int and q_delta >= 0:
                q_bits.append(f'delta +{format_bytes(q_delta)}')
            q_tm = q_mem.get('tracemalloc_peak_bytes')
            if type(q_tm) is int and q_tm >= 0:
                q_bits.append(f'Python heap peak {format_bytes(q_tm)}')
            q_mps = q_mem.get('mps_driver_allocated_bytes')
            if type(q_mps) is int and q_mps >= 0:
                q_bits.append(f'MPS allocated {format_bytes(q_mps)}')
            if q_bits:
                lines.append('    query memory (cumulative process RSS, not isolated per engine): ' + '; '.join(q_bits))
            q_note = q_mem.get('note')
            if isinstance(q_note, str) and q_note.strip() and q_note.strip() not in memory_notes:
                memory_notes.append(q_note.strip())
        by_type = engine.get('by_query_type') if isinstance(engine.get('by_query_type'), dict) else {}
        for qtype, qmetrics in by_type.items():
            if not isinstance(qmetrics, dict):
                continue
            qmrr = qmetrics.get('mrr') if isinstance(qmetrics.get('mrr'), dict) else {}
            qmrr_str = _format_ci_metric(qmrr)
            qndcg_map = qmetrics.get('ndcg_at') if isinstance(qmetrics.get('ndcg_at'), dict) else {}
            qndcg = qndcg_map.get(max_k_key) if isinstance(qndcg_map.get(max_k_key), dict) else {}
            qndcg_str = (
                f", nDCG@{max_k_key}={qndcg['mean']:.3f}"
                if isinstance(qndcg.get('mean'), (int, float)) and not isinstance(qndcg.get('mean'), bool)
                else ''
            )
            lines.append(f'    {qtype} (n={qmetrics.get("evaluated_queries", 0)}): MRR={qmrr_str}{qndcg_str}')
        ns = engine.get('no_support') if isinstance(engine.get('no_support'), dict) else {}
        ns_total = ns.get('total_queries', 0)
        if isinstance(ns_total, int) and not isinstance(ns_total, bool) and ns_total > 0:
            ns_eval = ns.get('evaluated_queries', 0)
            ns_uncached = ns.get('uncached_queries', 0)
            ns_errored = ns.get('errored_queries', 0)
            ns_abstain = _format_ci_metric(ns.get('abstain_rate') if isinstance(ns.get('abstain_rate'), dict) else {})
            extra_parts: list[str] = []
            if isinstance(ns_uncached, int) and not isinstance(ns_uncached, bool) and ns_uncached > 0:
                extra_parts.append(f'uncached {ns_uncached}')
            if isinstance(ns_errored, int) and not isinstance(ns_errored, bool) and ns_errored > 0:
                extra_parts.append(f'errored {ns_errored}')
            extra_str = (', ' + ', '.join(extra_parts)) if extra_parts else ''
            mean_direct = ns.get('mean_direct_hits')
            direct_str = (
                f'; mean_direct_hits={mean_direct:.2f}'
                if isinstance(mean_direct, (int, float)) and not isinstance(mean_direct, bool)
                else ''
            )
            lines.append(f'    no_support (evaluated {ns_eval}/{ns_total}{extra_str}): abstain_rate={ns_abstain}{direct_str}')
    comparisons = report.get('comparisons') if isinstance(report.get('comparisons'), list) else []
    if comparisons:
        lines.append('Paired comparisons:')
        for comp in comparisons:
            if not isinstance(comp, dict):
                continue
            delta_obj = comp.get('mrr_delta') if isinstance(comp.get('mrr_delta'), dict) else {}
            delta_str = _format_ci_metric(delta_obj, signed=True)
            ndcg_delta_map = comp.get('ndcg_at_delta') if isinstance(comp.get('ndcg_at_delta'), dict) else {}
            ndcg_delta = ndcg_delta_map.get(max_k_key) if isinstance(ndcg_delta_map.get(max_k_key), dict) else {}
            ndcg_str = (
                f"; nDCG@{max_k_key} delta={ndcg_delta['mean']:+.3f}"
                if isinstance(ndcg_delta.get('mean'), (int, float)) and not isinstance(ndcg_delta.get('mean'), bool)
                else ''
            )
            rd = comp.get('rank_deltas') if isinstance(comp.get('rank_deltas'), dict) else {}
            rd_str = ''
            if rd:
                rd_str = f"; ranks improved={rd.get('improved', 0)}, worsened={rd.get('worsened', 0)}, unchanged={rd.get('unchanged', 0)}"
            lines.append(
                f'- {comp.get("candidate_engine", "")} vs {comp.get("reference_engine", "")} '
                f'(n={comp.get("shared_queries", 0)}): MRR delta={delta_str} '
                f'(wins={comp.get("mrr_wins", 0)}, losses={comp.get("mrr_losses", 0)}, ties={comp.get("mrr_ties", 0)}){ndcg_str}{rd_str}'
            )
    baseline = report.get('baseline_reference')
    baseline_engines = baseline.get('engines') if isinstance(baseline, dict) and isinstance(baseline.get('engines'), dict) else {}
    if baseline_engines:
        cov = baseline.get('coverage_books') if isinstance(baseline, dict) else None
        cov_label = (
            f'{cov} books, historical reference only'
            if isinstance(cov, int) and not isinstance(cov, bool) and cov > 0
            else 'corpus book count unverified, historical reference only'
        )
        lines.append(f'Frozen pilot baseline reference ({cov_label}):')
        for name, item in baseline_engines.items():
            if not isinstance(item, dict):
                continue
            rep = item.get('reported_metrics') if isinstance(item.get('reported_metrics'), dict) else {}
            mrr_val = rep.get('mrr_at_10')
            hit5_val = rep.get('known_anchor_hit_at_5')
            lines.append(
                f'- pilot {name}: MRR@10={mrr_val:.3f}'
                if isinstance(mrr_val, (int, float)) and not isinstance(mrr_val, bool)
                else f'- pilot {name}: MRR@10=n/a'
            )
            if isinstance(hit5_val, (int, float)) and not isinstance(hit5_val, bool):
                lines[-1] += f', Hit@5={hit5_val:.3f}'
    for mem_note in memory_notes:
        lines.append(f'Memory note: {mem_note}')
    warnings = report.get('warnings') if isinstance(report.get('warnings'), list) else []
    for warning in warnings:
        lines.append(f'Warning: {warning}')
    return '\n'.join(lines)


def run(lib, args) -> Any:
    from .agent_checkpoint import assert_author_only_cli, resolve_agent_cli_checkpoint

    action = args.action
    if action == 'status':
        checkpoint = resolve_agent_cli_checkpoint(lib, command_name='eval status')
        if checkpoint is not None:
            checkpoint.enforce_project_policy('eval status')
        _forbid_unsupported(args, set())
        return ev.evaluation_status(lib)
    if action == 'extract':
        assert_author_only_cli(
            'eval extract',
            action_label='extracting private evaluation queries and candidate excerpts',
        )
        allowed = {'source', 'include_pilot', 'cached_only_candidates', 'limit', 'no_populate', 'seed'}
        if not args.no_populate:
            allowed.add('candidates')
        _forbid_unsupported(args, allowed)
        return ev.extract_candidates(
            lib,
            sources=args.source or None,
            include_pilot=args.include_pilot,
            limit=100 if args.limit is None else args.limit,
            seed=ev.DEFAULT_SEED if args.seed is None else args.seed,
            populate_candidates=not args.no_populate,
            candidates_per_query=5 if args.candidates is None else args.candidates,
            cached_only_candidates=args.cached_only_candidates,
        )
    if action == 'list':
        assert_author_only_cli(
            'eval list',
            action_label='reading private evaluation questions and candidate excerpts',
        )
        _forbid_unsupported(args, {'status', 'query_type', 'limit', 'offset'})
        qtype = args.query_type[0] if args.query_type else ''
        if len(args.query_type) > 1:
            raise ValueError('Pass at most one --query-type when listing queries.')
        return ev.list_queries(
            lib,
            status=args.status or 'all',
            query_type=qtype,
            limit=100 if args.limit is None else args.limit,
            offset=0 if args.offset is None else args.offset,
        )
    if action == 'show':
        assert_author_only_cli(
            'eval show',
            action_label='reading or refreshing private evaluation questions and candidate excerpts',
        )
        allowed = {'refresh_candidates', 'candidates'} if args.refresh_candidates else {'refresh_candidates'}
        _forbid_unsupported(args, allowed, allow_target=True)
        if not args.target:
            raise ValueError('Provide a query ID from `library eval list`.')
        if args.refresh_candidates:
            return ev.refresh_query_candidates(
                lib,
                args.target,
                limit=5 if args.candidates is None else args.candidates,
            )
        return ev.get_query(lib, args.target)
    if action == 'add':
        assert_author_only_cli(
            'eval add',
            action_label='modifying the private golden evaluation set',
        )
        allowed = {'query_type', 'relevant', 'relevant_section', 'notes', 'status', 'no_populate', 'version'}
        if not args.no_populate:
            allowed.add('candidates')
        _forbid_unsupported(args, allowed, allow_target=True)
        if not args.target:
            raise ValueError('Provide the question text to add to the golden set.')
        if len(args.query_type) > 1:
            raise ValueError('Pass at most one --query-type when adding a question.')
        if args.status == 'all':
            raise ValueError('Choose pending, approved, or skipped for --status.')
        return ev.add_query(
            lib,
            args.target,
            query_type=args.query_type[0] if args.query_type else None,
            relevant_passage_ids=args.relevant or None,
            relevant_section_ids=args.relevant_section or None,
            notes=args.notes or '',
            status=args.status or 'pending',
            populate_candidates=not args.no_populate,
            candidates_per_query=5 if args.candidates is None else args.candidates,
            expected_version=args.version,
        )
    if action == 'judge':
        assert_author_only_cli(
            'eval judge',
            action_label='recording author relevance judgments in the private golden set',
        )
        _forbid_unsupported(
            args,
            {
                'query_type',
                'status',
                'relevant',
                'clear_relevant',
                'not_relevant',
                'clear_not_relevant',
                'relevant_section',
                'clear_relevant_section',
                'notes',
                'version',
            },
            allow_target=True,
        )
        if not args.target:
            raise ValueError('Provide a query ID to judge.')
        if len(args.query_type) > 1:
            raise ValueError('Pass at most one --query-type when judging a question.')
        if args.status == 'all':
            raise ValueError('Choose pending, approved, or skipped for --status.')
        return ev.update_judgment(
            lib,
            args.target,
            query_type=args.query_type[0] if args.query_type else None,
            status=args.status,
            add_relevant=args.relevant or None,
            remove_relevant=args.clear_relevant or None,
            add_not_relevant=args.not_relevant or None,
            remove_not_relevant=args.clear_not_relevant or None,
            add_relevant_sections=args.relevant_section or None,
            remove_relevant_sections=args.clear_relevant_section or None,
            notes=args.notes,
            expected_version=args.version,
        )
    if action == 'review':
        assert_author_only_cli(
            'eval review',
            action_label='reviewing and approving author relevance judgments',
        )
        _forbid_unsupported(args, {'status', 'query_type'})
        if len(args.query_type) > 1:
            raise ValueError('Pass at most one --query-type when reviewing.')
        if args.json:
            raise ValueError('Interactive review does not support --json; use `eval show` and `eval judge --json` for scripted review.')
        return interactive_review(
            lib,
            status=args.status or 'pending',
            query_type=args.query_type[0] if args.query_type else '',
        )
    if action == 'baseline':
        if args.import_baseline or args.from_file is not None:
            assert_author_only_cli(
                'eval baseline --import',
                action_label='importing the frozen pilot baseline reference',
            )
            _forbid_unsupported(
                args,
                {'import_baseline', 'from_file', 'k', 'resamples', 'confidence', 'seed', 'no_save'},
                action_label='eval baseline --import',
            )
            return ev.import_pilot_baseline(
                lib,
                source_path=args.from_file,
                save=not args.no_save,
                ks=_parse_ks('1,3,5,10' if args.k is None else args.k),
                resamples=ev.DEFAULT_BOOTSTRAP_RESAMPLES if args.resamples is None else args.resamples,
                confidence_level=ev.DEFAULT_CONFIDENCE_LEVEL if args.confidence is None else args.confidence,
                seed=ev.DEFAULT_SEED if args.seed is None else args.seed,
            )
        checkpoint = resolve_agent_cli_checkpoint(lib, command_name='eval baseline')
        if checkpoint is not None:
            checkpoint.enforce_project_policy('eval baseline')
        _forbid_unsupported(args, set())
        baseline = ev.load_pilot_baseline(lib)
        cache = ev.inspect_query_cache(lib)
        return {
            'imported': baseline is not None,
            'pilot_baseline_available': cache['pilot_baseline_available'],
            'baseline': baseline,
        }
    if action == 'run':
        assert_author_only_cli(
            'eval run',
            action_label='running private retrieval evaluation benchmarks',
        )
        _forbid_unsupported(
            args,
            {
                'engine',
                'plan_comparison',
                'local_candidate',
                'cache_dir',
                'status',
                'query_type',
                'k',
                'reranker',
                'reranker_model',
                'rrf_k',
                'rerank_top_n',
                'resamples',
                'confidence',
                'seed',
                'allow_paid',
                'strict',
                'no_save',
            },
        )
        if args.status == 'all':
            statuses = ev.QUERY_STATUSES
        elif args.status is not None:
            statuses = (args.status,)
        else:
            statuses = ('approved',)
        ks_val = _parse_ks('1,3,5,10' if args.k is None else args.k)
        resamples_val = ev.DEFAULT_BOOTSTRAP_RESAMPLES if args.resamples is None else args.resamples
        confidence_val = ev.DEFAULT_CONFIDENCE_LEVEL if args.confidence is None else args.confidence
        seed_val = ev.DEFAULT_SEED if args.seed is None else args.seed
        if args.plan_comparison:
            if args.engine:
                raise ValueError('Do not combine `--plan-comparison` with explicit `--engine` flags.')
            report = ev.compare_plan_configurations(
                lib,
                local_candidates=args.local_candidate or None,
                statuses=statuses,
                query_types=tuple(args.query_type) if args.query_type else None,
                ks=ks_val,
                resamples=resamples_val,
                confidence_level=confidence_val,
                seed=seed_val,
                allow_paid=args.allow_paid,
                strict=args.strict,
                save=not args.no_save,
                reranker=args.reranker,
                reranker_model=args.reranker_model,
                rrf_k=args.rrf_k,
                rerank_top_n=args.rerank_top_n,
                cache_dir=args.cache_dir,
            )
        else:
            if args.local_candidate:
                raise ValueError('Use `--local-candidate` together with `--plan-comparison`, or pass `--engine local_hybrid_rerank:<candidate_id>`.')
            report = ev.evaluate_golden_set(
                lib,
                engines=args.engine or None,
                statuses=statuses,
                query_types=tuple(args.query_type) if args.query_type else None,
                ks=ks_val,
                resamples=resamples_val,
                confidence_level=confidence_val,
                seed=seed_val,
                allow_paid=args.allow_paid,
                strict=args.strict,
                save=not args.no_save,
                reranker=args.reranker,
                reranker_model=args.reranker_model,
                rrf_k=args.rrf_k,
                rerank_top_n=args.rerank_top_n,
                cache_dir=args.cache_dir,
            )
        if not args.json:
            print(format_report_text(report), file=sys.stdout)
            return None
        return report
    if action == 'report':
        cmd_label = 'eval report --list' if args.list_reports else 'eval report'
        checkpoint = resolve_agent_cli_checkpoint(lib, command_name=cmd_label)
        if checkpoint is not None:
            checkpoint.enforce_project_policy(cmd_label)
        if args.list_reports:
            _forbid_unsupported(args, {'list_reports', 'limit'}, allow_target=False, action_label='eval report --list')
            return {'reports': ev.list_reports(lib, limit=25 if args.limit is None else args.limit)}
        _forbid_unsupported(args, set(), allow_target=True)
        report = ev.load_report(lib, args.target)
        if report is None:
            return {'report': None, 'message': 'No private evaluation report has been saved yet.'}
        if not args.json:
            print(format_report_text(report), file=sys.stdout)
            return None
        return report
    raise ValueError(f'Unknown eval action: {action}')
