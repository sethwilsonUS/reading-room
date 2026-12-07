import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { createMemoryRouter, RouterProvider } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { SearchPage, restoreSearch } from '../src/pages/SearchPage';
import { queryClient } from '../src/api';
import type { UiPage } from '../src/api';

const hit = {
  id: 'passage-1',
  title: 'A source',
  text: '<script>alert(1)</script> The river.',
  attribution: 'By a contributor',
  reason: 'Text overlap',
  read_url: '/read/passage-1',
};
const result = { direct: [hit], connections: [], warnings: [], coverage: {} };
const fields = {
  q: 'river',
  focus: '',
  mode: '',
  engine: '',
  subject: '',
  form: '',
  book: '',
  author: '',
  text_type: '',
};
const empty: UiPage = {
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
    welcome_prompt: null,
  },
};
const completed = { ...empty, data: { ...empty.data, q: 'river', result } };
const json = (value: unknown, status = 200) =>
  new Response(JSON.stringify(value), { status, headers: { 'Content-Type': 'application/json' } });

beforeEach(() => {
  window.history.replaceState(null, '', '/');
  sessionStorage.clear();
});

function start(state?: unknown, search = '', pathname = '/search') {
  const client = new QueryClient({ defaultOptions: queryClient.getDefaultOptions() });
  const router = createMemoryRouter(
    [
      { path: '/', Component: SearchPage },
      { path: '/search', Component: SearchPage },
      { path: '/books', element: <h1>The shelves</h1> },
    ],
    { initialEntries: [{ pathname, state, search }] },
  );
  const view = render(
    <QueryClientProvider client={client}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  return { ...view, router };
}

describe('explicit research searches', () => {
  it('prefills a historical search URL without fetching or executing its query', async () => {
    const fetcher = vi.fn(async (_url: string) => json(empty));
    vi.stubGlobal('fetch', fetcher);
    start(undefined, '?q=river&engine=exact&mode=exploratory&text_type=poetry');
    expect(await screen.findByRole('searchbox')).toHaveValue('river');
    expect(screen.getByLabelText('Search breadth')).toHaveValue('exploratory');
    expect(screen.getByLabelText('Text type')).toHaveValue('poetry');
    expect(screen.getByRole('status')).toHaveTextContent('no saved results');
    expect(fetcher.mock.calls.map(([url]) => url)).toEqual(['/api/ui/']);
    expect(document.querySelector('#search-results')).toBeNull();
  });

  it.each([false, true])(
    'restores form-only snapshots after a first search failure: %s',
    async (failFirst) => {
      const fetcher = vi.fn(async (url: string, options?: RequestInit) =>
        url.endsWith('/bootstrap')
          ? json({ csrf: 'fixture' })
          : options?.method === 'POST'
            ? json({ error: 'Allowance unavailable.' }, 400)
            : json(empty),
      );
      vi.stubGlobal('fetch', fetcher);
      const view = start();
      const user = userEvent.setup();
      await user.type(await screen.findByRole('searchbox'), 'an unfinished thought');
      await user.selectOptions(screen.getByLabelText('Search breadth'), 'exploratory');
      await user.click(screen.getByText('Search method', { exact: true }));
      await user.selectOptions(screen.getByLabelText('How to search'), 'exact');
      if (failFirst) {
        await user.click(screen.getByRole('button', { name: 'Search the library' }));
        await screen.findByRole('alert');
      }
      const saved = window.history.state.usr.readingRoomSearch;
      expect(saved.result).toBeNull();
      expect(saved.disclosures).toContain('method');
      view.unmount();
      start({ readingRoomSearch: saved });
      expect(await screen.findByRole('searchbox')).toHaveValue('an unfinished thought');
      expect(screen.getByLabelText('Search breadth')).toHaveValue('exploratory');
      expect(screen.getByLabelText('How to search')).toHaveValue('exact');
      expect(document.querySelector('details.search-method')).toHaveAttribute('open');
      expect(fetcher.mock.calls.filter(([, options]) => options?.method === 'POST')).toHaveLength(
        failFirst ? 1 : 0,
      );
      expect(screen.getByRole('status')).toHaveTextContent('no saved results');
    },
  );

  it('never executes a search when restoring results or receiving focus/online events', async () => {
    const fetcher = vi.fn(async (_url: string) => json(empty));
    vi.stubGlobal('fetch', fetcher);
    start({
      readingRoomSearch: { version: 2, fields, result, submitted: 'river', disclosures: [] },
    });
    await screen.findByText('<script>alert(1)</script> The river.');
    expect(document.querySelector('main script, .excerpt script')).toBeNull();
    expect(screen.getByRole('searchbox').getAttribute('value')).toBe('river');
    fireEvent(window, new Event('focus'));
    fireEvent(window, new Event('online'));
    expect(fetcher.mock.calls.every((call) => !String(call[0]).endsWith('/search'))).toBe(true);
  });

  it.each(['/', '/search'])(
    'prevents duplicate submissions and preserves newer typing/focus from %s',
    async (pathname) => {
      let finish: (value: Response) => void = () => undefined;
      const fetcher = vi.fn((url: string, options?: RequestInit) => {
        if (url.endsWith('/bootstrap')) return Promise.resolve(json({ csrf: 'fixture' }));
        if (options?.method === 'POST')
          return new Promise<Response>((resolve) => {
            finish = resolve;
          });
        return Promise.resolve(json(empty));
      });
      vi.stubGlobal('fetch', fetcher);
      start(undefined, '', pathname);
      const user = userEvent.setup();
      const input = await screen.findByRole('searchbox');
      await user.type(input, 'river');
      const form = input.closest('form')!;
      fireEvent.submit(form);
      fireEvent.submit(form);
      await waitFor(() =>
        expect(fetcher.mock.calls.filter(([, options]) => options?.method === 'POST')).toHaveLength(
          1,
        ),
      );
      await user.clear(input);
      await user.type(input, 'another thought');
      await act(async () => finish(json(completed)));
      await screen.findByText('<script>alert(1)</script> The river.');
      expect(input).toHaveValue('another thought');
      expect(input).toHaveFocus();
      expect(document.querySelector('#search-content [role="status"]')).toBeNull();
      expect(screen.getByRole('status')).toHaveTextContent('1 direct match for river.');
    },
  );

  it('keeps previous results after failure and does not retry the paid request', async () => {
    const fetcher = vi.fn(async (url: string, options?: RequestInit) =>
      url.endsWith('/bootstrap')
        ? json({ csrf: 'fixture' })
        : options?.method === 'POST'
          ? json({ error: 'Allowance unavailable.' }, 400)
          : json(empty),
    );
    vi.stubGlobal('fetch', fetcher);
    start({
      readingRoomSearch: { version: 2, fields, result, submitted: 'river', disclosures: [] },
    });
    await screen.findByText('<script>alert(1)</script> The river.');
    await userEvent.click(screen.getByRole('button', { name: 'Search the library' }));
    await screen.findByRole('alert');
    expect(screen.getByText('<script>alert(1)</script> The river.')).toBeVisible();
    expect(fetcher.mock.calls.filter(([, options]) => options?.method === 'POST')).toHaveLength(1);
  });

  it('does not navigate back when an in-flight request completes after leaving search', async () => {
    let finish: (value: Response) => void = () => undefined;
    const fetcher = vi.fn((url: string, options?: RequestInit) =>
      options?.method === 'POST'
        ? new Promise<Response>((resolve) => {
            finish = resolve;
          })
        : Promise.resolve(json(url.endsWith('/bootstrap') ? { csrf: 'fixture' } : empty)),
    );
    vi.stubGlobal('fetch', fetcher);
    const { router } = start();
    const input = await screen.findByRole('searchbox');
    await userEvent.type(input, 'river');
    await userEvent.click(screen.getByRole('button', { name: 'Search the library' }));
    await waitFor(() =>
      expect(fetcher.mock.calls.some(([, options]) => options?.method === 'POST')).toBe(true),
    );
    await act(async () => {
      await router.navigate('/books');
    });
    await act(async () => finish(json(completed)));
    expect(router.state.location.pathname).toBe('/books');
    expect(screen.getByRole('heading', { name: 'The shelves' })).toBeVisible();
  });

  it('rejects incompatible or malformed saved searches without executing them', () => {
    expect(restoreSearch({ version: 1, fields, result })).toBeNull();
    expect(
      restoreSearch({ version: 2, fields: { q: 'river' }, result, submitted: 'river' }),
    ).toBeNull();
  });

  it('displays hybrid rank-fusion provenance while keeping direct matches separate from semantic connections', async () => {
    const hybridResult = {
      direct: [
        {
          ...hit,
          match_kind: 'direct',
          fusion: {
            method: 'rrf',
            exact_rank: 2,
            semantic_rank: 1,
            fused_rank: 1,
            rerank_rank: 2,
            reranker: 'lexical',
            sources: ['exact', 'semantic'],
          },
        },
      ],
      connections: [
        {
          id: 'passage-sem',
          title: 'Semantic Neighbor',
          text: 'Related conceptual reflection.',
          attribution: 'By another author',
          reason:
            'Possible conceptual connection suggested by semantic search (rank fusion; not a direct text match).',
          match_kind: 'connection',
          fusion: {
            method: 'rrf',
            exact_rank: null,
            semantic_rank: 2,
            fused_rank: 2,
            rerank_rank: 1,
            reranker: 'lexical',
            sources: ['semantic'],
          },
          read_url: '/read/passage-sem',
        },
        {
          id: 'passage-partial',
          title: 'Partial Wording Neighbor',
          text: 'Mentions one word from the question in passing.',
          attribution: 'By a third author',
          reason:
            'Partial wording overlap and possible semantic connection (rank fusion; not a direct text match).',
          match_kind: 'connection',
          fusion: {
            method: 'rrf',
            exact_rank: 3,
            semantic_rank: 4,
            vocab_rank: null,
            fused_rank: 3,
            rerank_rank: null,
            reranker: null,
            sources: ['exact_partial', 'semantic'],
          },
          read_url: '/read/passage-partial',
        },
        {
          id: 'passage-vocab',
          title: 'Vocabulary Neighbor',
          text: 'Discusses a related taxonomy concept.',
          attribution: 'By a fourth author',
          reason: 'Vocabulary connection: river → watershed.',
          match_kind: 'connection',
          fusion: {
            method: 'rrf',
            exact_rank: null,
            semantic_rank: null,
            vocab_rank: 1,
            fused_rank: 4,
            rerank_rank: null,
            reranker: null,
            sources: ['vocabulary'],
          },
          read_url: '/read/passage-vocab',
        },
      ],
      warnings: [],
      coverage: { exact_books: 2 },
      hybrid: {
        enabled: true,
        fusion: { method: 'rrf', rrf_k: 60, latency_ms: 0.4 },
        rerank: { enabled: true, backend: 'lexical', latency_ms: 1.2 },
      },
    };
    const fetcher = vi.fn(async (_url: string) => json(empty));
    vi.stubGlobal('fetch', fetcher);
    start({
      readingRoomSearch: {
        version: 2,
        fields,
        result: hybridResult,
        submitted: 'river',
        disclosures: [],
      },
    });

    await screen.findByText(
      'Rank fusion: exact #2 · semantic #1 · fused #1 · reranked #2 (lexical)',
    );
    expect(
      screen.getByText('Rank fusion: semantic #2 · fused #2 · reranked #1 (lexical)'),
    ).toBeInTheDocument();
    expect(
      screen.getByText('Rank fusion: partial wording #3 · semantic #4 · fused #3'),
    ).toBeInTheDocument();
    expect(screen.queryByText(/exact #3/)).not.toBeInTheDocument();
    expect(screen.getByText('Rank fusion: vocabulary #1 · fused #4')).toBeInTheDocument();
    expect(screen.getAllByText(/Possible connection:/i)).toHaveLength(3);
    expect(
      screen.getByText(
        /Reciprocal Rank Fusion \(k=60, 0\.4 ms\); on-device reranker: lexical \(1\.2 ms\)/,
      ),
    ).toBeInTheDocument();
  });

  it('labels exact-only local reranking honestly when hybrid semantic fusion was skipped', async () => {
    const exactRerankResult = {
      direct: [{ ...hit, match_kind: 'direct' }],
      connections: [],
      warnings: [
        'Hybrid semantic fusion skipped in exact-only mode; this query was processed locally.',
      ],
      coverage: { exact_books: 2 },
      hybrid: {
        enabled: true,
        hybrid_fusion: false,
        fusion: { method: 'rrf', rrf_k: 60, latency_ms: 0.2 },
        rerank: { enabled: true, backend: 'lexical', latency_ms: 0.8 },
      },
    };
    const fetcher = vi.fn(async (_url: string) => json(empty));
    vi.stubGlobal('fetch', fetcher);
    start({
      readingRoomSearch: {
        version: 2,
        fields,
        result: exactRerankResult,
        submitted: 'river',
        disclosures: [],
      },
    });

    await screen.findByText(
      /Exact-only rank fusion \(k=60, 0\.2 ms\); on-device reranker: lexical \(0\.8 ms\)/,
    );
  });

  it('shows per-hit semantic engine provenance and per-source coverage across mixed engines', async () => {
    const mixedResult = {
      direct: [],
      connections: [
        {
          id: 'p-open',
          title: 'Open Volume',
          text: 'Quiet river estuary.',
          attribution: 'A. Writer',
          reason: 'Possible conceptual connection suggested by semantic search.',
          semantic_engine: 'openai',
          semantic_rank: 1,
          read_url: '/read/p-open',
        },
        {
          id: 'p-local',
          title: 'Licensed Volume',
          text: 'Coastal watchtower refuge.',
          attribution: 'B. Scholar',
          reason: 'Possible conceptual connection suggested by semantic search.',
          semantic_engine: 'local:qwen3-embedding-0.6b',
          semantic_rank: 1,
          read_url: '/read/p-local',
        },
      ],
      warnings: [],
      coverage: {
        exact_books: 2,
        semantic: {
          engines_used: ['openai', 'local:qwen3-embedding-0.6b'],
          sources: [
            {
              work_id: 'w-open',
              title: 'Open Volume',
              ai_permission: 'external_allowed',
              engine: 'openai',
            },
            {
              work_id: 'w-local',
              title: 'Licensed Volume',
              ai_permission: 'local_only',
              engine: 'local:qwen3-embedding-0.6b',
            },
            {
              work_id: 'w-missing-perm',
              title: 'Unknown Permission Volume',
              engine: 'exact_only',
            },
          ],
        },
      },
    };
    const fetcher = vi.fn(async (_url: string) => json(empty));
    vi.stubGlobal('fetch', fetcher);
    start({
      readingRoomSearch: {
        version: 2,
        fields,
        result: mixedResult,
        submitted: 'sanctuary',
        disclosures: [],
      },
    });

    await screen.findByText('Semantic engine: OpenAI (openai) · rank #1');
    expect(
      screen.getByText('Semantic engine: On-device local (local:qwen3-embedding-0.6b) · rank #1'),
    ).toBeInTheDocument();
    expect(screen.getByText(/Per-source semantic coverage:/i)).toBeInTheDocument();
    expect(
      screen.getByText(/On-device local \(local:qwen3-embedding-0\.6b\) · Local only/i),
    ).toBeInTheDocument();
    expect(screen.getByText(/Exact search only \(exact_only\) · Local only/i)).toBeInTheDocument();
  });
});
