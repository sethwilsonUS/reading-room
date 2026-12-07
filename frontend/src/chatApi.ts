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
export type PrivateChatTurn = Omit<
  components['schemas']['PrivateChatTurn'],
  'status' | 'has_restored_withheld'
> & {
  status: 'completed' | 'stopped' | 'error';
  has_restored_withheld: boolean;
};
export type PrivateChatDetail = PrivateChatSummary & {
  turns: PrivateChatTurn[];
};
export type ChatWorkspaceData = {
  chats: PrivateChatSummary[];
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
  status: 'completed' | 'stopped' | 'outgoing_check_required';
  allow_send_anyway: false;
  outgoing_check: ChatOutgoingPrompt | null;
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
    raw.status !== 'outgoing_check_required'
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

function buildErrorFromPayload(raw: unknown, status: number): ChatApiError {
  if (isRecord(raw) && typeof raw.error === 'string') {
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
    );
  }
  return new ChatApiError(
    `The private chat request could not finish (${status}). Please try again.`,
    status,
  );
}

async function chatPostJson(
  path: string,
  payload: Record<string, unknown>,
  signal?: AbortSignal,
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
    throw buildErrorFromPayload(body, response.status);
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
