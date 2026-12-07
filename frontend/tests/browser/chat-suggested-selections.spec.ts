import { expect, test } from '@playwright/test';
import AxeBuilder from '@axe-core/playwright';

const RESTRICTED_CANARY = 'Velvet lanterns drift slowly across the quiet northern canal';
const FORBIDDEN_EVERYDAY_RE = /\b(fingerprint\w*|bundle\w*|sha-?256|sha|hash\w*|pre-submission)\b/i;

test('Suggested selections, project context, Chicago 18 citation drafts, and Zotero reuse in project chat', async ({
  page,
  request,
  baseURL,
}, testInfo) => {
  const origin = new URL(baseURL ?? 'http://127.0.0.1:18799').origin;
  const runSuffix = testInfo.repeatEachIndex > 0 ? ` ${testInfo.repeatEachIndex + 1}` : '';
  const courseTitle = `Suggested Selections Seminar${runSuffix}`;
  const projectTitle = `Canal Selections & Citations Study${runSuffix}`;
  const LOCAL_ORIGIN_HEADERS = { Origin: origin };
  const cspOrConsoleErrors: string[] = [];
  page.on('console', (message) => {
    if (/Content Security|Refused to|Uncaught/.test(message.text())) {
      cspOrConsoleErrors.push(message.text());
    }
  });
  page.on('pageerror', (err) => cspOrConsoleErrors.push(err.message));

  try {
    // 1. Reset synthetic assistant & Zotero loopback stub (Zotero initially not running).
    const initResp = await request.post('/__testing/assistant', {
      headers: LOCAL_ORIGIN_HEADERS,
      data: {
        mode: 'ok',
        reset: true,
        enable_ready: true,
        monthly_usd: '10',
        tool_step_cap: 8,
      },
    });
    expect(initResp.ok()).toBe(true);

    const zoteroOffResp = await request.post('/__testing/zotero', {
      headers: LOCAL_ORIGIN_HEADERS,
      data: { running: false, clear: true },
    });
    expect(zoteroOffResp.ok()).toBe(true);

    // 2. Create a UNIQUE Course + Project (Work record ON by default).
    await page.goto('/projects');
    await page.getByRole('button', { name: 'Create a course', exact: true }).click();
    await page.getByLabel('Term', { exact: true }).fill('Spring 2028');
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
    await expect(page.getByRole('heading', { name: 'Project chats', level: 2 })).toBeVisible();
    const projectUrlMatch = page.url().match(/\/projects\/([^/?#]+)/);
    expect(projectUrlMatch).not.toBeNull();
    const projectId = projectUrlMatch![1];

    await page.getByRole('link', { name: 'Open project chats', exact: true }).click();
    await expect(page).toHaveURL(new RegExp(`/projects/${projectId}/chat$`));

    // 3. Script a multi-tool turn:
    //    Step 1: search_library for Quiet Canal Notes (Local only) AND Cedar Bridge (Bookshare)
    //    Step 2: suggest_selection for both + draft_citation for both
    //    Step 3: final reply pointing to both handles
    const scriptResp = await request.post('/__testing/assistant', {
      headers: LOCAL_ORIGIN_HEADERS,
      data: {
        mode: 'ok',
        tool_script: [
          {
            tool_calls: [
              {
                id: 'call_ss_search_1',
                name: 'search_library',
                arguments: { query: 'Velvet lanterns' },
              },
              {
                id: 'call_ss_search_2',
                name: 'search_library',
                arguments: { query: 'cedar bridge archives' },
              },
            ],
          },
          {
            tool_calls: [
              {
                id: 'call_ss_sugg_1',
                name: 'suggest_selection',
                arguments: {
                  handle: '{{FIRST_HANDLE}}',
                  reason: 'Primary Local only canal watch passage to review locally.',
                },
              },
              {
                id: 'call_ss_sugg_2',
                name: 'suggest_selection',
                arguments: {
                  handle: '{{SECOND_HANDLE}}',
                  reason: 'Cedar Bridge ferry archive comparison.',
                },
              },
              {
                id: 'call_ss_cite_1',
                name: 'draft_citation',
                arguments: { handle: '{{FIRST_HANDLE}}' },
              },
              {
                id: 'call_ss_cite_2',
                name: 'draft_citation',
                arguments: { handle: '{{SECOND_HANDLE}}' },
              },
            ],
          },
          {
            text: 'I suggested two passages from [{{FIRST_HANDLE}}] and [{{SECOND_HANDLE}}] for you to review locally, along with Chicago 18 citation drafts below.',
          },
        ],
      },
    });
    expect(scriptResp.ok()).toBe(true);

    const composer = page.getByLabel('Message', { exact: true });
    await composer.fill(
      'Suggest selections and draft Chicago 18 citations for Quiet Canal Notes and Cedar Bridge.',
    );
    await page.getByRole('button', { name: 'Send', exact: true }).click();

    // Polite status announcement announces the pending suggested selections!
    await expect(page.getByRole('status')).toContainText(
      /2 suggested selections awaiting your confirmation/i,
    );

    const firstTurn = page.locator('.chat-turn--assistant').first();
    const suggestionsRegion = firstTurn.locator('.chat-suggested-selections');
    await expect(suggestionsRegion).toBeVisible();

    // Local preview shows the exact Local only passage locally on the author's screen!
    await expect(suggestionsRegion).toContainText(RESTRICTED_CANARY);
    await expect(suggestionsRegion).toContainText(
      'Cedar bridge archives preserve local ferry schedules.',
    );

    // INVARIANT 5: ZERO Local only canary wording EVER appeared in outbound provider requests!
    const stateAfterTurn1 = await (await request.get('/__testing/assistant/state')).json();
    const outboundTurn1 = (stateAfterTurn1.all_request_payloads as string[]).join('\n');
    expect(outboundTurn1).not.toContain(RESTRICTED_CANARY);

    // 4. Keyboard-confirm the Quiet Canal Notes (Local only) suggested selection with one action!
    const confirmCanalBtn = suggestionsRegion.getByRole('button', {
      name: /Confirm selection: Quiet Canal Notes/i,
    });
    await expect(confirmCanalBtn).toBeVisible();
    await confirmCanalBtn.focus();
    await page.keyboard.press('Enter');

    await expect(page.getByRole('status')).toContainText(
      /suggested by the assistant, accepted by the author/i,
    );
    await expect(suggestionsRegion).toContainText(
      'suggested by the assistant, accepted by the author',
    );
    await expect(
      suggestionsRegion.getByRole('link', { name: /Open saved selection: Quiet Canal Notes/i }),
    ).toBeVisible();
    await expect(
      suggestionsRegion.getByRole('link', { name: /Open Chicago 18 citation: Quiet Canal Notes/i }),
    ).toBeVisible();

    // Focus transferred safely to the suggestion card heading (NOT dropped to <body>)!
    const activeTagAfterConfirm = await page.evaluate(() => ({
      tag: document.activeElement?.tagName ?? '',
      text: document.activeElement?.textContent ?? '',
    }));
    expect(activeTagAfterConfirm.tag).toMatch(/^H[45]$/);
    expect(activeTagAfterConfirm.text).toContain('Quiet Canal Notes');

    // 5. Dismiss the Cedar Bridge suggested selection -> recorded in work record!
    const dismissCedarBtn = suggestionsRegion.getByRole('button', {
      name: /Dismiss suggested selection: Cedar Bridge/i,
    });
    await dismissCedarBtn.click();
    await expect(page.getByRole('status')).toContainText(/Dismissed/i);
    await expect(suggestionsRegion).toContainText('Dismissed');

    // 6. Inspect Chicago 18 citation drafts: full note, short note, bibliography, warnings, ZERO Bookshare links!
    const citationRegion = firstTurn.locator('.chat-citation-drafts');
    await expect(citationRegion).toBeVisible();
    await expect(citationRegion).toContainText('Quiet Canal Notes');
    await expect(citationRegion).toContainText('Cedar Bridge');
    await expect(citationRegion).toContainText('Full note');
    await expect(citationRegion).toContainText('Short note');
    await expect(citationRegion).toContainText('Bibliography');
    await expect(citationRegion).toContainText('Verification warnings');
    const citationHtml = (await citationRegion.innerHTML()).toLowerCase();
    expect(citationHtml).not.toContain('bookshare.org');
    expect(citationHtml).not.toContain('read.bookshare.org');

    // 7. Test Send to Zotero when Zotero is NOT running -> clear message + CSL-JSON fallback!
    const firstCiteZoteroBtn = citationRegion
      .getByRole('button', { name: /Send to Zotero:/i })
      .first();
    await firstCiteZoteroBtn.click();
    await expect(citationRegion).toContainText(/Zotero/i);
    await expect(
      citationRegion.getByRole('button', { name: /Download CSL-JSON/i }).first(),
    ).toBeVisible();

    // Enable loopback Zotero Connector stub -> Send to Zotero succeeds from sources AND confirmed selection!
    const zoteroOnResp = await request.post('/__testing/zotero', {
      headers: LOCAL_ORIGIN_HEADERS,
      data: { running: true, clear: true },
    });
    expect(zoteroOnResp.ok()).toBe(true);

    const confirmedSelectionZoteroBtn = suggestionsRegion.getByRole('button', {
      name: /Send to Zotero: Quiet Canal Notes/i,
    });
    await confirmedSelectionZoteroBtn.click();
    await expect(suggestionsRegion).toContainText(/Sent .* to Zotero/i);

    const sourceZoteroBtn = firstTurn
      .locator('.chat-turn-sources')
      .getByRole('button', { name: /Send to Zotero:/i })
      .first();
    await sourceZoteroBtn.click();
    await expect(firstTurn.locator('.chat-turn-sources')).toContainText(/Sent .* to Zotero/i);

    const zoteroObserved = await (await request.get('/__testing/zotero')).json();
    expect(zoteroObserved.received_items.length).toBeGreaterThanOrEqual(2);
    expect(JSON.stringify(zoteroObserved.received_items).toLowerCase()).not.toContain(
      'bookshare.org',
    );

    // 8. Reload the page -> confirmed selection, dismissed selection, and citation drafts persist cleanly!
    await page.reload();
    const reloadedTurn = page.locator('.chat-turn--assistant').first();
    await expect(reloadedTurn.locator('.chat-suggested-selections')).toContainText(
      'suggested by the assistant, accepted by the author',
    );
    await expect(reloadedTurn.locator('.chat-suggested-selections')).toContainText('Dismissed');
    await expect(reloadedTurn.locator('.chat-citation-drafts')).toContainText('Quiet Canal Notes');

    // 9. Next turn: call list_project_selections -> pointer-only with ZERO Local only wording sent,
    //    AND enforce forbid_citation_drafting policy refusal!
    const policyScriptResp = await request.post('/__testing/assistant', {
      headers: LOCAL_ORIGIN_HEADERS,
      data: {
        mode: 'ok',
        project_policy: {
          project_id: projectId,
          restrictions: { forbid_citation_drafting: true },
        },
        tool_script: [
          {
            tool_calls: [
              {
                id: 'call_ctx_sels',
                name: 'list_project_selections',
                arguments: { limit: 10 },
              },
            ],
          },
          {
            tool_calls: [
              {
                id: 'call_cite_refused',
                name: 'draft_citation',
                arguments: { handle: '{{FIRST_HANDLE}}' },
              },
            ],
          },
          {
            text: 'Reviewed your saved project selection pointers. Citation drafting is disallowed by your project policy.',
          },
        ],
      },
    });
    expect(policyScriptResp.ok()).toBe(true);

    await composer.fill('Review my saved selections and draft another citation.');
    await page.getByRole('button', { name: 'Send', exact: true }).click();
    await expect(
      page.getByText(
        'Reviewed your saved project selection pointers. Citation drafting is disallowed by your project policy.',
      ),
    ).toBeVisible();

    const secondTurn = page.locator('.chat-turn--assistant').nth(1);
    await secondTurn.locator('.chat-tool-activity > summary').click();
    await expect(secondTurn.locator('.chat-tool-activity')).toContainText(
      'Policy refusal: forbid_citation_drafting',
    );
    await expect(secondTurn.locator('.chat-citation-drafts')).toHaveCount(0);

    // Confirm ZERO Local only canary text EVER left the computer across ALL turns!
    const stateFinal = await (await request.get('/__testing/assistant/state')).json();
    const outboundAll = (stateFinal.all_request_payloads as string[]).join('\n');
    expect(outboundAll).not.toContain(RESTRICTED_CANARY);

    // Plain-language copy guard across the rendered page.
    expect((await page.locator('main').innerText()) ?? '').not.toMatch(FORBIDDEN_EVERYDAY_RE);

    // 10. Work record verifies cleanly & Markdown export carries provenance + dismissal without canary!
    const verifyResp = await (
      await request.get(`/api/projects/${projectId}/work-record/verify`)
    ).json();
    expect(verifyResp.valid).toBe(true);

    const exportResp = await request.get(
      `/projects/${projectId}/work-record/export?format=markdown`,
    );
    expect(exportResp.ok()).toBe(true);
    const mdExport = await exportResp.text();
    expect(mdExport).toContain('suggested by the assistant, accepted by the author');
    expect(mdExport).toContain('Dismissed assistant selection suggestion');
    // Author's own confirmed Selection entry locally holds the verified excerpt, while the
    // entire AI assistance section (all tool calls, suggestions, and turns) stays canary-free!
    const aiSection = (mdExport.split('## AI assistance')[1] ?? '').split('\n## ')[0] ?? '';
    expect(aiSection.length).toBeGreaterThan(0);
    expect(aiSection).not.toContain(RESTRICTED_CANARY);

    // 11. Automated Axe accessibility scan across Paper, Dark, and High-contrast themes + 640px reflow!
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
  } finally {
    await request
      .post('/__testing/zotero', {
        headers: LOCAL_ORIGIN_HEADERS,
        data: { running: false, clear: true },
      })
      .catch(() => {});
  }
});
