"""Pure-stdlib derivation and branch verification for native assistant chats in work records.

This module intentionally uses Python stdlib only with zero imports from
``book_library`` internals so offline bundle verifiers and external tooling
can derive latest paths, complete branch trees, and branch-reference checks
from chained ``assistant_chat_user_turn`` and ``assistant_chat_assistant_turn``
entries alone.
"""
from __future__ import annotations

from typing import Any, Mapping, Sequence

from .models import (
    ASSISTANT_CHAT_ENTRY_TYPES,
    WorkRecordEntry,
)


def _level_label(level: str) -> str:
    if level == 'everyday':
        return 'Everyday'
    if level == 'careful':
        return 'Careful'
    if level == 'custom':
        return 'Custom model'
    return level.title() if level else 'Unknown'


def resolve_latest_turn_path(turns: Sequence[Mapping[str, Any]]) -> list[str]:
    """Return ordered ``turn_id``s along the default latest path through a chat's branch tree.

    Follows parent links backward from the most recently appended turn to its
    root (guarding against cycles), falling back to chronological order for
    linear/legacy turns without explicit parent references.
    """
    if not turns:
        return []
    by_id: dict[str, Mapping[str, Any]] = {}
    for item in turns:
        tid = str(item.get('turn_id') or item.get('id') or '')
        if tid:
            by_id[tid] = item

    tip = turns[-1]
    tip_id = str(tip.get('turn_id') or tip.get('id') or '')
    if not tip_id:
        return []

    has_any_branch_links = any(
        item.get('parent_turn_id') is not None
        or item.get('replaces_turn_id') is not None
        or item.get('regenerates_turn_id') is not None
        for item in turns
    )
    if not has_any_branch_links:
        # Legacy linear private chats created before explicit parent_turn_id existed.
        return [
            str(item.get('turn_id') or item.get('id') or '')
            for item in turns
            if str(item.get('turn_id') or item.get('id') or '')
        ]

    path: list[str] = []
    seen: set[str] = set()
    cursor_id: str | None = tip_id
    while cursor_id is not None and cursor_id not in seen:
        node = by_id.get(cursor_id)
        if node is None:
            break
        seen.add(cursor_id)
        path.append(cursor_id)
        raw_parent = node.get('parent_turn_id')
        cursor_id = str(raw_parent) if isinstance(raw_parent, str) and raw_parent else None
    path.reverse()
    return path


def resolve_turn_path_for_selection(
    turns: Sequence[Mapping[str, Any]],
    selected_turn_id: str | None = None,
) -> list[str]:
    """Resolve the active path passing through ``selected_turn_id`` (or latest path if None).

    When an earlier branch turn is selected, walks up to root and then descends
    along that turn's latest descendant branch so the user can inspect any
    historical branch without mutating history.
    """
    if not turns:
        return []
    if not selected_turn_id:
        return resolve_latest_turn_path(turns)

    by_id: dict[str, Mapping[str, Any]] = {}
    children_by_parent: dict[str, list[str]] = {}
    for item in turns:
        tid = str(item.get('turn_id') or item.get('id') or '')
        if not tid:
            continue
        by_id[tid] = item
        parent = item.get('parent_turn_id')
        if isinstance(parent, str) and parent:
            children_by_parent.setdefault(parent, []).append(tid)

    if selected_turn_id not in by_id:
        return resolve_latest_turn_path(turns)

    # Walk ancestors up to root.
    ancestors: list[str] = []
    seen: set[str] = set()
    cur: str | None = selected_turn_id
    while cur is not None and cur not in seen:
        node = by_id.get(cur)
        if node is None:
            break
        seen.add(cur)
        ancestors.append(cur)
        raw_p = node.get('parent_turn_id')
        cur = str(raw_p) if isinstance(raw_p, str) and raw_p else None
    ancestors.reverse()

    # Descend to the latest leaf under selected_turn_id.
    descendants: list[str] = []
    cur_down = selected_turn_id
    while True:
        kids = children_by_parent.get(cur_down, [])
        if not kids:
            break
        nxt = kids[-1]
        if nxt in seen:
            break
        seen.add(nxt)
        descendants.append(nxt)
        cur_down = nxt

    return ancestors + descendants


def validate_assistant_chat_chain_references(
    entries: Sequence[WorkRecordEntry],
    *,
    redacted_seqs: Sequence[int] = (),
) -> list[dict[str, Any]]:
    """Verify cross-entry turn ID uniqueness and branch references across unredacted chat entries.

    Returns a list of verification issue dicts (empty when valid).
    Mirrored identically in ``examples/work-record-verifier.html``.
    """
    issues: list[dict[str, Any]] = []
    redacted_seq_list = sorted(int(s) for s in redacted_seqs)
    earliest_redacted = redacted_seq_list[0] if redacted_seq_list else None

    # Pre-index all unredacted turn IDs to catch forward references even when earlier gaps exist.
    all_unredacted_turns: dict[str, tuple[str, int, str, str | None]] = {}
    for entry in entries:
        if entry.entry_type not in ASSISTANT_CHAT_ENTRY_TYPES:
            continue
        det = entry.details
        cid = str(det.get('chat_id') or '')
        tid = str(det.get('turn_id') or '')
        role = str(det.get('role') or '')
        raw_parent = det.get('parent_turn_id')
        pid = str(raw_parent) if isinstance(raw_parent, str) and raw_parent else None
        if tid and tid not in all_unredacted_turns:
            all_unredacted_turns[tid] = (cid, entry.seq, role, pid)

    # Track seen turns in chronological chain order.
    seen_turns: dict[str, tuple[str, int, str, str | None]] = {}
    for entry in entries:
        if entry.entry_type not in ASSISTANT_CHAT_ENTRY_TYPES:
            continue
        det = entry.details
        cid = str(det.get('chat_id') or '')
        tid = str(det.get('turn_id') or '')
        role = str(det.get('role') or '')
        raw_parent = det.get('parent_turn_id')
        pid = str(raw_parent) if isinstance(raw_parent, str) and raw_parent else None
        raw_replaces = det.get('replaces_turn_id')
        replaces_id = str(raw_replaces) if isinstance(raw_replaces, str) and raw_replaces else None
        raw_regen = det.get('regenerates_turn_id')
        regen_id = str(raw_regen) if isinstance(raw_regen, str) and raw_regen else None
        has_redacted_before = earliest_redacted is not None and earliest_redacted < entry.seq

        if tid in seen_turns:
            issues.append({
                'code': 'duplicate_chat_turn_id',
                'seq': entry.seq,
                'entry_id': entry.entry_id,
                'message': f'Entry #{entry.seq} repeats duplicate assistant chat turn_id {tid!r}.',
            })
            continue

        def _check_ref(
            ref_id: str,
            *,
            field_name: str,
            expected_role: str,
            require_same_parent: bool = False,
        ) -> None:
            target = seen_turns.get(ref_id)
            if target is None:
                future = all_unredacted_turns.get(ref_id)
                if future is not None:
                    issues.append({
                        'code': 'invalid_chat_turn_reference',
                        'seq': entry.seq,
                        'entry_id': entry.entry_id,
                        'message': (
                            f'Entry #{entry.seq} {field_name} references turn {ref_id!r} '
                            'that appears later in the record.'
                        ),
                    })
                elif not has_redacted_before:
                    issues.append({
                        'code': 'invalid_chat_turn_reference',
                        'seq': entry.seq,
                        'entry_id': entry.entry_id,
                        'message': (
                            f'Entry #{entry.seq} {field_name} references missing turn {ref_id!r}.'
                        ),
                    })
                return
            t_cid, _t_seq, t_role, t_parent = target
            if t_cid != cid:
                issues.append({
                    'code': 'invalid_chat_turn_reference',
                    'seq': entry.seq,
                    'entry_id': entry.entry_id,
                    'message': (
                        f'Entry #{entry.seq} {field_name} references turn {ref_id!r} from another chat.'
                    ),
                })
                return
            if t_role != expected_role:
                issues.append({
                    'code': 'invalid_chat_turn_reference',
                    'seq': entry.seq,
                    'entry_id': entry.entry_id,
                    'message': (
                        f'Entry #{entry.seq} {field_name} must reference a {expected_role} turn, not {t_role}.'
                    ),
                })
                return
            if require_same_parent and t_parent != pid:
                issues.append({
                    'code': 'invalid_chat_turn_reference',
                    'seq': entry.seq,
                    'entry_id': entry.entry_id,
                    'message': (
                        f'Entry #{entry.seq} {field_name} references turn {ref_id!r} '
                        'with a different parent turn.'
                    ),
                })

        if entry.entry_type == 'assistant_chat_user_turn':
            if pid is not None:
                _check_ref(pid, field_name='parent_turn_id', expected_role='assistant')
            if replaces_id is not None:
                _check_ref(
                    replaces_id,
                    field_name='replaces_turn_id',
                    expected_role='user',
                    require_same_parent=True,
                )
        else:
            if pid is not None:
                _check_ref(pid, field_name='parent_turn_id', expected_role='user')
            if regen_id is not None:
                _check_ref(
                    regen_id,
                    field_name='regenerates_turn_id',
                    expected_role='assistant',
                    require_same_parent=True,
                )

        seen_turns[tid] = (cid, entry.seq, role, pid)

    return issues


def derive_assistant_chats(entries: Sequence[WorkRecordEntry]) -> dict[str, Any]:
    """Derive grouped project assistant chats, latest paths, and complete branch trees from entries."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    chat_order: list[str] = []
    chat_titles: dict[str, str] = {}
    declines_by_turn: dict[tuple[str, str], list[dict[str, Any]]] = {}
    tool_entries_by_id: dict[str, WorkRecordEntry] = {}
    global_pointer_by_handle: dict[str, tuple[str, dict[str, Any]]] = {}

    for entry in entries:
        if entry.entry_type in ('agent_search', 'agent_read', 'agent_policy_refusal'):
            tool_entries_by_id[entry.entry_id] = entry
            if entry.entry_type in ('agent_search', 'agent_read') and isinstance(entry.details, dict):
                raw_linked_ptrs = entry.details.get('passage_pointers')
                if isinstance(raw_linked_ptrs, list):
                    for lp in raw_linked_ptrs:
                        if isinstance(lp, dict):
                            lh = str(lp.get('handle') or '').strip()
                            if lh and lh not in global_pointer_by_handle:
                                global_pointer_by_handle[lh] = (entry.entry_id, dict(lp))
        if entry.entry_type != 'agent_policy_refusal':
            continue
        det = entry.details if isinstance(entry.details, dict) else {}
        chat_id = str(det.get('chat_id') or '').strip()
        turn_id = str(det.get('turn_id') or '').strip()
        if not chat_id or not turn_id:
            continue
        declines_by_turn.setdefault((chat_id, turn_id), []).append({
            'seq': entry.seq,
            'entry_id': entry.entry_id,
            'timestamp': entry.timestamp,
            'rule': str(det.get('rule') or ''),
            'rule_label': str(det.get('rule_label') or det.get('rule') or ''),
            'policy_source': str(det.get('policy_source') or ''),
            'enforcement': str(det.get('enforcement') or 'instruction'),
            'enforcement_label': str(det.get('enforcement_label') or 'Instruction the assistant follows'),
            'reason': str(det.get('reason') or ''),
            'offered_alternative': str(det.get('offered_alternative') or ''),
            'syllabus_statement_present': bool(det.get('syllabus_statement_present')),
            'syllabus_statement_quoted': bool(det.get('syllabus_statement_quoted')),
        })

    for entry in entries:
        if entry.entry_type not in ASSISTANT_CHAT_ENTRY_TYPES:
            continue
        det = entry.details if isinstance(entry.details, dict) else {}
        chat_id = str(det.get('chat_id') or '').strip()
        turn_id = str(det.get('turn_id') or '').strip()
        if not chat_id or not turn_id:
            continue
        if chat_id not in grouped:
            grouped[chat_id] = []
            chat_order.append(chat_id)
        title = str(det.get('chat_title') or '').strip()
        if title:
            chat_titles[chat_id] = title

        role = 'user' if entry.entry_type == 'assistant_chat_user_turn' else 'assistant'
        level = str(det.get('level') or 'everyday')
        raw_parent = det.get('parent_turn_id')
        raw_replaces = det.get('replaces_turn_id')
        raw_regen = det.get('regenerates_turn_id')
        raw_status = str(det.get('status') or ('sent' if role == 'user' else 'completed'))
        raw_reply_received = det.get('reply_received')
        reply_received = (
            bool(raw_reply_received)
            if isinstance(raw_reply_received, bool)
            else (role == 'user' or bool(str(det.get('content') or '').strip()))
        )
        raw_reason = det.get('status_reason')
        status_reason = str(raw_reason).strip() if isinstance(raw_reason, str) and raw_reason.strip() else None
        raw_outgoing = det.get('outgoing_check')
        outgoing_check = dict(raw_outgoing) if isinstance(raw_outgoing, dict) else None
        raw_tool_calls = det.get('tool_calls')
        tool_calls = (
            [dict(item) for item in raw_tool_calls if isinstance(item, dict)]
            if isinstance(raw_tool_calls, list)
            else []
        )
        turn_pointer_by_handle: dict[str, tuple[str, dict[str, Any]]] = {}
        for tc in tool_calls:
            tc_eid = str(tc.get('work_record_entry_id') or '').strip()
            linked = tool_entries_by_id.get(tc_eid) if tc_eid else None
            if linked is not None:
                if not tc.get('summary') and linked.summary:
                    tc['summary'] = linked.summary
                if linked.entry_type in ('agent_search', 'agent_read') and isinstance(linked.details, dict):
                    raw_linked_ptrs = linked.details.get('passage_pointers')
                    if isinstance(raw_linked_ptrs, list):
                        for lp in raw_linked_ptrs:
                            if isinstance(lp, dict):
                                lh = str(lp.get('handle') or '').strip()
                                if lh and lh not in turn_pointer_by_handle:
                                    turn_pointer_by_handle[lh] = (linked.entry_id, dict(lp))
        raw_pointers = det.get('passage_pointers')
        passage_pointers = (
            [dict(item) for item in raw_pointers if isinstance(item, dict)]
            if isinstance(raw_pointers, list)
            else []
        )
        for ptr in passage_pointers:
            handle = str(ptr.get('handle') or '').strip()
            if not handle:
                continue
            src_pair = turn_pointer_by_handle.get(handle) or global_pointer_by_handle.get(handle)
            if src_pair is None:
                continue
            src_eid, src_ptr = src_pair
            ptr.setdefault('source_work_record_entry_id', src_eid)
            for meta_key in (
                'work_id',
                'source_title',
                'source_creator',
                'heading',
                'heading_withheld',
                'locator_display',
                'locator_rung',
                'normalized_ref',
                'resolution_kind',
                'match_kind',
            ):
                if (meta_key not in ptr or ptr.get(meta_key) in (None, '')) and meta_key in src_ptr:
                    ptr[meta_key] = src_ptr[meta_key]

        grouped[chat_id].append({
            'seq': entry.seq,
            'entry_id': entry.entry_id,
            'entry_type': entry.entry_type,
            'timestamp': entry.timestamp,
            'actor': entry.actor.to_dict(),
            'chat_id': chat_id,
            'chat_title': title or chat_titles.get(chat_id, chat_id),
            'turn_id': turn_id,
            'turn_index': int(det.get('turn_index') or (len(grouped[chat_id]) + 1)),
            'role': role,
            'content': str(det.get('content') or ''),
            'provider': str(det.get('provider') or ''),
            'model': str(det.get('model') or ''),
            'requested_model': str(det.get('requested_model') or det.get('model') or ''),
            'level': level,
            'level_label': _level_label(level),
            'instruction_version': str(det.get('instruction_version') or ''),
            'status': raw_status,
            'reply_received': reply_received,
            'status_reason': status_reason,
            'finish_reason': str(det['finish_reason']) if isinstance(det.get('finish_reason'), str) else None,
            'parent_turn_id': str(raw_parent) if isinstance(raw_parent, str) and raw_parent else None,
            'replaces_turn_id': str(raw_replaces) if isinstance(raw_replaces, str) and raw_replaces else None,
            'regenerates_turn_id': str(raw_regen) if isinstance(raw_regen, str) and raw_regen else None,
            'request_id': str(det.get('request_id') or ''),
            'cost_usd': str(det['cost_usd']) if isinstance(det.get('cost_usd'), str) else None,
            'cost_basis': str(det['cost_basis']) if isinstance(det.get('cost_basis'), str) else None,
            'outgoing_check': outgoing_check,
            'policy_declines': list(declines_by_turn.get((chat_id, turn_id), [])),
            'tool_calls': tool_calls,
            'passage_pointers': passage_pointers,
        })

    chats: list[dict[str, Any]] = []
    total_turns = 0
    total_user_turns = 0
    total_assistant_turns = 0
    total_edit_branches = 0
    total_regenerate_branches = 0
    total_interrupted_or_failed = 0
    total_policy_declines = 0

    for chat_id in chat_order:
        turns = grouped[chat_id]
        latest_ids = resolve_latest_turn_path(turns)
        latest_id_set = set(latest_ids)
        turn_by_id = {t['turn_id']: t for t in turns}
        answered_user_ids = {
            t['parent_turn_id']
            for t in turns
            if t['role'] == 'assistant' and t['parent_turn_id']
        }

        for turn in turns:
            turn['on_latest_path'] = turn['turn_id'] in latest_id_set
            replaces_target = turn_by_id.get(turn['replaces_turn_id'] or '')
            regen_target = turn_by_id.get(turn['regenerates_turn_id'] or '')
            parent_target = turn_by_id.get(turn['parent_turn_id'] or '')
            turn['replaces_turn_index'] = replaces_target['turn_index'] if replaces_target else None
            turn['replaces_seq'] = replaces_target['seq'] if replaces_target else None
            turn['regenerates_turn_index'] = regen_target['turn_index'] if regen_target else None
            turn['regenerates_seq'] = regen_target['seq'] if regen_target else None
            turn['parent_turn_index'] = parent_target['turn_index'] if parent_target else None
            turn['parent_seq'] = parent_target['seq'] if parent_target else None
            turn['has_assistant_reply'] = (
                turn['turn_id'] in answered_user_ids if turn['role'] == 'user' else True
            )

        latest_path = [turn_by_id[tid] for tid in latest_ids if tid in turn_by_id]
        user_turns = [t for t in turns if t['role'] == 'user']
        assistant_turns = [t for t in turns if t['role'] == 'assistant']
        edit_count = sum(1 for t in user_turns if t['replaces_turn_id'])
        regen_count = sum(1 for t in assistant_turns if t['regenerates_turn_id'])
        unanswered_users = [t['turn_id'] for t in user_turns if not t['has_assistant_reply']]
        interrupted_failed_count = (
            sum(1 for t in assistant_turns if t['status'] in ('stopped', 'failed', 'interrupted'))
            + len(unanswered_users)
        )
        chat_policy_decline_count = sum(len(t.get('policy_declines') or []) for t in turns)

        total_turns += len(turns)
        total_user_turns += len(user_turns)
        total_assistant_turns += len(assistant_turns)
        total_edit_branches += edit_count
        total_regenerate_branches += regen_count
        total_interrupted_or_failed += interrupted_failed_count
        total_policy_declines += chat_policy_decline_count

        chats.append({
            'chat_id': chat_id,
            'title': chat_titles.get(chat_id, chat_id),
            'first_seq': turns[0]['seq'],
            'last_seq': turns[-1]['seq'],
            'first_timestamp': turns[0]['timestamp'],
            'last_timestamp': turns[-1]['timestamp'],
            'total_turns': len(turns),
            'user_turn_count': len(user_turns),
            'assistant_turn_count': len(assistant_turns),
            'latest_path_turn_count': len(latest_path),
            'edit_branch_count': edit_count,
            'regenerate_branch_count': regen_count,
            'branch_count': edit_count + regen_count,
            'interrupted_or_failed_count': interrupted_failed_count,
            'policy_decline_count': chat_policy_decline_count,
            'unanswered_user_turn_ids': unanswered_users,
            'providers': sorted({t['provider'] for t in turns if t['provider']}),
            'models': sorted({t['model'] for t in turns if t['model']}),
            'levels': sorted({t['level'] for t in turns if t['level']}),
            'instruction_versions': sorted({t['instruction_version'] for t in turns if t['instruction_version']}),
            'latest_path': latest_path,
            'all_turns': turns,
        })

    return {
        'chats': chats,
        'chat_count': len(chats),
        'total_turns': total_turns,
        'user_turn_count': total_user_turns,
        'assistant_turn_count': total_assistant_turns,
        'edit_branch_count': total_edit_branches,
        'regenerate_branch_count': total_regenerate_branches,
        'branch_event_count': total_edit_branches + total_regenerate_branches,
        'interrupted_or_failed_count': total_interrupted_or_failed,
        'policy_decline_count': total_policy_declines,
    }
