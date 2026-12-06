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
): Promise<void> {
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
