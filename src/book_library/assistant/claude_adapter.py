"""Thin in-house Anthropic Claude adapter behind the shared ProviderAdapter interface.

Uses the existing ``httpx`` client directly (no provider SDK required).

Security and parity invariants:
- Never enables Claude-only server tools (web search, web fetch, code execution,
  computer use, text editor, bash, or remote MCP servers).
- Disables automatic retries and HTTP redirects so budget reservations match
  actual attempts 1-to-1 and ``x-api-key`` is never forwarded across hosts.
- Never silently substitutes another model when a requested model is unavailable
  or retired.
- Never includes the API key in returned errors, URLs, logs, or connection results.
"""
from __future__ import annotations

import copy
from datetime import date
import json
import threading
from typing import Any, Callable
from urllib.parse import quote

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
    map_connection_error_result,
    parse_json_response_object,
    parse_retry_after_header,
    send_bounded_request,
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

ANTHROPIC_API_VERSION = '2026-10-21'
_TEMPERATURE_REMOVED_API_VERSION = date(2026, 10, 21)


def _rejects_temperature(api_version: str, model: str) -> bool:
    """Return True when the Anthropic API version or Claude model rejects ``temperature``."""
    cleaned_version = api_version.strip()
    try:
        if date.fromisoformat(cleaned_version) >= _TEMPERATURE_REMOVED_API_VERSION:
            return True
    except ValueError:
        if cleaned_version == ANTHROPIC_API_VERSION:
            return True
    lower_model = model.strip().lower()
    if lower_model.startswith(('claude-sonnet-5-5', 'claude-opus-5-5')):
        return True
    return False


def _extract_error_fields(response: BoundedHttpResponse | httpx.Response) -> tuple[str, str]:
    parsed = try_parse_error_json(response)
    if isinstance(parsed, dict):
        err = parsed.get('error') if isinstance(parsed.get('error'), dict) else parsed
        if isinstance(err, dict):
            raw_type = err.get('type') or ''
            raw_msg = err.get('message') or ''
            err_type = raw_type.casefold() if isinstance(raw_type, str) else ''
            err_msg = raw_msg.casefold() if isinstance(raw_msg, str) else ''
            return err_type, err_msg
    return '', ''


def _is_model_unavailable(status: int, err_type: str, err_msg: str) -> bool:
    if status == 404 or err_type == 'not_found_error':
        return True
    if (status in (400, 403) or err_type in {'invalid_request_error', 'permission_error'}) and (
        'model' in err_msg
        and any(
            marker in err_msg
            for marker in (
                'not found',
                'not available',
                'does not exist',
                'deprecated',
                'retired',
                'no longer supported',
                'do not have access',
                'no access',
            )
        )
    ):
        return True
    return False


def _is_context_too_long(status: int, err_type: str, err_msg: str) -> bool:
    if status == 413 or err_type == 'request_too_large':
        return True
    if (status == 400 or err_type == 'invalid_request_error') and any(
        marker in err_msg
        for marker in (
            'prompt is too long',
            'exceed context limit',
            'maximum context length',
            'context window',
            'too many tokens',
            'input length and max_tokens exceed',
            'exceeds the maximum',
        )
    ):
        return True
    return False


def _extract_listed_model_ids(payload: dict[str, Any]) -> set[str]:
    ids: set[str] = set()
    items = payload.get('data')
    if not isinstance(items, list):
        return ids
    for item in items:
        if isinstance(item, dict):
            mid = item.get('id')
            if isinstance(mid, str) and mid.strip():
                ids.add(mid.strip())
    return ids


def _extract_usage(raw_usage: Any) -> TokenUsage:
    if not isinstance(raw_usage, dict):
        return TokenUsage(complete=False)
    inp = raw_usage.get('input_tokens')
    out = raw_usage.get('output_tokens')
    if type(inp) is not int or inp < 0 or type(out) is not int or out < 0:
        return TokenUsage(complete=False)
    raw_cache_read = raw_usage.get('cache_read_input_tokens', 0)
    raw_cache_create = raw_usage.get('cache_creation_input_tokens', 0)
    if raw_cache_read is None:
        raw_cache_read = 0
    if raw_cache_create is None:
        raw_cache_create = 0
    if type(raw_cache_read) is not int or raw_cache_read < 0:
        return TokenUsage(complete=False)
    if type(raw_cache_create) is not int or raw_cache_create < 0:
        return TokenUsage(complete=False)
    complete = True
    cache_creation_detail = raw_usage.get('cache_creation')
    if cache_creation_detail is not None:
        if not isinstance(cache_creation_detail, dict):
            return TokenUsage(complete=False)
        ephemeral_5m = cache_creation_detail.get('ephemeral_5m_input_tokens', 0)
        ephemeral_1h = cache_creation_detail.get('ephemeral_1h_input_tokens', 0)
        if ephemeral_5m is None:
            ephemeral_5m = 0
        if ephemeral_1h is None:
            ephemeral_1h = 0
        if (
            type(ephemeral_5m) is not int
            or ephemeral_5m < 0
            or type(ephemeral_1h) is not int
            or ephemeral_1h < 0
        ):
            return TokenUsage(complete=False)
        # 1-hour cache writes carry a distinct pricing multiplier not represented by
        # standard 5-minute cache writes; mark incomplete so budget settlement retains
        # its conservative hold rather than under-billing.
        if ephemeral_1h > 0 or (ephemeral_5m + ephemeral_1h) != raw_cache_create:
            complete = False
    # Anthropic reports uncached input_tokens separately from cache read/write tokens.
    # Normalize input_tokens to total billable input tokens while preserving both
    # cached_input_tokens (cache reads) and cache_creation_input_tokens (cache writes)
    # so budget settlement can price each tier distinctly.
    total_input = inp + raw_cache_create + raw_cache_read
    return TokenUsage(
        input_tokens=total_input,
        output_tokens=out,
        total_tokens=total_input + out,
        cached_input_tokens=raw_cache_read,
        cache_creation_input_tokens=raw_cache_create,
        reasoning_tokens=0,
        complete=complete,
    )


def _append_coalesced(messages: list[dict[str, Any]], role: str, blocks: list[dict[str, Any]]) -> None:
    if not blocks:
        return
    if messages and messages[-1]['role'] == role:
        messages[-1]['content'].extend(blocks)
    else:
        messages.append({'role': role, 'content': list(blocks)})


class ClaudeAdapter:
    """Thin httpx ProviderAdapter for Anthropic's Claude Messages API."""

    provider_id: str = 'claude'

    def __init__(
        self,
        *,
        base_url: str | None = None,
        api_version: str = ANTHROPIC_API_VERSION,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        info = get_provider_info(self.provider_id)
        self.base_url = (base_url or info.api_base_url).rstrip('/')
        self.api_version = api_version
        self._transport = transport

    def _headers(self, api_key: str) -> dict[str, str]:
        return {
            'x-api-key': api_key,
            'anthropic-version': self.api_version,
            'content-type': 'application/json',
            'accept': 'application/json',
        }

    def _open_client(self, timeout: float) -> httpx.Client:
        return httpx.Client(
            base_url=self.base_url,
            timeout=float(timeout),
            follow_redirects=False,
            transport=self._transport,
        )

    def _map_transport_exception(
        self,
        exc: Exception,
        *,
        model: str,
        secret: str | None = None,
        billable: bool = True,
    ) -> ProviderError:
        if isinstance(exc, ProviderError):
            return exc
        if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
            uncertain = bool(billable) and not is_confirmed_pre_connect_error(exc)
            return ProviderTimeoutError(
                'The request to Claude timed out before a complete reply arrived.',
                provider=self.provider_id,
                model=model,
                uncertain_cost=uncertain,
            )
        if isinstance(exc, (httpx.TransportError, OSError)):
            uncertain = bool(billable) and not is_confirmed_pre_connect_error(exc)
            return ProviderNetworkError(
                'Could not reach Claude over the network. Check your internet connection and try again.',
                provider=self.provider_id,
                model=model,
                uncertain_cost=uncertain,
            )
        return ProviderError(
            redact_secret(f'Claude request failed ({type(exc).__name__}).', secret),
            provider=self.provider_id,
            model=model,
        )

    def _map_http_error(
        self,
        response: BoundedHttpResponse | httpx.Response,
        *,
        model: str,
        level: str = 'everyday',
        secret: str | None = None,
        billable: bool = True,
    ) -> ProviderError:
        status = response.status_code
        err_type, err_msg = _extract_error_fields(response)

        if status == 401 or err_type == 'authentication_error':
            return ProviderAuthError(
                'Claude rejected this API key. Check that the key is active and enabled for API use.',
                provider=self.provider_id,
                model=model,
                http_status=status,
            )
        if status == 429 or err_type == 'rate_limit_error':
            return ProviderRateLimitError(
                'Claude rate-limited this request. Wait a moment and try again.',
                provider=self.provider_id,
                model=model,
                http_status=status,
                retry_after_seconds=parse_retry_after_header(response.headers),
            )
        if status in (408, 504) or err_type == 'timeout_error':
            return ProviderTimeoutError(
                'The request to Claude timed out before a complete reply arrived.',
                provider=self.provider_id,
                model=model,
                http_status=status,
                uncertain_cost=bool(billable),
            )
        if _is_model_unavailable(status, err_type, err_msg):
            alt_level, alt_model_id, alt_label = suggest_alternative_model(self.provider_id, level, model)
            offer = (
                f' You can switch to the {alt_label} level ({alt_model_id}) in AI assistant settings.'
                if alt_label and alt_model_id
                else ''
            )
            return ProviderModelUnavailableError(
                f'The selected Claude model ({model}) is unavailable or retired on this account. '
                f'Reading Room did not substitute another model.{offer}',
                provider=self.provider_id,
                model=model,
                http_status=status,
                suggested_level=alt_level,
                suggested_model_id=alt_model_id,
                suggested_model_label=alt_label,
            )
        if status == 403 or err_type == 'permission_error':
            return ProviderAuthError(
                'Claude denied access for this API key. Check your Anthropic Console workspace permissions and API billing status.',
                provider=self.provider_id,
                model=model,
                http_status=status,
            )
        if _is_context_too_long(status, err_type, err_msg):
            return ProviderContextTooLongError(
                'This request exceeded the selected Claude model’s context limit. Shorten the message or start a new chat.',
                provider=self.provider_id,
                model=model,
                http_status=status,
            )
        if 300 <= status < 400:
            return ProviderNetworkError(
                'Claude returned an unexpected redirect response and Reading Room refused to forward your API key.',
                provider=self.provider_id,
                model=model,
                uncertain_cost=False,
            )
        msg = redact_secret(
            f'Claude returned an unexpected error (HTTP {status}).',
            secret,
        )
        return ProviderError(
            msg,
            provider=self.provider_id,
            model=model,
            retryable=status >= 500 or err_type in {'overloaded_error', 'api_error'},
            http_status=status,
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
        client = self._open_client(timeout_seconds)
        headers = self._headers(api_key)
        try:
            try:
                list_resp = send_bounded_request(
                    client,
                    'GET',
                    '/models',
                    params={'limit': 100},
                    headers=headers,
                    provider_id=self.provider_id,
                    provider_label='Claude',
                    model=model,
                )
            except Exception as exc:
                mapped = self._map_transport_exception(
                    exc, model=model, secret=api_key, billable=False
                )
                return map_connection_error_result(
                    mapped,
                    provider_id=self.provider_id,
                    provider_label='Claude',
                    model=model,
                    level=level,
                    checked_at=checked_at,
                )

            if list_resp.status_code != 200:
                mapped = self._map_http_error(
                    list_resp,
                    model=model,
                    level=level,
                    secret=api_key,
                    billable=False,
                )
                return map_connection_error_result(
                    mapped,
                    provider_id=self.provider_id,
                    provider_label='Claude',
                    model=model,
                    level=level,
                    checked_at=checked_at,
                )

            try:
                list_data = parse_json_response_object(
                    list_resp,
                    provider_id=self.provider_id,
                    provider_label='Claude',
                    model=model,
                )
            except ProviderError as exc:
                return map_connection_error_result(
                    exc,
                    provider_id=self.provider_id,
                    provider_label='Claude',
                    model=model,
                    level=level,
                    checked_at=checked_at,
                )

            if list_data.get('type') == 'error':
                mapped = self._map_http_error(
                    list_resp,
                    model=model,
                    level=level,
                    secret=api_key,
                    billable=False,
                )
                return map_connection_error_result(
                    mapped,
                    provider_id=self.provider_id,
                    provider_label='Claude',
                    model=model,
                    level=level,
                    checked_at=checked_at,
                )

            listed_ids = _extract_listed_model_ids(list_data)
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
                        f'Your Claude key is valid and {model} is available on this account.'
                    ),
                    checked_at=checked_at,
                )

            # Check direct GET /v1/models/{model_id} in case aliases or older pages were omitted.
            encoded_model = quote(model, safe='')
            try:
                detail_resp = send_bounded_request(
                    client,
                    'GET',
                    f'/models/{encoded_model}',
                    headers=headers,
                    provider_id=self.provider_id,
                    provider_label='Claude',
                    model=model,
                )
            except Exception as exc:
                mapped = self._map_transport_exception(
                    exc, model=model, secret=api_key, billable=False
                )
                return map_connection_error_result(
                    mapped,
                    provider_id=self.provider_id,
                    provider_label='Claude',
                    model=model,
                    level=level,
                    checked_at=checked_at,
                    checking_model_detail=True,
                )

            if detail_resp.status_code == 200:
                try:
                    detail_data = parse_json_response_object(
                        detail_resp,
                        provider_id=self.provider_id,
                        provider_label='Claude',
                        model=model,
                    )
                except ProviderError as exc:
                    return map_connection_error_result(
                        exc,
                        provider_id=self.provider_id,
                        provider_label='Claude',
                        model=model,
                        level=level,
                        checked_at=checked_at,
                        checking_model_detail=True,
                    )
                if detail_data.get('type') == 'error':
                    mapped = self._map_http_error(
                        detail_resp,
                        model=model,
                        level=level,
                        secret=api_key,
                        billable=False,
                    )
                    if not isinstance(mapped, ProviderModelUnavailableError):
                        return map_connection_error_result(
                            mapped,
                            provider_id=self.provider_id,
                            provider_label='Claude',
                            model=model,
                            level=level,
                            checked_at=checked_at,
                            checking_model_detail=True,
                        )
                else:
                    retrieved_id = detail_data.get('id')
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
                                f'Your Claude key is valid and {model} is available on this account.'
                            ),
                            checked_at=checked_at,
                        )
            else:
                mapped = self._map_http_error(
                    detail_resp,
                    model=model,
                    level=level,
                    secret=api_key,
                    billable=False,
                )
                # /models already succeeded with this key, so 403 on /models/{id}
                # indicates per-model access denial rather than a bad key.
                if isinstance(mapped, ProviderAuthError) and mapped.http_status == 403:
                    pass
                elif not isinstance(mapped, ProviderModelUnavailableError):
                    return map_connection_error_result(
                        mapped,
                        provider_id=self.provider_id,
                        provider_label='Claude',
                        model=model,
                        level=level,
                        checked_at=checked_at,
                        checking_model_detail=True,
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
                    f'Your Claude key was accepted, but the selected model ({model}) is not available on this account '
                    f'(it may be retired or require different model access). '
                    f'Reading Room did not switch models automatically.{suggestion_text}'
                ),
                suggested_level=alt_level,
                suggested_model_id=alt_model_id,
                suggested_model_label=alt_label,
                checked_at=checked_at,
            )
        finally:
            close_client_safely(client, label='Claude')

    def _build_messages_payload(self, request: CompletionRequest) -> dict[str, Any]:
        system_parts: list[str] = []
        if request.system_prompt and request.system_prompt.strip():
            system_parts.append(request.system_prompt.strip())

        messages: list[dict[str, Any]] = []
        for msg in request.messages:
            if msg.role == 'system':
                if msg.content.strip():
                    system_parts.append(msg.content.strip())
            elif msg.role == 'user':
                _append_coalesced(messages, 'user', [{'type': 'text', 'text': msg.content}])
            elif msg.role == 'tool':
                _append_coalesced(
                    messages,
                    'user',
                    [
                        {
                            'type': 'tool_result',
                            'tool_use_id': msg.tool_call_id,
                            'content': msg.content,
                        }
                    ],
                )
            elif msg.role == 'assistant':
                own_continuations = [
                    cont for cont in msg.continuation_items if cont.provider == self.provider_id
                ]
                ordered_content_blocks: list[dict[str, Any]] | None = None
                for cont in own_continuations:
                    if cont.payload.get('kind') == 'content_blocks':
                        raw_saved_blocks = cont.payload.get('blocks')
                        if (
                            isinstance(raw_saved_blocks, list)
                            and raw_saved_blocks
                            and all(isinstance(item, dict) for item in raw_saved_blocks)
                        ):
                            ordered_content_blocks = copy.deepcopy(raw_saved_blocks)
                            break

                if ordered_content_blocks is not None:
                    blocks = ordered_content_blocks
                else:
                    leading = [c for c in own_continuations if c.after_tool_call_id is None]
                    after_map: dict[str, list[ProviderContinuationItem]] = {}
                    for cont in own_continuations:
                        if cont.after_tool_call_id is not None:
                            after_map.setdefault(cont.after_tool_call_id, []).append(cont)

                    blocks = []
                    for cont in leading:
                        blocks.append(copy.deepcopy(cont.payload))
                    if msg.content:
                        blocks.append({'type': 'text', 'text': msg.content})
                    emitted_after_ids: set[str] = set()
                    for tc in msg.tool_calls:
                        blocks.append({
                            'type': 'tool_use',
                            'id': tc.id,
                            'name': tc.name,
                            'input': copy.deepcopy(tc.arguments),
                        })
                        if tc.id in after_map:
                            emitted_after_ids.add(tc.id)
                            for cont in after_map[tc.id]:
                                blocks.append(copy.deepcopy(cont.payload))
                    for call_id, items in after_map.items():
                        if call_id not in emitted_after_ids:
                            for cont in items:
                                blocks.append(copy.deepcopy(cont.payload))
                if not blocks:
                    raise ValueError(
                        'Assistant messages must include content, tool calls, or continuation state.'
                    )
                _append_coalesced(messages, 'assistant', blocks)

        if not messages:
            raise ValueError('Completion request must include at least one non-system message.')
        if messages[0]['role'] != 'user':
            raise ValueError('Claude conversations must begin with a user message.')

        payload: dict[str, Any] = {
            'model': request.model,
            'max_tokens': request.max_output_tokens,
            'messages': messages,
        }
        if system_parts:
            payload['system'] = '\n\n'.join(system_parts)
        if request.temperature is not None:
            if _rejects_temperature(self.api_version, request.model):
                raise ValueError(
                    f'Claude ({request.model} with anthropic-version {self.api_version}) '
                    'does not support the temperature parameter. Omit temperature for this model.'
                )
            temp = float(request.temperature)
            if temp > 1.0:
                raise ValueError('Claude supports temperature values between 0 and 1.')
            payload['temperature'] = temp
        if request.tools:
            # Strictly client-defined function tools; no Claude-only server tools.
            payload['tools'] = [
                {
                    'name': tool.name,
                    'description': tool.description,
                    'input_schema': copy.deepcopy(tool.parameters),
                }
                for tool in request.tools
            ]
            if request.tool_choice == 'none':
                payload['tool_choice'] = {'type': 'none'}
        if request.structured_output is not None:
            payload['output_config'] = {
                'format': {
                    'type': 'json_schema',
                    'schema': copy.deepcopy(request.structured_output.schema),
                }
            }
        return payload

    def validate_request(self, request: CompletionRequest) -> None:
        """Validate locally that ``request`` can be serialized for Claude without network calls."""
        self._build_messages_payload(request)

    def complete(
        self,
        request: CompletionRequest,
        *,
        api_key: str,
    ) -> CompletionResponse:
        """Execute one cross-provider chat/tool/structured turn against Claude Messages API."""
        payload = self._build_messages_payload(request)
        info = get_provider_info(self.provider_id)
        inferred_level = infer_curated_level(info, request.model)
        client = self._open_client(request.timeout_seconds)
        try:
            try:
                response = send_bounded_request(
                    client,
                    'POST',
                    '/messages',
                    headers=self._headers(api_key),
                    json_body=payload,
                    provider_id=self.provider_id,
                    provider_label='Claude',
                    model=request.model,
                )
            except Exception as exc:
                raise self._map_transport_exception(
                    exc,
                    model=request.model,
                    secret=api_key,
                    billable=True,
                ) from None
        finally:
            close_client_safely(client, label='Claude')

        if response.status_code != 200:
            raise self._map_http_error(
                response,
                model=request.model,
                level=inferred_level,
                secret=api_key,
                billable=True,
            )

        data = parse_json_response_object(
            response,
            provider_id=self.provider_id,
            provider_label='Claude',
            model=request.model,
        )
        if data.get('type') == 'error':
            raise self._map_http_error(
                response,
                model=request.model,
                level=inferred_level,
                secret=api_key,
                billable=True,
            )

        reported_model = (
            data['model'].strip()
            if isinstance(data.get('model'), str) and data['model'].strip()
            else request.model
        )
        usage = _extract_usage(data.get('usage'))

        return self._parse_messages_body(
            request,
            data,
            reported_model=reported_model,
            usage=usage,
        )

    def _parse_messages_body(
        self,
        request: CompletionRequest,
        data: dict[str, Any],
        *,
        reported_model: str,
        usage: TokenUsage,
        fallback_text: str = '',
    ) -> CompletionResponse:
        stop_reason = data.get('stop_reason')
        is_truncated = stop_reason in ('max_tokens', 'model_context_window_exceeded')
        is_refusal = stop_reason == 'refusal'

        raw_content = data.get('content')
        if raw_content is None:
            content_blocks: list[Any] = []
        elif isinstance(raw_content, list):
            content_blocks = raw_content
        else:
            raise ProviderResponseError(
                'Claude returned a malformed content list.',
                provider=self.provider_id,
                model=request.model,
                usage=usage,
            )

        text_parts: list[str] = []
        tool_calls: list[ToolCall] = []
        raw_replay_blocks: list[dict[str, Any]] = []
        needs_raw_replay = False

        for block in content_blocks:
            if not isinstance(block, dict):
                continue
            block_type = block.get('type')
            if block_type in ('thinking', 'redacted_thinking'):
                if is_truncated or is_refusal:
                    continue
                try:
                    check_json_depth(block)
                except ValueError as exc:
                    raise ProviderResponseError(
                        'Claude returned an overly nested or malformed thinking block.',
                        provider=self.provider_id,
                        model=request.model,
                        usage=usage,
                    ) from exc
                raw_replay_blocks.append(copy.deepcopy(block))
                needs_raw_replay = True
            elif block_type == 'text':
                chunk = block.get('text')
                if isinstance(chunk, str):
                    if chunk:
                        text_parts.append(chunk)
                    if not is_truncated and not is_refusal:
                        try:
                            check_json_depth(block)
                        except ValueError as exc:
                            raise ProviderResponseError(
                                'Claude returned an overly nested or malformed text block.',
                                provider=self.provider_id,
                                model=request.model,
                                usage=usage,
                            ) from exc
                        raw_replay_blocks.append(copy.deepcopy(block))
            elif block_type == 'tool_use':
                if is_truncated or is_refusal:
                    continue
                call_id = block.get('id')
                name = block.get('name')
                raw_input = block.get('input')
                if not isinstance(call_id, str) or not call_id.strip() or not isinstance(name, str):
                    raise ProviderResponseError(
                        'Claude returned a malformed tool call.',
                        provider=self.provider_id,
                        model=request.model,
                        usage=usage,
                    )
                if not isinstance(raw_input, dict):
                    raise ProviderResponseError(
                        f'Claude returned non-object arguments for tool {name}.',
                        provider=self.provider_id,
                        model=request.model,
                        usage=usage,
                    )
                try:
                    check_json_depth(block)
                    raw_args_str = json.dumps(raw_input, ensure_ascii=False)
                    tool_calls.append(
                        ToolCall(
                            id=call_id,
                            name=name,
                            arguments=raw_input,
                            raw_arguments=raw_args_str,
                        )
                    )
                except ValueError as exc:
                    raise ProviderResponseError(
                        f'Claude returned an invalid tool call ({exc}).',
                        provider=self.provider_id,
                        model=request.model,
                        usage=usage,
                    ) from exc
                raw_replay_blocks.append(copy.deepcopy(block))

        continuation_items: list[ProviderContinuationItem] = []
        if (
            not is_truncated
            and not is_refusal
            and raw_replay_blocks
            and (needs_raw_replay or (text_parts and tool_calls) or len(text_parts) > 1)
        ):
            try:
                continuation_items.append(
                    ProviderContinuationItem(
                        provider=self.provider_id,
                        payload={'kind': 'content_blocks', 'blocks': raw_replay_blocks},
                    )
                )
            except ValueError as exc:
                raise ProviderResponseError(
                    'Claude returned an overly nested or malformed continuation payload.',
                    provider=self.provider_id,
                    model=request.model,
                    usage=usage,
                ) from exc

        text = '\n'.join(text_parts) if text_parts else fallback_text
        refusal_text: str | None = None
        finish_reason: FinishReason

        if is_truncated:
            tool_calls = []
            continuation_items = []
            finish_reason = 'length'
        elif is_refusal:
            tool_calls = []
            continuation_items = []
            finish_reason = 'refusal'
            stop_details = data.get('stop_details')
            detail_msg = ''
            if isinstance(stop_details, dict):
                raw_detail = stop_details.get('explanation') or stop_details.get('category') or ''
                if isinstance(raw_detail, str):
                    detail_msg = raw_detail.strip()
            refusal_text = text.strip() or detail_msg or 'Claude declined to fulfill this request.'
        elif stop_reason == 'tool_use':
            if not tool_calls:
                raise ProviderResponseError(
                    'Claude indicated a tool call stop reason without returning a valid tool call.',
                    provider=self.provider_id,
                    model=request.model,
                    usage=usage,
                )
            finish_reason = 'tool_calls'
        elif tool_calls:
            finish_reason = 'tool_calls'
        elif stop_reason in ('end_turn', 'stop_sequence'):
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
                    'Claude returned an empty structured response.',
                    provider=self.provider_id,
                    model=request.model,
                    usage=usage,
                )
            try:
                structured_data = loads_strict_json(text)
            except ValueError as exc:
                raise ProviderResponseError(
                    'Claude returned malformed JSON for the requested structured output.',
                    provider=self.provider_id,
                    model=request.model,
                    usage=usage,
                ) from exc
            if not isinstance(structured_data, dict):
                raise ProviderResponseError(
                    'Claude structured output must be a JSON object.',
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

    def stream_complete(
        self,
        request: CompletionRequest,
        *,
        api_key: str,
        on_delta: Callable[[str], None],
        cancel_event: threading.Event | None = None,
        register_close_hook: Callable[[Callable[[], None]], None] | None = None,
    ) -> CompletionResponse:
        """Stream one conversation turn (with or without function tools) via Anthropic Messages SSE."""
        if request.structured_output is not None:
            return self.complete(request, api_key=api_key)
        payload = self._build_messages_payload(request)
        payload['stream'] = True
        info = get_provider_info(self.provider_id)
        inferred_level = infer_curated_level(info, request.model)
        client = self._open_client(request.timeout_seconds)
        headers = {**self._headers(api_key), 'Accept': 'text/event-stream'}
        text_parts: list[str] = []
        blocks_by_index: dict[int, dict[str, Any]] = {}
        tool_json_buffers: dict[int, list[str]] = {}
        reported_model = request.model
        raw_usage: dict[str, Any] = {}
        stop_reason: str | None = None
        stop_details: dict[str, Any] | None = None
        saw_message_stop = False
        try:
            try:
                for item in iter_sse_events(
                    client,
                    'POST',
                    '/messages',
                    headers=headers,
                    json_body=payload,
                    cancel_event=cancel_event,
                    register_close_hook=register_close_hook,
                    provider_id=self.provider_id,
                    provider_label='Claude',
                    model=request.model,
                ):
                    if isinstance(item, BoundedHttpResponse):
                        raise self._map_http_error(
                            item,
                            model=request.model,
                            level=inferred_level,
                            secret=api_key,
                            billable=True,
                        )
                    if not isinstance(item, SseEvent):
                        continue
                    raw_data = item.data.strip()
                    if not raw_data:
                        continue
                    try:
                        obj = loads_strict_json(raw_data)
                    except ValueError as exc:
                        raise ProviderResponseError(
                            'Claude returned an unreadable streaming event.',
                            provider=self.provider_id,
                            model=request.model,
                            usage=None,
                            uncertain_cost=True,
                        ) from exc
                    if not isinstance(obj, dict):
                        continue
                    ev_type = str(obj.get('type') or item.event or '')
                    if ev_type == 'message_start':
                        msg = obj.get('message')
                        if isinstance(msg, dict):
                            if isinstance(msg.get('model'), str) and msg['model'].strip():
                                reported_model = msg['model'].strip()
                            if isinstance(msg.get('usage'), dict):
                                raw_usage.update(msg['usage'])
                    elif ev_type == 'content_block_start':
                        raw_idx = obj.get('index')
                        cb = obj.get('content_block')
                        if isinstance(raw_idx, int) and not isinstance(raw_idx, bool) and isinstance(cb, dict):
                            copied_block = copy.deepcopy(cb)
                            blocks_by_index[raw_idx] = copied_block
                            if copied_block.get('type') == 'tool_use':
                                tool_json_buffers[raw_idx] = []
                            elif copied_block.get('type') == 'text':
                                init_txt = copied_block.get('text')
                                if isinstance(init_txt, str) and init_txt:
                                    text_parts.append(init_txt)
                                    on_delta(init_txt)
                    elif ev_type == 'content_block_delta':
                        raw_idx = obj.get('index')
                        delta = obj.get('delta')
                        if isinstance(delta, dict):
                            d_type = delta.get('type')
                            if d_type == 'text_delta':
                                chunk = delta.get('text')
                                if isinstance(chunk, str) and chunk:
                                    text_parts.append(chunk)
                                    on_delta(chunk)
                                    if (
                                        isinstance(raw_idx, int)
                                        and not isinstance(raw_idx, bool)
                                        and raw_idx in blocks_by_index
                                        and blocks_by_index[raw_idx].get('type') == 'text'
                                    ):
                                        prev_txt = str(blocks_by_index[raw_idx].get('text') or '')
                                        blocks_by_index[raw_idx]['text'] = prev_txt + chunk
                            elif d_type == 'input_json_delta':
                                part_json = delta.get('partial_json')
                                if (
                                    isinstance(raw_idx, int)
                                    and not isinstance(raw_idx, bool)
                                    and isinstance(part_json, str)
                                    and raw_idx in tool_json_buffers
                                ):
                                    tool_json_buffers[raw_idx].append(part_json)
                            elif d_type == 'thinking_delta':
                                t_chunk = delta.get('thinking')
                                if (
                                    isinstance(raw_idx, int)
                                    and not isinstance(raw_idx, bool)
                                    and isinstance(t_chunk, str)
                                    and raw_idx in blocks_by_index
                                    and blocks_by_index[raw_idx].get('type') == 'thinking'
                                ):
                                    prev_t = str(blocks_by_index[raw_idx].get('thinking') or '')
                                    blocks_by_index[raw_idx]['thinking'] = prev_t + t_chunk
                            elif d_type == 'signature_delta':
                                s_chunk = delta.get('signature')
                                if (
                                    isinstance(raw_idx, int)
                                    and not isinstance(raw_idx, bool)
                                    and isinstance(s_chunk, str)
                                    and raw_idx in blocks_by_index
                                    and blocks_by_index[raw_idx].get('type') == 'thinking'
                                ):
                                    prev_s = str(blocks_by_index[raw_idx].get('signature') or '')
                                    blocks_by_index[raw_idx]['signature'] = prev_s + s_chunk
                    elif ev_type == 'content_block_stop':
                        # Defer parsing tool input JSON until message_delta delivers final stop_reason & usage.
                        pass
                    elif ev_type == 'message_delta':
                        delta = obj.get('delta')
                        if isinstance(delta, dict):
                            if isinstance(delta.get('stop_reason'), str):
                                stop_reason = delta['stop_reason']
                            if isinstance(delta.get('stop_details'), dict):
                                stop_details = delta['stop_details']
                        if isinstance(obj.get('usage'), dict):
                            for uk, uv in obj['usage'].items():
                                if uv is not None:
                                    raw_usage[uk] = uv
                    elif ev_type == 'message_stop':
                        saw_message_stop = True
                    elif ev_type == 'error':
                        err_bytes = json.dumps(obj, ensure_ascii=False).encode('utf-8')
                        synthetic = BoundedHttpResponse(
                            status_code=500,
                            headers=httpx.Headers({}),
                            body=err_bytes,
                            truncated=False,
                        )
                        raise self._map_http_error(
                            synthetic,
                            model=request.model,
                            level=inferred_level,
                            secret=api_key,
                            billable=True,
                        )
            except StreamCancelledSignal:
                usage_cancel = (
                    _extract_usage(raw_usage) if saw_message_stop and raw_usage else None
                )
                raise ChatRequestCancelledError(
                    'Stopped while streaming from Claude.',
                    dispatched=True,
                    partial_text=''.join(text_parts),
                    usage=usage_cancel if usage_cancel is not None and usage_cancel.complete else None,
                    reported_model=reported_model,
                ) from None
            except ProviderError:
                raise
            except Exception as exc:
                raise self._map_transport_exception(
                    exc,
                    model=request.model,
                    secret=api_key,
                    billable=True,
                ) from None
        finally:
            close_client_safely(client, label='Claude stream')

        if not saw_message_stop:
            raise ProviderResponseError(
                'Claude stream ended before completing.',
                provider=self.provider_id,
                model=request.model,
                usage=None,
                uncertain_cost=True,
            )

        usage = _extract_usage(raw_usage)
        is_truncated = stop_reason in ('max_tokens', 'model_context_window_exceeded')
        is_refusal = stop_reason == 'refusal'
        for idx, chunks in tool_json_buffers.items():
            if idx not in blocks_by_index:
                continue
            raw_buf = ''.join(chunks)
            if not raw_buf.strip():
                continue
            try:
                parsed_inp = loads_strict_json(raw_buf)
            except ValueError as exc:
                if is_truncated or is_refusal:
                    # Tool JSON truncated by max_tokens or refused: drop incomplete tool block so final usage returns cleanly.
                    blocks_by_index.pop(idx, None)
                    continue
                raise ProviderResponseError(
                    'Claude returned malformed JSON arguments in a streaming tool call.',
                    provider=self.provider_id,
                    model=request.model,
                    usage=usage,
                    uncertain_cost=not usage.complete,
                ) from exc
            blocks_by_index[idx]['input'] = parsed_inp

        ordered_blocks = [blocks_by_index[i] for i in sorted(blocks_by_index)]
        synthetic_data: dict[str, Any] = {
            'model': reported_model,
            'content': ordered_blocks,
            'stop_reason': stop_reason,
            'stop_details': stop_details,
            'usage': raw_usage,
        }
        return self._parse_messages_body(
            request,
            synthetic_data,
            reported_model=reported_model,
            usage=usage,
            fallback_text=''.join(text_parts),
        )
