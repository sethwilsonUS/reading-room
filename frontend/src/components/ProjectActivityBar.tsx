import { useEffect, useId, useRef, useState, type FormEvent } from 'react';
import { Link, useLocation } from 'react-router-dom';
import { useQueryClient } from '@tanstack/react-query';
import { apiWorkRecordActivity, type Fields } from '../api';
import { encode, text, type DataRecord } from './SourceBlocks';

const ACTIVE_PROJECT_KEY = 'reading-room:active-project';

function readStoredProject(): string {
  try {
    return sessionStorage.getItem(ACTIVE_PROJECT_KEY) ?? '';
  } catch {
    return '';
  }
}

function writeStoredProject(projectId: string) {
  try {
    if (projectId) sessionStorage.setItem(ACTIVE_PROJECT_KEY, projectId);
    else sessionStorage.removeItem(ACTIVE_PROJECT_KEY);
  } catch {
    /* Active project selection still works in memory when storage is unavailable. */
  }
}

export function projectOptionLabel(
  project: DataRecord,
  options?: { includeWorkRecordState?: boolean },
): string {
  const parentType = text(project.parent_type);
  const parentTitle = text(project.parent_title);
  const parentTerm = text(project.parent_term);
  const context =
    parentType === 'course'
      ? `Course: ${parentTitle}${parentTerm ? ` (${parentTerm})` : ''}`
      : parentType === 'series'
        ? `Series: ${parentTitle}`
        : 'Standalone project';
  if (options?.includeWorkRecordState === false) {
    return `${text(project.title)} — ${context}`;
  }
  const recordState = project.work_record_enabled === true ? 'Work record on' : 'Work record off';
  return `${text(project.title)} — ${context} · ${recordState}`;
}

/**
 * Manage active project context across reading, selection, citation, and review pages.
 *
 * Strictly validates URL `?project_id=` and sessionStorage values against the server-supplied
 * active `projects` list once loaded. When `degraded` is true because the projects store could
 * not be loaded (`projects_error`), keeps any stored/URL project ID distinct in
 * `unresolvedProjectId` (never claiming it is validated) while preserving it visibly in
 * `activeProjectId` so forms do not silently submit unlinked saves until the user explicitly
 * clears the selection.
 */
export function useActiveProject(projects: DataRecord[], ready = true, degraded = false) {
  const location = useLocation();
  const validIds = new Set(projects.map((p) => text(p.id)).filter(Boolean));
  const projectsKey = projects.map((p) => text(p.id)).join('\0');
  const urlParam = new URLSearchParams(location.search).get('project_id')?.trim() ?? '';

  const [selectedId, setSelectedId] = useState<string>(() => {
    if (urlParam && (!ready || validIds.has(urlParam))) return urlParam;
    return readStoredProject().trim();
  });

  // Track the most recently confirmed valid project ID in this view so a transient
  // projects-store load error keeps validated selections distinct from unverified stored ones.
  const validatedIdRef = useRef<string>(
    ready && selectedId && validIds.has(selectedId) ? selectedId : '',
  );
  if (ready && selectedId && validIds.has(selectedId)) {
    validatedIdRef.current = selectedId;
  } else if (ready && !selectedId) {
    validatedIdRef.current = '';
  }

  // Persist initial or later valid URL ?project_id= transitions to sessionStorage once the
  // server's active project list is ready, without masking subsequent explicit user choices or
  // letting an invalid URL param wipe a valid stored project.
  const lastSyncedUrlParamRef = useRef<string>('');
  const lastPreReadyUrlParamRef = useRef<string>(urlParam);

  useEffect(() => {
    if (!ready) {
      if (urlParam && urlParam !== lastPreReadyUrlParamRef.current) {
        lastPreReadyUrlParamRef.current = urlParam;
        setSelectedId(urlParam);
      } else if (!urlParam) {
        lastPreReadyUrlParamRef.current = '';
      }
      return;
    }

    if (!urlParam) {
      lastSyncedUrlParamRef.current = '';
      lastPreReadyUrlParamRef.current = '';
    } else if (urlParam !== lastSyncedUrlParamRef.current) {
      lastSyncedUrlParamRef.current = urlParam;
      lastPreReadyUrlParamRef.current = urlParam;
      if (validIds.has(urlParam)) {
        validatedIdRef.current = urlParam;
        setSelectedId(urlParam);
        writeStoredProject(urlParam);
        return;
      }
      const stored = readStoredProject().trim();
      if (stored && validIds.has(stored)) {
        validatedIdRef.current = stored;
        setSelectedId(stored);
      } else {
        validatedIdRef.current = '';
        setSelectedId('');
        if (stored) writeStoredProject('');
      }
      return;
    }

    if (selectedId && !validIds.has(selectedId)) {
      const stored = readStoredProject().trim();
      if (stored && validIds.has(stored)) {
        validatedIdRef.current = stored;
        setSelectedId(stored);
      } else {
        validatedIdRef.current = '';
        setSelectedId('');
        if (stored) writeStoredProject('');
      }
    } else {
      const stored = readStoredProject().trim();
      if (stored && !validIds.has(stored)) {
        writeStoredProject('');
      }
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [urlParam, ready, selectedId, projectsKey]);

  // Keep validated project IDs distinct from unresolved stored/URL IDs on a degraded load.
  const validatedProjectId = ready
    ? selectedId && validIds.has(selectedId)
      ? selectedId
      : ''
    : selectedId && selectedId === validatedIdRef.current
      ? selectedId
      : '';
  const unresolvedProjectId =
    !ready && degraded && selectedId && selectedId !== validatedIdRef.current ? selectedId : '';
  const activeProjectId = validatedProjectId || unresolvedProjectId;
  const activeProject =
    projects.find((p) => text(p.id) === validatedProjectId && Boolean(validatedProjectId)) ?? null;

  function setActiveProjectId(nextId: string) {
    if (!nextId) {
      validatedIdRef.current = '';
      if (urlParam) {
        lastSyncedUrlParamRef.current = urlParam;
        lastPreReadyUrlParamRef.current = urlParam;
      }
      setSelectedId('');
      writeStoredProject('');
      return;
    }
    if (ready) {
      const cleaned = validIds.has(nextId) ? nextId : '';
      validatedIdRef.current = cleaned;
      setSelectedId(cleaned);
      writeStoredProject(cleaned);
      return;
    }
    if (nextId === validatedIdRef.current || (degraded && nextId === selectedId)) {
      setSelectedId(nextId);
    }
  }

  return {
    activeProjectId,
    validatedProjectId,
    unresolvedProjectId,
    activeProject,
    setActiveProjectId,
  };
}

export function ProjectActivityBar({
  mode,
  scope,
  targetId,
  targetLabel,
  locatorDisplay = '',
  projects,
  projectsError = '',
  showProjectsErrorAlert = true,
  activeProjectId,
  unresolvedProjectId = '',
  onSelectProject,
  locatorFields,
  contextHint,
}: {
  mode: 'read' | 'verify' | 'context';
  scope: 'unit' | 'passage' | 'selection';
  targetId: string;
  targetLabel: string;
  locatorDisplay?: string;
  projects: DataRecord[];
  projectsError?: string;
  showProjectsErrorAlert?: boolean;
  activeProjectId: string;
  unresolvedProjectId?: string;
  onSelectProject: (projectId: string) => void;
  locatorFields?: {
    segmentId?: string;
    locatorType?: string;
    locatorValue?: string;
    locatorVerified?: boolean;
    locatorEvidence?: string;
  };
  contextHint?: string;
}) {
  const client = useQueryClient();
  const location = useLocation();
  const baseId = useId();
  const selectId = `${baseId}-active-project`;
  const noteId = `${baseId}-activity-note`;
  const headingId = `${baseId}-activity-heading`;
  const helpId = `${baseId}-activity-help`;
  const errorHelpId = `${baseId}-projects-error`;

  const mountedRef = useRef(false);
  const busyRef = useRef(false);
  const requestIdRef = useRef(0);
  const abortRef = useRef<AbortController | null>(null);

  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState('');
  const [statusMessage, setStatusMessage] = useState('');
  const [errorMessage, setErrorMessage] = useState('');
  const [recordedProjectId, setRecordedProjectId] = useState('');
  const [preservedLabel, setPreservedLabel] = useState('');

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      abortRef.current?.abort();
      abortRef.current = null;
    };
  }, []);

  // Scope runtime status and cancel any in-flight request when target, project, mode, segment, locator, or navigation changes.
  const segmentId = locatorFields?.segmentId ?? '';
  const locatorKey = [
    locatorFields?.locatorType ?? '',
    locatorFields?.locatorValue ?? '',
    locatorFields?.locatorVerified === true ? '1' : '0',
    locatorFields?.locatorEvidence ?? '',
  ].join('\0');
  useEffect(() => {
    abortRef.current?.abort();
    abortRef.current = null;
    requestIdRef.current += 1;
    busyRef.current = false;
    setBusy(false);
    setStatusMessage('');
    setErrorMessage('');
    setRecordedProjectId('');
  }, [
    targetId,
    activeProjectId,
    scope,
    mode,
    segmentId,
    locatorKey,
    location.key,
    location.pathname,
    location.search,
    location.hash,
  ]);

  useEffect(() => {
    setNote('');
  }, [targetId, scope, segmentId]);

  const hasProjectsError = Boolean(projectsError);
  const activeProject =
    projects.find((p) => text(p.id) === activeProjectId && Boolean(activeProjectId)) ?? null;
  const workRecordEnabled = !hasProjectsError && activeProject?.work_record_enabled === true;

  useEffect(() => {
    if (activeProject) {
      setPreservedLabel(projectOptionLabel(activeProject));
    } else if (!activeProjectId) {
      setPreservedLabel('');
    }
  }, [activeProject, activeProjectId]);

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busyRef.current || !activeProjectId || !workRecordEnabled) return;
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    busyRef.current = true;
    setBusy(true);
    setStatusMessage('');
    setErrorMessage('');
    const reqId = ++requestIdRef.current;
    const submittedNote = note;

    const endpoint =
      mode === 'read'
        ? `/api/projects/${encode(activeProjectId)}/work-record/mark-read`
        : `/api/projects/${encode(activeProjectId)}/work-record/verify-quotation`;

    const fields: Fields = {
      scope,
      target_id: targetId,
      note: submittedNote.trim(),
    };
    if (mode === 'verify' && locatorFields?.segmentId?.trim()) {
      fields.segment_id = locatorFields.segmentId.trim();
    }
    if (
      mode === 'verify' &&
      locatorFields?.locatorVerified === true &&
      locatorFields?.locatorValue?.trim()
    ) {
      fields.locator_type = locatorFields.locatorType || 'page';
      fields.locator_value = locatorFields.locatorValue.trim();
      fields.locator_verified = 'yes';
      fields.locator_evidence = locatorFields.locatorEvidence?.trim() || '';
    }

    try {
      const result = await apiWorkRecordActivity(endpoint, fields, controller.signal);
      if (!mountedRef.current || requestIdRef.current !== reqId || controller.signal.aborted) {
        return;
      }
      setStatusMessage(result.message);
      if (result.recorded) {
        setNote((current) => (current === submittedNote ? '' : current));
        setRecordedProjectId(result.project_id);
        void client.invalidateQueries({ queryKey: ['page'], refetchType: 'none' });
      }
    } catch (caught) {
      if (
        controller.signal.aborted ||
        (caught instanceof DOMException && caught.name === 'AbortError') ||
        (caught instanceof Error && caught.name === 'AbortError')
      ) {
        return;
      }
      if (!mountedRef.current || requestIdRef.current !== reqId) return;
      setErrorMessage(
        caught instanceof Error
          ? caught.message
          : 'Could not update the Project work record. Your note is still here; please try again.',
      );
    } finally {
      if (abortRef.current === controller) {
        abortRef.current = null;
      }
      if (requestIdRef.current === reqId) {
        busyRef.current = false;
        if (mountedRef.current) setBusy(false);
      }
    }
  }

  const readButtonLabel =
    scope === 'unit' ? 'Mark this reading unit as read' : 'Mark this passage as read';
  const verifyButtonLabel =
    scope === 'selection'
      ? 'Record quotation verification'
      : scope === 'unit'
        ? 'Record reading-unit citation verification'
        : 'Record passage citation verification';

  const scopeBadge =
    scope === 'unit'
      ? `Reading unit: “${targetLabel}”`
      : scope === 'selection'
        ? `Exact selection in “${targetLabel}”`
        : `Passage: “${targetLabel}”`;

  return (
    <section className="project-activity-bar" aria-labelledby={headingId}>
      <div className="project-activity-header">
        <h2 id={headingId}>Work-record context</h2>
        {activeProject ? (
          <span className="status-badge">
            {workRecordEnabled ? 'Work record on' : 'Work record off'}
          </span>
        ) : null}
      </div>

      <div className="project-activity-picker">
        <label htmlFor={selectId}>Active project</label>
        <select
          id={selectId}
          value={activeProjectId}
          aria-describedby={hasProjectsError ? `${errorHelpId} ${helpId}` : helpId}
          onChange={(event) => onSelectProject(event.target.value)}
        >
          <option value="">No active project (do not record to a work record)</option>
          {activeProjectId && !activeProject && (
            <option value={activeProjectId}>
              {activeProjectId === unresolvedProjectId
                ? `${activeProjectId} (unverified saved selection — project choices unavailable)`
                : `${preservedLabel || activeProjectId}${
                    hasProjectsError
                      ? ' (selection preserved — project choices unavailable)'
                      : ' (previously selected)'
                  }`}
            </option>
          )}
          {projects.map((project) => (
            <option key={text(project.id)} value={text(project.id)}>
              {projectOptionLabel(project)}
            </option>
          ))}
        </select>
        {hasProjectsError && (
          <p
            id={errorHelpId}
            className="notice error"
            role={showProjectsErrorAlert ? 'alert' : undefined}
          >
            {projectsError}
          </p>
        )}
        <p id={helpId} className="hint">
          {hasProjectsError ? (
            <>
              Project choices could not be loaded from the private projects store. Work-record
              recording actions are unavailable until{' '}
              <Link to="/projects">Courses &amp; projects</Link> can be loaded.
            </>
          ) : projects.length > 0 ? (
            mode === 'read' ? (
              <>
                Opening or viewing a page never records reading automatically. Select a project to
                explicitly mark this {scope === 'unit' ? 'reading unit' : 'passage'} as read or
                capture selections and notes in its work record.
              </>
            ) : mode === 'verify' ? (
              <>
                Viewing a citation draft never records a verification automatically. Select a
                project to record your explicit quotation or citation verification.
              </>
            ) : (
              <>
                {contextHint ||
                  'Selections and notes linked to a project with its work record enabled are captured under the author’s own work.'}
              </>
            )
          ) : (
            <>
              No active projects yet.{' '}
              <Link to="/projects">Create a course, series, or project</Link> to keep a Project work
              record.
            </>
          )}
        </p>
      </div>

      {activeProject && !workRecordEnabled && (
        <p className="hint project-activity-off-note">
          Project work record is off for “{text(activeProject.title)}”. No reading or library
          activity will be recorded for this project.{' '}
          <Link to={`/projects/${encode(activeProject.id)}`}>Open project settings</Link>.
        </p>
      )}

      {activeProject && workRecordEnabled && mode !== 'context' && (
        <form className="project-activity-form" onSubmit={(event) => void handleSubmit(event)}>
          <p className="project-activity-scope">
            <strong>Exact scope:</strong> {scopeBadge}
            {locatorDisplay ? ` · ${locatorDisplay}` : ''}
            {mode === 'read' ? ' (this item only — never the whole book).' : '.'}
          </p>
          <div className="project-activity-row">
            <div className="project-activity-note-field">
              <label htmlFor={noteId}>
                {mode === 'read' ? 'Reading note (optional)' : 'Verification note (optional)'}
              </label>
              <input
                id={noteId}
                type="text"
                value={note}
                maxLength={4000}
                onChange={(event) => setNote(event.target.value)}
                placeholder={
                  mode === 'read'
                    ? 'e.g., Read closely for seminar outline'
                    : 'e.g., Checked wording and page number against source'
                }
              />
            </div>
            <button type="submit" aria-disabled={busy}>
              {busy ? 'Recording…' : mode === 'read' ? readButtonLabel : verifyButtonLabel}
            </button>
          </div>
        </form>
      )}

      <div className="live-regions">
        <div className="live-region" role="status" aria-live="polite" aria-atomic="true">
          {statusMessage ? (
            <p className="notice">
              {statusMessage}{' '}
              {recordedProjectId ? (
                <Link to={`/projects/${encode(recordedProjectId)}`}>View Project work record</Link>
              ) : null}
            </p>
          ) : null}
        </div>
        <div className="live-region" role="alert" aria-live="assertive" aria-atomic="true">
          {errorMessage ? <p className="notice review-error">{errorMessage}</p> : null}
        </div>
      </div>
    </section>
  );
}

export function OptionalProjectPicker({
  id,
  projects,
  projectsError = '',
  activeProjectId,
  unresolvedProjectId = '',
  onSelectProject,
  wrapperClassName,
}: {
  id: string;
  projects: DataRecord[];
  projectsError?: string;
  activeProjectId: string;
  unresolvedProjectId?: string;
  onSelectProject: (projectId: string) => void;
  wrapperClassName?: string;
}) {
  const [preservedLabel, setPreservedLabel] = useState('');
  const matched =
    projects.find((project) => text(project.id) === activeProjectId && Boolean(activeProjectId)) ??
    null;

  useEffect(() => {
    if (matched) {
      setPreservedLabel(projectOptionLabel(matched));
    } else if (!activeProjectId) {
      setPreservedLabel('');
    }
  }, [matched, activeProjectId]);

  const hasProjectsError = Boolean(projectsError);
  const showSelect = projects.length > 0 || Boolean(activeProjectId) || hasProjectsError;
  if (!showSelect) return null;

  const errorId = `${id}-error`;
  const unresolvedHelpId = `${id}-unresolved`;
  const selectedInList = Boolean(matched);
  const isUnresolved =
    Boolean(activeProjectId) && !selectedInList && activeProjectId === unresolvedProjectId;
  const describedBy =
    [hasProjectsError ? errorId : '', isUnresolved ? unresolvedHelpId : '']
      .filter(Boolean)
      .join(' ') || undefined;
  const content = (
    <>
      <label htmlFor={id}>
        Project <span className="optional">(optional — record in work record)</span>
      </label>
      <select
        id={id}
        name="project_id"
        value={activeProjectId}
        onChange={(event) => onSelectProject(event.target.value)}
        aria-describedby={describedBy}
      >
        <option value="">No project selected</option>
        {Boolean(activeProjectId) && !selectedInList && (
          <option value={activeProjectId}>
            {isUnresolved
              ? `${activeProjectId} (unverified saved selection — project choices unavailable)`
              : `${preservedLabel || activeProjectId}${
                  hasProjectsError
                    ? ' (selection preserved — project choices unavailable)'
                    : ' (previously selected)'
                }`}
          </option>
        )}
        {projects.map((project) => (
          <option key={text(project.id)} value={text(project.id)}>
            {projectOptionLabel(project)}
          </option>
        ))}
      </select>
      {hasProjectsError && (
        <p id={errorId} className="notice error" role="alert">
          {projectsError}
        </p>
      )}
      {isUnresolved && (
        <p id={unresolvedHelpId} className="hint">
          Your saved project selection could not be verified while project choices are unavailable.
          Keep it selected to preserve that project context, or choose “No project selected” to save
          without linking a project.
        </p>
      )}
    </>
  );

  return wrapperClassName ? <div className={wrapperClassName}>{content}</div> : content;
}
