"""Cross-provider AI assistant adapter interface, typed messages, and typed errors.

Only capabilities shared across OpenAI, Anthropic Claude, and Google Gemini are
exposed here: chat turns, function tool definitions and tool calls, strict
structured JSON output, token usage reporting, non-billable connection checks,
and typed errors. Provider-only features (hosted search, grounding, file stores,
computer use) stay off.
"""
from __future__ import annotations

import contextlib
import contextvars
import copy
from dataclasses import dataclass, field
import json
import math
import re
from typing import Any, Literal, Protocol, Sequence

from .catalog import get_provider_info, other_curated_level, validate_custom_model_id

MessageRole = Literal['system', 'user', 'assistant', 'tool']
FinishReason = Literal['stop', 'tool_calls', 'length', 'content_filter', 'refusal', 'unknown']
ConnectionOutcome = Literal[
    'ok',
    'key_rejected',
    'model_unavailable',
    'network_unavailable',
    'rate_limited',
    'timeout',
    'provider_error',
    'not_configured',
]

_TOOL_NAME_RE = re.compile(r'^[A-Za-z][A-Za-z0-9_-]{0,63}$')
MAX_JSON_DEPTH = 64
MAX_OUTPUT_TOKENS_CEILING = 128_000


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f'Unsupported JSON constant {token!r}.')


def check_json_depth(value: Any, *, max_depth: int = MAX_JSON_DEPTH) -> None:
    """Iteratively guard JSON nesting depth (Python 3.15 iterative _json safe)."""
    stack: list[tuple[Any, int]] = [(value, 0)]
    while stack:
        current, depth = stack.pop()
        if depth > max_depth:
            raise ValueError(f'JSON nesting exceeds the maximum depth of {max_depth}.')
        if isinstance(current, dict):
            next_depth = depth + 1
            for item in current.values():
                if isinstance(item, (dict, list)):
                    stack.append((item, next_depth))
        elif isinstance(current, list):
            next_depth = depth + 1
            for item in current:
                if isinstance(item, (dict, list)):
                    stack.append((item, next_depth))


def loads_strict_json(raw: str, *, max_depth: int = MAX_JSON_DEPTH) -> Any:
    """Parse JSON rejecting NaN/Infinity and overly nested payloads."""
    if not isinstance(raw, str):
        raise ValueError('Expected JSON text.')
    # Fast structural bracket-depth pre-check before json.loads to defeat deep
    # adversarial payloads even when CPython's C _json parser is iterative.
    depth = 0
    in_string = False
    escaped = False
    for ch in raw:
        if in_string:
            if escaped:
                escaped = False
            elif ch == '\\':
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch in ('{', '['):
            depth += 1
            if depth > max_depth:
                raise ValueError(f'JSON nesting exceeds the maximum depth of {max_depth}.')
        elif ch in ('}', ']'):
            depth = max(0, depth - 1)
    try:
        parsed = json.loads(raw, parse_constant=_reject_json_constant)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise ValueError('Provider returned invalid JSON.') from exc
    check_json_depth(parsed, max_depth=max_depth)
    return parsed


class AssistantDisabledError(RuntimeError):
    """Raised when an assistant completion is attempted while the assistant is turned off."""

    code = 'assistant_disabled'


class AssistantBudgetRequiredError(RuntimeError):
    """Raised when a billable assistant completion is attempted without an active budget reservation."""

    code = 'assistant_budget_required'


class ProviderError(RuntimeError):
    """Base typed error raised by provider adapters. Never includes credentials."""

    code: str = 'provider_error'

    def __init__(
        self,
        message: str,
        *,
        provider: str = '',
        model: str = '',
        retryable: bool = False,
        http_status: int | None = None,
        uncertain_cost: bool = False,
        usage: TokenUsage | None = None,
    ) -> None:
        super().__init__(message)
        self.user_message = message
        self.provider = provider
        self.model = model
        self.retryable = bool(retryable)
        self.http_status = http_status
        self.uncertain_cost = bool(uncertain_cost)
        self.usage = usage


class ProviderAuthError(ProviderError):
    code = 'authentication'


class ProviderRateLimitError(ProviderError):
    code = 'rate_limit'

    def __init__(
        self,
        message: str,
        *,
        provider: str = '',
        model: str = '',
        http_status: int | None = 429,
        retry_after_seconds: float | None = None,
    ) -> None:
        super().__init__(
            message,
            provider=provider,
            model=model,
            retryable=True,
            http_status=http_status,
            uncertain_cost=False,
        )
        self.retry_after_seconds = retry_after_seconds


class ProviderModelUnavailableError(ProviderError):
    code = 'model_unavailable'

    def __init__(
        self,
        message: str,
        *,
        provider: str = '',
        model: str = '',
        http_status: int | None = 404,
        suggested_level: str | None = None,
        suggested_model_id: str | None = None,
        suggested_model_label: str | None = None,
    ) -> None:
        super().__init__(
            message,
            provider=provider,
            model=model,
            retryable=False,
            http_status=http_status,
            uncertain_cost=False,
        )
        self.requested_model = model
        self.suggested_level = suggested_level
        self.suggested_model_id = suggested_model_id
        self.suggested_model_label = suggested_model_label


class ProviderContextTooLongError(ProviderError):
    code = 'context_too_long'


class ProviderTimeoutError(ProviderError):
    code = 'timeout'

    def __init__(
        self,
        message: str,
        *,
        provider: str = '',
        model: str = '',
        http_status: int | None = None,
        uncertain_cost: bool = True,
    ) -> None:
        super().__init__(
            message,
            provider=provider,
            model=model,
            retryable=True,
            http_status=http_status,
            uncertain_cost=uncertain_cost,
        )


class ProviderNetworkError(ProviderError):
    code = 'network_unavailable'

    def __init__(
        self,
        message: str,
        *,
        provider: str = '',
        model: str = '',
        uncertain_cost: bool = False,
    ) -> None:
        super().__init__(
            message,
            provider=provider,
            model=model,
            retryable=True,
            http_status=None,
            uncertain_cost=uncertain_cost,
        )


class ProviderResponseError(ProviderError):
    code = 'invalid_response'

    def __init__(
        self,
        message: str,
        *,
        provider: str = '',
        model: str = '',
        retryable: bool = False,
        http_status: int | None = None,
        usage: TokenUsage | None = None,
        uncertain_cost: bool | None = None,
    ) -> None:
        resolved_uncertain = (
            (usage is None or not usage.complete)
            if uncertain_cost is None
            else bool(uncertain_cost)
        )
        super().__init__(
            message,
            provider=provider,
            model=model,
            retryable=retryable,
            http_status=http_status,
            uncertain_cost=resolved_uncertain,
            usage=usage,
        )


class ChatRequestCancelledError(Exception):
    """Raised when an active assistant chat request is stopped by the user."""

    def __init__(
        self,
        message: str = 'Stopped by user.',
        *,
        dispatched: bool = False,
        partial_text: str = '',
        usage: TokenUsage | None = None,
        reported_model: str = '',
    ) -> None:
        super().__init__(message)
        self.dispatched = bool(dispatched)
        self.partial_text = partial_text
        self.usage = usage
        self.reported_model = reported_model


@dataclass(frozen=True)
class ToolDefinition:
    name: str
    description: str
    parameters: dict[str, Any] = field(default_factory=lambda: {'type': 'object', 'properties': {}})

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not _TOOL_NAME_RE.fullmatch(self.name):
            raise ValueError('Tool name must start with a letter and use 1–64 letters, digits, underscores, or hyphens.')
        if not isinstance(self.description, str) or not self.description.strip():
            raise ValueError(f'Tool {self.name!r} requires a non-empty description.')
        if not isinstance(self.parameters, dict) or self.parameters.get('type') != 'object':
            raise ValueError(f'Tool {self.name!r} parameters must be a JSON Schema object.')
        check_json_depth(self.parameters)


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]
    raw_arguments: str = ''

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or not self.id.strip():
            raise ValueError('Tool call id must be a non-empty string.')
        if not isinstance(self.name, str) or not _TOOL_NAME_RE.fullmatch(self.name):
            raise ValueError('Tool call name is invalid.')
        if not isinstance(self.arguments, dict):
            raise ValueError('Tool call arguments must be a JSON object.')


@dataclass(frozen=True)
class ProviderContinuationItem:
    """Opaque provider continuation item (such as encrypted reasoning) carried across stateless turns."""

    provider: str
    payload: dict[str, Any]
    after_tool_call_id: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.provider, str) or not self.provider.strip():
            raise ValueError('ProviderContinuationItem.provider must be a non-empty string.')
        if not isinstance(self.payload, dict):
            raise ValueError('ProviderContinuationItem.payload must be a JSON object.')
        check_json_depth(self.payload)
        object.__setattr__(self, 'payload', copy.deepcopy(self.payload))
        if self.after_tool_call_id is not None and (
            not isinstance(self.after_tool_call_id, str) or not self.after_tool_call_id.strip()
        ):
            raise ValueError('ProviderContinuationItem.after_tool_call_id must be a non-empty string or None.')


@dataclass(frozen=True)
class ChatMessage:
    role: MessageRole
    content: str = ''
    tool_calls: tuple[ToolCall, ...] = ()
    tool_call_id: str | None = None
    tool_name: str | None = None
    continuation_items: tuple[ProviderContinuationItem, ...] = ()

    def __post_init__(self) -> None:
        if self.role not in ('system', 'user', 'assistant', 'tool'):
            raise ValueError(f'Unsupported message role: {self.role!r}.')
        if not isinstance(self.content, str):
            raise ValueError('Message content must be a string.')
        if not isinstance(self.tool_calls, tuple):
            object.__setattr__(self, 'tool_calls', tuple(self.tool_calls))
        if not isinstance(self.continuation_items, tuple):
            object.__setattr__(self, 'continuation_items', tuple(self.continuation_items))
        for item in self.continuation_items:
            if not isinstance(item, ProviderContinuationItem):
                raise ValueError('Message continuation_items must be ProviderContinuationItem instances.')
        if self.role == 'tool' and (not isinstance(self.tool_call_id, str) or not self.tool_call_id.strip()):
            raise ValueError('Tool result messages require a non-empty tool_call_id.')
        if self.tool_calls and self.role != 'assistant':
            raise ValueError('Only assistant messages may include tool calls.')
        if self.continuation_items and self.role != 'assistant':
            raise ValueError('Only assistant messages may include continuation items.')


@dataclass(frozen=True)
class StructuredOutputSchema:
    name: str
    schema: dict[str, Any]
    description: str = ''

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not _TOOL_NAME_RE.fullmatch(self.name):
            raise ValueError('Structured output schema name must be a valid identifier (1–64 characters).')
        if not isinstance(self.schema, dict) or self.schema.get('type') != 'object':
            raise ValueError('Structured output schema must be a JSON Schema object.')
        check_json_depth(self.schema)


@dataclass(frozen=True)
class CompletionRequest:
    model: str
    messages: tuple[ChatMessage, ...]
    system_prompt: str | None = None
    tools: tuple[ToolDefinition, ...] = ()
    tool_choice: Literal['auto', 'none'] | None = None
    structured_output: StructuredOutputSchema | None = None
    max_output_tokens: int = 4096
    temperature: float | None = None
    timeout_seconds: float = 60.0

    def __post_init__(self) -> None:
        validate_custom_model_id(self.model)
        if not isinstance(self.messages, tuple):
            object.__setattr__(self, 'messages', tuple(self.messages))
        if not isinstance(self.tools, tuple):
            object.__setattr__(self, 'tools', tuple(self.tools))
        if not self.messages:
            raise ValueError('Completion request requires at least one message.')
        for msg in self.messages:
            if not isinstance(msg, ChatMessage):
                raise ValueError('Completion request messages must be ChatMessage instances.')
        seen_tools: set[str] = set()
        for tool in self.tools:
            if not isinstance(tool, ToolDefinition):
                raise ValueError('Completion request tools must be ToolDefinition instances.')
            if tool.name in seen_tools:
                raise ValueError(f'Duplicate tool definition name: {tool.name!r}.')
            seen_tools.add(tool.name)
        if self.tool_choice is not None and self.tool_choice not in ('auto', 'none'):
            raise ValueError("tool_choice must be 'auto', 'none', or None.")
        if self.structured_output is not None and not isinstance(self.structured_output, StructuredOutputSchema):
            raise ValueError('structured_output must be a StructuredOutputSchema instance.')
        if type(self.max_output_tokens) is not int or not 1 <= self.max_output_tokens <= MAX_OUTPUT_TOKENS_CEILING:
            raise ValueError(f'max_output_tokens must be an integer between 1 and {MAX_OUTPUT_TOKENS_CEILING}.')
        if self.temperature is not None:
            if isinstance(self.temperature, bool) or not isinstance(self.temperature, (int, float)):
                raise ValueError('temperature must be a finite number between 0 and 2.')
            if not math.isfinite(self.temperature) or not 0.0 <= float(self.temperature) <= 2.0:
                raise ValueError('temperature must be a finite number between 0 and 2.')
        if isinstance(self.timeout_seconds, bool) or not isinstance(self.timeout_seconds, (int, float)):
            raise ValueError('timeout_seconds must be a positive finite number.')
        if not math.isfinite(self.timeout_seconds) or float(self.timeout_seconds) <= 0:
            raise ValueError('timeout_seconds must be a positive finite number.')


@dataclass(frozen=True)
class TokenUsage:
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    cached_input_tokens: int = 0
    cache_creation_input_tokens: int = 0
    reasoning_tokens: int = 0
    complete: bool = True

    def __post_init__(self) -> None:
        for attr in (
            'input_tokens',
            'output_tokens',
            'total_tokens',
            'cached_input_tokens',
            'cache_creation_input_tokens',
            'reasoning_tokens',
        ):
            val = getattr(self, attr)
            if type(val) is not int or val < 0:
                raise ValueError(f'TokenUsage.{attr} must be a nonnegative integer.')
        if type(self.complete) is not bool:
            raise ValueError('TokenUsage.complete must be true or false.')

    def to_dict(self) -> dict[str, Any]:
        return {
            'input_tokens': self.input_tokens,
            'output_tokens': self.output_tokens,
            'total_tokens': self.total_tokens,
            'cached_input_tokens': self.cached_input_tokens,
            'cache_creation_input_tokens': self.cache_creation_input_tokens,
            'reasoning_tokens': self.reasoning_tokens,
            'complete': self.complete,
        }


@dataclass(frozen=True)
class CompletionResponse:
    provider: str
    model: str
    requested_model: str
    text: str = ''
    refusal: str | None = None
    tool_calls: tuple[ToolCall, ...] = ()
    continuation_items: tuple[ProviderContinuationItem, ...] = ()
    structured_data: Any = None
    finish_reason: FinishReason = 'stop'
    usage: TokenUsage = field(default_factory=TokenUsage)

    def to_assistant_message(self) -> ChatMessage:
        """Convert this assistant turn into a ChatMessage preserving tool calls and continuation items."""
        return ChatMessage(
            role='assistant',
            content=self.text,
            tool_calls=self.tool_calls,
            continuation_items=self.continuation_items,
        )


@dataclass(frozen=True)
class ConnectionTestResult:
    ok: bool
    outcome: ConnectionOutcome
    provider: str
    model: str
    level: str
    message: str
    checked_at: str
    billable: bool = False
    suggested_level: str | None = None
    suggested_model_id: str | None = None
    suggested_model_label: str | None = None

    def to_public_dict(self) -> dict[str, Any]:
        return {
            'ok': self.ok,
            'outcome': self.outcome,
            'provider': self.provider,
            'model': self.model,
            'level': self.level,
            'billable': self.billable,
            'message': self.message,
            'suggested_level': self.suggested_level,
            'suggested_model_id': self.suggested_model_id,
            'suggested_model_label': self.suggested_model_label,
            'checked_at': self.checked_at,
        }


def suggest_alternative_model(
    provider_id: str,
    level: str,
    requested_model: str,
) -> tuple[str | None, str | None, str | None]:
    """Return an explicit alternative curated level without substituting automatically."""
    try:
        alt = other_curated_level(provider_id, level)
    except ValueError:
        return None, None, None
    if alt.model_id == requested_model:
        # If a custom model matched the other level's ID, offer the remaining curated level.
        try:
            fallback_level = 'careful' if alt.level == 'everyday' else 'everyday'
            alt = get_provider_info(provider_id).levels[fallback_level]
        except (ValueError, KeyError):
            return None, None, None
        if alt.model_id == requested_model:
            return None, None, None
    return alt.level, alt.model_id, f'{alt.label} ({alt.display_name})'


class ProviderAdapter(Protocol):
    provider_id: str

    def test_connection(
        self,
        *,
        api_key: str,
        model: str,
        level: str = 'everyday',
        timeout_seconds: float = 15.0,
    ) -> ConnectionTestResult: ...

    def complete(
        self,
        request: CompletionRequest,
        *,
        api_key: str,
    ) -> CompletionResponse: ...


_ADAPTER_OVERRIDES: contextvars.ContextVar[dict[str, ProviderAdapter] | None] = contextvars.ContextVar(
    'assistant_provider_adapter_overrides',
    default=None,
)


@contextlib.contextmanager
def use_provider_adapter(provider_id: str, adapter: ProviderAdapter):
    """Inject a provider adapter (for example, FakeAssistantProvider) in this context."""
    current = dict(_ADAPTER_OVERRIDES.get() or {})
    current[provider_id] = adapter
    token = _ADAPTER_OVERRIDES.set(current)
    try:
        yield adapter
    finally:
        _ADAPTER_OVERRIDES.reset(token)


def get_provider_adapter(provider_id: str) -> ProviderAdapter:
    """Resolve the active adapter for a supported provider."""
    overrides = _ADAPTER_OVERRIDES.get()
    if overrides and provider_id in overrides:
        return overrides[provider_id]
    if provider_id == 'openai':
        from .openai_adapter import OpenAIAdapter
        return OpenAIAdapter()
    if provider_id == 'claude':
        from .claude_adapter import ClaudeAdapter
        return ClaudeAdapter()
    if provider_id == 'gemini':
        from .gemini_adapter import GeminiAdapter
        return GeminiAdapter()
    raise ValueError(f'No adapter is registered for AI provider {provider_id!r}.')


def build_messages(items: Sequence[ChatMessage]) -> tuple[ChatMessage, ...]:
    return tuple(items)
