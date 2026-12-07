import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import {
  parseChatSendResult,
  parseChatStreamEvent,
  parseChatWorkspaceData,
  parsePrivateChatDetail,
  type ChatWorkspaceData,
  type PrivateChatDetail,
  type PrivateChatTurn,
} from '../chatApi';
import { CHAT_PREFERENCES_STORAGE_KEY, syncChatPreferencesFromStorage } from '../chatPreferences';
import { matchChatShortcut } from '../chatShortcuts';
import { resetAssistantBudgetAnnouncements } from '../components/AssistantBudgetMeter';
import { ChatPage } from './ChatPage';

const CHAT_ID_1 = 'chat_11111111111111111111';
const CHAT_ID_2 = 'chat_22222222222222222222';

function makeBudget(overrides: Partial<ChatWorkspaceData['budget']> = {}) {
  return {
    accepted: true,
    accepted_at: '2026-12-07T08:00:00+00:00',
    approval_evidence: 'Synthetic test budget',
    suggested_monthly_usd: '10',
    base_monthly_usd: '10',
    raised_this_month_usd: '0',
    effective_limit_usd: '10',
    spent_or_reserved_usd: '0.12',
    remaining_usd: '9.88',
    spent_display: '$0.12',
    limit_display: '$10',
    remaining_display: '$9.88',
    percent_used: 1.2,
    threshold_level: 'normal' as const,
    at_limit: false,
    can_spend: true,
    paused_reason: null,
    summary_text: 'AI assistant this month: $0.12 of $10',
    announcement_text: null,
    announcement_key: null,
    period: '2026-12',
    timezone: 'UTC',
    timezone_inherited: false,
    resets_at: '2027-01-01T00:00:00+00:00',
    requests: 1,
    actual_tokens: 100,
    uncertain_reservations: 0,
    estimated_holds: 0,
    raises: [],
    suggested_raise_usd: '5',
    can_raise: true,
    tool_step_cap: 8,
    careful_cost_note: 'about 4× the cost per message',
    unavailable: false,
    error: null,
    ...overrides,
  };
}

function makeTurn(overrides: Partial<PrivateChatTurn> = {}): PrivateChatTurn {
  return {
    id: 'turn_11111111111111111111',
    chat_id: CHAT_ID_1,
    turn_index: 1,
    role: 'user',
    content: 'What is a helpful starting question?',
    provider: 'openai',
    model: 'gpt-6.2-sol',
    requested_model: 'gpt-6.2-sol',
    level: 'everyday',
    level_label: 'Everyday',
    instruction_version: 'reading-room-base-v1',
    status: 'completed',
    finish_reason: null,
    request_id: 'chat_req_1',
    usage: null,
    cost_usd: null,
    cost_basis: null,
    outgoing_check: null,
    has_restored_withheld: false,
    created_at: '2026-12-07T15:14:00+00:00',
    ...overrides,
  };
}

function makeChatDetail(overrides: Partial<PrivateChatDetail> = {}): PrivateChatDetail {
  return {
    id: CHAT_ID_1,
    home_kind: 'private',
    title: 'Morning notes',
    title_custom: true,
    level: 'everyday',
    level_label: 'Everyday',
    turn_count: 2,
    belongs_to_work_record: false,
    deletable: true,
    created_at: '2026-12-07T15:10:00+00:00',
    updated_at: '2026-12-07T15:15:00+00:00',
    turns: [
      makeTurn(),
      makeTurn({
        id: 'turn_22222222222222222222',
        turn_index: 2,
        role: 'assistant',
        content: 'Start by framing the central tension.\n\nThen trace how each theme develops.',
        finish_reason: 'stop',
        cost_usd: '0.0012',
        cost_basis: 'actual',
        created_at: '2026-12-07T15:15:00+00:00',
      }),
    ],
    ...overrides,
  };
}

function makeWorkspace(overrides: Partial<ChatWorkspaceData> = {}): ChatWorkspaceData {
  const detail = makeChatDetail();
  return {
    chats: [
      {
        id: detail.id,
        home_kind: 'private',
        title: detail.title,
        title_custom: detail.title_custom,
        level: detail.level,
        level_label: detail.level_label,
        turn_count: detail.turns.length,
        belongs_to_work_record: false,
        deletable: true,
        created_at: detail.created_at,
        updated_at: detail.updated_at,
      },
      {
        id: CHAT_ID_2,
        home_kind: 'private',
        title: 'Second draft chat',
        title_custom: true,
        level: 'careful',
        level_label: 'Careful',
        turn_count: 0,
        belongs_to_work_record: false,
        deletable: true,
        created_at: '2026-12-07T14:00:00+00:00',
        updated_at: '2026-12-07T14:00:00+00:00',
      },
    ],
    linked_chats: [],
    linkable_projects: [],
    linkable_courses: [],
    projects_unavailable: false,
    projects_error: '',
    active_chat: null,
    chats_unavailable: false,
    chats_error: '',
    assistant: {
      enabled: true,
      provider: 'openai',
      provider_display_name: 'OpenAI',
      default_level: 'everyday',
      credential_present: true,
      credential_source_label: 'macOS Keychain',
      keychain_error: null,
      can_chat: true,
      blocker_reason: '',
      careful_cost_note: 'about 4× the cost per message',
      level_options: [
        {
          level: 'everyday',
          label: 'Everyday',
          description: 'Fast, inexpensive everyday chat.',
          model_id: 'gpt-6.2-sol',
          display_name: 'GPT-6.2 Sol',
          input_usd_per_million: '2.00',
          output_usd_per_million: '10.00',
          cost_note: null,
        },
        {
          level: 'careful',
          label: 'Careful',
          description: 'Strongest reasoning model.',
          model_id: 'gpt-6.2-astra',
          display_name: 'GPT-6.2 Astra',
          input_usd_per_million: '8.00',
          output_usd_per_million: '40.00',
          cost_note: 'about 4× the cost per message',
        },
      ],
      instruction_version: 'reading-room-base-v1',
      instruction_doc_path: 'docs/assistant-instructions.md',
      catalog_version: '2026-12-06',
    },
    budget: makeBudget(),
    ...overrides,
  };
}

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

function ndjsonResponse(events: unknown[]): Response {
  const payload = events.map((ev) => JSON.stringify(ev)).join('\n') + '\n';
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      const encoder = new TextEncoder();
      for (const ev of events) {
        controller.enqueue(encoder.encode(JSON.stringify(ev) + '\n'));
      }
      controller.close();
    },
  });
  return new Response(stream, {
    status: 200,
    headers: { 'Content-Type': 'application/x-ndjson', 'X-Payload-Length': String(payload.length) },
  });
}

function renderChat(initialPath = '/chat') {
  return render(
    <MemoryRouter initialEntries={[initialPath]}>
      <Routes>
        <Route path="/chat" element={<ChatPage />} />
        <Route path="/chat/:chatId" element={<ChatPage />} />
        <Route path="/settings/ai" element={<h1>AI assistant settings</h1>} />
      </Routes>
    </MemoryRouter>,
  );
}

describe('chatApi runtime validation guards', () => {
  it('rejects missing or wrong-typed required fields at runtime boundaries', () => {
    expect(() => parsePrivateChatDetail({ id: CHAT_ID_1, title: 'x' }, 200)).toThrow();
    expect(() =>
      parseChatWorkspaceData(
        { chats: [], assistant: { enabled: 'yes' }, budget: makeBudget() },
        200,
      ),
    ).toThrow();
    expect(() => parseChatSendResult({ status: 'unknown_status' }, 200)).toThrow();
    expect(() => parseChatStreamEvent({ type: 'delta', text: 123 })).toThrow();
  });
});

describe('matchChatShortcut non-VoiceOver keyboard shortcuts', () => {
  it('matches non-VoiceOver shortcuts and never intercepts VoiceOver or Speak Selection', () => {
    const base = {
      altKey: true,
      shiftKey: true,
      ctrlKey: false,
      metaKey: false,
      defaultPrevented: false,
      isComposing: false,
      target: document.body,
    };
    expect(matchChatShortcut({ ...base, code: 'KeyL', key: 'L' }, { isBusy: false })).toBe(
      'latest-reply',
    );
    expect(matchChatShortcut({ ...base, code: 'ArrowUp', key: 'ArrowUp' }, { isBusy: false })).toBe(
      'prev-turn',
    );
    expect(
      matchChatShortcut({ ...base, code: 'ArrowDown', key: 'ArrowDown' }, { isBusy: false }),
    ).toBe('next-turn');
    expect(matchChatShortcut({ ...base, code: 'KeyM', key: 'M' }, { isBusy: false })).toBe(
      'focus-composer',
    );
    expect(matchChatShortcut({ ...base, code: 'KeyX', key: 'X' }, { isBusy: true })).toBe('stop');

    // VoiceOver chord (Control+Option) is NEVER intercepted.
    expect(
      matchChatShortcut({ ...base, ctrlKey: true, code: 'KeyL', key: 'L' }, { isBusy: true }),
    ).toBeNull();
    // macOS Speak Selection (Option+Escape) is NEVER intercepted.
    expect(
      matchChatShortcut(
        {
          altKey: true,
          shiftKey: false,
          ctrlKey: false,
          metaKey: false,
          code: 'Escape',
          key: 'Escape',
          defaultPrevented: false,
          target: document.body,
        },
        { isBusy: true },
      ),
    ).toBeNull();
    // Plain Escape stops ONLY when busy.
    expect(
      matchChatShortcut(
        {
          altKey: false,
          shiftKey: false,
          ctrlKey: false,
          metaKey: false,
          code: 'Escape',
          key: 'Escape',
          defaultPrevented: false,
          target: document.body,
        },
        { isBusy: true },
      ),
    ).toBe('stop');
    expect(
      matchChatShortcut(
        {
          altKey: false,
          shiftKey: false,
          ctrlKey: false,
          metaKey: false,
          code: 'Escape',
          key: 'Escape',
          defaultPrevented: false,
          target: document.body,
        },
        { isBusy: false },
      ),
    ).toBeNull();
    // Option+Shift+ArrowUp inside textarea is never hijacked.
    const textarea = document.createElement('textarea');
    expect(
      matchChatShortcut(
        { ...base, code: 'ArrowUp', key: 'ArrowUp', target: textarea },
        { isBusy: false },
      ),
    ).toBeNull();
  });
});

describe('ChatPage', () => {
  beforeEach(() => {
    window.localStorage.removeItem(CHAT_PREFERENCES_STORAGE_KEY);
    syncChatPreferencesFromStorage();
    resetAssistantBudgetAnnouncements();
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it('sends all-at-once by default, announces Assistant replied once, selects full reply text, and handles shortcuts & read-aloud', async () => {
    const ws = makeWorkspace();
    const initialDetail = makeChatDetail();
    const updatedDetail = makeChatDetail({
      turn_count: 4,
      turns: [
        ...initialDetail.turns,
        makeTurn({
          id: 'turn_33333333333333333333',
          turn_index: 3,
          role: 'user',
          content: 'Explain how to structure a seminar response.',
          created_at: '2026-12-07T15:16:00+00:00',
        }),
        makeTurn({
          id: 'turn_44444444444444444444',
          turn_index: 4,
          role: 'assistant',
          content: 'Begin with a focused claim.\n\nSupport it with clear textual evidence.',
          finish_reason: 'stop',
          cost_usd: '0.0014',
          cost_basis: 'actual',
          created_at: '2026-12-07T15:17:00+00:00',
        }),
      ],
    });

    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === '/api/ui/bootstrap') return jsonResponse({ csrf: 'a'.repeat(64) });
      if (url === '/api/chat') return jsonResponse(ws);
      if (url === `/api/chat/${CHAT_ID_1}`) return jsonResponse(initialDetail);
      if (url === `/api/chat/${CHAT_ID_1}/messages/stream`) {
        return ndjsonResponse([
          {
            type: 'tool_step',
            stage: 'tool_step',
            step_number: 1,
            step_limit: 8,
            active_ceiling: 8,
            tool_name: 'search_library',
            message: 'Step 1 of 8: Searching your library (exact) for “seminar”',
          },
          { type: 'delta', text: 'Begin with a focused claim.' },
          {
            type: 'done',
            request_id: 'chat_req_test',
            chat: updatedDetail,
            user_turn: updatedDetail.turns[2],
            assistant_turn: updatedDetail.turns[3],
            budget: makeBudget({ spent_or_reserved_usd: '0.13', spent_display: '$0.13' }),
            settlement: null,
            message: 'Assistant replied.',
          },
        ]);
      }
      throw new Error(`Unexpected fetch: ${url}`);
    });
    vi.stubGlobal('fetch', fetchMock);

    // Stub on-device speechSynthesis
    const spoken: string[] = [];
    const speakMock = vi.fn((utt: SpeechSynthesisUtterance) => {
      spoken.push(utt.text);
    });
    const cancelMock = vi.fn();
    vi.stubGlobal('speechSynthesis', {
      speak: speakMock,
      cancel: cancelMock,
      resume: vi.fn(),
      paused: false,
      getVoices: () => [
        {
          voiceURI: 'local-en',
          name: 'Samantha',
          lang: 'en-US',
          localService: true,
          default: true,
        },
      ],
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    });
    vi.stubGlobal(
      'SpeechSynthesisUtterance',
      class MockUtterance {
        text: string;
        voice: unknown = null;
        rate = 1;
        onend: (() => void) | null = null;
        onerror: (() => void) | null = null;
        constructor(t: string) {
          this.text = t;
        }
      },
    );

    const user = userEvent.setup();
    renderChat();

    // Permanently mounted role="status" exists immediately.
    const statusRegion = screen.getByRole('status');
    expect(statusRegion).toBeInTheDocument();

    await screen.findByText('Start by framing the central tension.');
    // Careful cost note visible.
    expect(screen.getAllByText(/about 4× the cost per message/i).length).toBeGreaterThanOrEqual(1);
    // Reply delivery defaults to all-at-once and layout defaults to full-page.
    expect(screen.getByLabelText('Reply delivery')).toHaveValue('all-at-once');
    expect(screen.getByLabelText('Page layout')).toHaveValue('full-page');

    // Plain Enter inside textarea does NOT submit (dictation-friendly).
    const composer = screen.getByLabelText('Message');
    await user.type(composer, 'Explain how to structure a seminar response.{enter}');
    expect(fetchMock).not.toHaveBeenCalledWith(
      `/api/chat/${CHAT_ID_1}/messages/stream`,
      expect.anything(),
    );

    await user.click(screen.getByRole('button', { name: 'Send' }));
    await screen.findByText('Begin with a focused claim.');
    await waitFor(() => {
      expect(statusRegion).toHaveTextContent('Assistant replied.');
    });

    // Select reply selects the full reply body text for Option+Esc Speak Selection.
    const selectButtons = screen.getAllByRole('button', { name: /Select reply:/i });
    await user.click(selectButtons[selectButtons.length - 1]);
    const selectedText = window.getSelection()?.toString() ?? '';
    expect(selectedText).toContain('Begin with a focused claim.');
    expect(selectedText).toContain('Support it with clear textual evidence.');
    await waitFor(() => {
      expect(statusRegion).toHaveTextContent(/Reply selected\. Press Option\+Escape/i);
    });

    // Read aloud uses local voice.
    const readAloudButtons = screen.getAllByRole('button', { name: /Read aloud:/i });
    await user.click(readAloudButtons[readAloudButtons.length - 1]);
    expect(speakMock).toHaveBeenCalled();
    expect(spoken[0]).toContain('Begin with a focused claim.');

    // Keyboard shortcuts: Alt+Shift+L jumps to latest reply; Alt+Shift+M returns to composer.
    await act(async () => {
      fireEvent.keyDown(window, { altKey: true, shiftKey: true, code: 'KeyL', key: 'L' });
    });
    expect(document.activeElement?.tagName).toBe('H3');
    expect(document.activeElement?.textContent).toMatch(/^Assistant, Everyday,/);

    await act(async () => {
      fireEvent.keyDown(window, { altKey: true, shiftKey: true, code: 'ArrowUp', key: 'ArrowUp' });
    });
    expect(document.activeElement?.textContent).toMatch(/^You,/);

    await act(async () => {
      fireEvent.keyDown(window, { altKey: true, shiftKey: true, code: 'KeyM', key: 'M' });
    });
    expect(document.activeElement).toBe(composer);
  });

  it('supports opt-in streaming without announcing fragments and supports outgoing-check withhold/remove (zero send anyway)', async () => {
    const ws = makeWorkspace();
    const initialDetail = makeChatDetail({ turns: [], turn_count: 0 });
    const afterWithhold = makeChatDetail({
      turn_count: 2,
      turns: [
        makeTurn({
          content: 'Discuss [Quotation 1, kept on this computer].',
          outgoing_check: { withheld_count: 1, removed_count: 0 },
        }),
        makeTurn({
          id: 'turn_99999999999999999999',
          turn_index: 2,
          role: 'assistant',
          content: 'Streamed reply alpha beta.',
        }),
      ],
    });

    const receivedPayloads: Array<Record<string, unknown>> = [];
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === '/api/ui/bootstrap') return jsonResponse({ csrf: 'b'.repeat(64) });
      if (url === '/api/chat') return jsonResponse(ws);
      if (url === `/api/chat/${CHAT_ID_1}`) return jsonResponse(initialDetail);
      if (url === `/api/chat/${CHAT_ID_1}/messages/stream`) {
        const body = JSON.parse(String(init?.body ?? '{}')) as Record<string, unknown>;
        receivedPayloads.push(body);
        if (!body.outgoing_decision) {
          return ndjsonResponse([
            { type: 'status', stage: 'checking', message: 'Checking message…' },
            {
              type: 'outgoing_check_required',
              allow_send_anyway: false,
              request_id: 'chat_req_og',
              outgoing_check: {
                check_id: 'ogc_1',
                match_count: 1,
                allowed_decisions: ['withhold', 'remove'],
                allow_send_anyway: false,
                scope_note: 'Checks indexed Local only sources only.',
                coverage: {
                  scope: 'indexed_local_only_quotations',
                  local_only_work_count: 1,
                  indexed_local_only_work_count: 1,
                  unindexed_local_only_work_count: 0,
                  stale_local_only_work_count: 0,
                  index_available: true,
                  incomplete: false,
                  matches_paraphrase: false,
                  scope_note: 'Checks indexed Local only sources only.',
                  warnings: [],
                },
                matches: [
                  {
                    match_id: 'match_1',
                    number: 1,
                    placeholder: '[Quotation 1, kept on this computer]',
                    match_kind: 'exact',
                    matched_word_count: 10,
                    similarity: 1,
                    alterations_tolerated: [],
                    source: {
                      work_id: 'w1',
                      work_title: 'Northern Canal Chronicles',
                      author: 'Mira Vance',
                      editors: '',
                      contributor_role: 'author',
                      section_id: 's1',
                      section_title: 'Chapter One',
                      passage_id: 'p1',
                      ai_permission: 'local_only',
                      permission_origin: 'institutional_license',
                      permission_reason: 'Licensed copy',
                    },
                    locator: {
                      rung: 'section',
                      display: 'sec. "Chapter One"',
                      value: 'Chapter One',
                      origin: 'section_heading',
                      origin_label: 'Section heading',
                      uses_page_witness: false,
                      verified: null,
                    },
                    additional_sources: [],
                    span: {
                      start: 8,
                      end: 48,
                      length: 40,
                      area: 'text',
                      paragraph_index: 0,
                      note_id: null,
                      draft_location: 'paragraph 1',
                      segment_start: 8,
                      segment_end: 48,
                      matched_text: 'Velvet lanterns drift slowly across the canal.',
                      matched_text_sha256: 'abc',
                    },
                  },
                ],
              },
            },
          ]);
        }
        return ndjsonResponse([
          { type: 'status', stage: 'waiting', message: 'Waiting for Assistant (Everyday)…' },
          { type: 'status', stage: 'receiving', message: 'Receiving reply…' },
          { type: 'delta', text: 'Streamed reply ' },
          { type: 'delta', text: 'alpha beta.' },
          {
            type: 'done',
            chat: afterWithhold,
            user_turn: afterWithhold.turns[0],
            assistant_turn: afterWithhold.turns[1],
            budget: makeBudget(),
          },
        ]);
      }
      throw new Error(`Unexpected fetch: ${url}`);
    });
    vi.stubGlobal('fetch', fetchMock);

    const user = userEvent.setup();
    renderChat();

    await screen.findByLabelText('Reply delivery');
    await user.selectOptions(screen.getByLabelText('Reply delivery'), 'stream');
    await user.type(
      screen.getByLabelText('Message'),
      'Discuss Velvet lanterns drift slowly across the canal.',
    );
    await user.click(screen.getByRole('button', { name: 'Send' }));

    // Outgoing-check prompt appears with Withhold & Remove only (zero "Send anyway").
    await screen.findByRole('heading', { name: /Local only text detected/i });
    expect(screen.getByText(/Northern Canal Chronicles/i)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /send anyway/i })).toBeNull();

    await user.click(screen.getByRole('button', { name: 'Withhold matched quotations and send' }));
    await screen.findByText('Streamed reply alpha beta.');
    expect(receivedPayloads[1]?.outgoing_decision).toBe('withhold');

    const statusRegion = screen.getByRole('status');
    await waitFor(() => {
      expect(statusRegion).toHaveTextContent('Assistant replied.');
    });
    expect(statusRegion.textContent).not.toContain('Streamed reply');
  });

  it('requires explicit confirmation before deleting a private chat and handles budget pause & model unavailable', async () => {
    const ws = makeWorkspace();
    const detail = makeChatDetail();
    const deleteCalls: Array<Record<string, unknown>> = [];
    let sendMode: 'budget' | 'model_unavailable' = 'budget';

    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === '/api/ui/bootstrap') return jsonResponse({ csrf: 'c'.repeat(64) });
      if (url === '/api/chat') return jsonResponse(ws);
      if (url === `/api/chat/${CHAT_ID_1}`) return jsonResponse(detail);
      if (url === `/api/chat/${CHAT_ID_2}`) {
        return jsonResponse(
          makeChatDetail({ id: CHAT_ID_2, title: 'Second draft chat', turns: [], turn_count: 0 }),
        );
      }
      if (url === `/api/chat/${CHAT_ID_1}/messages/stream`) {
        if (sendMode === 'budget') {
          return jsonResponse(
            {
              error:
                "AI assistant requests are paused because this month's $10 limit has been reached.",
              code: 'assistant_budget_exceeded',
              budget: makeBudget({
                at_limit: true,
                can_spend: false,
                threshold_level: 'limit_100',
                spent_or_reserved_usd: '10.00',
                spent_display: '$10.00',
                remaining_usd: '0',
                remaining_display: '$0.00',
                percent_used: 100,
                summary_text: 'AI assistant this month: $10.00 of $10',
                paused_reason:
                  "AI assistant requests are paused because this month's $10 limit has been reached.",
              }),
            },
            409,
          );
        }
        return jsonResponse(
          {
            error:
              'The selected OpenAI model (gpt-6.2-sol) is unavailable. Reading Room did not substitute another model.',
            code: 'model_unavailable',
            suggested_level: 'careful',
            suggested_model_id: 'gpt-6.2-astra',
            suggested_model_label: 'Careful (GPT-6.2 Astra)',
          },
          424,
        );
      }
      if (url === `/api/chat/${CHAT_ID_1}/level`) {
        return jsonResponse(makeChatDetail({ level: 'careful', level_label: 'Careful' }));
      }
      if (url === `/api/chat/${CHAT_ID_1}/delete`) {
        deleteCalls.push(JSON.parse(String(init?.body ?? '{}')) as Record<string, unknown>);
        return jsonResponse({
          ok: true,
          deleted_id: CHAT_ID_1,
          deleted_title: 'Morning notes',
          message: 'Deleted private chat “Morning notes”.',
        });
      }
      throw new Error(`Unexpected fetch: ${url}`);
    });
    vi.stubGlobal('fetch', fetchMock);

    const user = userEvent.setup();
    renderChat();
    await screen.findByText('Start by framing the central tension.');

    // 1. Model unavailable offers explicit switch without silent retry.
    sendMode = 'model_unavailable';
    await user.type(screen.getByLabelText('Message'), 'Test unavailable model');
    await user.click(screen.getByRole('button', { name: 'Send' }));
    await screen.findByText(/did not substitute another model/i);
    const switchBtn = screen.getByRole('button', { name: /Switch this chat to Careful/i });
    await user.click(switchBtn);
    await waitFor(() => {
      expect(screen.getByLabelText('Model level for this chat')).toHaveValue('careful');
    });

    // 2. Budget limit pause surfaces plain explanation and opens meter.
    sendMode = 'budget';
    await user.click(screen.getByRole('button', { name: 'Send' }));
    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent(
        /paused because this month's \$10 limit has been reached/i,
      );
    });

    // 3. Delete requires explicit confirmation; Cancel does NOT delete; Confirm delete sends confirmed: true.
    await user.click(screen.getByRole('button', { name: 'Delete Morning notes' }));
    expect(deleteCalls).toEqual([]);
    await screen.findByText(/Delete private chat “Morning notes”\?/i);
    await user.click(screen.getByRole('button', { name: 'Cancel' }));
    expect(deleteCalls).toEqual([]);

    await user.click(screen.getByRole('button', { name: 'Delete Morning notes' }));
    await user.click(screen.getByRole('button', { name: 'Confirm delete' }));
    await waitFor(() => {
      expect(deleteCalls).toEqual([{ confirmed: true }]);
    });
  });

  it('guards first send synchronously, prevents navigate reload race, reuses request_id on ambiguous failure, invalidates outgoing prompt on edit, and shows additional_sources', async () => {
    const emptyWs = makeWorkspace({ chats: [], active_chat: null });
    const createdChat = makeChatDetail({
      id: CHAT_ID_1,
      title: 'New private chat',
      turn_count: 0,
      turns: [],
    });
    const completedChat = makeChatDetail({
      id: CHAT_ID_1,
      title: 'Retried cleanly',
      turn_count: 2,
      turns: [
        makeTurn({
          id: 'turn_retry_1',
          turn_index: 1,
          role: 'user',
          content: 'Verify retry idempotency.',
        }),
        makeTurn({
          id: 'turn_retry_2',
          turn_index: 2,
          role: 'assistant',
          content: 'Recovered reply on same request_id.',
          finish_reason: 'stop',
        }),
      ],
    });

    let resolveCreate: ((res: Response) => void) | null = null;
    let createCalls = 0;
    let detailGetCalls = 0;
    const sentBodies: Record<string, unknown>[] = [];
    let sendAttempt = 0;

    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = (init?.method ?? 'GET').toUpperCase();
      if (url === '/api/ui/bootstrap') return jsonResponse({ csrf: 'a'.repeat(64) });
      if (url === '/api/chat' && method === 'GET') return jsonResponse(emptyWs);
      if (url === '/api/chat' && method === 'POST') {
        createCalls += 1;
        return new Promise<Response>((resolve) => {
          resolveCreate = resolve;
        });
      }
      if (url === `/api/chat/${CHAT_ID_1}` && method === 'GET') {
        detailGetCalls += 1;
        return jsonResponse(createdChat);
      }
      if (url === `/api/chat/${CHAT_ID_1}/messages/stream` && method === 'POST') {
        const body = JSON.parse(String(init?.body ?? '{}')) as Record<string, unknown>;
        sentBodies.push(body);
        sendAttempt += 1;
        if (sendAttempt === 1) {
          // Return outgoing prompt with additional_sources to verify #12 & #11 & no navigate reload wipe!
          return ndjsonResponse([
            {
              type: 'outgoing_check_required',
              allow_send_anyway: false,
              request_id: body.request_id,
              outgoing_check: {
                check_id: 'ogc_multi',
                match_count: 1,
                matches: [
                  {
                    match_id: 'm_1',
                    number: 1,
                    placeholder: '[Quotation 1, kept on this computer]',
                    match_kind: 'exact',
                    matched_word_count: 10,
                    similarity: 1.0,
                    alterations_tolerated: [],
                    source: {
                      work_id: 'w_1',
                      work_title: 'Primary Canal Study',
                      author: 'Nora Vance',
                      editors: '',
                      contributor_role: 'author',
                      section_id: 'sec_1',
                      section_title: 'Ch 1',
                      passage_id: 'p_1',
                      ai_permission: 'local_only',
                      permission_origin: 'institutional_license',
                      permission_reason: 'Licensed',
                    },
                    locator: {
                      rung: 'page',
                      display: 'p. 14',
                      value: '14',
                      origin: 'witness',
                      origin_label: 'page witness',
                      uses_page_witness: true,
                      verified: true,
                    },
                    additional_sources: [
                      {
                        source: {
                          work_id: 'w_2',
                          work_title: 'Second Canal Anthology',
                          author: 'Clara Reed',
                          editors: '',
                          contributor_role: 'author',
                          section_id: 'sec_2',
                          section_title: 'Essay 2',
                          passage_id: 'p_2',
                          ai_permission: 'local_only',
                          permission_origin: 'institutional_license',
                          permission_reason: 'Licensed',
                        },
                        locator: {
                          rung: 'page',
                          display: 'p. 88',
                          value: '88',
                          origin: 'witness',
                          origin_label: 'page witness',
                          uses_page_witness: true,
                          verified: true,
                        },
                        span_start: 0,
                        span_end: 20,
                      },
                    ],
                    span: {
                      start: 0,
                      end: 20,
                      length: 20,
                      area: 'text',
                      paragraph_index: 0,
                      note_id: null,
                      draft_location: 'Message',
                      segment_start: 0,
                      segment_end: 20,
                      matched_text: 'Velvet lanterns drift',
                      matched_text_sha256: 'b'.repeat(64),
                    },
                  },
                ],
                allowed_decisions: ['withhold', 'remove'],
                allow_send_anyway: false,
                scope_note: 'Covers indexed Local only sources only.',
                coverage: {
                  local_only_work_count: 2,
                  indexed_local_only_work_count: 2,
                  unindexed_local_only_work_count: 0,
                  index_available: true,
                  scope_note: 'Covers indexed Local only sources only.',
                },
              },
              message: 'Review matched Local only text before sending.',
            },
          ]);
        }
        if (sendAttempt === 2) {
          throw new TypeError('Simulated network drop after server commit');
        }
        return ndjsonResponse([
          {
            type: 'done',
            request_id: body.request_id,
            chat: completedChat,
            user_turn: completedChat.turns[0],
            assistant_turn: completedChat.turns[1],
            budget: makeBudget(),
            settlement: null,
            message: 'Assistant replied.',
          },
        ]);
      }
      throw new Error(`Unexpected fetch: ${method} ${url}`);
    });
    vi.stubGlobal('fetch', fetchMock);

    const user = userEvent.setup();
    renderChat('/chat');
    await screen.findByText(/No saved private chats yet/i);

    const textarea = screen.getByLabelText('Message');
    await user.type(textarea, 'Velvet lanterns drift');

    // Trigger rapid double submission before apiCreatePrivateChat resolves!
    const sendBtn = screen.getByRole('button', { name: 'Send' });
    fireEvent.click(sendBtn);
    fireEvent.click(sendBtn);
    await waitFor(() => expect(createCalls).toBe(1));
    expect(createCalls).toBe(1);

    resolveCreate!(jsonResponse(createdChat));

    // Outgoing prompt MUST survive navigate('/chat/...') without a redundant GET reload wiping it,
    // and MUST render BOTH primary and additional_sources!
    await screen.findByText(/Primary Canal Study/i);
    expect(
      screen.getByText(/Also matched: Second Canal Anthology — Clara Reed · p\. 88/i),
    ).toBeInTheDocument();
    expect(detailGetCalls).toBe(0);

    // Editing the draft while outgoing prompt is open MUST invalidate the stale prompt (#11).
    await user.clear(textarea);
    await user.type(textarea, 'Verify retry idempotency.');
    expect(screen.queryByText(/Primary Canal Study/i)).not.toBeInTheDocument();

    // Ambiguous network failure retains request_id so retrying the unchanged draft sends the exact same request_id (#5).
    await user.click(screen.getByRole('button', { name: 'Send' }));
    await screen.findByText(/Simulated network drop/i);
    const failedReqId = sentBodies[1].request_id;
    expect(typeof failedReqId).toBe('string');

    await user.click(screen.getByRole('button', { name: 'Send' }));
    await screen.findByText('Recovered reply on same request_id.');
    expect(sentBodies[2].request_id).toBe(failedReqId);
  });

  it('disables composer while switching chats and ignores stale refreshes from previous chat', async () => {
    const chatA = makeChatDetail({
      id: CHAT_ID_1,
      title: 'Chat Alpha',
      turns: [
        makeTurn({ id: 'turn_a1', turn_index: 1, role: 'user', content: 'Alpha question' }),
        makeTurn({ id: 'turn_a2', turn_index: 2, role: 'assistant', content: 'Alpha answer' }),
      ],
    });
    const chatB = makeChatDetail({
      id: CHAT_ID_2,
      title: 'Chat Beta',
      turns: [
        makeTurn({ id: 'turn_b1', turn_index: 1, role: 'user', content: 'Beta question' }),
        makeTurn({ id: 'turn_b2', turn_index: 2, role: 'assistant', content: 'Beta answer' }),
      ],
    });
    const ws = makeWorkspace({
      chats: [
        {
          id: CHAT_ID_1,
          home_kind: 'private',
          title: 'Chat Alpha',
          title_custom: true,
          level: 'everyday',
          level_label: 'Everyday',
          turn_count: 2,
          belongs_to_work_record: false,
          deletable: true,
          created_at: '2026-12-07T15:14:00+00:00',
          updated_at: '2026-12-07T15:15:00+00:00',
        },
        {
          id: CHAT_ID_2,
          home_kind: 'private',
          title: 'Chat Beta',
          title_custom: true,
          level: 'everyday',
          level_label: 'Everyday',
          turn_count: 2,
          belongs_to_work_record: false,
          deletable: true,
          created_at: '2026-12-07T15:10:00+00:00',
          updated_at: '2026-12-07T15:12:00+00:00',
        },
      ],
      active_chat: chatA,
    });

    let resolveChatB: ((res: Response) => void) | null = null;
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === '/api/ui/bootstrap') return jsonResponse({ csrf: 'a'.repeat(64) });
      if (url === '/api/chat') return jsonResponse(ws);
      if (url === `/api/chat/${CHAT_ID_1}`) return jsonResponse(chatA);
      if (url === `/api/chat/${CHAT_ID_2}`) {
        return new Promise<Response>((resolve) => {
          resolveChatB = resolve;
        });
      }
      throw new Error(`Unexpected fetch: ${url}`);
    });
    vi.stubGlobal('fetch', fetchMock);

    const user = userEvent.setup();
    renderChat(`/chat/${CHAT_ID_1}`);
    await screen.findByText('Alpha answer');
    await user.type(screen.getByLabelText('Message'), 'Draft text');
    expect(screen.getByRole('button', { name: 'Send' })).toBeEnabled();

    // Switch to Chat Beta while its GET is still pending -> composer & Send MUST disable immediately!
    await user.click(screen.getByRole('link', { name: /Chat Beta/i }));
    await waitFor(() => {
      expect(screen.getByLabelText('Message')).toBeDisabled();
      expect(screen.getByRole('button', { name: 'Send' })).toBeDisabled();
    });

    resolveChatB!(jsonResponse(chatB));
    await screen.findByText('Beta answer');
    expect(screen.getByLabelText('Message')).toBeEnabled();
    expect(screen.getByRole('button', { name: 'Send' })).toBeEnabled();
  });

  it('reuses request_id and outgoing_decision on protected ambiguous retry, mints fresh request_id after structured timeout error, and prevents stale level/rename responses from overwriting another chat', async () => {
    const chatA = makeChatDetail({
      id: CHAT_ID_1,
      title: 'Chat Alpha',
      level: 'everyday',
      level_label: 'Everyday',
      turns: [
        makeTurn({ id: 'turn_a1', turn_index: 1, role: 'user', content: 'Alpha question' }),
        makeTurn({ id: 'turn_a2', turn_index: 2, role: 'assistant', content: 'Alpha answer' }),
      ],
    });
    const chatB = makeChatDetail({
      id: CHAT_ID_2,
      title: 'Chat Beta',
      level: 'everyday',
      level_label: 'Everyday',
      turns: [
        makeTurn({ id: 'turn_b1', turn_index: 1, role: 'user', content: 'Beta question' }),
        makeTurn({ id: 'turn_b2', turn_index: 2, role: 'assistant', content: 'Beta answer' }),
      ],
    });
    const ws = makeWorkspace({
      chats: [
        {
          id: CHAT_ID_1,
          home_kind: 'private',
          title: 'Chat Alpha',
          title_custom: true,
          level: 'everyday',
          level_label: 'Everyday',
          turn_count: 2,
          belongs_to_work_record: false,
          deletable: true,
          created_at: '2026-12-07T15:14:00+00:00',
          updated_at: '2026-12-07T15:15:00+00:00',
        },
        {
          id: CHAT_ID_2,
          home_kind: 'private',
          title: 'Chat Beta',
          title_custom: true,
          level: 'everyday',
          level_label: 'Everyday',
          turn_count: 2,
          belongs_to_work_record: false,
          deletable: true,
          created_at: '2026-12-07T15:10:00+00:00',
          updated_at: '2026-12-07T15:12:00+00:00',
        },
      ],
      active_chat: chatA,
    });

    const sentPayloads: Record<string, unknown>[] = [];
    let attempt = 0;
    let resolveLevelA: ((res: Response) => void) | null = null;
    let resolveRenameA: ((res: Response) => void) | null = null;

    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = (init?.method ?? 'GET').toUpperCase();
      if (url === '/api/ui/bootstrap') return jsonResponse({ csrf: 'a'.repeat(64) });
      if (url === '/api/chat' && method === 'GET') return jsonResponse(ws);
      if (url === `/api/chat/${CHAT_ID_1}` && method === 'GET') return jsonResponse(chatA);
      if (url === `/api/chat/${CHAT_ID_2}` && method === 'GET') return jsonResponse(chatB);
      if (url === `/api/chat/${CHAT_ID_1}/level` && method === 'POST') {
        return new Promise<Response>((resolve) => {
          resolveLevelA = resolve;
        });
      }
      if (url === `/api/chat/${CHAT_ID_1}/rename` && method === 'POST') {
        return new Promise<Response>((resolve) => {
          resolveRenameA = resolve;
        });
      }
      if (url === `/api/chat/${CHAT_ID_1}/messages/stream` && method === 'POST') {
        const body = JSON.parse(String(init?.body ?? '{}')) as Record<string, unknown>;
        sentPayloads.push(body);
        attempt += 1;
        if (attempt === 1) {
          return ndjsonResponse([
            {
              type: 'outgoing_check_required',
              allow_send_anyway: false,
              request_id: body.request_id,
              outgoing_check: {
                check_id: 'ogc_prot',
                match_count: 1,
                matches: [
                  {
                    match_id: 'm_prot',
                    number: 1,
                    placeholder: '[Quotation 1, kept on this computer]',
                    match_kind: 'exact',
                    matched_word_count: 8,
                    similarity: 1.0,
                    alterations_tolerated: [],
                    source: {
                      work_id: 'w_1',
                      work_title: 'Protected Book',
                      author: 'Mira Vance',
                      editors: '',
                      contributor_role: 'author',
                      section_id: 's_1',
                      section_title: 'Ch 1',
                      passage_id: 'p_1',
                      ai_permission: 'local_only',
                      permission_origin: 'institutional_license',
                      permission_reason: 'Licensed',
                    },
                    locator: {
                      rung: 'page',
                      display: 'p. 9',
                      value: '9',
                      origin: 'witness',
                      origin_label: 'page witness',
                      uses_page_witness: true,
                      verified: true,
                    },
                    additional_sources: [],
                    span: {
                      start: 0,
                      end: 15,
                      length: 15,
                      area: 'text',
                      paragraph_index: 0,
                      note_id: null,
                      draft_location: 'Message',
                      segment_start: 0,
                      segment_end: 15,
                      matched_text: 'Protected quote',
                      matched_text_sha256: 'c'.repeat(64),
                    },
                  },
                ],
                allowed_decisions: ['withhold', 'remove'],
                allow_send_anyway: false,
                scope_note: 'Covers indexed Local only sources.',
                coverage: {
                  local_only_work_count: 1,
                  indexed_local_only_work_count: 1,
                  unindexed_local_only_work_count: 0,
                  index_available: true,
                  scope_note: 'Covers indexed Local only sources.',
                },
              },
              message: 'Review matched text.',
            },
          ]);
        }
        if (attempt === 2) {
          // Ambiguous transport drop on Withhold send -> must preserve BOTH request_id & outgoing_decision!
          throw new TypeError('Failed to fetch');
        }
        if (attempt === 3) {
          // Structured backend timeout (502, code='timeout') -> must clear retryRequestRef so attempt 4 mints a fresh request_id!
          return jsonResponse(
            {
              error: 'The request to OpenAI timed out before a complete reply arrived.',
              code: 'timeout',
              uncertain_cost: true,
            },
            502,
          );
        }
        return ndjsonResponse([
          {
            type: 'done',
            request_id: body.request_id,
            chat: makeChatDetail({
              ...chatA,
              turn_count: 4,
              turns: [
                ...chatA.turns,
                makeTurn({
                  id: 'turn_a3',
                  turn_index: 3,
                  role: 'user',
                  content: 'Protected quote',
                }),
                makeTurn({
                  id: 'turn_a4',
                  turn_index: 4,
                  role: 'assistant',
                  content: 'Succeeded cleanly on fresh retry.',
                }),
              ],
            }),
            user_turn: makeTurn({
              id: 'turn_a3',
              turn_index: 3,
              role: 'user',
              content: 'Protected quote',
            }),
            assistant_turn: makeTurn({
              id: 'turn_a4',
              turn_index: 4,
              role: 'assistant',
              content: 'Succeeded cleanly on fresh retry.',
            }),
            budget: makeBudget(),
            settlement: null,
            message: 'Assistant replied.',
          },
        ]);
      }
      throw new Error(`Unexpected fetch: ${method} ${url}`);
    });
    vi.stubGlobal('fetch', fetchMock);

    const user = userEvent.setup();
    renderChat(`/chat/${CHAT_ID_1}`);
    await screen.findByText('Alpha answer');

    // 1. Trigger outgoing prompt, click Withhold -> ambiguous TypeError -> click Send again ->
    //    MUST reuse exact same request_id AND outgoing_decision: 'withhold'!
    await user.type(screen.getByLabelText('Message'), 'Protected quote');
    await user.click(screen.getByRole('button', { name: 'Send' }));
    await screen.findByText(/Protected Book/i);
    await user.click(screen.getByRole('button', { name: /Withhold matched quotations and send/i }));
    await screen.findByText(/Failed to fetch/i);

    const withholdReqId = sentPayloads[1].request_id;
    expect(sentPayloads[1].outgoing_decision).toBe('withhold');

    await user.click(screen.getByRole('button', { name: 'Send' }));
    await screen.findByText(/timed out before a complete reply arrived/i);
    expect(sentPayloads[2].request_id).toBe(withholdReqId);
    expect(sentPayloads[2].outgoing_decision).toBe('withhold');

    // 2. After structured backend timeout (code='timeout'), clicking Send MUST mint a fresh request_id!
    await user.click(screen.getByRole('button', { name: 'Send' }));
    await screen.findByText('Succeeded cleanly on fresh retry.');
    expect(sentPayloads[3].request_id).not.toBe(withholdReqId);

    // 3. Start an in-flight level change on Chat Alpha, navigate to Chat Beta, then resolve Chat Alpha's level response ->
    //    Chat Beta MUST stay active (not overwritten by Chat Alpha)!
    await user.selectOptions(screen.getByLabelText('Model level for this chat'), 'careful');
    await waitFor(() => expect(resolveLevelA).not.toBeNull());
    await user.click(screen.getByRole('link', { name: /Chat Beta/i }));
    await screen.findByText('Beta answer');

    resolveLevelA!(
      jsonResponse(makeChatDetail({ ...chatA, level: 'careful', level_label: 'Careful' })),
    );
    await waitFor(() => {
      expect(screen.getByText('Beta answer')).toBeInTheDocument();
      expect(screen.queryByText('Alpha answer')).not.toBeInTheDocument();
      expect(screen.getByLabelText('Model level for this chat')).toHaveValue('everyday');
    });

    // Also test stale rename response for Chat Alpha while viewing Chat Beta:
    await user.click(screen.getByRole('button', { name: 'Rename Chat Alpha' }));
    const renameInput = screen.getByLabelText('New chat title');
    await user.clear(renameInput);
    await user.type(renameInput, 'Alpha Renamed Late');
    await user.click(screen.getByRole('button', { name: 'Save name' }));
    await waitFor(() => expect(resolveRenameA).not.toBeNull());
    resolveRenameA!(jsonResponse(makeChatDetail({ ...chatA, title: 'Alpha Renamed Late' })));
    await screen.findByText('Alpha Renamed Late');
    expect(screen.getByText('Beta answer')).toBeInTheDocument();
    expect(screen.queryByText('Alpha answer')).not.toBeInTheDocument();
  });

  it('refreshes chat when continue stream closes without a terminal event and resets receiving announcements on tool_step', async () => {
    const pausedChat = makeChatDetail({
      id: CHAT_ID_1,
      title: 'Paused research',
      turns: [],
      turn_count: 0,
      pending_continuation: {
        id: 'cont_eof_1',
        chat_id: CHAT_ID_1,
        home_kind: 'private',
        project_id: null,
        request_id: 'req_orig_1',
        user_turn_id: null,
        provider: 'openai',
        requested_model: 'gpt-6.2-sol',
        reported_model: 'gpt-6.2-sol',
        level: 'everyday',
        level_label: 'Everyday',
        steps_taken: 1,
        created_at: '2026-12-07T12:00:00Z',
        updated_at: '2026-12-07T12:00:05Z',
        decision: {
          allowed: false,
          ask_to_continue: true,
          can_continue: true,
          hard_limit_reached: false,
          next_step_number: 2,
          steps_taken: 1,
          step_limit: 1,
          active_ceiling: 1,
          continuations_granted: 0,
          max_total_steps: 24,
          remaining_in_window: 0,
          remaining_total: 23,
          prompt_message: 'Reached 1 tool step. Choose whether to continue.',
        },
        tool_calls: [],
        passage_pointers: [],
      },
    });
    const completedChat = makeChatDetail({
      id: CHAT_ID_1,
      title: 'Paused research',
      turn_count: 2,
      pending_continuation: null,
      turns: [
        makeTurn({ id: 'turn_eof_1', turn_index: 1, role: 'user', content: 'Keep researching' }),
        makeTurn({
          id: 'turn_eof_2',
          turn_index: 2,
          role: 'assistant',
          content: 'Recovered after premature continue EOF.',
        }),
      ],
    });

    let getChatCount = 0;
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = (init?.method ?? 'GET').toUpperCase();
      if (url === '/api/ui/bootstrap') return jsonResponse({ csrf: 'a'.repeat(64) });
      if (url === '/api/chat' && method === 'GET') {
        return jsonResponse(makeWorkspace({ active_chat: pausedChat }));
      }
      if (url === `/api/chat/${CHAT_ID_1}/continue/stream` && method === 'POST') {
        // Stream emits receiving -> tool_step -> receiving, then ends WITHOUT done/stopped/error!
        return ndjsonResponse([
          { type: 'status', stage: 'receiving', message: 'Receiving…' },
          {
            type: 'tool_step',
            step_number: 2,
            tool_name: 'search_library',
            message: 'Step 2: Searching library…',
          },
          { type: 'status', stage: 'receiving', message: 'Receiving final reply…' },
        ]);
      }
      if (url === `/api/chat/${CHAT_ID_1}` && method === 'GET') {
        getChatCount += 1;
        return jsonResponse(getChatCount === 1 ? pausedChat : completedChat);
      }
      throw new Error(`Unexpected fetch: ${method} ${url}`);
    });
    vi.stubGlobal('fetch', fetchMock);

    const user = userEvent.setup();
    renderChat(`/chat/${CHAT_ID_1}`);
    await screen.findByText(/Reached 1 tool step/i);
    await user.click(screen.getByRole('button', { name: /Continue \(up to 1 more steps?\)/i }));

    await screen.findByText('Recovered after premature continue EOF.');
    expect(getChatCount).toBe(2);
  });

  it('shows continuation choices immediately without reload when a private chat pauses for monthly budget mid-research', async () => {
    const initialChat = makeChatDetail({
      id: CHAT_ID_1,
      title: 'Budget-paused research',
      turn_count: 0,
      turns: [],
      pending_continuation: null,
    });
    const budgetExceededPending = {
      id: 'cont_budget000000000001',
      chat_id: CHAT_ID_1,
      home_kind: 'private' as const,
      project_id: null,
      request_id: 'chat_req_budget_pause',
      user_message: 'Check my local sources on stewardship.',
      user_turn_id: null,
      provider: 'openai',
      requested_model: 'gpt-6.2-sol',
      reported_model: 'gpt-6.2-sol',
      level: 'everyday' as const,
      level_label: 'Everyday',
      steps_taken: 1,
      created_at: '2026-12-07T12:00:00Z',
      updated_at: '2026-12-07T12:00:05Z',
      decision: {
        allowed: false,
        ask_to_continue: true,
        can_continue: true,
        hard_limit_reached: false,
        next_step_number: 2,
        steps_taken: 1,
        step_limit: 8,
        active_ceiling: 8,
        continuations_granted: 0,
        max_total_steps: 24,
        remaining_in_window: 7,
        remaining_total: 23,
        prompt_message:
          'Earlier library research steps for this question already settled, and the next step would exceed this month’s assistant budget limit. Raise this month’s limit and choose Continue, or choose Answer with what you have or Stop.',
      },
      tool_calls: [
        {
          step_number: 1,
          tool_name: 'search_library',
          call_id: 'call_budget_1',
          status: 'completed' as const,
          status_line: 'Searching library for “stewardship”…',
          summary: 'Exact search for “stewardship” found 1 direct match.',
          mode: 'exact',
          semantic_active: false,
          direct_count: 1,
          connections_count: 0,
          explicit_matches: null,
          inferred_matches: null,
          pointer_count: 1,
          rule: null,
          policy_source: null,
          work_record_entry_id: null,
          work_record_seq: null,
        },
      ],
      passage_pointers: [
        {
          handle: 'ptr_aaaaaaaaaaaaaaaaaaaa',
          target_kind: 'passage',
          work_id: 'work_stewardship',
          passage_id: 'pas_stewardship_1',
          unit_id: null,
          title: 'Harbor Ethics',
          authors: ['M. Lind'],
          heading: 'Chapter 1',
          locator: { kind: 'page', value: '12', display: 'p. 12' },
          ai_permission: 'local_only',
          pointer_only: true,
          match_kind: 'direct',
          match_label: 'Direct match',
          scripture_provenance: null,
          scripture_label: null,
          tool_name: 'search_library',
          referenced_in_reply: false,
          available_locally: true,
          read_url: '/read/pas_stewardship_1',
          bookshare_reader_url: null,
          bookshare_id: null,
        },
      ],
    };
    const pausedChat = makeChatDetail({
      id: CHAT_ID_1,
      title: 'Budget-paused research',
      turn_count: 0,
      turns: [],
      pending_continuation: budgetExceededPending,
    });
    const stoppedChat = makeChatDetail({
      id: CHAT_ID_1,
      title: 'Budget-paused research',
      turn_count: 2,
      pending_continuation: null,
      turns: [
        makeTurn({
          id: 'turn_budget_u1',
          turn_index: 1,
          role: 'user',
          content: 'Check my local sources on stewardship.',
        }),
        makeTurn({
          id: 'turn_budget_a1',
          turn_index: 2,
          role: 'assistant',
          status: 'stopped',
          content: 'Stopped after gathering 1 source pointer.',
        }),
      ],
    });
    const atLimitBudget = makeBudget({
      spent_or_reserved_usd: '10.00',
      remaining_usd: '0.00',
      spent_display: '$10.00',
      remaining_display: '$0.00',
      percent_used: 100,
      threshold_level: 'limit_100',
      at_limit: true,
      can_spend: false,
      paused_reason: 'Monthly assistant budget reached.',
    });

    // Direct unit check on parseChatStreamEvent error hydration.
    const parsedErr = parseChatStreamEvent({
      type: 'error',
      status_code: 402,
      code: 'assistant_budget_exceeded',
      error: 'Monthly budget limit reached.',
      budget: atLimitBudget,
      chat: pausedChat,
      pending_continuation: budgetExceededPending,
    });
    expect(parsedErr.type).toBe('error');
    if (parsedErr.type === 'error') {
      expect(parsedErr.chat?.pending_continuation?.id).toBe(budgetExceededPending.id);
      expect(parsedErr.pending_continuation?.id).toBe(budgetExceededPending.id);
    }

    let getChatCount = 0;
    let capturedContinueBody: Record<string, unknown> | null = null;
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = (init?.method ?? 'GET').toUpperCase();
      if (url === '/api/ui/bootstrap') return jsonResponse({ csrf: 'a'.repeat(64) });
      if (url === '/api/chat' && method === 'GET') {
        return jsonResponse(makeWorkspace({ active_chat: initialChat }));
      }
      if (url === `/api/chat/${CHAT_ID_1}` && method === 'GET') {
        getChatCount += 1;
        return jsonResponse(initialChat);
      }
      if (url === `/api/chat/${CHAT_ID_1}/messages/stream` && method === 'POST') {
        return ndjsonResponse([
          {
            type: 'tool_step',
            step_number: 1,
            step_limit: 8,
            active_ceiling: 8,
            tool_name: 'search_library',
            message: 'Searching library for “stewardship”…',
          },
          {
            type: 'tool_result',
            step_number: 1,
            tool_name: 'search_library',
            status: 'completed',
            summary: 'Exact search for “stewardship” found 1 direct match.',
            pointer_count: 1,
            rule: null,
          },
          {
            type: 'error',
            status_code: 402,
            code: 'assistant_budget_exceeded',
            error:
              'Earlier library research steps for this question already settled, and the next step would exceed this month’s assistant budget limit.',
            budget: atLimitBudget,
            chat: pausedChat,
            pending_continuation: budgetExceededPending,
          },
        ]);
      }
      if (url === `/api/chat/${CHAT_ID_1}/continue/stream` && method === 'POST') {
        capturedContinueBody = JSON.parse(String(init?.body ?? '{}')) as Record<string, unknown>;
        return ndjsonResponse([
          {
            type: 'stopped',
            dispatched: true,
            message: 'Stopped paused research.',
            chat: stoppedChat,
            user_turn: stoppedChat.turns[0],
            assistant_turn: stoppedChat.turns[1],
            budget: atLimitBudget,
          },
        ]);
      }
      throw new Error(`Unexpected fetch: ${method} ${url}`);
    });
    vi.stubGlobal('fetch', fetchMock);

    const user = userEvent.setup();
    renderChat(`/chat/${CHAT_ID_1}`);
    const composer = await screen.findByLabelText(/^Message$/i);
    await user.type(composer, 'Check my local sources on stewardship.');
    await user.click(screen.getByRole('button', { name: /^Send$/i }));

    // Without reloading the chat, the budget-paused continuation prompt and its choices appear immediately.
    await screen.findByRole('heading', { name: /Monthly budget limit reached/i });
    expect(screen.getByRole('button', { name: /Continue \(up to 8 more steps\)/i })).toBeTruthy();
    expect(screen.getByRole('button', { name: /Answer with what you have/i })).toBeTruthy();
    expect(screen.getByRole('button', { name: /Stop here/i })).toBeTruthy();
    expect(screen.getByText(/Harbor Ethics/i)).toBeTruthy();
    expect(getChatCount).toBe(1);
    expect((composer as HTMLTextAreaElement).value).toBe('');

    // Clicking "Stop here" immediately posts to /continue/stream with the persisted continuation_id.
    await user.click(screen.getByRole('button', { name: /Stop here/i }));
    await screen.findByText('Stopped after gathering 1 source pointer.');
    expect(capturedContinueBody).toMatchObject({
      continuation_id: budgetExceededPending.id,
      action: 'stop',
    });
  });

  it('guards in-flight private chat suggestion confirm/dismiss against stale chat switches', async () => {
    const user = userEvent.setup();
    const pendingSugg1 = {
      id: 'sugg_priv_sw_1',
      chat_id: CHAT_ID_1,
      turn_id: 'turn_priv_asst_1',
      home_kind: 'private' as const,
      project_id: null,
      status: 'pending' as const,
      work_id: 'work_local_1',
      work_title: 'Harbor Ethics',
      unit_id: 'unit_local_1',
      unit_title: 'Chapter 1',
      passage_id: 'pass_local_1',
      pointer_handle: 'pp_111111111111111111111111',
      ai_permission: 'local_only',
      pointer_only: true,
      reason: 'Key passage.',
      available_locally: true,
      unavailable_reason: null,
      preview_text: 'Private chat A local preview.',
      char_count: 29,
      block_count: 1,
      locator: { kind: 'page', value: '14', display: 'p. 14' },
      attribution: 'Mira Vance',
      warnings: [],
      read_url: '/read/pass_local_1',
      bookshare_reader_url: null,
      bookshare_id: null,
      selection_id: null,
      receipt_id: null,
      selection_url: null,
      citation_url: null,
      provenance: null,
      dismiss_reason: null,
      suggestion_work_record_entry_id: null,
      suggestion_work_record_seq: null,
      decision_work_record_entry_id: null,
      decision_work_record_seq: null,
      work_record_entry_id: null,
      work_record_seq: null,
      created_at: '2026-12-07T15:00:00Z',
      decided_at: null,
    };
    const pendingSugg2 = {
      ...pendingSugg1,
      id: 'sugg_priv_sw_2',
      work_title: 'Cedar Bridge',
      preview_text: 'Second private preview.',
    };
    const confirmedSugg1 = {
      ...pendingSugg1,
      status: 'confirmed' as const,
      selection_id: 'sel_priv_01',
      provenance: 'suggested by the assistant, accepted by the author',
      decided_at: '2026-12-07T15:01:00Z',
    };

    const chatATurn = makeTurn({
      id: 'turn_priv_asst_1',
      chat_id: CHAT_ID_1,
      turn_index: 1,
      role: 'assistant',
      content: 'Private Chat A reply content.',
      suggested_selections: [pendingSugg1, pendingSugg2],
    });
    const chatA = makeChatDetail({
      id: CHAT_ID_1,
      title: 'Private Chat A',
      turn_count: 1,
      turns: [chatATurn],
    });
    const chatAConfirmed = makeChatDetail({
      ...chatA,
      turns: [{ ...chatATurn, suggested_selections: [confirmedSugg1, pendingSugg2] }],
    });
    const chatB = makeChatDetail({
      id: CHAT_ID_2,
      title: 'Private Chat B',
      turn_count: 1,
      turns: [
        makeTurn({
          id: 'turn_priv_b_1',
          chat_id: CHAT_ID_2,
          turn_index: 1,
          role: 'assistant',
          content: 'Private Chat B distinct transcript.',
        }),
      ],
    });

    let resolveConfirmFetch!: (resp: Response) => void;
    const deferredConfirmFetch = new Promise<Response>((res) => {
      resolveConfirmFetch = res;
    });
    let resolveDismissFetch!: (resp: Response) => void;
    const deferredDismissFetch = new Promise<Response>((res) => {
      resolveDismissFetch = res;
    });

    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = (init?.method ?? 'GET').toUpperCase();
      if (url === '/api/ui/bootstrap') return jsonResponse({ csrf: 'a'.repeat(64) });
      if (url === '/api/chat' && method === 'GET') {
        return jsonResponse(makeWorkspace({ active_chat: chatA, chats: [chatA, chatB] }));
      }
      if (url === `/api/chat/${CHAT_ID_1}` && method === 'GET') return jsonResponse(chatA);
      if (url === `/api/chat/${CHAT_ID_2}` && method === 'GET') return jsonResponse(chatB);
      if (
        url === `/api/chat/${CHAT_ID_1}/suggestions/${pendingSugg1.id}/confirm` &&
        method === 'POST'
      ) {
        return deferredConfirmFetch;
      }
      if (
        url === `/api/chat/${CHAT_ID_1}/suggestions/${pendingSugg2.id}/dismiss` &&
        method === 'POST'
      ) {
        return deferredDismissFetch;
      }
      throw new Error(`Unexpected fetch: ${method} ${url}`);
    });
    vi.stubGlobal('fetch', fetchMock);

    renderChat(`/chat/${CHAT_ID_1}`);
    await screen.findByText('Private Chat A reply content.');

    // Trigger confirm on Chat A, switch immediately to Chat B, then resolve Chat A's confirm.
    await user.click(screen.getByRole('button', { name: /Confirm selection: Harbor Ethics/i }));
    await user.click(screen.getByRole('link', { name: /Private Chat B/i }));
    await screen.findByText('Private Chat B distinct transcript.');

    resolveConfirmFetch(
      jsonResponse({
        ok: true,
        status: 'confirmed',
        already_decided: false,
        message: 'Saved Selection as yours.',
        suggestion: confirmedSugg1,
        selection: { id: 'sel_priv_01' },
        chat: chatAConfirmed,
      }),
    );
    await new Promise((r) => setTimeout(r, 40));
    expect(screen.getByText('Private Chat B distinct transcript.')).toBeInTheDocument();
    expect(screen.queryByText('Private Chat A reply content.')).not.toBeInTheDocument();

    // Switch back to Chat A, trigger dismiss, switch to Chat B, and fail Chat A's dismiss.
    await user.click(screen.getByRole('link', { name: /Private Chat A/i }));
    await screen.findByText('Private Chat A reply content.');
    await user.click(
      screen.getByRole('button', { name: /Dismiss suggested selection: Cedar Bridge/i }),
    );
    await user.click(screen.getByRole('link', { name: /Private Chat B/i }));
    await screen.findByText('Private Chat B distinct transcript.');

    resolveDismissFetch(
      new Response(JSON.stringify({ detail: 'Private Chat A dismiss failure' }), {
        status: 500,
        headers: { 'Content-Type': 'application/json' },
      }),
    );
    await new Promise((r) => setTimeout(r, 40));
    expect(screen.queryByText(/Private Chat A dismiss failure/i)).not.toBeInTheDocument();
    expect(screen.getByText('Private Chat B distinct transcript.')).toBeInTheDocument();
  });

  it('merges out-of-order concurrent suggestion decisions and preserves concurrent new replies', async () => {
    const user = userEvent.setup();
    const pendingSugg1 = {
      id: 'sugg_priv_conc_1',
      chat_id: CHAT_ID_1,
      turn_id: 'turn_priv_conc_asst_1',
      home_kind: 'private' as const,
      project_id: null,
      status: 'pending' as const,
      work_id: 'work_local_1',
      work_title: 'Harbor Ethics',
      unit_id: 'unit_local_1',
      unit_title: 'Chapter 1',
      passage_id: 'pass_local_1',
      pointer_handle: 'pp_111111111111111111111111',
      ai_permission: 'local_only',
      pointer_only: true,
      reason: 'First passage.',
      available_locally: true,
      unavailable_reason: null,
      preview_text: 'First local preview.',
      char_count: 20,
      block_count: 1,
      locator: { kind: 'page', value: '14', display: 'p. 14' },
      attribution: 'Mira Vance',
      warnings: [],
      read_url: '/read/pass_local_1',
      bookshare_reader_url: null,
      bookshare_id: null,
      selection_id: null,
      receipt_id: null,
      selection_url: null,
      citation_url: null,
      provenance: null,
      dismiss_reason: null,
      suggestion_work_record_entry_id: null,
      suggestion_work_record_seq: null,
      decision_work_record_entry_id: null,
      decision_work_record_seq: null,
      work_record_entry_id: null,
      work_record_seq: null,
      created_at: '2026-12-07T15:00:00Z',
      decided_at: null,
    };
    const pendingSugg2 = {
      ...pendingSugg1,
      id: 'sugg_priv_conc_2',
      work_id: 'work_cedar_1',
      work_title: 'Cedar Bridge',
      preview_text: 'Second local preview.',
    };
    const confirmedSugg1 = {
      ...pendingSugg1,
      status: 'confirmed' as const,
      selection_id: 'sel_priv_conc_01',
      selection_url: '/selections/sel_priv_conc_01',
      provenance: 'suggested by the assistant, accepted by the author',
      decided_at: '2026-12-07T15:01:00Z',
    };
    const dismissedSugg2 = {
      ...pendingSugg2,
      status: 'dismissed' as const,
      decided_at: '2026-12-07T15:01:30Z',
    };

    const turnUser1 = makeTurn({
      id: 'turn_priv_conc_user_1',
      chat_id: CHAT_ID_1,
      turn_index: 1,
      role: 'user',
      content: 'Initial question.',
    });
    const turnAsst1 = makeTurn({
      id: 'turn_priv_conc_asst_1',
      chat_id: CHAT_ID_1,
      turn_index: 2,
      role: 'assistant',
      content: 'Two suggestions ready.',
      suggested_selections: [pendingSugg1, pendingSugg2],
    });
    const initialChat = makeChatDetail({
      id: CHAT_ID_1,
      title: 'Concurrent Private Chat',
      turn_count: 2,
      turns: [turnUser1, turnAsst1],
      updated_at: '2026-12-07T15:00:00+00:00',
    });

    // Deliberately stale chat snapshot for Card 1 confirm: Card 2 is STILL pending and Turns 3-4 are absent!
    const staleConfirmChat = makeChatDetail({
      ...initialChat,
      turns: [turnUser1, { ...turnAsst1, suggested_selections: [confirmedSugg1, pendingSugg2] }],
      updated_at: '2026-12-07T15:01:00+00:00',
    });
    const dismissChat = makeChatDetail({
      ...initialChat,
      turns: [turnUser1, { ...turnAsst1, suggested_selections: [pendingSugg1, dismissedSugg2] }],
      updated_at: '2026-12-07T15:01:30+00:00',
    });

    const turnUser2 = makeTurn({
      id: 'turn_priv_conc_user_2',
      chat_id: CHAT_ID_1,
      turn_index: 3,
      role: 'user',
      content: 'Follow-up sent during confirm.',
    });
    const turnAsst2 = makeTurn({
      id: 'turn_priv_conc_asst_2',
      chat_id: CHAT_ID_1,
      turn_index: 4,
      role: 'assistant',
      content: 'Brand new follow-up answer that must stay visible.',
    });
    const chatAfterFollowUp = makeChatDetail({
      ...initialChat,
      turn_count: 4,
      turns: [
        turnUser1,
        { ...turnAsst1, suggested_selections: [pendingSugg1, dismissedSugg2] },
        turnUser2,
        turnAsst2,
      ],
      updated_at: '2026-12-07T15:02:00+00:00',
    });

    let resolveConfirmFetch!: (resp: Response) => void;
    const deferredConfirmFetch = new Promise<Response>((res) => {
      resolveConfirmFetch = res;
    });

    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = (init?.method ?? 'GET').toUpperCase();
      if (url === '/api/ui/bootstrap') return jsonResponse({ csrf: 'a'.repeat(64) });
      if (url === '/api/chat' && method === 'GET') {
        return jsonResponse(makeWorkspace({ active_chat: initialChat, chats: [initialChat] }));
      }
      if (url === `/api/chat/${CHAT_ID_1}` && method === 'GET') return jsonResponse(initialChat);
      if (
        url === `/api/chat/${CHAT_ID_1}/suggestions/${pendingSugg1.id}/confirm` &&
        method === 'POST'
      ) {
        return deferredConfirmFetch;
      }
      if (
        url === `/api/chat/${CHAT_ID_1}/suggestions/${pendingSugg2.id}/dismiss` &&
        method === 'POST'
      ) {
        return jsonResponse({
          ok: true,
          status: 'dismissed',
          already_decided: false,
          message: 'Dismissed suggested selection.',
          suggestion: dismissedSugg2,
          selection: null,
          chat: dismissChat,
        });
      }
      if (url === `/api/chat/${CHAT_ID_1}/messages/stream` && method === 'POST') {
        return ndjsonResponse([
          {
            type: 'done',
            request_id: 'req_conc_followup',
            chat: chatAfterFollowUp,
            user_turn: turnUser2,
            assistant_turn: turnAsst2,
            budget: makeBudget(),
          },
        ]);
      }
      throw new Error(`Unexpected fetch: ${method} ${url}`);
    });
    vi.stubGlobal('fetch', fetchMock);

    renderChat(`/chat/${CHAT_ID_1}`);
    await screen.findByText('Two suggestions ready.');

    // 1. Start confirming Card 1 (stays in flight).
    await user.click(screen.getByRole('button', { name: /Confirm selection: Harbor Ethics/i }));

    // 2. Dismiss Card 2 — resolves immediately BEFORE Card 1!
    await user.click(
      screen.getByRole('button', { name: /Dismiss suggested selection: Cedar Bridge/i }),
    );
    await screen.findByText(/Dismissed by author — no Selection was created\./i);

    // 3. Send a follow-up message — completes BEFORE Card 1's delayed response arrives!
    const composer = screen.getByLabelText(/^Message$/i);
    await user.type(composer, 'Follow-up sent during confirm.');
    await user.click(screen.getByRole('button', { name: /^Send$/i }));
    await screen.findByText('Brand new follow-up answer that must stay visible.');

    // 4. Now resolve Card 1's older snapshot (which still had Card 2 pending and only 2 turns).
    resolveConfirmFetch(
      jsonResponse({
        ok: true,
        status: 'confirmed',
        already_decided: false,
        message: 'Saved Selection as yours.',
        suggestion: confirmedSugg1,
        selection: { id: 'sel_priv_conc_01' },
        chat: staleConfirmChat,
      }),
    );

    // Card 1 updates to confirmed, Card 2 STAYS dismissed, AND Turns 3-4 STAY visible!
    await screen.findByRole('link', { name: /Open saved selection: Harbor Ethics/i });
    expect(
      screen.getByText(/Dismissed by author — no Selection was created\./i),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole('button', { name: /Dismiss suggested selection: Cedar Bridge/i }),
    ).not.toBeInTheDocument();
    expect(
      screen.getByText('Brand new follow-up answer that must stay visible.'),
    ).toBeInTheDocument();
  });

  it('shows linked private chats as non-deletable and opens keyboard-operable Start-project and Link dialogs', async () => {
    const active = makeChatDetail({
      id: CHAT_ID_1,
      title: 'Private brainstorm',
      turns: [
        makeTurn({ id: 'turn_p1', turn_index: 1, role: 'user', content: 'Early idea.' }),
        makeTurn({ id: 'turn_p2', turn_index: 2, role: 'assistant', content: 'Helpful response.' }),
      ],
    });
    const ws = makeWorkspace({
      chats: [
        {
          id: CHAT_ID_1,
          home_kind: 'private',
          title: 'Private brainstorm',
          title_custom: true,
          level: 'everyday',
          level_label: 'Everyday',
          turn_count: 2,
          belongs_to_work_record: false,
          deletable: true,
          created_at: '2026-12-07T15:14:00+00:00',
          updated_at: '2026-12-07T15:15:00+00:00',
        },
      ],
      linked_chats: [
        {
          id: CHAT_ID_2,
          origin_home_kind: 'private',
          source_course_id: null,
          title: 'Locked private chat',
          level: 'everyday',
          level_label: 'Everyday',
          turn_count: 4,
          linked_project_id: 'project_locked_1',
          linked_project_title: 'Locked Project Paper',
          linked_at: '2026-12-07T14:00:00+00:00',
          link_entry_id: 'wre_link_9',
          started_project_from_chat: true,
          work_record_recorded: true,
          deletable: false,
          delete_blocked_reason: 'Linked to Locked Project Paper.',
          created_at: '2026-12-07T13:00:00+00:00',
          updated_at: '2026-12-07T14:00:00+00:00',
        },
      ],
      linkable_projects: [
        {
          id: 'project_target_1',
          title: 'Harbor Logistics Paper',
          course_id: null,
          course_title: null,
          work_record_enabled: true,
        },
      ],
      linkable_courses: [{ id: 'course_1', title: 'Maritime Seminar', term: 'Fall 2026' }],
      active_chat: active,
    });

    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url === '/api/ui/bootstrap') return jsonResponse({ csrf: 'a'.repeat(64) });
        if (url === '/api/chat') return jsonResponse(ws);
        if (url === `/api/chat/${CHAT_ID_1}`) return jsonResponse(active);
        throw new Error(`Unexpected fetch: ${url}`);
      }),
    );

    const user = userEvent.setup();
    renderChat(`/chat/${CHAT_ID_1}`);
    await screen.findByText('Helpful response.');

    // Unlinked private chat keeps Delete; linked private chat appears in Linked section with NO delete button.
    expect(screen.getByRole('button', { name: 'Delete Private brainstorm' })).toBeInTheDocument();
    expect(screen.getByText('Locked private chat')).toBeInTheDocument();
    expect(
      screen.queryByRole('button', { name: /Delete Locked private chat/i }),
    ).not.toBeInTheDocument();

    // Escape closes Start-project dialog and restores focus to trigger button.
    const startBtn = screen.getByRole('button', { name: 'Start a project from this chat' });
    await user.click(startBtn);
    const startDialog = screen.getByRole('dialog', { name: 'Start a project from this chat' });
    expect(within(startDialog).getByText(/can no longer be deleted/i)).toBeInTheDocument();
    fireEvent.keyDown(startDialog, { key: 'Escape' });
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    await waitFor(() => expect(startBtn).toHaveFocus());

    // Link dialog lists active projects and returns focus on Escape.
    const linkBtn = screen.getByRole('button', { name: 'Link to a project…' });
    await user.click(linkBtn);
    const linkDialog = screen.getByRole('dialog', { name: 'Link this chat to a project' });
    expect(
      within(linkDialog).getByRole('option', { name: /Harbor Logistics Paper/i }),
    ).toBeInTheDocument();
    fireEvent.keyDown(linkDialog, { key: 'Escape' });
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    await waitFor(() => expect(linkBtn).toHaveFocus());
  });

  it('keeps focus on Start-project title input when switching from empty-project Link dialog on ChatPage', async () => {
    const active = makeChatDetail({
      turn_count: 2,
      turns: [
        makeTurn({ id: 'turn_p1', turn_index: 1, role: 'user', content: 'Private seed idea.' }),
        makeTurn({ id: 'turn_p2', turn_index: 2, role: 'assistant', content: 'Helpful response.' }),
      ],
    });
    const ws = makeWorkspace({
      chats: [
        {
          id: CHAT_ID_1,
          home_kind: 'private',
          title: 'Private brainstorm',
          title_custom: true,
          level: 'everyday',
          level_label: 'Everyday',
          turn_count: 2,
          belongs_to_work_record: false,
          deletable: true,
          created_at: '2026-12-07T15:14:00+00:00',
          updated_at: '2026-12-07T15:15:00+00:00',
        },
      ],
      linkable_projects: [],
      linkable_courses: [{ id: 'course_1', title: 'Maritime Seminar', term: 'Fall 2026' }],
      active_chat: active,
    });

    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url === '/api/ui/bootstrap') return jsonResponse({ csrf: 'a'.repeat(64) });
        if (url === '/api/chat') return jsonResponse(ws);
        if (url === `/api/chat/${CHAT_ID_1}`) return jsonResponse(active);
        throw new Error(`Unexpected fetch: ${url}`);
      }),
    );

    const user = userEvent.setup();
    renderChat(`/chat/${CHAT_ID_1}`);
    await screen.findByText('Helpful response.');

    const linkBtn = screen.getByRole('button', { name: 'Link to a project…' });
    await user.click(linkBtn);
    const linkDialog = screen.getByRole('dialog', { name: 'Link this chat to a project' });
    await user.click(
      within(linkDialog).getByRole('button', { name: 'Start a project from this chat' }),
    );

    const startDialog = await screen.findByRole('dialog', {
      name: 'Start a project from this chat',
    });
    const titleInput = within(startDialog).getByLabelText('Project title');
    await waitFor(() => expect(titleInput).toHaveFocus());
    await new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    expect(titleInput).toHaveFocus();
  });

  it('disables link triggers while another private chat is loading and pins the open dialog target across chat updates', async () => {
    const chatA = makeChatDetail({
      id: CHAT_ID_1,
      title: 'Private Alpha',
      turn_count: 2,
      turns: [
        makeTurn({ id: 'turn_pa1', turn_index: 1, role: 'user', content: 'Alpha seed.' }),
        makeTurn({ id: 'turn_pa2', turn_index: 2, role: 'assistant', content: 'Alpha reply.' }),
      ],
    });
    const chatB = makeChatDetail({
      id: CHAT_ID_2,
      title: 'Private Beta',
      turn_count: 0,
      turns: [],
    });
    const ws = makeWorkspace({
      chats: [
        {
          id: CHAT_ID_1,
          home_kind: 'private',
          title: 'Private Alpha',
          title_custom: true,
          level: 'everyday',
          level_label: 'Everyday',
          turn_count: 2,
          belongs_to_work_record: false,
          deletable: true,
          created_at: '2026-12-07T15:14:00+00:00',
          updated_at: '2026-12-07T15:15:00+00:00',
        },
        {
          id: CHAT_ID_2,
          home_kind: 'private',
          title: 'Private Beta',
          title_custom: true,
          level: 'everyday',
          level_label: 'Everyday',
          turn_count: 0,
          belongs_to_work_record: false,
          deletable: true,
          created_at: '2026-12-07T15:16:00+00:00',
          updated_at: '2026-12-07T15:16:00+00:00',
        },
      ],
      linkable_projects: [
        {
          id: 'proj_target_1',
          title: 'Harbor Logistics Paper',
          course_id: null,
          course_title: null,
          work_record_enabled: true,
        },
      ],
      linkable_courses: [],
      active_chat: chatA,
    });

    let resolveChatB: ((res: Response) => void) | null = null;
    const linkRequestUrls: string[] = [];
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url === '/api/ui/bootstrap') return jsonResponse({ csrf: 'a'.repeat(64) });
        if (url === '/api/chat') return jsonResponse(ws);
        if (url === `/api/chat/${CHAT_ID_1}` && (!init?.method || init.method === 'GET')) {
          return jsonResponse(chatA);
        }
        if (url === `/api/chat/${CHAT_ID_2}` && (!init?.method || init.method === 'GET')) {
          return await new Promise<Response>((resolve) => {
            resolveChatB = resolve;
          });
        }
        if (url.endsWith('/link') && init?.method === 'POST') {
          linkRequestUrls.push(url);
          return jsonResponse({
            ok: true,
            project_id: 'proj_target_1',
            project_title: 'Harbor Logistics Paper',
            course_id: null,
            work_record_enabled: true,
            replayed: false,
            link: {
              chat_id: CHAT_ID_1,
              project_id: 'proj_target_1',
              source_home_kind: 'private',
              source_course_id: null,
              linked_at: '2026-12-07T16:00:00Z',
              started_project_from_chat: false,
              work_record_recorded: true,
              link_entry_id: 'wre_link_priv_pinned',
              link_entry_seq: 2,
              linked_turn_count: 2,
              replayed: false,
            },
            chat: {
              id: CHAT_ID_1,
              home_kind: 'project',
              origin_home_kind: 'private',
              project_id: 'proj_target_1',
              linked_from_course_id: null,
              linked_from_course_title: null,
              linked_at: '2026-12-07T16:00:00Z',
              link_entry_id: 'wre_link_priv_pinned',
              started_project_from_chat: false,
              title: 'Private Alpha',
              title_custom: true,
              level: 'everyday',
              level_label: 'Everyday',
              turn_count: 2,
              latest_path_turn_count: 2,
              recorded_turn_count: 2,
              branch_count: 0,
              work_record_enabled: true,
              belongs_to_work_record: true,
              deletable: false,
              delete_blocked_reason: 'Recorded in work record.',
              created_at: chatA.created_at,
              updated_at: chatA.updated_at,
              turns: [],
              all_turns: [],
              latest_path_turn_ids: [],
            },
            message: 'Linked Private Alpha whole into Harbor Logistics Paper.',
          });
        }
        throw new Error(`Unexpected fetch: ${url}`);
      }),
    );

    const user = userEvent.setup();
    renderChat(`/chat/${CHAT_ID_1}`);
    await screen.findByText('Alpha reply.');

    // Open Link dialog on Chat A, then switch route to Chat B while dialog is open.
    await user.click(screen.getByRole('button', { name: 'Link to a project…' }));
    const linkDialog = screen.getByRole('dialog', { name: 'Link this chat to a project' });
    expect(within(linkDialog).getByText(/Private Alpha/)).toBeInTheDocument();

    await user.click(screen.getByRole('link', { name: /Private Beta/i }));
    await waitFor(() => expect(resolveChatB).not.toBeNull());
    expect(screen.getByRole('button', { name: 'Link to a project…' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Start a project from this chat' })).toBeDisabled();

    // Finish loading Chat B underneath the open dialog.
    resolveChatB!(jsonResponse(chatB));
    await screen.findByRole('heading', { level: 2, name: 'Private Beta' });

    // Confirming still targets pinned Chat A!
    expect(within(linkDialog).getByText(/Private Alpha/)).toBeInTheDocument();
    await user.click(within(linkDialog).getByRole('button', { name: 'Link whole chat' }));

    await waitFor(() => expect(linkRequestUrls).toEqual([`/api/chat/${CHAT_ID_1}/link`]));
  });
});
