import {
  useCallback,
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
  type FormEvent,
  type KeyboardEvent,
} from 'react';
import { Link, useLocation, useNavigate, useNavigationType, useParams } from 'react-router-dom';
import type { AssistantBudgetMeterData } from '../api';
import {
  ChatApiError,
  apiCancelChatRequest,
  apiConfirmPrivateChatSuggestion,
  apiCreatePrivateChat,
  apiDeletePrivateChat,
  apiDismissPrivateChatSuggestion,
  apiGetChatWorkspace,
  apiGetPrivateChat,
  apiLinkPrivateChatToProject,
  apiRenamePrivateChat,
  apiSetPrivateChatLevel,
  apiStartProjectFromPrivateChat,
  apiStreamChatMessage,
  apiStreamContinueChat,
  mergeSuggestionDecisionIntoPrivateChat,
  type ChatContinueAction,
  type ChatLevelOptionKind,
  type ChatOutgoingPrompt,
  type ChatSelectionSuggestion,
  type ChatStreamEvent,
  type ChatWorkspaceData,
  type OutgoingDecision,
  type PrivateChatDetail,
  type PrivateChatSummary,
  type PrivateChatTurn,
} from '../chatApi';
import { useChatPreferences } from '../chatPreferences';
import { useChatReadAloud } from '../chatReadAloud';
import {
  consumeChatPositionForPath,
  saveChatReturnPosition,
  type ChatReturnSnapshot,
} from '../chatReturn';
import { matchChatShortcut } from '../chatShortcuts';
import { AssistantBudgetMeter } from '../components/AssistantBudgetMeter';
import {
  ChatCitationDrafts,
  ChatStepCapPrompt,
  ChatSuggestedSelections,
  ChatTurnSources,
  ChatTurnToolActivity,
  readableReplyTextForSpeech,
  renderChatReplyParagraphs,
} from '../components/ChatResearchView';
import {
  LinkChatToProjectDialog,
  StartProjectFromChatDialog,
  type StartProjectFromChatSubmitPayload,
} from '../components/ChatLinkDialogs';
import { prefersReducedMotion } from '../readAloud';

function generateChatRequestId(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return `chat_req_${crypto.randomUUID().replace(/-/g, '').slice(0, 20)}`;
  }
  return `chat_req_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 10)}`;
}

function formatTurnTime(iso: string): string {
  const parsed = new Date(iso);
  if (Number.isNaN(parsed.getTime())) return iso;
  const nowDate = new Date();
  const sameDay =
    parsed.getFullYear() === nowDate.getFullYear() &&
    parsed.getMonth() === nowDate.getMonth() &&
    parsed.getDate() === nowDate.getDate();
  if (sameDay) {
    return parsed.toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit' });
  }
  return parsed.toLocaleString(undefined, {
    month: 'short',
    day: 'numeric',
    hour: 'numeric',
    minute: '2-digit',
  });
}

function formatTurnHeading(turn: PrivateChatTurn): string {
  const when = formatTurnTime(turn.created_at);
  if (turn.role === 'user') {
    return `You, ${when}`;
  }
  return `Assistant, ${turn.level_label}, ${when}`;
}

function formatProviderName(providerId: string): string {
  if (providerId === 'openai') return 'OpenAI';
  if (providerId === 'claude') return 'Anthropic Claude';
  if (providerId === 'gemini') return 'Google Gemini';
  return providerId;
}

function formatCostBasisNote(turn: PrivateChatTurn): string {
  if (turn.cost_basis === 'estimated_hold') {
    return 'Cost recorded as conservative custom-model hold estimate';
  }
  if (
    turn.cost_basis === 'uncertain_timeout' ||
    turn.cost_basis === 'uncertain_network' ||
    turn.cost_basis === 'uncertain_response' ||
    turn.cost_basis === 'uncertain_incomplete_usage' ||
    turn.cost_basis === 'uncertain_error'
  ) {
    return 'Conservative reservation retained (final provider usage unavailable)';
  }
  return '';
}

function formatOutgoingTurnNote(turn: PrivateChatTurn): string {
  const og = turn.outgoing_check;
  if (!og) return '';
  const withheld = typeof og.withheld_count === 'number' ? og.withheld_count : 0;
  const removed = typeof og.removed_count === 'number' ? og.removed_count : 0;
  const restored = typeof og.restored_withheld_count === 'number' ? og.restored_withheld_count : 0;
  const parts: string[] = [];
  if (withheld > 0) {
    parts.push(
      `Outgoing check: ${withheld} ${withheld === 1 ? 'quotation' : 'quotations'} withheld and kept on this computer.`,
    );
  }
  if (removed > 0) {
    parts.push(
      `Outgoing check: ${removed} matched ${removed === 1 ? 'passage' : 'passages'} removed before sending.`,
    );
  }
  if (restored > 0) {
    parts.push(
      `${restored} withheld ${restored === 1 ? 'quotation' : 'quotations'} restored locally for reading.`,
    );
  }
  return parts.join(' ');
}

function renderSelectableParagraphs(text: string) {
  const normalized = text.replace(/\r\n/g, '\n');
  const blocks = normalized.split(/\n{2,}/);
  return blocks.map((block, blockIdx) => {
    const lines = block.split('\n');
    return (
      <p key={blockIdx}>
        {lines.map((line, lineIdx) => (
          <span key={lineIdx}>
            {lineIdx > 0 && <br />}
            {line}
          </span>
        ))}
      </p>
    );
  });
}

function scrollElementCalmly(el: HTMLElement | null): void {
  if (!el || typeof el.scrollIntoView !== 'function') return;
  el.scrollIntoView({
    behavior: prefersReducedMotion() ? 'auto' : 'smooth',
    block: 'nearest',
  });
}

function mergeChatIntoList(
  list: PrivateChatSummary[],
  updated: PrivateChatDetail,
): PrivateChatSummary[] {
  const summary: PrivateChatSummary = {
    id: updated.id,
    home_kind: 'private',
    title: updated.title,
    title_custom: updated.title_custom,
    level: updated.level,
    level_label: updated.level_label,
    turn_count: updated.turns.length,
    belongs_to_work_record: false,
    deletable: true,
    created_at: updated.created_at,
    updated_at: updated.updated_at,
  };
  const filtered = list.filter((item) => item.id !== updated.id);
  return [summary, ...filtered].sort((a, b) => b.updated_at.localeCompare(a.updated_at));
}

function mergeSuggestionChatIntoList(
  list: PrivateChatSummary[],
  updated: PrivateChatDetail,
): PrivateChatSummary[] {
  const existing = list.find((item) => item.id === updated.id);
  if (!existing) return mergeChatIntoList(list, updated);
  const nextSummary: PrivateChatSummary = {
    ...existing,
    updated_at: updated.updated_at > existing.updated_at ? updated.updated_at : existing.updated_at,
  };
  const filtered = list.filter((item) => item.id !== updated.id);
  return [nextSummary, ...filtered].sort((a, b) => b.updated_at.localeCompare(a.updated_at));
}

function chatLabelDisambiguator(chat: PrivateChatSummary, allChats: PrivateChatSummary[]): string {
  const duplicateCount = allChats.filter((item) => item.title === chat.title).length;
  if (duplicateCount <= 1) return chat.title;
  return `${chat.title} (${chat.id.slice(-6)})`;
}

interface ModelSuggestion {
  level: ChatLevelOptionKind;
  modelId: string;
  label: string;
}

export function ChatPage() {
  const { chatId: routeChatId } = useParams<{ chatId?: string }>();
  const navigate = useNavigate();
  const location = useLocation();
  const navigationType = useNavigationType();
  const {
    layout,
    replyDelivery,
    saved: prefsSaved,
    setLayout,
    setReplyDelivery,
  } = useChatPreferences();

  const [workspace, setWorkspace] = useState<ChatWorkspaceData | null>(null);
  const [activeChat, setActiveChat] = useState<PrivateChatDetail | null>(null);
  const [draftLevel, setDraftLevel] = useState<ChatLevelOptionKind>('everyday');
  const [loadingWorkspace, setLoadingWorkspace] = useState(true);
  const [loadingChat, setLoadingChat] = useState(false);

  const [draftMessage, setDraftMessage] = useState('');
  const [isSending, setIsSending] = useState(false);
  const [progressText, setProgressText] = useState('');
  const [liveToolSteps, setLiveToolSteps] = useState<
    Array<{ stepNumber: number; message: string; summary?: string; status?: string }>
  >([]);
  const [streamingPreview, setStreamingPreview] = useState('');

  const [outgoingPrompt, setOutgoingPrompt] = useState<{
    message: string;
    requestId: string;
    prompt: ChatOutgoingPrompt;
  } | null>(null);

  const [modelSuggestion, setModelSuggestion] = useState<ModelSuggestion | null>(null);
  const [budgetPanelOpen, setBudgetPanelOpen] = useState(false);
  const [chatListOpen, setChatListOpen] = useState(true);

  const [renamingChatId, setRenamingChatId] = useState<string | null>(null);
  const [renameInput, setRenameInput] = useState('');
  const [deletingChatId, setDeletingChatId] = useState<string | null>(null);
  const [mutatingChat, setMutatingChat] = useState(false);
  const [pendingSuggestionIds, setPendingSuggestionIds] = useState<Set<string>>(() => new Set());
  const [meterBusy, setMeterBusy] = useState(false);
  const [budgetStateEpoch, setBudgetStateEpoch] = useState(0);

  const [statusAnnouncement, setStatusAnnouncement] = useState('');
  const [errorMessage, setErrorMessage] = useState('');
  const [startProjectDialogOpen, setStartProjectDialogOpen] = useState(false);
  const [linkProjectDialogOpen, setLinkProjectDialogOpen] = useState(false);
  const [dialogTargetChat, setDialogTargetChat] = useState<{
    id: string;
    title: string;
    turnCount: number;
  } | null>(null);
  const [dialogBusy, setDialogBusy] = useState(false);
  const [dialogError, setDialogError] = useState('');

  const mountedRef = useRef(false);
  const workspaceLoadedRef = useRef(false);
  const statusTimerRef = useRef<number | null>(null);
  const focusTimerRef = useRef<number | null>(null);
  const loadAbortRef = useRef<AbortController | null>(null);
  const sendAbortRef = useRef<AbortController | null>(null);
  const suggestionPendingRef = useRef<Set<string>>(new Set());
  const activeSendRef = useRef<{ chatId: string; requestId: string } | null>(null);
  const loadSeqRef = useRef(0);
  const sendSeqRef = useRef(0);
  const sendingGuardRef = useRef(false);
  const routeEpochRef = useRef(0);
  const currentRouteChatIdRef = useRef<string | undefined>(routeChatId);
  currentRouteChatIdRef.current = routeChatId;
  const activeChatIdRef = useRef<string | null>(activeChat?.id ?? null);
  activeChatIdRef.current = activeChat?.id ?? null;
  const skipNextRouteLoadChatIdRef = useRef<string | null>(null);
  const retryRequestRef = useRef<{
    signature: string;
    requestId: string;
    outgoingDecision?: OutgoingDecision;
  } | null>(null);
  const activeTurnNavIndexRef = useRef<number>(-1);

  const composerRef = useRef<HTMLTextAreaElement | null>(null);
  const newChatButtonRef = useRef<HTMLButtonElement | null>(null);
  const startProjectTriggerRef = useRef<HTMLButtonElement | null>(null);
  const linkProjectTriggerRef = useRef<HTMLButtonElement | null>(null);
  const outgoingHeadingRef = useRef<HTMLHeadingElement | null>(null);
  const stepCapHeadingRef = useRef<HTMLHeadingElement | null>(null);
  const restoredLocationKeyRef = useRef<string | null>(null);
  const turnHeadingRefs = useRef<Map<string, HTMLHeadingElement>>(new Map());
  const replyBodyRefs = useRef<Map<string, HTMLDivElement>>(new Map());
  const deleteTriggerRefs = useRef<Map<string, HTMLButtonElement>>(new Map());
  const renameInputRef = useRef<HTMLInputElement | null>(null);

  const messageInputId = useId();
  const levelSelectId = useId();
  const layoutSelectId = useId();
  const deliverySelectId = useId();

  const announceStatus = useCallback((message: string) => {
    if (statusTimerRef.current !== null) {
      window.clearTimeout(statusTimerRef.current);
      statusTimerRef.current = null;
    }
    setStatusAnnouncement('');
    if (!message) return;
    statusTimerRef.current = window.setTimeout(() => {
      statusTimerRef.current = null;
      if (mountedRef.current) setStatusAnnouncement(message);
    }, 20);
  }, []);

  const handleConfirmSuggestion = useCallback(
    async (sugg: ChatSelectionSuggestion) => {
      const targetChatId = activeChatIdRef.current ?? sugg.chat_id;
      if (!targetChatId || suggestionPendingRef.current.has(sugg.id)) return;
      const isStillViewingTarget = () =>
        mountedRef.current &&
        (currentRouteChatIdRef.current === targetChatId ||
          (!currentRouteChatIdRef.current && activeChatIdRef.current === targetChatId));
      suggestionPendingRef.current.add(sugg.id);
      setPendingSuggestionIds(new Set(suggestionPendingRef.current));
      setErrorMessage('');
      announceStatus(`Saving suggested selection from ${sugg.work_title || sugg.work_id}…`);
      try {
        const result = await apiConfirmPrivateChatSuggestion(targetChatId, sugg.id);
        if (!mountedRef.current) return;
        setWorkspace((prev) =>
          prev
            ? {
                ...prev,
                chats: mergeSuggestionChatIntoList(prev.chats, result.chat),
                active_chat:
                  prev.active_chat && prev.active_chat.id === targetChatId
                    ? mergeSuggestionDecisionIntoPrivateChat(
                        prev.active_chat,
                        result.suggestion,
                        result.chat,
                      )
                    : prev.active_chat,
              }
            : prev,
        );
        if (isStillViewingTarget()) {
          setActiveChat((prev) =>
            prev && prev.id === targetChatId
              ? mergeSuggestionDecisionIntoPrivateChat(prev, result.suggestion, result.chat)
              : prev,
          );
          announceStatus(
            result.message ||
              'Saved Selection as yours (suggested by the assistant, accepted by the author).',
          );
        }
      } catch (err) {
        if (!isStillViewingTarget()) return;
        const msg = err instanceof Error ? err.message : String(err);
        setErrorMessage(msg);
        announceStatus(msg);
      } finally {
        suggestionPendingRef.current.delete(sugg.id);
        if (mountedRef.current) {
          setPendingSuggestionIds(new Set(suggestionPendingRef.current));
        }
      }
    },
    [announceStatus],
  );

  const handleDismissSuggestion = useCallback(
    async (sugg: ChatSelectionSuggestion) => {
      const targetChatId = activeChatIdRef.current ?? sugg.chat_id;
      if (!targetChatId || suggestionPendingRef.current.has(sugg.id)) return;
      const isStillViewingTarget = () =>
        mountedRef.current &&
        (currentRouteChatIdRef.current === targetChatId ||
          (!currentRouteChatIdRef.current && activeChatIdRef.current === targetChatId));
      suggestionPendingRef.current.add(sugg.id);
      setPendingSuggestionIds(new Set(suggestionPendingRef.current));
      setErrorMessage('');
      announceStatus(`Dismissing suggested selection from ${sugg.work_title || sugg.work_id}…`);
      try {
        const result = await apiDismissPrivateChatSuggestion(targetChatId, sugg.id);
        if (!mountedRef.current) return;
        setWorkspace((prev) =>
          prev
            ? {
                ...prev,
                chats: mergeSuggestionChatIntoList(prev.chats, result.chat),
                active_chat:
                  prev.active_chat && prev.active_chat.id === targetChatId
                    ? mergeSuggestionDecisionIntoPrivateChat(
                        prev.active_chat,
                        result.suggestion,
                        result.chat,
                      )
                    : prev.active_chat,
              }
            : prev,
        );
        if (isStillViewingTarget()) {
          setActiveChat((prev) =>
            prev && prev.id === targetChatId
              ? mergeSuggestionDecisionIntoPrivateChat(prev, result.suggestion, result.chat)
              : prev,
          );
          announceStatus(result.message || 'Dismissed suggested selection.');
        }
      } catch (err) {
        if (!isStillViewingTarget()) return;
        const msg = err instanceof Error ? err.message : String(err);
        setErrorMessage(msg);
        announceStatus(msg);
      } finally {
        suggestionPendingRef.current.delete(sugg.id);
        if (mountedRef.current) {
          setPendingSuggestionIds(new Set(suggestionPendingRef.current));
        }
      }
    },
    [announceStatus],
  );

  const readAloud = useChatReadAloud(announceStatus);
  const readAloudStopRef = useRef(readAloud.stopReading);
  readAloudStopRef.current = readAloud.stopReading;
  const readAloudActiveTurnRef = useRef(readAloud.activeTurnId);
  readAloudActiveTurnRef.current = readAloud.activeTurnId;

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      loadAbortRef.current?.abort();
      sendAbortRef.current?.abort();
      if (activeSendRef.current) {
        const { chatId, requestId } = activeSendRef.current;
        activeSendRef.current = null;
        void apiCancelChatRequest(chatId, requestId).catch(() => {});
      }
      if (statusTimerRef.current !== null) window.clearTimeout(statusTimerRef.current);
      if (focusTimerRef.current !== null) window.clearTimeout(focusTimerRef.current);
    };
  }, []);

  useEffect(() => {
    const title = activeChat ? `${activeChat.title} · Private chat` : 'Private chat';
    document.title = `${title} · The Reading Room`;
  }, [activeChat]);

  const scheduleFocus = useCallback((fn: () => void) => {
    if (focusTimerRef.current !== null) window.clearTimeout(focusTimerRef.current);
    focusTimerRef.current = window.setTimeout(() => {
      focusTimerRef.current = null;
      if (mountedRef.current) fn();
    }, 10);
  }, []);

  const loadWorkspaceAndChat = useCallback(async (targetChatId: string | undefined) => {
    const seq = ++loadSeqRef.current;
    loadAbortRef.current?.abort();
    const controller = new AbortController();
    loadAbortRef.current = controller;

    setLoadingWorkspace(!workspaceLoadedRef.current);
    setErrorMessage('');
    setOutgoingPrompt(null);
    setModelSuggestion(null);
    setRenamingChatId(null);
    setDeletingChatId(null);
    readAloudStopRef.current(false);

    try {
      const ws = await apiGetChatWorkspace(controller.signal);
      if (!mountedRef.current || loadSeqRef.current !== seq) return;
      workspaceLoadedRef.current = true;
      setWorkspace(ws);
      setDraftLevel(ws.assistant.default_level);
      if (ws.budget.at_limit || ws.budget.threshold_level === 'warning_80') {
        setBudgetPanelOpen(true);
      }

      const resolvedId = targetChatId ?? ws.chats[0]?.id;
      if (resolvedId) {
        setLoadingChat(true);
        try {
          const detail = await apiGetPrivateChat(resolvedId, controller.signal);
          if (!mountedRef.current || loadSeqRef.current !== seq) return;
          setActiveChat(detail);
          activeTurnNavIndexRef.current = detail.turns.length - 1;
        } catch (err) {
          if (!mountedRef.current || loadSeqRef.current !== seq) return;
          if (err instanceof DOMException && err.name === 'AbortError') return;
          setActiveChat(null);
          setErrorMessage(err instanceof Error ? err.message : String(err));
        } finally {
          if (mountedRef.current && loadSeqRef.current === seq) {
            setLoadingChat(false);
          }
        }
      } else {
        setActiveChat(null);
        activeTurnNavIndexRef.current = -1;
      }
    } catch (err) {
      if (!mountedRef.current || loadSeqRef.current !== seq) return;
      if (err instanceof DOMException && err.name === 'AbortError') return;
      setErrorMessage(err instanceof Error ? err.message : String(err));
    } finally {
      if (mountedRef.current && loadSeqRef.current === seq) {
        setLoadingWorkspace(false);
      }
    }
  }, []);

  useEffect(() => {
    if (routeChatId && skipNextRouteLoadChatIdRef.current === routeChatId) {
      skipNextRouteLoadChatIdRef.current = null;
      return;
    }
    routeEpochRef.current += 1;
    retryRequestRef.current = null;
    // Cancel any in-flight generation cleanly if user navigates to another chat.
    if (activeSendRef.current && activeSendRef.current.chatId !== routeChatId) {
      const { chatId, requestId } = activeSendRef.current;
      activeSendRef.current = null;
      sendingGuardRef.current = false;
      sendSeqRef.current += 1;
      sendAbortRef.current?.abort();
      setIsSending(false);
      setProgressText('');
      setStreamingPreview('');
      void apiCancelChatRequest(chatId, requestId).catch(() => {});
    }
    void loadWorkspaceAndChat(routeChatId);
  }, [routeChatId, loadWorkspaceAndChat]);

  const isRouteChatReady =
    !loadingWorkspace && !loadingChat && (!routeChatId || activeChat?.id === routeChatId);
  const currentLevel: ChatLevelOptionKind = activeChat?.level ?? draftLevel;
  const turns = useMemo(() => activeChat?.turns ?? [], [activeChat]);
  const pendingContinuation = activeChat?.pending_continuation ?? null;
  const currentChatPath = activeChat ? `/chat/${encodeURIComponent(activeChat.id)}` : '/chat';

  const buildReturnState = useCallback(
    (turnId: string) =>
      (focusId: string): ChatReturnSnapshot | null => ({
        chatPath: currentChatPath,
        chatTitle: activeChat?.title || 'Private chat',
        scrollY: typeof window !== 'undefined' ? window.scrollY : 0,
        focusId,
        turnId,
        savedAt: Date.now(),
      }),
    [currentChatPath, activeChat?.title],
  );

  const handleBeforeOpenPassage = useCallback(
    (turnId: string) => (focusId: string) => {
      saveChatReturnPosition({
        chatPath: currentChatPath,
        chatTitle: activeChat?.title || 'Private chat',
        scrollY: typeof window !== 'undefined' ? window.scrollY : 0,
        focusId,
        turnId,
      });
    },
    [currentChatPath, activeChat?.title],
  );

  useEffect(() => {
    if (!isRouteChatReady || !activeChat) return;
    if (restoredLocationKeyRef.current === location.key) return;
    const snap = consumeChatPositionForPath(currentChatPath, location.state, navigationType);
    if (!snap) return;
    restoredLocationKeyRef.current = location.key;
    scheduleFocus(() => {
      window.scrollTo(0, snap.scrollY);
      const focusEl =
        (snap.focusId ? document.getElementById(snap.focusId) : null) ??
        (snap.turnId ? (turnHeadingRefs.current.get(snap.turnId) ?? null) : null);
      if (focusEl && typeof focusEl.focus === 'function') {
        focusEl.focus({ preventScroll: true });
      }
      announceStatus('Returned to your previous position in chat.');
    });
  }, [
    isRouteChatReady,
    activeChat,
    currentChatPath,
    location.key,
    location.state,
    navigationType,
    scheduleFocus,
    announceStatus,
  ]);

  const handleStop = useCallback(async () => {
    if (readAloudActiveTurnRef.current !== null) {
      readAloudStopRef.current(true);
      if (!activeSendRef.current) return;
    }
    const active = activeSendRef.current;
    if (!active) return;
    setProgressText('Stopping reply…');
    announceStatus('Stopping reply…');
    try {
      await apiCancelChatRequest(active.chatId, active.requestId);
    } catch {
      /* Also abort the client request if the cancel endpoint could not be reached. */
    }
    // In all-at-once mode or if stream hasn't closed promptly, aborting also triggers server cleanup.
    if (replyDelivery === 'all-at-once') {
      // Wait briefly for server's honest cancellation payload; fallback abort if slow.
      window.setTimeout(() => {
        if (activeSendRef.current?.requestId === active.requestId) {
          sendAbortRef.current?.abort();
        }
      }, 600);
    }
  }, [announceStatus, replyDelivery]);

  const focusTurnByIndex = useCallback(
    (index: number) => {
      if (turns.length === 0) {
        announceStatus('No turns in this chat yet.');
        return;
      }
      const clamped = Math.max(0, Math.min(turns.length - 1, index));
      activeTurnNavIndexRef.current = clamped;
      const targetTurn = turns[clamped];
      const headingEl = turnHeadingRefs.current.get(targetTurn.id);
      if (headingEl) {
        headingEl.focus();
        scrollElementCalmly(headingEl);
      }
    },
    [turns, announceStatus],
  );

  const focusLatestReply = useCallback(() => {
    for (let i = turns.length - 1; i >= 0; i -= 1) {
      if (turns[i].role === 'assistant') {
        activeTurnNavIndexRef.current = i;
        const headingEl = turnHeadingRefs.current.get(turns[i].id);
        if (headingEl) {
          headingEl.focus();
          scrollElementCalmly(headingEl);
        }
        announceStatus(`Jumped to latest reply: ${formatTurnHeading(turns[i])}.`);
        return;
      }
    }
    announceStatus('No assistant replies in this chat yet.');
  }, [turns, announceStatus]);

  const focusAdjacentTurn = useCallback(
    (direction: -1 | 1) => {
      if (turns.length === 0) {
        announceStatus('No turns in this chat yet.');
        return;
      }
      // Determine current focused turn index if focus is currently inside a turn.
      const activeEl = document.activeElement;
      let currentIdx = activeTurnNavIndexRef.current;
      if (activeEl instanceof HTMLElement) {
        const turnSection = activeEl.closest('[data-turn-index]');
        if (turnSection instanceof HTMLElement && turnSection.dataset.turnIndex) {
          const parsed = Number(turnSection.dataset.turnIndex);
          if (Number.isInteger(parsed)) currentIdx = parsed;
        }
      }
      if (currentIdx < 0 || currentIdx >= turns.length) {
        focusTurnByIndex(direction < 0 ? turns.length - 1 : 0);
        return;
      }
      const nextIdx = currentIdx + direction;
      if (nextIdx < 0) {
        announceStatus('Already at the first turn.');
        focusTurnByIndex(0);
        return;
      }
      if (nextIdx >= turns.length) {
        announceStatus('Already at the latest turn.');
        focusTurnByIndex(turns.length - 1);
        return;
      }
      focusTurnByIndex(nextIdx);
    },
    [turns, focusTurnByIndex, announceStatus],
  );

  const focusComposer = useCallback(() => {
    const el = composerRef.current;
    if (el) {
      el.focus();
      scrollElementCalmly(el);
      announceStatus('Focused message box.');
    }
  }, [announceStatus]);

  useEffect(() => {
    const onKeyDown = (event: globalThis.KeyboardEvent) => {
      const action = matchChatShortcut(event, {
        isBusy: isSending || readAloudActiveTurnRef.current !== null,
      });
      if (!action) return;
      event.preventDefault();
      if (action === 'latest-reply') {
        focusLatestReply();
      } else if (action === 'prev-turn') {
        focusAdjacentTurn(-1);
      } else if (action === 'next-turn') {
        focusAdjacentTurn(1);
      } else if (action === 'focus-composer') {
        focusComposer();
      } else if (action === 'stop') {
        void handleStop();
      }
    };
    const guardedOnKeyDown = (event: globalThis.KeyboardEvent) => {
      if (startProjectDialogOpen || linkProjectDialogOpen) return;
      onKeyDown(event);
    };
    window.addEventListener('keydown', guardedOnKeyDown);
    return () => window.removeEventListener('keydown', guardedOnKeyDown);
  }, [
    isSending,
    focusLatestReply,
    focusAdjacentTurn,
    focusComposer,
    handleStop,
    startProjectDialogOpen,
    linkProjectDialogOpen,
  ]);

  async function handleStartProjectSubmit(payload: StartProjectFromChatSubmitPayload) {
    const target = dialogTargetChat;
    if (!target || dialogBusy) return;
    setDialogBusy(true);
    setDialogError('');
    try {
      const result = await apiStartProjectFromPrivateChat(target.id, {
        title: payload.title,
        course_id: payload.course_id ?? null,
        description: payload.description,
        work_record_enabled: payload.work_record_enabled,
      });
      if (!mountedRef.current) return;
      setStartProjectDialogOpen(false);
      setDialogTargetChat(null);
      void navigate(
        `/projects/${encodeURIComponent(result.project_id)}/chat/${encodeURIComponent(result.chat.id)}`,
        { state: { linkAnnouncement: result.message } },
      );
    } catch (err) {
      if (!mountedRef.current) return;
      setDialogError(err instanceof Error ? err.message : String(err));
    } finally {
      if (mountedRef.current) setDialogBusy(false);
    }
  }

  async function handleLinkToProjectSubmit(projectId: string) {
    const target = dialogTargetChat;
    if (!target || dialogBusy) return;
    setDialogBusy(true);
    setDialogError('');
    try {
      const result = await apiLinkPrivateChatToProject(target.id, {
        project_id: projectId,
      });
      if (!mountedRef.current) return;
      setLinkProjectDialogOpen(false);
      setDialogTargetChat(null);
      void navigate(
        `/projects/${encodeURIComponent(result.project_id)}/chat/${encodeURIComponent(result.chat.id)}`,
        { state: { linkAnnouncement: result.message } },
      );
    } catch (err) {
      if (!mountedRef.current) return;
      setDialogError(err instanceof Error ? err.message : String(err));
    } finally {
      if (mountedRef.current) setDialogBusy(false);
    }
  }

  function handleSelectReply(turn: PrivateChatTurn) {
    const bodyEl = replyBodyRefs.current.get(turn.id);
    if (!bodyEl) return;
    try {
      const selection = window.getSelection();
      if (!selection) {
        announceStatus('Text selection is not supported in this browser.');
        return;
      }
      const range = document.createRange();
      range.selectNodeContents(bodyEl);
      selection.removeAllRanges();
      selection.addRange(range);
      announceStatus('Reply selected. Press Option+Escape to speak selection.');
    } catch {
      announceStatus('Could not select the reply automatically. You can select the text directly.');
    }
  }

  async function handleNewPrivateChat() {
    if (mutatingChat || isSending || sendingGuardRef.current) return;
    setMutatingChat(true);
    setErrorMessage('');
    setOutgoingPrompt(null);
    setModelSuggestion(null);
    retryRequestRef.current = null;
    try {
      const created = await apiCreatePrivateChat({ level: draftLevel });
      if (!mountedRef.current) return;
      skipNextRouteLoadChatIdRef.current = created.id;
      setActiveChat(created);
      setWorkspace((prev) =>
        prev ? { ...prev, chats: mergeChatIntoList(prev.chats, created) } : prev,
      );
      void navigate(`/chat/${encodeURIComponent(created.id)}`, { replace: false });
      announceStatus('Started a new private chat.');
      scheduleFocus(() => composerRef.current?.focus());
    } catch (err) {
      if (!mountedRef.current) return;
      setErrorMessage(err instanceof Error ? err.message : String(err));
    } finally {
      if (mountedRef.current) setMutatingChat(false);
    }
  }

  async function handleLevelChange(nextLevel: ChatLevelOptionKind) {
    if (isSending || sendingGuardRef.current || mutatingChat || !isRouteChatReady) return;
    setErrorMessage('');
    setModelSuggestion(null);
    retryRequestRef.current = null;
    const carefulNote = workspace?.assistant.careful_cost_note;
    const levelDesc =
      nextLevel === 'careful' && carefulNote
        ? `Careful (${carefulNote})`
        : nextLevel === 'careful'
          ? 'Careful'
          : nextLevel === 'custom'
            ? 'Custom model'
            : 'Everyday';
    if (!activeChat) {
      setDraftLevel(nextLevel);
      announceStatus(`Level set to ${levelDesc}.`);
      return;
    }
    const targetChatId = activeChat.id;
    const reqRouteEpoch = routeEpochRef.current;
    setMutatingChat(true);
    try {
      const updated = await apiSetPrivateChatLevel(targetChatId, nextLevel);
      if (!mountedRef.current) return;
      setWorkspace((prev) =>
        prev ? { ...prev, chats: mergeChatIntoList(prev.chats, updated) } : prev,
      );
      if (
        routeEpochRef.current === reqRouteEpoch &&
        (!currentRouteChatIdRef.current || currentRouteChatIdRef.current === targetChatId)
      ) {
        setActiveChat(updated);
        announceStatus(`Switched this chat to ${levelDesc}.`);
      }
    } catch (err) {
      if (!mountedRef.current) return;
      if (routeEpochRef.current === reqRouteEpoch) {
        setErrorMessage(err instanceof Error ? err.message : String(err));
      }
    } finally {
      if (mountedRef.current) setMutatingChat(false);
    }
  }

  function startRename(chat: PrivateChatSummary) {
    setDeletingChatId(null);
    setRenamingChatId(chat.id);
    setRenameInput(chat.title);
    scheduleFocus(() => renameInputRef.current?.focus());
  }

  async function handleRenameSubmit(event: FormEvent<HTMLFormElement>, chatId: string) {
    event.preventDefault();
    if (mutatingChat) return;
    const trimmed = renameInput.trim();
    if (!trimmed) {
      setErrorMessage('Enter a non-empty title for this private chat.');
      return;
    }
    const reqRouteEpoch = routeEpochRef.current;
    setMutatingChat(true);
    setErrorMessage('');
    try {
      const updated = await apiRenamePrivateChat(chatId, trimmed);
      if (!mountedRef.current) return;
      setWorkspace((prev) =>
        prev ? { ...prev, chats: mergeChatIntoList(prev.chats, updated) } : prev,
      );
      if (
        routeEpochRef.current === reqRouteEpoch &&
        (!currentRouteChatIdRef.current || currentRouteChatIdRef.current === chatId)
      ) {
        setActiveChat((prev) => (prev?.id === chatId ? updated : prev));
      }
      setRenamingChatId(null);
      setRenameInput('');
      announceStatus(`Renamed private chat to “${updated.title}”.`);
    } catch (err) {
      if (!mountedRef.current) return;
      if (routeEpochRef.current === reqRouteEpoch) {
        setErrorMessage(err instanceof Error ? err.message : String(err));
      }
    } finally {
      if (mountedRef.current) setMutatingChat(false);
    }
  }

  async function handleConfirmDelete(chat: PrivateChatSummary) {
    if (mutatingChat || isSending) return;
    const reqRouteEpoch = routeEpochRef.current;
    setMutatingChat(true);
    setErrorMessage('');
    try {
      const result = await apiDeletePrivateChat(chat.id, true);
      if (!mountedRef.current) return;
      setDeletingChatId(null);
      const remaining = (workspace?.chats ?? []).filter((item) => item.id !== chat.id);
      setWorkspace((prev) => (prev ? { ...prev, chats: remaining } : prev));
      announceStatus(result.message);
      if (
        routeEpochRef.current === reqRouteEpoch &&
        (!currentRouteChatIdRef.current || currentRouteChatIdRef.current === chat.id)
      ) {
        const nextChat = remaining[0];
        if (nextChat) {
          void navigate(`/chat/${encodeURIComponent(nextChat.id)}`, { replace: true });
        } else {
          setActiveChat(null);
          void navigate('/chat', { replace: true });
        }
        scheduleFocus(() => newChatButtonRef.current?.focus());
      }
    } catch (err) {
      if (!mountedRef.current) return;
      if (routeEpochRef.current === reqRouteEpoch) {
        setErrorMessage(err instanceof Error ? err.message : String(err));
      }
    } finally {
      if (mountedRef.current) setMutatingChat(false);
    }
  }

  function applyMeterUpdate(nextMeter: AssistantBudgetMeterData, advanceEpoch = true) {
    if (advanceEpoch) {
      setBudgetStateEpoch((epoch) => epoch + 1);
    }
    setWorkspace((prev) => {
      if (!prev) return prev;
      const canChat =
        prev.assistant.enabled &&
        prev.assistant.credential_present &&
        nextMeter.accepted &&
        !nextMeter.unavailable &&
        !nextMeter.at_limit &&
        !prev.chats_unavailable;
      return {
        ...prev,
        budget: nextMeter,
        assistant: {
          ...prev.assistant,
          can_chat: canChat,
          blocker_reason: canChat ? '' : (nextMeter.paused_reason ?? prev.assistant.blocker_reason),
        },
      };
    });
  }

  function applyChatError(err: unknown) {
    if (err instanceof ChatApiError) {
      setErrorMessage(err.message);
      if (err.budget) {
        applyMeterUpdate(err.budget);
      }
      if (err.privateChat) {
        const hydratedChat =
          err.privateChat.pending_continuation || !err.pendingContinuation
            ? err.privateChat
            : { ...err.privateChat, pending_continuation: err.pendingContinuation };
        setActiveChat(hydratedChat);
        setWorkspace((prev) =>
          prev ? { ...prev, chats: mergeChatIntoList(prev.chats, hydratedChat) } : prev,
        );
      } else if (err.pendingContinuation) {
        const nextPending = err.pendingContinuation;
        setActiveChat((prev) => (prev ? { ...prev, pending_continuation: nextPending } : prev));
      }
      if (err.code === 'assistant_budget_exceeded' || err.code === 'assistant_budget_required') {
        setBudgetPanelOpen(true);
      }
      if (
        err.code === 'model_unavailable' &&
        (err.suggestedLevel === 'everyday' || err.suggestedLevel === 'careful') &&
        err.suggestedModelId &&
        err.suggestedModelLabel
      ) {
        setModelSuggestion({
          level: err.suggestedLevel,
          modelId: err.suggestedModelId,
          label: err.suggestedModelLabel,
        });
      }
      return;
    }
    setErrorMessage(err instanceof Error ? err.message : String(err));
  }

  function isAmbiguousTransportError(err: unknown): boolean {
    if (err instanceof DOMException && err.name === 'AbortError') return true;
    if (err instanceof ChatApiError) {
      if (err.privateChat || err.pendingContinuation) return false;
      // Structured backend JSON errors (timeout, network_unavailable, previous_attempt_uncertain,
      // rate_limited, etc.) carry a specific error code confirming no turns were saved;
      // only genuinely unheard transport/proxy failures (status 0 or untyped 502/504) are ambiguous.
      return (
        err.status === 0 ||
        (err.code === 'chat_error' && (err.status === 502 || err.status === 504))
      );
    }
    return true;
  }

  async function dispatchSend(
    messageText: string,
    options: { outgoingDecision?: OutgoingDecision; requestId?: string } = {},
  ) {
    if (sendingGuardRef.current || isSending || meterBusy || !isRouteChatReady) return;
    const trimmed = messageText.trim();
    if (!trimmed) {
      setErrorMessage('Write a message before sending.');
      return;
    }

    // Acquire synchronous guard immediately BEFORE any async work (including chat creation)
    // so rapid clicks or repeated Cmd+Return cannot create duplicate chats or double-send.
    sendingGuardRef.current = true;
    const mySeq = ++sendSeqRef.current;
    const sendRouteEpoch = routeEpochRef.current;

    setIsSending(true);
    setErrorMessage('');
    setModelSuggestion(null);
    setOutgoingPrompt(null);
    setStreamingPreview('');
    setLiveToolSteps([]);
    setProgressText('Preparing message…');

    let targetChat = activeChat;
    try {
      // Ensure a private chat exists before sending.
      if (!targetChat) {
        const createdChat = await apiCreatePrivateChat({ level: draftLevel });
        if (
          !mountedRef.current ||
          sendSeqRef.current !== mySeq ||
          routeEpochRef.current !== sendRouteEpoch
        ) {
          return;
        }
        targetChat = createdChat;
        skipNextRouteLoadChatIdRef.current = createdChat.id;
        setActiveChat(createdChat);
        setWorkspace((prev) =>
          prev ? { ...prev, chats: mergeChatIntoList(prev.chats, createdChat) } : prev,
        );
        void navigate(`/chat/${encodeURIComponent(createdChat.id)}`, { replace: true });
      }

      const chatId = targetChat.id;
      const levelLabel = targetChat.level_label;
      // Key retry state on (chatId, trimmed, level) so retrying an unchanged draft after
      // an ambiguous transport drop on a Withhold/Remove attempt carries forward BOTH
      // the confirmed outgoingDecision and exact request_id (zero double-charge).
      const retrySignature = JSON.stringify([chatId, trimmed, targetChat.level]);
      const prevRetry =
        retryRequestRef.current && retryRequestRef.current.signature === retrySignature
          ? retryRequestRef.current
          : null;
      const effectiveOutgoingDecision: OutgoingDecision | undefined =
        options.outgoingDecision ?? prevRetry?.outgoingDecision;
      let reqId: string;
      if (options.requestId) {
        reqId = options.requestId;
      } else if (prevRetry && prevRetry.outgoingDecision === effectiveOutgoingDecision) {
        reqId = prevRetry.requestId;
      } else {
        reqId = generateChatRequestId();
      }
      retryRequestRef.current = {
        signature: retrySignature,
        requestId: reqId,
        outgoingDecision: effectiveOutgoingDecision,
      };

      const controller = new AbortController();
      sendAbortRef.current = controller;
      activeSendRef.current = { chatId, requestId: reqId };

      setProgressText(`Waiting for Assistant (${levelLabel})…`);
      announceStatus('Sending message…');

      const isCurrentSendTarget = () =>
        mountedRef.current &&
        sendSeqRef.current === mySeq &&
        routeEpochRef.current === sendRouteEpoch &&
        (!currentRouteChatIdRef.current || currentRouteChatIdRef.current === chatId);

      let receivedReceivingAnnouncement = false;
      let sawTerminalEvent = false;
      await apiStreamChatMessage(
        chatId,
        {
          message: messageText,
          level: targetChat.level,
          outgoing_decision: effectiveOutgoingDecision,
          request_id: reqId,
        },
        (ev: ChatStreamEvent) => {
          if (!isCurrentSendTarget()) return;
          if (ev.type === 'status') {
            setProgressText(ev.message || `Waiting for Assistant (${levelLabel})…`);
            if (
              replyDelivery === 'stream' &&
              ev.stage === 'receiving' &&
              !receivedReceivingAnnouncement
            ) {
              receivedReceivingAnnouncement = true;
              announceStatus('Receiving reply…');
            }
          } else if (ev.type === 'tool_step') {
            receivedReceivingAnnouncement = false;
            setStreamingPreview('');
            setProgressText(ev.message);
            setLiveToolSteps((prev) => [
              ...prev.filter((item) => item.stepNumber !== ev.step_number),
              { stepNumber: ev.step_number, message: ev.message },
            ]);
            announceStatus(ev.message);
          } else if (ev.type === 'tool_result') {
            setLiveToolSteps((prev) =>
              prev.map((item) =>
                item.stepNumber === ev.step_number
                  ? { ...item, summary: ev.summary, status: ev.status }
                  : item,
              ),
            );
          } else if (ev.type === 'ask_to_continue') {
            sawTerminalEvent = true;
            retryRequestRef.current = null;
            setActiveChat(ev.chat);
            setWorkspace((prev) =>
              prev ? { ...prev, chats: mergeChatIntoList(prev.chats, ev.chat) } : prev,
            );
            applyMeterUpdate(ev.budget);
            setDraftMessage('');
            setStreamingPreview('');
            announceStatus(
              ev.message ||
                'Tool-step limit reached. Choose Continue, Answer with what you have, or Stop here.',
            );
            scheduleFocus(() => stepCapHeadingRef.current?.focus());
          } else if (ev.type === 'delta') {
            // Update visual preview ONLY when streaming delivery is selected; NEVER announce per token!
            if (replyDelivery === 'stream') {
              setStreamingPreview((prev) => prev + ev.text);
            }
          } else if (ev.type === 'outgoing_check_required') {
            sawTerminalEvent = true;
            retryRequestRef.current = null;
            setOutgoingPrompt({
              message: messageText,
              requestId: ev.request_id || reqId,
              prompt: ev.outgoing_check,
            });
            announceStatus(
              'Message matched a Local only source. Choose to withhold or remove matched text before sending.',
            );
            scheduleFocus(() => outgoingHeadingRef.current?.focus());
          } else if (ev.type === 'done') {
            sawTerminalEvent = true;
            retryRequestRef.current = null;
            setActiveChat(ev.chat);
            setWorkspace((prev) =>
              prev ? { ...prev, chats: mergeChatIntoList(prev.chats, ev.chat) } : prev,
            );
            applyMeterUpdate(ev.budget);
            setDraftMessage('');
            setStreamingPreview('');
            activeTurnNavIndexRef.current = ev.chat.turns.length - 1;
            // Exactly ONE announcement per completed reply.
            const pendingSuggCount = (ev.assistant_turn.suggested_selections ?? []).filter(
              (s) => s.status === 'pending',
            ).length;
            announceStatus(
              pendingSuggCount > 0
                ? `Assistant replied with ${pendingSuggCount} suggested ${
                    pendingSuggCount === 1 ? 'selection' : 'selections'
                  } awaiting your confirmation.`
                : 'Assistant replied.',
            );
          } else if (ev.type === 'stopped') {
            sawTerminalEvent = true;
            retryRequestRef.current = null;
            setActiveChat(ev.chat);
            setWorkspace((prev) =>
              prev ? { ...prev, chats: mergeChatIntoList(prev.chats, ev.chat) } : prev,
            );
            applyMeterUpdate(ev.budget);
            if (ev.dispatched) {
              setDraftMessage('');
            }
            setStreamingPreview('');
            announceStatus(ev.message);
          } else if (ev.type === 'error') {
            sawTerminalEvent = true;
            setStreamingPreview('');
            const streamErr = new ChatApiError(
              ev.error,
              ev.status_code ?? 500,
              ev.code,
              ev.budget,
              ev.budget_exceeded,
              ev.suggested_level,
              ev.suggested_model_id,
              ev.suggested_model_label,
              ev.uncertain_cost,
              undefined,
              undefined,
              undefined,
              undefined,
              ev.chat ?? null,
              ev.user_turn ?? null,
              ev.assistant_turn ?? null,
              ev.pending_continuation ?? null,
            );
            if (!isAmbiguousTransportError(streamErr)) {
              retryRequestRef.current = null;
            }
            if (ev.chat || ev.pending_continuation) {
              setDraftMessage('');
            }
            applyChatError(streamErr);
          }
        },
        controller.signal,
      );
      if (!sawTerminalEvent && isCurrentSendTarget()) {
        // Stream ended early without terminal event; retain request_id for safe retry and refresh only if still on same chat.
        const refreshed = await apiGetPrivateChat(chatId).catch(() => null);
        if (refreshed && isCurrentSendTarget()) {
          setActiveChat(refreshed);
          setWorkspace((prev) =>
            prev ? { ...prev, chats: mergeChatIntoList(prev.chats, refreshed) } : prev,
          );
        }
      }
    } catch (err) {
      const stillCurrent =
        mountedRef.current &&
        sendSeqRef.current === mySeq &&
        routeEpochRef.current === sendRouteEpoch;
      if (!stillCurrent) return;
      if (err instanceof DOMException && err.name === 'AbortError') {
        const refreshed = await apiGetChatWorkspace().catch(() => null);
        if (refreshed && mountedRef.current && routeEpochRef.current === sendRouteEpoch) {
          applyMeterUpdate(refreshed.budget);
          if (targetChat) {
            const chatAfter = await apiGetPrivateChat(targetChat.id).catch(() => null);
            if (
              chatAfter &&
              mountedRef.current &&
              routeEpochRef.current === sendRouteEpoch &&
              (!currentRouteChatIdRef.current || currentRouteChatIdRef.current === targetChat.id)
            ) {
              setActiveChat(chatAfter);
            }
          }
        }
        announceStatus('Stopped reply.');
      } else {
        if (!isAmbiguousTransportError(err)) {
          retryRequestRef.current = null;
        }
        if (err instanceof ChatApiError && (err.privateChat || err.pendingContinuation)) {
          setDraftMessage('');
        }
        applyChatError(err);
      }
    } finally {
      if (sendSeqRef.current === mySeq) {
        sendingGuardRef.current = false;
        activeSendRef.current = null;
        if (mountedRef.current) {
          setIsSending(false);
          setProgressText('');
          setLiveToolSteps([]);
          setStreamingPreview('');
        }
      }
    }
  }

  async function handleContinueAction(action: ChatContinueAction) {
    if (
      !activeChat ||
      !pendingContinuation ||
      sendingGuardRef.current ||
      isSending ||
      meterBusy ||
      !isRouteChatReady
    ) {
      return;
    }
    sendingGuardRef.current = true;
    const mySeq = ++sendSeqRef.current;
    const sendRouteEpoch = routeEpochRef.current;
    const chatId = activeChat.id;
    const reqId = generateChatRequestId();
    const controller = new AbortController();
    sendAbortRef.current = controller;
    activeSendRef.current = { chatId, requestId: reqId };

    setIsSending(true);
    setErrorMessage('');
    setStreamingPreview('');
    setLiveToolSteps([]);
    const startMsg =
      action === 'stop'
        ? 'Stopping paused research…'
        : action === 'finish_now'
          ? 'Writing reply from gathered sources…'
          : 'Continuing library research…';
    setProgressText(startMsg);
    announceStatus(startMsg);

    const isCurrentTarget = () =>
      mountedRef.current &&
      sendSeqRef.current === mySeq &&
      routeEpochRef.current === sendRouteEpoch &&
      (!currentRouteChatIdRef.current || currentRouteChatIdRef.current === chatId);

    try {
      let receivedReceivingAnnouncement = false;
      let sawTerminalEvent = false;
      await apiStreamContinueChat(
        chatId,
        {
          continuation_id: pendingContinuation.id,
          action,
          request_id: reqId,
        },
        (ev: ChatStreamEvent) => {
          if (!isCurrentTarget()) return;
          if (ev.type === 'status') {
            setProgressText(ev.message || startMsg);
            if (
              replyDelivery === 'stream' &&
              ev.stage === 'receiving' &&
              !receivedReceivingAnnouncement
            ) {
              receivedReceivingAnnouncement = true;
              announceStatus('Receiving reply…');
            }
          } else if (ev.type === 'tool_step') {
            receivedReceivingAnnouncement = false;
            setStreamingPreview('');
            setProgressText(ev.message);
            setLiveToolSteps((prev) => [
              ...prev.filter((item) => item.stepNumber !== ev.step_number),
              { stepNumber: ev.step_number, message: ev.message },
            ]);
            announceStatus(ev.message);
          } else if (ev.type === 'tool_result') {
            setLiveToolSteps((prev) =>
              prev.map((item) =>
                item.stepNumber === ev.step_number
                  ? { ...item, summary: ev.summary, status: ev.status }
                  : item,
              ),
            );
          } else if (ev.type === 'ask_to_continue') {
            sawTerminalEvent = true;
            setActiveChat(ev.chat);
            setWorkspace((prev) =>
              prev ? { ...prev, chats: mergeChatIntoList(prev.chats, ev.chat) } : prev,
            );
            applyMeterUpdate(ev.budget);
            setStreamingPreview('');
            announceStatus(ev.message || 'Tool-step limit reached again.');
            scheduleFocus(() => stepCapHeadingRef.current?.focus());
          } else if (ev.type === 'delta') {
            if (replyDelivery === 'stream') {
              setStreamingPreview((prev) => prev + ev.text);
            }
          } else if (ev.type === 'done') {
            sawTerminalEvent = true;
            setActiveChat(ev.chat);
            setWorkspace((prev) =>
              prev ? { ...prev, chats: mergeChatIntoList(prev.chats, ev.chat) } : prev,
            );
            applyMeterUpdate(ev.budget);
            setStreamingPreview('');
            activeTurnNavIndexRef.current = ev.chat.turns.length - 1;
            const pendingSuggCountCont = (ev.assistant_turn.suggested_selections ?? []).filter(
              (s) => s.status === 'pending',
            ).length;
            announceStatus(
              pendingSuggCountCont > 0
                ? `Assistant replied with ${pendingSuggCountCont} suggested ${
                    pendingSuggCountCont === 1 ? 'selection' : 'selections'
                  } awaiting your confirmation.`
                : 'Assistant replied.',
            );
          } else if (ev.type === 'stopped') {
            sawTerminalEvent = true;
            setActiveChat(ev.chat);
            setWorkspace((prev) =>
              prev ? { ...prev, chats: mergeChatIntoList(prev.chats, ev.chat) } : prev,
            );
            applyMeterUpdate(ev.budget);
            setStreamingPreview('');
            announceStatus(ev.message || 'Stopped.');
          } else if (ev.type === 'error') {
            sawTerminalEvent = true;
            setStreamingPreview('');
            applyChatError(
              new ChatApiError(
                ev.error,
                ev.status_code ?? 500,
                ev.code,
                ev.budget,
                ev.budget_exceeded,
                ev.suggested_level,
                ev.suggested_model_id,
                ev.suggested_model_label,
                ev.uncertain_cost,
                undefined,
                undefined,
                undefined,
                undefined,
                ev.chat ?? null,
                ev.user_turn ?? null,
                ev.assistant_turn ?? null,
                ev.pending_continuation ?? null,
              ),
            );
          }
        },
        controller.signal,
      );
      if (!sawTerminalEvent && isCurrentTarget()) {
        const refreshed = await apiGetPrivateChat(chatId).catch(() => null);
        if (refreshed && isCurrentTarget()) {
          setActiveChat(refreshed);
          setWorkspace((prev) =>
            prev ? { ...prev, chats: mergeChatIntoList(prev.chats, refreshed) } : prev,
          );
        }
      }
    } catch (err) {
      if (!isCurrentTarget()) return;
      if (err instanceof DOMException && err.name === 'AbortError') {
        const refreshed = await apiGetPrivateChat(chatId).catch(() => null);
        if (refreshed && isCurrentTarget()) setActiveChat(refreshed);
        announceStatus('Stopped reply.');
      } else {
        applyChatError(err);
      }
    } finally {
      if (sendSeqRef.current === mySeq) {
        sendingGuardRef.current = false;
        activeSendRef.current = null;
        if (mountedRef.current) {
          setIsSending(false);
          setProgressText('');
          setLiveToolSteps([]);
          setStreamingPreview('');
        }
      }
    }
  }

  function handleComposerSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    void dispatchSend(draftMessage);
  }

  function handleComposerKeyDown(event: KeyboardEvent<HTMLTextAreaElement>) {
    // Dictation-friendly: plain Return adds a newline; Command+Return or Ctrl+Return sends.
    if (event.key === 'Enter' && (event.metaKey || event.ctrlKey) && !event.altKey) {
      event.preventDefault();
      if (
        !sendingGuardRef.current &&
        !isSending &&
        !meterBusy &&
        !pendingContinuation &&
        isRouteChatReady &&
        workspace?.assistant.can_chat
      ) {
        void dispatchSend(draftMessage);
      }
    }
  }

  const handleOutgoingChoice = (decision: OutgoingDecision) => {
    if (!outgoingPrompt || sendingGuardRef.current || isSending || meterBusy || !isRouteChatReady) {
      return;
    }
    const saved = outgoingPrompt;
    setOutgoingPrompt(null);
    void dispatchSend(saved.message, {
      outgoingDecision: decision,
    });
  };

  const handleCancelOutgoingPrompt = () => {
    setOutgoingPrompt(null);
    announceStatus('Cancelled sending. Your message is still in the message box.');
    scheduleFocus(() => composerRef.current?.focus());
  };

  const chats = workspace?.chats ?? [];
  const assistant = workspace?.assistant;
  const budget = workspace?.budget;
  const activeLevelOption = assistant?.level_options.find((item) => item.level === currentLevel);
  const carefulOption = assistant?.level_options.find((item) => item.level === 'careful');
  const isSideBySide = layout === 'side-by-side';

  const chatListContent = (
    <div className="chat-list-panel">
      <div className="chat-list-header">
        <h2>Saved private chats</h2>
      </div>
      {workspace?.chats_unavailable ? (
        <p className="notice review-error">
          <strong>Private chat storage unavailable:</strong> {workspace.chats_error}
        </p>
      ) : chats.length === 0 ? (
        <p className="hint">
          No saved private chats yet. Send a message below or choose New private chat to begin.
        </p>
      ) : (
        <ul className="chat-list">
          {chats.map((chat) => {
            const isSelected = activeChat?.id === chat.id;
            const disambiguated = chatLabelDisambiguator(chat, chats);
            const isRenaming = renamingChatId === chat.id;
            const isDeleting = deletingChatId === chat.id;
            return (
              <li
                key={chat.id}
                className={`chat-list-item${isSelected ? ' chat-list-item--active' : ''}`}
              >
                <div className="chat-list-item-main">
                  <Link
                    to={`/chat/${encodeURIComponent(chat.id)}`}
                    className="chat-list-link"
                    aria-current={isSelected ? 'page' : undefined}
                  >
                    <span className="chat-list-title">{chat.title}</span>
                    <span className="chat-list-meta">
                      {chat.level_label} · {chat.turn_count}{' '}
                      {chat.turn_count === 1 ? 'turn' : 'turns'} · {formatTurnTime(chat.updated_at)}
                    </span>
                  </Link>
                  <div className="chat-list-item-actions">
                    <button
                      type="button"
                      className="secondary chat-compact-button"
                      aria-label={`Rename ${disambiguated}`}
                      disabled={mutatingChat || isSending}
                      onClick={() => startRename(chat)}
                    >
                      Rename
                    </button>
                    <button
                      ref={(el) => {
                        if (el) deleteTriggerRefs.current.set(chat.id, el);
                        else deleteTriggerRefs.current.delete(chat.id);
                      }}
                      type="button"
                      className="secondary danger-button chat-compact-button"
                      aria-label={`Delete ${disambiguated}`}
                      disabled={mutatingChat || isSending}
                      onClick={() => {
                        setRenamingChatId(null);
                        setDeletingChatId(chat.id);
                      }}
                    >
                      Delete
                    </button>
                  </div>
                </div>

                {isRenaming && (
                  <form
                    className="chat-inline-form"
                    onSubmit={(event) => void handleRenameSubmit(event, chat.id)}
                  >
                    <label htmlFor={`rename-${chat.id}`}>New chat title</label>
                    <input
                      ref={renameInputRef}
                      id={`rename-${chat.id}`}
                      type="text"
                      value={renameInput}
                      maxLength={200}
                      onChange={(event) => setRenameInput(event.target.value)}
                    />
                    <div className="chat-inline-actions">
                      <button type="submit" disabled={mutatingChat}>
                        Save name
                      </button>
                      <button
                        type="button"
                        className="secondary"
                        onClick={() => {
                          setRenamingChatId(null);
                          setRenameInput('');
                        }}
                      >
                        Cancel
                      </button>
                    </div>
                  </form>
                )}

                {isDeleting && (
                  <div
                    className="chat-delete-confirm"
                    role="region"
                    aria-label={`Confirm deletion of ${disambiguated}`}
                  >
                    <p>
                      <strong>Delete private chat “{chat.title}”?</strong> This permanently removes
                      all turns in this private chat from this computer. Private chats are not part
                      of any work record.
                    </p>
                    <div className="chat-inline-actions">
                      <button
                        type="button"
                        className="danger-button"
                        disabled={mutatingChat}
                        onClick={() => void handleConfirmDelete(chat)}
                      >
                        Confirm delete
                      </button>
                      <button
                        type="button"
                        className="secondary"
                        onClick={() => {
                          setDeletingChatId(null);
                          scheduleFocus(() => deleteTriggerRefs.current.get(chat.id)?.focus());
                        }}
                      >
                        Cancel
                      </button>
                    </div>
                  </div>
                )}
              </li>
            );
          })}
        </ul>
      )}

      {(workspace?.linked_chats?.length ?? 0) > 0 && (
        <div className="chat-linked-section">
          <h3>Linked to projects ({workspace?.linked_chats.length ?? 0})</h3>
          <p className="hint">
            Private chats linked to a project are non-deletable individually and now live in their
            project.
          </p>
          <ul className="chat-list chat-linked-list">
            {(workspace?.linked_chats ?? []).map((item) => (
              <li key={item.id} className="chat-list-item chat-list-item--linked">
                <div className="chat-list-item-main">
                  <Link
                    to={`/projects/${encodeURIComponent(item.linked_project_id)}/chat/${encodeURIComponent(item.id)}`}
                    className="chat-list-link"
                  >
                    <span className="chat-list-title">{item.title}</span>
                    <span className="chat-list-meta">
                      Linked to {item.linked_project_title} · {item.turn_count}{' '}
                      {item.turn_count === 1 ? 'turn' : 'turns'} · {formatTurnTime(item.linked_at)}
                    </span>
                  </Link>
                  <span className="chat-record-lock-note" title={item.delete_blocked_reason}>
                    Linked
                  </span>
                </div>
              </li>
            ))}
          </ul>
        </div>
      )}
    </div>
  );

  return (
    <div className={`chat-page${isSideBySide ? ' chat-page--side-by-side' : ''}`}>
      {/* Permanently mounted polite live region: brief status updates and ONE "Assistant replied." per reply. */}
      <div className="visually-hidden" role="status" aria-live="polite" aria-atomic="true">
        {statusAnnouncement}
      </div>

      <header className="chat-header">
        <div className="chat-header-row">
          <h1>Private chat</h1>
          <button
            ref={newChatButtonRef}
            type="button"
            className="secondary"
            disabled={mutatingChat || isSending}
            onClick={() => void handleNewPrivateChat()}
          >
            New private chat
          </button>
        </div>
        <p className="lede">
          Private conversation with your configured AI assistant, outside any course or project.
          Unlinked private chats belong to no project work record and stay deletable after
          confirmation. Library research tools are available in pointer-only mode: exact search is
          the default, and Local only sources stay on this computer as Passage pointers. If you link
          a private chat to a project, the whole chat moves into that project with original
          timestamps preserved and becomes non-deletable.
        </p>
        <p className="hint chat-scope-links">
          {assistant && (
            <>
              Provider: <strong>{assistant.provider_display_name}</strong> · Base instructions:{' '}
              <code>{assistant.instruction_version}</code> ·{' '}
            </>
          )}
          <Link to="/settings/ai">AI assistant settings</Link>
        </p>
      </header>

      {/* Permanently mounted alert region for errors, budget pauses, and provider refusals. */}
      <div className="live-region" role="alert" aria-atomic="true">
        {errorMessage && (
          <div className="notice review-error chat-error-banner">
            <p>{errorMessage}</p>
            {modelSuggestion && (
              <div className="chat-inline-actions">
                <button
                  type="button"
                  onClick={() => void handleLevelChange(modelSuggestion.level)}
                  disabled={isSending || mutatingChat}
                >
                  Switch this chat to {modelSuggestion.label}
                </button>
              </div>
            )}
          </div>
        )}
      </div>

      {loadingWorkspace && !workspace ? (
        <p className="hint">Opening private chat…</p>
      ) : (
        <>
          <section className="chat-controls-bar" aria-label="Chat view and model controls">
            <div className="chat-control-group">
              <label htmlFor={levelSelectId}>Model level for this chat</label>
              <select
                id={levelSelectId}
                value={currentLevel}
                disabled={isSending || mutatingChat || !assistant || !isRouteChatReady}
                onChange={(event) => {
                  const val = event.target.value;
                  if (val === 'everyday' || val === 'careful' || val === 'custom') {
                    void handleLevelChange(val);
                  }
                }}
              >
                {(assistant?.level_options ?? []).map((opt) => (
                  <option key={opt.level} value={opt.level}>
                    {opt.label} ({opt.display_name})
                    {opt.level === 'careful' && opt.cost_note ? ` — ${opt.cost_note}` : ''}
                  </option>
                ))}
              </select>
              <p className="hint chat-control-note">
                {activeLevelOption && (
                  <>
                    Active model: <code>{activeLevelOption.model_id}</code>.{' '}
                  </>
                )}
                {carefulOption?.cost_note && (
                  <>
                    Careful ({carefulOption.display_name}) is{' '}
                    <strong>{carefulOption.cost_note}</strong> compared to Everyday.
                  </>
                )}
              </p>
            </div>

            <div className="chat-control-group">
              <label htmlFor={deliverySelectId}>Reply delivery</label>
              <select
                id={deliverySelectId}
                value={replyDelivery}
                disabled={isSending}
                onChange={(event) => {
                  const next = event.target.value === 'stream' ? 'stream' : 'all-at-once';
                  setReplyDelivery(next);
                  announceStatus(
                    next === 'stream'
                      ? 'Reply delivery set to stream as text arrives.'
                      : 'Reply delivery set to appear all at once.',
                  );
                }}
              >
                <option value="all-at-once">All at once (default)</option>
                <option value="stream">Stream as it arrives</option>
              </select>
              {!prefsSaved && (
                <p className="hint">
                  Preference applies to this session only because browser storage is unavailable.
                </p>
              )}
            </div>

            <div className="chat-control-group">
              <label htmlFor={layoutSelectId}>Page layout</label>
              <select
                id={layoutSelectId}
                value={layout}
                onChange={(event) => {
                  const next = event.target.value === 'side-by-side' ? 'side-by-side' : 'full-page';
                  setLayout(next);
                  announceStatus(
                    next === 'side-by-side'
                      ? 'Switched to side-by-side layout.'
                      : 'Switched to full-page layout.',
                  );
                }}
              >
                <option value="full-page">Full-page (default)</option>
                <option value="side-by-side">Side-by-side</option>
              </select>
            </div>
          </section>

          {assistant && !assistant.can_chat && assistant.blocker_reason && (
            <section className="notice chat-blocker-notice" aria-label="Assistant readiness">
              <p>
                <strong>Assistant cannot send messages yet:</strong> {assistant.blocker_reason}
              </p>
              <p>
                <Link to="/settings/ai">Open AI assistant settings</Link>
              </p>
            </section>
          )}

          {budget && (
            <details
              className="chat-budget-disclosure"
              open={budgetPanelOpen || budget.at_limit}
              onToggle={(event) => setBudgetPanelOpen(event.currentTarget.open)}
            >
              <summary>
                Assistant monthly budget — {budget.summary_text}
                {budget.at_limit ? ' (Paused at limit)' : ''}
              </summary>
              <AssistantBudgetMeter
                meter={budget}
                onMeterUpdated={(nextMeter) => applyMeterUpdate(nextMeter, false)}
                onActionStatus={announceStatus}
                onActionError={setErrorMessage}
                onThresholdAnnouncement={announceStatus}
                busy={isSending || mutatingChat}
                onBusyChange={setMeterBusy}
                stateEpoch={budgetStateEpoch}
                showRaiseHistory={false}
              />
            </details>
          )}

          <details className="chat-shortcuts-disclosure">
            <summary>Keyboard shortcuts (no VoiceOver conflicts)</summary>
            <ul className="chat-shortcuts-list">
              <li>
                <kbd>Option+Shift+L</kbd> — Jump to latest assistant reply
              </li>
              <li>
                <kbd>Option+Shift+Up</kbd> or <kbd>Option+Shift+K</kbd> — Move to previous turn
              </li>
              <li>
                <kbd>Option+Shift+Down</kbd> or <kbd>Option+Shift+J</kbd> — Move to next turn
              </li>
              <li>
                <kbd>Option+Shift+M</kbd> — Focus the message box
              </li>
              <li>
                <kbd>Option+Shift+X</kbd> or <kbd>Escape</kbd> (while generating) — Stop reply or
                stop read-aloud
              </li>
              <li>
                <kbd>Command+Return</kbd> (or <kbd>Ctrl+Return</kbd>) in the message box — Send
                message
              </li>
              <li>
                <strong>Select reply</strong> + <kbd>Option+Escape</kbd> — Speak the full reply with
                macOS Speak Selection
              </li>
            </ul>
          </details>

          <div
            className={`chat-workspace-grid${isSideBySide ? ' chat-workspace-grid--split' : ''}`}
          >
            {isSideBySide ? (
              <aside className="chat-sidebar" aria-label="Saved private chats">
                {chatListContent}
              </aside>
            ) : (
              <details
                className="chat-list-disclosure"
                open={chatListOpen}
                onToggle={(event) => setChatListOpen(event.currentTarget.open)}
              >
                <summary>
                  Saved private chats ({chats.length})
                  {activeChat ? ` · Active: ${activeChat.title}` : ''}
                </summary>
                {chatListContent}
              </details>
            )}

            <div className="chat-main-column">
              <section className="chat-transcript-section" aria-label="Conversation">
                <div className="chat-transcript-header">
                  <h2>{activeChat ? activeChat.title : 'Start a private chat'}</h2>
                  <div className="chat-transcript-actions">
                    {activeChat && (
                      <>
                        <button
                          ref={startProjectTriggerRef}
                          type="button"
                          className="secondary chat-compact-button"
                          disabled={
                            isSending ||
                            mutatingChat ||
                            dialogBusy ||
                            !isRouteChatReady ||
                            pendingSuggestionIds.size > 0
                          }
                          onClick={() => {
                            if (!activeChat || !isRouteChatReady || pendingSuggestionIds.size > 0) {
                              return;
                            }
                            setDialogError('');
                            setDialogTargetChat({
                              id: activeChat.id,
                              title: activeChat.title,
                              turnCount: activeChat.turns.length,
                            });
                            setStartProjectDialogOpen(true);
                          }}
                        >
                          Start a project from this chat
                        </button>
                        <button
                          ref={linkProjectTriggerRef}
                          type="button"
                          className="secondary chat-compact-button"
                          disabled={
                            isSending ||
                            mutatingChat ||
                            dialogBusy ||
                            !isRouteChatReady ||
                            pendingSuggestionIds.size > 0
                          }
                          onClick={() => {
                            if (!activeChat || !isRouteChatReady || pendingSuggestionIds.size > 0) {
                              return;
                            }
                            setDialogError('');
                            setDialogTargetChat({
                              id: activeChat.id,
                              title: activeChat.title,
                              turnCount: activeChat.turns.length,
                            });
                            setLinkProjectDialogOpen(true);
                          }}
                        >
                          Link to a project…
                        </button>
                      </>
                    )}
                    {turns.length > 0 && (
                      <button
                        type="button"
                        className="secondary chat-compact-button"
                        onClick={focusLatestReply}
                      >
                        Jump to latest reply
                      </button>
                    )}
                  </div>
                </div>

                {loadingChat ? (
                  <p className="hint">Loading conversation…</p>
                ) : turns.length === 0 && !streamingPreview ? (
                  <p className="hint">
                    Ask a question below. Every message is checked locally against indexed Local
                    only sources before leaving this computer.
                  </p>
                ) : (
                  <div className="chat-turns-list">
                    {turns.map((turn, idx) => {
                      const headingText = formatTurnHeading(turn);
                      const headingId = `turn-heading-${turn.id}`;
                      const costNote = formatCostBasisNote(turn);
                      const outgoingNote = formatOutgoingTurnNote(turn);
                      const isReadingThis = readAloud.activeTurnId === turn.id;
                      return (
                        <section
                          key={turn.id}
                          className={`chat-turn chat-turn--${turn.role}${
                            turn.status === 'stopped' ? ' chat-turn--stopped' : ''
                          }`}
                          aria-labelledby={headingId}
                          data-turn-index={idx}
                        >
                          <h3
                            id={headingId}
                            tabIndex={-1}
                            ref={(el) => {
                              if (el) turnHeadingRefs.current.set(turn.id, el);
                              else turnHeadingRefs.current.delete(turn.id);
                            }}
                          >
                            {headingText}
                          </h3>

                          <div
                            className="chat-turn-body"
                            ref={(el) => {
                              if (el) replyBodyRefs.current.set(turn.id, el);
                              else replyBodyRefs.current.delete(turn.id);
                            }}
                          >
                            {turn.role === 'assistant'
                              ? renderChatReplyParagraphs(turn.content, turn.passage_pointers, {
                                  turnId: turn.id,
                                  buildReturnState: buildReturnState(turn.id),
                                  onBeforeOpenPassage: handleBeforeOpenPassage(turn.id),
                                })
                              : renderSelectableParagraphs(turn.content)}
                          </div>

                          {turn.role === 'assistant' && (
                            <>
                              <ChatTurnToolActivity toolCalls={turn.tool_calls} />
                              <ChatSuggestedSelections
                                turnId={turn.id}
                                suggestions={turn.suggested_selections}
                                busy={isSending}
                                pendingSuggestionIds={pendingSuggestionIds}
                                onConfirm={handleConfirmSuggestion}
                                onDismiss={handleDismissSuggestion}
                                buildReturnState={buildReturnState(turn.id)}
                                onBeforeOpenPassage={handleBeforeOpenPassage(turn.id)}
                                announceStatus={announceStatus}
                              />
                              <ChatCitationDrafts
                                turnId={turn.id}
                                drafts={turn.citation_drafts}
                                buildReturnState={buildReturnState(turn.id)}
                                onBeforeOpenPassage={handleBeforeOpenPassage(turn.id)}
                                announceStatus={announceStatus}
                              />
                              <ChatTurnSources
                                turnId={turn.id}
                                pointers={turn.passage_pointers}
                                buildReturnState={buildReturnState(turn.id)}
                                onBeforeOpenPassage={handleBeforeOpenPassage(turn.id)}
                                announceStatus={announceStatus}
                              />
                            </>
                          )}

                          {turn.role === 'assistant' && (
                            <div className="chat-turn-actions">
                              <button
                                type="button"
                                className="secondary chat-compact-button"
                                aria-label={`Select reply: ${headingText}`}
                                onClick={() => handleSelectReply(turn)}
                              >
                                Select reply
                              </button>
                              <button
                                type="button"
                                className="secondary chat-compact-button"
                                aria-label={
                                  isReadingThis
                                    ? `Stop reading aloud: ${headingText}`
                                    : `Read aloud: ${headingText}`
                                }
                                aria-pressed={isReadingThis}
                                onClick={() =>
                                  readAloud.readReply(
                                    turn.id,
                                    readableReplyTextForSpeech(turn.content, turn.passage_pointers),
                                    {
                                      isLocalOnly: turn.has_restored_withheld,
                                    },
                                  )
                                }
                              >
                                {isReadingThis ? 'Stop reading aloud' : 'Read aloud'}
                              </button>
                            </div>
                          )}

                          <p className="hint chat-turn-meta">
                            {formatProviderName(turn.provider)} · <code>{turn.model}</code> ·{' '}
                            {turn.level_label} · Instructions{' '}
                            <code>{turn.instruction_version}</code>
                            {turn.status === 'stopped' && ' · Stopped early (partial reply)'}
                            {costNote && ` · ${costNote}`}
                            {outgoingNote && ` · ${outgoingNote}`}
                          </p>
                        </section>
                      );
                    })}

                    {/* Streaming preview: visible ONLY when streaming mode is active; NO aria-live! */}
                    {isSending && replyDelivery === 'stream' && streamingPreview && (
                      <section
                        className="chat-turn chat-turn--assistant chat-turn--streaming"
                        aria-label="Assistant reply in progress"
                      >
                        <h3>Assistant, {activeLevelOption?.label ?? currentLevel}, receiving…</h3>
                        <div className="chat-turn-body">
                          {renderSelectableParagraphs(streamingPreview)}
                        </div>
                      </section>
                    )}
                  </div>
                )}
              </section>

              {isSending && (
                <section className="chat-progress-bar" aria-label="Reply progress">
                  <div className="chat-progress-main">
                    <p className="chat-progress-text">
                      <strong>In progress:</strong> {progressText || 'Waiting for Assistant…'}
                    </p>
                    {liveToolSteps.length > 0 && (
                      <ol className="chat-live-steps">
                        {liveToolSteps.map((step) => (
                          <li key={step.stepNumber}>
                            <span>Step {step.stepNumber}:</span> {step.summary || step.message}
                          </li>
                        ))}
                      </ol>
                    )}
                  </div>
                  <button type="button" className="danger-button" onClick={() => void handleStop()}>
                    Stop
                  </button>
                </section>
              )}

              {pendingContinuation && !isSending && (
                <ChatStepCapPrompt
                  pending={pendingContinuation}
                  busy={isSending || meterBusy}
                  headingRef={stepCapHeadingRef}
                  onAction={(action) => void handleContinueAction(action)}
                  buildReturnState={buildReturnState(pendingContinuation.id)}
                  onBeforeOpenPassage={handleBeforeOpenPassage(pendingContinuation.id)}
                  announceStatus={announceStatus}
                />
              )}

              {outgoingPrompt && (
                <section
                  className="chat-outgoing-prompt"
                  aria-labelledby="chat-outgoing-check-heading"
                >
                  <h2 id="chat-outgoing-check-heading" ref={outgoingHeadingRef} tabIndex={-1}>
                    Local only text detected — choose how to handle before sending
                  </h2>
                  <p>
                    Your message matches{' '}
                    <strong>
                      {outgoingPrompt.prompt.match_count}{' '}
                      {outgoingPrompt.prompt.match_count === 1 ? 'passage' : 'passages'}
                    </strong>{' '}
                    from indexed <strong>Local only</strong>{' '}
                    {outgoingPrompt.prompt.match_count === 1 ? 'source' : 'sources'}. Reading Room
                    never sends Local only text as-is. Choose to withhold matched quotations as
                    placeholders (kept on this computer) or remove the matched text.
                  </p>
                  <ul className="chat-outgoing-match-list">
                    {outgoingPrompt.prompt.matches.map((match) => (
                      <li key={match.match_id} className="chat-outgoing-match-item">
                        <p>
                          <strong>{match.source.work_title}</strong>
                          {match.source.author ? ` — ${match.source.author}` : ''} ·{' '}
                          {match.locator.display} (
                          {match.match_kind === 'exact' ? 'exact' : 'near-exact'} match)
                        </p>
                        {(match.additional_sources ?? []).length > 0 && (
                          <p className="hint">
                            Also matched:{' '}
                            {(match.additional_sources ?? [])
                              .map(
                                (extra) =>
                                  `${extra.source.work_title}${
                                    extra.source.author ? ` — ${extra.source.author}` : ''
                                  } · ${extra.locator.display}`,
                              )
                              .join('; ')}
                          </p>
                        )}
                        <p className="hint">
                          Matched span in your message: “{match.span.matched_text}”
                        </p>
                      </li>
                    ))}
                  </ul>
                  <p className="hint">{outgoingPrompt.prompt.scope_note}</p>
                  <div className="chat-inline-actions">
                    <button
                      type="button"
                      disabled={isSending || meterBusy || !isRouteChatReady}
                      onClick={() => handleOutgoingChoice('withhold')}
                    >
                      Withhold matched quotations and send
                    </button>
                    <button
                      type="button"
                      className="secondary"
                      disabled={isSending || meterBusy || !isRouteChatReady}
                      onClick={() => handleOutgoingChoice('remove')}
                    >
                      Remove matched text and send
                    </button>
                    <button
                      type="button"
                      className="secondary"
                      disabled={isSending}
                      onClick={handleCancelOutgoingPrompt}
                    >
                      Cancel and edit message
                    </button>
                  </div>
                </section>
              )}

              <section className="chat-composer-section" aria-label="Send a message">
                <h2>Send a message</h2>
                <form className="chat-composer-form" onSubmit={handleComposerSubmit} noValidate>
                  <label htmlFor={messageInputId}>Message</label>
                  <textarea
                    ref={composerRef}
                    id={messageInputId}
                    name="message"
                    rows={4}
                    value={draftMessage}
                    disabled={isSending || !isRouteChatReady || Boolean(pendingContinuation)}
                    onChange={(event) => {
                      const nextValue = event.target.value;
                      setDraftMessage(nextValue);
                      retryRequestRef.current = null;
                      if (outgoingPrompt !== null) {
                        setOutgoingPrompt(null);
                        announceStatus(
                          'Draft edited. Send again to re-check your updated message.',
                        );
                      }
                    }}
                    onKeyDown={handleComposerKeyDown}
                    placeholder="Type or dictate your message…"
                  />
                  <p className="hint">
                    {pendingContinuation
                      ? 'Choose Continue, Answer with what you have, or Stop here above before sending another message.'
                      : 'Press Return for a new line (dictation-friendly). Choose Send or press Command+Return to send. Every message passes the local outgoing-text check before leaving this computer.'}
                  </p>
                  <div className="chat-composer-actions">
                    <button
                      type="submit"
                      disabled={
                        isSending ||
                        meterBusy ||
                        Boolean(pendingContinuation) ||
                        !isRouteChatReady ||
                        !draftMessage.trim() ||
                        !assistant?.can_chat
                      }
                    >
                      {isSending ? 'Sending…' : 'Send'}
                    </button>
                  </div>
                </form>
              </section>
            </div>
          </div>
        </>
      )}

      {(dialogTargetChat || activeChat) && (
        <>
          <StartProjectFromChatDialog
            open={startProjectDialogOpen}
            sourceKind="private"
            chatTitle={dialogTargetChat?.title ?? activeChat?.title ?? ''}
            turnCount={dialogTargetChat?.turnCount ?? activeChat?.turns.length ?? 0}
            courses={workspace?.linkable_courses ?? []}
            busy={dialogBusy}
            errorMessage={dialogError}
            returnFocusRef={startProjectTriggerRef}
            onClose={() => {
              setStartProjectDialogOpen(false);
              setDialogTargetChat(null);
              setDialogError('');
              announceStatus('Cancelled starting a project from this private chat.');
            }}
            onSubmit={handleStartProjectSubmit}
          />
          <LinkChatToProjectDialog
            open={linkProjectDialogOpen}
            sourceKind="private"
            chatTitle={dialogTargetChat?.title ?? activeChat?.title ?? ''}
            turnCount={dialogTargetChat?.turnCount ?? activeChat?.turns.length ?? 0}
            projects={workspace?.linkable_projects ?? []}
            projectsUnavailable={Boolean(workspace?.projects_unavailable)}
            projectsError={workspace?.projects_error ?? ''}
            busy={dialogBusy}
            errorMessage={dialogError}
            returnFocusRef={linkProjectTriggerRef}
            onClose={() => {
              setLinkProjectDialogOpen(false);
              setDialogTargetChat(null);
              setDialogError('');
              announceStatus('Cancelled linking this private chat to a project.');
            }}
            onSubmit={handleLinkToProjectSubmit}
            onSwitchToStartProject={() => {
              setLinkProjectDialogOpen(false);
              setDialogError('');
              setStartProjectDialogOpen(true);
            }}
          />
        </>
      )}
    </div>
  );
}
