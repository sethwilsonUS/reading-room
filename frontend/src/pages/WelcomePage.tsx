import { useCallback, useEffect, useId, useRef, useState, type FormEvent } from 'react';
import { Link, useNavigate, useSearchParams } from 'react-router-dom';
import { useQueryClient } from '@tanstack/react-query';
import { ApiError, pageKey, usePage, type UiPage } from '../api';
import {
  FONT_OPTIONS,
  SCALE_OPTIONS,
  THEME_OPTIONS,
  fontLabel,
  getPreferencesState,
  themeLabel,
  useReadingPreferences,
} from '../preferences';
import { ErrorMessage } from '../ui';
import {
  WELCOME_STEP_IDS,
  apiWelcomeBooksFolder,
  apiWelcomeComplete,
  apiWelcomeDemoCite,
  apiWelcomeDemoOverview,
  apiWelcomeDemoRead,
  apiWelcomeDemoSearch,
  apiWelcomeProgress,
  apiWelcomeSkip,
  formatBookCount,
  isWelcomeStepId,
  parseWelcomeData,
  type WelcomeData,
  type WelcomeDemoCite,
  type WelcomeDemoOverview,
  type WelcomeDemoRead,
  type WelcomeDemoSearch,
  type WelcomeStepId,
} from '../welcomeApi';

const THEME_DESCRIPTIONS: Record<string, string> = {
  system: 'Matches your Mac light or dark appearance automatically.',
  paper: 'Warm paper background with dark ink for daytime reading.',
  dark: 'Low-glare dark surface with warm light ink.',
  'high-contrast': 'Black background with maximum contrast and strong borders.',
};

const TOUR_PLACES = [
  {
    id: 'library',
    name: 'Library',
    summary:
      'Search across your books locally with exact search, browse The shelves, read PDFs or check passages in context, inspect citation drafts, and bring in new books through Book intake. Your original book files stay untouched on this Mac.',
    links: [
      { to: '/', label: 'Open Search' },
      { to: '/books', label: 'Open The shelves' },
      { to: '/intake', label: 'Open Book intake' },
    ],
  },
  {
    id: 'projects',
    name: 'Projects',
    summary:
      'Group reading lists by Course and keep each paper or workshop in its own Project. Each Project holds your selections, quotation receipts, work notes, Project AI policy, and append-only Project work record.',
    links: [{ to: '/projects', label: 'Open Courses & projects' }],
  },
  {
    id: 'chat',
    name: 'Chat',
    summary:
      'Talk with the optional AI assistant in a Private chat (outside any work record) or inside a Project, where Assistant chats are recorded live and follow your course chat-activity rules. Sources marked local only send Passage pointers rather than their wording.',
    links: [{ to: '/chat', label: 'Open Chat' }],
  },
  {
    id: 'studio',
    name: 'Check & Proofread Studio',
    summary:
      'Write in your own editor such as Google Docs, then bring an exported draft into a Project’s Check & Proofread Studio for local quotation checks, footnote checks, dated Draft snapshots, and optional proofreading passes with Withheld quotations.',
    links: [{ to: '/projects', label: 'Find Studio inside a Project' }],
  },
  {
    id: 'finish',
    name: 'Finish and submit',
    summary:
      'When a paper is ready to turn in, open Finish and submit inside its Project for a step-by-step Ready-to-submit check, an AI disclosure draft filled from recorded facts, a Record stamp, a Submission seal, and a shareable Record packet.',
    links: [{ to: '/projects', label: 'Find Finish and submit inside a Project' }],
  },
] as const;

type BusyAction = 'folder' | 'progress' | 'skip' | 'complete' | 'ai-link' | null;

function isAbortError(err: unknown): boolean {
  return (
    (err instanceof DOMException && err.name === 'AbortError') ||
    (err instanceof Error && err.name === 'AbortError')
  );
}

function errorMessage(err: unknown, fallback: string): string {
  if (err instanceof ApiError || err instanceof Error) {
    return err.message || fallback;
  }
  return fallback;
}

function stepIndexOf(stepId: WelcomeStepId): number {
  const idx = WELCOME_STEP_IDS.indexOf(stepId);
  return idx >= 0 ? idx : 0;
}

function stepTitleFor(welcome: WelcomeData, stepId: WelcomeStepId): string {
  const found = welcome.steps.find((item) => item.id === stepId);
  return found ? found.title : stepId;
}

export function WelcomePage() {
  const [searchParams] = useSearchParams();
  const query = usePage('/welcome');

  if (query.isPending) {
    return (
      <section className="welcome-shell">
        <h1>Welcome to The Reading Room</h1>
        <p role="status" aria-live="polite">
          Loading welcome tour…
        </p>
      </section>
    );
  }
  if (query.isError) {
    return (
      <section className="welcome-shell">
        <h1>Welcome to The Reading Room</h1>
        <ErrorMessage error={query.error} />
        <p>
          <Link to="/" state={{ readingRoomSkipWelcomeAutoOpen: true }}>
            Open Search
          </Link>{' '}
          or <Link to="/help">open Help</Link>.
        </p>
      </section>
    );
  }
  const page = query.data;
  if (!page || page.page !== 'welcome') {
    return (
      <section className="welcome-shell">
        <h1>Welcome to The Reading Room</h1>
        <ErrorMessage error={new Error('Could not open the welcome tour right now.')} />
        <p>
          <Link to="/" state={{ readingRoomSkipWelcomeAutoOpen: true }}>
            Open Search
          </Link>
        </p>
      </section>
    );
  }

  let parsed: WelcomeData | null = null;
  let parseErr: Error | null = null;
  try {
    parsed = parseWelcomeData(page.data, 200);
  } catch (err) {
    parseErr = err instanceof Error ? err : new Error('Could not read welcome tour state.');
  }
  if (parseErr || !parsed) {
    return (
      <section className="welcome-shell">
        <h1>Welcome to The Reading Room</h1>
        <ErrorMessage error={parseErr ?? new Error('Could not read welcome tour state.')} />
        <p>
          <Link to="/" state={{ readingRoomSkipWelcomeAutoOpen: true }}>
            Open Search
          </Link>
        </p>
      </section>
    );
  }

  const reopenParam = searchParams.get('reopen') === '1';
  const stepParamRaw = searchParams.get('step');
  const requestedStep = isWelcomeStepId(stepParamRaw) ? stepParamRaw : null;
  const workspaceKey = `${reopenParam ? 'reopen' : 'launch'}:${requestedStep ?? ''}`;

  return (
    <WelcomeWorkspace
      key={workspaceKey}
      initialWelcome={parsed}
      reopenRequested={reopenParam}
      requestedStep={requestedStep}
    />
  );
}

export function WelcomeWorkspace({
  initialWelcome,
  reopenRequested,
  requestedStep,
}: {
  initialWelcome: WelcomeData;
  reopenRequested: boolean;
  requestedStep: WelcomeStepId | null;
}) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [welcome, setWelcome] = useState<WelcomeData>(initialWelcome);
  const isSettled = welcome.first_run_settled;

  const [activeStep, setActiveStep] = useState<WelcomeStepId>(() => {
    if (requestedStep) return requestedStep;
    if (reopenRequested || initialWelcome.first_run_settled) return 'books-folder';
    return initialWelcome.current_step;
  });

  const [folderInput, setFolderInput] = useState<string>(
    () => initialWelcome.books_folder.chosen_path,
  );
  const [busyAction, setBusyAction] = useState<BusyAction>(null);
  const [statusMessage, setStatusMessage] = useState('');
  const [errorBanner, setErrorBanner] = useState('');

  // Step 4: read-only synthetic demo state
  const [demoOverview, setDemoOverview] = useState<WelcomeDemoOverview | null>(null);
  const [demoLoadingOverview, setDemoLoadingOverview] = useState(false);
  const [demoOverviewRetry, setDemoOverviewRetry] = useState(0);
  const [demoQuery, setDemoQuery] = useState('copper birds');
  const [demoSearching, setDemoSearching] = useState(false);
  const [demoSearchResult, setDemoSearchResult] = useState<WelcomeDemoSearch | null>(null);
  const [demoActivePassageId, setDemoActivePassageId] = useState<string | null>(null);
  const [demoReadResult, setDemoReadResult] = useState<WelcomeDemoRead | null>(null);
  const [demoCiteResult, setDemoCiteResult] = useState<WelcomeDemoCite | null>(null);
  const [demoDetailBusy, setDemoDetailBusy] = useState<'read' | 'cite' | null>(null);
  const [demoError, setDemoError] = useState('');

  // Shared theme & text size preferences (Step 2)
  const {
    theme,
    display,
    themeSaved,
    displaySaved,
    revision: prefRevision,
    isDefaultDisplay,
    setTheme,
    setScale,
    stepScale,
    setFont,
    resetDisplay,
  } = useReadingPreferences();
  const [displayStatus, setDisplayStatus] = useState<{ message: string; revision: number }>({
    message: '',
    revision: 0,
  });

  const baseId = useId();
  const stepHeadingId = `${baseId}-step-heading`;
  const folderInputId = `${baseId}-books-folder`;
  const folderHintId = `${baseId}-books-folder-hint`;
  const scaleSelectId = `${baseId}-text-size`;
  const fontSelectId = `${baseId}-reading-font`;
  const demoQueryId = `${baseId}-demo-query`;

  const shellRef = useRef<HTMLDivElement | null>(null);
  const stepHeadingRef = useRef<HTMLHeadingElement | null>(null);
  const decreaseScaleRef = useRef<HTMLButtonElement | null>(null);
  const increaseScaleRef = useRef<HTMLButtonElement | null>(null);
  const scaleSelectRef = useRef<HTMLSelectElement | null>(null);
  const resetDisplayRef = useRef<HTMLButtonElement | null>(null);

  const mountedRef = useRef(true);
  const pendingStepFocusRef = useRef(false);
  const statusRafRef = useRef<number | null>(null);
  const actionControllerRef = useRef<AbortController | null>(null);
  const actionSeqRef = useRef(0);
  const demoControllerRef = useRef<AbortController | null>(null);
  const demoSeqRef = useRef(0);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      if (statusRafRef.current !== null) {
        cancelAnimationFrame(statusRafRef.current);
        statusRafRef.current = null;
      }
      actionControllerRef.current?.abort();
      demoControllerRef.current?.abort();
    };
  }, []);

  const announceStatus = useCallback((message: string) => {
    if (statusRafRef.current !== null) {
      cancelAnimationFrame(statusRafRef.current);
      statusRafRef.current = null;
    }
    setStatusMessage('');
    statusRafRef.current = requestAnimationFrame(() => {
      statusRafRef.current = null;
      if (mountedRef.current) {
        setStatusMessage(message);
      }
    });
  }, []);

  const syncWelcomeCache = useCallback(
    (nextWelcome: WelcomeData) => {
      queryClient.removeQueries({ queryKey: pageKey('/') });
      queryClient.removeQueries({ queryKey: pageKey('/help') });
      queryClient.setQueryData<UiPage | undefined>(pageKey('/welcome'), (old) =>
        old && old.page === 'welcome' ? { ...old, data: nextWelcome } : old,
      );
    },
    [queryClient],
  );

  // Deterministic focus movement when changing steps (preserving focus if user moved outside welcome).
  useEffect(() => {
    if (!pendingStepFocusRef.current) return;
    pendingStepFocusRef.current = false;
    const active = document.activeElement;
    if (
      active === null ||
      active === document.body ||
      active === document.documentElement ||
      (shellRef.current?.contains(active) ?? false)
    ) {
      const heading = stepHeadingRef.current;
      if (heading) {
        heading.focus({ preventScroll: true });
        if (typeof heading.scrollIntoView === 'function') {
          heading.scrollIntoView({ block: 'start', behavior: 'auto' });
        }
      }
    }
  }, [activeStep]);

  // Lazily load synthetic demo overview when visiting Step 4.
  useEffect(() => {
    if (activeStep !== 'demo' || demoOverview !== null) {
      return;
    }
    const controller = new AbortController();
    setDemoLoadingOverview(true);
    setDemoError('');
    void apiWelcomeDemoOverview(controller.signal)
      .then((overview) => {
        if (!mountedRef.current || controller.signal.aborted) return;
        setDemoOverview(overview);
      })
      .catch((err) => {
        if (!mountedRef.current || isAbortError(err)) return;
        setDemoError(errorMessage(err, 'Could not load the demonstration library right now.'));
      })
      .finally(() => {
        if (mountedRef.current && !controller.signal.aborted) {
          setDemoLoadingOverview(false);
        }
      });
    return () => {
      controller.abort();
    };
  }, [activeStep, demoOverview, demoOverviewRetry]);

  const activeIndex = stepIndexOf(activeStep);
  const activeStepNumber = activeIndex + 1;
  const totalSteps = WELCOME_STEP_IDS.length;
  const activeTitle = stepTitleFor(welcome, activeStep);

  const scaleIndex = SCALE_OPTIONS.findIndex((option) => option.value === display.scale);
  const atMinScale = scaleIndex <= 0;
  const atMaxScale = scaleIndex >= SCALE_OPTIONS.length - 1;
  const minScale = SCALE_OPTIONS[0].value;
  const maxScale = SCALE_OPTIONS[SCALE_OPTIONS.length - 1].value;

  const displayAnnouncement = displayStatus.revision === prefRevision ? displayStatus.message : '';
  const storageNote =
    themeSaved && displaySaved
      ? 'Saved in this browser. Text reflows inside the window without sideways scrolling.'
      : !themeSaved && !displaySaved
        ? 'Browser storage is unavailable; theme and text size changes apply only to this session. Text reflows inside the window without sideways scrolling.'
        : !themeSaved
          ? 'Browser storage could not save your theme; theme changes apply only to this session while your text size and font are saved in this browser.'
          : 'Browser storage could not save your text size and font; those changes apply only to this session while your theme is saved in this browser.';

  function announceDisplay(message: string, group: 'theme' | 'display') {
    const snapshot = getPreferencesState();
    const saved = group === 'theme' ? snapshot.themeSaved : snapshot.displaySaved;
    setDisplayStatus({
      message: saved ? message : `${message} Applies to this session only.`,
      revision: snapshot.revision,
    });
  }

  async function goToStep(
    nextStep: WelcomeStepId,
    options: { completedStep?: WelcomeStepId; customAnnouncement?: string } = {},
  ) {
    setErrorBanner('');
    const nextNumber = stepIndexOf(nextStep) + 1;
    const nextTitle = stepTitleFor(welcome, nextStep);

    if (welcome.is_demo) {
      pendingStepFocusRef.current = true;
      setActiveStep(nextStep);
      announceStatus(
        options.customAnnouncement ?? `Step ${nextNumber} of ${totalSteps}: ${nextTitle}.`,
      );
      return;
    }

    actionControllerRef.current?.abort();
    const controller = new AbortController();
    actionControllerRef.current = controller;
    const seq = ++actionSeqRef.current;
    setBusyAction('progress');
    try {
      const updated = await apiWelcomeProgress(nextStep, options.completedStep, controller.signal);
      if (!mountedRef.current || seq !== actionSeqRef.current) return;
      setWelcome(updated.welcome);
      syncWelcomeCache(updated.welcome);
      pendingStepFocusRef.current = true;
      setActiveStep(nextStep);
      announceStatus(
        options.customAnnouncement ?? `Step ${nextNumber} of ${totalSteps}: ${nextTitle}.`,
      );
    } catch (err) {
      if (!mountedRef.current || seq !== actionSeqRef.current || isAbortError(err)) return;
      pendingStepFocusRef.current = true;
      setActiveStep(nextStep);
      announceStatus(
        options.customAnnouncement ?? `Step ${nextNumber} of ${totalSteps}: ${nextTitle}.`,
      );
      setErrorBanner(
        errorMessage(
          err,
          'Moved to the next step, but could not save your welcome progress right now.',
        ),
      );
    } finally {
      if (mountedRef.current && seq === actionSeqRef.current) {
        setBusyAction(null);
      }
    }
  }

  async function handleConfirmFolder(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (welcome.is_demo) {
      await goToStep('display', {
        customAnnouncement: 'Demo mode is read-only. Step 2 of 5: Pick a theme and text size.',
      });
      return;
    }
    setErrorBanner('');
    actionControllerRef.current?.abort();
    const controller = new AbortController();
    actionControllerRef.current = controller;
    const seq = ++actionSeqRef.current;
    setBusyAction('folder');
    try {
      const result = await apiWelcomeBooksFolder(folderInput, controller.signal);
      if (!mountedRef.current || seq !== actionSeqRef.current) return;
      setWelcome(result.welcome);
      syncWelcomeCache(result.welcome);
      setFolderInput(result.welcome.books_folder.chosen_path);
      pendingStepFocusRef.current = true;
      setActiveStep('display');
      announceStatus(`${result.message} Step 2 of ${totalSteps}: Pick a theme and text size.`);
    } catch (err) {
      if (!mountedRef.current || seq !== actionSeqRef.current || isAbortError(err)) return;
      setErrorBanner(
        errorMessage(err, 'Could not confirm that books folder. Check the path and try again.'),
      );
    } finally {
      if (mountedRef.current && seq === actionSeqRef.current) {
        setBusyAction(null);
      }
    }
  }

  async function handleSkip() {
    setErrorBanner('');
    if (welcome.is_demo || isSettled) {
      navigate(welcome.is_demo ? '/' : '/help', {
        replace: true,
        state: { readingRoomSkipWelcomeAutoOpen: true },
      });
      return;
    }
    actionControllerRef.current?.abort();
    const controller = new AbortController();
    actionControllerRef.current = controller;
    const seq = ++actionSeqRef.current;
    setBusyAction('skip');
    try {
      const result = await apiWelcomeSkip(controller.signal);
      if (!mountedRef.current || seq !== actionSeqRef.current) return;
      setWelcome(result.welcome);
      syncWelcomeCache(result.welcome);
      navigate('/', {
        replace: true,
        state: { readingRoomSkipWelcomeAutoOpen: true, readingRoomWelcomeSettled: true },
      });
    } catch (err) {
      if (!mountedRef.current || seq !== actionSeqRef.current || isAbortError(err)) return;
      setErrorBanner(errorMessage(err, 'Could not save skipping the welcome tour.'));
    } finally {
      if (mountedRef.current && seq === actionSeqRef.current) {
        setBusyAction(null);
      }
    }
  }

  async function handleComplete(destination: '/' | '/settings/ai' | '/help') {
    setErrorBanner('');
    if (destination === '/settings/ai' && welcome.books_folder.pending_switch) {
      return;
    }
    if (welcome.is_demo || (isSettled && !welcome.books_folder.pending_switch)) {
      navigate(destination, {
        replace: destination === '/',
        state: destination === '/' ? { readingRoomSkipWelcomeAutoOpen: true } : undefined,
      });
      return;
    }
    actionControllerRef.current?.abort();
    const controller = new AbortController();
    actionControllerRef.current = controller;
    const seq = ++actionSeqRef.current;
    setBusyAction(destination === '/settings/ai' ? 'ai-link' : 'complete');
    try {
      const result = await apiWelcomeComplete(controller.signal);
      if (!mountedRef.current || seq !== actionSeqRef.current) return;
      setWelcome(result.welcome);
      syncWelcomeCache(result.welcome);
      navigate(destination, {
        replace: destination === '/',
        state:
          destination === '/'
            ? { readingRoomSkipWelcomeAutoOpen: true, readingRoomWelcomeSettled: true }
            : undefined,
      });
    } catch (err) {
      if (!mountedRef.current || seq !== actionSeqRef.current || isAbortError(err)) return;
      setErrorBanner(errorMessage(err, 'Could not finish the welcome tour right now.'));
    } finally {
      if (mountedRef.current && seq === actionSeqRef.current) {
        setBusyAction(null);
      }
    }
  }

  async function runDemoSearch(queryText: string) {
    setDemoError('');
    demoControllerRef.current?.abort();
    const controller = new AbortController();
    demoControllerRef.current = controller;
    const seq = ++demoSeqRef.current;
    setDemoSearching(true);
    setDemoDetailBusy(null);
    setDemoReadResult(null);
    setDemoCiteResult(null);
    setDemoActivePassageId(null);
    try {
      const result = await apiWelcomeDemoSearch(queryText, controller.signal);
      if (!mountedRef.current || seq !== demoSeqRef.current) return;
      setDemoSearchResult(result);
      const count = result.matches.length;
      announceStatus(
        count === 0
          ? `No demo matches found for ${result.query}.`
          : `Found ${count} local exact ${count === 1 ? 'match' : 'matches'} in the demo library for ${result.query}.`,
      );
    } catch (err) {
      if (!mountedRef.current || seq !== demoSeqRef.current || isAbortError(err)) return;
      setDemoError(errorMessage(err, 'Could not search the demo library right now.'));
    } finally {
      if (mountedRef.current && seq === demoSeqRef.current) {
        setDemoSearching(false);
      }
    }
  }

  async function handleDemoSearchSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    await runDemoSearch(demoQuery);
  }

  async function handleDemoRead(passageId: string) {
    setDemoError('');
    demoControllerRef.current?.abort();
    const controller = new AbortController();
    demoControllerRef.current = controller;
    const seq = ++demoSeqRef.current;
    setDemoSearching(false);
    setDemoDetailBusy('read');
    setDemoActivePassageId(passageId);
    try {
      const reading = await apiWelcomeDemoRead(passageId, controller.signal);
      if (!mountedRef.current || seq !== demoSeqRef.current) return;
      setDemoReadResult(reading);
      announceStatus(`Opened demo passage context from ${reading.title}.`);
    } catch (err) {
      if (!mountedRef.current || seq !== demoSeqRef.current || isAbortError(err)) return;
      setDemoError(errorMessage(err, 'Could not open that demo passage right now.'));
    } finally {
      if (mountedRef.current && seq === demoSeqRef.current) {
        setDemoDetailBusy(null);
      }
    }
  }

  async function handleDemoCite(passageId: string) {
    setDemoError('');
    demoControllerRef.current?.abort();
    const controller = new AbortController();
    demoControllerRef.current = controller;
    const seq = ++demoSeqRef.current;
    setDemoSearching(false);
    setDemoDetailBusy('cite');
    setDemoActivePassageId(passageId);
    try {
      const citation = await apiWelcomeDemoCite(passageId, controller.signal);
      if (!mountedRef.current || seq !== demoSeqRef.current) return;
      setDemoCiteResult(citation);
      announceStatus('Opened demo citation draft and verification warnings.');
    } catch (err) {
      if (!mountedRef.current || seq !== demoSeqRef.current || isAbortError(err)) return;
      setDemoError(errorMessage(err, 'Could not inspect that demo citation right now.'));
    } finally {
      if (mountedRef.current && seq === demoSeqRef.current) {
        setDemoDetailBusy(null);
      }
    }
  }

  const folderChanged =
    folderInput.trim() !== '' && folderInput.trim() !== welcome.books_folder.current_path;
  const isBusy = busyAction !== null;

  return (
    <div ref={shellRef} className="welcome-shell">
      <header className="welcome-header">
        <p className="eyebrow">
          Welcome · Step {activeStepNumber} of {totalSteps}
        </p>
        <h1>Welcome to The Reading Room</h1>
        <p className="lede">
          A short, skippable setup for your local research library. Your books and notes stay on
          this Mac, and no step here turns on paid AI features.
        </p>
        {isSettled && !welcome.is_demo && (
          <p className="notice welcome-reopen-notice">
            {reopenRequested
              ? 'Reopened from Help. Your welcome tour is already settled, so it will not reappear automatically when you open the app.'
              : 'Your welcome tour is already settled, so it will not reappear automatically when you open the app.'}
          </p>
        )}
        {welcome.is_demo && (
          <p className="notice welcome-reopen-notice">
            You are viewing the read-only demonstration library. Start your own library to save
            welcome choices.
          </p>
        )}
        {welcome.state_unavailable && (
          <p className="notice welcome-reopen-notice" role="alert">
            Previous welcome progress could not be read ({welcome.state_error}). You can still step
            through, finish, or skip the tour below.
          </p>
        )}
        <div className="welcome-top-actions">
          <button
            type="button"
            className="secondary"
            disabled={isBusy}
            onClick={() => void handleSkip()}
          >
            {welcome.is_demo
              ? 'Leave demo welcome'
              : isSettled
                ? 'Close welcome and return to Help'
                : 'Skip welcome'}
          </button>
        </div>
      </header>

      <nav className="welcome-step-nav" aria-label="Welcome steps">
        <ol className="welcome-step-nav-list">
          {welcome.steps.map((step) => {
            const isCurrent = step.id === activeStep;
            return (
              <li key={step.id}>
                <button
                  type="button"
                  className={`welcome-step-button${isCurrent ? ' is-current' : ''}${step.completed ? ' is-done' : ''}`}
                  aria-current={isCurrent ? 'step' : undefined}
                  disabled={isBusy}
                  onClick={() => void goToStep(step.id)}
                >
                  <span className="welcome-step-num">
                    Step {step.number} of {totalSteps}
                  </span>
                  <span className="welcome-step-label">{step.short_title}</span>
                  <span className="welcome-step-state">
                    {isCurrent ? 'Current' : step.completed ? 'Done' : 'Upcoming'}
                  </span>
                </button>
              </li>
            );
          })}
        </ol>
      </nav>

      {/* Permanently mounted live regions so screen readers announce updates reliably. */}
      <p
        className={`welcome-status${statusMessage ? ' is-visible' : ''}`}
        role="status"
        aria-live="polite"
        aria-atomic="true"
      >
        {statusMessage}
      </p>
      <div
        className={`welcome-error${errorBanner ? ' is-visible' : ''}`}
        role="alert"
        aria-live="assertive"
      >
        {errorBanner}
      </div>

      <section
        className="welcome-step-panel"
        aria-labelledby={stepHeadingId}
        data-welcome-step={activeStep}
      >
        <p className="welcome-step-kicker">
          Step {activeStepNumber} of {totalSteps}
        </p>
        <h2 id={stepHeadingId} ref={stepHeadingRef} tabIndex={-1}>
          Step {activeStepNumber} of {totalSteps}: {activeTitle}
        </h2>

        {activeStep === 'books-folder' && (
          <div className="welcome-step-body">
            <p>
              The Reading Room reads books from one folder on your Mac and stores its own notes,
              indexes, and Project work records in a private subfolder inside it. Your original book
              files are never moved, edited, or uploaded.
            </p>
            <dl className="welcome-summary-dl">
              <div>
                <dt>Current books folder</dt>
                <dd>
                  <code>{welcome.books_folder.current_path}</code>
                </dd>
              </div>
              <div>
                <dt>Books indexed here</dt>
                <dd>{formatBookCount(welcome.books_folder.book_count)}</dd>
              </div>
              <div>
                <dt>Paid AI features</dt>
                <dd>
                  {welcome.assistant.unavailable
                    ? 'Could not read current paid AI settings (unchanged by welcome)'
                    : welcome.assistant.all_paid_features_off
                      ? 'Off by default'
                      : 'Existing settings preserved'}
                </dd>
              </div>
            </dl>
            {welcome.books_folder.pending_switch && (
              <p className="notice">
                {welcome.books_folder.binding_available ? (
                  <>
                    New books folder saved: <code>{welcome.books_folder.chosen_path}</code>. Close
                    and reopen The Reading Room when you finish this tour to switch to it.
                  </>
                ) : (
                  <>
                    Prepared books folder: <code>{welcome.books_folder.chosen_path}</code>. Because
                    this session was started with an explicit folder setting, restart The Reading
                    Room with that folder selected to switch to it.
                  </>
                )}
              </p>
            )}
            <form className="welcome-form" onSubmit={(event) => void handleConfirmFolder(event)}>
              <div className="welcome-field">
                <label htmlFor={folderInputId}>Books folder path</label>
                <input
                  id={folderInputId}
                  type="text"
                  required
                  value={folderInput}
                  onChange={(event) => setFolderInput(event.target.value)}
                  aria-describedby={folderHintId}
                  autoComplete="off"
                  spellCheck={false}
                />
                <p id={folderHintId} className="hint">
                  Keep this folder or enter another full folder on your Mac (for example,{' '}
                  <code>~/Documents/Reading Room</code>) outside the Reading Room application
                  folder. Existing libraries and permissions are always preserved.
                </p>
              </div>
              <div className="welcome-actions">
                <button type="submit" disabled={isBusy}>
                  {busyAction === 'folder'
                    ? 'Saving folder…'
                    : folderChanged
                      ? 'Save this folder and continue'
                      : 'Confirm this folder and continue'}
                </button>
                <button
                  type="button"
                  className="secondary"
                  disabled={isBusy}
                  onClick={() => void goToStep('display')}
                >
                  Next: Pick a theme and text size
                </button>
              </div>
            </form>
          </div>
        )}

        {activeStep === 'display' && (
          <div className="welcome-step-body">
            <p>
              Pick a color theme and reading text size that feel comfortable. Changes apply right
              away across the app, and you can adjust them anytime from the top bar or inside any
              book.
            </p>
            <fieldset className="welcome-theme-fieldset">
              <legend>Theme</legend>
              <div className="welcome-theme-grid">
                {THEME_OPTIONS.map((option) => {
                  const checked = theme === option.value;
                  const radioId = `${baseId}-theme-${option.value}`;
                  const descId = `${baseId}-theme-desc-${option.value}`;
                  return (
                    <div
                      key={option.value}
                      className={`welcome-theme-option${checked ? ' is-selected' : ''}`}
                    >
                      <input
                        id={radioId}
                        type="radio"
                        name="welcome-theme"
                        value={option.value}
                        checked={checked}
                        aria-describedby={descId}
                        onChange={() => {
                          const next = setTheme(option.value);
                          announceDisplay(`Theme set to ${themeLabel(next)}.`, 'theme');
                        }}
                      />
                      <span className="welcome-theme-option-text">
                        <label htmlFor={radioId}>{option.label}</label>
                        <span id={descId} className="hint">
                          {THEME_DESCRIPTIONS[option.value] ?? ''}
                        </span>
                      </span>
                    </div>
                  );
                })}
              </div>
            </fieldset>

            <div className="welcome-display-controls">
              <div className="welcome-field">
                <span className="welcome-field-label">Quick text size</span>
                <div
                  className="reader-scale-stepper"
                  role="group"
                  aria-label="Text size adjustments"
                >
                  <button
                    ref={decreaseScaleRef}
                    type="button"
                    className="secondary reader-step-button"
                    disabled={atMinScale}
                    aria-label="Decrease text size"
                    onClick={() => {
                      const wasFocused = document.activeElement === decreaseScaleRef.current;
                      const next = stepScale(-1);
                      if (wasFocused && next === minScale) {
                        increaseScaleRef.current?.focus();
                      }
                      announceDisplay(`Text size set to ${next}%.`, 'display');
                    }}
                  >
                    A−
                  </button>
                  <span className="reader-scale-readout" aria-hidden="true">
                    {display.scale}%
                  </span>
                  <button
                    ref={increaseScaleRef}
                    type="button"
                    className="secondary reader-step-button"
                    disabled={atMaxScale}
                    aria-label="Increase text size"
                    onClick={() => {
                      const wasFocused = document.activeElement === increaseScaleRef.current;
                      const next = stepScale(1);
                      if (wasFocused && next === maxScale) {
                        decreaseScaleRef.current?.focus();
                      }
                      announceDisplay(`Text size set to ${next}%.`, 'display');
                    }}
                  >
                    A+
                  </button>
                </div>
              </div>

              <div className="welcome-field">
                <label htmlFor={scaleSelectId}>Text size</label>
                <select
                  ref={scaleSelectRef}
                  id={scaleSelectId}
                  value={display.scale}
                  onChange={(event) => {
                    const next = setScale(event.target.value);
                    announceDisplay(`Text size set to ${next.scale}%.`, 'display');
                  }}
                >
                  {SCALE_OPTIONS.map((option) => (
                    <option key={option.value} value={option.value}>
                      {option.label}
                    </option>
                  ))}
                </select>
              </div>

              <div className="welcome-field">
                <label htmlFor={fontSelectId}>Reading font</label>
                <select
                  id={fontSelectId}
                  value={display.font}
                  onChange={(event) => {
                    const next = setFont(event.target.value);
                    announceDisplay(`Reading font set to ${fontLabel(next.font)}.`, 'display');
                  }}
                >
                  {FONT_OPTIONS.map((option) => (
                    <option key={option.value} value={option.value}>
                      {option.label}
                    </option>
                  ))}
                </select>
              </div>
            </div>

            <div className="welcome-display-reset-row">
              <button
                ref={resetDisplayRef}
                type="button"
                className="secondary"
                disabled={isDefaultDisplay}
                onClick={() => {
                  const wasFocused = document.activeElement === resetDisplayRef.current;
                  resetDisplay();
                  if (wasFocused) {
                    scaleSelectRef.current?.focus();
                  }
                  announceDisplay('Text size and reading font reset to defaults.', 'display');
                }}
              >
                Reset text size and font
              </button>
              <p className="hint">{storageNote}</p>
            </div>

            <p
              className="reader-controls-status"
              role="status"
              aria-live="polite"
              aria-atomic="true"
            >
              {displayAnnouncement}
            </p>

            <div className="welcome-preview-box" aria-label="Sample reading preview">
              <p className="welcome-preview-label">Live reading preview</p>
              <p className="welcome-preview-sample">
                Copper birds gather beside the river. A thread connects their stories. Careful
                readers distinguish a quotation from an interpretation.
              </p>
            </div>

            <div className="welcome-actions">
              <button
                type="button"
                className="secondary"
                disabled={isBusy}
                onClick={() => void goToStep('books-folder')}
              >
                Back: Books folder
              </button>
              <button
                type="button"
                disabled={isBusy}
                onClick={() => void goToStep('tour', { completedStep: 'display' })}
              >
                Next: Tour the main places
              </button>
            </div>
          </div>
        )}

        {activeStep === 'tour' && (
          <div className="welcome-step-body">
            <p>
              Here are the five main places you will use. Everything stays in one clear column so
              you can read comfortably even when zoomed in.
            </p>
            <ol className="welcome-tour-list">
              {TOUR_PLACES.map((place, idx) => (
                <li key={place.id} className="welcome-tour-card">
                  <h3>
                    {idx + 1}. {place.name}
                  </h3>
                  <p>{place.summary}</p>
                  <div className="welcome-tour-links">
                    {place.links.map((item) => (
                      <Link
                        key={item.to + item.label}
                        to={item.to}
                        state={
                          item.to === '/' ? { readingRoomSkipWelcomeAutoOpen: true } : undefined
                        }
                      >
                        {item.label}
                      </Link>
                    ))}
                  </div>
                </li>
              ))}
            </ol>
            <div className="welcome-actions">
              <button
                type="button"
                className="secondary"
                disabled={isBusy}
                onClick={() => void goToStep('display')}
              >
                Back: Theme &amp; text size
              </button>
              <button
                type="button"
                disabled={isBusy}
                onClick={() => void goToStep('demo', { completedStep: 'tour' })}
              >
                Next: Try the demo library
              </button>
            </div>
          </div>
        )}

        {activeStep === 'demo' && (
          <div className="welcome-step-body">
            <p>
              Try searching, reading in context, and inspecting a citation draft using an invented
              demonstration book. It stays completely separate from your own books folder, is
              read-only, and runs locally with all paid AI features off.
            </p>

            <div className="welcome-demo-box">
              {demoLoadingOverview && (
                <p role="status" aria-live="polite">
                  Preparing demonstration book…
                </p>
              )}
              {!demoLoadingOverview && !demoOverview && demoError && (
                <p>
                  <button
                    type="button"
                    className="secondary"
                    onClick={() => setDemoOverviewRetry((count) => count + 1)}
                  >
                    Try loading the demo library again
                  </button>
                </p>
              )}
              {demoOverview && (
                <>
                  <div className="welcome-demo-book-meta">
                    <h3>{demoOverview.book.title}</h3>
                    <p className="hint">
                      By {demoOverview.book.author} · Read-only demonstration book (all paid AI
                      features off)
                    </p>
                    <p>{demoOverview.notice}</p>
                  </div>

                  <form
                    className="welcome-demo-search-form"
                    onSubmit={(event) => void handleDemoSearchSubmit(event)}
                  >
                    <label htmlFor={demoQueryId}>Try an exact search in the demo book</label>
                    <div className="welcome-demo-search-row">
                      <input
                        id={demoQueryId}
                        type="search"
                        value={demoQuery}
                        onChange={(event) => setDemoQuery(event.target.value)}
                        maxLength={300}
                        placeholder="For example, copper birds"
                      />
                      <button type="submit" disabled={demoSearching}>
                        {demoSearching ? 'Searching demo…' : 'Search demo library'}
                      </button>
                    </div>
                  </form>

                  <div className="welcome-demo-samples" role="group" aria-label="Sample searches">
                    {demoOverview.sample_queries.map((sample) => (
                      <button
                        key={sample}
                        type="button"
                        className="secondary"
                        disabled={demoSearching}
                        onClick={() => {
                          setDemoQuery(sample);
                          void runDemoSearch(sample);
                        }}
                      >
                        Try “{sample}”
                      </button>
                    ))}
                  </div>
                </>
              )}

              <div
                className={`welcome-error${demoError ? ' is-visible' : ''}`}
                role="alert"
                aria-live="assertive"
              >
                {demoError}
              </div>

              {demoSearchResult && (
                <div className="welcome-demo-results">
                  <h4>Demo matches for “{demoSearchResult.query}” (local exact search)</h4>
                  {demoSearchResult.matches.length === 0 ? (
                    <p>
                      No direct matches for “{demoSearchResult.query}”. Try “copper birds” or
                      “silver bells”.
                    </p>
                  ) : (
                    <ul className="welcome-demo-match-list">
                      {demoSearchResult.matches.map((match) => (
                        <li key={match.id} className="welcome-demo-match-card">
                          <p className="welcome-demo-match-text">{match.text}</p>
                          <p className="hint">
                            {match.title}
                            {match.attribution ? ` · ${match.attribution}` : ''}
                            {match.location ? ` · ${match.location}` : ''}
                          </p>
                          <div className="welcome-demo-match-actions">
                            <button
                              type="button"
                              className="secondary"
                              disabled={demoDetailBusy !== null}
                              onClick={() => void handleDemoRead(match.id)}
                            >
                              {demoDetailBusy === 'read' && demoActivePassageId === match.id
                                ? 'Opening context…'
                                : 'Read in context'}
                            </button>
                            <button
                              type="button"
                              className="secondary"
                              disabled={demoDetailBusy !== null}
                              onClick={() => void handleDemoCite(match.id)}
                            >
                              {demoDetailBusy === 'cite' && demoActivePassageId === match.id
                                ? 'Building citation…'
                                : 'Inspect citation draft'}
                            </button>
                          </div>
                        </li>
                      ))}
                    </ul>
                  )}
                </div>
              )}

              {demoReadResult && (
                <div className="welcome-demo-detail">
                  <h4>Reading in context: {demoReadResult.title}</h4>
                  <div className="welcome-demo-blocks">
                    {demoReadResult.blocks.map((block, index) => (
                      <p
                        key={`${block.id}-${index}`}
                        className={`welcome-demo-block${block.selected ? ' is-selected' : ''}${block.kind === 'heading' ? ' is-heading' : ''}`}
                      >
                        {block.selected && (
                          <span className="welcome-demo-match-badge">Matched passage: </span>
                        )}
                        {block.text}
                      </p>
                    ))}
                  </div>
                </div>
              )}

              {demoCiteResult && (
                <div className="welcome-demo-detail">
                  <h4>Citation draft (Chicago notes and bibliography)</h4>
                  <dl className="welcome-summary-dl">
                    <div>
                      <dt>Full note</dt>
                      <dd>{demoCiteResult.full_note}</dd>
                    </div>
                    <div>
                      <dt>Short note</dt>
                      <dd>{demoCiteResult.short_note}</dd>
                    </div>
                    <div>
                      <dt>Bibliography</dt>
                      <dd>{demoCiteResult.bibliography}</dd>
                    </div>
                  </dl>
                  {demoCiteResult.warnings.length > 0 && (
                    <div className="welcome-demo-warnings">
                      <p>
                        <strong>Honest checks before citing:</strong>
                      </p>
                      <ul>
                        {demoCiteResult.warnings.map((warning) => (
                          <li key={warning}>{warning}</li>
                        ))}
                      </ul>
                    </div>
                  )}
                </div>
              )}

              <details className="welcome-demo-cli-details">
                <summary>Want a separate standalone demo window later?</summary>
                <p>
                  You can also launch the standalone read-only demo server from Terminal with{' '}
                  <code>./bin/library demo</code> (or{' '}
                  <code>&quot;$HOME/Applications/Reading Room/bin/library&quot; demo</code>). It
                  removes its temporary files automatically when stopped.
                </p>
              </details>
            </div>

            <div className="welcome-actions">
              <button
                type="button"
                className="secondary"
                disabled={isBusy}
                onClick={() => void goToStep('tour')}
              >
                Back: Main places
              </button>
              <button
                type="button"
                disabled={isBusy}
                onClick={() => void goToStep('ai-assistant', { completedStep: 'demo' })}
              >
                Next: Optional AI assistant
              </button>
            </div>
          </div>
        )}

        {activeStep === 'ai-assistant' && (
          <div className="welcome-step-body">
            <p>
              The Reading Room is useful without AI. Exact search, reading, citation drafts,
              quotation checks, and Project work records all run locally on your Mac at no cost.
            </p>
            <p>
              <strong>No step in this welcome tour turns on paid features.</strong> If you want the
              optional AI assistant for Chat or proofreading passes in the Studio, open{' '}
              <strong>AI assistant settings</strong> to choose your own provider (Claude, Gemini, or
              OpenAI), store your key in macOS Keychain, review what is sent, and accept a monthly
              spending limit. Sources marked <strong>local only</strong> never send their wording to
              external providers.
            </p>
            <dl className="welcome-summary-dl">
              <div>
                <dt>AI assistant status</dt>
                <dd>
                  {welcome.assistant.unavailable
                    ? 'Could not read current AI settings'
                    : welcome.assistant.enabled
                      ? 'Turned on in AI assistant settings'
                      : 'Off (default for new libraries)'}
                </dd>
              </div>
              <div>
                <dt>Paid features enabled by welcome</dt>
                <dd>None — changes require explicit consent in AI assistant settings</dd>
              </div>
            </dl>
            {welcome.books_folder.pending_switch && (
              <p className="notice">
                {welcome.books_folder.binding_available ? (
                  <>
                    You chose a different books folder (
                    <code>{welcome.books_folder.chosen_path}</code>), which becomes active after you
                    reopen The Reading Room. Finish welcome and reopen the app in that folder before
                    setting up the AI assistant so your consent and spending limit are saved in the
                    right library.
                  </>
                ) : (
                  <>
                    You prepared a different books folder (
                    <code>{welcome.books_folder.chosen_path}</code>), which is not active in this
                    session because the app was started with an explicit folder setting. Finish
                    welcome and restart The Reading Room with that folder selected before setting up
                    the AI assistant so your consent and spending limit are saved in the right
                    library.
                  </>
                )}
              </p>
            )}
            <div className="welcome-actions">
              <button
                type="button"
                className="secondary"
                disabled={isBusy}
                onClick={() => void goToStep('demo')}
              >
                Back: Demo library
              </button>
              {!welcome.books_folder.pending_switch && (
                <button
                  type="button"
                  className="secondary"
                  disabled={isBusy}
                  onClick={() => void handleComplete('/settings/ai')}
                >
                  {busyAction === 'ai-link'
                    ? 'Opening AI assistant settings…'
                    : 'Set up the AI assistant'}
                </button>
              )}
              <button
                type="button"
                disabled={isBusy}
                onClick={() => void handleComplete(isSettled && !welcome.is_demo ? '/help' : '/')}
              >
                {busyAction === 'complete'
                  ? 'Finishing welcome…'
                  : isSettled && !welcome.is_demo
                    ? 'Done with welcome'
                    : 'Finish welcome'}
              </button>
            </div>
          </div>
        )}
      </section>
    </div>
  );
}
