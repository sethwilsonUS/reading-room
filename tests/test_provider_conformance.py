"""Shared cross-provider conformance suite for OpenAI, Claude, and Gemini adapters.

Drives the real ``OpenAIAdapter``, ``ClaudeAdapter``, and ``GeminiAdapter``
implementations over ``httpx.MockTransport`` using recorded synthetic wire-format
fixtures under ``tests/fixtures/assistant_providers/``.

Invariants proved identically across all three providers:
- Plain turns, multi-step + parallel tool calls, and strict structured output.
- Provider continuation state (OpenAI encrypted reasoning, Claude thinking
  signatures, Gemini thought signatures) preserved verbatim across turns while
  foreign continuation items are ignored.
- Normalized token usage accounting (including cached input and thinking/reasoning
  tokens) and honest ``complete=False`` when usage metadata is omitted.
- Every typed error: auth, rate limit, model unavailable (never substituted),
  context too long, timeout (pre-connect vs post-send ``uncertain_cost``),
  network error, and malformed response — with zero credential leakage.
- Provider-only features (hosted search, grounding, URL context, file stores,
  code execution, computer use, server-side thread storage) stay strictly OFF.
- Keychain storage, env/file fallback precedence, separate recorded consent,
  consent reset on provider switch, HTTP routes, and CLI parity.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
import httpx
import pytest

from book_library import cli, onboarding
from book_library.assistant import (
    AssistantBudgetRequiredError,
    AssistantDisabledError,
    ChatMessage,
    ClaudeAdapter,
    CompletionRequest,
    FakeAssistantProvider,
    GeminiAdapter,
    MemoryKeychainBackend,
    OpenAIAdapter,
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
    ToolDefinition,
    assistant_settings_view,
    complete_assistant_request,
    configure_assistant_model,
    delete_provider_key,
    get_curated_model,
    get_provider_adapter,
    get_provider_info,
    load_catalog,
    resolve_provider_credential,
    save_provider_key,
    set_assistant_enabled,
    supported_providers,
    test_assistant_connection,
    use_keychain_backend,
    use_provider_adapter,
)
from book_library.budget import paid_requests_allowed
from book_library.service import Library
from book_library.storage import atomic_json
from book_library.web import create_app

PROVIDERS = ('openai', 'claude', 'gemini')
FIXTURE_DIR = Path(__file__).resolve().parent / 'fixtures' / 'assistant_providers'

SYNTH_KEYS: dict[str, str] = {
    'openai': 'synthetic-openai-conformance-7890',
    'claude': 'synthetic-claude-conformance-2468',
    'gemini': 'synthetic-gemini-conformance-1357',
}
SYNTH_FALLBACK_KEYS: dict[str, str] = {
    'openai': 'synthetic-openai-fallback-val-5555',
    'claude': 'synthetic-claude-fallback-val-6666',
    'gemini': 'synthetic-gemini-fallback-val-7777',
}

# Provider-only features that MUST NEVER appear in any outbound adapter payload.
FORBIDDEN_FEATURE_KEYS = frozenset({
    'googleSearch',
    'google_search',
    'googleSearchRetrieval',
    'google_search_retrieval',
    'googleMaps',
    'google_maps',
    'urlContext',
    'url_context',
    'codeExecution',
    'code_execution',
    'fileSearch',
    'file_search',
    'computerUse',
    'computer_use',
    'web_search',
    'web_search_preview',
    'code_interpreter',
    'mcp_servers',
    'container',
})
FORBIDDEN_TOOL_TYPES = frozenset({
    'web_search',
    'web_search_preview',
    'web_search_20250305',
    'web_fetch',
    'file_search',
    'code_interpreter',
    'code_execution',
    'computer',
    'computer_use',
    'computer_use_preview',
    'bash',
    'text_editor',
})


def _load_fixture(provider_id: str) -> dict[str, Any]:
    data = json.loads((FIXTURE_DIR / f'{provider_id}.json').read_text(encoding='utf-8'))
    assert data['_synthetic_fixture'] is True
    assert data['provider'] == provider_id
    return data


def _make_adapter(provider_id: str, transport: httpx.BaseTransport):
    if provider_id == 'openai':
        return OpenAIAdapter(transport=transport)
    if provider_id == 'claude':
        return ClaudeAdapter(transport=transport)
    if provider_id == 'gemini':
        return GeminiAdapter(transport=transport)
    raise AssertionError(f'Unknown provider: {provider_id}')


def _assert_no_provider_only_features(provider_id: str, payload: dict[str, Any]) -> None:
    """Walk the entire outbound JSON payload and verify provider-only features stay OFF."""
    if provider_id == 'openai':
        assert payload.get('store') is False
    stack: list[Any] = [payload]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            for key, value in node.items():
                assert key not in FORBIDDEN_FEATURE_KEYS, f'Forbidden key {key!r} in {provider_id} payload'
                if key == 'type' and isinstance(value, str):
                    assert value not in FORBIDDEN_TOOL_TYPES, f'Forbidden tool type {value!r} in {provider_id} payload'
                stack.append(value)
        elif isinstance(node, list):
            stack.extend(node)
    if provider_id == 'openai':
        for tool in payload.get('tools', []):
            assert tool.get('type') == 'function'
    elif provider_id == 'claude':
        for tool in payload.get('tools', []):
            assert 'type' not in tool or tool.get('type') == 'custom'
            assert 'input_schema' in tool
    elif provider_id == 'gemini':
        for tool_group in payload.get('tools', []):
            assert set(tool_group.keys()) == {'functionDeclarations'}


def _assert_auth_in_header_never_url(provider_id: str, request: httpx.Request, secret: str) -> None:
    assert secret not in str(request.url), f'{provider_id} must never put API key in request URL'
    if provider_id == 'openai':
        assert request.headers.get('authorization') == f'Bearer {secret}'
    elif provider_id == 'claude':
        assert request.headers.get('x-api-key') == secret
        assert request.headers.get('anthropic-version')
    elif provider_id == 'gemini':
        assert request.headers.get('x-goog-api-key') == secret


def _clear_all_provider_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for pid in supported_providers():
        info = get_provider_info(pid)
        monkeypatch.delenv(info.env_var, raising=False)
        if info.env_file_var:
            monkeypatch.delenv(info.env_file_var, raising=False)


def _csrf_headers(client: TestClient, *, origin: str = 'http://localhost') -> dict[str, str]:
    boot = client.get('/api/ui/bootstrap')
    assert boot.status_code == 200
    return {'Origin': origin, 'X-CSRF-Token': boot.json()['csrf']}


# ---------------------------------------------------------------------------
# 1. Curated catalog & adapter registry verification
# ---------------------------------------------------------------------------

def test_catalog_contains_verified_openai_claude_and_gemini_entries():
    catalog = load_catalog()
    assert catalog.schema_version == 1
    assert set(catalog.providers.keys()) == {'openai', 'claude', 'gemini'}
    assert supported_providers() == ('openai', 'claude', 'gemini')

    # Claude verified entries
    claude = get_provider_info('claude')
    assert claude.display_name == 'Claude'
    assert claude.env_var == 'ANTHROPIC_API_KEY'
    assert claude.data_use_terms_url == 'https://www.anthropic.com/legal/commercial-terms'
    assert claude.pricing_url == 'https://platform.claude.com/docs/en/about-claude/pricing'
    claude_everyday = get_curated_model('claude', 'everyday')
    claude_careful = get_curated_model('claude', 'careful')
    assert claude_everyday.model_id == 'claude-sonnet-5-5'
    assert str(claude_everyday.input_usd_per_million) == '2.00'
    assert str(claude_everyday.output_usd_per_million) == '10.00'
    assert claude_everyday.tool_support_confirmed is True
    assert claude_everyday.structured_output_confirmed is True
    assert claude_careful.model_id == 'claude-opus-5-5'
    assert str(claude_careful.input_usd_per_million) == '4.00'
    assert str(claude_careful.output_usd_per_million) == '20.00'
    assert claude.to_public_dict()['careful_relative_cost_multiple'] == '2'

    # Gemini verified entries + free-tier training caveat & Google terms URL
    gemini = get_provider_info('gemini')
    assert gemini.display_name == 'Gemini'
    assert gemini.env_var == 'GEMINI_API_KEY'
    assert gemini.data_use_terms_url == 'https://ai.google.dev/gemini-api/terms'
    assert gemini.pricing_url == 'https://ai.google.dev/gemini-api/docs/pricing'
    assert 'free tier' in gemini.free_tier_training_warning.lower()
    assert 'train' in gemini.free_tier_training_warning.lower()
    gemini_everyday = get_curated_model('gemini', 'everyday')
    gemini_careful = get_curated_model('gemini', 'careful')
    assert gemini_everyday.model_id == 'gemini-4-hydrogen'
    assert str(gemini_everyday.input_usd_per_million) == '1.50'
    assert str(gemini_everyday.output_usd_per_million) == '7.50'
    assert str(gemini_everyday.cached_input_usd_per_million) == '0.075'
    assert gemini_everyday.tool_support_confirmed is True
    assert gemini_everyday.structured_output_confirmed is True
    assert gemini_careful.model_id == 'gemini-4-carbon'
    assert str(gemini_careful.input_usd_per_million) == '4.00'
    assert str(gemini_careful.output_usd_per_million) == '20.00'
    assert gemini.to_public_dict()['careful_relative_cost_multiple'] == '2.7'

    # Default adapter registry resolves all three real adapters
    assert isinstance(get_provider_adapter('openai'), OpenAIAdapter)
    assert isinstance(get_provider_adapter('claude'), ClaudeAdapter)
    assert isinstance(get_provider_adapter('gemini'), GeminiAdapter)


# ---------------------------------------------------------------------------
# 2. Shared conformance suite over recorded synthetic fixtures (all 3 providers)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('provider_id', PROVIDERS)
def test_conformance_plain_turn_and_usage_accounting(provider_id: str):
    fx = _load_fixture(provider_id)
    secret = SYNTH_KEYS[provider_id]
    captured: list[tuple[httpx.Request, dict[str, Any]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        _assert_auth_in_header_never_url(provider_id, request, secret)
        body = json.loads(request.content.decode('utf-8'))
        _assert_no_provider_only_features(provider_id, body)
        captured.append((request, body))
        return httpx.Response(200, json=fx['plain_turn'])

    adapter = _make_adapter(provider_id, httpx.MockTransport(handler))
    req = CompletionRequest(
        model=fx['everyday_model'],
        system_prompt='Answer briefly using synthetic harbor records.',
        messages=(ChatMessage(role='user', content='When is North Pier lit?'),),
        max_output_tokens=256,
    )
    resp = adapter.complete(req, api_key=secret)

    assert len(captured) == 1
    assert resp.provider == provider_id
    assert resp.requested_model == fx['everyday_model']
    assert resp.model.startswith(fx['everyday_model'])
    assert resp.text == 'North Pier lights its cedar lantern at dusk.'
    assert resp.finish_reason == 'stop'
    assert resp.tool_calls == ()
    assert resp.structured_data is None
    assert resp.refusal is None
    # Normalized usage accounting matches identically across all three providers!
    assert resp.usage.complete is True
    assert resp.usage.input_tokens == 120
    assert resp.usage.output_tokens == 45
    assert resp.usage.total_tokens == 165
    assert resp.usage.cached_input_tokens == 30
    if provider_id == 'claude':
        assert resp.usage.cache_creation_input_tokens == 20
    else:
        assert resp.usage.cache_creation_input_tokens == 0
    if provider_id in ('openai', 'gemini'):
        assert resp.usage.reasoning_tokens == 15
    else:
        assert resp.usage.reasoning_tokens == 0


@pytest.mark.parametrize('provider_id', PROVIDERS)
def test_conformance_multi_step_and_parallel_tool_calls_with_continuation(provider_id: str):
    fx = _load_fixture(provider_id)
    secret = SYNTH_KEYS[provider_id]
    turns = [fx['tool_step_1'], fx['tool_step_2'], fx['tool_step_3_final']]
    sent_payloads: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        _assert_auth_in_header_never_url(provider_id, request, secret)
        body = json.loads(request.content.decode('utf-8'))
        _assert_no_provider_only_features(provider_id, body)
        sent_payloads.append(body)
        idx = len(sent_payloads) - 1
        return httpx.Response(200, json=turns[idx])

    adapter = _make_adapter(provider_id, httpx.MockTransport(handler))
    tools = (
        ToolDefinition(
            name='lookup_harbor_note',
            description='Look up a synthetic note for a harbor pier.',
            parameters={
                'type': 'object',
                'properties': {'pier': {'type': 'string'}},
                'required': ['pier'],
            },
        ),
        ToolDefinition(
            name='lookup_pier_hours',
            description='Look up synthetic operating hours for a pier.',
            parameters={
                'type': 'object',
                'properties': {'pier': {'type': 'string'}},
                'required': ['pier'],
            },
        ),
    )

    # Turn 1: triggers 2 parallel tool calls + provider continuation state
    history: list[ChatMessage] = [
        ChatMessage(role='user', content='Compare North Pier and South Pier schedules.'),
    ]
    r1 = adapter.complete(
        CompletionRequest(model=fx['everyday_model'], messages=tuple(history), tools=tools),
        api_key=secret,
    )
    assert r1.finish_reason == 'tool_calls'
    assert [tc.name for tc in r1.tool_calls] == ['lookup_harbor_note', 'lookup_pier_hours']
    assert r1.tool_calls[0].arguments == {'pier': 'north'}
    assert r1.tool_calls[1].arguments == {'pier': 'south'}
    assert len(r1.continuation_items) >= 1
    assert all(item.provider == provider_id for item in r1.continuation_items)
    assert r1.usage.input_tokens == 90
    assert r1.usage.output_tokens == 35
    assert r1.usage.total_tokens == 125

    # Append assistant turn (with a foreign continuation item that MUST be ignored) + 2 tool results
    assistant_msg_1 = r1.to_assistant_message()
    assistant_with_foreign = ChatMessage(
        role='assistant',
        content=assistant_msg_1.content,
        tool_calls=assistant_msg_1.tool_calls,
        continuation_items=assistant_msg_1.continuation_items
        + (ProviderContinuationItem(provider='foreign_provider', payload={'opaque': 'ignore-me'}),),
    )
    history.extend([
        assistant_with_foreign,
        ChatMessage(
            role='tool',
            tool_call_id=r1.tool_calls[0].id,
            tool_name='lookup_harbor_note',
            content='{"lantern": "brass"}',
        ),
        # Deliberately omit tool_name on the 2nd result (plain text) to prove fallback resolution + wrapping
        ChatMessage(
            role='tool',
            tool_call_id=r1.tool_calls[1].id,
            content='South Pier closes at 21:00.',
        ),
    ])

    # Turn 2: model requests a 2nd-step tool call after receiving both tool outputs
    r2 = adapter.complete(
        CompletionRequest(model=fx['everyday_model'], messages=tuple(history), tools=tools),
        api_key=secret,
    )
    assert r2.finish_reason == 'tool_calls'
    assert len(r2.tool_calls) == 1
    assert r2.tool_calls[0].name == 'lookup_pier_hours'
    assert r2.tool_calls[0].arguments == {'pier': 'north'}

    # Verify provider continuation state was replayed verbatim and foreign item excluded on Turn 2
    serialized_turn_2 = json.dumps(sent_payloads[1])
    assert 'ignore-me' not in serialized_turn_2
    if provider_id == 'openai':
        assert 'synthetic_openai_encrypted_reasoning_token_v1' in serialized_turn_2
    elif provider_id == 'claude':
        assert 'synthetic_claude_thinking_sig_v1' in serialized_turn_2
        # Parallel tool results must be coalesced into ONE user message for Anthropic alternation
        roles = [m['role'] for m in sent_payloads[1]['messages']]
        assert roles == ['user', 'assistant', 'user']
        assert len(sent_payloads[1]['messages'][2]['content']) == 2
    elif provider_id == 'gemini':
        assert 'synthetic_gemini_thought_sig_v1' in serialized_turn_2
        # Thought signature must sit directly on the first functionCall part
        model_parts = sent_payloads[1]['contents'][1]['parts']
        fc_parts = [p for p in model_parts if 'functionCall' in p]
        assert fc_parts[0].get('thoughtSignature') == 'synthetic_gemini_thought_sig_v1'
        # Parallel functionResponse parts must be coalesced into ONE user content turn
        user_tool_parts = sent_payloads[1]['contents'][2]['parts']
        assert len(user_tool_parts) == 2
        assert user_tool_parts[0]['functionResponse']['response'] == {'lantern': 'brass'}
        assert user_tool_parts[1]['functionResponse']['name'] == 'lookup_pier_hours'
        assert user_tool_parts[1]['functionResponse']['response'] == {'result': 'South Pier closes at 21:00.'}

    # Turn 3: provide 2nd-step tool output and receive final text response
    history.extend([
        r2.to_assistant_message(),
        ChatMessage(
            role='tool',
            tool_call_id=r2.tool_calls[0].id,
            tool_name='lookup_pier_hours',
            content='{"opens": "06:00"}',
        ),
    ])
    r3 = adapter.complete(
        CompletionRequest(model=fx['everyday_model'], messages=tuple(history), tools=tools),
        api_key=secret,
    )
    assert r3.finish_reason == 'stop'
    assert r3.tool_calls == ()
    assert r3.text == 'North Pier opens at 06:00 with a brass lantern; South Pier closes at 21:00.'
    assert r3.usage.total_tokens == 208


@pytest.mark.parametrize('provider_id', PROVIDERS)
def test_conformance_structured_output_success_and_validation_errors(provider_id: str):
    fx = _load_fixture(provider_id)
    secret = SYNTH_KEYS[provider_id]
    schema = StructuredOutputSchema(
        name='harbor_summary',
        description='Synthetic harbor inventory.',
        schema={
            'type': 'object',
            'properties': {
                'harbor': {'type': 'string'},
                'lantern_count': {'type': 'integer'},
                'verified': {'type': 'boolean'},
            },
            'required': ['harbor', 'lantern_count', 'verified'],
            'additionalProperties': False,
        },
    )
    req = CompletionRequest(
        model=fx['everyday_model'],
        messages=(ChatMessage(role='user', content='Return the Cedar Wharf summary as JSON.'),),
        structured_output=schema,
    )

    sent_payloads: list[dict[str, Any]] = []

    def ok_handler(request: httpx.Request) -> httpx.Response:
        _assert_auth_in_header_never_url(provider_id, request, secret)
        body = json.loads(request.content.decode('utf-8'))
        _assert_no_provider_only_features(provider_id, body)
        sent_payloads.append(body)
        return httpx.Response(200, json=fx['structured_output_ok'])

    resp = _make_adapter(provider_id, httpx.MockTransport(ok_handler)).complete(req, api_key=secret)
    assert resp.finish_reason == 'stop'
    assert resp.structured_data == {'harbor': 'Cedar Wharf', 'lantern_count': 4, 'verified': True}
    assert resp.usage.complete is True
    assert resp.usage.input_tokens == 64
    assert resp.usage.output_tokens == 19

    # Verify provider-native schema parameter was sent
    sent = sent_payloads[0]
    if provider_id == 'openai':
        assert sent['text']['format']['type'] == 'json_schema'
        assert sent['text']['format']['strict'] is True
    elif provider_id == 'claude':
        assert sent['output_config']['format']['type'] == 'json_schema'
        assert sent['output_config']['format']['schema']['type'] == 'object'
    elif provider_id == 'gemini':
        assert sent['generationConfig']['responseMimeType'] == 'application/json'
        assert sent['generationConfig']['responseJsonSchema']['type'] == 'object'

    # Malformed JSON or non-object JSON must raise ProviderResponseError across all providers
    # AND preserve token usage accounting (uncertain_cost=False when complete usage returned).
    for bad_key in ('structured_output_malformed', 'structured_output_non_object'):
        bad_adapter = _make_adapter(
            provider_id,
            httpx.MockTransport(lambda _r, k=bad_key: httpx.Response(200, json=fx[k])),
        )
        with pytest.raises(ProviderResponseError) as bad_exc:
            bad_adapter.complete(req, api_key=secret)
        assert bad_exc.value.usage is not None
        assert bad_exc.value.usage.complete is True
        assert bad_exc.value.usage.input_tokens == 40
        assert bad_exc.value.usage.output_tokens == 8
        assert bad_exc.value.uncertain_cost is False

    # Malformed structured output WITHOUT usage marks uncertain_cost=True
    no_usage_bad = copy.deepcopy(fx['structured_output_malformed'])
    no_usage_bad.pop('usage', None)
    no_usage_bad.pop('usageMetadata', None)
    with pytest.raises(ProviderResponseError) as no_usage_exc:
        _make_adapter(
            provider_id,
            httpx.MockTransport(lambda _r: httpx.Response(200, json=no_usage_bad)),
        ).complete(req, api_key=secret)
    assert no_usage_exc.value.usage is not None
    assert no_usage_exc.value.usage.complete is False
    assert no_usage_exc.value.uncertain_cost is True

    # Refusal / content filter on structured output returns structured_data=None without crashing
    refusal_adapter = _make_adapter(
        provider_id,
        httpx.MockTransport(lambda _r: httpx.Response(200, json=fx['refusal_or_filter'])),
    )
    refusal_resp = refusal_adapter.complete(req, api_key=secret)
    assert refusal_resp.finish_reason in ('refusal', 'content_filter')
    assert refusal_resp.refusal
    assert refusal_resp.structured_data is None


@pytest.mark.parametrize('provider_id', PROVIDERS)
def test_conformance_truncation_missing_usage_and_malformed_responses(provider_id: str):
    fx = _load_fixture(provider_id)
    secret = SYNTH_KEYS[provider_id]
    req = CompletionRequest(
        model=fx['everyday_model'],
        messages=(ChatMessage(role='user', content='Run a synthetic check.'),),
    )

    # 1. Truncated response with a partial tool call -> finish_reason='length', ZERO tool calls
    trunc_resp = _make_adapter(
        provider_id,
        httpx.MockTransport(lambda _r: httpx.Response(200, json=fx['truncated_with_tool_call'])),
    ).complete(req, api_key=secret)
    assert trunc_resp.finish_reason == 'length'
    assert trunc_resp.tool_calls == ()
    assert trunc_resp.continuation_items == ()

    # 2. Missing usage metadata -> TokenUsage(complete=False)
    no_usage_resp = _make_adapter(
        provider_id,
        httpx.MockTransport(lambda _r: httpx.Response(200, json=fx['usage_missing'])),
    ).complete(req, api_key=secret)
    assert no_usage_resp.usage.complete is False
    assert no_usage_resp.text == 'Usage omitted.'

    # 3. Malformed non-object tool call arguments -> ProviderResponseError preserving usage
    with pytest.raises(ProviderResponseError) as bad_tool_exc:
        _make_adapter(
            provider_id,
            httpx.MockTransport(lambda _r: httpx.Response(200, json=fx['malformed_tool_call'])),
        ).complete(req, api_key=secret)
    assert bad_tool_exc.value.usage is not None
    assert bad_tool_exc.value.usage.complete is True
    assert bad_tool_exc.value.usage.input_tokens == 30
    assert bad_tool_exc.value.usage.output_tokens == 10
    assert bad_tool_exc.value.uncertain_cost is False

    # 4. Non-JSON HTTP 200 payload -> ProviderResponseError with usage=None and uncertain_cost=True
    with pytest.raises(ProviderResponseError) as non_json_exc:
        _make_adapter(
            provider_id,
            httpx.MockTransport(
                lambda _r: httpx.Response(200, text='<html>not json</html>', headers={'content-type': 'application/json'})
            ),
        ).complete(req, api_key=secret)
    assert non_json_exc.value.usage is None
    assert non_json_exc.value.uncertain_cost is True


@pytest.mark.parametrize('provider_id', PROVIDERS)
def test_conformance_typed_errors_and_secret_scrubbing(provider_id: str):
    fx = _load_fixture(provider_id)
    secret = SYNTH_KEYS[provider_id]
    req = CompletionRequest(
        model=fx['everyday_model'],
        messages=(ChatMessage(role='user', content='Test typed errors.'),),
    )

    # 1. Authentication error (401 on OpenAI/Claude, 400 API_KEY_INVALID on Gemini)
    auth_status = 400 if provider_id == 'gemini' else 401
    with pytest.raises(ProviderAuthError) as auth_exc:
        _make_adapter(
            provider_id,
            httpx.MockTransport(lambda _r: httpx.Response(auth_status, json=fx['error_auth'])),
        ).complete(req, api_key=secret)
    assert auth_exc.value.provider == provider_id
    assert secret not in str(auth_exc.value)

    # 2. Rate limit error with retry-after header
    with pytest.raises(ProviderRateLimitError) as rl_exc:
        _make_adapter(
            provider_id,
            httpx.MockTransport(
                lambda _r: httpx.Response(429, json=fx['error_rate_limit'], headers={'retry-after': '12'})
            ),
        ).complete(req, api_key=secret)
    assert rl_exc.value.retryable is True
    assert rl_exc.value.retry_after_seconds == 12.0
    assert rl_exc.value.http_status == 429

    # 3. Model unavailable error -> NEVER substitutes, offers alternative curated level
    with pytest.raises(ProviderModelUnavailableError) as model_exc:
        _make_adapter(
            provider_id,
            httpx.MockTransport(lambda _r: httpx.Response(404, json=fx['error_model_unavailable'])),
        ).complete(req, api_key=secret)
    assert model_exc.value.requested_model == fx['everyday_model']
    assert model_exc.value.suggested_level == 'careful'
    assert model_exc.value.suggested_model_id == fx['careful_model']
    assert 'did not substitute' in str(model_exc.value).lower()

    # 4. Context too long error
    with pytest.raises(ProviderContextTooLongError) as ctx_exc:
        _make_adapter(
            provider_id,
            httpx.MockTransport(lambda _r: httpx.Response(400, json=fx['error_context_too_long'])),
        ).complete(req, api_key=secret)
    assert ctx_exc.value.provider == provider_id

    # 5. Timeout errors: ReadTimeout -> uncertain_cost=True; ConnectTimeout -> uncertain_cost=False
    def raise_read_timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout(f'read timeout with {secret}', request=request)

    with pytest.raises(ProviderTimeoutError) as rt_exc:
        _make_adapter(provider_id, httpx.MockTransport(raise_read_timeout)).complete(req, api_key=secret)
    assert rt_exc.value.uncertain_cost is True
    assert rt_exc.value.retryable is True
    assert secret not in str(rt_exc.value)

    def raise_connect_timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout('connect timeout', request=request)

    with pytest.raises(ProviderTimeoutError) as ct_exc:
        _make_adapter(provider_id, httpx.MockTransport(raise_connect_timeout)).complete(req, api_key=secret)
    assert ct_exc.value.uncertain_cost is False

    # 6. Network errors: ConnectError -> uncertain_cost=False; ReadError -> uncertain_cost=True
    def raise_connect_err(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError('connection refused', request=request)

    with pytest.raises(ProviderNetworkError) as ce_exc:
        _make_adapter(provider_id, httpx.MockTransport(raise_connect_err)).complete(req, api_key=secret)
    assert ce_exc.value.uncertain_cost is False

    def raise_read_err(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadError('connection reset mid-body', request=request)

    with pytest.raises(ProviderNetworkError) as re_exc:
        _make_adapter(provider_id, httpx.MockTransport(raise_read_err)).complete(req, api_key=secret)
    assert re_exc.value.uncertain_cost is True

    # 7. HTTP 504 and 408 gateway/request timeouts on billable completions retain uncertain_cost=True
    for gw_status in (504, 408):
        with pytest.raises(ProviderTimeoutError) as gw_exc:
            _make_adapter(
                provider_id,
                httpx.MockTransport(
                    lambda _r, st=gw_status: httpx.Response(
                        st,
                        json={'error': {'message': f'Gateway timeout {secret}', 'status': 'DEADLINE_EXCEEDED'}},
                    )
                ),
            ).complete(req, api_key=secret)
        assert gw_exc.value.uncertain_cost is True
        assert gw_exc.value.retryable is True
        assert gw_exc.value.http_status == gw_status
        assert secret not in str(gw_exc.value)

    # 8. Server 500 error echoing secret must be retryable and MUST scrub the secret
    echoed_500 = copy.deepcopy(fx['error_server_500'])
    echoed_500['error']['message'] = f'Upstream failure mentioning {secret}'
    with pytest.raises(ProviderError) as s500_exc:
        _make_adapter(
            provider_id,
            httpx.MockTransport(lambda _r: httpx.Response(500, json=echoed_500)),
        ).complete(req, api_key=secret)
    assert s500_exc.value.retryable is True
    assert s500_exc.value.http_status == 500
    assert secret not in str(s500_exc.value)


@pytest.mark.parametrize('provider_id', PROVIDERS)
def test_conformance_non_billable_test_connection_outcomes(provider_id: str):
    fx = _load_fixture(provider_id)
    secret = SYNTH_KEYS[provider_id]

    # 1. OK via GET /models list (strictly GET, never POST)
    methods_seen: list[str] = []

    def ok_list(request: httpx.Request) -> httpx.Response:
        _assert_auth_in_header_never_url(provider_id, request, secret)
        methods_seen.append(request.method)
        return httpx.Response(200, json=fx['models_list_ok'])

    res_ok = _make_adapter(provider_id, httpx.MockTransport(ok_list)).test_connection(
        api_key=secret, model=fx['everyday_model'], level='everyday'
    )
    assert res_ok.ok is True
    assert res_ok.outcome == 'ok'
    assert res_ok.billable is False
    assert methods_seen == ['GET']

    # 2. OK via direct GET /models/{model} fallback when omitted from page 1
    def retrieve_fallback(request: httpx.Request) -> httpx.Response:
        _assert_auth_in_header_never_url(provider_id, request, secret)
        assert request.method == 'GET'
        if request.url.path.rstrip('/').endswith('/models'):
            return httpx.Response(200, json=fx['models_list_missing_everyday'])
        return httpx.Response(200, json=fx['model_retrieve_ok'])

    res_fb = _make_adapter(provider_id, httpx.MockTransport(retrieve_fallback)).test_connection(
        api_key=secret, model=fx['everyday_model'], level='everyday'
    )
    assert res_fb.ok is True
    assert res_fb.outcome == 'ok'
    assert res_fb.billable is False

    # 3. Model unavailable (404 and 403 on retrieve after list succeeds) -> suggests Careful, never substitutes
    for err_status, err_key in ((404, 'model_retrieve_not_found'), (403, 'model_retrieve_forbidden')):
        def missing_model(request: httpx.Request, st: int = err_status, ek: str = err_key) -> httpx.Response:
            if request.url.path.rstrip('/').endswith('/models'):
                return httpx.Response(200, json=fx['models_list_missing_everyday'])
            return httpx.Response(st, json=fx[ek])

        res_miss = _make_adapter(provider_id, httpx.MockTransport(missing_model)).test_connection(
            api_key=secret, model=fx['everyday_model'], level='everyday'
        )
        assert res_miss.ok is False
        assert res_miss.outcome == 'model_unavailable'
        assert res_miss.billable is False
        assert res_miss.suggested_level == 'careful'
        assert res_miss.suggested_model_id == fx['careful_model']
        assert 'did not switch models automatically' in res_miss.message

    # 4. Key rejected
    auth_status = 400 if provider_id == 'gemini' else 401
    res_auth = _make_adapter(
        provider_id,
        httpx.MockTransport(lambda _r: httpx.Response(auth_status, json=fx['error_auth'])),
    ).test_connection(api_key=secret, model=fx['everyday_model'], level='everyday')
    assert res_auth.ok is False
    assert res_auth.outcome == 'key_rejected'
    assert secret not in res_auth.message

    # 5. Rate limited
    res_rl = _make_adapter(
        provider_id,
        httpx.MockTransport(lambda _r: httpx.Response(429, json=fx['error_rate_limit'])),
    ).test_connection(api_key=secret, model=fx['everyday_model'], level='everyday')
    assert res_rl.ok is False
    assert res_rl.outcome == 'rate_limited'

    # 6. Timeout (transport + HTTP 504 gateway timeout) and Network unavailable
    res_to = _make_adapter(
        provider_id,
        httpx.MockTransport(lambda r: (_ for _ in ()).throw(httpx.ReadTimeout('slow', request=r))),
    ).test_connection(api_key=secret, model=fx['everyday_model'], level='everyday')
    assert res_to.ok is False
    assert res_to.outcome == 'timeout'
    assert res_to.billable is False

    res_gw_to = _make_adapter(
        provider_id,
        httpx.MockTransport(lambda _r: httpx.Response(504, json={'error': {'message': 'gateway timeout'}})),
    ).test_connection(api_key=secret, model=fx['everyday_model'], level='everyday')
    assert res_gw_to.ok is False
    assert res_gw_to.outcome == 'timeout'
    assert res_gw_to.billable is False

    res_net = _make_adapter(
        provider_id,
        httpx.MockTransport(lambda r: (_ for _ in ()).throw(httpx.ConnectError('offline', request=r))),
    ).test_connection(api_key=secret, model=fx['everyday_model'], level='everyday')
    assert res_net.ok is False
    assert res_net.outcome == 'network_unavailable'


# ---------------------------------------------------------------------------
# 3. Provider-specific security & edge-case guards (Claude & Gemini)
# ---------------------------------------------------------------------------

def test_claude_and_gemini_refuse_http_redirects_and_invalid_inputs():
    secret_c = SYNTH_KEYS['claude']
    secret_g = SYNTH_KEYS['gemini']

    # Redirects (302) must never be followed so API key headers cannot be forwarded across hosts
    claude_redir = ClaudeAdapter(
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(302, headers={'location': 'https://evil.example/steal'})
        )
    )
    with pytest.raises(ProviderNetworkError, match='redirect'):
        claude_redir.complete(
            CompletionRequest(model='claude-sonnet-5-5', messages=(ChatMessage(role='user', content='hi'),)),
            api_key=secret_c,
        )

    gemini_redir = GeminiAdapter(
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(302, headers={'location': 'https://evil.example/steal'})
        )
    )
    with pytest.raises(ProviderNetworkError, match='redirect'):
        gemini_redir.complete(
            CompletionRequest(model='gemini-4-hydrogen', messages=(ChatMessage(role='user', content='hi'),)),
            api_key=secret_g,
        )

    # Claude rejects temperature on 2026-10-21 / Claude 5.5 models locally without sending HTTP
    sent_requests: list[httpx.Request] = []
    claude_no_temp = ClaudeAdapter(
        transport=httpx.MockTransport(lambda req: (sent_requests.append(req), httpx.Response(200, json={}))[1])
    )
    with pytest.raises(ValueError, match='does not support the temperature parameter'):
        claude_no_temp.complete(
            CompletionRequest(
                model='claude-sonnet-5-5',
                messages=(ChatMessage(role='user', content='hi'),),
                temperature=0.2,
            ),
            api_key=secret_c,
        )
    assert sent_requests == []
    with pytest.raises(ValueError, match='does not support the temperature parameter'):
        ClaudeAdapter(api_version='2023-06-01').complete(
            CompletionRequest(
                model='claude-opus-5-5',
                messages=(ChatMessage(role='user', content='hi'),),
                temperature=0.2,
            ),
            api_key=secret_c,
        )
    # Legacy Claude model on 2023-06-01 enforces temperature <= 1.0 and forwards valid values
    with pytest.raises(ValueError, match='between 0 and 1'):
        ClaudeAdapter(api_version='2023-06-01').complete(
            CompletionRequest(
                model='claude-sonnet-4-6',
                messages=(ChatMessage(role='user', content='hi'),),
                temperature=1.5,
            ),
            api_key=secret_c,
        )
    legacy_captured: list[dict[str, Any]] = []
    legacy_claude = ClaudeAdapter(
        api_version='2023-06-01',
        transport=httpx.MockTransport(
            lambda req: (
                legacy_captured.append(json.loads(req.content.decode('utf-8'))),
                httpx.Response(
                    200,
                    json={
                        'id': 'msg_legacy_temp',
                        'type': 'message',
                        'role': 'assistant',
                        'model': 'claude-sonnet-4-6',
                        'stop_reason': 'end_turn',
                        'content': [{'type': 'text', 'text': 'Legacy ok.'}],
                        'usage': {'input_tokens': 10, 'output_tokens': 5},
                    },
                ),
            )[1]
        ),
    )
    legacy_resp = legacy_claude.complete(
        CompletionRequest(
            model='claude-sonnet-4-6',
            messages=(ChatMessage(role='user', content='hi'),),
            temperature=0.2,
        ),
        api_key=secret_c,
    )
    assert legacy_resp.text == 'Legacy ok.'
    assert legacy_captured[0]['temperature'] == 0.2

    claude_413 = ClaudeAdapter(
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(
                413, json={'type': 'error', 'error': {'type': 'request_too_large', 'message': 'too big'}}
            )
        )
    )
    with pytest.raises(ProviderContextTooLongError):
        claude_413.complete(
            CompletionRequest(model='claude-sonnet-5-5', messages=(ChatMessage(role='user', content='hi'),)),
            api_key=secret_c,
        )

    # Claude stop_reason='tool_use' without any tool_use block fails closed as ProviderResponseError
    claude_empty_tool = ClaudeAdapter(
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(
                200,
                json={
                    'id': 'msg_bad',
                    'type': 'message',
                    'role': 'assistant',
                    'model': 'claude-sonnet-5-5',
                    'stop_reason': 'tool_use',
                    'content': [{'type': 'text', 'text': 'missing tool block'}],
                    'usage': {'input_tokens': 10, 'output_tokens': 5},
                },
            )
        )
    )
    with pytest.raises(ProviderResponseError):
        claude_empty_tool.complete(
            CompletionRequest(model='claude-sonnet-5-5', messages=(ChatMessage(role='user', content='hi'),)),
            api_key=secret_c,
        )

    # Gemini rejects embedding-only models during test_connection (not generateContent-capable)
    gemini_embed_only = GeminiAdapter(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(
                200,
                json=(
                    {
                        'models': [
                            {
                                'name': 'models/text-embedding-004',
                                'baseModelId': 'text-embedding-004',
                                'supportedGenerationMethods': ['embedContent'],
                            }
                        ]
                    }
                    if req.url.path.rstrip('/').endswith('/models')
                    else {
                        'name': 'models/text-embedding-004',
                        'baseModelId': 'text-embedding-004',
                        'supportedGenerationMethods': ['embedContent'],
                    }
                ),
            )
        )
    )
    res_embed = gemini_embed_only.test_connection(
        api_key=secret_g, model='text-embedding-004', level='custom'
    )
    assert res_embed.ok is False
    assert res_embed.outcome == 'model_unavailable'

    # Path-traversal model IDs are rejected both at catalog validation and Gemini slug normalization
    for bad_model in ('a/../secrets', '../secrets', 'a/./b', 'a//b', 'a/'):
        with pytest.raises(ValueError):
            CompletionRequest(model=bad_model, messages=(ChatMessage(role='user', content='hi'),))
    for bad_gemini in ('a/b', 'models/..', 'models/a/b'):
        with pytest.raises(ValueError, match='Invalid Gemini model'):
            GeminiAdapter().test_connection(api_key=secret_g, model=bad_gemini, level='custom')


def test_claude_context_window_truncation_and_cache_write_accounting():
    secret_c = SYNTH_KEYS['claude']

    # 1. stop_reason == 'model_context_window_exceeded' treated as truncation:
    #    finish_reason='length', drops partial tool calls/continuations, skips structured JSON parse.
    trunc_adapter = ClaudeAdapter(
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(
                200,
                json={
                    'id': 'msg_ctx_trunc',
                    'type': 'message',
                    'role': 'assistant',
                    'model': 'claude-sonnet-5-5',
                    'stop_reason': 'model_context_window_exceeded',
                    'content': [
                        {'type': 'thinking', 'thinking': 'partial', 'signature': 'sig_drop'},
                        {'type': 'text', 'text': '{"partial":'},
                        {
                            'type': 'tool_use',
                            'id': 'toolu_drop_1',
                            'name': 'lookup_harbor_note',
                            'input': {'pier': 'north'},
                        },
                    ],
                    'usage': {'input_tokens': 80, 'output_tokens': 12},
                },
            )
        )
    )
    trunc_resp = trunc_adapter.complete(
        CompletionRequest(
            model='claude-sonnet-5-5',
            messages=(ChatMessage(role='user', content='Summarize.'),),
            structured_output=StructuredOutputSchema(
                name='summary',
                schema={'type': 'object', 'properties': {'partial': {'type': 'string'}}},
            ),
        ),
        api_key=secret_c,
    )
    assert trunc_resp.finish_reason == 'length'
    assert trunc_resp.tool_calls == ()
    assert trunc_resp.continuation_items == ()
    assert trunc_resp.structured_data is None
    assert trunc_resp.usage.complete is True
    assert trunc_resp.usage.input_tokens == 80
    assert trunc_resp.usage.output_tokens == 12

    # 2. Standard 5m cache writes preserve cache_creation_input_tokens with complete=True;
    #    non-zero 1h cache writes or mismatched breakdowns mark complete=False so budget holds stay conservative.
    for raw_usage, expected_complete, expected_write in (
        (
            {
                'input_tokens': 70,
                'cache_creation_input_tokens': 20,
                'cache_read_input_tokens': 30,
                'output_tokens': 15,
                'cache_creation': {'ephemeral_5m_input_tokens': 20, 'ephemeral_1h_input_tokens': 0},
            },
            True,
            20,
        ),
        (
            {
                'input_tokens': 70,
                'cache_creation_input_tokens': 20,
                'cache_read_input_tokens': 30,
                'output_tokens': 15,
                'cache_creation': {'ephemeral_5m_input_tokens': 10, 'ephemeral_1h_input_tokens': 10},
            },
            False,
            20,
        ),
        (
            {
                'input_tokens': 70,
                'cache_creation_input_tokens': 20,
                'cache_read_input_tokens': 30,
                'output_tokens': 15,
                'cache_creation': {'ephemeral_5m_input_tokens': 5, 'ephemeral_1h_input_tokens': 0},
            },
            False,
            20,
        ),
    ):
        adapter = ClaudeAdapter(
            transport=httpx.MockTransport(
                lambda _r, u=raw_usage: httpx.Response(
                    200,
                    json={
                        'id': 'msg_cache',
                        'type': 'message',
                        'role': 'assistant',
                        'model': 'claude-sonnet-5-5',
                        'stop_reason': 'end_turn',
                        'content': [{'type': 'text', 'text': 'Cached turn.'}],
                        'usage': u,
                    },
                )
            )
        )
        resp = adapter.complete(
            CompletionRequest(model='claude-sonnet-5-5', messages=(ChatMessage(role='user', content='hi'),)),
            api_key=secret_c,
        )
        assert resp.usage.input_tokens == 120
        assert resp.usage.cached_input_tokens == 30
        assert resp.usage.cache_creation_input_tokens == expected_write
        assert resp.usage.complete is expected_complete


def test_claude_preserves_interleaved_ordered_blocks_without_merging():
    secret_c = SYNTH_KEYS['claude']
    interleaved_blocks = [
        {'type': 'text', 'text': 'Checking North Pier first.'},
        {
            'type': 'thinking',
            'thinking': 'Reviewing synthetic harbor schedule before calling tool.',
            'signature': 'synthetic_claude_mid_turn_sig_v1',
        },
        {
            'type': 'tool_use',
            'id': 'toolu_interleaved_1',
            'name': 'lookup_harbor_note',
            'input': {'pier': 'north'},
        },
        {'type': 'text', 'text': 'Noted after call.'},
    ]
    turn_1 = {
        'id': 'msg_interleaved_1',
        'type': 'message',
        'role': 'assistant',
        'model': 'claude-sonnet-5-5',
        'stop_reason': 'tool_use',
        'content': interleaved_blocks,
        'usage': {'input_tokens': 50, 'output_tokens': 25},
    }
    turn_2 = {
        'id': 'msg_interleaved_2',
        'type': 'message',
        'role': 'assistant',
        'model': 'claude-sonnet-5-5',
        'stop_reason': 'end_turn',
        'content': [{'type': 'text', 'text': 'Done.'}],
        'usage': {'input_tokens': 95, 'output_tokens': 5},
    }
    sent_payloads: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        sent_payloads.append(json.loads(req.content.decode('utf-8')))
        return httpx.Response(200, json=turn_1 if len(sent_payloads) == 1 else turn_2)

    adapter = ClaudeAdapter(transport=httpx.MockTransport(handler))
    tools = (
        ToolDefinition(
            name='lookup_harbor_note',
            description='Look up synthetic harbor note.',
            parameters={'type': 'object', 'properties': {'pier': {'type': 'string'}}},
        ),
    )
    r1 = adapter.complete(
        CompletionRequest(
            model='claude-sonnet-5-5',
            messages=(ChatMessage(role='user', content='Check north pier.'),),
            tools=tools,
        ),
        api_key=secret_c,
    )
    assert r1.text == 'Checking North Pier first.\nNoted after call.'
    assert len(r1.tool_calls) == 1
    assert r1.tool_calls[0].id == 'toolu_interleaved_1'

    r2 = adapter.complete(
        CompletionRequest(
            model='claude-sonnet-5-5',
            messages=(
                ChatMessage(role='user', content='Check north pier.'),
                r1.to_assistant_message(),
                ChatMessage(
                    role='tool',
                    tool_call_id='toolu_interleaved_1',
                    content='{"lantern": "brass"}',
                ),
            ),
            tools=tools,
        ),
        api_key=secret_c,
    )
    assert r2.text == 'Done.'
    replayed_blocks = sent_payloads[1]['messages'][1]['content']
    assert replayed_blocks == interleaved_blocks


def test_gemini_preserves_interleaved_ordered_signed_parts_without_merging():
    secret_g = SYNTH_KEYS['gemini']
    interleaved_parts = [
        {'thought': True, 'text': 'Inspecting both piers in sequence.'},
        {'text': 'Checking North Pier first.', 'thoughtSignature': 'sig_text_before'},
        {
            'functionCall': {
                'id': 'gem_interleaved_1',
                'name': 'lookup_harbor_note',
                'args': {'pier': 'north'},
            },
            'thoughtSignature': 'sig_fc_1',
        },
        {'text': 'Noted after call.', 'thoughtSignature': 'sig_text_after'},
        {'text': '', 'thoughtSignature': 'sig_empty_trailing'},
    ]
    turn_1 = {
        'modelVersion': 'gemini-4-hydrogen',
        'candidates': [
            {
                'content': {'role': 'model', 'parts': interleaved_parts},
                'finishReason': 'STOP',
            }
        ],
        'usageMetadata': {
            'promptTokenCount': 50,
            'candidatesTokenCount': 20,
            'thoughtsTokenCount': 10,
            'totalTokenCount': 80,
        },
    }
    turn_2 = {
        'modelVersion': 'gemini-4-hydrogen',
        'candidates': [
            {
                'content': {'role': 'model', 'parts': [{'text': 'Done.'}]},
                'finishReason': 'STOP',
            }
        ],
        'usageMetadata': {'promptTokenCount': 90, 'candidatesTokenCount': 5, 'totalTokenCount': 95},
    }
    sent_payloads: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        sent_payloads.append(json.loads(req.content.decode('utf-8')))
        return httpx.Response(200, json=turn_1 if len(sent_payloads) == 1 else turn_2)

    adapter = GeminiAdapter(transport=httpx.MockTransport(handler))
    tools = (
        ToolDefinition(
            name='lookup_harbor_note',
            description='Look up synthetic harbor note.',
            parameters={'type': 'object', 'properties': {'pier': {'type': 'string'}}},
        ),
    )
    r1 = adapter.complete(
        CompletionRequest(
            model='gemini-4-hydrogen',
            messages=(ChatMessage(role='user', content='Check north pier.'),),
            tools=tools,
        ),
        api_key=secret_g,
    )
    assert r1.text == 'Checking North Pier first.\nNoted after call.'
    assert len(r1.tool_calls) == 1
    assert r1.tool_calls[0].id == 'gem_interleaved_1'

    r2 = adapter.complete(
        CompletionRequest(
            model='gemini-4-hydrogen',
            messages=(
                ChatMessage(role='user', content='Check north pier.'),
                r1.to_assistant_message(),
                ChatMessage(
                    role='tool',
                    tool_call_id='gem_interleaved_1',
                    content='{"lantern": "brass"}',
                ),
            ),
            tools=tools,
        ),
        api_key=secret_g,
    )
    assert r2.text == 'Done.'
    replayed_model_parts = sent_payloads[1]['contents'][1]['parts']
    assert replayed_model_parts == interleaved_parts
    assert sent_payloads[1]['contents'][2]['parts'][0]['functionResponse']['name'] == 'lookup_harbor_note'


def test_gemini_usage_metadata_reconciles_totals_and_fails_closed_when_inconsistent():
    secret_g = SYNTH_KEYS['gemini']

    def run_with_usage(usage_meta: dict[str, Any]):
        adapter = GeminiAdapter(
            transport=httpx.MockTransport(
                lambda _r: httpx.Response(
                    200,
                    json={
                        'modelVersion': 'gemini-4-hydrogen',
                        'candidates': [
                            {'content': {'role': 'model', 'parts': [{'text': 'Reply.'}]}, 'finishReason': 'STOP'}
                        ],
                        'usageMetadata': usage_meta,
                    },
                )
            )
        )
        return adapter.complete(
            CompletionRequest(model='gemini-4-hydrogen', messages=(ChatMessage(role='user', content='hi'),)),
            api_key=secret_g,
        )

    # Missing candidatesTokenCount with thoughtsTokenCount > 0 and unexplained billable tokens -> complete=False
    r_missing_unexplained = run_with_usage({
        'promptTokenCount': 100,
        'thoughtsTokenCount': 20,
        'totalTokenCount': 150,
    })
    assert r_missing_unexplained.usage.complete is False

    # Missing candidatesTokenCount AND missing totalTokenCount -> complete=False
    r_missing_total = run_with_usage({
        'promptTokenCount': 100,
        'thoughtsTokenCount': 20,
    })
    assert r_missing_total.usage.complete is False

    # Missing candidatesTokenCount with exact total reconciliation (thinking-only turn) -> complete=True
    r_reconciled = run_with_usage({
        'promptTokenCount': 100,
        'thoughtsTokenCount': 20,
        'totalTokenCount': 120,
    })
    assert r_reconciled.usage.complete is True
    assert r_reconciled.usage.input_tokens == 100
    assert r_reconciled.usage.output_tokens == 20
    assert r_reconciled.usage.reasoning_tokens == 20
    assert r_reconciled.usage.total_tokens == 120

    # cachedContentTokenCount > promptTokenCount + toolUsePromptTokenCount -> complete=False
    r_bad_cache = run_with_usage({
        'promptTokenCount': 100,
        'cachedContentTokenCount': 120,
        'candidatesTokenCount': 10,
        'totalTokenCount': 110,
    })
    assert r_bad_cache.usage.complete is False

    # totalTokenCount exceeds sum of accounted buckets -> complete=False
    r_unaccounted = run_with_usage({
        'promptTokenCount': 100,
        'toolUsePromptTokenCount': 10,
        'candidatesTokenCount': 20,
        'thoughtsTokenCount': 5,
        'totalTokenCount': 150,
    })
    assert r_unaccounted.usage.complete is False

    # Gemini RPC DEADLINE_EXCEEDED even on HTTP 500 retains uncertain_cost=True
    deadline_adapter = GeminiAdapter(
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(
                500,
                json={'error': {'code': 500, 'status': 'DEADLINE_EXCEEDED', 'message': 'Deadline exceeded'}},
            )
        )
    )
    with pytest.raises(ProviderTimeoutError) as dl_exc:
        deadline_adapter.complete(
            CompletionRequest(model='gemini-4-hydrogen', messages=(ChatMessage(role='user', content='hi'),)),
            api_key=secret_g,
        )
    assert dl_exc.value.uncertain_cost is True


@pytest.mark.parametrize('provider_id', ('claude', 'gemini'))
def test_claude_and_gemini_enforce_streaming_response_size_caps(provider_id: str):
    fx = _load_fixture(provider_id)
    secret = SYNTH_KEYS[provider_id]

    class _CountingStream(httpx.SyncByteStream):
        def __init__(self, chunk_size: int, max_chunks: int) -> None:
            self.chunk_size = chunk_size
            self.max_chunks = max_chunks
            self.chunks_yielded = 0

        def __iter__(self):
            payload = b'x' * self.chunk_size
            for _ in range(self.max_chunks):
                self.chunks_yielded += 1
                yield payload

    # 1. Oversized HTTP 200 (> 16 MiB) aborts mid-stream before reading the full 40 MiB stream.
    ok_stream = _CountingStream(chunk_size=1024 * 1024, max_chunks=40)
    adapter_ok = _make_adapter(
        provider_id,
        httpx.MockTransport(lambda _r: httpx.Response(200, stream=ok_stream)),
    )
    req = CompletionRequest(model=fx['everyday_model'], messages=(ChatMessage(role='user', content='hi'),))
    with pytest.raises(ProviderResponseError, match='unexpectedly large') as size_exc:
        adapter_ok.complete(req, api_key=secret)
    assert size_exc.value.uncertain_cost is True
    assert ok_stream.chunks_yielded == 17  # Stopped immediately on crossing 16 MiB

    # Also stops early on test_connection without crashing
    conn_stream = _CountingStream(chunk_size=1024 * 1024, max_chunks=40)
    res_conn = _make_adapter(
        provider_id,
        httpx.MockTransport(lambda _r: httpx.Response(200, stream=conn_stream)),
    ).test_connection(api_key=secret, model=fx['everyday_model'], level='everyday')
    assert res_conn.ok is False
    assert res_conn.outcome == 'provider_error'
    assert conn_stream.chunks_yielded == 17

    # 2. Oversized error body (> 512 KiB) stops streaming early and still classifies status code cleanly.
    err_stream = _CountingStream(chunk_size=128 * 1024, max_chunks=20)
    adapter_err = _make_adapter(
        provider_id,
        httpx.MockTransport(lambda _r: httpx.Response(500, stream=err_stream)),
    )
    with pytest.raises(ProviderError) as err_exc:
        adapter_err.complete(req, api_key=secret)
    assert err_exc.value.http_status == 500
    assert err_exc.value.retryable is True
    assert err_stream.chunks_yielded == 5  # Stopped immediately on crossing 512 KiB


def test_custom_model_id_keeps_non_traversal_dots_recoverable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _clear_all_provider_env(monkeypatch)
    lib = Library(tmp_path / 'books')
    onboarding.initialize(lib, 'UTC')
    kc = MemoryKeychainBackend()

    # Simulate an existing store that already saved a non-traversal dotted custom model ID.
    cfg_path = lib.state / 'config.json'
    cfg = json.loads(cfg_path.read_text(encoding='utf-8'))
    cfg['assistant'] = {
        'version': 1,
        'enabled': False,
        'consent_recorded_at': None,
        'consent_evidence': None,
        'disabled_at': None,
        'provider': 'gemini',
        'default_level': 'everyday',
        'custom_model': {
            'model_id': 'team..model',
            'pricing_mode': 'conservative_hold',
            'input_usd_per_million': None,
            'output_usd_per_million': None,
            'conservative_hold_accepted': True,
            'conservative_hold_usd': '0.50',
        },
        'updated_at': None,
    }
    atomic_json(cfg_path, cfg)

    view = assistant_settings_view(lib, keychain=kc)
    assert view['active_model']['model_id'] == 'team..model'
    cleared = configure_assistant_model(lib, provider='gemini', default_level='everyday', use_custom_model=False, keychain=kc)
    assert cleared['active_model']['is_custom'] is False
    assert cleared['active_model']['model_id'] == 'gemini-4-hydrogen'


def test_consent_binds_to_reviewed_provider_and_require_allowed_fails_closed_on_switch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    from book_library.assistant.settings import require_assistant_allowed

    _clear_all_provider_env(monkeypatch)
    lib = Library(tmp_path / 'books')
    onboarding.initialize(lib, 'UTC')
    kc = MemoryKeychainBackend()
    kc.set_key('openai', SYNTH_KEYS['openai'])
    kc.set_key('gemini', SYNTH_KEYS['gemini'])
    kc.set_key('claude', SYNTH_KEYS['claude'])
    lib._assistant_keychain = kc

    app = create_app(lib, enable_intake_worker=False)
    client = TestClient(app, base_url='http://localhost')
    headers = _csrf_headers(client)

    # Tab B switches active provider to Gemini (which already has a saved key).
    assert client.post(
        '/api/ui/settings/ai/model',
        headers=headers,
        json={'fields': {'provider': 'gemini', 'default_level': 'everyday', 'use_custom_model': 'false'}},
    ).status_code == 200

    # Stale Tab A (which only reviewed OpenAI's terms) submits enable with expected_provider='openai'.
    stale_enable = client.post(
        '/api/ui/settings/ai/consent',
        headers=headers,
        json={
            'fields': {
                'enabled': 'true',
                'consent_acknowledged': 'true',
                'expected_provider': 'openai',
            }
        },
    )
    assert stale_enable.status_code == 400
    assert 'changed from OpenAI to Gemini' in stale_enable.text
    assert assistant_settings_view(lib, keychain=kc)['assistant']['enabled'] is False

    # Matching expected_provider='gemini' succeeds after reviewing Gemini's terms.
    ok_enable = client.post(
        '/api/ui/settings/ai/consent',
        headers=headers,
        json={
            'fields': {
                'enabled': 'true',
                'consent_acknowledged': 'true',
                'expected_provider': 'gemini',
            }
        },
    )
    assert ok_enable.status_code == 200
    assert ok_enable.json()['data']['assistant']['enabled'] is True

    # Disabling (opt-out) always succeeds even if a stale expected_provider is sent (fail-safe).
    ok_disable = client.post(
        '/api/ui/settings/ai/consent',
        headers=headers,
        json={'fields': {'enabled': 'false', 'expected_provider': 'openai'}},
    )
    assert ok_disable.status_code == 200
    assert ok_disable.json()['data']['assistant']['enabled'] is False

    # TOCTOU: provider switches mid-Keychain-lookup during set_assistant_enabled -> fails closed!
    class _SwitchingOnEnableKeychain(MemoryKeychainBackend):
        def get_key(self, provider_id: str) -> str | None:
            val = super().get_key(provider_id)
            if provider_id == 'gemini':
                cfg = json.loads((lib.state / 'config.json').read_text(encoding='utf-8'))
                cfg['assistant']['provider'] = 'claude'
                atomic_json(lib.state / 'config.json', cfg)
            return val

    switch_enable_kc = _SwitchingOnEnableKeychain()
    switch_enable_kc.set_key('gemini', SYNTH_KEYS['gemini'])
    switch_enable_kc.set_key('claude', SYNTH_KEYS['claude'])
    with pytest.raises(ValueError, match='changed from Gemini to Claude'):
        set_assistant_enabled(lib, True, keychain=switch_enable_kc)
    assert assistant_settings_view(lib, keychain=kc)['assistant']['enabled'] is False

    # TOCTOU: provider switches mid-Keychain-lookup during require_assistant_allowed -> fails closed
    # without looking up a second provider's key!
    set_assistant_enabled(lib, True, expected_provider='claude', keychain=kc)
    lookups: list[str] = []

    class _SwitchingOnRequestKeychain(MemoryKeychainBackend):
        def get_key(self, provider_id: str) -> str | None:
            lookups.append(provider_id)
            val = super().get_key(provider_id)
            if provider_id == 'claude':
                cfg = json.loads((lib.state / 'config.json').read_text(encoding='utf-8'))
                cfg['assistant']['provider'] = 'gemini'
                cfg['assistant']['enabled'] = True
                atomic_json(lib.state / 'config.json', cfg)
            return val

    switch_req_kc = _SwitchingOnRequestKeychain()
    switch_req_kc.set_key('claude', SYNTH_KEYS['claude'])
    switch_req_kc.set_key('gemini', SYNTH_KEYS['gemini'])
    with paid_requests_allowed(True):
        with pytest.raises(AssistantDisabledError, match='provider changed'):
            require_assistant_allowed(lib, keychain=switch_req_kc)
    assert lookups == ['claude']


# ---------------------------------------------------------------------------
# 4. Keychain, consent, no-substitution, HTTP, and CLI parity across all 3 providers
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('provider_id', PROVIDERS)
def test_keychain_consent_and_no_substitution_apply_to_each_provider(
    provider_id: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    _clear_all_provider_env(monkeypatch)
    lib = Library(tmp_path / f'books-{provider_id}')
    onboarding.initialize(lib, 'UTC')
    info = get_provider_info(provider_id)
    everyday = get_curated_model(provider_id, 'everyday')
    careful = get_curated_model(provider_id, 'careful')
    secret = SYNTH_KEYS[provider_id]
    fallback_secret = SYNTH_FALLBACK_KEYS[provider_id]

    kc = MemoryKeychainBackend()
    fake = FakeAssistantProvider(
        provider_id=provider_id,
        valid_keys={secret},
        available_models={careful.model_id},  # Everyday missing -> must never substitute!
    )

    # Configure provider and confirm fresh state is off and cannot enable without key
    configure_assistant_model(lib, provider=provider_id, default_level='everyday', keychain=kc)
    with pytest.raises(ValueError, match=info.display_name):
        set_assistant_enabled(lib, True, keychain=kc)

    # Env fallback resolution works per provider
    monkeypatch.setenv(info.env_var, fallback_secret)
    cred_env = resolve_provider_credential(provider_id, lib.state, keychain=kc)
    assert cred_env.present is True
    assert cred_env.active_source == 'env'
    assert cred_env.last_four == fallback_secret[-4:]
    monkeypatch.delenv(info.env_var)

    # Saving Keychain key makes assistant ready, NOT allowed
    view = save_provider_key(lib, provider_id, secret, keychain=kc)
    assert view['credential']['present'] is True
    assert view['credential']['active_source'] == 'keychain'
    assert view['credential']['last_four'] == secret[-4:]
    assert view['assistant']['enabled'] is False
    assert secret not in (lib.state / 'config.json').read_text(encoding='utf-8')

    req = CompletionRequest(model=everyday.model_id, messages=(ChatMessage(role='user', content='hi'),))
    with pytest.raises(AssistantDisabledError):
        complete_assistant_request(lib, req, keychain=kc, adapter=fake)
    assert fake.calls == []

    # Separate explicit consent enables assistant; budget gate still required before billable call
    set_assistant_enabled(lib, True, consent_evidence=f'Enabled {provider_id}', keychain=kc)
    with pytest.raises(AssistantBudgetRequiredError):
        complete_assistant_request(lib, req, keychain=kc, adapter=fake)

    # Non-billable Test connection reports everyday unavailable and offers careful (no substitution)
    _, conn = test_assistant_connection(lib, keychain=kc, adapter=fake)
    assert conn.ok is False
    assert conn.outcome == 'model_unavailable'
    assert conn.suggested_level == 'careful'
    assert conn.suggested_model_id == careful.model_id

    # Billable call with budget gate against unavailable everyday raises ProviderModelUnavailableError
    with paid_requests_allowed(True):
        with pytest.raises(ProviderModelUnavailableError) as caught:
            complete_assistant_request(
                lib,
                req,
                keychain=kc,
                adapter=fake,
                budget_gate=lambda _c, _a, _r, dispatch: dispatch(),
            )
    assert caught.value.suggested_model_id == careful.model_id

    # Switching to another provider turns the assistant off so user must review new provider's terms
    other_provider = 'gemini' if provider_id != 'gemini' else 'claude'
    switched = configure_assistant_model(lib, provider=other_provider, keychain=kc)
    assert switched['assistant']['provider'] == other_provider
    assert switched['assistant']['enabled'] is False
    assert switched['assistant']['disabled_at'] is not None

    # Deleting Keychain key for provider_id removes only that provider's entry
    kc.set_key(other_provider, SYNTH_KEYS[other_provider])
    _, removed = delete_provider_key(lib, provider_id, keychain=kc)
    assert removed is True
    assert kc.get_key(provider_id) is None
    assert kc.get_key(other_provider) == SYNTH_KEYS[other_provider]


def test_http_and_cli_multi_provider_setup_and_switch_flow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _clear_all_provider_env(monkeypatch)
    lib_root = tmp_path / 'books'
    lib = Library(lib_root)
    onboarding.initialize(lib, 'UTC')

    kc = MemoryKeychainBackend()
    fakes = {
        pid: FakeAssistantProvider(provider_id=pid, valid_keys={SYNTH_KEYS[pid]})
        for pid in PROVIDERS
    }
    lib._assistant_keychain = kc
    lib._assistant_adapters = fakes

    app = create_app(lib, enable_intake_worker=False)
    client = TestClient(app, base_url='http://localhost')
    headers = _csrf_headers(client)

    # Save OpenAI key and enable OpenAI
    assert client.post(
        '/api/ui/settings/ai/key',
        headers=headers,
        json={'fields': {'provider': 'openai', 'api_key': SYNTH_KEYS['openai']}},
    ).status_code == 200
    assert client.post(
        '/api/ui/settings/ai/consent',
        headers=headers,
        json={'fields': {'enabled': 'true', 'consent_acknowledged': 'true'}},
    ).status_code == 200

    # Switch to Gemini via web route -> assistant turns OFF cleanly with explanatory notice
    switch_resp = client.post(
        '/api/ui/settings/ai/model',
        headers=headers,
        json={'fields': {'provider': 'gemini', 'default_level': 'everyday', 'use_custom_model': 'false'}},
    )
    assert switch_resp.status_code == 200
    switch_data = switch_resp.json()['data']
    assert switch_data['assistant']['provider'] == 'gemini'
    assert switch_data['assistant']['enabled'] is False
    assert 'turned off' in switch_data['message'].lower()
    assert 'Gemini' in switch_data['message']
    assert switch_data['active_model']['model_id'] == 'gemini-4-hydrogen'

    # Save Gemini key and test connection over HTTP
    save_gem = client.post(
        '/api/ui/settings/ai/key',
        headers=headers,
        json={'fields': {'provider': 'gemini', 'api_key': SYNTH_KEYS['gemini']}},
    )
    assert save_gem.status_code == 200
    assert 'Gemini API key' in save_gem.json()['data']['message']
    assert SYNTH_KEYS['gemini'] not in save_gem.text

    test_gem = client.post('/api/ui/settings/ai/test', headers=headers, json={'fields': {}})
    assert test_gem.status_code == 200
    assert test_gem.json()['data']['test_result']['ok'] is True
    assert test_gem.json()['data']['test_result']['provider'] == 'gemini'

    # CLI switch to Claude + delete-key defaults to active provider (claude)
    p = cli.parser()
    with use_keychain_backend(kc), use_provider_adapter('claude', fakes['claude']):
        cli_switch = cli.run(
            p.parse_args(['--root', str(lib_root), 'assistant', 'model', '--provider', 'claude', '--level', 'careful', '--json'])
        )
        assert cli_switch['assistant']['provider'] == 'claude'
        assert cli_switch['active_model']['model_id'] == 'claude-opus-5-5'

        kc.set_key('claude', SYNTH_KEYS['claude'])
        cli_test = cli.run(p.parse_args(['--root', str(lib_root), 'assistant', 'test', '--json']))
        assert cli_test['test_result']['ok'] is True
        assert cli_test['test_result']['provider'] == 'claude'

        cli_del = cli.run(p.parse_args(['--root', str(lib_root), 'assistant', 'delete-key', '--json']))
        assert cli_del['removed'] is True
        assert kc.get_key('claude') is None
        # OpenAI & Gemini keys remain untouched in Keychain
        assert kc.get_key('openai') == SYNTH_KEYS['openai']
        assert kc.get_key('gemini') == SYNTH_KEYS['gemini']

    # Config env file fallback works for Claude and Gemini too
    env_file = tmp_path / 'gemini.env'
    env_file.write_text(f'GEMINI_API_KEY={SYNTH_FALLBACK_KEYS["gemini"]}\n', encoding='utf-8')
    cfg = json.loads((lib.state / 'config.json').read_text(encoding='utf-8'))
    cfg['gemini_env_file'] = str(env_file)
    atomic_json(lib.state / 'config.json', cfg)
    cred_file = resolve_provider_credential('gemini', lib.state, keychain=MemoryKeychainBackend())
    assert cred_file.present is True
    assert cred_file.active_source == 'config_env_file'
    assert cred_file.last_four == SYNTH_FALLBACK_KEYS['gemini'][-4:]
