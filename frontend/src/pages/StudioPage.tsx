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
  apiQuotationAck,
  apiStudioCheckQuotations,
  apiStudioLatestDownload,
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
import { humanize, number, object, records, text } from './AdminShared';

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

type StudioBusyAction = 'check' | 'snapshot' | 'ack' | 'revoke' | null;

const CLASSIFICATION_LABELS: Record<string, string> = {
  adopted: 'Adopted',
  rejected: 'Rejected',
  rewritten: 'Rewritten',
  ambiguous: 'Ambiguous (needs confirmation)',
  pending: 'Pending reconciliation',
};

const SOURCE_ORIGIN_LABELS: Record<string, string> = {
  upload: 'Uploaded in Studio',
  downloads: 'Latest draft in Downloads',
};

const CLI_PRODUCERS = new Set(['reading_room_cli', 'agent_cli', 'reading_room_agent_cli']);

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
  if (actorKind === 'agent' && CLI_PRODUCERS.has(normalized)) {
    return `Agent CLI (${agentName})`;
  }
  if (normalized === 'reading_room_ui') {
    return `Project page (${agentName})`;
  }
  return agentName;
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
    return {
      label: 'Comments only',
      tone: 'neutral',
      detail: `${comments.length} substantive ${comments.length === 1 ? 'comment' : 'comments'} recorded.`,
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
      setReport(null);
      setFootnoteReport(null);
      setSnapshotNote('');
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
    pendingFocusTargetRef.current = 'selected-draft';
    setReport(null);
    setFootnoteReport(null);
    setSnapshotNote('');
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
    if (fileInputRef.current) {
      fileInputRef.current.value = '';
    }
    pendingFocusTargetRef.current = 'file-input';
    setReport(null);
    setFootnoteReport(null);
    setSelectedDraft(null);
    setSnapshotNote('');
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

  const isBusy = busyAction !== null;
  const isTampered = !workRecordValid && !workRecordVerificationUnavailable;
  const projectHref = `/projects/${encodeURIComponent(projectId)}`;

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
          <strong>{projectTitle}</strong> to run a quotation check and footnote bibliographic-fact
          check against your library, save a private draft snapshot to the project work record, and
          review earlier proofreading passes. Everything here stays on this computer — nothing is
          sent externally.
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
            this project. Local quotation checks and author draft snapshots remain available; no AI
            runs in this studio view.
          </p>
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
            </div>
          </div>
        ) : null}
      </section>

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
        <h2 id="studio-passes-heading">
          Earlier proofreading passes and reconciliations ({initialProofreadingPasses.length})
        </h2>
        <p className="hint">
          Includes bring-your-own-agent passes recorded through the Agent CLI as well as passes
          recorded on the project page.{' '}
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
            {initialProofreadingPasses.length > 0 ? (
              <ol className="studio-passes-list">
                {initialProofreadingPasses.map((pass, idx) => {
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
                  const edits = records(pass.edits);
                  const comments = records(pass.comments);
                  const reconciliations = records(pass.reconciliations);
                  const statusSummary = summarizePassStatus(pass);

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
                          <div>
                            <dt>Proposals</dt>
                            <dd>
                              {edits.length} mechanics {edits.length === 1 ? 'edit' : 'edits'},{' '}
                              {comments.length} substantive{' '}
                              {comments.length === 1 ? 'comment' : 'comments'}
                            </dd>
                          </div>
                          <div>
                            <dt>Reconciliations</dt>
                            <dd>{reconciliations.length}</dd>
                          </div>
                        </dl>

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

                        {edits.length > 0 || comments.length > 0 ? (
                          <details className="studio-pass-details">
                            <summary>
                              Inspect proposed edits ({edits.length}) and comments (
                              {comments.length})
                            </summary>
                            {edits.length > 0 ? (
                              <div className="proofread-subsection">
                                <h4>Proposed mechanics edits</h4>
                                <ul className="proofread-edits-list">
                                  {edits.map((edit, eIdx) => {
                                    const editId = text(edit.edit_id, `edit_${eIdx + 1}`);
                                    const cls = text(edit.classification, 'pending');
                                    return (
                                      <li key={editId} className="proofread-edit-item">
                                        <p>
                                          <strong>{editId}</strong> ({humanize(text(edit.category))}
                                          ) — {CLASSIFICATION_LABELS[cls] ?? humanize(cls)}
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
                            {comments.length > 0 ? (
                              <div className="proofread-subsection">
                                <h4>Substantive comments</h4>
                                <ul className="proofread-comments-list">
                                  {comments.map((commentItem, cIdx) => {
                                    const cid = text(commentItem.comment_id, `comment_${cIdx + 1}`);
                                    return (
                                      <li key={cid} className="proofread-comment-item">
                                        <p>
                                          <strong>{cid}</strong>
                                          {text(commentItem.topic)
                                            ? ` (${text(commentItem.topic)})`
                                            : ''}
                                          : {text(commentItem.comment)}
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
      docxLimit={number(uploadLimits.docx_bytes) || MAX_DOCX_BYTES}
      textLimit={number(uploadLimits.text_bytes) || MAX_TEXT_BYTES}
      initialReport={initialReport}
      initialFootnoteReport={initialFootnoteReport}
      address={address}
    />
  );
}
