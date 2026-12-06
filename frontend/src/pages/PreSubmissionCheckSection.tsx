import {
  useEffect,
  useId,
  useLayoutEffect,
  useRef,
  useState,
  type ChangeEvent,
  type FormEvent,
} from 'react';
import { apiQuotationAck, type Fields, type JsonObject, type UiPage } from '../api';
import { number, object, records, text } from './AdminShared';

const MAX_DOCX_BYTES = 20 * 1024 * 1024;
const MAX_TEXT_BYTES = 5 * 1024 * 1024;
const ASSISTIVE_TECH_SENTENCE =
  'I used assistive technology to read and write; it did not generate content.';

type RunAction = (
  path: string,
  fields: Fields,
  options?: {
    onSuccess?: (page: UiPage) => void;
    onError?: (message: string) => void;
    focusFallback?: () => HTMLElement | null;
    focusScope?: () => HTMLElement | null;
  },
) => Promise<UiPage | undefined>;

const SEVERITY_BADGE_LABELS: Record<string, string> = {
  critical: 'Critical',
  high: 'High',
  medium: 'Medium',
  warning: 'Warning',
  info: 'Info',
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

function isPlainRecord(value: unknown): value is JsonObject {
  return Boolean(value && typeof value === 'object' && !Array.isArray(value));
}

function countSentences(draftText: string): number {
  return draftText
    .trim()
    .split(/(?<=[.!?])\s+/)
    .map((part) => part.trim())
    .filter(Boolean).length;
}

function toggleAssistiveSentenceInDraft(
  currentText: string,
  enabled: boolean,
  hasAi: boolean,
  hasCourseLevel: boolean,
): string {
  const withoutSentence = currentText
    .replace(
      new RegExp(`\\s*${ASSISTIVE_TECH_SENTENCE.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}`, 'g'),
      '',
    )
    .trim();
  if (enabled) {
    let base = withoutSentence;
    if (hasAi && !hasCourseLevel) {
      const recordSentence =
        'Complete prompts, Agent CLI actions, and editorial decisions remain preserved in the project work record.';
      base = base.replace(recordSentence, '').trim();
    }
    return base ? `${base} ${ASSISTIVE_TECH_SENTENCE}` : ASSISTIVE_TECH_SENTENCE;
  }
  if (hasAi && !hasCourseLevel) {
    const recordSentence =
      'Complete prompts, Agent CLI actions, and editorial decisions remain preserved in the project work record.';
    if (!withoutSentence.includes(recordSentence)) {
      return `${withoutSentence} ${recordSentence}`.trim();
    }
  }
  return withoutSentence;
}

function recomputeReportReadiness(
  report: JsonObject,
  nextFindings: JsonObject[],
  pendingWorkNotesCount?: number,
): JsonObject {
  let blockingCount = 0;
  let ackCount = 0;
  let openQuotationDisc = 0;
  let qAckCount = 0;
  for (const item of nextFindings) {
    if (item.acknowledged === true) {
      ackCount += 1;
      if (text(item.section) === 'quotations') {
        qAckCount += 1;
      }
    } else if (item.blocking === true) {
      blockingCount += 1;
      if (text(item.section) === 'quotations') {
        openQuotationDisc += 1;
      }
    }
  }
  const pendingNotes =
    pendingWorkNotesCount !== undefined
      ? pendingWorkNotesCount
      : nextFindings.filter(
          (item) => text(item.kind) === 'pending_work_note' && item.blocking === true,
        ).length;
  const ready = blockingCount === 0 && pendingNotes === 0;
  const prevCounts = object(report.counts);
  const softGateNotice = ready
    ? 'Ready (soft gate): no unacknowledged blocking findings or unconfirmed agent-dictated Work notes remain. Exporting and submission are never blocked.'
    : `Review recommended (soft gate): ${blockingCount} unacknowledged blocking ${blockingCount === 1 ? 'item remains' : 'items remain'}. Exporting and submission are never blocked.`;
  return {
    ...report,
    ready,
    ready_status: ready ? 'ready' : 'needs_review',
    soft_gate_notice: softGateNotice,
    findings: nextFindings,
    counts: {
      ...prevCounts,
      blocking_count: blockingCount,
      acknowledged_count: ackCount,
      quotation_open_discrepancies: openQuotationDisc,
      quotation_acknowledged: qAckCount,
      pending_work_note_count: pendingNotes,
    },
  };
}

function FindingCard({
  finding,
  displayNumber,
  archived,
  busy,
  onAckQuotation,
  onRevokeQuotation,
  onAckPreSub,
  onRevokePreSub,
  onConfirmNote,
  onDismissNote,
  onConfirmProofread,
  actionButtonRef,
}: {
  finding: JsonObject;
  displayNumber: number;
  archived: boolean;
  busy: boolean;
  onAckQuotation: (finding: JsonObject, reason: string, requestId: string) => Promise<boolean>;
  onRevokeQuotation: (ackId: string, findingId: string, requestId: string) => Promise<void>;
  onAckPreSub: (finding: JsonObject, reason: string, requestId: string) => Promise<boolean>;
  onRevokePreSub: (ackId: string, findingId: string, requestId: string) => Promise<void>;
  onConfirmNote: (noteId: string) => Promise<void>;
  onDismissNote: (noteId: string, reason: string) => Promise<void>;
  onConfirmProofread: (
    passId: string,
    editId: string,
    decision: 'adopted' | 'rejected' | 'rewritten',
  ) => Promise<void>;
  actionButtonRef: (key: string, el: HTMLButtonElement | null) => void;
}) {
  const findingId = text(finding.finding_id, String(displayNumber));
  const section = text(finding.section);
  const severity = text(finding.severity, 'info');
  const sevLabel = SEVERITY_BADGE_LABELS[severity] ?? severity;
  const acknowledged = finding.acknowledged === true;
  const blocking = finding.blocking === true;
  const remediationKind = text(finding.remediation_kind);
  const target = object(finding.target);
  const ackObj = object(finding.acknowledgment);
  const expiredAck = object(finding.expired_acknowledgment);
  const remediationSteps = Array.isArray(finding.remediation)
    ? finding.remediation.filter((entry): entry is string => typeof entry === 'string')
    : [];

  const [ackOpen, setAckOpen] = useState(false);
  const [ackReason, setAckReason] = useState('');
  const [ackError, setAckError] = useState('');
  const [dismissReason, setDismissReason] = useState('');
  const reqIdRef = useRef<string | null>(null);
  const restoreAckFocusRef = useRef(false);
  const ackTriggerRef = useRef<HTMLButtonElement | null>(null);
  const reasonInputId = useId();
  const dismissInputId = useId();
  const headingId = `psc-finding-${findingId}`;

  useLayoutEffect(() => {
    if (!ackOpen && restoreAckFocusRef.current) {
      restoreAckFocusRef.current = false;
      ackTriggerRef.current?.focus({ preventScroll: false });
    }
  }, [ackOpen]);

  const canAcknowledge =
    !archived &&
    !acknowledged &&
    (remediationKind === 'quotation' ||
      remediationKind === 'proofread_confirm' ||
      remediationKind === 'record_completeness' ||
      remediationKind === 'acknowledge_only');

  return (
    <li>
      <article
        className={`pre-submission-finding pre-submission-finding--${severity}${acknowledged ? ' pre-submission-finding--acknowledged' : ''}`}
        aria-labelledby={headingId}
      >
        <div className="pre-submission-finding-header">
          <h4 id={headingId}>
            {displayNumber}. {text(finding.title, `Finding ${displayNumber}`)}
          </h4>
          <div className="quotation-check-badges">
            <span className={`status-badge pre-submission-severity--${severity}`}>{sevLabel}</span>
            {acknowledged ? (
              <span className="status-badge">Acknowledged</span>
            ) : blocking ? (
              <span className="status-badge">Needs attention</span>
            ) : (
              <span className="status-badge">Advisory</span>
            )}
          </div>
        </div>

        <p>{text(finding.summary)}</p>

        {text(expiredAck.acknowledgment_id) ? (
          <p className="notice quotation-expired-notice">
            Prior acknowledgment expired because the underlying draft quote or record changed.
            Re-verify or acknowledge again with a current reason.
          </p>
        ) : null}

        {remediationSteps.length > 0 && !acknowledged ? (
          <p className="hint">
            <strong>Remediation:</strong> {remediationSteps.join(' ')}
          </p>
        ) : null}

        {acknowledged && text(ackObj.reason) ? (
          <p className="hint">
            <strong>Recorded reason:</strong> {text(ackObj.reason)}
          </p>
        ) : null}

        {remediationKind === 'work_note' && !archived ? (
          <div className="pre-submission-remediation">
            <div className="form-actions">
              <button
                type="button"
                aria-disabled={busy}
                onClick={() => {
                  if (busy) return;
                  void onConfirmNote(text(target.note_id));
                }}
              >
                Confirm Work note as my work
              </button>
            </div>
            <div className="pre-submission-inline-dismiss">
              <label htmlFor={dismissInputId}>
                Dismiss reason <span className="optional">(optional)</span>
              </label>
              <div className="form-actions">
                <input
                  id={dismissInputId}
                  type="text"
                  maxLength={1000}
                  value={dismissReason}
                  onChange={(event) => setDismissReason(event.target.value)}
                  placeholder="Optional reason for dismissing provisional note"
                />
                <button
                  type="button"
                  className="secondary"
                  aria-disabled={busy}
                  onClick={() => {
                    if (busy) return;
                    void onDismissNote(text(target.note_id), dismissReason);
                  }}
                >
                  Dismiss Work note
                </button>
              </div>
            </div>
          </div>
        ) : null}

        {remediationKind === 'proofread_confirm' && !acknowledged && !archived ? (
          <div className="pre-submission-remediation">
            <p className="hint">
              Confirm how you handled suggestion <code>{text(target.edit_id)}</code> (pass{' '}
              <code>{text(target.pass_id)}</code>):
            </p>
            <div className="form-actions">
              {(['adopted', 'rejected', 'rewritten'] as const).map((choice) => (
                <button
                  key={choice}
                  type="button"
                  className="secondary"
                  aria-disabled={busy}
                  onClick={() => {
                    if (busy) return;
                    void onConfirmProofread(text(target.pass_id), text(target.edit_id), choice);
                  }}
                >
                  Confirm {choice}
                </button>
              ))}
            </div>
          </div>
        ) : null}

        {canAcknowledge ? (
          <div className="quotation-ack-controls">
            {!ackOpen ? (
              <button
                ref={(el) => {
                  ackTriggerRef.current = el;
                  actionButtonRef(`ack:${findingId}`, el);
                }}
                type="button"
                className="secondary"
                aria-disabled={busy}
                onClick={() => {
                  if (busy) return;
                  setAckError('');
                  reqIdRef.current = makeClientRequestId('psack');
                  setAckOpen(true);
                }}
              >
                Acknowledge with reason
              </button>
            ) : (
              <form
                className="quotation-ack-form"
                onSubmit={(event: FormEvent) => {
                  event.preventDefault();
                  if (busy) return;
                  const trimmed = ackReason.trim();
                  if (!trimmed) {
                    setAckError(
                      'Provide a short reason explaining why you are acknowledging this finding.',
                    );
                    return;
                  }
                  setAckError('');
                  const requestId = reqIdRef.current ?? makeClientRequestId('psack');
                  reqIdRef.current = requestId;
                  const promise =
                    section === 'quotations'
                      ? onAckQuotation(finding, trimmed, requestId)
                      : onAckPreSub(finding, trimmed, requestId);
                  void promise.then((saved) => {
                    if (saved) {
                      setAckOpen(false);
                      setAckReason('');
                      reqIdRef.current = null;
                    }
                  });
                }}
              >
                <label htmlFor={reasonInputId}>Reason for acknowledging</label>
                <input
                  id={reasonInputId}
                  type="text"
                  maxLength={2000}
                  value={ackReason}
                  onChange={(event) => setAckReason(event.target.value)}
                  placeholder="e.g., Verified offline or course does not require transcript"
                  required
                />
                {ackError ? (
                  <p className="notice review-error" role="alert">
                    {ackError}
                  </p>
                ) : null}
                <div className="form-actions">
                  <button type="submit" aria-disabled={busy}>
                    Save acknowledgment
                  </button>
                  <button
                    type="button"
                    className="secondary"
                    aria-disabled={busy}
                    onClick={() => {
                      restoreAckFocusRef.current = true;
                      setAckOpen(false);
                      setAckError('');
                      reqIdRef.current = null;
                    }}
                  >
                    Cancel
                  </button>
                </div>
              </form>
            )}
          </div>
        ) : null}

        {acknowledged && text(ackObj.acknowledgment_id) && !archived ? (
          <div className="quotation-ack-controls">
            <button
              ref={(el) => actionButtonRef(`revoke:${findingId}`, el)}
              type="button"
              className="secondary"
              aria-disabled={busy}
              onClick={() => {
                if (busy) return;
                const reqId = makeClientRequestId('psrev');
                if (section === 'quotations') {
                  void onRevokeQuotation(text(ackObj.acknowledgment_id), findingId, reqId);
                } else {
                  void onRevokePreSub(text(ackObj.acknowledgment_id), findingId, reqId);
                }
              }}
            >
              Reopen finding
            </button>
          </div>
        ) : null}
      </article>
    </li>
  );
}

export function PreSubmissionCheckSection({
  project,
  workRecord,
  initialReport = null,
  busy,
  runAction,
  announceStatus,
  announceError,
}: {
  project: JsonObject;
  workRecord: JsonObject;
  initialReport?: JsonObject | null;
  busy: boolean;
  runAction: RunAction;
  announceStatus: (message: string) => void;
  announceError: (message: string) => void;
}) {
  const projectId = text(project.id);
  const encodedId = encodeURIComponent(projectId);
  const archived = project.archived === true;
  const includeAssistivePref = project.include_assistive_technology_disclosure === true;

  const [report, setReport] = useState<JsonObject | null>(
    isPlainRecord(initialReport) ? initialReport : null,
  );
  const [draftFilename, setDraftFilename] = useState('');
  const [draftFormat, setDraftFormat] = useState('auto');
  const [draftBase64, setDraftBase64] = useState('');
  const [draftText, setDraftText] = useState('');
  const [lastSubmittedFields, setLastSubmittedFields] = useState<Fields | null>(null);

  const [disclosureText, setDisclosureText] = useState(
    isPlainRecord(initialReport) ? text(object(initialReport.disclosure_draft).text) : '',
  );
  const [disclosureEdited, setDisclosureEdited] = useState(false);

  const [localBusy, setLocalBusy] = useState(false);
  const [localStatus, setLocalStatus] = useState('');
  const [localError, setLocalError] = useState('');

  const mountedRef = useRef(false);
  const copyReqIdRef = useRef(0);
  const ackAbortRef = useRef<AbortController | null>(null);
  const fileReadIdRef = useRef(0);
  const sectionHeadingRef = useRef<HTMLHeadingElement>(null);
  const reportHeadingRef = useRef<HTMLHeadingElement>(null);
  const findingsHeadingRef = useRef<HTMLHeadingElement>(null);
  const copyButtonRef = useRef<HTMLButtonElement>(null);
  const actionButtonRefs = useRef<Record<string, HTMLButtonElement | null>>({});

  const fileInputId = useId();
  const formatSelectId = useId();
  const pasteInputId = useId();
  const assistiveToggleId = useId();
  const disclosureTextareaId = useId();

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      copyReqIdRef.current += 1;
      fileReadIdRef.current += 1;
      ackAbortRef.current?.abort();
    };
  }, []);

  useEffect(() => {
    if (isPlainRecord(initialReport)) {
      setReport(initialReport);
      setDisclosureText(text(object(initialReport.disclosure_draft).text));
      setDisclosureEdited(false);
    }
  }, [initialReport]);

  const effectiveBusy = busy || localBusy;

  async function handleFileChange(event: ChangeEvent<HTMLInputElement>) {
    const file = event.target.files?.[0];
    setLocalError('');
    if (!file) {
      setDraftBase64('');
      setDraftFilename('');
      return;
    }
    const lower = file.name.toLowerCase();
    const isDocx = lower.endsWith('.docx');
    const isMd = lower.endsWith('.md') || lower.endsWith('.markdown');
    const isTxt = lower.endsWith('.txt');
    if (!isDocx && !isMd && !isTxt) {
      const msg = 'Choose a .docx, .md, or .txt exported draft file.';
      setLocalError(msg);
      announceError(msg);
      event.target.value = '';
      return;
    }
    const limit = isDocx ? MAX_DOCX_BYTES : MAX_TEXT_BYTES;
    if (file.size > limit) {
      const msg = `Selected file exceeds the ${limit.toLocaleString()} byte safety limit.`;
      setLocalError(msg);
      announceError(msg);
      event.target.value = '';
      return;
    }
    const readId = ++fileReadIdRef.current;
    try {
      const buffer = await file.arrayBuffer();
      if (!mountedRef.current || fileReadIdRef.current !== readId) return;
      const bytes = new Uint8Array(buffer);
      setDraftBase64(encodeBase64(bytes));
      setDraftFilename(file.name);
      setDraftFormat(isDocx ? 'docx' : isMd ? 'md' : 'txt');
      const statusMsg = `Loaded ${file.name} (${file.size.toLocaleString()} bytes) for pre-submission check.`;
      setLocalStatus(statusMsg);
      announceStatus(statusMsg);
    } catch {
      if (!mountedRef.current || fileReadIdRef.current !== readId) return;
      const msg = 'Could not read the selected draft file.';
      setLocalError(msg);
      announceError(msg);
    }
  }

  function submitCheck(fieldsToSubmit: Fields) {
    setLocalError('');
    setLocalStatus('');
    setLastSubmittedFields(fieldsToSubmit);
    void runAction(`/projects/${encodedId}/work-record/pre-submission-check`, fieldsToSubmit, {
      onSuccess: (page) => {
        const data = isPlainRecord(page.data) ? page.data : null;
        const nextReport =
          data && isPlainRecord(data.pre_submission_report) ? data.pre_submission_report : null;
        if (nextReport) {
          setReport(nextReport);
          setDisclosureText(text(object(nextReport.disclosure_draft).text));
          setDisclosureEdited(false);
        }
        requestAnimationFrame(() => {
          if (mountedRef.current) {
            reportHeadingRef.current?.focus({ preventScroll: false });
          }
        });
      },
      focusFallback: () => sectionHeadingRef.current,
    });
  }

  function handleRunSubmit(event: FormEvent) {
    event.preventDefault();
    if (effectiveBusy || archived) return;
    if (!draftBase64 && !draftText.trim()) {
      const msg = 'Choose a .docx, .md, or .txt file, or paste Markdown/plain-text draft content.';
      setLocalError(msg);
      announceError(msg);
      return;
    }
    const fields: Fields = {
      draft_filename: draftFilename || (draftText.trim() ? 'draft.md' : 'draft'),
      draft_format: draftFormat,
    };
    if (draftBase64) {
      fields.draft_base64 = draftBase64;
    } else {
      fields.draft_text = draftText;
    }
    submitCheck(fields);
  }

  async function handleAckQuotation(
    finding: JsonObject,
    reason: string,
    requestId: string,
  ): Promise<boolean> {
    if (effectiveBusy) return false;
    const target = object(finding.target);
    const findingId = text(finding.finding_id);
    setLocalBusy(true);
    setLocalError('');
    ackAbortRef.current?.abort();
    const controller = new AbortController();
    ackAbortRef.current = controller;
    try {
      const res = await apiQuotationAck(
        `/api/projects/${encodedId}/quotation-check/acknowledge`,
        {
          quote_text: text(target.quote_text),
          quote_sha256: text(target.quote_sha256),
          cited_locator: text(target.cited_locator),
          locator_sha256: text(target.locator_sha256),
          issue_status: text(target.issue_status),
          reason,
          draft_label: text(target.draft_location),
          source_work_id: text(target.source_work_id),
          source_passage_id: text(target.source_passage_id),
          request_id: requestId,
        },
        controller.signal,
      );
      if (!mountedRef.current) return false;
      setReport((cur) => {
        if (!cur) return cur;
        const nextFindings = records(cur.findings).map((item) =>
          text(item.finding_id) === findingId
            ? {
                ...item,
                acknowledged: true,
                blocking: false,
                acknowledgment: res.acknowledgment,
                expired_acknowledgment: null,
              }
            : item,
        );
        return recomputeReportReadiness(cur, nextFindings);
      });
      announceStatus(res.message);
      requestAnimationFrame(() => {
        if (mountedRef.current) {
          (actionButtonRefs.current[`revoke:${findingId}`] ?? findingsHeadingRef.current)?.focus({
            preventScroll: false,
          });
        }
      });
      return true;
    } catch (err) {
      if (err instanceof DOMException && err.name === 'AbortError') return false;
      const msg = err instanceof Error ? err.message : 'Could not save acknowledgment.';
      if (mountedRef.current) {
        setLocalError(msg);
        announceError(msg);
      }
      return false;
    } finally {
      if (mountedRef.current) setLocalBusy(false);
    }
  }

  async function handleRevokeQuotation(
    ackId: string,
    findingId: string,
    requestId: string,
  ): Promise<void> {
    if (effectiveBusy) return;
    setLocalBusy(true);
    setLocalError('');
    ackAbortRef.current?.abort();
    const controller = new AbortController();
    ackAbortRef.current = controller;
    try {
      const res = await apiQuotationAck(
        `/api/projects/${encodedId}/quotation-check/revoke`,
        { acknowledgment_id: ackId, request_id: requestId },
        controller.signal,
      );
      if (!mountedRef.current) return;
      setReport((cur) => {
        if (!cur) return cur;
        const nextFindings = records(cur.findings).map((item) =>
          text(item.finding_id) === findingId
            ? {
                ...item,
                acknowledged: false,
                blocking: true,
                acknowledgment: null,
              }
            : item,
        );
        return recomputeReportReadiness(cur, nextFindings);
      });
      announceStatus(res.message);
      requestAnimationFrame(() => {
        if (mountedRef.current) {
          (actionButtonRefs.current[`ack:${findingId}`] ?? findingsHeadingRef.current)?.focus({
            preventScroll: false,
          });
        }
      });
    } catch (err) {
      if (err instanceof DOMException && err.name === 'AbortError') return;
      const msg = err instanceof Error ? err.message : 'Could not reopen finding.';
      if (mountedRef.current) {
        setLocalError(msg);
        announceError(msg);
      }
    } finally {
      if (mountedRef.current) setLocalBusy(false);
    }
  }

  async function handleAckPreSub(
    finding: JsonObject,
    reason: string,
    requestId: string,
  ): Promise<boolean> {
    if (effectiveBusy) return false;
    const target = object(finding.target);
    const findingId = text(finding.finding_id);
    setLocalBusy(true);
    setLocalError('');
    ackAbortRef.current?.abort();
    const controller = new AbortController();
    ackAbortRef.current = controller;
    try {
      const res = await apiQuotationAck(
        `/api/projects/${encodedId}/work-record/pre-submission-check/acknowledge`,
        {
          finding_kind: text(target.finding_kind, text(finding.kind)),
          target_key: text(target.target_key),
          target_sha256: text(target.target_sha256),
          reason,
          finding_label: text(finding.title),
          request_id: requestId,
        },
        controller.signal,
      );
      if (!mountedRef.current) return false;
      setReport((cur) => {
        if (!cur) return cur;
        const nextFindings = records(cur.findings).map((item) =>
          text(item.finding_id) === findingId
            ? {
                ...item,
                acknowledged: true,
                blocking: false,
                acknowledgment: res.acknowledgment,
                expired_acknowledgment: null,
              }
            : item,
        );
        return recomputeReportReadiness(cur, nextFindings);
      });
      announceStatus(res.message);
      requestAnimationFrame(() => {
        if (mountedRef.current) {
          (actionButtonRefs.current[`revoke:${findingId}`] ?? findingsHeadingRef.current)?.focus({
            preventScroll: false,
          });
        }
      });
      return true;
    } catch (err) {
      if (err instanceof DOMException && err.name === 'AbortError') return false;
      const msg = err instanceof Error ? err.message : 'Could not save acknowledgment.';
      if (mountedRef.current) {
        setLocalError(msg);
        announceError(msg);
      }
      return false;
    } finally {
      if (mountedRef.current) setLocalBusy(false);
    }
  }

  async function handleRevokePreSub(
    ackId: string,
    findingId: string,
    requestId: string,
  ): Promise<void> {
    if (effectiveBusy) return;
    setLocalBusy(true);
    setLocalError('');
    ackAbortRef.current?.abort();
    const controller = new AbortController();
    ackAbortRef.current = controller;
    try {
      const res = await apiQuotationAck(
        `/api/projects/${encodedId}/work-record/pre-submission-check/revoke`,
        { acknowledgment_id: ackId, request_id: requestId },
        controller.signal,
      );
      if (!mountedRef.current) return;
      setReport((cur) => {
        if (!cur) return cur;
        const nextFindings = records(cur.findings).map((item) =>
          text(item.finding_id) === findingId
            ? {
                ...item,
                acknowledged: false,
                blocking: true,
                acknowledgment: null,
              }
            : item,
        );
        return recomputeReportReadiness(cur, nextFindings);
      });
      announceStatus(res.message);
      requestAnimationFrame(() => {
        if (mountedRef.current) {
          (actionButtonRefs.current[`ack:${findingId}`] ?? findingsHeadingRef.current)?.focus({
            preventScroll: false,
          });
        }
      });
    } catch (err) {
      if (err instanceof DOMException && err.name === 'AbortError') return;
      const msg = err instanceof Error ? err.message : 'Could not reopen finding.';
      if (mountedRef.current) {
        setLocalError(msg);
        announceError(msg);
      }
    } finally {
      if (mountedRef.current) setLocalBusy(false);
    }
  }

  async function handleConfirmNote(noteId: string): Promise<void> {
    await runAction(
      `/projects/${encodedId}/work-record/notes/confirm`,
      { note_id: noteId },
      {
        onSuccess: () => {
          setReport((cur) => {
            if (!cur) return cur;
            const nextFindings = records(cur.findings).filter(
              (item) =>
                !(
                  text(item.kind) === 'pending_work_note' &&
                  text(object(item.target).note_id) === noteId
                ),
            );
            const remainingNotes = nextFindings.filter(
              (item) => text(item.kind) === 'pending_work_note',
            ).length;
            return recomputeReportReadiness(cur, nextFindings, remainingNotes);
          });
        },
        focusFallback: () => findingsHeadingRef.current ?? reportHeadingRef.current,
      },
    );
  }

  async function handleDismissNote(noteId: string, reason: string): Promise<void> {
    await runAction(
      `/projects/${encodedId}/work-record/notes/dismiss`,
      { note_id: noteId, reason },
      {
        onSuccess: () => {
          setReport((cur) => {
            if (!cur) return cur;
            const nextFindings = records(cur.findings).filter(
              (item) =>
                !(
                  text(item.kind) === 'pending_work_note' &&
                  text(object(item.target).note_id) === noteId
                ),
            );
            const remainingNotes = nextFindings.filter(
              (item) => text(item.kind) === 'pending_work_note',
            ).length;
            return recomputeReportReadiness(cur, nextFindings, remainingNotes);
          });
        },
        focusFallback: () => findingsHeadingRef.current ?? reportHeadingRef.current,
      },
    );
  }

  async function handleConfirmProofread(
    passId: string,
    editId: string,
    decision: 'adopted' | 'rejected' | 'rewritten',
  ): Promise<void> {
    await runAction(
      `/projects/${encodedId}/work-record/proofread/confirm`,
      {
        pass_id: passId,
        decisions_json: JSON.stringify({ [editId]: decision }),
      },
      {
        onSuccess: () => {
          setReport((cur) => {
            if (!cur) return cur;
            const nextFindings = records(cur.findings).filter((item) => {
              if (text(item.kind) !== 'proofread_ambiguous_edit') return true;
              const t = object(item.target);
              return !(text(t.pass_id) === passId && text(t.edit_id) === editId);
            });
            return recomputeReportReadiness(cur, nextFindings);
          });
        },
        focusFallback: () => findingsHeadingRef.current ?? reportHeadingRef.current,
      },
    );
  }

  function handleToggleAssistiveTech(nextEnabled: boolean) {
    if (effectiveBusy || archived) return;
    void runAction(
      `/projects/${encodedId}/work-record/pre-submission-check/assistive-tech`,
      { enabled: nextEnabled ? 'true' : 'false' },
      {
        onSuccess: () => {
          if (report) {
            const disc = object(report.disclosure_draft);
            const hasAi = disc.has_ai_assistance === true;
            const hasCourseLevel = Boolean(text(disc.course_ai_level));
            const updatedGenerated = toggleAssistiveSentenceInDraft(
              text(disc.text),
              nextEnabled,
              hasAi,
              hasCourseLevel,
            );
            setReport((cur) => {
              if (!cur) return cur;
              return {
                ...cur,
                disclosure_draft: {
                  ...object(cur.disclosure_draft),
                  text: updatedGenerated,
                  sentence_count: countSentences(updatedGenerated),
                  include_assistive_technology_disclosure: nextEnabled,
                },
              };
            });
            if (!disclosureEdited) {
              setDisclosureText(updatedGenerated);
            }
          }
        },
      },
    );
  }

  function handleCopyDisclosure() {
    const textToCopy = disclosureText.trim();
    if (!textToCopy) return;
    if (!navigator.clipboard || typeof navigator.clipboard.writeText !== 'function') {
      setLocalError(
        'Clipboard copy is unavailable in this browser; select and copy the disclosure text directly.',
      );
      return;
    }
    const reqId = ++copyReqIdRef.current;
    const triggerEl = copyButtonRef.current;
    void navigator.clipboard.writeText(textToCopy).then(
      () => {
        if (!mountedRef.current || copyReqIdRef.current !== reqId) return;
        setLocalStatus('Copied AI disclosure draft to clipboard.');
        announceStatus('Copied AI disclosure draft to clipboard.');
        if (document.activeElement === triggerEl) {
          triggerEl?.focus({ preventScroll: false });
        }
      },
      () => {
        if (!mountedRef.current || copyReqIdRef.current !== reqId) return;
        setLocalError(
          'Could not copy automatically; select and copy the disclosure text directly.',
        );
      },
    );
  }

  const reportObj = report;
  const counts = reportObj ? object(reportObj.counts) : {};
  const findings = reportObj ? records(reportObj.findings) : [];
  const sections = reportObj ? object(reportObj.sections) : {};
  const proofreadSection = object(sections.proofreading);
  const proofreadPasses = records(proofreadSection.passes);
  const completenessSection = object(sections.record_completeness);
  const disclosureObj = reportObj ? object(reportObj.disclosure_draft) : {};
  const generatedDisclosure = text(disclosureObj.text);
  const courseAiLevel = text(disclosureObj.course_ai_level);
  const ready = reportObj?.ready === true;
  const pendingWorkNotesLive = records(workRecord.pending_work_notes);

  return (
    <section
      className="projects-section pre-submission-section"
      aria-labelledby="pre-submission-check-heading"
    >
      <h2 id="pre-submission-check-heading" ref={sectionHeadingRef} tabIndex={-1}>
        Pre-submission check
      </h2>
      <p>
        Review your final exported <code>.docx</code>, <code>.md</code>, or <code>.txt</code> draft
        before submitting: checks body and footnote quotations, reconciles proofreading passes,
        flags unconfirmed agent-dictated Work notes, checks chat/evidence completeness, and drafts a
        2–4 sentence AI disclosure. <strong>Ready</strong> is a soft gate and never blocks exporting
        or submitting.
      </p>

      {localStatus ? <p className="notice">{localStatus}</p> : null}
      {localError ? <p className="notice review-error">{localError}</p> : null}

      <div className="pre-submission-assistive-pref">
        <label className="checkbox-row" htmlFor={assistiveToggleId}>
          <input
            id={assistiveToggleId}
            type="checkbox"
            checked={includeAssistivePref}
            disabled={archived || effectiveBusy}
            onChange={(event) => handleToggleAssistiveTech(event.target.checked)}
          />
          <span>
            Include optional assistive-technology disclosure sentence (off by default; remembered
            for this Project)
          </span>
        </label>
        <p className="hint">
          Assistive technology (read-aloud, on-device text recognition, screen readers,
          magnification, and speech-to-text of your own words) is never counted as generative AI.
        </p>
      </div>

      {archived ? (
        <p className="hint">
          This project is archived. Restore it before running a new pre-submission check.
        </p>
      ) : (
        <form className="editor-form pre-submission-form" onSubmit={handleRunSubmit}>
          <div className="form-grid">
            <div>
              <label htmlFor={fileInputId}>Exported draft file (.docx, .md, or .txt)</label>
              <input
                id={fileInputId}
                type="file"
                accept=".docx,.md,.markdown,.txt"
                onChange={(event) => void handleFileChange(event)}
              />
            </div>
            <div>
              <label htmlFor={formatSelectId}>Draft format</label>
              <select
                id={formatSelectId}
                value={draftFormat}
                onChange={(event) => setDraftFormat(event.target.value)}
              >
                <option value="auto">Auto-detect from file</option>
                <option value="docx">Word (.docx)</option>
                <option value="md">Markdown (.md)</option>
                <option value="txt">Plain text (.txt)</option>
              </select>
            </div>
          </div>

          <label htmlFor={pasteInputId}>
            Or paste Markdown / plain-text draft <span className="optional">(optional)</span>
          </label>
          <textarea
            id={pasteInputId}
            rows={5}
            value={draftText}
            onChange={(event) => setDraftText(event.target.value)}
            placeholder="Paste exported Markdown or plain-text draft if not choosing a file above"
          />

          <div className="form-actions">
            <button type="submit" aria-disabled={effectiveBusy}>
              {effectiveBusy ? 'Checking draft…' : 'Run pre-submission check'}
            </button>
            {lastSubmittedFields ? (
              <button
                type="button"
                className="secondary"
                aria-disabled={effectiveBusy}
                onClick={() => {
                  if (!effectiveBusy) submitCheck(lastSubmittedFields);
                }}
              >
                Re-run check
              </button>
            ) : null}
          </div>
        </form>
      )}

      {reportObj ? (
        <div className="pre-submission-report">
          <div
            className={`pre-submission-gate-banner ${ready ? 'pre-submission-gate-banner--ready' : 'pre-submission-gate-banner--review'}`}
          >
            <h3 ref={reportHeadingRef} id="pre-submission-report-heading" tabIndex={-1}>
              Pre-submission report: {text(object(reportObj.draft).filename, 'Draft')}
            </h3>
            <p className="pre-submission-gate-status">
              <span className="status-badge">
                {ready ? 'Ready (soft gate)' : 'Review recommended (soft gate)'}
              </span>{' '}
              <span>{text(reportObj.soft_gate_notice)}</span>
            </p>
            <p className="hint">{text(reportObj.spoken_summary)}</p>
          </div>

          <dl className="work-record-summary-grid pre-submission-counts">
            <div>
              <dt>Blocking items</dt>
              <dd>{number(counts.blocking_count)}</dd>
            </div>
            <div>
              <dt>Acknowledged items</dt>
              <dd>{number(counts.acknowledged_count)}</dd>
            </div>
            <div>
              <dt>Quotations checked</dt>
              <dd>
                {number(counts.total_quotations)} ({number(counts.quotation_open_discrepancies)}{' '}
                open)
              </dd>
            </div>
            <div>
              <dt>Proofreading passes</dt>
              <dd>{number(counts.proofread_pass_count)}</dd>
            </div>
            <div>
              <dt>Pending Work notes</dt>
              <dd>
                {pendingWorkNotesLive.length > 0
                  ? pendingWorkNotesLive.length
                  : number(counts.pending_work_note_count)}
              </dd>
            </div>
            <div>
              <dt>Agent CLI actions</dt>
              <dd>{number(counts.agent_cli_action_count)}</dd>
            </div>
            <div>
              <dt>Linked chats / external evidence</dt>
              <dd>
                {number(counts.linked_conversation_count)} /{' '}
                {number(counts.external_chat_attachment_count)}
              </dd>
            </div>
          </dl>

          <div className="pre-submission-subsection">
            <h3 ref={findingsHeadingRef} id="pre-submission-findings-heading" tabIndex={-1}>
              Severity-ordered findings ({findings.length})
            </h3>
            {findings.length > 0 ? (
              <ol className="project-card-list pre-submission-finding-list">
                {findings.map((finding, idx) => (
                  <FindingCard
                    key={text(finding.finding_id, String(idx))}
                    finding={finding}
                    displayNumber={idx + 1}
                    archived={archived}
                    busy={effectiveBusy}
                    onAckQuotation={handleAckQuotation}
                    onRevokeQuotation={handleRevokeQuotation}
                    onAckPreSub={handleAckPreSub}
                    onRevokePreSub={handleRevokePreSub}
                    onConfirmNote={handleConfirmNote}
                    onDismissNote={handleDismissNote}
                    onConfirmProofread={handleConfirmProofread}
                    actionButtonRef={(key, el) => {
                      actionButtonRefs.current[key] = el;
                    }}
                  />
                ))}
              </ol>
            ) : (
              <p className="empty-state">
                No quotation issues, ambiguous proofreading outcomes, pending Work notes, or
                record-completeness gaps flagged.
              </p>
            )}
          </div>

          <div className="pre-submission-subsection">
            <h3>Reconciled proofreading pass outcomes</h3>
            {proofreadPasses.length > 0 ? (
              <ul className="project-card-list">
                {proofreadPasses.map((pass) => {
                  const pid = text(pass.pass_id);
                  return (
                    <li key={pid} className="project-card">
                      <p>
                        <strong>Pass {pid}</strong> ({text(pass.agent_name, 'Agent')}):{' '}
                        {number(pass.adopted_count)} adopted, {number(pass.rejected_count)}{' '}
                        rejected, {number(pass.rewritten_count)} rewritten,{' '}
                        {number(pass.ambiguous_count)} ambiguous.
                      </p>
                    </li>
                  );
                })}
              </ul>
            ) : (
              <p className="hint">No local proofreading passes recorded for this Project.</p>
            )}
          </div>

          <div className="pre-submission-subsection">
            <h3>Record completeness</h3>
            <p>
              Recorded {number(completenessSection.agent_cli_action_count)} Agent CLI action(s),{' '}
              {number(completenessSection.proofread_pass_count)} proofreading pass(es),{' '}
              {number(completenessSection.manual_ai_count)} manual AI entry/entries,{' '}
              {number(completenessSection.linked_conversation_count)} linked conversation(s), and{' '}
              {number(completenessSection.external_chat_attachment_count)} external chat{' '}
              attachment(s).
              {number(completenessSection.read_aloud_count) > 0
                ? ` Author read-aloud sessions (${number(completenessSection.read_aloud_count)}) are recorded as your reading and excluded from AI tallies.`
                : ''}
            </p>
          </div>

          <div className="pre-submission-subsection pre-submission-disclosure">
            <h3>Editable AI disclosure draft ({countSentences(disclosureText)} sentences)</h3>
            {courseAiLevel ? (
              <p className="notice policy-box">
                <strong>Course AI policy wording echoed (confirm or edit):</strong> “{courseAiLevel}
                ”
              </p>
            ) : null}
            <label htmlFor={disclosureTextareaId}>
              AI disclosure draft (2–4 sentences; edit freely before pasting into your submission)
            </label>
            <textarea
              id={disclosureTextareaId}
              rows={4}
              value={disclosureText}
              onChange={(event) => {
                setDisclosureText(event.target.value);
                setDisclosureEdited(true);
              }}
            />
            <div className="form-actions">
              <button
                ref={copyButtonRef}
                type="button"
                className="secondary"
                onClick={handleCopyDisclosure}
              >
                Copy AI disclosure
              </button>
              {disclosureEdited && generatedDisclosure ? (
                <button
                  type="button"
                  className="secondary"
                  onClick={() => {
                    setDisclosureText(generatedDisclosure);
                    setDisclosureEdited(false);
                  }}
                >
                  Reset to generated draft
                </button>
              ) : null}
            </div>
          </div>
        </div>
      ) : null}
    </section>
  );
}
