import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  parseFinishSubmitCheckResponse,
  parseFinishSubmitMutationResponse,
  parseFinishSubmitSealResponse,
  parseFinishSubmitStampResponse,
  parseFinishSubmitState,
  type FinishSubmitState,
} from '../finishSubmitApi';
import { FinishSubmitWorkspace } from './FinishSubmitPage';

const SAMPLE_STAMP =
  'RRFP1 rec=0123456789abcdef seq=5 sha256=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa utc=2026-12-06T03:00:00Z';

function makeFinishState(overrides: Partial<FinishSubmitState> = {}): FinishSubmitState {
  const base: FinishSubmitState = {
    project: {
      id: 'project_finish_1',
      title: 'Archival Methods Essay',
      archived: false,
      work_record_enabled: true,
    },
    work_record_enabled: true,
    work_record_valid: true,
    work_record_status: 'verified',
    work_record_entry_count: 5,
    work_record_head_seq: 5,
    work_record_verification_unavailable: false,
    work_record_error: '',
    state_unavailable: false,
    state_error: '',
    archived: false,
    steps: [
      {
        id: 'ready_check',
        number: 1,
        title: 'Ready-to-submit check',
        optional: false,
        status: 'needs_attention',
        status_label: 'needs attention',
        status_reason: 'Run the ready-to-submit check on your exported draft.',
        skipped: false,
      },
      {
        id: 'disclosure',
        number: 2,
        title: 'AI disclosure',
        optional: false,
        status: 'done',
        status_label: 'done',
        status_reason: 'Final AI disclosure wording is saved.',
        skipped: false,
      },
      {
        id: 'stamp',
        number: 3,
        title: "Protect your record's timing (optional)",
        optional: true,
        status: 'done',
        status_label: 'done',
        status_reason:
          'Record stamp created and ready to paste into your disclosure or email to yourself.',
        skipped: false,
      },
      {
        id: 'seal',
        number: 4,
        title: "Seal the file you're turning in",
        optional: false,
        status: 'needs_attention',
        status_label: 'needs attention',
        status_reason:
          'AI disclosure wording was updated after the last seal. Export the updated file and seal it again.',
        skipped: false,
      },
      {
        id: 'packet',
        number: 5,
        title: 'Save the Record packet',
        optional: false,
        status: 'skipped',
        status_label: 'skipped',
        status_reason: 'Skipped for now. You can save your Record packet anytime.',
        skipped: true,
      },
    ],
    completed_count: 2,
    skipped_count: 1,
    total_steps: 5,
    resume_step: 'ready_check',
    last_active_step: 'disclosure',
    order_guidance: {
      sequence: ['stamp', 'paste', 'export', 'seal'],
      summary:
        'Order when protecting timing: (1) create your Record stamp in Step 3, (2) paste the Work record reference line at the end of your AI disclosure in Google Docs, (3) export your final .docx or .pdf, and (4) seal that exact exported file in Step 4.',
      seal_notice: 'Upload this exact file. If you change it, seal it again.',
      stamp_explanation:
        'This protects you if the timing of your work is ever questioned, and instructors need do nothing unless they choose to check it later.',
    },
    ready_check: {
      quotations: {
        checked: true,
        draft_filename: 'essay.docx',
        quotation_count: 3,
        quotation_open_discrepancies: 0,
        footnote_count: 2,
        footnote_open_mismatches: 0,
      },
      proofreading: {
        pass_count: 1,
        accepted: 2,
        rewritten: 1,
        rejected: 1,
        undecided: 0,
        studio_notes_unreviewed: 0,
        incomplete_passes: 0,
      },
      work_notes: {
        confirmed_count: 2,
        pending_count: 0,
        dismissed_count: 0,
        pending: [],
      },
      project_chats: {
        chat_count: 2,
        total_turns: 4,
        user_turn_count: 2,
        assistant_turn_count: 2,
        branch_count: 0,
        interrupted_or_failed_count: 0,
        policy_decline_count: 1,
        unrecorded_chat_count: 0,
        unrecorded_chats_unavailable: false,
        linked_conversation_count: 0,
        external_chat_attachment_count: 0,
        providers_models_levels: [
          {
            provider: 'openai',
            provider_label: 'OpenAI',
            model: 'gpt-5.2',
            level: 'everyday',
            level_label: 'Everyday',
            display: 'OpenAI gpt-5.2 (Everyday)',
          },
        ],
      },
      latest_download: { candidate: null },
    },
    disclosure: {
      template: {
        text: 'My recorded work for this project includes 2 confirmed work notes. Recorded AI assistance covered in-app assistant chats. Record limits: reflects only this project work record.',
        template_sha256: 'b'.repeat(64),
        limits_statement: 'Record limits: reflects only this project work record.',
        facts: {
          activities_used: ['in-app assistant chats'],
          assistant_chat_count: 2,
          assistant_chat_turn_count: 4,
          proofreading: { accepted: 2, rewritten: 1, rejected: 1, undecided: 0 },
        },
      },
      final_text:
        'I wrote this essay myself and used recorded AI brainstorming. Record limits: reflects only this project work record.',
      draft_text:
        'I wrote this essay myself and used recorded AI brainstorming. Record limits: reflects only this project work record.',
      saved: true,
      saved_at: '2026-12-06T02:55:00Z',
      saved_entry_id: 'wre_disc_1',
      saved_seq: 4,
      customized: true,
      template_changed_since_save: false,
      include_assistive_technology_disclosure: false,
    },
    stamp: {
      explanation:
        'This protects you if the timing of your work is ever questioned, and instructors need do nothing unless they choose to check it later.',
      reference_prefix: 'Work record reference: ',
      can_stamp: true,
      latest_pre_seal: {
        entry_id: 'wre_stamp_1',
        seq: 5,
        timestamp: '2026-12-06T03:00:00Z',
        captured_at: '2026-12-06T03:00:00Z',
        fingerprinted_seq: 4,
        fingerprinted_hash: 'a'.repeat(64),
        record_tag: '0123456789abcdef',
        fingerprint: SAMPLE_STAMP,
        copy_line: `Work record reference: ${SAMPLE_STAMP}`,
        mailto_href: `mailto:?subject=Record%20stamp&body=Work%20record%20reference%3A%20${encodeURIComponent(SAMPLE_STAMP)}`,
        spoken_summary: 'Sequence 4, December 6, 2026 at 03:00:00 UTC',
        note: '',
        copied_at: null,
        emailed_at: null,
        newer_work_since_stamp: false,
      },
      pre_seal_count: 1,
      post_seal_count: 0,
    },
    seal: {
      upload_exact_notice: 'Upload this exact file. If you change it, seal it again.',
      can_seal: true,
      latest_submission: {
        submission_id: 'sub_000000000000000000000001',
        has_submitted_file: true,
        raw_filename: 'essay_v1.docx',
        timestamp: '2026-12-06T02:50:00Z',
        file_sha256: 'c'.repeat(64),
      },
      submission_count: 1,
      reseal_recommended: true,
      reseal_reasons: ['AI disclosure wording was updated after the last seal.'],
    },
    packet: {
      last_exported_at: null,
      last_export_scope: 'all',
      last_export_submission_id: null,
      last_export_head_seq: null,
      outdated: false,
      export_scopes: ['instructor-share'],
      verifier_download_url: '/projects/project_finish_1/finish/verifier',
      packet_download_url: '/projects/project_finish_1/work-record/export-bundle',
    },
    upload_limits: {
      docx_bytes: 20 * 1024 * 1024,
      text_bytes: 5 * 1024 * 1024,
      submission_bytes: 50 * 1024 * 1024,
    },
    message: '',
    error: '',
  };
  return { ...base, ...overrides };
}

function renderWorkspace(state: FinishSubmitState = makeFinishState()) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={['/projects/project_finish_1/finish']}>
        <FinishSubmitWorkspace
          initialState={state}
          pageAddress="/projects/project_finish_1/finish"
          pageTitle="Finish and submit — Archival Methods Essay"
        />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe('finishSubmitApi runtime boundary validators', () => {
  it('parses valid FinishSubmitState and rejects malformed or wrong-typed payloads', () => {
    const valid = makeFinishState();
    const parsed = parseFinishSubmitState(valid, 200);
    expect(parsed.steps).toHaveLength(5);
    expect(parsed.stamp.latest_pre_seal?.copy_line).toContain('Work record reference: RRFP1');

    expect(() => parseFinishSubmitState(null, 200)).toThrow();
    expect(() => parseFinishSubmitState({ ...valid, steps: 'not-an-array' }, 200)).toThrow();
    expect(() =>
      parseFinishSubmitState(
        {
          ...valid,
          steps: [{ ...valid.steps[0], status_label: 'invalid-label' }],
        },
        200,
      ),
    ).toThrow();
    expect(() => parseFinishSubmitCheckResponse({ ok: true, message: 'hi' }, 200)).toThrow();
    expect(() => parseFinishSubmitMutationResponse({ ok: 'yes' }, 200)).toThrow();
    expect(() =>
      parseFinishSubmitStampResponse({ ok: true, message: 'x', stamp: null }, 200),
    ).toThrow();
    expect(() =>
      parseFinishSubmitSealResponse({ ok: true, message: 'x', sealed: [] }, 200),
    ).toThrow();
  });
});

describe('FinishSubmitWorkspace component', () => {
  const originalSpeech = window.speechSynthesis;
  const originalUtterance = globalThis.SpeechSynthesisUtterance;
  const originalClipboard = navigator.clipboard;

  beforeEach(() => {
    vi.restoreAllMocks();
  });

  afterEach(() => {
    Object.defineProperty(window, 'speechSynthesis', {
      value: originalSpeech,
      configurable: true,
      writable: true,
    });
    Object.defineProperty(globalThis, 'SpeechSynthesisUtterance', {
      value: originalUtterance,
      configurable: true,
      writable: true,
    });
    Object.defineProperty(navigator, 'clipboard', {
      value: originalClipboard,
      configurable: true,
    });
  });

  it('renders all 5 headed steps with plain-text statuses, exact-file notice, reseal warning, and packet links', () => {
    renderWorkspace();

    expect(screen.getByRole('heading', { level: 1, name: /Finish and submit/i })).toBeTruthy();
    expect(
      screen.getByRole('heading', { level: 2, name: /Step 1: Ready-to-submit check/i }),
    ).toBeTruthy();
    expect(screen.getByRole('heading', { level: 2, name: /Step 2: AI disclosure/i })).toBeTruthy();
    expect(
      screen.getByRole('heading', {
        level: 2,
        name: /Step 3: Protect your record's timing \(optional\)/i,
      }),
    ).toBeTruthy();
    expect(
      screen.getByRole('heading', { level: 2, name: /Step 4: Seal the file you're turning in/i }),
    ).toBeTruthy();
    expect(
      screen.getByRole('heading', { level: 2, name: /Step 5: Save the Record packet/i }),
    ).toBeTruthy();

    expect(screen.getAllByText(/^Status: needs attention$/i).length).toBeGreaterThanOrEqual(2);
    expect(screen.getAllByText(/^Status: done$/i).length).toBeGreaterThanOrEqual(2);
    expect(screen.getByText(/^Status: skipped$/i)).toBeTruthy();

    // Step 4 exact file notice + reseal warning
    expect(
      screen.getByText('Upload this exact file. If you change it, seal it again.'),
    ).toBeTruthy();
    expect(screen.getByTestId('finish-reseal-warning')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Reseal updated file' })).toBeTruthy();

    // Step 5 packet save + standalone verifier download link
    expect(screen.getByRole('button', { name: 'Save Record packet (.zip)' })).toBeTruthy();
    const checkerLink = screen.getByRole('link', { name: 'Download no-install checker' });
    expect(checkerLink.getAttribute('href')).toBe('/projects/project_finish_1/finish/verifier');
    expect(checkerLink.getAttribute('download')).toBe('work-record-verifier.html');
  });

  it('supports Select disclosure text and on-device Read disclosure aloud / Stop controls', () => {
    const speakMock = vi.fn();
    const cancelMock = vi.fn();
    const localVoice = {
      name: 'Samantha',
      voiceURI: 'com.apple.voice.Samantha',
      lang: 'en-US',
      localService: true,
      default: true,
    };

    class FakeUtterance {
      text: string;
      voice: unknown = null;
      rate = 1;
      onend: (() => void) | null = null;
      onerror: ((event: { error?: string }) => void) | null = null;
      constructor(text: string) {
        this.text = text;
      }
    }

    Object.defineProperty(globalThis, 'SpeechSynthesisUtterance', {
      value: FakeUtterance,
      configurable: true,
      writable: true,
    });
    Object.defineProperty(window, 'speechSynthesis', {
      value: {
        speak: speakMock,
        cancel: cancelMock,
        getVoices: () => [localVoice],
        paused: false,
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
      },
      configurable: true,
      writable: true,
    });

    renderWorkspace();

    const textarea = screen.getByLabelText('AI disclosure wording (editable)');
    if (!(textarea instanceof HTMLTextAreaElement)) {
      throw new Error('Expected HTMLTextAreaElement');
    }

    fireEvent.click(screen.getByRole('button', { name: 'Select disclosure text' }));
    expect(document.activeElement).toBe(textarea);
    expect(textarea.selectionStart).toBe(0);
    expect(textarea.selectionEnd).toBe(textarea.value.length);

    const readBtn = screen.getByRole('button', { name: 'Read disclosure aloud' });
    expect(readBtn.getAttribute('aria-pressed')).toBe('false');
    fireEvent.click(readBtn);
    expect(speakMock).toHaveBeenCalledTimes(1);
    const stopBtn = screen.getByRole('button', { name: 'Stop reading aloud' });
    expect(stopBtn.getAttribute('aria-pressed')).toBe('true');

    fireEvent.click(stopBtn);
    expect(cancelMock).toHaveBeenCalled();
    expect(screen.getByRole('button', { name: 'Read disclosure aloud' })).toBeTruthy();
  });

  it('copies the Record stamp reference line and performs zero network calls on Email it to yourself', async () => {
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response(JSON.stringify({ ok: true, message: 'ok', state: makeFinishState() }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }),
    );
    const writeText = vi.fn(async () => {});
    Object.defineProperty(navigator, 'clipboard', {
      value: { writeText },
      configurable: true,
    });

    renderWorkspace();

    const emailLink = screen.getByRole('link', { name: 'Email it to yourself' });
    expect(emailLink.getAttribute('href')?.startsWith('mailto:?')).toBe(true);
    // Prevent jsdom navigation warning while exercising our click handler
    emailLink.addEventListener('click', (ev) => ev.preventDefault());
    fireEvent.click(emailLink);
    expect(fetchSpy).not.toHaveBeenCalled();

    // Copy line invokes clipboard with exact single-line reference
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Copy line for your disclosure' }));
    });
    await waitFor(() => {
      expect(writeText).toHaveBeenCalledWith(`Work record reference: ${SAMPLE_STAMP}`);
    });
  });

  it('disables disclosure controls on tampered/unverified records and keeps archived disclosure selectable', () => {
    const tampered = makeFinishState({
      work_record_valid: false,
      work_record_error: 'Hash chain mismatch',
      disclosure: {
        ...makeFinishState().disclosure,
        template: {
          ...makeFinishState().disclosure.template,
          unavailable: true,
          text: '',
        },
        draft_text: '',
        final_text: '',
        saved: false,
      },
    });
    const { unmount } = renderWorkspace(tampered);
    expect(screen.getByTestId('finish-disclosure-unavailable')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Copy disclosure' }).hasAttribute('disabled')).toBe(
      true,
    );
    expect(
      screen.getByRole('button', { name: 'Read disclosure aloud' }).hasAttribute('disabled'),
    ).toBe(true);
    expect(
      screen.getByRole('button', { name: 'Select disclosure text' }).hasAttribute('disabled'),
    ).toBe(true);
    unmount();

    // Archived valid project keeps disclosure textarea focusable & read-only for manual copying (#15)
    renderWorkspace(makeFinishState({ archived: true }));
    const textarea = screen.getByLabelText('AI disclosure wording (editable)');
    if (!(textarea instanceof HTMLTextAreaElement)) {
      throw new Error('Expected HTMLTextAreaElement');
    }
    expect(textarea.readOnly).toBe(true);
    expect(textarea.disabled).toBe(false);
    fireEvent.click(screen.getByRole('button', { name: 'Select disclosure text' }));
    expect(document.activeElement).toBe(textarea);
    expect(textarea.selectionStart).toBe(0);
    expect(textarea.selectionEnd).toBe(textarea.value.length);
  });

  it('aligns packet scope label, inserts assistive-tech line before Record limits, and cancels in-flight seal file reads', async () => {
    renderWorkspace();

    // (#18) Default packet scope label reflects global redactions
    expect(
      screen.getByRole('option', { name: 'All exports (global redactions only)' }),
    ).toBeTruthy();

    // (#19) Assistive-technology sentence inserts before "Record limits:" with a single space
    const textarea = screen.getByLabelText('AI disclosure wording (editable)');
    if (!(textarea instanceof HTMLTextAreaElement)) {
      throw new Error('Expected HTMLTextAreaElement');
    }
    fireEvent.click(screen.getByLabelText(/Include optional assistive-technology line/i));
    expect(textarea.value).toContain(
      'I used assistive technology to read and write; it did not generate content. Record limits:',
    );

    // (#10) Switching to local path or no-file cancels an in-flight seal file.arrayBuffer() read
    let resolveRead: ((buf: ArrayBuffer) => void) | null = null;
    const pendingFile = new File(['%PDF-1.4\n'], 'slow.pdf', { type: 'application/pdf' });
    Object.defineProperty(pendingFile, 'arrayBuffer', {
      value: () =>
        new Promise<ArrayBuffer>((resolve) => {
          resolveRead = resolve;
        }),
    });
    const fileInput = screen.getByLabelText('Exact exported file to turn in (.docx or .pdf)');
    fireEvent.change(fileInput, { target: { files: [pendingFile] } });
    expect(screen.getByText('Reading selected submission file…')).toBeTruthy();

    fireEvent.click(
      screen.getByLabelText(
        'Seal the work record without attaching a file (for oral or unexported work)',
      ),
    );
    expect(screen.queryByText('Reading selected submission file…')).toBeNull();

    // Late resolution must not overwrite the user's no-file choice
    await act(async () => {
      resolveRead?.(new Uint8Array([37, 80, 68, 70]).buffer);
      await Promise.resolve();
    });
    expect(screen.queryByText('Ready to seal: slow.pdf')).toBeNull();
  });
});
