import { describe, expect, it } from 'vitest';
import type { ProjectChatTurn } from './chatApi';
import { branchSlotKey, isSameTurnPath, resolveProjectBranchPath } from './chatBranchPath';

function makeTurn(overrides: Partial<ProjectChatTurn> & { id: string }): ProjectChatTurn {
  return {
    id: overrides.id,
    chat_id: 'chat_11112222333344445555',
    turn_index: overrides.turn_index ?? 1,
    role: overrides.role ?? 'user',
    content: overrides.content ?? 'Sample text',
    provider: 'openai',
    model: 'gpt-6.2-sol',
    requested_model: 'gpt-6.2-sol',
    level: 'everyday',
    level_label: 'Everyday',
    instruction_version: 'reading-room-project-v1',
    status: overrides.status ?? 'completed',
    reply_received: overrides.reply_received ?? true,
    status_reason: overrides.status_reason ?? null,
    finish_reason: 'stop',
    request_id: 'chat_req_1',
    parent_turn_id: overrides.parent_turn_id ?? null,
    replaces_turn_id: overrides.replaces_turn_id ?? null,
    regenerates_turn_id: overrides.regenerates_turn_id ?? null,
    work_record_entry_id: 'wre_11112222333344445555',
    work_record_seq: overrides.work_record_seq ?? 1,
    work_record_recorded: true,
    linked_after_the_fact: overrides.linked_after_the_fact ?? false,
    linked_at: overrides.linked_at ?? null,
    link_entry_id: overrides.link_entry_id ?? null,
    usage: null,
    cost_usd: null,
    cost_basis: null,
    outgoing_check: null,
    has_restored_withheld: false,
    policy_declines: overrides.policy_declines ?? [],
    created_at: '2026-12-07T09:00:00Z',
    branch_index: overrides.branch_index ?? 1,
    branch_count: overrides.branch_count ?? 1,
    sibling_turn_ids: overrides.sibling_turn_ids ?? [overrides.id],
    on_latest_path: overrides.on_latest_path ?? true,
    has_assistant_reply: overrides.has_assistant_reply ?? true,
  };
}

describe('resolveProjectBranchPath', () => {
  const tA1 = makeTurn({ id: 'turn_a1', turn_index: 1, role: 'user', content: 'Prompt A' });
  const tA2 = makeTurn({
    id: 'turn_a2',
    turn_index: 2,
    role: 'assistant',
    parent_turn_id: 'turn_a1',
    content: 'Reply A1',
  });
  const tA3 = makeTurn({
    id: 'turn_a3',
    turn_index: 3,
    role: 'assistant',
    parent_turn_id: 'turn_a1',
    regenerates_turn_id: 'turn_a2',
    content: 'Reply A2',
  });
  const tB1 = makeTurn({
    id: 'turn_b1',
    turn_index: 4,
    role: 'user',
    replaces_turn_id: 'turn_a1',
    content: 'Prompt B',
  });
  const tB2 = makeTurn({
    id: 'turn_b2',
    turn_index: 5,
    role: 'assistant',
    parent_turn_id: 'turn_b1',
    content: 'Reply B1',
  });
  const allTurns = [tA1, tA2, tA3, tB1, tB2];

  it('follows the latest path by default when no branch selections exist', () => {
    const path = resolveProjectBranchPath(allTurns, {});
    expect(path.map((t) => t.id)).toEqual(['turn_b1', 'turn_b2']);
    expect(isSameTurnPath(path, ['turn_b1', 'turn_b2'])).toBe(true);
  });

  it('switches cleanly to an earlier root prompt branch and follows its latest reply', () => {
    const selections = { [branchSlotKey('user', null)]: 'turn_a1' };
    const path = resolveProjectBranchPath(allTurns, selections);
    expect(path.map((t) => t.id)).toEqual(['turn_a1', 'turn_a3']);
    expect(isSameTurnPath(path, ['turn_b1', 'turn_b2'])).toBe(false);
  });

  it('allows selecting both an earlier prompt branch and an earlier regenerated reply', () => {
    const selections = {
      [branchSlotKey('user', null)]: 'turn_a1',
      [branchSlotKey('assistant', 'turn_a1')]: 'turn_a2',
    };
    const path = resolveProjectBranchPath(allTurns, selections);
    expect(path.map((t) => t.id)).toEqual(['turn_a1', 'turn_a2']);
  });

  it('returns an empty list for empty chats and ignores stale unknown branch IDs', () => {
    expect(resolveProjectBranchPath([], {})).toEqual([]);
    const path = resolveProjectBranchPath(allTurns, {
      [branchSlotKey('user', null)]: 'turn_missing',
    });
    expect(path.map((t) => t.id)).toEqual(['turn_b1', 'turn_b2']);
  });

  it('defaults to backend latest_path_turn_ids even when an earlier root branch received the newest reply', () => {
    const tA4 = makeTurn({
      id: 'turn_a4',
      turn_index: 6,
      role: 'assistant',
      parent_turn_id: 'turn_a1',
      regenerates_turn_id: 'turn_a3',
      content: 'Regenerated Reply A3 after branch B existed',
    });
    const turnsWithOlderRootLatest = [...allTurns, tA4];
    const path = resolveProjectBranchPath(turnsWithOlderRootLatest, {}, ['turn_a1', 'turn_a4']);
    expect(path.map((t) => t.id)).toEqual(['turn_a1', 'turn_a4']);
    expect(isSameTurnPath(path, ['turn_a1', 'turn_a4'])).toBe(true);

    // Explicit navigation to branch B still overrides latest_path_turn_ids cleanly.
    const branchBPath = resolveProjectBranchPath(
      turnsWithOlderRootLatest,
      { [branchSlotKey('user', null)]: 'turn_b1' },
      ['turn_a1', 'turn_a4'],
    );
    expect(branchBPath.map((t) => t.id)).toEqual(['turn_b1', 'turn_b2']);
  });
});
