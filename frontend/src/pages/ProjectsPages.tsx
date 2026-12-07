import { useEffect, useRef, useState, type FormEvent } from 'react';
import { Link, useLocation, useNavigate } from 'react-router-dom';
import { useMutation, useQueryClient } from '@tanstack/react-query';
import {
  ApiError,
  apiAction,
  apiDownload,
  pageKey,
  usePage,
  type Fields,
  type JsonObject,
  type UiPage,
} from '../api';
import { DefinitionList, humanize, number, object, records, text } from './AdminShared';
import { PreSubmissionCheckSection } from './PreSubmissionCheckSection';
import { SubmissionSealSection } from './SubmissionSealSection';
import { WorkRecordSection } from './WorkRecordSection';

function LiveRegions({ status, error }: { status: string; error: string }) {
  return (
    <div className="live-regions">
      <div className="live-region" role="status" aria-live="polite" aria-atomic="true">
        {status ? <p className="notice">{status}</p> : null}
      </div>
      <div className="live-region" role="alert" aria-live="assertive" aria-atomic="true">
        {error ? <p className="notice review-error">{error}</p> : null}
      </div>
    </div>
  );
}

function ProjectsLoading({
  query,
  status,
  error,
}: {
  query: ReturnType<typeof usePage>;
  status: string;
  error: string;
}) {
  const failed = Boolean(query.error && !query.data);
  const loadStatus = query.isPending ? 'Opening the Reading Room…' : status;
  const loadError = failed ? (query.error?.message ?? error) : error;
  return (
    <div className="projects-page">
      {failed ? <h1>We couldn’t open that.</h1> : null}
      <LiveRegions status={loadStatus} error={loadError} />
      {failed ? (
        <p>
          <button type="button" onClick={() => void query.refetch()}>
            Try again
          </button>
        </p>
      ) : null}
    </div>
  );
}

function useProjectsPage() {
  const location = useLocation();
  const navigate = useNavigate();
  const client = useQueryClient();
  const address = location.pathname + location.search;
  const query = usePage(address);

  const mountedRef = useRef(false);
  const navIdentity = `${address}${location.hash}\u0000${location.key}`;
  const navIdentityRef = useRef(navIdentity);
  navIdentityRef.current = navIdentity;
  const requestIdRef = useRef(0);
  const busyRef = useRef(false);
  const lastUpdateAtRef = useRef(0);
  const pendingFocusRef = useRef<{
    reqId: number;
    originNav: string;
    expectedUpdatedAt: number;
    pickFocus: () => HTMLElement | null;
    scope: HTMLElement | null;
  } | null>(null);
  const statusFrameRef = useRef<number | null>(null);
  const errorFrameRef = useRef<number | null>(null);
  const actionAbortRef = useRef<AbortController | null>(null);

  const [busy, setBusy] = useState(false);
  const [statusMessage, setStatusMessage] = useState('');
  const [errorMessage, setErrorMessage] = useState('');
  const [focusGeneration, setFocusGeneration] = useState(0);

  function cancelAnnouncementFrames() {
    if (statusFrameRef.current !== null) {
      cancelAnimationFrame(statusFrameRef.current);
      statusFrameRef.current = null;
    }
    if (errorFrameRef.current !== null) {
      cancelAnimationFrame(errorFrameRef.current);
      errorFrameRef.current = null;
    }
  }

  function announceResult(status: string, error: string) {
    cancelAnnouncementFrames();
    setStatusMessage('');
    setErrorMessage('');
    if (status) {
      statusFrameRef.current = requestAnimationFrame(() => {
        statusFrameRef.current = null;
        if (mountedRef.current) setStatusMessage(status);
      });
    }
    if (error) {
      errorFrameRef.current = requestAnimationFrame(() => {
        errorFrameRef.current = null;
        if (mountedRef.current) setErrorMessage(error);
      });
    }
  }

  function announceStatus(message: string) {
    announceResult(message, '');
  }

  function announceError(message: string) {
    announceResult('', message);
  }

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      actionAbortRef.current?.abort();
      actionAbortRef.current = null;
      pendingFocusRef.current = null;
      cancelAnnouncementFrames();
    };
  }, []);

  useEffect(() => {
    requestIdRef.current += 1;
    actionAbortRef.current?.abort();
    actionAbortRef.current = null;
    pendingFocusRef.current = null;
    cancelAnnouncementFrames();
    busyRef.current = false;
    setBusy(false);
    setStatusMessage('');
    setErrorMessage('');
  }, [navIdentity]);

  useEffect(() => {
    const pending = pendingFocusRef.current;
    if (!pending) return;
    if (
      !mountedRef.current ||
      navIdentityRef.current !== pending.originNav ||
      requestIdRef.current !== pending.reqId
    ) {
      pendingFocusRef.current = null;
      return;
    }
    // Wait until TanStack Query has flushed the setQueryData update and React has committed
    // the updated DOM before testing whether focus was lost from an unmounted control.
    if (query.dataUpdatedAt < pending.expectedUpdatedAt) return;
    pendingFocusRef.current = null;
    const active = document.activeElement;
    const lost = !active || active === document.body || !document.contains(active);
    const insideClosedScope = Boolean(pending.scope && active && pending.scope.contains(active));
    if (lost || insideClosedScope) {
      pending.pickFocus()?.focus({ preventScroll: false });
    }
  }, [query.dataUpdatedAt, focusGeneration]);

  const mutation = useMutation({
    mutationFn: ({ path, fields, signal }: { path: string; fields: Fields; signal: AbortSignal }) =>
      apiAction(path, fields, signal),
    retry: false,
  });

  async function runAction(
    path: string,
    fields: Fields,
    options?: {
      onSuccess?: (page: UiPage) => void;
      onError?: (message: string) => void;
      focusFallback?: () => HTMLElement | null;
      focusScope?: () => HTMLElement | null;
    },
  ): Promise<UiPage | undefined> {
    if (busyRef.current) return undefined;
    busyRef.current = true;
    setBusy(true);
    cancelAnnouncementFrames();
    setStatusMessage('');
    setErrorMessage('');
    pendingFocusRef.current = null;

    actionAbortRef.current?.abort();
    const controller = new AbortController();
    actionAbortRef.current = controller;

    const reqId = ++requestIdRef.current;
    const originNav = navIdentityRef.current;
    const stillCurrent = () =>
      mountedRef.current &&
      !controller.signal.aborted &&
      navIdentityRef.current === originNav &&
      requestIdRef.current === reqId;

    try {
      const response = await mutation.mutateAsync({ path, fields, signal: controller.signal });
      await client.invalidateQueries({ queryKey: ['page'], refetchType: 'none' });
      if (!stillCurrent()) return undefined;
      if ('redirect' in response) {
        await navigate(response.redirect);
        return undefined;
      }
      const currentUpdatedAt = client.getQueryState(pageKey(address))?.dataUpdatedAt ?? 0;
      const updatedAt = Math.max(Date.now(), currentUpdatedAt + 1, lastUpdateAtRef.current + 1);
      lastUpdateAtRef.current = updatedAt;
      client.setQueryData(pageKey(address), response, { updatedAt });
      const responseData = object(response.data);
      const nextMessage = text(responseData.message);
      const nextError = text(responseData.error);
      announceResult(nextMessage, nextError);
      options?.onSuccess?.(response);
      if (options?.focusFallback) {
        pendingFocusRef.current = {
          reqId,
          originNav,
          expectedUpdatedAt: updatedAt,
          pickFocus: options.focusFallback,
          scope: options.focusScope?.() ?? null,
        };
        setFocusGeneration((n) => n + 1);
      }
      return response;
    } catch (caught) {
      if (
        controller.signal.aborted ||
        (caught instanceof DOMException && caught.name === 'AbortError') ||
        (caught instanceof Error && caught.name === 'AbortError')
      ) {
        return undefined;
      }
      if (!stillCurrent()) return undefined;
      if (caught instanceof ApiError && caught.page) {
        client.setQueryData(pageKey(address), caught.page);
      }
      const message =
        caught instanceof Error
          ? caught.message
          : 'The action could not finish. Your input has been kept.';
      announceError(message);
      options?.onError?.(message);
      return undefined;
    } finally {
      if (actionAbortRef.current === controller) actionAbortRef.current = null;
      if (requestIdRef.current === reqId) {
        busyRef.current = false;
        if (mountedRef.current) setBusy(false);
      }
    }
  }

  async function runDownload(
    path: string,
    fields: Fields,
    successMessage: string,
  ): Promise<boolean> {
    if (busyRef.current) return false;
    busyRef.current = true;
    setBusy(true);
    cancelAnnouncementFrames();
    setStatusMessage('');
    setErrorMessage('');
    pendingFocusRef.current = null;
    actionAbortRef.current?.abort();
    const controller = new AbortController();
    actionAbortRef.current = controller;
    const reqId = ++requestIdRef.current;
    const originNav = navIdentityRef.current;
    const stillCurrent = () =>
      mountedRef.current &&
      !controller.signal.aborted &&
      navIdentityRef.current === originNav &&
      requestIdRef.current === reqId;
    try {
      await apiDownload(path, fields, controller.signal, stillCurrent);
      if (!stillCurrent()) return false;
      announceStatus(successMessage);
      return true;
    } catch (caught) {
      if (
        controller.signal.aborted ||
        (caught instanceof DOMException && caught.name === 'AbortError') ||
        (caught instanceof Error && caught.name === 'AbortError')
      ) {
        return false;
      }
      if (!stillCurrent()) return false;
      announceError(
        caught instanceof Error ? caught.message : 'The export could not finish. Please try again.',
      );
      return false;
    } finally {
      if (actionAbortRef.current === controller) actionAbortRef.current = null;
      if (requestIdRef.current === reqId) {
        busyRef.current = false;
        if (mountedRef.current) setBusy(false);
      }
    }
  }

  return {
    query,
    page: query.data,
    data: object(query.data?.data),
    busy,
    statusMessage,
    errorMessage: errorMessage || query.error?.message || '',
    announceStatus,
    announceError,
    runAction,
    runDownload,
    address,
  };
}

function parentLabel(project: JsonObject): string {
  const kind = text(project.parent_type);
  const title = text(project.parent_title);
  const term = text(project.parent_term);
  if (kind === 'course') return `Course: ${title}${term ? ` (${term})` : ''}`;
  if (kind === 'series') return `Series: ${title}`;
  return 'Standalone project';
}

function InlineRename({
  id,
  entityKind,
  currentTitle,
  actionPath,
  showArchived,
  busy,
  onSubmitRename,
}: {
  id: string;
  entityKind: 'course' | 'series' | 'project';
  currentTitle: string;
  actionPath: string;
  showArchived: boolean;
  busy: boolean;
  onSubmitRename: (
    path: string,
    fields: Fields,
    focusBack: () => HTMLElement | null,
    focusScope: () => HTMLElement | null,
  ) => Promise<boolean>;
}) {
  const [open, setOpen] = useState(false);
  const [value, setValue] = useState(currentTitle);
  const buttonRef = useRef<HTMLButtonElement>(null);
  const inputRef = useRef<HTMLInputElement>(null);
  const formRef = useRef<HTMLFormElement>(null);
  const focusFrameRef = useRef<number | null>(null);

  useEffect(() => {
    if (!open) setValue(currentTitle);
  }, [currentTitle, open]);

  useEffect(() => {
    return () => {
      if (focusFrameRef.current !== null) cancelAnimationFrame(focusFrameRef.current);
    };
  }, []);

  function scheduleFocus(target: () => HTMLElement | null) {
    if (focusFrameRef.current !== null) cancelAnimationFrame(focusFrameRef.current);
    focusFrameRef.current = requestAnimationFrame(() => {
      focusFrameRef.current = null;
      target()?.focus();
    });
  }

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy) return;
    const ok = await onSubmitRename(
      actionPath,
      { title: value, return_to: 'index', show_archived: String(showArchived) },
      () => buttonRef.current,
      () => formRef.current,
    );
    if (ok) setOpen(false);
  }

  return (
    <div className="inline-rename">
      <button
        ref={buttonRef}
        type="button"
        className="secondary"
        aria-expanded={open}
        aria-controls={`rename-${entityKind}-${id}`}
        aria-disabled={busy}
        onClick={() => {
          if (busy) return;
          const next = !open;
          setValue(currentTitle);
          setOpen(next);
          if (next) scheduleFocus(() => inputRef.current);
        }}
      >
        Rename {currentTitle}
      </button>
      {open && (
        <form
          ref={formRef}
          id={`rename-${entityKind}-${id}`}
          className="inline-edit-form"
          onSubmit={(event) => void handleSubmit(event)}
        >
          <label htmlFor={`rename-input-${entityKind}-${id}`}>New title for {currentTitle}</label>
          <input
            ref={inputRef}
            id={`rename-input-${entityKind}-${id}`}
            name="title"
            value={value}
            maxLength={240}
            required
            onChange={(event) => setValue(event.target.value)}
          />
          <div className="inline-actions">
            <button type="submit" aria-disabled={busy}>
              {busy ? 'Saving…' : 'Save name'}
            </button>
            <button
              type="button"
              className="secondary"
              aria-disabled={busy}
              onClick={() => {
                if (busy) return;
                setOpen(false);
                setValue(currentTitle);
                scheduleFocus(() => buttonRef.current);
              }}
            >
              Cancel
            </button>
          </div>
        </form>
      )}
    </div>
  );
}

export function ProjectsIndexPage() {
  const s = useProjectsPage();
  const [showNewCourse, setShowNewCourse] = useState(false);
  const [showNewSeries, setShowNewSeries] = useState(false);
  const [showNewProject, setShowNewProject] = useState(false);

  const [courseTerm, setCourseTerm] = useState('');
  const [courseTitle, setCourseTitle] = useState('');
  const [coursePolicy, setCoursePolicy] = useState('');
  const [courseRetainUntil, setCourseRetainUntil] = useState('');

  const [seriesTitle, setSeriesTitle] = useState('');
  const [seriesDescription, setSeriesDescription] = useState('');
  const [seriesWorkRecord, setSeriesWorkRecord] = useState(false);

  const [projectTitle, setProjectTitle] = useState('');
  const [projectParent, setProjectParent] = useState('standalone');
  const [projectDescription, setProjectDescription] = useState('');
  const [projectPolicy, setProjectPolicy] = useState('');
  const [projectWorkRecord, setProjectWorkRecord] = useState('default');
  const [projectRetainUntil, setProjectRetainUntil] = useState('');

  const coursesHeadingRef = useRef<HTMLHeadingElement>(null);
  const seriesHeadingRef = useRef<HTMLHeadingElement>(null);
  const projectsHeadingRef = useRef<HTMLHeadingElement>(null);
  const courseDraftRef = useRef({
    term: '',
    title: '',
    policy: '',
    retainUntil: '',
  });
  const projectDraftRef = useRef({
    title: '',
    parent: 'standalone',
    description: '',
    policy: '',
    workRecord: 'default',
    retainUntil: '',
  });

  if (!s.page) {
    return <ProjectsLoading query={s.query} status={s.statusMessage} error={s.errorMessage} />;
  }

  const courses = records(s.data.courses);
  const seriesList = records(s.data.series);
  const projects = records(s.data.projects);
  const activeCourses = records(s.data.active_courses);
  const activeSeries = records(s.data.active_series);
  const showArchived = s.data.show_archived === true;
  const validParents = new Set<string>([
    'standalone',
    ...activeCourses.map((course) => `course:${text(course.id)}`),
    ...activeSeries.map((item) => `series:${text(item.id)}`),
  ]);
  const effectiveProjectParent = validParents.has(projectParent) ? projectParent : 'standalone';
  courseDraftRef.current = {
    term: courseTerm,
    title: courseTitle,
    policy: coursePolicy,
    retainUntil: courseRetainUntil,
  };
  projectDraftRef.current = {
    title: projectTitle,
    parent: effectiveProjectParent,
    description: projectDescription,
    policy: projectPolicy,
    workRecord: projectWorkRecord,
    retainUntil: projectRetainUntil,
  };

  async function handleInlineRename(
    path: string,
    fields: Fields,
    focusBack: () => HTMLElement | null,
    focusScope: () => HTMLElement | null,
  ): Promise<boolean> {
    const result = await s.runAction(path, fields, {
      focusFallback: focusBack,
      focusScope,
    });
    return result !== undefined;
  }

  return (
    <div className="projects-page">
      <section className="page-intro">
        <p className="eyebrow">Organize your research</p>
        <h1>Courses, series, and projects.</h1>
        <p className="lede">
          Group term-bound classes, recurring series, and individual pieces of work under stable
          identities. Records stay in your library’s private state.
        </p>
        <div className="projects-toolbar">
          {showArchived ? (
            <Link className="button secondary" to="/projects">
              Show active items only
            </Link>
          ) : (
            <Link className="button secondary" to="/projects?archived=true">
              Show archived items
            </Link>
          )}
        </div>
      </section>

      <LiveRegions status={s.statusMessage} error={s.errorMessage} />

      <section className="projects-section" aria-labelledby="courses-heading">
        <div className="projects-section-header">
          <div>
            <h2 id="courses-heading" tabIndex={-1} ref={coursesHeadingRef}>
              Courses
            </h2>
            <p className="hint">
              Term-bound classes with their own syllabus Project AI policy and reading list.
            </p>
          </div>
          <button
            type="button"
            className="secondary"
            aria-expanded={showNewCourse}
            aria-controls="new-course-panel"
            onClick={() => setShowNewCourse((open) => !open)}
          >
            {showNewCourse ? 'Close new course form' : 'Create a course'}
          </button>
        </div>

        <div id="new-course-panel" hidden={!showNewCourse} className="projects-create-panel">
          <form
            className="editor-form"
            onSubmit={(event) => {
              event.preventDefault();
              const submittedTerm = courseTerm;
              const submittedTitle = courseTitle;
              const submittedPolicy = coursePolicy;
              const submittedRetainUntil = courseRetainUntil;
              void s.runAction(
                '/courses',
                {
                  term: submittedTerm,
                  title: submittedTitle,
                  ai_policy: submittedPolicy,
                  retain_until: submittedRetainUntil,
                  show_archived: String(showArchived),
                },
                {
                  onSuccess: () => {
                    const current = courseDraftRef.current;
                    const untouched =
                      current.term === submittedTerm &&
                      current.title === submittedTitle &&
                      current.policy === submittedPolicy &&
                      current.retainUntil === submittedRetainUntil;
                    setCourseTerm((prev) => (prev === submittedTerm ? '' : prev));
                    setCourseTitle((prev) => (prev === submittedTitle ? '' : prev));
                    setCoursePolicy((prev) => (prev === submittedPolicy ? '' : prev));
                    setCourseRetainUntil((prev) => (prev === submittedRetainUntil ? '' : prev));
                    if (untouched) setShowNewCourse(false);
                  },
                  focusFallback: () => coursesHeadingRef.current,
                  focusScope: () => document.getElementById('new-course-panel'),
                },
              );
            }}
          >
            <div className="form-grid">
              <div>
                <label htmlFor="new-course-term">Term</label>
                <input
                  id="new-course-term"
                  name="term"
                  value={courseTerm}
                  onChange={(event) => setCourseTerm(event.target.value)}
                  maxLength={120}
                  placeholder="Spring 2027"
                  required
                />
              </div>
              <div>
                <label htmlFor="new-course-title">Course title</label>
                <input
                  id="new-course-title"
                  name="title"
                  value={courseTitle}
                  onChange={(event) => setCourseTitle(event.target.value)}
                  maxLength={240}
                  required
                />
              </div>
            </div>
            <label htmlFor="new-course-retain-until">
              Retain work records until <span className="optional">(optional)</span>
            </label>
            <input
              id="new-course-retain-until"
              type="date"
              name="retain_until"
              value={courseRetainUntil}
              onChange={(event) => setCourseRetainUntil(event.target.value)}
              aria-describedby="new-course-retain-help"
            />
            <p id="new-course-retain-help" className="hint">
              Optional end of the term and appeal window. Work records are never deleted
              automatically.
            </p>
            <label htmlFor="new-course-policy">
              Syllabus Project AI policy <span className="optional">(optional)</span>
            </label>
            <textarea
              id="new-course-policy"
              name="ai_policy"
              rows={4}
              maxLength={16000}
              value={coursePolicy}
              onChange={(event) => setCoursePolicy(event.target.value)}
            />
            <p className="hint">
              Paste the syllabus statement for this Course. You can add required and recommended
              readings after creating the Course.
            </p>
            <div className="form-actions">
              <button type="submit" aria-disabled={s.busy}>
                {s.busy ? 'Creating…' : 'Create course'}
              </button>
            </div>
          </form>
        </div>

        {courses.length > 0 ? (
          <ul className="project-card-list">
            {courses.map((course) => {
              const id = text(course.id);
              const title = text(course.title);
              const archived = course.archived === true;
              const readingCount = number(course.reading_count);
              const projectCount = number(course.project_count);
              return (
                <li key={id}>
                  <article className="project-card">
                    <div className="project-card-header">
                      <h3>
                        <Link to={`/courses/${encodeURIComponent(id)}`}>{title}</Link>
                      </h3>
                      {archived && <span className="status-badge">Archived</span>}
                    </div>
                    <p className="project-card-meta">
                      {text(course.term)} · {readingCount}{' '}
                      {readingCount === 1 ? 'reading' : 'readings'} · {projectCount} active{' '}
                      {projectCount === 1 ? 'project' : 'projects'} ·{' '}
                      {text(course.ai_policy) ? 'AI policy recorded' : 'No AI policy recorded'}
                    </p>
                    <div className="project-card-actions">
                      <InlineRename
                        id={id}
                        entityKind="course"
                        currentTitle={title}
                        actionPath={`/courses/${encodeURIComponent(id)}/update`}
                        showArchived={showArchived}
                        busy={s.busy}
                        onSubmitRename={handleInlineRename}
                      />
                      <button
                        type="button"
                        className="secondary"
                        aria-disabled={s.busy}
                        onClick={() =>
                          void s.runAction(
                            `/courses/${encodeURIComponent(id)}/${archived ? 'unarchive' : 'archive'}`,
                            { return_to: 'index', show_archived: String(showArchived) },
                            { focusFallback: () => coursesHeadingRef.current },
                          )
                        }
                      >
                        {archived ? `Restore ${title}` : `Archive ${title}`}
                      </button>
                    </div>
                  </article>
                </li>
              );
            })}
          </ul>
        ) : (
          <p className="empty-state">
            {showArchived
              ? 'No courses recorded yet.'
              : 'No active courses yet. Create a course for term-bound coursework and its reading list.'}
          </p>
        )}
      </section>

      <section className="projects-section" aria-labelledby="series-heading">
        <div className="projects-section-header">
          <div>
            <h2 id="series-heading" tabIndex={-1} ref={seriesHeadingRef}>
              Series
            </h2>
            <p className="hint">
              Recurring bodies of related projects without a syllabus, such as a weekly study or
              lesson series.
            </p>
          </div>
          <button
            type="button"
            className="secondary"
            aria-expanded={showNewSeries}
            aria-controls="new-series-panel"
            onClick={() => setShowNewSeries((open) => !open)}
          >
            {showNewSeries ? 'Close new series form' : 'Create a series'}
          </button>
        </div>

        <div id="new-series-panel" hidden={!showNewSeries} className="projects-create-panel">
          <form
            className="editor-form"
            onSubmit={(event) => {
              event.preventDefault();
              void s.runAction(
                '/series',
                {
                  title: seriesTitle,
                  description: seriesDescription,
                  work_record_enabled: String(seriesWorkRecord),
                  show_archived: String(showArchived),
                },
                {
                  onSuccess: () => {
                    setSeriesTitle('');
                    setSeriesDescription('');
                    setSeriesWorkRecord(false);
                    setShowNewSeries(false);
                  },
                  focusFallback: () => seriesHeadingRef.current,
                  focusScope: () => document.getElementById('new-series-panel'),
                },
              );
            }}
          >
            <label htmlFor="new-series-title">Series title</label>
            <input
              id="new-series-title"
              name="title"
              value={seriesTitle}
              onChange={(event) => setSeriesTitle(event.target.value)}
              maxLength={240}
              required
            />
            <label htmlFor="new-series-description">
              Description <span className="optional">(optional)</span>
            </label>
            <textarea
              id="new-series-description"
              name="description"
              rows={3}
              maxLength={4000}
              value={seriesDescription}
              onChange={(event) => setSeriesDescription(event.target.value)}
            />
            <label className="checkbox-label" htmlFor="new-series-work-record">
              <input
                id="new-series-work-record"
                type="checkbox"
                name="work_record_enabled"
                checked={seriesWorkRecord}
                onChange={(event) => setSeriesWorkRecord(event.target.checked)}
              />
              Enable Project work record by default for projects in this Series
            </label>
            <div className="form-actions">
              <button type="submit" aria-disabled={s.busy}>
                {s.busy ? 'Creating…' : 'Create series'}
              </button>
            </div>
          </form>
        </div>

        {seriesList.length > 0 ? (
          <ul className="project-card-list">
            {seriesList.map((item) => {
              const id = text(item.id);
              const title = text(item.title);
              const archived = item.archived === true;
              const projectCount = number(item.project_count);
              return (
                <li key={id}>
                  <article className="project-card">
                    <div className="project-card-header">
                      <h3>
                        <Link to={`/series/${encodeURIComponent(id)}`}>{title}</Link>
                      </h3>
                      {archived && <span className="status-badge">Archived</span>}
                    </div>
                    {Boolean(text(item.description)) && <p>{text(item.description)}</p>}
                    <p className="project-card-meta">
                      {projectCount} active {projectCount === 1 ? 'project' : 'projects'} ·{' '}
                      {item.work_record_enabled === true
                        ? 'Work record on by default'
                        : 'Work record off by default'}
                    </p>
                    <div className="project-card-actions">
                      <InlineRename
                        id={id}
                        entityKind="series"
                        currentTitle={title}
                        actionPath={`/series/${encodeURIComponent(id)}/update`}
                        showArchived={showArchived}
                        busy={s.busy}
                        onSubmitRename={handleInlineRename}
                      />
                      <button
                        type="button"
                        className="secondary"
                        aria-disabled={s.busy}
                        onClick={() =>
                          void s.runAction(
                            `/series/${encodeURIComponent(id)}/${archived ? 'unarchive' : 'archive'}`,
                            { return_to: 'index', show_archived: String(showArchived) },
                            { focusFallback: () => seriesHeadingRef.current },
                          )
                        }
                      >
                        {archived ? `Restore ${title}` : `Archive ${title}`}
                      </button>
                    </div>
                  </article>
                </li>
              );
            })}
          </ul>
        ) : (
          <p className="empty-state">
            {showArchived
              ? 'No series recorded yet.'
              : 'No active series yet. Create a series for recurring work without a syllabus.'}
          </p>
        )}
      </section>

      <section className="projects-section" aria-labelledby="projects-heading">
        <div className="projects-section-header">
          <div>
            <h2 id="projects-heading" tabIndex={-1} ref={projectsHeadingRef}>
              Projects
            </h2>
            <p className="hint">
              Individual pieces of work, optionally inside a Course or Series, or standing alone.
            </p>
          </div>
          <button
            type="button"
            className="secondary"
            aria-expanded={showNewProject}
            aria-controls="new-project-panel"
            onClick={() => setShowNewProject((open) => !open)}
          >
            {showNewProject ? 'Close new project form' : 'Create a project'}
          </button>
        </div>

        <div id="new-project-panel" hidden={!showNewProject} className="projects-create-panel">
          <form
            className="editor-form"
            onSubmit={(event) => {
              event.preventDefault();
              const submittedTitle = projectTitle;
              const submittedParent = effectiveProjectParent;
              const submittedDescription = projectDescription;
              const submittedPolicy = projectPolicy;
              const submittedWorkRecord = projectWorkRecord;
              const submittedRetainUntil = projectRetainUntil;
              void s.runAction(
                '/projects',
                {
                  title: submittedTitle,
                  parent: submittedParent,
                  description: submittedDescription,
                  ai_policy: submittedPolicy,
                  work_record_enabled: submittedWorkRecord,
                  retain_until: submittedRetainUntil,
                  show_archived: String(showArchived),
                },
                {
                  onSuccess: () => {
                    const current = projectDraftRef.current;
                    const untouched =
                      current.title === submittedTitle &&
                      current.parent === submittedParent &&
                      current.description === submittedDescription &&
                      current.policy === submittedPolicy &&
                      current.workRecord === submittedWorkRecord &&
                      current.retainUntil === submittedRetainUntil;
                    setProjectTitle((prev) => (prev === submittedTitle ? '' : prev));
                    setProjectParent((prev) => (prev === submittedParent ? 'standalone' : prev));
                    setProjectDescription((prev) => (prev === submittedDescription ? '' : prev));
                    setProjectPolicy((prev) => (prev === submittedPolicy ? '' : prev));
                    setProjectWorkRecord((prev) =>
                      prev === submittedWorkRecord ? 'default' : prev,
                    );
                    setProjectRetainUntil((prev) => (prev === submittedRetainUntil ? '' : prev));
                    if (untouched) setShowNewProject(false);
                  },
                  focusFallback: () => projectsHeadingRef.current,
                  focusScope: () => document.getElementById('new-project-panel'),
                },
              );
            }}
          >
            <div className="form-grid">
              <div>
                <label htmlFor="new-project-title">Project title</label>
                <input
                  id="new-project-title"
                  name="title"
                  value={projectTitle}
                  onChange={(event) => setProjectTitle(event.target.value)}
                  maxLength={240}
                  required
                />
              </div>
              <div>
                <label htmlFor="new-project-parent">Course or Series (optional)</label>
                <select
                  id="new-project-parent"
                  name="parent"
                  value={effectiveProjectParent}
                  onChange={(event) => setProjectParent(event.target.value)}
                >
                  <option value="standalone">Standalone project</option>
                  {activeCourses.length > 0 && (
                    <optgroup label="Courses">
                      {activeCourses.map((course) => (
                        <option key={text(course.id)} value={`course:${text(course.id)}`}>
                          {text(course.title)} ({text(course.term)})
                        </option>
                      ))}
                    </optgroup>
                  )}
                  {activeSeries.length > 0 && (
                    <optgroup label="Series">
                      {activeSeries.map((item) => (
                        <option key={text(item.id)} value={`series:${text(item.id)}`}>
                          {text(item.title)}
                        </option>
                      ))}
                    </optgroup>
                  )}
                </select>
              </div>
            </div>
            <label htmlFor="new-project-description">
              Description <span className="optional">(optional)</span>
            </label>
            <textarea
              id="new-project-description"
              name="description"
              rows={3}
              maxLength={4000}
              value={projectDescription}
              onChange={(event) => setProjectDescription(event.target.value)}
            />
            <label htmlFor="new-project-policy">
              Project AI policy note <span className="optional">(optional)</span>
            </label>
            <textarea
              id="new-project-policy"
              name="ai_policy"
              rows={3}
              maxLength={16000}
              value={projectPolicy}
              onChange={(event) => setProjectPolicy(event.target.value)}
            />
            <label htmlFor="new-project-work-record">Project work record</label>
            <select
              id="new-project-work-record"
              name="work_record_enabled"
              value={projectWorkRecord}
              onChange={(event) => setProjectWorkRecord(event.target.value)}
            >
              <option value="default">
                Follow default (on for Course projects, or Series setting)
              </option>
              <option value="true">Enable Project work record</option>
              <option value="false">Keep off for now</option>
            </select>
            <label htmlFor="new-project-retain-until">
              Retain work record until <span className="optional">(optional)</span>
            </label>
            <input
              id="new-project-retain-until"
              type="date"
              name="retain_until"
              value={projectRetainUntil}
              onChange={(event) => setProjectRetainUntil(event.target.value)}
              aria-describedby="new-project-retain-help"
            />
            <p id="new-project-retain-help" className="hint">
              Optional end date for this project’s retention window. Course projects inherit the
              Course’s date when this is left blank. Work records are never deleted automatically.
            </p>
            <div className="form-actions">
              <button type="submit" aria-disabled={s.busy}>
                {s.busy ? 'Creating…' : 'Create project'}
              </button>
            </div>
          </form>
        </div>

        {projects.length > 0 ? (
          <ul className="project-card-list">
            {projects.map((project) => {
              const id = text(project.id);
              const title = text(project.title);
              const archived = project.archived === true;
              return (
                <li key={id}>
                  <article className="project-card">
                    <div className="project-card-header">
                      <h3>
                        <Link to={`/projects/${encodeURIComponent(id)}`}>{title}</Link>
                      </h3>
                      {archived && <span className="status-badge">Archived</span>}
                    </div>
                    <p className="project-card-meta">
                      {parentLabel(project)}
                      {project.parent_archived === true ? ' (parent archived)' : ''} ·{' '}
                      {project.work_record_enabled === true ? 'Work record on' : 'Work record off'}
                    </p>
                    {Boolean(text(project.description)) && <p>{text(project.description)}</p>}
                    <div className="project-card-actions">
                      <InlineRename
                        id={id}
                        entityKind="project"
                        currentTitle={title}
                        actionPath={`/projects/${encodeURIComponent(id)}/update`}
                        showArchived={showArchived}
                        busy={s.busy}
                        onSubmitRename={handleInlineRename}
                      />
                      <button
                        type="button"
                        className="secondary"
                        aria-disabled={s.busy}
                        onClick={() =>
                          void s.runAction(
                            `/projects/${encodeURIComponent(id)}/${archived ? 'unarchive' : 'archive'}`,
                            { return_to: 'index', show_archived: String(showArchived) },
                            { focusFallback: () => projectsHeadingRef.current },
                          )
                        }
                      >
                        {archived ? `Restore ${title}` : `Archive ${title}`}
                      </button>
                    </div>
                  </article>
                </li>
              );
            })}
          </ul>
        ) : (
          <p className="empty-state">
            {showArchived
              ? 'No projects recorded yet.'
              : 'No active projects yet. Create a project to link research-use history by stable project identity.'}
          </p>
        )}
      </section>
    </div>
  );
}

function ReadingEntryRow({
  courseId,
  entry,
  busy,
  onSave,
  onRemove,
}: {
  courseId: string;
  entry: JsonObject;
  busy: boolean;
  onSave: (
    readingId: string,
    fields: Fields,
    focusBack: () => HTMLElement | null,
    focusScope: () => HTMLElement | null,
  ) => Promise<boolean>;
  onRemove: (readingId: string) => void;
}) {
  const readingId = text(entry.id);
  const title = text(entry.title);
  const [editing, setEditing] = useState(false);
  const [editTitle, setEditTitle] = useState(title);
  const [editAuthor, setEditAuthor] = useState(text(entry.author));
  const [editEdition, setEditEdition] = useState(text(entry.edition));
  const [editIsbn, setEditIsbn] = useState(text(entry.isbn));
  const [editRequirement, setEditRequirement] = useState(text(entry.requirement, 'required'));
  const editButtonRef = useRef<HTMLButtonElement>(null);
  const titleInputRef = useRef<HTMLInputElement>(null);
  const editFormRef = useRef<HTMLFormElement>(null);
  const focusFrameRef = useRef<number | null>(null);

  useEffect(() => {
    if (!editing) {
      setEditTitle(title);
      setEditAuthor(text(entry.author));
      setEditEdition(text(entry.edition));
      setEditIsbn(text(entry.isbn));
      setEditRequirement(text(entry.requirement, 'required'));
    }
  }, [editing, title, entry.author, entry.edition, entry.isbn, entry.requirement]);

  useEffect(() => {
    return () => {
      if (focusFrameRef.current !== null) cancelAnimationFrame(focusFrameRef.current);
    };
  }, []);

  function scheduleFocus(target: () => HTMLElement | null) {
    if (focusFrameRef.current !== null) cancelAnimationFrame(focusFrameRef.current);
    focusFrameRef.current = requestAnimationFrame(() => {
      focusFrameRef.current = null;
      target()?.focus();
    });
  }

  return (
    <li className="reading-entry">
      <div className="project-card-header">
        <h3>{title}</h3>
        <span className="status-badge">
          {text(entry.requirement) === 'recommended' ? 'Recommended' : 'Required'}
        </span>
      </div>
      <DefinitionList
        data={entry}
        labels={[
          ['author', 'Author'],
          ['edition', 'Edition'],
          ['isbn', 'ISBN'],
        ]}
      />
      <div className="project-card-actions">
        <button
          ref={editButtonRef}
          type="button"
          className="secondary"
          aria-expanded={editing}
          aria-controls={`edit-reading-${courseId}-${readingId}`}
          aria-disabled={busy}
          onClick={() => {
            if (busy) return;
            const next = !editing;
            setEditing(next);
            if (next) scheduleFocus(() => titleInputRef.current);
          }}
        >
          Edit {title}
        </button>
        <button
          type="button"
          className="secondary"
          aria-disabled={busy}
          onClick={() => {
            if (busy) return;
            onRemove(readingId);
          }}
        >
          Remove {title}
        </button>
      </div>
      {editing && (
        <form
          ref={editFormRef}
          id={`edit-reading-${courseId}-${readingId}`}
          className="inline-edit-form"
          onSubmit={(event) => {
            event.preventDefault();
            if (busy) return;
            void onSave(
              readingId,
              {
                title: editTitle,
                author: editAuthor,
                edition: editEdition,
                isbn: editIsbn,
                requirement: editRequirement,
              },
              () => editButtonRef.current,
              () => editFormRef.current,
            ).then((ok) => {
              if (ok) setEditing(false);
            });
          }}
        >
          <label htmlFor={`edit-reading-title-${readingId}`}>Title</label>
          <input
            ref={titleInputRef}
            id={`edit-reading-title-${readingId}`}
            name="title"
            value={editTitle}
            onChange={(event) => setEditTitle(event.target.value)}
            maxLength={400}
            required
          />
          <div className="form-grid">
            <div>
              <label htmlFor={`edit-reading-author-${readingId}`}>Author</label>
              <input
                id={`edit-reading-author-${readingId}`}
                name="author"
                value={editAuthor}
                onChange={(event) => setEditAuthor(event.target.value)}
                maxLength={400}
              />
            </div>
            <div>
              <label htmlFor={`edit-reading-edition-${readingId}`}>Edition</label>
              <input
                id={`edit-reading-edition-${readingId}`}
                name="edition"
                value={editEdition}
                onChange={(event) => setEditEdition(event.target.value)}
                maxLength={200}
              />
            </div>
          </div>
          <div className="form-grid">
            <div>
              <label htmlFor={`edit-reading-isbn-${readingId}`}>ISBN</label>
              <input
                id={`edit-reading-isbn-${readingId}`}
                name="isbn"
                value={editIsbn}
                onChange={(event) => setEditIsbn(event.target.value)}
                maxLength={40}
              />
            </div>
            <div>
              <label htmlFor={`edit-reading-req-${readingId}`}>Expectation</label>
              <select
                id={`edit-reading-req-${readingId}`}
                name="requirement"
                value={editRequirement}
                onChange={(event) => setEditRequirement(event.target.value)}
              >
                <option value="required">Required</option>
                <option value="recommended">Recommended</option>
              </select>
            </div>
          </div>
          <div className="inline-actions">
            <button type="submit" aria-disabled={busy}>
              {busy ? 'Saving…' : 'Save reading'}
            </button>
            <button
              type="button"
              className="secondary"
              aria-disabled={busy}
              onClick={() => {
                if (busy) return;
                setEditing(false);
                scheduleFocus(() => editButtonRef.current);
              }}
            >
              Cancel
            </button>
          </div>
        </form>
      )}
    </li>
  );
}

function CourseDetailContent({
  course,
  projects,
  s,
}: {
  course: JsonObject;
  projects: JsonObject[];
  s: ReturnType<typeof useProjectsPage>;
}) {
  const courseId = text(course.id);
  const archived = course.archived === true;
  const readingList = records(course.reading_list);

  const [term, setTerm] = useState(text(course.term));
  const [title, setTitle] = useState(text(course.title));
  const [aiPolicy, setAiPolicy] = useState(text(course.ai_policy));
  const [retainUntil, setRetainUntil] = useState(text(course.retain_until));

  const [newReadingTitle, setNewReadingTitle] = useState('');
  const [newReadingAuthor, setNewReadingAuthor] = useState('');
  const [newReadingEdition, setNewReadingEdition] = useState('');
  const [newReadingIsbn, setNewReadingIsbn] = useState('');
  const [newReadingReq, setNewReadingReq] = useState('required');

  const [newProjectTitle, setNewProjectTitle] = useState('');
  const [newProjectDescription, setNewProjectDescription] = useState('');

  const readingHeadingRef = useRef<HTMLHeadingElement>(null);

  useEffect(() => {
    setTerm(text(course.term));
    setTitle(text(course.title));
    setAiPolicy(text(course.ai_policy));
    setRetainUntil(text(course.retain_until));
  }, [courseId, course.term, course.title, course.ai_policy, course.retain_until]);

  return (
    <div className="projects-page">
      <p className="breadcrumb">
        <Link to="/projects">Courses, series, and projects</Link> / Course
      </p>
      <section className="page-intro">
        <p className="eyebrow">Course · {text(course.term)}</p>
        <h1>{text(course.title)}</h1>
        {archived && <p className="status-badge">Archived</p>}
      </section>

      <LiveRegions status={s.statusMessage} error={s.errorMessage} />

      <section className="projects-section" aria-labelledby="course-details-heading">
        <h2 id="course-details-heading">Course details and syllabus Project AI policy</h2>
        <form
          className="editor-form"
          onSubmit={(event) => {
            event.preventDefault();
            void s.runAction(`/courses/${encodeURIComponent(courseId)}/update`, {
              term,
              title,
              ai_policy: aiPolicy,
              retain_until: retainUntil,
              return_to: 'detail',
            });
          }}
        >
          <div className="form-grid">
            <div>
              <label htmlFor="course-detail-term">Term</label>
              <input
                id="course-detail-term"
                name="term"
                value={term}
                onChange={(event) => setTerm(event.target.value)}
                maxLength={120}
                required
              />
            </div>
            <div>
              <label htmlFor="course-detail-title">Course title</label>
              <input
                id="course-detail-title"
                name="title"
                value={title}
                onChange={(event) => setTitle(event.target.value)}
                maxLength={240}
                required
              />
            </div>
          </div>
          <label htmlFor="course-detail-retain-until">
            Retain work records until <span className="optional">(optional)</span>
          </label>
          <input
            id="course-detail-retain-until"
            type="date"
            name="retain_until"
            value={retainUntil}
            onChange={(event) => setRetainUntil(event.target.value)}
            aria-describedby="course-retain-help"
          />
          <p id="course-retain-help" className="hint">
            Optional end date for the term and appeal window. Projects in this Course inherit this
            date unless overridden. Work records are never deleted automatically.
          </p>
          <label htmlFor="course-detail-policy">Syllabus Project AI policy</label>
          <textarea
            id="course-detail-policy"
            name="ai_policy"
            rows={6}
            maxLength={16000}
            value={aiPolicy}
            onChange={(event) => setAiPolicy(event.target.value)}
            aria-describedby="course-policy-help"
          />
          <p id="course-policy-help" className="hint">
            Paste the syllabus AI policy for this Course. A Project AI policy can narrow, never
            broaden, what a source’s AI processing permission allows.
          </p>
          <div className="form-actions">
            <button type="submit" aria-disabled={s.busy}>
              {s.busy ? 'Saving…' : 'Save course details'}
            </button>
            <button
              type="button"
              className="secondary"
              aria-disabled={s.busy}
              onClick={() =>
                void s.runAction(
                  `/courses/${encodeURIComponent(courseId)}/${archived ? 'unarchive' : 'archive'}`,
                  { return_to: 'detail' },
                )
              }
            >
              {archived ? 'Restore course' : 'Archive course'}
            </button>
          </div>
        </form>
      </section>

      <section className="projects-section" aria-labelledby="reading-list-heading">
        <h2 id="reading-list-heading" tabIndex={-1} ref={readingHeadingRef}>
          Reading list
        </h2>
        <p className="hint">
          Required and recommended readings are expectations for this Course, not evidence that the
          library holds or has inspected them.
        </p>

        {readingList.length > 0 ? (
          <ul className="reading-list">
            {readingList.map((entry) => (
              <ReadingEntryRow
                key={text(entry.id)}
                courseId={courseId}
                entry={entry}
                busy={s.busy}
                onSave={async (readingId, fields, focusBack, focusScope) => {
                  const result = await s.runAction(
                    `/courses/${encodeURIComponent(courseId)}/readings/${encodeURIComponent(readingId)}/update`,
                    fields,
                    { focusFallback: focusBack, focusScope },
                  );
                  return result !== undefined;
                }}
                onRemove={(readingId) => {
                  void s.runAction(
                    `/courses/${encodeURIComponent(courseId)}/readings/${encodeURIComponent(readingId)}/remove`,
                    {},
                    { focusFallback: () => readingHeadingRef.current },
                  );
                }}
              />
            ))}
          </ul>
        ) : (
          <p className="empty-state">No readings recorded for this Course yet.</p>
        )}

        <form
          className="editor-form projects-subform"
          onSubmit={(event) => {
            event.preventDefault();
            void s.runAction(
              `/courses/${encodeURIComponent(courseId)}/readings`,
              {
                title: newReadingTitle,
                author: newReadingAuthor,
                edition: newReadingEdition,
                isbn: newReadingIsbn,
                requirement: newReadingReq,
              },
              {
                onSuccess: () => {
                  setNewReadingTitle('');
                  setNewReadingAuthor('');
                  setNewReadingEdition('');
                  setNewReadingIsbn('');
                  setNewReadingReq('required');
                },
              },
            );
          }}
        >
          <h3>Add a reading list entry</h3>
          <label htmlFor="reading-title">Title</label>
          <input
            id="reading-title"
            name="title"
            value={newReadingTitle}
            onChange={(event) => setNewReadingTitle(event.target.value)}
            maxLength={400}
            required
          />
          <div className="form-grid">
            <div>
              <label htmlFor="reading-author">
                Author <span className="optional">(optional)</span>
              </label>
              <input
                id="reading-author"
                name="author"
                value={newReadingAuthor}
                onChange={(event) => setNewReadingAuthor(event.target.value)}
                maxLength={400}
              />
            </div>
            <div>
              <label htmlFor="reading-edition">
                Edition <span className="optional">(optional)</span>
              </label>
              <input
                id="reading-edition"
                name="edition"
                value={newReadingEdition}
                onChange={(event) => setNewReadingEdition(event.target.value)}
                maxLength={200}
              />
            </div>
          </div>
          <div className="form-grid">
            <div>
              <label htmlFor="reading-isbn">
                ISBN <span className="optional">(optional)</span>
              </label>
              <input
                id="reading-isbn"
                name="isbn"
                value={newReadingIsbn}
                onChange={(event) => setNewReadingIsbn(event.target.value)}
                maxLength={40}
              />
            </div>
            <div>
              <label htmlFor="reading-requirement">Expectation</label>
              <select
                id="reading-requirement"
                name="requirement"
                value={newReadingReq}
                onChange={(event) => setNewReadingReq(event.target.value)}
              >
                <option value="required">Required</option>
                <option value="recommended">Recommended</option>
              </select>
            </div>
          </div>
          <div className="form-actions">
            <button type="submit" aria-disabled={s.busy}>
              {s.busy ? 'Adding…' : 'Add to reading list'}
            </button>
          </div>
        </form>
      </section>

      <section className="projects-section" aria-labelledby="course-projects-heading">
        <h2 id="course-projects-heading">Projects in this Course</h2>
        {projects.length > 0 ? (
          <ul className="project-card-list">
            {projects.map((project) => (
              <li key={text(project.id)}>
                <article className="project-card">
                  <div className="project-card-header">
                    <h3>
                      <Link to={`/projects/${encodeURIComponent(text(project.id))}`}>
                        {text(project.title)}
                      </Link>
                    </h3>
                    {project.archived === true && <span className="status-badge">Archived</span>}
                  </div>
                  {Boolean(text(project.description)) && <p>{text(project.description)}</p>}
                </article>
              </li>
            ))}
          </ul>
        ) : (
          <p className="empty-state">No projects belong to this Course yet.</p>
        )}

        {archived ? (
          <p className="hint">Restore this Course before creating new projects inside it.</p>
        ) : (
          <form
            className="editor-form projects-subform"
            onSubmit={(event) => {
              event.preventDefault();
              void s.runAction(
                `/courses/${encodeURIComponent(courseId)}/projects`,
                { title: newProjectTitle, description: newProjectDescription },
                {
                  onSuccess: () => {
                    setNewProjectTitle('');
                    setNewProjectDescription('');
                  },
                },
              );
            }}
          >
            <h3>Create a project in this Course</h3>
            <label htmlFor="course-project-title">Project title</label>
            <input
              id="course-project-title"
              name="title"
              value={newProjectTitle}
              onChange={(event) => setNewProjectTitle(event.target.value)}
              maxLength={240}
              required
            />
            <label htmlFor="course-project-description">
              Description <span className="optional">(optional)</span>
            </label>
            <textarea
              id="course-project-description"
              name="description"
              rows={3}
              maxLength={4000}
              value={newProjectDescription}
              onChange={(event) => setNewProjectDescription(event.target.value)}
            />
            <div className="form-actions">
              <button type="submit" aria-disabled={s.busy}>
                {s.busy ? 'Creating…' : 'Create project'}
              </button>
            </div>
          </form>
        )}
      </section>
    </div>
  );
}

export function CourseDetailPage() {
  const s = useProjectsPage();
  if (!s.page) {
    return <ProjectsLoading query={s.query} status={s.statusMessage} error={s.errorMessage} />;
  }
  const course = object(s.data.course);
  return (
    <CourseDetailContent
      key={text(course.id)}
      course={course}
      projects={records(s.data.projects)}
      s={s}
    />
  );
}

function SeriesDetailContent({
  series,
  projects,
  s,
}: {
  series: JsonObject;
  projects: JsonObject[];
  s: ReturnType<typeof useProjectsPage>;
}) {
  const seriesId = text(series.id);
  const archived = series.archived === true;
  const [title, setTitle] = useState(text(series.title));
  const [description, setDescription] = useState(text(series.description));
  const [workRecordEnabled, setWorkRecordEnabled] = useState(series.work_record_enabled === true);
  const [newProjectTitle, setNewProjectTitle] = useState('');
  const [newProjectDescription, setNewProjectDescription] = useState('');

  useEffect(() => {
    setTitle(text(series.title));
    setDescription(text(series.description));
    setWorkRecordEnabled(series.work_record_enabled === true);
  }, [seriesId, series.title, series.description, series.work_record_enabled]);

  return (
    <div className="projects-page">
      <p className="breadcrumb">
        <Link to="/projects">Courses, series, and projects</Link> / Series
      </p>
      <section className="page-intro">
        <p className="eyebrow">Series</p>
        <h1>{text(series.title)}</h1>
        {archived && <p className="status-badge">Archived</p>}
        <p className="lede">Recurring work without a syllabus or reading list.</p>
      </section>

      <LiveRegions status={s.statusMessage} error={s.errorMessage} />

      <section className="projects-section" aria-labelledby="series-details-heading">
        <h2 id="series-details-heading">Series details</h2>
        <form
          className="editor-form"
          onSubmit={(event) => {
            event.preventDefault();
            void s.runAction(`/series/${encodeURIComponent(seriesId)}/update`, {
              title,
              description,
              work_record_enabled: String(workRecordEnabled),
              return_to: 'detail',
            });
          }}
        >
          <label htmlFor="series-detail-title">Series title</label>
          <input
            id="series-detail-title"
            name="title"
            value={title}
            onChange={(event) => setTitle(event.target.value)}
            maxLength={240}
            required
          />
          <label htmlFor="series-detail-description">
            Description <span className="optional">(optional)</span>
          </label>
          <textarea
            id="series-detail-description"
            name="description"
            rows={4}
            maxLength={4000}
            value={description}
            onChange={(event) => setDescription(event.target.value)}
          />
          <label className="checkbox-label" htmlFor="series-detail-work-record">
            <input
              id="series-detail-work-record"
              type="checkbox"
              name="work_record_enabled"
              checked={workRecordEnabled}
              onChange={(event) => setWorkRecordEnabled(event.target.checked)}
            />
            Enable Project work record by default for projects in this Series
          </label>
          <p className="hint">
            Projects in this Series without a per-project override inherit this setting. Turning it
            off never deletes existing work records.
          </p>
          <div className="form-actions">
            <button type="submit" aria-disabled={s.busy}>
              {s.busy ? 'Saving…' : 'Save series details'}
            </button>
            <button
              type="button"
              className="secondary"
              aria-disabled={s.busy}
              onClick={() =>
                void s.runAction(
                  `/series/${encodeURIComponent(seriesId)}/${archived ? 'unarchive' : 'archive'}`,
                  { return_to: 'detail' },
                )
              }
            >
              {archived ? 'Restore series' : 'Archive series'}
            </button>
          </div>
        </form>
      </section>

      <section className="projects-section" aria-labelledby="series-projects-heading">
        <h2 id="series-projects-heading">Projects in this Series</h2>
        {projects.length > 0 ? (
          <ul className="project-card-list">
            {projects.map((project) => (
              <li key={text(project.id)}>
                <article className="project-card">
                  <div className="project-card-header">
                    <h3>
                      <Link to={`/projects/${encodeURIComponent(text(project.id))}`}>
                        {text(project.title)}
                      </Link>
                    </h3>
                    {project.archived === true && <span className="status-badge">Archived</span>}
                  </div>
                  {Boolean(text(project.description)) && <p>{text(project.description)}</p>}
                </article>
              </li>
            ))}
          </ul>
        ) : (
          <p className="empty-state">No projects belong to this Series yet.</p>
        )}

        {archived ? (
          <p className="hint">Restore this Series before creating new projects inside it.</p>
        ) : (
          <form
            className="editor-form projects-subform"
            onSubmit={(event) => {
              event.preventDefault();
              void s.runAction(
                `/series/${encodeURIComponent(seriesId)}/projects`,
                { title: newProjectTitle, description: newProjectDescription },
                {
                  onSuccess: () => {
                    setNewProjectTitle('');
                    setNewProjectDescription('');
                  },
                },
              );
            }}
          >
            <h3>Create a project in this Series</h3>
            <label htmlFor="series-project-title">Project title</label>
            <input
              id="series-project-title"
              name="title"
              value={newProjectTitle}
              onChange={(event) => setNewProjectTitle(event.target.value)}
              maxLength={240}
              required
            />
            <label htmlFor="series-project-description">
              Description <span className="optional">(optional)</span>
            </label>
            <textarea
              id="series-project-description"
              name="description"
              rows={3}
              maxLength={4000}
              value={newProjectDescription}
              onChange={(event) => setNewProjectDescription(event.target.value)}
            />
            <div className="form-actions">
              <button type="submit" aria-disabled={s.busy}>
                {s.busy ? 'Creating…' : 'Create project'}
              </button>
            </div>
          </form>
        )}
      </section>
    </div>
  );
}

export function SeriesDetailPage() {
  const s = useProjectsPage();
  if (!s.page) {
    return <ProjectsLoading query={s.query} status={s.statusMessage} error={s.errorMessage} />;
  }
  const series = object(s.data.series);
  return (
    <SeriesDetailContent
      key={text(series.id)}
      series={series}
      projects={records(s.data.projects)}
      s={s}
    />
  );
}

const POLICY_RULE_LABELS: Record<string, string> = {
  forbid_all_ai: 'Forbid all agent AI commands',
  forbid_proofreading: 'Forbid BYO-agent proofreading passes',
  forbid_search: 'Forbid agent search',
  forbid_semantic_search: 'Forbid agent semantic search',
  forbid_reading: 'Forbid agent passage reading',
  forbid_contents: 'Forbid agent contents listing',
  forbid_citation_drafting: 'Forbid agent citation drafting',
  forbid_record_use: 'Forbid agent research-use recording',
};

const POLICY_SOURCE_LABELS: Record<string, string> = {
  course: 'Course syllabus',
  project: 'Project rule',
  course_and_project: 'Course & Project',
  overridden: 'Overridden by author',
  none: 'Allowed',
};

function ProjectAiPolicyRestrictionsPanel({
  project,
  archived,
  s,
}: {
  project: JsonObject;
  archived: boolean;
  s: ReturnType<typeof useProjectsPage>;
}) {
  const projectId = text(project.id);
  const encodedId = encodeURIComponent(projectId);
  const effective = object(project.effective_ai_policy_restrictions);
  const sources = object(project.ai_policy_restriction_sources);
  const overrides = records(project.active_ai_policy_overrides);

  const activeRestrictions = Object.entries(effective).filter(([, active]) => active === true);
  const blockedRule =
    effective.forbid_all_ai === true
      ? 'forbid_all_ai'
      : effective.forbid_proofreading === true
        ? 'forbid_proofreading'
        : '';

  const [selectedRule, setSelectedRule] = useState(blockedRule || 'forbid_proofreading');
  const [overrideReason, setOverrideReason] = useState('');
  const [revokeReasons, setRevokeReasons] = useState<Record<string, string>>({});
  const headingRef = useRef<HTMLHeadingElement>(null);

  const availableRules = activeRestrictions.map(([rule]) => rule);
  const effectiveRule = availableRules.includes(selectedRule)
    ? selectedRule
    : availableRules[0] || '';

  if (activeRestrictions.length === 0 && overrides.length === 0) {
    return null;
  }

  return (
    <aside
      className="notice policy-box project-policy-restrictions"
      aria-labelledby="project-policy-restrictions-heading"
    >
      <h2 id="project-policy-restrictions-heading" ref={headingRef} tabIndex={-1}>
        Project AI policy rules and author overrides
      </h2>
      {blockedRule ? (
        <p className="policy-text">
          <strong>Proofreading status:</strong> Blocked by active rule <code>{blockedRule}</code>{' '}
          (source:{' '}
          {POLICY_SOURCE_LABELS[text(sources[blockedRule], 'none')] ??
            humanize(text(sources[blockedRule]))}
          ). Agent runs cannot record an override on the author’s behalf.
        </p>
      ) : (
        <p className="policy-text">
          <strong>Proofreading status:</strong> Allowed under current Project AI policy rules.
        </p>
      )}

      {activeRestrictions.length > 0 && (
        <ul className="project-policy-rules-list">
          {activeRestrictions.map(([rule]) => {
            const source = text(sources[rule], 'none');
            return (
              <li key={rule}>
                <code>{rule}</code> — {POLICY_RULE_LABELS[rule] ?? humanize(rule)} (
                {POLICY_SOURCE_LABELS[source] ?? humanize(source)})
              </li>
            );
          })}
        </ul>
      )}

      {overrides.length > 0 && (
        <div className="project-policy-overrides">
          <h3>Active author overrides</h3>
          <ul className="project-policy-overrides-list">
            {overrides.map((item) => {
              const overrideId = text(item.id);
              const rule = text(item.rule);
              const reason = text(item.reason);
              const actor = object(item.actor);
              const revokeReason = revokeReasons[overrideId] ?? '';
              return (
                <li key={overrideId} className="project-policy-override-item">
                  <p>
                    <code>{overrideId}</code> overrides <code>{rule}</code> — “{reason}” (recorded
                    by {text(actor.name, 'Author')})
                  </p>
                  {!archived && (
                    <form
                      className="inline-edit-form"
                      onSubmit={(event) => {
                        event.preventDefault();
                        if (s.busy) return;
                        void s.runAction(
                          `/projects/${encodedId}/ai-policy/overrides/revoke`,
                          {
                            override_id: overrideId,
                            reason: revokeReason.trim(),
                          },
                          {
                            onSuccess: () => {
                              setRevokeReasons((prev) => {
                                if ((prev[overrideId] ?? '') !== revokeReason) return prev;
                                const next = { ...prev };
                                delete next[overrideId];
                                return next;
                              });
                            },
                            focusFallback: () => headingRef.current,
                          },
                        );
                      }}
                    >
                      <label htmlFor={`revoke-reason-${overrideId}`}>
                        Revoke reason for {overrideId} <span className="optional">(optional)</span>
                      </label>
                      <input
                        id={`revoke-reason-${overrideId}`}
                        type="text"
                        maxLength={2000}
                        value={revokeReason}
                        onChange={(event) => {
                          const val = event.target.value;
                          setRevokeReasons((prev) => ({ ...prev, [overrideId]: val }));
                        }}
                      />
                      <button type="submit" aria-disabled={s.busy}>
                        Revoke override {overrideId}
                      </button>
                    </form>
                  )}
                </li>
              );
            })}
          </ul>
        </div>
      )}

      {!archived && blockedRule && (
        <form
          className="projects-subform project-policy-override-form"
          onSubmit={(event) => {
            event.preventDefault();
            if (s.busy) return;
            const submittedReason = overrideReason;
            if (!submittedReason.trim()) {
              s.announceError('Provide an author override reason before submitting.');
              return;
            }
            void s.runAction(
              `/projects/${encodedId}/ai-policy/overrides`,
              {
                rule: effectiveRule,
                reason: submittedReason.trim(),
              },
              {
                onSuccess: () => {
                  setOverrideReason((cur) => (cur === submittedReason ? '' : cur));
                },
                focusFallback: () => headingRef.current,
              },
            );
          }}
        >
          <h3>Record author override</h3>
          <p className="hint">
            Record an explicit author-approved exception only when permitted by your course or
            editorial guidelines.
          </p>
          <label htmlFor="project-override-rule">Policy rule to override</label>
          <select
            id="project-override-rule"
            name="rule"
            value={effectiveRule}
            onChange={(event) => setSelectedRule(event.target.value)}
          >
            {availableRules.map((rule) => (
              <option key={rule} value={rule}>
                {rule} — {POLICY_RULE_LABELS[rule] ?? humanize(rule)}
              </option>
            ))}
          </select>
          <label htmlFor="project-override-reason">Author override reason</label>
          <input
            id="project-override-reason"
            name="reason"
            type="text"
            maxLength={2000}
            value={overrideReason}
            onChange={(event) => setOverrideReason(event.target.value)}
            placeholder="Instructor approved local proofreading check"
          />
          <div className="form-actions">
            <button type="submit" aria-disabled={s.busy}>
              Record author override
            </button>
          </div>
        </form>
      )}
    </aside>
  );
}

function ProjectDetailContent({
  project,
  usageEntries,
  workRecord,
  quotationAcknowledgments,
  preSubmissionReport,
  producedFingerprint,
  fingerprintVerification,
  s,
}: {
  project: JsonObject;
  usageEntries: JsonObject[];
  workRecord: JsonObject;
  quotationAcknowledgments: JsonObject[];
  preSubmissionReport: JsonObject | null;
  producedFingerprint: JsonObject | null;
  fingerprintVerification: JsonObject | null;
  s: ReturnType<typeof useProjectsPage>;
}) {
  const projectId = text(project.id);
  const archived = project.archived === true;
  const submitted =
    project.submitted === true ||
    Boolean(
      workRecord.latest_submission &&
      typeof workRecord.latest_submission === 'object' &&
      !Array.isArray(workRecord.latest_submission),
    );
  const parentType = text(project.parent_type);
  const parentId = text(project.parent_id);
  const parentTitle = text(project.parent_title);
  const parentTerm = text(project.parent_term);
  const coursePolicy = text(project.course_ai_policy);
  const courseRetainUntil = text(project.course_retain_until);

  const [title, setTitle] = useState(text(project.title));
  const [description, setDescription] = useState(text(project.description));
  const [aiPolicy, setAiPolicy] = useState(text(project.ai_policy));
  const [retainUntil, setRetainUntil] = useState(text(project.retain_until));

  useEffect(() => {
    setTitle(text(project.title));
    setDescription(text(project.description));
    setAiPolicy(text(project.ai_policy));
    setRetainUntil(text(project.retain_until));
  }, [projectId, project.title, project.description, project.ai_policy, project.retain_until]);

  return (
    <div className="projects-page">
      <p className="breadcrumb">
        <Link to="/projects">Courses, series, and projects</Link>
        {parentType === 'course' && parentId ? (
          <>
            {' '}
            / <Link to={`/courses/${encodeURIComponent(parentId)}`}>{parentTitle}</Link>
          </>
        ) : parentType === 'series' && parentId ? (
          <>
            {' '}
            / <Link to={`/series/${encodeURIComponent(parentId)}`}>{parentTitle}</Link>
          </>
        ) : null}{' '}
        / Project
      </p>
      <section className="page-intro">
        <p className="eyebrow">Project</p>
        <h1>{text(project.title)}</h1>
        <p className="lede">
          {parentType === 'course' && parentId ? (
            <>
              Course:{' '}
              <Link to={`/courses/${encodeURIComponent(parentId)}`}>
                {parentTitle}
                {parentTerm ? ` (${parentTerm})` : ''}
              </Link>
            </>
          ) : parentType === 'series' && parentId ? (
            <>
              Series: <Link to={`/series/${encodeURIComponent(parentId)}`}>{parentTitle}</Link>
            </>
          ) : (
            'Standalone project'
          )}
        </p>
        {archived && <p className="status-badge">Archived</p>}
        {submitted && <p className="status-badge">Submitted</p>}
      </section>

      <LiveRegions status={s.statusMessage} error={s.errorMessage} />

      {parentType === 'course' && coursePolicy && (
        <aside className="notice policy-box" aria-labelledby="inherited-policy-heading">
          <h2 id="inherited-policy-heading">Course syllabus Project AI policy</h2>
          <p className="policy-text">{coursePolicy}</p>
          <p className="hint">
            <Link to={`/courses/${encodeURIComponent(parentId)}`}>
              Edit syllabus policy on {parentTitle}
            </Link>
            . A Project AI policy can narrow, never broaden, a source’s AI processing permission.
          </p>
        </aside>
      )}

      <ProjectAiPolicyRestrictionsPanel
        key={`policy-${projectId}`}
        project={project}
        archived={archived}
        s={s}
      />

      <section className="projects-section" aria-labelledby="project-details-heading">
        <h2 id="project-details-heading">Project details</h2>
        <form
          className="editor-form"
          onSubmit={(event) => {
            event.preventDefault();
            void s.runAction(`/projects/${encodeURIComponent(projectId)}/update`, {
              title,
              description,
              ai_policy: aiPolicy,
              retain_until: retainUntil,
              return_to: 'detail',
            });
          }}
        >
          <label htmlFor="project-detail-title">Project title</label>
          <input
            id="project-detail-title"
            name="title"
            value={title}
            onChange={(event) => setTitle(event.target.value)}
            maxLength={240}
            required
          />
          <label htmlFor="project-detail-description">
            Description <span className="optional">(optional)</span>
          </label>
          <textarea
            id="project-detail-description"
            name="description"
            rows={4}
            maxLength={4000}
            value={description}
            onChange={(event) => setDescription(event.target.value)}
          />
          <label htmlFor="project-detail-policy">
            Project AI policy note <span className="optional">(optional)</span>
          </label>
          <textarea
            id="project-detail-policy"
            name="ai_policy"
            rows={4}
            maxLength={16000}
            value={aiPolicy}
            onChange={(event) => setAiPolicy(event.target.value)}
          />
          <label htmlFor="project-detail-retain-until">
            Retain work record until <span className="optional">(optional)</span>
          </label>
          <input
            id="project-detail-retain-until"
            type="date"
            name="retain_until"
            value={retainUntil}
            onChange={(event) => setRetainUntil(event.target.value)}
            aria-describedby="project-retain-help"
          />
          <p id="project-retain-help" className="hint">
            {parentType === 'course' && !retainUntil && courseRetainUntil
              ? `Currently inheriting the Course retention date (${courseRetainUntil}). Set a date here to override it. Work records are never deleted automatically.`
              : 'Optional end date for this project’s retention window. Work records are never deleted automatically.'}
          </p>
          <div className="form-actions">
            <button type="submit" aria-disabled={s.busy}>
              {s.busy ? 'Saving…' : 'Save project details'}
            </button>
            <button
              type="button"
              className="secondary"
              aria-disabled={s.busy}
              onClick={() =>
                void s.runAction(
                  `/projects/${encodeURIComponent(projectId)}/${archived ? 'unarchive' : 'archive'}`,
                  { return_to: 'detail' },
                )
              }
            >
              {archived ? 'Restore project' : 'Archive project'}
            </button>
          </div>
        </form>
      </section>

      <section className="projects-section" aria-labelledby="project-studio-heading">
        <h2 id="project-studio-heading">Check &amp; Proofread Studio</h2>
        <p>
          Bring in an exported <code>.docx</code> or <code>.md</code> draft (drop, file picker, or
          latest draft in Downloads) to run a quotation check, save a private draft snapshot, and
          review earlier proofreading passes in one local workspace.
        </p>
        <p>
          <Link className="button" to={`/projects/${encodeURIComponent(projectId)}/studio`}>
            Open Check &amp; Proofread Studio
          </Link>
        </p>
      </section>

      <section className="projects-section" aria-labelledby="project-quotation-check-heading">
        <h2 id="project-quotation-check-heading">Quotation check</h2>
        <p>
          Check a .docx (body and footnotes, including unlinked Zotero citations), Markdown, or
          plain-text draft against matched sources using the citation locator ladder.
        </p>
        <p className="hint">
          Active discrepancy acknowledgments for this Project:{' '}
          <strong>{quotationAcknowledgments.length}</strong>.
        </p>
        <p>
          <Link
            className="button"
            to={`/projects/${encodeURIComponent(projectId)}/quotation-check`}
          >
            Check draft quotations
          </Link>
        </p>
      </section>

      <PreSubmissionCheckSection
        key={`presub-${projectId}`}
        project={project}
        workRecord={workRecord}
        initialReport={preSubmissionReport}
        busy={s.busy}
        runAction={s.runAction}
        announceStatus={s.announceStatus}
        announceError={s.announceError}
      />

      <SubmissionSealSection
        key={`seal-${projectId}`}
        project={project}
        workRecord={workRecord}
        initialReport={preSubmissionReport}
        producedFingerprint={producedFingerprint}
        busy={s.busy}
        runAction={s.runAction}
        runDownload={s.runDownload}
        announceStatus={s.announceStatus}
        announceError={s.announceError}
      />

      <WorkRecordSection
        key={projectId}
        project={project}
        workRecord={workRecord}
        producedFingerprint={producedFingerprint}
        fingerprintVerification={fingerprintVerification}
        busy={s.busy}
        runAction={s.runAction}
        runDownload={s.runDownload}
        announceStatus={s.announceStatus}
        announceError={s.announceError}
      />

      <section className="projects-section" aria-labelledby="project-history-heading">
        <h2 id="project-history-heading">Research history</h2>
        {usageEntries.length > 0 ? (
          <ol className="history-list">
            {usageEntries.map((entry, index) => {
              const href = entry.selection_id
                ? `/selections/${encodeURIComponent(text(entry.selection_id))}?action=record`
                : entry.unit_id
                  ? `/units/${encodeURIComponent(text(entry.unit_id))}`
                  : entry.passage_id
                    ? `/read/${encodeURIComponent(text(entry.passage_id))}`
                    : '';
              return (
                <li key={text(entry.id, String(index))}>
                  <article>
                    <h3>
                      {href ? (
                        <Link to={href}>{text(entry.title, 'Saved source')}</Link>
                      ) : (
                        text(entry.title, 'Research note')
                      )}
                    </h3>
                    <DefinitionList
                      data={{
                        ...entry,
                        kind: humanize(text(entry.kind)),
                        purpose: humanize(text(entry.purpose)),
                        target_scope: humanize(text(entry.target_scope)),
                      }}
                      labels={[
                        ['target_scope', 'Source scope'],
                        ['created_at', 'Recorded'],
                        ['kind', 'Activity'],
                        ['purpose', 'Purpose'],
                        ['attribution', 'Attribution'],
                        ['location', 'Source location'],
                        ['notes', 'Your note'],
                      ]}
                    />
                  </article>
                </li>
              );
            })}
          </ol>
        ) : (
          <p className="empty-state">
            No research uses linked to this Project yet. Open any passage, reading unit, or saved
            selection and choose this Project in “Keep a research note.”
          </p>
        )}
      </section>
    </div>
  );
}

export function ProjectDetailPage() {
  const s = useProjectsPage();
  if (!s.page) {
    return <ProjectsLoading query={s.query} status={s.statusMessage} error={s.errorMessage} />;
  }
  const project = object(s.data.project);
  const rawProducedFp = s.data.produced_fingerprint;
  const producedFingerprint =
    rawProducedFp && typeof rawProducedFp === 'object' && !Array.isArray(rawProducedFp)
      ? rawProducedFp
      : null;
  const rawFpVer = s.data.fingerprint_verification;
  const fingerprintVerification =
    rawFpVer && typeof rawFpVer === 'object' && !Array.isArray(rawFpVer) ? rawFpVer : null;
  const rawPreSubReport = s.data.pre_submission_report;
  const preSubmissionReport =
    rawPreSubReport && typeof rawPreSubReport === 'object' && !Array.isArray(rawPreSubReport)
      ? rawPreSubReport
      : null;
  return (
    <ProjectDetailContent
      key={text(project.id)}
      project={project}
      usageEntries={records(s.data.usage_entries)}
      workRecord={object(s.data.work_record)}
      quotationAcknowledgments={records(s.data.quotation_acknowledgments)}
      preSubmissionReport={preSubmissionReport}
      producedFingerprint={producedFingerprint}
      fingerprintVerification={fingerprintVerification}
      s={s}
    />
  );
}
