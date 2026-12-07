import { expect, test } from '@playwright/test';
import AxeBuilder from '@axe-core/playwright';

const RESTRICTED_CANARY = 'Velvet lanterns drift slowly across the quiet northern canal';
const FORBIDDEN_EVERYDAY_RE = /\b(fingerprint\w*|bundle\w*|sha-?256|sha|hash\w*|pre-submission)\b/i;

test('Library research tools in chat: pointer-only Local only, ToolStepCap reload/continue, policy refusal, glossary/Scripture labels, Bookshare + reader round-trip restore, themes & reflow', async ({
  page,
  request,
  baseURL,
}) => {
  const origin = new URL(baseURL ?? 'http://127.0.0.1:18796').origin;
  const LOCAL_ORIGIN_HEADERS = { Origin: origin };
  const cspOrConsoleErrors: string[] = [];
  page.on('console', (message) => {
    if (/Content Security|Refused to|Uncaught/.test(message.text())) {
      cspOrConsoleErrors.push(message.text());
    }
  });
  page.on('pageerror', (err) => cspOrConsoleErrors.push(err.message));

  // 1. Reset synthetic assistant with tool_step_cap = 1 so step 2 pauses for user confirmation.
  const initResp = await request.post('/__testing/assistant', {
    headers: LOCAL_ORIGIN_HEADERS,
    data: {
      mode: 'ok',
      reset: true,
      enable_ready: true,
      monthly_usd: '10',
      tool_step_cap: 1,
    },
  });
  expect(initResp.ok()).toBe(true);

  // 2. Create a Course + Project (Work record ON by default).
  await page.goto('/projects');
  await page.getByRole('button', { name: 'Create a course', exact: true }).click();
  await page.getByLabel('Term', { exact: true }).fill('Fall 2027');
  await page.getByLabel('Course title', { exact: true }).fill('Research Tools Seminar');
  await page.getByRole('button', { name: 'Create course', exact: true }).click();
  await expect(page.getByRole('status').first()).toContainText('Created course');

  await page.getByRole('link', { name: 'Research Tools Seminar', exact: true }).click();
  await page.getByLabel('Project title', { exact: true }).fill('Canal & Romans Study');
  await page.getByRole('button', { name: 'Create project', exact: true }).click();
  await expect(page.getByRole('status').first()).toContainText(
    'Created project “Canal & Romans Study”',
  );

  await page.getByRole('link', { name: 'Canal & Romans Study', exact: true }).click();
  await expect(page.getByRole('heading', { name: 'Project chats', level: 2 })).toBeVisible();
  const projectUrlMatch = page.url().match(/\/projects\/([^/?#]+)/);
  expect(projectUrlMatch).not.toBeNull();
  const projectId = projectUrlMatch![1];

  await page.getByRole('link', { name: 'Open project chats', exact: true }).click();
  await expect(page).toHaveURL(new RegExp(`/projects/${projectId}/chat$`));

  // 3. Script a 2-step research sequence:
  //    Step 1: search_library("Velvet lanterns") -> Local only Passage pointer (Quiet Canal Notes)
  //    Step 2: lookup_scripture_passage("Romans 8:25") -> Inferred Scripture reference + Bookshare link (Romans Reflections)
  //    Final reply cites both handles inline!
  const scriptResp = await request.post('/__testing/assistant', {
    headers: LOCAL_ORIGIN_HEADERS,
    data: {
      mode: 'ok',
      tool_script: [
        {
          tool_calls: [
            {
              id: 'call_br_1',
              name: 'search_library',
              arguments: { query: 'Velvet lanterns' },
            },
          ],
        },
        {
          tool_calls: [
            {
              id: 'call_br_2',
              name: 'lookup_scripture_passage',
              arguments: { reference: 'Romans 8:25' },
            },
          ],
        },
        {
          text: 'Look first at [{{FIRST_HANDLE}}] on your computer, and compare the inferred Scripture context in [{{SECOND_HANDLE}}].',
        },
      ],
    },
  });
  expect(scriptResp.ok()).toBe(true);

  // Send question -> pauses cleanly after step 1 with ask-to-continue prompt!
  const composer = page.getByLabel('Message', { exact: true });
  await composer.fill('Find canal lantern mentions and Romans 8:25 commentary.');
  await page.getByRole('button', { name: 'Send', exact: true }).click();

  await expect(
    page.getByRole('heading', { level: 2, name: /Tool-step limit reached/i }),
  ).toBeVisible();
  await expect(composer).toBeDisabled();

  // Pause survives a full browser reload!
  await page.reload();
  await expect(
    page.getByRole('heading', { level: 2, name: /Tool-step limit reached/i }),
  ).toBeVisible();

  // Click Continue -> completes step 2 and renders full research reply!
  await page.getByRole('button', { name: /Continue \(up to 1 more step/i }).click();
  await expect(page.getByRole('status')).toContainText('Assistant replied.');

  const assistantTurn = page.locator('.chat-turn--assistant').first();
  await expect(assistantTurn).toContainText('Quiet Canal Notes');
  await expect(assistantTurn).toContainText('Direct match');
  await expect(assistantTurn).toContainText('Local only — Passage pointer');
  await expect(assistantTurn).toContainText('Inferred Scripture reference (from context)');

  // Open Library research steps disclosure and verify both steps + work record links appear.
  await assistantTurn.locator('.chat-tool-activity > summary').click();
  await expect(assistantTurn.locator('.chat-tool-activity')).toContainText('Library search');
  await expect(assistantTurn.locator('.chat-tool-activity')).toContainText('Scripture index');
  await expect(assistantTurn.locator('.chat-tool-activity')).toContainText('Exact search');
  await expect(assistantTurn.locator('.chat-tool-activity')).toContainText(/Work record #\d+/);

  // Bookshare handoff link points to read.bookshare.org for Romans Reflections (bookshare_id 5554321).
  const bookshareLink = assistantTurn
    .getByRole('link', { name: /Open in Bookshare Reader/i })
    .first();
  await expect(bookshareLink).toBeVisible();
  await expect(bookshareLink).toHaveAttribute(
    'href',
    /https:\/\/read\.bookshare\.org\/\?bookshareId=5554321/,
  );

  // INVARIANT 5: Zero Local only canary text EVER appeared in any outbound provider request!
  const stateResp = await (await request.get('/__testing/assistant/state')).json();
  const outboundJoined = (stateResp.all_request_payloads as string[]).join('\n');
  expect(outboundJoined).not.toContain(RESTRICTED_CANARY);

  // Plain-language copy guard across the rendered page.
  expect((await page.locator('main').innerText()) ?? '').not.toMatch(FORBIDDEN_EVERYDAY_RE);

  // 4. Test passage link round-trip: scroll down -> Open passage -> Return to chat -> restores scroll & focus!
  const openPassageLink = assistantTurn
    .locator('.chat-turn-sources')
    .getByRole('link', { name: /^Open passage:/i })
    .first();
  await expect(openPassageLink).toBeVisible();
  const expectedLinkId = await openPassageLink.getAttribute('id');
  expect(expectedLinkId).toBeTruthy();

  // Ensure the page is tall enough to scroll and capture a positive scrollY before clicking.
  await page.evaluate(() => {
    document.body.style.minHeight = '2600px';
    window.scrollTo(0, 260);
  });
  const scrollBeforeClick = await page.evaluate(() => window.scrollY);
  expect(scrollBeforeClick).toBeGreaterThanOrEqual(200);

  await openPassageLink.click();
  await expect(page).toHaveURL(/\/(?:read|units)\//);
  const returnBannerLink = page.getByRole('link', { name: /^Return to chat:/i });
  await expect(returnBannerLink).toBeVisible();

  await returnBannerLink.click();
  await expect(page).toHaveURL(new RegExp(`/projects/${projectId}/chat/chat_`));
  await expect
    .poll(async () => page.evaluate(() => document.activeElement?.id ?? ''))
    .toBe(expectedLinkId);
  await expect.poll(async () => page.evaluate(() => window.scrollY)).toBeGreaterThanOrEqual(100);

  // Also test browser Back (POP) restoration after opening a passage link!
  await page.evaluate(() => {
    document.body.style.minHeight = '2600px';
    window.scrollTo(0, 240);
  });
  await page.locator(`#${expectedLinkId}`).click();
  await expect(page).toHaveURL(/\/(?:read|units)\//);
  await page.goBack();
  await expect(page).toHaveURL(new RegExp(`/projects/${projectId}/chat/chat_`));
  await expect
    .poll(async () => page.evaluate(() => document.activeElement?.id ?? ''))
    .toBe(expectedLinkId);

  // 5. Enforce project policy forbid_semantic_search and verify refusal badge + valid work record!
  const patchPolicyResp = await request.post('/__testing/assistant', {
    headers: LOCAL_ORIGIN_HEADERS,
    data: {
      mode: 'ok',
      tool_step_cap: 4,
      project_policy: {
        project_id: projectId,
        restrictions: { forbid_semantic_search: true },
      },
      tool_script: [
        {
          tool_calls: [
            {
              id: 'call_sem_blocked',
              name: 'search_library',
              arguments: { query: 'river thread', mode: 'semantic' },
            },
          ],
        },
        { text: 'Semantic search was refused by project policy.' },
      ],
    },
  });
  expect(patchPolicyResp.ok()).toBe(true);

  await composer.fill('Try semantic search under policy.');
  await page.getByRole('button', { name: 'Send', exact: true }).click();
  await expect(page.getByText('Semantic search was refused by project policy.')).toBeVisible();
  const secondTurn = page.locator('.chat-turn--assistant').nth(1);
  await secondTurn.locator('.chat-tool-activity > summary').click();
  await expect(secondTurn.locator('.chat-tool-activity')).toContainText(
    'Policy refusal: forbid_semantic_search',
  );

  // Work record verifies cleanly and export renders research tools without Local only canary!
  const verifyResp = await (
    await request.get(`/api/projects/${projectId}/work-record/verify`)
  ).json();
  expect(verifyResp.valid).toBe(true);

  const exportResp = await request.get(`/projects/${projectId}/work-record/export?format=markdown`);
  expect(exportResp.ok()).toBe(true);
  const mdExport = await exportResp.text();
  expect(mdExport).toContain('Library research tools');
  expect(mdExport).toContain('Passage pointers supplied');
  expect(mdExport).not.toContain(RESTRICTED_CANARY);

  // 6. Automated Axe accessibility scan across Paper, Dark, and High-contrast themes + 200% zoom reflow.
  for (const theme of ['paper', 'dark', 'high-contrast'] as const) {
    await page.evaluate((t) => {
      document.documentElement.dataset.theme = t;
    }, theme);
    const axeResults = await new AxeBuilder({ page })
      .withTags(['wcag2a', 'wcag2aa', 'wcag21aa'])
      .analyze();
    expect(axeResults.violations, `Axe violations in ${theme} theme`).toEqual([]);
  }

  await page.setViewportSize({ width: 640, height: 900 });
  const overflowPx = await page.evaluate(
    () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
  );
  expect(overflowPx).toBeLessThanOrEqual(1);

  expect(cspOrConsoleErrors).toEqual([]);
});
