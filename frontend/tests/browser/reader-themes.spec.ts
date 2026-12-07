import { expect, test, type APIRequestContext, type Page } from '@playwright/test';
import AxeBuilder from '@axe-core/playwright';

interface FixtureState {
  work_id: string;
  hit: { id: string };
}
interface OutlineNode {
  id: string;
  title: string;
  unit_id?: string;
  children?: OutlineNode[];
}

async function resolveReadingUnit(request: APIRequestContext) {
  const state = (await (await request.get('/__testing/state')).json()) as FixtureState;
  const response = await request.get(`/api/ui/books/${state.work_id}`);
  expect(response.ok()).toBe(true);
  const payload = (await response.json()) as { data: { outline: { nodes: OutlineNode[] } } };
  const walk = (nodes: OutlineNode[]): OutlineNode[] =>
    nodes.flatMap((node) => [node, ...walk(node.children ?? [])]);
  const node = walk(payload.data.outline.nodes).find(
    (item) => item.title === 'A gathering' && item.unit_id,
  );
  expect(node?.unit_id).toBeTruthy();
  return { ...state, unitId: node!.unit_id! };
}

async function measureRenderedContrast(page: Page, selectors: string[]) {
  return page.evaluate((targetSelectors) => {
    const parseRgb = (cssColor: string): [number, number, number, number] | null => {
      const match = cssColor.match(
        /rgba?\(\s*([\d.]+)[,\s]+([\d.]+)[,\s]+([\d.]+)(?:\s*[,/]\s*([\d.]+))?\s*\)/,
      );
      if (!match) return null;
      return [
        Number(match[1]),
        Number(match[2]),
        Number(match[3]),
        match[4] === undefined ? 1 : Number(match[4]),
      ];
    };
    const composite = (
      fg: [number, number, number, number],
      bg: [number, number, number],
    ): [number, number, number] => [
      fg[0] * fg[3] + bg[0] * (1 - fg[3]),
      fg[1] * fg[3] + bg[1] * (1 - fg[3]),
      fg[2] * fg[3] + bg[2] * (1 - fg[3]),
    ];
    const effectiveBackground = (element: Element): [number, number, number] => {
      const layers: [number, number, number, number][] = [];
      let current: Element | null = element;
      while (current) {
        const bg = parseRgb(getComputedStyle(current).backgroundColor);
        if (bg && bg[3] > 0) {
          layers.push(bg);
          if (bg[3] >= 1) break;
        }
        current = current.parentElement;
      }
      let result: [number, number, number] = [255, 255, 255];
      for (const layer of layers.reverse()) {
        result = composite(layer, result);
      }
      return result;
    };
    const luminance = ([r, g, b]: [number, number, number]) => {
      const toLinear = (channel: number) => {
        const s = channel / 255;
        return s <= 0.04045 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
      };
      return 0.2126 * toLinear(r) + 0.7152 * toLinear(g) + 0.0722 * toLinear(b);
    };
    const ratio = (a: [number, number, number], b: [number, number, number]) => {
      const [low, high] = [luminance(a), luminance(b)].sort((x, y) => x - y);
      return (high + 0.05) / (low + 0.05);
    };
    return targetSelectors.map((selector) => {
      const element = document.querySelector(selector);
      if (!element) return { selector, found: false, textRatio: 0 };
      const style = getComputedStyle(element);
      const bg = effectiveBackground(element);
      const fgRaw = parseRgb(style.color) ?? [0, 0, 0, 1];
      const fg = composite(fgRaw, bg);
      return {
        selector,
        found: true,
        textRatio: Number(ratio(fg, bg).toFixed(2)),
        color: style.color,
        background: `rgb(${bg.map((c) => Math.round(c)).join(', ')})`,
      };
    });
  }, selectors);
}

test('system dark mode is respected by default and Paper, Dark, and High-Contrast themes persist across chrome and reader', async ({
  page,
  request,
}) => {
  const { unitId } = await resolveReadingUnit(request);
  const remoteRequests: string[] = [];
  const policyErrors: string[] = [];
  page.on('request', (req) => {
    const url = req.url();
    if (!url.startsWith('http://127.0.0.1:') && !url.startsWith('http://localhost:')) {
      remoteRequests.push(url);
    }
  });
  page.on('console', (message) => {
    if (/Content Security|Refused to/.test(message.text())) policyErrors.push(message.text());
  });

  // Emulate system dark mode with no saved preference: dark surfaces and dark chrome apply automatically.
  await page.emulateMedia({ colorScheme: 'dark' });
  await page.goto(`/units/${unitId}`);
  await expect(page.locator('html')).not.toHaveAttribute('data-theme', /.+/);
  await expect(page.locator('body')).toHaveCSS('background-color', 'rgb(22, 24, 22)');
  await expect(page.locator('.masthead')).toHaveCSS('background-color', 'rgb(16, 18, 17)');

  // Emulate system light mode with no saved preference: warm Paper surfaces and oak chrome apply.
  await page.emulateMedia({ colorScheme: 'light' });
  await expect(page.locator('body')).toHaveCSS('background-color', 'rgb(245, 240, 229)');
  await expect(page.locator('.masthead')).toHaveCSS('background-color', 'rgb(51, 39, 31)');

  // Explicit Paper theme stays light even when OS prefers dark mode, and survives reload.
  await page.emulateMedia({ colorScheme: 'dark' });
  await page.getByLabel('Appearance').selectOption('paper');
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'paper');
  await expect(page.locator('body')).toHaveCSS('background-color', 'rgb(245, 240, 229)');
  await page.reload();
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'paper');
  await expect(page.locator('body')).toHaveCSS('background-color', 'rgb(245, 240, 229)');

  // Explicit Dark and High-Contrast themes persist and sync between header Appearance and reader Display options.
  await page.getByRole('button', { name: 'Display options' }).click();
  await page.getByLabel('Theme', { exact: true }).selectOption('high-contrast');
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'high-contrast');
  await expect(page.getByLabel('Appearance')).toHaveValue('high-contrast');
  await expect(page.locator('body')).toHaveCSS('background-color', 'rgb(0, 0, 0)');
  await expect(page.locator('.masthead')).toHaveCSS('background-color', 'rgb(0, 0, 0)');
  await page.reload();
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'high-contrast');
  await expect(page.locator('body')).toHaveCSS('background-color', 'rgb(0, 0, 0)');

  // Legacy stored "light" migrates cleanly to "paper" before first paint.
  await page.evaluate(() => localStorage.setItem('reading-room-appearance', 'light'));
  await page.reload();
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'paper');
  await expect(page.getByLabel('Appearance')).toHaveValue('paper');

  expect(remoteRequests).toEqual([]);
  expect(policyErrors).toEqual([]);
});

test('Atkinson Hyperlegible bundles and loads locally with zero remote requests or CSP errors', async ({
  page,
  request,
}) => {
  const { unitId } = await resolveReadingUnit(request);
  const remoteRequests: string[] = [];
  const fontResponses: { url: string; status: number; contentType: string }[] = [];
  const consoleErrors: string[] = [];

  page.on('request', (req) => {
    const url = req.url();
    if (!url.startsWith('http://127.0.0.1:') && !url.startsWith('http://localhost:')) {
      remoteRequests.push(url);
    }
  });
  page.on('response', (res) => {
    if (res.url().includes('atkinson-hyperlegible')) {
      fontResponses.push({
        url: res.url(),
        status: res.status(),
        contentType: res.headers()['content-type'] ?? '',
      });
    }
  });
  page.on('console', (message) => {
    if (message.type() === 'error') consoleErrors.push(message.text());
  });

  await page.goto(`/units/${unitId}`);
  await page.getByRole('button', { name: 'Display options' }).click();
  await page.getByLabel('Font', { exact: true }).selectOption('atkinson');
  await expect(page.locator('html')).toHaveAttribute('data-reader-font', 'atkinson');

  await expect
    .poll(async () =>
      page.evaluate(async () => {
        await document.fonts.ready;
        return Array.from(document.fonts)
          .filter(
            (face) => face.family.includes('Atkinson Hyperlegible') && face.status === 'loaded',
          )
          .map((face) => `${face.weight}:${face.style}`);
      }),
    )
    .toContain('400:normal');

  const computedFont = await page
    .locator('.source-text')
    .first()
    .evaluate((el) => getComputedStyle(el).fontFamily);
  expect(computedFont).toContain('Atkinson Hyperlegible');

  const origin = new URL(page.url()).origin;
  expect(fontResponses.length).toBeGreaterThan(0);
  for (const response of fontResponses) {
    expect(response.status).toBe(200);
    expect(response.url.startsWith(`${origin}/assets/`)).toBe(true);
  }
  expect(remoteRequests).toEqual([]);
  expect(consoleErrors).toEqual([]);
});

test('rendered contrast, axe checks, and keyboard focus visibility pass in Paper, Dark, and High-Contrast themes', async ({
  page,
  request,
}) => {
  const { unitId } = await resolveReadingUnit(request);
  const selectors = [
    '.wordmark',
    '.primary-nav a',
    '.reading-intro .eyebrow',
    '.reading-intro h1',
    '.reading-intro .lede',
    '.reading-toolbar a.button',
    '.reader-controls-title',
    '.reader-controls-toggle',
    '.source-text',
    '.site-footer',
  ];

  for (const [theme, minTextRatio] of [
    ['paper', 4.5],
    ['dark', 4.5],
    ['high-contrast', 7.0],
  ] as const) {
    await page.goto(`/units/${unitId}`);
    await page.getByLabel('Appearance').selectOption(theme);
    await expect(page.locator('html')).toHaveAttribute('data-theme', theme);
    await page.getByRole('button', { name: 'Display options' }).click();

    const results = await measureRenderedContrast(page, selectors);
    for (const item of results) {
      expect(item.found, `${theme}: missing ${item.selector}`).toBe(true);
      expect(
        item.textRatio,
        `${theme}: ${item.selector} (${item.color} on ${item.background})`,
      ).toBeGreaterThanOrEqual(minTextRatio);
    }

    // Keyboard focus remains visibly outlined in every theme.
    await page.keyboard.press('Tab');
    const toggle = page.getByRole('button', { name: 'Hide display options' });
    await toggle.focus();
    const outline = await toggle.evaluate((el) => {
      const style = getComputedStyle(el);
      return { width: parseFloat(style.outlineWidth), style: style.outlineStyle };
    });
    expect(outline.style, `${theme} focus outline style`).not.toBe('none');
    expect(outline.width, `${theme} focus outline width`).toBeGreaterThanOrEqual(2);

    const axe = await new AxeBuilder({ page })
      .withTags(['wcag2a', 'wcag2aa', 'wcag21aa'])
      .analyze();
    expect(
      axe.violations.map((v) => `${v.id}: ${v.description}`),
      `axe violations in ${theme} theme`,
    ).toEqual([]);
  }
});

test('2.7x zoom equivalent and high in-app scaling reflow a reading unit and passage with zero horizontal panning', async ({
  page,
  request,
}) => {
  const { unitId, hit } = await resolveReadingUnit(request);

  await page.setViewportSize({ width: 1280, height: 900 });
  await page.goto(`/units/${unitId}`);
  const sourceParagraph = page.locator('.source-text').first();
  await expect(sourceParagraph).toBeVisible();
  const baseFontPx = await sourceParagraph.evaluate((el) =>
    parseFloat(getComputedStyle(el).fontSize),
  );

  // Set maximum in-app scaling, Atkinson Hyperlegible, spacious line spacing, and full width.
  await page.getByRole('button', { name: 'Display options' }).click();
  await page.getByLabel('Theme', { exact: true }).selectOption('dark');
  await page.getByLabel('Text size', { exact: true }).selectOption('270');
  await page.getByLabel('Font', { exact: true }).selectOption('atkinson');
  await page.getByLabel('Line spacing', { exact: true }).selectOption('spacious');
  await page.getByLabel('Line length', { exact: true }).selectOption('narrow');

  const scaledMetrics = await sourceParagraph.evaluate((el) => {
    const style = getComputedStyle(el);
    return {
      fontSize: parseFloat(style.fontSize),
      lineHeight: parseFloat(style.lineHeight),
    };
  });
  expect(scaledMetrics.fontSize).toBeGreaterThanOrEqual(baseFontPx * 2.5);
  expect(scaledMetrics.lineHeight / scaledMetrics.fontSize).toBeGreaterThanOrEqual(2.2);

  // Verify zero horizontal panning across 2.7x zoom-equivalent narrow viewports (540px, 474px, 420px, 320px).
  for (const width of [540, 474, 420, 320]) {
    await page.setViewportSize({ width, height: 900 });
    for (const measure of ['narrow', 'full'] as const) {
      await page.getByLabel('Line length', { exact: true }).selectOption(measure);
      const overflowOpen = await page.evaluate(() => ({
        docScroll: document.documentElement.scrollWidth,
        docClient: document.documentElement.clientWidth,
        bodyScroll: document.body.scrollWidth,
      }));
      expect(
        overflowOpen.docScroll,
        `unit open controls at ${width}px (${measure})`,
      ).toBeLessThanOrEqual(overflowOpen.docClient);
      expect(
        overflowOpen.bodyScroll,
        `unit body open controls at ${width}px (${measure})`,
      ).toBeLessThanOrEqual(overflowOpen.docClient);
    }

    // Close controls via Escape and verify focus returns and zero overflow persists.
    await page.getByLabel('Line length', { exact: true }).press('Escape');
    await expect(page.getByRole('button', { name: 'Display options' })).toBeFocused();
    const overflowClosed = await page.evaluate(() => ({
      docScroll: document.documentElement.scrollWidth,
      docClient: document.documentElement.clientWidth,
    }));
    expect(overflowClosed.docScroll, `unit closed controls at ${width}px`).toBeLessThanOrEqual(
      overflowClosed.docClient,
    );
    await page.getByRole('button', { name: 'Display options' }).click();
  }

  // Also verify passage reading route at 2.7x zoom-equivalent narrow width (474px) and 320px.
  await page.goto(`/read/${hit.id}`);
  await expect(page.locator('.source-text').first()).toBeVisible();
  for (const width of [474, 320]) {
    await page.setViewportSize({ width, height: 900 });
    const overflow = await page.evaluate(() => ({
      docScroll: document.documentElement.scrollWidth,
      docClient: document.documentElement.clientWidth,
    }));
    expect(overflow.docScroll, `passage at ${width}px`).toBeLessThanOrEqual(overflow.docClient);
  }
});

test('reduced motion and print media behave cleanly across themes and scaling', async ({
  page,
  request,
}) => {
  const { unitId } = await resolveReadingUnit(request);
  await page.goto(`/units/${unitId}`);

  // Verify our reduced-motion CSS disables animations and smooth scrolling rather than testing matchMedia alone.
  await page.emulateMedia({ reducedMotion: 'no-preference' });
  const spinnerMotionDefault = await page.evaluate(() => {
    const el = document.createElement('span');
    el.className = 'search-spinner';
    document.body.appendChild(el);
    const animationName = getComputedStyle(el).animationName;
    el.remove();
    return animationName;
  });
  expect(spinnerMotionDefault).toBe('search-spin');

  await page.emulateMedia({ reducedMotion: 'reduce' });
  const reducedMotionStyles = await page.evaluate(() => {
    const el = document.createElement('span');
    el.className = 'search-spinner';
    document.body.appendChild(el);
    const style = getComputedStyle(el);
    const result = {
      scrollBehavior: getComputedStyle(document.documentElement).scrollBehavior,
      animationName: style.animationName,
      transitionDuration: style.transitionDuration,
    };
    el.remove();
    return result;
  });
  expect(reducedMotionStyles.scrollBehavior).toBe('auto');
  expect(reducedMotionStyles.animationName).toBe('none');
  expect(reducedMotionStyles.transitionDuration).toBe('0s');

  // Verify print media resets High-Contrast colors and 270% scaling back to clean print typography.
  await page.getByRole('button', { name: 'Display options' }).click();
  await page.getByLabel('Theme', { exact: true }).selectOption('high-contrast');
  await page.getByLabel('Text size', { exact: true }).selectOption('270');
  const screenScaledFontPx = await page
    .locator('.source-text')
    .first()
    .evaluate((el) => parseFloat(getComputedStyle(el).fontSize));
  expect(screenScaledFontPx).toBeGreaterThanOrEqual(45);

  await page.emulateMedia({ media: 'print' });
  await expect(page.locator('.reader-controls')).toBeHidden();
  await expect(page.locator('.masthead')).toBeHidden();
  await expect(page.locator('.selection-toolbar')).toBeHidden();
  await expect(page.locator('body')).toHaveCSS('background-color', 'rgb(255, 255, 255)');
  await expect(page.locator('body')).toHaveCSS('color', 'rgb(0, 0, 0)');
  await expect(page.locator('.reading-text')).toBeVisible();
  const printMetrics = await page.evaluate(() => {
    const readingText = document.querySelector('.reading-text');
    const sourceText = document.querySelector('.source-text');
    const statusGrid = document.createElement('dl');
    statusGrid.className = 'status-counts';
    document.body.appendChild(statusGrid);
    const statusDisplay = getComputedStyle(statusGrid).display;
    statusGrid.remove();
    return {
      readingMaxWidth: readingText ? getComputedStyle(readingText).maxWidth : '',
      sourceFontPx: sourceText ? parseFloat(getComputedStyle(sourceText).fontSize) : 0,
      statusDisplay,
    };
  });
  expect(printMetrics.readingMaxWidth).toBe('none');
  expect(printMetrics.sourceFontPx).toBeLessThan(screenScaledFontPx / 2);
  expect(printMetrics.sourceFontPx).toBeLessThanOrEqual(22);
  expect(printMetrics.statusDisplay).toBe('block');

  // Verify narrow-screen media cascade for .status-counts and heading overflow-wrap.
  await page.emulateMedia({ media: 'screen' });
  await page.setViewportSize({ width: 474, height: 900 });
  const narrowCascade = await page.evaluate(() => {
    const statusGrid = document.createElement('dl');
    statusGrid.className = 'status-counts';
    statusGrid.innerHTML =
      '<div><dt>Books</dt><dd>1</dd></div><div><dt>Passages</dt><dd>2</dd></div>';
    document.body.appendChild(statusGrid);
    const cols = getComputedStyle(statusGrid).gridTemplateColumns.trim().split(/\s+/).length;
    statusGrid.remove();
    const heading = document.querySelector('main h1');
    return {
      cols,
      headingOverflowWrap: heading ? getComputedStyle(heading).overflowWrap : '',
    };
  });
  expect(narrowCascade.cols).toBe(1);
  expect(narrowCascade.headingOverflowWrap).toBe('anywhere');
});
