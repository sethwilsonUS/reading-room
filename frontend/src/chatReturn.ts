export const CHAT_RETURN_STORAGE_KEY = 'reading-room-chat-return-v1';
const CHAT_POS_PREFIX = 'reading-room-chat-pos:';

const SAFE_PRIVATE_CHAT_PATH_RE = /^\/chat(?:\/[A-Za-z0-9_.:-]+)?$/;
const SAFE_PROJECT_CHAT_PATH_RE = /^\/projects\/[A-Za-z0-9_.:-]+\/chat(?:\/[A-Za-z0-9_.:-]+)?$/;
const SAFE_LOCAL_READER_PATH_RE =
  /^\/(?:(?:read|units|books|selections)\/|cite\/(?:(?:unit|selection)\/)?)(?:[A-Za-z0-9_.:-]|%[0-9A-Fa-f]{2})+(?:[?#][^\s]*)?$/;
const ENCODED_TRAVERSAL_RE = /%(?:2e|2f|5c)/i;

export interface ChatReturnSnapshot {
  chatPath: string;
  chatTitle: string;
  scrollY: number;
  focusId: string;
  turnId: string;
  branchSelections?: Record<string, string>;
  savedAt: number;
}

export interface ChatReturnLocationState {
  chatReturn?: ChatReturnSnapshot;
  restoreChatPosition?: ChatReturnSnapshot;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value && typeof value === 'object' && !Array.isArray(value));
}

export function isSafeChatReturnPath(path: unknown): path is string {
  if (typeof path !== 'string' || !path || path.includes('..') || path.startsWith('//')) {
    return false;
  }
  return SAFE_PRIVATE_CHAT_PATH_RE.test(path) || SAFE_PROJECT_CHAT_PATH_RE.test(path);
}

export function isSafeLocalReaderPath(path: unknown): path is string {
  if (typeof path !== 'string' || !path || path.includes('..') || path.startsWith('//')) {
    return false;
  }
  const pathOnly = path.split(/[?#]/, 1)[0] ?? '';
  if (ENCODED_TRAVERSAL_RE.test(pathOnly)) {
    return false;
  }
  return SAFE_LOCAL_READER_PATH_RE.test(path);
}

function sanitizeBranchSelections(raw: unknown): Record<string, string> | undefined {
  if (!isRecord(raw)) return undefined;
  const out: Record<string, string> = {};
  for (const [k, v] of Object.entries(raw)) {
    if (typeof k === 'string' && typeof v === 'string' && k && v) {
      out[k] = v;
    }
  }
  return Object.keys(out).length > 0 ? out : undefined;
}

export function parseChatReturnSnapshot(raw: unknown): ChatReturnSnapshot | null {
  if (!isRecord(raw)) return null;
  if (!isSafeChatReturnPath(raw.chatPath)) return null;
  const chatTitle =
    typeof raw.chatTitle === 'string' && raw.chatTitle.trim() ? raw.chatTitle.trim() : 'Chat';
  const scrollY =
    typeof raw.scrollY === 'number' && Number.isFinite(raw.scrollY) && raw.scrollY >= 0
      ? raw.scrollY
      : 0;
  const focusId = typeof raw.focusId === 'string' ? raw.focusId : '';
  const turnId = typeof raw.turnId === 'string' ? raw.turnId : '';
  const savedAt =
    typeof raw.savedAt === 'number' && Number.isFinite(raw.savedAt) ? raw.savedAt : Date.now();
  const branchSelections = sanitizeBranchSelections(raw.branchSelections);
  return {
    chatPath: raw.chatPath,
    chatTitle,
    scrollY,
    focusId,
    turnId,
    ...(branchSelections ? { branchSelections } : {}),
    savedAt,
  };
}

export function saveChatReturnPosition(
  input: Omit<ChatReturnSnapshot, 'savedAt'>,
): ChatReturnSnapshot | null {
  if (!isSafeChatReturnPath(input.chatPath)) return null;
  const snapshot: ChatReturnSnapshot = {
    chatPath: input.chatPath,
    chatTitle: input.chatTitle.trim() || 'Chat',
    scrollY: Number.isFinite(input.scrollY) && input.scrollY >= 0 ? input.scrollY : 0,
    focusId: input.focusId,
    turnId: input.turnId,
    ...(input.branchSelections && Object.keys(input.branchSelections).length > 0
      ? { branchSelections: { ...input.branchSelections } }
      : {}),
    savedAt: Date.now(),
  };
  try {
    const encoded = JSON.stringify(snapshot);
    window.sessionStorage.setItem(CHAT_RETURN_STORAGE_KEY, encoded);
    window.sessionStorage.setItem(`${CHAT_POS_PREFIX}${snapshot.chatPath}`, encoded);
  } catch {
    /* Position restoration still works via Router location state when storage is unavailable. */
  }
  return snapshot;
}

function readStoredSnapshotForPath(chatPath: string): ChatReturnSnapshot | null {
  try {
    const raw = window.sessionStorage.getItem(`${CHAT_POS_PREFIX}${chatPath}`);
    if (!raw) return null;
    const parsed: unknown = JSON.parse(raw);
    const snap = parseChatReturnSnapshot(parsed);
    if (snap && snap.chatPath === chatPath) return snap;
  } catch {
    /* Ignore storage unavailability. */
  }
  return null;
}

export function readChatReturnFromLocationState(locationState: unknown): ChatReturnSnapshot | null {
  if (!isRecord(locationState)) return null;
  const fromState = parseChatReturnSnapshot(locationState.chatReturn);
  if (!fromState) return null;
  const fromStorage = readStoredSnapshotForPath(fromState.chatPath);
  if (fromStorage && fromStorage.savedAt >= fromState.savedAt) {
    return fromStorage;
  }
  return fromState;
}

export function readRestoreSnapshotFromLocationState(
  locationState: unknown,
): ChatReturnSnapshot | null {
  if (!isRecord(locationState)) return null;
  return parseChatReturnSnapshot(locationState.restoreChatPosition);
}

export function consumeChatPositionForPath(
  chatPath: string,
  locationState: unknown,
  navigationType: string,
): ChatReturnSnapshot | null {
  if (!isSafeChatReturnPath(chatPath)) return null;
  const fromState = readRestoreSnapshotFromLocationState(locationState);
  const fromStorage = readStoredSnapshotForPath(chatPath);
  if (fromState && fromState.chatPath === chatPath) {
    clearSavedChatPosition(chatPath);
    if (fromStorage && fromStorage.savedAt >= fromState.savedAt) {
      return fromStorage;
    }
    return fromState;
  }
  if (navigationType !== 'POP') return null;
  if (!fromStorage) return null;
  clearSavedChatPosition(chatPath);
  return fromStorage;
}

export function clearSavedChatPosition(chatPath?: string): void {
  try {
    if (chatPath) {
      window.sessionStorage.removeItem(`${CHAT_POS_PREFIX}${chatPath}`);
    }
    window.sessionStorage.removeItem(CHAT_RETURN_STORAGE_KEY);
  } catch {
    /* Ignore storage unavailability. */
  }
}
