import {
  useEffect,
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
import {
  LiveRegions,
  MAX_DOCX_BYTES,
  MAX_TEXT_BYTES,
  QuotationAcknowledgmentsList,
  QuotationReportSummary,
  applyAckUpdateToReport,
  encodeBase64,
} from '../components/QuotationCheckView';
import { object, records, text } from './AdminShared';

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

          <QuotationReportSummary
            report={report}
            archived={archived}
            busy={busy}
            onAcknowledge={handleAcknowledge}
            onRevoke={handleRevoke}
            buttonRef={registerButton}
            itemHeadingLevel={3}
          />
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
        <QuotationAcknowledgmentsList
          acknowledgments={acknowledgments}
          archived={archived}
          busy={busy}
          onRevoke={handleRevoke}
        />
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
