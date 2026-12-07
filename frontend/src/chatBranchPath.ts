import type { ProjectChatTurn } from './chatApi';

export function branchSlotKey(role: 'user' | 'assistant', parentTurnId: string | null): string {
  return `${role}:${parentTurnId ?? ''}`;
}

/**
 * Resolve the displayed conversation path through a branched project chat.
 *
 * Mirrors ``resolve_turn_path_for_selection`` in ``work_record/assistant_chats.py``:
 * - Starts from root turns (no parent, or missing parent due to partial data).
 * - At each branch point, uses ``selectedBySlot[slotKey]`` when it names a valid child;
 *   otherwise follows the latest child (matching default latest-path behavior).
 * - Guards against cycles.
 */
export function resolveProjectBranchPath(
  allTurns: readonly ProjectChatTurn[],
  selectedBySlot: Readonly<Record<string, string>>,
  latestPathTurnIds?: readonly string[],
): ProjectChatTurn[] {
  if (allTurns.length === 0) return [];

  const byId = new Map<string, ProjectChatTurn>();
  const childrenByParent = new Map<string, ProjectChatTurn[]>();
  const roots: ProjectChatTurn[] = [];
  const latestSet = new Set<string>(latestPathTurnIds ?? []);

  for (const turn of allTurns) {
    byId.set(turn.id, turn);
  }
  for (const turn of allTurns) {
    const parentId = turn.parent_turn_id;
    if (parentId && byId.has(parentId)) {
      const list = childrenByParent.get(parentId) ?? [];
      list.push(turn);
      childrenByParent.set(parentId, list);
    } else {
      roots.push(turn);
    }
  }

  if (roots.length === 0) return [];

  const pickFromCandidates = (
    candidates: readonly ProjectChatTurn[],
    parentTurnId: string | null,
  ): ProjectChatTurn => {
    const last = candidates[candidates.length - 1];
    const slot = branchSlotKey(last.role, parentTurnId);
    const preferredId = selectedBySlot[slot];
    if (preferredId) {
      const match = candidates.find((item) => item.id === preferredId);
      if (match) return match;
    }
    if (latestSet.size > 0) {
      const latestMatch = candidates.find((item) => latestSet.has(item.id));
      if (latestMatch) return latestMatch;
    }
    return last;
  };

  const path: ProjectChatTurn[] = [];
  const visited = new Set<string>();
  let current: ProjectChatTurn | undefined = pickFromCandidates(roots, null);

  while (current && !visited.has(current.id)) {
    visited.add(current.id);
    path.push(current);
    const children = childrenByParent.get(current.id);
    if (!children || children.length === 0) break;
    current = pickFromCandidates(children, current.id);
  }

  return path;
}

export function isSameTurnPath(
  displayedTurns: readonly ProjectChatTurn[],
  latestPathIds: readonly string[],
): boolean {
  if (displayedTurns.length !== latestPathIds.length) return false;
  for (let i = 0; i < displayedTurns.length; i += 1) {
    if (displayedTurns[i].id !== latestPathIds[i]) return false;
  }
  return true;
}
