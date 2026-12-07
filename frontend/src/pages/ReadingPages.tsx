import {
  createElement,
  Fragment,
  useEffect,
  useRef,
  useState,
  type FormEvent,
  type ReactNode,
} from 'react';
import { useMutation, useQueryClient } from '@tanstack/react-query';
import { Link, useLocation, useNavigate, useSearchParams } from 'react-router-dom';
import {
  apiAction,
  apiDownload,
  apiSendToZotero,
  formFields,
  pageKey,
  usePage,
  type Fields,
  type UiPage,
} from '../api';
import {
  SourceBlocks,
  array,
  encode,
  humanize,
  number,
  record,
  sourceRanges,
  text,
  type DataRecord,
  type SourceRange,
} from '../components/SourceBlocks';
import { AiPermissionPanel } from '../components/AiPermissionPanel';
import { BookshareReaderLink } from '../components/BookshareReaderLink';
import { ReturnToChatBanner } from '../components/ChatResearchView';
import { ReadAloudControls, useReadAloud } from '../components/ReadAloudControls';
import { ReadingDisplayControls } from '../components/ReadingDisplayControls';
import { fieldsSignature, newRequestId, safeBookshareReaderHref } from '../data';
import { SOURCE_NOTES_HEADING_ID, isLocalOnlySource, sourceLocalOnlyReason } from '../readAloud';
import {
  ProjectActivityBar,
  projectOptionLabel,
  useActiveProject,
} from '../components/ProjectActivityBar';

const labels = [
  ['full_note', 'Full footnote or endnote'],
  ['short_note', 'Shortened note'],
  ['bibliography', 'Bibliography entry'],
] as const;
const errorText = (error: unknown): string =>
  error instanceof Error
    ? error.message
    : 'The request could not finish. Your input is still here; please try again.';

function ErrorNotice({ error }: { error: unknown }) {
  return error ? (
    <p className="notice error" role="alert">
      {errorText(error)}
    </p>
  ) : null;
}

function ZoteroExportControls({
  targetId,
  scope,
  fields,
  headingLevel = 2,
}: {
  targetId: string;
  scope: 'work' | 'section' | 'unit' | 'selection' | 'passage';
  fields?: Fields;
  headingLevel?: 2 | 3;
}) {
  const fieldsKey = JSON.stringify(
    Object.keys(fields ?? {})
      .sort()
      .map((key) => [key, fields?.[key]]),
  );
  const entityKey = `${scope}:${targetId}:${fieldsKey}`;
  const [busyState, setBusyState] = useState<{
    key: string;
    action: 'download' | 'send';
  } | null>(null);
  const [feedback, setFeedback] = useState<{
    key: string;
    message: string;
    tone: 'status' | 'notice' | 'error';
  } | null>(null);
  const busyRef = useRef(false);
  const controllerRef = useRef<AbortController | null>(null);
  const requestIdRef = useRef(0);
  const activeKeyRef = useRef(entityKey);
  const mountedRef = useRef(true);
  useEffect(() => {
    mountedRef.current = true;
    activeKeyRef.current = entityKey;
    busyRef.current = false;
    setBusyState(null);
    setFeedback(null);
    return () => {
      mountedRef.current = false;
      busyRef.current = false;
      requestIdRef.current += 1;
      controllerRef.current?.abort();
      controllerRef.current = null;
    };
  }, [entityKey]);

  const busy = busyState?.key === entityKey ? busyState.action : null;
  const activeFeedback = feedback?.key === entityKey ? feedback : null;
  const payload: Fields = { scope, ...fields };

  async function downloadCsl() {
    if (busyRef.current) return;
    busyRef.current = true;
    const id = ++requestIdRef.current;
    const controller = new AbortController();
    controllerRef.current = controller;
    setBusyState({ key: entityKey, action: 'download' });
    setFeedback({ key: entityKey, message: 'Preparing CSL-JSON export…', tone: 'status' });
    try {
      await apiDownload(
        `/api/zotero/export/${encode(targetId)}`,
        payload,
        controller.signal,
        () =>
          !controller.signal.aborted &&
          mountedRef.current &&
          requestIdRef.current === id &&
          activeKeyRef.current === entityKey,
      );
      if (
        controller.signal.aborted ||
        !mountedRef.current ||
        requestIdRef.current !== id ||
        activeKeyRef.current !== entityKey
      )
        return;
      setFeedback({
        key: entityKey,
        message: 'CSL-JSON download is ready. Import it in Zotero using File → Import.',
        tone: 'status',
      });
    } catch (error) {
      if (
        controller.signal.aborted ||
        (error instanceof DOMException && error.name === 'AbortError') ||
        !mountedRef.current ||
        requestIdRef.current !== id ||
        activeKeyRef.current !== entityKey
      )
        return;
      setFeedback({ key: entityKey, message: errorText(error), tone: 'error' });
    } finally {
      if (controllerRef.current === controller) controllerRef.current = null;
      if (mountedRef.current && requestIdRef.current === id) {
        busyRef.current = false;
        setBusyState(null);
      }
    }
  }

  async function sendToZotero() {
    if (busyRef.current) return;
    busyRef.current = true;
    const id = ++requestIdRef.current;
    const controller = new AbortController();
    controllerRef.current = controller;
    setBusyState({ key: entityKey, action: 'send' });
    setFeedback({ key: entityKey, message: 'Sending record to Zotero…', tone: 'status' });
    try {
      const result = await apiSendToZotero(targetId, payload, controller.signal);
      if (
        controller.signal.aborted ||
        !mountedRef.current ||
        requestIdRef.current !== id ||
        activeKeyRef.current !== entityKey
      )
        return;
      setFeedback({
        key: entityKey,
        message: result.message,
        tone: result.sent ? 'status' : 'notice',
      });
    } catch (error) {
      if (
        controller.signal.aborted ||
        (error instanceof DOMException && error.name === 'AbortError') ||
        !mountedRef.current ||
        requestIdRef.current !== id ||
        activeKeyRef.current !== entityKey
      )
        return;
      setFeedback({ key: entityKey, message: errorText(error), tone: 'error' });
    } finally {
      if (controllerRef.current === controller) controllerRef.current = null;
      if (mountedRef.current && requestIdRef.current === id) {
        busyRef.current = false;
        setBusyState(null);
      }
    }
  }

  const headingId = `zotero-export-heading-${scope}`;
  return (
    <section aria-labelledby={headingId} aria-busy={busy !== null}>
      {headingLevel === 3 ? (
        <h3 id={headingId}>Export to Zotero</h3>
      ) : (
        <h2 id={headingId}>Export to Zotero</h2>
      )}
      <p className="hint">
        Exports CSL-JSON keeping scoped contributor roles, edition, book format read, and Reading
        Room verification state. Unverified or provisional fields stay clearly marked. Send to
        Zotero talks only to Zotero desktop running on this computer.
      </p>
      <div className="selection-actions">
        <button
          type="button"
          className="secondary"
          aria-disabled={busy !== null}
          onClick={() => void downloadCsl()}
        >
          Download CSL-JSON for Zotero
        </button>
        <button
          type="button"
          className="secondary"
          aria-disabled={busy !== null}
          onClick={() => void sendToZotero()}
        >
          Send to Zotero
        </button>
      </div>
      <p
        role="status"
        aria-live="polite"
        className={
          activeFeedback?.tone === 'error'
            ? 'notice error'
            : activeFeedback?.tone === 'notice'
              ? 'notice'
              : undefined
        }
      >
        {activeFeedback?.message ?? ''}
      </p>
    </section>
  );
}

function Values({ value }: { value: unknown }) {
  if (value === null || value === undefined || value === '') return <span>Not recorded</span>;
  if (Array.isArray(value))
    return (
      <ul>
        {value.map((item, i) => (
          <li key={i}>
            <Values value={item} />
          </li>
        ))}
      </ul>
    );
  if (typeof value === 'object')
    return (
      <dl className="details-list">
        {Object.entries(record(value)).map(([key, item]) => (
          <div key={key}>
            <dt>{humanize(key)}</dt>
            <dd>
              {key === 'issues' && Array.isArray(item) ? (
                <StructuralIssues items={item} />
              ) : (
                <Values value={item} />
              )}
            </dd>
          </div>
        ))}
      </dl>
    );
  return <>{typeof value === 'boolean' ? (value ? 'Yes' : 'No') : text(value)}</>;
}

export function StructuralIssues({ items }: { items: unknown[] }) {
  const grouped = new Map<
    string,
    { message: string; count: number; examples: string[]; more: boolean }
  >();
  for (const value of items) {
    const item = record(value);
    const message =
      text(item.message) || humanize(item.code) || text(value, 'Unresolved source structure');
    const key = text(item.code) + ':' + message;
    const group = grouped.get(key) ?? { message, count: 0, examples: [], more: false };
    group.count += 1;
    const label = text(item.label) || text(item.heading);
    if (label && !group.examples.includes(label)) {
      if (group.examples.length < 3) group.examples.push(label);
      else group.more = true;
    }
    grouped.set(key, group);
  }
  return (
    <ul className="structural-issues">
      {Array.from(grouped.entries()).map(([key, item]) => (
        <li key={key}>
          {item.message}
          {item.count > 1 && <span className="hint"> ({item.count} occurrences)</span>}
          {item.examples.length > 0 && (
            <p className="hint">
              Examples:{' '}
              {item.examples
                .map((label) => (label.length > 140 ? label.slice(0, 139) + '…' : label))
                .join('; ')}
              {item.more ? '; and others' : ''}.
            </p>
          )}
        </li>
      ))}
    </ul>
  );
}

function Limitations({ value }: { value: unknown }) {
  const items = array(value);
  return items.length ? (
    <aside className="notice" aria-label="Source limitations">
      <ul>
        {items.map((item, i) => (
          <li key={i}>
            <Values value={item} />
          </li>
        ))}
      </ul>
    </aside>
  ) : null;
}

function Resource({ children }: { children: (data: DataRecord) => ReactNode }) {
  const query = usePage();
  const location = useLocation();
  if (query.isPending) return <p role="status">Opening the source…</p>;
  if (query.error)
    return (
      <>
        <h1>We couldn’t open that.</h1>
        <ErrorNotice error={query.error} />
        <button type="button" onClick={() => void query.refetch()}>
          Try again
        </button>
      </>
    );
  return (
    <Fragment key={location.pathname + location.search}>
      {children(record(query.data.data))}
    </Fragment>
  );
}

function LocalForm({
  action,
  children,
  className,
  requestIdPrefix,
  onStart,
  onSaved,
  onError,
}: {
  action: string;
  children: ReactNode;
  className?: string;
  requestIdPrefix?: string;
  onStart?: () => void;
  onSaved?: (page?: UiPage) => void;
  onError?: () => void;
}) {
  const navigate = useNavigate();
  const location = useLocation();
  const client = useQueryClient();
  const pending = useRef(false);
  const lastAttempt = useRef<{ action: string; signature: string; requestId: string } | null>(null);
  const mutation = useMutation({
    mutationFn: (fields: Fields) => apiAction(action, fields),
    retry: false,
    networkMode: 'always',
    onSettled: () => {
      pending.current = false;
    },
    onError: () => {
      onError?.();
    },
    onSuccess: async (result) => {
      lastAttempt.current = null;
      await client.invalidateQueries({ queryKey: ['page'], refetchType: 'none' });
      if ('redirect' in result) {
        const target = new URL(result.redirect, window.location.origin);
        await navigate(target.pathname + target.search + target.hash);
        await client.invalidateQueries({ queryKey: pageKey(target.pathname + target.search) });
        onSaved?.();
      } else {
        client.setQueryData(pageKey(location.pathname + location.search), result);
        onSaved?.(result);
      }
    },
  });
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (pending.current) return;
    pending.current = true;
    onStart?.();
    const fields = formFields(event.currentTarget, (event.nativeEvent as SubmitEvent).submitter);
    let payload = fields;
    if (requestIdPrefix) {
      const signature = fieldsSignature(fields);
      const prior = lastAttempt.current;
      const requestId =
        prior && prior.action === action && prior.signature === signature
          ? prior.requestId
          : newRequestId(requestIdPrefix);
      lastAttempt.current = { action, signature, requestId };
      payload = { ...fields, request_id: requestId };
    }
    mutation.mutate(payload);
  }
  return (
    <form
      method="post"
      action={action}
      className={className}
      onSubmit={submit}
      aria-busy={mutation.isPending}
    >
      {children}
      <p role="status">{mutation.isPending ? 'Saving…' : ''}</p>
      <ErrorNotice error={mutation.error} />
    </form>
  );
}

function ResearchForm({
  scope,
  target,
  projects,
  projectsError,
  saved,
  selectedProjectId,
  unresolvedProjectId = '',
  onSelectProject,
}: {
  scope: 'passage' | 'unit' | 'selection';
  target: string;
  projects: DataRecord[];
  projectsError?: string;
  saved?: boolean;
  selectedProjectId?: string;
  unresolvedProjectId?: string;
  onSelectProject?: (projectId: string) => void;
}) {
  const [saveTick, setSaveTick] = useState(0);
  const [announcedSaved, setAnnouncedSaved] = useState(false);
  const [localProjectId, setLocalProjectId] = useState('');
  const [selectedProjectLabel, setSelectedProjectLabel] = useState('');
  const isControlled = selectedProjectId !== undefined && Boolean(onSelectProject);
  const currentProjectId = isControlled ? selectedProjectId : localProjectId;
  useEffect(() => {
    setLocalProjectId('');
    setSelectedProjectLabel('');
  }, [scope, target]);
  useEffect(() => {
    if (!currentProjectId) {
      setSelectedProjectLabel('');
      return;
    }
    const matched = projects.find((project) => text(project.id) === currentProjectId);
    if (matched) {
      setSelectedProjectLabel(projectOptionLabel(matched, { includeWorkRecordState: false }));
    }
  }, [currentProjectId, projects]);
  useEffect(() => {
    if (saved !== true && saveTick === 0) {
      setAnnouncedSaved(false);
      return;
    }
    setAnnouncedSaved(false);
    const frame = requestAnimationFrame(() => setAnnouncedSaved(true));
    return () => cancelAnimationFrame(frame);
  }, [saved, saveTick]);
  const hasProjectsError = Boolean(projectsError);
  const selectedInList =
    Boolean(currentProjectId) && projects.some((p) => text(p.id) === currentProjectId);
  return (
    <section className="research-record" id="research-record" aria-labelledby="record-heading">
      <h2 id="record-heading">Keep a research note</h2>
      <div className="live-region" role="status" aria-live="polite" aria-atomic="true">
        {announcedSaved ? <p className="notice">Your research note was saved.</p> : null}
      </div>
      <p>
        This records use of{' '}
        {scope === 'selection'
          ? 'the exact selected text'
          : scope === 'unit'
            ? 'the whole reading unit'
            : 'this passage'}
        . Opening it does not add a research-use event.
      </p>
      <LocalForm
        action={scope === 'passage' ? '/usage' : '/usage/target'}
        requestIdPrefix="use"
        onStart={() => setAnnouncedSaved(false)}
        onSaved={() => setSaveTick((count) => count + 1)}
      >
        {scope === 'passage' ? (
          <input type="hidden" name="passage_id" value={target} />
        ) : (
          <>
            <input type="hidden" name="scope" value={scope} />
            <input type="hidden" name="target_id" value={target} />
          </>
        )}
        <div className="form-grid">
          <div>
            <label htmlFor="purpose">Purpose</label>
            <select id="purpose" name="purpose">
              <option value="research">General research</option>
              <option value="class-prep">Class preparation</option>
              <option value="substack">Substack</option>
              <option value="efm">EfM</option>
            </select>
          </div>
          <div>
            <label htmlFor="project-id">
              Project <span className="optional">(optional)</span>
            </label>
            <select
              id="project-id"
              name="project_id"
              value={currentProjectId}
              onChange={(event) => {
                const nextId = event.currentTarget.value;
                if (isControlled && onSelectProject) {
                  onSelectProject(nextId);
                } else {
                  setLocalProjectId(nextId);
                }
                const matched = projects.find((project) => text(project.id) === nextId);
                setSelectedProjectLabel(
                  matched
                    ? projectOptionLabel(matched, { includeWorkRecordState: false })
                    : nextId
                      ? selectedProjectLabel
                      : '',
                );
              }}
              aria-describedby={
                hasProjectsError ? 'project-id-error project-id-help' : 'project-id-help'
              }
            >
              <option value="">No project selected</option>
              {currentProjectId && !selectedInList && (
                <option value={currentProjectId}>
                  {currentProjectId === unresolvedProjectId
                    ? `${currentProjectId} (unverified saved selection — project choices unavailable)`
                    : `${selectedProjectLabel || currentProjectId}${
                        hasProjectsError
                          ? ' (selection preserved — project choices unavailable)'
                          : ' (previously selected)'
                      }`}
                </option>
              )}
              {projects.map((project) => (
                <option key={text(project.id)} value={text(project.id)}>
                  {projectOptionLabel(project, { includeWorkRecordState: false })}
                </option>
              ))}
            </select>
            {hasProjectsError && (
              <p id="project-id-error" className="notice error" role="alert">
                {projectsError}
              </p>
            )}
            <p id="project-id-help" className="hint">
              {hasProjectsError ? (
                <>
                  Project choices are currently unavailable. Leave this set to “No project selected”
                  to save an unlinked research note, or inspect{' '}
                  <Link to="/projects">Courses &amp; projects</Link> before linking a note to a
                  Project.
                </>
              ) : projects.length > 0 ? (
                <>
                  Link this note to a Project identity (and its Project work record when enabled).{' '}
                  <Link to="/projects">Manage courses and projects</Link>.
                </>
              ) : (
                <>
                  No active projects yet. <Link to="/projects">Create a course or project</Link> to
                  link research use by project identity.
                </>
              )}
            </p>
          </div>
        </div>
        <label htmlFor="kind">How did you engage with this source?</label>
        <select id="kind" name="kind">
          <option value="inspected">Inspected — read or considered it</option>
          <option value="offered">Offered — included among possible sources</option>
          <option value="recommended">Recommended — suggested using it</option>
          <option value="selected">Selected — chose it for a project</option>
          <option value="used">Used — incorporated it into the work</option>
        </select>
        <label htmlFor="notes">
          Your note <span className="optional">(optional)</span>
        </label>
        <textarea id="notes" name="notes" rows={4} maxLength={4000} />
        <button type="submit">Save research note</button>
      </LocalForm>
    </section>
  );
}

function restoreObject(key: string): DataRecord {
  try {
    return record(JSON.parse(sessionStorage.getItem(key) || '{}'));
  } catch {
    return {};
  }
}

function saveObject(key: string, value: DataRecord) {
  try {
    sessionStorage.setItem(key, JSON.stringify(value));
  } catch {
    /* Reading works without optional browser storage. */
  }
}

function Outline({ outline, work }: { outline: DataRecord; work: DataRecord }) {
  const location = useLocation();
  const key = `reading-room:outline:${text(work.id)}:${number(outline.offset)}`;
  const root = useRef<HTMLDivElement>(null);
  const [opened, setOpened] = useState<Record<string, boolean>>(() => {
    const stored = record(restoreObject(key).open);
    return Object.fromEntries(
      Object.entries(stored).filter(
        (entry): entry is [string, boolean] => typeof entry[1] === 'boolean',
      ),
    );
  });
  function persist(next: Record<string, boolean>) {
    setOpened(next);
    saveObject(key, { ...restoreObject(key), open: next });
  }
  function toggle(id: string, value: boolean) {
    if (!value && document.getElementById(`${id}-children`)?.contains(document.activeElement))
      root.current
        ?.querySelector<HTMLButtonElement>(`[aria-controls="${CSS.escape(id)}-children"]`)
        ?.focus();
    persist({ ...opened, [id]: value });
  }
  function all(expanded: boolean) {
    const result: Record<string, boolean> = {};
    const visit = (nodes: unknown) =>
      array(nodes).forEach((value) => {
        const node = record(value);
        if (array(node.children).length) {
          result[`outline-${text(node.id)}`] = expanded;
          visit(node.children);
        }
      });
    visit(outline.nodes);
    persist(result);
  }
  function remember(node: DataRecord) {
    saveObject(key, { ...restoreObject(key), open: opened, focus: text(node.id), returning: true });
    try {
      sessionStorage.setItem(
        `reading-room:return:${text(node.unit_id)}`,
        `${location.pathname}?outline_offset=${number(outline.offset)}#outline-${text(node.id)}`,
      );
    } catch {
      /* Optional browser history. */
    }
  }
  useEffect(() => {
    const saved = restoreObject(key);
    if (saved.returning && saved.focus) {
      const node = root.current?.querySelector<HTMLElement>(
        `[data-outline-link="${CSS.escape(text(saved.focus))}"]`,
      );
      if (node) {
        node.focus({ preventScroll: true });
        node.scrollIntoView({ block: 'center' });
      }
      saveObject(key, { ...saved, returning: false });
    }
  }, [key]);
  function branch(nodes: unknown, level = 3): ReactNode {
    return (
      <ol className="outline-list">
        {array(nodes).map((value, i) => {
          const node = record(value);
          const id = `outline-${text(node.id, String(i))}`;
          const children = array(node.children);
          const expanded = opened[id] ?? level === 3;
          const href = node.unit_id
            ? `/units/${encode(node.unit_id)}${node.anchor_block_id ? `?anchor=${encode(node.anchor_block_id)}#${encode(node.anchor_block_id)}` : ''}`
            : node.passage_id
              ? `/read/${encode(node.passage_id)}`
              : '';
          const title = text(node.title, 'Untitled section');
          const link = (
            <Link to={href} data-outline-link={text(node.id)} onClick={() => remember(node)}>
              {title}
            </Link>
          );
          const heading = children.length ? (
            <button
              type="button"
              className="outline-toggle"
              aria-expanded={expanded}
              aria-controls={`${id}-children`}
              onClick={() => toggle(id, !expanded)}
            >
              <span aria-hidden="true" className="outline-indicator">
                {expanded ? '−' : '+'}
              </span>{' '}
              {title}
            </button>
          ) : href ? (
            link
          ) : (
            title
          );
          return (
            <li id={id} key={id} className="outline-node">
              <div
                role="heading"
                aria-level={Math.max(3, number(node.depth, level - 2) + 2)}
                className="outline-heading"
              >
                {heading}
              </div>
              {Boolean(
                node.attribution &&
                (node.attribution_verified || node.attribution_status === 'confirmed'),
              ) && <p className="outline-credit">{text(node.attribution)}</p>}
              {node.continued === true && (
                <p className="outline-continuation">Continued from the previous contents page</p>
              )}
              {children.length > 0 && Boolean(node.unit_id) && (
                <p className="outline-read">
                  <Link to={href} data-outline-link={text(node.id)} onClick={() => remember(node)}>
                    Read {title}
                  </Link>
                </p>
              )}
              {Boolean(node.section_id) && (
                <p className="outline-edit">
                  <Link to={`/review/${encode(node.section_id)}?work=${encode(work.id)}`}>
                    Review and edit information for {title}
                  </Link>
                </p>
              )}
              {children.length > 0 && (
                <div id={`${id}-children`} hidden={!expanded}>
                  {branch(children, level + 1)}
                </div>
              )}
            </li>
          );
        })}
      </ol>
    );
  }
  const report = record(outline.report);
  return (
    <>
      {(report.status === 'needs_review' || report.state === 'needs_review') && (
        <div className="notice">
          <p>
            <strong>Some book structure needs review.</strong> The outline shows supported
            relationships; unresolved text remains readable.
          </p>
          {array(report.issues).length > 0 && (
            <details>
              <summary>Structural review notes</summary>
              <StructuralIssues items={array(report.issues)} />
              <p>
                <a href={`/api/contents/${encode(work.id)}`}>Detailed structure report (JSON)</a>
              </p>
            </details>
          )}
        </div>
      )}
      {array(outline.ancestors).length > 0 && (
        <p className="breadcrumb">
          Continued within{' '}
          {array(outline.ancestors)
            .map((a) => text(record(a).title))
            .join(' / ')}
        </p>
      )}
      <div ref={root} className="book-outline">
        <div className="outline-actions">
          <button type="button" className="secondary" onClick={() => all(true)}>
            Expand all on this page
          </button>
          <button type="button" className="secondary" onClick={() => all(false)}>
            Collapse all on this page
          </button>
        </div>
        {array(outline.nodes).length ? (
          branch(outline.nodes)
        ) : (
          <p className="empty-state">No outline entries are available on this page.</p>
        )}
      </div>
      <nav className="page-nav" aria-label="Book contents pages">
        {outline.previous_offset != null && (
          <Link
            to={`/books/${encode(work.id)}?outline_offset=${number(outline.previous_offset)}#contents-heading`}
          >
            ← Previous contents
          </Link>
        )}
        {outline.next_offset != null && (
          <Link
            to={`/books/${encode(work.id)}?outline_offset=${number(outline.next_offset)}#contents-heading`}
          >
            Continue contents →
          </Link>
        )}
      </nav>
    </>
  );
}

function formatBookSemanticCoverage(coverage: DataRecord): string {
  const engine = text(coverage.engine);
  const target = text(coverage.target_engine);
  if (engine === 'openai') return 'Covered by OpenAI (openai).';
  if (engine === 'local' || engine.startsWith('local:'))
    return `Covered on-device by ${engine} (no external AI provider calls).`;
  if (engine === 'restricted_uncovered')
    return 'Excluded from external semantic search (local-only source; exact search covers this copy locally).';
  if (engine === 'pending')
    return target
      ? `Pending semantic indexing for ${target} (exact search covers this copy locally).`
      : 'Pending semantic indexing (exact search covers this copy locally).';
  if (engine === 'exact_only')
    return 'Exact-text search only (no semantic engine covers this copy).';
  return `Semantic coverage status: ${engine}.`;
}

function BookContent({ data }: { data: DataRecord }) {
  const [searchParams] = useSearchParams();
  const work = record(data.work);
  const profile = record(work.profile);
  const metadata = record(work.metadata);
  const aiPermission = record(data.ai_permission ?? work.ai_processing_permission);
  const semanticCoverage = record(data.semantic_coverage ?? work.semantic_coverage);
  const edition = text(work.edition) || text(metadata.edition);
  const year = text(work.year) || text(metadata.publication_year);
  const offset = number(data.section_offset);
  const outlineOffset = number(record(data.outline).offset);
  return (
    <>
      <ReturnToChatBanner />
      <p className="breadcrumb">
        <Link to="/books">The shelves</Link> / Book
      </p>
      <section className="page-intro book-intro">
        <p className="eyebrow">On the shelf</p>
        <h1>{text(work.title)}</h1>
        <p className="lede">
          {array(work.contributors).some((v) => record(v).role === 'editor') && 'Edited by '}
          {text(work.author) || text(work.attribution) || 'Author not yet recorded'}
        </p>
        {(edition || year) && <p>{[edition, year].filter(Boolean).join(' · ')}</p>}
        {safeBookshareReaderHref(work.bookshare_reader_url) && (
          <p className="bookshare-reader-actions">
            <BookshareReaderLink
              url={work.bookshare_reader_url}
              destinationCue={text(work.title, 'this book')}
              variant="button"
            />
          </p>
        )}
      </section>
      <Limitations value={work.limitations} />
      {['source_quality_note', 'source_scope_note', 'catalog_discrepancy']
        .filter((key) => metadata[key])
        .map((key) => (
          <p key={key} className="notice">
            {text(metadata[key])}
          </p>
        ))}
      <div className="reading-layout">
        <section aria-labelledby="contents-heading">
          <h2 id="contents-heading">Contents</h2>
          {data.outline != null ? (
            <Outline outline={record(data.outline)} work={work} />
          ) : array(work.sections).length ? (
            <>
              <p className="hint">
                Sections {offset + 1}–{offset + array(work.sections).length}
                {work.sections_total != null && ` of ${text(work.sections_total)}`}
              </p>
              <ol className="contents-list" start={offset + 1}>
                {array(work.sections).map((value, i) => {
                  const section = record(value);
                  return (
                    <li key={text(section.id, String(i))}>
                      <div>
                        {section.passage_id ? (
                          <Link to={`/read/${encode(section.passage_id)}`}>
                            {text(section.title, 'Untitled section')}
                          </Link>
                        ) : (
                          text(section.title, 'Untitled section')
                        )}
                        {section.count != null && (
                          <span className="hint">{text(section.count)} indexed passages</span>
                        )}
                      </div>
                      <Link
                        className="small-link"
                        to={`/review/${encode(section.id)}?work=${encode(work.id)}&section_offset=${offset}`}
                      >
                        Review and edit information for {text(section.title, 'this section')}
                      </Link>
                    </li>
                  );
                })}
              </ol>
              <nav className="page-nav" aria-label="Book contents pages">
                {work.previous_section_offset != null && (
                  <Link
                    to={`/books/${encode(work.id)}?section_offset=${number(work.previous_section_offset)}#contents-heading`}
                  >
                    ← Previous sections
                  </Link>
                )}
                {work.next_section_offset != null && (
                  <Link
                    to={`/books/${encode(work.id)}?section_offset=${number(work.next_section_offset)}#contents-heading`}
                  >
                    Next sections →
                  </Link>
                )}
              </nav>
            </>
          ) : (
            <p className="empty-state">
              No readable sections are indexed on this page.{' '}
              <Link to="/status">Check library status</Link> for extraction limitations.
            </p>
          )}
        </section>
        <aside className="book-aside" aria-labelledby="book-info-heading">
          <h2 id="book-info-heading">About this copy</h2>
          {Object.keys(profile).length ? (
            <>
              {Boolean(profile.description) && <p>{text(profile.description)}</p>}
              {['subjects', 'forms'].map((key) =>
                profile[key] ? (
                  <p key={key}>
                    <strong>{key === 'subjects' ? 'Subjects' : 'Form or genre'}</strong>
                    <br />
                    {Array.isArray(profile[key])
                      ? array(profile[key])
                          .map((v) => text(v))
                          .join(', ')
                      : text(profile[key])}
                  </p>
                ) : null,
              )}
              <details>
                <summary>Full book profile</summary>
                <Values value={profile} />
              </details>
            </>
          ) : (
            <p>No subject profile has been recorded yet.</p>
          )}
          <p>
            <Link to={`/review/${encode(work.id)}?work=${encode(work.id)}`}>
              Review book details
            </Link>
          </p>
          <p>
            <Link to={`/review/${encode(work.id)}`}>Review book citation details</Link>
          </p>
          <AiPermissionPanel
            entityId={text(work.id)}
            actionPath={`/books/${encode(work.id)}/ai-permission`}
            permission={aiPermission}
            extraFields={{
              section_offset: searchParams.get('section_offset') ?? String(offset),
              outline_offset: searchParams.get('outline_offset') ?? String(outlineOffset),
            }}
            headingLevel="h3"
          />
          {Boolean(text(semanticCoverage.engine)) && (
            <section className="semantic-coverage-panel" aria-labelledby="book-semantic-heading">
              <h3 id="book-semantic-heading">Semantic coverage</h3>
              <p>{formatBookSemanticCoverage(semanticCoverage)}</p>
            </section>
          )}
          {Boolean(work.id) && (
            <ZoteroExportControls targetId={text(work.id)} scope="work" headingLevel={3} />
          )}
          {array(work.files).length > 0 && (
            <details>
              <summary>Local source files</summary>
              <Values value={work.files} />
            </details>
          )}
        </aside>
      </div>
    </>
  );
}

export function BookPage() {
  return <Resource>{(data) => <BookContent data={data} />}</Resource>;
}
export function ContentsPage() {
  return (
    <Resource>
      {(data) => (
        <>
          <h1>Book contents</h1>
          <Outline work={record(data.work)} outline={record(data.outline)} />
        </>
      )}
    </Resource>
  );
}

function PassageContent({ data }: { data: DataRecord }) {
  const navigate = useNavigate();
  const passageRoot = useRef<HTMLElement>(null);
  const reading = record(data.reading);
  const passage = record(reading.passage);
  const section = record(reading.section);
  const projects = array(data.projects).map(record);
  const projectsError = text(data.projects_error);
  const { activeProjectId, unresolvedProjectId, setActiveProjectId } = useActiveProject(
    projects,
    !projectsError,
    Boolean(projectsError),
  );
  const context = number(data.context, 3);
  const id = encode(passage.id);
  const readAloud = useReadAloud({
    readingKey: `passage:${text(passage.id)}:${context}:${number(reading.offset)}`,
    blocks: reading.blocks,
    mode: 'passage',
    isLocalOnly: isLocalOnlySource(reading),
    localOnlyReason: sourceLocalOnlyReason(reading),
    boundary: {
      mode: 'passage',
      currentTitle: text(passage.title, 'Passage'),
      continueHref:
        reading.next_offset != null
          ? `/read/${id}?context=${context}&offset=${number(reading.next_offset)}`
          : undefined,
      continueLabel: reading.next_offset != null ? 'Continue this passage →' : undefined,
      nextHref: reading.next ? `/read/${encode(reading.next)}?context=${context}` : undefined,
      nextLabel: reading.next ? 'Next passage' : undefined,
      bookHref: passage.work_id ? `/books/${encode(passage.work_id)}` : undefined,
    },
    containerRef: passageRoot,
  });
  const passageLabel = text(section.title)
    ? `${text(passage.title)} — ${text(section.title)}`
    : text(passage.title);
  const rawLocation = text(passage.location);
  const safeLocator =
    rawLocation && !/\b(block|paragraph|position|location|offset|rendered)\b/i.test(rawLocation)
      ? rawLocation
      : '';
  function updateContext(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const values = new URLSearchParams();
    for (const [key, value] of new FormData(event.currentTarget))
      if (typeof value === 'string') values.set(key, value);
    void navigate(`/read/${id}?${values}`);
  }
  return (
    <>
      <ReturnToChatBanner />
      <p className="breadcrumb">
        <Link to="/books">The shelves</Link> /{' '}
        <Link to={`/books/${encode(passage.work_id)}`}>{text(passage.title)}</Link>
      </p>
      <section className="page-intro reading-intro">
        <p className="eyebrow">Read in context</p>
        <h1>{text(passage.title)}</h1>
        <p className="lede">{text(passage.attribution, 'Attribution not yet recorded')}</p>
        <p className="source-location">{text(passage.location)}</p>
      </section>
      {Boolean(passage.text_type && passage.text_type !== 'unknown') && (
        <p>Text type: {humanize(passage.text_type)}</p>
      )}
      <Limitations value={passage.limitations} />
      {record(reading.ocr).low_confidence === true &&
        record(passage.ocr).low_confidence !== true && (
          <p className="notice ocr-reading-notice">
            {record(reading.ocr).low_confidence_text === false &&
            record(reading.ocr).low_confidence_folio === true
              ? 'Surrounding context includes a low-confidence OCR printed page folio; verify flagged pages against the original scanned PDF.'
              : record(reading.ocr).low_confidence_text === true &&
                  record(reading.ocr).low_confidence_folio === true
                ? 'Surrounding context includes low-confidence OCR text and a low-confidence printed page folio; verify flagged blocks and pages against the original scanned PDF.'
                : 'Surrounding context includes low-confidence OCR text; verify flagged blocks against the original scanned PDF.'}
          </p>
        )}
      {reading.truncated === true && (
        <p className="notice">
          This context view reached its length limit. Continue the matched passage below, or follow
          an adjacent passage for more context.
        </p>
      )}
      {array(passage.source_paths).length > 0 && (
        <details className="source-copy">
          <summary>Source copy and citation details</summary>
          <p>
            {text(passage.attribution)}. <cite>{text(passage.title)}</cite>
            {passage.edition ? `, ${text(passage.edition)}` : ''}. {text(passage.location)}.
          </p>
          <p className="hint">Local source files:</p>
          <ul>
            {array(passage.source_paths).map((path, i) => (
              <li key={i} className="source-path">
                {text(path)}
              </li>
            ))}
          </ul>
        </details>
      )}
      <div className="passage-actions">
        <Link className="button" to={`/cite/${id}`}>
          Cite this passage
        </Link>
        <BookshareReaderLink
          url={
            reading.bookshare_reader_url ??
            passage.bookshare_reader_url ??
            record(reading.work).bookshare_reader_url
          }
          destinationCue={safeLocator || passageLabel || text(passage.title)}
          variant="button"
        />
      </div>
      <ProjectActivityBar
        mode="read"
        scope="passage"
        targetId={text(passage.id)}
        targetLabel={passageLabel}
        locatorDisplay={safeLocator}
        projects={projects}
        projectsError={projectsError}
        showProjectsErrorAlert={false}
        activeProjectId={activeProjectId}
        unresolvedProjectId={unresolvedProjectId}
        onSelectProject={setActiveProjectId}
      />
      <div className="reading-toolbar">
        <a href="#selected-passage">Jump to the matched passage</a>
        <form method="get" onSubmit={updateContext}>
          {number(reading.offset) > 0 && (
            <input type="hidden" name="offset" value={number(reading.offset)} />
          )}
          <label htmlFor="context">Surrounding passages</label>
          <select id="context" name="context" defaultValue={context}>
            {[0, 1, 3, 5, 8].map((count) => (
              <option key={count} value={count}>
                {count} on each side
              </option>
            ))}
          </select>
          <button type="submit" className="secondary">
            Update context
          </button>
        </form>
      </div>
      <ReadingDisplayControls />
      <ReadAloudControls controller={readAloud} />
      <section ref={passageRoot} className="reading-text" aria-label="Source passages">
        <SourceBlocks
          blocks={reading.blocks}
          attribution={text(passage.attribution)}
          activeSentence={readAloud.activeHighlight}
          activeBlockId={readAloud.activeBlockId}
          onReadFromBlock={readAloud.startFromBlock}
          blockTriggerLabels={readAloud.blockTriggerLabels}
          blockKeyPrefix="passage"
        />
      </section>
      <nav className="page-nav" aria-label="Continue this long passage">
        {reading.previous_offset != null && (
          <Link to={`/read/${id}?context=${context}&offset=${number(reading.previous_offset)}`}>
            ← Earlier in this passage
          </Link>
        )}
        {reading.next_offset != null && (
          <Link to={`/read/${id}?context=${context}&offset=${number(reading.next_offset)}`}>
            Continue this passage →
          </Link>
        )}
      </nav>
      <nav className="page-nav reading-nav" aria-label="Adjacent passages">
        {Boolean(reading.previous) && (
          <Link to={`/read/${encode(reading.previous)}?context=${context}`}>
            ← Previous passage
          </Link>
        )}
        {Boolean(reading.next) && (
          <Link to={`/read/${encode(reading.next)}?context=${context}`}>Next passage →</Link>
        )}
      </nav>
      <ResearchForm
        scope="passage"
        target={text(passage.id)}
        projects={projects}
        projectsError={projectsError}
        saved={data.saved === true}
        selectedProjectId={activeProjectId}
        unresolvedProjectId={unresolvedProjectId}
        onSelectProject={setActiveProjectId}
      />
    </>
  );
}

export function PassagePage() {
  return <Resource>{(data) => <PassageContent data={data} />}</Resource>;
}

function UnitContent({ data }: { data: DataRecord }) {
  const reading = record(data.reading);
  const unit = record(reading.unit);
  const work = record(reading.work);
  const selection = record(reading.selection);
  const projects = array(data.projects).map(record);
  const projectsError = text(data.projects_error);
  const { activeProjectId, unresolvedProjectId, setActiveProjectId } = useActiveProject(
    projects,
    !projectsError,
    Boolean(projectsError),
  );
  const root = useRef<HTMLElement>(null);
  const [ranges, setRanges] = useState<SourceRange[]>([]);
  const [message, setMessage] = useState('');
  const matchRanges = array(selection.source_ranges ?? reading.source_ranges).map((value) => {
    const r = record(value);
    return { block_id: text(r.block_id), start: number(r.start), end: number(r.end) };
  });
  const baseReturn = `/books/${encode(work.id)}`;
  let returnUrl = baseReturn;
  try {
    const saved = sessionStorage.getItem(`reading-room:return:${text(unit.id)}`);
    if (saved?.startsWith(baseReturn + '?')) returnUrl = saved;
  } catch {
    /* Optional storage. */
  }
  useEffect(() => {
    let timer: ReturnType<typeof setTimeout>;
    function changed() {
      const selected = window.getSelection();
      if (!root.current || !selected || selected.isCollapsed || !selected.rangeCount) return;
      clearTimeout(timer);
      try {
        if (selected.rangeCount !== 1) throw new Error('Choose one continuous source selection.');
        const next = sourceRanges(selected.getRangeAt(0), root.current);
        if (!next.length) throw new Error('Highlight source text before choosing an action.');
        setRanges(next);
        timer = setTimeout(
          () =>
            setMessage(
              `${next.reduce((sum, item) => sum + item.end - item.start, 0)} source characters selected. Choose a citation or research-use action to review the words.`,
            ),
          250,
        );
      } catch (error) {
        setRanges([]);
        timer = setTimeout(() => setMessage(errorText(error)), 250);
      }
    }
    document.addEventListener('selectionchange', changed);
    const anchor = text(reading.anchor);
    const target = anchor ? document.getElementById(anchor) : null;
    if (target && root.current?.contains(target)) {
      target.focus({ preventScroll: true });
      target.scrollIntoView({ block: 'start' });
    }
    return () => {
      clearTimeout(timer);
      document.removeEventListener('selectionchange', changed);
    };
  }, [reading.anchor, unit.id]);
  const blocks = array(reading.blocks);
  const notes = blocks.filter((v) => record(v).role === 'note');
  const nextUnit = reading.next ? record(reading.next) : null;
  const nextUnitTitle = nextUnit ? text(nextUnit.contextual_title) || text(nextUnit.title) : '';
  const readAloud = useReadAloud({
    readingKey: `unit:${text(unit.id)}:${number(reading.cursor)}`,
    blocks: reading.blocks,
    mode: 'unit',
    isLocalOnly: isLocalOnlySource(reading),
    localOnlyReason: sourceLocalOnlyReason(reading),
    boundary: {
      mode: 'unit',
      currentTitle: text(unit.contextual_title) || text(unit.title) || 'Reading unit',
      continueHref:
        reading.next_cursor != null
          ? `/units/${encode(unit.id)}?cursor=${number(reading.next_cursor)}`
          : undefined,
      continueLabel: reading.next_cursor != null ? 'Continue this unit →' : undefined,
      nextHref: nextUnit?.id ? `/units/${encode(nextUnit.id)}` : undefined,
      nextLabel: nextUnitTitle || undefined,
      bookHref: returnUrl,
    },
    containerRef: root,
  });
  return (
    <>
      <ReturnToChatBanner />
      <nav className="breadcrumb" aria-label="Location in the book">
        <Link to="/books">The shelves</Link> / <Link to={returnUrl}>{text(work.title)}</Link>
        {array(reading.ancestors).map((value, i) => {
          const ancestor = record(value);
          return (
            <Fragment key={i}>
              {' '}
              /{' '}
              {ancestor.unit_id ? (
                <Link to={`/units/${encode(ancestor.unit_id)}`}>{text(ancestor.title)}</Link>
              ) : (
                <span>{text(ancestor.title)}</span>
              )}
            </Fragment>
          );
        })}
      </nav>
      <section className="page-intro reading-intro">
        <p className="eyebrow">
          {unit.structure_status === 'needs_review'
            ? 'Source excerpt — boundaries need review'
            : unit.kind === 'contribution'
              ? 'Contribution'
              : 'Read the complete section'}
        </p>
        <h1>{text(unit.contextual_title) || text(unit.title)}</h1>
        <p className="lede">{text(unit.attribution) || 'Contributor not yet verified'}</p>
      </section>
      <Limitations value={reading.limitations} />
      {unit.structure_status === 'needs_review' && (
        <p className="notice">
          Some surrounding structure remains unresolved. This view follows the supported boundaries
          recorded for this section.
        </p>
      )}
      {(reading.next_cursor != null || reading.previous_cursor != null) && (
        <p className="notice">
          This long reading unit continues across pages. The controls below stay within the same
          unit.
        </p>
      )}
      {Boolean(selection.id) && (
        <aside className="notice">
          <p>This reading contains your saved exact selection.</p>
          <blockquote className="selection-quotation">
            {text(selection.quotation) || text(selection.text)}
          </blockquote>
          <Link to={`/cite/selection/${encode(selection.id)}`}>Cite this selection</Link>
        </aside>
      )}
      <div className="reading-toolbar unit-actions">
        <Link className="button" to={`/cite/unit/${encode(unit.id)}`}>
          Cite this whole reading unit
        </Link>
        <BookshareReaderLink
          url={
            reading.bookshare_reader_url ?? unit.bookshare_reader_url ?? work.bookshare_reader_url
          }
          destinationCue={text(unit.contextual_title) || text(unit.title) || text(work.title)}
          variant="button"
        />
        <a href="#research-record">Record use of the whole unit</a>
        {Boolean(reading.anchor) && (
          <a href={`#${encode(reading.anchor)}`}>Jump to the matched text</a>
        )}
      </div>
      <ProjectActivityBar
        mode="read"
        scope="unit"
        targetId={text(unit.id)}
        targetLabel={text(unit.contextual_title) || text(unit.title)}
        projects={projects}
        projectsError={projectsError}
        showProjectsErrorAlert={false}
        activeProjectId={activeProjectId}
        unresolvedProjectId={unresolvedProjectId}
        onSelectProject={setActiveProjectId}
      />
      <ReadingDisplayControls />
      <ReadAloudControls controller={readAloud} />
      <LocalForm className="selection-toolbar" action="/selections">
        <input type="hidden" name="unit_id" value={text(unit.id)} />
        <input type="hidden" name="source_ranges" value={JSON.stringify(ranges)} />
        {activeProjectId ? <input type="hidden" name="project_id" value={activeProjectId} /> : null}
        <p>
          Highlight source text, then choose an action. You’ll review the exact words before citing
          or recording use.
        </p>
        <div className="selection-actions">
          <button type="submit" name="action" value="cite" disabled={!ranges.length}>
            Cite selected text
          </button>
          <button
            type="submit"
            name="action"
            value="record"
            className="secondary"
            disabled={!ranges.length}
          >
            Record use of selection
          </button>
        </div>
        <p role="status" aria-live="polite">
          {message}
        </p>
      </LocalForm>
      <article
        ref={root}
        className="reading-text unit-source"
        aria-label="Source text"
        data-unit-id={text(unit.id)}
      >
        <SourceBlocks
          blocks={blocks.filter((v) => record(v).role !== 'note')}
          unit={unit}
          ranges={matchRanges}
          activeSentence={readAloud.activeHighlight}
          activeBlockId={readAloud.activeBlockId}
          onReadFromBlock={readAloud.startFromBlock}
          blockTriggerLabels={readAloud.blockTriggerLabels}
          blockKeyPrefix="body"
        />
        {notes.length > 0 && (
          <section className="unit-source-notes" aria-labelledby="source-notes-heading">
            <h2
              id="source-notes-heading"
              className={
                readAloud.activeBlockId === SOURCE_NOTES_HEADING_ID
                  ? 'read-aloud-sentence read-aloud-active-heading'
                  : undefined
              }
              data-read-aloud-active={
                readAloud.activeBlockId === SOURCE_NOTES_HEADING_ID ? 'true' : undefined
              }
            >
              Source notes
            </h2>
            <SourceBlocks
              blocks={notes}
              unit={unit}
              ranges={matchRanges}
              activeSentence={readAloud.activeHighlight}
              activeBlockId={readAloud.activeBlockId}
              onReadFromBlock={readAloud.startFromBlock}
              blockTriggerLabels={readAloud.blockTriggerLabels}
              blockKeyPrefix="note"
            />
          </section>
        )}
      </article>
      <nav className="page-nav" aria-label="Continue this reading unit">
        {reading.previous_cursor != null && (
          <Link to={`/units/${encode(unit.id)}?cursor=${number(reading.previous_cursor)}`}>
            ← Earlier in this unit
          </Link>
        )}
        {reading.next_cursor != null && (
          <Link to={`/units/${encode(unit.id)}?cursor=${number(reading.next_cursor)}`}>
            Continue this unit →
          </Link>
        )}
      </nav>
      <nav className="page-nav" aria-label="Adjacent reading units">
        {Boolean(reading.previous) && (
          <Link to={`/units/${encode(record(reading.previous).id)}`}>
            ←{' '}
            {text(record(reading.previous).contextual_title) ||
              text(record(reading.previous).title)}
          </Link>
        )}
        {Boolean(reading.next) && (
          <Link to={`/units/${encode(record(reading.next).id)}`}>
            {text(record(reading.next).contextual_title) || text(record(reading.next).title)} →
          </Link>
        )}
      </nav>
      <ResearchForm
        scope="unit"
        target={text(unit.id)}
        projects={projects}
        projectsError={projectsError}
        saved={data.saved === true}
        selectedProjectId={activeProjectId}
        unresolvedProjectId={unresolvedProjectId}
        onSelectProject={setActiveProjectId}
      />
    </>
  );
}

export function UnitPage() {
  return <Resource>{(data) => <UnitContent data={data} />}</Resource>;
}

const UNRESOLVED_REASON_LABELS: Record<string, string> = {
  unknown_receipt: 'No matching selection receipt in this library',
  receipt_mismatch: 'Receipt claims do not match the saved selection',
  source_changed: 'Source file changed or is unavailable',
  anchors_changed: 'Source block anchors or locators changed',
  fingerprint_mismatch: 'Source text no longer matches the saved wording',
  coordinates_invalid: 'Saved source block coordinates are no longer valid',
  unit_unavailable: 'Reading unit is no longer available',
};

function formatRangeSummary(ranges: unknown): string {
  const items = array(ranges).map(record);
  if (!items.length) return '';
  return items
    .map((item) => `${text(item.block_id)} [${number(item.start)}–${number(item.end)}]`)
    .join(', ');
}

function QuotationReceiptDetails({
  data,
  headingId = 'receipt-heading',
  headingLevel = 'h2',
  showResolveLink = false,
  showErrorDiagnostic = true,
}: {
  data: DataRecord;
  headingId?: string;
  headingLevel?: 'h2' | 'h3';
  showResolveLink?: boolean;
  showErrorDiagnostic?: boolean;
}) {
  const receipt = record(data.quotation_receipt);
  const fingerprint = record(receipt.content_fingerprint);
  const coords = record(receipt.source_coordinates);
  const receiptId = text(receipt.receipt_id) || text(data.receipt_id);
  const selectionId = text(receipt.selection_id) || text(data.selection_id) || text(data.id);
  const sha256 = text(fingerprint.quotation_sha256) || text(data.quotation_sha256);
  const resolvedValue =
    typeof receipt.resolved === 'boolean'
      ? receipt.resolved
      : typeof data.resolved === 'boolean'
        ? data.resolved
        : data.available !== false;
  const unresolvedReason = text(receipt.unresolved_reason) || text(data.unresolved_reason);
  const diagnostics = record(receipt.diagnostics ?? data.diagnostics);
  const locator = record(receipt.locator ?? data.locator);
  const locatorDisplay = text(locator.display) || text(locator.value);
  const locatorVerified =
    receipt.locator_verified === true ||
    data.locator_verified === true ||
    locator.verified === true;
  const workId = text(coords.work_id) || text(receipt.work_id) || text(data.work_id);
  const unitId = text(coords.unit_id) || text(receipt.unit_id) || text(data.unit_id);
  const rangeSummary = formatRangeSummary(coords.source_ranges ?? data.source_ranges);
  const offsetUnit = text(coords.offset_unit) || text(data.offset_unit);
  if (!receiptId && !selectionId && !sha256) return null;
  const heading = createElement(headingLevel, { id: headingId }, 'Quotation receipt');
  return (
    <section className="quotation-receipt" aria-labelledby={headingId}>
      {heading}
      <dl className="details-list">
        <div>
          <dt>Resolution status</dt>
          <dd>
            {resolvedValue
              ? 'Resolved — matches exact source coordinates and saved wording'
              : `Unresolved — ${UNRESOLVED_REASON_LABELS[unresolvedReason] ?? (humanize(unresolvedReason) || 'needs source review')}`}
          </dd>
        </div>
        {Boolean(receiptId) && (
          <div>
            <dt>Receipt ID</dt>
            <dd>
              <code>{receiptId}</code>
            </dd>
          </div>
        )}
        {Boolean(selectionId) && (
          <div>
            <dt>Selection ID</dt>
            <dd>
              <code>{selectionId}</code>
            </dd>
          </div>
        )}
        {(Boolean(workId) || Boolean(unitId) || Boolean(rangeSummary)) && (
          <div>
            <dt>Source coordinates</dt>
            <dd>
              {[
                workId ? `Work ${workId}` : '',
                unitId ? `Unit ${unitId}` : '',
                rangeSummary ? `Ranges: ${rangeSummary}` : '',
                offsetUnit ? `(${offsetUnit})` : '',
              ]
                .filter(Boolean)
                .join(' · ')}
            </dd>
          </div>
        )}
        {Boolean(locatorDisplay) && (
          <div>
            <dt>Citation locator</dt>
            <dd>
              {locatorDisplay}{' '}
              <span className="hint">
                ({locatorVerified ? 'verified source locator' : 'pending verification'})
              </span>
            </dd>
          </div>
        )}
        {!resolvedValue &&
          Boolean(
            array(diagnostics.mismatches).length || (showErrorDiagnostic && text(data.error)),
          ) && (
            <div>
              <dt>Diagnostics</dt>
              <dd>
                {(showErrorDiagnostic ? text(data.error) : '') ||
                  array(diagnostics.mismatches)
                    .map((v) => text(v))
                    .join(' ')}
              </dd>
            </div>
          )}
      </dl>
      {Boolean(sha256) && (
        <details className="technical-details">
          <summary>Technical details</summary>
          <dl className="details-list">
            <div>
              <dt>Content fingerprint (SHA-256)</dt>
              <dd>
                <code>{sha256}</code>
              </dd>
            </div>
          </dl>
        </details>
      )}
      {showResolveLink && (
        <p>
          <Link
            to={
              receiptId ? `/selections/resolve?receipt=${encode(receiptId)}` : '/selections/resolve'
            }
          >
            Verify or resolve a quotation receipt
          </Link>
        </p>
      )}
    </section>
  );
}

function SelectionContent({ data }: { data: DataRecord }) {
  const selection = record(data.selection);
  const available = selection.available !== false;
  const projects = array(data.projects).map(record);
  const projectsError = text(data.projects_error);
  const { activeProjectId, unresolvedProjectId, setActiveProjectId } = useActiveProject(
    projects,
    !projectsError,
    Boolean(projectsError),
  );
  const isMixedSelection =
    data.multiple_components === true || selection.multiple_components === true;
  const mixedSelectionHint = isMixedSelection
    ? 'This selection spans multiple separately credited source components. Create a selection within a single source component before recording quotation verification.'
    : undefined;
  return (
    <>
      <ReturnToChatBanner />
      <p className="breadcrumb">
        {available ? (
          <Link to={`/units/${encode(selection.unit_id)}?selection=${encode(selection.id)}`}>
            Back to the selected text in context
          </Link>
        ) : selection.work_id ? (
          <Link to={`/books/${encode(selection.work_id)}`}>View current book contents</Link>
        ) : null}
      </p>
      <section className="page-intro">
        <p className="eyebrow">Exact source selection</p>
        <h1>Review selected text.</h1>
        <p className="lede">{text(selection.title) || 'Source quotation'}</p>
      </section>
      <p>
        Check the words and boundaries below. This selection retains its original source location;
        it does not create or verify printed page numbers.
      </p>
      <blockquote className="selection-quotation">
        {text(selection.quotation) || text(selection.text)}
      </blockquote>
      {Boolean(selection.location) && <p>{text(selection.location)}</p>}
      <Limitations value={selection.warnings} />
      <QuotationReceiptDetails data={selection} showResolveLink showErrorDiagnostic={false} />
      {!available ? (
        <p className="notice">
          <strong>This saved selection needs source review.</strong> {text(selection.error)} Its
          saved quotation remains here; it has not been transferred to different text.
        </p>
      ) : data.action === 'record' ? (
        <ResearchForm
          scope="selection"
          target={text(selection.id)}
          projects={projects}
          projectsError={projectsError}
          saved={data.saved === true}
          selectedProjectId={activeProjectId}
          unresolvedProjectId={unresolvedProjectId}
          onSelectProject={setActiveProjectId}
        />
      ) : (
        <>
          <ProjectActivityBar
            mode={isMixedSelection ? 'context' : 'verify'}
            scope="selection"
            targetId={text(selection.id)}
            targetLabel={text(selection.title) || 'Selected text'}
            projects={projects}
            projectsError={projectsError}
            activeProjectId={activeProjectId}
            unresolvedProjectId={unresolvedProjectId}
            onSelectProject={setActiveProjectId}
            contextHint={mixedSelectionHint}
          />
          <p>
            <Link className="button" to={`/cite/selection/${encode(selection.id)}`}>
              Confirm selection and show citation
            </Link>
          </p>
          <p>
            <Link to={`/selections/${encode(selection.id)}?action=record`}>
              Record use of this selection
            </Link>
          </p>
        </>
      )}
    </>
  );
}

export function SelectionPage() {
  return <Resource>{(data) => <SelectionContent data={data} />}</Resource>;
}

function SelectionResolveContent({ data }: { data: DataRecord }) {
  const initialQuery = text(data.query);
  const initialResolution = data.resolution ? record(data.resolution) : null;
  const [receiptInput, setReceiptInput] = useState(initialQuery);
  const [announcement, setAnnouncement] = useState('');
  const [hidePriorResolution, setHidePriorResolution] = useState(false);
  const resolution = !hidePriorResolution ? initialResolution : null;
  const receiptObj =
    resolution && resolution.quotation_receipt ? record(resolution.quotation_receipt) : null;
  const combinedWarnings = resolution
    ? (() => {
        const base = array(resolution.warnings);
        const seen = new Set(base.map((item) => text(item)).filter(Boolean));
        const extra = array(receiptObj?.locator_warnings ?? resolution.locator_warnings).filter(
          (item) => {
            const label = text(item);
            if (!label || seen.has(label)) return false;
            seen.add(label);
            return true;
          },
        );
        return [...base, ...extra];
      })()
    : [];
  const isResolved =
    resolution !== null && resolution.resolved !== false && resolution.available !== false;
  const selectionId = resolution ? text(resolution.selection_id) || text(resolution.id) : '';
  const unitId = resolution ? text(resolution.unit_id) : '';
  const workId = resolution ? text(resolution.work_id) : '';
  return (
    <>
      <p className="breadcrumb">
        <Link to="/books">The shelves</Link> / Resolve quotation receipt
      </p>
      <section className="page-intro">
        <p className="eyebrow">Quotation verification</p>
        <h1>Resolve quotation receipt.</h1>
        <p className="lede">
          Verify a quotation receipt ID, selection ID, or JSON receipt against current source
          coordinates and saved wording.
        </p>
      </section>
      <div className="live-region" role="status" aria-live="polite" aria-atomic="true">
        {announcement ? <p className="notice">{announcement}</p> : null}
      </div>
      <LocalForm
        action="/selections/resolve"
        onStart={() => {
          setHidePriorResolution(true);
          setAnnouncement('Resolving quotation receipt…');
        }}
        onError={() => {
          setHidePriorResolution(true);
          setAnnouncement('');
        }}
        onSaved={(page) => {
          setHidePriorResolution(false);
          const nextData = page ? record(page.data) : {};
          const nextRes = nextData.resolution ? record(nextData.resolution) : null;
          if (!nextRes) {
            setAnnouncement('Could not resolve that quotation receipt.');
            return;
          }
          const ok = nextRes.resolved !== false && nextRes.available !== false;
          setAnnouncement(
            ok
              ? 'Quotation receipt resolved against exact source coordinates and saved wording.'
              : `Quotation receipt is unresolved: ${text(nextRes.error, 'source review needed')}`,
          );
        }}
      >
        <label htmlFor="receipt-input">Quotation receipt ID, selection ID, or JSON receipt</label>
        <textarea
          id="receipt-input"
          name="receipt"
          rows={4}
          value={receiptInput}
          onChange={(event) => setReceiptInput(event.currentTarget.value)}
          aria-describedby="receipt-input-help"
        />
        <p id="receipt-input-help" className="hint">
          Paste a receipt ID (<code>receipt_…</code>), selection ID (<code>selection_…</code>), or
          full JSON receipt.
        </p>
        <button type="submit">Resolve receipt</button>
      </LocalForm>
      {resolution && (
        <section aria-labelledby="resolved-status-heading">
          <h2 id="resolved-status-heading">
            {isResolved ? 'Receipt resolved' : 'Receipt unresolved'}
          </h2>
          <p className={isResolved ? 'notice' : 'notice error'}>
            {isResolved
              ? 'This quotation receipt matches the current source coordinates and saved wording.'
              : `${text(resolution.error, 'This quotation receipt could not be resolved against the current source.')} Original coordinates and saved wording are preserved without moving to different text.`}
          </p>
          {Boolean(resolution.quotation) && (
            <blockquote className="selection-quotation">{text(resolution.quotation)}</blockquote>
          )}
          <Limitations value={combinedWarnings} />
          <QuotationReceiptDetails data={resolution} headingId="resolved-receipt-heading" />
          {isResolved && selectionId ? (
            <div className="reading-toolbar">
              <Link className="button" to={`/selections/${encode(selectionId)}`}>
                Review selection
              </Link>
              <Link to={`/cite/selection/${encode(selectionId)}`}>Cite this selection</Link>
              {Boolean(unitId) && (
                <Link to={`/units/${encode(unitId)}?selection=${encode(selectionId)}`}>
                  Open in reading unit
                </Link>
              )}
            </div>
          ) : workId ? (
            <p>
              <Link to={`/books/${encode(workId)}`}>View current book contents</Link>
            </p>
          ) : null}
        </section>
      )}
    </>
  );
}

export function SelectionResolvePage() {
  return <Resource>{(data) => <SelectionResolveContent data={data} />}</Resource>;
}

function decodeCitationText(value: string): string {
  const entities: Record<string, string> = { amp: '&', lt: '<', gt: '>', quot: '"', apos: "'" };
  return value.replace(
    /&(#x[0-9a-f]+|#\d+|amp|lt|gt|quot|apos);/gi,
    (whole: string, name: string) => {
      if (name.startsWith('#')) {
        const code =
          name[1]?.toLowerCase() === 'x'
            ? Number.parseInt(name.slice(2), 16)
            : Number.parseInt(name.slice(1), 10);
        return code >= 0 && code <= 0x10ffff ? String.fromCodePoint(code) : whole;
      }
      return entities[name.toLowerCase()] ?? whole;
    },
  );
}

/** Citation formatting accepts emphasis only. No HTML parser, attributes, or resource loading. */
export function citationMarkup(value: string): ReactNode {
  const cleaned = value.replace(/<(script|style)\b[^>]*>[\s\S]*?<\/\1\s*>/gi, '');
  const root: { tag: string; children: ReactNode[] } = { tag: '', children: [] };
  const stack = [root];
  let serial = 0;
  for (const token of cleaned.split(/(<\/?(?:em|i|strong|b|cite|sup|sub)>|<br\s*\/?>)/gi)) {
    const match = /^<(\/?)(em|i|strong|b|cite|sup|sub)>$/i.exec(token);
    const current = stack.at(-1)!;
    if (match) {
      const tag = match[2].toLowerCase();
      if (!match[1]) stack.push({ tag, children: [] });
      else if (stack.length > 1 && current.tag === tag) {
        stack.pop();
        stack.at(-1)!.children.push(createElement(tag, { key: serial++ }, ...current.children));
      }
    } else if (/^<br\s*\/?>$/i.test(token)) current.children.push(<br key={serial++} />);
    else current.children.push(decodeCitationText(token.replace(/<[^>]*>/g, '')));
  }
  while (stack.length > 1) {
    const current = stack.pop()!;
    stack.at(-1)!.children.push(createElement(current.tag, { key: serial++ }, ...current.children));
  }
  return root.children;
}

function CitationFormat({
  value,
  field,
  label,
  prefix,
  onMessage,
}: {
  value: DataRecord;
  field: string;
  label: string;
  prefix: string;
  onMessage: (value: string) => void;
}) {
  const formatted = useRef<HTMLDivElement>(null);
  const selectable = useRef<HTMLTextAreaElement>(null);
  const [copying, setCopying] = useState(false);
  const plain = text(value[field]);
  const html = text(record(value.html)[field]);
  async function copy() {
    if (copying) return;
    setCopying(true);
    onMessage('Copying citation…');
    try {
      if (typeof ClipboardItem !== 'undefined' && navigator.clipboard?.write) {
        await navigator.clipboard.write([
          new ClipboardItem({
            'text/plain': new Blob([plain], { type: 'text/plain' }),
            'text/html': new Blob([formatted.current?.innerHTML ?? ''], { type: 'text/html' }),
          }),
        ]);
      } else await navigator.clipboard.writeText(plain);
      onMessage(`${label} copied.`);
    } catch {
      selectable.current?.focus();
      selectable.current?.select();
      onMessage('The citation is selected. Press Command+C or Control+C to copy it.');
    } finally {
      setCopying(false);
    }
  }
  return (
    <section className="citation-format" aria-labelledby={`label-${prefix}-${field}`}>
      <h3 id={`label-${prefix}-${field}`}>{label}</h3>
      <div ref={formatted} className="citation-preview">
        {html ? citationMarkup(html) : plain}
      </div>
      <label htmlFor={`copy-${prefix}-${field}`} className="hint">
        {label} — selectable text
      </label>
      <textarea ref={selectable} readOnly id={`copy-${prefix}-${field}`} rows={4} value={plain} />
      <button
        className="secondary citation-copy"
        type="button"
        aria-disabled={copying}
        onClick={() => void copy()}
      >
        Copy {label.toLowerCase()}
      </button>
    </section>
  );
}

function CitationFormats({
  citation,
  prefix = 'target',
  onMessage,
}: {
  citation: DataRecord;
  prefix?: string;
  onMessage: (message: string) => void;
}) {
  const components = array(citation.component_citations);
  return (
    <>
      {components.length ? (
        <>
          <p className="notice">
            The selected source contains separately credited portions. Keep their citations
            separate.
          </p>
          {components.map((value, i) => {
            const component = record(value);
            return (
              <section key={i}>
                <h3>
                  {text(component.attribution) || text(component.title) || 'Source component'}
                </h3>
                {Boolean(component.quotation || component.excerpt) && (
                  <blockquote className="selection-quotation">
                    {text(component.quotation) || text(component.excerpt)}
                  </blockquote>
                )}
                <CitationFormats
                  citation={component.citation ? record(component.citation) : component}
                  prefix={`${prefix}-${i}`}
                  onMessage={onMessage}
                />
              </section>
            );
          })}
        </>
      ) : (
        labels
          .filter(
            ([key]) =>
              Boolean(citation[key]) &&
              (key !== 'bibliography' || citation.bibliography_required !== false),
          )
          .map(([key, label]) => (
            <CitationFormat
              key={key}
              value={citation}
              field={key}
              label={label}
              prefix={prefix}
              onMessage={onMessage}
            />
          ))
      )}
      <Limitations value={citation.warnings} />
    </>
  );
}

function CitationContent({ data }: { data: DataRecord }) {
  const citation = record(data.citation);
  const passage = record(data.passage);
  const section = record(data.section);
  const locator = record(data.locator);
  const projects = array(data.projects).map(record);
  const projectsError = text(data.projects_error);
  const { activeProjectId, unresolvedProjectId, setActiveProjectId } = useActiveProject(
    projects,
    !projectsError,
    Boolean(projectsError),
  );
  const passageScope = Boolean(passage.id);
  const scope = passageScope ? 'passage' : text(data.scope);
  const target = passageScope ? text(passage.id) : text(data.target_id);
  const base = passageScope
    ? `/cite/${encode(target)}`
    : `/cite/${encode(scope)}/${encode(target)}`;
  const components = array(citation.component_citations);
  const [message, setMessage] = useState('');
  const download = useMutation({
    mutationFn: (fields: Fields) => apiDownload(`${base}/export`, fields),
    onSuccess: () => setMessage('Citation download is ready.'),
  });
  function exportCitation(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!download.isPending) download.mutate(formFields(event.currentTarget));
  }
  const zoteroFields: Fields = {};
  if (passageScope && text(data.segment_id)) zoteroFields.segment = text(data.segment_id);
  const activeLocatorValue = text(locator.value) || text(data.locator_value);
  if (activeLocatorValue) {
    zoteroFields.locator_type = text(locator.type) || text(data.locator_type) || 'page';
    zoteroFields.locator_value = activeLocatorValue;
    if (locator.verified) zoteroFields.locator_verified = 'yes';
    if (text(locator.evidence)) zoteroFields.locator_evidence = text(locator.evidence);
  }
  const zoteroScope: 'passage' | 'unit' | 'selection' = passageScope
    ? 'passage'
    : scope === 'selection'
      ? 'selection'
      : 'unit';
  const back = passageScope ? `/read/${encode(target)}` : text(data.back_url, '/books');
  const citationScope: 'selection' | 'unit' | 'passage' =
    scope === 'selection' ? 'selection' : scope === 'unit' ? 'unit' : 'passage';
  const citLocator = record(citation.locator);
  const citRung = text(citLocator.rung);
  const citOrigin = text(citLocator.origin);
  const citOriginLabel =
    text(citLocator.origin_label) ||
    (citOrigin === 'page_witness'
      ? 'Page witness'
      : citOrigin === 'source_page_markers'
        ? 'Source page markers'
        : citOrigin === 'standard_reference'
          ? 'Standard reference'
          : citOrigin === 'indexed_heading'
            ? 'Chapter or section heading'
            : citOrigin === 'supplied_override'
              ? 'Supplied locator'
              : '');
  const citRungLabel =
    citRung === 'printed_page'
      ? 'Rung 1: Printed page'
      : citRung === 'standard_reference'
        ? 'Rung 2: Standard reference'
        : citRung === 'chapter_or_section'
          ? 'Rung 3: Chapter or section'
          : citRung === 'unavailable'
            ? 'Unavailable'
            : '';
  const activeWitnessData = record(citLocator.witness);
  const pageWitnessRecord = record(data.page_witness);
  const witnessData = Object.keys(activeWitnessData).length ? activeWitnessData : pageWitnessRecord;
  const activeWitnessId = text(witnessData.witness_id) || text(pageWitnessRecord.id);
  const currentTargetId = text(data.target_id) || text(passage.id);
  const witnessTargetScope = text(witnessData.target_scope) || text(pageWitnessRecord.target_scope);
  const witnessTargetId = text(witnessData.target_id) || text(pageWitnessRecord.target_id);
  const isInheritedWitness = Boolean(
    activeWitnessId &&
    witnessTargetScope &&
    witnessTargetId &&
    (witnessTargetScope !== citationScope || witnessTargetId !== currentTargetId),
  );
  const isSegmentView = passageScope && Boolean(text(data.segment_id));
  const witnessUrl = text(witnessData.witness_url);
  const safeWitnessUrl =
    witnessUrl.startsWith('https://') || witnessUrl.startsWith('http://') ? witnessUrl : '';
  const liveNotice =
    text(data.message) ||
    (data.witness_saved === true
      ? citOrigin === 'page_witness'
        ? 'Same-edition page witness recorded. Citation formats below use the witnessed printed page.'
        : 'Same-edition page witness recorded. Citation formats below still use the higher-priority locator currently in effect.'
      : data.witness_revoked === true
        ? 'Page witness revoked. Citation formats below reflect the remaining source locator.'
        : '');
  const citationLocatorDisplay =
    citLocator.origin === 'supplied_override' && citLocator.verified !== true
      ? ''
      : text(citLocator.display);
  const suppliedLocatorVerified = locator.verified === true && Boolean(text(locator.value));
  const hasUnverifiedLocatorPreview =
    (Boolean(text(locator.value)) && locator.verified !== true) ||
    (citLocator.origin === 'supplied_override' && citLocator.verified !== true);
  const isMixedSelection =
    scope === 'selection' &&
    (data.multiple_components === true ||
      components.length > 0 ||
      text(citation.metadata_scope) === 'mixed');
  const isMultiComponentUnit = scope === 'unit' && data.multiple_components === true;
  const needsComponentChoice = components.length > 0 || isMixedSelection || isMultiComponentUnit;
  const verifyDisabled = needsComponentChoice || hasUnverifiedLocatorPreview;
  const activityContextHint = isMixedSelection
    ? 'This selection spans multiple separately credited source components. Create a selection within a single source component before recording quotation verification.'
    : isMultiComponentUnit
      ? 'This reading unit contains separately credited source components. Verify a specific passage component or a single-component selection instead of the whole unit.'
      : needsComponentChoice
        ? passageScope
          ? 'This passage has multiple separately credited components. Choose a specific component below before recording a quotation or citation verification.'
          : 'This source item spans multiple separately credited components. Cite a single component before recording a quotation or citation verification.'
        : hasUnverifiedLocatorPreview
          ? 'You are previewing an unverified citation location. Check “I checked this locator against the source” with source evidence and preview again, or clear the location preview to use source markers before recording citation verification.'
          : undefined;
  return (
    <>
      <p className="breadcrumb">
        <Link to={back}>Back to {passageScope ? 'the passage' : 'the source in context'}</Link>
      </p>
      <section className="page-intro">
        <p className="eyebrow">Keep the source in view</p>
        <h1>
          {passageScope
            ? 'Cite this passage.'
            : scope === 'selection'
              ? 'Cite selected text.'
              : 'Cite this reading unit.'}
        </h1>
        <p className="lede">{passageScope ? text(passage.title) : text(data.target_title)}</p>
        <p>
          Chicago notes and bibliography.{' '}
          {passageScope
            ? 'Check your instructor’s requirements before submitting academic work.'
            : `This citation targets ${scope === 'selection' ? 'only your confirmed selection' : 'the whole reading unit'}.`}
        </p>
      </section>
      <div className="live-region" role="status" aria-live="polite" aria-atomic="true">
        {liveNotice ? <p className="notice">{liveNotice}</p> : null}
      </div>
      {data.saved === true && (
        <p role="status" className="notice">
          Citation details saved. The formats below use your correction.
        </p>
      )}
      <ProjectActivityBar
        mode={verifyDisabled ? 'context' : 'verify'}
        scope={citationScope}
        targetId={target}
        targetLabel={passageScope ? text(passage.title) : text(data.target_title)}
        locatorDisplay={citationLocatorDisplay}
        projects={projects}
        projectsError={projectsError}
        activeProjectId={activeProjectId}
        unresolvedProjectId={unresolvedProjectId}
        onSelectProject={setActiveProjectId}
        contextHint={activityContextHint}
        locatorFields={{
          segmentId: passageScope ? text(data.segment_id) : '',
          ...(suppliedLocatorVerified
            ? {
                locatorType: text(locator.type) || 'page',
                locatorValue: text(locator.value),
                locatorVerified: true,
                locatorEvidence: text(locator.evidence),
              }
            : {}),
        }}
      />
      {Boolean(citation.quotation) && (
        <blockquote className="selection-quotation">{text(citation.quotation)}</blockquote>
      )}
      {citationScope === 'selection' && (
        <QuotationReceiptDetails
          data={citation}
          headingId="citation-receipt-heading"
          headingLevel="h3"
        />
      )}
      {Boolean(citation.needs_review) && (!passageScope || !components.length) && (
        <aside className="notice" aria-labelledby="citation-review">
          <h2 id="citation-review">Review needed</h2>
          <p>
            This citation is a draft. Resolve missing or uncertain information before using it in a
            paper.
          </p>
          {array(citation.missing_fields).length > 0 && (
            <p>
              Missing:{' '}
              {array(citation.missing_fields)
                .map((v) => text(v))
                .join(', ')}
              .
            </p>
          )}
          {array(citation.review_fields).length > 0 && (
            <p>
              Needs verification:{' '}
              {array(citation.review_fields)
                .map((v) => text(v))
                .join(', ')}
              .
            </p>
          )}
        </aside>
      )}
      {!citation.needs_review && !components.length && (
        <p className="notice">
          The required details have recorded verification. Check that the locator identifies the
          exact words you are citing.
        </p>
      )}
      {record(citation.ocr).low_confidence === true && (
        <aside className="notice ocr-citation-warning" aria-labelledby="citation-ocr-warning">
          <h2 id="citation-ocr-warning">Low-confidence OCR in cited passage</h2>
          <p>
            {record(citation.ocr).low_confidence_text === false &&
            record(citation.ocr).low_confidence_folio === true
              ? 'A detected printed page folio for this cited passage was recognized with low confidence'
              : record(citation.ocr).low_confidence_text === true &&
                  record(citation.ocr).low_confidence_folio === true
                ? 'This cited passage includes low-confidence OCR text and a low-confidence printed page folio'
                : 'This cited passage includes text recognized with low confidence'}
            {typeof record(citation.ocr).min_confidence === 'number' &&
            Number.isFinite(record(citation.ocr).min_confidence)
              ? ` (lowest confidence ${Math.round(number(record(citation.ocr).min_confidence) * 100)}%)`
              : ''}
            . Verify the exact wording and printed page against the original scanned PDF before
            quoting or submitting.
          </p>
        </aside>
      )}
      {passageScope && components.length ? (
        <>
          <p className="notice">
            This passage contains separately credited portions. Choose the text you used below to
            get its citation.
          </p>
          <section aria-labelledby="source-components">
            <h2 id="source-components">Choose the source text you used</h2>
            <ol>
              {components.map((value, i) => {
                const component = record(value);
                const href = text(record(component.links).local_citation);
                const safe =
                  (href.startsWith('/') && !href.startsWith('//')) ||
                  href.startsWith('http://127.0.0.1:') ||
                  href.startsWith('http://localhost:');
                const path = safe
                  ? new URL(href, window.location.origin).pathname +
                    new URL(href, window.location.origin).search
                  : '';
                return (
                  <li key={i}>
                    <h3>{humanize(component.text_type)}</h3>
                    <p>{text(component.attribution)}</p>
                    <p>
                      {text(record(component.locator).display)}
                      {text(record(component.locator).origin_label)
                        ? ` (${text(record(component.locator).origin_label)})`
                        : ''}
                    </p>
                    <blockquote>{text(component.excerpt)}</blockquote>
                    <p>
                      {component.ready
                        ? 'Required citation details verified.'
                        : `Citation needs review: ${[...array(component.missing_fields), ...array(component.review_fields)].map((v) => text(v)).join(', ')}.`}
                    </p>
                    {path && (
                      <Link to={path}>
                        Cite this {humanize(component.text_type).toLowerCase()} component
                      </Link>
                    )}
                  </li>
                );
              })}
            </ol>
          </section>
        </>
      ) : (
        <>
          {citation.bibliography_required === false && (
            <p className="notice">
              Scripture normally needs no separate bibliography entry. Use the biblical reference
              and translation below; cite study notes or commentary separately.
            </p>
          )}
          <section aria-labelledby="citation-formats-heading">
            <h2 id="citation-formats-heading">Citation formats</h2>
            <CitationFormats citation={citation} onMessage={setMessage} />
          </section>
          <p role="status" aria-live="polite">
            {message}
          </p>
          <p className="hint">
            Copy buttons preserve italics where the destination supports formatted text. You can
            also select the text above and copy it with your keyboard.
          </p>
          <section aria-labelledby="citation-location">
            <h2 id="citation-location">Exact location</h2>
            {(citRungLabel || citOriginLabel || text(citLocator.ladder_reason)) && (
              <aside className="locator-ladder-summary" aria-labelledby="locator-ladder-heading">
                <h3 id="locator-ladder-heading">Locator ladder and provenance</h3>
                <dl className="locator-provenance-list">
                  {citRungLabel && (
                    <div>
                      <dt>Ladder rung</dt>
                      <dd>{citRungLabel}</dd>
                    </div>
                  )}
                  {citOriginLabel && (
                    <div>
                      <dt>Locator source</dt>
                      <dd>
                        <span
                          className={
                            citOrigin === 'page_witness'
                              ? 'locator-badge locator-badge-witness'
                              : 'locator-badge'
                          }
                        >
                          {citOriginLabel}
                        </span>
                      </dd>
                    </div>
                  )}
                  <div>
                    <dt>Resolved locator</dt>
                    <dd>{text(citLocator.display) || text(citLocator.value) || 'None recorded'}</dd>
                  </div>
                  {text(citLocator.ladder_reason) && (
                    <div>
                      <dt>Why this rung was used</dt>
                      <dd>{text(citLocator.ladder_reason)}</dd>
                    </div>
                  )}
                </dl>
              </aside>
            )}
            {(citOrigin === 'page_witness' || Boolean(activeWitnessId)) && (
              <aside
                className="notice page-witness-panel"
                aria-labelledby="page-witness-active-heading"
              >
                <h3 id="page-witness-active-heading">
                  Recorded page witness (distinct from source page markers)
                </h3>
                <dl className="page-witness-details">
                  <div>
                    <dt>Witnessed printed page</dt>
                    <dd>{text(witnessData.page)}</dd>
                  </div>
                  <div>
                    <dt>Witness identity</dt>
                    <dd>
                      {text(witnessData.witness_identity)}
                      {text(witnessData.witness_kind) && text(witnessData.witness_kind) !== 'other'
                        ? ` (${humanize(witnessData.witness_kind)})`
                        : ''}
                      {safeWitnessUrl ? (
                        <>
                          {' '}
                          <a href={safeWitnessUrl} target="_blank" rel="noopener noreferrer">
                            Open witness link
                          </a>
                        </>
                      ) : null}
                    </dd>
                  </div>
                  <div>
                    <dt>Edition evidence</dt>
                    <dd>
                      {text(witnessData.edition_evidence)}
                      {text(witnessData.witness_edition)
                        ? ` · Edition: ${text(witnessData.witness_edition)}`
                        : ''}
                      {text(witnessData.witness_year)
                        ? ` · Year: ${text(witnessData.witness_year)}`
                        : ''}
                    </dd>
                  </div>
                  <div>
                    <dt>Checked by</dt>
                    <dd>{text(witnessData.checked_by)}</dd>
                  </div>
                  <div>
                    <dt>Check date</dt>
                    <dd>{text(witnessData.checked_at)}</dd>
                  </div>
                  {isInheritedWitness && (
                    <div>
                      <dt>Recorded target scope</dt>
                      <dd>
                        Inherited from {humanize(witnessTargetScope)} (revoke or replace it on the{' '}
                        {humanize(witnessTargetScope)} review page rather than this {citationScope}{' '}
                        view)
                      </dd>
                    </div>
                  )}
                </dl>
                {activeWitnessId && !isInheritedWitness && (
                  <LocalForm action={`${base}/page-witness/revoke`} requestIdPrefix="pwrev">
                    <input type="hidden" name="witness_id" value={activeWitnessId} />
                    <label htmlFor="witness-revoke-reason">
                      Reason for revoking page witness (optional)
                    </label>
                    <input id="witness-revoke-reason" name="reason" maxLength={1000} />
                    <button className="secondary" type="submit">
                      Revoke page witness
                    </button>
                  </LocalForm>
                )}
              </aside>
            )}
            {passageScope && <p>{text(passage.location)}</p>}
            <p>
              {passageScope
                ? 'Citations follow the locator ladder: printed page (source markers or a same-edition page witness), then standard reference, then chapter or section. Word layout pages, PDF page indices, and extraction block numbers are never scholarly page numbers.'
                : 'Citations follow the locator ladder: printed page (source markers or a same-edition page witness), then standard reference, then chapter or section. Text selection preserves exact words; printed pages still require source evidence or a same-edition witness.'}
            </p>
            <LocalForm action={`${base}/preview`} requestIdPrefix="citeprev">
              {passageScope && <input type="hidden" name="segment" value={text(data.segment_id)} />}
              {activeProjectId ? (
                <input type="hidden" name="project_id" value={activeProjectId} />
              ) : null}
              <label htmlFor="locator-type">Locator type</label>
              <select
                id="locator-type"
                name="locator_type"
                defaultValue={text(locator.type) || text(data.locator_type) || 'page'}
              >
                {['page', 'standard_reference', 'chapter', 'section', 'paragraph', 'verse'].map(
                  (kind) => (
                    <option key={kind} value={kind}>
                      {humanize(kind)}
                    </option>
                  ),
                )}
              </select>
              <label htmlFor="locator-value">Citation location (optional)</label>
              <input
                id="locator-value"
                name="locator_value"
                defaultValue={text(locator.value) || text(data.locator_value)}
                maxLength={300}
              />
              <label className="checkbox-label" htmlFor="locator-verified">
                <input
                  type="checkbox"
                  id="locator-verified"
                  name="locator_verified"
                  value="yes"
                  defaultChecked={Boolean(locator.verified)}
                />{' '}
                I checked this locator against the source.
              </label>
              <label htmlFor="locator-evidence">Locator evidence (required if checked)</label>
              <textarea
                id="locator-evidence"
                name="locator_evidence"
                rows={2}
                maxLength={4000}
                defaultValue={text(locator.evidence)}
              />
              <p className="hint">
                This location applies to this citation only. Leave it blank to use the source
                markers. It does not change the entire section’s location.
              </p>
              <button className="secondary" type="submit">
                Preview this location
              </button>
            </LocalForm>
            {!needsComponentChoice && isSegmentView && (
              <p className="hint">
                You are viewing an individual credited component segment of this passage. Create an
                exact text selection (via <strong>Cite selected text</strong>) to record a
                same-edition page witness for this excerpt, or switch to the full passage view.
              </p>
            )}
            {!needsComponentChoice && !isSegmentView && (
              <details className="page-witness-form-panel">
                <summary>
                  Record a same-edition page witness (Logos, search-inside, or print copy)
                </summary>
                {citOrigin === 'source_page_markers' && (
                  <p className="hint">
                    This source copy already carries explicit source page markers. Source page
                    markers remain preferred over a page witness on Rung 1.
                  </p>
                )}
                <p className="hint">
                  Use a page witness only when consulting another identified copy of the exact same
                  edition. A different edition is strictly rejected.
                </p>
                <LocalForm action={`${base}/page-witness`} requestIdPrefix="pwrec">
                  <label htmlFor="witness-page">Witnessed printed page</label>
                  <input id="witness-page" name="page" maxLength={500} required />
                  <label htmlFor="witness-identity">
                    Witness identity (for example, Logos Bible Software or Publisher Search Inside)
                  </label>
                  <input id="witness-identity" name="witness_identity" maxLength={500} required />
                  <label htmlFor="witness-kind">Witness type</label>
                  <select id="witness-kind" name="witness_kind" defaultValue="logos">
                    <option value="logos">Logos</option>
                    <option value="search_inside">Same-edition search inside</option>
                    <option value="print_copy">Print copy</option>
                    <option value="library_copy">Library copy</option>
                    <option value="other">Other same-edition copy</option>
                  </select>
                  <label htmlFor="witness-edition-evidence">Same-edition evidence (required)</label>
                  <textarea
                    id="witness-edition-evidence"
                    name="edition_evidence"
                    rows={2}
                    maxLength={4000}
                    required
                  />
                  <label htmlFor="witness-edition">Witness edition statement (optional)</label>
                  <input id="witness-edition" name="witness_edition" maxLength={500} />
                  <label htmlFor="witness-year">Witness publication year (optional)</label>
                  <input id="witness-year" name="witness_year" maxLength={40} />
                  <label className="checkbox-label" htmlFor="witness-same-edition">
                    <input
                      type="checkbox"
                      id="witness-same-edition"
                      name="same_edition"
                      value="yes"
                    />{' '}
                    I confirmed this witness is the same edition as this source copy (different
                    editions are rejected).
                  </label>
                  <label htmlFor="witness-checked-by">Checked by</label>
                  <input id="witness-checked-by" name="checked_by" maxLength={200} required />
                  <label htmlFor="witness-checked-at">Check date (YYYY-MM-DD, optional)</label>
                  <input
                    id="witness-checked-at"
                    name="checked_at"
                    maxLength={64}
                    placeholder="YYYY-MM-DD"
                  />
                  <button className="secondary" type="submit">
                    Record page witness
                  </button>
                </LocalForm>
              </details>
            )}
          </section>
          {passageScope ? (
            <>
              {citation.metadata_scope !== 'segment' ? (
                <section aria-labelledby="citation-correct">
                  <h2 id="citation-correct">Review and edit citation details</h2>
                  <p>
                    <Link to={`/review/${encode(passage.work_id)}?passage=${encode(target)}`}>
                      Review and edit book publication details
                    </Link>
                    {Boolean(citation.contribution_target_id) && (
                      <>
                        {' '}
                        ·{' '}
                        <Link
                          to={`/review/${encode(citation.contribution_target_id)}?passage=${encode(target)}`}
                        >
                          Review and edit this contribution’s author and title
                        </Link>
                      </>
                    )}
                  </p>
                  <p>
                    <Link to={`/review/${encode(target)}?passage=${encode(target)}`}>
                      Review and edit attribution for this passage only
                    </Link>
                    {citation.metadata_scope === 'passage' && Boolean(section.id) && (
                      <>
                        {' '}
                        ·{' '}
                        <Link to={`/review/${encode(section.id)}?passage=${encode(target)}`}>
                          Review and edit the containing section
                        </Link>
                      </>
                    )}
                  </p>
                  <p>
                    Keep a chapter or poem’s author separate from the editors of its volume. For a
                    section mixing commentary, quotations, or biblical text, apply a verified credit
                    only to the passage it covers. Your evidence-backed corrections are shared with
                    Codex.
                  </p>
                </section>
              ) : (
                <p className="notice">
                  This citation belongs only to the selected source component. Ask Codex to revise
                  its recorded source boundaries or credits; editing the entire passage could affect
                  other components.{' '}
                  <Link to={`/review/${encode(passage.work_id)}?passage=${encode(target)}`}>
                    Review and edit book publication details
                  </Link>
                  .
                </p>
              )}
              <form onSubmit={exportCitation} aria-busy={download.isPending}>
                <input type="hidden" name="segment" value={text(data.segment_id)} />
                <input
                  type="hidden"
                  name="locator_type"
                  value={text(locator.type) || text(data.locator_type)}
                />
                <input
                  type="hidden"
                  name="locator_value"
                  value={text(locator.value) || text(data.locator_value)}
                />
                <input
                  type="hidden"
                  name="locator_verified"
                  value={locator.verified ? 'yes' : ''}
                />
                <input type="hidden" name="locator_evidence" value={text(locator.evidence)} />
                <label htmlFor="export-format">Export this citation</label>
                <select id="export-format" name="format">
                  <option value="txt">Plain text</option>
                  <option value="md">Markdown</option>
                  <option value="json">Structured citation data</option>
                  <option value="csl">CSL-JSON (Zotero)</option>
                </select>
                <button className="secondary" type="submit" disabled={download.isPending}>
                  Download citation
                </button>
                <ErrorNotice error={download.error} />
              </form>
            </>
          ) : (
            Boolean(citation.work_id) && (
              <p>
                <Link to={`/review/${encode(citation.work_id)}`}>
                  Review book publication details
                </Link>
              </p>
            )
          )}
          {Boolean(target) && (
            <ZoteroExportControls
              targetId={target}
              scope={zoteroScope}
              fields={zoteroFields}
              headingLevel={2}
            />
          )}
        </>
      )}
    </>
  );
}

export function CitationPage() {
  return <Resource>{(data) => <CitationContent data={data} />}</Resource>;
}

export function IllustrationPage() {
  return (
    <Resource>
      {(data) => {
        const illustration = record(data.illustration);
        return (
          <>
            <p className="breadcrumb">
              <Link to="/books">The shelves</Link>
              {Boolean(illustration.work_id) && (
                <>
                  {' '}
                  / <Link to={`/books/${encode(illustration.work_id)}`}>Book contents</Link>
                </>
              )}
            </p>
            <section className="page-intro">
              <p className="eyebrow">Reading context</p>
              <h1>Source illustration</h1>
              <p className="lede">{text(illustration.filename)}</p>
            </section>
            {illustration.description_status === 'description_missing' ? (
              <p className="notice">
                The source supplies no alternative text for this illustration. Its content has not
                been interpreted automatically; consult the nearby caption and passage, or ask for a
                visual inspection.
              </p>
            ) : (
              <section aria-labelledby="description-heading">
                <h2 id="description-heading">Description supplied by the source</h2>
                {array(illustration.alt_texts).map((value, i) => (
                  <p key={i}>{text(value)}</p>
                ))}
              </section>
            )}
            <figure className="source-illustration">
              <img
                src={`/image/${encode(illustration.file_id)}?member=${encode(illustration.member)}`}
                alt={text(illustration.alt)}
                decoding="async"
              />
              {array(illustration.captions).length > 0 && (
                <figcaption>
                  {array(illustration.captions).map((value, i) => (
                    <p key={i}>{text(value)}</p>
                  ))}
                </figcaption>
              )}
            </figure>
            <details className="source-copy">
              <summary>Source location</summary>
              <p className="source-path">{text(illustration.source_path)}</p>
              <p className="source-path">Package image: {text(illustration.member)}</p>
              <p className="hint">
                This image is read directly from the local book. It has not been downloaded again or
                altered. The reading room displays PNG, JPEG, GIF, and WebP images up to 20 MiB;
                other source formats remain available in the original copy.
              </p>
            </details>
          </>
        );
      }}
    </Resource>
  );
}
