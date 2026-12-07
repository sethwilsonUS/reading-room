"""Thin in-house Google Gemini adapter behind the shared ProviderAdapter interface.

Uses the existing ``httpx`` client directly (no provider SDK required).

Security and parity invariants:
- Sends credentials strictly via the ``x-goog-api-key`` header (never in URL
  query parameters) and disables HTTP redirects so credentials cannot leak.
- Never enables Gemini-only features (Google Search grounding, Google Maps,
  URL context, code execution, file search, computer use).
- Disables hidden retries so budget reservations match actual attempts 1-to-1.
- Preserves Gemini ``thoughtSignature`` and thought parts across stateless
  multi-turn tool loops via ``ProviderContinuationItem``.
- Never silently substitutes another model when a requested model is unavailable
  or retired.
"""
from __future__ import annotations

import copy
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

_AUTH_ERROR_REASONS = frozenset({
    'API_KEY_INVALID',
    'API_KEY_HTTP_REFERRER_BLOCKED',
    'API_KEY_IP_ADDRESS_BLOCKED',
    'API_KEY_ANDROID_APP_BLOCKED',
    'API_KEY_IOS_APP_BLOCKED',
    'API_KEY_SERVICE_BLOCKED',
})

_FILTERED_FINISH_REASONS = frozenset({
    'SAFETY',
    'RECITATION',
    'BLOCKLIST',
    'PROHIBITED_CONTENT',
    'SPII',
    'IMAGE_SAFETY',
    'IMAGE_PROHIBITED_CONTENT',
    'LANGUAGE',
})


def _normalize_model_slug(model: str) -> str:
    slug = model.strip()
    if slug.startswith('models/'):
        slug = slug[len('models/'):]
    if not slug or '/' in slug or slug in ('.', '..'):
        raise ValueError(f'Invalid Gemini model identifier: {model!r}.')
    return slug


def _extract_error_fields(response: BoundedHttpResponse | httpx.Response) -> tuple[str, str, set[str]]:
    parsed = try_parse_error_json(response)
    if not isinstance(parsed, dict):
        return '', '', set()
    err = parsed.get('error') if isinstance(parsed.get('error'), dict) else parsed
    if not isinstance(err, dict):
        return '', '', set()
    raw_status = err.get('status') or ''
    raw_msg = err.get('message') or ''
    rpc_status = raw_status.upper() if isinstance(raw_status, str) else ''
    err_msg = raw_msg.casefold() if isinstance(raw_msg, str) else ''
    reasons: set[str] = set()
    details = err.get('details')
    if isinstance(details, list):
        for detail in details:
            if isinstance(detail, dict):
                reason = detail.get('reason')
                if isinstance(reason, str) and reason.strip():
                    reasons.add(reason.strip().upper())
    return rpc_status, err_msg, reasons


def _is_auth_error(status: int, rpc_status: str, err_msg: str, reasons: set[str]) -> bool:
    if status == 401 or rpc_status == 'UNAUTHENTICATED':
        return True
    if reasons & _AUTH_ERROR_REASONS:
        return True
    if any(
        marker in err_msg
        for marker in (
            'api key not valid',
            'invalid api key',
            'api_key_invalid',
            'api key expired',
        )
    ):
        return True
    return False


def _is_model_unavailable(status: int, rpc_status: str, err_msg: str) -> bool:
    if status == 404 or rpc_status == 'NOT_FOUND':
        return True
    if status in (400, 403) and (
        'model' in err_msg
        and any(
            marker in err_msg
            for marker in (
                'not found',
                'not supported for generatecontent',
                'deprecated',
                'retired',
                'not available',
                'no longer supported',
                'does not exist',
                'do not have access',
                'paid tier',
                'free tier',
            )
        )
    ):
        return True
    return False


def _is_context_too_long(status: int, err_msg: str) -> bool:
    if status == 413:
        return True
    if status == 400 and any(
        marker in err_msg
        for marker in (
            'input token count',
            'exceeds the maximum number of tokens',
            'maximum context length',
            'token count exceeds',
            'context window',
            'too many tokens',
            'request payload size exceeds',
        )
    ):
        return True
    return False


def _supports_generate_content(item: dict[str, Any]) -> bool:
    methods = item.get('supportedGenerationMethods')
    if methods is None:
        return True
    if not isinstance(methods, list):
        return False
    return any(isinstance(m, str) and m == 'generateContent' for m in methods)


def _extract_listed_model_ids(payload: dict[str, Any]) -> set[str]:
    ids: set[str] = set()
    models = payload.get('models')
    if not isinstance(models, list):
        return ids
    for item in models:
        if not isinstance(item, dict) or not _supports_generate_content(item):
            continue
        for key in ('name', 'baseModelId'):
            raw = item.get(key)
            if isinstance(raw, str) and raw.strip():
                cleaned = raw.strip()
                if cleaned.startswith('models/'):
                    cleaned = cleaned[len('models/'):]
                if cleaned:
                    ids.add(cleaned)
    return ids


def _extract_usage(raw_usage: Any, *, allow_zero_candidates: bool = False) -> TokenUsage:
    if not isinstance(raw_usage, dict):
        return TokenUsage(complete=False)
    prompt_tokens = raw_usage.get('promptTokenCount')
    if type(prompt_tokens) is not int or prompt_tokens < 0:
        return TokenUsage(complete=False)

    raw_candidates = raw_usage.get('candidatesTokenCount')
    raw_thoughts = raw_usage.get('thoughtsTokenCount', 0)
    raw_cached = raw_usage.get('cachedContentTokenCount', 0)
    raw_tool_prompt = raw_usage.get('toolUsePromptTokenCount', 0)
    raw_total = raw_usage.get('totalTokenCount')

    if raw_thoughts is None:
        raw_thoughts = 0
    if raw_cached is None:
        raw_cached = 0
    if raw_tool_prompt is None:
        raw_tool_prompt = 0
    if type(raw_thoughts) is not int or raw_thoughts < 0:
        return TokenUsage(complete=False)
    if type(raw_cached) is not int or raw_cached < 0:
        return TokenUsage(complete=False)
    if type(raw_tool_prompt) is not int or raw_tool_prompt < 0:
        return TokenUsage(complete=False)
    if raw_total is not None and (type(raw_total) is not int or raw_total < 0):
        return TokenUsage(complete=False)

    total_input = prompt_tokens + raw_tool_prompt
    if raw_cached > total_input:
        return TokenUsage(complete=False)

    if raw_candidates is None:
        if raw_total is not None:
            if raw_total != total_input + raw_thoughts:
                return TokenUsage(complete=False)
            candidates_tokens = 0
        elif allow_zero_candidates:
            candidates_tokens = 0
        else:
            return TokenUsage(complete=False)
    elif type(raw_candidates) is int and raw_candidates >= 0:
        candidates_tokens = raw_candidates
    else:
        return TokenUsage(complete=False)

    # Gemini bills thoughtsTokenCount at the output token rate alongside candidatesTokenCount.
    # Normalize output_tokens to total billable output tokens (candidates + thoughts), matching
    # OpenAI's Responses API where reasoning_tokens is a subset of output_tokens.
    output_tokens = candidates_tokens + raw_thoughts
    accounted_total = total_input + output_tokens
    if raw_total is not None and raw_total != accounted_total:
        return TokenUsage(complete=False)

    return TokenUsage(
        input_tokens=total_input,
        output_tokens=output_tokens,
        total_tokens=accounted_total,
        cached_input_tokens=raw_cached,
        reasoning_tokens=raw_thoughts,
        complete=True,
    )


def _tool_output_to_object(content: str) -> dict[str, Any]:
    """Normalize tool result text to a JSON object required by Gemini functionResponse.response."""
    if content.strip():
        try:
            parsed = loads_strict_json(content)
            if isinstance(parsed, dict):
                return parsed
            return {'result': parsed}
        except ValueError:
            pass
    return {'result': content}


def _append_coalesced(contents: list[dict[str, Any]], role: str, parts: list[dict[str, Any]]) -> None:
    if not parts:
        return
    if contents and contents[-1]['role'] == role:
        contents[-1]['parts'].extend(parts)
    else:
        contents.append({'role': role, 'parts': list(parts)})


class GeminiAdapter:
    """Thin httpx ProviderAdapter for Google's Gemini Developer REST API."""

    provider_id: str = 'gemini'

    def __init__(
        self,
        *,
        base_url: str | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        info = get_provider_info(self.provider_id)
        self.base_url = (base_url or info.api_base_url).rstrip('/')
        self._transport = transport

    def _headers(self, api_key: str) -> dict[str, str]:
        # Always authenticate via x-goog-api-key header, never URL query params.
        return {
            'x-goog-api-key': api_key,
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
                'The request to Gemini timed out before a complete reply arrived.',
                provider=self.provider_id,
                model=model,
                uncertain_cost=uncertain,
            )
        if isinstance(exc, (httpx.TransportError, OSError)):
            uncertain = bool(billable) and not is_confirmed_pre_connect_error(exc)
            return ProviderNetworkError(
                'Could not reach Gemini over the network. Check your internet connection and try again.',
                provider=self.provider_id,
                model=model,
                uncertain_cost=uncertain,
            )
        return ProviderError(
            redact_secret(f'Gemini request failed ({type(exc).__name__}).', secret),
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
        rpc_status, err_msg, reasons = _extract_error_fields(response)

        if _is_auth_error(status, rpc_status, err_msg, reasons):
            return ProviderAuthError(
                'Gemini rejected this API key. Check that the key is active in Google AI Studio and enabled for the Gemini API.',
                provider=self.provider_id,
                model=model,
                http_status=status,
            )
        if status == 429 or rpc_status == 'RESOURCE_EXHAUSTED':
            return ProviderRateLimitError(
                'Gemini rate-limited this request. Wait a moment and try again.',
                provider=self.provider_id,
                model=model,
                http_status=status,
                retry_after_seconds=parse_retry_after_header(response.headers),
            )
        if status in (408, 504) or rpc_status == 'DEADLINE_EXCEEDED':
            return ProviderTimeoutError(
                'The request to Gemini timed out before a complete reply arrived.',
                provider=self.provider_id,
                model=model,
                http_status=status,
                uncertain_cost=bool(billable),
            )
        if _is_model_unavailable(status, rpc_status, err_msg):
            alt_level, alt_model_id, alt_label = suggest_alternative_model(self.provider_id, level, model)
            offer = (
                f' You can switch to the {alt_label} level ({alt_model_id}) in AI assistant settings.'
                if alt_label and alt_model_id
                else ''
            )
            return ProviderModelUnavailableError(
                f'The selected Gemini model ({model}) is unavailable or retired on this account '
                f'(some models also require a paid Gemini API billing tier). '
                f'Reading Room did not substitute another model.{offer}',
                provider=self.provider_id,
                model=model,
                http_status=status,
                suggested_level=alt_level,
                suggested_model_id=alt_model_id,
                suggested_model_label=alt_label,
            )
        if status == 403 or rpc_status == 'PERMISSION_DENIED':
            return ProviderAuthError(
                'Gemini denied access for this API key. Check your Google AI Studio / Cloud project permissions and API billing status.',
                provider=self.provider_id,
                model=model,
                http_status=status,
            )
        if _is_context_too_long(status, err_msg):
            return ProviderContextTooLongError(
                'This request exceeded the selected Gemini model’s context limit. Shorten the message or start a new chat.',
                provider=self.provider_id,
                model=model,
                http_status=status,
            )
        if 300 <= status < 400:
            return ProviderNetworkError(
                'Gemini returned an unexpected redirect response and Reading Room refused to forward your API key.',
                provider=self.provider_id,
                model=model,
                uncertain_cost=False,
            )
        msg = redact_secret(
            f'Gemini returned an unexpected error (HTTP {status}).',
            secret,
        )
        return ProviderError(
            msg,
            provider=self.provider_id,
            model=model,
            retryable=status >= 500,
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
        """Non-billable connection and model-availability check via GET /v1beta/models."""
        checked_at = now()
        target_slug = _normalize_model_slug(model)
        client = self._open_client(timeout_seconds)
        headers = self._headers(api_key)
        try:
            try:
                list_resp = send_bounded_request(
                    client,
                    'GET',
                    '/models',
                    params={'pageSize': 100},
                    headers=headers,
                    provider_id=self.provider_id,
                    provider_label='Gemini',
                    model=model,
                )
            except Exception as exc:
                mapped = self._map_transport_exception(
                    exc, model=model, secret=api_key, billable=False
                )
                return map_connection_error_result(
                    mapped,
                    provider_id=self.provider_id,
                    provider_label='Gemini',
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
                    provider_label='Gemini',
                    model=model,
                    level=level,
                    checked_at=checked_at,
                )

            try:
                list_data = parse_json_response_object(
                    list_resp,
                    provider_id=self.provider_id,
                    provider_label='Gemini',
                    model=model,
                )
            except ProviderError as exc:
                return map_connection_error_result(
                    exc,
                    provider_id=self.provider_id,
                    provider_label='Gemini',
                    model=model,
                    level=level,
                    checked_at=checked_at,
                )

            listed_ids = _extract_listed_model_ids(list_data)
            if target_slug in listed_ids:
                return ConnectionTestResult(
                    ok=True,
                    outcome='ok',
                    provider=self.provider_id,
                    model=model,
                    level=level,
                    billable=False,
                    message=(
                        f'Connection verified (non-billable model check). '
                        f'Your Gemini key is valid and {model} is available on this account.'
                    ),
                    checked_at=checked_at,
                )

            encoded_slug = quote(target_slug, safe='')
            try:
                detail_resp = send_bounded_request(
                    client,
                    'GET',
                    f'/models/{encoded_slug}',
                    headers=headers,
                    provider_id=self.provider_id,
                    provider_label='Gemini',
                    model=model,
                )
            except Exception as exc:
                mapped = self._map_transport_exception(
                    exc, model=model, secret=api_key, billable=False
                )
                return map_connection_error_result(
                    mapped,
                    provider_id=self.provider_id,
                    provider_label='Gemini',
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
                        provider_label='Gemini',
                        model=model,
                    )
                except ProviderError as exc:
                    return map_connection_error_result(
                        exc,
                        provider_id=self.provider_id,
                        provider_label='Gemini',
                        model=model,
                        level=level,
                        checked_at=checked_at,
                        checking_model_detail=True,
                    )
                has_id = (
                    isinstance(detail_data.get('name'), str) and bool(detail_data['name'].strip())
                ) or (
                    isinstance(detail_data.get('baseModelId'), str)
                    and bool(detail_data['baseModelId'].strip())
                )
                if has_id and _supports_generate_content(detail_data):
                    return ConnectionTestResult(
                        ok=True,
                        outcome='ok',
                        provider=self.provider_id,
                        model=model,
                        level=level,
                        billable=False,
                        message=(
                            f'Connection verified (non-billable model check). '
                            f'Your Gemini key is valid and {model} is available on this account.'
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
                        provider_label='Gemini',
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
                    f'Your Gemini key was accepted, but the selected model ({model}) is not available on this account '
                    f'(it may be retired or require a paid API tier). '
                    f'Reading Room did not switch models automatically.{suggestion_text}'
                ),
                suggested_level=alt_level,
                suggested_model_id=alt_model_id,
                suggested_model_label=alt_label,
                checked_at=checked_at,
            )
        finally:
            close_client_safely(client, label='Gemini')

    def _build_generate_content_payload(self, request: CompletionRequest) -> dict[str, Any]:
        system_parts: list[str] = []
        if request.system_prompt and request.system_prompt.strip():
            system_parts.append(request.system_prompt.strip())

        contents: list[dict[str, Any]] = []
        tool_call_names: dict[str, str] = {}

        for msg in request.messages:
            if msg.role == 'system':
                if msg.content.strip():
                    system_parts.append(msg.content.strip())
            elif msg.role == 'user':
                _append_coalesced(contents, 'user', [{'text': msg.content}])
            elif msg.role == 'assistant':
                for tc in msg.tool_calls:
                    tool_call_names[tc.id] = tc.name

                own_continuations = [
                    cont for cont in msg.continuation_items if cont.provider == self.provider_id
                ]
                ordered_model_parts: list[dict[str, Any]] | None = None
                for cont in own_continuations:
                    if cont.payload.get('kind') == 'model_parts':
                        raw_saved_parts = cont.payload.get('parts')
                        if (
                            isinstance(raw_saved_parts, list)
                            and raw_saved_parts
                            and all(isinstance(item, dict) for item in raw_saved_parts)
                        ):
                            ordered_model_parts = copy.deepcopy(raw_saved_parts)
                            break

                if ordered_model_parts is not None:
                    for raw_part in ordered_model_parts:
                        fc_obj = raw_part.get('functionCall')
                        if isinstance(fc_obj, dict):
                            fc_id = fc_obj.get('id')
                            fc_name = fc_obj.get('name')
                            if isinstance(fc_id, str) and fc_id.strip() and isinstance(fc_name, str) and fc_name.strip():
                                tool_call_names.setdefault(fc_id.strip(), fc_name.strip())
                    parts = ordered_model_parts
                else:
                    leading_parts: list[dict[str, Any]] = []
                    text_thought_sig: str | None = None
                    fc_thought_sigs: dict[str, str] = {}
                    after_parts: dict[str, list[dict[str, Any]]] = {}

                    for cont in own_continuations:
                        kind = cont.payload.get('kind')
                        if kind == 'part' and isinstance(cont.payload.get('part'), dict):
                            if cont.after_tool_call_id is None:
                                leading_parts.append(copy.deepcopy(cont.payload['part']))
                            else:
                                after_parts.setdefault(cont.after_tool_call_id, []).append(
                                    copy.deepcopy(cont.payload['part'])
                                )
                        elif kind == 'text_thought_signature' and isinstance(
                            cont.payload.get('thoughtSignature'), str
                        ):
                            text_thought_sig = cont.payload['thoughtSignature']
                        elif (
                            kind == 'function_call_thought_signature'
                            and cont.after_tool_call_id is not None
                            and isinstance(cont.payload.get('thoughtSignature'), str)
                        ):
                            fc_thought_sigs[cont.after_tool_call_id] = cont.payload['thoughtSignature']

                    parts = list(leading_parts)
                    if msg.content:
                        text_part: dict[str, Any] = {'text': msg.content}
                        if text_thought_sig:
                            text_part['thoughtSignature'] = text_thought_sig
                        parts.append(text_part)

                    emitted_after_ids: set[str] = set()
                    for tc in msg.tool_calls:
                        fc_part: dict[str, Any] = {
                            'functionCall': {
                                'id': tc.id,
                                'name': tc.name,
                                'args': copy.deepcopy(tc.arguments),
                            }
                        }
                        if tc.id in fc_thought_sigs:
                            fc_part['thoughtSignature'] = fc_thought_sigs[tc.id]
                        parts.append(fc_part)
                        if tc.id in after_parts:
                            emitted_after_ids.add(tc.id)
                            parts.extend(after_parts[tc.id])

                    for call_id, extra_parts in after_parts.items():
                        if call_id not in emitted_after_ids:
                            parts.extend(extra_parts)

                if not parts:
                    raise ValueError(
                        'Assistant messages must include content, tool calls, or continuation state.'
                    )
                _append_coalesced(contents, 'model', parts)
            elif msg.role == 'tool':
                fn_name = (msg.tool_name or '').strip() or tool_call_names.get(msg.tool_call_id or '', '')
                if not fn_name:
                    raise ValueError(
                        'Gemini tool result messages require tool_name or a matching preceding tool call.'
                    )
                fn_resp: dict[str, Any] = {
                    'id': msg.tool_call_id,
                    'name': fn_name,
                    'response': _tool_output_to_object(msg.content),
                }
                _append_coalesced(contents, 'user', [{'functionResponse': fn_resp}])

        if not contents:
            raise ValueError('Completion request must include at least one non-system message.')

        generation_config: dict[str, Any] = {
            'maxOutputTokens': request.max_output_tokens,
        }
        if request.temperature is not None:
            generation_config['temperature'] = float(request.temperature)
        if request.structured_output is not None:
            generation_config['responseMimeType'] = 'application/json'
            generation_config['responseJsonSchema'] = copy.deepcopy(request.structured_output.schema)

        payload: dict[str, Any] = {
            'contents': contents,
            'generationConfig': generation_config,
        }
        if system_parts:
            payload['systemInstruction'] = {
                'parts': [{'text': '\n\n'.join(system_parts)}],
            }
        if request.tools:
            # Strictly client-defined function declarations; zero Gemini-only grounding,
            # search, URL context, code execution, file search, or computer use.
            payload['tools'] = [
                {
                    'functionDeclarations': [
                        {
                            'name': tool.name,
                            'description': tool.description,
                            'parametersJsonSchema': copy.deepcopy(tool.parameters),
                        }
                        for tool in request.tools
                    ]
                }
            ]
            if request.tool_choice == 'none':
                payload['toolConfig'] = {'functionCallingConfig': {'mode': 'NONE'}}
        return payload

    def validate_request(self, request: CompletionRequest) -> None:
        """Validate locally that ``request`` can be serialized for Gemini without network calls."""
        _normalize_model_slug(request.model)
        self._build_generate_content_payload(request)

    def complete(
        self,
        request: CompletionRequest,
        *,
        api_key: str,
    ) -> CompletionResponse:
        """Execute one cross-provider chat/tool/structured turn against Gemini generateContent."""
        model_slug = _normalize_model_slug(request.model)
        payload = self._build_generate_content_payload(request)
        info = get_provider_info(self.provider_id)
        inferred_level = infer_curated_level(info, model_slug)
        encoded_slug = quote(model_slug, safe='')
        client = self._open_client(request.timeout_seconds)
        try:
            try:
                response = send_bounded_request(
                    client,
                    'POST',
                    f'/models/{encoded_slug}:generateContent',
                    headers=self._headers(api_key),
                    json_body=payload,
                    provider_id=self.provider_id,
                    provider_label='Gemini',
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
            close_client_safely(client, label='Gemini')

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
            provider_label='Gemini',
            model=request.model,
        )

        reported_model = (
            data['modelVersion'].strip()
            if isinstance(data.get('modelVersion'), str) and data['modelVersion'].strip()
            else request.model
        )

        candidates = data.get('candidates')
        prompt_feedback = data.get('promptFeedback') if isinstance(data.get('promptFeedback'), dict) else {}
        block_reason = prompt_feedback.get('blockReason')
        usage = _extract_usage(data.get('usageMetadata'))
        if not isinstance(candidates, list) or not candidates:
            if isinstance(block_reason, str) and block_reason.strip():
                usage_blocked = _extract_usage(data.get('usageMetadata'), allow_zero_candidates=True)
                return CompletionResponse(
                    provider=self.provider_id,
                    model=reported_model,
                    requested_model=request.model,
                    text='',
                    refusal=f'Gemini blocked this request ({block_reason.strip()}).',
                    tool_calls=(),
                    continuation_items=(),
                    structured_data=None,
                    finish_reason='content_filter',
                    usage=usage_blocked,
                )
            raise ProviderResponseError(
                'Gemini returned no response candidates.',
                provider=self.provider_id,
                model=request.model,
                usage=usage,
            )

        candidate = candidates[0]
        if not isinstance(candidate, dict):
            raise ProviderResponseError(
                'Gemini returned a malformed candidate object.',
                provider=self.provider_id,
                model=request.model,
                usage=usage,
            )

        raw_finish = candidate.get('finishReason')
        finish_upper = raw_finish.upper() if isinstance(raw_finish, str) else ''
        if finish_upper in {'MALFORMED_FUNCTION_CALL', 'UNEXPECTED_TOOL_CALL'}:
            raise ProviderResponseError(
                'Gemini returned a malformed tool call.',
                provider=self.provider_id,
                model=request.model,
                usage=usage,
            )

        is_truncated = finish_upper == 'MAX_TOKENS'
        is_filtered = finish_upper in _FILTERED_FINISH_REASONS
        if is_filtered and not usage.complete:
            usage = _extract_usage(data.get('usageMetadata'), allow_zero_candidates=True)

        content_obj = candidate.get('content')
        raw_parts = content_obj.get('parts') if isinstance(content_obj, dict) else []
        if raw_parts is None:
            parts_list: list[Any] = []
        elif isinstance(raw_parts, list):
            parts_list = raw_parts
        else:
            raise ProviderResponseError(
                'Gemini returned a malformed candidate parts list.',
                provider=self.provider_id,
                model=request.model,
                usage=usage,
            )

        return self._parse_candidate_parts(
            request,
            parts_list,
            reported_model=reported_model,
            usage=usage,
            finish_upper=finish_upper,
        )

    def _parse_candidate_parts(
        self,
        request: CompletionRequest,
        parts_list: list[Any],
        *,
        reported_model: str,
        usage: TokenUsage,
        finish_upper: str,
        streamed_text: str | None = None,
    ) -> CompletionResponse:
        is_truncated = finish_upper == 'MAX_TOKENS'
        is_filtered = finish_upper in _FILTERED_FINISH_REASONS

        text_parts: list[str] = []
        tool_calls: list[ToolCall] = []
        raw_replay_parts: list[dict[str, Any]] = []
        needs_raw_replay = False

        for part in parts_list:
            if not isinstance(part, dict):
                continue
            if part.get('thought') is True:
                if is_truncated or is_filtered:
                    continue
                try:
                    check_json_depth(part)
                except ValueError as exc:
                    raise ProviderResponseError(
                        'Gemini returned an overly nested or malformed thought part.',
                        provider=self.provider_id,
                        model=request.model,
                        usage=usage,
                    ) from exc
                raw_replay_parts.append(copy.deepcopy(part))
                needs_raw_replay = True
                continue

            if 'functionCall' in part:
                if is_truncated or is_filtered:
                    continue
                fc = part.get('functionCall')
                if not isinstance(fc, dict):
                    raise ProviderResponseError(
                        'Gemini returned a malformed tool call.',
                        provider=self.provider_id,
                        model=request.model,
                        usage=usage,
                    )
                name = fc.get('name')
                if not isinstance(name, str) or not name.strip():
                    raise ProviderResponseError(
                        'Gemini returned a malformed tool call.',
                        provider=self.provider_id,
                        model=request.model,
                        usage=usage,
                    )
                raw_args = fc.get('args')
                if raw_args is None:
                    args: dict[str, Any] = {}
                elif isinstance(raw_args, dict):
                    args = raw_args
                else:
                    raise ProviderResponseError(
                        f'Gemini returned non-object arguments for tool {name}.',
                        provider=self.provider_id,
                        model=request.model,
                        usage=usage,
                    )
                raw_id = fc.get('id')
                call_id = (
                    raw_id.strip()
                    if isinstance(raw_id, str) and raw_id.strip()
                    else f'gemini_call_{len(tool_calls) + 1}'
                )
                try:
                    check_json_depth(part)
                    raw_args_str = json.dumps(args, ensure_ascii=False)
                    tool_calls.append(
                        ToolCall(
                            id=call_id,
                            name=name,
                            arguments=args,
                            raw_arguments=raw_args_str,
                        )
                    )
                except ValueError as exc:
                    raise ProviderResponseError(
                        f'Gemini returned an invalid tool call ({exc}).',
                        provider=self.provider_id,
                        model=request.model,
                        usage=usage,
                    ) from exc
                raw_replay_parts.append(copy.deepcopy(part))
                thought_sig = part.get('thoughtSignature')
                if isinstance(thought_sig, str) and thought_sig.strip():
                    needs_raw_replay = True
                continue

            if 'text' in part and isinstance(part.get('text'), str):
                if part['text']:
                    text_parts.append(part['text'])
                if not is_truncated and not is_filtered:
                    try:
                        check_json_depth(part)
                    except ValueError as exc:
                        raise ProviderResponseError(
                            'Gemini returned an overly nested or malformed text part.',
                            provider=self.provider_id,
                            model=request.model,
                            usage=usage,
                        ) from exc
                    raw_replay_parts.append(copy.deepcopy(part))
                    thought_sig = part.get('thoughtSignature')
                    if isinstance(thought_sig, str) and thought_sig.strip():
                        needs_raw_replay = True

        continuation_items: list[ProviderContinuationItem] = []
        if (
            not is_truncated
            and not is_filtered
            and raw_replay_parts
            and (needs_raw_replay or (text_parts and tool_calls))
        ):
            try:
                continuation_items.append(
                    ProviderContinuationItem(
                        provider=self.provider_id,
                        payload={'kind': 'model_parts', 'parts': raw_replay_parts},
                    )
                )
            except ValueError as exc:
                raise ProviderResponseError(
                    'Gemini returned an overly nested or malformed continuation payload.',
                    provider=self.provider_id,
                    model=request.model,
                    usage=usage,
                ) from exc

        text = streamed_text if streamed_text is not None else '\n'.join(text_parts)
        refusal_text: str | None = None
        finish_reason: FinishReason

        if is_truncated:
            tool_calls = []
            continuation_items = []
            finish_reason = 'length'
        elif is_filtered:
            tool_calls = []
            continuation_items = []
            finish_reason = 'content_filter'
            refusal_text = text.strip() or f'Gemini filtered this response ({finish_upper}).'
        elif tool_calls:
            finish_reason = 'tool_calls'
        elif finish_upper == 'STOP':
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
                    'Gemini returned an empty structured response.',
                    provider=self.provider_id,
                    model=request.model,
                    usage=usage,
                )
            try:
                structured_data = loads_strict_json(text)
            except ValueError as exc:
                raise ProviderResponseError(
                    'Gemini returned malformed JSON for the requested structured output.',
                    provider=self.provider_id,
                    model=request.model,
                    usage=usage,
                ) from exc
            if not isinstance(structured_data, dict):
                raise ProviderResponseError(
                    'Gemini structured output must be a JSON object.',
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
        """Stream one conversation turn (with or without function tools) via Gemini streamGenerateContent SSE."""
        if request.structured_output is not None:
            return self.complete(request, api_key=api_key)
        model_slug = _normalize_model_slug(request.model)
        payload = self._build_generate_content_payload(request)
        info = get_provider_info(self.provider_id)
        inferred_level = infer_curated_level(info, model_slug)
        encoded_slug = quote(model_slug, safe='')
        client = self._open_client(request.timeout_seconds)
        headers = {**self._headers(api_key), 'Accept': 'text/event-stream'}
        text_parts: list[str] = []
        collected_parts: list[dict[str, Any]] = []
        reported_model = request.model
        last_usage_meta: dict[str, Any] | None = None
        last_finish_upper = ''
        block_reason: str | None = None
        saw_any_chunk = False
        saw_candidate = False
        try:
            try:
                for item in iter_sse_events(
                    client,
                    'POST',
                    f'/models/{encoded_slug}:streamGenerateContent',
                    headers=headers,
                    params={'alt': 'sse'},
                    json_body=payload,
                    cancel_event=cancel_event,
                    register_close_hook=register_close_hook,
                    provider_id=self.provider_id,
                    provider_label='Gemini',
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
                    if not raw_data or raw_data == '[DONE]':
                        continue
                    try:
                        obj = loads_strict_json(raw_data)
                    except ValueError as exc:
                        raise ProviderResponseError(
                            'Gemini returned an unreadable streaming event.',
                            provider=self.provider_id,
                            model=request.model,
                            usage=None,
                            uncertain_cost=True,
                        ) from exc
                    if not isinstance(obj, dict):
                        continue
                    if isinstance(obj.get('error'), dict):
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
                    saw_any_chunk = True
                    if isinstance(obj.get('modelVersion'), str) and obj['modelVersion'].strip():
                        reported_model = obj['modelVersion'].strip()
                    if isinstance(obj.get('usageMetadata'), dict):
                        last_usage_meta = obj['usageMetadata']
                    pf = obj.get('promptFeedback')
                    if isinstance(pf, dict) and isinstance(pf.get('blockReason'), str) and pf['blockReason'].strip():
                        block_reason = pf['blockReason'].strip()
                    candidates = obj.get('candidates')
                    if isinstance(candidates, list) and candidates and isinstance(candidates[0], dict):
                        saw_candidate = True
                        cand = candidates[0]
                        raw_fin = cand.get('finishReason')
                        if isinstance(raw_fin, str) and raw_fin.strip():
                            last_finish_upper = raw_fin.strip().upper()
                        content_obj = cand.get('content')
                        raw_parts = content_obj.get('parts') if isinstance(content_obj, dict) else []
                        if isinstance(raw_parts, list):
                            for part in raw_parts:
                                if not isinstance(part, dict):
                                    continue
                                collected_parts.append(copy.deepcopy(part))
                                if part.get('thought') is True:
                                    continue
                                chunk = part.get('text')
                                if isinstance(chunk, str) and chunk:
                                    text_parts.append(chunk)
                                    on_delta(chunk)
            except StreamCancelledSignal:
                raise ChatRequestCancelledError(
                    'Stopped while streaming from Gemini.',
                    dispatched=True,
                    partial_text=''.join(text_parts),
                    usage=None,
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
            close_client_safely(client, label='Gemini stream')

        if not saw_any_chunk:
            raise ProviderResponseError(
                'Gemini stream ended before returning any response chunks.',
                provider=self.provider_id,
                model=request.model,
                usage=None,
                uncertain_cost=True,
            )

        if not saw_candidate:
            if block_reason:
                usage_blocked = _extract_usage(last_usage_meta, allow_zero_candidates=True)
                return CompletionResponse(
                    provider=self.provider_id,
                    model=reported_model,
                    requested_model=request.model,
                    text='',
                    refusal=f'Gemini blocked this request ({block_reason}).',
                    tool_calls=(),
                    continuation_items=(),
                    structured_data=None,
                    finish_reason='content_filter',
                    usage=usage_blocked,
                )
            raise ProviderResponseError(
                'Gemini returned no response candidates.',
                provider=self.provider_id,
                model=request.model,
                usage=_extract_usage(last_usage_meta),
            )

        if not last_finish_upper:
            raise ProviderResponseError(
                'Gemini stream ended before returning a finish reason.',
                provider=self.provider_id,
                model=request.model,
                usage=None,
                uncertain_cost=True,
            )

        is_filtered = last_finish_upper in _FILTERED_FINISH_REASONS
        usage = _extract_usage(last_usage_meta)
        if is_filtered and not usage.complete:
            usage = _extract_usage(last_usage_meta, allow_zero_candidates=True)
        return self._parse_candidate_parts(
            request,
            collected_parts,
            reported_model=reported_model,
            usage=usage,
            finish_upper=last_finish_upper,
            streamed_text=''.join(text_parts),
        )
