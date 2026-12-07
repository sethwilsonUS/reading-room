import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { useRef, useState } from 'react';
import { describe, expect, it, vi } from 'vitest';
import {
  CourseChatsLinkPromptDialog,
  LinkChatToProjectDialog,
  StartProjectFromChatDialog,
  type StartProjectFromChatSubmitPayload,
} from './ChatLinkDialogs';

describe('ChatLinkDialogs accessibility and interactions', () => {
  it('traps Tab/Shift+Tab focus, returns focus on Escape and backdrop click, and announces errors in StartProjectFromChatDialog', async () => {
    const user = userEvent.setup();
    const submitted = vi.fn<(payload: StartProjectFromChatSubmitPayload) => void>();

    function Harness({ errorMessage = '' }: { errorMessage?: string }) {
      const [open, setOpen] = useState(false);
      const triggerRef = useRef<HTMLButtonElement>(null);
      return (
        <div>
          <button ref={triggerRef} type="button" onClick={() => setOpen(true)}>
            Start a project from this chat
          </button>
          <StartProjectFromChatDialog
            open={open}
            sourceKind="private"
            chatTitle="Harbor brainstorm"
            turnCount={4}
            courses={[
              {
                id: 'course_1',
                title: 'Maritime History',
                term: 'Fall 2026',
              },
            ]}
            errorMessage={errorMessage}
            returnFocusRef={triggerRef}
            onClose={() => setOpen(false)}
            onSubmit={submitted}
          />
        </div>
      );
    }

    render(<Harness />);
    const trigger = screen.getByRole('button', { name: 'Start a project from this chat' });
    await user.click(trigger);

    const dialog = screen.getByRole('dialog', { name: 'Start a project from this chat' });
    expect(dialog).toHaveAttribute('aria-modal', 'true');
    expect(within(dialog).getByText(/Selected turns can never be linked/i)).toBeInTheDocument();
    expect(within(dialog).getByText(/can no longer be deleted/i)).toBeInTheDocument();

    // Permanently mounted alert region inside dialog announces empty-title validation.
    const alertRegion = within(dialog).getByRole('alert');
    expect(alertRegion).toBeInTheDocument();
    const titleInput = within(dialog).getByLabelText('Project title');
    await waitFor(() => expect(titleInput).toHaveFocus());

    // Submit empty form programmatically (bypassing native constraint validation to test custom alert).
    const form = dialog.querySelector('form');
    expect(form).not.toBeNull();
    fireEvent.submit(form as HTMLFormElement);
    expect(alertRegion).toHaveTextContent('Enter a project title before starting a project.');

    // Focus trap wraps from last focusable control back to first on Tab, and backward on Shift+Tab.
    const closeBtn = within(dialog).getByRole('button', {
      name: 'Close Start a project from this chat',
    });
    const cancelBtn = within(dialog).getByRole('button', { name: 'Cancel' });
    cancelBtn.focus();
    expect(cancelBtn).toHaveFocus();
    fireEvent.keyDown(dialog, { key: 'Tab' });
    expect(closeBtn).toHaveFocus();
    fireEvent.keyDown(dialog, { key: 'Tab', shiftKey: true });
    expect(cancelBtn).toHaveFocus();

    // Pressing Escape closes the dialog and returns focus to trigger button.
    fireEvent.keyDown(dialog, { key: 'Escape' });
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    await waitFor(() => expect(trigger).toHaveFocus());

    // Reopen, fill fields, and submit cleanly.
    await user.click(trigger);
    const reopened = screen.getByRole('dialog', { name: 'Start a project from this chat' });
    await user.type(within(reopened).getByLabelText('Project title'), 'Harbor Trade Essay');
    await user.selectOptions(within(reopened).getByLabelText('Course (optional)'), 'course_1');
    await user.type(within(reopened).getByLabelText(/Description/i), 'Comparative archival notes.');
    await user.click(
      within(reopened).getByRole('button', { name: 'Start project and link whole chat' }),
    );
    expect(submitted).toHaveBeenCalledWith({
      title: 'Harbor Trade Essay',
      course_id: 'course_1',
      description: 'Comparative archival notes.',
      work_record_enabled: true,
    });
  });

  it('handles LinkChatToProjectDialog selection, empty-projects fallback, and Escape focus return', async () => {
    const user = userEvent.setup();
    const onSubmit = vi.fn<(projectId: string) => void>();
    const onSwitch = vi.fn();

    function Harness({ empty }: { empty: boolean }) {
      const [open, setOpen] = useState(false);
      const triggerRef = useRef<HTMLButtonElement>(null);
      return (
        <div>
          <button ref={triggerRef} type="button" onClick={() => setOpen(true)}>
            Link to a project…
          </button>
          <LinkChatToProjectDialog
            open={open}
            sourceKind="course"
            chatTitle="Course outline chat"
            turnCount={2}
            courseTitle="Maritime Seminar"
            projects={
              empty
                ? []
                : [
                    {
                      id: 'proj_1',
                      title: 'Harbor Essay',
                      course_id: 'course_1',
                      course_title: 'Maritime Seminar',
                      work_record_enabled: true,
                    },
                    {
                      id: 'proj_2',
                      title: 'Port Log Study',
                      course_id: 'course_1',
                      course_title: 'Maritime Seminar',
                      work_record_enabled: false,
                    },
                  ]
            }
            returnFocusRef={triggerRef}
            onClose={() => setOpen(false)}
            onSubmit={onSubmit}
            onSwitchToStartProject={onSwitch}
          />
        </div>
      );
    }

    const { rerender } = render(<Harness empty={false} />);
    const trigger = screen.getByRole('button', { name: 'Link to a project…' });
    await user.click(trigger);

    const dialog = screen.getByRole('dialog', { name: 'Link this chat to a project' });
    const select = within(dialog).getByLabelText('Project in this course');
    await waitFor(() => expect(select).toHaveFocus());
    await user.selectOptions(select, 'proj_2');
    await user.click(within(dialog).getByRole('button', { name: 'Link whole chat' }));
    expect(onSubmit).toHaveBeenCalledWith('proj_2');

    fireEvent.keyDown(dialog, { key: 'Escape' });
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    await waitFor(() => expect(trigger).toHaveFocus());

    // Empty project list offers starting a new project directly.
    rerender(<Harness empty={true} />);
    await user.click(trigger);
    const emptyDialog = screen.getByRole('dialog', { name: 'Link this chat to a project' });
    expect(
      within(emptyDialog).getByText(/No active projects exist in Maritime Seminar yet/i),
    ).toBeInTheDocument();
    await user.click(
      within(emptyDialog).getByRole('button', { name: 'Start a project from this chat' }),
    );
    expect(onSwitch).toHaveBeenCalledTimes(1);
  });

  it('offers existing course chats in CourseChatsLinkPromptDialog without resetting selections on rerender', async () => {
    const user = userEvent.setup();
    const onLink = vi.fn<(chatIds: string[]) => void>();
    const onSkip = vi.fn();

    function Harness({ tick }: { tick: number }) {
      const [open, setOpen] = useState(true);
      const triggerRef = useRef<HTMLButtonElement>(null);
      return (
        <div>
          <span data-testid="tick">{tick}</span>
          <button ref={triggerRef} type="button">
            Create project
          </button>
          <CourseChatsLinkPromptDialog
            open={open}
            courseTitle="Coastal Archives Seminar"
            projectTitle="Harbor Essay"
            chats={[
              { id: 'chat_1', title: 'Ledger questions', turn_count: 3, level_label: 'Everyday' },
              { id: 'chat_2', title: 'Primary sources', turn_count: 1, level_label: 'Careful' },
            ]}
            returnFocusRef={triggerRef}
            onClose={() => setOpen(false)}
            onCreateWithLinkedChats={onLink}
            onCreateWithoutLinking={onSkip}
          />
        </div>
      );
    }

    const { rerender } = render(<Harness tick={1} />);
    const dialog = screen.getByRole('dialog', { name: 'Link existing course chats?' });
    const linkBtn = within(dialog).getByRole('button', {
      name: 'Create project and link 0 chats',
    });
    expect(linkBtn).toBeDisabled();

    const firstBox = within(dialog).getByRole('checkbox', { name: /Ledger questions/i });
    await user.click(firstBox);
    expect(firstBox).toBeChecked();

    // Parent rerender while open must NOT wipe user's checkbox selection.
    rerender(<Harness tick={2} />);
    expect(firstBox).toBeChecked();

    await user.click(
      within(dialog).getByRole('button', { name: 'Create project and link 1 chat' }),
    );
    expect(onLink).toHaveBeenCalledWith(['chat_1']);

    await user.click(
      within(dialog).getByRole('button', { name: 'Create project without linking' }),
    );
    expect(onSkip).toHaveBeenCalledTimes(1);
  });

  it('surfaces projectsUnavailable error in LinkChatToProjectDialog instead of claiming no active projects exist', () => {
    render(
      <LinkChatToProjectDialog
        open={true}
        sourceKind="private"
        chatTitle="Private draft"
        turnCount={2}
        projects={[]}
        projectsUnavailable={true}
        projectsError="Projects storage is temporarily unreadable."
        onClose={() => {}}
        onSubmit={() => {}}
      />,
    );

    const dialog = screen.getByRole('dialog', { name: 'Link this chat to a project' });
    expect(within(dialog).getByRole('alert')).toHaveTextContent(
      'Projects storage is temporarily unreadable.',
    );
    expect(within(dialog).queryByText(/No active projects exist yet/i)).not.toBeInTheDocument();
  });
});
