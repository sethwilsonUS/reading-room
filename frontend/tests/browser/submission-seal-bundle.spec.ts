import { expect, test } from '@playwright/test';
import AxeBuilder from '@axe-core/playwright';
import { execFileSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';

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

function makeMinimalDocx(paragraphs: string[]): Buffer {
  const esc = (s: string) => s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
  const body = paragraphs.map((p) => `<w:p><w:r><w:t>${esc(p)}</w:t></w:r></w:p>`).join('');
  const entries = [
    {
      name: '[Content_Types].xml',
      content:
        '<?xml version="1.0" encoding="UTF-8"?>' +
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">' +
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>' +
        '<Default Extension="xml" ContentType="application/xml"/>' +
        '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>' +
        '</Types>',
    },
    {
      name: '_rels/.rels',
      content:
        '<?xml version="1.0" encoding="UTF-8"?>' +
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">' +
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>' +
        '</Relationships>',
    },
    {
      name: 'word/document.xml',
      content:
        '<?xml version="1.0" encoding="UTF-8"?>' +
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">' +
        `<w:body>${body}</w:body></w:document>`,
    },
  ];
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
    localHeader.writeUInt32LE(crc, 14);
    localHeader.writeUInt32LE(dataBuf.length, 18);
    localHeader.writeUInt32LE(dataBuf.length, 22);
    localHeader.writeUInt16LE(nameBuf.length, 26);
    localParts.push(localHeader, nameBuf, dataBuf);

    const centralHeader = Buffer.alloc(46);
    centralHeader.writeUInt32LE(0x02014b50, 0);
    centralHeader.writeUInt16LE(20, 4);
    centralHeader.writeUInt16LE(20, 6);
    centralHeader.writeUInt32LE(crc, 16);
    centralHeader.writeUInt32LE(dataBuf.length, 20);
    centralHeader.writeUInt32LE(dataBuf.length, 24);
    centralHeader.writeUInt16LE(nameBuf.length, 28);
    centralHeader.writeUInt32LE(offset, 42);
    centralParts.push(centralHeader, nameBuf);
    offset += localHeader.length + nameBuf.length + dataBuf.length;
  }
  const centralBuf = Buffer.concat(centralParts);
  const eocd = Buffer.alloc(22);
  eocd.writeUInt32LE(0x06054b50, 0);
  eocd.writeUInt16LE(entries.length, 8);
  eocd.writeUInt16LE(entries.length, 10);
  eocd.writeUInt32LE(centralBuf.length, 12);
  eocd.writeUInt32LE(offset, 16);
  return Buffer.concat([...localParts, centralBuf, eocd]);
}

function extractZipEntryText(zipPath: string, entryName: string): string {
  const venvPy = path.resolve(process.cwd(), '..', '.venv/bin/python');
  const py = fs.existsSync(venvPy) ? venvPy : 'python3';
  return execFileSync(
    py,
    [
      '-c',
      'import sys, zipfile; zf = zipfile.ZipFile(sys.argv[1]); print(zf.read(sys.argv[2]).decode("utf-8"))',
      zipPath,
      entryName,
    ],
    { encoding: 'utf-8' },
  );
}

test('submission seal workflow, post-seal fingerprint, exported zip bundle, and offline bundle HTML accessibility', async ({
  page,
  context,
}, testInfo) => {
  await context.grantPermissions(['clipboard-read', 'clipboard-write']);

  await page.goto('/projects');
  await page.getByRole('button', { name: 'Create a course', exact: true }).click();
  await page.getByLabel('Term', { exact: true }).fill('Spring 2027');
  await page.getByLabel('Course title', { exact: true }).fill('Seminar 401');
  await page
    .getByLabel(/Syllabus Project AI policy/i)
    .fill('AIAS Level 2: Proofreading only with disclosure.');
  await page.getByRole('button', { name: 'Create course', exact: true }).click();
  await expect(page.getByRole('status').first()).toContainText('Created course “Seminar 401”');

  await page.getByRole('link', { name: 'Seminar 401', exact: true }).click();
  await page.getByLabel('Project title', { exact: true }).fill('Sealed Browser Essay');
  await page.getByRole('button', { name: 'Create project', exact: true }).click();
  await expect(page.getByRole('status').first()).toContainText(
    'Created project “Sealed Browser Essay”',
  );

  await page.getByRole('link', { name: 'Sealed Browser Essay', exact: true }).click();
  const sealSection = page.locator('.submission-seal-section');
  await expect(sealSection).toBeVisible();

  const docxPath = testInfo.outputPath('final-submission.docx');
  const paddedParas = Array.from(
    { length: 800 },
    (_, i) => `Submitted final browser essay paragraph ${i + 1} verifying large upload path.`,
  );
  const docxBuf = makeMinimalDocx(paddedParas);
  expect(docxBuf.byteLength).toBeGreaterThan(36_000);
  fs.writeFileSync(docxPath, docxBuf);

  await sealSection.getByLabel(/Attach final submitted file/i).setInputFiles(docxPath);
  await sealSection
    .getByLabel(/Finalized AI disclosure statement/i)
    .fill('Used local library checks only; prose is my own.');
  await sealSection.getByLabel(/Submission note/i).fill('Browser E2E submission');
  await sealSection.getByRole('button', { name: 'Mark submitted & seal record' }).click();

  await expect(sealSection.getByText('Sealed locally')).toBeVisible();
  await expect(sealSection.getByText('final-submission.docx')).toBeVisible();
  await expect(
    sealSection.getByText(/Meant for a separately timestamped submission comment or email/i),
  ).toBeVisible();

  const fpValue = await sealSection
    .getByLabel('Post-seal work record reference (Record stamp)')
    .inputValue();
  expect(fpValue).toMatch(/^RRFP1 /);

  await sealSection.getByRole('button', { name: 'Copy work record reference' }).click();
  await expect(
    sealSection.getByText('Post-seal work record reference (Record stamp) copied.'),
  ).toBeVisible();

  // Verify Project page axe-core across themes and 320px/200% zoom reflow.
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

  for (const theme of ['paper', 'dark', 'high-contrast'] as const) {
    await page.getByLabel('Appearance').selectOption(theme);
    const axe = await new AxeBuilder({ page })
      .withTags(['wcag2a', 'wcag2aa', 'wcag21aa'])
      .analyze();
    expect(axe.violations, `submission-seal-${theme}`).toEqual([]);
  }

  // Download self-contained bundle zip and test extracted offline index.html!
  const downloadPromise = page.waitForEvent('download');
  await sealSection.getByRole('button', { name: 'Export Record packet (.zip)' }).click();
  const download = await downloadPromise;
  expect(download.suggestedFilename()).toMatch(/^submission-bundle-.*\.zip$/);
  const zipSavePath = testInfo.outputPath(path.basename(download.suggestedFilename()));
  await download.saveAs(zipSavePath);

  const bundleHtml = extractZipEntryText(zipSavePath, 'index.html');
  expect(bundleHtml).not.toMatch(/<\s*script\b/i);
  const manifestJson = extractZipEntryText(zipSavePath, 'manifest.json');
  const manifest = JSON.parse(manifestJson);
  expect(manifest.submission_seal.raw_filename).toBe('final-submission.docx');

  // Open standalone offline index.html directly in a new page and run heading + reflow + light/dark axe checks!
  const bundlePage = await context.newPage();
  const externalRequests: string[] = [];
  bundlePage.on('request', (req) => {
    const url = req.url();
    if (url.startsWith('http://') || url.startsWith('https://')) {
      externalRequests.push(url);
    }
  });
  await bundlePage.setContent(bundleHtml, { waitUntil: 'load' });
  expect(externalRequests).toEqual([]);
  await expect(bundlePage.locator('h1')).toHaveCount(1);

  const bundleHeadings = await bundlePage.evaluate(() =>
    Array.from(document.querySelectorAll('h1, h2, h3, h4, h5, h6')).map((el) =>
      Number(el.tagName.slice(1)),
    ),
  );
  for (let i = 1; i < bundleHeadings.length; i += 1) {
    expect(bundleHeadings[i]).toBeLessThanOrEqual(bundleHeadings[i - 1] + 1);
  }

  for (const colorScheme of ['light', 'dark'] as const) {
    await bundlePage.emulateMedia({ colorScheme });
    const bundleAxe = await new AxeBuilder({ page: bundlePage })
      .withTags(['wcag2a', 'wcag2aa', 'wcag21aa'])
      .analyze();
    expect(bundleAxe.violations, `bundle-html-${colorScheme}`).toEqual([]);
  }
  await bundlePage.emulateMedia({ media: 'print' });
  await expect(bundlePage.locator('nav.bundle-toc')).toBeHidden();
  await bundlePage.emulateMedia({ media: 'screen' });
  await bundlePage.setViewportSize({ width: 320, height: 800 });
  await bundlePage.evaluate(() => {
    document.documentElement.style.fontSize = '200%';
  });
  expect(
    await bundlePage.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth),
  ).toBe(true);
});
