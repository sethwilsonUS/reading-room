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
  apiCancelProjectChatRequest,
  apiConfirmProjectChatSuggestion,
  apiCreateProjectChat,
  apiDeleteProjectChat,
  apiDismissProjectChatSuggestion,
  apiGetProjectChat,
  apiGetProjectChatWorkspace,
  apiRenameProjectChat,
  apiSetProjectChatLevel,
  apiStreamContinueProjectChat,
  apiStreamProjectChatMessage,
  apiStreamProjectChatRegenerate,
  mergeSuggestionDecisionIntoProjectChat,
  type ChatContinueAction,
  type ChatLevelOptionKind,
  type ChatOutgoingPrompt,
  type ChatSelectionSuggestion,
  type OutgoingDecision,
  type ProjectChatDetail,
  type ProjectChatPolicyInfo,
  type ProjectChatStreamEvent,
  type ProjectChatSummary,
  type ProjectChatTurn,
  type ProjectChatWorkspaceData,
} from '../chatApi';
import { branchSlotKey, isSameTurnPath, resolveProjectBranchPath } from '../chatBranchPath';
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
  if (turn.role === 'user') {
    return `You, ${when}`;
  }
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

function formatOutgoingTurnNote(turn: ProjectChatTurn): string {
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

function formatStatusLabel(turn: ProjectChatTurn): string {
  if (turn.status === 'failed') return 'Request failed (no reply received)';
  if (turn.status === 'interrupted') return 'Request interrupted before reply';
  if (turn.status === 'stopped') {
    return turn.reply_received ? 'Stopped early (partial reply)' : 'Stopped before a reply arrived';
  }
  return '';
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

function mergeProjectChatIntoList(
  list: ProjectChatSummary[],
  updated: ProjectChatDetail,
): ProjectChatSummary[] {
  const summary: ProjectChatSummary = {
    id: updated.id,
    home_kind: 'project',
    origin_home_kind: updated.origin_home_kind,
    project_id: updated.project_id,
    linked_from_course_id: updated.linked_from_course_id,
    linked_from_course_title: updated.linked_from_course_title,
    linked_at: updated.linked_at,
    link_entry_id: updated.link_entry_id,
    started_project_from_chat: updated.started_project_from_chat,
    title: updated.title,
    title_custom: updated.title_custom,
    level: updated.level,
    level_label: updated.level_label,
    turn_count: updated.turn_count,
    latest_path_turn_count: updated.latest_path_turn_count,
    recorded_turn_count: updated.recorded_turn_count,
    branch_count: updated.branch_count,
    work_record_enabled: updated.work_record_enabled,
    belongs_to_work_record: updated.belongs_to_work_record,
    deletable: updated.deletable,
    delete_blocked_reason: updated.delete_blocked_reason,
    created_at: updated.created_at,
    updated_at: updated.updated_at,
  };
  const filtered = list.filter((item) => item.id !== updated.id);
  return [summary, ...filtered].sort((a, b) => b.updated_at.localeCompare(a.updated_at));
}

function mergeProjectSuggestionChatIntoList(
  list: ProjectChatSummary[],
  updated: ProjectChatDetail,
): ProjectChatSummary[] {
  const existing = list.find((item) => item.id === updated.id);
  if (!existing) return mergeProjectChatIntoList(list, updated);
  const nextBelongs = existing.belongs_to_work_record || updated.belongs_to_work_record;
  const nextDeletable = existing.deletable && updated.deletable;
  const nextSummary: ProjectChatSummary = {
    ...existing,
    belongs_to_work_record: nextBelongs,
    deletable: nextDeletable,
    delete_blocked_reason: nextDeletable
      ? ''
      : existing.delete_blocked_reason || updated.delete_blocked_reason,
    updated_at: updated.updated_at > existing.updated_at ? updated.updated_at : existing.updated_at,
  };
  const filtered = list.filter((item) => item.id !== updated.id);
  return [nextSummary, ...filtered].sort((a, b) => b.updated_at.localeCompare(a.updated_at));
}

function chatLabelDisambiguator(chat: ProjectChatSummary, allChats: ProjectChatSummary[]): string {
  const duplicateCount = allChats.filter((item) => item.title === chat.title).length;
  if (duplicateCount <= 1) return chat.title;
  return `${chat.title} (${chat.id.slice(-6)})`;
}

interface ModelSuggestion {
  level: ChatLevelOptionKind;
  modelId: string;
  label: string;
}

type PendingOutgoingPrompt =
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
      targetTurnId: string;
      requestId: string;
      prompt: ChatOutgoingPrompt;
    };

export function ProjectChatPage() {
  const { projectId, chatId: routeChatId } = useParams<{
    projectId: string;
    chatId?: string;
  }>();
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

  const [workspace, setWorkspace] = useState<ProjectChatWorkspaceData | null>(null);
  const [activeChat, setActiveChat] = useState<ProjectChatDetail | null>(null);
  const [branchSelections, setBranchSelections] = useState<Record<string, string>>({});
  const [draftLevel, setDraftLevel] = useState<ChatLevelOptionKind>('everyday');
  const [loadingWorkspace, setLoadingWorkspace] = useState(true);
  const [loadingChat, setLoadingChat] = useState(false);

  const [draftMessage, setDraftMessage] = useState('');
  const [editingTurnId, setEditingTurnId] = useState<string | null>(null);
  const [editDraftText, setEditDraftText] = useState('');
  const [isSending, setIsSending] = useState(false);
  const [progressText, setProgressText] = useState('');
  const [liveToolSteps, setLiveToolSteps] = useState<
    Array<{ stepNumber: number; message: string; summary?: string; status?: string }>
  >([]);
  const [streamingPreview, setStreamingPreview] = useState('');

  const [outgoingPrompt, setOutgoingPrompt] = useState<PendingOutgoingPrompt | null>(null);
  const [modelSuggestion, setModelSuggestion] = useState<ModelSuggestion | null>(null);
  const [budgetPanelOpen, setBudgetPanelOpen] = useState(false);
  const [chatListOpen, setChatListOpen] = useState(true);

  const [renamingChatId, setRenamingChatId] = useState<string | null>(null);
  const [renameInput, setRenameInput] = useState('');
  const [deletingChatId, setDeletingChatId] = useState<string | null>(null);
  const [mutatingChat, setMutatingChat] = useState(false);
  const [meterBusy, setMeterBusy] = useState(false);
  const [budgetStateEpoch, setBudgetStateEpoch] = useState(0);

  const [statusAnnouncement, setStatusAnnouncement] = useState('');
  const [errorMessage, setErrorMessage] = useState('');

  const mountedRef = useRef(false);
  const workspaceLoadedProjectRef = useRef<string | null>(null);
  const statusTimerRef = useRef<number | null>(null);
  const focusTimerRef = useRef<number | null>(null);
  const loadAbortRef = useRef<AbortController | null>(null);
  const sendAbortRef = useRef<AbortController | null>(null);
  const activeSendRef = useRef<{ projectId: string; chatId: string; requestId: string } | null>(
    null,
  );
  const loadSeqRef = useRef(0);
  const sendSeqRef = useRef(0);
  const sendingGuardRef = useRef(false);
  const routeEpochRef = useRef(0);
  const currentProjectIdRef = useRef<string | undefined>(projectId);
  currentProjectIdRef.current = projectId;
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
  const editTextareaRef = useRef<HTMLTextAreaElement | null>(null);
  const newChatButtonRef = useRef<HTMLButtonElement | null>(null);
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

  const [pendingSuggestionIds, setPendingSuggestionIds] = useState<Set<string>>(() => new Set());
  const suggestionPendingRef = useRef<Set<string>>(new Set());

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

  const announcedLinkKeyRef = useRef<string>('');
  useEffect(() => {
    const rawState: unknown = location.state;
    if (
      rawState &&
      typeof rawState === 'object' &&
      'linkAnnouncement' in rawState &&
      typeof rawState.linkAnnouncement === 'string' &&
      rawState.linkAnnouncement.trim() &&
      announcedLinkKeyRef.current !== location.key
    ) {
      announcedLinkKeyRef.current = location.key;
      announceStatus(rawState.linkAnnouncement);
    }
  }, [location.key, location.state, announceStatus]);

  const readAloud = useChatReadAloud(announceStatus);

  const handleConfirmSuggestion = useCallback(
    async (sugg: ChatSelectionSuggestion) => {
      const targetProjectId = projectId ?? sugg.project_id;
      const targetChatId = activeChatIdRef.current ?? sugg.chat_id;
      if (!targetProjectId || !targetChatId || suggestionPendingRef.current.has(sugg.id)) return;
      const isStillSameProject = () =>
        mountedRef.current && currentProjectIdRef.current === targetProjectId;
      const isStillViewingTarget = () =>
        isStillSameProject() &&
        (currentRouteChatIdRef.current === targetChatId ||
          (!currentRouteChatIdRef.current && activeChatIdRef.current === targetChatId));
      suggestionPendingRef.current.add(sugg.id);
      setPendingSuggestionIds(new Set(suggestionPendingRef.current));
      setErrorMessage('');
      announceStatus(`Saving suggested selection from ${sugg.work_title || sugg.work_id}…`);
      try {
        const result = await apiConfirmProjectChatSuggestion(
          targetProjectId,
          targetChatId,
          sugg.id,
        );
        if (!isStillSameProject()) return;
        setWorkspace((prev) => {
          if (!prev) return prev;
          const decisionSeq = result.suggestion.decision_work_record_seq;
          const recordedDecision = prev.project.work_record_enabled && decisionSeq !== null;
          const nextCount = recordedDecision
            ? Math.max(prev.project.work_record_entry_count, decisionSeq)
            : prev.project.work_record_entry_count;
          return {
            ...prev,
            project: recordedDecision
              ? {
                  ...prev.project,
                  work_record_entry_count: nextCount,
                  work_record_status: nextCount > 0 ? 'verified' : prev.project.work_record_status,
                }
              : prev.project,
            chats: mergeProjectSuggestionChatIntoList(prev.chats, result.chat),
            active_chat:
              prev.active_chat && prev.active_chat.id === targetChatId
                ? mergeSuggestionDecisionIntoProjectChat(
                    prev.active_chat,
                    result.suggestion,
                    result.chat,
                  )
                : prev.active_chat,
          };
        });
        if (isStillViewingTarget()) {
          setActiveChat((prev) =>
            prev && prev.id === targetChatId
              ? mergeSuggestionDecisionIntoProjectChat(prev, result.suggestion, result.chat)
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
    [announceStatus, projectId],
  );

  const handleDismissSuggestion = useCallback(
    async (sugg: ChatSelectionSuggestion) => {
      const targetProjectId = projectId ?? sugg.project_id;
      const targetChatId = activeChatIdRef.current ?? sugg.chat_id;
      if (!targetProjectId || !targetChatId || suggestionPendingRef.current.has(sugg.id)) return;
      const isStillSameProject = () =>
        mountedRef.current && currentProjectIdRef.current === targetProjectId;
      const isStillViewingTarget = () =>
        isStillSameProject() &&
        (currentRouteChatIdRef.current === targetChatId ||
          (!currentRouteChatIdRef.current && activeChatIdRef.current === targetChatId));
      suggestionPendingRef.current.add(sugg.id);
      setPendingSuggestionIds(new Set(suggestionPendingRef.current));
      setErrorMessage('');
      announceStatus(`Dismissing suggested selection from ${sugg.work_title || sugg.work_id}…`);
      try {
        const result = await apiDismissProjectChatSuggestion(
          targetProjectId,
          targetChatId,
          sugg.id,
        );
        if (!isStillSameProject()) return;
        setWorkspace((prev) => {
          if (!prev) return prev;
          const decisionSeq = result.suggestion.decision_work_record_seq;
          const recordedDecision = prev.project.work_record_enabled && decisionSeq !== null;
          const nextCount = recordedDecision
            ? Math.max(prev.project.work_record_entry_count, decisionSeq)
            : prev.project.work_record_entry_count;
          return {
            ...prev,
            project: recordedDecision
              ? {
                  ...prev.project,
                  work_record_entry_count: nextCount,
                  work_record_status: nextCount > 0 ? 'verified' : prev.project.work_record_status,
                }
              : prev.project,
            chats: mergeProjectSuggestionChatIntoList(prev.chats, result.chat),
            active_chat:
              prev.active_chat && prev.active_chat.id === targetChatId
                ? mergeSuggestionDecisionIntoProjectChat(
                    prev.active_chat,
                    result.suggestion,
                    result.chat,
                  )
                : prev.active_chat,
          };
        });
        if (isStillViewingTarget()) {
          setActiveChat((prev) =>
            prev && prev.id === targetChatId
              ? mergeSuggestionDecisionIntoProjectChat(prev, result.suggestion, result.chat)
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
    [announceStatus, projectId],
  );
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
        const { projectId: pid, chatId, requestId } = activeSendRef.current;
        activeSendRef.current = null;
        void apiCancelProjectChatRequest(pid, chatId, requestId).catch(() => {});
      }
      if (statusTimerRef.current !== null) window.clearTimeout(statusTimerRef.current);
      if (focusTimerRef.current !== null) window.clearTimeout(focusTimerRef.current);
    };
  }, []);

  useEffect(() => {
    const projectTitle = workspace?.project.title;
    if (activeChat && projectTitle) {
      document.title = `${activeChat.title} · ${projectTitle} · Project chat · The Reading Room`;
    } else if (projectTitle) {
      document.title = `${projectTitle} · Project chats · The Reading Room`;
    } else {
      document.title = 'Project chats · The Reading Room';
    }
  }, [activeChat, workspace]);

  const cancelScheduledFocus = useCallback(() => {
    if (focusTimerRef.current !== null) {
      window.clearTimeout(focusTimerRef.current);
      focusTimerRef.current = null;
    }
  }, []);

  const scheduleFocus = useCallback(
    (fn: () => void) => {
      cancelScheduledFocus();
      focusTimerRef.current = window.setTimeout(() => {
        focusTimerRef.current = null;
        if (mountedRef.current) fn();
      }, 10);
    },
    [cancelScheduledFocus],
  );

  const loadWorkspaceAndChat = useCallback(
    async (targetProjectId: string, targetChatId: string | undefined) => {
      const seq = ++loadSeqRef.current;
      loadAbortRef.current?.abort();
      const controller = new AbortController();
      loadAbortRef.current = controller;

      setLoadingWorkspace(workspaceLoadedProjectRef.current !== targetProjectId);
      setErrorMessage('');
      setOutgoingPrompt(null);
      setModelSuggestion(null);
      setRenamingChatId(null);
      setDeletingChatId(null);
      setEditingTurnId(null);
      setEditDraftText('');
      setBranchSelections({});
      readAloudStopRef.current(false);

      try {
        const ws = await apiGetProjectChatWorkspace(targetProjectId, controller.signal);
        if (!mountedRef.current || loadSeqRef.current !== seq) return;
        workspaceLoadedProjectRef.current = targetProjectId;
        setWorkspace(ws);
        setDraftLevel(ws.assistant.default_level);
        if (ws.budget.at_limit || ws.budget.threshold_level === 'warning_80') {
          setBudgetPanelOpen(true);
        }

        const resolvedId = targetChatId ?? ws.chats[0]?.id;
        if (resolvedId) {
          setLoadingChat(true);
          try {
            const detail = await apiGetProjectChat(targetProjectId, resolvedId, controller.signal);
            if (!mountedRef.current || loadSeqRef.current !== seq) return;
            setActiveChat(detail);
            setBranchSelections({});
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
    },
    [],
  );

  useEffect(() => {
    if (!projectId) return;
    if (routeChatId && skipNextRouteLoadChatIdRef.current === routeChatId) {
      skipNextRouteLoadChatIdRef.current = null;
      return;
    }
    routeEpochRef.current += 1;
    retryRequestRef.current = null;
    if (
      activeSendRef.current &&
      (activeSendRef.current.projectId !== projectId ||
        activeSendRef.current.chatId !== routeChatId)
    ) {
      const { projectId: prevPid, chatId: prevCid, requestId } = activeSendRef.current;
      activeSendRef.current = null;
      sendingGuardRef.current = false;
      sendSeqRef.current += 1;
      sendAbortRef.current?.abort();
      setIsSending(false);
      setProgressText('');
      setStreamingPreview('');
      void apiCancelProjectChatRequest(prevPid, prevCid, requestId).catch(() => {});
    }
    void loadWorkspaceAndChat(projectId, routeChatId);
  }, [projectId, routeChatId, loadWorkspaceAndChat]);

  const isRouteChatReady =
    Boolean(projectId) &&
    !loadingWorkspace &&
    !loadingChat &&
    (!routeChatId || activeChat?.id === routeChatId);
  const currentLevel: ChatLevelOptionKind = activeChat?.level ?? draftLevel;
  const pendingContinuation = activeChat?.pending_continuation ?? null;
  const currentChatPath =
    projectId && activeChat
      ? `/projects/${encodeURIComponent(projectId)}/chat/${encodeURIComponent(activeChat.id)}`
      : projectId
        ? `/projects/${encodeURIComponent(projectId)}/chat`
        : '/projects';

  const buildReturnState = useCallback(
    (turnId: string) =>
      (focusId: string): ChatReturnSnapshot | null => ({
        chatPath: currentChatPath,
        chatTitle: activeChat?.title || workspace?.project.title || 'Project chat',
        scrollY: typeof window !== 'undefined' ? window.scrollY : 0,
        focusId,
        turnId,
        ...(Object.keys(branchSelections).length > 0
          ? { branchSelections: { ...branchSelections } }
          : {}),
        savedAt: Date.now(),
      }),
    [currentChatPath, activeChat?.title, workspace?.project.title, branchSelections],
  );

  const handleBeforeOpenPassage = useCallback(
    (turnId: string) => (focusId: string) => {
      saveChatReturnPosition({
        chatPath: currentChatPath,
        chatTitle: activeChat?.title || workspace?.project.title || 'Project chat',
        scrollY: typeof window !== 'undefined' ? window.scrollY : 0,
        focusId,
        turnId,
        ...(Object.keys(branchSelections).length > 0
          ? { branchSelections: { ...branchSelections } }
          : {}),
      });
    },
    [currentChatPath, activeChat?.title, workspace?.project.title, branchSelections],
  );

  const [pendingRestoreSnap, setPendingRestoreSnap] = useState<ChatReturnSnapshot | null>(null);

  useEffect(() => {
    if (!isRouteChatReady || !activeChat) return;
    if (restoredLocationKeyRef.current === location.key) return;
    const snap = consumeChatPositionForPath(currentChatPath, location.state, navigationType);
    if (!snap) return;
    restoredLocationKeyRef.current = location.key;
    if (snap.branchSelections && Object.keys(snap.branchSelections).length > 0) {
      setBranchSelections(snap.branchSelections);
    }
    setPendingRestoreSnap(snap);
  }, [isRouteChatReady, activeChat, currentChatPath, location.key, location.state, navigationType]);

  const displayedTurns = useMemo(() => {
    if (!activeChat) return [];
    const source = activeChat.all_turns.length > 0 ? activeChat.all_turns : activeChat.turns;
    return resolveProjectBranchPath(source, branchSelections, activeChat.latest_path_turn_ids);
  }, [activeChat, branchSelections]);

  useEffect(() => {
    if (!pendingRestoreSnap || !isRouteChatReady || !activeChat) return;
    if (pendingRestoreSnap.chatPath !== currentChatPath) {
      setPendingRestoreSnap(null);
      return;
    }
    if (
      pendingRestoreSnap.turnId &&
      displayedTurns.length > 0 &&
      !displayedTurns.some((turn) => turn.id === pendingRestoreSnap.turnId)
    ) {
      // Wait one commit for restored branchSelections to mount the target turn if present.
      const existsInChat = (
        activeChat.all_turns.length > 0 ? activeChat.all_turns : activeChat.turns
      ).some((turn) => turn.id === pendingRestoreSnap.turnId);
      if (existsInChat) return;
    }
    const snap = pendingRestoreSnap;
    setPendingRestoreSnap(null);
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
    pendingRestoreSnap,
    isRouteChatReady,
    activeChat,
    currentChatPath,
    displayedTurns,
    scheduleFocus,
    announceStatus,
  ]);

  const viewingEarlierBranch = useMemo(() => {
    if (!activeChat || displayedTurns.length === 0) return false;
    return !isSameTurnPath(displayedTurns, activeChat.latest_path_turn_ids);
  }, [activeChat, displayedTurns]);

  const turnIndexById = useMemo(() => {
    const map = new Map<string, number>();
    for (const turn of activeChat?.all_turns ?? []) {
      map.set(turn.id, turn.turn_index);
    }
    return map;
  }, [activeChat]);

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
      await apiCancelProjectChatRequest(active.projectId, active.chatId, active.requestId);
    } catch {
      /* Also abort the client request if the cancel endpoint could not be reached. */
    }
    if (replyDelivery === 'all-at-once') {
      window.setTimeout(() => {
        if (activeSendRef.current?.requestId === active.requestId) {
          sendAbortRef.current?.abort();
        }
      }, 600);
    }
  }, [announceStatus, replyDelivery]);

  const focusTurnByIndex = useCallback(
    (index: number) => {
      if (displayedTurns.length === 0) {
        announceStatus('No turns in this chat yet.');
        return;
      }
      const clamped = Math.max(0, Math.min(displayedTurns.length - 1, index));
      activeTurnNavIndexRef.current = clamped;
      const targetTurn = displayedTurns[clamped];
      const headingEl = turnHeadingRefs.current.get(targetTurn.id);
      if (headingEl) {
        headingEl.focus();
        scrollElementCalmly(headingEl);
      }
    },
    [displayedTurns, announceStatus],
  );

  const focusLatestReply = useCallback(() => {
    for (let i = displayedTurns.length - 1; i >= 0; i -= 1) {
      if (displayedTurns[i].role === 'assistant') {
        activeTurnNavIndexRef.current = i;
        const headingEl = turnHeadingRefs.current.get(displayedTurns[i].id);
        if (headingEl) {
          headingEl.focus();
          scrollElementCalmly(headingEl);
        }
        announceStatus(`Jumped to latest reply: ${formatTurnHeading(displayedTurns[i])}.`);
        return;
      }
    }
    announceStatus('No assistant replies in this chat yet.');
  }, [displayedTurns, announceStatus]);

  const focusAdjacentTurn = useCallback(
    (direction: -1 | 1) => {
      if (displayedTurns.length === 0) {
        announceStatus('No turns in this chat yet.');
        return;
      }
      const activeEl = document.activeElement;
      let currentIdx = activeTurnNavIndexRef.current;
      if (activeEl instanceof HTMLElement) {
        const turnSection = activeEl.closest('[data-turn-index]');
        if (turnSection instanceof HTMLElement && turnSection.dataset.turnIndex) {
          const parsed = Number(turnSection.dataset.turnIndex);
          if (Number.isInteger(parsed)) currentIdx = parsed;
        }
      }
      if (currentIdx < 0 || currentIdx >= displayedTurns.length) {
        focusTurnByIndex(direction < 0 ? displayedTurns.length - 1 : 0);
        return;
      }
      const nextIdx = currentIdx + direction;
      if (nextIdx < 0) {
        announceStatus('Already at the first turn.');
        focusTurnByIndex(0);
        return;
      }
      if (nextIdx >= displayedTurns.length) {
        announceStatus('Already at the latest turn.');
        focusTurnByIndex(displayedTurns.length - 1);
        return;
      }
      focusTurnByIndex(nextIdx);
    },
    [displayedTurns, focusTurnByIndex, announceStatus],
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
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [isSending, focusLatestReply, focusAdjacentTurn, focusComposer, handleStop]);

  function handleSelectReply(turn: ProjectChatTurn) {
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

  function handleSwitchBranch(turn: ProjectChatTurn, direction: -1 | 1) {
    const currentPos = turn.sibling_turn_ids.indexOf(turn.id);
    const nextPos = currentPos + direction;
    if (currentPos < 0 || nextPos < 0 || nextPos >= turn.sibling_turn_ids.length) return;
    const nextId = turn.sibling_turn_ids[nextPos];
    const slot = branchSlotKey(turn.role, turn.parent_turn_id);
    setBranchSelections((prev) => ({ ...prev, [slot]: nextId }));
    const kindLabel = turn.role === 'user' ? 'version' : 'response';
    announceStatus(`Showing ${kindLabel} ${nextPos + 1} of ${turn.sibling_turn_ids.length}.`);
    scheduleFocus(() => {
      const headingEl = turnHeadingRefs.current.get(nextId);
      if (headingEl) {
        headingEl.focus();
        scrollElementCalmly(headingEl);
      }
    });
  }

  function handleReturnToLatestPath() {
    const latestIds = activeChat?.latest_path_turn_ids ?? [];
    const targetId = latestIds.length > 0 ? latestIds[latestIds.length - 1] : null;
    setBranchSelections({});
    announceStatus('Returned to the latest conversation path.');
    scheduleFocus(() => {
      const headingEl = targetId ? turnHeadingRefs.current.get(targetId) : null;
      if (headingEl) {
        headingEl.focus();
        scrollElementCalmly(headingEl);
      } else {
        composerRef.current?.focus();
      }
    });
  }

  function applyUpdatedChat(updated: ProjectChatDetail, resetBranches = true) {
    setActiveChat(updated);
    if (resetBranches) {
      setBranchSelections({});
    }
    setWorkspace((prev) => {
      if (!prev) return prev;
      const highestSeq = updated.all_turns.reduce(
        (max, turn) =>
          turn.work_record_seq !== null && turn.work_record_seq > max ? turn.work_record_seq : max,
        prev.project.work_record_entry_count,
      );
      return {
        ...prev,
        project: {
          ...prev.project,
          work_record_entry_count: highestSeq,
          work_record_status: highestSeq > 0 ? 'verified' : prev.project.work_record_status,
        },
        chats: mergeProjectChatIntoList(prev.chats, updated),
      };
    });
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
        !prev.chats_unavailable &&
        !prev.project.archived &&
        !prev.policy.forbid_all_ai &&
        (!prev.project.work_record_enabled || prev.project.work_record_valid);
      return {
        ...prev,
        budget: nextMeter,
        assistant: {
          ...prev.assistant,
          can_chat: canChat,
          blocker_reason: canChat
            ? ''
            : prev.policy.forbid_all_ai
              ? (prev.policy.forbid_all_ai_reason ?? prev.assistant.blocker_reason)
              : (nextMeter.paused_reason ?? prev.assistant.blocker_reason),
        },
      };
    });
  }

  function applyPolicyUpdate(nextPolicy: ProjectChatPolicyInfo) {
    if (nextPolicy.forbid_all_ai) {
      setOutgoingPrompt(null);
    }
    setWorkspace((prev) => {
      if (!prev) return prev;
      const baseReady =
        prev.assistant.enabled &&
        prev.assistant.credential_present &&
        prev.budget.accepted &&
        !prev.budget.unavailable &&
        !prev.budget.at_limit &&
        !prev.chats_unavailable &&
        !prev.project.archived &&
        (!prev.project.work_record_enabled || prev.project.work_record_valid);
      const canChat = baseReady && !nextPolicy.forbid_all_ai;
      let blockerReason = prev.assistant.blocker_reason;
      if (nextPolicy.forbid_all_ai) {
        blockerReason =
          nextPolicy.forbid_all_ai_reason ?? 'Assistant chat is unavailable under forbid_all_ai.';
      } else if (canChat) {
        blockerReason = '';
      } else if (prev.policy.forbid_all_ai) {
        blockerReason = prev.budget.paused_reason ?? '';
      }
      return {
        ...prev,
        policy: nextPolicy,
        assistant: {
          ...prev.assistant,
          can_chat: canChat,
          blocker_reason: blockerReason,
        },
      };
    });
  }

  function applyChatError(err: unknown) {
    if (err instanceof ChatApiError) {
      setErrorMessage(err.message);
      if (err.recordedPolicy) {
        applyPolicyUpdate(err.recordedPolicy);
      }
      if (err.budget) {
        applyMeterUpdate(err.budget);
      }
      if (err.recordedChat) {
        applyUpdatedChat(err.recordedChat, true);
        setEditingTurnId(null);
        setEditDraftText('');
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
      if (err.recordedChat) return false;
      return (
        err.status === 0 ||
        (err.code === 'chat_error' && (err.status === 502 || err.status === 504))
      );
    }
    return true;
  }

  async function handleNewProjectChat() {
    if (
      !projectId ||
      mutatingChat ||
      isSending ||
      sendingGuardRef.current ||
      workspace?.policy.forbid_all_ai
    ) {
      return;
    }
    setMutatingChat(true);
    setErrorMessage('');
    setOutgoingPrompt(null);
    setModelSuggestion(null);
    setEditingTurnId(null);
    setEditDraftText('');
    retryRequestRef.current = null;
    try {
      const created = await apiCreateProjectChat(projectId, { level: draftLevel });
      if (!mountedRef.current || currentProjectIdRef.current !== projectId) return;
      skipNextRouteLoadChatIdRef.current = created.id;
      applyUpdatedChat(created, true);
      void navigate(
        `/projects/${encodeURIComponent(projectId)}/chat/${encodeURIComponent(created.id)}`,
        { replace: false },
      );
      announceStatus('Started a new project chat.');
      scheduleFocus(() => composerRef.current?.focus());
    } catch (err) {
      if (!mountedRef.current) return;
      setErrorMessage(err instanceof Error ? err.message : String(err));
    } finally {
      if (mountedRef.current) setMutatingChat(false);
    }
  }

  async function handleLevelChange(nextLevel: ChatLevelOptionKind) {
    if (!projectId || isSending || sendingGuardRef.current || mutatingChat || !isRouteChatReady) {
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
      const updated = await apiSetProjectChatLevel(projectId, targetChatId, nextLevel);
      if (!mountedRef.current || currentProjectIdRef.current !== projectId) return;
      setWorkspace((prev) =>
        prev ? { ...prev, chats: mergeProjectChatIntoList(prev.chats, updated) } : prev,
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

  function startRename(chat: ProjectChatSummary) {
    setDeletingChatId(null);
    setRenamingChatId(chat.id);
    setRenameInput(chat.title);
    scheduleFocus(() => renameInputRef.current?.focus());
  }

  async function handleRenameSubmit(event: FormEvent<HTMLFormElement>, chatId: string) {
    event.preventDefault();
    if (!projectId || mutatingChat) return;
    const trimmed = renameInput.trim();
    if (!trimmed) {
      setErrorMessage('Enter a non-empty title for this project chat.');
      return;
    }
    const reqRouteEpoch = routeEpochRef.current;
    setMutatingChat(true);
    setErrorMessage('');
    try {
      const updated = await apiRenameProjectChat(projectId, chatId, trimmed);
      if (!mountedRef.current || currentProjectIdRef.current !== projectId) return;
      setWorkspace((prev) =>
        prev ? { ...prev, chats: mergeProjectChatIntoList(prev.chats, updated) } : prev,
      );
      if (
        routeEpochRef.current === reqRouteEpoch &&
        (!currentRouteChatIdRef.current || currentRouteChatIdRef.current === chatId)
      ) {
        setActiveChat((prev) => (prev?.id === chatId ? updated : prev));
      }
      setRenamingChatId(null);
      setRenameInput('');
      announceStatus(`Renamed project chat to “${updated.title}”.`);
    } catch (err) {
      if (!mountedRef.current) return;
      if (routeEpochRef.current === reqRouteEpoch) {
        setErrorMessage(err instanceof Error ? err.message : String(err));
      }
    } finally {
      if (mountedRef.current) setMutatingChat(false);
    }
  }

  async function handleConfirmDelete(chat: ProjectChatSummary) {
    if (!projectId || mutatingChat || isSending || !chat.deletable) return;
    const reqRouteEpoch = routeEpochRef.current;
    setMutatingChat(true);
    setErrorMessage('');
    try {
      const result = await apiDeleteProjectChat(projectId, chat.id, true);
      if (!mountedRef.current || currentProjectIdRef.current !== projectId) return;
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
            `/projects/${encodeURIComponent(projectId)}/chat/${encodeURIComponent(nextChat.id)}`,
            { replace: true },
          );
        } else {
          setActiveChat(null);
          void navigate(`/projects/${encodeURIComponent(projectId)}/chat`, { replace: true });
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
      !projectId ||
      sendingGuardRef.current ||
      isSending ||
      meterBusy ||
      !isRouteChatReady ||
      workspace?.policy.forbid_all_ai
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
    setLiveToolSteps([]);
    setProgressText(isEditBranch ? 'Preparing edited branch…' : 'Preparing message…');

    let targetChat = activeChat;
    try {
      if (!targetChat) {
        const createdChat = await apiCreateProjectChat(projectId, { level: draftLevel });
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
          `/projects/${encodeURIComponent(projectId)}/chat/${encodeURIComponent(createdChat.id)}`,
          { replace: true },
        );
      }

      const chatId = targetChat.id;
      const levelLabel = targetChat.level_label;
      const retrySignature = JSON.stringify([
        'send',
        projectId,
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
      activeSendRef.current = { projectId, chatId, requestId: reqId };

      setProgressText(`Waiting for Assistant (${levelLabel})…`);
      announceStatus(isEditBranch ? 'Sending edited message branch…' : 'Sending message…');

      const isCurrentSendTarget = () =>
        mountedRef.current &&
        sendSeqRef.current === mySeq &&
        routeEpochRef.current === sendRouteEpoch &&
        currentProjectIdRef.current === projectId &&
        (!currentRouteChatIdRef.current || currentRouteChatIdRef.current === chatId);

      const sendPayload = {
        message: messageText,
        level: targetChat.level,
        parent_turn_id: options.parentTurnId ?? undefined,
        replaces_turn_id: options.replacesTurnId ?? undefined,
        outgoing_decision: effectiveOutgoingDecision,
        request_id: reqId,
      };

      let receivedReceivingAnnouncement = false;
      let sawTerminalEvent = false;
      await apiStreamProjectChatMessage(
        projectId,
        chatId,
        sendPayload,
        (ev: ProjectChatStreamEvent) => {
          if (!isCurrentSendTarget()) return;
          if (ev.type === 'status') {
            setProgressText(ev.message || `Waiting for Assistant (${levelLabel})…`);
            if (ev.stage === 'declining') {
              setStreamingPreview('');
              receivedReceivingAnnouncement = false;
            } else if (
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
            announceStatus(
              ev.message ||
                'Tool-step limit reached. Choose Continue, Answer with what you have, or Stop here.',
            );
            scheduleFocus(() => stepCapHeadingRef.current?.focus());
          } else if (ev.type === 'delta') {
            if (replyDelivery === 'stream') {
              setStreamingPreview((prev) => prev + ev.text);
            }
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
              ev.chat ?? null,
              ev.user_turn ?? null,
              ev.assistant_turn ?? null,
              ev.policy ?? null,
            );
            if (!isAmbiguousTransportError(streamErr)) {
              retryRequestRef.current = null;
            }
            if (ev.chat && !isEditBranch) {
              setDraftMessage('');
            }
            applyChatError(streamErr);
          }
        },
        controller.signal,
      );
      if (!sawTerminalEvent && isCurrentSendTarget()) {
        const refreshed = await apiGetProjectChat(projectId, chatId).catch(() => null);
        if (refreshed && isCurrentSendTarget()) {
          applyUpdatedChat(refreshed, true);
        }
      }
    } catch (err) {
      const stillCurrent =
        mountedRef.current &&
        sendSeqRef.current === mySeq &&
        routeEpochRef.current === sendRouteEpoch;
      if (!stillCurrent) return;
      if (err instanceof DOMException && err.name === 'AbortError') {
        const refreshed = await apiGetProjectChatWorkspace(projectId).catch(() => null);
        if (refreshed && mountedRef.current && routeEpochRef.current === sendRouteEpoch) {
          applyPolicyUpdate(refreshed.policy);
          applyMeterUpdate(refreshed.budget);
          if (targetChat) {
            const chatAfter = await apiGetProjectChat(projectId, targetChat.id).catch(() => null);
            if (
              chatAfter &&
              mountedRef.current &&
              routeEpochRef.current === sendRouteEpoch &&
              (!currentRouteChatIdRef.current || currentRouteChatIdRef.current === targetChat.id)
            ) {
              applyUpdatedChat(chatAfter, true);
            }
          }
        }
        announceStatus('Stopped reply.');
      } else {
        if (!isAmbiguousTransportError(err)) {
          retryRequestRef.current = null;
        }
        if (err instanceof ChatApiError && err.recordedChat && !isEditBranch) {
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
          setStreamingPreview('');
        }
      }
    }
  }

  async function dispatchRegenerate(
    targetTurnId: string,
    options: { outgoingDecision?: OutgoingDecision; requestId?: string } = {},
  ) {
    if (
      !projectId ||
      !activeChat ||
      sendingGuardRef.current ||
      isSending ||
      meterBusy ||
      !isRouteChatReady ||
      workspace?.policy.forbid_all_ai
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
    setLiveToolSteps([]);
    setProgressText(`Regenerating reply with Assistant (${levelLabel})…`);

    const retrySignature = JSON.stringify([
      'regenerate',
      projectId,
      chatId,
      targetTurnId,
      activeChat.level,
    ]);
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
    activeSendRef.current = { projectId, chatId, requestId: reqId };
    announceStatus('Regenerating assistant reply…');

    const isCurrentTarget = () =>
      mountedRef.current &&
      sendSeqRef.current === mySeq &&
      routeEpochRef.current === sendRouteEpoch &&
      currentProjectIdRef.current === projectId &&
      (!currentRouteChatIdRef.current || currentRouteChatIdRef.current === chatId);

    const regenPayload = {
      turn_id: targetTurnId,
      level: activeChat.level,
      outgoing_decision: effectiveOutgoingDecision,
      request_id: reqId,
    };

    try {
      let receivedReceivingAnnouncement = false;
      let sawTerminalEvent = false;
      await apiStreamProjectChatRegenerate(
        projectId,
        chatId,
        regenPayload,
        (ev: ProjectChatStreamEvent) => {
          if (!isCurrentTarget()) return;
          if (ev.type === 'status') {
            setProgressText(ev.message || `Regenerating reply with Assistant (${levelLabel})…`);
            if (ev.stage === 'declining') {
              setStreamingPreview('');
              receivedReceivingAnnouncement = false;
            } else if (
              replyDelivery === 'stream' &&
              ev.stage === 'receiving' &&
              !receivedReceivingAnnouncement
            ) {
              receivedReceivingAnnouncement = true;
              announceStatus('Receiving regenerated reply…');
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
            applyUpdatedChat(ev.chat, true);
            if (ev.policy) applyPolicyUpdate(ev.policy);
            applyMeterUpdate(ev.budget);
            setStreamingPreview('');
            announceStatus(
              ev.message ||
                'Tool-step limit reached. Choose Continue, Answer with what you have, or Stop here.',
            );
            scheduleFocus(() => stepCapHeadingRef.current?.focus());
          } else if (ev.type === 'delta') {
            if (replyDelivery === 'stream') {
              setStreamingPreview((prev) => prev + ev.text);
            }
          } else if (ev.type === 'outgoing_check_required') {
            sawTerminalEvent = true;
            retryRequestRef.current = null;
            if (ev.policy) applyPolicyUpdate(ev.policy);
            setOutgoingPrompt({
              kind: 'regenerate',
              targetTurnId,
              requestId: ev.request_id || reqId,
              prompt: ev.outgoing_check,
            });
            announceStatus(
              'Matched Local only text found in this prompt or history. Choose to withhold or remove before regenerating.',
            );
            scheduleFocus(() => outgoingHeadingRef.current?.focus());
          } else if (ev.type === 'done') {
            sawTerminalEvent = true;
            retryRequestRef.current = null;
            applyUpdatedChat(ev.chat, true);
            if (ev.policy) applyPolicyUpdate(ev.policy);
            applyMeterUpdate(ev.budget);
            setStreamingPreview('');
            activeTurnNavIndexRef.current = ev.chat.turns.length - 1;
            if (ev.assistant_turn.policy_declines.length > 0) {
              const rulesList = ev.assistant_turn.policy_declines
                .map((d) => d.rule_label)
                .join(', ');
              announceStatus(`Assistant declined under ${rulesList} and replied.`);
            } else {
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
            }
          } else if (ev.type === 'stopped') {
            sawTerminalEvent = true;
            retryRequestRef.current = null;
            applyUpdatedChat(ev.chat, true);
            if (ev.policy) applyPolicyUpdate(ev.policy);
            applyMeterUpdate(ev.budget);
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
              ev.chat ?? null,
              ev.user_turn ?? null,
              ev.assistant_turn ?? null,
              ev.policy ?? null,
            );
            if (!isAmbiguousTransportError(streamErr)) {
              retryRequestRef.current = null;
            }
            applyChatError(streamErr);
          }
        },
        controller.signal,
      );
      if (!sawTerminalEvent && isCurrentTarget()) {
        const refreshed = await apiGetProjectChat(projectId, chatId).catch(() => null);
        if (refreshed && isCurrentTarget()) {
          applyUpdatedChat(refreshed, true);
        }
      }
    } catch (err) {
      const stillCurrent =
        mountedRef.current &&
        sendSeqRef.current === mySeq &&
        routeEpochRef.current === sendRouteEpoch;
      if (!stillCurrent) return;
      if (err instanceof DOMException && err.name === 'AbortError') {
        const refreshed = await apiGetProjectChatWorkspace(projectId).catch(() => null);
        if (refreshed && mountedRef.current && routeEpochRef.current === sendRouteEpoch) {
          applyPolicyUpdate(refreshed.policy);
          applyMeterUpdate(refreshed.budget);
          const chatAfter = await apiGetProjectChat(projectId, chatId).catch(() => null);
          if (chatAfter && isCurrentTarget()) {
            applyUpdatedChat(chatAfter, true);
          }
        }
        announceStatus('Stopped reply.');
      } else {
        if (!isAmbiguousTransportError(err)) {
          retryRequestRef.current = null;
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
      !projectId ||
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
    activeSendRef.current = { projectId, chatId, requestId: reqId };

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
      currentProjectIdRef.current === projectId &&
      (!currentRouteChatIdRef.current || currentRouteChatIdRef.current === chatId);

    try {
      let receivedReceivingAnnouncement = false;
      let sawTerminalEvent = false;
      await apiStreamContinueProjectChat(
        projectId,
        chatId,
        {
          continuation_id: pendingContinuation.id,
          action,
          request_id: reqId,
        },
        (ev: ProjectChatStreamEvent) => {
          if (!isCurrentTarget()) return;
          if (ev.type === 'status') {
            setProgressText(ev.message || startMsg);
            if (ev.stage === 'declining') {
              setStreamingPreview('');
              receivedReceivingAnnouncement = false;
            } else if (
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
            applyUpdatedChat(ev.chat, true);
            if (ev.policy) applyPolicyUpdate(ev.policy);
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
            applyUpdatedChat(ev.chat, true);
            if (ev.policy) applyPolicyUpdate(ev.policy);
            applyMeterUpdate(ev.budget);
            setStreamingPreview('');
            activeTurnNavIndexRef.current = ev.chat.turns.length - 1;
            if (ev.assistant_turn.policy_declines.length > 0) {
              const rulesList = ev.assistant_turn.policy_declines
                .map((d) => d.rule_label)
                .join(', ');
              announceStatus(`Assistant declined under ${rulesList} and replied.`);
            } else {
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
            }
          } else if (ev.type === 'stopped') {
            sawTerminalEvent = true;
            applyUpdatedChat(ev.chat, true);
            if (ev.policy) applyPolicyUpdate(ev.policy);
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
                ev.chat ?? null,
                ev.user_turn ?? null,
                ev.assistant_turn ?? null,
                ev.policy ?? null,
              ),
            );
          }
        },
        controller.signal,
      );
      if (!sawTerminalEvent && isCurrentTarget()) {
        const refreshed = await apiGetProjectChat(projectId, chatId).catch(() => null);
        if (refreshed && isCurrentTarget()) {
          applyUpdatedChat(refreshed, true);
        }
      }
    } catch (err) {
      if (!isCurrentTarget()) return;
      if (err instanceof DOMException && err.name === 'AbortError') {
        const refreshed = await apiGetProjectChat(projectId, chatId).catch(() => null);
        if (refreshed && isCurrentTarget()) applyUpdatedChat(refreshed, true);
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
    const tipTurn = displayedTurns[displayedTurns.length - 1];
    const parentOverride =
      viewingEarlierBranch && tipTurn?.role === 'assistant' ? tipTurn.id : undefined;
    void dispatchSend(draftMessage, { parentTurnId: parentOverride });
  }

  function handleComposerKeyDown(event: KeyboardEvent<HTMLTextAreaElement>) {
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
        const tipTurn = displayedTurns[displayedTurns.length - 1];
        const parentOverride =
          viewingEarlierBranch && tipTurn?.role === 'assistant' ? tipTurn.id : undefined;
        void dispatchSend(draftMessage, { parentTurnId: parentOverride });
      }
    }
  }

  function startEditAndResend(turn: ProjectChatTurn) {
    setEditingTurnId(turn.id);
    setEditDraftText(turn.content);
    setOutgoingPrompt(null);
    scheduleFocus(() => editTextareaRef.current?.focus());
  }

  function handleEditBranchSubmit(event: FormEvent<HTMLFormElement>, turnId: string) {
    event.preventDefault();
    void dispatchSend(editDraftText, { replacesTurnId: turnId });
  }

  const handleOutgoingChoice = (decision: OutgoingDecision) => {
    if (!outgoingPrompt || sendingGuardRef.current || isSending || meterBusy || !isRouteChatReady) {
      return;
    }
    const saved = outgoingPrompt;
    setOutgoingPrompt(null);
    if (saved.kind === 'regenerate') {
      void dispatchRegenerate(saved.targetTurnId, { outgoingDecision: decision });
    } else {
      void dispatchSend(saved.message, {
        outgoingDecision: decision,
        replacesTurnId: saved.replacesTurnId,
        parentTurnId: saved.parentTurnId,
      });
    }
  };

  const handleCancelOutgoingPrompt = () => {
    const wasEditBranch = outgoingPrompt?.kind === 'send' && Boolean(outgoingPrompt.replacesTurnId);
    setOutgoingPrompt(null);
    retryRequestRef.current = null;
    announceStatus('Cancelled sending. Your message is still ready to edit.');
    scheduleFocus(() => {
      if (wasEditBranch && editTextareaRef.current) {
        editTextareaRef.current.focus();
      } else {
        composerRef.current?.focus();
      }
    });
  };

  if (!projectId) {
    return (
      <div className="chat-page">
        <h1>Project chats</h1>
        <p className="notice review-error">No project was specified.</p>
        <p>
          <Link to="/projects">Return to Courses &amp; projects</Link>
        </p>
      </div>
    );
  }

  const project = workspace?.project;
  const policy = workspace?.policy;
  const chats = workspace?.chats ?? [];
  const assistant = workspace?.assistant;
  const budget = workspace?.budget;
  const forbidAllAi = Boolean(policy?.forbid_all_ai);
  const activeLevelOption = assistant?.level_options.find((item) => item.level === currentLevel);
  const carefulOption = assistant?.level_options.find((item) => item.level === 'careful');
  const isSideBySide = layout === 'side-by-side';

  const chatListContent = (
    <div className="chat-list-panel">
      <div className="chat-list-header">
        <h2>Project chats</h2>
      </div>
      {workspace?.chats_unavailable ? (
        <p className="notice review-error">
          <strong>Project chat storage unavailable:</strong> {workspace.chats_error}
        </p>
      ) : chats.length === 0 ? (
        <p className="hint">
          No chats in this project yet. Send a message below or choose New project chat to begin.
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
                    to={`/projects/${encodeURIComponent(projectId)}/chat/${encodeURIComponent(chat.id)}`}
                    className="chat-list-link"
                    aria-current={isSelected ? 'page' : undefined}
                  >
                    <span className="chat-list-title">{chat.title}</span>
                    <span className="chat-list-meta">
                      {chat.level_label} · {chat.turn_count}{' '}
                      {chat.turn_count === 1 ? 'turn' : 'turns'}
                      {chat.branch_count > 0 &&
                        ` · ${chat.branch_count} ${chat.branch_count === 1 ? 'branch' : 'branches'}`}
                      {chat.origin_home_kind === 'course' && ' · Linked from course chat'}
                      {chat.origin_home_kind === 'private' && ' · Linked from private chat'}
                      {' · '}
                      {chat.belongs_to_work_record ? 'Recorded' : 'Unrecorded'} ·{' '}
                      {formatTurnTime(chat.updated_at)}
                    </span>
                  </Link>
                  <div className="chat-list-item-actions">
                    <button
                      type="button"
                      className="secondary chat-compact-button"
                      aria-label={`Rename ${disambiguated}`}
                      disabled={mutatingChat || isSending || Boolean(project?.archived)}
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
                          'Recorded project chats cannot be deleted individually.'
                        }
                      >
                        {chat.origin_home_kind !== 'project' ? 'Linked' : 'Recorded'}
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
                      <strong>Delete unrecorded project chat “{chat.title}”?</strong> This
                      permanently removes all turns in this unrecorded project chat from this
                      computer.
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
        <Link to={`/projects/${encodeURIComponent(projectId)}`}>{project?.title ?? 'Project'}</Link>
        {' / '}
        <span aria-current="page">Project chats</span>
      </nav>

      <header className="chat-header">
        <div className="chat-header-row">
          <h1>{project ? `Project chats — ${project.title}` : 'Project chats'}</h1>
          <button
            ref={newChatButtonRef}
            type="button"
            className="secondary"
            disabled={mutatingChat || isSending || Boolean(project?.archived) || forbidAllAi}
            onClick={() => void handleNewProjectChat()}
          >
            New project chat
          </button>
        </div>

        {project && (
          <section
            className={`notice chat-recording-notice ${
              project.work_record_enabled
                ? 'chat-recording-notice--recorded'
                : 'chat-recording-notice--unrecorded'
            }`}
            aria-label="Work record status"
          >
            <p>
              <strong>
                {project.work_record_enabled
                  ? 'Recorded live in this project’s work record.'
                  : 'Work record is off — project chats are unrecorded.'}
              </strong>{' '}
              {project.recording_notice}
            </p>
            <p className="hint chat-scope-links">
              <Link to={`/projects/${encodeURIComponent(projectId)}`}>
                {project.work_record_enabled
                  ? `Open project work record (${project.work_record_entry_count} ${
                      project.work_record_entry_count === 1 ? 'entry' : 'entries'
                    })`
                  : 'Open project settings & work record'}
              </Link>
              {' · '}
              <Link to="/chat">Switch to Private chat (unrecorded)</Link>
            </p>
          </section>
        )}

        {policy && (
          <section
            className={`chat-policy-header${
              policy.forbid_all_ai ? ' notice chat-policy-header--forbidden' : ''
            }`}
            aria-labelledby="chat-policy-heading"
          >
            <div className="chat-policy-header-row">
              <h2 id="chat-policy-heading">
                {policy.forbid_all_ai
                  ? 'Assistant chat unavailable — No AI assistance permitted'
                  : 'Chat activity rules'}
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
                    'Assistant chat is unavailable because this scope sets forbid_all_ai.'}
                </p>
                <p className="hint">
                  Sending messages, editing prompts, and regenerating replies are blocked in code
                  while <code>forbid_all_ai</code> is active (source:{' '}
                  {policy.forbid_all_ai_source_label}); starting new project chats is disabled here.
                  Existing conversation history stays readable below.
                </p>
              </>
            ) : (
              <>
                <p className="hint chat-policy-intro">
                  These four activity rules are{' '}
                  <strong>{policy.activity_rule_enforcement_label.toLowerCase()}</strong> in this
                  chat (unlike tool rules enforced in code). Changing a rule on the project or
                  course page applies to the next turn.
                </p>
                <ul className="chat-policy-rules-list" aria-label="Effective chat activity rules">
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
                {policy.forbid_proofreading && (
                  <p className="hint chat-policy-tool-note">
                    <span className="chat-policy-enforcement-badge chat-policy-enforcement-badge--code">
                      {policy.tool_rule_enforcement_label}
                    </span>{' '}
                    Proofreading is disabled in code (<code>forbid_proofreading</code>, source:{' '}
                    {policy.forbid_proofreading_source_label}). Allowing draft feedback in chat does
                    not weaken that rule.
                  </p>
                )}
              </>
            )}

            {policy.syllabus_ai_statement && (
              <details className="chat-policy-statement">
                <summary>
                  Course syllabus AI statement
                  {policy.course_title ? ` (${policy.course_title})` : ''}
                </summary>
                <blockquote className="chat-policy-statement-body">
                  {renderSelectableParagraphs(policy.syllabus_ai_statement)}
                </blockquote>
              </details>
            )}

            {policy.project_ai_policy_text && (
              <details className="chat-policy-statement">
                <summary>Project AI policy note</summary>
                <blockquote className="chat-policy-statement-body">
                  {renderSelectableParagraphs(policy.project_ai_policy_text)}
                </blockquote>
              </details>
            )}

            <p className="hint chat-scope-links">
              <Link to={`/projects/${encodeURIComponent(projectId)}`}>
                {policy.forbid_all_ai
                  ? 'Review project AI policy'
                  : 'Change rules or overrides on project page'}
              </Link>
              {policy.course_id && (
                <>
                  {' · '}
                  <Link to={`/courses/${encodeURIComponent(policy.course_id)}`}>
                    Review course AI policy ({policy.course_title ?? 'Course'})
                  </Link>
                </>
              )}
            </p>
          </section>
        )}

        <p className="hint chat-scope-links">
          {assistant && (
            <>
              Provider: <strong>{assistant.provider_display_name}</strong> · Project instructions:{' '}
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
                  disabled={isSending || mutatingChat || Boolean(project?.archived)}
                >
                  Switch this chat to {modelSuggestion.label}
                </button>
              </div>
            )}
          </div>
        )}
      </div>

      {loadingWorkspace && !workspace ? (
        <p className="hint">Opening project chats…</p>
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
                  Boolean(project?.archived) ||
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
              <aside className="chat-sidebar" aria-label="Project chats">
                {chatListContent}
              </aside>
            ) : (
              <details
                className="chat-list-disclosure"
                open={chatListOpen}
                onToggle={(event) => setChatListOpen(event.currentTarget.open)}
              >
                <summary>
                  Project chats ({chats.length}){activeChat ? ` · Active: ${activeChat.title}` : ''}
                </summary>
                {chatListContent}
              </details>
            )}

            <div className="chat-main-column">
              <section className="chat-transcript-section" aria-label="Conversation">
                <div className="chat-transcript-header">
                  <h2>{activeChat ? activeChat.title : 'Start a project chat'}</h2>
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

                {activeChat && activeChat.origin_home_kind !== 'project' && (
                  <div
                    className="notice chat-link-provenance-banner"
                    role="region"
                    aria-label="Linked chat provenance"
                  >
                    <p>
                      <strong>
                        {activeChat.origin_home_kind === 'course'
                          ? `Linked whole from a course chat${
                              activeChat.linked_from_course_title
                                ? ` (${activeChat.linked_from_course_title})`
                                : ''
                            }`
                          : 'Linked whole from a private chat'}
                        {activeChat.linked_at ? ` on ${formatTurnTime(activeChat.linked_at)}` : ''}.
                      </strong>{' '}
                      {activeChat.started_project_from_chat
                        ? 'This project was started from this chat. '
                        : ''}
                      Every earlier turn keeps its original timestamp and is marked as linked after
                      the fact. Linked chats cannot be deleted individually.
                    </p>
                  </div>
                )}

                {viewingEarlierBranch && (
                  <div
                    className="notice chat-branch-banner"
                    role="region"
                    aria-label="Earlier branch notice"
                  >
                    <p>
                      <strong>Viewing an earlier branch.</strong> Earlier prompts and responses stay
                      preserved in the project work record and detailed exports.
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
                    Ask a question below. Every message is checked locally against indexed Local
                    only sources before leaving this computer.
                    {project?.work_record_enabled
                      ? ' Each prompt and reply is appended to this project’s work record as it happens.'
                      : ' Because the work record is off for this project, turns here are unrecorded.'}
                  </p>
                ) : (
                  <div className="chat-turns-list">
                    {displayedTurns.map((turn, idx) => {
                      const headingText = formatTurnHeading(turn);
                      const headingId = `turn-heading-${turn.id}`;
                      const costNote = formatCostBasisNote(turn);
                      const outgoingNote = formatOutgoingTurnNote(turn);
                      const statusLabel = formatStatusLabel(turn);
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
                              aria-label={`Recorded policy ${
                                turn.policy_declines.length === 1 ? 'decline' : 'declines'
                              } for ${headingText}`}
                            >
                              {turn.policy_declines.map((decline, decIdx) => (
                                <div
                                  key={`${decline.rule}-${decIdx}`}
                                  className="notice chat-decline-notice"
                                >
                                  <p>
                                    <strong>Policy decline recorded:</strong> {decline.rule_label} (
                                    <code>{decline.rule}</code> · Source:{' '}
                                    {decline.policy_source_label} · {decline.enforcement_label})
                                  </p>
                                  <p className="hint">
                                    {decline.reason}
                                    {decline.syllabus_statement_quoted
                                      ? ' · Course syllabus AI statement quoted.'
                                      : ''}
                                    {decline.work_record_seq !== null
                                      ? ` · Work record Entry #${decline.work_record_seq}`
                                      : project?.work_record_enabled
                                        ? ''
                                        : ' · Unrecorded (work record is off)'}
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
                              turn.role === 'assistant' ? (
                                renderChatReplyParagraphs(turn.content, turn.passage_pointers, {
                                  turnId: turn.id,
                                  buildReturnState: buildReturnState(turn.id),
                                  onBeforeOpenPassage: handleBeforeOpenPassage(turn.id),
                                })
                              ) : (
                                renderSelectableParagraphs(turn.content)
                              )
                            ) : (
                              <p className="chat-turn-no-reply">
                                <strong>No reply received.</strong>{' '}
                                {turn.status_reason || 'The request did not produce a reply.'}
                              </p>
                            )}
                          </div>

                          {turn.role === 'assistant' && (
                            <>
                              <ChatTurnToolActivity toolCalls={turn.tool_calls} />
                              <ChatSuggestedSelections
                                turnId={turn.id}
                                suggestions={turn.suggested_selections}
                                busy={isSending}
                                archived={Boolean(project?.archived)}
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

                          {hasContent && statusLabel && (
                            <p className="hint chat-turn-status-note">
                              <strong>{statusLabel}</strong>
                              {turn.status_reason ? ` — ${turn.status_reason}` : ''}
                            </p>
                          )}

                          {turn.role === 'user' && (
                            <div className="chat-turn-actions">
                              <button
                                type="button"
                                className="secondary chat-compact-button"
                                aria-label={`Edit and resend: ${headingText}`}
                                disabled={
                                  isSending ||
                                  meterBusy ||
                                  Boolean(pendingContinuation) ||
                                  !assistant?.can_chat ||
                                  Boolean(project?.archived)
                                }
                                onClick={() => startEditAndResend(turn)}
                              >
                                Edit and resend
                              </button>
                              {!turn.has_assistant_reply && !pendingContinuation && (
                                <button
                                  type="button"
                                  className="secondary chat-compact-button"
                                  aria-label={`Try again for prompt: ${headingText}`}
                                  disabled={
                                    isSending ||
                                    meterBusy ||
                                    !assistant?.can_chat ||
                                    Boolean(project?.archived)
                                  }
                                  onClick={() => void dispatchRegenerate(turn.id)}
                                >
                                  Try again
                                </button>
                              )}
                            </div>
                          )}

                          {isEditingThis && (
                            <form
                              className="chat-edit-branch-form"
                              onSubmit={(event) => handleEditBranchSubmit(event, turn.id)}
                              noValidate
                            >
                              <label htmlFor={`edit-turn-${turn.id}`}>
                                Edit prompt (creates a new branch; keeps the earlier prompt in the
                                record)
                              </label>
                              <textarea
                                ref={editTextareaRef}
                                id={`edit-turn-${turn.id}`}
                                rows={3}
                                value={editDraftText}
                                disabled={isSending}
                                onFocus={cancelScheduledFocus}
                                onChange={(event) => {
                                  cancelScheduledFocus();
                                  setEditDraftText(event.target.value);
                                  if (
                                    outgoingPrompt?.kind === 'send' &&
                                    outgoingPrompt.replacesTurnId
                                  ) {
                                    setOutgoingPrompt(null);
                                    retryRequestRef.current = null;
                                  }
                                }}
                              />
                              <div className="chat-inline-actions">
                                <button
                                  type="submit"
                                  disabled={
                                    isSending ||
                                    meterBusy ||
                                    !editDraftText.trim() ||
                                    !assistant?.can_chat
                                  }
                                >
                                  Send edited branch
                                </button>
                                <button
                                  type="button"
                                  className="secondary"
                                  disabled={isSending}
                                  onClick={() => {
                                    setEditingTurnId(null);
                                    setEditDraftText('');
                                    if (
                                      outgoingPrompt?.kind === 'send' &&
                                      outgoingPrompt.replacesTurnId
                                    ) {
                                      setOutgoingPrompt(null);
                                      retryRequestRef.current = null;
                                    }
                                  }}
                                >
                                  Cancel
                                </button>
                              </div>
                            </form>
                          )}

                          {turn.role === 'assistant' && (
                            <div className="chat-turn-actions">
                              {hasContent && (
                                <>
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
                                        readableReplyTextForSpeech(
                                          turn.content,
                                          turn.passage_pointers,
                                        ),
                                        {
                                          isLocalOnly: turn.has_restored_withheld,
                                        },
                                      )
                                    }
                                  >
                                    {isReadingThis ? 'Stop reading aloud' : 'Read aloud'}
                                  </button>
                                </>
                              )}
                              <button
                                type="button"
                                className="secondary chat-compact-button"
                                aria-label={`Regenerate reply: ${headingText}`}
                                disabled={
                                  isSending ||
                                  meterBusy ||
                                  Boolean(pendingContinuation) ||
                                  !assistant?.can_chat ||
                                  Boolean(project?.archived)
                                }
                                onClick={() => void dispatchRegenerate(turn.id)}
                              >
                                Regenerate
                              </button>
                            </div>
                          )}

                          <p className="hint chat-turn-meta">
                            {formatProviderName(turn.provider)} · <code>{turn.model}</code> ·{' '}
                            {turn.level_label} · Instructions{' '}
                            <code>{turn.instruction_version}</code>
                            {' · '}
                            {turn.linked_after_the_fact && (
                              <>
                                <span className="chat-linked-badge">Linked after the fact</span>
                                {turn.linked_at
                                  ? ` (original time ${formatTurnTime(turn.created_at)}; linked ${formatTurnTime(turn.linked_at)}) · `
                                  : ' · '}
                              </>
                            )}
                            {turn.work_record_recorded
                              ? turn.work_record_seq !== null
                                ? `Recorded in work record · Entry #${turn.work_record_seq}`
                                : 'Recorded in work record'
                              : 'Unrecorded'}
                            {replacedTurnNum !== undefined &&
                              ` · Edited from turn #${replacedTurnNum}`}
                            {regeneratedTurnNum !== undefined &&
                              ` · Regenerated from turn #${regeneratedTurnNum}`}
                            {statusLabel && ` · ${statusLabel}`}
                            {costNote && ` · ${costNote}`}
                            {outgoingNote && ` · ${outgoingNote}`}
                          </p>
                        </section>
                      );
                    })}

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
                    {outgoingPrompt.kind === 'regenerate'
                      ? 'This prompt or earlier conversation history matches '
                      : 'Your message matches '}
                    <strong>
                      {outgoingPrompt.prompt.match_count}{' '}
                      {outgoingPrompt.prompt.match_count === 1 ? 'passage' : 'passages'}
                    </strong>{' '}
                    from indexed <strong>Local only</strong>{' '}
                    {outgoingPrompt.prompt.match_count === 1 ? 'source' : 'sources'}. Reading Room
                    never sends Local only text as-is. Choose to withhold matched quotations as
                    placeholders (kept on this computer) or remove the matched text.
                    {project?.work_record_enabled
                      ? ' This outgoing check is recorded in the project work record without copying any restricted source wording.'
                      : ''}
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
                          Matched span ({match.span.draft_location}): “{match.span.matched_text}”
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
                    disabled={
                      isSending ||
                      !isRouteChatReady ||
                      Boolean(project?.archived) ||
                      forbidAllAi ||
                      Boolean(pendingContinuation)
                    }
                    onFocus={cancelScheduledFocus}
                    onChange={(event) => {
                      cancelScheduledFocus();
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
                    {pendingContinuation ? (
                      'Choose Continue, Answer with what you have, or Stop here above before sending another message.'
                    ) : (
                      <>
                        Press Return for a new line (dictation-friendly). Choose Send or press
                        Command+Return to send. Every message passes the local outgoing-text check
                        before leaving this computer.
                        {project?.work_record_enabled
                          ? ' Sent prompts and replies are recorded live in this project’s work record.'
                          : ''}
                      </>
                    )}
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
                        !assistant?.can_chat ||
                        Boolean(project?.archived)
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
    </div>
  );
}
