"""Durable AI assistant setup, separate recorded consent, and model selection.

Security and consent invariants:
- No API key material (not even the last four characters) is ever written to
  ``.library/config.json``.
- A saved or fallback API key makes the assistant *ready*, never *allowed*.
  Turning the assistant on is a separate recorded choice, and turning it off
  immediately blocks all billable assistant requests.
- Models are never substituted silently when unavailable or retired.
- Custom models require either user-entered input/output prices or explicit
  acceptance of the conservative per-request hold.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable

from ..budget import require_paid_requests_allowed
from ..public_config import initialize as initialize_public_config, read_settings
from ..storage import atomic_json, now, writer
from .budget import (
    AssistantBudget,
    assistant_budget_summary,
    unavailable_assistant_budget_meter,
)
from .catalog import (
    LEVELS,
    get_curated_model,
    get_provider_info,
    load_catalog,
    provider_article,
    validate_custom_model_id,
    validate_price_per_million,
)
from .keychain import (
    CredentialResolution,
    KeychainBackend,
    KeychainError,
    default_keychain_backend,
    resolve_provider_credential,
    validate_api_key,
)
from .provider import (
    AssistantBudgetRequiredError,
    AssistantDisabledError,
    CompletionRequest,
    CompletionResponse,
    ConnectionTestResult,
    ProviderAdapter,
    ProviderAuthError,
    get_provider_adapter,
)

ASSISTANT_CONFIG_VERSION = 1
DEFAULT_PROVIDER = 'openai'
DEFAULT_LEVEL = 'everyday'
CUSTOM_PRICING_MODES = ('per_million', 'conservative_hold')


def default_assistant_config() -> dict[str, Any]:
    return {
        'version': ASSISTANT_CONFIG_VERSION,
        'enabled': False,
        'consent_recorded_at': None,
        'consent_evidence': None,
        'disabled_at': None,
        'provider': DEFAULT_PROVIDER,
        'default_level': DEFAULT_LEVEL,
        'custom_model': None,
        'updated_at': None,
    }


def _validate_optional_text(raw: Any, field: str, *, max_len: int = 1000) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str) or len(raw) > max_len:
        raise ValueError(f'Assistant setting {field!r} must be text of at most {max_len} characters.')
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise ValueError(f'Assistant setting {field!r} contains unsupported control characters.')
    try:
        raw.encode('utf-8')
    except UnicodeEncodeError as exc:
        raise ValueError(f'Assistant setting {field!r} contains invalid Unicode.') from exc
    cleaned = raw.strip()
    return cleaned or None


def _validate_custom_model_dict(raw: Any) -> dict[str, Any] | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError('Assistant custom model configuration must be a JSON object.')
    model_id = validate_custom_model_id(raw.get('model_id'))
    pricing_mode = raw.get('pricing_mode')
    if pricing_mode not in CUSTOM_PRICING_MODES:
        raise ValueError(
            'A custom model requires either entered input/output prices or explicit acceptance '
            'of the conservative per-request hold.'
        )
    if pricing_mode == 'per_million':
        inp = validate_price_per_million(
            raw.get('input_usd_per_million'), field_label='Custom model input price'
        )
        out = validate_price_per_million(
            raw.get('output_usd_per_million'), field_label='Custom model output price'
        )
        return {
            'model_id': model_id,
            'pricing_mode': 'per_million',
            'input_usd_per_million': inp,
            'output_usd_per_million': out,
            'conservative_hold_accepted': False,
            'conservative_hold_usd': None,
        }
    accepted = raw.get('conservative_hold_accepted')
    if accepted is not True:
        raise ValueError(
            'Confirm that you accept the conservative per-request hold, or enter input and output '
            'prices for this custom model.'
        )
    hold_raw = raw.get('conservative_hold_usd')
    if hold_raw is None:
        hold_str = format(load_catalog().custom_model_default_hold_usd, 'f')
    else:
        if isinstance(hold_raw, bool):
            raise ValueError('Conservative per-request hold must be a positive dollar amount.')
        try:
            hold_dec = Decimal(str(hold_raw).strip())
        except (InvalidOperation, ValueError):
            raise ValueError('Conservative per-request hold must be a positive dollar amount.') from None
        if not hold_dec.is_finite() or hold_dec <= 0 or hold_dec > Decimal('100') or hold_dec.as_tuple().exponent < -2:
            raise ValueError(
                'Conservative per-request hold must be a positive dollar amount (up to $100, at most 2 decimal places).'
            )
        hold_str = format(hold_dec, 'f')
    return {
        'model_id': model_id,
        'pricing_mode': 'conservative_hold',
        'input_usd_per_million': None,
        'output_usd_per_million': None,
        'conservative_hold_accepted': True,
        'conservative_hold_usd': hold_str,
    }


def validate_assistant_config(raw: Any) -> dict[str, Any]:
    """Validate and normalize ``config.json['assistant']`` strictly (fail-closed)."""
    if raw is None:
        return default_assistant_config()
    if not isinstance(raw, dict):
        raise ValueError('Library assistant configuration must be a JSON object.')
    version = raw.get('version', ASSISTANT_CONFIG_VERSION)
    if type(version) is not int or version != ASSISTANT_CONFIG_VERSION:
        raise ValueError('Unsupported library assistant configuration version.')
    enabled = raw.get('enabled', False)
    if type(enabled) is not bool:
        raise ValueError('Library assistant configuration "enabled" must be true or false.')
    provider = raw.get('provider', DEFAULT_PROVIDER)
    info = get_provider_info(provider)
    default_level = raw.get('default_level', DEFAULT_LEVEL)
    if not isinstance(default_level, str) or default_level not in LEVELS:
        raise ValueError('Default model level must be Everyday or Careful.')
    custom_model = _validate_custom_model_dict(raw.get('custom_model'))
    consent_recorded_at = _validate_optional_text(
        raw.get('consent_recorded_at'), 'consent_recorded_at', max_len=64
    )
    consent_evidence = _validate_optional_text(
        raw.get('consent_evidence'), 'consent_evidence', max_len=1000
    )
    disabled_at = _validate_optional_text(raw.get('disabled_at'), 'disabled_at', max_len=64)
    updated_at = _validate_optional_text(raw.get('updated_at'), 'updated_at', max_len=64)
    if enabled:
        if not consent_recorded_at or not consent_evidence:
            raise ValueError(
                'Enabled library assistant configuration must record consent_recorded_at and consent_evidence.'
            )
        if disabled_at is not None:
            raise ValueError(
                'Enabled library assistant configuration cannot also record a disabled_at timestamp.'
            )
    return {
        'version': ASSISTANT_CONFIG_VERSION,
        'enabled': enabled,
        'consent_recorded_at': consent_recorded_at,
        'consent_evidence': consent_evidence,
        'disabled_at': disabled_at,
        'provider': info.id,
        'default_level': default_level,
        'custom_model': custom_model,
        'updated_at': updated_at,
    }


def read_assistant_config(state: Path) -> dict[str, Any]:
    config = read_settings(state)
    return validate_assistant_config(config.get('assistant'))


def _curated_selection_dict(provider_id: str, level: str) -> dict[str, Any]:
    curated = get_curated_model(provider_id, level)
    return {
        'provider': provider_id,
        'level': curated.level,
        'level_label': curated.label,
        'model_id': curated.model_id,
        'display_name': curated.display_name,
        'is_custom': False,
        'pricing_mode': 'curated',
        'input_usd_per_million': format(curated.input_usd_per_million, 'f'),
        'output_usd_per_million': format(curated.output_usd_per_million, 'f'),
        'conservative_hold_usd': None,
        'price_check_date': curated.price_check_date,
        'tool_support_confirmed': curated.tool_support_confirmed,
    }


def _custom_selection_dict(provider_id: str, custom: dict[str, Any]) -> dict[str, Any]:
    return {
        'provider': provider_id,
        'level': 'custom',
        'level_label': 'Custom model',
        'model_id': custom['model_id'],
        'display_name': custom['model_id'],
        'is_custom': True,
        'pricing_mode': custom['pricing_mode'],
        'input_usd_per_million': custom['input_usd_per_million'],
        'output_usd_per_million': custom['output_usd_per_million'],
        'conservative_hold_usd': custom['conservative_hold_usd'],
        'price_check_date': None,
        'tool_support_confirmed': False,
    }


def model_selection_for_level(cfg: dict[str, Any], *, level: str | None = None) -> dict[str, Any]:
    """Resolve model and pricing metadata for an explicit level or the active default."""
    provider_id = cfg['provider']
    if level is None:
        return active_model_selection(cfg)
    if not isinstance(level, str):
        raise ValueError('Choose Everyday, Careful, or Custom for the model level.')
    cleaned = level.strip().lower()
    if cleaned in LEVELS:
        return _curated_selection_dict(provider_id, cleaned)
    if cleaned == 'custom':
        custom = cfg.get('custom_model')
        if custom is None:
            raise ValueError(
                'No custom model is configured in AI assistant settings. Choose Careful or Everyday instead.'
            )
        return _custom_selection_dict(provider_id, custom)
    raise ValueError('Choose Everyday, Careful, or Custom for the model level.')


def active_model_selection(cfg: dict[str, Any]) -> dict[str, Any]:
    """Resolve the active model and pricing metadata from validated assistant config."""
    provider_id = cfg['provider']
    default_level = cfg['default_level']
    custom = cfg.get('custom_model')
    if custom is not None:
        return _custom_selection_dict(provider_id, custom)
    return _curated_selection_dict(provider_id, default_level)


def assistant_config_summary(state: Path) -> dict[str, Any]:
    """Read-only, zero-Keychain summary safe for library status and diagnostics."""
    try:
        cfg = read_assistant_config(state)
    except ValueError as exc:
        return {
            'enabled': False,
            'unavailable': True,
            'error': str(exc),
            'budget': assistant_budget_summary(state),
        }
    active = active_model_selection(cfg)
    return {
        'enabled': cfg['enabled'],
        'provider': cfg['provider'],
        'default_level': cfg['default_level'],
        'active_level': active['level'],
        'active_model_id': active['model_id'],
        'custom_model_active': active['is_custom'],
        'consent_recorded_at': cfg['consent_recorded_at'],
        'budget': assistant_budget_summary(state),
        'unavailable': False,
    }


def _resolve_keychain(lib: Any, keychain: KeychainBackend | None) -> KeychainBackend:
    if keychain is not None:
        return keychain
    injected = getattr(lib, '_assistant_keychain', None)
    if injected is not None:
        return injected
    return default_keychain_backend()


def _resolve_adapter(lib: Any, provider_id: str, adapter: ProviderAdapter | None) -> ProviderAdapter:
    if adapter is not None:
        return adapter
    injected = getattr(lib, '_assistant_adapters', None)
    if isinstance(injected, dict) and provider_id in injected:
        return injected[provider_id]
    return get_provider_adapter(provider_id)


def _assistant_state_info(enabled: bool, cred: CredentialResolution) -> tuple[str, str]:
    if enabled and cred.present:
        return 'ready_on', 'Enabled and ready'
    if enabled and not cred.present:
        return 'enabled_no_key', 'Enabled, waiting for an API key'
    if not enabled and cred.present:
        return 'ready_off', 'Key ready · Assistant is off'
    return 'not_configured', 'Off · No API key configured'


def assistant_settings_view(
    lib: Any,
    *,
    keychain: KeychainBackend | None = None,
    test_result: ConnectionTestResult | None = None,
) -> dict[str, Any]:
    """Build the secret-free state payload for AI assistant settings UI and CLI."""
    cfg = read_assistant_config(lib.state)
    active = active_model_selection(cfg)
    backend = _resolve_keychain(lib, keychain)
    cred = resolve_provider_credential(cfg['provider'], lib.state, keychain=backend)
    state_code, state_label = _assistant_state_info(cfg['enabled'], cred)
    catalog = load_catalog()
    try:
        budget_meter = AssistantBudget(lib.state).meter(provider=cfg['provider'])
    except (ValueError, OSError) as exc:
        budget_meter = unavailable_assistant_budget_meter(str(exc), provider=cfg['provider'])
    return {
        'assistant': {
            **cfg,
            'state': state_code,
            'state_label': state_label,
            'can_send_requests': bool(cfg['enabled'] and cred.present),
        },
        'active_model': active,
        'credential': cred.to_public_dict(),
        'catalog': catalog.to_public_dict(),
        'budget': budget_meter,
        'test_result': test_result.to_public_dict() if test_result is not None else None,
        'chat_available': True,
    }


def save_provider_key(
    lib: Any,
    provider_id: str,
    raw_api_key: str,
    *,
    keychain: KeychainBackend | None = None,
) -> dict[str, Any]:
    """Store one provider key in macOS Keychain without enabling the assistant."""
    info = get_provider_info(provider_id)
    cleaned = validate_api_key(raw_api_key)
    backend = _resolve_keychain(lib, keychain)
    backend.set_key(info.id, cleaned)
    return assistant_settings_view(lib, keychain=backend)


def delete_provider_key(
    lib: Any,
    provider_id: str,
    *,
    keychain: KeychainBackend | None = None,
) -> tuple[dict[str, Any], bool]:
    """Remove a provider key from macOS Keychain; preserves fallback visibility."""
    info = get_provider_info(provider_id)
    backend = _resolve_keychain(lib, keychain)
    removed = backend.delete_key(info.id)
    return assistant_settings_view(lib, keychain=backend), removed


def _provider_changed_consent_error(expected_id: str, actual_id: str) -> ValueError:
    expected_name = get_provider_info(expected_id).display_name
    actual_name = get_provider_info(actual_id).display_name
    return ValueError(
        f'The selected AI provider changed from {expected_name} to {actual_name}. '
        f'Reload the page and review {actual_name}’s billing and data-use terms '
        'before turning the AI assistant on.'
    )


def set_assistant_enabled(
    lib: Any,
    enabled: bool,
    *,
    consent_evidence: str = 'Explicit choice in AI assistant settings',
    expected_provider: str | None = None,
    keychain: KeychainBackend | None = None,
) -> dict[str, Any]:
    """Record explicit opt-in or opt-out for the optional in-app AI assistant."""
    if type(enabled) is not bool:
        raise ValueError('Choose whether to turn the AI assistant on or off.')
    cleaned_evidence = _validate_optional_text(consent_evidence, 'consent_evidence', max_len=1000)
    if not cleaned_evidence:
        raise ValueError('Provide brief explicit consent evidence (1–1000 characters).')
    expected_id: str | None = None
    if enabled and expected_provider is not None:
        expected_id = get_provider_info(expected_provider).id
    backend = _resolve_keychain(lib, keychain)
    # Resolve credentials before taking writer.lock so turning the assistant off
    # never blocks behind a slow Keychain lookup.
    initial_cfg = read_assistant_config(lib.state)
    checked_provider: str | None = None
    if enabled:
        checked_provider = initial_cfg['provider']
        if expected_id is not None and checked_provider != expected_id:
            raise _provider_changed_consent_error(expected_id, checked_provider)
        cred = resolve_provider_credential(checked_provider, lib.state, keychain=backend)
        if not cred.present:
            if cred.keychain_error:
                raise ValueError(
                    f'{cred.keychain_error} Unlock macOS Keychain before turning the AI assistant on.'
                )
            display_name = get_provider_info(checked_provider).display_name
            article = provider_article(display_name)
            raise ValueError(
                f'Add {article} {display_name} API key to macOS Keychain (or configure a fallback key) '
                'before turning the AI assistant on.'
            )
    with writer(lib.state):
        config = read_settings(lib.state)
        current = validate_assistant_config(config.get('assistant'))
        if enabled:
            if expected_id is not None and current['provider'] != expected_id:
                raise _provider_changed_consent_error(expected_id, current['provider'])
            if checked_provider is not None and current['provider'] != checked_provider:
                raise _provider_changed_consent_error(checked_provider, current['provider'])
            timestamp = now()
            updated = {
                **current,
                'enabled': True,
                'consent_recorded_at': timestamp,
                'consent_evidence': cleaned_evidence,
                'disabled_at': None,
                'updated_at': timestamp,
            }
        else:
            timestamp = now()
            updated = {
                **current,
                'enabled': False,
                'disabled_at': timestamp,
                'updated_at': timestamp,
            }
        initialize_public_config(lib, locked=True)
        config = read_settings(lib.state)
        config['assistant'] = updated
        atomic_json(lib.state / 'config.json', config)
    return assistant_settings_view(lib, keychain=backend)


def configure_assistant_model(
    lib: Any,
    *,
    provider: str | None = None,
    default_level: str | None = None,
    use_custom_model: bool = False,
    custom_model_id: str | None = None,
    custom_pricing_mode: str | None = None,
    custom_input_usd_per_million: Any = None,
    custom_output_usd_per_million: Any = None,
    accept_conservative_hold: bool = False,
    keychain: KeychainBackend | None = None,
) -> dict[str, Any]:
    """Save default curated level or validated advanced custom model configuration."""
    if type(use_custom_model) is not bool:
        raise ValueError('use_custom_model must be true or false.')
    if type(accept_conservative_hold) is not bool:
        raise ValueError('accept_conservative_hold must be true or false.')
    backend = _resolve_keychain(lib, keychain)
    with writer(lib.state):
        config = read_settings(lib.state)
        current = validate_assistant_config(config.get('assistant'))
        next_provider = get_provider_info(provider or current['provider']).id
        next_level = default_level if default_level is not None else current['default_level']
        if not isinstance(next_level, str) or next_level not in LEVELS:
            raise ValueError('Choose Everyday or Careful for the default model level.')

        next_custom: dict[str, Any] | None = None
        if use_custom_model:
            catalog = load_catalog()
            mode = (custom_pricing_mode or '').strip()
            candidate: dict[str, Any] = {
                'model_id': custom_model_id,
                'pricing_mode': mode,
            }
            if mode == 'per_million':
                candidate['input_usd_per_million'] = custom_input_usd_per_million
                candidate['output_usd_per_million'] = custom_output_usd_per_million
            elif mode == 'conservative_hold':
                candidate['conservative_hold_accepted'] = accept_conservative_hold
                candidate['conservative_hold_usd'] = format(catalog.custom_model_default_hold_usd, 'f')
            next_custom = _validate_custom_model_dict(candidate)

        timestamp = now()
        provider_changed = next_provider != current['provider']
        updated = {
            **current,
            'provider': next_provider,
            'default_level': next_level,
            'custom_model': next_custom,
            'updated_at': timestamp,
        }
        # Switching to a different provider turns the assistant off so the user
        # explicitly reviews and accepts the new provider's billing and data-use
        # terms (such as Gemini's free-tier training caveat) before requests run.
        if provider_changed and current['enabled'] is True:
            updated['enabled'] = False
            updated['disabled_at'] = timestamp
        initialize_public_config(lib, locked=True)
        config = read_settings(lib.state)
        config['assistant'] = updated
        atomic_json(lib.state / 'config.json', config)
    return assistant_settings_view(lib, keychain=backend)


def test_assistant_connection(
    lib: Any,
    *,
    keychain: KeychainBackend | None = None,
    adapter: ProviderAdapter | None = None,
    timeout_seconds: float = 15.0,
) -> tuple[dict[str, Any], ConnectionTestResult]:
    """Run an explicit non-billable connection and model check. Never substitutes models."""
    cfg = read_assistant_config(lib.state)
    active = active_model_selection(cfg)
    backend = _resolve_keychain(lib, keychain)
    cred = resolve_provider_credential(cfg['provider'], lib.state, keychain=backend)
    if not cred.present or not cred.secret_value():
        provider_name = get_provider_info(cfg['provider']).display_name
        if cred.keychain_error:
            msg = (
                f'Could not read the saved {provider_name} API key from macOS Keychain. '
                f'{cred.keychain_error} Fallback credentials are not activated automatically '
                'while macOS Keychain cannot be read.'
            )
        else:
            detail = cred.fallback_error or ''
            extra = f' {detail}' if detail else ''
            msg = (
                f'No {provider_name} API key is configured. '
                f'Save a key in macOS Keychain or configure an environment fallback first.{extra}'
            )
        result = ConnectionTestResult(
            ok=False,
            outcome='not_configured',
            provider=cfg['provider'],
            model=active['model_id'],
            level=active['level'],
            billable=False,
            message=msg,
            checked_at=now(),
        )
        return assistant_settings_view(lib, keychain=backend, test_result=result), result

    provider_adapter = _resolve_adapter(lib, cfg['provider'], adapter)
    result = provider_adapter.test_connection(
        api_key=cred.secret_value() or '',
        model=active['model_id'],
        level=active['level'],
        timeout_seconds=timeout_seconds,
    )
    return assistant_settings_view(lib, keychain=backend, test_result=result), result


test_assistant_connection.__test__ = False  # type: ignore[attr-defined]


def require_assistant_allowed(
    lib: Any,
    *,
    keychain: KeychainBackend | None = None,
    level: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any], str]:
    """Fail-closed consent and credential gate for every billable assistant request."""
    cfg = read_assistant_config(lib.state)
    if cfg['enabled'] is not True:
        raise AssistantDisabledError(
            'The in-app AI assistant is turned off. Turn it on in AI assistant settings '
            'before sending assistant requests.'
        )
    require_paid_requests_allowed('In-app AI assistant request')
    backend = _resolve_keychain(lib, keychain)
    cred = resolve_provider_credential(cfg['provider'], lib.state, keychain=backend)

    # Coordinate with settings writes and re-verify recorded consent AFTER
    # credential lookup so turning the assistant off while Keychain waits can
    # never allow a provider request to start.
    with writer(lib.state):
        fresh_cfg = read_assistant_config(lib.state)
    if fresh_cfg['enabled'] is not True:
        raise AssistantDisabledError(
            'The in-app AI assistant is turned off. Turn it on in AI assistant settings '
            'before sending assistant requests.'
        )
    if fresh_cfg['provider'] != cfg['provider']:
        raise AssistantDisabledError(
            'The configured AI provider changed before this request started. Retry with the active provider.'
        )
    require_paid_requests_allowed('In-app AI assistant request')

    secret = cred.secret_value()
    if not cred.present or not secret:
        if cred.keychain_error:
            raise KeychainError(cred.keychain_error)
        raise ProviderAuthError(
            f'No {get_provider_info(fresh_cfg["provider"]).display_name} API key is configured. '
            'Add a key in AI assistant settings before sending assistant requests.',
            provider=fresh_cfg['provider'],
        )
    return fresh_cfg, model_selection_for_level(fresh_cfg, level=level), secret


def complete_assistant_request(
    lib: Any,
    request: CompletionRequest,
    *,
    keychain: KeychainBackend | None = None,
    adapter: ProviderAdapter | None = None,
    budget_gate: Callable[
        [dict[str, Any], dict[str, Any], CompletionRequest, Callable[[], CompletionResponse]],
        CompletionResponse,
    ]
    | None = None,
    budget: AssistantBudget | None = None,
    request_id: str | None = None,
    on_budget_event: Callable[[dict[str, Any]], None] | None = None,
    level: str | None = None,
) -> CompletionResponse:
    """Enforce recorded consent and a spend-budget reservation before one completion turn.

    By default, reserves against the separate monthly :class:`AssistantBudget`
    ledger (failing closed with ``AssistantBudgetRequiredError`` if the
    assistant budget has not been explicitly accepted, or
    ``AssistantBudgetExceededError`` if remaining room is insufficient),
    dispatches the provider turn, and settles to actual usage or retains
    uncertain holds on timeout/ambiguous network errors.
    """
    cfg, active, secret = require_assistant_allowed(lib, keychain=keychain, level=level)
    if budget_gate is not None:
        if not callable(budget_gate):
            raise AssistantBudgetRequiredError(
                'Billable AI assistant completions require a callable assistant budget reservation '
                'gate before contacting a paid provider.'
            )
        active_gate = budget_gate
    else:
        active_budget = budget if budget is not None else AssistantBudget(lib.state)
        active_gate = active_budget.make_gate(
            lib,
            request_id=request_id,
            on_event=on_budget_event,
            level=level,
        )
    provider_adapter = _resolve_adapter(lib, cfg['provider'], adapter)
    validate_fn = getattr(provider_adapter, 'validate_request', None)
    if callable(validate_fn):
        validate_fn(request)

    def _dispatch() -> CompletionResponse:
        latest_cfg = read_assistant_config(lib.state)
        if latest_cfg['enabled'] is not True:
            raise AssistantDisabledError(
                'The in-app AI assistant is turned off. Turn it on in AI assistant settings '
                'before sending assistant requests.'
            )
        if latest_cfg['provider'] != cfg['provider']:
            raise AssistantDisabledError(
                'The configured AI provider changed before this request started. Retry with the active provider.'
            )
        require_paid_requests_allowed('In-app AI assistant request')
        return provider_adapter.complete(request, api_key=secret)

    return active_gate(cfg, active, request, _dispatch)
