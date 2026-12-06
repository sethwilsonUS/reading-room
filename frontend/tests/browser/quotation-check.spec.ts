import { expect, test } from '@playwright/test';
import AxeBuilder from '@axe-core/playwright';

test('quotation check severity ordering, wording diff, expiring acknowledgment, print, reflow, and accessibility', async ({
  page,
}) => {
  await page.goto('/projects');
  await page.getByRole('button', { name: 'Create a course', exact: true }).click();
  await page.getByLabel('Term', { exact: true }).fill('Spring 2027');
  await page.getByLabel('Course title', { exact: true }).fill('Quotation Seminar');
  await page.getByRole('button', { name: 'Create course', exact: true }).click();
  await expect(page.getByRole('status').first()).toContainText(
    'Created course “Quotation Seminar” (Spring 2027).',
  );

  await page.getByRole('link', { name: 'Quotation Seminar', exact: true }).click();
  await page.getByLabel('Project title', { exact: true }).fill('Draft Paper');
  await page.getByRole('button', { name: 'Create project', exact: true }).click();
  await expect(page.getByRole('status').first()).toContainText(
    'Created project “Draft Paper” in this course.',
  );

  await page.getByRole('link', { name: 'Draft Paper', exact: true }).click();
  await expect(page.getByRole('heading', { name: 'Draft Paper', level: 1 })).toBeVisible();
  await page.getByRole('link', { name: 'Check draft quotations', exact: true }).click();
  await expect(
    page.getByRole('heading', { name: 'Check draft quotations', level: 1 }),
  ).toBeVisible();

  const initialDraft = [
    'Verified quote: "Silver bells mark the morning." (Jane Doe, sec. "Another chapter").',
    '',
    'Wording drift: "Copper eagles gather beside the river." (Jane Doe, sec. "A gathering").',
    '',
    'Locator mismatch: "Copper birds gather beside the river." (Jane Doe, block 4).',
    '',
    'Missing quote: "An invented passage absent from the library." (Unknown, 12).',
  ].join('\n');

  await page.getByLabel(/Or paste Markdown/i).fill(initialDraft);
  await page.getByRole('button', { name: 'Check quotations', exact: true }).click();

  await expect(page.getByRole('status').first()).toContainText(
    'Checked 4 quotations: 3 open discrepancies.',
  );

  // Verify worst-first severity ordering
  const itemHeadings = await page
    .locator('.quotation-report-list article .quotation-status-badge')
    .allTextContents();
  expect(itemHeadings).toEqual(['Not in library', 'Locator mismatch', 'Wording drift', 'Verified']);
  await expect(page.locator('.quotation-report-list')).toContainText(
    'Replaced source “birds” with draft “eagles”',
  );

  // Acknowledge the wording drift item and verify focus moves to Reopen discrepancy
  const driftCard = page.locator('.quotation-check-item--wording_drift');
  await driftCard.getByRole('button', { name: 'Acknowledge discrepancy', exact: true }).click();
  await driftCard
    .getByLabel(/Reason for acknowledging without verifying/i)
    .fill('Intentional paraphrase check.');
  await driftCard.getByRole('button', { name: 'Save acknowledgment', exact: true }).click();

  await expect(driftCard.getByText('Acknowledged (not verified)')).toBeVisible();
  await expect(
    driftCard.getByRole('button', { name: 'Reopen discrepancy', exact: true }),
  ).toBeFocused();

  // Change the quoted wording in the draft and re-check -> acknowledgment expires automatically
  const updatedDraft = initialDraft.replace(
    'Copper eagles gather beside the river.',
    'Copper hawks gather beside the river.',
  );
  await page.getByLabel(/Or paste Markdown/i).fill(updatedDraft);
  await page.getByRole('button', { name: 'Check quotations', exact: true }).click();
  await expect(page.locator('.quotation-check-item--wording_drift')).toContainText(
    'Prior acknowledgment expired',
  );

  // Print hides upload/ack forms while keeping report cards visible
  await page.emulateMedia({ media: 'print' });
  await expect(page.locator('.quotation-check-upload-section')).toBeHidden();
  await expect(page.locator('.quotation-report-list .quotation-check-item').first()).toBeVisible();
  await page.emulateMedia({ media: 'screen' });

  // Narrow 320px viewport + 200% zoom reflow check
  await page.setViewportSize({ width: 320, height: 800 });
  await page.evaluate(() => {
    document.documentElement.style.fontSize = '200%';
  });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(
    true,
  );
  await page.setViewportSize({ width: 1280, height: 900 });
  await page.evaluate(() => {
    document.documentElement.style.fontSize = '';
  });

  // Axe accessibility checks across all three themes
  for (const theme of ['paper', 'dark', 'high-contrast'] as const) {
    await page.getByLabel('Appearance').selectOption(theme);
    const axe = await new AxeBuilder({ page })
      .withTags(['wcag2a', 'wcag2aa', 'wcag21aa'])
      .analyze();
    expect(
      axe.violations.map((v) => `${v.id}: ${v.description}`),
      `quotation-check-${theme}`,
    ).toEqual([]);
  }
});
