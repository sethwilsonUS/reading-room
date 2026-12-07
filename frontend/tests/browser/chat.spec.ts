import { expect, test } from '@playwright/test';
import AxeBuilder from '@axe-core/playwright';

const RESTRICTED_QUOTE =
  'Velvet lanterns drift slowly across the quiet northern canal before dawn breaks.';

test('Private chat: sending, all-at-once vs streaming, Stop, Select reply, shortcuts, level switcher, outgoing check, budget pause, rename/delete confirmation, Axe 3 themes, and Zoom reflow', async ({
  page,
  request,
  baseURL,
}) => {
  const origin = new URL(baseURL ?? 'http://127.0.0.1:18767').origin;
  const LOCAL_ORIGIN_HEADERS = { Origin: origin };
  const cspOrConsoleErrors: string[] = [];
  page.on('console', (message) => {
    if (/Content Security|Refused to|Uncaught/.test(message.text())) {
      cspOrConsoleErrors.push(message.text());
    }
  });
  page.on('pageerror', (err) => cspOrConsoleErrors.push(err.message));

  const initResp = await request.post('/__testing/assistant', {
    headers: LOCAL_ORIGIN_HEADERS,
    data: { mode: 'ok', reset: true, enable_ready: true, monthly_usd: '10' },
  });
  expect(initResp.ok()).toBe(true);

  await page.goto('/');
  await page.getByRole('link', { name: 'Chat', exact: true }).click();
  await expect(page).toHaveURL(/\/chat$/);
  await expect(page.getByRole('heading', { level: 1, name: 'Private chat' })).toBeVisible();

  // Defaults: full-page layout and all-at-once replies; Careful cost note visible.
  await expect(page.getByLabel('Page layout')).toHaveValue('full-page');
  await expect(page.getByLabel('Reply delivery')).toHaveValue('all-at-once');
  await expect(page.locator('.chat-control-note')).toContainText(/about 4× the cost per message/i);

  // 1. Send a message all-at-once (default); verify headed turns, metadata, status, and Select reply.
  const composer = page.getByLabel('Message', { exact: true });
  await composer.fill('Outline two themes in synthetic river folklore.');
  await page.getByRole('button', { name: 'Send' }).click();

  await expect(page.getByText('Synthetic reply paragraph one.')).toBeVisible();
  await expect(page.getByText('Synthetic reply paragraph two.')).toBeVisible();
  await expect(page.getByRole('status')).toContainText('Assistant replied.');
  await expect(page.locator('.chat-turn--user h3').first()).toContainText(/^You,/);
  await expect(page.locator('.chat-turn--assistant h3').first()).toContainText(
    /^Assistant, Everyday,/,
  );
  await expect(page.locator('.chat-turn--assistant .chat-turn-meta').first()).toContainText(
    /gpt-6\.2-sol.*reading-room-base-v3/,
  );

  // Select reply programmatically selects the full reply text for Option+Esc Speak Selection.
  await page
    .getByRole('button', { name: /Select reply:/i })
    .first()
    .click();
  const selectedText = await page.evaluate(() => window.getSelection()?.toString() ?? '');
  expect(selectedText).toContain('Synthetic reply paragraph one.');
  expect(selectedText).toContain('Synthetic reply paragraph two.');
  await expect(page.getByRole('status')).toContainText(/Reply selected\. Press Option\+Escape/i);

  // Verify text is selectable (not user-select: none).
  const userSelect = await page
    .locator('.chat-turn--assistant .chat-turn-body')
    .first()
    .evaluate((el) => getComputedStyle(el).userSelect);
  expect(userSelect).not.toBe('none');

  // 2. Non-VoiceOver keyboard shortcuts: Alt+Shift+L, Alt+Shift+ArrowUp, Alt+Shift+M.
  await page.keyboard.press('Alt+Shift+KeyL');
  const latestFocusedText = await page.evaluate(() => document.activeElement?.textContent ?? '');
  expect(latestFocusedText).toMatch(/^Assistant, Everyday,/);

  await page.keyboard.press('Alt+Shift+ArrowUp');
  const prevFocusedText = await page.evaluate(() => document.activeElement?.textContent ?? '');
  expect(prevFocusedText).toMatch(/^You,/);

  await page.keyboard.press('Alt+Shift+KeyM');
  await expect(composer).toBeFocused();

  // 3. Per-chat level switcher to Careful + layout toggle to side-by-side.
  await page.getByLabel('Model level for this chat').selectOption('careful');
  await expect(page.getByRole('status')).toContainText(/Switched this chat to Careful/i);
  await page.getByLabel('Page layout').selectOption('side-by-side');
  await expect(page.locator('.chat-workspace-grid--split')).toBeVisible();

  await composer.fill('Now examine the same theme carefully.');
  await page.getByRole('button', { name: 'Send' }).click();
  await expect(page.locator('.chat-turn--assistant h3').nth(1)).toContainText(
    /^Assistant, Careful,/,
  );
  await expect(page.locator('.chat-turn--assistant .chat-turn-meta').nth(1)).toContainText(
    /gpt-6\.2-astra/,
  );

  // Switch back to full-page default before streaming & reflow checks.
  await page.getByLabel('Page layout').selectOption('full-page');

  // 4. Opt-in streaming + Stop mid-stream with synchronized fake provider hold.
  expect(
    (
      await request.post('/__testing/assistant', {
        headers: LOCAL_ORIGIN_HEADERS,
        data: {
          mode: 'ok',
          stream_chunks: ['Opening streamed sentence. ', 'Second sentence held for Stop.'],
          hold_after_first_chunk: true,
        },
      })
    ).ok(),
  ).toBe(true);

  await page.getByLabel('Reply delivery').selectOption('stream');
  await composer.fill('Stream a long answer that I will stop.');
  await page.getByRole('button', { name: 'Send' }).click();

  // Synchronize with backend hold before triggering Stop.
  await expect
    .poll(async () => {
      const st = await request.get('/__testing/assistant/state');
      return (await st.json()).stream_held;
    })
    .toBe(true);
  await expect(page.locator('.chat-turn--streaming')).toContainText('Opening streamed sentence.');
  await expect(page.locator('.chat-progress-bar')).toBeVisible();
  // Live region never announces streaming fragments.
  await expect(page.getByRole('status')).not.toContainText('Opening streamed sentence.');

  await page.getByRole('button', { name: 'Stop' }).click();
  await expect(page.getByRole('status')).toContainText(/Stopped early/i);
  await expect(page.locator('.chat-turn--stopped')).toContainText('Opening streamed sentence.');

  // Release streaming hold mode and return to all-at-once for remaining checks.
  expect(
    (
      await request.post('/__testing/assistant', {
        headers: LOCAL_ORIGIN_HEADERS,
        data: {
          mode: 'ok',
          hold_after_first_chunk: false,
          stream_chunks: [],
          reply_text: 'Reflecting on [Quotation 1, kept on this computer] cleanly.',
        },
      })
    ).ok(),
  ).toBe(true);
  await page.getByLabel('Reply delivery').selectOption('all-at-once');

  // 5. Outgoing-text check on Local only quotation: Withhold or Remove only, ZERO "Send anyway".
  await composer.fill(`Please analyze this quote: "${RESTRICTED_QUOTE}"`);
  await page.getByRole('button', { name: 'Send' }).click();

  await expect(
    page.getByRole('heading', { level: 2, name: /Local only text detected/i }),
  ).toBeVisible();
  await expect(page.locator('.chat-outgoing-prompt')).toContainText('Quiet Canal Notes');
  await expect(page.getByRole('button', { name: /send anyway/i })).toHaveCount(0);

  // Verify Axe passes while the outgoing-check prompt is open.
  const promptAxe = await new AxeBuilder({ page })
    .withTags(['wcag2a', 'wcag2aa', 'wcag21aa'])
    .analyze();
  expect(
    promptAxe.violations.map((v) => `${v.id}: ${v.description}`),
    'outgoing prompt axe',
  ).toEqual([]);

  await page.getByRole('button', { name: 'Withhold matched quotations and send' }).click();
  await expect(page.getByRole('status')).toContainText('Assistant replied.');

  // Verify restricted wording NEVER reached the fake provider!
  const providerState = await (await request.get('/__testing/assistant/state')).json();
  for (const sentMsg of providerState.last_request_messages as string[]) {
    expect(sentMsg).not.toContain('Velvet lanterns drift slowly');
  }
  expect(
    (providerState.last_request_messages as string[]).some((m) =>
      m.includes('[Quotation 1, kept on this computer]'),
    ),
  ).toBe(true);

  // Also test "Remove matched text and send" on a second outgoing-check prompt.
  await composer.fill(`Discuss dawn imagery without this line: ${RESTRICTED_QUOTE}`);
  await page.getByRole('button', { name: 'Send' }).click();
  await expect(
    page.getByRole('heading', { level: 2, name: /Local only text detected/i }),
  ).toBeVisible();
  await page.getByRole('button', { name: 'Remove matched text and send' }).click();
  await expect(page.getByRole('status')).toContainText('Assistant replied.');
  const providerStateAfterRemove = await (await request.get('/__testing/assistant/state')).json();
  for (const sentMsg of providerStateAfterRemove.last_request_messages as string[]) {
    expect(sentMsg).not.toContain('Velvet lanterns drift slowly');
  }

  // 6. Axe WCAG 2.1 AA across Paper, Dark, and High contrast themes!
  for (const theme of ['paper', 'dark', 'high-contrast']) {
    await page.getByLabel('Appearance').selectOption(theme);
    const axe = await new AxeBuilder({ page })
      .withTags(['wcag2a', 'wcag2aa', 'wcag21aa'])
      .analyze();
    expect(
      axe.violations.map((v) => `${v.id}: ${v.description}`),
      `chat theme ${theme}`,
    ).toEqual([]);
  }
  await page.getByLabel('Appearance').selectOption('system');

  // 7. Zoom reflow (~2.7x–4x: 426px and 320px viewports) with zero horizontal overflow.
  for (const width of [426, 320]) {
    await page.setViewportSize({ width, height: 800 });
    const overflow = await page.evaluate(
      () => document.documentElement.scrollWidth > document.documentElement.clientWidth,
    );
    expect(overflow, `horizontal overflow at ${width}px`).toBe(false);
  }
  await page.setViewportSize({ width: 1280, height: 900 });

  // 8. Print media hides composer and controls cleanly.
  await page.emulateMedia({ media: 'print' });
  await expect(page.locator('.chat-composer-section')).toBeHidden();
  await expect(page.locator('.chat-turn--assistant').first()).toBeVisible();
  await page.emulateMedia({ media: 'screen' });

  // 9. Budget limit pause and inline raise recovery.
  expect(
    (
      await request.post('/__testing/assistant', {
        headers: LOCAL_ORIGIN_HEADERS,
        data: { record_spend_usd: '10.00' },
      })
    ).ok(),
  ).toBe(true);
  await composer.fill('This send should hit the monthly limit.');
  await page.getByRole('button', { name: 'Send' }).click();
  await expect(page.getByRole('alert')).toContainText(/paused/i);
  await expect(page.locator('.ai-meter-paused')).toBeVisible();

  await page.getByRole('button', { name: /Raise this month's limit by \$5/i }).click();
  await expect(page.getByRole('status')).toContainText(/Raised this month's AI assistant limit/i);
  await page.getByRole('button', { name: 'Send' }).click();
  await expect(page.getByRole('status')).toContainText('Assistant replied.');

  // 10. Rename private chat (persists across reload) and Delete after explicit confirmation.
  const listSummary = page.locator('.chat-list-disclosure > summary');
  const isOpen = await page
    .locator('.chat-list-disclosure')
    .evaluate((el) => (el as HTMLDetailsElement).open);
  if (!isOpen) {
    await listSummary.click();
  }
  await page
    .getByRole('button', { name: /^Rename /i })
    .first()
    .click();
  await page.getByLabel('New chat title').fill('Renamed Playwright Chat');
  await page.getByRole('button', { name: 'Save name' }).click();
  await expect(
    page.getByRole('heading', { level: 2, name: 'Renamed Playwright Chat' }),
  ).toBeVisible();

  await page.reload();
  await expect(
    page.getByRole('heading', { level: 2, name: 'Renamed Playwright Chat' }),
  ).toBeVisible();

  // Delete requires confirmation: Cancel preserves chat, Confirm delete removes it.
  await page.getByRole('button', { name: 'Delete Renamed Playwright Chat' }).click();
  await expect(page.getByText(/Delete private chat “Renamed Playwright Chat”\?/i)).toBeVisible();
  await page.getByRole('button', { name: 'Cancel' }).click();
  await expect(
    page.getByRole('heading', { level: 2, name: 'Renamed Playwright Chat' }),
  ).toBeVisible();

  await page.getByRole('button', { name: 'Delete Renamed Playwright Chat' }).click();
  await page.getByRole('button', { name: 'Confirm delete' }).click();
  await expect(page.getByRole('status')).toContainText(
    /Deleted private chat “Renamed Playwright Chat”/i,
  );
  await expect(page.getByText(/No saved private chats yet/i)).toBeVisible();

  // Clean up test state so other specs start clean.
  expect(
    (
      await request.post('/__testing/assistant', {
        headers: LOCAL_ORIGIN_HEADERS,
        data: { mode: 'ok', reset: true },
      })
    ).ok(),
  ).toBe(true);

  expect(cspOrConsoleErrors).toEqual([]);
});
