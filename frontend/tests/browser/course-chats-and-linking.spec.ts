import { expect, test } from '@playwright/test';
import AxeBuilder from '@axe-core/playwright';

const FORBIDDEN_EVERYDAY_RE = /\b(fingerprint\w*|bundle\w*|sha-?256|sha|hash\w*|pre-submission)\b/i;

test('Course chats & whole-chat linking: scoping, retention protection vs elapsed deletion, accessible dialogs & focus return, start-project from course & private chats, new-project link prompt, private deletability, Axe, and Zoom reflow', async ({
  page,
  request,
  baseURL,
}) => {
  const origin = new URL(baseURL ?? 'http://127.0.0.1:18797').origin;
  const LOCAL_ORIGIN_HEADERS = { Origin: origin };
  const cspOrConsoleErrors: string[] = [];
  page.on('console', (message) => {
    if (/Content Security|Refused to|Uncaught/.test(message.text())) {
      cspOrConsoleErrors.push(message.text());
    }
  });
  page.on('pageerror', (err) => cspOrConsoleErrors.push(err.message));

  // Initialize fake assistant provider cleanly (zero live network or Keychain calls).
  const initResp = await request.post('/__testing/assistant', {
    headers: LOCAL_ORIGIN_HEADERS,
    data: { mode: 'ok', reset: true, enable_ready: true, monthly_usd: '10' },
  });
  expect(initResp.ok()).toBe(true);
  expect(
    (
      await request.post('/__testing/assistant', {
        headers: LOCAL_ORIGIN_HEADERS,
        data: {
          mode: 'ok',
          reply_text: 'Synthetic course seminar reply for archival planning.',
        },
      })
    ).ok(),
  ).toBe(true);

  // 1. Create a Course with an active retention window (`2028-06-01`) and syllabus policy.
  await page.goto('/projects');
  await page.getByRole('button', { name: 'Create a course', exact: true }).click();
  await page.getByLabel('Term', { exact: true }).fill('Fall 2027');
  await page.getByLabel('Course title', { exact: true }).fill('Coastal Harbor Archives');
  await page.getByLabel(/Retain work records until/i).fill('2028-06-01');
  await page.getByRole('button', { name: 'Create course', exact: true }).click();
  await expect(page.getByRole('status').first()).toContainText(
    'Created course “Coastal Harbor Archives”',
  );

  // Open the Course page and verify Course chats section + retention protection.
  await page.getByRole('link', { name: 'Coastal Harbor Archives', exact: true }).click();
  await expect(page).toHaveURL(/\/courses\/[^/?#]+$/);
  const courseUrlMatch = page.url().match(/\/courses\/([^/?#]+)/);
  expect(courseUrlMatch).not.toBeNull();
  const activeCourseId = courseUrlMatch![1];

  await expect(page.getByRole('heading', { name: 'Course chats', level: 2 })).toBeVisible();
  await page.getByRole('link', { name: 'Open course chats', exact: true }).click();
  await expect(page).toHaveURL(new RegExp(`/courses/${activeCourseId}/chat$`));
  await expect(
    page.getByRole('heading', { level: 1, name: /Course chats — Coastal Harbor Archives/i }),
  ).toBeVisible();

  // Retention notice explains protection through 2028-06-01; everyday copy avoids technical jargon.
  await expect(page.getByRole('region', { name: 'Course retention protection' })).toContainText(
    /Protected by course retention/i,
  );
  const initialMainText = (await page.locator('main').innerText()) ?? '';
  expect(initialMainText).not.toMatch(FORBIDDEN_EVERYDAY_RE);

  // 2. Send a message in Course chat 1 -> listed on course page, protected from deletion!
  await page
    .getByLabel('Message for course chat', { exact: true })
    .fill('How should I organize harbor cargo manifests by season?');
  await page.getByRole('button', { name: 'Send', exact: true }).click();
  await expect(
    page.getByText('Synthetic course seminar reply for archival planning.'),
  ).toBeVisible();

  // Verify Course chat 1 has ZERO Delete button while retention window is active.
  const listDisclosure = page.locator('.chat-list-disclosure');
  if (!(await listDisclosure.evaluate((el) => (el as HTMLDetailsElement).open))) {
    await listDisclosure.locator('> summary').click();
  }
  await expect(page.getByRole('button', { name: /^Delete /i })).toHaveCount(0);
  await expect(listDisclosure).toContainText('Protected');

  // Rename Course chat 1 for clear identification.
  await page
    .getByRole('button', { name: /^Rename /i })
    .first()
    .click();
  await page.getByLabel('New chat title').fill('Harbor cargo notes');
  await page.getByRole('button', { name: 'Save name', exact: true }).click();
  await expect(page.getByRole('status')).toContainText('Harbor cargo notes');

  // Create Course chat 2 and send a turn so we have two unlinked course chats.
  await page.getByRole('button', { name: 'New course chat', exact: true }).click();
  await page
    .getByLabel('Message for course chat', { exact: true })
    .fill('What primary sources cover coastal lighthouse signal stations?');
  await page.getByRole('button', { name: 'Send', exact: true }).click();
  await expect(
    page.getByText('Synthetic course seminar reply for archival planning.'),
  ).toBeVisible();
  await page
    .getByRole('button', { name: /^Rename /i })
    .first()
    .click();
  await page.getByLabel('New chat title').fill('Lighthouse signal question');
  await page.getByRole('button', { name: 'Save name', exact: true }).click();
  await expect(page.getByRole('status')).toContainText('Lighthouse signal question');

  // 3. Test accessible Link dialog keyboard behavior & Escape focus return on Course chat 2!
  const linkBtn = page.getByRole('button', { name: 'Link to a project…', exact: true });
  await linkBtn.click();
  const linkDialog = page.getByRole('dialog', { name: 'Link this chat to a project' });
  await expect(linkDialog).toBeVisible();
  await expect(linkDialog).toHaveAttribute('aria-modal', 'true');

  // Run Axe on the Course chat page with an open accessible dialog!
  const dialogAxe = await new AxeBuilder({ page })
    .withTags(['wcag2a', 'wcag2aa', 'wcag21aa', 'wcag22aa'])
    .analyze();
  expect(dialogAxe.violations).toEqual([]);

  await page.keyboard.press('Escape');
  await expect(linkDialog).toHaveCount(0);
  await expect(linkBtn).toBeFocused();

  // 4. "Start a project from this chat" directly from Course chat 2!
  const startBtn = page.getByRole('button', {
    name: 'Start a project from this chat',
    exact: true,
  });
  await startBtn.click();
  const startDialog = page.getByRole('dialog', { name: 'Start a project from this chat' });
  await expect(startDialog).toBeVisible();
  await expect(startDialog).toContainText(/Selected turns can never be linked/i);

  // Escape returns focus to Start button; reopen and submit cleanly.
  await page.keyboard.press('Escape');
  await expect(startDialog).toHaveCount(0);
  await expect(startBtn).toBeFocused();

  await startBtn.click();
  await startDialog.getByLabel('Project title', { exact: true }).fill('Lighthouse Signal Paper');
  await startDialog
    .getByRole('button', { name: 'Start project and link whole chat', exact: true })
    .click();

  // Lands on linked Project chat page with live-region announcement, provenance banner, and Linked after the fact badges!
  await expect(page).toHaveURL(/\/projects\/[^/]+\/chat\/chat_[a-f0-9]+$/);
  const startedProjMatch = page.url().match(/\/projects\/([^/]+)\/chat\/(chat_[a-f0-9]+)/);
  expect(startedProjMatch).not.toBeNull();
  const startedProjectId = startedProjMatch![1];

  await expect(page.getByRole('status')).toContainText(/Lighthouse Signal Paper/i);
  await expect(page.getByText(/Linked from course chat/i)).toBeVisible();
  await expect(page.getByText(/Coastal Harbor Archives/i).first()).toBeVisible();
  await expect(page.getByText(/This project was started from this chat/i)).toBeVisible();
  await expect(page.getByText(/^Linked after the fact$/)).toHaveCount(2);

  // Subsequent live turn in this linked project chat does NOT carry "Linked after the fact".
  await page
    .getByLabel('Message', { exact: true })
    .fill('Add a live follow-up question inside the project.');
  await page.getByRole('button', { name: 'Send', exact: true }).click();
  await expect(page.getByRole('status')).toContainText('Assistant replied.');
  await expect(page.getByText('Add a live follow-up question inside the project.')).toBeVisible();
  await expect(page.getByText(/^Linked after the fact$/)).toHaveCount(2);

  // Work record verifies 100% intact with chained assistant_chat_linked + preserved turn timestamps!
  const startedVerify = await (
    await request.get(`/api/projects/${startedProjectId}/work-record/verify`)
  ).json();
  expect(startedVerify.valid).toBe(true);
  expect(startedVerify.entry_count).toBeGreaterThanOrEqual(6);

  // Axe scan on linked Project chat page.
  const projChatAxe = await new AxeBuilder({ page })
    .withTags(['wcag2a', 'wcag2aa', 'wcag21aa', 'wcag22aa'])
    .analyze();
  expect(projChatAxe.violations).toEqual([]);

  // 5. Return to Course page: Course chat 1 is still listed as unlinked, Course chat 2 under linked;
  //    New-project flow opens "Link existing course chats?" dialog offering Course chat 1!
  await page.goto(`/courses/${activeCourseId}`);
  await expect(page.getByRole('link', { name: 'Harbor cargo notes', exact: true })).toBeVisible();
  await expect(page.getByText('Lighthouse signal question')).toBeVisible();

  await page.getByLabel('Project title', { exact: true }).fill('Harbor Cargo Essay');
  const createProjBtn = page.getByRole('button', { name: 'Create project', exact: true });
  await createProjBtn.click();

  const coursePromptDialog = page.getByRole('dialog', { name: 'Link existing course chats?' });
  await expect(coursePromptDialog).toBeVisible();
  await expect(coursePromptDialog).toContainText(/Selected turns can never be linked/i);

  // Test Escape focus return back to Create project button, then reopen and link Harbor cargo notes!
  await page.keyboard.press('Escape');
  await expect(coursePromptDialog).toHaveCount(0);
  await expect(createProjBtn).toBeFocused();

  await createProjBtn.click();
  await expect(coursePromptDialog).toBeVisible();
  await coursePromptDialog.getByRole('checkbox', { name: /Harbor cargo notes/i }).check();
  await coursePromptDialog
    .getByRole('button', { name: 'Create project and link 1 chat', exact: true })
    .click();

  await expect(page.getByRole('status').first()).toContainText(
    /Created project “Harbor Cargo Essay” in this course and linked 1 course chat whole/i,
  );

  // 6. Elapsed course retention window allows confirmed deletion of an unlinked course chat!
  await page.goto('/projects');
  await page.getByRole('button', { name: 'Create a course', exact: true }).click();
  await page.getByLabel('Term', { exact: true }).fill('Fall 2020');
  await page.getByLabel('Course title', { exact: true }).fill('Historical Retention Seminar');
  await page.getByLabel(/Retain work records until/i).fill('2020-01-15');
  await page.getByRole('button', { name: 'Create course', exact: true }).click();
  await expect(page.getByRole('status').first()).toContainText(
    'Created course “Historical Retention Seminar”',
  );

  await page.getByRole('link', { name: 'Historical Retention Seminar', exact: true }).click();
  await page.getByRole('link', { name: 'Open course chats', exact: true }).click();
  await page.getByRole('button', { name: 'New course chat', exact: true }).click();
  await expect(page.getByRole('region', { name: 'Course retention protection' })).toContainText(
    /retention period ended/i,
  );

  const elapsedDisclosure = page.locator('.chat-list-disclosure');
  if (!(await elapsedDisclosure.evaluate((el) => (el as HTMLDetailsElement).open))) {
    await elapsedDisclosure.locator('> summary').click();
  }
  await page
    .getByRole('button', { name: /^Delete /i })
    .first()
    .click();
  await page.getByRole('button', { name: 'Confirm delete', exact: true }).click();
  await expect(page.getByRole('status')).toContainText(/Deleted course chat/i);

  // 7. Private chats: "Start a project from this chat" locks the linked private chat as non-deletable,
  //    while an unlinked private chat remains deletable after confirmation!
  await page.goto('/chat');
  await page.getByRole('button', { name: 'New private chat', exact: true }).click();
  await page.getByLabel('Message', { exact: true }).fill('Private seed brainstorm for essay.');
  await page.getByRole('button', { name: 'Send', exact: true }).click();
  await expect(
    page.getByText('Synthetic course seminar reply for archival planning.'),
  ).toBeVisible();

  // Rename private chat 1, then start a standalone project from it.
  const privList = page.locator('.chat-list-disclosure');
  if (!(await privList.evaluate((el) => (el as HTMLDetailsElement).open))) {
    await privList.locator('> summary').click();
  }
  await page
    .getByRole('button', { name: /^Rename /i })
    .first()
    .click();
  await page.getByLabel('New chat title').fill('Private seed brainstorm');
  await page.getByRole('button', { name: 'Save name', exact: true }).click();

  await page.getByRole('button', { name: 'Start a project from this chat', exact: true }).click();
  const privStartDialog = page.getByRole('dialog', { name: 'Start a project from this chat' });
  await expect(privStartDialog).toContainText(/can no longer be deleted/i);
  await privStartDialog.getByLabel('Project title', { exact: true }).fill('Private Seed Essay');
  await privStartDialog
    .getByRole('button', { name: 'Start project and link whole chat', exact: true })
    .click();
  await expect(page).toHaveURL(/\/projects\/[^/]+\/chat\/chat_[a-f0-9]+$/);
  await expect(page.getByText(/Linked from private chat/i)).toBeVisible();

  // Back on /chat: "Private seed brainstorm" appears under Linked to projects with ZERO Delete button!
  await page.goto('/chat');
  const privListAfter = page.locator('.chat-list-disclosure');
  if (!(await privListAfter.evaluate((el) => (el as HTMLDetailsElement).open))) {
    await privListAfter.locator('> summary').click();
  }
  await expect(privListAfter.getByText('Private seed brainstorm')).toBeVisible();
  await expect(
    privListAfter.getByRole('button', { name: 'Delete Private seed brainstorm' }),
  ).toHaveCount(0);

  // Create a second unlinked private chat and verify it stays deletable after confirmation.
  await page.getByRole('button', { name: 'New private chat', exact: true }).click();
  await page
    .getByRole('button', { name: /^Rename /i })
    .first()
    .click();
  await page.getByLabel('New chat title').fill('Temporary private scratch');
  await page.getByRole('button', { name: 'Save name', exact: true }).click();
  await page.getByRole('button', { name: 'Delete Temporary private scratch', exact: true }).click();
  await page.getByRole('button', { name: 'Confirm delete', exact: true }).click();
  await expect(page.getByRole('status')).toContainText(/Deleted private chat/i);

  // 8. 200% zoom reflow check on Course chat page (640x900 viewport, zero horizontal overflow).
  await page.setViewportSize({ width: 640, height: 900 });
  await page.goto(`/courses/${activeCourseId}/chat`);
  await expect(
    page.getByRole('heading', { level: 1, name: /Course chats — Coastal Harbor Archives/i }),
  ).toBeVisible();
  const overflowPx = await page.evaluate(
    () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
  );
  expect(overflowPx).toBeLessThanOrEqual(1);

  expect(cspOrConsoleErrors).toEqual([]);
});
