"""CLI commands for explicit Scripture reference lookup (`library scripture passage`)."""
from __future__ import annotations

import argparse
from typing import Any


def add_parsers(subparsers: Any) -> None:
    """Register the ``scripture`` subcommand group on the root CLI parser."""
    sc = subparsers.add_parser(
        'scripture',
        help='Query indexed explicit Scripture references using English versification',
    )
    sc_sub = sc.add_subparsers(dest='scripture_action', required=True)

    passage = sc_sub.add_parser(
        'passage',
        help='Find indexed books and passages covering an explicit Scripture reference',
    )
    passage.add_argument(
        'reference',
        help='Scripture reference (e.g. "John 3:16", "Rom 8:28-30", "Isa 40", "Jude 24")',
    )
    passage.add_argument(
        '--book',
        default=None,
        help='Filter results by work ID or title substring',
    )
    passage.add_argument(
        '--limit',
        type=int,
        default=100,
        help='Maximum number of matching references to return (1-500, default 100)',
    )
    passage.add_argument(
        '--source-kind',
        choices=['heading', 'paragraph'],
        default=None,
        help='Restrict matches to headings or paragraphs',
    )
    passage.add_argument('--json', action='store_true', default=argparse.SUPPRESS)


def format_passage_text(result: dict[str, Any]) -> str:
    """Format a ``scripture passage`` query result into accessible plain text."""
    query = result.get('query') or {}
    lines: list[str] = [
        f"Scripture reading: {query.get('normalized_ref') or query.get('raw_text') or ''}",
        f"Versification: {result.get('versification', 'english')} ({result.get('versification_note', '')})",
        f"Matches: {result.get('total_matches', 0)} across {result.get('total_books', 0)} book(s)",
    ]
    books = result.get('books') or []
    if not books:
        lines.append('No indexed explicit Scripture references matched this passage.')
    for book_idx, book in enumerate(books, 1):
        author = f" — {book['author']}" if book.get('author') else ''
        edition = f" ({book['edition']})" if book.get('edition') else ''
        lines.append(
            f"\n{book_idx}. {book.get('title', '')}{author}{edition} [{book.get('work_id', '')}]"
            f" ({book.get('match_count', 0)} match(es))"
        )
        for match in book.get('matches') or []:
            loc = match.get('locator') or {}
            loc_display = loc.get('display') or loc.get('value') or 'Locator unavailable'
            loc_rung = loc.get('rung') or 'unavailable'
            loc_status = str(loc.get('status') or '')
            if loc_rung == 'unavailable':
                loc_tag = loc_rung
            else:
                if loc.get('verified') is True or loc_status == 'verified':
                    verify_label = 'verified'
                elif loc_status == 'pending_verification':
                    verify_label = 'pending verification'
                else:
                    verify_label = 'unverified'
                origin_label = str(loc.get('origin_label') or '').strip()
                origin_part = f'; {origin_label}' if origin_label else ''
                loc_tag = f'{loc_rung}, {verify_label}{origin_part}'
            section_title = match.get('section_title') or ''
            sec_part = f" · section: {section_title}" if section_title else ''
            passage_part = f" · passage: {match['passage_id']}" if match.get('passage_id') else ''
            open_note = ' (open-ended)' if match.get('open_ended') else ''
            lines.append(
                f"   - {match.get('normalized_ref', '')}{open_note} "
                f"[{match.get('source_kind', '')}, {match.get('resolution_kind', 'explicit')}] "
                f"from \"{match.get('raw_text', '')}\"{sec_part} "
                f"· locator ({loc_tag}): {loc_display}{passage_part}"
            )
    if result.get('bounded') and result.get('bound_reason'):
        lines.append(f"Note (bounded excerpts): {result['bound_reason']}")
    for warning in result.get('warnings') or []:
        lines.append(f'Note: {warning}')
    return '\n'.join(lines)


def run(lib: Any, args: argparse.Namespace) -> dict[str, Any]:
    """Execute ``library scripture`` commands."""
    from .agent_checkpoint import resolve_agent_cli_checkpoint

    if args.scripture_action == 'passage':
        checkpoint = resolve_agent_cli_checkpoint(
            lib,
            command_name='scripture passage',
            readonly=True,
        )
        if checkpoint is not None:
            checkpoint.enforce_project_policy('scripture passage')
        raw = lib.scripture_passage(
            args.reference,
            book=args.book,
            limit=args.limit,
            source_kind=args.source_kind,
        )
        if checkpoint is not None:
            return checkpoint.apply_scripture_passage_bounds(raw)
        return raw
    raise ValueError(f'Unknown scripture action: {args.scripture_action}')
