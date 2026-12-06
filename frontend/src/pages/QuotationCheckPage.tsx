import {
  useEffect,
  useId,
  useLayoutEffect,
  useRef,
  useState,
  type ChangeEvent,
  type FormEvent,
} from 'react';
import { Link, useLocation } from 'react-router-dom';
import { useMutation, useQueryClient } from '@tanstack/react-query';
import {
  ApiError,
  apiAction,
  apiQuotationAck,
  pageKey,
  usePage,
  type Fields,
  type JsonObject,
} from '../api';
import { number, object, records, text } from './AdminShared';

const MAX_DOCX_BYTES = 20 * 1024 * 1024;
const MAX_TEXT_BYTES = 5 * 1024 * 1024;

const STATUS_BADGE_LABELS: Record<string, string> = {
  not_in_library: 'Not in library',
  embedded_quotation: 'Embedded quotation (“quoted in”)',
  locator_mismatch: 'Locator mismatch',
  wording_drift: 'Wording drift',
  verified: 'Verified',
};

const ALTERATION_LABELS: Record<string, string> = {
  smart_quotes: 'Smart quotes',
  ellipses: 'Ellipses',
  bracketed_insertions: 'Bracketed insertions',
};

const EXPIRED_REASON_LABELS: Record<string, string> = {
  quoted_text_changed: 'quoted text changed since last acknowledgment',
  cited_locator_changed: 'cited locator changed since last acknowledgment',
  discrepancy_status_changed: 'discrepancy status changed since last check',
};

function encodeBase64(bytes: Uint8Array): string {
  const chunkSize = 0x8000;
  const parts: string[] = [];
  for (let i = 0; i < bytes.length; i += chunkSize) {
    const slice = bytes.subarray(i, i + chunkSize);
    parts.push(String.fromCharCode(...slice));
  }
  return btoa(parts.join(''));
}

function makeClientRequestId(prefix: string): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return `${prefix}_${crypto.randomUUID().replace(/-/g, '').slice(0, 20)}`;
  }
  return `${prefix}_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 10)}`;
}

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

function QuotationCheckLoading({
  query,
  status,
  error,
}: {
  query: ReturnType<typeof usePage>;
  status: string;
  error: string;
}) {
  const failed = Boolean(query.error && !query.data);
  const loadStatus = query.isPending ? 'Opening quotation check…' : status;
  const loadError = failed ? (query.error?.message ?? error) : error;
  return (
    <div className="quotation-check-page">
      {failed ? <h1>We couldn’t open quotation check.</h1> : null}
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

function applyAckUpdateToReport(
  report: JsonObject | null,
  acknowledgments: JsonObject[],
): JsonObject | null {
  if (!report) return null;
  const rawItems = records(report.items);
  const nextItems: JsonObject[] = rawItems.map((item) => {
    const qsha = text(item.quote_sha256);
    const lsha = text(item.locator_sha256);
    const status = text(item.status);
    const activeAck = acknowledgments.find(
      (ack) =>
        ack.active === true &&
        text(ack.quote_sha256) === qsha &&
        text(ack.locator_sha256) === lsha &&
        text(ack.issue_status) === status,
    );
    if (activeAck && status !== 'verified') {
      return {
        ...item,
        acknowledged: true,
        effective_status: 'acknowledged',
        acknowledgment: activeAck,
        expired_acknowledgment: null,
      };
    }
    return {
      ...item,
      acknowledged: false,
      effective_status: status,
      acknowledgment: null,
    };
  });
  let ackCount = 0;
  let openCount = 0;
  let expiredCount = 0;
  for (const item of nextItems) {
    if (item.acknowledged === true) {
      ackCount += 1;
    } else if (text(item.status) !== 'verified') {
      openCount += 1;
    }
    if (item.expired_acknowledgment && typeof item.expired_acknowledgment === 'object') {
      expiredCount += 1;
    }
  }
  return {
    ...report,
    items: nextItems,
    acknowledged_count: ackCount,
    open_discrepancies_count: openCount,
    expired_acknowledgment_count: expiredCount,
  };
}

function QuotationCheckItemCard({
  item,
  displayNumber,
  archived,
  busy,
  onAcknowledge,
  onRevoke,
  buttonRef,
}: {
  item: JsonObject;
  displayNumber: number;
  archived: boolean;
  busy: boolean;
  onAcknowledge: (item: JsonObject, reason: string, requestId: string) => Promise<boolean>;
  onRevoke: (ackId: string, itemId: string, requestId: string) => Promise<void>;
  buttonRef: (key: string, el: HTMLButtonElement | null) => void;
}) {
  const itemId = text(item.item_id, String(displayNumber));
  const status = text(item.status, 'not_in_library');
  const statusLabel = STATUS_BADGE_LABELS[status] ?? text(item.status_label, status);
  const acknowledged = item.acknowledged === true;
  const ackObj = object(item.acknowledgment);
  const expiredAck = object(item.expired_acknowledgment);
  const hasExpired = Boolean(text(expiredAck.acknowledgment_id));
  const wording = object(item.wording_check);
  const locatorCheck = object(item.locator_check);
  const sourceLocator = object(locatorCheck.source_locator);
  const witness = object(sourceLocator.witness);
  const quotedIn = object(item.quoted_in);
  const sourceMatch = object(item.source_match);

  const rawTolerated = Array.isArray(wording.alterations_tolerated)
    ? wording.alterations_tolerated.filter((entry): entry is string => typeof entry === 'string')
    : [];
  const differences = records(wording.differences);
  const matchedSourceText = text(wording.matched_source_text);
  const diffSummary = text(wording.diff_summary);

  const [ackOpen, setAckOpen] = useState(false);
  const [ackReason, setAckReason] = useState('');
  const [ackError, setAckError] = useState('');
  const ackReqIdRef = useRef<string | null>(null);
  const restoreAckOpenFocusRef = useRef(false);
  const ackOpenBtnRef = useRef<HTMLButtonElement | null>(null);
  const reasonId = useId();
  const headingId = `qc-item-${itemId}`;

  useLayoutEffect(() => {
    if (!ackOpen && restoreAckOpenFocusRef.current) {
      restoreAckOpenFocusRef.current = false;
      ackOpenBtnRef.current?.focus({ preventScroll: false });
    }
  }, [ackOpen]);

  const canAcknowledge = !archived && status !== 'verified' && !acknowledged;

  return (
    <li>
      <article
        className={`quotation-check-item quotation-check-item--${status}${acknowledged ? ' quotation-check-item--acknowledged' : ''}`}
        aria-labelledby={headingId}
      >
        <div className="quotation-check-item-header">
          <h3 id={headingId}>
            {displayNumber}. {text(item.draft_location, `Quotation ${displayNumber}`)}
          </h3>
          <div className="quotation-check-badges">
            <span className={`quotation-status-badge quotation-status-badge--${status}`}>
              {statusLabel}
            </span>
            {acknowledged ? (
              <span className="quotation-status-badge quotation-status-badge--acknowledged">
                Acknowledged (not verified)
              </span>
            ) : null}
            {locatorCheck.uses_page_witness === true ? (
              <span className="locator-badge locator-badge-witness">Page witness</span>
            ) : null}
            {item.zotero_detected === true ? (
              <span className="quotation-status-badge quotation-status-badge--zotero">
                Citation recognized
              </span>
            ) : null}
          </div>
        </div>

        {hasExpired ? (
          <p className="notice quotation-expired-notice">
            Prior acknowledgment expired (
            {EXPIRED_REASON_LABELS[text(expiredAck.expired_reason)] ??
              'quoted text or cited locator changed'}
            ). Re-verify or acknowledge again with a current reason.
          </p>
        ) : null}

        <div className="quotation-check-quote-block">
          <p className="quotation-check-label">Draft quotation</p>
          <blockquote className="quotation-draft-quote">“{text(item.quote_text)}”</blockquote>
          {text(item.citation_text) ? (
            <p className="quotation-draft-citation">
              <strong>Draft citation:</strong> {text(item.citation_text)}
            </p>
          ) : null}
        </div>

        {text(sourceMatch.work_id) ? (
          <div className="quotation-check-source-box">
            <p>
              <strong>Matched source:</strong> {text(sourceMatch.work_title)}
              {text(sourceMatch.work_author) ? ` — ${text(sourceMatch.work_author)}` : ''}
              {text(sourceMatch.section_title) ? ` (${text(sourceMatch.section_title)})` : ''}
            </p>
            <p className="quotation-check-links">
              <Link to={text(sourceMatch.read_path, `/read/${text(sourceMatch.passage_id)}`)}>
                Inspect in source
              </Link>{' '}
              ·{' '}
              <Link to={text(sourceMatch.cite_path, `/cite/${text(sourceMatch.passage_id)}`)}>
                Open citation view
              </Link>
            </p>
          </div>
        ) : null}

        <div className="quotation-check-details">
          {rawTolerated.length > 0 ? (
            <p className="hint">
              <strong>Permitted scholarly alterations tolerated:</strong>{' '}
              {rawTolerated.map((code) => ALTERATION_LABELS[code] ?? code).join(', ')}.
            </p>
          ) : null}

          {status === 'wording_drift' || differences.length > 0 ? (
            <div className="quotation-diff-panel">
              <p>
                <strong>Wording differences:</strong> {diffSummary}
              </p>
              {matchedSourceText ? (
                <p className="quotation-source-excerpt">
                  <strong>Source text:</strong> “{matchedSourceText}”
                </p>
              ) : null}
              {differences.length > 0 ? (
                <ul className="quotation-diff-list">
                  {differences.map((diff, dIdx) => {
                    const kind = text(diff.kind);
                    if (kind === 'replace') {
                      return (
                        <li key={dIdx}>
                          Replaced source “{text(diff.source)}” with draft “{text(diff.draft)}”
                        </li>
                      );
                    }
                    if (kind === 'insert') {
                      return (
                        <li key={dIdx}>Inserted “{text(diff.draft)}” not present in source</li>
                      );
                    }
                    return (
                      <li key={dIdx}>Omitted source “{text(diff.source)}” without ellipsis</li>
                    );
                  })}
                </ul>
              ) : null}
            </div>
          ) : matchedSourceText && status !== 'not_in_library' ? (
            <p className="quotation-source-excerpt">
              <strong>Source text:</strong> “{matchedSourceText}”
            </p>
          ) : null}

          {text(locatorCheck.reason) ? (
            <div className="quotation-locator-panel">
              <p>
                <strong>
                  Locator check (
                  {text(locatorCheck.locator_source_label, text(locatorCheck.ladder_rung))}):
                </strong>{' '}
                {text(locatorCheck.reason)}
              </p>
              {locatorCheck.uses_page_witness === true && text(witness.witness_identity) ? (
                <p className="hint">
                  Page witness: {text(witness.witness_identity)} (checked by{' '}
                  {text(witness.checked_by)} on {text(witness.checked_at)} —{' '}
                  {text(witness.edition_evidence)})
                </p>
              ) : null}
            </div>
          ) : null}

          {quotedIn.is_embedded === true ? (
            <div className="quotation-embedded-panel">
              <p>
                <strong>Embedded quotation (“quoted in”):</strong>{' '}
                {text(quotedIn.recommended_citation)}
              </p>
              <p className="hint">{text(quotedIn.evidence)}</p>
              {quotedIn.draft_mentions_quoted_in === true ? (
                <p className="hint">
                  Your draft citation already uses “quoted in” phrasing; verify both original and
                  secondary provenance or acknowledge if intentionally citing the secondary copy.
                </p>
              ) : null}
            </div>
          ) : null}
        </div>

        {acknowledged ? (
          <div className="quotation-ack-summary">
            <p>
              <strong>Acknowledged without verifying:</strong> {text(ackObj.reason)}
            </p>
            {!archived && text(ackObj.acknowledgment_id) ? (
              <button
                ref={(el) => buttonRef(`reopen:${itemId}`, el)}
                type="button"
                className="secondary"
                aria-disabled={busy}
                onClick={() => {
                  const ackId = text(ackObj.acknowledgment_id);
                  const reqId = makeClientRequestId('qcr');
                  void onRevoke(ackId, itemId, reqId);
                }}
              >
                Reopen discrepancy
              </button>
            ) : null}
          </div>
        ) : null}

        {canAcknowledge ? (
          <div className="quotation-ack-actions">
            {!ackOpen ? (
              <button
                ref={(el) => {
                  ackOpenBtnRef.current = el;
                  buttonRef(`ack-open:${itemId}`, el);
                }}
                type="button"
                className="secondary"
                aria-disabled={busy}
                onClick={() => {
                  ackReqIdRef.current = makeClientRequestId('qca');
                  setAckError('');
                  setAckOpen(true);
                }}
              >
                Acknowledge discrepancy
              </button>
            ) : (
              <form
                className="editor-form quotation-ack-form"
                onSubmit={(event) => {
                  event.preventDefault();
                  const trimmed = ackReason.trim();
                  if (!trimmed) {
                    setAckError('Enter a reason before acknowledging this discrepancy.');
                    return;
                  }
                  setAckError('');
                  const reqId = ackReqIdRef.current ?? makeClientRequestId('qca');
                  ackReqIdRef.current = reqId;
                  void onAcknowledge(item, trimmed, reqId).then((saved) => {
                    if (saved) {
                      setAckOpen(false);
                      setAckReason('');
                      ackReqIdRef.current = null;
                    }
                  });
                }}
              >
                <label htmlFor={reasonId}>
                  Reason for acknowledging without verifying (expires automatically if quote or
                  locator changes)
                </label>
                <textarea
                  id={reasonId}
                  rows={2}
                  maxLength={2000}
                  value={ackReason}
                  onChange={(event) => setAckReason(event.target.value)}
                  required
                />
                {ackError ? <p className="notice review-error">{ackError}</p> : null}
                <div className="form-actions">
                  <button type="submit" aria-disabled={busy}>
                    {busy ? 'Saving…' : 'Save acknowledgment'}
                  </button>
                  <button
                    type="button"
                    className="secondary"
                    aria-disabled={busy}
                    onClick={() => {
                      restoreAckOpenFocusRef.current = true;
                      setAckOpen(false);
                      setAckError('');
                      ackReqIdRef.current = null;
                    }}
                  >
                    Cancel
                  </button>
                </div>
              </form>
            )}
          </div>
        ) : null}
      </article>
    </li>
  );
}

function QuotationCheckContent({
  project,
  initialAcknowledgments,
  initialReport,
  address,
}: {
  project: JsonObject;
  initialAcknowledgments: JsonObject[];
  initialReport: JsonObject | null;
  address: string;
}) {
  const projectId = text(project.id);
  const archived = project.archived === true;
  const location = useLocation();
  const client = useQueryClient();

  const mountedRef = useRef(false);
  const navIdentity = `${address}${location.hash}\u0000${location.key}`;
  const navIdentityRef = useRef(navIdentity);
  navIdentityRef.current = navIdentity;
  const requestIdRef = useRef(0);
  const busyRef = useRef(false);
  const fileReadSeqRef = useRef(0);
  const readingFileRef = useRef(false);
  const statusFrameRef = useRef<number | null>(null);
  const errorFrameRef = useRef<number | null>(null);
  const abortRef = useRef<AbortController | null>(null);
  const buttonRefs = useRef<Map<string, HTMLButtonElement | null>>(new Map());
  const pendingFocusKeyRef = useRef<string | null>(null);
  const reportHeadingRef = useRef<HTMLHeadingElement | null>(null);
  const acksHeadingRef = useRef<HTMLHeadingElement | null>(null);

  const [busy, setBusy] = useState(false);
  const [readingFile, setReadingFile] = useState(false);
  const [statusMessage, setStatusMessage] = useState('');
  const [errorMessage, setErrorMessage] = useState('');

  const [draftFormat, setDraftFormat] = useState('auto');
  const [draftText, setDraftText] = useState('');
  const [selectedFileName, setSelectedFileName] = useState('');
  const [selectedFileBase64, setSelectedFileBase64] = useState('');
  const [acknowledgments, setAcknowledgments] = useState<JsonObject[]>(initialAcknowledgments);
  const [report, setReport] = useState<JsonObject | null>(initialReport);

  useEffect(() => {
    setAcknowledgments(initialAcknowledgments);
  }, [initialAcknowledgments]);

  useEffect(() => {
    if (initialReport) {
      setReport(initialReport);
    }
  }, [initialReport]);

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

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      abortRef.current?.abort();
      abortRef.current = null;
      cancelFrames();
    };
  }, []);

  useEffect(() => {
    requestIdRef.current += 1;
    abortRef.current?.abort();
    abortRef.current = null;
    pendingFocusKeyRef.current = null;
    cancelFrames();
    busyRef.current = false;
    setBusy(false);
    setStatusMessage('');
    setErrorMessage('');
  }, [navIdentity]);

  useLayoutEffect(() => {
    const key = pendingFocusKeyRef.current;
    if (!key) return;
    pendingFocusKeyRef.current = null;
    const active = document.activeElement;
    const lost = !active || active === document.body || !document.contains(active);
    if (lost) {
      const target =
        key === 'acks-heading'
          ? acksHeadingRef.current
          : (buttonRefs.current.get(key) ?? reportHeadingRef.current);
      target?.focus({ preventScroll: false });
    }
  }, [report, acknowledgments]);

  const checkMutation = useMutation({
    mutationFn: ({ path, fields, signal }: { path: string; fields: Fields; signal: AbortSignal }) =>
      apiAction(path, fields, signal),
    retry: false,
  });

  function registerButton(key: string, el: HTMLButtonElement | null) {
    if (el) {
      buttonRefs.current.set(key, el);
    } else {
      buttonRefs.current.delete(key);
    }
  }

  async function handleFileChange(event: ChangeEvent<HTMLInputElement>) {
    const seq = ++fileReadSeqRef.current;
    readingFileRef.current = false;
    setReadingFile(false);
    setSelectedFileName('');
    setSelectedFileBase64('');
    const file = event.target.files?.[0];
    if (!file) {
      return;
    }
    const lower = file.name.toLowerCase();
    const isDocx = lower.endsWith('.docx');
    const limit = isDocx ? MAX_DOCX_BYTES : MAX_TEXT_BYTES;
    if (file.size > limit) {
      announce('', `The selected file exceeds the ${limit.toLocaleString()}-byte safety limit.`);
      return;
    }
    readingFileRef.current = true;
    setReadingFile(true);
    try {
      const buffer = await file.arrayBuffer();
      if (!mountedRef.current || fileReadSeqRef.current !== seq) return;
      const bytes = new Uint8Array(buffer);
      setSelectedFileName(file.name);
      setSelectedFileBase64(encodeBase64(bytes));
      announce(`Selected draft file “${file.name}”.`, '');
    } catch {
      if (!mountedRef.current || fileReadSeqRef.current !== seq) return;
      setSelectedFileName('');
      setSelectedFileBase64('');
      announce('', 'The selected file could not be read in the browser.');
    } finally {
      if (mountedRef.current && fileReadSeqRef.current === seq) {
        readingFileRef.current = false;
        setReadingFile(false);
      }
    }
  }

  async function handleSubmitCheck(event: FormEvent) {
    event.preventDefault();
    if (busyRef.current) return;
    if (readingFileRef.current) {
      announce('Waiting for the selected draft file to finish loading.', '');
      return;
    }
    if (!selectedFileBase64 && !draftText.trim()) {
      announce('', 'Choose a .docx, Markdown, or plain-text file, or paste draft text to check.');
      return;
    }
    busyRef.current = true;
    setBusy(true);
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

    const fields: Fields = {
      draft_format: draftFormat,
      draft_filename: selectedFileName || 'Draft text',
    };
    if (selectedFileBase64) {
      fields.draft_base64 = selectedFileBase64;
    } else {
      fields.draft_text = draftText;
    }

    try {
      const response = await checkMutation.mutateAsync({
        path: `/projects/${encodeURIComponent(projectId)}/quotation-check`,
        fields,
        signal: controller.signal,
      });
      if (!stillCurrent()) return;
      if ('redirect' in response) return;
      client.setQueryData(pageKey(address), response);
      const rData = object(response.data);
      const nextReport = object(rData.report);
      const nextAcks = records(rData.acknowledgments);
      setAcknowledgments(nextAcks);
      setReport(text(nextReport.draft_name) || Array.isArray(nextReport.items) ? nextReport : null);
      announce(text(rData.message), text(rData.error));
    } catch (caught) {
      if (
        controller.signal.aborted ||
        (caught instanceof DOMException && caught.name === 'AbortError') ||
        (caught instanceof Error && caught.name === 'AbortError')
      ) {
        return;
      }
      if (!stillCurrent()) return;
      if (caught instanceof ApiError && caught.page) {
        client.setQueryData(pageKey(address), caught.page);
      }
      announce(
        '',
        caught instanceof Error
          ? caught.message
          : 'The quotation check could not finish. Please try again.',
      );
    } finally {
      if (abortRef.current === controller) abortRef.current = null;
      if (requestIdRef.current === reqId) {
        busyRef.current = false;
        if (mountedRef.current) setBusy(false);
      }
    }
  }

  async function handleAcknowledge(
    item: JsonObject,
    reason: string,
    clientReqId: string,
  ): Promise<boolean> {
    if (busyRef.current) return false;
    busyRef.current = true;
    setBusy(true);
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
      pendingFocusKeyRef.current = `reopen:${itemId}`;
      setAcknowledgments(res.acknowledgments);
      setReport((prev) => applyAckUpdateToReport(prev, res.acknowledgments));
      announce(res.message, '');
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
      announce('', caught instanceof Error ? caught.message : 'Could not record acknowledgment.');
      return false;
    } finally {
      if (abortRef.current === controller) abortRef.current = null;
      if (requestIdRef.current === reqId) {
        busyRef.current = false;
        if (mountedRef.current) setBusy(false);
      }
    }
  }

  async function handleRevoke(ackId: string, itemId: string, clientReqId: string): Promise<void> {
    if (busyRef.current) return;
    busyRef.current = true;
    setBusy(true);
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
      pendingFocusKeyRef.current = itemId ? `ack-open:${itemId}` : 'acks-heading';
      setAcknowledgments(res.acknowledgments);
      setReport((prev) => applyAckUpdateToReport(prev, res.acknowledgments));
      announce(res.message, '');
    } catch (caught) {
      if (
        controller.signal.aborted ||
        (caught instanceof DOMException && caught.name === 'AbortError') ||
        (caught instanceof Error && caught.name === 'AbortError')
      ) {
        return;
      }
      if (!stillCurrent()) return;
      announce('', caught instanceof Error ? caught.message : 'Could not reopen discrepancy.');
    } finally {
      if (abortRef.current === controller) abortRef.current = null;
      if (requestIdRef.current === reqId) {
        busyRef.current = false;
        if (mountedRef.current) setBusy(false);
      }
    }
  }

  const reportItems = report ? records(report.items) : [];
  const byStatus = report ? object(report.by_status) : {};

  return (
    <div className="quotation-check-page">
      <p className="breadcrumb">
        <Link to="/projects">Courses, series, and projects</Link> /{' '}
        <Link to={`/projects/${encodeURIComponent(projectId)}`}>{text(project.title)}</Link> /
        Quotation check
      </p>

      <section className="page-intro">
        <p className="eyebrow">Quotation check</p>
        <h1>Check draft quotations</h1>
        <p className="lede">
          Compare a .docx (including Google Docs unlinked-Zotero exports, body paragraphs, and
          footnotes/endnotes), Markdown, or plain-text draft against matched library copies.
        </p>
        {archived ? <p className="status-badge">Archived project</p> : null}
      </section>

      <LiveRegions status={statusMessage} error={errorMessage} />

      <section
        className="projects-section quotation-check-upload-section"
        aria-labelledby="qc-upload-heading"
      >
        <h2 id="qc-upload-heading">Draft to check</h2>
        <form
          className="editor-form quotation-check-form"
          onSubmit={(e) => void handleSubmitCheck(e)}
        >
          <label htmlFor="quotation-draft-file">
            Draft file (.docx, .md, or .txt){' '}
            <span className="optional">(optional if pasting text)</span>
          </label>
          <input
            id="quotation-draft-file"
            type="file"
            accept=".docx,.md,.markdown,.txt"
            onChange={(e) => void handleFileChange(e)}
          />
          {selectedFileName ? (
            <p className="hint">
              Selected file: <strong>{selectedFileName}</strong>{' '}
              <button
                type="button"
                className="secondary"
                onClick={() => {
                  fileReadSeqRef.current += 1;
                  readingFileRef.current = false;
                  setReadingFile(false);
                  setSelectedFileName('');
                  setSelectedFileBase64('');
                }}
              >
                Clear file
              </button>
            </p>
          ) : null}

          <label htmlFor="quotation-draft-format">Draft format</label>
          <select
            id="quotation-draft-format"
            value={draftFormat}
            onChange={(e) => setDraftFormat(e.target.value)}
          >
            <option value="auto">Auto-detect from file or text</option>
            <option value="docx">Word (.docx)</option>
            <option value="markdown">Markdown (.md)</option>
            <option value="txt">Plain text (.txt)</option>
          </select>

          <label htmlFor="quotation-draft-text">
            Or paste Markdown / plain-text draft{' '}
            <span className="optional">(used when no file is selected)</span>
          </label>
          <textarea
            id="quotation-draft-text"
            rows={7}
            value={draftText}
            onChange={(e) => setDraftText(e.target.value)}
            placeholder="Paste draft paragraphs, blockquotes, and footnotes here…"
          />

          <div className="form-actions">
            <button type="submit" aria-disabled={busy || readingFile}>
              {readingFile ? 'Loading file…' : busy ? 'Checking…' : 'Check quotations'}
            </button>
          </div>
        </form>
      </section>

      {report ? (
        <section
          className="projects-section quotation-check-report"
          aria-labelledby="qc-report-heading"
        >
          <h2 id="qc-report-heading" ref={reportHeadingRef} tabIndex={-1}>
            Quotation check report — {text(report.draft_name, 'Draft')}
          </h2>

          {report.truncated === true ? (
            <p className="notice">
              Partial coverage: this draft contains {number(report.total_quotations_found)}{' '}
              quotations, exceeding the {number(report.max_draft_items)}-quotation per-check limit.
              Only the first {number(report.max_draft_items)} were checked; split the draft to check
              remaining quotations.
            </p>
          ) : null}

          <dl className="quotation-summary-grid">
            <div>
              <dt>Total checked</dt>
              <dd>{number(report.total_quotations)}</dd>
            </div>
            <div>
              <dt>Open discrepancies</dt>
              <dd>{number(report.open_discrepancies_count)}</dd>
            </div>
            <div>
              <dt>Acknowledged (not verified)</dt>
              <dd>{number(report.acknowledged_count)}</dd>
            </div>
            <div>
              <dt>Not in library</dt>
              <dd>{number(byStatus.not_in_library)}</dd>
            </div>
            <div>
              <dt>Embedded (“quoted in”)</dt>
              <dd>{number(byStatus.embedded_quotation)}</dd>
            </div>
            <div>
              <dt>Locator mismatch</dt>
              <dd>{number(byStatus.locator_mismatch)}</dd>
            </div>
            <div>
              <dt>Wording drift</dt>
              <dd>{number(byStatus.wording_drift)}</dd>
            </div>
            <div>
              <dt>Verified</dt>
              <dd>{number(byStatus.verified)}</dd>
            </div>
          </dl>

          {reportItems.length > 0 ? (
            <ol className="quotation-report-list">
              {reportItems.map((item, idx) => (
                <QuotationCheckItemCard
                  key={text(item.item_id, String(idx))}
                  item={item}
                  displayNumber={idx + 1}
                  archived={archived}
                  busy={busy}
                  onAcknowledge={handleAcknowledge}
                  onRevoke={handleRevoke}
                  buttonRef={registerButton}
                />
              ))}
            </ol>
          ) : (
            <p className="empty-state">
              No quotations were found in this draft. Rendered citation titles in Zotero footnotes
              are recognized as citations rather than quotations.
            </p>
          )}
        </section>
      ) : null}

      <section className="projects-section" aria-labelledby="qc-acks-heading">
        <h2 id="qc-acks-heading" ref={acksHeadingRef} tabIndex={-1}>
          Project discrepancy acknowledgments
        </h2>
        <p className="hint">
          Acknowledging a discrepancy records your editorial reason without verifying the quotation
          and automatically expires whenever the quoted text or cited locator changes.
        </p>
        {acknowledgments.length > 0 ? (
          <ul className="quotation-ack-history">
            {acknowledgments.map((ack) => {
              const ackId = text(ack.acknowledgment_id);
              const isActive = ack.active === true;
              const status = text(ack.issue_status);
              return (
                <li key={ackId} className="quotation-ack-history-item">
                  <div className="quotation-check-item-header">
                    <strong>{STATUS_BADGE_LABELS[status] ?? status}</strong>
                    <span className="status-badge">{isActive ? 'Active' : 'Reopened'}</span>
                  </div>
                  {text(ack.quote_excerpt) ? (
                    <p className="quotation-ack-quote">“{text(ack.quote_excerpt)}”</p>
                  ) : null}
                  <p>
                    <strong>Reason:</strong> {text(ack.reason)}
                  </p>
                  <p className="hint">
                    {text(ack.draft_label) ? `${text(ack.draft_label)} · ` : ''}
                    {text(ack.cited_locator) ? `Cited locator: ${text(ack.cited_locator)} · ` : ''}
                    Recorded {text(ack.created_at)}
                  </p>
                  {isActive && !archived ? (
                    <button
                      type="button"
                      className="secondary"
                      aria-disabled={busy}
                      onClick={() => void handleRevoke(ackId, '', makeClientRequestId('qcr'))}
                    >
                      Reopen acknowledgment
                    </button>
                  ) : null}
                </li>
              );
            })}
          </ul>
        ) : (
          <p className="empty-state">
            No quotation-check acknowledgments recorded for this Project.
          </p>
        )}
      </section>
    </div>
  );
}

export function QuotationCheckPage() {
  const location = useLocation();
  const address = location.pathname + location.search;
  const query = usePage(address);

  if (!query.data) {
    return <QuotationCheckLoading query={query} status="" error={query.error?.message ?? ''} />;
  }
  const data = object(query.data.data);
  const project = object(data.project);
  const initialReport =
    data.report && typeof data.report === 'object' && !Array.isArray(data.report)
      ? object(data.report)
      : null;

  return (
    <QuotationCheckContent
      key={text(project.id)}
      project={project}
      initialAcknowledgments={records(data.acknowledgments)}
      initialReport={initialReport}
      address={address}
    />
  );
}
