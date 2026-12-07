import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { JsonObject } from '../api';
import { StudioProofreadReview } from './StudioProofreadReview';

function makeSamplePass(overrides?: JsonObject): JsonObject {
  return {
    pass_id: 'prpass_test_1',
    filename: 'seminar-essay.docx',
    provider: 'openai',
    model: 'gpt-6.2-astra',
    level: 'careful',
    instruction_version: 'proofread-v1',
    withheld_quotation_count: 1,
    edits: [
      {
        edit_id: 'edit_001',
        category: 'spelling',
        before: 'In teh opening section',
        after: 'In the opening section',
        anchor: 'Body, paragraph 1',
        context: 'In teh opening section, Doe examines the chronicle.',
        note: 'Correct transposed letters.',
        review_decision: '',
        classification: 'pending',
        confirmed: false,
        needs_author_confirmation: false,
      },
      {
        edit_id: 'edit_002',
        category: 'grammar',
        before: 'We recieve these notes',
        after: 'We receive these notes',
        anchor: 'Body, paragraph 2',
        context: 'We recieve these notes with care.',
        note: 'Fix spelling of receive.',
        review_decision: '',
        classification: 'pending',
        confirmed: false,
        needs_author_confirmation: false,
      },
    ],
    comments: [
      {
        comment_id: 'comment_001',
        note_kind: 'citation_style',
        topic: 'Chicago 18: Use shortened notes instead of ibid.',
        anchor: 'Footnote 2',
        comment: 'Prefer a shortened note rather than ibid. for consecutive references.',
        style_id: 'chicago_18',
        rule_id: 'cmos18_shortened_notes_not_ibid',
        rule_title: 'Use shortened notes instead of ibid.',
        rule_url: 'https://www.chicagomanualofstyle.org/tools_citationguide.html',
        reviewed: false,
      },
    ],
    review_progress: {
      total_items: 3,
      decided_items: 0,
      remaining_items: 3,
      next_undecided_index: 0,
      completed: false,
    },
    ...overrides,
  };
}

class FakeUtterance {
  text: string;
  voice: SpeechSynthesisVoice | null = null;
  rate = 1;
  onend: (() => void) | null = null;
  onerror: ((ev: { error: string }) => void) | null = null;
  constructor(text: string) {
    this.text = text;
  }
}

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe('StudioProofreadReview', () => {
  it('renders before/after one proposal at a time, supports Select text and strictly local Read aloud, and advances on keyboard decisions', async () => {
    const speakCalls: FakeUtterance[] = [];
    const cancelSpy = vi.fn();
    const resumeSpy = vi.fn();
    const localVoice = {
      name: 'Samantha (Local)',
      voiceURI: 'com.apple.voice.samantha',
      lang: 'en-US',
      localService: true,
      default: true,
    };
    vi.stubGlobal('SpeechSynthesisUtterance', FakeUtterance);
    Object.defineProperty(window, 'speechSynthesis', {
      configurable: true,
      value: {
        paused: true,
        getVoices: () => [localVoice],
        speak: (utt: FakeUtterance) => {
          speakCalls.push(utt);
        },
        cancel: cancelSpy,
        resume: resumeSpy,
      },
    });

    const addRangeSpy = vi.fn();
    const removeAllRangesSpy = vi.fn();
    vi.spyOn(window, 'getSelection').mockReturnValue({
      removeAllRanges: removeAllRangesSpy,
      addRange: addRangeSpy,
    } as unknown as Selection);

    let passState = makeSamplePass();
    const recorded: unknown[] = [];

    const { rerender, unmount } = render(
      <StudioProofreadReview
        pass={passState}
        disabled={false}
        busy={false}
        onRecordDecision={async (input) => {
          recorded.push(input);
          const edits = (passState.edits as JsonObject[]).map((e) =>
            e.edit_id === input.editId ? { ...e, review_decision: input.decision } : e,
          );
          const comments = (passState.comments as JsonObject[]).map((c) =>
            c.comment_id === input.commentId ? { ...c, reviewed: true } : c,
          );
          passState = {
            ...passState,
            edits,
            comments,
          };
          rerender(
            <StudioProofreadReview
              pass={passState}
              disabled={false}
              busy={false}
              onRecordDecision={async () => passState}
            />,
          );
          return passState;
        }}
      />,
    );

    // Permanently mounted live regions present upfront
    expect(screen.getByRole('status')).toBeInTheDocument();
    expect(screen.getByRole('alert')).toBeInTheDocument();
    expect(screen.getByText(/Item 1 of 3/)).toBeInTheDocument();
    expect(screen.getByText('In teh opening section')).toBeInTheDocument();
    expect(screen.getByText('In the opening section')).toBeInTheDocument();

    // Select text selects proposal node & announces Speak Selection Option+Escape
    fireEvent.click(screen.getByRole('button', { name: 'Select text' }));
    expect(removeAllRangesSpy).toHaveBeenCalledTimes(1);
    expect(addRangeSpy).toHaveBeenCalledTimes(1);
    await waitFor(() => {
      expect(screen.getByRole('status')).toHaveTextContent(/Option\+Escape/i);
    });

    // Read aloud resumes paused speechSynthesis and uses local voice
    fireEvent.click(screen.getByRole('button', { name: 'Read aloud' }));
    expect(resumeSpy).toHaveBeenCalledTimes(1);
    expect(speakCalls).toHaveLength(1);
    expect(speakCalls[0].voice).toEqual(localVoice);
    expect(speakCalls[0].text).toContain('Before: In teh opening section.');
    expect(speakCalls[0].text).toContain('After: In the opening section.');

    // Keyboard 'a' accepts item 1 and advances to item 2
    const reviewSection = screen
      .getByRole('heading', { name: /Review proofreading proposals/i })
      .closest('section');
    expect(reviewSection).not.toBeNull();
    fireEvent.keyDown(reviewSection!, { key: 'a' });

    await waitFor(() => {
      expect(screen.getByText(/Item 2 of 3/)).toBeInTheDocument();
    });
    expect(recorded).toEqual([
      { passId: 'prpass_test_1', editId: 'edit_001', decision: 'accepted' },
    ]);
    expect(screen.getByText('We recieve these notes')).toBeInTheDocument();

    // Clean unmount cancels speechSynthesis
    unmount();
    expect(cancelSpy).toHaveBeenCalled();
  });

  it('refuses cloud-only voices for Read aloud so local-only draft text stays on device', async () => {
    const cloudVoice = {
      name: 'Cloud Voice',
      voiceURI: 'cloud.remote.voice',
      lang: 'en-US',
      localService: false,
      default: true,
    };
    const speakSpy = vi.fn();
    vi.stubGlobal('SpeechSynthesisUtterance', FakeUtterance);
    Object.defineProperty(window, 'speechSynthesis', {
      configurable: true,
      value: {
        paused: false,
        getVoices: () => [cloudVoice],
        speak: speakSpy,
        cancel: vi.fn(),
        resume: vi.fn(),
      },
    });

    render(
      <StudioProofreadReview
        pass={makeSamplePass()}
        disabled={false}
        busy={false}
        onRecordDecision={async () => null}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: 'Read aloud' }));
    expect(speakSpy).not.toHaveBeenCalled();
    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent(/local/i);
    });
  });

  it('resumes directly at next_undecided_index and renders safe HTTPS Chicago 18 rule links while blocking unsafe URLs', () => {
    const resumedPass = makeSamplePass({
      edits: [
        {
          edit_id: 'edit_001',
          category: 'spelling',
          before: 'teh',
          after: 'the',
          review_decision: 'accepted',
          classification: 'pending',
          confirmed: false,
          needs_author_confirmation: false,
        },
        {
          edit_id: 'edit_002',
          category: 'grammar',
          before: 'recieve',
          after: 'receive',
          review_decision: 'rewrite',
          classification: 'pending',
          confirmed: false,
          needs_author_confirmation: false,
        },
      ],
      comments: [
        {
          comment_id: 'comment_001',
          note_kind: 'citation_style',
          topic: 'Chicago 18: Use shortened notes instead of ibid.',
          anchor: 'Footnote 2',
          comment: 'Prefer shortened note.',
          style_id: 'chicago_18',
          rule_id: 'cmos18_shortened_notes_not_ibid',
          rule_title: 'Use shortened notes instead of ibid.',
          rule_url: 'https://www.chicagomanualofstyle.org/tools_citationguide.html',
          reviewed: false,
        },
        {
          comment_id: 'comment_002',
          note_kind: 'citation_style',
          topic: 'Unsafe link check',
          anchor: 'Footnote 3',
          comment: 'Bad scheme must not render as a link.',
          style_id: 'chicago_18',
          rule_id: '',
          rule_title: 'Bad',
          rule_url: 'javascript:alert(1)',
          reviewed: false,
        },
      ],
      review_progress: {
        total_items: 4,
        decided_items: 2,
        remaining_items: 2,
        next_undecided_index: 2,
        completed: false,
      },
    });

    render(
      <StudioProofreadReview
        pass={resumedPass}
        disabled={false}
        busy={false}
        onRecordDecision={async () => null}
      />,
    );

    // Lands directly on item 3 of 4 (index 2: Chicago 18 reviewable note)
    expect(screen.getByText(/Item 3 of 4/)).toBeInTheDocument();
    expect(screen.getByText(/Reviewable note only — never a silent rewrite/i)).toBeInTheDocument();
    const link = screen.getByRole('link', { name: /Use shortened notes instead of ibid\./i });
    expect(link).toHaveAttribute(
      'href',
      'https://www.chicagomanualofstyle.org/tools_citationguide.html',
    );
    expect(link).toHaveAttribute('rel', 'noopener noreferrer');

    // Navigate to item 4 and verify javascript: URL is NOT rendered as a link
    fireEvent.click(screen.getByRole('button', { name: 'Next item' }));
    expect(screen.getByText(/Item 4 of 4/)).toBeInTheDocument();
    expect(screen.queryByRole('link')).not.toBeInTheDocument();
  });

  it('ignores repeated keydown events (event.repeat) on decision shortcuts so holding a key never decides the next proposal', async () => {
    const onRecordDecision = vi.fn(async () => makeSamplePass());
    render(
      <StudioProofreadReview
        pass={makeSamplePass()}
        disabled={false}
        busy={false}
        onRecordDecision={onRecordDecision}
      />,
    );

    const reviewSection = screen
      .getByRole('heading', { name: /Review proofreading proposals/i })
      .closest('section');
    expect(reviewSection).not.toBeNull();

    // Repeated decision keys on edit item must be ignored
    fireEvent.keyDown(reviewSection!, { key: 'a', repeat: true });
    fireEvent.keyDown(reviewSection!, { key: 'r', repeat: true });
    fireEvent.keyDown(reviewSection!, { key: 'w', repeat: true });
    expect(onRecordDecision).not.toHaveBeenCalled();

    // Navigate to note item (item 3) and verify repeated 'm' is also ignored
    fireEvent.click(screen.getByRole('button', { name: 'Next item' }));
    fireEvent.click(screen.getByRole('button', { name: 'Next item' }));
    expect(screen.getByText(/Item 3 of 3/)).toBeInTheDocument();
    fireEvent.keyDown(reviewSection!, { key: 'm', repeat: true });
    expect(onRecordDecision).not.toHaveBeenCalled();
  });

  it('renders persisted proofreading pass notices on reload/resume even when no proposals remain', () => {
    const passWithWarnings = makeSamplePass({
      edits: [],
      comments: [],
      warnings: [
        '1 Local only source changed on disk since the last sync; checked using the last indexed text—run sync to update coverage.',
        'Filtered 1 AI proposal that attempted to edit inside a quotation or withheld-quotation placeholder.',
      ],
      review_progress: {
        total_items: 0,
        decided_items: 0,
        remaining_items: 0,
        next_undecided_index: null,
        completed: false,
      },
    });

    render(
      <StudioProofreadReview
        pass={passWithWarnings}
        disabled={false}
        busy={false}
        onRecordDecision={async () => null}
      />,
    );

    expect(screen.getByRole('heading', { name: /Proofreading pass notices/i })).toBeInTheDocument();
    expect(
      screen.getByText(/1 Local only source changed on disk since the last sync/i),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/Filtered 1 AI proposal that attempted to edit inside a quotation/i),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/This proofreading pass proposed no mechanics edits or reviewable notes/i),
    ).toBeInTheDocument();
  });
});
