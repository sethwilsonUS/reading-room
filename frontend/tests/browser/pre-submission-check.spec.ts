import { expect, test } from '@playwright/test';
import AxeBuilder from '@axe-core/playwright';

function crc32(buf: Buffer): number {
  let crc = 0xffffffff;
  for (let i = 0; i < buf.length; i += 1) {
    crc ^= buf[i];
    for (let bit = 0; bit < 8; bit += 1) {
      crc = (crc >>> 1) ^ (crc & 1 ? 0xedb88320 : 0);
    }
  }
  return (crc ^ 0xffffffff) >>> 0;
}

function makeStoredZip(entries: Array<{ name: string; content: string }>): Buffer {
  const localParts: Buffer[] = [];
  const centralParts: Buffer[] = [];
  let offset = 0;

  for (const entry of entries) {
    const nameBuf = Buffer.from(entry.name, 'utf-8');
    const dataBuf = Buffer.from(entry.content, 'utf-8');
    const crc = crc32(dataBuf);

    const localHeader = Buffer.alloc(30);
    localHeader.writeUInt32LE(0x04034b50, 0);
    localHeader.writeUInt16LE(20, 4);
    localHeader.writeUInt16LE(0, 6);
    localHeader.writeUInt16LE(0, 8);
    localHeader.writeUInt16LE(0, 10);
    localHeader.writeUInt16LE(0, 12);
    localHeader.writeUInt32LE(crc, 14);
    localHeader.writeUInt32LE(dataBuf.length, 18);
    localHeader.writeUInt32LE(dataBuf.length, 22);
    localHeader.writeUInt16LE(nameBuf.length, 26);
    localHeader.writeUInt16LE(0, 28);
    localParts.push(localHeader, nameBuf, dataBuf);

    const centralHeader = Buffer.alloc(46);
    centralHeader.writeUInt32LE(0x02014b50, 0);
    centralHeader.writeUInt16LE(20, 4);
    centralHeader.writeUInt16LE(20, 6);
    centralHeader.writeUInt16LE(0, 8);
    centralHeader.writeUInt16LE(0, 10);
    centralHeader.writeUInt16LE(0, 12);
    centralHeader.writeUInt16LE(0, 14);
    centralHeader.writeUInt32LE(crc, 16);
    centralHeader.writeUInt32LE(dataBuf.length, 20);
    centralHeader.writeUInt32LE(dataBuf.length, 24);
    centralHeader.writeUInt16LE(nameBuf.length, 28);
    centralHeader.writeUInt16LE(0, 30);
    centralHeader.writeUInt16LE(0, 32);
    centralHeader.writeUInt16LE(0, 34);
    centralHeader.writeUInt16LE(0, 36);
    centralHeader.writeUInt32LE(0, 38);
    centralHeader.writeUInt32LE(offset, 42);
    centralParts.push(centralHeader, nameBuf);

    offset += localHeader.length + nameBuf.length + dataBuf.length;
  }

  const centralBuf = Buffer.concat(centralParts);
  const eocd = Buffer.alloc(22);
  eocd.writeUInt32LE(0x06054b50, 0);
  eocd.writeUInt16LE(0, 4);
  eocd.writeUInt16LE(0, 6);
  eocd.writeUInt16LE(entries.length, 8);
  eocd.writeUInt16LE(entries.length, 10);
  eocd.writeUInt32LE(centralBuf.length, 12);
  eocd.writeUInt32LE(offset, 16);
  eocd.writeUInt16LE(0, 20);

  return Buffer.concat([...localParts, centralBuf, eocd]);
}

function makeSyntheticDocx(paragraphText: string): Buffer {
  return makeStoredZip([
    {
      name: '[Content_Types].xml',
      content:
        '<Types xmlns="http://schemas.openxmlformats.org/package/content-types">' +
        '<Default Extension="xml" ContentType="application/xml"/></Types>',
    },
    {
      name: 'word/document.xml',
      content:
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">' +
        `<w:body><w:p><w:r><w:t>${paragraphText}</w:t></w:r></w:p></w:body></w:document>`,
    },
  ]);
}

test('pre-submission check flow, remediation to ready, assistive-tech persistence, docx upload, reflow, print, and accessibility', async ({
  page,
}, testInfo) => {
  const suffix = testInfo.repeatEachIndex > 0 ? ` ${testInfo.repeatEachIndex + 1}` : '';
  const courseTitle = `Pre-Submission Seminar${suffix}`;
  const projectTitle = `Pre-Sub Essay${suffix}`;
  await page.goto('/projects');
  await page.getByRole('button', { name: 'Create a course', exact: true }).click();
  await page.getByLabel('Term', { exact: true }).fill('Spring 2027');
  await page.getByLabel('Course title', { exact: true }).fill(courseTitle);
  await page
    .getByLabel(/Syllabus AI statement/i)
    .fill(
      'Course follows AI Assessment Scale Level 2: brainstorming and local proofreading permitted.',
    );
  await page.getByRole('button', { name: 'Create course', exact: true }).click();
  await expect(page.getByRole('status').first()).toContainText(
    `Created course “${courseTitle}” (Spring 2027).`,
  );

  await page.getByRole('link', { name: courseTitle, exact: true }).click();
  await page.getByLabel('Project title', { exact: true }).fill(projectTitle);
  await page.getByRole('button', { name: 'Create project', exact: true }).click();
  await expect(page.getByRole('status').first()).toContainText(
    `Created project “${projectTitle}” in this course.`,
  );

  await page.getByRole('link', { name: projectTitle, exact: true }).click();
  await expect(page.getByRole('heading', { name: projectTitle, level: 1 })).toBeVisible();

  const preSubSection = page.locator('.pre-submission-section');
  await expect(
    preSubSection.getByRole('heading', { name: 'Ready-to-submit check', level: 2 }),
  ).toBeVisible();

  // Assistive technology toggle starts OFF by default.
  const assistiveToggle = preSubSection.getByLabel(
    /Include optional assistive-technology disclosure sentence/i,
  );
  await expect(assistiveToggle).not.toBeChecked();

  // Run check on pasted Markdown draft with one wording mismatch, one verified quote, and two footnotes
  // (one verified bibliographic year/edition mismatch + one outside source not in library).
  await preSubSection
    .getByLabel(/Or paste Markdown \/ plain-text draft/i)
    .fill(
      [
        'Verified: "Silver bells mark the morning." (Jane Doe, sec. "Another chapter").',
        'Drift: "Copper eagles gather beside the river." (Jane Doe, sec. "A gathering").',
        'Ferry record.[^1] Outside reference.[^2]',
        '[^1]: Morgan Reed, *Cedar Bridge* (Harbor Press, 1997), 12.',
        '[^2]: External Author, *Unowned Monograph* (Outside Press, 2018), 44.',
      ].join('\n\n'),
    );
  await preSubSection
    .getByRole('button', { name: 'Run ready-to-submit check', exact: true })
    .click();

  await expect(
    preSubSection.getByText('Review recommended (soft gate)', { exact: true }),
  ).toBeVisible();
  await expect(preSubSection.getByText(/AI Assessment Scale Level 2/)).toHaveCount(2);
  await expect(
    preSubSection.getByRole('heading', { name: 'Footnote bibliographic-fact check', level: 3 }),
  ).toBeVisible();
  await expect(preSubSection).toContainText('Verified library metadata');
  await expect(preSubSection).toContainText('Not checked: not in your library');

  // Focus lands on the report heading for keyboard/screen-reader continuity.
  await expect(
    preSubSection.getByRole('heading', { name: /Ready-to-submit report:/, level: 3 }),
  ).toBeFocused();

  // Verify Work record export remains completely unblocked despite Review recommended (soft gate).
  await expect(page.getByRole('button', { name: 'Export work record', exact: true })).toBeEnabled();

  // Toggle optional assistive-technology disclosure ON, verify neutral sentence, reload, and confirm persistence.
  await assistiveToggle.click();
  const disclosureTextarea = preSubSection.getByLabel(/AI disclosure draft \(2–4 sentences/i);
  await expect(disclosureTextarea).toHaveValue(
    /I used assistive technology to read and write; it did not generate content\./,
  );
  await page.reload();
  await expect(
    page
      .locator('.pre-submission-section')
      .getByLabel(/Include optional assistive-technology disclosure sentence/i),
  ).toBeChecked();

  // Turn assistive-technology sentence back OFF cleanly.
  await page
    .locator('.pre-submission-section')
    .getByLabel(/Include optional assistive-technology disclosure sentence/i)
    .click();
  await expect(
    page
      .locator('.pre-submission-section')
      .getByLabel(/Include optional assistive-technology disclosure sentence/i),
  ).not.toBeChecked();

  // Upload a synthetic .docx draft with one wording discrepancy, acknowledge it -> Ready (soft gate).
  const docxBytes = makeSyntheticDocx(
    'Draft note: "Copper eagles gather beside the river." (Jane Doe, sec. "A gathering").',
  );
  await page.locator('.pre-submission-section input[type="file"]').setInputFiles({
    name: 'paper.docx',
    mimeType: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    buffer: docxBytes,
  });
  await page
    .locator('.pre-submission-section')
    .getByRole('button', { name: 'Run ready-to-submit check', exact: true })
    .click();

  const preSubAfterDocx = page.locator('.pre-submission-section');
  await expect(
    preSubAfterDocx.getByRole('heading', { name: 'Ready-to-submit report: paper.docx', level: 3 }),
  ).toBeVisible();
  await preSubAfterDocx
    .getByRole('button', { name: 'Acknowledge with reason', exact: true })
    .first()
    .click();
  await preSubAfterDocx
    .getByLabel(/Reason for acknowledging/i)
    .fill('Intentional synthetic browser test paraphrase.');
  await preSubAfterDocx.getByRole('button', { name: 'Save acknowledgment', exact: true }).click();
  await expect(preSubAfterDocx.getByText('Ready (soft gate)', { exact: true })).toBeVisible();

  // Adding a Manual AI entry in WorkRecordSection immediately marks the pre-submission report stale.
  await page.locator('#manual-ai-date').fill('2026-12-06');
  await page.locator('#manual-ai-tool').fill('Synthetic Assistant');
  await page.locator('#manual-ai-description').fill('Brainstormed synthetic outline.');
  await page.getByRole('button', { name: 'Add Manual AI entry', exact: true }).click();
  await expect(preSubAfterDocx.getByText('Stale — re-run check', { exact: true })).toBeVisible();
  await expect(
    preSubAfterDocx.getByText(/Work record changed since this check — re-run before exporting\./),
  ).toBeVisible();
  await expect(preSubAfterDocx.getByRole('button', { name: 'Copy AI disclosure' })).toBeDisabled();

  // Re-running check updates disclosure with the new Manual AI entry and restores Ready status.
  await preSubAfterDocx.getByRole('button', { name: 'Re-run check', exact: true }).click();
  await expect(preSubAfterDocx.getByText('Ready (soft gate)', { exact: true })).toBeVisible();
  await expect(preSubAfterDocx.getByRole('button', { name: 'Copy AI disclosure' })).toBeEnabled();
  await expect(preSubAfterDocx.getByLabel(/AI disclosure draft \(2–4 sentences/i)).toHaveValue(
    /Synthetic Assistant/,
  );

  // Verify heading hierarchy has zero skipped levels (e.g., h2 -> h4).
  const headingLevels = await page.evaluate(() =>
    Array.from(document.querySelectorAll('h1, h2, h3, h4, h5, h6')).map((el) =>
      Number(el.tagName.slice(1)),
    ),
  );
  for (let i = 1; i < headingLevels.length; i += 1) {
    expect(headingLevels[i]).toBeLessThanOrEqual(headingLevels[i - 1] + 1);
  }

  // Print hides input form & assistive preference while keeping report visible.
  await page.emulateMedia({ media: 'print' });
  await expect(preSubAfterDocx.locator('.pre-submission-form')).toBeHidden();
  await expect(preSubAfterDocx.locator('.pre-submission-report')).toBeVisible();
  await page.emulateMedia({ media: 'screen' });

  // 320px viewport + 200% font size zoom reflow check.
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

  // Axe accessibility checks across all three themes.
  for (const theme of ['paper', 'dark', 'high-contrast'] as const) {
    await page.getByLabel('Appearance').selectOption(theme);
    const axe = await new AxeBuilder({ page })
      .withTags(['wcag2a', 'wcag2aa', 'wcag21aa'])
      .analyze();
    expect(
      axe.violations.map((v) => `${v.id}: ${v.description}`),
      `pre-submission-${theme}`,
    ).toEqual([]);
  }
});
