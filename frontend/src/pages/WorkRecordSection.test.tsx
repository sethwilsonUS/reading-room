import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { createMemoryRouter, RouterProvider } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { ReactNode } from 'react';
import { pageKey, type Fields, type UiPage } from '../api';
import { ProjectDetailPage, SeriesDetailPage } from './ProjectsPages';

function makeProjectPage(overrides?: {
  project?: Record<string, unknown>;
  work_record?: Record<string, unknown>;
  message?: string;
  error?: string;
}): UiPage {
  const project = {
    id: 'project_01',
    title: 'Ethics Midterm',
    description: 'Draft paper',
    ai_policy: '',
    course_ai_policy: 'Keep timestamped work records.',
    archived: false,
    parent_type: 'course',
    parent_id: 'course_01',
    parent_title: 'Moral Theology',
    parent_term: 'Spring 2027',
    work_record_enabled: true,
    work_record_override: null,
    work_record_source: 'course_default',
    ...(overrides?.project ?? {}),
  };
  const workRecord = {
    project_id: 'project_01',
    project_title: 'Ethics Midterm',
    enabled: project.work_record_enabled,
    override: project.work_record_override,
    source: project.work_record_source,
    archived: project.archived,
    verification: {
      record_id: 'project_01',
      valid: true,
      status: 'valid',
      entry_count: 1,
      head_seq: 1,
      head_hash: 'a'.repeat(64),
      issues: [],
    },
    summary: {
      total_entries: 1,
      author_work_count: 0,
      ai_assistance_count: 0,
      manual_ai_count: 0,
      agent_action_count: 0,
      record_event_count: 1,
    },
    entries: [
      {
        seq: 1,
        entry_id: 'wre_001',
        timestamp: '2026-12-01T10:00:00+00:00',
        actor: { kind: 'user', id: 'author', name: 'Author' },
        producer: 'reading_room',
        category: 'record_event',
        entry_type: 'work_record_enabled',
        attestation: 'system_recorded',
        summary: 'Enabled Project work record.',
        details: { enabled: true, source: 'course_default' },
        prev_hash: '0'.repeat(64),
        content_hash: 'a'.repeat(64),
      },
    ],
    ...(overrides?.work_record ?? {}),
  };
  return {
    page: 'project',
    title: String(project.title),
    nav: 'projects',
    data: {
      project,
      usage_entries: [],
      work_record: workRecord,
      message: overrides?.message ?? '',
      error: overrides?.error ?? '',
    },
  } as UiPage;
}

function renderWithMockFetch(
  element: ReactNode,
  initialPage: UiPage,
  path: string,
  handler: (input: string, fields: Fields) => Response,
) {
  const requests: { path: string; fields: Fields }[] = [];
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === '/api/ui/bootstrap') return Response.json({ csrf: 'test-token' });
      if (init?.method === 'POST') {
        const fields = (JSON.parse(String(init.body)) as { fields: Fields }).fields;
        requests.push({ path: url, fields });
        return handler(url, fields);
      }
      return Response.json(initialPage);
    }),
  );
  const client = new QueryClient({
    defaultOptions: { queries: { staleTime: Infinity, retry: false }, mutations: { retry: false } },
  });
  client.setQueryData(pageKey(path), initialPage);
  const router = createMemoryRouter([{ path: '*', element }], { initialEntries: [path] });
  const view = render(
    <QueryClientProvider client={client}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  return { requests, ...view };
}

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe('Project work record UI controls', () => {
  it('submits a Manual AI entry, keeps inputs on error, and labels it as attested by author', async () => {
    const initial = makeProjectPage();
    let attempt = 0;
    const { requests } = renderWithMockFetch(
      <ProjectDetailPage />,
      initial,
      '/projects/project_01',
      (_url, fields) => {
        attempt += 1;
        if (attempt === 1) {
          return Response.json(
            { error: 'Date of AI use must be in YYYY-MM-DD format.' },
            { status: 400 },
          );
        }
        return Response.json(
          makeProjectPage({
            message: `Added Manual AI entry (attested by author) for ${String(fields.tool)}.`,
            work_record: {
              verification: {
                record_id: 'project_01',
                valid: true,
                status: 'valid',
                entry_count: 2,
                head_seq: 2,
                head_hash: 'b'.repeat(64),
                issues: [],
              },
              summary: {
                total_entries: 2,
                author_work_count: 0,
                ai_assistance_count: 1,
                manual_ai_count: 1,
                agent_action_count: 0,
                record_event_count: 1,
              },
              entries: [
                ...(initial.data.work_record as { entries: unknown[] }).entries,
                {
                  seq: 2,
                  entry_id: 'wre_002',
                  timestamp: '2026-12-01T14:00:00+00:00',
                  actor: { kind: 'user', id: 'author', name: 'Author' },
                  producer: 'reading_room_ui',
                  category: 'ai_assistance',
                  entry_type: 'manual_ai_entry',
                  attestation: 'user_attested',
                  summary: `${String(fields.tool)} (${String(fields.event_date)}): Checked grammar.`,
                  details: {
                    event_date: String(fields.event_date),
                    tool: String(fields.tool),
                    description: String(fields.description),
                    attested_by: 'Author',
                    verified_by_library: false,
                  },
                  prev_hash: 'a'.repeat(64),
                  content_hash: 'b'.repeat(64),
                },
              ],
            },
          }),
        );
      },
    );

    expect(screen.getByRole('status')).toBeInTheDocument();
    expect(screen.getByRole('alert')).toBeInTheDocument();
    expect(screen.getByText('Recording on')).toBeInTheDocument();
    expect(screen.getByText('Verified intact')).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText('Date of AI use'), { target: { value: '2026-12-01' } });
    fireEvent.change(screen.getByLabelText('AI tool or platform'), {
      target: { value: 'Google Docs Gemini' },
    });
    fireEvent.change(screen.getByLabelText('Description of AI assistance'), {
      target: { value: 'Checked grammar in section 2.' },
    });

    // First submit returns 400: alert announces error and typed inputs stay intact.
    fireEvent.click(screen.getByRole('button', { name: 'Add Manual AI entry' }));
    await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('YYYY-MM-DD'));
    expect(screen.getByLabelText('AI tool or platform')).toHaveValue('Google Docs Gemini');
    expect(screen.getByLabelText('Description of AI assistance')).toHaveValue(
      'Checked grammar in section 2.',
    );

    // Second submit succeeds: polite status announces result, form resets, attestation is visible.
    fireEvent.click(screen.getByRole('button', { name: 'Add Manual AI entry' }));
    await waitFor(() =>
      expect(screen.getByRole('status')).toHaveTextContent(
        'Added Manual AI entry (attested by author) for Google Docs Gemini.',
      ),
    );
    expect(screen.getByText('Manual AI entry — attested by author')).toBeInTheDocument();
    expect(
      screen.getByText('Attested by author (not verified by the library)'),
    ).toBeInTheDocument();
    expect(screen.getByLabelText('AI tool or platform')).toHaveValue('');
    expect(requests).toHaveLength(2);
    expect(requests[0].path).toBe('/api/ui/projects/project_01/work-record/manual-ai');
  });

  it('announces tampering on 409 verify response and displays exact integrity issues', async () => {
    const initial = makeProjectPage();
    renderWithMockFetch(<ProjectDetailPage />, initial, '/projects/project_01', () =>
      Response.json(
        makeProjectPage({
          error: 'Project work record verification failed: Line 1 content hash mismatch.',
          work_record: {
            verification: {
              record_id: 'project_01',
              valid: false,
              status: 'tampered',
              entry_count: 1,
              head_seq: 1,
              head_hash: 'a'.repeat(64),
              issues: [
                {
                  code: 'content_hash_mismatch',
                  message: 'Line 1 (seq #1) content hash mismatch.',
                  seq: 1,
                  line: 1,
                },
              ],
            },
          },
        }),
        { status: 409 },
      ),
    );

    fireEvent.click(screen.getByRole('button', { name: 'Verify chain' }));
    await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('verification failed'));
    expect(screen.getByText('Integrity warning — tampering detected')).toBeInTheDocument();
    expect(screen.getByText('content_hash_mismatch')).toBeInTheDocument();
  });

  it('toggles recording on a standalone project, exports timelines, and toggles Series defaults', async () => {
    const standalone = makeProjectPage({
      project: {
        parent_type: null,
        parent_id: null,
        parent_title: '',
        parent_term: '',
        course_ai_policy: '',
        work_record_enabled: false,
        work_record_override: null,
        work_record_source: 'default',
      },
      work_record: {
        enabled: false,
        override: null,
        source: 'default',
        verification: {
          record_id: 'project_01',
          valid: true,
          status: 'empty',
          entry_count: 0,
          head_seq: 0,
          head_hash: '0'.repeat(64),
          issues: [],
        },
        summary: {
          total_entries: 0,
          author_work_count: 0,
          ai_assistance_count: 0,
          manual_ai_count: 0,
          agent_action_count: 0,
          record_event_count: 0,
        },
        entries: [],
      },
    });

    const createObjectUrl = vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:mock');
    const revokeObjectUrl = vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {});
    const anchorClick = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});

    const { requests, unmount } = renderWithMockFetch(
      <ProjectDetailPage />,
      standalone,
      '/projects/project_01',
      (url, fields) => {
        if (url.endsWith('/work-record/export')) {
          return new Response('# Project work record\n', {
            status: 200,
            headers: {
              'Content-Type': 'text/markdown; charset=utf-8',
              'Content-Disposition': 'attachment; filename="work-record-ethics-midterm.md"',
            },
          });
        }
        return Response.json(
          makeProjectPage({
            message: 'Enabled Project work record for “Ethics Midterm”.',
            project: {
              parent_type: null,
              parent_id: null,
              parent_title: '',
              parent_term: '',
              course_ai_policy: '',
              work_record_enabled: fields.enabled === 'true',
              work_record_override: fields.enabled === 'true',
              work_record_source: 'project',
            },
            work_record: {
              enabled: fields.enabled === 'true',
              override: fields.enabled === 'true',
              source: 'project',
            },
          }),
        );
      },
    );

    expect(screen.getByText('Recording off')).toBeInTheDocument();
    expect(
      screen.getByText('Enable the Project work record above before recording a Manual AI entry.'),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Enable Project work record' }));
    await waitFor(() =>
      expect(screen.getByRole('status')).toHaveTextContent('Enabled Project work record'),
    );
    expect(screen.getByRole('button', { name: 'Use default setting' })).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText('Export readable timeline'), {
      target: { value: 'markdown' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Export work record' }));
    await waitFor(() =>
      expect(screen.getByRole('status')).toHaveTextContent(
        'Exported Project work record as Markdown.',
      ),
    );
    expect(createObjectUrl).toHaveBeenCalledTimes(1);
    expect(anchorClick).toHaveBeenCalledTimes(1);
    expect(requests.some((r) => r.path.endsWith('/work-record/export'))).toBe(true);
    unmount();
    revokeObjectUrl.mockRestore();

    // Series detail page submits work_record_enabled toggle.
    const seriesPage: UiPage = {
      page: 'series',
      title: 'Weekly Study',
      nav: 'projects',
      data: {
        series: {
          id: 'series_01',
          title: 'Weekly Study',
          description: '',
          work_record_enabled: false,
          archived: false,
        },
        projects: [],
        message: '',
        error: '',
      },
    };
    const seriesView = renderWithMockFetch(
      <SeriesDetailPage />,
      seriesPage,
      '/series/series_01',
      (_url, fields) =>
        Response.json({
          ...seriesPage,
          data: {
            ...seriesPage.data,
            series: {
              ...(seriesPage.data.series as Record<string, unknown>),
              work_record_enabled: fields.work_record_enabled === 'true',
            },
            message: 'Saved series “Weekly Study”.',
          },
        }),
    );
    const checkbox = screen.getByLabelText(
      'Enable Project work record by default for projects in this Series',
    );
    expect(checkbox).not.toBeChecked();
    fireEvent.click(checkbox);
    fireEvent.click(screen.getByRole('button', { name: 'Save series details' }));
    await waitFor(() =>
      expect(screen.getByRole('status')).toHaveTextContent('Saved series “Weekly Study”.'),
    );
    expect(seriesView.requests[0].fields.work_record_enabled).toBe('true');
  });

  it('distinguishes non-manual user_attested entries and handles duplicate tampered entry IDs', () => {
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {});
    const page = makeProjectPage({
      work_record: {
        entries: [
          {
            seq: 1,
            entry_id: 'wre_dup',
            timestamp: '2026-12-01T10:00:00+00:00',
            actor: { kind: 'user', id: 'author', name: 'Author' },
            producer: 'reading_room',
            category: 'author_work',
            entry_type: 'author_note',
            attestation: 'user_attested',
            summary: 'Attested author note.',
            details: {},
            prev_hash: '0'.repeat(64),
            content_hash: 'a'.repeat(64),
          },
          {
            seq: 1,
            entry_id: 'wre_dup',
            timestamp: '2026-12-01T10:00:00+00:00',
            actor: { kind: 'user', id: 'author', name: 'Author' },
            producer: 'reading_room',
            category: 'author_work',
            entry_type: 'author_note',
            attestation: 'user_attested',
            summary: 'Attested author note.',
            details: {},
            prev_hash: '0'.repeat(64),
            content_hash: 'a'.repeat(64),
          },
        ],
      },
    });
    renderWithMockFetch(<ProjectDetailPage />, page, '/projects/project_01', () =>
      Response.json(page),
    );
    expect(screen.getAllByText('Attested by author')).toHaveLength(2);
    expect(screen.queryByText('Manual AI entry — attested by author')).not.toBeInTheDocument();
    expect(consoleError.mock.calls.some((args) => String(args[0]).includes('same key'))).toBe(
      false,
    );
    consoleError.mockRestore();
  });

  it('announces saved confirmation and refresh warning separately on HTTP 200 partial refresh', async () => {
    const initial = makeProjectPage();
    renderWithMockFetch(<ProjectDetailPage />, initial, '/projects/project_01', () =>
      Response.json(
        makeProjectPage({
          message: 'Added Manual AI entry (attested by author) for Web Assistant.',
          error:
            'Your change was saved, but the page could not refresh research history. Reload the page before submitting again.',
          work_record: {
            verification: { valid: null, status: 'unavailable', issues: [] },
          },
        }),
      ),
    );

    fireEvent.change(screen.getByLabelText('Date of AI use'), { target: { value: '2026-12-01' } });
    fireEvent.change(screen.getByLabelText('AI tool or platform'), {
      target: { value: 'Web Assistant' },
    });
    fireEvent.change(screen.getByLabelText('Description of AI assistance'), {
      target: { value: 'Checked citation formatting.' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Add Manual AI entry' }));

    await waitFor(() =>
      expect(screen.getByRole('status')).toHaveTextContent(
        'Added Manual AI entry (attested by author) for Web Assistant.',
      ),
    );
    expect(screen.getByRole('alert')).toHaveTextContent('could not refresh research history');
    expect(screen.getByText('Refresh needed')).toBeInTheDocument();
    expect(screen.getAllByText('Unavailable (refresh needed)')).toHaveLength(3);
    expect(
      screen.getByText(/Showing the most recently saved entry\. Reload the page/i),
    ).toBeInTheDocument();
    expect(screen.queryByText('Verified intact')).not.toBeInTheDocument();
    expect(screen.queryByText('Integrity warning — tampering detected')).not.toBeInTheDocument();
    // Form cleared so the user is not prompted to submit a duplicate attestation.
    expect(screen.getByLabelText('AI tool or platform')).toHaveValue('');
    expect(screen.getByLabelText('Description of AI assistance')).toHaveValue('');
  });

  it('hides empty-record claim when unavailable with no entries and honors explicit null override', () => {
    const unavailableEmpty = makeProjectPage({
      project: { work_record_override: true },
      work_record: {
        override: null,
        verification: { valid: null, status: 'unavailable', issues: [] },
        entries: [],
      },
    });
    const { unmount } = renderWithMockFetch(
      <ProjectDetailPage />,
      unavailableEmpty,
      '/projects/project_01',
      () => Response.json(unavailableEmpty),
    );
    expect(screen.getByText('Refresh needed')).toBeInTheDocument();
    expect(
      screen.getByText(
        'Work-record entries could not be loaded. Reload the page to view recorded entries.',
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText('No work-record entries recorded yet.')).not.toBeInTheDocument();
    // Explicit null workRecord.override must NOT fall back to project.work_record_override.
    expect(screen.queryByRole('button', { name: 'Use default setting' })).not.toBeInTheDocument();
    unmount();

    // Missing (undefined) workRecord.override falls back cleanly to project.work_record_override.
    const fallbackOverride = makeProjectPage({
      project: { work_record_override: true },
      work_record: { override: undefined },
    });
    renderWithMockFetch(<ProjectDetailPage />, fallbackOverride, '/projects/project_01', () =>
      Response.json(fallbackOverride),
    );
    expect(screen.getByRole('button', { name: 'Use default setting' })).toBeInTheDocument();
  });

  it('preserves edits typed while a Manual AI save is in flight and aborts export on unmount', async () => {
    const initial = makeProjectPage();
    let resolveSave!: (resp: Response) => void;
    let exportSignal: AbortSignal | undefined;
    const createObjectUrl = vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:mock');

    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url === '/api/ui/bootstrap') return Promise.resolve(Response.json({ csrf: 'tok' }));
        if (url.endsWith('/work-record/manual-ai')) {
          return new Promise<Response>((resolve) => {
            resolveSave = resolve;
          });
        }
        if (url.endsWith('/work-record/export')) {
          exportSignal = init?.signal ?? undefined;
          return new Promise<Response>((_resolve, reject) => {
            init?.signal?.addEventListener('abort', () => {
              reject(new DOMException('The request was aborted.', 'AbortError'));
            });
          });
        }
        return Promise.resolve(Response.json(initial));
      }),
    );

    const client = new QueryClient({
      defaultOptions: {
        queries: { staleTime: Infinity, retry: false },
        mutations: { retry: false },
      },
    });
    client.setQueryData(pageKey('/projects/project_01'), initial);
    const router = createMemoryRouter([{ path: '*', element: <ProjectDetailPage /> }], {
      initialEntries: ['/projects/project_01'],
    });
    const view = render(
      <QueryClientProvider client={client}>
        <RouterProvider router={router} />
      </QueryClientProvider>,
    );

    fireEvent.change(screen.getByLabelText('Date of AI use'), { target: { value: '2026-12-01' } });
    fireEvent.change(screen.getByLabelText('AI tool or platform'), {
      target: { value: 'First Tool' },
    });
    fireEvent.change(screen.getByLabelText('Description of AI assistance'), {
      target: { value: 'First description.' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Add Manual AI entry' }));

    await waitFor(() => expect(resolveSave).toBeTypeOf('function'));
    // User starts drafting a second entry in the description field while the first save is in flight.
    fireEvent.change(screen.getByLabelText('Description of AI assistance'), {
      target: { value: 'Second draft typed during save.' },
    });

    resolveSave(
      Response.json(
        makeProjectPage({
          message: 'Added Manual AI entry (attested by author) for First Tool.',
        }),
      ),
    );
    await waitFor(() =>
      expect(screen.getByRole('status')).toHaveTextContent(
        'Added Manual AI entry (attested by author) for First Tool.',
      ),
    );
    // Unchanged fields cleared; edited field kept intact.
    expect(screen.getByLabelText('AI tool or platform')).toHaveValue('');
    expect(screen.getByLabelText('Description of AI assistance')).toHaveValue(
      'Second draft typed during save.',
    );

    // Start an export download and unmount before it completes: AbortSignal fires, no blob URL created.
    fireEvent.click(screen.getByRole('button', { name: 'Export work record' }));
    await waitFor(() => expect(exportSignal).toBeDefined());
    expect(exportSignal?.aborted).toBe(false);
    view.unmount();
    expect(exportSignal?.aborted).toBe(true);
    expect(createObjectUrl).not.toHaveBeenCalled();

    // apiDownload shouldProceed guard blocks download even when signal has not aborted yet.
    const { apiDownload } = await import('../api');
    const anchorClick = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        if (String(input) === '/api/ui/bootstrap') return Response.json({ csrf: 'tok2' });
        return new Response('# Export\n', {
          status: 200,
          headers: { 'Content-Disposition': 'attachment; filename="stale.md"' },
        });
      }),
    );
    await expect(
      apiDownload(
        '/projects/project_01/work-record/export',
        { format: 'markdown' },
        undefined,
        () => false,
      ),
    ).rejects.toThrow(/aborted/i);
    expect(createObjectUrl).not.toHaveBeenCalled();
    expect(anchorClick).not.toHaveBeenCalled();
  });

  it('labels saved bibliography fields as Updated fields unless backend explicitly lists verified_fields, and renders confirmed_title and usage_location', () => {
    const page = makeProjectPage({
      work_record: {
        summary: {
          total_entries: 2,
          author_work_count: 2,
          ai_assistance_count: 0,
          manual_ai_count: 0,
          agent_action_count: 0,
          record_event_count: 0,
        },
        entries: [
          {
            schema_version: 1,
            record_id: 'project_01',
            seq: 1,
            entry_id: 'wre_saved_bib',
            timestamp: '2026-12-03T10:00:00+00:00',
            actor: { kind: 'user', id: 'author', label: 'Author' },
            category: 'author_work',
            entry_type: 'citation_verified',
            producer: 'reading_room_ui',
            attestation: 'system_recorded',
            summary: 'Verified bibliography citation details for work “Old Title”.',
            details: {
              status: 'confirmed',
              fields: ['publisher', 'year'],
              confirmed_title: 'Confirmed Revised Title',
              usage_location: 'Character offset 120',
            },
            prev_hash: '0'.repeat(64),
            content_hash: 'a'.repeat(64),
          },
          {
            schema_version: 1,
            record_id: 'project_01',
            seq: 2,
            entry_id: 'wre_verified_review',
            timestamp: '2026-12-03T10:05:00+00:00',
            actor: { kind: 'user', id: 'author', label: 'Author' },
            category: 'author_work',
            entry_type: 'citation_verified',
            producer: 'reading_room_ui',
            attestation: 'system_recorded',
            summary: 'Verified bibliography.publisher for work “Old Title”.',
            details: {
              status: 'confirmed',
              fields: ['bibliography.publisher'],
              verified_fields: ['bibliography.publisher'],
              evidence: 'Checked copyright page.',
            },
            prev_hash: 'a'.repeat(64),
            content_hash: 'b'.repeat(64),
          },
        ],
      },
    });
    renderWithMockFetch(<ProjectDetailPage />, page, '/projects/project_01', () =>
      Response.json(page),
    );
    const items = screen.getAllByRole('article');
    // Entry #1 has status='confirmed' and fields=['publisher','year'] WITHOUT verified_fields -> Updated fields, NEVER Verified fields.
    expect(within(items[0]).getByText('Updated fields')).toBeInTheDocument();
    expect(within(items[0]).queryByText('Verified fields')).not.toBeInTheDocument();
    expect(within(items[0]).getByText('Confirmed title')).toBeInTheDocument();
    expect(within(items[0]).getByText('Confirmed Revised Title')).toBeInTheDocument();
    expect(within(items[0]).getByText('Source context')).toBeInTheDocument();
    expect(within(items[0]).getByText('Character offset 120')).toBeInTheDocument();
    // Entry #2 explicitly lists verified_fields -> renders Verified fields.
    expect(within(items[1]).getByText('Verified fields')).toBeInTheDocument();
    expect(within(items[1]).getByText('bibliography.publisher')).toBeInTheDocument();
  });
});
