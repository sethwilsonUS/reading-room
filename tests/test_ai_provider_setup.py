"""Tests for AI provider setup, Keychain credentials, consent, catalog, OpenAI adapter, and HTTP security.

Uses only synthetic libraries, isolated Keychain backends (plus a disposable
temp keychain file on macOS), and deterministic fake providers. Zero network
calls are made.
"""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import threading
from types import SimpleNamespace

from fastapi.testclient import TestClient
import httpx
import openai
import pytest

from book_library import cli, onboarding, public_config
from book_library.assistant import (
    AssistantBudgetRequiredError,
    AssistantDisabledError,
    ChatMessage,
    CompletionRequest,
    CompletionResponse,
    FakeAssistantProvider,
    KeychainError,
    MacOSKeychainBackend,
    MemoryKeychainBackend,
    OpenAIAdapter,
    ProviderAuthError,
    ProviderContextTooLongError,
    ProviderContinuationItem,
    ProviderModelUnavailableError,
    ProviderNetworkError,
    ProviderRateLimitError,
    ProviderResponseError,
    ProviderTimeoutError,
    StructuredOutputSchema,
    TokenUsage,
    ToolCall,
    ToolDefinition,
    UnavailableKeychainBackend,
    assistant_settings_view,
    complete_assistant_request,
    configure_assistant_model,
    delete_provider_key,
    get_curated_model,
    get_provider_info,
    key_last_four,
    load_catalog,
    make_tool_call_response,
    require_assistant_allowed,
    resolve_provider_credential,
    save_provider_key,
    set_assistant_enabled,
    test_assistant_connection,
    use_keychain_backend,
    use_provider_adapter,
    validate_api_key,
    validate_assistant_config,
    validate_custom_model_id,
    validate_price_per_million,
)
from book_library.assistant.provider import loads_strict_json
from book_library.budget import PaidRequestsDisabledError, paid_requests_allowed
from book_library.service import Library
from book_library.storage import atomic_json
from book_library.web import create_app

# Clearly synthetic non-secret test keys (never matching real provider key prefixes).
SYNTH_KEY_A = 'synthetic-openai-test-value-7890'
SYNTH_KEY_B = 'synthetic-openai-rotated-key-4321'
SYNTH_ENV_KEY = 'synthetic-env-fallback-token-5555'
SYNTH_FILE_KEY = 'synthetic-file-fallback-val-6666'


def _clear_openai_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv('OPENAI_API_KEY', raising=False)
    monkeypatch.delenv('LIBRARY_OPENAI_ENV', raising=False)


def _csrf_headers(client: TestClient, *, origin: str = 'http://localhost') -> dict[str, str]:
    boot = client.get('/api/ui/bootstrap')
    assert boot.status_code == 200
    token = boot.json()['csrf']
    return {'Origin': origin, 'X-CSRF-Token': token}


def _httpx_response(status: int, body: dict | None = None, headers: dict[str, str] | None = None) -> httpx.Response:
    req = httpx.Request('POST', 'https://api.openai.com/v1/responses')
    return httpx.Response(status, json=body or {'error': {'message': 'synthetic'}}, headers=headers, request=req)


# ---------------------------------------------------------------------------
# 1. Curated model catalog & validation
# ---------------------------------------------------------------------------

def test_curated_catalog_ships_verified_openai_models_and_pricing():
    catalog = load_catalog()
    assert catalog.schema_version == 1
    assert catalog.catalog_version
    assert catalog.price_check_date == '2026-12-07'
    assert str(catalog.custom_model_default_hold_usd) == '0.50'

    openai_info = get_provider_info('openai')
    assert openai_info.display_name == 'OpenAI'
    assert openai_info.data_use_terms_url == 'https://developers.openai.com/api/docs/guides/your-data'
    assert openai_info.pricing_url == 'https://developers.openai.com/api/docs/pricing'
    assert 'free' in openai_info.free_tier_training_warning.lower()

    everyday = get_curated_model('openai', 'everyday')
    careful = get_curated_model('openai', 'careful')
    assert everyday.model_id == 'gpt-6.2-sol'
    assert str(everyday.input_usd_per_million) == '2.00'
    assert str(everyday.output_usd_per_million) == '10.00'
    assert everyday.tool_support_confirmed is True
    assert everyday.structured_output_confirmed is True
    assert everyday.price_check_date == '2026-12-06'

    assert careful.model_id == 'gpt-6.2-astra'
    assert str(careful.input_usd_per_million) == '8.00'
    assert str(careful.output_usd_per_million) == '40.00'
    assert careful.tool_support_confirmed is True
    assert careful.structured_output_confirmed is True
    assert careful.price_check_date == '2026-12-06'
    assert openai_info.to_public_dict()['careful_relative_cost_multiple'] == '4'


def test_custom_model_and_price_validators_reject_invalid_inputs():
    assert validate_custom_model_id('gpt-6-luna') == 'gpt-6-luna'
    assert validate_price_per_million('0.10') == '0.10'
    assert validate_price_per_million('0') == '0'

    for bad_model in ('', '   ', 'has space', 'bad\nline', 'a' * 161, '-leading-dash', '\ud800bad'):
        with pytest.raises(ValueError):
            validate_custom_model_id(bad_model)

    for bad_price in ('', '   ', '-1.00', 'NaN', 'Infinity', '0.12345', True, None, '10001'):
        with pytest.raises(ValueError):
            validate_price_per_million(bad_price)


# ---------------------------------------------------------------------------
# 2. Keychain storage (never in argv) & fallback credential resolution
# ---------------------------------------------------------------------------

def test_macos_keychain_backend_never_passes_secret_in_process_arguments(monkeypatch):
    calls: list[dict] = []

    def fake_run(cmd, **kwargs):
        calls.append({'cmd': list(cmd), 'input': kwargs.get('input', '')})
        if cmd[1:] == ['-i']:
            return SimpleNamespace(returncode=0, stdout='', stderr='')
        if 'find-generic-password' in cmd:
            return SimpleNamespace(returncode=0, stdout=SYNTH_KEY_A + '\n', stderr='')
        if 'delete-generic-password' in cmd:
            return SimpleNamespace(returncode=0, stdout='', stderr='')
        return SimpleNamespace(returncode=44, stdout='', stderr='')

    monkeypatch.setattr(subprocess, 'run', fake_run)
    backend = MacOSKeychainBackend(security_bin='/usr/bin/security')
    monkeypatch.setattr(backend, 'is_available', lambda: True)

    backend.set_key('openai', SYNTH_KEY_A)
    assert len(calls) == 1
    argv = calls[0]['cmd']
    assert argv == ['/usr/bin/security', '-i']
    # Secret must NEVER appear in argv (neither raw nor hex).
    assert SYNTH_KEY_A not in ' '.join(argv)
    assert SYNTH_KEY_A.encode('utf-8').hex() not in ' '.join(argv)
    # Stdin uses -X <hex> with -U so there is strictly one entry per provider.
    assert '-U' in calls[0]['input']
    assert f'-X {SYNTH_KEY_A.encode("utf-8").hex()}' in calls[0]['input']
    assert SYNTH_KEY_A not in calls[0]['input']

    assert backend.get_key('openai') == SYNTH_KEY_A
    assert backend.delete_key('openai') is True


def test_macos_keychain_backend_errors_never_echo_secret(monkeypatch):
    def failing_run(cmd, **kwargs):
        return SimpleNamespace(returncode=36, stdout=SYNTH_KEY_A, stderr=f'error with {SYNTH_KEY_A}')

    monkeypatch.setattr(subprocess, 'run', failing_run)
    backend = MacOSKeychainBackend()
    monkeypatch.setattr(backend, 'is_available', lambda: True)

    with pytest.raises(KeychainError) as exc_info:
        backend.set_key('openai', SYNTH_KEY_A)
    assert SYNTH_KEY_A not in str(exc_info.value)

    def timeout_run(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=15)

    monkeypatch.setattr(subprocess, 'run', timeout_run)
    with pytest.raises(KeychainError) as exc_timeout:
        backend.set_key('openai', SYNTH_KEY_A)
    assert SYNTH_KEY_A not in str(exc_timeout.value)


@pytest.mark.skipif(sys.platform != 'darwin', reason='Real macOS /usr/bin/security probe runs on macOS only')
def test_macos_keychain_disposable_keychain_round_trip(tmp_path):
    """Verify real /usr/bin/security -i -X round-trip against a disposable temp keychain (never user login keychain)."""
    kc = tmp_path / 'disposable.keychain-db'
    pw = 'synthetic-disposable-pass'
    subprocess.run(['/usr/bin/security', 'create-keychain', '-p', pw, str(kc)], check=True)
    try:
        # Disable auto-lock and lock-on-sleep on the disposable test keychain so
        # /usr/bin/security can never trigger a macOS SecurityAgent GUI prompt.
        subprocess.run(['/usr/bin/security', 'set-keychain-settings', str(kc)], check=True)
        subprocess.run(['/usr/bin/security', 'unlock-keychain', '-p', pw, str(kc)], check=True)

        backend = MacOSKeychainBackend(service='com.reading-room.test-probe', keychain_path=kc)
        assert backend.is_available() is True
        assert backend.get_key('openai') is None

        secret_special = 'synthetic_"quote\'\\$!#1234'
        backend.set_key('openai', secret_special)
        assert backend.get_key('openai') == secret_special

        # Updating overwrites the single entry per provider cleanly.
        backend.set_key('openai', SYNTH_KEY_B)
        assert backend.get_key('openai') == SYNTH_KEY_B

        assert backend.delete_key('openai') is True
        assert backend.get_key('openai') is None
        assert backend.delete_key('openai') is False
    finally:
        subprocess.run(['/usr/bin/security', 'delete-keychain', str(kc)], check=False, capture_output=True)
        kc.unlink(missing_ok=True)


def test_macos_keychain_missing_explicit_path_fails_closed_without_invoking_security(tmp_path, monkeypatch):
    def forbid_security(*args, **kwargs):
        raise AssertionError('subprocess.run must never be invoked for a missing explicit keychain path')

    monkeypatch.setattr(subprocess, 'run', forbid_security)
    missing = tmp_path / 'nonexistent.keychain-db'
    backend = MacOSKeychainBackend(keychain_path=missing)
    monkeypatch.setattr(backend, 'is_available', lambda: True)

    with pytest.raises(KeychainError, match='not found'):
        backend.get_key('openai')
    with pytest.raises(KeychainError, match='not found'):
        backend.set_key('openai', SYNTH_KEY_A)
    with pytest.raises(KeychainError, match='not found'):
        backend.delete_key('openai')


def test_credential_resolution_precedence_and_secret_scrubbing(tmp_path, monkeypatch):
    _clear_openai_env(monkeypatch)
    lib = Library(tmp_path / 'books')
    onboarding.initialize(lib, 'UTC')

    env_file = tmp_path / 'openai.env'
    env_file.write_text(f'export OPENAI_API_KEY="{SYNTH_FILE_KEY}"\n', encoding='utf-8')
    cfg = json.loads((lib.state / 'config.json').read_text())
    cfg['openai_env_file'] = str(env_file)
    atomic_json(lib.state / 'config.json', cfg)

    kc = MemoryKeychainBackend()
    # 1. Only config openai_env_file present
    cred = resolve_provider_credential('openai', lib.state, keychain=kc)
    assert cred.present is True
    assert cred.active_source == 'config_env_file'
    assert cred.last_four == '6666'
    assert cred.secret_value() == SYNTH_FILE_KEY
    assert SYNTH_FILE_KEY not in repr(cred)
    assert SYNTH_FILE_KEY not in json.dumps(cred.to_public_dict())

    # 2. LIBRARY_OPENAI_ENV overrides config openai_env_file
    override_file = tmp_path / 'override.env'
    override_file.write_text(f'OPENAI_API_KEY={SYNTH_ENV_KEY}\n', encoding='utf-8')
    monkeypatch.setenv('LIBRARY_OPENAI_ENV', str(override_file))
    cred = resolve_provider_credential('openai', lib.state, keychain=kc)
    assert cred.active_source == 'env_file_override'
    assert cred.last_four == '5555'

    # 3. Direct OPENAI_API_KEY overrides env file
    monkeypatch.setenv('OPENAI_API_KEY', SYNTH_KEY_B)
    cred = resolve_provider_credential('openai', lib.state, keychain=kc)
    assert cred.active_source == 'env'
    assert cred.last_four == '4321'

    # 4. macOS Keychain takes priority over env fallback, and reports both cleanly
    kc.set_key('openai', SYNTH_KEY_A)
    cred = resolve_provider_credential('openai', lib.state, keychain=kc)
    assert cred.active_source == 'keychain'
    assert cred.last_four == '7890'
    assert cred.keychain_present is True
    assert cred.fallback_present is True
    assert cred.fallback_source == 'env'
    assert cred.fallback_last_four == '4321'
    serialized = json.dumps(cred.to_public_dict())
    for secret in (SYNTH_KEY_A, SYNTH_KEY_B, SYNTH_ENV_KEY, SYNTH_FILE_KEY):
        assert secret not in serialized

    # 5. Deleting Keychain entry falls back to OPENAI_API_KEY
    kc.delete_key('openai')
    cred = resolve_provider_credential('openai', lib.state, keychain=kc)
    assert cred.active_source == 'env'
    assert cred.keychain_present is False
    assert cred.last_four == '4321'


def test_unavailable_keychain_still_uses_env_fallback_and_rejects_keychain_writes(tmp_path, monkeypatch):
    _clear_openai_env(monkeypatch)
    monkeypatch.setenv('OPENAI_API_KEY', SYNTH_ENV_KEY)
    backend = UnavailableKeychainBackend()
    cred = resolve_provider_credential('openai', tmp_path, keychain=backend)
    assert cred.keychain_available is False
    assert cred.present is True
    assert cred.active_source == 'env'
    assert cred.last_four == '5555'

    with pytest.raises(KeychainError):
        backend.set_key('openai', SYNTH_KEY_A)


def test_symlink_env_file_is_rejected_safely(tmp_path, monkeypatch):
    _clear_openai_env(monkeypatch)
    real_env = tmp_path / 'real.env'
    real_env.write_text(f'OPENAI_API_KEY={SYNTH_FILE_KEY}\n', encoding='utf-8')
    link = tmp_path / 'link.env'
    link.symlink_to(real_env)
    monkeypatch.setenv('LIBRARY_OPENAI_ENV', str(link))

    cred = resolve_provider_credential('openai', tmp_path, keychain=MemoryKeychainBackend())
    assert cred.present is False
    assert cred.fallback_error and 'symbolic link' in cred.fallback_error
    assert SYNTH_FILE_KEY not in (cred.fallback_error or '')


def test_key_validation_and_last_four_guard():
    assert key_last_four('short') is None
    assert key_last_four(SYNTH_KEY_A) == '7890'
    for bad in ('', 'short', 'has space here', 'line\nbreak', 'x' * 513):
        with pytest.raises(ValueError) as exc:
            validate_api_key(bad)
        if bad.strip():
            assert bad.strip() not in str(exc.value)


# ---------------------------------------------------------------------------
# 3. Separate recorded consent & off-switch enforcement
# ---------------------------------------------------------------------------

def test_saved_key_is_ready_not_allowed_and_disabling_stops_all_requests(tmp_path, monkeypatch):
    _clear_openai_env(monkeypatch)
    lib = Library(tmp_path / 'books')
    onboarding.initialize(lib, 'UTC')
    kc = MemoryKeychainBackend()
    fake = FakeAssistantProvider(valid_keys={SYNTH_KEY_A})

    # Fresh library: off, no key, cannot enable without key
    view = assistant_settings_view(lib, keychain=kc)
    assert view['assistant']['enabled'] is False
    assert view['assistant']['state'] == 'not_configured'
    with pytest.raises(ValueError, match='Add an OpenAI API key'):
        set_assistant_enabled(lib, True, keychain=kc)

    # Save key -> ready, NOT allowed
    view = save_provider_key(lib, 'openai', SYNTH_KEY_A, keychain=kc)
    assert view['credential']['present'] is True
    assert view['credential']['last_four'] == '7890'
    assert view['credential']['active_source'] == 'keychain'
    assert view['assistant']['enabled'] is False
    assert view['assistant']['state'] == 'ready_off'
    assert view['assistant']['can_send_requests'] is False

    # Key MUST NEVER enter config.json, settings_status, or doctor output
    raw_config = (lib.state / 'config.json').read_text(encoding='utf-8')
    assert SYNTH_KEY_A not in raw_config
    assert '7890' not in raw_config
    assert SYNTH_KEY_A not in json.dumps(public_config.settings_status(lib))
    assert SYNTH_KEY_A not in json.dumps(onboarding.doctor(lib))

    # Completion request while off MUST fail closed with ZERO provider calls
    req = CompletionRequest(model='gpt-6.2-sol', messages=(ChatMessage(role='user', content='Hello'),))
    with pytest.raises(AssistantDisabledError):
        complete_assistant_request(lib, req, keychain=kc, adapter=fake)
    assert fake.calls == []

    # Separate explicit consent enables assistant
    view = set_assistant_enabled(lib, True, consent_evidence='Owner enabled in settings', keychain=kc)
    assert view['assistant']['enabled'] is True
    assert view['assistant']['consent_recorded_at'] is not None
    assert view['assistant']['consent_evidence'] == 'Owner enabled in settings'
    assert view['assistant']['state'] == 'ready_on'
    assert view['assistant']['can_send_requests'] is True

    # Even when enabled, unreserved billable dispatch fails closed with ZERO provider calls
    with pytest.raises(AssistantBudgetRequiredError):
        complete_assistant_request(lib, req, keychain=kc, adapter=fake)
    assert fake.calls == []

    # Production OpenAIAdapter also fails closed before creating any client when unreserved
    def _forbid_client(*_args):
        raise AssertionError('OpenAI client must not be constructed without an assistant budget gate')

    with pytest.raises(AssistantBudgetRequiredError):
        complete_assistant_request(
            lib,
            req,
            keychain=kc,
            adapter=OpenAIAdapter(client_factory=_forbid_client),
        )

    # With an explicit budget reservation gate attached, completion runs via fake provider
    gate_events: list[str] = []

    def _recording_budget_gate(cfg, active, request_obj, dispatch):
        gate_events.append(f'{cfg["provider"]}:{active["model_id"]}:{request_obj.model}')
        return dispatch()

    resp = complete_assistant_request(
        lib,
        req,
        keychain=kc,
        adapter=fake,
        budget_gate=_recording_budget_gate,
    )
    assert resp.text == fake.default_reply_text
    assert gate_events == ['openai:gpt-6.2-sol:gpt-6.2-sol']
    assert len(fake.calls) == 1
    assert SYNTH_KEY_A not in json.dumps(fake.calls)

    # No-paid mode blocks completions BEFORE the budget gate or provider runs
    with paid_requests_allowed(False):
        with pytest.raises(PaidRequestsDisabledError):
            complete_assistant_request(
                lib,
                req,
                keychain=kc,
                adapter=fake,
                budget_gate=_recording_budget_gate,
            )
    assert len(gate_events) == 1
    assert len(fake.calls) == 1

    # Turning assistant off stops all requests immediately while preserving key
    view = set_assistant_enabled(lib, False, keychain=kc)
    assert view['assistant']['enabled'] is False
    assert view['assistant']['disabled_at'] is not None
    assert view['credential']['present'] is True
    with pytest.raises(AssistantDisabledError):
        complete_assistant_request(
            lib,
            req,
            keychain=kc,
            adapter=fake,
            budget_gate=_recording_budget_gate,
        )
    assert len(gate_events) == 1
    assert len(fake.calls) == 1


def test_corrupt_assistant_config_fails_closed_without_breaking_status(tmp_path):
    lib = Library(tmp_path / 'books')
    onboarding.initialize(lib, 'UTC')
    cfg = json.loads((lib.state / 'config.json').read_text())
    cfg['assistant'] = {'version': 1, 'enabled': 'true', 'provider': 'openai', 'default_level': 'everyday'}
    atomic_json(lib.state / 'config.json', cfg)

    # Local settings_status isolates the error and fails closed (enabled=False).
    summary = public_config.settings_status(lib)['assistant']
    assert summary['enabled'] is False
    assert summary['unavailable'] is True

    # Assistant settings and completions fail strictly.
    with pytest.raises(ValueError, match='true or false'):
        assistant_settings_view(lib)


# ---------------------------------------------------------------------------
# 4. Curated levels & advanced custom model pricing rules
# ---------------------------------------------------------------------------

def test_model_level_and_custom_model_pricing_requirements(tmp_path):
    lib = Library(tmp_path / 'books')
    onboarding.initialize(lib, 'UTC')
    cfg_before = json.loads((lib.state / 'config.json').read_text())
    cfg_before['openai_env_file'] = '/private/untouched.env'
    atomic_json(lib.state / 'config.json', cfg_before)

    # Switch to Careful
    view = configure_assistant_model(lib, default_level='careful', use_custom_model=False)
    assert view['active_model']['level'] == 'careful'
    assert view['active_model']['model_id'] == 'gpt-6.2-astra'
    assert json.loads((lib.state / 'config.json').read_text())['openai_env_file'] == '/private/untouched.env'

    # Custom model without prices and without accepting hold -> rejected
    with pytest.raises(ValueError, match='entered input/output prices or explicit acceptance'):
        configure_assistant_model(lib, use_custom_model=True, custom_model_id='gpt-6-luna')

    # Custom model with conservative_hold but NOT accepted -> rejected
    with pytest.raises(ValueError, match='Confirm that you accept'):
        configure_assistant_model(
            lib,
            use_custom_model=True,
            custom_model_id='gpt-6-luna',
            custom_pricing_mode='conservative_hold',
            accept_conservative_hold=False,
        )

    # Custom model with user-entered prices -> saved
    view = configure_assistant_model(
        lib,
        use_custom_model=True,
        custom_model_id='gpt-6-luna',
        custom_pricing_mode='per_million',
        custom_input_usd_per_million='0.10',
        custom_output_usd_per_million='0.50',
    )
    assert view['active_model']['is_custom'] is True
    assert view['active_model']['model_id'] == 'gpt-6-luna'
    assert view['active_model']['pricing_mode'] == 'per_million'
    assert view['active_model']['input_usd_per_million'] == '0.10'
    assert view['active_model']['output_usd_per_million'] == '0.50'

    # Custom model with explicitly accepted conservative hold -> saved
    view = configure_assistant_model(
        lib,
        use_custom_model=True,
        custom_model_id='custom-reasoning-v1',
        custom_pricing_mode='conservative_hold',
        accept_conservative_hold=True,
    )
    assert view['active_model']['pricing_mode'] == 'conservative_hold'
    assert view['active_model']['conservative_hold_usd'] == '0.50'

    # Returning to Everyday clears custom model cleanly
    view = configure_assistant_model(lib, default_level='everyday', use_custom_model=False)
    assert view['active_model']['is_custom'] is False
    assert view['active_model']['level'] == 'everyday'
    assert view['active_model']['model_id'] == 'gpt-6.2-sol'


# ---------------------------------------------------------------------------
# 5. Non-billable Test connection & no silent substitution
# ---------------------------------------------------------------------------

def test_connection_outcomes_and_no_silent_model_substitution(tmp_path, monkeypatch):
    _clear_openai_env(monkeypatch)
    lib = Library(tmp_path / 'books')
    onboarding.initialize(lib, 'UTC')
    kc = MemoryKeychainBackend()

    # Not configured
    _, res = test_assistant_connection(lib, keychain=kc, adapter=FakeAssistantProvider())
    assert res.ok is False
    assert res.outcome == 'not_configured'
    assert res.billable is False

    save_provider_key(lib, 'openai', SYNTH_KEY_A, keychain=kc)

    # Verified ok
    fake_ok = FakeAssistantProvider(valid_keys={SYNTH_KEY_A}, available_models={'gpt-6.2-sol', 'gpt-6.2-astra'})
    _, res = test_assistant_connection(lib, keychain=kc, adapter=fake_ok)
    assert res.ok is True
    assert res.outcome == 'ok'
    assert res.billable is False
    assert SYNTH_KEY_A not in res.message

    # Key rejected
    fake_bad_key = FakeAssistantProvider(valid_keys={SYNTH_KEY_B})
    _, res = test_assistant_connection(lib, keychain=kc, adapter=fake_bad_key)
    assert res.ok is False
    assert res.outcome == 'key_rejected'
    assert res.billable is False
    assert SYNTH_KEY_A not in res.message

    # Model unavailable: reports plainly, offers Careful, NEVER substitutes config
    fake_missing_everyday = FakeAssistantProvider(valid_keys={SYNTH_KEY_A}, available_models={'gpt-6.2-astra'})
    view, res = test_assistant_connection(lib, keychain=kc, adapter=fake_missing_everyday)
    assert res.ok is False
    assert res.outcome == 'model_unavailable'
    assert res.billable is False
    assert res.suggested_level == 'careful'
    assert res.suggested_model_id == 'gpt-6.2-astra'
    assert 'did not switch models automatically' in res.message
    assert view['active_model']['model_id'] == 'gpt-6.2-sol'  # unchanged!

    # Network unavailable
    fake_offline = FakeAssistantProvider(network_unavailable=True)
    _, res = test_assistant_connection(lib, keychain=kc, adapter=fake_offline)
    assert res.ok is False
    assert res.outcome == 'network_unavailable'
    assert res.billable is False


# ---------------------------------------------------------------------------
# 6. OpenAI adapter contract (fake SDK client — zero network)
# ---------------------------------------------------------------------------

class _FakeOpenAIClient:
    def __init__(self, *, models_list=None, retrieve_fn=None, responses_fn=None):
        self.closed = False
        self.list_calls = 0
        self.retrieve_calls: list[str] = []
        self.response_payloads: list[dict] = []
        self._models_list = models_list
        self._retrieve_fn = retrieve_fn
        self._responses_fn = responses_fn
        self.models = SimpleNamespace(list=self._list, retrieve=self._retrieve)
        self.responses = SimpleNamespace(create=self._create)

    def _list(self, **kwargs):
        self.list_calls += 1
        if isinstance(self._models_list, Exception):
            raise self._models_list
        return SimpleNamespace(data=[SimpleNamespace(id=mid) for mid in (self._models_list or [])])

    def _retrieve(self, model_id, **kwargs):
        self.retrieve_calls.append(model_id)
        if callable(self._retrieve_fn):
            return self._retrieve_fn(model_id)
        raise openai.NotFoundError('model not found', response=_httpx_response(404), body={'error': {'code': 'model_not_found'}})

    def _create(self, **kwargs):
        self.response_payloads.append(kwargs)
        if callable(self._responses_fn):
            return self._responses_fn(kwargs)
        raise AssertionError('responses.create should not have been called')

    def close(self):
        self.closed = True


def test_openai_adapter_test_connection_is_non_billable_and_maps_outcomes():
    # 1. Model present in models.list() -> ok, zero responses.create calls
    client_ok = _FakeOpenAIClient(models_list=['gpt-6.2-sol', 'gpt-6.2-astra'])
    adapter = OpenAIAdapter(client_factory=lambda key, url, timeout: client_ok)
    res = adapter.test_connection(api_key=SYNTH_KEY_A, model='gpt-6.2-sol', level='everyday')
    assert res.ok is True
    assert res.outcome == 'ok'
    assert res.billable is False
    assert client_ok.list_calls == 1
    assert client_ok.response_payloads == []
    assert client_ok.closed is True

    # 2. Model not in list, retrieve 404 -> model_unavailable offering other level
    client_missing = _FakeOpenAIClient(models_list=['gpt-6.2-astra'])
    adapter_missing = OpenAIAdapter(client_factory=lambda key, url, timeout: client_missing)
    res = adapter_missing.test_connection(api_key=SYNTH_KEY_A, model='gpt-6.2-sol', level='everyday')
    assert res.ok is False
    assert res.outcome == 'model_unavailable'
    assert res.suggested_level == 'careful'
    assert res.suggested_model_id == 'gpt-6.2-astra'
    assert client_missing.retrieve_calls == ['gpt-6.2-sol']
    assert client_missing.closed is True

    # 3. AuthenticationError -> key_rejected (never leaks secret even if message mentions it)
    auth_err = openai.AuthenticationError(
        f'Incorrect API key provided: {SYNTH_KEY_A}',
        response=_httpx_response(401),
        body={'error': {'code': 'invalid_api_key', 'message': SYNTH_KEY_A}},
    )
    client_auth = _FakeOpenAIClient(models_list=auth_err)
    res = OpenAIAdapter(client_factory=lambda *_: client_auth).test_connection(
        api_key=SYNTH_KEY_A, model='gpt-6.2-sol', level='everyday'
    )
    assert res.ok is False
    assert res.outcome == 'key_rejected'
    assert SYNTH_KEY_A not in res.message

    # 4. APIConnectionError -> network_unavailable
    conn_err = openai.APIConnectionError(request=httpx.Request('GET', 'https://api.openai.com/v1/models'))
    client_net = _FakeOpenAIClient(models_list=conn_err)
    res = OpenAIAdapter(client_factory=lambda *_: client_net).test_connection(
        api_key=SYNTH_KEY_A, model='gpt-6.2-sol', level='everyday'
    )
    assert res.ok is False
    assert res.outcome == 'network_unavailable'

    # 5. APITimeoutError -> timeout
    timeout_err = openai.APITimeoutError(request=httpx.Request('GET', 'https://api.openai.com/v1/models'))
    client_to = _FakeOpenAIClient(models_list=timeout_err)
    res = OpenAIAdapter(client_factory=lambda *_: client_to).test_connection(
        api_key=SYNTH_KEY_A, model='gpt-6.2-sol', level='everyday'
    )
    assert res.ok is False
    assert res.outcome == 'timeout'


def test_openai_adapter_chat_tools_structured_output_and_no_provider_only_features():
    tool = ToolDefinition(
        name='search_library',
        description='Search the local library for passages.',
        parameters={
            'type': 'object',
            'properties': {'query': {'type': 'string'}},
            'required': ['query'],
            'additionalProperties': False,
        },
    )
    # Turn 1: model requests a function tool call
    client1 = _FakeOpenAIClient(
        responses_fn=lambda payload: {
            'id': 'resp_1',
            'model': 'gpt-6.2-sol',
            'status': 'completed',
            'output': [
                {
                    'type': 'function_call',
                    'call_id': 'call_abc',
                    'name': 'search_library',
                    'arguments': '{"query": "copper birds"}',
                }
            ],
            'usage': {
                'input_tokens': 120,
                'output_tokens': 25,
                'total_tokens': 145,
                'input_tokens_details': {'cached_tokens': 10},
                'output_tokens_details': {'reasoning_tokens': 5},
            },
        }
    )
    adapter1 = OpenAIAdapter(client_factory=lambda *_: client1)
    req1 = CompletionRequest(
        model='gpt-6.2-sol',
        system_prompt='Stay grounded in local sources.',
        messages=(ChatMessage(role='user', content='Find passages about copper birds.'),),
        tools=(tool,),
        max_output_tokens=1024,
    )
    resp1 = adapter1.complete(req1, api_key=SYNTH_KEY_A)
    assert resp1.finish_reason == 'tool_calls'
    assert len(resp1.tool_calls) == 1
    assert resp1.tool_calls[0].id == 'call_abc'
    assert resp1.tool_calls[0].name == 'search_library'
    assert resp1.tool_calls[0].arguments == {'query': 'copper birds'}
    assert resp1.usage.input_tokens == 120
    assert resp1.usage.output_tokens == 25
    assert resp1.usage.cached_input_tokens == 10
    assert resp1.usage.reasoning_tokens == 5
    assert resp1.usage.complete is True
    # Confirm provider-only features stay off
    sent = client1.response_payloads[0]
    assert sent['store'] is False
    assert sent['truncation'] == 'disabled'
    assert all(t['type'] == 'function' for t in sent['tools'])
    assert 'previous_response_id' not in sent
    assert 'web_search' not in json.dumps(sent['tools'])
    assert client1.closed is True

    # Turn 2: feed tool result back and ask for strict structured output
    schema = StructuredOutputSchema(
        name='research_summary',
        schema={
            'type': 'object',
            'properties': {'summary': {'type': 'string'}, 'passage_count': {'type': 'integer'}},
            'required': ['summary', 'passage_count'],
            'additionalProperties': False,
        },
    )
    client2 = _FakeOpenAIClient(
        responses_fn=lambda payload: {
            'id': 'resp_2',
            'model': 'gpt-6.2-sol',
            'status': 'completed',
            'output': [
                {
                    'type': 'message',
                    'content': [{'type': 'output_text', 'text': '{"summary": "Found one passage.", "passage_count": 1}'}],
                }
            ],
            'usage': {'input_tokens': 200, 'output_tokens': 30, 'total_tokens': 230},
        }
    )
    adapter2 = OpenAIAdapter(client_factory=lambda *_: client2)
    req2 = CompletionRequest(
        model='gpt-6.2-sol',
        messages=(
            ChatMessage(role='user', content='Find passages about copper birds.'),
            ChatMessage(role='assistant', tool_calls=resp1.tool_calls),
            ChatMessage(role='tool', tool_call_id='call_abc', tool_name='search_library', content='{"hits": 1}'),
        ),
        structured_output=schema,
    )
    resp2 = adapter2.complete(req2, api_key=SYNTH_KEY_A)
    assert resp2.finish_reason == 'stop'
    assert resp2.structured_data == {'summary': 'Found one passage.', 'passage_count': 1}
    sent2 = client2.response_payloads[0]
    assert sent2['text']['format']['type'] == 'json_schema'
    assert sent2['text']['format']['strict'] is True
    assert any(item.get('type') == 'function_call_output' and item.get('call_id') == 'call_abc' for item in sent2['input'])


def test_openai_adapter_maps_all_typed_errors_and_rejects_deep_json(monkeypatch):
    req = CompletionRequest(model='gpt-6.2-sol', messages=(ChatMessage(role='user', content='hi'),))

    cases = [
        (
            openai.AuthenticationError('bad key', response=_httpx_response(401), body={'error': {'code': 'invalid_api_key'}}),
            ProviderAuthError,
        ),
        (
            openai.RateLimitError('slow down', response=_httpx_response(429, headers={'retry-after': '12'}), body={}),
            ProviderRateLimitError,
        ),
        (
            openai.NotFoundError('missing', response=_httpx_response(404), body={'error': {'code': 'model_not_found'}}),
            ProviderModelUnavailableError,
        ),
        (
            openai.BadRequestError(
                'maximum context length exceeded',
                response=_httpx_response(400),
                body={'error': {'code': 'context_length_exceeded', 'message': 'maximum context length'}},
            ),
            ProviderContextTooLongError,
        ),
        (
            openai.APITimeoutError(request=httpx.Request('POST', 'https://api.openai.com/v1/responses')),
            ProviderTimeoutError,
        ),
        (
            openai.APIConnectionError(request=httpx.Request('POST', 'https://api.openai.com/v1/responses')),
            ProviderNetworkError,
        ),
    ]
    for sdk_exc, expected_cls in cases:
        def _raise(_payload, exc=sdk_exc):
            raise exc

        client = _FakeOpenAIClient(responses_fn=_raise)
        adapter = OpenAIAdapter(client_factory=lambda *_, c=client: c)
        with pytest.raises(expected_cls) as caught:
            adapter.complete(req, api_key=SYNTH_KEY_A)
        assert SYNTH_KEY_A not in str(caught.value)
        if expected_cls is ProviderRateLimitError:
            assert caught.value.retry_after_seconds == 12.0
        if expected_cls is ProviderModelUnavailableError:
            assert caught.value.suggested_level == 'careful'
            assert caught.value.suggested_model_id == 'gpt-6.2-astra'
        if expected_cls is ProviderTimeoutError:
            assert caught.value.uncertain_cost is True

    # Explicit iterative depth guard (Python 3.15 safe!) and RecursionError guard
    deep = '[' * 80 + '1' + ']' * 80
    with pytest.raises(ValueError, match='maximum depth'):
        loads_strict_json(deep)

    monkeypatch.setattr(json, 'loads', lambda *a, **kw: (_ for _ in ()).throw(RecursionError('deep')))
    with pytest.raises(ValueError, match='invalid JSON'):
        loads_strict_json('{"ok": true}')


def test_fake_provider_multi_turn_tools_and_structured_output():
    fake = FakeAssistantProvider(valid_keys={SYNTH_KEY_A})
    fake.queue_response(
        make_tool_call_response(
            model='gpt-6.2-sol',
            calls=[ToolCall(id='c1', name='lookup_book', arguments={'work_id': 'w1'})],
        )
    )
    req = CompletionRequest(
        model='gpt-6.2-sol',
        messages=(ChatMessage(role='user', content='Check w1'),),
        tools=(ToolDefinition(name='lookup_book', description='Inspect one book'),),
    )
    turn1 = fake.complete(req, api_key=SYNTH_KEY_A)
    assert turn1.finish_reason == 'tool_calls'
    assert turn1.tool_calls[0].name == 'lookup_book'

    req2 = CompletionRequest(
        model='gpt-6.2-sol',
        messages=(
            ChatMessage(role='user', content='Check w1'),
            ChatMessage(role='assistant', tool_calls=turn1.tool_calls),
            ChatMessage(role='tool', tool_call_id='c1', content='{"title": "Synthetic Book"}'),
        ),
        structured_output=StructuredOutputSchema(
            name='book_note',
            schema={'type': 'object', 'properties': {'title': {'type': 'string'}}, 'required': ['title']},
        ),
    )
    turn2 = fake.complete(req2, api_key=SYNTH_KEY_A)
    assert turn2.finish_reason == 'stop'
    assert isinstance(turn2.structured_data, dict)
    assert turn2.usage.complete is True


# ---------------------------------------------------------------------------
# 7. Web routes, Host/Origin/CSRF security, and API secret hygiene
# ---------------------------------------------------------------------------

def test_web_routes_enforce_non_get_host_origin_csrf_and_never_return_secret(tmp_path, monkeypatch):
    _clear_openai_env(monkeypatch)
    lib = Library(tmp_path / 'books')
    onboarding.initialize(lib, 'UTC')
    kc = MemoryKeychainBackend()
    fake = FakeAssistantProvider(valid_keys={SYNTH_KEY_A}, available_models={'gpt-6.2-sol', 'gpt-6.2-astra'})
    lib._assistant_keychain = kc
    lib._assistant_adapters = {'openai': fake}

    app = create_app(lib, enable_intake_worker=False)
    client = TestClient(app, base_url='http://localhost')

    # GET is strictly read-only and never calls provider
    resp = client.get('/api/ui/settings/ai')
    assert resp.status_code == 200
    payload = resp.json()
    assert payload['page'] == 'ai_settings'
    assert payload['data']['assistant']['enabled'] is False
    assert payload['data']['credential']['present'] is False
    assert fake.calls == []

    # Mutating / test routes refuse GET
    for route in ('/api/ui/settings/ai/key', '/api/ui/settings/ai/key/delete', '/api/ui/settings/ai/consent', '/api/ui/settings/ai/model', '/api/ui/settings/ai/test'):
        assert client.get(route).status_code == 405

    # Non-localhost Host rejected (400)
    bad_host = TestClient(app, base_url='http://evil.example')
    assert bad_host.get('/api/ui/settings/ai').status_code == 400

    # Cross-origin POST rejected (403)
    headers = _csrf_headers(client)
    assert client.post(
        '/api/ui/settings/ai/key',
        headers={**headers, 'Origin': 'http://evil.example'},
        json={'fields': {'provider': 'openai', 'api_key': SYNTH_KEY_A}},
    ).status_code == 403

    # Missing CSRF token rejected (403)
    assert client.post(
        '/api/ui/settings/ai/key',
        headers={'Origin': 'http://localhost'},
        json={'fields': {'provider': 'openai', 'api_key': SYNTH_KEY_A}},
    ).status_code == 403

    # Unsupported Content-Type rejected (415)
    assert client.post(
        '/api/ui/settings/ai/key',
        headers={**headers, 'Content-Type': 'text/plain'},
        content='not-json',
    ).status_code == 415

    # Save key via protected POST: returns ONLY presence + last_four, NEVER raw key
    save_resp = client.post(
        '/api/ui/settings/ai/key',
        headers=headers,
        json={'fields': {'provider': 'openai', 'api_key': SYNTH_KEY_A}},
    )
    assert save_resp.status_code == 200
    assert SYNTH_KEY_A not in save_resp.text
    save_data = save_resp.json()['data']
    assert save_data['credential']['present'] is True
    assert save_data['credential']['last_four'] == '7890'
    assert save_data['credential']['active_source'] == 'keychain'
    assert save_data['assistant']['enabled'] is False

    # Enabling without consent checkbox fails (400)
    no_ack = client.post(
        '/api/ui/settings/ai/consent',
        headers=headers,
        json={'fields': {'enabled': 'true', 'consent_acknowledged': 'false'}},
    )
    assert no_ack.status_code == 400

    # Enabling with consent checkbox succeeds
    on_resp = client.post(
        '/api/ui/settings/ai/consent',
        headers=headers,
        json={'fields': {'enabled': 'true', 'consent_acknowledged': 'true'}},
    )
    assert on_resp.status_code == 200
    assert on_resp.json()['data']['assistant']['enabled'] is True

    # Test connection via POST succeeds non-billably
    test_resp = client.post('/api/ui/settings/ai/test', headers=headers, json={'fields': {}})
    assert test_resp.status_code == 200
    assert SYNTH_KEY_A not in test_resp.text
    tr = test_resp.json()['data']['test_result']
    assert tr['ok'] is True
    assert tr['outcome'] == 'ok'
    assert tr['billable'] is False

    # Update model to custom without price/hold fails (400); with hold succeeds (200)
    bad_custom = client.post(
        '/api/ui/settings/ai/model',
        headers=headers,
        json={'fields': {'default_level': 'everyday', 'use_custom_model': 'true', 'custom_model_id': 'gpt-6-luna'}},
    )
    assert bad_custom.status_code == 400

    ok_custom = client.post(
        '/api/ui/settings/ai/model',
        headers=headers,
        json={
            'fields': {
                'default_level': 'everyday',
                'use_custom_model': 'true',
                'custom_model_id': 'gpt-6-luna',
                'custom_pricing_mode': 'conservative_hold',
                'accept_conservative_hold': 'true',
            }
        },
    )
    assert ok_custom.status_code == 200
    assert ok_custom.json()['data']['active_model']['model_id'] == 'gpt-6-luna'

    # Delete key removes Keychain item
    del_resp = client.post('/api/ui/settings/ai/key/delete', headers=headers, json={'fields': {'provider': 'openai'}})
    assert del_resp.status_code == 200
    assert del_resp.json()['data']['credential']['present'] is False
    assert kc.get_key('openai') is None

    # Keychain failure returns 503 without leaking key
    kc.fail_on_set = 'Keychain locked'
    fail_kc = client.post(
        '/api/ui/settings/ai/key',
        headers=headers,
        json={'fields': {'provider': 'openai', 'api_key': SYNTH_KEY_B}},
    )
    assert fail_kc.status_code == 503
    assert SYNTH_KEY_B not in fail_kc.text


# ---------------------------------------------------------------------------
# 8. CLI behavior (zero --api-key flag, author-only mutation guards)
# ---------------------------------------------------------------------------

def test_cli_assistant_commands_and_agent_guard(tmp_path, monkeypatch):
    _clear_openai_env(monkeypatch)
    lib_root = tmp_path / 'books'
    lib = Library(lib_root)
    onboarding.initialize(lib, 'UTC')

    # Parser must never accept an API key flag in argv.
    p = cli.parser()
    with pytest.raises(SystemExit):
        p.parse_args(['--root', str(lib_root), 'assistant', 'status', '--api-key', 'never'])

    kc = MemoryKeychainBackend({'openai': SYNTH_KEY_A})
    fake = FakeAssistantProvider(valid_keys={SYNTH_KEY_A}, available_models={'gpt-6.2-sol', 'gpt-6.2-astra'})
    with use_keychain_backend(kc), use_provider_adapter('openai', fake):
        status = cli.run(p.parse_args(['--root', str(lib_root), 'assistant', 'status', '--json']))
        assert status['credential']['present'] is True
        assert status['credential']['last_four'] == '7890'
        assert SYNTH_KEY_A not in json.dumps(status)

        enabled = cli.run(p.parse_args(['--root', str(lib_root), 'assistant', 'enable', '--json']))
        assert enabled['assistant']['enabled'] is True

        tested = cli.run(p.parse_args(['--root', str(lib_root), 'assistant', 'test', '--json']))
        assert tested['test_result']['ok'] is True

        switched = cli.run(p.parse_args(['--root', str(lib_root), 'assistant', 'model', '--level', 'careful', '--json']))
        assert switched['active_model']['model_id'] == 'gpt-6.2-astra'

        disabled = cli.run(p.parse_args(['--root', str(lib_root), 'assistant', 'disable', '--json']))
        assert disabled['assistant']['enabled'] is False

        # Agent CLI mode must block all mutating assistant commands
        monkeypatch.setenv('LIBRARY_AGENT_NAME', 'synthetic-agent')
        from book_library.agent_checkpoint import PolicyRefusalError

        for argv in (
            ['--root', str(lib_root), 'assistant', 'enable'],
            ['--root', str(lib_root), 'assistant', 'disable'],
            ['--root', str(lib_root), 'assistant', 'model', '--level', 'everyday'],
            ['--root', str(lib_root), 'assistant', 'delete-key'],
            ['--root', str(lib_root), 'assistant', 'test'],
        ):
            with pytest.raises(PolicyRefusalError):
                cli.run(p.parse_args(argv))


def test_rejected_assistant_writes_do_not_create_config_json(tmp_path, monkeypatch):
    _clear_openai_env(monkeypatch)
    lib = Library(tmp_path / 'fresh-books')
    config_path = lib.state / 'config.json'
    assert not config_path.exists()

    with pytest.raises(ValueError, match='Add an OpenAI API key'):
        set_assistant_enabled(lib, True, keychain=MemoryKeychainBackend())
    assert not config_path.exists()

    with pytest.raises(ValueError, match='entered input/output prices'):
        configure_assistant_model(lib, use_custom_model=True, custom_model_id='gpt-6-luna')
    assert not config_path.exists()


def test_non_string_openai_env_file_reports_fallback_error(tmp_path, monkeypatch):
    _clear_openai_env(monkeypatch)
    lib = Library(tmp_path / 'books')
    onboarding.initialize(lib, 'UTC')
    cfg = json.loads((lib.state / 'config.json').read_text())
    cfg['openai_env_file'] = 12345
    atomic_json(lib.state / 'config.json', cfg)

    cred = resolve_provider_credential('openai', lib.state, keychain=MemoryKeychainBackend())
    assert cred.present is False
    assert cred.fallback_error and 'file path string' in cred.fallback_error


def test_openai_adapter_failed_status_body_and_403_retrieve_map_cleanly():
    # 403 on models.retrieve AFTER models.list succeeded -> model_unavailable (not key_rejected)
    def _deny_retrieve(_model_id):
        raise openai.PermissionDeniedError(
            'Forbidden',
            response=_httpx_response(403),
            body={'error': {'message': 'Access denied to this resource'}},
        )

    client_403 = _FakeOpenAIClient(models_list=['gpt-6.2-astra'], retrieve_fn=_deny_retrieve)
    res = OpenAIAdapter(client_factory=lambda *_: client_403).test_connection(
        api_key=SYNTH_KEY_A, model='gpt-6.2-sol', level='everyday'
    )
    assert res.ok is False
    assert res.outcome == 'model_unavailable'
    assert res.suggested_level == 'careful'

    # Responses API HTTP 200 payload with status='failed' maps cleanly to typed errors
    req = CompletionRequest(model='gpt-6.2-sol', messages=(ChatMessage(role='user', content='hi'),))
    client_failed_ctx = _FakeOpenAIClient(
        responses_fn=lambda _payload: {
            'status': 'failed',
            'error': {'code': 'context_length_exceeded', 'message': 'maximum context length'},
        }
    )
    with pytest.raises(ProviderContextTooLongError):
        OpenAIAdapter(client_factory=lambda *_: client_failed_ctx).complete(req, api_key=SYNTH_KEY_A)

    client_failed_model = _FakeOpenAIClient(
        responses_fn=lambda _payload: {
            'status': 'failed',
            'error': {'code': 'model_not_found', 'message': 'model retired'},
        }
    )
    with pytest.raises(ProviderModelUnavailableError) as caught:
        OpenAIAdapter(client_factory=lambda *_: client_failed_model).complete(req, api_key=SYNTH_KEY_A)
    assert caught.value.suggested_level == 'careful'


def test_keychain_error_fails_closed_without_activating_env_fallback(tmp_path, monkeypatch):
    _clear_openai_env(monkeypatch)
    monkeypatch.setenv('OPENAI_API_KEY', SYNTH_ENV_KEY)
    lib = Library(tmp_path / 'books')
    onboarding.initialize(lib, 'UTC')

    # 1. MemoryKeychainBackend simulating locked Keychain: fallback stays visible but NOT active
    locked_kc = MemoryKeychainBackend(fail_on_get='Keychain is locked.')
    cred = resolve_provider_credential('openai', lib.state, keychain=locked_kc)
    assert cred.present is False
    assert cred.active_source == 'none'
    assert cred.last_four is None
    assert cred.secret_value() is None
    assert cred.keychain_error == 'Keychain is locked.'
    assert cred.fallback_present is True
    assert cred.fallback_source == 'env'
    assert cred.fallback_last_four == '5555'

    # Test connection must fail closed without calling provider using env fallback
    fake = FakeAssistantProvider(valid_keys={SYNTH_ENV_KEY})
    _, test_res = test_assistant_connection(lib, keychain=locked_kc, adapter=fake)
    assert test_res.ok is False
    assert test_res.outcome == 'not_configured'
    assert 'Keychain is locked.' in test_res.message
    assert fake.calls == []

    # Enabling must also fail closed while Keychain cannot be read
    with pytest.raises(ValueError, match='Keychain is locked'):
        set_assistant_enabled(lib, True, keychain=locked_kc)

    # 2. Mocked /usr/bin/security returning locked status (36) on MacOSKeychainBackend (never live security)
    def locked_security(cmd, **kwargs):
        return SimpleNamespace(returncode=36, stdout='', stderr='User interaction is not allowed.')

    monkeypatch.setattr(subprocess, 'run', locked_security)
    mac_kc = MacOSKeychainBackend(security_bin='/usr/bin/security')
    monkeypatch.setattr(mac_kc, 'is_available', lambda: True)
    cred_mac = resolve_provider_credential('openai', lib.state, keychain=mac_kc)
    assert cred_mac.present is False
    assert cred_mac.active_source == 'none'
    assert cred_mac.secret_value() is None
    assert cred_mac.keychain_error is not None
    assert cred_mac.fallback_present is True

    # 3. Genuinely absent Keychain entry (returncode 44) DOES activate env fallback
    def absent_security(cmd, **kwargs):
        return SimpleNamespace(returncode=44, stdout='', stderr='The specified item could not be found.')

    monkeypatch.setattr(subprocess, 'run', absent_security)
    cred_absent = resolve_provider_credential('openai', lib.state, keychain=mac_kc)
    assert cred_absent.present is True
    assert cred_absent.active_source == 'env'
    assert cred_absent.secret_value() == SYNTH_ENV_KEY
    assert cred_absent.keychain_error is None


def test_enabled_config_requires_valid_consent_record_and_no_disabled_at(tmp_path):
    lib = Library(tmp_path / 'books')
    onboarding.initialize(lib, 'UTC')

    invalid_payloads = [
        {
            'version': 1,
            'enabled': True,
            'consent_recorded_at': None,
            'consent_evidence': 'Recorded',
            'disabled_at': None,
            'provider': 'openai',
            'default_level': 'everyday',
        },
        {
            'version': 1,
            'enabled': True,
            'consent_recorded_at': '2026-12-06T20:00:00+00:00',
            'consent_evidence': '   ',
            'disabled_at': None,
            'provider': 'openai',
            'default_level': 'everyday',
        },
        {
            'version': 1,
            'enabled': True,
            'consent_recorded_at': '2026-12-06T20:00:00+00:00',
            'consent_evidence': 'Recorded',
            'disabled_at': '2026-12-06T21:00:00+00:00',
            'provider': 'openai',
            'default_level': 'everyday',
        },
    ]
    for bad in invalid_payloads:
        with pytest.raises(ValueError):
            validate_assistant_config(bad)
        cfg = json.loads((lib.state / 'config.json').read_text(encoding='utf-8'))
        cfg['assistant'] = bad
        atomic_json(lib.state / 'config.json', cfg)
        summary = public_config.settings_status(lib)['assistant']
        assert summary['enabled'] is False
        assert summary['unavailable'] is True
        with pytest.raises(ValueError):
            require_assistant_allowed(lib, keychain=MemoryKeychainBackend({'openai': SYNTH_KEY_A}))


def test_disabling_assistant_during_paused_keychain_lookup_blocks_dispatch(tmp_path, monkeypatch):
    _clear_openai_env(monkeypatch)
    lib = Library(tmp_path / 'books')
    onboarding.initialize(lib, 'UTC')
    kc = MemoryKeychainBackend({'openai': SYNTH_KEY_A})
    set_assistant_enabled(lib, True, consent_evidence='Owner enabled', keychain=kc)

    lookup_entered = threading.Event()
    resume_lookup = threading.Event()

    class _PausingKeychain(MemoryKeychainBackend):
        def get_key(self, provider: str) -> str | None:
            lookup_entered.set()
            assert resume_lookup.wait(timeout=5.0)
            return super().get_key(provider)

    pausing_kc = _PausingKeychain({'openai': SYNTH_KEY_A})
    fake = FakeAssistantProvider(valid_keys={SYNTH_KEY_A})
    gate_called = False

    def _gate(cfg, active, req, dispatch):
        nonlocal gate_called
        gate_called = True
        return dispatch()

    req = CompletionRequest(model='gpt-6.2-sol', messages=(ChatMessage(role='user', content='Hello'),))
    caught_exc: list[BaseException] = []

    def _worker():
        try:
            complete_assistant_request(lib, req, keychain=pausing_kc, adapter=fake, budget_gate=_gate)
        except BaseException as exc:
            caught_exc.append(exc)

    thread = threading.Thread(target=_worker)
    thread.start()
    try:
        assert lookup_entered.wait(timeout=5.0)
        # Disabling while credential resolution waits must succeed immediately without deadlock
        set_assistant_enabled(lib, False, keychain=kc)
        resume_lookup.set()
        thread.join(timeout=5.0)
        assert not thread.is_alive()
    finally:
        resume_lookup.set()
        thread.join(timeout=5.0)

    assert len(caught_exc) == 1
    assert isinstance(caught_exc[0], AssistantDisabledError)
    assert gate_called is False
    assert fake.calls == []


def test_openai_adapter_preserves_encrypted_reasoning_across_stateless_tool_turns():
    tool = ToolDefinition(
        name='search_library',
        description='Search the local library.',
        parameters={'type': 'object', 'properties': {'query': {'type': 'string'}}, 'required': ['query']},
    )
    reasoning_item = {
        'id': 'rs_synthetic_001',
        'type': 'reasoning',
        'summary': [{'type': 'summary_text', 'text': 'Planning a local search.'}],
        'encrypted_content': 'gAAAA_synthetic_encrypted_reasoning_blob',
    }
    client1 = _FakeOpenAIClient(
        responses_fn=lambda payload: {
            'id': 'resp_r1',
            'model': 'gpt-6.2-astra',
            'status': 'completed',
            'output': [
                reasoning_item,
                {
                    'type': 'function_call',
                    'call_id': 'call_r1',
                    'name': 'search_library',
                    'arguments': '{"query": "harbor"}',
                    'status': 'completed',
                },
            ],
            'usage': {'input_tokens': 80, 'output_tokens': 40, 'total_tokens': 120},
        }
    )
    adapter1 = OpenAIAdapter(client_factory=lambda *_: client1)
    req1 = CompletionRequest(
        model='gpt-6.2-astra',
        messages=(ChatMessage(role='user', content='Search harbor.'),),
        tools=(tool,),
    )
    resp1 = adapter1.complete(req1, api_key=SYNTH_KEY_A)
    assert client1.response_payloads[0]['store'] is False
    assert client1.response_payloads[0]['include'] == ['reasoning.encrypted_content']
    assert resp1.finish_reason == 'tool_calls'
    assert len(resp1.continuation_items) == 1
    assert resp1.continuation_items[0].provider == 'openai'
    assert resp1.continuation_items[0].payload == reasoning_item

    # Foreign continuation items are ignored cleanly when building OpenAI payloads
    assistant_msg = resp1.to_assistant_message()
    with_foreign = ChatMessage(
        role='assistant',
        content=assistant_msg.content,
        tool_calls=assistant_msg.tool_calls,
        continuation_items=assistant_msg.continuation_items
        + (ProviderContinuationItem(provider='other_provider', payload={'type': 'opaque', 'data': 'x'}),),
    )

    client2 = _FakeOpenAIClient(
        responses_fn=lambda payload: {
            'id': 'resp_r2',
            'model': 'gpt-6.2-astra',
            'status': 'completed',
            'output': [{'type': 'message', 'content': [{'type': 'output_text', 'text': 'Done.'}]}],
            'usage': {'input_tokens': 150, 'output_tokens': 12, 'total_tokens': 162},
        }
    )
    adapter2 = OpenAIAdapter(client_factory=lambda *_: client2)
    req2 = CompletionRequest(
        model='gpt-6.2-astra',
        messages=(
            ChatMessage(role='user', content='Search harbor.'),
            with_foreign,
            ChatMessage(role='tool', tool_call_id='call_r1', tool_name='search_library', content='{"hits": 2}'),
        ),
        tools=(tool,),
    )
    resp2 = adapter2.complete(req2, api_key=SYNTH_KEY_A)
    assert resp2.text == 'Done.'
    sent_input = client2.response_payloads[0]['input']
    assert sent_input[0] == {'role': 'user', 'content': 'Search harbor.'}
    assert sent_input[1] == reasoning_item
    assert sent_input[2]['type'] == 'function_call'
    assert sent_input[2]['call_id'] == 'call_r1'
    assert sent_input[3]['type'] == 'function_call_output'
    assert not any(item.get('type') == 'opaque' for item in sent_input)


def test_openai_adapter_withholds_incomplete_tool_calls_and_surfaces_refusals():
    req = CompletionRequest(model='gpt-6.2-sol', messages=(ChatMessage(role='user', content='hi'),))

    # 1. Incomplete response (max_output_tokens) with incomplete function_call -> length, ZERO executable calls
    client_trunc = _FakeOpenAIClient(
        responses_fn=lambda _payload: {
            'status': 'incomplete',
            'incomplete_details': {'reason': 'max_output_tokens'},
            'output': [
                {
                    'type': 'function_call',
                    'call_id': 'call_partial',
                    'name': 'search_library',
                    'arguments': '',
                    'status': 'incomplete',
                }
            ],
            'usage': {'input_tokens': 50, 'output_tokens': 100, 'total_tokens': 150},
        }
    )
    resp_trunc = OpenAIAdapter(client_factory=lambda *_: client_trunc).complete(req, api_key=SYNTH_KEY_A)
    assert resp_trunc.finish_reason == 'length'
    assert resp_trunc.tool_calls == ()

    # 2. Incomplete response (content_filter) with a tool call -> content_filter, ZERO executable calls
    client_cf = _FakeOpenAIClient(
        responses_fn=lambda _payload: {
            'status': 'incomplete',
            'incomplete_details': {'reason': 'content_filter'},
            'output': [
                {
                    'type': 'function_call',
                    'call_id': 'call_cf',
                    'name': 'search_library',
                    'arguments': '{"query": "x"}',
                    'status': 'completed',
                }
            ],
            'usage': {'input_tokens': 50, 'output_tokens': 10, 'total_tokens': 60},
        }
    )
    resp_cf = OpenAIAdapter(client_factory=lambda *_: client_cf).complete(req, api_key=SYNTH_KEY_A)
    assert resp_cf.finish_reason == 'content_filter'
    assert resp_cf.tool_calls == ()

    # 3. Completed response with empty function_call arguments must NOT silently coerce to {}
    client_empty_args = _FakeOpenAIClient(
        responses_fn=lambda _payload: {
            'status': 'completed',
            'output': [
                {
                    'type': 'function_call',
                    'call_id': 'call_empty',
                    'name': 'search_library',
                    'arguments': '',
                    'status': 'completed',
                }
            ],
        }
    )
    with pytest.raises(ProviderResponseError, match='incomplete or empty arguments'):
        OpenAIAdapter(client_factory=lambda *_: client_empty_args).complete(req, api_key=SYNTH_KEY_A)

    # 4. Refusal content part surfaces explicitly on plain AND structured_output requests
    schema = StructuredOutputSchema(
        name='note',
        schema={'type': 'object', 'properties': {'answer': {'type': 'string'}}, 'required': ['answer']},
    )
    req_structured = CompletionRequest(
        model='gpt-6.2-sol',
        messages=(ChatMessage(role='user', content='hi'),),
        structured_output=schema,
    )
    client_refusal = _FakeOpenAIClient(
        responses_fn=lambda _payload: {
            'status': 'completed',
            'output': [
                {
                    'type': 'message',
                    'content': [{'type': 'refusal', 'refusal': 'I cannot comply with that request.'}],
                }
            ],
            'usage': {'input_tokens': 20, 'output_tokens': 8, 'total_tokens': 28},
        }
    )
    resp_refusal = OpenAIAdapter(client_factory=lambda *_: client_refusal).complete(
        req_structured, api_key=SYNTH_KEY_A
    )
    assert resp_refusal.finish_reason == 'refusal'
    assert resp_refusal.refusal == 'I cannot comply with that request.'
    assert resp_refusal.structured_data is None


def test_openai_adapter_distinguishes_pre_connect_and_post_send_uncertain_cost():
    req = CompletionRequest(model='gpt-6.2-sol', messages=(ChatMessage(role='user', content='hi'),))
    http_req = httpx.Request('POST', 'https://api.openai.com/v1/responses')

    def _chained(wrapper: Exception, cause: Exception) -> Exception:
        wrapper.__cause__ = cause
        return wrapper

    cases = [
        # Pre-connect failures: guaranteed never transmitted -> uncertain_cost=False
        (_chained(openai.APIConnectionError(request=http_req), httpx.ConnectError('refused')), ProviderNetworkError, False),
        (_chained(openai.APITimeoutError(request=http_req), httpx.ConnectTimeout('connect timeout')), ProviderTimeoutError, False),
        # Post-send or ambiguous failures during billable complete() -> uncertain_cost=True
        (_chained(openai.APIConnectionError(request=http_req), httpx.ReadError('connection dropped')), ProviderNetworkError, True),
        (httpx.RemoteProtocolError('peer closed connection mid-response'), ProviderNetworkError, True),
        (openai.APIConnectionError(request=http_req), ProviderNetworkError, True),
        (_chained(openai.APITimeoutError(request=http_req), httpx.ReadTimeout('read timeout')), ProviderTimeoutError, True),
    ]
    for sdk_exc, expected_cls, expected_uncertain in cases:
        def _raise(_payload, exc=sdk_exc):
            raise exc

        client = _FakeOpenAIClient(responses_fn=_raise)
        adapter = OpenAIAdapter(client_factory=lambda *_, c=client: c)
        with pytest.raises(expected_cls) as caught:
            adapter.complete(req, api_key=SYNTH_KEY_A)
        assert caught.value.uncertain_cost is expected_uncertain

        # Non-billable test_connection mapping is ALWAYS uncertain_cost=False
        non_billable = adapter._map_exception(sdk_exc, model='gpt-6.2-sol', billable=False)
        assert non_billable.uncertain_cost is False


def test_openai_adapter_retrieve_fallback_preserves_rate_limited_outcome():
    def _rate_limit_retrieve(_model_id):
        raise openai.RateLimitError(
            'Rate limit reached',
            response=_httpx_response(429, headers={'retry-after': '5'}),
            body={'error': {'code': 'rate_limit_exceeded'}},
        )

    client_429 = _FakeOpenAIClient(models_list=['gpt-6.2-astra'], retrieve_fn=_rate_limit_retrieve)
    res = OpenAIAdapter(client_factory=lambda *_: client_429).test_connection(
        api_key=SYNTH_KEY_A, model='gpt-6.2-sol', level='everyday'
    )
    assert res.ok is False
    assert res.outcome == 'rate_limited'
    assert res.billable is False


def test_cli_main_handles_keychain_error_and_exits_nonzero_on_failed_test(tmp_path, monkeypatch, capsys):
    _clear_openai_env(monkeypatch)
    lib_root = tmp_path / 'books'
    lib = Library(lib_root)
    onboarding.initialize(lib, 'UTC')

    # 1. KeychainError on delete-key returns structured JSON error + exit 1 (no traceback)
    broken_kc = MemoryKeychainBackend(fail_on_delete='Keychain locked for deletion.')
    monkeypatch.setattr(sys, 'argv', ['library', '--root', str(lib_root), 'assistant', 'delete-key', '--json'])
    with use_keychain_backend(broken_kc):
        rc = cli.main()
    captured = capsys.readouterr()
    assert rc == 1
    assert captured.out == ''
    err_payload = json.loads(captured.err)
    assert err_payload['code'] == 'keychain_error'
    assert 'Keychain locked for deletion.' in err_payload['error']

    # 2. Failed `assistant test` prints full structured view AND exits 1
    good_kc = MemoryKeychainBackend({'openai': SYNTH_KEY_A})
    bad_fake = FakeAssistantProvider(reject_all_keys=True)
    monkeypatch.setattr(sys, 'argv', ['library', '--root', str(lib_root), 'assistant', 'test', '--json'])
    with use_keychain_backend(good_kc), use_provider_adapter('openai', bad_fake):
        rc_fail = cli.main()
    captured_fail = capsys.readouterr()
    assert rc_fail == 1
    fail_view = json.loads(captured_fail.out)
    assert fail_view['test_result']['ok'] is False
    assert fail_view['test_result']['outcome'] == 'key_rejected'

    # 3. Successful `assistant test` prints full structured view AND exits 0
    ok_fake = FakeAssistantProvider(valid_keys={SYNTH_KEY_A}, available_models={'gpt-6.2-sol'})
    monkeypatch.setattr(sys, 'argv', ['library', '--root', str(lib_root), 'assistant', 'test', '--json'])
    with use_keychain_backend(good_kc), use_provider_adapter('openai', ok_fake):
        rc_ok = cli.main()
    captured_ok = capsys.readouterr()
    assert rc_ok == 0
    ok_view = json.loads(captured_ok.out)
    assert ok_view['test_result']['ok'] is True
    assert ok_view['test_result']['outcome'] == 'ok'


def test_browser_fixture_script_isolates_host_provider_env_vars():
    repo_root = Path(__file__).resolve().parents[1]
    script_code = (
        'import os, sys, json; '
        f'sys.path.insert(0, {str(repo_root / "scripts")!r}); '
        'import test_web_server; '
        'from fastapi.testclient import TestClient; '
        'client = TestClient(test_web_server.app, base_url="http://localhost"); '
        'resp = client.get("/api/ui/settings/ai"); '
        'assert resp.status_code == 200; '
        'data = resp.json()["data"]; '
        'print(json.dumps({"env_key": os.environ.get("OPENAI_API_KEY"), '
        '"env_file": os.environ.get("LIBRARY_OPENAI_ENV"), '
        '"anthropic_key": os.environ.get("ANTHROPIC_API_KEY"), '
        '"gemini_key": os.environ.get("GEMINI_API_KEY"), '
        '"present": data["credential"]["present"], '
        '"raw": resp.text}))'
    )
    env = {
        **dict(subprocess.os.environ),
        'OPENAI_API_KEY': 'synthetic-host-machine-key-9999',
        'LIBRARY_OPENAI_ENV': '/nonexistent/host/openai.env',
        'ANTHROPIC_API_KEY': 'synthetic-host-claude-key-8888',
        'GEMINI_API_KEY': 'synthetic-host-gemini-key-7777',
    }
    proc = subprocess.run(
        [sys.executable, '-c', script_code],
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    assert payload['env_key'] is None
    assert payload['env_file'] is None
    assert payload['anthropic_key'] is None
    assert payload['gemini_key'] is None
    assert payload['present'] is False
    assert '9999' not in payload['raw']
    assert '8888' not in payload['raw']
    assert '7777' not in payload['raw']


def test_openai_adapter_response_errors_preserve_usage_and_uncertain_cost():
    req_plain = CompletionRequest(model='gpt-6.2-sol', messages=(ChatMessage(role='user', content='hi'),))
    schema = StructuredOutputSchema(
        name='note',
        schema={'type': 'object', 'properties': {'answer': {'type': 'string'}}, 'required': ['answer']},
    )
    req_structured = CompletionRequest(
        model='gpt-6.2-sol',
        messages=(ChatMessage(role='user', content='hi'),),
        structured_output=schema,
    )

    # 1. Invalid tool-call JSON with complete usage -> attaches usage, uncertain_cost=False
    client_bad_tool_usage = _FakeOpenAIClient(
        responses_fn=lambda _payload: {
            'status': 'completed',
            'output': [
                {
                    'type': 'function_call',
                    'call_id': 'call_bad_1',
                    'name': 'search_library',
                    'arguments': '{invalid json',
                    'status': 'completed',
                }
            ],
            'usage': {'input_tokens': 120, 'output_tokens': 35, 'total_tokens': 155},
        }
    )
    with pytest.raises(ProviderResponseError) as caught_tool_usage:
        OpenAIAdapter(client_factory=lambda *_: client_bad_tool_usage).complete(req_plain, api_key=SYNTH_KEY_A)
    assert caught_tool_usage.value.usage == TokenUsage(
        input_tokens=120, output_tokens=35, total_tokens=155, complete=True
    )
    assert caught_tool_usage.value.uncertain_cost is False

    # 2. Invalid tool-call JSON with missing usage -> incomplete usage, uncertain_cost=True
    client_bad_tool_no_usage = _FakeOpenAIClient(
        responses_fn=lambda _payload: {
            'status': 'completed',
            'output': [
                {
                    'type': 'function_call',
                    'call_id': 'call_bad_2',
                    'name': 'search_library',
                    'arguments': '{invalid json',
                    'status': 'completed',
                }
            ],
        }
    )
    with pytest.raises(ProviderResponseError) as caught_tool_no_usage:
        OpenAIAdapter(client_factory=lambda *_: client_bad_tool_no_usage).complete(req_plain, api_key=SYNTH_KEY_A)
    assert caught_tool_no_usage.value.usage is not None
    assert caught_tool_no_usage.value.usage.complete is False
    assert caught_tool_no_usage.value.uncertain_cost is True

    # 3. Malformed structured output with complete usage -> attaches usage, uncertain_cost=False
    client_bad_struct = _FakeOpenAIClient(
        responses_fn=lambda _payload: {
            'status': 'completed',
            'output': [
                {
                    'type': 'message',
                    'content': [{'type': 'output_text', 'text': 'not valid json'}],
                }
            ],
            'usage': {'input_tokens': 90, 'output_tokens': 14, 'total_tokens': 104},
        }
    )
    with pytest.raises(ProviderResponseError) as caught_struct:
        OpenAIAdapter(client_factory=lambda *_: client_bad_struct).complete(req_structured, api_key=SYNTH_KEY_A)
    assert caught_struct.value.usage == TokenUsage(
        input_tokens=90, output_tokens=14, total_tokens=104, complete=True
    )
    assert caught_struct.value.uncertain_cost is False

    # 4. Empty structured output without usage -> uncertain_cost=True
    client_empty_struct = _FakeOpenAIClient(
        responses_fn=lambda _payload: {
            'status': 'completed',
            'output': [{'type': 'message', 'content': [{'type': 'output_text', 'text': ''}]}],
        }
    )
    with pytest.raises(ProviderResponseError) as caught_empty:
        OpenAIAdapter(client_factory=lambda *_: client_empty_struct).complete(req_structured, api_key=SYNTH_KEY_A)
    assert caught_empty.value.usage is not None
    assert caught_empty.value.usage.complete is False
    assert caught_empty.value.uncertain_cost is True

    # 5. Unreadable non-dict response payload -> usage=None, uncertain_cost=True
    client_unreadable = _FakeOpenAIClient(responses_fn=lambda _payload: 'unexpected-raw-string')
    with pytest.raises(ProviderResponseError) as caught_unreadable:
        OpenAIAdapter(client_factory=lambda *_: client_unreadable).complete(req_plain, api_key=SYNTH_KEY_A)
    assert caught_unreadable.value.usage is None
    assert caught_unreadable.value.uncertain_cost is True
