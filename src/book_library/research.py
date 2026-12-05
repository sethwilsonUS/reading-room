"""One-call research results for agents: search hits with source context and citations.

`search_with_context` runs the ordinary `Library.search` (the same operation
the interface calls, with the same engine defaults, ranking, filters, and
warnings), then attaches to each hit the surrounding source text from
`Library.read` and the citation draft from `Library.cite`. Hit identity and
order are therefore exactly the interface's; only the attachments are new.

Output is bounded per hit and in total so an agent's context window is not
flooded. Every hit keeps its passage ID, so an agent can continue with
`library read` or `library read-unit` for more text.
"""
from __future__ import annotations

from typing import Any

DEFAULT_CONTEXT_PASSAGES = 2
DEFAULT_HIT_CHARS = 6000
DEFAULT_TOTAL_CHARS = 60000
MIN_HIT_CHARS = 500  # Library.read's own minimum
MAX_TOTAL_CHARS = 400000
# Citation fields an agent needs to cite honestly: the drafts, what is verified
# or missing, and the warnings. Rendering-only and provenance internals stay
# available through `library cite`.
CITATION_FIELDS = ('full_note', 'short_note', 'bibliography', 'markdown', 'ready', 'needs_review',
                   'missing_fields', 'review_fields', 'warnings', 'locator', 'links', 'component_citations')


def _join(blocks: list[dict[str, Any]]) -> str:
    return '\n\n'.join(block['text'] for block in blocks if block.get('text', '').strip())


def source_context(lib, passage_id: str, *, context: int, max_chars: int, offset: int = 0) -> dict[str, Any]:
    """Matched passage plus surrounding text, split so the match stays identifiable."""
    reading = lib.read(passage_id, context=context, offset=offset, max_chars=max_chars)
    before, match, after = [], [], []
    for block in reading['blocks']:
        if block.get('selected'):
            match.append(block)
        else:
            (after if match else before).append(block)
    text = {'before': _join(before), 'passage': _join(match), 'after': _join(after)}
    return {**text, 'chars': sum(map(len, text.values())), 'section': reading['section'].get('title', ''),
            'location': reading['passage'].get('location', ''), 'truncated': reading['truncated'],
            'offset': reading['offset'], 'previous_offset': reading.get('previous_offset'),
            'next_offset': reading.get('next_offset'), 'previous_passage': reading.get('previous'),
            'next_passage': reading.get('next'), 'warnings': reading.get('warnings', [])}


def citation_summary(lib, passage_id: str, *, _include_warning_provenance: bool = False) -> dict[str, Any]:
    if _include_warning_provenance:
        try:
            citation = lib.cite(passage_id, _include_warning_provenance=True)
        except TypeError as exc:
            if '_include_warning_provenance' not in str(exc):
                raise
            citation = lib.cite(passage_id)
        summary = {key: citation[key] for key in CITATION_FIELDS if key in citation}
        if '_segment_warning_notes' in citation:
            summary['_segment_warning_notes'] = citation['_segment_warning_notes']
        return summary
    citation = lib.cite(passage_id)
    return {key: citation[key] for key in CITATION_FIELDS if key in citation}


def _source_excerpt(hit: dict[str, Any]) -> tuple[int, str]:
    start = max(0, int(hit.get('excerpt_start', hit.get('read_offset', 0))))
    snippet = hit['text']
    if start and snippet.startswith('…'):
        snippet = snippet[1:]  # The search display ellipsis has no source offset.
    return start, snippet


def _context_offset(hit: dict[str, Any], query: str, max_chars: int) -> int:
    from .service import excerpt_range

    # Try the opening slice when characters fit; verify actual block coverage below.
    allowance = max(MIN_HIT_CHARS, min(max_chars, 45000))
    start, snippet = _source_excerpt(hit)
    if int(hit.get('excerpt_end', start + len(snippet))) <= allowance:
        return 0
    # A search excerpt can itself exceed a small context budget (700 vs. 500
    # characters). Reuse search's selection so a match near its end still fits.
    bounded = excerpt_range(snippet, [query.strip('"'), *hit.get('matched_terms', [])], limit=allowance)
    return start + bounded['excerpt_start']


def _context_anchor(hit: dict[str, Any], query: str) -> int:
    from .service import match_offset

    start, snippet = _source_excerpt(hit)
    match = match_offset(snippet, [query.strip('"'), *hit.get('matched_terms', [])])
    if match is not None:
        return start + match
    return int(hit.get('semantic_window', {}).get('char_start', start))


def search_with_context(lib, query: str, *, context: int = DEFAULT_CONTEXT_PASSAGES,
                        max_chars: int = DEFAULT_HIT_CHARS, total_chars: int = DEFAULT_TOTAL_CHARS,
                        **search_options: Any) -> dict[str, Any]:
    """Search, then attach `context` and `citation` to every hit within the budgets.

    Direct hits are expanded before possible connections, so they get the
    budget first. A hit whose source cannot be read (for example a file that
    changed since the last sync) keeps its search fields and gets an `error`
    explaining why instead of failing the whole search.
    """
    total_chars = max(MIN_HIT_CHARS, min(int(total_chars), MAX_TOTAL_CHARS))
    max_chars = int(max_chars)
    result = lib.search(query, **search_options)
    remaining = total_chars
    for key in ('direct', 'connections'):
        for hit in result[key]:
            if remaining < MIN_HIT_CHARS:
                hit['context'] = None
                hit['context_omitted'] = 'The total context budget was used by earlier results. Use `library read PASSAGE_ID --json`.'
            else:
                try:
                    allowance = min(max_chars, remaining)
                    offset = _context_offset(hit, query, allowance)
                    hit['context'] = source_context(lib, hit['id'], context=context, max_chars=allowance, offset=offset)
                    end = hit['context']['next_offset']
                    if end is not None:
                        anchor = _context_anchor(hit, query)
                        if end <= anchor:
                            # The reader also caps output at 80 blocks. A prefix
                            # of 180 characters fits at most 60 one-character
                            # blocks plus separators, leaving room for the match.
                            hit['context'] = source_context(lib, hit['id'], context=context, max_chars=allowance,
                                                            offset=max(offset, anchor - 180))
                except ValueError as exc:
                    hit['context'] = None
                    hit['context_error'] = str(exc)
                else:
                    remaining = max(0, remaining - hit['context']['chars'])
            try:
                hit['citation'] = citation_summary(lib, hit['id'])
            except ValueError as exc:
                hit['citation'] = None
                hit['citation_error'] = str(exc)
    result['context_budget'] = {'total_chars': total_chars, 'used_chars': total_chars - remaining,
                                'per_hit_chars': max_chars, 'context_passages': context}
    return result
