import { afterEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { pageKey } from '../api';
import { resetAssistantBudgetAnnouncements } from '../components/AssistantBudgetMeter';
import { AiSettingsPage } from './AiSettingsPage';

function makeAiSettingsPage(overrides?: {
  assistant?: Record<string, unknown>;
  active_model?: Record<string, unknown>;
  credential?: Record<string, unknown>;
  budget?: Record<string, unknown>;
  test_result?: Record<string, unknown> | null;
  message?: string;
  error?: string;
}) {
  return {
    page: 'ai_settings',
    title: 'AI assistant settings',
    nav: 'ai-settings',
    data: {
      assistant: {
        version: 1,
        enabled: false,
        consent_recorded_at: null,
        consent_evidence: null,
        disabled_at: null,
        provider: 'openai',
        default_level: 'everyday',
        custom_model: null,
        updated_at: null,
        state: 'not_configured',
        state_label: 'Off · No API key configured',
        can_send_requests: false,
        ...(overrides?.assistant ?? {}),
      },
      active_model: {
        provider: 'openai',
        level: 'everyday',
        level_label: 'Everyday',
        model_id: 'gpt-6.2-sol',
        display_name: 'GPT-6.2 Sol',
        is_custom: false,
        pricing_mode: 'curated',
        input_usd_per_million: '2.00',
        output_usd_per_million: '10.00',
        conservative_hold_usd: null,
        price_check_date: '2026-12-06',
        tool_support_confirmed: true,
        ...(overrides?.active_model ?? {}),
      },
      credential: {
        provider: 'openai',
        present: false,
        active_source: 'none',
        active_source_label: 'Not configured',
        last_four: null,
        keychain_available: true,
        keychain_present: false,
        keychain_last_four: null,
        keychain_error: null,
        fallback_present: false,
        fallback_source: 'none',
        fallback_source_label: 'Not configured',
        fallback_last_four: null,
        fallback_error: null,
        ...(overrides?.credential ?? {}),
      },
      catalog: {
        schema_version: 1,
        catalog_version: '2026-12-07.1',
        price_check_date: '2026-12-07',
        custom_model_default_hold_usd: '0.50',
        providers: {
          openai: {
            id: 'openai',
            display_name: 'OpenAI',
            data_use_terms_url: 'https://developers.openai.com/api/docs/guides/your-data',
            pricing_url: 'https://developers.openai.com/api/docs/pricing',
            free_tier_training_warning:
              'Some free API tiers may use requests to train models. Review OpenAI data-use terms.',
            billing_note:
              'API billing is pay-as-you-go and separate from a consumer ChatGPT subscription.',
            env_var: 'OPENAI_API_KEY',
            env_file_var: 'LIBRARY_OPENAI_ENV',
            config_env_file_key: 'openai_env_file',
            careful_relative_cost_multiple: '4',
            careful_cost_note: 'about 4× the cost per message',
            levels: {
              everyday: {
                level: 'everyday',
                label: 'Everyday',
                description: 'Fast, lower-cost model.',
                model_id: 'gpt-6.2-sol',
                display_name: 'GPT-6.2 Sol',
                input_usd_per_million: '2.00',
                output_usd_per_million: '10.00',
                cached_input_usd_per_million: '0.10',
                long_context_threshold_tokens: 272000,
                long_context_input_multiplier: '2',
                long_context_output_multiplier: '1.5',
                context_window_tokens: 1050000,
                default_max_output_tokens: 4096,
                max_output_tokens: 128000,
                tool_support_confirmed: true,
                structured_output_confirmed: true,
                price_check_date: '2026-12-06',
              },
              careful: {
                level: 'careful',
                label: 'Careful',
                description: 'Strongest reasoning model.',
                model_id: 'gpt-6.2-astra',
                display_name: 'GPT-6.2 Astra',
                input_usd_per_million: '8.00',
                output_usd_per_million: '40.00',
                cached_input_usd_per_million: '0.40',
                long_context_threshold_tokens: 272000,
                long_context_input_multiplier: '2',
                long_context_output_multiplier: '1.5',
                context_window_tokens: 1050000,
                default_max_output_tokens: 8192,
                max_output_tokens: 128000,
                tool_support_confirmed: true,
                structured_output_confirmed: true,
                price_check_date: '2026-12-06',
              },
            },
          },
          claude: {
            id: 'claude',
            display_name: 'Claude',
            data_use_terms_url: 'https://www.anthropic.com/legal/commercial-terms',
            pricing_url: 'https://platform.claude.com/docs/en/about-claude/pricing',
            free_tier_training_warning:
              'Anthropic Commercial Terms state Claude API traffic is not used to train models by default.',
            billing_note:
              'API billing is pay-as-you-go through Claude Console and separate from a consumer Claude Pro or Max subscription.',
            env_var: 'ANTHROPIC_API_KEY',
            env_file_var: 'LIBRARY_ANTHROPIC_ENV',
            config_env_file_key: 'anthropic_env_file',
            careful_relative_cost_multiple: '2',
            levels: {
              everyday: {
                level: 'everyday',
                label: 'Everyday',
                description: 'Balanced speed and reasoning.',
                model_id: 'claude-sonnet-5-5',
                display_name: 'Claude Sonnet 5.5',
                input_usd_per_million: '2.00',
                output_usd_per_million: '10.00',
                cached_input_usd_per_million: '0.10',
                long_context_threshold_tokens: null,
                long_context_input_multiplier: '1',
                long_context_output_multiplier: '1',
                context_window_tokens: 1000000,
                default_max_output_tokens: 4096,
                max_output_tokens: 128000,
                tool_support_confirmed: true,
                structured_output_confirmed: true,
                price_check_date: '2026-12-07',
              },
              careful: {
                level: 'careful',
                label: 'Careful',
                description: 'Flagship reasoning model.',
                model_id: 'claude-opus-5-5',
                display_name: 'Claude Opus 5.5',
                input_usd_per_million: '4.00',
                output_usd_per_million: '20.00',
                cached_input_usd_per_million: '0.20',
                long_context_threshold_tokens: null,
                long_context_input_multiplier: '1',
                long_context_output_multiplier: '1',
                context_window_tokens: 1000000,
                default_max_output_tokens: 8192,
                max_output_tokens: 128000,
                tool_support_confirmed: true,
                structured_output_confirmed: true,
                price_check_date: '2026-12-07',
              },
            },
          },
          gemini: {
            id: 'gemini',
            display_name: 'Gemini',
            data_use_terms_url: 'https://ai.google.dev/gemini-api/terms',
            pricing_url: 'https://ai.google.dev/gemini-api/docs/pricing',
            free_tier_training_warning:
              'Free-tier training caveat for Gemini: under Google’s Gemini API Terms of Service, requests on the unpaid free tier may be used to train models.',
            billing_note:
              'API billing is pay-as-you-go through Google AI Studio or Google Cloud Billing and separate from a consumer Google AI Pro or Ultra subscription.',
            env_var: 'GEMINI_API_KEY',
            env_file_var: 'LIBRARY_GEMINI_ENV',
            config_env_file_key: 'gemini_env_file',
            careful_relative_cost_multiple: '2.7',
            levels: {
              everyday: {
                level: 'everyday',
                label: 'Everyday',
                description: 'Fast, lower-cost model.',
                model_id: 'gemini-4-hydrogen',
                display_name: 'Gemini 4 Hydrogen',
                input_usd_per_million: '1.50',
                output_usd_per_million: '7.50',
                cached_input_usd_per_million: '0.075',
                long_context_threshold_tokens: null,
                long_context_input_multiplier: '1',
                long_context_output_multiplier: '1',
                context_window_tokens: 1048576,
                default_max_output_tokens: 4096,
                max_output_tokens: 65536,
                tool_support_confirmed: true,
                structured_output_confirmed: true,
                price_check_date: '2026-12-07',
              },
              careful: {
                level: 'careful',
                label: 'Careful',
                description: 'Strongest reasoning model (paid API tier required).',
                model_id: 'gemini-4-carbon',
                display_name: 'Gemini 4 Carbon',
                input_usd_per_million: '4.00',
                output_usd_per_million: '20.00',
                cached_input_usd_per_million: '0.20',
                long_context_threshold_tokens: null,
                long_context_input_multiplier: '1',
                long_context_output_multiplier: '1',
                context_window_tokens: 1048576,
                default_max_output_tokens: 8192,
                max_output_tokens: 65536,
                tool_support_confirmed: true,
                structured_output_confirmed: true,
                price_check_date: '2026-12-07',
              },
            },
          },
        },
      },
      budget: {
        accepted: false,
        accepted_at: null,
        approval_evidence: null,
        suggested_monthly_usd: '10',
        base_monthly_usd: '10',
        raised_this_month_usd: '0',
        effective_limit_usd: '10',
        spent_or_reserved_usd: '0',
        remaining_usd: '10',
        spent_display: '$0.00',
        limit_display: '$10',
        remaining_display: '$10.00',
        percent_used: 0,
        threshold_level: 'normal',
        at_limit: false,
        can_spend: false,
        paused_reason:
          'Accept the separate AI assistant monthly budget (suggested $10 per month) before sending assistant requests.',
        summary_text: 'AI assistant budget not yet accepted (suggested $10 per month)',
        announcement_text: null,
        announcement_key: null,
        period: '2026-12',
        timezone: 'America/Chicago',
        timezone_inherited: true,
        resets_at: '2027-01-01T00:00:00-06:00',
        requests: 0,
        actual_tokens: 0,
        uncertain_reservations: 0,
        estimated_holds: 0,
        raises: [],
        suggested_raise_usd: '5',
        can_raise: false,
        tool_step_cap: 8,
        careful_cost_note: 'about 4× the cost per message',
        unavailable: false,
        error: null,
        ...(overrides?.budget ?? {}),
      },
      test_result: overrides?.test_result ?? null,
      chat_available: false,
      message: overrides?.message ?? '',
      error: overrides?.error ?? '',
    },
  };
}

function jsonResponse(payload: unknown, status = 200): Response {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

function parseFieldsBody(raw: BodyInit | null | undefined): Record<string, string> {
  const parsed: unknown = JSON.parse(String(raw ?? '{}'));
  if (
    typeof parsed === 'object' &&
    parsed !== null &&
    'fields' in parsed &&
    typeof parsed.fields === 'object' &&
    parsed.fields !== null
  ) {
    const out: Record<string, string> = {};
    for (const [k, v] of Object.entries(parsed.fields)) {
      out[k] = String(v);
    }
    return out;
  }
  return {};
}

function renderPage() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const utils = render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={['/settings/ai']}>
        <Routes>
          <Route path="/settings/ai" element={<AiSettingsPage />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return { ...utils, queryClient: client };
}

afterEach(() => {
  cleanup();
  resetAssistantBudgetAnnouncements();
  vi.restoreAllMocks();
});

describe('AiSettingsPage', () => {
  it('saves key showing only last four chars, keeps assistant off until explicit consent, and preserves drafts on error', async () => {
    const syntheticSecret = 'synthetic-test-openai-val-7890';
    const user = userEvent.setup();
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = typeof input === 'string' ? input : input.toString();
      if (url === '/api/ui/bootstrap') return jsonResponse({ csrf: 'a'.repeat(64) });
      if (url === '/api/ui/settings/ai') return jsonResponse(makeAiSettingsPage());
      if (url === '/api/ui/settings/ai/key' && init?.method === 'POST') {
        const fields = parseFieldsBody(init.body);
        if (fields.api_key === 'short') {
          return jsonResponse({ error: 'API keys must be at least 8 characters long.' }, 400);
        }
        return jsonResponse(
          makeAiSettingsPage({
            assistant: { state: 'ready_off', state_label: 'Key ready · Assistant is off' },
            credential: {
              present: true,
              active_source: 'keychain',
              active_source_label: 'macOS Keychain',
              last_four: '7890',
              keychain_present: true,
              keychain_last_four: '7890',
            },
            message:
              'Saved your OpenAI API key to macOS Keychain (ending in 7890). The assistant is ready, and remains off until you turn it on below.',
          }),
        );
      }
      if (url === '/api/ui/settings/ai/consent' && init?.method === 'POST') {
        const fields = parseFieldsBody(init.body);
        expect(fields.expected_provider).toBe('openai');
        return jsonResponse(
          makeAiSettingsPage({
            assistant: {
              enabled: true,
              consent_recorded_at: '2026-12-06T22:00:00+00:00',
              state: 'ready_on',
              state_label: 'Enabled and ready',
              can_send_requests: true,
            },
            credential: {
              present: true,
              active_source: 'keychain',
              active_source_label: 'macOS Keychain',
              last_four: '7890',
              keychain_present: true,
              keychain_last_four: '7890',
            },
            message: 'AI assistant enabled. Your consent has been recorded.',
          }),
        );
      }
      throw new Error(`Unexpected fetch: ${url}`);
    });

    renderPage();

    expect(
      await screen.findByRole('heading', { level: 1, name: /AI assistant settings/i }),
    ).toBeInTheDocument();
    expect(screen.getByText(/Some free API tiers may use requests/i)).toBeInTheDocument();
    const termsLink = screen.getByRole('link', { name: /Read OpenAI’s data-use terms/i });
    expect(termsLink).toHaveAttribute(
      'href',
      'https://developers.openai.com/api/docs/guides/your-data',
    );
    expect(termsLink).toHaveAttribute('target', '_blank');

    // Validation error preserves draft input
    const keyInput = screen.getByLabelText('OpenAI API key');
    await user.type(keyInput, 'short');
    await user.click(screen.getByRole('button', { name: 'Save key to Keychain' }));
    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent(/at least 8 characters/i);
    });
    expect(keyInput).toHaveValue('short');

    // Saving valid key clears input, shows only last four chars, keeps assistant OFF
    await user.clear(keyInput);
    await user.type(keyInput, syntheticSecret);
    await user.click(screen.getByRole('button', { name: 'Save key to Keychain' }));
    await waitFor(() => {
      expect(screen.getByRole('status')).toHaveTextContent(/ending in 7890/i);
    });
    expect(keyInput).toHaveValue('');
    expect(document.body.textContent).not.toContain(syntheticSecret);
    expect(screen.getByText(/Key ready · Assistant is off/i)).toBeInTheDocument();

    // Turning assistant on requires checking the consent box (and clears the earlier status banner)
    await user.click(screen.getByRole('button', { name: 'Turn assistant on' }));
    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent(/Check the confirmation box/i);
    });
    expect(screen.getByRole('status')).toHaveTextContent('');
    await user.click(screen.getByLabelText(/I want to turn on the optional in-app AI assistant/i));
    await user.click(screen.getByRole('button', { name: 'Turn assistant on' }));
    await waitFor(() => {
      expect(screen.getByRole('status')).toHaveTextContent(/AI assistant enabled/i);
    });
    expect(screen.getByRole('button', { name: 'Turn assistant off' })).toBeInTheDocument();
    expect(fetchMock).toHaveBeenCalled();
  });

  it('offers explicit switch when Test connection reports model unavailable and transfers focus after deleting key', async () => {
    const user = userEvent.setup();
    const savedState = makeAiSettingsPage({
      assistant: {
        enabled: true,
        state: 'ready_on',
        state_label: 'Enabled and ready',
        can_send_requests: true,
      },
      credential: {
        present: true,
        active_source: 'keychain',
        active_source_label: 'macOS Keychain',
        last_four: '7890',
        keychain_present: true,
        keychain_last_four: '7890',
      },
    });

    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = typeof input === 'string' ? input : input.toString();
      if (url === '/api/ui/bootstrap') return jsonResponse({ csrf: 'b'.repeat(64) });
      if (url === '/api/ui/settings/ai') return jsonResponse(savedState);
      if (url === '/api/ui/settings/ai/test' && init?.method === 'POST') {
        return jsonResponse(
          makeAiSettingsPage({
            assistant: savedState.data.assistant,
            credential: savedState.data.credential,
            test_result: {
              ok: false,
              outcome: 'model_unavailable',
              provider: 'openai',
              model: 'gpt-6.2-sol',
              level: 'everyday',
              billable: false,
              message:
                'Your OpenAI key was accepted, but the selected model (gpt-6.2-sol) is not available on this account. Reading Room did not switch models automatically.',
              suggested_level: 'careful',
              suggested_model_id: 'gpt-6.2-astra',
              suggested_model_label: 'Careful (GPT-6.2 Astra)',
              checked_at: '2026-12-06T22:10:00+00:00',
            },
          }),
        );
      }
      if (url === '/api/ui/settings/ai/model' && init?.method === 'POST') {
        const fields = parseFieldsBody(init.body);
        expect(fields.default_level).toBe('careful');
        expect(fields.use_custom_model).toBe('false');
        return jsonResponse(
          makeAiSettingsPage({
            assistant: { ...savedState.data.assistant, default_level: 'careful' },
            credential: savedState.data.credential,
            active_model: {
              provider: 'openai',
              level: 'careful',
              level_label: 'Careful',
              model_id: 'gpt-6.2-astra',
              display_name: 'GPT-6.2 Astra',
              is_custom: false,
              pricing_mode: 'curated',
              input_usd_per_million: '8.00',
              output_usd_per_million: '40.00',
              conservative_hold_usd: null,
              price_check_date: '2026-12-06',
              tool_support_confirmed: true,
            },
            message: 'Saved default level: Careful (GPT-6.2 Astra).',
          }),
        );
      }
      if (url === '/api/ui/settings/ai/key/delete' && init?.method === 'POST') {
        return jsonResponse(
          makeAiSettingsPage({
            assistant: {
              ...savedState.data.assistant,
              default_level: 'careful',
              state: 'enabled_no_key',
              state_label: 'Enabled, waiting for an API key',
              can_send_requests: false,
            },
            credential: {
              present: false,
              active_source: 'none',
              active_source_label: 'Not configured',
              last_four: null,
              keychain_present: false,
              keychain_last_four: null,
            },
            message: 'Removed the OpenAI API key from macOS Keychain.',
          }),
        );
      }
      throw new Error(`Unexpected fetch: ${url}`);
    });

    renderPage();
    await screen.findByRole('heading', { level: 1, name: /AI assistant settings/i });

    await user.click(screen.getByRole('button', { name: 'Test connection' }));
    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent(/did not switch models automatically/i);
    });

    const switchBtn = screen.getByRole('button', {
      name: /Switch to Careful \(GPT-6\.2 Astra\)/i,
    });
    await user.click(switchBtn);
    await waitFor(() => {
      expect(screen.getByRole('status')).toHaveTextContent(
        /Saved default level: Careful \(GPT-6\.2 Astra\)/i,
      );
    });

    const deleteBtn = screen.getByRole('button', { name: 'Delete saved Keychain key' });
    await user.click(deleteBtn);
    await waitFor(() => {
      expect(screen.getByRole('status')).toHaveTextContent(/Removed the OpenAI API key/i);
    });
    expect(screen.queryByRole('button', { name: 'Delete saved Keychain key' })).toBeNull();
    expect(document.activeElement).toBe(screen.getByLabelText('OpenAI API key'));
  });

  it('refreshes untouched model controls on background refetch while preserving unsaved user edits and Keychain-error fallback notice', async () => {
    const user = userEvent.setup();
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = typeof input === 'string' ? input : input.toString();
      if (url === '/api/ui/bootstrap') return jsonResponse({ csrf: 'c'.repeat(64) });
      if (url === '/api/ui/settings/ai') {
        return jsonResponse(
          makeAiSettingsPage({
            credential: {
              present: false,
              active_source: 'none',
              active_source_label: 'macOS Keychain unavailable',
              keychain_error: 'Could not read macOS Keychain.',
              fallback_present: true,
              fallback_source: 'env',
              fallback_source_label: 'OPENAI_API_KEY environment variable',
              fallback_last_four: '5555',
            },
          }),
        );
      }
      throw new Error(`Unexpected fetch: ${url}`);
    });

    const { queryClient } = renderPage();
    await screen.findByRole('heading', { level: 1, name: /AI assistant settings/i });

    // Keychain error must NOT claim fallback is active
    expect(screen.getByText(/does not switch to it automatically/i)).toBeInTheDocument();
    expect(screen.queryByText(/Using the power-user fallback/i)).toBeNull();

    const everydayRadio = screen.getByRole('radio', { name: /^Everyday/i });
    const carefulRadio = screen.getByRole('radio', { name: /^Careful/i });
    expect(everydayRadio).toBeChecked();
    expect(carefulRadio).not.toBeChecked();

    // Background refetch updates untouched controls when server state changes (e.g. via CLI)
    act(() => {
      queryClient.setQueryData(
        pageKey('/settings/ai'),
        makeAiSettingsPage({
          assistant: { default_level: 'careful' },
        }),
      );
    });
    await waitFor(() => {
      expect(carefulRadio).toBeChecked();
    });

    // Once user edits a control, subsequent background refetches preserve the unsaved draft
    await user.click(everydayRadio);
    expect(everydayRadio).toBeChecked();
    act(() => {
      queryClient.setQueryData(
        pageKey('/settings/ai'),
        makeAiSettingsPage({
          assistant: {
            default_level: 'careful',
            custom_model: {
              model_id: 'gpt-6-luna',
              pricing_mode: 'conservative_hold',
              input_usd_per_million: null,
              output_usd_per_million: null,
              conservative_hold_accepted: true,
              conservative_hold_usd: '0.50',
            },
          },
        }),
      );
    });
    await waitFor(() => {
      expect(everydayRadio).toBeChecked();
    });
    expect(carefulRadio).not.toBeChecked();
  });

  it('preserves newer edits typed while Keychain save or model save is in flight', async () => {
    const user = userEvent.setup();
    let resolveKeySave: ((response: Response) => void) | null = null;
    let resolveModelSave: ((response: Response) => void) | null = null;

    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = typeof input === 'string' ? input : input.toString();
      if (url === '/api/ui/bootstrap') return jsonResponse({ csrf: 'd'.repeat(64) });
      if (url === '/api/ui/settings/ai') return jsonResponse(makeAiSettingsPage());
      if (url === '/api/ui/settings/ai/key' && init?.method === 'POST') {
        return new Promise<Response>((resolve) => {
          resolveKeySave = resolve;
        });
      }
      if (url === '/api/ui/settings/ai/model' && init?.method === 'POST') {
        return new Promise<Response>((resolve) => {
          resolveModelSave = resolve;
        });
      }
      throw new Error(`Unexpected fetch: ${url}`);
    });

    const { queryClient } = renderPage();
    await screen.findByRole('heading', { level: 1, name: /AI assistant settings/i });

    // 1. Keychain save in flight: newer key text typed before resolution is NOT wiped
    const keyInput = screen.getByLabelText('OpenAI API key');
    await user.type(keyInput, 'synthetic-first-key-1111');
    await user.click(screen.getByRole('button', { name: 'Save key to Keychain' }));
    await waitFor(() => {
      expect(resolveKeySave).not.toBeNull();
    });

    await user.clear(keyInput);
    await user.type(keyInput, 'synthetic-newer-key-2222');

    act(() => {
      resolveKeySave?.(
        jsonResponse(
          makeAiSettingsPage({
            credential: {
              present: true,
              active_source: 'keychain',
              active_source_label: 'macOS Keychain',
              last_four: '1111',
              keychain_present: true,
              keychain_last_four: '1111',
            },
            message: 'Saved your OpenAI API key to macOS Keychain (ending in 1111).',
          }),
        ),
      );
    });
    await waitFor(() => {
      expect(screen.getByRole('status')).toHaveTextContent(/ending in 1111/i);
    });
    expect(keyInput).toHaveValue('synthetic-newer-key-2222');

    // 2. Model save in flight: newer model edit made before resolution is preserved
    const everydayRadio = screen.getByRole('radio', { name: /^Everyday/i });
    const carefulRadio = screen.getByRole('radio', { name: /^Careful/i });
    await user.click(carefulRadio);
    await user.click(screen.getByRole('button', { name: 'Save model choice' }));
    await waitFor(() => {
      expect(resolveModelSave).not.toBeNull();
    });

    // User changes mind back to Everyday while Careful save is still in flight
    await user.click(everydayRadio);
    expect(everydayRadio).toBeChecked();

    act(() => {
      resolveModelSave?.(
        jsonResponse(
          makeAiSettingsPage({
            assistant: { default_level: 'careful' },
            active_model: {
              provider: 'openai',
              level: 'careful',
              level_label: 'Careful',
              model_id: 'gpt-6.2-astra',
              display_name: 'GPT-6.2 Astra',
              is_custom: false,
              pricing_mode: 'curated',
              input_usd_per_million: '8.00',
              output_usd_per_million: '40.00',
              conservative_hold_usd: null,
              price_check_date: '2026-12-06',
              tool_support_confirmed: true,
            },
            message: 'Saved default level: Careful (GPT-6.2 Astra).',
          }),
        ),
      );
    });
    await waitFor(() => {
      expect(screen.getByRole('status')).toHaveTextContent(/Saved default level: Careful/i);
    });
    expect(everydayRadio).toBeChecked();
    expect(carefulRadio).not.toBeChecked();

    // Even a subsequent background refetch keeps the unsaved Everyday edit intact
    act(() => {
      queryClient.setQueryData(
        pageKey('/settings/ai'),
        makeAiSettingsPage({ assistant: { default_level: 'careful' } }),
      );
    });
    await waitFor(() => {
      expect(everydayRadio).toBeChecked();
    });
  });

  it('switches across OpenAI, Claude, and Gemini, shows Gemini free-tier training caveat and terms link, and clears drafts on switch', async () => {
    const user = userEvent.setup();
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = typeof input === 'string' ? input : input.toString();
      if (url === '/api/ui/bootstrap') return jsonResponse({ csrf: 'e'.repeat(64) });
      if (url === '/api/ui/settings/ai') return jsonResponse(makeAiSettingsPage());
      if (url === '/api/ui/settings/ai/model' && init?.method === 'POST') {
        const fields = parseFieldsBody(init.body);
        if (fields.provider === 'gemini') {
          return jsonResponse(
            makeAiSettingsPage({
              assistant: {
                provider: 'gemini',
                default_level: 'everyday',
                enabled: false,
                state: 'not_configured',
                state_label: 'Off · No API key configured',
              },
              active_model: {
                provider: 'gemini',
                level: 'everyday',
                level_label: 'Everyday',
                model_id: 'gemini-4-hydrogen',
                display_name: 'Gemini 4 Hydrogen',
                is_custom: false,
                pricing_mode: 'curated',
                input_usd_per_million: '1.50',
                output_usd_per_million: '7.50',
                conservative_hold_usd: null,
                price_check_date: '2026-12-07',
                tool_support_confirmed: true,
              },
              credential: {
                provider: 'gemini',
                present: false,
                active_source: 'none',
                active_source_label: 'Not configured',
                last_four: null,
                keychain_available: true,
                keychain_present: false,
              },
              message: 'Switched provider to Gemini (Everyday — Gemini 4 Hydrogen).',
            }),
          );
        }
        if (fields.provider === 'claude') {
          return jsonResponse(
            makeAiSettingsPage({
              assistant: {
                provider: 'claude',
                default_level: 'everyday',
                enabled: false,
                state: 'not_configured',
                state_label: 'Off · No API key configured',
              },
              active_model: {
                provider: 'claude',
                level: 'everyday',
                level_label: 'Everyday',
                model_id: 'claude-sonnet-5-5',
                display_name: 'Claude Sonnet 5.5',
                is_custom: false,
                pricing_mode: 'curated',
                input_usd_per_million: '2.00',
                output_usd_per_million: '10.00',
                conservative_hold_usd: null,
                price_check_date: '2026-12-07',
                tool_support_confirmed: true,
              },
              credential: {
                provider: 'claude',
                present: false,
                active_source: 'none',
                active_source_label: 'Not configured',
                last_four: null,
                keychain_available: true,
                keychain_present: false,
              },
              message: 'Switched provider to Claude (Everyday — Claude Sonnet 5.5).',
            }),
          );
        }
      }
      throw new Error(`Unexpected fetch: ${url}`);
    });

    renderPage();
    await screen.findByRole('heading', { level: 1, name: /AI assistant settings/i });

    const openaiBtn = screen.getByRole('button', { name: /OpenAI/i });
    const claudeBtn = screen.getByRole('button', { name: /Claude/i });
    const geminiBtn = screen.getByRole('button', { name: /Gemini/i });
    expect(openaiBtn).toHaveAttribute('aria-pressed', 'true');
    expect(claudeBtn).toHaveAttribute('aria-pressed', 'false');
    expect(geminiBtn).toHaveAttribute('aria-pressed', 'false');

    // Type an unsaved key draft on OpenAI, then switch to Gemini — draft must clear
    await user.type(screen.getByLabelText('OpenAI API key'), 'draft-not-for-gemini');
    await user.click(geminiBtn);

    await waitFor(() => {
      expect(screen.getByRole('status')).toHaveTextContent(/Switched provider to Gemini/i);
    });
    expect(geminiBtn).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByLabelText('Gemini API key')).toHaveValue('');
    expect(screen.getByText(/Free-tier training caveat for Gemini/i)).toBeInTheDocument();
    const geminiTerms = screen.getByRole('link', { name: /Read Gemini’s data-use terms/i });
    expect(geminiTerms).toHaveAttribute('href', 'https://ai.google.dev/gemini-api/terms');
    expect(screen.getByRole('radio', { name: /Everyday.*gemini-4-hydrogen/i })).toBeInTheDocument();
    expect(screen.getByRole('radio', { name: /Careful.*gemini-4-carbon/i })).toBeInTheDocument();

    // Switch to Claude and confirm curated models & terms URL update
    await user.click(claudeBtn);
    await waitFor(() => {
      expect(screen.getByRole('status')).toHaveTextContent(/Switched provider to Claude/i);
    });
    expect(claudeBtn).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByLabelText('Claude API key')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: /Read Claude’s data-use terms/i })).toHaveAttribute(
      'href',
      'https://www.anthropic.com/legal/commercial-terms',
    );
    expect(screen.getByRole('radio', { name: /Everyday.*claude-sonnet-5-5/i })).toBeInTheDocument();
    expect(screen.getByRole('radio', { name: /Careful.*claude-opus-5-5/i })).toBeInTheDocument();
  });

  it('locks key editing while switching providers, scopes drafts and consent to the active provider, and handles provider-mismatch consent rejection', async () => {
    const user = userEvent.setup();
    let resolveProviderSwitch: ((response: Response) => void) | null = null;
    const consentPayloads: Record<string, string>[] = [];

    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = typeof input === 'string' ? input : input.toString();
      if (url === '/api/ui/bootstrap') return jsonResponse({ csrf: 'f'.repeat(64) });
      if (url === '/api/ui/settings/ai') {
        return jsonResponse(
          makeAiSettingsPage({
            assistant: { state: 'ready_off', state_label: 'Key ready · Assistant is off' },
            credential: {
              present: true,
              active_source: 'keychain',
              active_source_label: 'macOS Keychain',
              last_four: '7890',
              keychain_present: true,
              keychain_last_four: '7890',
            },
          }),
        );
      }
      if (url === '/api/ui/settings/ai/model' && init?.method === 'POST') {
        return new Promise<Response>((resolve) => {
          resolveProviderSwitch = resolve;
        });
      }
      if (url === '/api/ui/settings/ai/consent' && init?.method === 'POST') {
        consentPayloads.push(parseFieldsBody(init.body));
        return jsonResponse(
          {
            error:
              'The selected AI provider changed from OpenAI to Gemini. Reload the page and review Gemini’s billing and data-use terms before turning the AI assistant on.',
          },
          400,
        );
      }
      throw new Error(`Unexpected fetch: ${url}`);
    });

    const { queryClient } = renderPage();
    await screen.findByRole('heading', { level: 1, name: /AI assistant settings/i });

    // 1. Submitting consent binds expected_provider='openai'; a 400 mismatch clears the checkbox
    const consentBox = screen.getByLabelText(/I want to turn on the optional in-app AI assistant/i);
    await user.click(consentBox);
    expect(consentBox).toBeChecked();
    await user.click(screen.getByRole('button', { name: 'Turn assistant on' }));
    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent(/changed from OpenAI to Gemini/i);
    });
    expect(consentPayloads).toHaveLength(1);
    expect(consentPayloads[0]?.expected_provider).toBe('openai');
    expect(consentBox).not.toBeChecked();

    // 2. While switching providers, key input / show-key / consent checkbox are disabled,
    //    and once resolved, drafts never carry over to the new provider.
    const keyInput = screen.getByLabelText(/Replace OpenAI API key/i);
    const showKeyCheckbox = screen.getByLabelText('Show key while typing');
    await user.type(keyInput, 'synthetic-openai-draft-1234');
    await user.click(showKeyCheckbox);
    expect(keyInput).toHaveValue('synthetic-openai-draft-1234');
    expect(showKeyCheckbox).toBeChecked();

    await user.click(screen.getByRole('button', { name: /Gemini/i }));
    await waitFor(() => {
      expect(resolveProviderSwitch).not.toBeNull();
    });
    expect(keyInput).toBeDisabled();
    expect(showKeyCheckbox).toBeDisabled();
    expect(consentBox).toBeDisabled();

    act(() => {
      resolveProviderSwitch?.(
        jsonResponse(
          makeAiSettingsPage({
            assistant: {
              provider: 'gemini',
              default_level: 'everyday',
              enabled: false,
              state: 'not_configured',
              state_label: 'Off · No API key configured',
            },
            active_model: {
              provider: 'gemini',
              level: 'everyday',
              level_label: 'Everyday',
              model_id: 'gemini-4-hydrogen',
              display_name: 'Gemini 4 Hydrogen',
              is_custom: false,
              pricing_mode: 'curated',
              input_usd_per_million: '1.50',
              output_usd_per_million: '7.50',
              conservative_hold_usd: null,
              price_check_date: '2026-12-07',
              tool_support_confirmed: true,
            },
            credential: {
              provider: 'gemini',
              present: false,
              active_source: 'none',
              active_source_label: 'Not configured',
              last_four: null,
              keychain_available: true,
              keychain_present: false,
            },
            message: 'Switched provider to Gemini (Everyday — Gemini 4 Hydrogen).',
          }),
        ),
      );
    });
    await waitFor(() => {
      expect(screen.getByLabelText('Gemini API key')).toBeEnabled();
    });
    expect(screen.getByLabelText('Gemini API key')).toHaveValue('');
    expect(screen.getByLabelText('Show key while typing')).not.toBeChecked();

    // 3. Even a background refetch switching providers clears unsaved key drafts & consent immediately,
    //    and switching back does NOT resurrect an abandoned draft.
    await user.type(screen.getByLabelText('Gemini API key'), 'synthetic-gemini-draft-9876');
    await user.click(screen.getByLabelText(/I want to turn on the optional in-app AI assistant/i));
    act(() => {
      queryClient.setQueryData(
        pageKey('/settings/ai'),
        makeAiSettingsPage({
          assistant: { provider: 'claude', default_level: 'everyday', enabled: false },
          active_model: {
            provider: 'claude',
            level: 'everyday',
            level_label: 'Everyday',
            model_id: 'claude-sonnet-5-5',
            display_name: 'Claude Sonnet 5.5',
            is_custom: false,
            pricing_mode: 'curated',
            input_usd_per_million: '2.00',
            output_usd_per_million: '10.00',
            conservative_hold_usd: null,
            price_check_date: '2026-12-07',
            tool_support_confirmed: true,
          },
          credential: { provider: 'claude', present: false, keychain_available: true },
        }),
      );
    });
    await waitFor(() => {
      expect(screen.getByLabelText('Claude API key')).toHaveValue('');
    });
    expect(
      screen.getByLabelText(/I want to turn on the optional in-app AI assistant/i),
    ).not.toBeChecked();

    // Switching back to Gemini must NOT resurrect the abandoned Gemini draft
    act(() => {
      queryClient.setQueryData(
        pageKey('/settings/ai'),
        makeAiSettingsPage({
          assistant: { provider: 'gemini', default_level: 'everyday', enabled: false },
          credential: { provider: 'gemini', present: false, keychain_available: true },
        }),
      );
    });
    await waitFor(() => {
      expect(screen.getByLabelText('Gemini API key')).toHaveValue('');
    });
  });

  it('accepts suggested $10 budget, shows Careful relative cost callout, and saves tool-step cap', async () => {
    const user = userEvent.setup();
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = typeof input === 'string' ? input : input.toString();
      if (url === '/api/ui/bootstrap') return jsonResponse({ csrf: 'c'.repeat(64) });
      if (url === '/api/ui/settings/ai') return jsonResponse(makeAiSettingsPage());
      if (url === '/api/ui/settings/ai/budget' && init?.method === 'POST') {
        const fields = parseFieldsBody(init.body);
        expect(fields.monthly_usd).toBe('10');
        return jsonResponse(
          makeAiSettingsPage({
            budget: {
              accepted: true,
              accepted_at: '2026-12-07T01:00:00+00:00',
              summary_text: 'AI assistant this month: $0.00 of $10',
              can_spend: true,
              can_raise: true,
              paused_reason: null,
            },
            message: 'Saved AI assistant monthly budget: $10 per month (America/Chicago).',
          }),
        );
      }
      if (url === '/api/ui/settings/ai/step-cap' && init?.method === 'POST') {
        const fields = parseFieldsBody(init.body);
        expect(fields.tool_step_cap).toBe('12');
        return jsonResponse(
          makeAiSettingsPage({
            budget: {
              accepted: true,
              accepted_at: '2026-12-07T01:00:00+00:00',
              summary_text: 'AI assistant this month: $0.00 of $10',
              can_spend: true,
              can_raise: true,
              paused_reason: null,
              tool_step_cap: 12,
            },
            message: 'Saved tool-step cap: 12 steps per question.',
          }),
        );
      }
      throw new Error(`Unexpected fetch: ${url}`);
    });

    renderPage();
    await screen.findByRole('heading', { level: 1, name: /AI assistant settings/i });

    // Suggested $10 budget form is pre-filled and explicitly accepted
    expect(screen.getByLabelText('Assistant monthly limit (USD)')).toHaveValue('10');
    await user.click(screen.getByRole('button', { name: 'Accept assistant monthly budget' }));
    await waitFor(() =>
      expect(screen.getByRole('status')).toHaveTextContent(
        /Saved AI assistant monthly budget: \$10/i,
      ),
    );
    expect(
      screen.getAllByText('AI assistant this month: $0.00 of $10').length,
    ).toBeGreaterThanOrEqual(1);

    // Switching to Careful reveals the derived relative cost callout
    expect(screen.queryByText(/Relative cost of Careful:/i)).toBeNull();
    await user.click(screen.getByRole('radio', { name: /^Careful/i }));
    const callout = screen
      .getByText(/Relative cost of Careful:/i)
      .closest('.ai-careful-cost-callout');
    expect(callout).not.toBeNull();
    expect(callout).toHaveTextContent(/about 4× the cost per message/i);

    // Configuring tool-step cap submits and updates displayed status
    const capInput = screen.getByLabelText('Maximum tool steps per question (1–20)');
    await user.clear(capInput);
    await user.type(capInput, '12');
    await user.click(screen.getByRole('button', { name: 'Save tool-step limit' }));
    await waitFor(() =>
      expect(screen.getByRole('status')).toHaveTextContent(/Saved tool-step cap: 12 steps/i),
    );
    expect(screen.getByText('12 steps per question')).toBeInTheDocument();
  });

  it('preserves mid-flight edits in the accepted-budget editor and clears stale status on threshold announcement', async () => {
    const user = userEvent.setup();
    let resolveBudgetSave: ((response: Response) => void) | null = null;

    const acceptedInitial = makeAiSettingsPage({
      budget: {
        accepted: true,
        accepted_at: '2026-12-07T01:00:00+00:00',
        base_monthly_usd: '10',
        effective_limit_usd: '10',
        timezone: 'America/Chicago',
        summary_text: 'AI assistant this month: $1.00 of $10',
        can_spend: true,
        can_raise: true,
        paused_reason: null,
      },
    });

    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = typeof input === 'string' ? input : input.toString();
      if (url === '/api/ui/bootstrap') return jsonResponse({ csrf: 'e'.repeat(64) });
      if (url === '/api/ui/settings/ai') return jsonResponse(acceptedInitial);
      if (url === '/api/ui/settings/ai/budget' && init?.method === 'POST') {
        return new Promise<Response>((resolve) => {
          resolveBudgetSave = resolve;
        });
      }
      throw new Error(`Unexpected fetch: ${url}`);
    });

    const { queryClient } = renderPage();
    await screen.findByRole('heading', { level: 1, name: /AI assistant settings/i });

    // Open the accepted-budget editor and start a save
    await user.click(screen.getByText('Change ongoing monthly budget or accounting timezone'));
    const limitInput = screen.getByLabelText('Ongoing monthly limit (USD)');
    const tzInput = screen.getByLabelText('Accounting timezone (IANA)');
    await user.clear(limitInput);
    await user.type(limitInput, '20');
    await user.click(screen.getByRole('button', { name: 'Save monthly budget' }));
    await waitFor(() => expect(resolveBudgetSave).not.toBeNull());

    // Keep typing newer edits while the first save is still in flight
    await user.clear(limitInput);
    await user.type(limitInput, '35');
    await user.clear(tzInput);
    await user.type(tzInput, 'Europe/London');

    act(() => {
      resolveBudgetSave?.(
        jsonResponse(
          makeAiSettingsPage({
            budget: {
              accepted: true,
              accepted_at: '2026-12-07T01:00:00+00:00',
              base_monthly_usd: '20',
              effective_limit_usd: '20',
              timezone: 'America/Chicago',
              summary_text: 'AI assistant this month: $1.00 of $20',
              can_spend: true,
              can_raise: true,
              paused_reason: null,
            },
            message: 'Saved AI assistant monthly budget: $20 per month (America/Chicago).',
          }),
        ),
      );
    });

    await waitFor(() =>
      expect(screen.getByRole('status')).toHaveTextContent(
        /Saved AI assistant monthly budget: \$20/i,
      ),
    );
    // Mid-flight edits MUST survive and the <details> disclosure MUST stay open
    expect(limitInput).toHaveValue('35');
    expect(tzInput).toHaveValue('Europe/London');
    expect(limitInput.closest('details')).toHaveAttribute('open');

    // When a passive threshold update arrives, statusMessage is cleared so aria-atomic="true" does not concatenate stale status
    act(() => {
      queryClient.setQueryData(
        pageKey('/settings/ai'),
        makeAiSettingsPage({
          budget: {
            accepted: true,
            accepted_at: '2026-12-07T01:00:00+00:00',
            base_monthly_usd: '20',
            effective_limit_usd: '20',
            spent_or_reserved_usd: '16.50',
            remaining_usd: '3.50',
            spent_display: '$16.50',
            limit_display: '$20',
            remaining_display: '$3.50',
            percent_used: 82.5,
            threshold_level: 'warning_80',
            summary_text: 'AI assistant this month: $16.50 of $20',
            announcement_text:
              'AI assistant monthly budget has reached 80%: $16.50 of $20 used this month.',
            announcement_key: '2026-12:20:warning_80',
            can_spend: true,
            can_raise: true,
            paused_reason: null,
          },
        }),
      );
    });
    await waitFor(() =>
      expect(screen.getByRole('status')).toHaveTextContent(/reached 80%: \$16\.50 of \$20/i),
    );
    expect(screen.getByRole('status')).not.toHaveTextContent(/Saved AI assistant monthly budget/i);
  });

  it('keeps assistant disable and key deletion operable when the budget ledger is unavailable', async () => {
    const user = userEvent.setup();
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = typeof input === 'string' ? input : input.toString();
      if (url === '/api/ui/bootstrap') return jsonResponse({ csrf: 'f'.repeat(64) });
      if (url === '/api/ui/settings/ai') {
        return jsonResponse(
          makeAiSettingsPage({
            assistant: { enabled: true, state: 'ready_on', state_label: 'Enabled and ready' },
            credential: {
              present: true,
              active_source: 'keychain',
              active_source_label: 'macOS Keychain',
              last_four: '9999',
              keychain_present: true,
              keychain_last_four: '9999',
            },
            budget: {
              accepted: false,
              can_spend: false,
              can_raise: false,
              unavailable: true,
              error: 'Assistant cost ledger contains a corrupt record.',
              summary_text: 'AI assistant monthly budget unavailable',
            },
          }),
        );
      }
      if (url === '/api/ui/settings/ai/consent' && init?.method === 'POST') {
        return jsonResponse(
          makeAiSettingsPage({
            assistant: {
              enabled: false,
              state: 'ready_off',
              state_label: 'Key ready · Assistant is off',
            },
            credential: {
              present: true,
              active_source: 'keychain',
              active_source_label: 'macOS Keychain',
              last_four: '9999',
              keychain_present: true,
              keychain_last_four: '9999',
            },
            budget: {
              accepted: false,
              can_spend: false,
              can_raise: false,
              unavailable: true,
              error: 'Assistant cost ledger contains a corrupt record.',
              summary_text: 'AI assistant monthly budget unavailable',
            },
            message: 'AI assistant turned off. No assistant requests can run while it is off.',
          }),
        );
      }
      throw new Error(`Unexpected fetch: ${url}`);
    });

    renderPage();
    await screen.findByRole('heading', { level: 1, name: /AI assistant settings/i });

    expect(screen.getByText(/Budget ledger unavailable:/i)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Accept assistant monthly budget' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Save tool-step limit' })).toBeNull();
    expect(screen.getByRole('button', { name: 'Delete saved Keychain key' })).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: 'Turn assistant off' }));
    await waitFor(() =>
      expect(screen.getByRole('status')).toHaveTextContent(/AI assistant turned off/i),
    );
  });

  it('blocks concurrent budget saves during an in-flight raise and rejects stale raise responses after a newer limit update', async () => {
    const user = userEvent.setup();
    let resolveRaise: ((response: Response) => void) | null = null;
    let budgetPostCount = 0;

    const acceptedTen = makeAiSettingsPage({
      budget: {
        accepted: true,
        accepted_at: '2026-12-07T01:00:00+00:00',
        base_monthly_usd: '10',
        effective_limit_usd: '10',
        limit_display: '$10',
        spent_or_reserved_usd: '1.00',
        spent_display: '$1.00',
        remaining_usd: '9.00',
        remaining_display: '$9.00',
        summary_text: 'AI assistant this month: $1.00 of $10',
        can_spend: true,
        can_raise: true,
        paused_reason: null,
      },
    });

    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = typeof input === 'string' ? input : input.toString();
      if (url === '/api/ui/bootstrap') return jsonResponse({ csrf: 'a'.repeat(64) });
      if (url === '/api/ui/settings/ai') return jsonResponse(acceptedTen);
      if (url === '/api/ui/settings/ai/budget' && init?.method === 'POST') {
        budgetPostCount += 1;
        return jsonResponse(acceptedTen);
      }
      if (url === '/api/assistant/budget/raise' && init?.method === 'POST') {
        return new Promise<Response>((resolve) => {
          resolveRaise = resolve;
        });
      }
      throw new Error(`Unexpected fetch: ${url}`);
    });

    const { queryClient } = renderPage();
    await screen.findByRole('heading', { level: 1, name: /AI assistant settings/i });

    await user.click(screen.getByText('Change ongoing monthly budget or accounting timezone'));
    const saveBudgetBtn = screen.getByRole('button', { name: 'Save monthly budget' });

    // Start a one-click raise ($10 -> $15)
    await user.click(
      screen.getByRole('button', { name: /Raise this month's limit by \$5 \(to \$15\)/i }),
    );
    await waitFor(() => expect(resolveRaise).not.toBeNull());

    // While raise is in flight, page-level budget save is blocked via shared busy guard
    expect(saveBudgetBtn).toHaveAttribute('aria-disabled', 'true');
    await user.click(saveBudgetBtn);
    expect(budgetPostCount).toBe(0);

    // Now simulate a newer $25 budget arriving on the page (e.g. from another tab/refetch)
    act(() => {
      queryClient.setQueryData(
        pageKey('/settings/ai'),
        makeAiSettingsPage({
          budget: {
            accepted: true,
            accepted_at: '2026-12-07T01:00:00+00:00',
            base_monthly_usd: '25',
            effective_limit_usd: '25',
            limit_display: '$25',
            spent_or_reserved_usd: '1.00',
            spent_display: '$1.00',
            remaining_usd: '24.00',
            remaining_display: '$24.00',
            summary_text: 'AI assistant this month: $1.00 of $25',
            can_spend: true,
            can_raise: true,
            paused_reason: null,
          },
        }),
      );
    });
    await waitFor(() => {
      expect(screen.getAllByText('AI assistant this month: $1.00 of $25').length).toBeGreaterThan(
        0,
      );
      expect(saveBudgetBtn).not.toHaveAttribute('aria-disabled');
    });

    // Late resolution of the older $10 -> $15 raise MUST NOT revert the displayed $25 limit
    await act(async () => {
      resolveRaise?.(
        jsonResponse({
          ok: true,
          message: "Raised this month's AI assistant limit by $5 to $15.",
          raise_record: {
            raise_id: 'asst_raise_late',
            period: '2026-12',
            amount_usd: '5',
            previous_limit_usd: '10',
            new_limit_usd: '15',
            reason: "One-click increase of this month's AI assistant limit",
            created_at: '2026-12-07T02:00:00+00:00',
            request_id: 'late_raise_1',
          },
          meter: {
            ...acceptedTen.data.budget,
            effective_limit_usd: '15',
            raised_this_month_usd: '5',
            limit_display: '$15',
            remaining_usd: '14.00',
            remaining_display: '$14.00',
            summary_text: 'AI assistant this month: $1.00 of $15',
          },
        }),
      );
      await new Promise((r) => setTimeout(r, 40));
    });

    expect(screen.getAllByText('AI assistant this month: $1.00 of $25').length).toBeGreaterThan(0);
    expect(screen.queryByText('AI assistant this month: $1.00 of $15')).toBeNull();
  });
});
