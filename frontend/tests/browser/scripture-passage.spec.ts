import { expect, test } from '@playwright/test';
import AxeBuilder from '@axe-core/playwright';

test('Scripture passage view groups explicit and inferred matches by book and text type with Bookshare deep links, live announcements, and accessible themes', async ({
  page,
}) => {
  await page.goto('/');
  await page.getByRole('link', { name: 'Scripture', exact: true }).click();
  await expect(page).toHaveURL(/\/scripture$/);
  await expect(page.getByRole('heading', { level: 1, name: 'Scripture passages' })).toBeVisible();
  await expect(
    page.getByText(/Hebrew and Septuagint versification mapping is deferred/i),
  ).toBeVisible();

  // Check WCAG 2.1 AA across Paper, Dark, and High-contrast themes on initial view
  for (const theme of ['paper', 'dark', 'high-contrast']) {
    await page.getByLabel('Appearance').selectOption(theme);
    const axe = await new AxeBuilder({ page })
      .withTags(['wcag2a', 'wcag2aa', 'wcag21aa'])
      .analyze();
    expect(axe.violations.map((v) => `${v.id}: ${v.description}`)).toEqual([]);
  }
  await page.getByLabel('Appearance').selectOption('system');

  // Verse-only query is rejected cleanly via alert live region
  await page.getByLabel('Scripture reference').fill('v. 25');
  await page.getByRole('button', { name: 'Find passage' }).click();
  await expect(page.getByRole('alert')).toContainText(/Unrecognized|valid explicit Scripture/i);

  // Full lookup of Rom 8:25 returns Bookshare EPUB (explicit + inferred) and Local Homilies (explicit only)
  await page.getByLabel('Scripture reference').fill('Rom 8:25');
  await page.getByRole('button', { name: 'Find passage' }).click();

  await expect(page.getByRole('status')).toContainText(
    /Found 4 matching Scripture references across 2 books for Rom 8:25/i,
  );
  await expect(page.getByRole('heading', { level: 2, name: 'Local Homilies' })).toBeVisible();
  await expect(page.getByRole('heading', { level: 2, name: 'Romans Reflections' })).toBeVisible();
  await expect(page.getByRole('heading', { level: 3, name: /^Scripture/i })).toBeVisible();
  await expect(page.getByRole('heading', { level: 3, name: /^Commentary/i })).toBeVisible();

  // Explicit vs Inferred badges and context provenance
  const resultsSection = page.getByRole('region', { name: 'Scripture passage results' });
  await expect(
    resultsSection.getByText('Explicit reference', { exact: true }).first(),
  ).toBeVisible();
  await expect(
    resultsSection.getByText('Inferred from context', { exact: true }).first(),
  ).toBeVisible();
  await expect(
    resultsSection.getByText(/Inferred from Rom 8:1 under heading “Romans 8”/i).first(),
  ).toBeVisible();
  await expect(resultsSection.getByText(/Locator (verified|unverified)/i).first()).toBeVisible();

  // Bookshare Reader deep link attributes on Romans Reflections, absent on Local Homilies
  const romDeepLink = page.getByRole('link', {
    name: /Open in Bookshare Reader — Romans Reflections, Waiting in Hope, Rom 8:25/i,
  });
  await expect(romDeepLink).toBeVisible();
  await expect(romDeepLink).toHaveAttribute('target', '_blank');
  await expect(romDeepLink).toHaveAttribute('rel', 'noopener noreferrer');
  await expect(romDeepLink).toHaveAttribute(
    'href',
    /https:\/\/read\.bookshare\.org\/\?bookshareId=5554321&href=xhtml%2From08\.xhtml%23p_inf/,
  );
  const localHomiliesGroup = page.locator('.scripture-book-group', {
    has: page.getByRole('heading', { level: 2, name: 'Local Homilies' }),
  });
  await expect(
    localHomiliesGroup.getByRole('link', { name: /Open in Bookshare Reader/i }),
  ).toHaveCount(0);

  // Local spot-check link works
  await expect(
    page.getByRole('link', { name: /Spot-check in Reading Room/i }).first(),
  ).toBeVisible();

  // Verify Axe on populated results view in light and dark themes
  for (const theme of ['paper', 'dark', 'high-contrast']) {
    await page.getByLabel('Appearance').selectOption(theme);
    const axe = await new AxeBuilder({ page })
      .withTags(['wcag2a', 'wcag2aa', 'wcag21aa'])
      .analyze();
    expect(axe.violations.map((v) => `${v.id}: ${v.description}`)).toEqual([]);
  }
  await page.getByLabel('Appearance').selectOption('system');

  // Filter toggles update URL, preserve focus on the select control inside Layout, and narrow results cleanly
  const resolutionSelect = page.getByLabel('Reference type');
  await resolutionSelect.focus();
  await resolutionSelect.selectOption('inferred');
  await expect(page).toHaveURL(/resolution_kind=inferred/);
  await expect(resolutionSelect).toBeFocused();
  await expect(page.getByRole('status')).toContainText(
    /Found 2 matching Scripture references across 1 book for Rom 8:25 \(0 explicit, 2 inferred\)/i,
  );
  await expect(page.getByRole('heading', { level: 2, name: 'Local Homilies' })).toHaveCount(0);

  const textTypeSelect = page.getByLabel('Source / text type');
  await textTypeSelect.focus();
  await textTypeSelect.selectOption('commentary');
  await expect(page).toHaveURL(/text_type=commentary/);
  await expect(textTypeSelect).toBeFocused();
  await expect(page.getByRole('heading', { level: 3, name: /^Commentary/i })).toBeVisible();

  // Narrow viewport / 200% zoom reflow check
  await page.setViewportSize({ width: 320, height: 800 });
  const overflow = await page.evaluate(
    () => document.documentElement.scrollWidth > document.documentElement.clientWidth,
  );
  expect(overflow).toBe(false);

  // Print media hides search form and action links cleanly
  await page.emulateMedia({ media: 'print' });
  await expect(page.getByRole('button', { name: 'Find passage' })).toBeHidden();
  await expect(romDeepLink).toBeHidden();
  await page.emulateMedia({ media: 'screen' });
});
