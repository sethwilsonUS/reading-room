import {
  type FormEvent,
  type ReactNode,
  type RefObject,
  useEffect,
  useId,
  useRef,
  useState,
} from 'react';
import type { ChatLinkTargetCourse, ChatLinkTargetProject } from '../chatApi';

function getFocusableElements(container: HTMLElement): HTMLElement[] {
  const selector = [
    'a[href]',
    'button:not([disabled])',
    'input:not([disabled]):not([type="hidden"])',
    'select:not([disabled])',
    'textarea:not([disabled])',
    '[tabindex]:not([tabindex="-1"])',
  ].join(', ');
  const nodes = Array.from(container.querySelectorAll<HTMLElement>(selector));
  return nodes.filter((el) => {
    if (el.getAttribute('aria-hidden') === 'true') return false;
    if (el.hidden) return false;
    return el.tabIndex >= 0;
  });
}

interface AccessibleDialogProps {
  open: boolean;
  title: string;
  description: string;
  busy?: boolean;
  errorMessage?: string;
  returnFocusRef?: RefObject<HTMLElement | null>;
  initialFocusRef?: RefObject<HTMLElement | null>;
  suppressReturnFocusRef?: RefObject<boolean>;
  onClose: () => void;
  children: ReactNode;
}

export function AccessibleDialog({
  open,
  title,
  description,
  busy = false,
  errorMessage = '',
  returnFocusRef,
  initialFocusRef,
  suppressReturnFocusRef,
  onClose,
  children,
}: AccessibleDialogProps) {
  const headingId = useId();
  const descId = useId();
  const dialogRef = useRef<HTMLDivElement>(null);
  const headingRef = useRef<HTMLHeadingElement>(null);
  const wasOpenRef = useRef(false);
  const fallbackTriggerRef = useRef<HTMLElement | null>(null);

  useEffect(() => {
    let frameId: number | null = null;
    if (open && !wasOpenRef.current) {
      wasOpenRef.current = true;
      const active = document.activeElement;
      fallbackTriggerRef.current = active instanceof HTMLElement ? active : null;
      frameId = requestAnimationFrame(() => {
        const target = initialFocusRef?.current ?? headingRef.current ?? dialogRef.current;
        target?.focus();
      });
    } else if (!open && wasOpenRef.current) {
      wasOpenRef.current = false;
      const returnTarget = returnFocusRef?.current ?? fallbackTriggerRef.current;
      fallbackTriggerRef.current = null;
      if (suppressReturnFocusRef?.current) {
        suppressReturnFocusRef.current = false;
      } else {
        frameId = requestAnimationFrame(() => {
          const activeNow = document.activeElement;
          if (activeNow instanceof HTMLElement && activeNow.closest('[role="dialog"]')) {
            return;
          }
          if (returnTarget && document.contains(returnTarget)) {
            returnTarget.focus();
          }
        });
      }
    }
    return () => {
      if (frameId !== null) cancelAnimationFrame(frameId);
    };
  }, [open, initialFocusRef, returnFocusRef, suppressReturnFocusRef]);

  useEffect(() => {
    if (!open) return;
    function handleDocumentKeyDown(event: globalThis.KeyboardEvent) {
      if (event.key === 'Escape') {
        event.preventDefault();
        event.stopPropagation();
        if (!busy) onClose();
        return;
      }
      if (event.key === 'Tab' && dialogRef.current) {
        const focusable = getFocusableElements(dialogRef.current);
        if (focusable.length === 0) {
          event.preventDefault();
          return;
        }
        const first = focusable[0];
        const last = focusable[focusable.length - 1];
        const active = document.activeElement;
        if (event.shiftKey) {
          if (active === first || !dialogRef.current.contains(active)) {
            event.preventDefault();
            last.focus();
          }
        } else if (active === last || !dialogRef.current.contains(active)) {
          event.preventDefault();
          first.focus();
        }
      }
    }
    document.addEventListener('keydown', handleDocumentKeyDown, true);
    return () => {
      document.removeEventListener('keydown', handleDocumentKeyDown, true);
    };
  }, [open, busy, onClose]);

  if (!open) return null;

  return (
    <div
      className="chat-dialog-backdrop"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget && !busy) {
          onClose();
        }
      }}
    >
      <div
        ref={dialogRef}
        className="chat-dialog"
        role="dialog"
        aria-modal="true"
        aria-labelledby={headingId}
        aria-describedby={descId}
      >
        <div className="chat-dialog-header">
          <h2 id={headingId} ref={headingRef} tabIndex={-1}>
            {title}
          </h2>
          <button
            type="button"
            className="secondary chat-compact-button"
            disabled={busy}
            aria-label={`Close ${title}`}
            onClick={() => {
              if (!busy) onClose();
            }}
          >
            Close
          </button>
        </div>
        <p id={descId} className="hint chat-dialog-description">
          {description}
        </p>
        <div className="live-region" role="alert" aria-atomic="true">
          {errorMessage && (
            <div className="notice review-error chat-dialog-error">
              <p>{errorMessage}</p>
            </div>
          )}
        </div>
        <div className="chat-dialog-body">{children}</div>
      </div>
    </div>
  );
}

export interface StartProjectFromChatSubmitPayload {
  title: string;
  course_id?: string | null;
  description: string;
  work_record_enabled: boolean;
}

export function StartProjectFromChatDialog({
  open,
  sourceKind,
  chatTitle,
  turnCount,
  courseTitle,
  courses = [],
  busy = false,
  errorMessage = '',
  returnFocusRef,
  onClose,
  onSubmit,
}: {
  open: boolean;
  sourceKind: 'course' | 'private';
  chatTitle: string;
  turnCount: number;
  courseTitle?: string;
  courses?: ChatLinkTargetCourse[];
  busy?: boolean;
  errorMessage?: string;
  returnFocusRef?: RefObject<HTMLElement | null>;
  onClose: () => void;
  onSubmit: (payload: StartProjectFromChatSubmitPayload) => Promise<void> | void;
}) {
  const titleInputId = useId();
  const courseSelectId = useId();
  const descInputId = useId();
  const wrCheckboxId = useId();
  const titleInputRef = useRef<HTMLInputElement>(null);

  const wasOpenRef = useRef(false);
  const [projectTitle, setProjectTitle] = useState('');
  const [selectedCourseId, setSelectedCourseId] = useState('');
  const [description, setDescription] = useState('');
  const [workRecordEnabled, setWorkRecordEnabled] = useState(true);
  const [localError, setLocalError] = useState('');

  useEffect(() => {
    if (open && !wasOpenRef.current) {
      setProjectTitle('');
      setSelectedCourseId('');
      setDescription('');
      setWorkRecordEnabled(true);
      setLocalError('');
    }
    wasOpenRef.current = open;
  }, [open]);

  const turnWord = turnCount === 1 ? 'turn' : 'turns';
  const dialogDescription =
    sourceKind === 'course'
      ? `Create a new project inside ${courseTitle ?? 'this course'} and link “${chatTitle}” whole (${turnCount} ${turnWord}). Every turn keeps its original timestamp and is marked as linked after the fact. Selected turns can never be linked.`
      : `Create a new project from private chat “${chatTitle}” and link the whole chat (${turnCount} ${turnWord}) with original timestamps preserved. Once linked to a project, this private chat can no longer be deleted. Selected turns can never be linked.`;

  async function handleFormSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy) return;
    const trimmedTitle = projectTitle.trim();
    if (!trimmedTitle) {
      setLocalError('Enter a project title before starting a project.');
      titleInputRef.current?.focus();
      return;
    }
    setLocalError('');
    await onSubmit({
      title: trimmedTitle,
      course_id: sourceKind === 'private' ? selectedCourseId || null : undefined,
      description: description.trim(),
      work_record_enabled: workRecordEnabled,
    });
  }

  return (
    <AccessibleDialog
      open={open}
      title="Start a project from this chat"
      description={dialogDescription}
      busy={busy}
      errorMessage={localError || errorMessage}
      returnFocusRef={returnFocusRef}
      initialFocusRef={titleInputRef}
      onClose={onClose}
    >
      <form
        className="editor-form chat-dialog-form"
        onSubmit={(event) => void handleFormSubmit(event)}
      >
        <label htmlFor={titleInputId}>Project title</label>
        <input
          ref={titleInputRef}
          id={titleInputId}
          type="text"
          value={projectTitle}
          maxLength={240}
          required
          disabled={busy}
          onChange={(event) => setProjectTitle(event.target.value)}
        />

        {sourceKind === 'private' && (
          <>
            <label htmlFor={courseSelectId}>Course (optional)</label>
            <select
              id={courseSelectId}
              value={selectedCourseId}
              disabled={busy}
              onChange={(event) => setSelectedCourseId(event.target.value)}
            >
              <option value="">Standalone project (no course)</option>
              {courses.map((course) => (
                <option key={course.id} value={course.id}>
                  {course.title}
                  {course.term ? ` (${course.term})` : ''}
                </option>
              ))}
            </select>
          </>
        )}

        <label htmlFor={descInputId}>
          Description <span className="optional">(optional)</span>
        </label>
        <textarea
          id={descInputId}
          rows={3}
          maxLength={4000}
          value={description}
          disabled={busy}
          onChange={(event) => setDescription(event.target.value)}
        />

        <label className="checkbox-label" htmlFor={wrCheckboxId}>
          <input
            id={wrCheckboxId}
            type="checkbox"
            checked={workRecordEnabled}
            disabled={busy}
            onChange={(event) => setWorkRecordEnabled(event.target.checked)}
          />
          <span>
            Keep a work record for this project (recommended so linked turns are recorded)
          </span>
        </label>

        <div className="chat-dialog-actions">
          <button type="submit" disabled={busy}>
            {busy ? 'Starting project…' : 'Start project and link whole chat'}
          </button>
          <button
            type="button"
            className="secondary"
            disabled={busy}
            onClick={() => {
              if (!busy) onClose();
            }}
          >
            Cancel
          </button>
        </div>
      </form>
    </AccessibleDialog>
  );
}

export function LinkChatToProjectDialog({
  open,
  sourceKind,
  chatTitle,
  turnCount,
  courseTitle,
  projects,
  projectsUnavailable = false,
  projectsError = '',
  busy = false,
  errorMessage = '',
  returnFocusRef,
  onClose,
  onSubmit,
  onSwitchToStartProject,
}: {
  open: boolean;
  sourceKind: 'course' | 'private';
  chatTitle: string;
  turnCount: number;
  courseTitle?: string;
  projects: ChatLinkTargetProject[];
  projectsUnavailable?: boolean;
  projectsError?: string;
  busy?: boolean;
  errorMessage?: string;
  returnFocusRef?: RefObject<HTMLElement | null>;
  onClose: () => void;
  onSubmit: (projectId: string) => Promise<void> | void;
  onSwitchToStartProject?: () => void;
}) {
  const selectId = useId();
  const selectRef = useRef<HTMLSelectElement>(null);
  const startButtonRef = useRef<HTMLButtonElement>(null);
  const cancelButtonRef = useRef<HTMLButtonElement>(null);

  const wasOpenRef = useRef(false);
  const suppressReturnFocusRef = useRef(false);
  const [selectedProjectId, setSelectedProjectId] = useState('');
  const [localError, setLocalError] = useState('');

  useEffect(() => {
    if (open && !wasOpenRef.current) {
      suppressReturnFocusRef.current = false;
      setSelectedProjectId(projects[0]?.id ?? '');
      setLocalError('');
    }
    wasOpenRef.current = open;
  }, [open, projects]);

  const turnWord = turnCount === 1 ? 'turn' : 'turns';
  const dialogDescription =
    sourceKind === 'course'
      ? `Link “${chatTitle}” whole (${turnCount} ${turnWord}) to an active project in ${courseTitle ?? 'this course'}. All turns keep their original timestamps and are marked as linked after the fact. Selected turns can never be linked.`
      : `Link private chat “${chatTitle}” whole (${turnCount} ${turnWord}) to an active project. All turns keep their original timestamps and are marked as linked after the fact. Once linked, this private chat can no longer be deleted. Selected turns can never be linked.`;

  async function handleFormSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy) return;
    if (!selectedProjectId) {
      setLocalError('Choose a project before linking this chat.');
      selectRef.current?.focus();
      return;
    }
    setLocalError('');
    await onSubmit(selectedProjectId);
  }

  const unavailableMessage = projectsUnavailable
    ? projectsError.trim() ||
      'Projects could not be loaded right now. Check library storage or reload before linking to an existing project.'
    : '';

  return (
    <AccessibleDialog
      open={open}
      title="Link this chat to a project"
      description={dialogDescription}
      busy={busy}
      errorMessage={localError || errorMessage || unavailableMessage}
      returnFocusRef={returnFocusRef}
      suppressReturnFocusRef={suppressReturnFocusRef}
      initialFocusRef={
        projectsUnavailable ? cancelButtonRef : projects.length > 0 ? selectRef : startButtonRef
      }
      onClose={onClose}
    >
      {projectsUnavailable ? (
        <div className="chat-dialog-empty">
          <p>
            Existing projects could not be listed right now, so this dialog cannot show your
            available link targets.
          </p>
          <div className="chat-dialog-actions">
            <button
              ref={cancelButtonRef}
              type="button"
              className="secondary"
              disabled={busy}
              onClick={() => {
                if (!busy) onClose();
              }}
            >
              Close
            </button>
          </div>
        </div>
      ) : projects.length === 0 ? (
        <div className="chat-dialog-empty">
          <p>
            {sourceKind === 'course'
              ? `No active projects exist in ${courseTitle ?? 'this course'} yet.`
              : 'No active projects exist yet.'}{' '}
            You can start a new project directly from this chat instead.
          </p>
          <div className="chat-dialog-actions">
            {onSwitchToStartProject && (
              <button
                ref={startButtonRef}
                type="button"
                disabled={busy}
                onClick={() => {
                  suppressReturnFocusRef.current = true;
                  onSwitchToStartProject();
                }}
              >
                Start a project from this chat
              </button>
            )}
            <button
              type="button"
              className="secondary"
              disabled={busy}
              onClick={() => {
                if (!busy) onClose();
              }}
            >
              Cancel
            </button>
          </div>
        </div>
      ) : (
        <form
          className="editor-form chat-dialog-form"
          onSubmit={(event) => void handleFormSubmit(event)}
        >
          <label htmlFor={selectId}>
            {sourceKind === 'course' ? 'Project in this course' : 'Project'}
          </label>
          <select
            ref={selectRef}
            id={selectId}
            value={selectedProjectId}
            disabled={busy}
            onChange={(event) => setSelectedProjectId(event.target.value)}
          >
            {projects.map((proj) => (
              <option key={proj.id} value={proj.id}>
                {proj.title}
                {proj.course_title && sourceKind === 'private' ? ` — ${proj.course_title}` : ''} (
                {proj.work_record_enabled ? 'Work record on' : 'Work record off'})
              </option>
            ))}
          </select>

          <div className="chat-dialog-actions">
            <button type="submit" disabled={busy}>
              {busy ? 'Linking…' : 'Link whole chat'}
            </button>
            <button
              type="button"
              className="secondary"
              disabled={busy}
              onClick={() => {
                if (!busy) onClose();
              }}
            >
              Cancel
            </button>
          </div>
        </form>
      )}
    </AccessibleDialog>
  );
}

export interface CourseChatLinkCandidateItem {
  id: string;
  title: string;
  turn_count: number;
  level_label?: string;
  updated_at?: string;
}

const EMPTY_SELECTED_IDS: string[] = [];

export function CourseChatsLinkPromptDialog({
  open,
  courseTitle,
  projectTitle,
  chats,
  initialSelectedIds = EMPTY_SELECTED_IDS,
  busy = false,
  errorMessage = '',
  returnFocusRef,
  onClose,
  onCreateWithLinkedChats,
  onCreateWithoutLinking,
}: {
  open: boolean;
  courseTitle: string;
  projectTitle: string;
  chats: CourseChatLinkCandidateItem[];
  initialSelectedIds?: string[];
  busy?: boolean;
  errorMessage?: string;
  returnFocusRef?: RefObject<HTMLElement | null>;
  onClose: () => void;
  onCreateWithLinkedChats: (chatIds: string[]) => Promise<void> | void;
  onCreateWithoutLinking: () => Promise<void> | void;
}) {
  const firstCheckboxRef = useRef<HTMLInputElement>(null);
  const skipButtonRef = useRef<HTMLButtonElement>(null);
  const wasOpenRef = useRef(false);
  const [selectedIds, setSelectedIds] = useState<string[]>(initialSelectedIds);

  useEffect(() => {
    if (open && !wasOpenRef.current) {
      setSelectedIds(initialSelectedIds);
    }
    wasOpenRef.current = open;
  }, [open, initialSelectedIds]);

  function toggleChat(chatId: string) {
    setSelectedIds((prev) =>
      prev.includes(chatId) ? prev.filter((item) => item !== chatId) : [...prev, chatId],
    );
  }

  return (
    <AccessibleDialog
      open={open}
      title="Link existing course chats?"
      description={`“${courseTitle}” has ${chats.length} unlinked course ${
        chats.length === 1 ? 'chat' : 'chats'
      }. Choose any whole course chats to link to “${projectTitle || 'this new project'}”. Original turn timestamps are preserved and marked as linked after the fact; selected turns can never be linked.`}
      busy={busy}
      errorMessage={errorMessage}
      returnFocusRef={returnFocusRef}
      initialFocusRef={chats.length > 0 ? firstCheckboxRef : skipButtonRef}
      onClose={onClose}
    >
      <fieldset className="chat-dialog-checklist">
        <legend>Unlinked course chats in {courseTitle}</legend>
        <ul className="chat-dialog-chat-list">
          {chats.map((chat, idx) => {
            const checked = selectedIds.includes(chat.id);
            const turnWord = chat.turn_count === 1 ? 'turn' : 'turns';
            return (
              <li key={chat.id}>
                <label className="checkbox-label">
                  <input
                    ref={idx === 0 ? firstCheckboxRef : undefined}
                    type="checkbox"
                    checked={checked}
                    disabled={busy}
                    onChange={() => toggleChat(chat.id)}
                  />
                  <span>
                    <strong>{chat.title}</strong> ({chat.turn_count} {turnWord}
                    {chat.level_label ? ` · ${chat.level_label}` : ''})
                  </span>
                </label>
              </li>
            );
          })}
        </ul>
      </fieldset>
      <div className="chat-dialog-actions">
        <button
          type="button"
          disabled={busy || selectedIds.length === 0}
          onClick={() => void onCreateWithLinkedChats(selectedIds)}
        >
          {busy
            ? 'Creating project…'
            : `Create project and link ${selectedIds.length} ${
                selectedIds.length === 1 ? 'chat' : 'chats'
              }`}
        </button>
        <button
          ref={skipButtonRef}
          type="button"
          className="secondary"
          disabled={busy}
          onClick={() => void onCreateWithoutLinking()}
        >
          Create project without linking
        </button>
        <button
          type="button"
          className="secondary"
          disabled={busy}
          onClick={() => {
            if (!busy) onClose();
          }}
        >
          Cancel
        </button>
      </div>
    </AccessibleDialog>
  );
}
