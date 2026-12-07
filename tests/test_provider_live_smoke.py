"""Optional non-billable live smoke test for OpenAI, Claude, and Gemini adapters.

NEVER runs by default and NEVER runs in CI. A developer must explicitly set
``READING_ROOM_LIVE_PROVIDER_SMOKE=1`` in their shell (and have the relevant
provider API key environment variable set).

This pytest module runs ONLY the non-billable ``test_connection()`` model check
so ordinary ``pytest`` runs never issue unreserved billable completions. For an
explicitly confirmed, spend-capped billable live check, invoke
``scripts/live_provider_smoke.py`` directly.
"""
from __future__ import annotations

from decimal import Decimal
import importlib.util
import os
from pathlib import Path
from typing import Any

import pytest

from book_library.assistant import (
    FakeAssistantProvider,
    get_curated_model,
    get_provider_adapter,
    get_provider_info,
    use_provider_adapter,
)

LIVE_SMOKE_ENV_VAR = 'READING_ROOM_LIVE_PROVIDER_SMOKE'
PROVIDERS = ('openai', 'claude', 'gemini')
SCRIPT_PATH = Path(__file__).resolve().parent.parent / 'scripts' / 'live_provider_smoke.py'


def _load_smoke_script() -> Any:
    spec = importlib.util.spec_from_file_location('live_provider_smoke_script', SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _live_smoke_enabled() -> bool:
    return os.environ.get(LIVE_SMOKE_ENV_VAR) == '1' and os.environ.get('CI', '').lower() not in {
        '1',
        'true',
        'yes',
    }


def test_live_provider_smoke_is_disabled_by_default(monkeypatch: pytest.MonkeyPatch):
    """Guarantee live provider smoke tests stay off by default and always stay off in CI."""
    monkeypatch.delenv(LIVE_SMOKE_ENV_VAR, raising=False)
    assert _live_smoke_enabled() is False

    # Even if a developer sets the opt-in var, CI=true must still block live network smoke runs.
    monkeypatch.setenv(LIVE_SMOKE_ENV_VAR, '1')
    monkeypatch.setenv('CI', 'true')
    assert _live_smoke_enabled() is False


def test_standalone_billable_smoke_script_enforces_ci_confirmation_and_spend_cap():
    """Verify scripts/live_provider_smoke.py guardrails completely offline with fake adapters."""
    mod = _load_smoke_script()

    with pytest.raises(RuntimeError, match='disabled in CI'):
        mod.run_smoke(['--provider', 'claude'], env={'CI': 'true'})

    with pytest.raises(ValueError, match='--i-accept-live-charges'):
        mod.run_smoke(
            ['--provider', 'claude', '--billable'],
            env={'ANTHROPIC_API_KEY': 'synthetic-key-for-guardrail-1234'},
        )

    with pytest.raises(ValueError, match='safety ceiling'):
        mod.run_smoke(
            ['--provider', 'claude', '--billable', '--i-accept-live-charges', '--max-estimated-usd', '1.00'],
            env={'ANTHROPIC_API_KEY': 'synthetic-key-for-guardrail-1234'},
        )

    # Spend cap lower than conservative estimate refuses before touching any adapter.
    est = mod.estimate_billable_smoke_usd('claude')
    assert est > Decimal('0')
    with pytest.raises(ValueError, match='exceeds --max-estimated-usd'):
        mod.run_smoke(
            [
                '--provider',
                'claude',
                '--billable',
                '--i-accept-live-charges',
                '--max-estimated-usd',
                '0.000001',
            ],
            env={'ANTHROPIC_API_KEY': 'synthetic-key-for-guardrail-1234'},
        )

    # Offline end-to-end verification using FakeAssistantProvider (zero network calls, key never echoed).
    fake = FakeAssistantProvider(provider_id='claude')
    secret = 'synthetic-offline-smoke-secret-9999'
    with use_provider_adapter('claude', fake):
        report = mod.run_smoke(
            ['--provider', 'claude'],
            env={'ANTHROPIC_API_KEY': secret},
        )
    assert report['billable'] is False
    assert report['results']['claude']['connection_ok'] is True
    assert secret not in str(report)


@pytest.mark.skipif(
    not _live_smoke_enabled(),
    reason=f'Set {LIVE_SMOKE_ENV_VAR}=1 locally (outside CI) to run non-billable live connection smoke checks.',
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
