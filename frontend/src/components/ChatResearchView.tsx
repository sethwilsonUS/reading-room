import { Fragment, type ReactNode, type RefObject } from 'react';
import { Link, useLocation } from 'react-router-dom';
import type {
  ChatContinueAction,
  ChatPassagePointer,
  ChatPendingContinuation,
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
  return toolName;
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
}: {
  turnId: string;
  pointers: ChatPassagePointer[] | undefined;
  buildReturnState: (focusId: string) => ChatReturnSnapshot | null;
  onBeforeOpenPassage: (focusId: string) => void;
}) {
  if (!pointers || pointers.length === 0) return null;

  return (
    <section
      className="chat-turn-sources"
      aria-label={`Sources and passage pointers (${pointers.length})`}
    >
      <h4 className="chat-turn-sources-heading">
        Sources and passage pointers ({pointers.length})
      </h4>
      <ul className="chat-pointer-list">
        {pointers.map((ptr) => {
          const linkId = `chat-ptr-${turnId}-${ptr.handle}`;
          const citationLabel = formatPointerCitationLabel(ptr);
          const localUrl = isSafeLocalReaderPath(ptr.read_url) ? ptr.read_url : null;
          const safeBookshareUrl = safeBookshareReaderHref(ptr.bookshare_reader_url);
          const retSnap = localUrl ? buildReturnState(linkId) : null;
          const openLabel = ptr.target_kind === 'work' ? 'Open book' : 'Open passage';
          const openAria = `${openLabel}: ${citationLabel}`;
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

export function ChatStepCapPrompt({
  pending,
  busy,
  headingRef,
  onAction,
  buildReturnState,
  onBeforeOpenPassage,
}: {
  pending: ChatPendingContinuation;
  busy: boolean;
  headingRef: RefObject<HTMLHeadingElement | null>;
  onAction: (action: ChatContinueAction) => void;
  buildReturnState: (focusId: string) => ChatReturnSnapshot | null;
  onBeforeOpenPassage: (focusId: string) => void;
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
      <ChatTurnSources
        turnId={pending.id}
        pointers={pending.passage_pointers}
        buildReturnState={buildReturnState}
        onBeforeOpenPassage={onBeforeOpenPassage}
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
