"""In-app AI assistant provider setup, Keychain credentials, and adapter interface."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .catalog import (
    LEVELS,
    CatalogModel,
    ModelCatalog,
    ProviderInfo,
    careful_relative_cost_multiple_for_provider,
    get_curated_model,
    get_provider_info,
    load_catalog,
    other_curated_level,
    supported_providers,
    validate_custom_model_id,
    validate_price_per_million,
)
from .fake_provider import FakeAssistantProvider, make_tool_call_response
from .keychain import (
    KEYCHAIN_SERVICE,
    CredentialResolution,
    KeychainBackend,
    KeychainError,
    MacOSKeychainBackend,
    MemoryKeychainBackend,
    UnavailableKeychainBackend,
    default_keychain_backend,
    key_last_four,
    redact_secret,
    resolve_provider_credential,
    use_keychain_backend,
    validate_api_key,
)
from .provider import (
    AssistantBudgetRequiredError,
    AssistantDisabledError,
    ChatMessage,
    CompletionRequest,
    CompletionResponse,
    ConnectionTestResult,
    ProviderAdapter,
    ProviderAuthError,
    ProviderContextTooLongError,
    ProviderContinuationItem,
    ProviderError,
    ProviderModelUnavailableError,
    ProviderNetworkError,
    ProviderRateLimitError,
    ProviderResponseError,
    ProviderTimeoutError,
    StructuredOutputSchema,
    TokenUsage,
    ToolCall,
    ToolDefinition,
    get_provider_adapter,
    use_provider_adapter,
)
from .settings import (
    ASSISTANT_CONFIG_VERSION,
    DEFAULT_LEVEL,
    DEFAULT_PROVIDER,
    active_model_selection,
    assistant_config_summary,
    assistant_settings_view,
    complete_assistant_request,
    configure_assistant_model,
    default_assistant_config,
    delete_provider_key,
    read_assistant_config,
    require_assistant_allowed,
    save_provider_key,
    set_assistant_enabled,
    test_assistant_connection,
    validate_assistant_config,
)

if TYPE_CHECKING:
    from .claude_adapter import ClaudeAdapter
    from .gemini_adapter import GeminiAdapter
    from .openai_adapter import OpenAIAdapter

_LAZY_ADAPTERS: dict[str, tuple[str, str]] = {
    'ClaudeAdapter': ('.claude_adapter', 'ClaudeAdapter'),
    'GeminiAdapter': ('.gemini_adapter', 'GeminiAdapter'),
    'OpenAIAdapter': ('.openai_adapter', 'OpenAIAdapter'),
}


def __getattr__(name: str) -> Any:
    target = _LAZY_ADAPTERS.get(name)
    if target is not None:
        from importlib import import_module

        module_name, attr_name = target
        mod = import_module(module_name, __name__)
        value = getattr(mod, attr_name)
        globals()[name] = value
        return value
    raise AttributeError(f'module {__name__!r} has no attribute {name!r}')


__all__ = [
    'ASSISTANT_CONFIG_VERSION',
    'CatalogModel',
    'ChatMessage',
    'ClaudeAdapter',
    'CompletionRequest',
    'CompletionResponse',
    'ConnectionTestResult',
    'CredentialResolution',
    'DEFAULT_LEVEL',
    'DEFAULT_PROVIDER',
    'FakeAssistantProvider',
    'GeminiAdapter',
    'KEYCHAIN_SERVICE',
    'KeychainBackend',
    'KeychainError',
    'LEVELS',
    'MacOSKeychainBackend',
    'MemoryKeychainBackend',
    'ModelCatalog',
    'OpenAIAdapter',
    'ProviderAdapter',
    'ProviderAuthError',
    'ProviderContextTooLongError',
    'ProviderContinuationItem',
    'ProviderError',
    'ProviderInfo',
    'ProviderModelUnavailableError',
    'ProviderNetworkError',
    'ProviderRateLimitError',
    'ProviderResponseError',
    'ProviderTimeoutError',
    'StructuredOutputSchema',
    'TokenUsage',
    'ToolCall',
    'ToolDefinition',
    'UnavailableKeychainBackend',
    'AssistantBudgetRequiredError',
    'AssistantDisabledError',
    'active_model_selection',
    'assistant_config_summary',
    'assistant_settings_view',
    'careful_relative_cost_multiple_for_provider',
    'complete_assistant_request',
    'configure_assistant_model',
    'default_assistant_config',
    'default_keychain_backend',
    'delete_provider_key',
    'get_curated_model',
    'get_provider_adapter',
    'get_provider_info',
    'key_last_four',
    'load_catalog',
    'make_tool_call_response',
    'other_curated_level',
    'read_assistant_config',
    'redact_secret',
    'require_assistant_allowed',
    'resolve_provider_credential',
    'save_provider_key',
    'set_assistant_enabled',
    'supported_providers',
    'test_assistant_connection',
    'use_keychain_backend',
    'use_provider_adapter',
    'validate_api_key',
    'validate_assistant_config',
    'validate_custom_model_id',
    'validate_price_per_million',
]
