"""CLI commands for quotation checking and project-scoped acknowledgments (`library quotation-check`)."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
from typing import Any

from .agent_checkpoint import assert_author_only_cli, resolve_agent_cli_checkpoint
from .quotation_check import DISCREPANCY_STATUSES, STATUS_LABELS
from .work_record import Actor
from .work_records import CLI_PRODUCER, record_cli_project_activity


def add_parsers(subparsers: Any) -> None:
    qc = subparsers.add_parser(
        'quotation-check',
        help='Check .docx, Markdown, or plain-text draft quotations against the library and manage acknowledgments',
    )
    qc_sub = qc.add_subparsers(dest='qc_action', required=True)

    check = qc_sub.add_parser(
        'check',
        help='Compare draft quotations and citation locators against matched library sources',
    )
    src_group = check.add_mutually_exclusive_group(required=True)
    src_group.add_argument('--file', dest='draft_file', type=Path, default=None, help='Path to a .docx, .md, or .txt draft')
    src_group.add_argument('--text', dest='draft_text', default=None, help='Inline Markdown or plain-text draft content')
    check.add_argument(
        '--format',
        dest='draft_format',
        choices=['auto', 'docx', 'markdown', 'md', 'txt'],
        default='auto',
        help='Draft format (default: auto)',
    )
    check.add_argument('--project', dest='project_id', default=None, help='Active Project ID (overrides LIBRARY_PROJECT)')
    check.add_argument('--agent-name', default=None, help='Agent identity name (overrides LIBRARY_AGENT_NAME)')

    ack = qc_sub.add_parser(
        'acknowledge',
        help='Record a durable, reason-carrying acknowledgment for a reported discrepancy (author-only)',
    )
    ack.add_argument('--project', dest='project_id', default=None, help='Project ID (overrides LIBRARY_PROJECT)')
    ack.add_argument('--quote', dest='quote_text', default=None, help='Exact quoted text from the draft')
    ack.add_argument('--quote-sha256', dest='quote_sha256', default=None, help='SHA-256 hex digest of the quoted text')
    ack.add_argument('--locator', dest='cited_locator', default=None, help='Cited locator string from the draft')
    ack.add_argument('--locator-sha256', dest='locator_sha256', default=None, help='SHA-256 hex digest of the cited locator')
    ack.add_argument('--status', dest='issue_status', choices=sorted(DISCREPANCY_STATUSES), required=True, help='Reported discrepancy status being acknowledged')
    ack.add_argument('--reason', required=True, help='Author reason for acknowledging this discrepancy')
    ack.add_argument('--draft-label', default='', help='Optional draft location label (e.g. "Body, paragraph 2")')
    ack.add_argument('--work-id', dest='source_work_id', default=None, help='Optional matched work ID')
    ack.add_argument('--passage-id', dest='source_passage_id', default=None, help='Optional matched passage ID')
    ack.add_argument('--request-id', default=None, help='Optional idempotency request ID')
    ack.add_argument('--agent-name', default=None, help=argparse.SUPPRESS)

    unack = qc_sub.add_parser(
        'unacknowledge',
        help='Reopen an acknowledged quotation-check discrepancy (author-only)',
    )
    unack.add_argument('acknowledgment_id', help='Acknowledgment ID to reopen')
    unack.add_argument('--project', dest='project_id', default=None, help='Project ID (overrides LIBRARY_PROJECT)')
    unack.add_argument('--reason', default='', help='Optional reason for reopening')
    unack.add_argument('--request-id', default=None, help='Optional idempotency request ID')
    unack.add_argument('--agent-name', default=None, help=argparse.SUPPRESS)

    acks = qc_sub.add_parser(
        'acknowledgments',
        help='List recorded quotation-check acknowledgments for a Project',
    )
    acks.add_argument('--project', dest='project_id', default=None, help='Project ID (overrides LIBRARY_PROJECT)')
    acks.add_argument('--include-revoked', action='store_true', help='Include reopened acknowledgments')
    acks.add_argument('--agent-name', default=None, help='Agent identity name (overrides LIBRARY_AGENT_NAME)')

    for sub in (check, ack, unack, acks):
        sub.add_argument('--json', action='store_true', default=argparse.SUPPRESS)


def _resolve_optional_project_id(args: argparse.Namespace) -> str | None:
    cli_pid = getattr(args, 'project_id', None)
    if cli_pid is not None:
        if not isinstance(cli_pid, str) or not cli_pid.strip():
            raise ValueError('Provide a valid project ID for --project.')
        return cli_pid.strip()
    env_pid = os.environ.get('LIBRARY_PROJECT')
    if env_pid is not None and env_pid != '':
        if not env_pid.strip():
            raise ValueError('LIBRARY_PROJECT must be a valid project ID.')
        return env_pid.strip()
    return None


def _require_project_id(args: argparse.Namespace) -> str:
    pid = _resolve_optional_project_id(args)
    if not pid:
        raise ValueError('Provide --project or set LIBRARY_PROJECT.')
    return pid


def format_report_text(report: dict[str, Any]) -> str:
    """Format a quotation-check report into accessible, severity-ordered plain text."""
    lines: list[str] = [
        f"Quotation check: {report.get('draft_name', 'Draft')}",
        (
            f"Total quotations checked: {report.get('total_quotations', 0)} "
            f"(open discrepancies: {report.get('open_discrepancies_count', 0)}, "
            f"acknowledged: {report.get('acknowledged_count', 0)}, "
            f"verified: {report.get('by_status', {}).get('verified', 0)})"
        ),
    ]
    if report.get('truncated'):
        lines.append(
            f"Coverage warning: Draft contained {report.get('total_quotations_found', 0)} quotations; "
            f"checked only the first {report.get('max_draft_items', 500)} (partial coverage). "
            'Split the draft to check remaining quotations.'
        )
    if report.get('bounded'):
        lines.append(f"Policy notice: {report.get('bound_reason') or 'Local-only excerpt bounds applied.'}")
    items = report.get('items') or []
    if not items:
        lines.append('No quotations were found in this draft.')
        return '\n'.join(lines)

    for pos, item in enumerate(items, 1):
        status = str(item.get('status') or '')
        status_label = STATUS_LABELS.get(status, status)
        ack_tag = ' [Acknowledged — not verified]' if item.get('acknowledged') else ''
        lines.append('')
        lines.append(f"{pos}. [{status_label}{ack_tag}] {item.get('draft_location', '')}")
        lines.append(f"   Quote: {item.get('quote_text', '')}")
        if item.get('citation_text'):
            lines.append(f"   Citation: {item['citation_text']}")
        src = item.get('source_match')
        if isinstance(src, dict):
            lines.append(f"   Matched source: {src.get('work_title', '')} — {src.get('section_title', '')}")
        wording = item.get('wording_check') or {}
        if wording.get('alterations_tolerated'):
            lines.append('   Tolerated alterations: ' + ', '.join(wording['alterations_tolerated']))
        if wording.get('diff_summary') and status != 'not_in_library':
            lines.append(f"   Wording: {wording['diff_summary']}")
        loc = item.get('locator_check') or {}
        if loc.get('reason'):
            witness_note = ' [Page witness]' if loc.get('uses_page_witness') else ''
            lines.append(f"   Locator{witness_note}: {loc['reason']}")
        qi = item.get('quoted_in')
        if isinstance(qi, dict) and qi.get('is_embedded'):
            lines.append(f"   Quoted in: {qi.get('recommended_citation', '')} ({qi.get('evidence', '')})")
        if item.get('acknowledged') and isinstance(item.get('acknowledgment'), dict):
            lines.append(f"   Acknowledgment reason: {item['acknowledgment'].get('reason', '')}")
        if isinstance(item.get('expired_acknowledgment'), dict):
            exp = item['expired_acknowledgment']
            lines.append(
                f"   Prior acknowledgment expired ({exp.get('expired_reason', 'changed')}): "
                f"re-check required."
            )
    return '\n'.join(lines)


def run(lib: Any, args: argparse.Namespace) -> Any:
    if args.qc_action == 'check':
        project_id = _resolve_optional_project_id(args)
        checkpoint = resolve_agent_cli_checkpoint(
            lib,
            project_id=project_id,
            agent_name=args.agent_name,
            command_name='quotation-check check',
        )
        if checkpoint is not None:
            checkpoint.enforce_project_policy('quotation-check check')
            raw = lib.check_quotations(
                file_path=args.draft_file,
                text=args.draft_text,
                fmt=args.draft_format,
                project_id=project_id,
            )
            result = checkpoint.apply_quotation_check_bounds(raw)
            if project_id is not None:
                record_cli_project_activity(
                    lib,
                    project_id,
                    action='quotation-check',
                    result=result,
                    actor=checkpoint.actor,
                    context={
                        'draft_name': result.get('draft_name', ''),
                        'total_quotations': result.get('total_quotations', 0),
                    },
                    producer=CLI_PRODUCER,
                )
            return result
        result = lib.check_quotations(
            file_path=args.draft_file,
            text=args.draft_text,
            fmt=args.draft_format,
            project_id=project_id,
        )
        if project_id is not None:
            record_cli_project_activity(
                lib,
                project_id,
                action='quotation-check',
                result=result,
                actor=Actor.user(),
                context={
                    'draft_name': result.get('draft_name', ''),
                    'total_quotations': result.get('total_quotations', 0),
                },
                producer=CLI_PRODUCER,
            )
        return result

    if args.qc_action == 'acknowledge':
        assert_author_only_cli(
            'quotation-check acknowledge',
            action_label='acknowledging a quotation-check discrepancy',
            agent_name=args.agent_name,
        )
        project_id = _require_project_id(args)
        return lib.acknowledge_quotation_discrepancy(
            project_id,
            quote_text=args.quote_text,
            quote_sha256=args.quote_sha256,
            cited_locator=args.cited_locator,
            locator_sha256=args.locator_sha256,
            issue_status=args.issue_status,
            reason=args.reason,
            draft_label=args.draft_label,
            source_work_id=args.source_work_id,
            source_passage_id=args.source_passage_id,
            producer=CLI_PRODUCER,
            request_id=args.request_id,
        )

    if args.qc_action == 'unacknowledge':
        assert_author_only_cli(
            'quotation-check unacknowledge',
            action_label='reopening an acknowledged quotation-check discrepancy',
            agent_name=args.agent_name,
        )
        project_id = _require_project_id(args)
        return lib.revoke_quotation_acknowledgment(
            project_id,
            args.acknowledgment_id,
            reason=args.reason,
            producer=CLI_PRODUCER,
            request_id=args.request_id,
        )

    if args.qc_action == 'acknowledgments':
        project_id = _require_project_id(args)
        checkpoint = resolve_agent_cli_checkpoint(
            lib,
            project_id=project_id,
            agent_name=args.agent_name,
            command_name='quotation-check acknowledgments',
        )
        if checkpoint is not None:
            checkpoint.enforce_project_policy('quotation-check acknowledgments')
            items = lib.quotation_acknowledgments(
                project_id,
                include_revoked=bool(args.include_revoked),
            )
            return checkpoint.apply_quotation_acknowledgments_bounds(items)
        items = lib.quotation_acknowledgments(
            project_id,
            include_revoked=bool(args.include_revoked),
        )
        return {'acknowledgments': items, 'count': len(items)}

    raise ValueError('Unknown quotation-check action.')
