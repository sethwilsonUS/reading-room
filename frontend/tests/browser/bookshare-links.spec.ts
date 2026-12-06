import { expect, test } from '@playwright/test';
import AxeBuilder from '@axe-core/playwright';

interface BookshareTestingState {
  work_id: string;
  hit: { id: string; unit_id?: string };
  bookshare_epub: {
    work_id: string;
    hit: { id: string; unit_id: string };
    page_anchor_id: string;
  };
  bookshare_docx: {
    work_id: string;
    hit: { id: string; unit_id: string };
  };
}

test('Bookshare EPUB and DOCX render accessible Open in Bookshare Reader links across views and themes while local books omit them', async ({
  page,
  request,
}) => {
  const state = (await (await request.get('/__testing/state')).json()) as BookshareTestingState;
  const epubBookUrl = 'https://read.bookshare.org/?bookshareId=5551234';
  const epubDeepUrl =
    'https://read.bookshare.org/?bookshareId=5551234&href=xhtml%2Fchapter004.xhtml%23ch4';
  const epubPageUrl =
    'https://read.bookshare.org/?bookshareId=5551234&href=xhtml%2Fchapter004.xhtml%23p100';
  const docxBookUrl = 'https://read.bookshare.org/?bookshareId=5559876';

  // Bookshare EPUB book view + theme contrast check + print hiding
  await page.goto(`/books/${state.bookshare_epub.work_id}`);
  const bookLink = page.getByRole('link', { name: /Open in Bookshare Reader — Harbor Lanterns/i });
  await expect(bookLink).toBeVisible();
  await expect(bookLink).toHaveAttribute('href', epubBookUrl);
  await expect(bookLink).toHaveAttribute('target', '_blank');
  await expect(bookLink).toHaveAttribute('rel', 'noopener noreferrer');
  await bookLink.focus();
  await expect(bookLink).toBeFocused();

  for (const theme of ['paper', 'dark', 'high-contrast']) {
    await page.getByLabel('Appearance').selectOption(theme);
    const axe = await new AxeBuilder({ page })
      .withTags(['wcag2a', 'wcag2aa', 'wcag21aa'])
      .analyze();
    expect(axe.violations.map((v) => `${v.id}: ${v.description}`)).toEqual([]);
  }
  await page.getByLabel('Appearance').selectOption('system');

  // Bookshare EPUB reading-unit view (heading anchor and printed-page marker anchor)
  await page.goto(`/units/${state.bookshare_epub.hit.unit_id}`);
  const unitLink = page.getByRole('link', { name: /Open in Bookshare Reader — Chapter Four/i });
  await expect(unitLink).toBeVisible();
  await expect(unitLink).toHaveAttribute('href', epubDeepUrl);
  await expect(unitLink).toHaveAttribute('target', '_blank');
  await expect(unitLink).toHaveAttribute('rel', 'noopener noreferrer');

  await page.goto(
    `/units/${state.bookshare_epub.hit.unit_id}?anchor=${encodeURIComponent(state.bookshare_epub.page_anchor_id)}`,
  );
  await expect(
    page.getByRole('link', { name: /Open in Bookshare Reader — Chapter Four/i }),
  ).toHaveAttribute('href', epubPageUrl);

  // Bookshare EPUB passage view + print check
  await page.goto(`/read/${state.bookshare_epub.hit.id}`);
  const passageLink = page.getByRole('link', { name: /Open in Bookshare Reader/i });
  await expect(passageLink).toBeVisible();
  await expect(passageLink).toHaveAttribute('href', epubDeepUrl);
  await expect(passageLink).toHaveAttribute('target', '_blank');
  await expect(passageLink).toHaveAttribute('rel', 'noopener noreferrer');

  await page.emulateMedia({ media: 'print' });
  await expect(passageLink).toBeHidden();
  await page.emulateMedia({ media: 'screen' });
  await expect(passageLink).toBeVisible();

  // Search view: Bookshare EPUB hit includes deep link, Bookshare DOCX falls back to book level
  await page.goto('/search');
  await page.getByRole('searchbox', { name: 'What are you researching?' }).fill('lantern');
  await page.getByRole('button', { name: 'Search the library' }).click();
  const searchEpubLink = page.getByRole('link', {
    name: /Open in Bookshare Reader — Harbor Lanterns/i,
  });
  await expect(searchEpubLink).toBeVisible();
  await expect(searchEpubLink).toHaveAttribute('href', epubDeepUrl);
  await expect(searchEpubLink).toHaveAttribute('target', '_blank');
  await expect(searchEpubLink).toHaveAttribute('rel', 'noopener noreferrer');

  await page.getByRole('searchbox', { name: 'What are you researching?' }).fill('cedar bridge');
  await page.getByRole('button', { name: 'Search the library' }).click();
  const searchDocxLink = page.getByRole('link', {
    name: /Open in Bookshare Reader — Cedar Bridge/i,
  });
  await expect(searchDocxLink).toBeVisible();
  await expect(searchDocxLink).toHaveAttribute('href', docxBookUrl);

  // Non-Bookshare local book omits Open in Bookshare Reader across all 4 views
  await page.goto(`/books/${state.work_id}`);
  await expect(page.getByRole('link', { name: /Open in Bookshare Reader/i })).toHaveCount(0);
  await page.goto(`/read/${state.hit.id}`);
  await expect(page.getByRole('link', { name: /Open in Bookshare Reader/i })).toHaveCount(0);
  if (state.hit.unit_id) {
    await page.goto(`/units/${state.hit.unit_id}`);
    await expect(page.getByRole('link', { name: /Open in Bookshare Reader/i })).toHaveCount(0);
  }
});
