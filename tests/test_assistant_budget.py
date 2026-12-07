"""Tests for the separate AI assistant monthly budget, meter, raises, and tool-step cap.

All tests use synthetic fixtures and FakeAssistantProvider with zero network calls
and zero access to real books or real credentials.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone as dt_timezone
from decimal import Decimal
import json
import os
import stat
import subprocess
import sys
import threading

from fastapi.testclient import TestClient
import httpx
import pytest

from book_library import cli, onboarding, public_config
from book_library.assistant import (
    ASSISTANT_COSTS_FILENAME,
    DEFAULT_TOOL_STEP_CAP,
    MAX_TOOL_STEP_CAP,
    MIN_TOOL_STEP_CAP,
    AssistantBudget,
    AssistantBudgetConflictError,
    AssistantBudgetExceededError,
    AssistantBudgetRequiredError,
    AssistantDisabledError,
    CatalogModel,
    ChatMessage,
    ClaudeAdapter,
    CompletionRequest,
    CompletionResponse,
    FakeAssistantProvider,
    GeminiAdapter,
    MemoryKeychainBackend,
    OpenAIAdapter,
    ProviderAuthError,
    ProviderContextTooLongError,
    ProviderContinuationItem,
    ProviderError,
    ProviderInfo,
    ProviderModelUnavailableError,
    ProviderNetworkError,
    ProviderRateLimitError,
    ProviderResponseError,
    ProviderTimeoutError,
    TokenUsage,
    ToolCall,
    ToolDefinition,
    ToolStepCap,
    accept_assistant_budget,
    assistant_budget_meter,
    assistant_settings_view,
    calculate_reservation_dollars,
    careful_cost_note_for_provider,
    complete_assistant_request,
    configure_assistant_model,
    configure_tool_step_cap,
    delete_provider_key,
    estimate_input_tokens,
    raise_assistant_monthly_limit,
    resolve_request_pricing,
    run_with_step_cap,
    set_assistant_enabled,
)
from book_library.budget import Budget, PaidRequestsDisabledError, paid_requests_allowed, track_requests
from book_library.service import Library
from book_library.storage import atomic_json
from book_library.web import create_app

SYNTH_KEY = 'synthetic-budget-test-key-4321'
LOCAL_BASE = 'http://127.0.0.1:18765'
ORIGIN = {'Origin': LOCAL_BASE}


def _clear_provider_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        'OPENAI_API_KEY',
        'LIBRARY_OPENAI_ENV',
        'ANTHROPIC_API_KEY',
        'LIBRARY_ANTHROPIC_ENV',
        'GEMINI_API_KEY',
        'LIBRARY_GEMINI_ENV',
    ):
        monkeypatch.delenv(var, raising=False)


def _fresh_enabled_library(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    timezone: str = 'America/Chicago',
    accept_budget: bool = True,
    monthly_usd: str = '10',
):
    _clear_provider_env(monkeypatch)
    lib = Library(tmp_path / 'books')
    onboarding.initialize(lib, timezone)
    kc = MemoryKeychainBackend({'openai': SYNTH_KEY})
    fake = FakeAssistantProvider(valid_keys={SYNTH_KEY})
    set_assistant_enabled(lib, True, consent_evidence='Synthetic owner opt-in', keychain=kc)
    if accept_budget:
        accept_assistant_budget(
            lib,
            monthly_usd=monthly_usd,
            timezone=timezone,
            approval_evidence='Synthetic owner accepted assistant monthly budget',
        )
    return lib, kc, fake


def _csrf_headers(client: TestClient) -> dict[str, str]:
    boot = client.get('/api/ui/bootstrap')
    assert boot.status_code == 200
    token = boot.json()['csrf']
    return {**ORIGIN, 'X-CSRF-Token': token}


def test_separate_storage_and_consent_from_semantic_review_budget(tmp_path, monkeypatch):
    _clear_provider_env(monkeypatch)
    lib = Library(tmp_path / 'books')
    onboarding.initialize(lib, 'America/Chicago')
    kc = MemoryKeychainBackend({'openai': SYNTH_KEY})
    fake = FakeAssistantProvider(valid_keys={SYNTH_KEY})
    set_assistant_enabled(lib, True, consent_evidence='Synthetic opt-in', keychain=kc)

    # Fresh library suggests $10/month and inherits persisted accounting timezone, unaccepted.
    meter = assistant_budget_meter(lib)
    assert meter['accepted'] is False
    assert meter['suggested_monthly_usd'] == '10'
    assert meter['timezone'] == 'America/Chicago'
    assert meter['timezone_inherited'] is True
    assert meter['summary_text'] == 'AI assistant budget not yet accepted (suggested $10 per month)'

    # Accepting semantic/review budget NEVER accepts the separate assistant budget.
    public_config.accept_budget(
        lib,
        initial_usd='15',
        monthly_usd='20',
        timezone='Europe/London',
        approval_evidence='Semantic/review budget accepted',
    )
    meter_after_semantic = assistant_budget_meter(lib)
    assert meter_after_semantic['accepted'] is False
    assert meter_after_semantic['timezone'] == 'Europe/London'
    assert meter_after_semantic['timezone_inherited'] is True

    req = CompletionRequest(model='gpt-6.2-sol', messages=(ChatMessage(role='user', content='Hello'),))
    with pytest.raises(AssistantBudgetRequiredError):
        complete_assistant_request(lib, req, keychain=kc, adapter=fake)
    assert fake.calls == []
    assert not (lib.state / ASSISTANT_COSTS_FILENAME).exists()

    # Now explicitly accept the separate assistant budget on a fresh library and prove reverse isolation.
    lib2 = Library(tmp_path / 'books2')
    onboarding.initialize(lib2, 'UTC')
    set_assistant_enabled(lib2, True, consent_evidence='Synthetic opt-in', keychain=kc)
    accept_assistant_budget(lib2, monthly_usd='10', timezone='America/Chicago')
    assert public_config.settings_status(lib2)['budget_accepted'] is False
    assert public_config.settings_status(lib2)['assistant']['budget']['accepted'] is True

    complete_assistant_request(lib2, req, keychain=kc, adapter=fake)
    assert len(fake.calls) == 1
    ledger_path = lib2.state / ASSISTANT_COSTS_FILENAME
    assert ledger_path.exists()
    assert stat.S_IMODE(ledger_path.stat().st_mode) == 0o600
    # Semantic/review ledger stays untouched.
    assert not (lib2.state / 'costs.jsonl').exists()
    assert Budget(lib2.state).report()['requests'] == 0

    # Spending in semantic/review budget NEVER affects assistant budget.
    public_config.accept_budget(lib2, monthly_usd='25', timezone='UTC')
    sem_res = Budget(lib2.state).reserve(10_000_000, scope='monthly')
    Budget(lib2.state).settle(sem_res, 10_000_000)
    assert Budget(lib2.state).report()['spent_or_reserved']['monthly'] == pytest.approx(1.3)
    assert assistant_budget_meter(lib2)['requests'] == 1

    # Legacy semantic/review authorization never auto-accepts assistant budget.
    lib3 = Library(tmp_path / 'legacy_books')
    lib3.state.mkdir(parents=True, exist_ok=True)
    atomic_json(lib3.state / 'config.json', {'semantic': {'enabled': True, 'full_build_approved': True, 'engine': 'openai'}})
    legacy_meter = assistant_budget_meter(lib3)
    assert legacy_meter['accepted'] is False
    assert legacy_meter['timezone'] == 'America/Chicago'


def test_curated_reservation_settlement_cached_tokens_and_careful_switch(tmp_path, monkeypatch):
    lib, kc, fake = _fresh_enabled_library(tmp_path, monkeypatch, monthly_usd='10')

    # Everyday: $2.00 / 1M input, $10.00 / 1M output, $0.10 / 1M cached input
    req = CompletionRequest(
        model='gpt-6.2-sol',
        system_prompt='You are a careful research assistant.',
        messages=(ChatMessage(role='user', content='Compare Augustine and Aquinas on grace.'),),
        tools=(
            ToolDefinition(
                name='search_library',
                description='Search indexed passages',
                parameters={'type': 'object', 'properties': {'query': {'type': 'string'}}},
            ),
        ),
        max_output_tokens=4096,
    )
    est_tokens = estimate_input_tokens(req)
    cfg = public_config.read_settings(lib.state)['assistant']
    pricing = resolve_request_pricing(cfg, {}, req)
    calc_tokens, expected_reserve = calculate_reservation_dollars(pricing, req)
    assert calc_tokens == est_tokens
    assert expected_reserve == (
        Decimal(est_tokens) * Decimal('2.00') + Decimal(4096) * Decimal('10.00')
    ) / Decimal(1_000_000)

    # Fake provider reports exact usage with cached input tokens
    fake.queue_response(
        CompletionResponse(
            provider='openai',
            model='gpt-6.2-sol',
            requested_model='gpt-6.2-sol',
            text='Synthetic settled answer.',
            usage=TokenUsage(
                input_tokens=1000,
                output_tokens=500,
                total_tokens=1500,
                cached_input_tokens=400,
                complete=True,
            ),
        )
    )
    events_seen: list[dict] = []
    with track_requests() as paid_counter:
        resp = complete_assistant_request(
            lib,
            req,
            keychain=kc,
            adapter=fake,
            on_budget_event=events_seen.append,
        )
    assert resp.text == 'Synthetic settled answer.'
    assert paid_counter['requests'] == 1
    assert [e['event'] for e in events_seen] == ['reserved', 'settled']
    assert Decimal(events_seen[0]['reservation']['reserved_dollars']) == expected_reserve

    # Expected actual: (600 * 2.00 + 400 * 0.10 + 500 * 10.00) / 1_000_000 = $0.00624
    expected_everyday = (
        Decimal(600) * Decimal('2.00')
        + Decimal(400) * Decimal('0.10')
        + Decimal(500) * Decimal('10.00')
    ) / Decimal(1_000_000)
    assert Decimal(events_seen[1]['settlement']['dollars']) == expected_everyday
    assert events_seen[1]['settlement']['cost_basis'] == 'actual'
    assert events_seen[1]['settlement']['uncertain'] is False
    assert events_seen[1]['settlement']['estimated'] is False

    # Switching a request to Careful (gpt-6.2-astra: $8/$40, long-context >272k 2x/1.5x)
    careful_req = CompletionRequest(
        model='gpt-6.2-astra',
        messages=(ChatMessage(role='user', content='Proofread chapter draft.'),),
        max_output_tokens=2000,
    )
    fake.queue_response(
        CompletionResponse(
            provider='openai',
            model='gpt-6.2-astra',
            requested_model='gpt-6.2-astra',
            text='Synthetic careful review.',
            usage=TokenUsage(
                input_tokens=300_000,
                output_tokens=1_000,
                total_tokens=301_000,
                cached_input_tokens=0,
                complete=True,
            ),
        )
    )
    complete_assistant_request(lib, careful_req, keychain=kc, adapter=fake)
    # Long context (>272k): input 2x ($16/1M) + output 1.5x ($60/1M) => $4.80 + $0.06 = $4.86
    expected_careful = (
        Decimal(300_000) * Decimal('8.00') * Decimal('2')
        + Decimal(1_000) * Decimal('40.00') * Decimal('1.5')
    ) / Decimal(1_000_000)
    meter = assistant_budget_meter(lib)
    assert Decimal(meter['spent_or_reserved_usd']) == expected_everyday + expected_careful
    assert meter['requests'] == 2
    assert meter['actual_tokens'] == 302_500
    assert meter['uncertain_reservations'] == 0

    # Unconfigured model ID fails closed BEFORE calling provider.
    unknown_req = CompletionRequest(
        model='unapproved-random-model',
        messages=(ChatMessage(role='user', content='Test'),),
    )
    with pytest.raises(ValueError, match='not in the curated'):
        complete_assistant_request(lib, unknown_req, keychain=kc, adapter=fake)
    assert len(fake.calls) == 2


def test_custom_model_entered_prices_and_conservative_flat_hold(tmp_path, monkeypatch):
    lib, kc, fake = _fresh_enabled_library(tmp_path, monkeypatch, monthly_usd='10')
    fake.available_models = {'gpt-6.2-sol', 'gpt-6.2-astra', 'custom-fast-1', 'custom-unpriced-1'}

    # 1. Custom model with entered input/output prices settles to provider usage.
    configure_assistant_model(
        lib,
        use_custom_model=True,
        custom_model_id='custom-fast-1',
        custom_pricing_mode='per_million',
        custom_input_usd_per_million='1.00',
        custom_output_usd_per_million='4.00',
        keychain=kc,
    )
    req1 = CompletionRequest(
        model='custom-fast-1',
        messages=(ChatMessage(role='user', content='Short note'),),
        max_output_tokens=1000,
    )
    fake.queue_response(
        CompletionResponse(
            provider='openai',
            model='custom-fast-1',
            requested_model='custom-fast-1',
            text='Custom priced answer.',
            usage=TokenUsage(input_tokens=500_000, output_tokens=100_000, total_tokens=600_000, complete=True),
        )
    )
    complete_assistant_request(lib, req1, keychain=kc, adapter=fake)
    # Actual: 0.50 + 0.40 = $0.90
    meter = assistant_budget_meter(lib)
    assert Decimal(meter['spent_or_reserved_usd']) == Decimal('0.90')
    assert meter['estimated_holds'] == 0
    assert meter['uncertain_reservations'] == 0

    # 2. Custom model using conservative flat hold ($0.50) retains flat hold as labeled estimate.
    configure_assistant_model(
        lib,
        use_custom_model=True,
        custom_model_id='custom-unpriced-1',
        custom_pricing_mode='conservative_hold',
        accept_conservative_hold=True,
        keychain=kc,
    )
    req2 = CompletionRequest(
        model='custom-unpriced-1',
        messages=(ChatMessage(role='user', content='Another question'),),
        max_output_tokens=100,
    )
    events: list[dict] = []
    complete_assistant_request(lib, req2, keychain=kc, adapter=fake, on_budget_event=events.append)
    assert events[-1]['settlement']['cost_basis'] == 'estimated_hold'
    assert events[-1]['settlement']['estimated'] is True
    assert events[-1]['settlement']['uncertain'] is False
    assert Decimal(events[-1]['settlement']['dollars']) == Decimal('0.50')

    meter2 = assistant_budget_meter(lib)
    assert Decimal(meter2['spent_or_reserved_usd']) == Decimal('1.40')
    assert meter2['estimated_holds'] == 1
    assert meter2['uncertain_reservations'] == 0
    assert meter2['summary_text'] == 'AI assistant this month: $1.40 of $10'


def test_timeout_ambiguous_errors_and_incomplete_usage_retain_holds_while_rejections_release(
    tmp_path, monkeypatch
):
    lib, kc, fake = _fresh_enabled_library(tmp_path, monkeypatch, monthly_usd='10')
    fake.available_models = {'custom-flat'}
    configure_assistant_model(
        lib,
        use_custom_model=True,
        custom_model_id='custom-flat',
        custom_pricing_mode='conservative_hold',
        accept_conservative_hold=True,
        keychain=kc,
    )
    req = CompletionRequest(
        model='custom-flat',
        messages=(ChatMessage(role='user', content='Question'),),
        max_output_tokens=500,
    )

    # 1. Timeout (uncertain_cost=True) retains $0.50 hold and survives restart
    fake.queue_response(ProviderTimeoutError('Timed out waiting for response.', provider='openai', model='custom-flat'))
    with pytest.raises(ProviderTimeoutError):
        complete_assistant_request(lib, req, keychain=kc, adapter=fake)
    restarted_meter = AssistantBudget(lib.state).meter()
    assert Decimal(restarted_meter['spent_or_reserved_usd']) == Decimal('0.50')
    assert restarted_meter['uncertain_reservations'] == 1

    # 2. Ambiguous network error (uncertain_cost=True) retains $0.50 hold
    fake.queue_response(
        ProviderNetworkError('Connection dropped mid-stream.', provider='openai', model='custom-flat', uncertain_cost=True)
    )
    with pytest.raises(ProviderNetworkError):
        complete_assistant_request(lib, req, keychain=kc, adapter=fake)
    assert Decimal(AssistantBudget(lib.state).meter()['spent_or_reserved_usd']) == Decimal('1.00')
    assert AssistantBudget(lib.state).meter()['uncertain_reservations'] == 2

    # 3. Malformed provider response (response already received) retains $0.50 hold
    fake.queue_response(
        ProviderResponseError('Malformed JSON payload.', provider='openai', model='custom-flat')
    )
    with pytest.raises(ProviderResponseError):
        complete_assistant_request(lib, req, keychain=kc, adapter=fake)
    assert Decimal(AssistantBudget(lib.state).meter()['spent_or_reserved_usd']) == Decimal('1.50')
    assert AssistantBudget(lib.state).meter()['uncertain_reservations'] == 3

    # 4. 5xx ProviderError retains $0.50 hold
    fake.queue_response(ProviderError('Server error.', provider='openai', model='custom-flat', http_status=502))
    with pytest.raises(ProviderError):
        complete_assistant_request(lib, req, keychain=kc, adapter=fake)
    assert Decimal(AssistantBudget(lib.state).meter()['spent_or_reserved_usd']) == Decimal('2.00')
    assert AssistantBudget(lib.state).meter()['uncertain_reservations'] == 4

    # 5. Confirmed non-billed rejections release reservation cleanly ($0)
    for exc in (
        ProviderAuthError('Bad key', provider='openai', model='custom-flat', http_status=401),
        ProviderRateLimitError('Rate limited', provider='openai', model='custom-flat', http_status=429),
        ProviderModelUnavailableError('Model missing', provider='openai', model='custom-flat', http_status=404),
        ProviderContextTooLongError('Too long', provider='openai', model='custom-flat', http_status=400),
        ProviderNetworkError('Pre-connect DNS error', provider='openai', model='custom-flat', uncertain_cost=False),
    ):
        fake.queue_response(exc)
        with pytest.raises(type(exc)):
            complete_assistant_request(lib, req, keychain=kc, adapter=fake)
    assert Decimal(AssistantBudget(lib.state).meter()['spent_or_reserved_usd']) == Decimal('2.00')
    assert AssistantBudget(lib.state).meter()['uncertain_reservations'] == 4

    # 6. Incomplete usage on a curated model retains full conservative reservation as uncertain
    configure_assistant_model(lib, default_level='everyday', use_custom_model=False, keychain=kc)
    curated_req = CompletionRequest(
        model='gpt-6.2-sol',
        messages=(ChatMessage(role='user', content='Incomplete usage test'),),
        max_output_tokens=1000,
    )
    cfg = public_config.read_settings(lib.state)['assistant']
    pricing = resolve_request_pricing(cfg, {}, curated_req)
    _, curated_reserve = calculate_reservation_dollars(pricing, curated_req)
    fake.queue_response(
        CompletionResponse(
            provider='openai',
            model='gpt-6.2-sol',
            requested_model='gpt-6.2-sol',
            text='Partial reply',
            usage=TokenUsage(input_tokens=10, output_tokens=5, total_tokens=15, complete=False),
        )
    )
    complete_assistant_request(lib, curated_req, keychain=kc, adapter=fake)
    after_incomplete = AssistantBudget(lib.state).meter()
    assert Decimal(after_incomplete['spent_or_reserved_usd']) == Decimal('2.00') + curated_reserve
    assert after_incomplete['uncertain_reservations'] == 5

    # 7. ProviderResponseError carrying complete token usage settles cleanly to actual usage (not uncertain)
    fake.queue_response(
        ProviderResponseError(
            'Malformed structured output JSON.',
            provider='openai',
            model='gpt-6.2-sol',
            usage=TokenUsage(input_tokens=1000, output_tokens=200, total_tokens=1200, complete=True),
        )
    )
    with pytest.raises(ProviderResponseError):
        complete_assistant_request(lib, curated_req, keychain=kc, adapter=fake)
    # Actual usage cost: (1000 * 2.00 + 200 * 10.00) / 1_000_000 = $0.004
    expected_parse_err_cost = Decimal('0.004')
    after_settled_parse_err = AssistantBudget(lib.state).meter()
    assert (
        Decimal(after_settled_parse_err['spent_or_reserved_usd'])
        == Decimal('2.00') + curated_reserve + expected_parse_err_cost
    )
    assert after_settled_parse_err['uncertain_reservations'] == 5


def test_no_replayed_charges_idempotent_settlement_and_torn_tail_recovery(tmp_path, monkeypatch):
    lib, kc, _fake = _fresh_enabled_library(tmp_path, monkeypatch, monthly_usd='10')
    budget = AssistantBudget(lib.state)
    cfg = public_config.read_settings(lib.state)['assistant']
    req = CompletionRequest(
        model='gpt-6.2-sol',
        messages=(ChatMessage(role='user', content='Idempotency check'),),
        max_output_tokens=1000,
    )

    reservation, pricing = budget.reserve(cfg, {}, req, request_id='asst_req_fixed_1')
    # Replaying the same request_id must be rejected (no duplicate reservation).
    with pytest.raises(ValueError, match='already been reserved'):
        budget.reserve(cfg, {}, req, request_id='asst_req_fixed_1')

    usage = TokenUsage(input_tokens=100, output_tokens=50, total_tokens=150, complete=True)
    first_settlement = budget.settle(reservation, pricing, usage)
    second_settlement = budget.settle(reservation, pricing, usage)
    assert second_settlement == first_settlement

    # Conflicting settlement is rejected.
    with pytest.raises(ValueError, match='Conflicting settlement'):
        budget.settle(
            reservation,
            pricing,
            TokenUsage(input_tokens=100, output_tokens=99, total_tokens=199, complete=True),
        )

    # Simulate a torn trailing line from an interrupted append; next reservation recovers cleanly.
    with (lib.state / ASSISTANT_COSTS_FILENAME).open('ab') as fh:
        fh.write(b'{"kind":"reserve","request_id":"truncated')
    res2, pricing2 = budget.reserve(cfg, {}, req, request_id='asst_req_fixed_2')
    budget.settle(res2, pricing2, usage)
    meter = AssistantBudget(lib.state).meter()
    assert meter['requests'] == 2
    assert Decimal(meter['spent_or_reserved_usd']) == first_settlement.dollars * 2


def test_month_rollover_in_persisted_accounting_timezone(tmp_path, monkeypatch):
    lib, kc, _fake = _fresh_enabled_library(
        tmp_path, monkeypatch, timezone='America/Chicago', monthly_usd='10'
    )
    # 2026-12-31 23:30 CST == 2027-01-01 05:30 UTC (already Jan 2027 in UTC, still Dec 2026 in Chicago!)
    clock = [datetime(2027, 1, 1, 5, 30, 0, tzinfo=dt_timezone.utc)]
    budget = AssistantBudget(lib.state, now_fn=lambda: clock[0])

    assert budget.current_period() == '2026-12'
    assert budget.meter()['period'] == '2026-12'
    assert budget.meter()['resets_at'].startswith('2027-01-01T00:00:00')

    configure_assistant_model(
        lib,
        use_custom_model=True,
        custom_model_id='custom-rollover',
        custom_pricing_mode='conservative_hold',
        accept_conservative_hold=True,
        keychain=kc,
    )
    cfg = public_config.read_settings(lib.state)['assistant']
    req = CompletionRequest(
        model='custom-rollover',
        messages=(ChatMessage(role='user', content='Late December question'),),
        max_output_tokens=100,
    )
    dec_res, dec_pricing = budget.reserve(cfg, {}, req)
    assert dec_res.period == '2026-12'

    # Raise December's limit by $5 -> effective $15 for 2026-12
    budget.raise_monthly_limit('5', reason='Busy finals week')
    assert budget.meter()['effective_limit_usd'] == '15'
    assert Decimal(budget.meter()['spent_or_reserved_usd']) == Decimal('0.50')

    # Advance 40 minutes: 2027-01-01 00:10 CST == 2027-01-01 06:10 UTC -> rolls over to 2027-01!
    clock[0] = datetime(2027, 1, 1, 6, 10, 0, tzinfo=dt_timezone.utc)
    jan_meter = budget.meter()
    assert jan_meter['period'] == '2027-01'
    assert Decimal(jan_meter['spent_or_reserved_usd']) == Decimal('0')
    # Effective limit returns cleanly to ongoing base $10 (December's one-month raise does not leak).
    assert jan_meter['effective_limit_usd'] == '10'
    assert jan_meter['raises'] == []

    # Delayed settlement of December's reservation still belongs to 2026-12, never 2027-01.
    settled = budget.settle(dec_res, dec_pricing, TokenUsage(input_tokens=10, output_tokens=5, total_tokens=15))
    assert settled.period == '2026-12'
    assert Decimal(budget.spent_or_reserved('2027-01')) == Decimal('0')
    assert Decimal(budget.spent_or_reserved('2026-12')) == Decimal('0.50')


def test_refusal_before_sending_at_limit_and_recorded_raises(tmp_path, monkeypatch):
    lib, kc, fake = _fresh_enabled_library(tmp_path, monkeypatch, monthly_usd='1')
    fake.available_models = {'custom-half-dollar'}
    configure_assistant_model(
        lib,
        use_custom_model=True,
        custom_model_id='custom-half-dollar',
        custom_pricing_mode='conservative_hold',
        accept_conservative_hold=True,
        keychain=kc,
    )
    req = CompletionRequest(
        model='custom-half-dollar',
        messages=(ChatMessage(role='user', content='Question'),),
        max_output_tokens=100,
    )

    complete_assistant_request(lib, req, keychain=kc, adapter=fake)
    complete_assistant_request(lib, req, keychain=kc, adapter=fake)
    assert len(fake.calls) == 2

    meter_at_limit = assistant_budget_meter(lib)
    assert meter_at_limit['summary_text'] == 'AI assistant this month: $1.00 of $1'
    assert meter_at_limit['threshold_level'] == 'limit_100'
    assert meter_at_limit['at_limit'] is True
    assert meter_at_limit['can_spend'] is False

    # 3rd request is refused BEFORE sending, with plain explanation & raise option.
    with pytest.raises(AssistantBudgetExceededError) as exc_info:
        complete_assistant_request(lib, req, keychain=kc, adapter=fake)
    assert len(fake.calls) == 2  # ZERO provider calls made on refusal!
    err = exc_info.value
    assert 'Nothing was sent' in str(err)
    assert "raise this month's limit" in str(err)
    payload = err.to_error_payload()
    assert payload['code'] == 'assistant_budget_exceeded'
    assert payload['budget']['limit_usd'] == '1'
    assert Decimal(payload['budget']['remaining_usd']) == Decimal('0')
    assert payload['budget']['suggested_raise_usd'] == '5'

    # Nothing raises automatically — retrying still refuses.
    with pytest.raises(AssistantBudgetExceededError):
        complete_assistant_request(lib, req, keychain=kc, adapter=fake)
    assert len(fake.calls) == 2

    # Explicit raise records timestamp + amount + previous/new limit; idempotent on same request_id.
    rec1, raised_meter = raise_assistant_monthly_limit(
        lib,
        amount_usd='5',
        reason='Finish seminar draft',
        request_id='raise_req_1',
    )
    rec2, _ = raise_assistant_monthly_limit(
        lib,
        amount_usd='5',
        reason='Finish seminar draft',
        request_id='raise_req_1',
    )
    assert rec1 == rec2
    assert rec1.amount_usd == '5'
    assert rec1.previous_limit_usd == '1'
    assert rec1.new_limit_usd == '6'
    assert rec1.created_at
    assert raised_meter['effective_limit_usd'] == '6'
    assert raised_meter['summary_text'] == 'AI assistant this month: $1.00 of $6'
    assert raised_meter['at_limit'] is False
    assert len(raised_meter['raises']) == 1

    # Conflicting request_id is rejected.
    with pytest.raises(ValueError, match='Conflicting budget raise'):
        raise_assistant_monthly_limit(lib, amount_usd='10', request_id='raise_req_1')

    # Subsequent request now succeeds!
    complete_assistant_request(lib, req, keychain=kc, adapter=fake)
    assert len(fake.calls) == 3
    assert assistant_budget_meter(lib)['summary_text'] == 'AI assistant this month: $1.50 of $6'


def test_meter_thresholds_rounding_boundaries_and_announcement_keys(tmp_path, monkeypatch):
    lib, kc, _fake = _fresh_enabled_library(tmp_path, monkeypatch, monthly_usd='10')
    configure_assistant_model(
        lib,
        use_custom_model=True,
        custom_model_id='custom-exact',
        custom_pricing_mode='per_million',
        custom_input_usd_per_million='1000.00',
        custom_output_usd_per_million='1000.00',
        keychain=kc,
    )
    cfg = public_config.read_settings(lib.state)['assistant']
    clock = datetime(2026, 12, 15, 12, 0, tzinfo=dt_timezone.utc)
    budget = AssistantBudget(lib.state, now_fn=lambda: clock)

    def _spend(tokens: int) -> dict:
        req = CompletionRequest(
            model='custom-exact',
            messages=(ChatMessage(role='user', content='x'),),
            max_output_tokens=1,
        )
        res, pricing = budget.reserve(cfg, {}, req)
        budget.settle(res, pricing, TokenUsage(input_tokens=tokens, output_tokens=0, total_tokens=tokens))
        return budget.meter()

    # $1.24 of $10 -> exact ticket wording, normal threshold, no announcement
    m1 = _spend(1240)
    assert m1['summary_text'] == 'AI assistant this month: $1.24 of $10'
    assert m1['threshold_level'] == 'normal'
    assert m1['announcement_text'] is None
    assert m1['announcement_key'] is None

    # $7.999 of $10 -> still strictly below 80%: percent floored to 79.9, no 80% announcement yet
    m_just_under_80 = _spend(6759)  # total 7999 tokens == $7.999
    assert m_just_under_80['threshold_level'] == 'normal'
    assert m_just_under_80['percent_used'] == 79.9
    assert m_just_under_80['announcement_key'] is None

    # $8.000 of $10 -> crosses 80%
    m_80 = _spend(1)
    assert m_80['threshold_level'] == 'warning_80'
    assert m_80['percent_used'] == 80.0
    assert m_80['announcement_key'] == '2026-12:10:warning_80'
    assert '80%' in (m_80['announcement_text'] or '')

    # $9.999 of $10 -> still < 100%, display MUST NOT round up to $10.00 of $10
    m_just_under_100 = _spend(1999)
    assert m_just_under_100['threshold_level'] == 'warning_80'
    assert m_just_under_100['at_limit'] is False
    assert m_just_under_100['spent_display'] == '$9.99'
    assert m_just_under_100['summary_text'] == 'AI assistant this month: $9.99 of $10'
    assert m_just_under_100['percent_used'] == 99.9
    # Same announcement_key as at $8.00 -> UI never repeats announcement
    assert m_just_under_100['announcement_key'] == '2026-12:10:warning_80'

    # Switch to Everyday ($2/$10) so a tiny reservation fits inside the remaining $0.001, then settle to exact $10.000
    configure_assistant_model(lib, default_level='everyday', use_custom_model=False, keychain=kc)
    cfg_everyday = public_config.read_settings(lib.state)['assistant']
    tiny_req = CompletionRequest(
        model='gpt-6.2-sol',
        messages=(ChatMessage(role='user', content='x'),),
        max_output_tokens=10,
    )
    res_final, pricing_final = budget.reserve(cfg_everyday, {}, tiny_req)
    budget.settle(res_final, pricing_final, TokenUsage(input_tokens=500, output_tokens=0, total_tokens=500))
    m_100 = budget.meter()
    assert m_100['threshold_level'] == 'limit_100'
    assert m_100['at_limit'] is True
    assert m_100['summary_text'] == 'AI assistant this month: $10.00 of $10'
    assert m_100['announcement_key'] == '2026-12:10:limit_100'
    assert 'limit reached' in (m_100['announcement_text'] or '').lower()


def test_careful_relative_cost_note_derived_from_curated_prices():
    # OpenAI curated catalog: Everyday $2/$10, Careful $8/$40 -> 4x
    assert careful_cost_note_for_provider('openai') == 'about 4× the cost per message'

    # Synthetic provider with non-integer average ratio: $1/$4 vs $3/$15 -> (3 + 3.75)/2 = 3.375 -> 3.4x
    everyday = CatalogModel(
        level='everyday',
        label='Everyday',
        description='Fast',
        model_id='synth-fast',
        display_name='Synth Fast',
        input_usd_per_million=Decimal('1.00'),
        output_usd_per_million=Decimal('4.00'),
        cached_input_usd_per_million=None,
        long_context_threshold_tokens=None,
        long_context_input_multiplier=Decimal('1'),
        long_context_output_multiplier=Decimal('1'),
        context_window_tokens=128_000,
        default_max_output_tokens=4096,
        max_output_tokens=16_384,
        tool_support_confirmed=True,
        structured_output_confirmed=True,
        price_check_date='2026-12-06',
    )
    careful = CatalogModel(
        level='careful',
        label='Careful',
        description='Strong',
        model_id='synth-strong',
        display_name='Synth Strong',
        input_usd_per_million=Decimal('3.00'),
        output_usd_per_million=Decimal('15.00'),
        cached_input_usd_per_million=None,
        long_context_threshold_tokens=None,
        long_context_input_multiplier=Decimal('1'),
        long_context_output_multiplier=Decimal('1'),
        context_window_tokens=128_000,
        default_max_output_tokens=8192,
        max_output_tokens=32_768,
        tool_support_confirmed=True,
        structured_output_confirmed=True,
        price_check_date='2026-12-06',
    )
    synthetic_provider = ProviderInfo(
        id='synth',
        display_name='Synth',
        api_base_url='https://example.invalid/v1',
        data_use_terms_url='https://example.invalid/terms',
        pricing_url='https://example.invalid/pricing',
        free_tier_training_warning='Warning.',
        billing_note='Note.',
        env_var='SYNTH_API_KEY',
        env_file_var=None,
        config_env_file_key=None,
        levels={'everyday': everyday, 'careful': careful},
    )
    assert careful_cost_note_for_provider(synthetic_provider) == 'about 3.4× the cost per message'
    assert synthetic_provider.to_public_dict()['careful_cost_note'] == 'about 3.4× the cost per message'


def test_tool_step_cap_defaults_bounds_ask_to_continue_and_serialization(tmp_path):
    lib = Library(tmp_path / 'books')
    onboarding.initialize(lib, 'UTC')

    default_cap = ToolStepCap.for_library(lib)
    assert default_cap.step_limit == DEFAULT_TOOL_STEP_CAP == 8

    # Bounds validation
    for invalid in (0, -1, MAX_TOOL_STEP_CAP + 1, True, False, '8', 3.5, None):
        with pytest.raises(ValueError):
            ToolStepCap(max_steps=invalid)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            configure_tool_step_cap(lib, invalid)  # type: ignore[arg-type]

    # Persist custom cap within safe bounds without accepting budget
    meter = configure_tool_step_cap(lib, 3)
    assert meter['tool_step_cap'] == 3
    assert meter['accepted'] is False

    cap = ToolStepCap.for_library(lib)
    assert cap.step_limit == 3

    # Steps 1..3 allowed; step 4 returns typed ask_to_continue without incrementing steps_taken
    for idx in range(1, 4):
        d = cap.record_step(f'tool_{idx}', summary=f'Lookup {idx}')
        assert d.allowed is True
        assert d.ask_to_continue is False
        assert d.steps_taken == idx
    stop = cap.record_step('tool_4', summary='Should pause')
    assert stop.status == 'ask_to_continue'
    assert stop.ask_to_continue is True
    assert stop.allowed is False
    assert stop.steps_taken == 3
    assert stop.remaining_steps == 0
    assert stop.can_continue is True
    assert '3 tool steps' in (stop.prompt_message or '')
    assert len(cap.history) == 3

    # Serialization round-trip preserves exact state before user grants continuation
    restored = ToolStepCap.from_dict(cap.to_dict())
    assert restored.check_next_step().ask_to_continue is True
    assert len(restored.history) == 3

    # Grant continuation unlocks another bounded batch (3 more -> ceiling 6)
    resumed = restored.grant_continuation()
    assert resumed.allowed is True
    assert resumed.continuation_round == 1
    assert resumed.active_ceiling == 6

    # run_with_step_cap stops BEFORE calling step_fn for step N+1
    loop_cap = ToolStepCap(max_steps=2, hard_limit=4)
    seen_steps: list[int] = []

    def _step(step_num: int):
        seen_steps.append(step_num)
        return ('continue', f'search_{step_num}', f'Pass {step_num}')

    paused = run_with_step_cap(_step, step_cap=loop_cap)
    assert paused.status == 'ask_to_continue'
    assert paused.ask_to_continue is True
    assert seen_steps == [1, 2]
    assert paused.steps_taken == 2

    # Continue once more and finish on step 4
    loop_cap.grant_continuation()

    def _finish_on_4(step_num: int):
        seen_steps.append(step_num)
        if step_num == 4:
            return ('done', 'final', {'answer': 'Complete'})
        return ('continue', f'search_{step_num}', f'Pass {step_num}')

    finished = run_with_step_cap(_finish_on_4, step_cap=loop_cap)
    assert finished.status == 'completed'
    assert finished.result == {'answer': 'Complete'}
    assert seen_steps == [1, 2, 3, 4]

    # Hard ceiling disables further continuation cleanly
    hard_cap = ToolStepCap(max_steps=MIN_TOOL_STEP_CAP, hard_limit=2)
    hard_cap.record_step('s1')
    hard_cap.grant_continuation(extra_steps=1)
    hard_cap.record_step('s2')
    exhausted = hard_cap.check_next_step()
    assert exhausted.ask_to_continue is True
    assert exhausted.can_continue is False


def test_web_routes_meter_budget_raise_step_cap_and_csrf_non_get_protection(tmp_path, monkeypatch):
    _clear_provider_env(monkeypatch)
    lib = Library(tmp_path / 'books')
    onboarding.initialize(lib, 'America/Chicago')
    lib._assistant_keychain = MemoryKeychainBackend({'openai': SYNTH_KEY})
    lib._assistant_adapters = {'openai': FakeAssistantProvider(valid_keys={SYNTH_KEY})}
    app = create_app(lib, enable_intake_worker=False)

    with TestClient(app, base_url=LOCAL_BASE) as client:
        # 1. Read-only GET /api/assistant/meter works without mutating or creating files
        m_resp = client.get('/api/assistant/meter')
        assert m_resp.status_code == 200
        meter = m_resp.json()
        assert meter['accepted'] is False
        assert meter['suggested_monthly_usd'] == '10'
        assert not (lib.state / ASSISTANT_COSTS_FILENAME).exists()

        # 2. All state-changing / raise routes reject GET (405)
        for path in (
            '/api/assistant/budget/raise',
            '/settings/ai/budget',
            '/settings/ai/budget/raise',
            '/settings/ai/step-cap',
            '/api/ui/settings/ai/budget',
            '/api/ui/settings/ai/budget/raise',
            '/api/ui/settings/ai/step-cap',
        ):
            assert client.get(path).status_code == 405, path

        # 3. Missing Origin/CSRF rejected (403)
        for path in (
            '/api/assistant/budget/raise',
            '/api/ui/settings/ai/budget',
            '/api/ui/settings/ai/budget/raise',
            '/api/ui/settings/ai/step-cap',
        ):
            assert client.post(path, json={'fields': {}}).status_code == 403, path
            assert client.post(path, headers=ORIGIN, json={'fields': {}}).status_code == 403, path

        headers = _csrf_headers(client)

        # 4. Raising before accepting budget fails closed with HTTP 409
        r_unaccepted = client.post(
            '/api/assistant/budget/raise',
            headers=headers,
            json={'fields': {'amount_usd': '5'}},
        )
        assert r_unaccepted.status_code == 409

        # 5. Accept budget via POST /api/ui/settings/ai/budget
        r_accept = client.post(
            '/api/ui/settings/ai/budget',
            headers=headers,
            json={'fields': {'monthly_usd': '10', 'timezone': 'America/Chicago'}},
        )
        assert r_accept.status_code == 200
        page_payload = r_accept.json()
        assert page_payload['page'] == 'ai_settings'
        assert page_payload['data']['budget']['accepted'] is True
        assert page_payload['data']['budget']['summary_text'] == 'AI assistant this month: $0.00 of $10'
        assert page_payload['data']['catalog']['providers']['openai']['careful_cost_note'] == (
            'about 4× the cost per message'
        )

        # 6. Raise this month's limit via POST /api/assistant/budget/raise
        r_raise = client.post(
            '/api/assistant/budget/raise',
            headers=headers,
            json={'fields': {'amount_usd': '5', 'reason': 'Term paper week', 'request_id': 'web_raise_1'}},
        )
        assert r_raise.status_code == 200
        raise_body = r_raise.json()
        assert raise_body['ok'] is True
        assert raise_body['raise_record']['amount_usd'] == '5'
        assert raise_body['raise_record']['previous_limit_usd'] == '10'
        assert raise_body['raise_record']['new_limit_usd'] == '15'
        assert raise_body['meter']['summary_text'] == 'AI assistant this month: $0.00 of $15'

        # Blank explicit amount_usd returns 400 (never silently falls back to $5)
        r_blank = client.post(
            '/api/assistant/budget/raise',
            headers=headers,
            json={'fields': {'amount_usd': ''}},
        )
        assert r_blank.status_code == 400

        # 7. Update tool-step cap via POST /api/ui/settings/ai/step-cap
        r_cap = client.post(
            '/api/ui/settings/ai/step-cap',
            headers=headers,
            json={'fields': {'tool_step_cap': '12'}},
        )
        assert r_cap.status_code == 200
        assert r_cap.json()['data']['budget']['tool_step_cap'] == 12

        # Out-of-bounds step cap returns 400
        r_bad_cap = client.post(
            '/api/ui/settings/ai/step-cap',
            headers=headers,
            json={'fields': {'tool_step_cap': '99'}},
        )
        assert r_bad_cap.status_code == 400


def test_cli_assistant_meter_budget_raise_step_cap_and_agent_guard(tmp_path, monkeypatch):
    _clear_provider_env(monkeypatch)
    root = tmp_path / 'books'
    lib = Library(root)
    onboarding.initialize(lib, 'UTC')

    def _run_cli(*argv: str, agent_name: str | None = None):
        env = dict(os.environ)
        env['PYTHONPATH'] = str(os.path.dirname(os.path.dirname(cli.__file__)))
        env.pop('OPENAI_API_KEY', None)
        env.pop('LIBRARY_OPENAI_ENV', None)
        if agent_name is not None:
            env['LIBRARY_AGENT_NAME'] = agent_name
        else:
            env.pop('LIBRARY_AGENT_NAME', None)
        return subprocess.run(
            [sys.executable, '-m', 'book_library.cli', '--root', str(root), *argv],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )

    # Read-only meter succeeds in both normal and Agent CLI mode
    m = _run_cli('assistant', 'meter', '--json')
    assert m.returncode == 0, m.stderr
    assert json.loads(m.stdout)['accepted'] is False
    m_agent = _run_cli('assistant', 'meter', '--json', agent_name='codex')
    assert m_agent.returncode == 0

    # Agent CLI mode blocks mutating budget / raise-limit / step-cap
    for cmd in (
        ('assistant', 'budget', '--accept-budget', '--json'),
        ('assistant', 'raise-limit', '--amount-usd', '5', '--json'),
        ('assistant', 'step-cap', '--tool-step-cap', '10', '--json'),
    ):
        blocked = _run_cli(*cmd, agent_name='codex')
        assert blocked.returncode != 0

    # Author accepts budget, raises limit, sets step cap
    acc = _run_cli(
        'assistant', 'budget', '--accept-budget', '--monthly-usd', '12', '--timezone', 'America/Chicago', '--json'
    )
    assert acc.returncode == 0, acc.stderr
    assert json.loads(acc.stdout)['budget']['effective_limit_usd'] == '12'

    raised = _run_cli('assistant', 'raise-limit', '--amount-usd', '3', '--reason', 'Finals', '--json')
    assert raised.returncode == 0, raised.stderr
    raised_json = json.loads(raised.stdout)
    assert raised_json['raise_record']['new_limit_usd'] == '15'
    assert raised_json['budget']['summary_text'] == 'AI assistant this month: $0.00 of $15'

    capped = _run_cli('assistant', 'step-cap', '--tool-step-cap', '10', '--json')
    assert capped.returncode == 0, capped.stderr
    assert json.loads(capped.stdout)['tool_step_cap'] == 10

    # Inapplicable flags rejected cleanly
    bad_flag = _run_cli('assistant', 'meter', '--monthly-usd', '20', '--json')
    assert bad_flag.returncode != 0


def test_security_symlink_corrupt_ledger_paid_disabled_and_concurrent_reservations(tmp_path, monkeypatch):
    lib, kc, fake = _fresh_enabled_library(tmp_path, monkeypatch, monthly_usd='1')
    fake.available_models = {'custom-concurrent'}
    configure_assistant_model(
        lib,
        use_custom_model=True,
        custom_model_id='custom-concurrent',
        custom_pricing_mode='conservative_hold',
        accept_conservative_hold=True,
        keychain=kc,
    )
    req = CompletionRequest(
        model='custom-concurrent',
        messages=(ChatMessage(role='user', content='Concurrent question'),),
        max_output_tokens=100,
    )

    # 1. paid_requests_allowed(False) blocks reservation and provider call completely
    with paid_requests_allowed(False):
        with pytest.raises(PaidRequestsDisabledError):
            complete_assistant_request(lib, req, keychain=kc, adapter=fake)
    assert fake.calls == []
    assert not (lib.state / ASSISTANT_COSTS_FILENAME).exists()

    # 2. Concurrent reservations against $1 limit with $0.50 holds allow strictly 2
    def _attempt(_idx: int) -> bool:
        try:
            complete_assistant_request(lib, req, keychain=kc, adapter=fake)
            return True
        except AssistantBudgetExceededError:
            return False

    with ThreadPoolExecutor(max_workers=4) as pool:
        outcomes = list(pool.map(_attempt, range(6)))
    assert sum(outcomes) == 2
    assert len(fake.calls) == 2
    assert Decimal(assistant_budget_meter(lib)['spent_or_reserved_usd']) == Decimal('1.00')

    # 3. Symlinked assistant-costs.jsonl fails closed on read and reserve
    lib_sym = Library(tmp_path / 'sym_books')
    onboarding.initialize(lib_sym, 'UTC')
    accept_assistant_budget(lib_sym, monthly_usd='10', timezone='UTC')
    target = tmp_path / 'outside.jsonl'
    target.write_text('', encoding='utf-8')
    (lib_sym.state / ASSISTANT_COSTS_FILENAME).symlink_to(target)
    with pytest.raises(ValueError, match='symbolic link'):
        AssistantBudget(lib_sym.state).meter()
    # Library status isolates the error without crashing local pages
    summary = public_config.settings_status(lib_sym)['assistant']['budget']
    assert summary['unavailable'] is True

    # 4. Corrupt completed ledger row fails closed on reserve without breaking settings_status
    lib_corrupt = Library(tmp_path / 'corrupt_books')
    onboarding.initialize(lib_corrupt, 'UTC')
    set_assistant_enabled(lib_corrupt, True, consent_evidence='Opt-in', keychain=kc)
    accept_assistant_budget(lib_corrupt, monthly_usd='10', timezone='UTC')
    (lib_corrupt.state / ASSISTANT_COSTS_FILENAME).write_text(
        '{"kind":"reserve","request_id":"r1","period":"2026-12","dollars":NaN,"created_at":"2026-12-01T00:00:00Z"}\n',
        encoding='utf-8',
    )
    with pytest.raises(ValueError, match='corrupt'):
        complete_assistant_request(
            lib_corrupt,
            CompletionRequest(model='gpt-6.2-sol', messages=(ChatMessage(role='user', content='Hi'),)),
            keychain=kc,
            adapter=fake,
        )
    assert public_config.settings_status(lib_corrupt)['assistant']['budget']['unavailable'] is True

    # 5. Concurrent disable while reserving releases/avoids charges with zero provider calls
    lib_race, kc_race, fake_race = _fresh_enabled_library(tmp_path / 'race', monkeypatch, monthly_usd='10')
    entered = threading.Event()
    proceed = threading.Event()

    class _PausingKeychain(MemoryKeychainBackend):
        def get_key(self, provider: str) -> str | None:
            entered.set()
            assert proceed.wait(timeout=5.0)
            return super().get_key(provider)

    pausing_kc = _PausingKeychain({'openai': SYNTH_KEY})
    caught: list[BaseException] = []

    def _run_req():
        try:
            complete_assistant_request(
                lib_race,
                CompletionRequest(model='gpt-6.2-sol', messages=(ChatMessage(role='user', content='Race'),)),
                keychain=pausing_kc,
                adapter=fake_race,
            )
        except BaseException as exc:
            caught.append(exc)

    t = threading.Thread(target=_run_req)
    t.start()
    try:
        assert entered.wait(timeout=5.0)
        set_assistant_enabled(lib_race, False, keychain=kc_race)
        proceed.set()
        t.join(timeout=5.0)
    finally:
        proceed.set()
        t.join(timeout=5.0)

    assert len(caught) == 1
    assert isinstance(caught[0], AssistantDisabledError)
    assert fake_race.calls == []
    assert Decimal(assistant_budget_meter(lib_race)['spent_or_reserved_usd']) == Decimal('0')


def test_conservative_byte_upper_bound_input_estimate_and_long_context(tmp_path, monkeypatch):
    lib, _kc, _fake = _fresh_enabled_library(tmp_path, monkeypatch, monthly_usd='100')
    cfg = public_config.read_settings(lib.state)['assistant']

    # Dense punctuation/alphanumerics: 10,400 UTF-8 bytes must reserve >= 10,400 input tokens
    dense_payload = '!@#1a2b3c4' * 1040
    assert len(dense_payload.encode('utf-8')) == 10_400
    dense_req = CompletionRequest(
        model='gpt-6.2-sol',
        messages=(ChatMessage(role='user', content=dense_payload),),
        max_output_tokens=100,
    )
    est = estimate_input_tokens(dense_req)
    assert est >= 10_400

    # Long-context threshold (>272,000 tokens on Careful gpt-6.2-astra) triggers conservatively
    long_payload = 'x' * 273_000
    long_req = CompletionRequest(
        model='gpt-6.2-astra',
        messages=(ChatMessage(role='user', content=long_payload),),
        max_output_tokens=100,
    )
    pricing = resolve_request_pricing(cfg, {}, long_req)
    long_est, long_reserve = calculate_reservation_dollars(pricing, long_req)
    assert long_est > 272_000
    # Long context applies 2x input ($16/1M) and 1.5x output ($60/1M)
    expected_long = (
        Decimal(long_est) * Decimal('16.00') + Decimal(100) * Decimal('60.00')
    ) / Decimal(1_000_000)
    assert long_reserve == expected_long

    # Invalid Unicode surrogate raises clean ValueError before reserving
    bad_req = CompletionRequest(
        model='gpt-6.2-sol',
        messages=(ChatMessage(role='user', content='\ud800'),),
    )
    with pytest.raises(ValueError, match='invalid Unicode'):
        estimate_input_tokens(bad_req)


def test_raise_conflict_detection_idempotent_retry_and_base_budget_max_cap(tmp_path, monkeypatch):
    lib, _kc, _fake = _fresh_enabled_library(tmp_path, monkeypatch, timezone='UTC', monthly_usd='10')
    clock = [datetime(2026, 12, 31, 23, 55, tzinfo=dt_timezone.utc)]
    budget = AssistantBudget(lib.state, now_fn=lambda: clock[0])

    # 1. Stale expected_limit_usd conflicts cleanly (never double-raises)
    rec1, _meter1 = budget.raise_monthly_limit(
        '5',
        reason='Tab A raise',
        request_id='raise_tab_a',
        expected_period='2026-12',
        expected_limit_usd='10',
    )
    assert rec1.new_limit_usd == '15'

    # Retry from Tab A with SAME request_id + original expected_period/limit recovers idempotently!
    rec1_retry, meter_retry = budget.raise_monthly_limit(
        '5',
        reason='Tab A raise',
        request_id='raise_tab_a',
        expected_period='2026-12',
        expected_limit_usd='10',
    )
    assert rec1_retry == rec1
    assert meter_retry['effective_limit_usd'] == '15'

    # Stale Tab B with fresh request_id and old limit $10 gets AssistantBudgetConflictError
    with pytest.raises(AssistantBudgetConflictError) as conflict_limit:
        budget.raise_monthly_limit(
            '5',
            reason='Tab B stale raise',
            request_id='raise_tab_b',
            expected_period='2026-12',
            expected_limit_usd='10',
        )
    assert conflict_limit.value.current_limit_usd == '15'
    assert budget.effective_limit('2026-12') == Decimal('15')

    # 2. Month rollover: stale tab expecting 2026-12 cannot raise 2027-01
    clock[0] = datetime(2027, 1, 1, 0, 5, tzinfo=dt_timezone.utc)
    with pytest.raises(AssistantBudgetConflictError) as conflict_period:
        budget.raise_monthly_limit(
            '5',
            reason='Midnight stale raise',
            request_id='raise_midnight',
            expected_period='2026-12',
            expected_limit_usd='15',
        )
    assert conflict_period.value.current_period == '2027-01'
    assert budget.effective_limit('2027-01') == Decimal('10')

    # Dropped-response retry across midnight with original request_id returns prior record without raising 2027-01
    rec1_after_rollover, jan_meter = budget.raise_monthly_limit(
        '5',
        reason='Tab A raise',
        request_id='raise_tab_a',
        expected_period='2026-12',
        expected_limit_usd='10',
    )
    assert rec1_after_rollover == rec1
    assert jan_meter['period'] == '2027-01'
    assert jan_meter['effective_limit_usd'] == '10'

    # 3. Editing ongoing base budget validates base + existing raises <= $10,000
    accept_assistant_budget(lib, monthly_usd='10', timezone='UTC', now_fn=lambda: clock[0])
    budget.raise_monthly_limit('5', reason='Jan raise', request_id='jan_r1')
    with pytest.raises(ValueError, match='maximum monthly limit'):
        accept_assistant_budget(lib, monthly_usd='10000', timezone='UTC', now_fn=lambda: clock[0])
    assert budget.settings()['monthly_usd'] == '10'
    # Exactly $9,995 + $5 == $10,000 succeeds cleanly
    ok_meter = accept_assistant_budget(lib, monthly_usd='9995', timezone='UTC', now_fn=lambda: clock[0])
    assert ok_meter['effective_limit_usd'] == '10000'

    # 4. Web routes return HTTP 409 on stale expected_limit_usd / expected_period
    lib_web = Library(tmp_path / 'books_web_conflict')
    onboarding.initialize(lib_web, 'UTC')
    accept_assistant_budget(lib_web, monthly_usd='10', timezone='UTC')
    app = create_app(lib_web, enable_intake_worker=False)
    with TestClient(app, base_url=LOCAL_BASE) as client:
        headers = _csrf_headers(client)
        cur_period = client.get('/api/assistant/meter').json()['period']
        ok_r = client.post(
            '/api/assistant/budget/raise',
            headers=headers,
            json={
                'fields': {
                    'amount_usd': '5',
                    'request_id': 'web_r1',
                    'expected_period': cur_period,
                    'expected_limit_usd': '10',
                }
            },
        )
        assert ok_r.status_code == 200
        # Replay with same request_id + original expectations succeeds idempotently (200)
        replay_r = client.post(
            '/api/assistant/budget/raise',
            headers=headers,
            json={
                'fields': {
                    'amount_usd': '5',
                    'request_id': 'web_r1',
                    'expected_period': cur_period,
                    'expected_limit_usd': '10',
                }
            },
        )
        assert replay_r.status_code == 200
        assert replay_r.json()['meter']['effective_limit_usd'] == '15'
        # Stale second tab with new request_id and old expected_limit_usd gets HTTP 409
        stale_r = client.post(
            '/api/assistant/budget/raise',
            headers=headers,
            json={
                'fields': {
                    'amount_usd': '5',
                    'request_id': 'web_r2',
                    'expected_period': cur_period,
                    'expected_limit_usd': '10',
                }
            },
        )
        assert stale_r.status_code == 409
        # Stale month gets HTTP 409
        stale_month = client.post(
            '/api/assistant/budget/raise',
            headers=headers,
            json={
                'fields': {
                    'amount_usd': '5',
                    'request_id': 'web_r3',
                    'expected_period': '2020-01',
                    'expected_limit_usd': '15',
                }
            },
        )
        assert stale_month.status_code == 409


def test_streaming_ledger_multi_chunk_line_limit_and_tail_repair(tmp_path, monkeypatch):
    lib, _kc, _fake = _fresh_enabled_library(tmp_path, monkeypatch, timezone='UTC', monthly_usd='100')
    ledger_path = lib.state / ASSISTANT_COSTS_FILENAME
    # Write >140 KiB across many valid records (spanning multiple 64 KiB streaming read chunks)
    # plus a torn partial trailing record without trailing newline.
    rows = []
    for idx in range(600):
        rows.append(
            json.dumps(
                {
                    'kind': 'reserve',
                    'request_id': f'asst_hist_{idx}',
                    'period': '2025-01',
                    'dollars': '0.01',
                    'created_at': '2025-01-15T00:00:00+00:00',
                }
            )
            + '\n'
            + json.dumps(
                {
                    'kind': 'settle',
                    'request_id': f'asst_hist_{idx}',
                    'period': '2025-01',
                    'dollars': '0.01',
                    'cost_basis': 'actual',
                    'uncertain': False,
                    'estimated': False,
                    'tokens': 10,
                    'usage': None,
                    'created_at': '2025-01-15T00:00:01+00:00',
                }
            )
            + '\n'
        )
    content = ''.join(rows).encode('utf-8')
    assert len(content) > 140_000
    ledger_path.write_bytes(content + b'{"kind":"reserve","request_id":"torn_tail')

    budget = AssistantBudget(lib.state)
    assert budget.spent_or_reserved('2025-01') == Decimal('6.00')
    # Appending repairs only the torn tail and preserves all 600 historical records
    rec, _ = budget.raise_monthly_limit('5', reason='Post-stream raise')
    assert rec.new_limit_usd == '105'
    assert budget.spent_or_reserved('2025-01') == Decimal('6.00')

    # Single oversized (>64 KiB) ledger line is rejected cleanly
    lib_oversized = Library(tmp_path / 'oversized_books')
    onboarding.initialize(lib_oversized, 'UTC')
    accept_assistant_budget(lib_oversized, monthly_usd='10', timezone='UTC')
    (lib_oversized.state / ASSISTANT_COSTS_FILENAME).write_bytes(b'{' + b'a' * 70_000 + b'}\n')
    with pytest.raises(ValueError, match='oversized'):
        AssistantBudget(lib_oversized.state).meter()


def test_corrupt_ledger_fault_isolated_in_settings_view_and_disable_delete_key(tmp_path, monkeypatch):
    lib, kc, fake = _fresh_enabled_library(tmp_path, monkeypatch, timezone='UTC', monthly_usd='10')
    lib._assistant_keychain = kc
    lib._assistant_adapters = {'openai': fake}
    # Corrupt the ledger file
    (lib.state / ASSISTANT_COSTS_FILENAME).write_text('not-valid-json\n', encoding='utf-8')

    # 1. Read-only settings view isolates the error and reports unavailable budget
    view = assistant_settings_view(lib, keychain=kc)
    assert view['budget']['unavailable'] is True
    assert view['budget']['can_spend'] is False
    assert view['budget']['can_raise'] is False
    assert view['budget']['error']

    # 2. Web GET /api/ui/settings/ai succeeds (even without built frontend_dist); disable & delete-key stay operable!
    app = create_app(lib, enable_intake_worker=False)
    with TestClient(app, base_url=LOCAL_BASE) as client:
        ui_resp = client.get('/api/ui/settings/ai')
        assert ui_resp.status_code == 200
        ui_body = ui_resp.json()
        assert ui_body['page'] == 'ai_settings'
        assert ui_body['data']['budget']['unavailable'] is True

        # Fail-closed meter and raise routes still reject corrupt ledger (HTTP 400)
        assert client.get('/api/assistant/meter').status_code == 400
        headers = _csrf_headers(client)
        assert (
            client.post('/api/assistant/budget/raise', headers=headers, json={'fields': {'amount_usd': '5'}}).status_code
            == 400
        )

        # Turning the assistant OFF succeeds even while the ledger is corrupt
        off_resp = client.post(
            '/api/ui/settings/ai/consent',
            headers=headers,
            json={'fields': {'enabled': 'false'}},
        )
        assert off_resp.status_code == 200
        assert off_resp.json()['data']['assistant']['enabled'] is False
        assert off_resp.json()['data']['budget']['unavailable'] is True

        # Deleting the saved API key succeeds even while the ledger is corrupt
        del_resp = client.post(
            '/api/ui/settings/ai/key/delete',
            headers=headers,
            json={'fields': {'provider': 'openai'}},
        )
        assert del_resp.status_code == 200
        assert del_resp.json()['data']['credential']['keychain_present'] is False

    # Python API helpers delete_provider_key / set_assistant_enabled also succeed when corrupt
    kc2 = MemoryKeychainBackend({'openai': SYNTH_KEY})
    after_del, removed = delete_provider_key(lib, 'openai', keychain=kc2)
    assert removed is True
    assert after_del['budget']['unavailable'] is True


def test_pre_dispatch_validation_on_event_failure_zero_priced_pause_and_shortfall_headroom(
    tmp_path, monkeypatch
):
    lib, kc, fake = _fresh_enabled_library(tmp_path, monkeypatch, timezone='UTC', monthly_usd='10')

    # 1. System-only CompletionRequest rejected BEFORE reserving (0 ledger rows, 0 client calls)
    client_created = []
    openai_adapter = OpenAIAdapter(client_factory=lambda *a: client_created.append(a))
    system_only = CompletionRequest(
        model='gpt-6.2-sol',
        messages=(ChatMessage(role='system', content='Only system instructions'),),
    )
    for adapter_instance in (openai_adapter, fake):
        with pytest.raises(ValueError, match='non-system message'):
            complete_assistant_request(lib, system_only, keychain=kc, adapter=adapter_instance)
    # Assistant message with ONLY foreign-provider continuation items rejected by OpenAIAdapter before reserve
    foreign_cont_only = CompletionRequest(
        model='gpt-6.2-sol',
        messages=(
            ChatMessage(
                role='assistant',
                content='',
                continuation_items=(ProviderContinuationItem(provider='other', payload={'id': '1'}),),
            ),
        ),
    )
    with pytest.raises(ValueError, match='non-system message'):
        complete_assistant_request(lib, foreign_cont_only, keychain=kc, adapter=openai_adapter)
    assert client_created == []
    assert fake.calls == []
    assert not (lib.state / ASSISTANT_COSTS_FILENAME).exists()

    # 2. Failure in pre-dispatch on_budget_event('reserved') releases reservation cleanly
    valid_req = CompletionRequest(
        model='gpt-6.2-sol',
        messages=(ChatMessage(role='user', content='Hello'),),
        max_output_tokens=200,
    )

    def _boom_on_reserved(event: dict) -> None:
        if event.get('event') == 'reserved':
            raise RuntimeError('Simulated UI observer crash before dispatch')

    with pytest.raises(RuntimeError, match='observer crash'):
        complete_assistant_request(
            lib,
            valid_req,
            keychain=kc,
            adapter=fake,
            on_budget_event=_boom_on_reserved,
        )
    assert fake.calls == []
    meter_after_cb_err = assistant_budget_meter(lib)
    assert Decimal(meter_after_cb_err['spent_or_reserved_usd']) == Decimal('0')
    assert meter_after_cb_err['uncertain_reservations'] == 0

    # 3. Zero-priced custom model still honors paused state at $0 limit and when spent >= limit
    lib_zero, kc_zero, fake_zero = _fresh_enabled_library(
        tmp_path / 'zero', monkeypatch, timezone='UTC', monthly_usd='0'
    )
    fake_zero.available_models = {'custom-free'}
    configure_assistant_model(
        lib_zero,
        use_custom_model=True,
        custom_model_id='custom-free',
        custom_pricing_mode='per_million',
        custom_input_usd_per_million='0',
        custom_output_usd_per_million='0',
        keychain=kc_zero,
    )
    zero_req = CompletionRequest(
        model='custom-free',
        messages=(ChatMessage(role='user', content='Hello'),),
        max_output_tokens=100,
    )
    assert assistant_budget_meter(lib_zero)['at_limit'] is True
    assert assistant_budget_meter(lib_zero)['can_spend'] is False
    with pytest.raises(AssistantBudgetExceededError) as exc_zero_limit:
        complete_assistant_request(lib_zero, zero_req, keychain=kc_zero, adapter=fake_zero)
    assert 'paused' in str(exc_zero_limit.value).lower()
    assert fake_zero.calls == []

    # Also test spent >= limit with $0-priced custom model
    accept_assistant_budget(lib_zero, monthly_usd='0.50', timezone='UTC')
    fake_zero.available_models = {'custom-free', 'custom-paid'}
    configure_assistant_model(
        lib_zero,
        use_custom_model=True,
        custom_model_id='custom-paid',
        custom_pricing_mode='conservative_hold',
        accept_conservative_hold=True,
        keychain=kc_zero,
    )
    complete_assistant_request(
        lib_zero,
        CompletionRequest(model='custom-paid', messages=(ChatMessage(role='user', content='Spend'),)),
        keychain=kc_zero,
        adapter=fake_zero,
    )
    # Now $0.50 of $0.50 used; switching to $0-priced model MUST remain paused
    configure_assistant_model(
        lib_zero,
        use_custom_model=True,
        custom_model_id='custom-free',
        custom_pricing_mode='per_million',
        custom_input_usd_per_million='0',
        custom_output_usd_per_million='0',
        keychain=kc_zero,
    )
    with pytest.raises(AssistantBudgetExceededError) as exc_at_limit:
        complete_assistant_request(lib_zero, zero_req, keychain=kc_zero, adapter=fake_zero)
    assert 'paused' in str(exc_at_limit.value).lower()
    assert len(fake_zero.calls) == 1

    # 4. Shortfall > MAX_MONTHLY_USD - effective_limit sets can_raise=False and does not promise raising suffices
    lib_max, kc_max, fake_max = _fresh_enabled_library(
        tmp_path / 'max_headroom', monkeypatch, timezone='UTC', monthly_usd='9999'
    )
    fake_max.available_models = {'custom-expensive'}
    configure_assistant_model(
        lib_max,
        use_custom_model=True,
        custom_model_id='custom-expensive',
        custom_pricing_mode='per_million',
        custom_input_usd_per_million='1000',
        custom_output_usd_per_million='1000',
        keychain=kc_max,
    )
    # Spend $9,998 so $1 remains and $1 headroom exists under $10,000, then ask for a $4 reservation ($3 shortfall > $1 headroom)
    budget_max = AssistantBudget(lib_max.state)
    cfg_max = public_config.read_settings(lib_max.state)['assistant']
    small_req = CompletionRequest(
        model='custom-expensive',
        messages=(ChatMessage(role='user', content='x'),),
        max_output_tokens=1,
    )
    r_big, p_big = budget_max.reserve(cfg_max, {}, small_req)
    budget_max.settle(r_big, p_big, TokenUsage(input_tokens=9_998_000, output_tokens=0, total_tokens=9_998_000))

    over_req = CompletionRequest(
        model='custom-expensive',
        messages=(ChatMessage(role='user', content='x'),),
        max_output_tokens=4000,  # >= $4.00 reserve, shortfall >= $3.00 > $1 headroom
    )
    with pytest.raises(AssistantBudgetExceededError) as exc_headroom:
        complete_assistant_request(lib_max, over_req, keychain=kc_max, adapter=fake_max)
    assert exc_headroom.value.can_raise is False
    assert exc_headroom.value.suggested_raise_usd == '0'
    assert 'would not cover this request' in str(exc_headroom.value)
    assert 'Shorten the prompt' in str(exc_headroom.value)
    assert fake_max.calls == []


def test_claude_and_gemini_curated_pricing_cache_creation_and_pre_send_validation(tmp_path, monkeypatch):
    _clear_provider_env(monkeypatch)
    # 1. Derived Careful relative cost notes across all 3 curated providers
    assert careful_cost_note_for_provider('openai') == 'about 4× the cost per message'
    assert careful_cost_note_for_provider('claude') == 'about 2× the cost per message'
    assert careful_cost_note_for_provider('gemini') == 'about 2.7× the cost per message'

    # 2. Claude curated reservation + settlement with 5m cache_creation_input_tokens (1.25x) & cache reads
    lib_c = Library(tmp_path / 'claude_books')
    onboarding.initialize(lib_c, 'UTC')
    kc_c = MemoryKeychainBackend({'claude': SYNTH_KEY})
    fake_c = FakeAssistantProvider(provider_id='claude', valid_keys={SYNTH_KEY})
    configure_assistant_model(lib_c, provider='claude', default_level='everyday', keychain=kc_c)
    set_assistant_enabled(
        lib_c,
        True,
        consent_evidence='Synthetic Claude opt-in',
        expected_provider='claude',
        keychain=kc_c,
    )
    accept_assistant_budget(lib_c, monthly_usd='10', timezone='UTC')

    # Pre-send Claude validation rejects unsupported temperature on Claude 5.5 BEFORE reserving (0 ledger rows)
    no_net_transport = httpx.MockTransport(
        lambda _request: (_ for _ in ()).throw(AssertionError('no network'))
    )
    claude_adapter = ClaudeAdapter(transport=no_net_transport)
    bad_temp_req = CompletionRequest(
        model='claude-sonnet-5-5',
        messages=(ChatMessage(role='user', content='Hello Claude'),),
        temperature=0.5,
    )
    with pytest.raises(ValueError, match='temperature'):
        complete_assistant_request(lib_c, bad_temp_req, keychain=kc_c, adapter=claude_adapter)
    assert not (lib_c.state / ASSISTANT_COSTS_FILENAME).exists()

    # Claude Sonnet 5.5: $2.00/1M input, $10.00/1M output, $0.10/1M cache read, 1.25x ($2.50/1M) 5m cache write
    claude_req = CompletionRequest(
        model='claude-sonnet-5-5',
        messages=(ChatMessage(role='user', content='Summarize the reading.'),),
        max_output_tokens=1000,
    )
    fake_c.queue_response(
        CompletionResponse(
            provider='claude',
            model='claude-sonnet-5-5',
            requested_model='claude-sonnet-5-5',
            text='Synthetic Claude answer.',
            usage=TokenUsage(
                input_tokens=1000,  # 500 uncached + 300 cache_create + 200 cache_read
                output_tokens=400,
                total_tokens=1400,
                cached_input_tokens=200,
                cache_creation_input_tokens=300,
                complete=True,
            ),
        )
    )
    complete_assistant_request(lib_c, claude_req, keychain=kc_c, adapter=fake_c)
    expected_claude = (
        Decimal(500) * Decimal('2.00')
        + Decimal(200) * Decimal('0.10')
        + Decimal(300) * Decimal('2.50')
        + Decimal(400) * Decimal('10.00')
    ) / Decimal(1_000_000)
    meter_c = assistant_budget_meter(lib_c)
    assert Decimal(meter_c['spent_or_reserved_usd']) == expected_claude
    assert meter_c['uncertain_reservations'] == 0

    # HTTP 504 timeout (uncertain_cost=True) retains full conservative reservation
    fake_c.queue_response(
        ProviderTimeoutError(
            'Gateway timeout.',
            provider='claude',
            model='claude-sonnet-5-5',
            http_status=504,
            uncertain_cost=True,
        )
    )
    with pytest.raises(ProviderTimeoutError):
        complete_assistant_request(lib_c, claude_req, keychain=kc_c, adapter=fake_c)
    assert assistant_budget_meter(lib_c)['uncertain_reservations'] == 1

    # 3. Gemini curated reservation + settlement & pre-send validation
    lib_g = Library(tmp_path / 'gemini_books')
    onboarding.initialize(lib_g, 'UTC')
    kc_g = MemoryKeychainBackend({'gemini': SYNTH_KEY})
    fake_g = FakeAssistantProvider(provider_id='gemini', valid_keys={SYNTH_KEY})
    configure_assistant_model(lib_g, provider='gemini', default_level='careful', keychain=kc_g)
    set_assistant_enabled(
        lib_g,
        True,
        consent_evidence='Synthetic Gemini opt-in',
        expected_provider='gemini',
        keychain=kc_g,
    )
    accept_assistant_budget(lib_g, monthly_usd='10', timezone='UTC')

    gemini_adapter = GeminiAdapter(transport=no_net_transport)
    sys_only_g = CompletionRequest(
        model='gemini-4-carbon',
        messages=(ChatMessage(role='system', content='Only system'),),
    )
    with pytest.raises(ValueError, match='non-system message'):
        complete_assistant_request(lib_g, sys_only_g, keychain=kc_g, adapter=gemini_adapter)
    assert not (lib_g.state / ASSISTANT_COSTS_FILENAME).exists()

    # Gemini 4 Carbon: $4.00/1M input, $20.00/1M output, $0.20/1M cached input
    gemini_req = CompletionRequest(
        model='gemini-4-carbon',
        messages=(ChatMessage(role='user', content='Compare the two editions.'),),
        max_output_tokens=1000,
    )
    fake_g.queue_response(
        CompletionResponse(
            provider='gemini',
            model='gemini-4-carbon',
            requested_model='gemini-4-carbon',
            text='Synthetic Gemini answer.',
            usage=TokenUsage(
                input_tokens=1000,
                output_tokens=500,
                total_tokens=1500,
                cached_input_tokens=400,
                reasoning_tokens=100,
                complete=True,
            ),
        )
    )
    complete_assistant_request(lib_g, gemini_req, keychain=kc_g, adapter=fake_g)
    expected_gemini = (
        Decimal(600) * Decimal('4.00')
        + Decimal(400) * Decimal('0.20')
        + Decimal(500) * Decimal('20.00')
    ) / Decimal(1_000_000)
    meter_g = assistant_budget_meter(lib_g)
    assert Decimal(meter_g['spent_or_reserved_usd']) == expected_gemini
    assert meter_g['uncertain_reservations'] == 0
