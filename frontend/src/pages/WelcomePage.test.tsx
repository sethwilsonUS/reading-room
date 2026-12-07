import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { createMemoryRouter, RouterProvider } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { queryClient } from '../api';
import { syncPreferencesFromStorage } from '../preferences';
import {
  parseDemoCite,
  parseDemoOverview,
  parseDemoRead,
  parseDemoSearch,
  parseHelpData,
  parseWelcomeData,
  parseWelcomePromptSummary,
  type HelpData,
  type WelcomeData,
} from '../welcomeApi';
import { HelpPage } from './HelpPage';
import { SearchPage } from './SearchPage';
import { WelcomePage } from './WelcomePage';

function makeWelcomeData(overrides: Partial<WelcomeData> = {}): WelcomeData {
  return {
    status: 'pending',
    first_run_settled: false,
    should_auto_open: true,
    existing_library: false,
    is_demo: false,
    current_step: 'books-folder',
    step_number: 1,
    total_steps: 5,
    completed_steps: [],
    steps: [
      {
        id: 'books-folder',
        number: 1,
        title: 'Choose your books folder',
        short_title: 'Books folder',
        summary: 'Confirm where your books live on this Mac.',
        completed: false,
        current: true,
      },
      {
        id: 'display',
        number: 2,
        title: 'Pick a theme and text size',
        short_title: 'Theme & text size',
        summary: 'Choose colors and reading text size.',
        completed: false,
        current: false,
      },
      {
        id: 'tour',
        number: 3,
        title: 'Tour the main places',
        short_title: 'Main places',
        summary: 'See the main places in The Reading Room.',
        completed: false,
        current: false,
      },
      {
        id: 'demo',
        number: 4,
        title: 'Try the demo library',
        short_title: 'Demo library',
        summary: 'Try a fictional demonstration book.',
        completed: false,
        current: false,
      },
      {
        id: 'ai-assistant',
        number: 5,
        title: 'Set up the AI assistant (optional)',
        short_title: 'AI assistant',
        summary: 'Keep AI off or open AI assistant settings.',
        completed: false,
        current: false,
      },
    ],
    completed_at: null,
    skipped_at: null,
    state_unavailable: false,
    state_error: '',
    books_folder: {
      current_path: '/tmp/synthetic-books',
      chosen_path: '/tmp/synthetic-books',
      pending_switch: false,
      exists: true,
      writable: true,
      confirmed: false,
      book_count: 0,
      root_source: 'default',
      binding_available: true,
      env_override_active: false,
    },
    assistant: {
      enabled: false,
      provider: 'openai',
      budget_accepted: false,
      unavailable: false,
      all_paid_features_off: true,
      settings_url: '/settings/ai',
    },
    ...overrides,
  };
}

function makeHelpData(welcome: WelcomeData): HelpData {
  return {
    welcome,
    books_folder_path: welcome.books_folder.current_path,
    book_count: welcome.books_folder.book_count,
    assistant_enabled: welcome.assistant.enabled,
    all_paid_features_off: welcome.assistant.all_paid_features_off,
  };
}

function jsonResponse(payload: unknown, status = 200): Response {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

function renderApp(initialEntries: string[]) {
  const client = new QueryClient({ defaultOptions: queryClient.getDefaultOptions() });
  const router = createMemoryRouter(
    [
      { path: '/', Component: SearchPage },
      { path: '/welcome', Component: WelcomePage },
      { path: '/help', Component: HelpPage },
      { path: '/settings/ai', element: <h1>AI assistant settings</h1> },
      { path: '/books', element: <h1>The shelves</h1> },
      { path: '/projects', element: <h1>Courses and projects</h1> },
      { path: '/chat', element: <h1>Chat</h1> },
      { path: '/intake', element: <h1>Book intake</h1> },
      { path: '/status', element: <h1>Library status</h1> },
      { path: '/scripture', element: <h1>Scripture</h1> },
    ],
    { initialEntries },
  );
  const view = render(
    <QueryClientProvider client={client}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  return { ...view, router };
}

beforeEach(() => {
  localStorage.clear();
  sessionStorage.clear();
  syncPreferencesFromStorage();
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe('welcomeApi runtime boundary parsers', () => {
  it('rejects malformed payloads with missing or wrong-typed required fields', () => {
    const valid = makeWelcomeData();
    expect(parseWelcomeData(valid, 200).current_step).toBe('books-folder');

    const badStep = { ...valid, current_step: 'unknown-step' };
    expect(() => parseWelcomeData(badStep, 200)).toThrow(/current welcome step/i);

    const badFlag = { ...valid, first_run_settled: 'true' };
    expect(() => parseWelcomeData(badFlag, 200)).toThrow(/welcome completion state/i);

    const missingBooks = { ...valid, books_folder: null };
    expect(() => parseWelcomeData(missingBooks, 200)).toThrow(/books folder/i);

    const nullCount = {
      ...valid,
      books_folder: { ...valid.books_folder, book_count: null },
    };
    expect(parseWelcomeData(nullCount, 200).books_folder.book_count).toBeNull();
    expect(parseHelpData(makeHelpData(nullCount), 200).book_count).toBeNull();

    const negativeCount = {
      ...valid,
      books_folder: { ...valid.books_folder, book_count: -1 },
    };
    expect(() => parseWelcomeData(negativeCount, 200)).toThrow(/books count/i);

    expect(parseWelcomePromptSummary({ should_auto_open: true, status: 'pending' })).toBeNull();
    expect(parseWelcomePromptSummary(null)).toBeNull();

    expect(() => parseHelpData({ welcome: valid, books_folder_path: 123 }, 200)).toThrow(
      /books folder path/i,
    );
    expect(() => parseDemoOverview({ read_only: false, paid_features_off: true }, 200)).toThrow(
      /demo library/i,
    );
    expect(() =>
      parseDemoSearch(
        { query: 'x', engine: 'semantic', read_only: true, paid_features_off: true },
        200,
      ),
    ).toThrow(/searching the demo/i);
    expect(() => parseDemoRead({ read_only: true, blocks: 'bad' }, 200)).toThrow(/blocks/i);
    expect(() =>
      parseDemoCite(
        {
          read_only: true,
          passage_id: 'p1',
          full_note: 'Note.',
          short_note: 'Short.',
          bibliography: 'Bib.',
          warnings: [123],
        },
        200,
      ),
    ).toThrow(/warnings/i);
  });
});

describe('WelcomePage, HelpPage, and SearchPage first-run flows', () => {
  it('auto-opens welcome on first launch of /, walks all 5 steps with focus & status, tries demo, and opens AI settings without enabling paid features', async () => {
    let serverWelcome = makeWelcomeData();
    const calledUrls: string[] = [];

    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        calledUrls.push(`${init?.method ?? 'GET'} ${url}`);
        if (url === '/api/ui/bootstrap') return jsonResponse({ csrf: 'a'.repeat(64) });
        if (url === '/api/ui/') {
          return jsonResponse({
            page: 'search',
            title: 'Find a thread',
            nav: 'search',
            data: {
              q: '',
              selected_focus: '',
              mode: '',
              filters: {},
              focuses: [],
              result: null,
              engine: '',
              welcome_prompt: {
                should_auto_open: serverWelcome.should_auto_open,
                status: serverWelcome.status,
                current_step: serverWelcome.current_step,
                step_number: serverWelcome.step_number,
                total_steps: 5,
                first_run_settled: serverWelcome.first_run_settled,
                unavailable: false,
              },
            },
          });
        }
        if (url === '/api/ui/welcome') {
          return jsonResponse({
            page: 'welcome',
            title: 'Welcome to The Reading Room',
            nav: 'help',
            data: serverWelcome,
          });
        }
        if (url === '/api/welcome/books-folder' && init?.method === 'POST') {
          serverWelcome = makeWelcomeData({
            status: 'in_progress',
            current_step: 'display',
            step_number: 2,
            completed_steps: ['books-folder'],
            books_folder: { ...serverWelcome.books_folder, confirmed: true },
          });
          return jsonResponse({
            ok: true,
            message: 'Books folder confirmed: /tmp/synthetic-books.',
            welcome: serverWelcome,
          });
        }
        if (url === '/api/welcome/progress' && init?.method === 'POST') {
          const body = JSON.parse(String(init.body));
          const nextStep = body.fields.current_step;
          serverWelcome = makeWelcomeData({
            status: 'in_progress',
            current_step: nextStep,
          });
          return jsonResponse({
            ok: true,
            message: `Moved to ${nextStep}.`,
            welcome: serverWelcome,
          });
        }
        if (url === '/api/welcome/demo') {
          return jsonResponse({
            read_only: true,
            paid_features_off: true,
            notice: 'Read-only demonstration book.',
            book: {
              id: 'demo_work_1',
              title: 'The River and the Thread',
              author: 'Example Author',
              description: 'Fictional demonstration book.',
            },
            sample_queries: ['copper birds', 'silver bells'],
          });
        }
        if (url.startsWith('/api/welcome/demo/search?')) {
          return jsonResponse({
            query: 'copper birds',
            engine: 'exact',
            read_only: true,
            paid_features_off: true,
            matches: [
              {
                id: 'demo_p1',
                title: 'The River and the Thread',
                attribution: 'Example Author',
                location: 'A gathering',
                text: 'Copper birds gather beside the river.',
              },
            ],
            warnings: [],
          });
        }
        if (url === '/api/welcome/demo/read/demo_p1') {
          return jsonResponse({
            passage_id: 'demo_p1',
            title: 'The River and the Thread',
            attribution: 'Example Author',
            location: 'A gathering',
            text: 'Copper birds gather beside the river.',
            blocks: [
              { id: 'b1', kind: 'heading', text: 'A gathering', location: '', selected: false },
              {
                id: 'b2',
                kind: 'paragraph',
                text: 'Copper birds gather beside the river.',
                location: '',
                selected: true,
              },
            ],
            read_only: true,
          });
        }
        if (url === '/api/welcome/demo/cite/demo_p1') {
          return jsonResponse({
            passage_id: 'demo_p1',
            full_note: 'Example Author, The River and the Thread ([publisher unverified]).',
            short_note: 'Example Author, River and the Thread.',
            bibliography: 'Example Author. The River and the Thread.',
            warnings: ['No fixed page marker is available.'],
            read_only: true,
          });
        }
        if (url === '/api/welcome/complete' && init?.method === 'POST') {
          serverWelcome = makeWelcomeData({
            status: 'completed',
            first_run_settled: true,
            should_auto_open: false,
            current_step: 'ai-assistant',
            step_number: 5,
            completed_steps: ['books-folder', 'display', 'tour', 'demo', 'ai-assistant'],
            completed_at: '2026-12-07T00:00:00Z',
          });
          return jsonResponse({
            ok: true,
            message: 'Welcome tour complete.',
            welcome: serverWelcome,
          });
        }
        throw new Error(`Unexpected fetch: ${url}`);
      }),
    );

    const user = userEvent.setup();
    const { router } = renderApp(['/']);

    // Auto-redirects from / to /welcome on fresh launch.
    const step1Heading = await screen.findByRole('heading', {
      level: 2,
      name: /Step 1 of 5: Choose your books folder/i,
    });
    expect(step1Heading).toBeInTheDocument();
    expect(router.state.location.pathname).toBe('/welcome');

    // Step 1 -> confirm folder -> advances to Step 2 and moves focus to Step 2 heading.
    await user.click(screen.getByRole('button', { name: 'Confirm this folder and continue' }));
    const step2Heading = await screen.findByRole('heading', {
      level: 2,
      name: /Step 2 of 5: Pick a theme and text size/i,
    });
    await waitFor(() => expect(step2Heading).toHaveFocus());

    // Step 2 -> pick Dark theme & increase text size.
    await user.click(screen.getByRole('radio', { name: 'Dark' }));
    expect(document.documentElement.dataset.theme).toBe('dark');
    await user.click(screen.getByRole('button', { name: 'Increase text size' }));
    expect(document.documentElement.dataset.readerScale).toBe('115');

    // Step 2 -> Step 3 (Tour).
    await user.click(screen.getByRole('button', { name: 'Next: Tour the main places' }));
    const step3Heading = await screen.findByRole('heading', {
      level: 2,
      name: /Step 3 of 5: Tour the main places/i,
    });
    await waitFor(() => expect(step3Heading).toHaveFocus());
    expect(screen.getByRole('heading', { level: 3, name: /1\. Library/i })).toBeInTheDocument();
    expect(screen.getByRole('heading', { level: 3, name: /2\. Projects/i })).toBeInTheDocument();
    expect(screen.getByRole('heading', { level: 3, name: /3\. Chat/i })).toBeInTheDocument();
    expect(
      screen.getByRole('heading', { level: 3, name: /4\. Check & Proofread Studio/i }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole('heading', { level: 3, name: /5\. Finish and submit/i }),
    ).toBeInTheDocument();

    // Step 3 -> Step 4 (Demo).
    await user.click(screen.getByRole('button', { name: 'Next: Try the demo library' }));
    const step4Heading = await screen.findByRole('heading', {
      level: 2,
      name: /Step 4 of 5: Try the demo library/i,
    });
    await waitFor(() => expect(step4Heading).toHaveFocus());
    expect(await screen.findByText('The River and the Thread')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: 'Try “copper birds”' }));
    expect(await screen.findByText('Copper birds gather beside the river.')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: 'Read in context' }));
    expect(
      await screen.findByText(/Reading in context: The River and the Thread/i),
    ).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: 'Inspect citation draft' }));
    expect(await screen.findByText(/No fixed page marker is available\./i)).toBeInTheDocument();

    // Step 4 -> Step 5 (Optional AI assistant).
    await user.click(screen.getByRole('button', { name: 'Next: Optional AI assistant' }));
    const step5Heading = await screen.findByRole('heading', {
      level: 2,
      name: /Step 5 of 5: Set up the AI assistant/i,
    });
    await waitFor(() => expect(step5Heading).toHaveFocus());

    // Step 5 -> "Set up the AI assistant" links to AI assistant settings without enabling paid features.
    await user.click(screen.getByRole('button', { name: 'Set up the AI assistant' }));
    expect(
      await screen.findByRole('heading', { name: 'AI assistant settings' }),
    ).toBeInTheDocument();
    expect(router.state.location.pathname).toBe('/settings/ai');

    // Never hit any paid/consent mutation endpoints during welcome.
    expect(calledUrls.some((entry) => entry.includes('/settings/ai/'))).toBe(false);
  });

  it('skips welcome on first run and never auto-opens again', async () => {
    let settled = false;
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url === '/api/ui/bootstrap') return jsonResponse({ csrf: 'b'.repeat(64) });
        if (url === '/api/ui/') {
          return jsonResponse({
            page: 'search',
            title: 'Find a thread',
            nav: 'search',
            data: {
              q: '',
              selected_focus: '',
              mode: '',
              filters: {},
              focuses: [],
              result: null,
              engine: '',
              welcome_prompt: {
                should_auto_open: !settled,
                status: settled ? 'skipped' : 'pending',
                current_step: 'books-folder',
                step_number: 1,
                total_steps: 5,
                first_run_settled: settled,
                unavailable: false,
              },
            },
          });
        }
        if (url === '/api/ui/welcome') {
          return jsonResponse({
            page: 'welcome',
            title: 'Welcome to The Reading Room',
            nav: 'help',
            data: makeWelcomeData({
              status: settled ? 'skipped' : 'pending',
              first_run_settled: settled,
              should_auto_open: !settled,
            }),
          });
        }
        if (url === '/api/welcome/skip' && init?.method === 'POST') {
          settled = true;
          return jsonResponse({
            ok: true,
            message: 'Welcome tour skipped.',
            welcome: makeWelcomeData({
              status: 'skipped',
              first_run_settled: true,
              should_auto_open: false,
            }),
          });
        }
        throw new Error(`Unexpected fetch: ${url}`);
      }),
    );

    const user = userEvent.setup();
    const { router } = renderApp(['/']);
    await screen.findByRole('heading', { level: 2, name: /Step 1 of 5/i });
    await user.click(screen.getByRole('button', { name: 'Skip welcome' }));

    expect(await screen.findByRole('heading', { name: 'Find a thread.' })).toBeInTheDocument();
    expect(router.state.location.pathname).toBe('/');
    expect(screen.queryByRole('button', { name: 'Skip welcome' })).toBeNull();
  });

  it('resumes at saved step on relaunch and reopens cleanly from Help starting at step 1', async () => {
    const inProgress = makeWelcomeData({
      status: 'in_progress',
      current_step: 'tour',
      step_number: 3,
      completed_steps: ['books-folder', 'display'],
    });
    const completed = makeWelcomeData({
      status: 'completed',
      first_run_settled: true,
      should_auto_open: false,
      current_step: 'ai-assistant',
      step_number: 5,
      completed_steps: ['books-folder', 'display', 'tour', 'demo', 'ai-assistant'],
      completed_at: '2026-12-07T00:00:00Z',
    });

    let activeWelcome = inProgress;
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url === '/api/ui/welcome') {
          return jsonResponse({
            page: 'welcome',
            title: 'Welcome to The Reading Room',
            nav: 'help',
            data: activeWelcome,
          });
        }
        if (url === '/api/ui/help') {
          return jsonResponse({
            page: 'help',
            title: 'Help',
            nav: 'help',
            data: makeHelpData(activeWelcome),
          });
        }
        throw new Error(`Unexpected fetch: ${url}`);
      }),
    );

    // Resume opens directly at Step 3 (Tour).
    const resumedView = renderApp(['/welcome']);
    expect(
      await screen.findByRole('heading', { level: 2, name: /Step 3 of 5: Tour the main places/i }),
    ).toBeInTheDocument();
    resumedView.unmount();

    // After completion, Help offers "Reopen welcome tour" which opens at Step 1 in reopened mode.
    activeWelcome = completed;
    const user = userEvent.setup();
    renderApp(['/help']);
    const reopenLink = await screen.findByRole('link', { name: 'Reopen welcome tour' });
    await user.click(reopenLink);
    expect(
      await screen.findByRole('heading', {
        level: 2,
        name: /Step 1 of 5: Choose your books folder/i,
      }),
    ).toBeInTheDocument();
    expect(screen.getByText(/Reopened from Help/i)).toBeInTheDocument();
  });

  it('defers AI setup on Step 5 and Help when a books-folder switch is pending, with binding-aware restart copy', async () => {
    const pendingBound = makeWelcomeData({
      status: 'in_progress',
      current_step: 'ai-assistant',
      step_number: 5,
      books_folder: {
        current_path: '/tmp/books-a',
        chosen_path: '/tmp/books-b',
        pending_switch: true,
        exists: true,
        writable: true,
        confirmed: true,
        book_count: null,
        root_source: 'checkout binding',
        binding_available: true,
        env_override_active: false,
      },
    });
    const pendingExplicit = makeWelcomeData({
      ...pendingBound,
      books_folder: {
        ...pendingBound.books_folder,
        binding_available: false,
        env_override_active: true,
        root_source: 'LIBRARY_ROOT',
      },
    });

    let active = pendingBound;
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url === '/api/ui/welcome') {
          return jsonResponse({
            page: 'welcome',
            title: 'Welcome to The Reading Room',
            nav: 'help',
            data: active,
          });
        }
        if (url === '/api/ui/help') {
          return jsonResponse({
            page: 'help',
            title: 'Help',
            nav: 'help',
            data: makeHelpData(active),
          });
        }
        throw new Error(`Unexpected fetch: ${url}`);
      }),
    );

    // Bound pending switch: Step 5 omits "Set up the AI assistant" and tells user to reopen in B.
    const view1 = renderApp(['/welcome?step=ai-assistant']);
    await screen.findByRole('heading', { level: 2, name: /Step 5 of 5/i });
    expect(screen.queryByRole('button', { name: 'Set up the AI assistant' })).toBeNull();
    expect(screen.getByText(/reopen The Reading Room/i)).toBeInTheDocument();
    view1.unmount();

    // Explicit override pending switch: Step 1 & Step 5 explain explicit launch folder setting,
    // and null book_count displays distinct unavailable text rather than zero.
    active = pendingExplicit;
    const view2 = renderApp(['/welcome?step=books-folder']);
    await screen.findByRole('heading', { level: 2, name: /Step 1 of 5/i });
    expect(screen.getByText(/Could not read the current book count/i)).toBeInTheDocument();
    expect(screen.getByText(/started with an explicit folder setting/i)).toBeInTheDocument();
    view2.unmount();

    const view3 = renderApp(['/help']);
    await screen.findByRole('heading', { level: 2, name: 'Welcome tour' });
    expect(screen.getByText(/Could not read the current book count/i)).toBeInTheDocument();
    expect(screen.queryByRole('link', { name: 'Set up the AI assistant' })).toBeNull();
    expect(screen.getByText(/started with an explicit folder setting/i)).toBeInTheDocument();
    view3.unmount();
  });

  it('distinguishes ?reopen=1 from persisted first_run_settled on an unfinished tour', async () => {
    let skipCalls = 0;
    const unsettled = makeWelcomeData({
      status: 'in_progress',
      first_run_settled: false,
      should_auto_open: true,
      current_step: 'tour',
      step_number: 3,
      completed_steps: ['books-folder', 'display'],
    });
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url === '/api/ui/bootstrap') return jsonResponse({ csrf: 'c'.repeat(64) });
        if (url === '/api/ui/welcome') {
          return jsonResponse({
            page: 'welcome',
            title: 'Welcome to The Reading Room',
            nav: 'help',
            data: unsettled,
          });
        }
        if (url === '/api/ui/') {
          return jsonResponse({
            page: 'search',
            title: 'Find a thread',
            nav: 'search',
            data: {
              q: '',
              selected_focus: '',
              mode: '',
              filters: {},
              focuses: [],
              result: null,
              engine: '',
              welcome_prompt: {
                should_auto_open: false,
                status: 'skipped',
                current_step: 'tour',
                step_number: 3,
                total_steps: 5,
                first_run_settled: true,
                unavailable: false,
              },
            },
          });
        }
        if (url === '/api/welcome/skip' && init?.method === 'POST') {
          skipCalls += 1;
          return jsonResponse({
            ok: true,
            message: 'Welcome tour skipped.',
            welcome: {
              ...unsettled,
              status: 'skipped',
              first_run_settled: true,
              should_auto_open: false,
            },
          });
        }
        throw new Error(`Unexpected fetch: ${url}`);
      }),
    );

    const user = userEvent.setup();
    renderApp(['/welcome?reopen=1']);
    // Starts at Step 1 because ?reopen=1 requested Step 1, but does NOT claim settled!
    await screen.findByRole('heading', {
      level: 2,
      name: /Step 1 of 5: Choose your books folder/i,
    });
    expect(screen.queryByText(/already settled/i)).toBeNull();
    expect(screen.queryByRole('button', { name: 'Close welcome and return to Help' })).toBeNull();

    // Clicking "Skip welcome" persists skip to backend rather than quietly returning to Help.
    await user.click(screen.getByRole('button', { name: 'Skip welcome' }));
    await screen.findByRole('heading', { name: 'Find a thread.' });
    expect(skipCalls).toBe(1);
  });

  it('refreshes /welcome React Query cache on step saves so returning via Help resumes at saved step', async () => {
    let serverWelcome = makeWelcomeData();
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url === '/api/ui/bootstrap') return jsonResponse({ csrf: 'd'.repeat(64) });
        if (url === '/api/ui/welcome') {
          return jsonResponse({
            page: 'welcome',
            title: 'Welcome to The Reading Room',
            nav: 'help',
            data: serverWelcome,
          });
        }
        if (url === '/api/ui/help') {
          return jsonResponse({
            page: 'help',
            title: 'Help',
            nav: 'help',
            data: makeHelpData(serverWelcome),
          });
        }
        if (url === '/api/welcome/progress' && init?.method === 'POST') {
          const body = JSON.parse(String(init.body));
          const nextStep = body.fields.current_step;
          serverWelcome = makeWelcomeData({
            status: 'in_progress',
            current_step: nextStep,
            step_number: nextStep === 'tour' ? 3 : 2,
          });
          return jsonResponse({
            ok: true,
            message: `Moved to ${nextStep}.`,
            welcome: serverWelcome,
          });
        }
        throw new Error(`Unexpected fetch: ${url}`);
      }),
    );

    const user = userEvent.setup();
    const { router } = renderApp(['/welcome']);
    await screen.findByRole('heading', { level: 2, name: /Step 1 of 5/i });

    await user.click(screen.getByRole('button', { name: /Step 3 of 5/i }));
    await screen.findByRole('heading', { level: 2, name: /Step 3 of 5: Tour the main places/i });

    // Leave welcome via Step 3 link, visit Help, click Resume welcome tour -> must land on Step 3.
    await user.click(screen.getByRole('link', { name: 'Open The shelves' }));
    await screen.findByRole('heading', { name: 'The shelves' });

    await router.navigate('/help');
    const resumeLink = await screen.findByRole('link', { name: 'Resume welcome tour' });
    await user.click(resumeLink);
    expect(
      await screen.findByRole('heading', { level: 2, name: /Step 3 of 5: Tour the main places/i }),
    ).toBeInTheDocument();
  });

  it('preserves unsent search drafts on POP navigation and does not hijack hash landings', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url === '/api/ui/') {
          return jsonResponse({
            page: 'search',
            title: 'Find a thread',
            nav: 'search',
            data: {
              q: '',
              selected_focus: '',
              mode: '',
              filters: {},
              focuses: [],
              result: null,
              engine: '',
              welcome_prompt: {
                should_auto_open: true,
                status: 'pending',
                current_step: 'books-folder',
                step_number: 1,
                total_steps: 5,
                first_run_settled: false,
                unavailable: false,
              },
            },
          });
        }
        throw new Error(`Unexpected fetch: ${url}`);
      }),
    );

    // 1. Restored unsent search draft (result: null) on POP must NOT redirect to /welcome.
    const client1 = new QueryClient({ defaultOptions: queryClient.getDefaultOptions() });
    const router1 = createMemoryRouter(
      [
        { path: '/', Component: SearchPage },
        { path: '/welcome', Component: WelcomePage },
      ],
      {
        initialEntries: [
          {
            pathname: '/',
            state: {
              readingRoomSearch: {
                version: 2,
                fields: {
                  q: 'unsent draft query',
                  focus: '',
                  mode: '',
                  engine: '',
                  subject: '',
                  form: '',
                  book: '',
                  author: '',
                  text_type: '',
                },
                result: null,
                submitted: '',
                disclosures: [],
              },
            },
          },
        ],
      },
    );
    const v1 = render(
      <QueryClientProvider client={client1}>
        <RouterProvider router={router1} />
      </QueryClientProvider>,
    );
    expect(await screen.findByRole('heading', { name: 'Find a thread.' })).toBeInTheDocument();
    expect(router1.state.location.pathname).toBe('/');
    expect(screen.getByDisplayValue('unsent draft query')).toBeInTheDocument();
    v1.unmount();

    // 2. Hash landing on /#section must NOT redirect to /welcome.
    const { router: router2 } = renderApp(['/#main']);
    expect(await screen.findByRole('heading', { name: 'Find a thread.' })).toBeInTheDocument();
    expect(router2.state.location.pathname).toBe('/');
    expect(router2.state.location.hash).toBe('#main');
  });

  it('saves completion for a pending books-folder switch even when the current library is already settled', async () => {
    let completeCalls = 0;
    const settledPending = makeWelcomeData({
      status: 'completed',
      first_run_settled: true,
      should_auto_open: false,
      current_step: 'ai-assistant',
      step_number: 5,
      completed_steps: ['books-folder', 'display', 'tour', 'demo', 'ai-assistant'],
      completed_at: '2026-12-07T00:00:00Z',
      books_folder: {
        current_path: '/tmp/books-settled-a',
        chosen_path: '/tmp/books-fresh-b',
        pending_switch: true,
        exists: true,
        writable: true,
        confirmed: true,
        book_count: 1,
        root_source: 'checkout binding',
        binding_available: true,
        env_override_active: false,
      },
    });
    const settledNoSwitch = makeWelcomeData({
      ...settledPending,
      books_folder: {
        ...settledPending.books_folder,
        chosen_path: '/tmp/books-settled-a',
        pending_switch: false,
      },
    });

    let activeWelcome = settledPending;
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url === '/api/ui/bootstrap') return jsonResponse({ csrf: 'e'.repeat(64) });
        if (url === '/api/ui/welcome') {
          return jsonResponse({
            page: 'welcome',
            title: 'Welcome to The Reading Room',
            nav: 'help',
            data: activeWelcome,
          });
        }
        if (url === '/api/ui/help') {
          return jsonResponse({
            page: 'help',
            title: 'Help',
            nav: 'help',
            data: makeHelpData(activeWelcome),
          });
        }
        if (url === '/api/welcome/complete' && init?.method === 'POST') {
          completeCalls += 1;
          return jsonResponse({
            ok: true,
            message: 'Welcome tour complete.',
            welcome: activeWelcome,
          });
        }
        throw new Error(`Unexpected fetch: ${url}`);
      }),
    );

    const user = userEvent.setup();

    // Pending switch on an already-settled library -> Done MUST call POST /api/welcome/complete.
    const view1 = renderApp(['/welcome?reopen=1&step=ai-assistant']);
    await screen.findByRole('heading', { level: 2, name: /Step 5 of 5/i });
    await user.click(screen.getByRole('button', { name: 'Done with welcome' }));
    await screen.findByRole('heading', { level: 2, name: 'Welcome tour' });
    expect(completeCalls).toBe(1);
    view1.unmount();

    // No pending switch on an already-settled library -> Done returns to Help without extra POST.
    activeWelcome = settledNoSwitch;
    const view2 = renderApp(['/welcome?reopen=1&step=ai-assistant']);
    await screen.findByRole('heading', { level: 2, name: /Step 5 of 5/i });
    await user.click(screen.getByRole('button', { name: 'Done with welcome' }));
    await screen.findByRole('heading', { level: 2, name: 'Welcome tour' });
    expect(completeCalls).toBe(1);
    view2.unmount();
  });
});
