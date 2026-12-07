import { expect, test, type Page } from '@playwright/test';
import AxeBuilder from '@axe-core/playwright';

async function measureContrast(page: Page, selectors: string[]) {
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
      };
    });
  }, selectors);
}

function originHeaders(baseURL: string | undefined): Record<string, string> {
  return { Origin: baseURL || `http://127.0.0.1:${process.env.READING_ROOM_TEST_PORT || '18767'}` };
}

test.beforeEach(async ({ request, baseURL }) => {
  const headers = originHeaders(baseURL);
  expect(
    (await request.post('/__testing/assistant', { headers, data: { reset: true } })).ok(),
  ).toBe(true);
  expect(
    (await request.post('/__testing/welcome', { headers, data: { mode: 'reset' } })).ok(),
  ).toBe(true);
});

test.afterEach(async ({ request, baseURL }) => {
  const headers = originHeaders(baseURL);
  expect(
    (await request.post('/__testing/welcome', { headers, data: { mode: 'reset' } })).ok(),
  ).toBe(true);
});

test('first run auto-opens welcome, supports keyboard step navigation, demo library, and AI settings link without enabling paid features', async ({
  page,
  request,
  baseURL,
}) => {
  const remoteRequests: string[] = [];
  const policyErrors: string[] = [];
  page.on('request', (req) => {
    const url = req.url();
    if (!url.startsWith('http://127.0.0.1:') && !url.startsWith('http://localhost:')) {
      remoteRequests.push(url);
    }
  });
  page.on('console', (msg) => {
    if (/Content Security|Refused to/.test(msg.text())) policyErrors.push(msg.text());
  });

  expect(
    (
      await request.post('/__testing/welcome', {
        headers: originHeaders(baseURL),
        data: { mode: 'fresh' },
      })
    ).ok(),
  ).toBe(true);

  await page.goto('/');
  await expect(page).toHaveURL(/\/welcome$/);
  await expect(
    page.getByRole('heading', { level: 1, name: 'Welcome to The Reading Room' }),
  ).toBeVisible();
  await expect(
    page.getByRole('heading', { level: 2, name: /Step 1 of 5: Choose your books folder/i }),
  ).toBeVisible();

  // Confirm folder via keyboard activation -> advances to Step 2 and focuses Step 2 heading.
  const confirmBtn = page.getByRole('button', { name: 'Confirm this folder and continue' });
  await confirmBtn.focus();
  await page.keyboard.press('Enter');

  const step2Heading = page.getByRole('heading', {
    level: 2,
    name: /Step 2 of 5: Pick a theme and text size/i,
  });
  await expect(step2Heading).toBeVisible();
  await expect(step2Heading).toBeFocused();
  await expect(page.locator('.welcome-status')).toContainText(/Step 2 of 5/i);

  // Pick Dark theme and 150% text size.
  await page.getByRole('radio', { name: 'Dark', exact: true }).check();
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'dark');
  await page.getByLabel('Text size', { exact: true }).selectOption('150');
  await expect(page.locator('html')).toHaveAttribute('data-reader-scale', '150');

  // Step 2 -> Step 3 (Tour of main places).
  await page.getByRole('button', { name: 'Next: Tour the main places' }).click();
  const step3Heading = page.getByRole('heading', {
    level: 2,
    name: /Step 3 of 5: Tour the main places/i,
  });
  await expect(step3Heading).toBeVisible();
  await expect(step3Heading).toBeFocused();
  await expect(page.getByRole('heading', { level: 3, name: /1\. Library/i })).toBeVisible();
  await expect(page.getByRole('heading', { level: 3, name: /2\. Projects/i })).toBeVisible();
  await expect(page.getByRole('heading', { level: 3, name: /3\. Chat/i })).toBeVisible();
  await expect(
    page.getByRole('heading', { level: 3, name: /4\. Check & Proofread Studio/i }),
  ).toBeVisible();
  await expect(
    page.getByRole('heading', { level: 3, name: /5\. Finish and submit/i }),
  ).toBeVisible();

  // Step 3 -> Step 4 (Try the demo library).
  await page.getByRole('button', { name: 'Next: Try the demo library' }).click();
  const step4Heading = page.getByRole('heading', {
    level: 2,
    name: /Step 4 of 5: Try the demo library/i,
  });
  await expect(step4Heading).toBeVisible();
  await expect(step4Heading).toBeFocused();
  await expect(page.getByText('The River and the Thread')).toBeVisible();

  await page.getByRole('button', { name: 'Try “copper birds”' }).click();
  await expect(page.getByText(/Copper birds gather beside the river/i)).toBeVisible();
  await page.getByRole('button', { name: 'Read in context' }).click();
  await expect(page.getByText(/Reading in context: The River and the Thread/i)).toBeVisible();
  await page.getByRole('button', { name: 'Inspect citation draft' }).click();
  await expect(page.getByText(/Citation draft \(Chicago notes and bibliography\)/i)).toBeVisible();

  // Step 4 -> Step 5 (Optional AI assistant).
  await page.getByRole('button', { name: 'Next: Optional AI assistant' }).click();
  const step5Heading = page.getByRole('heading', {
    level: 2,
    name: /Step 5 of 5: Set up the AI assistant/i,
  });
  await expect(step5Heading).toBeVisible();
  await expect(step5Heading).toBeFocused();
  await expect(
    page.getByText(/No step in this welcome tour turns on paid features/i),
  ).toBeVisible();

  // Clicking "Set up the AI assistant" opens AI assistant settings with AI still off.
  await page.getByRole('button', { name: 'Set up the AI assistant' }).click();
  await expect(page).toHaveURL(/\/settings\/ai$/);
  await expect(page.getByRole('heading', { level: 1, name: /AI assistant/i })).toBeVisible();

  // Verify backend paid features stayed off and welcome never reopens unprompted on /.
  const aiResp = await request.get('/api/ui/settings/ai');
  expect(aiResp.ok()).toBe(true);
  const aiPayload = (await aiResp.json()) as { data: { assistant: { enabled: boolean } } };
  expect(aiPayload.data.assistant.enabled).toBe(false);

  await page.goto('/');
  await expect(page).toHaveURL(/\/$/);
  await expect(page.getByRole('heading', { name: 'Find a thread.' })).toBeVisible();

  expect(remoteRequests).toEqual([]);
  expect(policyErrors).toEqual([]);
});

test('skip persists permanently, resume restores saved step across reload, and Help reopens without re-arming auto-open', async ({
  page,
  request,
  baseURL,
}) => {
  // 1. Resume test: start first run, advance to Step 3, navigate away via Step 3 link and return via Help
  //    (verifies /welcome React Query cache updates on step save), and also reload / to confirm persistence.
  expect(
    (
      await request.post('/__testing/welcome', {
        headers: originHeaders(baseURL),
        data: { mode: 'fresh' },
      })
    ).ok(),
  ).toBe(true);
  await page.goto('/');
  await expect(page).toHaveURL(/\/welcome$/);
  await page.getByRole('button', { name: /Step 3 of 5/i }).click();
  await expect(
    page.getByRole('heading', { level: 2, name: /Step 3 of 5: Tour the main places/i }),
  ).toBeVisible();

  await page.getByRole('link', { name: 'Open The shelves' }).click();
  await expect(page).toHaveURL(/\/books$/);
  await page
    .getByRole('navigation', { name: 'Main navigation' })
    .getByRole('link', { name: 'Help' })
    .click();
  await expect(page).toHaveURL(/\/help$/);
  await page.getByRole('link', { name: 'Resume welcome tour' }).click();
  await expect(page).toHaveURL(/\/welcome$/);
  await expect(
    page.getByRole('heading', { level: 2, name: /Step 3 of 5: Tour the main places/i }),
  ).toBeVisible();

  await page.goto('/');
  await expect(page).toHaveURL(/\/welcome$/);
  await expect(
    page.getByRole('heading', { level: 2, name: /Step 3 of 5: Tour the main places/i }),
  ).toBeVisible();

  // 2. Skip test: skip welcome -> lands on Search and never reappears unprompted.
  await page.getByRole('button', { name: 'Skip welcome' }).click();
  await expect(page).toHaveURL(/\/$/);
  await expect(page.getByRole('heading', { name: 'Find a thread.' })).toBeVisible();

  await page.reload();
  await expect(page).toHaveURL(/\/$/);
  await expect(page.getByRole('heading', { name: 'Find a thread.' })).toBeVisible();

  // 3. Reopen from Help: opens Step 1 cleanly and never re-arms auto-open on /.
  await page
    .getByRole('navigation', { name: 'Main navigation' })
    .getByRole('link', { name: 'Help' })
    .click();
  await expect(page).toHaveURL(/\/help$/);
  await expect(page.getByRole('heading', { level: 1, name: 'Help' })).toBeVisible();

  await page.getByRole('link', { name: 'Reopen welcome tour' }).click();
  await expect(page).toHaveURL(/\/welcome\?reopen=1$/);
  await expect(
    page.getByRole('heading', { level: 2, name: /Step 1 of 5: Choose your books folder/i }),
  ).toBeVisible();
  await expect(page.getByText(/Reopened from Help/i)).toBeVisible();

  // Step forward inside reopened tour, then reload / -> must stay on Search.
  await page.getByRole('button', { name: 'Next: Pick a theme and text size' }).click();
  await expect(
    page.getByRole('heading', { level: 2, name: /Step 2 of 5: Pick a theme and text size/i }),
  ).toBeVisible();

  await page.goto('/');
  await expect(page).toHaveURL(/\/$/);
  await expect(page.getByRole('heading', { name: 'Find a thread.' })).toBeVisible();
});

test('welcome and Help respect Paper, Dark, and High-contrast themes, 200-300% Zoom reflow, reduced motion, and WCAG automated checks', async ({
  page,
}) => {
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await page.goto('/welcome?reopen=1');
  await expect(
    page.getByRole('heading', { level: 1, name: 'Welcome to The Reading Room' }),
  ).toBeVisible();

  // Verify reduced motion computed styles.
  const reducedMotionStyles = await page.evaluate(() => {
    const htmlStyle = getComputedStyle(document.documentElement);
    const panel = document.querySelector('.welcome-step-panel');
    const panelStyle = panel ? getComputedStyle(panel) : null;
    return {
      scrollBehavior: htmlStyle.scrollBehavior,
      animationName: panelStyle?.animationName ?? 'none',
      transitionDuration: panelStyle?.transitionDuration ?? '0s',
    };
  });
  expect(reducedMotionStyles.scrollBehavior).toBe('auto');
  expect(reducedMotionStyles.animationName).toBe('none');
  expect(reducedMotionStyles.transitionDuration).toBe('0s');

  // Check Paper, Dark, and High-contrast themes with Axe + rendered contrast on Step 2.
  await page.getByRole('button', { name: /Step 2 of 5/i }).click();
  for (const theme of ['paper', 'dark', 'high-contrast'] as const) {
    await page.getByLabel('Appearance').selectOption(theme);
    await expect(page.locator('html')).toHaveAttribute('data-theme', theme);
    const axe = await new AxeBuilder({ page })
      .withTags(['wcag2a', 'wcag2aa', 'wcag21aa'])
      .analyze();
    expect(
      axe.violations.map((v) => `${v.id}: ${v.description}`),
      `welcome theme=${theme}`,
    ).toEqual([]);

    const contrast = await measureContrast(page, [
      '.welcome-step-panel h2',
      '.welcome-preview-sample',
      '.welcome-step-button.is-current .welcome-step-label',
    ]);
    for (const item of contrast) {
      expect(item.found, `${theme} ${item.selector}`).toBe(true);
      expect(item.textRatio, `${theme} ${item.selector}`).toBeGreaterThanOrEqual(4.5);
    }
  }

  // Check 200% and 300% Zoom reflow across all 5 Welcome steps and Help (320px/427px/640px & 200%/300% text scaling).
  for (const stepNum of [1, 2, 3, 4, 5] as const) {
    await page.getByRole('button', { name: new RegExp(`Step ${stepNum} of 5`, 'i') }).click();
    await page.setViewportSize({ width: 640, height: 900 });
    await page.evaluate(() => {
      document.documentElement.style.fontSize = '200%';
    });
    expect(
      await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth),
      `welcome step ${stepNum} 200% zoom reflow`,
    ).toBe(true);

    // 300% browser zoom on 1280px screen (427px CSS viewport) + WCAG 320px narrow reflow.
    await page.setViewportSize({ width: 427, height: 900 });
    await page.evaluate(() => {
      document.documentElement.style.fontSize = '112.5%';
    });
    expect(
      await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth),
      `welcome step ${stepNum} 300% viewport reflow`,
    ).toBe(true);

    // 300% font scaling at desktop viewport width.
    await page.setViewportSize({ width: 1280, height: 900 });
    await page.evaluate(() => {
      document.documentElement.style.fontSize = '300%';
    });
    expect(
      await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth),
      `welcome step ${stepNum} 300% font-scale reflow`,
    ).toBe(true);

    // Keyboard step navigation at 300% viewport width must keep the focused step heading inside the viewport.
    if (stepNum < 5) {
      await page.setViewportSize({ width: 427, height: 900 });
      await page.evaluate(() => {
        document.documentElement.style.fontSize = '112.5%';
      });
      const nextBtn = page.getByRole('button', {
        name: new RegExp(`Step ${stepNum + 1} of 5`, 'i'),
      });
      await nextBtn.focus();
      await page.keyboard.press('Enter');
      const nextHeading = page.getByRole('heading', {
        level: 2,
        name: new RegExp(`Step ${stepNum + 1} of 5:`, 'i'),
      });
      await expect(nextHeading).toBeFocused();
      const box = await page.evaluate(() => {
        const el = document.activeElement;
        if (!el) return null;
        const rect = el.getBoundingClientRect();
        return {
          tag: el.tagName,
          top: rect.top,
          bottom: rect.bottom,
          innerHeight: window.innerHeight,
        };
      });
      expect(box, `step ${stepNum + 1} focused heading box`).not.toBeNull();
      expect(box?.tag).toBe('H2');
      expect(box?.top ?? -1, `step ${stepNum + 1} heading top >= 0`).toBeGreaterThanOrEqual(0);
      expect(
        box?.bottom ?? Number.POSITIVE_INFINITY,
        `step ${stepNum + 1} heading bottom <= viewport height`,
      ).toBeLessThanOrEqual(box?.innerHeight ?? 0);
    }
  }

  await page.goto('/help');
  await expect(page.getByRole('heading', { level: 1, name: 'Help' })).toBeVisible();
  await page.setViewportSize({ width: 640, height: 900 });
  await page.evaluate(() => {
    document.documentElement.style.fontSize = '200%';
  });
  expect(
    await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth),
    'help 200% zoom reflow',
  ).toBe(true);
  await page.setViewportSize({ width: 427, height: 900 });
  await page.evaluate(() => {
    document.documentElement.style.fontSize = '112.5%';
  });
  expect(
    await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth),
    'help 300% viewport reflow',
  ).toBe(true);

  const helpAxe = await new AxeBuilder({ page })
    .withTags(['wcag2a', 'wcag2aa', 'wcag21aa'])
    .analyze();
  expect(helpAxe.violations.map((v) => `${v.id}: ${v.description}`)).toEqual([]);
});
