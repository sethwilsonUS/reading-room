import { expect, test } from '@playwright/test';
import AxeBuilder from '@axe-core/playwright';

const LOCAL_ONLY_QUOTE = 'Lantern harbor beacons shine across the quiet channel.';

test('In-app proofreading pass: withholding round-trip, one-at-a-time keyboard/Select/Read-aloud review, resume, ambiguous reconciliation + confirmation, Chicago 18 notes, policy refusal, zoom reflow, and Axe across all themes', async ({
  page,
}, testInfo) => {
  const suffix = testInfo.repeatEachIndex > 0 ? ` ${testInfo.repeatEachIndex + 1}` : '';
  const courseTitle = `Proofread Seminar${suffix}`;
  const projectTitle = `Proofread Essay${suffix}`;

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

  // Inject deterministic local-only SpeechSynthesis voice so Read aloud can be exercised in headless Chromium
  await page.addInitScript(() => {
    const spokenTexts: string[] = [];
    const localVoice = {
      name: 'Samantha Local Test',
      voiceURI: 'com.apple.voice.samantha.test',
      lang: 'en-US',
      localService: true,
      default: true,
    };
    class FakeSpeechSynthesisUtterance {
      text: string;
      voice: unknown = null;
      rate = 1;
      onend: (() => void) | null = null;
      onerror: ((ev: { error: string }) => void) | null = null;
      constructor(text = '') {
        this.text = text;
      }
    }
    const fakeSynth = {
      paused: false,
      speaking: false,
      pending: false,
      getVoices: () => [localVoice],
      speak: (utt: { text?: string }) => {
        spokenTexts.push(String(utt?.text ?? ''));
        fakeSynth.speaking = true;
      },
      cancel: () => {
        fakeSynth.speaking = false;
      },
      resume: () => {
        fakeSynth.paused = false;
      },
      pause: () => {
        fakeSynth.paused = true;
      },
      addEventListener: () => {},
      removeEventListener: () => {},
    };
    Object.defineProperty(window, 'SpeechSynthesisUtterance', {
      configurable: true,
      value: FakeSpeechSynthesisUtterance,
    });
    Object.defineProperty(window, 'speechSynthesis', {
      configurable: true,
      value: fakeSynth,
    });
    Object.defineProperty(window, '__testSpokenTexts', {
      configurable: true,
      value: spokenTexts,
    });
  });

  try {
    // 1. Create a Chicago 18 course & project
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

    // Configure synthetic fake provider + accepted budget + scripted response (incl. illegal quote edit to be filtered)
    await page.evaluate(async () => {
      const res = await fetch('/__testing/studio-proofread-setup', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          clear_prompts: true,
          clear_queue: true,
          enable_assistant: true,
          set_book_permission_title: 'Harbor Lanterns',
          set_book_permission_value: 'local-only',
          model: 'gpt-6.2-astra',
          structured_data: {
            edits: [
              {
                category: 'spelling',
                before: 'teh archive',
                after: 'the archive',
                anchor: '',
                context: '',
                note: 'Correct transposed letters in "the".',
              },
              {
                category: 'spelling',
                before: 'We recieve this record',
                after: 'We receive this record',
                anchor: 'Body, paragraph 2',
                context:
                  'Vale writes "[Quotation 1, kept on this computer]" before we recieve this record.',
                note: 'Correct spelling of "receive".',
              },
              {
                category: 'punctuation',
                before: '[Quotation 1, kept on this computer]',
                after: 'Altered withheld quotation',
                anchor: 'Body, paragraph 2',
                context: 'Illegal quotation rewrite',
                note: 'Must be dropped deterministically.',
              },
            ],
            substantive_notes: [],
            citation_style_notes: [
              {
                rule_id: 'cmos18_shortened_notes_not_ibid',
                anchor: 'Footnote 2',
                comment:
                  'Chicago 18 recommends a shortened note rather than ibid. beside "[Quotation 1, kept on this computer]".',
              },
            ],
          },
        }),
      });
      if (!res.ok) throw new Error(`Setup failed: ${res.status}`);
    });

    // 2. Open Check & Proofread Studio
    await page.getByRole('link', { name: 'Open Check & Proofread Studio', exact: true }).click();
    await expect(
      page.getByRole('heading', { name: 'Check & Proofread Studio', level: 1 }),
    ).toBeVisible();

    // 3. Upload a draft containing a Local-only Bookshare quotation + typos + Chicago 18 ibid.
    const initialDraftText =
      'Paragraph one mentions teh archive clearly.\n\n' +
      `Vale writes "${LOCAL_ONLY_QUOTE}" before We recieve this record.[^1]\n\n` +
      'Paragraph three mentions teh archive again.[^2]\n\n' +
      '[^1]: Jordan Vale, Harbor Lanterns (North Press, 2024), 100.\n' +
      '[^2]: Ibid., 101.\n';

    await page.getByLabel(/Choose a draft file/i).setInputFiles({
      name: 'seminar-draft-v1.md',
      mimeType: 'text/markdown',
      buffer: Buffer.from(initialDraftText, 'utf-8'),
    });
    await expect(
      page.getByRole('heading', { name: 'Selected draft: seminar-draft-v1.md' }),
    ).toBeVisible();

    // Careful is default; Chicago 18 style profile and verified rule links are displayed
    await expect(page.getByLabel(/Model level for this pass/i)).toHaveValue('careful');
    await expect(page.locator('.studio-style-profile-box')).toContainText(
      'Chicago 18 notes-bibliography',
    );

    // 4. Launch in-app proofreading pass
    await page.getByRole('button', { name: 'Proofread with AI', exact: true }).click();
    await expect(
      page.getByRole('heading', { name: /Review proofreading proposals — Pass/i }),
    ).toBeVisible();

    // Verify captured prompt sent placeholder and ZERO restricted Local-only wording
    const promptAudit = await page.evaluate(async () => {
      const res = await fetch('/__testing/studio-proofread-prompts');
      return (await res.json()) as {
        prompts: { model: string; system_prompt: string; messages: string[] }[];
      };
    });
    expect(promptAudit.prompts).toHaveLength(1);
    expect(promptAudit.prompts[0].model).toBe('gpt-6.2-astra');
    const combinedPrompt =
      promptAudit.prompts[0].system_prompt + '\n' + promptAudit.prompts[0].messages.join('\n');
    expect(combinedPrompt).toContain('[Quotation 1, kept on this computer]');
    expect(combinedPrompt).not.toContain('Lantern harbor beacons shine across the quiet channel');

    // Verify 3 review items (2 valid edits + 1 Chicago 18 note; illegal quotation edit was dropped!)
    await expect(page.locator('.studio-review-progress-text')).toContainText(
      'Item 1 of 3 · 0 of 3 decided (3 remaining)',
    );
    await expect(page.locator('.studio-review-card')).toContainText('teh archive');
    await expect(page.locator('.studio-review-card')).toContainText('the archive');

    // 5. Test Select text (for Speak Selection Option+Esc) & Read aloud (local voice)
    await page.getByRole('button', { name: 'Select text', exact: true }).click();
    await expect(page.getByRole('status').first()).toContainText('Option+Escape');
    const selectedStr = await page.evaluate(() => window.getSelection()?.toString() ?? '');
    expect(selectedStr).toContain('teh archive');

    await page.getByRole('button', { name: 'Read aloud', exact: true }).click();
    await expect(page.getByRole('button', { name: 'Stop reading', exact: true })).toBeVisible();
    const spoken = await page.evaluate(
      () => (window as unknown as { __testSpokenTexts: string[] }).__testSpokenTexts,
    );
    expect(spoken.length).toBeGreaterThanOrEqual(1);
    expect(spoken[0]).toContain('Before: teh archive.');
    await page.getByRole('button', { name: 'Stop reading', exact: true }).click();

    // 6. Decide item 1 via keyboard ('a' for Accept) -> advances to item 2 with restored Local-only quote in context
    await page.locator('#studio-review-current-heading').focus();
    await page.keyboard.press('a');
    await expect(page.locator('.studio-review-progress-text')).toContainText(
      'Item 2 of 3 · 1 of 3 decided (2 remaining)',
    );
    await expect(page.getByRole('status').first()).toContainText('Marked item 1 of 3 as Accept');
    await expect(page.locator('.studio-review-card')).toContainText(LOCAL_ONLY_QUOTE);
    await expect(page.locator('.studio-review-card')).not.toContainText(
      '[Quotation 1, kept on this computer]',
    );

    // 7. Reload page -> verify Resume review banner AND persisted pass notices survive reload!
    await page.reload();
    await expect(page.locator('.studio-resume-banner')).toBeVisible();
    await expect(page.locator('.studio-pass-warnings')).toContainText(
      /attempted to edit inside a quotation/i,
    );
    await page
      .locator('.studio-resume-banner')
      .getByRole('button', { name: /Resume review \(2 remaining\)/i })
      .click();
    await expect(page.locator('.studio-review-warnings')).toContainText(
      /attempted to edit inside a quotation/i,
    );
    await expect(page.locator('.studio-review-progress-text')).toContainText(
      'Item 2 of 3 · 1 of 3 decided (2 remaining)',
    );

    // 8. Decide item 2 via keyboard ('w' for I'll rewrite it) -> advances to item 3 (Chicago 18 note)
    await page.locator('#studio-review-current-heading').focus();
    await page.keyboard.press('w');
    await expect(page.locator('.studio-review-progress-text')).toContainText(
      'Item 3 of 3 · 2 of 3 decided (1 remaining)',
    );
    await expect(page.locator('.studio-review-card')).toContainText(
      'Reviewable note only — never a silent rewrite',
    );
    await expect(page.locator('.studio-review-card')).toContainText(LOCAL_ONLY_QUOTE);
    const chicagoLink = page
      .locator('.studio-review-card')
      .getByRole('link', { name: /Use shortened notes instead of ibid\./i });
    await expect(chicagoLink).toHaveAttribute(
      'href',
      'https://www.chicagomanualofstyle.org/tools_citationguide.html',
    );

    // 9. Run Zoom reflow (200% & 300% at 320px) & Axe across Paper, Dark, High-contrast WHILE review card is open!
    await page.setViewportSize({ width: 320, height: 800 });
    for (const zoomPct of ['200%', '300%'] as const) {
      await page.evaluate((pct) => {
        document.documentElement.style.fontSize = pct;
      }, zoomPct);
      const fitsWidth = await page.evaluate(
        () => document.documentElement.scrollWidth <= window.innerWidth,
      );
      expect(fitsWidth, `review reflow at ${zoomPct}`).toBe(true);
    }
    await page.setViewportSize({ width: 1280, height: 900 });
    await page.evaluate(() => {
      document.documentElement.style.fontSize = '';
    });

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
        `studio-proofread-${theme}`,
      ).toEqual([]);
    }
    await page.getByLabel('Appearance').selectOption('paper');

    // Mark item 3 reviewed via keyboard ('m')
    await page.locator('#studio-review-current-heading').focus();
    await page.keyboard.press('m');
    await expect(page.getByRole('status').first()).toContainText('All 3 items reviewed');

    // 10. Upload revised final export (edit_001 ambiguous, edit_002 adopted), reconcile, and confirm!
    const finalDraftText =
      'Paragraph one mentions the archive clearly.\n\n' +
      `Vale writes "${LOCAL_ONLY_QUOTE}" before We receive this record.[^1]\n\n` +
      'Paragraph three mentions teh archive again.[^2]\n\n' +
      '[^1]: Jordan Vale, Harbor Lanterns (North Press, 2024), 100.\n' +
      '[^2]: Vale, Harbor Lanterns, 101.\n';

    await page.getByLabel(/Choose a draft file/i).setInputFiles({
      name: 'seminar-draft-final.md',
      mimeType: 'text/markdown',
      buffer: Buffer.from(finalDraftText, 'utf-8'),
    });
    await page.getByRole('button', { name: 'Reconcile final draft', exact: true }).click();
    await expect(page.locator('.studio-passes-list')).toContainText('Needs confirmation');
    await expect(page.locator('.studio-passes-list')).toContainText('1 ambiguous');
    await expect(page.locator('.studio-passes-list')).toContainText(
      'Provisional until author confirms',
    );

    const confirmForm = page.locator('.studio-confirm-form').first();
    await confirmForm.getByLabel(/Final decision for edit_001/i).selectOption('adopted');
    await confirmForm
      .getByRole('button', { name: 'Confirm editorial decisions', exact: true })
      .click();
    await expect(page.locator('.studio-passes-list')).toContainText('Author confirmed');

    // 11. Enforce forbid_proofreading policy in code and verify refusal announcement + zero provider calls
    await page.evaluate(async (pid) => {
      const res = await fetch('/__testing/studio-proofread-setup', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          clear_prompts: true,
          enable_assistant: false,
          set_policy_project_id: pid,
          policy_restrictions: { forbid_proofreading: true },
        }),
      });
      if (!res.ok) throw new Error(`Policy setup failed: ${res.status}`);
    }, projectId);

    await page.reload();
    await expect(page.locator('.studio-policy-notice')).toContainText('forbid_proofreading');
    await page.getByLabel(/Choose a draft file/i).setInputFiles({
      name: 'policy-blocked.md',
      mimeType: 'text/markdown',
      buffer: Buffer.from('Short draft blocked by policy.\n', 'utf-8'),
    });
    await page.getByRole('button', { name: 'Proofread with AI', exact: true }).click();
    await expect(page.getByRole('alert').first()).toContainText('forbid_proofreading');

    const blockedPrompts = await page.evaluate(async () => {
      const res = await fetch('/__testing/studio-proofread-prompts');
      return (await res.json()) as { prompts: unknown[] };
    });
    expect(blockedPrompts.prompts).toHaveLength(0);

    // Zero external network requests occurred
    expect(externalRequests).toEqual([]);
  } finally {
    // Reset disposable assistant state and book permission cleanly for subsequent browser specs
    await page
      .evaluate(async () => {
        await fetch('/__testing/studio-proofread-setup', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            enable_assistant: false,
            set_book_permission_title: 'Harbor Lanterns',
            set_book_permission_value: 'external-allowed',
          }),
        });
        await fetch('/__testing/assistant', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ mode: 'ok', reset: true }),
        });
      })
      .catch(() => {});
  }
});
