import { Link } from 'react-router-dom';
import { usePage } from '../api';
import { ErrorMessage } from '../ui';
import { formatBookCount, parseHelpData, type HelpData } from '../welcomeApi';

function welcomeStatusLabel(data: HelpData): string {
  const w = data.welcome;
  if (w.state_unavailable) {
    return 'Welcome progress could not be read, but you can open the welcome tour anytime.';
  }
  if (w.is_demo) {
    return 'You are viewing the read-only demonstration library.';
  }
  if (!w.first_run_settled && w.status === 'in_progress') {
    return `Welcome tour paused at step ${w.step_number} of ${w.total_steps}.`;
  }
  if (w.status === 'skipped') {
    return 'You skipped the welcome tour. It will not reopen on its own, and you can revisit it here anytime.';
  }
  if (w.existing_library && !w.completed_at) {
    return 'Your library is already set up. You can open the welcome tour anytime to review settings or try the demo book.';
  }
  if (w.status === 'completed' || w.first_run_settled) {
    return 'Welcome tour completed. It will not reopen on its own, and you can revisit it here anytime.';
  }
  return 'Ready when you are.';
}

export function HelpPage() {
  const query = usePage('/help');

  if (query.isPending) {
    return (
      <section className="help-shell">
        <h1>Help</h1>
        <p role="status" aria-live="polite">
          Loading Help…
        </p>
      </section>
    );
  }
  if (query.isError) {
    return (
      <section className="help-shell">
        <h1>Help</h1>
        <ErrorMessage error={query.error} />
        <p>
          <Link to="/welcome?reopen=1">Reopen welcome tour</Link>
        </p>
      </section>
    );
  }
  const page = query.data;
  if (!page || page.page !== 'help') {
    return (
      <section className="help-shell">
        <h1>Help</h1>
        <ErrorMessage error={new Error('Could not open Help right now.')} />
      </section>
    );
  }

  let data: HelpData | null = null;
  let parseErr: Error | null = null;
  try {
    data = parseHelpData(page.data, 200);
  } catch (err) {
    parseErr = err instanceof Error ? err : new Error('Could not read Help page details.');
  }
  if (parseErr || !data) {
    return (
      <section className="help-shell">
        <h1>Help</h1>
        <ErrorMessage error={parseErr ?? new Error('Could not read Help page details.')} />
      </section>
    );
  }

  return <HelpWorkspace data={data} />;
}

export function HelpWorkspace({ data }: { data: HelpData }) {
  const canResume = !data.welcome.first_run_settled && data.welcome.status === 'in_progress';

  return (
    <div className="help-shell">
      <header className="page-intro">
        <p className="eyebrow">Guides and orientation</p>
        <h1>Help</h1>
        <p className="lede">
          Reopen the welcome tour anytime, review the main places in The Reading Room, or adjust
          your reading display and optional AI assistant settings.
        </p>
      </header>

      <section className="help-card" aria-labelledby="help-welcome-heading">
        <h2 id="help-welcome-heading">Welcome tour</h2>
        <p>{welcomeStatusLabel(data)}</p>
        <div className="help-actions">
          {canResume ? (
            <>
              <Link className="button" to="/welcome">
                Resume welcome tour
              </Link>
              <Link className="button secondary" to="/welcome?reopen=1">
                Start welcome tour from step 1
              </Link>
            </>
          ) : (
            <Link className="button" to="/welcome?reopen=1">
              Reopen welcome tour
            </Link>
          )}
          <Link className="button secondary" to="/welcome?step=demo&reopen=1">
            Try the demo library
          </Link>
        </div>
      </section>

      <section className="help-card" aria-labelledby="help-places-heading">
        <h2 id="help-places-heading">Main places in The Reading Room</h2>
        <ul className="help-places-list">
          <li>
            <strong>Library</strong> — <Link to="/">Search</Link> your books locally, browse{' '}
            <Link to="/books">The shelves</Link>, explore <Link to="/scripture">Scripture</Link>, or
            add books in <Link to="/intake">Book intake</Link>.
          </li>
          <li>
            <strong>Projects</strong> — Organize Courses, Projects, selections, quotation receipts,
            work notes, and Project work records in{' '}
            <Link to="/projects">Courses &amp; projects</Link>.
          </li>
          <li>
            <strong>Chat</strong> — Start a Private chat in <Link to="/chat">Chat</Link>, a Course
            chat inside a Course, or a recorded Assistant chat inside a Project.
          </li>
          <li>
            <strong>Check &amp; Proofread Studio</strong> — Inside any Project under{' '}
            <Link to="/projects">Courses &amp; projects</Link>, check quotations and footnotes on
            exported drafts, save Draft snapshots, or run optional proofreading passes with Withheld
            quotations.
          </li>
          <li>
            <strong>Finish and submit</strong> — Inside any Project, walk through the
            Ready-to-submit check, AI disclosure draft, Record stamp, Submission seal, and shareable
            Record packet (each packet includes a plain-language How to check page for instructors).
          </li>
        </ul>
      </section>

      <section className="help-card" aria-labelledby="help-display-heading">
        <h2 id="help-display-heading">Reading display and accessibility</h2>
        <p>
          Choose System, Paper, Dark, or High contrast in the top Appearance menu, or adjust reading
          text size (90% to 270%) and Atkinson Hyperlegible font inside any book or in the welcome
          tour. The interface is built for keyboard navigation, macOS Zoom reflow, and reduced
          motion.
        </p>
        <div className="help-actions">
          <Link className="button secondary" to="/welcome?step=display&reopen=1">
            Adjust theme and text size
          </Link>
        </div>
      </section>

      <section className="help-card" aria-labelledby="help-privacy-heading">
        <h2 id="help-privacy-heading">Your books, privacy, and optional AI</h2>
        <dl className="welcome-summary-dl">
          <div>
            <dt>Active books folder</dt>
            <dd>
              <code>{data.books_folder_path}</code>
            </dd>
          </div>
          <div>
            <dt>Books indexed here</dt>
            <dd>{formatBookCount(data.book_count)}</dd>
          </div>
          <div>
            <dt>Optional AI assistant</dt>
            <dd>
              {data.welcome.assistant.unavailable
                ? 'Could not read current AI settings'
                : data.assistant_enabled
                  ? 'Turned on in AI assistant settings'
                  : 'Off (all core search, reading, citation, and work-record tools work locally)'}
            </dd>
          </div>
        </dl>
        {data.welcome.books_folder.pending_switch && (
          <p className="notice">
            {data.welcome.books_folder.binding_available ? (
              <>
                You chose a different books folder (
                <code>{data.welcome.books_folder.chosen_path}</code>). Close and reopen The Reading
                Room before setting up the AI assistant so your consent and spending limit are saved
                in that library.
              </>
            ) : (
              <>
                You prepared a different books folder (
                <code>{data.welcome.books_folder.chosen_path}</code>). Because this session was
                started with an explicit folder setting, restart The Reading Room with that folder
                selected before setting up the AI assistant so your consent and spending limit are
                saved in that library.
              </>
            )}
          </p>
        )}
        <p>
          Original book files are never modified, moved, or uploaded. Sources marked{' '}
          <strong>local only</strong> never send their wording to an external AI provider — the
          assistant receives only Passage pointers or Withheld quotations.
        </p>
        <div className="help-actions">
          {!data.welcome.books_folder.pending_switch && (
            <Link className="button secondary" to="/settings/ai">
              Set up the AI assistant
            </Link>
          )}
          <Link className="button secondary" to="/status">
            Open Library status
          </Link>
        </div>
      </section>
    </div>
  );
}
