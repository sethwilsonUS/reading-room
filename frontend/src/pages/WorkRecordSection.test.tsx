import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { notifyManager, QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { createMemoryRouter, RouterProvider } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { ReactNode } from 'react';
import { pageKey, type Fields, type UiPage } from '../api';
import { ProjectDetailPage, SeriesDetailPage } from './ProjectsPages';

function makeProjectPage(overrides?: {
  project?: Record<string, unknown>;
  work_record?: Record<string, unknown>;
  produced_fingerprint?: Record<string, unknown> | null;
  fingerprint_verification?: Record<string, unknown> | null;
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
      pre_submission_report: null,
      produced_fingerprint: overrides?.produced_fingerprint ?? null,
      fingerprint_verification: overrides?.fingerprint_verification ?? null,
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
      if (url.includes('/attachments/') && url.endsWith('/text')) {
        return handler(url, {});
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
    expect(screen.getAllByText('Unavailable (refresh needed)')).toHaveLength(10);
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
    expect(
      screen.getByText(
        'Linked conversations could not be loaded. Reload the page to view linked conversations.',
      ),
    ).toBeInTheDocument();
    expect(
      screen.queryByText('No agent conversations are currently linked to this project.'),
    ).not.toBeInTheDocument();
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

  it('imports, links an archived conversation, and unlinks while preserving focus and archive copy notice', async () => {
    const convA = {
      conversation_id: 'conv_' + 'a'.repeat(24),
      format: 'antigravity',
      title: 'Synthetic Lantern Chat',
      content_sha256: 'a'.repeat(64),
      byte_size: 1024,
      source_path: '/synthetic/ag/transcript_full.jsonl',
      imported_at: '2026-12-01T14:00:00+00:00',
      linked_at: '2026-12-01T14:01:00+00:00',
      linked_seq: 2,
      user_prompt_count: 2,
      assistant_response_count: 2,
      integrity_valid: true,
      integrity_error: '',
      note: 'Primary brainstorm.',
    };
    const convB = {
      conversation_id: 'conv_' + 'b'.repeat(24),
      format: 'codex',
      title: 'Synthetic Tide Session',
      content_sha256: 'b'.repeat(64),
      byte_size: 2048,
      source_path: '/synthetic/codex/rollout.jsonl',
      imported_at: '2026-12-01T14:10:00+00:00',
      linked_at: '2026-12-01T14:11:00+00:00',
      linked_seq: 3,
      user_prompt_count: 1,
      assistant_response_count: 1,
      integrity_valid: true,
      integrity_error: '',
      note: '',
    };

    const initial = makeProjectPage({
      work_record: {
        linked_conversations: [],
        available_conversations: [convB],
      },
    });

    let importAttempt = 0;
    const { requests } = renderWithMockFetch(
      <ProjectDetailPage />,
      initial,
      '/projects/project_01',
      (url, fields) => {
        if (url.endsWith('/work-record/conversations/import')) {
          importAttempt += 1;
          if (importAttempt === 1) {
            return Response.json(
              { error: 'Transcript file does not exist: /synthetic/ag/transcript_full.jsonl' },
              { status: 400 },
            );
          }
          return Response.json(
            makeProjectPage({
              message: `Imported and linked Antigravity transcript “${convA.title}” (${convA.conversation_id}).`,
              work_record: {
                linked_conversations: [convA],
                available_conversations: [convB],
                summary: {
                  total_entries: 2,
                  author_work_count: 0,
                  ai_assistance_count: 1,
                  manual_ai_count: 0,
                  agent_action_count: 0,
                  conversation_link_event_count: 1,
                  linked_conversation_count: 1,
                  record_event_count: 1,
                },
                entries: [
                  ...(initial.data.work_record as { entries: unknown[] }).entries,
                  {
                    seq: 2,
                    entry_id: 'wre_conv_link',
                    timestamp: '2026-12-01T14:01:00+00:00',
                    actor: { kind: 'user', id: 'author', name: 'Author' },
                    producer: 'reading_room_ui',
                    category: 'ai_assistance',
                    entry_type: 'conversation_linked',
                    attestation: 'system_recorded',
                    summary: `Linked Antigravity transcript: ${convA.title} (${convA.conversation_id})`,
                    details: {
                      conversation_id: convA.conversation_id,
                      format: 'antigravity',
                      title: convA.title,
                      content_sha256: convA.content_sha256,
                      source_path: String(fields.source_path),
                      note: String(fields.note ?? ''),
                    },
                    prev_hash: 'a'.repeat(64),
                    content_hash: 'c'.repeat(64),
                  },
                ],
              },
            }),
          );
        }
        if (url.endsWith('/work-record/conversations/link')) {
          expect(fields.conversation_id).toBe(convB.conversation_id);
          return Response.json(
            makeProjectPage({
              message: `Linked conversation “${convB.title}” (${convB.conversation_id}) to this project.`,
              work_record: {
                linked_conversations: [convA, convB],
                available_conversations: [],
              },
            }),
          );
        }
        return Response.json(
          makeProjectPage({
            message: `Unlinked conversation “${convA.title}” (${convA.conversation_id}) from this project. The archived transcript copy remains intact.`,
            work_record: {
              linked_conversations: [convB],
              available_conversations: [convA],
              entries: [
                ...(initial.data.work_record as { entries: unknown[] }).entries,
                {
                  seq: 4,
                  entry_id: 'wre_conv_unlink',
                  timestamp: '2026-12-01T14:20:00+00:00',
                  actor: { kind: 'user', id: 'author', name: 'Author' },
                  producer: 'reading_room_ui',
                  category: 'ai_assistance',
                  entry_type: 'conversation_unlinked',
                  attestation: 'system_recorded',
                  summary: `Unlinked Antigravity transcript: ${convA.title}. Archived transcript copy remains intact.`,
                  details: {
                    conversation_id: convA.conversation_id,
                    format: 'antigravity',
                    title: convA.title,
                    content_sha256: convA.content_sha256,
                    reason: String(fields.reason ?? ''),
                    archived_copy_retained: true,
                  },
                  prev_hash: 'c'.repeat(64),
                  content_hash: 'd'.repeat(64),
                },
              ],
            },
          }),
        );
      },
    );

    // 1. Import a new conversation via path form: first attempt returns 400 and preserves inputs.
    fireEvent.change(screen.getByLabelText('Transcript file path'), {
      target: { value: '/synthetic/ag/transcript_full.jsonl' },
    });
    fireEvent.change(screen.getByLabelText('Transcript format'), {
      target: { value: 'antigravity' },
    });
    fireEvent.change(screen.getByLabelText(/Conversation title/i), {
      target: { value: 'Synthetic Lantern Chat' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Import and link conversation' }));
    await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('does not exist'));
    expect(screen.getByLabelText('Transcript file path')).toHaveValue(
      '/synthetic/ag/transcript_full.jsonl',
    );
    expect(screen.getByLabelText(/Conversation title/i)).toHaveValue('Synthetic Lantern Chat');

    // Second attempt succeeds and resets the form.
    fireEvent.click(screen.getByRole('button', { name: 'Import and link conversation' }));
    await waitFor(() =>
      expect(screen.getByRole('status')).toHaveTextContent('Imported and linked Antigravity'),
    );
    expect(screen.getByLabelText('Transcript file path')).toHaveValue('');
    expect(
      screen.getByRole('heading', { name: 'Synthetic Lantern Chat', level: 4 }),
    ).toBeInTheDocument();

    // 2. Link the available archived Codex conversation (form unmounts when last option is linked & focus moves to heading).
    const linkBtn = screen.getByRole('button', { name: 'Link archived conversation' });
    linkBtn.focus();
    expect(linkBtn).toHaveFocus();
    fireEvent.click(linkBtn);
    await waitFor(() =>
      expect(screen.getByRole('status')).toHaveTextContent(
        'Linked conversation “Synthetic Tide Session”',
      ),
    );
    expect(
      screen.queryByRole('button', { name: 'Link archived conversation' }),
    ).not.toBeInTheDocument();
    const convHeading = screen.getByRole('heading', {
      name: 'Linked agent conversations',
      level: 3,
    });
    await waitFor(() => expect(convHeading).toHaveFocus());

    // 3. Each linked conversation has distinct accessible names for unlink input & button (WCAG 2.4.6).
    expect(
      screen.getByLabelText('Unlink reason (optional) for Synthetic Tide Session'),
    ).toBeInTheDocument();
    expect(
      screen.getByRole('button', { name: 'Unlink from project (Synthetic Tide Session)' }),
    ).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText('Unlink reason (optional) for Synthetic Lantern Chat'), {
      target: { value: 'Belongs to another essay.' },
    });
    const unlinkBtn = screen.getByRole('button', {
      name: 'Unlink from project (Synthetic Lantern Chat)',
    });
    unlinkBtn.focus();
    expect(unlinkBtn).toHaveFocus();
    fireEvent.click(unlinkBtn);
    await waitFor(() =>
      expect(screen.getByRole('status')).toHaveTextContent(
        'archived transcript copy remains intact',
      ),
    );
    await waitFor(() => expect(convHeading).toHaveFocus());
    expect(screen.getByText('Archived copy retained')).toBeInTheDocument();
    expect(screen.getByText('Belongs to another essay.')).toBeInTheDocument();
    expect(requests.map((r) => r.path)).toEqual([
      '/api/ui/projects/project_01/work-record/conversations/import',
      '/api/ui/projects/project_01/work-record/conversations/import',
      '/api/ui/projects/project_01/work-record/conversations/link',
      '/api/ui/projects/project_01/work-record/conversations/unlink',
    ]);
  });

  it('preserves mid-request edits typed into conversation import and unlink forms', async () => {
    const convA = {
      conversation_id: 'conv_' + 'e'.repeat(24),
      format: 'antigravity',
      title: 'Existing Lantern Chat',
      content_sha256: 'e'.repeat(64),
      byte_size: 512,
      source_path: '/synthetic/ag/existing.jsonl',
      imported_at: '2026-12-01T14:00:00+00:00',
      linked_at: '2026-12-01T14:01:00+00:00',
      linked_seq: 2,
      user_prompt_count: 1,
      assistant_response_count: 1,
      integrity_valid: true,
      integrity_error: '',
      note: '',
    };
    const convB = {
      conversation_id: 'conv_' + 'f'.repeat(24),
      format: 'codex',
      title: 'Second Codex Chat',
      content_sha256: 'f'.repeat(64),
      byte_size: 640,
      source_path: '/synthetic/codex/second.jsonl',
      imported_at: '2026-12-01T14:02:00+00:00',
      linked_at: '2026-12-01T14:03:00+00:00',
      linked_seq: 3,
      user_prompt_count: 1,
      assistant_response_count: 1,
      integrity_valid: true,
      integrity_error: '',
      note: '',
    };
    const initial = makeProjectPage({
      work_record: {
        linked_conversations: [convA, convB],
        available_conversations: [],
      },
    });
    let resolveImport!: (resp: Response) => void;
    let resolveUnlink!: (resp: Response) => void;
    let resolveRelink!: (resp: Response) => void;
    const unlinkPayloads: Array<Record<string, unknown>> = [];

    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url === '/api/ui/bootstrap') return Promise.resolve(Response.json({ csrf: 'tok' }));
        if (url.endsWith('/work-record/conversations/import')) {
          return new Promise<Response>((resolve) => {
            resolveImport = resolve;
          });
        }
        if (url.endsWith('/work-record/conversations/unlink')) {
          if (typeof init?.body === 'string') {
            unlinkPayloads.push(JSON.parse(init.body) as Record<string, unknown>);
          }
          return new Promise<Response>((resolve) => {
            resolveUnlink = resolve;
          });
        }
        if (url.endsWith('/work-record/conversations/link')) {
          return new Promise<Response>((resolve) => {
            resolveRelink = resolve;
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
    render(
      <QueryClientProvider client={client}>
        <RouterProvider router={router} />
      </QueryClientProvider>,
    );

    // 1. Submit import and edit the title while in flight: unchanged path clears, edited title stays.
    fireEvent.change(screen.getByLabelText('Transcript file path'), {
      target: { value: '/synthetic/ag/first.jsonl' },
    });
    fireEvent.change(screen.getByLabelText(/Conversation title/i), {
      target: { value: 'First Title' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Import and link conversation' }));
    await waitFor(() => expect(resolveImport).toBeTypeOf('function'));

    // While import is pending, only the import button shows progress; both unlink buttons keep their names.
    expect(screen.getByRole('button', { name: 'Importing…' })).toBeInTheDocument();
    expect(
      screen.getByRole('button', { name: 'Unlink from project (Existing Lantern Chat)' }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole('button', { name: 'Unlink from project (Second Codex Chat)' }),
    ).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText(/Conversation title/i), {
      target: { value: 'Next Draft Title' },
    });
    resolveImport(
      Response.json(
        makeProjectPage({
          message: 'Imported and linked Antigravity transcript “First Title”.',
          work_record: { linked_conversations: [convA, convB] },
        }),
      ),
    );
    await waitFor(() =>
      expect(screen.getByRole('status')).toHaveTextContent('Imported and linked'),
    );
    expect(screen.getByLabelText('Transcript file path')).toHaveValue('');
    expect(screen.getByLabelText(/Conversation title/i)).toHaveValue('Next Draft Title');

    // 2. Submit unlink, edit reason mid-flight, receive unlinked response removing convA, then relink
    //    and verify the live unlink reason input preserves the mid-flight edit.
    const reasonInput = screen.getByLabelText('Unlink reason (optional) for Existing Lantern Chat');
    fireEvent.change(reasonInput, { target: { value: 'Initial reason.' } });
    fireEvent.click(
      screen.getByRole('button', { name: 'Unlink from project (Existing Lantern Chat)' }),
    );
    await waitFor(() => expect(resolveUnlink).toBeTypeOf('function'));
    expect(unlinkPayloads).toEqual([
      {
        fields: {
          conversation_id: convA.conversation_id,
          reason: 'Initial reason.',
        },
      },
    ]);

    // While unlinking convA, only convA's button says Unlinking…; the second linked conversation's
    // unlink button keeps "Unlink from project" while staying aria-disabled.
    expect(
      screen.getByRole('button', { name: 'Unlinking… (Existing Lantern Chat)' }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole('button', { name: 'Unlink from project (Second Codex Chat)' }),
    ).toHaveAttribute('aria-disabled', 'true');
    expect(
      screen.getByRole('button', { name: 'Import and link conversation' }),
    ).toBeInTheDocument();

    fireEvent.change(reasonInput, { target: { value: 'Edited reason mid-flight.' } });
    resolveUnlink(
      Response.json(
        makeProjectPage({
          message: 'Unlinked conversation “Existing Lantern Chat”.',
          work_record: {
            linked_conversations: [convB],
            available_conversations: [convA],
          },
        }),
      ),
    );
    await waitFor(() =>
      expect(screen.getByRole('status')).toHaveTextContent('Unlinked conversation'),
    );
    expect(
      screen.queryByLabelText('Unlink reason (optional) for Existing Lantern Chat'),
    ).not.toBeInTheDocument();

    // Relink convA and inspect the newly mounted live unlink input.
    fireEvent.click(screen.getByRole('button', { name: 'Link archived conversation' }));
    await waitFor(() => expect(resolveRelink).toBeTypeOf('function'));
    resolveRelink(
      Response.json(
        makeProjectPage({
          message: 'Linked conversation “Existing Lantern Chat”.',
          work_record: {
            linked_conversations: [convA],
            available_conversations: [],
          },
        }),
      ),
    );
    await waitFor(() =>
      expect(screen.getByRole('status')).toHaveTextContent('Linked conversation'),
    );
    const liveReasonInput = screen.getByLabelText(
      'Unlink reason (optional) for Existing Lantern Chat',
    );
    expect(liveReasonInput).toHaveValue('Edited reason mid-flight.');
  });

  it('disambiguates unlink accessible names when linked conversations share a title and shows Not recorded fallbacks', () => {
    const idOne = 'conv_' + '1'.repeat(24);
    const idTwo = 'conv_' + '2'.repeat(24);
    const duplicatePage = makeProjectPage({
      work_record: {
        linked_conversations: [
          {
            conversation_id: idOne,
            format: 'antigravity',
            title: 'Shared Research Chat',
            content_sha256: '',
            byte_size: 512,
            source_path: '',
            imported_at: '',
            linked_at: '2026-12-01T14:01:00+00:00',
            linked_seq: 2,
            user_prompt_count: 1,
            assistant_response_count: 1,
            integrity_valid: true,
            integrity_error: '',
            note: '',
          },
          {
            conversation_id: idTwo,
            format: 'codex',
            title: 'Shared Research Chat',
            content_sha256: '2'.repeat(64),
            byte_size: 1024,
            source_path: '/synthetic/codex/session.jsonl',
            imported_at: '2026-12-01T14:05:00+00:00',
            linked_at: '2026-12-01T14:06:00+00:00',
            linked_seq: 3,
            user_prompt_count: 2,
            assistant_response_count: 2,
            integrity_valid: true,
            integrity_error: '',
            note: '',
          },
        ],
        available_conversations: [],
      },
    });
    renderWithMockFetch(<ProjectDetailPage />, duplicatePage, '/projects/project_01', () =>
      Response.json(duplicatePage),
    );
    expect(
      screen.getByLabelText(`Unlink reason (optional) for Shared Research Chat (${idOne})`),
    ).toBeInTheDocument();
    expect(
      screen.getByLabelText(`Unlink reason (optional) for Shared Research Chat (${idTwo})`),
    ).toBeInTheDocument();
    expect(
      screen.getByRole('button', {
        name: `Unlink from project (Shared Research Chat (${idOne}))`,
      }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole('button', {
        name: `Unlink from project (Shared Research Chat (${idTwo}))`,
      }),
    ).toBeInTheDocument();
    expect(screen.getAllByText('Not recorded')).toHaveLength(2);
  });

  it('hides conversation unlink, import, and link-existing forms when tampered or verification is unavailable', () => {
    const linkedConv = {
      conversation_id: 'conv_' + '3'.repeat(24),
      format: 'antigravity',
      title: 'Linked Lantern Chat',
      content_sha256: '3'.repeat(64),
      byte_size: 512,
      source_path: '/synthetic/ag/linked.jsonl',
      imported_at: '2026-12-01T14:00:00+00:00',
      linked_at: '2026-12-01T14:01:00+00:00',
      linked_seq: 2,
      user_prompt_count: 1,
      assistant_response_count: 1,
      integrity_valid: true,
      integrity_error: '',
      note: '',
    };
    const availableConv = {
      conversation_id: 'conv_' + '4'.repeat(24),
      format: 'codex',
      title: 'Available Codex Chat',
      content_sha256: '4'.repeat(64),
      byte_size: 512,
      source_path: '/synthetic/codex/avail.jsonl',
      imported_at: '2026-12-01T14:02:00+00:00',
      integrity_valid: true,
      integrity_error: '',
    };

    const tamperedPage = makeProjectPage({
      work_record: {
        verification: {
          record_id: 'project_01',
          valid: false,
          status: 'tampered',
          entry_count: 2,
          head_seq: 2,
          head_hash: 'a'.repeat(64),
          issues: [{ code: 'content_hash_mismatch', message: 'Hash mismatch.', seq: 1, line: 1 }],
        },
        linked_conversations: [linkedConv],
        available_conversations: [availableConv],
      },
    });
    const tamperedView = renderWithMockFetch(
      <ProjectDetailPage />,
      tamperedPage,
      '/projects/project_01',
      () => Response.json(tamperedPage),
    );
    expect(
      screen.getByText(/Conversation linking and unlinking are disabled while hash-chain/i),
    ).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Unlink from project/i })).not.toBeInTheDocument();
    expect(
      screen.queryByRole('button', { name: 'Import and link conversation' }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole('button', { name: 'Link archived conversation' }),
    ).not.toBeInTheDocument();
    tamperedView.unmount();

    const unavailablePage = makeProjectPage({
      work_record: {
        verification: {
          record_id: 'project_01',
          valid: null,
          status: 'unavailable',
          entry_count: 0,
          head_seq: 0,
          head_hash: '',
          issues: [],
        },
        linked_conversations: [linkedConv],
        available_conversations: [availableConv],
      },
    });
    renderWithMockFetch(<ProjectDetailPage />, unavailablePage, '/projects/project_01', () =>
      Response.json(unavailablePage),
    );
    expect(
      screen.getByText(/Reload the page to verify the Project work record before importing/i),
    ).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Unlink from project/i })).not.toBeInTheDocument();
    expect(
      screen.queryByRole('button', { name: 'Import and link conversation' }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole('button', { name: 'Link archived conversation' }),
    ).not.toBeInTheDocument();
  });

  it('handles empty timeline title fallback, unavailable archive list guidance, per-archive link notes, and import-refresh-failure focus return', async () => {
    const cidEmpty = 'conv_' + '5'.repeat(24);
    const convA = {
      conversation_id: 'conv_' + '6'.repeat(24),
      format: 'antigravity',
      title: 'Archive Alpha',
    };
    const convB = {
      conversation_id: 'conv_' + '7'.repeat(24),
      format: 'codex',
      title: 'Archive Beta',
    };

    // 1. Empty timeline title falls back to conversation_id, and archive list unavailable shows reload guidance.
    const unavailableListPage = makeProjectPage({
      work_record: {
        linked_conversations: [],
        available_conversations: [],
        available_conversations_available: false,
        entries: [
          {
            seq: 2,
            entry_id: 'wre_empty_title',
            timestamp: '2026-12-01T15:00:00+00:00',
            actor: { kind: 'user', id: 'author', name: 'Author' },
            producer: 'reading_room_ui',
            category: 'ai_assistance',
            entry_type: 'conversation_linked',
            attestation: 'system_recorded',
            summary: 'Linked conversation without title.',
            details: { conversation_id: cidEmpty, title: '' },
            prev_hash: 'a'.repeat(64),
            content_hash: 'b'.repeat(64),
          },
        ],
      },
    });
    const firstView = renderWithMockFetch(
      <ProjectDetailPage />,
      unavailableListPage,
      '/projects/project_01',
      () => Response.json(unavailableListPage),
    );
    expect(
      screen.getByRole('heading', {
        name: `Entry #2: Linked agent conversation — ${cidEmpty}`,
        level: 4,
      }),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/Previously archived conversations could not be loaded right now/i),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole('button', { name: 'Link archived conversation' }),
    ).not.toBeInTheDocument();
    firstView.unmount();

    // 2. Archive list available but empty hides link form without any reload warning.
    const emptyListPage = makeProjectPage({
      work_record: {
        linked_conversations: [],
        available_conversations: [],
        available_conversations_available: true,
      },
    });
    const secondView = renderWithMockFetch(
      <ProjectDetailPage />,
      emptyListPage,
      '/projects/project_01',
      () => Response.json(emptyListPage),
    );
    expect(
      screen.queryByText(/Previously archived conversations could not be loaded right now/i),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole('button', { name: 'Link archived conversation' }),
    ).not.toBeInTheDocument();
    secondView.unmount();

    // 3. Per-archive link notes never leak from A to B across pending submission,
    //    and import returning verification unavailable moves focus to the Linked conversations heading.
    const twoArchivePage = makeProjectPage({
      work_record: {
        linked_conversations: [],
        available_conversations: [convA, convB],
        available_conversations_available: true,
      },
    });
    const linkPayloads: Fields[] = [];
    let resolveLinkA!: (resp: Response) => void;
    let resolveLinkB!: (resp: Response) => void;
    let resolveUnavailableImport!: (resp: Response) => void;

    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url === '/api/ui/bootstrap') return Promise.resolve(Response.json({ csrf: 'tok' }));
        const body = init?.body ? JSON.parse(String(init.body)) : {};
        const fields = (body.fields ?? {}) as Fields;
        if (url.endsWith('/work-record/conversations/link')) {
          linkPayloads.push(fields);
          return new Promise<Response>((resolve) => {
            if (linkPayloads.length === 1) resolveLinkA = resolve;
            else resolveLinkB = resolve;
          });
        }
        if (url.endsWith('/work-record/conversations/import')) {
          return new Promise<Response>((resolve) => {
            resolveUnavailableImport = resolve;
          });
        }
        return Promise.resolve(Response.json(twoArchivePage));
      }),
    );

    const client = new QueryClient({
      defaultOptions: {
        queries: { staleTime: Infinity, retry: false },
        mutations: { retry: false },
      },
    });
    client.setQueryData(pageKey('/projects/project_01'), twoArchivePage);
    const router = createMemoryRouter([{ path: '*', element: <ProjectDetailPage /> }], {
      initialEntries: ['/projects/project_01'],
    });
    render(
      <QueryClientProvider client={client}>
        <RouterProvider router={router} />
      </QueryClientProvider>,
    );

    const existingNoteInput = screen.getAllByLabelText(/Link note/i)[1];
    fireEvent.change(existingNoteInput, { target: { value: 'Note for Alpha' } });
    fireEvent.click(screen.getByRole('button', { name: 'Link archived conversation' }));
    await waitFor(() => expect(resolveLinkA).toBeTypeOf('function'));
    expect(linkPayloads[0].conversation_id).toBe(convA.conversation_id);
    expect(linkPayloads[0].note).toBe('Note for Alpha');
    expect(screen.getByRole('button', { name: 'Linking…' })).toHaveAttribute(
      'aria-disabled',
      'true',
    );
    expect(screen.getByRole('button', { name: 'Import and link conversation' })).toHaveAttribute(
      'aria-disabled',
      'true',
    );
    expect(screen.getByRole('button', { name: 'Add Manual AI entry' })).toHaveAttribute(
      'aria-disabled',
      'true',
    );

    // Edit Alpha's note while link request for Alpha is in flight; when selector advances to Beta, Beta's note stays blank!
    fireEvent.change(existingNoteInput, { target: { value: 'Edited Alpha note mid-flight' } });
    resolveLinkA(
      Response.json(
        makeProjectPage({
          message: 'Linked conversation “Archive Alpha”.',
          work_record: {
            linked_conversations: [
              {
                ...convA,
                content_sha256: '6'.repeat(64),
                byte_size: 256,
                source_path: '/synthetic/a.jsonl',
                imported_at: '2026-12-01T14:00:00+00:00',
                linked_at: '2026-12-01T14:01:00+00:00',
                linked_seq: 2,
                integrity_valid: true,
              },
            ],
            available_conversations: [convB],
            available_conversations_available: true,
          },
        }),
      ),
    );
    await waitFor(() =>
      expect(screen.getByRole('status')).toHaveTextContent('Linked conversation “Archive Alpha”'),
    );
    expect(existingNoteInput).toHaveValue('');

    fireEvent.click(screen.getByRole('button', { name: 'Link archived conversation' }));
    await waitFor(() => expect(resolveLinkB).toBeTypeOf('function'));
    expect(linkPayloads[1].conversation_id).toBe(convB.conversation_id);
    expect(linkPayloads[1].note).toBe('');
    resolveLinkB(
      Response.json(
        makeProjectPage({
          message: 'Linked conversation “Archive Beta”.',
          work_record: {
            linked_conversations: [],
            available_conversations: [],
            available_conversations_available: true,
          },
        }),
      ),
    );
    await waitFor(() =>
      expect(screen.getByRole('status')).toHaveTextContent('Linked conversation “Archive Beta”'),
    );

    // Import returns HTTP 200 with verification unavailable (unmounting import button) -> focus moves to heading.
    fireEvent.change(screen.getByLabelText('Transcript file path'), {
      target: { value: '/synthetic/unavail.jsonl' },
    });
    const importBtn = screen.getByRole('button', { name: 'Import and link conversation' });
    importBtn.focus();
    expect(importBtn).toHaveFocus();
    fireEvent.click(importBtn);
    await waitFor(() => expect(resolveUnavailableImport).toBeTypeOf('function'));
    resolveUnavailableImport(
      Response.json(
        makeProjectPage({
          message: 'Imported and linked Antigravity transcript.',
          error: 'Your change was saved, but the page could not refresh work record entries.',
          work_record: {
            verification: {
              record_id: 'project_01',
              valid: null,
              status: 'unavailable',
              entry_count: 0,
              head_seq: 0,
              head_hash: '',
              issues: [],
            },
            linked_conversations: [],
            available_conversations: [],
            available_conversations_available: false,
          },
        }),
      ),
    );
    await waitFor(() =>
      expect(
        screen.getByRole('heading', { name: 'Linked agent conversations', level: 3 }),
      ).toHaveFocus(),
    );
  });

  it('restores focus to the Linked agent conversations heading even when cache notification lags past animation frames', async () => {
    const convA = {
      conversation_id: 'conv_' + '5'.repeat(24),
      format: 'codex',
      title: 'Delayed Flush Chat',
      content_sha256: '5'.repeat(64),
      byte_size: 420,
      source_path: '/synthetic/codex/delayed.jsonl',
      imported_at: '2026-12-01T14:00:00+00:00',
      linked_at: '2026-12-01T14:01:00+00:00',
      linked_seq: 2,
      user_prompt_count: 1,
      assistant_response_count: 1,
      integrity_valid: true,
      integrity_error: '',
      note: '',
    };
    const initial = makeProjectPage({
      work_record: {
        linked_conversations: [convA],
        available_conversations: [],
      },
    });
    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL) => {
        const url = String(input);
        if (url === '/api/ui/bootstrap') return Promise.resolve(Response.json({ csrf: 'tok' }));
        if (url.endsWith('/work-record/conversations/unlink')) {
          return Promise.resolve(
            Response.json(
              makeProjectPage({
                message: 'Unlinked conversation “Delayed Flush Chat”.',
                work_record: {
                  linked_conversations: [],
                  available_conversations: [convA],
                },
              }),
            ),
          );
        }
        return Promise.resolve(Response.json(initial));
      }),
    );

    // Delay TanStack Query notifications past two animation frames (45ms) so any
    // requestAnimationFrame-based focus fallback would inspect activeElement too early.
    notifyManager.setScheduler((cb) => {
      setTimeout(cb, 45);
    });
    try {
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
      render(
        <QueryClientProvider client={client}>
          <RouterProvider router={router} />
        </QueryClientProvider>,
      );

      const unlinkBtn = screen.getByRole('button', {
        name: 'Unlink from project (Delayed Flush Chat)',
      });
      unlinkBtn.focus();
      expect(unlinkBtn).toHaveFocus();
      fireEvent.click(unlinkBtn);

      await waitFor(() =>
        expect(screen.getByRole('status')).toHaveTextContent(
          'Unlinked conversation “Delayed Flush Chat”.',
        ),
      );
      await waitFor(() =>
        expect(
          screen.queryByRole('button', { name: 'Unlink from project (Delayed Flush Chat)' }),
        ).not.toBeInTheDocument(),
      );
      await waitFor(() =>
        expect(
          screen.getByRole('heading', { name: 'Linked agent conversations', level: 3 }),
        ).toHaveFocus(),
      );
    } finally {
      notifyManager.setScheduler((cb) => {
        setTimeout(cb, 0);
      });
    }
  });

  it('adds and removes visible export redactions, uses aria-disabled, scopes exports, and transfers focus', async () => {
    const manualEntry = {
      seq: 2,
      entry_id: 'wre_manual_1',
      timestamp: '2026-12-01T11:00:00+00:00',
      actor: { kind: 'user', id: 'author', name: 'Author' },
      producer: 'reading_room_ui',
      category: 'ai_assistance',
      entry_type: 'manual_ai_entry',
      attestation: 'user_attested',
      summary: 'DraftHelper (2026-12-01): Checked outline near PrivateTag77 in section 1.',
      details: {
        event_date: '2026-12-01',
        tool: 'DraftHelper',
        description: 'Checked outline near PrivateTag77 in section 1.',
        verified_by_library: false,
      },
      prev_hash: 'a'.repeat(64),
      content_hash: 'b'.repeat(64),
    };
    const initial = makeProjectPage({
      work_record: {
        entries: [
          ...(makeProjectPage().data.work_record as { entries: unknown[] }).entries,
          manualEntry,
        ],
        redactions: [],
        export_scopes: [],
        has_record_files: true,
      },
    });
    const redactionItem = {
      redaction_id: 'wre_red_1',
      seq: 3,
      timestamp: '2026-12-01T11:05:00+00:00',
      actor: { kind: 'user', id: 'author', name: 'Author' },
      target_kind: 'entry',
      entry_id: 'wre_manual_1',
      target_seq: 2,
      field: 'details.description',
      start: 21,
      end: 33,
      span_length: 12,
      span_sha256: 'c'.repeat(64),
      reason: 'Unrelated tag',
      export_scope: 'instructor-share',
      active: true,
    };

    const createObjectURL = vi.fn(() => 'blob:test-export');
    const revokeObjectURL = vi.fn();
    vi.stubGlobal('URL', { ...URL, createObjectURL, revokeObjectURL });
    const clickSpy = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});

    const { requests } = renderWithMockFetch(
      <ProjectDetailPage />,
      initial,
      '/projects/project_01',
      (url, fields) => {
        if (url.endsWith('/work-record/redactions')) {
          return Response.json(
            makeProjectPage({
              message:
                'Recorded visible export redaction (Entry #3) for export scope “instructor-share”. Original bytes remain intact in the private hash chain.',
              work_record: {
                entries: [
                  ...(initial.data.work_record as { entries: unknown[] }).entries,
                  {
                    seq: 3,
                    entry_id: 'wre_red_1',
                    timestamp: '2026-12-01T11:05:00+00:00',
                    actor: { kind: 'user', id: 'author', name: 'Author' },
                    producer: 'reading_room_ui',
                    category: 'record_event',
                    entry_type: 'redaction',
                    attestation: 'user_attested',
                    summary: 'Redacted span [21:33] of entry #2.',
                    details: {
                      target_kind: 'entry',
                      entry_id: 'wre_manual_1',
                      field: 'details.description',
                      start: 21,
                      end: 33,
                      span_sha256: 'c'.repeat(64),
                      export_scope: String(fields.export_scope),
                      reason: String(fields.reason),
                    },
                    prev_hash: 'b'.repeat(64),
                    content_hash: 'd'.repeat(64),
                  },
                ],
                redactions: [redactionItem],
                export_scopes: ['instructor-share'],
                has_record_files: true,
              },
            }),
          );
        }
        if (url.endsWith('/work-record/export')) {
          return new Response('<!DOCTYPE html><html></html>', {
            status: 200,
            headers: {
              'Content-Type': 'text/html; charset=utf-8',
              'Content-Disposition': 'attachment; filename="work-record-ethics-midterm.html"',
            },
          });
        }
        if (url.endsWith('/work-record/redactions/remove')) {
          return Response.json(
            makeProjectPage({
              message:
                'Removed export redaction wre_red_1. The prior redaction entry remains in the hash chain.',
              work_record: {
                entries: (initial.data.work_record as { entries: unknown[] }).entries,
                redactions: [],
                export_scopes: [],
                has_record_files: true,
              },
            }),
          );
        }
        return Response.json(initial);
      },
    );

    // Select the Manual AI entry and use the Locate span helper to populate exact offsets.
    fireEvent.change(screen.getByLabelText('Entry to redact'), {
      target: { value: 'wre_manual_1' },
    });
    fireEvent.change(
      screen.getByLabelText('Find exact text in preview to fill character offsets'),
      { target: { value: 'PrivateTag77' } },
    );
    fireEvent.click(screen.getByRole('button', { name: 'Locate span' }));
    expect(screen.getByLabelText('Start character (inclusive)')).toHaveValue(21);
    expect(screen.getByLabelText('End character (exclusive)')).toHaveValue(33);

    fireEvent.change(screen.getByLabelText('Export scope'), {
      target: { value: 'instructor-share' },
    });
    fireEvent.change(screen.getByLabelText(/Redaction reason/i), {
      target: { value: 'Unrelated tag' },
    });

    const addBtn = screen.getByRole('button', { name: 'Record export redaction' });
    expect(addBtn).not.toBeDisabled();
    fireEvent.click(addBtn);
    await waitFor(() =>
      expect(screen.getByRole('status')).toHaveTextContent('Recorded visible export redaction'),
    );

    // Export scope selector now lists instructor-share and submits it with export download.
    fireEvent.change(screen.getByLabelText('Export redaction scope'), {
      target: { value: 'instructor-share' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Export work record' }));
    await waitFor(() =>
      expect(screen.getByRole('status')).toHaveTextContent(
        'Exported Project work record as HTML (scope: instructor-share).',
      ),
    );
    expect(clickSpy).toHaveBeenCalled();

    // Remove the active redaction: its card unmounts and focus transfers to the redactions heading.
    const removeBtn = screen.getByRole('button', { name: 'Remove redaction (wre_red_1)' });
    removeBtn.focus();
    fireEvent.click(removeBtn);
    await waitFor(() =>
      expect(screen.getByRole('status')).toHaveTextContent('Removed export redaction wre_red_1'),
    );
    await waitFor(() =>
      expect(document.activeElement).toBe(
        screen.getByRole('heading', { name: 'Visible export redactions', level: 3 }),
      ),
    );
    expect(requests.map((r) => r.path)).toEqual([
      '/api/ui/projects/project_01/work-record/redactions',
      '/api/ui/projects/project_01/work-record/export',
      '/api/ui/projects/project_01/work-record/redactions/remove',
    ]);
    expect(requests[1]?.fields).toMatchObject({
      format: 'html',
      export_scope: 'instructor-share',
    });
  });

  it('aborts in-flight conversation turns fetch on unmount and re-announces identical status messages', async () => {
    const convA = {
      conversation_id: 'conv_' + 'a'.repeat(24),
      format: 'antigravity',
      title: 'Lantern Chat',
      content_sha256: 'a'.repeat(64),
      byte_size: 512,
      source_path: '/synthetic/ag.jsonl',
      imported_at: '2026-12-01T14:00:00+00:00',
      linked_at: '2026-12-01T14:01:00+00:00',
      linked_seq: 2,
      user_prompt_count: 1,
      assistant_response_count: 1,
      integrity_valid: true,
      integrity_error: '',
      note: '',
    };
    const initial = makeProjectPage({
      work_record: {
        linked_conversations: [convA],
        redactions: [],
        export_scopes: [],
        has_record_files: true,
      },
    });

    let turnsSignal: AbortSignal | undefined;
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url === '/api/ui/bootstrap') return Response.json({ csrf: 'test-token' });
        if (url.includes('/turns')) {
          turnsSignal = init?.signal ?? undefined;
          return new Promise<Response>(() => {
            /* keep pending until aborted on unmount */
          });
        }
        if (init?.method === 'POST' && url.endsWith('/verify')) {
          return Response.json(
            makeProjectPage({
              message: 'Project work record verified intact (1 entry).',
              work_record: { linked_conversations: [convA], has_record_files: true },
            }),
          );
        }
        return Response.json(initial);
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

    // Click Verify chain twice with identical message: status clears before restoring!
    const verifyBtn = screen.getByRole('button', { name: 'Verify chain' });
    fireEvent.click(verifyBtn);
    await waitFor(() =>
      expect(screen.getByRole('status')).toHaveTextContent(
        'Project work record verified intact (1 entry).',
      ),
    );
    fireEvent.click(verifyBtn);
    // Synchronously cleared when starting the second identical action, then restored!
    expect(screen.getByRole('status')).toHaveTextContent('');
    await waitFor(() =>
      expect(screen.getByRole('status')).toHaveTextContent(
        'Project work record verified intact (1 entry).',
      ),
    );

    // Switching redaction target to linked conversation starts a turns fetch with an AbortSignal.
    fireEvent.change(screen.getByLabelText('Redaction target type'), {
      target: { value: 'conversation_turn' },
    });
    await waitFor(() => expect(turnsSignal).toBeDefined());
    expect(turnsSignal?.aborted).toBe(false);

    // Unmounting aborts the in-flight turns request cleanly!
    view.unmount();
    expect(turnsSignal?.aborted).toBe(true);
  });

  it('requires explicit confirmation and course retention-window acknowledgment before deleting, with dialog focus management', async () => {
    const initial = makeProjectPage({
      work_record: {
        has_record_files: true,
        retention: {
          is_course_project: true,
          retain_until: '2099-12-31',
          retain_until_source: 'course',
          window_state: 'active',
          warn_on_delete: true,
          warning_title: 'Course project inside configured retention window',
          warning_message:
            'This Course project has a retention window set through 2099-12-31. Deleting a course work record during the term or appeal window permanently removes timestamped evidence, which could put course credit or an academic-integrity review at risk.',
          status_summary:
            'Retain at least through 2099-12-31 (inside configured retention window; never deleted automatically).',
          auto_delete: false,
        },
      },
    });

    const { requests } = renderWithMockFetch(
      <ProjectDetailPage />,
      initial,
      '/projects/project_01',
      (url) => {
        if (url.endsWith('/work-record/delete')) {
          return Response.json(
            makeProjectPage({
              message:
                'Deleted Project work record for “Ethics Midterm” (1 entry removed). The Project itself and any archived conversations remain intact in private storage.',
              work_record: {
                has_record_files: false,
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
                redactions: [],
                retention: (initial.data.work_record as { retention: unknown }).retention,
              },
            }),
          );
        }
        return Response.json(initial);
      },
    );

    // Open confirm dialog: trigger uses aria-disabled (not disabled), dialog focuses confirm input.
    const triggerBtn = screen.getByRole('button', { name: 'Delete work record…' });
    expect(triggerBtn).not.toBeDisabled();
    triggerBtn.focus();
    fireEvent.click(triggerBtn);

    const dialog = screen.getByRole('alertdialog');
    expect(dialog).toHaveTextContent('Course project inside configured retention window');
    expect(dialog).toHaveTextContent('course credit');
    const confirmInput = screen.getByLabelText(/Type the exact project ID/i);
    await waitFor(() => expect(document.activeElement).toBe(confirmInput));

    // Pressing Escape closes the dialog and restores focus to the trigger button.
    fireEvent.keyDown(dialog, { key: 'Escape' });
    expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument();
    await waitFor(() => expect(document.activeElement).toBe(triggerBtn));

    // Re-open, verify permanently mounted in-dialog alert region, and submit with wrong ID -> refused locally!
    fireEvent.click(triggerBtn);
    const activeDialog = screen.getByRole('alertdialog');
    const dialogAlert = within(activeDialog).getByRole('alert');
    expect(dialogAlert).toHaveAttribute('id', 'delete-dialog-error');
    expect(dialogAlert).toHaveAttribute('aria-atomic', 'true');
    expect(dialogAlert).toHaveTextContent('');
    const activeConfirmInput = screen.getByLabelText(/Type the exact project ID/i);
    const activeAckCheckbox = screen.getByLabelText(
      /I understand this retention warning and want to permanently delete/i,
    );
    fireEvent.change(activeConfirmInput, {
      target: { value: 'wrong_id' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Delete work record permanently' }));
    await waitFor(() =>
      expect(within(activeDialog).getByRole('alert')).toHaveTextContent(
        'Type the exact project ID (project_01)',
      ),
    );
    expect(activeConfirmInput).toHaveAttribute('aria-invalid', 'true');
    expect(activeConfirmInput).toHaveAttribute('aria-describedby', 'delete-dialog-error');
    expect(activeAckCheckbox).not.toHaveAttribute('aria-invalid', 'true');
    expect(requests).toHaveLength(0);

    // Correct ID but unchecked retention risk box -> still refused locally with zero POSTs!
    fireEvent.change(activeConfirmInput, {
      target: { value: 'project_01' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Delete work record permanently' }));
    await waitFor(() =>
      expect(within(activeDialog).getByRole('alert')).toHaveTextContent(
        'Check the retention-risk acknowledgment',
      ),
    );
    expect(activeAckCheckbox).toHaveAttribute('aria-invalid', 'true');
    expect(activeAckCheckbox).toHaveAttribute('aria-describedby', 'delete-dialog-error');
    expect(activeConfirmInput).not.toHaveAttribute('aria-invalid', 'true');
    expect(requests).toHaveLength(0);

    // Check retention acknowledgment and confirm -> POSTs delete, closes dialog, removes trigger,
    // and transfers focus to the Project work record heading!
    fireEvent.click(
      screen.getByLabelText(/I understand this retention warning and want to permanently delete/i),
    );
    expect(activeDialog).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Delete work record permanently' }));
    await waitFor(() =>
      expect(screen.getByRole('status')).toHaveTextContent('Deleted Project work record'),
    );
    expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Delete work record…' })).not.toBeInTheDocument();
    await waitFor(() =>
      expect(document.activeElement).toBe(
        screen.getByRole('heading', { name: 'Project work record', level: 2 }),
      ),
    );
    expect(requests).toEqual([
      {
        path: '/api/ui/projects/project_01/work-record/delete',
        fields: {
          confirm: 'true',
          confirm_project_id: 'project_01',
          acknowledge_retention_risk: 'true',
        },
      },
    ]);
  });

  it('uses Unicode code-point offsets for Locate span, clears stale helper text on target switch, and traps alertdialog focus including from document.body', async () => {
    const astralEntry = {
      seq: 2,
      entry_id: 'wre_astral_1',
      timestamp: '2026-12-01T11:00:00+00:00',
      actor: { kind: 'user', id: 'author', name: 'Author' },
      producer: 'reading_room_ui',
      category: 'ai_assistance',
      entry_type: 'manual_ai_entry',
      attestation: 'user_attested',
      summary: 'DraftHelper (2026-12-01): 🔍 Note: Secret123 end.',
      details: {
        event_date: '2026-12-01',
        tool: 'DraftHelper',
        description: '🔍 Note: Secret123 end.',
        verified_by_library: false,
      },
      prev_hash: 'a'.repeat(64),
      content_hash: 'b'.repeat(64),
    };
    const initial = makeProjectPage({
      work_record: {
        entries: [
          ...(makeProjectPage().data.work_record as { entries: unknown[] }).entries,
          astralEntry,
        ],
        has_record_files: true,
        retention: {
          is_course_project: true,
          retain_until: '2099-12-31',
          retain_until_source: 'course',
          window_state: 'active',
          warn_on_delete: true,
          warning_title: 'Course project inside configured retention window',
          warning_message:
            'This Course project has a retention window set through 2099-12-31. Deleting a course work record during the term or appeal window permanently removes timestamped evidence, which could put course credit or an academic-integrity review at risk.',
          status_summary:
            'Retain at least through 2099-12-31 (inside configured retention window; never deleted automatically).',
          auto_delete: false,
        },
      },
    });

    renderWithMockFetch(<ProjectDetailPage />, initial, '/projects/project_01', () =>
      Response.json(initial),
    );

    // 1. Astral emoji counts as 1 Unicode code point (matching Python len), not 2 UTF-16 units.
    fireEvent.change(screen.getByLabelText('Entry to redact'), {
      target: { value: 'wre_astral_1' },
    });
    expect(
      screen.getByText('Selected field text (22 characters, valid offsets 0–22):'),
    ).toBeInTheDocument();

    fireEvent.change(
      screen.getByLabelText('Find exact text in preview to fill character offsets'),
      { target: { value: 'Secret123' } },
    );
    fireEvent.click(screen.getByRole('button', { name: 'Locate span' }));
    expect(screen.getByLabelText('Start character (inclusive)')).toHaveValue(8);
    expect(screen.getByLabelText('End character (exclusive)')).toHaveValue(17);
    const redactionsRegion = screen
      .getByRole('heading', { name: 'Visible export redactions', level: 3 })
      .closest('.work-record-redactions') as HTMLElement;
    await waitFor(() =>
      expect(screen.getByRole('status')).toHaveTextContent(
        'Selected characters 8 to 17 (9 characters).',
      ),
    );
    await waitFor(() =>
      expect(redactionsRegion).toHaveTextContent('Selected characters 8 to 17 (9 characters).'),
    );

    // 2. Switching the target field immediately clears stale local helper status text.
    fireEvent.change(screen.getByLabelText('Field'), { target: { value: 'summary' } });
    expect(redactionsRegion).not.toHaveTextContent('Selected characters 8 to 17 (9 characters).');

    // 3. Delete alertdialog wires retention warning via aria-describedby, exposes tabIndex=-1,
    //    wraps Tab/Shift+Tab, and handles Tab/Escape even when focus drops to document.body.
    const triggerBtn = screen.getByRole('button', { name: 'Delete work record…' });
    triggerBtn.focus();
    fireEvent.click(triggerBtn);

    const dialog = screen.getByRole('alertdialog');
    expect(dialog).toHaveAttribute('tabindex', '-1');
    expect(dialog.getAttribute('aria-describedby')).toBe(
      'delete-work-record-dialog-desc delete-work-record-retention-warning',
    );
    expect(document.getElementById('delete-work-record-retention-warning')).toHaveTextContent(
      'Course project inside configured retention window',
    );

    const confirmInput = screen.getByLabelText(/Type the exact project ID/i);
    const cancelBtn = screen.getByRole('button', { name: 'Cancel' });
    await waitFor(() => expect(document.activeElement).toBe(confirmInput));

    // Shift+Tab from first control wraps to last control (Cancel).
    fireEvent.keyDown(confirmInput, { key: 'Tab', shiftKey: true });
    expect(document.activeElement).toBe(cancelBtn);

    // Tab from last control wraps to first control (confirmInput).
    fireEvent.keyDown(cancelBtn, { key: 'Tab' });
    expect(document.activeElement).toBe(confirmInput);

    // Focus dropped to document.body (e.g., selecting text in <p>): Tab traps back to first control.
    confirmInput.blur();
    expect(document.activeElement).toBe(document.body);
    fireEvent.keyDown(document, { key: 'Tab' });
    expect(document.activeElement).toBe(confirmInput);

    // Focus dropped to document.body: Shift+Tab traps back to last control.
    confirmInput.blur();
    fireEvent.keyDown(document, { key: 'Tab', shiftKey: true });
    expect(document.activeElement).toBe(cancelBtn);

    // Focus dropped to document.body: Escape still closes the dialog and restores trigger focus!
    cancelBtn.blur();
    expect(document.activeElement).toBe(document.body);
    fireEvent.keyDown(document, { key: 'Escape' });
    expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument();
    await waitFor(() => expect(document.activeElement).toBe(triggerBtn));
  });

  it('preserves mid-flight edited redaction drafts, surfaces HTTP 200 refresh warnings, renders unavailable state honestly, and skips /turns when tampered', async () => {
    const convA = {
      conversation_id: 'conv_' + 'e'.repeat(24),
      format: 'antigravity',
      title: 'Tamper Guard Chat',
      content_sha256: 'e'.repeat(64),
      byte_size: 512,
      source_path: '/synthetic/ag.jsonl',
      imported_at: '2026-12-01T14:00:00+00:00',
      linked_at: '2026-12-01T14:01:00+00:00',
      linked_seq: 2,
      user_prompt_count: 1,
      assistant_response_count: 1,
      integrity_valid: true,
      integrity_error: '',
      note: '',
    };
    const manualEntry = {
      seq: 2,
      entry_id: 'wre_draft_1',
      timestamp: '2026-12-01T11:00:00+00:00',
      actor: { kind: 'user', id: 'author', name: 'Author' },
      producer: 'reading_room_ui',
      category: 'ai_assistance',
      entry_type: 'manual_ai_entry',
      attestation: 'user_attested',
      summary: 'DraftHelper (2026-12-01): Checked outline near PrivateTag77 in section 1.',
      details: {
        event_date: '2026-12-01',
        tool: 'DraftHelper',
        description: 'Checked outline near PrivateTag77 in section 1.',
        verified_by_library: false,
      },
      prev_hash: 'a'.repeat(64),
      content_hash: 'b'.repeat(64),
    };
    const initial = makeProjectPage({
      work_record: {
        entries: [
          ...(makeProjectPage().data.work_record as { entries: unknown[] }).entries,
          manualEntry,
        ],
        has_record_files: true,
      },
    });

    let resolveRedaction!: (res: Response) => void;
    let turnsFetchCount = 0;
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url === '/api/ui/bootstrap') return Response.json({ csrf: 'test-token' });
        if (url.includes('/turns')) {
          turnsFetchCount += 1;
          return Response.json({ turns: [] });
        }
        if (init?.method === 'POST' && url.endsWith('/work-record/redactions')) {
          return new Promise<Response>((resolve) => {
            resolveRedaction = resolve;
          });
        }
        return Response.json(initial);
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
    render(
      <QueryClientProvider client={client}>
        <RouterProvider router={router} />
      </QueryClientProvider>,
    );

    // 1. Mid-flight draft preservation + HTTP 200 refresh warning + honest unavailable state.
    fireEvent.change(screen.getByLabelText('Entry to redact'), {
      target: { value: 'wre_draft_1' },
    });
    fireEvent.change(screen.getByLabelText('Start character (inclusive)'), {
      target: { value: '21' },
    });
    fireEvent.change(screen.getByLabelText('End character (exclusive)'), {
      target: { value: '33' },
    });
    const reasonInput = screen.getByLabelText(/Redaction reason/i);
    fireEvent.change(reasonInput, { target: { value: 'First reason' } });
    fireEvent.click(screen.getByRole('button', { name: 'Record export redaction' }));

    // Edit reason mid-flight before the POST resolves!
    await waitFor(() => expect(resolveRedaction).toBeDefined());
    fireEvent.change(reasonInput, { target: { value: 'Edited mid-flight' } });

    resolveRedaction(
      Response.json(
        makeProjectPage({
          message: 'Recorded visible export redaction (Entry #3) for all exports.',
          error:
            'Your change was saved, but the page could not refresh work record entries. Reload the page before submitting again.',
          work_record: {
            project_id: 'project_01',
            enabled: true,
            verification: { valid: null, status: 'unavailable', issues: [] },
            has_record_files: false,
            entries: [manualEntry],
            redactions: [],
            linked_conversations: [],
            export_scopes: ['all'],
            retention: {},
          },
        }),
      ),
    );

    // Both status confirmation AND HTTP 200 refresh warning render simultaneously!
    await waitFor(() =>
      expect(screen.getByRole('status')).toHaveTextContent('Recorded visible export redaction'),
    );
    await waitFor(() =>
      expect(screen.getByRole('alert')).toHaveTextContent(
        'Your change was saved, but the page could not refresh work record entries.',
      ),
    );

    // Unavailable state renders honestly: badge says Refresh needed, retention & counts say
    // Unavailable (refresh needed), malformed ['all'] scope never duplicates the built-in option,
    // and Delete work record… button is blocked/hidden!
    expect(screen.getByText('Refresh needed')).toBeInTheDocument();
    expect(screen.queryByText('Verified intact')).not.toBeInTheDocument();
    expect(screen.queryByText('Integrity warning — tampering detected')).not.toBeInTheDocument();
    expect(screen.getAllByText('Unavailable (refresh needed)')).toHaveLength(10);
    expect(screen.queryByLabelText('Export redaction scope')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Delete work record…' })).not.toBeInTheDocument();

    // Now test mid-flight draft survival when the redaction form remains mounted on normal 200,
    // plus deduplication and 'all' filtering on export_scopes.
    client.setQueryData(
      pageKey('/projects/project_01'),
      makeProjectPage({
        work_record: {
          entries: [
            ...(makeProjectPage().data.work_record as { entries: unknown[] }).entries,
            manualEntry,
          ],
          export_scopes: ['all', 'committee-copy', 'committee-copy', ' all '],
          has_record_files: true,
        },
      }),
    );
    const reasonInputAfter = await screen.findByLabelText(/Redaction reason/i);
    expect(reasonInputAfter).toHaveValue('Edited mid-flight');
    const scopeSelect = screen.getByLabelText('Export redaction scope') as HTMLSelectElement;
    expect(Array.from(scopeSelect.options).map((opt) => opt.value)).toEqual([
      'all',
      'committee-copy',
    ]);

    // 2. Tampered record with linked conversation_turn selected must NOT fire doomed 409 /turns fetches,
    //    and active redaction cards must hide the Remove redaction form when verification fails!
    const convB = { ...convA, conversation_id: 'conv_' + 'f'.repeat(24), title: 'Second Chat' };
    const linkedValidPage = makeProjectPage({
      work_record: {
        entries: [
          ...(makeProjectPage().data.work_record as { entries: unknown[] }).entries,
          manualEntry,
        ],
        linked_conversations: [convA],
        has_record_files: true,
      },
    });
    client.setQueryData(pageKey('/projects/project_01'), linkedValidPage);
    fireEvent.change(await screen.findByLabelText('Redaction target type'), {
      target: { value: 'conversation_turn' },
    });
    await waitFor(() => expect(turnsFetchCount).toBe(1));

    // Switch to a tampered state with a new linked conversation and an active redaction:
    // without the `valid` guard, this would fire a doomed 409 /turns fetch and leave Remove active!
    const tamperedPage = makeProjectPage({
      work_record: {
        linked_conversations: [convB],
        redactions: [
          {
            redaction_id: 'wre_tampered_red_1',
            seq: 3,
            timestamp: '2026-12-01T12:00:00+00:00',
            actor: { kind: 'user', id: 'author', name: 'Author' },
            target_kind: 'entry',
            entry_id: 'wre_draft_1',
            target_seq: 2,
            field: 'details.description',
            start: 21,
            end: 33,
            span_length: 12,
            span_sha256: 'c'.repeat(64),
            export_scope: 'all',
            reason: 'Visible on tampered record',
          },
        ],
        verification: {
          record_id: 'project_01',
          valid: false,
          status: 'tampered',
          entry_count: 3,
          head_seq: 3,
          head_hash: 'a'.repeat(64),
          issues: [{ code: 'hash_mismatch', message: 'Tampered entry.', seq: 1, line: 1 }],
        },
        has_record_files: true,
      },
    });
    client.setQueryData(pageKey('/projects/project_01'), tamperedPage);
    await waitFor(() =>
      expect(screen.getByText('Integrity warning — tampering detected')).toBeInTheDocument(),
    );
    expect(turnsFetchCount).toBe(1);
    expect(screen.getByText('wre_tampered_red_1')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Remove redaction/i })).not.toBeInTheDocument();
    expect(
      screen.getByText(
        'New redactions cannot be appended while hash-chain verification is failing.',
      ),
    ).toBeInTheDocument();
  });

  it('hides export form while preserving selected scope on unavailable refresh, clears stale Locate span offsets, and announces /turns errors accessibly', async () => {
    const convA = {
      conversation_id: 'conv_' + 'b'.repeat(24),
      title: 'Seminar Chat',
      format: 'antigravity',
      turn_count: 2,
      byte_size: 400,
      linked_at: '2026-12-01T11:00:00+00:00',
      integrity_valid: true,
    };
    const manualEntry = {
      seq: 2,
      entry_id: 'wre_loc_1',
      timestamp: '2026-12-01T10:30:00+00:00',
      actor: { kind: 'user', id: 'author', name: 'Author' },
      producer: 'reading_room_ui',
      category: 'ai_assistance',
      entry_type: 'manual_ai_entry',
      attestation: 'user_attested',
      summary: 'Manual AI entry (2026-12-01, NotesTool): AlphaToken12 beta.',
      details: {
        event_date: '2026-12-01',
        tool: 'NotesTool',
        description: 'AlphaToken12 beta.',
      },
      prev_hash: 'a'.repeat(64),
      content_hash: 'b'.repeat(64),
    };
    const validWithScope = makeProjectPage({
      work_record: {
        entries: [
          ...(makeProjectPage().data.work_record as { entries: unknown[] }).entries,
          manualEntry,
        ],
        linked_conversations: [convA],
        export_scopes: ['instructor'],
        has_record_files: true,
      },
    });
    const unavailablePage = makeProjectPage({
      work_record: {
        entries: [],
        linked_conversations: [],
        export_scopes: [],
        verification: { valid: null, status: 'unavailable', issues: [] },
        has_record_files: false,
      },
    });

    let turnsMode: 'error' | 'malformed' = 'error';
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url === '/api/ui/bootstrap') return Response.json({ csrf: 'test-token' });
        if (url.includes('/turns')) {
          if (turnsMode === 'error') {
            return Response.json(
              { error: 'Archive transcript could not be read.' },
              { status: 409 },
            );
          }
          return Response.json({ unexpected: true }, { status: 200 });
        }
        return Response.json(validWithScope);
      }),
    );

    const client = new QueryClient({
      defaultOptions: {
        queries: { staleTime: Infinity, retry: false },
        mutations: { retry: false },
      },
    });
    client.setQueryData(pageKey('/projects/project_01'), validWithScope);
    const router = createMemoryRouter([{ path: '*', element: <ProjectDetailPage /> }], {
      initialEntries: ['/projects/project_01'],
    });
    render(
      <QueryClientProvider client={client}>
        <RouterProvider router={router} />
      </QueryClientProvider>,
    );

    // 1. Select a non-global export scope, then transition to unavailable: export form hides
    //    and shows reload guidance, and returning to valid restores the selected scope!
    const scopeSelect = (await screen.findByLabelText(
      'Export redaction scope',
    )) as HTMLSelectElement;
    fireEvent.change(scopeSelect, { target: { value: 'instructor' } });
    expect(scopeSelect.value).toBe('instructor');

    client.setQueryData(pageKey('/projects/project_01'), unavailablePage);
    await waitFor(() =>
      expect(
        screen.getByText(
          'Reload the page to refresh the work record and its active export redactions before exporting.',
        ),
      ).toBeInTheDocument(),
    );
    expect(screen.queryByRole('button', { name: 'Export work record' })).not.toBeInTheDocument();

    client.setQueryData(pageKey('/projects/project_01'), validWithScope);
    const restoredScopeSelect = (await screen.findByLabelText(
      'Export redaction scope',
    )) as HTMLSelectElement;
    expect(restoredScopeSelect.value).toBe('instructor');

    // 2. Locate span populates offsets on match, then clears stale offsets on a failed search!
    fireEvent.change(screen.getByLabelText('Entry to redact'), {
      target: { value: 'wre_loc_1' },
    });
    const findInput = screen.getByLabelText('Find exact text in preview to fill character offsets');
    const startInput = screen.getByLabelText('Start character (inclusive)') as HTMLInputElement;
    const endInput = screen.getByLabelText('End character (exclusive)') as HTMLInputElement;
    fireEvent.change(findInput, { target: { value: 'AlphaToken12' } });
    fireEvent.click(screen.getByRole('button', { name: 'Locate span' }));
    expect(startInput.value).toBe('0');
    expect(endInput.value).toBe('12');

    fireEvent.change(findInput, { target: { value: 'NotPresentAnywhere' } });
    fireEvent.click(screen.getByRole('button', { name: 'Locate span' }));
    expect(startInput.value).toBe('');
    expect(endInput.value).toBe('');

    // 3. Failed /turns fetch calls announceError, links #redaction-turns-error via aria-describedby,
    //    sets aria-invalid on #redaction-turn-index, and avoids claiming "No redactable turns available".
    turnsMode = 'error';
    fireEvent.change(screen.getByLabelText('Redaction target type'), {
      target: { value: 'conversation_turn' },
    });
    await waitFor(() =>
      expect(screen.getByRole('alert')).toHaveTextContent('Archive transcript could not be read.'),
    );
    const turnSelect = screen.getByLabelText('Conversation turn') as HTMLSelectElement;
    expect(turnSelect).toHaveAttribute('aria-invalid', 'true');
    expect(turnSelect).toHaveAttribute('aria-describedby', 'redaction-turns-error');
    const turnsErrNode = document.getElementById('redaction-turns-error');
    expect(turnsErrNode).toHaveTextContent('Archive transcript could not be read.');
    expect(turnSelect).toHaveTextContent('Could not load transcript turns');
    expect(turnSelect).not.toHaveTextContent('No redactable turns available');

    // Malformed /turns response also announces via alert and wires the same error attributes.
    turnsMode = 'malformed';
    fireEvent.change(screen.getByLabelText('Redaction target type'), {
      target: { value: 'entry' },
    });
    fireEvent.change(screen.getByLabelText('Redaction target type'), {
      target: { value: 'conversation_turn' },
    });
    await waitFor(() =>
      expect(screen.getByRole('alert')).toHaveTextContent(
        'Received an unexpected turn listing from the local server.',
      ),
    );
    expect(screen.getByLabelText('Conversation turn')).toHaveAttribute(
      'aria-describedby',
      'redaction-turns-error',
    );
  });

  it('announces delete server errors inside alertdialog without flagging valid inputs aria-invalid', async () => {
    const coursePage = makeProjectPage({
      project: {
        parent_type: 'course',
        parent_id: 'course_01',
        parent_title: 'Moral Theology',
        effective_retain_until: '2027-06-30',
        retain_until_source: 'course',
      },
      work_record: {
        has_record_files: true,
        retention: {
          is_course_project: true,
          effective_retain_until: '2027-06-30',
          retain_until_source: 'course',
          window_state: 'active',
          warn_on_delete: true,
          auto_delete: false,
          warning_title: 'Course project inside configured retention window (2027-06-30)',
          warning_message: 'Deleting early may remove evidence needed for course credit.',
        },
      },
    });
    renderWithMockFetch(<ProjectDetailPage />, coursePage, '/projects/project_01', (url) => {
      if (url.endsWith('/work-record/delete')) {
        return Response.json(
          { error: 'Work-record directory contains unexpected entries.' },
          { status: 400 },
        );
      }
      return Response.json(coursePage);
    });

    fireEvent.click(await screen.findByRole('button', { name: 'Delete work record…' }));
    const activeDialog = screen.getByRole('alertdialog');
    const confirmInput = screen.getByLabelText(/Type the exact project ID/i);
    const ackCheckbox = screen.getByLabelText(
      /I understand this retention warning and want to permanently delete/i,
    );
    fireEvent.change(confirmInput, { target: { value: 'project_01' } });
    fireEvent.click(ackCheckbox);
    fireEvent.click(screen.getByRole('button', { name: 'Delete work record permanently' }));

    await waitFor(() =>
      expect(within(activeDialog).getByRole('alert')).toHaveTextContent(
        'Work-record directory contains unexpected entries.',
      ),
    );
    expect(confirmInput).not.toHaveAttribute('aria-invalid', 'true');
    expect(confirmInput).not.toHaveAttribute('aria-describedby', 'delete-dialog-error');
    expect(ackCheckbox).not.toHaveAttribute('aria-invalid', 'true');
    expect(ackCheckbox).not.toHaveAttribute('aria-describedby', 'delete-dialog-error');
  });

  it('labels page-witness printed pages distinctly from source page markers in work-record entries', async () => {
    const witnessProjectPage = makeProjectPage({
      work_record: {
        entries: [
          {
            seq: 1,
            entry_id: 'entry_pw_1',
            timestamp: '2026-12-05T12:00:00+00:00',
            actor: { kind: 'user', name: 'Jordan Reviewer' },
            category: 'author_work',
            entry_type: 'quotation_verified',
            attestation: 'system_recorded',
            summary:
              'Verified quotation and citation for selection in “Ch 1” (p. 42 via page witness).',
            details: {
              scope: 'selection',
              work_title: 'Synthetic Work',
              unit_title: 'Ch 1',
              printed_page: '42',
              locator: '42',
              locator_origin: 'page_witness',
              locator_rung: 'printed_page',
              page_witness_id: 'witness_1',
              page_witness_identity: 'Logos Bible Software',
              page_witness_checked_by: 'Jordan Reviewer',
              page_witness_checked_at: '2026-12-05',
            },
          },
        ],
      },
    });
    renderWithMockFetch(<ProjectDetailPage />, witnessProjectPage, '/projects/project_01', () =>
      Response.json(witnessProjectPage),
    );
    expect(await screen.findByText('Printed page (page witness)')).toBeVisible();
    expect(screen.getByText('Page witness')).toBeVisible();
    expect(
      screen.getByText('Logos Bible Software · Checked by Jordan Reviewer on 2026-12-05'),
    ).toBeVisible();
  });

  it('produces, copies with live-region announcement, and verifies Record fingerprints with spoken summaries', async () => {
    const sampleFp = `RRFP1 rec=0123456789abcdef seq=1 sha256=${'a'.repeat(64)} utc=2026-12-06T03:00:00Z`;
    const spoken = 'Sequence 1, December 6, 2026 at 03:00:00 UTC';
    const initial = makeProjectPage();
    const afterProduce = makeProjectPage({
      message:
        'Produced Record fingerprint for sequence #1 (2026-12-06T03:00:00Z) and recorded entry #2.',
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
        latest_fingerprint: {
          fingerprint: sampleFp,
          format_version: 'RRFP1',
          record_tag: '0123456789abcdef',
          fingerprinted_seq: 1,
          fingerprinted_hash: 'a'.repeat(64),
          utc_time: '2026-12-06T03:00:00Z',
          spoken_summary: spoken,
          note: 'Canvas comment, Paper 1 outline',
          delivery_claimed: false,
          entry_id: 'wre_002',
          entry_seq: 2,
          recorded_at: '2026-12-06T03:00:00+00:00',
          actor: { kind: 'user', id: 'author', name: 'Author' },
        },
      },
    });
    const afterVerifyOk = makeProjectPage({
      message:
        'Full current chain verified (2 entries). Entry #1 matches the exact fingerprinted prefix hash, with 1 chained entry currently following it.',
      work_record: afterProduce.data.work_record as Record<string, unknown>,
      produced_fingerprint: {
        fingerprint: sampleFp,
        format_version: 'RRFP1',
        record_tag: '0123456789abcdef',
        fingerprinted_seq: 1,
        fingerprinted_hash: 'a'.repeat(64),
        utc_time: '2026-12-06T03:00:00Z',
        spoken_summary: spoken,
        note: 'Canvas comment, Paper 1 outline',
        delivery_claimed: false,
      },
      fingerprint_verification: {
        record_id: 'project_01',
        valid: true,
        status: 'valid',
        failure_code: null,
        submitted_fingerprint: sampleFp,
        message:
          'Full current chain verified (2 entries). Entry #1 matches the exact fingerprinted prefix hash, with 1 chained entry currently following it.',
        chain_valid: true,
        chain_status: 'valid',
        current_entry_count: 2,
        current_head_seq: 2,
        current_head_hash: 'b'.repeat(64),
        fingerprinted_seq: 1,
        fingerprinted_hash: 'a'.repeat(64),
        fingerprinted_utc: '2026-12-06T03:00:00Z',
        spoken_summary: spoken,
        entries_added_since: 1,
        issues: [],
      },
    });
    const mismatchedFp = sampleFp.replace('aaaa', 'bbbb');
    const afterVerifyMismatch = makeProjectPage({
      error:
        'Hash mismatch at sequence #1: the entry hash in this record does not match the Record fingerprint (the record was rebuilt or altered).',
      work_record: afterProduce.data.work_record as Record<string, unknown>,
      fingerprint_verification: {
        record_id: 'project_01',
        valid: false,
        status: 'hash_mismatch',
        failure_code: 'hash_mismatch',
        submitted_fingerprint: mismatchedFp,
        message:
          'Hash mismatch at sequence #1: the entry hash in this record does not match the Record fingerprint (the record was rebuilt or altered).',
        chain_valid: true,
        chain_status: 'valid',
        current_entry_count: 2,
        current_head_seq: 2,
        current_head_hash: 'b'.repeat(64),
        fingerprinted_seq: 1,
        fingerprinted_hash: 'a'.repeat(64),
        fingerprinted_utc: '2026-12-06T03:00:00Z',
        spoken_summary: spoken,
        entries_added_since: null,
        issues: [],
      },
    });
    const concurrentOtherFp = sampleFp.replace('aaaa', 'cccc');
    const afterConcurrentProduce = makeProjectPage({
      message:
        'Produced Record fingerprint for sequence #1 (2026-12-06T03:00:00Z) and recorded entry #2.',
      produced_fingerprint: {
        fingerprint: sampleFp,
        format_version: 'RRFP1',
        record_tag: '0123456789abcdef',
        fingerprinted_seq: 1,
        fingerprinted_hash: 'a'.repeat(64),
        utc_time: '2026-12-06T03:00:00Z',
        spoken_summary: spoken,
        note: 'Canvas comment, Paper 1 outline',
        delivery_claimed: false,
      },
      work_record: {
        verification: {
          record_id: 'project_01',
          valid: true,
          status: 'valid',
          entry_count: 3,
          head_seq: 3,
          head_hash: 'd'.repeat(64),
          issues: [],
        },
        latest_fingerprint: {
          fingerprint: concurrentOtherFp,
          format_version: 'RRFP1',
          record_tag: '0123456789abcdef',
          fingerprinted_seq: 2,
          fingerprinted_hash: 'c'.repeat(64),
          utc_time: '2026-12-06T03:05:00Z',
          spoken_summary: 'Sequence 2, December 6, 2026 at 03:05:00 UTC',
          note: 'Concurrent tab',
          delivery_claimed: false,
        },
      },
    });

    const writeTextMock = vi.fn(async () => {});
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText: writeTextMock },
    });

    let failVerifyRetry = false;
    let produceCalls = 0;
    const { requests } = renderWithMockFetch(
      <ProjectDetailPage />,
      initial,
      '/projects/project_01',
      (url, fields) => {
        if (url.endsWith('/work-record/fingerprint')) {
          produceCalls += 1;
          return Response.json(produceCalls === 1 ? afterProduce : afterConcurrentProduce);
        }
        if (url.endsWith('/work-record/verify-fingerprint')) {
          if (failVerifyRetry) {
            return Response.json({ error: 'Local server verification failure.' }, { status: 500 });
          }
          if (fields.against === sampleFp) return Response.json(afterVerifyOk);
          return Response.json(afterVerifyMismatch, { status: 400 });
        }
        return Response.json(initial);
      },
    );

    // Produce fingerprint with note.
    const noteInput = await screen.findByLabelText(/Sharing note/i);
    expect(screen.getByText(/excluded from the copied fingerprint/i)).toBeInTheDocument();
    fireEvent.change(noteInput, { target: { value: 'Canvas comment, Paper 1 outline' } });
    fireEvent.click(screen.getByRole('button', { name: 'Produce Record fingerprint' }));

    await waitFor(() =>
      expect(screen.getByLabelText('Latest Record fingerprint')).toHaveValue(sampleFp),
    );
    expect(document.getElementById('latest-record-fingerprint-spoken')).toHaveTextContent(spoken);
    expect(requests.some((r) => r.path.endsWith('/work-record/fingerprint'))).toBe(true);

    // Concurrent latest_fingerprint never overrides the request's produced_fingerprint.
    fireEvent.click(screen.getByRole('button', { name: 'Produce Record fingerprint' }));
    await waitFor(() =>
      expect(
        screen.getByText(/Showing the fingerprint produced by this request/i),
      ).toBeInTheDocument(),
    );
    expect(screen.getByLabelText('Latest Record fingerprint')).toHaveValue(sampleFp);

    // One-action keyboard/click copy announces in permanently mounted status live region.
    fireEvent.click(screen.getByRole('button', { name: 'Copy fingerprint' }));
    await waitFor(() => expect(writeTextMock).toHaveBeenCalledWith(sampleFp));
    await waitFor(() =>
      expect(screen.getByRole('status')).toHaveTextContent('Fingerprint copied.'),
    );

    // Clipboard failure falls back to selecting the read-only input without falsely claiming copied.
    writeTextMock.mockRejectedValueOnce(new Error('Clipboard blocked'));
    fireEvent.click(screen.getByRole('button', { name: 'Copy fingerprint' }));
    await waitFor(() =>
      expect(screen.getByRole('status')).toHaveTextContent(
        'Fingerprint selected. Press Command+C or Control+C to copy it.',
      ),
    );

    // Verify matching fingerprint reports intact prefix and shows the checked fingerprint.
    const verifyInput = screen.getByLabelText('Verify against a Record fingerprint');
    fireEvent.change(verifyInput, {
      target: { value: sampleFp },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Verify fingerprint' }));
    await waitFor(() =>
      expect(
        screen.getByRole('heading', {
          name: 'Fingerprint verified — matching prefix intact',
        }),
      ).toBeInTheDocument(),
    );
    expect(screen.getByText('1 entry')).toBeInTheDocument();
    expect(document.querySelector('.work-record-fingerprint-result')).toHaveTextContent(sampleFp);

    // A failed retry (e.g. HTTP 500 without a replacement page) never restores the stale verified verdict.
    failVerifyRetry = true;
    fireEvent.click(screen.getByRole('button', { name: 'Verify fingerprint' }));
    await waitFor(() =>
      expect(screen.getByRole('alert')).toHaveTextContent('Local server verification failure.'),
    );
    expect(document.querySelector('.work-record-fingerprint-result')).toBeNull();
    failVerifyRetry = false;

    // Re-verifying works cleanly, and editing/clearing the input clears the verdict panel permanently.
    fireEvent.click(screen.getByRole('button', { name: 'Verify fingerprint' }));
    await waitFor(() =>
      expect(
        screen.getByRole('heading', {
          name: 'Fingerprint verified — matching prefix intact',
        }),
      ).toBeInTheDocument(),
    );
    fireEvent.change(verifyInput, { target: { value: '' } });
    expect(document.querySelector('.work-record-fingerprint-result')).toBeNull();
    fireEvent.change(verifyInput, { target: { value: sampleFp } });
    expect(document.querySelector('.work-record-fingerprint-result')).toBeNull();

    // Verify mismatched fingerprint renders typed failure heading & alert.
    fireEvent.change(verifyInput, {
      target: { value: mismatchedFp },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Verify fingerprint' }));
    await waitFor(() =>
      expect(
        screen.getByRole('heading', {
          name: 'Verification failed — Hash mismatch (rebuilt or altered)',
        }),
      ).toBeInTheDocument(),
    );
    expect(screen.getByRole('alert')).toHaveTextContent('Hash mismatch at sequence #1');
  });

  it('handles hybrid Work notes (add, pending confirm, edit revision, dismiss), Evidence attachments (attach, unlink), and inline attachment redaction', async () => {
    let attTextMode: 'ok' | 'error' = 'ok';
    const pendingNote = {
      note_id: 'wrn_pending01',
      status: 'pending_confirmation',
      attribution: 'recorded by agent, pending author confirmation',
      note_date: '2026-12-02',
      note_category: 'research',
      note_category_label: 'Research',
      text: 'Draft comparison from session.',
      source: 'Logos',
      dictated_by: { kind: 'agent', id: 'codex', name: 'codex' },
      revision_count: 0,
    };
    const confirmedNote = {
      note_id: 'wrn_conf01',
      status: 'confirmed',
      attribution: 'attested by author',
      note_date: '2026-12-01',
      note_category: 'reading',
      note_category_label: 'Reading',
      text: 'Compared Bookshare chapters 1 and 2.',
      source: 'Bookshare Web Reader',
      dictated_by: null,
      revision_count: 0,
    };
    const linkedMdAttachment = {
      attachment_id: 'wra_md001',
      kind: 'process_evidence',
      source_label: 'Outline draft',
      event_date: '2026-12-01',
      extension: '.md',
      raw_filename: 'outline.md',
      content_sha256: 'b'.repeat(64),
      byte_size: 42,
      source_path: '/tmp/outline.md',
      note: 'Working outline',
      integrity_valid: true,
    };
    const baseWr = makeProjectPage().data.work_record;
    const baseEntries =
      baseWr && typeof baseWr === 'object' && 'entries' in baseWr && Array.isArray(baseWr.entries)
        ? baseWr.entries
        : [];
    const initialPage = makeProjectPage({
      work_record: {
        has_record_files: true,
        work_notes: [pendingNote, confirmedNote],
        pending_work_notes: [pendingNote],
        evidence_attachments: [linkedMdAttachment],
        unlinked_evidence_attachments: [],
        entries: [
          ...baseEntries,
          {
            seq: 2,
            entry_id: 'wre_002',
            timestamp: '2026-12-02T10:00:00+00:00',
            actor: { kind: 'agent', id: 'codex', name: 'codex' },
            producer: 'reading_room_cli',
            category: 'ai_assistance',
            entry_type: 'work_note',
            attestation: 'system_recorded',
            summary: 'Agent-dictated research work note (pending author confirmation).',
            details: {
              note_id: 'wrn_pending01',
              note_date: '2026-12-02',
              note_category: 'research',
              text: 'Draft comparison from session.',
              source: 'Logos',
            },
            prev_hash: 'a'.repeat(64),
            content_hash: 'c'.repeat(64),
          },
        ],
      },
    });

    const { requests } = renderWithMockFetch(
      <ProjectDetailPage />,
      initialPage,
      '/projects/project_01',
      (url) => {
        if (url.endsWith('/work-record/attachments/wra_md001/text')) {
          if (attTextMode === 'error') {
            return Response.json({ error: 'Attachment file is missing.' }, { status: 409 });
          }
          return Response.json({
            attachment_id: 'wra_md001',
            text: 'PrivatePhone123 inside outline.',
          });
        }
        if (url.endsWith('/work-record/notes')) {
          return Response.json(
            makeProjectPage({
              message: 'Added Work note (attested by author).',
              work_record: {
                work_notes: [pendingNote, confirmedNote],
                evidence_attachments: [linkedMdAttachment],
              },
            }),
          );
        }
        if (url.endsWith('/work-record/notes/confirm')) {
          return Response.json(
            makeProjectPage({
              message: 'Confirmed Work note wrn_pending01 as author-attested work.',
              work_record: {
                work_notes: [confirmedNote],
                evidence_attachments: [linkedMdAttachment],
              },
            }),
          );
        }
        if (url.endsWith('/work-record/notes/edit')) {
          return Response.json(
            makeProjectPage({
              message: 'Recorded revision for Work note wrn_conf01 (attested by author).',
              work_record: {
                work_notes: [confirmedNote],
                evidence_attachments: [linkedMdAttachment],
              },
            }),
          );
        }
        if (url.endsWith('/work-record/notes/dismiss')) {
          return Response.json(
            makeProjectPage({
              message: 'Dismissed pending agent Work note wrn_pending01.',
              work_record: {
                work_notes: [confirmedNote],
                evidence_attachments: [linkedMdAttachment],
              },
            }),
          );
        }
        if (url.endsWith('/work-record/attachments/attach')) {
          return Response.json(
            makeProjectPage({
              message: 'Archived and attached draft.pdf (wra_pdf01).',
              work_record: {
                work_notes: [confirmedNote],
                evidence_attachments: [linkedMdAttachment],
              },
            }),
          );
        }
        if (url.endsWith('/work-record/attachments/unlink')) {
          return Response.json(
            makeProjectPage({
              message: 'Unlinked evidence attachment wra_md001.',
              work_record: { work_notes: [confirmedNote], evidence_attachments: [] },
            }),
          );
        }
        if (url.endsWith('/work-record/redactions')) {
          return Response.json(
            makeProjectPage({
              message: 'Recorded visible export redaction (Entry #3) for all exports.',
              work_record: {
                work_notes: [confirmedNote],
                evidence_attachments: [linkedMdAttachment],
              },
            }),
          );
        }
        return Response.json(initialPage);
      },
    );

    // 1. Verify pending agent-dictated note distinction in both Work notes and Timeline.
    expect(await screen.findByText('Pending author confirmation (1)')).toBeInTheDocument();
    expect(
      screen.getAllByText('Recorded by agent, pending author confirmation').length,
    ).toBeGreaterThanOrEqual(2);

    // 2. Edit a confirmed Work note and submit revision.
    fireEvent.click(screen.getByRole('button', { name: /Edit note/i }));
    const editTextArea = document.getElementById('edit-note-text-wrn_conf01');
    if (!(editTextArea instanceof HTMLTextAreaElement)) {
      throw new Error('Expected edit-note textarea');
    }
    expect(editTextArea.value).toBe('Compared Bookshare chapters 1 and 2.');
    fireEvent.change(editTextArea, { target: { value: 'Updated reading reflection.' } });
    fireEvent.change(document.getElementById('edit-note-rev-wrn_conf01')!, {
      target: { value: 'Tightened claim' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Save revision' }));
    await waitFor(() =>
      expect(screen.getByRole('status')).toHaveTextContent(
        'Recorded revision for Work note wrn_conf01',
      ),
    );
    expect(requests.some((r) => r.path.endsWith('/work-record/notes/edit'))).toBe(true);

    // 3. Add a direct Work note.
    fireEvent.change(screen.getByLabelText(/Category/i, { selector: '#work-note-category' }), {
      target: { value: 'drafting' },
    });
    fireEvent.change(screen.getByLabelText(/Source or reading surface/i), {
      target: { value: 'Google Docs' },
    });
    fireEvent.change(document.getElementById('work-note-text')!, {
      target: { value: 'Finished section two outline.' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Add Work note' }));
    await waitFor(() =>
      expect(screen.getByRole('status')).toHaveTextContent('Added Work note (attested by author).'),
    );
    expect(requests.find((r) => r.path.endsWith('/work-record/notes'))?.fields).toMatchObject({
      note_category: 'drafting',
      source: 'Google Docs',
      text: 'Finished section two outline.',
    });

    // 4. Attach evidence file & verify inline .md attachment redaction flow.
    fireEvent.change(screen.getByLabelText('Local evidence file path'), {
      target: { value: '/tmp/draft.pdf' },
    });
    fireEvent.change(screen.getByLabelText('Evidence kind'), {
      target: { value: 'external_chat' },
    });
    fireEvent.change(screen.getByLabelText('Source label'), {
      target: { value: 'External AI discussion' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Archive and attach evidence' }));
    await waitFor(() =>
      expect(screen.getByRole('status')).toHaveTextContent('Archived and attached draft.pdf'),
    );

    fireEvent.change(screen.getByLabelText('Redaction target type'), {
      target: { value: 'attachment' },
    });
    await waitFor(() =>
      expect(screen.getByText(/PrivatePhone123 inside outline\./)).toBeInTheDocument(),
    );
    fireEvent.change(screen.getByPlaceholderText(/Optional: paste exact phrase/i), {
      target: { value: 'PrivatePhone123' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Locate span' }));
    fireEvent.click(screen.getByRole('button', { name: 'Record export redaction' }));
    await waitFor(() =>
      expect(screen.getByRole('status')).toHaveTextContent('Recorded visible export redaction'),
    );
    expect(requests.find((r) => r.path.endsWith('/work-record/redactions'))?.fields).toMatchObject({
      target_kind: 'attachment',
      attachment_id: 'wra_md001',
      field: 'content',
      start: '0',
      end: '15',
    });

    // 5. Attachment text fetch error surfaces cleanly via alert + aria-invalid.
    attTextMode = 'error';
    fireEvent.change(screen.getByLabelText('Redaction target type'), {
      target: { value: 'entry' },
    });
    fireEvent.change(screen.getByLabelText('Redaction target type'), {
      target: { value: 'attachment' },
    });
    await waitFor(() =>
      expect(screen.getByRole('alert')).toHaveTextContent('Attachment file is missing.'),
    );
    expect(screen.getByLabelText('Linked attachment (.md or .txt)')).toHaveAttribute(
      'aria-invalid',
      'true',
    );
  });

  it('restores focus to the originating edit button on Cancel and preserves in-flight Work note edits', async () => {
    const confirmedNote = {
      note_id: 'wrn_focus01',
      status: 'confirmed',
      attribution: 'attested by author',
      note_date: '2026-12-01',
      note_category: 'reading',
      note_category_label: 'Reading',
      text: 'Initial confirmed note text.',
      source: 'Logos',
      dictated_by: null,
      revision_count: 0,
    };
    const initialPage = makeProjectPage({
      work_record: {
        has_record_files: true,
        work_notes: [confirmedNote],
        pending_work_notes: [],
        evidence_attachments: [],
        unlinked_evidence_attachments: [],
      },
    });

    let resolveEditSave!: (resp: Response) => void;
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url === '/api/ui/bootstrap') return Response.json({ csrf: 'test-token' });
        if (init?.method === 'POST' && url.endsWith('/work-record/notes/edit')) {
          return await new Promise<Response>((resolve) => {
            resolveEditSave = resolve;
          });
        }
        return Response.json(initialPage);
      }),
    );

    const client = new QueryClient({
      defaultOptions: {
        queries: { staleTime: Infinity, retry: false },
        mutations: { retry: false },
      },
    });
    client.setQueryData(pageKey('/projects/project_01'), initialPage);
    const router = createMemoryRouter([{ path: '*', element: <ProjectDetailPage /> }], {
      initialEntries: ['/projects/project_01'],
    });
    render(
      <QueryClientProvider client={client}>
        <RouterProvider router={router} />
      </QueryClientProvider>,
    );

    // 1. Open Edit note -> click Cancel -> focus returns to Edit note button.
    const editBtn = await screen.findByRole('button', { name: /Edit note/i });
    fireEvent.click(editBtn);
    const cancelBtn = screen.getByRole('button', { name: 'Cancel' });
    cancelBtn.focus();
    fireEvent.click(cancelBtn);
    await waitFor(() => {
      expect(screen.queryByRole('button', { name: 'Save revision' })).not.toBeInTheDocument();
      expect(editBtn).toHaveFocus();
    });

    // 2. Re-open Edit note, submit, and type newer edits while in flight -> draft stays open!
    fireEvent.click(editBtn);
    const editTextArea = document.getElementById('edit-note-text-wrn_focus01');
    if (!(editTextArea instanceof HTMLTextAreaElement)) {
      throw new Error('Expected edit-note textarea');
    }
    fireEvent.change(editTextArea, { target: { value: 'First saved revision.' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save revision' }));
    await waitFor(() => expect(resolveEditSave).toBeTypeOf('function'));

    fireEvent.change(editTextArea, { target: { value: 'Newer in-flight typing.' } });
    resolveEditSave(
      Response.json(
        makeProjectPage({
          message: 'Recorded revision for Work note wrn_focus01 (attested by author).',
          work_record: {
            work_notes: [{ ...confirmedNote, text: 'First saved revision.', revision_count: 1 }],
          },
        }),
      ),
    );
    await waitFor(() =>
      expect(screen.getByRole('status')).toHaveTextContent('Recorded revision for Work note'),
    );
    expect(screen.getByRole('button', { name: 'Save revision' })).toBeInTheDocument();
    expect(editTextArea.value).toBe('Newer in-flight typing.');
  });

  it('displays policy refusal & author override controls, separates mechanics edits from comments, and confirms provisional reconciliations', async () => {
    const blockedPage = makeProjectPage({
      project: {
        effective_ai_policy_restrictions: { forbid_proofreading: true },
        ai_policy_restriction_sources: { forbid_proofreading: 'course' },
        active_ai_policy_overrides: [],
      },
      work_record: {
        proofreading_passes: [],
      },
    });
    const unblockedPage = makeProjectPage({
      project: {
        effective_ai_policy_restrictions: { forbid_proofreading: false },
        ai_policy_restriction_sources: { forbid_proofreading: 'overridden' },
        active_ai_policy_overrides: [
          {
            id: 'ov_01',
            rule: 'forbid_proofreading',
            reason: 'Instructor permitted local check.',
            actor: { kind: 'user', id: 'author', name: 'Author' },
          },
        ],
      },
      work_record: {
        proofreading_passes: [],
      },
      message: 'Recorded author override for Project AI policy rule “forbid_proofreading”.',
    });
    const recordedPage = makeProjectPage({
      project: {
        effective_ai_policy_restrictions: { forbid_proofreading: false },
        ai_policy_restriction_sources: { forbid_proofreading: 'overridden' },
        active_ai_policy_overrides: [
          {
            id: 'ov_01',
            rule: 'forbid_proofreading',
            reason: 'Instructor permitted local check.',
            actor: { kind: 'user', id: 'author', name: 'Author' },
          },
        ],
      },
      work_record: {
        summary: {
          total_entries: 4,
          author_work_count: 1,
          ai_assistance_count: 2,
          manual_ai_count: 0,
          agent_action_count: 2,
          record_event_count: 1,
          proofread_pass_count: 1,
          draft_snapshot_count: 1,
          ai_revision_count: 2,
          editorial_decision_count: 0,
        },
        proofreading_passes: [
          {
            pass_id: 'prpass_01',
            snapshot_id: 'snap_01',
            snapshot_date: '2026-12-05',
            draft_format: 'docx',
            filename: 'essay.docx',
            source_path: '/tmp/essay.docx',
            content_sha256: 'b'.repeat(64),
            byte_size: 4096,
            body_paragraph_count: 5,
            footnote_count: 1,
            agent_name: 'codex-proofreader',
            edits: [
              {
                edit_id: 'ed_01',
                category: 'spelling',
                before: 'teh',
                after: 'the',
                anchor: 'Paragraph 1',
                classification: 'ambiguous',
                reason: 'Matched two candidate locations; awaiting confirmation.',
                needs_author_confirmation: true,
                confirmed: false,
              },
            ],
            comments: [
              {
                comment_id: 'cmt_01',
                topic: 'structure',
                anchor: 'Section 2',
                comment: 'Clarify thesis transition.',
              },
            ],
            latest_reconciliation: {
              current_filename: 'essay_v2.docx',
              current_sha256: 'c'.repeat(64),
              adopted_count: 0,
              rejected_count: 0,
              rewritten_count: 0,
              ambiguous_count: 1,
              unresolved_count: 1,
              provisional: true,
            },
          },
        ],
      },
      message: 'Recorded local proofreading pass prpass_01.',
    });
    const confirmedPage = makeProjectPage({
      project: unblockedPage.data.project as Record<string, unknown>,
      work_record: {
        proofreading_passes: [
          {
            pass_id: 'prpass_01',
            snapshot_id: 'snap_01',
            snapshot_date: '2026-12-05',
            draft_format: 'docx',
            filename: 'essay.docx',
            content_sha256: 'b'.repeat(64),
            byte_size: 4096,
            body_paragraph_count: 5,
            footnote_count: 1,
            agent_name: 'codex-proofreader',
            edits: [
              {
                edit_id: 'ed_01',
                category: 'spelling',
                before: 'teh',
                after: 'the',
                classification: 'adopted',
                needs_author_confirmation: false,
                confirmed: true,
              },
            ],
            comments: [
              {
                comment_id: 'cmt_01',
                topic: 'structure',
                anchor: 'Section 2',
                comment: 'Clarify thesis transition.',
              },
            ],
            latest_reconciliation: {
              current_filename: 'essay_v2.docx',
              current_sha256: 'c'.repeat(64),
              adopted_count: 1,
              rejected_count: 0,
              rewritten_count: 0,
              ambiguous_count: 0,
              unresolved_count: 0,
              provisional: false,
            },
          },
        ],
      },
      message:
        'Confirmed author editorial decisions for pass prpass_01 (1 edit(s) confirmed; 0 unresolved).',
    });

    const { requests } = renderWithMockFetch(
      <ProjectDetailPage />,
      blockedPage,
      '/projects/project_01',
      (url) => {
        if (url.endsWith('/ai-policy/overrides')) return Response.json(unblockedPage);
        if (url.endsWith('/work-record/proofread/record')) return Response.json(recordedPage);
        if (url.endsWith('/work-record/proofread/confirm')) return Response.json(confirmedPage);
        return Response.json(blockedPage);
      },
    );

    // 1. Blocked state hides agent record form and surfaces override form
    expect(
      await screen.findByText(/BYO-agent proofreading blocked by Project AI policy/i),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole('button', { name: 'Record proofreading pass' }),
    ).not.toBeInTheDocument();

    fireEvent.change(screen.getByLabelText('Author override reason'), {
      target: { value: 'Instructor permitted local check.' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Record author override' }));

    await waitFor(() =>
      expect(screen.getByRole('button', { name: 'Record proofreading pass' })).toBeInTheDocument(),
    );

    // 2. Record a pass -> renders mechanics edits strictly separated from substantive comments + provisional notice
    fireEvent.change(screen.getByLabelText('Agent name'), {
      target: { value: 'codex-proofreader' },
    });
    fireEvent.change(screen.getByLabelText(/Exported draft path/), {
      target: { value: '/tmp/essay.docx' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Record proofreading pass' }));

    await waitFor(() =>
      expect(screen.getByText('Proposed mechanics edits (1)')).toBeInTheDocument(),
    );
    expect(screen.getByText('Substantive comments (1)')).toBeInTheDocument();
    expect(
      screen.getByText(/observed wording matches do not establish author intent/i),
    ).toBeInTheDocument();

    // 3. Author confirms ambiguous edit -> moves focus cleanly when confirm form unmounts
    fireEvent.change(screen.getByLabelText(/Decision for ed_01/i), {
      target: { value: 'adopted' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Confirm editorial decisions' }));

    await waitFor(() => expect(screen.getByText('Author confirmed')).toBeInTheDocument());
    const confirmReq = requests.find((r) => r.path.endsWith('/work-record/proofread/confirm'));
    expect(confirmReq?.fields.decisions_json).toBe(JSON.stringify({ ed_01: 'adopted' }));
    expect(screen.getByRole('status')).toHaveTextContent('Confirmed author editorial decisions');
  });

  it('offers only active blocking rules in override selector and disambiguates whitespace-only proposals', () => {
    const partialOverridePage = makeProjectPage({
      project: {
        effective_ai_policy_restrictions: {
          forbid_proofreading: false,
          forbid_all_ai: true,
        },
        ai_policy_restriction_sources: {
          forbid_proofreading: 'overridden',
          forbid_all_ai: 'course',
        },
        active_ai_policy_overrides: [
          {
            id: 'ov_01',
            rule: 'forbid_proofreading',
            reason: 'Proofreading approved.',
            actor: { kind: 'user', id: 'author', name: 'Author' },
          },
        ],
      },
      work_record: {
        proofreading_passes: [
          {
            pass_id: 'prpass_ws',
            snapshot_id: 'snap_ws',
            snapshot_date: '2026-12-05',
            draft_format: 'txt',
            filename: 'ws.txt',
            content_sha256: 'd'.repeat(64),
            byte_size: 42,
            body_paragraph_count: 1,
            footnote_count: 0,
            agent_name: 'codex',
            edits: [
              {
                edit_id: 'ed_ws',
                category: 'punctuation',
                before: '  ',
                after: '',
                classification: 'adopted',
                needs_author_confirmation: false,
                confirmed: true,
              },
            ],
            comments: [],
            latest_reconciliation: {
              adopted_count: 1,
              rejected_count: 0,
              rewritten_count: 0,
              ambiguous_count: 0,
              unresolved_count: 0,
              provisional: false,
            },
          },
        ],
      },
    });

    renderWithMockFetch(<ProjectDetailPage />, partialOverridePage, '/projects/project_01', () =>
      Response.json(partialOverridePage),
    );

    const ruleSelect = screen.getByLabelText('Policy rule to override');
    const options = within(ruleSelect).getAllByRole('option');
    expect(options).toHaveLength(1);
    expect(options[0]).toHaveValue('forbid_all_ai');

    expect(screen.getByLabelText('whitespace (2 characters)')).toBeInTheDocument();
    expect(screen.getByLabelText('empty string')).toBeInTheDocument();
    expect(
      screen.getByText(/Author editorial decision summary \(no diff comparison recorded yet\)/),
    ).toBeInTheDocument();
  });

  it('clears stale confirmation choices on confirm and when a newer reconciliation is recorded', async () => {
    const initialPassPage = makeProjectPage({
      work_record: {
        proofreading_passes: [
          {
            pass_id: 'prpass_recheck',
            snapshot_id: 'snap_01',
            snapshot_date: '2026-12-05',
            draft_format: 'txt',
            filename: 'draft.txt',
            content_sha256: 'a'.repeat(64),
            byte_size: 120,
            body_paragraph_count: 1,
            footnote_count: 0,
            agent_name: 'codex',
            edits: [
              {
                edit_id: 'ed_01',
                category: 'spelling',
                before: 'teh',
                after: 'the',
                classification: 'ambiguous',
                needs_author_confirmation: true,
                confirmed: false,
              },
            ],
            comments: [],
            reconciliations: [{ entry_id: 'wre_rec_1', current_sha256: 'b'.repeat(64) }],
            latest_reconciliation: {
              entry_id: 'wre_rec_1',
              current_filename: 'draft_v2.txt',
              current_sha256: 'b'.repeat(64),
              adopted_count: 0,
              rejected_count: 0,
              rewritten_count: 0,
              ambiguous_count: 1,
              unresolved_count: 1,
              provisional: true,
            },
          },
        ],
      },
    });
    const afterConfirmPage = makeProjectPage({
      message: 'Confirmed author editorial decisions for pass prpass_recheck.',
      work_record: {
        proofreading_passes: [
          {
            pass_id: 'prpass_recheck',
            snapshot_id: 'snap_01',
            snapshot_date: '2026-12-05',
            draft_format: 'txt',
            filename: 'draft.txt',
            content_sha256: 'a'.repeat(64),
            byte_size: 120,
            body_paragraph_count: 1,
            footnote_count: 0,
            agent_name: 'codex',
            edits: [
              {
                edit_id: 'ed_01',
                category: 'spelling',
                before: 'teh',
                after: 'the',
                classification: 'adopted',
                needs_author_confirmation: false,
                confirmed: true,
              },
            ],
            comments: [],
            reconciliations: [
              { entry_id: 'wre_rec_1', current_sha256: 'b'.repeat(64) },
              { entry_id: 'wre_conf_1' },
            ],
            latest_reconciliation: {
              entry_id: 'wre_conf_1',
              adopted_count: 1,
              rejected_count: 0,
              rewritten_count: 0,
              ambiguous_count: 0,
              unresolved_count: 0,
              provisional: false,
            },
          },
        ],
      },
    });
    const afterReconcileAgainPage = makeProjectPage({
      message: 'Reconciled proofreading pass prpass_recheck.',
      work_record: {
        proofreading_passes: [
          {
            pass_id: 'prpass_recheck',
            snapshot_id: 'snap_01',
            snapshot_date: '2026-12-05',
            draft_format: 'txt',
            filename: 'draft.txt',
            content_sha256: 'a'.repeat(64),
            byte_size: 120,
            body_paragraph_count: 1,
            footnote_count: 0,
            agent_name: 'codex',
            edits: [
              {
                edit_id: 'ed_01',
                category: 'spelling',
                before: 'teh',
                after: 'the',
                classification: 'rejected',
                needs_author_confirmation: false,
                confirmed: false,
              },
            ],
            comments: [],
            reconciliations: [
              { entry_id: 'wre_rec_1', current_sha256: 'b'.repeat(64) },
              { entry_id: 'wre_conf_1' },
              { entry_id: 'wre_rec_2', current_sha256: 'c'.repeat(64) },
            ],
            latest_reconciliation: {
              entry_id: 'wre_rec_2',
              current_filename: 'draft_v3.txt',
              current_sha256: 'c'.repeat(64),
              adopted_count: 0,
              rejected_count: 1,
              rewritten_count: 0,
              ambiguous_count: 0,
              unresolved_count: 0,
              provisional: true,
            },
          },
        ],
      },
    });

    renderWithMockFetch(<ProjectDetailPage />, initialPassPage, '/projects/project_01', (url) => {
      if (url.endsWith('/work-record/proofread/confirm')) return Response.json(afterConfirmPage);
      if (url.endsWith('/work-record/proofread/reconcile'))
        return Response.json(afterReconcileAgainPage);
      return Response.json(initialPassPage);
    });

    const selectBefore = await screen.findByLabelText(/Decision for ed_01/i);
    fireEvent.change(selectBefore, { target: { value: 'adopted' } });
    fireEvent.click(screen.getByRole('button', { name: 'Confirm editorial decisions' }));
    await waitFor(() => expect(screen.getByText('Author confirmed')).toBeInTheDocument());

    fireEvent.change(screen.getByLabelText(/Current draft path/i), {
      target: { value: '/tmp/draft_v3.txt' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Reconcile draft changes' }));
    await waitFor(() =>
      expect(screen.getByLabelText(/Decision for ed_01/i)).toHaveValue('rejected'),
    );
  });
});
