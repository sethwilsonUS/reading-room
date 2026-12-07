"""Optional live smoke test for OpenAI, Claude, and Gemini adapters.

NEVER runs by default and NEVER runs in CI. A developer must explicitly set
``READING_ROOM_LIVE_PROVIDER_SMOKE=1`` in their shell (and have the relevant
provider API key environment variable set).

By default, live smoke runs ONLY the non-billable ``test_connection()`` model
check. To also run a tiny billable completion turn (plain + structured JSON),
explicitly set ``READING_ROOM_LIVE_PROVIDER_SMOKE_BILLABLE=1``.
"""
from __future__ import annotations

import os

import pytest

from book_library.assistant import (
    ChatMessage,
    CompletionRequest,
    StructuredOutputSchema,
    get_curated_model,
    get_provider_adapter,
    get_provider_info,
)

LIVE_SMOKE_ENV_VAR = 'READING_ROOM_LIVE_PROVIDER_SMOKE'
LIVE_SMOKE_BILLABLE_ENV_VAR = 'READING_ROOM_LIVE_PROVIDER_SMOKE_BILLABLE'
PROVIDERS = ('openai', 'claude', 'gemini')


def _live_smoke_enabled() -> bool:
    return os.environ.get(LIVE_SMOKE_ENV_VAR) == '1' and os.environ.get('CI', '').lower() not in {
        '1',
        'true',
        'yes',
    }


def _live_billable_enabled() -> bool:
    return _live_smoke_enabled() and os.environ.get(LIVE_SMOKE_BILLABLE_ENV_VAR) == '1'


def test_live_provider_smoke_is_disabled_by_default(monkeypatch: pytest.MonkeyPatch):
    """Guarantee live provider smoke tests stay off by default and always stay off in CI."""
    monkeypatch.delenv(LIVE_SMOKE_ENV_VAR, raising=False)
    monkeypatch.delenv(LIVE_SMOKE_BILLABLE_ENV_VAR, raising=False)
    assert _live_smoke_enabled() is False
    assert _live_billable_enabled() is False

    # Even if a developer sets the opt-in var, CI=true must still block live network smoke runs.
    monkeypatch.setenv(LIVE_SMOKE_ENV_VAR, '1')
    monkeypatch.setenv('CI', 'true')
    assert _live_smoke_enabled() is False
    assert _live_billable_enabled() is False


@pytest.mark.skipif(
    not _live_smoke_enabled(),
    reason=f'Set {LIVE_SMOKE_ENV_VAR}=1 locally (outside CI) to run live provider smoke checks.',
)
@pytest.mark.parametrize('provider_id', PROVIDERS)
def test_live_provider_connection_smoke(provider_id: str):
    info = get_provider_info(provider_id)
    api_key = os.environ.get(info.env_var, '').strip()
    if not api_key:
        pytest.skip(f'{info.env_var} is not set; skipping live {info.display_name} smoke check.')

    everyday = get_curated_model(provider_id, 'everyday')
    adapter = get_provider_adapter(provider_id)
    result = adapter.test_connection(
        api_key=api_key,
        model=everyday.model_id,
        level='everyday',
        timeout_seconds=20.0,
    )
    assert result.billable is False
    assert result.ok is True, result.message

    if not _live_billable_enabled():
        return

    plain = adapter.complete(
        CompletionRequest(
            model=everyday.model_id,
            system_prompt='Reply in five words or fewer.',
            messages=(ChatMessage(role='user', content='Say: smoke check ok.'),),
            max_output_tokens=32,
            timeout_seconds=30.0,
        ),
        api_key=api_key,
    )
    assert plain.finish_reason == 'stop'
    assert plain.text.strip()
    assert plain.usage.complete is True
    assert plain.usage.input_tokens > 0
    assert plain.usage.output_tokens > 0

    structured = adapter.complete(
        CompletionRequest(
            model=everyday.model_id,
            messages=(ChatMessage(role='user', content='Return {"ok": true} as JSON.'),),
            structured_output=StructuredOutputSchema(
                name='smoke_status',
                schema={
                    'type': 'object',
                    'properties': {'ok': {'type': 'boolean'}},
                    'required': ['ok'],
                    'additionalProperties': False,
                },
            ),
            max_output_tokens=64,
            timeout_seconds=30.0,
        ),
        api_key=api_key,
    )
    assert structured.finish_reason == 'stop'
    assert isinstance(structured.structured_data, dict)
    assert structured.structured_data.get('ok') is True
