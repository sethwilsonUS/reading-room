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
import { Link, useNavigate, useParams } from 'react-router-dom';
import type { AssistantBudgetMeterData } from '../api';
import {
  ChatApiError,
  apiCancelCourseChatRequest,
  apiCreateCourseChat,
  apiDeleteCourseChat,
  apiGetCourseChat,
  apiGetCourseChatWorkspace,
  apiLinkCourseChatToProject,
  apiRegenerateCourseChatReply,
  apiRenameCourseChat,
  apiSendCourseChatMessage,
  apiSetCourseChatLevel,
  apiStartProjectFromCourseChat,
  apiStreamCourseChatMessage,
  apiStreamCourseChatRegenerate,
  type ChatLevelOptionKind,
  type ChatOutgoingPrompt,
  type CourseChatDetail,
  type CourseChatStreamEvent,
  type CourseChatSummary,
  type CourseChatWorkspaceData,
  type OutgoingDecision,
  type ProjectChatPolicyInfo,
  type ProjectChatTurn,
} from '../chatApi';
import { branchSlotKey, isSameTurnPath, resolveProjectBranchPath } from '../chatBranchPath';
import { useChatPreferences } from '../chatPreferences';
import { useChatReadAloud } from '../chatReadAloud';
import { matchChatShortcut } from '../chatShortcuts';
import { AssistantBudgetMeter } from '../components/AssistantBudgetMeter';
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

function formatTurnHeading(turn: ProjectChatTurn): string {
  const when = formatTurnTime(turn.created_at);
  if (turn.role === 'user') return `You, ${when}`;
  const base = `Assistant, ${turn.level_label}, ${when}`;
  if (turn.status === 'failed') return `${base} — Failed`;
  if (turn.status === 'interrupted') return `${base} — Interrupted`;
  if (turn.status === 'stopped') {
    return turn.reply_received ? `${base} — Stopped early` : `${base} — Stopped, no reply`;
  }
  return base;
}

function formatProviderName(providerId: string): string {
  if (providerId === 'openai') return 'OpenAI';
  if (providerId === 'claude') return 'Anthropic Claude';
  if (providerId === 'gemini') return 'Google Gemini';
  return providerId;
}

function formatCostBasisNote(turn: ProjectChatTurn): string {
  if (!turn.cost_usd) return '';
  if (turn.cost_basis === 'actual_tokens') return `Cost: $${turn.cost_usd} (actual tokens)`;
  if (turn.cost_basis === 'uncertain_cancelled' || turn.cost_basis === 'uncertain_timeout') {
    return `Reserved $${turn.cost_usd} (conservative hold)`;
  }
  if (turn.cost_basis === 'estimated_hold') {
    return `Hold: $${turn.cost_usd} (estimated custom-model hold)`;
  }
  return `Cost: $${turn.cost_usd}`;
}

function formatOutgoingTurnNote(turn: ProjectChatTurn): string {
  const og = turn.outgoing_check;
  if (!og) return '';
  const withheld = typeof og.withheld_count === 'number' ? og.withheld_count : 0;
  const removed = typeof og.removed_count === 'number' ? og.removed_count : 0;
  const restored = typeof og.restored_withheld_count === 'number' ? og.restored_withheld_count : 0;
  const parts: string[] = [];
  if (withheld > 0) {
    parts.push(
      `${withheld} Local only ${withheld === 1 ? 'quotation' : 'quotations'} withheld from provider`,
    );
  }
  if (removed > 0) {
    parts.push(
      `${removed} Local only ${removed === 1 ? 'quotation' : 'quotations'} removed before sending`,
    );
  }
  if (restored > 0) {
    parts.push(
      `${restored} withheld ${restored === 1 ? 'quotation' : 'quotations'} restored locally`,
    );
  }
  return parts.join(' · ');
}

function renderSelectableParagraphs(text: string) {
  const normalized = text.replace(/\r\n/g, '\n').replace(/\r/g, '\n');
  const blocks = normalized.split(/\n{2,}/);
  return blocks.map((block, idx) => {
    const lines = block.split('\n');
    return (
      <p key={idx} className="chat-paragraph">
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

function mergeCourseChatIntoList(
  chats: CourseChatSummary[],
  updated: CourseChatSummary,
): CourseChatSummary[] {
  const filtered = chats.filter((item) => item.id !== updated.id);
  return [updated, ...filtered].sort((a, b) => {
    if (a.updated_at !== b.updated_at) return b.updated_at.localeCompare(a.updated_at);
    return b.id.localeCompare(a.id);
  });
}

function chatLabelDisambiguator(chat: CourseChatSummary, allChats: CourseChatSummary[]): string {
  const duplicates = allChats.filter((c) => c.title === chat.title);
  if (duplicates.length <= 1) return chat.title;
  return `${chat.title} (${formatTurnTime(chat.updated_at)})`;
}

type PendingOutgoingAction =
  | {
      kind: 'send';
      message: string;
      replacesTurnId?: string | null;
      parentTurnId?: string | null;
      requestId: string;
      prompt: ChatOutgoingPrompt;
    }
  | {
      kind: 'regenerate';
      turnId: string;
      requestId: string;
      prompt: ChatOutgoingPrompt;
    };

export function CourseChatPage() {
  const params = useParams();
  const navigate = useNavigate();
  const courseId = params.courseId ?? '';
  const routeChatId = params.chatId ?? '';

  const {
    replyDelivery,
    layout,
    saved: prefsSaved,
    setReplyDelivery,
    setLayout,
  } = useChatPreferences();

  const [workspace, setWorkspace] = useState<CourseChatWorkspaceData | null>(null);
  const [activeChat, setActiveChat] = useState<CourseChatDetail | null>(null);
  const [loadingWorkspace, setLoadingWorkspace] = useState(true);
  const [loadingChat, setLoadingChat] = useState(false);
  const [errorMessage, setErrorMessage] = useState('');
  const [statusAnnouncement, setStatusAnnouncement] = useState('');

  const [draftMessage, setDraftMessage] = useState('');
  const [draftLevel, setDraftLevel] = useState<ChatLevelOptionKind>('everyday');
  const [isSending, setIsSending] = useState(false);
  const [progressText, setProgressText] = useState('');
  const [streamingPreview, setStreamingPreview] = useState('');
  const [outgoingPrompt, setOutgoingPrompt] = useState<PendingOutgoingAction | null>(null);
  const [modelSuggestion, setModelSuggestion] = useState<{
    level: 'everyday' | 'careful';
    modelId: string;
    label: string;
  } | null>(null);

  const [branchSelections, setBranchSelections] = useState<Record<string, string>>({});
  const [editingTurnId, setEditingTurnId] = useState<string | null>(null);
  const [editDraftText, setEditDraftText] = useState('');

  const [renamingChatId, setRenamingChatId] = useState<string | null>(null);
  const [renameInput, setRenameInput] = useState('');
  const [deletingChatId, setDeletingChatId] = useState<string | null>(null);
  const [mutatingChat, setMutatingChat] = useState(false);
  const [meterBusy, setMeterBusy] = useState(false);
  const [budgetPanelOpen, setBudgetPanelOpen] = useState(false);
  const [budgetStateEpoch, setBudgetStateEpoch] = useState(0);
  const [chatListOpen, setChatListOpen] = useState(false);

  const [startProjectDialogOpen, setStartProjectDialogOpen] = useState(false);
  const [linkProjectDialogOpen, setLinkProjectDialogOpen] = useState(false);
  const [dialogTargetChat, setDialogTargetChat] = useState<{
    id: string;
    courseId: string;
    title: string;
    turnCount: number;
  } | null>(null);
  const [dialogBusy, setDialogBusy] = useState(false);
  const [dialogError, setDialogError] = useState('');

  const mountedRef = useRef(true);
  const statusFrameRef = useRef<number | null>(null);
  const focusFrameRef = useRef<number | null>(null);
  const sendAbortRef = useRef<AbortController | null>(null);
  const activeSendRef = useRef<{ courseId: string; chatId: string; requestId: string } | null>(
    null,
  );
  const sendSeqRef = useRef(0);
  const sendingGuardRef = useRef(false);
  const routeEpochRef = useRef(0);
  const currentCourseIdRef = useRef(courseId);
  const currentRouteChatIdRef = useRef(routeChatId);
  const skipNextRouteLoadChatIdRef = useRef<string | null>(null);
  const retryRequestRef = useRef<{
    signature: string;
    requestId: string;
    outgoingDecision?: OutgoingDecision;
  } | null>(null);

  const composerRef = useRef<HTMLTextAreaElement>(null);
  const newChatButtonRef = useRef<HTMLButtonElement>(null);
  const startProjectTriggerRef = useRef<HTMLButtonElement>(null);
  const linkProjectTriggerRef = useRef<HTMLButtonElement>(null);
  const outgoingHeadingRef = useRef<HTMLHeadingElement>(null);
  const renameInputRef = useRef<HTMLInputElement>(null);
  const editTextareaRef = useRef<HTMLTextAreaElement>(null);
  const deleteTriggerRefs = useRef<Map<string, HTMLButtonElement>>(new Map());
  const editTriggerRefs = useRef<Map<string, HTMLButtonElement>>(new Map());
  const turnHeadingRefs = useRef<Map<string, HTMLHeadingElement>>(new Map());
  const replyBodyRefs = useRef<Map<string, HTMLDivElement>>(new Map());
  const activeTurnNavIndexRef = useRef<number>(-1);

  const levelSelectId = useId();
  const deliverySelectId = useId();
  const layoutSelectId = useId();
  const composerId = useId();

  const announceStatus = useCallback((message: string) => {
    if (statusFrameRef.current !== null) {
      cancelAnimationFrame(statusFrameRef.current);
      statusFrameRef.current = null;
    }
    setStatusAnnouncement('');
    if (!message) return;
    statusFrameRef.current = requestAnimationFrame(() => {
      statusFrameRef.current = null;
      if (mountedRef.current) setStatusAnnouncement(message);
    });
  }, []);

  const scheduleFocus = useCallback((fn: () => void) => {
    if (focusFrameRef.current !== null) {
      cancelAnimationFrame(focusFrameRef.current);
      focusFrameRef.current = null;
    }
    focusFrameRef.current = requestAnimationFrame(() => {
      focusFrameRef.current = null;
      if (mountedRef.current) fn();
    });
  }, []);

  const readAloud = useChatReadAloud(announceStatus);
  const stopReading = readAloud.stopReading;

  useEffect(() => {
    currentCourseIdRef.current = courseId;
    currentRouteChatIdRef.current = routeChatId;
  }, [courseId, routeChatId]);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      if (statusFrameRef.current !== null) cancelAnimationFrame(statusFrameRef.current);
      if (focusFrameRef.current !== null) cancelAnimationFrame(focusFrameRef.current);
      sendAbortRef.current?.abort();
    };
  }, []);

  const course = workspace?.course ?? null;
  const policy = workspace?.policy ?? null;
  const forbidAllAi = Boolean(policy?.forbid_all_ai);
  const assistant = workspace?.assistant ?? null;
  const budget = workspace?.budget ?? null;
  const chats = useMemo(() => workspace?.chats ?? [], [workspace]);
  const linkedChats = useMemo(() => workspace?.linked_chats ?? [], [workspace]);
  const courseProjects = useMemo(() => workspace?.course_projects ?? [], [workspace]);
  const currentLevel: ChatLevelOptionKind = activeChat?.level ?? draftLevel;
  const isRouteChatReady =
    !loadingWorkspace && !loadingChat && (!routeChatId || activeChat?.id === routeChatId);

  const displayedTurns = useMemo(() => {
    if (!activeChat) return [];
    const pool = activeChat.all_turns.length > 0 ? activeChat.all_turns : activeChat.turns;
    return resolveProjectBranchPath(pool, branchSelections, activeChat.latest_path_turn_ids);
  }, [activeChat, branchSelections]);

  const viewingEarlierBranch = useMemo(() => {
    if (!activeChat) return false;
    return !isSameTurnPath(displayedTurns, activeChat.latest_path_turn_ids);
  }, [activeChat, displayedTurns]);

  const turnIndexById = useMemo(() => {
    const map = new Map<string, number>();
    if (!activeChat) return map;
    for (const turn of activeChat.all_turns) {
      map.set(turn.id, turn.turn_index);
    }
    return map;
  }, [activeChat]);

  useEffect(() => {
    const crsTitle = course?.title ? ` · ${course.title}` : '';
    document.title = activeChat
      ? `${activeChat.title}${crsTitle} · Course chats · The Reading Room`
      : `Course chats${crsTitle} · The Reading Room`;
  }, [activeChat, course?.title]);

  useEffect(() => {
    if (!courseId) return;
    routeEpochRef.current += 1;
    sendAbortRef.current?.abort();
    sendAbortRef.current = null;
    activeSendRef.current = null;
    sendingGuardRef.current = false;
    setIsSending(false);
    setProgressText('');
    setStreamingPreview('');
    setOutgoingPrompt(null);
    setModelSuggestion(null);
    setEditingTurnId(null);
    setEditDraftText('');
    setBranchSelections({});
    setStartProjectDialogOpen(false);
    setLinkProjectDialogOpen(false);
    setDialogTargetChat(null);
    setDialogError('');
    retryRequestRef.current = null;

    const controller = new AbortController();
    setLoadingWorkspace(true);
    setErrorMessage('');
    setActiveChat(null);

    void (async () => {
      try {
        const data = await apiGetCourseChatWorkspace(courseId, controller.signal);
        if (!mountedRef.current || controller.signal.aborted) return;
        setWorkspace(data);
        setDraftLevel(data.assistant.default_level);
        if (data.budget.at_limit) setBudgetPanelOpen(true);
      } catch (err) {
        if (!mountedRef.current || controller.signal.aborted) return;
        setErrorMessage(err instanceof Error ? err.message : String(err));
      } finally {
        if (mountedRef.current && !controller.signal.aborted) {
          setLoadingWorkspace(false);
        }
      }
    })();

    return () => controller.abort();
  }, [courseId]);

  useEffect(() => {
    if (!courseId) return;
    if (routeChatId && skipNextRouteLoadChatIdRef.current === routeChatId) {
      skipNextRouteLoadChatIdRef.current = null;
      return;
    }

    routeEpochRef.current += 1;
    sendAbortRef.current?.abort();
    sendAbortRef.current = null;
    activeSendRef.current = null;
    sendingGuardRef.current = false;
    setIsSending(false);
    setProgressText('');
    setStreamingPreview('');
    setOutgoingPrompt(null);
    setModelSuggestion(null);
    setEditingTurnId(null);
    setEditDraftText('');
    setBranchSelections({});
    setDeletingChatId(null);
    setRenamingChatId(null);
    setStartProjectDialogOpen(false);
    setLinkProjectDialogOpen(false);
    setDialogTargetChat(null);
    setDialogError('');
    retryRequestRef.current = null;
    stopReading(false);

    if (!routeChatId) {
      setActiveChat(null);
      setLoadingChat(false);
      return;
    }

    const controller = new AbortController();
    setLoadingChat(true);
    setErrorMessage('');
    void (async () => {
      try {
        const detail = await apiGetCourseChat(courseId, routeChatId, controller.signal);
        if (!mountedRef.current || controller.signal.aborted) return;
        setActiveChat(detail);
        setWorkspace((prev) =>
          prev ? { ...prev, chats: mergeCourseChatIntoList(prev.chats, detail) } : prev,
        );
      } catch (err) {
        if (!mountedRef.current || controller.signal.aborted) return;
        setActiveChat(null);
        setErrorMessage(err instanceof Error ? err.message : String(err));
      } finally {
        if (mountedRef.current && !controller.signal.aborted) {
          setLoadingChat(false);
        }
      }
    })();

    return () => controller.abort();
  }, [courseId, routeChatId, stopReading]);

  const applyMeterUpdate = useCallback(
    (nextMeter: AssistantBudgetMeterData, advanceEpoch = true) => {
      if (advanceEpoch) setBudgetStateEpoch((epoch) => epoch + 1);
      setWorkspace((prev) => {
        if (!prev) return prev;
        const canChat =
          prev.assistant.enabled &&
          prev.assistant.credential_present &&
          nextMeter.accepted &&
          !nextMeter.unavailable &&
          !nextMeter.at_limit &&
          !prev.chats_unavailable &&
          !prev.course.archived &&
          !prev.policy.forbid_all_ai;
        return {
          ...prev,
          budget: nextMeter,
          assistant: {
            ...prev.assistant,
            can_chat: canChat,
            blocker_reason: canChat
              ? ''
              : (nextMeter.paused_reason ?? prev.assistant.blocker_reason),
          },
        };
      });
    },
    [],
  );

  const applyPolicyUpdate = useCallback((nextPolicy: ProjectChatPolicyInfo) => {
    setWorkspace((prev) => {
      if (!prev) return prev;
      const canChat =
        prev.assistant.enabled &&
        prev.assistant.credential_present &&
        prev.budget.accepted &&
        !prev.budget.unavailable &&
        !prev.budget.at_limit &&
        !prev.chats_unavailable &&
        !prev.course.archived &&
        !nextPolicy.forbid_all_ai;
      return {
        ...prev,
        policy: nextPolicy,
        assistant: {
          ...prev.assistant,
          can_chat: canChat,
          blocker_reason: nextPolicy.forbid_all_ai
            ? (nextPolicy.forbid_all_ai_reason ?? prev.assistant.blocker_reason)
            : canChat
              ? ''
              : prev.assistant.blocker_reason,
        },
      };
    });
  }, []);

  const applyUpdatedChat = useCallback((updatedChat: CourseChatDetail, resetBranches = false) => {
    setActiveChat(updatedChat);
    if (resetBranches) setBranchSelections({});
    setWorkspace((prev) =>
      prev ? { ...prev, chats: mergeCourseChatIntoList(prev.chats, updatedChat) } : prev,
    );
  }, []);

  const focusTurnAt = useCallback(
    (index: number) => {
      if (displayedTurns.length === 0) return;
      const clamped = Math.max(0, Math.min(index, displayedTurns.length - 1));
      const targetTurn = displayedTurns[clamped];
      if (!targetTurn) return;
      activeTurnNavIndexRef.current = clamped;
      const heading = turnHeadingRefs.current.get(targetTurn.id);
      if (heading) {
        heading.focus();
        if (!prefersReducedMotion()) {
          heading.scrollIntoView({ block: 'nearest' });
        }
      }
    },
    [displayedTurns],
  );

  const focusLatestReply = useCallback(() => {
    for (let i = displayedTurns.length - 1; i >= 0; i -= 1) {
      if (displayedTurns[i]?.role === 'assistant') {
        focusTurnAt(i);
        return;
      }
    }
    if (displayedTurns.length > 0) focusTurnAt(displayedTurns.length - 1);
  }, [displayedTurns, focusTurnAt]);

  const handleStop = useCallback(() => {
    if (readAloud.status === 'playing') {
      readAloud.stopReading();
      if (!isSending) return;
    }
    if (!isSending) return;
    const active = activeSendRef.current;
    announceStatus('Stopping reply…');
    if (active) {
      void apiCancelCourseChatRequest(active.courseId, active.chatId, active.requestId).catch(
        () => {},
      );
    }
    sendAbortRef.current?.abort();
  }, [isSending, readAloud, announceStatus]);

  useEffect(() => {
    function handleWindowKeyDown(event: globalThis.KeyboardEvent) {
      if (startProjectDialogOpen || linkProjectDialogOpen) return;
      const action = matchChatShortcut(event, { isBusy: isSending });
      if (!action) return;
      event.preventDefault();
      if (action === 'latest-reply') {
        focusLatestReply();
      } else if (action === 'prev-turn') {
        if (displayedTurns.length === 0) return;
        const current =
          activeTurnNavIndexRef.current >= 0
            ? activeTurnNavIndexRef.current
            : displayedTurns.length;
        focusTurnAt(current - 1);
      } else if (action === 'next-turn') {
        if (displayedTurns.length === 0) return;
        const current = activeTurnNavIndexRef.current;
        focusTurnAt(current < 0 ? 0 : current + 1);
      } else if (action === 'focus-composer') {
        composerRef.current?.focus();
      } else if (action === 'stop') {
        handleStop();
      }
    }
    window.addEventListener('keydown', handleWindowKeyDown);
    return () => window.removeEventListener('keydown', handleWindowKeyDown);
  }, [
    isSending,
    displayedTurns.length,
    focusLatestReply,
    focusTurnAt,
    handleStop,
    startProjectDialogOpen,
    linkProjectDialogOpen,
  ]);

  function handleSelectTurnText(turn: ProjectChatTurn) {
    const container = replyBodyRefs.current.get(turn.id);
    if (!container || typeof window === 'undefined' || !window.getSelection) return;
    const selection = window.getSelection();
    if (!selection) return;
    const range = document.createRange();
    range.selectNodeContents(container);
    selection.removeAllRanges();
    selection.addRange(range);
    announceStatus(
      'Reply text selected. Press Option+Escape to speak it with macOS Speak Selection.',
    );
  }

  function handleSwitchBranch(turn: ProjectChatTurn, delta: -1 | 1) {
    if (turn.sibling_turn_ids.length <= 1) return;
    const currentPos = turn.sibling_turn_ids.indexOf(turn.id);
    if (currentPos < 0) return;
    const nextPos = currentPos + delta;
    if (nextPos < 0 || nextPos >= turn.sibling_turn_ids.length) return;
    const nextTurnId = turn.sibling_turn_ids[nextPos];
    const slotKey = branchSlotKey(turn.role, turn.parent_turn_id);
    setBranchSelections((prev) => ({ ...prev, [slotKey]: nextTurnId }));
    setEditingTurnId(null);
    setEditDraftText('');
    const kindWord = turn.role === 'user' ? 'Prompt version' : 'Assistant response';
    announceStatus(`Showing ${kindWord} ${nextPos + 1} of ${turn.sibling_turn_ids.length}.`);
    scheduleFocus(() => turnHeadingRefs.current.get(nextTurnId)?.focus());
  }

  function handleReturnToLatestPath() {
    setBranchSelections({});
    setEditingTurnId(null);
    setEditDraftText('');
    announceStatus('Returned to the latest conversation path.');
    scheduleFocus(() => focusLatestReply());
  }

  function applyChatError(err: unknown) {
    if (err instanceof ChatApiError) {
      setErrorMessage(err.message);
      if (err.recordedCourseChat) applyUpdatedChat(err.recordedCourseChat, true);
      if (err.budget) applyMeterUpdate(err.budget);
      if (err.recordedPolicy) applyPolicyUpdate(err.recordedPolicy);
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

  async function handleNewCourseChat() {
    if (!courseId || mutatingChat || isSending || sendingGuardRef.current || forbidAllAi) return;
    setMutatingChat(true);
    setErrorMessage('');
    setOutgoingPrompt(null);
    setModelSuggestion(null);
    setEditingTurnId(null);
    setEditDraftText('');
    retryRequestRef.current = null;
    try {
      const created = await apiCreateCourseChat(courseId, { level: draftLevel });
      if (!mountedRef.current || currentCourseIdRef.current !== courseId) return;
      skipNextRouteLoadChatIdRef.current = created.id;
      applyUpdatedChat(created, true);
      void navigate(
        `/courses/${encodeURIComponent(courseId)}/chat/${encodeURIComponent(created.id)}`,
        { replace: false },
      );
      announceStatus('Started a new course chat.');
      scheduleFocus(() => composerRef.current?.focus());
    } catch (err) {
      if (!mountedRef.current) return;
      setErrorMessage(err instanceof Error ? err.message : String(err));
    } finally {
      if (mountedRef.current) setMutatingChat(false);
    }
  }

  async function handleLevelChange(nextLevel: ChatLevelOptionKind) {
    if (!courseId || isSending || sendingGuardRef.current || mutatingChat || !isRouteChatReady) {
      return;
    }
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
      const updated = await apiSetCourseChatLevel(courseId, targetChatId, nextLevel);
      if (!mountedRef.current || currentCourseIdRef.current !== courseId) return;
      setWorkspace((prev) =>
        prev ? { ...prev, chats: mergeCourseChatIntoList(prev.chats, updated) } : prev,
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

  function startRename(chat: CourseChatSummary) {
    setDeletingChatId(null);
    setRenamingChatId(chat.id);
    setRenameInput(chat.title);
    scheduleFocus(() => renameInputRef.current?.focus());
  }

  async function handleRenameSubmit(event: FormEvent<HTMLFormElement>, chatId: string) {
    event.preventDefault();
    if (!courseId || mutatingChat) return;
    const trimmed = renameInput.trim();
    if (!trimmed) {
      setErrorMessage('Enter a non-empty title for this course chat.');
      return;
    }
    const reqRouteEpoch = routeEpochRef.current;
    setMutatingChat(true);
    setErrorMessage('');
    try {
      const updated = await apiRenameCourseChat(courseId, chatId, trimmed);
      if (!mountedRef.current || currentCourseIdRef.current !== courseId) return;
      setWorkspace((prev) =>
        prev ? { ...prev, chats: mergeCourseChatIntoList(prev.chats, updated) } : prev,
      );
      if (
        routeEpochRef.current === reqRouteEpoch &&
        (!currentRouteChatIdRef.current || currentRouteChatIdRef.current === chatId)
      ) {
        setActiveChat((prev) => (prev?.id === chatId ? updated : prev));
      }
      setRenamingChatId(null);
      setRenameInput('');
      announceStatus(`Renamed course chat to “${updated.title}”.`);
    } catch (err) {
      if (!mountedRef.current) return;
      if (routeEpochRef.current === reqRouteEpoch) {
        setErrorMessage(err instanceof Error ? err.message : String(err));
      }
    } finally {
      if (mountedRef.current) setMutatingChat(false);
    }
  }

  async function handleConfirmDelete(chat: CourseChatSummary) {
    if (!courseId || mutatingChat || isSending || !chat.deletable) return;
    const reqRouteEpoch = routeEpochRef.current;
    setMutatingChat(true);
    setErrorMessage('');
    try {
      const result = await apiDeleteCourseChat(courseId, chat.id, true);
      if (!mountedRef.current || currentCourseIdRef.current !== courseId) return;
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
          void navigate(
            `/courses/${encodeURIComponent(courseId)}/chat/${encodeURIComponent(nextChat.id)}`,
            { replace: true },
          );
        } else {
          setActiveChat(null);
          void navigate(`/courses/${encodeURIComponent(courseId)}/chat`, { replace: true });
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

  async function dispatchSend(
    messageText: string,
    options: {
      outgoingDecision?: OutgoingDecision;
      requestId?: string;
      replacesTurnId?: string | null;
      parentTurnId?: string | null;
    } = {},
  ) {
    if (
      !courseId ||
      sendingGuardRef.current ||
      isSending ||
      meterBusy ||
      !isRouteChatReady ||
      forbidAllAi
    ) {
      return;
    }
    const trimmed = messageText.trim();
    if (!trimmed) {
      setErrorMessage('Write a message before sending.');
      return;
    }

    sendingGuardRef.current = true;
    const mySeq = ++sendSeqRef.current;
    const sendRouteEpoch = routeEpochRef.current;
    const isEditBranch = Boolean(options.replacesTurnId);

    setIsSending(true);
    setErrorMessage('');
    setModelSuggestion(null);
    setOutgoingPrompt(null);
    setStreamingPreview('');
    setProgressText(isEditBranch ? 'Preparing edited branch…' : 'Preparing message…');

    let targetChat = activeChat;
    try {
      if (!targetChat) {
        const createdChat = await apiCreateCourseChat(courseId, { level: draftLevel });
        if (
          !mountedRef.current ||
          sendSeqRef.current !== mySeq ||
          routeEpochRef.current !== sendRouteEpoch
        ) {
          return;
        }
        targetChat = createdChat;
        skipNextRouteLoadChatIdRef.current = createdChat.id;
        applyUpdatedChat(createdChat, true);
        void navigate(
          `/courses/${encodeURIComponent(courseId)}/chat/${encodeURIComponent(createdChat.id)}`,
          { replace: true },
        );
      }

      const chatId = targetChat.id;
      const levelLabel = targetChat.level_label;
      const retrySignature = JSON.stringify([
        'course_send',
        courseId,
        chatId,
        trimmed,
        targetChat.level,
        options.replacesTurnId ?? '',
        options.parentTurnId ?? '',
      ]);
      const prevRetry =
        retryRequestRef.current && retryRequestRef.current.signature === retrySignature
          ? retryRequestRef.current
          : null;
      const effectiveOutgoingDecision: OutgoingDecision | undefined =
        options.outgoingDecision ?? prevRetry?.outgoingDecision;
      const reqId =
        options.requestId ??
        (prevRetry && prevRetry.outgoingDecision === effectiveOutgoingDecision
          ? prevRetry.requestId
          : generateChatRequestId());
      retryRequestRef.current = {
        signature: retrySignature,
        requestId: reqId,
        outgoingDecision: effectiveOutgoingDecision,
      };

      const controller = new AbortController();
      sendAbortRef.current = controller;
      activeSendRef.current = { courseId, chatId, requestId: reqId };

      setProgressText(`Waiting for Assistant (${levelLabel})…`);
      announceStatus(isEditBranch ? 'Sending edited message branch…' : 'Sending message…');

      const isCurrentSendTarget = () =>
        mountedRef.current &&
        sendSeqRef.current === mySeq &&
        routeEpochRef.current === sendRouteEpoch &&
        currentCourseIdRef.current === courseId &&
        (!currentRouteChatIdRef.current || currentRouteChatIdRef.current === chatId);

      const sendPayload = {
        message: messageText,
        level: targetChat.level,
        parent_turn_id: options.parentTurnId ?? undefined,
        replaces_turn_id: options.replacesTurnId ?? undefined,
        outgoing_decision: effectiveOutgoingDecision,
        request_id: reqId,
      };

      if (replyDelivery === 'stream') {
        let receivedReceivingAnnouncement = false;
        let sawTerminalEvent = false;
        await apiStreamCourseChatMessage(
          courseId,
          chatId,
          sendPayload,
          (ev: CourseChatStreamEvent) => {
            if (!isCurrentSendTarget()) return;
            if (ev.type === 'status') {
              setProgressText(ev.message || `Waiting for Assistant (${levelLabel})…`);
              if (ev.stage === 'declining') {
                setStreamingPreview('');
                receivedReceivingAnnouncement = false;
              } else if (ev.stage === 'receiving' && !receivedReceivingAnnouncement) {
                receivedReceivingAnnouncement = true;
                announceStatus('Receiving reply…');
              }
            } else if (ev.type === 'delta') {
              setStreamingPreview((prev) => prev + ev.text);
            } else if (ev.type === 'outgoing_check_required') {
              sawTerminalEvent = true;
              retryRequestRef.current = null;
              if (ev.policy) applyPolicyUpdate(ev.policy);
              setOutgoingPrompt({
                kind: 'send',
                message: messageText,
                replacesTurnId: options.replacesTurnId,
                parentTurnId: options.parentTurnId,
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
              applyUpdatedChat(ev.chat, true);
              if (ev.policy) applyPolicyUpdate(ev.policy);
              applyMeterUpdate(ev.budget);
              if (isEditBranch) {
                setEditingTurnId(null);
                setEditDraftText('');
              } else {
                setDraftMessage('');
              }
              setStreamingPreview('');
              activeTurnNavIndexRef.current = ev.chat.turns.length - 1;
              if (ev.assistant_turn.policy_declines.length > 0) {
                const rulesList = ev.assistant_turn.policy_declines
                  .map((d) => d.rule_label)
                  .join(', ');
                announceStatus(`Assistant declined under ${rulesList} and replied.`);
              } else {
                announceStatus('Assistant replied.');
              }
            } else if (ev.type === 'stopped') {
              sawTerminalEvent = true;
              retryRequestRef.current = null;
              applyUpdatedChat(ev.chat, true);
              if (ev.policy) applyPolicyUpdate(ev.policy);
              applyMeterUpdate(ev.budget);
              if (ev.dispatched) {
                if (isEditBranch) {
                  setEditingTurnId(null);
                  setEditDraftText('');
                } else {
                  setDraftMessage('');
                }
              }
              setStreamingPreview('');
              announceStatus(ev.message);
            } else if (ev.type === 'error') {
              sawTerminalEvent = true;
              setStreamingPreview('');
              if (ev.chat) applyUpdatedChat(ev.chat, true);
              if (ev.policy) applyPolicyUpdate(ev.policy);
              if (ev.budget) applyMeterUpdate(ev.budget);
              setErrorMessage(ev.error);
            }
          },
          controller.signal,
        );
        if (!sawTerminalEvent && isCurrentSendTarget()) {
          const refreshed = await apiGetCourseChat(courseId, chatId);
          if (isCurrentSendTarget()) applyUpdatedChat(refreshed, true);
        }
      } else {
        const result = await apiSendCourseChatMessage(
          courseId,
          chatId,
          sendPayload,
          controller.signal,
        );
        if (!isCurrentSendTarget()) return;
        if (result.policy) applyPolicyUpdate(result.policy);
        if (result.status === 'outgoing_check_required' && result.outgoing_check) {
          retryRequestRef.current = null;
          setOutgoingPrompt({
            kind: 'send',
            message: messageText,
            replacesTurnId: options.replacesTurnId,
            parentTurnId: options.parentTurnId,
            requestId: result.request_id || reqId,
            prompt: result.outgoing_check,
          });
          announceStatus(
            'Message matched a Local only source. Choose to withhold or remove matched text before sending.',
          );
          scheduleFocus(() => outgoingHeadingRef.current?.focus());
        } else if (result.status === 'completed' && result.chat) {
          retryRequestRef.current = null;
          applyUpdatedChat(result.chat, true);
          if (result.budget) applyMeterUpdate(result.budget);
          if (isEditBranch) {
            setEditingTurnId(null);
            setEditDraftText('');
          } else {
            setDraftMessage('');
          }
          activeTurnNavIndexRef.current = result.chat.turns.length - 1;
          if (result.assistant_turn && result.assistant_turn.policy_declines.length > 0) {
            const rulesList = result.assistant_turn.policy_declines
              .map((d) => d.rule_label)
              .join(', ');
            announceStatus(`Assistant declined under ${rulesList} and replied.`);
          } else {
            announceStatus('Assistant replied.');
          }
        } else if (result.status === 'stopped' && result.chat) {
          retryRequestRef.current = null;
          applyUpdatedChat(result.chat, true);
          if (result.budget) applyMeterUpdate(result.budget);
          announceStatus(result.message || 'Stopped early.');
        } else if (result.status === 'failed') {
          if (result.chat) applyUpdatedChat(result.chat, true);
          if (result.budget) applyMeterUpdate(result.budget);
          setErrorMessage(result.message || 'The course chat request failed.');
        }
      }
    } catch (err) {
      const stillOnTarget = () =>
        mountedRef.current &&
        sendSeqRef.current === mySeq &&
        routeEpochRef.current === sendRouteEpoch &&
        currentCourseIdRef.current === courseId &&
        (!targetChat ||
          !currentRouteChatIdRef.current ||
          currentRouteChatIdRef.current === targetChat.id);
      if (!stillOnTarget()) return;
      if (err instanceof DOMException && err.name === 'AbortError') {
        if (targetChat) {
          try {
            const refreshed = await apiGetCourseChat(courseId, targetChat.id);
            if (stillOnTarget()) applyUpdatedChat(refreshed, true);
          } catch {
            // Keep existing view if refresh fails.
          }
        }
        if (stillOnTarget()) {
          announceStatus('Stopped.');
        }
      } else {
        applyChatError(err);
      }
    } finally {
      if (sendSeqRef.current === mySeq) {
        sendingGuardRef.current = false;
        sendAbortRef.current = null;
        activeSendRef.current = null;
        if (mountedRef.current) {
          setIsSending(false);
          setProgressText('');
          setStreamingPreview('');
        }
      }
    }
  }

  async function dispatchRegenerate(
    turnId: string,
    options: { outgoingDecision?: OutgoingDecision; requestId?: string } = {},
  ) {
    if (
      !courseId ||
      !activeChat ||
      sendingGuardRef.current ||
      isSending ||
      meterBusy ||
      !isRouteChatReady ||
      forbidAllAi
    ) {
      return;
    }

    sendingGuardRef.current = true;
    const mySeq = ++sendSeqRef.current;
    const sendRouteEpoch = routeEpochRef.current;
    const chatId = activeChat.id;
    const levelLabel = activeChat.level_label;

    setIsSending(true);
    setErrorMessage('');
    setModelSuggestion(null);
    setOutgoingPrompt(null);
    setStreamingPreview('');
    setProgressText(`Regenerating reply (${levelLabel})…`);

    const reqId = options.requestId ?? generateChatRequestId();
    const controller = new AbortController();
    sendAbortRef.current = controller;
    activeSendRef.current = { courseId, chatId, requestId: reqId };
    announceStatus('Regenerating assistant reply…');

    const isCurrentTarget = () =>
      mountedRef.current &&
      sendSeqRef.current === mySeq &&
      routeEpochRef.current === sendRouteEpoch &&
      currentCourseIdRef.current === courseId &&
      (!currentRouteChatIdRef.current || currentRouteChatIdRef.current === chatId);

    const regenPayload = {
      turn_id: turnId,
      level: activeChat.level,
      outgoing_decision: options.outgoingDecision,
      request_id: reqId,
    };

    try {
      if (replyDelivery === 'stream') {
        let receivedReceivingAnnouncement = false;
        let sawTerminalEvent = false;
        await apiStreamCourseChatRegenerate(
          courseId,
          chatId,
          regenPayload,
          (ev: CourseChatStreamEvent) => {
            if (!isCurrentTarget()) return;
            if (ev.type === 'status') {
              setProgressText(ev.message || `Waiting for Assistant (${levelLabel})…`);
              if (ev.stage === 'declining') {
                setStreamingPreview('');
                receivedReceivingAnnouncement = false;
              } else if (ev.stage === 'receiving' && !receivedReceivingAnnouncement) {
                receivedReceivingAnnouncement = true;
                announceStatus('Receiving reply…');
              }
            } else if (ev.type === 'delta') {
              setStreamingPreview((prev) => prev + ev.text);
            } else if (ev.type === 'outgoing_check_required') {
              sawTerminalEvent = true;
              if (ev.policy) applyPolicyUpdate(ev.policy);
              setOutgoingPrompt({
                kind: 'regenerate',
                turnId,
                requestId: ev.request_id || reqId,
                prompt: ev.outgoing_check,
              });
              announceStatus(
                'History or policy matched a Local only source. Choose to withhold or remove matched text before regenerating.',
              );
              scheduleFocus(() => outgoingHeadingRef.current?.focus());
            } else if (ev.type === 'done') {
              sawTerminalEvent = true;
              applyUpdatedChat(ev.chat, true);
              if (ev.policy) applyPolicyUpdate(ev.policy);
              applyMeterUpdate(ev.budget);
              setStreamingPreview('');
              announceStatus('Assistant replied.');
            } else if (ev.type === 'stopped') {
              sawTerminalEvent = true;
              applyUpdatedChat(ev.chat, true);
              if (ev.policy) applyPolicyUpdate(ev.policy);
              applyMeterUpdate(ev.budget);
              setStreamingPreview('');
              announceStatus(ev.message);
            } else if (ev.type === 'error') {
              sawTerminalEvent = true;
              setStreamingPreview('');
              if (ev.chat) applyUpdatedChat(ev.chat, true);
              if (ev.policy) applyPolicyUpdate(ev.policy);
              if (ev.budget) applyMeterUpdate(ev.budget);
              setErrorMessage(ev.error);
            }
          },
          controller.signal,
        );
        if (!sawTerminalEvent && isCurrentTarget()) {
          const refreshed = await apiGetCourseChat(courseId, chatId);
          if (isCurrentTarget()) applyUpdatedChat(refreshed, true);
        }
      } else {
        const result = await apiRegenerateCourseChatReply(
          courseId,
          chatId,
          regenPayload,
          controller.signal,
        );
        if (!isCurrentTarget()) return;
        if (result.policy) applyPolicyUpdate(result.policy);
        if (result.status === 'outgoing_check_required' && result.outgoing_check) {
          setOutgoingPrompt({
            kind: 'regenerate',
            turnId,
            requestId: result.request_id || reqId,
            prompt: result.outgoing_check,
          });
          announceStatus(
            'History or policy matched a Local only source. Choose to withhold or remove matched text before regenerating.',
          );
          scheduleFocus(() => outgoingHeadingRef.current?.focus());
        } else if (result.status === 'completed' && result.chat) {
          applyUpdatedChat(result.chat, true);
          if (result.budget) applyMeterUpdate(result.budget);
          announceStatus('Assistant replied.');
        } else if (result.status === 'stopped' && result.chat) {
          applyUpdatedChat(result.chat, true);
          if (result.budget) applyMeterUpdate(result.budget);
          announceStatus(result.message || 'Stopped early.');
        } else if (result.status === 'failed') {
          if (result.chat) applyUpdatedChat(result.chat, true);
          if (result.budget) applyMeterUpdate(result.budget);
          setErrorMessage(result.message || 'The regenerate request failed.');
        }
      }
    } catch (err) {
      if (!isCurrentTarget()) return;
      if (err instanceof DOMException && err.name === 'AbortError') {
        try {
          const refreshed = await apiGetCourseChat(courseId, chatId);
          if (isCurrentTarget()) applyUpdatedChat(refreshed, true);
        } catch {
          // Keep existing view if refresh fails.
        }
        if (isCurrentTarget()) {
          announceStatus('Stopped.');
        }
      } else {
        applyChatError(err);
      }
    } finally {
      if (sendSeqRef.current === mySeq) {
        sendingGuardRef.current = false;
        sendAbortRef.current = null;
        activeSendRef.current = null;
        if (mountedRef.current) {
          setIsSending(false);
          setProgressText('');
          setStreamingPreview('');
        }
      }
    }
  }

  function handleComposerSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!assistant?.can_chat || isSending || meterBusy || !isRouteChatReady || forbidAllAi) return;
    const latestAssistant = [...displayedTurns].reverse().find((t) => t.role === 'assistant');
    void dispatchSend(draftMessage, {
      parentTurnId: viewingEarlierBranch ? (latestAssistant?.id ?? null) : undefined,
    });
  }

  function handleComposerKeyDown(event: KeyboardEvent<HTMLTextAreaElement>) {
    if ((event.metaKey || event.ctrlKey) && event.key === 'Enter') {
      event.preventDefault();
      if (!assistant?.can_chat || isSending || meterBusy || !isRouteChatReady || forbidAllAi) {
        return;
      }
      const latestAssistant = [...displayedTurns].reverse().find((t) => t.role === 'assistant');
      void dispatchSend(draftMessage, {
        parentTurnId: viewingEarlierBranch ? (latestAssistant?.id ?? null) : undefined,
      });
    }
  }

  async function handleStartProjectSubmit(payload: StartProjectFromChatSubmitPayload) {
    const target = dialogTargetChat;
    if (!target || !target.courseId || dialogBusy) return;
    setDialogBusy(true);
    setDialogError('');
    try {
      const result = await apiStartProjectFromCourseChat(target.courseId, target.id, {
        title: payload.title,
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
    if (!target || !target.courseId || dialogBusy) return;
    setDialogBusy(true);
    setDialogError('');
    try {
      const result = await apiLinkCourseChatToProject(target.courseId, target.id, {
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

  const activeLevelOption = assistant?.level_options.find((item) => item.level === currentLevel);
  const carefulOption = assistant?.level_options.find((item) => item.level === 'careful');
  const isSideBySide = layout === 'side-by-side';
  const retention = course?.retention ?? null;

  const chatListContent = (
    <div className="chat-list-panel">
      <div className="chat-list-header">
        <h2>Course chats</h2>
      </div>
      {workspace?.chats_unavailable ? (
        <p className="notice review-error">
          <strong>Course chat storage unavailable:</strong> {workspace.chats_error}
        </p>
      ) : chats.length === 0 ? (
        <p className="hint">
          No unlinked course chats yet. Send a message below or choose New course chat to begin.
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
                    to={`/courses/${encodeURIComponent(courseId)}/chat/${encodeURIComponent(chat.id)}`}
                    className="chat-list-link"
                    aria-current={isSelected ? 'page' : undefined}
                  >
                    <span className="chat-list-title">{chat.title}</span>
                    <span className="chat-list-meta">
                      {chat.level_label} · {chat.turn_count}{' '}
                      {chat.turn_count === 1 ? 'turn' : 'turns'}
                      {chat.branch_count > 0 &&
                        ` · ${chat.branch_count} ${chat.branch_count === 1 ? 'branch' : 'branches'}`}
                      {' · '}
                      {formatTurnTime(chat.updated_at)}
                    </span>
                  </Link>
                  <div className="chat-list-item-actions">
                    <button
                      type="button"
                      className="secondary chat-compact-button"
                      aria-label={`Rename ${disambiguated}`}
                      disabled={mutatingChat || isSending || Boolean(course?.archived)}
                      onClick={() => startRename(chat)}
                    >
                      Rename
                    </button>
                    {chat.deletable ? (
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
                    ) : (
                      <span
                        className="chat-record-lock-note"
                        title={
                          chat.delete_blocked_reason ||
                          'Protected from deletion until this course’s retention period ends.'
                        }
                      >
                        Protected
                      </span>
                    )}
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

                {isDeleting && chat.deletable && (
                  <div
                    className="chat-delete-confirm"
                    role="region"
                    aria-label={`Confirm deletion of ${disambiguated}`}
                  >
                    <p>
                      <strong>Delete course chat “{chat.title}”?</strong> This course’s retention
                      period has ended. Deleting permanently removes all turns in this unlinked
                      course chat from this computer.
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

      {linkedChats.length > 0 && (
        <div className="chat-linked-section">
          <h3>Linked to projects ({linkedChats.length})</h3>
          <ul className="chat-list chat-linked-list">
            {linkedChats.map((item) => (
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
      <div className="visually-hidden" role="status" aria-live="polite" aria-atomic="true">
        {statusAnnouncement}
      </div>

      <nav className="breadcrumb" aria-label="Breadcrumb">
        <Link to="/projects">Courses &amp; projects</Link>
        {' / '}
        <Link to={`/courses/${encodeURIComponent(courseId)}`}>{course?.title ?? 'Course'}</Link>
        {' / '}
        <span aria-current="page">Course chats</span>
      </nav>

      <header className="chat-header">
        <div className="chat-header-row">
          <h1>{course ? `Course chats — ${course.title}` : 'Course chats'}</h1>
          <button
            ref={newChatButtonRef}
            type="button"
            className="secondary"
            disabled={mutatingChat || isSending || Boolean(course?.archived) || forbidAllAi}
            onClick={() => void handleNewCourseChat()}
          >
            New course chat
          </button>
        </div>

        {retention && (
          <section
            className={`notice chat-retention-notice ${
              retention.deletion_blocked
                ? 'chat-retention-notice--protected'
                : 'chat-retention-notice--elapsed'
            }`}
            aria-label="Course retention protection"
          >
            <p>
              <strong>
                {retention.deletion_blocked
                  ? 'Protected by course retention.'
                  : 'Course retention period ended.'}
              </strong>{' '}
              {retention.status_summary}
            </p>
            <p className="hint chat-scope-links">
              <Link to={`/courses/${encodeURIComponent(courseId)}`}>
                Open course details &amp; retention date
              </Link>
              {' · '}
              <Link to="/chat">Switch to Private chat</Link>
            </p>
          </section>
        )}

        {policy && (
          <section
            className={`chat-policy-header${
              policy.forbid_all_ai ? ' notice chat-policy-header--forbidden' : ''
            }`}
            aria-labelledby="course-chat-policy-heading"
          >
            <div className="chat-policy-header-row">
              <h2 id="course-chat-policy-heading">
                {policy.forbid_all_ai
                  ? 'Assistant chat unavailable — No AI assistance permitted'
                  : 'Course chat activity rules'}
              </h2>
              <span
                className={`chat-policy-enforcement-badge ${
                  policy.forbid_all_ai
                    ? 'chat-policy-enforcement-badge--code'
                    : 'chat-policy-enforcement-badge--instruction'
                }`}
              >
                {policy.forbid_all_ai
                  ? policy.tool_rule_enforcement_label
                  : policy.activity_rule_enforcement_label}
              </span>
            </div>

            {policy.forbid_all_ai ? (
              <>
                <p>
                  {policy.forbid_all_ai_reason ??
                    'Assistant chat is unavailable because this course sets forbid_all_ai.'}
                </p>
                <p className="hint">
                  Sending messages, editing prompts, and regenerating replies are blocked in code
                  while <code>forbid_all_ai</code> is active. Existing course chats stay readable
                  below.
                </p>
              </>
            ) : (
              <>
                <p className="hint chat-policy-intro">
                  These four activity rules are{' '}
                  <strong>{policy.activity_rule_enforcement_label.toLowerCase()}</strong> in this
                  course chat. Changing a rule on the course page applies to the next turn.
                </p>
                <ul className="chat-policy-rules-list" aria-label="Effective course activity rules">
                  {policy.activity_rules.map((rule) => (
                    <li
                      key={rule.key}
                      className={`chat-policy-rule-item ${
                        rule.allowed
                          ? 'chat-policy-rule-item--allowed'
                          : 'chat-policy-rule-item--disallowed'
                      }`}
                    >
                      <span className="chat-policy-rule-name">{rule.label}</span>
                      <span className="chat-policy-rule-meta">
                        <span
                          className={`chat-policy-status-pill ${
                            rule.allowed
                              ? 'chat-policy-status-pill--allowed'
                              : 'chat-policy-status-pill--disallowed'
                          }`}
                        >
                          {rule.allowed ? 'Allowed' : 'Not allowed'}
                        </span>
                        <span className="chat-policy-rule-source">Source: {rule.source_label}</span>
                      </span>
                    </li>
                  ))}
                </ul>
              </>
            )}

            {policy.syllabus_ai_statement && (
              <details className="chat-policy-statement">
                <summary>Course syllabus AI statement</summary>
                <blockquote className="chat-policy-statement-body">
                  {renderSelectableParagraphs(policy.syllabus_ai_statement)}
                </blockquote>
              </details>
            )}
          </section>
        )}

        <p className="hint chat-scope-links">
          {assistant && (
            <>
              Provider: <strong>{assistant.provider_display_name}</strong> · Course instructions:{' '}
              <code>{assistant.instruction_version}</code> ·{' '}
            </>
          )}
          <Link to="/settings/ai">AI assistant settings</Link>
        </p>
      </header>

      <div className="live-region" role="alert" aria-atomic="true">
        {errorMessage && (
          <div className="notice review-error chat-error-banner">
            <p>{errorMessage}</p>
            {modelSuggestion && (
              <div className="chat-inline-actions">
                <button
                  type="button"
                  onClick={() => void handleLevelChange(modelSuggestion.level)}
                  disabled={isSending || mutatingChat || Boolean(course?.archived)}
                >
                  Switch this chat to {modelSuggestion.label}
                </button>
              </div>
            )}
          </div>
        )}
      </div>

      {loadingWorkspace && !workspace ? (
        <p className="hint">Opening course chats…</p>
      ) : (
        <>
          <section className="chat-controls-bar" aria-label="Chat view and model controls">
            <div className="chat-control-group">
              <label htmlFor={levelSelectId}>Model level for this chat</label>
              <select
                id={levelSelectId}
                value={currentLevel}
                disabled={
                  isSending ||
                  mutatingChat ||
                  !assistant ||
                  !isRouteChatReady ||
                  Boolean(course?.archived) ||
                  forbidAllAi
                }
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

          {assistant && !assistant.can_chat && assistant.blocker_reason && !forbidAllAi && (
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

          <div
            className={`chat-workspace-grid${isSideBySide ? ' chat-workspace-grid--split' : ''}`}
          >
            {isSideBySide ? (
              <aside className="chat-sidebar" aria-label="Course chats">
                {chatListContent}
              </aside>
            ) : (
              <details
                className="chat-list-disclosure"
                open={chatListOpen}
                onToggle={(event) => setChatListOpen(event.currentTarget.open)}
              >
                <summary>
                  Course chats ({chats.length}
                  {linkedChats.length > 0 ? `, ${linkedChats.length} linked` : ''})
                  {activeChat ? ` · Active: ${activeChat.title}` : ''}
                </summary>
                {chatListContent}
              </details>
            )}

            <div className="chat-main-column">
              <section className="chat-transcript-section" aria-label="Conversation">
                <div className="chat-transcript-header">
                  <h2>{activeChat ? activeChat.title : 'Start a course chat'}</h2>
                  <div className="chat-transcript-actions">
                    {activeChat && !course?.archived && (
                      <>
                        <button
                          ref={startProjectTriggerRef}
                          type="button"
                          className="secondary chat-compact-button"
                          disabled={isSending || mutatingChat || dialogBusy || !isRouteChatReady}
                          onClick={() => {
                            if (!activeChat || !courseId || !isRouteChatReady) return;
                            setDialogError('');
                            setDialogTargetChat({
                              id: activeChat.id,
                              courseId,
                              title: activeChat.title,
                              turnCount: activeChat.turn_count,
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
                          disabled={isSending || mutatingChat || dialogBusy || !isRouteChatReady}
                          onClick={() => {
                            if (!activeChat || !courseId || !isRouteChatReady) return;
                            setDialogError('');
                            setDialogTargetChat({
                              id: activeChat.id,
                              courseId,
                              title: activeChat.title,
                              turnCount: activeChat.turn_count,
                            });
                            setLinkProjectDialogOpen(true);
                          }}
                        >
                          Link to a project…
                        </button>
                      </>
                    )}
                    {displayedTurns.length > 0 && (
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

                {viewingEarlierBranch && (
                  <div
                    className="notice chat-branch-banner"
                    role="region"
                    aria-label="Earlier branch notice"
                  >
                    <p>
                      <strong>Viewing an earlier branch.</strong> Earlier prompts and responses stay
                      preserved in this course chat.
                    </p>
                    <button
                      type="button"
                      className="secondary chat-compact-button"
                      onClick={handleReturnToLatestPath}
                    >
                      Return to latest path
                    </button>
                  </div>
                )}

                {loadingChat ? (
                  <p className="hint">Loading conversation…</p>
                ) : displayedTurns.length === 0 && !streamingPreview ? (
                  <p className="hint">
                    Ask a question about this course below. Course chats follow this course’s AI
                    policy and activity rules, stay protected from deletion until the course’s
                    retention period ends, and can be linked whole into a project later.
                  </p>
                ) : (
                  <div className="chat-turns-list">
                    {displayedTurns.map((turn, idx) => {
                      const headingText = formatTurnHeading(turn);
                      const headingId = `course-turn-heading-${turn.id}`;
                      const costNote = formatCostBasisNote(turn);
                      const outgoingNote = formatOutgoingTurnNote(turn);
                      const isReadingThis = readAloud.activeTurnId === turn.id;
                      const isEditingThis = editingTurnId === turn.id;
                      const hasContent = turn.content.trim().length > 0;
                      const replacedTurnNum = turn.replaces_turn_id
                        ? turnIndexById.get(turn.replaces_turn_id)
                        : undefined;
                      const regeneratedTurnNum = turn.regenerates_turn_id
                        ? turnIndexById.get(turn.regenerates_turn_id)
                        : undefined;

                      return (
                        <section
                          key={turn.id}
                          className={`chat-turn chat-turn--${turn.role}${
                            turn.status === 'stopped' ? ' chat-turn--stopped' : ''
                          }${
                            turn.status === 'failed' || turn.status === 'interrupted'
                              ? ' chat-turn--failed'
                              : ''
                          }`}
                          aria-labelledby={headingId}
                          data-turn-index={idx}
                        >
                          <div className="chat-turn-header-row">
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

                            {turn.branch_count > 1 && (
                              <div
                                className="chat-branch-nav"
                                role="group"
                                aria-label={
                                  turn.role === 'user'
                                    ? `Prompt versions for ${headingText}`
                                    : `Assistant responses for ${headingText}`
                                }
                              >
                                <button
                                  type="button"
                                  className="secondary chat-compact-button"
                                  disabled={turn.branch_index <= 1 || isSending}
                                  aria-label={
                                    turn.role === 'user'
                                      ? 'Previous prompt version'
                                      : 'Previous assistant response'
                                  }
                                  onClick={() => handleSwitchBranch(turn, -1)}
                                >
                                  Previous
                                </button>
                                <span className="chat-branch-counter">
                                  {turn.role === 'user' ? 'Version' : 'Response'}{' '}
                                  {turn.branch_index} of {turn.branch_count}
                                </span>
                                <button
                                  type="button"
                                  className="secondary chat-compact-button"
                                  disabled={turn.branch_index >= turn.branch_count || isSending}
                                  aria-label={
                                    turn.role === 'user'
                                      ? 'Next prompt version'
                                      : 'Next assistant response'
                                  }
                                  onClick={() => handleSwitchBranch(turn, 1)}
                                >
                                  Next
                                </button>
                              </div>
                            )}
                          </div>

                          {turn.role === 'assistant' && turn.policy_declines.length > 0 && (
                            <div
                              className="chat-decline-notices"
                              role="region"
                              aria-label={`Course policy ${
                                turn.policy_declines.length === 1 ? 'decline' : 'declines'
                              } for ${headingText}`}
                            >
                              {turn.policy_declines.map((decline, decIdx) => (
                                <div
                                  key={`${decline.rule}-${decIdx}`}
                                  className="notice chat-decline-notice"
                                >
                                  <p>
                                    <strong>Course policy decline:</strong> {decline.rule_label} (
                                    <code>{decline.rule}</code> · Source:{' '}
                                    {decline.policy_source_label} · {decline.enforcement_label})
                                  </p>
                                  <p className="hint">
                                    {decline.reason}
                                    {decline.syllabus_statement_quoted
                                      ? ' · Course syllabus AI statement quoted.'
                                      : ''}
                                  </p>
                                </div>
                              ))}
                            </div>
                          )}

                          <div
                            className="chat-turn-body"
                            ref={(el) => {
                              if (el) replyBodyRefs.current.set(turn.id, el);
                              else replyBodyRefs.current.delete(turn.id);
                            }}
                          >
                            {hasContent ? (
                              renderSelectableParagraphs(turn.content)
                            ) : (
                              <p className="chat-turn-no-reply">
                                <strong>No reply received.</strong>{' '}
                                {turn.status_reason || 'The request did not produce a reply.'}
                              </p>
                            )}
                          </div>

                          <p className="hint chat-turn-meta">
                            Turn #{turn.turn_index} · {formatProviderName(turn.provider)} ·{' '}
                            <code>{turn.model}</code>
                            {replacedTurnNum !== undefined &&
                              ` · Edited branch of Turn #${replacedTurnNum}`}
                            {regeneratedTurnNum !== undefined &&
                              ` · Regenerated from Turn #${regeneratedTurnNum}`}
                            {costNote && ` · ${costNote}`}
                            {outgoingNote && ` · ${outgoingNote}`}
                          </p>

                          <div className="chat-turn-actions">
                            {turn.role === 'user' && !course?.archived && !forbidAllAi && (
                              <>
                                <button
                                  ref={(el) => {
                                    if (el) editTriggerRefs.current.set(turn.id, el);
                                    else editTriggerRefs.current.delete(turn.id);
                                  }}
                                  type="button"
                                  className="secondary chat-compact-button"
                                  disabled={isSending || meterBusy || !assistant?.can_chat}
                                  onClick={() => {
                                    setEditingTurnId(turn.id);
                                    setEditDraftText(turn.content);
                                    scheduleFocus(() => editTextareaRef.current?.focus());
                                  }}
                                >
                                  Edit and resend
                                </button>
                                {!turn.has_assistant_reply && (
                                  <button
                                    type="button"
                                    className="secondary chat-compact-button"
                                    disabled={isSending || meterBusy || !assistant?.can_chat}
                                    onClick={() => void dispatchRegenerate(turn.id)}
                                  >
                                    Retry reply
                                  </button>
                                )}
                              </>
                            )}
                            {turn.role === 'assistant' && (
                              <>
                                {!course?.archived && !forbidAllAi && (
                                  <button
                                    type="button"
                                    className="secondary chat-compact-button"
                                    disabled={isSending || meterBusy || !assistant?.can_chat}
                                    onClick={() => void dispatchRegenerate(turn.id)}
                                  >
                                    Regenerate
                                  </button>
                                )}
                                {hasContent && (
                                  <>
                                    <button
                                      type="button"
                                      className="secondary chat-compact-button"
                                      onClick={() => handleSelectTurnText(turn)}
                                    >
                                      Select reply
                                    </button>
                                    {readAloud.speechSupported && (
                                      <button
                                        type="button"
                                        className="secondary chat-compact-button"
                                        aria-pressed={
                                          isReadingThis && readAloud.status === 'playing'
                                        }
                                        onClick={() =>
                                          isReadingThis && readAloud.status === 'playing'
                                            ? readAloud.stopReading()
                                            : readAloud.readReply(turn.id, turn.content, {
                                                isLocalOnly: turn.has_restored_withheld,
                                              })
                                        }
                                      >
                                        {isReadingThis && readAloud.status === 'playing'
                                          ? 'Stop reading aloud'
                                          : 'Read aloud'}
                                      </button>
                                    )}
                                  </>
                                )}
                              </>
                            )}
                          </div>

                          {isEditingThis && (
                            <form
                              className="chat-edit-branch-form"
                              onSubmit={(event) => {
                                event.preventDefault();
                                void dispatchSend(editDraftText, {
                                  replacesTurnId: turn.id,
                                  parentTurnId: turn.parent_turn_id,
                                });
                              }}
                            >
                              <label htmlFor={`course-edit-${turn.id}`}>
                                Edit prompt (creates a new branch; original turn stays preserved)
                              </label>
                              <textarea
                                ref={editTextareaRef}
                                id={`course-edit-${turn.id}`}
                                rows={3}
                                value={editDraftText}
                                disabled={isSending}
                                onChange={(event) => setEditDraftText(event.target.value)}
                              />
                              <div className="chat-inline-actions">
                                <button type="submit" disabled={isSending || !editDraftText.trim()}>
                                  Send edited branch
                                </button>
                                <button
                                  type="button"
                                  className="secondary"
                                  onClick={() => {
                                    setEditingTurnId(null);
                                    setEditDraftText('');
                                    scheduleFocus(() =>
                                      editTriggerRefs.current.get(turn.id)?.focus(),
                                    );
                                  }}
                                >
                                  Cancel edit
                                </button>
                              </div>
                            </form>
                          )}
                        </section>
                      );
                    })}
                  </div>
                )}

                {streamingPreview && (
                  <section
                    className="chat-turn chat-turn--assistant chat-turn--streaming"
                    aria-label="Streaming reply preview"
                  >
                    <h3>Assistant (receiving…)</h3>
                    <div className="chat-turn-body">
                      {renderSelectableParagraphs(streamingPreview)}
                    </div>
                  </section>
                )}

                {isSending && (
                  <div className="chat-progress-bar">
                    <span className="hint">{progressText || 'Waiting for Assistant…'}</span>
                    <button
                      type="button"
                      className="secondary chat-compact-button"
                      onClick={handleStop}
                    >
                      Stop
                    </button>
                  </div>
                )}

                {outgoingPrompt && (
                  <section
                    className="notice chat-outgoing-prompt"
                    aria-labelledby="course-outgoing-prompt-heading"
                  >
                    <h3 id="course-outgoing-prompt-heading" ref={outgoingHeadingRef} tabIndex={-1}>
                      Local only wording detected ({outgoingPrompt.prompt.match_count}{' '}
                      {outgoingPrompt.prompt.match_count === 1 ? 'match' : 'matches'})
                    </h3>
                    <p>{outgoingPrompt.prompt.scope_note}</p>
                    <p className="hint">
                      Matched Local only quotations cannot be sent as-is. Withholding replaces
                      matched text with numbered placeholders before sending and restores it locally
                      for you.
                    </p>
                    <div className="chat-inline-actions">
                      <button
                        type="button"
                        disabled={isSending}
                        onClick={() => {
                          const pending = outgoingPrompt;
                          setOutgoingPrompt(null);
                          if (pending.kind === 'send') {
                            void dispatchSend(pending.message, {
                              outgoingDecision: 'withhold',
                              requestId: pending.requestId,
                              replacesTurnId: pending.replacesTurnId,
                              parentTurnId: pending.parentTurnId,
                            });
                          } else {
                            void dispatchRegenerate(pending.turnId, {
                              outgoingDecision: 'withhold',
                              requestId: pending.requestId,
                            });
                          }
                        }}
                      >
                        Withhold with placeholders and send
                      </button>
                      <button
                        type="button"
                        className="secondary"
                        disabled={isSending}
                        onClick={() => {
                          const pending = outgoingPrompt;
                          setOutgoingPrompt(null);
                          if (pending.kind === 'send') {
                            void dispatchSend(pending.message, {
                              outgoingDecision: 'remove',
                              requestId: pending.requestId,
                              replacesTurnId: pending.replacesTurnId,
                              parentTurnId: pending.parentTurnId,
                            });
                          } else {
                            void dispatchRegenerate(pending.turnId, {
                              outgoingDecision: 'remove',
                              requestId: pending.requestId,
                            });
                          }
                        }}
                      >
                        Remove matched text and send
                      </button>
                      <button
                        type="button"
                        className="secondary"
                        onClick={() => {
                          setOutgoingPrompt(null);
                          announceStatus('Cancelled sending.');
                          scheduleFocus(() => composerRef.current?.focus());
                        }}
                      >
                        Cancel
                      </button>
                    </div>
                  </section>
                )}

                <form className="chat-composer" onSubmit={handleComposerSubmit}>
                  <label htmlFor={composerId}>Message for course chat</label>
                  <textarea
                    ref={composerRef}
                    id={composerId}
                    rows={4}
                    value={draftMessage}
                    disabled={
                      !assistant?.can_chat ||
                      isSending ||
                      meterBusy ||
                      !isRouteChatReady ||
                      Boolean(course?.archived) ||
                      forbidAllAi
                    }
                    placeholder={
                      forbidAllAi
                        ? 'AI chat is disabled by this course’s policy.'
                        : course?.archived
                          ? 'Restore this course before sending messages.'
                          : 'Ask a course question… (Command+Return to send)'
                    }
                    onChange={(event) => setDraftMessage(event.target.value)}
                    onKeyDown={handleComposerKeyDown}
                  />
                  <div className="chat-composer-actions">
                    <button
                      type="submit"
                      disabled={
                        !assistant?.can_chat ||
                        isSending ||
                        meterBusy ||
                        !isRouteChatReady ||
                        !draftMessage.trim() ||
                        Boolean(course?.archived) ||
                        forbidAllAi
                      }
                    >
                      {isSending ? 'Sending…' : 'Send'}
                    </button>
                    {isSending && (
                      <button type="button" className="secondary" onClick={handleStop}>
                        Stop
                      </button>
                    )}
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
            sourceKind="course"
            chatTitle={dialogTargetChat?.title ?? activeChat?.title ?? ''}
            turnCount={dialogTargetChat?.turnCount ?? activeChat?.turn_count ?? 0}
            courseTitle={course?.title}
            busy={dialogBusy}
            errorMessage={dialogError}
            returnFocusRef={startProjectTriggerRef}
            onClose={() => {
              setStartProjectDialogOpen(false);
              setDialogTargetChat(null);
              setDialogError('');
              announceStatus('Cancelled starting a project from this chat.');
            }}
            onSubmit={handleStartProjectSubmit}
          />
          <LinkChatToProjectDialog
            open={linkProjectDialogOpen}
            sourceKind="course"
            chatTitle={dialogTargetChat?.title ?? activeChat?.title ?? ''}
            turnCount={dialogTargetChat?.turnCount ?? activeChat?.turn_count ?? 0}
            courseTitle={course?.title}
            projects={courseProjects}
            busy={dialogBusy}
            errorMessage={dialogError}
            returnFocusRef={linkProjectTriggerRef}
            onClose={() => {
              setLinkProjectDialogOpen(false);
              setDialogTargetChat(null);
              setDialogError('');
              announceStatus('Cancelled linking this chat to a project.');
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
