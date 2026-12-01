import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  APPEARANCE_STORAGE_KEY,
  DEFAULT_DISPLAY_PREFERENCES,
  READING_DISPLAY_STORAGE_KEY,
  getPreferencesState,
  parseReadingDisplayPreferences,
  parseThemeChoice,
  resetDisplayPreferences,
  setThemePreference,
  stepReaderScale,
  syncPreferencesFromStorage,
  updateDisplayPreference,
} from './preferences';

function clearDocumentAttributes() {
  delete document.documentElement.dataset.theme;
  delete document.documentElement.dataset.readerScale;
  delete document.documentElement.dataset.readerLineHeight;
  delete document.documentElement.dataset.readerMeasure;
  delete document.documentElement.dataset.readerFont;
}

beforeEach(() => {
  localStorage.clear();
  clearDocumentAttributes();
  syncPreferencesFromStorage();
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe('reading preferences validation and persistence', () => {
  it('defaults to system theme with no data-theme attribute and standard reading typography', () => {
    const state = syncPreferencesFromStorage();
    expect(state.theme).toBe('system');
    expect(state.display).toEqual(DEFAULT_DISPLAY_PREFERENCES);
    expect(document.documentElement.dataset.theme).toBeUndefined();
    expect(document.documentElement.dataset.readerScale).toBe('100');
    expect(document.documentElement.dataset.readerLineHeight).toBe('comfortable');
    expect(document.documentElement.dataset.readerMeasure).toBe('medium');
    expect(document.documentElement.dataset.readerFont).toBe('serif');
  });

  it('normalizes legacy light appearance to paper and rejects unknown values', () => {
    expect(parseThemeChoice('light')).toBe('paper');
    expect(parseThemeChoice('paper')).toBe('paper');
    expect(parseThemeChoice('dark')).toBe('dark');
    expect(parseThemeChoice('high-contrast')).toBe('high-contrast');
    expect(parseThemeChoice('sepia')).toBe('system');
    expect(parseThemeChoice(null)).toBe('system');
    expect(parseThemeChoice(42)).toBe('system');

    localStorage.setItem(APPEARANCE_STORAGE_KEY, 'light');
    const state = syncPreferencesFromStorage();
    expect(state.theme).toBe('paper');
    expect(document.documentElement.dataset.theme).toBe('paper');
  });

  it('validates every display field at runtime and falls back cleanly on partial or wrong-typed payloads', () => {
    expect(parseReadingDisplayPreferences(null)).toEqual(DEFAULT_DISPLAY_PREFERENCES);
    expect(parseReadingDisplayPreferences('200')).toEqual(DEFAULT_DISPLAY_PREFERENCES);
    expect(parseReadingDisplayPreferences(['200', 'spacious'])).toEqual(
      DEFAULT_DISPLAY_PREFERENCES,
    );
    // Outer object looks valid, one valid field + wrong-typed / invalid / missing sibling fields.
    expect(
      parseReadingDisplayPreferences({
        scale: 200,
        lineHeight: 'spacious',
        measure: 'extra-wide',
        font: ['atkinson'],
      }),
    ).toEqual({
      scale: '100',
      lineHeight: 'spacious',
      measure: 'medium',
      font: 'serif',
    });

    localStorage.setItem(READING_DISPLAY_STORAGE_KEY, '{not valid json');
    const recovered = syncPreferencesFromStorage();
    expect(recovered.display).toEqual(DEFAULT_DISPLAY_PREFERENCES);
  });

  it('persists explicit themes and display settings and clamps stepped text scale', () => {
    setThemePreference('high-contrast');
    expect(localStorage.getItem(APPEARANCE_STORAGE_KEY)).toBe('high-contrast');
    expect(document.documentElement.dataset.theme).toBe('high-contrast');

    updateDisplayPreference('font', 'atkinson');
    updateDisplayPreference('lineHeight', 'spacious');
    updateDisplayPreference('measure', 'narrow');
    updateDisplayPreference('scale', '235');
    expect(stepReaderScale(1)).toBe('270');
    expect(stepReaderScale(1)).toBe('270');
    expect(document.documentElement.dataset.readerScale).toBe('270');
    expect(document.documentElement.dataset.readerFont).toBe('atkinson');
    expect(document.documentElement.dataset.readerLineHeight).toBe('spacious');
    expect(document.documentElement.dataset.readerMeasure).toBe('narrow');

    const stored = JSON.parse(localStorage.getItem(READING_DISPLAY_STORAGE_KEY) || '{}');
    expect(stored).toEqual({
      scale: '270',
      lineHeight: 'spacious',
      measure: 'narrow',
      font: 'atkinson',
    });

    // Reset restores typography without overriding dark or high-contrast theme.
    resetDisplayPreferences();
    expect(document.documentElement.dataset.theme).toBe('high-contrast');
    expect(document.documentElement.dataset.readerScale).toBe('100');
    expect(document.documentElement.dataset.readerFont).toBe('serif');
    expect(stepReaderScale(-1)).toBe('90');
    expect(stepReaderScale(-1)).toBe('90');
  });

  it('continues working in-session when localStorage throws and tracks persistence per group', () => {
    const originalSetItem = Storage.prototype.setItem;
    // Fail only theme writes: subsequent display write must not mask the failed theme write.
    const spy = vi.spyOn(Storage.prototype, 'setItem').mockImplementation(function (
      this: Storage,
      key: string,
      value: string,
    ) {
      if (key === APPEARANCE_STORAGE_KEY) {
        throw new DOMException('Quota exceeded', 'QuotaExceededError');
      }
      return originalSetItem.call(this, key, value);
    });
    expect(setThemePreference('dark')).toBe('dark');
    expect(document.documentElement.dataset.theme).toBe('dark');
    expect(getPreferencesState().themeSaved).toBe(false);
    expect(getPreferencesState().storageAvailable).toBe(false);

    expect(updateDisplayPreference('scale', '200').scale).toBe('200');
    expect(document.documentElement.dataset.readerScale).toBe('200');
    expect(getPreferencesState().displaySaved).toBe(true);
    expect(getPreferencesState().themeSaved).toBe(false);
    expect(getPreferencesState().storageAvailable).toBe(false);

    // Reverse order: fail only display writes, then succeed on theme write.
    spy.mockImplementation(function (this: Storage, key: string, value: string) {
      if (key === READING_DISPLAY_STORAGE_KEY) {
        throw new DOMException('Quota exceeded', 'QuotaExceededError');
      }
      return originalSetItem.call(this, key, value);
    });
    setThemePreference('paper');
    expect(getPreferencesState().themeSaved).toBe(true);
    updateDisplayPreference('font', 'atkinson');
    expect(getPreferencesState().displaySaved).toBe(false);
    expect(getPreferencesState().storageAvailable).toBe(false);

    setThemePreference('high-contrast');
    expect(getPreferencesState().themeSaved).toBe(true);
    expect(getPreferencesState().displaySaved).toBe(false);
    expect(getPreferencesState().storageAvailable).toBe(false);

    // Once display persists cleanly again, overall persistence recovers.
    spy.mockRestore();
    updateDisplayPreference('font', 'atkinson');
    expect(getPreferencesState().themeSaved).toBe(true);
    expect(getPreferencesState().displaySaved).toBe(true);
    expect(getPreferencesState().storageAvailable).toBe(true);
  });

  it('syncs cross-tab storage events per preference group without discarding unrelated session-only changes', () => {
    const setItem = vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => {
      throw new DOMException('Quota exceeded', 'QuotaExceededError');
    });
    updateDisplayPreference('scale', '200');
    expect(document.documentElement.dataset.readerScale).toBe('200');
    setItem.mockRestore();

    localStorage.setItem(APPEARANCE_STORAGE_KEY, 'dark');
    window.dispatchEvent(new StorageEvent('storage', { key: APPEARANCE_STORAGE_KEY }));
    expect(document.documentElement.dataset.theme).toBe('dark');
    // Unrelated session-only display scale stays intact on theme storage event.
    expect(document.documentElement.dataset.readerScale).toBe('200');

    localStorage.setItem(
      READING_DISPLAY_STORAGE_KEY,
      JSON.stringify({ scale: '175', lineHeight: 'relaxed', measure: 'full', font: 'atkinson' }),
    );
    window.dispatchEvent(new StorageEvent('storage', { key: READING_DISPLAY_STORAGE_KEY }));
    expect(document.documentElement.dataset.theme).toBe('dark');
    expect(document.documentElement.dataset.readerScale).toBe('175');
    expect(document.documentElement.dataset.readerFont).toBe('atkinson');

    // Storage clear (key === null) reloads both preference groups.
    localStorage.clear();
    window.dispatchEvent(new StorageEvent('storage', { key: null }));
    expect(document.documentElement.dataset.theme).toBeUndefined();
    expect(document.documentElement.dataset.readerScale).toBe('100');
  });
});
