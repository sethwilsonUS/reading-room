import { afterEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { pageKey } from '../api';
import { AiSettingsPage } from './AiSettingsPage';

function makeAiSettingsPage(overrides?: {
  assistant?: Record<string, unknown>;
  active_model?: Record<string, unknown>;
  credential?: Record<string, unknown>;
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
        catalog_version: '2026-12-06.1',
        price_check_date: '2026-12-06',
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
        },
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
});
