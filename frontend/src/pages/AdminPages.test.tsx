import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { createMemoryRouter, RouterProvider } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { ReactNode } from 'react';
import { pageKey, type Fields, type UiPage } from '../api';
import {
  BibliographyPage,
  FocusBooksPage,
  MetadataPage,
  StatusPage,
  TaxonomyPage,
  TaxonomyTermPage,
} from './AdminPages';
import { BookRow } from './AdminShared';
import { IntakeDetailPage, IntakeListPage } from './IntakePages';

function renderPage(
  element: ReactNode,
  page: UiPage,
  path: string,
  post?: (fields: Fields) => Response,
) {
  const requests: { path: string; fields: Fields }[] = [];
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input) === '/api/ui/bootstrap') return Response.json({ csrf: 'test-token' });
      if (init?.method === 'POST') {
        const fields = (JSON.parse(String(init.body)) as { fields: Fields }).fields;
        requests.push({ path: String(input), fields });
        return post?.(fields) ?? Response.json(page);
      }
      if (String(input).includes('form-options')) return Response.json({ items: [] });
      return Response.json(page);
    }),
  );
  const client = new QueryClient({
    defaultOptions: { queries: { staleTime: Infinity, retry: false }, mutations: { retry: false } },
  });
  client.setQueryData(pageKey(path), page);
  const router = createMemoryRouter([{ path: '*', element }], { initialEntries: [path] });
  const result = render(
    <QueryClientProvider client={client}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  return { requests, router, ...result };
}

afterEach(() => vi.unstubAllGlobals());

function bibliography(): UiPage {
  return {
    page: 'bibliography',
    title: 'Citation details',
    nav: 'books',
    data: {
      target: {
        id: 'section-1',
        work_id: 'book-1',
        work_title: 'A book',
        title: 'A chapter',
        is_section: true,
        record: {
          title: null,
          short_title: null,
          type: 'chapter',
          authors: [{ given: 'Martin', family: 'King', suffix: 'Jr.', short: 'King' }],
          translators: null,
        },
      },
      fields: { title: 'Citation title', short_title: 'Shortened title' },
      roles: ['authors', 'translators'],
      inherited_translators: [{ literal: 'A. Translator' }],
      passage_id: '',
      saved: false,
      unchanged: false,
      projects_error: '',
    },
  };
}

describe('citation metadata controls', () => {
  it('preserves source names and suffixes, blanks unknowns, and keeps verification explicit', () => {
    renderPage(<BibliographyPage />, bibliography(), '/bibliography/section-1');
    expect(screen.getByRole('textbox', { name: 'Citation title' })).toHaveValue('');
    expect(screen.getByRole('textbox', { name: 'Shortened title' })).toHaveValue('');
    const authors = within(screen.getByRole('group', { name: 'Authors' }));
    expect(authors.getByRole('textbox', { name: 'Names as printed — one per line' })).toHaveValue(
      'Martin King, Jr.',
    );
    expect(
      authors.getByRole('textbox', {
        name: 'Short names or family names — corresponding lines (optional)',
      }),
    ).toHaveValue('King');
    expect(
      screen.getByRole('checkbox', { name: 'No named author appears in this source (verified).' }),
    ).not.toBeChecked();
    expect(
      screen.getByRole('checkbox', {
        name: 'Override the book’s translation credit for this contribution.',
      }),
    ).not.toBeChecked();
    expect(
      screen.getByRole('checkbox', {
        name: 'Also verify unchanged displayed details against this evidence.',
      }),
    ).not.toBeChecked();
    expect(screen.getByText('Current book translation credit: A. Translator.')).toBeInTheDocument();
    expect(screen.queryByRole('textbox', { name: 'Publisher' })).not.toBeInTheDocument();
    expect(screen.queryByRole('textbox', { name: 'Publication year' })).not.toBeInTheDocument();
  });

  it('submits explicit author absence separately from unknown authorship', async () => {
    const page = bibliography();
    const { requests } = renderPage(<BibliographyPage />, page, '/bibliography/section-1');
    const authors = within(screen.getByRole('group', { name: 'Authors' }));
    fireEvent.change(authors.getByRole('textbox', { name: 'Names as printed — one per line' }), {
      target: { value: '' },
    });
    fireEvent.click(
      screen.getByRole('checkbox', { name: 'No named author appears in this source (verified).' }),
    );
    fireEvent.change(screen.getByRole('textbox', { name: 'What source details did you verify?' }), {
      target: { value: 'The chapter states no named author. Opening page.' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Save citation details' }));
    await waitFor(() => expect(requests).toHaveLength(1));
    expect(requests[0].fields).toMatchObject({
      authors: '',
      authors_absent: 'yes',
      evidence: 'The chapter states no named author. Opening page.',
    });
    expect(requests[0].fields).not.toHaveProperty('translators_override');
    expect(requests[0].fields).not.toHaveProperty('verify_unchanged');
  });

  it('keeps unknown translation credit distinct from verified absence and describes verification choices', () => {
    const page = bibliography();
    if (page.page !== 'bibliography') throw new Error('Expected bibliography fixture');
    page.data.inherited_translators = [];
    renderPage(<BibliographyPage />, page, '/bibliography/section-1');
    expect(screen.getByText('Current book translation credit: None recorded.')).toBeInTheDocument();
    expect(screen.queryByText(/None explicitly recorded/)).not.toBeInTheDocument();
    expect(
      screen.getByRole('checkbox', {
        name: 'Override the book’s translation credit for this contribution.',
      }),
    ).toHaveAccessibleDescription(/Leave unchecked to inherit the book’s translation credit/);
    expect(
      screen.getByRole('checkbox', { name: 'No named author appears in this source (verified).' }),
    ).toHaveAccessibleDescription(
      /Leave names blank and this box unchecked when authorship is unknown/,
    );
    expect(
      screen.getByRole('combobox', { name: 'Scripture scope (Scripture only)' }),
    ).toHaveAccessibleDescription(/Only confirm biblical text after checking every included block/);
    expect(
      screen.getByRole('checkbox', {
        name: 'Also verify unchanged displayed details against this evidence.',
      }),
    ).toHaveAccessibleDescription(/Leave unchecked to preserve the source and verification status/);
    expect(
      screen.getByRole('textbox', { name: 'What source details did you verify?' }),
    ).toHaveAccessibleDescription(/Identify the title page, publication page, chapter heading/);
  });

  it('appends contributor suggestions once without changing printed names or paired short names', () => {
    renderPage(<BibliographyPage />, bibliography(), '/bibliography/section-1');
    const authors = within(screen.getByRole('group', { name: 'Authors' }));
    const names = authors.getByRole('textbox', { name: 'Names as printed — one per line' });
    fireEvent.change(names, { target: { value: 'King, Martin, Jr.\n\n' } });
    const helper = authors.getByRole('combobox', {
      name: 'Find or add names as printed — one per line',
    });
    expect(authors.getAllByRole('combobox')).toHaveLength(1);
    expect(helper).toHaveAttribute('maxlength', '6000');
    fireEvent.change(helper, { target: { value: 'King, Martin, Jr.' } });
    fireEvent.click(authors.getByRole('button', { name: 'Add to list' }));
    expect(names).toHaveValue('King, Martin, Jr.\n\nKing, Martin, Jr.');
    expect(
      authors.getByRole('textbox', {
        name: 'Short names or family names — corresponding lines (optional)',
      }),
    ).toHaveValue('King');
  });
});

describe('vocabulary and catalog controls', () => {
  it('keeps vocabulary search editable and preserves the query', () => {
    const page: UiPage = {
      page: 'taxonomy',
      title: 'Subjects & connections',
      nav: 'taxonomy',
      data: {
        vocabulary: { query: 'Oríkì & poetry', facets: [], terms: [] },
        next_url: null,
        previous_url: null,
      },
    };
    renderPage(<TaxonomyPage />, page, '/taxonomy?q=Or%C3%ADk%C3%AC');
    const control = screen.getByRole('combobox', {
      name: 'Find a subject, form, or other classification',
    });
    expect(control).toHaveValue('Oríkì & poetry');
    expect(control).not.toHaveAttribute('readonly');
    fireEvent.change(control, { target: { value: 'Verse and ecology' } });
    expect(control).toHaveValue('Verse and ecology');
  });

  it('labels term editors and retains submitted text when a relation is rejected', async () => {
    const page: UiPage = {
      page: 'taxonomy_term',
      title: 'Add a term',
      nav: 'taxonomy',
      data: {
        term: { label: '', aliases: [] },
        relation_labels: { broader: [], narrower: [], related: [] },
        creating: true,
        action: '/taxonomy/new',
        saved: false,
        error: null,
      },
    };
    const { container } = renderPage(<TaxonomyTermPage />, page, '/taxonomy/new', (fields) =>
      Response.json(
        {
          ...page,
          data: {
            ...page.data,
            term: { label: fields.label, aliases: [], evidence: fields.evidence },
            error: 'Create the vocabulary term before linking it.',
          },
        },
        { status: 400 },
      ),
    );
    fireEvent.change(screen.getByRole('textbox', { name: 'Name' }), {
      target: { value: '<script>bad()</script>' },
    });
    fireEvent.change(screen.getByRole('textbox', { name: 'Related ideas' }), {
      target: { value: 'Unknown term' },
    });
    fireEvent.change(screen.getByRole('textbox', { name: 'Evidence or editorial reason' }), {
      target: { value: 'Keep this editorial reason.' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Save vocabulary term' }));
    await waitFor(() =>
      expect(screen.getByRole('alert')).toHaveTextContent('Create the vocabulary term'),
    );
    expect(screen.getByRole('textbox', { name: 'Name' })).toHaveValue('<script>bad()</script>');
    expect(screen.getByRole('textbox', { name: 'Related ideas' })).toHaveValue('Unknown term');
    expect(screen.getByRole('textbox', { name: 'Evidence or editorial reason' })).toHaveValue(
      'Keep this editorial reason.',
    );
    expect(container.querySelector('script')).toBeNull();
  });

  it('renders compact escaped catalog entries with decorative covers and separate choice labels', () => {
    const page: UiPage = { page: 'focuses', title: 'Focuses', nav: 'focus', data: { focuses: [] } };
    const { container } = renderPage(
      <BookRow
        book={{
          id: 'unsafe',
          title: '<script>bad()</script>',
          author: '<img src=x onerror=bad()>',
          catalog_edition: 'Second edition',
          catalog_year: '2025',
          metadata: { edition: { private: 'internal' } },
        }}
        choice="pick-book"
      />,
      page,
      '/focus',
    );
    expect(
      screen.getByRole('checkbox', { name: 'Prefer <script>bad()</script>' }),
    ).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'View <script>bad()</script>' })).toHaveAttribute(
      'href',
      '/books/unsafe',
    );
    expect(container.querySelector('label a')).toBeNull();
    expect(container.querySelector('script')).toBeNull();
    expect(container.querySelectorAll('img')).toHaveLength(1);
    expect(container.querySelector('img')).toHaveAttribute('alt', '');
    expect(container.querySelector('img')).toHaveAttribute('width', '48');
    expect(container.querySelector('img')).toHaveAttribute('height', '72');
    expect(screen.getByText('Second edition · 2025')).toBeInTheDocument();
    expect(screen.queryByText(/internal/)).not.toBeInTheDocument();
  });

  it('submits preferred books with the current page, query, and sort', async () => {
    const books = [
      { id: 'book-100', title: 'Book100', author: '', catalog_credit: 'A. Author' },
      { id: 'book-099', title: 'Book099', author: '', catalog_credit: 'B. Author' },
    ];
    const page = {
      page: 'focus-books',
      title: 'Preferred books',
      nav: 'focus',
      data: {
        focus: {
          id: 'fixture',
          name: 'Research',
          description: '',
          breadth: 'balanced',
          books: ['book-001', 'book-100'],
        },
        books,
        result: { total: 100, offset: 0, limit: 50, sort: 'creator', books, has_more: true },
        q: '',
        offset: 0,
        sort: 'creator',
        saved: false,
        next_url: null,
        previous_url: null,
      },
    } as UiPage;
    const { requests } = renderPage(<FocusBooksPage />, page, '/focus/fixture/books?sort=creator');
    fireEvent.click(screen.getByRole('checkbox', { name: 'Prefer Book100' }));
    fireEvent.click(screen.getByRole('checkbox', { name: 'Prefer Book099' }));
    fireEvent.click(screen.getByRole('button', { name: 'Save choices on this page' }));
    await waitFor(() => expect(requests).toHaveLength(1));
    expect(requests[0].fields).toMatchObject({
      sort: 'creator',
      offset: '0',
      q: '',
      books: 'book-099',
    });
  });

  it('offers source text-type choices only when the server includes that editable field', () => {
    const page = {
      page: 'metadata',
      title: 'Edit information',
      nav: 'books',
      data: {
        target_id: 'section-1',
        work: { id: 'book-1', title: 'Book', author: '' },
        target: { title: 'Chapter' },
        section_offset: 0,
        saved: false,
        fields: ['text_type', 'title'],
        suggestion_kinds: {},
        text_types: ['prose', 'commentary', 'mixed'],
        projects_error: '',
      },
    } as UiPage;
    renderPage(<MetadataPage />, page, '/metadata/section-1?work=book-1');
    expect(screen.getByRole('combobox', { name: 'Correct kind of writing' })).toBeInTheDocument();
    expect(screen.getByRole('option', { name: 'Mixed' })).toBeInTheDocument();
    fireEvent.change(screen.getByRole('combobox', { name: 'Field to correct' }), {
      target: { value: 'title' },
    });
    expect(screen.getByRole('textbox', { name: 'Correct value' })).toBeInTheDocument();
    expect(
      screen.queryByRole('combobox', { name: 'Correct kind of writing' }),
    ).not.toBeInTheDocument();
  });

  it('preserves raw metadata across field and JSON switches and submits the selected text type', async () => {
    const page: UiPage = {
      page: 'metadata',
      title: 'Edit information',
      nav: 'books',
      data: {
        target_id: 'section-1',
        work: { id: 'book-1', title: 'Book', author: '' },
        target: { title: 'Chapter' },
        section_offset: 50,
        saved: false,
        fields: ['title', 'text_type', 'author'],
        suggestion_kinds: { author: 'authors' },
        text_types: ['prose', 'commentary', 'mixed'],
        projects_error: '',
      },
    };
    const { requests } = renderPage(
      <MetadataPage />,
      page,
      '/metadata/section-1?work=book-1&section_offset=50',
    );
    const field = screen.getByRole('combobox', { name: 'Field to correct' });
    fireEvent.change(screen.getByRole('textbox', { name: 'Correct value' }), {
      target: { value: ' commentary \n' },
    });
    fireEvent.change(field, { target: { value: 'text_type' } });
    expect(screen.getByRole('combobox', { name: 'Correct kind of writing' })).toHaveValue(
      'commentary',
    );
    fireEvent.click(screen.getByText('Structured value — advanced'));
    const json = screen.getByRole('checkbox', { name: 'Interpret the value above as JSON' });
    fireEvent.click(json);
    const raw = screen.getByRole('textbox', { name: 'Correct value' });
    expect(raw).toHaveValue(' commentary \n');
    expect(raw).toHaveAccessibleDescription(/Enter valid JSON. Existing text is preserved/);
    fireEvent.change(raw, { target: { value: ' {"custom":"value"} \n' } });
    fireEvent.click(json);
    expect(screen.getByRole('combobox', { name: 'Correct kind of writing' })).toHaveValue('');
    fireEvent.click(json);
    expect(screen.getByRole('textbox', { name: 'Correct value' })).toHaveValue(
      ' {"custom":"value"} \n',
    );
    fireEvent.change(field, { target: { value: 'title' } });
    fireEvent.click(json);
    expect(screen.getByRole('textbox', { name: 'Correct value' })).toHaveValue(
      ' {"custom":"value"} \n',
    );
    fireEvent.change(field, { target: { value: 'text_type' } });
    fireEvent.change(screen.getByRole('combobox', { name: 'Correct kind of writing' }), {
      target: { value: 'mixed' },
    });
    fireEvent.change(field, { target: { value: 'title' } });
    expect(screen.getByRole('textbox', { name: 'Correct value' })).toHaveValue('mixed');
    fireEvent.change(field, { target: { value: 'text_type' } });
    fireEvent.change(screen.getByRole('textbox', { name: 'Source or reason for the correction' }), {
      target: { value: 'Poetry and commentary on pages 2–3.' },
    });
    expect(screen.getByRole('link', { name: 'Back to book' })).toHaveAttribute(
      'href',
      '/books/book-1?section_offset=50',
    );
    fireEvent.click(screen.getByRole('button', { name: 'Save correction' }));
    await waitFor(() => expect(requests).toHaveLength(1));
    expect(requests[0].fields).toMatchObject({
      field: 'text_type',
      value: 'mixed',
      section_offset: '50',
    });
    expect(requests[0].fields).not.toHaveProperty('value_format');
  });

  it('uses one credit suggestion helper and preserves the raw credit while toggling JSON', () => {
    const page: UiPage = {
      page: 'metadata',
      title: 'Edit information',
      nav: 'books',
      data: {
        target_id: 'book-1',
        work: { id: 'book-1', title: 'Book', author: '' },
        target: { title: 'Book' },
        section_offset: 0,
        saved: false,
        fields: ['author'],
        suggestion_kinds: { author: 'authors' },
        text_types: [],
        projects_error: '',
      },
    };
    renderPage(<MetadataPage />, page, '/metadata/book-1');
    const raw = screen.getByRole('textbox', { name: 'Correct value' });
    fireEvent.change(raw, { target: { value: 'Old credit' } });
    expect(screen.getAllByRole('combobox', { name: 'Find a recorded value' })).toHaveLength(1);
    fireEvent.click(screen.getByRole('button', { name: 'Use value' }));
    expect(raw).toHaveValue('Old credit');
    fireEvent.change(screen.getByRole('combobox', { name: 'Find a recorded value' }), {
      target: { value: 'King, Martin, Jr.' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Use value' }));
    expect(raw).toHaveValue('King, Martin, Jr.');
    fireEvent.click(screen.getByText('Structured value — advanced'));
    const json = screen.getByRole('checkbox', { name: 'Interpret the value above as JSON' });
    fireEvent.click(json);
    expect(raw).toHaveValue('King, Martin, Jr.');
    expect(
      screen.queryByRole('combobox', { name: 'Find a recorded value' }),
    ).not.toBeInTheDocument();
    fireEvent.click(json);
    expect(screen.getAllByRole('combobox', { name: 'Find a recorded value' })).toHaveLength(1);
    expect(raw).toHaveValue('King, Martin, Jr.');
  });
});

it('keeps intake progress manual and submits the job version with an undo', async () => {
  const page = {
    page: 'intake_detail',
    title: 'Intake',
    nav: 'intake',
    data: {
      job: {
        id: 'intake-1',
        display_title: 'A book',
        version: 4,
        status_label: 'Finished',
        text_label: 'Ready',
        semantic_label: 'Ready',
      },
      ai_permission: null,
      counts: { reviewed: 1, total: 1 },
      change_page: {
        total: 1,
        start: 1,
        end: 1,
        items: [
          {
            field_label: 'Displayed title',
            after_display: '<script>unsafe()</script>',
            before_display: 'Old title',
            status: 'active',
            status_label: 'Automatically saved',
            event_id: 'event-1',
            undoable: true,
            review_url: '/review/book-1',
          },
        ],
      },
      target_page: { total: 0, items: [] },
      can_undo: true,
      can_pause: false,
      can_request_review: false,
      can_resume: false,
      work: '',
      work_targets: [],
      skipped: [],
      duplicate_links: [],
      discrepancies: [],
      view: 'all',
      refresh_url: '/intake/intake-1',
      message: '',
      error: '',
      permission_message: '',
      permission_error: '',
      refresh_failed: false,
    },
  } as UiPage;
  const { requests, container } = renderPage(<IntakeDetailPage />, page, '/intake/intake-1');
  expect(screen.getAllByText('Local only (unverified)').length).toBeGreaterThanOrEqual(1);
  expect(screen.getByRole('button', { name: 'Refresh progress' })).toBeEnabled();
  fireEvent.click(screen.getByText('Automatic changes (1)'));
  fireEvent.click(
    screen.getByRole('button', { name: 'Undo this automatic change: Displayed title' }),
  );
  await waitFor(() => expect(requests).toHaveLength(1));
  expect(requests[0]).toEqual({
    path: '/api/ui/intake/intake-1/undo',
    fields: { version: '4', event_id: 'event-1' },
  });
  expect(container.querySelector('script')).toBeNull();
});

describe('disk space reporting and refusal announcements', () => {
  function statusPage(overrides?: {
    free?: string;
    available?: string;
    exactFits?: boolean;
    semanticEnabled?: boolean;
    error?: string;
  }): UiPage {
    const free = overrides?.free ?? '20 GB';
    const available = overrides?.available ?? '19 GB';
    const exactFits = overrides?.exactFits ?? true;
    const semanticEnabled = overrides?.semanticEnabled ?? false;
    return {
      page: 'status',
      title: 'Library status',
      nav: 'status',
      data: {
        synced: false,
        error: overrides?.error ?? '',
        status: {
          books: 2,
          ready_files: 2,
          sections: 6,
          passages: 24,
          freshness: { fresh: true },
          semantic: {
            state: semanticEnabled ? 'ready' : 'awaiting_engine_selection',
            coverage_books: semanticEnabled ? 2 : 0,
          },
          disk: {
            free_bytes: exactFits ? 20_000_000_000 : 500_000_000,
            safety_margin_bytes: 1_000_000_000,
            available_for_build_bytes: exactFits ? 19_000_000_000 : 0,
            estimates: {
              exact_peak_bytes: 2_500_000,
              semantic_peak_bytes: 4_200_000,
              combined_peak_bytes: 6_700_000,
              exact_fits: exactFits,
              semantic_fits: exactFits,
              combined_fits: exactFits,
              semantic_engine: 'openai',
              semantic_enabled: semanticEnabled,
            },
            readable: {
              free,
              safety_margin: '1 GB',
              available_for_build: available,
              exact_peak: '2.5 MB',
              semantic_peak: '4.2 MB',
              combined_peak: '6.7 MB',
            },
          },
        },
      },
    };
  }

  it('displays disk space numbers, permanently mounts live regions, announces 507 sync refusal, and preserves focus', async () => {
    const refusalMessage =
      'Not enough free disk space to start the exact index build. Estimated peak space needed: 2.5 MB. Current free space: 500 MB, leaving 0 bytes available after the 1 GB safety margin.';
    const refusedPage = statusPage({
      free: '500 MB',
      available: '0 bytes',
      exactFits: false,
      error: refusalMessage,
    });
    renderPage(<StatusPage />, statusPage({ semanticEnabled: true }), '/status', () =>
      Response.json(refusedPage, { status: 507 }),
    );

    const diskSection = within(screen.getByRole('region', { name: 'Disk space' }));
    expect(diskSection.getByText('20 GB')).toBeInTheDocument();
    expect(diskSection.getByText('1 GB')).toBeInTheDocument();
    expect(diskSection.getByText('19 GB')).toBeInTheDocument();
    expect(diskSection.getByText('2.5 MB')).toBeInTheDocument();
    expect(diskSection.getByText('4.2 MB')).toBeInTheDocument();
    expect(diskSection.getByText('6.7 MB')).toBeInTheDocument();
    expect(diskSection.getByText('Estimated semantic build peak (OpenAI)')).toBeInTheDocument();

    // Live regions must already be mounted in the DOM before the first announcement.
    const syncAlert = screen.getByRole('alert', { name: 'Library sync' });
    const statusRegion = screen.getByRole('status');
    expect(syncAlert).toHaveTextContent('');
    expect(statusRegion).toHaveTextContent('');

    const syncButton = screen.getByRole('button', { name: 'Sync library' });
    syncButton.focus();
    expect(syncButton).toHaveFocus();
    fireEvent.click(syncButton);

    await waitFor(() =>
      expect(screen.getByRole('alert', { name: 'Library sync' })).toHaveTextContent(refusalMessage),
    );
    // Same permanently mounted live-region node received the announcement, and focus stayed intact.
    expect(screen.getByRole('alert', { name: 'Library sync' })).toBe(syncAlert);
    expect(syncButton).toHaveFocus();
    expect(diskSection.getByText('500 MB')).toBeInTheDocument();

    // Refreshing status clears the old refusal once the fresh status page loads.
    fireEvent.click(screen.getByRole('button', { name: 'Refresh status' }));
    await waitFor(() =>
      expect(screen.getByRole('alert', { name: 'Library sync' })).toHaveTextContent(''),
    );
  });

  it('announces disk-space refusal in a permanently mounted live region on intake resume', async () => {
    const refusal =
      'Not enough free disk space to start the semantic index build. Estimated peak space needed: 4.2 MB. Current free space: 500 MB, leaving 0 bytes available after the 1 GB safety margin.';
    const page = {
      page: 'intake_detail',
      title: 'Book intake',
      nav: 'intake',
      data: {
        job: {
          id: 'intake-disk',
          display_title: 'Synthetic Volume',
          version: 2,
          status: 'paused',
          status_label: 'Paused',
          reason_code: 'disk_space',
          reason: refusal,
          text_label: 'Ready',
          semantic_label: 'Waiting to start',
        },
        counts: { reviewed: 0, total: 1, needs_attention: 0, incomplete: 0 },
        change_page: { total: 0, items: [] },
        target_page: { total: 0, items: [] },
        can_undo: false,
        can_pause: false,
        can_request_review: false,
        can_resume: true,
        retry_semantic: false,
        work: '',
        work_targets: [],
        skipped: [],
        duplicate_links: [],
        discrepancies: [],
        view: 'all',
        refresh_url: '/intake/intake-disk',
        ai_permission: null,
        message: '',
        error: '',
        permission_message: '',
        permission_error: '',
        refresh_failed: false,
      },
    } as UiPage;
    const refused = { ...page, data: { ...page.data, error: refusal } } as UiPage;
    renderPage(<IntakeDetailPage />, page, '/intake/intake-disk', () =>
      Response.json(refused, { status: 507 }),
    );
    const progressRegion = screen.getByRole('status', { name: 'Intake progress' });
    expect(progressRegion).toHaveTextContent(refusal);
    const alertRegion = screen.getByRole('alert', { name: '' });
    expect(alertRegion).toHaveTextContent('');
    const resumeButton = screen.getByRole('button', { name: 'Resume this intake' });
    resumeButton.focus();
    expect(resumeButton).toHaveFocus();
    fireEvent.click(resumeButton);
    await waitFor(() => expect(screen.getByRole('alert', { name: '' })).toHaveTextContent(refusal));
    expect(screen.getByRole('alert', { name: '' })).toBe(alertRegion);
    expect(resumeButton).toHaveFocus();

    const refreshButton = screen.getByRole('button', { name: 'Refresh progress' });
    refreshButton.focus();
    fireEvent.click(refreshButton);
    await waitFor(() => expect(screen.getByRole('alert', { name: '' })).toHaveTextContent(''));
    expect(refreshButton).toHaveFocus();
  });

  it('preserves focus and announces HTTP 507 refresh refusal when saving a metadata correction', async () => {
    const refusal =
      'Your correction was saved, but refreshing the search index could not start. Not enough free disk space to start the exact index build.';
    const page: UiPage = {
      page: 'metadata',
      title: 'Edit information',
      nav: 'books',
      data: {
        target_id: 'book-1',
        work: { id: 'book-1', title: 'Book', author: '' },
        target: { title: 'Book' },
        section_offset: 0,
        saved: false,
        fields: ['notes'],
        suggestion_kinds: {},
        text_types: [],
        projects_error: '',
      },
    };
    renderPage(<MetadataPage />, page, '/metadata/book-1?work=book-1', () =>
      Response.json({ error: refusal }, { status: 507 }),
    );
    const alertRegion = screen.getByRole('alert');
    expect(alertRegion).toHaveTextContent('');
    fireEvent.change(screen.getByRole('textbox', { name: 'Correct value' }), {
      target: { value: 'Verified editorial note.' },
    });
    fireEvent.change(screen.getByRole('textbox', { name: 'Source or reason for the correction' }), {
      target: { value: 'Opening page.' },
    });
    const saveButton = screen.getByRole('button', { name: 'Save correction' });
    saveButton.focus();
    expect(saveButton).toHaveFocus();
    fireEvent.click(saveButton);
    await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent(refusal));
    expect(screen.getByRole('alert')).toBe(alertRegion);
    expect(saveButton).toHaveFocus();
  });

  it('preserves active project on MetadataPage and BibliographyPage during projects_error and lets users clear it', async () => {
    const errorNotice = 'Project choices could not be loaded from the private projects store.';
    const healthyProjects = [
      {
        id: 'project_on',
        title: 'Ethics Midterm',
        parent_type: 'course',
        parent_title: 'Moral Theology',
        parent_term: 'Spring 2027',
        work_record_enabled: true,
      },
    ];
    sessionStorage.clear();
    try {
      const metadataPage: UiPage = {
        page: 'metadata',
        title: 'Edit information',
        nav: 'books',
        data: {
          target_id: 'book-1',
          work: { id: 'book-1', title: 'Book', author: '' },
          target: { title: 'Book' },
          section_offset: 0,
          saved: false,
          fields: ['notes'],
          suggestion_kinds: {},
          text_types: [],
          projects: healthyProjects,
          projects_error: '',
        },
      };
      const degradedMetadataPage: UiPage = {
        ...metadataPage,
        data: { ...metadataPage.data, projects: [], projects_error: errorNotice },
      };
      let metaStep = 0;
      const metaRender = renderPage(
        <MetadataPage />,
        metadataPage,
        '/metadata/book-1?work=book-1',
        () => {
          metaStep += 1;
          if (metaStep === 1) return Response.json(degradedMetadataPage, { status: 400 });
          return Response.json(degradedMetadataPage);
        },
      );
      const metaPicker = screen.getByLabelText(/Project/i);
      fireEvent.change(metaPicker, { target: { value: 'project_on' } });
      fireEvent.change(screen.getByRole('textbox', { name: 'Correct value' }), {
        target: { value: 'Verified note.' },
      });
      fireEvent.change(
        screen.getByRole('textbox', { name: 'Source or reason for the correction' }),
        { target: { value: 'Title page.' } },
      );
      fireEvent.click(screen.getByRole('button', { name: 'Save correction' }));
      await waitFor(() => expect(metaRender.requests).toHaveLength(1));
      expect(metaRender.requests[0].fields.project_id).toBe('project_on');

      // After degraded response returns projects: [] + projects_error, picker stays mounted with preserved choice.
      await waitFor(() => expect(metaPicker).toHaveAccessibleDescription(errorNotice));
      expect(metaPicker).toHaveValue('project_on');
      expect(
        screen.getByRole('option', {
          name: /Ethics Midterm.*selection preserved — project choices unavailable/i,
        }),
      ).toBeInTheDocument();

      // Re-submitting before clearing keeps preserved project_id (not silently dropped).
      fireEvent.click(screen.getByRole('button', { name: 'Save correction' }));
      await waitFor(() => expect(metaRender.requests).toHaveLength(2));
      expect(metaRender.requests[1].fields.project_id).toBe('project_on');

      // Clearing to "No project selected" keeps focus on the picker and lets the user save unlinked.
      metaPicker.focus();
      fireEvent.change(metaPicker, { target: { value: '' } });
      expect(metaPicker).toHaveFocus();
      fireEvent.click(screen.getByRole('button', { name: 'Save correction' }));
      await waitFor(() => expect(metaRender.requests).toHaveLength(3));
      expect(metaRender.requests[2].fields.project_id).toBe('');
      metaRender.unmount();

      // Same behavior on BibliographyPage.
      sessionStorage.clear();
      const bibPage: UiPage = {
        page: 'bibliography',
        title: 'Citation details',
        nav: 'books',
        data: {
          target: {
            id: 'book-1',
            work_id: 'book-1',
            work_title: 'Book',
            title: 'Book',
            is_section: false,
            is_passage: false,
            record: { title: 'Book', authors: [], editors: [], translators: [] },
          },
          passage_id: '',
          fields: { publisher: 'Publisher' },
          roles: ['authors'],
          inherited_translators: [],
          saved: false,
          unchanged: false,
          projects: healthyProjects,
          projects_error: '',
        },
      };
      const degradedBibPage: UiPage = {
        ...bibPage,
        data: { ...bibPage.data, projects: [], projects_error: errorNotice },
      };
      let bibStep = 0;
      const bibRender = renderPage(<BibliographyPage />, bibPage, '/bibliography/book-1', () => {
        bibStep += 1;
        if (bibStep === 1) return Response.json(degradedBibPage, { status: 400 });
        return Response.json(degradedBibPage);
      });
      const bibPicker = screen.getByLabelText(/Project/i);
      fireEvent.change(bibPicker, { target: { value: 'project_on' } });
      fireEvent.change(
        screen.getByRole('textbox', { name: 'What source details did you verify?' }),
        { target: { value: 'Copyright page.' } },
      );
      fireEvent.click(screen.getByRole('button', { name: 'Save citation details' }));
      await waitFor(() => expect(bibRender.requests).toHaveLength(1));
      expect(bibRender.requests[0].fields.project_id).toBe('project_on');

      await waitFor(() => expect(bibPicker).toHaveAccessibleDescription(errorNotice));
      expect(bibPicker).toHaveValue('project_on');
      fireEvent.click(screen.getByRole('button', { name: 'Save citation details' }));
      await waitFor(() => expect(bibRender.requests).toHaveLength(2));
      expect(bibRender.requests[1].fields.project_id).toBe('project_on');

      bibPicker.focus();
      fireEvent.change(bibPicker, { target: { value: '' } });
      expect(bibPicker).toHaveFocus();
      fireEvent.click(screen.getByRole('button', { name: 'Save citation details' }));
      await waitFor(() => expect(bibRender.requests).toHaveLength(3));
      expect(bibRender.requests[2].fields.project_id).toBe('');
    } finally {
      sessionStorage.clear();
    }
  });

  it('preserves stored Project context visibly on a degraded first load in MetadataPage and BibliographyPage until cleared', async () => {
    const errorNotice = 'Project choices could not be loaded from the private projects store.';
    try {
      // 1. MetadataPage cold load with sessionStorage Project ID and initial projects_error.
      sessionStorage.setItem('reading-room:active-project', 'project_on');
      const degradedMetaPage: UiPage = {
        page: 'metadata',
        title: 'Edit information',
        nav: 'books',
        data: {
          target_id: 'book-1',
          work: { id: 'book-1', title: 'Book', author: '' },
          target: { title: 'Book' },
          section_offset: 0,
          saved: false,
          fields: ['notes'],
          suggestion_kinds: {},
          text_types: [],
          projects: [],
          projects_error: errorNotice,
        },
      };
      const metaRender = renderPage(
        <MetadataPage />,
        degradedMetaPage,
        '/metadata/book-1?work=book-1',
        () => Response.json(degradedMetaPage),
      );
      const metaPicker = screen.getByLabelText(/Project/i);
      expect(metaPicker).toHaveValue('project_on');
      expect(
        screen.getByRole('option', {
          name: /project_on \(unverified saved selection — project choices unavailable\)/i,
        }),
      ).toBeInTheDocument();
      fireEvent.change(screen.getByRole('textbox', { name: 'Correct value' }), {
        target: { value: 'Note text.' },
      });
      fireEvent.change(
        screen.getByRole('textbox', { name: 'Source or reason for the correction' }),
        { target: { value: 'Title page.' } },
      );
      fireEvent.click(screen.getByRole('button', { name: 'Save correction' }));
      await waitFor(() => expect(metaRender.requests).toHaveLength(1));
      expect(metaRender.requests[0].fields.project_id).toBe('project_on');

      // Clearing explicitly allows saving unlinked.
      fireEvent.change(metaPicker, { target: { value: '' } });
      expect(metaPicker).toHaveValue('');
      fireEvent.click(screen.getByRole('button', { name: 'Save correction' }));
      await waitFor(() => expect(metaRender.requests).toHaveLength(2));
      expect(metaRender.requests[1].fields.project_id).toBe('');
      metaRender.unmount();

      // 2. BibliographyPage cold load with sessionStorage Project ID and initial projects_error.
      sessionStorage.setItem('reading-room:active-project', 'project_on');
      const degradedBibPage: UiPage = {
        page: 'bibliography',
        title: 'Citation details',
        nav: 'books',
        data: {
          target: {
            id: 'book-1',
            work_id: 'book-1',
            work_title: 'Book',
            title: 'Book',
            is_section: false,
            is_passage: false,
            record: { title: 'Book', authors: [], editors: [], translators: [] },
          },
          passage_id: '',
          fields: { publisher: 'Publisher' },
          roles: ['authors'],
          inherited_translators: [],
          saved: false,
          unchanged: false,
          projects: [],
          projects_error: errorNotice,
        },
      };
      const bibRender = renderPage(
        <BibliographyPage />,
        degradedBibPage,
        '/bibliography/book-1',
        () => Response.json(degradedBibPage),
      );
      const bibPicker = screen.getByLabelText(/Project/i);
      expect(bibPicker).toHaveValue('project_on');
      expect(
        screen.getByRole('option', {
          name: /project_on \(unverified saved selection — project choices unavailable\)/i,
        }),
      ).toBeInTheDocument();
      fireEvent.change(
        screen.getByRole('textbox', { name: 'What source details did you verify?' }),
        { target: { value: 'Copyright page.' } },
      );
      fireEvent.click(screen.getByRole('button', { name: 'Save citation details' }));
      await waitFor(() => expect(bibRender.requests).toHaveLength(1));
      expect(bibRender.requests[0].fields.project_id).toBe('project_on');

      fireEvent.change(bibPicker, { target: { value: '' } });
      fireEvent.click(screen.getByRole('button', { name: 'Save citation details' }));
      await waitFor(() => expect(bibRender.requests).toHaveLength(2));
      expect(bibRender.requests[1].fields.project_id).toBe('');
    } finally {
      sessionStorage.clear();
    }
  });

  it('keeps the same request_id across unchanged retries and rotates after edits or success on MetadataPage and BibliographyPage', async () => {
    const metaPage: UiPage = {
      page: 'metadata',
      title: 'Edit information',
      nav: 'books',
      data: {
        target_id: 'book-1',
        work: { id: 'book-1', title: 'Book', author: '' },
        target: { title: 'Book' },
        section_offset: 0,
        saved: false,
        fields: ['notes', 'author'],
        suggestion_kinds: {},
        text_types: [],
        projects: [],
        projects_error: '',
      },
    };
    let metaCalls = 0;
    const metaRender = renderPage(
      <MetadataPage />,
      metaPage,
      '/metadata/book-1?work=book-1',
      () => {
        metaCalls += 1;
        if (metaCalls === 1 || metaCalls === 2) {
          return Response.json({ error: 'Temporary disk interruption.' }, { status: 507 });
        }
        return Response.json({ ...metaPage, data: { ...metaPage.data, saved: true } });
      },
    );
    fireEvent.change(screen.getByRole('textbox', { name: 'Correct value' }), {
      target: { value: 'Retryable note.' },
    });
    fireEvent.change(screen.getByRole('textbox', { name: 'Source or reason for the correction' }), {
      target: { value: 'Title page.' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Save correction' }));
    await waitFor(() => expect(metaRender.requests).toHaveLength(1));
    await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent(/Temporary disk/i));
    const firstMetaKey = String(metaRender.requests[0].fields.request_id || '');
    expect(firstMetaKey).toMatch(/^ann_[A-Za-z0-9_.:-]+$/);

    // Unchanged retry after 507 failure reuses the exact same request_id.
    fireEvent.click(screen.getByRole('button', { name: 'Save correction' }));
    await waitFor(() => expect(metaRender.requests).toHaveLength(2));
    expect(metaRender.requests[1].fields.request_id).toBe(firstMetaKey);

    // Editing a field after a failed submit generates a fresh request_id instead of colliding.
    fireEvent.change(screen.getByRole('combobox', { name: 'Field to correct' }), {
      target: { value: 'author' },
    });
    fireEvent.change(screen.getByRole('textbox', { name: 'Correct value' }), {
      target: { value: 'Updated Author' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Save correction' }));
    await waitFor(() => expect(metaRender.requests).toHaveLength(3));
    const editedMetaKey = String(metaRender.requests[2].fields.request_id || '');
    expect(editedMetaKey).toMatch(/^ann_[A-Za-z0-9_.:-]+$/);
    expect(editedMetaKey).not.toBe(firstMetaKey);

    // Subsequent save after success also rotates to a fresh request_id.
    await waitFor(() => expect(screen.getByText(/Correction saved/i)).toBeInTheDocument());
    fireEvent.click(screen.getByRole('button', { name: 'Save correction' }));
    await waitFor(() => expect(metaRender.requests).toHaveLength(4));
    const rotatedMetaKey = String(metaRender.requests[3].fields.request_id || '');
    expect(rotatedMetaKey).toMatch(/^ann_[A-Za-z0-9_.:-]+$/);
    expect(rotatedMetaKey).not.toBe(editedMetaKey);
    metaRender.unmount();

    const bibPage: UiPage = {
      page: 'bibliography',
      title: 'Citation details',
      nav: 'books',
      data: {
        target: {
          id: 'book-1',
          work_id: 'book-1',
          work_title: 'Book',
          title: 'Book',
          is_section: false,
          is_passage: false,
          record: { title: 'Book', authors: [], editors: [], translators: [] },
        },
        passage_id: '',
        fields: { publisher: 'Publisher' },
        roles: ['authors'],
        inherited_translators: [],
        saved: false,
        unchanged: false,
        projects: [],
        projects_error: '',
      },
    };
    let bibCalls = 0;
    const bibRender = renderPage(<BibliographyPage />, bibPage, '/bibliography/book-1', () => {
      bibCalls += 1;
      if (bibCalls === 1 || bibCalls === 2) {
        return Response.json({ error: 'Temporary interruption.' }, { status: 500 });
      }
      return Response.json({ ...bibPage, data: { ...bibPage.data, saved: true } });
    });
    fireEvent.change(screen.getByRole('textbox', { name: 'What source details did you verify?' }), {
      target: { value: 'Copyright page.' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Save citation details' }));
    await waitFor(() => expect(bibRender.requests).toHaveLength(1));
    await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent(/Temporary/i));
    const firstBibKey = String(bibRender.requests[0].fields.request_id || '');
    expect(firstBibKey).toMatch(/^bib_[A-Za-z0-9_.:-]+$/);

    // Unchanged retry reuses firstBibKey.
    fireEvent.click(screen.getByRole('button', { name: 'Save citation details' }));
    await waitFor(() => expect(bibRender.requests).toHaveLength(2));
    expect(bibRender.requests[1].fields.request_id).toBe(firstBibKey);

    // Editing evidence after failure generates a fresh request_id.
    fireEvent.change(screen.getByRole('textbox', { name: 'What source details did you verify?' }), {
      target: { value: 'Updated copyright page.' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Save citation details' }));
    await waitFor(() => expect(bibRender.requests).toHaveLength(3));
    const editedBibKey = String(bibRender.requests[2].fields.request_id || '');
    expect(editedBibKey).toMatch(/^bib_[A-Za-z0-9_.:-]+$/);
    expect(editedBibKey).not.toBe(firstBibKey);

    await waitFor(() => expect(screen.getByText(/Citation details saved/i)).toBeInTheDocument());
    fireEvent.click(screen.getByRole('button', { name: 'Save citation details' }));
    await waitFor(() => expect(bibRender.requests).toHaveLength(4));
    const rotatedBibKey = String(bibRender.requests[3].fields.request_id || '');
    expect(rotatedBibKey).toMatch(/^bib_[A-Za-z0-9_.:-]+$/);
    expect(rotatedBibKey).not.toBe(editedBibKey);
  });
});

it('status page distinguishes skipped local-only sources from eligible unindexed and unreviewed books', () => {
  const page: UiPage = {
    page: 'status',
    title: 'Library status',
    nav: 'status',
    data: {
      synced: false,
      error: '',
      status: {
        books: 3,
        ready_files: 3,
        sections: 6,
        passages: 12,
        semantic: {
          state: 'pending_update',
          coverage_books: 1,
          total_books: 3,
          eligible_books: 2,
          eligible_unindexed_books: 1,
          local_only_books: 1,
          local_only_skipped_books: 1,
        },
        ai_permissions: {
          total_books: 3,
          local_only_books: 1,
          external_allowed_books: 2,
        },
        ai_review: {
          total_books: 3,
          eligible_books: 2,
          ai_reviewed_books: 1,
          eligible_unreviewed_books: 1,
          local_only_skipped_books: 1,
        },
      },
    },
  };
  renderPage(<StatusPage />, page, '/status');
  expect(
    screen.getByText(
      /1 eligible book is not yet semantically indexed; 1 local-only source is skipped/i,
    ),
  ).toBeVisible();
  expect(
    screen.getByText(
      /1 eligible book has not been AI-reviewed; 1 local-only source is skipped by external AI review/i,
    ),
  ).toBeVisible();
  expect(screen.getByRole('heading', { name: 'AI processing permissions' })).toBeVisible();
});

it('status page reports mixed provider and on-device local coverage per source', () => {
  const page: UiPage = {
    page: 'status',
    title: 'Library status',
    nav: 'status',
    data: {
      synced: false,
      error: '',
      status: {
        books: 3,
        ready_files: 3,
        sections: 6,
        passages: 12,
        semantic: {
          state: 'ready',
          engine: 'openai',
          coverage_books: 1,
          total_books: 3,
          eligible_books: 2,
          eligible_unindexed_books: 1,
          local_only_books: 1,
          local_only_skipped_books: 1,
          provider_covered_books: 1,
          local_covered_books: 1,
          local_only_covered_books: 1,
          local_only_uncovered_books: 0,
          restricted_local: {
            enabled: true,
            active: true,
            candidate_id: 'qwen3-embedding-0.6b',
            engine: 'local:qwen3-embedding-0.6b',
            state: 'ready',
          },
          sources: [
            {
              work_id: 'w1',
              title: 'Open Book',
              ai_permission: 'external_allowed',
              engine: 'openai',
              target_engine: 'openai',
            },
            {
              work_id: 'w2',
              title: 'Queued Open Book',
              ai_permission: 'external_allowed',
              engine: 'pending',
              target_engine: 'openai',
            },
            {
              work_id: 'w3',
              title: 'Licensed Book',
              ai_permission: 'local_only',
              engine: 'local:qwen3-embedding-0.6b',
              target_engine: 'local:qwen3-embedding-0.6b',
            },
          ],
        },
        ai_permissions: {
          total_books: 3,
          local_only_books: 1,
          external_allowed_books: 2,
        },
      },
    },
  };
  renderPage(<StatusPage />, page, '/status');
  expect(
    screen.getByText(
      /1 covered by external provider · 1 covered on-device \(1 local-only source via local:qwen3-embedding-0\.6b; 1 eligible book is not yet semantically indexed\)/i,
    ),
  ).toBeVisible();
  expect(screen.getByText('Per-source semantic coverage (3)')).toBeVisible();
  expect(
    screen.getByText(/On-device local \(local:qwen3-embedding-0\.6b\) · Local only/i),
  ).toBeInTheDocument();
  expect(screen.getByText(/Pending \(openai\)/i)).toBeInTheDocument();
});

it('status page surfaces on-device local index repair warning when restricted_local is in error state', () => {
  const page: UiPage = {
    page: 'status',
    title: 'Library status',
    nav: 'status',
    data: {
      synced: false,
      error: '',
      status: {
        books: 2,
        ready_files: 2,
        sections: 4,
        passages: 8,
        semantic: {
          state: 'ready',
          engine: 'openai',
          coverage_books: 1,
          total_books: 2,
          eligible_books: 1,
          eligible_unindexed_books: 0,
          local_only_books: 1,
          local_only_skipped_books: 1,
          provider_covered_books: 1,
          local_covered_books: 0,
          local_only_covered_books: 0,
          local_only_uncovered_books: 1,
          restricted_local: {
            enabled: true,
            active: true,
            candidate_id: 'qwen3-embedding-0.6b',
            engine: 'local:qwen3-embedding-0.6b',
            state: 'error',
            error: 'Corrupt manifest',
          },
          sources: [],
        },
        ai_permissions: {
          total_books: 2,
          local_only_books: 1,
          external_allowed_books: 1,
        },
      },
    },
  };
  renderPage(<StatusPage />, page, '/status');
  expect(screen.getByText(/on-device local index needs repair/i)).toBeVisible();
});

it('status page attributes local-only coverage to primary local default when restricted_local is superseded', () => {
  const page: UiPage = {
    page: 'status',
    title: 'Library status',
    nav: 'status',
    data: {
      synced: false,
      error: '',
      status: {
        books: 4,
        ready_files: 4,
        sections: 8,
        passages: 16,
        semantic: {
          state: 'ready',
          engine: 'local:qwen3-embedding-0.6b',
          coverage_books: 4,
          total_books: 4,
          eligible_books: 4,
          eligible_unindexed_books: 0,
          local_only_books: 2,
          local_only_skipped_books: 0,
          provider_covered_books: 0,
          local_covered_books: 4,
          local_only_covered_books: 2,
          local_only_uncovered_books: 0,
          restricted_local: {
            enabled: true,
            active: false,
            candidate_id: 'arctic-embed-l-v2',
            engine: 'local:arctic-embed-l-v2',
            state: 'superseded_by_local_default',
          },
          sources: [],
        },
        ai_permissions: {
          total_books: 4,
          local_only_books: 2,
          external_allowed_books: 2,
        },
      },
    },
  };
  renderPage(<StatusPage />, page, '/status');
  const summary = screen.getByText(/2 local-only sources via local:qwen3-embedding-0\.6b/i);
  expect(summary).toBeVisible();
  expect(summary.textContent).not.toMatch(/arctic-embed-l-v2/i);
  expect(screen.queryByText(/via local:arctic-embed-l-v2/i)).toBeNull();
});

it('status page surfaces explicit repair notice when primary local engine is in error state', () => {
  const page: UiPage = {
    page: 'status',
    title: 'Library status',
    nav: 'status',
    data: {
      synced: false,
      error: '',
      status: {
        books: 2,
        ready_files: 2,
        sections: 4,
        passages: 8,
        semantic: {
          state: 'error',
          engine: 'local:qwen3-embedding-0.6b',
          coverage_books: 0,
          total_books: 2,
          eligible_books: 2,
          eligible_unindexed_books: 2,
          local_only_books: 1,
          local_only_skipped_books: 0,
          provider_covered_books: 0,
          local_covered_books: 0,
          local_only_covered_books: 0,
          local_only_uncovered_books: 1,
          restricted_local: { enabled: false, active: false, state: 'disabled' },
          sources: [],
        },
        ai_permissions: {
          total_books: 2,
          local_only_books: 1,
          external_allowed_books: 1,
        },
      },
    },
  };
  renderPage(<StatusPage />, page, '/status');
  expect(
    screen.getByText(
      /Semantic index \(local:qwen3-embedding-0\.6b\) is unreadable or needs repair/i,
    ),
  ).toBeVisible();
  expect(screen.queryByText(/skipped from external semantic indexing/i)).toBeNull();
});

it('intake AI permission panel preserves query params and renders a single clearable alert on error', async () => {
  const baseData = {
    job: {
      id: 'intake-2',
      display_title: 'A filtered book',
      version: 2,
      status_label: 'Finished',
      text_label: 'Ready',
      semantic_label: 'Skipped (local-only source)',
    },
    ai_permission: {
      permission: 'local_only',
      permission_label: 'Local only',
      is_local_only: true,
      origin: 'institutional_license',
      origin_label: 'Institutional or library license',
      reason: 'Licensed library e-resource.',
      recorded: true,
      version: 1,
    },
    counts: { reviewed: 0, total: 1, skipped_local_only: 1 },
    change_page: { total: 0, offset: 5, items: [] },
    target_page: { total: 1, offset: 15, items: [] },
    can_undo: false,
    can_pause: false,
    can_request_review: false,
    can_resume: false,
    work: 'work_9',
    work_targets: [],
    skipped: [],
    duplicate_links: [],
    discrepancies: [],
    view: 'attention',
    refresh_url: '/intake/intake-2?view=attention&offset=15&changes_offset=5&work=work_9',
    message: '',
    error: '',
    permission_message: '',
    permission_error: '',
    refresh_failed: false,
  };
  const page = {
    page: 'intake_detail',
    title: 'Intake',
    nav: 'intake',
    data: baseData,
  } as UiPage;
  const { requests } = renderPage(
    <IntakeDetailPage />,
    page,
    '/intake/intake-2?view=attention&offset=15&changes_offset=5&work=work_9',
    () =>
      Response.json(
        {
          page: 'intake_detail',
          title: 'Intake',
          nav: 'intake',
          data: {
            ...baseData,
            error: '',
            permission_error: 'AI processing permission changed while this view was open.',
          },
        } satisfies UiPage,
        { status: 409 },
      ),
  );

  fireEvent.click(screen.getByRole('button', { name: 'Change AI processing permission' }));
  fireEvent.click(screen.getByRole('button', { name: 'Save AI processing permission' }));

  await waitFor(() => expect(requests).toHaveLength(1));
  expect(requests[0].path).toBe('/api/ui/intake/intake-2/ai-permission');
  expect(requests[0].fields).toMatchObject({
    offset: '15',
    changes_offset: '5',
    work: 'work_9',
    view: 'attention',
  });

  // Exactly one role="alert" displays the error (never duplicated in PageMessages).
  await waitFor(() => {
    const nonEmptyAlerts = screen
      .getAllByRole('alert')
      .filter((el) => (el.textContent ?? '').trim().length > 0);
    expect(nonEmptyAlerts).toHaveLength(1);
    expect(nonEmptyAlerts[0]).toHaveTextContent(/changed while this view was open/i);
  });

  // Canceling clears the error completely with no stuck PageMessages alert.
  fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
  const remainingAlerts = screen
    .getAllByRole('alert')
    .filter((el) => (el.textContent ?? '').trim().length > 0);
  expect(remainingAlerts).toHaveLength(0);
});

it('intake detail reports on-device OCR timing, low-confidence counts, and limits honestly', () => {
  const page = {
    page: 'intake_detail',
    title: 'Book intake',
    nav: 'intake',
    data: {
      job: {
        id: 'intake-ocr-1',
        display_title: 'Scanned Orchard Study',
        version: 1,
        status_label: 'Needs your attention',
        text_label: 'Some text is available',
        semantic_label: 'Skipped (local-only source)',
        review_label: 'Skipped (local-only source)',
        ocr_coverage: {
          files_with_ocr: 1,
          files_needing_ocr: 1,
          pages_recognized: 3,
          pages_needing_ocr: 2,
          low_confidence_pages: 1,
          low_confidence_blocks: 2,
          ocr_blocks: 7,
          ocr_duration_ms: 1420,
          ocr_duration_seconds: 1.42,
          cached_files: 0,
          engines: ['macos_vision'],
          local_only: true,
          limits: {
            max_pages: 200,
            page_timeout_s: 20,
            total_timeout_s: 300,
            low_confidence_threshold: 0.75,
          },
          limits_hit: ['max_pages'],
        },
        ocr_report: [
          {
            path: '/synthetic/ScannedOrchard.pdf',
            status: 'partial',
            pages_recognized_by_ocr: 3,
            pages_needing_ocr: 2,
            ocr_duration_seconds: 1.42,
            recognition_level_used: 'accurate',
            low_confidence_block_count: 2,
            message: 'Recognized 3 scanned page(s) on-device; 2 page(s) exceeded limit.',
          },
        ],
      },
      ai_permission: {
        permission: 'local_only',
        permission_label: 'Local only',
        is_local_only: true,
        origin: 'institutional_license',
        origin_label: 'Institutional or library license',
        reason: 'SMU Libraries interlibrary scan.',
        recorded: true,
        version: 1,
      },
      counts: { reviewed: 0, total: 1, skipped_local_only: 1 },
      change_page: { total: 0, offset: 0, items: [] },
      target_page: { total: 1, offset: 0, items: [] },
      can_undo: false,
      can_pause: false,
      can_request_review: false,
      can_resume: true,
      work: '',
      work_targets: [],
      skipped: [],
      duplicate_links: [],
      discrepancies: [],
      view: 'all',
      refresh_url: '/intake/intake-ocr-1',
      refresh_failed: false,
      message: '',
      error: '',
      permission_message: '',
      permission_error: '',
    },
  } as UiPage;
  renderPage(<IntakeDetailPage />, page, '/intake/intake-ocr-1');
  expect(
    screen.getByRole('heading', { name: 'On-device PDF text recognition (OCR)' }),
  ).toBeVisible();
  expect(screen.getByText(/macOS Vision \(on-device, never cloud\)/)).toBeVisible();
  expect(screen.getByText(/3 recognized · 2 still needing OCR/)).toBeVisible();
  expect(screen.getByText(/1\.42s \(1420 ms\)/)).toBeVisible();
  expect(screen.getByText(/2 flagged blocks across 1 page \(< 75% confidence\)/)).toBeVisible();
  expect(screen.getByText(/Limits reached: Max pages\./)).toBeVisible();
});

it('shows unavailable engine label when macOS Vision lacks CLT and surfaces folio-only low confidence on intake list', () => {
  const unavailableDetail = {
    page: 'intake_detail',
    title: 'Intake',
    nav: 'intake',
    data: {
      job: {
        id: 'intake-ocr-unavail',
        display_title: 'Unrecognized Scan',
        status: 'needs_attention',
        status_label: 'Needs your attention',
        reason: 'macOS Command Line Tools missing.',
        readiness: {
          text: 'needs_ocr',
          semantic: 'unavailable',
          metadata_review: 'unavailable',
        },
        ocr_coverage: {
          pages_recognized: 0,
          pages_needing_ocr: 3,
          low_confidence_pages: 0,
          low_confidence_blocks: 0,
          ocr_duration_ms: 0,
          ocr_duration_seconds: 0,
          cached_files: 0,
          engines: ['macos_vision'],
          local_only: true,
          limits: { max_pages: 200, page_timeout_s: 20, total_timeout_s: 300 },
          limits_hit: ['platform_unavailable'],
        },
        ocr_report: [],
      },
      ai_permission: {
        permission: 'local_only',
        permission_label: 'Local only',
        is_local_only: true,
        origin: 'user_choice',
        origin_label: 'Your choice',
        reason: 'Synthetic fixture.',
        recorded: true,
        version: 1,
      },
      counts: { reviewed: 0, total: 1 },
      change_page: { total: 0, offset: 0, items: [] },
      target_page: { total: 1, offset: 0, items: [] },
      can_undo: false,
      can_pause: false,
      can_request_review: false,
      can_resume: true,
      work: '',
      work_targets: [],
      skipped: [],
      duplicate_links: [],
      discrepancies: [],
      view: 'all',
      refresh_url: '/intake/intake-ocr-unavail',
      refresh_failed: false,
      message: '',
      error: '',
      permission_message: '',
      permission_error: '',
    },
  } as UiPage;
  const { unmount } = renderPage(
    <IntakeDetailPage />,
    unavailableDetail,
    '/intake/intake-ocr-unavail',
  );
  expect(screen.getByText(/Unavailable on this platform \(no cloud fallback\)/)).toBeVisible();
  expect(screen.queryByText(/macOS Vision \(on-device, never cloud\)/)).toBeNull();
  unmount();

  const folioListPage = {
    page: 'intake_list',
    title: 'Intake',
    nav: 'intake',
    data: {
      listing: {
        total: 1,
        offset: 0,
        limit: 50,
        has_more: false,
        items: [
          {
            id: 'intake-folio-1',
            url: '/intake/intake-folio-1',
            display_title: 'Folio Scan',
            status: 'complete',
            status_label: 'Ready',
            reason: '',
            readiness: {
              text: 'ready',
              semantic: 'not_requested',
              metadata_review: 'not_requested',
            },
            ocr_coverage: {
              pages_recognized: 2,
              pages_needing_ocr: 0,
              low_confidence_blocks: 0,
              low_confidence_pages: 1,
              ocr_duration_seconds: 0.45,
            },
            counts: { reviewed: 0, total: 1 },
          },
        ],
      },
      next_url: null,
      previous_url: null,
    },
  } as UiPage;
  renderPage(<IntakeListPage />, folioListPage, '/intake');
  expect(screen.getByText(/low-confidence printed folio on 1 page flagged/)).toBeVisible();
});

it('displays combined low-confidence text blocks and printed folios across detail panel, per-file details, and intake list', () => {
  const combinedDetail = {
    page: 'intake_detail',
    title: 'Intake',
    nav: 'intake',
    data: {
      job: {
        id: 'intake-ocr-combo',
        display_title: 'Combined Confidence Scan',
        status: 'complete',
        status_label: 'Ready',
        reason: '',
        readiness: {
          text: 'ready',
          semantic: 'skipped_local_only',
          metadata_review: 'skipped_local_only',
        },
        ocr_coverage: {
          pages_recognized: 2,
          pages_needing_ocr: 0,
          low_confidence_pages: 2,
          low_confidence_folio_pages: 1,
          low_confidence_blocks: 1,
          ocr_duration_ms: 820,
          ocr_duration_seconds: 0.82,
          cached_files: 0,
          engines: ['macos_vision'],
          local_only: true,
          limits: {
            max_pages: 200,
            page_timeout_s: 20,
            total_timeout_s: 300,
            low_confidence_threshold: 0.75,
          },
          limits_hit: [],
        },
        ocr_report: [
          {
            path: '/synthetic/CombinedScan.pdf',
            status: 'ocr',
            pages_recognized_by_ocr: 2,
            pages_needing_ocr: 0,
            ocr_duration_seconds: 0.82,
            recognition_level_used: 'accurate',
            low_confidence_block_count: 1,
            low_confidence_folio_page_count: 1,
            message:
              'Recognized 2 scanned pages on-device in 0.82s (1 low-confidence block and 1 low-confidence printed folio flagged).',
          },
        ],
      },
      ai_permission: {
        permission: 'local_only',
        permission_label: 'Local only',
        is_local_only: true,
        origin: 'user_choice',
        origin_label: 'Your choice',
        reason: 'Synthetic fixture.',
        recorded: true,
        version: 1,
      },
      counts: { reviewed: 0, total: 1, skipped_local_only: 1 },
      change_page: { total: 0, offset: 0, items: [] },
      target_page: { total: 1, offset: 0, items: [] },
      can_undo: false,
      can_pause: false,
      can_request_review: false,
      can_resume: false,
      work: '',
      work_targets: [],
      skipped: [],
      duplicate_links: [],
      discrepancies: [],
      view: 'all',
      refresh_url: '/intake/intake-ocr-combo',
      refresh_failed: false,
      message: '',
      error: '',
      permission_message: '',
      permission_error: '',
    },
  } as UiPage;
  const { unmount } = renderPage(<IntakeDetailPage />, combinedDetail, '/intake/intake-ocr-combo');
  expect(
    screen.getByText(
      /1 flagged block and 1 low-confidence printed folio across 2 pages \(< 75% confidence\)/,
    ),
  ).toBeVisible();
  fireEvent.click(screen.getByText(/Per-file OCR details \(1\)/));
  expect(
    screen.getByText(/1 low-confidence block · 1 low-confidence printed folio\./),
  ).toBeVisible();
  unmount();

  const combinedList = {
    page: 'intake_list',
    title: 'Intake',
    nav: 'intake',
    data: {
      listing: {
        total: 1,
        offset: 0,
        limit: 50,
        has_more: false,
        items: [
          {
            id: 'intake-ocr-combo',
            url: '/intake/intake-ocr-combo',
            display_title: 'Combined Confidence Scan',
            status: 'complete',
            status_label: 'Ready',
            reason: '',
            readiness: {
              text: 'ready',
              semantic: 'skipped_local_only',
              metadata_review: 'skipped_local_only',
            },
            ocr_coverage: {
              pages_recognized: 2,
              pages_needing_ocr: 0,
              low_confidence_blocks: 1,
              low_confidence_folio_pages: 1,
              low_confidence_pages: 2,
              ocr_duration_seconds: 0.82,
            },
            counts: { reviewed: 0, total: 1, skipped_local_only: 1 },
          },
        ],
      },
      next_url: null,
      previous_url: null,
    },
  } as UiPage;
  renderPage(<IntakeListPage />, combinedList, '/intake');
  expect(
    screen.getByText(/1 low-confidence block and 1 low-confidence printed folio flagged/),
  ).toBeVisible();
});
