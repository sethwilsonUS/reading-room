#!/usr/bin/env python3
"""Explicitly invoked developer live smoke script for OpenAI, Claude, and Gemini adapters.

NEVER runs in CI and NEVER collected by pytest.

Default mode runs ONLY the non-billable ``test_connection()`` model check.
Billable completion smoke turns require BOTH ``--billable`` AND
``--i-accept-live-charges`` and are capped by a conservative worst-case spend
estimate (default ``$0.02``, hard ceiling ``$0.25``) checked BEFORE any request
is sent. API keys are read strictly from environment variables and never printed.
"""
from __future__ import annotations

import argparse
from decimal import Decimal, InvalidOperation
import json
import os
from pathlib import Path
import sys
from typing import Any, Sequence

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / 'src'
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from book_library.assistant import (  # noqa: E402
    ChatMessage,
    CompletionRequest,
    CompletionResponse,
    StructuredOutputSchema,
    get_curated_model,
    get_provider_adapter,
    get_provider_info,
    supported_providers,
)
from book_library.budget import paid_requests_allowed  # noqa: E402

HARD_MAX_ESTIMATED_USD = Decimal('0.25')
DEFAULT_MAX_ESTIMATED_USD = Decimal('0.02')
PLAIN_MAX_OUTPUT_TOKENS = 32
STRUCTURED_MAX_OUTPUT_TOKENS = 64
# Conservative prompt-token upper bound per tiny smoke prompt (512 tokens is >10x actual).
CONSERVATIVE_SMOKE_INPUT_TOKENS = 512


def is_ci_environment(env: dict[str, str] | None = None) -> bool:
    source = os.environ if env is None else env
    return source.get('CI', '').strip().lower() in {'1', 'true', 'yes'}


def parse_max_estimated_usd(raw: str) -> Decimal:
    try:
        val = Decimal(raw.strip())
    except (InvalidOperation, ValueError):
        raise ValueError('Provide a positive decimal USD amount for --max-estimated-usd.') from None
    if not val.is_finite() or val <= 0:
        raise ValueError('--max-estimated-usd must be greater than $0.00.')
    if val > HARD_MAX_ESTIMATED_USD:
        raise ValueError(
            f'--max-estimated-usd cannot exceed the safety ceiling of ${HARD_MAX_ESTIMATED_USD:.2f}.'
        )
    return val


def estimate_billable_smoke_usd(provider_id: str) -> Decimal:
    """Return a conservative worst-case USD estimate for the two tiny smoke completions."""
    everyday = get_curated_model(provider_id, 'everyday')
    total_input = Decimal(CONSERVATIVE_SMOKE_INPUT_TOKENS * 2)
    total_output = Decimal(PLAIN_MAX_OUTPUT_TOKENS + STRUCTURED_MAX_OUTPUT_TOKENS)
    million = Decimal('1000000')
    est = (
        (total_input / million) * everyday.input_usd_per_million
        + (total_output / million) * everyday.output_usd_per_million
    )
    return est.quantize(Decimal('0.000001'))


def _plain_smoke_reply_ok(plain: CompletionResponse) -> bool:
    if plain.finish_reason != 'stop':
        return False
    normalized_words = ''.join(
        ch if ch.isalnum() else ' ' for ch in plain.text.casefold()
    ).split()
    return 'smoke check ok' in ' '.join(normalized_words)


def _entry_failed(item: dict[str, Any], *, billable: bool) -> bool:
    if not item.get('connection_ok'):
        return True
    if billable and (not item.get('plain_ok') or not item.get('structured_ok')):
        return True
    return False


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            'Run a developer-invoked live smoke check for OpenAI, Claude, and/or Gemini. '
            'Non-billable by default; billable turns require explicit flags and a spend cap.'
        ),
    )
    parser.add_argument(
        '--provider',
        choices=[*supported_providers(), 'all'],
        default='all',
        help='Provider to check (default: all configured providers).',
    )
    parser.add_argument(
        '--billable',
        action='store_true',
        help='Also run two tiny billable completions (plain + structured JSON).',
    )
    parser.add_argument(
        '--i-accept-live-charges',
        action='store_true',
        help='Required alongside --billable to confirm real pay-as-you-go API charges.',
    )
    parser.add_argument(
        '--max-estimated-usd',
        default=str(DEFAULT_MAX_ESTIMATED_USD),
        help=(
            f'Conservative worst-case USD cap for --billable runs '
            f'(default: {DEFAULT_MAX_ESTIMATED_USD}, ceiling: {HARD_MAX_ESTIMATED_USD}).'
        ),
    )
    return parser


def run_smoke(
    argv: Sequence[str] | None = None,
    *,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    source_env = dict(os.environ) if env is None else dict(env)
    if is_ci_environment(source_env):
        raise RuntimeError('Live provider smoke checks are disabled in CI environments.')

    args = build_parser().parse_args(list(argv) if argv is not None else None)
    if args.billable and not args.i_accept_live_charges:
        raise ValueError('Pass --i-accept-live-charges alongside --billable to confirm live API spend.')

    max_usd = parse_max_estimated_usd(args.max_estimated_usd)
    targets = list(supported_providers()) if args.provider == 'all' else [args.provider]

    configured: list[tuple[str, str]] = []
    skipped: dict[str, str] = {}
    for pid in targets:
        info = get_provider_info(pid)
        key = source_env.get(info.env_var, '').strip()
        if not key:
            skipped[pid] = f'{info.env_var} is not set'
            continue
        configured.append((pid, key))

    if args.billable:
        estimated_total = sum(
            (estimate_billable_smoke_usd(pid) for pid, _ in configured),
            Decimal('0'),
        )
        if estimated_total > max_usd:
            raise ValueError(
                f'Conservative estimated spend (${estimated_total:.6f}) exceeds '
                f'--max-estimated-usd (${max_usd:.4f}). Refusing to send billable requests.'
            )

    results: dict[str, Any] = {}
    for pid, api_key in configured:
        everyday = get_curated_model(pid, 'everyday')
        adapter = get_provider_adapter(pid)
        conn = adapter.test_connection(
            api_key=api_key,
            model=everyday.model_id,
            level='everyday',
            timeout_seconds=20.0,
        )
        entry: dict[str, Any] = {
            'model': everyday.model_id,
            'connection_ok': conn.ok,
            'connection_outcome': conn.outcome,
            'billable': False,
        }
        if not conn.ok:
            entry['connection_message'] = conn.message
            results[pid] = entry
            continue

        if args.billable:
            with paid_requests_allowed(True):
                plain = adapter.complete(
                    CompletionRequest(
                        model=everyday.model_id,
                        system_prompt='Reply in five words or fewer.',
                        messages=(ChatMessage(role='user', content='Say: smoke check ok.'),),
                        max_output_tokens=PLAIN_MAX_OUTPUT_TOKENS,
                        timeout_seconds=30.0,
                    ),
                    api_key=api_key,
                )
                structured = adapter.complete(
                    CompletionRequest(
                        model=everyday.model_id,
                        messages=(ChatMessage(role='user', content='Return {"ok": true} as JSON.'),),
                        structured_output=StructuredOutputSchema(
                            name='smoke_status',
                            schema={
                                'type': 'object',
                                'properties': {'ok': {'type': 'boolean'}},
                                'required': ['ok'],
                                'additionalProperties': False,
                            },
                        ),
                        max_output_tokens=STRUCTURED_MAX_OUTPUT_TOKENS,
                        timeout_seconds=30.0,
                    ),
                    api_key=api_key,
                )
            entry['billable'] = True
            entry['plain_ok'] = _plain_smoke_reply_ok(plain)
            entry['plain_finish_reason'] = plain.finish_reason
            entry['plain_text'] = plain.text.strip()
            entry['plain_usage'] = plain.usage.to_dict()
            entry['structured_ok'] = (
                structured.finish_reason == 'stop'
                and isinstance(structured.structured_data, dict)
                and structured.structured_data.get('ok') is True
            )
            entry['structured_usage'] = structured.usage.to_dict()
        results[pid] = entry

    return {
        'billable': bool(args.billable),
        'max_estimated_usd': format(max_usd, 'f'),
        'results': results,
        'skipped': skipped,
    }


def main(
    argv: Sequence[str] | None = None,
    *,
    env: dict[str, str] | None = None,
) -> int:
    try:
        report = run_smoke(argv, env=env)
    except (RuntimeError, ValueError) as exc:
        print(f'Error: {exc}', file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2))
    failed = [
        pid
        for pid, item in report['results'].items()
        if _entry_failed(item, billable=bool(report['billable']))
    ]
    return 1 if failed else 0


if __name__ == '__main__':
    raise SystemExit(main())
