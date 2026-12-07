import { expect, test } from '@playwright/test';
import AxeBuilder from '@axe-core/playwright';
import fs from 'node:fs/promises';

const RESTRICTED_QUOTE =
  'Velvet lanterns drift slowly across the quiet northern canal before dawn breaks.';

const FORBIDDEN_EVERYDAY_RE = /\b(fingerprint\w*|bundle\w*|sha-?256|sha|hash\w*|pre-submission)\b/i;

test('Project chats: live work-record append, Edit & resend + Regenerate branches, early stop, failure, outgoing check, export ordering & standalone HTML Axe, disabled-record deletion, Axe 3 themes, and Zoom reflow', async ({
  page,
  context,
  request,
  baseURL,
}) => {
  const origin = new URL(baseURL ?? 'http://127.0.0.1:18794').origin;
  const LOCAL_ORIGIN_HEADERS = { Origin: origin };
  const cspOrConsoleErrors: string[] = [];
  page.on('console', (message) => {
    if (/Content Security|Refused to|Uncaught/.test(message.text())) {
      cspOrConsoleErrors.push(message.text());
    }
  });
  page.on('pageerror', (err) => cspOrConsoleErrors.push(err.message));

  // Initialize fake provider cleanly, then set custom initial reply text.
  const initResp = await request.post('/__testing/assistant', {
    headers: LOCAL_ORIGIN_HEADERS,
    data: { mode: 'ok', reset: true, enable_ready: true, monthly_usd: '10' },
  });
  expect(initResp.ok()).toBe(true);
  expect(
    (
      await request.post('/__testing/assistant', {
        headers: LOCAL_ORIGIN_HEADERS,
        data: { mode: 'ok', reply_text: 'Initial project reply one.' },
      })
    ).ok(),
  ).toBe(true);

  // 1. Create a Course and a Course project (Project work record ON by default).
  await page.goto('/projects');
  await page.getByRole('button', { name: 'Create a course', exact: true }).click();
  await page.getByLabel('Term', { exact: true }).fill('Spring 2027');
  await page.getByLabel('Course title', { exact: true }).fill('Seminar on Composition');
  await page.getByRole('button', { name: 'Create course', exact: true }).click();
  await expect(page.getByRole('status').first()).toContainText('Created course');

  await page.getByRole('link', { name: 'Seminar on Composition', exact: true }).click();
  await page.getByLabel('Project title', { exact: true }).fill('Recorded Essay Project');
  await page.getByRole('button', { name: 'Create project', exact: true }).click();
  await expect(page.getByRole('status').first()).toContainText(
    'Created project “Recorded Essay Project”',
  );

  // Open the recorded project and navigate via its Project chats card.
  await page.getByRole('link', { name: 'Recorded Essay Project', exact: true }).click();
  await expect(page.getByRole('heading', { name: 'Project chats', level: 2 })).toBeVisible();
  const projectUrlMatch = page.url().match(/\/projects\/([^/?#]+)/);
  expect(projectUrlMatch).not.toBeNull();
  const recordedProjectId = projectUrlMatch![1];

  await page.getByRole('link', { name: 'Open project chats', exact: true }).click();
  await expect(page).toHaveURL(new RegExp(`/projects/${recordedProjectId}/chat$`));
  await expect(
    page.getByRole('heading', { level: 1, name: /Project chats — Recorded Essay Project/i }),
  ).toBeVisible();

  // Plain live-recording notice, zero off-the-record toggle, clean everyday copy.
  const recordingNotice = page.getByRole('region', { name: 'Work record status' });
  await expect(recordingNotice).toContainText(/Recorded live in this project’s work record/i);
  await expect(page.getByRole('checkbox', { name: /off-the-record/i })).toHaveCount(0);
  await expect(page.getByLabel('Page layout')).toHaveValue('full-page');
  await expect(page.getByLabel('Reply delivery')).toHaveValue('all-at-once');

  const initialMainText = (await page.locator('main').innerText()) ?? '';
  expect(initialMainText).not.toMatch(FORBIDDEN_EVERYDAY_RE);

  // 2. Send first prompt -> recorded live in project work record, chain verifies intact, zero Delete button.
  const composer = page.getByLabel('Message', { exact: true });
  await composer.fill('Help me examine my opening thesis claim.');
  await page.getByRole('button', { name: 'Send', exact: true }).click();

  await expect(page.getByText('Initial project reply one.')).toBeVisible();
  await expect(page.getByRole('status')).toContainText('Assistant replied.');
  await expect(page.locator('.chat-turn--assistant .chat-turn-meta').first()).toContainText(
    /gpt-6\.2-sol.*reading-room-project-v4/,
  );

  const verifyAfterFirst = await (
    await request.get(`/api/projects/${recordedProjectId}/work-record/verify`)
  ).json();
  expect(verifyAfterFirst.valid).toBe(true);
  expect(verifyAfterFirst.entry_count).toBeGreaterThanOrEqual(3);

  // Chat list has ZERO Delete button while work record is enabled.
  const listSummary = page.locator('.chat-list-disclosure > summary');
  const listOpen = await page
    .locator('.chat-list-disclosure')
    .evaluate((el) => (el as HTMLDetailsElement).open);
  if (!listOpen) {
    await listSummary.click();
  }
  await expect(page.getByRole('button', { name: /^Delete /i })).toHaveCount(0);
  await expect(page.locator('.chat-list-disclosure')).toContainText('Recorded');

  // 3. Regenerate: keeps BOTH responses, shows latest by default, allows switching & Return to latest path.
  expect(
    (
      await request.post('/__testing/assistant', {
        headers: LOCAL_ORIGIN_HEADERS,
        data: { mode: 'ok', reply_text: 'Regenerated second response.' },
      })
    ).ok(),
  ).toBe(true);
  await page.getByRole('button', { name: /^Regenerate reply:/i }).click();
  await expect(page.getByText('Regenerated second response.')).toBeVisible();
  await expect(page.getByText('Response 2 of 2')).toBeVisible();

  await page.getByRole('button', { name: 'Previous assistant response', exact: true }).click();
  await expect(page.getByText('Response 1 of 2')).toBeVisible();
  await expect(page.getByText('Initial project reply one.')).toBeVisible();
  await expect(page.getByText(/Viewing an earlier branch/i)).toBeVisible();

  await page.getByRole('button', { name: 'Return to latest path', exact: true }).click();
  await expect(page.getByText('Response 2 of 2')).toBeVisible();
  await expect(page.getByText('Regenerated second response.')).toBeVisible();

  // 4. Edit and resend: adds a new prompt branch without removing the original prompt!
  expect(
    (
      await request.post('/__testing/assistant', {
        headers: LOCAL_ORIGIN_HEADERS,
        data: { mode: 'ok', reply_text: 'Reply for edited thesis branch.' },
      })
    ).ok(),
  ).toBe(true);
  await page.getByRole('button', { name: /^Edit and resend:/i }).click();
  await page
    .getByLabel(/Edit prompt \(creates a new branch/i)
    .fill('Revised thesis framing question for branch two.');
  await page.getByRole('button', { name: 'Send edited branch', exact: true }).click();
  await expect(page.getByText('Reply for edited thesis branch.')).toBeVisible();
  await expect(page.getByText('Version 2 of 2')).toBeVisible();

  // Switch back to Version 1 of 2 to verify original prompt and earlier branch remain preserved.
  await page.getByRole('button', { name: 'Previous prompt version', exact: true }).click();
  await expect(page.getByText('Version 1 of 2')).toBeVisible();
  await expect(page.locator('.chat-turn--user .chat-turn-body').first()).toContainText(
    'Help me examine my opening thesis claim.',
  );
  await page.getByRole('button', { name: 'Return to latest path', exact: true }).click();
  await expect(page.getByText('Version 2 of 2')).toBeVisible();

  // 5. Opt-in streaming + mid-turn Stop recorded honestly in the work record.
  expect(
    (
      await request.post('/__testing/assistant', {
        headers: LOCAL_ORIGIN_HEADERS,
        data: {
          mode: 'ok',
          stream_chunks: ['Partial streamed opening. ', 'Second sentence held for Stop.'],
          hold_after_first_chunk: true,
        },
      })
    ).ok(),
  ).toBe(true);

  await page.getByLabel('Reply delivery').selectOption('stream');
  await composer.fill('Stream a critique I will stop early.');
  await page.getByRole('button', { name: 'Send', exact: true }).click();

  await expect
    .poll(async () => {
      const st = await request.get('/__testing/assistant/state');
      return (await st.json()).stream_held;
    })
    .toBe(true);
  await expect(page.locator('.chat-turn--streaming')).toContainText('Partial streamed opening.');
  await page.getByRole('button', { name: 'Stop' }).click();
  await expect(page.getByRole('status')).toContainText(/Stopped early/i);
  await expect(page.locator('.chat-turn--stopped')).toContainText('Partial streamed opening.');

  const verifyAfterStop = await (
    await request.get(`/api/projects/${recordedProjectId}/work-record/verify`)
  ).json();
  expect(verifyAfterStop.valid).toBe(true);

  // Release streaming hold and switch back to all-at-once.
  expect(
    (
      await request.post('/__testing/assistant', {
        headers: LOCAL_ORIGIN_HEADERS,
        data: { mode: 'timeout', hold_after_first_chunk: false, stream_chunks: [] },
      })
    ).ok(),
  ).toBe(true);
  await page.getByLabel('Reply delivery').selectOption('all-at-once');

  // 6. Provider timeout failure recorded honestly (sent, no reply, reason) and chain still verifies.
  await composer.fill('Prompt during provider timeout.');
  await page.getByRole('button', { name: 'Send', exact: true }).click();
  await expect(page.getByRole('alert')).toContainText(/timed out|wait/i);
  await expect(page.locator('.chat-turn--failed')).toContainText('No reply received.');

  const verifyAfterFailure = await (
    await request.get(`/api/projects/${recordedProjectId}/work-record/verify`)
  ).json();
  expect(verifyAfterFailure.valid).toBe(true);

  // 7. Outgoing-text check on restricted quote: withhold sends placeholder only, never leaks into provider or exports.
  expect(
    (
      await request.post('/__testing/assistant', {
        headers: LOCAL_ORIGIN_HEADERS,
        data: {
          mode: 'ok',
          reply_text: 'Reflecting on [Quotation 1, kept on this computer] cleanly.',
        },
      })
    ).ok(),
  ).toBe(true);
  await composer.fill(`Please examine this line: "${RESTRICTED_QUOTE}"`);
  await page.getByRole('button', { name: 'Send', exact: true }).click();
  await expect(
    page.getByRole('heading', { level: 2, name: /Local only text detected/i }),
  ).toBeVisible();
  await expect(page.getByRole('button', { name: /send anyway/i })).toHaveCount(0);
  await page.getByRole('button', { name: 'Withhold matched quotations and send' }).click();
  await expect(page.getByRole('status')).toContainText('Assistant replied.');

  const providerState = await (await request.get('/__testing/assistant/state')).json();
  for (const sentMsg of providerState.last_request_messages as string[]) {
    expect(sentMsg).not.toContain('Velvet lanterns drift slowly');
  }

  // 8. Axe WCAG 2.1 AA across Paper, Dark, and High-contrast themes on recorded project chat!
  for (const theme of ['paper', 'dark', 'high-contrast'] as const) {
    await page.getByLabel('Appearance').selectOption(theme);
    const axe = await new AxeBuilder({ page })
      .withTags(['wcag2a', 'wcag2aa', 'wcag21aa'])
      .analyze();
    expect(
      axe.violations.map((v) => `${v.id}: ${v.description}`),
      `project-chat-recorded-${theme}`,
    ).toEqual([]);
  }
  await page.getByLabel('Appearance').selectOption('system');

  // Zoom reflow at 426px and 320px viewports with zero horizontal overflow.
  for (const width of [426, 320]) {
    await page.setViewportSize({ width, height: 800 });
    const overflow = await page.evaluate(
      () => document.documentElement.scrollWidth > document.documentElement.clientWidth,
    );
    expect(overflow, `horizontal overflow at ${width}px`).toBe(false);
  }
  await page.setViewportSize({ width: 1280, height: 900 });

  // Print media hides composer while keeping recorded turns visible.
  await page.emulateMedia({ media: 'print' });
  await expect(page.locator('.chat-composer-section')).toBeHidden();
  await expect(page.locator('.chat-turn--assistant').first()).toBeVisible();
  await page.emulateMedia({ media: 'screen' });

  // 9. Return to Project detail page, download Markdown & HTML work-record exports, verify ordering, all branches, wording-free outgoing checks, and standalone HTML Axe!
  await page.getByRole('link', { name: /Open project work record/i }).click();
  await expect(page.getByRole('heading', { name: 'Project work record', level: 2 })).toBeVisible();

  await page.getByLabel('Export readable timeline', { exact: true }).selectOption('markdown');
  const [mdDownload] = await Promise.all([
    page.waitForEvent('download'),
    page.getByRole('button', { name: 'Export work record', exact: true }).click(),
  ]);
  const mdText = await fs.readFile((await mdDownload.path())!, 'utf-8');
  expect(mdText.indexOf("## Process summary: Author's work")).toBeGreaterThan(-1);
  expect(mdText.indexOf("## Process summary: Author's work")).toBeLessThan(
    mdText.indexOf('## AI assistance'),
  );
  expect(mdText.indexOf('## AI assistance')).toBeLessThan(
    mdText.indexOf('## Project assistant chats (complete record, all branches)'),
  );
  expect(mdText.indexOf('## Project assistant chats (complete record, all branches)')).toBeLessThan(
    mdText.indexOf('## Complete evidence timeline'),
  );
  // Every branch preserved whole in appendix; zero restricted wording anywhere!
  expect(mdText).toContain('Help me examine my opening thesis claim.');
  expect(mdText).toContain('Initial project reply one.');
  expect(mdText).toContain('Regenerated second response.');
  expect(mdText).toContain('Revised thesis framing question for branch two.');
  expect(mdText).toContain('Reply for edited thesis branch.');
  expect(mdText).not.toContain('Velvet lanterns drift slowly');

  await page.getByLabel('Export readable timeline', { exact: true }).selectOption('html');
  const [htmlDownload] = await Promise.all([
    page.waitForEvent('download'),
    page.getByRole('button', { name: 'Export work record', exact: true }).click(),
  ]);
  const htmlText = await fs.readFile((await htmlDownload.path())!, 'utf-8');
  expect(htmlText).not.toContain('Velvet lanterns drift slowly');
  expect(htmlText).toContain('id="project-assistant-chats"');
  expect(htmlText).toContain('Latest path');
  expect(htmlText).toContain('Earlier branch');

  const exportPage = await context.newPage();
  await exportPage.setContent(htmlText, { waitUntil: 'load' });
  await expect(exportPage.locator('script')).toHaveCount(0);
  const exportAxe = await new AxeBuilder({ page: exportPage })
    .withTags(['wcag2a', 'wcag2aa', 'wcag21aa'])
    .analyze();
  expect(
    exportAxe.violations.map((v) => `${v.id}: ${v.description}`),
    'exported-html-with-project-chats-axe',
  ).toEqual([]);
  await exportPage.close();

  // 10. Project WITHOUT an enabled work record: standalone project defaults to work record OFF, states unrecorded plainly, and allows confirmed deletion.
  await page.goto('/projects');
  await page.getByRole('button', { name: 'Create a project', exact: true }).click();
  await page.getByLabel('Project title', { exact: true }).fill('Unrecorded Scratchpad Project');
  await page.getByRole('button', { name: 'Create project', exact: true }).click();
  await expect(page.getByRole('status').first()).toContainText(
    'Created project “Unrecorded Scratchpad Project”',
  );
  await page.getByRole('link', { name: 'Unrecorded Scratchpad Project', exact: true }).click();
  await page.getByRole('link', { name: 'Open project chats', exact: true }).click();

  await expect(page.getByRole('region', { name: 'Work record status' })).toContainText(
    /Work record is off — project chats are unrecorded\./i,
  );
  await expect(page.getByRole('checkbox', { name: /off-the-record/i })).toHaveCount(0);

  const unrecComposer = page.getByLabel('Message', { exact: true });
  await unrecComposer.fill('Quick unrecorded scratchpad note.');
  await page.getByRole('button', { name: 'Send', exact: true }).click();
  await expect(page.getByRole('status')).toContainText('Assistant replied.');

  const unrecListOpen = await page
    .locator('.chat-list-disclosure')
    .evaluate((el) => (el as HTMLDetailsElement).open);
  if (!unrecListOpen) {
    await page.locator('.chat-list-disclosure > summary').click();
  }
  await page
    .getByRole('button', { name: /^Delete /i })
    .first()
    .click();
  await expect(page.locator('.chat-delete-confirm')).toBeVisible();
  await page.getByRole('button', { name: 'Confirm delete', exact: true }).click();
  await expect(page.getByRole('status')).toContainText(/Deleted unrecorded project chat/i);

  // Axe check on unrecorded notice too.
  const unrecAxe = await new AxeBuilder({ page })
    .withTags(['wcag2a', 'wcag2aa', 'wcag21aa'])
    .analyze();
  expect(
    unrecAxe.violations.map((v) => `${v.id}: ${v.description}`),
    'project-chat-unrecorded-axe',
  ).toEqual([]);

  expect(cspOrConsoleErrors).toEqual([]);
});

test('Project chat activity rules: header rules + honest enforcement label, syllabus quoting & structured decline recording, forbid_all_ai code block, Axe 3 themes & Zoom reflow', async ({
  page,
  request,
  baseURL,
}) => {
  const origin = new URL(baseURL ?? 'http://127.0.0.1:18795').origin;
  const LOCAL_ORIGIN_HEADERS = { Origin: origin };
  const cspOrConsoleErrors: string[] = [];
  page.on('console', (message) => {
    if (/Content Security|Refused to|Uncaught/.test(message.text())) {
      cspOrConsoleErrors.push(message.text());
    }
  });
  page.on('pageerror', (err) => cspOrConsoleErrors.push(err.message));

  expect(
    (
      await request.post('/__testing/assistant', {
        headers: LOCAL_ORIGIN_HEADERS,
        data: { mode: 'ok', reset: true, enable_ready: true, monthly_usd: '10' },
      })
    ).ok(),
  ).toBe(true);

  const syllabusStatement =
    'Brainstorming and draft feedback are allowed; AI outlining and essay writing are prohibited.';

  // 1. Create Course with syllabus AI statement (defaults: outlining & writing_paper_text disallowed).
  await page.goto('/projects');
  await page.getByRole('button', { name: 'Create a course', exact: true }).click();
  await page.getByLabel('Term', { exact: true }).fill('Fall 2027');
  await page.getByLabel('Course title', { exact: true }).fill('Chat Activity Policy Seminar');
  await page.getByLabel(/Syllabus AI statement/i).fill(syllabusStatement);
  await page.getByRole('button', { name: 'Create course', exact: true }).click();
  await expect(page.getByRole('status').first()).toContainText('Created course');

  await page.getByRole('link', { name: 'Chat Activity Policy Seminar', exact: true }).click();
  await page.getByLabel('Project title', { exact: true }).fill('Ethics Policy Paper');
  await page.getByRole('button', { name: 'Create project', exact: true }).click();
  await expect(page.getByRole('status').first()).toContainText(
    'Created project “Ethics Policy Paper”',
  );

  await page.getByRole('link', { name: 'Ethics Policy Paper', exact: true }).click();
  await expect(page.getByRole('heading', { name: 'Project chats', level: 2 })).toBeVisible();
  const projectUrlMatch = page.url().match(/\/projects\/([^/?#]+)/);
  expect(projectUrlMatch).not.toBeNull();
  const projectId = projectUrlMatch![1];

  await page.getByRole('link', { name: 'Open project chats', exact: true }).click();
  await expect(page).toHaveURL(new RegExp(`/projects/${projectId}/chat$`));

  // 2. Verify chat policy header shows effective rules, honest enforcement label, and syllabus statement.
  const policyRegion = page.getByRole('region', { name: 'Chat activity rules' });
  await expect(policyRegion).toBeVisible();
  await expect(policyRegion).toContainText('Instruction the assistant follows');
  await expect(policyRegion).toContainText('Brainstorming and Q&A');
  await expect(policyRegion).toContainText('Outlining');
  await expect(policyRegion).toContainText('Feedback on your draft');
  await expect(policyRegion).toContainText('Writing text for your paper');

  await policyRegion.locator('details.chat-policy-statement > summary').click();
  await expect(policyRegion).toContainText(syllabusStatement);

  // 3. Queue a structured outlining decline -> send message -> verify decline card + recorded agent_policy_refusal.
  expect(
    (
      await request.post('/__testing/assistant', {
        headers: LOCAL_ORIGIN_HEADERS,
        data: {
          mode: 'ok',
          queue_decline: {
            rule: 'outlining',
            reason: 'The course policy does not allow AI outlining.',
            offered_alternative: 'We can brainstorm central questions instead.',
            quoted_syllabus_statement: true,
            reply_text: `I cannot create an outline under this course’s rules. Your syllabus states: "${syllabusStatement}" We can brainstorm central questions instead.`,
          },
        },
      })
    ).ok(),
  ).toBe(true);

  await page.getByLabel('Message', { exact: true }).fill('Please outline my ethics paper.');
  await page.getByRole('button', { name: 'Send', exact: true }).click();

  await expect(page.locator('.chat-decline-notice')).toContainText(/Policy decline recorded:/i);
  await expect(page.locator('.chat-decline-notice')).toContainText(/Outlining/);
  await expect(page.locator('.chat-decline-notice')).toContainText(
    /Course syllabus AI statement quoted\./,
  );
  await expect(page.locator('.chat-turn--assistant .chat-turn-body')).toContainText(
    syllabusStatement,
  );

  // Verify work record contains agent_policy_refusal and stays hash-chain valid.
  const wrVerify = await (
    await request.get(`/api/projects/${projectId}/work-record/verify`)
  ).json();
  expect(wrVerify.valid).toBe(true);
  expect(wrVerify.entry_count).toBeGreaterThanOrEqual(4);

  // Axe WCAG 2.1 AA across Paper, Dark, and High-contrast on chat policy header + decline card.
  for (const theme of ['paper', 'dark', 'high-contrast'] as const) {
    await page.getByLabel('Appearance').selectOption(theme);
    const axe = await new AxeBuilder({ page })
      .withTags(['wcag2a', 'wcag2aa', 'wcag21aa'])
      .analyze();
    expect(
      axe.violations.map((v) => `${v.id}: ${v.description}`),
      `project-chat-activity-rules-${theme}`,
    ).toEqual([]);
  }
  await page.getByLabel('Appearance').selectOption('system');

  // 4. Enable forbid_all_ai in code -> reload chat -> verify Enforced in code unavailable banner & disabled controls!
  expect(
    (
      await request.post('/__testing/studio-proofread-setup', {
        headers: LOCAL_ORIGIN_HEADERS,
        data: {
          enable_assistant: false,
          set_policy_project_id: projectId,
          policy_restrictions: { forbid_all_ai: true },
        },
      })
    ).ok(),
  ).toBe(true);

  await page.reload();
  const forbiddenRegion = page.getByRole('region', {
    name: /Assistant chat unavailable — No AI assistance permitted/i,
  });
  await expect(forbiddenRegion).toBeVisible();
  await expect(forbiddenRegion).toContainText('Enforced in code');
  await expect(forbiddenRegion).toContainText('forbid_all_ai');
  await expect(page.getByRole('button', { name: 'New project chat' })).toBeDisabled();
  await expect(page.getByLabel('Message', { exact: true })).toBeDisabled();
  await expect(page.getByRole('button', { name: 'Send', exact: true })).toBeDisabled();
  // Earlier conversation remains readable!
  await expect(page.locator('.chat-decline-notice')).toBeVisible();

  // Zoom reflow & Axe on forbid_all_ai state.
  for (const width of [426, 320]) {
    await page.setViewportSize({ width, height: 800 });
    const overflow = await page.evaluate(
      () => document.documentElement.scrollWidth > document.documentElement.clientWidth,
    );
    expect(overflow, `forbid_all_ai overflow at ${width}px`).toBe(false);
  }
  await page.setViewportSize({ width: 1280, height: 900 });
  const forbiddenAxe = await new AxeBuilder({ page })
    .withTags(['wcag2a', 'wcag2aa', 'wcag21aa'])
    .analyze();
  expect(
    forbiddenAxe.violations.map((v) => `${v.id}: ${v.description}`),
    'project-chat-forbid-all-ai-axe',
  ).toEqual([]);

  expect(cspOrConsoleErrors).toEqual([]);
});
