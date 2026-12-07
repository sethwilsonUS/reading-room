"""CLI subcommand for inspecting and configuring the optional in-app AI assistant.

API keys are NEVER accepted as command-line arguments (process arguments are
visible to other local processes). Add keys in the Reading Room AI assistant
settings page (macOS Keychain) or via the documented power-user environment
variable / credential file fallback.
"""
from __future__ import annotations

from typing import Any

from .assistant.settings import (
    assistant_settings_view,
    configure_assistant_model,
    delete_provider_key,
    read_assistant_config,
    set_assistant_enabled,
    test_assistant_connection,
)


def add_parsers(subparsers: Any) -> Any:
    cmd = subparsers.add_parser(
        'assistant',
        help='Inspect or configure optional in-app AI assistant settings (never accepts keys via CLI args)',
    )
    cmd.add_argument(
        'action',
        choices=['status', 'enable', 'disable', 'model', 'delete-key', 'test'],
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
        '--consent-evidence',
        default='Explicit command-line AI assistant consent',
        help='With enable/disable: brief consent note recorded in private configuration',
    )
    return subparsers


def run(lib: Any, args: Any) -> dict[str, Any]:
    action = args.action
    if action == 'status':
        if any((
            args.provider is not None,
            args.level is not None,
            args.custom_model is not None,
            args.input_usd is not None,
            args.output_usd is not None,
            args.accept_conservative_hold,
            args.clear_custom_model,
        )):
            raise ValueError('`library assistant status` is read-only; omit configuration flags.')
        return assistant_settings_view(lib)

    from .agent_checkpoint import assert_author_only_cli

    if action == 'enable':
        assert_author_only_cli('assistant enable', action_label='enabling the optional in-app AI assistant')
        if any((
            args.provider is not None,
            args.level is not None,
            args.custom_model is not None,
            args.input_usd is not None,
            args.output_usd is not None,
            args.accept_conservative_hold,
            args.clear_custom_model,
        )):
            raise ValueError('Use `library assistant model` to change model settings.')
        return set_assistant_enabled(lib, True, consent_evidence=args.consent_evidence)

    if action == 'disable':
        assert_author_only_cli('assistant disable', action_label='disabling the optional in-app AI assistant')
        if any((
            args.provider is not None,
            args.level is not None,
            args.custom_model is not None,
            args.input_usd is not None,
            args.output_usd is not None,
            args.accept_conservative_hold,
            args.clear_custom_model,
        )):
            raise ValueError('`library assistant disable` does not accept model flags.')
        return set_assistant_enabled(lib, False, consent_evidence=args.consent_evidence)

    if action == 'delete-key':
        assert_author_only_cli('assistant delete-key', action_label='deleting a saved provider API key')
        if any((
            args.level is not None,
            args.custom_model is not None,
            args.input_usd is not None,
            args.output_usd is not None,
            args.accept_conservative_hold,
            args.clear_custom_model,
        )):
            raise ValueError('`library assistant delete-key` accepts only --provider.')
        provider = args.provider or read_assistant_config(lib.state)['provider']
        view, removed = delete_provider_key(lib, provider)
        return {**view, 'removed': removed}

    if action == 'test':
        assert_author_only_cli('assistant test', action_label='testing the AI provider connection')
        if any((
            args.provider is not None,
            args.level is not None,
            args.custom_model is not None,
            args.input_usd is not None,
            args.output_usd is not None,
            args.accept_conservative_hold,
            args.clear_custom_model,
        )):
            raise ValueError('`library assistant test` tests the currently configured provider and model without flags.')
        view, _result = test_assistant_connection(lib)
        return view

    if action == 'model':
        assert_author_only_cli('assistant model', action_label='changing the AI assistant model configuration')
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
