import { expect, test } from '@playwright/test';
import AxeBuilder from '@axe-core/playwright';

test('evaluation review flow is accessible in paper, dark, and high-contrast modes and reflows at 200% text', async ({
  page,
}) => {
  await page.goto('/status');
  await page.getByRole('link', { name: 'Open retrieval evaluation' }).click();
  await expect(page).toHaveURL('/evaluation');
  await expect(
    page.getByRole('heading', { name: 'Golden query set and judgments.' }),
  ).toBeVisible();

  // Add a synthetic question through the UI and verify local candidate pooling works without paid calls.
  await page.getByText('Add a question to the private golden set').click();
  await page.getByLabel('Research question').fill('copper birds beside the river');
  await page.getByRole('button', { name: 'Add question' }).click();

  await expect(page.getByRole('heading', { name: 'Question 1 of 1' })).toBeVisible();
  await expect(page.locator('.eval-candidate').first()).toContainText(
    'Copper birds gather beside the river.',
  );

  // Run axe-core WCAG 2.1 AA audit in Paper mode.
  await page.getByLabel('Appearance').selectOption('paper');
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'paper');
  const paperAudit = await new AxeBuilder({ page })
    .withTags(['wcag2a', 'wcag2aa', 'wcag21aa'])
    .analyze();
  expect(paperAudit.violations.map((v) => `${v.id}: ${v.description}`)).toEqual([]);

  // Run axe-core WCAG 2.1 AA audit in Dark mode.
  await page.getByLabel('Appearance').selectOption('dark');
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'dark');
  const darkAudit = await new AxeBuilder({ page })
    .withTags(['wcag2a', 'wcag2aa', 'wcag21aa'])
    .analyze();
  expect(darkAudit.violations.map((v) => `${v.id}: ${v.description}`)).toEqual([]);

  // Run axe-core WCAG 2.1 AA audit in High contrast mode.
  await page.getByLabel('Appearance').selectOption('high-contrast');
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'high-contrast');
  const highContrastAudit = await new AxeBuilder({ page })
    .withTags(['wcag2a', 'wcag2aa', 'wcag21aa'])
    .analyze();
  expect(highContrastAudit.violations.map((v) => `${v.id}: ${v.description}`)).toEqual([]);

  // Check 320px narrow viewport & 200% enlarged text reflow (no horizontal overflow).
  await page.setViewportSize({ width: 640, height: 900 });
  await page.evaluate(() => {
    document.documentElement.style.fontSize = '200%';
  });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(
    true,
  );
  await page.evaluate(() => {
    document.documentElement.style.fontSize = '';
  });
  await page.setViewportSize({ width: 1280, height: 900 });

  // Mark the first candidate relevant, open Read candidate in context, and verify returning preserves unsaved edits in memory only.
  const firstGroup = page.getByRole('group', { name: /Relevance judgment for candidate 1/i });
  await firstGroup.getByRole('radio', { name: 'Relevant', exact: true }).check();
  await page.getByLabel('Reviewer notes (optional)').fill('Verified in browser evaluation test.');
  await page.getByRole('link', { name: /Read candidate 1 .* in context/i }).click();
  await expect(page).toHaveURL(/\/read\//);
  const storageLeaked = await page.evaluate(() => {
    const check = (store: Storage) => {
      for (let i = 0; i < store.length; i += 1) {
        const key = store.key(i) ?? '';
        const val = store.getItem(key) ?? '';
        if (val.includes('Verified in browser evaluation test.') || key.includes('eval')) {
          return true;
        }
      }
      return false;
    };
    return check(window.localStorage) || check(window.sessionStorage);
  });
  expect(storageLeaked).toBe(false);

  await page.goBack();
  await expect(page).toHaveURL(/\/evaluation(?:\?|$)/);
  await expect(
    page
      .getByRole('group', { name: /Relevance judgment for candidate 1/i })
      .getByRole('radio', { name: 'Relevant', exact: true }),
  ).toBeChecked();
  await expect(page.getByLabel('Reviewer notes (optional)')).toHaveValue(
    'Verified in browser evaluation test.',
  );
  await expect(page.getByRole('region', { name: 'Unsaved draft' })).toBeVisible();

  await page.getByRole('button', { name: 'Approve and go to next' }).click();

  await expect(page.getByRole('heading', { name: 'No questions in this filter' })).toBeVisible();

  // Switch filter to Approved and confirm persistence across a full page reload.
  await page.getByLabel('Show status').selectOption('approved');
  await expect(page.getByRole('heading', { name: 'Question 1 of 1' })).toBeVisible();
  await page.reload();
  await expect(page.locator('.eval-query-text')).toContainText('copper birds beside the river');
  await expect(page.getByLabel('Reviewer notes (optional)')).toHaveValue(
    'Verified in browser evaluation test.',
  );
});
