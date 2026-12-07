import { useEffect, useId, useRef, useState, type FormEvent } from 'react';
import {
  ApiError,
  apiGetAssistantMeter,
  apiRaiseAssistantBudget,
  type AssistantBudgetMeterData,
} from '../api';

const ANNOUNCED_STORAGE_KEY = 'reading-room:assistant-budget-announced';
const announcedKeysMemory = new Set<string>();

function loadPersistedAnnouncedKeys(): Set<string> {
  const merged = new Set<string>(announcedKeysMemory);
  try {
    const raw = window.sessionStorage.getItem(ANNOUNCED_STORAGE_KEY);
    if (!raw) return merged;
    const parsed: unknown = JSON.parse(raw);
    if (Array.isArray(parsed)) {
      for (const item of parsed) {
        if (typeof item === 'string' && item) merged.add(item);
      }
    }
  } catch {
    /* Restricted browser storage falls back cleanly to in-memory deduplication. */
  }
  return merged;
}

function hasAnnouncedThreshold(key: string): boolean {
  return loadPersistedAnnouncedKeys().has(key);
}

function markThresholdAnnounced(key: string): void {
  announcedKeysMemory.add(key);
  try {
    const all = Array.from(loadPersistedAnnouncedKeys()).slice(-32);
    window.sessionStorage.setItem(ANNOUNCED_STORAGE_KEY, JSON.stringify(all));
  } catch {
    /* In-memory deduplication still prevents repeated announcements in this session. */
  }
}

export function resetAssistantBudgetAnnouncements(): void {
  announcedKeysMemory.clear();
  try {
    window.sessionStorage.removeItem(ANNOUNCED_STORAGE_KEY);
  } catch {
    /* Storage unavailable. */
  }
}

function formatDollarLabel(raw: string): string {
  const parsed = Number(raw);
  if (!Number.isFinite(parsed)) return `$${raw}`;
  return Number.isInteger(parsed) ? `$${parsed}` : `$${parsed.toFixed(2)}`;
}

function formatNextLimitLabel(currentRaw: string, deltaRaw: string): string {
  const current = Number(currentRaw);
  const delta = Number(deltaRaw);
  if (!Number.isFinite(current) || !Number.isFinite(delta)) return '';
  const total = Math.round((current + delta) * 100) / 100;
  return Number.isInteger(total) ? `$${total}` : `$${total.toFixed(2)}`;
}

function formatIsoTimestamp(iso: string | null | undefined, timeZone?: string): string {
  if (!iso) return '';
  const parsed = new Date(iso);
  if (Number.isNaN(parsed.getTime())) return iso;
  try {
    return parsed.toLocaleString(undefined, {
      dateStyle: 'medium',
      timeStyle: 'short',
      ...(timeZone ? { timeZone } : {}),
    });
  } catch {
    return parsed.toLocaleString(undefined, {
      dateStyle: 'medium',
      timeStyle: 'short',
    });
  }
}

function generateClientRequestId(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return `raise_${crypto.randomUUID().replace(/-/g, '').slice(0, 20)}`;
  }
  return `raise_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 10)}`;
}

export interface AssistantBudgetMeterProps {
  meter: AssistantBudgetMeterData;
  onMeterUpdated?: (nextMeter: AssistantBudgetMeterData) => void;
  onActionStatus?: (message: string) => void;
  onActionError?: (message: string) => void;
  /**
   * When provided, 80% and 100% threshold announcements are routed to the host
   * page's permanently mounted `role="status"` live region so the page retains
   * a single status live region. When omitted (standalone usage in chat or
   * proofreading views), this component renders its own permanently mounted
   * `role="status"` live region.
   */
  onThresholdAnnouncement?: (message: string) => void;
  busy?: boolean;
  /**
   * Notifies a host page when this meter starts or finishes its own refresh/raise
   * request so page-level settings saves cannot run concurrently with meter mutations.
   */
  onBusyChange?: (busy: boolean) => void;
  /**
   * Monotonic host state epoch. Advancing this invalidates and aborts any in-flight
   * refresh/raise response so an older meter payload can never revert newer saved state.
   */
  stateEpoch?: number;
  showRaiseControls?: boolean;
  showRefreshButton?: boolean;
  showRaiseHistory?: boolean;
}

export function AssistantBudgetMeter({
  meter,
  onMeterUpdated,
  onActionStatus,
  onActionError,
  onThresholdAnnouncement,
  busy = false,
  onBusyChange,
  stateEpoch = 0,
  showRaiseControls = true,
  showRefreshButton = true,
  showRaiseHistory = true,
}: AssistantBudgetMeterProps) {
  const [localBusy, setLocalBusy] = useState<'refresh' | 'raise' | null>(null);
  const [customAmount, setCustomAmount] = useState('');
  const [customReason, setCustomReason] = useState('');
  const [customOpen, setCustomOpen] = useState(false);
  const customRaiseEditSeqRef = useRef(0);
  const [ownStatus, setOwnStatus] = useState('');
  const [ownError, setOwnError] = useState('');

  const mountedRef = useRef(false);
  const busyRef = useRef(false);
  const requestIdRef = useRef(0);
  const abortRef = useRef<AbortController | null>(null);
  const pendingRaiseAttemptRef = useRef<{ signature: string; requestId: string } | null>(null);
  const thresholdTimerRef = useRef<number | null>(null);
  const ownStatusTimerRef = useRef<number | null>(null);
  const ownErrorTimerRef = useRef<number | null>(null);
  const thresholdHandlerRef = useRef(onThresholdAnnouncement);
  thresholdHandlerRef.current = onThresholdAnnouncement;
  const busyChangeHandlerRef = useRef(onBusyChange);
  busyChangeHandlerRef.current = onBusyChange;
  const stateEpochRef = useRef(stateEpoch);
  stateEpochRef.current = stateEpoch;
  const prevStateEpochRef = useRef(stateEpoch);

  const customAmountId = useId();
  const customReasonId = useId();

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      abortRef.current?.abort();
      if (busyRef.current) {
        busyRef.current = false;
        busyChangeHandlerRef.current?.(false);
      }
      if (thresholdTimerRef.current !== null) window.clearTimeout(thresholdTimerRef.current);
      if (ownStatusTimerRef.current !== null) window.clearTimeout(ownStatusTimerRef.current);
      if (ownErrorTimerRef.current !== null) window.clearTimeout(ownErrorTimerRef.current);
    };
  }, []);

  useEffect(() => {
    if (prevStateEpochRef.current === stateEpoch) return;
    prevStateEpochRef.current = stateEpoch;
    requestIdRef.current += 1;
    abortRef.current?.abort();
    abortRef.current = null;
    if (busyRef.current) {
      busyRef.current = false;
      setLocalBusy(null);
      busyChangeHandlerRef.current?.(false);
    }
  }, [stateEpoch]);

  function announceOwnStatus(message: string) {
    if (ownStatusTimerRef.current !== null) window.clearTimeout(ownStatusTimerRef.current);
    setOwnStatus('');
    if (!message) return;
    if (ownErrorTimerRef.current !== null) window.clearTimeout(ownErrorTimerRef.current);
    setOwnError('');
    ownStatusTimerRef.current = window.setTimeout(() => {
      if (mountedRef.current) setOwnStatus(message);
    }, 20);
  }

  function announceOwnError(message: string) {
    if (ownErrorTimerRef.current !== null) window.clearTimeout(ownErrorTimerRef.current);
    setOwnError('');
    if (!message) return;
    ownErrorTimerRef.current = window.setTimeout(() => {
      if (mountedRef.current) setOwnError(message);
    }, 20);
  }

  useEffect(() => {
    pendingRaiseAttemptRef.current = null;
  }, [meter.period, meter.effective_limit_usd]);

  // Announce ONLY when crossing 80% or 100%, never repeated on every message or refresh.
  useEffect(() => {
    if (thresholdTimerRef.current !== null) {
      window.clearTimeout(thresholdTimerRef.current);
      thresholdTimerRef.current = null;
    }
    if (!meter.accepted || meter.unavailable) return;
    if (meter.threshold_level !== 'warning_80' && meter.threshold_level !== 'limit_100') return;
    const key = meter.announcement_key;
    const text = meter.announcement_text;
    if (!key || !text) return;
    if (hasAnnouncedThreshold(key)) return;

    // Schedule onto a separate tick AFTER the live region is mounted; mark announced
    // inside the callback so React StrictMode dev double-mount never swallows it.
    thresholdTimerRef.current = window.setTimeout(() => {
      thresholdTimerRef.current = null;
      if (!mountedRef.current || hasAnnouncedThreshold(key)) return;
      markThresholdAnnounced(key);
      if (thresholdHandlerRef.current) {
        thresholdHandlerRef.current(text);
      } else {
        if (ownErrorTimerRef.current !== null) window.clearTimeout(ownErrorTimerRef.current);
        setOwnError('');
        setOwnStatus(text);
      }
    }, 20);

    return () => {
      if (thresholdTimerRef.current !== null) {
        window.clearTimeout(thresholdTimerRef.current);
        thresholdTimerRef.current = null;
      }
    };
  }, [
    meter.accepted,
    meter.unavailable,
    meter.threshold_level,
    meter.announcement_key,
    meter.announcement_text,
  ]);

  function unannouncedThresholdFor(
    candidate: AssistantBudgetMeterData,
  ): { key: string; text: string } | null {
    if (!candidate.accepted || candidate.unavailable) return null;
    if (candidate.threshold_level !== 'warning_80' && candidate.threshold_level !== 'limit_100') {
      return null;
    }
    const key = candidate.announcement_key;
    const text = candidate.announcement_text;
    if (!key || !text || hasAnnouncedThreshold(key)) return null;
    return { key, text };
  }

  const isBusy = busy || localBusy !== null;

  async function handleRefreshMeter() {
    if (busyRef.current || busy) return;
    busyRef.current = true;
    setLocalBusy('refresh');
    busyChangeHandlerRef.current?.(true);
    if (onActionError) onActionError('');
    else announceOwnError('');
    const controller = new AbortController();
    abortRef.current?.abort();
    abortRef.current = controller;
    const myReq = ++requestIdRef.current;
    const startEpoch = stateEpochRef.current;

    try {
      const fresh = await apiGetAssistantMeter(controller.signal);
      if (
        !mountedRef.current ||
        requestIdRef.current !== myReq ||
        stateEpochRef.current !== startEpoch
      ) {
        return;
      }
      pendingRaiseAttemptRef.current = null;
      const newThreshold = unannouncedThresholdFor(fresh);
      if (newThreshold) {
        markThresholdAnnounced(newThreshold.key);
      }
      onMeterUpdated?.(fresh);
      if (onActionError) onActionError('');
      else announceOwnError('');
      if (newThreshold) {
        if (thresholdHandlerRef.current) thresholdHandlerRef.current(newThreshold.text);
        else if (onActionStatus) onActionStatus(newThreshold.text);
        else announceOwnStatus(newThreshold.text);
      } else {
        const confirmation = `Meter updated: ${fresh.summary_text}.`;
        if (onActionStatus) onActionStatus(confirmation);
        else announceOwnStatus(confirmation);
      }
    } catch (error) {
      if (
        !mountedRef.current ||
        requestIdRef.current !== myReq ||
        stateEpochRef.current !== startEpoch
      ) {
        return;
      }
      if (error instanceof DOMException && error.name === 'AbortError') return;
      const msg = error instanceof Error ? error.message : String(error);
      if (onActionError) onActionError(msg);
      else announceOwnError(msg);
    } finally {
      if (requestIdRef.current === myReq) {
        busyRef.current = false;
        if (mountedRef.current) setLocalBusy(null);
        busyChangeHandlerRef.current?.(false);
      }
    }
  }

  async function submitRaise(amountUsd: string, reasonText: string, clearCustomForm = false) {
    if (busyRef.current || busy) return;
    busyRef.current = true;
    setLocalBusy('raise');
    busyChangeHandlerRef.current?.(true);
    if (onActionError) onActionError('');
    else announceOwnError('');
    const submittedEditSeq = customRaiseEditSeqRef.current;
    const effectiveReason =
      reasonText || "Explicit user increase of this month's AI assistant limit";
    const attemptSignature = JSON.stringify([
      meter.period,
      meter.effective_limit_usd,
      amountUsd.trim(),
      effectiveReason,
    ]);
    const clientRequestId =
      pendingRaiseAttemptRef.current?.signature === attemptSignature
        ? pendingRaiseAttemptRef.current.requestId
        : generateClientRequestId();
    pendingRaiseAttemptRef.current = {
      signature: attemptSignature,
      requestId: clientRequestId,
    };
    const controller = new AbortController();
    abortRef.current?.abort();
    abortRef.current = controller;
    const myReq = ++requestIdRef.current;
    const startEpoch = stateEpochRef.current;

    try {
      const result = await apiRaiseAssistantBudget(
        {
          amount_usd: amountUsd,
          reason: effectiveReason,
          request_id: clientRequestId,
          expected_period: meter.period,
          expected_limit_usd: meter.effective_limit_usd,
        },
        controller.signal,
      );
      if (
        !mountedRef.current ||
        requestIdRef.current !== myReq ||
        stateEpochRef.current !== startEpoch
      ) {
        return;
      }
      pendingRaiseAttemptRef.current = null;
      const newThreshold = unannouncedThresholdFor(result.meter);
      if (newThreshold) {
        markThresholdAnnounced(newThreshold.key);
      }
      onMeterUpdated?.(result.meter);
      if (onActionError) onActionError('');
      else announceOwnError('');
      const statusText = newThreshold ? `${result.message} ${newThreshold.text}` : result.message;
      if (onActionStatus) onActionStatus(statusText);
      else announceOwnStatus(statusText);
      if (clearCustomForm && customRaiseEditSeqRef.current === submittedEditSeq) {
        setCustomAmount('');
        setCustomReason('');
        setCustomOpen(false);
      }
    } catch (error) {
      if (
        !mountedRef.current ||
        requestIdRef.current !== myReq ||
        stateEpochRef.current !== startEpoch
      ) {
        return;
      }
      if (error instanceof DOMException && error.name === 'AbortError') return;
      // Clear pending idempotency key on terminal 4xx rejections; retain it across network/5xx
      // failures so clicking retry hits server-side idempotency instead of double-raising.
      if (error instanceof ApiError && error.status >= 400 && error.status < 500) {
        pendingRaiseAttemptRef.current = null;
      }
      const msg = error instanceof Error ? error.message : String(error);
      if (onActionError) onActionError(msg);
      else announceOwnError(msg);
    } finally {
      if (requestIdRef.current === myReq) {
        busyRef.current = false;
        if (mountedRef.current) setLocalBusy(null);
        busyChangeHandlerRef.current?.(false);
      }
    }
  }

  function handleCustomRaiseSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    void submitRaise(customAmount, customReason, true);
  }

  const raises = meter.raises ?? [];
  const isUnavailable = meter.unavailable === true;
  const needsOwnStatusRegion = !onThresholdAnnouncement || !onActionStatus;
  const clampedPercent = Math.min(100, Math.max(0, meter.percent_used));
  const nextQuickLimit = formatNextLimitLabel(meter.effective_limit_usd, meter.suggested_raise_usd);
  const quickRaiseLabel = nextQuickLimit
    ? `Raise this month's limit by ${formatDollarLabel(meter.suggested_raise_usd)} (to ${nextQuickLimit})`
    : "Raise this month's limit";
  const hasRaisesThisMonth = Number(meter.raised_this_month_usd) > 0 && raises.length > 0;

  return (
    <div className="ai-meter-card" data-threshold={meter.threshold_level}>
      {needsOwnStatusRegion && (
        <div className="visually-hidden" role="status" aria-live="polite" aria-atomic="true">
          {ownStatus}
        </div>
      )}
      {!onActionError && (
        <div className="live-region" role="alert" aria-atomic="true">
          {ownError && <div className="notice review-error">{ownError}</div>}
        </div>
      )}

      <p className="ai-meter-summary">
        <strong>{meter.summary_text}</strong>
      </p>

      {isUnavailable && (
        <p className="notice review-error ai-meter-unavailable">
          <strong>Budget ledger unavailable:</strong>{' '}
          {meter.error ||
            meter.paused_reason ||
            'The assistant budget configuration or cost ledger could not be read.'}
        </p>
      )}

      {!isUnavailable && meter.accepted && (
        <>
          <progress
            className={`ai-meter-progress ai-meter-progress-${meter.threshold_level}`}
            max={100}
            value={clampedPercent}
            aria-label="AI assistant monthly budget used"
            aria-valuetext={`${meter.summary_text} (${meter.percent_used.toFixed(1)}% used)`}
          />
          <p className="hint ai-meter-meta">
            {meter.remaining_display} remaining · {meter.percent_used.toFixed(1)}% used · Month{' '}
            <code>{meter.period}</code> ({meter.timezone}) · Resets{' '}
            {formatIsoTimestamp(meter.resets_at, meter.timezone)}
            {hasRaisesThisMonth
              ? ` · Base limit ${formatDollarLabel(meter.base_monthly_usd)} + ${formatDollarLabel(meter.raised_this_month_usd)} added this month`
              : ''}
          </p>
        </>
      )}

      {!isUnavailable && meter.accepted && meter.threshold_level === 'warning_80' && (
        <p className="notice ai-meter-warning">
          <strong>Approaching monthly limit:</strong> You have used {meter.percent_used.toFixed(1)}%
          of this month’s AI assistant budget ({meter.spent_display} of {meter.limit_display}).
          Nothing raises automatically.
        </p>
      )}

      {!isUnavailable && meter.accepted && meter.at_limit && meter.paused_reason && (
        <p className="notice review-error ai-meter-paused">
          <strong>Assistant paused at limit:</strong> {meter.paused_reason}
        </p>
      )}

      {!isUnavailable &&
        meter.accepted &&
        (meter.uncertain_reservations > 0 || meter.estimated_holds > 0) && (
          <p className="hint">
            {meter.uncertain_reservations > 0 && (
              <>
                Includes {meter.uncertain_reservations} uncertain{' '}
                {meter.uncertain_reservations === 1 ? 'reservation' : 'reservations'} retained
                conservatively after a timeout or interrupted request.{' '}
              </>
            )}
            {meter.estimated_holds > 0 && (
              <>
                Includes {meter.estimated_holds} unpriced custom-model flat{' '}
                {meter.estimated_holds === 1 ? 'hold' : 'holds'} retained as an estimate.
              </>
            )}
          </p>
        )}

      <div className="ai-button-row">
        {showRaiseControls && !isUnavailable && meter.accepted && meter.can_raise && (
          <button
            type="button"
            className={meter.at_limit ? '' : 'secondary'}
            aria-disabled={isBusy || undefined}
            onClick={() =>
              void submitRaise(
                meter.suggested_raise_usd,
                "One-click increase of this month's AI assistant limit",
              )
            }
          >
            {localBusy === 'raise' ? 'Raising limit…' : quickRaiseLabel}
          </button>
        )}
        {showRefreshButton && (
          <button
            type="button"
            className="secondary"
            aria-disabled={isBusy || undefined}
            onClick={() => void handleRefreshMeter()}
          >
            {localBusy === 'refresh' ? 'Checking meter…' : 'Check current meter'}
          </button>
        )}
      </div>

      {showRaiseControls && !isUnavailable && meter.accepted && meter.can_raise && (
        <details
          className="ai-advanced-disclosure ai-raise-custom"
          open={customOpen}
          onToggle={(event) => setCustomOpen(event.currentTarget.open)}
        >
          <summary>Choose a different increase for this month</summary>
          <form className="ai-settings-form" onSubmit={handleCustomRaiseSubmit} noValidate>
            <div className="ai-price-grid">
              <div className="ai-field">
                <label htmlFor={customAmountId}>Add to this month’s limit (USD)</label>
                <input
                  id={customAmountId}
                  type="text"
                  inputMode="decimal"
                  value={customAmount}
                  onChange={(event) => {
                    customRaiseEditSeqRef.current += 1;
                    setCustomAmount(event.target.value);
                  }}
                  placeholder={meter.suggested_raise_usd}
                />
              </div>
              <div className="ai-field">
                <label htmlFor={customReasonId}>Reason (optional)</label>
                <input
                  id={customReasonId}
                  type="text"
                  value={customReason}
                  onChange={(event) => {
                    customRaiseEditSeqRef.current += 1;
                    setCustomReason(event.target.value);
                  }}
                  placeholder="For example, seminar paper week"
                />
              </div>
            </div>
            <div className="ai-button-row">
              <button type="submit" className="secondary" aria-disabled={isBusy || undefined}>
                {localBusy === 'raise' ? 'Recording increase…' : 'Record limit increase'}
              </button>
            </div>
          </form>
        </details>
      )}

      {showRaiseHistory && raises.length > 0 && (
        <div className="ai-raise-history">
          <h3>Recorded increases for {meter.period}</h3>
          <ul className="ai-raise-list">
            {raises.map((item) => (
              <li key={item.raise_id}>
                <strong>+{formatDollarLabel(item.amount_usd)}</strong> (
                {formatDollarLabel(item.previous_limit_usd)} →{' '}
                {formatDollarLabel(item.new_limit_usd)}) · {formatIsoTimestamp(item.created_at)}
                {item.reason ? ` — ${item.reason}` : ''}
              </li>
            ))}
          </ul>
        </div>
      )}
    </div>
  );
}
