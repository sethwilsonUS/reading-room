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

const BOOKSHARE_ID_RE = /^[1-9][0-9]{0,19}$/;
const DRIVE_PREFIX_RE = /^[A-Za-z]:/;

function hasUnsafeControlChars(value: string): boolean {
  for (let i = 0; i < value.length; i += 1) {
    const code = value.charCodeAt(i);
    if (code < 32 || code === 127) return true;
  }
  return false;
}

function decodeValidPercentSequences(value: string): string {
  // Match Python urllib.parse.unquote(..., errors='strict'): decode contiguous
  // valid %XX UTF-8 runs while leaving literal non-hex '%' (e.g. chapter%notes.xhtml) intact.
  return value.replace(/(?:%[0-9A-Fa-f]{2})+/g, (seq) => decodeURIComponent(seq));
}

function isSafeRelativeEpubHref(rawHref: string): boolean {
  if (!rawHref || rawHref.length > 2048 || hasUnsafeControlChars(rawHref)) return false;
  if (rawHref !== rawHref.trim() || rawHref.startsWith('/') || rawHref.includes('\\')) return false;
  if (DRIVE_PREFIX_RE.test(rawHref)) return false;
  const hashIndex = rawHref.indexOf('#');
  const pathPart = hashIndex >= 0 ? rawHref.slice(0, hashIndex) : rawHref;
  const fragPart = hashIndex >= 0 ? rawHref.slice(hashIndex + 1) : null;
  if (!pathPart || /[?#&=<>"'`;]/.test(pathPart)) return false;
  if (fragPart !== null) {
    if (
      !fragPart ||
      fragPart.length > 512 ||
      /\s/.test(fragPart) ||
      /[#?&=/\\<>"'`%]/.test(fragPart)
    ) {
      return false;
    }
  }
  let decoded = pathPart;
  for (let pass = 0; pass < 2; pass += 1) {
    try {
      const next = decodeValidPercentSequences(decoded);
      if (hasUnsafeControlChars(next) || next.startsWith('/') || next.includes('\\')) return false;
      if (DRIVE_PREFIX_RE.test(next) || /^[A-Za-z][A-Za-z0-9+.-]*:/.test(next)) return false;
      if (/[?#&=<>"'`;]/.test(next)) return false;
      if (next.split('/').some((seg) => seg === '' || seg === '.' || seg === '..')) return false;
      if (next === decoded) break;
      decoded = next;
    } catch {
      return false;
    }
  }
  if (/^[A-Za-z][A-Za-z0-9+.-]*:/.test(pathPart)) return false;
  return !pathPart.split('/').some((seg) => seg === '' || seg === '.' || seg === '..');
}

export function safeBookshareReaderHref(value: unknown): string | null {
  if (typeof value !== 'string' || !value || value.length > 4096 || hasUnsafeControlChars(value)) {
    return null;
  }
  try {
    const parsed = new URL(value);
    if (
      parsed.protocol !== 'https:' ||
      parsed.hostname !== 'read.bookshare.org' ||
      parsed.port !== '' ||
      parsed.username !== '' ||
      parsed.password !== '' ||
      parsed.pathname !== '/' ||
      parsed.hash !== ''
    ) {
      return null;
    }
    const keys = Array.from(parsed.searchParams.keys());
    if (keys.some((k) => k !== 'bookshareId' && k !== 'href')) return null;
    const bookshareIds = parsed.searchParams.getAll('bookshareId');
    if (bookshareIds.length !== 1 || !BOOKSHARE_ID_RE.test(bookshareIds[0] ?? '')) return null;
    const hrefs = parsed.searchParams.getAll('href');
    if (hrefs.length > 1) return null;
    if (hrefs.length === 1 && !isSafeRelativeEpubHref(hrefs[0] ?? '')) return null;
    return parsed.toString();
  } catch {
    return null;
  }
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
