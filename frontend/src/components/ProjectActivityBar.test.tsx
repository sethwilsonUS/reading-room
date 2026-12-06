import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { createMemoryRouter, RouterProvider } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useState as useStateReact, type ReactNode } from 'react';
import { apiWorkRecordActivity, pageKey, type Fields, type UiPage } from '../api';
import { CitationPage, PassagePage, SelectionPage, UnitPage } from '../pages/ReadingPages';
import { useActiveProject } from './ProjectActivityBar';

function makeProjects() {
  return [
    {
      id: 'project_on',
      title: 'Ethics Midterm',
      parent_type: 'course',
      parent_title: 'Moral Theology',
      parent_term: 'Spring 2027',
      work_record_enabled: true,
    },
    {
      id: 'project_off',
      title: 'Personal Notes',
      parent_type: null,
      parent_title: '',
      parent_term: '',
      work_record_enabled: false,
    },
  ];
}

function makeUnitPage(unitId = 'unit_1', title = 'Chapter One'): UiPage {
  return {
    page: 'unit',
    title,
    nav: 'books',
    data: {
      reading: {
        unit: { id: unitId, title, attribution: 'J. Synthetic' },
        work: { id: 'work_1', title: 'Synthetic Book', author: 'J. Synthetic' },
        blocks: [
          {
            id: 'b1',
            kind: 'paragraph',
            text: 'Copper birds gather beside the river.',
            role: 'body',
            location: null,
            attribution: null,
          },
        ],
      },
      saved: false,
      projects: makeProjects(),
      projects_error: '',
    },
  };
}

function makePassagePage(passageId = 'p1'): UiPage {
  return {
    page: 'read',
    title: 'Synthetic Book',
    nav: 'books',
    data: {
      reading: {
        passage: {
          id: passageId,
          work_id: 'work_1',
          title: 'Synthetic Book',
          attribution: 'J. Synthetic',
          location: 'Treatise.epub · page 42',
        },
        section: { id: 'sec_1', title: 'Chapter One' },
        blocks: [
          {
            id: 'b1',
            kind: 'paragraph',
            text: 'Copper birds gather beside the river.',
            selected: true,
            location: null,
            attribution: null,
          },
        ],
      },
      context: 3,
      saved: false,
      projects: makeProjects(),
      projects_error: '',
    },
  };
}

function renderReading(
  element: ReactNode,
  initialPage: UiPage,
  path: string,
  handler?: (url: string, fields: Fields) => Response | Promise<Response>,
) {
  const requests: { url: string; method: string; fields?: Fields }[] = [];
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = init?.method ?? 'GET';
      if (url === '/api/ui/bootstrap') return Response.json({ csrf: 'test-token' });
      if (method === 'POST') {
        const fields = (JSON.parse(String(init?.body)) as { fields: Fields }).fields;
        requests.push({ url, method, fields });
        return handler
          ? handler(url, fields)
          : Response.json({
              recorded: true,
              project_id: 'project_on',
              project_title: 'Ethics Midterm',
              work_record_enabled: true,
              scope: String(fields.scope ?? 'unit'),
              target_id: String(fields.target_id ?? ''),
              message: 'Marked reading unit “Chapter One” as read in “Ethics Midterm” (entry #2).',
              entry: { seq: 2, entry_type: 'reading_marked' },
            });
      }
      requests.push({ url, method });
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

beforeEach(() => {
  sessionStorage.clear();
});

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe('ProjectActivityBar and explicit Mark as read controls', () => {
  it('makes zero passive network calls on view and records reading unit only on explicit Mark as read click', async () => {
    const { requests } = renderReading(<UnitPage />, makeUnitPage(), '/units/unit_1');

    // Passive view triggers zero POST requests and mounts live regions upfront.
    expect(requests).toHaveLength(0);
    expect(screen.getAllByRole('status').length).toBeGreaterThanOrEqual(1);
    expect(screen.getByRole('alert')).toBeInTheDocument();
    expect(
      screen.queryByRole('button', { name: /Mark this reading unit as read/ }),
    ).not.toBeInTheDocument();

    // Selecting a disabled project clearly states nothing will be recorded and shows no Mark as read button.
    const picker = screen.getByLabelText('Active project');
    fireEvent.change(picker, { target: { value: 'project_off' } });
    expect(screen.getByText(/Project work record is off for “Personal Notes”/)).toBeInTheDocument();
    expect(
      screen.queryByRole('button', { name: /Mark this reading unit as read/ }),
    ).not.toBeInTheDocument();
    expect(requests).toHaveLength(0);

    // Selecting an enabled project offers unit-scoped Mark as read (never whole-book).
    fireEvent.change(picker, { target: { value: 'project_on' } });
    expect(screen.getByText(/this item only — never the whole book/)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Mark book as read/i })).not.toBeInTheDocument();

    const noteInput = screen.getByLabelText('Reading note (optional)');
    fireEvent.change(noteInput, { target: { value: 'Read for seminar discussion.' } });
    fireEvent.click(screen.getByRole('button', { name: 'Mark this reading unit as read' }));

    await waitFor(() =>
      expect(
        screen.getByText(
          /Marked reading unit “Chapter One” as read in “Ethics Midterm” \(entry #2\)\./,
        ),
      ).toBeInTheDocument(),
    );
    expect(noteInput).toHaveValue('');
    expect(requests).toEqual([
      {
        url: '/api/projects/project_on/work-record/mark-read',
        method: 'POST',
        fields: {
          scope: 'unit',
          target_id: 'unit_1',
          note: 'Read for seminar discussion.',
        },
      },
    ]);
  });

  it('announces 409 tamper errors in alert live region, preserves typed note, and clears stale sessionStorage IDs', async () => {
    sessionStorage.setItem('reading-room:active-project', 'project_archived_removed');
    const { requests } = renderReading(<PassagePage />, makePassagePage('p42'), '/read/p42', () =>
      Response.json(
        { error: 'Cannot record activity on a tampered Project work record.' },
        { status: 409 },
      ),
    );

    const picker = screen.getByLabelText('Active project');
    // Stale archived project ID must be cleared instead of silently held.
    await waitFor(() => expect(picker).toHaveValue(''));
    expect(sessionStorage.getItem('reading-room:active-project')).toBeNull();

    fireEvent.change(picker, { target: { value: 'project_on' } });
    const noteInput = screen.getByLabelText('Reading note (optional)');
    fireEvent.change(noteInput, { target: { value: 'Keep my note on error.' } });
    fireEvent.click(screen.getByRole('button', { name: 'Mark this passage as read' }));

    await waitFor(() =>
      expect(screen.getByRole('alert')).toHaveTextContent('tampered Project work record'),
    );
    expect(noteInput).toHaveValue('Keep my note on error.');
    expect(requests[0]?.fields).toEqual({
      scope: 'passage',
      target_id: 'p42',
      note: 'Keep my note on error.',
    });
  });

  it('supports explicit quotation verification on CitationPage and validates response boundaries strictly', async () => {
    const citationPage: UiPage = {
      page: 'unit_citation',
      title: 'Cite selected text',
      nav: 'books',
      data: {
        citation: {
          full_note: 'J. Synthetic, Synthetic Book, 42.',
          short_note: 'Synthetic, Book, 42.',
          bibliography: 'Synthetic, J. Synthetic Book.',
          warnings: [],
          locator: { type: 'page', value: '42', display: '42', verified: true },
        },
        scope: 'selection',
        target_id: 'sel_1',
        target_title: 'Chapter One',
        back_url: '/units/unit_1',
        multiple_components: false,
        locator: {},
        projects: makeProjects(),
        projects_error: '',
        message: '',
        page_witness: null,
        witness_saved: false,
        witness_revoked: false,
      },
    } as UiPage;

    const { requests } = renderReading(
      <CitationPage />,
      citationPage,
      '/cite/selection/sel_1',
      (_url, fields) =>
        Response.json({
          recorded: true,
          project_id: 'project_on',
          project_title: 'Ethics Midterm',
          work_record_enabled: true,
          scope: String(fields.scope),
          target_id: String(fields.target_id),
          message: 'Recorded verification of selection in “Ethics Midterm” (entry #3).',
          entry: { seq: 3, entry_type: 'quotation_verified' },
        }),
    );

    fireEvent.change(screen.getByLabelText('Active project'), {
      target: { value: 'project_on' },
    });
    fireEvent.change(screen.getByLabelText('Verification note (optional)'), {
      target: { value: 'Checked printed page 42.' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Record quotation verification' }));

    await waitFor(() =>
      expect(
        screen.getByText(/Recorded verification of selection in “Ethics Midterm” \(entry #3\)\./),
      ).toBeInTheDocument(),
    );
    expect(requests[0]).toEqual({
      url: '/api/projects/project_on/work-record/verify-quotation',
      method: 'POST',
      fields: {
        scope: 'selection',
        target_id: 'sel_1',
        note: 'Checked printed page 42.',
      },
    });
  });

  it('rejects malformed work-record activity API payloads at runtime boundary', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        if (String(input) === '/api/ui/bootstrap') return Response.json({ csrf: 'token-1' });
        // Outer object looks plausible, but required field `recorded` has wrong type.
        return Response.json({
          recorded: 'yes',
          project_id: 'project_on',
          work_record_enabled: true,
          scope: 'unit',
          target_id: 'unit_1',
          message: 'Malformed',
        });
      }),
    );

    await expect(
      apiWorkRecordActivity('/api/projects/project_on/work-record/mark-read', {
        scope: 'unit',
        target_id: 'unit_1',
      }),
    ).rejects.toThrow('Incomplete work-record response');

    // Outer fields match, but `recorded: true` with missing `entry` object must also reject.
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        if (String(input) === '/api/ui/bootstrap') return Response.json({ csrf: 'token-2' });
        return Response.json({
          recorded: true,
          project_id: 'project_on',
          work_record_enabled: true,
          scope: 'unit',
          target_id: 'unit_1',
          message: 'Missing entry payload',
          entry: null,
        });
      }),
    );

    await expect(
      apiWorkRecordActivity('/api/projects/project_on/work-record/mark-read', {
        scope: 'unit',
        target_id: 'unit_1',
      }),
    ).rejects.toThrow('Incomplete work-record response');
  });

  it('never forwards unverified preview locators on CitationPage and hides verification on multi-component passages', async () => {
    const unverifiedPreviewPage: UiPage = {
      page: 'citation',
      title: 'Cite this passage',
      nav: 'books',
      data: {
        citation: {
          full_note: 'J. Synthetic, Synthetic Book, 888.',
          short_note: 'Synthetic, Book, 888.',
          bibliography: 'Synthetic, J. Synthetic Book.',
          warnings: [],
          locator: {
            type: 'page',
            value: '888',
            display: '888',
            verified: false,
            origin: 'supplied_override',
          },
        },
        passage: {
          id: 'p1',
          work_id: 'work_1',
          title: 'Synthetic Book',
          location: 'Treatise.epub · page 42',
        },
        section: { id: 'sec_1', title: 'Chapter One' },
        locator: { type: 'page', value: '888', verified: false },
        locator_type: 'page',
        locator_value: '888',
        saved: false,
        segment_id: '',
        projects: makeProjects(),
        projects_error: '',
        message: '',
        page_witness: null,
        witness_saved: false,
        witness_revoked: false,
      },
    } as UiPage;

    const { requests, unmount } = renderReading(
      <CitationPage />,
      unverifiedPreviewPage,
      '/cite/p1?locator_type=page&locator_value=888',
    );

    fireEvent.change(screen.getByLabelText('Active project'), {
      target: { value: 'project_on' },
    });
    expect(screen.getByText(/previewing an unverified citation location/i)).toBeInTheDocument();
    expect(
      screen.queryByRole('button', { name: 'Record passage citation verification' }),
    ).not.toBeInTheDocument();
    expect(requests).toHaveLength(0);
    unmount();

    // Once the author verifies the preview with source evidence, verification is enabled and sends the verified locator.
    const verifiedPreviewPage: UiPage = {
      ...unverifiedPreviewPage,
      data: {
        ...unverifiedPreviewPage.data,
        locator: {
          type: 'page',
          value: '888',
          verified: true,
          evidence: 'Checked printed edition page 888.',
        },
        citation: {
          ...(unverifiedPreviewPage.data.citation as Record<string, unknown>),
          locator: {
            type: 'page',
            value: '888',
            display: '888',
            verified: true,
            origin: 'supplied_override',
          },
        },
      },
    } as UiPage;
    const verifiedRender = renderReading(
      <CitationPage />,
      verifiedPreviewPage,
      '/cite/p1?locator_type=page&locator_value=888',
      (_url, fields) =>
        Response.json({
          recorded: true,
          project_id: 'project_on',
          project_title: 'Ethics Midterm',
          work_record_enabled: true,
          scope: String(fields.scope),
          target_id: String(fields.target_id),
          message: 'Recorded verification of passage in “Ethics Midterm” (entry #4).',
          entry: { seq: 4, entry_type: 'quotation_verified' },
        }),
    );
    fireEvent.click(screen.getByRole('button', { name: 'Record passage citation verification' }));
    await waitFor(() => expect(verifiedRender.requests).toHaveLength(1));
    expect(verifiedRender.requests[0]?.fields).toEqual({
      scope: 'passage',
      target_id: 'p1',
      note: '',
      locator_type: 'page',
      locator_value: '888',
      locator_verified: 'yes',
      locator_evidence: 'Checked printed edition page 888.',
    });
    verifiedRender.unmount();

    // Multi-component passage hides verification button until a specific component is selected.
    const multiComponentPage: UiPage = {
      page: 'citation',
      title: 'Cite this passage',
      nav: 'books',
      data: {
        citation: {
          full_note: '',
          short_note: '',
          bibliography: '',
          warnings: [],
          component_citations: [
            {
              text_type: 'scripture',
              attribution: 'Biblical text',
              excerpt: 'Verse excerpt.',
              ready: false,
              missing_fields: [],
              review_fields: [],
              links: { local_citation: '/cite/p1?segment=seg1' },
            },
            {
              text_type: 'commentary',
              attribution: 'J. Synthetic',
              excerpt: 'Commentary excerpt.',
              ready: true,
              missing_fields: [],
              review_fields: [],
              links: { local_citation: '/cite/p1?segment=seg2' },
            },
          ],
        },
        passage: { id: 'p1', work_id: 'work_1', title: 'Synthetic Study Bible' },
        section: { id: 'sec_1', title: 'Chapter One' },
        locator: {},
        locator_type: '',
        locator_value: '',
        saved: false,
        segment_id: '',
        projects: makeProjects(),
        projects_error: '',
        message: '',
        page_witness: null,
        witness_saved: false,
        witness_revoked: false,
      },
    } as UiPage;

    renderReading(<CitationPage />, multiComponentPage, '/cite/p1');
    fireEvent.change(screen.getByLabelText('Active project'), {
      target: { value: 'project_on' },
    });
    expect(
      screen.queryByRole('button', { name: /Record passage citation verification/i }),
    ).not.toBeInTheDocument();
    expect(screen.getByText(/multiple separately credited components/i)).toBeInTheDocument();
  });

  it('persists initial and pre-ready URL ?project_id= to sessionStorage and preserves valid storage on invalid URL param', async () => {
    function ActiveProjectProbe({
      projects,
      ready,
    }: {
      projects: Record<string, unknown>[];
      ready: boolean;
    }) {
      const { activeProjectId, setActiveProjectId } = useActiveProject(projects, ready);
      return (
        <div>
          <span data-testid="active-id">{activeProjectId}</span>
          <button type="button" onClick={() => setActiveProjectId('project_off')}>
            Choose off
          </button>
        </div>
      );
    }

    // 1. Initial valid URL ?project_id= when sessionStorage is empty persists immediately on ready=true.
    const router1 = createMemoryRouter(
      [{ path: '*', element: <ActiveProjectProbe projects={makeProjects()} ready /> }],
      { initialEntries: ['/selections/sel_1?action=cite&project_id=project_on'] },
    );
    const view1 = render(<RouterProvider router={router1} />);
    await waitFor(() =>
      expect(sessionStorage.getItem('reading-room:active-project')).toBe('project_on'),
    );
    expect(screen.getByTestId('active-id')).toHaveTextContent('project_on');
    // Subsequent explicit user choice is NOT overwritten by the unchanged URL param.
    fireEvent.click(screen.getByRole('button', { name: 'Choose off' }));
    expect(screen.getByTestId('active-id')).toHaveTextContent('project_off');
    expect(sessionStorage.getItem('reading-room:active-project')).toBe('project_off');
    view1.unmount();

    // 2. URL ?project_id= arriving while ready=false persists once ready flips to true.
    sessionStorage.clear();
    function DelayedReadyWrapper() {
      const [ready, setReady] = useStateReact(false);
      return (
        <>
          <button type="button" onClick={() => setReady(true)}>
            Finish loading projects
          </button>
          <ActiveProjectProbe projects={ready ? makeProjects() : []} ready={ready} />
        </>
      );
    }
    const router2 = createMemoryRouter([{ path: '*', element: <DelayedReadyWrapper /> }], {
      initialEntries: ['/metadata/work_1?project_id=project_on'],
    });
    const view2 = render(<RouterProvider router={router2} />);
    expect(screen.getByTestId('active-id')).toHaveTextContent('');
    fireEvent.click(screen.getByRole('button', { name: 'Finish loading projects' }));
    await waitFor(() =>
      expect(sessionStorage.getItem('reading-room:active-project')).toBe('project_on'),
    );
    expect(screen.getByTestId('active-id')).toHaveTextContent('project_on');
    view2.unmount();

    // 3. Invalid/archived URL ?project_id=bad does NOT wipe a valid stored sessionStorage project.
    sessionStorage.setItem('reading-room:active-project', 'project_on');
    const router3 = createMemoryRouter(
      [{ path: '*', element: <ActiveProjectProbe projects={makeProjects()} ready /> }],
      { initialEntries: ['/units/unit_1?project_id=project_archived'] },
    );
    render(<RouterProvider router={router3} />);
    await waitFor(() => expect(screen.getByTestId('active-id')).toHaveTextContent('project_on'));
    expect(sessionStorage.getItem('reading-room:active-project')).toBe('project_on');
  });

  it('aborts in-flight mark-read requests on project switch or unmount without announcing errors and guards double-submit', async () => {
    const signals: AbortSignal[] = [];
    let postCount = 0;
    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url === '/api/ui/bootstrap') {
          return Promise.resolve(Response.json({ csrf: 'test-token' }));
        }
        if (init?.method === 'POST') {
          postCount += 1;
          if (init.signal) signals.push(init.signal);
          return new Promise<Response>((_resolve, reject) => {
            init.signal?.addEventListener('abort', () => {
              reject(new DOMException('The request was aborted.', 'AbortError'));
            });
          });
        }
        return Promise.resolve(Response.json(makeUnitPage()));
      }),
    );

    const client = new QueryClient({
      defaultOptions: {
        queries: { staleTime: Infinity, retry: false },
        mutations: { retry: false },
      },
    });
    client.setQueryData(pageKey('/units/unit_1'), makeUnitPage());
    const router = createMemoryRouter([{ path: '*', element: <UnitPage /> }], {
      initialEntries: ['/units/unit_1'],
    });
    const { unmount } = render(
      <QueryClientProvider client={client}>
        <RouterProvider router={router} />
      </QueryClientProvider>,
    );

    const picker = screen.getByLabelText('Active project');
    fireEvent.change(picker, { target: { value: 'project_on' } });
    const submitBtn = screen.getByRole('button', { name: 'Mark this reading unit as read' });

    // Double-click while in flight should only dispatch a single POST.
    fireEvent.click(submitBtn);
    fireEvent.click(submitBtn);
    await waitFor(() => expect(postCount).toBe(1));
    expect(signals[0]?.aborted).toBe(false);

    // Switching projects aborts the in-flight request cleanly with no alert announced.
    fireEvent.change(picker, { target: { value: 'project_off' } });
    await waitFor(() => expect(signals[0]?.aborted).toBe(true));
    expect(screen.getByRole('alert')).toHaveTextContent('');

    // Switching back and unmounting while a second POST is in flight also aborts cleanly.
    fireEvent.change(picker, { target: { value: 'project_on' } });
    fireEvent.click(screen.getByRole('button', { name: 'Mark this reading unit as read' }));
    await waitFor(() => expect(postCount).toBe(2));
    expect(signals[1]?.aborted).toBe(false);
    unmount();
    expect(signals[1]?.aborted).toBe(true);
  });

  it('preserves user note edits typed while a mark-read request is in flight', async () => {
    let resolvePost!: (response: Response) => void;
    const { requests } = renderReading(<UnitPage />, makeUnitPage(), '/units/unit_1', () => {
      return new Promise<Response>((resolve) => {
        resolvePost = resolve;
      });
    });

    fireEvent.change(screen.getByLabelText('Active project'), {
      target: { value: 'project_on' },
    });
    const noteInput = screen.getByLabelText('Reading note (optional)');
    fireEvent.change(noteInput, { target: { value: 'First submitted note' } });
    fireEvent.click(screen.getByRole('button', { name: 'Mark this reading unit as read' }));

    await waitFor(() => expect(requests).toHaveLength(1));
    // User edits the note while the first POST is still in flight.
    fireEvent.change(noteInput, { target: { value: 'Newer in-flight draft note' } });

    resolvePost(
      Response.json({
        recorded: true,
        project_id: 'project_on',
        project_title: 'Ethics Midterm',
        work_record_enabled: true,
        scope: 'unit',
        target_id: 'unit_1',
        message: 'Marked reading unit “Chapter One” as read in “Ethics Midterm” (entry #2).',
        entry: { seq: 2, entry_type: 'reading_marked' },
      }),
    );

    await waitFor(() =>
      expect(
        screen.getByText(/Marked reading unit “Chapter One” as read in “Ethics Midterm”/),
      ).toBeInTheDocument(),
    );
    // Newer note typed mid-request MUST remain intact instead of being wiped.
    expect(noteInput).toHaveValue('Newer in-flight draft note');
  });

  it('surfaces explicit projects_error on CitationPage without pretending choices are empty', () => {
    const errorMessage =
      'Project choices could not be loaded from the private projects store. You can still read this source and save an unlinked research note, or check Courses & projects before linking this note to a Project.';
    const degradedCitationPage: UiPage = {
      page: 'citation',
      title: 'Cite this passage',
      nav: 'books',
      data: {
        citation: {
          full_note: 'J. Synthetic, Synthetic Book, 42.',
          short_note: 'Synthetic, Book, 42.',
          bibliography: 'Synthetic, J. Synthetic Book.',
          warnings: [],
          locator: { type: 'page', value: '42', display: '42', verified: true },
        },
        passage: {
          id: 'p1',
          work_id: 'work_1',
          title: 'Synthetic Book',
          location: 'Treatise.epub · page 42',
        },
        section: { id: 'sec_1', title: 'Chapter One' },
        locator: {},
        locator_type: '',
        locator_value: '',
        saved: false,
        segment_id: '',
        projects: [],
        projects_error: errorMessage,
        message: '',
        page_witness: null,
        witness_saved: false,
        witness_revoked: false,
      },
    } as UiPage;

    renderReading(<CitationPage />, degradedCitationPage, '/cite/p1');
    expect(screen.getByText(errorMessage)).toBeInTheDocument();
    expect(screen.queryByText(/No active projects yet/i)).not.toBeInTheDocument();
    expect(
      screen.queryByRole('button', { name: /Record passage citation verification/i }),
    ).not.toBeInTheDocument();
  });

  it('hides Record quotation verification on mixed multi-component selections and explains why', () => {
    sessionStorage.setItem('reading-room:active-project', 'project_on');
    const mixedSelectionPage: UiPage = {
      page: 'unit_citation',
      title: 'Cite selected text',
      nav: 'books',
      data: {
        scope: 'selection',
        target_id: 'sel_mixed_1',
        target_title: 'Chapter One',
        back_url: '/units/unit_1',
        multiple_components: true,
        citation: {
          metadata_scope: 'mixed',
          full_note: '',
          short_note: '',
          bibliography: '',
          quotation: 'Opening heading and first sentence.',
          warnings: ['The selected text crosses distinct citation scopes.'],
          locator: { type: null, value: null, display: '', verified: false },
          component_citations: [
            {
              segment_id: 'seg_1',
              text_type: 'editorial',
              full_note: 'Editorial Heading.',
              short_note: 'Heading.',
              bibliography: 'Heading.',
              warnings: [],
            },
            {
              segment_id: 'seg_2',
              text_type: 'prose',
              full_note: 'J. Synthetic, Synthetic Book, 42.',
              short_note: 'Synthetic, 42.',
              bibliography: 'Synthetic, J.',
              warnings: [],
            },
          ],
        },
        locator: {},
        locator_type: '',
        locator_value: '',
        projects: makeProjects(),
        projects_error: '',
        message: '',
        page_witness: null,
        witness_saved: false,
        witness_revoked: false,
      },
    } as UiPage;

    renderReading(<CitationPage />, mixedSelectionPage, '/cite/selection/sel_mixed_1');
    expect(
      screen.getByText(/spans multiple separately credited source components/i),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole('button', { name: /Record quotation verification/i }),
    ).not.toBeInTheDocument();
  });

  it('clears draft note and aborts in-flight verification when switching passage segments', async () => {
    const signals: (AbortSignal | undefined)[] = [];
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url === '/api/ui/bootstrap') return Response.json({ csrf: 'tok-seg' });
        if (init?.method === 'POST') {
          signals.push(init.signal ?? undefined);
          return new Promise<Response>((_resolve, reject) => {
            init.signal?.addEventListener('abort', () => {
              reject(new DOMException('The operation was aborted.', 'AbortError'));
            });
          });
        }
        return Response.json({});
      }),
    );

    const { ProjectActivityBar } = await import('./ProjectActivityBar');
    function Harness() {
      const [segmentId, setSegmentId] = useStateReact('seg_1');
      const [activeProjectId, setActiveProjectId] = useStateReact('project_on');
      return (
        <>
          <button type="button" onClick={() => setSegmentId('seg_2')}>
            Switch segment
          </button>
          <ProjectActivityBar
            mode="verify"
            scope="passage"
            targetId="p1"
            targetLabel="Chapter One"
            projects={makeProjects()}
            activeProjectId={activeProjectId}
            onSelectProject={setActiveProjectId}
            locatorFields={{ segmentId }}
          />
        </>
      );
    }

    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const router = createMemoryRouter([{ path: '*', element: <Harness /> }], {
      initialEntries: ['/cite/p1?segment=seg_1'],
    });
    render(
      <QueryClientProvider client={client}>
        <RouterProvider router={router} />
      </QueryClientProvider>,
    );

    const noteInput = screen.getByLabelText('Verification note (optional)');
    fireEvent.change(noteInput, { target: { value: 'Segment 1 draft note' } });
    fireEvent.click(screen.getByRole('button', { name: 'Record passage citation verification' }));
    await waitFor(() => expect(signals).toHaveLength(1));
    expect(signals[0]?.aborted).toBe(false);

    fireEvent.click(screen.getByRole('button', { name: 'Switch segment' }));
    await waitFor(() => expect(signals[0]?.aborted).toBe(true));
    expect(noteInput).toHaveValue('');
    expect(screen.getByRole('alert')).toHaveTextContent('');
  });

  it('omits block-ordinal passage locations from scope badge and aborts verification when previewed locator changes', async () => {
    const ordinalPassage = makePassagePage('p_ord');
    const reading = ordinalPassage.data.reading as Record<string, unknown>;
    const passage = reading.passage as Record<string, unknown>;
    passage.location = 'Chapter 1 (block 12)';

    const { unmount } = renderReading(<PassagePage />, ordinalPassage, '/read/p_ord');
    const activityBar = within(screen.getByRole('region', { name: 'Work-record context' }));
    fireEvent.change(activityBar.getByLabelText('Active project'), {
      target: { value: 'project_on' },
    });
    expect(activityBar.getByText(/Exact scope:/i)).toBeInTheDocument();
    expect(activityBar.queryByText(/block 12/i)).not.toBeInTheDocument();
    unmount();

    const signals: (AbortSignal | undefined)[] = [];
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url === '/api/ui/bootstrap') return Response.json({ csrf: 'tok-loc' });
        if (init?.method === 'POST') {
          signals.push(init.signal ?? undefined);
          return new Promise<Response>((_resolve, reject) => {
            init.signal?.addEventListener('abort', () => {
              reject(new DOMException('The operation was aborted.', 'AbortError'));
            });
          });
        }
        return Response.json({});
      }),
    );

    const { ProjectActivityBar } = await import('./ProjectActivityBar');
    function LocatorHarness() {
      const [pageValue, setPageValue] = useStateReact('42');
      const [activeProjectId, setActiveProjectId] = useStateReact('project_on');
      return (
        <>
          <button type="button" onClick={() => setPageValue('43')}>
            Change preview locator
          </button>
          <ProjectActivityBar
            mode="verify"
            scope="passage"
            targetId="p1"
            targetLabel="Chapter One"
            projects={makeProjects()}
            activeProjectId={activeProjectId}
            onSelectProject={setActiveProjectId}
            locatorFields={{
              locatorType: 'page',
              locatorValue: pageValue,
              locatorVerified: true,
              locatorEvidence: `Checked page ${pageValue}.`,
            }}
          />
        </>
      );
    }

    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const router = createMemoryRouter([{ path: '*', element: <LocatorHarness /> }], {
      initialEntries: ['/cite/p1'],
    });
    render(
      <QueryClientProvider client={client}>
        <RouterProvider router={router} />
      </QueryClientProvider>,
    );

    fireEvent.click(screen.getByRole('button', { name: 'Record passage citation verification' }));
    await waitFor(() => expect(signals).toHaveLength(1));
    expect(signals[0]?.aborted).toBe(false);

    fireEvent.click(screen.getByRole('button', { name: 'Change preview locator' }));
    await waitFor(() => expect(signals[0]?.aborted).toBe(true));
    expect(screen.getByRole('alert')).toHaveTextContent('');
  });

  it('keeps stored Project ID distinct as unresolved on degraded first load and hides verify controls for mixed selections, multi-component units, and unverified locator previews', async () => {
    // 1. Degraded first load with stored sessionStorage project keeps unresolvedProjectId distinct from validatedProjectId.
    sessionStorage.setItem('reading-room:active-project', 'project_on');
    function DegradedProbe({
      projects,
      ready,
      degraded,
    }: {
      projects: Record<string, unknown>[];
      ready: boolean;
      degraded: boolean;
    }) {
      const { activeProjectId, validatedProjectId, unresolvedProjectId, setActiveProjectId } =
        useActiveProject(projects, ready, degraded);
      return (
        <div>
          <span data-testid="active">{activeProjectId}</span>
          <span data-testid="validated">{validatedProjectId}</span>
          <span data-testid="unresolved">{unresolvedProjectId}</span>
          <button type="button" onClick={() => setActiveProjectId('')}>
            Clear project
          </button>
        </div>
      );
    }
    const router1 = createMemoryRouter(
      [{ path: '*', element: <DegradedProbe projects={[]} ready={false} degraded /> }],
      { initialEntries: ['/units/unit_1'] },
    );
    const view1 = render(<RouterProvider router={router1} />);
    expect(screen.getByTestId('active')).toHaveTextContent('project_on');
    expect(screen.getByTestId('validated')).toHaveTextContent('');
    expect(screen.getByTestId('unresolved')).toHaveTextContent('project_on');
    fireEvent.click(screen.getByRole('button', { name: 'Clear project' }));
    expect(screen.getByTestId('active')).toHaveTextContent('');
    expect(screen.getByTestId('unresolved')).toHaveTextContent('');
    expect(sessionStorage.getItem('reading-room:active-project')).toBeNull();
    view1.unmount();

    // 2. SelectionPage with multiple_components=true hides verify button and shows component guidance.
    sessionStorage.setItem('reading-room:active-project', 'project_on');
    const mixedSelectionPage: UiPage = {
      page: 'selection',
      title: 'Review selected text',
      nav: 'books',
      data: {
        action: 'cite',
        saved: false,
        multiple_components: true,
        selection: {
          id: 'sel_mixed',
          unit_id: 'unit_1',
          work_id: 'work_1',
          title: 'Mixed Anthology Selection',
          quotation: 'Heading and body across two components.',
          available: true,
        },
        projects: makeProjects(),
        projects_error: '',
      },
    };
    const selView = renderReading(<SelectionPage />, mixedSelectionPage, '/selections/sel_mixed');
    expect(
      screen.getByText(/spans multiple separately credited source components/i),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole('button', { name: /Record quotation verification/i }),
    ).not.toBeInTheDocument();
    selView.unmount();

    // 3. CitationPage with unverified locator preview disables/hides verify action so it cannot record a different source locator.
    const unverifiedPreviewPage: UiPage = {
      page: 'citation',
      title: 'Cite this passage',
      nav: 'books',
      data: {
        passage: {
          id: 'p_1',
          work_id: 'work_1',
          title: 'Test Book',
          attribution: 'J. Synthetic',
          location: 'Test.epub · page 42',
        },
        section: { id: 'sec_1', title: 'Chapter One' },
        segment_id: '',
        locator: { type: 'page', value: '888', verified: false, evidence: '' },
        locator_type: 'page',
        locator_value: '888',
        citation: {
          full_note: 'J. Synthetic, Test Book, 888.',
          short_note: 'Synthetic, Test Book, 888.',
          bibliography: 'Synthetic, J. Test Book.',
          locator: {
            type: 'page',
            value: '888',
            display: '888',
            origin: 'supplied_override',
            verified: false,
          },
          component_citations: [],
          warnings: [],
          missing_fields: [],
          review_fields: [],
        },
        saved: false,
        projects: makeProjects(),
        projects_error: '',
        message: '',
        page_witness: null,
        witness_saved: false,
        witness_revoked: false,
      },
    };
    const previewView = renderReading(<CitationPage />, unverifiedPreviewPage, '/cite/p_1');
    expect(screen.getByText(/previewing an unverified citation location/i)).toBeInTheDocument();
    expect(
      screen.queryByRole('button', { name: /Record passage citation verification/i }),
    ).not.toBeInTheDocument();
    previewView.unmount();

    // 4. CitationPage for a multi-component reading unit hides verify button and shows component guidance.
    const multiUnitCitePage: UiPage = {
      page: 'unit_citation',
      title: 'Cite this reading unit',
      nav: 'books',
      data: {
        scope: 'unit',
        target_id: 'unit_multi',
        target_title: 'Anthology Chapter',
        back_url: '/units/unit_multi',
        multiple_components: true,
        locator: {},
        locator_type: '',
        locator_value: '',
        citation: {
          full_note: 'Anthology Volume, 12.',
          short_note: 'Anthology Volume, 12.',
          bibliography: 'Anthology Volume.',
          locator: {
            type: 'page',
            value: '12',
            display: '12',
            origin: 'source_page_markers',
            verified: true,
          },
          component_citations: [],
          warnings: [],
          missing_fields: [],
          review_fields: [],
        },
        projects: makeProjects(),
        projects_error: '',
        message: '',
        page_witness: null,
        witness_saved: false,
        witness_revoked: false,
      },
    };
    renderReading(<CitationPage />, multiUnitCitePage, '/cite/unit/unit_multi');
    expect(screen.getByText(/contains separately credited source components/i)).toBeInTheDocument();
    expect(
      screen.queryByRole('button', { name: /Record reading-unit citation verification/i }),
    ).not.toBeInTheDocument();
  });
});
