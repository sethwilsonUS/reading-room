import {
  useCallback,
  useEffect,
  useId,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type RefObject,
} from 'react';
import { Link } from 'react-router-dom';
import {
  READ_ALOUD_RATES,
  READ_ALOUD_STORAGE_KEY,
  buildReadAloudQueue,
  loadReadAloudPreferences,
  matchReadAloudShortcut,
  nextParagraphSentenceIndex,
  parseReadAloudRate,
  partitionVoices,
  prefersReducedMotion,
  rateLabel,
  resolveSpeechVoice,
  saveReadAloudPreferences,
  type ReadAloudPreferences,
  type ReadAloudQueue,
  type ReadAloudSentence,
} from '../readAloud';

export type ReadAloudStatus = 'idle' | 'playing' | 'paused' | 'ended' | 'unsupported' | 'error';

export interface ReadAloudBoundary {
  mode: 'unit' | 'passage';
  currentTitle: string;
  continueHref?: string;
  continueLabel?: string;
  nextHref?: string;
  nextLabel?: string;
  bookHref?: string;
}

export interface ActiveSentenceHighlight {
  blockId: string;
  start: number;
  end: number;
  isTableFallback?: boolean;
}

export interface UseReadAloudOptions {
  readingKey: string;
  blocks: unknown;
  mode: 'unit' | 'passage';
  isLocalOnly: boolean;
  localOnlyReason?: string;
  boundary: ReadAloudBoundary;
  containerRef: RefObject<HTMLElement | null>;
}

export interface ReadAloudController {
  status: ReadAloudStatus;
  announcement: string;
  queue: ReadAloudQueue;
  activeSentence: ReadAloudSentence | null;
  activeHighlight: ActiveSentenceHighlight | null;
  activeBlockId: string | null;
  blockTriggerLabels: Map<string, string>;
  preferences: ReadAloudPreferences;
  preferencesSaved: boolean;
  isLocalOnly: boolean;
  localOnlyReason: string;
  voices: SpeechSynthesisVoice[];
  activeVoiceName: string;
  activeVoiceIsLocal: boolean | null;
  boundary: ReadAloudBoundary;
  speechSupported: boolean;
  startFromStart: () => void;
  startFromBlock: (blockId: string) => void;
  togglePlayPause: () => void;
  pause: () => void;
  resume: () => void;
  stop: () => void;
  skipSentence: (direction: -1 | 1) => void;
  skipParagraph: (direction: -1 | 1) => void;
  setRate: (rawRate: string) => void;
  setVoiceURI: (uri: string) => void;
  setAllowCloudVoices: (allowed: boolean) => void;
  setIncludeNotes: (include: boolean) => void;
}

function hasSpeechSynthesis(): boolean {
  return (
    typeof window !== 'undefined' &&
    typeof window.speechSynthesis !== 'undefined' &&
    typeof window.speechSynthesis.speak === 'function' &&
    typeof window.speechSynthesis.cancel === 'function' &&
    typeof SpeechSynthesisUtterance !== 'undefined'
  );
}

function readBrowserVoices(): SpeechSynthesisVoice[] {
  if (!hasSpeechSynthesis() || typeof window.speechSynthesis.getVoices !== 'function') {
    return [];
  }
  try {
    return Array.from(window.speechSynthesis.getVoices());
  } catch {
    return [];
  }
}

function sameVoiceList(
  a: readonly SpeechSynthesisVoice[],
  b: readonly SpeechSynthesisVoice[],
): boolean {
  if (a.length !== b.length) return false;
  for (let i = 0; i < a.length; i += 1) {
    if (
      a[i].voiceURI !== b[i].voiceURI ||
      a[i].localService !== b[i].localService ||
      a[i].name !== b[i].name
    ) {
      return false;
    }
  }
  return true;
}

function cancelBrowserSpeech(): void {
  if (!hasSpeechSynthesis()) return;
  try {
    window.speechSynthesis.cancel();
  } catch {
    /* Cleanup should never throw during navigation or unmount. */
  }
}

function unpauseBrowserSpeech(): void {
  if (!hasSpeechSynthesis()) return;
  try {
    if (window.speechSynthesis.paused && typeof window.speechSynthesis.resume === 'function') {
      window.speechSynthesis.resume();
    }
  } catch {
    /* Ignore browser-specific resume errors on an empty queue. */
  }
}

function boundaryAnnouncement(boundary: ReadAloudBoundary): string {
  if (boundary.continueHref && boundary.continueLabel) {
    return boundary.mode === 'unit'
      ? `Finished reading this page of the reading unit. ${boundary.continueLabel} is available below.`
      : `Finished reading this passage excerpt. ${boundary.continueLabel} is available below.`;
  }
  if (boundary.nextHref && boundary.nextLabel) {
    return boundary.mode === 'unit'
      ? `End of reading unit: ${boundary.currentTitle}. Next reading unit available: ${boundary.nextLabel}.`
      : `Finished reading this passage view. Next passage available.`;
  }
  return boundary.mode === 'unit'
    ? `End of reading unit: ${boundary.currentTitle}. No following reading unit in this book.`
    : 'Finished reading this passage view.';
}

export function useReadAloud({
  readingKey,
  blocks,
  mode,
  isLocalOnly,
  localOnlyReason = '',
  boundary,
  containerRef,
}: UseReadAloudOptions): ReadAloudController {
  const speechSupported = hasSpeechSynthesis();
  const initialPrefs = useMemo(() => loadReadAloudPreferences(), []);
  const [preferences, setPreferences] = useState<ReadAloudPreferences>(initialPrefs.preferences);
  const [preferencesSaved, setPreferencesSaved] = useState<boolean>(initialPrefs.saved);
  const [includeNotesOverride, setIncludeNotesOverride] = useState<boolean>(false);
  const [voices, setVoices] = useState<SpeechSynthesisVoice[]>(() => readBrowserVoices());
  const [status, setStatus] = useState<ReadAloudStatus>(speechSupported ? 'idle' : 'unsupported');
  const [activeIndex, setActiveIndex] = useState<number | null>(null);
  const [announcement, setAnnouncement] = useState<string>('');
  const [scrollTick, setScrollTick] = useState<number>(0);

  const effectiveIncludeNotes = preferences.includeNotes || includeNotesOverride;
  const fullQueue = useMemo(
    () => buildReadAloudQueue({ blocks, mode, includeNotes: true }),
    [blocks, mode],
  );
  const bodyOnlyQueue = useMemo(
    () => buildReadAloudQueue({ blocks, mode, includeNotes: false }),
    [blocks, mode],
  );
  const queue = effectiveIncludeNotes ? fullQueue : bodyOnlyQueue;
  const fullQueueSignature = useMemo(
    () =>
      fullQueue.sentences
        .map((s) => `${s.blockId}\u001f${s.charStart}\u001f${s.charEnd}\u001f${s.text}`)
        .join('\u001e'),
    [fullQueue],
  );

  const blockTriggerLabels = useMemo(() => {
    const labels = new Map<string, string>();
    for (const meta of fullQueue.blocks) {
      labels.set(meta.blockId, meta.triggerLabel);
    }
    return labels;
  }, [fullQueue]);

  // Synchronous refs keep speech callbacks and keyboard handlers free of stale closures.
  const utteranceTokenRef = useRef<number>(0);
  const statusRef = useRef<ReadAloudStatus>(status);
  const activeIndexRef = useRef<number | null>(activeIndex);
  const includeNotesOverrideRef = useRef<boolean>(includeNotesOverride);
  const pausedViaCancelRef = useRef<boolean>(false);
  const activeUtteranceRef = useRef<SpeechSynthesisUtterance | null>(null);
  const queueRef = useRef<ReadAloudQueue>(queue);
  const fullQueueRef = useRef<ReadAloudQueue>(fullQueue);
  const bodyOnlyQueueRef = useRef<ReadAloudQueue>(bodyOnlyQueue);
  const fullQueueSignatureRef = useRef<string>(fullQueueSignature);
  const preferencesRef = useRef<ReadAloudPreferences>(preferences);
  const voicesRef = useRef<SpeechSynthesisVoice[]>(voices);
  const isLocalOnlyRef = useRef<boolean>(isLocalOnly);
  const boundaryRef = useRef<ReadAloudBoundary>(boundary);
  const readingKeyRef = useRef<string>(readingKey);
  const lastAnnouncementRef = useRef<string>('');
  const announceTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  const clearPendingAnnouncementTimer = useCallback(() => {
    if (announceTimerRef.current !== null) {
      clearTimeout(announceTimerRef.current);
      announceTimerRef.current = null;
    }
  }, []);

  const announce = useCallback(
    (message: string) => {
      clearPendingAnnouncementTimer();
      if (!message) {
        lastAnnouncementRef.current = '';
        setAnnouncement('');
        return;
      }
      if (message === lastAnnouncementRef.current) {
        // Clear and restore across separate DOM commits so screen readers re-announce identical boundary feedback.
        setAnnouncement('');
        announceTimerRef.current = setTimeout(() => {
          announceTimerRef.current = null;
          setAnnouncement(message);
        }, 0);
        return;
      }
      lastAnnouncementRef.current = message;
      setAnnouncement(message);
    },
    [clearPendingAnnouncementTimer],
  );

  useEffect(() => {
    statusRef.current = status;
  }, [status]);
  useEffect(() => {
    activeIndexRef.current = activeIndex;
  }, [activeIndex]);
  useEffect(() => {
    includeNotesOverrideRef.current = includeNotesOverride;
  }, [includeNotesOverride]);
  useEffect(() => {
    queueRef.current = queue;
  }, [queue]);
  useEffect(() => {
    fullQueueRef.current = fullQueue;
  }, [fullQueue]);
  useEffect(() => {
    bodyOnlyQueueRef.current = bodyOnlyQueue;
  }, [bodyOnlyQueue]);
  useEffect(() => {
    preferencesRef.current = preferences;
  }, [preferences]);
  useEffect(() => {
    voicesRef.current = voices;
  }, [voices]);
  useEffect(() => {
    boundaryRef.current = boundary;
  }, [boundary]);

  // Subscribe to async browser voice loading (`voiceschanged`).
  useEffect(() => {
    if (!hasSpeechSynthesis()) return;
    const synth = window.speechSynthesis;
    const refreshVoices = () => {
      const next = readBrowserVoices();
      voicesRef.current = next;
      setVoices(next);
    };
    refreshVoices();
    if (typeof synth.addEventListener === 'function') {
      synth.addEventListener('voiceschanged', refreshVoices);
      return () => synth.removeEventListener('voiceschanged', refreshVoices);
    }
    return undefined;
  }, []);

  // Sync the local-only guard and stop any non-local voice in a layout effect, which runs during the
  // commit before the browser can deliver another speech event. A passive effect would leave a gap in
  // which an in-flight cloud utterance's `onend` could queue more cloud speech (Invariant 5).
  useLayoutEffect(() => {
    isLocalOnlyRef.current = isLocalOnly;
    if (!isLocalOnly) return;
    const currentVoice = activeUtteranceRef.current?.voice;
    if (
      (statusRef.current === 'playing' || statusRef.current === 'paused') &&
      currentVoice &&
      currentVoice.localService !== true
    ) {
      utteranceTokenRef.current += 1;
      cancelBrowserSpeech();
      activeUtteranceRef.current = null;
      pausedViaCancelRef.current = false;
      statusRef.current = 'idle';
      activeIndexRef.current = null;
      setStatus('idle');
      setActiveIndex(null);
      announce('Read-aloud stopped because cloud voices are disabled for this local-only source.');
    }
  }, [announce, isLocalOnly]);

  // Reset cleanly on reading route/cursor/passage change so ghost audio or stale status never leaks.
  useEffect(() => {
    if (readingKeyRef.current === readingKey) return;
    readingKeyRef.current = readingKey;
    fullQueueSignatureRef.current = fullQueueSignature;
    utteranceTokenRef.current += 1;
    cancelBrowserSpeech();
    activeUtteranceRef.current = null;
    pausedViaCancelRef.current = false;
    const nextStatus: ReadAloudStatus = hasSpeechSynthesis() ? 'idle' : 'unsupported';
    statusRef.current = nextStatus;
    activeIndexRef.current = null;
    setStatus(nextStatus);
    setActiveIndex(null);
    includeNotesOverrideRef.current = false;
    setIncludeNotesOverride(false);
    announce('');
  }, [announce, fullQueueSignature, readingKey]);

  // Stop cleanly if page text/blocks change under the same readingKey while active, avoiding drift or repeats.
  useEffect(() => {
    if (fullQueueSignatureRef.current === fullQueueSignature) return;
    fullQueueSignatureRef.current = fullQueueSignature;
    if (
      statusRef.current === 'playing' ||
      statusRef.current === 'paused' ||
      statusRef.current === 'ended'
    ) {
      const wasActive = statusRef.current === 'playing' || statusRef.current === 'paused';
      utteranceTokenRef.current += 1;
      cancelBrowserSpeech();
      activeUtteranceRef.current = null;
      pausedViaCancelRef.current = false;
      includeNotesOverrideRef.current = false;
      const nextStatus: ReadAloudStatus = hasSpeechSynthesis() ? 'idle' : 'unsupported';
      statusRef.current = nextStatus;
      activeIndexRef.current = null;
      setStatus(nextStatus);
      setActiveIndex(null);
      setIncludeNotesOverride(false);
      announce(wasActive ? 'Read-aloud stopped because the page text updated.' : '');
    }
  }, [announce, fullQueueSignature]);

  // Cancel speech synthesis on unmount or browser pagehide (clearing bfcache state),
  // reconcile on pageshow without auto-restarting, and sync cross-tab preference edits.
  useEffect(() => {
    const cancelWithoutState = () => {
      clearPendingAnnouncementTimer();
      utteranceTokenRef.current += 1;
      cancelBrowserSpeech();
      activeUtteranceRef.current = null;
      pausedViaCancelRef.current = false;
    };
    const resetActiveState = () => {
      cancelWithoutState();
      includeNotesOverrideRef.current = false;
      const nextStatus: ReadAloudStatus = hasSpeechSynthesis() ? 'idle' : 'unsupported';
      statusRef.current = nextStatus;
      activeIndexRef.current = null;
      setStatus(nextStatus);
      setActiveIndex(null);
      setIncludeNotesOverride(false);
      announce('');
    };
    const handlePageHide = () => {
      if (
        statusRef.current === 'playing' ||
        statusRef.current === 'paused' ||
        statusRef.current === 'ended'
      ) {
        resetActiveState();
      } else {
        cancelWithoutState();
      }
    };
    const handlePageShow = () => {
      if (
        (statusRef.current === 'playing' || statusRef.current === 'paused') &&
        (!hasSpeechSynthesis() ||
          (!window.speechSynthesis.speaking && !window.speechSynthesis.paused))
      ) {
        resetActiveState();
      }
    };
    const handleStorage = (event: StorageEvent) => {
      if (event.key !== null && event.key !== READ_ALOUD_STORAGE_KEY) return;
      const previousVoiceURI = preferencesRef.current.voiceURI;
      const loaded = loadReadAloudPreferences();
      preferencesRef.current = loaded.preferences;
      setPreferences(loaded.preferences);
      setPreferencesSaved(loaded.saved);
      if (loaded.preferences.includeNotes) {
        includeNotesOverrideRef.current = false;
        setIncludeNotesOverride(false);
        queueRef.current = fullQueueRef.current;
      } else if (!includeNotesOverrideRef.current) {
        queueRef.current = bodyOnlyQueueRef.current;
      }
      const isPlayingOrPaused = statusRef.current === 'playing' || statusRef.current === 'paused';
      const activeVoice = activeUtteranceRef.current?.voice;
      const savedVoice = previousVoiceURI
        ? readBrowserVoices().find((voice) => voice.voiceURI === previousVoiceURI)
        : undefined;
      const usingCloudVoice = Boolean(
        (activeVoice && activeVoice.localService !== true) ||
        (savedVoice && savedVoice.localService !== true),
      );
      if (!loaded.preferences.allowCloudVoices && isPlayingOrPaused && usingCloudVoice) {
        resetActiveState();
        return;
      }
      const currentSentence =
        activeIndexRef.current !== null
          ? fullQueueRef.current.sentences[activeIndexRef.current]
          : null;
      if (
        !loaded.preferences.includeNotes &&
        !includeNotesOverrideRef.current &&
        isPlayingOrPaused &&
        currentSentence?.blockRole === 'note'
      ) {
        resetActiveState();
        return;
      }
      if (statusRef.current === 'idle') {
        announce('');
      }
    };
    window.addEventListener('pagehide', handlePageHide);
    window.addEventListener('pageshow', handlePageShow);
    window.addEventListener('storage', handleStorage);
    return () => {
      window.removeEventListener('pagehide', handlePageHide);
      window.removeEventListener('pageshow', handlePageShow);
      window.removeEventListener('storage', handleStorage);
      cancelWithoutState();
    };
  }, [announce, clearPendingAnnouncementTimer]);

  // Scroll the active sentence near vertical centre on explicit navigation/advancement (not on pause),
  // respecting prefers-reduced-motion live.
  useEffect(() => {
    if (scrollTick === 0) return;
    if (
      activeIndexRef.current === null ||
      (statusRef.current !== 'playing' && statusRef.current !== 'paused')
    ) {
      return;
    }
    const root = containerRef.current;
    if (!root) return;
    const target = root.querySelector<HTMLElement>('[data-read-aloud-active="true"]');
    if (!target || typeof target.scrollIntoView !== 'function') return;
    const behavior: ScrollBehavior = prefersReducedMotion() ? 'auto' : 'smooth';
    target.scrollIntoView({ block: 'center', inline: 'nearest', behavior });
  }, [containerRef, scrollTick]);

  const speakIndex = useCallback(
    (
      index: number,
      options?: {
        queueOverride?: ReadAloudQueue;
        prefsOverride?: ReadAloudPreferences;
        customAnnouncement?: string;
        announce?: boolean;
      },
    ) => {
      if (!hasSpeechSynthesis()) {
        statusRef.current = 'unsupported';
        activeIndexRef.current = null;
        setStatus('unsupported');
        setActiveIndex(null);
        announce('Read-aloud is not available in this browser.');
        return;
      }

      const activeQueue = options?.queueOverride ?? queueRef.current;
      const target = activeQueue.sentences[index];
      if (!target) {
        utteranceTokenRef.current += 1;
        cancelBrowserSpeech();
        activeUtteranceRef.current = null;
        pausedViaCancelRef.current = false;
        statusRef.current = 'idle';
        activeIndexRef.current = null;
        setStatus('idle');
        setActiveIndex(null);
        announce('No readable text is available on this page.');
        return;
      }

      const freshVoices = readBrowserVoices();
      if (!sameVoiceList(freshVoices, voicesRef.current)) {
        voicesRef.current = freshVoices;
        setVoices(freshVoices);
      }

      const activePrefs = options?.prefsOverride ?? preferencesRef.current;
      const localOnly = isLocalOnlyRef.current;
      const resolution = resolveSpeechVoice({
        voices: freshVoices,
        preferredVoiceURI: activePrefs.voiceURI,
        allowCloudVoices: activePrefs.allowCloudVoices,
        isLocalOnly: localOnly,
      });

      if (!resolution.ok) {
        utteranceTokenRef.current += 1;
        cancelBrowserSpeech();
        activeUtteranceRef.current = null;
        pausedViaCancelRef.current = false;
        statusRef.current = 'error';
        activeIndexRef.current = null;
        setStatus('error');
        setActiveIndex(null);
        announce(resolution.message);
        return;
      }

      // Defense-in-depth Invariant 5 check right before speech synthesis invocation.
      if (localOnly && resolution.voice.localService !== true) {
        utteranceTokenRef.current += 1;
        cancelBrowserSpeech();
        activeUtteranceRef.current = null;
        statusRef.current = 'error';
        activeIndexRef.current = null;
        setStatus('error');
        setActiveIndex(null);
        announce(
          'Cloud voices are disabled for this local-only source. No audio was sent off this device.',
        );
        return;
      }

      utteranceTokenRef.current += 1;
      const token = utteranceTokenRef.current;
      cancelBrowserSpeech();
      // Web Speech API cancel() does not clear native paused state; unpause so replacement speech starts.
      unpauseBrowserSpeech();
      pausedViaCancelRef.current = false;

      const utterance = new SpeechSynthesisUtterance(target.text);
      utterance.voice = resolution.voice;
      utterance.lang = resolution.voice.lang || 'en';
      utterance.rate = activePrefs.rate;

      utterance.onend = () => {
        if (token !== utteranceTokenRef.current) return;
        if (statusRef.current === 'paused') {
          activeUtteranceRef.current = null;
          pausedViaCancelRef.current = true;
          return;
        }
        const nextIndex = index + 1;
        const currentQueue = queueRef.current;
        if (nextIndex < currentQueue.sentences.length) {
          speakIndex(nextIndex, { announce: false });
        } else {
          activeUtteranceRef.current = null;
          pausedViaCancelRef.current = false;
          statusRef.current = 'ended';
          activeIndexRef.current = null;
          setStatus('ended');
          setActiveIndex(null);
          announce(boundaryAnnouncement(boundaryRef.current));
        }
      };

      utterance.onerror = (event) => {
        if (token !== utteranceTokenRef.current) return;
        if (event.error === 'canceled' || event.error === 'interrupted') return;
        activeUtteranceRef.current = null;
        pausedViaCancelRef.current = false;
        statusRef.current = 'error';
        activeIndexRef.current = null;
        setStatus('error');
        setActiveIndex(null);
        announce(
          'Read-aloud stopped because the browser speech service reported an error. Try starting again or choosing another local voice.',
        );
      };

      activeUtteranceRef.current = utterance;
      statusRef.current = 'playing';
      activeIndexRef.current = index;
      setStatus('playing');
      setActiveIndex(index);
      setScrollTick((tick) => tick + 1);

      if (options?.announce !== false) {
        const baseMessage =
          options?.customAnnouncement ??
          `Reading aloud from ${target.blockLabel}, sentence ${index + 1} of ${activeQueue.sentences.length}.`;
        announce(
          resolution.fellBackFromCloud && resolution.notice
            ? `${resolution.notice} ${baseMessage}`
            : baseMessage,
        );
      } else if (resolution.fellBackFromCloud && resolution.notice) {
        announce(resolution.notice);
      }

      try {
        window.speechSynthesis.speak(utterance);
        unpauseBrowserSpeech();
      } catch {
        if (token !== utteranceTokenRef.current) return;
        activeUtteranceRef.current = null;
        pausedViaCancelRef.current = false;
        statusRef.current = 'error';
        activeIndexRef.current = null;
        setStatus('error');
        setActiveIndex(null);
        announce('Read-aloud could not start in this browser. Try choosing a local system voice.');
      }
    },
    [announce],
  );

  const startFromStart = useCallback(() => {
    if (!hasSpeechSynthesis()) {
      statusRef.current = 'unsupported';
      activeIndexRef.current = null;
      setStatus('unsupported');
      setActiveIndex(null);
      announce('Read-aloud is not available in this browser.');
      return;
    }
    const baseQueue = preferencesRef.current.includeNotes
      ? fullQueueRef.current
      : bodyOnlyQueueRef.current;
    includeNotesOverrideRef.current = false;
    setIncludeNotesOverride(false);
    queueRef.current = baseQueue;
    if (!baseQueue.sentences.length) {
      announce('No readable text is available on this page.');
      return;
    }
    const first = baseQueue.sentences[0];
    speakIndex(0, {
      queueOverride: baseQueue,
      customAnnouncement: `Reading aloud from ${first.blockLabel}, sentence 1 of ${baseQueue.sentences.length}.`,
    });
  }, [announce, speakIndex]);

  const startFromBlock = useCallback(
    (blockId: string) => {
      if (!preferencesRef.current.includeNotes) {
        const bodyStart = bodyOnlyQueueRef.current.blockStartIndex.get(blockId);
        if (bodyStart !== undefined) {
          includeNotesOverrideRef.current = false;
          setIncludeNotesOverride(false);
          queueRef.current = bodyOnlyQueueRef.current;
          const target = bodyOnlyQueueRef.current.sentences[bodyStart];
          speakIndex(bodyStart, {
            queueOverride: bodyOnlyQueueRef.current,
            customAnnouncement: `Reading aloud from ${target.blockLabel}, sentence ${bodyStart + 1} of ${bodyOnlyQueueRef.current.sentences.length}.`,
          });
          return;
        }
        // Explicitly starting from a note while "Include source notes" is unchecked
        // switches this playback session to the note-inclusive queue starting at that note.
        const noteStart = fullQueueRef.current.blockStartIndex.get(blockId);
        if (noteStart !== undefined) {
          includeNotesOverrideRef.current = true;
          setIncludeNotesOverride(true);
          queueRef.current = fullQueueRef.current;
          const target = fullQueueRef.current.sentences[noteStart];
          speakIndex(noteStart, {
            queueOverride: fullQueueRef.current,
            customAnnouncement: `Reading aloud from ${target.blockLabel}, sentence ${noteStart + 1} of ${fullQueueRef.current.sentences.length}.`,
          });
        }
        return;
      }
      const start = fullQueueRef.current.blockStartIndex.get(blockId);
      if (start !== undefined) {
        queueRef.current = fullQueueRef.current;
        const target = fullQueueRef.current.sentences[start];
        speakIndex(start, {
          queueOverride: fullQueueRef.current,
          customAnnouncement: `Reading aloud from ${target.blockLabel}, sentence ${start + 1} of ${fullQueueRef.current.sentences.length}.`,
        });
      }
    },
    [speakIndex],
  );

  const pause = useCallback(() => {
    if (statusRef.current !== 'playing' || activeIndexRef.current === null) return;
    if (!hasSpeechSynthesis()) return;
    const index = activeIndexRef.current;
    const total = queueRef.current.sentences.length;
    // Update statusRef before calling pause() so any synchronous onend sees the paused state.
    statusRef.current = 'paused';
    let pausedNatively = false;
    if (typeof window.speechSynthesis.pause === 'function') {
      try {
        window.speechSynthesis.pause();
        pausedNatively = true;
      } catch {
        pausedNatively = false;
      }
    }
    if (!pausedNatively) {
      utteranceTokenRef.current += 1;
      cancelBrowserSpeech();
      activeUtteranceRef.current = null;
      pausedViaCancelRef.current = true;
    }
    setStatus('paused');
    announce(`Read-aloud paused at sentence ${index + 1} of ${total}.`);
  }, [announce]);

  const resume = useCallback(() => {
    if (statusRef.current !== 'paused' || activeIndexRef.current === null) return;
    const index = activeIndexRef.current;
    const total = queueRef.current.sentences.length;
    if (
      hasSpeechSynthesis() &&
      !pausedViaCancelRef.current &&
      window.speechSynthesis.paused &&
      typeof window.speechSynthesis.resume === 'function'
    ) {
      const tokenBeforeResume = utteranceTokenRef.current;
      // Update statusRef before calling resume() so any synchronous onend advances cleanly.
      statusRef.current = 'playing';
      try {
        window.speechSynthesis.resume();
        if (utteranceTokenRef.current === tokenBeforeResume && statusRef.current === 'playing') {
          setStatus('playing');
          setScrollTick((tick) => tick + 1);
          announce(`Read-aloud resumed at sentence ${index + 1} of ${total}.`);
        }
        return;
      } catch {
        statusRef.current = 'paused';
        /* Fall through to re-speaking the active sentence cleanly. */
      }
    }
    speakIndex(index, {
      customAnnouncement: `Read-aloud resumed at sentence ${index + 1} of ${total}.`,
    });
  }, [announce, speakIndex]);

  const togglePlayPause = useCallback(() => {
    if (statusRef.current === 'playing') {
      pause();
    } else if (statusRef.current === 'paused') {
      resume();
    } else {
      startFromStart();
    }
  }, [pause, resume, startFromStart]);

  const stop = useCallback(() => {
    const wasActive =
      statusRef.current === 'playing' ||
      statusRef.current === 'paused' ||
      statusRef.current === 'ended' ||
      statusRef.current === 'error';
    utteranceTokenRef.current += 1;
    cancelBrowserSpeech();
    activeUtteranceRef.current = null;
    pausedViaCancelRef.current = false;
    includeNotesOverrideRef.current = false;
    setIncludeNotesOverride(false);
    const nextStatus: ReadAloudStatus = hasSpeechSynthesis() ? 'idle' : 'unsupported';
    statusRef.current = nextStatus;
    activeIndexRef.current = null;
    setStatus(nextStatus);
    setActiveIndex(null);
    if (wasActive) {
      announce('Read-aloud stopped.');
    } else {
      announce('Read-aloud is already stopped.');
    }
  }, [announce]);

  const skipSentence = useCallback(
    (direction: -1 | 1) => {
      const activeQueue = queueRef.current;
      if (!activeQueue.sentences.length) {
        announce('No readable text is available on this page.');
        return;
      }
      if (
        activeIndexRef.current === null ||
        (statusRef.current !== 'playing' && statusRef.current !== 'paused')
      ) {
        announce('Start read-aloud first to skip between sentences.');
        return;
      }
      const targetIndex = activeIndexRef.current + direction;
      if (targetIndex < 0) {
        announce('Already at the first sentence.');
        return;
      }
      if (targetIndex >= activeQueue.sentences.length) {
        announce('Already at the last sentence.');
        return;
      }
      const target = activeQueue.sentences[targetIndex];
      const total = activeQueue.sentences.length;
      if (statusRef.current === 'paused') {
        utteranceTokenRef.current += 1;
        cancelBrowserSpeech();
        activeUtteranceRef.current = null;
        pausedViaCancelRef.current = true;
        activeIndexRef.current = targetIndex;
        setActiveIndex(targetIndex);
        setScrollTick((tick) => tick + 1);
        announce(
          `Moved to ${target.blockLabel}, sentence ${targetIndex + 1} of ${total} (paused).`,
        );
        return;
      }
      speakIndex(targetIndex, {
        customAnnouncement: `Skipped to ${target.blockLabel}, sentence ${targetIndex + 1} of ${total}.`,
      });
    },
    [announce, speakIndex],
  );

  const skipParagraph = useCallback(
    (direction: -1 | 1) => {
      const activeQueue = queueRef.current;
      if (!activeQueue.sentences.length) {
        announce('No readable text is available on this page.');
        return;
      }
      if (
        activeIndexRef.current === null ||
        (statusRef.current !== 'playing' && statusRef.current !== 'paused')
      ) {
        announce('Start read-aloud first to skip between paragraphs.');
        return;
      }
      const targetIndex = nextParagraphSentenceIndex(
        activeQueue,
        activeIndexRef.current,
        direction,
      );
      if (targetIndex === null) {
        announce(
          direction === -1 ? 'Already at the first paragraph.' : 'Already at the last paragraph.',
        );
        return;
      }
      const target = activeQueue.sentences[targetIndex];
      if (statusRef.current === 'paused') {
        utteranceTokenRef.current += 1;
        cancelBrowserSpeech();
        activeUtteranceRef.current = null;
        pausedViaCancelRef.current = true;
        activeIndexRef.current = targetIndex;
        setActiveIndex(targetIndex);
        setScrollTick((tick) => tick + 1);
        announce(`Moved to ${target.blockLabel} (paused).`);
        return;
      }
      speakIndex(targetIndex, {
        customAnnouncement: `Skipped to ${target.blockLabel}.`,
      });
    },
    [announce, speakIndex],
  );

  const commitPreferences = useCallback((next: ReadAloudPreferences): boolean => {
    preferencesRef.current = next;
    setPreferences(next);
    const saved = saveReadAloudPreferences(next);
    setPreferencesSaved(saved);
    return saved;
  }, []);

  const setRate = useCallback(
    (rawRate: string) => {
      const rate = parseReadAloudRate(rawRate);
      const next = { ...preferencesRef.current, rate };
      const saved = commitPreferences(next);
      const suffix = saved ? '' : ' Applies to this session only.';
      const message = `Reading speed set to ${rateLabel(rate)}.${suffix}`;
      if (statusRef.current === 'playing' && activeIndexRef.current !== null) {
        speakIndex(activeIndexRef.current, { prefsOverride: next, customAnnouncement: message });
      } else {
        if (statusRef.current === 'paused') {
          utteranceTokenRef.current += 1;
          cancelBrowserSpeech();
          activeUtteranceRef.current = null;
          pausedViaCancelRef.current = true;
        }
        announce(message);
      }
    },
    [announce, commitPreferences, speakIndex],
  );

  const setVoiceURI = useCallback(
    (uri: string) => {
      const list = readBrowserVoices();
      if (!sameVoiceList(list, voicesRef.current)) {
        voicesRef.current = list;
        setVoices(list);
      }
      const chosen = uri ? list.find((voice) => voice.voiceURI === uri) : undefined;
      if (uri && !chosen) {
        announce('That voice is no longer available in this browser.');
        return;
      }
      const cloudPermitted = !isLocalOnlyRef.current && preferencesRef.current.allowCloudVoices;
      if (chosen && chosen.localService !== true && !cloudPermitted) {
        announce(
          isLocalOnlyRef.current
            ? 'Cloud voices are disabled for this local-only source.'
            : 'Enable cloud voices first if you want to select a non-local voice.',
        );
        return;
      }
      const next = { ...preferencesRef.current, voiceURI: uri };
      const saved = commitPreferences(next);
      const suffix = saved ? '' : ' Applies to this session only.';
      const voiceDescription = chosen
        ? `${chosen.name} (${chosen.localService ? 'local' : 'cloud'})`
        : 'local system default';
      const message = `Voice set to ${voiceDescription}.${suffix}`;
      if (statusRef.current === 'playing' && activeIndexRef.current !== null) {
        speakIndex(activeIndexRef.current, { prefsOverride: next, customAnnouncement: message });
      } else {
        if (statusRef.current === 'paused') {
          utteranceTokenRef.current += 1;
          cancelBrowserSpeech();
          activeUtteranceRef.current = null;
          pausedViaCancelRef.current = true;
        }
        announce(message);
      }
    },
    [announce, commitPreferences, speakIndex],
  );

  const setAllowCloudVoices = useCallback(
    (allowed: boolean) => {
      if (isLocalOnlyRef.current) {
        announce('Cloud voices are disabled for this local-only source.');
        return;
      }
      const list = readBrowserVoices();
      if (!sameVoiceList(list, voicesRef.current)) {
        voicesRef.current = list;
        setVoices(list);
      }
      const currentVoice = preferencesRef.current.voiceURI
        ? list.find((voice) => voice.voiceURI === preferencesRef.current.voiceURI)
        : undefined;
      const activeVoice = activeUtteranceRef.current?.voice;
      const isCloudVoiceActive = Boolean(
        (activeVoice && activeVoice.localService !== true) ||
        (currentVoice && currentVoice.localService !== true),
      );
      const resetVoiceURI =
        !allowed && currentVoice && currentVoice.localService !== true
          ? ''
          : preferencesRef.current.voiceURI;
      const next: ReadAloudPreferences = {
        ...preferencesRef.current,
        allowCloudVoices: allowed,
        voiceURI: resetVoiceURI,
      };
      const saved = commitPreferences(next);
      const suffix = saved ? '' : ' Applies to this session only.';
      const message = allowed
        ? `Cloud voices enabled for non-restricted sources. Local voices remain the default.${suffix}`
        : `Cloud voices disabled. Using local system voices only.${suffix}`;
      if (
        !allowed &&
        isCloudVoiceActive &&
        statusRef.current === 'playing' &&
        activeIndexRef.current !== null
      ) {
        speakIndex(activeIndexRef.current, { prefsOverride: next, customAnnouncement: message });
      } else {
        if (!allowed && isCloudVoiceActive && statusRef.current === 'paused') {
          utteranceTokenRef.current += 1;
          cancelBrowserSpeech();
          activeUtteranceRef.current = null;
          pausedViaCancelRef.current = true;
        }
        announce(message);
      }
    },
    [announce, commitPreferences, speakIndex],
  );

  const setIncludeNotes = useCallback(
    (include: boolean) => {
      const next: ReadAloudPreferences = { ...preferencesRef.current, includeNotes: include };
      const saved = commitPreferences(next);
      includeNotesOverrideRef.current = false;
      setIncludeNotesOverride(false);
      queueRef.current = include ? fullQueueRef.current : bodyOnlyQueueRef.current;
      const suffix = saved ? '' : ' Applies to this session only.';
      const currentSentence =
        activeIndexRef.current !== null
          ? fullQueueRef.current.sentences[activeIndexRef.current]
          : null;
      if (!include && currentSentence?.blockRole === 'note') {
        utteranceTokenRef.current += 1;
        cancelBrowserSpeech();
        activeUtteranceRef.current = null;
        pausedViaCancelRef.current = false;
        statusRef.current = 'idle';
        activeIndexRef.current = null;
        setStatus('idle');
        setActiveIndex(null);
        announce(`Source notes excluded from read-aloud. Read-aloud stopped.${suffix}`);
        return;
      }
      announce(
        include
          ? `Source notes will be read after the main text.${suffix}`
          : `Source notes excluded from continuous read-aloud.${suffix}`,
      );
    },
    [announce, commitPreferences],
  );

  // Global modifier-key shortcuts (Alt+Shift+...) that never hijack inputs or browser shortcuts.
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      const action = matchReadAloudShortcut(event);
      if (!action) return;
      event.preventDefault();
      switch (action) {
        case 'toggle':
          togglePlayPause();
          break;
        case 'stop':
          stop();
          break;
        case 'prev-sentence':
          skipSentence(-1);
          break;
        case 'next-sentence':
          skipSentence(1);
          break;
        case 'prev-paragraph':
          skipParagraph(-1);
          break;
        case 'next-paragraph':
          skipParagraph(1);
          break;
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [skipParagraph, skipSentence, stop, togglePlayPause]);

  const activeSentence =
    activeIndex !== null && (status === 'playing' || status === 'paused')
      ? (queue.sentences[activeIndex] ?? null)
      : null;

  const activeHighlight: ActiveSentenceHighlight | null = activeSentence
    ? {
        blockId: activeSentence.blockId,
        start: activeSentence.charStart,
        end: activeSentence.charEnd,
        isTableFallback: activeSentence.isTableFallback,
      }
    : null;

  const resolvedVoice = useMemo(
    () =>
      resolveSpeechVoice({
        voices,
        preferredVoiceURI: preferences.voiceURI,
        allowCloudVoices: preferences.allowCloudVoices,
        isLocalOnly,
      }),
    [isLocalOnly, preferences.allowCloudVoices, preferences.voiceURI, voices],
  );

  return {
    status,
    announcement,
    queue,
    activeSentence,
    activeHighlight,
    activeBlockId: activeSentence?.blockId ?? null,
    blockTriggerLabels,
    preferences,
    preferencesSaved,
    isLocalOnly,
    localOnlyReason,
    voices,
    activeVoiceName: resolvedVoice.ok ? resolvedVoice.voice.name : '',
    activeVoiceIsLocal: resolvedVoice.ok ? resolvedVoice.isLocal : null,
    boundary,
    speechSupported,
    startFromStart,
    startFromBlock,
    togglePlayPause,
    pause,
    resume,
    stop,
    skipSentence,
    skipParagraph,
    setRate,
    setVoiceURI,
    setAllowCloudVoices,
    setIncludeNotes,
  };
}

export function ReadAloudControls({ controller }: { controller: ReadAloudController }) {
  const [optionsOpen, setOptionsOpen] = useState(false);
  const primaryButtonRef = useRef<HTMLButtonElement>(null);
  const restartButtonRef = useRef<HTMLButtonElement>(null);
  const toggleRef = useRef<HTMLButtonElement>(null);
  const panelRef = useRef<HTMLDivElement>(null);
  const focusInsideBoundaryRef = useRef<boolean>(false);
  const prevStatusRef = useRef<ReadAloudStatus>(controller.status);
  const baseId = useId();
  const headingId = `${baseId}-heading`;
  const panelId = `${baseId}-panel`;
  const voiceId = `${baseId}-voice`;
  const rateId = `${baseId}-rate`;
  const cloudId = `${baseId}-cloud`;
  const notesId = `${baseId}-notes`;

  const {
    status,
    announcement,
    queue,
    activeSentence,
    preferences,
    preferencesSaved,
    isLocalOnly,
    localOnlyReason,
    voices,
    activeVoiceName,
    activeVoiceIsLocal,
    boundary,
    speechSupported,
    startFromStart,
    togglePlayPause,
    stop,
    skipSentence,
    skipParagraph,
    setRate,
    setVoiceURI,
    setAllowCloudVoices,
    setIncludeNotes,
  } = controller;

  const isPlaying = status === 'playing';
  const isPaused = status === 'paused';
  const isActive = isPlaying || isPaused;
  const hasContent = queue.sentences.length > 0;
  const { local: localVoices, cloud: cloudVoices } = useMemo(
    () => partitionVoices(voices),
    [voices],
  );
  const cloudPermitted = !isLocalOnly && preferences.allowCloudVoices;
  const selectedVoiceValue = useMemo(() => {
    if (!preferences.voiceURI) return '';
    if (localVoices.some((voice) => voice.voiceURI === preferences.voiceURI)) {
      return preferences.voiceURI;
    }
    if (cloudPermitted && cloudVoices.some((voice) => voice.voiceURI === preferences.voiceURI)) {
      return preferences.voiceURI;
    }
    return '';
  }, [cloudPermitted, cloudVoices, localVoices, preferences.voiceURI]);

  const primaryLabel = isPlaying ? 'Pause' : isPaused ? 'Resume' : 'Read aloud';

  // Preserve keyboard focus when a shortcut or action dismisses the reading boundary region.
  useEffect(() => {
    const prev = prevStatusRef.current;
    prevStatusRef.current = status;
    if (prev === 'ended' && status !== 'ended' && focusInsideBoundaryRef.current) {
      focusInsideBoundaryRef.current = false;
      if (!document.activeElement || document.activeElement === document.body) {
        primaryButtonRef.current?.focus();
      }
    }
  }, [status]);

  return (
    <section className="read-aloud-controls" aria-labelledby={headingId}>
      <div className="read-aloud-bar">
        <div className="read-aloud-heading-group">
          <h2 id={headingId} className="reader-controls-title">
            Read aloud
          </h2>
          {isLocalOnly && <span className="read-aloud-badge">Local voices only</span>}
        </div>
        <div className="read-aloud-transport" role="group" aria-label="Read-aloud playback">
          <button
            ref={primaryButtonRef}
            type="button"
            className="read-aloud-primary"
            data-playing={isPlaying ? 'true' : undefined}
            aria-disabled={!speechSupported || !hasContent}
            onClick={togglePlayPause}
          >
            {primaryLabel}
          </button>
          <button
            type="button"
            className="secondary read-aloud-button"
            aria-disabled={!isActive}
            onClick={stop}
          >
            Stop
          </button>
          <button
            type="button"
            className="secondary read-aloud-button"
            aria-disabled={!isActive}
            onClick={() => skipSentence(-1)}
          >
            Previous sentence
          </button>
          <button
            type="button"
            className="secondary read-aloud-button"
            aria-disabled={!isActive}
            onClick={() => skipSentence(1)}
          >
            Next sentence
          </button>
          <button
            type="button"
            className="secondary read-aloud-button"
            aria-disabled={!isActive}
            onClick={() => skipParagraph(-1)}
          >
            Previous paragraph
          </button>
          <button
            type="button"
            className="secondary read-aloud-button"
            aria-disabled={!isActive}
            onClick={() => skipParagraph(1)}
          >
            Next paragraph
          </button>
          <button
            ref={toggleRef}
            type="button"
            className="secondary reader-controls-toggle"
            aria-expanded={optionsOpen}
            aria-controls={panelId}
            onClick={() => setOptionsOpen((open) => !open)}
          >
            {optionsOpen ? 'Hide read-aloud options' : 'Read-aloud options'}
          </button>
        </div>
      </div>

      {activeSentence && (
        <p className="read-aloud-meta">
          {isPlaying ? 'Reading' : 'Paused at'} {activeSentence.blockLabel} · sentence{' '}
          {activeSentence.index + 1} of {queue.sentences.length}
          {activeVoiceName
            ? ` · ${activeVoiceName}${activeVoiceIsLocal === false ? ' (cloud)' : ' (local)'}`
            : ''}
        </p>
      )}

      {status === 'ended' && (
        <div
          className="read-aloud-boundary"
          role="region"
          aria-label="Reading boundary reached"
          onFocus={() => {
            focusInsideBoundaryRef.current = true;
          }}
          onBlur={(event) => {
            if (!event.currentTarget.contains(event.relatedTarget as Node | null)) {
              focusInsideBoundaryRef.current = false;
            }
          }}
        >
          <p>{boundaryAnnouncement(boundary)}</p>
          <div className="read-aloud-boundary-actions">
            <button
              ref={restartButtonRef}
              type="button"
              className="secondary"
              onClick={() => {
                const wasFocused = document.activeElement === restartButtonRef.current;
                focusInsideBoundaryRef.current = false;
                startFromStart();
                if (wasFocused) {
                  primaryButtonRef.current?.focus();
                }
              }}
            >
              Read again from start
            </button>
            {boundary.continueHref && boundary.continueLabel && (
              <Link className="button" to={boundary.continueHref}>
                {boundary.continueLabel}
              </Link>
            )}
            {!boundary.continueHref && boundary.nextHref && boundary.nextLabel && (
              <Link className="button" to={boundary.nextHref}>
                Open next {boundary.mode === 'unit' ? 'unit' : 'passage'}: {boundary.nextLabel}
              </Link>
            )}
            {!boundary.continueHref && !boundary.nextHref && boundary.bookHref && (
              <Link to={boundary.bookHref}>Return to book contents</Link>
            )}
          </div>
        </div>
      )}

      <div
        ref={panelRef}
        id={panelId}
        className="reader-controls-panel"
        hidden={!optionsOpen}
        onKeyDown={(event) => {
          if (event.key === 'Escape' && optionsOpen) {
            const focusedInside = panelRef.current?.contains(document.activeElement) ?? false;
            event.preventDefault();
            setOptionsOpen(false);
            if (focusedInside) {
              toggleRef.current?.focus();
            }
          }
        }}
      >
        <div className="reader-controls-grid">
          <div className="reader-control-field">
            <label htmlFor={voiceId}>Voice</label>
            <select
              id={voiceId}
              value={selectedVoiceValue}
              disabled={!speechSupported}
              onChange={(event) => setVoiceURI(event.target.value)}
            >
              <option value="">
                {localVoices.length > 0
                  ? `Local system default (${localVoices[0].name})`
                  : 'Local system default (none detected)'}
              </option>
              {localVoices.length > 0 && (
                <optgroup label="Local system voices (on this device)">
                  {localVoices.map((voice) => (
                    <option key={voice.voiceURI} value={voice.voiceURI}>
                      {voice.name} ({voice.lang})
                    </option>
                  ))}
                </optgroup>
              )}
              {cloudVoices.length > 0 && (
                <optgroup
                  label={
                    isLocalOnly
                      ? 'Cloud voices (disabled for local-only source)'
                      : cloudPermitted
                        ? 'Cloud voices (sends text off device)'
                        : 'Cloud voices (off by default)'
                  }
                >
                  {cloudVoices.map((voice) => (
                    <option key={voice.voiceURI} value={voice.voiceURI} disabled={!cloudPermitted}>
                      {voice.name} ({voice.lang} — cloud)
                    </option>
                  ))}
                </optgroup>
              )}
            </select>
          </div>
          <div className="reader-control-field">
            <label htmlFor={rateId}>Reading speed</label>
            <select
              id={rateId}
              value={String(preferences.rate)}
              disabled={!speechSupported}
              onChange={(event) => setRate(event.target.value)}
            >
              {READ_ALOUD_RATES.map((option) => (
                <option key={option.value} value={String(option.value)}>
                  {option.label}
                </option>
              ))}
            </select>
          </div>
        </div>

        <div className="read-aloud-toggles">
          <label className="checkbox-label read-aloud-checkbox" htmlFor={notesId}>
            <input
              id={notesId}
              type="checkbox"
              checked={preferences.includeNotes}
              onChange={(event) => setIncludeNotes(event.target.checked)}
            />{' '}
            Include source notes after the main text
          </label>
          <label className="checkbox-label read-aloud-checkbox" htmlFor={cloudId}>
            <input
              id={cloudId}
              type="checkbox"
              checked={cloudPermitted}
              disabled={isLocalOnly || !speechSupported}
              onChange={(event) => setAllowCloudVoices(event.target.checked)}
            />{' '}
            Allow cloud voices (sends text to a non-local speech service)
          </label>
        </div>

        <p className="hint reader-controls-note">
          {isLocalOnly
            ? `Cloud voices are disabled for this source.${localOnlyReason ? ` ${localOnlyReason}` : ' This source is marked local-only.'} Only on-device system voices can read this source.`
            : 'Local system voices on this device are used by default so source text does not leave your machine.'}{' '}
          {preferencesSaved
            ? 'Read-aloud preferences are saved in this browser.'
            : 'Browser storage is unavailable; read-aloud preferences apply only to this session.'}
        </p>

        <dl className="read-aloud-shortcuts">
          <div>
            <dt>Start, pause, or resume</dt>
            <dd>Alt+Shift+P (Option+Shift+P on Mac)</dd>
          </div>
          <div>
            <dt>Stop read-aloud</dt>
            <dd>Alt+Shift+S</dd>
          </div>
          <div>
            <dt>Previous or next sentence</dt>
            <dd>Alt+Shift+Left / Right Arrow</dd>
          </div>
          <div>
            <dt>Previous or next paragraph</dt>
            <dd>Alt+Shift+Up / Down Arrow</dd>
          </div>
        </dl>
      </div>

      <p className="reader-controls-status" role="status" aria-live="polite" aria-atomic="true">
        {announcement}
      </p>
    </section>
  );
}
