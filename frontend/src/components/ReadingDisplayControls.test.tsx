import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  APPEARANCE_STORAGE_KEY,
  READING_DISPLAY_STORAGE_KEY,
  syncPreferencesFromStorage,
} from '../preferences';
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

  it('reports session-only persistence honestly when browser storage fails', async () => {
    const user = userEvent.setup();
    render(<ReadingDisplayControls />);

    await user.click(screen.getByRole('button', { name: 'Display options' }));
    expect(screen.getByText(/Saved in this browser\./)).toBeVisible();

    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => {
      throw new DOMException('Quota exceeded', 'QuotaExceededError');
    });

    await user.selectOptions(screen.getByLabelText('Text size'), '200');
    expect(document.documentElement.dataset.readerScale).toBe('200');
    expect(
      screen.getByText(
        /Browser storage is unavailable; display changes apply only to this session\./,
      ),
    ).toBeVisible();
  });
});
