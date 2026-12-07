"""Thin in-house OpenAI adapter behind the shared ProviderAdapter interface.

Security and parity invariants:
- Never enables OpenAI-only tools (web search, file search, code interpreter,
  computer use) or server-side conversation state (``store=False``).
- Disables hidden SDK retries (``max_retries=0``) so future budget reservations
  correspond 1-to-1 with actual attempts.
- Never silently substitutes another model when a requested model is unavailable
  or retired.
- Never includes the API key in returned errors, logs, or connection results.
"""
from __future__ import annotations

import copy
import json
import threading
from typing import Any, Callable

import httpx

from ..storage import now
from ._http import (
    BoundedHttpResponse,
    SseEvent,
    StreamCancelledSignal,
    close_client_safely,
    infer_curated_level,
    is_confirmed_pre_connect_error,
    iter_sse_events,
    parse_retry_after_header,
    try_parse_error_json,
)
from .catalog import get_provider_info
from .keychain import redact_secret
from .provider import (
    ChatRequestCancelledError,
    CompletionRequest,
    CompletionResponse,
    ConnectionTestResult,
    FinishReason,
    ProviderAuthError,
    ProviderContextTooLongError,
    ProviderContinuationItem,
    ProviderError,
    ProviderModelUnavailableError,
    ProviderNetworkError,
    ProviderRateLimitError,
    ProviderResponseError,
    ProviderTimeoutError,
    TokenUsage,
    ToolCall,
    check_json_depth,
    loads_strict_json,
    suggest_alternative_model,
)

def _plain(value: Any) -> Any:
    if isinstance(value, dict):
        return value
    if hasattr(value, 'model_dump'):
        return value.model_dump(mode='json')
    if hasattr(value, '__dict__'):
        return vars(value)
    return value


def _error_code_and_text(exc: Exception) -> tuple[str, str]:
    body = getattr(exc, 'body', None)
    code = ''
    message = ''
    if isinstance(body, dict):
        err = body.get('error') if isinstance(body.get('error'), dict) else body
        if isinstance(err, dict):
            raw_code = err.get('code') or err.get('type') or ''
            raw_msg = err.get('message') or ''
            if isinstance(raw_code, str):
                code = raw_code.casefold()
            if isinstance(raw_msg, str):
                message = raw_msg.casefold()
    if not message:
        message = str(exc).casefold()
    return code, message


def _retry_after_seconds(exc: Exception) -> float | None:
    response = getattr(exc, 'response', None)
    return parse_retry_after_header(getattr(response, 'headers', None))


def _is_model_unavailable_error(status: int | None, code: str, text: str) -> bool:
    if code in {'model_not_found', 'model_deprecated', 'model_unavailable'}:
        return True
    if status == 404:
        return True
    if status in (400, 403) and (
        'model' in text
        and any(
            marker in text
            for marker in (
                'does not exist',
                'do not have access',
                'not found',
                'deprecated',
                'retired',
                'not available',
                'no longer supported',
            )
        )
    ):
        return True
    return False


def _is_context_length_error(status: int | None, code: str, text: str) -> bool:
    if code in {'context_length_exceeded', 'string_above_max_length'}:
        return True
    if status == 400 and any(
        marker in text
        for marker in (
            'context_length_exceeded',
            'maximum context length',
            'context window',
            'input tokens exceed',
            'too many tokens',
        )
    ):
        return True
    return False


def _default_openai_client_factory(
    api_key: str,
    base_url: str,
    timeout: float,
    *,
    transport: httpx.BaseTransport | None = None,
) -> tuple[Any, httpx.Client | None]:
    from openai import OpenAI

    http_client: httpx.Client | None = None
    if transport is not None:
        http_client = httpx.Client(
            transport=transport,
            timeout=timeout,
            follow_redirects=False,
        )
    try:
        client = OpenAI(
            api_key=api_key,
            base_url=base_url,
            max_retries=0,
            timeout=timeout,
            http_client=http_client,
        )
    except Exception:
        if http_client is not None:
            close_client_safely(http_client, label='OpenAI HTTP')
        raise
    return client, http_client


def _extract_listed_model_ids(page: Any) -> set[str]:
    ids: set[str] = set()
    data = getattr(page, 'data', None)
    items = data if isinstance(data, list) else (page if isinstance(page, list) else [])
    for item in items:
        mid = item.get('id') if isinstance(item, dict) else getattr(item, 'id', None)
        if isinstance(mid, str) and mid.strip():
            ids.add(mid.strip())
    return ids


def _extract_usage(raw_usage: Any) -> TokenUsage:
    if raw_usage is None:
        return TokenUsage(complete=False)
    usage = _plain(raw_usage)
    if not isinstance(usage, dict):
        return TokenUsage(complete=False)
    inp = usage.get('input_tokens')
    out = usage.get('output_tokens')
    if type(inp) is not int or inp < 0 or type(out) is not int or out < 0:
        return TokenUsage(complete=False)
    total = usage.get('total_tokens')
    if type(total) is not int or total < inp + out:
        total = inp + out
    cached = 0
    in_details = _plain(usage.get('input_tokens_details'))
    if isinstance(in_details, dict):
        raw_cached = in_details.get('cached_tokens', 0)
        if type(raw_cached) is int and 0 <= raw_cached <= inp:
            cached = raw_cached
    reasoning = 0
    out_details = _plain(usage.get('output_tokens_details'))
    if isinstance(out_details, dict):
        raw_reasoning = out_details.get('reasoning_tokens', 0)
        if type(raw_reasoning) is int and 0 <= raw_reasoning <= out:
            reasoning = raw_reasoning
    return TokenUsage(
        input_tokens=inp,
        output_tokens=out,
        total_tokens=total,
        cached_input_tokens=cached,
        reasoning_tokens=reasoning,
        complete=True,
    )


def _close_client_safely(client: Any, http_client: httpx.Client | None = None) -> None:
    close_client_safely(client, label='OpenAI')
    if http_client is not None:
        close_client_safely(http_client, label='OpenAI HTTP')


class OpenAIAdapter:
    """ProviderAdapter implementation for the OpenAI API."""

    provider_id: str = 'openai'

    def __init__(
        self,
        *,
        base_url: str | None = None,
        client_factory: Callable[[str, str, float], Any] | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        info = get_provider_info(self.provider_id)
        self.base_url = base_url or info.api_base_url
        self._client_factory = client_factory
        self._transport = transport

    def _open_client(self, api_key: str, timeout: float) -> tuple[Any, httpx.Client | None]:
        if self._client_factory is not None:
            return self._client_factory(api_key, self.base_url, float(timeout)), None
        return _default_openai_client_factory(
            api_key,
            self.base_url,
            float(timeout),
            transport=self._transport,
        )

    def _map_exception(
        self,
        exc: Exception,
        *,
        model: str,
        level: str = 'everyday',
        secret: str | None = None,
        billable: bool = True,
    ) -> ProviderError:
        import openai

        if isinstance(exc, ProviderError):
            return exc
        if isinstance(exc, (openai.APITimeoutError, TimeoutError, httpx.TimeoutException)):
            uncertain = bool(billable) and not is_confirmed_pre_connect_error(exc)
            return ProviderTimeoutError(
                'The request to OpenAI timed out before a complete reply arrived.',
                provider=self.provider_id,
                model=model,
                uncertain_cost=uncertain,
            )
        if isinstance(exc, (openai.APIConnectionError, httpx.TransportError, OSError)):
            uncertain = bool(billable) and not is_confirmed_pre_connect_error(exc)
            return ProviderNetworkError(
                'Could not reach OpenAI over the network. Check your internet connection and try again.',
                provider=self.provider_id,
                model=model,
                uncertain_cost=uncertain,
            )
        if isinstance(exc, openai.AuthenticationError):
            return ProviderAuthError(
                'OpenAI rejected this API key. Check that the key is active and enabled for API use.',
                provider=self.provider_id,
                model=model,
                http_status=getattr(exc, 'status_code', 401),
            )
        if isinstance(exc, openai.RateLimitError):
            return ProviderRateLimitError(
                'OpenAI rate-limited this request. Wait a moment and try again.',
                provider=self.provider_id,
                model=model,
                http_status=getattr(exc, 'status_code', 429),
                retry_after_seconds=_retry_after_seconds(exc),
            )
        status = getattr(exc, 'status_code', None)
        code, lower_text = _error_code_and_text(exc)
        if _is_model_unavailable_error(status, code, lower_text):
            alt_level, alt_model_id, alt_label = suggest_alternative_model(self.provider_id, level, model)
            offer = (
                f' You can switch to the {alt_label} level ({alt_model_id}) in AI assistant settings.'
                if alt_label and alt_model_id
                else ''
            )
            return ProviderModelUnavailableError(
                f'The selected OpenAI model ({model}) is unavailable or retired on this account. '
                f'Reading Room did not substitute another model.{offer}',
                provider=self.provider_id,
                model=model,
                http_status=status if isinstance(status, int) else 404,
                suggested_level=alt_level,
                suggested_model_id=alt_model_id,
                suggested_model_label=alt_label,
            )
        if isinstance(exc, openai.PermissionDeniedError) or status == 403:
            return ProviderAuthError(
                'OpenAI denied access for this API key. Check your OpenAI project permissions and API billing status.',
                provider=self.provider_id,
                model=model,
                http_status=403,
            )
        if _is_context_length_error(status, code, lower_text):
            return ProviderContextTooLongError(
                'This request exceeded the selected OpenAI model’s context limit. Shorten the message or start a new chat.',
                provider=self.provider_id,
                model=model,
                http_status=status if isinstance(status, int) else 400,
            )
        if isinstance(exc, json.JSONDecodeError):
            return ProviderResponseError(
                'OpenAI returned an unreadable response payload.',
                provider=self.provider_id,
                model=model,
            )
        if isinstance(exc, openai.APIStatusError):
            safe_status = status if isinstance(status, int) else None
            if safe_status in (408, 504):
                return ProviderTimeoutError(
                    'The request to OpenAI timed out before a complete reply arrived.',
                    provider=self.provider_id,
                    model=model,
                    http_status=safe_status,
                    uncertain_cost=bool(billable),
                )
            msg = redact_secret(
                f'OpenAI returned an unexpected error (HTTP {safe_status}).'
                if safe_status is not None
                else 'OpenAI returned an unexpected error.',
                secret,
            )
            return ProviderError(
                msg,
                provider=self.provider_id,
                model=model,
                retryable=bool(safe_status and safe_status >= 500),
                http_status=safe_status,
            )
        return ProviderError(
            redact_secret(f'OpenAI request failed ({type(exc).__name__}).', secret),
            provider=self.provider_id,
            model=model,
        )

    def test_connection(
        self,
        *,
        api_key: str,
        model: str,
        level: str = 'everyday',
        timeout_seconds: float = 15.0,
    ) -> ConnectionTestResult:
        """Non-billable connection and model-availability check via GET /v1/models."""
        checked_at = now()
        client, http_client = self._open_client(api_key, float(timeout_seconds))
        try:
            try:
                page = client.models.list(timeout=timeout_seconds)
            except Exception as exc:
                mapped = self._map_exception(
                    exc, model=model, level=level, secret=api_key, billable=False
                )
                if isinstance(mapped, ProviderAuthError):
                    return ConnectionTestResult(
                        ok=False,
                        outcome='key_rejected',
                        provider=self.provider_id,
                        model=model,
                        level=level,
                        billable=False,
                        message=mapped.user_message,
                        checked_at=checked_at,
                    )
                if isinstance(mapped, ProviderRateLimitError):
                    return ConnectionTestResult(
                        ok=False,
                        outcome='rate_limited',
                        provider=self.provider_id,
                        model=model,
                        level=level,
                        billable=False,
                        message=mapped.user_message,
                        checked_at=checked_at,
                    )
                if isinstance(mapped, ProviderTimeoutError):
                    return ConnectionTestResult(
                        ok=False,
                        outcome='timeout',
                        provider=self.provider_id,
                        model=model,
                        level=level,
                        billable=False,
                        message='Timed out while reaching OpenAI. Check your internet connection and try again.',
                        checked_at=checked_at,
                    )
                if isinstance(mapped, ProviderNetworkError):
                    return ConnectionTestResult(
                        ok=False,
                        outcome='network_unavailable',
                        provider=self.provider_id,
                        model=model,
                        level=level,
                        billable=False,
                        message=mapped.user_message,
                        checked_at=checked_at,
                    )
                return ConnectionTestResult(
                    ok=False,
                    outcome='provider_error',
                    provider=self.provider_id,
                    model=model,
                    level=level,
                    billable=False,
                    message=mapped.user_message,
                    checked_at=checked_at,
                )

            listed_ids = _extract_listed_model_ids(page)
            if model in listed_ids:
                return ConnectionTestResult(
                    ok=True,
                    outcome='ok',
                    provider=self.provider_id,
                    model=model,
                    level=level,
                    billable=False,
                    message=(
                        f'Connection verified (non-billable model check). '
                        f'Your OpenAI key is valid and {model} is available on this account.'
                    ),
                    checked_at=checked_at,
                )

            # Some accounts expose model aliases via direct GET /v1/models/{id}
            # even when omitted from the first page of /v1/models. Still non-billable.
            retrieve_fn = getattr(client.models, 'retrieve', None)
            if callable(retrieve_fn):
                try:
                    retrieved = retrieve_fn(model, timeout=timeout_seconds)
                    retrieved_id = (
                        retrieved.get('id')
                        if isinstance(retrieved, dict)
                        else getattr(retrieved, 'id', None)
                    )
                    if isinstance(retrieved_id, str) and retrieved_id.strip():
                        return ConnectionTestResult(
                            ok=True,
                            outcome='ok',
                            provider=self.provider_id,
                            model=model,
                            level=level,
                            billable=False,
                            message=(
                                f'Connection verified (non-billable model check). '
                                f'Your OpenAI key is valid and {model} is available on this account.'
                            ),
                            checked_at=checked_at,
                        )
                except Exception as exc:
                    mapped = self._map_exception(
                        exc, model=model, level=level, secret=api_key, billable=False
                    )
                    # models.list() already succeeded with this key, so a 403 on
                    # models.retrieve(model) indicates per-model access denial rather
                    # than an invalid API key.
                    if isinstance(mapped, ProviderAuthError) and mapped.http_status == 403:
                        pass
                    elif isinstance(mapped, ProviderAuthError):
                        return ConnectionTestResult(
                            ok=False,
                            outcome='key_rejected',
                            provider=self.provider_id,
                            model=model,
                            level=level,
                            billable=False,
                            message=mapped.user_message,
                            checked_at=checked_at,
                        )
                    elif isinstance(mapped, ProviderRateLimitError):
                        return ConnectionTestResult(
                            ok=False,
                            outcome='rate_limited',
                            provider=self.provider_id,
                            model=model,
                            level=level,
                            billable=False,
                            message=mapped.user_message,
                            checked_at=checked_at,
                        )
                    elif isinstance(mapped, ProviderTimeoutError):
                        return ConnectionTestResult(
                            ok=False,
                            outcome='timeout',
                            provider=self.provider_id,
                            model=model,
                            level=level,
                            billable=False,
                            message='Timed out while checking model availability with OpenAI. Check your internet connection and try again.',
                            checked_at=checked_at,
                        )
                    elif isinstance(mapped, ProviderNetworkError):
                        return ConnectionTestResult(
                            ok=False,
                            outcome='network_unavailable',
                            provider=self.provider_id,
                            model=model,
                            level=level,
                            billable=False,
                            message=mapped.user_message,
                            checked_at=checked_at,
                        )
                    elif not isinstance(mapped, ProviderModelUnavailableError):
                        return ConnectionTestResult(
                            ok=False,
                            outcome='provider_error',
                            provider=self.provider_id,
                            model=model,
                            level=level,
                            billable=False,
                            message=mapped.user_message,
                            checked_at=checked_at,
                        )

            alt_level, alt_model_id, alt_label = suggest_alternative_model(self.provider_id, level, model)
            if alt_model_id and alt_label:
                in_list_note = (
                    f'{alt_label} ({alt_model_id}) is available on this account'
                    if alt_model_id in listed_ids
                    else f'You can try switching to {alt_label} ({alt_model_id})'
                )
                suggestion_text = f' {in_list_note} using the button below.'
            else:
                suggestion_text = ''
            return ConnectionTestResult(
                ok=False,
                outcome='model_unavailable',
                provider=self.provider_id,
                model=model,
                level=level,
                billable=False,
                message=(
                    f'Your OpenAI key was accepted, but the selected model ({model}) is not available on this account '
                    f'(it may be retired or require different model access). '
                    f'Reading Room did not switch models automatically.{suggestion_text}'
                ),
                suggested_level=alt_level,
                suggested_model_id=alt_model_id,
                suggested_model_label=alt_label,
                checked_at=checked_at,
            )
        finally:
            _close_client_safely(client, http_client)

    def _build_responses_payload(self, request: CompletionRequest) -> dict[str, Any]:
        instructions_parts: list[str] = []
        if request.system_prompt and request.system_prompt.strip():
            instructions_parts.append(request.system_prompt.strip())
        input_items: list[dict[str, Any]] = []
        for msg in request.messages:
            if msg.role == 'system':
                if msg.content.strip():
                    instructions_parts.append(msg.content.strip())
            elif msg.role == 'user':
                input_items.append({'role': 'user', 'content': msg.content})
            elif msg.role == 'assistant':
                own_continuations = [
                    cont for cont in msg.continuation_items if cont.provider == self.provider_id
                ]
                leading = [c for c in own_continuations if c.after_tool_call_id is None]
                after_map: dict[str, list[ProviderContinuationItem]] = {}
                for cont in own_continuations:
                    if cont.after_tool_call_id is not None:
                        after_map.setdefault(cont.after_tool_call_id, []).append(cont)
                for cont in leading:
                    input_items.append(copy.deepcopy(cont.payload))
                if msg.content:
                    input_items.append({'role': 'assistant', 'content': msg.content})
                emitted_after_ids: set[str] = set()
                for tc in msg.tool_calls:
                    args_str = tc.raw_arguments or json.dumps(tc.arguments, ensure_ascii=False)
                    input_items.append({
                        'type': 'function_call',
                        'call_id': tc.id,
                        'name': tc.name,
                        'arguments': args_str,
                    })
                    if tc.id in after_map:
                        emitted_after_ids.add(tc.id)
                        for cont in after_map[tc.id]:
                            input_items.append(copy.deepcopy(cont.payload))
                for call_id, items in after_map.items():
                    if call_id not in emitted_after_ids:
                        for cont in items:
                            input_items.append(copy.deepcopy(cont.payload))
            elif msg.role == 'tool':
                input_items.append({
                    'type': 'function_call_output',
                    'call_id': msg.tool_call_id,
                    'output': msg.content,
                })
        if not input_items:
            raise ValueError('Completion request must include at least one non-system message.')

        # Provider-only features (hosted search, file stores, computer use,
        # server-side stored threads) stay explicitly off. Request encrypted
        # reasoning content so stateless (store=False) multi-turn tool loops
        # can replay reasoning items faithfully.
        payload: dict[str, Any] = {
            'model': request.model,
            'input': input_items,
            'store': False,
            'include': ['reasoning.encrypted_content'],
            'truncation': 'disabled',
            'max_output_tokens': request.max_output_tokens,
        }
        if instructions_parts:
            payload['instructions'] = '\n\n'.join(instructions_parts)
        if request.temperature is not None:
            payload['temperature'] = float(request.temperature)
        if request.tools:
            payload['tools'] = [
                {
                    'type': 'function',
                    'name': tool.name,
                    'description': tool.description,
                    'parameters': tool.parameters,
                    'strict': False,
                }
                for tool in request.tools
            ]
        if request.structured_output is not None:
            so = request.structured_output
            fmt: dict[str, Any] = {
                'type': 'json_schema',
                'name': so.name,
                'strict': True,
                'schema': so.schema,
            }
            if so.description:
                fmt['description'] = so.description
            payload['text'] = {'format': fmt}
        return payload

    def validate_request(self, request: CompletionRequest) -> None:
        """Validate locally that ``request`` can be serialized for OpenAI without network calls."""
        self._build_responses_payload(request)

    def complete(
        self,
        request: CompletionRequest,
        *,
        api_key: str,
    ) -> CompletionResponse:
        """Execute one cross-provider chat/tool/structured turn against OpenAI Responses API."""
        payload = self._build_responses_payload(request)
        client, http_client = self._open_client(api_key, float(request.timeout_seconds))
        info = get_provider_info(self.provider_id)
        inferred_level = infer_curated_level(info, request.model)
        try:
            try:
                raw_response = client.responses.create(**payload)
            except Exception as exc:
                raise self._map_exception(
                    exc,
                    model=request.model,
                    level=inferred_level,
                    secret=api_key,
                    billable=True,
                ) from None
        finally:
            _close_client_safely(client, http_client)

        data = _plain(raw_response)
        if not isinstance(data, dict):
            raise ProviderResponseError(
                'OpenAI returned an unreadable response payload.',
                provider=self.provider_id,
                model=request.model,
                usage=None,
                uncertain_cost=True,
            )

        # Extract usage and reported model before inspecting status or parsing
        # output items so malformed tool/structured replies never lose paid
        # token accounting (or uncertain-cost retention when usage is absent).
        reported_model = (
            data.get('model')
            if isinstance(data.get('model'), str) and data.get('model').strip()
            else request.model
        )
        usage = _extract_usage(data.get('usage'))

        if data.get('status') == 'failed':
            err_obj = data.get('error') if isinstance(data.get('error'), dict) else {}
            err_code = str(err_obj.get('code') or '').casefold()
            err_msg = str(err_obj.get('message') or '').casefold()
            if _is_model_unavailable_error(404 if 'model' in err_code else None, err_code, err_msg):
                alt_level, alt_model_id, alt_label = suggest_alternative_model(
                    self.provider_id, inferred_level, request.model
                )
                raise ProviderModelUnavailableError(
                    f'The selected OpenAI model ({request.model}) is unavailable or retired on this account. '
                    'Reading Room did not substitute another model.',
                    provider=self.provider_id,
                    model=request.model,
                    suggested_level=alt_level,
                    suggested_model_id=alt_model_id,
                    suggested_model_label=alt_label,
                )
            if _is_context_length_error(400, err_code, err_msg):
                raise ProviderContextTooLongError(
                    'This request exceeded the selected OpenAI model’s context limit. Shorten the message or start a new chat.',
                    provider=self.provider_id,
                    model=request.model,
                    http_status=400,
                )
            if err_code == 'rate_limit_exceeded':
                raise ProviderRateLimitError(
                    'OpenAI rate-limited this request. Wait a moment and try again.',
                    provider=self.provider_id,
                    model=request.model,
                )
            raise ProviderError(
                'OpenAI reported that this request failed before completing.',
                provider=self.provider_id,
                model=request.model,
                usage=usage if usage.complete else None,
                uncertain_cost=not usage.complete,
            )

        status = data.get('status')
        response_is_incomplete = status == 'incomplete'
        incomplete = data.get('incomplete_details') if isinstance(data.get('incomplete_details'), dict) else {}
        incomplete_reason = incomplete.get('reason')

        output_items = data.get('output')
        if not isinstance(output_items, list):
            output_items = []

        text_parts: list[str] = []
        refusal_parts: list[str] = []
        saw_refusal = False
        tool_calls: list[ToolCall] = []
        continuation_items: list[ProviderContinuationItem] = []
        last_tool_call_id: str | None = None
        saw_incomplete_tool_call = False
        for item in output_items:
            if not isinstance(item, dict):
                continue
            item_type = item.get('type')
            if item_type == 'reasoning':
                if response_is_incomplete or item.get('status') in {'incomplete', 'in_progress', 'failed'}:
                    continue
                encrypted = item.get('encrypted_content')
                if isinstance(encrypted, str) and encrypted.strip():
                    try:
                        check_json_depth(item)
                        continuation_items.append(
                            ProviderContinuationItem(
                                provider=self.provider_id,
                                payload=item,
                                after_tool_call_id=last_tool_call_id,
                            )
                        )
                    except ValueError as exc:
                        raise ProviderResponseError(
                            'OpenAI returned an overly nested or malformed reasoning item.',
                            provider=self.provider_id,
                            model=request.model,
                            usage=usage,
                        ) from exc
            elif item_type == 'message':
                content_list = item.get('content')
                if isinstance(content_list, list):
                    for part in content_list:
                        if not isinstance(part, dict):
                            continue
                        part_type = part.get('type')
                        if part_type == 'output_text':
                            chunk = part.get('text')
                            if isinstance(chunk, str):
                                text_parts.append(chunk)
                        elif part_type == 'refusal':
                            saw_refusal = True
                            refusal_chunk = part.get('refusal')
                            if not isinstance(refusal_chunk, str):
                                refusal_chunk = part.get('text')
                            if isinstance(refusal_chunk, str) and refusal_chunk.strip():
                                refusal_parts.append(refusal_chunk.strip())
            elif item_type == 'function_call':
                item_status = item.get('status')
                if response_is_incomplete or item_status in {'incomplete', 'in_progress', 'failed'}:
                    saw_incomplete_tool_call = True
                    continue
                call_id = item.get('call_id') or item.get('id')
                name = item.get('name')
                raw_args = item.get('arguments')
                if not isinstance(call_id, str) or not call_id.strip() or not isinstance(name, str):
                    raise ProviderResponseError(
                        'OpenAI returned a malformed tool call.',
                        provider=self.provider_id,
                        model=request.model,
                        usage=usage,
                    )
                if isinstance(raw_args, dict):
                    parsed_args = raw_args
                    raw_args_str = json.dumps(raw_args, ensure_ascii=False)
                elif isinstance(raw_args, str):
                    raw_args_str = raw_args
                    if not raw_args.strip():
                        raise ProviderResponseError(
                            f'OpenAI returned incomplete or empty arguments for tool {name}.',
                            provider=self.provider_id,
                            model=request.model,
                            usage=usage,
                        )
                    try:
                        parsed_args = loads_strict_json(raw_args)
                    except ValueError as exc:
                        raise ProviderResponseError(
                            f'OpenAI returned invalid JSON arguments for tool {name}.',
                            provider=self.provider_id,
                            model=request.model,
                            usage=usage,
                        ) from exc
                else:
                    raise ProviderResponseError(
                        f'OpenAI returned missing arguments for tool {name}.',
                        provider=self.provider_id,
                        model=request.model,
                        usage=usage,
                    )
                if not isinstance(parsed_args, dict):
                    raise ProviderResponseError(
                        f'OpenAI returned non-object arguments for tool {name}.',
                        provider=self.provider_id,
                        model=request.model,
                        usage=usage,
                    )
                try:
                    tool_calls.append(
                        ToolCall(
                            id=call_id,
                            name=name,
                            arguments=parsed_args,
                            raw_arguments=raw_args_str,
                        )
                    )
                    last_tool_call_id = call_id
                except ValueError as exc:
                    raise ProviderResponseError(
                        f'OpenAI returned an invalid tool call ({exc}).',
                        provider=self.provider_id,
                        model=request.model,
                        usage=usage,
                    ) from exc

        text = '\n'.join(text_parts)
        refusal_text = '\n'.join(refusal_parts).strip() or (
            'The provider declined to fulfill this request.' if saw_refusal else None
        )
        if not text and refusal_text is None and isinstance(data.get('output_text'), str):
            text = data['output_text']

        finish_reason: FinishReason
        if response_is_incomplete:
            # Never expose truncated tool calls or truncated reasoning continuation state.
            tool_calls = []
            continuation_items = []
            if incomplete_reason == 'max_output_tokens':
                finish_reason = 'length'
            elif incomplete_reason == 'content_filter':
                finish_reason = 'content_filter'
            else:
                finish_reason = 'unknown'
        elif saw_incomplete_tool_call:
            tool_calls = []
            continuation_items = []
            if incomplete_reason == 'max_output_tokens':
                finish_reason = 'length'
            elif incomplete_reason == 'content_filter':
                finish_reason = 'content_filter'
            else:
                finish_reason = 'unknown'
        elif tool_calls:
            finish_reason = 'tool_calls'
        elif refusal_text is not None and not text.strip():
            finish_reason = 'refusal'
        elif status == 'completed':
            finish_reason = 'stop'
        else:
            finish_reason = 'unknown'

        structured_data: Any = None
        if request.structured_output is not None and finish_reason not in (
            'tool_calls',
            'refusal',
            'length',
            'content_filter',
        ):
            if not text.strip():
                raise ProviderResponseError(
                    'OpenAI returned an empty structured response.',
                    provider=self.provider_id,
                    model=request.model,
                    usage=usage,
                )
            try:
                structured_data = loads_strict_json(text)
            except ValueError as exc:
                raise ProviderResponseError(
                    'OpenAI returned malformed JSON for the requested structured output.',
                    provider=self.provider_id,
                    model=request.model,
                    usage=usage,
                ) from exc
            if not isinstance(structured_data, dict):
                raise ProviderResponseError(
                    'OpenAI structured output must be a JSON object.',
                    provider=self.provider_id,
                    model=request.model,
                    usage=usage,
                )

        return CompletionResponse(
            provider=self.provider_id,
            model=reported_model,
            requested_model=request.model,
            text=text,
            refusal=refusal_text,
            tool_calls=tuple(tool_calls),
            continuation_items=tuple(continuation_items),
            structured_data=structured_data,
            finish_reason=finish_reason,
            usage=usage,
        )

    def _map_stream_http_error(
        self,
        response: BoundedHttpResponse,
        *,
        model: str,
        level: str,
        secret: str | None = None,
    ) -> ProviderError:
        status = response.status_code
        body = try_parse_error_json(response)
        err = body.get('error') if isinstance(body, dict) and isinstance(body.get('error'), dict) else (body or {})
        code = str(err.get('code') or err.get('type') or '').casefold() if isinstance(err, dict) else ''
        msg = str(err.get('message') or '').casefold() if isinstance(err, dict) else ''
        if status == 401:
            return ProviderAuthError(
                'OpenAI rejected this API key. Check that the key is active and enabled for API use.',
                provider=self.provider_id,
                model=model,
                http_status=401,
            )
        if status == 403:
            return ProviderAuthError(
                'OpenAI denied access for this API key. Check your OpenAI project permissions and API billing status.',
                provider=self.provider_id,
                model=model,
                http_status=403,
            )
        if status == 429:
            return ProviderRateLimitError(
                'OpenAI rate-limited this request. Wait a moment and try again.',
                provider=self.provider_id,
                model=model,
                http_status=429,
                retry_after_seconds=parse_retry_after_header(response.headers),
            )
        if _is_model_unavailable_error(status, code, msg):
            alt_level, alt_model_id, alt_label = suggest_alternative_model(self.provider_id, level, model)
            offer = (
                f' You can switch to the {alt_label} level ({alt_model_id}) in AI assistant settings.'
                if alt_label and alt_model_id
                else ''
            )
            return ProviderModelUnavailableError(
                f'The selected OpenAI model ({model}) is unavailable or retired on this account. '
                f'Reading Room did not substitute another model.{offer}',
                provider=self.provider_id,
                model=model,
                http_status=status,
                suggested_level=alt_level,
                suggested_model_id=alt_model_id,
                suggested_model_label=alt_label,
            )
        if _is_context_length_error(status, code, msg):
            return ProviderContextTooLongError(
                'This request exceeded the selected OpenAI model’s context limit. Shorten the message or start a new chat.',
                provider=self.provider_id,
                model=model,
                http_status=status,
            )
        if status in (408, 504):
            return ProviderTimeoutError(
                'The request to OpenAI timed out before a complete reply arrived.',
                provider=self.provider_id,
                model=model,
                http_status=status,
                uncertain_cost=True,
            )
        summary = redact_secret(str(err.get('message') or '') if isinstance(err, dict) else '', secret)[:240]
        return ProviderError(
            f'OpenAI returned an error (HTTP {status}). {summary}'.strip(),
            provider=self.provider_id,
            model=model,
            retryable=status >= 500,
            http_status=status,
            uncertain_cost=status >= 500,
        )

    def stream_complete(
        self,
        request: CompletionRequest,
        *,
        api_key: str,
        on_delta: Callable[[str], None],
        cancel_event: threading.Event | None = None,
        register_close_hook: Callable[[Callable[[], None]], None] | None = None,
    ) -> CompletionResponse:
        """Stream one plain-conversation turn via OpenAI Responses SSE."""
        if request.tools or request.structured_output is not None:
            return self.complete(request, api_key=api_key)
        payload = self._build_responses_payload(request)
        payload['stream'] = True
        info = get_provider_info(self.provider_id)
        inferred_level = infer_curated_level(info, request.model)
        http_client = httpx.Client(
            base_url=self.base_url.rstrip('/'),
            timeout=httpx.Timeout(float(request.timeout_seconds), connect=min(10.0, float(request.timeout_seconds))),
            transport=self._transport,
            follow_redirects=False,
        )
        headers = {
            'Authorization': f'Bearer {api_key}',
            'Content-Type': 'application/json',
            'Accept': 'text/event-stream',
        }
        text_parts: list[str] = []
        refusal_parts: list[str] = []
        reported_model = request.model
        final_response_obj: dict[str, Any] | None = None
        try:
            try:
                for item in iter_sse_events(
                    http_client,
                    'POST',
                    '/responses',
                    headers=headers,
                    json_body=payload,
                    cancel_event=cancel_event,
                    register_close_hook=register_close_hook,
                    provider_id=self.provider_id,
                    provider_label='OpenAI',
                    model=request.model,
                ):
                    if isinstance(item, BoundedHttpResponse):
                        raise self._map_stream_http_error(
                            item,
                            model=request.model,
                            level=inferred_level,
                            secret=api_key,
                        )
                    if not isinstance(item, SseEvent):
                        continue
                    raw_data = item.data.strip()
                    if not raw_data or raw_data == '[DONE]':
                        continue
                    try:
                        obj = loads_strict_json(raw_data)
                    except ValueError as exc:
                        raise ProviderResponseError(
                            'OpenAI returned an unreadable streaming event.',
                            provider=self.provider_id,
                            model=request.model,
                            usage=None,
                            uncertain_cost=True,
                        ) from exc
                    if not isinstance(obj, dict):
                        continue
                    ev_type = str(obj.get('type') or item.event or '')
                    if ev_type == 'response.output_text.delta':
                        delta = obj.get('delta')
                        if isinstance(delta, str) and delta:
                            text_parts.append(delta)
                            on_delta(delta)
                    elif ev_type == 'response.refusal.delta':
                        delta = obj.get('delta')
                        if isinstance(delta, str) and delta:
                            refusal_parts.append(delta)
                    elif ev_type in ('response.created', 'response.in_progress'):
                        resp_obj = obj.get('response')
                        if isinstance(resp_obj, dict) and isinstance(resp_obj.get('model'), str) and resp_obj['model'].strip():
                            reported_model = resp_obj['model'].strip()
                    elif ev_type in ('response.completed', 'response.incomplete'):
                        resp_obj = obj.get('response')
                        if isinstance(resp_obj, dict):
                            final_response_obj = resp_obj
                            if isinstance(resp_obj.get('model'), str) and resp_obj['model'].strip():
                                reported_model = resp_obj['model'].strip()
                    elif ev_type in ('response.failed', 'error'):
                        resp_obj = obj.get('response') if isinstance(obj.get('response'), dict) else {}
                        err_obj = (
                            resp_obj.get('error')
                            if isinstance(resp_obj.get('error'), dict)
                            else (obj.get('error') if isinstance(obj.get('error'), dict) else obj)
                        )
                        usage_err = (
                            _extract_usage(resp_obj.get('usage'))
                            if resp_obj and resp_obj.get('usage') is not None
                            else None
                        )
                        err_code = str(err_obj.get('code') or '').casefold() if isinstance(err_obj, dict) else ''
                        err_msg = str(err_obj.get('message') or '').casefold() if isinstance(err_obj, dict) else ''
                        if _is_model_unavailable_error(404 if 'model' in err_code else None, err_code, err_msg):
                            alt_level, alt_model_id, alt_label = suggest_alternative_model(
                                self.provider_id, inferred_level, request.model
                            )
                            raise ProviderModelUnavailableError(
                                f'The selected OpenAI model ({request.model}) is unavailable or retired on this account. '
                                'Reading Room did not substitute another model.',
                                provider=self.provider_id,
                                model=request.model,
                                suggested_level=alt_level,
                                suggested_model_id=alt_model_id,
                                suggested_model_label=alt_label,
                            )
                        if _is_context_length_error(400, err_code, err_msg):
                            raise ProviderContextTooLongError(
                                'This request exceeded the selected OpenAI model’s context limit. Shorten the message or start a new chat.',
                                provider=self.provider_id,
                                model=request.model,
                                http_status=400,
                            )
                        if err_code == 'rate_limit_exceeded':
                            raise ProviderRateLimitError(
                                'OpenAI rate-limited this request. Wait a moment and try again.',
                                provider=self.provider_id,
                                model=request.model,
                            )
                        raise ProviderError(
                            'OpenAI reported that this streaming request failed before completing.',
                            provider=self.provider_id,
                            model=request.model,
                            usage=usage_err if usage_err is not None and usage_err.complete else None,
                            uncertain_cost=not (usage_err is not None and usage_err.complete),
                        )
            except StreamCancelledSignal:
                usage_cancel = (
                    _extract_usage(final_response_obj.get('usage'))
                    if isinstance(final_response_obj, dict) and final_response_obj.get('usage') is not None
                    else None
                )
                raise ChatRequestCancelledError(
                    'Stopped while streaming from OpenAI.',
                    dispatched=True,
                    partial_text=''.join(text_parts),
                    usage=usage_cancel if usage_cancel is not None and usage_cancel.complete else None,
                    reported_model=reported_model,
                ) from None
            except ProviderError:
                raise
            except Exception as exc:
                raise self._map_exception(
                    exc,
                    model=request.model,
                    level=inferred_level,
                    secret=api_key,
                    billable=True,
                ) from None
        finally:
            close_client_safely(http_client, label='OpenAI stream HTTP')

        if final_response_obj is None:
            raise ProviderResponseError(
                'OpenAI stream ended before returning completion details.',
                provider=self.provider_id,
                model=request.model,
                usage=None,
                uncertain_cost=True,
            )

        usage = _extract_usage(final_response_obj.get('usage'))
        status = final_response_obj.get('status')
        incomplete = (
            final_response_obj.get('incomplete_details')
            if isinstance(final_response_obj.get('incomplete_details'), dict)
            else {}
        )
        incomplete_reason = incomplete.get('reason')
        text = ''.join(text_parts)
        if not text and isinstance(final_response_obj.get('output'), list):
            fallback_parts: list[str] = []
            for out_item in final_response_obj['output']:
                if isinstance(out_item, dict) and out_item.get('type') == 'message':
                    for part in out_item.get('content') or []:
                        if isinstance(part, dict) and part.get('type') == 'output_text' and isinstance(part.get('text'), str):
                            fallback_parts.append(part['text'])
            text = '\n'.join(fallback_parts)
        refusal_text = ''.join(refusal_parts).strip() or None
        finish_reason: FinishReason
        if status == 'incomplete':
            if incomplete_reason == 'max_output_tokens':
                finish_reason = 'length'
            elif incomplete_reason == 'content_filter':
                finish_reason = 'content_filter'
            else:
                finish_reason = 'unknown'
        elif refusal_text is not None and not text.strip():
            finish_reason = 'refusal'
        elif status == 'completed':
            finish_reason = 'stop'
        else:
            finish_reason = 'unknown'

        return CompletionResponse(
            provider=self.provider_id,
            model=reported_model,
            requested_model=request.model,
            text=text,
            refusal=refusal_text,
            tool_calls=(),
            continuation_items=(),
            structured_data=None,
            finish_reason=finish_reason,
            usage=usage,
        )
