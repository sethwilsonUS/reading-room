import { act, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { AssistantBudgetMeterData } from '../api';
import * as chatApi from '../chatApi';
import {
  ChatApiError,
  type ProjectChatDetail,
  type ProjectChatPolicyInfo,
  type ProjectChatTurn,
  type ProjectChatWorkspaceData,
} from '../chatApi';
import { updateChatPreferences } from '../chatPreferences';
import { ReturnToChatBanner } from '../components/ChatResearchView';
import { ProjectChatPage } from './ProjectChatPage';

const FORBIDDEN_EVERYDAY_RE = /\b(fingerprint\w*|bundle\w*|sha-?256|sha|hash\w*|pre-submission)\b/i;

function makeMeter(overrides: Partial<AssistantBudgetMeterData> = {}): AssistantBudgetMeterData {
  return {
    accepted: true,
    accepted_at: '2026-12-07T08:00:00Z',
    approval_evidence: 'Accepted in settings',
    suggested_monthly_usd: '10',
    base_monthly_usd: '10',
    raised_this_month_usd: '0',
    effective_limit_usd: '10',
    spent_or_reserved_usd: '0.12',
    remaining_usd: '9.88',
    spent_display: '$0.12',
    limit_display: '$10',
    remaining_display: '$9.88',
    percent_used: 1.2,
    threshold_level: 'normal',
    at_limit: false,
    can_spend: true,
    paused_reason: null,
    summary_text: 'AI assistant this month: $0.12 of $10',
    announcement_text: null,
    announcement_key: null,
    period: '2026-12',
    timezone: 'UTC',
    timezone_inherited: true,
    resets_at: '2027-01-01',
    requests: 1,
    actual_tokens: 120,
    uncertain_reservations: 0,
    estimated_holds: 0,
    raises: [],
    suggested_raise_usd: '5',
    can_raise: true,
    tool_step_cap: 8,
    careful_cost_note: 'about 4× the cost per message',
    unavailable: false,
    error: null,
    ...overrides,
  };
}

function makeTurn(overrides: Partial<ProjectChatTurn> & { id: string }): ProjectChatTurn {
  return {
    id: overrides.id,
    chat_id: overrides.chat_id ?? 'chat_11112222333344445555',
    turn_index: overrides.turn_index ?? 1,
    role: overrides.role ?? 'user',
    content: overrides.content ?? 'Sample prompt',
    provider: 'openai',
    model: 'gpt-6.2-sol',
    requested_model: 'gpt-6.2-sol',
    level: 'everyday',
    level_label: 'Everyday',
    instruction_version: 'reading-room-project-v3',
    status: overrides.status ?? 'completed',
    reply_received: overrides.reply_received ?? true,
    status_reason: overrides.status_reason ?? null,
    finish_reason: 'stop',
    request_id: 'chat_req_1',
    parent_turn_id: overrides.parent_turn_id ?? null,
    replaces_turn_id: overrides.replaces_turn_id ?? null,
    regenerates_turn_id: overrides.regenerates_turn_id ?? null,
    work_record_entry_id: overrides.work_record_entry_id ?? 'wre_11112222333344445555',
    work_record_seq: overrides.work_record_seq ?? 1,
    work_record_recorded: overrides.work_record_recorded ?? true,
    linked_after_the_fact: overrides.linked_after_the_fact ?? false,
    linked_at: overrides.linked_at ?? null,
    link_entry_id: overrides.link_entry_id ?? null,
    usage: null,
    cost_usd: '0.000400',
    cost_basis: 'actual',
    outgoing_check: null,
    has_restored_withheld: false,
    policy_declines: overrides.policy_declines ?? [],
    created_at: '2026-12-07T09:00:00Z',
    branch_index: overrides.branch_index ?? 1,
    branch_count: overrides.branch_count ?? 1,
    sibling_turn_ids: overrides.sibling_turn_ids ?? [overrides.id],
    on_latest_path: overrides.on_latest_path ?? true,
    has_assistant_reply: overrides.has_assistant_reply ?? true,
    tool_calls: overrides.tool_calls ?? [],
    passage_pointers: overrides.passage_pointers ?? [],
    suggested_selections: overrides.suggested_selections ?? [],
    citation_drafts: overrides.citation_drafts ?? [],
  };
}

function makeChatDetail(overrides: Partial<ProjectChatDetail> = {}): ProjectChatDetail {
  const turns = overrides.turns ?? [];
  const allTurns = overrides.all_turns ?? turns;
  return {
    id: overrides.id ?? 'chat_11112222333344445555',
    home_kind: 'project',
    origin_home_kind: overrides.origin_home_kind ?? 'project',
    project_id: overrides.project_id ?? 'proj_seminar_01',
    linked_from_course_id: overrides.linked_from_course_id ?? null,
    linked_from_course_title: overrides.linked_from_course_title ?? null,
    linked_at: overrides.linked_at ?? null,
    link_entry_id: overrides.link_entry_id ?? null,
    started_project_from_chat: overrides.started_project_from_chat ?? false,
    title: overrides.title ?? 'Seminar outline questions',
    title_custom: overrides.title_custom ?? false,
    level: overrides.level ?? 'everyday',
    level_label: overrides.level_label ?? 'Everyday',
    turn_count: overrides.turn_count ?? allTurns.length,
    latest_path_turn_count: overrides.latest_path_turn_count ?? turns.length,
    recorded_turn_count:
      overrides.recorded_turn_count ?? allTurns.filter((t) => t.work_record_recorded).length,
    branch_count: overrides.branch_count ?? 0,
    work_record_enabled: overrides.work_record_enabled ?? true,
    belongs_to_work_record: overrides.belongs_to_work_record ?? true,
    deletable: overrides.deletable ?? false,
    delete_blocked_reason:
      overrides.delete_blocked_reason ??
      'Project chats cannot be deleted while this project’s work record is on.',
    created_at: '2026-12-07T09:00:00Z',
    updated_at: '2026-12-07T09:05:00Z',
    turns,
    all_turns: allTurns,
    latest_path_turn_ids: overrides.latest_path_turn_ids ?? turns.map((t) => t.id),
    pending_continuation: overrides.pending_continuation ?? null,
  };
}

function makePolicy(overrides: Partial<ProjectChatPolicyInfo> = {}): ProjectChatPolicyInfo {
  const forbidAll = overrides.forbid_all_ai ?? false;
  return {
    scope_kind: 'project',
    scope_id: 'proj_seminar_01',
    scope_title: 'Seminar Essay',
    course_id: null,
    course_title: null,
    forbid_all_ai: forbidAll,
    forbid_all_ai_source: forbidAll ? 'project' : 'none',
    forbid_all_ai_source_label: forbidAll ? 'Project' : 'None',
    forbid_all_ai_reason: forbidAll
      ? 'Assistant chat is unavailable in this project because this project’s AI policy sets “No AI assistance permitted” (forbid_all_ai), which is enforced in code.'
      : null,
    forbid_proofreading: false,
    forbid_proofreading_source: 'none',
    forbid_proofreading_source_label: 'None',
    tool_rule_enforcement_label: 'Enforced in code',
    activity_rule_enforcement_label: 'Instruction the assistant follows',
    activity_rule_enforcement_note:
      'Activity rules are instructions the assistant follows in project chats.',
    activity_rules: [
      {
        key: 'brainstorming_and_qa',
        label: 'Brainstorming and Q&A',
        description: 'Brainstorming questions and exploring source ideas.',
        allowed: !forbidAll,
        course_allowed: null,
        project_allowed: true,
        source: 'project',
        source_label: 'Project',
        enforcement: 'instruction',
        enforcement_label: 'Instruction the assistant follows',
        blocked_by_forbid_all_ai: forbidAll,
      },
      {
        key: 'outlining',
        label: 'Outlining',
        description: 'Structuring sections or outlines.',
        allowed: false,
        course_allowed: false,
        project_allowed: true,
        source: 'course',
        source_label: 'Course',
        enforcement: 'instruction',
        enforcement_label: 'Instruction the assistant follows',
        blocked_by_forbid_all_ai: forbidAll,
      },
      {
        key: 'draft_feedback',
        label: 'Feedback on your draft',
        description: 'Reviewing your draft with suggestions.',
        allowed: !forbidAll,
        course_allowed: true,
        project_allowed: true,
        source: 'course',
        source_label: 'Course',
        enforcement: 'instruction',
        enforcement_label: 'Instruction the assistant follows',
        blocked_by_forbid_all_ai: forbidAll,
      },
      {
        key: 'writing_paper_text',
        label: 'Writing text for your paper',
        description: 'Drafting prose for your paper.',
        allowed: false,
        course_allowed: false,
        project_allowed: false,
        source: 'course_and_project',
        source_label: 'Course & Project',
        enforcement: 'instruction',
        enforcement_label: 'Instruction the assistant follows',
        blocked_by_forbid_all_ai: forbidAll,
      },
    ],
    effective_activity_rules: {
      brainstorming_and_qa: !forbidAll,
      outlining: false,
      draft_feedback: !forbidAll,
      writing_paper_text: false,
    },
    activity_rule_sources: {
      brainstorming_and_qa: 'project',
      outlining: 'course',
      draft_feedback: 'course',
      writing_paper_text: 'course_and_project',
    },
    disallowed_activity_rules: forbidAll ? [] : ['outlining', 'writing_paper_text'],
    allowed_activity_rules: forbidAll ? [] : ['brainstorming_and_qa', 'draft_feedback'],
    syllabus_ai_statement: '',
    project_ai_policy_text: '',
    effective_citation_style: 'chicago_18',
    effective_citation_style_label: 'Chicago 18 (Notes and Bibliography)',
    active_override_count: 0,
    active_override_rules: [],
    ...overrides,
  };
}

function makeWorkspace(
  overrides: Partial<ProjectChatWorkspaceData> = {},
): ProjectChatWorkspaceData {
  const workRecordEnabled = overrides.project?.work_record_enabled ?? true;
  const active =
    overrides.active_chat ??
    makeChatDetail({
      work_record_enabled: workRecordEnabled,
      belongs_to_work_record: workRecordEnabled,
      deletable: !workRecordEnabled,
    });
  return {
    project: {
      id: 'proj_seminar_01',
      title: 'Seminar Essay',
      archived: false,
      course_id: null,
      course_title: null,
      work_record_enabled: workRecordEnabled,
      work_record_valid: true,
      work_record_status: workRecordEnabled ? 'verified' : 'empty',
      work_record_entry_count: workRecordEnabled ? 2 : 0,
      work_record_error: '',
      recording_notice: workRecordEnabled
        ? 'Project chats in this project are recorded live in the project work record as each turn happens. Edit and resend and Regenerate add new branches without removing earlier turns. There is no off-the-record mode here, and chats cannot be deleted individually while the work record is on.'
        : 'This project’s work record is currently off. Project chats stay with this project, are unrecorded, and can be deleted after confirmation.',
      ...overrides.project,
    },
    policy: overrides.policy ?? makePolicy(),
    chats: overrides.chats ?? (active ? [active] : []),
    active_chat: active,
    chats_unavailable: false,
    chats_error: '',
    assistant: {
      enabled: true,
      provider: 'openai',
      provider_display_name: 'OpenAI',
      default_level: 'everyday',
      credential_present: true,
      credential_source_label: 'macOS Keychain',
      keychain_error: null,
      can_chat: true,
      blocker_reason: '',
      careful_cost_note: 'about 4× the cost per message',
      level_options: [
        {
          level: 'everyday',
          label: 'Everyday',
          description: 'Fast everyday helper',
          model_id: 'gpt-6.2-sol',
          display_name: 'GPT-6.2 Sol',
          input_usd_per_million: '2.00',
          output_usd_per_million: '10.00',
          cost_note: null,
        },
        {
          level: 'careful',
          label: 'Careful',
          description: 'Deeper reasoning',
          model_id: 'gpt-6.2-astra',
          display_name: 'GPT-6.2 Astra',
          input_usd_per_million: '8.00',
          output_usd_per_million: '40.00',
          cost_note: 'about 4× the cost per message',
        },
      ],
      instruction_version: 'reading-room-project-v3',
      instruction_doc_path: 'docs/assistant-instructions.md',
      catalog_version: '2026-12-07',
      ...overrides.assistant,
    },
    budget: overrides.budget ?? makeMeter(),
  };
}

function renderProjectChat(route = '/projects/proj_seminar_01/chat/chat_11112222333344445555') {
  return render(
    <MemoryRouter initialEntries={[route]}>
      <Routes>
        <Route path="/projects/:projectId/chat" element={<ProjectChatPage />} />
        <Route path="/projects/:projectId/chat/:chatId" element={<ProjectChatPage />} />
        <Route path="/projects/:projectId" element={<h1>Project Detail Stub</h1>} />
        <Route path="/chat" element={<h1>Private Chat Stub</h1>} />
        <Route
          path="/read/:passageId"
          element={
            <div>
              <ReturnToChatBanner />
              <h1>Passage Reader Stub</h1>
            </div>
          }
        />
      </Routes>
    </MemoryRouter>,
  );
}

describe('ProjectChatPage', () => {
  beforeEach(() => {
    window.localStorage.clear();
    updateChatPreferences({ replyDelivery: 'all-at-once' });
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('shows live-recorded notice, no off-the-record toggle, no Delete button when work record is on, and clean plain-language copy', async () => {
    const t1 = makeTurn({
      id: 'turn_11111111111111111111',
      turn_index: 1,
      role: 'user',
      content: 'First prompt',
      work_record_seq: 1,
    });
    const t2 = makeTurn({
      id: 'turn_22222222222222222222',
      turn_index: 2,
      role: 'assistant',
      parent_turn_id: t1.id,
      content: 'First assistant answer.',
      work_record_seq: 2,
    });
    const detail = makeChatDetail({ turns: [t1, t2], all_turns: [t1, t2] });
    const ws = makeWorkspace({ active_chat: detail, chats: [detail] });

    vi.spyOn(chatApi, 'apiGetProjectChatWorkspace').mockResolvedValue(ws);
    vi.spyOn(chatApi, 'apiGetProjectChat').mockResolvedValue(detail);

    const { container } = renderProjectChat();
    await screen.findByText('First assistant answer.');

    const recordingBanner = screen.getByRole('region', { name: 'Work record status' });
    expect(
      within(recordingBanner).getByText(/Recorded live in this project’s work record\./i),
    ).toBeInTheDocument();
    expect(screen.queryByRole('checkbox', { name: /off-the-record/i })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /^Delete /i })).not.toBeInTheDocument();
    expect(screen.getByText(/Recorded in work record · Entry #2/)).toBeInTheDocument();

    // Plain-language copy check: ZERO forbidden everyday terms anywhere in rendered UI!
    expect(container.textContent ?? '').not.toMatch(FORBIDDEN_EVERYDAY_RE);
  });

  it('supports Edit and resend, Regenerate, branch switching, and Return to latest path', async () => {
    const user = userEvent.setup();
    const t1 = makeTurn({
      id: 'turn_11111111111111111111',
      turn_index: 1,
      role: 'user',
      content: 'Original prompt A',
      work_record_seq: 1,
    });
    const t2 = makeTurn({
      id: 'turn_22222222222222222222',
      turn_index: 2,
      role: 'assistant',
      parent_turn_id: t1.id,
      content: 'Original reply A1',
      work_record_seq: 2,
    });
    const initial = makeChatDetail({ turns: [t1, t2], all_turns: [t1, t2] });
    const ws = makeWorkspace({ active_chat: initial, chats: [initial] });

    vi.spyOn(chatApi, 'apiGetProjectChatWorkspace').mockResolvedValue(ws);
    vi.spyOn(chatApi, 'apiGetProjectChat').mockResolvedValue(initial);

    // Regenerate returns response 2 of 2
    const t2a: ProjectChatTurn = {
      ...t2,
      branch_index: 1,
      branch_count: 2,
      sibling_turn_ids: [t2.id, 'turn_33333333333333333333'],
      on_latest_path: false,
    };
    const t3 = makeTurn({
      id: 'turn_33333333333333333333',
      turn_index: 3,
      role: 'assistant',
      parent_turn_id: t1.id,
      regenerates_turn_id: t2.id,
      content: 'Regenerated reply A2',
      work_record_seq: 3,
      branch_index: 2,
      branch_count: 2,
      sibling_turn_ids: [t2.id, 'turn_33333333333333333333'],
      on_latest_path: true,
    });
    const afterRegen = makeChatDetail({
      turns: [t1, t3],
      all_turns: [t1, t2a, t3],
      latest_path_turn_ids: [t1.id, t3.id],
      branch_count: 1,
    });

    const regenSpy = vi
      .spyOn(chatApi, 'apiStreamProjectChatRegenerate')
      .mockImplementation(async (_projectId, _chatId, _options, onEvent) => {
        onEvent({
          type: 'done',
          request_id: 'chat_req_regen',
          chat: afterRegen,
          user_turn: t1,
          assistant_turn: t3,
          budget: makeMeter(),
        });
      });

    // Edit and resend creates Version 2 of 2
    const t1Old: ProjectChatTurn = {
      ...t1,
      branch_index: 1,
      branch_count: 2,
      sibling_turn_ids: [t1.id, 'turn_44444444444444444444'],
      on_latest_path: false,
    };
    const t4 = makeTurn({
      id: 'turn_44444444444444444444',
      turn_index: 4,
      role: 'user',
      replaces_turn_id: t1.id,
      content: 'Edited prompt B',
      work_record_seq: 4,
      branch_index: 2,
      branch_count: 2,
      sibling_turn_ids: [t1.id, 'turn_44444444444444444444'],
      on_latest_path: true,
    });
    const t5 = makeTurn({
      id: 'turn_55555555555555555555',
      turn_index: 5,
      role: 'assistant',
      parent_turn_id: t4.id,
      content: 'Reply to edited prompt B',
      work_record_seq: 5,
    });
    const afterEdit = makeChatDetail({
      turns: [t4, t5],
      all_turns: [t1Old, t2a, t3, t4, t5],
      latest_path_turn_ids: [t4.id, t5.id],
      branch_count: 2,
    });
    const sendSpy = vi
      .spyOn(chatApi, 'apiStreamProjectChatMessage')
      .mockImplementation(async (_projectId, _chatId, _options, onEvent) => {
        onEvent({
          type: 'done',
          request_id: 'chat_req_edit',
          chat: afterEdit,
          user_turn: t4,
          assistant_turn: t5,
          budget: makeMeter(),
        });
      });

    renderProjectChat();
    await screen.findByText('Original reply A1');

    // Click Regenerate
    await user.click(screen.getByRole('button', { name: /Regenerate reply:/i }));
    await screen.findByText('Regenerated reply A2');
    expect(regenSpy).toHaveBeenCalledWith(
      'proj_seminar_01',
      initial.id,
      expect.objectContaining({ turn_id: t2.id }),
      expect.any(Function),
      expect.any(AbortSignal),
    );
    expect(screen.getByText('Response 2 of 2')).toBeInTheDocument();

    // Switch back to earlier response 1 of 2 -> shows earlier branch banner
    await user.click(screen.getByRole('button', { name: 'Previous assistant response' }));
    expect(screen.getByText('Original reply A1')).toBeInTheDocument();
    expect(screen.getByText(/Viewing an earlier branch/i)).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Return to latest path' }));
    expect(screen.getByText('Regenerated reply A2')).toBeInTheDocument();

    // Click Edit and resend on prompt A -> submits replaces_turn_id
    await user.click(screen.getByRole('button', { name: /Edit and resend:/i }));
    const editBox = screen.getByLabelText(/Edit prompt/i);
    await user.clear(editBox);
    await user.type(editBox, 'Edited prompt B');
    await user.click(screen.getByRole('button', { name: 'Send edited branch' }));

    await screen.findByText('Reply to edited prompt B');
    expect(sendSpy).toHaveBeenCalledWith(
      'proj_seminar_01',
      initial.id,
      expect.objectContaining({ message: 'Edited prompt B', replaces_turn_id: t1.id }),
      expect.any(Function),
      expect.any(AbortSignal),
    );
    expect(screen.getByText('Version 2 of 2')).toBeInTheDocument();
  });

  it('updates transcript immediately when a post-dispatch provider error records a failed turn live', async () => {
    const user = userEvent.setup();
    const emptyChat = makeChatDetail({ turns: [], all_turns: [] });
    const ws = makeWorkspace({ active_chat: emptyChat, chats: [emptyChat] });
    vi.spyOn(chatApi, 'apiGetProjectChatWorkspace').mockResolvedValue(ws);
    vi.spyOn(chatApi, 'apiGetProjectChat').mockResolvedValue(emptyChat);

    const tUser = makeTurn({
      id: 'turn_u1111111111111111111',
      turn_index: 1,
      role: 'user',
      content: 'Prompt before timeout',
      work_record_seq: 1,
    });
    const tFail = makeTurn({
      id: 'turn_f2222222222222222222',
      turn_index: 2,
      role: 'assistant',
      parent_turn_id: tUser.id,
      content: '',
      status: 'failed',
      reply_received: false,
      status_reason: 'The OpenAI request timed out before a reply arrived.',
      work_record_seq: 2,
    });
    const failedChat = makeChatDetail({ turns: [tUser, tFail], all_turns: [tUser, tFail] });

    vi.spyOn(chatApi, 'apiStreamProjectChatMessage').mockRejectedValue(
      new ChatApiError(
        'The OpenAI request timed out before a reply arrived.',
        504,
        'timeout',
        makeMeter(),
        undefined,
        null,
        null,
        null,
        true,
        failedChat,
        tUser,
        tFail,
      ),
    );

    renderProjectChat();
    const composer = await screen.findByLabelText('Message', { exact: true });
    await user.type(composer, 'Prompt before timeout');
    await user.click(screen.getByRole('button', { name: 'Send' }));

    await screen.findByText('No reply received.');
    expect(screen.getByRole('alert')).toHaveTextContent(/timed out/i);
    expect(screen.getByText('Prompt before timeout')).toBeInTheDocument();
  });

  it('shows unrecorded notice and allows deletion after confirmation when project work record is off', async () => {
    const user = userEvent.setup();
    const unrecChat = makeChatDetail({
      id: 'chat_99998888777766665555',
      title: 'Unrecorded brainstorm',
      work_record_enabled: false,
      belongs_to_work_record: false,
      deletable: true,
      delete_blocked_reason: '',
      turns: [],
      all_turns: [],
    });
    const ws = makeWorkspace({
      project: {
        id: 'proj_unrec_01',
        title: 'Scratch Project',
        archived: false,
        course_id: null,
        course_title: null,
        work_record_enabled: false,
        work_record_valid: true,
        work_record_status: 'empty',
        work_record_entry_count: 0,
        work_record_error: '',
        recording_notice:
          'This project’s work record is currently off. Project chats stay with this project, are unrecorded, and can be deleted after confirmation.',
      },
      active_chat: unrecChat,
      chats: [unrecChat],
    });

    vi.spyOn(chatApi, 'apiGetProjectChatWorkspace').mockResolvedValue(ws);
    vi.spyOn(chatApi, 'apiGetProjectChat').mockResolvedValue(unrecChat);
    const deleteSpy = vi.spyOn(chatApi, 'apiDeleteProjectChat').mockResolvedValue({
      ok: true,
      deleted_id: unrecChat.id,
      deleted_title: unrecChat.title,
      message: 'Deleted unrecorded project chat “Unrecorded brainstorm”.',
    });

    const { container } = renderProjectChat(`/projects/proj_unrec_01/chat/${unrecChat.id}`);
    await screen.findByText(/Work record is off — project chats are unrecorded/i);
    expect(container.textContent ?? '').not.toMatch(FORBIDDEN_EVERYDAY_RE);

    await user.click(screen.getByRole('button', { name: 'Delete Unrecorded brainstorm' }));
    expect(
      screen.getByText(/Delete unrecorded project chat “Unrecorded brainstorm”\?/i),
    ).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Confirm delete' }));

    await waitFor(() => {
      expect(deleteSpy).toHaveBeenCalledWith('proj_unrec_01', unrecChat.id, true);
    });
  });

  it('rejects malformed project chat payloads cleanly in runtime validators', () => {
    expect(() => chatApi.parseProjectChatSummary({ id: 'chat_1' })).toThrow(ChatApiError);
    expect(() => chatApi.parseProjectChatTurn({ id: 'turn_1', role: 'invalid' })).toThrow(
      ChatApiError,
    );
    expect(() => chatApi.parseProjectChatWorkspaceData({ chats: [] })).toThrow(ChatApiError);
  });

  it('preserves keyboard focus when switching branches and returning to latest path', async () => {
    const user = userEvent.setup();
    const t1 = makeTurn({
      id: 'turn_00000000000000000010',
      turn_index: 1,
      role: 'user',
      content: 'Root prompt',
    });
    const t2a = makeTurn({
      id: 'turn_00000000000000000011',
      turn_index: 2,
      role: 'assistant',
      parent_turn_id: t1.id,
      content: 'First assistant answer.',
      branch_index: 1,
      branch_count: 2,
      sibling_turn_ids: ['turn_00000000000000000011', 'turn_00000000000000000012'],
      on_latest_path: false,
    });
    const t2b = makeTurn({
      id: 'turn_00000000000000000012',
      turn_index: 3,
      role: 'assistant',
      parent_turn_id: t1.id,
      regenerates_turn_id: t2a.id,
      content: 'Second assistant answer.',
      branch_index: 2,
      branch_count: 2,
      sibling_turn_ids: ['turn_00000000000000000011', 'turn_00000000000000000012'],
      on_latest_path: true,
    });
    const branchedChat = makeChatDetail({
      turns: [t1, t2b],
      all_turns: [t1, t2a, t2b],
      latest_path_turn_ids: [t1.id, t2b.id],
      turn_count: 3,
      branch_count: 1,
    });
    const ws = makeWorkspace({ active_chat: branchedChat, chats: [branchedChat] });
    vi.spyOn(chatApi, 'apiGetProjectChatWorkspace').mockResolvedValue(ws);
    vi.spyOn(chatApi, 'apiGetProjectChat').mockResolvedValue(branchedChat);

    renderProjectChat(`/projects/proj_seminar_01/chat/${branchedChat.id}`);
    await screen.findByText('Second assistant answer.');

    await user.click(screen.getByRole('button', { name: 'Previous assistant response' }));
    await screen.findByText('First assistant answer.');
    await waitFor(() => {
      expect(document.activeElement?.id).toBe(`turn-heading-${t2a.id}`);
    });

    await user.click(screen.getByRole('button', { name: 'Return to latest path' }));
    await screen.findByText('Second assistant answer.');
    await waitFor(() => {
      expect(document.activeElement?.id).toBe(`turn-heading-${t2b.id}`);
    });
  });

  it('clears stale edit-branch outgoing prompt on edit and restores focus to edit textarea on cancel', async () => {
    const user = userEvent.setup();
    const t1 = makeTurn({
      id: 'turn_00000000000000000021',
      turn_index: 1,
      role: 'user',
      content: 'Original question.',
    });
    const t2 = makeTurn({
      id: 'turn_00000000000000000022',
      turn_index: 2,
      role: 'assistant',
      parent_turn_id: t1.id,
      content: 'First assistant answer.',
    });
    const chat = makeChatDetail({ turns: [t1, t2], all_turns: [t1, t2], turn_count: 2 });
    const ws = makeWorkspace({ active_chat: chat, chats: [chat] });
    vi.spyOn(chatApi, 'apiGetProjectChatWorkspace').mockResolvedValue(ws);
    vi.spyOn(chatApi, 'apiGetProjectChat').mockResolvedValue(chat);
    vi.spyOn(chatApi, 'apiStreamProjectChatMessage').mockImplementation(
      async (_projectId, _chatId, _options, onEvent) => {
        onEvent({
          type: 'outgoing_check_required',
          allow_send_anyway: false,
          request_id: 'chat_req_edit_og_1',
          outgoing_check: {
            check_id: 'og_chk_1',
            match_count: 1,
            allowed_decisions: ['withhold', 'remove'],
            allow_send_anyway: false,
            scope_note: 'Checks indexed Local only sources only.',
            coverage: {
              scope: 'indexed_local_only_quotations',
              local_only_work_count: 1,
              indexed_local_only_work_count: 1,
              unindexed_local_only_work_count: 0,
              stale_local_only_work_count: 0,
              index_available: true,
              incomplete: false,
              matches_paraphrase: false,
              scope_note: 'Checks indexed Local only sources only.',
              warnings: [],
            },
            matches: [
              {
                match_id: 'm1',
                number: 1,
                placeholder: '[Quotation 1, kept on this computer]',
                match_kind: 'exact',
                matched_word_count: 12,
                similarity: 1,
                alterations_tolerated: [],
                source: {
                  work_id: 'work_1',
                  work_title: 'Quiet Canal Notes',
                  author: 'A. Author',
                  editors: '',
                  contributor_role: 'author',
                  section_id: 's1',
                  section_title: 'Ch. 1',
                  passage_id: 'p1',
                  ai_permission: 'local_only',
                  permission_origin: 'institutional_license',
                  permission_reason: 'Licensed copy',
                },
                locator: {
                  rung: 'section',
                  display: 'Ch. 1',
                  value: 'Ch. 1',
                  origin: 'section_heading',
                  origin_label: 'Section heading',
                  uses_page_witness: false,
                  verified: null,
                },
                additional_sources: [],
                span: {
                  start: 0,
                  end: 35,
                  length: 35,
                  area: 'text',
                  paragraph_index: 0,
                  note_id: null,
                  draft_location: 'Edited message',
                  segment_start: 0,
                  segment_end: 35,
                  matched_text: 'Edited prompt with restricted quote',
                  matched_text_sha256: 'abc',
                },
              },
            ],
          },
        });
      },
    );

    renderProjectChat(`/projects/proj_seminar_01/chat/${chat.id}`);
    await screen.findByText('First assistant answer.');

    await user.click(screen.getByRole('button', { name: /^Edit and resend:/i }));
    const editBox = screen.getByLabelText(/Edit prompt \(creates a new branch/i);
    await user.clear(editBox);
    await user.type(editBox, 'Edited prompt with restricted quote');
    await user.click(screen.getByRole('button', { name: 'Send edited branch' }));

    await screen.findByRole('heading', { level: 2, name: /Local only text detected/i });
    await user.click(screen.getByRole('button', { name: 'Cancel and edit message' }));
    await waitFor(() => {
      expect(document.activeElement).toBe(editBox);
    });

    // Trigger prompt again, then modify editDraftText -> stale outgoing prompt clears automatically!
    await user.click(screen.getByRole('button', { name: 'Send edited branch' }));
    const secondPromptHeading = await screen.findByRole('heading', {
      level: 2,
      name: /Local only text detected/i,
    });
    await waitFor(() => {
      expect(document.activeElement).toBe(secondPromptHeading);
    });
    await user.type(editBox, ' revised');
    expect(editBox).toHaveValue('Edited prompt with restricted quote revised');
    expect(
      screen.queryByRole('heading', { level: 2, name: /Local only text detected/i }),
    ).not.toBeInTheDocument();
  });

  it('disables Rename and Model level controls when the project is archived', async () => {
    const t1 = makeTurn({
      id: 'turn_00000000000000000031',
      turn_index: 1,
      role: 'user',
      content: 'Archived question.',
    });
    const t2 = makeTurn({
      id: 'turn_00000000000000000032',
      turn_index: 2,
      role: 'assistant',
      parent_turn_id: t1.id,
      content: 'First assistant answer.',
    });
    const chat = makeChatDetail({
      project_id: 'proj_archived_01',
      turns: [t1, t2],
      all_turns: [t1, t2],
      turn_count: 2,
    });
    const ws = makeWorkspace({
      project: {
        id: 'proj_archived_01',
        title: 'Archived Seminar Essay',
        archived: true,
        course_id: null,
        course_title: null,
        work_record_enabled: true,
        work_record_valid: true,
        work_record_status: 'valid',
        work_record_entry_count: 2,
        work_record_error: '',
        recording_notice: 'This project is archived; project chats are read-only.',
      },
      active_chat: chat,
      chats: [chat],
      assistant: {
        ...makeWorkspace().assistant,
        can_chat: false,
        blocker_reason:
          'This project is archived. Restore it on the project page before sending messages.',
      },
    });
    vi.spyOn(chatApi, 'apiGetProjectChatWorkspace').mockResolvedValue(ws);
    vi.spyOn(chatApi, 'apiGetProjectChat').mockResolvedValue(chat);

    renderProjectChat(`/projects/proj_archived_01/chat/${chat.id}`);
    await screen.findByText('First assistant answer.');

    expect(screen.getByLabelText('Model level for this chat')).toBeDisabled();
    expect(screen.getByRole('button', { name: /^Rename /i })).toBeDisabled();
  });

  it('displays effective chat activity rules, honest enforcement label, syllabus statement, and structured decline notices', async () => {
    const t1 = makeTurn({
      id: 'turn_decline_user_1',
      turn_index: 1,
      role: 'user',
      content: 'Write an outline for my seminar essay.',
      work_record_seq: 1,
    });
    const t2 = makeTurn({
      id: 'turn_decline_asst_2',
      turn_index: 2,
      role: 'assistant',
      parent_turn_id: t1.id,
      content:
        'I cannot create an outline under this course’s rules. Your syllabus states: "No AI outlines permitted." We can brainstorm thesis questions instead.',
      work_record_seq: 3,
      policy_declines: [
        {
          rule: 'outlining',
          rule_label: 'Outlining',
          policy_source: 'course',
          policy_source_label: 'Course',
          enforcement: 'instruction',
          enforcement_label: 'Instruction the assistant follows',
          reason: 'Outlining is not allowed by the course policy.',
          offered_alternative: 'Brainstorm thesis questions instead.',
          syllabus_statement_present: true,
          syllabus_statement_quoted: true,
          tool_call_id: 'call_decline_1',
          work_record_entry_id: 'wre_decline_2',
          work_record_seq: 2,
        },
      ],
    });
    const detail = makeChatDetail({ turns: [t1, t2], all_turns: [t1, t2] });
    const policy = makePolicy({
      course_id: 'course_hist_410',
      course_title: 'HIST 410',
      forbid_proofreading: true,
      forbid_proofreading_source: 'course',
      forbid_proofreading_source_label: 'Course',
      syllabus_ai_statement: 'No AI outlines permitted.',
    });
    const ws = makeWorkspace({
      active_chat: detail,
      chats: [detail],
      policy,
    });
    vi.spyOn(chatApi, 'apiGetProjectChatWorkspace').mockResolvedValue(ws);
    vi.spyOn(chatApi, 'apiGetProjectChat').mockResolvedValue(detail);

    renderProjectChat(`/projects/proj_seminar_01/chat/${detail.id}`);
    await screen.findByText(/Policy decline recorded:/i);

    const policySection = screen.getByRole('region', { name: 'Chat activity rules' });
    expect(
      within(policySection).getByText('Instruction the assistant follows'),
    ).toBeInTheDocument();
    expect(within(policySection).getByText('Brainstorming and Q&A')).toBeInTheDocument();
    expect(within(policySection).getByText('Outlining')).toBeInTheDocument();
    expect(within(policySection).getByText('Feedback on your draft')).toBeInTheDocument();
    expect(within(policySection).getByText('Writing text for your paper')).toBeInTheDocument();
    expect(within(policySection).getByText('Enforced in code')).toBeInTheDocument();
    expect(within(policySection).getByText(/Course syllabus AI statement/i)).toBeInTheDocument();
    expect(within(policySection).getByText('No AI outlines permitted.')).toBeInTheDocument();

    const declineNotice = screen.getByRole('region', { name: /Recorded policy decline for/i });
    expect(within(declineNotice).getByText('outlining')).toBeInTheDocument();
    expect(
      within(declineNotice).getByText(/Course syllabus AI statement quoted\./),
    ).toBeInTheDocument();
    expect(within(declineNotice).getByText(/Work record Entry #2/)).toBeInTheDocument();
  });

  it('blocks chat controls in code when forbid_all_ai is active while keeping existing turns readable', async () => {
    const t1 = makeTurn({
      id: 'turn_forbid_1',
      turn_index: 1,
      role: 'user',
      content: 'Earlier turn before policy tightened.',
      work_record_seq: 1,
    });
    const t2 = makeTurn({
      id: 'turn_forbid_2',
      turn_index: 2,
      role: 'assistant',
      parent_turn_id: t1.id,
      content: 'Earlier answer stays readable.',
      work_record_seq: 2,
    });
    const detail = makeChatDetail({ turns: [t1, t2], all_turns: [t1, t2] });
    const policy = makePolicy({
      forbid_all_ai: true,
      forbid_all_ai_source: 'course',
      forbid_all_ai_source_label: 'Course',
      course_id: 'course_strict_01',
      course_title: 'Strict Seminar',
      forbid_all_ai_reason:
        'Assistant chat is unavailable in this project because this project’s course AI policy sets “No AI assistance permitted” (forbid_all_ai), which is enforced in code.',
    });
    const ws = makeWorkspace({
      active_chat: detail,
      chats: [detail],
      policy,
      assistant: {
        ...makeWorkspace().assistant,
        can_chat: false,
        blocker_reason: policy.forbid_all_ai_reason ?? '',
      },
    });
    vi.spyOn(chatApi, 'apiGetProjectChatWorkspace').mockResolvedValue(ws);
    vi.spyOn(chatApi, 'apiGetProjectChat').mockResolvedValue(detail);

    renderProjectChat(`/projects/proj_seminar_01/chat/${detail.id}`);
    await screen.findByText('Earlier answer stays readable.');

    const unavailableBanner = screen.getByRole('region', {
      name: /Assistant chat unavailable — No AI assistance permitted/i,
    });
    expect(within(unavailableBanner).getByText('Enforced in code')).toBeInTheDocument();
    expect(within(unavailableBanner).getByText('forbid_all_ai')).toBeInTheDocument();
    expect(
      within(unavailableBanner).getByText(
        /blocked in code while .*starting new project chats is disabled here/i,
      ),
    ).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'New project chat' })).toBeDisabled();
    expect(screen.getByLabelText('Message')).toBeDisabled();
    expect(screen.getByRole('button', { name: /^Send$/ })).toBeDisabled();
    expect(screen.getByRole('button', { name: /^Edit and resend:/i })).toBeDisabled();
    expect(screen.getByRole('button', { name: /^Regenerate reply:/i })).toBeDisabled();
    expect(screen.getByLabelText('Model level for this chat')).toBeDisabled();
  });

  it('updates policy banner live when a send is blocked by forbid_all_ai mid-chat', async () => {
    const user = userEvent.setup();
    const detail = makeChatDetail({ turns: [], all_turns: [] });
    const ws = makeWorkspace({ active_chat: detail, chats: [detail] });
    vi.spyOn(chatApi, 'apiGetProjectChatWorkspace').mockResolvedValue(ws);
    vi.spyOn(chatApi, 'apiGetProjectChat').mockResolvedValue(detail);

    const tightenedPolicy = makePolicy({ forbid_all_ai: true });
    vi.spyOn(chatApi, 'apiStreamProjectChatMessage').mockRejectedValue(
      new ChatApiError(
        tightenedPolicy.forbid_all_ai_reason ?? 'Blocked under forbid_all_ai.',
        409,
        'ai_policy_forbidden',
        undefined,
        undefined,
        null,
        null,
        null,
        false,
        null,
        null,
        null,
        tightenedPolicy,
      ),
    );

    renderProjectChat(`/projects/proj_seminar_01/chat/${detail.id}`);
    await screen.findByRole('heading', { name: 'Chat activity rules' });

    await user.type(screen.getByLabelText('Message'), 'Attempt send after tightening');
    await user.click(screen.getByRole('button', { name: /^Send$/ }));

    await screen.findByRole('heading', {
      name: /Assistant chat unavailable — No AI assistance permitted/i,
    });
    expect(screen.getByLabelText('Message')).toBeDisabled();
    expect(screen.getByRole('button', { name: 'New project chat' })).toBeDisabled();
  });

  it('clears step-1 streaming preview on stage=declining so step-2 reply is not concatenated', async () => {
    const user = userEvent.setup();
    const detail = makeChatDetail({ turns: [], all_turns: [] });
    const ws = makeWorkspace({ active_chat: detail, chats: [detail] });
    vi.spyOn(chatApi, 'apiGetProjectChatWorkspace').mockResolvedValue(ws);
    vi.spyOn(chatApi, 'apiGetProjectChat').mockResolvedValue(detail);

    let emitEvent: ((ev: chatApi.ProjectChatStreamEvent) => void) | null = null;
    let resolveStream: (() => void) | null = null;
    vi.spyOn(chatApi, 'apiStreamProjectChatMessage').mockImplementation(
      async (_pid, _cid, _payload, onEvent) => {
        emitEvent = onEvent;
        await new Promise<void>((resolve) => {
          resolveStream = resolve;
        });
      },
    );

    renderProjectChat(`/projects/proj_seminar_01/chat/${detail.id}`);
    await screen.findByRole('heading', { name: 'Chat activity rules' });

    await user.selectOptions(screen.getByLabelText('Reply delivery'), 'stream');
    await user.type(screen.getByLabelText('Message'), 'Write an outline for my essay.');
    await user.click(screen.getByRole('button', { name: /^Send$/ }));

    await waitFor(() => expect(emitEvent).not.toBeNull());
    act(() => {
      emitEvent?.({ type: 'status', stage: 'receiving', message: 'Receiving reply…' });
      emitEvent?.({ type: 'delta', text: 'Step-1 preamble text' });
    });
    expect(await screen.findByText('Step-1 preamble text')).toBeInTheDocument();

    act(() => {
      emitEvent?.({
        type: 'status',
        stage: 'declining',
        message: 'Recording activity-rule decline and preparing reply…',
      });
    });
    await waitFor(() => {
      expect(screen.queryByText('Step-1 preamble text')).not.toBeInTheDocument();
    });

    act(() => {
      emitEvent?.({ type: 'status', stage: 'receiving', message: 'Receiving reply…' });
      emitEvent?.({ type: 'delta', text: 'Calm step-2 decline reply.' });
    });
    expect(await screen.findByText('Calm step-2 decline reply.')).toBeInTheDocument();
    expect(screen.queryByText(/Step-1 preamble text/)).not.toBeInTheDocument();

    act(() => {
      resolveStream?.();
    });
  });

  it('preserves unsaved Edit-and-resend draft when forbid_all_ai activates mid-session', async () => {
    const user = userEvent.setup();
    const t1 = makeTurn({
      id: 'turn_keep_edit_1',
      turn_index: 1,
      role: 'user',
      content: 'Original question.',
      work_record_seq: 1,
    });
    const t2 = makeTurn({
      id: 'turn_keep_edit_2',
      turn_index: 2,
      role: 'assistant',
      parent_turn_id: t1.id,
      content: 'Original reply.',
      work_record_seq: 2,
    });
    const detail = makeChatDetail({ turns: [t1, t2], all_turns: [t1, t2] });
    const ws = makeWorkspace({ active_chat: detail, chats: [detail] });
    vi.spyOn(chatApi, 'apiGetProjectChatWorkspace').mockResolvedValue(ws);
    vi.spyOn(chatApi, 'apiGetProjectChat').mockResolvedValue(detail);

    const tightenedPolicy = makePolicy({ forbid_all_ai: true });
    vi.spyOn(chatApi, 'apiStreamProjectChatMessage').mockRejectedValue(
      new ChatApiError(
        tightenedPolicy.forbid_all_ai_reason ?? 'Blocked under forbid_all_ai.',
        409,
        'ai_policy_forbidden',
        undefined,
        undefined,
        null,
        null,
        null,
        false,
        null,
        null,
        null,
        tightenedPolicy,
      ),
    );

    renderProjectChat(`/projects/proj_seminar_01/chat/${detail.id}`);
    await screen.findByText('Original reply.');

    await user.click(screen.getByRole('button', { name: /^Edit and resend:/i }));
    const editBox = screen.getByLabelText(/Edit prompt/i);
    await user.clear(editBox);
    await user.type(editBox, 'My carefully revised prompt text');
    await user.click(screen.getByRole('button', { name: 'Send edited branch' }));

    await screen.findByRole('heading', {
      name: /Assistant chat unavailable — No AI assistance permitted/i,
    });
    // Edit textarea remains open with the author's unsaved text intact, while submission is disabled.
    expect(screen.getByLabelText(/Edit prompt/i)).toHaveValue('My carefully revised prompt text');
    expect(screen.getByRole('button', { name: 'Send edited branch' })).toBeDisabled();
  });

  it('rejects malformed or missing policy payloads at the chatApi boundary', () => {
    expect(() => chatApi.parseProjectChatPolicyInfo(null)).toThrow(ChatApiError);
    expect(() => chatApi.parseProjectChatPolicyInfo({ scope_id: 'p1' })).toThrow(ChatApiError);
  });

  it('handles tool-step cap prompt, Continue resume, research badges, and clean everyday copy', async () => {
    const user = userEvent.setup();
    const emptyChat = makeChatDetail({ turns: [], all_turns: [] });
    const ws = makeWorkspace({ active_chat: emptyChat, chats: [emptyChat] });
    vi.spyOn(chatApi, 'apiGetProjectChatWorkspace').mockResolvedValue(ws);
    vi.spyOn(chatApi, 'apiGetProjectChat').mockResolvedValue(emptyChat);

    const ptrLocal: chatApi.ChatPassagePointer = {
      handle: 'pp_aaaaaaaaaaaaaaaaaaaaaaaa',
      target_kind: 'passage',
      work_id: 'work_harbor',
      passage_id: 'pass_harbor_22',
      unit_id: 'unit_harbor_1',
      title: 'Harbor Ethics',
      authors: ['Mira Vance'],
      heading: 'Watchkeeping',
      locator: { kind: 'page', display: 'p. 22', value: '22' },
      ai_permission: 'local_only',
      pointer_only: true,
      match_kind: 'direct',
      match_label: 'Direct match',
      scripture_provenance: 'inferred',
      scripture_label: 'Inferred Scripture reference (from context)',
      tool_name: 'search_library',
      referenced_in_reply: true,
      available_locally: true,
      read_url: '/read/pass_harbor_22',
      bookshare_reader_url: null,
      bookshare_id: null,
    };
    const step1: chatApi.ChatToolCallRecord = {
      step_number: 1,
      call_id: 'call_1',
      tool_name: 'search_library',
      status: 'completed',
      status_line: 'Step 1 of 2: Searching your library (exact) for “watchkeeping”',
      summary: 'Exact search for “watchkeeping”: 1 direct match.',
      mode: 'exact',
      semantic_active: false,
      direct_count: 1,
      connections_count: 0,
      explicit_matches: null,
      inferred_matches: null,
      pointer_count: 1,
      rule: null,
      policy_source: null,
      work_record_entry_id: 'wre_4',
      work_record_seq: 4,
    };
    const decision: chatApi.ChatStepCapDecision = {
      allowed: false,
      ask_to_continue: true,
      can_continue: true,
      hard_limit_reached: false,
      next_step_number: 3,
      steps_taken: 2,
      step_limit: 2,
      active_ceiling: 2,
      continuations_granted: 0,
      max_total_steps: 6,
      remaining_in_window: 0,
      remaining_total: 4,
      prompt_message: 'Paused after 2 library research steps. Continue with 2 more steps?',
    };
    const pending: chatApi.ChatPendingContinuation = {
      id: 'cont_proj_1',
      chat_id: emptyChat.id,
      home_kind: 'project',
      project_id: 'proj_seminar_01',
      request_id: 'req_proj_1',
      user_turn_id: 'turn_res_1',
      provider: 'openai',
      requested_model: 'gpt-6.2-sol',
      reported_model: 'gpt-6.2-sol',
      level: 'everyday',
      level_label: 'Everyday',
      steps_taken: 2,
      created_at: '2026-12-07T09:05:00Z',
      updated_at: '2026-12-07T09:05:10Z',
      decision,
      tool_calls: [step1],
      passage_pointers: [ptrLocal],
    };
    const tUser = makeTurn({
      id: 'turn_res_1',
      turn_index: 1,
      role: 'user',
      content: 'Find watchkeeping passages.',
      work_record_seq: 3,
    });
    const pausedChat = makeChatDetail({
      turns: [tUser],
      all_turns: [tUser],
      pending_continuation: pending,
    });
    const tAssistant = makeTurn({
      id: 'turn_res_2',
      turn_index: 2,
      role: 'assistant',
      parent_turn_id: tUser.id,
      content: 'See [pp_aaaaaaaaaaaaaaaaaaaaaaaa] for the watchkeeping discussion.',
      work_record_seq: 5,
      tool_calls: [step1],
      passage_pointers: [ptrLocal],
    });
    const doneChat = makeChatDetail({
      turns: [tUser, tAssistant],
      all_turns: [tUser, tAssistant],
      pending_continuation: null,
    });

    vi.spyOn(chatApi, 'apiStreamProjectChatMessage').mockImplementation(
      async (_projectId, _chatId, _options, onEvent) => {
        onEvent({
          type: 'tool_step',
          stage: 'tool_step',
          step_number: 1,
          step_limit: 2,
          active_ceiling: 2,
          tool_name: 'search_library',
          message: step1.status_line,
        });
        onEvent({
          type: 'ask_to_continue',
          request_id: 'req_proj_1',
          continuation_id: 'cont_proj_1',
          decision,
          chat: pausedChat,
          user_turn: tUser,
          pending_continuation: pending,
          budget: makeMeter(),
          message: 'Tool-step limit reached.',
        });
      },
    );
    const continueSpy = vi
      .spyOn(chatApi, 'apiStreamContinueProjectChat')
      .mockImplementation(async (_projectId, _chatId, _options, onEvent) => {
        onEvent({
          type: 'done',
          request_id: 'req_proj_1',
          chat: doneChat,
          user_turn: tUser,
          assistant_turn: tAssistant,
          budget: makeMeter(),
        });
      });

    const { container } = renderProjectChat();
    const composer = await screen.findByLabelText('Message', { exact: true });
    await user.type(composer, 'Find watchkeeping passages.');
    await user.click(screen.getByRole('button', { name: 'Send' }));

    await screen.findByRole('heading', { name: /Tool-step limit reached/i });
    expect(composer).toBeDisabled();
    expect(container.textContent ?? '').not.toMatch(FORBIDDEN_EVERYDAY_RE);

    await user.click(screen.getByRole('button', { name: 'Continue (up to 2 more steps)' }));
    await screen.findByRole('link', { name: 'Open passage: Harbor Ethics, p. 22' });
    expect(
      screen.getByRole('link', {
        name: 'Open passage: Harbor Ethics, p. 22 (Local only — Passage pointer)',
      }),
    ).toBeInTheDocument();
    expect(continueSpy).toHaveBeenCalledWith(
      'proj_seminar_01',
      emptyChat.id,
      expect.objectContaining({ continuation_id: 'cont_proj_1', action: 'continue' }),
      expect.any(Function),
      expect.any(AbortSignal),
    );
    expect(screen.getByText('Direct match')).toBeInTheDocument();
    expect(screen.getByText('Inferred Scripture reference (from context)')).toBeInTheDocument();
    expect(screen.getByText('Local only — Passage pointer')).toBeInTheDocument();
    expect(container.textContent ?? '').not.toMatch(FORBIDDEN_EVERYDAY_RE);
  });

  it('restores earlier branch selection, scroll position, and passage link focus when returning from reader', async () => {
    const user = userEvent.setup();
    const scrollSpy = vi.spyOn(window, 'scrollTo').mockImplementation(() => {});
    Object.defineProperty(window, 'scrollY', { value: 360, configurable: true });

    const ptrA: chatApi.ChatPassagePointer = {
      handle: 'pp_bbbbbbbbbbbbbbbbbbbbbbbb',
      target_kind: 'passage',
      work_id: 'work_a',
      passage_id: 'pass_canal_7',
      unit_id: null,
      title: 'Canal Manual',
      authors: ['Nora Vance'],
      heading: 'Locks',
      locator: { kind: 'page', display: 'p. 7', value: '7' },
      ai_permission: 'local_only',
      pointer_only: true,
      match_kind: 'direct',
      match_label: 'Direct match',
      scripture_provenance: null,
      scripture_label: null,
      tool_name: 'search_library',
      referenced_in_reply: true,
      available_locally: true,
      read_url: '/read/pass_canal_7',
      bookshare_reader_url: null,
      bookshare_id: null,
    };

    const t1 = makeTurn({
      id: 'turn_rt_1',
      turn_index: 1,
      role: 'user',
      content: 'Check locks.',
    });
    const t2a = makeTurn({
      id: 'turn_rt_2a',
      turn_index: 2,
      role: 'assistant',
      parent_turn_id: t1.id,
      content: 'Earlier branch points to [pp_bbbbbbbbbbbbbbbbbbbbbbbb].',
      branch_index: 1,
      branch_count: 2,
      sibling_turn_ids: ['turn_rt_2a', 'turn_rt_2b'],
      on_latest_path: false,
      passage_pointers: [ptrA],
    });
    const t2b = makeTurn({
      id: 'turn_rt_2b',
      turn_index: 3,
      role: 'assistant',
      parent_turn_id: t1.id,
      regenerates_turn_id: t2a.id,
      content: 'Latest branch reply without links.',
      branch_index: 2,
      branch_count: 2,
      sibling_turn_ids: ['turn_rt_2a', 'turn_rt_2b'],
      on_latest_path: true,
    });
    const detail = makeChatDetail({
      turns: [t1, t2b],
      all_turns: [t1, t2a, t2b],
      latest_path_turn_ids: [t1.id, t2b.id],
      branch_count: 1,
    });
    const ws = makeWorkspace({ active_chat: detail, chats: [detail] });
    vi.spyOn(chatApi, 'apiGetProjectChatWorkspace').mockResolvedValue(ws);
    vi.spyOn(chatApi, 'apiGetProjectChat').mockResolvedValue(detail);

    renderProjectChat(`/projects/proj_seminar_01/chat/${detail.id}`);
    await screen.findByText('Latest branch reply without links.');

    // Switch to earlier branch 1 of 2 and click Open passage.
    await user.click(screen.getByRole('button', { name: 'Previous assistant response' }));
    const openPassage = await screen.findByRole('link', {
      name: /Open passage: Canal Manual, p\. 7$/i,
    });
    await user.click(openPassage);

    // Reader stub shows Return to chat banner.
    await screen.findByRole('heading', { name: 'Passage Reader Stub' });
    const returnLink = screen.getByRole('link', { name: /Return to chat:/i });
    await user.click(returnLink);

    // Earlier branch, scroll position, and passage link focus are restored!
    await screen.findByText(/Viewing an earlier branch/i);
    await waitFor(() => {
      expect(scrollSpy).toHaveBeenCalledWith(0, 360);
      expect(document.activeElement?.id).toBe(`chat-ptr-${t2a.id}-${ptrA.handle}`);
    });
  });

  it('announces pending suggested selections on reply and lets the author confirm or dismiss them in place', async () => {
    const user = userEvent.setup();
    const pendingLocal: chatApi.ChatSelectionSuggestion = {
      id: 'sugg_page_1',
      chat_id: 'chat_11112222333344445555',
      turn_id: 'turn_sugg_asst_1',
      home_kind: 'project',
      project_id: 'proj_seminar_01',
      status: 'pending',
      work_id: 'work_canal',
      work_title: 'Quiet Canal Notes',
      unit_id: 'unit_canal',
      unit_title: 'Chapter One',
      passage_id: 'pass_canal',
      pointer_handle: 'pp_111111111111111111111111',
      ai_permission: 'local_only',
      pointer_only: true,
      reason: 'Key watchkeeping quote.',
      available_locally: true,
      unavailable_reason: null,
      preview_text: 'Velvet lanterns drift slowly across the quiet northern canal.',
      char_count: 60,
      block_count: 1,
      locator: { kind: 'page', display: 'p. 14', value: '14' },
      attribution: 'Mira Vance',
      warnings: [],
      read_url: '/read/pass_canal',
      bookshare_reader_url: null,
      bookshare_id: null,
      selection_id: null,
      receipt_id: null,
      selection_url: null,
      citation_url: null,
      provenance: null,
      dismiss_reason: null,
      suggestion_work_record_entry_id: 'wr_s1',
      suggestion_work_record_seq: 4,
      decision_work_record_entry_id: null,
      decision_work_record_seq: null,
      work_record_entry_id: 'wr_s1',
      work_record_seq: 4,
      created_at: '2026-12-07T15:00:00Z',
      decided_at: null,
    };
    const pendingSecond: chatApi.ChatSelectionSuggestion = {
      ...pendingLocal,
      id: 'sugg_page_2',
      pointer_handle: 'pp_222222222222222222222222',
      work_id: 'work_cedar',
      work_title: 'Cedar Bridge',
      ai_permission: 'external_allowed',
      pointer_only: false,
      reason: 'Secondary schedule note.',
      preview_text: 'Cedar bridge archives preserve local ferry schedules.',
      char_count: 52,
      attribution: 'Morgan Reed',
    };

    const confirmedLocal: chatApi.ChatSelectionSuggestion = {
      ...pendingLocal,
      status: 'confirmed',
      decided_at: '2026-12-07T15:02:00Z',
      selection_id: 'sel_confirmed_01',
      receipt_id: 'rcpt_confirmed_01',
      provenance: 'suggested by the assistant, accepted by the author',
      selection_url: '/selections/sel_confirmed_01',
      citation_url: '/cite/selection/sel_confirmed_01',
      decision_work_record_entry_id: 'wr_conf_1',
      decision_work_record_seq: 5,
      work_record_entry_id: 'wr_conf_1',
      work_record_seq: 5,
    };
    const dismissedSecond: chatApi.ChatSelectionSuggestion = {
      ...pendingSecond,
      status: 'dismissed',
      decided_at: '2026-12-07T15:03:00Z',
      dismiss_reason: null,
      decision_work_record_entry_id: 'wr_dis_2',
      decision_work_record_seq: 6,
      work_record_entry_id: 'wr_dis_2',
      work_record_seq: 6,
    };

    const tUser = makeTurn({
      id: 'turn_sugg_user_1',
      turn_index: 1,
      role: 'user',
      content: 'Suggest passages for my essay.',
      work_record_seq: 2,
    });
    const tAsstPending = makeTurn({
      id: 'turn_sugg_asst_1',
      turn_index: 2,
      role: 'assistant',
      parent_turn_id: tUser.id,
      content: 'Here are two suggested selections for you to review locally.',
      work_record_seq: 4,
      suggested_selections: [pendingLocal, pendingSecond],
    });
    const initialChat = makeChatDetail({ turns: [], all_turns: [], turn_count: 0 });
    const afterReplyChat = makeChatDetail({
      turns: [tUser, tAsstPending],
      all_turns: [tUser, tAsstPending],
      latest_path_turn_ids: [tUser.id, tAsstPending.id],
      turn_count: 2,
    });
    const afterConfirmChat = makeChatDetail({
      turns: [tUser, { ...tAsstPending, suggested_selections: [confirmedLocal, pendingSecond] }],
      all_turns: [
        tUser,
        { ...tAsstPending, suggested_selections: [confirmedLocal, pendingSecond] },
      ],
      latest_path_turn_ids: [tUser.id, tAsstPending.id],
      turn_count: 2,
    });
    const afterDismissChat = makeChatDetail({
      turns: [tUser, { ...tAsstPending, suggested_selections: [confirmedLocal, dismissedSecond] }],
      all_turns: [
        tUser,
        { ...tAsstPending, suggested_selections: [confirmedLocal, dismissedSecond] },
      ],
      latest_path_turn_ids: [tUser.id, tAsstPending.id],
      turn_count: 2,
    });

    const ws = makeWorkspace({ active_chat: initialChat, chats: [initialChat] });
    vi.spyOn(chatApi, 'apiGetProjectChatWorkspace').mockResolvedValue(ws);
    vi.spyOn(chatApi, 'apiGetProjectChat').mockResolvedValue(initialChat);
    vi.spyOn(chatApi, 'apiStreamProjectChatMessage').mockImplementation(
      async (_pid, _cid, _opts, onEvent) => {
        onEvent({
          type: 'done',
          request_id: 'req_sugg_1',
          chat: afterReplyChat,
          user_turn: tUser,
          assistant_turn: tAsstPending,
          budget: ws.budget,
        });
      },
    );
    const confirmSpy = vi.spyOn(chatApi, 'apiConfirmProjectChatSuggestion').mockResolvedValue({
      ok: true,
      status: 'confirmed',
      already_decided: false,
      message: 'Saved Selection as yours (suggested by the assistant, accepted by the author).',
      suggestion: confirmedLocal,
      selection: { id: 'sel_confirmed_01' },
      chat: afterConfirmChat,
    });
    const dismissSpy = vi.spyOn(chatApi, 'apiDismissProjectChatSuggestion').mockResolvedValue({
      ok: true,
      status: 'dismissed',
      already_decided: false,
      message: 'Dismissed suggested selection.',
      suggestion: dismissedSecond,
      selection: null,
      chat: afterDismissChat,
    });

    renderProjectChat(`/projects/proj_seminar_01/chat/${initialChat.id}`);
    const composer = await screen.findByLabelText('Message');
    await user.type(composer, 'Suggest passages for my essay.');
    await user.click(screen.getByRole('button', { name: 'Send' }));

    await screen.findByText(/Velvet lanterns drift slowly across the quiet northern canal\./i);
    await waitFor(() => {
      expect(screen.getByRole('status')).toHaveTextContent(
        /2 suggested selections awaiting your confirmation/i,
      );
    });

    // Confirm first suggestion (Local only preview) with one action!
    await user.click(screen.getByRole('button', { name: /Confirm selection: Quiet Canal Notes/i }));
    expect(confirmSpy).toHaveBeenCalledWith('proj_seminar_01', initialChat.id, 'sugg_page_1');
    const openSelLink = await screen.findByRole('link', {
      name: /Open saved selection: Quiet Canal Notes/i,
    });
    expect(openSelLink).toHaveAttribute('href', '/selections/sel_confirmed_01');
    await waitFor(() => {
      expect(screen.getByRole('status')).toHaveTextContent(
        /suggested by the assistant, accepted by the author/i,
      );
    });

    // Dismiss second suggestion!
    await user.click(
      screen.getByRole('button', { name: /Dismiss suggested selection: Cedar Bridge/i }),
    );
    expect(dismissSpy).toHaveBeenCalledWith('proj_seminar_01', initialChat.id, 'sugg_page_2');
    await screen.findByText('Dismissed');
    await waitFor(() => {
      expect(screen.getByRole('status')).toHaveTextContent(/Dismissed suggested selection/i);
    });
  });

  it('guards in-flight suggestion confirm/dismiss across chat switches and avoids marking paused work records verified', async () => {
    const user = userEvent.setup();
    const chatAId = 'chat_aaaa1111222233334444';
    const chatBId = 'chat_bbbb1111222233334444';

    const pendingSuggA1: chatApi.ChatSelectionSuggestion = {
      id: 'sugg_switch_a1',
      chat_id: chatAId,
      turn_id: 'turn_switch_a_asst',
      home_kind: 'project',
      project_id: 'proj_seminar_01',
      status: 'pending',
      work_id: 'work_canal',
      work_title: 'Quiet Canal Notes',
      unit_id: 'unit_canal',
      unit_title: 'Chapter One',
      passage_id: 'pass_canal',
      pointer_handle: 'pp_111111111111111111111111',
      ai_permission: 'local_only',
      pointer_only: true,
      reason: 'Check watchkeeping quote.',
      available_locally: true,
      unavailable_reason: null,
      preview_text: 'Chat A local preview text.',
      char_count: 26,
      block_count: 1,
      locator: { kind: 'page', display: 'p. 14', value: '14' },
      attribution: 'Mira Vance',
      warnings: [],
      read_url: '/read/pass_canal',
      bookshare_reader_url: null,
      bookshare_id: null,
      selection_id: null,
      receipt_id: null,
      selection_url: null,
      citation_url: null,
      provenance: null,
      dismiss_reason: null,
      suggestion_work_record_entry_id: 'wr_sugg_4',
      suggestion_work_record_seq: 4,
      decision_work_record_entry_id: null,
      decision_work_record_seq: null,
      work_record_entry_id: 'wr_sugg_4',
      work_record_seq: 4,
      created_at: '2026-12-07T15:00:00Z',
      decided_at: null,
    };
    const pendingSuggA2: chatApi.ChatSelectionSuggestion = {
      ...pendingSuggA1,
      id: 'sugg_switch_a2',
      work_id: 'work_cedar',
      work_title: 'Cedar Bridge',
      preview_text: 'Second suggestion preview.',
    };
    const confirmedSuggA1: chatApi.ChatSelectionSuggestion = {
      ...pendingSuggA1,
      status: 'confirmed',
      decided_at: '2026-12-07T15:05:00Z',
      selection_id: 'sel_switch_01',
      provenance: 'suggested by the assistant, accepted by the author',
      decision_work_record_entry_id: null,
      decision_work_record_seq: null,
      work_record_entry_id: null,
      work_record_seq: null,
    };
    const dismissedSuggA2: chatApi.ChatSelectionSuggestion = {
      ...pendingSuggA2,
      status: 'dismissed',
      decided_at: '2026-12-07T15:06:00Z',
      decision_work_record_entry_id: null,
      decision_work_record_seq: null,
      work_record_entry_id: null,
      work_record_seq: null,
    };

    const turnA = makeTurn({
      id: 'turn_switch_a_asst',
      chat_id: chatAId,
      turn_index: 1,
      role: 'assistant',
      content: 'Chat A reply body.',
      suggested_selections: [pendingSuggA1, pendingSuggA2],
    });
    const chatA = makeChatDetail({
      id: chatAId,
      title: 'Project Chat A',
      turns: [turnA],
      all_turns: [turnA],
      latest_path_turn_ids: [turnA.id],
      turn_count: 1,
    });
    const chatAConfirmed = makeChatDetail({
      ...chatA,
      turns: [{ ...turnA, suggested_selections: [confirmedSuggA1, pendingSuggA2] }],
      all_turns: [{ ...turnA, suggested_selections: [confirmedSuggA1, pendingSuggA2] }],
    });
    const chatADismissed = makeChatDetail({
      ...chatA,
      turns: [{ ...turnA, suggested_selections: [pendingSuggA1, dismissedSuggA2] }],
      all_turns: [{ ...turnA, suggested_selections: [pendingSuggA1, dismissedSuggA2] }],
    });

    const turnB = makeTurn({
      id: 'turn_switch_b_asst',
      chat_id: chatBId,
      turn_index: 1,
      role: 'assistant',
      content: 'Chat B distinct reply text.',
    });
    const chatB = makeChatDetail({
      id: chatBId,
      title: 'Project Chat B',
      turns: [turnB],
      all_turns: [turnB],
      latest_path_turn_ids: [turnB.id],
      turn_count: 1,
    });

    const baseWs = makeWorkspace({
      active_chat: chatA,
      chats: [chatA, chatB],
    });
    const pausedWs: chatApi.ProjectChatWorkspaceData = {
      ...baseWs,
      project: {
        ...baseWs.project,
        work_record_enabled: false,
        work_record_status: 'paused',
        work_record_entry_count: 4,
      },
    };

    let resolveConfirm!: (value: chatApi.ProjectChatSuggestionDecisionResult) => void;
    const deferredConfirm = new Promise<chatApi.ProjectChatSuggestionDecisionResult>((res) => {
      resolveConfirm = res;
    });
    let rejectDismiss!: (reason?: unknown) => void;
    const deferredDismiss = new Promise<chatApi.ProjectChatSuggestionDecisionResult>(
      (_res, rej) => {
        rejectDismiss = rej;
      },
    );

    vi.spyOn(chatApi, 'apiGetProjectChatWorkspace').mockResolvedValue(pausedWs);
    vi.spyOn(chatApi, 'apiGetProjectChat').mockImplementation(async (_pid, cid) =>
      cid === chatBId ? chatB : chatA,
    );
    vi.spyOn(chatApi, 'apiConfirmProjectChatSuggestion').mockReturnValueOnce(deferredConfirm);
    vi.spyOn(chatApi, 'apiDismissProjectChatSuggestion')
      .mockResolvedValueOnce({
        ok: true,
        status: 'dismissed',
        already_decided: false,
        message: 'Dismissed suggested selection without creating a Selection.',
        suggestion: dismissedSuggA2,
        selection: null,
        chat: chatADismissed,
      })
      .mockReturnValueOnce(deferredDismiss);

    renderProjectChat(`/projects/proj_seminar_01/chat/${chatAId}`);
    await screen.findByText('Chat A reply body.');

    // First verify dismissing while work_record_enabled=false does NOT claim recorded or flip status to verified!
    await user.click(
      screen.getByRole('button', { name: /Dismiss suggested selection: Cedar Bridge/i }),
    );
    await screen.findByText(/Dismissed by author — no Selection was created\./i);
    expect(screen.queryByText(/Recorded in project work record/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/Work record active/i)).not.toBeInTheDocument();

    // Start confirming suggestion 1 on Chat A, then switch immediately to Chat B BEFORE it resolves.
    await user.click(screen.getByRole('button', { name: /Confirm selection: Quiet Canal Notes/i }));
    await user.click(screen.getByRole('link', { name: /Project Chat B/i }));
    await screen.findByText('Chat B distinct reply text.');

    // Resolving Chat A's confirm must NOT overwrite Chat B's transcript!
    resolveConfirm({
      ok: true,
      status: 'confirmed',
      already_decided: false,
      message: 'Saved Selection as yours.',
      suggestion: confirmedSuggA1,
      selection: { id: 'sel_switch_01' },
      chat: chatAConfirmed,
    });
    await waitFor(() => {
      expect(screen.getByText('Chat B distinct reply text.')).toBeInTheDocument();
    });
    expect(screen.queryByText('Chat A reply body.')).not.toBeInTheDocument();

    // Switch back to Chat A, trigger a failing dismiss, switch back to Chat B before rejection,
    // and ensure Chat A's error never leaks onto Chat B!
    await user.click(screen.getByRole('link', { name: /Project Chat A/i }));
    await screen.findByText('Chat A reply body.');
    await user.click(
      screen.getByRole('button', { name: /Dismiss suggested selection: Cedar Bridge/i }),
    );
    await user.click(screen.getByRole('link', { name: /Project Chat B/i }));
    await screen.findByText('Chat B distinct reply text.');

    rejectDismiss(new Error('Chat A transient failure'));
    await new Promise((r) => setTimeout(r, 40));
    expect(screen.queryByText(/Chat A transient failure/i)).not.toBeInTheDocument();
    expect(screen.getByText('Chat B distinct reply text.')).toBeInTheDocument();
  });

  it('merges out-of-order concurrent project suggestion decisions and preserves concurrent new replies', async () => {
    const user = userEvent.setup();
    const chatId = 'chat_cccc1111222233334444';

    const pendingSugg1: chatApi.ChatSelectionSuggestion = {
      id: 'sugg_proj_conc_1',
      chat_id: chatId,
      turn_id: 'turn_proj_conc_asst_1',
      home_kind: 'project',
      project_id: 'proj_seminar_01',
      status: 'pending',
      work_id: 'work_canal',
      work_title: 'Quiet Canal Notes',
      unit_id: 'unit_canal',
      unit_title: 'Chapter One',
      passage_id: 'pass_canal',
      pointer_handle: 'pp_111111111111111111111111',
      ai_permission: 'local_only',
      pointer_only: true,
      reason: 'First passage.',
      available_locally: true,
      unavailable_reason: null,
      preview_text: 'First project preview.',
      char_count: 22,
      block_count: 1,
      locator: { kind: 'page', display: 'p. 14', value: '14' },
      attribution: 'Mira Vance',
      warnings: [],
      read_url: '/read/pass_canal',
      bookshare_reader_url: null,
      bookshare_id: null,
      selection_id: null,
      receipt_id: null,
      selection_url: null,
      citation_url: null,
      provenance: null,
      dismiss_reason: null,
      suggestion_work_record_entry_id: 'wr_sugg_1',
      suggestion_work_record_seq: 3,
      decision_work_record_entry_id: null,
      decision_work_record_seq: null,
      work_record_entry_id: 'wr_sugg_1',
      work_record_seq: 3,
      created_at: '2026-12-07T15:00:00Z',
      decided_at: null,
    };
    const pendingSugg2: chatApi.ChatSelectionSuggestion = {
      ...pendingSugg1,
      id: 'sugg_proj_conc_2',
      work_id: 'work_cedar',
      work_title: 'Cedar Bridge',
      preview_text: 'Second project preview.',
    };
    const confirmedSugg1: chatApi.ChatSelectionSuggestion = {
      ...pendingSugg1,
      status: 'confirmed',
      decided_at: '2026-12-07T15:01:00Z',
      selection_id: 'sel_proj_conc_01',
      selection_url: '/selections/sel_proj_conc_01',
      provenance: 'suggested by the assistant, accepted by the author',
      decision_work_record_entry_id: 'wr_conf_conc_1',
      decision_work_record_seq: 5,
      work_record_entry_id: 'wr_conf_conc_1',
      work_record_seq: 5,
    };
    const dismissedSugg2: chatApi.ChatSelectionSuggestion = {
      ...pendingSugg2,
      status: 'dismissed',
      decided_at: '2026-12-07T15:01:30Z',
      decision_work_record_entry_id: 'wr_dis_conc_2',
      decision_work_record_seq: 6,
      work_record_entry_id: 'wr_dis_conc_2',
      work_record_seq: 6,
    };

    const tUser1 = makeTurn({
      id: 'turn_proj_conc_user_1',
      chat_id: chatId,
      turn_index: 1,
      role: 'user',
      content: 'Suggest two passages.',
      work_record_seq: 2,
    });
    const tAsst1 = makeTurn({
      id: 'turn_proj_conc_asst_1',
      chat_id: chatId,
      turn_index: 2,
      role: 'assistant',
      parent_turn_id: tUser1.id,
      content: 'Two project suggestions ready.',
      work_record_seq: 4,
      suggested_selections: [pendingSugg1, pendingSugg2],
    });
    const initialChat = makeChatDetail({
      id: chatId,
      title: 'Concurrent Project Chat',
      turns: [tUser1, tAsst1],
      all_turns: [tUser1, tAsst1],
      latest_path_turn_ids: [tUser1.id, tAsst1.id],
      turn_count: 2,
      latest_path_turn_count: 2,
      recorded_turn_count: 2,
      updated_at: '2026-12-07T15:00:00Z',
    });

    // Deliberately stale chat snapshot for Card 1 confirm (Card 2 still pending, Turns 3-4 missing).
    const staleConfirmChat = makeChatDetail({
      ...initialChat,
      turns: [tUser1, { ...tAsst1, suggested_selections: [confirmedSugg1, pendingSugg2] }],
      all_turns: [tUser1, { ...tAsst1, suggested_selections: [confirmedSugg1, pendingSugg2] }],
      updated_at: '2026-12-07T15:01:00Z',
    });
    const dismissChat = makeChatDetail({
      ...initialChat,
      turns: [tUser1, { ...tAsst1, suggested_selections: [pendingSugg1, dismissedSugg2] }],
      all_turns: [tUser1, { ...tAsst1, suggested_selections: [pendingSugg1, dismissedSugg2] }],
      updated_at: '2026-12-07T15:01:30Z',
    });

    const tUser2 = makeTurn({
      id: 'turn_proj_conc_user_2',
      chat_id: chatId,
      turn_index: 3,
      role: 'user',
      parent_turn_id: tAsst1.id,
      content: 'Follow-up in project chat.',
      work_record_seq: 7,
    });
    const tAsst2 = makeTurn({
      id: 'turn_proj_conc_asst_2',
      chat_id: chatId,
      turn_index: 4,
      role: 'assistant',
      parent_turn_id: tUser2.id,
      content: 'Project follow-up reply that must remain visible.',
      work_record_seq: 8,
    });
    const afterFollowUpChat = makeChatDetail({
      ...initialChat,
      turns: [
        tUser1,
        { ...tAsst1, suggested_selections: [pendingSugg1, dismissedSugg2] },
        tUser2,
        tAsst2,
      ],
      all_turns: [
        tUser1,
        { ...tAsst1, suggested_selections: [pendingSugg1, dismissedSugg2] },
        tUser2,
        tAsst2,
      ],
      latest_path_turn_ids: [tUser1.id, tAsst1.id, tUser2.id, tAsst2.id],
      turn_count: 4,
      latest_path_turn_count: 4,
      recorded_turn_count: 4,
      updated_at: '2026-12-07T15:02:00Z',
    });

    const ws = makeWorkspace({ active_chat: initialChat, chats: [initialChat] });
    let resolveConfirm!: (value: chatApi.ProjectChatSuggestionDecisionResult) => void;
    const deferredConfirm = new Promise<chatApi.ProjectChatSuggestionDecisionResult>((res) => {
      resolveConfirm = res;
    });

    vi.spyOn(chatApi, 'apiGetProjectChatWorkspace').mockResolvedValue(ws);
    vi.spyOn(chatApi, 'apiGetProjectChat').mockResolvedValue(initialChat);
    vi.spyOn(chatApi, 'apiConfirmProjectChatSuggestion').mockReturnValueOnce(deferredConfirm);
    vi.spyOn(chatApi, 'apiDismissProjectChatSuggestion').mockResolvedValueOnce({
      ok: true,
      status: 'dismissed',
      already_decided: false,
      message: 'Dismissed suggested selection.',
      suggestion: dismissedSugg2,
      selection: null,
      chat: dismissChat,
    });
    vi.spyOn(chatApi, 'apiStreamProjectChatMessage').mockImplementationOnce(
      async (_pid, _cid, _opts, onEvent) => {
        onEvent({
          type: 'done',
          request_id: 'req_proj_conc_follow',
          chat: afterFollowUpChat,
          user_turn: tUser2,
          assistant_turn: tAsst2,
          budget: ws.budget,
        });
      },
    );

    renderProjectChat(`/projects/proj_seminar_01/chat/${chatId}`);
    await screen.findByText('Two project suggestions ready.');

    // 1. Confirm Card 1 (stays in flight).
    await user.click(screen.getByRole('button', { name: /Confirm selection: Quiet Canal Notes/i }));

    // 2. Dismiss Card 2 (resolves first).
    await user.click(
      screen.getByRole('button', { name: /Dismiss suggested selection: Cedar Bridge/i }),
    );
    await screen.findByText(/Recorded in project work record \(#6\)\./i);

    // 3. Send a new turn while Card 1's confirm is still in flight.
    const composer = screen.getByLabelText('Message');
    await user.type(composer, 'Follow-up in project chat.');
    await user.click(screen.getByRole('button', { name: 'Send' }));
    await screen.findByText('Project follow-up reply that must remain visible.');

    // 4. Resolve Card 1's older snapshot — Card 1 becomes confirmed, Card 2 STAYS dismissed,
    //    AND Turns 3-4 STAY visible!
    resolveConfirm({
      ok: true,
      status: 'confirmed',
      already_decided: false,
      message: 'Saved Selection as yours.',
      suggestion: confirmedSugg1,
      selection: { id: 'sel_proj_conc_01' },
      chat: staleConfirmChat,
    });

    await screen.findByRole('link', { name: /Open saved selection: Quiet Canal Notes/i });
    expect(screen.getByText(/Recorded in project work record \(#6\)\./i)).toBeInTheDocument();
    expect(
      screen.queryByRole('button', { name: /Dismiss suggested selection: Cedar Bridge/i }),
    ).not.toBeInTheDocument();
    expect(
      screen.getByText('Project follow-up reply that must remain visible.'),
    ).toBeInTheDocument();
  });

  it('displays linked provenance banner, per-turn Linked after the fact badges, and announces linkAnnouncement state', async () => {
    const linkedUser = makeTurn({
      id: 'turn_lnk_1',
      turn_index: 1,
      role: 'user',
      content: 'Earlier course brainstorm prompt.',
      work_record_seq: 3,
      linked_after_the_fact: true,
      linked_at: '2026-12-07T14:00:00Z',
      link_entry_id: 'wre_link_2',
    });
    const linkedAsst = makeTurn({
      id: 'turn_lnk_2',
      turn_index: 2,
      role: 'assistant',
      parent_turn_id: linkedUser.id,
      content: 'Earlier course assistant reply.',
      work_record_seq: 4,
      linked_after_the_fact: true,
      linked_at: '2026-12-07T14:00:00Z',
      link_entry_id: 'wre_link_2',
    });
    const liveUser = makeTurn({
      id: 'turn_live_3',
      turn_index: 3,
      role: 'user',
      parent_turn_id: linkedAsst.id,
      content: 'Live follow-up inside the project.',
      work_record_seq: 5,
      linked_after_the_fact: false,
      linked_at: null,
      link_entry_id: null,
    });
    const detail = makeChatDetail({
      origin_home_kind: 'course',
      linked_from_course_id: 'course_maritime_1',
      linked_from_course_title: 'Maritime Trade Seminar',
      linked_at: '2026-12-07T14:00:00Z',
      link_entry_id: 'wre_link_2',
      started_project_from_chat: true,
      turns: [linkedUser, linkedAsst, liveUser],
      all_turns: [linkedUser, linkedAsst, liveUser],
    });
    const ws = makeWorkspace({ active_chat: detail, chats: [detail] });
    vi.spyOn(chatApi, 'apiGetProjectChatWorkspace').mockResolvedValue(ws);
    vi.spyOn(chatApi, 'apiGetProjectChat').mockResolvedValue(detail);

    render(
      <MemoryRouter
        initialEntries={[
          {
            pathname: `/projects/proj_seminar_01/chat/${detail.id}`,
            state: { linkAnnouncement: 'Linked course chat whole into Seminar Paper.' },
          },
        ]}
      >
        <Routes>
          <Route path="/projects/:projectId/chat/:chatId" element={<ProjectChatPage />} />
        </Routes>
      </MemoryRouter>,
    );

    expect(await screen.findByText('Earlier course assistant reply.')).toBeInTheDocument();
    expect(screen.getByText(/Linked from course chat/i)).toBeInTheDocument();
    expect(screen.getByText(/Maritime Trade Seminar/i)).toBeInTheDocument();
    expect(screen.getByText(/This project was started from this chat/i)).toBeInTheDocument();
    // Exactly the 2 linked turns carry the "Linked after the fact" badge; the 3rd live turn does not.
    expect(screen.getAllByText(/^Linked after the fact$/i)).toHaveLength(2);
    // Permanently mounted status live region announces the incoming linkAnnouncement.
    await waitFor(() =>
      expect(screen.getByRole('status')).toHaveTextContent(
        'Linked course chat whole into Seminar Paper.',
      ),
    );
  });
});
