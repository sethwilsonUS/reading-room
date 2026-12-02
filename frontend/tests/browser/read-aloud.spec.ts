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

interface SpeechMockState {
  spoken: Array<{
    text: string;
    voiceURI: string;
    voiceName: string;
    localService: boolean | null;
    rate: number;
  }>;
  cancelCount: number;
  pauseCount: number;
  resumeCount: number;
  scrollCalls: Array<{
    text: string;
    block?: string;
    behavior?: string;
  }>;
}

declare global {
  interface Window {
    __speechMock?: {
      state: SpeechMockState;
      finishCurrent: () => void;
      setVoices: (
        voices: Array<{
          voiceURI: string;
          name: string;
          lang: string;
          localService: boolean;
          default?: boolean;
        }>,
      ) => void;
    };
  }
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

async function installSpeechMock(
  page: Page,
  initialVoices: Array<{
    voiceURI: string;
    name: string;
    lang: string;
    localService: boolean;
    default?: boolean;
  }> = [
    {
      voiceURI: 'cloud.aria',
      name: 'Cloud Aria',
      lang: 'en-US',
      localService: false,
      default: true,
    },
    {
      voiceURI: 'local.daniel',
      name: 'Daniel',
      lang: 'en-GB',
      localService: true,
      default: true,
    },
    {
      voiceURI: 'local.samantha',
      name: 'Samantha',
      lang: 'en-US',
      localService: true,
      default: false,
    },
  ],
) {
  await page.addInitScript((voicesSeed) => {
    let voices = voicesSeed.slice();
    let speaking = false;
    let paused = false;
    let currentUtterance: MockSpeechSynthesisUtterance | null = null;
    let queuedUtterance: MockSpeechSynthesisUtterance | null = null;
    const listeners = new Set<() => void>();

    const state = {
      spoken: [] as Array<{
        text: string;
        voiceURI: string;
        voiceName: string;
        localService: boolean | null;
        rate: number;
      }>,
      cancelCount: 0,
      pauseCount: 0,
      resumeCount: 0,
      scrollCalls: [] as Array<{ text: string; block?: string; behavior?: string }>,
    };

    const startUtterance = (utterance: MockSpeechSynthesisUtterance) => {
      speaking = true;
      currentUtterance = utterance;
      queuedUtterance = null;
      state.spoken.push({
        text: utterance.text,
        voiceURI: utterance.voice?.voiceURI ?? '',
        voiceName: utterance.voice?.name ?? '',
        localService: utterance.voice ? Boolean(utterance.voice.localService) : null,
        rate: utterance.rate,
      });
      utterance.onstart?.(new Event('start'));
    };

    const nativeScrollIntoView = Element.prototype.scrollIntoView;
    Element.prototype.scrollIntoView = function (
      this: Element,
      arg?: boolean | ScrollIntoViewOptions,
    ) {
      if (this.getAttribute('data-read-aloud-active') === 'true') {
        const opts = typeof arg === 'object' && arg !== null ? arg : {};
        state.scrollCalls.push({
          text: (this.textContent || '').trim(),
          block: opts.block,
          behavior: opts.behavior,
        });
      }
      return nativeScrollIntoView.call(this, arg);
    };

    class MockSpeechSynthesisUtterance {
      text: string;
      voice: {
        voiceURI: string;
        name: string;
        lang: string;
        localService: boolean;
        default?: boolean;
      } | null = null;
      lang = 'en-US';
      rate = 1;
      pitch = 1;
      volume = 1;
      onstart: ((event: Event) => void) | null = null;
      onend: ((event: Event) => void) | null = null;
      onerror: ((event: Event) => void) | null = null;
      onpause: ((event: Event) => void) | null = null;
      onresume: ((event: Event) => void) | null = null;
      onboundary: ((event: Event) => void) | null = null;

      constructor(text: string) {
        this.text = text;
      }
    }

    const synth = {
      get speaking() {
        return speaking;
      },
      get paused() {
        return paused;
      },
      get pending() {
        return queuedUtterance !== null;
      },
      getVoices() {
        return voices;
      },
      speak(utterance: MockSpeechSynthesisUtterance) {
        if (paused) {
          queuedUtterance = utterance;
          return;
        }
        startUtterance(utterance);
      },
      pause() {
        state.pauseCount += 1;
        if (speaking) paused = true;
      },
      resume() {
        state.resumeCount += 1;
        if (paused) {
          paused = false;
          if (queuedUtterance) {
            startUtterance(queuedUtterance);
          }
        }
      },
      cancel() {
        state.cancelCount += 1;
        speaking = false;
        currentUtterance = null;
        queuedUtterance = null;
      },
      addEventListener(type: string, fn: () => void) {
        if (type === 'voiceschanged') listeners.add(fn);
      },
      removeEventListener(type: string, fn: () => void) {
        if (type === 'voiceschanged') listeners.delete(fn);
      },
    };

    Object.defineProperty(window, 'speechSynthesis', {
      configurable: true,
      writable: true,
      value: synth,
    });
    Object.defineProperty(window, 'SpeechSynthesisUtterance', {
      configurable: true,
      writable: true,
      value: MockSpeechSynthesisUtterance,
    });

    window.__speechMock = {
      state,
      finishCurrent() {
        const active = currentUtterance;
        speaking = false;
        paused = false;
        currentUtterance = null;
        active?.onend?.(new Event('end'));
      },
      setVoices(nextVoices) {
        voices = nextVoices.slice();
        for (const fn of listeners) fn();
      },
    };
  }, initialVoices);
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

test('starts from any paragraph, highlights spoken sentences, follows near vertical centre, and respects reduced motion', async ({
  page,
  request,
}) => {
  const { unitId } = await resolveReadingUnit(request);
  await installSpeechMock(page);

  // Supply a tall synthetic unit with headings, multiple paragraphs, and source notes so scroll follow is measurable.
  await page.route(`**/api/ui/units/${encodeURIComponent(unitId)}*`, async (route) => {
    const response = await route.fetch();
    const body = (await response.json()) as { data: { reading: Record<string, unknown> } };
    body.data.reading.blocks = [
      { id: 'h-intro', kind: 'heading', role: 'body', heading_depth: 2, text: 'A gathering' },
      ...Array.from({ length: 8 }, (_, index) => ({
        id: `p-${index + 1}`,
        kind: 'paragraph',
        role: 'body',
        text: `Synthetic paragraph ${index + 1} begins beside the quiet river. Sentence two of paragraph ${index + 1} carries the argument forward with clear cadence.`,
      })),
      {
        id: 'n-1',
        kind: 'note',
        role: 'note',
        text: 'Synthetic source note one confirms the wording in this edition.',
      },
    ];
    await route.fulfill({ response, json: body });
  });

  await page.setViewportSize({ width: 900, height: 640 });
  await page.emulateMedia({ reducedMotion: 'no-preference' });
  await page.goto(`/units/${unitId}`);

  // Start directly from paragraph 6, well below the fold.
  const trigger = page.getByRole('button', { name: 'Read from here — paragraph 6' });
  await expect(trigger).toBeVisible();
  await trigger.click();

  const activeSentence = page.locator('[data-read-aloud-active="true"]');
  await expect(activeSentence).toHaveText('Synthetic paragraph 6 begins beside the quiet river.');

  const smoothState = await page.evaluate(() => window.__speechMock!.state);
  expect(smoothState.spoken).toHaveLength(1);
  expect(smoothState.spoken[0].localService).toBe(true);
  expect(smoothState.scrollCalls.at(-1)).toEqual({
    text: 'Synthetic paragraph 6 begins beside the quiet river.',
    block: 'center',
    behavior: 'smooth',
  });

  // Verify the highlighted sentence actually sits near the vertical centre of the viewport.
  await expect
    .poll(async () => {
      const box = await activeSentence.boundingBox();
      if (!box) return 9999;
      const sentenceCenter = box.y + box.height / 2;
      return Math.abs(sentenceCenter - 320);
    })
    .toBeLessThan(120);

  // Enable reduced motion and advance to the next sentence: scrollIntoView switches to behavior: "auto".
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await page.evaluate(() => window.__speechMock!.finishCurrent());
  await expect(activeSentence).toHaveText(
    'Sentence two of paragraph 6 carries the argument forward with clear cadence.',
  );

  const reducedState = await page.evaluate(() => window.__speechMock!.state);
  expect(reducedState.scrollCalls.at(-1)).toEqual({
    text: 'Sentence two of paragraph 6 carries the argument forward with clear cadence.',
    block: 'center',
    behavior: 'auto',
  });
});

test('operates fully by keyboard, protects form inputs, and reads headings, body, and notes in order across unit boundaries', async ({
  page,
  request,
}) => {
  const { unitId } = await resolveReadingUnit(request);
  await installSpeechMock(page);

  await page.route(`**/api/ui/units/${encodeURIComponent(unitId)}*`, async (route) => {
    const response = await route.fetch();
    const body = (await response.json()) as { data: { reading: Record<string, unknown> } };
    body.data.reading.blocks = [
      { id: 'h-1', kind: 'heading', role: 'body', heading_depth: 2, text: 'A gathering' },
      {
        id: 'p-1',
        kind: 'paragraph',
        role: 'body',
        text: 'Copper birds gather beside the river. A thread connects their stories.',
      },
      {
        id: 'n-1',
        kind: 'note',
        role: 'note',
        text: 'A verified source note belongs after the main text.',
      },
    ];
    await route.fulfill({ response, json: body });
  });

  await page.goto(`/units/${unitId}`);

  // Permanently mounted live region exists before any interaction.
  const readAloudRegion = page.getByRole('region', { name: 'Read aloud' });
  const liveStatus = readAloudRegion.getByRole('status');
  await expect(liveStatus).toHaveCount(1);
  await expect(liveStatus).toHaveText('');

  // Start with Alt+Shift+P, pause, verify input guard, resume, and advance through headings -> body -> Source notes -> note.
  await page.keyboard.press('Alt+Shift+KeyP');
  await expect(liveStatus).toContainText('Reading aloud from heading: A gathering');

  await page.keyboard.press('Alt+Shift+KeyP');
  await expect(liveStatus).toContainText('Read-aloud paused');

  // Keyboard shortcut inside textarea must not resume read-aloud.
  const notesField = page.getByLabel(/Your note/i);
  await notesField.focus();
  await page.keyboard.press('Alt+Shift+KeyP');
  await expect(liveStatus).toContainText('Read-aloud paused');

  // Focus back to Read aloud primary button and resume via keyboard.
  const resumeButton = readAloudRegion.getByRole('button', { name: 'Resume' });
  await resumeButton.focus();
  await page.keyboard.press('Enter');
  await expect(liveStatus).toContainText('Read-aloud resumed');

  // Step naturally through every sentence to reach the unit boundary.
  for (let i = 0; i < 5; i += 1) {
    await page.evaluate(() => window.__speechMock!.finishCurrent());
  }

  const spokenTexts = await page.evaluate(() =>
    window.__speechMock!.state.spoken.map((entry) => entry.text),
  );
  expect(spokenTexts).toEqual([
    'A gathering',
    'Copper birds gather beside the river.',
    'A thread connects their stories.',
    'Source notes',
    'A verified source note belongs after the main text.',
  ]);

  // Unit boundary announces cleanly and exposes explicit next-unit action.
  await expect(page.locator('[data-read-aloud-active="true"]')).toHaveCount(0);
  await expect(liveStatus).toContainText(
    'End of reading unit: A gathering. Next reading unit available: Another chapter.',
  );
  const nextUnitLink = page.getByRole('link', { name: 'Open next unit: Another chapter' });
  await expect(nextUnitLink).toBeVisible();
  await expect(nextUnitLink).toHaveAttribute('href', /\/units\//);

  // Restart via boundary button (focus shifts cleanly to Pause), then navigate to the next unit while playing.
  const restartButton = page.getByRole('button', { name: 'Read again from start' });
  await restartButton.focus();
  await page.keyboard.press('Enter');
  await expect(readAloudRegion.getByRole('button', { name: 'Pause' })).toBeFocused();

  const cancelsBeforeNav = await page.evaluate(() => window.__speechMock!.state.cancelCount);
  await page.getByRole('link', { name: /Another chapter →/ }).click();
  await expect(page.getByRole('heading', { level: 1, name: 'Another chapter' })).toBeVisible();
  const cancelsAfterNav = await page.evaluate(() => window.__speechMock!.state.cancelCount);
  expect(cancelsAfterNav).toBeGreaterThan(cancelsBeforeNav);
  await expect(page.getByRole('region', { name: 'Read aloud' }).getByRole('status')).toHaveText('');
});

test('uses local system voices by default and disables/refuses cloud voices for local-only sources', async ({
  page,
  request,
}) => {
  const { unitId } = await resolveReadingUnit(request);
  await installSpeechMock(page);

  // Seed a previously saved cloud voice preference before loading a local-only source.
  await page.addInitScript(() => {
    localStorage.setItem(
      'reading-room-read-aloud',
      JSON.stringify({
        rate: 1.25,
        voiceURI: 'cloud.aria',
        allowCloudVoices: true,
        includeNotes: true,
      }),
    );
  });

  await page.route(`**/api/ui/units/${encodeURIComponent(unitId)}*`, async (route) => {
    const response = await route.fetch();
    const body = (await response.json()) as {
      data: { reading: { work: Record<string, unknown> } };
    };
    body.data.reading.work.ai_processing_permission = {
      permission: 'local_only',
      is_local_only: true,
      reason: 'Synthetic institutional license prohibits external processing.',
    };
    await route.fulfill({ response, json: body });
  });

  await page.goto(`/units/${unitId}`);
  await expect(page.getByText('Local voices only')).toBeVisible();

  await page.getByRole('button', { name: 'Read-aloud options' }).click();
  const cloudCheckbox = page.getByRole('checkbox', { name: /Allow cloud voices/i });
  await expect(cloudCheckbox).toBeDisabled();
  await expect(cloudCheckbox).not.toBeChecked();

  const cloudOptionDisabled = await page
    .getByLabel('Voice', { exact: true })
    .locator('option', { hasText: 'Cloud Aria' })
    .isDisabled();
  expect(cloudOptionDisabled).toBe(true);

  // Starting read-aloud falls back cleanly to a local system voice and never invokes the cloud voice.
  await page.getByRole('button', { name: 'Read aloud', exact: true }).click();
  const spokenAfterStart = await page.evaluate(() => window.__speechMock!.state.spoken);
  expect(spokenAfterStart).toHaveLength(1);
  expect(spokenAfterStart[0].localService).toBe(true);
  expect(spokenAfterStart[0].voiceURI).toBe('local.daniel');
  expect(spokenAfterStart[0].rate).toBe(1.25);

  // When only cloud voices are available on a local-only source, speaking is refused outright.
  await page.getByRole('button', { name: 'Stop', exact: true }).click();
  await page.evaluate(() => {
    window.__speechMock!.setVoices([
      {
        voiceURI: 'cloud.aria',
        name: 'Cloud Aria',
        lang: 'en-US',
        localService: false,
        default: true,
      },
    ]);
  });
  await page.getByRole('button', { name: 'Read aloud', exact: true }).click();
  const spokenAfterCloudOnly = await page.evaluate(() => window.__speechMock!.state.spoken);
  expect(spokenAfterCloudOnly).toHaveLength(1);
  await expect(page.getByRole('region', { name: 'Read aloud' }).getByRole('status')).toContainText(
    'Cloud voices are disabled for this local-only source',
  );
});

test('active highlight contrast, axe checks, 2.7x zoom reflow, and print hiding pass across themes', async ({
  page,
  request,
}) => {
  const { unitId, hit } = await resolveReadingUnit(request);
  await installSpeechMock(page);

  for (const [theme, minTextRatio] of [
    ['paper', 4.5],
    ['dark', 4.5],
    ['high-contrast', 7.0],
  ] as const) {
    await page.goto(`/units/${unitId}`);
    await page.getByLabel('Appearance').selectOption(theme);
    await expect(page.locator('html')).toHaveAttribute('data-theme', theme);
    await page.getByRole('button', { name: 'Read aloud', exact: true }).click();
    await expect(page.locator('[data-read-aloud-active="true"]')).toBeVisible();
    await page.getByRole('button', { name: 'Read-aloud options' }).click();

    const contrast = await measureRenderedContrast(page, [
      '.read-aloud-sentence',
      '.read-aloud-primary',
      '.read-aloud-button',
      '.block-read-trigger',
    ]);
    for (const item of contrast) {
      expect(item.found, `${theme}: missing ${item.selector}`).toBe(true);
      expect(
        item.textRatio,
        `${theme}: ${item.selector} (${item.color} on ${item.background})`,
      ).toBeGreaterThanOrEqual(minTextRatio);
    }

    const axe = await new AxeBuilder({ page })
      .withTags(['wcag2a', 'wcag2aa', 'wcag21aa'])
      .analyze();
    expect(
      axe.violations.map((v) => `${v.id}: ${v.description}`),
      `axe violations with active read-aloud in ${theme}`,
    ).toEqual([]);
  }

  // Verify 2.7x zoom-equivalent narrow viewports with 270% text size and open read-aloud options.
  await page.goto(`/units/${unitId}`);
  await page.getByLabel('Appearance').selectOption('dark');
  await page.getByRole('button', { name: 'Display options' }).click();
  await page.getByLabel('Text size', { exact: true }).selectOption('270');
  await page.getByRole('button', { name: 'Hide display options' }).click();
  await page.getByRole('button', { name: 'Read aloud', exact: true }).click();
  await page.getByRole('button', { name: 'Read-aloud options' }).click();

  for (const width of [540, 474, 320]) {
    await page.setViewportSize({ width, height: 900 });
    const overflow = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      clientWidth: document.documentElement.clientWidth,
    }));
    expect(overflow.scrollWidth, `read-aloud unit overflow at ${width}px`).toBeLessThanOrEqual(
      overflow.clientWidth,
    );
  }

  // Print media hides read-aloud controls, per-paragraph triggers, and sentence highlight chrome.
  await page.emulateMedia({ media: 'print' });
  await expect(page.locator('.read-aloud-controls')).toBeHidden();
  await expect(page.locator('.block-read-trigger').first()).toBeHidden();
  const printHighlight = await page.locator('.read-aloud-sentence').evaluate((el) => {
    const style = getComputedStyle(el);
    return {
      bg: style.backgroundColor,
      borderBottomWidth: style.borderBottomWidth,
      color: style.color,
    };
  });
  expect(printHighlight.bg).toBe('rgba(0, 0, 0, 0)');
  expect(printHighlight.borderBottomWidth).toBe('0px');
  expect(printHighlight.color).toBe('rgb(0, 0, 0)');

  // Passage route also supports read-aloud with zero overflow at 2.7x narrow width.
  await page.emulateMedia({ media: 'screen' });
  await page.setViewportSize({ width: 474, height: 900 });
  await page.goto(`/read/${hit.id}`);
  await page.getByRole('button', { name: 'Read aloud', exact: true }).click();
  await expect(page.locator('[data-read-aloud-active="true"]')).toBeVisible();
  const passageOverflow = await page.evaluate(() => ({
    scrollWidth: document.documentElement.scrollWidth,
    clientWidth: document.documentElement.clientWidth,
  }));
  expect(passageOverflow.scrollWidth).toBeLessThanOrEqual(passageOverflow.clientWidth);
});
