import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { createRef } from 'react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import type {
  ChatCitationDraft,
  ChatPassagePointer,
  ChatPendingContinuation,
  ChatSelectionSuggestion,
  ChatToolCallRecord,
} from '../chatApi';
import * as apiModule from '../api';
import {
  CHAT_RETURN_STORAGE_KEY,
  clearSavedChatPosition,
  consumeChatPositionForPath,
  isSafeChatReturnPath,
  isSafeLocalReaderPath,
  saveChatReturnPosition,
} from '../chatReturn';
import {
  ChatCitationDrafts,
  ChatStepCapPrompt,
  ChatSuggestedSelections,
  ChatTurnSources,
  ChatTurnToolActivity,
  ReturnToChatBanner,
  readableReplyTextForSpeech,
  renderChatReplyParagraphs,
} from './ChatResearchView';

const PTR_LOCAL: ChatPassagePointer = {
  handle: 'pp_111111111111111111111111',
  target_kind: 'passage',
  work_id: 'work_local_1',
  passage_id: 'pass_local_1',
  unit_id: 'unit_local_1',
  title: 'Harbor Ethics',
  authors: ['Mira Vance'],
  heading: 'Chapter 1: Watchkeeping',
  locator: {
    kind: 'page',
    display: 'p. 14',
    value: '14',
  },
  ai_permission: 'local_only',
  pointer_only: true,
  match_kind: 'direct',
  match_label: 'Direct match',
  scripture_provenance: 'explicit',
  scripture_label: 'Explicit Scripture reference',
  tool_name: 'search_library',
  referenced_in_reply: true,
  available_locally: true,
  read_url: '/read/pass_local_1',
  bookshare_reader_url: null,
  bookshare_id: null,
};

const PTR_BOOKSHARE: ChatPassagePointer = {
  handle: 'pp_222222222222222222222222',
  target_kind: 'passage',
  work_id: 'work_bs_1',
  passage_id: 'pass_bs_1',
  unit_id: null,
  title: 'Civic Psalms Commentary',
  authors: ['Clara Reed'],
  heading: 'Psalm 23',
  locator: {
    kind: 'section',
    display: 'sec. "Psalm 23"',
    value: 'Psalm 23',
  },
  ai_permission: 'local_only',
  pointer_only: true,
  match_kind: 'connection',
  match_label: 'Possible connection',
  scripture_provenance: 'inferred',
  scripture_label: 'Inferred Scripture reference (from context)',
  tool_name: 'lookup_scripture_passage',
  referenced_in_reply: true,
  available_locally: false,
  read_url: null,
  bookshare_reader_url: 'https://read.bookshare.org/?bookshareId=9876543&href=psalm23.xhtml',
  bookshare_id: '9876543',
};

const PTR_UNSAFE: ChatPassagePointer = {
  handle: 'pp_333333333333333333333333',
  target_kind: 'work',
  work_id: 'work_bad_1',
  passage_id: null,
  unit_id: null,
  title: 'Unsafe Links Source',
  authors: [],
  heading: null,
  locator: null,
  ai_permission: 'external_ai_allowed',
  pointer_only: false,
  match_kind: null,
  match_label: null,
  scripture_provenance: null,
  scripture_label: null,
  tool_name: 'get_book_contents',
  referenced_in_reply: false,
  available_locally: false,
  read_url: '//evil.example/read/x',
  bookshare_reader_url: 'javascript:alert(1)',
  bookshare_id: null,
};

describe('chatReturn path validation and snapshot lifecycle', () => {
  beforeEach(() => {
    window.sessionStorage.clear();
  });

  afterEach(() => {
    window.sessionStorage.clear();
  });

  it('strictly allowlists chat return and local reader paths', () => {
    expect(isSafeChatReturnPath('/chat')).toBe(true);
    expect(isSafeChatReturnPath('/chat/chat_abc123')).toBe(true);
    expect(isSafeChatReturnPath('/projects/proj_1/chat')).toBe(true);
    expect(isSafeChatReturnPath('/projects/proj_1/chat/chat_abc123')).toBe(true);
    expect(isSafeChatReturnPath('//evil.example/chat')).toBe(false);
    expect(isSafeChatReturnPath('https://evil.example/chat')).toBe(false);
    expect(isSafeChatReturnPath('/chat/../settings')).toBe(false);
    expect(isSafeChatReturnPath('/read/p_1')).toBe(false);

    expect(isSafeLocalReaderPath('/read/pass_1')).toBe(true);
    expect(isSafeLocalReaderPath('/units/unit_1#p2')).toBe(true);
    expect(isSafeLocalReaderPath('/books/work_1')).toBe(true);
    expect(isSafeLocalReaderPath('/selections/sel_123')).toBe(true);
    expect(isSafeLocalReaderPath('/cite/pass_1')).toBe(true);
    expect(isSafeLocalReaderPath('/cite/unit/unit_1')).toBe(true);
    expect(isSafeLocalReaderPath('/cite/selection/sel_123')).toBe(true);
    expect(isSafeLocalReaderPath('/cite/../admin')).toBe(false);
    expect(isSafeLocalReaderPath('/read/book%20title%3A1?q=a%2Fb')).toBe(true);
    expect(isSafeLocalReaderPath('/units/unit%C3%A9#p2')).toBe(true);
    expect(isSafeLocalReaderPath('/read/%2e%2e/admin')).toBe(false);
    expect(isSafeLocalReaderPath('/read/foo%2fbar')).toBe(false);
    expect(isSafeLocalReaderPath('/read/foo%5cbar')).toBe(false);
    expect(isSafeLocalReaderPath('javascript:alert(1)')).toBe(false);
    expect(isSafeLocalReaderPath('//evil.example/read/pass_1')).toBe(false);
    expect(isSafeLocalReaderPath('/read/../admin')).toBe(false);
  });

  it('saves and consumes position via explicit state or POP navigation, never fresh PUSH', () => {
    const snap = saveChatReturnPosition({
      chatPath: '/projects/proj_1/chat/chat_abc',
      chatTitle: 'Seminar Notes',
      scrollY: 420,
      focusId: 'chat-ptr-t1-pp_111111111111111111111111',
      turnId: 't1',
      branchSelections: { 'user:root': 'turn_2' },
    });
    expect(snap).not.toBeNull();
    expect(window.sessionStorage.getItem(CHAT_RETURN_STORAGE_KEY)).toContain('Seminar Notes');

    // Fresh PUSH navigation without explicit restoreChatPosition ignores stored scroll.
    expect(consumeChatPositionForPath('/projects/proj_1/chat/chat_abc', null, 'PUSH')).toBeNull();

    // Browser Back (POP) consumes stored position once.
    const fromPop = consumeChatPositionForPath('/projects/proj_1/chat/chat_abc', null, 'POP');
    expect(fromPop?.scrollY).toBe(420);
    expect(fromPop?.focusId).toBe('chat-ptr-t1-pp_111111111111111111111111');
    expect(fromPop?.branchSelections).toEqual({ 'user:root': 'turn_2' });
    expect(consumeChatPositionForPath('/projects/proj_1/chat/chat_abc', null, 'POP')).toBeNull();

    // Explicit Return-to-chat location state restores even on PUSH.
    const explicit = consumeChatPositionForPath(
      '/projects/proj_1/chat/chat_abc',
      { restoreChatPosition: snap },
      'PUSH',
    );
    expect(explicit?.scrollY).toBe(420);
    clearSavedChatPosition('/projects/proj_1/chat/chat_abc');
  });
});

describe('ChatResearchView components and inline pointer helpers', () => {
  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it('converts inline pointer handles into clickable links and readable speech text', async () => {
    const user = userEvent.setup();
    const beforeOpen = vi.fn();
    const reply =
      'Compare [pp_111111111111111111111111] with [pp_222222222222222222222222] and [pp_333333333333333333333333].';

    const spoken = readableReplyTextForSpeech(reply, [PTR_LOCAL, PTR_BOOKSHARE, PTR_UNSAFE]);
    expect(spoken).toBe(
      'Compare Harbor Ethics, p. 14 with Civic Psalms Commentary, sec. "Psalm 23" and Unsafe Links Source.',
    );

    render(
      <MemoryRouter initialEntries={['/chat/chat_1']}>
        <Routes>
          <Route
            path="/chat/:chatId"
            element={
              <div>
                {renderChatReplyParagraphs(reply, [PTR_LOCAL, PTR_BOOKSHARE, PTR_UNSAFE], {
                  turnId: 'turn_1',
                  buildReturnState: (focusId) => ({
                    chatPath: '/chat/chat_1',
                    chatTitle: 'Research chat',
                    scrollY: 150,
                    focusId,
                    turnId: 'turn_1',
                    savedAt: 1,
                  }),
                  onBeforeOpenPassage: beforeOpen,
                })}
              </div>
            }
          />
          <Route path="/read/:passageId" element={<ReturnToChatBanner />} />
        </Routes>
      </MemoryRouter>,
    );

    const localLink = screen.getByRole('link', {
      name: /Open passage: Harbor Ethics, p\. 14 \(Local only — Passage pointer\)/i,
    });
    expect(localLink).toHaveAttribute('href', '/read/pass_local_1');

    const bsLink = screen.getByRole('link', {
      name: /Open in Bookshare Reader — Civic Psalms Commentary, sec\. "Psalm 23"/i,
    });
    expect(bsLink).toHaveAttribute(
      'href',
      'https://read.bookshare.org/?bookshareId=9876543&href=psalm23.xhtml',
    );

    // Unsafe URLs are rendered as inert text, never links.
    expect(screen.getByText('Unsafe Links Source').closest('a')).toBeNull();

    // Clicking the local passage link records focus id and opens reader with ReturnToChatBanner.
    await user.click(localLink);
    expect(beforeOpen).toHaveBeenCalledTimes(1);
    const returnLink = await screen.findByRole('link', { name: /Return to chat: Research chat/i });
    expect(returnLink).toHaveAttribute('href', '/chat/chat_1');
  });

  it('renders tool activity with exact/semantic, policy refusal, and work record badges', () => {
    const toolCalls: ChatToolCallRecord[] = [
      {
        step_number: 1,
        call_id: 'call_1',
        tool_name: 'search_library',
        status: 'completed',
        status_line: 'Step 1 of 8: Searching your library (exact) for “watchkeeping”',
        summary: 'Exact search for “watchkeeping”: 2 direct matches.',
        mode: 'exact',
        semantic_active: false,
        direct_count: 2,
        connections_count: 0,
        explicit_matches: null,
        inferred_matches: null,
        pointer_count: 1,
        rule: null,
        policy_source: null,
        work_record_entry_id: 'wre_11',
        work_record_seq: 11,
      },
      {
        step_number: 2,
        call_id: 'call_2',
        tool_name: 'search_library',
        status: 'refused',
        status_line: 'Step 2 of 8: Searching your library (semantic) for “ethics”',
        summary: 'Refused by project policy (forbid_semantic_search).',
        mode: 'semantic',
        semantic_active: false,
        direct_count: null,
        connections_count: null,
        explicit_matches: null,
        inferred_matches: null,
        pointer_count: 0,
        rule: 'forbid_semantic_search',
        policy_source: 'project',
        work_record_entry_id: 'wre_12',
        work_record_seq: 12,
      },
      {
        step_number: 3,
        call_id: 'call_3',
        tool_name: 'search_library',
        status: 'completed',
        status_line: 'Step 3 of 8: Searching your library (semantic) for “harbor”',
        summary: 'Semantic search returned 1 possible connection.',
        mode: 'semantic',
        semantic_active: true,
        direct_count: 0,
        connections_count: 1,
        explicit_matches: null,
        inferred_matches: null,
        pointer_count: 1,
        rule: null,
        policy_source: null,
        work_record_entry_id: 'wre_13',
        work_record_seq: 13,
      },
    ];

    render(<ChatTurnToolActivity toolCalls={toolCalls} />);
    expect(screen.getByText('Library research steps (3, 1 refused by policy)')).toBeInTheDocument();
    expect(screen.getByText('Exact search')).toBeInTheDocument();
    expect(screen.getByText('Policy refusal: forbid_semantic_search')).toBeInTheDocument();
    expect(screen.getByText('Semantic search')).toBeInTheDocument();
    expect(screen.getByText('Work record #11')).toBeInTheDocument();
    expect(screen.getByText('Work record #12')).toBeInTheDocument();
  });

  it('renders glossary distinctions, Local only pointer badges, and safe fallback for unavailable links', () => {
    render(
      <MemoryRouter>
        <ChatTurnSources
          turnId="turn_sources"
          pointers={[PTR_LOCAL, PTR_BOOKSHARE, PTR_UNSAFE]}
          buildReturnState={() => null}
          onBeforeOpenPassage={() => {}}
        />
      </MemoryRouter>,
    );

    expect(screen.getByText('Direct match')).toBeInTheDocument();
    expect(screen.getByText('Possible connection')).toBeInTheDocument();
    expect(screen.getByText('Explicit Scripture reference')).toBeInTheDocument();
    expect(screen.getByText('Inferred Scripture reference (from context)')).toBeInTheDocument();
    expect(screen.getAllByText('Local only — Passage pointer')).toHaveLength(2);
    expect(
      screen.getByRole('link', { name: /Open passage: Harbor Ethics, p\. 14/i }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole('link', { name: /Open in Bookshare Reader — Civic Psalms Commentary/i }),
    ).toBeInTheDocument();
    expect(screen.getByText('Not currently available locally')).toBeInTheDocument();
  });

  it('renders a single inferred badge without a duplicate direct badge for Scripture lookup pointers', () => {
    const inferredScripturePtr: ChatPassagePointer = {
      handle: 'pp_444444444444444444444444',
      target_kind: 'passage',
      work_id: 'work_script_1',
      passage_id: 'pass_script_1',
      unit_id: null,
      title: 'Romans Commentary',
      authors: ['Clara Reed'],
      heading: 'Chapter 8',
      locator: { kind: 'section', display: 'sec. "Chapter 8"', value: 'Chapter 8' },
      ai_permission: 'external_ai_allowed',
      pointer_only: false,
      match_kind: 'scripture_inferred',
      match_label: 'Inferred Scripture reference (from context)',
      scripture_provenance: 'inferred',
      scripture_label: 'Inferred Scripture reference (from context)',
      tool_name: 'lookup_scripture_passage',
      referenced_in_reply: true,
      available_locally: true,
      read_url: '/read/pass_script_1',
      bookshare_reader_url: null,
      bookshare_id: null,
    };

    const { container } = render(
      <MemoryRouter>
        <ChatTurnSources
          turnId="turn_scripture"
          pointers={[inferredScripturePtr]}
          buildReturnState={() => null}
          onBeforeOpenPassage={() => {}}
        />
      </MemoryRouter>,
    );

    const inferredBadges = screen.getAllByText('Inferred Scripture reference (from context)');
    expect(inferredBadges).toHaveLength(1);
    expect(inferredBadges[0].className).toContain('chat-research-badge--inferred');
    expect(container.querySelector('.chat-research-badge--direct')).toBeNull();
  });

  it('renders ChatStepCapPrompt actions and hides Continue at the hard step limit', async () => {
    const user = userEvent.setup();
    const onAction = vi.fn();
    const headingRef = createRef<HTMLHeadingElement>();
    const pending: ChatPendingContinuation = {
      id: 'cont_1',
      chat_id: 'chat_1',
      home_kind: 'private',
      project_id: null,
      request_id: 'req_1',
      user_turn_id: 'turn_1',
      provider: 'openai',
      requested_model: 'gpt-6.2-sol',
      reported_model: 'gpt-6.2-sol',
      level: 'everyday',
      level_label: 'Everyday',
      steps_taken: 8,
      created_at: '2026-12-07T15:00:00+00:00',
      updated_at: '2026-12-07T15:01:00+00:00',
      decision: {
        allowed: false,
        ask_to_continue: true,
        can_continue: true,
        hard_limit_reached: false,
        next_step_number: 9,
        steps_taken: 8,
        step_limit: 8,
        active_ceiling: 8,
        continuations_granted: 0,
        max_total_steps: 24,
        remaining_in_window: 0,
        remaining_total: 16,
        prompt_message: 'Reached 8 tool steps. Choose whether to continue.',
      },
      tool_calls: [],
      passage_pointers: [PTR_LOCAL],
    };

    const { rerender } = render(
      <MemoryRouter>
        <ChatStepCapPrompt
          pending={pending}
          busy={false}
          headingRef={headingRef}
          onAction={onAction}
          buildReturnState={() => null}
          onBeforeOpenPassage={() => {}}
        />
      </MemoryRouter>,
    );

    await user.click(screen.getByRole('button', { name: 'Continue (up to 8 more steps)' }));
    await user.click(screen.getByRole('button', { name: 'Answer with what you have' }));
    await user.click(screen.getByRole('button', { name: 'Stop here' }));
    expect(onAction.mock.calls).toEqual([['continue'], ['finish_now'], ['stop']]);

    rerender(
      <MemoryRouter>
        <ChatStepCapPrompt
          pending={{
            ...pending,
            steps_taken: 24,
            decision: {
              ...pending.decision,
              steps_taken: 24,
              active_ceiling: 24,
              can_continue: false,
              hard_limit_reached: true,
              remaining_total: 0,
            },
          }}
          busy={false}
          headingRef={headingRef}
          onAction={onAction}
          buildReturnState={() => null}
          onBeforeOpenPassage={() => {}}
        />
      </MemoryRouter>,
    );
    expect(screen.queryByRole('button', { name: /Continue \(up to/i })).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Answer with what you have' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Stop here' })).toBeInTheDocument();
  });

  it('renders suggested selection confirmation card with local preview, focus transfer, and provenance', async () => {
    const user = userEvent.setup();
    const onConfirm = vi.fn();
    const onDismiss = vi.fn();
    const pendingSugg: ChatSelectionSuggestion = {
      id: 'sugs_11111111111111111111',
      chat_id: 'chat_1',
      turn_id: 'turn_1',
      home_kind: 'project',
      project_id: 'proj_1',
      status: 'pending',
      work_id: 'work_local_1',
      work_title: 'Harbor Ethics',
      unit_id: 'unit_local_1',
      unit_title: 'Chapter 1: Watchkeeping',
      passage_id: 'pass_local_1',
      pointer_handle: 'pp_111111111111111111111111',
      ai_permission: 'local_only',
      pointer_only: true,
      reason: 'Key passage on watchkeeping.',
      available_locally: true,
      unavailable_reason: null,
      preview_text: 'Local preview text shown only on this computer.',
      char_count: 46,
      block_count: 1,
      locator: { kind: 'page', value: '14', display: 'p. 14' },
      attribution: 'Mira Vance',
      warnings: ['Check printed page against copy.'],
      read_url: '/read/pass_local_1',
      bookshare_reader_url: null,
      bookshare_id: null,
      selection_id: null,
      receipt_id: null,
      selection_url: null,
      citation_url: null,
      provenance: null,
      dismiss_reason: null,
      suggestion_work_record_entry_id: 'wre_1',
      suggestion_work_record_seq: 4,
      decision_work_record_entry_id: null,
      decision_work_record_seq: null,
      work_record_entry_id: 'wre_1',
      work_record_seq: 4,
      created_at: '2026-12-07T12:00:00Z',
      decided_at: null,
    };

    const { rerender } = render(
      <MemoryRouter>
        <ChatSuggestedSelections
          turnId="turn_1"
          suggestions={[pendingSugg]}
          onConfirm={onConfirm}
          onDismiss={onDismiss}
          buildReturnState={() => null}
          onBeforeOpenPassage={() => {}}
        />
      </MemoryRouter>,
    );

    expect(
      screen.getByText(/Local only — previewed on this computer only \(never sent to AI\)/i),
    ).toBeInTheDocument();
    expect(screen.getByText('Local preview text shown only on this computer.')).toBeInTheDocument();
    expect(screen.getByText('Check printed page against copy.')).toBeInTheDocument();

    const confirmBtn = screen.getByRole('button', {
      name: /Confirm selection: Harbor Ethics, p\. 14/i,
    });
    await user.click(confirmBtn);
    expect(onConfirm).toHaveBeenCalledWith(pendingSugg);

    // Transition to confirmed transfers focus to card heading and displays provenance & Zotero export.
    const confirmedSugg: ChatSelectionSuggestion = {
      ...pendingSugg,
      status: 'confirmed',
      selection_id: 'sel_abc123',
      selection_url: '/selections/sel_abc123',
      citation_url: '/cite/selection/sel_abc123',
      provenance: 'suggested by the assistant, accepted by the author',
    };
    rerender(
      <MemoryRouter>
        <ChatSuggestedSelections
          turnId="turn_1"
          suggestions={[confirmedSugg]}
          onConfirm={onConfirm}
          onDismiss={onDismiss}
          buildReturnState={() => null}
          onBeforeOpenPassage={() => {}}
        />
      </MemoryRouter>,
    );

    const cardHeading = screen.getByRole('heading', {
      name: /Suggested selection: Harbor Ethics, p\. 14/i,
    });
    expect(document.activeElement).toBe(cardHeading);
    expect(
      screen.getByText('suggested by the assistant, accepted by the author'),
    ).toBeInTheDocument();
    expect(
      screen.getByRole('link', { name: /Open saved selection: Harbor Ethics, p\. 14/i }),
    ).toHaveAttribute('href', '/selections/sel_abc123');
    expect(
      screen.getByRole('button', { name: /Send to Zotero: Harbor Ethics, p\. 14/i }),
    ).toBeInTheDocument();
  });

  it('renders Chicago 18 citation drafts with warnings, zero Bookshare links, and Send to Zotero fallback', async () => {
    const user = userEvent.setup();
    const announceStatus = vi.fn();
    const sendSpy = vi.spyOn(apiModule, 'apiSendToZotero').mockResolvedValueOnce({
      sent: false,
      zotero_running: false,
      status: 'not_running',
      endpoint: 'http://127.0.0.1:23119',
      message: 'Zotero desktop was not detected. Download CSL-JSON instead.',
      items_sent: 0,
      target_id: 'pass_local_1',
      target_scope: 'passage',
      verification_state: 'needs_review',
      ready: false,
      needs_review: true,
      missing_fields: ['publisher'],
      review_fields: ['year'],
      warnings: ['Verify year against copyright page.'],
      unverified_fields: [],
      filename: 'harbor-ethics.csl.json',
      csl_item_count: 1,
      session_id: null,
    });

    const draft: ChatCitationDraft = {
      citation_id: 'citation_1',
      style: 'chicago-18-notes-bibliography',
      style_name: 'Chicago 18th edition (Notes and Bibliography)',
      target_scope: 'passage',
      target_id: 'pass_local_1',
      segment_id: 'seg_2',
      work_id: 'work_local_1',
      work_title: 'Harbor Ethics',
      pointer_handle: 'pp_111111111111111111111111',
      pointer_only: true,
      full_note: 'Mira Vance, Harbor Ethics, p. 14.',
      short_note: 'Vance, Harbor Ethics, 14.',
      bibliography: 'Vance, Mira. Harbor Ethics.',
      ready: false,
      needs_review: true,
      missing_fields: ['publisher'],
      review_fields: ['year'],
      warnings: ['Verify year against copyright page.'],
      locator: { kind: 'page', value: '14', display: 'p. 14' },
      supplied_locator: null,
      local_citation_url: '/cite/pass_local_1',
      total_component_count: 0,
      components_truncated: false,
      components: [],
    };

    const { container } = render(
      <MemoryRouter>
        <ChatCitationDrafts
          turnId="turn_cite_1"
          drafts={[draft]}
          buildReturnState={() => null}
          onBeforeOpenPassage={() => {}}
          announceStatus={announceStatus}
        />
      </MemoryRouter>,
    );

    expect(screen.getByText('Needs verification')).toBeInTheDocument();
    expect(screen.getByText('Mira Vance, Harbor Ethics, p. 14.')).toBeInTheDocument();
    expect(screen.getByText('Verify year against copyright page.')).toBeInTheDocument();
    expect(container.innerHTML.toLowerCase()).not.toContain('bookshare.org');

    await user.click(
      screen.getByRole('button', { name: /Send to Zotero: Harbor Ethics, p\. 14/i }),
    );
    expect(sendSpy).toHaveBeenCalledWith(
      'pass_local_1',
      { scope: 'passage', segment: 'seg_2' },
      expect.any(AbortSignal),
    );
    expect(
      await screen.findByText('Zotero desktop was not detected. Download CSL-JSON instead.'),
    ).toBeInTheDocument();
    expect(
      screen.getByRole('button', { name: /Download CSL-JSON: Harbor Ethics, p\. 14/i }),
    ).toBeInTheDocument();
    expect(announceStatus).toHaveBeenCalledWith(
      'Zotero desktop was not detected. Download CSL-JSON instead.',
    );
  });

  it('uses decision_work_record_seq on dismissed suggestions so paused work records never misreport earlier suggestion entries', () => {
    const baseSugg: ChatSelectionSuggestion = {
      id: 'sugs_dismiss_wr_1',
      chat_id: 'chat_1',
      turn_id: 'turn_1',
      home_kind: 'project',
      project_id: 'proj_1',
      status: 'dismissed',
      work_id: 'work_local_1',
      work_title: 'Harbor Ethics',
      unit_id: 'unit_local_1',
      unit_title: 'Chapter 1: Watchkeeping',
      passage_id: 'pass_local_1',
      pointer_handle: 'pp_111111111111111111111111',
      ai_permission: 'local_only',
      pointer_only: true,
      reason: 'Key passage on watchkeeping.',
      available_locally: true,
      unavailable_reason: null,
      preview_text: 'Local preview text.',
      char_count: 19,
      block_count: 1,
      locator: { kind: 'page', value: '14', display: 'p. 14' },
      attribution: 'Mira Vance',
      warnings: [],
      read_url: '/read/pass_local_1',
      bookshare_reader_url: null,
      bookshare_id: null,
      selection_id: null,
      receipt_id: null,
      selection_url: null,
      citation_url: null,
      provenance: null,
      dismiss_reason: null,
      suggestion_work_record_entry_id: 'wre_sugg_4',
      suggestion_work_record_seq: 4,
      decision_work_record_entry_id: null,
      decision_work_record_seq: null,
      work_record_entry_id: null,
      work_record_seq: null,
      created_at: '2026-12-07T12:00:00Z',
      decided_at: '2026-12-07T12:05:00Z',
    };

    const { rerender } = render(
      <MemoryRouter>
        <ChatSuggestedSelections
          turnId="turn_wr_1"
          suggestions={[baseSugg]}
          onConfirm={() => {}}
          onDismiss={() => {}}
          buildReturnState={() => null}
          onBeforeOpenPassage={() => {}}
        />
      </MemoryRouter>,
    );

    expect(
      screen.getByText(/Dismissed by author — no Selection was created\./i),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Recorded in project work record/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/Work record #4/i)).not.toBeInTheDocument();

    rerender(
      <MemoryRouter>
        <ChatSuggestedSelections
          turnId="turn_wr_1"
          suggestions={[
            {
              ...baseSugg,
              decision_work_record_entry_id: 'wre_dec_9',
              decision_work_record_seq: 9,
              work_record_entry_id: 'wre_dec_9',
              work_record_seq: 9,
            },
          ]}
          onConfirm={() => {}}
          onDismiss={() => {}}
          buildReturnState={() => null}
          onBeforeOpenPassage={() => {}}
        />
      </MemoryRouter>,
    );

    expect(screen.getByText(/Recorded in project work record \(#9\)\./i)).toBeInTheDocument();
    expect(screen.getByText('Work record #9')).toBeInTheDocument();
  });

  it('dispatches Zotero pointer exports according to target_kind even when section pointers carry a passage_id', async () => {
    const user = userEvent.setup();
    const sendSpy = vi.spyOn(apiModule, 'apiSendToZotero').mockResolvedValueOnce({
      sent: true,
      zotero_running: true,
      status: 'sent',
      endpoint: 'http://127.0.0.1:23119',
      message: 'Sent to Zotero.',
      items_sent: 1,
      target_id: 'sec_harbor_2',
      target_scope: 'section',
      verification_state: 'ready',
      ready: true,
      needs_review: false,
      missing_fields: [],
      review_fields: [],
      warnings: [],
      unverified_fields: [],
      filename: 'harbor-ethics.csl.json',
      csl_item_count: 1,
      session_id: 'sess_1',
    });

    const sectionPtr: ChatPassagePointer = {
      handle: 'pp_section_000000000000000001',
      target_kind: 'section',
      work_id: 'work_local_1',
      passage_id: 'pass_first_in_section',
      unit_id: 'unit_local_1',
      section_id: 'sec_harbor_2',
      title: 'Harbor Ethics',
      authors: ['Mira Vance'],
      heading: 'Chapter 2: Fog Signals',
      locator: null,
      ai_permission: 'local_only',
      pointer_only: true,
      match_kind: null,
      match_label: null,
      scripture_provenance: null,
      scripture_label: null,
      tool_name: 'get_book_contents',
      referenced_in_reply: true,
      available_locally: true,
      read_url: '/read/pass_first_in_section',
      bookshare_reader_url: null,
      bookshare_id: null,
    };

    render(
      <MemoryRouter>
        <ChatTurnSources
          turnId="turn_sec_zotero"
          pointers={[sectionPtr]}
          buildReturnState={() => null}
          onBeforeOpenPassage={() => {}}
        />
      </MemoryRouter>,
    );

    await user.click(screen.getByRole('button', { name: /Send to Zotero: Harbor Ethics/i }));
    expect(sendSpy).toHaveBeenCalledWith(
      'sec_harbor_2',
      { scope: 'section' },
      expect.any(AbortSignal),
    );
  });

  it('forwards supplied_locator to Zotero as unverified and renders full component citation details with truncation notice', async () => {
    const user = userEvent.setup();
    const sendSpy = vi.spyOn(apiModule, 'apiSendToZotero').mockResolvedValueOnce({
      sent: true,
      zotero_running: true,
      status: 'sent',
      endpoint: 'http://127.0.0.1:23119',
      message: 'Sent to Zotero.',
      items_sent: 1,
      target_id: 'pass_local_1',
      target_scope: 'passage',
      verification_state: 'needs_review',
      ready: false,
      needs_review: true,
      missing_fields: [],
      review_fields: ['locator'],
      warnings: [],
      unverified_fields: [],
      filename: 'harbor-ethics.csl.json',
      csl_item_count: 1,
      session_id: 'sess_2',
    });

    const mixedDraft: ChatCitationDraft = {
      citation_id: 'citation_mixed_1',
      style: 'chicago-18-notes-bibliography',
      style_name: 'Chicago 18th edition (Notes and Bibliography)',
      target_scope: 'passage',
      target_id: 'pass_local_1',
      segment_id: 'seg_2',
      work_id: 'work_local_1',
      work_title: 'Harbor Ethics',
      pointer_handle: 'pp_111111111111111111111111',
      pointer_only: false,
      full_note: 'Combined full note.',
      short_note: 'Combined short note.',
      bibliography: 'Combined bibliography.',
      ready: false,
      needs_review: true,
      missing_fields: [],
      review_fields: [],
      warnings: ['Multiple source components require individual verification.'],
      locator: { kind: 'chapter_or_section', value: 'ch. 2', display: 'ch. 2' },
      supplied_locator: 'ch. 2',
      local_citation_url: '/cite/pass_local_1',
      total_component_count: 15,
      components_truncated: true,
      components: [
        {
          citation_id: 'comp_1',
          segment_id: 'seg_a',
          full_note: 'Component One Full Note.',
          short_note: 'Component One Short.',
          bibliography: 'Component One Bib.',
          ready: false,
          needs_review: true,
          missing_fields: ['publisher'],
          review_fields: ['editor'],
          warnings: ['Verify Component One editor.'],
        },
        {
          citation_id: 'comp_2',
          segment_id: 'seg_b',
          full_note: 'Component Two Full Note.',
          short_note: 'Component Two Short.',
          bibliography: 'Component Two Bib.',
          ready: true,
          needs_review: false,
          missing_fields: [],
          review_fields: [],
          warnings: [],
        },
      ],
    };

    render(
      <MemoryRouter>
        <ChatCitationDrafts
          turnId="turn_mixed_1"
          drafts={[mixedDraft]}
          buildReturnState={() => null}
          onBeforeOpenPassage={() => {}}
        />
      </MemoryRouter>,
    );

    // Truncation count & notice + full component details rendered!
    expect(screen.getByText('Component citations (2 of 15 shown)')).toBeInTheDocument();
    expect(
      screen.getByText(/Showing the first 2 of 15 component citations\./i),
    ).toBeInTheDocument();
    expect(screen.getByText('Component One Short.')).toBeInTheDocument();
    expect(screen.getByText('Component One Bib.')).toBeInTheDocument();
    expect(screen.getByText('Missing fields to verify:').parentElement).toHaveTextContent(
      'Missing fields to verify: publisher',
    );
    expect(screen.getByText('Candidate fields to double-check:').parentElement).toHaveTextContent(
      'Candidate fields to double-check: editor',
    );
    expect(screen.getByText('Verify Component One editor.')).toBeInTheDocument();

    // Send to Zotero forwards supplied_locator as unverified locator_type/locator_value!
    await user.click(
      screen.getByRole('button', { name: /Send to Zotero: Harbor Ethics, ch\. 2/i }),
    );
    expect(sendSpy).toHaveBeenCalledWith(
      'pass_local_1',
      {
        scope: 'passage',
        segment: 'seg_2',
        locator_type: 'section',
        locator_value: 'ch. 2',
      },
      expect.any(AbortSignal),
    );
    const sentPayload = sendSpy.mock.calls[0]?.[1] as Record<string, unknown>;
    expect(sentPayload).not.toHaveProperty('locator_verified');
  });
});
