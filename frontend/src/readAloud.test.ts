import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  DEFAULT_READ_ALOUD_PREFERENCES,
  READ_ALOUD_STORAGE_KEY,
  SOURCE_NOTES_HEADING_ID,
  buildReadAloudQueue,
  fallbackSentenceBoundaries,
  isLocalOnlySource,
  loadReadAloudPreferences,
  matchReadAloudShortcut,
  nextParagraphSentenceIndex,
  parseReadAloudPreferences,
  partitionVoices,
  resolveSpeechVoice,
  saveReadAloudPreferences,
  segmentTextIntoSentences,
  sourceLocalOnlyReason,
  type SpeechVoiceLike,
} from './readAloud';

const LOCAL_EN: SpeechVoiceLike = {
  voiceURI: 'com.apple.voice.compact.en-US.Samantha',
  name: 'Samantha',
  lang: 'en-US',
  localService: true,
  default: false,
};

const LOCAL_UK: SpeechVoiceLike = {
  voiceURI: 'com.apple.voice.compact.en-GB.Daniel',
  name: 'Daniel',
  lang: 'en-GB',
  localService: true,
  default: true,
};

const CLOUD_VOICE: SpeechVoiceLike = {
  voiceURI: 'cloud.example.NeuralAria',
  name: 'Cloud Aria',
  lang: 'en-US',
  localService: false,
  default: true,
};

beforeEach(() => {
  localStorage.clear();
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe('sentence segmentation', () => {
  it('splits multi-sentence prose with exact UTF-16 and Unicode code-point offsets', () => {
    const text = 'Copper birds gather beside the river. A thread connects their stories!';
    const spans = segmentTextIntoSentences(text);
    expect(spans.map((s) => s.text)).toEqual([
      'Copper birds gather beside the river.',
      'A thread connects their stories!',
    ]);
    const chars = Array.from(text);
    for (const span of spans) {
      expect(text.slice(span.utf16Start, span.utf16End)).toBe(span.text);
      expect(chars.slice(span.charStart, span.charEnd).join('')).toBe(span.text);
    }
  });

  it('preserves astral characters and combining marks without splitting graphemes', () => {
    const text = 'A 🌿 luminous cafe\u0301. Next 😀 resume\u0301!';
    const spans = segmentTextIntoSentences(text);
    expect(spans).toHaveLength(2);
    expect(spans[0].text).toBe('A 🌿 luminous cafe\u0301.');
    expect(spans[1].text).toBe('Next 😀 resume\u0301!');
    const chars = Array.from(text);
    for (const span of spans) {
      expect(chars.slice(span.charStart, span.charEnd).join('')).toBe(span.text);
    }

    // Even when a segmenter splits right before a combining mark, adjacent spans never overlap or duplicate it.
    const OriginalSegmenter = Intl.Segmenter;
    class SplitBeforeMarkSegmenter {
      segment(input: string) {
        const markIndex = input.indexOf('\u0301');
        return [
          { segment: input.slice(0, markIndex), index: 0, input },
          { segment: input.slice(markIndex), index: markIndex, input },
        ];
      }
    }
    vi.stubGlobal('Intl', { ...Intl, Segmenter: SplitBeforeMarkSegmenter });
    try {
      const tricky = 'First.\u0301 Second.';
      const result = segmentTextIntoSentences(tricky);
      expect(result.map((s) => s.text)).toEqual(['First.\u0301', 'Second.']);
      expect(result[1].utf16Start).toBeGreaterThanOrEqual(result[0].utf16End);
      expect(result[1].charStart).toBeGreaterThanOrEqual(result[0].charEnd);
    } finally {
      vi.stubGlobal('Intl', { ...Intl, Segmenter: OriginalSegmenter });
    }
  });

  it('handles fallback segmentation cleanly in linear time and ignores whitespace-only text', () => {
    expect(segmentTextIntoSentences('   \n\t  ')).toEqual([]);
    const raw = 'First sentence. Second sentence!\n\nThird stanza';
    const ranges = fallbackSentenceBoundaries(raw);
    expect(ranges.map((r) => raw.slice(r.start, r.end).trim())).toEqual([
      'First sentence.',
      'Second sentence!',
      'Third stanza',
    ]);

    const punctuation = '"Hello!" Wait... Really? Version 2.0 is ready.\nLine two\n\nFinal stanza';
    const punctuationRanges = fallbackSentenceBoundaries(punctuation);
    expect(punctuationRanges.map((r) => punctuation.slice(r.start, r.end).trim())).toEqual([
      '"Hello!"',
      'Wait...',
      'Really?',
      'Version 2.0 is ready.',
      'Line two',
      'Final stanza',
    ]);

    // Pathological repeated punctuation must scan in O(n) without catastrophic regex backtracking.
    const repeated = `${'.'.repeat(20_000)}a. Next.`;
    const repeatedRanges = fallbackSentenceBoundaries(repeated);
    expect(repeatedRanges.map((r) => repeated.slice(r.start, r.end).trim())).toEqual([
      `${'.'.repeat(20_000)}a.`,
      'Next.',
    ]);
  });

  it('treats CRLF and lone CR blank lines as stanza breaks with exact original offsets', () => {
    const crlf = 'First stanza\r\n\r\nSecond stanza';
    expect(fallbackSentenceBoundaries(crlf)).toEqual([
      { start: 0, end: 12 },
      { start: 16, end: crlf.length },
    ]);
    expect(fallbackSentenceBoundaries(crlf).map((r) => crlf.slice(r.start, r.end))).toEqual([
      'First stanza',
      'Second stanza',
    ]);

    // A single line break of any style is not a blank line.
    expect(fallbackSentenceBoundaries('Line one\r\nLine two')).toEqual([{ start: 0, end: 18 }]);
    expect(fallbackSentenceBoundaries('Line one\rLine two')).toEqual([{ start: 0, end: 17 }]);

    // Lone CR blank lines and mixed sequences also split, without merging adjacent stanzas.
    const mixed = 'Alpha\r\rBeta\n\r\nGamma';
    expect(fallbackSentenceBoundaries(mixed).map((r) => mixed.slice(r.start, r.end))).toEqual([
      'Alpha',
      'Beta',
      'Gamma',
    ]);
  });
});

describe('reading order and queue construction', () => {
  it('orders headings, body paragraphs, and source notes sensibly without jumbling notes mid-prose', () => {
    const queue = buildReadAloudQueue({
      mode: 'unit',
      blocks: [
        { id: 'h1', kind: 'heading', role: 'body', text: 'A gathering' },
        { id: 'img1', kind: 'paragraph', role: 'body', text: '   ', image_refs: ['fig1.png'] },
        {
          id: 'p1',
          kind: 'paragraph',
          role: 'body',
          text: 'Copper birds gather beside the river. A thread connects their stories.',
        },
        { id: 'n1', kind: 'note', role: 'note', text: 'First source note. Further commentary.' },
        { id: 'p2', kind: 'paragraph', role: 'body', text: 'Another line continues quietly.' },
      ],
    });

    expect(queue.hasNotes).toBe(true);
    expect(queue.blocks.map((b) => [b.blockId, b.blockKind, b.triggerLabel])).toEqual([
      ['h1', 'heading', 'Read from here — heading: A gathering'],
      ['p1', 'paragraph', 'Read from here — paragraph 1'],
      ['p2', 'paragraph', 'Read from here — paragraph 2'],
      [SOURCE_NOTES_HEADING_ID, 'section-heading', 'Read from here — Source notes'],
      ['n1', 'note', 'Read from here — source note 1'],
    ]);
    expect(queue.sentences.map((s) => s.text)).toEqual([
      'A gathering',
      'Copper birds gather beside the river.',
      'A thread connects their stories.',
      'Another line continues quietly.',
      'Source notes',
      'First source note.',
      'Further commentary.',
    ]);
    expect(nextParagraphSentenceIndex(queue, 1, 1)).toBe(3);
    expect(nextParagraphSentenceIndex(queue, 2, -1)).toBe(0);
    expect(nextParagraphSentenceIndex(queue, 0, -1)).toBeNull();
    expect(nextParagraphSentenceIndex(queue, queue.sentences.length - 1, 1)).toBeNull();
  });

  it('queues passage notes after body prose and supports passage table fallback text', () => {
    const queue = buildReadAloudQueue({
      mode: 'passage',
      blocks: [
        { id: 'p1', kind: 'paragraph', text: 'Opening argument.' },
        { id: 'n1', kind: 'note', text: 'Footnote detail.' },
        {
          id: 't1',
          kind: 'table',
          text: '',
          table_rows: [
            [
              { text: 'Term', is_header: true },
              { text: 'Meaning', is_header: true },
            ],
            [{ text: 'Logos' }, { text: 'Word' }],
          ],
        },
      ],
    });
    expect(queue.blocks.map((b) => b.blockId)).toEqual(['p1', 't1', 'n1']);
    expect(queue.sentences.find((s) => s.blockId === 't1')?.isTableFallback).toBe(true);
    expect(queue.sentences.map((s) => s.text)).toEqual([
      'Opening argument.',
      'Term, Meaning.',
      'Logos, Word',
      'Footnote detail.',
    ]);
  });

  it('omits notes when includeNotes is false while retaining hasNotes metadata', () => {
    const queue = buildReadAloudQueue({
      mode: 'unit',
      includeNotes: false,
      blocks: [
        { id: 'p1', kind: 'paragraph', role: 'body', text: 'Main body text.' },
        { id: 'n1', kind: 'note', role: 'note', text: 'Source note text.' },
      ],
    });
    expect(queue.hasNotes).toBe(true);
    expect(queue.blocks.map((b) => b.blockId)).toEqual(['p1']);
    expect(queue.sentences.map((s) => s.text)).toEqual(['Main body text.']);
  });
});

describe('local system voices and local-only source enforcement (Invariant 5)', () => {
  it('fails closed when permission is missing/unrecognized and extracts reasons only from restricting markers', () => {
    // Fail-closed: missing or unrecognized permission metadata blocks cloud voices.
    expect(isLocalOnlySource({ work: { id: 'w1' } })).toBe(true);
    expect(sourceLocalOnlyReason({ work: { id: 'w1' } })).toBe(
      'Source AI processing permission is not confirmed as allowing external services.',
    );
    expect(isLocalOnlySource({ work: { ai_processing_permission: 'unrecognized_value' } })).toBe(
      true,
    );
    expect(
      sourceLocalOnlyReason({ work: { ai_processing_permission: 'unrecognized_value' } }),
    ).toBe('Source AI processing permission is not confirmed as allowing external services.');

    expect(
      isLocalOnlySource({
        work: {
          ai_processing_permission: {
            permission: 'external_allowed',
            is_local_only: false,
            reason: 'No source-specific local-only restriction is recorded.',
          },
        },
      }),
    ).toBe(false);
    expect(
      sourceLocalOnlyReason({
        work: {
          ai_processing_permission: {
            permission: 'external_allowed',
            is_local_only: false,
            reason: 'No source-specific local-only restriction is recorded.',
          },
        },
      }),
    ).toBe('');
    expect(
      isLocalOnlySource({
        work: {
          ai_processing_permission: {
            permission: 'local_only',
            is_local_only: true,
            reason: 'Institutional library license restricts external services.',
          },
        },
      }),
    ).toBe(true);
    expect(
      sourceLocalOnlyReason({
        work: {
          ai_processing_permission: {
            permission: 'local_only',
            is_local_only: true,
            reason: 'Institutional library license restricts external services.',
          },
        },
      }),
    ).toBe('Institutional library license restricts external services.');
    // Never surface an external_allowed reason when another marker restricts the source.
    expect(
      isLocalOnlySource({
        ai_processing_permission: {
          permission: 'external_allowed',
          is_local_only: false,
          reason: 'Unrestricted copy.',
        },
        work: { local_only: true },
      }),
    ).toBe(true);
    expect(
      sourceLocalOnlyReason({
        ai_processing_permission: {
          permission: 'external_allowed',
          is_local_only: false,
          reason: 'Unrestricted copy.',
        },
        work: { local_only: true },
      }),
    ).toBe('');
    expect(
      sourceLocalOnlyReason({
        ai_processing_permission: {
          permission: 'external_allowed',
          is_local_only: false,
          reason: 'Unrestricted copy.',
        },
        work: {
          ai_processing_permission: {
            permission: 'local_only',
            is_local_only: true,
            reason: 'Work license restricts external services.',
          },
        },
      }),
    ).toBe('Work license restricts external services.');
    expect(isLocalOnlySource({ work: { ai_processing_permission: 'local_only' } })).toBe(true);
    // Fail-closed: conflicting flags on the permission object keep local-only protection active.
    expect(
      isLocalOnlySource({
        work: {
          ai_processing_permission: { permission: 'local_only', is_local_only: false },
        },
      }),
    ).toBe(true);
    expect(isLocalOnlySource({ unit: { local_only: true } })).toBe(true);
    expect(isLocalOnlySource({ passage: { local_only: true } })).toBe(true);
  });

  it('selects local system voices by default even when a cloud voice is marked default', () => {
    const partitioned = partitionVoices([CLOUD_VOICE, LOCAL_EN, LOCAL_UK]);
    expect(partitioned.local.map((v) => v.name)).toEqual(['Daniel', 'Samantha']);
    expect(partitioned.cloud.map((v) => v.name)).toEqual(['Cloud Aria']);

    const resolved = resolveSpeechVoice({
      voices: [CLOUD_VOICE, LOCAL_EN, LOCAL_UK],
      preferredVoiceURI: '',
      allowCloudVoices: false,
      isLocalOnly: false,
    });
    expect(resolved.ok).toBe(true);
    if (resolved.ok) {
      expect(resolved.voice.localService).toBe(true);
      expect(resolved.voice.name).toBe('Daniel');
    }
  });

  it('refuses cloud voices on local-only sources even if previously saved or opted in', () => {
    const fallback = resolveSpeechVoice({
      voices: [CLOUD_VOICE, LOCAL_EN],
      preferredVoiceURI: CLOUD_VOICE.voiceURI,
      allowCloudVoices: true,
      isLocalOnly: true,
    });
    expect(fallback.ok).toBe(true);
    if (fallback.ok) {
      expect(fallback.voice.localService).toBe(true);
      expect(fallback.voice.voiceURI).toBe(LOCAL_EN.voiceURI);
      expect(fallback.fellBackFromCloud).toBe(true);
      expect(fallback.notice).toContain('local-only');
    }

    const blocked = resolveSpeechVoice({
      voices: [CLOUD_VOICE],
      preferredVoiceURI: CLOUD_VOICE.voiceURI,
      allowCloudVoices: true,
      isLocalOnly: true,
    });
    expect(blocked).toEqual({
      ok: false,
      reason: 'cloud-blocked',
      message:
        'No local system voices are available on this device. Cloud voices are disabled for this local-only source.',
    });
  });

  it('fails closed when no local voices exist and cloud opt-in is off, and allows opt-in cloud voice only on unrestricted sources', () => {
    const closed = resolveSpeechVoice({
      voices: [CLOUD_VOICE],
      preferredVoiceURI: '',
      allowCloudVoices: false,
      isLocalOnly: false,
    });
    expect(closed.ok).toBe(false);

    const optedIn = resolveSpeechVoice({
      voices: [CLOUD_VOICE, LOCAL_EN],
      preferredVoiceURI: CLOUD_VOICE.voiceURI,
      allowCloudVoices: true,
      isLocalOnly: false,
    });
    expect(optedIn.ok).toBe(true);
    if (optedIn.ok) {
      expect(optedIn.voice.voiceURI).toBe(CLOUD_VOICE.voiceURI);
      expect(optedIn.isLocal).toBe(false);
    }
  });
});

describe('read-aloud preferences runtime validation and shortcut guards', () => {
  it('validates stored preferences strictly and rejects invalid or wrong-typed fields', () => {
    expect(
      parseReadAloudPreferences({
        rate: 1.5,
        voiceURI: 'local-1',
        allowCloudVoices: true,
        includeNotes: false,
      }),
    ).toEqual({
      rate: 1.5,
      voiceURI: 'local-1',
      allowCloudVoices: true,
      includeNotes: false,
    });

    // Negative boundary test: outer object looks valid, individual fields have invalid types/values.
    expect(
      parseReadAloudPreferences({
        rate: 99,
        voiceURI: 12345,
        allowCloudVoices: 'true',
        includeNotes: null,
      }),
    ).toEqual(DEFAULT_READ_ALOUD_PREFERENCES);
    expect(parseReadAloudPreferences(['not-an-object'])).toEqual(DEFAULT_READ_ALOUD_PREFERENCES);

    localStorage.setItem(READ_ALOUD_STORAGE_KEY, '{corrupt json');
    expect(loadReadAloudPreferences()).toEqual({
      preferences: DEFAULT_READ_ALOUD_PREFERENCES,
      saved: true,
    });

    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => {
      throw new DOMException('Quota exceeded', 'QuotaExceededError');
    });
    expect(saveReadAloudPreferences({ ...DEFAULT_READ_ALOUD_PREFERENCES, rate: 1.25 })).toBe(false);
  });

  it('matches Alt+Shift shortcuts including macOS Option+Shift dead keys and ignores editable targets', () => {
    const div = document.createElement('div');
    const input = document.createElement('input');
    document.body.append(div, input);

    // macOS Option+Shift+P emits Unicode symbol in `key` while preserving `code: 'KeyP'`.
    expect(
      matchReadAloudShortcut({
        altKey: true,
        shiftKey: true,
        ctrlKey: false,
        metaKey: false,
        code: 'KeyP',
        key: '∏',
        defaultPrevented: false,
        target: div,
      }),
    ).toBe('toggle');
    expect(
      matchReadAloudShortcut({
        altKey: true,
        shiftKey: true,
        ctrlKey: false,
        metaKey: false,
        code: 'ArrowRight',
        key: 'ArrowRight',
        defaultPrevented: false,
        target: div,
      }),
    ).toBe('next-sentence');

    // Never hijack text inputs or browser/command shortcuts.
    expect(
      matchReadAloudShortcut({
        altKey: true,
        shiftKey: true,
        ctrlKey: false,
        metaKey: false,
        code: 'KeyP',
        key: 'P',
        defaultPrevented: false,
        target: input,
      }),
    ).toBeNull();
    expect(
      matchReadAloudShortcut({
        altKey: true,
        shiftKey: true,
        ctrlKey: false,
        metaKey: true,
        code: 'KeyP',
        key: 'P',
        defaultPrevented: false,
        target: div,
      }),
    ).toBeNull();
    div.remove();
    input.remove();
  });
});
