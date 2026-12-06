import { useEffect, useId, useRef, useState, type FormEvent } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { useLocation } from 'react-router-dom';
import { ApiError, apiAction, pageKey, type UiPage } from '../api';
import { number, text } from '../data';

type PermissionValue = 'local_only' | 'external_allowed';
type EditableOrigin = 'institutional_license' | 'publisher_terms' | 'user_choice';

const ORIGIN_OPTIONS: readonly { value: EditableOrigin; label: string }[] = [
  { value: 'institutional_license', label: 'Institutional or library license' },
  { value: 'publisher_terms', label: 'Publisher or platform terms' },
  { value: 'user_choice', label: 'User choice' },
];

export function isExplicitExternalAllowed(permission: Record<string, unknown>): boolean {
  return permission.permission === 'external_allowed' && permission.is_local_only !== true;
}

export function hasKnownAiPermission(permission: Record<string, unknown>): boolean {
  return (
    permission.permission === 'local_only' ||
    permission.permission === 'external_allowed' ||
    typeof permission.is_local_only === 'boolean'
  );
}

export function aiPermissionBadgeLabel(permission: Record<string, unknown>): string {
  if (isExplicitExternalAllowed(permission)) {
    return text(permission.permission_label, 'External AI allowed');
  }
  if (!hasKnownAiPermission(permission)) {
    return 'Local only (unverified)';
  }
  if (permission.permission === 'local_only' && permission.is_local_only !== false) {
    return text(permission.permission_label, 'Local only');
  }
  return 'Local only';
}

function toEditableOrigin(value: unknown): EditableOrigin {
  if (value === 'institutional_license' || value === 'publisher_terms' || value === 'user_choice') {
    return value;
  }
  return 'user_choice';
}

export function AiPermissionPanel({
  entityId,
  actionPath,
  permission,
  extraFields,
  headingLevel = 'h3',
  id = 'ai-permission',
}: {
  entityId: string;
  actionPath: string;
  permission: Record<string, unknown>;
  extraFields?: Record<string, string>;
  headingLevel?: 'h2' | 'h3';
  id?: string;
}) {
  const location = useLocation();
  const address = location.pathname + location.search;
  const navigationIdentity = `${location.pathname}${location.search}${location.hash}::${location.key}`;
  const client = useQueryClient();
  const baseId = useId();

  const knownPermission = hasKnownAiPermission(permission);
  const currentIsLocalOnly = !isExplicitExternalAllowed(permission);
  const currentPermission: PermissionValue = currentIsLocalOnly ? 'local_only' : 'external_allowed';
  const currentRecorded = permission.recorded === true;
  const currentVersion = number(permission.version, 0);
  const currentOriginLabel = text(
    permission.origin_label,
    !knownPermission
      ? 'Unverified permission state'
      : currentIsLocalOnly
        ? 'Institutional or library license'
        : 'Library default (unrestricted source)',
  );
  const currentReason = text(permission.reason);
  const currentLabel = aiPermissionBadgeLabel(permission);

  const [editing, setEditing] = useState(false);
  const [selectedPermission, setSelectedPermission] = useState<PermissionValue>(currentPermission);
  const [origin, setOrigin] = useState<EditableOrigin>(toEditableOrigin(permission.origin));
  const [reason, setReason] = useState(currentRecorded ? currentReason : '');
  const [confirmedLessRestrictive, setConfirmedLessRestrictive] = useState(false);
  const [draftVersion, setDraftVersion] = useState(currentVersion);
  const [busy, setBusy] = useState(false);
  const [statusMessage, setStatusMessage] = useState('');
  const [errorMessage, setErrorMessage] = useState('');

  const mountedRef = useRef(false);
  const busyRef = useRef(false);
  const requestIdRef = useRef(0);
  const abortRef = useRef<AbortController | null>(null);
  const errorMessageRef = useRef('');
  const statusMessageRef = useRef('');
  const errorRafRef = useRef<number | null>(null);
  const statusRafRef = useRef<number | null>(null);
  const panelRef = useRef<HTMLElement | null>(null);
  const triggerRef = useRef<HTMLButtonElement | null>(null);
  const reasonRef = useRef<HTMLTextAreaElement | null>(null);
  const confirmRef = useRef<HTMLInputElement | null>(null);
  const localRadioRef = useRef<HTMLInputElement | null>(null);
  const externalRadioRef = useRef<HTMLInputElement | null>(null);
  const focusEditorOnOpenRef = useRef(false);
  const focusTriggerOnCloseRef = useRef(false);

  function cancelAnnouncements() {
    if (errorRafRef.current !== null) {
      cancelAnimationFrame(errorRafRef.current);
      errorRafRef.current = null;
    }
    if (statusRafRef.current !== null) {
      cancelAnimationFrame(statusRafRef.current);
      statusRafRef.current = null;
    }
  }

  function announceError(message: string) {
    if (errorRafRef.current !== null) {
      cancelAnimationFrame(errorRafRef.current);
      errorRafRef.current = null;
    }
    if (message && message === errorMessageRef.current) {
      errorMessageRef.current = '';
      setErrorMessage('');
      errorRafRef.current = requestAnimationFrame(() => {
        errorRafRef.current = null;
        if (!mountedRef.current) return;
        errorMessageRef.current = message;
        setErrorMessage(message);
      });
      return;
    }
    errorMessageRef.current = message;
    setErrorMessage(message);
  }

  function announceStatus(message: string) {
    if (statusRafRef.current !== null) {
      cancelAnimationFrame(statusRafRef.current);
      statusRafRef.current = null;
    }
    if (message && message === statusMessageRef.current) {
      statusMessageRef.current = '';
      setStatusMessage('');
      statusRafRef.current = requestAnimationFrame(() => {
        statusRafRef.current = null;
        if (!mountedRef.current) return;
        statusMessageRef.current = message;
        setStatusMessage(message);
      });
      return;
    }
    statusMessageRef.current = message;
    setStatusMessage(message);
  }

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      abortRef.current?.abort();
      abortRef.current = null;
      cancelAnnouncements();
    };
  }, []);

  // Reset all entity-scoped UI state whenever the active book, intake, or navigation changes.
  useEffect(() => {
    requestIdRef.current += 1;
    abortRef.current?.abort();
    abortRef.current = null;
    cancelAnnouncements();
    busyRef.current = false;
    focusEditorOnOpenRef.current = false;
    focusTriggerOnCloseRef.current = false;
    errorMessageRef.current = '';
    statusMessageRef.current = '';
    setEditing(false);
    setBusy(false);
    setConfirmedLessRestrictive(false);
    setStatusMessage('');
    setErrorMessage('');
  }, [entityId, navigationIdentity]);

  useEffect(() => {
    if (editing && focusEditorOnOpenRef.current) {
      focusEditorOnOpenRef.current = false;
      if (
        document.activeElement === triggerRef.current ||
        document.activeElement === document.body
      ) {
        const checkedRadio =
          selectedPermission === 'local_only' ? localRadioRef.current : externalRadioRef.current;
        checkedRadio?.focus();
      }
    } else if (!editing && focusTriggerOnCloseRef.current) {
      focusTriggerOnCloseRef.current = false;
      const active = document.activeElement;
      if (active === document.body || (panelRef.current && panelRef.current.contains(active))) {
        triggerRef.current?.focus();
      }
    }
  }, [editing, selectedPermission]);

  const isLessRestrictive = currentIsLocalOnly && selectedPermission === 'external_allowed';
  const headingId = `${baseId}-heading`;
  const editorId = `${baseId}-editor`;
  const localHelpId = `${baseId}-local-help`;
  const externalHelpId = `${baseId}-external-help`;
  const originId = `${baseId}-origin`;
  const reasonId = `${baseId}-reason`;
  const reasonHelpId = `${baseId}-reason-help`;
  const confirmId = `${baseId}-confirm`;
  const confirmHelpId = `${baseId}-confirm-help`;

  function openEditor() {
    setDraftVersion(currentVersion);
    setSelectedPermission(currentPermission);
    setOrigin(toEditableOrigin(permission.origin));
    setReason(currentRecorded ? currentReason : '');
    setConfirmedLessRestrictive(false);
    announceError('');
    announceStatus('');
    focusEditorOnOpenRef.current = true;
    setEditing(true);
  }

  function closeEditor() {
    if (busyRef.current) return;
    announceError('');
    setConfirmedLessRestrictive(false);
    focusTriggerOnCloseRef.current = true;
    setEditing(false);
  }

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busyRef.current) return;

    const trimmedReason = reason.trim();
    if (!trimmedReason) {
      announceError('Provide a brief reason for this AI processing permission.');
      announceStatus('');
      reasonRef.current?.focus();
      return;
    }
    if (isLessRestrictive && !confirmedLessRestrictive) {
      announceError(
        'Confirm that this source’s license or terms allow external AI processing before changing from Local only to External AI allowed.',
      );
      announceStatus('');
      confirmRef.current?.focus();
      return;
    }

    busyRef.current = true;
    setBusy(true);
    announceError('');
    announceStatus('Saving AI processing permission…');
    const reqId = ++requestIdRef.current;
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;

    try {
      const response = await apiAction(
        actionPath,
        {
          ...(extraFields ?? {}),
          version: String(draftVersion),
          permission: selectedPermission,
          origin,
          reason: trimmedReason,
          confirm_less_restrictive: isLessRestrictive && confirmedLessRestrictive ? 'yes' : '',
        },
        controller.signal,
      );
      if (!mountedRef.current || requestIdRef.current !== reqId || controller.signal.aborted) {
        return;
      }
      await client.invalidateQueries({ queryKey: ['page'], refetchType: 'none' });
      if (!mountedRef.current || requestIdRef.current !== reqId || controller.signal.aborted) {
        return;
      }
      if (!('redirect' in response)) {
        const updatedPage: UiPage = response;
        if (updatedPage.data.refresh_failed === true) {
          client.setQueryData<UiPage>(pageKey(address), (prev) => {
            if (!prev || prev.page !== updatedPage.page) return updatedPage;
            if (prev.page === 'book' && updatedPage.page === 'book') {
              return {
                ...prev,
                data: {
                  ...prev.data,
                  work: {
                    ...prev.data.work,
                    ai_processing_permission: updatedPage.data.ai_permission,
                    semantic_coverage: null,
                  },
                  ai_permission: updatedPage.data.ai_permission,
                  semantic_coverage: null,
                  permission_message: updatedPage.data.permission_message,
                  permission_error: text(updatedPage.data.permission_error),
                  refresh_failed: true,
                },
              };
            }
            if (prev.page === 'intake_detail' && updatedPage.page === 'intake_detail') {
              const updatedJob =
                updatedPage.data.job && typeof updatedPage.data.job === 'object'
                  ? updatedPage.data.job
                  : {};
              return {
                ...prev,
                data: {
                  ...prev.data,
                  job: {
                    ...prev.data.job,
                    ...(updatedJob.readiness !== undefined
                      ? { readiness: updatedJob.readiness }
                      : {}),
                    ...(updatedJob.semantic_label !== undefined
                      ? { semantic_label: updatedJob.semantic_label }
                      : {}),
                    ...(updatedJob.review_label !== undefined
                      ? { review_label: updatedJob.review_label }
                      : {}),
                    ...(updatedJob.version !== undefined ? { version: updatedJob.version } : {}),
                    ai_processing_permission: updatedPage.data.ai_permission,
                  },
                  ai_permission: updatedPage.data.ai_permission,
                  counts: updatedPage.data.counts,
                  target_page: updatedPage.data.target_page,
                  work_targets: updatedPage.data.work_targets,
                  can_pause: updatedPage.data.can_pause,
                  can_resume: updatedPage.data.can_resume,
                  can_request_review: updatedPage.data.can_request_review,
                  retry_semantic: updatedPage.data.retry_semantic,
                  permission_message: updatedPage.data.permission_message,
                  permission_error: text(updatedPage.data.permission_error),
                  refresh_failed: true,
                },
              };
            }
            return updatedPage;
          });
        } else {
          client.setQueryData(pageKey(address), updatedPage);
        }
        const serverMessage =
          text(updatedPage.data.permission_message) || text(updatedPage.data.message);
        const serverWarning = text(updatedPage.data.permission_error);
        announceStatus(
          serverMessage ||
            (selectedPermission === 'local_only'
              ? 'AI processing permission saved as Local only.'
              : 'AI processing permission saved as External AI allowed. No paid processing was started.'),
        );
        if (serverWarning) {
          announceError(serverWarning);
        }
      } else {
        announceStatus('AI processing permission saved.');
      }
      setConfirmedLessRestrictive(false);
      focusTriggerOnCloseRef.current = true;
      setEditing(false);
    } catch (caught) {
      if (!mountedRef.current || requestIdRef.current !== reqId || controller.signal.aborted) {
        return;
      }
      if (caught instanceof DOMException && caught.name === 'AbortError') {
        return;
      }
      if (caught instanceof ApiError && caught.page) {
        client.setQueryData(pageKey(address), caught.page);
      }
      announceStatus('');
      announceError(
        caught instanceof Error
          ? caught.message
          : 'The AI processing permission could not be saved. Your input is still here.',
      );
    } finally {
      if (abortRef.current === controller) {
        abortRef.current = null;
      }
      if (mountedRef.current && requestIdRef.current === reqId) {
        busyRef.current = false;
        setBusy(false);
      }
    }
  }

  const Heading = headingLevel;

  return (
    <section
      ref={panelRef}
      id={id}
      className="ai-permission-panel"
      aria-labelledby={headingId}
      tabIndex={-1}
    >
      <Heading id={headingId}>AI processing permission</Heading>
      <p className="ai-permission-summary">
        <span
          className={`ai-permission-badge ${currentIsLocalOnly ? 'ai-permission-local' : 'ai-permission-external'}`}
        >
          {currentLabel}
        </span>
      </p>
      <p className="hint">
        {currentIsLocalOnly
          ? 'Text from this source is never sent to an external AI provider (no external semantic indexing or AI metadata review), regardless of library defaults or project settings. Local reading, exact search, and manual editing remain available.'
          : 'This source allows external AI processing when you separately authorize a feature within accepted spending limits. It follows the source into every project.'}
      </p>
      <dl className="details-list ai-permission-details">
        <div>
          <dt>Origin</dt>
          <dd>{currentOriginLabel}</dd>
        </div>
        <div>
          <dt>Reason</dt>
          <dd>
            {currentReason ||
              (!knownPermission
                ? 'AI processing permission could not be verified; treating this source as local-only.'
                : 'Not recorded')}
          </dd>
        </div>
        {Boolean(permission.updated_at) && (
          <div>
            <dt>Last updated</dt>
            <dd>{text(permission.updated_at)}</dd>
          </div>
        )}
      </dl>

      {/* Live regions stay permanently mounted so screen readers announce every change. */}
      <div
        className={`ai-permission-feedback${statusMessage ? ' notice' : ''}`}
        role="status"
        aria-label="AI processing permission status"
        aria-live="polite"
        aria-atomic="true"
      >
        {statusMessage}
      </div>
      <div
        className={`ai-permission-error${errorMessage ? ' notice error review-error' : ''}`}
        role="alert"
        aria-label="AI processing permission error"
        aria-live="assertive"
        aria-atomic="true"
      >
        {errorMessage}
      </div>

      {!editing ? (
        <div className="ai-permission-actions">
          <button
            ref={triggerRef}
            type="button"
            className="secondary"
            aria-expanded={false}
            onClick={openEditor}
          >
            Change AI processing permission
          </button>
        </div>
      ) : (
        <form
          id={editorId}
          className="ai-permission-form"
          onSubmit={(event) => void handleSubmit(event)}
          aria-busy={busy}
          noValidate
        >
          <fieldset className="ai-permission-radio-group">
            <legend>Choose AI processing permission</legend>
            <label className="ai-permission-radio">
              <input
                ref={localRadioRef}
                type="radio"
                name="permission"
                value="local_only"
                checked={selectedPermission === 'local_only'}
                aria-describedby={localHelpId}
                onChange={() => {
                  setSelectedPermission('local_only');
                  setConfirmedLessRestrictive(false);
                  announceError('');
                }}
              />
              <span>
                <strong>Local only</strong>
                <span id={localHelpId} className="hint ai-permission-radio-help">
                  Never send text from this source to external AI providers. Existing cached
                  embeddings are preserved without re-sending this source.
                </span>
              </span>
            </label>
            <label className="ai-permission-radio">
              <input
                ref={externalRadioRef}
                type="radio"
                name="permission"
                value="external_allowed"
                checked={selectedPermission === 'external_allowed'}
                aria-describedby={externalHelpId}
                onChange={() => {
                  setSelectedPermission('external_allowed');
                  setConfirmedLessRestrictive(false);
                  announceError('');
                }}
              />
              <span>
                <strong>External AI allowed</strong>
                <span id={externalHelpId} className="hint ai-permission-radio-help">
                  Allow separately authorized external AI processing within accepted spending
                  limits. Saving this does not start paid work automatically.
                </span>
              </span>
            </label>
          </fieldset>

          <label htmlFor={originId}>Origin</label>
          <select
            id={originId}
            name="origin"
            value={origin}
            onChange={(event) => {
              setOrigin(toEditableOrigin(event.target.value));
              announceError('');
            }}
          >
            {ORIGIN_OPTIONS.map((item) => (
              <option key={item.value} value={item.value}>
                {item.label}
              </option>
            ))}
          </select>

          <label htmlFor={reasonId}>Reason</label>
          <textarea
            ref={reasonRef}
            id={reasonId}
            name="reason"
            rows={3}
            maxLength={1000}
            required
            value={reason}
            aria-describedby={reasonHelpId}
            onChange={(event) => {
              setReason(event.target.value);
              announceError('');
            }}
          />
          <p id={reasonHelpId} className="hint">
            Record why this source has this permission (for example, licensed library e-resource
            terms, publisher restriction, or personal DRM-free copy).
          </p>

          {isLessRestrictive && (
            <div
              className="notice ai-permission-confirm"
              role="group"
              aria-labelledby={confirmHelpId}
            >
              <p id={confirmHelpId}>
                <strong>Confirm less-restrictive AI processing permission.</strong> You are changing
                this source from <strong>Local only</strong> to <strong>External AI allowed</strong>
                . Verify that the source’s license or terms allow sending extracted text to an
                external AI provider.
              </p>
              <label className="checkbox-label ai-permission-confirm-label" htmlFor={confirmId}>
                <input
                  ref={confirmRef}
                  id={confirmId}
                  type="checkbox"
                  name="confirm_less_restrictive"
                  value="yes"
                  checked={confirmedLessRestrictive}
                  onChange={(event) => {
                    setConfirmedLessRestrictive(event.target.checked);
                    announceError('');
                  }}
                />
                <span>
                  I confirm this source’s license or terms allow external AI processing, and I want
                  to change it from Local only to External AI allowed.
                </span>
              </label>
            </div>
          )}

          <div className="ai-permission-actions">
            <button type="submit" aria-disabled={busy}>
              {busy
                ? 'Saving…'
                : isLessRestrictive
                  ? 'Confirm and allow external AI'
                  : 'Save AI processing permission'}
            </button>
            <button type="button" className="secondary" aria-disabled={busy} onClick={closeEditor}>
              Cancel
            </button>
          </div>
        </form>
      )}
    </section>
  );
}
