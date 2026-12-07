import {
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  type KeyboardEvent,
  type RefObject,
} from 'react';
import { type JsonObject } from '../api';
import { humanize, number, object, records, strings, text } from '../pages/AdminShared';
import { isEditableEventTarget, loadReadAloudPreferences, resolveSpeechVoice } from '../readAloud';

export type ProofreadReviewDecisionValue = 'accepted' | 'rejected' | 'rewrite' | 'reviewed';

export interface StudioReviewDecisionInput {
  passId: string;
  editId?: string;
  commentId?: string;
  decision: ProofreadReviewDecisionValue;
}

type ReviewQueueItem =
  | {
      kind: 'edit';
      id: string;
      editId: string;
      category: string;
      before: string;
      after: string;
      anchor: string;
      context: string;
      note: string;
      reviewDecision: '' | 'accepted' | 'rejected' | 'rewrite';
      classification: string;
      confirmed: boolean;
      needsConfirmation: boolean;
    }
  | {
      kind: 'note';
      id: string;
      commentId: string;
      noteKind: 'citation_style' | 'substantive';
      topic: string;
      anchor: string;
      comment: string;
      styleId: string;
      ruleTitle: string;
      ruleUrl: string;
      reviewed: boolean;
    };

const CATEGORY_LABELS: Record<string, string> = {
  spelling: 'Spelling',
  grammar: 'Grammar',
  punctuation: 'Punctuation',
  turabian: 'Turabian / formatting',
};

const REVIEW_DECISION_LABELS: Record<string, string> = {
  accepted: 'Accept',
  rejected: 'Reject',
  rewrite: "I'll rewrite it",
};

const CLASSIFICATION_LABELS: Record<string, string> = {
  adopted: 'Adopted in final draft',
  rejected: 'Rejected in final draft',
  rewritten: 'Rewritten in final draft',
  ambiguous: 'Ambiguous (provisional — needs confirmation)',
  pending: 'Not yet reconciled',
};

function isSafeHttpsUrl(value: string): boolean {
  if (!value.startsWith('https://')) return false;
  try {
    const parsed = new URL(value);
    return parsed.protocol === 'https:' && Boolean(parsed.hostname);
  } catch {
    return false;
  }
}

function buildReviewQueue(pass: JsonObject): ReviewQueueItem[] {
  const edits = records(pass.edits);
  const comments = records(pass.comments);
  const items: ReviewQueueItem[] = [];

  for (let idx = 0; idx < edits.length; idx += 1) {
    const edit = edits[idx];
    const editId = text(edit.edit_id, `edit_${idx + 1}`);
    const rawDec = text(edit.review_decision);
    const reviewDecision =
      rawDec === 'accepted' || rawDec === 'rejected' || rawDec === 'rewrite' ? rawDec : '';
    items.push({
      kind: 'edit',
      id: `edit:${editId}`,
      editId,
      category: text(edit.category),
      before: text(edit.before),
      after: text(edit.after),
      anchor: text(edit.anchor),
      context: text(edit.context),
      note: text(edit.note),
      reviewDecision,
      classification: text(edit.classification),
      confirmed: edit.confirmed === true,
      needsConfirmation: edit.needs_author_confirmation === true,
    });
  }

  for (let idx = 0; idx < comments.length; idx += 1) {
    const comment = comments[idx];
    const commentId = text(comment.comment_id, `comment_${idx + 1}`);
    const rawNoteKind = text(comment.note_kind);
    const noteKind = rawNoteKind === 'citation_style' ? 'citation_style' : 'substantive';
    const rawUrl = text(comment.rule_url);
    items.push({
      kind: 'note',
      id: `note:${commentId}`,
      commentId,
      noteKind,
      topic: text(comment.topic),
      anchor: text(comment.anchor),
      comment: text(comment.comment),
      styleId: text(comment.style_id),
      ruleTitle: text(comment.rule_title),
      ruleUrl: isSafeHttpsUrl(rawUrl) ? rawUrl : '',
      reviewed: comment.reviewed === true,
    });
  }

  return items;
}

function findNextUndecidedIndex(items: ReviewQueueItem[], startAfterIndex = -1): number | null {
  for (let i = startAfterIndex + 1; i < items.length; i += 1) {
    const it = items[i];
    if (it.kind === 'edit' && it.reviewDecision === '') return i;
    if (it.kind === 'note' && !it.reviewed) return i;
  }
  for (let i = 0; i <= startAfterIndex && i < items.length; i += 1) {
    const it = items[i];
    if (it.kind === 'edit' && it.reviewDecision === '') return i;
    if (it.kind === 'note' && !it.reviewed) return i;
  }
  return null;
}

function initialResumeIndex(pass: JsonObject, items: ReviewQueueItem[]): number {
  if (items.length === 0) return 0;
  const progress = object(pass.review_progress);
  const rawNext = progress.next_undecided_index;
  if (
    typeof rawNext === 'number' &&
    Number.isInteger(rawNext) &&
    rawNext >= 0 &&
    rawNext < items.length
  ) {
    return rawNext;
  }
  const found = findNextUndecidedIndex(items, -1);
  return found !== null ? found : 0;
}

function renderDiffSnippet(value: string, className: string) {
  if (value === '') {
    return (
      <code className={className} aria-label="empty string">
        (empty)
      </code>
    );
  }
  if (value.trim() === '') {
    return (
      <code className={className} aria-label={`whitespace (${value.length} characters)`}>
        {JSON.stringify(value)}
      </code>
    );
  }
  return <code className={className}>{value}</code>;
}

function formatSpokenProposal(item: ReviewQueueItem, index: number, total: number): string {
  const parts: string[] = [];
  if (item.kind === 'edit') {
    const catLabel = CATEGORY_LABELS[item.category] ?? humanize(item.category);
    parts.push(`Proposal ${index + 1} of ${total}. Mechanics edit, ${catLabel}.`);
    if (item.anchor) parts.push(`Location: ${item.anchor}.`);
    if (item.context) parts.push(`Context: ${item.context}`);
    parts.push(`Before: ${item.before || 'empty'}.`);
    parts.push(`After: ${item.after || 'empty'}.`);
    if (item.note) parts.push(`Explanation: ${item.note}`);
  } else {
    const kindLabel =
      item.noteKind === 'citation_style'
        ? 'Citation style note. Reviewable note only, not a silent rewrite.'
        : 'Substantive observation. Reviewable note only.';
    parts.push(`Item ${index + 1} of ${total}. ${kindLabel}`);
    if (item.topic) parts.push(`Topic: ${item.topic}.`);
    if (item.anchor) parts.push(`Location: ${item.anchor}.`);
    parts.push(`Note: ${item.comment}`);
  }
  return parts.join(' ');
}

export function StudioProofreadReview({
  pass,
  disabled,
  busy,
  onRecordDecision,
  onClose,
  onAnnounce,
  headingRef,
}: {
  pass: JsonObject;
  disabled: boolean;
  busy: boolean;
  onRecordDecision: (input: StudioReviewDecisionInput) => Promise<JsonObject | null>;
  onClose?: () => void;
  onAnnounce?: (status: string, error: string) => void;
  headingRef?: RefObject<HTMLHeadingElement | null>;
}) {
  const passId = text(pass.pass_id);
  const filename = text(pass.filename, 'draft');
  const provider = text(pass.provider);
  const model = text(pass.model);
  const level = text(pass.level);
  const instructionVersion = text(pass.instruction_version);
  const withheldCount = number(pass.withheld_quotation_count);
  const passWarnings = strings(pass.warnings);

  const items = buildReviewQueue(pass);
  const decidedCount = items.filter((it) =>
    it.kind === 'edit' ? it.reviewDecision !== '' : it.reviewed,
  ).length;
  const remainingCount = items.length - decidedCount;

  const [stateByPass, setStateByPass] = useState<{ passId: string; index: number }>(() => ({
    passId,
    index: initialResumeIndex(pass, items),
  }));

  const currentIndex =
    stateByPass.passId === passId
      ? Math.min(Math.max(0, stateByPass.index), Math.max(0, items.length - 1))
      : initialResumeIndex(pass, items);
  const currentItem = items[currentIndex] ?? null;

  const [speaking, setSpeaking] = useState(false);
  const [liveStatus, setLiveStatus] = useState('');
  const [liveError, setLiveError] = useState('');

  const mountedRef = useRef(false);
  const passIdRef = useRef(passId);
  passIdRef.current = passId;
  const decidingRef = useRef(false);
  const statusFrameRef = useRef<number | null>(null);
  const errorFrameRef = useRef<number | null>(null);
  const speechTokenRef = useRef(0);
  const selectableRef = useRef<HTMLDivElement | null>(null);
  const proposalHeadingRef = useRef<HTMLHeadingElement | null>(null);
  const shouldFocusHeadingRef = useRef(false);

  function cancelAnnouncementFrames() {
    if (statusFrameRef.current !== null) {
      cancelAnimationFrame(statusFrameRef.current);
      statusFrameRef.current = null;
    }
    if (errorFrameRef.current !== null) {
      cancelAnimationFrame(errorFrameRef.current);
      errorFrameRef.current = null;
    }
  }

  function announce(status: string, error = '') {
    if (onAnnounce) {
      onAnnounce(status, error);
      return;
    }
    cancelAnnouncementFrames();
    setLiveStatus('');
    setLiveError('');
    if (status) {
      statusFrameRef.current = requestAnimationFrame(() => {
        statusFrameRef.current = null;
        if (mountedRef.current) setLiveStatus(status);
      });
    }
    if (error) {
      errorFrameRef.current = requestAnimationFrame(() => {
        errorFrameRef.current = null;
        if (mountedRef.current) setLiveError(error);
      });
    }
  }

  function stopSpeech(announceStop = false) {
    speechTokenRef.current += 1;
    if (typeof window !== 'undefined' && 'speechSynthesis' in window) {
      try {
        window.speechSynthesis.cancel();
      } catch {
        // Ignore speech cancellation errors on restricted environments.
      }
    }
    if (mountedRef.current) {
      setSpeaking(false);
      if (announceStop) {
        announce('Stopped reading aloud.');
      }
    }
  }

  useEffect(() => {
    mountedRef.current = true;
    const handlePageHide = () => {
      speechTokenRef.current += 1;
      if (typeof window !== 'undefined' && 'speechSynthesis' in window) {
        try {
          window.speechSynthesis.cancel();
        } catch {
          // Ignore.
        }
      }
      if (mountedRef.current) setSpeaking(false);
    };
    window.addEventListener('pagehide', handlePageHide);
    return () => {
      mountedRef.current = false;
      window.removeEventListener('pagehide', handlePageHide);
      speechTokenRef.current += 1;
      if (typeof window !== 'undefined' && 'speechSynthesis' in window) {
        try {
          window.speechSynthesis.cancel();
        } catch {
          // Ignore.
        }
      }
      cancelAnnouncementFrames();
    };
  }, []);

  // Stop speech whenever switching passes or moving to another proposal.
  useEffect(() => {
    speechTokenRef.current += 1;
    if (typeof window !== 'undefined' && 'speechSynthesis' in window) {
      try {
        window.speechSynthesis.cancel();
      } catch {
        // Ignore speech cancellation errors on restricted environments.
      }
    }
    setSpeaking(false);
  }, [passId, currentIndex]);

  useLayoutEffect(() => {
    if (!shouldFocusHeadingRef.current) return;
    shouldFocusHeadingRef.current = false;
    proposalHeadingRef.current?.focus({ preventScroll: false });
  }, [currentIndex, passId]);

  function setIndex(nextIdx: number, announceMove = true) {
    const clamped = Math.min(Math.max(0, nextIdx), Math.max(0, items.length - 1));
    setStateByPass({ passId, index: clamped });
    shouldFocusHeadingRef.current = true;
    if (announceMove && items[clamped]) {
      const target = items[clamped];
      const kindLabel =
        target.kind === 'edit'
          ? 'mechanics edit'
          : target.noteKind === 'citation_style'
            ? 'citation style note'
            : 'substantive note';
      announce(
        `Showing item ${clamped + 1} of ${items.length} (${kindLabel}). ${decidedCount} of ${items.length} decided, ${remainingCount} remaining.`,
      );
    }
  }

  function handleSelectText() {
    const node = selectableRef.current;
    if (!node || typeof window === 'undefined' || typeof window.getSelection !== 'function') {
      announce('', 'Text selection is not available in this browser.');
      return;
    }
    const selection = window.getSelection();
    if (!selection || typeof document.createRange !== 'function') {
      announce('', 'Text selection is not available in this browser.');
      return;
    }
    try {
      const range = document.createRange();
      range.selectNodeContents(node);
      selection.removeAllRanges();
      selection.addRange(range);
      announce(
        'Selected proposal text. Press Option+Escape to hear it with macOS Speak Selection.',
      );
    } catch {
      announce(
        '',
        'Could not select proposal text automatically. Highlight the proposal text directly.',
      );
    }
  }

  function handleToggleReadAloud() {
    if (!currentItem) return;
    if (speaking) {
      stopSpeech(true);
      return;
    }
    if (
      typeof window === 'undefined' ||
      !('speechSynthesis' in window) ||
      typeof SpeechSynthesisUtterance !== 'function'
    ) {
      announce(
        '',
        'Browser read-aloud is unavailable here. Use Select text with macOS Speak Selection (Option+Escape) instead.',
      );
      return;
    }
    const synth = window.speechSynthesis;
    const { preferences } = loadReadAloudPreferences();
    const voices = typeof synth.getVoices === 'function' ? synth.getVoices() : [];
    const resolution = resolveSpeechVoice({
      voices,
      preferredVoiceURI: preferences.voiceURI,
      allowCloudVoices: false,
      isLocalOnly: true,
    });
    if (!resolution.ok) {
      announce('', resolution.message);
      return;
    }

    const token = ++speechTokenRef.current;
    const spokenText = formatSpokenProposal(currentItem, currentIndex, items.length);
    const utterance = new SpeechSynthesisUtterance(spokenText);
    utterance.voice = resolution.voice;
    utterance.rate = preferences.rate;

    utterance.onend = () => {
      if (!mountedRef.current || speechTokenRef.current !== token) return;
      setSpeaking(false);
      announce(`Finished reading item ${currentIndex + 1} of ${items.length}.`);
    };
    utterance.onerror = (ev) => {
      if (!mountedRef.current || speechTokenRef.current !== token) return;
      setSpeaking(false);
      if (ev.error === 'canceled' || ev.error === 'interrupted') return;
      announce(
        '',
        'Read-aloud stopped unexpectedly. Use Select text with Speak Selection if needed.',
      );
    };

    try {
      synth.cancel();
      if (synth.paused) {
        synth.resume();
      }
      setSpeaking(true);
      announce(
        `Reading item ${currentIndex + 1} of ${items.length} aloud with local voice ${resolution.voice.name}.`,
      );
      synth.speak(utterance);
    } catch {
      setSpeaking(false);
      announce('', 'Could not start read-aloud. Use Select text with Speak Selection instead.');
    }
  }

  async function handleDecide(decision: ProofreadReviewDecisionValue) {
    if (!currentItem || disabled || busy || decidingRef.current) return;
    decidingRef.current = true;
    const originPassId = passId;
    stopSpeech(false);
    const input: StudioReviewDecisionInput =
      currentItem.kind === 'edit'
        ? { passId, editId: currentItem.editId, decision }
        : { passId, commentId: currentItem.commentId, decision: 'reviewed' };
    try {
      const updatedPass = await onRecordDecision(input);
      if (!mountedRef.current || passIdRef.current !== originPassId || !updatedPass) return;

      const updatedItems = buildReviewQueue(updatedPass);
      const updatedDecided = updatedItems.filter((it) =>
        it.kind === 'edit' ? it.reviewDecision !== '' : it.reviewed,
      ).length;
      const updatedRemaining = updatedItems.length - updatedDecided;
      const decisionWord =
        decision === 'reviewed' ? 'Reviewed' : (REVIEW_DECISION_LABELS[decision] ?? decision);
      const nextUndecided = findNextUndecidedIndex(updatedItems, currentIndex);

      if (nextUndecided !== null) {
        setStateByPass({ passId, index: nextUndecided });
        shouldFocusHeadingRef.current = true;
        announce(
          `Marked item ${currentIndex + 1} of ${updatedItems.length} as ${decisionWord}. ` +
            `Now showing item ${nextUndecided + 1} of ${updatedItems.length} ` +
            `(${updatedDecided} of ${updatedItems.length} decided, ${updatedRemaining} remaining).`,
        );
      } else {
        setStateByPass({ passId, index: currentIndex });
        announce(
          `Marked item ${currentIndex + 1} of ${updatedItems.length} as ${decisionWord}. ` +
            `All ${updatedItems.length} items reviewed. Apply your chosen changes in your writing editor, export the final draft, and reconcile it below.`,
        );
      }
    } finally {
      decidingRef.current = false;
    }
  }

  function handleKeyDown(event: KeyboardEvent<HTMLElement>) {
    if (event.defaultPrevented || event.altKey || event.ctrlKey || event.metaKey) return;
    if (isEditableEventTarget(event.target)) return;
    if (typeof document !== 'undefined' && isEditableEventTarget(document.activeElement)) return;
    if (!currentItem) return;

    const key = event.key;
    const lower = key.toLowerCase();
    if (key === 'ArrowRight' || lower === 'n') {
      if (currentIndex < items.length - 1) {
        event.preventDefault();
        setIndex(currentIndex + 1);
      }
      return;
    }
    if (key === 'ArrowLeft' || lower === 'p') {
      if (currentIndex > 0) {
        event.preventDefault();
        setIndex(currentIndex - 1);
      }
      return;
    }
    if (lower === 's') {
      if (event.repeat) return;
      event.preventDefault();
      handleSelectText();
      return;
    }
    if (lower === 'l') {
      if (event.repeat) return;
      event.preventDefault();
      handleToggleReadAloud();
      return;
    }
    if (event.repeat || disabled || busy) return;
    if (currentItem.kind === 'edit') {
      if (lower === 'a') {
        event.preventDefault();
        void handleDecide('accepted');
      } else if (lower === 'r') {
        event.preventDefault();
        void handleDecide('rejected');
      } else if (lower === 'w') {
        event.preventDefault();
        void handleDecide('rewrite');
      }
    } else if (lower === 'm') {
      event.preventDefault();
      void handleDecide('reviewed');
    }
  }

  const nextUndecidedIdx = findNextUndecidedIndex(items, currentIndex);

  return (
    <section
      className="projects-section studio-review-section"
      aria-labelledby="studio-review-heading"
      onKeyDown={handleKeyDown}
    >
      <div className="studio-review-header">
        <div>
          <h2 id="studio-review-heading" ref={headingRef} tabIndex={-1}>
            Review proofreading proposals — Pass {passId}
          </h2>
          <p className="hint">
            Draft: <strong>{filename}</strong>
            {provider || model ? (
              <>
                {' '}
                · {provider ? `${humanize(provider)} ` : ''}
                {model ? <code>{model}</code> : null}
                {level ? ` (${humanize(level)} level)` : ''}
                {instructionVersion ? ` · ${instructionVersion}` : ''}
              </>
            ) : null}
            {withheldCount > 0 ? (
              <>
                {' '}
                · {withheldCount} Local only {withheldCount === 1 ? 'quotation' : 'quotations'}{' '}
                withheld before sending and restored locally
              </>
            ) : null}
          </p>
        </div>
        {onClose ? (
          <button type="button" className="secondary" onClick={onClose}>
            Close review
          </button>
        ) : null}
      </div>

      {/* Permanently mounted live regions when used standalone; StudioPage supplies shared LiveRegions via onAnnounce */}
      {!onAnnounce ? (
        <>
          <p className="studio-review-live" role="status" aria-live="polite" aria-atomic="true">
            {liveStatus}
          </p>
          <p
            className="studio-review-live-error"
            role="alert"
            aria-live="assertive"
            aria-atomic="true"
          >
            {liveError}
          </p>
        </>
      ) : null}

      {passWarnings.length > 0 ? (
        <aside
          className="notice policy-box studio-review-warnings"
          aria-labelledby="studio-review-warnings-heading"
        >
          <h3 id="studio-review-warnings-heading">Proofreading pass notices</h3>
          <ul className="compact-list">
            {passWarnings.map((warning, idx) => (
              <li key={`${idx}-${warning}`}>{warning}</li>
            ))}
          </ul>
        </aside>
      ) : null}

      {items.length === 0 ? (
        <p className="empty-state">
          This proofreading pass proposed no mechanics edits or reviewable notes.
        </p>
      ) : (
        <>
          <div className="studio-review-progress">
            <p className="studio-review-progress-text">
              <strong>
                Item {currentIndex + 1} of {items.length}
              </strong>{' '}
              · {decidedCount} of {items.length} decided ({remainingCount} remaining)
            </p>
            <progress
              className="studio-review-meter"
              max={items.length}
              value={decidedCount}
              aria-label={`Review progress: ${decidedCount} of ${items.length} items decided`}
            />
          </div>

          <div className="studio-review-nav" role="group" aria-label="Proposal navigation">
            <button
              type="button"
              className="secondary"
              disabled={currentIndex <= 0}
              onClick={() => setIndex(currentIndex - 1)}
            >
              Previous item
            </button>
            <button
              type="button"
              className="secondary"
              disabled={currentIndex >= items.length - 1}
              onClick={() => setIndex(currentIndex + 1)}
            >
              Next item
            </button>
            {nextUndecidedIdx !== null && nextUndecidedIdx !== currentIndex ? (
              <button
                type="button"
                className="secondary"
                onClick={() => setIndex(nextUndecidedIdx)}
              >
                Jump to next undecided ({nextUndecidedIdx + 1})
              </button>
            ) : null}
          </div>

          {currentItem ? (
            <article className="studio-review-card" aria-labelledby="studio-review-current-heading">
              <div className="studio-review-card-header">
                <h3 id="studio-review-current-heading" ref={proposalHeadingRef} tabIndex={-1}>
                  {currentItem.kind === 'edit'
                    ? `Proposal ${currentIndex + 1} of ${items.length}: ${currentItem.editId}`
                    : `Reviewable note ${currentIndex + 1} of ${items.length}: ${currentItem.commentId}`}
                </h3>
                <div className="studio-review-badges">
                  {currentItem.kind === 'edit' ? (
                    <>
                      <span className="status-badge">Mechanics edit</span>
                      <span className="status-badge">
                        {CATEGORY_LABELS[currentItem.category] ?? humanize(currentItem.category)}
                      </span>
                      <span className="status-badge studio-decision-badge">
                        {currentItem.reviewDecision
                          ? `Marked: ${REVIEW_DECISION_LABELS[currentItem.reviewDecision]}`
                          : 'Undecided'}
                      </span>
                      {currentItem.classification && currentItem.classification !== 'pending' ? (
                        <span className="status-badge">
                          {CLASSIFICATION_LABELS[currentItem.classification] ??
                            humanize(currentItem.classification)}
                        </span>
                      ) : null}
                    </>
                  ) : (
                    <>
                      <span className="status-badge">
                        {currentItem.noteKind === 'citation_style'
                          ? 'Citation style note (non-rewriting)'
                          : 'Substantive observation (non-rewriting)'}
                      </span>
                      <span className="status-badge studio-decision-badge">
                        {currentItem.reviewed ? 'Marked: Reviewed' : 'Unreviewed note'}
                      </span>
                    </>
                  )}
                </div>
              </div>

              <div
                ref={selectableRef}
                className="studio-review-selectable"
                aria-label="Selectable proposal text"
              >
                {currentItem.anchor ? (
                  <p className="studio-review-location">
                    <strong>Location:</strong> {currentItem.anchor}
                  </p>
                ) : null}

                {currentItem.kind === 'edit' ? (
                  <>
                    {currentItem.context ? (
                      <div className="studio-review-context">
                        <p className="studio-review-field-label">
                          <strong>Context</strong>
                        </p>
                        <p>{currentItem.context}</p>
                      </div>
                    ) : null}

                    <div className="studio-review-diff-grid">
                      <div className="studio-review-diff-box studio-review-diff-box--before">
                        <p className="studio-review-field-label">
                          <strong>Before (current draft)</strong>
                        </p>
                        <p className="studio-review-diff-text">
                          {renderDiffSnippet(currentItem.before, 'proofread-diff-before')}
                        </p>
                      </div>
                      <div className="studio-review-diff-box studio-review-diff-box--after">
                        <p className="studio-review-field-label">
                          <strong>After (proposed change)</strong>
                        </p>
                        <p className="studio-review-diff-text">
                          {renderDiffSnippet(currentItem.after, 'proofread-diff-after')}
                        </p>
                      </div>
                    </div>

                    {currentItem.note ? (
                      <p className="studio-review-note">
                        <strong>Explanation:</strong> {currentItem.note}
                      </p>
                    ) : null}
                  </>
                ) : (
                  <>
                    <p className="hint">
                      Reviewable note only — never a silent rewrite. Edit your working draft only if
                      you agree.
                    </p>
                    {currentItem.topic ? (
                      <p className="studio-review-location">
                        <strong>Topic:</strong> {currentItem.topic}
                      </p>
                    ) : null}
                    <p className="studio-review-note-body">{currentItem.comment}</p>
                    {currentItem.ruleUrl ? (
                      <p className="hint">
                        Official style reference:{' '}
                        <a href={currentItem.ruleUrl} target="_blank" rel="noopener noreferrer">
                          {currentItem.ruleTitle || 'View official rule guide'} (opens in new tab)
                        </a>
                      </p>
                    ) : null}
                  </>
                )}
              </div>

              <div
                className="studio-review-assist-actions"
                role="group"
                aria-label="Reading controls"
              >
                <button type="button" className="secondary" onClick={handleSelectText}>
                  Select text
                </button>
                <button
                  type="button"
                  className="secondary"
                  aria-pressed={speaking}
                  onClick={handleToggleReadAloud}
                >
                  {speaking ? 'Stop reading' : 'Read aloud'}
                </button>
              </div>

              <div
                className="studio-review-decision-actions"
                role="group"
                aria-label="Author editorial decision"
              >
                {currentItem.kind === 'edit' ? (
                  <>
                    <button
                      type="button"
                      aria-pressed={currentItem.reviewDecision === 'accepted'}
                      aria-disabled={disabled || busy}
                      onClick={() => void handleDecide('accepted')}
                    >
                      Accept
                    </button>
                    <button
                      type="button"
                      className="secondary"
                      aria-pressed={currentItem.reviewDecision === 'rejected'}
                      aria-disabled={disabled || busy}
                      onClick={() => void handleDecide('rejected')}
                    >
                      Reject
                    </button>
                    <button
                      type="button"
                      className="secondary"
                      aria-pressed={currentItem.reviewDecision === 'rewrite'}
                      aria-disabled={disabled || busy}
                      onClick={() => void handleDecide('rewrite')}
                    >
                      I’ll rewrite it
                    </button>
                  </>
                ) : (
                  <button
                    type="button"
                    aria-pressed={currentItem.reviewed}
                    aria-disabled={disabled || busy}
                    onClick={() => void handleDecide('reviewed')}
                  >
                    {currentItem.reviewed ? 'Marked as reviewed' : 'Mark note reviewed'}
                  </button>
                )}
              </div>

              <p className="hint studio-review-shortcuts">
                Keyboard shortcuts (when focus is inside this review card, outside text inputs):{' '}
                {currentItem.kind === 'edit'
                  ? 'A to Accept, R to Reject, W for I’ll rewrite it, '
                  : 'M to Mark note reviewed, '}
                S to Select text (for Speak Selection Option+Escape), L for Read aloud, P/N or
                Left/Right arrows for Previous/Next.
              </p>
            </article>
          ) : null}
        </>
      )}
    </section>
  );
}
