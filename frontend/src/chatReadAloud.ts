import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import {
  loadReadAloudPreferences,
  resolveSpeechVoice,
  segmentTextIntoSentences,
} from './readAloud';

export type ChatReadAloudStatus = 'idle' | 'playing' | 'unsupported' | 'error';

export interface ChatReadAloudController {
  speechSupported: boolean;
  status: ChatReadAloudStatus;
  activeTurnId: string | null;
  readReply: (
    turnId: string,
    text: string,
    opts?: { isLocalOnly?: boolean; label?: string },
  ) => void;
  stopReading: (announceStop?: boolean) => void;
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

function cancelBrowserSpeech(): void {
  if (!hasSpeechSynthesis()) return;
  try {
    window.speechSynthesis.cancel();
  } catch {
    /* Cleanup must never throw. */
  }
}

function unpauseBrowserSpeech(): void {
  if (!hasSpeechSynthesis()) return;
  try {
    if (window.speechSynthesis.paused && typeof window.speechSynthesis.resume === 'function') {
      window.speechSynthesis.resume();
    }
  } catch {
    /* Ignore empty-queue resume errors. */
  }
}

/**
 * Reuses the Reading Room's on-device voice resolution and sentence segmentation
 * to read individual assistant replies aloud without sending text to cloud voices.
 */
export function useChatReadAloud(onStatus: (message: string) => void): ChatReadAloudController {
  const speechSupported = hasSpeechSynthesis();
  const [status, setStatus] = useState<ChatReadAloudStatus>(
    speechSupported ? 'idle' : 'unsupported',
  );
  const [activeTurnId, setActiveTurnId] = useState<string | null>(null);
  const voicesRef = useRef<SpeechSynthesisVoice[]>(readBrowserVoices());
  const tokenRef = useRef<number>(0);
  const activeTurnRef = useRef<string | null>(null);
  const activeLabelRef = useRef<string>('reply');
  const onStatusRef = useRef(onStatus);

  useLayoutEffect(() => {
    onStatusRef.current = onStatus;
  }, [onStatus]);

  useEffect(() => {
    if (!speechSupported) return;
    const synth = window.speechSynthesis;
    const syncVoices = () => {
      voicesRef.current = readBrowserVoices();
    };
    syncVoices();
    if (typeof synth.addEventListener === 'function') {
      synth.addEventListener('voiceschanged', syncVoices);
    }
    const onPageHide = () => {
      tokenRef.current += 1;
      activeTurnRef.current = null;
      cancelBrowserSpeech();
      setActiveTurnId(null);
      setStatus('idle');
    };
    window.addEventListener('pagehide', onPageHide);
    return () => {
      tokenRef.current += 1;
      activeTurnRef.current = null;
      cancelBrowserSpeech();
      window.removeEventListener('pagehide', onPageHide);
      if (typeof synth.removeEventListener === 'function') {
        synth.removeEventListener('voiceschanged', syncVoices);
      }
    };
  }, [speechSupported]);

  const stopReading = useCallback((announceStop = false) => {
    const wasActive = activeTurnRef.current !== null;
    const label = activeLabelRef.current || 'reply';
    tokenRef.current += 1;
    activeTurnRef.current = null;
    activeLabelRef.current = 'reply';
    cancelBrowserSpeech();
    setActiveTurnId(null);
    setStatus(hasSpeechSynthesis() ? 'idle' : 'unsupported');
    if (announceStop && wasActive) {
      onStatusRef.current(`Stopped reading ${label} aloud.`);
    }
  }, []);

  const readReply = useCallback(
    (turnId: string, text: string, opts?: { isLocalOnly?: boolean; label?: string }) => {
      const label = (opts?.label || 'reply').trim() || 'reply';
      if (!hasSpeechSynthesis()) {
        setStatus('unsupported');
        onStatusRef.current('On-device read-aloud is not available in this browser.');
        return;
      }
      if (activeTurnRef.current === turnId) {
        stopReading(true);
        return;
      }
      const trimmed = text.trim();
      if (!trimmed) {
        onStatusRef.current(`This ${label} has no text to read aloud.`);
        return;
      }

      const prefs = loadReadAloudPreferences().preferences;
      const voices = readBrowserVoices();
      voicesRef.current = voices;
      // Enforce on-device local voices strictly when a reply contains restored
      // Local only wording, and default to on-device voices for all chat replies.
      const resolution = resolveSpeechVoice({
        voices,
        preferredVoiceURI: prefs.voiceURI,
        allowCloudVoices: opts?.isLocalOnly ? false : prefs.allowCloudVoices,
        isLocalOnly: Boolean(opts?.isLocalOnly),
      });
      if (!resolution.ok) {
        setStatus('error');
        onStatusRef.current(resolution.message);
        return;
      }

      const sentences = segmentTextIntoSentences(trimmed);
      const chunks = sentences.length > 0 ? sentences.map((s) => s.text) : [trimmed];

      const myToken = ++tokenRef.current;
      activeTurnRef.current = turnId;
      activeLabelRef.current = label;
      setActiveTurnId(turnId);
      setStatus('playing');
      cancelBrowserSpeech();
      unpauseBrowserSpeech();

      const speakAt = (idx: number) => {
        if (tokenRef.current !== myToken) return;
        if (idx >= chunks.length) {
          activeTurnRef.current = null;
          activeLabelRef.current = 'reply';
          setActiveTurnId(null);
          setStatus('idle');
          onStatusRef.current(`Finished reading ${label} aloud.`);
          return;
        }
        const utterance = new SpeechSynthesisUtterance(chunks[idx]);
        utterance.voice = resolution.voice;
        utterance.rate = prefs.rate;
        utterance.onend = () => {
          if (tokenRef.current !== myToken) return;
          speakAt(idx + 1);
        };
        utterance.onerror = (event) => {
          if (tokenRef.current !== myToken) return;
          const errCode = 'error' in event && typeof event.error === 'string' ? event.error : '';
          if (errCode === 'canceled' || errCode === 'interrupted') return;
          activeTurnRef.current = null;
          activeLabelRef.current = 'reply';
          setActiveTurnId(null);
          setStatus('error');
          onStatusRef.current(`Read-aloud could not finish speaking this ${label}.`);
        };
        try {
          window.speechSynthesis.speak(utterance);
        } catch {
          if (tokenRef.current !== myToken) return;
          activeTurnRef.current = null;
          activeLabelRef.current = 'reply';
          setActiveTurnId(null);
          setStatus('error');
          onStatusRef.current('Read-aloud could not start in this browser.');
        }
      };

      onStatusRef.current(`Reading ${label} aloud using ${resolution.voice.name}.`);
      speakAt(0);
    },
    [stopReading],
  );

  return {
    speechSupported,
    status,
    activeTurnId,
    readReply,
    stopReading,
  };
}
