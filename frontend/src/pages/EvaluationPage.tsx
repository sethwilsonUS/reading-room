import { useEffect, useRef, useState, type FormEvent } from 'react';
import { useMutation, useQueryClient } from '@tanstack/react-query';
import { Link, useLocation, useNavigate } from 'react-router-dom';
import {
  ApiError,
  apiAction,
  pageKey,
  usePage,
  type Fields,
  type JsonObject,
  type UiPage,
} from '../api';
import { humanize, number, object, records, safeHref, strings, text } from '../data';
import { ErrorMessage } from '../ui';

type JudgmentValue = 'unjudged' | 'relevant' | 'not_relevant';

type EvaluationDraft = {
  baseVersion: number;
  queryType: string;
  notes: string;
  manualIds: string;
  manualNotRelevantIds: string;
  explicitSectionIds: string;
  judgments: Record<string, JudgmentValue>;
};

const MAX_IN_MEMORY_DRAFTS = 25;
// In-memory SPA draft cache only; never persists private evaluation drafts to browser storage.
const evaluationDraftCache = new Map<string, EvaluationDraft>();

export function clearEvaluationDraftCache(): void {
  evaluationDraftCache.clear();
}

function setCachedDraft(queryId: string, draft: EvaluationDraft): void {
  if (evaluationDraftCache.has(queryId)) {
    evaluationDraftCache.delete(queryId);
  } else if (evaluationDraftCache.size >= MAX_IN_MEMORY_DRAFTS) {
    const oldestKey = evaluationDraftCache.keys().next().value;
    if (typeof oldestKey === 'string') {
      evaluationDraftCache.delete(oldestKey);
    }
  }
  evaluationDraftCache.set(queryId, draft);
}

function buildServerDraftSnapshot(currentQuery: JsonObject, version: number): EvaluationDraft {
  const judgments: Record<string, JudgmentValue> = {};
  for (const cand of records(currentQuery.candidates)) {
    const pid = text(cand.passage_id);
    const raw = text(cand.judgment, 'unjudged');
    judgments[pid] = raw === 'relevant' || raw === 'not_relevant' ? raw : 'unjudged';
  }
  return {
    baseVersion: version,
    queryType: text(currentQuery.query_type, 'direct'),
    notes: text(currentQuery.notes, ''),
    manualIds: strings(currentQuery.extra_relevant_ids).join('\n'),
    manualNotRelevantIds: strings(currentQuery.extra_not_relevant_ids).join('\n'),
    explicitSectionIds: strings(currentQuery.explicit_relevant_section_ids).join('\n'),
    judgments,
  };
}

function draftsMatch(a: EvaluationDraft, b: EvaluationDraft): boolean {
  if (
    a.queryType !== b.queryType ||
    a.notes !== b.notes ||
    a.manualIds !== b.manualIds ||
    a.manualNotRelevantIds !== b.manualNotRelevantIds ||
    a.explicitSectionIds !== b.explicitSectionIds
  ) {
    return false;
  }
  const aKeys = Object.keys(a.judgments);
  const bKeys = Object.keys(b.judgments);
  if (aKeys.length !== bKeys.length) return false;
  for (const key of aKeys) {
    if (a.judgments[key] !== b.judgments[key]) return false;
  }
  return true;
}

function mergeJudgmentsWithCandidates(
  prevJudgments: Record<string, JudgmentValue>,
  currentQuery: JsonObject,
): {
  merged: Record<string, JudgmentValue>;
  droppedRelevant: string[];
  droppedNotRelevant: string[];
} {
  const merged: Record<string, JudgmentValue> = {};
  for (const cand of records(currentQuery.candidates)) {
    const pid = text(cand.passage_id);
    if (Object.prototype.hasOwnProperty.call(prevJudgments, pid)) {
      merged[pid] = prevJudgments[pid];
    } else {
      const raw = text(cand.judgment, 'unjudged');
      merged[pid] = raw === 'relevant' || raw === 'not_relevant' ? raw : 'unjudged';
    }
  }
  const droppedRelevant: string[] = [];
  const droppedNotRelevant: string[] = [];
  for (const [pid, state] of Object.entries(prevJudgments)) {
    if (!Object.prototype.hasOwnProperty.call(merged, pid)) {
      if (state === 'relevant') droppedRelevant.push(pid);
      else if (state === 'not_relevant') droppedNotRelevant.push(pid);
    }
  }
  return { merged, droppedRelevant, droppedNotRelevant };
}

function appendMissingIds(rawText: string, additions: string[]): string {
  if (additions.length === 0) return rawText;
  const existing = rawText.split(/[\s,]+/).filter(Boolean);
  const nextAdditions = additions.filter((pid) => !existing.includes(pid));
  return nextAdditions.length > 0 ? [...existing, ...nextAdditions].join('\n') : rawText;
}

function formatSemanticCoverageSummary(meta: JsonObject): string | null {
  const cov = meta.coverage_books;
  const total = meta.total_books;
  if (
    typeof cov !== 'number' ||
    !Number.isInteger(cov) ||
    typeof total !== 'number' ||
    !Number.isInteger(total)
  ) {
    return null;
  }
  const notes: string[] = [];
  const unindexed = meta.eligible_unindexed_books;
  if (typeof unindexed === 'number' && Number.isInteger(unindexed) && unindexed > 0) {
    notes.push(`${unindexed} eligible ${unindexed === 1 ? 'book' : 'books'} pending indexing`);
  } else if (meta.pending === true) {
    notes.push('pending indexing update');
  }
  const skipped = meta.local_only_skipped_books;
  if (typeof skipped === 'number' && Number.isInteger(skipped) && skipped > 0) {
    notes.push(`${skipped} local-only excluded`);
  }
  if (meta.permission_store_unavailable === true) {
    notes.push('permissions unavailable');
  }
  const suffix = notes.length > 0 ? ` (${notes.join('; ')})` : '';
  return `${cov} of ${total} ${total === 1 ? 'book' : 'books'} indexed${suffix}`;
}

function getBootstrapCi(metric: JsonObject): { low: number; high: number } | null {
  if (
    typeof metric.ci_low === 'number' &&
    Number.isFinite(metric.ci_low) &&
    typeof metric.ci_high === 'number' &&
    Number.isFinite(metric.ci_high) &&
    number(metric.n) >= 2 &&
    typeof metric.resamples === 'number' &&
    metric.resamples > 0
  ) {
    return { low: metric.ci_low, high: metric.ci_high };
  }
  return null;
}

function formatMetricCi(metric: JsonObject): string {
  const mean = metric.mean;
  if (typeof mean !== 'number' || !Number.isFinite(mean)) return 'Not available';
  const ci = getBootstrapCi(metric);
  if (ci) {
    return `${(mean * 100).toFixed(1)}% (${(ci.low * 100).toFixed(1)}%–${(ci.high * 100).toFixed(1)}%)`;
  }
  return `${(mean * 100).toFixed(1)}%`;
}

function formatMrrCi(metric: JsonObject): string {
  const mean = metric.mean;
  if (typeof mean !== 'number' || !Number.isFinite(mean)) return 'Not available';
  const ci = getBootstrapCi(metric);
  if (ci) {
    return `${mean.toFixed(3)} [${ci.low.toFixed(3)}, ${ci.high.toFixed(3)}]`;
  }
  return mean.toFixed(3);
}

function formatDeltaCi(metric: JsonObject): string {
  const mean = metric.mean;
  if (typeof mean !== 'number' || !Number.isFinite(mean)) return 'Not available';
  const sign = (n: number) => (n >= 0 ? `+${n.toFixed(3)}` : n.toFixed(3));
  const ci = getBootstrapCi(metric);
  if (ci) {
    return `${sign(mean)} [${sign(ci.low)}, ${sign(ci.high)}]`;
  }
  return sign(mean);
}

function buildFilterUrl(status: string, queryType: string, queryId = ''): string {
  const params = new URLSearchParams();
  if (status && status !== 'pending') params.set('status', status);
  if (queryType) params.set('query_type', queryType);
  if (queryId) params.set('query_id', queryId);
  const qs = params.toString();
  return `/evaluation${qs ? `?${qs}` : ''}`;
}

export function EvaluationPage() {
  const location = useLocation();
  const navigate = useNavigate();
  const client = useQueryClient();
  const address = location.pathname + location.search;
  const query = usePage();

  const data = object(query.data?.data);
  const currentQuery = data.current_query ? object(data.current_query) : null;
  const currentQueryId = currentQuery ? text(currentQuery.id) : '';
  const version = number(data.version);
  const filterStatus = text(data.filter_status, 'pending');
  const filterQueryType = text(data.filter_query_type, '');

  const [queryType, setQueryType] = useState('direct');
  const [notes, setNotes] = useState('');
  const [manualIds, setManualIds] = useState('');
  const [manualNotRelevantIds, setManualNotRelevantIds] = useState('');
  const [explicitSectionIds, setExplicitSectionIds] = useState('');
  const [judgments, setJudgments] = useState<Record<string, JudgmentValue>>({});
  const [draftBaseVersion, setDraftBaseVersion] = useState<number>(version);
  const [hydratedEntity, setHydratedEntity] = useState('');
  const [draftRestored, setDraftRestored] = useState(false);
  const [staleDraftServerVersion, setStaleDraftServerVersion] = useState<number | null>(null);
  const [conflictPage, setConflictPage] = useState<UiPage | null>(null);
  const [newQueryText, setNewQueryText] = useState('');
  const [newQueryType, setNewQueryType] = useState('');
  const [newQueryNotes, setNewQueryNotes] = useState('');
  const [actionError, setActionError] = useState('');
  const [liveMessage, setLiveMessage] = useState('');
  const [busy, setBusy] = useState(false);

  const busyRef = useRef(false);
  const mountedRef = useRef(false);
  const locationKeyRef = useRef(location.key);
  locationKeyRef.current = location.key;
  const workspaceRef = useRef<HTMLDivElement | null>(null);
  const focusFrameRef = useRef<number | null>(null);
  const preserveDraftOnRefreshRef = useRef<{ queryId: string; fromVersion: number } | null>(null);
  const judgmentsRef = useRef<Record<string, JudgmentValue>>(judgments);
  judgmentsRef.current = judgments;
  const clearedDraftSignatureRef = useRef<string | null>(null);
  const restoredAnnouncementRef = useRef('');
  const focusTargetAddressRef = useRef<string | null>(null);
  const pendingNavTargetRef = useRef<string | null>(null);
  const lastSyncedLocationRef = useRef('');
  const syncedEntityRef = useRef('');

  function scheduleFocusHeading() {
    if (focusFrameRef.current !== null) {
      cancelAnimationFrame(focusFrameRef.current);
    }
    const scheduledKey = locationKeyRef.current;
    focusFrameRef.current = requestAnimationFrame(() => {
      focusFrameRef.current = null;
      if (!mountedRef.current || locationKeyRef.current !== scheduledKey) return;
      const active = document.activeElement;
      const insideWorkspace =
        !active ||
        active === document.body ||
        active === document.documentElement ||
        active === document.getElementById('main') ||
        Boolean(workspaceRef.current?.contains(active));
      if (!insideWorkspace) return;
      const target =
        document.getElementById('eval-current-heading') ??
        document.getElementById('eval-empty-heading') ??
        document.getElementById('eval-heading');
      target?.focus({ preventScroll: true });
    });
  }

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      if (focusFrameRef.current !== null) {
        cancelAnimationFrame(focusFrameRef.current);
        focusFrameRef.current = null;
      }
    };
  }, []);

  useEffect(() => {
    if (focusFrameRef.current !== null) {
      cancelAnimationFrame(focusFrameRef.current);
      focusFrameRef.current = null;
    }
  }, [location.key]);

  // Synchronize local judgment draft strictly when the active question or saved version changes.
  const entitySignature = `${currentQueryId}:${version}`;
  useEffect(() => {
    if (!query.data) return;
    if (syncedEntityRef.current === entitySignature) {
      preserveDraftOnRefreshRef.current = null;
      return;
    }
    const pendingRefresh = preserveDraftOnRefreshRef.current;
    preserveDraftOnRefreshRef.current = null;
    clearedDraftSignatureRef.current = null;
    syncedEntityRef.current = entitySignature;
    setConflictPage(null);
    if (
      pendingRefresh &&
      currentQuery &&
      currentQueryId &&
      pendingRefresh.queryId === currentQueryId &&
      version >= pendingRefresh.fromVersion
    ) {
      // Refreshing local candidates updates the saved version without overwriting unsaved edits.
      setDraftBaseVersion(version);
      setStaleDraftServerVersion(null);
      const { merged, droppedRelevant, droppedNotRelevant } = mergeJudgmentsWithCandidates(
        judgmentsRef.current,
        currentQuery,
      );
      setJudgments(merged);
      if (droppedRelevant.length > 0) {
        setManualIds((prev) => appendMissingIds(prev, droppedRelevant));
      }
      if (droppedNotRelevant.length > 0) {
        setManualNotRelevantIds((prev) => appendMissingIds(prev, droppedNotRelevant));
      }
      restoredAnnouncementRef.current = '';
      setHydratedEntity(entitySignature);
      return;
    }
    if (currentQuery && currentQueryId) {
      const serverSnapshot = buildServerDraftSnapshot(currentQuery, version);
      const cached = evaluationDraftCache.get(currentQueryId);
      if (cached) {
        const { merged, droppedRelevant, droppedNotRelevant } = mergeJudgmentsWithCandidates(
          cached.judgments,
          currentQuery,
        );
        const restoredDraft: EvaluationDraft = {
          baseVersion: cached.baseVersion,
          queryType: cached.queryType,
          notes: cached.notes,
          manualIds: appendMissingIds(cached.manualIds, droppedRelevant),
          manualNotRelevantIds: appendMissingIds(cached.manualNotRelevantIds, droppedNotRelevant),
          explicitSectionIds: cached.explicitSectionIds,
          judgments: merged,
        };
        if (!draftsMatch(restoredDraft, serverSnapshot)) {
          setQueryType(restoredDraft.queryType);
          setNotes(restoredDraft.notes);
          setManualIds(restoredDraft.manualIds);
          setManualNotRelevantIds(restoredDraft.manualNotRelevantIds);
          setExplicitSectionIds(restoredDraft.explicitSectionIds);
          setJudgments(restoredDraft.judgments);
          setDraftBaseVersion(restoredDraft.baseVersion);
          setDraftRestored(true);
          const staleServer = version !== restoredDraft.baseVersion ? version : null;
          setStaleDraftServerVersion(staleServer);
          restoredAnnouncementRef.current =
            staleServer !== null
              ? `Restored your unsaved draft from version ${restoredDraft.baseVersion}; version ${staleServer} is now saved.`
              : 'Restored your unsaved draft edits for this question.';
          setHydratedEntity(entitySignature);
          return;
        }
        evaluationDraftCache.delete(currentQueryId);
      }
      setDraftBaseVersion(version);
      setDraftRestored(false);
      setStaleDraftServerVersion(null);
      restoredAnnouncementRef.current = '';
      setQueryType(serverSnapshot.queryType);
      setNotes(serverSnapshot.notes);
      setManualIds(serverSnapshot.manualIds);
      setManualNotRelevantIds(serverSnapshot.manualNotRelevantIds);
      setExplicitSectionIds(serverSnapshot.explicitSectionIds);
      setJudgments(serverSnapshot.judgments);
      setHydratedEntity(entitySignature);
    } else {
      setDraftBaseVersion(version);
      setDraftRestored(false);
      setStaleDraftServerVersion(null);
      restoredAnnouncementRef.current = '';
      setQueryType('direct');
      setNotes('');
      setManualIds('');
      setManualNotRelevantIds('');
      setExplicitSectionIds('');
      setJudgments({});
      setHydratedEntity(entitySignature);
    }
  }, [query.data, entitySignature, currentQuery, currentQueryId, version]);

  // Keep dirty edits in memory so navigating to /read/... and returning does not lose work.
  useEffect(() => {
    if (!query.data || !currentQuery || !currentQueryId) return;
    if (hydratedEntity !== entitySignature) return;
    if (clearedDraftSignatureRef.current === entitySignature) return;
    const serverSnapshot = buildServerDraftSnapshot(currentQuery, version);
    const currentDraft: EvaluationDraft = {
      baseVersion: draftBaseVersion,
      queryType,
      notes,
      manualIds,
      manualNotRelevantIds,
      explicitSectionIds,
      judgments,
    };
    if (draftsMatch(currentDraft, serverSnapshot)) {
      evaluationDraftCache.delete(currentQueryId);
      setDraftRestored(false);
      setStaleDraftServerVersion(null);
    } else {
      setCachedDraft(currentQueryId, currentDraft);
    }
  }, [
    query.data,
    currentQuery,
    currentQueryId,
    hydratedEntity,
    entitySignature,
    version,
    draftBaseVersion,
    queryType,
    notes,
    manualIds,
    manualNotRelevantIds,
    explicitSectionIds,
    judgments,
  ]);

  useEffect(() => {
    setActionError('');
    setConflictPage(null);
  }, [currentQueryId, filterStatus, filterQueryType]);

  // Announce server-confirmed messages and clear stale status text on plain navigation.
  useEffect(() => {
    if (query.error && !query.data) {
      pendingNavTargetRef.current = null;
      focusTargetAddressRef.current = null;
      return;
    }
    if (lastSyncedLocationRef.current !== location.key) {
      if (focusTargetAddressRef.current && focusTargetAddressRef.current !== address) {
        focusTargetAddressRef.current = null;
      }
      if (!query.data) {
        if (pendingNavTargetRef.current !== address) {
          pendingNavTargetRef.current = null;
          setLiveMessage('');
        }
        return;
      }
      lastSyncedLocationRef.current = location.key;
      if (pendingNavTargetRef.current === address) {
        pendingNavTargetRef.current = null;
      }
      const serverMsg = text(data.message);
      const restoredMsg = restoredAnnouncementRef.current;
      restoredAnnouncementRef.current = '';
      setLiveMessage(serverMsg || restoredMsg);
    }
  }, [query.data, query.error, data.message, location.key, address]);

  useEffect(() => {
    if (!focusTargetAddressRef.current || focusTargetAddressRef.current !== address) return;
    if (!query.data || query.isFetching) return;
    focusTargetAddressRef.current = null;
    scheduleFocusHeading();
  }, [query.data, query.isFetching, address]);

  const mutation = useMutation({
    mutationFn: ({ path, fields }: { path: string; fields: Fields }) => apiAction(path, fields),
    retry: false,
  });

  async function runAction(
    path: string,
    fields: Fields,
    options?: {
      pendingAnnouncement?: string;
      focusAfter?: boolean;
      preserveDraftOnRefresh?: boolean;
      clearDraftQueryId?: string;
      submittedAddForm?: { query: string; queryType: string; notes: string };
    },
  ) {
    if (busyRef.current) return;
    busyRef.current = true;
    setBusy(true);
    setActionError('');
    if (options?.pendingAnnouncement) setLiveMessage(options.pendingAnnouncement);
    const origin = location.key;
    const stillHere = () => mountedRef.current && locationKeyRef.current === origin;
    try {
      const response = await mutation.mutateAsync({ path, fields });
      if (!mountedRef.current) return;
      if (options?.submittedAddForm && stillHere()) {
        const submitted = options.submittedAddForm;
        setNewQueryText((prev) => (prev === submitted.query ? '' : prev));
        setNewQueryType((prev) => (prev === submitted.queryType ? '' : prev));
        setNewQueryNotes((prev) => (prev === submitted.notes ? '' : prev));
      }
      if (options?.clearDraftQueryId) {
        evaluationDraftCache.delete(options.clearDraftQueryId);
        clearedDraftSignatureRef.current = entitySignature;
        if (stillHere()) {
          setDraftRestored(false);
          setStaleDraftServerVersion(null);
        }
      }
      if (options?.preserveDraftOnRefresh && stillHere() && currentQueryId) {
        preserveDraftOnRefreshRef.current = {
          queryId: currentQueryId,
          fromVersion: draftBaseVersion,
        };
      }
      if ('redirect' in response) {
        const rawRedirect = response.redirect;
        const target =
          rawRedirect.startsWith('/') && !rawRedirect.startsWith('//')
            ? rawRedirect
            : '/evaluation';
        await client.invalidateQueries({ queryKey: ['page'], refetchType: 'none' });
        if (stillHere()) {
          if (target === address + location.hash) {
            const refreshed = await query.refetch();
            if (stillHere()) {
              if (refreshed.error) {
                preserveDraftOnRefreshRef.current = null;
                const errMsg =
                  refreshed.error instanceof Error
                    ? refreshed.error.message
                    : 'Could not reload the updated evaluation state.';
                setActionError(errMsg);
                setLiveMessage(errMsg);
              } else {
                clearedDraftSignatureRef.current = null;
                setLiveMessage(text(object(refreshed.data?.data).message));
                if (options?.focusAfter) scheduleFocusHeading();
              }
            }
          } else {
            client.removeQueries({ queryKey: pageKey(target), exact: true });
            pendingNavTargetRef.current = target;
            if (options?.focusAfter) focusTargetAddressRef.current = target;
            await navigate(target);
          }
        }
      } else {
        client.setQueryData<UiPage>(pageKey(address), response);
        if (stillHere()) {
          setLiveMessage(text(object(response.data).message));
          if (options?.focusAfter) scheduleFocusHeading();
        }
      }
    } catch (caught) {
      preserveDraftOnRefreshRef.current = null;
      if (caught instanceof ApiError && caught.status === 409 && caught.page) {
        // Keep the local judgment draft and its original base version intact.
        // Present the newer server state separately until the reviewer reconciles explicitly.
        if (stillHere()) setConflictPage(caught.page);
      }
      if (stillHere()) {
        const message =
          caught instanceof Error
            ? caught.message
            : 'The action could not finish. Your unsaved edits remain on screen.';
        setActionError(message);
        setLiveMessage(message);
      }
    } finally {
      busyRef.current = false;
      if (mountedRef.current) setBusy(false);
    }
  }

  function reloadFromConflict() {
    if (!conflictPage) return;
    if (currentQueryId) {
      evaluationDraftCache.delete(currentQueryId);
    }
    const nextPage: UiPage =
      conflictPage.page === 'evaluation'
        ? {
            ...conflictPage,
            data: {
              ...conflictPage.data,
              error: '',
            },
          }
        : conflictPage;
    setConflictPage(null);
    setActionError('');
    setDraftRestored(false);
    setStaleDraftServerVersion(null);
    syncedEntityRef.current = '';
    client.setQueryData<UiPage>(pageKey(address), nextPage);
    setLiveMessage('Loaded the newer saved version; previous unsaved edits were discarded.');
    scheduleFocusHeading();
  }

  function reconcileDraftToConflictVersion() {
    if (!conflictPage) return;
    const serverVersion = number(object(conflictPage.data).version);
    setDraftBaseVersion(serverVersion);
    setStaleDraftServerVersion(null);
    setConflictPage(null);
    setActionError('');
    setLiveMessage(
      `Kept your local edits and switched base to version ${serverVersion}. Submit again when ready.`,
    );
    scheduleFocusHeading();
  }

  function discardRestoredDraft() {
    if (busyRef.current || !currentQuery || !currentQueryId) return;
    evaluationDraftCache.delete(currentQueryId);
    const serverSnapshot = buildServerDraftSnapshot(currentQuery, version);
    setQueryType(serverSnapshot.queryType);
    setNotes(serverSnapshot.notes);
    setManualIds(serverSnapshot.manualIds);
    setManualNotRelevantIds(serverSnapshot.manualNotRelevantIds);
    setExplicitSectionIds(serverSnapshot.explicitSectionIds);
    setJudgments(serverSnapshot.judgments);
    setDraftBaseVersion(version);
    setDraftRestored(false);
    setStaleDraftServerVersion(null);
    setConflictPage(null);
    setActionError('');
    setLiveMessage('Discarded unsaved draft and restored saved values.');
    scheduleFocusHeading();
  }

  function keepStaleDraftForCurrentVersion() {
    if (busyRef.current || staleDraftServerVersion === null) return;
    const targetVersion = staleDraftServerVersion;
    setDraftBaseVersion(targetVersion);
    setStaleDraftServerVersion(null);
    setLiveMessage(
      `Kept your unsaved draft for version ${targetVersion}. Submit again when ready.`,
    );
    scheduleFocusHeading();
  }

  function submitJudgment(
    actionKind: 'save' | 'approve_next' | 'skip_next',
    statusOverride?: 'pending' | 'approved' | 'skipped',
  ) {
    if (!currentQueryId) return;
    const relevantIds: string[] = [];
    const notRelevantIds: string[] = [];
    for (const [pid, state] of Object.entries(judgments)) {
      if (state === 'relevant') relevantIds.push(pid);
      else if (state === 'not_relevant') notRelevantIds.push(pid);
    }
    const labels: Record<typeof actionKind, string> = {
      save:
        statusOverride === 'pending'
          ? 'Returning question to pending review…'
          : 'Saving judgment privately…',
      approve_next: 'Approving judgment and loading next question…',
      skip_next: 'Skipping question and loading next…',
    };
    void runAction(
      '/evaluation/judge',
      {
        query_id: currentQueryId,
        version: String(draftBaseVersion),
        query_type: queryType,
        status:
          actionKind === 'save' ? (statusOverride ?? text(currentQuery?.status, 'pending')) : '',
        notes,
        relevant_ids: relevantIds.join('\n'),
        not_relevant_ids: notRelevantIds.join('\n'),
        manual_relevant_ids: manualIds,
        manual_not_relevant_ids: manualNotRelevantIds,
        explicit_section_ids: explicitSectionIds,
        action: actionKind,
        filter_status: filterStatus,
        filter_query_type: filterQueryType,
      },
      {
        pendingAnnouncement: labels[actionKind],
        focusAfter: actionKind !== 'save',
        clearDraftQueryId: currentQueryId,
      },
    );
  }

  function handleJudgeFormSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    submitJudgment('save');
  }

  function handleAddFormSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const submitted = {
      query: newQueryText,
      queryType: newQueryType,
      notes: newQueryNotes,
    };
    void runAction(
      '/evaluation/add',
      {
        query: submitted.query,
        query_type: submitted.queryType,
        notes: submitted.notes,
        query_id: currentQueryId,
        version: String(draftBaseVersion),
        filter_status: filterStatus,
        filter_query_type: filterQueryType,
      },
      {
        pendingAnnouncement: 'Adding question and pooling local candidates…',
        focusAfter: true,
        submittedAddForm: submitted,
      },
    );
  }

  const statusAnnouncement = query.data
    ? liveMessage
    : query.error
      ? query.error.message
      : liveMessage || 'Opening retrieval evaluation…';

  const statusInfo = object(data.status);
  const statusCounts = object(statusInfo.status_counts);
  const cacheInfo = object(statusInfo.cache);
  const queryTypes = records(data.query_types);
  const queue = records(data.queue);
  const queueTotal = number(data.queue_total);
  const queueIndex = number(data.queue_index);
  const baseline = data.baseline ? object(data.baseline) : null;
  const latestReport = data.latest_report ? object(data.latest_report) : null;
  const baselineError = text(statusInfo.baseline_error);
  const latestReportError = text(statusInfo.latest_report_error);
  const serverError = text(data.error);
  const shownError = actionError || serverError;
  const candidates = currentQuery ? records(currentQuery.candidates) : [];
  const relevantIdSet = new Set<string>();
  for (const [pid, state] of Object.entries(judgments)) {
    if (state === 'relevant') relevantIdSet.add(pid);
  }
  for (const rawId of manualIds.split(/[\n,]+/)) {
    const trimmed = rawId.trim();
    if (trimmed) relevantIdSet.add(trimmed);
  }
  const relevantSelectedCount = relevantIdSet.size;
  const explicitSectionSelectedCount = new Set(
    explicitSectionIds
      .split(/[\n,]+/)
      .map((s) => s.trim())
      .filter(Boolean),
  ).size;
  const reportConfig = latestReport ? object(latestReport.config) : {};
  const rawConfidence = reportConfig.confidence_level;
  const confidencePct =
    typeof rawConfidence === 'number' && rawConfidence >= 0.5 && rawConfidence < 1
      ? `${Number((rawConfidence * 100).toFixed(1))}%`
      : '95%';
  const rawBootstrapResamples = reportConfig.bootstrap_resamples;
  const showCiLabel = typeof rawBootstrapResamples === 'number' ? rawBootstrapResamples > 0 : true;
  const rawReportKs = Array.isArray(reportConfig.ks)
    ? reportConfig.ks.filter(
        (k): k is number => typeof k === 'number' && Number.isInteger(k) && k > 0,
      )
    : [];
  const reportKs = rawReportKs.length > 0 ? rawReportKs : [1, 5, 10];

  return (
    <div className="eval-page" ref={workspaceRef}>
      <section className="page-intro" aria-labelledby="eval-heading">
        <p className="eyebrow">Private retrieval evaluation</p>
        <h1 id="eval-heading" tabIndex={-1}>
          {query.error && !query.data
            ? 'We couldn’t open retrieval evaluation.'
            : 'Golden query set and judgments.'}
        </h1>
        {(!query.error || query.data) && (
          <p className="lede">
            Spot-check candidate questions drawn from local library history and mark which passages
            genuinely answer each question. Judgments stay inside your private library state and
            never trigger paid API requests.
          </p>
        )}
      </section>

      <p className="eval-live" role="status" aria-live="polite" aria-atomic="true">
        {statusAnnouncement}
      </p>

      {!query.data ? (
        query.error ? (
          <section aria-labelledby="eval-heading">
            <ErrorMessage error={query.error} />
            <button
              type="button"
              onClick={() => {
                focusTargetAddressRef.current = address;
                void query.refetch().then((res) => {
                  if (res.error) focusTargetAddressRef.current = null;
                });
              }}
            >
              Try again
            </button>
          </section>
        ) : null
      ) : (
        <>
          {shownError && <ErrorMessage error={shownError} />}
          {conflictPage && (
            <section className="notice eval-conflict" aria-labelledby="eval-conflict-heading">
              <h2 id="eval-conflict-heading">Newer saved version found</h2>
              {(() => {
                const cData = object(conflictPage.data);
                const cQuery = cData.current_query ? object(cData.current_query) : null;
                const cVersion = number(cData.version);
                return (
                  <>
                    <p>
                      Another session saved version {cVersion} while you were editing version{' '}
                      {draftBaseVersion}. Your unsaved edits are still intact below.
                    </p>
                    {cQuery && (
                      <dl className="metadata-grid">
                        <div>
                          <dt>Saved status</dt>
                          <dd>{humanize(text(cQuery.status, 'pending'))}</dd>
                        </div>
                        <div>
                          <dt>Saved query type</dt>
                          <dd>{humanize(text(cQuery.query_type, 'direct'))}</dd>
                        </div>
                        <div>
                          <dt>Saved relevant passages</dt>
                          <dd>{strings(cQuery.relevant_passage_ids).length}</dd>
                        </div>
                        <div>
                          <dt>Saved relevant sections</dt>
                          <dd>{strings(cQuery.relevant_section_ids).length}</dd>
                        </div>
                        <div>
                          <dt>Saved notes</dt>
                          <dd>{text(cQuery.notes, 'None')}</dd>
                        </div>
                      </dl>
                    )}
                    <div className="eval-actions">
                      <button type="button" className="secondary" onClick={reloadFromConflict}>
                        Reload saved version (discard my local edits)
                      </button>
                      <button type="button" onClick={reconcileDraftToConflictVersion}>
                        Keep my local edits for version {cVersion}
                      </button>
                    </div>
                  </>
                );
              })()}
            </section>
          )}

          <section className="eval-summary" aria-labelledby="eval-queue-heading">
            <h2 id="eval-queue-heading">Review queue</h2>
            <dl className="metadata-grid">
              <div>
                <dt>Total questions</dt>
                <dd>{number(statusInfo.total_queries)}</dd>
              </div>
              <div>
                <dt>Pending review</dt>
                <dd>{number(statusCounts.pending)}</dd>
              </div>
              <div>
                <dt>Approved</dt>
                <dd>{number(statusCounts.approved)}</dd>
              </div>
              <div>
                <dt>Skipped</dt>
                <dd>{number(statusCounts.skipped)}</dd>
              </div>
              <div>
                <dt>Cached query vectors</dt>
                <dd>{number(statusInfo.cached_embedding_queries)}</dd>
              </div>
            </dl>

            <div className="eval-filters">
              <div>
                <label htmlFor="eval-filter-status">Show status</label>
                <select
                  id="eval-filter-status"
                  value={filterStatus}
                  onChange={(event) => {
                    void navigate(buildFilterUrl(event.target.value, filterQueryType));
                  }}
                >
                  <option value="pending">Pending review ({number(statusCounts.pending)})</option>
                  <option value="approved">Approved ({number(statusCounts.approved)})</option>
                  <option value="skipped">Skipped ({number(statusCounts.skipped)})</option>
                  <option value="all">All questions ({number(statusInfo.total_queries)})</option>
                </select>
              </div>
              <div>
                <label htmlFor="eval-filter-type">Filter by query type</label>
                <select
                  id="eval-filter-type"
                  value={filterQueryType}
                  onChange={(event) => {
                    void navigate(buildFilterUrl(filterStatus, event.target.value));
                  }}
                >
                  <option value="">All query types</option>
                  {queryTypes.map((item) => (
                    <option key={text(item.key)} value={text(item.key)}>
                      {text(item.label)}
                    </option>
                  ))}
                </select>
              </div>
            </div>

            {queue.length > 1 && (
              <details className="eval-queue-jump">
                <summary>
                  Jump to another question in this filter (
                  {queue.length < queueTotal
                    ? `showing first ${queue.length} of ${queueTotal}`
                    : queueTotal}
                  )
                </summary>
                <ol className="eval-queue-list">
                  {queue.map((item) => {
                    const itemId = text(item.id);
                    const isCurrent = itemId === currentQueryId;
                    return (
                      <li key={itemId}>
                        <Link
                          to={safeHref(item.url, '/evaluation')}
                          aria-current={isCurrent ? 'page' : undefined}
                        >
                          {text(item.query)}
                        </Link>{' '}
                        <span className="hint">
                          ({humanize(text(item.query_type))} · {humanize(text(item.status))} ·{' '}
                          {number(item.relevant_count)} relevant)
                        </span>
                      </li>
                    );
                  })}
                </ol>
              </details>
            )}
          </section>

          {currentQuery && currentQueryId ? (
            <section className="eval-workspace" aria-labelledby="eval-current-heading">
              <div className="eval-nav-bar">
                <h2 id="eval-current-heading" tabIndex={-1}>
                  Question {queueIndex} of {queueTotal}
                </h2>
                <nav className="eval-pager" aria-label="Question navigation">
                  {data.previous_url ? (
                    <Link
                      className="button secondary"
                      to={safeHref(data.previous_url, '/evaluation')}
                    >
                      Previous question
                    </Link>
                  ) : (
                    <span className="hint">First in filter</span>
                  )}
                  {data.next_url ? (
                    <Link className="button secondary" to={safeHref(data.next_url, '/evaluation')}>
                      Next question
                    </Link>
                  ) : (
                    <span className="hint">Last in filter</span>
                  )}
                </nav>
              </div>

              <div className="eval-query-card">
                <p className="eyebrow">
                  {humanize(text(currentQuery.status))} · Source:{' '}
                  {humanize(text(currentQuery.source))}
                  {currentQuery.has_cached_embedding
                    ? ` · Cached embedding (${strings(currentQuery.cached_embedding_engines).join(', ')})`
                    : ' · No cached semantic vector yet'}
                </p>
                <p className="eval-query-text">{text(currentQuery.query)}</p>
              </div>

              <form onSubmit={handleJudgeFormSubmit} className="eval-form">
                {draftRestored && !conflictPage && (
                  <div
                    className="notice eval-draft-notice"
                    role="region"
                    aria-label="Unsaved draft"
                  >
                    <p>
                      {staleDraftServerVersion !== null
                        ? `Your unsaved draft was started on version ${draftBaseVersion}, while version ${staleDraftServerVersion} is now saved.`
                        : 'Restored your unsaved draft edits for this question. Saving records them privately.'}
                    </p>
                    <div className="eval-actions">
                      <button
                        type="button"
                        className="secondary"
                        aria-disabled={busy}
                        onClick={discardRestoredDraft}
                      >
                        {staleDraftServerVersion !== null
                          ? `Discard draft and load version ${staleDraftServerVersion}`
                          : 'Discard unsaved draft'}
                      </button>
                      {staleDraftServerVersion !== null && (
                        <button
                          type="button"
                          aria-disabled={busy}
                          onClick={keepStaleDraftForCurrentVersion}
                        >
                          Keep draft for version {staleDraftServerVersion}
                        </button>
                      )}
                    </div>
                  </div>
                )}
                <div className="form-grid">
                  <div>
                    <label htmlFor="eval-query-type">Query type</label>
                    <select
                      id="eval-query-type"
                      name="query_type"
                      value={queryType}
                      onChange={(event) => setQueryType(event.target.value)}
                    >
                      {queryTypes.map((item) => (
                        <option key={text(item.key)} value={text(item.key)}>
                          {text(item.label)}
                        </option>
                      ))}
                    </select>
                    <p className="hint">
                      Choose “No supporting holding” when the library does not contain an answer;
                      leave relevant passages and explicit sections empty for that type.
                    </p>
                  </div>
                  <div>
                    <label htmlFor="eval-notes">Reviewer notes (optional)</label>
                    <textarea
                      id="eval-notes"
                      name="notes"
                      rows={3}
                      maxLength={4000}
                      value={notes}
                      onChange={(event) => setNotes(event.target.value)}
                    />
                  </div>
                </div>

                <div className="eval-candidates-header">
                  <h3>Candidate passages ({candidates.length})</h3>
                  <button
                    type="button"
                    className="secondary"
                    aria-disabled={busy}
                    onClick={() =>
                      void runAction(
                        '/evaluation/refresh-candidates',
                        {
                          query_id: currentQueryId,
                          version: String(draftBaseVersion),
                          filter_status: filterStatus,
                          filter_query_type: filterQueryType,
                        },
                        {
                          pendingAnnouncement: 'Refreshing local candidate passages…',
                          preserveDraftOnRefresh: true,
                        },
                      )
                    }
                  >
                    Refresh local candidates
                  </button>
                </div>
                <p className="hint">
                  Candidates are pooled locally from exact search and any already-cached semantic
                  vectors. Refreshing never makes a paid API request.
                </p>

                {candidates.length > 0 ? (
                  <ol className="eval-candidate-list">
                    {candidates.map((cand, idx) => {
                      const pid = text(cand.passage_id);
                      const currentChoice = judgments[pid] ?? 'unjudged';
                      const title = text(cand.title, 'Untitled work');
                      const radioName = `judgment-${pid}`;
                      return (
                        <li key={pid} className="eval-candidate-item">
                          <article className="eval-candidate">
                            <p className="eyebrow">
                              Candidate {idx + 1} ·{' '}
                              {strings(cand.candidate_engines).join(', ') || 'local'}
                            </p>
                            <h4>{title}</h4>
                            <p className="attribution">
                              {text(cand.attribution, 'Attribution not recorded')}
                              {text(cand.heading) && ` · ${text(cand.heading)}`}
                              {text(cand.location) && (
                                <span className="location">{text(cand.location)}</span>
                              )}
                            </p>
                            <p className="excerpt">{text(cand.excerpt)}</p>
                            <p>
                              <Link className="text-link" to={safeHref(cand.read_url, '/')}>
                                Read candidate {idx + 1} ({title}) in context{' '}
                                <span aria-hidden="true">→</span>
                              </Link>
                            </p>
                            <fieldset className="eval-judgment-group">
                              <legend>
                                Relevance judgment for candidate {idx + 1}: {title}
                              </legend>
                              {(
                                [
                                  ['unjudged', 'Unjudged'],
                                  ['relevant', 'Relevant'],
                                  ['not_relevant', 'Not relevant'],
                                ] as const
                              ).map(([choiceValue, choiceLabel]) => (
                                <label key={choiceValue} className="eval-radio-label">
                                  <input
                                    type="radio"
                                    name={radioName}
                                    value={choiceValue}
                                    checked={currentChoice === choiceValue}
                                    onChange={() =>
                                      setJudgments((prev) => ({ ...prev, [pid]: choiceValue }))
                                    }
                                  />
                                  <span>{choiceLabel}</span>
                                </label>
                              ))}
                            </fieldset>
                          </article>
                        </li>
                      );
                    })}
                  </ol>
                ) : (
                  <p className="empty-state">
                    No candidate passages are saved for this question yet. Use “Refresh local
                    candidates” or enter a passage ID below.
                  </p>
                )}

                <div className="eval-manual-ids">
                  <div className="form-grid">
                    <div>
                      <label htmlFor="eval-manual-relevant">
                        Additional relevant passage IDs (optional, one per line)
                      </label>
                      <textarea
                        id="eval-manual-relevant"
                        name="manual_relevant_ids"
                        rows={2}
                        value={manualIds}
                        onChange={(event) => setManualIds(event.target.value)}
                      />
                    </div>
                    <div>
                      <label htmlFor="eval-explicit-sections">
                        Explicit relevant section IDs (optional, one per line)
                      </label>
                      <textarea
                        id="eval-explicit-sections"
                        name="explicit_section_ids"
                        rows={2}
                        value={explicitSectionIds}
                        onChange={(event) => setExplicitSectionIds(event.target.value)}
                      />
                    </div>
                    {(strings(currentQuery.extra_not_relevant_ids).length > 0 ||
                      manualNotRelevantIds.trim().length > 0) && (
                      <div>
                        <label htmlFor="eval-manual-not-relevant">
                          Additional not-relevant passage IDs (optional, one per line)
                        </label>
                        <textarea
                          id="eval-manual-not-relevant"
                          name="manual_not_relevant_ids"
                          rows={2}
                          value={manualNotRelevantIds}
                          onChange={(event) => setManualNotRelevantIds(event.target.value)}
                        />
                      </div>
                    )}
                  </div>
                  <p className="hint">
                    Currently marked relevant: {relevantSelectedCount}{' '}
                    {relevantSelectedCount === 1 ? 'passage' : 'passages'}
                    {explicitSectionSelectedCount > 0
                      ? `, ${explicitSectionSelectedCount} explicit ${
                          explicitSectionSelectedCount === 1 ? 'section' : 'sections'
                        }`
                      : ''}
                    .
                  </p>
                </div>

                <div className="eval-actions">
                  <button
                    type="button"
                    aria-disabled={busy}
                    onClick={() => submitJudgment('approve_next')}
                  >
                    {busy ? 'Saving…' : 'Approve and go to next'}
                  </button>
                  <button type="submit" className="secondary" aria-disabled={busy}>
                    Save without approving
                  </button>
                  <button
                    type="button"
                    className="secondary"
                    aria-disabled={busy}
                    onClick={() => submitJudgment('skip_next')}
                  >
                    Skip for now
                  </button>
                  {text(currentQuery.status) !== 'pending' && (
                    <button
                      type="button"
                      className="secondary"
                      aria-disabled={busy}
                      onClick={() => submitJudgment('save', 'pending')}
                    >
                      Move back to pending
                    </button>
                  )}
                </div>
              </form>
            </section>
          ) : (
            <section className="eval-empty" aria-labelledby="eval-empty-heading">
              <h2 id="eval-empty-heading" tabIndex={-1}>
                No questions in this filter
              </h2>
              <p>
                {number(statusInfo.total_queries) === 0
                  ? 'No golden-set questions have been extracted yet. Run `library eval extract --json` from the terminal or add a question below.'
                  : 'All questions in this filter have been handled. Switch the status filter above to review approved or skipped questions.'}
              </p>
            </section>
          )}

          <details className="eval-section">
            <summary>Add a question to the private golden set</summary>
            <form onSubmit={handleAddFormSubmit} className="eval-add-form">
              <div>
                <label htmlFor="eval-new-query">Research question</label>
                <input
                  id="eval-new-query"
                  name="query"
                  type="text"
                  maxLength={1500}
                  required
                  value={newQueryText}
                  onChange={(event) => setNewQueryText(event.target.value)}
                />
              </div>
              <div>
                <label htmlFor="eval-new-type">Query type (optional)</label>
                <select
                  id="eval-new-type"
                  name="query_type"
                  value={newQueryType}
                  onChange={(event) => setNewQueryType(event.target.value)}
                >
                  <option value="">Classify automatically</option>
                  {queryTypes.map((item) => (
                    <option key={text(item.key)} value={text(item.key)}>
                      {text(item.label)}
                    </option>
                  ))}
                </select>
              </div>
              <div>
                <label htmlFor="eval-new-notes">Notes (optional)</label>
                <textarea
                  id="eval-new-notes"
                  name="notes"
                  rows={2}
                  maxLength={4000}
                  value={newQueryNotes}
                  onChange={(event) => setNewQueryNotes(event.target.value)}
                />
              </div>
              <button type="submit" aria-disabled={busy}>
                Add question
              </button>
            </form>
          </details>

          <details className="eval-section" open={Boolean(baseline || baselineError)}>
            <summary>Frozen pilot baseline reference</summary>
            {baseline ? (
              <div className="eval-baseline">
                <p className="hint">{text(baseline.comparability_note)}</p>
                <table className="eval-table">
                  <thead>
                    <tr>
                      <th scope="col">Pilot engine</th>
                      <th scope="col">MRR@10</th>
                      <th scope="col">Hit@5</th>
                      <th scope="col">Answerable</th>
                    </tr>
                  </thead>
                  <tbody>
                    {Object.entries(object(baseline.engines)).map(([engineName, raw]) => {
                      const info = object(raw);
                      const rep = object(info.reported_metrics);
                      const mrr = rep.mrr_at_10;
                      const hit5 = rep.known_anchor_hit_at_5;
                      return (
                        <tr key={engineName}>
                          <th scope="row">{text(info.label, engineName)}</th>
                          <td>
                            {typeof mrr === 'number' && Number.isFinite(mrr)
                              ? mrr.toFixed(3)
                              : 'Not recorded'}
                          </td>
                          <td>
                            {typeof hit5 === 'number' && Number.isFinite(hit5)
                              ? `${(hit5 * 100).toFixed(1)}%`
                              : 'Not recorded'}
                          </td>
                          <td>
                            {typeof rep.answerable_queries === 'number' &&
                            Number.isFinite(rep.answerable_queries)
                              ? rep.answerable_queries
                              : 'Not recorded'}
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            ) : (
              <div>
                {baselineError ? (
                  <>
                    <p className="notice">{baselineError}</p>
                    <p>
                      {cacheInfo.pilot_baseline_available
                        ? 'Re-import the frozen pilot baseline read-only below to replace the unreadable file.'
                        : 'Inspect or remove the unreadable private baseline file before continuing.'}
                    </p>
                  </>
                ) : (
                  <p>
                    {cacheInfo.pilot_baseline_available
                      ? 'A frozen pilot evaluation report is available locally. Importing copies aggregate metrics read-only without modifying the frozen pilot.'
                      : 'No frozen pilot evaluation report is present in this library.'}
                  </p>
                )}
                {Boolean(cacheInfo.pilot_baseline_available) && (
                  <button
                    type="button"
                    className="secondary"
                    aria-disabled={busy}
                    onClick={() =>
                      void runAction(
                        '/evaluation/baseline/import',
                        {
                          filter_status: filterStatus,
                          filter_query_type: filterQueryType,
                          query_id: currentQueryId,
                        },
                        { pendingAnnouncement: 'Importing frozen pilot baseline reference…' },
                      )
                    }
                  >
                    Import frozen pilot baseline (read-only)
                  </button>
                )}
              </div>
            )}
          </details>

          <details className="eval-section" open={Boolean(latestReport || latestReportError)}>
            <summary>Latest private evaluation report</summary>
            {latestReport ? (
              <div className="eval-report">
                <p>
                  Report <code>{text(latestReport.report_id)}</code> ·{' '}
                  {number(latestReport.answerable_query_count)} answerable,{' '}
                  {number(latestReport.no_support_query_count)} no-support · Paid requests made:{' '}
                  {number(latestReport.paid_requests_made)}.
                </p>
                {strings(latestReport.warnings).length > 0 && (
                  <ul className="notice">
                    {strings(latestReport.warnings).map((warning, i) => (
                      <li key={i}>{warning}</li>
                    ))}
                  </ul>
                )}
                <table className="eval-table">
                  <thead>
                    <tr>
                      <th scope="col">Engine</th>
                      <th scope="col">Evaluated</th>
                      <th scope="col">{showCiLabel ? `MRR (${confidencePct} CI)` : 'MRR'}</th>
                      {reportKs.map((k) => (
                        <th key={k} scope="col">
                          Hit@{k}
                        </th>
                      ))}
                      <th scope="col">Median latency</th>
                    </tr>
                  </thead>
                  <tbody>
                    {Object.entries(object(latestReport.engines)).map(([engineName, raw]) => {
                      const eng = object(raw);
                      const overall = object(eng.overall);
                      const hitAt = object(overall.hit_at);
                      const latency = object(overall.latency_ms);
                      const overallRerank = object(overall.rerank_latency_ms);
                      const engineRerank = object(eng.rerank_latency_ms);
                      const rerankMedian =
                        typeof overallRerank.median === 'number' &&
                        Number.isFinite(overallRerank.median) &&
                        overallRerank.median >= 0
                          ? overallRerank.median
                          : typeof engineRerank.median === 'number' &&
                              Number.isFinite(engineRerank.median) &&
                              engineRerank.median >= 0
                            ? engineRerank.median
                            : null;
                      return (
                        <tr key={engineName}>
                          <th scope="row">{engineName}</th>
                          <td>
                            {number(overall.evaluated_queries)} /{' '}
                            {number(overall.answerable_queries)}
                          </td>
                          <td>{formatMrrCi(object(overall.mrr))}</td>
                          {reportKs.map((k) => (
                            <td key={k}>{formatMetricCi(object(hitAt[String(k)]))}</td>
                          ))}
                          <td>
                            {`${
                              typeof latency.median === 'number' &&
                              Number.isFinite(latency.median) &&
                              latency.median >= 0
                                ? `${latency.median.toFixed(1)} ms`
                                : 'n/a'
                            }${
                              rerankMedian !== null ? ` (rerank ${rerankMedian.toFixed(2)} ms)` : ''
                            }`}
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
                {(() => {
                  const coverageEntries = Object.entries(object(latestReport.engines))
                    .map(([engineName, raw]) => {
                      const summary = formatSemanticCoverageSummary(object(object(raw).metadata));
                      return summary ? { engineName, summary } : null;
                    })
                    .filter(
                      (item): item is { engineName: string; summary: string } => item !== null,
                    );
                  if (coverageEntries.length === 0) return null;
                  return (
                    <div className="eval-coverage">
                      <h3>Semantic index coverage</h3>
                      <ul>
                        {coverageEntries.map((entry) => (
                          <li key={entry.engineName}>
                            <strong>{entry.engineName}:</strong> {entry.summary}
                          </li>
                        ))}
                      </ul>
                    </div>
                  );
                })()}
                {(number(latestReport.no_support_query_count) > 0 ||
                  Object.values(object(latestReport.engines)).some(
                    (raw) => number(object(object(raw).no_support).total_queries) > 0,
                  )) && (
                  <div className="eval-no-support">
                    <h3>No-support abstention</h3>
                    <table className="eval-table">
                      <thead>
                        <tr>
                          <th scope="col">Engine</th>
                          <th scope="col">Evaluated</th>
                          <th scope="col">
                            {showCiLabel ? `Abstain rate (${confidencePct} CI)` : 'Abstain rate'}
                          </th>
                          <th scope="col">Uncached</th>
                          <th scope="col">Errored</th>
                          <th scope="col">Mean direct hits</th>
                        </tr>
                      </thead>
                      <tbody>
                        {Object.entries(object(latestReport.engines)).map(([engineName, raw]) => {
                          const ns = object(object(raw).no_support);
                          const meanDirect = ns.mean_direct_hits;
                          return (
                            <tr key={engineName}>
                              <th scope="row">{engineName}</th>
                              <td>
                                {number(ns.evaluated_queries)} / {number(ns.total_queries)}
                              </td>
                              <td>{formatMetricCi(object(ns.abstain_rate))}</td>
                              <td>{number(ns.uncached_queries)}</td>
                              <td>{number(ns.errored_queries)}</td>
                              <td>
                                {typeof meanDirect === 'number' && Number.isFinite(meanDirect)
                                  ? meanDirect.toFixed(2)
                                  : 'n/a'}
                              </td>
                            </tr>
                          );
                        })}
                      </tbody>
                    </table>
                  </div>
                )}
                {records(latestReport.comparisons).length > 0 && (
                  <div className="eval-comparisons">
                    <h3>Paired engine comparisons</h3>
                    <ul>
                      {records(latestReport.comparisons).map((comp, i) => {
                        const rankDeltas = object(comp.rank_deltas);
                        const hasRankDeltas =
                          typeof rankDeltas.improved === 'number' &&
                          Number.isFinite(rankDeltas.improved) &&
                          typeof rankDeltas.worsened === 'number' &&
                          Number.isFinite(rankDeltas.worsened) &&
                          typeof rankDeltas.unchanged === 'number' &&
                          Number.isFinite(rankDeltas.unchanged);
                        return (
                          <li key={i}>
                            <strong>{text(comp.candidate_engine)}</strong> vs{' '}
                            <strong>{text(comp.reference_engine)}</strong> (n=
                            {number(comp.shared_queries)}): MRR delta{' '}
                            {formatDeltaCi(object(comp.mrr_delta))} (wins {number(comp.mrr_wins)},
                            losses {number(comp.mrr_losses)}, ties {number(comp.mrr_ties)})
                            {hasRankDeltas &&
                              ` · ranks improved ${number(rankDeltas.improved)}, worsened ${number(rankDeltas.worsened)}, unchanged ${number(rankDeltas.unchanged)}`}
                          </li>
                        );
                      })}
                    </ul>
                  </div>
                )}
              </div>
            ) : latestReportError ? (
              <div>
                <p className="notice">{latestReportError}</p>
                <p>
                  Inspect or replace the unreadable private report file, or run{' '}
                  <code>library eval run</code> from the terminal to generate a new report.
                </p>
              </div>
            ) : (
              <p>
                No private evaluation report has been generated yet. Once questions are approved,
                run <code>library eval run</code> from the terminal.
              </p>
            )}
          </details>
        </>
      )}
    </div>
  );
}
