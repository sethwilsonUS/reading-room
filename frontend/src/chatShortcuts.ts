import { isEditableEventTarget } from './readAloud';

export type ChatShortcutAction =
  'latest-reply' | 'prev-turn' | 'next-turn' | 'focus-composer' | 'stop';

export interface ChatShortcutEventLike {
  altKey: boolean;
  shiftKey: boolean;
  ctrlKey: boolean;
  metaKey: boolean;
  code: string;
  key: string;
  defaultPrevented: boolean;
  isComposing?: boolean;
  target: EventTarget | null;
}

/**
 * Match non-VoiceOver keyboard shortcuts for Private Chat.
 *
 * - Never intercepts VoiceOver chords (`Control+Option`, i.e. `ctrlKey && altKey`).
 * - Never intercepts macOS Speak Selection (`Option+Escape`, i.e. `altKey && Escape`).
 * - Never hijacks `Option+Shift+ArrowUp/ArrowDown` inside editable inputs where
 *   macOS uses them for text selection.
 */
export function matchChatShortcut(
  event: ChatShortcutEventLike,
  options: { isBusy: boolean },
): ChatShortcutAction | null {
  if (event.defaultPrevented || event.isComposing) return null;

  // Plain Escape (no modifiers at all — never Option+Esc!) stops an active reply.
  if (
    !event.altKey &&
    !event.shiftKey &&
    !event.ctrlKey &&
    !event.metaKey &&
    (event.key === 'Escape' || event.code === 'Escape')
  ) {
    return options.isBusy ? 'stop' : null;
  }

  // All remaining chat shortcuts require Alt+Shift ONLY (zero Control/Meta -> zero VoiceOver conflict).
  if (!event.altKey || !event.shiftKey || event.ctrlKey || event.metaKey) {
    return null;
  }

  const editable =
    isEditableEventTarget(event.target) ||
    (typeof document !== 'undefined' && isEditableEventTarget(document.activeElement));

  const code = event.code;
  const lower = event.key.toLowerCase();

  if (code === 'KeyX' || lower === 'x') return 'stop';
  if (code === 'KeyL' || lower === 'l') return 'latest-reply';
  if (code === 'KeyM' || lower === 'm') return 'focus-composer';

  if (editable) return null;

  if (code === 'ArrowUp' || event.key === 'ArrowUp' || code === 'KeyK' || lower === 'k') {
    return 'prev-turn';
  }
  if (code === 'ArrowDown' || event.key === 'ArrowDown' || code === 'KeyJ' || lower === 'j') {
    return 'next-turn';
  }
  return null;
}
