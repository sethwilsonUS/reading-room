import { expect, test } from '@playwright/test';
import AxeBuilder from '@axe-core/playwright';

test('Check & Proofread Studio covers all intake paths, permission denial, quotation check, draft snapshot, BYO-agent passes, print, 200–300% zoom reflow, and all themes', async ({
  page,
}, testInfo) => {
  const suffix = testInfo.repeatEachIndex > 0 ? ` ${testInfo.repeatEachIndex + 1}` : '';
  const courseTitle = `Studio Seminar${suffix}`;
  const projectTitle = `Studio Paper${suffix}`;
  const externalRequests: string[] = [];
  page.on('request', (req) => {
    const url = req.url();
    if (url.startsWith('http://') || url.startsWith('https://')) {
      const host = new URL(url).hostname;
      if (host !== '127.0.0.1' && host !== 'localhost' && host !== '::1') {
        externalRequests.push(url);
      }
    }
  });

  // 1. Create a course & project, then seed an earlier Agent CLI BYO-agent pass
  await page.goto('/projects');
  await page.getByRole('button', { name: 'Create a course', exact: true }).click();
  await page.getByLabel('Term', { exact: true }).fill('Spring 2027');
  await page.getByLabel('Course title', { exact: true }).fill(courseTitle);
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
  const projectUrl = new URL(page.url());
  const projectId = decodeURIComponent(projectUrl.pathname.split('/').pop() || '');
  expect(projectId).toBeTruthy();

  await page.evaluate(async (pid) => {
    const res = await fetch('/__testing/studio-seed-pass', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ project_id: pid }),
    });
    if (!res.ok) throw new Error(`Seed failed: ${res.status}`);
  }, projectId);

  // 2. Open Check & Proofread Studio from the project page
  await page.getByRole('link', { name: 'Open Check & Proofread Studio', exact: true }).click();
  await expect(
    page.getByRole('heading', { name: 'Check & Proofread Studio', level: 1 }),
  ).toBeVisible();

  // Earlier Agent CLI proofreading pass and reconciliation appear with status
  await expect(
    page.getByRole('heading', { name: 'Earlier proofreading passes and reconciliations (1)' }),
  ).toBeVisible();
  await expect(page.locator('.studio-passes-list')).toContainText('Agent CLI (codex-proofreader)');
  await expect(page.locator('.studio-passes-list')).toContainText('Provisional reconciliation');
  await expect(page.locator('.studio-passes-list')).toContainText('byo-after.md');

  // 3. Test macOS Downloads permission-denied handling
  await page.evaluate(async () => {
    await fetch('/__testing/studio-downloads-mode', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ permission_denied: true }),
    });
  });
  await page.getByRole('button', { name: 'Latest draft in Downloads', exact: true }).click();
  await expect(page.getByRole('alert').first()).toContainText('System Settings');
  await expect(page.locator('.studio-download-result--permission')).toContainText(
    'Files and Folders',
  );

  // Restore Downloads access and preview newest .md draft before use
  await page.evaluate(async () => {
    await fetch('/__testing/studio-downloads-mode', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ permission_denied: false }),
    });
  });
  await page.getByRole('button', { name: 'Try again', exact: true }).click();
  await expect(page.locator('.studio-download-result')).toContainText('seminar-draft-latest.md');
  await expect(page.locator('.studio-download-result time')).toBeVisible();

  // Confirm "Use this draft"
  await page.getByRole('button', { name: 'Use this draft', exact: true }).click();
  await expect(
    page.getByRole('heading', { name: 'Selected draft: seminar-draft-latest.md' }),
  ).toBeVisible();

  // 4. Run quotation & footnote check on the confirmed Downloads draft & acknowledge findings
  await page.getByRole('button', { name: 'Check quotations & footnotes', exact: true }).click();
  await expect(page.getByRole('status').first()).toContainText(
    'Checked 2 quotations (1 open discrepancy) and 3 footnotes (1 bibliographic mismatch, 1 not in library) in “seminar-draft-latest.md”.',
  );
  await expect(page.locator('.quotation-report-list')).toContainText(
    'Replaced source “birds” with draft “eagles”',
  );

  // Footnote bibliographic-fact check displays verified mismatch, recorded-unverified match, and outside source
  await expect(
    page.getByRole('heading', { name: 'Footnote check report — seminar-draft-latest.md' }),
  ).toBeVisible();
  const fnMismatchCard = page.locator('.footnote-check-item--mismatch');
  await expect(fnMismatchCard).toContainText('Verified library metadata');
  await expect(fnMismatchCard).toContainText(
    'Note 2 says 1997; the matched library copy is the 2nd edition, 2004 (verified).',
  );
  await expect(page.locator('.footnote-check-item--not_in_library')).toContainText(
    'Not checked: not in your library',
  );
  await expect(page.locator('.footnote-check-item--matched_unverified')).toContainText(
    'Recorded metadata (not yet verified)',
  );

  const driftCard = page.locator('.quotation-check-item--wording_drift');
  await driftCard.getByRole('button', { name: 'Acknowledge discrepancy', exact: true }).click();
  await driftCard
    .getByLabel(/Reason for acknowledging without verifying/i)
    .fill('Intentional draft paraphrase in Studio check.');
  await driftCard.getByRole('button', { name: 'Save acknowledgment', exact: true }).click();
  await expect(driftCard.getByText('Acknowledged (not verified)')).toBeVisible();
  await expect(
    driftCard.getByRole('button', { name: 'Reopen discrepancy', exact: true }),
  ).toBeFocused();

  // Acknowledge the footnote mismatch and confirm focus moves to Reopen footnote finding
  await fnMismatchCard
    .getByRole('button', { name: 'Acknowledge footnote finding', exact: true })
    .click();
  await fnMismatchCard
    .getByLabel(/Reason for acknowledging without verifying/i)
    .fill('Checking 1997 pagination offline.');
  await fnMismatchCard.getByRole('button', { name: 'Save acknowledgment', exact: true }).click();
  await expect(fnMismatchCard.getByText('Acknowledged (not verified)')).toBeVisible();
  await expect(
    fnMismatchCard.getByRole('button', { name: 'Reopen footnote finding', exact: true }),
  ).toBeFocused();

  // 5. Save draft snapshot and verify it persists after reload
  await page.getByLabel(/Snapshot note/i).fill('Snapshot from Downloads export');
  await page.getByRole('button', { name: 'Save draft snapshot', exact: true }).click();
  await expect(page.getByRole('status').first()).toContainText(
    'Saved .md draft snapshot “seminar-draft-latest.md”',
  );
  await expect(page.getByRole('heading', { name: 'Saved draft snapshots (2)' })).toBeVisible();
  await expect(page.locator('.studio-snapshot-list')).toContainText(
    'Snapshot from Downloads export',
  );

  // 6. Test keyboard file picker intake
  await page.getByLabel(/Choose a draft file/i).setInputFiles({
    name: 'picked-draft.md',
    mimeType: 'text/markdown',
    buffer: Buffer.from(
      'Picked quote: "Silver bells mark the morning." (Jane Doe, sec. "Another chapter").\n',
      'utf-8',
    ),
  });
  await expect(
    page.getByRole('heading', { name: 'Selected draft: picked-draft.md' }),
  ).toBeVisible();
  await page.getByRole('button', { name: 'Check quotations & footnotes', exact: true }).click();
  await expect(page.getByRole('status').first()).toContainText(
    'Checked 1 quotation (0 open discrepancies) and 0 footnotes (0 bibliographic mismatches) in “picked-draft.md”.',
  );

  // 7. Test drag-and-drop intake (reject unsupported .pdf, then accept valid .md)
  await page.evaluate(() => {
    const dropzone = document.querySelector('.studio-dropzone');
    if (!dropzone) throw new Error('Missing dropzone');
    const dtBad = new DataTransfer();
    dtBad.items.add(new File(['%PDF'], 'unsupported.pdf', { type: 'application/pdf' }));
    dropzone.dispatchEvent(
      new DragEvent('drop', { bubbles: true, cancelable: true, dataTransfer: dtBad }),
    );
  });
  await expect(page.getByRole('alert').first()).toContainText('Unsupported file type');

  await page.evaluate(() => {
    const dropzone = document.querySelector('.studio-dropzone');
    if (!dropzone) throw new Error('Missing dropzone');
    const dtGood = new DataTransfer();
    dtGood.items.add(
      new File(
        [
          'Dropped quote: "Silver bells mark the morning." (Jane Doe, sec. "Another chapter").\n\n' +
            'Cedar format check.[^1]\n\n' +
            '[^1]: Morgan Reed, *Cedar Bridge*, 2nd ed., paperback (Harbor Press, 2004), 12.\n',
        ],
        'dropped-draft.md',
        { type: 'text/markdown' },
      ),
    );
    dropzone.dispatchEvent(
      new DragEvent('drop', { bubbles: true, cancelable: true, dataTransfer: dtGood }),
    );
  });
  await expect(
    page.getByRole('heading', { name: 'Selected draft: dropped-draft.md' }),
  ).toBeVisible();
  await expect(page.locator('.studio-selected-draft')).toContainText('Dropped into Studio');

  // Re-run check so both quotation and footnote reports are visible for print/zoom/axe assertions
  await page.getByRole('button', { name: 'Check quotations & footnotes', exact: true }).click();
  await expect(page.getByRole('status').first()).toContainText('Checked 1 quotation');
  await expect(page.locator('.footnote-report-list .footnote-check-item').first()).toBeVisible();

  // Verify heading hierarchy has zero skipped levels (e.g., h2 -> h4)
  const headingLevels = await page.evaluate(() =>
    Array.from(document.querySelectorAll('h1, h2, h3, h4, h5, h6')).map((el) =>
      Number(el.tagName.slice(1)),
    ),
  );
  for (let i = 1; i < headingLevels.length; i += 1) {
    expect(headingLevels[i]).toBeLessThanOrEqual(headingLevels[i - 1] + 1);
  }

  // 8. Print media hides intake controls while keeping quotation & footnote reports, snapshots, and passes visible
  await page.emulateMedia({ media: 'print' });
  await expect(page.locator('.studio-intake-grid')).toBeHidden();
  await expect(page.locator('.quotation-report-list .quotation-check-item').first()).toBeVisible();
  await expect(page.locator('.footnote-report-list .footnote-check-item').first()).toBeVisible();
  await expect(page.locator('.studio-snapshot-list .studio-snapshot-card').first()).toBeVisible();
  await expect(page.locator('.studio-passes-list .studio-pass-card').first()).toBeVisible();
  await page.emulateMedia({ media: 'screen' });

  // 9. Zoom reflow checks at 200% and 300% on narrow 320px viewport
  await page.setViewportSize({ width: 320, height: 800 });
  for (const zoomPct of ['200%', '300%'] as const) {
    await page.evaluate((pct) => {
      document.documentElement.style.fontSize = pct;
    }, zoomPct);
    const fitsWidth = await page.evaluate(
      () => document.documentElement.scrollWidth <= window.innerWidth,
    );
    expect(fitsWidth, `reflow at ${zoomPct}`).toBe(true);
  }
  await page.setViewportSize({ width: 1280, height: 900 });
  await page.evaluate(() => {
    document.documentElement.style.fontSize = '';
  });

  // 10. Axe accessibility checks across all three themes
  for (const theme of ['paper', 'dark', 'high-contrast'] as const) {
    await page.getByLabel('Appearance').selectOption(theme);
    const axe = await new AxeBuilder({ page })
      .withTags(['wcag2a', 'wcag2aa', 'wcag21aa'])
      .analyze();
    expect(
      axe.violations.map(
        (v) =>
          `${v.id}: ${v.description} (${v.nodes.map((n) => `${n.html} => ${n.failureSummary ?? ''}`).join(' | ')})`,
      ),
      `studio-${theme}`,
    ).toEqual([]);
  }

  // Zero external network requests occurred
  expect(externalRequests).toEqual([]);
});
