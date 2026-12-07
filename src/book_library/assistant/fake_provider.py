"""Deterministic fake provider adapter for tests and local browser fixtures.

Makes zero network calls, never stores raw API keys in recorded snapshots, and
can simulate valid connections, rejected keys, unavailable models, network
failures, multi-step tool calls, structured outputs, usage counts, and every
typed error.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import json
import threading
from typing import Any, Callable, Iterable

from ..storage import now
from .catalog import get_provider_info
from .keychain import key_last_four
from .provider import (
    ChatRequestCancelledError,
    CompletionRequest,
    CompletionResponse,
    ConnectionTestResult,
    ProviderAuthError,
    ProviderError,
    ProviderModelUnavailableError,
    ProviderNetworkError,
    ProviderRateLimitError,
    ProviderTimeoutError,
    TokenUsage,
    ToolCall,
    suggest_alternative_model,
)


@dataclass
class FakeAssistantProvider:
    """Deterministic in-memory ProviderAdapter for zero-network tests."""

    provider_id: str = 'openai'
    valid_keys: set[str] | None = None
    reject_all_keys: bool = False
    available_models: set[str] | None = None
    network_unavailable: bool = False
    timeout_on_connect: bool = False
    rate_limited: bool = False
    default_reply_text: str = 'Synthetic fake assistant response.'
    default_usage: TokenUsage = field(
        default_factory=lambda: TokenUsage(input_tokens=42, output_tokens=18, total_tokens=60)
    )
    scripted_responses: deque[CompletionResponse | Exception] = field(default_factory=deque)
    calls: list[dict[str, Any]] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    def queue_response(self, item: CompletionResponse | Exception) -> None:
        with self._lock:
            self.scripted_responses.append(item)

    def queue_responses(self, items: Iterable[CompletionResponse | Exception]) -> None:
        with self._lock:
            for item in items:
                self.scripted_responses.append(item)

    def _provider_label(self) -> str:
        try:
            return get_provider_info(self.provider_id).display_name
        except ValueError:
            return self.provider_id or 'Provider'

    def _default_available_models(self) -> set[str]:
        if self.available_models is not None:
            return set(self.available_models)
        info = get_provider_info(self.provider_id)
        return {m.model_id for m in info.levels.values()}

    def _is_key_accepted(self, api_key: str) -> bool:
        if self.reject_all_keys:
            return False
        if not isinstance(api_key, str) or not api_key.strip():
            return False
        if self.valid_keys is not None:
            return api_key in self.valid_keys
        return True

    def test_connection(
        self,
        *,
        api_key: str,
        model: str,
        level: str = 'everyday',
        timeout_seconds: float = 15.0,
    ) -> ConnectionTestResult:
        checked_at = now()
        provider_label = self._provider_label()
        with self._lock:
            self.calls.append({
                'kind': 'test_connection',
                'provider': self.provider_id,
                'model': model,
                'level': level,
                'billable': False,
                'key_last_four': key_last_four(api_key),
            })
        if self.timeout_on_connect:
            return ConnectionTestResult(
                ok=False,
                outcome='timeout',
                provider=self.provider_id,
                model=model,
                level=level,
                billable=False,
                message=f'Timed out while reaching {provider_label}. Check your internet connection and try again.',
                checked_at=checked_at,
            )
        if self.network_unavailable:
            return ConnectionTestResult(
                ok=False,
                outcome='network_unavailable',
                provider=self.provider_id,
                model=model,
                level=level,
                billable=False,
                message=f'Could not reach {provider_label} over the network. Check your internet connection and try again.',
                checked_at=checked_at,
            )
        if not self._is_key_accepted(api_key):
            return ConnectionTestResult(
                ok=False,
                outcome='key_rejected',
                provider=self.provider_id,
                model=model,
                level=level,
                billable=False,
                message=f'{provider_label} rejected this API key. Check that the key is active and enabled for API use.',
                checked_at=checked_at,
            )
        if self.rate_limited:
            return ConnectionTestResult(
                ok=False,
                outcome='rate_limited',
                provider=self.provider_id,
                model=model,
                level=level,
                billable=False,
                message=f'{provider_label} rate-limited this connection check. Wait a moment and try again.',
                checked_at=checked_at,
            )
        available = self._default_available_models()
        if model not in available:
            alt_level, alt_model_id, alt_label = suggest_alternative_model(self.provider_id, level, model)
            if alt_model_id and alt_label:
                in_list_note = (
                    f'{alt_label} ({alt_model_id}) is available on this account'
                    if alt_model_id in available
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
                    f'Your {provider_label} key was accepted, but the selected model ({model}) is not available on this account '
                    f'(it may be retired or require different model access). '
                    f'Reading Room did not switch models automatically.{suggestion_text}'
                ),
                suggested_level=alt_level,
                suggested_model_id=alt_model_id,
                suggested_model_label=alt_label,
                checked_at=checked_at,
            )
        return ConnectionTestResult(
            ok=True,
            outcome='ok',
            provider=self.provider_id,
            model=model,
            level=level,
            billable=False,
            message=(
                f'Connection verified (non-billable model check). '
                f'Your {provider_label} key is valid and {model} is available on this account.'
            ),
            checked_at=checked_at,
        )

    def complete(
        self,
        request: CompletionRequest,
        *,
        api_key: str,
    ) -> CompletionResponse:
        with self._lock:
            # Never record the raw API key in call logs.
            self.calls.append({
                'kind': 'complete',
                'provider': self.provider_id,
                'model': request.model,
                'message_count': len(request.messages),
                'tool_names': [t.name for t in request.tools],
                'structured_output': request.structured_output.name if request.structured_output else None,
                'max_output_tokens': request.max_output_tokens,
                'key_last_four': key_last_four(api_key),
            })
            scripted = self.scripted_responses.popleft() if self.scripted_responses else None

        provider_label = self._provider_label()
        if self.timeout_on_connect:
            raise ProviderTimeoutError(
                f'The request to {provider_label} timed out before a complete reply arrived.',
                provider=self.provider_id,
                model=request.model,
            )
        if self.network_unavailable:
            raise ProviderNetworkError(
                f'Could not reach {provider_label} over the network. Check your internet connection and try again.',
                provider=self.provider_id,
                model=request.model,
            )
        if not self._is_key_accepted(api_key):
            raise ProviderAuthError(
                f'{provider_label} rejected this API key. Check that the key is active and enabled for API use.',
                provider=self.provider_id,
                model=request.model,
                http_status=401,
            )
        if self.rate_limited:
            raise ProviderRateLimitError(
                f'{provider_label} rate-limited this request. Wait a moment and try again.',
                provider=self.provider_id,
                model=request.model,
                http_status=429,
                retry_after_seconds=5.0,
            )
        if scripted is not None:
            if isinstance(scripted, Exception):
                raise scripted
            return scripted

        available = self._default_available_models()
        if request.model not in available:
            info = get_provider_info(self.provider_id)
            inferred_level = (
                'everyday'
                if request.model == info.levels['everyday'].model_id
                else 'careful'
                if request.model == info.levels['careful'].model_id
                else 'custom'
            )
            alt_level, alt_model_id, alt_label = suggest_alternative_model(
                self.provider_id, inferred_level, request.model
            )
            raise ProviderModelUnavailableError(
                f'The selected {provider_label} model ({request.model}) is unavailable or retired on this account. '
                f'Reading Room did not substitute another model.',
                provider=self.provider_id,
                model=request.model,
                http_status=404,
                suggested_level=alt_level,
                suggested_model_id=alt_model_id,
                suggested_model_label=alt_label,
            )

        if request.structured_output is not None:
            props = request.structured_output.schema.get('properties', {})
            synthetic: dict[str, Any] = {}
            if isinstance(props, dict):
                for key, spec in props.items():
                    kind = spec.get('type') if isinstance(spec, dict) else 'string'
                    if kind == 'boolean':
                        synthetic[key] = True
                    elif kind == 'integer':
                        synthetic[key] = 1
                    elif kind == 'number':
                        synthetic[key] = 1.0
                    elif kind == 'array':
                        synthetic[key] = []
                    elif kind == 'object':
                        synthetic[key] = {}
                    else:
                        synthetic[key] = 'synthetic'
            return CompletionResponse(
                provider=self.provider_id,
                model=request.model,
                requested_model=request.model,
                text=json.dumps(synthetic, ensure_ascii=False),
                structured_data=synthetic,
                finish_reason='stop',
                usage=self.default_usage,
            )

        return CompletionResponse(
            provider=self.provider_id,
            model=request.model,
            requested_model=request.model,
            text=self.default_reply_text,
            tool_calls=(),
            structured_data=None,
            finish_reason='stop',
            usage=self.default_usage,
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
        del register_close_hook
        if cancel_event is not None and cancel_event.is_set():
            raise ChatRequestCancelledError(
                'Stopped before streaming.',
                dispatched=True,
                partial_text='',
                usage=None,
                reported_model=request.model,
            )
        response = self.complete(request, api_key=api_key)
        if response.tool_calls:
            return response
        text = response.text or ''
        if text:
            midpoint = max(1, len(text) // 2)
            chunks = [text[:midpoint], text[midpoint:]] if len(text) > 1 else [text]
            collected: list[str] = []
            for chunk in chunks:
                if not chunk:
                    continue
                if cancel_event is not None and cancel_event.is_set():
                    raise ChatRequestCancelledError(
                        'Stopped mid-stream.',
                        dispatched=True,
                        partial_text=''.join(collected),
                        usage=response.usage if response.usage.complete else None,
                        reported_model=response.model,
                    )
                collected.append(chunk)
                on_delta(chunk)
        return response


def make_tool_call_response(
    *,
    model: str,
    calls: list[ToolCall],
    provider: str = 'openai',
    usage: TokenUsage | None = None,
) -> CompletionResponse:
    """Helper for tests constructing deterministic tool-calling turns."""
    return CompletionResponse(
        provider=provider,
        model=model,
        requested_model=model,
        text='',
        tool_calls=tuple(calls),
        structured_data=None,
        finish_reason='tool_calls',
        usage=usage or TokenUsage(input_tokens=50, output_tokens=20, total_tokens=70),
    )
