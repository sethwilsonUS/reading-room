import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { createMemoryRouter, RouterProvider } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { pageKey, type Fields, type UiPage } from '../api';
import { EvaluationPage } from './EvaluationPage';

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
        warnings: [],
        engines: {
          exact: {
            overall: {
              answerable_queries: 2,
              evaluated_queries: 2,
              mrr: { mean: 0.75, ci_low: 0.5, ci_high: 1.0, n: 2 },
              hit_at: {
                '1': { mean: 0.5, ci_low: 0.0, ci_high: 1.0, n: 2 },
                '5': { mean: 1.0, ci_low: 1.0, ci_high: 1.0, n: 2 },
                '10': { mean: 1.0, ci_low: 1.0, ci_high: 1.0, n: 2 },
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

afterEach(() => vi.unstubAllGlobals());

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
});
