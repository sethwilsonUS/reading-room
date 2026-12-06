import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { createMemoryRouter, RouterProvider } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { pageKey, type UiPage } from '../api';
import { ScripturePassagePage } from './ScripturePassagePage';

const initialPage: UiPage = {
  page: 'scripture',
  title: 'Scripture passages',
  nav: 'scripture',
  data: {
    ref: '',
    book: '',
    work_id: '',
    source_kind: '',
    text_type: '',
    resolution_kind: 'all',
    versification: 'english',
    versification_note:
      'Uses English Bible chapter and verse numbering; Hebrew and Septuagint versification mapping is deferred.',
    text_types: [
      { value: 'scripture', label: 'Scripture' },
      { value: 'commentary', label: 'Commentary' },
      { value: 'unknown', label: 'Unknown' },
    ],
  },
};

const samplePassageResponse = {
  query: {
    raw_text: 'Rom 8:25',
    normalized_ref: 'Rom 8:25',
    spans: [],
    versification: 'english',
    versification_note:
      'Uses English Bible chapter and verse numbering; Hebrew and Septuagint versification mapping is deferred.',
  },
  versification: 'english',
  versification_note:
    'Uses English Bible chapter and verse numbering; Hebrew and Septuagint versification mapping is deferred.',
  resolution_kinds: ['explicit', 'inferred'],
  resolution_kind_filter: 'all',
  text_type_filter: null,
  source_kind_filter: null,
  index_available: true,
  total_matches: 2,
  explicit_matches: 1,
  inferred_matches: 1,
  total_books: 1,
  truncated: false,
  books: [
    {
      work_id: 'w_romans',
      title: 'Synthetic Romans Commentary',
      author: 'Dr. A. Scholar',
      edition: '2026 ed.',
      match_count: 2,
      explicit_count: 1,
      inferred_count: 1,
      bookshare_reader_url: 'https://read.bookshare.org/?bookshareId=987654',
      matches: [
        {
          id: 'm_exp',
          work_id: 'w_romans',
          section_id: 'sec_1',
          section_title: 'Romans 8',
          block_id: 'b_1',
          passage_id: 'p_1',
          unit_id: 'u_1',
          source_kind: 'heading',
          resolution_kind: 'explicit',
          raw_text: 'Romans 8',
          normalized_ref: 'Rom 8',
          book_code: 'Rom',
          start_chapter: 8,
          start_verse: null,
          end_chapter: 8,
          end_verse: null,
          open_ended: false,
          text_type: 'scripture',
          text_type_label: 'Scripture',
          text_type_status: 'confirmed',
          spot_check_url: '/read/p_1',
          bookshare_reader_url:
            'https://read.bookshare.org/?bookshareId=987654&href=xhtml%2Fch01.xhtml%23h_rom8',
          locator: {
            type: 'page',
            value: '42',
            display: '42',
            verified: true,
            status: 'verified',
            origin: 'source_page_markers',
            origin_label: 'Source page markers',
            rung: 'printed_page',
            ladder_reason: '',
            evidence: '',
          },
        },
        {
          id: 'm_inf',
          work_id: 'w_romans',
          section_id: 'sec_1',
          section_title: 'Romans 8',
          block_id: 'b_2',
          passage_id: 'p_2',
          unit_id: 'u_1',
          source_kind: 'paragraph',
          resolution_kind: 'inferred',
          raw_text: 'v. 25',
          normalized_ref: 'Rom 8:25',
          book_code: 'Rom',
          start_chapter: 8,
          start_verse: 25,
          end_chapter: 8,
          end_verse: 25,
          open_ended: false,
          text_type: 'commentary',
          text_type_label: 'Commentary',
          text_type_status: 'confirmed',
          inferred_from_ref: 'Rom 8:1',
          inferred_from_block_id: 'b_1',
          inferred_from_heading: 'Romans 8',
          spot_check_url: '/read/p_2',
          bookshare_reader_url:
            'https://read.bookshare.org/?bookshareId=987654&href=xhtml%2Fch01.xhtml%23p_rom8_1',
          locator: {
            type: 'section',
            value: 'Romans 8',
            display: 'sec. “Romans 8”',
            verified: false,
            status: 'unverified',
            origin: 'indexed_heading',
            origin_label: 'Chapter or section heading',
            rung: 'chapter_or_section',
            ladder_reason: '',
            evidence: '',
          },
        },
      ],
      text_type_groups: [
        {
          text_type: 'scripture',
          text_type_label: 'Scripture',
          match_count: 1,
          explicit_count: 1,
          inferred_count: 0,
          matches: [
            {
              id: 'm_exp',
              work_id: 'w_romans',
              section_id: 'sec_1',
              section_title: 'Romans 8',
              block_id: 'b_1',
              passage_id: 'p_1',
              unit_id: 'u_1',
              source_kind: 'heading',
              resolution_kind: 'explicit',
              raw_text: 'Romans 8',
              normalized_ref: 'Rom 8',
              book_code: 'Rom',
              start_chapter: 8,
              start_verse: null,
              end_chapter: 8,
              end_verse: null,
              open_ended: false,
              text_type: 'scripture',
              text_type_label: 'Scripture',
              text_type_status: 'confirmed',
              spot_check_url: '/read/p_1',
              bookshare_reader_url:
                'https://read.bookshare.org/?bookshareId=987654&href=xhtml%2Fch01.xhtml%23h_rom8',
              locator: {
                type: 'page',
                value: '42',
                display: '42',
                verified: true,
                status: 'verified',
                origin: 'source_page_markers',
                origin_label: 'Source page markers',
                rung: 'printed_page',
                ladder_reason: '',
                evidence: '',
              },
            },
          ],
        },
        {
          text_type: 'commentary',
          text_type_label: 'Commentary',
          match_count: 1,
          explicit_count: 0,
          inferred_count: 1,
          matches: [
            {
              id: 'm_inf',
              work_id: 'w_romans',
              section_id: 'sec_1',
              section_title: 'Romans 8',
              block_id: 'b_2',
              passage_id: 'p_2',
              unit_id: 'u_1',
              source_kind: 'paragraph',
              resolution_kind: 'inferred',
              raw_text: 'v. 25',
              normalized_ref: 'Rom 8:25',
              book_code: 'Rom',
              start_chapter: 8,
              start_verse: 25,
              end_chapter: 8,
              end_verse: 25,
              open_ended: false,
              text_type: 'commentary',
              text_type_label: 'Commentary',
              text_type_status: 'confirmed',
              inferred_from_ref: 'Rom 8:1',
              inferred_from_block_id: 'b_1',
              inferred_from_heading: 'Romans 8',
              spot_check_url: '/read/p_2',
              bookshare_reader_url:
                'https://read.bookshare.org/?bookshareId=987654&href=xhtml%2Fch01.xhtml%23p_rom8_1',
              locator: {
                type: 'section',
                value: 'Romans 8',
                display: 'sec. “Romans 8”',
                verified: false,
                status: 'unverified',
                origin: 'indexed_heading',
                origin_label: 'Chapter or section heading',
                rung: 'chapter_or_section',
                ladder_reason: '',
                evidence: '',
              },
            },
          ],
        },
      ],
    },
  ],
  warnings: [],
};

afterEach(() => vi.unstubAllGlobals());

function renderScriptureView(initialPath = '/scripture', handler?: (url: string) => Response) {
  const requests: string[] = [];
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      requests.push(url);
      if (url.startsWith('/api/ui/scripture')) return Response.json(initialPage);
      if (handler) return handler(url);
      return Response.json(samplePassageResponse);
    }),
  );
  const client = new QueryClient({
    defaultOptions: { queries: { staleTime: Infinity, retry: false } },
  });
  client.setQueryData(pageKey('/scripture'), initialPage);
  const router = createMemoryRouter(
    [
      { path: '/scripture', Component: ScripturePassagePage },
      { path: '/read/:passageId', element: <p>Spot check view</p> },
      { path: '/books/:workId', element: <p>Book view</p> },
    ],
    { initialEntries: [initialPath] },
  );
  const view = render(
    <QueryClientProvider client={client}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  return { requests, router, ...view };
}

describe('ScripturePassagePage', () => {
  it('mounts live regions upfront, groups matches by book and text type, distinguishes explicit vs inferred provenance, and renders Bookshare links', async () => {
    const user = userEvent.setup();
    const { requests } = renderScriptureView('/scripture');

    expect(
      screen.getByRole('heading', { level: 1, name: 'Scripture passages' }),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/Hebrew and Septuagint versification mapping is deferred/i),
    ).toBeInTheDocument();
    expect(screen.getByRole('status')).toBeInTheDocument();
    expect(screen.getByRole('alert')).toBeInTheDocument();

    // Empty submit validates without calling API and sets alert + focus
    await user.click(screen.getByRole('button', { name: 'Find passage' }));
    expect(screen.getByRole('alert')).toHaveTextContent(/Enter a Scripture reference/i);
    expect(screen.getByLabelText('Scripture reference')).toHaveFocus();
    expect(requests).toEqual([]);

    // Valid lookup renders grouped results and live status announcement
    await user.type(screen.getByLabelText('Scripture reference'), 'Rom 8:25');
    await user.click(screen.getByRole('button', { name: 'Find passage' }));

    await waitFor(() => {
      expect(screen.getByRole('status')).toHaveTextContent(
        'Found 2 matching Scripture references across 1 book for Rom 8:25 (1 explicit, 1 inferred).',
      );
    });

    expect(
      screen.getByRole('heading', { level: 2, name: 'Synthetic Romans Commentary' }),
    ).toBeInTheDocument();
    expect(screen.getByRole('heading', { level: 3, name: /Scripture/i })).toBeInTheDocument();
    expect(screen.getByRole('heading', { level: 3, name: /Commentary/i })).toBeInTheDocument();

    expect(screen.getByText('Explicit reference')).toBeInTheDocument();
    expect(screen.getByText('Inferred from context')).toBeInTheDocument();
    expect(screen.getByText(/Inferred from Rom 8:1 under heading “Romans 8”/i)).toBeInTheDocument();
    expect(screen.getByText('Locator verified')).toBeInTheDocument();
    expect(screen.getByText('Locator unverified')).toBeInTheDocument();

    const spotLinks = screen.getAllByRole('link', { name: /Spot-check in Reading Room/i });
    expect(spotLinks).toHaveLength(2);
    expect(spotLinks[0]).toHaveAttribute('href', '/read/p_1');

    const bksLinks = screen.getAllByRole('link', { name: /Open in Bookshare Reader/i });
    expect(bksLinks.length).toBeGreaterThanOrEqual(2);
    for (const link of bksLinks) {
      expect(link).toHaveAttribute('target', '_blank');
      expect(link).toHaveAttribute('rel', 'noopener noreferrer');
    }
  });

  it('supports filter toggles, empty-state reset with focus recovery, and error responses', async () => {
    const user = userEvent.setup();
    const emptyRes = {
      ...samplePassageResponse,
      total_matches: 0,
      explicit_matches: 0,
      inferred_matches: 0,
      total_books: 0,
      books: [],
    };
    const { requests } = renderScriptureView('/scripture?ref=Rom+8%3A25', (url) => {
      if (url.includes('resolution_kind=inferred')) return Response.json(emptyRes);
      if (url.includes('ref=v.+25')) {
        return Response.json(
          { error: 'Unrecognized or out-of-range Scripture reference.' },
          { status: 400 },
        );
      }
      return Response.json(samplePassageResponse);
    });

    await screen.findByRole('heading', { level: 2, name: 'Synthetic Romans Commentary' });

    await user.selectOptions(screen.getByLabelText('Reference type'), 'inferred');
    await waitFor(() => {
      expect(requests.some((u) => u.includes('resolution_kind=inferred'))).toBe(true);
    });
    expect(screen.getByRole('status')).toHaveTextContent(
      'No indexed Scripture references matched Rom 8:25.',
    );

    const clearEmpty = screen.getByRole('button', {
      name: 'Clear filters and try another reference',
    });
    await user.click(clearEmpty);
    await waitFor(() => {
      expect(screen.getByLabelText('Scripture reference')).toHaveValue('');
      expect(screen.getByLabelText('Scripture reference')).toHaveFocus();
    });

    // Server error surfaces in alert live region
    await user.type(screen.getByLabelText('Scripture reference'), 'v. 25');
    await user.click(screen.getByRole('button', { name: 'Find passage' }));
    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent(
        'Unrecognized or out-of-range Scripture reference.',
      );
    });
  });

  it('threads work_id URL parameter, shows active work_id badge, and preserves unsubmitted draft input across filter changes', async () => {
    const user = userEvent.setup();
    const { requests } = renderScriptureView('/scripture?ref=Rom+8%3A25&work_id=w_romans');

    await screen.findByRole('heading', { level: 2, name: 'Synthetic Romans Commentary' });
    expect(screen.getByText(/Work ID URL filter active:/i)).toBeInTheDocument();
    expect(
      requests.some((u) => u.includes('/api/scripture/passage?') && u.includes('work_id=w_romans')),
    ).toBe(true);

    // Edit reference & book draft fields WITHOUT submitting, then change Reference type filter:
    // URL & query update using committed ref while unsubmitted draft values are preserved.
    const refInput = screen.getByLabelText('Scripture reference');
    const bookInput = screen.getByLabelText(/Book filter/i);
    await user.clear(refInput);
    await user.type(refInput, 'John 3:16');
    await user.type(bookInput, 'Commentary');

    const resSelect = screen.getByLabelText('Reference type');
    await user.selectOptions(resSelect, 'inferred');

    await waitFor(() => {
      expect(
        requests.some(
          (u) => u.includes('ref=Rom+8%3A25') && u.includes('resolution_kind=inferred'),
        ),
      ).toBe(true);
    });
    expect(screen.getByLabelText('Scripture reference')).toHaveValue('John 3:16');
    expect(screen.getByLabelText(/Book filter/i)).toHaveValue('Commentary');
    expect(resSelect).toHaveFocus();
  });
});
