import { Fragment, useEffect, useRef, useState, type ReactNode, type RefObject } from 'react';
import { Link, useLocation } from 'react-router-dom';
import { apiDownload, apiSendToZotero, type Fields } from '../api';
import type {
  ChatCitationDraft,
  ChatContinueAction,
  ChatPassagePointer,
  ChatPendingContinuation,
  ChatSelectionSuggestion,
  ChatToolCallRecord,
} from '../chatApi';
import {
  isSafeLocalReaderPath,
  readChatReturnFromLocationState,
  type ChatReturnSnapshot,
} from '../chatReturn';
import { BookshareReaderLink } from './BookshareReaderLink';
import { safeBookshareReaderHref } from '../data';

const INLINE_POINTER_TOKEN_RE = /\[?(pp_[0-9a-f]{24})\]?/g;

export function formatPointerCitationLabel(pointer: ChatPassagePointer): string {
  const title = pointer.title.trim() || pointer.work_id || 'Library source';
  const loc = pointer.locator?.display?.trim() || '';
  if (loc) return `${title}, ${loc}`;
  if (pointer.heading && pointer.heading.trim()) {
    return `${title} — ${pointer.heading.trim()}`;
  }
  return title;
}

export function readableReplyTextForSpeech(
  text: string,
  pointers: ChatPassagePointer[] | undefined,
): string {
  if (!text || !pointers || pointers.length === 0) return text;
  const byHandle = new Map<string, ChatPassagePointer>();
  for (const ptr of pointers) {
    byHandle.set(ptr.handle, ptr);
  }
  return text.replace(INLINE_POINTER_TOKEN_RE, (full, handle: string) => {
    const ptr = byHandle.get(handle);
    if (!ptr) return full;
    return formatPointerCitationLabel(ptr);
  });
}

function renderInlineWithPointers(
  line: string,
  byHandle: Map<string, ChatPassagePointer>,
  options: {
    turnId: string;
    lineKey: string;
    buildReturnState: (focusId: string) => ChatReturnSnapshot | null;
    onBeforeOpenPassage: (focusId: string) => void;
  },
): ReactNode {
  if (byHandle.size === 0) return line;
  const nodes: ReactNode[] = [];
  let cursor = 0;
  let matchIdx = 0;
  INLINE_POINTER_TOKEN_RE.lastIndex = 0;
  let match = INLINE_POINTER_TOKEN_RE.exec(line);
  while (match !== null) {
    const full = match[0];
    const handle = match[1];
    const ptr = byHandle.get(handle);
    if (ptr) {
      if (match.index > cursor) {
        nodes.push(line.slice(cursor, match.index));
      }
      const label = formatPointerCitationLabel(ptr);
      const inlineId = `chat-inline-ptr-${options.turnId}-${handle}-${options.lineKey}-${matchIdx}`;
      const localUrl = isSafeLocalReaderPath(ptr.read_url) ? ptr.read_url : null;
      const safeBookshareUrl = safeBookshareReaderHref(ptr.bookshare_reader_url);
      if (localUrl) {
        const retSnap = options.buildReturnState(inlineId);
        const ariaCue = ptr.pointer_only
          ? `Open passage: ${label} (Local only — Passage pointer)`
          : `Open passage: ${label}`;
        nodes.push(
          <Link
            key={inlineId}
            id={inlineId}
            className="chat-inline-pointer-link"
            to={localUrl}
            state={retSnap ? { chatReturn: retSnap } : undefined}
            aria-label={ariaCue}
            onClick={() => options.onBeforeOpenPassage(inlineId)}
          >
            {label}
          </Link>,
        );
      } else if (safeBookshareUrl) {
        nodes.push(
          <span key={inlineId} className="chat-inline-pointer-group">
            <span>{label}</span>{' '}
            <BookshareReaderLink url={safeBookshareUrl} destinationCue={label} variant="inline" />
          </span>,
        );
      } else {
        nodes.push(
          <span key={inlineId} className="chat-inline-pointer-label">
            {label}
          </span>,
        );
      }
      cursor = match.index + full.length;
      matchIdx += 1;
    }
    match = INLINE_POINTER_TOKEN_RE.exec(line);
  }
  if (nodes.length === 0) return line;
  if (cursor < line.length) {
    nodes.push(line.slice(cursor));
  }
  return nodes;
}

export function renderChatReplyParagraphs(
  text: string,
  pointers: ChatPassagePointer[] | undefined,
  options: {
    turnId: string;
    buildReturnState: (focusId: string) => ChatReturnSnapshot | null;
    onBeforeOpenPassage: (focusId: string) => void;
  },
): ReactNode {
  const byHandle = new Map<string, ChatPassagePointer>();
  for (const ptr of pointers ?? []) {
    byHandle.set(ptr.handle, ptr);
  }
  const normalized = text.replace(/\r\n/g, '\n');
  const blocks = normalized.split(/\n{2,}/);
  return blocks.map((block, blockIdx) => {
    const lines = block.split('\n');
    return (
      <p key={blockIdx}>
        {lines.map((line, lineIdx) => (
          <Fragment key={lineIdx}>
            {lineIdx > 0 && <br />}
            {renderInlineWithPointers(line, byHandle, {
              turnId: options.turnId,
              lineKey: `${blockIdx}-${lineIdx}`,
              buildReturnState: options.buildReturnState,
              onBeforeOpenPassage: options.onBeforeOpenPassage,
            })}
          </Fragment>
        ))}
      </p>
    );
  });
}

function formatToolName(toolName: string): string {
  if (toolName === 'search_library') return 'Library search';
  if (toolName === 'read_passage') return 'Read passage';
  if (toolName === 'get_book_contents') return 'Book contents';
  if (toolName === 'lookup_scripture_passage') return 'Scripture index';
  if (toolName === 'suggest_selection') return 'Suggest selection';
  if (toolName === 'draft_citation') return 'Draft Chicago 18 citation';
  if (toolName === 'list_project_selections') return 'Project selections';
  if (toolName === 'list_project_work_notes') return 'Project work notes';
  return toolName;
}

type ZoteroScope = 'work' | 'section' | 'unit' | 'selection' | 'passage';

function resolvePointerZoteroTarget(
  ptr: ChatPassagePointer,
): { targetId: string; scope: ZoteroScope } | null {
  switch (ptr.target_kind) {
    case 'selection':
      if (ptr.selection_id) return { targetId: ptr.selection_id, scope: 'selection' };
      break;
    case 'passage':
      if (ptr.passage_id) return { targetId: ptr.passage_id, scope: 'passage' };
      break;
    case 'unit':
      if (ptr.unit_id) return { targetId: ptr.unit_id, scope: 'unit' };
      break;
    case 'section':
      if (ptr.section_id) return { targetId: ptr.section_id, scope: 'section' };
      break;
    case 'work':
      if (ptr.work_id) return { targetId: ptr.work_id, scope: 'work' };
      break;
  }
  if (ptr.selection_id) return { targetId: ptr.selection_id, scope: 'selection' };
  if (ptr.passage_id) return { targetId: ptr.passage_id, scope: 'passage' };
  if (ptr.unit_id) return { targetId: ptr.unit_id, scope: 'unit' };
  if (ptr.section_id) return { targetId: ptr.section_id, scope: 'section' };
  if (ptr.work_id) return { targetId: ptr.work_id, scope: 'work' };
  return null;
}

function normalizeZoteroScope(raw: string): ZoteroScope {
  if (raw === 'work' || raw === 'section' || raw === 'unit' || raw === 'selection') return raw;
  return 'passage';
}

function errorText(error: unknown): string {
  if (error instanceof Error && error.message.trim()) return error.message;
  return 'Could not complete the Zotero export right now.';
}

export function ChatZoteroAction({
  targetId,
  scope,
  segmentId,
  suppliedLocator,
  sourceLabel,
  announceStatus,
  showAlwaysDownload = false,
}: {
  targetId: string;
  scope: ZoteroScope;
  segmentId?: string | null;
  suppliedLocator?: string | null;
  sourceLabel: string;
  announceStatus?: (message: string) => void;
  showAlwaysDownload?: boolean;
}) {
  const trimmedLocator = suppliedLocator?.trim() || '';
  const entityKey = `${targetId}:${scope}:${segmentId ?? ''}:${trimmedLocator}`;
  const [busyState, setBusyState] = useState<{ key: string; action: 'send' | 'download' } | null>(
    null,
  );
  const [feedback, setFeedback] = useState<{
    key: string;
    message: string;
    tone: 'status' | 'notice' | 'error';
    showFallbackDownload: boolean;
  } | null>(null);
  const mountedRef = useRef(true);
  const busyRef = useRef(false);
  const reqIdRef = useRef(0);
  const activeKeyRef = useRef(entityKey);
  const controllerRef = useRef<AbortController | null>(null);

  useEffect(() => {
    mountedRef.current = true;
    activeKeyRef.current = entityKey;
    busyRef.current = false;
    setBusyState(null);
    setFeedback(null);
    return () => {
      mountedRef.current = false;
      busyRef.current = false;
      reqIdRef.current += 1;
      controllerRef.current?.abort();
      controllerRef.current = null;
    };
  }, [entityKey]);

  const busyAction = busyState?.key === entityKey ? busyState.action : null;
  const activeFeedback = feedback?.key === entityKey ? feedback : null;
  const payload: Fields = {
    scope,
    ...(segmentId ? { segment: segmentId } : {}),
    ...(trimmedLocator ? { locator_type: 'section', locator_value: trimmedLocator } : {}),
  };

  async function handleSend() {
    if (busyRef.current) return;
    busyRef.current = true;
    const id = ++reqIdRef.current;
    const key = entityKey;
    const controller = new AbortController();
    controllerRef.current = controller;
    setBusyState({ key, action: 'send' });
    const startMsg = `Sending ${sourceLabel} to Zotero…`;
    setFeedback({ key, message: startMsg, tone: 'status', showFallbackDownload: false });
    announceStatus?.(startMsg);
    try {
      const result = await apiSendToZotero(targetId, payload, controller.signal);
      if (
        controller.signal.aborted ||
        !mountedRef.current ||
        reqIdRef.current !== id ||
        activeKeyRef.current !== key
      ) {
        return;
      }
      setFeedback({
        key,
        message: result.message,
        tone: result.sent ? 'status' : 'notice',
        showFallbackDownload: !result.sent,
      });
      announceStatus?.(result.message);
    } catch (error) {
      if (
        controller.signal.aborted ||
        (error instanceof DOMException && error.name === 'AbortError') ||
        !mountedRef.current ||
        reqIdRef.current !== id ||
        activeKeyRef.current !== key
      ) {
        return;
      }
      const msg = errorText(error);
      setFeedback({ key, message: msg, tone: 'error', showFallbackDownload: true });
      announceStatus?.(msg);
    } finally {
      if (controllerRef.current === controller) controllerRef.current = null;
      if (mountedRef.current && reqIdRef.current === id && activeKeyRef.current === key) {
        busyRef.current = false;
        setBusyState(null);
      }
    }
  }

  async function handleDownloadCsl() {
    if (busyRef.current) return;
    busyRef.current = true;
    const id = ++reqIdRef.current;
    const key = entityKey;
    const controller = new AbortController();
    controllerRef.current = controller;
    setBusyState({ key, action: 'download' });
    const startMsg = `Preparing CSL-JSON export for ${sourceLabel}…`;
    setFeedback({
      key,
      message: startMsg,
      tone: 'status',
      showFallbackDownload: showAlwaysDownload,
    });
    announceStatus?.(startMsg);
    try {
      await apiDownload(
        `/api/zotero/export/${encodeURIComponent(targetId)}`,
        payload,
        controller.signal,
        () =>
          !controller.signal.aborted &&
          mountedRef.current &&
          reqIdRef.current === id &&
          activeKeyRef.current === key,
      );
      if (
        controller.signal.aborted ||
        !mountedRef.current ||
        reqIdRef.current !== id ||
        activeKeyRef.current !== key
      ) {
        return;
      }
      const doneMsg = 'CSL-JSON download is ready. Import it in Zotero using File → Import.';
      setFeedback({
        key,
        message: doneMsg,
        tone: 'status',
        showFallbackDownload: showAlwaysDownload,
      });
      announceStatus?.(doneMsg);
    } catch (error) {
      if (
        controller.signal.aborted ||
        (error instanceof DOMException && error.name === 'AbortError') ||
        !mountedRef.current ||
        reqIdRef.current !== id ||
        activeKeyRef.current !== key
      ) {
        return;
      }
      const msg = errorText(error);
      setFeedback({ key, message: msg, tone: 'error', showFallbackDownload: true });
      announceStatus?.(msg);
    } finally {
      if (controllerRef.current === controller) controllerRef.current = null;
      if (mountedRef.current && reqIdRef.current === id && activeKeyRef.current === key) {
        busyRef.current = false;
        setBusyState(null);
      }
    }
  }

  const showDownload = showAlwaysDownload || Boolean(activeFeedback?.showFallbackDownload);

  return (
    <div className="chat-zotero-action">
      <div className="chat-zotero-buttons">
        <button
          type="button"
          className="secondary chat-compact-button"
          disabled={busyAction !== null}
          aria-label={`Send to Zotero: ${sourceLabel}`}
          onClick={() => {
            void handleSend();
          }}
        >
          {busyAction === 'send' ? 'Sending to Zotero…' : 'Send to Zotero'}
        </button>
        {showDownload && (
          <button
            type="button"
            className="secondary chat-compact-button"
            disabled={busyAction !== null}
            aria-label={`Download CSL-JSON: ${sourceLabel}`}
            onClick={() => {
              void handleDownloadCsl();
            }}
          >
            {busyAction === 'download' ? 'Preparing CSL-JSON…' : 'Download CSL-JSON'}
          </button>
        )}
      </div>
      <div
        className="chat-zotero-feedback-slot"
        role={announceStatus ? undefined : 'status'}
        aria-live={announceStatus ? undefined : 'polite'}
      >
        {activeFeedback && (
          <p className={`chat-zotero-feedback chat-zotero-feedback--${activeFeedback.tone}`}>
            {activeFeedback.message}
          </p>
        )}
      </div>
    </div>
  );
}

export function ChatTurnToolActivity({
  toolCalls,
}: {
  toolCalls: ChatToolCallRecord[] | undefined;
}) {
  if (!toolCalls || toolCalls.length === 0) return null;
  const refusedCount = toolCalls.filter((item) => item.status === 'refused').length;
  const summaryLabel =
    refusedCount > 0
      ? `Library research steps (${toolCalls.length}, ${refusedCount} refused by policy)`
      : `Library research steps (${toolCalls.length})`;

  return (
    <details className="chat-tool-activity">
      <summary>{summaryLabel}</summary>
      <ol className="chat-tool-activity-list">
        {toolCalls.map((item, idx) => (
          <li
            key={`${item.step_number}-${item.call_id ?? idx}`}
            className={`chat-tool-activity-item${
              item.status === 'refused' ? ' chat-tool-activity-item--refused' : ''
            }`}
          >
            <div className="chat-tool-activity-head">
              <strong>
                Step {item.step_number || idx + 1}: {formatToolName(item.tool_name)}
              </strong>
              {item.mode === 'semantic' && item.semantic_active === true && (
                <span className="chat-research-badge">Semantic search</span>
              )}
              {item.mode === 'exact' && <span className="chat-research-badge">Exact search</span>}
              {item.status === 'refused' && (
                <span className="chat-research-badge chat-research-badge--refused">
                  Policy refusal{item.rule ? `: ${item.rule}` : ''}
                </span>
              )}
              {item.status === 'error' && (
                <span className="chat-research-badge chat-research-badge--refused">Tool error</span>
              )}
              {item.work_record_seq !== null && (
                <span className="chat-research-badge">Work record #{item.work_record_seq}</span>
              )}
            </div>
            <p className="chat-tool-activity-summary">{item.summary || item.status_line}</p>
          </li>
        ))}
      </ol>
    </details>
  );
}

export function ChatTurnSources({
  turnId,
  pointers,
  buildReturnState,
  onBeforeOpenPassage,
  announceStatus,
  headingLevel = 4,
}: {
  turnId: string;
  pointers: ChatPassagePointer[] | undefined;
  buildReturnState: (focusId: string) => ChatReturnSnapshot | null;
  onBeforeOpenPassage: (focusId: string) => void;
  announceStatus?: (message: string) => void;
  headingLevel?: 3 | 4;
}) {
  if (!pointers || pointers.length === 0) return null;
  const headingText = `Sources and passage pointers (${pointers.length})`;

  return (
    <section className="chat-turn-sources" aria-label={headingText}>
      {headingLevel === 3 ? (
        <h3 className="chat-turn-sources-heading">{headingText}</h3>
      ) : (
        <h4 className="chat-turn-sources-heading">{headingText}</h4>
      )}
      <ul className="chat-pointer-list">
        {pointers.map((ptr) => {
          const linkId = `chat-ptr-${turnId}-${ptr.handle}`;
          const citationLabel = formatPointerCitationLabel(ptr);
          const localUrl = isSafeLocalReaderPath(ptr.read_url) ? ptr.read_url : null;
          const safeBookshareUrl = safeBookshareReaderHref(ptr.bookshare_reader_url);
          const retSnap = localUrl ? buildReturnState(linkId) : null;
          const openLabel = ptr.target_kind === 'work' ? 'Open book' : 'Open passage';
          const openAria = `${openLabel}: ${citationLabel}`;
          const zoteroTarget = resolvePointerZoteroTarget(ptr);
          const scriptureBadge =
            ptr.scripture_provenance === 'inferred'
              ? 'Inferred Scripture reference (from context)'
              : ptr.scripture_provenance === 'explicit'
                ? 'Explicit Scripture reference'
                : ptr.scripture_label;
          const rawMatchBadge =
            ptr.match_kind === 'direct'
              ? 'Direct match'
              : ptr.match_kind === 'connection'
                ? 'Possible connection'
                : ptr.match_kind && ptr.match_kind.startsWith('scripture_')
                  ? null
                  : ptr.match_label;
          const matchBadge =
            rawMatchBadge && rawMatchBadge !== scriptureBadge ? rawMatchBadge : null;

          return (
            <li key={ptr.handle} className="chat-pointer-item">
              <div className="chat-pointer-info">
                <p className="chat-pointer-title">
                  <strong>{ptr.title || ptr.work_id || 'Library source'}</strong>
                  {ptr.authors.length > 0 && ` — ${ptr.authors.join(', ')}`}
                  {ptr.locator?.display && ` · ${ptr.locator.display}`}
                </p>
                {ptr.heading && <p className="hint chat-pointer-heading">{ptr.heading}</p>}
                <div className="chat-pointer-badges">
                  {matchBadge && (
                    <span
                      className={`chat-research-badge${
                        ptr.match_kind === 'connection'
                          ? ' chat-research-badge--connection'
                          : ' chat-research-badge--direct'
                      }`}
                    >
                      {matchBadge}
                    </span>
                  )}
                  {scriptureBadge && (
                    <span
                      className={`chat-research-badge${
                        ptr.scripture_provenance === 'inferred'
                          ? ' chat-research-badge--inferred'
                          : ' chat-research-badge--direct'
                      }`}
                    >
                      {scriptureBadge}
                    </span>
                  )}
                  {ptr.pointer_only && (
                    <span className="chat-research-badge chat-research-badge--local-only">
                      Local only — Passage pointer
                    </span>
                  )}
                </div>
              </div>

              <div className="chat-pointer-actions">
                {localUrl && (
                  <Link
                    id={linkId}
                    className="button secondary chat-compact-button"
                    to={localUrl}
                    state={retSnap ? { chatReturn: retSnap } : undefined}
                    aria-label={openAria}
                    onClick={() => onBeforeOpenPassage(linkId)}
                  >
                    {openLabel}
                  </Link>
                )}
                {safeBookshareUrl && (
                  <BookshareReaderLink
                    url={safeBookshareUrl}
                    destinationCue={citationLabel}
                    variant="button"
                    className="chat-compact-button"
                  />
                )}
                {zoteroTarget && (ptr.available_locally || Boolean(localUrl)) && (
                  <ChatZoteroAction
                    targetId={zoteroTarget.targetId}
                    scope={zoteroTarget.scope}
                    sourceLabel={citationLabel}
                    announceStatus={announceStatus}
                  />
                )}
                {!localUrl && !safeBookshareUrl && (
                  <span className="hint">Not currently available locally</span>
                )}
              </div>
            </li>
          );
        })}
      </ul>
    </section>
  );
}

export function ChatSuggestedSelections({
  turnId,
  suggestions,
  busy = false,
  archived = false,
  pendingSuggestionIds,
  canDecide = true,
  onConfirm,
  onDismiss,
  buildReturnState,
  onBeforeOpenPassage,
  announceStatus,
  headingLevel = 4,
}: {
  turnId: string;
  suggestions: ChatSelectionSuggestion[] | undefined;
  busy?: boolean;
  archived?: boolean;
  pendingSuggestionIds?: ReadonlySet<string>;
  canDecide?: boolean;
  onConfirm?: (suggestion: ChatSelectionSuggestion) => Promise<void> | void;
  onDismiss?: (suggestion: ChatSelectionSuggestion) => Promise<void> | void;
  buildReturnState: (focusId: string) => ChatReturnSnapshot | null;
  onBeforeOpenPassage: (focusId: string) => void;
  announceStatus?: (message: string) => void;
  headingLevel?: 3 | 4;
}) {
  const cardRefs = useRef<Map<string, HTMLElement>>(new Map());
  const cardHeadingRefs = useRef<Map<string, HTMLHeadingElement>>(new Map());
  const focusAfterDecisionRef = useRef<{
    id: string;
    trigger: HTMLButtonElement | null;
    sawPending: boolean;
  } | null>(null);

  useEffect(() => {
    const pending = focusAfterDecisionRef.current;
    if (!pending || !suggestions) return;
    const item = suggestions.find((s) => s.id === pending.id);
    if (!item) {
      focusAfterDecisionRef.current = null;
      return;
    }
    const isStillInFlight = Boolean(pendingSuggestionIds?.has(pending.id));
    if (isStillInFlight) {
      pending.sawPending = true;
      return;
    }
    if (item.status !== 'pending') {
      focusAfterDecisionRef.current = null;
      const active = document.activeElement;
      const cardEl = cardRefs.current.get(pending.id);
      const focusStillHere =
        !active ||
        active === document.body ||
        active === document.documentElement ||
        active === pending.trigger ||
        Boolean(cardEl && cardEl.contains(active));
      if (focusStillHere) {
        cardHeadingRefs.current.get(pending.id)?.focus();
      }
    } else if (pending.sawPending) {
      // Request completed without transitioning status (e.g. server error); clear pending focus transfer.
      focusAfterDecisionRef.current = null;
    }
  }, [suggestions, pendingSuggestionIds]);

  if (!suggestions || suggestions.length === 0) return null;
  const sectionHeadingId = `chat-suggestions-heading-${turnId}`;
  const sectionLabel =
    suggestions.length === 1
      ? 'Suggested selection (1)'
      : `Suggested selections (${suggestions.length})`;

  return (
    <section className="chat-suggested-selections" aria-labelledby={sectionHeadingId}>
      {headingLevel === 3 ? (
        <h3 id={sectionHeadingId} className="chat-turn-sources-heading">
          {sectionLabel}
        </h3>
      ) : (
        <h4 id={sectionHeadingId} className="chat-turn-sources-heading">
          {sectionLabel}
        </h4>
      )}
      <div className="chat-suggestion-list">
        {suggestions.map((sugg) => {
          const cardHeadingId = `chat-suggestion-heading-${sugg.id}`;
          const sourceLabel = sugg.locator?.display
            ? `${sugg.work_title || sugg.work_id}, ${sugg.locator.display}`
            : sugg.work_title || sugg.work_id || 'Library source';
          const isPendingThis = Boolean(pendingSuggestionIds?.has(sugg.id));
          const actionDisabled = busy || archived || isPendingThis;
          const localReadUrl = isSafeLocalReaderPath(sugg.read_url) ? sugg.read_url : null;
          const safeBookshareUrl = safeBookshareReaderHref(sugg.bookshare_reader_url);
          const localSelUrl = isSafeLocalReaderPath(sugg.selection_url) ? sugg.selection_url : null;
          const localCiteUrl = isSafeLocalReaderPath(sugg.citation_url) ? sugg.citation_url : null;
          const openLinkId = `chat-sugg-open-${sugg.id}`;
          const selLinkId = `chat-sugg-sel-${sugg.id}`;
          const citeLinkId = `chat-sugg-cite-${sugg.id}`;

          const statusBadgeLabel =
            sugg.status === 'confirmed'
              ? 'Confirmed as your Selection'
              : sugg.status === 'dismissed'
                ? 'Dismissed'
                : 'Awaiting author confirmation';

          const setCardRef = (el: HTMLElement | null) => {
            if (el) {
              cardRefs.current.set(sugg.id, el);
            } else {
              cardRefs.current.delete(sugg.id);
            }
          };

          const setHeadingRef = (el: HTMLHeadingElement | null) => {
            if (el) {
              cardHeadingRefs.current.set(sugg.id, el);
            } else {
              cardHeadingRefs.current.delete(sugg.id);
            }
          };

          const handleConfirmClick = async (trigger: HTMLButtonElement) => {
            if (!onConfirm) return;
            focusAfterDecisionRef.current = {
              id: sugg.id,
              trigger,
              sawPending: Boolean(pendingSuggestionIds?.has(sugg.id)),
            };
            await onConfirm(sugg);
          };

          const handleDismissClick = async (trigger: HTMLButtonElement) => {
            if (!onDismiss) return;
            focusAfterDecisionRef.current = {
              id: sugg.id,
              trigger,
              sawPending: Boolean(pendingSuggestionIds?.has(sugg.id)),
            };
            await onDismiss(sugg);
          };

          return (
            <article
              key={sugg.id}
              ref={setCardRef}
              className={`chat-suggestion-card chat-suggestion-card--${sugg.status}`}
              aria-labelledby={cardHeadingId}
            >
              {headingLevel === 3 ? (
                <h4
                  id={cardHeadingId}
                  ref={setHeadingRef}
                  tabIndex={-1}
                  className="chat-suggestion-card-heading"
                >
                  Suggested selection: {sourceLabel}
                </h4>
              ) : (
                <h5
                  id={cardHeadingId}
                  ref={setHeadingRef}
                  tabIndex={-1}
                  className="chat-suggestion-card-heading"
                >
                  Suggested selection: {sourceLabel}
                </h5>
              )}

              <div className="chat-pointer-badges">
                <span
                  className={`chat-research-badge${
                    sugg.status === 'confirmed'
                      ? ' chat-research-badge--direct'
                      : sugg.status === 'dismissed'
                        ? ' chat-research-badge--refused'
                        : ' chat-research-badge--connection'
                  }`}
                >
                  {statusBadgeLabel}
                </span>
                {sugg.ai_permission === 'local_only' && (
                  <span className="chat-research-badge chat-research-badge--local-only">
                    Local only — previewed on this computer only (never sent to AI)
                  </span>
                )}
                {(sugg.status === 'pending'
                  ? (sugg.suggestion_work_record_seq ?? sugg.work_record_seq)
                  : sugg.decision_work_record_seq) !== null && (
                  <span className="chat-research-badge">
                    Work record #
                    {sugg.status === 'pending'
                      ? (sugg.suggestion_work_record_seq ?? sugg.work_record_seq)
                      : sugg.decision_work_record_seq}
                  </span>
                )}
              </div>

              {sugg.reason && (
                <p className="chat-suggestion-reason">
                  <strong>Why suggested:</strong> {sugg.reason}
                </p>
              )}

              {sugg.available_locally && sugg.preview_text ? (
                <div className="chat-suggestion-preview-box">
                  <p className="hint chat-suggestion-preview-meta">
                    Local preview
                    {sugg.unit_title ? ` · ${sugg.unit_title}` : ''}
                    {sugg.attribution ? ` · ${sugg.attribution}` : ''}
                    {sugg.char_count > 0
                      ? ` · ${sugg.char_count} characters (${sugg.block_count} ${
                          sugg.block_count === 1 ? 'block' : 'blocks'
                        })`
                      : ''}
                  </p>
                  <blockquote
                    className="chat-suggestion-preview"
                    aria-label={`Local passage preview for ${sourceLabel}`}
                  >
                    {sugg.preview_text}
                  </blockquote>
                </div>
              ) : (
                <p className="hint">
                  {sugg.unavailable_reason || 'Passage preview is not currently available locally.'}
                </p>
              )}

              {sugg.warnings.length > 0 && (
                <ul className="chat-warning-list" aria-label={`Warnings for ${sourceLabel}`}>
                  {sugg.warnings.map((warn, idx) => (
                    <li key={idx}>{warn}</li>
                  ))}
                </ul>
              )}

              {sugg.status === 'pending' && (
                <>
                  <p className="hint chat-suggestion-provenance-note">
                    {canDecide
                      ? 'Nothing has been saved yet. Confirming creates this Selection as yours with provenance “suggested by the assistant, accepted by the author”.'
                      : 'Finish or stop the paused step below before confirming or dismissing this suggestion.'}
                  </p>
                  <div className="chat-suggestion-actions">
                    {canDecide && onConfirm && !archived && (
                      <button
                        type="button"
                        disabled={actionDisabled || !sugg.available_locally}
                        aria-label={`Confirm selection: ${sourceLabel}`}
                        onClick={(ev) => {
                          void handleConfirmClick(ev.currentTarget);
                        }}
                      >
                        {isPendingThis ? 'Saving selection…' : 'Confirm selection'}
                      </button>
                    )}
                    {canDecide && onDismiss && !archived && (
                      <button
                        type="button"
                        className="secondary"
                        disabled={actionDisabled}
                        aria-label={`Dismiss suggested selection: ${sourceLabel}`}
                        onClick={(ev) => {
                          void handleDismissClick(ev.currentTarget);
                        }}
                      >
                        {isPendingThis ? 'Dismissing…' : 'Dismiss suggestion'}
                      </button>
                    )}
                    {localReadUrl && (
                      <Link
                        id={openLinkId}
                        className="button secondary chat-compact-button"
                        to={localReadUrl}
                        state={
                          buildReturnState(openLinkId)
                            ? { chatReturn: buildReturnState(openLinkId) }
                            : undefined
                        }
                        aria-label={`Open passage: ${sourceLabel}`}
                        onClick={() => onBeforeOpenPassage(openLinkId)}
                      >
                        Open passage
                      </Link>
                    )}
                    {safeBookshareUrl && (
                      <BookshareReaderLink
                        url={safeBookshareUrl}
                        destinationCue={sourceLabel}
                        variant="button"
                        className="chat-compact-button"
                      />
                    )}
                  </div>
                </>
              )}

              {sugg.status === 'confirmed' && (
                <div className="chat-suggestion-outcome">
                  <p className="chat-suggestion-confirmed-note">
                    Saved as your Selection
                    {sugg.selection_id ? ` (${sugg.selection_id})` : ''} — provenance:{' '}
                    <strong>
                      {sugg.provenance || 'suggested by the assistant, accepted by the author'}
                    </strong>
                    .
                  </p>
                  <div className="chat-suggestion-actions">
                    {localSelUrl && (
                      <Link
                        id={selLinkId}
                        className="button secondary chat-compact-button"
                        to={localSelUrl}
                        state={
                          buildReturnState(selLinkId)
                            ? { chatReturn: buildReturnState(selLinkId) }
                            : undefined
                        }
                        aria-label={`Open saved selection: ${sourceLabel}`}
                        onClick={() => onBeforeOpenPassage(selLinkId)}
                      >
                        Open selection
                      </Link>
                    )}
                    {localCiteUrl && (
                      <Link
                        id={citeLinkId}
                        className="button secondary chat-compact-button"
                        to={localCiteUrl}
                        state={
                          buildReturnState(citeLinkId)
                            ? { chatReturn: buildReturnState(citeLinkId) }
                            : undefined
                        }
                        aria-label={`Open Chicago 18 citation: ${sourceLabel}`}
                        onClick={() => onBeforeOpenPassage(citeLinkId)}
                      >
                        Open Chicago 18 citation
                      </Link>
                    )}
                    {sugg.selection_id && (
                      <ChatZoteroAction
                        targetId={sugg.selection_id}
                        scope="selection"
                        sourceLabel={sourceLabel}
                        announceStatus={announceStatus}
                      />
                    )}
                  </div>
                </div>
              )}

              {sugg.status === 'dismissed' && (
                <div className="chat-suggestion-outcome">
                  <p className="hint">
                    Dismissed by author — no Selection was created.
                    {sugg.decision_work_record_seq !== null &&
                      ` Recorded in project work record (#${sugg.decision_work_record_seq}).`}
                    {sugg.dismiss_reason ? ` Reason: ${sugg.dismiss_reason}` : ''}
                  </p>
                  <div className="chat-suggestion-actions">
                    {localReadUrl && (
                      <Link
                        id={openLinkId}
                        className="button secondary chat-compact-button"
                        to={localReadUrl}
                        state={
                          buildReturnState(openLinkId)
                            ? { chatReturn: buildReturnState(openLinkId) }
                            : undefined
                        }
                        aria-label={`Open passage: ${sourceLabel}`}
                        onClick={() => onBeforeOpenPassage(openLinkId)}
                      >
                        Open passage
                      </Link>
                    )}
                    {safeBookshareUrl && (
                      <BookshareReaderLink
                        url={safeBookshareUrl}
                        destinationCue={sourceLabel}
                        variant="button"
                        className="chat-compact-button"
                      />
                    )}
                  </div>
                </div>
              )}
            </article>
          );
        })}
      </div>
    </section>
  );
}

export function ChatCitationDrafts({
  turnId,
  drafts,
  buildReturnState,
  onBeforeOpenPassage,
  announceStatus,
  headingLevel = 4,
}: {
  turnId: string;
  drafts: ChatCitationDraft[] | undefined;
  buildReturnState: (focusId: string) => ChatReturnSnapshot | null;
  onBeforeOpenPassage: (focusId: string) => void;
  announceStatus?: (message: string) => void;
  headingLevel?: 3 | 4;
}) {
  if (!drafts || drafts.length === 0) return null;
  const sectionHeadingId = `chat-citations-heading-${turnId}`;
  const sectionLabel =
    drafts.length === 1
      ? 'Citation draft — Chicago 18 (1)'
      : `Citation drafts — Chicago 18 (${drafts.length})`;

  return (
    <section className="chat-citation-drafts" aria-labelledby={sectionHeadingId}>
      {headingLevel === 3 ? (
        <h3 id={sectionHeadingId} className="chat-turn-sources-heading">
          {sectionLabel}
        </h3>
      ) : (
        <h4 id={sectionHeadingId} className="chat-turn-sources-heading">
          {sectionLabel}
        </h4>
      )}
      <div className="chat-citation-list">
        {drafts.map((draft, idx) => {
          const cardHeadingId = `chat-citation-card-${turnId}-${idx}-${draft.citation_id || draft.target_id}`;
          const sourceLabel = draft.locator?.display
            ? `${draft.work_title || draft.work_id}, ${draft.locator.display}`
            : draft.work_title || draft.work_id || 'Library source';
          const localCiteUrl = isSafeLocalReaderPath(draft.local_citation_url)
            ? draft.local_citation_url
            : null;
          const citeLinkId = `chat-cite-link-${turnId}-${idx}`;
          const zoteroScope = normalizeZoteroScope(draft.target_scope);

          return (
            <article
              key={`${draft.citation_id}-${draft.target_id}-${idx}`}
              className="chat-citation-card"
              aria-labelledby={cardHeadingId}
            >
              {headingLevel === 3 ? (
                <h4 id={cardHeadingId} className="chat-citation-card-heading">
                  {sourceLabel}
                </h4>
              ) : (
                <h5 id={cardHeadingId} className="chat-citation-card-heading">
                  {sourceLabel}
                </h5>
              )}

              <div className="chat-pointer-badges">
                <span className="chat-research-badge">{draft.style_name}</span>
                <span
                  className={`chat-research-badge${
                    draft.ready ? ' chat-research-badge--direct' : ' chat-research-badge--inferred'
                  }`}
                >
                  {draft.ready ? 'Ready to double-check' : 'Needs verification'}
                </span>
                {draft.pointer_only && (
                  <span className="chat-research-badge chat-research-badge--local-only">
                    Local only — wording-free draft
                  </span>
                )}
              </div>

              <dl className="chat-citation-fields">
                {draft.full_note && (
                  <>
                    <dt>Full note</dt>
                    <dd>{draft.full_note}</dd>
                  </>
                )}
                {draft.short_note && (
                  <>
                    <dt>Short note</dt>
                    <dd>{draft.short_note}</dd>
                  </>
                )}
                {draft.bibliography && (
                  <>
                    <dt>Bibliography</dt>
                    <dd>{draft.bibliography}</dd>
                  </>
                )}
              </dl>

              {draft.missing_fields.length > 0 && (
                <p className="chat-citation-review-line">
                  <strong>Missing fields to verify:</strong> {draft.missing_fields.join(', ')}
                </p>
              )}
              {draft.review_fields.length > 0 && (
                <p className="chat-citation-review-line">
                  <strong>Candidate fields to double-check:</strong>{' '}
                  {draft.review_fields.join(', ')}
                </p>
              )}

              {draft.warnings.length > 0 && (
                <div className="chat-citation-warnings">
                  <p className="chat-citation-warnings-label">
                    <strong>Verification warnings ({draft.warnings.length})</strong>
                  </p>
                  <ul
                    className="chat-warning-list"
                    aria-label={`Verification warnings for ${sourceLabel}`}
                  >
                    {draft.warnings.map((warn, wIdx) => (
                      <li key={wIdx}>{warn}</li>
                    ))}
                  </ul>
                </div>
              )}

              {draft.components.length > 0 &&
                (() => {
                  const totalComponents = Math.max(
                    draft.total_component_count,
                    draft.components.length,
                  );
                  const isTruncated =
                    draft.components_truncated || totalComponents > draft.components.length;
                  return (
                    <details className="chat-citation-components">
                      <summary>
                        {isTruncated
                          ? `Component citations (${draft.components.length} of ${totalComponents} shown)`
                          : `Component citations (${draft.components.length})`}
                      </summary>
                      {isTruncated && (
                        <p className="hint">
                          Showing the first {draft.components.length} of {totalComponents} component
                          citations.{' '}
                          {localCiteUrl
                            ? 'Use Open full citation to inspect all component citations.'
                            : 'Open the full citation view to inspect all component citations.'}
                        </p>
                      )}
                      <ul className="chat-citation-component-list">
                        {draft.components.map((comp, cIdx) => (
                          <li
                            key={comp.citation_id || cIdx}
                            className="chat-citation-component-item"
                          >
                            <dl className="chat-citation-fields">
                              {comp.full_note && (
                                <>
                                  <dt>Full note</dt>
                                  <dd>{comp.full_note}</dd>
                                </>
                              )}
                              {comp.short_note && (
                                <>
                                  <dt>Short note</dt>
                                  <dd>{comp.short_note}</dd>
                                </>
                              )}
                              {comp.bibliography && (
                                <>
                                  <dt>Bibliography</dt>
                                  <dd>{comp.bibliography}</dd>
                                </>
                              )}
                            </dl>
                            {comp.missing_fields.length > 0 && (
                              <p className="chat-citation-review-line">
                                <strong>Missing fields to verify:</strong>{' '}
                                {comp.missing_fields.join(', ')}
                              </p>
                            )}
                            {comp.review_fields.length > 0 && (
                              <p className="chat-citation-review-line">
                                <strong>Candidate fields to double-check:</strong>{' '}
                                {comp.review_fields.join(', ')}
                              </p>
                            )}
                            {comp.warnings.length > 0 && (
                              <ul className="chat-warning-list">
                                {comp.warnings.map((cw, cwIdx) => (
                                  <li key={cwIdx}>{cw}</li>
                                ))}
                              </ul>
                            )}
                          </li>
                        ))}
                      </ul>
                    </details>
                  );
                })()}

              <div className="chat-citation-actions">
                {localCiteUrl && (
                  <Link
                    id={citeLinkId}
                    className="button secondary chat-compact-button"
                    to={localCiteUrl}
                    state={
                      buildReturnState(citeLinkId)
                        ? { chatReturn: buildReturnState(citeLinkId) }
                        : undefined
                    }
                    aria-label={`Open citation page: ${sourceLabel}`}
                    onClick={() => onBeforeOpenPassage(citeLinkId)}
                  >
                    Open full citation
                  </Link>
                )}
                {draft.target_id && (
                  <ChatZoteroAction
                    targetId={draft.target_id}
                    scope={zoteroScope}
                    segmentId={draft.segment_id}
                    suppliedLocator={draft.supplied_locator}
                    sourceLabel={sourceLabel}
                    announceStatus={announceStatus}
                    showAlwaysDownload
                  />
                )}
              </div>
            </article>
          );
        })}
      </div>
    </section>
  );
}

export function ChatStepCapPrompt({
  pending,
  busy,
  headingRef,
  onAction,
  buildReturnState,
  onBeforeOpenPassage,
  announceStatus,
}: {
  pending: ChatPendingContinuation;
  busy: boolean;
  headingRef: RefObject<HTMLHeadingElement | null>;
  onAction: (action: ChatContinueAction) => void;
  buildReturnState: (focusId: string) => ChatReturnSnapshot | null;
  onBeforeOpenPassage: (focusId: string) => void;
  announceStatus?: (message: string) => void;
}) {
  const headingId = `chat-step-cap-heading-${pending.id}`;
  const { decision } = pending;
  const isBudgetPause = /budget limit/i.test(decision.prompt_message);

  return (
    <section className="chat-step-cap-prompt" aria-labelledby={headingId}>
      <h2 id={headingId} ref={headingRef} tabIndex={-1}>
        {isBudgetPause
          ? 'Monthly budget limit reached — choose how to proceed'
          : 'Tool-step limit reached — choose how to proceed'}
      </h2>
      <p>{decision.prompt_message}</p>
      <p className="hint">
        Completed {decision.steps_taken} of {decision.active_ceiling} steps in this window (hard
        limit: {decision.max_total_steps} steps per question).
      </p>

      <ChatTurnToolActivity toolCalls={pending.tool_calls} />
      <ChatSuggestedSelections
        turnId={pending.id}
        suggestions={pending.suggested_selections}
        canDecide={false}
        buildReturnState={buildReturnState}
        onBeforeOpenPassage={onBeforeOpenPassage}
        announceStatus={announceStatus}
        headingLevel={3}
      />
      <ChatCitationDrafts
        turnId={pending.id}
        drafts={pending.citation_drafts}
        buildReturnState={buildReturnState}
        onBeforeOpenPassage={onBeforeOpenPassage}
        announceStatus={announceStatus}
        headingLevel={3}
      />
      <ChatTurnSources
        turnId={pending.id}
        pointers={pending.passage_pointers}
        buildReturnState={buildReturnState}
        onBeforeOpenPassage={onBeforeOpenPassage}
        announceStatus={announceStatus}
        headingLevel={3}
      />

      <div className="chat-inline-actions">
        {decision.can_continue && (
          <button type="button" disabled={busy} onClick={() => onAction('continue')}>
            Continue (up to {decision.step_limit} more steps)
          </button>
        )}
        <button
          type="button"
          className="secondary"
          disabled={busy}
          onClick={() => onAction('finish_now')}
        >
          Answer with what you have
        </button>
        <button
          type="button"
          className="secondary danger-button"
          disabled={busy}
          onClick={() => onAction('stop')}
        >
          Stop here
        </button>
      </div>
    </section>
  );
}

export function ReturnToChatBanner() {
  const location = useLocation();
  const ret = readChatReturnFromLocationState(location.state);
  if (!ret) return null;

  return (
    <nav className="chat-return-banner" aria-label="Return to chat">
      <Link
        className="button secondary chat-compact-button"
        to={ret.chatPath}
        state={{ restoreChatPosition: ret }}
      >
        <span aria-hidden="true">←</span> Return to chat: {ret.chatTitle}
      </Link>
      <span className="hint">Returns to your previous position and focus in the conversation.</span>
    </nav>
  );
}
