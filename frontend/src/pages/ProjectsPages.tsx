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
import {
  CourseChatsLinkPromptDialog,
  type CourseChatLinkCandidateItem,
} from '../components/ChatLinkDialogs';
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
  return 'Standalone project';
}

type ActivityRuleKey =
  'brainstorming_and_qa' | 'outlining' | 'draft_feedback' | 'writing_paper_text';

type ActivityRuleMap = Record<ActivityRuleKey, boolean>;
type ActivitySourceMap = Record<ActivityRuleKey, string>;

const ACTIVITY_RULE_DEFS: readonly {
  readonly key: ActivityRuleKey;
  readonly label: string;
  readonly description: string;
}[] = [
  {
    key: 'brainstorming_and_qa',
    label: 'Brainstorming and Q&A',
    description: 'Talking through ideas, questions, and concepts without drafting paper prose.',
  },
  {
    key: 'outlining',
    label: 'Outlining',
    description: 'Creating or structuring an outline or section plan for your paper.',
  },
  {
    key: 'draft_feedback',
    label: 'Feedback on your draft',
    description:
      'Giving feedback on text you wrote; does not weaken forbid_proofreading, which remains enforced in code.',
  },
  {
    key: 'writing_paper_text',
    label: 'Writing text for your paper',
    description: 'Drafting, rewriting, or generating prose intended to go into your paper.',
  },
];

const ACTIVITY_RULE_ENFORCEMENT_LABEL = 'Instruction the assistant follows';
const TOOL_RULE_ENFORCEMENT_LABEL = 'Enforced in code';
const DEFAULT_CITATION_STYLE = 'chicago_18';
const CITATION_STYLE_LABELS: Record<string, string> = {
  chicago_18: 'Chicago 18 notes-bibliography',
};
const CITATION_STYLE_PLANNED_NOTE =
  'Only Chicago 18 notes-bibliography is available in this release; more citation styles are planned.';

function defaultCourseActivityRules(): ActivityRuleMap {
  return {
    brainstorming_and_qa: true,
    outlining: false,
    draft_feedback: true,
    writing_paper_text: false,
  };
}

function defaultProjectActivityRules(): ActivityRuleMap {
  return {
    brainstorming_and_qa: true,
    outlining: true,
    draft_feedback: true,
    writing_paper_text: true,
  };
}

function readActivityRuleMap(raw: unknown, fallback: ActivityRuleMap): ActivityRuleMap {
  const rec = object(raw);
  return {
    brainstorming_and_qa:
      typeof rec.brainstorming_and_qa === 'boolean'
        ? rec.brainstorming_and_qa
        : fallback.brainstorming_and_qa,
    outlining: typeof rec.outlining === 'boolean' ? rec.outlining : fallback.outlining,
    draft_feedback:
      typeof rec.draft_feedback === 'boolean' ? rec.draft_feedback : fallback.draft_feedback,
    writing_paper_text:
      typeof rec.writing_paper_text === 'boolean'
        ? rec.writing_paper_text
        : fallback.writing_paper_text,
  };
}

function readActivitySourceMap(raw: unknown, fallbackSource: string): ActivitySourceMap {
  const rec = object(raw);
  return {
    brainstorming_and_qa: text(rec.brainstorming_and_qa, fallbackSource),
    outlining: text(rec.outlining, fallbackSource),
    draft_feedback: text(rec.draft_feedback, fallbackSource),
    writing_paper_text: text(rec.writing_paper_text, fallbackSource),
  };
}

function activityRulesSignature(rules: ActivityRuleMap): string {
  return `${rules.brainstorming_and_qa}:${rules.outlining}:${rules.draft_feedback}:${rules.writing_paper_text}`;
}

function activityRuleFormFields(rules: ActivityRuleMap): Record<string, string> {
  return {
    activity_brainstorming_and_qa: rules.brainstorming_and_qa ? 'allow' : 'disallow',
    activity_outlining: rules.outlining ? 'allow' : 'disallow',
    activity_draft_feedback: rules.draft_feedback ? 'allow' : 'disallow',
    activity_writing_paper_text: rules.writing_paper_text ? 'allow' : 'disallow',
  };
}

function changedActivityRuleFormFields(
  draft: ActivityRuleMap,
  saved: ActivityRuleMap,
): Record<string, string> {
  const out: Record<string, string> = {};
  for (const def of ACTIVITY_RULE_DEFS) {
    if (draft[def.key] !== saved[def.key]) {
      out[`activity_${def.key}`] = draft[def.key] ? 'allow' : 'disallow';
    }
  }
  return out;
}

function policyLevelLabel(source: string): string {
  if (source === 'course') return 'Course';
  if (source === 'project') return 'Project';
  if (source === 'course_and_project') return 'Course & Project';
  if (source === 'overridden') return 'Author override';
  return humanize(source || 'project');
}

function citationStyleDisplay(styleId: string, explicitLabel?: string): string {
  if (explicitLabel) return explicitLabel;
  return CITATION_STYLE_LABELS[styleId] ?? CITATION_STYLE_LABELS[DEFAULT_CITATION_STYLE];
}

function ActivityRulesFieldset({
  idPrefix,
  legend,
  mode,
  draftRules,
  onChangeRule,
  courseRules,
  effectiveRules,
  effectiveSources,
  blockedByForbidAllAi = false,
  forbidAllAiSource = '',
  forbidProofreadingActive = false,
  forbidProofreadingSource = '',
}: {
  idPrefix: string;
  legend: string;
  mode: 'course' | 'standalone' | 'course_project';
  draftRules: ActivityRuleMap;
  onChangeRule: (key: ActivityRuleKey, allowed: boolean) => void;
  courseRules?: ActivityRuleMap;
  effectiveRules?: ActivityRuleMap;
  effectiveSources?: ActivitySourceMap;
  blockedByForbidAllAi?: boolean;
  forbidAllAiSource?: string;
  forbidProofreadingActive?: boolean;
  forbidProofreadingSource?: string;
}) {
  const defaultSource = mode === 'standalone' ? 'project' : 'course';
  return (
    <fieldset className="policy-activity-fieldset">
      <legend>{legend}</legend>
      <p className="hint policy-activity-intro">
        Each activity rule is an <strong>instruction the assistant follows</strong>, unlike tool
        rules enforced in code. These rules apply in course chats and project chats now; external
        agent hosts receive them through <code>agent context</code> as instructions only.
      </p>
      {blockedByForbidAllAi && (
        <p className="notice policy-hard-block-note">
          <strong>All AI disabled in code:</strong> <code>forbid_all_ai</code> is active (set by{' '}
          {policyLevelLabel(forbidAllAiSource)}). All four chat activities are effectively not
          allowed while <code>forbid_all_ai</code> is active; activity rules never weaken it.
        </p>
      )}
      {forbidProofreadingActive && !blockedByForbidAllAi && (
        <p className="hint policy-proofread-note">
          <strong>Proofreading enforced in code:</strong> <code>forbid_proofreading</code> is active
          (set by {policyLevelLabel(forbidProofreadingSource)}). Allowing “Feedback on your draft”
          does not weaken <code>forbid_proofreading</code>.
        </p>
      )}
      <div className="policy-rules-grid">
        {ACTIVITY_RULE_DEFS.map((rule) => {
          const courseAllowed = courseRules ? courseRules[rule.key] : true;
          const draftAllowed = draftRules[rule.key];
          const shownEffective = effectiveRules ? effectiveRules[rule.key] : draftAllowed;
          const shownSource = effectiveSources ? effectiveSources[rule.key] : defaultSource;
          const descId = `${idPrefix}-${rule.key}-desc`;
          const metaId = `${idPrefix}-${rule.key}-meta`;
          const courseLockNoteId = `${idPrefix}-${rule.key}-lock-note`;
          const courseDisallowed = mode === 'course_project' && !courseAllowed;
          const radioDescribedBy = courseDisallowed
            ? `${metaId} ${descId} ${courseLockNoteId}`
            : `${metaId} ${descId}`;

          return (
            <fieldset key={rule.key} className="policy-rule-card">
              <legend className="policy-rule-legend">{rule.label}</legend>
              <div id={metaId} className="policy-rule-badges">
                <span
                  className={`policy-badge ${shownEffective ? 'policy-badge-allowed' : 'policy-badge-disallowed'}`}
                >
                  {mode === 'course' && !blockedByForbidAllAi
                    ? shownEffective
                      ? 'Allowed'
                      : 'Not allowed'
                    : shownEffective
                      ? 'Effective: Allowed'
                      : 'Effective: Not allowed'}
                </span>
                <span className="policy-badge policy-badge-source">
                  Set by: {policyLevelLabel(shownSource)}
                </span>
                <span className="policy-badge policy-badge-enforcement">
                  {ACTIVITY_RULE_ENFORCEMENT_LABEL}
                </span>
              </div>
              <p id={descId} className="hint policy-rule-desc">
                {rule.description}
              </p>
              {courseDisallowed && (
                <p id={courseLockNoteId} className="hint policy-course-lock-note">
                  {shownSource === 'overridden' && !blockedByForbidAllAi
                    ? 'Disallowed by Course policy, currently allowed by an active author override. Neither project choice below broadens a Course rule without a recorded override.'
                    : 'Disallowed by Course policy. Project policy can narrow a Course rule, never broaden it; neither choice below broadens this rule without a recorded author override above.'}
                </p>
              )}
              <div className="policy-radio-group">
                <label className="eval-radio-label policy-radio-label">
                  <input
                    type="radio"
                    name={`${idPrefix}-activity-${rule.key}`}
                    value="allow"
                    checked={draftAllowed === true}
                    aria-describedby={radioDescribedBy}
                    onChange={() => onChangeRule(rule.key, true)}
                  />
                  <span>
                    {mode === 'course_project'
                      ? courseDisallowed
                        ? 'Follow Course (Not allowed)'
                        : 'Follow Course (Allowed)'
                      : 'Allowed'}
                  </span>
                </label>
                <label className="eval-radio-label policy-radio-label">
                  <input
                    type="radio"
                    name={`${idPrefix}-activity-${rule.key}`}
                    value="disallow"
                    checked={draftAllowed === false}
                    aria-describedby={radioDescribedBy}
                    onChange={() => onChangeRule(rule.key, false)}
                  />
                  <span>
                    {mode === 'course_project' ? 'Not allowed in this project' : 'Not allowed'}
                  </span>
                </label>
              </div>
            </fieldset>
          );
        })}
      </div>
    </fieldset>
  );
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
  entityKind: 'course' | 'project';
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
  const [showNewProject, setShowNewProject] = useState(false);

  const [courseTerm, setCourseTerm] = useState('');
  const [courseTitle, setCourseTitle] = useState('');
  const [coursePolicy, setCoursePolicy] = useState('');
  const [courseCitationStyle, setCourseCitationStyle] = useState(DEFAULT_CITATION_STYLE);
  const [courseActivityRules, setCourseActivityRules] = useState<ActivityRuleMap>(
    defaultCourseActivityRules,
  );
  const [courseRetainUntil, setCourseRetainUntil] = useState('');

  const [projectTitle, setProjectTitle] = useState('');
  const [projectParent, setProjectParent] = useState('standalone');
  const [projectDescription, setProjectDescription] = useState('');
  const [projectPolicy, setProjectPolicy] = useState('');
  const [projectCitationStyle, setProjectCitationStyle] = useState(DEFAULT_CITATION_STYLE);
  const [projectWorkRecord, setProjectWorkRecord] = useState<'default' | 'true' | 'false'>(
    'default',
  );
  const [projectRetainUntil, setProjectRetainUntil] = useState('');
  const [promptAnnouncement, setPromptAnnouncement] = useState('');
  const [indexLinkDialogOpen, setIndexLinkDialogOpen] = useState(false);

  const coursesHeadingRef = useRef<HTMLHeadingElement>(null);
  const projectsHeadingRef = useRef<HTMLHeadingElement>(null);
  const indexCreateProjectSubmitRef = useRef<HTMLButtonElement>(null);
  const indexLinkPromptTriggerRef = useRef<HTMLButtonElement>(null);
  const indexLinkReturnFocusRef = useRef<HTMLElement | null>(null);
  const promptFrameRef = useRef<number | null>(null);
  const promptMountedRef = useRef(false);
  const courseDraftRef = useRef({
    term: '',
    title: '',
    policy: '',
    citationStyle: DEFAULT_CITATION_STYLE,
    activityKey: activityRulesSignature(defaultCourseActivityRules()),
    retainUntil: '',
  });
  const projectDraftRef = useRef<{
    title: string;
    parent: string;
    description: string;
    policy: string;
    citationStyle: string;
    workRecord: 'default' | 'true' | 'false';
    retainUntil: string;
  }>({
    title: '',
    parent: 'standalone',
    description: '',
    policy: '',
    citationStyle: DEFAULT_CITATION_STYLE,
    workRecord: 'default',
    retainUntil: '',
  });

  useEffect(() => {
    promptMountedRef.current = true;
    return () => {
      promptMountedRef.current = false;
      if (promptFrameRef.current !== null) {
        cancelAnimationFrame(promptFrameRef.current);
        promptFrameRef.current = null;
      }
    };
  }, []);

  function announcePrompt(message: string) {
    if (promptFrameRef.current !== null) {
      cancelAnimationFrame(promptFrameRef.current);
      promptFrameRef.current = null;
    }
    setPromptAnnouncement('');
    if (!message) return;
    promptFrameRef.current = requestAnimationFrame(() => {
      promptFrameRef.current = null;
      if (promptMountedRef.current) setPromptAnnouncement(message);
    });
  }

  if (!s.page) {
    return <ProjectsLoading query={s.query} status={s.statusMessage} error={s.errorMessage} />;
  }

  const courses = records(s.data.courses);
  const projects = records(s.data.projects);
  const activeCourses = records(s.data.active_courses);
  const courseChatsByCourseMap = object(s.data.course_chats_by_course);
  const showArchived = s.data.show_archived === true;
  const validParents = new Set<string>([
    'standalone',
    ...activeCourses.map((course) => `course:${text(course.id)}`),
  ]);
  const effectiveProjectParent = validParents.has(projectParent) ? projectParent : 'standalone';
  const isCourseProject = effectiveProjectParent.startsWith('course:');
  const selectedCourseIdForProject = isCourseProject
    ? effectiveProjectParent.slice('course:'.length)
    : '';
  const selectedCourseForProject = selectedCourseIdForProject
    ? activeCourses.find((c) => text(c.id) === selectedCourseIdForProject)
    : undefined;
  const selectedCourseChatCandidates: CourseChatLinkCandidateItem[] = selectedCourseIdForProject
    ? records(courseChatsByCourseMap[selectedCourseIdForProject]).map((chat) => ({
        id: text(chat.id),
        title: text(chat.title),
        turn_count: number(chat.turn_count),
        level_label: text(chat.level_label),
        updated_at: text(chat.updated_at),
      }))
    : [];
  const keepWorkRecord =
    projectWorkRecord === 'true' ? true : projectWorkRecord === 'false' ? false : isCourseProject;
  const effectiveWorkRecordField: 'default' | 'true' | 'false' = isCourseProject
    ? keepWorkRecord
      ? 'default'
      : 'false'
    : keepWorkRecord
      ? 'true'
      : 'default';
  courseDraftRef.current = {
    term: courseTerm,
    title: courseTitle,
    policy: coursePolicy,
    citationStyle: courseCitationStyle,
    activityKey: activityRulesSignature(courseActivityRules),
    retainUntil: courseRetainUntil,
  };
  projectDraftRef.current = {
    title: projectTitle,
    parent: effectiveProjectParent,
    description: projectDescription,
    policy: projectPolicy,
    citationStyle: projectCitationStyle,
    workRecord: effectiveWorkRecordField,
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
        <h1>Courses and projects.</h1>
        <p className="lede">
          Group term-bound classes and individual pieces of work under stable identities. Records
          stay in your library’s private state.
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
              const submittedCitationStyle = courseCitationStyle;
              const submittedActivityRules = { ...courseActivityRules };
              const submittedActivityKey = activityRulesSignature(submittedActivityRules);
              const submittedRetainUntil = courseRetainUntil;
              void s.runAction(
                '/courses',
                {
                  term: submittedTerm,
                  title: submittedTitle,
                  syllabus_ai_statement: submittedPolicy,
                  citation_style: submittedCitationStyle,
                  ...activityRuleFormFields(submittedActivityRules),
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
                      current.citationStyle === submittedCitationStyle &&
                      current.activityKey === submittedActivityKey &&
                      current.retainUntil === submittedRetainUntil;
                    setCourseTerm((prev) => (prev === submittedTerm ? '' : prev));
                    setCourseTitle((prev) => (prev === submittedTitle ? '' : prev));
                    setCoursePolicy((prev) => (prev === submittedPolicy ? '' : prev));
                    setCourseCitationStyle((prev) =>
                      prev === submittedCitationStyle ? DEFAULT_CITATION_STYLE : prev,
                    );
                    setCourseActivityRules((prev) =>
                      activityRulesSignature(prev) === submittedActivityKey
                        ? defaultCourseActivityRules()
                        : prev,
                    );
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
            <label htmlFor="new-course-citation-style">Required citation style</label>
            <select
              id="new-course-citation-style"
              name="citation_style"
              value={courseCitationStyle}
              onChange={(event) => setCourseCitationStyle(event.target.value)}
              aria-describedby="new-course-citation-style-help"
            >
              <option value={DEFAULT_CITATION_STYLE}>
                {citationStyleDisplay(DEFAULT_CITATION_STYLE)}
              </option>
            </select>
            <p id="new-course-citation-style-help" className="hint">
              Projects in this Course inherit this citation style. {CITATION_STYLE_PLANNED_NOTE}
            </p>
            <label htmlFor="new-course-policy">
              Syllabus AI statement <span className="optional">(optional)</span>
            </label>
            <textarea
              id="new-course-policy"
              name="syllabus_ai_statement"
              rows={4}
              maxLength={16000}
              value={coursePolicy}
              onChange={(event) => setCoursePolicy(event.target.value)}
              aria-describedby="new-course-policy-help"
            />
            <p id="new-course-policy-help" className="hint">
              Paste the syllabus’s AI policy wording for this Course. You can add required and
              recommended readings after creating the Course.
            </p>
            <ActivityRulesFieldset
              idPrefix="new-course"
              legend="Chat-activity rules"
              mode="course"
              draftRules={courseActivityRules}
              effectiveRules={courseActivityRules}
              onChangeRule={(key, allowed) =>
                setCourseActivityRules((prev) => ({ ...prev, [key]: allowed }))
              }
            />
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
                      {citationStyleDisplay(
                        text(course.citation_style, DEFAULT_CITATION_STYLE),
                        text(course.citation_style_label),
                      )}{' '}
                      ·{' '}
                      {text(course.syllabus_ai_statement) || text(course.ai_policy)
                        ? 'Syllabus AI statement recorded'
                        : 'No syllabus AI statement'}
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

      <section className="projects-section" aria-labelledby="projects-heading">
        <div className="projects-section-header">
          <div>
            <h2 id="projects-heading" tabIndex={-1} ref={projectsHeadingRef}>
              Projects
            </h2>
            <p className="hint">
              Individual pieces of work, either inside a Course or standing alone.
            </p>
          </div>
          <button
            type="button"
            className="secondary"
            aria-expanded={showNewProject}
            aria-controls="new-project-panel"
            onClick={() => {
              setShowNewProject((open) => {
                if (open) announcePrompt('');
                return !open;
              });
            }}
          >
            {showNewProject ? 'Close new project form' : 'Create a project'}
          </button>
        </div>

        <div id="new-project-panel" hidden={!showNewProject} className="projects-create-panel">
          <form
            className="editor-form"
            onSubmit={(event) => {
              event.preventDefault();
              if (isCourseProject && selectedCourseChatCandidates.length > 0) {
                indexLinkReturnFocusRef.current = indexCreateProjectSubmitRef.current;
                setIndexLinkDialogOpen(true);
                return;
              }
              const submittedTitle = projectTitle;
              const submittedParent = effectiveProjectParent;
              const submittedDescription = projectDescription;
              const submittedPolicy = projectPolicy;
              const submittedCitationStyle = projectCitationStyle;
              const submittedWorkRecord = effectiveWorkRecordField;
              const submittedRawWorkRecord = projectWorkRecord;
              const submittedRetainUntil = projectRetainUntil;
              const projectSubmitFields: Fields = {
                title: submittedTitle,
                parent: submittedParent,
                description: submittedDescription,
                ai_policy: submittedPolicy,
                work_record_enabled: submittedWorkRecord,
                retain_until: submittedRetainUntil,
                show_archived: String(showArchived),
              };
              if (submittedParent === 'standalone') {
                projectSubmitFields.citation_style = submittedCitationStyle;
              }
              void s.runAction('/projects', projectSubmitFields, {
                onSuccess: () => {
                  const current = projectDraftRef.current;
                  const untouched =
                    current.title === submittedTitle &&
                    current.parent === submittedParent &&
                    current.description === submittedDescription &&
                    current.policy === submittedPolicy &&
                    current.citationStyle === submittedCitationStyle &&
                    current.workRecord === submittedWorkRecord &&
                    current.retainUntil === submittedRetainUntil;
                  setProjectTitle((prev) => (prev === submittedTitle ? '' : prev));
                  setProjectParent((prev) => (prev === submittedParent ? 'standalone' : prev));
                  setProjectDescription((prev) => (prev === submittedDescription ? '' : prev));
                  setProjectPolicy((prev) => (prev === submittedPolicy ? '' : prev));
                  setProjectCitationStyle((prev) =>
                    prev === submittedCitationStyle ? DEFAULT_CITATION_STYLE : prev,
                  );
                  setProjectWorkRecord((prev) =>
                    prev === submittedRawWorkRecord ? 'default' : prev,
                  );
                  setProjectRetainUntil((prev) => (prev === submittedRetainUntil ? '' : prev));
                  announcePrompt('');
                  if (untouched) setShowNewProject(false);
                },
                focusFallback: () => projectsHeadingRef.current,
                focusScope: () => document.getElementById('new-project-panel'),
              });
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
                <label htmlFor="new-project-parent">Course (optional)</label>
                <select
                  id="new-project-parent"
                  name="parent"
                  value={effectiveProjectParent}
                  onChange={(event) => {
                    const nextParent = event.target.value;
                    const wasCourse = effectiveProjectParent.startsWith('course:');
                    const nextIsCourse = nextParent.startsWith('course:');
                    setProjectParent(nextParent);
                    if (wasCourse !== nextIsCourse) {
                      setProjectWorkRecord('default');
                      announcePrompt(
                        nextIsCourse
                          ? 'Course project selected. Work record is on by default.'
                          : 'Standalone project selected. Work record is off by default.',
                      );
                    } else {
                      const effectiveAfter =
                        projectWorkRecord === 'true'
                          ? true
                          : projectWorkRecord === 'false'
                            ? false
                            : nextIsCourse;
                      announcePrompt(
                        nextIsCourse
                          ? effectiveAfter
                            ? 'Course changed. Work record will be kept for this project.'
                            : 'Course changed. Work record will stay off for this project.'
                          : effectiveAfter
                            ? 'Standalone project selected. Work record will be kept for this project.'
                            : 'Standalone project selected. Work record is off by default.',
                      );
                    }
                  }}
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
                </select>
              </div>
            </div>
            <div className="project-work-record-prompt">
              <label className="checkbox-label" htmlFor="new-project-work-record">
                <input
                  id="new-project-work-record"
                  type="checkbox"
                  name="work_record_enabled"
                  checked={keepWorkRecord}
                  aria-describedby="new-project-work-record-help"
                  onChange={(event) => {
                    const checked = event.target.checked;
                    const nextChoice: 'default' | 'true' | 'false' = isCourseProject
                      ? checked
                        ? 'default'
                        : 'false'
                      : checked
                        ? 'true'
                        : 'default';
                    setProjectWorkRecord(nextChoice);
                    announcePrompt(
                      checked
                        ? 'Work record will be kept for this project.'
                        : 'Work record will stay off for this project.',
                    );
                  }}
                />
                <span>Keep a work record for this project?</span>
              </label>
              <p id="new-project-work-record-help" className="hint">
                {isCourseProject
                  ? 'Keeps a dated record of your reading, notes, and AI assistance. On by default for Course projects; you can pause it later.'
                  : 'Keeps a dated record of your reading, notes, and AI assistance. Off by default; you can turn it on or off later.'}
              </p>
              <span className="visually-hidden" aria-live="polite" aria-atomic="true">
                {promptAnnouncement}
              </span>
            </div>
            {isCourseProject ? (
              <p className="hint">
                Course projects inherit the Course’s required citation style, syllabus AI statement,
                and chat-activity rules (defaulting to outlining and writing text not allowed).
              </p>
            ) : (
              <>
                <label htmlFor="new-project-citation-style">Citation style</label>
                <select
                  id="new-project-citation-style"
                  name="citation_style"
                  value={projectCitationStyle}
                  onChange={(event) => setProjectCitationStyle(event.target.value)}
                  aria-describedby="new-project-citation-style-help"
                >
                  <option value={DEFAULT_CITATION_STYLE}>
                    {citationStyleDisplay(DEFAULT_CITATION_STYLE)}
                  </option>
                </select>
                <p id="new-project-citation-style-help" className="hint">
                  Standalone projects choose their own citation style and allow all four
                  chat-activity rules by default. {CITATION_STYLE_PLANNED_NOTE}
                </p>
              </>
            )}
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
            {isCourseProject && selectedCourseChatCandidates.length > 0 && (
              <p className="hint">
                This course has {selectedCourseChatCandidates.length} unlinked course{' '}
                {selectedCourseChatCandidates.length === 1 ? 'chat' : 'chats'}. Choosing Create
                project lets you link whole course chats to the new project.
              </p>
            )}
            <div className="form-actions">
              <button ref={indexCreateProjectSubmitRef} type="submit" aria-disabled={s.busy}>
                {s.busy ? 'Creating…' : 'Create project'}
              </button>
              {isCourseProject && selectedCourseChatCandidates.length > 0 && (
                <button
                  ref={indexLinkPromptTriggerRef}
                  type="button"
                  className="secondary"
                  aria-disabled={s.busy}
                  onClick={() => {
                    if (!projectTitle.trim()) {
                      announcePrompt('Enter a project title before choosing course chats to link.');
                      document.getElementById('new-project-title')?.focus();
                      return;
                    }
                    indexLinkReturnFocusRef.current = indexLinkPromptTriggerRef.current;
                    setIndexLinkDialogOpen(true);
                  }}
                >
                  Choose course chats to link…
                </button>
              )}
            </div>
          </form>
          <CourseChatsLinkPromptDialog
            open={indexLinkDialogOpen}
            courseTitle={text(selectedCourseForProject?.title, 'this course')}
            projectTitle={projectTitle}
            chats={selectedCourseChatCandidates}
            busy={s.busy}
            returnFocusRef={indexLinkReturnFocusRef}
            onClose={() => {
              setIndexLinkDialogOpen(false);
              announcePrompt('Cancelled linking course chats.');
            }}
            onCreateWithLinkedChats={async (chatIds) => {
              const submittedTitle = projectTitle;
              const submittedParent = effectiveProjectParent;
              const submittedDescription = projectDescription;
              const submittedPolicy = projectPolicy;
              const submittedWorkRecord = effectiveWorkRecordField;
              const submittedRawWorkRecord = projectWorkRecord;
              const submittedRetainUntil = projectRetainUntil;
              const fields: Fields = {
                title: submittedTitle,
                parent: submittedParent,
                description: submittedDescription,
                ai_policy: submittedPolicy,
                work_record_enabled: submittedWorkRecord,
                retain_until: submittedRetainUntil,
                show_archived: String(showArchived),
                link_chat_ids: chatIds,
              };
              const res = await s.runAction('/projects', fields, {
                onSuccess: () => {
                  setProjectTitle('');
                  setProjectParent('standalone');
                  setProjectDescription('');
                  setProjectPolicy('');
                  setProjectWorkRecord((prev) =>
                    prev === submittedRawWorkRecord ? 'default' : prev,
                  );
                  setProjectRetainUntil('');
                  setIndexLinkDialogOpen(false);
                  setShowNewProject(false);
                },
                focusFallback: () => projectsHeadingRef.current,
              });
              if (!res) setIndexLinkDialogOpen(false);
            }}
            onCreateWithoutLinking={async () => {
              const fields: Fields = {
                title: projectTitle,
                parent: effectiveProjectParent,
                description: projectDescription,
                ai_policy: projectPolicy,
                work_record_enabled: effectiveWorkRecordField,
                retain_until: projectRetainUntil,
                show_archived: String(showArchived),
              };
              const res = await s.runAction('/projects', fields, {
                onSuccess: () => {
                  setProjectTitle('');
                  setProjectParent('standalone');
                  setProjectDescription('');
                  setProjectPolicy('');
                  setProjectWorkRecord('default');
                  setProjectRetainUntil('');
                  setIndexLinkDialogOpen(false);
                  setShowNewProject(false);
                },
                focusFallback: () => projectsHeadingRef.current,
              });
              if (!res) setIndexLinkDialogOpen(false);
            }}
          />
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
                    {Boolean(text(project.description)) && (
                      <p className="project-card-description">{text(project.description)}</p>
                    )}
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
  courseChats,
  linkedCourseChats,
  courseChatRetention,
  courseChatsUnavailable,
  courseChatsError,
  s,
}: {
  course: JsonObject;
  projects: JsonObject[];
  courseChats: JsonObject[];
  linkedCourseChats: JsonObject[];
  courseChatRetention: JsonObject | null;
  courseChatsUnavailable: boolean;
  courseChatsError: string;
  s: ReturnType<typeof useProjectsPage>;
}) {
  const courseId = text(course.id);
  const archived = course.archived === true;
  const readingList = records(course.reading_list);
  const savedSyllabus = text(course.syllabus_ai_statement) || text(course.ai_policy);
  const savedCitationStyle = text(course.citation_style, DEFAULT_CITATION_STYLE);
  const savedActivityRules = readActivityRuleMap(
    course.ai_activity_rules,
    defaultCourseActivityRules(),
  );
  const courseRestrictions = object(course.ai_policy_restrictions);
  const blockedByForbidAllAi = courseRestrictions.forbid_all_ai === true;
  const forbidProofreadingActive = courseRestrictions.forbid_proofreading === true;
  const savedBrainstorming = savedActivityRules.brainstorming_and_qa;
  const savedOutlining = savedActivityRules.outlining;
  const savedDraftFeedback = savedActivityRules.draft_feedback;
  const savedWritingPaperText = savedActivityRules.writing_paper_text;

  const [term, setTerm] = useState(text(course.term));
  const [title, setTitle] = useState(text(course.title));
  const [aiPolicy, setAiPolicy] = useState(savedSyllabus);
  const [citationStyle, setCitationStyle] = useState(savedCitationStyle);
  const [activityRules, setActivityRules] = useState<ActivityRuleMap>(savedActivityRules);
  const [retainUntil, setRetainUntil] = useState(text(course.retain_until));

  const [newReadingTitle, setNewReadingTitle] = useState('');
  const [newReadingAuthor, setNewReadingAuthor] = useState('');
  const [newReadingEdition, setNewReadingEdition] = useState('');
  const [newReadingIsbn, setNewReadingIsbn] = useState('');
  const [newReadingReq, setNewReadingReq] = useState('required');

  const [newProjectTitle, setNewProjectTitle] = useState('');
  const [newProjectDescription, setNewProjectDescription] = useState('');
  const [courseLinkDialogOpen, setCourseLinkDialogOpen] = useState(false);
  const [courseLinkAnnouncement, setCourseLinkAnnouncement] = useState('');

  const readingHeadingRef = useRef<HTMLHeadingElement>(null);
  const courseProjectSubmitRef = useRef<HTMLButtonElement>(null);
  const courseLinkTriggerRef = useRef<HTMLButtonElement>(null);
  const courseLinkReturnFocusRef = useRef<HTMLElement | null>(null);
  const courseLinkCandidates: CourseChatLinkCandidateItem[] = courseChats.map((chat) => ({
    id: text(chat.id),
    title: text(chat.title),
    turn_count: number(chat.turn_count),
    level_label: text(chat.level_label),
    updated_at: text(chat.updated_at),
  }));

  useEffect(() => {
    setTerm(text(course.term));
    setTitle(text(course.title));
    setAiPolicy(savedSyllabus);
    setCitationStyle(savedCitationStyle);
    setActivityRules({
      brainstorming_and_qa: savedBrainstorming,
      outlining: savedOutlining,
      draft_feedback: savedDraftFeedback,
      writing_paper_text: savedWritingPaperText,
    });
    setRetainUntil(text(course.retain_until));
  }, [
    courseId,
    course.term,
    course.title,
    savedSyllabus,
    savedCitationStyle,
    savedBrainstorming,
    savedOutlining,
    savedDraftFeedback,
    savedWritingPaperText,
    course.retain_until,
  ]);

  return (
    <div className="projects-page">
      <p className="breadcrumb">
        <Link to="/projects">Courses and projects</Link> / Course
      </p>
      <section className="page-intro">
        <p className="eyebrow">Course · {text(course.term)}</p>
        <h1>{text(course.title)}</h1>
        {archived && <p className="status-badge">Archived</p>}
      </section>

      <LiveRegions status={s.statusMessage} error={s.errorMessage} />

      <section className="projects-section" aria-labelledby="course-details-heading">
        <h2 id="course-details-heading">Course details, citation style, and AI policy</h2>
        <form
          className="editor-form"
          onSubmit={(event) => {
            event.preventDefault();
            void s.runAction(`/courses/${encodeURIComponent(courseId)}/update`, {
              term,
              title,
              syllabus_ai_statement: aiPolicy,
              citation_style: citationStyle,
              ...changedActivityRuleFormFields(activityRules, savedActivityRules),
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
          <fieldset className="policy-citation-fieldset">
            <legend>Citation style</legend>
            <label htmlFor="course-detail-citation-style">Required citation style</label>
            <select
              id="course-detail-citation-style"
              name="citation_style"
              value={citationStyle}
              onChange={(event) => setCitationStyle(event.target.value)}
              aria-describedby="course-citation-style-help"
            >
              <option value={DEFAULT_CITATION_STYLE}>
                {citationStyleDisplay(DEFAULT_CITATION_STYLE, text(course.citation_style_label))}
              </option>
            </select>
            <p id="course-citation-style-help" className="hint">
              Set by Course for all projects in this Course.{' '}
              {text(course.citation_style_note, CITATION_STYLE_PLANNED_NOTE)}
            </p>
          </fieldset>
          <label htmlFor="course-detail-policy">Syllabus AI statement</label>
          <textarea
            id="course-detail-policy"
            name="syllabus_ai_statement"
            rows={6}
            maxLength={16000}
            value={aiPolicy}
            onChange={(event) => setAiPolicy(event.target.value)}
            aria-describedby="course-policy-help"
          />
          <p id="course-policy-help" className="hint">
            Paste the syllabus’s AI policy wording for this Course. A Project AI policy can narrow,
            never broaden, what a source’s AI processing permission allows.
          </p>
          <ActivityRulesFieldset
            idPrefix="course-detail"
            legend="Chat-activity rules"
            mode="course"
            draftRules={activityRules}
            effectiveRules={
              blockedByForbidAllAi
                ? {
                    brainstorming_and_qa: false,
                    outlining: false,
                    draft_feedback: false,
                    writing_paper_text: false,
                  }
                : activityRules
            }
            blockedByForbidAllAi={blockedByForbidAllAi}
            forbidAllAiSource={blockedByForbidAllAi ? 'course' : ''}
            forbidProofreadingActive={forbidProofreadingActive}
            forbidProofreadingSource={forbidProofreadingActive ? 'course' : ''}
            onChangeRule={(key, allowed) =>
              setActivityRules((prev) => ({ ...prev, [key]: allowed }))
            }
          />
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

      <section className="projects-section" aria-labelledby="course-chats-heading">
        <div className="projects-section-header">
          <div>
            <h2 id="course-chats-heading">Course chats</h2>
            <p className="hint">
              Course-scoped assistant conversations governed by this course’s AI policy and activity
              rules. Protected from deletion until this course’s retention period ends.
            </p>
          </div>
          <Link className="button secondary" to={`/courses/${encodeURIComponent(courseId)}/chat`}>
            Open course chats
          </Link>
        </div>

        {courseChatRetention && (
          <p className="hint">
            <strong>Retention:</strong> {text(courseChatRetention.status_summary)}
          </p>
        )}

        {courseChatsUnavailable ? (
          <p className="notice review-error">
            <strong>Course chats unavailable:</strong> {courseChatsError}
          </p>
        ) : (
          <>
            {courseChats.length > 0 ? (
              <ul className="project-card-list course-chat-list">
                {courseChats.map((chat) => {
                  const cid = text(chat.id);
                  const ctitle = text(chat.title);
                  const turns = number(chat.turn_count);
                  const deletable = chat.deletable === true;
                  return (
                    <li key={cid}>
                      <article className="project-card">
                        <div className="project-card-header">
                          <h3>
                            <Link
                              to={`/courses/${encodeURIComponent(courseId)}/chat/${encodeURIComponent(cid)}`}
                            >
                              {ctitle}
                            </Link>
                          </h3>
                          <span className="status-badge">
                            {deletable ? 'Retention ended' : 'Protected'}
                          </span>
                        </div>
                        <p className="project-card-meta">
                          {text(chat.level_label, 'Everyday')} · {turns}{' '}
                          {turns === 1 ? 'turn' : 'turns'}
                          {text(chat.updated_at) ? ` · Updated ${text(chat.updated_at)}` : ''}
                        </p>
                      </article>
                    </li>
                  );
                })}
              </ul>
            ) : (
              <p className="empty-state">
                No unlinked course chats yet.{' '}
                <Link to={`/courses/${encodeURIComponent(courseId)}/chat`}>
                  Start a course chat
                </Link>{' '}
                to discuss readings or ideas under this course’s policy.
              </p>
            )}

            {linkedCourseChats.length > 0 && (
              <div className="course-linked-chats">
                <h3>Course chats linked to projects ({linkedCourseChats.length})</h3>
                <ul className="project-card-list">
                  {linkedCourseChats.map((item) => {
                    const cid = text(item.id);
                    const pid = text(item.linked_project_id);
                    const ptitle = text(item.linked_project_title, pid);
                    const turns = number(item.turn_count);
                    return (
                      <li key={cid}>
                        <article className="project-card">
                          <div className="project-card-header">
                            <h3>
                              <Link
                                to={`/projects/${encodeURIComponent(pid)}/chat/${encodeURIComponent(cid)}`}
                              >
                                {text(item.title)}
                              </Link>
                            </h3>
                            <span className="status-badge">Linked to {ptitle}</span>
                          </div>
                          <p className="project-card-meta">
                            {turns} {turns === 1 ? 'turn' : 'turns'} · Linked {text(item.linked_at)}{' '}
                            · Non-deletable individually
                          </p>
                        </article>
                      </li>
                    );
                  })}
                </ul>
              </div>
            )}
          </>
        )}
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

        <span className="visually-hidden" aria-live="polite" aria-atomic="true">
          {courseLinkAnnouncement}
        </span>

        {archived ? (
          <p className="hint">Restore this Course before creating new projects inside it.</p>
        ) : (
          <>
            <form
              className="editor-form projects-subform"
              onSubmit={(event) => {
                event.preventDefault();
                if (courseLinkCandidates.length > 0) {
                  courseLinkReturnFocusRef.current = courseProjectSubmitRef.current;
                  setCourseLinkDialogOpen(true);
                  return;
                }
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
              {courseLinkCandidates.length > 0 && (
                <p className="hint">
                  This course has {courseLinkCandidates.length} existing course{' '}
                  {courseLinkCandidates.length === 1 ? 'chat' : 'chats'}. Choosing Create project
                  offers them so you can link whole course chats to the new project.
                </p>
              )}
              <div className="form-actions">
                <button ref={courseProjectSubmitRef} type="submit" aria-disabled={s.busy}>
                  {s.busy ? 'Creating…' : 'Create project'}
                </button>
                {courseLinkCandidates.length > 0 && (
                  <button
                    ref={courseLinkTriggerRef}
                    type="button"
                    className="secondary"
                    aria-disabled={s.busy}
                    onClick={() => {
                      if (!newProjectTitle.trim()) {
                        setCourseLinkAnnouncement(
                          'Enter a project title before choosing course chats to link.',
                        );
                        document.getElementById('course-project-title')?.focus();
                        return;
                      }
                      courseLinkReturnFocusRef.current = courseLinkTriggerRef.current;
                      setCourseLinkDialogOpen(true);
                    }}
                  >
                    Choose course chats to link…
                  </button>
                )}
              </div>
            </form>
            <CourseChatsLinkPromptDialog
              open={courseLinkDialogOpen}
              courseTitle={text(course.title)}
              projectTitle={newProjectTitle}
              chats={courseLinkCandidates}
              busy={s.busy}
              returnFocusRef={courseLinkReturnFocusRef}
              onClose={() => {
                setCourseLinkDialogOpen(false);
                setCourseLinkAnnouncement('Cancelled linking course chats.');
              }}
              onCreateWithLinkedChats={async (chatIds) => {
                const res = await s.runAction(
                  `/courses/${encodeURIComponent(courseId)}/projects`,
                  {
                    title: newProjectTitle,
                    description: newProjectDescription,
                    link_chat_ids: chatIds,
                  },
                  {
                    onSuccess: () => {
                      setNewProjectTitle('');
                      setNewProjectDescription('');
                      setCourseLinkDialogOpen(false);
                    },
                  },
                );
                if (!res) setCourseLinkDialogOpen(false);
              }}
              onCreateWithoutLinking={async () => {
                const res = await s.runAction(
                  `/courses/${encodeURIComponent(courseId)}/projects`,
                  { title: newProjectTitle, description: newProjectDescription },
                  {
                    onSuccess: () => {
                      setNewProjectTitle('');
                      setNewProjectDescription('');
                      setCourseLinkDialogOpen(false);
                    },
                  },
                );
                if (!res) setCourseLinkDialogOpen(false);
              }}
            />
          </>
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
  const rawRetention = s.data.course_chat_retention;
  const courseChatRetention =
    rawRetention && typeof rawRetention === 'object' && !Array.isArray(rawRetention)
      ? object(rawRetention)
      : null;
  return (
    <CourseDetailContent
      key={text(course.id)}
      course={course}
      projects={records(s.data.projects)}
      courseChats={records(s.data.course_chats)}
      linkedCourseChats={records(s.data.linked_course_chats)}
      courseChatRetention={courseChatRetention}
      courseChatsUnavailable={s.data.course_chats_unavailable === true}
      courseChatsError={text(s.data.course_chats_error)}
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
  require_local_only: 'Treat all sources as local-only in agent mode',
  max_excerpt_chars: 'Cap excerpt characters per agent call',
  max_excerpt_blocks: 'Cap source blocks per agent reading call',
  brainstorming_and_qa: 'Brainstorming and Q&A',
  outlining: 'Outlining',
  draft_feedback: 'Feedback on your draft',
  writing_paper_text: 'Writing text for your paper',
};

const ACTIVITY_RULE_KEY_SET = new Set<string>(ACTIVITY_RULE_DEFS.map((item) => item.key));

const POLICY_SOURCE_LABELS: Record<string, string> = {
  course: 'Course',
  project: 'Project',
  course_and_project: 'Course & Project',
  overridden: 'Author override',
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
  const isCourseProject = text(project.parent_type) === 'course';
  const effective = object(project.effective_ai_policy_restrictions);
  const sources = object(project.ai_policy_restriction_sources);
  const overrides = records(project.active_ai_policy_overrides);

  const fallbackActivity = isCourseProject
    ? defaultCourseActivityRules()
    : defaultProjectActivityRules();
  const inheritedActivity = readActivityRuleMap(
    project.inherited_ai_activity_rules ?? project.effective_ai_activity_rules,
    fallbackActivity,
  );
  const effectiveActivitySources = readActivitySourceMap(
    project.ai_activity_rule_sources,
    isCourseProject ? 'course' : 'project',
  );
  const activeOverriddenSet = new Set(overrides.map((item) => text(item.rule)));

  const activeBooleanToolRestrictions = Object.entries(effective).filter(
    ([, active]) => active === true,
  );
  const numericRestrictionKeys: readonly string[] = ['max_excerpt_chars', 'max_excerpt_blocks'];
  const activeNumericToolRestrictions: { key: string; value: number }[] = [];
  for (const key of numericRestrictionKeys) {
    const val = effective[key];
    if (typeof val === 'number') {
      activeNumericToolRestrictions.push({ key, value: val });
    }
  }
  const disallowedActivityRules = ACTIVITY_RULE_DEFS.filter(
    (rule) => !inheritedActivity[rule.key] && !activeOverriddenSet.has(rule.key),
  );

  const blockedRule =
    effective.forbid_all_ai === true
      ? 'forbid_all_ai'
      : effective.forbid_proofreading === true
        ? 'forbid_proofreading'
        : '';

  const toolRuleKeys = [
    ...activeBooleanToolRestrictions.map(([rule]) => rule),
    ...activeNumericToolRestrictions.map((item) => item.key),
  ];
  const orderedToolKeys = blockedRule
    ? [blockedRule, ...toolRuleKeys.filter((r) => r !== blockedRule)]
    : toolRuleKeys;
  const availableRules =
    effective.forbid_all_ai === true
      ? orderedToolKeys
      : [...orderedToolKeys, ...disallowedActivityRules.map((rule) => rule.key)];

  const [selectedRule, setSelectedRule] = useState(
    blockedRule || availableRules[0] || 'forbid_proofreading',
  );
  const [overrideReason, setOverrideReason] = useState('');
  const [revokeReasons, setRevokeReasons] = useState<Record<string, string>>({});
  const headingRef = useRef<HTMLHeadingElement>(null);

  const effectiveRule = availableRules.includes(selectedRule)
    ? selectedRule
    : availableRules[0] || '';

  const hasToolPanelContent =
    activeBooleanToolRestrictions.length > 0 ||
    activeNumericToolRestrictions.length > 0 ||
    disallowedActivityRules.length > 0 ||
    overrides.length > 0;

  if (!hasToolPanelContent) {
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
      {(activeBooleanToolRestrictions.length > 0 || overrides.length > 0) &&
        (blockedRule ? (
          <p className="policy-text">
            <strong>Proofreading status:</strong> Blocked by active rule <code>{blockedRule}</code>{' '}
            ({TOOL_RULE_ENFORCEMENT_LABEL}; set by{' '}
            {POLICY_SOURCE_LABELS[text(sources[blockedRule], 'none')] ??
              humanize(text(sources[blockedRule]))}
            ). Agent runs cannot record an override on the author’s behalf.
          </p>
        ) : (
          <p className="policy-text">
            <strong>Proofreading status:</strong> Allowed under current Project AI policy rules.
          </p>
        ))}

      {(activeBooleanToolRestrictions.length > 0 || activeNumericToolRestrictions.length > 0) && (
        <div>
          <h3>Tool rules ({TOOL_RULE_ENFORCEMENT_LABEL})</h3>
          <ul className="project-policy-rules-list">
            {activeBooleanToolRestrictions.map(([rule]) => {
              const source = text(sources[rule], 'none');
              return (
                <li key={rule}>
                  <code>{rule}</code> — {POLICY_RULE_LABELS[rule] ?? humanize(rule)} (
                  {TOOL_RULE_ENFORCEMENT_LABEL}; set by{' '}
                  {POLICY_SOURCE_LABELS[source] ?? humanize(source)})
                </li>
              );
            })}
            {activeNumericToolRestrictions.map(({ key: rule, value: limit }) => {
              const source = text(sources[rule], 'none');
              return (
                <li key={rule}>
                  <code>{rule}</code> = {String(limit)} —{' '}
                  {POLICY_RULE_LABELS[rule] ?? humanize(rule)} ({TOOL_RULE_ENFORCEMENT_LABEL}; set
                  by {POLICY_SOURCE_LABELS[source] ?? humanize(source)})
                </li>
              );
            })}
          </ul>
        </div>
      )}

      {disallowedActivityRules.length > 0 && (
        <div>
          <h3>Disallowed chat-activity rules ({ACTIVITY_RULE_ENFORCEMENT_LABEL})</h3>
          <ul className="project-policy-rules-list">
            {disallowedActivityRules.map((rule) => {
              const source = effectiveActivitySources[rule.key];
              return (
                <li key={rule.key}>
                  <strong>{rule.label}</strong> (<code>{rule.key}</code>) — Not allowed (
                  {ACTIVITY_RULE_ENFORCEMENT_LABEL}; set by {policyLevelLabel(source)})
                </li>
              );
            })}
          </ul>
        </div>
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
              const ruleKindLabel = ACTIVITY_RULE_KEY_SET.has(rule)
                ? ACTIVITY_RULE_ENFORCEMENT_LABEL
                : TOOL_RULE_ENFORCEMENT_LABEL;
              return (
                <li key={overrideId} className="project-policy-override-item">
                  <p>
                    <code>{overrideId}</code> overrides{' '}
                    <strong>{POLICY_RULE_LABELS[rule] ?? humanize(rule)}</strong> (
                    <code>{rule}</code>; {ruleKindLabel}) — “{reason}” (recorded by{' '}
                    {text(actor.name, 'Author')})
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

      {!archived && availableRules.length > 0 && (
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
            editorial guidelines. Overrides can never broaden a source’s Local only AI processing
            permission.
          </p>
          {effective.forbid_all_ai === true && (
            <p className="hint">
              Note: <code>forbid_all_ai</code> is currently active and enforced in code. Override{' '}
              <code>forbid_all_ai</code> first before overriding individual chat-activity rules.
            </p>
          )}
          <label htmlFor="project-override-rule">Policy rule to override</label>
          <select
            id="project-override-rule"
            name="rule"
            value={effectiveRule}
            onChange={(event) => setSelectedRule(event.target.value)}
          >
            {availableRules.map((rule) => (
              <option key={rule} value={rule}>
                {rule} — {POLICY_RULE_LABELS[rule] ?? humanize(rule)} (
                {ACTIVITY_RULE_KEY_SET.has(rule)
                  ? ACTIVITY_RULE_ENFORCEMENT_LABEL
                  : TOOL_RULE_ENFORCEMENT_LABEL}
                )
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
            placeholder="Instructor approved this exception for this assignment"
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
  const isCourseProject = parentType === 'course';
  const parentId = text(project.parent_id);
  const parentTitle = text(project.parent_title);
  const parentTerm = text(project.parent_term);
  const coursePolicy = text(project.syllabus_ai_statement) || text(project.course_ai_policy);
  const courseRetainUntil = text(project.course_retain_until);

  const effectiveRestrictions = object(project.effective_ai_policy_restrictions);
  const restrictionSources = object(project.ai_policy_restriction_sources);
  const blockedByForbidAllAi =
    project.activity_rules_blocked_by_forbid_all_ai === true ||
    effectiveRestrictions.forbid_all_ai === true;
  const forbidAllAiSource = text(
    restrictionSources.forbid_all_ai,
    isCourseProject ? 'course' : 'project',
  );
  const forbidProofreadingActive = effectiveRestrictions.forbid_proofreading === true;
  const forbidProofreadingSource = text(
    restrictionSources.forbid_proofreading,
    isCourseProject ? 'course' : 'project',
  );

  const courseActivityRules = isCourseProject
    ? readActivityRuleMap(project.course_ai_activity_rules, defaultCourseActivityRules())
    : undefined;
  const savedProjectActivityRules = readActivityRuleMap(
    project.ai_activity_rules,
    defaultProjectActivityRules(),
  );
  const effectiveActivityRules = readActivityRuleMap(
    project.effective_ai_activity_rules,
    isCourseProject ? defaultCourseActivityRules() : savedProjectActivityRules,
  );
  const effectiveActivitySources = readActivitySourceMap(
    project.ai_activity_rule_sources,
    isCourseProject ? 'course' : 'project',
  );
  const savedProjBrainstorming = savedProjectActivityRules.brainstorming_and_qa;
  const savedProjOutlining = savedProjectActivityRules.outlining;
  const savedProjDraftFeedback = savedProjectActivityRules.draft_feedback;
  const savedProjWritingPaperText = savedProjectActivityRules.writing_paper_text;
  const savedCitationStyle = text(
    project.effective_citation_style,
    text(project.citation_style, DEFAULT_CITATION_STYLE),
  );
  const citationStyleLabelText = citationStyleDisplay(
    savedCitationStyle,
    text(project.effective_citation_style_label),
  );
  const citationStyleSource = text(
    project.citation_style_source,
    isCourseProject ? 'course' : 'project',
  );
  const citationStyleNote = text(project.citation_style_note, CITATION_STYLE_PLANNED_NOTE);

  const [title, setTitle] = useState(text(project.title));
  const [description, setDescription] = useState(text(project.description));
  const [aiPolicy, setAiPolicy] = useState(text(project.ai_policy));
  const [citationStyle, setCitationStyle] = useState(savedCitationStyle);
  const [activityRules, setActivityRules] = useState<ActivityRuleMap>(savedProjectActivityRules);
  const [retainUntil, setRetainUntil] = useState(text(project.retain_until));

  useEffect(() => {
    setTitle(text(project.title));
    setDescription(text(project.description));
    setAiPolicy(text(project.ai_policy));
    setCitationStyle(savedCitationStyle);
    setActivityRules({
      brainstorming_and_qa: savedProjBrainstorming,
      outlining: savedProjOutlining,
      draft_feedback: savedProjDraftFeedback,
      writing_paper_text: savedProjWritingPaperText,
    });
    setRetainUntil(text(project.retain_until));
  }, [
    projectId,
    project.title,
    project.description,
    project.ai_policy,
    savedCitationStyle,
    savedProjBrainstorming,
    savedProjOutlining,
    savedProjDraftFeedback,
    savedProjWritingPaperText,
    project.retain_until,
  ]);

  const formerSeriesNotes = text(project.description)
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter((line) => line.startsWith('Formerly in series:'));

  return (
    <div className="projects-page">
      <p className="breadcrumb">
        <Link to="/projects">Courses and projects</Link>
        {parentType === 'course' && parentId ? (
          <>
            {' '}
            / <Link to={`/courses/${encodeURIComponent(parentId)}`}>{parentTitle}</Link>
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
          ) : (
            'Standalone project'
          )}
        </p>
        {formerSeriesNotes.map((note, idx) => (
          <p key={idx} className="hint">
            {note}
          </p>
        ))}
        {archived && <p className="status-badge">Archived</p>}
        {submitted && <p className="status-badge">Submitted</p>}
      </section>

      <LiveRegions status={s.statusMessage} error={s.errorMessage} />

      {parentType === 'course' && coursePolicy && (
        <aside className="notice policy-box" aria-labelledby="inherited-policy-heading">
          <h2 id="inherited-policy-heading">Course syllabus AI statement</h2>
          <p className="policy-text">{coursePolicy}</p>
          <p className="hint">
            <Link to={`/courses/${encodeURIComponent(parentId)}`}>
              Edit syllabus AI statement on {parentTitle}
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
        <h2 id="project-details-heading">Project details, citation style, and activity rules</h2>
        <form
          className="editor-form"
          onSubmit={(event) => {
            event.preventDefault();
            const payload: Fields = {
              title,
              description,
              ai_policy: aiPolicy,
              ...changedActivityRuleFormFields(activityRules, savedProjectActivityRules),
              retain_until: retainUntil,
              return_to: 'detail',
            };
            if (!isCourseProject) {
              payload.citation_style = citationStyle;
            }
            void s.runAction(`/projects/${encodeURIComponent(projectId)}/update`, payload);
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
          <fieldset className="policy-citation-fieldset">
            <legend>Citation style</legend>
            {isCourseProject ? (
              <>
                <p className="policy-citation-value">
                  <strong>{citationStyleLabelText}</strong>{' '}
                  <span className="policy-badge policy-badge-source">
                    Set by: {policyLevelLabel(citationStyleSource)}
                  </span>
                </p>
                <p className="hint">
                  Required by the parent Course
                  {parentTitle ? ` (${parentTitle})` : ''}. {citationStyleNote}
                </p>
              </>
            ) : (
              <>
                <label htmlFor="project-detail-citation-style">Project citation style</label>
                <select
                  id="project-detail-citation-style"
                  name="citation_style"
                  value={citationStyle}
                  onChange={(event) => setCitationStyle(event.target.value)}
                  aria-describedby="project-citation-style-help"
                >
                  <option value={DEFAULT_CITATION_STYLE}>{citationStyleLabelText}</option>
                </select>
                <p id="project-citation-style-help" className="hint">
                  <span className="policy-badge policy-badge-source">
                    Set by: {policyLevelLabel(citationStyleSource)}
                  </span>{' '}
                  {citationStyleNote}
                </p>
              </>
            )}
          </fieldset>
          <ActivityRulesFieldset
            idPrefix="project-detail"
            legend="Chat-activity rules"
            mode={isCourseProject ? 'course_project' : 'standalone'}
            draftRules={activityRules}
            courseRules={courseActivityRules}
            effectiveRules={effectiveActivityRules}
            effectiveSources={effectiveActivitySources}
            blockedByForbidAllAi={blockedByForbidAllAi}
            forbidAllAiSource={forbidAllAiSource}
            forbidProofreadingActive={forbidProofreadingActive}
            forbidProofreadingSource={forbidProofreadingSource}
            onChangeRule={(key, allowed) =>
              setActivityRules((prev) => ({ ...prev, [key]: allowed }))
            }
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

      <section className="projects-section" aria-labelledby="project-finish-submit-heading">
        <h2 id="project-finish-submit-heading">Finish and submit</h2>
        <p>
          Walk through a resumable five-step checklist for this project: run a ready-to-submit
          check, review and save your local AI disclosure draft, optionally create a Record stamp,
          seal the exact file you are turning in, and save your Record packet.
        </p>
        <p>
          <Link className="button" to={`/projects/${encodeURIComponent(projectId)}/finish`}>
            Open Finish and submit
          </Link>
        </p>
      </section>

      <section className="projects-section" aria-labelledby="project-chats-heading">
        <h2 id="project-chats-heading">Project chats</h2>
        <p>
          {project.work_record_enabled
            ? 'Chat with your configured AI assistant inside this project. Every prompt, reply, edit branch, and regenerated response is recorded live in this project’s work record as it happens. There is no off-the-record mode here.'
            : 'Chat with your configured AI assistant inside this project. Because this project’s work record is currently off, chats here stay with this project, are unrecorded, and can be deleted after confirmation.'}
        </p>
        <p>
          <Link className="button" to={`/projects/${encodeURIComponent(projectId)}/chat`}>
            Open project chats
          </Link>
        </p>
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
