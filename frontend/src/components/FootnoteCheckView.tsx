import { useId, useLayoutEffect, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import type { JsonObject } from '../api';
import { number, object, records, text } from '../pages/AdminShared';
import { makeClientRequestId } from './QuotationCheckView';

export const FOOTNOTE_FINDING_KINDS = new Set([
  'footnote_fact_mismatch',
  'footnote_match_uncertain',
  'footnote_not_in_library',
]);

export const FOOTNOTE_STATUS_LABELS: Record<string, string> = {
  mismatch: 'Bibliographic mismatch',
  uncertain_match: 'Uncertain match',
  not_in_library: 'Not checked: not in your library',
  matched_unverified: 'Matches recorded metadata (unverified)',
  matched_verified: 'Matches verified metadata',
};

export const FOOTNOTE_FINDING_KIND_LABELS: Record<string, string> = {
  footnote_fact_mismatch: 'Bibliographic mismatch',
  footnote_match_uncertain: 'Uncertain match',
  footnote_not_in_library: 'Not checked: not in your library',
};

export const FOOTNOTE_FIELD_LABELS: Record<string, string> = {
  author: 'Author',
  title: 'Title',
  year: 'Year',
  edition: 'Edition',
};

export const FOOTNOTE_FIELD_STATUS_LABELS: Record<string, string> = {
  match: 'Matches',
  mismatch: 'Mismatch',
  format_only_difference: 'Format difference only (not an edition error)',
  unknown_in_library: 'Not recorded in library',
  not_stated_in_note: 'Not stated in note',
};

export const FOOTNOTE_METADATA_BADGE_LABELS: Record<string, string> = {
  verified: 'Verified library metadata',
  mixed: 'Partially verified metadata',
  recorded_unverified: 'Recorded metadata (not yet verified)',
};

export function filterFootnoteAcknowledgments(acknowledgments: JsonObject[]): JsonObject[] {
  return acknowledgments.filter((ack) => FOOTNOTE_FINDING_KINDS.has(text(ack.finding_kind)));
}

export function applyFootnoteAckUpdateToReport(
  report: JsonObject | null,
  acknowledgments: JsonObject[],
): JsonObject | null {
  if (!report) return null;
  const rawItems = records(report.items);
  const nextItems: JsonObject[] = rawItems.map((item) => {
    const status = text(item.status);
    const findingKind = text(item.finding_kind);
    const targetKey = text(item.target_key);
    const targetSha = text(item.target_sha256);
    if (!FOOTNOTE_FINDING_KINDS.has(findingKind)) {
      return item;
    }
    const activeAck = acknowledgments.find(
      (ack) =>
        ack.active === true &&
        text(ack.finding_kind) === findingKind &&
        text(ack.target_key) === targetKey &&
        text(ack.target_sha256) === targetSha,
    );
    if (activeAck) {
      return {
        ...item,
        acknowledged: true,
        effective_status: 'acknowledged',
        acknowledgment: activeAck,
        expired_acknowledgment: null,
      };
    }
    const expiredAck = acknowledgments.find(
      (ack) =>
        ack.active === true &&
        FOOTNOTE_FINDING_KINDS.has(text(ack.finding_kind)) &&
        text(ack.target_key) === targetKey &&
        (text(ack.finding_kind) !== findingKind || text(ack.target_sha256) !== targetSha),
    );
    return {
      ...item,
      acknowledged: false,
      effective_status: status,
      acknowledgment: null,
      expired_acknowledgment: expiredAck
        ? {
            ...expiredAck,
            expired: true,
            expired_reason: 'footnote_or_metadata_changed',
          }
        : null,
    };
  });

  let ackCount = 0;
  let openMismatches = 0;
  let openUncertain = 0;
  let expiredCount = 0;
  for (const item of nextItems) {
    const st = text(item.status);
    if (item.acknowledged === true) {
      ackCount += 1;
    } else if (st === 'mismatch') {
      openMismatches += 1;
    } else if (st === 'uncertain_match') {
      openUncertain += 1;
    }
    if (item.expired_acknowledgment && typeof item.expired_acknowledgment === 'object') {
      expiredCount += 1;
    }
  }

  return {
    ...report,
    items: nextItems,
    acknowledged_count: ackCount,
    open_mismatches_count: openMismatches,
    uncertain_count: openUncertain,
    expired_acknowledgment_count: expiredCount,
  };
}

export function FootnoteCheckItemCard({
  item,
  displayNumber,
  archived,
  busy,
  onAcknowledge,
  onRevoke,
  buttonRef,
  headingLevel = 4,
}: {
  item: JsonObject;
  displayNumber: number;
  archived: boolean;
  busy: boolean;
  onAcknowledge: (item: JsonObject, reason: string, requestId: string) => Promise<boolean>;
  onRevoke: (ackId: string, itemId: string, requestId: string) => Promise<void>;
  buttonRef: (key: string, el: HTMLButtonElement | null) => void;
  headingLevel?: 3 | 4;
}) {
  const itemId = text(item.item_id, String(displayNumber));
  const status = text(item.status, 'not_in_library');
  const statusLabel = FOOTNOTE_STATUS_LABELS[status] ?? text(item.status_label, status);
  const noteType = text(item.note_type, 'footnote');
  const noteLabel = text(item.note_label, `Footnote ${displayNumber}`);
  const acknowledged = item.acknowledged === true;
  const acknowledgeable = item.acknowledgeable === true;
  const ackObj = object(item.acknowledgment);
  const expiredAck = object(item.expired_acknowledgment);
  const hasExpired = Boolean(text(expiredAck.acknowledgment_id));
  const metaVerification = text(item.metadata_verification, 'not_applicable');
  const metaLabel =
    FOOTNOTE_METADATA_BADGE_LABELS[metaVerification] ?? text(item.metadata_verification_label);
  const matchMethodLabel = text(item.match_method_label);
  const sourceMatch = object(item.source_match);
  const comparisons = records(item.field_comparisons);
  const candidates = records(item.candidates);
  const workFormats = Array.isArray(sourceMatch.work_formats)
    ? sourceMatch.work_formats.filter(
        (entry): entry is string => typeof entry === 'string' && entry.length > 0,
      )
    : [];

  const [ackOpen, setAckOpen] = useState(false);
  const [ackReason, setAckReason] = useState('');
  const [ackError, setAckError] = useState('');
  const ackReqIdRef = useRef<string | null>(null);
  const restoreAckOpenFocusRef = useRef(false);
  const ackOpenBtnRef = useRef<HTMLButtonElement | null>(null);
  const reasonInputRef = useRef<HTMLTextAreaElement | null>(null);
  const reasonId = useId();
  const headingId = `fn-item-${itemId}`;

  useLayoutEffect(() => {
    if (ackOpen) {
      reasonInputRef.current?.focus({ preventScroll: false });
    } else if (restoreAckOpenFocusRef.current) {
      restoreAckOpenFocusRef.current = false;
      ackOpenBtnRef.current?.focus({ preventScroll: false });
    }
  }, [ackOpen]);

  const canAcknowledge = !archived && acknowledgeable && !acknowledged;
  const itemTitle = `${displayNumber}. ${noteLabel}`;

  return (
    <li>
      <article
        className={`quotation-check-item footnote-check-item footnote-check-item--${status}${acknowledged ? ' footnote-check-item--acknowledged' : ''}`}
        aria-labelledby={headingId}
      >
        <div className="quotation-check-item-header">
          {headingLevel === 4 ? (
            <h4 id={headingId}>{itemTitle}</h4>
          ) : (
            <h3 id={headingId}>{itemTitle}</h3>
          )}
          <div className="quotation-check-badges">
            <span className={`quotation-status-badge footnote-status-badge--${status}`}>
              {statusLabel}
            </span>
            {metaVerification !== 'not_applicable' && metaLabel ? (
              <span
                className={`quotation-status-badge footnote-meta-badge footnote-meta-badge--${metaVerification}`}
              >
                {metaLabel}
              </span>
            ) : null}
            {acknowledged ? (
              <span className="quotation-status-badge quotation-status-badge--acknowledged">
                Acknowledged (not verified)
              </span>
            ) : null}
          </div>
        </div>

        <p className="footnote-check-summary">{text(item.summary)}</p>

        {hasExpired ? (
          <p className="notice quotation-expired-notice">
            Prior acknowledgment expired because the note text, check status, or recorded library
            metadata changed. Review again or acknowledge with a current reason.
          </p>
        ) : null}

        <div className="quotation-check-quote-block">
          <p className="quotation-check-label">
            {noteType === 'endnote' ? 'Draft endnote' : 'Draft footnote'}
          </p>
          <blockquote className="quotation-draft-quote">{text(item.note_text)}</blockquote>
        </div>

        {text(sourceMatch.work_id) ? (
          <div className="quotation-check-source-box">
            <p>
              <strong>Matched library copy:</strong> {text(sourceMatch.work_title)}
              {text(sourceMatch.work_author) ? ` — ${text(sourceMatch.work_author)}` : ''}
              {text(sourceMatch.work_edition) ? `, ${text(sourceMatch.work_edition)}` : ''}
              {text(sourceMatch.work_year) ? ` (${text(sourceMatch.work_year)})` : ''}
              {text(sourceMatch.contribution_title)
                ? ` · Contribution: “${text(sourceMatch.contribution_title)}”`
                : text(sourceMatch.section_title)
                  ? ` · Section: ${text(sourceMatch.section_title)}`
                  : ''}
            </p>
            <p className="hint">
              {matchMethodLabel ? `${matchMethodLabel}` : 'Matched copy'}
              {workFormats.length > 0 ? ` · Copy format: ${workFormats.join(', ')}` : ''}
              {text(sourceMatch.receipt_id)
                ? ` · Saved wording check: ${text(sourceMatch.receipt_id)}`
                : ''}
            </p>
            <p className="quotation-check-links">
              {text(sourceMatch.passage_id) ? (
                <>
                  <Link to={text(sourceMatch.read_path, `/read/${text(sourceMatch.passage_id)}`)}>
                    Inspect in source
                  </Link>{' '}
                  ·{' '}
                  <Link to={text(sourceMatch.cite_path, `/cite/${text(sourceMatch.passage_id)}`)}>
                    Open citation view
                  </Link>{' '}
                  ·{' '}
                </>
              ) : null}
              <Link
                to={text(
                  sourceMatch.book_path,
                  `/books/${encodeURIComponent(text(sourceMatch.work_id))}`,
                )}
              >
                Open book details
              </Link>
            </p>
          </div>
        ) : null}

        {status === 'uncertain_match' && candidates.length > 0 ? (
          <div className="footnote-candidates-box">
            <p className="quotation-check-label">
              Candidate library copies (not reported as an error)
            </p>
            <ul className="footnote-candidates-list">
              {candidates.map((cand, cIdx) => {
                const cid = text(cand.work_id, String(cIdx));
                const metaParts = [text(cand.author), text(cand.edition), text(cand.year)].filter(
                  Boolean,
                );
                return (
                  <li key={cid}>
                    <Link to={`/books/${encodeURIComponent(cid)}`}>{text(cand.title, cid)}</Link>
                    {metaParts.length > 0 ? ` — ${metaParts.join(', ')}` : ''}
                  </li>
                );
              })}
            </ul>
          </div>
        ) : null}

        {comparisons.length > 0 ? (
          <div className="footnote-comparisons-panel">
            <p className="quotation-check-label">Bibliographic facts compared</p>
            <ul className="footnote-field-list">
              {comparisons.map((fc, fIdx) => {
                const fieldKey = text(fc.field, `field_${fIdx}`);
                const fieldLabel = FOOTNOTE_FIELD_LABELS[fieldKey] ?? fieldKey;
                const fcStatus = text(fc.status);
                const fcStatusLabel = FOOTNOTE_FIELD_STATUS_LABELS[fcStatus] ?? fcStatus;
                const fcMetaStatus = text(fc.library_metadata_status, 'unknown');
                const fcMetaLabel = text(fc.library_metadata_label);
                const noteVal = text(fc.note_value);
                const libVal = text(fc.library_value);
                return (
                  <li
                    key={fieldKey}
                    className={`footnote-field-row footnote-field-row--${fcStatus}`}
                  >
                    <div className="footnote-field-row-header">
                      <strong>{fieldLabel}</strong>
                      <span className={`status-badge footnote-field-badge--${fcStatus}`}>
                        {fcStatusLabel}
                      </span>
                      {fcMetaStatus !== 'unknown' && fcMetaLabel ? (
                        <span className={`status-badge footnote-meta-badge--${fcMetaStatus}`}>
                          {fcMetaLabel}
                        </span>
                      ) : null}
                    </div>
                    <p className="footnote-field-message">{text(fc.message)}</p>
                    {noteVal || libVal ? (
                      <p className="hint footnote-field-values">
                        {noteVal ? (
                          <>
                            <strong>Note:</strong> {noteVal}
                          </>
                        ) : null}
                        {noteVal && libVal ? ' · ' : null}
                        {libVal ? (
                          <>
                            <strong>Library copy:</strong> {libVal}
                          </>
                        ) : null}
                      </p>
                    ) : null}
                  </li>
                );
              })}
            </ul>
          </div>
        ) : null}

        {acknowledged ? (
          <div className="quotation-ack-summary">
            <p>
              <strong>Acknowledged without verifying:</strong> {text(ackObj.reason)}
            </p>
            {!archived && text(ackObj.acknowledgment_id) ? (
              <button
                ref={(el) => buttonRef(`fn-reopen:${itemId}`, el)}
                type="button"
                className="secondary"
                aria-disabled={busy}
                onClick={() => {
                  if (busy) return;
                  const ackId = text(ackObj.acknowledgment_id);
                  const reqId = makeClientRequestId('fnr');
                  void onRevoke(ackId, itemId, reqId);
                }}
              >
                Reopen footnote finding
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
                  buttonRef(`fn-ack-open:${itemId}`, el);
                }}
                type="button"
                className="secondary"
                aria-disabled={busy}
                onClick={() => {
                  if (busy) return;
                  ackReqIdRef.current = makeClientRequestId('fna');
                  setAckError('');
                  setAckOpen(true);
                }}
              >
                Acknowledge footnote finding
              </button>
            ) : (
              <form
                className="editor-form quotation-ack-form"
                onSubmit={(event) => {
                  event.preventDefault();
                  if (busy) return;
                  const trimmed = ackReason.trim();
                  if (!trimmed) {
                    setAckError('Enter a reason before acknowledging this footnote finding.');
                    return;
                  }
                  setAckError('');
                  const reqId = ackReqIdRef.current ?? makeClientRequestId('fna');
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
                  Reason for acknowledging without verifying (expires automatically if the note or
                  recorded library metadata changes)
                </label>
                <textarea
                  ref={reasonInputRef}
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

export function FootnoteReportSummary({
  report,
  archived,
  busy,
  onAcknowledge,
  onRevoke,
  buttonRef,
  itemHeadingLevel = 4,
}: {
  report: JsonObject;
  archived: boolean;
  busy: boolean;
  onAcknowledge: (item: JsonObject, reason: string, requestId: string) => Promise<boolean>;
  onRevoke: (ackId: string, itemId: string, requestId: string) => Promise<void>;
  buttonRef: (key: string, el: HTMLButtonElement | null) => void;
  itemHeadingLevel?: 3 | 4;
}) {
  const reportItems = records(report.items);
  const skippedCommentary = number(report.skipped_non_citation_count);

  return (
    <>
      {report.truncated === true ? (
        <p className="notice">
          Partial coverage: this draft contains {number(report.total_notes_found)} citation
          footnotes/endnotes, exceeding the {number(report.max_footnote_items)}-note per-check
          limit. Only the first {number(report.max_footnote_items)} were checked; split the draft to
          check remaining notes.
        </p>
      ) : null}

      {report.receipts_unavailable === true ? (
        <p className="notice">
          Saved quotation records could not be read during this check; footnotes were matched using
          quotation-check matches and bibliographic details only.
        </p>
      ) : null}

      <dl className="quotation-summary-grid footnote-summary-grid">
        <div>
          <dt>Citation notes checked</dt>
          <dd>{number(report.total_notes)}</dd>
        </div>
        <div>
          <dt>Open mismatches</dt>
          <dd>{number(report.open_mismatches_count)}</dd>
        </div>
        <div>
          <dt>Uncertain matches</dt>
          <dd>{number(report.uncertain_count)}</dd>
        </div>
        <div>
          <dt>Not in library</dt>
          <dd>{number(report.not_in_library_count)}</dd>
        </div>
        <div>
          <dt>Matches verified metadata</dt>
          <dd>{number(report.matched_verified_count)}</dd>
        </div>
        <div>
          <dt>Matches recorded (unverified)</dt>
          <dd>{number(report.matched_unverified_count)}</dd>
        </div>
        <div>
          <dt>Acknowledged (not verified)</dt>
          <dd>{number(report.acknowledged_count)}</dd>
        </div>
      </dl>

      {reportItems.length > 0 ? (
        <ol className="footnote-report-list">
          {reportItems.map((item, idx) => (
            <FootnoteCheckItemCard
              key={text(item.item_id, String(idx))}
              item={item}
              displayNumber={idx + 1}
              archived={archived}
              busy={busy}
              onAcknowledge={onAcknowledge}
              onRevoke={onRevoke}
              buttonRef={buttonRef}
              headingLevel={itemHeadingLevel}
            />
          ))}
        </ol>
      ) : (
        <p className="empty-state">
          No citation footnotes or endnotes were found in this draft.
          {skippedCommentary > 0
            ? ` ${skippedCommentary} non-citation commentary ${skippedCommentary === 1 ? 'note was' : 'notes were'} skipped.`
            : ''}
        </p>
      )}
    </>
  );
}

export function FootnoteAcknowledgmentsList({
  acknowledgments,
  archived,
  busy,
  onRevoke,
  unavailable = false,
  unavailableError = '',
}: {
  acknowledgments: JsonObject[];
  archived: boolean;
  busy: boolean;
  onRevoke: (ackId: string, itemId: string, requestId: string) => Promise<void>;
  unavailable?: boolean;
  unavailableError?: string;
}) {
  if (unavailable) {
    return (
      <p className="notice review-error">
        {unavailableError ||
          'Project footnote-check acknowledgments could not be loaded right now. Reload the page to try again.'}
      </p>
    );
  }
  if (acknowledgments.length === 0) {
    return (
      <p className="empty-state">No footnote-check acknowledgments recorded for this Project.</p>
    );
  }
  return (
    <ul className="footnote-ack-history">
      {acknowledgments.map((ack) => {
        const ackId = text(ack.acknowledgment_id);
        const isActive = ack.active === true;
        const kind = text(ack.finding_kind);
        return (
          <li key={ackId} className="quotation-ack-history-item">
            <div className="quotation-check-item-header">
              <strong>{FOOTNOTE_FINDING_KIND_LABELS[kind] ?? kind}</strong>
              <span className="status-badge">{isActive ? 'Active' : 'Reopened'}</span>
            </div>
            {text(ack.finding_label) ? (
              <p className="quotation-ack-quote">{text(ack.finding_label)}</p>
            ) : null}
            <p>
              <strong>Reason:</strong> {text(ack.reason)}
            </p>
            <p className="hint">Recorded {text(ack.created_at)}</p>
            {isActive && !archived ? (
              <button
                type="button"
                className="secondary"
                aria-disabled={busy}
                onClick={() => {
                  if (busy) return;
                  void onRevoke(ackId, '', makeClientRequestId('fnr'));
                }}
              >
                Reopen acknowledgment
              </button>
            ) : null}
          </li>
        );
      })}
    </ul>
  );
}
