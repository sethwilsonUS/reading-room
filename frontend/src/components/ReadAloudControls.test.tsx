import { act, fireEvent, render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { QueryClient, QueryClientProvider, useQuery } from '@tanstack/react-query';
import { useLayoutEffect, useRef } from 'react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { pageKey } from '../api';
import { PassagePage, UnitPage } from '../pages/ReadingPages';
import { READ_ALOUD_STORAGE_KEY } from '../readAloud';

interface MockUtterance {
  text: string;
  voice: SpeechSynthesisVoice | null;
  lang: string;
  rate: number;
  onstart: ((event: Event) => void) | null;
  onend: ((event: Event) => void) | null;
  onerror: ((event: { error: string }) => void) | null;
  onpause: ((event: Event) => void) | null;
  onresume: ((event: Event) => void) | null;
}

function makeVoice(
  voiceURI: string,
  name: string,
  lang: string,
  localService: boolean,
  isDefault = false,
): SpeechSynthesisVoice {
  return {
    voiceURI,
    name,
    lang,
    localService,
    default: isDefault,
  } as SpeechSynthesisVoice;
}

function installMockSpeechSynthesis(initialVoices: SpeechSynthesisVoice[]) {
  let voices = [...initialVoices];
  const spoken: MockUtterance[] = [];
  const started: MockUtterance[] = [];
  const listeners = new Set<() => void>();
  let current: MockUtterance | null = null;
  let queued: MockUtterance | null = null;
  let speaking = false;
  let paused = false;

  const startUtterance = (utterance: MockUtterance) => {
    current = utterance;
    queued = null;
    speaking = true;
    started.push(utterance);
    utterance.onstart?.(new Event('start'));
  };

  class FakeUtterance implements MockUtterance {
    text: string;
    voice: SpeechSynthesisVoice | null = null;
    lang = 'en-US';
    rate = 1;
    onstart: ((event: Event) => void) | null = null;
    onend: ((event: Event) => void) | null = null;
    onerror: ((event: { error: string }) => void) | null = null;
    onpause: ((event: Event) => void) | null = null;
    onresume: ((event: Event) => void) | null = null;

    constructor(text: string) {
      this.text = text;
    }
  }

  const synth = {
    get speaking() {
      return speaking;
    },
    get paused() {
      return paused;
    },
    get pending() {
      return queued !== null;
    },
    getVoices: vi.fn(() => voices),
    speak: vi.fn((utterance: MockUtterance) => {
      spoken.push(utterance);
      if (paused) {
        // Per Web Speech API, speak() while paused queues without starting until resume() is called.
        queued = utterance;
        return;
      }
      startUtterance(utterance);
    }),
    pause: vi.fn(() => {
      if (speaking) paused = true;
    }),
    resume: vi.fn(() => {
      if (paused) {
        paused = false;
        if (queued) {
          startUtterance(queued);
        }
      }
    }),
    cancel: vi.fn(() => {
      // Per Web Speech API, cancel() clears speaking/queued utterances but preserves paused state.
      speaking = false;
      current = null;
      queued = null;
    }),
    addEventListener: vi.fn((type: string, fn: () => void) => {
      if (type === 'voiceschanged') listeners.add(fn);
    }),
    removeEventListener: vi.fn((type: string, fn: () => void) => {
      if (type === 'voiceschanged') listeners.delete(fn);
    }),
  };

  Object.defineProperty(window, 'speechSynthesis', {
    configurable: true,
    writable: true,
    value: synth,
  });
  vi.stubGlobal('SpeechSynthesisUtterance', FakeUtterance);

  return {
    synth,
    spoken,
    started,
    setVoices(next: SpeechSynthesisVoice[]) {
      voices = [...next];
      for (const listener of listeners) listener();
    },
    finishLast() {
      const active = current;
      expect(active).not.toBeNull();
      speaking = false;
      current = null;
      active!.onend?.(new Event('end'));
    },
  };
}

function renderReadingPage(
  path: string,
  page: 'unit' | 'read',
  data: Record<string, unknown>,
  component: React.ReactNode,
) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, staleTime: Infinity }, mutations: { retry: false } },
  });
  client.setQueryData(pageKey(path), { page, title: 'Synthetic Reading', nav: 'books', data });
  const view = render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[path]}>{component}</MemoryRouter>
    </QueryClientProvider>,
  );
  return { ...view, client };
}

const LOCAL_SAMANTHA = makeVoice('local.samantha', 'Samantha', 'en-US', true, true);
const LOCAL_DANIEL = makeVoice('local.daniel', 'Daniel', 'en-GB', true, false);
const CLOUD_ARIA = makeVoice('cloud.aria', 'Cloud Aria', 'en-US', false, true);

const sampleUnitData = (overrides?: Record<string, unknown>) => ({
  reading: {
    unit: { id: 'u1', title: 'A gathering', attribution: 'Jane Doe' },
    work: {
      id: 'w1',
      title: 'The River and the Thread',
      ai_processing_permission: {
        permission: 'external_allowed',
        is_local_only: false,
      },
    },
    next: { id: 'u2', title: 'Another chapter' },
    blocks: [
      { id: 'h1', kind: 'heading', role: 'body', text: 'A gathering' },
      {
        id: 'p1',
        kind: 'paragraph',
        role: 'body',
        text: 'Copper birds gather beside the river. A thread connects their stories.',
      },
      { id: 'p2', kind: 'paragraph', role: 'body', text: 'A second line continues quietly.' },
      { id: 'n1', kind: 'note', role: 'note', text: 'A source note clarifies the river.' },
    ],
    ...overrides,
  },
  saved: false,
});

beforeEach(() => {
  localStorage.clear();
  sessionStorage.clear();
  vi.mocked(Element.prototype.scrollIntoView).mockClear();
});

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe('ReadAloudControls and reading-page integration', () => {
  it('mounts a permanent live region, starts from any paragraph, supports pause/resume/skip/stop by keyboard, and ignores shortcuts in form inputs', async () => {
    const user = userEvent.setup();
    const speech = installMockSpeechSynthesis([CLOUD_ARIA, LOCAL_SAMANTHA, LOCAL_DANIEL]);

    const { container } = renderReadingPage('/units/u1', 'unit', sampleUnitData(), <UnitPage />);
    const readAloudRegion = screen.getByRole('region', { name: 'Read aloud' });
    const status = within(readAloudRegion).getByRole('status');
    expect(status).toBeInTheDocument();
    expect(status).toHaveTextContent('');

    // Start directly from paragraph 1 using its accessible per-paragraph trigger.
    await user.click(screen.getByRole('button', { name: 'Read from here — paragraph 1' }));
    expect(speech.spoken).toHaveLength(1);
    expect(speech.spoken[0].text).toBe('Copper birds gather beside the river.');
    expect(speech.spoken[0].voice?.localService).toBe(true);
    expect(speech.spoken[0].voice?.name).toBe('Samantha');
    expect(status).toHaveTextContent('Reading aloud from paragraph 1, sentence 2 of 6.');
    expect(container.querySelector('[data-read-aloud-active="true"]')).toHaveTextContent(
      'Copper birds gather beside the river.',
    );
    expect(Element.prototype.scrollIntoView).toHaveBeenLastCalledWith({
      block: 'center',
      inline: 'nearest',
      behavior: 'smooth',
    });

    // Next sentence via Alt+Shift+ArrowRight highlights the second sentence of paragraph 1.
    fireEvent.keyDown(window, {
      altKey: true,
      shiftKey: true,
      code: 'ArrowRight',
      key: 'ArrowRight',
    });
    expect(speech.spoken).toHaveLength(2);
    expect(speech.spoken[1].text).toBe('A thread connects their stories.');
    expect(container.querySelector('[data-read-aloud-active="true"]')).toHaveTextContent(
      'A thread connects their stories.',
    );
    expect(status).toHaveTextContent('Skipped to paragraph 1, sentence 3 of 6.');

    // Next paragraph via Alt+Shift+ArrowDown jumps to paragraph 2.
    fireEvent.keyDown(window, {
      altKey: true,
      shiftKey: true,
      code: 'ArrowDown',
      key: 'ArrowDown',
    });
    expect(speech.spoken.at(-1)?.text).toBe('A second line continues quietly.');
    expect(status).toHaveTextContent('Skipped to paragraph 2.');

    // Previous paragraph via button jumps back to paragraph 1.
    await user.click(screen.getByRole('button', { name: 'Previous paragraph' }));
    expect(speech.spoken.at(-1)?.text).toBe('Copper birds gather beside the river.');

    // Pause and resume via macOS Option+Shift+P dead-key event (`code: 'KeyP'`).
    fireEvent.keyDown(window, { altKey: true, shiftKey: true, code: 'KeyP', key: '∏' });
    expect(speech.synth.pause).toHaveBeenCalledTimes(1);
    expect(status).toHaveTextContent('Read-aloud paused at sentence 2 of 6.');

    // Shortcuts must NEVER hijack editable form inputs (e.g. Research note textarea).
    const notesTextarea = screen.getByLabelText(/Your note/i);
    notesTextarea.focus();
    fireEvent.keyDown(notesTextarea, { altKey: true, shiftKey: true, code: 'KeyP', key: 'P' });
    expect(speech.synth.resume).not.toHaveBeenCalled();
    expect(status).toHaveTextContent('Read-aloud paused at sentence 2 of 6.');

    // Blur back out and resume via keyboard shortcut.
    (document.activeElement as HTMLElement).blur();
    fireEvent.keyDown(window, { altKey: true, shiftKey: true, code: 'KeyP', key: 'P' });
    expect(speech.synth.resume).toHaveBeenCalledTimes(1);
    expect(status).toHaveTextContent('Read-aloud resumed at sentence 2 of 6.');

    // Stop via Stop button keeps focus on the aria-disabled button instead of dropping to body.
    const stopButton = screen.getByRole('button', { name: 'Stop' });
    stopButton.focus();
    await user.keyboard('{Enter}');
    expect(speech.synth.cancel).toHaveBeenCalled();
    expect(stopButton).toHaveAttribute('aria-disabled', 'true');
    expect(stopButton).toHaveFocus();
    expect(status).toHaveTextContent('Read-aloud stopped.');
    expect(container.querySelector('[data-read-aloud-active="true"]')).toBeNull();
  });

  it('respects prefers-reduced-motion by scrolling with behavior auto instead of smooth', async () => {
    const user = userEvent.setup();
    installMockSpeechSynthesis([LOCAL_SAMANTHA]);
    vi.mocked(window.matchMedia).mockImplementation(
      (query: string) =>
        ({
          matches: query === '(prefers-reduced-motion: reduce)',
          media: query,
          onchange: null,
          addListener: vi.fn(),
          removeListener: vi.fn(),
          addEventListener: vi.fn(),
          removeEventListener: vi.fn(),
          dispatchEvent: vi.fn(),
        }) as unknown as MediaQueryList,
    );

    renderReadingPage('/units/u1', 'unit', sampleUnitData(), <UnitPage />);
    await user.click(screen.getByRole('button', { name: 'Read aloud' }));
    expect(Element.prototype.scrollIntoView).toHaveBeenLastCalledWith({
      block: 'center',
      inline: 'nearest',
      behavior: 'auto',
    });
  });

  it('disables and refuses cloud voices for local-only sources even if previously saved in storage', async () => {
    const user = userEvent.setup();
    localStorage.setItem(
      READ_ALOUD_STORAGE_KEY,
      JSON.stringify({
        rate: 1.25,
        voiceURI: CLOUD_ARIA.voiceURI,
        allowCloudVoices: true,
        includeNotes: true,
      }),
    );
    const speech = installMockSpeechSynthesis([CLOUD_ARIA, LOCAL_SAMANTHA]);

    renderReadingPage(
      '/units/u1',
      'unit',
      sampleUnitData({
        work: {
          id: 'w1',
          title: 'Licensed Library Resource',
          ai_processing_permission: {
            permission: 'local_only',
            is_local_only: true,
            reason: 'Institutional library license prohibits external processing.',
          },
        },
      }),
      <UnitPage />,
    );

    expect(screen.getByText('Local voices only')).toBeVisible();
    await user.click(screen.getByRole('button', { name: 'Read-aloud options' }));

    const cloudCheckbox = screen.getByRole('checkbox', { name: /Allow cloud voices/i });
    expect(cloudCheckbox).toBeDisabled();
    expect(cloudCheckbox).not.toBeChecked();

    const voiceSelect = screen.getByLabelText('Voice');
    const cloudOption = within(voiceSelect).getByRole('option', { name: /Cloud Aria/i });
    expect(cloudOption).toBeDisabled();

    // Starting read-aloud falls back to the local system voice and never sends text to Cloud Aria.
    await user.click(screen.getByRole('button', { name: 'Read aloud' }));
    expect(speech.spoken).toHaveLength(1);
    expect(speech.spoken[0].voice?.localService).toBe(true);
    expect(speech.spoken[0].voice?.voiceURI).toBe(LOCAL_SAMANTHA.voiceURI);
    expect(speech.spoken[0].rate).toBe(1.25);

    // If zero local voices exist on a local-only source, speechSynthesis.speak is refused completely.
    act(() => {
      speech.setVoices([CLOUD_ARIA]);
    });
    await user.click(screen.getByRole('button', { name: 'Stop' }));
    const callsBefore = speech.synth.speak.mock.calls.length;
    await user.click(screen.getByRole('button', { name: 'Read aloud' }));
    expect(speech.synth.speak.mock.calls.length).toBe(callsBefore);
    const status = within(screen.getByRole('region', { name: 'Read aloud' })).getByRole('status');
    expect(status).toHaveTextContent(/Cloud voices are disabled for this local-only source/i);
  });

  it('reads headings, body paragraphs, and source notes in order and handles reading-unit boundaries cleanly', async () => {
    const user = userEvent.setup();
    const speech = installMockSpeechSynthesis([LOCAL_SAMANTHA]);

    const { container } = renderReadingPage('/units/u1', 'unit', sampleUnitData(), <UnitPage />);
    await user.click(screen.getByRole('button', { name: 'Read aloud' }));

    const expectedOrder = [
      'A gathering',
      'Copper birds gather beside the river.',
      'A thread connects their stories.',
      'A second line continues quietly.',
      'Source notes',
      'A source note clarifies the river.',
    ];

    for (const [i, expected] of expectedOrder.entries()) {
      expect(speech.spoken[i].text).toBe(expected);
      if (expected === 'Source notes') {
        expect(container.querySelector('#source-notes-heading')).toHaveAttribute(
          'data-read-aloud-active',
          'true',
        );
      }
      act(() => {
        speech.finishLast();
      });
    }

    // End of unit: highlight cleared, boundary region shown with next unit link and restart button.
    expect(container.querySelector('[data-read-aloud-active="true"]')).toBeNull();
    const status = within(screen.getByRole('region', { name: 'Read aloud' })).getByRole('status');
    expect(status).toHaveTextContent(
      'End of reading unit: A gathering. Next reading unit available: Another chapter.',
    );
    expect(screen.getByRole('link', { name: 'Open next unit: Another chapter' })).toHaveAttribute(
      'href',
      '/units/u2',
    );

    // Activating "Read again from start" removes the boundary button and moves focus safely to Pause.
    const restart = screen.getByRole('button', { name: 'Read again from start' });
    restart.focus();
    await user.keyboard('{Enter}');
    expect(screen.getByRole('button', { name: 'Pause' })).toHaveFocus();
    expect(speech.spoken.at(-1)?.text).toBe('A gathering');
  });

  it('works on passage views, cancels audio on unmount and pagehide, and ignores stale speech callbacks', async () => {
    const user = userEvent.setup();
    const speech = installMockSpeechSynthesis([LOCAL_SAMANTHA]);

    const { unmount } = renderReadingPage(
      '/read/p1',
      'read',
      {
        context: 3,
        saved: false,
        reading: {
          passage: {
            id: 'p1',
            work_id: 'w1',
            title: 'The River and the Thread',
            attribution: 'Jane Doe',
            location: 'Page 12',
          },
          work: { id: 'w1', title: 'The River and the Thread' },
          next: 'p2',
          blocks: [
            { id: 'b1', kind: 'paragraph', selected: true, text: 'First passage sentence.' },
            { id: 'n1', kind: 'note', selected: false, text: 'Passage footnote.' },
            { id: 'b2', kind: 'paragraph', selected: false, text: 'Following body paragraph.' },
          ],
        },
      },
      <PassagePage />,
    );

    await user.click(screen.getByRole('button', { name: 'Read aloud' }));
    const firstUtterance = speech.spoken[0];
    expect(firstUtterance.text).toBe('First passage sentence.');

    // Body precedes passage note even when note appeared between paragraphs.
    act(() => {
      speech.finishLast();
    });
    expect(speech.spoken[1].text).toBe('Following body paragraph.');
    const secondUtterance = speech.spoken[1];

    // Stale callback from first utterance is ignored cleanly.
    act(() => {
      firstUtterance.onend?.(new Event('end'));
      firstUtterance.onerror?.({ error: 'synthesis-failed' });
    });
    expect(speech.spoken).toHaveLength(2);

    // pagehide and unmount cancel browser speech so ghost audio cannot leak.
    const cancelsBefore = speech.synth.cancel.mock.calls.length;
    fireEvent(window, new Event('pagehide'));
    expect(speech.synth.cancel.mock.calls.length).toBeGreaterThan(cancelsBefore);

    const cancelsBeforeUnmount = speech.synth.cancel.mock.calls.length;
    unmount();
    expect(speech.synth.cancel.mock.calls.length).toBeGreaterThan(cancelsBeforeUnmount);

    // Late callback after unmount does not trigger new speech.
    const speaksAfterUnmount = speech.synth.speak.mock.calls.length;
    secondUtterance.onend?.(new Event('end'));
    expect(speech.synth.speak.mock.calls.length).toBe(speaksAfterUnmount);
  });

  it('closes Read-aloud options on Escape and returns focus to the options toggle button', async () => {
    const user = userEvent.setup();
    installMockSpeechSynthesis([LOCAL_SAMANTHA]);

    renderReadingPage('/units/u1', 'unit', sampleUnitData(), <UnitPage />);
    const toggle = screen.getByRole('button', { name: 'Read-aloud options' });
    await user.click(toggle);
    expect(toggle).toHaveAttribute('aria-expanded', 'true');
    const rateSelect = screen.getByLabelText('Reading speed');
    rateSelect.focus();
    await user.keyboard('{Escape}');
    expect(toggle).toHaveAttribute('aria-expanded', 'false');
    expect(toggle).toHaveFocus();
  });

  it('clears active sentence on synthesis error so disabled skip buttons do not resume playback, and resets note override when returning to body paragraphs', async () => {
    const user = userEvent.setup();
    const speech = installMockSpeechSynthesis([LOCAL_SAMANTHA]);

    renderReadingPage('/units/u1', 'unit', sampleUnitData(), <UnitPage />);
    const region = screen.getByRole('region', { name: 'Read aloud' });
    const status = within(region).getByRole('status');

    // Synthesis error clears active state so clicking aria-disabled Next sentence does not start playback.
    await user.click(screen.getByRole('button', { name: 'Read aloud' }));
    const failingUtterance = speech.spoken[0];
    act(() => {
      failingUtterance.onerror?.({ error: 'synthesis-failed' });
    });
    expect(status).toHaveTextContent(/speech service reported an error/i);
    const nextButton = screen.getByRole('button', { name: 'Next sentence' });
    expect(nextButton).toHaveAttribute('aria-disabled', 'true');
    const callsBeforeSkip = speech.spoken.length;
    await user.click(nextButton);
    expect(speech.spoken.length).toBe(callsBeforeSkip);
    expect(status).toHaveTextContent('Start read-aloud first to skip between sentences.');

    // Uncheck "Include source notes", start directly from source note 1, then start from body paragraph 2:
    // returning to body paragraph 2 must finish at the body end without reading notes again.
    await user.click(screen.getByRole('button', { name: 'Read-aloud options' }));
    await user.click(screen.getByRole('checkbox', { name: /Include source notes/i }));
    await user.click(screen.getByRole('button', { name: 'Read from here — source note 1' }));
    expect(speech.spoken.at(-1)?.text).toBe('A source note clarifies the river.');

    await user.click(screen.getByRole('button', { name: 'Read from here — paragraph 2' }));
    expect(speech.spoken.at(-1)?.text).toBe('A second line continues quietly.');
    act(() => {
      speech.finishLast();
    });
    expect(status).toHaveTextContent(
      'End of reading unit: A gathering. Next reading unit available: Another chapter.',
    );
  });

  it('highlights and scrolls passage tables that carry both text and table_rows, avoids aria-pressed on the dynamic play/pause button, and does not re-scroll on pause', async () => {
    const user = userEvent.setup();
    installMockSpeechSynthesis([LOCAL_SAMANTHA]);

    const { container } = renderReadingPage(
      '/read/p-table',
      'read',
      {
        context: 1,
        saved: false,
        reading: {
          passage: { id: 'p-table', work_id: 'w1', title: 'Table Source', location: 'Page 4' },
          work: { id: 'w1', title: 'Table Source' },
          blocks: [
            {
              id: 't1',
              kind: 'table',
              selected: true,
              location: 'Page 4',
              text: 'Term | Meaning. Logos | Word.',
              table_rows: [
                [
                  { text: 'Term', is_header: true },
                  { text: 'Meaning', is_header: true },
                ],
                [{ text: 'Logos' }, { text: 'Word' }],
              ],
            },
          ],
        },
      },
      <PassagePage />,
    );

    const playButton = screen.getByRole('button', { name: 'Read aloud' });
    expect(playButton).not.toHaveAttribute('aria-pressed');
    await user.click(playButton);

    const pauseButton = screen.getByRole('button', { name: 'Pause' });
    expect(pauseButton).not.toHaveAttribute('aria-pressed');
    expect(pauseButton).toHaveAttribute('data-playing', 'true');
    expect(container.querySelector('.source-table-region')).toHaveAttribute(
      'data-read-aloud-active',
      'true',
    );
    const scrollsAfterStart = vi.mocked(Element.prototype.scrollIntoView).mock.calls.length;
    expect(scrollsAfterStart).toBeGreaterThanOrEqual(1);

    // Pausing must NOT yank the viewport back down by calling scrollIntoView again.
    await user.click(pauseButton);
    expect(vi.mocked(Element.prototype.scrollIntoView).mock.calls.length).toBe(scrollsAfterStart);

    // Resuming re-centres the active element cleanly.
    await user.click(screen.getByRole('button', { name: 'Resume' }));
    expect(vi.mocked(Element.prototype.scrollIntoView).mock.calls.length).toBe(
      scrollsAfterStart + 1,
    );
  });

  it('stops active or paused fallback cloud playback immediately when cloud voices are disabled', async () => {
    const user = userEvent.setup();
    const speech = installMockSpeechSynthesis([CLOUD_ARIA]);

    renderReadingPage('/units/u1', 'unit', sampleUnitData(), <UnitPage />);
    await user.click(screen.getByRole('button', { name: 'Read-aloud options' }));
    const cloudCheckbox = screen.getByRole('checkbox', { name: /Allow cloud voices/i });
    await user.click(cloudCheckbox);

    // Keep voice selector on default (""): fallback picks Cloud Aria since zero local voices exist.
    await user.click(screen.getByRole('button', { name: 'Read aloud' }));
    expect(speech.spoken).toHaveLength(1);
    expect(speech.spoken[0].voice?.localService).toBe(false);

    // Unchecking "Allow cloud voices" while playing stops playback immediately (zero new cloud speaks).
    const cancelsBefore = speech.synth.cancel.mock.calls.length;
    await user.click(cloudCheckbox);
    expect(speech.synth.cancel.mock.calls.length).toBeGreaterThan(cancelsBefore);
    expect(speech.spoken).toHaveLength(1);
    expect(screen.getByRole('button', { name: 'Read aloud' })).toBeVisible();

    // Same runtime-truth guard when paused on a fallback cloud voice: unchecking cancels paused utterance
    // so pressing Resume refuses instead of resuming the cloud utterance.
    await user.click(cloudCheckbox);
    await user.click(screen.getByRole('button', { name: 'Read aloud' }));
    expect(speech.spoken).toHaveLength(2);
    await user.click(screen.getByRole('button', { name: 'Pause' }));
    await user.click(cloudCheckbox);
    await user.click(screen.getByRole('button', { name: 'Resume' }));
    expect(speech.synth.resume).not.toHaveBeenCalled();
    expect(speech.spoken).toHaveLength(2);
  });

  it('handles synchronous onend during pause/resume and stops note playback on cross-tab includeNotes change', async () => {
    const user = userEvent.setup();
    const speech = installMockSpeechSynthesis([LOCAL_SAMANTHA]);

    renderReadingPage('/units/u1', 'unit', sampleUnitData(), <UnitPage />);
    const region = screen.getByRole('region', { name: 'Read aloud' });
    const status = within(region).getByRole('status');

    // Start on sentence 1, and simulate a browser firing onend synchronously inside pause().
    await user.click(screen.getByRole('button', { name: 'Read aloud' }));
    expect(speech.spoken).toHaveLength(1);
    speech.synth.pause.mockImplementationOnce(() => {
      speech.finishLast();
    });
    await user.click(screen.getByRole('button', { name: 'Pause' }));
    expect(speech.spoken).toHaveLength(1);
    expect(status).toHaveTextContent('Read-aloud paused at sentence 1 of 6.');

    // Jump to the final sentence (note), pause, then simulate synchronous onend inside resume():
    // must transition cleanly to unit-ended without being overwritten by "Read-aloud resumed".
    await user.click(screen.getByRole('button', { name: 'Read from here — source note 1' }));
    const noteCalls = speech.spoken.length;
    await user.click(screen.getByRole('button', { name: 'Pause' }));
    speech.synth.resume.mockImplementationOnce(() => {
      speech.finishLast();
    });
    await user.click(screen.getByRole('button', { name: 'Resume' }));
    expect(speech.spoken).toHaveLength(noteCalls);
    expect(status).toHaveTextContent(
      'End of reading unit: A gathering. Next reading unit available: Another chapter.',
    );

    // Cross-tab storage event excluding notes while playing inside a note stops playback cleanly.
    await user.click(screen.getByRole('button', { name: 'Read from here — source note 1' }));
    const cancelsBeforeStorage = speech.synth.cancel.mock.calls.length;
    act(() => {
      localStorage.setItem(
        READ_ALOUD_STORAGE_KEY,
        JSON.stringify({ rate: 1, voiceURI: '', allowCloudVoices: false, includeNotes: false }),
      );
      window.dispatchEvent(new StorageEvent('storage', { key: READ_ALOUD_STORAGE_KEY }));
    });
    expect(speech.synth.cancel.mock.calls.length).toBeGreaterThan(cancelsBeforeStorage);
    expect(screen.getByRole('button', { name: 'Read aloud' })).toBeVisible();
  });

  it('fails closed when speechSynthesis.getVoices() is empty and recovers after voiceschanged supplies a local voice', async () => {
    const user = userEvent.setup();
    const speech = installMockSpeechSynthesis([]);

    // Unrestricted source with empty voice list refuses speak().
    const { unmount } = renderReadingPage('/units/u1', 'unit', sampleUnitData(), <UnitPage />);
    const status = within(screen.getByRole('region', { name: 'Read aloud' })).getByRole('status');
    await user.click(screen.getByRole('button', { name: 'Read aloud' }));
    expect(speech.synth.speak).not.toHaveBeenCalled();
    expect(status).toHaveTextContent('No speech voices are available in this browser yet.');
    unmount();

    // Local-only source with empty voice list refuses speak(), then recovers cleanly after voiceschanged.
    renderReadingPage(
      '/units/u1',
      'unit',
      sampleUnitData({
        work: {
          id: 'w1',
          title: 'Licensed Library Resource',
          ai_processing_permission: { permission: 'local_only', is_local_only: true },
        },
      }),
      <UnitPage />,
    );
    const restrictedStatus = within(screen.getByRole('region', { name: 'Read aloud' })).getByRole(
      'status',
    );
    await user.click(screen.getByRole('button', { name: 'Read aloud' }));
    expect(speech.synth.speak).not.toHaveBeenCalled();
    expect(restrictedStatus).toHaveTextContent(
      'No local system voices are available on this device. Cloud voices are disabled for this local-only source.',
    );

    act(() => {
      speech.setVoices([LOCAL_SAMANTHA]);
    });
    await user.click(screen.getByRole('button', { name: 'Read aloud' }));
    expect(speech.synth.speak).toHaveBeenCalledTimes(1);
    expect(speech.spoken[0].voice?.localService).toBe(true);
    expect(speech.spoken[0].voice?.voiceURI).toBe(LOCAL_SAMANTHA.voiceURI);
  });

  it('fails closed to local voices only when reading payloads omit ai_processing_permission', async () => {
    const user = userEvent.setup();
    installMockSpeechSynthesis([CLOUD_ARIA, LOCAL_SAMANTHA]);

    renderReadingPage(
      '/units/u1',
      'unit',
      sampleUnitData({
        work: { id: 'w1', title: 'Unconfirmed Permission Source' },
      }),
      <UnitPage />,
    );

    expect(screen.getByText('Local voices only')).toBeVisible();
    await user.click(screen.getByRole('button', { name: 'Read-aloud options' }));
    const cloudCheckbox = screen.getByRole('checkbox', { name: /Allow cloud voices/i });
    expect(cloudCheckbox).toBeDisabled();
    expect(cloudCheckbox).not.toBeChecked();
    expect(
      screen.getByText(/Source AI processing permission is not confirmed as allowing external/i),
    ).toBeVisible();
  });

  it('unpauses native speechSynthesis when starting replacement utterances after pause-skip or pause-stop', async () => {
    const user = userEvent.setup();
    const speech = installMockSpeechSynthesis([LOCAL_SAMANTHA]);

    renderReadingPage('/units/u1', 'unit', sampleUnitData(), <UnitPage />);

    // Pause -> Next sentence -> Resume: cancel() leaves synth.paused=true, so speakIndex() must unpause.
    await user.click(screen.getByRole('button', { name: 'Read aloud' }));
    expect(speech.started.at(-1)?.text).toBe('A gathering');

    await user.click(screen.getByRole('button', { name: 'Pause' }));
    expect(speech.synth.paused).toBe(true);

    await user.click(screen.getByRole('button', { name: 'Next sentence' }));
    expect(speech.synth.paused).toBe(true);

    await user.click(screen.getByRole('button', { name: 'Resume' }));
    expect(speech.synth.paused).toBe(false);
    expect(speech.started.at(-1)?.text).toBe('Copper birds gather beside the river.');

    // Pause -> Stop -> Read aloud: replacement utterance must actually start speaking.
    await user.click(screen.getByRole('button', { name: 'Pause' }));
    expect(speech.synth.paused).toBe(true);

    await user.click(screen.getByRole('button', { name: 'Stop' }));
    await user.click(screen.getByRole('button', { name: 'Read aloud' }));
    expect(speech.synth.paused).toBe(false);
    expect(speech.started.at(-1)?.text).toBe('A gathering');
  });

  it('clears active UI state on pagehide and reconciles stale state on pageshow without auto-restarting', async () => {
    const user = userEvent.setup();
    const speech = installMockSpeechSynthesis([LOCAL_SAMANTHA]);

    const { container } = renderReadingPage('/units/u1', 'unit', sampleUnitData(), <UnitPage />);
    const status = within(screen.getByRole('region', { name: 'Read aloud' })).getByRole('status');

    await user.click(screen.getByRole('button', { name: 'Read aloud' }));
    expect(screen.getByRole('button', { name: 'Pause' })).toBeVisible();
    expect(container.querySelector('[data-read-aloud-active="true"]')).toHaveTextContent(
      'A gathering',
    );

    // pagehide cancels speech AND resets active playback state for bfcache restoration.
    const spokenBeforeHide = speech.spoken.length;
    fireEvent(window, new Event('pagehide'));
    expect(screen.getByRole('button', { name: 'Read aloud' })).toBeVisible();
    expect(container.querySelector('[data-read-aloud-active="true"]')).toBeNull();
    expect(status).toHaveTextContent('');

    // pageshow must never auto-restart speech.
    fireEvent(window, new Event('pageshow'));
    expect(speech.spoken).toHaveLength(spokenBeforeHide);
    expect(screen.getByRole('button', { name: 'Read aloud' })).toBeVisible();

    // If speech stopped externally before pageshow while UI still showed playing, pageshow reconciles cleanly.
    await user.click(screen.getByRole('button', { name: 'Read aloud' }));
    expect(screen.getByRole('button', { name: 'Pause' })).toBeVisible();
    speech.synth.cancel();
    fireEvent(window, new Event('pageshow'));
    expect(screen.getByRole('button', { name: 'Read aloud' })).toBeVisible();
    expect(container.querySelector('[data-read-aloud-active="true"]')).toBeNull();
  });

  it('never queues cloud speech when an in-flight cloud utterance ends during the commit that makes the source local-only', async () => {
    const user = userEvent.setup();
    localStorage.setItem(
      READ_ALOUD_STORAGE_KEY,
      JSON.stringify({
        rate: 1,
        voiceURI: CLOUD_ARIA.voiceURI,
        allowCloudVoices: true,
        includeNotes: true,
      }),
    );
    const speech = installMockSpeechSynthesis([CLOUD_ARIA, LOCAL_SAMANTHA]);
    let raceFired = false;
    let endInFlightCloudUtterance: () => void = () => undefined;

    // Sibling rendered after the reading page: its layout effect runs in the same commit, after the
    // reader's layout effects but before any passive effects, mimicking a speech `onend` that lands
    // between commit and passive-effect flush.
    function CommitRaceProbe() {
      const { data } = useQuery<{ data?: { reading?: { work?: Record<string, unknown> } } }>({
        queryKey: pageKey('/units/u1'),
        queryFn: () => new Promise<never>(() => undefined),
      });
      const reading = data?.data?.reading;
      const permission = (reading?.work?.ai_processing_permission as { permission?: string })
        ?.permission;
      const fired = useRef(false);
      useLayoutEffect(() => {
        if (permission === 'local_only' && !fired.current) {
          fired.current = true;
          raceFired = true;
          endInFlightCloudUtterance();
        }
      }, [permission]);
      return null;
    }

    const { client } = renderReadingPage(
      '/units/u1',
      'unit',
      sampleUnitData(),
      <>
        <UnitPage />
        <CommitRaceProbe />
      </>,
    );

    await user.click(screen.getByRole('button', { name: 'Read aloud' }));
    expect(speech.spoken).toHaveLength(1);
    const cloudUtterance = speech.spoken[0];
    expect(cloudUtterance.voice?.localService).toBe(false);
    endInFlightCloudUtterance = () => cloudUtterance.onend?.(new Event('end'));

    await act(async () => {
      client.setQueryData(pageKey('/units/u1'), {
        page: 'unit',
        title: 'Synthetic Reading',
        nav: 'books',
        data: sampleUnitData({
          work: {
            id: 'w1',
            title: 'The River and the Thread',
            ai_processing_permission: {
              permission: 'local_only',
              is_local_only: true,
              reason: 'Synthetic license now restricts external services.',
            },
          },
        }),
      });
    });

    expect(await screen.findByText('Local voices only')).toBeVisible();
    expect(raceFired).toBe(true);
    // The stale cloud utterance's onend must not queue any further speech, cloud or otherwise.
    expect(speech.spoken).toHaveLength(1);
    expect(speech.spoken.every((u) => u === cloudUtterance || u.voice?.localService)).toBe(true);
    expect(screen.getByRole('button', { name: 'Read aloud' })).toBeVisible();
    expect(
      within(screen.getByRole('region', { name: 'Read aloud' })).getByRole('status'),
    ).toHaveTextContent(
      'Read-aloud stopped because cloud voices are disabled for this local-only source.',
    );
  });

  it('stops playback cleanly if page blocks change under the same readingKey mid-playback', async () => {
    const user = userEvent.setup();
    const speech = installMockSpeechSynthesis([LOCAL_SAMANTHA]);

    const { container, client } = renderReadingPage(
      '/units/u1',
      'unit',
      sampleUnitData(),
      <UnitPage />,
    );
    const status = within(screen.getByRole('region', { name: 'Read aloud' })).getByRole('status');

    await user.click(screen.getByRole('button', { name: 'Read aloud' }));
    const oldUtterance = speech.spoken[0];
    expect(oldUtterance.text).toBe('A gathering');

    const cancelsBefore = speech.synth.cancel.mock.calls.length;
    await act(async () => {
      client.setQueryData(pageKey('/units/u1'), {
        page: 'unit',
        title: 'Synthetic Reading',
        nav: 'books',
        data: sampleUnitData({
          blocks: [
            { id: 'h1', kind: 'heading', role: 'body', text: 'A gathering revised' },
            { id: 'p1', kind: 'paragraph', role: 'body', text: 'Updated passage wording.' },
          ],
        }),
      });
    });

    expect(await screen.findByText('Updated passage wording.')).toBeVisible();
    expect(speech.synth.cancel.mock.calls.length).toBeGreaterThan(cancelsBefore);
    expect(screen.getByRole('button', { name: 'Read aloud' })).toBeVisible();
    expect(container.querySelector('[data-read-aloud-active="true"]')).toBeNull();
    expect(status).toHaveTextContent('Read-aloud stopped because the page text updated.');

    // Late onend from the replaced utterance must be ignored without repeating or advancing.
    const spokenCount = speech.spoken.length;
    act(() => {
      oldUtterance.onend?.(new Event('end'));
    });
    expect(speech.spoken).toHaveLength(spokenCount);
  });

  it('re-announces repeated identical boundary messages across commits and cancels pending restores on newer feedback', () => {
    vi.useFakeTimers();
    try {
      installMockSpeechSynthesis([LOCAL_SAMANTHA]);
      renderReadingPage('/units/u1', 'unit', sampleUnitData(), <UnitPage />);
      const status = within(screen.getByRole('region', { name: 'Read aloud' })).getByRole('status');

      fireEvent.click(screen.getByRole('button', { name: 'Read aloud' }));
      const prevSentenceButton = screen.getByRole('button', { name: 'Previous sentence' });
      const nextSentenceButton = screen.getByRole('button', { name: 'Next sentence' });

      // First boundary press announces immediately.
      fireEvent.click(prevSentenceButton);
      expect(status).toHaveTextContent('Already at the first sentence.');

      // Second identical press clears synchronously, then restores on the next timer tick.
      fireEvent.click(prevSentenceButton);
      expect(status).toHaveTextContent('');
      act(() => {
        vi.runAllTimers();
      });
      expect(status).toHaveTextContent('Already at the first sentence.');

      // A superseding announcement before the timer fires cancels the pending restore cleanly.
      fireEvent.click(prevSentenceButton);
      expect(status).toHaveTextContent('');
      fireEvent.click(nextSentenceButton);
      expect(status).toHaveTextContent('Skipped to paragraph 1, sentence 2 of 6.');
      act(() => {
        vi.runAllTimers();
      });
      expect(status).toHaveTextContent('Skipped to paragraph 1, sentence 2 of 6.');
    } finally {
      vi.useRealTimers();
    }
  });

  it('preserves focus when keyboard shortcuts dismiss the reading boundary without hijacking external focus', async () => {
    const user = userEvent.setup();
    const speech = installMockSpeechSynthesis([LOCAL_SAMANTHA]);

    renderReadingPage(
      '/units/u1',
      'unit',
      sampleUnitData({
        blocks: [{ id: 'p1', kind: 'paragraph', role: 'body', text: 'Single closing sentence.' }],
      }),
      <UnitPage />,
    );

    const reachBoundary = async () => {
      await user.click(screen.getByRole('button', { name: 'Read aloud' }));
      act(() => {
        speech.finishLast();
      });
      return screen.getByRole('link', { name: 'Open next unit: Another chapter' });
    };

    // Focus inside boundary + Alt+Shift+P restarts and moves focus safely to Pause.
    const nextLink1 = await reachBoundary();
    nextLink1.focus();
    expect(nextLink1).toHaveFocus();
    fireEvent.keyDown(window, { altKey: true, shiftKey: true, code: 'KeyP', key: 'P' });
    expect(screen.getByRole('button', { name: 'Pause' })).toHaveFocus();

    // Reach boundary again: focus inside boundary + Alt+Shift+S stops and moves focus to Read aloud.
    act(() => {
      speech.finishLast();
    });
    const nextLink2 = screen.getByRole('link', { name: 'Open next unit: Another chapter' });
    nextLink2.focus();
    fireEvent.keyDown(window, { altKey: true, shiftKey: true, code: 'KeyS', key: 'S' });
    expect(screen.getByRole('button', { name: 'Read aloud' })).toHaveFocus();

    // Focus OUTSIDE the boundary + Alt+Shift+P dismisses boundary without stealing focus.
    await reachBoundary();
    const displayOptions = screen.getByRole('button', { name: 'Display options' });
    displayOptions.focus();
    expect(displayOptions).toHaveFocus();
    fireEvent.keyDown(window, { altKey: true, shiftKey: true, code: 'KeyP', key: 'P' });
    expect(screen.getByRole('button', { name: 'Pause' })).toBeVisible();
    expect(displayOptions).toHaveFocus();
  });
});
