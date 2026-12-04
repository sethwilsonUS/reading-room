import type { JsonObject, JsonValue } from './api';
export const object = (value: unknown): JsonObject =>
  value !== null && typeof value === 'object' && !Array.isArray(value) ? (value as JsonObject) : {};
export const list = (value: unknown): JsonValue[] =>
  Array.isArray(value) ? (value as JsonValue[]) : [];
export const records = (value: unknown): JsonObject[] => list(value).map(object);
export const text = (value: unknown, fallback = ''): string =>
  typeof value === 'string' ? value : typeof value === 'number' ? String(value) : fallback;
export const number = (value: unknown, fallback = 0): number => {
  const candidate =
    typeof value === 'number'
      ? value
      : typeof value === 'string' && /^-?(?:\d+(?:\.\d*)?|\.\d+)$/.test(value)
        ? Number(value)
        : NaN;
  return Number.isFinite(candidate) ? candidate : fallback;
};
export const humanize = (value: string): string => {
  const s = value.replaceAll('_', ' ');
  return s.charAt(0).toUpperCase() + s.slice(1);
};
export const strings = (value: unknown): string[] =>
  list(value)
    .map((v) => text(v))
    .filter(Boolean);
export function safeHref(value: unknown, fallback = '#'): string {
  const url = text(value);
  if ((url.startsWith('/') && !url.startsWith('//')) || url.startsWith('#')) return url;
  try {
    const parsed = new URL(url);
    if (parsed.protocol === 'https:' || parsed.protocol === 'http:') return url;
  } catch {
    /* Unsupported source link. */
  }
  return fallback;
}

let fallbackRequestCounter = 0;

export function newRequestId(prefix = 'req'): string {
  const safePrefix = prefix.replace(/[^A-Za-z0-9_.-]/g, '').slice(0, 24) || 'req';
  const cryptoObj = globalThis.crypto;
  if (cryptoObj && typeof cryptoObj.randomUUID === 'function') {
    return `${safePrefix}_${cryptoObj.randomUUID()}`;
  }
  fallbackRequestCounter += 1;
  const randomPart = Math.random().toString(36).slice(2, 10);
  return `${safePrefix}_${Date.now().toString(36)}_${fallbackRequestCounter}_${randomPart}`;
}

export function fieldsSignature(fields: Record<string, unknown>): string {
  const ordered: Record<string, unknown> = {};
  for (const key of Object.keys(fields).sort()) {
    if (key === 'request_id') continue;
    ordered[key] = fields[key];
  }
  return JSON.stringify(ordered);
}
