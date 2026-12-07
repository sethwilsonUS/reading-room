import { useCallback, useSyncExternalStore } from 'react';

export const CHAT_PREFERENCES_STORAGE_KEY = 'reading-room-chat-preferences';

export type ChatLayoutMode = 'full-page' | 'side-by-side';
export type ChatReplyDeliveryMode = 'all-at-once' | 'stream';

export interface ChatPreferences {
  layout: ChatLayoutMode;
  replyDelivery: ChatReplyDeliveryMode;
}

export interface ChatPreferencesState {
  preferences: ChatPreferences;
  saved: boolean;
  revision: number;
}

export const DEFAULT_CHAT_PREFERENCES: Readonly<ChatPreferences> = Object.freeze({
  layout: 'full-page',
  replyDelivery: 'all-at-once',
});

export function parseChatLayout(value: unknown): ChatLayoutMode {
  return value === 'side-by-side' ? 'side-by-side' : 'full-page';
}

export function parseChatReplyDelivery(value: unknown): ChatReplyDeliveryMode {
  return value === 'stream' ? 'stream' : 'all-at-once';
}

export function parseChatPreferences(raw: unknown): ChatPreferences {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
    return { ...DEFAULT_CHAT_PREFERENCES };
  }
  const source: Record<string, unknown> = Object.fromEntries(Object.entries(raw));
  return {
    layout: parseChatLayout(source.layout),
    replyDelivery: parseChatReplyDelivery(source.replyDelivery),
  };
}

let nextRevision = 1;

function readFromStorage(): { preferences: ChatPreferences; saved: boolean } {
  if (typeof window === 'undefined') {
    return { preferences: { ...DEFAULT_CHAT_PREFERENCES }, saved: true };
  }
  try {
    const raw = window.localStorage.getItem(CHAT_PREFERENCES_STORAGE_KEY);
    if (!raw) return { preferences: { ...DEFAULT_CHAT_PREFERENCES }, saved: true };
    try {
      return { preferences: parseChatPreferences(JSON.parse(raw)), saved: true };
    } catch {
      return { preferences: { ...DEFAULT_CHAT_PREFERENCES }, saved: true };
    }
  } catch {
    return { preferences: { ...DEFAULT_CHAT_PREFERENCES }, saved: false };
  }
}

let currentState: ChatPreferencesState = {
  ...readFromStorage(),
  revision: nextRevision,
};

const listeners = new Set<() => void>();
let listenerAttached = false;

function emit(): void {
  for (const listener of listeners) listener();
}

function onStorage(event: StorageEvent): void {
  if (event.key !== null && event.key !== CHAT_PREFERENCES_STORAGE_KEY) return;
  const fresh = readFromStorage();
  if (
    fresh.preferences.layout === currentState.preferences.layout &&
    fresh.preferences.replyDelivery === currentState.preferences.replyDelivery &&
    fresh.saved === currentState.saved
  ) {
    return;
  }
  nextRevision += 1;
  currentState = { ...fresh, revision: nextRevision };
  emit();
}

function subscribe(listener: () => void): () => void {
  if (!listenerAttached && typeof window !== 'undefined') {
    window.addEventListener('storage', onStorage);
    listenerAttached = true;
  }
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

function getSnapshot(): ChatPreferencesState {
  return currentState;
}

export function syncChatPreferencesFromStorage(): ChatPreferencesState {
  nextRevision += 1;
  currentState = { ...readFromStorage(), revision: nextRevision };
  emit();
  return currentState;
}

export function updateChatPreferences(patch: Partial<ChatPreferences>): ChatPreferencesState {
  const nextPrefs = parseChatPreferences({
    ...currentState.preferences,
    ...patch,
  });
  let saved = true;
  if (typeof window !== 'undefined') {
    try {
      window.localStorage.setItem(CHAT_PREFERENCES_STORAGE_KEY, JSON.stringify(nextPrefs));
    } catch {
      saved = false;
    }
  }
  nextRevision += 1;
  currentState = { preferences: nextPrefs, saved, revision: nextRevision };
  emit();
  return currentState;
}

export function useChatPreferences() {
  const state = useSyncExternalStore(subscribe, getSnapshot, getSnapshot);
  const setLayout = useCallback((layout: ChatLayoutMode) => updateChatPreferences({ layout }), []);
  const setReplyDelivery = useCallback(
    (replyDelivery: ChatReplyDeliveryMode) => updateChatPreferences({ replyDelivery }),
    [],
  );
  return {
    layout: state.preferences.layout,
    replyDelivery: state.preferences.replyDelivery,
    saved: state.saved,
    revision: state.revision,
    setLayout,
    setReplyDelivery,
  };
}
