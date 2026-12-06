import { afterEach, expect, it, vi } from 'vitest';
import {
  apiDownload,
  apiGet,
  parseScripturePassageResponse,
  parseZoteroSendResponse,
  queryClient,
} from '../src/api';
afterEach(() => vi.unstubAllGlobals());
it('follows local read-only redirect envelopes without posting', async () => {
  const fetcher = vi
    .fn()
    .mockResolvedValueOnce(new Response(JSON.stringify({ redirect: '/review/target' })))
    .mockResolvedValueOnce(
      new Response(JSON.stringify({ page: 'review', title: 'Review', data: {} })),
    );
  vi.stubGlobal('fetch', fetcher);
  expect(await apiGet('/review/target/draft')).toMatchObject({ page: 'review' });
  expect(fetcher.mock.calls[1][0]).toBe('/api/ui/review/target');
  expect(fetcher.mock.calls.every(([, init]) => init.method === undefined)).toBe(true);
});
it('rejects external redirect envelopes and bounds redirect loops', async () => {
  const fetcher = vi.fn(
    async () => new Response(JSON.stringify({ redirect: 'https://example.com/' })),
  );
  vi.stubGlobal('fetch', fetcher);
  await expect(apiGet('/review/target/draft')).rejects.toThrow('could not be reopened');
  fetcher.mockImplementation(
    async () => new Response(JSON.stringify({ redirect: '/review/target/draft' })),
  );
  await expect(apiGet('/review/target/draft')).rejects.toThrow('could not be reopened');
  expect(fetcher).toHaveBeenCalledTimes(7);
});
it('never schedules retries, polling, reconnect or focus refresh; localhost works offline', () => {
  expect(queryClient.getDefaultOptions().queries).toMatchObject({
    retry: false,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
    refetchInterval: false,
    networkMode: 'always',
  });
  expect(queryClient.getDefaultOptions().mutations).toMatchObject({
    retry: false,
    networkMode: 'always',
  });
});
it('aborts apiDownload before triggering link.click when shouldProceed returns false', async () => {
  const createObjectURL = vi.fn(() => 'blob:stale');
  const clickSpy = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
  vi.stubGlobal('URL', { ...URL, createObjectURL });
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL) => {
      if (String(input) === '/api/ui/bootstrap') {
        return Response.json({ csrf: 'csrf-token' });
      }
      return new Response('exported', {
        status: 200,
        headers: { 'Content-Disposition': 'attachment; filename="work-record.html"' },
      });
    }),
  );
  await expect(
    apiDownload('/projects/p1/work-record/export', { format: 'html' }, undefined, () => false),
  ).rejects.toMatchObject({ name: 'AbortError' });
  expect(createObjectURL).not.toHaveBeenCalled();
  expect(clickSpy).not.toHaveBeenCalled();
  clickSpy.mockRestore();
});

it('validates Zotero send responses at the runtime boundary and rejects malformed fields', () => {
  const valid = {
    sent: false,
    zotero_running: false,
    status: 'zotero_unavailable',
    endpoint: 'http://127.0.0.1:23119',
    message: 'Zotero does not appear to be running.',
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
    filename: 'book.csl.json',
    csl_item_count: 1,
  };
  expect(parseZoteroSendResponse(valid)).toEqual(valid);
  expect(() => parseZoteroSendResponse({ ...valid, sent: 'yes' })).toThrow(
    'Zotero response could not be read',
  );
  expect(() => parseZoteroSendResponse({ ...valid, warnings: [42] })).toThrow(
    'Zotero response could not be read',
  );
  expect(() => parseZoteroSendResponse({ ...valid, items_sent: Number.NaN })).toThrow(
    'Zotero response could not be read',
  );
  const { message: _omitted, ...missingMessage } = valid;
  void _omitted;
  expect(() => parseZoteroSendResponse(missingMessage)).toThrow(
    'Zotero response could not be read',
  );
});

it('cancels apiDownload cleanly when aborted before link activation', async () => {
  const controller = new AbortController();
  const fetcher = vi.fn((input: string | URL | Request) => {
    const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
    if (url === '/api/ui/bootstrap')
      return Promise.resolve(new Response(JSON.stringify({ csrf: 'c'.repeat(64) })));
    return Promise.resolve({
      ok: true,
      headers: new Headers({ 'content-disposition': 'attachment; filename="book.csl.json"' }),
      blob: async () => {
        controller.abort();
        return new Blob(['[]'], { type: 'application/json' });
      },
    } as Response);
  });
  vi.stubGlobal('fetch', fetcher);
  const clickSpy = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
  try {
    await expect(
      apiDownload('/api/zotero/export/w1', { scope: 'work' }, controller.signal),
    ).rejects.toMatchObject({ name: 'AbortError' });
    expect(clickSpy).not.toHaveBeenCalled();
  } finally {
    clickSpy.mockRestore();
  }
});

it('validates Scripture passage responses at runtime and rejects malformed or missing fields', () => {
  const valid = {
    query: {
      raw_text: 'Rom 8:25',
      normalized_ref: 'Rom 8:25',
      versification: 'english',
      versification_note: 'Uses English Bible chapter and verse numbering.',
    },
    versification: 'english',
    versification_note: 'Uses English Bible chapter and verse numbering.',
    resolution_kinds: ['explicit', 'inferred'],
    resolution_kind_filter: 'all',
    text_type_filter: null,
    source_kind_filter: null,
    index_available: true,
    total_matches: 1,
    explicit_matches: 0,
    inferred_matches: 1,
    total_books: 1,
    truncated: false,
    books: [
      {
        work_id: 'w1',
        title: 'Synthetic Romans',
        author: 'Scholar',
        edition: null,
        match_count: 1,
        explicit_count: 0,
        inferred_count: 1,
        matches: [
          {
            id: 's1',
            work_id: 'w1',
            section_id: 'sec1',
            section_title: 'Romans 8',
            block_id: 'b1',
            passage_id: 'p1',
            unit_id: 'u1',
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
            inferred_from_ref: 'Rom 8',
            inferred_from_block_id: 'b0',
            inferred_from_heading: 'Romans 8',
            spot_check_url: '/read/p1',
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
        text_type_groups: [
          {
            text_type: 'commentary',
            text_type_label: 'Commentary',
            match_count: 1,
            explicit_count: 0,
            inferred_count: 1,
            matches: [
              {
                id: 's1',
                work_id: 'w1',
                section_id: 'sec1',
                section_title: 'Romans 8',
                block_id: 'b1',
                passage_id: 'p1',
                unit_id: 'u1',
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
                inferred_from_ref: 'Rom 8',
                inferred_from_block_id: 'b0',
                inferred_from_heading: 'Romans 8',
                spot_check_url: '/read/p1',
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
        ],
      },
    ],
    warnings: [],
  };

  expect(parseScripturePassageResponse(valid).total_matches).toBe(1);
  expect(() => parseScripturePassageResponse({ ...valid, total_matches: '1' })).toThrow(
    'Scripture passage response could not be read',
  );
  expect(() =>
    parseScripturePassageResponse({
      ...valid,
      books: [
        {
          ...valid.books[0],
          matches: [{ ...valid.books[0].matches[0], resolution_kind: 'allusion' }],
        },
      ],
    }),
  ).toThrow('Scripture match entry could not be read');
  expect(() =>
    parseScripturePassageResponse({
      ...valid,
      books: [
        {
          ...valid.books[0],
          matches: [{ ...valid.books[0].matches[0], locator: { display: '42' } }],
        },
      ],
    }),
  ).toThrow('Scripture passage locator could not be read');
});
