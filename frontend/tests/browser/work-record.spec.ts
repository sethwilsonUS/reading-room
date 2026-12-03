import { expect, test } from '@playwright/test';
import AxeBuilder from '@axe-core/playwright';
import fs from 'node:fs/promises';

test('project work record defaults, manual AI entry, verification, exports, and VoiceOver-ready HTML structure', async ({
  page,
  context,
}) => {
  // 1. Create a Course and a Course project (Project work record ON by default).
  await page.goto('/projects');
  await page.getByRole('button', { name: 'Create a course', exact: true }).click();
  await page.getByLabel('Term', { exact: true }).fill('Spring 2027');
  await page.getByLabel('Course title', { exact: true }).fill('History of Ethics');
  await page
    .getByLabel('Syllabus Project AI policy (optional)', { exact: false })
    .fill('Keep timestamped work records for every essay.');
  await page.getByRole('button', { name: 'Create course', exact: true }).click();
  await expect(page.getByRole('status').first()).toContainText('Created course');

  await page.getByRole('link', { name: 'History of Ethics', exact: true }).click();
  await page.getByLabel('Project title', { exact: true }).fill('Research Paper');
  await page.getByRole('button', { name: 'Create project', exact: true }).click();
  await expect(page.getByRole('status').first()).toContainText('Created project “Research Paper”');

  // Open the Course project and verify work record is ON by default and intact.
  await page.getByRole('link', { name: 'Research Paper', exact: true }).click();
  await expect(page.getByRole('heading', { name: 'Project work record', level: 2 })).toBeVisible();
  await expect(page.locator('.work-record-section')).toContainText('Recording on');
  await expect(page.locator('.work-record-section')).toContainText(
    'On by default for Course projects',
  );
  await expect(page.locator('.work-record-section')).toContainText('Verified intact');

  // 2. Add a Manual AI entry (including untrusted script-like text to prove escaping).
  await page.getByLabel('Date of AI use', { exact: true }).fill('2026-12-01');
  await page.getByLabel('AI tool or platform', { exact: true }).fill('Google Docs Gemini');
  await page
    .getByLabel('Description of AI assistance', { exact: true })
    .fill('Checked transitions in section 2. <script>window.workRecordXss = true;</script>');
  await page.getByRole('button', { name: 'Add Manual AI entry', exact: true }).click();
  await expect(page.getByRole('status').first()).toContainText(
    'Added Manual AI entry (attested by author) for Google Docs Gemini.',
  );
  await expect(page.locator('.work-record-list')).toContainText(
    'Manual AI entry — attested by author',
  );
  await expect(page.locator('.work-record-list')).toContainText(
    'Attested by author (not verified by the library)',
  );
  expect(
    await page.evaluate(() => (window as unknown as { workRecordXss?: boolean }).workRecordXss),
  ).toBeUndefined();

  // 3. Verify hash chain from the UI and preserve focus.
  const verifyBtn = page.getByRole('button', { name: 'Verify chain', exact: true });
  await verifyBtn.focus();
  await verifyBtn.click();
  await expect(page.getByRole('status').first()).toContainText(
    'Project work record verified intact',
  );
  await expect(verifyBtn).toBeFocused();

  // 4. Accessibility checks on Project detail page across all three themes.
  for (const theme of ['paper', 'dark', 'high-contrast'] as const) {
    await page.getByLabel('Appearance').selectOption(theme);
    const axe = await new AxeBuilder({ page })
      .withTags(['wcag2a', 'wcag2aa', 'wcag21aa'])
      .analyze();
    expect(
      axe.violations.map((v) => `${v.id}: ${v.description}`),
      `project-work-record-${theme}`,
    ).toEqual([]);
  }

  // Print hides interactive controls while keeping work record summary and entries visible.
  await page.emulateMedia({ media: 'print' });
  await expect(page.getByRole('button', { name: 'Verify chain', exact: true })).toBeHidden();
  await expect(page.locator('.work-record-entry').first()).toBeVisible();
  await page.emulateMedia({ media: 'screen' });

  // Reflow check at 320px width and 200% font size.
  await page.setViewportSize({ width: 320, height: 800 });
  await page.evaluate(() => {
    document.documentElement.style.fontSize = '200%';
  });
  const overflowInfo = await page.evaluate(() => {
    const vw = window.innerWidth;
    const offenders = Array.from(document.querySelectorAll('*'))
      .map((el) => {
        const r = el.getBoundingClientRect();
        return {
          tag: el.tagName,
          id: el.id,
          cls: el.className,
          right: Math.round(r.right),
          width: Math.round(r.width),
        };
      })
      .filter((x) => x.right > vw + 1)
      .slice(0, 15);
    return { vw, scrollWidth: document.documentElement.scrollWidth, offenders };
  });
  expect(overflowInfo.scrollWidth <= overflowInfo.vw, JSON.stringify(overflowInfo)).toBe(true);
  await page.setViewportSize({ width: 1280, height: 900 });
  await page.evaluate(() => {
    document.documentElement.style.fontSize = '';
  });

  // 5. Download Markdown and HTML exports from the UI and inspect both thoroughly.
  await page.getByLabel('Export readable timeline', { exact: true }).selectOption('markdown');
  const [mdDownload] = await Promise.all([
    page.waitForEvent('download'),
    page.getByRole('button', { name: 'Export work record', exact: true }).click(),
  ]);
  expect(mdDownload.suggestedFilename()).toBe('work-record-research-paper.md');
  const mdPath = await mdDownload.path();
  expect(mdPath).toBeTruthy();
  const mdText = await fs.readFile(mdPath!, 'utf-8');
  expect(mdText.indexOf("## Process summary: Author's work")).toBeGreaterThan(-1);
  expect(mdText.indexOf("## Process summary: Author's work")).toBeLessThan(
    mdText.indexOf('## AI assistance'),
  );
  expect(mdText).toContain('Attested by author (not verified by the library)');
  expect(mdText).toContain('Google Docs Gemini');

  await page.getByLabel('Export readable timeline', { exact: true }).selectOption('html');
  const [htmlDownload] = await Promise.all([
    page.waitForEvent('download'),
    page.getByRole('button', { name: 'Export work record', exact: true }).click(),
  ]);
  expect(htmlDownload.suggestedFilename()).toBe('work-record-research-paper.html');
  const htmlPath = await htmlDownload.path();
  expect(htmlPath).toBeTruthy();
  const htmlText = await fs.readFile(htmlPath!, 'utf-8');

  // 6. VoiceOver-ready semantic structure & axe audit of the standalone exported HTML document.
  const exportPage = await context.newPage();
  await exportPage.setContent(htmlText, { waitUntil: 'load' });
  expect(
    await exportPage.evaluate(
      () => (window as unknown as { workRecordXss?: boolean }).workRecordXss,
    ),
  ).toBeUndefined();
  await expect(exportPage.locator('script')).toHaveCount(0);
  await expect(exportPage.locator('header')).toHaveCount(1);
  await expect(exportPage.locator('nav[aria-label="Work record sections"]')).toHaveCount(1);
  await expect(exportPage.locator('main#main-content')).toHaveCount(1);
  await expect(exportPage.locator('footer')).toHaveCount(1);
  await expect(exportPage.locator('a.skip-link[href="#main-content"]')).toHaveCount(1);
  await expect(exportPage.locator('time[datetime="2026-12-01"]').first()).toBeVisible();

  // Verify heading outline has one h1 and zero skipped levels, and Author's work precedes AI assistance.
  const outlineCheck = await exportPage.evaluate(() => {
    const headings = Array.from(document.querySelectorAll('h1, h2, h3, h4, h5, h6')).map((el) => ({
      level: Number(el.tagName.slice(1)),
      text: el.textContent?.trim() ?? '',
    }));
    let skipped = false;
    for (let i = 1; i < headings.length; i += 1) {
      if (headings[i].level > headings[i - 1].level + 1) skipped = true;
    }
    const authors = document.getElementById('authors-work');
    const ai = document.getElementById('ai-assistance');
    const timeline = document.getElementById('complete-timeline');
    const verification = document.getElementById('chain-verification');
    const orderOk = Boolean(
      authors &&
      ai &&
      timeline &&
      verification &&
      authors.compareDocumentPosition(ai) & Node.DOCUMENT_POSITION_FOLLOWING &&
      ai.compareDocumentPosition(timeline) & Node.DOCUMENT_POSITION_FOLLOWING &&
      timeline.compareDocumentPosition(verification) & Node.DOCUMENT_POSITION_FOLLOWING,
    );
    return {
      h1Count: headings.filter((h) => h.level === 1).length,
      skipped,
      orderOk,
    };
  });
  expect(outlineCheck).toEqual({ h1Count: 1, skipped: false, orderOk: true });

  for (const scheme of ['light', 'dark'] as const) {
    await exportPage.emulateMedia({ colorScheme: scheme, media: 'screen' });
    const exportAxe = await new AxeBuilder({ page: exportPage })
      .withTags(['wcag2a', 'wcag2aa', 'wcag21aa'])
      .analyze();
    expect(
      exportAxe.violations.map((v) => `${v.id}: ${v.description}`),
      `exported-html-${scheme}`,
    ).toEqual([]);
  }
  // Dark-mode print resets custom properties to high-contrast light print tokens.
  await exportPage.emulateMedia({ colorScheme: 'dark', media: 'print' });
  const exportDarkPrintAxe = await new AxeBuilder({ page: exportPage })
    .withTags(['wcag2a', 'wcag2aa', 'wcag21aa'])
    .analyze();
  expect(
    exportDarkPrintAxe.violations.map((v) => `${v.id}: ${v.description}`),
    'exported-html-dark-print',
  ).toEqual([]);
  await exportPage.emulateMedia({ colorScheme: 'light', media: 'screen' });
  await exportPage.setViewportSize({ width: 320, height: 800 });
  await exportPage.evaluate(() => {
    document.documentElement.style.fontSize = '200%';
  });
  expect(
    await exportPage.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth),
  ).toBe(true);
  await exportPage.close();

  // 7. Standalone project starts OFF and can be enabled; Series toggle propagates default ON.
  await page.goto('/projects');
  await page.getByRole('button', { name: 'Create a project', exact: true }).click();
  await page.getByLabel('Project title', { exact: true }).fill('Standalone Study');
  await page.getByRole('button', { name: 'Create project', exact: true }).click();
  await page.getByRole('link', { name: 'Standalone Study', exact: true }).click();
  await expect(page.locator('.work-record-section')).toContainText('Recording off');
  await page.getByRole('button', { name: 'Enable Project work record', exact: true }).click();
  await expect(page.getByRole('status').first()).toContainText('Enabled Project work record');
  await expect(page.locator('.work-record-section')).toContainText('Recording on');
  await page.getByRole('button', { name: 'Pause Project work record', exact: true }).click();
  await expect(page.getByRole('status').first()).toContainText(
    'Paused Project work record for “Standalone Study”. Existing entries remain intact.',
  );
  await expect(page.locator('.work-record-entry')).toHaveCount(2);

  await page.goto('/projects');
  await page.getByRole('button', { name: 'Create a series', exact: true }).click();
  await page.getByLabel('Series title', { exact: true }).fill('Recorded Lessons');
  await page
    .getByLabel('Enable Project work record by default for projects in this Series', {
      exact: true,
    })
    .check();
  await page.getByRole('button', { name: 'Create series', exact: true }).click();
  await page.getByRole('link', { name: 'Recorded Lessons', exact: true }).click();
  await page.getByLabel('Project title', { exact: true }).fill('Lesson One');
  await page.getByRole('button', { name: 'Create project', exact: true }).click();
  await page.getByRole('link', { name: 'Lesson One', exact: true }).click();
  await expect(page.locator('.work-record-section')).toContainText('Recording on');
  await expect(page.locator('.work-record-section')).toContainText('On by Series default');
});
