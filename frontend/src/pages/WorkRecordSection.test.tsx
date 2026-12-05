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
    expect(screen.getAllByText('Unavailable (refresh needed)')).toHaveLength(4);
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
});
