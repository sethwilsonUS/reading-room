import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { pageKey } from '../api';
import {
  BookPage,
  CitationPage,
  PassagePage,
  SelectionPage,
  SelectionResolvePage,
  UnitPage,
  citationMarkup,
} from './ReadingPages';

function view(
  path: string,
  page: string,
  data: Record<string, unknown>,
  component: React.ReactNode,
) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, staleTime: Infinity }, mutations: { retry: false } },
  });
  client.setQueryData(pageKey(path), { page, title: 'Test source', nav: 'books', data });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[path]}>{component}</MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  sessionStorage.clear();
  if (!globalThis.CSS?.escape)
    vi.stubGlobal('CSS', {
      ...globalThis.CSS,
      escape: (value: string) => value.replaceAll(':', '\\:'),
    });
});

describe('citation formatting trust boundary', () => {
  it('keeps emphasis while rejecting attributes, links, scripts and external resources', () => {
    const { container } = render(
      <div>
        {citationMarkup(
          'A &amp; B, <em>Book &lt;One&gt;</em>. <img src="https://example.invalid/pixel"><script>alert(1)</script><a href="javascript:bad()">Words</a>',
        )}
      </div>,
    );
    expect(container.querySelector('em')).toHaveTextContent('Book <One>');
    expect(container.querySelector('img, script, a')).toBeNull();
    expect(container).toHaveTextContent('A & B, Book <One>. Words');
    expect(container).not.toHaveTextContent('alert(1)');
  });

  it('decodes source punctuation without interpreting it as markup', () => {
    render(<div>{citationMarkup('&#x1F600; &#39;quoted&#39; &lt;em&gt;literal&lt;/em&gt;')}</div>);
    expect(screen.getByText("😀 'quoted' <em>literal</em>")).toBeVisible();
  });
});

describe('reading page behavior carried forward from server-rendered markup', () => {
  const work = {
    id: 'w1',
    title: 'An anthology',
    author: 'Volume editor',
    files: [],
    profile: {},
    sections: [],
  };
  const nodes = [
    {
      id: 'day',
      title: 'Proper 17',
      depth: 1,
      children: [
        {
          id: 'reading',
          title: 'Jeremiah 15:15–21',
          depth: 2,
          children: [
            {
              id: 'essay',
              title: 'Theological Perspective',
              depth: 3,
              unit_id: 'u1',
              attribution: 'B. Writer',
              attribution_verified: true,
              children: [],
            },
          ],
        },
      ],
    },
  ];

  it('renders nested disclosures with verified credits and remembers expansion', async () => {
    const user = userEvent.setup();
    const { container } = view(
      '/books/w1',
      'book',
      { work, outline: { nodes, offset: 0, next_offset: null, previous_offset: null } },
      <BookPage />,
    );
    const top = screen.getByRole('button', { name: 'Proper 17' });
    const child = screen.getByRole('button', { name: 'Jeremiah 15:15–21' });
    expect(top).toHaveAttribute('aria-expanded', 'true');
    expect(child).toHaveAttribute('aria-expanded', 'false');
    expect(screen.queryByRole('link', { name: 'Theological Perspective' })).toBeNull();
    await user.click(child);
    expect(screen.getByRole('link', { name: 'Theological Perspective' })).toHaveAttribute(
      'href',
      '/units/u1',
    );
    expect(screen.getByText('B. Writer')).toBeVisible();
    expect(screen.getByRole('heading', { level: 5 })).toHaveTextContent('Theological Perspective');
    for (const button of container.querySelectorAll('[aria-controls]'))
      expect(document.getElementById(button.getAttribute('aria-controls')!)).not.toBeNull();
    const ids = Array.from(container.querySelectorAll('[id]'), (element) => element.id);
    expect(new Set(ids).size).toBe(ids.length);
    expect(container.querySelector('[role="tree"]')).toBeNull();
    expect(
      JSON.parse(sessionStorage.getItem('reading-room:outline:w1:0')!).open['outline-reading'],
    ).toBe(true);
  });

  it('restores the link focus and expanded outline on return from a unit', () => {
    sessionStorage.setItem(
      'reading-room:outline:w1:0',
      JSON.stringify({
        open: { 'outline-day': true, 'outline-reading': true },
        returning: true,
        focus: 'essay',
      }),
    );
    view('/books/w1', 'book', { work, outline: { nodes, offset: 0 } }, <BookPage />);
    expect(screen.getByRole('link', { name: 'Theological Perspective' })).toHaveFocus();
    expect(JSON.parse(sessionStorage.getItem('reading-room:outline:w1:0')!).returning).toBe(false);
  });

  it('groups structural findings with bounded examples and treats source labels as text', () => {
    const issues: unknown[] = Array.from({ length: 415 }, (_, i) => ({
      code: 'navigation',
      message: 'Navigation target needs review.',
      label: i === 0 ? '<script>source label</script>' : `Source heading ${i}`,
    }));
    issues.push(
      ...Array.from({ length: 312 }, () => ({
        code: 'ancestry',
        message: 'Parent heading is unresolved.',
      })),
      'An unclassified boundary.',
      'An unclassified boundary.',
      { code: 'different_evidence', message: 'Navigation target needs review.' },
    );
    const { container } = view(
      '/books/w1',
      'book',
      { work, outline: { nodes: [], offset: 0, report: { status: 'needs_review', issues } } },
      <BookPage />,
    );
    const groups = container.querySelector('.structural-issues')!;
    expect(groups.children).toHaveLength(4);
    expect(groups).toHaveTextContent('(415 occurrences)');
    expect(groups).toHaveTextContent('(312 occurrences)');
    expect(groups).toHaveTextContent('(2 occurrences)');
    expect(groups).toHaveTextContent('Source heading 2');
    expect(groups).not.toHaveTextContent('Source heading 3');
    expect(groups).toHaveTextContent('and others');
    expect(groups).toHaveTextContent('<script>source label</script>');
    expect(groups.querySelector('script')).toBeNull();
  });

  it('retains selected source words without offering citation or use actions after a source change', () => {
    const { container } = view(
      '/selections/s1?action=record',
      'selection',
      {
        action: 'record',
        selection: {
          id: 's1',
          unit_id: 'u1',
          work_id: 'w1',
          title: 'A quotation',
          quotation: '🌿 luminous',
          available: false,
          error: 'The source changed.',
        },
      },
      <SelectionPage />,
    );
    expect(screen.getByText('🌿 luminous')).toBeVisible();
    expect(screen.getByText(/The source changed/)).toBeVisible();
    expect(screen.queryByRole('link', { name: /Confirm selection/ })).toBeNull();
    expect(container.querySelector('form')).toBeNull();
  });

  it('renders unit scope separately from exact selection controls and preserves source note navigation', () => {
    const { container } = view(
      '/units/u1',
      'unit',
      {
        reading: {
          unit: { id: 'u1', title: 'An essay', attribution: 'B. Writer' },
          work,
          blocks: [
            {
              id: 'b1',
              text: 'A 🌿 luminous thought.',
              kind: 'paragraph',
              role: 'body',
              note_links: [{ target_block_id: 'n1', label: '1' }],
            },
            { id: 'n1', text: 'A source note.', kind: 'note', role: 'note', backlinks: ['b1'] },
          ],
        },
      },
      <UnitPage />,
    );
    expect(screen.getAllByRole('heading', { level: 1 })).toHaveLength(1);
    expect(screen.getByRole('link', { name: 'Source note 1' })).toHaveAttribute(
      'href',
      '/units/u1?anchor=n1#n1',
    );
    expect(screen.getByRole('link', { name: 'Return to reference' })).toHaveAttribute(
      'href',
      '/units/u1?anchor=b1#b1',
    );
    expect(screen.getByRole('button', { name: 'Cite selected text' })).toBeDisabled();
    expect(container.querySelector('form[action="/selections"] input[name="scope"]')).toBeNull();
    expect(container.querySelector('#research-record input[name="scope"]')).toHaveValue('unit');
  });

  it('provides labeled readonly citation formats, rich emphasis, locator controls and all export formats', () => {
    const citation = {
      full_note: 'Jane Doe, A Book, 42.',
      short_note: 'Doe, Book, 42.',
      bibliography: 'Doe, Jane. A Book.',
      html: { full_note: 'Jane Doe, <i>A Book</i>, 42.' },
      needs_review: false,
      warnings: [],
      contribution_target_id: 'section1',
    };
    const { container } = view(
      '/cite/p1',
      'citation',
      {
        passage: { id: 'p1', work_id: 'w1', title: 'A Book' },
        citation,
        locator: { type: 'page', value: '42', verified: true, evidence: 'Printed page.' },
      },
      <CitationPage />,
    );
    for (const [label, value] of [
      ['Full footnote or endnote', citation.full_note],
      ['Shortened note', citation.short_note],
      ['Bibliography entry', citation.bibliography],
    ]) {
      const control = screen.getByRole('textbox', { name: `${label} — selectable text` });
      expect(control).toHaveAttribute('readonly');
      expect(control).toHaveValue(value);
      expect(screen.getByRole('button', { name: `Copy ${label.toLowerCase()}` })).toHaveAttribute(
        'type',
        'button',
      );
    }
    expect(container.querySelector('.citation-preview i')).toHaveTextContent('A Book');
    expect(
      screen.getByRole('checkbox', { name: 'I checked this locator against the source.' }),
    ).toBeChecked();
    expect(
      within(screen.getByRole('combobox', { name: 'Export this citation' }))
        .getAllByRole('option')
        .map((option) => option.getAttribute('value')),
    ).toEqual(['txt', 'md', 'json', 'csl']);
    expect(screen.getByRole('button', { name: 'Download CSL-JSON for Zotero' })).toBeEnabled();
    expect(screen.getByRole('button', { name: 'Send to Zotero' })).toBeEnabled();
    for (const control of container.querySelectorAll('input:not([type="hidden"]),textarea,select'))
      expect(control).toHaveAccessibleName();
    expect(container.querySelector('[tabindex="1"]')).toBeNull();
  });

  it('reuses the same request_id across unchanged failed research-note retries and rotates after edits or success', async () => {
    const sent: Array<Record<string, unknown>> = [];
    let postCount = 0;
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = typeof input === 'string' ? input : input.toString();
      if (url === '/api/ui/bootstrap') {
        return Response.json({ csrf: 'tok-123' });
      }
      if (url === '/api/ui/usage/target' && init?.method === 'POST') {
        const parsed = JSON.parse(String(init.body || '{}')) as {
          fields?: Record<string, unknown>;
        };
        sent.push(parsed.fields ?? {});
        postCount += 1;
        if (postCount === 1 || postCount === 2) {
          return Response.json({ error: 'Simulated write interruption.' }, { status: 500 });
        }
        return Response.json({
          page: 'unit',
          title: 'Test source',
          nav: 'books',
          data: {
            saved: true,
            reading: {
              unit: { id: 'u1', title: 'An essay', attribution: 'B. Writer' },
              work,
              blocks: [{ id: 'b1', text: 'Synthetic text.', kind: 'paragraph', role: 'body' }],
            },
          },
        });
      }
      return Response.json({
        page: 'unit',
        title: 'Test source',
        nav: 'books',
        data: {
          reading: {
            unit: { id: 'u1', title: 'An essay', attribution: 'B. Writer' },
            work,
            blocks: [{ id: 'b1', text: 'Synthetic text.', kind: 'paragraph', role: 'body' }],
          },
        },
      });
    });

    try {
      view(
        '/units/u1',
        'unit',
        {
          reading: {
            unit: { id: 'u1', title: 'An essay', attribution: 'B. Writer' },
            work,
            blocks: [{ id: 'b1', text: 'Synthetic text.', kind: 'paragraph', role: 'body' }],
          },
        },
        <UnitPage />,
      );
      const saveButton = screen.getByRole('button', { name: 'Save research note' });
      fireEvent.click(saveButton);
      await waitFor(() => expect(sent).toHaveLength(1));
      await waitFor(() =>
        expect(screen.getByText(/Simulated write interruption/i)).toBeInTheDocument(),
      );
      const firstKey = String(sent[0].request_id || '');
      expect(firstKey).toMatch(/^use_[A-Za-z0-9_.:-]+$/);

      // Retrying unchanged after a failed POST sends the exact same request_id.
      fireEvent.click(saveButton);
      await waitFor(() => expect(sent).toHaveLength(2));
      expect(sent[1].request_id).toBe(firstKey);

      // Editing the research note after failure generates a fresh request_id instead of colliding.
      fireEvent.change(screen.getByLabelText(/Your note/i), {
        target: { value: 'Edited follow-up research note.' },
      });
      fireEvent.click(saveButton);
      await waitFor(() => expect(sent).toHaveLength(3));
      const editedKey = String(sent[2].request_id || '');
      expect(editedKey).toMatch(/^use_[A-Za-z0-9_.:-]+$/);
      expect(editedKey).not.toBe(firstKey);

      // Saving again after a successful save rotates to a fresh request_id.
      await waitFor(() =>
        expect(screen.getByText(/Your research note was saved/i)).toBeInTheDocument(),
      );
      fireEvent.click(saveButton);
      await waitFor(() => expect(sent).toHaveLength(4));
      const rotatedKey = String(sent[3].request_id || '');
      expect(rotatedKey).toMatch(/^use_[A-Za-z0-9_.:-]+$/);
      expect(rotatedKey).not.toBe(editedKey);
    } finally {
      fetchMock.mockRestore();
    }
  });

  it('deduplicates in-flight double-clicks and failed retries with request_id on citation preview and rotates on edits or after success', async () => {
    const sent: Array<Record<string, unknown>> = [];
    let postCount = 0;
    const firstPostGate: { release: (() => void) | null } = { release: null };
    const citation = {
      full_note: 'Jane Doe, A Book, 42.',
      short_note: 'Doe, Book, 42.',
      bibliography: 'Doe, Jane. A Book.',
      html: { full_note: 'Jane Doe, <i>A Book</i>, 42.' },
      needs_review: false,
      warnings: [],
    };
    const baseData = {
      passage: { id: 'p1', work_id: 'w1', title: 'A Book' },
      citation,
      locator: { type: 'page', value: '42', verified: true, evidence: 'Printed p. 42.' },
      projects: [{ id: 'proj_1', title: 'Sermon', work_record_enabled: true }],
    };
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = typeof input === 'string' ? input : input.toString();
      if (url === '/api/ui/bootstrap') {
        return Response.json({ csrf: 'tok-prev' });
      }
      if (url === '/api/ui/cite/p1/preview' && init?.method === 'POST') {
        const parsed = JSON.parse(String(init.body || '{}')) as {
          fields?: Record<string, unknown>;
        };
        sent.push(parsed.fields ?? {});
        postCount += 1;
        if (postCount === 1) {
          await new Promise<void>((resolve) => {
            firstPostGate.release = resolve;
          });
          return Response.json({ error: 'Simulated lost preview response.' }, { status: 500 });
        }
        if (postCount === 2) {
          return Response.json({ error: 'Simulated lost preview response.' }, { status: 500 });
        }
        return Response.json({
          page: 'citation',
          title: 'Cite this passage',
          nav: 'books',
          data: {
            ...baseData,
            message: `Recorded verification (entry #${postCount}).`,
          },
        });
      }
      return Response.json({
        page: 'citation',
        title: 'Cite this passage',
        nav: 'books',
        data: baseData,
      });
    });

    try {
      view('/cite/p1?project=proj_1', 'citation', baseData, <CitationPage />);
      const previewButton = screen.getByRole('button', { name: 'Preview this location' });

      // Double-click while the first request is in flight sends only ONE request.
      fireEvent.click(previewButton);
      await waitFor(() => expect(sent).toHaveLength(1));
      fireEvent.click(previewButton);
      expect(sent).toHaveLength(1);

      firstPostGate.release?.();
      await waitFor(() =>
        expect(screen.getByText(/Simulated lost preview response/i)).toBeInTheDocument(),
      );
      const firstKey = String(sent[0].request_id || '');
      expect(firstKey).toMatch(/^citeprev_[A-Za-z0-9_.:-]+$/);

      // Unchanged retry after a failed/lost response reuses the exact same request_id.
      fireEvent.click(previewButton);
      await waitFor(() => expect(sent).toHaveLength(2));
      expect(sent[1].request_id).toBe(firstKey);
      await waitFor(() =>
        expect(screen.getByText(/Simulated lost preview response/i)).toBeInTheDocument(),
      );

      // Editing locator input rotates to a fresh request_id.
      fireEvent.change(screen.getByLabelText(/Citation location/i), {
        target: { value: '43' },
      });
      fireEvent.click(previewButton);
      await waitFor(() => expect(sent).toHaveLength(3));
      const editedKey = String(sent[2].request_id || '');
      expect(editedKey).toMatch(/^citeprev_[A-Za-z0-9_.:-]+$/);
      expect(editedKey).not.toBe(firstKey);
      await waitFor(() =>
        expect(screen.getByText(/Recorded verification \(entry #3\)/i)).toBeInTheDocument(),
      );

      // A new intentional verification after success rotates to a fresh request_id.
      fireEvent.click(previewButton);
      await waitFor(() => expect(sent).toHaveLength(4));
      const nextIntentionalKey = String(sent[3].request_id || '');
      expect(nextIntentionalKey).toMatch(/^citeprev_[A-Za-z0-9_.:-]+$/);
      expect(nextIntentionalKey).not.toBe(editedKey);
    } finally {
      fetchMock.mockRestore();
    }
  });

  it('displays a prominent low-confidence OCR warning on citations of affected passages', () => {
    const citation = {
      full_note: 'Jane Doe, Scanned Monograph, 41, PDF.',
      short_note: 'Doe, Scanned Monograph, 41.',
      bibliography: 'Doe, Jane. Scanned Monograph.',
      needs_review: true,
      review_fields: ['locator', 'ocr.low_confidence'],
      warnings: ['This cited passage contains low-confidence OCR text (lowest confidence 44%).'],
      ocr: { has_ocr: true, low_confidence: true, min_confidence: 0.44 },
    };
    view(
      '/cite/p-ocr',
      'citation',
      {
        passage: { id: 'p-ocr', work_id: 'w1', title: 'Scanned Monograph' },
        citation,
        locator: { type: 'page', value: '41', verified: false },
      },
      <CitationPage />,
    );
    const warningHeading = screen.getByRole('heading', {
      name: 'Low-confidence OCR in cited passage',
    });
    expect(warningHeading).toBeVisible();
    const warningAside = warningHeading.closest('aside');
    expect(warningAside).not.toBeNull();
    expect(within(warningAside!).getByText(/lowest confidence 44%/i)).toBeVisible();
    expect(screen.getAllByText(/lowest confidence 44%/i).length).toBeGreaterThanOrEqual(2);
    expect(screen.getByText(/ocr\.low_confidence/)).toBeVisible();
  });

  it('announces combined text and printed folio low-confidence OCR in surrounding passage context', () => {
    view(
      '/passage/p-ocr-ctx',
      'passage',
      {
        reading: {
          passage: {
            id: 'p-ocr-ctx',
            work_id: 'w1',
            title: 'Scanned Monograph',
            attribution: 'J. Writer',
            location: 'Scan.pdf · PDF page 2',
            limitations: [],
          },
          work,
          blocks: [{ id: 'b1', text: 'Clear matched paragraph.', selected: true }],
          ocr: {
            has_ocr: true,
            low_confidence: true,
            low_confidence_text: true,
            low_confidence_folio: true,
            min_confidence: 0.48,
          },
        },
        context: 1,
      },
      <PassagePage />,
    );
    expect(
      screen.getByText(
        /Surrounding context includes low-confidence OCR text and a low-confidence printed page folio/i,
      ),
    ).toBeVisible();
  });

  it('displays per-book on-device local semantic coverage cleanly on the book page', () => {
    view(
      '/books/w1',
      'book',
      {
        work,
        outline: null,
        semantic_coverage: {
          work_id: 'w1',
          ai_permission: 'local_only',
          engine: 'local:qwen3-embedding-0.6b',
          state: 'ready',
          target_engine: 'local:qwen3-embedding-0.6b',
          covered: true,
        },
      },
      <BookPage />,
    );
    expect(screen.getByRole('heading', { level: 3, name: 'Semantic coverage' })).toBeVisible();
    expect(
      screen.getByText(
        /Covered on-device by local:qwen3-embedding-0\.6b \(no external AI provider calls\)/i,
      ),
    ).toBeVisible();
  });

  it('preserves unknown semantic coverage engine labels honestly on the book page', () => {
    view(
      '/books/w1',
      'book',
      {
        work,
        outline: null,
        semantic_coverage: {
          work_id: 'w1',
          ai_permission: 'external_allowed',
          engine: 'custom_future_engine',
          state: 'unknown',
          covered: false,
        },
      },
      <BookPage />,
    );
    expect(screen.getByText('Semantic coverage status: custom_future_engine.')).toBeVisible();
    expect(screen.queryByText(/Exact-text search only/i)).toBeNull();
  });

  it('sends book records to local Zotero with graceful unavailable feedback and downloads CSL-JSON', async () => {
    const user = userEvent.setup();
    const unavailablePayload = {
      sent: false,
      zotero_running: false,
      status: 'zotero_unavailable',
      endpoint: 'http://127.0.0.1:23119',
      message:
        'Zotero does not appear to be running on this computer. Download CSL-JSON and import it with File → Import.',
      items_sent: 0,
      session_id: null,
      target_id: 'w1',
      target_scope: 'work',
      verification_state: 'verified',
      ready: true,
      needs_review: false,
      missing_fields: [],
      review_fields: [],
      unverified_fields: [],
      warnings: [],
      filename: 'an-anthology.csl.json',
      csl_item_count: 1,
    };
    const fetcher = vi.fn((input: string | URL | Request) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
      if (url === '/api/ui/bootstrap')
        return Promise.resolve(new Response(JSON.stringify({ csrf: 'a'.repeat(64) })));
      if (url === '/api/zotero/send/w1')
        return Promise.resolve(new Response(JSON.stringify(unavailablePayload)));
      if (url === '/api/zotero/export/w1')
        return Promise.resolve(
          new Response(
            JSON.stringify([{ id: 'reading-room:work:w1', type: 'book', title: 'An anthology' }]),
            {
              headers: {
                'Content-Type': 'application/vnd.citationstyles.csl+json',
                'Content-Disposition': 'attachment; filename="an-anthology.csl.json"',
              },
            },
          ),
        );
      return Promise.reject(new Error(`Unexpected URL: ${url}`));
    });
    vi.stubGlobal('fetch', fetcher);
    const createObjectURL = vi.fn(() => 'blob:synthetic-csl');
    const revokeObjectURL = vi.fn();
    vi.stubGlobal('URL', Object.assign(URL, { createObjectURL, revokeObjectURL }));
    const clickSpy = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
    try {
      view('/books/w1', 'book', { work, outline: { nodes, offset: 0 } }, <BookPage />);
      const zoteroSection = screen
        .getByRole('heading', { name: 'Export to Zotero' })
        .closest('section');
      expect(zoteroSection).not.toBeNull();
      const liveRegion = within(zoteroSection!).getByRole('status');
      expect(liveRegion).toBeInTheDocument();
      await user.click(screen.getByRole('button', { name: 'Send to Zotero' }));
      expect(await screen.findByText(/Zotero does not appear to be running/)).toBeVisible();
      await user.click(screen.getByRole('button', { name: 'Download CSL-JSON for Zotero' }));
      expect(await screen.findByText(/CSL-JSON download is ready/)).toBeVisible();
      expect(clickSpy).toHaveBeenCalledTimes(1);
    } finally {
      clickSpy.mockRestore();
      vi.unstubAllGlobals();
    }
  });

  it('preserves focus while busy, deduplicates rapid double clicks, and aborts/resets on segment or locator switch', async () => {
    const user = userEvent.setup();
    let resolveSend: ((response: Response) => void) | undefined;
    let sendSignal: AbortSignal | null | undefined;
    let sendCount = 0;
    const okPayload = {
      sent: true,
      zotero_running: true,
      status: 'sent',
      endpoint: 'http://127.0.0.1:23119',
      message: 'Sent 1 verified record to Zotero.',
      items_sent: 1,
      session_id: 'reading-room-abc',
      target_id: 'p1',
      target_scope: 'passage',
      verification_state: 'verified',
      ready: true,
      needs_review: false,
      missing_fields: [],
      review_fields: [],
      unverified_fields: [],
      warnings: [],
      filename: 'a-book.csl.json',
      csl_item_count: 1,
    };
    const fetcher = vi.fn((input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
      if (url === '/api/ui/bootstrap')
        return Promise.resolve(new Response(JSON.stringify({ csrf: 'b'.repeat(64) })));
      if (url === '/api/zotero/send/p1') {
        sendCount += 1;
        sendSignal = init?.signal;
        return new Promise<Response>((resolve) => {
          resolveSend = resolve;
        });
      }
      return Promise.reject(new Error(`Unexpected URL: ${url}`));
    });
    vi.stubGlobal('fetch', fetcher);
    const citation = {
      full_note: 'Jane Doe, A Book, 42.',
      short_note: 'Doe, Book, 42.',
      bibliography: 'Doe, Jane. A Book.',
      needs_review: false,
      warnings: [],
    };
    const client = new QueryClient({
      defaultOptions: {
        queries: { retry: false, staleTime: Infinity },
        mutations: { retry: false },
      },
    });
    const setPage = (segmentId: string, locatorValue: string) =>
      client.setQueryData(pageKey('/cite/p1'), {
        page: 'citation',
        title: 'Test source',
        nav: 'books',
        data: {
          passage: { id: 'p1', work_id: 'w1', title: 'A Book' },
          citation,
          segment_id: segmentId,
          locator: { type: 'page', value: locatorValue, verified: true, evidence: 'Printed page.' },
        },
      });
    setPage('seg-1', '42');
    try {
      const { rerender } = render(
        <QueryClientProvider client={client}>
          <MemoryRouter initialEntries={['/cite/p1']}>
            <CitationPage />
          </MemoryRouter>
        </QueryClientProvider>,
      );
      const sendButton = screen.getByRole('button', { name: 'Send to Zotero' });
      sendButton.focus();
      expect(sendButton).toHaveFocus();
      // Rapid synchronous double-click before fetch resolves triggers only one POST and keeps focus.
      sendButton.click();
      sendButton.click();
      await expect.poll(() => sendCount).toBe(1);
      expect(sendButton).toHaveAttribute('aria-disabled', 'true');
      expect(sendButton).toHaveFocus();

      // Finish the first send, then switch segment/locator and verify stale status clears.
      resolveSend!(new Response(JSON.stringify(okPayload)));
      expect(await screen.findByText('Sent 1 verified record to Zotero.')).toBeVisible();
      expect(sendButton).toHaveAttribute('aria-disabled', 'false');

      // Start another send and switch segment mid-flight: AbortSignal must abort and status must clear.
      await user.click(sendButton);
      await expect.poll(() => sendCount).toBe(2);
      expect(sendSignal?.aborted).toBe(false);

      setPage('seg-2', '99');
      rerender(
        <QueryClientProvider client={client}>
          <MemoryRouter initialEntries={['/cite/p1']}>
            <CitationPage />
          </MemoryRouter>
        </QueryClientProvider>,
      );
      expect(sendSignal?.aborted).toBe(true);
      expect(screen.queryByText('Sent 1 verified record to Zotero.')).toBeNull();

      // Switching back to the first target must NOT resurrect stale busyState or feedback.
      setPage('seg-1', '42');
      rerender(
        <QueryClientProvider client={client}>
          <MemoryRouter initialEntries={['/cite/p1']}>
            <CitationPage />
          </MemoryRouter>
        </QueryClientProvider>,
      );
      const resetSend = screen.getByRole('button', { name: 'Send to Zotero' });
      expect(resetSend).toHaveAttribute('aria-disabled', 'false');
      expect(screen.queryByText('Sending record to Zotero…')).toBeNull();
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it('displays quotation receipt metadata on SelectionPage and resolves receipts cleanly on SelectionResolvePage', () => {
    const receipt = {
      receipt_id: 'receipt_abc123',
      selection_id: 'selection_xyz789',
      status: 'resolved',
      resolved: true,
      unresolved_reason: null,
      work_id: 'w1',
      unit_id: 'u1',
      content_fingerprint: {
        algorithm: 'sha256',
        quotation_sha256: 'deadbeef'.repeat(8),
        char_count: 11,
        block_count: 1,
      },
      source_coordinates: {
        work_id: 'w1',
        unit_id: 'u1',
        offset_unit: 'unicode_code_points',
        source_ranges: [{ block_id: 'b1', start: 2, end: 13 }],
      },
      locator: { type: 'page', value: '43', display: '43', verified: true },
      locator_verified: true,
    };
    view(
      '/selections/selection_xyz789',
      'selection',
      {
        action: 'cite',
        saved: false,
        selection: {
          id: 'selection_xyz789',
          receipt_id: 'receipt_abc123',
          unit_id: 'u1',
          work_id: 'w1',
          title: 'Chapter 1',
          quotation: '🌿 luminous',
          quotation_sha256: 'deadbeef'.repeat(8),
          available: true,
          resolved: true,
          status: 'resolved',
          quotation_receipt: receipt,
        },
      },
      <SelectionPage />,
    );
    expect(screen.getByRole('heading', { level: 2, name: 'Quotation receipt' })).toBeVisible();
    expect(screen.getByText('receipt_abc123')).toBeVisible();
    expect(screen.getByText('deadbeef'.repeat(8))).not.toBeVisible();
    fireEvent.click(screen.getByText('Technical details'));
    expect(screen.getByText('deadbeef'.repeat(8))).toBeVisible();
    expect(
      screen.getByRole('link', { name: 'Verify or resolve a quotation receipt' }),
    ).toHaveAttribute('href', '/selections/resolve?receipt=receipt_abc123');

    const { unmount } = view(
      '/selections/resolve?receipt=receipt_abc123',
      'selection_resolve',
      {
        query: 'receipt_abc123',
        resolution: {
          id: 'selection_xyz789',
          receipt_id: 'receipt_abc123',
          unit_id: 'u1',
          work_id: 'w1',
          quotation: '🌿 luminous',
          available: false,
          resolved: false,
          status: 'unresolved',
          unresolved_reason: 'source_changed',
          error: 'The saved selection belongs to a different source version.',
          quotation_receipt: {
            ...receipt,
            resolved: false,
            status: 'unresolved',
            unresolved_reason: 'source_changed',
          },
        },
      },
      <SelectionResolvePage />,
    );
    expect(
      screen.getByRole('heading', { level: 1, name: 'Resolve quotation receipt.' }),
    ).toBeVisible();
    expect(screen.getAllByRole('status').length).toBeGreaterThanOrEqual(1);
    expect(screen.getByRole('heading', { level: 2, name: 'Receipt unresolved' })).toBeVisible();
    expect(screen.queryByRole('link', { name: 'Cite this selection' })).toBeNull();
    expect(screen.getByRole('link', { name: 'View current book contents' })).toHaveAttribute(
      'href',
      '/books/w1',
    );
    unmount();
  });

  it('clears stale resolved receipt when a subsequent lookup fails and renders OCR/source warnings', async () => {
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = typeof input === 'string' ? input : input.toString();
      if (url === '/api/ui/bootstrap') {
        return Response.json({ csrf: 'tok-resolve' });
      }
      if (url === '/api/ui/selections/resolve' && init?.method === 'POST') {
        return Response.json(
          { error: 'Quotation receipt must contain valid JSON.' },
          { status: 400 },
        );
      }
      throw new Error(`Unexpected fetch ${url}`);
    });

    const receipt = {
      receipt_id: 'receipt_abc123',
      selection_id: 'selection_xyz789',
      target_scope: 'selection',
      status: 'resolved',
      resolved: true,
      unresolved_reason: null,
      work_id: 'w1',
      unit_id: 'u1',
      content_fingerprint: {
        algorithm: 'sha256',
        quotation_sha256: 'deadbeef'.repeat(8),
        char_count: 11,
        block_count: 1,
      },
      source_coordinates: {
        work_id: 'w1',
        unit_id: 'u1',
        offset_unit: 'unicode_code_points',
        source_ranges: [{ block_id: 'b1', start: 0, end: 11 }],
      },
      locator: { type: 'page', value: '43', display: '43', verified: false },
      locator_verified: false,
      locator_warnings: ['Verify printed page folio against scanned source.'],
    };

    try {
      const { unmount } = view(
        '/selections/resolve?receipt=receipt_abc123',
        'selection_resolve',
        {
          query: 'receipt_abc123',
          resolution: {
            id: 'selection_xyz789',
            receipt_id: 'receipt_abc123',
            unit_id: 'u1',
            work_id: 'w1',
            quotation: 'Sample text',
            available: true,
            resolved: true,
            status: 'resolved',
            warnings: ['This selection includes low-confidence OCR text.'],
            quotation_receipt: receipt,
          },
        },
        <SelectionResolvePage />,
      );

      expect(screen.getByRole('heading', { level: 2, name: 'Receipt resolved' })).toBeVisible();
      expect(screen.getByLabelText('Source limitations')).toHaveTextContent(
        'This selection includes low-confidence OCR text.',
      );
      expect(screen.getByLabelText('Source limitations')).toHaveTextContent(
        'Verify printed page folio against scanned source.',
      );

      fireEvent.change(
        screen.getByLabelText('Quotation receipt ID, selection ID, or JSON receipt'),
        { target: { value: '{broken json' } },
      );
      fireEvent.click(screen.getByRole('button', { name: 'Resolve receipt' }));

      await waitFor(() =>
        expect(screen.getByText(/Quotation receipt must contain valid JSON\./i)).toBeVisible(),
      );
      expect(screen.queryByRole('heading', { level: 2, name: 'Receipt resolved' })).toBeNull();
      expect(screen.queryByText('Sample text')).toBeNull();
      unmount();
    } finally {
      fetchMock.mockRestore();
    }
  });

  it('displays locator ladder provenance, distinct page-witness details, and standard_reference option on CitationPage', () => {
    const citation = {
      full_note: 'J. Synthetic, Synthetic Book, 42.',
      short_note: 'Synthetic, Book, 42.',
      bibliography: 'Synthetic, J. Synthetic Book.',
      needs_review: false,
      warnings: [
        'Locator rung 1 (printed page): uses a recorded same-edition page witness rather than source page markers in this copy; verify the witness identity, edition evidence, and check date before submission.',
      ],
      locator: {
        type: 'page',
        value: '42',
        display: '42',
        verified: true,
        origin: 'page_witness',
        origin_label: 'Page witness',
        rung: 'printed_page',
        ladder_reason:
          'Locator rung 1 (printed page): same-edition page witness “Logos Bible Software” checked by Jordan Reviewer on 2026-12-05.',
        witness: {
          witness_id: 'witness_123',
          witness_identity: 'Logos Bible Software',
          witness_kind: 'logos',
          edition_evidence: 'Matched 2024 1st edition imprint.',
          checked_by: 'Jordan Reviewer',
          checked_at: '2026-12-05',
          page: '42',
        },
      },
    };
    const { container } = view(
      '/cite/p1?witness_saved=true',
      'citation',
      {
        passage: {
          id: 'p1',
          work_id: 'w1',
          title: 'Synthetic Book',
          location: 'Book.docx · block 1',
        },
        section: { id: 's1', title: 'Chapter One' },
        citation,
        locator: {},
        locator_type: '',
        locator_value: '',
        saved: false,
        segment_id: '',
        witness_saved: true,
        page_witness: {
          id: 'witness_123',
          witness_identity: 'Logos Bible Software',
          witness_kind: 'logos',
          edition_evidence: 'Matched 2024 1st edition imprint.',
          checked_by: 'Jordan Reviewer',
          checked_at: '2026-12-05',
          page: '42',
        },
      },
      <CitationPage />,
    );
    expect(screen.getByRole('heading', { name: 'Locator ladder and provenance' })).toBeVisible();
    expect(screen.getByText('Rung 1: Printed page')).toBeVisible();
    expect(screen.getByText('Page witness')).toBeVisible();
    expect(
      screen.getByRole('heading', {
        name: 'Recorded page witness (distinct from source page markers)',
      }),
    ).toBeVisible();
    expect(screen.getByText('Logos Bible Software (logos)')).toBeVisible();
    expect(screen.getByText('Jordan Reviewer')).toBeVisible();
    expect(screen.getByText('2026-12-05')).toBeVisible();
    expect(
      screen.getByText(/Same-edition page witness recorded\. Citation formats below/i),
    ).toBeVisible();
    expect(
      within(screen.getByRole('combobox', { name: 'Locator type' }))
        .getAllByRole('option')
        .map((opt) => opt.getAttribute('value')),
    ).toEqual(['page', 'standard_reference', 'chapter', 'section', 'paragraph', 'verse']);
    for (const control of container.querySelectorAll(
      'input:not([type="hidden"]),textarea,select',
    )) {
      expect(control).toHaveAccessibleName();
    }
    expect(screen.getByRole('button', { name: 'Revoke page witness' })).toBeEnabled();
    expect(screen.getByRole('button', { name: 'Record page witness' })).toBeInTheDocument();
  });

  it('hides cross-scope revoke on inherited witnesses, hides passage witness form on segments, and announces priority honestly', () => {
    const inheritedCitation = {
      full_note: 'J. Author, Book Title, 42.',
      short_note: 'Author, Book Title, 42.',
      bibliography: 'Author, J. Book Title.',
      needs_review: false,
      warnings: [],
      locator: {
        type: 'page',
        value: '42',
        display: '42',
        verified: true,
        origin: 'page_witness',
        origin_label: 'Page witness',
        rung: 'printed_page',
        witness: {
          witness_id: 'witness_sec_1',
          target_scope: 'section',
          target_id: 's1',
          witness_identity: 'Logos Bible Software',
          witness_kind: 'logos',
          edition_evidence: 'Matched 2024 edition.',
          checked_by: 'Jordan Reviewer',
          checked_at: '2026-12-05',
          page: '42',
        },
      },
    };
    const inheritedView = view(
      '/cite/p1?segment=seg_1&witness_saved=true',
      'citation',
      {
        passage: {
          id: 'p1',
          work_id: 'w1',
          title: 'Book Title',
          location: 'Book.docx · block 1',
        },
        section: { id: 's1', title: 'Chapter One' },
        citation: {
          ...inheritedCitation,
          locator: {
            type: 'page',
            value: '18',
            display: '18',
            verified: true,
            origin: 'source_page_markers',
            origin_label: 'Source page markers',
            rung: 'printed_page',
          },
        },
        locator: {},
        locator_type: '',
        locator_value: '',
        saved: false,
        segment_id: 'seg_1',
        witness_saved: true,
        page_witness: inheritedCitation.locator.witness,
      },
      <CitationPage />,
    );
    expect(
      screen.getByText(
        /Citation formats below still use the higher-priority locator currently in effect/i,
      ),
    ).toBeVisible();
    expect(
      screen.getByText(/You are viewing an individual credited component segment of this passage/i),
    ).toBeVisible();
    expect(screen.queryByRole('button', { name: 'Revoke page witness' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Record page witness' })).toBeNull();
    inheritedView.unmount();

    view(
      '/cite/p1',
      'citation',
      {
        passage: {
          id: 'p1',
          work_id: 'w1',
          title: 'Book Title',
          location: 'Book.docx · block 1',
        },
        section: { id: 's1', title: 'Chapter One' },
        citation: inheritedCitation,
        locator: {},
        locator_type: '',
        locator_value: '',
        saved: false,
        segment_id: '',
      },
      <CitationPage />,
    );
    expect(screen.getByText(/Inherited from section/i)).toBeVisible();
    expect(screen.queryByRole('button', { name: 'Revoke page witness' })).toBeNull();
  });
});
