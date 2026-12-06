"""CLI commands for same-edition page witnesses (`library page-witness`)."""
from __future__ import annotations

import argparse
from typing import Any

from .agent_checkpoint import assert_author_only_cli, resolve_agent_cli_checkpoint
from .page_witness import WITNESS_KINDS


def add_parsers(subparsers: Any) -> None:
    pw = subparsers.add_parser(
        'page-witness',
        help='Record, list, or revoke durable same-edition page witnesses for copies lacking printed page markers',
    )
    pw.add_argument('action', choices=['record', 'list', 'revoke'], help='Page-witness action to run')
    pw.add_argument('witness_id', nargs='?', default=None, help='Page witness ID (for revoke)')
    pw.add_argument('--work', dest='work_id', default=None, help='Work ID filter (for list)')
    pw.add_argument('--passage', dest='passage_id', default=None, help='Passage ID')
    pw.add_argument('--selection', dest='selection_id', default=None, help='Saved selection ID')
    pw.add_argument('--unit', dest='unit_id', default=None, help='Reading unit ID')
    pw.add_argument('--section', dest='section_id', default=None, help='Section ID')
    pw.add_argument('--page', default=None, help='Printed page or range established by the witness (record)')
    pw.add_argument('--witness-identity', default=None, help='Name or description of the witness copy/service (record)')
    pw.add_argument('--witness-kind', choices=list(WITNESS_KINDS), default='other', help='Witness kind (record)')
    pw.add_argument('--witness-url', default=None, help='Optional HTTP/HTTPS URL of the witness (never a personal Bookshare URL)')
    pw.add_argument('--edition-evidence', default=None, help='Evidence that the witness is the exact same edition (record)')
    pw.add_argument('--witness-edition', default=None, help='Edition statement of the witness copy (checked against this copy)')
    pw.add_argument('--witness-year', default=None, help='Publication year of the witness copy (checked against this copy)')
    pw.add_argument('--witness-isbn', default=None, help='Optional ISBN of the witness copy')
    edition_group = pw.add_mutually_exclusive_group()
    edition_group.add_argument(
        '--same-edition',
        dest='same_edition',
        action='store_true',
        help='Confirm the witness is the exact same edition as this source copy (required for record)',
    )
    edition_group.add_argument(
        '--different-edition',
        dest='same_edition',
        action='store_false',
        help='Explicitly flag a different edition (always rejected as a page witness)',
    )
    pw.set_defaults(same_edition=None)
    pw.add_argument('--checked-by', default=None, help='Person who checked the witness (record)')
    pw.add_argument('--checked-at', default=None, help='ISO-8601 check date YYYY-MM-DD (defaults to today UTC)')
    pw.add_argument('--note', default='', help='Optional notes (record)')
    pw.add_argument('--reason', default='', help='Revocation reason (revoke)')
    pw.add_argument('--request-id', default=None, help='Optional idempotency request ID')
    pw.add_argument('--include-revoked', action='store_true', help='Include revoked and superseded witnesses (list)')
    pw.add_argument('--project', dest='project_id', default=None, help='Active Project ID (overrides LIBRARY_PROJECT)')
    pw.add_argument('--agent-name', default=None, help='Agent identity name (overrides LIBRARY_AGENT_NAME)')


def _selected_target(args: argparse.Namespace) -> tuple[str, str]:
    chosen = [
        (scope, val)
        for scope, val in (
            ('passage', args.passage_id),
            ('selection', args.selection_id),
            ('unit', args.unit_id),
            ('section', args.section_id),
        )
        if val
    ]
    if len(chosen) != 1:
        raise ValueError('Specify exactly one target: --passage, --selection, --unit, or --section.')
    return chosen[0]


def run(lib: Any, args: argparse.Namespace) -> Any:
    if args.action == 'list':
        checkpoint = resolve_agent_cli_checkpoint(
            lib,
            project_id=args.project_id,
            agent_name=args.agent_name,
            command_name='page-witness list',
        )
        if checkpoint is not None:
            checkpoint.enforce_project_policy('page-witness list')
        chosen = [
            (scope, val)
            for scope, val in (
                ('passage', args.passage_id),
                ('selection', args.selection_id),
                ('unit', args.unit_id),
                ('section', args.section_id),
            )
            if val
        ]
        if len(chosen) > 1:
            raise ValueError('Filter list by at most one of --passage, --selection, --unit, or --section.')
        target_scope, target_id = chosen[0] if chosen else (None, None)
        witnesses = lib.page_witnesses(
            work_id=args.work_id,
            target_scope=target_scope,
            target_id=target_id,
            include_revoked=bool(args.include_revoked),
        )
        if checkpoint is not None:
            return checkpoint.apply_witness_bounds(witnesses)
        return {'witnesses': witnesses, 'count': len(witnesses)}

    if args.action == 'record':
        assert_author_only_cli(
            'page-witness record',
            action_label='recording a verified same-edition page witness',
            agent_name=args.agent_name,
        )
        target_scope, target_id = _selected_target(args)
        payload: dict[str, Any] = {
            'target_scope': target_scope,
            'target_id': target_id,
            'page': args.page,
            'witness_identity': args.witness_identity,
            'witness_kind': args.witness_kind,
            'edition_evidence': args.edition_evidence,
            'same_edition': args.same_edition,
            'checked_by': args.checked_by,
        }
        if args.witness_url:
            payload['witness_url'] = args.witness_url
        if args.witness_edition:
            payload['witness_edition'] = args.witness_edition
        if args.witness_year:
            payload['witness_year'] = args.witness_year
        if args.witness_isbn:
            payload['witness_isbn'] = args.witness_isbn
        if args.checked_at:
            payload['checked_at'] = args.checked_at
        if args.note:
            payload['notes'] = args.note
        if args.request_id:
            payload['request_id'] = args.request_id
        return lib.record_page_witness(payload)

    assert_author_only_cli(
        'page-witness revoke',
        action_label='revoking a recorded page witness',
        agent_name=args.agent_name,
    )
    if not args.witness_id:
        raise ValueError('Provide the page witness ID to revoke.')
    return lib.revoke_page_witness(
        args.witness_id,
        reason=args.reason,
        request_id=args.request_id,
    )
