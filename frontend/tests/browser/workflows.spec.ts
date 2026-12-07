import { expect, test } from '@playwright/test';
import AxeBuilder from '@axe-core/playwright';

test('in-page links retain search results and newer typing', async ({ page, request }) => {
  const before = (await (await request.get('/__testing/state')).json()).searches.length;
  await page.goto('/books');
  await page.getByRole('link', { name: 'Search', exact: true }).click();
  const query = page.getByRole('searchbox', { name: 'What are you researching?' });
  await query.fill('copper birds');
  await page.getByRole('button', { name: 'Search the library' }).click();
  await expect(page.locator('#search-results')).toContainText('copper birds');
  await query.fill('a newer thought');
  await page.getByRole('link', { name: 'Go to results', exact: true }).click();
  await expect(page.locator('#search-results')).toBeFocused();
  await expect(query).toHaveValue('a newer thought');
  const skip = page.getByRole('link', { name: 'Skip to main content', exact: true });
  await skip.focus();
  await skip.press('Enter');
  await expect(page.locator('#main')).toBeFocused();
  await expect(page.locator('#search-results')).toContainText('copper birds');
  await page.reload();
  await expect(query).toHaveValue('a newer thought');
  await expect(page.locator('#search-results')).toContainText('copper birds');
  expect((await (await request.get('/__testing/state')).json()).searches.length).toBe(before + 1);
});

test('separate search history entries restore their own drafts and results', async ({
  page,
  request,
}) => {
  const before = (await (await request.get('/__testing/state')).json()).searches.length;
  await page.goto('/search');
  const query = page.getByRole('searchbox', { name: 'What are you researching?' });
  await query.fill('copper birds');
  await page.getByRole('button', { name: 'Search the library' }).click();
  await expect(page.locator('#search-results')).toContainText('copper birds');
  await page.getByRole('link', { name: 'Search', exact: true }).click();
  await expect(page).toHaveURL('/');
  await expect(query).toHaveValue('');
  await expect(page.locator('#search-results')).toHaveCount(0);
  await query.fill('silver bells');
  await page.goBack();
  await expect(query).toHaveValue('copper birds');
  await expect(page.locator('#search-results')).toContainText('copper birds');
  await page.goForward();
  await expect(query).toHaveValue('silver bells');
  await expect(page.locator('#search-results')).toHaveCount(0);
  await page.reload();
  await expect(query).toHaveValue('silver bells');
  expect((await (await request.get('/__testing/state')).json()).searches.length).toBe(before + 1);
});

test('historical search URLs and unfinished drafts require explicit submission', async ({
  page,
  request,
}) => {
  const before = (await (await request.get('/__testing/state')).json()).searches.length;
  await page.goto('/search?q=copper%20birds&engine=exact&mode=exploratory&text_type=poetry');
  const query = page.getByRole('searchbox', { name: 'What are you researching?' });
  await expect(query).toHaveValue('copper birds');
  await expect(page.getByRole('status')).toContainText('no saved results');
  await expect(page.locator('#search-results')).toHaveCount(0);
  expect((await (await request.get('/__testing/state')).json()).searches.length).toBe(before);
  await query.fill('silver bells');
  await page.getByLabel('Search breadth').selectOption('focused');
  await page.getByText('Search method', { exact: true }).click();
  await page.getByRole('link', { name: 'The shelves', exact: true }).click();
  await expect(page).toHaveURL('/books');
  await page.goBack();
  await expect(query).toHaveValue('silver bells');
  await expect(page.getByLabel('Search breadth')).toHaveValue('focused');
  await expect(page.locator('details.search-method')).toHaveAttribute('open');
  await page.reload();
  await expect(query).toHaveValue('silver bells');
  await expect(page.getByLabel('Text type')).toHaveValue('poetry');
  await expect(page.locator('details.search-method')).toHaveAttribute('open');
  expect((await (await request.get('/__testing/state')).json()).searches.length).toBe(before);
  await page.getByLabel('Text type').selectOption('');
  await page.getByRole('button', { name: 'Search the library' }).click();
  await expect(page.locator('#search-results')).toContainText('silver bells');
  expect((await (await request.get('/__testing/state')).json()).searches.length).toBe(before + 1);
});

test('search, read, and return without replaying a submitted search', async ({ page, request }) => {
  const violations: string[] = [];
  page.on('console', (message) => {
    if (message.type() === 'error') violations.push(message.text());
  });
  await page.goto('/');
  await expect(page.getByRole('heading', { name: 'Find a thread.' })).toBeVisible();
  await page.getByRole('searchbox', { name: 'What are you researching?' }).fill('copper birds');
  await page.getByRole('button', { name: 'Search the library' }).click();
  await expect(page.locator('#search-results')).toContainText('copper birds');
  const before = (await (await request.get('/__testing/state')).json()).searches.length;
  await page
    .getByRole('link', { name: /Read .* in context/ })
    .first()
    .click();
  await expect(page).toHaveURL(/\/(units|read)\//);
  await expect(
    page.getByRole('link', { name: /Cite this (whole reading unit|passage)/ }),
  ).toBeVisible();
  await expect(page.locator('main')).toContainText('Copper birds gather beside the river.');
  await expect(page.locator('main script')).toHaveCount(0);
  expect(await page.evaluate(() => 'sourceWasExecuted' in window)).toBe(false);
  await page.goBack();
  await expect(page.locator('#search-results')).toContainText('copper birds');
  await page.reload();
  await expect(page.locator('#search-results')).toContainText('copper birds');
  await page.evaluate(() => {
    window.dispatchEvent(new Event('focus'));
    window.dispatchEvent(new Event('online'));
  });
  expect((await (await request.get('/__testing/state')).json()).searches.length).toBe(before);
  expect(
    violations.filter((message) => /Content Security|Refused to|Uncaught/.test(message)),
  ).toEqual([]);
});

test('all navigation areas load and controls remain named', async ({ page }) => {
  for (const [url, heading] of [
    ['/books', 'The shelves.'],
    ['/projects', 'Courses and projects.'],
    ['/intake', 'Book intake'],
    ['/taxonomy', 'Subjects & connections'],
    ['/focus', 'Research focuses'],
    ['/history', 'Research history'],
    ['/status', 'Library status'],
  ] as const) {
    await page.goto(url);
    await expect(page.locator('main h1')).toContainText(
      new RegExp(heading.replace('.', '\\.'), 'i'),
    );
    await expect(page.locator('main')).not.toContainText('The request could not finish');
    const accessibility = await new AxeBuilder({ page })
      .withTags(['wcag2a', 'wcag2aa', 'wcag21aa'])
      .analyze();
    expect(
      accessibility.violations.map((v) => `${v.id}: ${v.description}`),
      url,
    ).toEqual([]);
  }
});

test('theme, keyboard suggestions, and narrow layouts', async ({ page }) => {
  const policyErrors: string[] = [];
  page.on('console', (message) => {
    if (/Content Security|Refused to/.test(message.text())) policyErrors.push(message.text());
  });
  await page.goto('/books');
  await page.getByLabel('Appearance').selectOption('dark');
  await page.reload();
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'dark');
  const input = page.getByRole('combobox', { name: 'Find a book or creator' });
  await input.fill('Jane');
  await input.press('ArrowDown');
  await expect(page.getByRole('listbox')).toBeVisible();
  await input.press('Escape');
  await expect(page.getByRole('listbox')).toBeHidden();
  await page.setViewportSize({ width: 320, height: 800 });
  await expect(page.locator('main h1')).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(
    true,
  );
  expect(policyErrors).toEqual([]);
});

test('enlarged text reflows and reading prints without application controls', async ({
  page,
  request,
}) => {
  await page.setViewportSize({ width: 640, height: 900 });
  await page.goto('/books');
  await expect(page.locator('main h1')).toBeVisible();
  await page.evaluate(() => {
    document.documentElement.style.fontSize = '200%';
  });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await expect(page.getByRole('button', { name: 'Find books', exact: true })).toBeVisible();
  const state = await (await request.get('/__testing/state')).json();
  await page.goto(`/read/${state.hit.id}`);
  await expect(page.locator('main')).toContainText('Copper birds gather beside the river.');
  await page.getByLabel('Appearance').selectOption('dark');
  await page.emulateMedia({ media: 'print' });
  await expect(page.locator('.masthead')).toBeHidden();
  await expect(page.locator('.research-record')).toBeHidden();
  await expect(page.locator('body')).toHaveCSS('background-color', 'rgb(255, 255, 255)');
  await expect(page.locator('.reading-text')).toBeVisible();
});

test('review draft autosaves locally and survives reopening without applying', async ({
  page,
  request,
}) => {
  const initial = await (await request.get('/__testing/state')).json();
  await page.goto(`/review/${initial.work_id}`);
  await expect(page.getByRole('heading', { level: 1 })).toBeVisible();
  await expect(page.locator('main')).not.toContainText('The request could not finish');
  // The manual editor exposes current source values independently of AI suggestions.
  await page.getByText('View and edit all information', { exact: false }).first().click();
  const titleEditor = page.locator('#editor-review-field-title');
  await titleEditor.locator('summary').first().click();
  await titleEditor.locator('[name="value"]').fill('A careful working title');
  await expect(page.getByText('Draft saved locally', { exact: false })).toBeVisible();
  await page.reload();
  await expect(page.locator('main')).toContainText('A careful working title');
  expect((await (await request.get('/__testing/state')).json()).curation_count).toBe(
    initial.curation_count,
  );
});

test('status page shows disk space estimates and announces low-disk sync refusal cleanly', async ({
  page,
}) => {
  await page.goto('/status');
  await expect(page.getByRole('heading', { name: 'Disk space', exact: true })).toBeVisible();
  await expect(page.locator('main')).toContainText('Current free space');
  await expect(page.locator('main')).toContainText('Safety margin');
  await expect(page.locator('main')).toContainText('Estimated exact build peak');

  const syncAlert = page.getByRole('alert', { name: 'Library sync' });
  await expect(syncAlert).toBeAttached();
  await expect(syncAlert).toHaveText('');

  const refusal =
    'Not enough free disk space to start the exact index build. Estimated peak space needed: 2.5 MB. Current free space: 500 MB, leaving 0 bytes available after the 1 GB safety margin.';
  await page.route('**/api/ui/sync', async (route) => {
    const statusResponse = await route.fetch({
      url: new URL('/api/ui/status', page.url()).toString(),
      method: 'GET',
    });
    const statusJson = (await statusResponse.json()) as {
      page: string;
      title: string;
      nav: string;
      data: Record<string, unknown>;
    };
    await route.fulfill({
      status: 507,
      contentType: 'application/json',
      body: JSON.stringify({
        ...statusJson,
        data: { ...statusJson.data, synced: false, error: refusal },
      }),
    });
  });

  const syncButton = page.getByRole('button', { name: 'Sync library', exact: true });
  await syncButton.focus();
  await syncButton.press('Enter');
  await expect(syncAlert).toContainText(refusal);
  await expect(syncButton).toBeFocused();

  const appearance = page.getByLabel('Appearance');
  const themes = await appearance
    .locator('option')
    .evaluateAll((options) =>
      options.map((opt) => (opt as HTMLOptionElement).value).filter((value) => value !== 'system'),
    );
  expect(themes.length).toBeGreaterThanOrEqual(2);
  for (const theme of themes) {
    await appearance.selectOption(theme);
    const accessibility = await new AxeBuilder({ page })
      .withTags(['wcag2a', 'wcag2aa', 'wcag21aa'])
      .analyze();
    expect(
      accessibility.violations.map((v) => `${v.id}: ${v.description}`),
      `status-refusal-${theme}`,
    ).toEqual([]);
  }
  await page.setViewportSize({ width: 320, height: 800 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(
    true,
  );
});

test('book and intake pages edit AI processing permission accessibly with less-restrictive confirmation', async ({
  page,
  request,
}) => {
  const initial = await (await request.get('/__testing/state')).json();

  // 1. Restrict source to Local only on the Book page.
  await page.goto(`/books/${initial.work_id}`);
  const permissionSection = page.locator('#ai-permission');
  await expect(permissionSection).toContainText('External AI allowed');
  await permissionSection.getByRole('button', { name: 'Change AI processing permission' }).click();
  await permissionSection.getByRole('radio', { name: /Local only/i }).check();
  await permissionSection.getByLabel('Origin').selectOption('institutional_license');
  await permissionSection
    .getByLabel('Reason')
    .fill('Licensed library e-resource; keep strictly local.');
  await permissionSection.getByRole('button', { name: 'Save AI processing permission' }).click();
  await expect(permissionSection.getByRole('status')).toContainText('saved as Local only');
  await expect(permissionSection).toContainText('Institutional or library license');

  // Accessibility check on Book page while restricted (all rules inside main + WCAG AA full page).
  expect((await new AxeBuilder({ page }).include('main').analyze()).violations).toEqual([]);
  expect(
    (await new AxeBuilder({ page }).withTags(['wcag2a', 'wcag2aa', 'wcag21aa']).analyze())
      .violations,
  ).toEqual([]);

  // 2. Verify persistence across reload and sync to the Intake detail page.
  await page.reload();
  await expect(page.locator('#ai-permission')).toContainText('Local only');
  await page.goto(`/intake/${initial.intake_id}`);
  const intakePerm = page.locator('#ai-permission');
  await expect(intakePerm).toContainText('Local only');
  await expect(intakePerm).toContainText('Licensed library e-resource; keep strictly local.');

  // 3. Changing from Local only to External AI allowed requires explicit confirmation.
  await intakePerm.getByRole('button', { name: 'Change AI processing permission' }).click();
  await intakePerm.getByRole('radio', { name: /External AI allowed/i }).check();
  const confirmCheckbox = intakePerm.getByRole('checkbox', {
    name: /I confirm this source’s license or terms allow external AI processing/i,
  });
  await expect(confirmCheckbox).not.toBeChecked();

  // Axe check across every theme (light, sepia, dark, high-contrast) while confirmation UI is open.
  const appearance = page.getByLabel('Appearance');
  const themes = await appearance
    .locator('option')
    .evaluateAll((options) =>
      options.map((opt) => (opt as HTMLOptionElement).value).filter((value) => value !== 'system'),
    );
  expect(themes.length).toBeGreaterThanOrEqual(2);
  for (const theme of themes) {
    await appearance.selectOption(theme);
    expect(
      (await new AxeBuilder({ page }).include('main').analyze()).violations,
      `ai-permission-${theme}`,
    ).toEqual([]);
  }
  await appearance.selectOption(themes[0]);

  // Verify 320px reflow (2.7x zoom parity) produces zero horizontal overflow while confirmation UI is open.
  await page.setViewportSize({ width: 320, height: 800 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(
    true,
  );
  await page.setViewportSize({ width: 1280, height: 900 });

  // Submitting without confirmation is rejected and focuses the checkbox.
  await intakePerm.getByRole('button', { name: 'Confirm and allow external AI' }).click();
  await expect(intakePerm.getByRole('alert')).toContainText(/Confirm that this source/i);
  await expect(confirmCheckbox).toBeFocused();

  // Checking confirmation and saving succeeds and updates both Intake and Book pages.
  await confirmCheckbox.check();
  await intakePerm.getByLabel('Origin').selectOption('user_choice');
  await intakePerm.getByLabel('Reason').fill('Replaced with personal copy.');
  await intakePerm.getByRole('button', { name: 'Confirm and allow external AI' }).click();
  await expect(intakePerm.getByRole('status')).toContainText('External AI allowed');
  await page.goto(`/books/${initial.work_id}`);
  await expect(page.locator('#ai-permission')).toContainText('External AI allowed');
  await expect(page.locator('#ai-permission')).toContainText('Replaced with personal copy.');
});
