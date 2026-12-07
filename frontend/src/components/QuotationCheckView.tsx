import { useId, useLayoutEffect, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import type { JsonObject } from '../api';
import { number, object, records, text } from '../pages/AdminShared';

export const MAX_DOCX_BYTES = 20 * 1024 * 1024;
export const MAX_TEXT_BYTES = 5 * 1024 * 1024;

export const STATUS_BADGE_LABELS: Record<string, string> = {
  not_in_library: 'Not in library',
  embedded_quotation: 'Embedded quotation (“quoted in”)',
  locator_mismatch: 'Locator mismatch',
  wording_drift: 'Wording drift',
  verified: 'Verified',
};

export const ALTERATION_LABELS: Record<string, string> = {
  smart_quotes: 'Smart quotes',
  ellipses: 'Ellipses',
  bracketed_insertions: 'Bracketed insertions',
};

export const EXPIRED_REASON_LABELS: Record<string, string> = {
  quoted_text_changed: 'quoted text changed since last acknowledgment',
  cited_locator_changed: 'cited locator changed since last acknowledgment',
  discrepancy_status_changed: 'discrepancy status changed since last check',
};

export function encodeBase64(bytes: Uint8Array): string {
  const chunkSize = 0x8000;
  const parts: string[] = [];
  for (let i = 0; i < bytes.length; i += chunkSize) {
    const slice = bytes.subarray(i, i + chunkSize);
    parts.push(String.fromCharCode(...slice));
  }
  return btoa(parts.join(''));
}

export function makeClientRequestId(prefix: string): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return `${prefix}_${crypto.randomUUID().replace(/-/g, '').slice(0, 20)}`;
  }
  return `${prefix}_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 10)}`;
}

export function LiveRegions({ status, error }: { status: string; error: string }) {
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

export function applyAckUpdateToReport(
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

export function QuotationCheckItemCard({
  item,
  displayNumber,
  archived,
  busy,
  onAcknowledge,
  onRevoke,
  buttonRef,
  headingLevel = 3,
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
  const itemTitle = `${displayNumber}. ${text(item.draft_location, `Quotation ${displayNumber}`)}`;

  return (
    <li>
      <article
        className={`quotation-check-item quotation-check-item--${status}${acknowledged ? ' quotation-check-item--acknowledged' : ''}`}
        aria-labelledby={headingId}
      >
        <div className="quotation-check-item-header">
          {headingLevel === 4 ? (
            <h4 id={headingId}>{itemTitle}</h4>
          ) : (
            <h3 id={headingId}>{itemTitle}</h3>
          )}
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

export function QuotationReportSummary({
  report,
  archived,
  busy,
  onAcknowledge,
  onRevoke,
  buttonRef,
  itemHeadingLevel = 3,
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
  const byStatus = object(report.by_status);

  return (
    <>
      {report.truncated === true ? (
        <p className="notice">
          Partial coverage: this draft contains {number(report.total_quotations_found)} quotations,
          exceeding the {number(report.max_draft_items)}-quotation per-check limit. Only the first{' '}
          {number(report.max_draft_items)} were checked; split the draft to check remaining
          quotations.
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
              onAcknowledge={onAcknowledge}
              onRevoke={onRevoke}
              buttonRef={buttonRef}
              headingLevel={itemHeadingLevel}
            />
          ))}
        </ol>
      ) : (
        <p className="empty-state">
          No quotations were found in this draft. Rendered citation titles in Zotero footnotes are
          recognized as citations rather than quotations.
        </p>
      )}
    </>
  );
}

export function QuotationAcknowledgmentsList({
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
          'Project discrepancy acknowledgments could not be loaded right now. Reload the page to try again.'}
      </p>
    );
  }
  if (acknowledgments.length === 0) {
    return (
      <p className="empty-state">No quotation-check acknowledgments recorded for this Project.</p>
    );
  }
  return (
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
                onClick={() => void onRevoke(ackId, '', makeClientRequestId('qcr'))}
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
