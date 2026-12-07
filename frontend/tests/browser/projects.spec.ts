import { expect, test } from '@playwright/test';
import AxeBuilder from '@axe-core/playwright';

test('courses and projects lifecycle, work-record prompt, reading list, project-linked usage, and accessibility', async ({
  page,
  request,
}) => {
  const state = (await (await request.get('/__testing/state')).json()) as {
    hit: { id: string };
  };

  // Navigate to Courses & projects via the primary navigation.
  await page.goto('/');
  await page.getByRole('link', { name: 'Courses & projects', exact: true }).click();
  await expect(page.getByRole('heading', { name: 'Courses and projects.' })).toBeVisible();
  await expect(page.getByRole('button', { name: /series/i })).toHaveCount(0);

  // Removed Series routes return 404 on API and NotFound on page navigation.
  const seriesApiResp = await request.get('/api/series');
  expect(seriesApiResp.status()).toBe(404);
  await page.goto('/series/series_1');
  await expect(page.locator('main')).toContainText(/not found|could not find|doesn’t exist/i);
  await page.goto('/projects');
  await expect(page.getByRole('heading', { name: 'Courses and projects.' })).toBeVisible();

  // Keyboard-operable Course creation with syllabus AI policy and announced result.
  const createCourseToggle = page.getByRole('button', { name: 'Create a course', exact: true });
  await createCourseToggle.focus();
  await createCourseToggle.press('Enter');
  await page.getByLabel('Term', { exact: true }).fill('Spring 2027');
  await page.getByLabel('Course title', { exact: true }).fill('Ethics Seminar');
  await expect(page.getByLabel('Required citation style', { exact: true })).toHaveValue(
    'chicago_18',
  );
  await expect(page.locator('#new-course-panel')).toContainText(
    /more citation styles are planned/i,
  );
  await page
    .getByLabel('Syllabus AI statement (optional)', { exact: false })
    .fill('No generative drafting.\nKeep timestamped work records.');
  await page.getByRole('button', { name: 'Create course', exact: true }).click();
  await expect(page.getByRole('status').first()).toContainText(
    'Created course “Ethics Seminar” (Spring 2027).',
  );

  // Open the Course, verify citation style, syllabus AI statement, and grouped activity rules,
  // then add reading list entries and verify 200% zoom reflow.
  await page.getByRole('link', { name: 'Ethics Seminar', exact: true }).click();
  await expect(page.getByRole('heading', { name: 'Ethics Seminar', level: 1 })).toBeVisible();
  await expect(page.getByLabel('Syllabus AI statement', { exact: true })).toHaveValue(
    'No generative drafting.\nKeep timestamped work records.',
  );
  await expect(page.getByLabel('Required citation style', { exact: true })).toHaveValue(
    'chicago_18',
  );
  const courseActivityGroup = page.getByRole('group', { name: 'Chat-activity rules' });
  await expect(
    courseActivityGroup.getByText('Instruction the assistant follows', { exact: true }),
  ).toHaveCount(4);
  const courseOutliningGroup = courseActivityGroup.getByRole('group', { name: 'Outlining' });
  await expect(
    courseOutliningGroup.getByRole('radio', { name: 'Not allowed', exact: true }),
  ).toBeChecked();
  const courseBrainstormingGroup = courseActivityGroup.getByRole('group', {
    name: 'Brainstorming and Q&A',
  });
  await expect(
    courseBrainstormingGroup.getByRole('radio', { name: 'Allowed', exact: true }),
  ).toBeChecked();

  // Verify 200% zoom reflow on the Course detail page with activity rules and citation style.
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

  await page.getByLabel('Title', { exact: true }).fill('Moral Foundations');
  await page.getByLabel('Author', { exact: false }).fill('A. Scholar');
  await page.getByLabel('Edition', { exact: false }).fill('2nd ed.');
  await page.getByLabel('ISBN', { exact: false }).fill('978-0-00-000500-1');
  await page.getByLabel('Expectation', { exact: true }).selectOption('required');
  await page.getByRole('button', { name: 'Add to reading list', exact: true }).click();
  await expect(page.getByRole('status').first()).toContainText(
    'Added “Moral Foundations” to the reading list.',
  );
  await expect(page.locator('.reading-list')).toContainText('978-0-00-000500-1');

  // Create a Project inside this Course.
  await page.getByLabel('Project title', { exact: true }).fill('Midterm Essay');
  await page.getByRole('button', { name: 'Create project', exact: true }).click();
  await expect(page.getByRole('status').first()).toContainText(
    'Created project “Midterm Essay” in this course.',
  );

  // Verify axe accessibility on Course detail page across all three themes.
  for (const theme of ['paper', 'dark', 'high-contrast'] as const) {
    await page.getByLabel('Appearance').selectOption(theme);
    const axe = await new AxeBuilder({ page })
      .withTags(['wcag2a', 'wcag2aa', 'wcag21aa'])
      .analyze();
    expect(
      axe.violations.map((v) => `${v.id}: ${v.description}`),
      `course-${theme}`,
    ).toEqual([]);
  }

  // Return to index, create a standalone Project using the keyboard-operable work-record prompt,
  // inline-rename it, and check archive/restore.
  await page.getByRole('link', { name: 'Courses & projects', exact: true }).click();
  await page.getByRole('button', { name: 'Create a project', exact: true }).click();
  const workRecordCheckbox = page.getByRole('checkbox', {
    name: 'Keep a work record for this project?',
    exact: true,
  });
  await expect(workRecordCheckbox).not.toBeChecked();
  const describedBy = await workRecordCheckbox.getAttribute('aria-describedby');
  expect(describedBy).toBeTruthy();
  await expect(page.locator(`#${describedBy}`)).toContainText(
    /dated record of your reading, notes, and AI assistance/i,
  );

  // Keyboard focus & Space toggle work with visible focus ring and announced live status.
  await page.getByLabel('Project title', { exact: true }).fill('Weekly Study');
  await page.getByLabel('Course (optional)', { exact: true }).focus();
  await page.keyboard.press('Tab');
  await expect(workRecordCheckbox).toBeFocused();
  const focusOutline = await workRecordCheckbox.evaluate((el) => {
    const cs = window.getComputedStyle(el);
    return { style: cs.outlineStyle, width: cs.outlineWidth };
  });
  expect(focusOutline.style).not.toBe('none');
  expect(focusOutline.width).not.toBe('0px');
  await page.keyboard.press('Space');
  await expect(workRecordCheckbox).toBeChecked();
  await expect(page.locator('.project-work-record-prompt [aria-live="polite"]')).toContainText(
    'Work record will be kept for this project.',
  );

  // Verify 200% zoom reflow while the create-project panel and work-record prompt are open.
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

  await page.getByRole('button', { name: 'Create project', exact: true }).click();
  await expect(page.getByRole('status').first()).toContainText(
    'Created project “Weekly Study” (work record on).',
  );

  await page.getByRole('button', { name: 'Rename Weekly Study', exact: true }).click();
  await page.getByLabel('New title for Weekly Study', { exact: true }).fill('Sunday Study');
  await page.getByRole('button', { name: 'Save name', exact: true }).click();
  await expect(page.getByRole('status').first()).toContainText(
    'Renamed project to “Sunday Study”.',
  );

  // Record research use referencing the Project identity.
  await page.goto(`/read/${state.hit.id}`);
  const projectSelect = page.locator('#research-record').getByLabel('Project', { exact: false });
  await expect(projectSelect).toContainText('Midterm Essay — Course: Ethics Seminar (Spring 2027)');
  const optionValue = await projectSelect
    .locator('option', { hasText: 'Midterm Essay' })
    .getAttribute('value');
  expect(optionValue).toMatch(/^project_/);
  await projectSelect.selectOption(optionValue!);
  await page
    .getByLabel('How did you engage with this source?', { exact: true })
    .selectOption('used');
  await page
    .getByLabel('Your note', { exact: false })
    .fill('Linked to project identity in browser test.');
  await page.getByRole('button', { name: 'Save research note', exact: true }).click();
  await expect(page.getByText('Your research note was saved.', { exact: true })).toBeVisible();

  // Verify History displays the linked Project and Course, and survives Project rename.
  await page.getByRole('link', { name: 'History', exact: true }).click();
  await expect(page.locator('main')).toContainText('Midterm Essay');
  await expect(page.locator('main')).toContainText('Ethics Seminar (Spring 2027)');
  await page.getByRole('link', { name: 'Midterm Essay', exact: true }).first().click();
  await expect(page.getByRole('heading', { name: 'Midterm Essay', level: 1 })).toBeVisible();
  await expect(page.locator('main')).toContainText('No generative drafting.');

  // Verify Course-inherited citation style and activity rules, narrow a rule at Project level,
  // record and revoke an author override on Outlining, and verify 200% zoom + axe across themes.
  const projectCitationGroup = page.getByRole('group', { name: 'Citation style' });
  await expect(projectCitationGroup).toContainText('Chicago 18 notes-bibliography');
  await expect(projectCitationGroup).toContainText('Set by: Course');
  const projectActivityGroup = page.getByRole('group', { name: 'Chat-activity rules' });
  await expect(
    projectActivityGroup.getByText('Instruction the assistant follows', { exact: true }),
  ).toHaveCount(4);
  const projectFeedbackGroup = projectActivityGroup.getByRole('group', {
    name: 'Feedback on your draft',
  });
  await expect(projectFeedbackGroup).toContainText('Set by: Course');
  await projectFeedbackGroup
    .getByRole('radio', { name: 'Not allowed in this project', exact: true })
    .check();

  // Rename Project and save narrowed activity rule on its detail page; verify focus stays on save button.
  await page.getByLabel('Project title', { exact: true }).fill('Final Ethics Essay');
  const saveProjectButton = page.getByRole('button', { name: 'Save project details', exact: true });
  await saveProjectButton.focus();
  await saveProjectButton.click();
  await expect(page.getByRole('status').first()).toContainText(
    'Saved project “Final Ethics Essay”.',
  );
  await expect(saveProjectButton).toBeFocused();
  await expect(projectFeedbackGroup).toContainText('Effective: Not allowed');
  await expect(projectFeedbackGroup).toContainText('Set by: Project');

  // Record an author override on Course-disallowed Outlining and verify Set by: Author override.
  await page.getByLabel('Policy rule to override', { exact: true }).selectOption('outlining');
  await page
    .getByLabel('Author override reason', { exact: true })
    .fill('Instructor approved outline feedback for final paper.');
  await page.getByRole('button', { name: 'Record author override', exact: true }).click();
  await expect(page.getByRole('status').first()).toContainText(
    'Recorded author override for Project AI policy rule “outlining”.',
  );
  const projectOutliningGroup = projectActivityGroup.getByRole('group', { name: 'Outlining' });
  await expect(projectOutliningGroup).toContainText('Effective: Allowed');
  await expect(projectOutliningGroup).toContainText('Set by: Author override');

  // Verify Project detail 200% zoom reflow and axe accessibility across all three themes.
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
    const axeProj = await new AxeBuilder({ page })
      .withTags(['wcag2a', 'wcag2aa', 'wcag21aa'])
      .analyze();
    expect(
      axeProj.violations.map((v) => `${v.id}: ${v.description}`),
      `project-${theme}`,
    ).toEqual([]);
  }
  await page.getByLabel('Appearance').selectOption('dark');

  await page.getByRole('link', { name: 'History', exact: true }).click();
  await expect(page.locator('main')).toContainText('Final Ethics Essay');

  // Archive and restore the standalone Project from the index page.
  await page.getByRole('link', { name: 'Courses & projects', exact: true }).click();
  await page.getByRole('button', { name: 'Archive Sunday Study', exact: true }).click();
  await expect(page.getByRole('status').first()).toContainText('Archived project “Sunday Study”.');
  await expect(page.getByRole('link', { name: 'Sunday Study', exact: true })).toHaveCount(0);
  await page.getByRole('link', { name: 'Show archived items', exact: true }).click();
  await expect(page.getByRole('link', { name: 'Sunday Study', exact: true })).toBeVisible();
  const restoreButton = page.getByRole('button', { name: 'Restore Sunday Study', exact: true });
  await restoreButton.click();
  await expect(page.getByRole('status').first()).toContainText('Restored project “Sunday Study”.');
  await expect(
    page.getByRole('button', { name: 'Archive Sunday Study', exact: true }),
  ).toBeFocused();

  // Print hides interactive create/action controls while keeping project cards visible.
  await page.emulateMedia({ media: 'print' });
  await expect(page.getByRole('button', { name: 'Create a course', exact: true })).toBeHidden();
  await expect(page.locator('.project-card').first()).toBeVisible();
  await page.emulateMedia({ media: 'screen' });

  // Reflow check at narrow viewport + 200% text size, plus dark-mode axe check on /projects.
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
  const axeFinal = await new AxeBuilder({ page })
    .withTags(['wcag2a', 'wcag2aa', 'wcag21aa'])
    .analyze();
  expect(
    axeFinal.violations.map((v) => `${v.id}: ${v.description}`),
    'projects-dark',
  ).toEqual([]);
});
