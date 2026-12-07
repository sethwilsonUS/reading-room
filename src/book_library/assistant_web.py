"""Local-only web routes for the optional in-app AI assistant setup, budget, and meter.

Security invariants:
- GET /settings/ai and GET /api/assistant/meter are strictly read-only: they
  never run Test connection, never send network requests, and never mutate
  Keychain, config.json, or assistant-costs.jsonl.
- Every state-changing, budget-raising, or network-capable route is POST and
  goes through the shared localhost Host, Origin/Referer, body-size, and CSRF
  checks.
- API keys are never returned in responses, error messages, or logs. Responses
  return only key presence, active source, and last four characters.
"""
from __future__ import annotations

from copy import deepcopy
from decimal import Decimal
from typing import Any

from fastapi import HTTPException, Request
from starlette.concurrency import run_in_threadpool

from .assistant.budget import (
    DEFAULT_RAISE_USD,
    AssistantBudgetConflictError,
    accept_assistant_budget,
    assistant_budget_meter,
    configure_tool_step_cap,
    format_usd_limit,
    raise_assistant_monthly_limit,
)
from .assistant.catalog import get_provider_info
from .assistant.keychain import KeychainError, key_last_four, resolve_provider_credential
from .assistant.provider import AssistantBudgetRequiredError
from .assistant.settings import (
    _resolve_keychain,
    assistant_settings_view,
    configure_assistant_model,
    delete_provider_key,
    read_assistant_config,
    save_provider_key,
    set_assistant_enabled,
    test_assistant_connection,
)
from .assistant.step_cap import parse_tool_step_cap_text
from .ui_models import (
    AssistantBudgetMeter,
    AssistantBudgetRaiseResponse,
    UiAction,
    UiError,
)

ASSISTANT_KEY_ROUTES = frozenset({'ui_ai_save_key', 'ui_ai_delete_key'})
ASSISTANT_CONFLICT_ROUTES = frozenset({'ui_ai_raise_budget'})
ASSISTANT_POST_ROUTES = frozenset({
    'ui_ai_save_key',
    'ui_ai_delete_key',
    'ui_ai_update_consent',
    'ui_ai_update_model',
    'ui_ai_test_connection',
    'ui_ai_update_budget',
    'ui_ai_raise_budget',
    'ui_ai_update_step_cap',
})


def _parse_bool_flag(raw: str, *, field_label: str) -> bool:
    cleaned = raw.strip().lower()
    if cleaned in {'true', '1', 'on', 'yes'}:
        return True
    if cleaned in {'false', '0', 'off', 'no', ''}:
        return False
    raise HTTPException(400, f'Choose true or false for {field_label}.')


_HTML_POST_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {'content': {'text/html': {'schema': {'type': 'string'}}}, 'description': 'Invalid assistant settings input'},
    403: {'content': {'text/html': {'schema': {'type': 'string'}}}, 'description': 'CSRF or origin check failed'},
    413: {'content': {'text/html': {'schema': {'type': 'string'}}}, 'description': 'Request body too large'},
    415: {'content': {'text/html': {'schema': {'type': 'string'}}}, 'description': 'Unsupported request content type'},
}
_HTML_KEY_POST_RESPONSES: dict[int | str, dict[str, Any]] = {
    **_HTML_POST_RESPONSES,
    503: {'content': {'text/html': {'schema': {'type': 'string'}}}, 'description': 'macOS Keychain unavailable or locked'},
}
_HTML_RAISE_POST_RESPONSES: dict[int | str, dict[str, Any]] = {
    **_HTML_POST_RESPONSES,
    409: {
        'content': {'text/html': {'schema': {'type': 'string'}}},
        'description': 'Assistant budget must be accepted first or the displayed month/limit is out of date',
    },
}
_API_METER_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {'model': UiError, 'description': 'Assistant budget configuration or cost ledger is invalid'},
}
_API_RAISE_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {'model': UiError, 'description': 'Invalid budget raise request'},
    403: {'model': UiError, 'description': 'CSRF or origin check failed'},
    409: {
        'model': UiError,
        'description': 'Assistant budget must be accepted first or the displayed month/limit is out of date',
    },
    413: {'model': UiError, 'description': 'Request body too large'},
    415: {'model': UiError, 'description': 'Unsupported request content type'},
}
_API_ACTION_OPENAPI: dict[str, Any] = {
    'requestBody': {
        'required': True,
        'content': {
            'application/json': {'schema': UiAction.model_json_schema()},
            'application/x-www-form-urlencoded': {
                'schema': {
                    'type': 'object',
                    'additionalProperties': {'type': 'string'},
                }
            },
        },
    }
}


def register_assistant_routes(app: Any, library: Any, page: Any, form: Any) -> None:
    """Register AI assistant settings, budget, and meter GET/POST routes before install_ui_routes."""

    def render_page(
        request: Request,
        view: dict[str, Any],
        *,
        message: str = '',
        error: str = '',
        status_code: int = 200,
    ) -> Any:
        return page(
            request,
            'ai_settings.html',
            status_code=status_code,
            title='AI assistant settings',
            nav='ai-settings',
            **view,
            message=message,
            error=error,
        )

    @app.get('/settings/ai', name='ai_settings_page')
    async def ai_settings_page(request: Request) -> Any:
        try:
            view = await run_in_threadpool(assistant_settings_view, library)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        return render_page(request, view)

    @app.get(
        '/api/assistant/meter',
        name='api_assistant_meter',
        response_model=AssistantBudgetMeter,
        responses=deepcopy(_API_METER_RESPONSES),
    )
    async def api_assistant_meter() -> dict[str, Any]:
        """Read-only on-demand plain-language meter for the separate assistant monthly budget."""
        try:
            return await run_in_threadpool(assistant_budget_meter, library)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post(
        '/api/assistant/budget/raise',
        name='api_assistant_budget_raise',
        response_model=AssistantBudgetRaiseResponse,
        openapi_extra=deepcopy(_API_ACTION_OPENAPI),
        responses=deepcopy(_API_RAISE_RESPONSES),
    )
    async def api_assistant_budget_raise(request: Request) -> dict[str, Any]:
        """Explicitly record a timestamped increase to this month's assistant budget."""
        data = await form(request)
        amount_value: Any = data['amount_usd'].strip() if 'amount_usd' in data else DEFAULT_RAISE_USD
        reason = data.get('reason', '').strip() or "Explicit user increase of this month's AI assistant limit"
        req_id = data.get('request_id', '').strip() or None
        expected_period = data.get('expected_period', '').strip() or None
        expected_limit = data.get('expected_limit_usd', '').strip() or None
        try:
            record, meter = await run_in_threadpool(
                raise_assistant_monthly_limit,
                library,
                amount_usd=amount_value,
                reason=reason,
                request_id=req_id,
                expected_period=expected_period,
                expected_limit_usd=expected_limit,
            )
        except (AssistantBudgetRequiredError, AssistantBudgetConflictError) as exc:
            raise HTTPException(409, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        notice = (
            f"Raised this month's AI assistant limit by {format_usd_limit(Decimal(record.amount_usd))} "
            f"to {format_usd_limit(Decimal(record.new_limit_usd))}."
        )
        return {
            'ok': True,
            'message': notice,
            'raise_record': record.to_dict(),
            'meter': meter,
        }

    @app.post('/settings/ai/key', name='ai_save_key', responses=deepcopy(_HTML_KEY_POST_RESPONSES))
    async def ai_save_key(request: Request) -> Any:
        data = await form(request)
        provider = data.get('provider', '').strip()
        if not provider:
            try:
                provider = (await run_in_threadpool(read_assistant_config, library.state))['provider']
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from None
        raw_key = data.get('api_key', '')
        saved_last_four = key_last_four(raw_key)
        try:
            provider_name = get_provider_info(provider).display_name
            view = await run_in_threadpool(save_provider_key, library, provider, raw_key)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        except KeychainError as exc:
            raise HTTPException(503, str(exc)) from None
        finally:
            # Drop local references promptly; never log or echo raw_key.
            raw_key = ''
            data.pop('api_key', None)
        cred = view['credential']
        last_four = cred.get('last_four') if cred.get('provider') == provider else saved_last_four
        suffix = f' (ending in {last_four})' if last_four else ''
        if view['assistant']['provider'] != provider:
            notice = (
                f'Saved your {provider_name} API key to macOS Keychain{suffix}. '
                f'Switch to {provider_name} to use it.'
            )
        elif view['assistant']['enabled']:
            notice = f'Saved your {provider_name} API key to macOS Keychain{suffix}.'
        else:
            notice = (
                f'Saved your {provider_name} API key to macOS Keychain{suffix}. '
                'The assistant is ready, and remains off until you turn it on below.'
            )
        return render_page(request, view, message=notice)

    @app.post('/settings/ai/key/delete', name='ai_delete_key', responses=deepcopy(_HTML_KEY_POST_RESPONSES))
    async def ai_delete_key(request: Request) -> Any:
        data = await form(request)
        provider = data.get('provider', '').strip()
        if not provider:
            try:
                provider = (await run_in_threadpool(read_assistant_config, library.state))['provider']
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from None
        try:
            provider_name = get_provider_info(provider).display_name
            view, removed = await run_in_threadpool(delete_provider_key, library, provider)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        except KeychainError as exc:
            raise HTTPException(503, str(exc)) from None
        cred = view['credential']
        if cred.get('provider') != provider:
            target_cred = await run_in_threadpool(
                resolve_provider_credential,
                provider,
                library.state,
                keychain=_resolve_keychain(library, None),
            )
            cred_present = target_cred.present
            active_source_label = target_cred.active_source_label
        else:
            cred_present = bool(cred['present'])
            active_source_label = cred['active_source_label']
        if not removed:
            notice = f'No saved {provider_name} API key was found in macOS Keychain.'
        elif cred_present:
            notice = (
                f'Removed the {provider_name} API key from macOS Keychain. '
                f'Fallback credentials from {active_source_label} are now active.'
            )
        else:
            notice = f'Removed the {provider_name} API key from macOS Keychain. No API key is currently active.'
        return render_page(request, view, message=notice)

    @app.post('/settings/ai/consent', name='ai_update_consent', responses=deepcopy(_HTML_POST_RESPONSES))
    async def ai_update_consent(request: Request) -> Any:
        data = await form(request)
        raw_enabled = data.get('enabled', '').strip().lower()
        if raw_enabled not in {'true', 'false'}:
            raise HTTPException(400, 'Choose whether to turn the AI assistant on or off.')
        enabled = raw_enabled == 'true'
        evidence = data.get('consent_evidence', '').strip() or (
            'Explicitly enabled in Reading Room AI assistant settings'
            if enabled
            else 'Explicitly disabled in Reading Room AI assistant settings'
        )
        expected_provider = (data.get('expected_provider') or data.get('provider') or '').strip() or None
        if enabled:
            acknowledged = _parse_bool_flag(
                data.get('consent_acknowledged', ''),
                field_label='assistant opt-in confirmation',
            )
            if not acknowledged:
                raise HTTPException(
                    400,
                    'Check the confirmation box before turning the AI assistant on.',
                )
        try:
            view = await run_in_threadpool(
                set_assistant_enabled,
                library,
                enabled,
                consent_evidence=evidence,
                expected_provider=expected_provider if enabled else None,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        notice = (
            'AI assistant enabled. Your consent has been recorded.'
            if enabled
            else 'AI assistant turned off. No assistant requests can run while it is off.'
        )
        return render_page(request, view, message=notice)

    @app.post('/settings/ai/budget', name='ai_update_budget', responses=deepcopy(_HTML_POST_RESPONSES))
    async def ai_update_budget(request: Request) -> Any:
        data = await form(request)
        monthly_arg: Any = data['monthly_usd'].strip() if 'monthly_usd' in data else None
        raw_tz = data.get('timezone', '').strip() or None
        raw_cap = data.get('tool_step_cap', '').strip()
        evidence = data.get('approval_evidence', '').strip() or (
            'Explicitly accepted AI assistant monthly budget in Reading Room settings'
        )
        parsed_cap: int | None = None
        if 'tool_step_cap' in data and raw_cap:
            try:
                parsed_cap = parse_tool_step_cap_text(raw_cap)
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from None
        try:
            meter = await run_in_threadpool(
                accept_assistant_budget,
                library,
                monthly_usd=monthly_arg,
                timezone=raw_tz,
                approval_evidence=evidence,
                tool_step_cap=parsed_cap,
            )
            view = await run_in_threadpool(assistant_settings_view, library)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        notice = (
            f"Saved AI assistant monthly budget: {format_usd_limit(Decimal(meter['base_monthly_usd']))} "
            f"per month ({meter['timezone']})."
        )
        return render_page(request, view, message=notice)

    @app.post('/settings/ai/budget/raise', name='ai_raise_budget', responses=deepcopy(_HTML_RAISE_POST_RESPONSES))
    async def ai_raise_budget(request: Request) -> Any:
        data = await form(request)
        amount_value: Any = data['amount_usd'].strip() if 'amount_usd' in data else DEFAULT_RAISE_USD
        reason = data.get('reason', '').strip() or "Explicit user increase of this month's AI assistant limit"
        req_id = data.get('request_id', '').strip() or None
        expected_period = data.get('expected_period', '').strip() or None
        expected_limit = data.get('expected_limit_usd', '').strip() or None
        try:
            record, _meter = await run_in_threadpool(
                raise_assistant_monthly_limit,
                library,
                amount_usd=amount_value,
                reason=reason,
                request_id=req_id,
                expected_period=expected_period,
                expected_limit_usd=expected_limit,
            )
            view = await run_in_threadpool(assistant_settings_view, library)
        except (AssistantBudgetRequiredError, AssistantBudgetConflictError) as exc:
            raise HTTPException(409, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        notice = (
            f"Raised this month's AI assistant limit by {format_usd_limit(Decimal(record.amount_usd))} "
            f"to {format_usd_limit(Decimal(record.new_limit_usd))}."
        )
        return render_page(request, view, message=notice)

    @app.post('/settings/ai/step-cap', name='ai_update_step_cap', responses=deepcopy(_HTML_POST_RESPONSES))
    async def ai_update_step_cap(request: Request) -> Any:
        data = await form(request)
        raw_cap = data.get('tool_step_cap', '').strip()
        try:
            parsed_cap = parse_tool_step_cap_text(raw_cap)
            await run_in_threadpool(configure_tool_step_cap, library, parsed_cap)
            view = await run_in_threadpool(assistant_settings_view, library)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        step_word = 'step' if parsed_cap == 1 else 'steps'
        notice = (
            f'Saved tool-step cap: {parsed_cap} {step_word} per question. '
            'The assistant will stop and ask before continuing beyond that limit.'
        )
        return render_page(request, view, message=notice)

    @app.post('/settings/ai/model', name='ai_update_model', responses=deepcopy(_HTML_POST_RESPONSES))
    async def ai_update_model(request: Request) -> Any:
        data = await form(request)
        provider = data.get('provider', '').strip() or None
        default_level = data.get('default_level', '').strip() or None
        use_custom = _parse_bool_flag(
            data.get('use_custom_model', ''),
            field_label='custom model option',
        )
        accept_hold = _parse_bool_flag(
            data.get('accept_conservative_hold', ''),
            field_label='conservative per-request hold confirmation',
        )
        try:
            prev_cfg = await run_in_threadpool(read_assistant_config, library.state)
            view = await run_in_threadpool(
                configure_assistant_model,
                library,
                provider=provider,
                default_level=default_level,
                use_custom_model=use_custom,
                custom_model_id=data.get('custom_model_id', ''),
                custom_pricing_mode=data.get('custom_pricing_mode', ''),
                custom_input_usd_per_million=data.get('custom_input_usd_per_million', ''),
                custom_output_usd_per_million=data.get('custom_output_usd_per_million', ''),
                accept_conservative_hold=accept_hold,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        active = view['active_model']
        next_provider = view['assistant']['provider']
        if next_provider != prev_cfg['provider']:
            provider_name = get_provider_info(next_provider).display_name
            model_desc = (
                f'custom model {active["model_id"]}'
                if active['is_custom']
                else f'{active["level_label"]} — {active["display_name"]}'
            )
            if prev_cfg['enabled'] and not view['assistant']['enabled']:
                notice = (
                    f'Switched provider to {provider_name} ({model_desc}). '
                    f'The assistant was turned off so you can review {provider_name}’s billing and '
                    'data-use terms before turning it back on.'
                )
            else:
                notice = f'Switched provider to {provider_name} ({model_desc}).'
        elif active['is_custom']:
            notice = f'Saved custom model {active["model_id"]}.'
        else:
            notice = f'Saved default level: {active["level_label"]} ({active["display_name"]}).'
        return render_page(request, view, message=notice)

    @app.post('/settings/ai/test', name='ai_test_connection', responses=deepcopy(_HTML_POST_RESPONSES))
    async def ai_test_connection(request: Request) -> Any:
        await form(request)
        try:
            view, result = await run_in_threadpool(test_assistant_connection, library)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        notice = result.message if result.ok else ''
        return render_page(request, view, message=notice)
