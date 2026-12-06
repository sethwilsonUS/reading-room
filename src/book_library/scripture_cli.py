"""CLI commands for explicit and contextual Scripture reference lookup (`library scripture passage`)."""
from __future__ import annotations

import argparse
import os
from typing import Any

from .passage_segments import TEXT_TYPES


def add_parsers(subparsers: Any) -> None:
    """Register the ``scripture`` subcommand group on the root CLI parser."""
    sc = subparsers.add_parser(
        'scripture',
        help='Query indexed explicit and contextual Scripture references using English versification',
    )
    sc_sub = sc.add_subparsers(dest='scripture_action', required=True)

    passage = sc_sub.add_parser(
        'passage',
        help='Find indexed books and passages covering a Scripture reference',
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
        '--text-type',
        choices=list(TEXT_TYPES),
        default=None,
        help='Restrict matches to one source/text type (e.g. scripture, commentary, quotation)',
    )
    passage.add_argument(
        '--resolution-kind',
        choices=['all', 'explicit', 'inferred'],
        default='all',
        help='Filter by reference resolution kind (all, explicit, or inferred)',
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
    passage.add_argument(
        '--project',
        dest='project_id',
        default=None,
        help='Active Project ID for Project work-record logging and Project AI policy (overrides LIBRARY_PROJECT)',
    )
    passage.add_argument(
        '--agent-name',
        default=None,
        help='Agent identity name enabling Agent CLI safeguards and attribution (overrides LIBRARY_AGENT_NAME)',
    )
    passage.add_argument('--json', action='store_true', default=argparse.SUPPRESS)


def _format_locator_tag(loc: dict[str, Any]) -> tuple[str, str]:
    loc_display = loc.get('display') or loc.get('value') or 'Locator unavailable'
    loc_rung = loc.get('rung') or 'unavailable'
    loc_status = str(loc.get('status') or '')
    if loc_rung == 'unavailable':
        return loc_rung, loc_display
    if loc.get('verified') is True or loc_status == 'verified':
        verify_label = 'verified'
    elif loc_status == 'pending_verification':
        verify_label = 'pending verification'
    else:
        verify_label = 'unverified'
    origin_label = str(loc.get('origin_label') or '').strip()
    origin_part = f'; {origin_label}' if origin_label else ''
    return f'{loc_rung}, {verify_label}{origin_part}', loc_display


def _format_match_line(match: dict[str, Any]) -> list[str]:
    loc = match.get('locator') or {}
    loc_tag, loc_display = _format_locator_tag(loc)
    section_title = match.get('section_title') or ''
    sec_part = f' · section: {section_title}' if section_title else ''
    passage_part = f" · passage: {match['passage_id']}" if match.get('passage_id') else ''
    open_note = ' (open-ended)' if match.get('open_ended') else ''
    res_kind = match.get('resolution_kind', 'explicit')
    inferred_part = ''
    if res_kind == 'inferred':
        inf_ref = match.get('inferred_from_ref') or ''
        inf_heading = match.get('inferred_from_heading') or ''
        if inf_ref and inf_heading:
            inferred_part = f' (inferred from {inf_ref} under "{inf_heading}")'
        elif inf_ref:
            inferred_part = f' (inferred from {inf_ref})'
        elif inf_heading:
            inferred_part = f' (inferred under "{inf_heading}")'
    out = [
        f"   - {match.get('normalized_ref', '')}{open_note} "
        f"[{match.get('source_kind', '')}, {res_kind}] "
        f"from \"{match.get('raw_text', '')}\"{inferred_part}{sec_part} "
        f"· locator ({loc_tag}): {loc_display}{passage_part}"
    ]
    if match.get('bookshare_reader_url'):
        out.append(f"     Bookshare Reader: {match['bookshare_reader_url']}")
    return out


def format_passage_text(result: dict[str, Any]) -> str:
    """Format a ``scripture passage`` query result into accessible plain text."""
    query = result.get('query') or {}
    explicit_count = result.get('explicit_matches')
    inferred_count = result.get('inferred_matches')
    counts_note = (
        f' ({explicit_count} explicit, {inferred_count} inferred)'
        if explicit_count is not None and inferred_count is not None
        else ''
    )
    lines: list[str] = [
        f"Scripture reading: {query.get('normalized_ref') or query.get('raw_text') or ''}",
        f"Versification: {result.get('versification', 'english')} ({result.get('versification_note', '')})",
        f"Matches: {result.get('total_matches', 0)} across {result.get('total_books', 0)} book(s){counts_note}",
    ]
    books = result.get('books') or []
    if not books:
        lines.append('No indexed Scripture references matched this passage.')
    for book_idx, book in enumerate(books, 1):
        author = f" — {book['author']}" if book.get('author') else ''
        edition = f" ({book['edition']})" if book.get('edition') else ''
        lines.append(
            f"\n{book_idx}. {book.get('title', '')}{author}{edition} [{book.get('work_id', '')}]"
            f" ({book.get('match_count', 0)} match(es))"
        )
        groups = book.get('text_type_groups')
        if isinstance(groups, list) and groups:
            for grp in groups:
                tt_label = grp.get('text_type_label') or grp.get('text_type') or 'Unknown'
                lines.append(f"  [{tt_label}] ({grp.get('match_count', 0)} match(es))")
                for match in grp.get('matches') or []:
                    lines.extend(_format_match_line(match))
        else:
            for match in book.get('matches') or []:
                lines.extend(_format_match_line(match))
    if result.get('bounded') and result.get('bound_reason'):
        lines.append(f"Note (bounded excerpts): {result['bound_reason']}")
    for warning in result.get('warnings') or []:
        lines.append(f'Note: {warning}')
    return '\n'.join(lines)


def _resolve_optional_project_id(project_arg: str | None) -> str | None:
    if project_arg is not None:
        if not isinstance(project_arg, str) or not project_arg.strip():
            raise ValueError('Provide a valid project ID for --project.')
        return project_arg
    env_project = os.environ.get('LIBRARY_PROJECT')
    if env_project is not None and env_project != '':
        if not env_project.strip():
            raise ValueError('LIBRARY_PROJECT must be a valid project ID.')
        return env_project
    return None


def run(lib: Any, args: argparse.Namespace) -> dict[str, Any]:
    """Execute ``library scripture`` commands."""
    from .agent_checkpoint import resolve_agent_cli_checkpoint
    from .work_record import Actor
    from .work_records import CLI_PRODUCER, preflight_project_activity, record_cli_project_activity

    if args.scripture_action == 'passage':
        project_arg = getattr(args, 'project_id', None)
        agent_arg = getattr(args, 'agent_name', None)
        resolved_project_id = _resolve_optional_project_id(project_arg)
        checkpoint = resolve_agent_cli_checkpoint(
            lib,
            project_id=project_arg,
            agent_name=agent_arg,
            command_name='scripture passage',
            readonly=False,
        )
        if checkpoint is not None:
            checkpoint.enforce_project_policy('scripture passage')
        elif resolved_project_id is not None:
            preflight_project_activity(
                lib,
                resolved_project_id,
                actor=Actor.user(),
                producer=CLI_PRODUCER,
                require_enabled=False,
                return_disabled=True,
            )

        text_type = getattr(args, 'text_type', None)
        resolution_kind = getattr(args, 'resolution_kind', 'all')
        raw = lib.scripture_passage(
            args.reference,
            book=args.book,
            limit=args.limit,
            source_kind=args.source_kind,
            text_type=text_type,
            resolution_kind=resolution_kind,
        )
        if checkpoint is not None:
            result = checkpoint.apply_scripture_passage_bounds(raw)
            if checkpoint.project is not None:
                record_cli_project_activity(
                    lib,
                    checkpoint.project['id'],
                    action='scripture passage',
                    result=result,
                    actor=checkpoint.actor,
                    context={
                        'reference': args.reference,
                        'book': args.book,
                        'text_type': text_type,
                        'resolution_kind': resolution_kind,
                        'source_kind': args.source_kind,
                    },
                    producer=CLI_PRODUCER,
                )
            return result
        if resolved_project_id is not None:
            record_cli_project_activity(
                lib,
                resolved_project_id,
                action='scripture passage',
                result=raw,
                actor=Actor.user(),
                context={
                    'reference': args.reference,
                    'book': args.book,
                    'text_type': text_type,
                    'resolution_kind': resolution_kind,
                    'source_kind': args.source_kind,
                },
                producer=CLI_PRODUCER,
            )
        return raw
    raise ValueError(f'Unknown scripture action: {args.scripture_action}')
