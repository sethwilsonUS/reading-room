import { render, screen } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { pageKey } from '../api';
import { safeBookshareReaderHref } from '../data';
import { BookshareReaderLink } from './BookshareReaderLink';
import { BookPage, CitationPage, PassagePage, UnitPage } from '../pages/ReadingPages';
import { SearchPage } from '../pages/SearchPage';

function renderPage(
  path: string,
  page: string,
  data: Record<string, unknown>,
  ui: React.ReactNode,
) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, staleTime: Infinity }, mutations: { retry: false } },
  });
  client.setQueryData(pageKey(path), { page, title: 'Test page', nav: 'books', data });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[path]}>{ui}</MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  sessionStorage.clear();
  window.history.replaceState(null, '', '/');
  if (!globalThis.CSS?.escape) {
    vi.stubGlobal('CSS', {
      ...globalThis.CSS,
      escape: (value: string) => value.replaceAll(':', '\\:'),
    });
  }
});

describe('Bookshare Reader link validation and component', () => {
  it('accepts validated Bookshare URLs and rejects unsafe or non-Bookshare URLs', () => {
    expect(safeBookshareReaderHref('https://read.bookshare.org/?bookshareId=12345')).toBe(
      'https://read.bookshare.org/?bookshareId=12345',
    );
    expect(
      safeBookshareReaderHref(
        'https://read.bookshare.org/?bookshareId=12345&href=xhtml%2Fchapter004.xhtml%23p100',
      ),
    ).toBe('https://read.bookshare.org/?bookshareId=12345&href=xhtml%2Fchapter004.xhtml%23p100');
    expect(
      safeBookshareReaderHref(
        'https://read.bookshare.org/?bookshareId=12345&href=chapter%25notes.xhtml',
      ),
    ).toBe('https://read.bookshare.org/?bookshareId=12345&href=chapter%25notes.xhtml');
    expect(
      safeBookshareReaderHref('https://read.bookshare.org/?bookshareId=12345&href=100%25.xhtml'),
    ).toBe('https://read.bookshare.org/?bookshareId=12345&href=100%25.xhtml');

    for (const bad of [
      null,
      undefined,
      '',
      'http://read.bookshare.org/?bookshareId=12345',
      'https://evil.example/?bookshareId=12345',
      'https://read.bookshare.org/other?bookshareId=12345',
      'https://read.bookshare.org/?bookshareId=0',
      'https://read.bookshare.org/?bookshareId=abc',
      'https://read.bookshare.org/?bookshareId=12345&extra=1',
      'https://read.bookshare.org/?bookshareId=12345&href=..%2Fsecret.xhtml',
      'https://read.bookshare.org/?bookshareId=12345&href=%2e%2e%2fsecret.xhtml',
      'https://read.bookshare.org/?bookshareId=12345&href=%252e%252e%2Fsecret.xhtml',
      'https://read.bookshare.org/?bookshareId=12345&href=%252e%252e%252fsecret.xhtml',
      'https://read.bookshare.org/?bookshareId=12345&href=%25252e%25252e%25252fsecret.xhtml',
      'https://read.bookshare.org/?bookshareId=12345&href=chapter%25FF.xhtml',
      'https://read.bookshare.org/?bookshareId=12345&href=javascript%3Aalert(1)',
      'https://read.bookshare.org/?bookshareId=12345&href=ch1.xhtml%23p1%26evil%3D1',
      'javascript:alert(1)',
    ]) {
      expect(safeBookshareReaderHref(bad)).toBeNull();
    }
  });

  it('renders an accessible external link opening in a new tab', () => {
    render(
      <BookshareReaderLink
        url="https://read.bookshare.org/?bookshareId=12345&href=xhtml%2Fchapter004.xhtml%23p100"
        destinationCue="Chapter Four, page 100"
      />,
    );
    const link = screen.getByRole('link', {
      name: 'Open in Bookshare Reader — Chapter Four, page 100 (opens in a new tab)',
    });
    expect(link).toHaveAttribute(
      'href',
      'https://read.bookshare.org/?bookshareId=12345&href=xhtml%2Fchapter004.xhtml%23p100',
    );
    expect(link).toHaveAttribute('target', '_blank');
    expect(link).toHaveAttribute('rel', 'noopener noreferrer');
  });

  it('renders Open in Bookshare Reader across book, unit, passage, and search views while omitting on local books and citations', async () => {
    const bookUrl = 'https://read.bookshare.org/?bookshareId=445566';
    const unitUrl =
      'https://read.bookshare.org/?bookshareId=445566&href=xhtml%2Fchapter004.xhtml%23p100';

    const bookView = renderPage(
      '/books/w1',
      'book',
      {
        work: {
          id: 'w1',
          title: 'Harbor Lanterns',
          author: 'Jordan Vale',
          bookshare_reader_url: bookUrl,
          files: [],
          profile: {},
          sections: [],
        },
        outline: { nodes: [], offset: 0, next_offset: null, previous_offset: null },
      },
      <BookPage />,
    );
    expect(
      screen.getByRole('link', { name: /Open in Bookshare Reader — Harbor Lanterns/i }),
    ).toHaveAttribute('href', bookUrl);
    bookView.unmount();

    const unitView = renderPage(
      '/units/u1',
      'unit',
      {
        reading: {
          bookshare_reader_url: unitUrl,
          unit: { id: 'u1', title: 'Chapter Four', bookshare_reader_url: unitUrl },
          work: { id: 'w1', title: 'Harbor Lanterns', bookshare_reader_url: bookUrl },
          blocks: [],
          ancestors: [],
          limitations: [],
        },
        projects: [],
        projects_error: '',
      },
      <UnitPage />,
    );
    expect(
      screen.getByRole('link', { name: /Open in Bookshare Reader — Chapter Four/i }),
    ).toHaveAttribute('href', unitUrl);
    unitView.unmount();

    const passageView = renderPage(
      '/read/p1',
      'read',
      {
        reading: {
          bookshare_reader_url: unitUrl,
          passage: {
            id: 'p1',
            work_id: 'w1',
            title: 'Harbor Lanterns',
            attribution: 'Jordan Vale',
            location: 'harbor.epub · xhtml/chapter004.xhtml · page 100',
            bookshare_reader_url: unitUrl,
            source_paths: [],
            limitations: [],
          },
          section: { id: 's1', title: 'Chapter Four' },
          work: { id: 'w1', title: 'Harbor Lanterns', bookshare_reader_url: bookUrl },
          blocks: [],
        },
        context: 3,
        saved: false,
        projects: [],
        projects_error: '',
      },
      <PassagePage />,
    );
    expect(screen.getByRole('link', { name: /Open in Bookshare Reader/i })).toHaveAttribute(
      'href',
      unitUrl,
    );
    passageView.unmount();

    const searchClient = new QueryClient({
      defaultOptions: { queries: { retry: false, staleTime: Infinity } },
    });
    vi.stubGlobal(
      'fetch',
      vi.fn(
        async () =>
          new Response(
            JSON.stringify({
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
              },
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          ),
      ),
    );
    const searchView = render(
      <QueryClientProvider client={searchClient}>
        <MemoryRouter
          initialEntries={[
            {
              pathname: '/search',
              state: {
                readingRoomSearch: {
                  version: 2,
                  fields: {
                    q: 'lantern',
                    focus: '',
                    mode: '',
                    engine: '',
                    subject: '',
                    form: '',
                    book: '',
                    author: '',
                    text_type: '',
                  },
                  submitted: 'lantern',
                  disclosures: [],
                  result: {
                    direct: [
                      {
                        id: 'p1',
                        title: 'Harbor Lanterns',
                        heading: 'Chapter Four',
                        location: 'harbor.epub · xhtml/chapter004.xhtml · page 100',
                        text: 'Amber lantern beacons shine.',
                        attribution: 'Jordan Vale',
                        reason: 'Exact text match',
                        read_url: '/units/u1',
                        bookshare_reader_url: unitUrl,
                      },
                      {
                        id: 'p2',
                        title: 'Local Meadow',
                        heading: 'Chapter One',
                        location: 'meadow.docx · block 1',
                        text: 'Local meadow text.',
                        attribution: 'Local Author',
                        reason: 'Exact text match',
                        read_url: '/units/u2',
                      },
                    ],
                    connections: [],
                    warnings: [],
                    coverage: {},
                  },
                },
              },
            },
          ]}
        >
          <SearchPage />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    const searchLinks = await screen.findAllByRole('link', { name: /Open in Bookshare Reader/i });
    expect(searchLinks).toHaveLength(1);
    expect(searchLinks[0]).toHaveAttribute('href', unitUrl);
    searchView.unmount();

    // Citation view never renders Bookshare Reader links.
    const citeView = renderPage(
      '/cite/p1',
      'citation',
      {
        citation: {
          full_note: 'Jordan Vale, Harbor Lanterns, 100.',
          short_note: 'Vale, Harbor Lanterns, 100.',
          bibliography: 'Vale, Jordan. Harbor Lanterns.',
          warnings: [],
          locator: { display: '100', verified: true },
        },
        passage: {
          id: 'p1',
          work_id: 'w1',
          title: 'Harbor Lanterns',
          location: 'harbor.epub · page 100',
          bookshare_reader_url: unitUrl,
        },
        section: { id: 's1', title: 'Chapter Four' },
        locator: {},
        locator_type: 'page',
        locator_value: '100',
        saved: false,
        segment_id: '',
        projects: [],
        projects_error: '',
        message: '',
      },
      <CitationPage />,
    );
    expect(screen.queryByRole('link', { name: /Open in Bookshare Reader/i })).toBeNull();
    citeView.unmount();
  });
});
