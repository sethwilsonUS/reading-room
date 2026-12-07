import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { createMemoryRouter, RouterProvider } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { ReactNode } from 'react';
import { pageKey, type Fields, type UiPage } from '../api';
import { HistoryPage } from './AdminPages';
import { CourseDetailPage, ProjectDetailPage, ProjectsIndexPage } from './ProjectsPages';
import { PassagePage } from './ReadingPages';

function renderPage(
  element: ReactNode,
  page: UiPage,
  path: string,
  post?: (path: string, fields: Fields) => Response,
) {
  const requests: { path: string; fields: Fields }[] = [];
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input) === '/api/ui/bootstrap') return Response.json({ csrf: 'test-token' });
      if (init?.method === 'POST') {
        const fields = (JSON.parse(String(init.body)) as { fields: Fields }).fields;
        requests.push({ path: String(input), fields });
        return post?.(String(input), fields) ?? Response.json(page);
      }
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

describe('Courses and Projects pages', () => {
  it('mounts polite and assertive live regions upfront, creates a Course, and keeps inputs on error', async () => {
    const emptyPage: UiPage = {
      page: 'projects',
      title: 'Courses and projects',
      nav: 'projects',
      data: {
        courses: [],
        projects: [],
        active_courses: [],
        course_chats_by_course: {},
        course_chats_unavailable: false,
        course_chats_error: '',
        show_archived: false,
        message: '',
        error: '',
      },
    };
    let attempt = 0;
    const { requests } = renderPage(
      <ProjectsIndexPage />,
      emptyPage,
      '/projects',
      (_path, fields) => {
        attempt += 1;
        if (attempt === 1) {
          return Response.json({ error: 'Course term is required.' }, { status: 400 });
        }
        const created = {
          id: 'course_abc',
          term: String(fields.term),
          title: String(fields.title),
          ai_policy: String(fields.syllabus_ai_statement ?? fields.ai_policy ?? ''),
          syllabus_ai_statement: String(fields.syllabus_ai_statement ?? fields.ai_policy ?? ''),
          citation_style: String(fields.citation_style ?? 'chicago_18'),
          reading_count: 0,
          project_count: 0,
          archived: false,
        };
        return Response.json({
          ...emptyPage,
          data: {
            ...emptyPage.data,
            courses: [created],
            active_courses: [created],
            message: `Created course “${created.title}” (${created.term}).`,
          },
        });
      },
    );

    // Permanently mounted live regions exist before the first interaction.
    expect(screen.getByRole('status')).toBeInTheDocument();
    expect(screen.getByRole('alert')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Create a course' }));
    fireEvent.change(screen.getByLabelText('Term'), { target: { value: 'Spring 2027' } });
    fireEvent.change(screen.getByLabelText('Course title'), {
      target: { value: 'Introduction to Ethics' },
    });
    fireEvent.change(screen.getByLabelText(/Syllabus AI statement/), {
      target: { value: 'Keep timestamped work records.' },
    });

    // First submit returns 400: alert announces error and keeps typed values intact.
    fireEvent.click(screen.getByRole('button', { name: 'Create course' }));
    await waitFor(() =>
      expect(screen.getByRole('alert')).toHaveTextContent('Course term is required.'),
    );
    expect(screen.getByLabelText('Course title')).toHaveValue('Introduction to Ethics');
    expect(screen.getByLabelText(/Syllabus AI statement/)).toHaveValue(
      'Keep timestamped work records.',
    );

    // Second submit succeeds: polite status announces result and clears inputs.
    fireEvent.click(screen.getByRole('button', { name: 'Create course' }));
    await waitFor(() =>
      expect(screen.getByRole('status')).toHaveTextContent(
        'Created course “Introduction to Ethics” (Spring 2027).',
      ),
    );
    expect(screen.getByRole('link', { name: 'Introduction to Ethics' })).toHaveAttribute(
      'href',
      '/courses/course_abc',
    );
    expect(requests).toHaveLength(2);
  });

  it('falls back from a stale archived parent option to standalone when creating a project', async () => {
    const course = {
      id: 'course_1',
      term: 'Spring 2027',
      title: 'Ethics',
      ai_policy: '',
      reading_count: 0,
      project_count: 0,
      archived: false,
    };
    const initial: UiPage = {
      page: 'projects',
      title: 'Courses and projects',
      nav: 'projects',
      data: {
        courses: [course],
        projects: [],
        active_courses: [course],
        course_chats_by_course: {},
        course_chats_unavailable: false,
        course_chats_error: '',
        show_archived: false,
        message: '',
        error: '',
      },
    };
    const { requests } = renderPage(<ProjectsIndexPage />, initial, '/projects', (path, fields) => {
      if (path.endsWith('/archive')) {
        return Response.json({
          ...initial,
          data: {
            ...initial.data,
            courses: [],
            active_courses: [],
            message: 'Archived course “Ethics”.',
          },
        });
      }
      return Response.json({
        ...initial,
        data: {
          ...initial.data,
          courses: [],
          active_courses: [],
          projects: [
            {
              id: 'project_new',
              title: String(fields.title),
              parent_type: null,
              parent_id: null,
              parent_title: '',
              parent_term: '',
              archived: false,
            },
          ],
          message: `Created project “${String(fields.title)}”.`,
        },
      });
    });

    fireEvent.click(screen.getByRole('button', { name: 'Create a project' }));
    const parentSelect = screen.getByLabelText('Course (optional)');
    const workRecordCheckbox = screen.getByRole('checkbox', {
      name: 'Keep a work record for this project?',
    });
    expect(workRecordCheckbox).not.toBeChecked();
    fireEvent.change(parentSelect, { target: { value: 'course:course_1' } });
    expect(parentSelect).toHaveValue('course:course_1');
    expect(workRecordCheckbox).toBeChecked();

    // Archiving the selected course removes it from active_courses; select and checkbox fall back cleanly.
    fireEvent.click(screen.getByRole('button', { name: 'Archive Ethics' }));
    await waitFor(() =>
      expect(screen.getByRole('status')).toHaveTextContent('Archived course “Ethics”.'),
    );
    expect(parentSelect).toHaveValue('standalone');
    expect(workRecordCheckbox).not.toBeChecked();

    fireEvent.change(screen.getByLabelText('Project title'), {
      target: { value: 'Standalone Draft' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Create project' }));
    await waitFor(() => expect(requests).toHaveLength(2));
    expect(requests[1].fields.parent).toBe('standalone');
    expect(requests[1].fields.work_record_enabled).toBe('default');
  });

  it('keeps keyboard focus on the submit button via aria-disabled during in-flight and failed detail saves', async () => {
    const coursePage: UiPage = {
      page: 'course',
      title: 'Ethics (Spring 2027)',
      nav: 'projects',
      data: {
        course: {
          id: 'course_1',
          term: 'Spring 2027',
          title: 'Ethics',
          ai_policy: '',
          archived: false,
          reading_list: [],
        },
        projects: [],
        course_chats: [],
        linked_course_chats: [],
        course_chat_retention: null,
        course_chats_unavailable: false,
        course_chats_error: '',
        message: '',
        error: '',
      },
    };
    let resolvePost!: (response: Response) => void;
    const pending = new Promise<Response>((resolve) => {
      resolvePost = resolve;
    });
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        if (String(input) === '/api/ui/bootstrap') return Response.json({ csrf: 'test-token' });
        if (init?.method === 'POST') return pending;
        return Response.json(coursePage);
      }),
    );
    const client = new QueryClient({
      defaultOptions: {
        queries: { staleTime: Infinity, retry: false },
        mutations: { retry: false },
      },
    });
    client.setQueryData(pageKey('/courses/course_1'), coursePage);
    const router = createMemoryRouter([{ path: '*', element: <CourseDetailPage /> }], {
      initialEntries: ['/courses/course_1'],
    });
    render(
      <QueryClientProvider client={client}>
        <RouterProvider router={router} />
      </QueryClientProvider>,
    );

    const saveButton = screen.getByRole('button', { name: 'Save course details' });
    saveButton.focus();
    fireEvent.click(saveButton);
    await waitFor(() => expect(saveButton).toHaveAttribute('aria-disabled', 'true'));
    expect(saveButton).not.toBeDisabled();
    expect(saveButton).toHaveFocus();

    resolvePost(Response.json({ error: 'Course term is required.' }, { status: 400 }));
    await waitFor(() =>
      expect(screen.getByRole('alert')).toHaveTextContent('Course term is required.'),
    );
    expect(saveButton).toHaveAttribute('aria-disabled', 'false');
    expect(saveButton).toHaveFocus();
  });

  it('renders a single alert region when loading a missing course fails', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        Response.json({ error: 'That course is not in the current library.' }, { status: 404 }),
      ),
    );
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    const router = createMemoryRouter([{ path: '*', element: <CourseDetailPage /> }], {
      initialEntries: ['/courses/course_missing'],
    });
    render(
      <QueryClientProvider client={client}>
        <RouterProvider router={router} />
      </QueryClientProvider>,
    );

    await waitFor(() =>
      expect(screen.getByText('That course is not in the current library.')).toBeInTheDocument(),
    );
    expect(screen.getAllByRole('alert')).toHaveLength(1);
    expect(screen.getAllByText('That course is not in the current library.')).toHaveLength(1);
    expect(screen.getByRole('button', { name: 'Try again' })).toBeInTheDocument();
  });

  it('asks whether to keep a work record on project creation with plain-language explanation and live announcements', async () => {
    const course = {
      id: 'course_1',
      term: 'Spring 2027',
      title: 'Ethics',
      ai_policy: '',
      reading_count: 0,
      project_count: 0,
      archived: false,
    };
    const courseTwo = {
      id: 'course_2',
      term: 'Fall 2027',
      title: 'Church History',
      ai_policy: '',
      reading_count: 0,
      project_count: 0,
      archived: false,
    };
    const initial: UiPage = {
      page: 'projects',
      title: 'Courses and projects',
      nav: 'projects',
      data: {
        courses: [course, courseTwo],
        projects: [],
        active_courses: [course, courseTwo],
        course_chats_by_course: {},
        course_chats_unavailable: false,
        course_chats_error: '',
        show_archived: false,
        message: '',
        error: '',
      },
    };
    const { container, requests } = renderPage(
      <ProjectsIndexPage />,
      initial,
      '/projects',
      (_path, fields) =>
        Response.json({
          ...initial,
          data: {
            ...initial.data,
            projects: [
              {
                id: 'project_new',
                title: String(fields.title),
                parent_type: String(fields.parent ?? '').startsWith('course:') ? 'course' : null,
                parent_id: String(fields.parent ?? '').startsWith('course:')
                  ? String(fields.parent).replace(/^course:/, '')
                  : null,
                parent_title: fields.parent === 'course:course_2' ? 'Church History' : 'Ethics',
                parent_term: fields.parent === 'course:course_2' ? 'Fall 2027' : 'Spring 2027',
                work_record_enabled:
                  fields.work_record_enabled === 'true' ||
                  (String(fields.parent ?? '').startsWith('course:') &&
                    fields.work_record_enabled !== 'false'),
                archived: false,
              },
            ],
            message: `Created project “${String(fields.title)}” (work record ${
              fields.work_record_enabled === 'true' ? 'on' : 'off'
            }).`,
          },
        }),
    );

    expect(screen.queryByRole('button', { name: /series/i })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Create a project' }));

    const checkbox = screen.getByRole('checkbox', {
      name: 'Keep a work record for this project?',
    });
    expect(checkbox).not.toBeChecked();
    const describedById = checkbox.getAttribute('aria-describedby');
    expect(describedById).toBeTruthy();
    const hint = describedById ? document.getElementById(describedById) : null;
    expect(hint?.textContent).toMatch(/dated record of your reading, notes, and AI assistance/i);

    const promptLiveRegion = container.querySelector(
      '.project-work-record-prompt [aria-live="polite"]',
    );
    expect(promptLiveRegion).not.toBeNull();

    // Toggling on updates checkbox state and announces the change politely.
    fireEvent.click(checkbox);
    expect(checkbox).toBeChecked();
    await waitFor(() =>
      expect(promptLiveRegion).toHaveTextContent('Work record will be kept for this project.'),
    );

    // Submitting a standalone project with checkbox checked sends explicit 'true'.
    fireEvent.change(screen.getByLabelText('Project title'), {
      target: { value: 'Tracked Essay' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Create project' }));
    await waitFor(() =>
      expect(screen.getByRole('status')).toHaveTextContent(
        'Created project “Tracked Essay” (work record on).',
      ),
    );
    expect(requests[0].fields).toMatchObject({
      title: 'Tracked Essay',
      parent: 'standalone',
      work_record_enabled: 'true',
    });

    // After submit, panel closes cleanly; reopening resets back to standalone default (off).
    fireEvent.click(screen.getByRole('button', { name: 'Create a project' }));
    expect(checkbox).not.toBeChecked();

    // Selecting a Course defaults the checkbox ON and announces the course default.
    fireEvent.change(screen.getByLabelText('Course (optional)'), {
      target: { value: 'course:course_1' },
    });
    expect(checkbox).toBeChecked();
    await waitFor(() =>
      expect(promptLiveRegion).toHaveTextContent(
        'Course project selected. Work record is on by default.',
      ),
    );

    // Turning it off explicitly on Course A and switching to Course B preserves the opt-out.
    fireEvent.click(checkbox);
    expect(checkbox).not.toBeChecked();
    fireEvent.change(screen.getByLabelText('Course (optional)'), {
      target: { value: 'course:course_2' },
    });
    expect(checkbox).not.toBeChecked();
    await waitFor(() =>
      expect(promptLiveRegion).toHaveTextContent(
        'Course changed. Work record will stay off for this project.',
      ),
    );

    fireEvent.change(screen.getByLabelText('Project title'), {
      target: { value: 'Paused Course Draft' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Create project' }));
    await waitFor(() => expect(requests).toHaveLength(2));
    expect(requests[1].fields).toMatchObject({
      title: 'Paused Course Draft',
      parent: 'course:course_2',
      work_record_enabled: 'false',
    });
  });

  it('supports inline rename and archiving with announced status and escaped content', async () => {
    const initial: UiPage = {
      page: 'projects',
      title: 'Courses and projects',
      nav: 'projects',
      data: {
        courses: [],
        projects: [
          {
            id: 'project_1',
            title: 'Study <script>x</script>',
            description: 'Formerly in series: Weekly Study',
            parent_type: null,
            parent_id: null,
            parent_title: '',
            parent_term: '',
            archived: false,
          },
        ],
        active_courses: [],
        course_chats_by_course: {},
        course_chats_unavailable: false,
        course_chats_error: '',
        show_archived: false,
        message: '',
        error: '',
      },
    };
    const { container, requests } = renderPage(
      <ProjectsIndexPage />,
      initial,
      '/projects',
      (path, fields) => {
        if (path.endsWith('/update')) {
          return Response.json({
            ...initial,
            data: {
              ...initial.data,
              projects: [
                {
                  id: 'project_1',
                  title: String(fields.title),
                  description: 'Formerly in series: Weekly Study',
                  parent_type: null,
                  parent_id: null,
                  parent_title: '',
                  parent_term: '',
                  archived: false,
                },
              ],
              message: `Renamed project to “${String(fields.title)}”.`,
            },
          });
        }
        return Response.json({
          ...initial,
          data: {
            ...initial.data,
            projects: [],
            message: 'Archived project “Weekly Study”.',
          },
        });
      },
    );

    expect(container.querySelector('script')).toBeNull();
    expect(screen.getByText('Formerly in series: Weekly Study')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Rename Study <script>x</script>' }));
    const renameInput = screen.getByLabelText('New title for Study <script>x</script>');
    fireEvent.change(renameInput, { target: { value: 'Weekly Study' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save name' }));
    await waitFor(() =>
      expect(screen.getByRole('status')).toHaveTextContent('Renamed project to “Weekly Study”.'),
    );

    fireEvent.click(screen.getByRole('button', { name: 'Archive Weekly Study' }));
    await waitFor(() =>
      expect(screen.getByRole('status')).toHaveTextContent('Archived project “Weekly Study”.'),
    );
    expect(requests.map((r) => r.path)).toEqual([
      '/api/ui/projects/project_1/update',
      '/api/ui/projects/project_1/archive',
    ]);
  });

  it('manages Course AI policy and reading list entries with required/recommended fields', async () => {
    const coursePage: UiPage = {
      page: 'course',
      title: 'Ethics (Spring 2027)',
      nav: 'projects',
      data: {
        course: {
          id: 'course_1',
          term: 'Spring 2027',
          title: 'Ethics',
          ai_policy: 'Original syllabus statement.',
          archived: false,
          reading_list: [
            {
              id: 'reading_1',
              title: 'Moral Vision',
              author: 'A. Scholar',
              edition: '2nd ed.',
              isbn: '978-0-00-000001-0',
              requirement: 'required',
            },
          ],
        },
        projects: [],
        course_chats: [],
        linked_course_chats: [],
        course_chat_retention: null,
        course_chats_unavailable: false,
        course_chats_error: '',
        message: '',
        error: '',
      },
    };
    const { requests } = renderPage(
      <CourseDetailPage />,
      coursePage,
      '/courses/course_1',
      (path, fields) => {
        if (path.endsWith('/readings')) {
          return Response.json({
            ...coursePage,
            data: {
              ...coursePage.data,
              course: {
                ...(coursePage.data.course as Record<string, unknown>),
                reading_list: [
                  ...((coursePage.data.course as { reading_list: unknown[] }).reading_list ?? []),
                  { id: 'reading_2', ...fields },
                ],
              },
              message: `Added “${String(fields.title)}” to the reading list.`,
            },
          });
        }
        return Response.json(coursePage);
      },
    );

    expect(screen.getByText(/not evidence that the library holds/i)).toBeInTheDocument();
    expect(screen.getByText('Moral Vision')).toBeInTheDocument();
    expect(screen.getByText('978-0-00-000001-0')).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText('Title'), { target: { value: 'Companion Volume' } });
    fireEvent.change(screen.getByLabelText(/Author/), { target: { value: 'B. Writer' } });
    fireEvent.change(screen.getByLabelText(/Edition/), { target: { value: '1st ed.' } });
    fireEvent.change(screen.getByLabelText(/ISBN/), { target: { value: '978-0-00-000002-7' } });
    fireEvent.change(screen.getByLabelText('Expectation'), { target: { value: 'recommended' } });
    fireEvent.click(screen.getByRole('button', { name: 'Add to reading list' }));

    await waitFor(() =>
      expect(screen.getByRole('status')).toHaveTextContent(
        'Added “Companion Volume” to the reading list.',
      ),
    );
    expect(requests[0].fields).toEqual({
      title: 'Companion Volume',
      author: 'B. Writer',
      edition: '1st ed.',
      isbn: '978-0-00-000002-7',
      requirement: 'recommended',
    });
  });

  it('shows inherited Course AI policy on a Course Project page', () => {
    const projectPage: UiPage = {
      page: 'project',
      title: 'Midterm Paper',
      nav: 'projects',
      data: {
        project: {
          id: 'project_1',
          title: 'Midterm Paper',
          description: 'Draft analysis',
          parent_type: 'course',
          parent_id: 'course_1',
          parent_title: 'Ethics',
          parent_term: 'Spring 2027',
          course_ai_policy: 'Disclose proofreading in the work record.',
          ai_policy: '',
          archived: false,
        },
        usage_entries: [],
        pre_submission_report: null,
        produced_fingerprint: null,
        fingerprint_verification: null,
        message: '',
        error: '',
      },
    };
    renderPage(<ProjectDetailPage />, projectPage, '/projects/project_1');
    expect(screen.getByText('Disclose proofreading in the work record.')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Ethics (Spring 2027)' })).toHaveAttribute(
      'href',
      '/courses/course_1',
    );
  });

  it('displays Formerly in series note visibly on a migrated standalone Project page', () => {
    const migratedPage: UiPage = {
      page: 'project',
      title: 'Session One',
      nav: 'projects',
      data: {
        project: {
          id: 'project_2',
          title: 'Session One',
          description: 'Original outline.\n\nFormerly in series: Evening Study',
          parent_type: null,
          parent_id: null,
          parent_title: '',
          parent_term: '',
          course_ai_policy: '',
          ai_policy: '',
          archived: false,
        },
        usage_entries: [],
        pre_submission_report: null,
        produced_fingerprint: null,
        fingerprint_verification: null,
        message: '',
        error: '',
      },
    };
    renderPage(<ProjectDetailPage />, migratedPage, '/projects/project_2');
    expect(screen.getByText('Formerly in series: Evening Study')).toBeInTheDocument();
  });

  it('renders Project identity in ResearchForm and displays both Project-linked and legacy History entries', () => {
    const passagePage: UiPage = {
      page: 'read',
      title: 'Passage',
      nav: 'books',
      data: {
        reading: {
          passage: {
            id: 'p1',
            work_id: 'w1',
            title: 'Book',
            attribution: 'Author',
            location: 'Ch 1',
          },
          blocks: [
            {
              id: 'b1',
              kind: 'paragraph',
              text: 'Source sentence.',
              selected: true,
              location: null,
              attribution: null,
            },
          ],
        },
        context: 3,
        saved: false,
        projects: [
          {
            id: 'project_1',
            title: 'Midterm Paper',
            parent_type: 'course',
            parent_title: 'Ethics',
            parent_term: 'Spring 2027',
          },
        ],
        projects_error: '',
      },
    };
    renderPage(<PassagePage />, passagePage, '/read/p1');
    const select = screen.getByLabelText(/Project/);
    expect(select).toHaveAttribute('name', 'project_id');
    expect(
      screen.getByRole('option', { name: 'Midterm Paper — Course: Ethics (Spring 2027)' }),
    ).toBeInTheDocument();
    expect(screen.queryByLabelText(/Lesson, article, or project/)).not.toBeInTheDocument();
  });

  it('clears and re-announces confirmation when saving a second note on an already-saved source URL', async () => {
    const savedPage: UiPage = {
      page: 'read',
      title: 'Passage',
      nav: 'books',
      data: {
        reading: {
          passage: {
            id: 'p1',
            work_id: 'w1',
            title: 'Book',
            attribution: 'Author',
            location: 'Ch 1',
          },
          blocks: [
            {
              id: 'b1',
              kind: 'paragraph',
              text: 'Source sentence.',
              selected: true,
              location: null,
              attribution: null,
            },
          ],
        },
        context: 3,
        saved: true,
        projects: [],
        projects_error: '',
      },
    };
    let resolvePost!: (response: Response) => void;
    const pendingPost = new Promise<Response>((resolve) => {
      resolvePost = resolve;
    });
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        if (String(input) === '/api/ui/bootstrap') return Response.json({ csrf: 'test-token' });
        if (init?.method === 'POST') return pendingPost;
        return Response.json(savedPage);
      }),
    );
    const client = new QueryClient({
      defaultOptions: {
        queries: { staleTime: Infinity, retry: false },
        mutations: { retry: false },
      },
    });
    client.setQueryData(pageKey('/read/p1?saved=true'), savedPage);
    const router = createMemoryRouter([{ path: '*', element: <PassagePage /> }], {
      initialEntries: ['/read/p1?saved=true'],
    });
    render(
      <QueryClientProvider client={client}>
        <RouterProvider router={router} />
      </QueryClientProvider>,
    );
    await waitFor(() =>
      expect(screen.getByText('Your research note was saved.')).toBeInTheDocument(),
    );
    const liveRegion = document.querySelector('#research-record .live-region[role="status"]');
    expect(liveRegion).not.toBeNull();
    const transitions: string[] = [];
    const observer = new MutationObserver(() => {
      transitions.push(liveRegion?.textContent?.trim() ?? '');
    });
    observer.observe(liveRegion!, { childList: true, subtree: true, characterData: true });

    // In-page hash navigation on an already-saved page must not clear or re-announce.
    await router.navigate('/read/p1?saved=true#selected-passage');
    await new Promise((resolve) => requestAnimationFrame(() => resolve(undefined)));
    expect(transitions).toEqual([]);
    expect(screen.getByText('Your research note was saved.')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Save research note' }));
    // Confirmation clears while the repeat save is in flight so re-insertion fires a fresh live-region event.
    expect(screen.queryByText('Your research note was saved.')).not.toBeInTheDocument();
    resolvePost(Response.json({ redirect: '/read/p1?saved=true#research-record' }));
    await waitFor(() =>
      expect(screen.getByText('Your research note was saved.')).toBeInTheDocument(),
    );
    await new Promise((resolve) => requestAnimationFrame(() => resolve(undefined)));
    observer.disconnect();
    // Exactly one clear + one re-announcement for the repeat save (zero double announcements).
    expect(transitions).toEqual(['', 'Your research note was saved.']);
  });

  it('displays linked Projects and readable unmigrated legacy labels in HistoryPage', () => {
    const historyPage: UiPage = {
      page: 'history',
      title: 'Research history',
      nav: 'history',
      data: {
        entries: [
          {
            id: 'use_new',
            title: 'Modern Source',
            kind: 'used',
            purpose: 'class-prep',
            project_id: 'project_1',
            project_summary: {
              id: 'project_1',
              title: 'Midterm Paper',
              archived: false,
              parent_type: 'course',
              parent_id: 'course_1',
              parent_title: 'Ethics',
              parent_term: 'Spring 2027',
            },
          },
          {
            id: 'use_old',
            title: 'Older Source',
            kind: 'inspected',
            purpose: 'research',
            project: 'legacy-series:2026-10-01',
            legacy_project_label: 'legacy-series:2026-10-01',
          },
          {
            id: 'use_unassigned',
            title: 'Reviewed Scratch Note',
            kind: 'inspected',
            purpose: 'research',
            project: 'scratch-draft',
            legacy_project_label: 'scratch-draft',
            project_migration: { status: 'unassigned', reason: 'Left unassigned' },
          },
        ],
        project_id: '',
        project: null,
      },
    };
    renderPage(<HistoryPage />, historyPage, '/history');
    expect(screen.getByRole('link', { name: 'Midterm Paper' })).toHaveAttribute(
      'href',
      '/projects/project_1',
    );
    expect(screen.getByRole('link', { name: 'Ethics (Spring 2027)' })).toHaveAttribute(
      'href',
      '/courses/course_1',
    );
    expect(screen.getByText('Legacy project label (unmigrated)')).toBeInTheDocument();
    expect(screen.getByText('legacy-series:2026-10-01')).toBeInTheDocument();
    expect(screen.getByText('Unassigned (reviewed)')).toBeInTheDocument();
    expect(screen.getByText('Original label (unassigned)')).toBeInTheDocument();
    expect(screen.getByText('scratch-draft')).toBeInTheDocument();
  });

  it('shows an explicit project-choices error without pretending choices are empty and preserves a selected Project on submit', async () => {
    const baseReading = {
      passage: {
        id: 'p1',
        work_id: 'w1',
        title: 'Book',
        attribution: 'Author',
        location: 'Ch 1',
      },
      blocks: [
        {
          id: 'b1',
          kind: 'paragraph',
          text: 'Source sentence.',
          selected: true,
          location: null,
          attribution: null,
        },
      ],
    };
    const healthyPage: UiPage = {
      page: 'read',
      title: 'Book',
      nav: 'books',
      data: {
        reading: baseReading,
        context: 3,
        saved: false,
        projects: [
          {
            id: 'project_1',
            title: 'Midterm Paper',
            parent_type: 'course',
            parent_id: 'course_1',
            parent_title: 'Ethics',
            parent_term: 'Spring 2027',
          },
        ],
        projects_error: '',
      },
    };
    const errorMessage =
      'Project choices could not be loaded from the private projects store. You can still read this source and save an unlinked research note, or check Courses & projects before linking this note to a Project.';
    const degradedPage: UiPage = {
      page: 'read',
      title: 'Book',
      nav: 'books',
      data: {
        reading: baseReading,
        context: 3,
        saved: false,
        projects: [],
        projects_error: errorMessage,
      },
    };
    const submittedBodies: Array<Record<string, unknown>> = [];
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        if (String(input) === '/api/ui/bootstrap') return Response.json({ csrf: 'test-token' });
        if (init?.method === 'POST') {
          submittedBodies.push(JSON.parse(String(init.body)));
          return Response.json({ error: 'Private projects store is invalid.' }, { status: 400 });
        }
        return Response.json(degradedPage);
      }),
    );
    const client = new QueryClient({
      defaultOptions: {
        queries: { staleTime: Infinity, retry: false },
        mutations: { retry: false },
      },
    });
    client.setQueryData(pageKey('/read/p1'), healthyPage);
    const router = createMemoryRouter([{ path: '*', element: <PassagePage /> }], {
      initialEntries: ['/read/p1'],
    });
    render(
      <QueryClientProvider client={client}>
        <RouterProvider router={router} />
      </QueryClientProvider>,
    );

    const researchSection = document.getElementById('research-record');
    expect(researchSection).not.toBeNull();
    const research = within(researchSection!);
    const select = (await research.findByLabelText(/Project/i)) as HTMLSelectElement;
    fireEvent.change(select, { target: { value: 'project_1' } });
    expect(select.value).toBe('project_1');

    // Simulate a refetch after projects.json becomes malformed.
    client.setQueryData(pageKey('/read/p1'), degradedPage);
    await waitFor(() => expect(research.getByRole('alert')).toHaveTextContent(errorMessage));
    expect(screen.queryByText(/No active projects yet/i)).not.toBeInTheDocument();
    expect(select.value).toBe('project_1');

    // Submitting must preserve the selected project_id instead of silently dropping it.
    fireEvent.click(research.getByRole('button', { name: 'Save research note' }));
    await waitFor(() => expect(submittedBodies).toHaveLength(1));
    expect((submittedBodies[0].fields as Record<string, unknown>).project_id).toBe('project_1');
  });

  it('edits Course citation style, syllabus AI statement, and grouped activity rules with honest instruction labels', async () => {
    const coursePage: UiPage = {
      page: 'course',
      title: 'Ethics Seminar (Spring 2027)',
      nav: 'projects',
      data: {
        course: {
          id: 'course_rules',
          term: 'Spring 2027',
          title: 'Ethics Seminar',
          ai_policy: 'Original syllabus AI policy wording.',
          syllabus_ai_statement: 'Original syllabus AI policy wording.',
          citation_style: 'chicago_18',
          citation_style_label: 'Chicago 18 notes-bibliography',
          citation_style_note:
            'Only Chicago 18 notes-bibliography is available in this release; more citation styles are planned.',
          ai_activity_rules: {
            brainstorming_and_qa: true,
            outlining: false,
            draft_feedback: true,
            writing_paper_text: false,
          },
          archived: false,
          reading_list: [],
        },
        projects: [],
        course_chats: [],
        linked_course_chats: [],
        course_chat_retention: null,
        course_chats_unavailable: false,
        course_chats_error: '',
        message: '',
        error: '',
      },
    };
    const { requests } = renderPage(
      <CourseDetailPage />,
      coursePage,
      '/courses/course_rules',
      (_path, fields) =>
        Response.json({
          ...coursePage,
          data: {
            ...coursePage.data,
            course: {
              ...(coursePage.data.course as Record<string, unknown>),
              syllabus_ai_statement: String(fields.syllabus_ai_statement ?? ''),
              ai_policy: String(fields.syllabus_ai_statement ?? ''),
              ai_activity_rules: {
                brainstorming_and_qa:
                  fields.activity_brainstorming_and_qa !== undefined
                    ? fields.activity_brainstorming_and_qa === 'allow'
                    : true,
                outlining:
                  fields.activity_outlining !== undefined
                    ? fields.activity_outlining === 'allow'
                    : false,
                draft_feedback:
                  fields.activity_draft_feedback !== undefined
                    ? fields.activity_draft_feedback === 'allow'
                    : true,
                writing_paper_text:
                  fields.activity_writing_paper_text !== undefined
                    ? fields.activity_writing_paper_text === 'allow'
                    : false,
              },
            },
            message: 'Saved course “Ethics Seminar”.',
          },
        }),
    );

    // Citation style fieldset ships with Chicago 18 only and states more styles are planned.
    const citationSelect = screen.getByLabelText('Required citation style');
    expect(citationSelect).toHaveValue('chicago_18');
    expect(within(citationSelect).getAllByRole('option')).toHaveLength(1);
    expect(screen.getByText(/more citation styles are planned/i)).toBeInTheDocument();

    // Grouped activity rules fieldset uses <fieldset>/<legend> and honest "Instruction the assistant follows" label.
    const activityGroup = screen.getByRole('group', { name: 'Chat-activity rules' });
    expect(within(activityGroup).getAllByText('Instruction the assistant follows')).toHaveLength(4);
    const outliningGroup = within(activityGroup).getByRole('group', { name: 'Outlining' });
    expect(within(outliningGroup).getByRole('radio', { name: 'Not allowed' })).toBeChecked();
    expect(within(outliningGroup).getByText('Set by: Course')).toBeInTheDocument();

    // Update syllabus statement and allow Outlining, then save.
    fireEvent.change(screen.getByLabelText('Syllabus AI statement'), {
      target: { value: 'Brainstorming and outlining are allowed; writing text is not allowed.' },
    });
    fireEvent.click(within(outliningGroup).getByRole('radio', { name: 'Allowed' }));
    fireEvent.click(screen.getByRole('button', { name: 'Save course details' }));

    await waitFor(() =>
      expect(screen.getByRole('status')).toHaveTextContent('Saved course “Ethics Seminar”.'),
    );
    expect(requests).toHaveLength(1);
    expect(requests[0].fields).toMatchObject({
      syllabus_ai_statement:
        'Brainstorming and outlining are allowed; writing text is not allowed.',
      citation_style: 'chicago_18',
      activity_outlining: 'allow',
    });
    // Unchanged activity rules are omitted so concurrent edits to sibling rules are never clobbered.
    expect(requests[0].fields).not.toHaveProperty('activity_brainstorming_and_qa');
    expect(requests[0].fields).not.toHaveProperty('activity_draft_feedback');
    expect(requests[0].fields).not.toHaveProperty('activity_writing_paper_text');
  });

  it('surfaces Course forbid_all_ai and forbid_proofreading on the Course detail form and omits unchanged activity rules on title-only saves', async () => {
    const coursePage: UiPage = {
      page: 'course',
      title: 'Strict Seminar (Spring 2027)',
      nav: 'projects',
      data: {
        course: {
          id: 'course_strict',
          term: 'Spring 2027',
          title: 'Strict Seminar',
          ai_policy: 'All AI is prohibited.',
          syllabus_ai_statement: 'All AI is prohibited.',
          ai_policy_restrictions: {
            forbid_all_ai: true,
            forbid_proofreading: true,
          },
          citation_style: 'chicago_18',
          citation_style_label: 'Chicago 18 notes-bibliography',
          ai_activity_rules: {
            brainstorming_and_qa: true,
            outlining: false,
            draft_feedback: true,
            writing_paper_text: false,
          },
          archived: false,
          reading_list: [],
        },
        projects: [],
        course_chats: [],
        linked_course_chats: [],
        course_chat_retention: null,
        course_chats_unavailable: false,
        course_chats_error: '',
        message: '',
        error: '',
      },
    };
    const { requests } = renderPage(
      <CourseDetailPage />,
      coursePage,
      '/courses/course_strict',
      (_path, fields) =>
        Response.json({
          ...coursePage,
          data: {
            ...coursePage.data,
            course: {
              ...(coursePage.data.course as Record<string, unknown>),
              title: String(fields.title ?? 'Strict Seminar'),
            },
            message: `Saved course “${String(fields.title ?? 'Strict Seminar')}”.`,
          },
        }),
    );

    const activityGroup = screen.getByRole('group', { name: 'Chat-activity rules' });
    expect(within(activityGroup).getByText(/All AI disabled in code/i)).toBeInTheDocument();
    expect(within(activityGroup).getAllByText('Effective: Not allowed')).toHaveLength(4);
    expect(within(activityGroup).queryByText('Allowed', { selector: '.policy-badge' })).toBeNull();

    // Underlying Course radio choices remain distinct and editable.
    const brainstormingGroup = within(activityGroup).getByRole('group', {
      name: 'Brainstorming and Q&A',
    });
    expect(within(brainstormingGroup).getByRole('radio', { name: 'Allowed' })).toBeChecked();

    // Saving a title-only change sends zero activity_* fields.
    fireEvent.change(screen.getByLabelText('Course title'), {
      target: { value: 'Strict Seminar Updated' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Save course details' }));
    await waitFor(() =>
      expect(screen.getByRole('status')).toHaveTextContent(
        'Saved course “Strict Seminar Updated”.',
      ),
    );
    expect(requests).toHaveLength(1);
    expect(requests[0].fields.title).toBe('Strict Seminar Updated');
    expect(Object.keys(requests[0].fields).filter((key) => key.startsWith('activity_'))).toEqual(
      [],
    );
  });

  it('keeps Project narrowing radios mounted with preserved focus on Course-disallowed rules and sends only changed activity rules', async () => {
    const projectPage: UiPage = {
      page: 'project',
      title: 'Seminar Paper',
      nav: 'projects',
      data: {
        project: {
          id: 'project_narrow',
          title: 'Seminar Paper',
          description: '',
          parent_type: 'course',
          parent_id: 'course_1',
          parent_title: 'Ethics Seminar',
          parent_term: 'Spring 2027',
          course_ai_policy: 'No outlining or drafting.',
          syllabus_ai_statement: 'No outlining or drafting.',
          ai_policy: '',
          course_ai_activity_rules: {
            brainstorming_and_qa: true,
            outlining: false,
            draft_feedback: true,
            writing_paper_text: false,
          },
          ai_activity_rules: {
            brainstorming_and_qa: true,
            outlining: true,
            draft_feedback: true,
            writing_paper_text: false,
          },
          inherited_ai_activity_rules: {
            brainstorming_and_qa: true,
            outlining: false,
            draft_feedback: true,
            writing_paper_text: false,
          },
          effective_ai_activity_rules: {
            brainstorming_and_qa: true,
            outlining: false,
            draft_feedback: true,
            writing_paper_text: false,
          },
          ai_activity_rule_sources: {
            brainstorming_and_qa: 'course',
            outlining: 'course',
            draft_feedback: 'course',
            writing_paper_text: 'course_and_project',
          },
          effective_ai_policy_restrictions: {},
          ai_policy_restriction_sources: {},
          active_ai_policy_overrides: [],
          effective_citation_style: 'chicago_18',
          effective_citation_style_label: 'Chicago 18 notes-bibliography',
          citation_style_source: 'course',
          archived: false,
        },
        usage_entries: [],
        work_record: {},
        quotation_acknowledgments: [],
        pre_submission_report: null,
        produced_fingerprint: null,
        fingerprint_verification: null,
        message: '',
        error: '',
      },
    };
    const { requests } = renderPage(
      <ProjectDetailPage />,
      projectPage,
      '/projects/project_narrow',
      (_path, fields) =>
        Response.json({
          ...projectPage,
          data: {
            ...projectPage.data,
            project: {
              ...(projectPage.data.project as Record<string, unknown>),
              title: String(fields.title ?? 'Seminar Paper'),
            },
            message: `Saved project “${String(fields.title ?? 'Seminar Paper')}”.`,
          },
        }),
    );

    const activityGroup = screen.getByRole('group', { name: 'Chat-activity rules' });
    const writingGroup = within(activityGroup).getByRole('group', {
      name: 'Writing text for your paper',
    });
    const followCourseRadio = within(writingGroup).getByRole('radio', {
      name: 'Follow Course (Not allowed)',
    });
    const projectDisallowRadio = within(writingGroup).getByRole('radio', {
      name: 'Not allowed in this project',
    });
    expect(projectDisallowRadio).toBeChecked();

    // Selecting "Follow Course (Not allowed)" keeps both radios mounted and preserves keyboard focus.
    followCourseRadio.focus();
    fireEvent.click(followCourseRadio);
    expect(followCourseRadio).toBeChecked();
    expect(document.activeElement).toBe(followCourseRadio);
    expect(projectDisallowRadio).toBeInTheDocument();

    // Toggling back before saving restores the original choice; a title-only save sends zero activity_* fields.
    fireEvent.click(projectDisallowRadio);
    expect(projectDisallowRadio).toBeChecked();
    fireEvent.change(screen.getByLabelText('Project title'), {
      target: { value: 'Seminar Paper Revised' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Save project details' }));
    await waitFor(() =>
      expect(screen.getByRole('status')).toHaveTextContent(
        'Saved project “Seminar Paper Revised”.',
      ),
    );
    expect(requests).toHaveLength(1);
    expect(Object.keys(requests[0].fields).filter((key) => key.startsWith('activity_'))).toEqual(
      [],
    );

    // Author currently following Course on Outlining can record an independent project-level prohibition.
    const outliningGroup = within(activityGroup).getByRole('group', { name: 'Outlining' });
    const outliningDisallow = within(outliningGroup).getByRole('radio', {
      name: 'Not allowed in this project',
    });
    fireEvent.click(outliningDisallow);
    fireEvent.click(screen.getByRole('button', { name: 'Save project details' }));
    await waitFor(() => expect(requests).toHaveLength(2));
    expect(requests[1].fields).toMatchObject({ activity_outlining: 'disallow' });
    expect(requests[1].fields).not.toHaveProperty('activity_brainstorming_and_qa');
    expect(requests[1].fields).not.toHaveProperty('activity_draft_feedback');
    expect(requests[1].fields).not.toHaveProperty('activity_writing_paper_text');
  });

  it('displays Course/Project/override levels on Project page, prevents broadening, and supports activity-rule overrides', async () => {
    const baseProject = {
      id: 'project_rules',
      title: 'Term Paper',
      description: 'Draft essay',
      parent_type: 'course',
      parent_id: 'course_1',
      parent_title: 'Ethics Seminar',
      parent_term: 'Spring 2027',
      course_ai_policy: 'No AI outlining or drafting.',
      syllabus_ai_statement: 'No AI outlining or drafting.',
      ai_policy: '',
      course_ai_activity_rules: {
        brainstorming_and_qa: true,
        outlining: false,
        draft_feedback: true,
        writing_paper_text: false,
      },
      ai_activity_rules: {
        brainstorming_and_qa: true,
        outlining: true,
        draft_feedback: false,
        writing_paper_text: true,
      },
      inherited_ai_activity_rules: {
        brainstorming_and_qa: true,
        outlining: false,
        draft_feedback: false,
        writing_paper_text: false,
      },
      effective_ai_activity_rules: {
        brainstorming_and_qa: true,
        outlining: false,
        draft_feedback: false,
        writing_paper_text: false,
      },
      ai_activity_rule_sources: {
        brainstorming_and_qa: 'course',
        outlining: 'course',
        draft_feedback: 'project',
        writing_paper_text: 'course',
      },
      effective_ai_policy_restrictions: {
        forbid_all_ai: false,
        forbid_proofreading: true,
      },
      ai_policy_restriction_sources: {
        forbid_all_ai: 'none',
        forbid_proofreading: 'course',
      },
      active_ai_policy_overrides: [],
      effective_citation_style: 'chicago_18',
      effective_citation_style_label: 'Chicago 18 notes-bibliography',
      citation_style_source: 'course',
      citation_style_note:
        'Only Chicago 18 notes-bibliography is available in this release; more citation styles are planned.',
      archived: false,
    };
    const projectPage: UiPage = {
      page: 'project',
      title: 'Term Paper',
      nav: 'projects',
      data: {
        project: baseProject,
        usage_entries: [],
        work_record: {},
        quotation_acknowledgments: [],
        pre_submission_report: null,
        produced_fingerprint: null,
        fingerprint_verification: null,
        message: '',
        error: '',
      },
    };
    const overriddenPage: UiPage = {
      ...projectPage,
      data: {
        ...projectPage.data,
        project: {
          ...baseProject,
          effective_ai_activity_rules: {
            ...baseProject.effective_ai_activity_rules,
            outlining: true,
          },
          ai_activity_rule_sources: {
            ...baseProject.ai_activity_rule_sources,
            outlining: 'overridden',
          },
          active_ai_policy_overrides: [
            {
              id: 'override_out_1',
              rule: 'outlining',
              reason: 'Instructor approved outline feedback.',
              actor: { kind: 'user', id: 'author', name: 'Author' },
            },
          ],
        },
        message: 'Recorded author override for Project AI policy rule “outlining”.',
      },
    };

    const { requests } = renderPage(
      <ProjectDetailPage />,
      projectPage,
      '/projects/project_rules',
      (path) => {
        if (path.endsWith('/ai-policy/overrides')) return Response.json(overriddenPage);
        return Response.json(projectPage);
      },
    );

    // Course citation style is shown read-only with Set by: Course and planned note.
    const citationGroup = screen.getByRole('group', { name: 'Citation style' });
    expect(within(citationGroup).getByText('Chicago 18 notes-bibliography')).toBeInTheDocument();
    expect(within(citationGroup).getByText('Set by: Course')).toBeInTheDocument();
    expect(
      within(citationGroup).getByText(/more citation styles are planned/i),
    ).toBeInTheDocument();

    // Activity rules show effective levels and honest enforcement label, plus forbid_proofreading warning.
    const activityGroup = screen.getByRole('group', { name: 'Chat-activity rules' });
    expect(within(activityGroup).getAllByText('Instruction the assistant follows')).toHaveLength(4);
    expect(within(activityGroup).getByText(/Proofreading enforced in code/i)).toBeInTheDocument();

    const feedbackGroup = within(activityGroup).getByRole('group', {
      name: 'Feedback on your draft',
    });
    expect(within(feedbackGroup).getByText('Effective: Not allowed')).toBeInTheDocument();
    expect(within(feedbackGroup).getByText('Set by: Project')).toBeInTheDocument();

    // Course-disallowed Outlining cannot be broadened directly without recording an override.
    const outliningGroup = within(activityGroup).getByRole('group', { name: 'Outlining' });
    expect(within(outliningGroup).getByText('Effective: Not allowed')).toBeInTheDocument();
    expect(within(outliningGroup).getByText('Set by: Course')).toBeInTheDocument();
    expect(within(outliningGroup).getByText(/never broaden it/i)).toBeInTheDocument();

    // Record an author override for outlining and confirm effective status updates to Author override.
    fireEvent.change(screen.getByLabelText('Policy rule to override'), {
      target: { value: 'outlining' },
    });
    fireEvent.change(screen.getByLabelText('Author override reason'), {
      target: { value: 'Instructor approved outline feedback.' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Record author override' }));

    await waitFor(() =>
      expect(screen.getByRole('status')).toHaveTextContent(
        'Recorded author override for Project AI policy rule “outlining”.',
      ),
    );
    expect(requests[0].fields).toEqual({
      rule: 'outlining',
      reason: 'Instructor approved outline feedback.',
    });
    const updatedOutliningGroup = within(
      screen.getByRole('group', { name: 'Chat-activity rules' }),
    ).getByRole('group', { name: 'Outlining' });
    expect(within(updatedOutliningGroup).getByText('Effective: Allowed')).toBeInTheDocument();
    expect(within(updatedOutliningGroup).getByText('Set by: Author override')).toBeInTheDocument();
  });

  it('lists course chats on CourseDetailPage and prompts to link existing course chats when starting a new project', async () => {
    const coursePage: UiPage = {
      page: 'course',
      title: 'Coastal Archives (Fall 2026)',
      nav: 'projects',
      data: {
        course: {
          id: 'course_coastal',
          term: 'Fall 2026',
          title: 'Coastal Archives',
          ai_policy: 'Brainstorming allowed.',
          syllabus_ai_statement: 'Brainstorming allowed.',
          citation_style: 'chicago',
          citation_style_label: 'Chicago 18 notes-bibliography',
          retain_until: '2027-06-01',
          archived: false,
          reading_list: [],
        },
        projects: [],
        course_chats: [
          {
            id: 'chat_aaaa1111222233334444',
            home_kind: 'course',
            origin_home_kind: 'course',
            course_id: 'course_coastal',
            title: 'Harbor ledger questions',
            title_custom: true,
            level: 'everyday',
            level_label: 'Everyday',
            turn_count: 2,
            latest_path_turn_count: 2,
            branch_count: 0,
            deletable: false,
            delete_blocked_reason: 'Protected through 2027-06-01.',
            retention_window_state: 'active',
            retain_until: '2027-06-01',
            created_at: '2026-12-06T10:00:00Z',
            updated_at: '2026-12-06T10:05:00Z',
          },
        ],
        linked_course_chats: [],
        course_chat_retention: {
          retain_until: '2027-06-01',
          evaluated_date: '2026-12-07',
          window_state: 'active',
          deletion_blocked: true,
          block_code: 'course_retention_active',
          block_reason: 'Course chats cannot be deleted through 2027-06-01.',
          status_summary: 'Protected from deletion through 2027-06-01.',
          auto_delete: false,
        },
        course_chats_unavailable: false,
        course_chats_error: '',
        message: '',
        error: '',
      },
    };
    const afterCreatePage: UiPage = {
      ...coursePage,
      data: {
        ...coursePage.data,
        course_chats: [],
        message:
          'Created project “Coastal Trade Essay” in this course and linked 1 course chat whole.',
      },
    };

    const { requests } = renderPage(
      <CourseDetailPage />,
      coursePage,
      '/courses/course_coastal',
      () => Response.json(afterCreatePage),
    );

    // Course page lists the course chat and its retention protection status.
    expect(screen.getByRole('heading', { name: 'Course chats' })).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Harbor ledger questions' })).toHaveAttribute(
      'href',
      '/courses/course_coastal/chat/chat_aaaa1111222233334444',
    );
    expect(screen.getByText(/Protected from deletion through 2027-06-01/i)).toBeInTheDocument();

    // Submitting New project opens the accessible link prompt dialog offering existing course chats.
    const projectTitleInput = screen.getByLabelText('Project title');
    fireEvent.change(projectTitleInput, { target: { value: 'Coastal Trade Essay' } });
    fireEvent.click(screen.getByRole('button', { name: 'Create project' }));

    const dialog = await screen.findByRole('dialog', { name: 'Link existing course chats?' });
    const checkbox = within(dialog).getByRole('checkbox', { name: /Harbor ledger questions/i });
    fireEvent.click(checkbox);
    fireEvent.click(within(dialog).getByRole('button', { name: 'Create project and link 1 chat' }));

    await waitFor(() => expect(requests).toHaveLength(1));
    expect(requests[0].path).toBe('/api/ui/courses/course_coastal/projects');
    expect(requests[0].fields.title).toBe('Coastal Trade Essay');
    expect(requests[0].fields.link_chat_ids).toEqual(['chat_aaaa1111222233334444']);
    await waitFor(() =>
      expect(screen.getByRole('status')).toHaveTextContent(
        'Created project “Coastal Trade Essay” in this course and linked 1 course chat whole.',
      ),
    );
  });
});
