import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { AssistantBudgetMeterData } from '../api';
import * as chatApi from '../chatApi';
import type {
  CourseChatDetail,
  CourseChatRetentionInfo,
  CourseChatWorkspaceData,
  ProjectChatTurn,
} from '../chatApi';
import { CourseChatPage } from './CourseChatPage';

function makeMeter(): AssistantBudgetMeterData {
  return {
    accepted: true,
    accepted_at: '2026-12-07T08:00:00Z',
    approval_evidence: 'Accepted in settings',
    suggested_monthly_usd: '10',
    base_monthly_usd: '10',
    raised_this_month_usd: '0',
    effective_limit_usd: '10',
    spent_or_reserved_usd: '0.05',
    remaining_usd: '9.95',
    spent_display: '$0.05',
    limit_display: '$10',
    remaining_display: '$9.95',
    percent_used: 0.5,
    threshold_level: 'normal',
    at_limit: false,
    can_spend: true,
    paused_reason: null,
    summary_text: 'AI assistant this month: $0.05 of $10',
    announcement_text: null,
    announcement_key: null,
    period: '2026-12',
    timezone: 'UTC',
    timezone_inherited: true,
    resets_at: '2027-01-01',
    requests: 1,
    actual_tokens: 80,
    uncertain_reservations: 0,
    estimated_holds: 0,
    raises: [],
    suggested_raise_usd: '5',
    can_raise: true,
    tool_step_cap: 8,
    careful_cost_note: 'about 4× the cost per message',
    unavailable: false,
    error: null,
  };
}

function makeWorkspace(retentionOverride?: CourseChatRetentionInfo): CourseChatWorkspaceData {
  const retention: CourseChatRetentionInfo = retentionOverride ?? {
    retain_until: '2027-06-01',
    evaluated_date: '2026-12-07',
    window_state: 'active',
    deletion_blocked: true,
    block_code: 'course_retention_active',
    block_reason: 'Course chats cannot be deleted through 2027-06-01.',
    status_summary: 'Protected from deletion through 2027-06-01.',
    auto_delete: false,
  };
  return {
    course: {
      id: 'course_harbor_1',
      title: 'Archival Harbor Studies',
      term: 'Fall 2026',
      archived: false,
      retain_until: retention.retain_until,
      retention,
    },
    chats: [
      {
        id: 'chat_aaaa1111222233334444',
        home_kind: 'course',
        origin_home_kind: 'course',
        course_id: 'course_harbor_1',
        title: 'Harbor ledger notes',
        title_custom: true,
        level: 'everyday',
        level_label: 'Everyday',
        turn_count: 2,
        latest_path_turn_count: 2,
        branch_count: 0,
        deletable: !retention.deletion_blocked,
        delete_blocked_reason: retention.deletion_blocked ? retention.block_reason : '',
        retention_window_state: retention.window_state,
        retain_until: retention.retain_until,
        created_at: '2026-12-06T10:00:00Z',
        updated_at: '2026-12-06T10:05:00Z',
      },
    ],
    linked_chats: [
      {
        id: 'chat_bbbb1111222233334444',
        origin_home_kind: 'course',
        source_course_id: 'course_harbor_1',
        title: 'Already linked brainstorm',
        level: 'everyday',
        level_label: 'Everyday',
        turn_count: 4,
        linked_project_id: 'project_existing_1',
        linked_project_title: 'Harbor Logistics Paper',
        linked_at: '2026-12-06T12:00:00Z',
        link_entry_id: 'wre_link_1',
        started_project_from_chat: true,
        work_record_recorded: true,
        deletable: false,
        delete_blocked_reason: 'Linked to Harbor Logistics Paper.',
        created_at: '2026-12-06T11:30:00Z',
        updated_at: '2026-12-06T12:00:00Z',
      },
    ],
    course_projects: [
      {
        id: 'project_existing_1',
        title: 'Harbor Logistics Paper',
        course_id: 'course_harbor_1',
        course_title: 'Archival Harbor Studies',
        work_record_enabled: true,
      },
    ],
    active_chat: {
      id: 'chat_aaaa1111222233334444',
      home_kind: 'course',
      origin_home_kind: 'course',
      course_id: 'course_harbor_1',
      title: 'Harbor ledger notes',
      title_custom: true,
      level: 'everyday',
      level_label: 'Everyday',
      turn_count: 2,
      latest_path_turn_count: 2,
      branch_count: 0,
      deletable: !retention.deletion_blocked,
      delete_blocked_reason: retention.deletion_blocked ? retention.block_reason : '',
      retention_window_state: retention.window_state,
      retain_until: retention.retain_until,
      created_at: '2026-12-06T10:00:00Z',
      updated_at: '2026-12-06T10:05:00Z',
      turns: [
        {
          id: 'turn_11112222333344445555',
          chat_id: 'chat_aaaa1111222233334444',
          turn_index: 1,
          role: 'user',
          content: 'How should I group archival harbor ledgers?',
          provider: 'openai',
          model: 'gpt-6.2-sol',
          requested_model: 'gpt-6.2-sol',
          level: 'everyday',
          level_label: 'Everyday',
          instruction_version: 'reading-room-course-v1',
          status: 'completed',
          reply_received: true,
          status_reason: null,
          finish_reason: null,
          request_id: 'req_1',
          parent_turn_id: null,
          replaces_turn_id: null,
          regenerates_turn_id: null,
          work_record_entry_id: null,
          work_record_seq: null,
          work_record_recorded: false,
          linked_after_the_fact: false,
          linked_at: null,
          link_entry_id: null,
          usage: null,
          cost_usd: null,
          cost_basis: null,
          outgoing_check: null,
          has_restored_withheld: false,
          policy_declines: [],
          created_at: '2026-12-06T10:01:00Z',
          branch_index: 1,
          branch_count: 1,
          sibling_turn_ids: ['turn_11112222333344445555'],
          on_latest_path: true,
          has_assistant_reply: true,
        },
        {
          id: 'turn_22223333444455556666',
          chat_id: 'chat_aaaa1111222233334444',
          turn_index: 2,
          role: 'assistant',
          content: 'Group them first by port jurisdiction and fiscal year.',
          provider: 'openai',
          model: 'gpt-6.2-sol',
          requested_model: 'gpt-6.2-sol',
          level: 'everyday',
          level_label: 'Everyday',
          instruction_version: 'reading-room-course-v1',
          status: 'completed',
          reply_received: true,
          status_reason: null,
          finish_reason: 'stop',
          request_id: 'req_1',
          parent_turn_id: 'turn_11112222333344445555',
          replaces_turn_id: null,
          regenerates_turn_id: null,
          work_record_entry_id: null,
          work_record_seq: null,
          work_record_recorded: false,
          linked_after_the_fact: false,
          linked_at: null,
          link_entry_id: null,
          usage: null,
          cost_usd: '0.000200',
          cost_basis: 'actual',
          outgoing_check: null,
          has_restored_withheld: false,
          policy_declines: [],
          created_at: '2026-12-06T10:01:12Z',
          branch_index: 1,
          branch_count: 1,
          sibling_turn_ids: ['turn_22223333444455556666'],
          on_latest_path: true,
          has_assistant_reply: false,
        },
      ],
      all_turns: [],
      latest_path_turn_ids: ['turn_11112222333344445555', 'turn_22223333444455556666'],
    },
    chats_unavailable: false,
    chats_error: '',
    assistant: {
      enabled: true,
      provider: 'openai',
      provider_display_name: 'OpenAI',
      default_level: 'everyday',
      credential_present: true,
      credential_source_label: 'Saved key',
      can_chat: true,
      blocker_reason: '',
      instruction_version: 'reading-room-course-v1',
      instruction_doc_path: 'docs/assistant-instructions.md',
      catalog_version: '2026-04',
      level_options: [
        {
          level: 'everyday',
          label: 'Everyday',
          model_id: 'gpt-6.2-sol',
          display_name: 'GPT-6.2 Sol',
          description: 'Fast everyday help',
          input_usd_per_million: '1.00',
          output_usd_per_million: '4.00',
          cost_note: null,
        },
        {
          level: 'careful',
          label: 'Careful',
          model_id: 'gpt-6.2-astra',
          display_name: 'GPT-6.2 Astra',
          description: 'Deeper careful analysis',
          input_usd_per_million: '4.00',
          output_usd_per_million: '16.00',
          cost_note: 'about 4× the cost per message',
        },
      ],
    },
    budget: makeMeter(),
    policy: {
      scope_kind: 'course',
      scope_id: 'course_harbor_1',
      scope_title: 'Archival Harbor Studies',
      course_id: 'course_harbor_1',
      course_title: 'Archival Harbor Studies',
      forbid_all_ai: false,
      forbid_all_ai_source: 'none',
      forbid_all_ai_source_label: 'Not set',
      forbid_all_ai_reason: null,
      forbid_proofreading: false,
      forbid_proofreading_source: 'none',
      forbid_proofreading_source_label: 'Not set',
      tool_rule_enforcement_label: 'Enforced in code',
      activity_rule_enforcement_label: 'Instruction the assistant follows',
      activity_rule_enforcement_note:
        'Activity rules are instructions the assistant follows in course and project chats.',
      activity_rules: [
        {
          key: 'brainstorming_and_qa',
          label: 'Brainstorming and Q&A',
          description: 'Explore ideas and questions.',
          allowed: true,
          course_allowed: true,
          project_allowed: null,
          source: 'course',
          source_label: 'Course policy',
          enforcement: 'instruction',
          enforcement_label: 'Instruction the assistant follows',
          blocked_by_forbid_all_ai: false,
        },
        {
          key: 'writing_paper_text',
          label: 'Writing paper text',
          description: 'Draft paper prose.',
          allowed: false,
          course_allowed: false,
          project_allowed: null,
          source: 'course',
          source_label: 'Course policy',
          enforcement: 'instruction',
          enforcement_label: 'Instruction the assistant follows',
          blocked_by_forbid_all_ai: false,
        },
      ],
      effective_activity_rules: {
        brainstorming_and_qa: true,
        outlining: true,
        draft_feedback: false,
        writing_paper_text: false,
      },
      activity_rule_sources: {
        brainstorming_and_qa: 'course',
        outlining: 'course',
        draft_feedback: 'course',
        writing_paper_text: 'course',
      },
      disallowed_activity_rules: ['draft_feedback', 'writing_paper_text'],
      allowed_activity_rules: ['brainstorming_and_qa', 'outlining'],
      syllabus_ai_statement: 'Students must draft every paragraph themselves.',
      project_ai_policy_text: '',
      effective_citation_style: 'chicago',
      effective_citation_style_label: 'Chicago',
      active_override_count: 0,
      active_override_rules: [],
    },
  };
}

function ProjectChatEcho() {
  const loc = useLocation();
  const state = loc.state as { linkAnnouncement?: string } | null;
  return (
    <div>
      <h1>Project Chat Target</h1>
      <p data-testid="announcement">{state?.linkAnnouncement ?? ''}</p>
    </div>
  );
}

describe('CourseChatPage', () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('shows retention protection blocking deletion, lists linked course chats, and runs accessible Start-project & Link dialogs', async () => {
    const user = userEvent.setup();
    const ws = makeWorkspace();
    vi.spyOn(chatApi, 'apiGetCourseChatWorkspace').mockResolvedValue(ws);
    if (ws.active_chat) {
      vi.spyOn(chatApi, 'apiGetCourseChat').mockResolvedValue(ws.active_chat);
    }
    vi.spyOn(chatApi, 'apiStartProjectFromCourseChat').mockResolvedValue({
      ok: true,
      replayed: false,
      message: 'Started project “New Harbor Essay” and linked “Harbor ledger notes” whole.',
      project: { id: 'project_new_1', title: 'New Harbor Essay' },
      project_id: 'project_new_1',
      project_title: 'New Harbor Essay',
      course_id: 'course_harbor_1',
      work_record_enabled: true,
      chat: {
        id: 'chat_aaaa1111222233334444',
        home_kind: 'project',
        origin_home_kind: 'course',
        project_id: 'project_new_1',
        title: 'Harbor ledger notes',
        title_custom: true,
        level: 'everyday',
        level_label: 'Everyday',
        turn_count: 2,
        latest_path_turn_count: 2,
        recorded_turn_count: 2,
        branch_count: 0,
        work_record_enabled: true,
        belongs_to_work_record: true,
        deletable: false,
        delete_blocked_reason: 'Linked to project.',
        linked_at: '2026-12-07T15:00:00Z',
        link_entry_id: 'wre_2',
        linked_from_course_id: 'course_harbor_1',
        linked_from_course_title: 'Archival Harbor Studies',
        started_project_from_chat: true,
        created_at: '2026-12-06T10:00:00Z',
        updated_at: '2026-12-07T15:00:00Z',
        turns: [],
        all_turns: [],
        latest_path_turn_ids: [],
      },
      link: {
        chat_id: 'chat_aaaa1111222233334444',
        project_id: 'project_new_1',
        source_home_kind: 'course',
        source_course_id: 'course_harbor_1',
        linked_at: '2026-12-07T15:00:00Z',
        started_project_from_chat: true,
        work_record_recorded: true,
        link_entry_id: 'wre_2',
        link_entry_seq: 2,
        linked_turn_count: 2,
        replayed: false,
      },
    });

    render(
      <MemoryRouter initialEntries={['/courses/course_harbor_1/chat/chat_aaaa1111222233334444']}>
        <Routes>
          <Route path="/courses/:courseId/chat/:chatId" element={<CourseChatPage />} />
          <Route path="/projects/:projectId/chat/:chatId" element={<ProjectChatEcho />} />
        </Routes>
      </MemoryRouter>,
    );

    expect(
      await screen.findByRole('heading', {
        level: 1,
        name: /Course chats — Archival Harbor Studies/i,
      }),
    ).toBeInTheDocument();

    // Retention protection blocks deletion while active.
    expect(screen.getByText(/Protected by course retention/i)).toBeInTheDocument();
    expect(
      screen.queryByRole('button', { name: /Delete Harbor ledger notes/i }),
    ).not.toBeInTheDocument();

    // Linked course chats section shows previously linked chat.
    expect(screen.getByText('Already linked brainstorm')).toBeInTheDocument();
    expect(screen.getByText(/Harbor Logistics Paper/i)).toBeInTheDocument();

    // Link dialog opens, traps Escape, and returns focus to trigger button.
    const linkBtn = await screen.findByRole('button', { name: 'Link to a project…' });
    await user.click(linkBtn);
    const linkDialog = screen.getByRole('dialog', { name: 'Link this chat to a project' });
    fireEvent.keyDown(linkDialog, { key: 'Escape' });
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    await waitFor(() => expect(linkBtn).toHaveFocus());

    // Start a project from this chat navigates to project chat with linkAnnouncement state.
    const startBtn = screen.getByRole('button', { name: 'Start a project from this chat' });
    await user.click(startBtn);
    const startDialog = screen.getByRole('dialog', { name: 'Start a project from this chat' });
    await user.type(within(startDialog).getByLabelText('Project title'), 'New Harbor Essay');
    await user.click(
      within(startDialog).getByRole('button', { name: 'Start project and link whole chat' }),
    );

    expect(await screen.findByRole('heading', { name: 'Project Chat Target' })).toBeInTheDocument();
    expect(screen.getByTestId('announcement')).toHaveTextContent(
      'Started project “New Harbor Essay” and linked “Harbor ledger notes” whole.',
    );
  });

  it('allows confirmed deletion of an unlinked course chat once the course retention window has elapsed', async () => {
    const user = userEvent.setup();
    const ws = makeWorkspace({
      retain_until: '2025-05-01',
      evaluated_date: '2026-12-07',
      window_state: 'elapsed',
      deletion_blocked: false,
      block_code: null,
      block_reason: '',
      status_summary: 'This course’s retention period ended on 2025-05-01.',
      auto_delete: false,
    });
    vi.spyOn(chatApi, 'apiGetCourseChatWorkspace').mockResolvedValue(ws);
    if (ws.active_chat) {
      vi.spyOn(chatApi, 'apiGetCourseChat').mockResolvedValue(ws.active_chat);
    }
    const delSpy = vi.spyOn(chatApi, 'apiDeleteCourseChat').mockResolvedValue({
      ok: true,
      deleted_id: 'chat_aaaa1111222233334444',
      deleted_title: 'Harbor ledger notes',
      message: 'Deleted course chat “Harbor ledger notes”.',
    });

    render(
      <MemoryRouter initialEntries={['/courses/course_harbor_1/chat/chat_aaaa1111222233334444']}>
        <Routes>
          <Route path="/courses/:courseId/chat/:chatId" element={<CourseChatPage />} />
          <Route path="/courses/:courseId/chat" element={<CourseChatPage />} />
        </Routes>
      </MemoryRouter>,
    );

    const delTrigger = await screen.findByRole('button', { name: 'Delete Harbor ledger notes' });
    await user.click(delTrigger);
    await user.click(screen.getByRole('button', { name: 'Confirm delete' }));
    await waitFor(() =>
      expect(delSpy).toHaveBeenCalledWith('course_harbor_1', 'chat_aaaa1111222233334444', true),
    );
  });

  it('does not refetch the old chat or announce Stopped when route navigation aborts an in-flight course send', async () => {
    const user = userEvent.setup();
    const chatAId = 'chat_aaaa1111222233334444';
    const chatBId = 'chat_bbbb1111222233334444';
    const ws = makeWorkspace();
    const chatB: CourseChatDetail = {
      ...ws.active_chat!,
      id: chatBId,
      title: 'Second harbor chat',
      turns: [],
      all_turns: [],
      latest_path_turn_ids: [],
    };
    ws.chats = [
      ...ws.chats,
      {
        ...ws.chats[0],
        id: chatBId,
        title: 'Second harbor chat',
        turn_count: 0,
        created_at: '2026-12-06T12:00:00Z',
        updated_at: '2026-12-06T12:00:00Z',
      },
    ];
    vi.spyOn(chatApi, 'apiGetCourseChatWorkspace').mockResolvedValue(ws);
    const getChatSpy = vi
      .spyOn(chatApi, 'apiGetCourseChat')
      .mockImplementation(async (_cid, targetId) =>
        targetId === chatBId ? chatB : ws.active_chat!,
      );
    const abortablePending = (
      _cid: string,
      _chatId: string,
      _opts: chatApi.SendProjectChatMessageOptions,
      signal?: AbortSignal,
    ) =>
      new Promise<chatApi.CourseChatSendResult>((_resolve, reject) => {
        signal?.addEventListener('abort', () => {
          reject(new DOMException('Aborted by route change', 'AbortError'));
        });
      });
    vi.spyOn(chatApi, 'apiSendCourseChatMessage').mockImplementation(abortablePending);
    vi.spyOn(chatApi, 'apiStreamCourseChatMessage').mockImplementation(
      (_cid, _chatId, _opts, _onEvent, signal) =>
        new Promise((_resolve, reject) => {
          signal?.addEventListener('abort', () => {
            reject(new DOMException('Aborted by route change', 'AbortError'));
          });
        }),
    );

    render(
      <MemoryRouter initialEntries={[`/courses/course_harbor_1/chat/${chatAId}`]}>
        <Routes>
          <Route path="/courses/:courseId/chat/:chatId" element={<CourseChatPage />} />
          <Route path="/courses/:courseId/chat" element={<CourseChatPage />} />
        </Routes>
      </MemoryRouter>,
    );

    const composer = await screen.findByLabelText(/Message/i);
    await user.type(composer, 'Start slow send');
    await user.click(screen.getByRole('button', { name: /^Send$/i }));
    await waitFor(() =>
      expect(screen.getAllByRole('button', { name: /^Stop$/i }).length).toBeGreaterThan(0),
    );

    getChatSpy.mockClear();
    await user.click(screen.getByRole('link', { name: /Second harbor chat/i }));

    await waitFor(() =>
      expect(screen.getByRole('heading', { name: 'Second harbor chat' })).toBeInTheDocument(),
    );
    expect(getChatSpy).not.toHaveBeenCalledWith('course_harbor_1', chatAId);
    const statusRegions = screen.getAllByRole('status');
    for (const region of statusRegions) {
      expect(region.textContent || '').not.toContain('Stopped.');
    }
  });

  it('applies recorded failed course chat and policy from all-at-once send error responses', async () => {
    const user = userEvent.setup();
    window.localStorage.setItem('reading-room-chat-delivery', 'all_at_once');
    const ws = makeWorkspace();
    const failedTurn: ProjectChatTurn = {
      ...ws.active_chat!.turns[1],
      id: 'turn_ffff1111222233334444',
      turn_index: 3,
      role: 'assistant',
      content: '',
      status: 'failed',
      reply_received: false,
      status_reason: 'Provider timed out after partial processing.',
      sibling_turn_ids: ['turn_ffff1111222233334444'],
      on_latest_path: true,
      request_id: 'req_fail_all_at_once',
      created_at: '2026-12-07T10:15:00Z',
      finish_reason: 'error',
      cost_usd: null,
      cost_basis: null,
      outgoing_check: null,
      policy_declines: [],
    };
    const updatedChat: CourseChatDetail = {
      ...ws.active_chat!,
      turns: [...ws.active_chat!.turns, failedTurn],
      all_turns: [...ws.active_chat!.all_turns, failedTurn],
      latest_path_turn_ids: [...ws.active_chat!.latest_path_turn_ids, failedTurn.id],
    };
    vi.spyOn(chatApi, 'apiGetCourseChatWorkspace').mockResolvedValue(ws);
    vi.spyOn(chatApi, 'apiGetCourseChat').mockResolvedValue(ws.active_chat!);
    vi.spyOn(chatApi, 'apiSendCourseChatMessage').mockRejectedValue(
      new chatApi.ChatApiError(
        'Provider timed out after partial processing.',
        504,
        'timeout',
        undefined,
        undefined,
        undefined,
        undefined,
        undefined,
        true,
        undefined,
        undefined,
        failedTurn,
        ws.policy,
        undefined,
        undefined,
        undefined,
        undefined,
        updatedChat,
      ),
    );

    render(
      <MemoryRouter initialEntries={['/courses/course_harbor_1/chat/chat_aaaa1111222233334444']}>
        <Routes>
          <Route path="/courses/:courseId/chat/:chatId" element={<CourseChatPage />} />
        </Routes>
      </MemoryRouter>,
    );

    const composer = await screen.findByLabelText(/Message/i);
    await user.type(composer, 'Check failing all-at-once reply');
    await user.click(screen.getByRole('button', { name: /^Send$/i }));

    await waitFor(() =>
      expect(screen.getByRole('alert')).toHaveTextContent(
        'Provider timed out after partial processing.',
      ),
    );
    expect(screen.getByText(/Failed/i)).toBeInTheDocument();
    window.localStorage.removeItem('reading-room-chat-delivery');
  });

  it('parses recorded course chat and policy from non-2xx apiSendCourseChatMessage and apiRegenerateCourseChatReply responses', async () => {
    const ws = makeWorkspace();
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
      if (url.includes('/api/ui/bootstrap')) {
        return new Response(JSON.stringify({ csrf: 'csrf_test_tok' }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response(
        JSON.stringify({
          error: 'Provider rate-limited.',
          code: 'rate_limit',
          chat: ws.active_chat,
          policy: ws.policy,
        }),
        { status: 429, headers: { 'Content-Type': 'application/json' } },
      );
    });

    await expect(
      chatApi.apiSendCourseChatMessage('course_harbor_1', ws.active_chat!.id, {
        message: 'Test rate limit',
      }),
    ).rejects.toSatisfy(
      (err: unknown) =>
        err instanceof chatApi.ChatApiError &&
        err.recordedCourseChat?.id === ws.active_chat!.id &&
        err.recordedPolicy?.scope_id === 'course_harbor_1',
    );

    await expect(
      chatApi.apiRegenerateCourseChatReply('course_harbor_1', ws.active_chat!.id, {
        turn_id: 'turn_11112222333344445555',
      }),
    ).rejects.toSatisfy(
      (err: unknown) =>
        err instanceof chatApi.ChatApiError &&
        err.recordedCourseChat?.id === ws.active_chat!.id &&
        err.recordedPolicy?.scope_id === 'course_harbor_1',
    );

    fetchSpy.mockRestore();
  });

  it('follows latest_path_turn_ids after editing a root prompt, switching back to the older root, and regenerating', async () => {
    const user = userEvent.setup();
    const ws = makeWorkspace();
    const baseUser = ws.active_chat!.turns[0];
    const baseAsst = ws.active_chat!.turns[1];
    const editedRootUser: ProjectChatTurn = {
      ...baseUser,
      id: 'turn_33334444555566667777',
      turn_index: 3,
      content: 'Edited root prompt version 2',
      parent_turn_id: null,
      replaces_turn_id: baseUser.id,
      branch_index: 2,
      branch_count: 2,
      sibling_turn_ids: [baseUser.id, 'turn_33334444555566667777'],
      on_latest_path: true,
    };
    const editedRootAsst: ProjectChatTurn = {
      ...baseAsst,
      id: 'turn_44445555666677778888',
      turn_index: 4,
      content: 'Reply to edited root version 2',
      parent_turn_id: editedRootUser.id,
      branch_index: 1,
      branch_count: 1,
      sibling_turn_ids: ['turn_44445555666677778888'],
      on_latest_path: true,
    };
    const origRootUserWithSibling: ProjectChatTurn = {
      ...baseUser,
      branch_index: 1,
      branch_count: 2,
      sibling_turn_ids: [baseUser.id, editedRootUser.id],
      on_latest_path: false,
    };
    const origRootAsstWithSibling: ProjectChatTurn = {
      ...baseAsst,
      branch_index: 1,
      branch_count: 1,
      sibling_turn_ids: [baseAsst.id],
      on_latest_path: false,
    };

    const branchedChat: CourseChatDetail = {
      ...ws.active_chat!,
      turns: [editedRootUser, editedRootAsst],
      all_turns: [origRootUserWithSibling, origRootAsstWithSibling, editedRootUser, editedRootAsst],
      latest_path_turn_ids: [editedRootUser.id, editedRootAsst.id],
    };

    const regenReplyOnOlderRoot: ProjectChatTurn = {
      ...baseAsst,
      id: 'turn_55556666777788889999',
      turn_index: 5,
      content: 'Regenerated reply on older root version 1',
      parent_turn_id: baseUser.id,
      regenerates_turn_id: baseAsst.id,
      branch_index: 2,
      branch_count: 2,
      sibling_turn_ids: [baseAsst.id, 'turn_55556666777788889999'],
      on_latest_path: true,
    };
    const afterRegenChat: CourseChatDetail = {
      ...branchedChat,
      turns: [{ ...origRootUserWithSibling, on_latest_path: true }, regenReplyOnOlderRoot],
      all_turns: [
        { ...origRootUserWithSibling, on_latest_path: true },
        {
          ...origRootAsstWithSibling,
          branch_index: 1,
          branch_count: 2,
          sibling_turn_ids: [baseAsst.id, regenReplyOnOlderRoot.id],
          on_latest_path: false,
        },
        { ...editedRootUser, on_latest_path: false },
        { ...editedRootAsst, on_latest_path: false },
        regenReplyOnOlderRoot,
      ],
      latest_path_turn_ids: [baseUser.id, regenReplyOnOlderRoot.id],
    };

    vi.spyOn(chatApi, 'apiGetCourseChatWorkspace').mockResolvedValue(ws);
    vi.spyOn(chatApi, 'apiGetCourseChat').mockResolvedValue(ws.active_chat!);
    vi.spyOn(chatApi, 'apiSendCourseChatMessage').mockResolvedValue({
      status: 'completed',
      allow_send_anyway: false,
      outgoing_check: null,
      request_id: 'req_edit_root',
      chat: branchedChat,
      user_turn: editedRootUser,
      assistant_turn: editedRootAsst,
      budget: ws.budget,
      policy: ws.policy,
      settlement: null,
      message: 'Assistant replied.',
    });
    vi.spyOn(chatApi, 'apiRegenerateCourseChatReply').mockResolvedValue({
      status: 'completed',
      allow_send_anyway: false,
      outgoing_check: null,
      request_id: 'req_regen_old_root',
      chat: afterRegenChat,
      user_turn: { ...origRootUserWithSibling, on_latest_path: true },
      assistant_turn: regenReplyOnOlderRoot,
      budget: ws.budget,
      policy: ws.policy,
      settlement: null,
      message: 'Assistant replied.',
    });

    render(
      <MemoryRouter initialEntries={['/courses/course_harbor_1/chat/chat_aaaa1111222233334444']}>
        <Routes>
          <Route path="/courses/:courseId/chat/:chatId" element={<CourseChatPage />} />
        </Routes>
      </MemoryRouter>,
    );

    // 1. Edit the root prompt to create a second root branch.
    expect(
      await screen.findByText('How should I group archival harbor ledgers?'),
    ).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Edit and resend' }));
    const editBox = screen.getByLabelText(/Edit prompt/i);
    await user.clear(editBox);
    await user.type(editBox, 'Edited root prompt version 2');
    await user.click(screen.getByRole('button', { name: 'Send edited branch' }));

    expect(await screen.findByText('Reply to edited root version 2')).toBeInTheDocument();
    expect(screen.getByText('Edited root prompt version 2')).toBeInTheDocument();
    expect(screen.queryByRole('region', { name: 'Earlier branch notice' })).not.toBeInTheDocument();

    // 2. Switch back to older root version 1.
    await user.click(screen.getByRole('button', { name: 'Previous prompt version' }));
    expect(
      await screen.findByText('How should I group archival harbor ledgers?'),
    ).toBeInTheDocument();
    expect(screen.getByRole('region', { name: 'Earlier branch notice' })).toBeInTheDocument();

    // 3. Regenerate on the older root. Latest path now follows older root + turn 5
    // (despite edited root turn 3 having a higher turn_index than turn 1).
    await user.click(screen.getByRole('button', { name: 'Regenerate' }));

    expect(
      await screen.findByText('Regenerated reply on older root version 1'),
    ).toBeInTheDocument();
    expect(screen.getByText('How should I group archival harbor ledgers?')).toBeInTheDocument();
    expect(screen.queryByText('Edited root prompt version 2')).not.toBeInTheDocument();
    expect(screen.queryByRole('region', { name: 'Earlier branch notice' })).not.toBeInTheDocument();
  });

  it('keeps focus on Start-project title input when switching from empty-project Link dialog on CourseChatPage', async () => {
    const user = userEvent.setup();
    const ws = makeWorkspace();
    ws.course_projects = [];
    vi.spyOn(chatApi, 'apiGetCourseChatWorkspace').mockResolvedValue(ws);
    vi.spyOn(chatApi, 'apiGetCourseChat').mockResolvedValue(ws.active_chat!);

    render(
      <MemoryRouter initialEntries={['/courses/course_harbor_1/chat/chat_aaaa1111222233334444']}>
        <Routes>
          <Route path="/courses/:courseId/chat/:chatId" element={<CourseChatPage />} />
        </Routes>
      </MemoryRouter>,
    );

    const linkBtn = await screen.findByRole('button', { name: 'Link to a project…' });
    await user.click(linkBtn);
    const linkDialog = screen.getByRole('dialog', { name: 'Link this chat to a project' });
    await user.click(
      within(linkDialog).getByRole('button', { name: 'Start a project from this chat' }),
    );

    const startDialog = await screen.findByRole('dialog', {
      name: 'Start a project from this chat',
    });
    const titleInput = within(startDialog).getByLabelText('Project title');
    await waitFor(() => expect(titleInput).toHaveFocus());
    // Wait an extra animation frame to verify closing LinkChatToProjectDialog never yanks focus back to trigger.
    await new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    expect(titleInput).toHaveFocus();
  });

  it('disables link triggers while another course chat is loading and pins the open dialog target across chat updates', async () => {
    const user = userEvent.setup();
    const ws = makeWorkspace();
    const chatA = ws.active_chat!;
    const chatBId = 'chat_cccc1111222233334444';
    const chatB: CourseChatDetail = {
      ...chatA,
      id: chatBId,
      title: 'Second harbor chat',
      turns: [],
      all_turns: [],
      latest_path_turn_ids: [],
      turn_count: 0,
      latest_path_turn_count: 0,
    };
    ws.chats = [
      ws.chats[0],
      {
        ...ws.chats[0],
        id: chatBId,
        title: 'Second harbor chat',
        turn_count: 0,
        latest_path_turn_count: 0,
      },
    ];

    let resolveChatB: ((chat: CourseChatDetail) => void) | null = null;
    vi.spyOn(chatApi, 'apiGetCourseChatWorkspace').mockResolvedValue(ws);
    vi.spyOn(chatApi, 'apiGetCourseChat').mockImplementation(async (_courseId, chatId) => {
      if (chatId === chatBId) {
        return await new Promise<CourseChatDetail>((resolve) => {
          resolveChatB = resolve;
        });
      }
      return chatA;
    });
    const linkSpy = vi.spyOn(chatApi, 'apiLinkCourseChatToProject').mockResolvedValue({
      ok: true,
      project_id: 'project_existing_1',
      project_title: 'Harbor Logistics Paper',
      course_id: 'course_harbor_1',
      work_record_enabled: true,
      replayed: false,
      link: {
        chat_id: chatBId,
        project_id: 'project_existing_1',
        source_home_kind: 'course',
        source_course_id: 'course_harbor_1',
        linked_at: '2026-12-07T14:00:00Z',
        started_project_from_chat: false,
        work_record_recorded: true,
        link_entry_id: 'wre_link_pinned',
        link_entry_seq: 2,
        linked_turn_count: 0,
        replayed: false,
      },
      chat: {
        id: chatBId,
        home_kind: 'project',
        origin_home_kind: 'course',
        project_id: 'project_existing_1',
        linked_from_course_id: 'course_harbor_1',
        linked_from_course_title: 'Archival Harbor Studies',
        linked_at: '2026-12-07T14:00:00Z',
        link_entry_id: 'wre_link_pinned',
        started_project_from_chat: false,
        title: chatB.title,
        title_custom: true,
        level: 'everyday',
        level_label: 'Everyday',
        turn_count: 0,
        latest_path_turn_count: 0,
        recorded_turn_count: 0,
        branch_count: 0,
        work_record_enabled: true,
        belongs_to_work_record: true,
        deletable: false,
        delete_blocked_reason: 'Recorded in work record.',
        created_at: chatB.created_at,
        updated_at: chatB.updated_at,
        turns: [],
        all_turns: [],
        latest_path_turn_ids: [],
      },
      message: 'Linked Second harbor chat whole into Harbor Logistics Paper.',
    });

    render(
      <MemoryRouter initialEntries={[`/courses/course_harbor_1/chat/${chatA.id}`]}>
        <Routes>
          <Route path="/courses/:courseId/chat/:chatId" element={<CourseChatPage />} />
          <Route
            path="/projects/:projectId/chat/:chatId"
            element={<div>Project chat landed</div>}
          />
        </Routes>
      </MemoryRouter>,
    );

    // Wait for Chat A to load cleanly.
    expect(
      await screen.findByRole('heading', { level: 2, name: 'Harbor ledger notes' }),
    ).toBeInTheDocument();

    // Expand the course chat list disclosure so Chat B's navigation link is visible.
    await user.click(screen.getByText(/Course chats \(2/i));

    // 1. Open Link dialog on Chat A, then switch route to Chat B -> dialog closes immediately
    //    and both link/start-project triggers stay disabled while Chat B is loading!
    await user.click(screen.getByRole('button', { name: 'Link to a project…' }));
    expect(screen.getByRole('dialog', { name: 'Link this chat to a project' })).toBeInTheDocument();

    await user.click(screen.getByRole('link', { name: /Second harbor chat/i }));
    await waitFor(() => expect(resolveChatB).not.toBeNull());
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Link to a project…' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Start a project from this chat' })).toBeDisabled();

    // 2. Once Chat B finishes loading, triggers re-enable and opening the Link dialog pins Chat B.
    resolveChatB!(chatB);
    await screen.findByRole('heading', { level: 2, name: 'Second harbor chat' });
    const linkBtnB = screen.getByRole('button', { name: 'Link to a project…' });
    await waitFor(() => expect(linkBtnB).toBeEnabled());
    expect(screen.getByRole('button', { name: 'Start a project from this chat' })).toBeEnabled();

    await user.click(linkBtnB);
    const linkDialogB = screen.getByRole('dialog', { name: 'Link this chat to a project' });
    expect(within(linkDialogB).getByText(/Second harbor chat/)).toBeInTheDocument();
    await user.click(within(linkDialogB).getByRole('button', { name: 'Link whole chat' }));

    await screen.findByText('Project chat landed');
    expect(linkSpy).toHaveBeenCalledTimes(1);
    expect(linkSpy).toHaveBeenCalledWith('course_harbor_1', chatBId, {
      project_id: 'project_existing_1',
    });
  });
});
