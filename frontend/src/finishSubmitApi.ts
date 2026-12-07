import { ApiError, apiGet, apiPostFields, type Fields, type JsonObject } from './api';

export type FinishSubmitStepId = 'ready_check' | 'disclosure' | 'stamp' | 'seal' | 'packet';
export type FinishSubmitStepStatus = 'done' | 'needs_attention' | 'skipped';
export type FinishSubmitStepStatusLabel = 'done' | 'needs attention' | 'skipped';

export interface FinishSubmitStepItem {
  id: FinishSubmitStepId;
  number: number;
  title: string;
  optional: boolean;
  status: FinishSubmitStepStatus;
  status_label: FinishSubmitStepStatusLabel;
  status_reason: string;
  skipped: boolean;
}

export interface FinishSubmitOrderGuidance {
  sequence: string[];
  summary: string;
  seal_notice: string;
  stamp_explanation: string;
}

export interface FinishSubmitPendingNote {
  note_id: string;
  note_category: string;
  note_category_label: string;
  note_date: string;
  text: string;
  dictated_by: string;
}

export interface FinishSubmitProviderModelLevel {
  provider: string;
  provider_label: string;
  model: string;
  level: string;
  level_label: string;
  display: string;
}

export interface FinishSubmitReadyCheck {
  quotations: JsonObject;
  proofreading: JsonObject;
  work_notes: {
    confirmed_count: number;
    pending_count: number;
    dismissed_count: number;
    pending: FinishSubmitPendingNote[];
  };
  project_chats: {
    chat_count: number;
    total_turns: number;
    user_turn_count: number;
    assistant_turn_count: number;
    branch_count: number;
    interrupted_or_failed_count: number;
    policy_decline_count: number;
    unrecorded_chat_count: number;
    unrecorded_chats_unavailable: boolean;
    linked_conversation_count: number;
    external_chat_attachment_count: number;
    providers_models_levels: FinishSubmitProviderModelLevel[];
  };
  latest_download: JsonObject;
}

export interface FinishSubmitDisclosure {
  template: JsonObject;
  final_text: string;
  draft_text: string;
  saved: boolean;
  saved_at: string | null;
  saved_entry_id: string | null;
  saved_seq: number | null;
  customized: boolean;
  template_changed_since_save: boolean;
  include_assistive_technology_disclosure: boolean;
}

export interface FinishSubmitStampInfo {
  entry_id: string;
  seq: number;
  timestamp: string;
  captured_at: string;
  fingerprinted_seq: number;
  fingerprinted_hash: string;
  record_tag: string;
  fingerprint: string;
  copy_line: string;
  mailto_href: string;
  spoken_summary: string;
  note: string;
  copied_at: string | null;
  emailed_at: string | null;
  newer_work_since_stamp: boolean;
}

export interface FinishSubmitStampState {
  explanation: string;
  reference_prefix: string;
  can_stamp: boolean;
  latest_pre_seal: FinishSubmitStampInfo | null;
  pre_seal_count: number;
  post_seal_count: number;
}

export interface FinishSubmitSealState {
  upload_exact_notice: string;
  can_seal: boolean;
  latest_submission: JsonObject | null;
  submission_count: number;
  reseal_recommended: boolean;
  reseal_reasons: string[];
}

export interface FinishSubmitPacketState {
  last_exported_at: string | null;
  last_export_scope: string;
  last_export_submission_id: string | null;
  last_export_head_seq: number | null;
  outdated: boolean;
  export_scopes: string[];
  verifier_download_url: string;
  packet_download_url: string;
}

export interface FinishSubmitUploadLimits {
  docx_bytes: number;
  text_bytes: number;
  submission_bytes: number;
}

export interface FinishSubmitState {
  project: JsonObject;
  work_record_enabled: boolean;
  work_record_valid: boolean;
  work_record_status: string;
  work_record_entry_count: number;
  work_record_head_seq: number;
  work_record_verification_unavailable: boolean;
  work_record_error: string;
  state_unavailable: boolean;
  state_error: string;
  archived: boolean;
  steps: FinishSubmitStepItem[];
  completed_count: number;
  skipped_count: number;
  total_steps: number;
  resume_step: FinishSubmitStepId;
  last_active_step: FinishSubmitStepId;
  order_guidance: FinishSubmitOrderGuidance;
  ready_check: FinishSubmitReadyCheck;
  disclosure: FinishSubmitDisclosure;
  stamp: FinishSubmitStampState;
  seal: FinishSubmitSealState;
  packet: FinishSubmitPacketState;
  upload_limits: FinishSubmitUploadLimits;
  message: string;
  error: string;
}

export interface FinishSubmitCheckResult {
  ok: boolean;
  message: string;
  report: JsonObject;
  state: FinishSubmitState;
}

export interface FinishSubmitMutationResult {
  ok: boolean;
  message: string;
  duplicate: boolean;
  entry: JsonObject | null;
  state: FinishSubmitState;
}

export interface FinishSubmitStampResult {
  ok: boolean;
  message: string;
  stamp: JsonObject;
  state: FinishSubmitState;
}

export interface FinishSubmitSealResult {
  ok: boolean;
  message: string;
  sealed: JsonObject;
  state: FinishSubmitState;
}

function isPlainRecord(value: unknown): value is JsonObject {
  return Boolean(value && typeof value === 'object' && !Array.isArray(value));
}

function isFiniteInt(value: unknown): value is number {
  return typeof value === 'number' && Number.isFinite(value);
}

function isStepId(value: unknown): value is FinishSubmitStepId {
  return (
    value === 'ready_check' ||
    value === 'disclosure' ||
    value === 'stamp' ||
    value === 'seal' ||
    value === 'packet'
  );
}

function isStepStatus(value: unknown): value is FinishSubmitStepStatus {
  return value === 'done' || value === 'needs_attention' || value === 'skipped';
}

function isStepStatusLabel(value: unknown): value is FinishSubmitStepStatusLabel {
  return value === 'done' || value === 'needs attention' || value === 'skipped';
}

function parseStrings(value: unknown): string[] | null {
  if (!Array.isArray(value)) return null;
  const out: string[] = [];
  for (const item of value) {
    if (typeof item !== 'string') return null;
    out.push(item);
  }
  return out;
}

function optStr(value: unknown): string | null | undefined {
  if (value === null || value === undefined) return null;
  if (typeof value === 'string') return value;
  return undefined;
}

function optNum(value: unknown): number | null | undefined {
  if (value === null || value === undefined) return null;
  if (isFiniteInt(value)) return value;
  return undefined;
}

function parseStepItem(raw: unknown): FinishSubmitStepItem | null {
  if (!isPlainRecord(raw)) return null;
  if (
    !isStepId(raw.id) ||
    !isFiniteInt(raw.number) ||
    typeof raw.title !== 'string' ||
    typeof raw.optional !== 'boolean' ||
    !isStepStatus(raw.status) ||
    !isStepStatusLabel(raw.status_label) ||
    typeof raw.status_reason !== 'string' ||
    typeof raw.skipped !== 'boolean'
  ) {
    return null;
  }
  return {
    id: raw.id,
    number: raw.number,
    title: raw.title,
    optional: raw.optional,
    status: raw.status,
    status_label: raw.status_label,
    status_reason: raw.status_reason,
    skipped: raw.skipped,
  };
}

function parsePendingNotes(raw: unknown): FinishSubmitPendingNote[] | null {
  if (!Array.isArray(raw)) return null;
  const out: FinishSubmitPendingNote[] = [];
  for (const item of raw) {
    if (!isPlainRecord(item)) return null;
    if (
      typeof item.note_id !== 'string' ||
      typeof item.note_category !== 'string' ||
      typeof item.note_category_label !== 'string' ||
      typeof item.note_date !== 'string' ||
      typeof item.text !== 'string' ||
      typeof item.dictated_by !== 'string'
    ) {
      return null;
    }
    out.push({
      note_id: item.note_id,
      note_category: item.note_category,
      note_category_label: item.note_category_label,
      note_date: item.note_date,
      text: item.text,
      dictated_by: item.dictated_by,
    });
  }
  return out;
}

function parseProviderModelLevels(raw: unknown): FinishSubmitProviderModelLevel[] | null {
  if (!Array.isArray(raw)) return null;
  const out: FinishSubmitProviderModelLevel[] = [];
  for (const item of raw) {
    if (!isPlainRecord(item)) return null;
    if (
      typeof item.provider !== 'string' ||
      typeof item.provider_label !== 'string' ||
      typeof item.model !== 'string' ||
      typeof item.level !== 'string' ||
      typeof item.level_label !== 'string' ||
      typeof item.display !== 'string'
    ) {
      return null;
    }
    out.push({
      provider: item.provider,
      provider_label: item.provider_label,
      model: item.model,
      level: item.level,
      level_label: item.level_label,
      display: item.display,
    });
  }
  return out;
}

function parseStampInfo(raw: unknown): FinishSubmitStampInfo | null | undefined {
  if (raw === null || raw === undefined) return null;
  if (!isPlainRecord(raw)) return undefined;
  const copiedAt = optStr(raw.copied_at);
  const emailedAt = optStr(raw.emailed_at);
  if (
    typeof raw.entry_id !== 'string' ||
    !isFiniteInt(raw.seq) ||
    typeof raw.timestamp !== 'string' ||
    typeof raw.captured_at !== 'string' ||
    !isFiniteInt(raw.fingerprinted_seq) ||
    typeof raw.fingerprinted_hash !== 'string' ||
    typeof raw.record_tag !== 'string' ||
    typeof raw.fingerprint !== 'string' ||
    typeof raw.copy_line !== 'string' ||
    typeof raw.mailto_href !== 'string' ||
    typeof raw.spoken_summary !== 'string' ||
    typeof raw.note !== 'string' ||
    copiedAt === undefined ||
    emailedAt === undefined ||
    typeof raw.newer_work_since_stamp !== 'boolean'
  ) {
    return undefined;
  }
  return {
    entry_id: raw.entry_id,
    seq: raw.seq,
    timestamp: raw.timestamp,
    captured_at: raw.captured_at,
    fingerprinted_seq: raw.fingerprinted_seq,
    fingerprinted_hash: raw.fingerprinted_hash,
    record_tag: raw.record_tag,
    fingerprint: raw.fingerprint,
    copy_line: raw.copy_line,
    mailto_href: raw.mailto_href,
    spoken_summary: raw.spoken_summary,
    note: raw.note,
    copied_at: copiedAt,
    emailed_at: emailedAt,
    newer_work_since_stamp: raw.newer_work_since_stamp,
  };
}

export function parseFinishSubmitState(raw: unknown, status = 200): FinishSubmitState {
  if (!isPlainRecord(raw)) {
    throw new ApiError('Unexpected Finish and submit response from the library.', status);
  }
  if (
    !isPlainRecord(raw.project) ||
    typeof raw.work_record_enabled !== 'boolean' ||
    typeof raw.work_record_valid !== 'boolean' ||
    typeof raw.work_record_status !== 'string' ||
    !isFiniteInt(raw.work_record_entry_count) ||
    !isFiniteInt(raw.work_record_head_seq) ||
    typeof raw.work_record_verification_unavailable !== 'boolean' ||
    typeof raw.work_record_error !== 'string' ||
    typeof raw.state_unavailable !== 'boolean' ||
    typeof raw.state_error !== 'string' ||
    typeof raw.archived !== 'boolean' ||
    !Array.isArray(raw.steps) ||
    !isFiniteInt(raw.completed_count) ||
    !isFiniteInt(raw.skipped_count) ||
    !isFiniteInt(raw.total_steps) ||
    !isStepId(raw.resume_step) ||
    !isStepId(raw.last_active_step) ||
    !isPlainRecord(raw.order_guidance) ||
    !isPlainRecord(raw.ready_check) ||
    !isPlainRecord(raw.disclosure) ||
    !isPlainRecord(raw.stamp) ||
    !isPlainRecord(raw.seal) ||
    !isPlainRecord(raw.packet) ||
    !isPlainRecord(raw.upload_limits)
  ) {
    throw new ApiError('Incomplete Finish and submit data from the library.', status);
  }

  const steps: FinishSubmitStepItem[] = [];
  for (const stepRaw of raw.steps) {
    const parsedStep = parseStepItem(stepRaw);
    if (!parsedStep) {
      throw new ApiError('Invalid Finish and submit step list from the library.', status);
    }
    steps.push(parsedStep);
  }

  const og = raw.order_guidance;
  const ogSeq = parseStrings(og.sequence);
  if (
    !ogSeq ||
    typeof og.summary !== 'string' ||
    typeof og.seal_notice !== 'string' ||
    typeof og.stamp_explanation !== 'string'
  ) {
    throw new ApiError('Invalid order guidance in Finish and submit data.', status);
  }

  const rc = raw.ready_check;
  if (
    !isPlainRecord(rc.quotations) ||
    !isPlainRecord(rc.proofreading) ||
    !isPlainRecord(rc.work_notes) ||
    !isPlainRecord(rc.project_chats) ||
    !isPlainRecord(rc.latest_download)
  ) {
    throw new ApiError('Invalid ready-to-submit check data from the library.', status);
  }
  const wn = rc.work_notes;
  const pendingNotes = parsePendingNotes(wn.pending);
  if (
    !isFiniteInt(wn.confirmed_count) ||
    !isFiniteInt(wn.pending_count) ||
    !isFiniteInt(wn.dismissed_count) ||
    !pendingNotes
  ) {
    throw new ApiError('Invalid Work notes summary in Finish and submit data.', status);
  }
  const pc = rc.project_chats;
  const pml = parseProviderModelLevels(pc.providers_models_levels);
  if (
    !isFiniteInt(pc.chat_count) ||
    !isFiniteInt(pc.total_turns) ||
    !isFiniteInt(pc.user_turn_count) ||
    !isFiniteInt(pc.assistant_turn_count) ||
    !isFiniteInt(pc.branch_count) ||
    !isFiniteInt(pc.interrupted_or_failed_count) ||
    !isFiniteInt(pc.policy_decline_count) ||
    !isFiniteInt(pc.unrecorded_chat_count) ||
    typeof pc.unrecorded_chats_unavailable !== 'boolean' ||
    !isFiniteInt(pc.linked_conversation_count) ||
    !isFiniteInt(pc.external_chat_attachment_count) ||
    !pml
  ) {
    throw new ApiError('Invalid project chat summary in Finish and submit data.', status);
  }

  const disc = raw.disclosure;
  const savedAt = optStr(disc.saved_at);
  const savedEntryId = optStr(disc.saved_entry_id);
  const savedSeq = optNum(disc.saved_seq);
  if (
    !isPlainRecord(disc.template) ||
    typeof disc.final_text !== 'string' ||
    typeof disc.draft_text !== 'string' ||
    typeof disc.saved !== 'boolean' ||
    savedAt === undefined ||
    savedEntryId === undefined ||
    savedSeq === undefined ||
    typeof disc.customized !== 'boolean' ||
    typeof disc.template_changed_since_save !== 'boolean' ||
    typeof disc.include_assistive_technology_disclosure !== 'boolean'
  ) {
    throw new ApiError('Invalid AI disclosure data in Finish and submit response.', status);
  }

  const st = raw.stamp;
  const latestPreSeal = parseStampInfo(st.latest_pre_seal);
  if (
    typeof st.explanation !== 'string' ||
    typeof st.reference_prefix !== 'string' ||
    typeof st.can_stamp !== 'boolean' ||
    latestPreSeal === undefined ||
    !isFiniteInt(st.pre_seal_count) ||
    !isFiniteInt(st.post_seal_count)
  ) {
    throw new ApiError('Invalid Record stamp data in Finish and submit response.', status);
  }

  const sl = raw.seal;
  const resealReasons = parseStrings(sl.reseal_reasons);
  const latestSubmission =
    sl.latest_submission === null || sl.latest_submission === undefined
      ? null
      : isPlainRecord(sl.latest_submission)
        ? sl.latest_submission
        : undefined;
  if (
    typeof sl.upload_exact_notice !== 'string' ||
    typeof sl.can_seal !== 'boolean' ||
    latestSubmission === undefined ||
    !isFiniteInt(sl.submission_count) ||
    typeof sl.reseal_recommended !== 'boolean' ||
    !resealReasons
  ) {
    throw new ApiError('Invalid submission seal data in Finish and submit response.', status);
  }

  const pkt = raw.packet;
  const lastExportedAt = optStr(pkt.last_exported_at);
  const lastExportSubId = optStr(pkt.last_export_submission_id);
  const lastExportHeadSeq = optNum(pkt.last_export_head_seq);
  const exportScopes = parseStrings(pkt.export_scopes);
  if (
    lastExportedAt === undefined ||
    typeof pkt.last_export_scope !== 'string' ||
    lastExportSubId === undefined ||
    lastExportHeadSeq === undefined ||
    typeof pkt.outdated !== 'boolean' ||
    !exportScopes ||
    typeof pkt.verifier_download_url !== 'string' ||
    typeof pkt.packet_download_url !== 'string'
  ) {
    throw new ApiError('Invalid Record packet data in Finish and submit response.', status);
  }

  const lim = raw.upload_limits;
  if (
    !isFiniteInt(lim.docx_bytes) ||
    !isFiniteInt(lim.text_bytes) ||
    !isFiniteInt(lim.submission_bytes)
  ) {
    throw new ApiError('Invalid upload limits in Finish and submit response.', status);
  }

  return {
    project: raw.project,
    work_record_enabled: raw.work_record_enabled,
    work_record_valid: raw.work_record_valid,
    work_record_status: raw.work_record_status,
    work_record_entry_count: raw.work_record_entry_count,
    work_record_head_seq: raw.work_record_head_seq,
    work_record_verification_unavailable: raw.work_record_verification_unavailable,
    work_record_error: raw.work_record_error,
    state_unavailable: raw.state_unavailable,
    state_error: raw.state_error,
    archived: raw.archived,
    steps,
    completed_count: raw.completed_count,
    skipped_count: raw.skipped_count,
    total_steps: raw.total_steps,
    resume_step: raw.resume_step,
    last_active_step: raw.last_active_step,
    order_guidance: {
      sequence: ogSeq,
      summary: og.summary,
      seal_notice: og.seal_notice,
      stamp_explanation: og.stamp_explanation,
    },
    ready_check: {
      quotations: rc.quotations,
      proofreading: rc.proofreading,
      work_notes: {
        confirmed_count: wn.confirmed_count,
        pending_count: wn.pending_count,
        dismissed_count: wn.dismissed_count,
        pending: pendingNotes,
      },
      project_chats: {
        chat_count: pc.chat_count,
        total_turns: pc.total_turns,
        user_turn_count: pc.user_turn_count,
        assistant_turn_count: pc.assistant_turn_count,
        branch_count: pc.branch_count,
        interrupted_or_failed_count: pc.interrupted_or_failed_count,
        policy_decline_count: pc.policy_decline_count,
        unrecorded_chat_count: pc.unrecorded_chat_count,
        unrecorded_chats_unavailable: pc.unrecorded_chats_unavailable,
        linked_conversation_count: pc.linked_conversation_count,
        external_chat_attachment_count: pc.external_chat_attachment_count,
        providers_models_levels: pml,
      },
      latest_download: rc.latest_download,
    },
    disclosure: {
      template: disc.template,
      final_text: disc.final_text,
      draft_text: disc.draft_text,
      saved: disc.saved,
      saved_at: savedAt,
      saved_entry_id: savedEntryId,
      saved_seq: savedSeq,
      customized: disc.customized,
      template_changed_since_save: disc.template_changed_since_save,
      include_assistive_technology_disclosure: disc.include_assistive_technology_disclosure,
    },
    stamp: {
      explanation: st.explanation,
      reference_prefix: st.reference_prefix,
      can_stamp: st.can_stamp,
      latest_pre_seal: latestPreSeal,
      pre_seal_count: st.pre_seal_count,
      post_seal_count: st.post_seal_count,
    },
    seal: {
      upload_exact_notice: sl.upload_exact_notice,
      can_seal: sl.can_seal,
      latest_submission: latestSubmission,
      submission_count: sl.submission_count,
      reseal_recommended: sl.reseal_recommended,
      reseal_reasons: resealReasons,
    },
    packet: {
      last_exported_at: lastExportedAt,
      last_export_scope: pkt.last_export_scope,
      last_export_submission_id: lastExportSubId,
      last_export_head_seq: lastExportHeadSeq,
      outdated: pkt.outdated,
      export_scopes: exportScopes,
      verifier_download_url: pkt.verifier_download_url,
      packet_download_url: pkt.packet_download_url,
    },
    upload_limits: {
      docx_bytes: lim.docx_bytes,
      text_bytes: lim.text_bytes,
      submission_bytes: lim.submission_bytes,
    },
    message: typeof raw.message === 'string' ? raw.message : '',
    error: typeof raw.error === 'string' ? raw.error : '',
  };
}

export function parseFinishSubmitCheckResponse(
  raw: unknown,
  status: number,
): FinishSubmitCheckResult {
  if (!isPlainRecord(raw)) {
    throw new ApiError('Unexpected ready-to-submit check response from the library.', status);
  }
  if (
    typeof raw.ok !== 'boolean' ||
    typeof raw.message !== 'string' ||
    !isPlainRecord(raw.report)
  ) {
    throw new ApiError('Incomplete ready-to-submit check response from the library.', status);
  }
  return {
    ok: raw.ok,
    message: raw.message,
    report: raw.report,
    state: parseFinishSubmitState(raw.state, status),
  };
}

export function parseFinishSubmitMutationResponse(
  raw: unknown,
  status: number,
): FinishSubmitMutationResult {
  if (!isPlainRecord(raw)) {
    throw new ApiError('Unexpected Finish and submit update response from the library.', status);
  }
  const entry =
    raw.entry === null || raw.entry === undefined
      ? null
      : isPlainRecord(raw.entry)
        ? raw.entry
        : undefined;
  if (typeof raw.ok !== 'boolean' || typeof raw.message !== 'string' || entry === undefined) {
    throw new ApiError('Incomplete Finish and submit update response from the library.', status);
  }
  return {
    ok: raw.ok,
    message: raw.message,
    duplicate: raw.duplicate === true,
    entry,
    state: parseFinishSubmitState(raw.state, status),
  };
}

export function parseFinishSubmitStampResponse(
  raw: unknown,
  status: number,
): FinishSubmitStampResult {
  if (!isPlainRecord(raw)) {
    throw new ApiError('Unexpected Record stamp response from the library.', status);
  }
  if (typeof raw.ok !== 'boolean' || typeof raw.message !== 'string' || !isPlainRecord(raw.stamp)) {
    throw new ApiError('Incomplete Record stamp response from the library.', status);
  }
  return {
    ok: raw.ok,
    message: raw.message,
    stamp: raw.stamp,
    state: parseFinishSubmitState(raw.state, status),
  };
}

export function parseFinishSubmitSealResponse(
  raw: unknown,
  status: number,
): FinishSubmitSealResult {
  if (!isPlainRecord(raw)) {
    throw new ApiError('Unexpected submission seal response from the library.', status);
  }
  if (
    typeof raw.ok !== 'boolean' ||
    typeof raw.message !== 'string' ||
    !isPlainRecord(raw.sealed)
  ) {
    throw new ApiError('Incomplete submission seal response from the library.', status);
  }
  return {
    ok: raw.ok,
    message: raw.message,
    sealed: raw.sealed,
    state: parseFinishSubmitState(raw.state, status),
  };
}

export async function apiFinishSubmitGet(
  projectId: string,
  signal?: AbortSignal,
): Promise<FinishSubmitState> {
  const raw = await apiGet<unknown>(
    `/api/projects/${encodeURIComponent(projectId)}/finish`,
    signal,
  );
  return parseFinishSubmitState(raw, 200);
}

export async function apiFinishSubmitRunCheck(
  projectId: string,
  fields: Fields,
  signal?: AbortSignal,
): Promise<FinishSubmitCheckResult> {
  const { status, raw } = await apiPostFields(
    `/api/projects/${encodeURIComponent(projectId)}/finish/check`,
    fields,
    signal,
  );
  return parseFinishSubmitCheckResponse(raw, status);
}

export async function apiFinishSubmitSaveDisclosure(
  projectId: string,
  fields: Fields,
  signal?: AbortSignal,
): Promise<FinishSubmitMutationResult> {
  const { status, raw } = await apiPostFields(
    `/api/projects/${encodeURIComponent(projectId)}/finish/disclosure`,
    fields,
    signal,
  );
  return parseFinishSubmitMutationResponse(raw, status);
}

export async function apiFinishSubmitCreateStamp(
  projectId: string,
  fields: Fields = {},
  signal?: AbortSignal,
): Promise<FinishSubmitStampResult> {
  const { status, raw } = await apiPostFields(
    `/api/projects/${encodeURIComponent(projectId)}/finish/stamp`,
    fields,
    signal,
  );
  return parseFinishSubmitStampResponse(raw, status);
}

export async function apiFinishSubmitSeal(
  projectId: string,
  fields: Fields,
  signal?: AbortSignal,
): Promise<FinishSubmitSealResult> {
  const { status, raw } = await apiPostFields(
    `/api/projects/${encodeURIComponent(projectId)}/finish/seal`,
    fields,
    signal,
  );
  return parseFinishSubmitSealResponse(raw, status);
}

export async function apiFinishSubmitUpdateStep(
  projectId: string,
  fields: Fields,
  signal?: AbortSignal,
): Promise<FinishSubmitMutationResult> {
  const { status, raw } = await apiPostFields(
    `/api/projects/${encodeURIComponent(projectId)}/finish/step`,
    fields,
    signal,
  );
  return parseFinishSubmitMutationResponse(raw, status);
}
