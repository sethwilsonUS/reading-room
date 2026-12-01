import { useId, useRef, useState } from 'react';
import {
  FONT_OPTIONS,
  LINE_HEIGHT_OPTIONS,
  MEASURE_OPTIONS,
  SCALE_OPTIONS,
  THEME_OPTIONS,
  fontLabel,
  getPreferencesState,
  lineHeightLabel,
  measureLabel,
  themeLabel,
  useReadingPreferences,
} from '../preferences';

export function ReadingDisplayControls() {
  const {
    theme,
    display,
    themeSaved,
    displaySaved,
    revision,
    isDefaultDisplay,
    setTheme,
    setScale,
    stepScale,
    setLineHeight,
    setMeasure,
    setFont,
    resetDisplay,
  } = useReadingPreferences();
  const [open, setOpen] = useState(false);
  const [status, setStatus] = useState<{ message: string; revision: number }>({
    message: '',
    revision: 0,
  });
  const toggleRef = useRef<HTMLButtonElement>(null);
  const panelRef = useRef<HTMLDivElement>(null);
  const decreaseRef = useRef<HTMLButtonElement>(null);
  const increaseRef = useRef<HTMLButtonElement>(null);
  const scaleSelectRef = useRef<HTMLSelectElement>(null);
  const resetRef = useRef<HTMLButtonElement>(null);
  const baseId = useId();
  const headingId = `${baseId}-heading`;
  const panelId = `${baseId}-panel`;
  const themeId = `${baseId}-theme`;
  const scaleId = `${baseId}-scale`;
  const fontId = `${baseId}-font`;
  const lineHeightId = `${baseId}-line-height`;
  const measureId = `${baseId}-measure`;

  const scaleIndex = SCALE_OPTIONS.findIndex((option) => option.value === display.scale);
  const atMinScale = scaleIndex <= 0;
  const atMaxScale = scaleIndex >= SCALE_OPTIONS.length - 1;
  const minScale = SCALE_OPTIONS[0].value;
  const maxScale = SCALE_OPTIONS[SCALE_OPTIONS.length - 1].value;

  const announcement = status.revision === revision ? status.message : '';
  const storageNote =
    themeSaved && displaySaved
      ? 'Saved in this browser. Text reflows inside the window without horizontal scrolling.'
      : !themeSaved && !displaySaved
        ? 'Browser storage is unavailable; theme and text/layout changes apply only to this session. Text reflows inside the window without horizontal scrolling.'
        : !themeSaved
          ? 'Browser storage could not save your theme; theme changes apply only to this session while text and layout settings are saved in this browser. Text reflows inside the window without horizontal scrolling.'
          : 'Browser storage could not save your text and layout settings; text and layout changes apply only to this session while your theme is saved in this browser. Text reflows inside the window without horizontal scrolling.';

  function announce(message: string, group: 'theme' | 'display') {
    const snapshot = getPreferencesState();
    const saved = group === 'theme' ? snapshot.themeSaved : snapshot.displaySaved;
    setStatus({
      message: saved ? message : `${message} Applies to this session only.`,
      revision: snapshot.revision,
    });
  }

  return (
    <section className="reader-controls" aria-labelledby={headingId}>
      <div className="reader-controls-bar">
        <h2 id={headingId} className="reader-controls-title">
          Reading display
        </h2>
        <div className="reader-controls-quick">
          <div className="reader-scale-stepper" role="group" aria-label="Text size adjustments">
            <button
              ref={decreaseRef}
              type="button"
              className="secondary reader-step-button"
              disabled={atMinScale}
              aria-label="Decrease text size"
              onClick={() => {
                const wasFocused = document.activeElement === decreaseRef.current;
                const next = stepScale(-1);
                if (wasFocused && next === minScale) {
                  increaseRef.current?.focus();
                }
                announce(`Text size set to ${next}%.`, 'display');
              }}
            >
              A−
            </button>
            <span className="reader-scale-readout" aria-hidden="true">
              {display.scale}%
            </span>
            <button
              ref={increaseRef}
              type="button"
              className="secondary reader-step-button"
              disabled={atMaxScale}
              aria-label="Increase text size"
              onClick={() => {
                const wasFocused = document.activeElement === increaseRef.current;
                const next = stepScale(1);
                if (wasFocused && next === maxScale) {
                  decreaseRef.current?.focus();
                }
                announce(`Text size set to ${next}%.`, 'display');
              }}
            >
              A+
            </button>
          </div>
          <button
            ref={toggleRef}
            type="button"
            className="secondary reader-controls-toggle"
            aria-expanded={open}
            aria-controls={panelId}
            onClick={() => setOpen((current) => !current)}
          >
            {open ? 'Hide display options' : 'Display options'}
          </button>
        </div>
      </div>
      <div
        ref={panelRef}
        id={panelId}
        className="reader-controls-panel"
        hidden={!open}
        onKeyDown={(event) => {
          if (event.key === 'Escape' && open) {
            const focusedInside = panelRef.current?.contains(document.activeElement) ?? false;
            event.preventDefault();
            setOpen(false);
            if (focusedInside) {
              toggleRef.current?.focus();
            }
          }
        }}
      >
        <div className="reader-controls-grid">
          <div className="reader-control-field">
            <label htmlFor={themeId}>Theme</label>
            <select
              id={themeId}
              value={theme}
              onChange={(event) => {
                const next = setTheme(event.target.value);
                announce(`Theme set to ${themeLabel(next)}.`, 'theme');
              }}
            >
              {THEME_OPTIONS.map((option) => (
                <option key={option.value} value={option.value}>
                  {option.label}
                </option>
              ))}
            </select>
          </div>
          <div className="reader-control-field">
            <label htmlFor={scaleId}>Text size</label>
            <select
              ref={scaleSelectRef}
              id={scaleId}
              value={display.scale}
              onChange={(event) => {
                const next = setScale(event.target.value);
                announce(`Text size set to ${next.scale}%.`, 'display');
              }}
            >
              {SCALE_OPTIONS.map((option) => (
                <option key={option.value} value={option.value}>
                  {option.label}
                </option>
              ))}
            </select>
          </div>
          <div className="reader-control-field">
            <label htmlFor={fontId}>Font</label>
            <select
              id={fontId}
              value={display.font}
              onChange={(event) => {
                const next = setFont(event.target.value);
                announce(`Font set to ${fontLabel(next.font)}.`, 'display');
              }}
            >
              {FONT_OPTIONS.map((option) => (
                <option key={option.value} value={option.value}>
                  {option.label}
                </option>
              ))}
            </select>
          </div>
          <div className="reader-control-field">
            <label htmlFor={lineHeightId}>Line spacing</label>
            <select
              id={lineHeightId}
              value={display.lineHeight}
              onChange={(event) => {
                const next = setLineHeight(event.target.value);
                announce(`Line spacing set to ${lineHeightLabel(next.lineHeight)}.`, 'display');
              }}
            >
              {LINE_HEIGHT_OPTIONS.map((option) => (
                <option key={option.value} value={option.value}>
                  {option.label}
                </option>
              ))}
            </select>
          </div>
          <div className="reader-control-field">
            <label htmlFor={measureId}>Line length</label>
            <select
              id={measureId}
              value={display.measure}
              onChange={(event) => {
                const next = setMeasure(event.target.value);
                announce(`Line length set to ${measureLabel(next.measure)}.`, 'display');
              }}
            >
              {MEASURE_OPTIONS.map((option) => (
                <option key={option.value} value={option.value}>
                  {option.label}
                </option>
              ))}
            </select>
          </div>
        </div>
        <div className="reader-controls-footer">
          <button
            ref={resetRef}
            type="button"
            className="secondary"
            disabled={isDefaultDisplay}
            onClick={() => {
              const wasFocused = document.activeElement === resetRef.current;
              resetDisplay();
              if (wasFocused) {
                scaleSelectRef.current?.focus();
              }
              announce(
                'Text size, font, line spacing, and line length reset to defaults.',
                'display',
              );
            }}
          >
            Reset text and layout
          </button>
          <p className="hint reader-controls-note">{storageNote}</p>
        </div>
      </div>
      <p className="reader-controls-status" role="status" aria-live="polite" aria-atomic="true">
        {announcement}
      </p>
    </section>
  );
}
