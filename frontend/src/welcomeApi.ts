import { ApiError, apiPostFields } from './api';

export const WELCOME_STEP_IDS = [
  'books-folder',
  'display',
  'tour',
  'demo',
  'ai-assistant',
] as const;

export type WelcomeStepId = (typeof WELCOME_STEP_IDS)[number];

export type WelcomeStatusKind = 'pending' | 'in_progress' | 'completed' | 'skipped';
export type WelcomePromptStatusKind = WelcomeStatusKind | 'unavailable';

export interface WelcomePromptSummary {
  should_auto_open: boolean;
  status: WelcomePromptStatusKind;
  current_step: WelcomeStepId;
  step_number: number;
  total_steps: number;
  first_run_settled: boolean;
  unavailable: boolean;
}

export type WelcomeStepItem = {
  id: WelcomeStepId;
  number: number;
  title: string;
  short_title: string;
  summary: string;
  completed: boolean;
  current: boolean;
};

export type WelcomeBooksFolderInfo = {
  current_path: string;
  chosen_path: string;
  pending_switch: boolean;
  exists: boolean;
  writable: boolean;
  confirmed: boolean;
  book_count: number | null;
  root_source: string;
  binding_available: boolean;
  env_override_active: boolean;
};

export type WelcomeAssistantSummary = {
  enabled: boolean;
  provider: string;
  budget_accepted: boolean;
  unavailable: boolean;
  all_paid_features_off: boolean;
  settings_url: string;
};

export type WelcomeData = {
  status: WelcomeStatusKind;
  first_run_settled: boolean;
  should_auto_open: boolean;
  existing_library: boolean;
  is_demo: boolean;
  current_step: WelcomeStepId;
  step_number: number;
  total_steps: number;
  completed_steps: WelcomeStepId[];
  steps: WelcomeStepItem[];
  completed_at: string | null;
  skipped_at: string | null;
  state_unavailable: boolean;
  state_error: string;
  books_folder: WelcomeBooksFolderInfo;
  assistant: WelcomeAssistantSummary;
};

export interface HelpData {
  welcome: WelcomeData;
  books_folder_path: string;
  book_count: number | null;
  assistant_enabled: boolean;
  all_paid_features_off: boolean;
}

export function formatBookCount(count: number | null): string {
  if (count === null) {
    return 'Could not read the current book count';
  }
  if (count === 0) {
    return 'No books indexed yet';
  }
  return `${count} ${count === 1 ? 'book' : 'books'}`;
}

export interface WelcomeMutationResponse {
  ok: boolean;
  message: string;
  welcome: WelcomeData;
}

export interface WelcomeDemoBookInfo {
  id: string;
  title: string;
  author: string;
  description: string;
}

export interface WelcomeDemoOverview {
  read_only: true;
  paid_features_off: true;
  notice: string;
  book: WelcomeDemoBookInfo;
  sample_queries: string[];
}

export interface WelcomeDemoMatch {
  id: string;
  title: string;
  attribution: string;
  location: string;
  text: string;
}

export interface WelcomeDemoSearch {
  query: string;
  engine: 'exact';
  read_only: true;
  paid_features_off: true;
  matches: WelcomeDemoMatch[];
  warnings: string[];
}

export interface WelcomeDemoBlock {
  id: string;
  kind: string;
  text: string;
  location: string;
  selected: boolean;
}

export interface WelcomeDemoRead {
  passage_id: string;
  title: string;
  attribution: string;
  location: string;
  text: string;
  blocks: WelcomeDemoBlock[];
  read_only: true;
}

export interface WelcomeDemoCite {
  passage_id: string;
  full_note: string;
  short_note: string;
  bibliography: string;
  warnings: string[];
  read_only: true;
}

function asRecord(value: unknown): Record<string, unknown> | null {
  if (typeof value !== 'object' || value === null || Array.isArray(value)) {
    return null;
  }
  return Object.fromEntries(Object.entries(value));
}

function readString(
  obj: Record<string, unknown>,
  key: string,
  status: number,
  label: string,
): string {
  const val = obj[key];
  if (typeof val !== 'string') {
    throw new ApiError(`Unexpected response while reading ${label}.`, status);
  }
  return val;
}

function readOptionalNullableString(
  obj: Record<string, unknown>,
  key: string,
  status: number,
  label: string,
): string | null {
  const val = obj[key];
  if (val === undefined || val === null) return null;
  if (typeof val !== 'string') {
    throw new ApiError(`Unexpected response while reading ${label}.`, status);
  }
  return val;
}

function readBoolean(
  obj: Record<string, unknown>,
  key: string,
  status: number,
  label: string,
): boolean {
  const val = obj[key];
  if (typeof val !== 'boolean') {
    throw new ApiError(`Unexpected response while reading ${label}.`, status);
  }
  return val;
}

function readNumber(
  obj: Record<string, unknown>,
  key: string,
  status: number,
  label: string,
): number {
  const val = obj[key];
  if (typeof val !== 'number' || !Number.isFinite(val)) {
    throw new ApiError(`Unexpected response while reading ${label}.`, status);
  }
  return val;
}

function readNullableCount(
  obj: Record<string, unknown>,
  key: string,
  status: number,
  label: string,
): number | null {
  const val = obj[key];
  if (val === null) return null;
  if (typeof val !== 'number' || !Number.isInteger(val) || val < 0) {
    throw new ApiError(`Unexpected response while reading ${label}.`, status);
  }
  return val;
}

function readStringArray(
  obj: Record<string, unknown>,
  key: string,
  status: number,
  label: string,
): string[] {
  const val = obj[key];
  if (!Array.isArray(val) || !val.every((item) => typeof item === 'string')) {
    throw new ApiError(`Unexpected response while reading ${label}.`, status);
  }
  return [...val];
}

export function isWelcomeStepId(value: unknown): value is WelcomeStepId {
  return (
    value === 'books-folder' ||
    value === 'display' ||
    value === 'tour' ||
    value === 'demo' ||
    value === 'ai-assistant'
  );
}

function parseWelcomeStatus(value: unknown, status: number): WelcomeStatusKind {
  if (
    value === 'pending' ||
    value === 'in_progress' ||
    value === 'completed' ||
    value === 'skipped'
  ) {
    return value;
  }
  throw new ApiError('Unexpected response while reading welcome status.', status);
}

function parsePromptStatus(value: unknown): WelcomePromptStatusKind | null {
  if (
    value === 'pending' ||
    value === 'in_progress' ||
    value === 'completed' ||
    value === 'skipped' ||
    value === 'unavailable'
  ) {
    return value;
  }
  return null;
}

export function parseWelcomePromptSummary(raw: unknown): WelcomePromptSummary | null {
  const obj = asRecord(raw);
  if (!obj) return null;
  const status = parsePromptStatus(obj.status);
  if (
    status === null ||
    typeof obj.should_auto_open !== 'boolean' ||
    !isWelcomeStepId(obj.current_step) ||
    typeof obj.step_number !== 'number' ||
    !Number.isFinite(obj.step_number) ||
    typeof obj.total_steps !== 'number' ||
    !Number.isFinite(obj.total_steps) ||
    typeof obj.first_run_settled !== 'boolean' ||
    typeof obj.unavailable !== 'boolean'
  ) {
    return null;
  }
  return {
    should_auto_open: obj.should_auto_open,
    status,
    current_step: obj.current_step,
    step_number: obj.step_number,
    total_steps: obj.total_steps,
    first_run_settled: obj.first_run_settled,
    unavailable: obj.unavailable,
  };
}

function parseStepItem(raw: unknown, status: number): WelcomeStepItem {
  const obj = asRecord(raw);
  if (!obj || !isWelcomeStepId(obj.id)) {
    throw new ApiError('Unexpected response while reading welcome step.', status);
  }
  return {
    id: obj.id,
    number: readNumber(obj, 'number', status, 'welcome step number'),
    title: readString(obj, 'title', status, 'welcome step title'),
    short_title: readString(obj, 'short_title', status, 'welcome step short title'),
    summary: readString(obj, 'summary', status, 'welcome step summary'),
    completed: readBoolean(obj, 'completed', status, 'welcome step completed flag'),
    current: readBoolean(obj, 'current', status, 'welcome step current flag'),
  };
}

function parseBooksFolderInfo(raw: unknown, status: number): WelcomeBooksFolderInfo {
  const obj = asRecord(raw);
  if (!obj) {
    throw new ApiError('Unexpected response while reading books folder details.', status);
  }
  return {
    current_path: readString(obj, 'current_path', status, 'current books folder'),
    chosen_path: readString(obj, 'chosen_path', status, 'chosen books folder'),
    pending_switch: readBoolean(obj, 'pending_switch', status, 'books folder switch state'),
    exists: readBoolean(obj, 'exists', status, 'books folder existence'),
    writable: readBoolean(obj, 'writable', status, 'books folder writability'),
    confirmed: readBoolean(obj, 'confirmed', status, 'books folder confirmation'),
    book_count: readNullableCount(obj, 'book_count', status, 'books count'),
    root_source: readString(obj, 'root_source', status, 'books folder source'),
    binding_available: readBoolean(obj, 'binding_available', status, 'saved folder binding'),
    env_override_active: readBoolean(obj, 'env_override_active', status, 'folder override'),
  };
}

function parseAssistantSummary(raw: unknown, status: number): WelcomeAssistantSummary {
  const obj = asRecord(raw);
  if (!obj) {
    throw new ApiError('Unexpected response while reading AI assistant status.', status);
  }
  const settingsUrl = readString(obj, 'settings_url', status, 'AI assistant settings URL');
  const safeSettingsUrl =
    settingsUrl.startsWith('/') && !settingsUrl.startsWith('//') ? settingsUrl : '/settings/ai';
  return {
    enabled: readBoolean(obj, 'enabled', status, 'AI assistant enabled flag'),
    provider: readString(obj, 'provider', status, 'AI assistant provider'),
    budget_accepted: readBoolean(obj, 'budget_accepted', status, 'AI assistant budget flag'),
    unavailable: readBoolean(obj, 'unavailable', status, 'AI assistant availability'),
    all_paid_features_off: readBoolean(
      obj,
      'all_paid_features_off',
      status,
      'paid features default flag',
    ),
    settings_url: safeSettingsUrl,
  };
}

export function parseWelcomeData(raw: unknown, status = 200): WelcomeData {
  const obj = asRecord(raw);
  if (!obj) {
    throw new ApiError('Unexpected response while reading welcome state.', status);
  }
  const currentStepRaw = obj.current_step;
  if (!isWelcomeStepId(currentStepRaw)) {
    throw new ApiError('Unexpected response while reading current welcome step.', status);
  }
  const completedRaw = obj.completed_steps;
  if (!Array.isArray(completedRaw) || !completedRaw.every(isWelcomeStepId)) {
    throw new ApiError('Unexpected response while reading completed welcome steps.', status);
  }
  const stepsRaw = obj.steps;
  if (!Array.isArray(stepsRaw) || stepsRaw.length === 0) {
    throw new ApiError('Unexpected response while reading welcome steps list.', status);
  }
  return {
    status: parseWelcomeStatus(obj.status, status),
    first_run_settled: readBoolean(obj, 'first_run_settled', status, 'welcome completion state'),
    should_auto_open: readBoolean(obj, 'should_auto_open', status, 'welcome auto-open flag'),
    existing_library: readBoolean(obj, 'existing_library', status, 'existing library flag'),
    is_demo: readBoolean(obj, 'is_demo', status, 'demo mode flag'),
    current_step: currentStepRaw,
    step_number: readNumber(obj, 'step_number', status, 'welcome step number'),
    total_steps: readNumber(obj, 'total_steps', status, 'welcome total steps'),
    completed_steps: [...completedRaw],
    steps: stepsRaw.map((item) => parseStepItem(item, status)),
    completed_at: readOptionalNullableString(obj, 'completed_at', status, 'completed time'),
    skipped_at: readOptionalNullableString(obj, 'skipped_at', status, 'skipped time'),
    state_unavailable: readBoolean(obj, 'state_unavailable', status, 'welcome availability'),
    state_error: readString(obj, 'state_error', status, 'welcome state error'),
    books_folder: parseBooksFolderInfo(obj.books_folder, status),
    assistant: parseAssistantSummary(obj.assistant, status),
  };
}

export function parseHelpData(raw: unknown, status = 200): HelpData {
  const obj = asRecord(raw);
  if (!obj) {
    throw new ApiError('Unexpected response while reading Help page.', status);
  }
  return {
    welcome: parseWelcomeData(obj.welcome, status),
    books_folder_path: readString(obj, 'books_folder_path', status, 'books folder path'),
    book_count: readNullableCount(obj, 'book_count', status, 'books count'),
    assistant_enabled: readBoolean(obj, 'assistant_enabled', status, 'AI assistant status'),
    all_paid_features_off: readBoolean(
      obj,
      'all_paid_features_off',
      status,
      'paid features status',
    ),
  };
}

export function parseWelcomeMutationResponse(raw: unknown, status = 200): WelcomeMutationResponse {
  const obj = asRecord(raw);
  if (!obj) {
    throw new ApiError('Unexpected response after updating welcome progress.', status);
  }
  return {
    ok: readBoolean(obj, 'ok', status, 'welcome update status'),
    message: readString(obj, 'message', status, 'welcome update message'),
    welcome: parseWelcomeData(obj.welcome, status),
  };
}

export function parseDemoOverview(raw: unknown, status = 200): WelcomeDemoOverview {
  const obj = asRecord(raw);
  if (!obj || obj.read_only !== true || obj.paid_features_off !== true) {
    throw new ApiError('Unexpected response while loading the demo library.', status);
  }
  const bookObj = asRecord(obj.book);
  if (!bookObj) {
    throw new ApiError('Unexpected response while reading the demo book.', status);
  }
  return {
    read_only: true,
    paid_features_off: true,
    notice: readString(obj, 'notice', status, 'demo notice'),
    book: {
      id: readString(bookObj, 'id', status, 'demo book identifier'),
      title: readString(bookObj, 'title', status, 'demo book title'),
      author: readString(bookObj, 'author', status, 'demo book author'),
      description: readString(bookObj, 'description', status, 'demo book description'),
    },
    sample_queries: readStringArray(obj, 'sample_queries', status, 'demo sample queries'),
  };
}

export function parseDemoSearch(raw: unknown, status = 200): WelcomeDemoSearch {
  const obj = asRecord(raw);
  if (!obj || obj.read_only !== true || obj.paid_features_off !== true || obj.engine !== 'exact') {
    throw new ApiError('Unexpected response while searching the demo library.', status);
  }
  const rawMatches = obj.matches;
  if (!Array.isArray(rawMatches)) {
    throw new ApiError('Unexpected response while reading demo search matches.', status);
  }
  const matches: WelcomeDemoMatch[] = rawMatches.map((item) => {
    const rec = asRecord(item);
    if (!rec) {
      throw new ApiError('Unexpected demo match shape.', status);
    }
    return {
      id: readString(rec, 'id', status, 'demo match identifier'),
      title: readString(rec, 'title', status, 'demo match title'),
      attribution: readString(rec, 'attribution', status, 'demo match attribution'),
      location: readString(rec, 'location', status, 'demo match location'),
      text: readString(rec, 'text', status, 'demo match text'),
    };
  });
  return {
    query: readString(obj, 'query', status, 'demo search query'),
    engine: 'exact',
    read_only: true,
    paid_features_off: true,
    matches,
    warnings: readStringArray(obj, 'warnings', status, 'demo search warnings'),
  };
}

export function parseDemoRead(raw: unknown, status = 200): WelcomeDemoRead {
  const obj = asRecord(raw);
  if (!obj || obj.read_only !== true) {
    throw new ApiError('Unexpected response while reading the demo passage.', status);
  }
  const rawBlocks = obj.blocks;
  if (!Array.isArray(rawBlocks)) {
    throw new ApiError('Unexpected response while reading demo passage blocks.', status);
  }
  const blocks: WelcomeDemoBlock[] = rawBlocks.map((item) => {
    const rec = asRecord(item);
    if (!rec) {
      throw new ApiError('Unexpected demo passage block.', status);
    }
    return {
      id: readString(rec, 'id', status, 'demo block id'),
      kind: readString(rec, 'kind', status, 'demo block kind'),
      text: readString(rec, 'text', status, 'demo block text'),
      location: readString(rec, 'location', status, 'demo block location'),
      selected: readBoolean(rec, 'selected', status, 'demo block selected flag'),
    };
  });
  return {
    passage_id: readString(obj, 'passage_id', status, 'demo passage id'),
    title: readString(obj, 'title', status, 'demo passage title'),
    attribution: readString(obj, 'attribution', status, 'demo passage attribution'),
    location: readString(obj, 'location', status, 'demo passage location'),
    text: readString(obj, 'text', status, 'demo passage text'),
    blocks,
    read_only: true,
  };
}

export function parseDemoCite(raw: unknown, status = 200): WelcomeDemoCite {
  const obj = asRecord(raw);
  if (!obj || obj.read_only !== true) {
    throw new ApiError('Unexpected response while reading the demo citation draft.', status);
  }
  return {
    passage_id: readString(obj, 'passage_id', status, 'demo citation passage id'),
    full_note: readString(obj, 'full_note', status, 'demo full note'),
    short_note: readString(obj, 'short_note', status, 'demo short note'),
    bibliography: readString(obj, 'bibliography', status, 'demo bibliography'),
    warnings: readStringArray(obj, 'warnings', status, 'demo citation warnings'),
    read_only: true,
  };
}

async function fetchJson(
  path: string,
  signal?: AbortSignal,
): Promise<{ status: number; raw: unknown }> {
  const response = await fetch(path, {
    signal,
    credentials: 'same-origin',
    headers: { Accept: 'application/json' },
  });
  const raw: unknown = await response.json().catch(() => null);
  if (signal?.aborted) {
    throw new DOMException('The request was aborted.', 'AbortError');
  }
  if (!response.ok) {
    const rec = asRecord(raw);
    const errText = rec && typeof rec.error === 'string' ? rec.error : '';
    throw new ApiError(
      errText || `The request could not finish (${response.status}). Please try again.`,
      response.status,
    );
  }
  return { status: response.status, raw };
}

export async function apiWelcomeProgress(
  currentStep: WelcomeStepId,
  completedStep?: WelcomeStepId,
  signal?: AbortSignal,
): Promise<WelcomeMutationResponse> {
  const fields: Record<string, string> = { current_step: currentStep };
  if (completedStep) fields.completed_step = completedStep;
  const { status, raw } = await apiPostFields('/api/welcome/progress', fields, signal);
  return parseWelcomeMutationResponse(raw, status);
}

export async function apiWelcomeBooksFolder(
  folderPath: string,
  signal?: AbortSignal,
): Promise<WelcomeMutationResponse> {
  const { status, raw } = await apiPostFields(
    '/api/welcome/books-folder',
    { folder_path: folderPath },
    signal,
  );
  return parseWelcomeMutationResponse(raw, status);
}

export async function apiWelcomeComplete(signal?: AbortSignal): Promise<WelcomeMutationResponse> {
  const { status, raw } = await apiPostFields('/api/welcome/complete', {}, signal);
  return parseWelcomeMutationResponse(raw, status);
}

export async function apiWelcomeSkip(signal?: AbortSignal): Promise<WelcomeMutationResponse> {
  const { status, raw } = await apiPostFields('/api/welcome/skip', {}, signal);
  return parseWelcomeMutationResponse(raw, status);
}

export async function apiWelcomeDemoOverview(signal?: AbortSignal): Promise<WelcomeDemoOverview> {
  const { status, raw } = await fetchJson('/api/welcome/demo', signal);
  return parseDemoOverview(raw, status);
}

export async function apiWelcomeDemoSearch(
  query: string,
  signal?: AbortSignal,
): Promise<WelcomeDemoSearch> {
  const params = new URLSearchParams({ q: query });
  const { status, raw } = await fetchJson(`/api/welcome/demo/search?${params.toString()}`, signal);
  return parseDemoSearch(raw, status);
}

export async function apiWelcomeDemoRead(
  passageId: string,
  signal?: AbortSignal,
): Promise<WelcomeDemoRead> {
  const { status, raw } = await fetchJson(
    `/api/welcome/demo/read/${encodeURIComponent(passageId)}`,
    signal,
  );
  return parseDemoRead(raw, status);
}

export async function apiWelcomeDemoCite(
  passageId: string,
  signal?: AbortSignal,
): Promise<WelcomeDemoCite> {
  const { status, raw } = await fetchJson(
    `/api/welcome/demo/cite/${encodeURIComponent(passageId)}`,
    signal,
  );
  return parseDemoCite(raw, status);
}
