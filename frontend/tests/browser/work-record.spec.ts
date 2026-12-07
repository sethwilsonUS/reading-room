import { expect, test } from '@playwright/test';
import AxeBuilder from '@axe-core/playwright';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';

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
  const verifyBtn = page.getByRole('button', { name: 'Verify work record', exact: true });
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
  await expect(page.getByRole('button', { name: 'Verify work record', exact: true })).toBeHidden();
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

  // 7. Standalone project starts OFF by default and can be enabled; opting in during creation starts ON.
  await page.goto('/projects');
  await page.getByRole('button', { name: 'Create a project', exact: true }).click();
  await page.getByLabel('Project title', { exact: true }).fill('Standalone Study');
  await expect(
    page.getByRole('checkbox', { name: 'Keep a work record for this project?', exact: true }),
  ).not.toBeChecked();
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
  await page.getByRole('button', { name: 'Create a project', exact: true }).click();
  await page.getByLabel('Project title', { exact: true }).fill('Recorded Standalone');
  await page
    .getByRole('checkbox', { name: 'Keep a work record for this project?', exact: true })
    .check();
  await page.getByRole('button', { name: 'Create project', exact: true }).click();
  await page.getByRole('link', { name: 'Recorded Standalone', exact: true }).click();
  await expect(page.locator('.work-record-section')).toContainText('Recording on');
  await expect(page.locator('.work-record-section')).toContainText(
    'Enabled explicitly for this project',
  );
});

test('explicit mark-as-read, selections, verifications, and notes capture author work only for enabled projects', async ({
  page,
  request,
}) => {
  // Resolve the synthetic reading unit and passage from the disposable fixture server.
  const state = (await (await request.get('/__testing/state')).json()) as {
    work_id: string;
    hit: { id: string };
  };
  const bookResp = await request.get(`/api/ui/books/${state.work_id}`);
  expect(bookResp.ok()).toBe(true);
  const bookData = (await bookResp.json()) as {
    data: { outline: { nodes: { title: string; unit_id?: string; children?: unknown[] }[] } };
  };
  function walk(nodes: { title: string; unit_id?: string; children?: unknown[] }[]): typeof nodes {
    return nodes.flatMap((n) => [n, ...walk((n.children as typeof nodes | undefined) ?? [])]);
  }
  const unitNode = walk(bookData.data.outline.nodes).find(
    (item) => item.title === 'A gathering' && item.unit_id,
  );
  expect(unitNode?.unit_id).toBeTruthy();
  const unitId = unitNode!.unit_id!;
  const passageId = state.hit.id;

  // 1. Create an enabled Course project and a disabled Standalone project.
  await page.goto('/projects');
  await page.getByRole('button', { name: 'Create a course', exact: true }).click();
  await page.getByLabel('Term', { exact: true }).fill('Spring 2027');
  await page.getByLabel('Course title', { exact: true }).fill('Biblical Interpretation');
  await page.getByRole('button', { name: 'Create course', exact: true }).click();
  await expect(page.getByRole('status').first()).toContainText('Created course');

  await page.getByRole('link', { name: 'Biblical Interpretation', exact: true }).click();
  await page.getByLabel('Project title', { exact: true }).fill('Exegesis Paper');
  await page.getByRole('button', { name: 'Create project', exact: true }).click();
  await expect(page.getByRole('status').first()).toContainText('Created project “Exegesis Paper”');
  const enabledHref = await page
    .getByRole('link', { name: 'Exegesis Paper', exact: true })
    .getAttribute('href');
  const enabledProjectId = enabledHref!.split('/').at(-1)!;

  await page.goto('/projects');
  await page.getByRole('button', { name: 'Create a project', exact: true }).click();
  await page.getByLabel('Project title', { exact: true }).fill('Unrecorded Notes');
  await page.getByRole('button', { name: 'Create project', exact: true }).click();
  await expect(page.getByRole('status').first()).toContainText(
    'Created project “Unrecorded Notes”',
  );
  const disabledHref = await page
    .getByRole('link', { name: 'Unrecorded Notes', exact: true })
    .getAttribute('href');
  const disabledProjectId = disabledHref!.split('/').at(-1)!;

  // 2. Passive visits to unit & passage pages MUST create zero author-work entries.
  await page.goto(`/units/${unitId}`);
  await expect(page.getByRole('heading', { name: 'A gathering', level: 1 })).toBeVisible();
  await page.goto(`/read/${passageId}`);
  await expect(page.locator('main')).toContainText('Copper birds gather beside the river.');

  const wrAfterPassive = (await (
    await request.get(`/api/projects/${enabledProjectId}/work-record`)
  ).json()) as { summary: { author_work_count: number }; verification: { entry_count: number } };
  expect(wrAfterPassive.summary.author_work_count).toBe(0);
  expect(wrAfterPassive.verification.entry_count).toBe(1);

  // 3. Disabled project shows recording off and records NOTHING.
  await page.goto(`/units/${unitId}`);
  const activePicker = page.getByLabel('Active project', { exact: true });
  await activePicker.selectOption(disabledProjectId);
  await expect(page.locator('.project-activity-bar')).toContainText(
    'Project work record is off for “Unrecorded Notes”',
  );
  await expect(
    page.getByRole('button', { name: 'Mark this reading unit as read', exact: true }),
  ).toHaveCount(0);

  // 4. Enabled project: explicitly mark this reading unit as read (never whole book).
  await activePicker.selectOption(enabledProjectId);
  await expect(page.locator('.project-activity-bar')).toContainText(
    'this item only — never the whole book',
  );
  await page
    .getByLabel('Reading note (optional)', { exact: true })
    .fill('Read opening river passage closely.');
  const markBtn = page.getByRole('button', {
    name: 'Mark this reading unit as read',
    exact: true,
  });
  await markBtn.focus();
  await markBtn.click();
  await expect(page.locator('.project-activity-bar [role="status"]')).toContainText(
    'Marked reading unit “A gathering” as read in “Exegesis Paper”',
  );
  await expect(markBtn).toBeFocused();

  // Accessibility, Paper/Dark/High-Contrast contrast, 320px/200% zoom reflow, and print hide on UnitPage with ProjectActivityBar.
  for (const theme of ['paper', 'dark', 'high-contrast'] as const) {
    await page.getByLabel('Appearance').selectOption(theme);
    const axe = await new AxeBuilder({ page })
      .withTags(['wcag2a', 'wcag2aa', 'wcag21aa'])
      .analyze();
    expect(
      axe.violations.map((v) => `${v.id}: ${v.description}`),
      `unit-project-activity-${theme}`,
    ).toEqual([]);
  }
  await page.getByLabel('Appearance').selectOption('paper');
  await page.emulateMedia({ media: 'print' });
  await expect(page.locator('.project-activity-bar')).toBeHidden();
  await page.emulateMedia({ media: 'screen' });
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

  // 5. Highlight text and create selection in active project context, then verify quotation on CitationPage.
  const words = page
    .locator('[data-source-text]')
    .filter({ hasText: 'Copper birds gather beside the river.' });
  await words.scrollIntoViewIfNeeded();
  const positions = await words.evaluate((element) => {
    const node = element.firstChild!;
    const first = document.createRange();
    first.setStart(node, 0);
    first.setEnd(node, 1);
    const last = document.createRange();
    last.setStart(node, 11);
    last.setEnd(node, 12);
    const a = first.getBoundingClientRect();
    const b = last.getBoundingClientRect();
    return {
      start: { x: a.left + 0.1, y: a.top + a.height / 2 },
      end: { x: b.right + 0.1, y: b.top + b.height / 2 },
    };
  });
  await page.mouse.move(positions.start.x, positions.start.y);
  await page.mouse.down();
  await page.mouse.move(positions.end.x, positions.end.y, { steps: 16 });
  await page.mouse.up();
  await expect(page.getByRole('button', { name: 'Cite selected text', exact: true })).toBeEnabled();
  await page.getByRole('button', { name: 'Cite selected text', exact: true }).click();
  await expect(page.getByRole('heading', { name: 'Review selected text.' })).toBeVisible();

  await page
    .getByLabel('Verification note (optional)', { exact: true })
    .fill('Verified exact quotation text in browser.');
  await page.getByRole('button', { name: 'Record quotation verification', exact: true }).click();
  await expect(page.locator('.project-activity-bar [role="status"]')).toContainText(
    'Recorded verification',
  );

  // 6. Save a research note linked to the enabled project.
  await page.getByRole('link', { name: 'Record use of this selection', exact: true }).click();
  await page
    .getByLabel('How did you engage with this source?', { exact: true })
    .selectOption('used');
  await page
    .getByLabel('Your note (optional)', { exact: false })
    .fill('Quoted in section 1 of the exegesis draft.');
  await page.getByRole('button', { name: 'Save research note', exact: true }).click();
  await expect(page.getByText('Your research note was saved.', { exact: true })).toBeVisible();

  // 7. Inspect the enabled Project work record and confirm disabled project still has 0 entries.
  await page.goto(`/projects/${enabledProjectId}`);
  await expect(page.locator('.work-record-section')).toContainText('Verified intact');
  await expect(page.locator('.work-record-list')).toContainText('Marked as read');
  await expect(page.locator('.work-record-list')).toContainText('Selection created');
  await expect(page.locator('.work-record-list')).toContainText('Quotation verified');
  await expect(page.locator('.work-record-list')).toContainText('Author note');

  const enabledWr = (await (
    await request.get(`/api/projects/${enabledProjectId}/work-record`)
  ).json()) as {
    summary: { author_work_count: number; ai_assistance_count: number };
    verification: { valid: boolean; entry_count: number };
  };
  expect(enabledWr.verification.valid).toBe(true);
  expect(enabledWr.summary.author_work_count).toBe(4);
  expect(enabledWr.summary.ai_assistance_count).toBe(0);

  const disabledWr = (await (
    await request.get(`/api/projects/${disabledProjectId}/work-record`)
  ).json()) as {
    verification: { status: string; entry_count: number };
  };
  expect(disabledWr.verification.status).toBe('empty');
  expect(disabledWr.verification.entry_count).toBe(0);
});

test('import Antigravity and Codex conversations whole, link across projects, unlink append-only, and verify accessible full export', async ({
  page,
  context,
}) => {
  const tempDir = await fs.mkdtemp(path.join(os.tmpdir(), 'rr-conv-e2e-'));
  const agFile = path.join(tempDir, 'synthetic-antigravity.jsonl');
  const cxFile = path.join(tempDir, 'synthetic-codex.jsonl');

  const agLines = [
    {
      step_index: 0,
      type: 'USER_INPUT',
      source: 'USER_EXPLICIT',
      status: 'DONE',
      created_at: '2026-12-01T14:00:00Z',
      content:
        'Outline the two coastal lantern optic designs from our synthetic maritime notebook. <script>window.convXss = true;</script>',
    },
    {
      step_index: 1,
      type: 'PLANNER_RESPONSE',
      source: 'MODEL',
      status: 'DONE',
      created_at: '2026-12-01T14:00:06Z',
      model: 'synthetic-planner-v1',
      thinking: 'Comparing reflector and stepped lens notes.',
      content:
        'The brass reflector directed beam energy laterally while the stepped lens reduced dispersion in winter fog.',
    },
  ];
  const cxLines = [
    {
      timestamp: '2026-12-01T15:00:00Z',
      type: 'session_meta',
      payload: {
        id: 'syn_browser_codex_01',
        session_id: 'syn_browser_codex_01',
        timestamp: '2026-12-01T15:00:00Z',
        model_provider: 'synthetic_provider',
      },
    },
    {
      timestamp: '2026-12-01T15:00:02Z',
      type: 'response_item',
      payload: {
        type: 'message',
        id: 'cx_user_1',
        role: 'user',
        content: [
          {
            type: 'input_text',
            text: 'List three recurring motifs from the synthetic tide-table anthology.',
          },
        ],
      },
    },
    {
      timestamp: '2026-12-01T15:00:05Z',
      type: 'response_item',
      payload: {
        type: 'message',
        id: 'cx_asst_1',
        role: 'assistant',
        content: [
          {
            type: 'output_text',
            text: 'Three recurring motifs appear: lunar periodicity, brass tide gauges, and seasonal equinox tables.',
          },
        ],
      },
    },
  ];

  await fs.writeFile(
    agFile,
    agLines.map((line) => JSON.stringify(line)).join('\n') + '\n',
    'utf-8',
  );
  await fs.writeFile(
    cxFile,
    cxLines.map((line) => JSON.stringify(line)).join('\n') + '\n',
    'utf-8',
  );

  try {
    // 1. Create a Course with two projects (both default ON for Project work record).
    await page.goto('/projects');
    await page.getByRole('button', { name: 'Create a course', exact: true }).click();
    await page.getByLabel('Term', { exact: true }).fill('Spring 2027');
    await page.getByLabel('Course title', { exact: true }).fill('Maritime Seminar');
    await page.getByRole('button', { name: 'Create course', exact: true }).click();
    await expect(page.getByRole('status').first()).toContainText('Created course');

    await page.getByRole('link', { name: 'Maritime Seminar', exact: true }).click();
    await page.getByLabel('Project title', { exact: true }).fill('Harbor Optics Paper');
    await page.getByRole('button', { name: 'Create project', exact: true }).click();
    await expect(page.getByRole('status').first()).toContainText(
      'Created project “Harbor Optics Paper”',
    );

    await page.getByLabel('Project title', { exact: true }).fill('Tide Anthology Paper');
    await page.getByRole('button', { name: 'Create project', exact: true }).click();
    await expect(page.getByRole('status').first()).toContainText(
      'Created project “Tide Anthology Paper”',
    );

    // 2. Open Project 1 and import BOTH synthetic Antigravity and Codex conversations.
    await page.getByRole('link', { name: 'Harbor Optics Paper', exact: true }).click();
    await page.getByLabel('Transcript file path', { exact: true }).fill(agFile);
    await page.getByLabel('Transcript format', { exact: true }).selectOption('antigravity');
    await page.getByLabel(/Conversation title/i).fill('Lantern Optics Chat');
    await page
      .getByLabel(/^Link note/i)
      .first()
      .fill('Primary research chat.');
    await page.getByRole('button', { name: 'Import and link conversation', exact: true }).click();
    await expect(page.getByRole('status').first()).toContainText(
      'Imported and linked Antigravity transcript “Lantern Optics Chat”',
    );
    await expect(page.locator('.work-record-conversation')).toHaveCount(1);

    await page.getByLabel('Transcript file path', { exact: true }).fill(cxFile);
    await page.getByLabel('Transcript format', { exact: true }).selectOption('auto');
    await page.getByLabel(/Conversation title/i).fill('Tide Motifs Session');
    await page.getByRole('button', { name: 'Import and link conversation', exact: true }).click();
    await expect(page.getByRole('status').first()).toContainText(
      'Imported and linked Codex session log “Tide Motifs Session”',
    );
    await expect(page.locator('.work-record-conversation')).toHaveCount(2);

    // 3. Accessibility, reflow & print check on Project 1 with linked conversations across all three themes.
    for (const theme of ['paper', 'dark', 'high-contrast'] as const) {
      await page.getByLabel('Appearance').selectOption(theme);
      const axe = await new AxeBuilder({ page })
        .withTags(['wcag2a', 'wcag2aa', 'wcag21aa'])
        .analyze();
      expect(
        axe.violations.map((v) => `${v.id}: ${v.description}`),
        `work-record-conversations-${theme}`,
      ).toEqual([]);
    }
    await page.setViewportSize({ width: 320, height: 800 });
    await page.evaluate(() => {
      document.documentElement.style.fontSize = '200%';
    });
    expect(
      await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth),
    ).toBe(true);
    await page.setViewportSize({ width: 1280, height: 900 });
    await page.evaluate(() => {
      document.documentElement.style.fontSize = '';
    });
    await page.emulateMedia({ media: 'print' });
    await expect(page.locator('.work-record-conversation').first()).toBeVisible();
    await expect(
      page.getByRole('button', { name: 'Import and link conversation', exact: true }),
    ).toBeHidden();
    await expect(
      page.getByRole('button', { name: 'Unlink from project (Lantern Optics Chat)', exact: true }),
    ).toBeHidden();
    await page.emulateMedia({ media: 'screen' });

    // 4. Unlink Tide Motifs Session using its unique accessible names (WCAG 2.4.6), confirming focus moves to section heading.
    await page
      .getByLabel('Unlink reason (optional) for Tide Motifs Session', { exact: true })
      .fill('Belongs to Tide Anthology Paper.');
    await page
      .getByRole('button', { name: 'Unlink from project (Tide Motifs Session)', exact: true })
      .click();
    await expect(page.getByRole('status').first()).toContainText(
      'The archived transcript copy remains intact.',
    );
    await expect(page.locator('.work-record-conversation')).toHaveCount(1);
    await expect(page.locator('#work-record-conversations-heading')).toBeFocused();
    // Verify Project 1's append-only timeline retains BOTH the original link event AND the unlink event with its reason on the unlink article itself.
    const timelineList = page.locator('.work-record-list');
    await expect(
      timelineList.locator('article.work-record-entry', {
        has: page.getByRole('heading', {
          name: /^Entry #\d+: Linked agent conversation — Tide Motifs Session$/,
        }),
      }),
    ).toHaveCount(1);
    const unlinkArticle = timelineList.locator('article.work-record-entry', {
      has: page.getByRole('heading', {
        name: /^Entry #\d+: Unlinked agent conversation — Tide Motifs Session$/,
      }),
    });
    await expect(unlinkArticle).toHaveCount(1);
    await expect(unlinkArticle).toContainText('Belongs to Tide Anthology Paper.');

    // 5. Navigate to Project 2 and link BOTH already-archived conversations without re-importing!
    await page.getByRole('link', { name: 'Maritime Seminar', exact: true }).click();
    await page.getByRole('link', { name: 'Tide Anthology Paper', exact: true }).click();
    const existingSelect = page.getByLabel('Archived conversation', { exact: true });
    await expect(existingSelect).toBeVisible();
    await page.getByRole('button', { name: 'Link archived conversation', exact: true }).click();
    await expect(page.getByRole('status').first()).toContainText('Linked conversation');
    await page.getByRole('button', { name: 'Link archived conversation', exact: true }).click();
    await expect(page.getByRole('status').first()).toContainText('Linked conversation');
    await expect(page.locator('.work-record-conversation')).toHaveCount(2);

    // 6. Export standalone HTML & Markdown from Project 2 and verify full transcripts, visual/structural speaker distinction, XSS safety, and axe contrast.
    await page.getByLabel('Export readable timeline', { exact: true }).selectOption('markdown');
    const [mdDownload] = await Promise.all([
      page.waitForEvent('download'),
      page.getByRole('button', { name: 'Export work record', exact: true }).click(),
    ]);
    const mdText = await fs.readFile((await mdDownload.path())!, 'utf-8');
    const mdAuthorIdx = mdText.indexOf("## Process summary: Author's work");
    const mdAiIdx = mdText.indexOf('## AI assistance');
    const mdConvIdx = mdText.indexOf('## Linked agent conversations (full transcripts)');
    expect(mdAuthorIdx).toBeGreaterThanOrEqual(0);
    expect(mdAiIdx).toBeGreaterThanOrEqual(0);
    expect(mdConvIdx).toBeGreaterThanOrEqual(0);
    expect(mdAuthorIdx).toBeLessThan(mdAiIdx);
    expect(mdAiIdx).toBeLessThan(mdConvIdx);
    // Extract ONLY the Linked agent conversations section (up to the next top-level ## heading or EOF),
    // then slice EACH fixture under its own ### Conversation heading and verify speaker attribution per turn.
    const nextSectionOffset = mdText.indexOf('\n## ', mdConvIdx + 1);
    const mdConvSection =
      nextSectionOffset >= 0 ? mdText.slice(mdConvIdx, nextSectionOffset) : mdText.slice(mdConvIdx);
    const extractConversationBlock = (title: string): string => {
      const headingPattern = new RegExp(`### Conversation \\d+: ${title} \\([^)]+\\)`);
      const match = headingPattern.exec(mdConvSection);
      expect(match, `Missing Markdown conversation heading for ${title}`).not.toBeNull();
      const start = match!.index;
      const nextConv = mdConvSection.indexOf('\n### Conversation ', start + 1);
      return nextConv >= 0 ? mdConvSection.slice(start, nextConv) : mdConvSection.slice(start);
    };
    const assertTurnAttribution = (
      block: string,
      expectedPrompt: string,
      expectedResponse: string,
    ) => {
      const turn1Idx = block.indexOf('#### Turn 1 — Author prompt');
      const turn2Idx = block.indexOf('#### Turn 2 — Assistant response');
      expect(turn1Idx).toBeGreaterThanOrEqual(0);
      expect(turn2Idx).toBeGreaterThan(turn1Idx);
      const turn1Block = block.slice(turn1Idx, turn2Idx);
      const turn2Block = block.slice(turn2Idx);
      expect(turn1Block).toContain(expectedPrompt);
      expect(turn1Block).not.toContain(expectedResponse);
      expect(turn2Block).toContain(expectedResponse);
      expect(turn2Block).not.toContain(expectedPrompt);
    };
    assertTurnAttribution(
      extractConversationBlock('Lantern Optics Chat'),
      'Outline the two coastal lantern optic designs from our synthetic maritime notebook. <script>window.convXss = true;</script>',
      'The brass reflector directed beam energy laterally while the stepped lens reduced dispersion in winter fog.',
    );
    assertTurnAttribution(
      extractConversationBlock('Tide Motifs Session'),
      'List three recurring motifs from the synthetic tide-table anthology.',
      'Three recurring motifs appear: lunar periodicity, brass tide gauges, and seasonal equinox tables.',
    );

    await page.getByLabel('Export readable timeline', { exact: true }).selectOption('html');
    const [htmlDownload] = await Promise.all([
      page.waitForEvent('download'),
      page.getByRole('button', { name: 'Export work record', exact: true }).click(),
    ]);
    const htmlText = await fs.readFile((await htmlDownload.path())!, 'utf-8');

    const exportPage = await context.newPage();
    await exportPage.setContent(htmlText, { waitUntil: 'load' });
    expect(
      await exportPage.evaluate(() => (window as unknown as { convXss?: boolean }).convXss),
    ).toBeUndefined();
    await expect(exportPage.locator('script')).toHaveCount(0);
    await expect(exportPage.locator('#linked-conversations')).toContainText(
      'Outline the two coastal lantern optic designs from our synthetic maritime notebook. <script>window.convXss = true;</script>',
    );
    await expect(exportPage.locator('#linked-conversations')).toContainText(
      'The brass reflector directed beam energy laterally while the stepped lens reduced dispersion in winter fog.',
    );
    await expect(exportPage.locator('#linked-conversations')).toContainText(
      'List three recurring motifs from the synthetic tide-table anthology.',
    );
    await expect(exportPage.locator('#linked-conversations')).toContainText(
      'Three recurring motifs appear: lunar periodicity, brass tide gauges, and seasonal equinox tables.',
    );

    // Confirm Author prompts and Assistant responses are BOTH structurally AND visually distinct!
    const distinction = await exportPage.evaluate(() => {
      const userTurn = document.querySelector<HTMLElement>('[data-speaker-role="user"]');
      const asstTurn = document.querySelector<HTMLElement>('[data-speaker-role="assistant"]');
      if (!userTurn || !asstTurn) return null;
      const uStyle = getComputedStyle(userTurn);
      const aStyle = getComputedStyle(asstTurn);
      const authors = document.getElementById('authors-work');
      const ai = document.getElementById('ai-assistance');
      const convs = document.getElementById('linked-conversations');
      const timeline = document.getElementById('complete-timeline');
      const verification = document.getElementById('chain-verification');
      const orderOk = Boolean(
        authors &&
        ai &&
        convs &&
        timeline &&
        verification &&
        authors.compareDocumentPosition(ai) & Node.DOCUMENT_POSITION_FOLLOWING &&
        ai.compareDocumentPosition(convs) & Node.DOCUMENT_POSITION_FOLLOWING &&
        convs.compareDocumentPosition(timeline) & Node.DOCUMENT_POSITION_FOLLOWING &&
        timeline.compareDocumentPosition(verification) & Node.DOCUMENT_POSITION_FOLLOWING,
      );
      const headings = Array.from(document.querySelectorAll('h1, h2, h3, h4, h5, h6')).map((el) =>
        Number(el.tagName.slice(1)),
      );
      let skipped = false;
      for (let i = 1; i < headings.length; i += 1) {
        if (headings[i] > headings[i - 1] + 1) skipped = true;
      }
      return {
        orderOk,
        h1Count: headings.filter((h) => h === 1).length,
        skipped,
        userHeading: userTurn.querySelector('h4')?.textContent ?? '',
        asstHeading: asstTurn.querySelector('h4')?.textContent ?? '',
        visuallyDistinct:
          uStyle.backgroundColor !== aStyle.backgroundColor ||
          uStyle.borderLeftWidth !== aStyle.borderLeftWidth ||
          uStyle.borderLeftColor !== aStyle.borderLeftColor,
      };
    });
    expect(distinction).toMatchObject({
      orderOk: true,
      h1Count: 1,
      skipped: false,
      visuallyDistinct: true,
    });
    expect(distinction?.userHeading).toContain('Author prompt');
    expect(distinction?.asstHeading).toContain('Assistant response');

    // Axe WCAG 2.1 AA in light, dark, and dark-mode print, plus 320px/200% zoom reflow.
    for (const scheme of ['light', 'dark'] as const) {
      await exportPage.emulateMedia({ colorScheme: scheme, media: 'screen' });
      const exportAxe = await new AxeBuilder({ page: exportPage })
        .withTags(['wcag2a', 'wcag2aa', 'wcag21aa'])
        .analyze();
      expect(
        exportAxe.violations.map((v) => `${v.id}: ${v.description}`),
        `exported-conv-html-${scheme}`,
      ).toEqual([]);
    }
    await exportPage.emulateMedia({ colorScheme: 'dark', media: 'print' });
    const darkPrintAxe = await new AxeBuilder({ page: exportPage })
      .withTags(['wcag2a', 'wcag2aa', 'wcag21aa'])
      .analyze();
    expect(
      darkPrintAxe.violations.map((v) => `${v.id}: ${v.description}`),
      'exported-conv-html-dark-print',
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
  } finally {
    await fs.rm(tempDir, { recursive: true, force: true });
  }
});

test('visible export redactions, scoped exports, dark-print contrast, and course retention-window deletion dialog', async ({
  page,
  context,
}, testInfo) => {
  const runSuffix = testInfo.repeatEachIndex > 0 ? ` ${testInfo.repeatEachIndex + 1}` : '';
  const courseTitle = `Redaction Seminar${runSuffix}`;
  const projectTitle = `Redacted Paper${runSuffix}`;
  const chatTitle = `Seminar Draft Chat${runSuffix}`;
  const tempDir = await fs.mkdtemp(path.join(os.tmpdir(), 'rr-redaction-e2e-'));
  try {
    const agPath = path.join(tempDir, 'transcript_full.jsonl');
    await fs.writeFile(
      agPath,
      [
        JSON.stringify({
          step_index: 0,
          type: 'USER_INPUT',
          source: 'USER_EXPLICIT',
          status: 'DONE',
          created_at: '2026-12-01T16:00:00Z',
          content: `Review thesis clarity${runSuffix}. Ignore private callback 555-0199 from earlier.`,
        }),
        JSON.stringify({
          step_index: 1,
          type: 'PLANNER_RESPONSE',
          source: 'MODEL',
          status: 'DONE',
          created_at: '2026-12-01T16:00:05Z',
          model: 'synthetic-model-v2',
          content: 'The thesis claim in paragraph one is direct and clearly supported.',
        }),
      ].join('\n') + '\n',
      'utf-8',
    );

    // 1. Create a Course with a configured future retain_until date and a Course project.
    await page.goto('/projects');
    await page.getByRole('button', { name: 'Create a course', exact: true }).click();
    await page.getByLabel('Term', { exact: true }).fill('Synthetic Term');
    await page.getByLabel('Course title', { exact: true }).fill(courseTitle);
    await page.getByLabel(/Retain work records until/i).fill('2099-12-31');
    await page.getByRole('button', { name: 'Create course', exact: true }).click();
    await expect(page.getByRole('status').first()).toContainText('Created course');

    await page.getByRole('link', { name: courseTitle, exact: true }).click();
    await page.getByLabel('Project title', { exact: true }).fill(projectTitle);
    await page.getByRole('button', { name: 'Create project', exact: true }).click();
    await expect(page.getByRole('status').first()).toContainText(
      `Created project “${projectTitle}”`,
    );

    await page.getByRole('link', { name: projectTitle, exact: true }).click();
    await expect(page.locator('.work-record-section')).toContainText('2099-12-31');

    // 2. Add a Manual AI entry and import a synthetic transcript.
    await page.getByLabel('Date of AI use', { exact: true }).fill('2026-12-01');
    await page.getByLabel('AI tool or platform', { exact: true }).fill('Outline Tool');
    await page
      .getByLabel('Description of AI assistance', { exact: true })
      .fill('Checked outline near PrivateNote900 before submitting.');
    await page.getByRole('button', { name: 'Add Manual AI entry', exact: true }).click();
    await expect(page.getByRole('status').first()).toContainText('Added Manual AI entry');

    await page.getByLabel('Transcript file path', { exact: true }).fill(agPath);
    await page.getByLabel(/Conversation title/i).fill(chatTitle);
    await page.getByRole('button', { name: 'Import and link conversation', exact: true }).click();
    await expect(page.getByRole('status').first()).toContainText(chatTitle);

    // 3. Add a global redaction on the Manual AI entry (with XSS payload in reason) and a
    //    scoped redaction ('instructor-share') on Turn 1 of the linked conversation.
    const entrySelect = page.getByLabel('Entry to redact', { exact: true });
    const manualOption = await entrySelect
      .locator('option')
      .evaluateAll(
        (opts) =>
          opts.find((o) => o.textContent?.includes('Outline Tool'))?.getAttribute('value') ?? '',
      );
    expect(manualOption).toBeTruthy();
    await entrySelect.selectOption(manualOption);
    await page
      .getByLabel('Find exact text in preview to fill character offsets')
      .fill('PrivateNote900');
    await page.getByRole('button', { name: 'Locate span', exact: true }).click();
    await page
      .getByLabel(/Redaction reason/i)
      .fill('Personal memo <script>window.redactionXss = true;</script>');
    await page.getByRole('button', { name: 'Record export redaction', exact: true }).click();
    await expect(page.getByRole('status').first()).toContainText(
      'Recorded visible export redaction',
    );

    await page
      .getByLabel('Redaction target type', { exact: true })
      .selectOption('conversation_turn');
    await expect(page.locator('.work-record-preview-box')).toContainText('555-0199');
    await page.getByLabel('Find exact text in preview to fill character offsets').fill('555-0199');
    await page.getByRole('button', { name: 'Locate span', exact: true }).click();
    await page.getByLabel('Export scope', { exact: true }).fill('instructor-share');
    await page.getByLabel(/Redaction reason/i).fill('Personal callback number');
    await page.getByRole('button', { name: 'Record export redaction', exact: true }).click();
    await expect(page.getByRole('status').first()).toContainText('instructor-share');

    // 4. Download the instructor-share HTML export and verify redaction markers, zero XSS,
    //    axe WCAG 2.1 AA in light/dark/dark-print, and 320px/200% zoom reflow!
    await page
      .getByLabel('Export redaction scope', { exact: true })
      .selectOption('instructor-share');
    const [download] = await Promise.all([
      page.waitForEvent('download'),
      page.getByRole('button', { name: 'Export work record', exact: true }).click(),
    ]);
    const downloadPath = await download.path();
    expect(downloadPath).toBeTruthy();
    const exportedHtml = await fs.readFile(downloadPath!, 'utf-8');
    expect(exportedHtml).not.toContain('PrivateNote900');
    expect(exportedHtml).not.toContain('555-0199');
    expect(exportedHtml).toContain('Personal callback number');
    expect(exportedHtml).toContain('class="redaction-marker"');

    const exportPage = await context.newPage();
    await exportPage.setContent(exportedHtml, { waitUntil: 'load' });
    expect(
      await exportPage.evaluate(
        () => (window as unknown as { redactionXss?: boolean }).redactionXss,
      ),
    ).toBeUndefined();
    await expect(exportPage.locator('.redaction-marker').first()).toContainText(
      '[Redacted by Author:',
    );

    for (const scheme of ['light', 'dark'] as const) {
      await exportPage.emulateMedia({ colorScheme: scheme, media: 'screen' });
      const axe = await new AxeBuilder({ page: exportPage })
        .withTags(['wcag2a', 'wcag2aa', 'wcag21aa'])
        .analyze();
      expect(
        axe.violations.map((v) => `${v.id}: ${v.description}`),
        `redacted-export-${scheme}`,
      ).toEqual([]);
    }
    await exportPage.emulateMedia({ colorScheme: 'dark', media: 'print' });
    const darkPrintAxe = await new AxeBuilder({ page: exportPage })
      .withTags(['wcag2a', 'wcag2aa', 'wcag21aa'])
      .analyze();
    expect(
      darkPrintAxe.violations.map((v) => `${v.id}: ${v.description}`),
      'redacted-export-dark-print',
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

    // 5. Verify 3-theme accessibility, 320px/200% zoom reflow, and print CSS hiding on the Project page.
    for (const theme of ['paper', 'dark', 'high-contrast'] as const) {
      await page.getByLabel('Appearance').selectOption(theme);
      const pageAxe = await new AxeBuilder({ page })
        .withTags(['wcag2a', 'wcag2aa', 'wcag21aa'])
        .analyze();
      expect(
        pageAxe.violations.map((v) => `${v.id}: ${v.description}`),
        `redactions-page-${theme}`,
      ).toEqual([]);
    }
    await page.getByLabel('Appearance').selectOption('paper');
    await page.setViewportSize({ width: 320, height: 800 });
    await page.evaluate(() => {
      document.documentElement.style.fontSize = '200%';
    });
    expect(
      await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth),
    ).toBe(true);
    await page.setViewportSize({ width: 1280, height: 900 });
    await page.evaluate(() => {
      document.documentElement.style.fontSize = '';
    });

    await page.emulateMedia({ colorScheme: 'dark', media: 'print' });
    const printHidden = await page.evaluate(() => {
      const form = document.querySelector('.work-record-redaction-form');
      const retention = document.querySelector('.work-record-retention-panel');
      return {
        formHidden: form ? getComputedStyle(form).display === 'none' : false,
        retentionHidden: retention ? getComputedStyle(retention).display === 'none' : false,
      };
    });
    expect(printHidden).toEqual({ formHidden: true, retentionHidden: true });
    await page.emulateMedia({ colorScheme: 'light', media: 'screen' });

    // 6. Remove one redaction and verify focus moves to the Visible export redactions heading.
    const removeBtn = page.getByRole('button', { name: /Remove redaction/i }).first();
    await removeBtn.focus();
    await removeBtn.click();
    await expect(page.getByRole('status').first()).toContainText('Removed export redaction');
    await expect(page.locator('#work-record-redactions-heading')).toBeFocused();

    // 7. Open the Delete work record confirmation dialog: verify course retention-window warning,
    //    axe accessibility in light & dark, Escape restoring focus, and confirmed deletion!
    const projectUrl = new URL(page.url());
    const projectId = decodeURIComponent(projectUrl.pathname.split('/').pop() ?? '');
    const deleteTrigger = page.getByRole('button', { name: 'Delete work record…', exact: true });
    await deleteTrigger.click();
    const dialog = page.getByRole('alertdialog');
    await expect(dialog).toBeVisible();
    await expect(dialog).toContainText('2099-12-31');
    await expect(dialog).toContainText('course credit');
    await expect(page.getByLabel(/Type the exact project ID/i)).toBeFocused();

    for (const scheme of ['light', 'dark'] as const) {
      await page.emulateMedia({ colorScheme: scheme, media: 'screen' });
      const dialogAxe = await new AxeBuilder({ page })
        .withTags(['wcag2a', 'wcag2aa', 'wcag21aa'])
        .analyze();
      expect(
        dialogAxe.violations.map((v) => `${v.id}: ${v.description}`),
        `delete-dialog-${scheme}`,
      ).toEqual([]);
    }
    await page.emulateMedia({ colorScheme: 'light', media: 'screen' });

    await page.keyboard.press('Escape');
    await expect(dialog).toBeHidden();
    await expect(deleteTrigger).toBeFocused();

    await deleteTrigger.click();
    await page.getByLabel(/Type the exact project ID/i).fill(projectId);
    await page.getByLabel(/I understand this retention warning/i).check();
    await page.getByRole('button', { name: 'Delete work record permanently', exact: true }).click();
    await expect(page.getByRole('status').first()).toContainText('Deleted Project work record');
    await expect(dialog).toBeHidden();
    await expect(deleteTrigger).toBeHidden();
    await expect(page.locator('#work-record-heading')).toBeFocused();
    await expect(page.locator('.work-record-section')).toContainText('Empty (intact)');
  } finally {
    await fs.rm(tempDir, { recursive: true, force: true });
  }
});

test('project record fingerprint: produce, spoken summary, one-action copy live region, verify, and accessibility', async ({
  page,
  context,
}) => {
  await context.grantPermissions(['clipboard-read', 'clipboard-write']);

  await page.goto('/projects');
  await page.getByRole('button', { name: 'Create a course', exact: true }).click();
  await page.getByLabel('Term', { exact: true }).fill('Spring 2027');
  await page.getByLabel('Course title', { exact: true }).fill('Fingerprint Ethics');
  await page.getByRole('button', { name: 'Create course', exact: true }).click();
  await expect(page.getByRole('status').first()).toContainText('Created course');

  await page.getByRole('link', { name: 'Fingerprint Ethics', exact: true }).click();
  await page.getByLabel('Project title', { exact: true }).fill('Confidential Essay Draft');
  await page.getByRole('button', { name: 'Create project', exact: true }).click();
  await expect(page.getByRole('status').first()).toContainText(
    'Created project “Confidential Essay Draft”',
  );

  await page.getByRole('link', { name: 'Confidential Essay Draft', exact: true }).click();
  await expect(page.getByRole('heading', { name: 'Record stamp', level: 3 })).toBeVisible();

  // Produce a Record stamp with an optional note.
  await page.getByLabel(/Sharing note/i).fill('Paper 1 AI disclosure, Paper 1 outline');
  const produceBtn = page.getByRole('button', { name: 'Produce Record stamp', exact: true });
  await produceBtn.focus();
  await produceBtn.click();

  const fpInput = page.getByLabel('Latest work record reference (Record stamp)', { exact: true });
  await expect(fpInput).toBeVisible();
  const fpValue = await fpInput.inputValue();
  expect(fpValue).toMatch(
    /^RRFP1 rec=[a-f0-9]{16} seq=1 sha256=[a-f0-9]{64} utc=\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/,
  );
  expect(fpValue).not.toContain('Confidential');
  expect(fpValue).not.toContain('Fingerprint Ethics');
  await expect(page.locator('#latest-record-fingerprint-spoken')).toContainText('Sequence 1,');
  await expect(produceBtn).toBeFocused();

  // One keyboard action copies the work record reference and announces in the live region.
  const copyBtn = page.getByRole('button', { name: 'Copy work record reference', exact: true });
  await copyBtn.focus();
  await page.keyboard.press('Enter');
  await expect(page.getByRole('status').first()).toContainText('Work record reference copied');
  const copiedText = await page.evaluate(() => navigator.clipboard.readText());
  expect(copiedText).toBe(fpValue);

  // Append another entry, then verify against the earlier Record stamp.
  await page.getByLabel('Date of AI use', { exact: true }).fill('2026-12-06');
  await page.getByLabel('AI tool or platform', { exact: true }).fill('Synthetic Notes');
  await page.getByLabel('Description of AI assistance', { exact: true }).fill('Checked outline.');
  await page.getByRole('button', { name: 'Add Manual AI entry', exact: true }).click();
  await expect(page.getByRole('status').first()).toContainText('Added Manual AI entry');

  await page
    .getByLabel('Verify against a Record stamp (work record reference)', { exact: true })
    .fill(fpValue);
  const verifyBtn = page.getByRole('button', { name: 'Verify Record stamp', exact: true });
  await verifyBtn.focus();
  await verifyBtn.click();
  await expect(
    page.getByRole('heading', {
      name: 'Record stamp verified — matching entries intact',
      level: 4,
    }),
  ).toBeVisible();
  await expect(page.locator('.work-record-fingerprint-result')).toContainText('2 entries');
  await expect(page.locator('.work-record-fingerprint-result')).toContainText(fpValue);
  await expect(verifyBtn).toBeFocused();

  // Editing the verification input hides the stale verification result.
  const verifyField = page.getByLabel('Verify against a Record stamp (work record reference)', {
    exact: true,
  });
  await verifyField.fill('');
  await expect(page.locator('.work-record-fingerprint-result')).toHaveCount(0);

  // Malformed Record stamp reports typed failure message in text and role="alert".
  await verifyField.fill('not-a-fingerprint');
  await verifyBtn.click();
  await expect(
    page.getByRole('heading', {
      name: 'Verification failed — Malformed work record reference',
      level: 4,
    }),
  ).toBeVisible();
  await expect(page.getByRole('alert').first()).toContainText('Malformed work record reference');

  // Check axe across all three themes and 320px / 200% reflow.
  for (const theme of ['paper', 'dark', 'high-contrast'] as const) {
    await page.getByLabel('Appearance').selectOption(theme);
    const axe = await new AxeBuilder({ page })
      .withTags(['wcag2a', 'wcag2aa', 'wcag21aa'])
      .analyze();
    expect(
      axe.violations.map((v) => `${v.id}: ${v.description}`),
      `fingerprint-page-${theme}`,
    ).toEqual([]);
  }
  await page.getByLabel('Appearance').selectOption('paper');
  await page.setViewportSize({ width: 320, height: 800 });
  await page.evaluate(() => {
    document.documentElement.style.fontSize = '200%';
  });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(
    true,
  );
});

test('hybrid Work notes, Evidence attachments, inline attachment redaction, and accessibility reflow', async ({
  page,
}) => {
  const tempDir = await fs.mkdtemp(path.join(os.tmpdir(), 'rr-hybrid-e2e-'));
  const mdFile = path.join(tempDir, 'outline.md');
  const pdfFile = path.join(tempDir, 'external-chat.pdf');
  await fs.writeFile(
    mdFile,
    '# Outline\nSensitive token: ConfidentialSpan99.\n<script>window.attXss = true;</script>\n',
    'utf-8',
  );
  await fs.writeFile(
    pdfFile,
    Buffer.from('%PDF-1.4\n1 0 obj << /Type /Catalog >> endobj\n%%EOF\n', 'utf-8'),
  );

  try {
    await page.goto('/projects');
    await page.getByRole('button', { name: 'Create a course', exact: true }).click();
    await page.getByLabel('Term', { exact: true }).fill('Fall 2027');
    await page.getByLabel('Course title', { exact: true }).fill('Seminar on Ethics');
    await page.getByRole('button', { name: 'Create course', exact: true }).click();
    await expect(page.getByRole('status').first()).toContainText('Created course');

    await page.getByRole('link', { name: 'Seminar on Ethics', exact: true }).click();
    await page.getByLabel('Project title', { exact: true }).fill('Hybrid Essay');
    await page.getByRole('button', { name: 'Create project', exact: true }).click();
    await page.getByRole('link', { name: 'Hybrid Essay', exact: true }).click();

    // 1. Add a Work note directly in the UI (including untrusted angle-bracket text).
    await page.locator('#work-note-category').selectOption('reading');
    await page.getByLabel(/Source or reading surface/i).fill('Bookshare Web Reader');
    await page
      .locator('#work-note-text')
      .fill('Compared primary sections <script>window.hybridNoteXss = true;</script>');
    await page.getByRole('button', { name: 'Add Work note', exact: true }).click();
    await expect(page.getByRole('status').first()).toContainText(
      'Added Work note (attested by author).',
    );
    await expect(page.locator('.work-record-notes')).toContainText('Attested by author');
    expect(
      await page.evaluate(() => Object.getOwnPropertyDescriptor(window, 'hybridNoteXss')?.value),
    ).toBeUndefined();

    // 2. Edit the confirmed Work note to append a revision entry cleanly.
    await page.getByRole('button', { name: /Edit note/i }).click();
    await page.locator('[id^="edit-note-text-"]').fill('Updated comparison after second reading.');
    await page.locator('[id^="edit-note-rev-"]').fill('Clarified scope');
    await page.getByRole('button', { name: 'Save revision', exact: true }).click();
    await expect(page.getByRole('status').first()).toContainText('Recorded revision for Work note');
    await expect(page.locator('.work-record-notes')).toContainText('1 revision');

    // 3. Archive & attach both a .md process_evidence file and a .pdf external_chat file.
    await page.getByLabel('Local evidence file path', { exact: true }).fill(mdFile);
    await page.getByLabel('Evidence kind', { exact: true }).selectOption('process_evidence');
    await page.getByLabel('Source label', { exact: true }).fill('Google Docs outline');
    await page.getByRole('button', { name: 'Archive and attach evidence', exact: true }).click();
    await expect(page.getByRole('status').first()).toContainText(
      'Archived and attached outline.md',
    );

    await page.getByLabel('Local evidence file path', { exact: true }).fill(pdfFile);
    await page.getByLabel('Evidence kind', { exact: true }).selectOption('external_chat');
    await page.getByLabel('Source label', { exact: true }).fill('External assistant receipt');
    await page.getByRole('button', { name: 'Archive and attach evidence', exact: true }).click();
    await expect(page.getByRole('status').first()).toContainText(
      'Archived and attached external-chat.pdf',
    );

    // 4. Redact an exact span on the inline .md attachment and verify it in Markdown export.
    await page.getByLabel('Redaction target type', { exact: true }).selectOption('attachment');
    await expect(page.locator('.work-record-preview-box')).toContainText('ConfidentialSpan99');
    await page.getByPlaceholder(/Optional: paste exact phrase/i).fill('ConfidentialSpan99');
    await page.getByRole('button', { name: 'Locate span', exact: true }).click();
    await page.getByLabel(/Redaction reason/i).fill('Private working token');
    await page.getByRole('button', { name: 'Record export redaction', exact: true }).click();
    await expect(page.getByRole('status').first()).toContainText(
      'Recorded visible export redaction',
    );

    // Download Markdown export and confirm placement + escaping + redaction marker.
    await page.getByLabel('Export readable timeline', { exact: true }).selectOption('markdown');
    const [mdDownload] = await Promise.all([
      page.waitForEvent('download'),
      page.getByRole('button', { name: 'Export work record', exact: true }).click(),
    ]);
    const mdStream = await mdDownload.createReadStream();
    const mdChunks: Buffer[] = [];
    for await (const chunk of mdStream) {
      mdChunks.push(Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk));
    }
    const mdText = Buffer.concat(mdChunks).toString('utf-8');
    expect(mdText).toContain('Google Docs outline');
    expect(mdText).toContain('\\[Redacted by Author: Private working token\\]');
    expect(mdText).not.toContain('ConfidentialSpan99');
    expect(mdText).toContain('External assistant receipt');

    // 5. Unlink the .pdf attachment and verify archived-retention disclosure.
    const unlinkPdfBtn = page.getByRole('button', { name: /Unlink attachment/i }).nth(1);
    await unlinkPdfBtn.click();
    await expect(page.getByRole('status').first()).toContainText('Unlinked evidence attachment');
    await expect(page.locator('.work-record-unlinked-attachments')).toContainText(
      'Previously unlinked attachments (1 — archived bytes retained)',
    );

    // 6. Accessibility audit across Paper / Dark / High-Contrast + 320px/200% reflow check.
    for (const theme of ['paper', 'dark', 'high-contrast'] as const) {
      await page.getByLabel('Appearance').selectOption(theme);
      const axe = await new AxeBuilder({ page })
        .withTags(['wcag2a', 'wcag2aa', 'wcag21aa'])
        .analyze();
      expect(
        axe.violations.map((v) => `${v.id}: ${v.description}`),
        `hybrid-work-record-${theme}`,
      ).toEqual([]);
    }
    await page.getByLabel('Appearance').selectOption('paper');
    await page.setViewportSize({ width: 320, height: 800 });
    await page.evaluate(() => {
      document.documentElement.style.fontSize = '200%';
    });
    expect(
      await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth),
    ).toBe(true);
  } finally {
    await fs.rm(tempDir, { recursive: true, force: true });
  }
});

test('local proofreading pass archival, separation of mechanics edits & comments, reconciliation, and 3-theme accessibility', async ({
  page,
}) => {
  const tempDir = await fs.mkdtemp(path.join(os.tmpdir(), 'rr-proofread-'));
  try {
    const draftV1 = path.join(tempDir, 'chapter1_v1.md');
    const draftV2 = path.join(tempDir, 'chapter1_v2.md');
    await fs.writeFile(
      draftV1,
      '# Opening Chapter\n\nThe essay opens with teh typo and <script>ignored</script> example.\n\nSecond paragraph cites Watson, 1999 in text.\n',
      'utf8',
    );
    await fs.writeFile(
      draftV2,
      '# Opening Chapter\n\nThe essay opens with the typo and <script>ignored</script> example.\n\nSecond paragraph cites Watson (1999, p. 12) in text.\n',
      'utf8',
    );

    const uniqueSuffix = `${Date.now()}-${Math.random().toString(36).slice(2, 6)}`;
    const courseTitle = `Proofread Ethics ${uniqueSuffix}`;
    const projectTitle = `Diff Draft Paper ${uniqueSuffix}`;

    await page.goto('/projects');
    await page.getByRole('button', { name: 'Create a course', exact: true }).click();
    await page.getByLabel('Term', { exact: true }).fill('Spring 2027');
    await page.getByLabel('Course title', { exact: true }).fill(courseTitle);
    await page.getByRole('button', { name: 'Create course', exact: true }).click();
    await expect(page.getByRole('status').first()).toContainText('Created course');

    await page.getByRole('link', { name: courseTitle, exact: true }).click();
    await page.getByLabel('Project title', { exact: true }).fill(projectTitle);
    await page.getByRole('button', { name: 'Create project', exact: true }).click();
    await expect(page.getByRole('status').first()).toContainText(
      `Created project “${projectTitle}”`,
    );
    await page.getByRole('link', { name: projectTitle, exact: true }).click();

    await expect(
      page.getByRole('heading', { name: 'Local proofreading passes and reconciliation', level: 3 }),
    ).toBeVisible();

    // Record a local proofreading pass via UI
    await page.getByLabel('Agent name', { exact: true }).fill('codex-proofreader');
    await page
      .getByLabel('Exported draft path (.docx, .md, or .txt)', { exact: true })
      .fill(draftV1);
    await page.getByLabel('Structured proofreading JSON', { exact: true }).fill(
      JSON.stringify({
        edits: [
          { category: 'spelling', before: 'teh', after: 'the', anchor: 'Opening' },
          {
            category: 'turabian',
            before: 'Watson, 1999',
            after: 'Watson 1999.',
            anchor: 'Paragraph 2',
          },
        ],
        comments: [
          { topic: 'structure', anchor: 'Opening', comment: 'Expand the thesis transition.' },
        ],
      }),
    );
    await page.getByRole('button', { name: 'Record proofreading pass', exact: true }).click();
    await expect(page.getByRole('status').first()).toContainText('Recorded proofreading pass');

    await expect(page.getByText('Proposed mechanics edits (2)')).toBeVisible();
    await expect(page.getByText('Substantive comments (1)')).toBeVisible();
    await expect(page.locator('.proofread-comments-subsection')).toContainText(
      'Expand the thesis transition.',
    );

    // Reconcile against v2 draft
    await page
      .getByLabel('Current draft path (.docx, .md, or .txt)', { exact: true })
      .fill(draftV2);
    await page.getByRole('button', { name: 'Reconcile draft changes', exact: true }).click();
    await expect(page.getByRole('status').first()).toContainText('Reconciled proofreading pass');
    await expect(page.locator('.proofread-reconciliation-box')).toContainText(
      '1 adopted, 0 rejected, 1 rewritten, 0 ambiguous',
    );

    // Confirm editorial decisions explicitly
    await page.getByRole('button', { name: 'Confirm editorial decisions', exact: true }).click();
    await expect(page.getByRole('status').first()).toContainText(
      'Confirmed author editorial decisions',
    );
    await expect(page.getByText('Author confirmed')).toHaveCount(2);

    // Verify 3-theme WCAG accessibility & 320px/200% zoom reflow
    for (const theme of ['paper', 'dark', 'high-contrast'] as const) {
      await page.getByLabel('Appearance').selectOption(theme);
      const axeRes = await new AxeBuilder({ page })
        .withTags(['wcag2a', 'wcag2aa', 'wcag21aa'])
        .analyze();
      expect(
        axeRes.violations.map((v) => `${v.id}: ${v.description}`),
        `proofreading-page-${theme}`,
      ).toEqual([]);
    }
    await page.getByLabel('Appearance').selectOption('paper');
    await page.setViewportSize({ width: 320, height: 800 });
    await page.evaluate(() => {
      document.documentElement.style.fontSize = '200%';
    });
    expect(
      await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth),
    ).toBe(true);
    await page.setViewportSize({ width: 1280, height: 900 });
    await page.evaluate(() => {
      document.documentElement.style.fontSize = '';
    });
    await page.emulateMedia({ colorScheme: 'light', media: 'print' });
    expect(
      await page.evaluate(() => {
        const forms = document.querySelector('.work-record-proofread-forms');
        return forms ? getComputedStyle(forms).display === 'none' : false;
      }),
    ).toBe(true);
    await page.emulateMedia({ colorScheme: 'light', media: 'screen' });
  } finally {
    await fs.rm(tempDir, { recursive: true, force: true });
  }
});
