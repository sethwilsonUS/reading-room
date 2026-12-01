/* Apply remembered appearance and reading display settings before CSS paints. No source data is executed. */
(() => {
  const root = document.documentElement;
  const themes = new Set(['paper', 'dark', 'high-contrast']);
  const scales = new Set(['90', '100', '115', '130', '150', '175', '200', '235', '270']);
  const lineHeights = new Set(['compact', 'comfortable', 'relaxed', 'spacious']);
  const measures = new Set(['narrow', 'medium', 'wide', 'full']);
  const fonts = new Set(['serif', 'sans', 'atkinson']);
  try {
    const rawTheme = localStorage.getItem('reading-room-appearance');
    const normalizedTheme = rawTheme === 'light' ? 'paper' : rawTheme;
    if (normalizedTheme && themes.has(normalizedTheme)) {
      root.dataset.theme = normalizedTheme;
    } else {
      delete root.dataset.theme;
    }
  } catch {
    /* System appearance works when storage is unavailable. */
  }
  try {
    const rawDisplay = localStorage.getItem('reading-room-reading-display');
    if (rawDisplay) {
      const parsed = JSON.parse(rawDisplay);
      if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
        if (typeof parsed.scale === 'string' && scales.has(parsed.scale)) {
          root.dataset.readerScale = parsed.scale;
        }
        if (typeof parsed.lineHeight === 'string' && lineHeights.has(parsed.lineHeight)) {
          root.dataset.readerLineHeight = parsed.lineHeight;
        }
        if (typeof parsed.measure === 'string' && measures.has(parsed.measure)) {
          root.dataset.readerMeasure = parsed.measure;
        }
        if (typeof parsed.font === 'string' && fonts.has(parsed.font)) {
          root.dataset.readerFont = parsed.font;
        }
      }
    }
  } catch {
    /* Default typography applies when storage is unavailable or corrupted. */
  }
})();
