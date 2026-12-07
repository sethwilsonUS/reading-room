import {
  createBrowserRouter,
  Link,
  NavLink,
  Outlet,
  useLocation,
  useNavigationType,
  useRouteError,
} from 'react-router-dom';
import { useEffect, useState } from 'react';
import {
  THEME_OPTIONS,
  getPreferencesState,
  themeLabel,
  useReadingPreferences,
} from './preferences';
import { ErrorMessage, FragmentLink } from './ui';

const navigation = [
  ['/', 'Search'],
  ['/scripture', 'Scripture'],
  ['/books', 'The shelves'],
  ['/projects', 'Courses & projects'],
  ['/intake', 'Book intake'],
  ['/taxonomy', 'Subjects & connections'],
  ['/focus', 'Research focuses'],
  ['/history', 'History'],
  ['/status', 'Library status'],
  ['/chat', 'Chat'],
  ['/settings/ai', 'AI assistant'],
  ['/help', 'Help'],
] as const;

export function Appearance() {
  const { theme, revision, setTheme } = useReadingPreferences();
  const [status, setStatus] = useState<{ message: string; revision: number }>({
    message: '',
    revision: 0,
  });
  const announcement = status.revision === revision ? status.message : '';
  return (
    <div className="appearance-control">
      <label htmlFor="appearance">Appearance</label>
      <select
        id="appearance"
        value={theme}
        onChange={(event) => {
          const next = setTheme(event.target.value);
          const snapshot = getPreferencesState();
          setStatus({
            message: snapshot.themeSaved
              ? `Appearance set to ${themeLabel(next)}.`
              : `Appearance set to ${themeLabel(next)} for this session only because browser storage is unavailable.`,
            revision: snapshot.revision,
          });
        }}
      >
        {THEME_OPTIONS.map((option) => (
          <option key={option.value} value={option.value}>
            {option.label}
          </option>
        ))}
      </select>
      <span className="visually-hidden" aria-live="polite" aria-atomic="true">
        {announcement}
      </span>
    </div>
  );
}

function Layout() {
  const location = useLocation();
  const navigationType = useNavigationType();
  useEffect(() => {
    if (
      navigationType !== 'POP' &&
      !location.hash &&
      !location.state?.readingRoomSearch &&
      !location.state?.restoreChatPosition
    ) {
      document.getElementById('main')?.focus({ preventScroll: true });
      window.scrollTo(0, 0);
    }
  }, [location.key, location.hash, location.state, navigationType]);
  useEffect(() => {
    const key = `reading-room-position:${location.key}`;
    const save = () => {
      try {
        sessionStorage.setItem(
          key,
          JSON.stringify({ y: window.scrollY, focus: document.activeElement?.id ?? '' }),
        );
      } catch {
        /* Navigation remains usable without storage. */
      }
    };
    window.addEventListener('scroll', save, { passive: true });
    window.addEventListener('focusin', save);
    window.addEventListener('pagehide', save);
    return () => {
      window.removeEventListener('scroll', save);
      window.removeEventListener('focusin', save);
      window.removeEventListener('pagehide', save);
    };
  }, [location.key]);
  return (
    <>
      <FragmentLink className="skip-link" href="#main">
        Skip to main content
      </FragmentLink>
      <header className="masthead">
        <div className="masthead-inner">
          <div className="masthead-signature">
            <svg
              className="reading-room-mark"
              viewBox="0 0 48 60"
              fill="none"
              stroke="currentColor"
              strokeWidth="1.2"
              aria-hidden="true"
              focusable="false"
            >
              <path d="M3 3h42v54H3z M8 8h32v44H8z M8 30h32 M24 8v12 M24 40v12 M8 20h8 M32 20h8 M8 40h8 M32 40h8" />
              <circle cx="24" cy="30" r="10" />
              <path d="M19 25h10v10H19z" />
            </svg>
            <Link className="wordmark" to="/" aria-label="The Reading Room home">
              <span className="wordmark-small">Your research library</span>
              <span>
                The Reading Room
                <span className="wordmark-dot" aria-hidden="true">
                  .
                </span>
              </span>
            </Link>
          </div>
          <div className="masthead-tools">
            <p className="masthead-note">
              Read closely.
              <br />
              Follow the unexpected.
            </p>
            <Appearance />
          </div>
        </div>
        <nav className="primary-nav" aria-label="Main navigation">
          {navigation.map(([path, label]) => (
            <NavLink key={path} to={path} end={path === '/'}>
              {label}
            </NavLink>
          ))}
        </nav>
      </header>
      <main id="main" tabIndex={-1} className="page-shell min-h-[45vh]">
        <Outlet />
      </main>
      <footer className="site-footer">
        <p>
          A living library, open to new connections.
          <span className="library-dedication">A little of Oxford, wherever you’re reading.</span>
        </p>
        <p>
          Passages are research leads. Read their context and verify exact wording before citing.{' '}
          <Link to="/help">Help and welcome tour</Link>
        </p>
      </footer>
    </>
  );
}

function RouteError() {
  const error = useRouteError();
  return (
    <main className="page-shell">
      <h1>We couldn’t open that.</h1>
      <ErrorMessage error={error} />
      <p>
        <a href="/">Return to the Reading Room</a>
      </p>
    </main>
  );
}
function NotFound() {
  return (
    <>
      <h1>That page isn’t in the Reading Room.</h1>
      <p>
        <Link to="/">Return to search</Link> or <Link to="/books">browse the shelves</Link>.
      </p>
    </>
  );
}

const reading =
  (
    name:
      | 'BookPage'
      | 'PassagePage'
      | 'UnitPage'
      | 'SelectionPage'
      | 'SelectionResolvePage'
      | 'CitationPage'
      | 'IllustrationPage',
  ) =>
  async () => ({ Component: (await import('./pages/ReadingPages'))[name] });
const admin =
  (
    name:
      | 'TaxonomyPage'
      | 'TaxonomyBooksPage'
      | 'TaxonomyTermPage'
      | 'FocusesPage'
      | 'FocusPage'
      | 'FocusBooksPage'
      | 'HistoryPage'
      | 'StatusPage'
      | 'MetadataPage'
      | 'BibliographyPage',
  ) =>
  async () => ({ Component: (await import('./pages/AdminPages'))[name] });
const projectsPages =
  (name: 'ProjectsIndexPage' | 'CourseDetailPage' | 'ProjectDetailPage') => async () => ({
    Component: (await import('./pages/ProjectsPages'))[name],
  });
export const router = createBrowserRouter([
  {
    element: <Layout />,
    errorElement: <RouteError />,
    children: [
      {
        path: '/',
        lazy: async () => ({ Component: (await import('./pages/SearchPage')).SearchPage }),
      },
      {
        path: '/search',
        lazy: async () => ({ Component: (await import('./pages/SearchPage')).SearchPage }),
      },
      {
        path: '/scripture',
        lazy: async () => ({
          Component: (await import('./pages/ScripturePassagePage')).ScripturePassagePage,
        }),
      },
      {
        path: '/books',
        lazy: async () => ({ Component: (await import('./pages/BooksPage')).BooksPage }),
      },
      { path: '/books/:workId', lazy: reading('BookPage') },
      { path: '/read/:passageId', lazy: reading('PassagePage') },
      { path: '/units/:unitId', lazy: reading('UnitPage') },
      { path: '/selections/resolve', lazy: reading('SelectionResolvePage') },
      { path: '/selections/:selectionId', lazy: reading('SelectionPage') },
      { path: '/cite/unit/:unitId', lazy: reading('CitationPage') },
      { path: '/cite/selection/:selectionId', lazy: reading('CitationPage') },
      { path: '/cite/:passageId', lazy: reading('CitationPage') },
      { path: '/illustration/:fileId', lazy: reading('IllustrationPage') },
      {
        path: '/review/:targetId',
        lazy: async () => ({ Component: (await import('./pages/ReviewPage')).ReviewPage }),
      },
      {
        path: '/review/:targetId/:action',
        lazy: async () => ({ Component: (await import('./pages/ReviewPage')).ReviewPage }),
      },
      {
        path: '/intake',
        lazy: async () => ({ Component: (await import('./pages/IntakePages')).IntakeListPage }),
      },
      {
        path: '/intake/:intakeId',
        lazy: async () => ({ Component: (await import('./pages/IntakePages')).IntakeDetailPage }),
      },
      { path: '/taxonomy', lazy: admin('TaxonomyPage') },
      { path: '/taxonomy/browse', lazy: admin('TaxonomyBooksPage') },
      { path: '/taxonomy/new', lazy: admin('TaxonomyTermPage') },
      { path: '/taxonomy/term/:termId', lazy: admin('TaxonomyTermPage') },
      { path: '/focus', lazy: admin('FocusesPage') },
      { path: '/focus/:focusId', lazy: admin('FocusPage') },
      { path: '/focus/:focusId/books', lazy: admin('FocusBooksPage') },
      { path: '/projects', lazy: projectsPages('ProjectsIndexPage') },
      { path: '/courses/:courseId', lazy: projectsPages('CourseDetailPage') },
      {
        path: '/courses/:courseId/chat',
        lazy: async () => ({
          Component: (await import('./pages/CourseChatPage')).CourseChatPage,
        }),
      },
      {
        path: '/courses/:courseId/chat/:chatId',
        lazy: async () => ({
          Component: (await import('./pages/CourseChatPage')).CourseChatPage,
        }),
      },
      { path: '/projects/:projectId', lazy: projectsPages('ProjectDetailPage') },
      {
        path: '/projects/:projectId/chat',
        lazy: async () => ({
          Component: (await import('./pages/ProjectChatPage')).ProjectChatPage,
        }),
      },
      {
        path: '/projects/:projectId/chat/:chatId',
        lazy: async () => ({
          Component: (await import('./pages/ProjectChatPage')).ProjectChatPage,
        }),
      },
      {
        path: '/projects/:projectId/studio',
        lazy: async () => ({
          Component: (await import('./pages/StudioPage')).StudioPage,
        }),
      },
      {
        path: '/projects/:projectId/quotation-check',
        lazy: async () => ({
          Component: (await import('./pages/QuotationCheckPage')).QuotationCheckPage,
        }),
      },
      {
        path: '/projects/:projectId/finish',
        lazy: async () => ({
          Component: (await import('./pages/FinishSubmitPage')).FinishSubmitPage,
        }),
      },
      { path: '/history', lazy: admin('HistoryPage') },
      { path: '/status', lazy: admin('StatusPage') },
      {
        path: '/chat',
        lazy: async () => ({ Component: (await import('./pages/ChatPage')).ChatPage }),
      },
      {
        path: '/chat/:chatId',
        lazy: async () => ({ Component: (await import('./pages/ChatPage')).ChatPage }),
      },
      {
        path: '/settings/ai',
        lazy: async () => ({ Component: (await import('./pages/AiSettingsPage')).AiSettingsPage }),
      },
      {
        path: '/welcome',
        lazy: async () => ({ Component: (await import('./pages/WelcomePage')).WelcomePage }),
      },
      {
        path: '/help',
        lazy: async () => ({ Component: (await import('./pages/HelpPage')).HelpPage }),
      },
      {
        path: '/evaluation',
        lazy: async () => ({ Component: (await import('./pages/EvaluationPage')).EvaluationPage }),
      },
      { path: '/metadata/:targetId', lazy: admin('MetadataPage') },
      { path: '/bibliography/:targetId', lazy: admin('BibliographyPage') },
      { path: '*', element: <NotFound /> },
    ],
  },
]);
