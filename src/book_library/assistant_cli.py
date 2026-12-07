"""CLI subcommand for inspecting and configuring the optional in-app AI assistant.

API keys are NEVER accepted as command-line arguments (process arguments are
visible to other local processes). Add keys in the Reading Room AI assistant
settings page (macOS Keychain) or via the documented power-user environment
variable / credential file fallback.
"""
from __future__ import annotations

from typing import Any

from .assistant.budget import (
    DEFAULT_RAISE_USD,
    accept_assistant_budget,
    assistant_budget_meter,
    configure_tool_step_cap,
    raise_assistant_monthly_limit,
)
from .assistant.settings import (
    assistant_settings_view,
    configure_assistant_model,
    delete_provider_key,
    read_assistant_config,
    set_assistant_enabled,
    test_assistant_connection,
)
from .assistant.step_cap import parse_tool_step_cap_text


def add_parsers(subparsers: Any) -> Any:
    cmd = subparsers.add_parser(
        'assistant',
        help='Inspect or configure optional in-app AI assistant settings, budget, and meter (never accepts keys via CLI args)',
    )
    cmd.add_argument(
        'action',
        choices=[
            'status',
            'meter',
            'budget',
            'raise-limit',
            'step-cap',
            'enable',
            'disable',
            'model',
            'delete-key',
            'test',
        ],
        nargs='?',
        default='status',
    )
    cmd.add_argument('--provider', default=None, help='AI provider identifier (openai, claude, or gemini)')
    cmd.add_argument(
        '--level',
        choices=['everyday', 'careful'],
        default=None,
        help='With model: choose Everyday or Careful from the curated model list',
    )
    cmd.add_argument('--custom-model', default=None, help='With model: advanced custom model identifier')
    cmd.add_argument('--input-usd', default=None, help='With --custom-model: input price in USD per 1M tokens')
    cmd.add_argument('--output-usd', default=None, help='With --custom-model: output price in USD per 1M tokens')
    cmd.add_argument(
        '--accept-conservative-hold',
        action='store_true',
        help='With --custom-model: explicitly accept the conservative per-request budget hold instead of entering prices',
    )
    cmd.add_argument(
        '--clear-custom-model',
        action='store_true',
        help='With model: return from a custom model to the curated Everyday/Careful level',
    )
    cmd.add_argument(
        '--accept-budget',
        action='store_true',
        help='With budget: explicitly accept the suggested $10/month (or specified --monthly-usd) assistant budget',
    )
    cmd.add_argument(
        '--monthly-usd',
        default=None,
        help='With budget: set and accept the separate monthly AI assistant budget in USD',
    )
    cmd.add_argument(
        '--timezone',
        default=None,
        help='With budget: IANA timezone for assistant calendar-month accounting (e.g. America/Chicago)',
    )
    cmd.add_argument(
        '--amount-usd',
        default=None,
        help='With raise-limit: positive dollar amount to add to this month’s assistant limit (default: 5)',
    )
    cmd.add_argument(
        '--tool-step-cap',
        default=None,
        help='With step-cap or budget: maximum tool steps per question before asking to continue (1–20, default: 8)',
    )
    cmd.add_argument(
        '--reason',
        default=None,
        help='With budget or raise-limit: brief explanation recorded with the budget change',
    )
    cmd.add_argument(
        '--consent-evidence',
        default='Explicit command-line AI assistant consent',
        help='With enable/disable: brief consent note recorded in private configuration',
    )
    return subparsers


def _forbid_flags(args: Any, allowed: set[str], command_label: str) -> None:
    checks = {
        'provider': args.provider is not None,
        'level': args.level is not None,
        'custom_model': args.custom_model is not None,
        'input_usd': args.input_usd is not None,
        'output_usd': args.output_usd is not None,
        'accept_conservative_hold': bool(args.accept_conservative_hold),
        'clear_custom_model': bool(args.clear_custom_model),
        'accept_budget': bool(args.accept_budget),
        'monthly_usd': args.monthly_usd is not None,
        'timezone': args.timezone is not None,
        'amount_usd': args.amount_usd is not None,
        'tool_step_cap': args.tool_step_cap is not None,
        'reason': args.reason is not None,
    }
    disallowed = [name.replace('_', '-') for name, present in checks.items() if present and name not in allowed]
    if disallowed:
        joined = ', '.join(f'--{flag}' for flag in disallowed)
        raise ValueError(f'`library assistant {command_label}` does not accept {joined}.')


def run(lib: Any, args: Any) -> dict[str, Any]:
    action = args.action
    if action == 'status':
        _forbid_flags(args, set(), 'status')
        return assistant_settings_view(lib)

    if action == 'meter':
        _forbid_flags(args, set(), 'meter')
        return assistant_budget_meter(lib)

    from .agent_checkpoint import assert_author_only_cli

    if action == 'budget':
        assert_author_only_cli('assistant budget', action_label='configuring the AI assistant monthly budget')
        _forbid_flags(args, {'accept_budget', 'monthly_usd', 'timezone', 'tool_step_cap', 'reason'}, 'budget')
        if not (args.accept_budget or args.monthly_usd is not None):
            raise ValueError(
                'Accept the suggested $10/month assistant budget with --accept-budget or supply --monthly-usd.'
            )
        parsed_cap = parse_tool_step_cap_text(args.tool_step_cap) if args.tool_step_cap is not None else None
        evidence = args.reason or 'Explicit command-line AI assistant monthly budget acceptance'
        meter = accept_assistant_budget(
            lib,
            monthly_usd=args.monthly_usd,
            timezone=args.timezone,
            approval_evidence=evidence,
            tool_step_cap=parsed_cap,
        )
        return {'budget': meter}

    if action == 'raise-limit':
        assert_author_only_cli('assistant raise-limit', action_label="raising this month's AI assistant limit")
        _forbid_flags(args, {'amount_usd', 'reason'}, 'raise-limit')
        amount: Any = args.amount_usd if args.amount_usd is not None else DEFAULT_RAISE_USD
        reason = args.reason or "Explicit command-line increase of this month's AI assistant limit"
        record, meter = raise_assistant_monthly_limit(lib, amount_usd=amount, reason=reason)
        return {'raise_record': record.to_dict(), 'budget': meter}

    if action == 'step-cap':
        assert_author_only_cli('assistant step-cap', action_label='configuring the AI assistant tool-step cap')
        _forbid_flags(args, {'tool_step_cap'}, 'step-cap')
        if args.tool_step_cap is None:
            raise ValueError('Provide --tool-step-cap N (a whole number between 1 and 20).')
        parsed_cap = parse_tool_step_cap_text(args.tool_step_cap)
        meter = configure_tool_step_cap(lib, parsed_cap)
        return {'tool_step_cap': meter['tool_step_cap'], 'budget': meter}

    if action == 'enable':
        assert_author_only_cli('assistant enable', action_label='enabling the optional in-app AI assistant')
        _forbid_flags(args, set(), 'enable')
        return set_assistant_enabled(lib, True, consent_evidence=args.consent_evidence)

    if action == 'disable':
        assert_author_only_cli('assistant disable', action_label='disabling the optional in-app AI assistant')
        _forbid_flags(args, set(), 'disable')
        return set_assistant_enabled(lib, False, consent_evidence=args.consent_evidence)

    if action == 'delete-key':
        assert_author_only_cli('assistant delete-key', action_label='deleting a saved provider API key')
        _forbid_flags(args, {'provider'}, 'delete-key')
        provider = args.provider or read_assistant_config(lib.state)['provider']
        view, removed = delete_provider_key(lib, provider)
        return {**view, 'removed': removed}

    if action == 'test':
        assert_author_only_cli('assistant test', action_label='testing the AI provider connection')
        _forbid_flags(args, set(), 'test')
        view, _result = test_assistant_connection(lib)
        return view

    if action == 'model':
        assert_author_only_cli('assistant model', action_label='changing the AI assistant model configuration')
        _forbid_flags(
            args,
            {
                'provider',
                'level',
                'custom_model',
                'input_usd',
                'output_usd',
                'accept_conservative_hold',
                'clear_custom_model',
            },
            'model',
        )
        if args.custom_model and args.clear_custom_model:
            raise ValueError('Do not combine --custom-model and --clear-custom-model.')
        if not any((args.provider, args.level, args.custom_model, args.clear_custom_model)):
            raise ValueError('Specify --level everyday|careful, --custom-model ID, or --clear-custom-model.')
        use_custom = bool(args.custom_model)
        if not use_custom and any((args.input_usd is not None, args.output_usd is not None, args.accept_conservative_hold)):
            raise ValueError('Custom pricing flags require --custom-model.')
        pricing_mode: str | None = None
        if use_custom:
            has_prices = args.input_usd is not None or args.output_usd is not None
            if has_prices and args.accept_conservative_hold:
                raise ValueError('Choose either --input-usd/--output-usd or --accept-conservative-hold, not both.')
            if has_prices:
                pricing_mode = 'per_million'
            elif args.accept_conservative_hold:
                pricing_mode = 'conservative_hold'
        return configure_assistant_model(
            lib,
            provider=args.provider,
            default_level=args.level,
            use_custom_model=use_custom,
            custom_model_id=args.custom_model,
            custom_pricing_mode=pricing_mode,
            custom_input_usd_per_million=args.input_usd,
            custom_output_usd_per_million=args.output_usd,
            accept_conservative_hold=bool(args.accept_conservative_hold),
        )

    raise ValueError(f'Unknown assistant action: {action!r}.')
