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

function inspectZipArchive(zipPath: string): { names: string[]; howToCheck: string } {
  const py =
    process.env.READING_ROOM_PYTHON ||
    (fs.existsSync(path.resolve(process.cwd(), '..', '.venv/bin/python'))
      ? path.resolve(process.cwd(), '..', '.venv/bin/python')
      : 'python3');
  const out = execFileSync(
    py,
    [
      '-c',
      [
        'import json, sys, zipfile',
        'zf = zipfile.ZipFile(sys.argv[1])',
        'names = sorted(zf.namelist())',
        'how = zf.read("how-to-check.html").decode("utf-8") if "how-to-check.html" in names else ""',
        'print(json.dumps({"names": names, "howToCheck": how}))',
      ].join('; '),
      zipPath,
    ],
    { encoding: 'utf-8' },
  );
  return JSON.parse(out) as { names: string[]; howToCheck: string };
}

test('guided Finish and submit end-to-end flow, resume, stamp/seal/reseal, packet, themes, and Zoom reflow', async ({
  page,
  context,
}, testInfo) => {
  await context.grantPermissions(['clipboard-read', 'clipboard-write']);

  const externalRequests: string[] = [];
  page.on('request', (req) => {
    const url = req.url();
    if (
      !url.startsWith('http://127.0.0.1:') &&
      !url.startsWith('http://localhost:') &&
      !url.startsWith('blob:') &&
      !url.startsWith('data:')
    ) {
      externalRequests.push(url);
    }
  });

  // Create uniquely named Course and Project to avoid shared-server collisions
  await page.goto('/projects');
  await page.getByRole('button', { name: 'Create a course', exact: true }).click();
  await page.getByLabel('Term', { exact: true }).fill('Spring 2027');
  await page.getByLabel('Course title', { exact: true }).fill('Guided Finish Seminar 2027');
  await page
    .getByLabel(/Syllabus AI statement/i)
    .fill('AI Assessment Scale Level 2 — AI permitted for brainstorming and proofreading only.');
  await page.getByRole('button', { name: 'Create course', exact: true }).click();
  await expect(page.getByRole('status').first()).toContainText(
    'Created course “Guided Finish Seminar 2027”',
  );

  await page.getByRole('link', { name: 'Guided Finish Seminar 2027', exact: true }).click();
  await page.getByLabel('Project title', { exact: true }).fill('Guided Finish Capstone Essay');
  await page.getByRole('button', { name: 'Create project', exact: true }).click();
  await expect(page.getByRole('status').first()).toContainText(
    'Created project “Guided Finish Capstone Essay”',
  );
  await page.getByRole('link', { name: 'Guided Finish Capstone Essay', exact: true }).click();

  // Open Finish and submit from the Project page
  await page.getByRole('link', { name: 'Open Finish and submit', exact: true }).click();
  await expect(
    page.getByRole('heading', {
      level: 1,
      name: /Finish and submit — Guided Finish Capstone Essay/i,
    }),
  ).toBeVisible();

  // Verify all 5 headed steps are present
  await expect(
    page.getByRole('heading', { level: 2, name: /Step 1: Ready-to-submit check/i }),
  ).toBeVisible();
  await expect(
    page.getByRole('heading', { level: 2, name: /Step 2: AI disclosure/i }),
  ).toBeVisible();
  await expect(
    page.getByRole('heading', {
      level: 2,
      name: /Step 3: Protect your record's timing \(optional\)/i,
    }),
  ).toBeVisible();
  await expect(
    page.getByRole('heading', { level: 2, name: /Step 4: Seal the file you're turning in/i }),
  ).toBeVisible();
  await expect(
    page.getByRole('heading', { level: 2, name: /Step 5: Save the Record packet/i }),
  ).toBeVisible();

  // Step 1: Run ready-to-submit check on pasted synthetic draft
  await page.getByLabel('Paste draft text', { exact: true }).check();
  await page
    .getByLabel('Paste draft text', { exact: true })
    .nth(1)
    .fill(
      '# Guided Finish Capstone Essay\n\nThis synthetic essay contains no unverified quotations.\n',
    );
  await page.getByRole('button', { name: 'Run ready-to-submit check', exact: true }).click();
  await expect(page.locator('#step-ready_check')).toHaveAttribute('data-step-status', 'done');

  // Step 2: Review local template, select disclosure text, edit and save final wording
  const disclosureTextarea = page.getByLabel('AI disclosure wording (editable)', { exact: true });
  const initialTemplate = await disclosureTextarea.inputValue();
  expect(initialTemplate).toContain('Record limits:');
  expect(initialTemplate).toContain('AI Assessment Scale Level 2');

  const editedDisclosure =
    'I conducted all research and writing for this capstone essay myself. ' +
    'No generative AI assistance is recorded in this project work record. ' +
    'Record limits: this summary covers only what was recorded in this project work record.';
  await disclosureTextarea.fill(editedDisclosure);

  await page.getByRole('button', { name: 'Select disclosure text', exact: true }).click();
  const selectionInfo = await disclosureTextarea.evaluate((el) => {
    if (!(el instanceof HTMLTextAreaElement)) return { focused: false, start: -1, end: -1, len: 0 };
    return {
      focused: document.activeElement === el,
      start: el.selectionStart,
      end: el.selectionEnd,
      len: el.value.length,
    };
  });
  expect(selectionInfo.focused).toBe(true);
  expect(selectionInfo.start).toBe(0);
  expect(selectionInfo.end).toBe(selectionInfo.len);

  await page.getByRole('button', { name: 'Save final wording', exact: true }).click();
  await expect(page.locator('#step-disclosure')).toHaveAttribute('data-step-status', 'done');

  // Reload to prove resumable persistence of steps + author's final disclosure wording
  await page.reload();
  await expect(page.locator('#step-ready_check')).toHaveAttribute('data-step-status', 'done');
  await expect(page.locator('#step-disclosure')).toHaveAttribute('data-step-status', 'done');
  await expect(disclosureTextarea).toHaveValue(editedDisclosure);

  // Step 3: Create pre-seal Record stamp, copy reference line, and inspect mailto: link
  await page.getByRole('button', { name: 'Create Record stamp', exact: true }).click();
  await expect(page.locator('#step-stamp')).toHaveAttribute('data-step-status', 'done');
  const stampInput = page.getByLabel('Single line to paste at the end of your AI disclosure', {
    exact: true,
  });
  const copyLine = await stampInput.inputValue();
  expect(copyLine).toMatch(/^Work record reference: RRFP1 /);

  await page.getByRole('button', { name: 'Copy line for your disclosure', exact: true }).click();
  const clipboardValue = await page.evaluate(() => navigator.clipboard.readText());
  expect(clipboardValue).toBe(copyLine);

  const emailHref = await page
    .getByRole('link', { name: 'Email it to yourself', exact: true })
    .getAttribute('href');
  expect(emailHref?.startsWith('mailto:?')).toBe(true);

  // Step 4: Seal exact exported .docx, then edit disclosure and verify reseal flow
  await expect(page.getByTestId('finish-exact-file-notice')).toContainText(
    'Upload this exact file. If you change it, seal it again.',
  );
  const docxV1Path = testInfo.outputPath('guided-final-v1.docx');
  fs.writeFileSync(
    docxV1Path,
    makeMinimalDocx(['Guided Finish Capstone Essay', editedDisclosure, copyLine]),
  );
  await page
    .getByLabel('Exact exported file to turn in (.docx or .pdf)', { exact: true })
    .setInputFiles(docxV1Path);
  await page.getByRole('button', { name: 'Seal this file', exact: true }).click();
  await expect(page.locator('#step-seal')).toHaveAttribute('data-step-status', 'done');
  await expect(page.getByTestId('finish-seal-result')).toContainText('guided-final-v1.docx');

  // Updating disclosure triggers reseal recommendation
  await disclosureTextarea.fill(`${editedDisclosure} Added final revision note.`);
  await page.getByRole('button', { name: 'Save final wording', exact: true }).click();
  await expect(page.getByTestId('finish-reseal-warning')).toBeVisible();
  await expect(page.locator('#step-seal')).toHaveAttribute('data-step-status', 'needs_attention');

  const docxV2Path = testInfo.outputPath('guided-final-v2.docx');
  fs.writeFileSync(
    docxV2Path,
    makeMinimalDocx([
      'Guided Finish Capstone Essay (Revised)',
      `${editedDisclosure} Added final revision note.`,
      copyLine,
    ]),
  );
  await page
    .getByLabel('Exact exported file to turn in (.docx or .pdf)', { exact: true })
    .setInputFiles(docxV2Path);
  await page.getByRole('button', { name: 'Reseal updated file', exact: true }).click();
  await expect(page.locator('#step-seal')).toHaveAttribute('data-step-status', 'done');
  await expect(page.getByTestId('finish-seal-result')).toContainText('guided-final-v2.docx');
  await expect(page.getByTestId('finish-seal-result')).toContainText('2');

  // Step 5: Save Record packet (.zip) + verify how-to-check.html & zero verifier inside zip
  const packetDownloadPromise = page.waitForEvent('download');
  await page.getByRole('button', { name: 'Save Record packet (.zip)', exact: true }).click();
  const packetDownload = await packetDownloadPromise;
  const savedZipPath = testInfo.outputPath(packetDownload.suggestedFilename());
  await packetDownload.saveAs(savedZipPath);
  await expect(page.locator('#step-packet')).toHaveAttribute('data-step-status', 'done');

  const zipContents = inspectZipArchive(savedZipPath);
  expect(zipContents.names).toContain('index.html');
  expect(zipContents.names).toContain('index.md');
  expect(zipContents.names).toContain('how-to-check.html');
  expect(zipContents.names).toContain('manifest.json');
  expect(zipContents.names.some((n) => n.includes('work-record-verifier.html'))).toBe(false);
  expect(zipContents.howToCheck.toLowerCase()).not.toContain('<script');
  expect(zipContents.howToCheck.toLowerCase()).toContain('work record reference');

  // Download standalone no-install checker separately
  const verifierDownloadPromise = page.waitForEvent('download');
  await page.getByRole('link', { name: 'Download no-install checker', exact: true }).click();
  const verifierDownload = await verifierDownloadPromise;
  expect(verifierDownload.suggestedFilename()).toBe('work-record-verifier.html');

  // Step-jump navigation moves keyboard focus to the step heading
  await page.locator('.finish-step-nav a[href="#step-seal"]').click();
  await expect(page.locator('#step-seal-heading')).toBeFocused();

  // Automated Axe WCAG 2.1 AA across Paper, Dark, and High-contrast themes (automated checks only)
  const appearanceSelect = page.getByLabel('Appearance', { exact: true });
  for (const theme of ['paper', 'dark', 'high-contrast']) {
    await appearanceSelect.selectOption(theme);
    const axePage = await new AxeBuilder({ page })
      .withTags(['wcag2a', 'wcag2aa', 'wcag21aa'])
      .analyze();
    expect(axePage.violations, `Axe page violations in theme ${theme}`).toEqual([]);
    const axeMain = await new AxeBuilder({ page })
      .include('#main')
      .withTags(['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa'])
      .analyze();
    expect(axeMain.violations, `Axe #main violations in theme ${theme}`).toEqual([]);
  }
  await appearanceSelect.selectOption('paper');

  // Automated Axe WCAG 2.1 A+AA + 320px/200% zoom reflow on how-to-check.html (light & dark)
  const guidePage = await context.newPage();
  await guidePage.setContent(zipContents.howToCheck);
  for (const colorScheme of ['light', 'dark'] as const) {
    await guidePage.emulateMedia({ colorScheme });
    const guideAxe = await new AxeBuilder({ page: guidePage })
      .withTags(['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa'])
      .analyze();
    expect(guideAxe.violations, `how-to-check.html Axe violations (${colorScheme})`).toEqual([]);
  }
  await guidePage.setViewportSize({ width: 320, height: 800 });
  await guidePage.evaluate(() => {
    document.documentElement.style.fontSize = '200%';
  });
  expect(
    await guidePage.evaluate(() => document.documentElement.scrollWidth - window.innerWidth),
    'how-to-check.html horizontal overflow at 320px/200% zoom',
  ).toBeLessThanOrEqual(1);
  await guidePage.close();

  // 200% and 300% Zoom reflow checks (zero horizontal overflow at 426px, 320px, and 320px @ 200% font size)
  for (const width of [426, 320]) {
    await page.setViewportSize({ width, height: 720 });
    const overflow = await page.evaluate(
      () => document.documentElement.scrollWidth - window.innerWidth,
    );
    expect(overflow, `Horizontal overflow at ${width}px`).toBeLessThanOrEqual(1);
  }
  await page.setViewportSize({ width: 320, height: 800 });
  await page.evaluate(() => {
    document.documentElement.style.fontSize = '200%';
  });
  const zoomOverflow = await page.evaluate(
    () => document.documentElement.scrollWidth - window.innerWidth,
  );
  expect(zoomOverflow, 'Horizontal overflow at 320px + 200% font size').toBeLessThanOrEqual(1);
  await page.evaluate(() => {
    document.documentElement.style.fontSize = '';
  });

  expect(externalRequests).toEqual([]);
});
