import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { Link, createMemoryRouter, RouterProvider } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { pageKey, type Fields, type UiPage } from '../api';
import { EvaluationPage, clearEvaluationDraftCache } from './EvaluationPage';

function makeEvaluationPage(overrides: Record<string, unknown> = {}): UiPage {
  return {
    page: 'evaluation',
    title: 'Retrieval evaluation',
    nav: 'status',
    data: {
      status: {
        golden_set_exists: true,
        version: 3,
        total_queries: 2,
        status_counts: { pending: 2, approved: 0, skipped: 0 },
        query_type_counts: {
          direct: 2,
          connection: 0,
          scripture: 0,
          entity: 0,
          conceptual: 0,
          no_support: 0,
        },
        cached_embedding_queries: 1,
        cache: {
          config_dirs: 1,
          cached_vector_files: 1,
          indexed_query_records: 1,
          unindexed_cached_vectors: 0,
          pilot_queries_available: false,
          pilot_queries_count: 0,
          pilot_baseline_available: true,
        },
        baseline_imported: true,
        registered_engines: [
          { name: 'exact', description: 'Exact', local_only: true, metadata: {} },
        ],
      },
      filter_status: 'pending',
      filter_query_type: '',
      query_types: [
        { key: 'direct', label: 'Direct passage or phrase' },
        { key: 'connection', label: 'Cross-book connection' },
        { key: 'scripture', label: 'Scripture reference or commentary' },
        { key: 'entity', label: 'Person, work, or named entity' },
        { key: 'conceptual', label: 'Conceptual or thematic question' },
        { key: 'no_support', label: 'No supporting holding (unanswerable)' },
      ],
      queue_total: 2,
      queue_index: 1,
      queue: [
        {
          id: 'evalq_1',
          query: 'copper birds beside the river',
          query_type: 'direct',
          status: 'pending',
          relevant_count: 0,
          has_cached_embedding: true,
          url: '/evaluation?query_id=evalq_1',
        },
        {
          id: 'evalq_2',
          query: 'silver bells in the morning',
          query_type: 'direct',
          status: 'pending',
          relevant_count: 0,
          has_cached_embedding: false,
          url: '/evaluation?query_id=evalq_2',
        },
      ],
      current_query: {
        id: 'evalq_1',
        query: 'copper birds beside the river',
        query_type: 'direct',
        status: 'pending',
        source: 'semantic_query_cache',
        source_detail: 'semantic/queries/abc',
        has_cached_embedding: true,
        cached_embedding_engines: ['openai'],
        relevant_passage_ids: [],
        relevant_section_ids: [],
        relevant_work_ids: [],
        not_relevant_passage_ids: [],
        extra_relevant_ids: [],
        notes: '',
        candidates: [
          {
            passage_id: 'passage_1',
            work_id: 'work_1',
            section_id: 'section_1',
            title: 'River Anthology',
            attribution: 'J. Example',
            heading: 'A gathering',
            location: 'River.docx · block 2',
            excerpt: 'Copper birds gather beside the river in the morning.',
            candidate_engines: ['exact'],
            candidate_rank: 1,
            judgment: 'unjudged',
            read_url: '/read/passage_1',
          },
          {
            passage_id: 'passage_2',
            work_id: 'work_1',
            section_id: 'section_2',
            title: 'River Anthology',
            attribution: 'J. Example',
            heading: 'Another chapter',
            location: 'River.docx · block 4',
            excerpt: 'Silver bells mark the quiet hours.',
            candidate_engines: ['exact'],
            candidate_rank: 2,
            judgment: 'unjudged',
            read_url: '/read/passage_2',
          },
        ],
      },
      previous_url: null,
      next_url: '/evaluation?query_id=evalq_2',
      version: 3,
      baseline: {
        source_kind: 'frozen_pilot',
        comparability_note:
          'Historical reference imported read-only from the frozen 12-book pilot.',
        engines: {
          exact: {
            label: 'Local FTS5 exact baseline (frozen pilot)',
            reported_metrics: {
              mrr_at_10: 0.73,
              known_anchor_hit_at_5: 0.818,
              answerable_queries: 22,
            },
          },
          local: {
            label: 'intfloat/multilingual-e5-small (frozen pilot)',
            reported_metrics: {
              mrr_at_10: 0.51,
              known_anchor_hit_at_5: 0.682,
              answerable_queries: 22,
            },
          },
          openai: {
            label: 'text-embedding-3-large (frozen pilot)',
            reported_metrics: {
              mrr_at_10: 0.7,
              known_anchor_hit_at_5: 0.818,
              answerable_queries: 22,
            },
          },
        },
      },
      latest_report: {
        report_id: 'eval_1234567890abcdef1234',
        answerable_query_count: 2,
        no_support_query_count: 0,
        paid_requests_made: 0,
        config: {
          ks: [1, 5, 10],
          confidence_level: 0.95,
          bootstrap_resamples: 2000,
        },
        warnings: [],
        engines: {
          exact: {
            overall: {
              answerable_queries: 2,
              evaluated_queries: 2,
              mrr: { mean: 0.75, ci_low: 0.5, ci_high: 1.0, n: 2, resamples: 2000 },
              hit_at: {
                '1': { mean: 0.5, ci_low: 0.0, ci_high: 1.0, n: 2, resamples: 2000 },
                '5': { mean: 1.0, ci_low: 1.0, ci_high: 1.0, n: 2, resamples: 2000 },
                '10': { mean: 1.0, ci_low: 1.0, ci_high: 1.0, n: 2, resamples: 2000 },
              },
              latency_ms: { median: 2.5 },
            },
          },
        },
        comparisons: [],
      },
      saved: false,
      message: '',
      error: '',
      ...overrides,
    },
  };
}

function renderEvaluation(
  page: UiPage,
  path = '/evaluation',
  post?: (url: string, fields: Fields) => Response,
) {
  const requests: { path: string; fields: Fields }[] = [];
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === '/api/ui/bootstrap') return Response.json({ csrf: 'test-csrf' });
      if (init?.method === 'POST') {
        const fields = (JSON.parse(String(init.body)) as { fields: Fields }).fields;
        requests.push({ path: url, fields });
        return post?.(url, fields) ?? Response.json(page);
      }
      return Response.json(page);
    }),
  );
  const client = new QueryClient({
    defaultOptions: { queries: { staleTime: Infinity, retry: false }, mutations: { retry: false } },
  });
  client.setQueryData(pageKey(path), page);
  const router = createMemoryRouter([{ path: '*', element: <EvaluationPage /> }], {
    initialEntries: [path],
  });
  const view = render(
    <QueryClientProvider client={client}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  return { requests, router, client, ...view };
}

afterEach(() => {
  vi.unstubAllGlobals();
  clearEvaluationDraftCache();
});

describe('EvaluationPage', () => {
  it('renders live region, candidate judgment radios, pilot baseline, and submits judgments', async () => {
    const page = makeEvaluationPage();
    const { requests } = renderEvaluation(page, '/evaluation', () =>
      Response.json({ redirect: '/evaluation?query_id=evalq_2&saved=true&notice=approved' }),
    );

    expect(screen.getByRole('status')).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: 'Question 1 of 2' })).toBeInTheDocument();
    expect(
      screen.getByText('copper birds beside the river', { selector: 'p.eval-query-text' }),
    ).toBeInTheDocument();
    expect(screen.getByText('0.730')).toBeInTheDocument();
    expect(screen.getByText('0.510')).toBeInTheDocument();
    expect(screen.getByText('0.700')).toBeInTheDocument();

    const firstGroup = screen.getByRole('group', {
      name: /Relevance judgment for candidate 1: River Anthology/i,
    });
    const secondGroup = screen.getByRole('group', {
      name: /Relevance judgment for candidate 2: River Anthology/i,
    });
    fireEvent.click(within(firstGroup).getByRole('radio', { name: 'Relevant' }));
    fireEvent.click(within(secondGroup).getByRole('radio', { name: 'Not relevant' }));
    fireEvent.change(screen.getByLabelText('Reviewer notes (optional)'), {
      target: { value: 'Direct hit confirmed.' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Approve and go to next' }));

    await waitFor(() => expect(requests).toHaveLength(1));
    expect(requests[0].path).toBe('/api/ui/evaluation/judge');
    expect(requests[0].fields).toMatchObject({
      query_id: 'evalq_1',
      version: '3',
      query_type: 'direct',
      relevant_ids: 'passage_1',
      not_relevant_ids: 'passage_2',
      notes: 'Direct hit confirmed.',
      action: 'approve_next',
    });
  });

  it('preserves unsaved notes and announces validation errors on HTTP 400', async () => {
    const page = makeEvaluationPage();
    renderEvaluation(page, '/evaluation', () =>
      Response.json(
        makeEvaluationPage({
          error: 'Mark at least one relevant passage before approving this question.',
        }),
        { status: 400 },
      ),
    );

    const notesInput = screen.getByLabelText('Reviewer notes (optional)');
    fireEvent.change(notesInput, { target: { value: 'Keep this unsaved note' } });
    fireEvent.click(screen.getByRole('button', { name: 'Approve and go to next' }));

    await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent(/relevant passage/i));
    expect(notesInput).toHaveValue('Keep this unsaved note');
  });

  it('preserves local draft and original base version on HTTP 409 conflict until reconciled', async () => {
    const page = makeEvaluationPage();
    const conflictResponse = makeEvaluationPage({
      version: 4,
      error: 'The golden query set changed in another session. Reload before saving.',
      current_query: {
        ...(page.data.current_query as Record<string, unknown>),
        notes: 'Server saved note from another tab',
      },
    });
    let callCount = 0;
    const { requests } = renderEvaluation(page, '/evaluation', () => {
      callCount += 1;
      if (callCount === 1) return Response.json(conflictResponse, { status: 409 });
      return Response.json({ redirect: '/evaluation?query_id=evalq_2&saved=true&notice=approved' });
    });

    const firstGroup = screen.getByRole('group', {
      name: /Relevance judgment for candidate 1: River Anthology/i,
    });
    fireEvent.click(within(firstGroup).getByRole('radio', { name: 'Relevant' }));
    const notesInput = screen.getByLabelText('Reviewer notes (optional)');
    fireEvent.change(notesInput, { target: { value: 'My local unsaved draft note' } });
    fireEvent.click(screen.getByRole('button', { name: 'Approve and go to next' }));

    await waitFor(() =>
      expect(
        screen.getByRole('heading', { name: 'Newer saved version found' }),
      ).toBeInTheDocument(),
    );
    expect(notesInput).toHaveValue('My local unsaved draft note');
    expect(within(firstGroup).getByRole('radio', { name: 'Relevant' })).toBeChecked();
    expect(screen.getByText('Server saved note from another tab')).toBeInTheDocument();
    expect(requests[0].fields.version).toBe('3');

    fireEvent.click(screen.getByRole('button', { name: 'Keep my local edits for version 4' }));
    expect(notesInput).toHaveValue('My local unsaved draft note');
    fireEvent.click(screen.getByRole('button', { name: 'Approve and go to next' }));
    await waitFor(() => expect(requests).toHaveLength(2));
    expect(requests[1].fields.version).toBe('4');
    expect(requests[1].fields.notes).toBe('My local unsaved draft note');
  });

  it('shows empty filter state cleanly when no questions remain', () => {
    const page = makeEvaluationPage({
      queue_total: 0,
      queue_index: 0,
      queue: [],
      current_query: null,
      previous_url: null,
      next_url: null,
    });
    renderEvaluation(page);
    expect(
      screen.getByRole('heading', { name: 'No questions in this filter' }),
    ).toBeInTheDocument();
  });

  it('keeps the role="status" live region permanently mounted across loading and question transitions', async () => {
    const page1 = makeEvaluationPage();
    const page2 = makeEvaluationPage({
      queue_index: 2,
      previous_url: '/evaluation?query_id=evalq_1',
      next_url: null,
      current_query: {
        ...(page1.data.current_query as Record<string, unknown>),
        id: 'evalq_2',
        query: 'silver bells in the morning',
      },
    });
    let resolveFirst!: (resp: Response) => void;
    let resolveSecond!: (resp: Response) => void;
    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL) => {
        const url = String(input);
        if (url === '/api/ui/evaluation') {
          return new Promise<Response>((resolve) => {
            resolveFirst = resolve;
          });
        }
        if (url === '/api/ui/evaluation?query_id=evalq_2') {
          return new Promise<Response>((resolve) => {
            resolveSecond = resolve;
          });
        }
        return Promise.resolve(Response.json(page1));
      }),
    );
    const client = new QueryClient({
      defaultOptions: {
        queries: { staleTime: Infinity, retry: false },
        mutations: { retry: false },
      },
    });
    const router = createMemoryRouter([{ path: '*', element: <EvaluationPage /> }], {
      initialEntries: ['/evaluation'],
    });
    render(
      <QueryClientProvider client={client}>
        <RouterProvider router={router} />
      </QueryClientProvider>,
    );

    const liveNode = screen.getByRole('status');
    expect(liveNode).toHaveTextContent('Opening retrieval evaluation…');

    resolveFirst(Response.json(page1));
    await waitFor(() =>
      expect(screen.getByRole('heading', { name: 'Question 1 of 2' })).toBeInTheDocument(),
    );
    expect(screen.getByRole('status')).toBe(liveNode);

    fireEvent.click(screen.getByRole('link', { name: 'Next question' }));
    await waitFor(() => expect(liveNode).toHaveTextContent('Opening retrieval evaluation…'));
    expect(screen.getByRole('status')).toBe(liveNode);

    resolveSecond(Response.json(page2));
    await waitFor(() =>
      expect(screen.getByRole('heading', { name: 'Question 2 of 2' })).toBeInTheDocument(),
    );
    expect(screen.getByRole('status')).toBe(liveNode);
  });

  it('updates live status off pending text on repeated same-URL saves and candidate refreshes', async () => {
    const savedPath = '/evaluation?query_id=evalq_1&saved=true&notice=saved';
    const savedPage = makeEvaluationPage({
      saved: true,
      message: 'Judgment saved privately.',
    });
    const { requests } = renderEvaluation(savedPage, savedPath, () =>
      Response.json({ redirect: savedPath }),
    );

    fireEvent.click(screen.getByRole('button', { name: 'Save without approving' }));
    await waitFor(() => expect(requests).toHaveLength(1));
    await waitFor(() =>
      expect(screen.getByRole('status')).toHaveTextContent('Judgment saved privately.'),
    );

    fireEvent.click(screen.getByRole('button', { name: 'Save without approving' }));
    await waitFor(() => expect(requests).toHaveLength(2));
    await waitFor(() =>
      expect(screen.getByRole('status')).toHaveTextContent('Judgment saved privately.'),
    );

    // Repeat with same-URL candidate refresh.
    const refreshPath = '/evaluation?query_id=evalq_1&notice=refreshed';
    const refreshPage = makeEvaluationPage({
      message: 'Refreshed local candidate passages without paid requests.',
    });
    const refreshView = renderEvaluation(refreshPage, refreshPath, () =>
      Response.json({ redirect: refreshPath }),
    );
    const refreshButtons = refreshView.getAllByRole('button', { name: 'Refresh local candidates' });
    const latestRefreshButton = refreshButtons[refreshButtons.length - 1];
    fireEvent.click(latestRefreshButton);
    await waitFor(() => expect(refreshView.requests).toHaveLength(1));
    fireEvent.click(latestRefreshButton);
    await waitFor(() => expect(refreshView.requests).toHaveLength(2));
    const statuses = refreshView.getAllByRole('status');
    await waitFor(() =>
      expect(statuses[statuses.length - 1]).toHaveTextContent(
        'Refreshed local candidate passages without paid requests.',
      ),
    );
  });

  it('moves focus cleanly on approve-next navigation without refetching the previous URL', async () => {
    const page1 = makeEvaluationPage();
    const page2 = makeEvaluationPage({
      queue_index: 2,
      previous_url: '/evaluation?query_id=evalq_1',
      next_url: null,
      saved: true,
      message: 'Judgment approved and saved privately.',
      current_query: {
        ...(page1.data.current_query as Record<string, unknown>),
        id: 'evalq_2',
        query: 'silver bells in the morning',
      },
    });
    const fetchedUrls: string[] = [];
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url === '/api/ui/bootstrap') return Response.json({ csrf: 'test-csrf' });
        if (init?.method === 'POST') {
          return Response.json({
            redirect: '/evaluation?query_id=evalq_2&saved=true&notice=approved',
          });
        }
        fetchedUrls.push(url);
        return Response.json(page2);
      }),
    );
    const client = new QueryClient({
      defaultOptions: {
        queries: { staleTime: Infinity, retry: false },
        mutations: { retry: false },
      },
    });
    client.setQueryData(pageKey('/evaluation'), page1);
    const router = createMemoryRouter([{ path: '*', element: <EvaluationPage /> }], {
      initialEntries: ['/evaluation'],
    });
    render(
      <QueryClientProvider client={client}>
        <RouterProvider router={router} />
      </QueryClientProvider>,
    );

    const approveBtn = screen.getByRole('button', { name: 'Approve and go to next' });
    approveBtn.focus();
    fireEvent.click(approveBtn);

    const nextHeading = await screen.findByRole('heading', { name: 'Question 2 of 2' });
    await waitFor(() => expect(nextHeading).toHaveFocus());
    expect(fetchedUrls).toEqual(['/api/ui/evaluation?query_id=evalq_2&saved=true&notice=approved']);
  });

  it('moves focus cleanly on conflict reload/reconcile and fixes Add Question 409 retry with query_id', async () => {
    const q2Path = '/evaluation?query_id=evalq_2';
    const q2Page = makeEvaluationPage({
      queue_index: 2,
      previous_url: '/evaluation?query_id=evalq_1',
      next_url: null,
      current_query: {
        ...(makeEvaluationPage().data.current_query as Record<string, unknown>),
        id: 'evalq_2',
        query: 'silver bells in the morning',
        notes: 'Initial Q2 note',
      },
    });
    const q2Conflict = makeEvaluationPage({
      version: 4,
      queue_index: 2,
      error: 'The golden query set changed in another session. Reload before saving.',
      current_query: {
        ...(q2Page.data.current_query as Record<string, unknown>),
        notes: 'Server Q2 note at v4',
      },
    });
    let addCalls = 0;
    const { requests } = renderEvaluation(q2Page, q2Path, (url) => {
      if (url === '/api/ui/evaluation/add') {
        addCalls += 1;
        if (addCalls === 1) return Response.json(q2Conflict, { status: 409 });
        return Response.json({ redirect: '/evaluation?query_id=evalq_3&saved=true&notice=added' });
      }
      return Response.json(q2Conflict, { status: 409 });
    });

    // Trigger 409 from Add Question while viewing Q2.
    fireEvent.change(screen.getByLabelText('Research question'), {
      target: { value: 'autumn leaves in the courtyard' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Add question' }));

    await waitFor(() =>
      expect(
        screen.getByRole('heading', { name: 'Newer saved version found' }),
      ).toBeInTheDocument(),
    );
    expect(requests[0].fields.version).toBe('3');
    expect(requests[0].fields.query_id).toBe('evalq_2');

    // Reconcile draft to version 4: focus moves to current heading (not <body>) and retry uses version 4.
    const keepBtn = screen.getByRole('button', { name: 'Keep my local edits for version 4' });
    keepBtn.focus();
    fireEvent.click(keepBtn);
    await waitFor(() =>
      expect(screen.getByRole('heading', { name: 'Question 2 of 2' })).toHaveFocus(),
    );

    fireEvent.click(screen.getByRole('button', { name: 'Add question' }));
    await waitFor(() => expect(requests).toHaveLength(2));
    expect(requests[1].fields.version).toBe('4');
    expect(requests[1].fields.query_id).toBe('evalq_2');

    // Wait for the redirected page to finish loading, then verify Reload saved version restores focus and announcement.
    const saveBtn = await screen.findByRole('button', { name: 'Save without approving' });
    fireEvent.click(saveBtn);
    await waitFor(() =>
      expect(
        screen.getByRole('heading', { name: 'Newer saved version found' }),
      ).toBeInTheDocument(),
    );
    const reloadBtn = screen.getByRole('button', {
      name: 'Reload saved version (discard my local edits)',
    });
    reloadBtn.focus();
    fireEvent.click(reloadBtn);
    await waitFor(() =>
      expect(screen.getByRole('heading', { name: 'Question 2 of 2' })).toHaveFocus(),
    );
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(screen.getByRole('status')).toHaveTextContent(
      'Loaded the newer saved version; previous unsaved edits were discarded.',
    );
  });

  it('displays and submits cleared explicit relevant section IDs when switching to no_support', async () => {
    const base = makeEvaluationPage();
    const sectionPage = makeEvaluationPage({
      current_query: {
        ...(base.data.current_query as Record<string, unknown>),
        query_type: 'conceptual',
        explicit_relevant_section_ids: ['sec_pilot_1'],
        relevant_section_ids: ['sec_pilot_1'],
      },
    });
    const { requests } = renderEvaluation(sectionPage, '/evaluation', () =>
      Response.json({ redirect: '/evaluation?query_id=evalq_2&saved=true&notice=approved' }),
    );

    const secInput = screen.getByLabelText(
      'Explicit relevant section IDs (optional, one per line)',
    );
    expect(secInput).toHaveValue('sec_pilot_1');

    fireEvent.change(secInput, { target: { value: '' } });
    fireEvent.change(screen.getByLabelText('Query type'), { target: { value: 'no_support' } });
    fireEvent.click(screen.getByRole('button', { name: 'Approve and go to next' }));

    await waitFor(() => expect(requests).toHaveLength(1));
    expect(requests[0].fields).toMatchObject({
      query_id: 'evalq_1',
      query_type: 'no_support',
      explicit_section_ids: '',
      action: 'approve_next',
    });
  });

  it('transfers focus to the loaded heading after a successful Try again retry', async () => {
    const page1 = makeEvaluationPage();
    let calls = 0;
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => {
        calls += 1;
        if (calls === 1) {
          return Response.json({ error: 'Temporary load failure.' }, { status: 500 });
        }
        return Response.json(page1);
      }),
    );
    const client = new QueryClient({
      defaultOptions: {
        queries: { staleTime: Infinity, retry: false },
        mutations: { retry: false },
      },
    });
    const router = createMemoryRouter([{ path: '*', element: <EvaluationPage /> }], {
      initialEntries: ['/evaluation'],
    });
    render(
      <QueryClientProvider client={client}>
        <RouterProvider router={router} />
      </QueryClientProvider>,
    );

    const retryBtn = await screen.findByRole('button', { name: 'Try again' });
    retryBtn.focus();
    fireEvent.click(retryBtn);

    const heading = await screen.findByRole('heading', { name: 'Question 1 of 2' });
    await waitFor(() => expect(heading).toHaveFocus());
  });

  it('preserves mid-request Add-form edits, round-trips extra not-relevant IDs, deduplicates counts, and renders dynamic report config/CIs', async () => {
    const base = makeEvaluationPage();
    const customPage = makeEvaluationPage({
      current_query: {
        ...(base.data.current_query as Record<string, unknown>),
        extra_not_relevant_ids: ['passage_cli_nr'],
      },
      latest_report: {
        report_id: 'eval_custom_config_1234',
        answerable_query_count: 2,
        no_support_query_count: 0,
        paid_requests_made: 0,
        config: {
          ks: [2, 4],
          confidence_level: 0.9,
          bootstrap_resamples: 500,
        },
        warnings: [],
        engines: {
          exact: {
            overall: {
              answerable_queries: 2,
              evaluated_queries: 2,
              mrr: { mean: 0.75, ci_low: 0.75, ci_high: 0.75, n: 2, resamples: 0 },
              hit_at: {
                '2': { mean: 0.5, ci_low: 0.25, ci_high: 0.75, n: 2, resamples: 500 },
                '4': { mean: 1.0, ci_low: 1.0, ci_high: 1.0, n: 1, resamples: 0 },
              },
              latency_ms: { median: 2.5 },
            },
          },
        },
        comparisons: [],
      },
    });
    let resolveAdd!: (resp: Response) => void;
    const requests: { path: string; fields: Fields }[] = [];
    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url === '/api/ui/bootstrap')
          return Promise.resolve(Response.json({ csrf: 'test-csrf' }));
        if (init?.method === 'POST') {
          const fields = (JSON.parse(String(init.body)) as { fields: Fields }).fields;
          requests.push({ path: url, fields });
          if (url === '/api/ui/evaluation/add') {
            return new Promise<Response>((resolve) => {
              resolveAdd = resolve;
            });
          }
          return Promise.resolve(Response.json({ redirect: '/evaluation' }));
        }
        return Promise.resolve(Response.json(customPage));
      }),
    );
    const client = new QueryClient({
      defaultOptions: {
        queries: { staleTime: Infinity, retry: false },
        mutations: { retry: false },
      },
    });
    client.setQueryData(pageKey('/evaluation'), customPage);
    const router = createMemoryRouter([{ path: '*', element: <EvaluationPage /> }], {
      initialEntries: ['/evaluation'],
    });
    render(
      <QueryClientProvider client={client}>
        <RouterProvider router={router} />
      </QueryClientProvider>,
    );

    // Dynamic report headers from config (90% CI, Hit@2, Hit@4) and CI suppression on resamples=0 / n=1.
    expect(screen.getByRole('columnheader', { name: 'MRR (90% CI)' })).toBeInTheDocument();
    expect(screen.getByRole('columnheader', { name: 'Hit@2' })).toBeInTheDocument();
    expect(screen.getByRole('columnheader', { name: 'Hit@4' })).toBeInTheDocument();
    expect(screen.getByText('0.750')).toBeInTheDocument();
    expect(screen.queryByText('0.750 [0.750, 0.750]')).not.toBeInTheDocument();
    expect(screen.getByText('50.0% (25.0%–75.0%)')).toBeInTheDocument();
    expect(screen.getByText('100.0%')).toBeInTheDocument();

    // Deduplicated relevant passage & explicit section counts.
    const firstGroup = screen.getByRole('group', {
      name: /Relevance judgment for candidate 1: River Anthology/i,
    });
    fireEvent.click(within(firstGroup).getByRole('radio', { name: 'Relevant' }));
    fireEvent.change(
      screen.getByLabelText('Additional relevant passage IDs (optional, one per line)'),
      {
        target: { value: 'passage_1\npassage_1' },
      },
    );
    fireEvent.change(
      screen.getByLabelText('Explicit relevant section IDs (optional, one per line)'),
      {
        target: { value: 'sec_1\nsec_1' },
      },
    );
    expect(
      screen.getByText(/Currently marked relevant: 1 passage, 1 explicit section\./i),
    ).toBeInTheDocument();

    // Non-candidate extra_not_relevant_ids round-trips on web save.
    expect(
      screen.getByLabelText('Additional not-relevant passage IDs (optional, one per line)'),
    ).toHaveValue('passage_cli_nr');
    fireEvent.click(screen.getByRole('button', { name: 'Save without approving' }));
    await waitFor(() => expect(requests).toHaveLength(1));
    expect(requests[0].fields.manual_not_relevant_ids).toBe('passage_cli_nr');

    // Wait for save refetch to finish before testing mid-request Add-form edit preservation.
    await waitFor(() =>
      expect(screen.getByRole('button', { name: 'Add question' })).toHaveAttribute(
        'aria-disabled',
        'false',
      ),
    );
    const addInput = screen.getByLabelText('Research question');
    fireEvent.change(addInput, { target: { value: 'first question' } });
    fireEvent.click(screen.getByRole('button', { name: 'Add question' }));
    await waitFor(() => expect(requests).toHaveLength(2));
    // User starts typing a different question while POST is still in flight.
    fireEvent.change(addInput, { target: { value: 'newer question typed mid-flight' } });
    resolveAdd(Response.json(customPage));
    await waitFor(() =>
      expect(screen.getByRole('button', { name: 'Add question' })).toHaveAttribute(
        'aria-disabled',
        'false',
      ),
    );
    expect(addInput).toHaveValue('newer question typed mid-flight');
  });

  it('expands baseline and report details on sidecar errors without contradictory empty-state copy', () => {
    const base = makeEvaluationPage();
    const errorPage = makeEvaluationPage({
      baseline: null,
      latest_report: null,
      status: {
        ...(base.data.status as Record<string, unknown>),
        baseline_imported: false,
        baseline_error: 'Pilot baseline reference is unavailable: malformed JSON',
        latest_report_error: 'Latest evaluation report is unavailable: malformed JSON',
      },
    });
    renderEvaluation(errorPage);

    const baselineSummary = screen.getByText('Frozen pilot baseline reference');
    const reportSummary = screen.getByText('Latest private evaluation report');
    expect(baselineSummary.closest('details')).toHaveAttribute('open');
    expect(reportSummary.closest('details')).toHaveAttribute('open');
    expect(
      screen.getByText('Pilot baseline reference is unavailable: malformed JSON'),
    ).toBeVisible();
    expect(
      screen.getByText('Latest evaluation report is unavailable: malformed JSON'),
    ).toBeVisible();
    expect(
      screen.queryByText(/No private evaluation report has been generated yet/i),
    ).not.toBeInTheDocument();
  });

  it('disambiguates candidate context links for repeated book titles and renders null pilot answerable_queries as Not recorded', () => {
    const base = makeEvaluationPage();
    const page = makeEvaluationPage({
      current_query: {
        ...(base.data.current_query as Record<string, unknown>),
        candidates: [
          {
            passage_id: 'passage_1',
            work_id: 'work_1',
            section_id: 'section_1',
            title: 'River Voices',
            attribution: 'Rowan Vale',
            heading: 'Water and memory',
            location: 'p. 12',
            excerpt: 'First passage excerpt.',
            candidate_engines: ['exact'],
            candidate_rank: 1,
            judgment: 'unjudged',
            read_url: '/read/passage_1',
          },
          {
            passage_id: 'passage_2',
            work_id: 'work_1',
            section_id: 'section_2',
            title: 'River Voices',
            attribution: 'Rowan Vale',
            heading: 'Evening bells',
            location: 'p. 44',
            excerpt: 'Second passage excerpt.',
            candidate_engines: ['exact'],
            candidate_rank: 2,
            judgment: 'unjudged',
            read_url: '/read/passage_2',
          },
        ],
      },
      baseline: {
        comparability_note: 'Historical 12-book pilot reference.',
        engines: {
          exact: {
            label: 'Exact-text (FTS5)',
            reported_metrics: {
              mrr_at_10: 0.45,
              known_anchor_hit_at_5: 0.55,
              answerable_queries: null,
            },
          },
          openai: {
            label: 'OpenAI (text-embedding-3-large)',
            reported_metrics: {
              mrr_at_10: 0.72,
              known_anchor_hit_at_5: 0.82,
              answerable_queries: 22,
            },
          },
        },
      },
    });
    renderEvaluation(page);

    const link1 = screen.getByRole('link', {
      name: /Read candidate 1 \(River Voices\) in context/i,
    });
    const link2 = screen.getByRole('link', {
      name: /Read candidate 2 \(River Voices\) in context/i,
    });
    expect(link1).toHaveAttribute('href', '/read/passage_1');
    expect(link2).toHaveAttribute('href', '/read/passage_2');

    const exactRow = screen.getByRole('row', { name: /Exact-text \(FTS5\)/i });
    expect(within(exactRow).getByText('Not recorded')).toBeInTheDocument();
    expect(within(exactRow).queryByText('0')).not.toBeInTheDocument();

    const openaiRow = screen.getByRole('row', { name: /OpenAI \(text-embedding-3-large\)/i });
    expect(within(openaiRow).getByText('22')).toBeInTheDocument();
  });

  it('preserves unsaved draft edits and judgments across Refresh local candidates', async () => {
    const base = makeEvaluationPage();
    const initialPage = makeEvaluationPage({
      version: 1,
      current_query: {
        ...(base.data.current_query as Record<string, unknown>),
        candidates: [
          {
            passage_id: 'passage_1',
            work_id: 'work_1',
            section_id: 'section_1',
            title: 'River Voices',
            attribution: 'Rowan Vale',
            heading: 'Water and memory',
            location: 'p. 12',
            excerpt: 'Copper birds gather beside the river.',
            candidate_engines: ['exact'],
            candidate_rank: 1,
            judgment: 'unjudged',
            read_url: '/read/passage_1',
          },
          {
            passage_id: 'passage_2',
            work_id: 'work_1',
            section_id: 'section_2',
            title: 'River Voices',
            attribution: 'Rowan Vale',
            heading: 'Evening bells',
            location: 'p. 44',
            excerpt: 'Evening bells ring across the valley.',
            candidate_engines: ['exact'],
            candidate_rank: 2,
            judgment: 'unjudged',
            read_url: '/read/passage_2',
          },
        ],
      },
    });
    const refreshedPage = makeEvaluationPage({
      version: 2,
      message: 'Refreshed local candidate passages without paid requests.',
      current_query: {
        ...(base.data.current_query as Record<string, unknown>),
        candidates: [
          {
            passage_id: 'passage_1',
            work_id: 'work_1',
            section_id: 'section_1',
            title: 'River Voices',
            attribution: 'Rowan Vale',
            heading: 'Water and memory',
            location: 'p. 12',
            excerpt: 'Copper birds gather beside the river.',
            candidate_engines: ['exact'],
            candidate_rank: 1,
            judgment: 'unjudged',
            read_url: '/read/passage_1',
          },
          {
            passage_id: 'passage_3',
            work_id: 'work_2',
            section_id: 'section_3',
            title: 'Harbor Notes',
            attribution: 'C. Example',
            heading: 'Northern Shoals',
            location: 'p. 88',
            excerpt: '…Amber lighthouse beacon glows softly.',
            candidate_engines: ['semantic_cached'],
            candidate_rank: 2,
            judgment: 'unjudged',
            read_url: '/read/passage_3?offset=770',
          },
        ],
      },
    });

    const posted: Array<{ url: string; fields: Record<string, string> }> = [];
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url === '/api/ui/bootstrap') return Response.json({ csrf: 'test-csrf' });
        if (init?.method === 'POST') {
          const body = JSON.parse(String(init.body ?? '{}')) as { fields: Record<string, string> };
          posted.push({ url, fields: body.fields });
          if (url === '/api/ui/evaluation/refresh-candidates') {
            return Response.json({
              redirect: '/evaluation?query_id=evalq_1&notice=refreshed',
            });
          }
          return Response.json({
            redirect: '/evaluation?query_id=evalq_1&saved=true&notice=saved',
          });
        }
        if (url.includes('notice=refreshed')) return Response.json(refreshedPage);
        return Response.json(initialPage);
      }),
    );

    const client = new QueryClient({
      defaultOptions: {
        queries: { staleTime: Infinity, retry: false },
        mutations: { retry: false },
      },
    });
    client.setQueryData(pageKey('/evaluation?query_id=evalq_1'), initialPage);
    const router = createMemoryRouter([{ path: '*', element: <EvaluationPage /> }], {
      initialEntries: ['/evaluation?query_id=evalq_1'],
    });
    render(
      <QueryClientProvider client={client}>
        <RouterProvider router={router} />
      </QueryClientProvider>,
    );

    // Make unsaved edits across all form fields and candidate judgments.
    fireEvent.change(screen.getByLabelText('Query type'), { target: { value: 'conceptual' } });
    fireEvent.change(screen.getByLabelText('Reviewer notes (optional)'), {
      target: { value: 'Unsaved reviewer note' },
    });
    fireEvent.change(screen.getByLabelText(/Additional relevant passage IDs/i), {
      target: { value: 'passage_manual_rel' },
    });
    fireEvent.change(screen.getByLabelText(/Explicit relevant section IDs/i), {
      target: { value: 'section_explicit_1' },
    });
    const cand1Group = screen.getByRole('group', { name: /Relevance judgment for candidate 1/i });
    fireEvent.click(within(cand1Group).getByLabelText('Relevant'));
    const cand2Group = screen.getByRole('group', { name: /Relevance judgment for candidate 2/i });
    fireEvent.click(within(cand2Group).getByLabelText('Not relevant'));

    // Refresh local candidates (bumps version 1 -> 2, replaces passage_2 with passage_3).
    fireEvent.click(screen.getByRole('button', { name: 'Refresh local candidates' }));
    const newCandLink = await screen.findByRole('link', {
      name: /Read candidate 2 \(Harbor Notes\) in context/i,
    });
    expect(newCandLink).toHaveAttribute('href', '/read/passage_3?offset=770');

    // All unsaved edits and judgments are preserved across the refresh.
    expect(screen.getByLabelText('Query type')).toHaveValue('conceptual');
    expect(screen.getByLabelText('Reviewer notes (optional)')).toHaveValue('Unsaved reviewer note');
    expect(screen.getByLabelText(/Additional relevant passage IDs/i)).toHaveValue(
      'passage_manual_rel',
    );
    expect(screen.getByLabelText(/Additional not-relevant passage IDs/i)).toHaveValue('passage_2');
    expect(screen.getByLabelText(/Explicit relevant section IDs/i)).toHaveValue(
      'section_explicit_1',
    );
    const refreshedCand1 = screen.getByRole('group', {
      name: /Relevance judgment for candidate 1/i,
    });
    expect(within(refreshedCand1).getByLabelText('Relevant')).toBeChecked();
    const refreshedCand2 = screen.getByRole('group', {
      name: /Relevance judgment for candidate 2/i,
    });
    expect(within(refreshedCand2).getByLabelText('Unjudged')).toBeChecked();

    // Submitting Save sends the refreshed base version (2) along with all preserved edits.
    fireEvent.click(screen.getByRole('button', { name: 'Save without approving' }));
    await waitFor(() => expect(posted).toHaveLength(2));
    expect(posted[1].url).toBe('/api/ui/evaluation/judge');
    expect(posted[1].fields.version).toBe('2');
    expect(posted[1].fields.query_type).toBe('conceptual');
    expect(posted[1].fields.notes).toBe('Unsaved reviewer note');
    expect(posted[1].fields.relevant_ids).toBe('passage_1');
    expect(posted[1].fields.manual_relevant_ids).toBe('passage_manual_rel');
    expect(posted[1].fields.manual_not_relevant_ids).toBe('passage_2');
    expect(posted[1].fields.explicit_section_ids).toBe('section_explicit_1');
  });

  it('renders no-support abstention summary table in latest private evaluation report', () => {
    const page = makeEvaluationPage({
      latest_report: {
        report_id: 'report_ns_1',
        answerable_query_count: 1,
        no_support_query_count: 2,
        paid_requests_made: 0,
        config: {
          ks: [1, 5],
          confidence_level: 0.95,
          bootstrap_resamples: 200,
        },
        warnings: [],
        engines: {
          exact: {
            overall: {
              evaluated_queries: 1,
              answerable_queries: 1,
              mrr: { mean: 1.0, n: 1, resamples: 200 },
              hit_at: {
                '1': { mean: 1.0, n: 1, resamples: 200 },
                '5': { mean: 1.0, n: 1, resamples: 200 },
              },
              latency_ms: { median: 2.4 },
            },
            no_support: {
              total_queries: 2,
              evaluated_queries: 2,
              uncached_queries: 0,
              errored_queries: 0,
              abstain_rate: { mean: 1.0, ci_low: 1.0, ci_high: 1.0, n: 2, resamples: 200 },
              mean_direct_hits: 0.0,
            },
          },
          openai: {
            overall: {
              evaluated_queries: 1,
              answerable_queries: 1,
              mrr: { mean: 0.5, n: 1, resamples: 200 },
              hit_at: {
                '1': { mean: 0.0, n: 1, resamples: 200 },
                '5': { mean: 1.0, n: 1, resamples: 200 },
              },
              latency_ms: { median: 4.1 },
            },
            no_support: {
              total_queries: 2,
              evaluated_queries: 1,
              uncached_queries: 1,
              errored_queries: 0,
              abstain_rate: { mean: 0.0, n: 1, resamples: 200 },
              mean_direct_hits: 2.0,
            },
          },
        },
        comparisons: [],
      },
    });
    renderEvaluation(page);

    const heading = screen.getByRole('heading', { name: 'No-support abstention' });
    expect(heading).toBeVisible();
    const nsContainer = heading.closest('.eval-no-support');
    expect(nsContainer).not.toBeNull();
    const nsTable = within(nsContainer as HTMLElement).getByRole('table');
    const exactRow = within(nsTable).getByRole('row', { name: /exact/i });
    expect(within(exactRow).getByText('2 / 2')).toBeInTheDocument();
    expect(within(exactRow).getByText('100.0% (100.0%–100.0%)')).toBeInTheDocument();
    expect(within(exactRow).getByText('0.00')).toBeInTheDocument();

    const openaiRow = within(nsTable).getByRole('row', { name: /openai/i });
    expect(within(openaiRow).getByText('1 / 2')).toBeInTheDocument();
    expect(within(openaiRow).getByText('0.0%')).toBeInTheDocument();
    expect(within(openaiRow).getByText('2.00')).toBeInTheDocument();
  });

  it('preserves unsaved edits in memory across Read candidate in context, handles stale versions, and clears on save or discard', async () => {
    const base = makeEvaluationPage();
    let currentServerVersion = 1;
    const makePageForVersion = (ver: number) =>
      makeEvaluationPage({
        version: ver,
        current_query: {
          ...(base.data.current_query as Record<string, unknown>),
          id: 'evalq_1',
          query_type: 'direct',
          notes: '',
          candidates: [
            {
              passage_id: 'passage_1',
              work_id: 'work_1',
              section_id: 'section_1',
              title: 'River Voices',
              attribution: 'Rowan Vale',
              heading: 'Water and memory',
              location: 'p. 12',
              excerpt: 'Copper birds gather beside the river.',
              candidate_engines: ['exact'],
              candidate_rank: 1,
              judgment: 'unjudged',
              read_url: '/read/passage_1',
            },
          ],
        },
      });

    const posted: Array<{ url: string; fields: Record<string, string> }> = [];
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url === '/api/ui/bootstrap') return Response.json({ csrf: 'test-csrf' });
        if (init?.method === 'POST') {
          const body = JSON.parse(String(init.body ?? '{}')) as { fields: Record<string, string> };
          posted.push({ url, fields: body.fields });
          currentServerVersion += 1;
          return Response.json({
            redirect: '/evaluation?query_id=evalq_1&saved=true&notice=saved',
          });
        }
        return Response.json(makePageForVersion(currentServerVersion));
      }),
    );

    const client = new QueryClient({
      defaultOptions: {
        queries: { staleTime: 0, retry: false },
        mutations: { retry: false },
      },
    });
    const router = createMemoryRouter(
      [
        { path: '/evaluation', element: <EvaluationPage /> },
        {
          path: '/read/:passageId',
          element: (
            <div>
              <h1>Reading view</h1>
              <Link to="/evaluation?query_id=evalq_1">Return to evaluation</Link>
            </div>
          ),
        },
      ],
      { initialEntries: ['/evaluation?query_id=evalq_1'] },
    );

    render(
      <QueryClientProvider client={client}>
        <RouterProvider router={router} />
      </QueryClientProvider>,
    );

    await screen.findByRole('heading', { name: 'Question 1 of 2' });
    fireEvent.change(screen.getByLabelText('Query type'), { target: { value: 'conceptual' } });
    fireEvent.change(screen.getByLabelText('Reviewer notes (optional)'), {
      target: { value: 'Checked passage in reading context' },
    });
    fireEvent.change(screen.getByLabelText(/Additional relevant passage IDs/i), {
      target: { value: 'passage_extra_1' },
    });
    fireEvent.change(screen.getByLabelText(/Explicit relevant section IDs/i), {
      target: { value: 'section_extra_1' },
    });
    const candGroup = screen.getByRole('group', { name: /Relevance judgment for candidate 1/i });
    fireEvent.click(within(candGroup).getByLabelText('Relevant'));

    // Private evaluation drafts must stay strictly in memory (never written to browser storage).
    expect(window.localStorage.length).toBe(0);
    expect(window.sessionStorage.length).toBe(0);

    // Navigate to reading context (unmounts EvaluationPage) and return.
    fireEvent.click(
      screen.getByRole('link', { name: /Read candidate 1 \(River Voices\) in context/i }),
    );
    await screen.findByRole('heading', { name: 'Reading view' });
    fireEvent.click(screen.getByRole('link', { name: 'Return to evaluation' }));

    await screen.findByRole('heading', { name: 'Question 1 of 2' });
    expect(screen.getByLabelText('Query type')).toHaveValue('conceptual');
    expect(screen.getByLabelText('Reviewer notes (optional)')).toHaveValue(
      'Checked passage in reading context',
    );
    expect(screen.getByLabelText(/Additional relevant passage IDs/i)).toHaveValue(
      'passage_extra_1',
    );
    expect(screen.getByLabelText(/Explicit relevant section IDs/i)).toHaveValue('section_extra_1');
    const restoredGroup = screen.getByRole('group', {
      name: /Relevance judgment for candidate 1/i,
    });
    expect(within(restoredGroup).getByLabelText('Relevant')).toBeChecked();
    expect(screen.getByRole('status')).toHaveTextContent(
      'Restored your unsaved draft edits for this question.',
    );

    // Explicit discard clears the draft and restores saved server values.
    fireEvent.click(screen.getByRole('button', { name: 'Discard unsaved draft' }));
    expect(screen.getByLabelText('Query type')).toHaveValue('direct');
    expect(screen.getByLabelText('Reviewer notes (optional)')).toHaveValue('');
    expect(within(restoredGroup).getByLabelText('Unjudged')).toBeChecked();

    // Re-edit, navigate away, advance server version to 2, and confirm stale-version banner + reconciliation.
    fireEvent.change(screen.getByLabelText('Reviewer notes (optional)'), {
      target: { value: 'Draft started on v1' },
    });
    fireEvent.click(
      screen.getByRole('link', { name: /Read candidate 1 \(River Voices\) in context/i }),
    );
    await screen.findByRole('heading', { name: 'Reading view' });
    currentServerVersion = 2;
    client.invalidateQueries({ queryKey: ['page'], refetchType: 'none' });
    fireEvent.click(screen.getByRole('link', { name: 'Return to evaluation' }));

    await screen.findByText(
      /Your unsaved draft was started on version 1, while version 2 is now saved/i,
    );
    expect(screen.getByLabelText('Reviewer notes (optional)')).toHaveValue('Draft started on v1');
    fireEvent.click(screen.getByRole('button', { name: 'Keep draft for version 2' }));

    // Saving submits version 2 and clears the in-memory draft cache.
    fireEvent.click(screen.getByRole('button', { name: 'Save without approving' }));
    await waitFor(() => expect(posted).toHaveLength(1));
    expect(posted[0].fields.version).toBe('2');
    expect(posted[0].fields.notes).toBe('Draft started on v1');

    // Navigating away and back after a successful save loads saved server values (no stale replay).
    const postSaveReadLink = await screen.findByRole('link', {
      name: /Read candidate 1 \(River Voices\) in context/i,
    });
    fireEvent.click(postSaveReadLink);
    await screen.findByRole('heading', { name: 'Reading view' });
    fireEvent.click(screen.getByRole('link', { name: 'Return to evaluation' }));
    await screen.findByRole('heading', { name: 'Question 1 of 2' });
    expect(screen.getByLabelText('Reviewer notes (optional)')).toHaveValue('');
    expect(screen.queryByRole('region', { name: 'Unsaved draft' })).not.toBeInTheDocument();
  });

  it('renders semantic index coverage counts and warnings in latest private evaluation report', () => {
    const page = makeEvaluationPage({
      latest_report: {
        report_id: 'report_cov_1',
        answerable_query_count: 1,
        no_support_query_count: 0,
        paid_requests_made: 0,
        config: {
          ks: [1, 5],
          confidence_level: 0.95,
          bootstrap_resamples: 0,
        },
        warnings: [
          'Engine "semantic": Semantic indexing has pending changes (1 eligible book is not yet indexed); stale semantic candidates are excluded.',
          'Engine "semantic": 1 local-only source is excluded from external semantic search; exact search covers local-only files that are present and unchanged.',
        ],
        engines: {
          semantic: {
            metadata: {
              semantic_engine: 'openai',
              coverage_books: 1,
              total_books: 3,
              eligible_books: 2,
              eligible_unindexed_books: 1,
              local_only_skipped_books: 1,
              pending: true,
            },
            overall: {
              evaluated_queries: 1,
              answerable_queries: 1,
              mrr: { mean: 0.5, n: 1, resamples: 0 },
              hit_at: {
                '1': { mean: 0.0, n: 1, resamples: 0 },
                '5': { mean: 1.0, n: 1, resamples: 0 },
              },
              latency_ms: { median: 3.2 },
            },
          },
        },
        comparisons: [],
      },
    });
    renderEvaluation(page);

    expect(screen.getByRole('heading', { name: 'Semantic index coverage' })).toBeVisible();
    expect(
      screen.getByText(
        /1 of 3 books indexed \(1 eligible book pending indexing; 1 local-only excluded\)/i,
      ),
    ).toBeVisible();
    expect(
      screen.getByText(/1 local-only source is excluded from external semantic search/i),
    ).toBeVisible();
  });

  it('displays local reranker latency and paired rank deltas in the latest evaluation report', () => {
    const page = makeEvaluationPage({
      latest_report: {
        report_id: 'eval_hybrid_compare_1234',
        answerable_query_count: 5,
        no_support_query_count: 1,
        paid_requests_made: 0,
        warnings: [],
        engines: {
          semantic: {
            overall: {
              answerable_queries: 5,
              evaluated_queries: 5,
              mrr: { mean: 0.717, ci_low: 0.417, ci_high: 1.0, n: 5 },
              hit_at: {
                '1': { mean: 0.6, ci_low: 0.2, ci_high: 1.0, n: 5 },
                '5': { mean: 1.0, ci_low: 1.0, ci_high: 1.0, n: 5 },
                '10': { mean: 1.0, ci_low: 1.0, ci_high: 1.0, n: 5 },
              },
              latency_ms: { median: 8.8 },
              rerank_latency_ms: { median: null, measured_queries: 0 },
            },
          },
          hybrid_rerank: {
            overall: {
              answerable_queries: 5,
              evaluated_queries: 5,
              mrr: { mean: 1.0, ci_low: 1.0, ci_high: 1.0, n: 5 },
              hit_at: {
                '1': { mean: 1.0, ci_low: 1.0, ci_high: 1.0, n: 5 },
                '5': { mean: 1.0, ci_low: 1.0, ci_high: 1.0, n: 5 },
                '10': { mean: 1.0, ci_low: 1.0, ci_high: 1.0, n: 5 },
              },
              latency_ms: { median: 22.4 },
              rerank_latency_ms: { median: 0.42, p95: 1.15, measured_queries: 5 },
            },
          },
        },
        comparisons: [
          {
            reference_engine: 'semantic',
            candidate_engine: 'hybrid_rerank',
            shared_queries: 5,
            mrr_delta: { mean: 0.283, ci_low: 0.0, ci_high: 0.583, n: 5 },
            mrr_wins: 2,
            mrr_losses: 0,
            mrr_ties: 3,
            rank_deltas: { improved: 2, worsened: 0, unchanged: 3 },
          },
        ],
      },
    });
    renderEvaluation(page);

    expect(screen.getByText('22.4 ms (rerank 0.42 ms)')).toBeInTheDocument();
    expect(screen.getByText(/ranks improved 2, worsened 0, unchanged 3/i)).toBeInTheDocument();
  });

  it('displays engine-level rerank latency fallback on no_support-only evaluation reports', () => {
    const page = makeEvaluationPage({
      latest_report: {
        report_id: 'eval_nosupport_only_1234',
        answerable_query_count: 0,
        no_support_query_count: 2,
        paid_requests_made: 0,
        warnings: [],
        engines: {
          hybrid_rerank: {
            overall: {
              answerable_queries: 0,
              evaluated_queries: 0,
              mrr: { mean: null, ci_low: null, ci_high: null, n: 0 },
              hit_at: {},
              latency_ms: { median: null, p95: null },
              rerank_latency_ms: { median: null, p95: null, measured_queries: 0 },
            },
            rerank_latency_ms: { median: 0.55, p95: 0.72, measured_queries: 2 },
          },
        },
        comparisons: [],
      },
    });
    renderEvaluation(page);

    expect(screen.getByText('n/a (rerank 0.55 ms)')).toBeInTheDocument();
  });
});
