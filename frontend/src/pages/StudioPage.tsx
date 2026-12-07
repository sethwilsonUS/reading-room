import {
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  type ChangeEvent,
  type DragEvent,
  type FormEvent,
} from 'react';
import { Link, useLocation } from 'react-router-dom';
import { useQueryClient } from '@tanstack/react-query';
import {
  ApiError,
  apiQuotationAck,
  apiStudioCheckQuotations,
  apiStudioConfirmProofread,
  apiStudioLatestDownload,
  apiStudioProofread,
  apiStudioProofreadDecision,
  apiStudioReconcileProofread,
  apiStudioSaveSnapshot,
  isPage,
  pageKey,
  usePage,
  type Fields,
  type JsonObject,
  type StudioDownloadCandidate,
  type StudioLatestDownloadResult,
} from '../api';
import {
  FootnoteAcknowledgmentsList,
  FootnoteReportSummary,
  applyFootnoteAckUpdateToReport,
  filterFootnoteAcknowledgments,
} from '../components/FootnoteCheckView';
import {
  LiveRegions,
  MAX_DOCX_BYTES,
  MAX_TEXT_BYTES,
  QuotationAcknowledgmentsList,
  QuotationReportSummary,
  applyAckUpdateToReport,
  encodeBase64,
  makeClientRequestId,
} from '../components/QuotationCheckView';
import {
  StudioProofreadReview,
  type StudioReviewDecisionInput,
} from '../components/StudioProofreadReview';
import { humanize, number, object, records, strings, text } from './AdminShared';

type StudioSelectedDraft =
  | {
      kind: 'upload';
      intakeMethod: 'drop' | 'picker';
      filename: string;
      draftFormat: 'docx' | 'md' | 'txt';
      byteSize: number;
      base64: string;
      modifiedAt: string | null;
    }
  | {
      kind: 'downloads';
      filename: string;
      draftFormat: 'docx' | 'md';
      byteSize: number;
      modifiedAt: string;
      mtimeNs: string;
    };

type StudioBusyAction =
  | 'check'
  | 'snapshot'
  | 'proofread'
  | 'decision'
  | 'reconcile'
  | 'confirm'
  | 'ack'
  | 'revoke'
  | null;

const CLASSIFICATION_LABELS: Record<string, string> = {
  adopted: 'Adopted',
  rejected: 'Rejected',
  rewritten: 'Rewritten',
  ambiguous: 'Ambiguous (provisional — needs confirmation)',
  pending: 'Pending reconciliation',
};

const REVIEW_DECISION_LABELS: Record<string, string> = {
  accepted: 'Accept',
  rejected: 'Reject',
  rewrite: "I'll rewrite it",
};

const SOURCE_ORIGIN_LABELS: Record<string, string> = {
  upload: 'Uploaded in Studio',
  downloads: 'Latest draft in Downloads',
};

const CLI_PRODUCERS = new Set(['reading_room_cli', 'agent_cli', 'reading_room_agent_cli']);

function isSafeHttpsUrl(value: string): boolean {
  if (!value.startsWith('https://')) return false;
  try {
    const parsed = new URL(value);
    return parsed.protocol === 'https:' && Boolean(parsed.hostname);
  } catch {
    return false;
  }
}

function optionalNonNegativeNumber(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) && value >= 0 ? value : null;
}

function formatSnapshotScope(snap: JsonObject): string {
  const byteSize = optionalNonNegativeNumber(snap.byte_size);
  const paragraphs = optionalNonNegativeNumber(snap.body_paragraph_count);
  const footnotes = optionalNonNegativeNumber(snap.footnote_count);
  const countParts: string[] = [];
  if (paragraphs !== null) countParts.push(`${paragraphs} paragraphs`);
  if (footnotes !== null) countParts.push(`${footnotes} footnotes`);
  if (byteSize !== null && countParts.length > 0) {
    return `${formatBytes(byteSize)} (${countParts.join(', ')})`;
  }
  if (byteSize !== null) return formatBytes(byteSize);
  if (countParts.length > 0) return countParts.join(', ');
  return 'Not recorded';
}

function formatPassOriginBadge(agentName: string, actorKind: string, producer: string): string {
  const normalized = producer.trim().toLowerCase();
  if (normalized === 'reading_room_studio_ai') {
    return 'In-app AI studio';
  }
  if (actorKind === 'agent' && CLI_PRODUCERS.has(normalized)) {
    return `Agent CLI (${agentName})`;
  }
  if (normalized === 'reading_room_ui') {
    return `Project page (${agentName})`;
  }
  return agentName;
}

interface ReviewProgressInfo {
  total: number;
  decided: number;
  remaining: number;
  nextUndecidedIndex: number | null;
}

function getPassReviewProgress(pass: JsonObject): ReviewProgressInfo {
  const edits = records(pass.edits);
  const comments = records(pass.comments);
  const total = edits.length + comments.length;
  const raw = object(pass.review_progress);
  if (typeof raw.total_items === 'number' && raw.total_items === total) {
    const decided = number(raw.decided_items);
    const remaining = Math.max(0, total - decided);
    const nextIdx =
      typeof raw.next_undecided_index === 'number' && Number.isInteger(raw.next_undecided_index)
        ? raw.next_undecided_index
        : null;
    return { total, decided, remaining, nextUndecidedIndex: nextIdx };
  }
  let decided = 0;
  let nextUndecidedIndex: number | null = null;
  for (let i = 0; i < edits.length; i += 1) {
    const dec = text(edits[i].review_decision);
    if (dec === 'accepted' || dec === 'rejected' || dec === 'rewrite') {
      decided += 1;
    } else if (nextUndecidedIndex === null) {
      nextUndecidedIndex = i;
    }
  }
  for (let i = 0; i < comments.length; i += 1) {
    if (comments[i].reviewed === true) {
      decided += 1;
    } else if (nextUndecidedIndex === null) {
      nextUndecidedIndex = edits.length + i;
    }
  }
  return {
    total,
    decided,
    remaining: Math.max(0, total - decided),
    nextUndecidedIndex,
  };
}

function renderDiffValue(value: string, className: string) {
  if (value === '') {
    return (
      <code className={className} aria-label="empty string">
        (empty)
      </code>
    );
  }
  if (value.trim() === '') {
    return (
      <code className={className} aria-label={`whitespace (${value.length} characters)`}>
        {JSON.stringify(value)}
      </code>
    );
  }
  return <code className={className}>{value}</code>;
}

function detectDraftFormatFromFilename(filename: string): 'docx' | 'md' | 'txt' | null {
  const lower = filename.trim().toLowerCase();
  if (lower.endsWith('.docx')) return 'docx';
  if (lower.endsWith('.md') || lower.endsWith('.markdown')) return 'md';
  if (lower.endsWith('.txt')) return 'txt';
  return null;
}

function formatLabel(draftFormat: string): string {
  if (draftFormat === 'docx') return 'Word (.docx)';
  if (draftFormat === 'md' || draftFormat === 'markdown') return 'Markdown (.md)';
  if (draftFormat === 'txt') return 'Plain text (.txt)';
  return draftFormat.toUpperCase();
}

function formatBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes < 0) return '0 bytes';
  if (bytes < 1024) return `${bytes.toLocaleString()} bytes`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

function formatDisplayTime(iso: string): string {
  if (!iso) return 'Unknown time';
  const parsed = new Date(iso);
  if (Number.isNaN(parsed.getTime())) return iso;
  try {
    return new Intl.DateTimeFormat(undefined, {
      dateStyle: 'medium',
      timeStyle: 'short',
    }).format(parsed);
  } catch {
    return iso;
  }
}

function isAbortError(caught: unknown, signal: AbortSignal): boolean {
  return (
    signal.aborted ||
    (caught instanceof DOMException && caught.name === 'AbortError') ||
    (caught instanceof Error && caught.name === 'AbortError')
  );
}

interface PassStatusSummary {
  label: string;
  tone: 'ok' | 'warning' | 'neutral';
  detail: string;
}

function summarizePassStatus(pass: JsonObject): PassStatusSummary {
  const edits = records(pass.edits);
  const comments = records(pass.comments);
  const reconciliations = records(pass.reconciliations);
  const latestRec = object(pass.latest_reconciliation);
  const hasReconciliation = Object.keys(latestRec).length > 0;

  if (pass.incomplete_batch === true) {
    return {
      label: 'Incomplete pass (interrupted write)',
      tone: 'warning',
      detail: 'This proofreading pass did not finish writing all proposed entries.',
    };
  }
  if (pass.clean_pass === true && edits.length === 0) {
    return {
      label: 'Clean pass',
      tone: 'ok',
      detail:
        comments.length > 0
          ? `No mechanics edits proposed; ${comments.length} substantive ${comments.length === 1 ? 'comment' : 'comments'}.`
          : 'No mechanics edits or substantive comments were proposed.',
    };
  }
  if (edits.length === 0) {
    const citationNotesCount = comments.filter(
      (item) => text(item.note_kind) === 'citation_style',
    ).length;
    return {
      label: citationNotesCount > 0 ? 'Reviewable notes only' : 'Comments only',
      tone: 'neutral',
      detail:
        citationNotesCount > 0
          ? `${comments.length} reviewable ${comments.length === 1 ? 'note' : 'notes'} recorded (no mechanics rewrites proposed).`
          : `${comments.length} substantive ${comments.length === 1 ? 'comment' : 'comments'} recorded.`,
    };
  }
  if (!hasReconciliation && reconciliations.length === 0) {
    return {
      label: 'Pending reconciliation',
      tone: 'warning',
      detail: `${edits.length} proposed mechanics ${edits.length === 1 ? 'edit' : 'edits'} awaiting diff reconciliation.`,
    };
  }
  const allConfirmed = edits.every((edit) => edit.confirmed === true);
  const unresolvedCount = edits.filter(
    (edit) => edit.needs_author_confirmation === true || !text(edit.classification),
  ).length;
  const recUnresolved = number(latestRec.unresolved_count);
  const totalUnresolved = Math.max(unresolvedCount, recUnresolved);

  if (allConfirmed) {
    return {
      label: 'Author confirmed',
      tone: 'ok',
      detail: `All ${edits.length} mechanics ${edits.length === 1 ? 'edit' : 'edits'} confirmed by the author.`,
    };
  }
  if (totalUnresolved > 0) {
    return {
      label: 'Needs confirmation',
      tone: 'warning',
      detail: `${totalUnresolved} unresolved ${totalUnresolved === 1 ? 'edit' : 'edits'} awaiting author confirmation.`,
    };
  }
  if (latestRec.provisional === true) {
    return {
      label: 'Provisional reconciliation',
      tone: 'warning',
      detail:
        'Observed wording matches are provisional until the author confirms editorial decisions.',
    };
  }
  return {
    label: 'Reconciled',
    tone: 'ok',
    detail: 'Reconciled against a later draft.',
  };
}

function StudioLoading({
  query,
  status,
  error,
}: {
  query: ReturnType<typeof usePage>;
  status: string;
  error: string;
}) {
  const failed = Boolean(query.error && !query.data);
  const loadStatus = query.isPending ? 'Opening Check & Proofread Studio…' : status;
  const loadError = failed ? (query.error?.message ?? error) : error;
  return (
    <div className="studio-page">
      {failed ? <h1>We couldn’t open Check &amp; Proofread Studio.</h1> : null}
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

function StudioContent({
  project,
  workRecordEnabled,
  workRecordValid,
  workRecordVerificationUnavailable,
  workRecordError,
  initialAcknowledgments,
  initialAcksUnavailable,
  initialAcksError,
  initialFootnoteAcknowledgments,
  initialFootnoteAcksUnavailable,
  initialFootnoteAcksError,
  initialDraftSnapshots,
  initialProofreadingPasses,
  assistantStatus,
  citationStyleProfile,
  docxLimit,
  textLimit,
  initialReport,
  initialFootnoteReport,
  address,
}: {
  project: JsonObject;
  workRecordEnabled: boolean;
  workRecordValid: boolean;
  workRecordVerificationUnavailable: boolean;
  workRecordError: string;
  initialAcknowledgments: JsonObject[];
  initialAcksUnavailable: boolean;
  initialAcksError: string;
  initialFootnoteAcknowledgments: JsonObject[];
  initialFootnoteAcksUnavailable: boolean;
  initialFootnoteAcksError: string;
  initialDraftSnapshots: JsonObject[];
  initialProofreadingPasses: JsonObject[];
  assistantStatus: JsonObject;
  citationStyleProfile: JsonObject | null;
  docxLimit: number;
  textLimit: number;
  initialReport: JsonObject | null;
  initialFootnoteReport: JsonObject | null;
  address: string;
}) {
  const projectId = text(project.id);
  const projectTitle = text(project.title, 'Project');
  const archived = project.archived === true;
  const effectiveRestrictions = object(project.effective_ai_policy_restrictions);
  const blockedAiRule =
    effectiveRestrictions.forbid_all_ai === true
      ? 'forbid_all_ai'
      : effectiveRestrictions.forbid_proofreading === true
        ? 'forbid_proofreading'
        : '';

  const location = useLocation();
  const client = useQueryClient();

  const mountedRef = useRef(false);
  const navIdentity = `${address}${location.hash}\u0000${location.key}`;
  const navIdentityRef = useRef(navIdentity);
  navIdentityRef.current = navIdentity;

  const requestIdRef = useRef(0);
  const downloadsReqIdRef = useRef(0);
  const busyRef = useRef(false);
  const busyActionRef = useRef<StudioBusyAction>(null);
  const checkingDownloadsRef = useRef(false);
  const fileReadSeqRef = useRef(0);
  const readingFileRef = useRef(false);
  const dragDepthRef = useRef(0);
  const snapshotReqIdRef = useRef<string | null>(null);
  const proofreadReqIdRef = useRef<string | null>(null);
  const reconcileReqIdRef = useRef<string | null>(null);
  const confirmReqIdByPassRef = useRef<Record<string, string>>({});
  const statusFrameRef = useRef<number | null>(null);
  const errorFrameRef = useRef<number | null>(null);
  const abortRef = useRef<AbortController | null>(null);
  const downloadsAbortRef = useRef<AbortController | null>(null);

  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const downloadsBtnRef = useRef<HTMLButtonElement | null>(null);
  const selectedDraftHeadingRef = useRef<HTMLHeadingElement | null>(null);
  const reportHeadingRef = useRef<HTMLHeadingElement | null>(null);
  const acksHeadingRef = useRef<HTMLHeadingElement | null>(null);
  const footnoteReportHeadingRef = useRef<HTMLHeadingElement | null>(null);
  const footnoteAcksHeadingRef = useRef<HTMLHeadingElement | null>(null);
  const snapshotsHeadingRef = useRef<HTMLHeadingElement | null>(null);
  const reviewHeadingRef = useRef<HTMLHeadingElement | null>(null);
  const passesHeadingRef = useRef<HTMLHeadingElement | null>(null);
  const buttonRefs = useRef<Map<string, HTMLButtonElement | null>>(new Map());
  const pendingFocusTargetRef = useRef<string | null>(null);

  const [busyAction, setBusyAction] = useState<StudioBusyAction>(null);
  const [readingFile, setReadingFile] = useState(false);
  const [checkingDownloads, setCheckingDownloads] = useState(false);
  const [dragActive, setDragActive] = useState(false);
  const [statusMessage, setStatusMessage] = useState('');
  const [errorMessage, setErrorMessage] = useState('');

  const [selectedDraft, setSelectedDraft] = useState<StudioSelectedDraft | null>(null);
  const [downloadDiscovery, setDownloadDiscovery] = useState<StudioLatestDownloadResult | null>(
    null,
  );
  const [snapshotNote, setSnapshotNote] = useState('');
  const [proofreadLevel, setProofreadLevel] = useState<'careful' | 'everyday' | 'custom'>(
    'careful',
  );
  const [proofreadNote, setProofreadNote] = useState('');
  const [proofreadWarnings, setProofreadWarnings] = useState<string[]>([]);
  const [decisionRefreshNotice, setDecisionRefreshNotice] = useState('');
  const [rawReconcilePassId, setRawReconcilePassId] = useState('');
  const [activeReviewPassId, setActiveReviewPassId] = useState('');
  const [confirmChoices, setConfirmChoices] = useState<Record<string, string>>({});
  const [confirmPassNotes, setConfirmPassNotes] = useState<Record<string, string>>({});
  const [report, setReport] = useState<JsonObject | null>(initialReport);
  const [footnoteReport, setFootnoteReport] = useState<JsonObject | null>(initialFootnoteReport);
  const [acknowledgments, setAcknowledgments] = useState<JsonObject[]>(initialAcknowledgments);
  const [acksUnavailable, setAcksUnavailable] = useState(initialAcksUnavailable);
  const [acksError, setAcksError] = useState(initialAcksError);
  const [footnoteAcknowledgments, setFootnoteAcknowledgments] = useState<JsonObject[]>(
    initialFootnoteAcknowledgments,
  );
  const [footnoteAcksUnavailable, setFootnoteAcksUnavailable] = useState(
    initialFootnoteAcksUnavailable,
  );
  const [footnoteAcksError, setFootnoteAcksError] = useState(initialFootnoteAcksError);
  const [draftSnapshots, setDraftSnapshots] = useState<JsonObject[]>(initialDraftSnapshots);
  const [proofreadingPasses, setProofreadingPasses] =
    useState<JsonObject[]>(initialProofreadingPasses);

  useEffect(() => {
    setAcknowledgments(initialAcknowledgments);
    setAcksUnavailable(initialAcksUnavailable);
    setAcksError(initialAcksError);
  }, [initialAcknowledgments, initialAcksUnavailable, initialAcksError]);

  useEffect(() => {
    setFootnoteAcknowledgments(initialFootnoteAcknowledgments);
    setFootnoteAcksUnavailable(initialFootnoteAcksUnavailable);
    setFootnoteAcksError(initialFootnoteAcksError);
  }, [initialFootnoteAcknowledgments, initialFootnoteAcksUnavailable, initialFootnoteAcksError]);

  useEffect(() => {
    setDraftSnapshots(initialDraftSnapshots);
  }, [initialDraftSnapshots]);

  useEffect(() => {
    setProofreadingPasses(initialProofreadingPasses);
  }, [initialProofreadingPasses]);

  useEffect(() => {
    if (initialReport) {
      setReport(initialReport);
    }
  }, [initialReport]);

  useEffect(() => {
    if (initialFootnoteReport) {
      setFootnoteReport(initialFootnoteReport);
    }
  }, [initialFootnoteReport]);

  function cancelFrames() {
    if (statusFrameRef.current !== null) {
      cancelAnimationFrame(statusFrameRef.current);
      statusFrameRef.current = null;
    }
    if (errorFrameRef.current !== null) {
      cancelAnimationFrame(errorFrameRef.current);
      errorFrameRef.current = null;
    }
  }

  function announce(status: string, error: string) {
    cancelFrames();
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

  function setBusyState(next: StudioBusyAction) {
    busyActionRef.current = next;
    busyRef.current = next !== null;
    if (mountedRef.current) setBusyAction(next);
  }

  function prepareDraftSwitch(): boolean {
    if (busyActionRef.current === 'check') {
      requestIdRef.current += 1;
      abortRef.current?.abort();
      abortRef.current = null;
      setBusyState(null);
      return true;
    }
    if (busyRef.current) {
      announce('', 'Wait for the current save to finish before changing the draft.');
      return false;
    }
    return true;
  }

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      abortRef.current?.abort();
      abortRef.current = null;
      downloadsAbortRef.current?.abort();
      downloadsAbortRef.current = null;
      cancelFrames();
    };
  }, []);

  useEffect(() => {
    requestIdRef.current += 1;
    downloadsReqIdRef.current += 1;
    fileReadSeqRef.current += 1;
    abortRef.current?.abort();
    abortRef.current = null;
    downloadsAbortRef.current?.abort();
    downloadsAbortRef.current = null;
    pendingFocusTargetRef.current = null;
    dragDepthRef.current = 0;
    snapshotReqIdRef.current = null;
    proofreadReqIdRef.current = null;
    reconcileReqIdRef.current = null;
    confirmReqIdByPassRef.current = {};
    cancelFrames();
    busyActionRef.current = null;
    busyRef.current = false;
    checkingDownloadsRef.current = false;
    readingFileRef.current = false;
    setBusyAction(null);
    setCheckingDownloads(false);
    setReadingFile(false);
    setDragActive(false);
    setStatusMessage('');
    setErrorMessage('');
  }, [navIdentity]);

  useLayoutEffect(() => {
    const key = pendingFocusTargetRef.current;
    if (!key) return;
    pendingFocusTargetRef.current = null;
    if (key === 'review-heading') {
      reviewHeadingRef.current?.focus({ preventScroll: false });
      return;
    }
    const active = document.activeElement;
    const lost = !active || active === document.body || !document.contains(active);
    if (!lost) return;
    if (key === 'selected-draft') {
      selectedDraftHeadingRef.current?.focus({ preventScroll: false });
      return;
    }
    if (key === 'file-input') {
      fileInputRef.current?.focus({ preventScroll: false });
      return;
    }
    if (key === 'downloads-btn') {
      downloadsBtnRef.current?.focus({ preventScroll: false });
      return;
    }
    if (key === 'acks-heading') {
      acksHeadingRef.current?.focus({ preventScroll: false });
      return;
    }
    if (key === 'fn-acks-heading') {
      footnoteAcksHeadingRef.current?.focus({ preventScroll: false });
      return;
    }
    if (key === 'snapshots-heading') {
      snapshotsHeadingRef.current?.focus({ preventScroll: false });
      return;
    }
    if (key === 'passes-heading') {
      passesHeadingRef.current?.focus({ preventScroll: false });
      return;
    }
    const fallbackHeading = key.startsWith('fn-')
      ? footnoteReportHeadingRef.current
      : reportHeadingRef.current;
    const target = buttonRefs.current.get(key) ?? fallbackHeading;
    target?.focus({ preventScroll: false });
  }, [
    selectedDraft,
    downloadDiscovery,
    report,
    footnoteReport,
    acknowledgments,
    footnoteAcknowledgments,
    draftSnapshots,
    proofreadingPasses,
    activeReviewPassId,
  ]);

  function registerButton(key: string, el: HTMLButtonElement | null) {
    if (el) {
      buttonRefs.current.set(key, el);
    } else {
      buttonRefs.current.delete(key);
    }
  }

  function mergeCachedStudioFields(patch: JsonObject) {
    client.setQueryData(pageKey(address), (prev: unknown) => {
      if (!isPage(prev) || prev.page !== 'studio') return prev;
      return {
        ...prev,
        data: {
          ...prev.data,
          ...patch,
        },
      };
    });
  }

  async function loadBrowserFile(file: File, intakeMethod: 'drop' | 'picker', extraFiles = false) {
    if (!prepareDraftSwitch()) return;
    const seq = ++fileReadSeqRef.current;
    readingFileRef.current = false;
    setReadingFile(false);

    const detected = detectDraftFormatFromFilename(file.name);
    if (!detected) {
      announce('', 'Unsupported file type. Choose a .docx, .md, or .txt draft file.');
      return;
    }
    const limit = detected === 'docx' ? docxLimit : textLimit;
    if (file.size === 0) {
      announce('', 'The selected draft file is empty.');
      return;
    }
    if (file.size > limit) {
      announce(
        '',
        `The selected file exceeds the ${limit.toLocaleString()}-byte safety limit for .${detected} drafts.`,
      );
      return;
    }

    readingFileRef.current = true;
    setReadingFile(true);
    announce(`Loading draft file “${file.name}”…`, '');
    try {
      const buffer = await file.arrayBuffer();
      if (!mountedRef.current || fileReadSeqRef.current !== seq) return;
      const bytes = new Uint8Array(buffer);
      if (bytes.byteLength === 0) {
        announce('', 'The selected draft file is empty.');
        return;
      }
      if (bytes.byteLength > limit) {
        announce(
          '',
          `The selected file exceeds the ${limit.toLocaleString()}-byte safety limit for .${detected} drafts.`,
        );
        return;
      }
      const modifiedAt =
        typeof file.lastModified === 'number' &&
        Number.isFinite(file.lastModified) &&
        file.lastModified > 0
          ? new Date(file.lastModified).toISOString()
          : null;
      if (!prepareDraftSwitch()) return;
      snapshotReqIdRef.current = null;
      proofreadReqIdRef.current = null;
      reconcileReqIdRef.current = null;
      setReport(null);
      setFootnoteReport(null);
      setSnapshotNote('');
      setProofreadNote('');
      setSelectedDraft({
        kind: 'upload',
        intakeMethod,
        filename: file.name,
        draftFormat: detected,
        byteSize: bytes.byteLength,
        base64: encodeBase64(bytes),
        modifiedAt,
      });
      const extraNote = extraFiles ? ' Only the first dropped file was loaded.' : '';
      announce(
        `Loaded “${file.name}” (${formatBytes(bytes.byteLength)}). Ready to check quotations and footnotes or save a draft snapshot.${extraNote}`,
        '',
      );
    } catch {
      if (!mountedRef.current || fileReadSeqRef.current !== seq) return;
      announce('', 'The selected file could not be read in the browser.');
    } finally {
      if (mountedRef.current && fileReadSeqRef.current === seq) {
        readingFileRef.current = false;
        setReadingFile(false);
      }
    }
  }

  function handleFileChange(event: ChangeEvent<HTMLInputElement>) {
    const file = event.target.files?.[0];
    if (!file) return;
    event.target.value = '';
    void loadBrowserFile(file, 'picker', false);
  }

  function handleDragEnter(event: DragEvent<HTMLDivElement>) {
    event.preventDefault();
    dragDepthRef.current += 1;
    setDragActive(true);
  }

  function handleDragOver(event: DragEvent<HTMLDivElement>) {
    event.preventDefault();
    if (event.dataTransfer) {
      event.dataTransfer.dropEffect = 'copy';
    }
    if (!dragActive) setDragActive(true);
  }

  function handleDragLeave(event: DragEvent<HTMLDivElement>) {
    event.preventDefault();
    dragDepthRef.current = Math.max(0, dragDepthRef.current - 1);
    if (dragDepthRef.current === 0) {
      setDragActive(false);
    }
  }

  function handleDrop(event: DragEvent<HTMLDivElement>) {
    event.preventDefault();
    dragDepthRef.current = 0;
    setDragActive(false);
    const files = event.dataTransfer?.files;
    if (!files || files.length === 0) {
      announce('', 'Could not read the dropped item. Choose a regular .docx, .md, or .txt file.');
      return;
    }
    if (fileInputRef.current) {
      fileInputRef.current.value = '';
    }
    void loadBrowserFile(files[0], 'drop', files.length > 1);
  }

  async function handleFindLatestDownload() {
    if (checkingDownloadsRef.current) return;
    checkingDownloadsRef.current = true;
    setCheckingDownloads(true);
    announce(
      'Checking your Downloads folder for the newest .docx or .md draft. If macOS asks for folder permission, allow it or use the drop zone or file picker instead.',
      '',
    );

    downloadsAbortRef.current?.abort();
    const controller = new AbortController();
    downloadsAbortRef.current = controller;
    const reqId = ++downloadsReqIdRef.current;
    const originNav = navIdentityRef.current;
    const stillCurrent = () =>
      mountedRef.current &&
      !controller.signal.aborted &&
      navIdentityRef.current === originNav &&
      downloadsReqIdRef.current === reqId;

    try {
      const result = await apiStudioLatestDownload(projectId, controller.signal);
      if (!stillCurrent()) return;
      setDownloadDiscovery(result);
      if (result.status === 'permission_denied') {
        announce('', `${result.message} ${result.explanation}`);
      } else if (result.status === 'found' && result.candidate) {
        if (result.candidate.oversized) {
          announce('', `${result.message} ${result.explanation}`);
        } else {
          announce(
            `Found “${result.candidate.filename}” in Downloads, modified ${formatDisplayTime(result.candidate.modified_at)}. Review the details before using it.`,
            '',
          );
        }
      } else if (result.status === 'unreadable' || result.status === 'folder_missing') {
        announce('', `${result.message} ${result.explanation}`);
      } else {
        announce(result.message, '');
      }
    } catch (caught) {
      if (isAbortError(caught, controller.signal)) return;
      if (!stillCurrent()) return;
      announce(
        '',
        caught instanceof Error
          ? caught.message
          : 'Could not check your Downloads folder. Use the drop zone or file picker instead.',
      );
    } finally {
      if (downloadsAbortRef.current === controller) downloadsAbortRef.current = null;
      if (downloadsReqIdRef.current === reqId) {
        checkingDownloadsRef.current = false;
        if (mountedRef.current) setCheckingDownloads(false);
      }
    }
  }

  function handleConfirmDownloadCandidate(candidate: StudioDownloadCandidate) {
    if (!prepareDraftSwitch()) return;
    if (candidate.oversized) {
      announce(
        '',
        `“${candidate.filename}” exceeds the ${candidate.size_limit_bytes.toLocaleString()}-byte safety limit.`,
      );
      return;
    }
    fileReadSeqRef.current += 1;
    readingFileRef.current = false;
    setReadingFile(false);
    if (fileInputRef.current) {
      fileInputRef.current.value = '';
    }
    snapshotReqIdRef.current = null;
    proofreadReqIdRef.current = null;
    reconcileReqIdRef.current = null;
    pendingFocusTargetRef.current = 'selected-draft';
    setReport(null);
    setFootnoteReport(null);
    setSnapshotNote('');
    setProofreadNote('');
    setSelectedDraft({
      kind: 'downloads',
      filename: candidate.filename,
      draftFormat: candidate.draft_format,
      byteSize: candidate.byte_size,
      modifiedAt: candidate.modified_at,
      mtimeNs: candidate.mtime_ns,
    });
    setDownloadDiscovery(null);
    announce(
      `Selected “${candidate.filename}” from Downloads (modified ${formatDisplayTime(candidate.modified_at)}). Ready to check quotations and footnotes or save a draft snapshot.`,
      '',
    );
  }

  function handleClearDraft() {
    if (!prepareDraftSwitch()) return;
    fileReadSeqRef.current += 1;
    readingFileRef.current = false;
    setReadingFile(false);
    snapshotReqIdRef.current = null;
    proofreadReqIdRef.current = null;
    reconcileReqIdRef.current = null;
    if (fileInputRef.current) {
      fileInputRef.current.value = '';
    }
    pendingFocusTargetRef.current = 'file-input';
    setReport(null);
    setFootnoteReport(null);
    setSelectedDraft(null);
    setSnapshotNote('');
    setProofreadNote('');
    announce('Cleared the selected draft.', '');
  }

  function buildDraftRequestFields(draft: StudioSelectedDraft): Fields {
    if (draft.kind === 'downloads') {
      return {
        draft_source: 'downloads',
        download_filename: draft.filename,
        expected_mtime_ns: draft.mtimeNs,
        expected_size: String(draft.byteSize),
      };
    }
    return {
      draft_source: 'upload',
      draft_filename: draft.filename,
      draft_format: draft.draftFormat,
      draft_base64: draft.base64,
    };
  }

  async function handleRunQuotationCheck() {
    if (busyRef.current) return;
    if (readingFileRef.current) {
      announce('Waiting for the selected draft file to finish loading.', '');
      return;
    }
    if (!selectedDraft) {
      announce(
        '',
        'Bring in a .docx, .md, or .txt draft before checking quotations and footnotes.',
      );
      return;
    }

    setBusyState('check');
    announce(`Checking quotations and footnotes in “${selectedDraft.filename}”…`, '');

    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    const reqId = ++requestIdRef.current;
    const originNav = navIdentityRef.current;
    const stillCurrent = () =>
      mountedRef.current &&
      !controller.signal.aborted &&
      navIdentityRef.current === originNav &&
      requestIdRef.current === reqId;

    try {
      const result = await apiStudioCheckQuotations(
        projectId,
        buildDraftRequestFields(selectedDraft),
        controller.signal,
      );
      if (!stillCurrent()) return;
      setReport(result.report);
      setFootnoteReport(result.footnote_report);
      setAcknowledgments(result.acknowledgments);
      setAcksUnavailable(result.acknowledgments_unavailable);
      setAcksError(result.acknowledgments_error);
      setFootnoteAcknowledgments(result.footnote_acknowledgments);
      setFootnoteAcksUnavailable(result.footnote_acknowledgments_unavailable);
      setFootnoteAcksError(result.footnote_acknowledgments_error);
      mergeCachedStudioFields({
        acknowledgments: result.acknowledgments,
        acknowledgments_unavailable: result.acknowledgments_unavailable,
        acknowledgments_error: result.acknowledgments_error,
        footnote_acknowledgments: result.footnote_acknowledgments,
        footnote_acknowledgments_unavailable: result.footnote_acknowledgments_unavailable,
        footnote_acknowledgments_error: result.footnote_acknowledgments_error,
      });
      announce(result.message, '');
    } catch (caught) {
      if (isAbortError(caught, controller.signal)) return;
      if (!stillCurrent()) return;
      announce(
        '',
        caught instanceof Error
          ? caught.message
          : 'The quotation and footnote check could not finish. Please try again.',
      );
    } finally {
      if (abortRef.current === controller) abortRef.current = null;
      if (requestIdRef.current === reqId) {
        setBusyState(null);
      }
    }
  }

  const canSaveSnapshot =
    !archived && workRecordEnabled && workRecordValid && !workRecordVerificationUnavailable;

  async function handleSaveSnapshot(event: FormEvent) {
    event.preventDefault();
    if (busyRef.current) return;
    if (readingFileRef.current) {
      announce('Waiting for the selected draft file to finish loading.', '');
      return;
    }
    if (!selectedDraft) {
      announce('', 'Bring in a .docx, .md, or .txt draft before saving a draft snapshot.');
      return;
    }
    if (!canSaveSnapshot) {
      announce(
        '',
        'Draft snapshots cannot be saved while this project is archived, paused, or unverified.',
      );
      return;
    }

    const clientReqId = snapshotReqIdRef.current ?? makeClientRequestId('stdsnap');
    snapshotReqIdRef.current = clientReqId;
    const submittedNote = snapshotNote;

    setBusyState('snapshot');
    announce(`Saving private draft snapshot for “${selectedDraft.filename}”…`, '');

    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    const reqId = ++requestIdRef.current;
    const originNav = navIdentityRef.current;
    const stillCurrent = () =>
      mountedRef.current &&
      !controller.signal.aborted &&
      navIdentityRef.current === originNav &&
      requestIdRef.current === reqId;

    const fields: Fields = {
      ...buildDraftRequestFields(selectedDraft),
      note: submittedNote.trim(),
      request_id: clientReqId,
    };

    try {
      const result = await apiStudioSaveSnapshot(projectId, fields, controller.signal);
      if (!stillCurrent()) return;
      snapshotReqIdRef.current = null;
      if (!result.refresh_failed) {
        setDraftSnapshots(result.draft_snapshots);
        mergeCachedStudioFields({ draft_snapshots: result.draft_snapshots });
      }
      setSnapshotNote((cur) => (cur === submittedNote ? '' : cur));
      announce(result.message, '');
    } catch (caught) {
      if (isAbortError(caught, controller.signal)) return;
      if (!stillCurrent()) return;
      announce(
        '',
        caught instanceof Error
          ? caught.message
          : 'Could not save the draft snapshot. Please try again.',
      );
    } finally {
      if (abortRef.current === controller) abortRef.current = null;
      if (requestIdRef.current === reqId) {
        setBusyState(null);
      }
    }
  }

  async function handleAcknowledge(
    item: JsonObject,
    reason: string,
    clientReqId: string,
  ): Promise<boolean> {
    if (busyRef.current) return false;
    setBusyState('ack');
    cancelFrames();
    setStatusMessage('');
    setErrorMessage('');

    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    const reqId = ++requestIdRef.current;
    const originNav = navIdentityRef.current;
    const stillCurrent = () =>
      mountedRef.current &&
      !controller.signal.aborted &&
      navIdentityRef.current === originNav &&
      requestIdRef.current === reqId;

    const itemId = text(item.item_id);
    const srcMatch = object(item.source_match);
    const fields: Fields = {
      quote_text: text(item.quote_text),
      quote_sha256: text(item.quote_sha256),
      cited_locator: text(item.cited_locator_display),
      locator_sha256: text(item.locator_sha256),
      issue_status: text(item.status),
      reason,
      draft_label: text(item.draft_location),
      source_work_id: text(srcMatch.work_id),
      source_passage_id: text(srcMatch.passage_id),
      request_id: clientReqId,
    };

    try {
      const res = await apiQuotationAck(
        `/api/projects/${encodeURIComponent(projectId)}/quotation-check/acknowledge`,
        fields,
        controller.signal,
      );
      if (!stillCurrent()) return false;
      pendingFocusTargetRef.current = `reopen:${itemId}`;
      setAcknowledgments(res.acknowledgments);
      setAcksUnavailable(false);
      setAcksError('');
      setReport((prev) => applyAckUpdateToReport(prev, res.acknowledgments));
      mergeCachedStudioFields({
        acknowledgments: res.acknowledgments,
        acknowledgments_unavailable: false,
        acknowledgments_error: '',
      });
      announce(res.message, '');
      return true;
    } catch (caught) {
      if (isAbortError(caught, controller.signal)) return false;
      if (!stillCurrent()) return false;
      announce('', caught instanceof Error ? caught.message : 'Could not record acknowledgment.');
      return false;
    } finally {
      if (abortRef.current === controller) abortRef.current = null;
      if (requestIdRef.current === reqId) {
        setBusyState(null);
      }
    }
  }

  async function handleRevoke(ackId: string, itemId: string, clientReqId: string): Promise<void> {
    if (busyRef.current) return;
    setBusyState('revoke');
    cancelFrames();
    setStatusMessage('');
    setErrorMessage('');

    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    const reqId = ++requestIdRef.current;
    const originNav = navIdentityRef.current;
    const stillCurrent = () =>
      mountedRef.current &&
      !controller.signal.aborted &&
      navIdentityRef.current === originNav &&
      requestIdRef.current === reqId;

    try {
      const res = await apiQuotationAck(
        `/api/projects/${encodeURIComponent(projectId)}/quotation-check/revoke`,
        {
          acknowledgment_id: ackId,
          request_id: clientReqId,
        },
        controller.signal,
      );
      if (!stillCurrent()) return;
      pendingFocusTargetRef.current = itemId ? `ack-open:${itemId}` : 'acks-heading';
      setAcknowledgments(res.acknowledgments);
      setAcksUnavailable(false);
      setAcksError('');
      setReport((prev) => applyAckUpdateToReport(prev, res.acknowledgments));
      mergeCachedStudioFields({
        acknowledgments: res.acknowledgments,
        acknowledgments_unavailable: false,
        acknowledgments_error: '',
      });
      announce(res.message, '');
    } catch (caught) {
      if (isAbortError(caught, controller.signal)) return;
      if (!stillCurrent()) return;
      announce('', caught instanceof Error ? caught.message : 'Could not reopen discrepancy.');
    } finally {
      if (abortRef.current === controller) abortRef.current = null;
      if (requestIdRef.current === reqId) {
        setBusyState(null);
      }
    }
  }

  async function handleAckFootnote(
    item: JsonObject,
    reason: string,
    clientReqId: string,
  ): Promise<boolean> {
    if (busyRef.current) return false;
    setBusyState('ack');
    cancelFrames();
    setStatusMessage('');
    setErrorMessage('');

    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    const reqId = ++requestIdRef.current;
    const originNav = navIdentityRef.current;
    const stillCurrent = () =>
      mountedRef.current &&
      !controller.signal.aborted &&
      navIdentityRef.current === originNav &&
      requestIdRef.current === reqId;

    const itemId = text(item.item_id);
    const noteLabel = text(item.note_label, 'Footnote');
    const statusLabel = text(item.status_label, text(item.status));
    const fields: Fields = {
      finding_kind: text(item.finding_kind),
      target_key: text(item.target_key),
      target_sha256: text(item.target_sha256),
      reason,
      finding_label: `${noteLabel} — ${statusLabel}`,
      request_id: clientReqId,
    };

    try {
      const res = await apiQuotationAck(
        `/api/projects/${encodeURIComponent(projectId)}/work-record/pre-submission-check/acknowledge`,
        fields,
        controller.signal,
      );
      if (!stillCurrent()) return false;
      const fnAcks = filterFootnoteAcknowledgments(res.acknowledgments);
      pendingFocusTargetRef.current = `fn-reopen:${itemId}`;
      setFootnoteAcknowledgments(fnAcks);
      setFootnoteAcksUnavailable(false);
      setFootnoteAcksError('');
      setFootnoteReport((prev) => applyFootnoteAckUpdateToReport(prev, fnAcks));
      mergeCachedStudioFields({
        footnote_acknowledgments: fnAcks,
        footnote_acknowledgments_unavailable: false,
        footnote_acknowledgments_error: '',
      });
      announce(res.message, '');
      return true;
    } catch (caught) {
      if (isAbortError(caught, controller.signal)) return false;
      if (!stillCurrent()) return false;
      announce(
        '',
        caught instanceof Error ? caught.message : 'Could not record footnote acknowledgment.',
      );
      return false;
    } finally {
      if (abortRef.current === controller) abortRef.current = null;
      if (requestIdRef.current === reqId) {
        setBusyState(null);
      }
    }
  }

  async function handleRevokeFootnote(
    ackId: string,
    itemId: string,
    clientReqId: string,
  ): Promise<void> {
    if (busyRef.current) return;
    setBusyState('revoke');
    cancelFrames();
    setStatusMessage('');
    setErrorMessage('');

    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    const reqId = ++requestIdRef.current;
    const originNav = navIdentityRef.current;
    const stillCurrent = () =>
      mountedRef.current &&
      !controller.signal.aborted &&
      navIdentityRef.current === originNav &&
      requestIdRef.current === reqId;

    try {
      const res = await apiQuotationAck(
        `/api/projects/${encodeURIComponent(projectId)}/work-record/pre-submission-check/revoke`,
        {
          acknowledgment_id: ackId,
          request_id: clientReqId,
        },
        controller.signal,
      );
      if (!stillCurrent()) return;
      const fnAcks = filterFootnoteAcknowledgments(res.acknowledgments);
      pendingFocusTargetRef.current = itemId ? `fn-ack-open:${itemId}` : 'fn-acks-heading';
      setFootnoteAcknowledgments(fnAcks);
      setFootnoteAcksUnavailable(false);
      setFootnoteAcksError('');
      setFootnoteReport((prev) => applyFootnoteAckUpdateToReport(prev, fnAcks));
      mergeCachedStudioFields({
        footnote_acknowledgments: fnAcks,
        footnote_acknowledgments_unavailable: false,
        footnote_acknowledgments_error: '',
      });
      announce(res.message, '');
    } catch (caught) {
      if (isAbortError(caught, controller.signal)) return;
      if (!stillCurrent()) return;
      announce('', caught instanceof Error ? caught.message : 'Could not reopen footnote finding.');
    } finally {
      if (abortRef.current === controller) abortRef.current = null;
      if (requestIdRef.current === reqId) {
        setBusyState(null);
      }
    }
  }

  async function handleRunProofread(event: FormEvent) {
    event.preventDefault();
    if (busyRef.current) return;
    if (readingFileRef.current) {
      announce('Waiting for the selected draft file to finish loading.', '');
      return;
    }
    if (!selectedDraft) {
      announce('', 'Bring in a .docx, .md, or .txt draft before running an AI proofreading pass.');
      return;
    }
    if (archived) {
      announce('', 'Proofreading passes cannot be run on an archived project.');
      return;
    }
    if (!blockedAiRule && !canSaveSnapshot) {
      announce(
        '',
        'In-app proofreading requires an active, verified project work record so every proposal and snapshot is recorded.',
      );
      return;
    }

    const clientReqId = proofreadReqIdRef.current ?? makeClientRequestId('stdpr');
    proofreadReqIdRef.current = clientReqId;
    const submittedNote = proofreadNote;
    const submittedLevel = proofreadLevel;

    setBusyState('proofread');
    setProofreadWarnings([]);
    setDecisionRefreshNotice('');
    announce(
      `Checking quotations and running ${humanize(submittedLevel)} proofreading pass on “${selectedDraft.filename}”…`,
      '',
    );

    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    const reqId = ++requestIdRef.current;
    const originNav = navIdentityRef.current;
    const stillCurrent = () =>
      mountedRef.current &&
      !controller.signal.aborted &&
      navIdentityRef.current === originNav &&
      requestIdRef.current === reqId;

    const fields: Fields = {
      ...buildDraftRequestFields(selectedDraft),
      level: submittedLevel,
      note: submittedNote.trim(),
      request_id: clientReqId,
    };

    try {
      const result = await apiStudioProofread(projectId, fields, controller.signal);
      if (!stillCurrent()) return;
      proofreadReqIdRef.current = null;
      if (!result.refresh_failed) {
        setDraftSnapshots(result.draft_snapshots);
        setProofreadingPasses(result.proofreading_passes);
        mergeCachedStudioFields({
          draft_snapshots: result.draft_snapshots,
          proofreading_passes: result.proofreading_passes,
        });
      } else if (Object.keys(result.proofread_pass).length > 0) {
        setProofreadingPasses((prev) => {
          const next = prev.filter((item) => text(item.pass_id) !== result.pass_id);
          return [result.proofread_pass, ...next];
        });
      }
      setProofreadNote((cur) => (cur === submittedNote ? '' : cur));
      setProofreadWarnings(result.warnings);
      if (result.pass_id) {
        setActiveReviewPassId(result.pass_id);
        setRawReconcilePassId(result.pass_id);
        pendingFocusTargetRef.current = 'review-heading';
      }
      const warningAnnouncement =
        result.warnings.length > 0
          ? ` ${result.warnings.length} ${result.warnings.length === 1 ? 'notice' : 'notices'} listed below.`
          : '';
      announce(`${result.message}${warningAnnouncement}`, '');
    } catch (caught) {
      if (isAbortError(caught, controller.signal)) return;
      if (!stillCurrent()) return;
      if (caught instanceof ApiError && caught.status >= 400 && caught.status < 500) {
        proofreadReqIdRef.current = null;
      }
      announce(
        '',
        caught instanceof Error
          ? caught.message
          : 'Could not run the proofreading pass. Please try again.',
      );
    } finally {
      if (abortRef.current === controller) abortRef.current = null;
      if (requestIdRef.current === reqId) {
        setBusyState(null);
      }
    }
  }

  async function handleRecordProofreadDecision(
    input: StudioReviewDecisionInput,
  ): Promise<JsonObject | null> {
    if (busyRef.current) return null;
    if (!canSaveSnapshot) {
      announce(
        '',
        'Review decisions cannot be recorded while this project is archived, paused, or unverified.',
      );
      return null;
    }

    setBusyState('decision');
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    const reqId = ++requestIdRef.current;
    const originNav = navIdentityRef.current;
    const stillCurrent = () =>
      mountedRef.current &&
      !controller.signal.aborted &&
      navIdentityRef.current === originNav &&
      requestIdRef.current === reqId;

    const fields: Fields = {
      pass_id: input.passId,
      decision: input.decision,
      request_id: makeClientRequestId('stddec'),
    };
    if (input.editId) fields.edit_id = input.editId;
    if (input.commentId) fields.comment_id = input.commentId;

    try {
      const result = await apiStudioProofreadDecision(projectId, fields, controller.signal);
      if (!stillCurrent()) return null;
      if (!result.refresh_failed && result.proofreading_passes.length > 0) {
        setDecisionRefreshNotice('');
        setProofreadingPasses(result.proofreading_passes);
        mergeCachedStudioFields({ proofreading_passes: result.proofreading_passes });
        return Object.keys(result.proofread_pass).length > 0 ? result.proofread_pass : null;
      }
      if (Object.keys(result.proofread_pass).length > 0) {
        setDecisionRefreshNotice(
          result.refresh_failed
            ? 'Your review decision was saved, but the full passes list could not be refreshed. Reload the page if needed.'
            : '',
        );
        setProofreadingPasses((prev) =>
          prev.map((item) => (text(item.pass_id) === input.passId ? result.proofread_pass : item)),
        );
        return result.proofread_pass;
      }
      // Server committed the decision with refresh_failed=true and an empty pass payload.
      // Apply the committed decision locally so the card advances cleanly and never looks undecided.
      const existingPass = proofreadingPasses.find((item) => text(item.pass_id) === input.passId);
      const reloadGuidance = `${result.message} Reload the page if the passes list did not refresh.`;
      setDecisionRefreshNotice(reloadGuidance);
      if (!existingPass) {
        announce(reloadGuidance, '');
        return null;
      }
      const entryId = text(result.entry.entry_id);
      const entryTimestamp = text(result.entry.timestamp);
      const updatedEdits = records(existingPass.edits).map((edit) => {
        if (!input.editId || text(edit.edit_id) !== input.editId) return edit;
        return {
          ...edit,
          review_decision: input.decision,
          review_decision_at: entryTimestamp,
          review_decision_entry_id: entryId,
        };
      });
      const updatedComments = records(existingPass.comments).map((comment) => {
        if (!input.commentId || text(comment.comment_id) !== input.commentId) return comment;
        return {
          ...comment,
          reviewed: true,
          reviewed_at: entryTimestamp,
          reviewed_entry_id: entryId,
        };
      });
      const editsDecided = updatedEdits.filter((e) => {
        const d = text(e.review_decision);
        return d === 'accepted' || d === 'rejected' || d === 'rewrite';
      }).length;
      const notesReviewed = updatedComments.filter((c) => c.reviewed === true).length;
      const totalItems = updatedEdits.length + updatedComments.length;
      const decidedItems = editsDecided + notesReviewed;
      let nextUndecidedIndex: number | null = null;
      for (let idx = 0; idx < updatedEdits.length; idx += 1) {
        const d = text(updatedEdits[idx].review_decision);
        if (d !== 'accepted' && d !== 'rejected' && d !== 'rewrite') {
          nextUndecidedIndex = idx;
          break;
        }
      }
      if (nextUndecidedIndex === null) {
        for (let idx = 0; idx < updatedComments.length; idx += 1) {
          if (updatedComments[idx].reviewed !== true) {
            nextUndecidedIndex = updatedEdits.length + idx;
            break;
          }
        }
      }
      const optimisticPass: JsonObject = {
        ...existingPass,
        edits: updatedEdits,
        comments: updatedComments,
        review_progress: {
          total_items: totalItems,
          decided_items: decidedItems,
          remaining_items: totalItems - decidedItems,
          edits_total: updatedEdits.length,
          edits_decided: editsDecided,
          edits_remaining: updatedEdits.length - editsDecided,
          notes_total: updatedComments.length,
          notes_reviewed: notesReviewed,
          notes_remaining: updatedComments.length - notesReviewed,
          next_undecided_index: nextUndecidedIndex,
          completed: totalItems > 0 && decidedItems === totalItems,
        },
      };
      setProofreadingPasses((prev) =>
        prev.map((item) => (text(item.pass_id) === input.passId ? optimisticPass : item)),
      );
      return optimisticPass;
    } catch (caught) {
      if (isAbortError(caught, controller.signal)) return null;
      if (!stillCurrent()) return null;
      announce(
        '',
        caught instanceof Error
          ? caught.message
          : 'Could not record the review decision. Please try again.',
      );
      return null;
    } finally {
      if (abortRef.current === controller) abortRef.current = null;
      if (requestIdRef.current === reqId) {
        setBusyState(null);
      }
    }
  }

  async function handleReconcileFinalDraft(event: FormEvent) {
    event.preventDefault();
    if (busyRef.current) return;
    if (readingFileRef.current) {
      announce('Waiting for the selected draft file to finish loading.', '');
      return;
    }
    if (!selectedDraft) {
      announce('', 'Bring in your exported final draft before reconciling against a pass.');
      return;
    }
    if (!canSaveSnapshot) {
      announce(
        '',
        'Final draft reconciliation cannot run while this project is archived, paused, or unverified.',
      );
      return;
    }
    const targetPassId = selectedReconcilePassId;
    if (!targetPassId) {
      announce('', 'Choose a proofreading pass to reconcile against.');
      return;
    }

    const clientReqId = reconcileReqIdRef.current ?? makeClientRequestId('stdrec');
    reconcileReqIdRef.current = clientReqId;

    setBusyState('reconcile');
    announce(
      `Reconciling “${selectedDraft.filename}” against proofreading pass ${targetPassId}…`,
      '',
    );

    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    const reqId = ++requestIdRef.current;
    const originNav = navIdentityRef.current;
    const stillCurrent = () =>
      mountedRef.current &&
      !controller.signal.aborted &&
      navIdentityRef.current === originNav &&
      requestIdRef.current === reqId;

    const fields: Fields = {
      ...buildDraftRequestFields(selectedDraft),
      pass_id: targetPassId,
      request_id: clientReqId,
    };

    try {
      const result = await apiStudioReconcileProofread(projectId, fields, controller.signal);
      if (!stillCurrent()) return;
      reconcileReqIdRef.current = null;
      if (!result.refresh_failed) {
        setProofreadingPasses(result.proofreading_passes);
        mergeCachedStudioFields({ proofreading_passes: result.proofreading_passes });
      }
      announce(result.message, '');
    } catch (caught) {
      if (isAbortError(caught, controller.signal)) return;
      if (!stillCurrent()) return;
      if (caught instanceof ApiError && caught.status >= 400 && caught.status < 500) {
        reconcileReqIdRef.current = null;
      }
      announce(
        '',
        caught instanceof Error
          ? caught.message
          : 'Could not reconcile the exported draft. Please try again.',
      );
    } finally {
      if (abortRef.current === controller) abortRef.current = null;
      if (requestIdRef.current === reqId) {
        setBusyState(null);
      }
    }
  }

  async function handleConfirmProofread(
    passId: string,
    confirmScopeKey: string,
    targetEdits: JsonObject[],
    displayedDraftSha256: string,
  ) {
    if (busyRef.current) return;
    if (!canSaveSnapshot) {
      announce(
        '',
        'Editorial confirmations cannot be recorded while this project is archived, paused, or unverified.',
      );
      return;
    }
    const decisionsMap: Record<string, string> = {};
    for (let idx = 0; idx < targetEdits.length; idx += 1) {
      const edit = targetEdits[idx];
      const editId = text(edit.edit_id, `edit_${idx + 1}`);
      const key = `${confirmScopeKey}::${editId}`;
      const rawCls = text(edit.classification);
      const defaultChoice =
        rawCls === 'adopted' || rawCls === 'rejected' || rawCls === 'rewritten' ? rawCls : '';
      const chosen = (confirmChoices[key] ?? defaultChoice).trim();
      if (chosen) {
        decisionsMap[editId] = chosen;
      }
    }
    if (Object.keys(decisionsMap).length === 0) {
      announce(
        '',
        'Select Adopted, Rejected, or Rewritten for at least one edit before confirming.',
      );
      return;
    }

    const clientReqId =
      confirmReqIdByPassRef.current[confirmScopeKey] ?? makeClientRequestId('stdconf');
    confirmReqIdByPassRef.current[confirmScopeKey] = clientReqId;
    const submittedPassNote = confirmPassNotes[passId] ?? '';

    setBusyState('confirm');
    announce(`Recording author confirmation for pass ${passId}…`, '');

    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    const reqId = ++requestIdRef.current;
    const originNav = navIdentityRef.current;
    const stillCurrent = () =>
      mountedRef.current &&
      !controller.signal.aborted &&
      navIdentityRef.current === originNav &&
      requestIdRef.current === reqId;

    const confirmFields: Fields = {
      pass_id: passId,
      decisions_json: JSON.stringify(decisionsMap),
      note: submittedPassNote.trim(),
      request_id: clientReqId,
    };
    if (displayedDraftSha256) {
      confirmFields.checked_draft_sha256 = displayedDraftSha256;
    }

    try {
      const result = await apiStudioConfirmProofread(projectId, confirmFields, controller.signal);
      if (!stillCurrent()) return;
      delete confirmReqIdByPassRef.current[confirmScopeKey];
      if (!result.refresh_failed) {
        setProofreadingPasses(result.proofreading_passes);
        mergeCachedStudioFields({ proofreading_passes: result.proofreading_passes });
      }
      setConfirmChoices((prev) => {
        const next = { ...prev };
        const prefix = `${confirmScopeKey}::`;
        for (const k of Object.keys(next)) {
          if (k.startsWith(prefix)) delete next[k];
        }
        return next;
      });
      setConfirmPassNotes((prev) => {
        if ((prev[passId] ?? '') !== submittedPassNote) return prev;
        const next = { ...prev };
        delete next[passId];
        return next;
      });
      announce(result.message, '');
    } catch (caught) {
      if (isAbortError(caught, controller.signal)) return;
      if (!stillCurrent()) return;
      if (caught instanceof ApiError && caught.status >= 400 && caught.status < 500) {
        delete confirmReqIdByPassRef.current[confirmScopeKey];
      }
      announce(
        '',
        caught instanceof Error
          ? caught.message
          : 'Could not record editorial confirmation. Please try again.',
      );
    } finally {
      if (abortRef.current === controller) abortRef.current = null;
      if (requestIdRef.current === reqId) {
        setBusyState(null);
      }
    }
  }

  const isBusy = busyAction !== null;
  const isTampered = !workRecordValid && !workRecordVerificationUnavailable;
  const projectHref = `/projects/${encodeURIComponent(projectId)}`;

  const assistantEnabled = assistantStatus.enabled === true;
  const assistantProviderLabel = text(
    assistantStatus.provider_display_name,
    humanize(text(assistantStatus.provider, 'openai')),
  );
  const carefulModelLabel = text(assistantStatus.careful_model_label, 'Careful');
  const everydayModelLabel = text(assistantStatus.everyday_model_label, 'Everyday');
  const rawCarefulMultiple = assistantStatus.careful_relative_cost_multiple;
  const carefulMultiple =
    typeof rawCarefulMultiple === 'string' &&
    rawCarefulMultiple.trim().length > 0 &&
    Number.isFinite(Number(rawCarefulMultiple)) &&
    Number(rawCarefulMultiple) > 0
      ? rawCarefulMultiple.trim()
      : typeof rawCarefulMultiple === 'number' &&
          Number.isFinite(rawCarefulMultiple) &&
          rawCarefulMultiple > 0
        ? String(rawCarefulMultiple)
        : null;
  const customModelActive = assistantStatus.custom_model_active === true;
  const customModelId = text(assistantStatus.custom_model_id);
  const budgetAccepted = assistantStatus.budget_accepted;
  const budgetAtLimit = assistantStatus.budget_at_limit === true;
  const budgetSummaryText = text(assistantStatus.budget_summary_text);

  const citationStyleName = citationStyleProfile ? text(citationStyleProfile.name) : '';
  const citationStyleLinks = citationStyleProfile
    ? records(citationStyleProfile.official_rule_links).filter((item) =>
        isSafeHttpsUrl(text(item.url)),
      )
    : [];

  const passIds = proofreadingPasses.map((item) => text(item.pass_id)).filter(Boolean);
  const selectedReconcilePassId =
    rawReconcilePassId && passIds.includes(rawReconcilePassId)
      ? rawReconcilePassId
      : activeReviewPassId && passIds.includes(activeReviewPassId)
        ? activeReviewPassId
        : (passIds[0] ?? '');

  const activeReviewPass = activeReviewPassId
    ? (proofreadingPasses.find((item) => text(item.pass_id) === activeReviewPassId) ?? null)
    : null;
  const activeReviewPassWarnings = activeReviewPass ? strings(activeReviewPass.warnings) : [];
  const unshownProofreadWarnings = proofreadWarnings.filter(
    (warning) => !activeReviewPassWarnings.includes(warning),
  );

  const resumablePass = !activeReviewPass
    ? (proofreadingPasses.find((item) => {
        const progress = getPassReviewProgress(item);
        return progress.total > 0 && progress.remaining > 0 && item.incomplete_batch !== true;
      }) ?? null)
    : null;
  const resumableProgress = resumablePass ? getPassReviewProgress(resumablePass) : null;

  return (
    <div className="studio-page">
      <p className="breadcrumb">
        <Link to="/projects">Courses &amp; projects</Link> /{' '}
        <Link to={projectHref}>{projectTitle}</Link> / Check &amp; Proofread Studio
      </p>

      <section className="page-intro">
        <p className="eyebrow">Check &amp; Proofread Studio</p>
        <h1>Check &amp; Proofread Studio</h1>
        <p className="lede">
          Bring in an exported <code>.docx</code> or <code>.md</code> draft for{' '}
          <strong>{projectTitle}</strong> to run a local quotation check and footnote
          bibliographic-fact check against your library, save a private draft snapshot, run an
          optional in-app proofreading pass with Withheld quotations, review proposals one at a
          time, and reconcile your final exported draft. Quotation checks, footnote checks,
          snapshots, and diff reconciliation always stay on this computer; only an explicitly
          requested AI proofreading pass sends sanitized text to your configured AI provider.
        </p>
        <div className="studio-intro-badges">
          {archived ? <span className="status-badge">Archived project</span> : null}
          {!workRecordEnabled ? (
            <span className="status-badge">Work record paused</span>
          ) : workRecordVerificationUnavailable ? (
            <span className="status-badge">Work record verification unavailable</span>
          ) : !workRecordValid ? (
            <span className="status-badge">Work record integrity issue</span>
          ) : null}
        </div>
        <p className="hint">
          <Link to={projectHref}>Back to {projectTitle}</Link> ·{' '}
          <Link to={`${projectHref}/quotation-check`}>Standalone quotation check</Link>
        </p>
      </section>

      <LiveRegions status={statusMessage} error={errorMessage} />

      {blockedAiRule ? (
        <aside className="notice policy-box studio-policy-notice">
          <p>
            <strong>Project AI policy note:</strong> rule <code>{blockedAiRule}</code> is active on
            this project. In-app AI proofreading is blocked in code and any attempt is recorded as a
            policy refusal. Local quotation checks, author draft snapshots, proposal review, and
            diff reconciliation remain available.
          </p>
        </aside>
      ) : null}

      {resumablePass && resumableProgress ? (
        <aside
          className="notice studio-resume-banner"
          aria-labelledby="studio-resume-banner-heading"
        >
          <p id="studio-resume-banner-heading">
            <strong>Unfinished proofreading review:</strong> Pass{' '}
            <code>{text(resumablePass.pass_id)}</code> ({text(resumablePass.filename, 'draft')}) has{' '}
            {resumableProgress.remaining} of {resumableProgress.total} review{' '}
            {resumableProgress.total === 1 ? 'item' : 'items'} remaining (
            {resumableProgress.decided} decided).
          </p>
          <div className="form-actions">
            <button
              type="button"
              onClick={() => {
                setActiveReviewPassId(text(resumablePass.pass_id));
                pendingFocusTargetRef.current = 'review-heading';
              }}
            >
              {resumableProgress.decided > 0
                ? `Resume review (${resumableProgress.remaining} remaining)`
                : `Review proposals (${resumableProgress.total})`}
            </button>
          </div>
        </aside>
      ) : null}

      <section
        className="projects-section studio-intake-section"
        aria-labelledby="studio-draft-intake-heading"
      >
        <h2 id="studio-draft-intake-heading">Bring in your draft</h2>

        <div className="studio-intake-grid">
          <div
            className={`studio-dropzone${dragActive ? ' studio-dropzone--active' : ''}`}
            onDragEnter={handleDragEnter}
            onDragOver={handleDragOver}
            onDragLeave={handleDragLeave}
            onDrop={handleDrop}
            aria-describedby="studio-dropzone-help"
          >
            <h3>Drop or choose a file</h3>
            <p id="studio-dropzone-help" className="hint">
              Drop an exported <code>.docx</code> or <code>.md</code> draft here, or use the file
              picker below with keyboard or pointer. Limits match quotation upload rules: up to{' '}
              {formatBytes(docxLimit)} for <code>.docx</code> and {formatBytes(textLimit)} for{' '}
              <code>.md</code> or <code>.txt</code>.
            </p>
            <div className="studio-file-picker">
              <label htmlFor="studio-draft-file">Choose a draft file (.docx, .md, or .txt)</label>
              <input
                ref={fileInputRef}
                id="studio-draft-file"
                type="file"
                accept=".docx,.md,.markdown,.txt"
                onChange={handleFileChange}
              />
            </div>
            {dragActive ? (
              <p className="studio-drop-cue" aria-hidden="true">
                Release to load this draft file
              </p>
            ) : null}
          </div>

          <div className="studio-downloads-panel">
            <h3>Latest draft in Downloads</h3>
            <p className="hint">
              Find the newest <code>.docx</code> or <code>.md</code> export in your Downloads folder
              and review its name and modified time before using it. On macOS, the system may ask
              permission to read Downloads; if you decline, use the drop zone or file picker
              instead.
            </p>
            <div className="form-actions">
              <button
                ref={downloadsBtnRef}
                type="button"
                className="secondary"
                aria-disabled={checkingDownloads}
                onClick={() => void handleFindLatestDownload()}
              >
                {checkingDownloads ? 'Checking Downloads…' : 'Latest draft in Downloads'}
              </button>
            </div>

            {downloadDiscovery ? (
              <div
                className={`studio-download-result${
                  downloadDiscovery.status === 'permission_denied'
                    ? ' studio-download-result--permission'
                    : ''
                }`}
              >
                {downloadDiscovery.status === 'found' && downloadDiscovery.candidate ? (
                  <>
                    <p>
                      <strong>{downloadDiscovery.candidate.filename}</strong>
                    </p>
                    <dl className="studio-draft-meta">
                      <div>
                        <dt>Format</dt>
                        <dd>{formatLabel(downloadDiscovery.candidate.draft_format)}</dd>
                      </div>
                      <div>
                        <dt>Modified</dt>
                        <dd>
                          <time dateTime={downloadDiscovery.candidate.modified_at}>
                            {formatDisplayTime(downloadDiscovery.candidate.modified_at)}
                          </time>{' '}
                          <span className="hint">({downloadDiscovery.candidate.modified_at})</span>
                        </dd>
                      </div>
                      <div>
                        <dt>Size</dt>
                        <dd>{formatBytes(downloadDiscovery.candidate.byte_size)}</dd>
                      </div>
                    </dl>
                    {downloadDiscovery.candidate.oversized ? (
                      <p className="notice review-error">
                        {downloadDiscovery.message} {downloadDiscovery.explanation}
                      </p>
                    ) : (
                      <p className="hint">{downloadDiscovery.explanation}</p>
                    )}
                    <div className="form-actions">
                      {!downloadDiscovery.candidate.oversized ? (
                        <button
                          type="button"
                          onClick={() => {
                            if (downloadDiscovery.candidate) {
                              handleConfirmDownloadCandidate(downloadDiscovery.candidate);
                            }
                          }}
                        >
                          Use this draft
                        </button>
                      ) : null}
                      <button
                        type="button"
                        className="secondary"
                        aria-disabled={checkingDownloads}
                        onClick={() => void handleFindLatestDownload()}
                      >
                        Check Downloads again
                      </button>
                      <button
                        type="button"
                        className="secondary"
                        onClick={() => {
                          pendingFocusTargetRef.current = 'downloads-btn';
                          setDownloadDiscovery(null);
                        }}
                      >
                        Dismiss
                      </button>
                    </div>
                  </>
                ) : (
                  <>
                    <p className="studio-download-status-title">
                      <strong>{downloadDiscovery.message}</strong>
                    </p>
                    {downloadDiscovery.explanation ? (
                      <p className="hint">{downloadDiscovery.explanation}</p>
                    ) : null}
                    <div className="form-actions">
                      <button
                        type="button"
                        className="secondary"
                        aria-disabled={checkingDownloads}
                        onClick={() => void handleFindLatestDownload()}
                      >
                        Try again
                      </button>
                      <button
                        type="button"
                        className="secondary"
                        onClick={() => {
                          pendingFocusTargetRef.current = 'downloads-btn';
                          setDownloadDiscovery(null);
                        }}
                      >
                        Dismiss
                      </button>
                    </div>
                  </>
                )}
              </div>
            ) : null}
          </div>
        </div>

        {selectedDraft ? (
          <div className="studio-selected-draft" aria-labelledby="studio-selected-draft-heading">
            <div className="studio-selected-header">
              <h3 id="studio-selected-draft-heading" ref={selectedDraftHeadingRef} tabIndex={-1}>
                Selected draft: {selectedDraft.filename}
              </h3>
              <span className="status-badge">{formatLabel(selectedDraft.draftFormat)}</span>
            </div>
            <dl className="studio-draft-meta">
              <div>
                <dt>Source</dt>
                <dd>
                  {selectedDraft.kind === 'downloads'
                    ? 'Latest draft in Downloads'
                    : selectedDraft.intakeMethod === 'drop'
                      ? 'Dropped into Studio'
                      : 'Chosen from file picker'}
                </dd>
              </div>
              <div>
                <dt>Size</dt>
                <dd>{formatBytes(selectedDraft.byteSize)}</dd>
              </div>
              {selectedDraft.modifiedAt ? (
                <div>
                  <dt>Modified</dt>
                  <dd>
                    <time dateTime={selectedDraft.modifiedAt}>
                      {formatDisplayTime(selectedDraft.modifiedAt)}
                    </time>
                  </dd>
                </div>
              ) : null}
            </dl>

            <div className="studio-draft-actions">
              <div className="form-actions">
                <button
                  type="button"
                  aria-disabled={isBusy || readingFile}
                  onClick={() => void handleRunQuotationCheck()}
                >
                  {busyAction === 'check'
                    ? 'Checking quotations & footnotes…'
                    : 'Check quotations & footnotes'}
                </button>
                <button
                  type="button"
                  className="secondary"
                  aria-disabled={isBusy && busyAction !== 'check'}
                  onClick={handleClearDraft}
                >
                  Clear draft
                </button>
              </div>

              <form className="studio-snapshot-form" onSubmit={(e) => void handleSaveSnapshot(e)}>
                <label htmlFor="studio-snapshot-note">
                  Snapshot note <span className="optional">(optional)</span>
                </label>
                <input
                  id="studio-snapshot-note"
                  type="text"
                  maxLength={2000}
                  value={snapshotNote}
                  onChange={(event) => {
                    snapshotReqIdRef.current = null;
                    setSnapshotNote(event.target.value);
                  }}
                  placeholder="e.g. Exported from Google Docs before proofreading"
                />
                {!canSaveSnapshot ? (
                  <p className="hint">
                    {archived
                      ? 'Draft snapshots cannot be saved on an archived project.'
                      : workRecordVerificationUnavailable
                        ? workRecordError ||
                          'Draft snapshots cannot be saved while work-record verification is unavailable.'
                        : !workRecordValid
                          ? workRecordError ||
                            'Draft snapshots cannot be saved while the work record has an integrity error.'
                          : 'Work-record recording is paused for this project. Enable the work record on the project page to save a draft snapshot.'}
                  </p>
                ) : (
                  <p className="hint">
                    Stores an exact private copy (<code>0o600</code>) in your local{' '}
                    <code>.library</code> snapshot archive and records a dated draft snapshot entry
                    in the project work record.
                  </p>
                )}
                <div className="form-actions">
                  <button
                    type="submit"
                    className="secondary"
                    aria-disabled={isBusy || readingFile || !canSaveSnapshot}
                  >
                    {busyAction === 'snapshot' ? 'Saving draft snapshot…' : 'Save draft snapshot'}
                  </button>
                </div>
              </form>

              <form
                className="studio-proofread-form"
                aria-labelledby="studio-proofread-form-heading"
                onSubmit={(e) => void handleRunProofread(e)}
              >
                <h4 id="studio-proofread-form-heading">In-app AI proofreading pass</h4>
                <p className="hint">
                  Takes a private draft snapshot, checks your draft against the library before
                  sending, and replaces any quotations from <strong>Local only</strong> sources with{' '}
                  <code>[Quotation N, kept on this computer]</code> placeholders (restored locally
                  in returned proposals). Proposals never edit inside quotations.
                </p>

                {citationStyleName ? (
                  <div className="studio-style-profile-box">
                    <p>
                      <strong>Active citation style profile:</strong> {citationStyleName}.
                      Citation-style checks appear as <strong>reviewable notes only</strong> — never
                      silent rewrites.
                    </p>
                    {citationStyleLinks.length > 0 ? (
                      <p className="hint">
                        Official references:{' '}
                        {citationStyleLinks.map((linkItem, idx) => (
                          <span key={text(linkItem.url)}>
                            {idx > 0 ? ' · ' : ''}
                            <a href={text(linkItem.url)} target="_blank" rel="noopener noreferrer">
                              {text(linkItem.title)} (opens in new tab)
                            </a>
                          </span>
                        ))}
                      </p>
                    ) : null}
                  </div>
                ) : null}

                <div className="studio-proofread-field">
                  <label htmlFor="studio-proofread-level">Model level for this pass</label>
                  <select
                    id="studio-proofread-level"
                    value={proofreadLevel}
                    onChange={(event) => {
                      const rawVal = event.target.value;
                      const next =
                        rawVal === 'everyday'
                          ? 'everyday'
                          : rawVal === 'custom' && customModelActive
                            ? 'custom'
                            : 'careful';
                      proofreadReqIdRef.current = null;
                      setProofreadLevel(next);
                    }}
                  >
                    <option value="careful">
                      Careful — {carefulModelLabel} (default for proofreading)
                    </option>
                    <option value="everyday">Everyday — {everydayModelLabel}</option>
                    {customModelActive && customModelId ? (
                      <option value="custom">Custom model — {customModelId}</option>
                    ) : null}
                  </select>
                  <p className="hint">
                    Provider: <strong>{assistantProviderLabel}</strong>
                    {customModelActive && customModelId ? (
                      <>
                        {' '}
                        · Custom model (<code>{customModelId}</code>) is available above;
                        proofreading defaults to Careful unless you choose Custom.
                      </>
                    ) : carefulMultiple !== null ? (
                      <>
                        {' '}
                        · Careful costs roughly {carefulMultiple}× Everyday per token and is the
                        default for proofreading.
                      </>
                    ) : null}
                  </p>
                </div>

                <div className="studio-proofread-field">
                  <label htmlFor="studio-proofread-note">
                    Proofreading pass note <span className="optional">(optional)</span>
                  </label>
                  <input
                    id="studio-proofread-note"
                    type="text"
                    maxLength={2000}
                    value={proofreadNote}
                    onChange={(event) => {
                      proofreadReqIdRef.current = null;
                      setProofreadNote(event.target.value);
                    }}
                    placeholder="e.g. Ready-to-submit mechanics and Chicago 18 check"
                  />
                </div>

                {blockedAiRule ? (
                  <p className="notice policy-box">
                    Blocked by Project AI policy rule <code>{blockedAiRule}</code>. Submitting will
                    record a policy refusal without sending any draft text.
                  </p>
                ) : !assistantEnabled ? (
                  <p className="hint">
                    The AI assistant is currently turned off.{' '}
                    <Link to="/settings/ai">Open AI assistant settings</Link> to connect a provider
                    and accept your spending limit before running a pass.
                  </p>
                ) : budgetAccepted === false ? (
                  <p className="hint">
                    Accept an assistant spending limit in{' '}
                    <Link to="/settings/ai">AI assistant settings</Link> before running a pass.
                  </p>
                ) : budgetAtLimit ? (
                  <p className="notice review-error">
                    Monthly assistant spending limit reached
                    {budgetSummaryText ? ` (${budgetSummaryText})` : ''}. Raise this month’s limit
                    in <Link to="/settings/ai">AI assistant settings</Link> before running a pass.
                  </p>
                ) : !canSaveSnapshot ? (
                  <p className="hint">
                    Enable and verify the project work record before running an in-app proofreading
                    pass so every AI revision and snapshot is recorded.
                  </p>
                ) : budgetSummaryText ? (
                  <p className="hint">
                    Assistant budget: {budgetSummaryText} (
                    <Link to="/settings/ai">AI assistant settings</Link>).
                  </p>
                ) : null}

                <div className="form-actions">
                  <button
                    type="submit"
                    aria-disabled={
                      isBusy || readingFile || archived || (!blockedAiRule && !canSaveSnapshot)
                    }
                  >
                    {busyAction === 'proofread'
                      ? 'Running proofreading pass…'
                      : 'Proofread with AI'}
                  </button>
                </div>
              </form>

              {proofreadingPasses.length > 0 && canSaveSnapshot ? (
                <form
                  className="studio-reconcile-form"
                  aria-labelledby="studio-reconcile-form-heading"
                  onSubmit={(e) => void handleReconcileFinalDraft(e)}
                >
                  <h4 id="studio-reconcile-form-heading">
                    Reconcile final exported draft against an earlier pass
                  </h4>
                  <p className="hint">
                    After editing in your writing app and bringing in the updated export above,
                    compare it locally against a recorded pass. Ambiguous matches stay provisional
                    until you confirm them.
                  </p>
                  <div className="studio-proofread-field">
                    <label htmlFor="studio-reconcile-pass">Proofreading pass to compare</label>
                    <select
                      id="studio-reconcile-pass"
                      value={selectedReconcilePassId}
                      onChange={(event) => {
                        reconcileReqIdRef.current = null;
                        setRawReconcilePassId(event.target.value);
                      }}
                    >
                      {proofreadingPasses.map((pass) => {
                        const pid = text(pass.pass_id);
                        return (
                          <option key={pid} value={pid}>
                            Pass {pid} — {text(pass.filename, 'draft')} (
                            {records(pass.edits).length} edits)
                          </option>
                        );
                      })}
                    </select>
                  </div>
                  <div className="form-actions">
                    <button
                      type="submit"
                      className="secondary"
                      aria-disabled={isBusy || readingFile || !selectedReconcilePassId}
                    >
                      {busyAction === 'reconcile'
                        ? 'Reconciling final draft…'
                        : 'Reconcile final draft'}
                    </button>
                  </div>
                </form>
              ) : null}
            </div>
          </div>
        ) : null}
      </section>

      {unshownProofreadWarnings.length > 0 ? (
        <aside className="notice policy-box" aria-labelledby="studio-proofread-warnings-heading">
          <h2 id="studio-proofread-warnings-heading">Proofreading pass notices</h2>
          <ul className="compact-list">
            {unshownProofreadWarnings.map((warning, idx) => (
              <li key={`${idx}-${warning}`}>{warning}</li>
            ))}
          </ul>
        </aside>
      ) : null}

      {decisionRefreshNotice ? (
        <aside className="notice policy-box" aria-label="Review refresh notice">
          <p>{decisionRefreshNotice}</p>
        </aside>
      ) : null}

      {activeReviewPass ? (
        <StudioProofreadReview
          pass={activeReviewPass}
          disabled={!canSaveSnapshot}
          busy={isBusy}
          onRecordDecision={handleRecordProofreadDecision}
          onAnnounce={announce}
          headingRef={reviewHeadingRef}
          onClose={() => {
            pendingFocusTargetRef.current = 'passes-heading';
            setActiveReviewPassId('');
            setProofreadWarnings([]);
          }}
        />
      ) : null}

      <section
        className="projects-section studio-quotation-section"
        aria-labelledby="studio-quotation-check-heading"
      >
        <h2 id="studio-quotation-check-heading">Quotation check</h2>
        {report ? (
          <div className="quotation-check-report">
            <h3 id="studio-qc-report-heading" ref={reportHeadingRef} tabIndex={-1}>
              Quotation check report — {text(report.draft_name, 'Draft')}
            </h3>
            <QuotationReportSummary
              report={report}
              archived={archived}
              busy={isBusy}
              onAcknowledge={handleAcknowledge}
              onRevoke={handleRevoke}
              buttonRef={registerButton}
              itemHeadingLevel={4}
            />
          </div>
        ) : (
          <p className="hint">
            Bring in a draft above and choose <strong>Check quotations &amp; footnotes</strong> to
            compare its quotations and citation locators against matched library copies.
          </p>
        )}

        <div className="studio-acks-subsection">
          <h3 id="studio-qc-acks-heading" ref={acksHeadingRef} tabIndex={-1}>
            Project discrepancy acknowledgments
          </h3>
          <p className="hint">
            Acknowledging a discrepancy records your editorial reason without verifying the
            quotation and automatically expires whenever the quoted text or cited locator changes.
          </p>
          <QuotationAcknowledgmentsList
            acknowledgments={acknowledgments}
            archived={archived}
            busy={isBusy}
            onRevoke={handleRevoke}
            unavailable={acksUnavailable}
            unavailableError={acksError}
          />
        </div>
      </section>

      <section
        className="projects-section studio-footnote-section"
        aria-labelledby="studio-footnote-check-heading"
      >
        <h2 id="studio-footnote-check-heading">Footnote bibliographic-fact check</h2>
        {footnoteReport ? (
          <div className="footnote-check-report">
            <h3 id="studio-fn-report-heading" ref={footnoteReportHeadingRef} tabIndex={-1}>
              Footnote check report — {text(footnoteReport.draft_name, 'Draft')}
            </h3>
            <p className="hint">
              Compares author (keeping editors and contributors distinct), title, year, and edition
              against the library copy actually quoted or cited. Book format differences alone
              (hardback, paperback, EPUB, PDF) are never reported as edition errors, and outside
              sources are reported as “Not checked: not in your library.”
            </p>
            <FootnoteReportSummary
              report={footnoteReport}
              archived={archived}
              busy={isBusy}
              onAcknowledge={handleAckFootnote}
              onRevoke={handleRevokeFootnote}
              buttonRef={registerButton}
              itemHeadingLevel={4}
            />
          </div>
        ) : (
          <p className="hint">
            Bring in a draft above and choose <strong>Check quotations &amp; footnotes</strong> to
            check footnote and endnote authors, titles, years, and editions against your library’s
            verified and recorded metadata.
          </p>
        )}

        <div className="studio-acks-subsection">
          <h3 id="studio-fn-acks-heading" ref={footnoteAcksHeadingRef} tabIndex={-1}>
            Project footnote-check acknowledgments
          </h3>
          <p className="hint">
            Acknowledging a footnote finding records your editorial reason without verifying the
            citation and automatically expires whenever the note text, check status, or recorded
            library metadata changes. Acknowledgments are shared with the Ready-to-submit check.
          </p>
          <FootnoteAcknowledgmentsList
            acknowledgments={footnoteAcknowledgments}
            archived={archived}
            busy={isBusy}
            onRevoke={handleRevokeFootnote}
            unavailable={footnoteAcksUnavailable}
            unavailableError={footnoteAcksError}
          />
        </div>
      </section>

      <section
        className="projects-section studio-snapshots-section"
        aria-labelledby="studio-snapshots-heading"
      >
        <h2 id="studio-snapshots-heading" ref={snapshotsHeadingRef} tabIndex={-1}>
          Saved draft snapshots ({draftSnapshots.length})
        </h2>
        <p className="hint">
          A draft snapshot records what a draft contained at a moment in time; it does not by itself
          prove that every word was unassisted.
        </p>
        {workRecordVerificationUnavailable ? (
          <p className="notice review-error">
            {workRecordError ||
              'Saved draft snapshots cannot be listed while work-record verification is unavailable. Reload the page to try again.'}
          </p>
        ) : (
          <>
            {isTampered ? (
              <aside className="notice review-error studio-integrity-warning" role="note">
                <p>
                  <strong>Work-record integrity warning:</strong>{' '}
                  {workRecordError ||
                    'Hash-chain or archive verification failed for this project work record.'}{' '}
                  The saved draft snapshots listed below are unverified and may have been altered
                  outside the library.
                </p>
              </aside>
            ) : null}
            {draftSnapshots.length > 0 ? (
              <ol className="studio-snapshot-list">
                {draftSnapshots.map((snap, idx) => {
                  const entryId = text(snap.entry_id, `snap_entry_${idx + 1}`);
                  const snapId = text(snap.snapshot_id);
                  const rawFilename = text(snap.filename);
                  const summary = text(snap.summary);
                  const managedArchive = snap.managed_snapshot_archive === true;
                  const displayTitle = rawFilename || summary || 'External draft snapshot record';
                  const fmt = text(snap.draft_format);
                  const capturedAt = text(snap.captured_at, text(snap.timestamp));
                  const passId = text(snap.pass_id);
                  const sourceOrigin = text(snap.source_origin);
                  const note = text(snap.note);
                  const scopeDisplay = formatSnapshotScope(snap);
                  return (
                    <li key={entryId}>
                      <article className="project-card studio-snapshot-card">
                        <div className="project-card-header">
                          <h3>{displayTitle}</h3>
                          {fmt ? <span className="status-badge">{fmt.toUpperCase()}</span> : null}
                          {passId ? (
                            <span className="status-badge">Linked to pass {passId}</span>
                          ) : managedArchive ? (
                            <span className="status-badge">Standalone snapshot</span>
                          ) : (
                            <span className="status-badge">External snapshot record</span>
                          )}
                        </div>
                        {!managedArchive && summary && rawFilename ? (
                          <p className="hint">{summary}</p>
                        ) : null}
                        <dl className="work-record-entry-meta">
                          <div>
                            <dt>Snapshot ID</dt>
                            <dd>
                              <code>{snapId || 'Not recorded'}</code>
                            </dd>
                          </div>
                          <div>
                            <dt>Captured</dt>
                            <dd>
                              {capturedAt ? (
                                <time dateTime={capturedAt}>{formatDisplayTime(capturedAt)}</time>
                              ) : (
                                'Not recorded'
                              )}
                            </dd>
                          </div>
                          <div>
                            <dt>Draft scope</dt>
                            <dd>{scopeDisplay}</dd>
                          </div>
                          {sourceOrigin ? (
                            <div>
                              <dt>Intake</dt>
                              <dd>
                                {SOURCE_ORIGIN_LABELS[sourceOrigin] ?? humanize(sourceOrigin)}
                              </dd>
                            </div>
                          ) : null}
                        </dl>
                        {note ? (
                          <p>
                            <strong>Note:</strong> {note}
                          </p>
                        ) : null}
                      </article>
                    </li>
                  );
                })}
              </ol>
            ) : (
              <p className="empty-state">
                No draft snapshots saved to this project work record yet.
              </p>
            )}
          </>
        )}
      </section>

      <section
        className="projects-section studio-passes-section"
        aria-labelledby="studio-passes-heading"
      >
        <h2 id="studio-passes-heading" ref={passesHeadingRef} tabIndex={-1}>
          Earlier proofreading passes and reconciliations ({proofreadingPasses.length})
        </h2>
        <p className="hint">
          Includes in-app AI studio passes, bring-your-own-agent passes recorded through the Agent
          CLI, and passes recorded on the project page.{' '}
          <Link to={`${projectHref}#work-record-proofreading-heading`}>
            Open full proofreading and reconciliation controls on the project page
          </Link>
          .
        </p>

        {workRecordVerificationUnavailable ? (
          <p className="notice review-error">
            {workRecordError ||
              'Earlier proofreading passes cannot be listed while work-record verification is unavailable. Reload the page to try again.'}
          </p>
        ) : (
          <>
            {isTampered ? (
              <aside className="notice review-error studio-integrity-warning" role="note">
                <p>
                  <strong>Work-record integrity warning:</strong>{' '}
                  {workRecordError ||
                    'Hash-chain or archive verification failed for this project work record.'}{' '}
                  The proofreading passes and reconciliations listed below are unverified and may
                  have been altered outside the library.
                </p>
              </aside>
            ) : null}
            {proofreadingPasses.length > 0 ? (
              <ol className="studio-passes-list">
                {proofreadingPasses.map((pass, idx) => {
                  const passId = text(pass.pass_id, `pass_${idx + 1}`);
                  const filename = text(pass.filename, 'draft');
                  const draftFormat = text(pass.draft_format);
                  const snapshotId = text(pass.snapshot_id);
                  const snapshotDate = text(pass.snapshot_date);
                  const timestamp = text(pass.timestamp);
                  const agentName = text(pass.agent_name, 'Agent');
                  const actorObj = object(pass.actor);
                  const actorKind = text(actorObj.kind);
                  const producer = text(pass.producer);
                  const passProvider = text(pass.provider);
                  const passModel = text(pass.model);
                  const passLevel = text(pass.level);
                  const passInstructionVersion = text(pass.instruction_version);
                  const withheldCount = number(pass.withheld_quotation_count);
                  const passWarnings = strings(pass.warnings);
                  const edits = records(pass.edits);
                  const comments = records(pass.comments);
                  const citationNotes = comments.filter(
                    (c) => text(c.note_kind) === 'citation_style',
                  );
                  const substantiveComments = comments.filter(
                    (c) => text(c.note_kind) !== 'citation_style',
                  );
                  const reconciliations = records(pass.reconciliations);
                  const latestRec = object(pass.latest_reconciliation);
                  const displayedDraftSha256 = text(latestRec.current_sha256);
                  const statusSummary = summarizePassStatus(pass);
                  const reviewProgress = getPassReviewProgress(pass);
                  const confirmScopeKey = `${passId}::${
                    text(latestRec.entry_id) ||
                    text(latestRec.current_sha256) ||
                    text(latestRec.timestamp) ||
                    String(reconciliations.length)
                  }`;
                  const confirmEligibleEdits = edits.filter((edit) => {
                    const cls = text(edit.classification);
                    return (
                      edit.needs_author_confirmation === true ||
                      (cls !== '' && edit.confirmed !== true)
                    );
                  });

                  return (
                    <li key={passId}>
                      <article className="project-card studio-pass-card">
                        <div className="project-card-header">
                          <h3>
                            Pass {passId}: {filename}
                          </h3>
                          <span
                            className={`status-badge studio-pass-status--${statusSummary.tone}`}
                          >
                            {statusSummary.label}
                          </span>
                          {draftFormat ? (
                            <span className="status-badge">{draftFormat.toUpperCase()}</span>
                          ) : null}
                          <span className="status-badge">
                            {formatPassOriginBadge(agentName, actorKind, producer)}
                          </span>
                        </div>

                        <p className="hint">{statusSummary.detail}</p>

                        <dl className="work-record-entry-meta">
                          <div>
                            <dt>Snapshot</dt>
                            <dd>
                              <code>{snapshotId || 'Not recorded'}</code>
                              {snapshotDate ? ` (${snapshotDate})` : ''}
                            </dd>
                          </div>
                          <div>
                            <dt>Recorded</dt>
                            <dd>
                              {timestamp ? (
                                <time dateTime={timestamp}>{formatDisplayTime(timestamp)}</time>
                              ) : (
                                'Not recorded'
                              )}
                            </dd>
                          </div>
                          {passProvider || passModel ? (
                            <div>
                              <dt>AI model &amp; instructions</dt>
                              <dd>
                                {passProvider ? `${humanize(passProvider)} ` : ''}
                                {passModel ? <code>{passModel}</code> : null}
                                {passLevel ? ` (${humanize(passLevel)} level)` : ''}
                                {passInstructionVersion ? ` · ${passInstructionVersion}` : ''}
                              </dd>
                            </div>
                          ) : null}
                          {withheldCount > 0 ? (
                            <div>
                              <dt>Withheld quotations</dt>
                              <dd>
                                {withheldCount} Local only{' '}
                                {withheldCount === 1 ? 'quotation' : 'quotations'} withheld before
                                sending and restored locally
                              </dd>
                            </div>
                          ) : null}
                          <div>
                            <dt>Proposals</dt>
                            <dd>
                              {edits.length} mechanics {edits.length === 1 ? 'edit' : 'edits'}
                              {citationNotes.length > 0
                                ? `, ${citationNotes.length} citation style ${
                                    citationNotes.length === 1 ? 'note' : 'notes'
                                  }`
                                : ''}
                              {substantiveComments.length > 0 || citationNotes.length === 0
                                ? `, ${substantiveComments.length} substantive ${
                                    substantiveComments.length === 1 ? 'comment' : 'comments'
                                  }`
                                : ''}
                            </dd>
                          </div>
                          {reviewProgress.total > 0 ? (
                            <div>
                              <dt>Review progress</dt>
                              <dd>
                                {reviewProgress.decided} of {reviewProgress.total} decided (
                                {reviewProgress.remaining} remaining)
                              </dd>
                            </div>
                          ) : null}
                          <div>
                            <dt>Reconciliations</dt>
                            <dd>{reconciliations.length}</dd>
                          </div>
                        </dl>

                        {passWarnings.length > 0 ? (
                          <aside
                            className="notice policy-box studio-pass-warnings"
                            aria-labelledby={`studio-pass-warnings-heading-${passId}`}
                          >
                            <h4 id={`studio-pass-warnings-heading-${passId}`}>Pass notices</h4>
                            <ul className="compact-list">
                              {passWarnings.map((warning, wIdx) => (
                                <li key={`${wIdx}-${warning}`}>{warning}</li>
                              ))}
                            </ul>
                          </aside>
                        ) : null}

                        {reviewProgress.total > 0 && pass.incomplete_batch !== true ? (
                          <div className="form-actions studio-pass-actions">
                            <button
                              type="button"
                              className={activeReviewPassId === passId ? '' : 'secondary'}
                              aria-pressed={activeReviewPassId === passId}
                              onClick={() => {
                                setActiveReviewPassId(passId);
                                pendingFocusTargetRef.current = 'review-heading';
                              }}
                            >
                              {activeReviewPassId === passId
                                ? 'Currently reviewing proposals'
                                : reviewProgress.remaining > 0 && reviewProgress.decided > 0
                                  ? `Resume review (${reviewProgress.remaining} remaining)`
                                  : reviewProgress.remaining > 0
                                    ? `Review proposals (${reviewProgress.total})`
                                    : `Reopen review (${reviewProgress.total} reviewed)`}
                            </button>
                          </div>
                        ) : null}

                        {reconciliations.length > 0 ? (
                          <div className="studio-pass-reconciliations">
                            <h4>Reconciliations and editorial decisions</h4>
                            <ul className="studio-reconciliation-list">
                              {reconciliations.map((rec, rIdx) => {
                                const recId = text(rec.entry_id, `rec_${rIdx + 1}`);
                                const recTime = text(rec.timestamp);
                                const recFile = text(rec.current_filename);
                                const decisionKind = text(rec.decision_kind);
                                const isProvisional = rec.provisional === true;
                                const isConfirmed = rec.confirmed === true;
                                return (
                                  <li key={recId} className="studio-reconciliation-item">
                                    <p>
                                      <strong>
                                        {decisionKind === 'proofread_confirmation'
                                          ? 'Author confirmation'
                                          : decisionKind === 'reconciliation_observation'
                                            ? 'Agent reconciliation observation'
                                            : 'Draft diff reconciliation'}
                                      </strong>
                                      {recFile ? ` against ${recFile}` : ''}{' '}
                                      {recTime ? (
                                        <span className="hint">
                                          (
                                          <time dateTime={recTime}>
                                            {formatDisplayTime(recTime)}
                                          </time>
                                          )
                                        </span>
                                      ) : null}
                                    </p>
                                    <p className="hint">
                                      {number(rec.adopted_count)} adopted,{' '}
                                      {number(rec.rejected_count)} rejected,{' '}
                                      {number(rec.rewritten_count)} rewritten,{' '}
                                      {number(rec.ambiguous_count)} ambiguous (
                                      {number(rec.unresolved_count)} unresolved) —{' '}
                                      {isConfirmed
                                        ? 'Author confirmed'
                                        : isProvisional
                                          ? 'Provisional until author confirms'
                                          : 'Recorded'}
                                      .
                                    </p>
                                  </li>
                                );
                              })}
                            </ul>
                          </div>
                        ) : null}

                        {canSaveSnapshot &&
                        pass.incomplete_batch !== true &&
                        edits.length > 0 &&
                        confirmEligibleEdits.length > 0 ? (
                          <form
                            className="studio-confirm-form"
                            aria-labelledby={`studio-confirm-heading-${passId}`}
                            onSubmit={(event) => {
                              event.preventDefault();
                              void handleConfirmProofread(
                                passId,
                                confirmScopeKey,
                                confirmEligibleEdits,
                                displayedDraftSha256,
                              );
                            }}
                          >
                            <h4 id={`studio-confirm-heading-${passId}`}>
                              Confirm editorial decisions for pass {passId}
                            </h4>
                            <p className="hint">
                              Ambiguous or provisional diff matches remain provisional until you
                              confirm what you actually did in your final draft.
                            </p>
                            {confirmEligibleEdits.map((edit, eIdx) => {
                              const editId = text(edit.edit_id, `edit_${eIdx + 1}`);
                              const key = `${confirmScopeKey}::${editId}`;
                              const rawCls = text(edit.classification);
                              const defaultChoice =
                                rawCls === 'adopted' ||
                                rawCls === 'rejected' ||
                                rawCls === 'rewritten'
                                  ? rawCls
                                  : '';
                              const currentChoice = confirmChoices[key] ?? defaultChoice;
                              const selectId = `studio-confirm-choice-${passId}-${editId}`;
                              return (
                                <div key={key} className="proofread-confirm-row">
                                  <label htmlFor={selectId}>
                                    Final decision for {editId} ({text(edit.before)} →{' '}
                                    {text(edit.after)})
                                    {rawCls === 'ambiguous' ? ' — ambiguous match' : ''}
                                    <span className="visually-hidden"> in pass {passId}</span>
                                  </label>
                                  <select
                                    id={selectId}
                                    value={currentChoice}
                                    onChange={(event) => {
                                      const val = event.target.value;
                                      setConfirmChoices((prev) => ({ ...prev, [key]: val }));
                                    }}
                                  >
                                    <option value="">Leave provisional for now</option>
                                    <option value="adopted">Adopted</option>
                                    <option value="rejected">Rejected</option>
                                    <option value="rewritten">Rewritten</option>
                                  </select>
                                </div>
                              );
                            })}
                            <div className="studio-proofread-field">
                              <label htmlFor={`studio-confirm-note-${passId}`}>
                                Confirmation note for pass {passId}{' '}
                                <span className="optional">(optional)</span>
                              </label>
                              <input
                                id={`studio-confirm-note-${passId}`}
                                type="text"
                                maxLength={2000}
                                value={confirmPassNotes[passId] ?? ''}
                                onChange={(event) => {
                                  const val = event.target.value;
                                  setConfirmPassNotes((prev) => ({ ...prev, [passId]: val }));
                                }}
                              />
                            </div>
                            <div className="form-actions">
                              <button type="submit" aria-disabled={isBusy}>
                                {busyAction === 'confirm'
                                  ? 'Confirming editorial decisions…'
                                  : 'Confirm editorial decisions'}
                              </button>
                            </div>
                          </form>
                        ) : null}

                        {edits.length > 0 || comments.length > 0 ? (
                          <details className="studio-pass-details">
                            <summary>
                              Inspect proposed edits ({edits.length}) and notes/comments (
                              {comments.length})
                            </summary>
                            {edits.length > 0 ? (
                              <div className="proofread-subsection">
                                <h4>Proposed mechanics edits</h4>
                                <ul className="proofread-edits-list">
                                  {edits.map((edit, eIdx) => {
                                    const editId = text(edit.edit_id, `edit_${eIdx + 1}`);
                                    const cls = text(edit.classification, 'pending');
                                    const reviewDec = text(edit.review_decision);
                                    return (
                                      <li key={editId} className="proofread-edit-item">
                                        <p>
                                          <strong>{editId}</strong> ({humanize(text(edit.category))}
                                          ) — {CLASSIFICATION_LABELS[cls] ?? humanize(cls)}
                                          {reviewDec
                                            ? ` · Reviewed: ${REVIEW_DECISION_LABELS[reviewDec] ?? humanize(reviewDec)}`
                                            : ''}
                                          {edit.confirmed === true ? ' · Author confirmed' : ''}
                                        </p>
                                        <p className="proofread-diff-line">
                                          <span className="proofread-diff-label">Before:</span>{' '}
                                          {renderDiffValue(
                                            text(edit.before),
                                            'proofread-diff-before',
                                          )}{' '}
                                          <span aria-hidden="true">→</span>{' '}
                                          <span className="proofread-diff-label">After:</span>{' '}
                                          {renderDiffValue(
                                            text(edit.after),
                                            'proofread-diff-after',
                                          )}
                                        </p>
                                      </li>
                                    );
                                  })}
                                </ul>
                              </div>
                            ) : null}
                            {citationNotes.length > 0 ? (
                              <div className="proofread-subsection">
                                <h4>Citation style notes (reviewable only)</h4>
                                <ul className="proofread-comments-list">
                                  {citationNotes.map((commentItem, cIdx) => {
                                    const cid = text(
                                      commentItem.comment_id,
                                      `style_note_${cIdx + 1}`,
                                    );
                                    const ruleUrl = text(commentItem.rule_url);
                                    const ruleTitle = text(commentItem.rule_title);
                                    return (
                                      <li key={cid} className="proofread-comment-item">
                                        <p>
                                          <strong>{cid}</strong>
                                          {text(commentItem.topic)
                                            ? ` (${text(commentItem.topic)})`
                                            : ''}
                                          {commentItem.reviewed === true ? ' · Reviewed' : ''}:{' '}
                                          {text(commentItem.comment)}
                                        </p>
                                        {isSafeHttpsUrl(ruleUrl) ? (
                                          <p className="hint">
                                            Official reference:{' '}
                                            <a
                                              href={ruleUrl}
                                              target="_blank"
                                              rel="noopener noreferrer"
                                            >
                                              {ruleTitle || 'Official style rule'} (opens in new
                                              tab)
                                            </a>
                                          </p>
                                        ) : null}
                                      </li>
                                    );
                                  })}
                                </ul>
                              </div>
                            ) : null}
                            {substantiveComments.length > 0 ? (
                              <div className="proofread-subsection">
                                <h4>Substantive comments</h4>
                                <ul className="proofread-comments-list">
                                  {substantiveComments.map((commentItem, cIdx) => {
                                    const cid = text(commentItem.comment_id, `comment_${cIdx + 1}`);
                                    return (
                                      <li key={cid} className="proofread-comment-item">
                                        <p>
                                          <strong>{cid}</strong>
                                          {text(commentItem.topic)
                                            ? ` (${text(commentItem.topic)})`
                                            : ''}
                                          {commentItem.reviewed === true ? ' · Reviewed' : ''}:{' '}
                                          {text(commentItem.comment)}
                                        </p>
                                      </li>
                                    );
                                  })}
                                </ul>
                              </div>
                            ) : null}
                          </details>
                        ) : null}
                      </article>
                    </li>
                  );
                })}
              </ol>
            ) : (
              <p className="empty-state">
                No earlier proofreading passes recorded for this project yet.
              </p>
            )}
          </>
        )}
      </section>
    </div>
  );
}

export function StudioPage() {
  const location = useLocation();
  const address = location.pathname + location.search;
  const query = usePage(address);

  if (!query.data) {
    return <StudioLoading query={query} status="" error={query.error?.message ?? ''} />;
  }
  const data = object(query.data.data);
  const project = object(data.project);
  const uploadLimits = object(data.upload_limits);
  const initialReport =
    data.report && typeof data.report === 'object' && !Array.isArray(data.report)
      ? object(data.report)
      : null;
  const initialFootnoteReport =
    data.footnote_report &&
    typeof data.footnote_report === 'object' &&
    !Array.isArray(data.footnote_report)
      ? object(data.footnote_report)
      : null;
  const assistantStatus = object(data.assistant_status);
  const citationStyleProfile =
    data.citation_style_profile &&
    typeof data.citation_style_profile === 'object' &&
    !Array.isArray(data.citation_style_profile)
      ? object(data.citation_style_profile)
      : null;

  return (
    <StudioContent
      key={text(project.id)}
      project={project}
      workRecordEnabled={data.work_record_enabled === true}
      workRecordValid={data.work_record_valid === true}
      workRecordVerificationUnavailable={data.work_record_verification_unavailable === true}
      workRecordError={text(data.work_record_error)}
      initialAcknowledgments={records(data.acknowledgments)}
      initialAcksUnavailable={data.acknowledgments_unavailable === true}
      initialAcksError={text(data.acknowledgments_error)}
      initialFootnoteAcknowledgments={records(data.footnote_acknowledgments)}
      initialFootnoteAcksUnavailable={data.footnote_acknowledgments_unavailable === true}
      initialFootnoteAcksError={text(data.footnote_acknowledgments_error)}
      initialDraftSnapshots={records(data.draft_snapshots)}
      initialProofreadingPasses={records(data.proofreading_passes)}
      assistantStatus={assistantStatus}
      citationStyleProfile={citationStyleProfile}
      docxLimit={number(uploadLimits.docx_bytes) || MAX_DOCX_BYTES}
      textLimit={number(uploadLimits.text_bytes) || MAX_TEXT_BYTES}
      initialReport={initialReport}
      initialFootnoteReport={initialFootnoteReport}
      address={address}
    />
  );
}
