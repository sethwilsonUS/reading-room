import {
  useEffect,
  useId,
  useLayoutEffect,
  useRef,
  useState,
  type ChangeEvent,
  type FormEvent,
} from 'react';
import { Link, useInRouterContext } from 'react-router-dom';
import { apiQuotationAck, type Fields, type JsonObject, type UiPage } from '../api';
import {
  FOOTNOTE_FIELD_LABELS,
  FOOTNOTE_FIELD_STATUS_LABELS,
  FOOTNOTE_METADATA_BADGE_LABELS,
} from '../components/FootnoteCheckView';
import { encodeBase64, number, object, records, text } from './AdminShared';

const NON_BLOCKING_PRE_SUB_KINDS = new Set([
  'footnote_match_uncertain',
  'footnote_not_in_library',
  'footnote_coverage_truncated',
  'quotation_coverage_truncated',
  'proofread_provisional_observation',
]);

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

function makeClientRequestId(prefix: string): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return `${prefix}_${crypto.randomUUID().replace(/-/g, '').slice(0, 20)}`;
  }
  return `${prefix}_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 10)}`;
}

function isPlainRecord(value: unknown): value is JsonObject {
  return Boolean(value && typeof value === 'object' && !Array.isArray(value));
}

function getWorkRecordSnapshotKey(project: JsonObject, workRecord: JsonObject): string {
  const entries = records(workRecord.entries);
  const lastEntry = entries.length > 0 ? entries[entries.length - 1] : null;
  const verification = object(workRecord.verification);
  return [
    text(project.id),
    project.archived === true ? '1' : '0',
    project.work_record_enabled === true ? '1' : '0',
    project.include_assistive_technology_disclosure === true ? '1' : '0',
    text(project.ai_policy),
    text(project.course_ai_policy),
    String(entries.length),
    text(lastEntry?.seq),
    text(lastEntry?.content_hash, text(lastEntry?.entry_id)),
    text(verification.entry_count),
    text(verification.head_hash),
    String(records(workRecord.pending_work_notes).length),
    String(records(workRecord.linked_conversations).length),
    String(records(workRecord.evidence_attachments).length),
    String(records(workRecord.proofreading_passes).length),
  ].join('|');
}

function snapshotKeyFromPage(
  page: UiPage | undefined,
  fallbackProject: JsonObject,
  fallbackWorkRecord: JsonObject,
): string {
  const data = page && isPlainRecord(page.data) ? page.data : null;
  const nextProject = data && isPlainRecord(data.project) ? data.project : fallbackProject;
  const nextWorkRecord =
    data && isPlainRecord(data.work_record) ? data.work_record : fallbackWorkRecord;
  return getWorkRecordSnapshotKey(nextProject, nextWorkRecord);
}

function countSentences(draftText: string): number {
  return draftText
    .trim()
    .split(/(?<=[.!?])\s+/)
    .map((part) => part.trim())
    .filter(Boolean).length;
}

function toggleAssistiveSentenceInDraft(currentText: string, enabled: boolean): string {
  const withoutSentence = currentText
    .replace(
      new RegExp(`\\s*${ASSISTIVE_TECH_SENTENCE.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}`, 'g'),
      '',
    )
    .trim();
  if (enabled) {
    return withoutSentence
      ? `${withoutSentence} ${ASSISTIVE_TECH_SENTENCE}`
      : ASSISTIVE_TECH_SENTENCE;
  }
  return withoutSentence;
}

function recomputeReportReadiness(
  report: JsonObject,
  nextFindings: JsonObject[],
  options?: {
    pendingWorkNotesCount?: number;
    resolvedNote?: { noteId: string; kind: 'confirmed' | 'dismissed' };
    proofreadDecision?: {
      passId: string;
      editId: string;
      decision: 'adopted' | 'rejected' | 'rewritten';
    };
  },
): JsonObject {
  let blockingCount = 0;
  let ackCount = 0;
  let openQuotationDisc = 0;
  let qAckCount = 0;
  let openFootnoteMismatches = 0;
  let openFootnoteUncertain = 0;
  let fnAckCount = 0;
  for (const item of nextFindings) {
    const sec = text(item.section);
    const kind = text(item.kind);
    if (item.acknowledged === true) {
      ackCount += 1;
      if (sec === 'quotations') {
        qAckCount += 1;
      } else if (sec === 'footnotes') {
        fnAckCount += 1;
      }
    } else {
      if (item.blocking === true) {
        blockingCount += 1;
        if (sec === 'quotations') {
          openQuotationDisc += 1;
        }
      }
      if (kind === 'footnote_fact_mismatch') {
        openFootnoteMismatches += 1;
      } else if (kind === 'footnote_match_uncertain') {
        openFootnoteUncertain += 1;
      }
    }
  }
  const pendingNotes =
    options?.pendingWorkNotesCount !== undefined
      ? options.pendingWorkNotesCount
      : nextFindings.filter(
          (item) => text(item.kind) === 'pending_work_note' && item.blocking === true,
        ).length;
  const ready = blockingCount === 0 && pendingNotes === 0;
  const prevCounts = object(report.counts);
  const softGateNotice = ready
    ? 'Ready (soft gate): no unacknowledged blocking findings or unconfirmed agent-dictated Work notes remain. Exporting and submission are never blocked.'
    : `Review recommended (soft gate): ${blockingCount} unacknowledged blocking ${blockingCount === 1 ? 'item remains' : 'items remain'}. Exporting and submission are never blocked.`;

  const prevSections = object(report.sections);
  let nextWorkNotesSection = object(prevSections.work_notes);
  if (options?.resolvedNote) {
    const prevPending = records(nextWorkNotesSection.pending).filter(
      (n) => text(n.note_id) !== options.resolvedNote?.noteId,
    );
    const prevConfirmed = number(nextWorkNotesSection.confirmed_count);
    const prevDismissed = number(nextWorkNotesSection.dismissed_count);
    nextWorkNotesSection = {
      ...nextWorkNotesSection,
      pending_count: pendingNotes,
      pending: prevPending,
      confirmed_count:
        options.resolvedNote.kind === 'confirmed' ? prevConfirmed + 1 : prevConfirmed,
      dismissed_count:
        options.resolvedNote.kind === 'dismissed' ? prevDismissed + 1 : prevDismissed,
    };
  }

  let nextProofreadingSection = object(prevSections.proofreading);
  let nextDisclosure = object(report.disclosure_draft);
  let nextPasses = records(nextProofreadingSection.passes);
  if (options?.proofreadDecision) {
    const { passId, editId, decision } = options.proofreadDecision;
    nextPasses = nextPasses.map((pass) => {
      if (text(pass.pass_id) !== passId) return pass;
      const nextOutcomes = records(pass.outcomes).map((o) =>
        text(o.edit_id) === editId
          ? { ...o, classification: decision, confirmed: true, needs_author_confirmation: false }
          : o,
      );
      return {
        ...pass,
        adopted_count: number(pass.adopted_count) + (decision === 'adopted' ? 1 : 0),
        rejected_count: number(pass.rejected_count) + (decision === 'rejected' ? 1 : 0),
        rewritten_count: number(pass.rewritten_count) + (decision === 'rewritten' ? 1 : 0),
        ambiguous_count: Math.max(0, number(pass.ambiguous_count) - 1),
        outcomes: nextOutcomes,
      };
    });
    nextProofreadingSection = {
      ...nextProofreadingSection,
      passes: nextPasses,
    };
    const adoptedSum = nextPasses.reduce((sum, p) => sum + number(p.adopted_count), 0);
    const rejectedSum = nextPasses.reduce((sum, p) => sum + number(p.rejected_count), 0);
    const rewrittenSum = nextPasses.reduce((sum, p) => sum + number(p.rewritten_count), 0);
    const ambiguousSum = nextPasses.reduce((sum, p) => sum + number(p.ambiguous_count), 0);
    const updatedText = text(nextDisclosure.text).replace(
      /\(\d+ adopted, \d+ rejected, \d+ rewritten, \d+ ambiguous\)/,
      `(${adoptedSum} adopted, ${rejectedSum} rejected, ${rewrittenSum} rewritten, ${ambiguousSum} ambiguous)`,
    );
    if (updatedText) {
      nextDisclosure = {
        ...nextDisclosure,
        text: updatedText,
        sentence_count: countSentences(updatedText),
      };
    }
  }

  const draftName = text(object(report.draft).filename, 'Draft');
  const totalQuotations = number(prevCounts.total_quotations);
  const totalFootnotes = number(prevCounts.total_footnotes);
  const fnNotInLibrary = number(prevCounts.footnote_not_in_library_count);
  const discWord = openQuotationDisc === 1 ? 'discrepancy' : 'discrepancies';
  const fnMismatchWord = openFootnoteMismatches === 1 ? 'mismatch' : 'mismatches';
  const spokenParts: string[] = [
    `Ready-to-submit check for ${draftName}: ${ready ? 'Ready' : 'Review recommended'} (soft gate; never blocks submission).`,
    `Quotations: ${totalQuotations} checked, ${openQuotationDisc} open ${discWord}.`,
  ];
  if (totalFootnotes > 0) {
    spokenParts.push(
      `Footnotes: ${totalFootnotes} checked, ${openFootnoteMismatches} open bibliographic ${fnMismatchWord}, ${openFootnoteUncertain} uncertain, ${fnNotInLibrary} not in library.`,
    );
  }
  if (nextPasses.length > 0) {
    const prAdopted = nextPasses.reduce((sum, p) => sum + number(p.adopted_count), 0);
    const prRejected = nextPasses.reduce((sum, p) => sum + number(p.rejected_count), 0);
    const prRewritten = nextPasses.reduce((sum, p) => sum + number(p.rewritten_count), 0);
    const prAmbig = nextPasses.reduce((sum, p) => sum + number(p.ambiguous_count), 0);
    spokenParts.push(
      `Proofreading: ${nextPasses.length} pass(es) (${prAdopted} adopted, ${prRejected} rejected, ${prRewritten} rewritten, ${prAmbig} ambiguous).`,
    );
  }
  spokenParts.push(`Pending Work notes: ${pendingNotes}.`);

  return {
    ...report,
    ready,
    ready_status: ready ? 'ready' : 'needs_review',
    soft_gate_notice: softGateNotice,
    spoken_summary: spokenParts.join(' '),
    findings: nextFindings,
    sections: {
      ...prevSections,
      work_notes: nextWorkNotesSection,
      proofreading: nextProofreadingSection,
    },
    disclosure_draft: nextDisclosure,
    counts: {
      ...prevCounts,
      total_findings: nextFindings.length,
      blocking_count: blockingCount,
      acknowledged_count: ackCount,
      quotation_open_discrepancies: openQuotationDisc,
      quotation_acknowledged: qAckCount,
      footnote_open_mismatches: openFootnoteMismatches,
      footnote_uncertain_count: openFootnoteUncertain,
      footnote_acknowledged: fnAckCount,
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
  const fnMetaVerification = text(
    finding.metadata_verification,
    text(target.metadata_verification, 'not_applicable'),
  );
  const fnMetaLabel =
    FOOTNOTE_METADATA_BADGE_LABELS[fnMetaVerification] ??
    text(finding.metadata_verification_label, text(target.metadata_verification_label));
  const fnComparisons = section === 'footnotes' ? records(target.field_comparisons) : [];
  const fnCandidates = section === 'footnotes' ? records(target.candidates) : [];
  const fnNoteText = section === 'footnotes' ? text(target.note_text) : '';
  const inRouter = useInRouterContext();

  const [ackOpen, setAckOpen] = useState(false);
  const [ackReason, setAckReason] = useState('');
  const [ackError, setAckError] = useState('');
  const [dismissReason, setDismissReason] = useState('');
  const reqIdRef = useRef<string | null>(null);
  const restoreAckFocusRef = useRef(false);
  const ackTriggerRef = useRef<HTMLButtonElement | null>(null);
  const reasonInputRef = useRef<HTMLInputElement | null>(null);
  const reasonInputId = useId();
  const dismissInputId = useId();
  const headingId = `psc-finding-${findingId}`;

  useLayoutEffect(() => {
    if (ackOpen) {
      reasonInputRef.current?.focus({ preventScroll: false });
    } else if (restoreAckFocusRef.current) {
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
            {section === 'footnotes' && fnMetaVerification !== 'not_applicable' && fnMetaLabel ? (
              <span className={`status-badge footnote-meta-badge--${fnMetaVerification}`}>
                {fnMetaLabel}
              </span>
            ) : null}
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

        {fnNoteText ? (
          <blockquote className="quotation-draft-quote">{fnNoteText}</blockquote>
        ) : null}

        {fnComparisons.length > 0 ? (
          <ul className="footnote-field-list footnote-field-list--compact">
            {fnComparisons
              .filter(
                (fc) =>
                  text(fc.status) === 'mismatch' || text(fc.status) === 'format_only_difference',
              )
              .map((fc, fcIdx) => {
                const fKey = text(fc.field, String(fcIdx));
                const fStatus = text(fc.status);
                const fMeta = text(fc.library_metadata_status, 'unknown');
                const fMetaLabel = text(fc.library_metadata_label);
                return (
                  <li key={fKey} className={`footnote-field-row footnote-field-row--${fStatus}`}>
                    <div className="footnote-field-row-header">
                      <strong>{FOOTNOTE_FIELD_LABELS[fKey] ?? fKey}</strong>
                      <span className={`status-badge footnote-field-badge--${fStatus}`}>
                        {FOOTNOTE_FIELD_STATUS_LABELS[fStatus] ?? fStatus}
                      </span>
                      {fMeta !== 'unknown' && fMetaLabel ? (
                        <span className={`status-badge footnote-meta-badge--${fMeta}`}>
                          {fMetaLabel}
                        </span>
                      ) : null}
                    </div>
                    <p className="footnote-field-message">{text(fc.message)}</p>
                  </li>
                );
              })}
          </ul>
        ) : null}

        {fnCandidates.length > 0 ? (
          <div className="footnote-candidates-box">
            <p className="hint">
              <strong>Candidate library copies:</strong>
            </p>
            <ul className="footnote-candidates-list">
              {fnCandidates.map((cand, cIdx) => {
                const cid = text(cand.work_id);
                const titleText = text(cand.title, cid || `Candidate ${cIdx + 1}`);
                const details = [text(cand.author), text(cand.edition), text(cand.year)]
                  .filter(Boolean)
                  .join(', ');
                const bookHref = cid ? `/books/${encodeURIComponent(cid)}` : '';
                return (
                  <li key={cid || String(cIdx)}>
                    {bookHref ? (
                      inRouter ? (
                        <Link to={bookHref}>{titleText}</Link>
                      ) : (
                        <a href={bookHref}>{titleText}</a>
                      )
                    ) : (
                      titleText
                    )}
                    {details ? ` (${details})` : ''}
                  </li>
                );
              })}
            </ul>
          </div>
        ) : null}

        {text(expiredAck.acknowledgment_id) ? (
          <p className="notice quotation-expired-notice">
            {section === 'footnotes'
              ? 'Prior acknowledgment expired because the note text, check status, or recorded library metadata changed. Re-verify or acknowledge again with a current reason.'
              : 'Prior acknowledgment expired because the underlying draft quote or record changed. Re-verify or acknowledge again with a current reason.'}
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
                  ref={reasonInputRef}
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
  const currentSnapshotKey = getWorkRecordSnapshotKey(project, workRecord);

  const [report, setReport] = useState<JsonObject | null>(
    isPlainRecord(initialReport) ? initialReport : null,
  );
  const [checkedSnapshotKey, setCheckedSnapshotKey] = useState(currentSnapshotKey);
  const [expectedSnapshotKeys, setExpectedSnapshotKeys] = useState<string[]>([]);
  const [reportFocusTick, setReportFocusTick] = useState(0);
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
  const [fileReading, setFileReading] = useState(false);
  const [localStatus, setLocalStatus] = useState('');
  const [localError, setLocalError] = useState('');

  const mountedRef = useRef(false);
  const pendingReportFocusRef = useRef(false);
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
      setCheckedSnapshotKey(currentSnapshotKey);
      setExpectedSnapshotKeys([]);
      setDisclosureText(text(object(initialReport.disclosure_draft).text));
      setDisclosureEdited(false);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps -- sync snapshot only when server delivers a fresh initialReport
  }, [initialReport]);

  useEffect(() => {
    if (
      currentSnapshotKey !== checkedSnapshotKey &&
      expectedSnapshotKeys.includes(currentSnapshotKey)
    ) {
      setCheckedSnapshotKey(currentSnapshotKey);
      setExpectedSnapshotKeys([]);
    }
  }, [checkedSnapshotKey, currentSnapshotKey, expectedSnapshotKeys]);

  function recordExpectedSnapshot(nextKey: string) {
    if (nextKey === currentSnapshotKey) {
      setCheckedSnapshotKey(nextKey);
      setExpectedSnapshotKeys([]);
      return;
    }
    setExpectedSnapshotKeys((prev) =>
      prev.includes(nextKey) ? prev : [...prev.slice(-7), nextKey],
    );
  }

  useLayoutEffect(() => {
    if (!pendingReportFocusRef.current || !report) return;
    pendingReportFocusRef.current = false;
    reportHeadingRef.current?.focus({ preventScroll: false });
  }, [report, reportFocusTick]);

  const effectiveBusy = busy || localBusy;

  async function handleFileChange(event: ChangeEvent<HTMLInputElement>) {
    const file = event.target.files?.[0];
    const readId = ++fileReadIdRef.current;
    setDraftBase64('');
    setDraftFilename('');
    setLocalError('');
    setLocalStatus('');
    if (!file) {
      setFileReading(false);
      return;
    }
    const lower = file.name.toLowerCase();
    const isDocx = lower.endsWith('.docx');
    const isMd = lower.endsWith('.md') || lower.endsWith('.markdown');
    const isTxt = lower.endsWith('.txt');
    if (!isDocx && !isMd && !isTxt) {
      const msg = 'Choose a .docx, .md, or .txt exported draft file.';
      setFileReading(false);
      setLocalError(msg);
      announceError(msg);
      event.target.value = '';
      return;
    }
    const limit = isDocx ? MAX_DOCX_BYTES : MAX_TEXT_BYTES;
    if (file.size > limit) {
      const msg = `Selected file exceeds the ${limit.toLocaleString()} byte safety limit.`;
      setFileReading(false);
      setLocalError(msg);
      announceError(msg);
      event.target.value = '';
      return;
    }
    setFileReading(true);
    try {
      const buffer = await file.arrayBuffer();
      if (!mountedRef.current || fileReadIdRef.current !== readId) return;
      const bytes = new Uint8Array(buffer);
      setDraftBase64(encodeBase64(bytes));
      setDraftFilename(file.name);
      setDraftFormat(isDocx ? 'docx' : isMd ? 'md' : 'txt');
      const statusMsg = `Loaded ${file.name} (${file.size.toLocaleString()} bytes) for ready-to-submit check.`;
      setLocalStatus(statusMsg);
      announceStatus(statusMsg);
    } catch {
      if (!mountedRef.current || fileReadIdRef.current !== readId) return;
      const msg = 'Could not read the selected draft file.';
      setLocalError(msg);
      announceError(msg);
    } finally {
      if (mountedRef.current && fileReadIdRef.current === readId) {
        setFileReading(false);
      }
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
        recordExpectedSnapshot(snapshotKeyFromPage(page, project, workRecord));
        if (nextReport) {
          pendingReportFocusRef.current = true;
          setReport(nextReport);
          setReportFocusTick((n) => n + 1);
          setDisclosureText(text(object(nextReport.disclosure_draft).text));
          setDisclosureEdited(false);
        }
      },
      focusFallback: () => reportHeadingRef.current ?? sectionHeadingRef.current,
    });
  }

  function handleRunSubmit(event: FormEvent) {
    event.preventDefault();
    if (effectiveBusy || archived || fileReading) return;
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
      const quoteSha = text(target.quote_sha256);
      const locSha = text(target.locator_sha256);
      const issueStatus = text(target.issue_status);
      setReport((cur) => {
        if (!cur) return cur;
        const nextFindings = records(cur.findings).map((item) => {
          if (text(item.section) !== 'quotations') return item;
          const itemTarget = object(item.target);
          const samePair =
            text(item.finding_id) === findingId ||
            (quoteSha !== '' &&
              text(itemTarget.quote_sha256) === quoteSha &&
              text(itemTarget.locator_sha256) === locSha &&
              text(itemTarget.issue_status) === issueStatus);
          return samePair
            ? {
                ...item,
                acknowledged: true,
                blocking: false,
                acknowledgment: res.acknowledgment,
                expired_acknowledgment: null,
              }
            : item;
        });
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
        const nextFindings = records(cur.findings).map((item) => {
          const itemAckId = text(object(item.acknowledgment).acknowledgment_id);
          if (text(item.finding_id) === findingId || (ackId !== '' && itemAckId === ackId)) {
            const restoresBlocking =
              item.blocks_when_open === true ||
              (item.blocks_when_open !== false && !NON_BLOCKING_PRE_SUB_KINDS.has(text(item.kind)));
            return {
              ...item,
              acknowledged: false,
              blocking: restoresBlocking,
              acknowledgment: null,
            };
          }
          return item;
        });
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
      const targetKey = text(target.target_key);
      const targetSha = text(target.target_sha256);
      const findingKind = text(target.finding_kind, text(finding.kind));
      setReport((cur) => {
        if (!cur) return cur;
        const nextFindings = records(cur.findings).map((item) => {
          const itemTarget = object(item.target);
          const sameTarget =
            text(item.finding_id) === findingId ||
            (targetKey !== '' &&
              text(itemTarget.finding_kind, text(item.kind)) === findingKind &&
              text(itemTarget.target_key) === targetKey &&
              text(itemTarget.target_sha256) === targetSha);
          return sameTarget
            ? {
                ...item,
                acknowledged: true,
                blocking: false,
                acknowledgment: res.acknowledgment,
                expired_acknowledgment: null,
              }
            : item;
        });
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
        const nextFindings = records(cur.findings).map((item) => {
          const itemAckId = text(object(item.acknowledgment).acknowledgment_id);
          if (text(item.finding_id) === findingId || (ackId !== '' && itemAckId === ackId)) {
            const restoresBlocking =
              item.blocks_when_open === true ||
              (item.blocks_when_open !== false && !NON_BLOCKING_PRE_SUB_KINDS.has(text(item.kind)));
            return {
              ...item,
              acknowledged: false,
              blocking: restoresBlocking,
              acknowledgment: null,
            };
          }
          return item;
        });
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
        onSuccess: (page) => {
          recordExpectedSnapshot(snapshotKeyFromPage(page, project, workRecord));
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
            return recomputeReportReadiness(cur, nextFindings, {
              pendingWorkNotesCount: remainingNotes,
              resolvedNote: { noteId, kind: 'confirmed' },
            });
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
        onSuccess: (page) => {
          recordExpectedSnapshot(snapshotKeyFromPage(page, project, workRecord));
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
            return recomputeReportReadiness(cur, nextFindings, {
              pendingWorkNotesCount: remainingNotes,
              resolvedNote: { noteId, kind: 'dismissed' },
            });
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
    const checkedDraftSha256 = text(object(report?.draft).sha256);
    const fields: Fields = {
      pass_id: passId,
      decisions_json: JSON.stringify({ [editId]: decision }),
    };
    if (checkedDraftSha256) {
      fields.checked_draft_sha256 = checkedDraftSha256;
    }
    await runAction(`/projects/${encodedId}/work-record/proofread/confirm`, fields, {
      onSuccess: (page) => {
        recordExpectedSnapshot(snapshotKeyFromPage(page, project, workRecord));
        if (!report) return;
        const nextFindings = records(report.findings).filter((item) => {
          if (text(item.kind) !== 'proofread_ambiguous_edit') return true;
          const t = object(item.target);
          return !(text(t.pass_id) === passId && text(t.edit_id) === editId);
        });
        const nextReport = recomputeReportReadiness(report, nextFindings, {
          proofreadDecision: { passId, editId, decision },
        });
        const updatedGenerated = text(object(nextReport.disclosure_draft).text);
        setReport(nextReport);
        if (!disclosureEdited && updatedGenerated) {
          setDisclosureText(updatedGenerated);
        }
      },
      focusFallback: () => findingsHeadingRef.current ?? reportHeadingRef.current,
    });
  }

  function handleToggleAssistiveTech(nextEnabled: boolean) {
    if (effectiveBusy || archived) return;
    void runAction(
      `/projects/${encodedId}/work-record/pre-submission-check/assistive-tech`,
      { enabled: nextEnabled ? 'true' : 'false' },
      {
        onSuccess: (page) => {
          recordExpectedSnapshot(
            snapshotKeyFromPage(
              page,
              { ...project, include_assistive_technology_disclosure: nextEnabled },
              workRecord,
            ),
          );
          if (report) {
            const disc = object(report.disclosure_draft);
            const updatedGenerated = toggleAssistiveSentenceInDraft(text(disc.text), nextEnabled);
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
            setDisclosureText((prev) => toggleAssistiveSentenceInDraft(prev, nextEnabled));
          }
        },
      },
    );
  }

  function handleCopyDisclosure() {
    if (isReportStale) {
      const msg = 'Work record changed since this check — re-run before copying disclosure.';
      setLocalError(msg);
      announceError(msg);
      return;
    }
    const textToCopy = disclosureText.trim();
    if (!textToCopy) return;
    if (!navigator.clipboard || typeof navigator.clipboard.writeText !== 'function') {
      const msg =
        'Clipboard copy is unavailable in this browser; select and copy the disclosure text directly.';
      setLocalError(msg);
      announceError(msg);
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
        const msg = 'Could not copy automatically; select and copy the disclosure text directly.';
        setLocalError(msg);
        announceError(msg);
      },
    );
  }

  const reportObj = report;
  const counts = reportObj ? object(reportObj.counts) : {};
  const findings = reportObj ? records(reportObj.findings) : [];
  const sections = reportObj ? object(reportObj.sections) : {};
  const footnoteSection = object(sections.footnotes);
  const proofreadSection = object(sections.proofreading);
  const proofreadPasses = records(proofreadSection.passes);
  const completenessSection = object(sections.record_completeness);
  const disclosureObj = reportObj ? object(reportObj.disclosure_draft) : {};
  const generatedDisclosure = text(disclosureObj.text);
  const courseAiLevel = text(disclosureObj.course_ai_level);
  const ready = reportObj?.ready === true;
  const isReportStale = Boolean(
    reportObj &&
    currentSnapshotKey !== checkedSnapshotKey &&
    !expectedSnapshotKeys.includes(currentSnapshotKey),
  );
  const pendingWorkNotesLive = records(workRecord.pending_work_notes);

  return (
    <section
      className="projects-section pre-submission-section"
      aria-labelledby="pre-submission-check-heading"
    >
      <h2 id="pre-submission-check-heading" ref={sectionHeadingRef} tabIndex={-1}>
        Ready-to-submit check
      </h2>
      <p>
        Review your final exported <code>.docx</code>, <code>.md</code>, or <code>.txt</code> draft
        before submitting: checks body and footnote quotations, checks footnote bibliographic facts
        (author, title, year, edition) against your library’s verified and recorded metadata,
        reconciles proofreading passes, flags unconfirmed agent-dictated Work notes, checks
        chat/evidence completeness, and drafts a 2–4 sentence AI disclosure. <strong>Ready</strong>{' '}
        is a soft gate and never blocks exporting or submitting.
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
          This project is archived. Restore it before running a new ready-to-submit check.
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
            <button type="submit" aria-disabled={effectiveBusy || fileReading}>
              {fileReading
                ? 'Reading file…'
                : effectiveBusy
                  ? 'Checking draft…'
                  : 'Run ready-to-submit check'}
            </button>
            {lastSubmittedFields ? (
              <button
                type="button"
                className="secondary"
                aria-disabled={effectiveBusy || fileReading}
                onClick={() => {
                  if (!effectiveBusy && !fileReading) submitCheck(lastSubmittedFields);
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
            className={`pre-submission-gate-banner ${isReportStale ? 'pre-submission-gate-banner--review' : ready ? 'pre-submission-gate-banner--ready' : 'pre-submission-gate-banner--review'}`}
          >
            <h3 ref={reportHeadingRef} id="pre-submission-report-heading" tabIndex={-1}>
              Ready-to-submit report: {text(object(reportObj.draft).filename, 'Draft')}
            </h3>
            <p className="pre-submission-gate-status">
              <span className="status-badge">
                {isReportStale
                  ? 'Stale — re-run check'
                  : ready
                    ? 'Ready (soft gate)'
                    : 'Review recommended (soft gate)'}
              </span>{' '}
              <span>{text(reportObj.soft_gate_notice)}</span>
            </p>
            {isReportStale ? (
              <p className="notice review-error">
                Work record changed since this check — re-run before exporting.
              </p>
            ) : null}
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
              <dt>Footnotes checked</dt>
              <dd>
                {number(counts.total_footnotes)} ({number(counts.footnote_open_mismatches)}{' '}
                {number(counts.footnote_open_mismatches) === 1 ? 'mismatch' : 'mismatches'})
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
                No quotation issues, footnote bibliographic findings, ambiguous proofreading
                outcomes, pending Work notes, or record-completeness gaps flagged.
              </p>
            )}
          </div>

          <div className="pre-submission-subsection">
            <h3>Footnote bibliographic-fact check</h3>
            {number(counts.total_footnotes) > 0 ? (
              <p>
                Checked {number(counts.total_footnotes)}{' '}
                {number(counts.total_footnotes) === 1 ? 'citation note' : 'citation notes'}:{' '}
                {number(counts.footnote_matched_verified_count)} matching verified library metadata,{' '}
                {number(counts.footnote_matched_unverified_count)} agreeing with recorded
                (unverified) metadata, {number(counts.footnote_open_mismatches)} open bibliographic{' '}
                {number(counts.footnote_open_mismatches) === 1 ? 'mismatch' : 'mismatches'},{' '}
                {number(counts.footnote_uncertain_count)} uncertain{' '}
                {number(counts.footnote_uncertain_count) === 1 ? 'match' : 'matches'},{' '}
                {number(counts.footnote_not_in_library_count)} not checked (not in your library)
                {number(counts.footnote_acknowledged) > 0
                  ? `, and ${number(counts.footnote_acknowledged)} acknowledged (not verified)`
                  : ''}
                .
                {footnoteSection.receipts_unavailable === true
                  ? ' Saved quotation records were unavailable during this run.'
                  : ''}
              </p>
            ) : (
              <p className="hint">No citation footnotes or endnotes were found in this draft.</p>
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
            {isReportStale ? (
              <p className="notice review-error">
                Disclosure draft may be outdated because the work record changed — re-run the
                ready-to-submit check before copying.
              </p>
            ) : null}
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
                disabled={isReportStale}
                onClick={handleCopyDisclosure}
              >
                Copy AI disclosure
              </button>
              {disclosureEdited && generatedDisclosure ? (
                <button
                  type="button"
                  className="secondary"
                  disabled={isReportStale}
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
