import { useCallback, useSyncExternalStore } from 'react';

export const APPEARANCE_STORAGE_KEY = 'reading-room-appearance';
export const READING_DISPLAY_STORAGE_KEY = 'reading-room-reading-display';

export const THEME_OPTIONS = [
  { value: 'system', label: 'System' },
  { value: 'paper', label: 'Paper' },
  { value: 'dark', label: 'Dark' },
  { value: 'high-contrast', label: 'High contrast' },
] as const;

export type ThemeChoice = (typeof THEME_OPTIONS)[number]['value'];

export const SCALE_OPTIONS = [
  { value: '90', label: '90%' },
  { value: '100', label: '100% (Default)' },
  { value: '115', label: '115%' },
  { value: '130', label: '130%' },
  { value: '150', label: '150%' },
  { value: '175', label: '175%' },
  { value: '200', label: '200%' },
  { value: '235', label: '235%' },
  { value: '270', label: '270%' },
] as const;

export type ReaderScale = (typeof SCALE_OPTIONS)[number]['value'];

export const LINE_HEIGHT_OPTIONS = [
  { value: 'compact', label: 'Compact (1.5)' },
  { value: 'comfortable', label: 'Comfortable (1.85)' },
  { value: 'relaxed', label: 'Relaxed (2.05)' },
  { value: 'spacious', label: 'Spacious (2.3)' },
] as const;

export type ReaderLineHeight = (typeof LINE_HEIGHT_OPTIONS)[number]['value'];

export const MEASURE_OPTIONS = [
  { value: 'narrow', label: 'Narrow (~45 characters)' },
  { value: 'medium', label: 'Standard (~62 characters)' },
  { value: 'wide', label: 'Wide (~76 characters)' },
  { value: 'full', label: 'Full width' },
] as const;

export type ReaderMeasure = (typeof MEASURE_OPTIONS)[number]['value'];

export const FONT_OPTIONS = [
  { value: 'serif', label: 'Book serif' },
  { value: 'sans', label: 'Clean sans' },
  { value: 'atkinson', label: 'Atkinson Hyperlegible' },
] as const;

export type ReaderFont = (typeof FONT_OPTIONS)[number]['value'];

export interface ReadingDisplayPreferences {
  scale: ReaderScale;
  lineHeight: ReaderLineHeight;
  measure: ReaderMeasure;
  font: ReaderFont;
}

export interface ReaderPreferencesState {
  theme: ThemeChoice;
  display: ReadingDisplayPreferences;
  themeSaved: boolean;
  displaySaved: boolean;
  storageAvailable: boolean;
  revision: number;
}

export const DEFAULT_DISPLAY_PREFERENCES: Readonly<ReadingDisplayPreferences> = Object.freeze({
  scale: '100',
  lineHeight: 'comfortable',
  measure: 'medium',
  font: 'serif',
});

export function parseThemeChoice(value: unknown): ThemeChoice {
  if (value === 'light' || value === 'paper') return 'paper';
  if (value === 'dark') return 'dark';
  if (value === 'high-contrast') return 'high-contrast';
  return 'system';
}

export function parseScale(value: unknown): ReaderScale {
  if (typeof value !== 'string') return DEFAULT_DISPLAY_PREFERENCES.scale;
  for (const option of SCALE_OPTIONS) {
    if (option.value === value) return option.value;
  }
  return DEFAULT_DISPLAY_PREFERENCES.scale;
}

export function parseLineHeight(value: unknown): ReaderLineHeight {
  if (typeof value !== 'string') return DEFAULT_DISPLAY_PREFERENCES.lineHeight;
  for (const option of LINE_HEIGHT_OPTIONS) {
    if (option.value === value) return option.value;
  }
  return DEFAULT_DISPLAY_PREFERENCES.lineHeight;
}

export function parseMeasure(value: unknown): ReaderMeasure {
  if (typeof value !== 'string') return DEFAULT_DISPLAY_PREFERENCES.measure;
  for (const option of MEASURE_OPTIONS) {
    if (option.value === value) return option.value;
  }
  return DEFAULT_DISPLAY_PREFERENCES.measure;
}

export function parseFont(value: unknown): ReaderFont {
  if (typeof value !== 'string') return DEFAULT_DISPLAY_PREFERENCES.font;
  for (const option of FONT_OPTIONS) {
    if (option.value === value) return option.value;
  }
  return DEFAULT_DISPLAY_PREFERENCES.font;
}

export function parseReadingDisplayPreferences(raw: unknown): ReadingDisplayPreferences {
  if (raw === null || typeof raw !== 'object' || Array.isArray(raw)) {
    return { ...DEFAULT_DISPLAY_PREFERENCES };
  }
  const source: Record<string, unknown> = Object.fromEntries(Object.entries(raw));
  return {
    scale: parseScale(source.scale),
    lineHeight: parseLineHeight(source.lineHeight),
    measure: parseMeasure(source.measure),
    font: parseFont(source.font),
  };
}

export function isDefaultDisplayPreferences(display: ReadingDisplayPreferences): boolean {
  return (
    display.scale === DEFAULT_DISPLAY_PREFERENCES.scale &&
    display.lineHeight === DEFAULT_DISPLAY_PREFERENCES.lineHeight &&
    display.measure === DEFAULT_DISPLAY_PREFERENCES.measure &&
    display.font === DEFAULT_DISPLAY_PREFERENCES.font
  );
}

export function themeLabel(theme: ThemeChoice): string {
  for (const option of THEME_OPTIONS) {
    if (option.value === theme) return option.label;
  }
  return 'System';
}

export function fontLabel(font: ReaderFont): string {
  for (const option of FONT_OPTIONS) {
    if (option.value === font) return option.label;
  }
  return 'Book serif';
}

export function lineHeightLabel(lineHeight: ReaderLineHeight): string {
  for (const option of LINE_HEIGHT_OPTIONS) {
    if (option.value === lineHeight) return option.label;
  }
  return 'Comfortable (1.85)';
}

export function measureLabel(measure: ReaderMeasure): string {
  for (const option of MEASURE_OPTIONS) {
    if (option.value === measure) return option.label;
  }
  return 'Standard (~62 characters)';
}

function readStoredThemeWithStatus(): { theme: ThemeChoice; saved: boolean } {
  try {
    return {
      theme: parseThemeChoice(window.localStorage.getItem(APPEARANCE_STORAGE_KEY)),
      saved: true,
    };
  } catch {
    return {
      theme: parseThemeChoice(document.documentElement.dataset.theme),
      saved: false,
    };
  }
}

function readStoredDisplayWithStatus(): { display: ReadingDisplayPreferences; saved: boolean } {
  try {
    const raw = window.localStorage.getItem(READING_DISPLAY_STORAGE_KEY);
    if (!raw) return { display: { ...DEFAULT_DISPLAY_PREFERENCES }, saved: true };
    try {
      return { display: parseReadingDisplayPreferences(JSON.parse(raw)), saved: true };
    } catch {
      return { display: { ...DEFAULT_DISPLAY_PREFERENCES }, saved: true };
    }
  } catch {
    return {
      display: {
        scale: parseScale(document.documentElement.dataset.readerScale),
        lineHeight: parseLineHeight(document.documentElement.dataset.readerLineHeight),
        measure: parseMeasure(document.documentElement.dataset.readerMeasure),
        font: parseFont(document.documentElement.dataset.readerFont),
      },
      saved: false,
    };
  }
}

export function applyPreferencesToDocument(state: ReaderPreferencesState): void {
  const root = document.documentElement;
  if (state.theme === 'system') delete root.dataset.theme;
  else root.dataset.theme = state.theme;
  root.dataset.readerScale = state.display.scale;
  root.dataset.readerLineHeight = state.display.lineHeight;
  root.dataset.readerMeasure = state.display.measure;
  root.dataset.readerFont = state.display.font;
}

let nextRevision = 1;

function readStateFromStorage(): ReaderPreferencesState {
  const { theme, saved: themeSaved } = readStoredThemeWithStatus();
  const { display, saved: displaySaved } = readStoredDisplayWithStatus();
  return {
    theme,
    display,
    themeSaved,
    displaySaved,
    storageAvailable: themeSaved && displaySaved,
    revision: nextRevision,
  };
}

function sameState(a: ReaderPreferencesState, b: ReaderPreferencesState): boolean {
  return (
    a.theme === b.theme &&
    a.display.scale === b.display.scale &&
    a.display.lineHeight === b.display.lineHeight &&
    a.display.measure === b.display.measure &&
    a.display.font === b.display.font &&
    a.themeSaved === b.themeSaved &&
    a.displaySaved === b.displaySaved
  );
}

let currentState: ReaderPreferencesState = readStateFromStorage();
const listeners = new Set<() => void>();
let storageListenerAttached = false;

function emit(): void {
  for (const listener of listeners) listener();
}

function commitState(
  next: { theme: ThemeChoice; display: ReadingDisplayPreferences },
  persist: { theme?: boolean; display?: boolean },
): void {
  let themeSaved = currentState.themeSaved;
  let displaySaved = currentState.displaySaved;
  if (persist.theme) {
    try {
      window.localStorage.setItem(APPEARANCE_STORAGE_KEY, next.theme);
      themeSaved = true;
    } catch {
      themeSaved = false;
    }
  }
  if (persist.display) {
    try {
      window.localStorage.setItem(READING_DISPLAY_STORAGE_KEY, JSON.stringify(next.display));
      displaySaved = true;
    } catch {
      displaySaved = false;
    }
  }
  nextRevision += 1;
  currentState = {
    ...next,
    themeSaved,
    displaySaved,
    storageAvailable: themeSaved && displaySaved,
    revision: nextRevision,
  };
  applyPreferencesToDocument(currentState);
  emit();
}

function onStorageEvent(event: StorageEvent): void {
  if (
    event.key !== null &&
    event.key !== APPEARANCE_STORAGE_KEY &&
    event.key !== READING_DISPLAY_STORAGE_KEY
  ) {
    return;
  }
  let candidate: ReaderPreferencesState;
  if (event.key === APPEARANCE_STORAGE_KEY) {
    const { theme, saved: themeSaved } = readStoredThemeWithStatus();
    candidate = {
      theme,
      display: currentState.display,
      themeSaved,
      displaySaved: currentState.displaySaved,
      storageAvailable: themeSaved && currentState.displaySaved,
      revision: currentState.revision,
    };
  } else if (event.key === READING_DISPLAY_STORAGE_KEY) {
    const { display, saved: displaySaved } = readStoredDisplayWithStatus();
    candidate = {
      theme: currentState.theme,
      display,
      themeSaved: currentState.themeSaved,
      displaySaved,
      storageAvailable: currentState.themeSaved && displaySaved,
      revision: currentState.revision,
    };
  } else {
    candidate = readStateFromStorage();
  }
  if (!sameState(currentState, candidate)) {
    nextRevision += 1;
    currentState = { ...candidate, revision: nextRevision };
    applyPreferencesToDocument(currentState);
    emit();
  }
}

function ensureStorageListener(): void {
  if (storageListenerAttached || typeof window === 'undefined') return;
  window.addEventListener('storage', onStorageEvent);
  storageListenerAttached = true;
}

function subscribe(listener: () => void): () => void {
  ensureStorageListener();
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

function getSnapshot(): ReaderPreferencesState {
  return currentState;
}

export function getPreferencesState(): ReaderPreferencesState {
  return currentState;
}

export function getPreferencesRevision(): number {
  return currentState.revision;
}

export function syncPreferencesFromStorage(): ReaderPreferencesState {
  ensureStorageListener();
  nextRevision += 1;
  const next = { ...readStateFromStorage(), revision: nextRevision };
  currentState = next;
  applyPreferencesToDocument(next);
  emit();
  return next;
}

export function setThemePreference(value: string): ThemeChoice {
  const theme = parseThemeChoice(value);
  commitState({ theme, display: currentState.display }, { theme: true });
  return theme;
}

export function updateDisplayPreference<K extends keyof ReadingDisplayPreferences>(
  key: K,
  value: string,
): ReadingDisplayPreferences {
  const merged = parseReadingDisplayPreferences({
    ...currentState.display,
    [key]: value,
  });
  commitState({ theme: currentState.theme, display: merged }, { display: true });
  return merged;
}

export function stepReaderScale(direction: -1 | 1): ReaderScale {
  const index = SCALE_OPTIONS.findIndex((option) => option.value === currentState.display.scale);
  const currentIndex = index >= 0 ? index : 1;
  const nextIndex = Math.max(0, Math.min(SCALE_OPTIONS.length - 1, currentIndex + direction));
  const nextScale = SCALE_OPTIONS[nextIndex].value;
  updateDisplayPreference('scale', nextScale);
  return nextScale;
}

export function resetDisplayPreferences(): ReadingDisplayPreferences {
  const defaults = { ...DEFAULT_DISPLAY_PREFERENCES };
  commitState({ theme: currentState.theme, display: defaults }, { display: true });
  return defaults;
}

export function useReadingPreferences() {
  const state = useSyncExternalStore(subscribe, getSnapshot, getSnapshot);
  const setTheme = useCallback((value: string) => setThemePreference(value), []);
  const setScale = useCallback((value: string) => updateDisplayPreference('scale', value), []);
  const stepScale = useCallback((direction: -1 | 1) => stepReaderScale(direction), []);
  const setLineHeight = useCallback(
    (value: string) => updateDisplayPreference('lineHeight', value),
    [],
  );
  const setMeasure = useCallback((value: string) => updateDisplayPreference('measure', value), []);
  const setFont = useCallback((value: string) => updateDisplayPreference('font', value), []);
  const resetDisplay = useCallback(() => resetDisplayPreferences(), []);

  return {
    theme: state.theme,
    display: state.display,
    themeSaved: state.themeSaved,
    displaySaved: state.displaySaved,
    storageAvailable: state.storageAvailable,
    revision: state.revision,
    isDefaultDisplay: isDefaultDisplayPreferences(state.display),
    setTheme,
    setScale,
    stepScale,
    setLineHeight,
    setMeasure,
    setFont,
    resetDisplay,
  };
}
