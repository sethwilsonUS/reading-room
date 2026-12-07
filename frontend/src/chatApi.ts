import { ApiError, csrfToken, type AssistantBudgetMeterData, type JsonValue } from './api';
import type { components } from './generated/api';

export type ChatLevelOptionKind = components['schemas']['ChatLevelOption']['level'];
export type ChatLevelOption = components['schemas']['ChatLevelOption'];
export type ChatAssistantInfo = Omit<
  components['schemas']['ChatAssistantInfo'],
  | 'level_options'
  | 'enabled'
  | 'provider'
  | 'provider_display_name'
  | 'default_level'
  | 'credential_present'
  | 'credential_source_label'
  | 'can_chat'
  | 'blocker_reason'
  | 'instruction_version'
  | 'instruction_doc_path'
  | 'catalog_version'
> & {
  enabled: boolean;
  provider: string;
  provider_display_name: string;
  default_level: ChatLevelOptionKind;
  credential_present: boolean;
  credential_source_label: string;
  can_chat: boolean;
  blocker_reason: string;
  level_options: ChatLevelOption[];
  instruction_version: string;
  instruction_doc_path: string;
  catalog_version: string;
};
export type PrivateChatSummary = Omit<
  components['schemas']['PrivateChatSummary'],
  | 'home_kind'
  | 'title_custom'
  | 'level'
  | 'level_label'
  | 'turn_count'
  | 'belongs_to_work_record'
  | 'deletable'
> & {
  home_kind: 'private';
  title_custom: boolean;
  level: ChatLevelOptionKind;
  level_label: string;
  turn_count: number;
  belongs_to_work_record: false;
  deletable: true;
};
export type ChatToolCallRecord = {
  step_number: number;
  tool_name: string;
  call_id: string | null;
  status: 'completed' | 'refused' | 'error';
  status_line: string;
  summary: string;
  mode: string | null;
  semantic_active: boolean | null;
  direct_count: number | null;
  connections_count: number | null;
  explicit_matches: number | null;
  inferred_matches: number | null;
  pointer_count: number;
  rule: string | null;
  policy_source: string | null;
  work_record_entry_id: string | null;
  work_record_seq: number | null;
};

export type ChatPassagePointerLocator = {
  kind: string;
  value: string;
  display: string;
};

export type ChatPassagePointer = {
  handle: string;
  target_kind: string;
  work_id: string;
  passage_id: string | null;
  unit_id: string | null;
  selection_id?: string | null;
  section_id?: string | null;
  title: string;
  authors: string[];
  heading: string | null;
  locator: ChatPassagePointerLocator | null;
  ai_permission: string;
  pointer_only: boolean;
  match_kind: string | null;
  match_label: string | null;
  scripture_provenance: string | null;
  scripture_label: string | null;
  tool_name: string | null;
  referenced_in_reply: boolean;
  available_locally: boolean;
  read_url: string | null;
  bookshare_reader_url: string | null;
  bookshare_id: string | null;
};

export type ChatSelectionSuggestionStatus = 'pending' | 'confirmed' | 'dismissed';

export type ChatSelectionSuggestion = {
  id: string;
  chat_id: string;
  turn_id: string;
  home_kind: 'private' | 'project';
  project_id: string | null;
  status: ChatSelectionSuggestionStatus;
  work_id: string;
  work_title: string;
  unit_id: string;
  unit_title: string;
  passage_id: string | null;
  pointer_handle: string | null;
  ai_permission: string;
  pointer_only: boolean;
  reason: string;
  available_locally: boolean;
  unavailable_reason: string | null;
  preview_text: string;
  char_count: number;
  block_count: number;
  locator: ChatPassagePointerLocator | null;
  attribution: string;
  warnings: string[];
  read_url: string | null;
  bookshare_reader_url: string | null;
  bookshare_id: string | null;
  selection_id: string | null;
  receipt_id: string | null;
  selection_url: string | null;
  citation_url: string | null;
  provenance: string | null;
  dismiss_reason: string | null;
  suggestion_work_record_entry_id: string | null;
  suggestion_work_record_seq: number | null;
  decision_work_record_entry_id: string | null;
  decision_work_record_seq: number | null;
  work_record_entry_id: string | null;
  work_record_seq: number | null;
  created_at: string;
  decided_at: string | null;
};

export type ChatCitationDraftComponent = {
  citation_id: string;
  segment_id: string | null;
  full_note: string;
  short_note: string;
  bibliography: string;
  ready: boolean;
  needs_review: boolean;
  missing_fields: string[];
  review_fields: string[];
  warnings: string[];
};

export type ChatCitationDraft = {
  citation_id: string;
  style: string;
  style_name: string;
  target_scope: string;
  target_id: string;
  segment_id: string | null;
  work_id: string;
  work_title: string;
  pointer_handle: string | null;
  pointer_only: boolean;
  full_note: string;
  short_note: string;
  bibliography: string;
  ready: boolean;
  needs_review: boolean;
  missing_fields: string[];
  review_fields: string[];
  warnings: string[];
  locator: ChatPassagePointerLocator | null;
  supplied_locator: string | null;
  local_citation_url: string;
  total_component_count: number;
  components_truncated: boolean;
  components: ChatCitationDraftComponent[];
};

export type PrivateChatSuggestionDecisionResult = {
  ok: boolean;
  status: 'confirmed' | 'dismissed';
  already_decided: boolean;
  suggestion: ChatSelectionSuggestion;
  selection: Record<string, JsonValue> | null;
  chat: PrivateChatDetail;
  message: string;
};

export type ProjectChatSuggestionDecisionResult = {
  ok: boolean;
  status: 'confirmed' | 'dismissed';
  already_decided: boolean;
  suggestion: ChatSelectionSuggestion;
  selection: Record<string, JsonValue> | null;
  chat: ProjectChatDetail;
  message: string;
};

export type ChatStepCapDecision = {
  allowed: boolean;
  ask_to_continue: boolean;
  can_continue: boolean;
  hard_limit_reached: boolean;
  next_step_number: number;
  steps_taken: number;
  step_limit: number;
  active_ceiling: number;
  continuations_granted: number;
  max_total_steps: number;
  remaining_in_window: number;
  remaining_total: number;
  prompt_message: string;
};

export type ChatPendingContinuation = {
  id: string;
  chat_id: string;
  home_kind: 'private' | 'project';
  project_id: string | null;
  request_id: string;
  user_turn_id: string | null;
  provider: string;
  requested_model: string;
  reported_model: string;
  level: ChatLevelOptionKind;
  level_label: string;
  steps_taken: number;
  decision: ChatStepCapDecision;
  tool_calls: ChatToolCallRecord[];
  passage_pointers: ChatPassagePointer[];
  suggested_selections?: ChatSelectionSuggestion[];
  citation_drafts?: ChatCitationDraft[];
  created_at: string;
  updated_at: string;
};

export type ChatContinueAction = 'continue' | 'finish_now' | 'stop';

export type PrivateChatTurn = Omit<
  components['schemas']['PrivateChatTurn'],
  | 'status'
  | 'has_restored_withheld'
  | 'tool_calls'
  | 'passage_pointers'
  | 'suggested_selections'
  | 'citation_drafts'
> & {
  status: 'completed' | 'stopped' | 'error';
  has_restored_withheld: boolean;
  tool_calls?: ChatToolCallRecord[];
  passage_pointers?: ChatPassagePointer[];
  suggested_selections?: ChatSelectionSuggestion[];
  citation_drafts?: ChatCitationDraft[];
};
export type PrivateChatDetail = PrivateChatSummary & {
  turns: PrivateChatTurn[];
  pending_continuation?: ChatPendingContinuation | null;
};
export type ChatLinkTargetProject = {
  id: string;
  title: string;
  course_id: string | null;
  course_title: string | null;
  work_record_enabled: boolean;
};
export type ChatLinkTargetCourse = {
  id: string;
  title: string;
  term: string;
};
export type LinkedChatSummary = {
  id: string;
  origin_home_kind: 'private' | 'course';
  source_course_id: string | null;
  title: string;
  level: ChatLevelOptionKind;
  level_label: string;
  turn_count: number;
  linked_project_id: string;
  linked_project_title: string;
  linked_at: string;
  link_entry_id: string | null;
  started_project_from_chat: boolean;
  work_record_recorded: boolean;
  deletable: false;
  delete_blocked_reason: string;
  created_at: string;
  updated_at: string;
};
export type CourseChatRetentionInfo = {
  retain_until: string | null;
  evaluated_date: string;
  window_state: 'active' | 'elapsed' | 'unset';
  deletion_blocked: boolean;
  block_code: string | null;
  block_reason: string;
  status_summary: string;
  auto_delete: false;
};
export type CourseChatScopeInfo = {
  id: string;
  title: string;
  term: string;
  archived: boolean;
  retain_until: string | null;
  retention: CourseChatRetentionInfo;
};
export type CourseChatSummary = {
  id: string;
  home_kind: 'course';
  origin_home_kind: 'course';
  course_id: string;
  title: string;
  title_custom: boolean;
  level: ChatLevelOptionKind;
  level_label: string;
  turn_count: number;
  latest_path_turn_count: number;
  branch_count: number;
  deletable: boolean;
  delete_blocked_reason: string;
  retention_window_state: 'active' | 'elapsed' | 'unset';
  retain_until: string | null;
  created_at: string;
  updated_at: string;
};
export type CourseChatDetail = CourseChatSummary & {
  turns: ProjectChatTurn[];
  all_turns: ProjectChatTurn[];
  latest_path_turn_ids: string[];
};
export type CourseChatWorkspaceData = {
  course: CourseChatScopeInfo;
  policy: ProjectChatPolicyInfo;
  chats: CourseChatSummary[];
  linked_chats: LinkedChatSummary[];
  course_projects: ChatLinkTargetProject[];
  active_chat: CourseChatDetail | null;
  chats_unavailable: boolean;
  chats_error: string;
  assistant: ChatAssistantInfo;
  budget: AssistantBudgetMeterData;
};
export type CourseChatSendResult = {
  status: 'completed' | 'stopped' | 'failed' | 'outgoing_check_required';
  allow_send_anyway: false;
  outgoing_check: ChatOutgoingPrompt | null;
  request_id: string;
  chat: CourseChatDetail | null;
  user_turn: ProjectChatTurn | null;
  assistant_turn: ProjectChatTurn | null;
  budget: AssistantBudgetMeterData | null;
  policy: ProjectChatPolicyInfo | null;
  settlement: Record<string, JsonValue> | null;
  message: string;
};
export type CourseChatStreamEvent =
  | {
      type: 'status';
      stage: string;
      message: string;
      request_id?: string;
    }
  | {
      type: 'outgoing_check_required';
      allow_send_anyway: false;
      outgoing_check: ChatOutgoingPrompt;
      request_id: string;
      policy?: ProjectChatPolicyInfo | null;
    }
  | {
      type: 'delta';
      text: string;
    }
  | {
      type: 'done';
      replayed?: boolean;
      request_id?: string;
      chat: CourseChatDetail;
      user_turn: ProjectChatTurn;
      assistant_turn: ProjectChatTurn;
      budget: AssistantBudgetMeterData;
      policy?: ProjectChatPolicyInfo | null;
    }
  | {
      type: 'stopped';
      dispatched: boolean;
      request_id?: string;
      message: string;
      chat: CourseChatDetail;
      user_turn: ProjectChatTurn | null;
      assistant_turn: ProjectChatTurn | null;
      budget: AssistantBudgetMeterData;
      policy?: ProjectChatPolicyInfo | null;
    }
  | {
      type: 'error';
      status_code?: number;
      code: string;
      error: string;
      budget?: AssistantBudgetMeterData;
      budget_exceeded?: ChatBudgetExceededDetails;
      suggested_level?: string | null;
      suggested_model_id?: string | null;
      suggested_model_label?: string | null;
      uncertain_cost?: boolean;
      chat?: CourseChatDetail | null;
      user_turn?: ProjectChatTurn | null;
      assistant_turn?: ProjectChatTurn | null;
      policy?: ProjectChatPolicyInfo | null;
    };
export type ChatProjectLinkInfo = {
  chat_id: string;
  project_id: string;
  source_home_kind: 'course' | 'private';
  source_course_id: string | null;
  linked_at: string;
  started_project_from_chat: boolean;
  work_record_recorded: boolean;
  link_entry_id: string | null;
  link_entry_seq: number | null;
  linked_turn_count: number;
  replayed: boolean;
};
export type ChatLinkResult = {
  ok: boolean;
  replayed: boolean;
  message: string;
  project_id: string;
  project_title: string;
  course_id: string | null;
  work_record_enabled: boolean;
  chat: ProjectChatDetail;
  link: ChatProjectLinkInfo;
};
export type ChatStartProjectResult = {
  ok: boolean;
  replayed: boolean;
  message: string;
  project: Record<string, JsonValue>;
  project_id: string;
  project_title: string;
  course_id: string | null;
  work_record_enabled: boolean;
  chat: ProjectChatDetail;
  link: ChatProjectLinkInfo;
};
export type ChatWorkspaceData = {
  chats: PrivateChatSummary[];
  linked_chats: LinkedChatSummary[];
  linkable_projects: ChatLinkTargetProject[];
  linkable_courses: ChatLinkTargetCourse[];
  projects_unavailable: boolean;
  projects_error: string;
  active_chat: PrivateChatDetail | null;
  chats_unavailable: boolean;
  chats_error: string;
  assistant: ChatAssistantInfo;
  budget: AssistantBudgetMeterData;
};
export type OutgoingDecision = 'withhold' | 'remove';
export type OutgoingMatch = components['schemas']['OutgoingMatch'];
export type OutgoingCoverage = components['schemas']['OutgoingCoverage'];
export type ChatOutgoingPrompt = {
  check_id: string;
  match_count: number;
  matches: OutgoingMatch[];
  allowed_decisions: OutgoingDecision[];
  allow_send_anyway: false;
  scope_note: string;
  coverage: OutgoingCoverage;
};
export type ChatSendResult = {
  status: 'completed' | 'stopped' | 'outgoing_check_required' | 'ask_to_continue';
  allow_send_anyway: false;
  outgoing_check: ChatOutgoingPrompt | null;
  pending_continuation?: ChatPendingContinuation | null;
  request_id: string;
  chat: PrivateChatDetail | null;
  user_turn: PrivateChatTurn | null;
  assistant_turn: PrivateChatTurn | null;
  budget: AssistantBudgetMeterData | null;
  settlement: Record<string, JsonValue> | null;
  message: string;
};
export type ChatDeleteResult = components['schemas']['ChatDeleteResponse'];
export type ChatCancelResult = components['schemas']['ChatCancelResponse'];

export interface ChatBudgetExceededDetails {
  period: string;
  limit_usd: string;
  spent_or_reserved_usd: string;
  remaining_usd: string;
  required_usd: string;
  suggested_raise_usd: string;
  can_raise: boolean;
  raise_endpoint: string;
}

export class ChatApiError extends ApiError {
  constructor(
    message: string,
    status: number,
    public code: string = 'chat_error',
    public budget?: AssistantBudgetMeterData,
    public budgetExceeded?: ChatBudgetExceededDetails,
    public suggestedLevel?: string | null,
    public suggestedModelId?: string | null,
    public suggestedModelLabel?: string | null,
    public uncertainCost?: boolean,
    public recordedChat?: ProjectChatDetail | null,
    public recordedUserTurn?: ProjectChatTurn | null,
    public recordedAssistantTurn?: ProjectChatTurn | null,
    public recordedPolicy?: ProjectChatPolicyInfo | null,
    public privateChat?: PrivateChatDetail | null,
    public privateUserTurn?: PrivateChatTurn | null,
    public privateAssistantTurn?: PrivateChatTurn | null,
    public pendingContinuation?: ChatPendingContinuation | null,
    public recordedCourseChat?: CourseChatDetail | null,
  ) {
    super(message, status);
    this.name = 'ChatApiError';
  }
}

export type ChatStreamEvent =
  | {
      type: 'status';
      stage: string;
      message: string;
      request_id?: string;
    }
  | {
      type: 'tool_step';
      stage: string;
      step_number: number;
      step_limit: number;
      active_ceiling: number;
      tool_name: string;
      message: string;
      request_id?: string;
    }
  | {
      type: 'tool_result';
      step_number: number;
      tool_name: string;
      status: 'completed' | 'refused' | 'error';
      summary: string;
      pointer_count: number;
      rule: string | null;
      request_id?: string;
    }
  | {
      type: 'ask_to_continue';
      replayed?: boolean;
      request_id?: string;
      continuation_id: string;
      decision: ChatStepCapDecision;
      pending_continuation: ChatPendingContinuation;
      chat: PrivateChatDetail;
      budget: AssistantBudgetMeterData;
      message: string;
    }
  | {
      type: 'outgoing_check_required';
      allow_send_anyway: false;
      outgoing_check: ChatOutgoingPrompt;
      request_id: string;
    }
  | {
      type: 'delta';
      text: string;
    }
  | {
      type: 'done';
      replayed?: boolean;
      request_id?: string;
      chat: PrivateChatDetail;
      user_turn: PrivateChatTurn;
      assistant_turn: PrivateChatTurn;
      budget: AssistantBudgetMeterData;
    }
  | {
      type: 'stopped';
      dispatched: boolean;
      request_id?: string;
      message: string;
      chat: PrivateChatDetail;
      user_turn: PrivateChatTurn | null;
      assistant_turn: PrivateChatTurn | null;
      budget: AssistantBudgetMeterData;
    }
  | {
      type: 'error';
      status_code?: number;
      code: string;
      error: string;
      budget?: AssistantBudgetMeterData;
      budget_exceeded?: ChatBudgetExceededDetails;
      suggested_level?: string | null;
      suggested_model_id?: string | null;
      suggested_model_label?: string | null;
      uncertain_cost?: boolean;
      chat?: PrivateChatDetail | null;
      user_turn?: PrivateChatTurn | null;
      assistant_turn?: PrivateChatTurn | null;
      pending_continuation?: ChatPendingContinuation | null;
    };

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value && typeof value === 'object' && !Array.isArray(value));
}

function isChatLevelKind(value: unknown): value is ChatLevelOptionKind {
  return value === 'everyday' || value === 'careful' || value === 'custom';
}

function isTurnRole(value: unknown): value is 'user' | 'assistant' {
  return value === 'user' || value === 'assistant';
}

function isTurnStatus(value: unknown): value is 'completed' | 'stopped' | 'error' {
  return value === 'completed' || value === 'stopped' || value === 'error';
}

function isJsonRecord(value: unknown): value is Record<string, JsonValue> {
  if (!isRecord(value)) return false;
  return true;
}

function parseOptionalString(value: unknown): string | null {
  return typeof value === 'string' ? value : null;
}

function parseOptionalNumber(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

function parseToolCallStatus(value: unknown): 'completed' | 'refused' | 'error' {
  if (value === 'refused' || value === 'error') return value;
  return 'completed';
}

export function parseChatToolCallRecord(raw: unknown): ChatToolCallRecord | null {
  if (!isRecord(raw) || typeof raw.tool_name !== 'string') return null;
  return {
    step_number: typeof raw.step_number === 'number' ? raw.step_number : 0,
    tool_name: raw.tool_name,
    call_id: parseOptionalString(raw.call_id),
    status: parseToolCallStatus(raw.status),
    status_line: typeof raw.status_line === 'string' ? raw.status_line : '',
    summary: typeof raw.summary === 'string' ? raw.summary : '',
    mode: parseOptionalString(raw.mode),
    semantic_active: typeof raw.semantic_active === 'boolean' ? raw.semantic_active : null,
    direct_count: parseOptionalNumber(raw.direct_count),
    connections_count: parseOptionalNumber(raw.connections_count),
    explicit_matches: parseOptionalNumber(raw.explicit_matches),
    inferred_matches: parseOptionalNumber(raw.inferred_matches),
    pointer_count: typeof raw.pointer_count === 'number' ? raw.pointer_count : 0,
    rule: parseOptionalString(raw.rule),
    policy_source: parseOptionalString(raw.policy_source),
    work_record_entry_id: parseOptionalString(raw.work_record_entry_id),
    work_record_seq: parseOptionalNumber(raw.work_record_seq),
  };
}

export function parseChatToolCalls(raw: unknown): ChatToolCallRecord[] {
  if (!Array.isArray(raw)) return [];
  const out: ChatToolCallRecord[] = [];
  for (const item of raw) {
    const parsed = parseChatToolCallRecord(item);
    if (parsed) out.push(parsed);
  }
  return out;
}

export function parseChatPassagePointer(raw: unknown): ChatPassagePointer | null {
  if (!isRecord(raw) || typeof raw.handle !== 'string' || !raw.handle) return null;
  let locator: ChatPassagePointerLocator | null = null;
  if (isRecord(raw.locator)) {
    locator = {
      kind: typeof raw.locator.kind === 'string' ? raw.locator.kind : '',
      value: typeof raw.locator.value === 'string' ? raw.locator.value : '',
      display: typeof raw.locator.display === 'string' ? raw.locator.display : '',
    };
  }
  return {
    handle: raw.handle,
    target_kind: typeof raw.target_kind === 'string' ? raw.target_kind : 'passage',
    work_id: typeof raw.work_id === 'string' ? raw.work_id : '',
    passage_id: parseOptionalString(raw.passage_id),
    unit_id: parseOptionalString(raw.unit_id),
    selection_id: parseOptionalString(raw.selection_id),
    section_id: parseOptionalString(raw.section_id),
    title: typeof raw.title === 'string' ? raw.title : '',
    authors: Array.isArray(raw.authors)
      ? raw.authors.filter((a): a is string => typeof a === 'string')
      : [],
    heading: parseOptionalString(raw.heading),
    locator,
    ai_permission: typeof raw.ai_permission === 'string' ? raw.ai_permission : 'local_only',
    pointer_only: typeof raw.pointer_only === 'boolean' ? raw.pointer_only : true,
    match_kind: parseOptionalString(raw.match_kind),
    match_label: parseOptionalString(raw.match_label),
    scripture_provenance: parseOptionalString(raw.scripture_provenance),
    scripture_label: parseOptionalString(raw.scripture_label),
    tool_name: parseOptionalString(raw.tool_name),
    referenced_in_reply:
      typeof raw.referenced_in_reply === 'boolean' ? raw.referenced_in_reply : false,
    available_locally: typeof raw.available_locally === 'boolean' ? raw.available_locally : false,
    read_url: parseOptionalString(raw.read_url),
    bookshare_reader_url: parseOptionalString(raw.bookshare_reader_url),
    bookshare_id: parseOptionalString(raw.bookshare_id),
  };
}

export function parseChatPassagePointers(raw: unknown): ChatPassagePointer[] {
  if (!Array.isArray(raw)) return [];
  const out: ChatPassagePointer[] = [];
  for (const item of raw) {
    const parsed = parseChatPassagePointer(item);
    if (parsed) out.push(parsed);
  }
  return out;
}

function parseStringList(raw: unknown): string[] {
  if (!Array.isArray(raw)) return [];
  return raw.filter((item): item is string => typeof item === 'string');
}

function parseOptionalLocator(raw: unknown): ChatPassagePointerLocator | null {
  if (!isRecord(raw)) return null;
  return {
    kind: typeof raw.kind === 'string' ? raw.kind : '',
    value: typeof raw.value === 'string' ? raw.value : '',
    display: typeof raw.display === 'string' ? raw.display : '',
  };
}

function parseSuggestionStatus(value: unknown): ChatSelectionSuggestionStatus {
  if (value === 'confirmed' || value === 'dismissed') return value;
  return 'pending';
}

export function parseChatSelectionSuggestion(raw: unknown): ChatSelectionSuggestion | null {
  if (!isRecord(raw) || typeof raw.id !== 'string' || !raw.id) return null;
  const homeKind: 'private' | 'project' = raw.home_kind === 'project' ? 'project' : 'private';
  return {
    id: raw.id,
    chat_id: typeof raw.chat_id === 'string' ? raw.chat_id : '',
    turn_id: typeof raw.turn_id === 'string' ? raw.turn_id : '',
    home_kind: homeKind,
    project_id: parseOptionalString(raw.project_id),
    status: parseSuggestionStatus(raw.status),
    work_id: typeof raw.work_id === 'string' ? raw.work_id : '',
    work_title: typeof raw.work_title === 'string' ? raw.work_title : '',
    unit_id: typeof raw.unit_id === 'string' ? raw.unit_id : '',
    unit_title: typeof raw.unit_title === 'string' ? raw.unit_title : '',
    passage_id: parseOptionalString(raw.passage_id),
    pointer_handle: parseOptionalString(raw.pointer_handle),
    ai_permission: typeof raw.ai_permission === 'string' ? raw.ai_permission : 'local_only',
    pointer_only: typeof raw.pointer_only === 'boolean' ? raw.pointer_only : true,
    reason: typeof raw.reason === 'string' ? raw.reason : '',
    available_locally: typeof raw.available_locally === 'boolean' ? raw.available_locally : false,
    unavailable_reason: parseOptionalString(raw.unavailable_reason),
    preview_text: typeof raw.preview_text === 'string' ? raw.preview_text : '',
    char_count: typeof raw.char_count === 'number' ? raw.char_count : 0,
    block_count: typeof raw.block_count === 'number' ? raw.block_count : 0,
    locator: parseOptionalLocator(raw.locator),
    attribution: typeof raw.attribution === 'string' ? raw.attribution : '',
    warnings: parseStringList(raw.warnings),
    read_url: parseOptionalString(raw.read_url),
    bookshare_reader_url: parseOptionalString(raw.bookshare_reader_url),
    bookshare_id: parseOptionalString(raw.bookshare_id),
    selection_id: parseOptionalString(raw.selection_id),
    receipt_id: parseOptionalString(raw.receipt_id),
    selection_url: parseOptionalString(raw.selection_url),
    citation_url: parseOptionalString(raw.citation_url),
    provenance: parseOptionalString(raw.provenance),
    dismiss_reason: parseOptionalString(raw.dismiss_reason),
    suggestion_work_record_entry_id: parseOptionalString(raw.suggestion_work_record_entry_id),
    suggestion_work_record_seq: parseOptionalNumber(raw.suggestion_work_record_seq),
    decision_work_record_entry_id: parseOptionalString(raw.decision_work_record_entry_id),
    decision_work_record_seq: parseOptionalNumber(raw.decision_work_record_seq),
    work_record_entry_id: parseOptionalString(raw.work_record_entry_id),
    work_record_seq: parseOptionalNumber(raw.work_record_seq),
    created_at: typeof raw.created_at === 'string' ? raw.created_at : '',
    decided_at: parseOptionalString(raw.decided_at),
  };
}

export function parseChatSelectionSuggestions(raw: unknown): ChatSelectionSuggestion[] {
  if (!Array.isArray(raw)) return [];
  const out: ChatSelectionSuggestion[] = [];
  for (const item of raw) {
    const parsed = parseChatSelectionSuggestion(item);
    if (parsed) out.push(parsed);
  }
  return out;
}

function replaceSuggestionInList(
  suggestions: ChatSelectionSuggestion[] | undefined,
  updated: ChatSelectionSuggestion,
): ChatSelectionSuggestion[] | undefined {
  if (!suggestions || suggestions.length === 0) return suggestions;
  let changed = false;
  const next = suggestions.map((item) => {
    if (item.id !== updated.id) return item;
    if (item.status !== 'pending' && updated.status === 'pending') return item;
    changed = true;
    return updated;
  });
  return changed ? next : suggestions;
}

export function mergeSuggestionDecisionIntoPrivateChat(
  prev: PrivateChatDetail,
  updatedSuggestion: ChatSelectionSuggestion,
  incomingChat: PrivateChatDetail,
): PrivateChatDetail {
  if (prev.id !== incomingChat.id) return prev;
  const nextTurns = prev.turns.map((turn) => {
    const nextSuggs = replaceSuggestionInList(turn.suggested_selections, updatedSuggestion);
    return nextSuggs === turn.suggested_selections
      ? turn
      : { ...turn, suggested_selections: nextSuggs };
  });
  const nextPending = prev.pending_continuation
    ? (() => {
        const nextSuggs = replaceSuggestionInList(
          prev.pending_continuation.suggested_selections,
          updatedSuggestion,
        );
        return nextSuggs === prev.pending_continuation.suggested_selections
          ? prev.pending_continuation
          : { ...prev.pending_continuation, suggested_selections: nextSuggs };
      })()
    : prev.pending_continuation;
  const nextUpdatedAt =
    incomingChat.updated_at > prev.updated_at ? incomingChat.updated_at : prev.updated_at;
  return {
    ...prev,
    updated_at: nextUpdatedAt,
    turns: nextTurns,
    pending_continuation: nextPending,
  };
}

export function mergeSuggestionDecisionIntoProjectChat(
  prev: ProjectChatDetail,
  updatedSuggestion: ChatSelectionSuggestion,
  incomingChat: ProjectChatDetail,
): ProjectChatDetail {
  if (prev.id !== incomingChat.id) return prev;
  const updateTurnList = (turns: ProjectChatTurn[]) =>
    turns.map((turn) => {
      const nextSuggs = replaceSuggestionInList(turn.suggested_selections, updatedSuggestion);
      return nextSuggs === turn.suggested_selections
        ? turn
        : { ...turn, suggested_selections: nextSuggs };
    });
  const nextTurns = updateTurnList(prev.turns);
  const nextAllTurns = updateTurnList(prev.all_turns);
  const nextPending = prev.pending_continuation
    ? (() => {
        const nextSuggs = replaceSuggestionInList(
          prev.pending_continuation.suggested_selections,
          updatedSuggestion,
        );
        return nextSuggs === prev.pending_continuation.suggested_selections
          ? prev.pending_continuation
          : { ...prev.pending_continuation, suggested_selections: nextSuggs };
      })()
    : prev.pending_continuation;
  const nextUpdatedAt =
    incomingChat.updated_at > prev.updated_at ? incomingChat.updated_at : prev.updated_at;
  const nextBelongsToWorkRecord =
    prev.belongs_to_work_record || incomingChat.belongs_to_work_record;
  const nextDeletable = prev.deletable && incomingChat.deletable;
  const nextDeleteBlockedReason = nextDeletable
    ? ''
    : prev.delete_blocked_reason || incomingChat.delete_blocked_reason;
  return {
    ...prev,
    updated_at: nextUpdatedAt,
    belongs_to_work_record: nextBelongsToWorkRecord,
    deletable: nextDeletable,
    delete_blocked_reason: nextDeleteBlockedReason,
    turns: nextTurns,
    all_turns: nextAllTurns,
    pending_continuation: nextPending,
  };
}

function parseChatCitationDraftComponent(raw: unknown): ChatCitationDraftComponent | null {
  if (!isRecord(raw)) return null;
  return {
    citation_id: typeof raw.citation_id === 'string' ? raw.citation_id : '',
    segment_id: parseOptionalString(raw.segment_id),
    full_note: typeof raw.full_note === 'string' ? raw.full_note : '',
    short_note: typeof raw.short_note === 'string' ? raw.short_note : '',
    bibliography: typeof raw.bibliography === 'string' ? raw.bibliography : '',
    ready: typeof raw.ready === 'boolean' ? raw.ready : false,
    needs_review: typeof raw.needs_review === 'boolean' ? raw.needs_review : true,
    missing_fields: parseStringList(raw.missing_fields),
    review_fields: parseStringList(raw.review_fields),
    warnings: parseStringList(raw.warnings),
  };
}

export function parseChatCitationDraft(raw: unknown): ChatCitationDraft | null {
  if (!isRecord(raw) || typeof raw.target_id !== 'string' || !raw.target_id) return null;
  const comps: ChatCitationDraftComponent[] = [];
  if (Array.isArray(raw.components)) {
    for (const item of raw.components) {
      const parsed = parseChatCitationDraftComponent(item);
      if (parsed) comps.push(parsed);
    }
  }
  return {
    citation_id: typeof raw.citation_id === 'string' ? raw.citation_id : '',
    style: typeof raw.style === 'string' ? raw.style : 'chicago-18-notes-bibliography',
    style_name:
      typeof raw.style_name === 'string'
        ? raw.style_name
        : 'Chicago 18th edition (Notes and Bibliography)',
    target_scope: typeof raw.target_scope === 'string' ? raw.target_scope : 'passage',
    target_id: raw.target_id,
    segment_id: parseOptionalString(raw.segment_id),
    work_id: typeof raw.work_id === 'string' ? raw.work_id : '',
    work_title: typeof raw.work_title === 'string' ? raw.work_title : '',
    pointer_handle: parseOptionalString(raw.pointer_handle),
    pointer_only: typeof raw.pointer_only === 'boolean' ? raw.pointer_only : false,
    full_note: typeof raw.full_note === 'string' ? raw.full_note : '',
    short_note: typeof raw.short_note === 'string' ? raw.short_note : '',
    bibliography: typeof raw.bibliography === 'string' ? raw.bibliography : '',
    ready: typeof raw.ready === 'boolean' ? raw.ready : false,
    needs_review: typeof raw.needs_review === 'boolean' ? raw.needs_review : true,
    missing_fields: parseStringList(raw.missing_fields),
    review_fields: parseStringList(raw.review_fields),
    warnings: parseStringList(raw.warnings),
    locator: parseOptionalLocator(raw.locator),
    supplied_locator: parseOptionalString(raw.supplied_locator),
    local_citation_url: typeof raw.local_citation_url === 'string' ? raw.local_citation_url : '',
    total_component_count:
      typeof raw.total_component_count === 'number' && Number.isFinite(raw.total_component_count)
        ? raw.total_component_count
        : comps.length,
    components_truncated:
      typeof raw.components_truncated === 'boolean' ? raw.components_truncated : false,
    components: comps,
  };
}

export function parseChatCitationDrafts(raw: unknown): ChatCitationDraft[] {
  if (!Array.isArray(raw)) return [];
  const out: ChatCitationDraft[] = [];
  for (const item of raw) {
    const parsed = parseChatCitationDraft(item);
    if (parsed) out.push(parsed);
  }
  return out;
}

export function parseChatStepCapDecision(raw: unknown, status = 500): ChatStepCapDecision {
  if (
    !isRecord(raw) ||
    typeof raw.allowed !== 'boolean' ||
    typeof raw.ask_to_continue !== 'boolean' ||
    typeof raw.can_continue !== 'boolean' ||
    typeof raw.hard_limit_reached !== 'boolean' ||
    typeof raw.next_step_number !== 'number' ||
    typeof raw.steps_taken !== 'number' ||
    typeof raw.step_limit !== 'number' ||
    typeof raw.active_ceiling !== 'number'
  ) {
    throw new ChatApiError('Incomplete tool-step decision payload from the library.', status);
  }
  return {
    allowed: raw.allowed,
    ask_to_continue: raw.ask_to_continue,
    can_continue: raw.can_continue,
    hard_limit_reached: raw.hard_limit_reached,
    next_step_number: raw.next_step_number,
    steps_taken: raw.steps_taken,
    step_limit: raw.step_limit,
    active_ceiling: raw.active_ceiling,
    continuations_granted:
      typeof raw.continuations_granted === 'number' ? raw.continuations_granted : 0,
    max_total_steps: typeof raw.max_total_steps === 'number' ? raw.max_total_steps : 24,
    remaining_in_window: typeof raw.remaining_in_window === 'number' ? raw.remaining_in_window : 0,
    remaining_total: typeof raw.remaining_total === 'number' ? raw.remaining_total : 0,
    prompt_message: typeof raw.prompt_message === 'string' ? raw.prompt_message : '',
  };
}

export function parseChatPendingContinuation(
  raw: unknown,
  status = 500,
): ChatPendingContinuation | null {
  if (raw === null || raw === undefined) return null;
  if (
    !isRecord(raw) ||
    typeof raw.id !== 'string' ||
    typeof raw.chat_id !== 'string' ||
    (raw.home_kind !== 'private' && raw.home_kind !== 'project') ||
    typeof raw.request_id !== 'string' ||
    typeof raw.provider !== 'string' ||
    typeof raw.requested_model !== 'string' ||
    !isChatLevelKind(raw.level) ||
    typeof raw.created_at !== 'string' ||
    typeof raw.updated_at !== 'string'
  ) {
    throw new ChatApiError('Incomplete paused continuation payload from the library.', status);
  }
  return {
    id: raw.id,
    chat_id: raw.chat_id,
    home_kind: raw.home_kind,
    project_id: parseOptionalString(raw.project_id),
    request_id: raw.request_id,
    user_turn_id: parseOptionalString(raw.user_turn_id),
    provider: raw.provider,
    requested_model: raw.requested_model,
    reported_model:
      typeof raw.reported_model === 'string' ? raw.reported_model : raw.requested_model,
    level: raw.level,
    level_label: typeof raw.level_label === 'string' ? raw.level_label : raw.level,
    steps_taken: typeof raw.steps_taken === 'number' ? raw.steps_taken : 0,
    decision: parseChatStepCapDecision(raw.decision, status),
    tool_calls: parseChatToolCalls(raw.tool_calls),
    passage_pointers: parseChatPassagePointers(raw.passage_pointers),
    suggested_selections: parseChatSelectionSuggestions(raw.suggested_selections),
    citation_drafts: parseChatCitationDrafts(raw.citation_drafts),
    created_at: raw.created_at,
    updated_at: raw.updated_at,
  };
}

function parseBudgetMeter(raw: unknown): AssistantBudgetMeterData | undefined {
  if (!isRecord(raw)) return undefined;
  if (
    typeof raw.accepted !== 'boolean' ||
    typeof raw.summary_text !== 'string' ||
    typeof raw.effective_limit_usd !== 'string' ||
    typeof raw.spent_or_reserved_usd !== 'string' ||
    typeof raw.remaining_usd !== 'string' ||
    typeof raw.spent_display !== 'string' ||
    typeof raw.limit_display !== 'string' ||
    typeof raw.remaining_display !== 'string' ||
    typeof raw.percent_used !== 'number' ||
    (raw.threshold_level !== 'normal' &&
      raw.threshold_level !== 'warning_80' &&
      raw.threshold_level !== 'limit_100') ||
    typeof raw.at_limit !== 'boolean' ||
    typeof raw.can_spend !== 'boolean' ||
    typeof raw.period !== 'string' ||
    typeof raw.timezone !== 'string' ||
    typeof raw.suggested_raise_usd !== 'string' ||
    typeof raw.can_raise !== 'boolean'
  ) {
    return undefined;
  }
  const raises: AssistantBudgetMeterData['raises'] = [];
  if (Array.isArray(raw.raises)) {
    for (const item of raw.raises) {
      if (
        isRecord(item) &&
        typeof item.raise_id === 'string' &&
        typeof item.period === 'string' &&
        typeof item.amount_usd === 'string' &&
        typeof item.previous_limit_usd === 'string' &&
        typeof item.new_limit_usd === 'string' &&
        typeof item.reason === 'string' &&
        typeof item.created_at === 'string'
      ) {
        raises.push({
          raise_id: item.raise_id,
          period: item.period,
          amount_usd: item.amount_usd,
          previous_limit_usd: item.previous_limit_usd,
          new_limit_usd: item.new_limit_usd,
          reason: item.reason,
          created_at: item.created_at,
          request_id: parseOptionalString(item.request_id),
        });
      }
    }
  }
  return {
    accepted: raw.accepted,
    accepted_at: parseOptionalString(raw.accepted_at),
    approval_evidence: parseOptionalString(raw.approval_evidence),
    suggested_monthly_usd:
      typeof raw.suggested_monthly_usd === 'string' ? raw.suggested_monthly_usd : '10',
    base_monthly_usd:
      typeof raw.base_monthly_usd === 'string' ? raw.base_monthly_usd : raw.effective_limit_usd,
    raised_this_month_usd:
      typeof raw.raised_this_month_usd === 'string' ? raw.raised_this_month_usd : '0',
    effective_limit_usd: raw.effective_limit_usd,
    spent_or_reserved_usd: raw.spent_or_reserved_usd,
    remaining_usd: raw.remaining_usd,
    spent_display: raw.spent_display,
    limit_display: raw.limit_display,
    remaining_display: raw.remaining_display,
    percent_used: raw.percent_used,
    threshold_level: raw.threshold_level,
    at_limit: raw.at_limit,
    can_spend: raw.can_spend,
    paused_reason: parseOptionalString(raw.paused_reason),
    summary_text: raw.summary_text,
    announcement_text: parseOptionalString(raw.announcement_text),
    announcement_key: parseOptionalString(raw.announcement_key),
    period: raw.period,
    timezone: raw.timezone,
    timezone_inherited: typeof raw.timezone_inherited === 'boolean' ? raw.timezone_inherited : true,
    resets_at: typeof raw.resets_at === 'string' ? raw.resets_at : '',
    requests: typeof raw.requests === 'number' ? raw.requests : 0,
    actual_tokens: typeof raw.actual_tokens === 'number' ? raw.actual_tokens : 0,
    uncertain_reservations:
      typeof raw.uncertain_reservations === 'number' ? raw.uncertain_reservations : 0,
    estimated_holds: typeof raw.estimated_holds === 'number' ? raw.estimated_holds : 0,
    raises,
    suggested_raise_usd: raw.suggested_raise_usd,
    can_raise: raw.can_raise,
    tool_step_cap: typeof raw.tool_step_cap === 'number' ? raw.tool_step_cap : 8,
    careful_cost_note: parseOptionalString(raw.careful_cost_note),
    unavailable: typeof raw.unavailable === 'boolean' ? raw.unavailable : false,
    error: parseOptionalString(raw.error),
  };
}

function parseBudgetExceeded(raw: unknown): ChatBudgetExceededDetails | undefined {
  if (!isRecord(raw)) return undefined;
  if (
    typeof raw.period !== 'string' ||
    typeof raw.limit_usd !== 'string' ||
    typeof raw.spent_or_reserved_usd !== 'string' ||
    typeof raw.remaining_usd !== 'string' ||
    typeof raw.required_usd !== 'string' ||
    typeof raw.suggested_raise_usd !== 'string' ||
    typeof raw.can_raise !== 'boolean'
  ) {
    return undefined;
  }
  return {
    period: raw.period,
    limit_usd: raw.limit_usd,
    spent_or_reserved_usd: raw.spent_or_reserved_usd,
    remaining_usd: raw.remaining_usd,
    required_usd: raw.required_usd,
    suggested_raise_usd: raw.suggested_raise_usd,
    can_raise: raw.can_raise,
    raise_endpoint:
      typeof raw.raise_endpoint === 'string' ? raw.raise_endpoint : '/api/assistant/budget/raise',
  };
}

export function parsePrivateChatSummary(raw: unknown, status = 500): PrivateChatSummary {
  if (!isRecord(raw)) {
    throw new ChatApiError('Unexpected private chat summary from the library.', status);
  }
  if (
    typeof raw.id !== 'string' ||
    typeof raw.title !== 'string' ||
    !isChatLevelKind(raw.level) ||
    typeof raw.created_at !== 'string' ||
    typeof raw.updated_at !== 'string'
  ) {
    throw new ChatApiError('Incomplete private chat summary from the library.', status);
  }
  return {
    id: raw.id,
    home_kind: 'private',
    title: raw.title,
    title_custom: typeof raw.title_custom === 'boolean' ? raw.title_custom : false,
    level: raw.level,
    level_label: typeof raw.level_label === 'string' ? raw.level_label : raw.level,
    turn_count: typeof raw.turn_count === 'number' ? raw.turn_count : 0,
    belongs_to_work_record: false,
    deletable: true,
    created_at: raw.created_at,
    updated_at: raw.updated_at,
  };
}

export function parsePrivateChatTurn(raw: unknown, status = 500): PrivateChatTurn {
  if (!isRecord(raw)) {
    throw new ChatApiError('Unexpected chat turn from the library.', status);
  }
  if (
    typeof raw.id !== 'string' ||
    typeof raw.chat_id !== 'string' ||
    typeof raw.turn_index !== 'number' ||
    !isTurnRole(raw.role) ||
    typeof raw.content !== 'string' ||
    typeof raw.provider !== 'string' ||
    typeof raw.model !== 'string' ||
    typeof raw.requested_model !== 'string' ||
    !isChatLevelKind(raw.level) ||
    typeof raw.instruction_version !== 'string' ||
    typeof raw.created_at !== 'string'
  ) {
    throw new ChatApiError('Incomplete chat turn from the library.', status);
  }
  return {
    id: raw.id,
    chat_id: raw.chat_id,
    turn_index: raw.turn_index,
    role: raw.role,
    content: raw.content,
    provider: raw.provider,
    model: raw.model,
    requested_model: raw.requested_model,
    level: raw.level,
    level_label: typeof raw.level_label === 'string' ? raw.level_label : raw.level,
    instruction_version: raw.instruction_version,
    status: isTurnStatus(raw.status) ? raw.status : 'completed',
    finish_reason: parseOptionalString(raw.finish_reason),
    request_id: parseOptionalString(raw.request_id),
    usage: isJsonRecord(raw.usage) ? raw.usage : null,
    cost_usd: parseOptionalString(raw.cost_usd),
    cost_basis: parseOptionalString(raw.cost_basis),
    outgoing_check: isJsonRecord(raw.outgoing_check) ? raw.outgoing_check : null,
    has_restored_withheld:
      typeof raw.has_restored_withheld === 'boolean' ? raw.has_restored_withheld : false,
    tool_calls: parseChatToolCalls(raw.tool_calls),
    passage_pointers: parseChatPassagePointers(raw.passage_pointers),
    suggested_selections: parseChatSelectionSuggestions(raw.suggested_selections),
    citation_drafts: parseChatCitationDrafts(raw.citation_drafts),
    created_at: raw.created_at,
  };
}

export function parsePrivateChatDetail(raw: unknown, status = 500): PrivateChatDetail {
  const summary = parsePrivateChatSummary(raw, status);
  if (!isRecord(raw) || !Array.isArray(raw.turns)) {
    throw new ChatApiError('Incomplete private chat turns from the library.', status);
  }
  return {
    ...summary,
    turns: raw.turns.map((turn) => parsePrivateChatTurn(turn, status)),
    pending_continuation: parseChatPendingContinuation(raw.pending_continuation, status),
  };
}

type OutgoingMatchSource = components['schemas']['OutgoingMatchSource'];
type OutgoingMatchLocator = components['schemas']['OutgoingMatchLocator'];
type OutgoingAdditionalSource = components['schemas']['OutgoingAdditionalSource'];

function parseOutgoingMatchSource(raw: unknown, status: number): OutgoingMatchSource {
  if (!isRecord(raw)) {
    throw new ChatApiError('Invalid outgoing-check source payload.', status);
  }
  if (
    typeof raw.work_id !== 'string' ||
    typeof raw.work_title !== 'string' ||
    typeof raw.author !== 'string' ||
    typeof raw.section_id !== 'string' ||
    typeof raw.section_title !== 'string' ||
    typeof raw.passage_id !== 'string' ||
    typeof raw.permission_origin !== 'string' ||
    typeof raw.permission_reason !== 'string'
  ) {
    throw new ChatApiError('Incomplete outgoing-check source metadata.', status);
  }
  const role =
    raw.contributor_role === 'author' ||
    raw.contributor_role === 'editor' ||
    raw.contributor_role === 'unknown'
      ? raw.contributor_role
      : 'author';
  return {
    work_id: raw.work_id,
    work_title: raw.work_title,
    author: raw.author,
    editors: typeof raw.editors === 'string' ? raw.editors : '',
    contributor_role: role,
    section_id: raw.section_id,
    section_title: raw.section_title,
    passage_id: raw.passage_id,
    ai_permission: 'local_only',
    permission_origin: raw.permission_origin,
    permission_reason: raw.permission_reason,
  };
}

function parseOutgoingMatchLocator(raw: unknown, status: number): OutgoingMatchLocator {
  if (!isRecord(raw)) {
    throw new ChatApiError('Invalid outgoing-check locator payload.', status);
  }
  if (
    typeof raw.rung !== 'string' ||
    typeof raw.display !== 'string' ||
    typeof raw.value !== 'string' ||
    typeof raw.origin !== 'string' ||
    typeof raw.origin_label !== 'string' ||
    typeof raw.uses_page_witness !== 'boolean'
  ) {
    throw new ChatApiError('Incomplete outgoing-check locator metadata.', status);
  }
  return {
    rung: raw.rung,
    display: raw.display,
    value: raw.value,
    origin: raw.origin,
    origin_label: raw.origin_label,
    uses_page_witness: raw.uses_page_witness,
    verified: typeof raw.verified === 'boolean' ? raw.verified : null,
  };
}

function parseOutgoingAdditionalSource(
  raw: unknown,
  status: number,
): OutgoingAdditionalSource | null {
  if (!isRecord(raw)) return null;
  if (typeof raw.span_start !== 'number' || typeof raw.span_end !== 'number') {
    return null;
  }
  return {
    source: parseOutgoingMatchSource(raw.source, status),
    locator: parseOutgoingMatchLocator(raw.locator, status),
    span_start: raw.span_start,
    span_end: raw.span_end,
  };
}

function parseOutgoingMatch(raw: unknown, status: number): OutgoingMatch {
  if (!isRecord(raw)) {
    throw new ChatApiError('Invalid outgoing-check match payload.', status);
  }
  if (
    typeof raw.match_id !== 'string' ||
    typeof raw.number !== 'number' ||
    typeof raw.placeholder !== 'string' ||
    (raw.match_kind !== 'exact' && raw.match_kind !== 'near_exact') ||
    typeof raw.matched_word_count !== 'number' ||
    typeof raw.similarity !== 'number' ||
    !isRecord(raw.source) ||
    !isRecord(raw.locator) ||
    !isRecord(raw.span)
  ) {
    throw new ChatApiError('Incomplete outgoing-check match payload.', status);
  }
  const span = raw.span;
  if (
    typeof span.start !== 'number' ||
    typeof span.end !== 'number' ||
    typeof span.length !== 'number' ||
    typeof span.area !== 'string' ||
    typeof span.draft_location !== 'string' ||
    typeof span.segment_start !== 'number' ||
    typeof span.segment_end !== 'number' ||
    typeof span.matched_text !== 'string' ||
    typeof span.matched_text_sha256 !== 'string'
  ) {
    throw new ChatApiError('Incomplete outgoing-check match metadata.', status);
  }
  const additionalSources: OutgoingAdditionalSource[] = [];
  if (Array.isArray(raw.additional_sources)) {
    for (const extra of raw.additional_sources) {
      const parsedExtra = parseOutgoingAdditionalSource(extra, status);
      if (parsedExtra) additionalSources.push(parsedExtra);
    }
  }
  return {
    match_id: raw.match_id,
    number: raw.number,
    placeholder: raw.placeholder,
    match_kind: raw.match_kind,
    matched_word_count: raw.matched_word_count,
    similarity: raw.similarity,
    alterations_tolerated: Array.isArray(raw.alterations_tolerated)
      ? raw.alterations_tolerated.filter((item): item is string => typeof item === 'string')
      : [],
    source: parseOutgoingMatchSource(raw.source, status),
    locator: parseOutgoingMatchLocator(raw.locator, status),
    additional_sources: additionalSources,
    span: {
      start: span.start,
      end: span.end,
      length: span.length,
      area: span.area,
      paragraph_index: typeof span.paragraph_index === 'number' ? span.paragraph_index : null,
      note_id: parseOptionalString(span.note_id),
      draft_location: span.draft_location,
      segment_start: span.segment_start,
      segment_end: span.segment_end,
      matched_text: span.matched_text,
      matched_text_sha256: span.matched_text_sha256,
    },
  };
}

function parseOutgoingPrompt(raw: unknown, status: number): ChatOutgoingPrompt {
  if (!isRecord(raw)) {
    throw new ChatApiError('Invalid outgoing-check prompt payload.', status);
  }
  if (
    typeof raw.check_id !== 'string' ||
    typeof raw.match_count !== 'number' ||
    !Array.isArray(raw.matches) ||
    typeof raw.scope_note !== 'string' ||
    !isRecord(raw.coverage)
  ) {
    throw new ChatApiError('Incomplete outgoing-check prompt payload.', status);
  }
  const cov = raw.coverage;
  if (
    typeof cov.local_only_work_count !== 'number' ||
    typeof cov.indexed_local_only_work_count !== 'number' ||
    typeof cov.unindexed_local_only_work_count !== 'number' ||
    typeof cov.index_available !== 'boolean' ||
    typeof cov.scope_note !== 'string'
  ) {
    throw new ChatApiError('Incomplete outgoing-check coverage metadata.', status);
  }
  const coverage: OutgoingCoverage = {
    scope: 'indexed_local_only_quotations',
    local_only_work_count: cov.local_only_work_count,
    indexed_local_only_work_count: cov.indexed_local_only_work_count,
    unindexed_local_only_work_count: cov.unindexed_local_only_work_count,
    stale_local_only_work_count:
      typeof cov.stale_local_only_work_count === 'number' ? cov.stale_local_only_work_count : 0,
    index_available: cov.index_available,
    incomplete: typeof cov.incomplete === 'boolean' ? cov.incomplete : false,
    matches_paraphrase: false,
    scope_note: cov.scope_note,
    warnings: Array.isArray(cov.warnings)
      ? cov.warnings.filter((item): item is string => typeof item === 'string')
      : [],
  };
  return {
    check_id: raw.check_id,
    match_count: raw.match_count,
    matches: raw.matches.map((m) => parseOutgoingMatch(m, status)),
    allowed_decisions: ['withhold', 'remove'],
    allow_send_anyway: false,
    scope_note: raw.scope_note,
    coverage,
  };
}

export function parseChatWorkspaceData(raw: unknown, status = 500): ChatWorkspaceData {
  if (!isRecord(raw)) {
    throw new ChatApiError('Unexpected chat workspace payload from the library.', status);
  }
  if (!Array.isArray(raw.chats) || !isRecord(raw.assistant)) {
    throw new ChatApiError('Incomplete chat workspace payload from the library.', status);
  }
  const budget = parseBudgetMeter(raw.budget);
  if (!budget) {
    throw new ChatApiError('Incomplete assistant budget meter in chat workspace.', status);
  }
  const asst = raw.assistant;
  if (
    typeof asst.enabled !== 'boolean' ||
    typeof asst.provider !== 'string' ||
    typeof asst.provider_display_name !== 'string' ||
    !isChatLevelKind(asst.default_level) ||
    typeof asst.credential_present !== 'boolean' ||
    typeof asst.can_chat !== 'boolean' ||
    typeof asst.instruction_version !== 'string'
  ) {
    throw new ChatApiError('Incomplete assistant metadata in chat workspace.', status);
  }
  const levelOptions: ChatLevelOption[] = [];
  if (Array.isArray(asst.level_options)) {
    for (const item of asst.level_options) {
      if (
        isRecord(item) &&
        isChatLevelKind(item.level) &&
        typeof item.label === 'string' &&
        typeof item.description === 'string' &&
        typeof item.model_id === 'string' &&
        typeof item.display_name === 'string'
      ) {
        levelOptions.push({
          level: item.level,
          label: item.label,
          description: item.description,
          model_id: item.model_id,
          display_name: item.display_name,
          input_usd_per_million: parseOptionalString(item.input_usd_per_million),
          output_usd_per_million: parseOptionalString(item.output_usd_per_million),
          cost_note: parseOptionalString(item.cost_note),
        });
      }
    }
  }
  return {
    chats: raw.chats.map((item) => parsePrivateChatSummary(item, status)),
    linked_chats: Array.isArray(raw.linked_chats)
      ? raw.linked_chats
          .map((item) => parseLinkedChatSummary(item))
          .filter((item): item is LinkedChatSummary => item !== null)
      : [],
    linkable_projects: Array.isArray(raw.linkable_projects)
      ? raw.linkable_projects
          .map((item) => parseChatLinkTargetProject(item))
          .filter((item): item is ChatLinkTargetProject => item !== null)
      : [],
    linkable_courses: Array.isArray(raw.linkable_courses)
      ? raw.linkable_courses
          .map((item) => parseChatLinkTargetCourse(item))
          .filter((item): item is ChatLinkTargetCourse => item !== null)
      : [],
    projects_unavailable:
      typeof raw.projects_unavailable === 'boolean' ? raw.projects_unavailable : false,
    projects_error: typeof raw.projects_error === 'string' ? raw.projects_error : '',
    active_chat:
      raw.active_chat !== null && raw.active_chat !== undefined
        ? parsePrivateChatDetail(raw.active_chat, status)
        : null,
    chats_unavailable: typeof raw.chats_unavailable === 'boolean' ? raw.chats_unavailable : false,
    chats_error: typeof raw.chats_error === 'string' ? raw.chats_error : '',
    assistant: {
      enabled: asst.enabled,
      provider: asst.provider,
      provider_display_name: asst.provider_display_name,
      default_level: asst.default_level,
      credential_present: asst.credential_present,
      credential_source_label:
        typeof asst.credential_source_label === 'string'
          ? asst.credential_source_label
          : 'Not configured',
      keychain_error: parseOptionalString(asst.keychain_error),
      can_chat: asst.can_chat,
      blocker_reason: typeof asst.blocker_reason === 'string' ? asst.blocker_reason : '',
      careful_cost_note: parseOptionalString(asst.careful_cost_note),
      level_options: levelOptions,
      instruction_version: asst.instruction_version,
      instruction_doc_path:
        typeof asst.instruction_doc_path === 'string'
          ? asst.instruction_doc_path
          : 'docs/assistant-instructions.md',
      catalog_version: typeof asst.catalog_version === 'string' ? asst.catalog_version : '',
    },
    budget,
  };
}

export function parseChatSendResult(raw: unknown, status = 500): ChatSendResult {
  if (!isRecord(raw)) {
    throw new ChatApiError('Unexpected chat send response from the library.', status);
  }
  if (
    raw.status !== 'completed' &&
    raw.status !== 'stopped' &&
    raw.status !== 'outgoing_check_required' &&
    raw.status !== 'ask_to_continue'
  ) {
    throw new ChatApiError('Incomplete chat send response from the library.', status);
  }
  return {
    status: raw.status,
    allow_send_anyway: false,
    outgoing_check:
      raw.outgoing_check !== null && raw.outgoing_check !== undefined
        ? parseOutgoingPrompt(raw.outgoing_check, status)
        : null,
    pending_continuation: parseChatPendingContinuation(raw.pending_continuation, status),
    request_id: typeof raw.request_id === 'string' ? raw.request_id : '',
    chat:
      raw.chat !== null && raw.chat !== undefined ? parsePrivateChatDetail(raw.chat, status) : null,
    user_turn:
      raw.user_turn !== null && raw.user_turn !== undefined
        ? parsePrivateChatTurn(raw.user_turn, status)
        : null,
    assistant_turn:
      raw.assistant_turn !== null && raw.assistant_turn !== undefined
        ? parsePrivateChatTurn(raw.assistant_turn, status)
        : null,
    budget: parseBudgetMeter(raw.budget) ?? null,
    settlement: isJsonRecord(raw.settlement) ? raw.settlement : null,
    message: typeof raw.message === 'string' ? raw.message : '',
  };
}

function buildErrorFromPayload(
  raw: unknown,
  status: number,
  options: { isProject?: boolean; isCourse?: boolean } = {},
): ChatApiError {
  if (isRecord(raw) && typeof raw.error === 'string') {
    let recordedChat: ProjectChatDetail | null | undefined;
    let recordedCourseChat: CourseChatDetail | null | undefined;
    let recordedUserTurn: ProjectChatTurn | null | undefined;
    let recordedAssistantTurn: ProjectChatTurn | null | undefined;
    let recordedPolicy: ProjectChatPolicyInfo | null | undefined;
    let privateChat: PrivateChatDetail | null | undefined;
    let privateUserTurn: PrivateChatTurn | null | undefined;
    let privateAssistantTurn: PrivateChatTurn | null | undefined;
    let pendingContinuation: ChatPendingContinuation | null | undefined;
    if (options.isProject || options.isCourse) {
      if (isRecord(raw.chat)) {
        if (options.isCourse) {
          try {
            recordedCourseChat = parseCourseChatDetail(raw.chat, status);
          } catch {
            recordedCourseChat = null;
          }
        } else {
          try {
            recordedChat = parseProjectChatDetail(raw.chat, status);
          } catch {
            recordedChat = null;
          }
        }
      }
      if (isRecord(raw.user_turn)) {
        try {
          recordedUserTurn = parseProjectChatTurn(raw.user_turn, status);
        } catch {
          recordedUserTurn = null;
        }
      }
      if (isRecord(raw.assistant_turn)) {
        try {
          recordedAssistantTurn = parseProjectChatTurn(raw.assistant_turn, status);
        } catch {
          recordedAssistantTurn = null;
        }
      }
      if (isRecord(raw.policy)) {
        try {
          recordedPolicy = parseProjectChatPolicyInfo(raw.policy, status);
        } catch {
          recordedPolicy = null;
        }
      }
    } else {
      if (isRecord(raw.chat)) {
        try {
          privateChat = parsePrivateChatDetail(raw.chat, status);
        } catch {
          privateChat = null;
        }
      }
      if (isRecord(raw.user_turn)) {
        try {
          privateUserTurn = parsePrivateChatTurn(raw.user_turn, status);
        } catch {
          privateUserTurn = null;
        }
      }
      if (isRecord(raw.assistant_turn)) {
        try {
          privateAssistantTurn = parsePrivateChatTurn(raw.assistant_turn, status);
        } catch {
          privateAssistantTurn = null;
        }
      }
    }
    if (isRecord(raw.pending_continuation)) {
      try {
        pendingContinuation = parseChatPendingContinuation(raw.pending_continuation, status);
      } catch {
        pendingContinuation = null;
      }
    }
    return new ChatApiError(
      raw.error,
      status,
      typeof raw.code === 'string' ? raw.code : 'chat_error',
      parseBudgetMeter(raw.budget),
      parseBudgetExceeded(raw.budget_exceeded),
      parseOptionalString(raw.suggested_level),
      parseOptionalString(raw.suggested_model_id),
      parseOptionalString(raw.suggested_model_label),
      typeof raw.uncertain_cost === 'boolean' ? raw.uncertain_cost : undefined,
      recordedChat,
      recordedUserTurn,
      recordedAssistantTurn,
      recordedPolicy,
      privateChat,
      privateUserTurn,
      privateAssistantTurn,
      pendingContinuation,
      recordedCourseChat,
    );
  }
  return new ChatApiError(
    options.isCourse
      ? `The course chat request could not finish (${status}). Please try again.`
      : options.isProject
        ? `The project chat request could not finish (${status}). Please try again.`
        : `The private chat request could not finish (${status}). Please try again.`,
    status,
  );
}

async function chatPostJson(
  path: string,
  payload: Record<string, unknown>,
  signal?: AbortSignal,
  options: { isProject?: boolean; isCourse?: boolean } = {},
): Promise<Response> {
  if (signal?.aborted) throw new DOMException('The request was aborted.', 'AbortError');
  const csrf = await csrfToken();
  if (signal?.aborted) throw new DOMException('The request was aborted.', 'AbortError');
  const response = await fetch(path, {
    method: 'POST',
    signal,
    credentials: 'same-origin',
    headers: {
      Accept: 'application/json, application/x-ndjson',
      'Content-Type': 'application/json',
      'X-CSRF-Token': csrf,
    },
    body: JSON.stringify(payload),
  });
  if (!response.ok) {
    const body: unknown = await response.json().catch(() => null);
    throw buildErrorFromPayload(body, response.status, options);
  }
  return response;
}

export async function apiGetChatWorkspace(signal?: AbortSignal): Promise<ChatWorkspaceData> {
  const response = await fetch('/api/chat', {
    signal,
    credentials: 'same-origin',
    headers: { Accept: 'application/json' },
  });
  if (!response.ok) {
    const body: unknown = await response.json().catch(() => null);
    throw buildErrorFromPayload(body, response.status);
  }
  const raw: unknown = await response.json().catch(() => null);
  return parseChatWorkspaceData(raw, response.status);
}

export async function apiGetPrivateChat(
  chatId: string,
  signal?: AbortSignal,
): Promise<PrivateChatDetail> {
  const response = await fetch(`/api/chat/${encodeURIComponent(chatId)}`, {
    signal,
    credentials: 'same-origin',
    headers: { Accept: 'application/json' },
  });
  if (!response.ok) {
    const body: unknown = await response.json().catch(() => null);
    throw buildErrorFromPayload(body, response.status);
  }
  const raw: unknown = await response.json().catch(() => null);
  return parsePrivateChatDetail(raw, response.status);
}

export async function apiCreatePrivateChat(
  options: { title?: string; level?: ChatLevelOptionKind } = {},
  signal?: AbortSignal,
): Promise<PrivateChatDetail> {
  const response = await chatPostJson('/api/chat', options, signal);
  const raw: unknown = await response.json().catch(() => null);
  return parsePrivateChatDetail(raw, response.status);
}

export async function apiRenamePrivateChat(
  chatId: string,
  title: string,
  signal?: AbortSignal,
): Promise<PrivateChatDetail> {
  const response = await chatPostJson(
    `/api/chat/${encodeURIComponent(chatId)}/rename`,
    { title },
    signal,
  );
  const raw: unknown = await response.json().catch(() => null);
  return parsePrivateChatDetail(raw, response.status);
}

export async function apiSetPrivateChatLevel(
  chatId: string,
  level: ChatLevelOptionKind,
  signal?: AbortSignal,
): Promise<PrivateChatDetail> {
  const response = await chatPostJson(
    `/api/chat/${encodeURIComponent(chatId)}/level`,
    { level },
    signal,
  );
  const raw: unknown = await response.json().catch(() => null);
  return parsePrivateChatDetail(raw, response.status);
}

export async function apiDeletePrivateChat(
  chatId: string,
  confirmed: boolean,
  signal?: AbortSignal,
): Promise<ChatDeleteResult> {
  const response = await chatPostJson(
    `/api/chat/${encodeURIComponent(chatId)}/delete`,
    { confirmed },
    signal,
  );
  const raw: unknown = await response.json().catch(() => null);
  if (
    !isRecord(raw) ||
    typeof raw.ok !== 'boolean' ||
    typeof raw.deleted_id !== 'string' ||
    typeof raw.deleted_title !== 'string' ||
    typeof raw.message !== 'string'
  ) {
    throw new ChatApiError('Incomplete delete response from the library.', response.status);
  }
  return {
    ok: raw.ok,
    deleted_id: raw.deleted_id,
    deleted_title: raw.deleted_title,
    message: raw.message,
  };
}

export async function apiCancelChatRequest(
  chatId: string,
  requestId: string,
): Promise<ChatCancelResult> {
  const response = await chatPostJson(`/api/chat/${encodeURIComponent(chatId)}/cancel`, {
    request_id: requestId,
  });
  const raw: unknown = await response.json().catch(() => null);
  if (
    !isRecord(raw) ||
    typeof raw.ok !== 'boolean' ||
    typeof raw.found !== 'boolean' ||
    typeof raw.cancelled !== 'boolean' ||
    typeof raw.request_id !== 'string' ||
    typeof raw.chat_id !== 'string'
  ) {
    throw new ChatApiError('Incomplete cancel response from the library.', response.status);
  }
  return {
    ok: raw.ok,
    found: raw.found,
    cancelled: raw.cancelled,
    request_id: raw.request_id,
    chat_id: raw.chat_id,
  };
}

export interface SendChatMessageOptions {
  message: string;
  level?: ChatLevelOptionKind;
  outgoing_decision?: OutgoingDecision;
  match_decisions?: Record<string, OutgoingDecision>;
  request_id?: string;
}

export async function apiSendChatMessage(
  chatId: string,
  options: SendChatMessageOptions,
  signal?: AbortSignal,
): Promise<ChatSendResult> {
  const response = await chatPostJson(
    `/api/chat/${encodeURIComponent(chatId)}/messages`,
    { ...options },
    signal,
  );
  const raw: unknown = await response.json().catch(() => null);
  return parseChatSendResult(raw, response.status);
}

export function parseChatStreamEvent(raw: unknown): ChatStreamEvent {
  if (!isRecord(raw) || typeof raw.type !== 'string') {
    throw new ChatApiError('Received an unreadable streaming event from the library.', 500);
  }
  if (raw.type === 'status') {
    return {
      type: 'status',
      stage: typeof raw.stage === 'string' ? raw.stage : 'waiting',
      message: typeof raw.message === 'string' ? raw.message : '',
      request_id: typeof raw.request_id === 'string' ? raw.request_id : undefined,
    };
  }
  if (raw.type === 'tool_step') {
    return {
      type: 'tool_step',
      stage: typeof raw.stage === 'string' ? raw.stage : 'tool_call',
      step_number: typeof raw.step_number === 'number' ? raw.step_number : 0,
      step_limit: typeof raw.step_limit === 'number' ? raw.step_limit : 8,
      active_ceiling: typeof raw.active_ceiling === 'number' ? raw.active_ceiling : 8,
      tool_name: typeof raw.tool_name === 'string' ? raw.tool_name : '',
      message: typeof raw.message === 'string' ? raw.message : '',
      request_id: typeof raw.request_id === 'string' ? raw.request_id : undefined,
    };
  }
  if (raw.type === 'tool_result') {
    return {
      type: 'tool_result',
      step_number: typeof raw.step_number === 'number' ? raw.step_number : 0,
      tool_name: typeof raw.tool_name === 'string' ? raw.tool_name : '',
      status: parseToolCallStatus(raw.status),
      summary: typeof raw.summary === 'string' ? raw.summary : '',
      pointer_count: typeof raw.pointer_count === 'number' ? raw.pointer_count : 0,
      rule: parseOptionalString(raw.rule),
      request_id: typeof raw.request_id === 'string' ? raw.request_id : undefined,
    };
  }
  if (raw.type === 'ask_to_continue') {
    const budget = parseBudgetMeter(raw.budget);
    const pending = parseChatPendingContinuation(raw.pending_continuation, 200);
    if (!budget || !pending) {
      throw new ChatApiError('Incomplete step-cap pause event from the library.', 500);
    }
    return {
      type: 'ask_to_continue',
      replayed: typeof raw.replayed === 'boolean' ? raw.replayed : false,
      request_id: typeof raw.request_id === 'string' ? raw.request_id : undefined,
      continuation_id: typeof raw.continuation_id === 'string' ? raw.continuation_id : pending.id,
      decision: parseChatStepCapDecision(raw.decision, 200),
      pending_continuation: pending,
      chat: parsePrivateChatDetail(raw.chat, 200),
      budget,
      message: typeof raw.message === 'string' ? raw.message : pending.decision.prompt_message,
    };
  }
  if (raw.type === 'delta') {
    if (typeof raw.text !== 'string') {
      throw new ChatApiError('Received a malformed text chunk from the library.', 500);
    }
    return { type: 'delta', text: raw.text };
  }
  if (raw.type === 'outgoing_check_required') {
    return {
      type: 'outgoing_check_required',
      allow_send_anyway: false,
      outgoing_check: parseOutgoingPrompt(raw.outgoing_check, 200),
      request_id: typeof raw.request_id === 'string' ? raw.request_id : '',
    };
  }
  if (raw.type === 'done') {
    const budget = parseBudgetMeter(raw.budget);
    if (!budget) {
      throw new ChatApiError('Missing assistant budget meter in completed chat stream.', 500);
    }
    return {
      type: 'done',
      replayed: typeof raw.replayed === 'boolean' ? raw.replayed : false,
      request_id: typeof raw.request_id === 'string' ? raw.request_id : undefined,
      chat: parsePrivateChatDetail(raw.chat, 200),
      user_turn: parsePrivateChatTurn(raw.user_turn, 200),
      assistant_turn: parsePrivateChatTurn(raw.assistant_turn, 200),
      budget,
    };
  }
  if (raw.type === 'stopped') {
    const budget = parseBudgetMeter(raw.budget);
    if (!budget) {
      throw new ChatApiError('Missing assistant budget meter in stopped chat stream.', 500);
    }
    return {
      type: 'stopped',
      dispatched: typeof raw.dispatched === 'boolean' ? raw.dispatched : false,
      request_id: typeof raw.request_id === 'string' ? raw.request_id : undefined,
      message: typeof raw.message === 'string' ? raw.message : 'Stopped.',
      chat: parsePrivateChatDetail(raw.chat, 200),
      user_turn:
        raw.user_turn !== null && raw.user_turn !== undefined
          ? parsePrivateChatTurn(raw.user_turn, 200)
          : null,
      assistant_turn:
        raw.assistant_turn !== null && raw.assistant_turn !== undefined
          ? parsePrivateChatTurn(raw.assistant_turn, 200)
          : null,
      budget,
    };
  }
  if (raw.type === 'error') {
    let chat: PrivateChatDetail | null | undefined;
    let userTurn: PrivateChatTurn | null | undefined;
    let assistantTurn: PrivateChatTurn | null | undefined;
    let pendingContinuation: ChatPendingContinuation | null | undefined;
    if (isRecord(raw.chat)) {
      try {
        chat = parsePrivateChatDetail(raw.chat, 200);
      } catch {
        chat = null;
      }
    }
    if (isRecord(raw.user_turn)) {
      try {
        userTurn = parsePrivateChatTurn(raw.user_turn, 200);
      } catch {
        userTurn = null;
      }
    }
    if (isRecord(raw.assistant_turn)) {
      try {
        assistantTurn = parsePrivateChatTurn(raw.assistant_turn, 200);
      } catch {
        assistantTurn = null;
      }
    }
    if (isRecord(raw.pending_continuation)) {
      try {
        pendingContinuation = parseChatPendingContinuation(raw.pending_continuation, 200);
      } catch {
        pendingContinuation = null;
      }
    }
    return {
      type: 'error',
      status_code: typeof raw.status_code === 'number' ? raw.status_code : 500,
      code: typeof raw.code === 'string' ? raw.code : 'chat_error',
      error:
        typeof raw.error === 'string'
          ? raw.error
          : 'The assistant request could not finish. Please try again.',
      budget: parseBudgetMeter(raw.budget),
      budget_exceeded: parseBudgetExceeded(raw.budget_exceeded),
      suggested_level: parseOptionalString(raw.suggested_level),
      suggested_model_id: parseOptionalString(raw.suggested_model_id),
      suggested_model_label: parseOptionalString(raw.suggested_model_label),
      uncertain_cost: typeof raw.uncertain_cost === 'boolean' ? raw.uncertain_cost : undefined,
      chat,
      user_turn: userTurn,
      assistant_turn: assistantTurn,
      pending_continuation: pendingContinuation,
    };
  }
  throw new ChatApiError(`Unknown streaming event type: ${raw.type}`, 500);
}

export async function apiStreamChatMessage(
  chatId: string,
  options: SendChatMessageOptions,
  onEvent: (event: ChatStreamEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  const response = await chatPostJson(
    `/api/chat/${encodeURIComponent(chatId)}/messages/stream`,
    { ...options },
    signal,
  );
  if (!response.body) {
    const text = await response.text();
    for (const line of text.split('\n')) {
      const trimmed = line.trim();
      if (!trimmed) continue;
      const parsed: unknown = JSON.parse(trimmed);
      onEvent(parseChatStreamEvent(parsed));
    }
    return;
  }
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      let newlineIdx = buffer.indexOf('\n');
      while (newlineIdx >= 0) {
        const line = buffer.slice(0, newlineIdx).trim();
        buffer = buffer.slice(newlineIdx + 1);
        if (line) {
          const parsed: unknown = JSON.parse(line);
          onEvent(parseChatStreamEvent(parsed));
        }
        newlineIdx = buffer.indexOf('\n');
      }
    }
    buffer += decoder.decode();
    const tail = buffer.trim();
    if (tail) {
      const parsed: unknown = JSON.parse(tail);
      onEvent(parseChatStreamEvent(parsed));
    }
  } finally {
    reader.releaseLock();
  }
}

export interface ContinueChatOptions {
  continuation_id: string;
  action?: ChatContinueAction;
  request_id?: string;
}

export async function apiContinueChat(
  chatId: string,
  options: ContinueChatOptions,
  signal?: AbortSignal,
): Promise<ChatSendResult> {
  const response = await chatPostJson(
    `/api/chat/${encodeURIComponent(chatId)}/continue`,
    { ...options },
    signal,
  );
  const raw: unknown = await response.json().catch(() => null);
  return parseChatSendResult(raw, response.status);
}

export async function apiStreamContinueChat(
  chatId: string,
  options: ContinueChatOptions,
  onEvent: (event: ChatStreamEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  const response = await chatPostJson(
    `/api/chat/${encodeURIComponent(chatId)}/continue/stream`,
    { ...options },
    signal,
  );
  await readNdjsonStream(response, parseChatStreamEvent, onEvent);
}

// ---------------------------------------------------------------------------
// Project chats (recorded live when project work record is enabled)
// ---------------------------------------------------------------------------

export type ProjectChatTurnStatus = 'completed' | 'stopped' | 'failed' | 'interrupted' | 'error';

export type ProjectChatActivityRuleKey =
  'brainstorming_and_qa' | 'outlining' | 'draft_feedback' | 'writing_paper_text';

export type ProjectChatPolicySource =
  'course' | 'project' | 'course_and_project' | 'overridden' | 'none';

export type ProjectChatActivityRuleDetail = {
  key: ProjectChatActivityRuleKey;
  label: string;
  description: string;
  allowed: boolean;
  course_allowed: boolean | null;
  project_allowed: boolean | null;
  source: ProjectChatPolicySource;
  source_label: string;
  enforcement: 'instruction';
  enforcement_label: string;
  blocked_by_forbid_all_ai: boolean;
};

export type ProjectChatPolicyInfo = {
  scope_kind: 'project' | 'course';
  scope_id: string;
  scope_title: string;
  course_id: string | null;
  course_title: string | null;
  forbid_all_ai: boolean;
  forbid_all_ai_source: ProjectChatPolicySource;
  forbid_all_ai_source_label: string;
  forbid_all_ai_reason: string | null;
  forbid_proofreading: boolean;
  forbid_proofreading_source: ProjectChatPolicySource;
  forbid_proofreading_source_label: string;
  tool_rule_enforcement_label: string;
  activity_rule_enforcement_label: string;
  activity_rule_enforcement_note: string;
  activity_rules: ProjectChatActivityRuleDetail[];
  effective_activity_rules: Record<string, boolean>;
  activity_rule_sources: Record<string, string>;
  disallowed_activity_rules: string[];
  allowed_activity_rules: string[];
  syllabus_ai_statement: string;
  project_ai_policy_text: string;
  effective_citation_style: string;
  effective_citation_style_label: string;
  active_override_count: number;
  active_override_rules: string[];
};

export type ProjectChatPolicyDecline = {
  rule: string;
  rule_label: string;
  policy_source: string;
  policy_source_label: string;
  enforcement: 'instruction' | 'code';
  enforcement_label: string;
  reason: string;
  offered_alternative: string;
  syllabus_statement_present: boolean;
  syllabus_statement_quoted: boolean;
  tool_call_id: string | null;
  work_record_entry_id: string | null;
  work_record_seq: number | null;
};

export type ProjectChatScopeInfo = {
  id: string;
  title: string;
  archived: boolean;
  course_id: string | null;
  course_title: string | null;
  work_record_enabled: boolean;
  work_record_valid: boolean;
  work_record_status: string;
  work_record_entry_count: number;
  work_record_error: string;
  recording_notice: string;
};

export type ProjectChatSummary = {
  id: string;
  home_kind: 'project';
  origin_home_kind: 'project' | 'course' | 'private';
  project_id: string;
  linked_from_course_id: string | null;
  linked_from_course_title: string | null;
  linked_at: string | null;
  link_entry_id: string | null;
  started_project_from_chat: boolean;
  title: string;
  title_custom: boolean;
  level: ChatLevelOptionKind;
  level_label: string;
  turn_count: number;
  latest_path_turn_count: number;
  recorded_turn_count: number;
  branch_count: number;
  work_record_enabled: boolean;
  belongs_to_work_record: boolean;
  deletable: boolean;
  delete_blocked_reason: string;
  created_at: string;
  updated_at: string;
};

export type ProjectChatTurn = {
  id: string;
  chat_id: string;
  turn_index: number;
  role: 'user' | 'assistant';
  content: string;
  provider: string;
  model: string;
  requested_model: string;
  level: ChatLevelOptionKind;
  level_label: string;
  instruction_version: string;
  status: ProjectChatTurnStatus;
  reply_received: boolean;
  status_reason: string | null;
  finish_reason: string | null;
  request_id: string | null;
  parent_turn_id: string | null;
  replaces_turn_id: string | null;
  regenerates_turn_id: string | null;
  work_record_entry_id: string | null;
  work_record_seq: number | null;
  work_record_recorded: boolean;
  linked_after_the_fact: boolean;
  linked_at: string | null;
  link_entry_id: string | null;
  usage: Record<string, JsonValue> | null;
  cost_usd: string | null;
  cost_basis: string | null;
  outgoing_check: Record<string, JsonValue> | null;
  has_restored_withheld: boolean;
  policy_declines: ProjectChatPolicyDecline[];
  tool_calls?: ChatToolCallRecord[];
  passage_pointers?: ChatPassagePointer[];
  suggested_selections?: ChatSelectionSuggestion[];
  citation_drafts?: ChatCitationDraft[];
  created_at: string;
  branch_index: number;
  branch_count: number;
  sibling_turn_ids: string[];
  on_latest_path: boolean;
  has_assistant_reply: boolean;
};

export type ProjectChatDetail = ProjectChatSummary & {
  turns: ProjectChatTurn[];
  all_turns: ProjectChatTurn[];
  latest_path_turn_ids: string[];
  pending_continuation?: ChatPendingContinuation | null;
};

export type ProjectChatWorkspaceData = {
  project: ProjectChatScopeInfo;
  policy: ProjectChatPolicyInfo;
  chats: ProjectChatSummary[];
  active_chat: ProjectChatDetail | null;
  chats_unavailable: boolean;
  chats_error: string;
  assistant: ChatAssistantInfo;
  budget: AssistantBudgetMeterData;
};

export type ProjectChatSendResult = {
  status: 'completed' | 'stopped' | 'failed' | 'outgoing_check_required' | 'ask_to_continue';
  allow_send_anyway: false;
  outgoing_check: ChatOutgoingPrompt | null;
  pending_continuation?: ChatPendingContinuation | null;
  request_id: string;
  chat: ProjectChatDetail | null;
  user_turn: ProjectChatTurn | null;
  assistant_turn: ProjectChatTurn | null;
  budget: AssistantBudgetMeterData | null;
  policy: ProjectChatPolicyInfo | null;
  settlement: Record<string, JsonValue> | null;
  message: string;
};

export type ProjectChatStreamEvent =
  | {
      type: 'status';
      stage: string;
      message: string;
      request_id?: string;
    }
  | {
      type: 'tool_step';
      stage: string;
      step_number: number;
      step_limit: number;
      active_ceiling: number;
      tool_name: string;
      message: string;
      request_id?: string;
    }
  | {
      type: 'tool_result';
      step_number: number;
      tool_name: string;
      status: 'completed' | 'refused' | 'error';
      summary: string;
      pointer_count: number;
      rule: string | null;
      request_id?: string;
    }
  | {
      type: 'ask_to_continue';
      replayed?: boolean;
      request_id?: string;
      continuation_id: string;
      decision: ChatStepCapDecision;
      pending_continuation: ChatPendingContinuation;
      chat: ProjectChatDetail;
      user_turn: ProjectChatTurn | null;
      budget: AssistantBudgetMeterData;
      policy?: ProjectChatPolicyInfo | null;
      message: string;
    }
  | {
      type: 'outgoing_check_required';
      allow_send_anyway: false;
      outgoing_check: ChatOutgoingPrompt;
      request_id: string;
      policy?: ProjectChatPolicyInfo | null;
    }
  | {
      type: 'delta';
      text: string;
    }
  | {
      type: 'done';
      replayed?: boolean;
      request_id?: string;
      chat: ProjectChatDetail;
      user_turn: ProjectChatTurn;
      assistant_turn: ProjectChatTurn;
      budget: AssistantBudgetMeterData;
      policy?: ProjectChatPolicyInfo | null;
    }
  | {
      type: 'stopped';
      dispatched: boolean;
      request_id?: string;
      message: string;
      chat: ProjectChatDetail;
      user_turn: ProjectChatTurn | null;
      assistant_turn: ProjectChatTurn | null;
      budget: AssistantBudgetMeterData;
      policy?: ProjectChatPolicyInfo | null;
    }
  | {
      type: 'error';
      status_code?: number;
      code: string;
      error: string;
      budget?: AssistantBudgetMeterData;
      budget_exceeded?: ChatBudgetExceededDetails;
      suggested_level?: string | null;
      suggested_model_id?: string | null;
      suggested_model_label?: string | null;
      uncertain_cost?: boolean;
      chat?: ProjectChatDetail | null;
      user_turn?: ProjectChatTurn | null;
      assistant_turn?: ProjectChatTurn | null;
      policy?: ProjectChatPolicyInfo | null;
    };

function isProjectTurnStatus(value: unknown): value is ProjectChatTurnStatus {
  return (
    value === 'completed' ||
    value === 'stopped' ||
    value === 'failed' ||
    value === 'interrupted' ||
    value === 'error'
  );
}

function isActivityRuleKey(value: unknown): value is ProjectChatActivityRuleKey {
  return (
    value === 'brainstorming_and_qa' ||
    value === 'outlining' ||
    value === 'draft_feedback' ||
    value === 'writing_paper_text'
  );
}

function isPolicySource(value: unknown): value is ProjectChatPolicySource {
  return (
    value === 'course' ||
    value === 'project' ||
    value === 'course_and_project' ||
    value === 'overridden' ||
    value === 'none'
  );
}

function parseBoolRecord(raw: unknown): Record<string, boolean> {
  const out: Record<string, boolean> = {};
  if (!isRecord(raw)) return out;
  for (const [k, v] of Object.entries(raw)) {
    if (typeof v === 'boolean') out[k] = v;
  }
  return out;
}

function parseStringRecord(raw: unknown): Record<string, string> {
  const out: Record<string, string> = {};
  if (!isRecord(raw)) return out;
  for (const [k, v] of Object.entries(raw)) {
    if (typeof v === 'string') out[k] = v;
  }
  return out;
}

function parseProjectChatActivityRuleDetail(
  raw: unknown,
  status: number,
): ProjectChatActivityRuleDetail {
  if (!isRecord(raw)) {
    throw new ChatApiError('Invalid chat activity rule payload.', status);
  }
  if (
    !isActivityRuleKey(raw.key) ||
    typeof raw.label !== 'string' ||
    typeof raw.description !== 'string' ||
    typeof raw.allowed !== 'boolean'
  ) {
    throw new ChatApiError('Incomplete chat activity rule payload.', status);
  }
  return {
    key: raw.key,
    label: raw.label,
    description: raw.description,
    allowed: raw.allowed,
    course_allowed: typeof raw.course_allowed === 'boolean' ? raw.course_allowed : null,
    project_allowed: typeof raw.project_allowed === 'boolean' ? raw.project_allowed : null,
    source: isPolicySource(raw.source) ? raw.source : 'project',
    source_label: typeof raw.source_label === 'string' ? raw.source_label : 'Project',
    enforcement: 'instruction',
    enforcement_label:
      typeof raw.enforcement_label === 'string'
        ? raw.enforcement_label
        : 'Instruction the assistant follows',
    blocked_by_forbid_all_ai:
      typeof raw.blocked_by_forbid_all_ai === 'boolean' ? raw.blocked_by_forbid_all_ai : false,
  };
}

export function parseProjectChatPolicyInfo(raw: unknown, status = 500): ProjectChatPolicyInfo {
  if (!isRecord(raw)) {
    throw new ChatApiError('Unexpected chat policy payload from the library.', status);
  }
  if (
    typeof raw.scope_id !== 'string' ||
    typeof raw.scope_title !== 'string' ||
    typeof raw.forbid_all_ai !== 'boolean' ||
    !Array.isArray(raw.activity_rules)
  ) {
    throw new ChatApiError('Incomplete chat policy payload from the library.', status);
  }
  return {
    scope_kind: raw.scope_kind === 'course' ? 'course' : 'project',
    scope_id: raw.scope_id,
    scope_title: raw.scope_title,
    course_id: parseOptionalString(raw.course_id),
    course_title: parseOptionalString(raw.course_title),
    forbid_all_ai: raw.forbid_all_ai,
    forbid_all_ai_source: isPolicySource(raw.forbid_all_ai_source)
      ? raw.forbid_all_ai_source
      : 'none',
    forbid_all_ai_source_label:
      typeof raw.forbid_all_ai_source_label === 'string' ? raw.forbid_all_ai_source_label : 'None',
    forbid_all_ai_reason: parseOptionalString(raw.forbid_all_ai_reason),
    forbid_proofreading:
      typeof raw.forbid_proofreading === 'boolean' ? raw.forbid_proofreading : false,
    forbid_proofreading_source: isPolicySource(raw.forbid_proofreading_source)
      ? raw.forbid_proofreading_source
      : 'none',
    forbid_proofreading_source_label:
      typeof raw.forbid_proofreading_source_label === 'string'
        ? raw.forbid_proofreading_source_label
        : 'None',
    tool_rule_enforcement_label:
      typeof raw.tool_rule_enforcement_label === 'string'
        ? raw.tool_rule_enforcement_label
        : 'Enforced in code',
    activity_rule_enforcement_label:
      typeof raw.activity_rule_enforcement_label === 'string'
        ? raw.activity_rule_enforcement_label
        : 'Instruction the assistant follows',
    activity_rule_enforcement_note:
      typeof raw.activity_rule_enforcement_note === 'string'
        ? raw.activity_rule_enforcement_note
        : '',
    activity_rules: raw.activity_rules.map((item) =>
      parseProjectChatActivityRuleDetail(item, status),
    ),
    effective_activity_rules: parseBoolRecord(raw.effective_activity_rules),
    activity_rule_sources: parseStringRecord(raw.activity_rule_sources),
    disallowed_activity_rules: Array.isArray(raw.disallowed_activity_rules)
      ? raw.disallowed_activity_rules.filter((item): item is string => typeof item === 'string')
      : [],
    allowed_activity_rules: Array.isArray(raw.allowed_activity_rules)
      ? raw.allowed_activity_rules.filter((item): item is string => typeof item === 'string')
      : [],
    syllabus_ai_statement:
      typeof raw.syllabus_ai_statement === 'string' ? raw.syllabus_ai_statement : '',
    project_ai_policy_text:
      typeof raw.project_ai_policy_text === 'string' ? raw.project_ai_policy_text : '',
    effective_citation_style:
      typeof raw.effective_citation_style === 'string' ? raw.effective_citation_style : 'turabian',
    effective_citation_style_label:
      typeof raw.effective_citation_style_label === 'string'
        ? raw.effective_citation_style_label
        : 'Turabian',
    active_override_count:
      typeof raw.active_override_count === 'number' ? raw.active_override_count : 0,
    active_override_rules: Array.isArray(raw.active_override_rules)
      ? raw.active_override_rules.filter((item): item is string => typeof item === 'string')
      : [],
  };
}

function parseProjectChatPolicyDecline(raw: unknown): ProjectChatPolicyDecline | null {
  if (!isRecord(raw)) return null;
  if (typeof raw.rule !== 'string' || typeof raw.reason !== 'string') return null;
  return {
    rule: raw.rule,
    rule_label: typeof raw.rule_label === 'string' ? raw.rule_label : raw.rule,
    policy_source: typeof raw.policy_source === 'string' ? raw.policy_source : 'project',
    policy_source_label:
      typeof raw.policy_source_label === 'string' ? raw.policy_source_label : 'Project',
    enforcement: raw.enforcement === 'code' ? 'code' : 'instruction',
    enforcement_label:
      typeof raw.enforcement_label === 'string'
        ? raw.enforcement_label
        : 'Instruction the assistant follows',
    reason: raw.reason,
    offered_alternative: typeof raw.offered_alternative === 'string' ? raw.offered_alternative : '',
    syllabus_statement_present:
      typeof raw.syllabus_statement_present === 'boolean' ? raw.syllabus_statement_present : false,
    syllabus_statement_quoted:
      typeof raw.syllabus_statement_quoted === 'boolean' ? raw.syllabus_statement_quoted : false,
    tool_call_id: parseOptionalString(raw.tool_call_id),
    work_record_entry_id: parseOptionalString(raw.work_record_entry_id),
    work_record_seq: typeof raw.work_record_seq === 'number' ? raw.work_record_seq : null,
  };
}

function parseAssistantInfo(raw: unknown, status: number): ChatAssistantInfo {
  if (!isRecord(raw)) {
    throw new ChatApiError('Incomplete assistant metadata in chat workspace.', status);
  }
  if (
    typeof raw.enabled !== 'boolean' ||
    typeof raw.provider !== 'string' ||
    typeof raw.provider_display_name !== 'string' ||
    !isChatLevelKind(raw.default_level) ||
    typeof raw.credential_present !== 'boolean' ||
    typeof raw.can_chat !== 'boolean' ||
    typeof raw.instruction_version !== 'string'
  ) {
    throw new ChatApiError('Incomplete assistant metadata in chat workspace.', status);
  }
  const levelOptions: ChatLevelOption[] = [];
  if (Array.isArray(raw.level_options)) {
    for (const item of raw.level_options) {
      if (
        isRecord(item) &&
        isChatLevelKind(item.level) &&
        typeof item.label === 'string' &&
        typeof item.description === 'string' &&
        typeof item.model_id === 'string' &&
        typeof item.display_name === 'string'
      ) {
        levelOptions.push({
          level: item.level,
          label: item.label,
          description: item.description,
          model_id: item.model_id,
          display_name: item.display_name,
          input_usd_per_million: parseOptionalString(item.input_usd_per_million),
          output_usd_per_million: parseOptionalString(item.output_usd_per_million),
          cost_note: parseOptionalString(item.cost_note),
        });
      }
    }
  }
  return {
    enabled: raw.enabled,
    provider: raw.provider,
    provider_display_name: raw.provider_display_name,
    default_level: raw.default_level,
    credential_present: raw.credential_present,
    credential_source_label:
      typeof raw.credential_source_label === 'string'
        ? raw.credential_source_label
        : 'Not configured',
    keychain_error: parseOptionalString(raw.keychain_error),
    can_chat: raw.can_chat,
    blocker_reason: typeof raw.blocker_reason === 'string' ? raw.blocker_reason : '',
    careful_cost_note: parseOptionalString(raw.careful_cost_note),
    level_options: levelOptions,
    instruction_version: raw.instruction_version,
    instruction_doc_path:
      typeof raw.instruction_doc_path === 'string'
        ? raw.instruction_doc_path
        : 'docs/assistant-instructions.md',
    catalog_version: typeof raw.catalog_version === 'string' ? raw.catalog_version : '',
  };
}

export function parseProjectChatScopeInfo(raw: unknown, status = 500): ProjectChatScopeInfo {
  if (!isRecord(raw)) {
    throw new ChatApiError('Unexpected project information in chat workspace.', status);
  }
  if (
    typeof raw.id !== 'string' ||
    typeof raw.title !== 'string' ||
    typeof raw.work_record_enabled !== 'boolean'
  ) {
    throw new ChatApiError('Incomplete project information in chat workspace.', status);
  }
  return {
    id: raw.id,
    title: raw.title,
    archived: typeof raw.archived === 'boolean' ? raw.archived : false,
    course_id: parseOptionalString(raw.course_id),
    course_title: parseOptionalString(raw.course_title),
    work_record_enabled: raw.work_record_enabled,
    work_record_valid: typeof raw.work_record_valid === 'boolean' ? raw.work_record_valid : true,
    work_record_status:
      typeof raw.work_record_status === 'string' ? raw.work_record_status : 'empty',
    work_record_entry_count:
      typeof raw.work_record_entry_count === 'number' ? raw.work_record_entry_count : 0,
    work_record_error: typeof raw.work_record_error === 'string' ? raw.work_record_error : '',
    recording_notice: typeof raw.recording_notice === 'string' ? raw.recording_notice : '',
  };
}

export function parseProjectChatSummary(raw: unknown, status = 500): ProjectChatSummary {
  if (!isRecord(raw)) {
    throw new ChatApiError('Unexpected project chat summary from the library.', status);
  }
  if (
    typeof raw.id !== 'string' ||
    typeof raw.project_id !== 'string' ||
    typeof raw.title !== 'string' ||
    !isChatLevelKind(raw.level) ||
    typeof raw.created_at !== 'string' ||
    typeof raw.updated_at !== 'string' ||
    typeof raw.deletable !== 'boolean'
  ) {
    throw new ChatApiError('Incomplete project chat summary from the library.', status);
  }
  const originHomeKind =
    raw.origin_home_kind === 'course' || raw.origin_home_kind === 'private'
      ? raw.origin_home_kind
      : 'project';
  return {
    id: raw.id,
    home_kind: 'project',
    origin_home_kind: originHomeKind,
    project_id: raw.project_id,
    linked_from_course_id: parseOptionalString(raw.linked_from_course_id),
    linked_from_course_title: parseOptionalString(raw.linked_from_course_title),
    linked_at: parseOptionalString(raw.linked_at),
    link_entry_id: parseOptionalString(raw.link_entry_id),
    started_project_from_chat:
      typeof raw.started_project_from_chat === 'boolean' ? raw.started_project_from_chat : false,
    title: raw.title,
    title_custom: typeof raw.title_custom === 'boolean' ? raw.title_custom : false,
    level: raw.level,
    level_label: typeof raw.level_label === 'string' ? raw.level_label : raw.level,
    turn_count: typeof raw.turn_count === 'number' ? raw.turn_count : 0,
    latest_path_turn_count:
      typeof raw.latest_path_turn_count === 'number' ? raw.latest_path_turn_count : 0,
    recorded_turn_count: typeof raw.recorded_turn_count === 'number' ? raw.recorded_turn_count : 0,
    branch_count: typeof raw.branch_count === 'number' ? raw.branch_count : 0,
    work_record_enabled:
      typeof raw.work_record_enabled === 'boolean' ? raw.work_record_enabled : false,
    belongs_to_work_record:
      typeof raw.belongs_to_work_record === 'boolean' ? raw.belongs_to_work_record : false,
    deletable: raw.deletable,
    delete_blocked_reason:
      typeof raw.delete_blocked_reason === 'string' ? raw.delete_blocked_reason : '',
    created_at: raw.created_at,
    updated_at: raw.updated_at,
  };
}

export function parseProjectChatTurn(raw: unknown, status = 500): ProjectChatTurn {
  if (!isRecord(raw)) {
    throw new ChatApiError('Unexpected project chat turn from the library.', status);
  }
  if (
    typeof raw.id !== 'string' ||
    typeof raw.chat_id !== 'string' ||
    typeof raw.turn_index !== 'number' ||
    !isTurnRole(raw.role) ||
    typeof raw.content !== 'string' ||
    typeof raw.provider !== 'string' ||
    typeof raw.model !== 'string' ||
    typeof raw.requested_model !== 'string' ||
    !isChatLevelKind(raw.level) ||
    typeof raw.instruction_version !== 'string' ||
    typeof raw.created_at !== 'string'
  ) {
    throw new ChatApiError('Incomplete project chat turn from the library.', status);
  }
  const siblingIds = Array.isArray(raw.sibling_turn_ids)
    ? raw.sibling_turn_ids.filter((item): item is string => typeof item === 'string')
    : [raw.id];
  return {
    id: raw.id,
    chat_id: raw.chat_id,
    turn_index: raw.turn_index,
    role: raw.role,
    content: raw.content,
    provider: raw.provider,
    model: raw.model,
    requested_model: raw.requested_model,
    level: raw.level,
    level_label: typeof raw.level_label === 'string' ? raw.level_label : raw.level,
    instruction_version: raw.instruction_version,
    status: isProjectTurnStatus(raw.status) ? raw.status : 'completed',
    reply_received: typeof raw.reply_received === 'boolean' ? raw.reply_received : true,
    status_reason: parseOptionalString(raw.status_reason),
    finish_reason: parseOptionalString(raw.finish_reason),
    request_id: parseOptionalString(raw.request_id),
    parent_turn_id: parseOptionalString(raw.parent_turn_id),
    replaces_turn_id: parseOptionalString(raw.replaces_turn_id),
    regenerates_turn_id: parseOptionalString(raw.regenerates_turn_id),
    work_record_entry_id: parseOptionalString(raw.work_record_entry_id),
    work_record_seq: typeof raw.work_record_seq === 'number' ? raw.work_record_seq : null,
    work_record_recorded:
      typeof raw.work_record_recorded === 'boolean' ? raw.work_record_recorded : false,
    linked_after_the_fact:
      typeof raw.linked_after_the_fact === 'boolean' ? raw.linked_after_the_fact : false,
    linked_at: parseOptionalString(raw.linked_at),
    link_entry_id: parseOptionalString(raw.link_entry_id),
    usage: isJsonRecord(raw.usage) ? raw.usage : null,
    cost_usd: parseOptionalString(raw.cost_usd),
    cost_basis: parseOptionalString(raw.cost_basis),
    outgoing_check: isJsonRecord(raw.outgoing_check) ? raw.outgoing_check : null,
    has_restored_withheld:
      typeof raw.has_restored_withheld === 'boolean' ? raw.has_restored_withheld : false,
    policy_declines: Array.isArray(raw.policy_declines)
      ? raw.policy_declines
          .map((item) => parseProjectChatPolicyDecline(item))
          .filter((item): item is ProjectChatPolicyDecline => item !== null)
      : [],
    tool_calls: parseChatToolCalls(raw.tool_calls),
    passage_pointers: parseChatPassagePointers(raw.passage_pointers),
    suggested_selections: parseChatSelectionSuggestions(raw.suggested_selections),
    citation_drafts: parseChatCitationDrafts(raw.citation_drafts),
    created_at: raw.created_at,
    branch_index: typeof raw.branch_index === 'number' ? raw.branch_index : 1,
    branch_count: typeof raw.branch_count === 'number' ? raw.branch_count : siblingIds.length || 1,
    sibling_turn_ids: siblingIds.length > 0 ? siblingIds : [raw.id],
    on_latest_path: typeof raw.on_latest_path === 'boolean' ? raw.on_latest_path : true,
    has_assistant_reply:
      typeof raw.has_assistant_reply === 'boolean'
        ? raw.has_assistant_reply
        : raw.role === 'assistant',
  };
}

export function parseProjectChatDetail(raw: unknown, status = 500): ProjectChatDetail {
  const summary = parseProjectChatSummary(raw, status);
  if (!isRecord(raw) || !Array.isArray(raw.turns)) {
    throw new ChatApiError('Incomplete project chat turns from the library.', status);
  }
  const turns = raw.turns.map((turn) => parseProjectChatTurn(turn, status));
  const allTurns = Array.isArray(raw.all_turns)
    ? raw.all_turns.map((turn) => parseProjectChatTurn(turn, status))
    : turns;
  const latestIds = Array.isArray(raw.latest_path_turn_ids)
    ? raw.latest_path_turn_ids.filter((item): item is string => typeof item === 'string')
    : turns.map((turn) => turn.id);
  return {
    ...summary,
    turns,
    all_turns: allTurns,
    latest_path_turn_ids: latestIds,
    pending_continuation: parseChatPendingContinuation(raw.pending_continuation, status),
  };
}

export function parseProjectChatWorkspaceData(
  raw: unknown,
  status = 500,
): ProjectChatWorkspaceData {
  if (!isRecord(raw)) {
    throw new ChatApiError('Unexpected project chat workspace payload from the library.', status);
  }
  if (
    !Array.isArray(raw.chats) ||
    !isRecord(raw.assistant) ||
    !isRecord(raw.project) ||
    !isRecord(raw.policy)
  ) {
    throw new ChatApiError('Incomplete project chat workspace payload from the library.', status);
  }
  const budget = parseBudgetMeter(raw.budget);
  if (!budget) {
    throw new ChatApiError('Incomplete assistant budget meter in project chat workspace.', status);
  }
  return {
    project: parseProjectChatScopeInfo(raw.project, status),
    policy: parseProjectChatPolicyInfo(raw.policy, status),
    chats: raw.chats.map((item) => parseProjectChatSummary(item, status)),
    active_chat:
      raw.active_chat !== null && raw.active_chat !== undefined
        ? parseProjectChatDetail(raw.active_chat, status)
        : null,
    chats_unavailable: typeof raw.chats_unavailable === 'boolean' ? raw.chats_unavailable : false,
    chats_error: typeof raw.chats_error === 'string' ? raw.chats_error : '',
    assistant: parseAssistantInfo(raw.assistant, status),
    budget,
  };
}

export function parseProjectChatSendResult(raw: unknown, status = 500): ProjectChatSendResult {
  if (!isRecord(raw)) {
    throw new ChatApiError('Unexpected project chat send response from the library.', status);
  }
  if (
    raw.status !== 'completed' &&
    raw.status !== 'stopped' &&
    raw.status !== 'failed' &&
    raw.status !== 'outgoing_check_required' &&
    raw.status !== 'ask_to_continue'
  ) {
    throw new ChatApiError('Incomplete project chat send response from the library.', status);
  }
  return {
    status: raw.status,
    allow_send_anyway: false,
    outgoing_check:
      raw.outgoing_check !== null && raw.outgoing_check !== undefined
        ? parseOutgoingPrompt(raw.outgoing_check, status)
        : null,
    pending_continuation: parseChatPendingContinuation(raw.pending_continuation, status),
    request_id: typeof raw.request_id === 'string' ? raw.request_id : '',
    chat:
      raw.chat !== null && raw.chat !== undefined ? parseProjectChatDetail(raw.chat, status) : null,
    user_turn:
      raw.user_turn !== null && raw.user_turn !== undefined
        ? parseProjectChatTurn(raw.user_turn, status)
        : null,
    assistant_turn:
      raw.assistant_turn !== null && raw.assistant_turn !== undefined
        ? parseProjectChatTurn(raw.assistant_turn, status)
        : null,
    budget: parseBudgetMeter(raw.budget) ?? null,
    policy: isRecord(raw.policy) ? parseProjectChatPolicyInfo(raw.policy, status) : null,
    settlement: isJsonRecord(raw.settlement) ? raw.settlement : null,
    message: typeof raw.message === 'string' ? raw.message : '',
  };
}

export function parseProjectChatStreamEvent(raw: unknown): ProjectChatStreamEvent {
  if (!isRecord(raw) || typeof raw.type !== 'string') {
    throw new ChatApiError('Received an unreadable streaming event from the library.', 500);
  }
  if (raw.type === 'status') {
    return {
      type: 'status',
      stage: typeof raw.stage === 'string' ? raw.stage : 'waiting',
      message: typeof raw.message === 'string' ? raw.message : '',
      request_id: typeof raw.request_id === 'string' ? raw.request_id : undefined,
    };
  }
  if (raw.type === 'tool_step') {
    return {
      type: 'tool_step',
      stage: typeof raw.stage === 'string' ? raw.stage : 'tool_call',
      step_number: typeof raw.step_number === 'number' ? raw.step_number : 0,
      step_limit: typeof raw.step_limit === 'number' ? raw.step_limit : 8,
      active_ceiling: typeof raw.active_ceiling === 'number' ? raw.active_ceiling : 8,
      tool_name: typeof raw.tool_name === 'string' ? raw.tool_name : '',
      message: typeof raw.message === 'string' ? raw.message : '',
      request_id: typeof raw.request_id === 'string' ? raw.request_id : undefined,
    };
  }
  if (raw.type === 'tool_result') {
    return {
      type: 'tool_result',
      step_number: typeof raw.step_number === 'number' ? raw.step_number : 0,
      tool_name: typeof raw.tool_name === 'string' ? raw.tool_name : '',
      status: parseToolCallStatus(raw.status),
      summary: typeof raw.summary === 'string' ? raw.summary : '',
      pointer_count: typeof raw.pointer_count === 'number' ? raw.pointer_count : 0,
      rule: parseOptionalString(raw.rule),
      request_id: typeof raw.request_id === 'string' ? raw.request_id : undefined,
    };
  }
  if (raw.type === 'ask_to_continue') {
    const budget = parseBudgetMeter(raw.budget);
    const pending = parseChatPendingContinuation(raw.pending_continuation, 200);
    if (!budget || !pending) {
      throw new ChatApiError('Incomplete step-cap pause event from the library.', 500);
    }
    return {
      type: 'ask_to_continue',
      replayed: typeof raw.replayed === 'boolean' ? raw.replayed : false,
      request_id: typeof raw.request_id === 'string' ? raw.request_id : undefined,
      continuation_id: typeof raw.continuation_id === 'string' ? raw.continuation_id : pending.id,
      decision: parseChatStepCapDecision(raw.decision, 200),
      pending_continuation: pending,
      chat: parseProjectChatDetail(raw.chat, 200),
      user_turn:
        raw.user_turn !== null && raw.user_turn !== undefined
          ? parseProjectChatTurn(raw.user_turn, 200)
          : null,
      budget,
      policy: isRecord(raw.policy) ? parseProjectChatPolicyInfo(raw.policy, 200) : null,
      message: typeof raw.message === 'string' ? raw.message : pending.decision.prompt_message,
    };
  }
  if (raw.type === 'delta') {
    if (typeof raw.text !== 'string') {
      throw new ChatApiError('Received a malformed text chunk from the library.', 500);
    }
    return { type: 'delta', text: raw.text };
  }
  if (raw.type === 'outgoing_check_required') {
    return {
      type: 'outgoing_check_required',
      allow_send_anyway: false,
      outgoing_check: parseOutgoingPrompt(raw.outgoing_check, 200),
      request_id: typeof raw.request_id === 'string' ? raw.request_id : '',
      policy: isRecord(raw.policy) ? parseProjectChatPolicyInfo(raw.policy, 200) : null,
    };
  }
  if (raw.type === 'done') {
    const budget = parseBudgetMeter(raw.budget);
    if (!budget) {
      throw new ChatApiError('Missing assistant budget meter in completed chat stream.', 500);
    }
    return {
      type: 'done',
      replayed: typeof raw.replayed === 'boolean' ? raw.replayed : false,
      request_id: typeof raw.request_id === 'string' ? raw.request_id : undefined,
      chat: parseProjectChatDetail(raw.chat, 200),
      user_turn: parseProjectChatTurn(raw.user_turn, 200),
      assistant_turn: parseProjectChatTurn(raw.assistant_turn, 200),
      budget,
      policy: isRecord(raw.policy) ? parseProjectChatPolicyInfo(raw.policy, 200) : null,
    };
  }
  if (raw.type === 'stopped') {
    const budget = parseBudgetMeter(raw.budget);
    if (!budget) {
      throw new ChatApiError('Missing assistant budget meter in stopped chat stream.', 500);
    }
    return {
      type: 'stopped',
      dispatched: typeof raw.dispatched === 'boolean' ? raw.dispatched : false,
      request_id: typeof raw.request_id === 'string' ? raw.request_id : undefined,
      message: typeof raw.message === 'string' ? raw.message : 'Stopped.',
      chat: parseProjectChatDetail(raw.chat, 200),
      user_turn:
        raw.user_turn !== null && raw.user_turn !== undefined
          ? parseProjectChatTurn(raw.user_turn, 200)
          : null,
      assistant_turn:
        raw.assistant_turn !== null && raw.assistant_turn !== undefined
          ? parseProjectChatTurn(raw.assistant_turn, 200)
          : null,
      budget,
      policy: isRecord(raw.policy) ? parseProjectChatPolicyInfo(raw.policy, 200) : null,
    };
  }
  if (raw.type === 'error') {
    let chat: ProjectChatDetail | null | undefined;
    let userTurn: ProjectChatTurn | null | undefined;
    let assistantTurn: ProjectChatTurn | null | undefined;
    let policy: ProjectChatPolicyInfo | null | undefined;
    if (isRecord(raw.chat)) {
      try {
        chat = parseProjectChatDetail(raw.chat, 200);
      } catch {
        chat = null;
      }
    }
    if (isRecord(raw.user_turn)) {
      try {
        userTurn = parseProjectChatTurn(raw.user_turn, 200);
      } catch {
        userTurn = null;
      }
    }
    if (isRecord(raw.assistant_turn)) {
      try {
        assistantTurn = parseProjectChatTurn(raw.assistant_turn, 200);
      } catch {
        assistantTurn = null;
      }
    }
    if (isRecord(raw.policy)) {
      try {
        policy = parseProjectChatPolicyInfo(raw.policy, 200);
      } catch {
        policy = null;
      }
    }
    return {
      type: 'error',
      status_code: typeof raw.status_code === 'number' ? raw.status_code : 500,
      code: typeof raw.code === 'string' ? raw.code : 'chat_error',
      error:
        typeof raw.error === 'string'
          ? raw.error
          : 'The assistant request could not finish. Please try again.',
      budget: parseBudgetMeter(raw.budget),
      budget_exceeded: parseBudgetExceeded(raw.budget_exceeded),
      suggested_level: parseOptionalString(raw.suggested_level),
      suggested_model_id: parseOptionalString(raw.suggested_model_id),
      suggested_model_label: parseOptionalString(raw.suggested_model_label),
      uncertain_cost: typeof raw.uncertain_cost === 'boolean' ? raw.uncertain_cost : undefined,
      chat,
      user_turn: userTurn,
      assistant_turn: assistantTurn,
      policy,
    };
  }
  throw new ChatApiError(`Unknown streaming event type: ${raw.type}`, 500);
}

export async function apiGetProjectChatWorkspace(
  projectId: string,
  signal?: AbortSignal,
): Promise<ProjectChatWorkspaceData> {
  const response = await fetch(`/api/projects/${encodeURIComponent(projectId)}/chats`, {
    signal,
    credentials: 'same-origin',
    headers: { Accept: 'application/json' },
  });
  if (!response.ok) {
    const body: unknown = await response.json().catch(() => null);
    throw buildErrorFromPayload(body, response.status, { isProject: true });
  }
  const raw: unknown = await response.json().catch(() => null);
  return parseProjectChatWorkspaceData(raw, response.status);
}

export async function apiGetProjectChat(
  projectId: string,
  chatId: string,
  signal?: AbortSignal,
): Promise<ProjectChatDetail> {
  const response = await fetch(
    `/api/projects/${encodeURIComponent(projectId)}/chats/${encodeURIComponent(chatId)}`,
    {
      signal,
      credentials: 'same-origin',
      headers: { Accept: 'application/json' },
    },
  );
  if (!response.ok) {
    const body: unknown = await response.json().catch(() => null);
    throw buildErrorFromPayload(body, response.status, { isProject: true });
  }
  const raw: unknown = await response.json().catch(() => null);
  return parseProjectChatDetail(raw, response.status);
}

export async function apiCreateProjectChat(
  projectId: string,
  options: { title?: string; level?: ChatLevelOptionKind } = {},
  signal?: AbortSignal,
): Promise<ProjectChatDetail> {
  const response = await chatPostJson(
    `/api/projects/${encodeURIComponent(projectId)}/chats`,
    options,
    signal,
    { isProject: true },
  );
  const raw: unknown = await response.json().catch(() => null);
  return parseProjectChatDetail(raw, response.status);
}

export async function apiRenameProjectChat(
  projectId: string,
  chatId: string,
  title: string,
  signal?: AbortSignal,
): Promise<ProjectChatDetail> {
  const response = await chatPostJson(
    `/api/projects/${encodeURIComponent(projectId)}/chats/${encodeURIComponent(chatId)}/rename`,
    { title },
    signal,
    { isProject: true },
  );
  const raw: unknown = await response.json().catch(() => null);
  return parseProjectChatDetail(raw, response.status);
}

export async function apiSetProjectChatLevel(
  projectId: string,
  chatId: string,
  level: ChatLevelOptionKind,
  signal?: AbortSignal,
): Promise<ProjectChatDetail> {
  const response = await chatPostJson(
    `/api/projects/${encodeURIComponent(projectId)}/chats/${encodeURIComponent(chatId)}/level`,
    { level },
    signal,
    { isProject: true },
  );
  const raw: unknown = await response.json().catch(() => null);
  return parseProjectChatDetail(raw, response.status);
}

export async function apiDeleteProjectChat(
  projectId: string,
  chatId: string,
  confirmed: boolean,
  signal?: AbortSignal,
): Promise<ChatDeleteResult> {
  const response = await chatPostJson(
    `/api/projects/${encodeURIComponent(projectId)}/chats/${encodeURIComponent(chatId)}/delete`,
    { confirmed },
    signal,
    { isProject: true },
  );
  const raw: unknown = await response.json().catch(() => null);
  if (
    !isRecord(raw) ||
    typeof raw.ok !== 'boolean' ||
    typeof raw.deleted_id !== 'string' ||
    typeof raw.deleted_title !== 'string' ||
    typeof raw.message !== 'string'
  ) {
    throw new ChatApiError('Incomplete delete response from the library.', response.status);
  }
  return {
    ok: raw.ok,
    deleted_id: raw.deleted_id,
    deleted_title: raw.deleted_title,
    message: raw.message,
  };
}

export async function apiCancelProjectChatRequest(
  projectId: string,
  chatId: string,
  requestId: string,
): Promise<ChatCancelResult> {
  const response = await chatPostJson(
    `/api/projects/${encodeURIComponent(projectId)}/chats/${encodeURIComponent(chatId)}/cancel`,
    { request_id: requestId },
    undefined,
    { isProject: true },
  );
  const raw: unknown = await response.json().catch(() => null);
  if (
    !isRecord(raw) ||
    typeof raw.ok !== 'boolean' ||
    typeof raw.found !== 'boolean' ||
    typeof raw.cancelled !== 'boolean' ||
    typeof raw.request_id !== 'string' ||
    typeof raw.chat_id !== 'string'
  ) {
    throw new ChatApiError('Incomplete cancel response from the library.', response.status);
  }
  return {
    ok: raw.ok,
    found: raw.found,
    cancelled: raw.cancelled,
    request_id: raw.request_id,
    chat_id: raw.chat_id,
  };
}

export interface SendProjectChatMessageOptions {
  message: string;
  level?: ChatLevelOptionKind;
  parent_turn_id?: string | null;
  replaces_turn_id?: string | null;
  outgoing_decision?: OutgoingDecision;
  match_decisions?: Record<string, OutgoingDecision>;
  request_id?: string;
}

export interface RegenerateProjectChatReplyOptions {
  turn_id: string;
  level?: ChatLevelOptionKind;
  outgoing_decision?: OutgoingDecision;
  match_decisions?: Record<string, OutgoingDecision>;
  request_id?: string;
}

export async function apiSendProjectChatMessage(
  projectId: string,
  chatId: string,
  options: SendProjectChatMessageOptions,
  signal?: AbortSignal,
): Promise<ProjectChatSendResult> {
  const response = await chatPostJson(
    `/api/projects/${encodeURIComponent(projectId)}/chats/${encodeURIComponent(chatId)}/messages`,
    { ...options },
    signal,
    { isProject: true },
  );
  const raw: unknown = await response.json().catch(() => null);
  return parseProjectChatSendResult(raw, response.status);
}

export async function apiRegenerateProjectChatReply(
  projectId: string,
  chatId: string,
  options: RegenerateProjectChatReplyOptions,
  signal?: AbortSignal,
): Promise<ProjectChatSendResult> {
  const response = await chatPostJson(
    `/api/projects/${encodeURIComponent(projectId)}/chats/${encodeURIComponent(chatId)}/regenerate`,
    { ...options },
    signal,
    { isProject: true },
  );
  const raw: unknown = await response.json().catch(() => null);
  return parseProjectChatSendResult(raw, response.status);
}

async function readNdjsonStream<T>(
  response: Response,
  parseEvent: (raw: unknown) => T,
  onEvent: (event: T) => void,
): Promise<void> {
  if (!response.body) {
    const text = await response.text();
    for (const line of text.split('\n')) {
      const trimmed = line.trim();
      if (!trimmed) continue;
      const parsed: unknown = JSON.parse(trimmed);
      onEvent(parseEvent(parsed));
    }
    return;
  }
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      let newlineIdx = buffer.indexOf('\n');
      while (newlineIdx >= 0) {
        const line = buffer.slice(0, newlineIdx).trim();
        buffer = buffer.slice(newlineIdx + 1);
        if (line) {
          const parsed: unknown = JSON.parse(line);
          onEvent(parseEvent(parsed));
        }
        newlineIdx = buffer.indexOf('\n');
      }
    }
    buffer += decoder.decode();
    const tail = buffer.trim();
    if (tail) {
      const parsed: unknown = JSON.parse(tail);
      onEvent(parseEvent(parsed));
    }
  } finally {
    reader.releaseLock();
  }
}

export async function apiStreamProjectChatMessage(
  projectId: string,
  chatId: string,
  options: SendProjectChatMessageOptions,
  onEvent: (event: ProjectChatStreamEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  const response = await chatPostJson(
    `/api/projects/${encodeURIComponent(projectId)}/chats/${encodeURIComponent(chatId)}/messages/stream`,
    { ...options },
    signal,
    { isProject: true },
  );
  await readNdjsonStream(response, parseProjectChatStreamEvent, onEvent);
}

export async function apiStreamProjectChatRegenerate(
  projectId: string,
  chatId: string,
  options: RegenerateProjectChatReplyOptions,
  onEvent: (event: ProjectChatStreamEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  const response = await chatPostJson(
    `/api/projects/${encodeURIComponent(projectId)}/chats/${encodeURIComponent(chatId)}/regenerate/stream`,
    { ...options },
    signal,
    { isProject: true },
  );
  await readNdjsonStream(response, parseProjectChatStreamEvent, onEvent);
}

export async function apiContinueProjectChat(
  projectId: string,
  chatId: string,
  options: ContinueChatOptions,
  signal?: AbortSignal,
): Promise<ProjectChatSendResult> {
  const response = await chatPostJson(
    `/api/projects/${encodeURIComponent(projectId)}/chats/${encodeURIComponent(chatId)}/continue`,
    { ...options },
    signal,
    { isProject: true },
  );
  const raw: unknown = await response.json().catch(() => null);
  return parseProjectChatSendResult(raw, response.status);
}

export async function apiStreamContinueProjectChat(
  projectId: string,
  chatId: string,
  options: ContinueChatOptions,
  onEvent: (event: ProjectChatStreamEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  const response = await chatPostJson(
    `/api/projects/${encodeURIComponent(projectId)}/chats/${encodeURIComponent(chatId)}/continue/stream`,
    { ...options },
    signal,
    { isProject: true },
  );
  await readNdjsonStream(response, parseProjectChatStreamEvent, onEvent);
}

function parsePrivateSuggestionDecisionResult(
  raw: unknown,
  status: number,
): PrivateChatSuggestionDecisionResult {
  if (
    !isRecord(raw) ||
    (raw.status !== 'confirmed' && raw.status !== 'dismissed') ||
    !raw.suggestion ||
    !raw.chat
  ) {
    throw new ChatApiError('Incomplete suggested-selection decision from the library.', status);
  }
  const suggestion = parseChatSelectionSuggestion(raw.suggestion);
  if (!suggestion) {
    throw new ChatApiError('Invalid suggested-selection payload from the library.', status);
  }
  return {
    ok: raw.ok !== false,
    status: raw.status,
    already_decided: raw.already_decided === true,
    suggestion,
    selection: isJsonRecord(raw.selection) ? raw.selection : null,
    chat: parsePrivateChatDetail(raw.chat, status),
    message: typeof raw.message === 'string' ? raw.message : '',
  };
}

export function parseChatLinkTargetProject(raw: unknown): ChatLinkTargetProject | null {
  if (!isRecord(raw) || typeof raw.id !== 'string' || typeof raw.title !== 'string') return null;
  return {
    id: raw.id,
    title: raw.title,
    course_id: parseOptionalString(raw.course_id),
    course_title: parseOptionalString(raw.course_title),
    work_record_enabled:
      typeof raw.work_record_enabled === 'boolean' ? raw.work_record_enabled : false,
  };
}

export function parseChatLinkTargetCourse(raw: unknown): ChatLinkTargetCourse | null {
  if (!isRecord(raw) || typeof raw.id !== 'string' || typeof raw.title !== 'string') return null;
  return {
    id: raw.id,
    title: raw.title,
    term: typeof raw.term === 'string' ? raw.term : '',
  };
}

export function parseLinkedChatSummary(raw: unknown): LinkedChatSummary | null {
  if (
    !isRecord(raw) ||
    typeof raw.id !== 'string' ||
    typeof raw.title !== 'string' ||
    typeof raw.linked_project_id !== 'string' ||
    typeof raw.linked_at !== 'string' ||
    typeof raw.created_at !== 'string' ||
    typeof raw.updated_at !== 'string'
  ) {
    return null;
  }
  const level: ChatLevelOptionKind = isChatLevelKind(raw.level) ? raw.level : 'everyday';
  return {
    id: raw.id,
    origin_home_kind: raw.origin_home_kind === 'course' ? 'course' : 'private',
    source_course_id: parseOptionalString(raw.source_course_id),
    title: raw.title,
    level,
    level_label: typeof raw.level_label === 'string' ? raw.level_label : level,
    turn_count: typeof raw.turn_count === 'number' ? raw.turn_count : 0,
    linked_project_id: raw.linked_project_id,
    linked_project_title:
      typeof raw.linked_project_title === 'string'
        ? raw.linked_project_title
        : raw.linked_project_id,
    linked_at: raw.linked_at,
    link_entry_id: parseOptionalString(raw.link_entry_id),
    started_project_from_chat:
      typeof raw.started_project_from_chat === 'boolean' ? raw.started_project_from_chat : false,
    work_record_recorded:
      typeof raw.work_record_recorded === 'boolean' ? raw.work_record_recorded : false,
    deletable: false,
    delete_blocked_reason:
      typeof raw.delete_blocked_reason === 'string'
        ? raw.delete_blocked_reason
        : 'Linked chats cannot be deleted individually.',
    created_at: raw.created_at,
    updated_at: raw.updated_at,
  };
}

export function parseCourseChatRetentionInfo(raw: unknown, status = 500): CourseChatRetentionInfo {
  if (!isRecord(raw) || typeof raw.evaluated_date !== 'string') {
    throw new ChatApiError('Incomplete course chat retention metadata from the library.', status);
  }
  const windowState =
    raw.window_state === 'active' || raw.window_state === 'elapsed' || raw.window_state === 'unset'
      ? raw.window_state
      : 'unset';
  return {
    retain_until: parseOptionalString(raw.retain_until),
    evaluated_date: raw.evaluated_date,
    window_state: windowState,
    deletion_blocked: typeof raw.deletion_blocked === 'boolean' ? raw.deletion_blocked : true,
    block_code: parseOptionalString(raw.block_code),
    block_reason: typeof raw.block_reason === 'string' ? raw.block_reason : '',
    status_summary: typeof raw.status_summary === 'string' ? raw.status_summary : '',
    auto_delete: false,
  };
}

export function parseCourseChatScopeInfo(raw: unknown, status = 500): CourseChatScopeInfo {
  if (!isRecord(raw) || typeof raw.id !== 'string' || typeof raw.title !== 'string') {
    throw new ChatApiError('Incomplete course information in chat workspace.', status);
  }
  return {
    id: raw.id,
    title: raw.title,
    term: typeof raw.term === 'string' ? raw.term : '',
    archived: typeof raw.archived === 'boolean' ? raw.archived : false,
    retain_until: parseOptionalString(raw.retain_until),
    retention: parseCourseChatRetentionInfo(raw.retention, status),
  };
}

export function parseCourseChatSummary(raw: unknown, status = 500): CourseChatSummary {
  if (
    !isRecord(raw) ||
    typeof raw.id !== 'string' ||
    typeof raw.course_id !== 'string' ||
    typeof raw.title !== 'string' ||
    !isChatLevelKind(raw.level) ||
    typeof raw.created_at !== 'string' ||
    typeof raw.updated_at !== 'string' ||
    typeof raw.deletable !== 'boolean'
  ) {
    throw new ChatApiError('Incomplete course chat summary from the library.', status);
  }
  const retentionWindowState =
    raw.retention_window_state === 'active' ||
    raw.retention_window_state === 'elapsed' ||
    raw.retention_window_state === 'unset'
      ? raw.retention_window_state
      : 'unset';
  return {
    id: raw.id,
    home_kind: 'course',
    origin_home_kind: 'course',
    course_id: raw.course_id,
    title: raw.title,
    title_custom: typeof raw.title_custom === 'boolean' ? raw.title_custom : false,
    level: raw.level,
    level_label: typeof raw.level_label === 'string' ? raw.level_label : raw.level,
    turn_count: typeof raw.turn_count === 'number' ? raw.turn_count : 0,
    latest_path_turn_count:
      typeof raw.latest_path_turn_count === 'number' ? raw.latest_path_turn_count : 0,
    branch_count: typeof raw.branch_count === 'number' ? raw.branch_count : 0,
    deletable: raw.deletable,
    delete_blocked_reason:
      typeof raw.delete_blocked_reason === 'string' ? raw.delete_blocked_reason : '',
    retention_window_state: retentionWindowState,
    retain_until: parseOptionalString(raw.retain_until),
    created_at: raw.created_at,
    updated_at: raw.updated_at,
  };
}

export function parseCourseChatDetail(raw: unknown, status = 500): CourseChatDetail {
  const summary = parseCourseChatSummary(raw, status);
  if (!isRecord(raw) || !Array.isArray(raw.turns)) {
    throw new ChatApiError('Incomplete course chat turns from the library.', status);
  }
  const turns = raw.turns.map((turn) => parseProjectChatTurn(turn, status));
  const allTurns = Array.isArray(raw.all_turns)
    ? raw.all_turns.map((turn) => parseProjectChatTurn(turn, status))
    : turns;
  const latestIds = Array.isArray(raw.latest_path_turn_ids)
    ? raw.latest_path_turn_ids.filter((item): item is string => typeof item === 'string')
    : turns.map((turn) => turn.id);
  return {
    ...summary,
    turns,
    all_turns: allTurns,
    latest_path_turn_ids: latestIds,
  };
}

export function parseCourseChatWorkspaceData(raw: unknown, status = 500): CourseChatWorkspaceData {
  if (
    !isRecord(raw) ||
    !Array.isArray(raw.chats) ||
    !isRecord(raw.assistant) ||
    !isRecord(raw.course) ||
    !isRecord(raw.policy)
  ) {
    throw new ChatApiError('Incomplete course chat workspace payload from the library.', status);
  }
  const budget = parseBudgetMeter(raw.budget);
  if (!budget) {
    throw new ChatApiError('Incomplete assistant budget meter in course chat workspace.', status);
  }
  return {
    course: parseCourseChatScopeInfo(raw.course, status),
    policy: parseProjectChatPolicyInfo(raw.policy, status),
    chats: raw.chats.map((item) => parseCourseChatSummary(item, status)),
    linked_chats: Array.isArray(raw.linked_chats)
      ? raw.linked_chats
          .map((item) => parseLinkedChatSummary(item))
          .filter((item): item is LinkedChatSummary => item !== null)
      : [],
    course_projects: Array.isArray(raw.course_projects)
      ? raw.course_projects
          .map((item) => parseChatLinkTargetProject(item))
          .filter((item): item is ChatLinkTargetProject => item !== null)
      : [],
    active_chat:
      raw.active_chat !== null && raw.active_chat !== undefined
        ? parseCourseChatDetail(raw.active_chat, status)
        : null,
    chats_unavailable: typeof raw.chats_unavailable === 'boolean' ? raw.chats_unavailable : false,
    chats_error: typeof raw.chats_error === 'string' ? raw.chats_error : '',
    assistant: parseAssistantInfo(raw.assistant, status),
    budget,
  };
}

export function parseCourseChatSendResult(raw: unknown, status = 500): CourseChatSendResult {
  if (!isRecord(raw)) {
    throw new ChatApiError('Unexpected course chat send response from the library.', status);
  }
  if (
    raw.status !== 'completed' &&
    raw.status !== 'stopped' &&
    raw.status !== 'failed' &&
    raw.status !== 'outgoing_check_required'
  ) {
    throw new ChatApiError('Incomplete course chat send response from the library.', status);
  }
  return {
    status: raw.status,
    allow_send_anyway: false,
    outgoing_check:
      raw.outgoing_check !== null && raw.outgoing_check !== undefined
        ? parseOutgoingPrompt(raw.outgoing_check, status)
        : null,
    request_id: typeof raw.request_id === 'string' ? raw.request_id : '',
    chat:
      raw.chat !== null && raw.chat !== undefined ? parseCourseChatDetail(raw.chat, status) : null,
    user_turn:
      raw.user_turn !== null && raw.user_turn !== undefined
        ? parseProjectChatTurn(raw.user_turn, status)
        : null,
    assistant_turn:
      raw.assistant_turn !== null && raw.assistant_turn !== undefined
        ? parseProjectChatTurn(raw.assistant_turn, status)
        : null,
    budget: parseBudgetMeter(raw.budget) ?? null,
    policy: isRecord(raw.policy) ? parseProjectChatPolicyInfo(raw.policy, status) : null,
    settlement: isJsonRecord(raw.settlement) ? raw.settlement : null,
    message: typeof raw.message === 'string' ? raw.message : '',
  };
}

function parseProjectSuggestionDecisionResult(
  raw: unknown,
  status: number,
): ProjectChatSuggestionDecisionResult {
  if (
    !isRecord(raw) ||
    (raw.status !== 'confirmed' && raw.status !== 'dismissed') ||
    !raw.suggestion ||
    !raw.chat
  ) {
    throw new ChatApiError('Incomplete suggested-selection decision from the library.', status);
  }
  const suggestion = parseChatSelectionSuggestion(raw.suggestion);
  if (!suggestion) {
    throw new ChatApiError('Invalid suggested-selection payload from the library.', status);
  }
  return {
    ok: raw.ok !== false,
    status: raw.status,
    already_decided: raw.already_decided === true,
    suggestion,
    selection: isJsonRecord(raw.selection) ? raw.selection : null,
    chat: parseProjectChatDetail(raw.chat, status),
    message: typeof raw.message === 'string' ? raw.message : '',
  };
}

export async function apiConfirmPrivateChatSuggestion(
  chatId: string,
  suggestionId: string,
  signal?: AbortSignal,
): Promise<PrivateChatSuggestionDecisionResult> {
  const response = await chatPostJson(
    `/api/chat/${encodeURIComponent(chatId)}/suggestions/${encodeURIComponent(suggestionId)}/confirm`,
    {},
    signal,
  );
  const raw: unknown = await response.json().catch(() => null);
  return parsePrivateSuggestionDecisionResult(raw, response.status);
}

export async function apiDismissPrivateChatSuggestion(
  chatId: string,
  suggestionId: string,
  reason?: string,
  signal?: AbortSignal,
): Promise<PrivateChatSuggestionDecisionResult> {
  const response = await chatPostJson(
    `/api/chat/${encodeURIComponent(chatId)}/suggestions/${encodeURIComponent(suggestionId)}/dismiss`,
    reason ? { reason } : {},
    signal,
  );
  const raw: unknown = await response.json().catch(() => null);
  return parsePrivateSuggestionDecisionResult(raw, response.status);
}

export async function apiConfirmProjectChatSuggestion(
  projectId: string,
  chatId: string,
  suggestionId: string,
  signal?: AbortSignal,
): Promise<ProjectChatSuggestionDecisionResult> {
  const response = await chatPostJson(
    `/api/projects/${encodeURIComponent(projectId)}/chats/${encodeURIComponent(chatId)}/suggestions/${encodeURIComponent(suggestionId)}/confirm`,
    {},
    signal,
    { isProject: true },
  );
  const raw: unknown = await response.json().catch(() => null);
  return parseProjectSuggestionDecisionResult(raw, response.status);
}

export async function apiDismissProjectChatSuggestion(
  projectId: string,
  chatId: string,
  suggestionId: string,
  reason?: string,
  signal?: AbortSignal,
): Promise<ProjectChatSuggestionDecisionResult> {
  const response = await chatPostJson(
    `/api/projects/${encodeURIComponent(projectId)}/chats/${encodeURIComponent(chatId)}/suggestions/${encodeURIComponent(suggestionId)}/dismiss`,
    reason ? { reason } : {},
    signal,
    { isProject: true },
  );
  const raw: unknown = await response.json().catch(() => null);
  return parseProjectSuggestionDecisionResult(raw, response.status);
}

export function parseCourseChatStreamEvent(raw: unknown): CourseChatStreamEvent {
  if (!isRecord(raw) || typeof raw.type !== 'string') {
    throw new ChatApiError('Received an unreadable streaming event from the library.', 500);
  }
  if (raw.type === 'status') {
    return {
      type: 'status',
      stage: typeof raw.stage === 'string' ? raw.stage : 'waiting',
      message: typeof raw.message === 'string' ? raw.message : '',
      request_id: typeof raw.request_id === 'string' ? raw.request_id : undefined,
    };
  }
  if (raw.type === 'delta') {
    if (typeof raw.text !== 'string') {
      throw new ChatApiError('Received a malformed text chunk from the library.', 500);
    }
    return { type: 'delta', text: raw.text };
  }
  if (raw.type === 'outgoing_check_required') {
    return {
      type: 'outgoing_check_required',
      allow_send_anyway: false,
      outgoing_check: parseOutgoingPrompt(raw.outgoing_check, 200),
      request_id: typeof raw.request_id === 'string' ? raw.request_id : '',
      policy: isRecord(raw.policy) ? parseProjectChatPolicyInfo(raw.policy, 200) : null,
    };
  }
  if (raw.type === 'done') {
    const budget = parseBudgetMeter(raw.budget);
    if (!budget) {
      throw new ChatApiError('Missing assistant budget meter in completed chat stream.', 500);
    }
    return {
      type: 'done',
      replayed: typeof raw.replayed === 'boolean' ? raw.replayed : false,
      request_id: typeof raw.request_id === 'string' ? raw.request_id : undefined,
      chat: parseCourseChatDetail(raw.chat, 200),
      user_turn: parseProjectChatTurn(raw.user_turn, 200),
      assistant_turn: parseProjectChatTurn(raw.assistant_turn, 200),
      budget,
      policy: isRecord(raw.policy) ? parseProjectChatPolicyInfo(raw.policy, 200) : null,
    };
  }
  if (raw.type === 'stopped') {
    const budget = parseBudgetMeter(raw.budget);
    if (!budget) {
      throw new ChatApiError('Missing assistant budget meter in stopped chat stream.', 500);
    }
    return {
      type: 'stopped',
      dispatched: typeof raw.dispatched === 'boolean' ? raw.dispatched : false,
      request_id: typeof raw.request_id === 'string' ? raw.request_id : undefined,
      message: typeof raw.message === 'string' ? raw.message : 'Stopped.',
      chat: parseCourseChatDetail(raw.chat, 200),
      user_turn:
        raw.user_turn !== null && raw.user_turn !== undefined
          ? parseProjectChatTurn(raw.user_turn, 200)
          : null,
      assistant_turn:
        raw.assistant_turn !== null && raw.assistant_turn !== undefined
          ? parseProjectChatTurn(raw.assistant_turn, 200)
          : null,
      budget,
      policy: isRecord(raw.policy) ? parseProjectChatPolicyInfo(raw.policy, 200) : null,
    };
  }
  if (raw.type === 'error') {
    let chat: CourseChatDetail | null | undefined;
    let userTurn: ProjectChatTurn | null | undefined;
    let assistantTurn: ProjectChatTurn | null | undefined;
    let policy: ProjectChatPolicyInfo | null | undefined;
    if (isRecord(raw.chat)) {
      try {
        chat = parseCourseChatDetail(raw.chat, 200);
      } catch {
        chat = null;
      }
    }
    if (isRecord(raw.user_turn)) {
      try {
        userTurn = parseProjectChatTurn(raw.user_turn, 200);
      } catch {
        userTurn = null;
      }
    }
    if (isRecord(raw.assistant_turn)) {
      try {
        assistantTurn = parseProjectChatTurn(raw.assistant_turn, 200);
      } catch {
        assistantTurn = null;
      }
    }
    if (isRecord(raw.policy)) {
      try {
        policy = parseProjectChatPolicyInfo(raw.policy, 200);
      } catch {
        policy = null;
      }
    }
    return {
      type: 'error',
      status_code: typeof raw.status_code === 'number' ? raw.status_code : 500,
      code: typeof raw.code === 'string' ? raw.code : 'chat_error',
      error:
        typeof raw.error === 'string'
          ? raw.error
          : 'The assistant request could not finish. Please try again.',
      budget: parseBudgetMeter(raw.budget),
      budget_exceeded: parseBudgetExceeded(raw.budget_exceeded),
      suggested_level: parseOptionalString(raw.suggested_level),
      suggested_model_id: parseOptionalString(raw.suggested_model_id),
      suggested_model_label: parseOptionalString(raw.suggested_model_label),
      uncertain_cost: typeof raw.uncertain_cost === 'boolean' ? raw.uncertain_cost : undefined,
      chat,
      user_turn: userTurn,
      assistant_turn: assistantTurn,
      policy,
    };
  }
  throw new ChatApiError(`Unknown streaming event type: ${raw.type}`, 500);
}

function parseChatProjectLinkInfo(raw: unknown, status: number): ChatProjectLinkInfo {
  if (
    !isRecord(raw) ||
    typeof raw.chat_id !== 'string' ||
    typeof raw.project_id !== 'string' ||
    typeof raw.linked_at !== 'string'
  ) {
    throw new ChatApiError('Incomplete chat link metadata from the library.', status);
  }
  return {
    chat_id: raw.chat_id,
    project_id: raw.project_id,
    source_home_kind: raw.source_home_kind === 'course' ? 'course' : 'private',
    source_course_id: parseOptionalString(raw.source_course_id),
    linked_at: raw.linked_at,
    started_project_from_chat:
      typeof raw.started_project_from_chat === 'boolean' ? raw.started_project_from_chat : false,
    work_record_recorded:
      typeof raw.work_record_recorded === 'boolean' ? raw.work_record_recorded : false,
    link_entry_id: parseOptionalString(raw.link_entry_id),
    link_entry_seq: typeof raw.link_entry_seq === 'number' ? raw.link_entry_seq : null,
    linked_turn_count: typeof raw.linked_turn_count === 'number' ? raw.linked_turn_count : 0,
    replayed: typeof raw.replayed === 'boolean' ? raw.replayed : false,
  };
}

export function parseChatLinkResult(raw: unknown, status = 500): ChatLinkResult {
  if (
    !isRecord(raw) ||
    typeof raw.message !== 'string' ||
    typeof raw.project_id !== 'string' ||
    typeof raw.project_title !== 'string'
  ) {
    throw new ChatApiError('Incomplete chat link response from the library.', status);
  }
  return {
    ok: typeof raw.ok === 'boolean' ? raw.ok : true,
    replayed: typeof raw.replayed === 'boolean' ? raw.replayed : false,
    message: raw.message,
    project_id: raw.project_id,
    project_title: raw.project_title,
    course_id: parseOptionalString(raw.course_id),
    work_record_enabled:
      typeof raw.work_record_enabled === 'boolean' ? raw.work_record_enabled : false,
    chat: parseProjectChatDetail(raw.chat, status),
    link: parseChatProjectLinkInfo(raw.link, status),
  };
}

export function parseChatStartProjectResult(raw: unknown, status = 500): ChatStartProjectResult {
  if (
    !isRecord(raw) ||
    typeof raw.message !== 'string' ||
    typeof raw.project_id !== 'string' ||
    typeof raw.project_title !== 'string' ||
    !isJsonRecord(raw.project)
  ) {
    throw new ChatApiError('Incomplete start-project response from the library.', status);
  }
  return {
    ok: typeof raw.ok === 'boolean' ? raw.ok : true,
    replayed: typeof raw.replayed === 'boolean' ? raw.replayed : false,
    message: raw.message,
    project: raw.project,
    project_id: raw.project_id,
    project_title: raw.project_title,
    course_id: parseOptionalString(raw.course_id),
    work_record_enabled:
      typeof raw.work_record_enabled === 'boolean' ? raw.work_record_enabled : false,
    chat: parseProjectChatDetail(raw.chat, status),
    link: parseChatProjectLinkInfo(raw.link, status),
  };
}

export async function apiGetCourseChatWorkspace(
  courseId: string,
  signal?: AbortSignal,
): Promise<CourseChatWorkspaceData> {
  const response = await fetch(`/api/courses/${encodeURIComponent(courseId)}/chats`, {
    signal,
    credentials: 'same-origin',
    headers: { Accept: 'application/json' },
  });
  if (!response.ok) {
    const body: unknown = await response.json().catch(() => null);
    throw buildErrorFromPayload(body, response.status);
  }
  const raw: unknown = await response.json().catch(() => null);
  return parseCourseChatWorkspaceData(raw, response.status);
}

export async function apiGetCourseChat(
  courseId: string,
  chatId: string,
  signal?: AbortSignal,
): Promise<CourseChatDetail> {
  const response = await fetch(
    `/api/courses/${encodeURIComponent(courseId)}/chats/${encodeURIComponent(chatId)}`,
    {
      signal,
      credentials: 'same-origin',
      headers: { Accept: 'application/json' },
    },
  );
  if (!response.ok) {
    const body: unknown = await response.json().catch(() => null);
    throw buildErrorFromPayload(body, response.status);
  }
  const raw: unknown = await response.json().catch(() => null);
  return parseCourseChatDetail(raw, response.status);
}

export async function apiCreateCourseChat(
  courseId: string,
  options: { title?: string; level?: ChatLevelOptionKind } = {},
  signal?: AbortSignal,
): Promise<CourseChatDetail> {
  const response = await chatPostJson(
    `/api/courses/${encodeURIComponent(courseId)}/chats`,
    options,
    signal,
  );
  const raw: unknown = await response.json().catch(() => null);
  return parseCourseChatDetail(raw, response.status);
}

export async function apiRenameCourseChat(
  courseId: string,
  chatId: string,
  title: string,
  signal?: AbortSignal,
): Promise<CourseChatDetail> {
  const response = await chatPostJson(
    `/api/courses/${encodeURIComponent(courseId)}/chats/${encodeURIComponent(chatId)}/rename`,
    { title },
    signal,
  );
  const raw: unknown = await response.json().catch(() => null);
  return parseCourseChatDetail(raw, response.status);
}

export async function apiSetCourseChatLevel(
  courseId: string,
  chatId: string,
  level: ChatLevelOptionKind,
  signal?: AbortSignal,
): Promise<CourseChatDetail> {
  const response = await chatPostJson(
    `/api/courses/${encodeURIComponent(courseId)}/chats/${encodeURIComponent(chatId)}/level`,
    { level },
    signal,
  );
  const raw: unknown = await response.json().catch(() => null);
  return parseCourseChatDetail(raw, response.status);
}

export async function apiDeleteCourseChat(
  courseId: string,
  chatId: string,
  confirmed: boolean,
  signal?: AbortSignal,
): Promise<ChatDeleteResult> {
  const response = await chatPostJson(
    `/api/courses/${encodeURIComponent(courseId)}/chats/${encodeURIComponent(chatId)}/delete`,
    { confirmed },
    signal,
  );
  const raw: unknown = await response.json().catch(() => null);
  if (
    !isRecord(raw) ||
    typeof raw.ok !== 'boolean' ||
    typeof raw.deleted_id !== 'string' ||
    typeof raw.deleted_title !== 'string' ||
    typeof raw.message !== 'string'
  ) {
    throw new ChatApiError('Incomplete delete response from the library.', response.status);
  }
  return {
    ok: raw.ok,
    deleted_id: raw.deleted_id,
    deleted_title: raw.deleted_title,
    message: raw.message,
  };
}

export async function apiCancelCourseChatRequest(
  courseId: string,
  chatId: string,
  requestId: string,
): Promise<ChatCancelResult> {
  const response = await chatPostJson(
    `/api/courses/${encodeURIComponent(courseId)}/chats/${encodeURIComponent(chatId)}/cancel`,
    { request_id: requestId },
  );
  const raw: unknown = await response.json().catch(() => null);
  if (
    !isRecord(raw) ||
    typeof raw.ok !== 'boolean' ||
    typeof raw.found !== 'boolean' ||
    typeof raw.cancelled !== 'boolean' ||
    typeof raw.request_id !== 'string' ||
    typeof raw.chat_id !== 'string'
  ) {
    throw new ChatApiError('Incomplete cancel response from the library.', response.status);
  }
  return {
    ok: raw.ok,
    found: raw.found,
    cancelled: raw.cancelled,
    request_id: raw.request_id,
    chat_id: raw.chat_id,
  };
}

export async function apiSendCourseChatMessage(
  courseId: string,
  chatId: string,
  options: SendProjectChatMessageOptions,
  signal?: AbortSignal,
): Promise<CourseChatSendResult> {
  const response = await chatPostJson(
    `/api/courses/${encodeURIComponent(courseId)}/chats/${encodeURIComponent(chatId)}/messages`,
    { ...options },
    signal,
    { isCourse: true },
  );
  const raw: unknown = await response.json().catch(() => null);
  return parseCourseChatSendResult(raw, response.status);
}

export async function apiStreamCourseChatMessage(
  courseId: string,
  chatId: string,
  options: SendProjectChatMessageOptions,
  onEvent: (event: CourseChatStreamEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  const response = await chatPostJson(
    `/api/courses/${encodeURIComponent(courseId)}/chats/${encodeURIComponent(chatId)}/messages/stream`,
    { ...options },
    signal,
    { isCourse: true },
  );
  await readNdjsonStream(response, parseCourseChatStreamEvent, onEvent);
}

export async function apiRegenerateCourseChatReply(
  courseId: string,
  chatId: string,
  options: RegenerateProjectChatReplyOptions,
  signal?: AbortSignal,
): Promise<CourseChatSendResult> {
  const response = await chatPostJson(
    `/api/courses/${encodeURIComponent(courseId)}/chats/${encodeURIComponent(chatId)}/regenerate`,
    { ...options },
    signal,
    { isCourse: true },
  );
  const raw: unknown = await response.json().catch(() => null);
  return parseCourseChatSendResult(raw, response.status);
}

export async function apiStreamCourseChatRegenerate(
  courseId: string,
  chatId: string,
  options: RegenerateProjectChatReplyOptions,
  onEvent: (event: CourseChatStreamEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  const response = await chatPostJson(
    `/api/courses/${encodeURIComponent(courseId)}/chats/${encodeURIComponent(chatId)}/regenerate/stream`,
    { ...options },
    signal,
    { isCourse: true },
  );
  await readNdjsonStream(response, parseCourseChatStreamEvent, onEvent);
}

export async function apiLinkCourseChatToProject(
  courseId: string,
  chatId: string,
  options: { project_id: string; request_id?: string },
  signal?: AbortSignal,
): Promise<ChatLinkResult> {
  const response = await chatPostJson(
    `/api/courses/${encodeURIComponent(courseId)}/chats/${encodeURIComponent(chatId)}/link`,
    { ...options },
    signal,
  );
  const raw: unknown = await response.json().catch(() => null);
  return parseChatLinkResult(raw, response.status);
}

export async function apiStartProjectFromCourseChat(
  courseId: string,
  chatId: string,
  options: {
    title: string;
    description?: string;
    ai_policy?: string;
    work_record_enabled?: boolean | null;
    retain_until?: string | null;
    request_id?: string;
  },
  signal?: AbortSignal,
): Promise<ChatStartProjectResult> {
  const response = await chatPostJson(
    `/api/courses/${encodeURIComponent(courseId)}/chats/${encodeURIComponent(chatId)}/start-project`,
    { ...options },
    signal,
  );
  const raw: unknown = await response.json().catch(() => null);
  return parseChatStartProjectResult(raw, response.status);
}

export async function apiLinkPrivateChatToProject(
  chatId: string,
  options: { project_id: string; request_id?: string },
  signal?: AbortSignal,
): Promise<ChatLinkResult> {
  const response = await chatPostJson(
    `/api/chat/${encodeURIComponent(chatId)}/link`,
    { ...options },
    signal,
  );
  const raw: unknown = await response.json().catch(() => null);
  return parseChatLinkResult(raw, response.status);
}

export async function apiStartProjectFromPrivateChat(
  chatId: string,
  options: {
    title: string;
    course_id?: string | null;
    description?: string;
    ai_policy?: string;
    work_record_enabled?: boolean | null;
    retain_until?: string | null;
    request_id?: string;
  },
  signal?: AbortSignal,
): Promise<ChatStartProjectResult> {
  const response = await chatPostJson(
    `/api/chat/${encodeURIComponent(chatId)}/start-project`,
    { ...options },
    signal,
  );
  const raw: unknown = await response.json().catch(() => null);
  return parseChatStartProjectResult(raw, response.status);
}
