import { expect, test } from '@playwright/test';
import AxeBuilder from '@axe-core/playwright';

const SYNTHETIC_BROWSER_KEY = 'synthetic-browser-test-key-7890';
const SYNTHETIC_CLAUDE_KEY = 'synthetic-claude-browser-val-2468';
const SYNTHETIC_GEMINI_KEY = 'synthetic-gemini-browser-val-1357';

test('AI assistant settings: Keychain save/delete, separate consent, model levels, non-billable connection checks, themes, and zoom reflow', async ({
  page,
  request,
  baseURL,
}) => {
  const LOCAL_ORIGIN_HEADERS = { Origin: new URL(baseURL ?? 'http://127.0.0.1:18767').origin };
  const cspOrConsoleErrors: string[] = [];
  page.on('console', (message) => {
    if (/Content Security|Refused to|Uncaught/.test(message.text())) {
      cspOrConsoleErrors.push(message.text());
    }
  });
  page.on('pageerror', (err) => cspOrConsoleErrors.push(err.message));

  const initResp = await request.post('/__testing/assistant', {
    headers: LOCAL_ORIGIN_HEADERS,
    data: { mode: 'ok', reset: true },
  });
  expect(initResp.ok()).toBe(true);

  await page.goto('/');
  await page.getByRole('link', { name: 'AI assistant', exact: true }).click();
  await expect(page).toHaveURL(/\/settings\/ai$/);
  await expect(
    page.getByRole('heading', { level: 1, name: /AI assistant settings/i }),
  ).toBeVisible();

  // Plain billing & free-tier training warning + OpenAI terms link are visible
  await expect(page.getByText(/separate from a consumer ChatGPT subscription/i)).toBeVisible();
  await expect(page.getByText(/free or promotional API tiers/i)).toBeVisible();
  const termsLink = page.getByRole('link', { name: /Read OpenAI’s data-use terms/i });
  await expect(termsLink).toHaveAttribute(
    'href',
    'https://developers.openai.com/api/docs/guides/your-data',
  );
  await expect(termsLink).toHaveAttribute('target', '_blank');
  await expect(termsLink).toHaveAttribute('rel', 'noopener noreferrer');

  // WCAG 2.1 AA across Paper, Dark, and High-contrast themes on initial view
  for (const theme of ['paper', 'dark', 'high-contrast']) {
    await page.getByLabel('Appearance').selectOption(theme);
    const axe = await new AxeBuilder({ page })
      .withTags(['wcag2a', 'wcag2aa', 'wcag21aa'])
      .analyze();
    expect(
      axe.violations.map((v) => `${v.id}: ${v.description}`),
      theme,
    ).toEqual([]);
  }
  await page.getByLabel('Appearance').selectOption('system');

  // 1. Save API key to Keychain: only last 4 chars shown, raw key never echoed, assistant remains OFF
  await page.getByLabel('OpenAI API key', { exact: true }).fill(SYNTHETIC_BROWSER_KEY);
  await page.getByRole('button', { name: 'Save key to Keychain' }).click();
  await expect(page.getByRole('status')).toContainText(/ending in 7890/i);
  await expect(page.getByText(/Key ready · Assistant is off/i)).toBeVisible();
  await expect(page.locator('body')).not.toContainText(SYNTHETIC_BROWSER_KEY);

  // 2. Separate recorded consent: turning on requires explicit acknowledgment
  await page.getByLabel(/I want to turn on the optional in-app AI assistant/i).check();
  await page.getByRole('button', { name: 'Turn assistant on' }).click();
  await expect(page.getByRole('status')).toContainText(/AI assistant enabled/i);
  await expect(page.getByRole('button', { name: 'Turn assistant off' })).toBeVisible();

  // 3. Test connection outcomes via deterministic fake provider (zero network)
  // 3a. Key rejected
  expect(
    (
      await request.post('/__testing/assistant', {
        headers: LOCAL_ORIGIN_HEADERS,
        data: { mode: 'key_rejected' },
      })
    ).ok(),
  ).toBe(true);
  await page.getByRole('button', { name: 'Test connection' }).click();
  await expect(page.getByRole('alert')).toContainText(/rejected this API key/i);
  await expect(page.getByRole('heading', { level: 3, name: 'API key rejected' })).toBeVisible();

  // 3b. Model unavailable: reports plainly, never substitutes automatically, offers Careful level
  expect(
    (
      await request.post('/__testing/assistant', {
        headers: LOCAL_ORIGIN_HEADERS,
        data: { mode: 'model_unavailable' },
      })
    ).ok(),
  ).toBe(true);
  await page.getByRole('button', { name: 'Test connection' }).click();
  await expect(page.getByRole('alert')).toContainText(/did not switch models automatically/i);
  await expect(
    page.getByRole('heading', { level: 3, name: 'Selected model unavailable' }),
  ).toBeVisible();
  const switchBtn = page.getByRole('button', { name: /Switch to Careful \(GPT-6\.2 Astra\)/i });
  await expect(switchBtn).toBeVisible();
  await switchBtn.click();
  await expect(page.getByRole('status')).toContainText(
    /Saved default level: Careful \(GPT-6\.2 Astra\)/i,
  );

  // 3c. Network unavailable
  expect(
    (
      await request.post('/__testing/assistant', {
        headers: LOCAL_ORIGIN_HEADERS,
        data: { mode: 'network_unavailable' },
      })
    ).ok(),
  ).toBe(true);
  await page.getByRole('button', { name: 'Test connection' }).click();
  await expect(page.getByRole('alert')).toContainText(/Could not reach OpenAI over the network/i);
  await expect(page.getByRole('heading', { level: 3, name: 'Network unavailable' })).toBeVisible();

  // 3d. Connection verified (non-billable)
  expect(
    (
      await request.post('/__testing/assistant', {
        headers: LOCAL_ORIGIN_HEADERS,
        data: { mode: 'ok' },
      })
    ).ok(),
  ).toBe(true);
  await page.getByRole('button', { name: 'Test connection' }).click();
  await expect(page.getByRole('status')).toContainText(/Connection verified/i);
  await expect(
    page.getByRole('heading', { level: 3, name: 'Connection verified (non-billable)' }),
  ).toBeVisible();

  // 4. Hidden-by-default Advanced custom model disclosure
  const customSummary = page.getByText('Advanced: custom model identifier');
  await expect(page.getByLabel('Custom model identifier', { exact: true })).toBeHidden();
  await customSummary.click();
  await page.getByLabel(/Use a custom model identifier instead/i).check();
  await page.getByLabel('Custom model identifier', { exact: true }).fill('gpt-6-luna');
  await page.getByLabel(/Use a conservative \$0\.50 per-request budget hold/i).check();
  // Submitting without checking explicit hold confirmation fails cleanly
  await page.getByRole('button', { name: 'Save model choice' }).click();
  await expect(page.getByRole('alert')).toContainText(/Confirm that you accept/i);
  // Checking explicit confirmation succeeds
  await page.getByLabel(/I accept a conservative \$0\.50 per-request hold/i).check();
  await page.getByRole('button', { name: 'Save model choice' }).click();
  await expect(page.getByRole('status')).toContainText(/Saved custom model gpt-6-luna/i);

  // Axe pass on populated/expanded state in all themes
  for (const theme of ['paper', 'dark', 'high-contrast']) {
    await page.getByLabel('Appearance').selectOption(theme);
    const axe = await new AxeBuilder({ page })
      .withTags(['wcag2a', 'wcag2aa', 'wcag21aa'])
      .analyze();
    expect(
      axe.violations.map((v) => `${v.id}: ${v.description}`),
      `${theme} expanded`,
    ).toEqual([]);
  }
  await page.getByLabel('Appearance').selectOption('system');

  // 5. Zoom reflow at 200%–300%+ (426px and 320px viewports): zero horizontal overflow
  for (const width of [426, 320]) {
    await page.setViewportSize({ width, height: 800 });
    const overflow = await page.evaluate(
      () => document.documentElement.scrollWidth > document.documentElement.clientWidth,
    );
    expect(overflow, `horizontal overflow at ${width}px`).toBe(false);
  }
  await page.setViewportSize({ width: 1280, height: 900 });

  // 6. Print media hides interactive forms cleanly
  await page.emulateMedia({ media: 'print' });
  await expect(page.getByRole('button', { name: 'Test connection' })).toBeHidden();
  await page.emulateMedia({ media: 'screen' });

  // 7. Switch to Claude and Gemini: verify provider parity, Gemini free-tier training caveat + terms link,
  // independent Keychain keys, consent reset on provider switch, and non-billable connection checks
  await page.getByRole('button', { name: /Claude/i }).click();
  await expect(page.getByRole('status')).toContainText(/Switched provider to Claude/i);
  await expect(page.getByRole('button', { name: /Claude/i })).toHaveAttribute(
    'aria-pressed',
    'true',
  );
  // Switching provider turns the assistant off until explicit consent for the new provider
  await expect(page.getByRole('button', { name: 'Turn assistant on' })).toBeVisible();
  await expect(page.getByRole('radio', { name: /Everyday.*claude-sonnet-5-5/i })).toBeVisible();
  await expect(page.getByRole('radio', { name: /Careful.*claude-opus-5-5/i })).toBeVisible();
  await expect(page.getByRole('link', { name: /Read Claude’s data-use terms/i })).toHaveAttribute(
    'href',
    'https://www.anthropic.com/legal/commercial-terms',
  );
  await page.getByLabel('Claude API key', { exact: true }).fill(SYNTHETIC_CLAUDE_KEY);
  await page.getByRole('button', { name: 'Save key to Keychain' }).click();
  await expect(page.getByRole('status')).toContainText(/ending in 2468/i);
  await expect(page.locator('body')).not.toContainText(SYNTHETIC_CLAUDE_KEY);
  await page.getByRole('button', { name: 'Test connection' }).click();
  await expect(page.getByRole('status')).toContainText(/Your Claude key is valid/i);

  await page.getByRole('button', { name: /Gemini/i }).click();
  await expect(page.getByRole('status')).toContainText(/Switched provider to Gemini/i);
  await expect(page.getByRole('button', { name: /Gemini/i })).toHaveAttribute(
    'aria-pressed',
    'true',
  );
  await expect(page.getByText(/Free-tier training caveat for Gemini/i)).toBeVisible();
  const geminiTermsLink = page.getByRole('link', { name: /Read Gemini’s data-use terms/i });
  await expect(geminiTermsLink).toHaveAttribute('href', 'https://ai.google.dev/gemini-api/terms');
  await expect(geminiTermsLink).toHaveAttribute('target', '_blank');
  await expect(geminiTermsLink).toHaveAttribute('rel', 'noopener noreferrer');
  await expect(page.getByRole('radio', { name: /Everyday.*gemini-4-hydrogen/i })).toBeVisible();
  await expect(page.getByRole('radio', { name: /Careful.*gemini-4-carbon/i })).toBeVisible();
  await page.getByLabel('Gemini API key', { exact: true }).fill(SYNTHETIC_GEMINI_KEY);
  await page.getByRole('button', { name: 'Save key to Keychain' }).click();
  await expect(page.getByRole('status')).toContainText(/ending in 1357/i);
  await expect(page.locator('body')).not.toContainText(SYNTHETIC_GEMINI_KEY);
  await page.getByRole('button', { name: 'Test connection' }).click();
  await expect(page.getByRole('status')).toContainText(/Your Gemini key is valid/i);
  await page.getByLabel(/I want to turn on the optional in-app AI assistant/i).check();
  await page.getByRole('button', { name: 'Turn assistant on' }).click();
  await expect(page.getByRole('status')).toContainText(/AI assistant enabled/i);
  await page.getByRole('button', { name: 'Turn assistant off' }).click();
  await expect(page.getByRole('status')).toContainText(/AI assistant turned off/i);

  // Axe pass on Gemini provider view across themes
  for (const theme of ['paper', 'dark', 'high-contrast']) {
    await page.getByLabel('Appearance').selectOption(theme);
    const axe = await new AxeBuilder({ page })
      .withTags(['wcag2a', 'wcag2aa', 'wcag21aa'])
      .analyze();
    expect(
      axe.violations.map((v) => `${v.id}: ${v.description}`),
      `${theme} gemini`,
    ).toEqual([]);
  }
  await page.getByLabel('Appearance').selectOption('system');

  // Delete Gemini key, switch back to OpenAI and confirm OpenAI's independent Keychain entry is still present
  await page.getByRole('button', { name: 'Delete saved Keychain key' }).click();
  await expect(page.getByRole('status')).toContainText(/Removed the Gemini API key/i);
  await expect(page.getByLabel('Gemini API key', { exact: true })).toBeFocused();

  await page.getByRole('button', { name: /OpenAI/i }).click();
  await expect(page.getByRole('status')).toContainText(/Switched provider to OpenAI/i);
  await page.getByRole('button', { name: 'Delete saved Keychain key' }).click();
  await expect(page.getByRole('status')).toContainText(/Removed the OpenAI API key/i);
  await expect(page.getByLabel('OpenAI API key', { exact: true })).toBeFocused();

  // Reset fixture state cleanly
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

test('AI assistant monthly budget, plain-language meter, 80%/100% live-region announcements, one-click raise, Careful cost note, and tool-step cap', async ({
  page,
  request,
  baseURL,
}) => {
  const LOCAL_ORIGIN_HEADERS = { Origin: new URL(baseURL ?? 'http://127.0.0.1:18767').origin };
  const cspOrConsoleErrors: string[] = [];
  page.on('console', (message) => {
    if (/Content Security|Refused to|Uncaught/.test(message.text())) {
      cspOrConsoleErrors.push(message.text());
    }
  });
  page.on('pageerror', (err) => cspOrConsoleErrors.push(err.message));

  expect(
    (
      await request.post('/__testing/assistant', {
        headers: LOCAL_ORIGIN_HEADERS,
        data: { mode: 'ok', reset: true },
      })
    ).ok(),
  ).toBe(true);

  await page.goto('/settings/ai');
  await expect(
    page.getByRole('heading', { level: 1, name: /AI assistant settings/i }),
  ).toBeVisible();

  // 1. Fresh state suggests $10/month and explains API billing vs consumer subscriptions
  await expect(
    page.getByText(/consumer ChatGPT Plus, Claude Pro, or Gemini subscription does not pay/i),
  ).toBeVisible();
  await expect(page.getByLabel('Assistant monthly limit (USD)')).toHaveValue('10');
  await page.getByRole('button', { name: 'Accept assistant monthly budget' }).click();
  await expect(page.getByRole('status')).toContainText(/Saved AI assistant monthly budget: \$10/i);
  await expect(page.locator('.ai-meter-summary')).toHaveText(
    'AI assistant this month: $0.00 of $10',
  );

  // 2. Spend $1.24 -> on-demand meter shows exact plain-language summary without threshold spam
  expect(
    (
      await request.post('/__testing/assistant', {
        headers: LOCAL_ORIGIN_HEADERS,
        data: { record_spend_usd: '1.24' },
      })
    ).ok(),
  ).toBe(true);
  await page.getByRole('button', { name: 'Check current meter' }).click();
  await expect(page.locator('.ai-meter-summary')).toHaveText(
    'AI assistant this month: $1.24 of $10',
  );
  await expect(page.getByRole('status')).toContainText(
    'Meter updated: AI assistant this month: $1.24 of $10.',
  );
  await expect(page.getByRole('status')).not.toContainText(/reached 80%/i);

  // 3. Cross 80% ($8.20 of $10) -> announces 80% ONCE in permanently mounted role="status"
  expect(
    (
      await request.post('/__testing/assistant', {
        headers: LOCAL_ORIGIN_HEADERS,
        data: { record_spend_usd: '6.96' },
      })
    ).ok(),
  ).toBe(true);
  await page.getByRole('button', { name: 'Check current meter' }).click();
  await expect(page.locator('.ai-meter-summary')).toHaveText(
    'AI assistant this month: $8.20 of $10',
  );
  await expect(page.getByRole('status')).toContainText(/reached 80%: \$8\.20 of \$10/i);

  // Another spend still in 80% band ($8.70) MUST NOT repeat the 80% announcement
  expect(
    (
      await request.post('/__testing/assistant', {
        headers: LOCAL_ORIGIN_HEADERS,
        data: { record_spend_usd: '0.50' },
      })
    ).ok(),
  ).toBe(true);
  await page.getByRole('button', { name: 'Check current meter' }).click();
  await expect(page.locator('.ai-meter-summary')).toHaveText(
    'AI assistant this month: $8.70 of $10',
  );
  await expect(page.getByRole('status')).toContainText(
    'Meter updated: AI assistant this month: $8.70 of $10.',
  );
  await expect(page.getByRole('status')).not.toContainText(/reached 80%/i);

  // 4. Hit 100% ($10.00 of $10) -> pauses assistant and announces 100% ONCE
  expect(
    (
      await request.post('/__testing/assistant', {
        headers: LOCAL_ORIGIN_HEADERS,
        data: { record_spend_usd: '1.30' },
      })
    ).ok(),
  ).toBe(true);
  await page.getByRole('button', { name: 'Check current meter' }).click();
  await expect(page.locator('.ai-meter-summary')).toHaveText(
    'AI assistant this month: $10.00 of $10',
  );
  await expect(page.getByText(/Assistant paused at limit:/i)).toBeVisible();
  await expect(page.getByRole('status')).toContainText(/limit reached: \$10\.00 of \$10/i);

  // 5. One-click "Raise this month's limit" records timestamp + amount and unpauses
  await page.getByRole('button', { name: /Raise this month's limit by \$5 \(to \$15\)/i }).click();
  await expect(page.getByRole('status')).toContainText(/Raised this month's AI assistant limit/i);
  await expect(page.locator('.ai-meter-summary')).toHaveText(
    'AI assistant this month: $10.00 of $15',
  );
  await expect(page.locator('.ai-raise-list')).toContainText('+$5 ($10 → $15)');

  // 6. Switching to Careful displays derived relative cost callout
  await page.getByRole('radio', { name: /^Careful/i }).check();
  await expect(page.locator('.ai-careful-cost-callout')).toContainText(
    /about 4× the cost per message/i,
  );

  // 7. Configure tool-step cap from 8 to 12
  const capField = page.getByLabel('Maximum tool steps per question (1–20)');
  await expect(capField).toHaveValue('8');
  await capField.fill('12');
  await page.getByRole('button', { name: 'Save tool-step limit' }).click();
  await expect(page.getByRole('status')).toContainText(/Saved tool-step cap: 12 steps/i);

  // 8. Axe WCAG 2.1 AA across Paper, Dark, and High-contrast themes + Zoom reflow 320/426px
  for (const theme of ['paper', 'dark', 'high-contrast']) {
    await page.getByLabel('Appearance').selectOption(theme);
    const axe = await new AxeBuilder({ page })
      .withTags(['wcag2a', 'wcag2aa', 'wcag21aa'])
      .analyze();
    expect(
      axe.violations.map((v) => `${v.id}: ${v.description}`),
      `${theme} budget meter`,
    ).toEqual([]);
  }
  await page.getByLabel('Appearance').selectOption('system');

  for (const width of [426, 320]) {
    await page.setViewportSize({ width, height: 800 });
    const overflow = await page.evaluate(
      () => document.documentElement.scrollWidth > document.documentElement.clientWidth,
    );
    expect(overflow, `horizontal overflow at ${width}px`).toBe(false);
  }
  await page.setViewportSize({ width: 1280, height: 900 });

  // Reset fixture state cleanly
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
