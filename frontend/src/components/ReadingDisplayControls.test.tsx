import { act, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  APPEARANCE_STORAGE_KEY,
  READING_DISPLAY_STORAGE_KEY,
  setThemePreference,
  syncPreferencesFromStorage,
} from '../preferences';
import { Appearance } from '../router';
import { ReadingDisplayControls } from './ReadingDisplayControls';

beforeEach(() => {
  localStorage.clear();
  delete document.documentElement.dataset.theme;
  delete document.documentElement.dataset.readerScale;
  delete document.documentElement.dataset.readerLineHeight;
  delete document.documentElement.dataset.readerMeasure;
  delete document.documentElement.dataset.readerFont;
  syncPreferencesFromStorage();
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe('ReadingDisplayControls', () => {
  it('mounts a polite status region before changes, steps text size cleanly, and preserves focus at bounds', async () => {
    const user = userEvent.setup();
    render(<ReadingDisplayControls />);

    const status = screen.getByRole('status');
    expect(status).toBeInTheDocument();
    expect(status).toHaveTextContent('');

    const toggle = screen.getByRole('button', { name: 'Display options' });
    expect(toggle).toHaveAttribute('aria-expanded', 'false');
    const panelId = toggle.getAttribute('aria-controls');
    expect(panelId).toBeTruthy();
    expect(document.getElementById(panelId!)).toHaveAttribute('hidden');

    const decrease = screen.getByRole('button', { name: 'Decrease text size' });
    const increase = screen.getByRole('button', { name: 'Increase text size' });
    decrease.focus();
    await user.keyboard('{Enter}');
    expect(document.documentElement.dataset.readerScale).toBe('90');
    expect(decrease).toBeDisabled();
    expect(increase).toHaveFocus();
    expect(status).toHaveTextContent('Text size set to 90%.');

    await user.keyboard('{Enter}');
    expect(document.documentElement.dataset.readerScale).toBe('100');
    expect(status).toHaveTextContent('Text size set to 100%.');
  });

  it('updates theme, Atkinson Hyperlegible, spacing, line length, closes on Escape, and resets without dropping theme or focus', async () => {
    const user = userEvent.setup();
    render(<ReadingDisplayControls />);

    const toggle = screen.getByRole('button', { name: 'Display options' });
    await user.click(toggle);
    expect(toggle).toHaveAttribute('aria-expanded', 'true');

    const themeSelect = screen.getByLabelText('Theme');
    const scaleSelect = screen.getByLabelText('Text size');
    const fontSelect = screen.getByLabelText('Font');
    const lineHeightSelect = screen.getByLabelText('Line spacing');
    const measureSelect = screen.getByLabelText('Line length');
    const resetButton = screen.getByRole('button', { name: 'Reset text and layout' });

    expect(resetButton).toBeDisabled();

    await user.selectOptions(themeSelect, 'high-contrast');
    await user.selectOptions(scaleSelect, '270');
    await user.selectOptions(fontSelect, 'atkinson');
    await user.selectOptions(lineHeightSelect, 'spacious');
    await user.selectOptions(measureSelect, 'narrow');

    expect(document.documentElement.dataset.theme).toBe('high-contrast');
    expect(document.documentElement.dataset.readerScale).toBe('270');
    expect(document.documentElement.dataset.readerFont).toBe('atkinson');
    expect(document.documentElement.dataset.readerLineHeight).toBe('spacious');
    expect(document.documentElement.dataset.readerMeasure).toBe('narrow');
    expect(localStorage.getItem(APPEARANCE_STORAGE_KEY)).toBe('high-contrast');
    expect(JSON.parse(localStorage.getItem(READING_DISPLAY_STORAGE_KEY) || '{}')).toEqual({
      scale: '270',
      font: 'atkinson',
      lineHeight: 'spacious',
      measure: 'narrow',
    });
    expect(resetButton).toBeEnabled();
    expect(screen.getByRole('status')).toHaveTextContent(
      'Line length set to Narrow (~45 characters).',
    );

    resetButton.focus();
    await user.keyboard('{Enter}');
    expect(document.documentElement.dataset.theme).toBe('high-contrast');
    expect(document.documentElement.dataset.readerScale).toBe('100');
    expect(document.documentElement.dataset.readerFont).toBe('serif');
    expect(document.documentElement.dataset.readerLineHeight).toBe('comfortable');
    expect(document.documentElement.dataset.readerMeasure).toBe('medium');
    expect(resetButton).toBeDisabled();
    expect(scaleSelect).toHaveFocus();
    expect(screen.getByRole('status')).toHaveTextContent(
      'Text size, font, line spacing, and line length reset to defaults.',
    );

    await user.keyboard('{Escape}');
    expect(toggle).toHaveAttribute('aria-expanded', 'false');
    expect(toggle).toHaveFocus();
  });

  it('describes partial and full storage failures accurately per preference group', async () => {
    const user = userEvent.setup();
    render(<ReadingDisplayControls />);

    await user.click(screen.getByRole('button', { name: 'Display options' }));
    expect(screen.getByText(/Saved in this browser\./)).toBeVisible();

    const originalSetItem = Storage.prototype.setItem;
    const setItemSpy = vi.spyOn(Storage.prototype, 'setItem').mockImplementation(function (
      this: Storage,
      key: string,
      value: string,
    ) {
      if (key === APPEARANCE_STORAGE_KEY) {
        throw new DOMException('Quota exceeded', 'QuotaExceededError');
      }
      return originalSetItem.call(this, key, value);
    });

    // Case 1: theme write fails, display remains saved.
    await user.selectOptions(screen.getByLabelText('Theme'), 'dark');
    expect(document.documentElement.dataset.theme).toBe('dark');
    expect(screen.getByRole('status')).toHaveTextContent(
      'Theme set to Dark. Applies to this session only.',
    );
    expect(
      screen.getByText(
        /Browser storage could not save your theme; theme changes apply only to this session while text and layout settings are saved in this browser\./,
      ),
    ).toBeVisible();

    // A subsequent saved display write keeps the unsaved-theme warning without claiming display is unsaved.
    await user.selectOptions(screen.getByLabelText('Text size'), '200');
    expect(document.documentElement.dataset.readerScale).toBe('200');
    expect(screen.getByRole('status')).toHaveTextContent(/^Text size set to 200%\.$/);
    expect(
      screen.getByText(
        /Browser storage could not save your theme; theme changes apply only to this session while text and layout settings are saved in this browser\./,
      ),
    ).toBeVisible();

    // Case 2: both theme and display writes fail.
    setItemSpy.mockImplementation(() => {
      throw new DOMException('Quota exceeded', 'QuotaExceededError');
    });
    await user.selectOptions(screen.getByLabelText('Font'), 'atkinson');
    expect(screen.getByRole('status')).toHaveTextContent(
      'Font set to Atkinson Hyperlegible. Applies to this session only.',
    );
    expect(
      screen.getByText(
        /Browser storage is unavailable; theme and text\/layout changes apply only to this session\./,
      ),
    ).toBeVisible();

    // Case 3: theme recovers while display stays unsaved.
    setItemSpy.mockImplementation(function (this: Storage, key: string, value: string) {
      if (key === READING_DISPLAY_STORAGE_KEY) {
        throw new DOMException('Quota exceeded', 'QuotaExceededError');
      }
      return originalSetItem.call(this, key, value);
    });
    await user.selectOptions(screen.getByLabelText('Theme'), 'paper');
    expect(screen.getByRole('status')).toHaveTextContent(/^Theme set to Paper\.$/);
    expect(
      screen.getByText(
        /Browser storage could not save your text and layout settings; text and layout changes apply only to this session while your theme is saved in this browser\./,
      ),
    ).toBeVisible();

    // Case 4: display recovers too -> restores all-saved note.
    setItemSpy.mockRestore();
    await user.selectOptions(screen.getByLabelText('Line spacing'), 'spacious');
    expect(screen.getByRole('status')).toHaveTextContent(
      /^Line spacing set to Spacious \(2\.3\)\.$/,
    );
    expect(screen.getByText(/^Saved in this browser\./)).toBeVisible();
  });

  it('announces masthead Appearance persistence and session-only fallback honestly', async () => {
    const user = userEvent.setup();
    const { container } = render(<Appearance />);

    const select = screen.getByLabelText('Appearance');
    const liveRegion = container.querySelector('[aria-live="polite"]')!;
    expect(liveRegion).toBeInTheDocument();

    await user.selectOptions(select, 'dark');
    expect(document.documentElement.dataset.theme).toBe('dark');
    expect(liveRegion).toHaveTextContent('Appearance set to Dark.');

    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => {
      throw new DOMException('Quota exceeded', 'QuotaExceededError');
    });

    await user.selectOptions(select, 'high-contrast');
    expect(document.documentElement.dataset.theme).toBe('high-contrast');
    expect(liveRegion).toHaveTextContent(
      'Appearance set to High contrast for this session only because browser storage is unavailable.',
    );
  });

  it('clears stale visible announcements when preferences change externally without resurrecting them', async () => {
    const user = userEvent.setup();
    render(<ReadingDisplayControls />);

    await user.click(screen.getByRole('button', { name: 'Display options' }));
    await user.selectOptions(screen.getByLabelText('Theme'), 'paper');
    const status = screen.getByRole('status');
    expect(status).toHaveTextContent('Theme set to Paper.');

    // Switching theme via the masthead Appearance control immediately clears the prior panel message.
    act(() => {
      setThemePreference('dark');
    });
    expect(screen.getByLabelText('Theme')).toHaveValue('dark');
    expect(status).toHaveTextContent('');

    // Switching externally back to Paper does not resurrect the old announcement.
    act(() => {
      setThemePreference('paper');
    });
    expect(screen.getByLabelText('Theme')).toHaveValue('paper');
    expect(status).toHaveTextContent('');

    // Cross-tab storage events also clear any local display announcement.
    await user.selectOptions(screen.getByLabelText('Text size'), '150');
    expect(status).toHaveTextContent('Text size set to 150%.');
    act(() => {
      localStorage.setItem(APPEARANCE_STORAGE_KEY, 'high-contrast');
      window.dispatchEvent(new StorageEvent('storage', { key: APPEARANCE_STORAGE_KEY }));
    });
    expect(screen.getByLabelText('Theme')).toHaveValue('high-contrast');
    expect(status).toHaveTextContent('');
  });
});
