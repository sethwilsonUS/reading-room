import { QueryClient, useQuery } from '@tanstack/react-query';
import { useLocation, useNavigationType } from 'react-router-dom';
import { useEffect, useRef } from 'react';
import type { components } from './generated/api';

export type JsonValue = null | boolean | number | string | JsonValue[] | JsonObject;
export interface JsonObject {
  [key: string]: JsonValue | undefined;
}
export type UiPage = components['schemas']['UiPage'];
export type Fields = NonNullable<components['schemas']['UiAction']['fields']>;
export type ActionResponse = UiPage | components['schemas']['UiRedirect'];
export type ZoteroSendResponse = components['schemas']['ZoteroSendResponse'];

export const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      retry: false,
      refetchOnWindowFocus: false,
      refetchOnReconnect: false,
      refetchInterval: false,
      networkMode: 'always',
    },
    mutations: { retry: false, networkMode: 'always' },
  },
});
export const pageKey = (path: string) => ['page', path] as const;

export class ApiError extends Error {
  constructor(
    message: string,
    public status: number,
    public page?: UiPage,
  ) {
    super(message);
    this.name = 'ApiError';
  }
}

export function isPage(value: unknown): value is UiPage {
  return (
    !!value &&
    typeof value === 'object' &&
    'page' in value &&
    typeof value.page === 'string' &&
    'data' in value &&
    !!value.data &&
    typeof value.data === 'object' &&
    !Array.isArray(value.data) &&
    'title' in value &&
    typeof value.title === 'string'
  );
}

function uiUrl(path: string) {
  if (!path.startsWith('/') || path.startsWith('//'))
    throw new Error('Use a local Reading Room address.');
  return path.startsWith('/api/') ? path : '/api/ui' + path;
}

async function failure(response: Response): Promise<never> {
  const payload: unknown = await response.json().catch(() => null);
  const page = isPage(payload) ? payload : undefined;
  const permissionError =
    page && 'permission_error' in page.data && typeof page.data.permission_error === 'string'
      ? page.data.permission_error
      : undefined;
  let message = page?.data.error || permissionError || page?.data.message;
  if (
    payload &&
    typeof payload === 'object' &&
    'error' in payload &&
    typeof payload.error === 'string'
  )
    message = payload.error;
  throw new ApiError(
    typeof message === 'string'
      ? message
      : `The request could not finish (${response.status}). Please try again.`,
    response.status,
    page,
  );
}

export async function apiGet<T = UiPage>(
  path: string,
  signal?: AbortSignal,
  redirects = 0,
): Promise<T> {
  const response = await fetch(uiUrl(path), {
    signal,
    credentials: 'same-origin',
    headers: { Accept: 'application/json' },
  });
  if (!response.ok) return failure(response);
  const value: unknown = await response.json();
  if (
    value &&
    typeof value === 'object' &&
    'redirect' in value &&
    typeof value.redirect === 'string'
  ) {
    if (redirects >= 5 || !value.redirect.startsWith('/') || value.redirect.startsWith('//'))
      throw new ApiError(
        'That page could not be reopened. Return to the Reading Room and try again.',
        400,
      );
    return apiGet<T>(value.redirect, signal, redirects + 1);
  }
  return value as T;
}

let token: Promise<string> | undefined;
export function csrfToken(): Promise<string> {
  if (!token)
    token = apiGet<{ csrf: string }>('/api/ui/bootstrap')
      .then((value) => {
        if (!value.csrf) throw new Error('The local session could not be opened. Reload the page.');
        return value.csrf;
      })
      .catch((error) => {
        token = undefined;
        throw error;
      });
  return token;
}

async function actionResponse(
  path: string,
  fields: Fields,
  signal?: AbortSignal,
): Promise<Response> {
  if (signal?.aborted) throw new DOMException('The request was aborted.', 'AbortError');
  const csrf = await csrfToken();
  if (signal?.aborted) throw new DOMException('The request was aborted.', 'AbortError');
  const response = await fetch(uiUrl(path), {
    method: 'POST',
    signal,
    credentials: 'same-origin',
    headers: {
      Accept: 'application/json',
      'Content-Type': 'application/json',
      'X-CSRF-Token': csrf,
    },
    body: JSON.stringify({ fields }),
  });
  if (!response.ok) {
    if (response.status === 403 && !signal?.aborted) token = undefined;
    return failure(response);
  }
  return response;
}

export async function apiAction(
  path: string,
  fields: Fields = {},
  signal?: AbortSignal,
): Promise<ActionResponse> {
  const response = await actionResponse(path, fields, signal);
  return response.json() as Promise<ActionResponse>;
}

export async function apiPostFields(
  path: string,
  fields: Fields = {},
  signal?: AbortSignal,
): Promise<{ status: number; raw: unknown }> {
  const response = await actionResponse(path, fields, signal);
  const raw: unknown = await response.json().catch(() => null);
  if (signal?.aborted) {
    throw new DOMException('The request was aborted.', 'AbortError');
  }
  return { status: response.status, raw };
}

export interface WorkRecordActivityResult {
  recorded: boolean;
  project_id: string;
  project_title: string;
  work_record_enabled: boolean;
  scope: string;
  target_id: string;
  message: string;
  entry: JsonObject | null;
}

export async function apiWorkRecordActivity(
  path: string,
  fields: Fields = {},
  signal?: AbortSignal,
): Promise<WorkRecordActivityResult> {
  const response = await actionResponse(path, fields, signal);
  const raw: unknown = await response.json();
  if (signal?.aborted) {
    throw new DOMException('The request was aborted.', 'AbortError');
  }
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
    throw new ApiError('Unexpected work-record response from the library.', response.status);
  }
  const obj = raw as Record<string, unknown>;
  if (
    typeof obj.recorded !== 'boolean' ||
    typeof obj.project_id !== 'string' ||
    typeof obj.work_record_enabled !== 'boolean' ||
    typeof obj.scope !== 'string' ||
    typeof obj.target_id !== 'string' ||
    typeof obj.message !== 'string'
  ) {
    throw new ApiError('Incomplete work-record response from the library.', response.status);
  }
  const rawEntry = obj.entry;
  const entryIsObject = Boolean(
    rawEntry && typeof rawEntry === 'object' && !Array.isArray(rawEntry),
  );
  if (rawEntry !== null && rawEntry !== undefined && !entryIsObject) {
    throw new ApiError('Incomplete work-record response from the library.', response.status);
  }
  if (obj.recorded && !entryIsObject) {
    throw new ApiError('Incomplete work-record response from the library.', response.status);
  }
  const entry = entryIsObject ? (rawEntry as JsonObject) : null;
  return {
    recorded: obj.recorded,
    project_id: obj.project_id,
    project_title: typeof obj.project_title === 'string' ? obj.project_title : '',
    work_record_enabled: obj.work_record_enabled,
    scope: obj.scope,
    target_id: obj.target_id,
    message: obj.message,
    entry,
  };
}

function stringArray(value: unknown): string[] | null {
  if (value === undefined) return [];
  if (!Array.isArray(value) || value.some((item) => typeof item !== 'string')) return null;
  return value;
}

function unverifiedList(value: unknown): Record<string, unknown>[] | null {
  if (value === undefined) return [];
  if (
    !Array.isArray(value) ||
    value.some((item) => !item || typeof item !== 'object' || Array.isArray(item))
  )
    return null;
  return value;
}

function isObjectRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value && typeof value === 'object' && !Array.isArray(value));
}

export function parseZoteroSendResponse(value: unknown): ZoteroSendResponse {
  if (!isObjectRecord(value))
    throw new ApiError(
      'The Zotero response could not be read. Try downloading CSL-JSON instead.',
      500,
    );
  const data = value;
  const missing = stringArray(data.missing_fields);
  const review = stringArray(data.review_fields);
  const warnings = stringArray(data.warnings);
  const unverified = unverifiedList(data.unverified_fields);
  const sessionId =
    data.session_id === undefined || data.session_id === null
      ? null
      : typeof data.session_id === 'string'
        ? data.session_id
        : undefined;
  if (
    typeof data.sent !== 'boolean' ||
    typeof data.zotero_running !== 'boolean' ||
    typeof data.status !== 'string' ||
    typeof data.endpoint !== 'string' ||
    typeof data.message !== 'string' ||
    typeof data.items_sent !== 'number' ||
    !Number.isFinite(data.items_sent) ||
    typeof data.target_id !== 'string' ||
    typeof data.target_scope !== 'string' ||
    typeof data.verification_state !== 'string' ||
    typeof data.ready !== 'boolean' ||
    typeof data.needs_review !== 'boolean' ||
    typeof data.filename !== 'string' ||
    typeof data.csl_item_count !== 'number' ||
    !Number.isFinite(data.csl_item_count) ||
    sessionId === undefined ||
    !missing ||
    !review ||
    !warnings ||
    !unverified
  )
    throw new ApiError(
      'The Zotero response could not be read. Try downloading CSL-JSON instead.',
      500,
    );
  return {
    sent: data.sent,
    zotero_running: data.zotero_running,
    status: data.status,
    endpoint: data.endpoint,
    message: data.message,
    items_sent: data.items_sent,
    session_id: sessionId,
    target_id: data.target_id,
    target_scope: data.target_scope,
    verification_state: data.verification_state,
    ready: data.ready,
    needs_review: data.needs_review,
    missing_fields: missing,
    review_fields: review,
    unverified_fields: unverified,
    warnings,
    filename: data.filename,
    csl_item_count: data.csl_item_count,
  };
}

export async function apiSendToZotero(
  targetId: string,
  fields: Fields = {},
  signal?: AbortSignal,
): Promise<ZoteroSendResponse> {
  const response = await actionResponse(
    `/api/zotero/send/${encodeURIComponent(targetId)}`,
    fields,
    signal,
  );
  const payload: unknown = await response.json().catch(() => null);
  if (signal?.aborted) throw new DOMException('Aborted', 'AbortError');
  return parseZoteroSendResponse(payload);
}

export interface QuotationCheckAckResult {
  ok: boolean;
  message: string;
  acknowledgment: JsonObject | null;
  acknowledgments: JsonObject[];
  work_record_entry: JsonObject | null;
}

function isPlainRecord(value: unknown): value is JsonObject {
  return Boolean(value && typeof value === 'object' && !Array.isArray(value));
}

export async function apiQuotationAck(
  path: string,
  fields: Fields = {},
  signal?: AbortSignal,
): Promise<QuotationCheckAckResult> {
  const response = await actionResponse(path, fields, signal);
  const raw: unknown = await response.json();
  if (signal?.aborted) {
    throw new DOMException('The request was aborted.', 'AbortError');
  }
  if (!isPlainRecord(raw)) {
    throw new ApiError('Unexpected quotation-check response from the library.', response.status);
  }
  if (typeof raw.ok !== 'boolean' || typeof raw.message !== 'string') {
    throw new ApiError('Incomplete quotation-check response from the library.', response.status);
  }
  const rawAck = raw.acknowledgment;
  if (rawAck !== null && rawAck !== undefined && !isPlainRecord(rawAck)) {
    throw new ApiError('Invalid acknowledgment payload from the library.', response.status);
  }
  const rawList = raw.acknowledgments;
  if (!Array.isArray(rawList) || rawList.some((entry) => !isPlainRecord(entry))) {
    throw new ApiError('Invalid acknowledgments list from the library.', response.status);
  }
  const rawEntry = raw.work_record_entry;
  if (rawEntry !== null && rawEntry !== undefined && !isPlainRecord(rawEntry)) {
    throw new ApiError('Invalid work-record entry payload from the library.', response.status);
  }
  const acks: JsonObject[] = [];
  for (const entry of rawList) {
    if (isPlainRecord(entry)) acks.push(entry);
  }
  return {
    ok: raw.ok,
    message: raw.message,
    acknowledgment: isPlainRecord(rawAck) ? rawAck : null,
    acknowledgments: acks,
    work_record_entry: isPlainRecord(rawEntry) ? rawEntry : null,
  };
}

export async function apiDownload(
  path: string,
  fields: Fields,
  signal?: AbortSignal,
  shouldProceed?: () => boolean,
): Promise<Headers> {
  const response = await actionResponse(path, fields, signal);
  const blob = await response.blob();
  if (signal?.aborted || (shouldProceed && !shouldProceed())) {
    throw new DOMException('The download was aborted.', 'AbortError');
  }
  const url = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = url;
  link.download =
    response.headers.get('content-disposition')?.match(/filename="?([^";]+)"?/)?.[1] ||
    'citation.txt';
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
  return response.headers;
}

export function usePage(path?: string) {
  const location = useLocation();
  const navigationType = useNavigationType();
  const restored = useRef('');
  const address = path ?? location.pathname + location.search;
  const query = useQuery({
    queryKey: pageKey(address),
    queryFn: ({ signal }) => apiGet<UiPage>(address, signal),
  });
  useEffect(() => {
    if (!query.data) return;
    document.title = `${query.data.title} · The Reading Room`;
    if (restored.current === location.key) return;
    const frame = requestAnimationFrame(() => {
      restored.current = location.key;
      if (location.hash) {
        let anchor = location.hash.slice(1);
        try {
          anchor = decodeURIComponent(anchor);
        } catch {
          /* Malformed fragments remain harmless. */
        }
        const target = document.getElementById(anchor);
        if (target) {
          target.scrollIntoView();
          if (target instanceof HTMLElement) target.focus({ preventScroll: true });
        }
      } else if (navigationType === 'POP') {
        try {
          const position = JSON.parse(
            sessionStorage.getItem(`reading-room-position:${location.key}`) ?? 'null',
          ) as { y: number; focus: string } | null;
          if (position) {
            document.getElementById(position.focus)?.focus({ preventScroll: true });
            window.scrollTo(0, position.y);
          }
        } catch {
          /* A new navigation does not need a saved position. */
        }
      }
    });
    return () => cancelAnimationFrame(frame);
  }, [query.data, location.key, location.hash, navigationType]);
  return query;
}

export function formFields(form: HTMLFormElement, submitter?: HTMLElement | null): Fields {
  const data = new FormData(form, submitter);
  const fields: Fields = {};
  for (const key of new Set(data.keys())) {
    const values = data.getAll(key).filter((v): v is string => typeof v === 'string');
    fields[key] = values.length > 1 ? values : (values[0] ?? '');
  }
  return fields;
}

export interface ScriptureLocatorData {
  type: string | null;
  value: string | null;
  display: string;
  verified: boolean;
  status: string;
  origin: string;
  origin_label: string;
  rung: string;
  ladder_reason: string;
  evidence: string;
}

export interface ScriptureMatchData {
  id: string;
  work_id: string;
  section_id: string;
  section_title: string;
  block_id: string;
  passage_id: string | null;
  unit_id: string | null;
  source_kind: string;
  resolution_kind: 'explicit' | 'inferred';
  raw_text: string;
  normalized_ref: string;
  book_code: string;
  start_chapter: number;
  start_verse: number | null;
  end_chapter: number;
  end_verse: number | null;
  open_ended: boolean;
  text_type: string;
  text_type_label: string;
  text_type_status: string;
  inferred_from_ref: string | null;
  inferred_from_block_id: string | null;
  inferred_from_heading: string | null;
  spot_check_url: string;
  bookshare_reader_url: string | null;
  bookshare_reader_href: string | null;
  bookshare_reader_scope: string | null;
  bookshare_reader_label: string | null;
  locator: ScriptureLocatorData;
}

export interface ScriptureTextTypeGroupData {
  text_type: string;
  text_type_label: string;
  match_count: number;
  explicit_count: number;
  inferred_count: number;
  matches: ScriptureMatchData[];
}

export interface ScriptureBookMatchesData {
  work_id: string;
  title: string;
  author: string;
  edition: string | null;
  match_count: number;
  explicit_count: number;
  inferred_count: number;
  bookshare_reader_url: string | null;
  matches: ScriptureMatchData[];
  text_type_groups: ScriptureTextTypeGroupData[];
}

export interface ScripturePassageData {
  query: {
    raw_text: string;
    normalized_ref: string;
    versification: string;
    versification_note: string;
  };
  versification: string;
  versification_note: string;
  resolution_kinds: string[];
  resolution_kind_filter: string;
  text_type_filter: string | null;
  source_kind_filter: string | null;
  index_available: boolean;
  total_matches: number;
  explicit_matches: number;
  inferred_matches: number;
  total_books: number;
  truncated: boolean;
  books: ScriptureBookMatchesData[];
  warnings: string[];
}

export interface ScripturePassageQueryParams {
  ref: string;
  book?: string;
  work_id?: string;
  source_kind?: string;
  text_type?: string;
  resolution_kind?: string;
  limit?: number;
}

function isFiniteNumber(value: unknown): value is number {
  return typeof value === 'number' && Number.isFinite(value);
}

function optionalString(value: unknown): string | null | undefined {
  if (value === undefined || value === null) return null;
  return typeof value === 'string' ? value : undefined;
}

function optionalFiniteNumber(value: unknown): number | null | undefined {
  if (value === undefined || value === null) return null;
  return isFiniteNumber(value) ? value : undefined;
}

function parseScriptureLocator(value: unknown, status: number): ScriptureLocatorData {
  if (!isObjectRecord(value)) {
    throw new ApiError('The Scripture passage locator could not be read.', status);
  }
  const typeVal = optionalString(value.type);
  const valStr = optionalString(value.value);
  if (
    typeVal === undefined ||
    valStr === undefined ||
    typeof value.rung !== 'string' ||
    typeof value.display !== 'string' ||
    typeof value.verified !== 'boolean'
  ) {
    throw new ApiError('The Scripture passage locator could not be read.', status);
  }
  return {
    type: typeVal,
    value: valStr,
    display: value.display,
    verified: value.verified,
    status:
      typeof value.status === 'string' ? value.status : value.verified ? 'verified' : 'unverified',
    origin: typeof value.origin === 'string' ? value.origin : '',
    origin_label: typeof value.origin_label === 'string' ? value.origin_label : '',
    rung: value.rung,
    ladder_reason: typeof value.ladder_reason === 'string' ? value.ladder_reason : '',
    evidence: typeof value.evidence === 'string' ? value.evidence : '',
  };
}

function parseScriptureMatch(value: unknown, status: number): ScriptureMatchData {
  if (!isObjectRecord(value)) {
    throw new ApiError('A Scripture match entry could not be read.', status);
  }
  const passageId = optionalString(value.passage_id);
  const unitId = optionalString(value.unit_id);
  const startVerse = optionalFiniteNumber(value.start_verse);
  const endVerse = optionalFiniteNumber(value.end_verse);
  const infRef = optionalString(value.inferred_from_ref);
  const infBlock = optionalString(value.inferred_from_block_id);
  const infHeading = optionalString(value.inferred_from_heading);
  const bksUrl = optionalString(value.bookshare_reader_url);
  const bksHref = optionalString(value.bookshare_reader_href);
  const bksScope = optionalString(value.bookshare_reader_scope);
  const bksLabel = optionalString(value.bookshare_reader_label);
  const resKind = value.resolution_kind;
  if (
    typeof value.id !== 'string' ||
    typeof value.work_id !== 'string' ||
    typeof value.section_id !== 'string' ||
    typeof value.block_id !== 'string' ||
    typeof value.source_kind !== 'string' ||
    (resKind !== 'explicit' && resKind !== 'inferred') ||
    typeof value.raw_text !== 'string' ||
    typeof value.normalized_ref !== 'string' ||
    typeof value.book_code !== 'string' ||
    !isFiniteNumber(value.start_chapter) ||
    !isFiniteNumber(value.end_chapter) ||
    typeof value.open_ended !== 'boolean' ||
    typeof value.text_type !== 'string' ||
    typeof value.text_type_label !== 'string' ||
    passageId === undefined ||
    unitId === undefined ||
    startVerse === undefined ||
    endVerse === undefined ||
    infRef === undefined ||
    infBlock === undefined ||
    infHeading === undefined ||
    bksUrl === undefined ||
    bksHref === undefined ||
    bksScope === undefined ||
    bksLabel === undefined
  ) {
    throw new ApiError('A Scripture match entry could not be read.', status);
  }
  return {
    id: value.id,
    work_id: value.work_id,
    section_id: value.section_id,
    section_title: typeof value.section_title === 'string' ? value.section_title : '',
    block_id: value.block_id,
    passage_id: passageId,
    unit_id: unitId,
    source_kind: value.source_kind,
    resolution_kind: resKind,
    raw_text: value.raw_text,
    normalized_ref: value.normalized_ref,
    book_code: value.book_code,
    start_chapter: value.start_chapter,
    start_verse: startVerse,
    end_chapter: value.end_chapter,
    end_verse: endVerse,
    open_ended: value.open_ended,
    text_type: value.text_type,
    text_type_label: value.text_type_label,
    text_type_status:
      typeof value.text_type_status === 'string' ? value.text_type_status : 'unknown',
    inferred_from_ref: infRef,
    inferred_from_block_id: infBlock,
    inferred_from_heading: infHeading,
    spot_check_url: typeof value.spot_check_url === 'string' ? value.spot_check_url : '',
    bookshare_reader_url: bksUrl,
    bookshare_reader_href: bksHref,
    bookshare_reader_scope: bksScope,
    bookshare_reader_label: bksLabel,
    locator: parseScriptureLocator(value.locator, status),
  };
}

function parseScriptureTextTypeGroup(value: unknown, status: number): ScriptureTextTypeGroupData {
  if (!isObjectRecord(value) || !Array.isArray(value.matches)) {
    throw new ApiError('A Scripture text-type group could not be read.', status);
  }
  if (
    typeof value.text_type !== 'string' ||
    typeof value.text_type_label !== 'string' ||
    !isFiniteNumber(value.match_count) ||
    !isFiniteNumber(value.explicit_count) ||
    !isFiniteNumber(value.inferred_count)
  ) {
    throw new ApiError('A Scripture text-type group could not be read.', status);
  }
  return {
    text_type: value.text_type,
    text_type_label: value.text_type_label,
    match_count: value.match_count,
    explicit_count: value.explicit_count,
    inferred_count: value.inferred_count,
    matches: value.matches.map((item) => parseScriptureMatch(item, status)),
  };
}

function parseScriptureBookMatches(value: unknown, status: number): ScriptureBookMatchesData {
  if (
    !isObjectRecord(value) ||
    !Array.isArray(value.matches) ||
    !Array.isArray(value.text_type_groups)
  ) {
    throw new ApiError('A Scripture book result could not be read.', status);
  }
  const edition = optionalString(value.edition);
  const bksUrl = optionalString(value.bookshare_reader_url);
  if (
    typeof value.work_id !== 'string' ||
    typeof value.title !== 'string' ||
    typeof value.author !== 'string' ||
    edition === undefined ||
    bksUrl === undefined ||
    !isFiniteNumber(value.match_count) ||
    !isFiniteNumber(value.explicit_count) ||
    !isFiniteNumber(value.inferred_count)
  ) {
    throw new ApiError('A Scripture book result could not be read.', status);
  }
  return {
    work_id: value.work_id,
    title: value.title,
    author: value.author,
    edition,
    match_count: value.match_count,
    explicit_count: value.explicit_count,
    inferred_count: value.inferred_count,
    bookshare_reader_url: bksUrl,
    matches: value.matches.map((item) => parseScriptureMatch(item, status)),
    text_type_groups: value.text_type_groups.map((grp) => parseScriptureTextTypeGroup(grp, status)),
  };
}

export function parseScripturePassageResponse(value: unknown, status = 500): ScripturePassageData {
  if (!isObjectRecord(value) || !isObjectRecord(value.query) || !Array.isArray(value.books)) {
    throw new ApiError('The Scripture passage response could not be read.', status);
  }
  const resKinds = stringArray(value.resolution_kinds);
  const warnings = stringArray(value.warnings);
  const ttFilter = optionalString(value.text_type_filter);
  const skFilter = optionalString(value.source_kind_filter);
  if (
    typeof value.query.raw_text !== 'string' ||
    typeof value.query.normalized_ref !== 'string' ||
    typeof value.query.versification !== 'string' ||
    typeof value.query.versification_note !== 'string' ||
    typeof value.versification !== 'string' ||
    typeof value.versification_note !== 'string' ||
    typeof value.resolution_kind_filter !== 'string' ||
    typeof value.index_available !== 'boolean' ||
    !isFiniteNumber(value.total_matches) ||
    !isFiniteNumber(value.explicit_matches) ||
    !isFiniteNumber(value.inferred_matches) ||
    !isFiniteNumber(value.total_books) ||
    typeof value.truncated !== 'boolean' ||
    !resKinds ||
    !warnings ||
    ttFilter === undefined ||
    skFilter === undefined
  ) {
    throw new ApiError('The Scripture passage response could not be read.', status);
  }
  return {
    query: {
      raw_text: value.query.raw_text,
      normalized_ref: value.query.normalized_ref,
      versification: value.query.versification,
      versification_note: value.query.versification_note,
    },
    versification: value.versification,
    versification_note: value.versification_note,
    resolution_kinds: resKinds,
    resolution_kind_filter: value.resolution_kind_filter,
    text_type_filter: ttFilter,
    source_kind_filter: skFilter,
    index_available: value.index_available,
    total_matches: value.total_matches,
    explicit_matches: value.explicit_matches,
    inferred_matches: value.inferred_matches,
    total_books: value.total_books,
    truncated: value.truncated,
    books: value.books.map((book) => parseScriptureBookMatches(book, status)),
    warnings,
  };
}

export type AssistantBudgetMeterData = components['schemas']['AssistantBudgetMeter'];
export type AssistantBudgetRaiseRecordData = components['schemas']['AssistantBudgetRaiseRecord'];
export type AssistantBudgetRaiseResponseData =
  components['schemas']['AssistantBudgetRaiseResponse'];

function parseAssistantBudgetRaiseRecord(
  value: unknown,
  status: number,
): AssistantBudgetRaiseRecordData {
  if (!isObjectRecord(value)) {
    throw new ApiError('The assistant budget raise record could not be read.', status);
  }
  const requestId = optionalString(value.request_id);
  if (
    typeof value.raise_id !== 'string' ||
    typeof value.period !== 'string' ||
    typeof value.amount_usd !== 'string' ||
    typeof value.previous_limit_usd !== 'string' ||
    typeof value.new_limit_usd !== 'string' ||
    typeof value.reason !== 'string' ||
    typeof value.created_at !== 'string' ||
    requestId === undefined
  ) {
    throw new ApiError('The assistant budget raise record could not be read.', status);
  }
  return {
    raise_id: value.raise_id,
    period: value.period,
    amount_usd: value.amount_usd,
    previous_limit_usd: value.previous_limit_usd,
    new_limit_usd: value.new_limit_usd,
    reason: value.reason,
    created_at: value.created_at,
    request_id: requestId,
  };
}

export function parseAssistantBudgetMeter(value: unknown, status = 500): AssistantBudgetMeterData {
  if (!isObjectRecord(value)) {
    throw new ApiError('The AI assistant budget meter could not be read.', status);
  }
  const acceptedAt = optionalString(value.accepted_at);
  const approvalEvidence = optionalString(value.approval_evidence);
  const pausedReason = optionalString(value.paused_reason);
  const announcementText = optionalString(value.announcement_text);
  const announcementKey = optionalString(value.announcement_key);
  const carefulCostNote = optionalString(value.careful_cost_note);
  const unavailable = value.unavailable === undefined ? false : value.unavailable;
  const errorMessage = optionalString(value.error);
  const thresholdLevel = value.threshold_level;
  if (
    typeof value.accepted !== 'boolean' ||
    acceptedAt === undefined ||
    approvalEvidence === undefined ||
    typeof value.suggested_monthly_usd !== 'string' ||
    typeof value.base_monthly_usd !== 'string' ||
    typeof value.raised_this_month_usd !== 'string' ||
    typeof value.effective_limit_usd !== 'string' ||
    typeof value.spent_or_reserved_usd !== 'string' ||
    typeof value.remaining_usd !== 'string' ||
    typeof value.spent_display !== 'string' ||
    typeof value.limit_display !== 'string' ||
    typeof value.remaining_display !== 'string' ||
    !isFiniteNumber(value.percent_used) ||
    (thresholdLevel !== 'normal' &&
      thresholdLevel !== 'warning_80' &&
      thresholdLevel !== 'limit_100') ||
    typeof value.at_limit !== 'boolean' ||
    typeof value.can_spend !== 'boolean' ||
    pausedReason === undefined ||
    typeof value.summary_text !== 'string' ||
    announcementText === undefined ||
    announcementKey === undefined ||
    typeof value.period !== 'string' ||
    typeof value.timezone !== 'string' ||
    typeof value.timezone_inherited !== 'boolean' ||
    typeof value.resets_at !== 'string' ||
    !isFiniteNumber(value.requests) ||
    !isFiniteNumber(value.actual_tokens) ||
    !isFiniteNumber(value.uncertain_reservations) ||
    !isFiniteNumber(value.estimated_holds) ||
    !Array.isArray(value.raises) ||
    typeof value.suggested_raise_usd !== 'string' ||
    typeof value.can_raise !== 'boolean' ||
    !isFiniteNumber(value.tool_step_cap) ||
    carefulCostNote === undefined ||
    typeof unavailable !== 'boolean' ||
    errorMessage === undefined
  ) {
    throw new ApiError('The AI assistant budget meter could not be read.', status);
  }
  return {
    accepted: value.accepted,
    accepted_at: acceptedAt,
    approval_evidence: approvalEvidence,
    suggested_monthly_usd: value.suggested_monthly_usd,
    base_monthly_usd: value.base_monthly_usd,
    raised_this_month_usd: value.raised_this_month_usd,
    effective_limit_usd: value.effective_limit_usd,
    spent_or_reserved_usd: value.spent_or_reserved_usd,
    remaining_usd: value.remaining_usd,
    spent_display: value.spent_display,
    limit_display: value.limit_display,
    remaining_display: value.remaining_display,
    percent_used: value.percent_used,
    threshold_level: thresholdLevel,
    at_limit: value.at_limit,
    can_spend: value.can_spend,
    paused_reason: pausedReason,
    summary_text: value.summary_text,
    announcement_text: announcementText,
    announcement_key: announcementKey,
    period: value.period,
    timezone: value.timezone,
    timezone_inherited: value.timezone_inherited,
    resets_at: value.resets_at,
    requests: value.requests,
    actual_tokens: value.actual_tokens,
    uncertain_reservations: value.uncertain_reservations,
    estimated_holds: value.estimated_holds,
    raises: value.raises.map((item) => parseAssistantBudgetRaiseRecord(item, status)),
    suggested_raise_usd: value.suggested_raise_usd,
    can_raise: value.can_raise,
    tool_step_cap: value.tool_step_cap,
    careful_cost_note: carefulCostNote,
    unavailable,
    error: errorMessage,
  };
}

export function parseAssistantBudgetRaiseResponse(
  value: unknown,
  status = 500,
): AssistantBudgetRaiseResponseData {
  if (!isObjectRecord(value)) {
    throw new ApiError('The AI assistant budget raise response could not be read.', status);
  }
  if (typeof value.ok !== 'boolean' || typeof value.message !== 'string') {
    throw new ApiError('The AI assistant budget raise response could not be read.', status);
  }
  return {
    ok: value.ok,
    message: value.message,
    raise_record: parseAssistantBudgetRaiseRecord(value.raise_record, status),
    meter: parseAssistantBudgetMeter(value.meter, status),
  };
}

export async function apiGetAssistantMeter(
  signal?: AbortSignal,
): Promise<AssistantBudgetMeterData> {
  const response = await fetch('/api/assistant/meter', {
    signal,
    credentials: 'same-origin',
    headers: { Accept: 'application/json' },
  });
  if (!response.ok) return failure(response);
  const payload: unknown = await response.json().catch(() => null);
  if (signal?.aborted) throw new DOMException('The request was aborted.', 'AbortError');
  return parseAssistantBudgetMeter(payload, 500);
}

export async function apiRaiseAssistantBudget(
  fields: Fields = {},
  signal?: AbortSignal,
): Promise<AssistantBudgetRaiseResponseData> {
  const response = await actionResponse('/api/assistant/budget/raise', fields, signal);
  const payload: unknown = await response.json().catch(() => null);
  if (signal?.aborted) throw new DOMException('The request was aborted.', 'AbortError');
  return parseAssistantBudgetRaiseResponse(payload, 500);
}

export async function apiScripturePassage(
  params: ScripturePassageQueryParams,
  signal?: AbortSignal,
): Promise<ScripturePassageData> {
  const search = new URLSearchParams();
  search.set('ref', params.ref);
  if (params.book) search.set('book', params.book);
  if (params.work_id) search.set('work_id', params.work_id);
  if (params.source_kind) search.set('source_kind', params.source_kind);
  if (params.text_type) search.set('text_type', params.text_type);
  if (params.resolution_kind) search.set('resolution_kind', params.resolution_kind);
  if (params.limit !== undefined) search.set('limit', String(params.limit));
  const response = await fetch(`/api/scripture/passage?${search.toString()}`, {
    signal,
    credentials: 'same-origin',
    headers: { Accept: 'application/json' },
  });
  if (!response.ok) return failure(response);
  const payload: unknown = await response.json().catch(() => null);
  if (signal?.aborted) throw new DOMException('The request was aborted.', 'AbortError');
  return parseScripturePassageResponse(payload, 500);
}

export interface StudioDownloadCandidate {
  filename: string;
  draft_format: 'docx' | 'md';
  byte_size: number;
  size_limit_bytes: number;
  oversized: boolean;
  modified_at: string;
  mtime_ns: string;
}

export type StudioLatestDownloadStatus =
  'found' | 'empty' | 'permission_denied' | 'folder_missing' | 'unreadable';

export interface StudioLatestDownloadResult {
  status: StudioLatestDownloadStatus;
  message: string;
  explanation: string;
  candidate: StudioDownloadCandidate | null;
}

export interface StudioQuotationCheckResult {
  ok: boolean;
  message: string;
  report: JsonObject;
  footnote_report: JsonObject;
  acknowledgments: JsonObject[];
  acknowledgments_unavailable: boolean;
  acknowledgments_error: string;
  footnote_acknowledgments: JsonObject[];
  footnote_acknowledgments_unavailable: boolean;
  footnote_acknowledgments_error: string;
}

export interface StudioSnapshotResult {
  ok: boolean;
  message: string;
  snapshot_id: string;
  draft_format: 'docx' | 'md' | 'txt';
  filename: string;
  byte_size: number;
  content_sha256: string;
  captured_at: string;
  snapshot_date: string;
  body_paragraph_count: number;
  footnote_count: number;
  already_archived: boolean;
  replayed: boolean;
  refresh_failed: boolean;
  entry: JsonObject;
  draft_snapshots: JsonObject[];
}

function isStudioDownloadStatus(value: unknown): value is StudioLatestDownloadStatus {
  return (
    value === 'found' ||
    value === 'empty' ||
    value === 'permission_denied' ||
    value === 'folder_missing' ||
    value === 'unreadable'
  );
}

function isStudioDownloadFormat(value: unknown): value is 'docx' | 'md' {
  return value === 'docx' || value === 'md';
}

function isStudioDraftFormat(value: unknown): value is 'docx' | 'md' | 'txt' {
  return value === 'docx' || value === 'md' || value === 'txt';
}

function parsePlainRecordList(value: unknown): JsonObject[] | null {
  if (!Array.isArray(value)) return null;
  const result: JsonObject[] = [];
  for (const item of value) {
    if (!isPlainRecord(item)) return null;
    result.push(item);
  }
  return result;
}

export function parseStudioLatestDownloadResponse(
  raw: unknown,
  status: number,
): StudioLatestDownloadResult {
  if (!isPlainRecord(raw)) {
    throw new ApiError('Unexpected Downloads response from the library.', status);
  }
  if (
    !isStudioDownloadStatus(raw.status) ||
    typeof raw.message !== 'string' ||
    (raw.explanation !== undefined && typeof raw.explanation !== 'string')
  ) {
    throw new ApiError('Incomplete Downloads response from the library.', status);
  }
  let candidate: StudioDownloadCandidate | null = null;
  if (raw.candidate !== null && raw.candidate !== undefined) {
    if (!isPlainRecord(raw.candidate)) {
      throw new ApiError('Invalid Downloads candidate payload from the library.', status);
    }
    const c = raw.candidate;
    if (
      typeof c.filename !== 'string' ||
      !isStudioDownloadFormat(c.draft_format) ||
      !isFiniteNumber(c.byte_size) ||
      !isFiniteNumber(c.size_limit_bytes) ||
      typeof c.oversized !== 'boolean' ||
      typeof c.modified_at !== 'string' ||
      typeof c.mtime_ns !== 'string'
    ) {
      throw new ApiError('Invalid Downloads candidate payload from the library.', status);
    }
    candidate = {
      filename: c.filename,
      draft_format: c.draft_format,
      byte_size: c.byte_size,
      size_limit_bytes: c.size_limit_bytes,
      oversized: c.oversized,
      modified_at: c.modified_at,
      mtime_ns: c.mtime_ns,
    };
  }
  if (raw.status === 'found' && candidate === null) {
    throw new ApiError('Missing draft details in Downloads response.', status);
  }
  return {
    status: raw.status,
    message: raw.message,
    explanation: typeof raw.explanation === 'string' ? raw.explanation : '',
    candidate,
  };
}

export async function apiStudioLatestDownload(
  projectId: string,
  signal?: AbortSignal,
): Promise<StudioLatestDownloadResult> {
  const response = await fetch(
    `/api/projects/${encodeURIComponent(projectId)}/studio/latest-download`,
    {
      signal,
      credentials: 'same-origin',
      headers: { Accept: 'application/json' },
    },
  );
  if (!response.ok) return failure(response);
  const raw: unknown = await response.json().catch(() => null);
  if (signal?.aborted) {
    throw new DOMException('The request was aborted.', 'AbortError');
  }
  return parseStudioLatestDownloadResponse(raw, response.status);
}

export function parseStudioQuotationCheckResponse(
  raw: unknown,
  status: number,
): StudioQuotationCheckResult {
  if (!isPlainRecord(raw)) {
    throw new ApiError('Unexpected quotation-check response from the library.', status);
  }
  const acks = parsePlainRecordList(raw.acknowledgments);
  const fnAcks = parsePlainRecordList(raw.footnote_acknowledgments);
  if (
    typeof raw.ok !== 'boolean' ||
    typeof raw.message !== 'string' ||
    !isPlainRecord(raw.report) ||
    !isPlainRecord(raw.footnote_report) ||
    !acks ||
    typeof raw.acknowledgments_unavailable !== 'boolean' ||
    typeof raw.acknowledgments_error !== 'string' ||
    !fnAcks ||
    typeof raw.footnote_acknowledgments_unavailable !== 'boolean' ||
    typeof raw.footnote_acknowledgments_error !== 'string'
  ) {
    throw new ApiError('Incomplete quotation-check response from the library.', status);
  }
  return {
    ok: raw.ok,
    message: raw.message,
    report: raw.report,
    footnote_report: raw.footnote_report,
    acknowledgments: acks,
    acknowledgments_unavailable: raw.acknowledgments_unavailable,
    acknowledgments_error: raw.acknowledgments_error,
    footnote_acknowledgments: fnAcks,
    footnote_acknowledgments_unavailable: raw.footnote_acknowledgments_unavailable,
    footnote_acknowledgments_error: raw.footnote_acknowledgments_error,
  };
}

export async function apiStudioCheckQuotations(
  projectId: string,
  fields: Fields,
  signal?: AbortSignal,
): Promise<StudioQuotationCheckResult> {
  const response = await actionResponse(
    `/api/projects/${encodeURIComponent(projectId)}/studio/check-quotations`,
    fields,
    signal,
  );
  const raw: unknown = await response.json().catch(() => null);
  if (signal?.aborted) {
    throw new DOMException('The request was aborted.', 'AbortError');
  }
  return parseStudioQuotationCheckResponse(raw, response.status);
}

export function parseStudioSnapshotResponse(raw: unknown, status: number): StudioSnapshotResult {
  if (!isPlainRecord(raw)) {
    throw new ApiError('Unexpected draft snapshot response from the library.', status);
  }
  const snapshots = parsePlainRecordList(raw.draft_snapshots);
  if (
    typeof raw.ok !== 'boolean' ||
    typeof raw.message !== 'string' ||
    typeof raw.snapshot_id !== 'string' ||
    !isStudioDraftFormat(raw.draft_format) ||
    typeof raw.filename !== 'string' ||
    !isFiniteNumber(raw.byte_size) ||
    typeof raw.content_sha256 !== 'string' ||
    typeof raw.captured_at !== 'string' ||
    typeof raw.snapshot_date !== 'string' ||
    !isFiniteNumber(raw.body_paragraph_count) ||
    !isFiniteNumber(raw.footnote_count) ||
    typeof raw.already_archived !== 'boolean' ||
    typeof raw.replayed !== 'boolean' ||
    typeof raw.refresh_failed !== 'boolean' ||
    !isPlainRecord(raw.entry) ||
    !snapshots
  ) {
    throw new ApiError('Incomplete draft snapshot response from the library.', status);
  }
  return {
    ok: raw.ok,
    message: raw.message,
    snapshot_id: raw.snapshot_id,
    draft_format: raw.draft_format,
    filename: raw.filename,
    byte_size: raw.byte_size,
    content_sha256: raw.content_sha256,
    captured_at: raw.captured_at,
    snapshot_date: raw.snapshot_date,
    body_paragraph_count: raw.body_paragraph_count,
    footnote_count: raw.footnote_count,
    already_archived: raw.already_archived,
    replayed: raw.replayed,
    refresh_failed: raw.refresh_failed,
    entry: raw.entry,
    draft_snapshots: snapshots,
  };
}

export async function apiStudioSaveSnapshot(
  projectId: string,
  fields: Fields,
  signal?: AbortSignal,
): Promise<StudioSnapshotResult> {
  const response = await actionResponse(
    `/api/projects/${encodeURIComponent(projectId)}/studio/snapshot`,
    fields,
    signal,
  );
  const raw: unknown = await response.json().catch(() => null);
  if (signal?.aborted) {
    throw new DOMException('The request was aborted.', 'AbortError');
  }
  return parseStudioSnapshotResponse(raw, response.status);
}

export interface StudioProofreadResult {
  ok: boolean;
  message: string;
  pass_id: string;
  proofread_pass: JsonObject;
  withheld_quotation_count: number;
  dropped_quotation_edits_count: number;
  chunk_count: number;
  warnings: string[];
  token_usage: JsonObject;
  cost_usd: string;
  replayed: boolean;
  refresh_failed: boolean;
  draft_snapshots: JsonObject[];
  proofreading_passes: JsonObject[];
}

export interface StudioProofreadDecisionResult {
  ok: boolean;
  message: string;
  pass_id: string;
  proofread_pass: JsonObject;
  entry: JsonObject;
  replayed: boolean;
  refresh_failed: boolean;
  proofreading_passes: JsonObject[];
}

export interface StudioProofreadReconcileResult {
  ok: boolean;
  message: string;
  pass_id: string;
  reconciliation: JsonObject;
  proofread_pass: JsonObject;
  entry: JsonObject;
  replayed: boolean;
  refresh_failed: boolean;
  proofreading_passes: JsonObject[];
}

export interface StudioProofreadConfirmResult {
  ok: boolean;
  message: string;
  pass_id: string;
  confirmed_count: number;
  unresolved_count: number;
  proofread_pass: JsonObject;
  entry: JsonObject;
  replayed: boolean;
  refresh_failed: boolean;
  proofreading_passes: JsonObject[];
}

export function parseStudioProofreadResponse(raw: unknown, status: number): StudioProofreadResult {
  if (!isPlainRecord(raw)) {
    throw new ApiError('Unexpected proofreading pass response from the library.', status);
  }
  const warnings = stringArray(raw.warnings);
  const snapshots = parsePlainRecordList(raw.draft_snapshots);
  const passes = parsePlainRecordList(raw.proofreading_passes);
  if (
    typeof raw.ok !== 'boolean' ||
    typeof raw.message !== 'string' ||
    typeof raw.pass_id !== 'string' ||
    !isPlainRecord(raw.proofread_pass) ||
    !isFiniteNumber(raw.withheld_quotation_count) ||
    !isFiniteNumber(raw.dropped_quotation_edits_count) ||
    !isFiniteNumber(raw.chunk_count) ||
    !warnings ||
    !isPlainRecord(raw.token_usage) ||
    typeof raw.cost_usd !== 'string' ||
    typeof raw.replayed !== 'boolean' ||
    typeof raw.refresh_failed !== 'boolean' ||
    !snapshots ||
    !passes
  ) {
    throw new ApiError('Incomplete proofreading pass response from the library.', status);
  }
  return {
    ok: raw.ok,
    message: raw.message,
    pass_id: raw.pass_id,
    proofread_pass: raw.proofread_pass,
    withheld_quotation_count: raw.withheld_quotation_count,
    dropped_quotation_edits_count: raw.dropped_quotation_edits_count,
    chunk_count: raw.chunk_count,
    warnings,
    token_usage: raw.token_usage,
    cost_usd: raw.cost_usd,
    replayed: raw.replayed,
    refresh_failed: raw.refresh_failed,
    draft_snapshots: snapshots,
    proofreading_passes: passes,
  };
}

export async function apiStudioProofread(
  projectId: string,
  fields: Fields,
  signal?: AbortSignal,
): Promise<StudioProofreadResult> {
  const response = await actionResponse(
    `/api/projects/${encodeURIComponent(projectId)}/studio/proofread`,
    fields,
    signal,
  );
  const raw: unknown = await response.json().catch(() => null);
  if (signal?.aborted) {
    throw new DOMException('The request was aborted.', 'AbortError');
  }
  return parseStudioProofreadResponse(raw, response.status);
}

export function parseStudioProofreadDecisionResponse(
  raw: unknown,
  status: number,
): StudioProofreadDecisionResult {
  if (!isPlainRecord(raw)) {
    throw new ApiError('Unexpected proposal decision response from the library.', status);
  }
  const passes = parsePlainRecordList(raw.proofreading_passes);
  if (
    typeof raw.ok !== 'boolean' ||
    typeof raw.message !== 'string' ||
    typeof raw.pass_id !== 'string' ||
    !isPlainRecord(raw.proofread_pass) ||
    !isPlainRecord(raw.entry) ||
    typeof raw.replayed !== 'boolean' ||
    typeof raw.refresh_failed !== 'boolean' ||
    !passes
  ) {
    throw new ApiError('Incomplete proposal decision response from the library.', status);
  }
  return {
    ok: raw.ok,
    message: raw.message,
    pass_id: raw.pass_id,
    proofread_pass: raw.proofread_pass,
    entry: raw.entry,
    replayed: raw.replayed,
    refresh_failed: raw.refresh_failed,
    proofreading_passes: passes,
  };
}

export async function apiStudioProofreadDecision(
  projectId: string,
  fields: Fields,
  signal?: AbortSignal,
): Promise<StudioProofreadDecisionResult> {
  const response = await actionResponse(
    `/api/projects/${encodeURIComponent(projectId)}/studio/proofread/decision`,
    fields,
    signal,
  );
  const raw: unknown = await response.json().catch(() => null);
  if (signal?.aborted) {
    throw new DOMException('The request was aborted.', 'AbortError');
  }
  return parseStudioProofreadDecisionResponse(raw, response.status);
}

export function parseStudioProofreadReconcileResponse(
  raw: unknown,
  status: number,
): StudioProofreadReconcileResult {
  if (!isPlainRecord(raw)) {
    throw new ApiError('Unexpected draft reconciliation response from the library.', status);
  }
  const passes = parsePlainRecordList(raw.proofreading_passes);
  if (
    typeof raw.ok !== 'boolean' ||
    typeof raw.message !== 'string' ||
    typeof raw.pass_id !== 'string' ||
    !isPlainRecord(raw.reconciliation) ||
    !isPlainRecord(raw.proofread_pass) ||
    !isPlainRecord(raw.entry) ||
    (raw.replayed !== undefined && typeof raw.replayed !== 'boolean') ||
    typeof raw.refresh_failed !== 'boolean' ||
    !passes
  ) {
    throw new ApiError('Incomplete draft reconciliation response from the library.', status);
  }
  return {
    ok: raw.ok,
    message: raw.message,
    pass_id: raw.pass_id,
    reconciliation: raw.reconciliation,
    proofread_pass: raw.proofread_pass,
    entry: raw.entry,
    replayed: raw.replayed === true,
    refresh_failed: raw.refresh_failed,
    proofreading_passes: passes,
  };
}

export async function apiStudioReconcileProofread(
  projectId: string,
  fields: Fields,
  signal?: AbortSignal,
): Promise<StudioProofreadReconcileResult> {
  const response = await actionResponse(
    `/api/projects/${encodeURIComponent(projectId)}/studio/proofread/reconcile`,
    fields,
    signal,
  );
  const raw: unknown = await response.json().catch(() => null);
  if (signal?.aborted) {
    throw new DOMException('The request was aborted.', 'AbortError');
  }
  return parseStudioProofreadReconcileResponse(raw, response.status);
}

export function parseStudioProofreadConfirmResponse(
  raw: unknown,
  status: number,
): StudioProofreadConfirmResult {
  if (!isPlainRecord(raw)) {
    throw new ApiError('Unexpected editorial confirmation response from the library.', status);
  }
  const passes = parsePlainRecordList(raw.proofreading_passes);
  if (
    typeof raw.ok !== 'boolean' ||
    typeof raw.message !== 'string' ||
    typeof raw.pass_id !== 'string' ||
    !isFiniteNumber(raw.confirmed_count) ||
    !isFiniteNumber(raw.unresolved_count) ||
    !isPlainRecord(raw.proofread_pass) ||
    !isPlainRecord(raw.entry) ||
    (raw.replayed !== undefined && typeof raw.replayed !== 'boolean') ||
    typeof raw.refresh_failed !== 'boolean' ||
    !passes
  ) {
    throw new ApiError('Incomplete editorial confirmation response from the library.', status);
  }
  return {
    ok: raw.ok,
    message: raw.message,
    pass_id: raw.pass_id,
    confirmed_count: raw.confirmed_count,
    unresolved_count: raw.unresolved_count,
    proofread_pass: raw.proofread_pass,
    entry: raw.entry,
    replayed: raw.replayed === true,
    refresh_failed: raw.refresh_failed,
    proofreading_passes: passes,
  };
}

export async function apiStudioConfirmProofread(
  projectId: string,
  fields: Fields,
  signal?: AbortSignal,
): Promise<StudioProofreadConfirmResult> {
  const response = await actionResponse(
    `/api/projects/${encodeURIComponent(projectId)}/studio/proofread/confirm`,
    fields,
    signal,
  );
  const raw: unknown = await response.json().catch(() => null);
  if (signal?.aborted) {
    throw new DOMException('The request was aborted.', 'AbortError');
  }
  return parseStudioProofreadConfirmResponse(raw, response.status);
}
