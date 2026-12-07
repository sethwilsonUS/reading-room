import { afterEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import {
  ApiError,
  parseAssistantBudgetMeter,
  parseAssistantBudgetRaiseResponse,
  type AssistantBudgetMeterData,
} from '../api';
import { AssistantBudgetMeter, resetAssistantBudgetAnnouncements } from './AssistantBudgetMeter';

function makeMeter(overrides?: Partial<AssistantBudgetMeterData>): AssistantBudgetMeterData {
  return {
    accepted: true,
    accepted_at: '2026-12-01T12:00:00+00:00',
    approval_evidence: 'Explicit acceptance',
    suggested_monthly_usd: '10',
    base_monthly_usd: '10',
    raised_this_month_usd: '0',
    effective_limit_usd: '10',
    spent_or_reserved_usd: '1.24',
    remaining_usd: '8.76',
    spent_display: '$1.24',
    limit_display: '$10',
    remaining_display: '$8.76',
    percent_used: 12.4,
    threshold_level: 'normal',
    at_limit: false,
    can_spend: true,
    paused_reason: null,
    summary_text: 'AI assistant this month: $1.24 of $10',
    announcement_text: null,
    announcement_key: null,
    period: '2026-12',
    timezone: 'America/Chicago',
    timezone_inherited: false,
    resets_at: '2027-01-01T00:00:00-06:00',
    requests: 4,
    actual_tokens: 12000,
    uncertain_reservations: 0,
    estimated_holds: 0,
    raises: [],
    suggested_raise_usd: '5',
    can_raise: true,
    tool_step_cap: 8,
    careful_cost_note: 'about 4× the cost per message',
    ...(overrides ?? {}),
  };
}

function jsonResponse(payload: unknown, status = 200): Response {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

afterEach(() => {
  cleanup();
  resetAssistantBudgetAnnouncements();
  vi.restoreAllMocks();
});

describe('AssistantBudgetMeter', () => {
  it('announces 80% and 100% once through a permanently mounted live region without repeating on every message', async () => {
    const initial = makeMeter();
    const { rerender } = render(<AssistantBudgetMeter meter={initial} />);

    // Live region is permanently mounted on initial render and stays empty below 80%
    const liveNode = screen.getByRole('status');
    expect(liveNode).toBeInTheDocument();
    expect(screen.getByText('AI assistant this month: $1.24 of $10')).toBeInTheDocument();
    await act(async () => {
      await new Promise((r) => setTimeout(r, 40));
    });
    expect(liveNode).toHaveTextContent('');

    // Crossing 80% announces once through the SAME permanently mounted node
    rerender(
      <AssistantBudgetMeter
        meter={makeMeter({
          spent_or_reserved_usd: '8.20',
          remaining_usd: '1.80',
          spent_display: '$8.20',
          remaining_display: '$1.80',
          percent_used: 82.0,
          threshold_level: 'warning_80',
          summary_text: 'AI assistant this month: $8.20 of $10',
          announcement_text:
            'AI assistant monthly budget has reached 80%: $8.20 of $10 used this month.',
          announcement_key: '2026-12:10:warning_80',
        })}
      />,
    );
    await waitFor(() =>
      expect(screen.getByRole('status')).toHaveTextContent(/reached 80%: \$8\.20 of \$10/i),
    );
    expect(screen.getByRole('status')).toBe(liveNode);

    // Another message still in the 80% band (same key) MUST NOT repeat announcement
    const spyThreshold = vi.fn();
    rerender(
      <AssistantBudgetMeter
        meter={makeMeter({
          spent_or_reserved_usd: '9.10',
          remaining_usd: '0.90',
          spent_display: '$9.10',
          remaining_display: '$0.90',
          percent_used: 91.0,
          threshold_level: 'warning_80',
          summary_text: 'AI assistant this month: $9.10 of $10',
          announcement_text:
            'AI assistant monthly budget has reached 80%: $9.10 of $10 used this month.',
          announcement_key: '2026-12:10:warning_80',
        })}
        onThresholdAnnouncement={spyThreshold}
      />,
    );
    await act(async () => {
      await new Promise((r) => setTimeout(r, 40));
    });
    expect(spyThreshold).not.toHaveBeenCalled();

    // Hitting 100% announces once cleanly
    rerender(
      <AssistantBudgetMeter
        meter={makeMeter({
          spent_or_reserved_usd: '10.00',
          remaining_usd: '0',
          spent_display: '$10.00',
          remaining_display: '$0.00',
          percent_used: 100.0,
          threshold_level: 'limit_100',
          at_limit: true,
          can_spend: false,
          paused_reason:
            "AI assistant requests are paused because this month's $10 limit has been reached ($10.00 of $10). Nothing raises automatically.",
          summary_text: 'AI assistant this month: $10.00 of $10',
          announcement_text:
            "AI assistant monthly limit reached: $10.00 of $10. Assistant requests are paused until you raise this month's limit.",
          announcement_key: '2026-12:10:limit_100',
        })}
        onThresholdAnnouncement={spyThreshold}
      />,
    );
    await waitFor(() => expect(spyThreshold).toHaveBeenCalledTimes(1));
    expect(spyThreshold).toHaveBeenCalledWith(
      expect.stringMatching(/limit reached: \$10\.00 of \$10/i),
    );

    // Repeating another message at 100% does NOT re-announce
    rerender(
      <AssistantBudgetMeter
        meter={makeMeter({
          spent_or_reserved_usd: '10.00',
          remaining_usd: '0',
          spent_display: '$10.00',
          remaining_display: '$0.00',
          percent_used: 100.0,
          threshold_level: 'limit_100',
          at_limit: true,
          can_spend: false,
          summary_text: 'AI assistant this month: $10.00 of $10',
          announcement_text:
            "AI assistant monthly limit reached: $10.00 of $10. Assistant requests are paused until you raise this month's limit.",
          announcement_key: '2026-12:10:limit_100',
        })}
        onThresholdAnnouncement={spyThreshold}
      />,
    );
    await act(async () => {
      await new Promise((r) => setTimeout(r, 40));
    });
    expect(spyThreshold).toHaveBeenCalledTimes(1);
  });

  it('supports one-click raise and on-demand meter refresh with CSRF and history rendering', async () => {
    const user = userEvent.setup();
    const onMeterUpdated = vi.fn();
    const raisedMeter = makeMeter({
      effective_limit_usd: '15',
      raised_this_month_usd: '5',
      spent_or_reserved_usd: '10.00',
      remaining_usd: '5.00',
      spent_display: '$10.00',
      limit_display: '$15',
      remaining_display: '$5.00',
      percent_used: 66.7,
      threshold_level: 'normal',
      at_limit: false,
      can_spend: true,
      summary_text: 'AI assistant this month: $10.00 of $15',
      raises: [
        {
          raise_id: 'asst_raise_1',
          period: '2026-12',
          amount_usd: '5',
          previous_limit_usd: '10',
          new_limit_usd: '15',
          reason: "One-click increase of this month's AI assistant limit",
          created_at: '2026-12-07T02:00:00+00:00',
          request_id: 'req_1',
        },
      ],
    });
    const refreshedMeter = makeMeter({
      effective_limit_usd: '15',
      raised_this_month_usd: '5',
      spent_or_reserved_usd: '10.42',
      remaining_usd: '4.58',
      spent_display: '$10.42',
      limit_display: '$15',
      remaining_display: '$4.58',
      percent_used: 69.5,
      summary_text: 'AI assistant this month: $10.42 of $15',
      raises: raisedMeter.raises,
    });

    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = typeof input === 'string' ? input : input.toString();
      if (url === '/api/ui/bootstrap') return jsonResponse({ csrf: 'b'.repeat(64) });
      if (url === '/api/assistant/budget/raise' && init?.method === 'POST') {
        return jsonResponse({
          ok: true,
          message: "Raised this month's AI assistant limit by $5 to $15.",
          raise_record: raisedMeter.raises?.[0],
          meter: raisedMeter,
        });
      }
      if (url === '/api/assistant/meter') {
        return jsonResponse(refreshedMeter);
      }
      throw new Error(`Unexpected fetch: ${url}`);
    });

    const atLimit = makeMeter({
      spent_or_reserved_usd: '10.00',
      remaining_usd: '0',
      spent_display: '$10.00',
      remaining_display: '$0.00',
      percent_used: 100,
      threshold_level: 'limit_100',
      at_limit: true,
      can_spend: false,
      paused_reason:
        "AI assistant requests are paused because this month's $10 limit has been reached.",
      summary_text: 'AI assistant this month: $10.00 of $10',
      announcement_text: 'AI assistant monthly limit reached: $10.00 of $10.',
      announcement_key: '2026-12:10:limit_100',
    });

    const { rerender } = render(
      <AssistantBudgetMeter meter={atLimit} onMeterUpdated={onMeterUpdated} />,
    );
    expect(screen.getByText(/Assistant paused at limit/i)).toBeInTheDocument();

    await user.click(
      screen.getByRole('button', { name: /Raise this month's limit by \$5 \(to \$15\)/i }),
    );
    await waitFor(() => expect(onMeterUpdated).toHaveBeenCalledWith(raisedMeter));

    rerender(<AssistantBudgetMeter meter={raisedMeter} onMeterUpdated={onMeterUpdated} />);
    expect(screen.getByText('Recorded increases for 2026-12')).toBeInTheDocument();
    expect(screen.getByText(/\+\$5/)).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: 'Check current meter' }));
    await waitFor(() => expect(onMeterUpdated).toHaveBeenCalledWith(refreshedMeter));
  });

  it('rejects malformed meter and raise responses at the runtime boundary', () => {
    const valid = makeMeter();
    expect(parseAssistantBudgetMeter(valid).summary_text).toBe(
      'AI assistant this month: $1.24 of $10',
    );

    // Outer fields valid, one required field missing or wrong-typed -> throws ApiError
    const badThreshold = { ...valid, threshold_level: 'invalid_tier' };
    expect(() => parseAssistantBudgetMeter(badThreshold)).toThrow(ApiError);

    const badPercent = { ...valid, percent_used: Number.NaN };
    expect(() => parseAssistantBudgetMeter(badPercent)).toThrow(ApiError);

    const badRaiseResp = {
      ok: true,
      message: 'Raised',
      raise_record: { raise_id: 123 },
      meter: valid,
    };
    expect(() => parseAssistantBudgetRaiseResponse(badRaiseResp)).toThrow(ApiError);
  });
});
