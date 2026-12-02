import { array, record, text, type DataRecord } from './components/SourceBlocks';

export const READ_ALOUD_STORAGE_KEY = 'reading-room-read-aloud';

export const READ_ALOUD_RATES = [
  { value: 0.75, label: '0.75× (Slower)' },
  { value: 0.9, label: '0.9×' },
  { value: 1, label: '1.0× (Normal)' },
  { value: 1.15, label: '1.15×' },
  { value: 1.25, label: '1.25×' },
  { value: 1.5, label: '1.5×' },
  { value: 1.75, label: '1.75×' },
  { value: 2, label: '2.0× (Faster)' },
] as const;

export type ReadAloudRate = (typeof READ_ALOUD_RATES)[number]['value'];

export interface ReadAloudPreferences {
  rate: ReadAloudRate;
  voiceURI: string;
  allowCloudVoices: boolean;
  includeNotes: boolean;
}

export const DEFAULT_READ_ALOUD_PREFERENCES: Readonly<ReadAloudPreferences> = Object.freeze({
  rate: 1,
  voiceURI: '',
  allowCloudVoices: false,
  includeNotes: true,
});

export interface SentenceSpan {
  text: string;
  utf16Start: number;
  utf16End: number;
  /** Unicode code-point offset matching Array.from(sourceText). */
  charStart: number;
  /** Unicode code-point offset matching Array.from(sourceText). */
  charEnd: number;
}

export type ReadAloudBlockKind = 'heading' | 'paragraph' | 'table' | 'note' | 'section-heading';

export interface ReadAloudSentence {
  index: number;
  blockId: string;
  blockIndex: number;
  blockKind: ReadAloudBlockKind;
  blockRole: 'body' | 'note';
  blockLabel: string;
  sentenceInBlock: number;
  sentencesInBlock: number;
  text: string;
  charStart: number;
  charEnd: number;
  utf16Start: number;
  utf16End: number;
  /** True when spoken text was synthesized from structured table cells rather than block.text. */
  isTableFallback?: boolean;
}

export interface ReadAloudBlockMeta {
  blockId: string;
  blockKind: ReadAloudBlockKind;
  blockRole: 'body' | 'note';
  blockLabel: string;
  triggerLabel: string;
  firstSentenceIndex: number;
}

export interface ReadAloudQueue {
  sentences: ReadAloudSentence[];
  blocks: ReadAloudBlockMeta[];
  blockStartIndex: Map<string, number>;
  hasNotes: boolean;
}

export interface SpeechVoiceLike {
  voiceURI: string;
  name: string;
  lang: string;
  localService: boolean;
  default?: boolean;
}

export interface PartitionedVoices<T extends SpeechVoiceLike = SpeechVoiceLike> {
  local: T[];
  cloud: T[];
}

export type VoiceResolution<T extends SpeechVoiceLike = SpeechVoiceLike> =
  | {
      ok: true;
      voice: T;
      isLocal: boolean;
      fellBackFromCloud: boolean;
      notice?: string;
    }
  | {
      ok: false;
      reason: 'cloud-blocked' | 'no-local-voices';
      message: string;
    };

export type ReadAloudShortcutAction =
  'toggle' | 'stop' | 'prev-sentence' | 'next-sentence' | 'prev-paragraph' | 'next-paragraph';

export const SOURCE_NOTES_HEADING_ID = 'source-notes-heading';

export function parseReadAloudRate(value: unknown): ReadAloudRate {
  let numeric: number | null = null;
  if (typeof value === 'number' && Number.isFinite(value)) {
    numeric = value;
  } else if (typeof value === 'string' && value.trim() !== '') {
    const parsed = Number(value);
    if (Number.isFinite(parsed)) numeric = parsed;
  }
  if (numeric !== null) {
    for (const option of READ_ALOUD_RATES) {
      if (option.value === numeric) return option.value;
    }
  }
  return DEFAULT_READ_ALOUD_PREFERENCES.rate;
}

export function rateLabel(rate: ReadAloudRate): string {
  for (const option of READ_ALOUD_RATES) {
    if (option.value === rate) return option.label;
  }
  return '1.0× (Normal)';
}

export function parseReadAloudPreferences(raw: unknown): ReadAloudPreferences {
  if (raw === null || typeof raw !== 'object' || Array.isArray(raw)) {
    return { ...DEFAULT_READ_ALOUD_PREFERENCES };
  }
  const source: Record<string, unknown> = Object.fromEntries(Object.entries(raw));
  const voiceURI =
    typeof source.voiceURI === 'string' && source.voiceURI.length <= 300 ? source.voiceURI : '';
  const allowCloudVoices =
    typeof source.allowCloudVoices === 'boolean'
      ? source.allowCloudVoices
      : DEFAULT_READ_ALOUD_PREFERENCES.allowCloudVoices;
  const includeNotes =
    typeof source.includeNotes === 'boolean'
      ? source.includeNotes
      : DEFAULT_READ_ALOUD_PREFERENCES.includeNotes;
  return {
    rate: parseReadAloudRate(source.rate),
    voiceURI,
    allowCloudVoices,
    includeNotes,
  };
}

export function loadReadAloudPreferences(): {
  preferences: ReadAloudPreferences;
  saved: boolean;
} {
  if (typeof window === 'undefined') {
    return { preferences: { ...DEFAULT_READ_ALOUD_PREFERENCES }, saved: false };
  }
  try {
    const raw = window.localStorage.getItem(READ_ALOUD_STORAGE_KEY);
    if (!raw) {
      return { preferences: { ...DEFAULT_READ_ALOUD_PREFERENCES }, saved: true };
    }
    try {
      return { preferences: parseReadAloudPreferences(JSON.parse(raw)), saved: true };
    } catch {
      return { preferences: { ...DEFAULT_READ_ALOUD_PREFERENCES }, saved: true };
    }
  } catch {
    return { preferences: { ...DEFAULT_READ_ALOUD_PREFERENCES }, saved: false };
  }
}

export function saveReadAloudPreferences(preferences: ReadAloudPreferences): boolean {
  if (typeof window === 'undefined') return false;
  try {
    window.localStorage.setItem(READ_ALOUD_STORAGE_KEY, JSON.stringify(preferences));
    return true;
  } catch {
    return false;
  }
}

function parsePermissionLocalOnly(value: unknown): boolean | null {
  if (typeof value === 'boolean') return value;
  if (typeof value === 'string') {
    const normalized = value.trim().toLowerCase();
    if (normalized === 'local_only' || normalized === 'local-only') return true;
    if (normalized === 'external_allowed' || normalized === 'external-allowed') return false;
    return null;
  }
  if (value !== null && typeof value === 'object' && !Array.isArray(value)) {
    const entry = record(value);
    const flags: Array<boolean | null> = [
      typeof entry.is_local_only === 'boolean' ? entry.is_local_only : null,
      typeof entry.local_only === 'boolean' ? entry.local_only : null,
      entry.permission !== undefined ? parsePermissionLocalOnly(entry.permission) : null,
    ];
    if (flags.includes(true)) return true;
    if (flags.includes(false)) return false;
  }
  return null;
}

function permissionCandidates(reading: DataRecord): unknown[] {
  const work = record(reading.work);
  const workMetadata = record(work.metadata);
  const unit = record(reading.unit);
  const passage = record(reading.passage);
  return [
    reading.ai_processing_permission,
    reading.source_ai_permission,
    reading.local_only,
    work.ai_processing_permission,
    work.ai_permission,
    work.local_only,
    workMetadata.ai_processing_permission,
    workMetadata.local_only,
    unit.ai_processing_permission,
    unit.local_only,
    passage.ai_processing_permission,
    passage.local_only,
  ];
}

/**
 * Determine whether the current reading source is restricted to local-only
 * processing (Invariant 5). Fails closed: any explicit local-only marker wins,
 * and missing or unrecognized permission metadata blocks cloud voices unless an
 * explicit external-allowed marker is present.
 */
export function isLocalOnlySource(reading: DataRecord): boolean {
  const states = permissionCandidates(reading).map(parsePermissionLocalOnly);
  if (states.includes(true)) return true;
  if (states.includes(false)) return false;
  return true;
}

export function sourceLocalOnlyReason(reading: DataRecord): string {
  const candidates = permissionCandidates(reading);
  const states = candidates.map(parsePermissionLocalOnly);
  if (states.includes(true)) {
    for (let i = 0; i < candidates.length; i += 1) {
      if (states[i] !== true) continue;
      const candidate = candidates[i];
      if (candidate !== null && typeof candidate === 'object' && !Array.isArray(candidate)) {
        const reason = text(record(candidate).reason).trim();
        if (reason) return reason;
      }
    }
    return '';
  }
  if (states.includes(false)) {
    return '';
  }
  return 'Source AI processing permission is not confirmed as allowing external services.';
}

function buildUtf16ToCodepointMap(value: string): Int32Array {
  const map = new Int32Array(value.length + 1);
  let utf16 = 0;
  let cp = 0;
  for (const ch of value) {
    map[utf16] = cp;
    if (ch.length === 2) {
      map[utf16 + 1] = cp;
    }
    utf16 += ch.length;
    cp += 1;
  }
  map[value.length] = cp;
  return map;
}

const COMBINING_MARK = /^\p{M}/u;

function clampTrailingCombiningMarks(value: string, utf16End: number): number {
  let cursor = utf16End;
  while (cursor < value.length) {
    const codePoint = value.codePointAt(cursor);
    if (codePoint === undefined) break;
    const ch = String.fromCodePoint(codePoint);
    if (!COMBINING_MARK.test(ch)) break;
    cursor += ch.length;
  }
  return cursor;
}

function rawSentenceBoundaries(value: string, lang: string): Array<{ start: number; end: number }> {
  if (typeof Intl !== 'undefined' && typeof Intl.Segmenter === 'function') {
    const segmenter = new Intl.Segmenter(lang || 'en', { granularity: 'sentence' });
    const raw: Array<{ start: number; end: number }> = [];
    for (const part of segmenter.segment(value)) {
      const start = part.index;
      const end = part.index + part.segment.length;
      if (end > start) raw.push({ start, end });
    }
    if (raw.length > 0) return raw;
  }
  return fallbackSentenceBoundaries(value);
}

const SENTENCE_TERMINATORS = new Set(['.', '!', '?', '…']);
const SENTENCE_CLOSERS = new Set(['"', "'", '”', '’', ')', ']']);

export function fallbackSentenceBoundaries(value: string): Array<{ start: number; end: number }> {
  const ranges: Array<{ start: number; end: number }> = [];
  const len = value.length;
  let lastStart = 0;
  let i = 0;

  while (i < len) {
    const ch = value[i];
    if (SENTENCE_TERMINATORS.has(ch)) {
      // Scan each punctuation run once in O(n) with zero regex backtracking.
      while (i < len && SENTENCE_TERMINATORS.has(value[i])) i += 1;
      while (i < len && SENTENCE_CLOSERS.has(value[i])) i += 1;
      if (i === len || /\s/.test(value[i])) {
        if (i > lastStart && value.slice(lastStart, i).trim()) {
          ranges.push({ start: lastStart, end: i });
        }
        lastStart = i;
      }
      continue;
    }
    if (ch === '\n' || ch === '\r') {
      // Count line breaks (CRLF, LF, or lone CR) without rewriting the input, so offsets stay exact.
      const runStart = i;
      let lineBreaks = 0;
      while (i < len) {
        if (value[i] === '\r' && value[i + 1] === '\n') {
          i += 2;
        } else if (value[i] === '\n' || value[i] === '\r') {
          i += 1;
        } else {
          break;
        }
        lineBreaks += 1;
      }
      if (lineBreaks >= 2) {
        if (runStart > lastStart && value.slice(lastStart, runStart).trim()) {
          ranges.push({ start: lastStart, end: runStart });
        }
        lastStart = i;
      }
      continue;
    }
    i += 1;
  }

  if (lastStart < len && value.slice(lastStart).trim()) {
    ranges.push({ start: lastStart, end: len });
  }
  return ranges;
}

/**
 * Segment source text into trimmed sentence spans with exact UTF-16 and
 * Unicode code-point coordinates, preserving astral characters and combining
 * marks without breaking them across highlight boundaries.
 */
export function segmentTextIntoSentences(value: string, lang = 'en'): SentenceSpan[] {
  if (!value.trim()) return [];
  const cpMap = buildUtf16ToCodepointMap(value);
  const raw = rawSentenceBoundaries(value, lang);
  const spans: SentenceSpan[] = [];
  let prevEnd = 0;
  for (const segment of raw) {
    let start = Math.max(segment.start, prevEnd);
    let end = clampTrailingCombiningMarks(value, Math.max(segment.end, start));
    prevEnd = end;
    while (start < end && /\s/.test(value[start])) start += 1;
    while (end > start && /\s/.test(value[end - 1])) end -= 1;
    if (end <= start) continue;
    end = clampTrailingCombiningMarks(value, end);
    prevEnd = Math.max(prevEnd, end);
    const slice = value.slice(start, end);
    if (!slice.trim()) continue;
    spans.push({
      text: slice,
      utf16Start: start,
      utf16End: end,
      charStart: cpMap[start],
      charEnd: cpMap[end],
    });
  }
  if (spans.length === 0) {
    let start = 0;
    let end = value.length;
    while (start < end && /\s/.test(value[start])) start += 1;
    while (end > start && /\s/.test(value[end - 1])) end -= 1;
    if (end > start) {
      spans.push({
        text: value.slice(start, end),
        utf16Start: start,
        utf16End: end,
        charStart: cpMap[start],
        charEnd: cpMap[end],
      });
    }
  }
  return spans;
}

export function blockKeyForReadAloud(block: DataRecord, index: number, prefix = 'block'): string {
  const id = text(block.id);
  return id || `${prefix}-${index}`;
}

function tableFallbackText(block: DataRecord): string {
  const rows = array(block.table_rows);
  if (!rows.length) return '';
  const spokenRows: string[] = [];
  for (const rowValue of rows) {
    const cells = array(rowValue)
      .map((cellValue) => text(record(cellValue).text).trim())
      .filter(Boolean);
    if (cells.length) spokenRows.push(cells.join(', '));
  }
  return spokenRows.join('. ');
}

function truncateLabel(value: string, maxLength = 48): string {
  const compact = value.replace(/\s+/g, ' ').trim();
  if (compact.length <= maxLength) return compact;
  return `${compact.slice(0, maxLength - 1).trimEnd()}…`;
}

export function buildReadAloudQueue({
  blocks,
  mode,
  includeNotes = true,
  lang = 'en',
  sourceNotesHeadingId = SOURCE_NOTES_HEADING_ID,
  sourceNotesHeadingText = 'Source notes',
}: {
  blocks: unknown;
  mode: 'unit' | 'passage';
  includeNotes?: boolean;
  lang?: string;
  sourceNotesHeadingId?: string;
  sourceNotesHeadingText?: string;
}): ReadAloudQueue {
  const rawBlocks = array(blocks);
  const bodyEntries: Array<{ block: DataRecord; key: string }> = [];
  const noteEntries: Array<{ block: DataRecord; key: string }> = [];

  for (const [index, value] of rawBlocks.entries()) {
    const block = record(value);
    const role = text(block.role);
    const kind = text(block.kind);
    const isNote = mode === 'unit' ? role === 'note' : role === 'note' || kind === 'note';
    if (isNote) {
      const key =
        mode === 'unit'
          ? blockKeyForReadAloud(block, noteEntries.length, 'note')
          : blockKeyForReadAloud(block, index, 'passage');
      noteEntries.push({ block, key });
    } else {
      const key =
        mode === 'unit'
          ? blockKeyForReadAloud(block, bodyEntries.length, 'body')
          : blockKeyForReadAloud(block, index, 'passage');
      bodyEntries.push({ block, key });
    }
  }

  const sentences: ReadAloudSentence[] = [];
  const blockMetas: ReadAloudBlockMeta[] = [];
  const blockStartIndex = new Map<string, number>();

  let paragraphCount = 0;
  let tableCount = 0;
  let noteCount = 0;

  function appendBlock(block: DataRecord, blockId: string, role: 'body' | 'note') {
    const rawKind = text(block.kind);
    const rawText = text(block.text);
    const hasDirectText = rawText.trim().length > 0;
    const isPassageTableFallback =
      mode === 'passage' && !hasDirectText && array(block.table_rows).length > 0;
    const spokenSource = hasDirectText
      ? rawText
      : isPassageTableFallback
        ? tableFallbackText(block)
        : '';
    if (!spokenSource.trim()) return;

    let blockKind: ReadAloudBlockKind;
    let blockLabel: string;
    let triggerLabel: string;
    if (role === 'note') {
      noteCount += 1;
      blockKind = 'note';
      blockLabel = `source note ${noteCount}`;
      triggerLabel = `Read from here — source note ${noteCount}`;
    } else if (rawKind === 'heading' || rawKind === 'title') {
      blockKind = 'heading';
      const titleSnippet = truncateLabel(spokenSource);
      blockLabel = `heading: ${titleSnippet}`;
      triggerLabel = `Read from here — heading: ${titleSnippet}`;
    } else if (rawKind === 'table' || isPassageTableFallback) {
      tableCount += 1;
      blockKind = 'table';
      blockLabel = `table ${tableCount}`;
      triggerLabel = `Read from here — table ${tableCount}`;
    } else {
      paragraphCount += 1;
      blockKind = 'paragraph';
      blockLabel = `paragraph ${paragraphCount}`;
      triggerLabel = `Read from here — paragraph ${paragraphCount}`;
    }

    const spans = segmentTextIntoSentences(spokenSource, lang);
    if (!spans.length) return;

    const blockIndex = blockMetas.length;
    const firstSentenceIndex = sentences.length;
    blockStartIndex.set(blockId, firstSentenceIndex);
    blockMetas.push({
      blockId,
      blockKind,
      blockRole: role,
      blockLabel,
      triggerLabel,
      firstSentenceIndex,
    });

    for (const [sentenceInBlock, span] of spans.entries()) {
      sentences.push({
        index: sentences.length,
        blockId,
        blockIndex,
        blockKind,
        blockRole: role,
        blockLabel,
        sentenceInBlock,
        sentencesInBlock: spans.length,
        text: span.text,
        charStart: span.charStart,
        charEnd: span.charEnd,
        utf16Start: span.utf16Start,
        utf16End: span.utf16End,
        isTableFallback: isPassageTableFallback || undefined,
      });
    }
  }

  for (const { block, key } of bodyEntries) {
    appendBlock(block, key, 'body');
  }

  const hasReadableNotes = noteEntries.some(({ block }) => text(block.text).trim().length > 0);
  if (includeNotes && hasReadableNotes) {
    if (mode === 'unit' && sourceNotesHeadingText.trim()) {
      const headingBlockIndex = blockMetas.length;
      const firstSentenceIndex = sentences.length;
      const headingSpans = segmentTextIntoSentences(sourceNotesHeadingText, lang);
      if (headingSpans.length > 0) {
        blockStartIndex.set(sourceNotesHeadingId, firstSentenceIndex);
        blockMetas.push({
          blockId: sourceNotesHeadingId,
          blockKind: 'section-heading',
          blockRole: 'note',
          blockLabel: sourceNotesHeadingText,
          triggerLabel: `Read from here — ${sourceNotesHeadingText}`,
          firstSentenceIndex,
        });
        for (const [sentenceInBlock, span] of headingSpans.entries()) {
          sentences.push({
            index: sentences.length,
            blockId: sourceNotesHeadingId,
            blockIndex: headingBlockIndex,
            blockKind: 'section-heading',
            blockRole: 'note',
            blockLabel: sourceNotesHeadingText,
            sentenceInBlock,
            sentencesInBlock: headingSpans.length,
            text: span.text,
            charStart: span.charStart,
            charEnd: span.charEnd,
            utf16Start: span.utf16Start,
            utf16End: span.utf16End,
          });
        }
      }
    }
    for (const { block, key } of noteEntries) {
      appendBlock(block, key, 'note');
    }
  }

  return {
    sentences,
    blocks: blockMetas,
    blockStartIndex,
    hasNotes: hasReadableNotes,
  };
}

function voiceSortScore(voice: SpeechVoiceLike, preferredLangPrefix: string): number {
  let score = 0;
  if (voice.default) score -= 4;
  if (voice.lang.toLowerCase().startsWith(preferredLangPrefix)) score -= 2;
  return score;
}

export function partitionVoices<T extends SpeechVoiceLike>(
  voices: readonly T[],
  preferredLang = 'en',
): PartitionedVoices<T> {
  const prefix = preferredLang.toLowerCase().split('-')[0] || 'en';
  const compare = (a: T, b: T) => {
    const scoreDiff = voiceSortScore(a, prefix) - voiceSortScore(b, prefix);
    if (scoreDiff !== 0) return scoreDiff;
    return a.name.localeCompare(b.name);
  };
  const local: T[] = [];
  const cloud: T[] = [];
  for (const voice of voices) {
    if (voice.localService === true) local.push(voice);
    else cloud.push(voice);
  }
  local.sort(compare);
  cloud.sort(compare);
  return { local, cloud };
}

/**
 * Resolve which speech synthesis voice may speak this source.
 *
 * Local system voices (`localService === true`) are always used by default.
 * Any non-local/cloud voice is unconditionally refused for local-only sources
 * (Invariant 5), even if previously saved in browser preferences.
 */
export function resolveSpeechVoice<T extends SpeechVoiceLike>({
  voices,
  preferredVoiceURI,
  allowCloudVoices,
  isLocalOnly,
  preferredLang = 'en',
}: {
  voices: readonly T[];
  preferredVoiceURI: string;
  allowCloudVoices: boolean;
  isLocalOnly: boolean;
  preferredLang?: string;
}): VoiceResolution<T> {
  const { local, cloud } = partitionVoices(voices, preferredLang);
  const cloudPermitted = !isLocalOnly && allowCloudVoices;

  if (preferredVoiceURI) {
    const matchedLocal = local.find((voice) => voice.voiceURI === preferredVoiceURI);
    if (matchedLocal) {
      return { ok: true, voice: matchedLocal, isLocal: true, fellBackFromCloud: false };
    }
    const matchedCloud = cloud.find((voice) => voice.voiceURI === preferredVoiceURI);
    if (matchedCloud) {
      if (cloudPermitted) {
        return { ok: true, voice: matchedCloud, isLocal: false, fellBackFromCloud: false };
      }
      if (local.length > 0) {
        return {
          ok: true,
          voice: local[0],
          isLocal: true,
          fellBackFromCloud: true,
          notice: isLocalOnly
            ? `Cloud voices are disabled for this local-only source. Using local system voice ${local[0].name}.`
            : `Cloud voices are turned off. Using local system voice ${local[0].name}.`,
        };
      }
      return {
        ok: false,
        reason: isLocalOnly ? 'cloud-blocked' : 'no-local-voices',
        message: isLocalOnly
          ? 'No local system voices are available on this device. Cloud voices are disabled for this local-only source.'
          : 'No local system voices are available on this device. Cloud voices remain off by default so text stays on this machine.',
      };
    }
  }

  if (local.length > 0) {
    return { ok: true, voice: local[0], isLocal: true, fellBackFromCloud: false };
  }

  if (isLocalOnly) {
    return {
      ok: false,
      reason: 'cloud-blocked',
      message:
        'No local system voices are available on this device. Cloud voices are disabled for this local-only source.',
    };
  }

  if (cloudPermitted && cloud.length > 0) {
    return { ok: true, voice: cloud[0], isLocal: false, fellBackFromCloud: false };
  }

  return {
    ok: false,
    reason: 'no-local-voices',
    message:
      cloud.length > 0
        ? 'No local system voices are available on this device. Enable cloud voices in Read-aloud options only if you want text sent to a non-local speech service.'
        : 'No speech voices are available in this browser yet.',
  };
}

export function prefersReducedMotion(): boolean {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') {
    return false;
  }
  return window.matchMedia('(prefers-reduced-motion: reduce)').matches;
}

export function isEditableEventTarget(target: EventTarget | null): boolean {
  if (!target || typeof target !== 'object') return false;
  if (!(target instanceof Element)) return false;
  const tag = target.tagName.toLowerCase();
  if (tag === 'input' || tag === 'textarea' || tag === 'select') return true;
  if (target instanceof HTMLElement && target.isContentEditable) return true;
  if (
    target.closest(
      'input, textarea, select, [contenteditable=""], [contenteditable="true"], [role="textbox"], [role="combobox"], [role="searchbox"]',
    )
  ) {
    return true;
  }
  return false;
}

/**
 * Match modifier-key read-aloud shortcuts (Alt+Shift+...).
 * Uses `event.code` primarily so macOS Option+Shift dead keys still match cleanly.
 */
export function matchReadAloudShortcut(event: {
  altKey: boolean;
  shiftKey: boolean;
  ctrlKey: boolean;
  metaKey: boolean;
  code: string;
  key: string;
  defaultPrevented: boolean;
  isComposing?: boolean;
  target: EventTarget | null;
}): ReadAloudShortcutAction | null {
  if (event.defaultPrevented || event.isComposing) return null;
  if (!event.altKey || !event.shiftKey || event.ctrlKey || event.metaKey) return null;
  if (isEditableEventTarget(event.target)) return null;
  if (typeof document !== 'undefined' && isEditableEventTarget(document.activeElement)) return null;

  const code = event.code;
  const lowerKey = event.key.toLowerCase();
  if (code === 'KeyP' || lowerKey === 'p') return 'toggle';
  if (code === 'KeyS' || lowerKey === 's') return 'stop';
  if (code === 'ArrowLeft' || event.key === 'ArrowLeft') return 'prev-sentence';
  if (code === 'ArrowRight' || event.key === 'ArrowRight') return 'next-sentence';
  if (code === 'ArrowUp' || event.key === 'ArrowUp') return 'prev-paragraph';
  if (code === 'ArrowDown' || event.key === 'ArrowDown') return 'next-paragraph';
  return null;
}

export function nextParagraphSentenceIndex(
  queue: ReadAloudQueue,
  currentIndex: number,
  direction: -1 | 1,
): number | null {
  const current = queue.sentences[currentIndex];
  if (!current) return null;
  if (direction === 1) {
    const nextBlock = queue.blocks[current.blockIndex + 1];
    return nextBlock ? nextBlock.firstSentenceIndex : null;
  }
  // If we are past the first sentence of the current block, previous paragraph jumps
  // to the start of the previous block; if already at block 0 sentence > 0, return start of block 0.
  if (current.blockIndex > 0) {
    return queue.blocks[current.blockIndex - 1].firstSentenceIndex;
  }
  return current.sentenceInBlock > 0 ? 0 : null;
}
