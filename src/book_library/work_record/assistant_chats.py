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
    ASSISTANT_CHAT_LINK_ENTRY_TYPE,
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

    # Pre-index all unredacted turn IDs and link entry IDs to catch forward references even when earlier gaps exist.
    all_unredacted_turns: dict[str, tuple[str, int, str, str | None]] = {}
    all_unredacted_links: dict[str, tuple[str, int]] = {}
    for entry in entries:
        det = entry.details
        if entry.entry_type == ASSISTANT_CHAT_LINK_ENTRY_TYPE:
            cid = str(det.get('chat_id') or '')
            if entry.entry_id and entry.entry_id not in all_unredacted_links:
                all_unredacted_links[entry.entry_id] = (cid, entry.seq)
            continue
        if entry.entry_type not in ASSISTANT_CHAT_ENTRY_TYPES:
            continue
        cid = str(det.get('chat_id') or '')
        tid = str(det.get('turn_id') or '')
        role = str(det.get('role') or '')
        raw_parent = det.get('parent_turn_id')
        pid = str(raw_parent) if isinstance(raw_parent, str) and raw_parent else None
        if tid and tid not in all_unredacted_turns:
            all_unredacted_turns[tid] = (cid, entry.seq, role, pid)

    # Track seen turns and links in chronological chain order.
    seen_turns: dict[str, tuple[str, int, str, str | None]] = {}
    seen_chats_with_turns: set[str] = set()
    seen_links_by_chat: dict[str, dict[str, Any]] = {}
    seen_links_by_entry_id: dict[str, dict[str, Any]] = {}
    seen_live_turn_after_link: set[str] = set()

    for entry in entries:
        det = entry.details
        has_redacted_before = earliest_redacted is not None and earliest_redacted < entry.seq

        if entry.entry_type == ASSISTANT_CHAT_LINK_ENTRY_TYPE:
            cid = str(det.get('chat_id') or '')
            linked_at = str(det.get('linked_at') or '')
            src_kind = str(det.get('source_home_kind') or '')
            raw_src_course = det.get('source_course_id')
            src_course_id = str(raw_src_course) if isinstance(raw_src_course, str) and raw_src_course else None
            raw_tids = det.get('turn_ids')
            turn_ids_list = [str(t) for t in raw_tids] if isinstance(raw_tids, list) else []

            if linked_at != entry.timestamp:
                issues.append({
                    'code': 'invalid_chat_link_reference',
                    'seq': entry.seq,
                    'entry_id': entry.entry_id,
                    'message': f'Entry #{entry.seq} assistant_chat_linked timestamp does not match details.linked_at.',
                })
            if cid in seen_links_by_chat:
                issues.append({
                    'code': 'duplicate_chat_link',
                    'seq': entry.seq,
                    'entry_id': entry.entry_id,
                    'message': f'Entry #{entry.seq} links assistant chat {cid!r} more than once in the same record.',
                })
                continue
            if cid in seen_chats_with_turns:
                issues.append({
                    'code': 'invalid_chat_link_reference',
                    'seq': entry.seq,
                    'entry_id': entry.entry_id,
                    'message': (
                        f'Entry #{entry.seq} links assistant chat {cid!r} after turns for that chat already appeared.'
                    ),
                })
            link_state: dict[str, Any] = {
                'seq': entry.seq,
                'entry_id': entry.entry_id,
                'chat_id': cid,
                'linked_at': linked_at,
                'source_home_kind': src_kind,
                'source_course_id': src_course_id,
                'turn_ids': turn_ids_list,
                'turn_id_positions': {tid: idx for idx, tid in enumerate(turn_ids_list)},
                'first_turn_timestamp': det.get('first_turn_timestamp'),
                'last_turn_timestamp': det.get('last_turn_timestamp'),
                'observed_turn_ids': [],
                'observed_positions': [],
                'observed_seqs': [],
                'observed_timestamps': [],
                'first_live_seq': None,
                'last_observed_pos': -1,
            }
            seen_links_by_chat[cid] = link_state
            seen_links_by_entry_id[entry.entry_id] = link_state
            continue

        if entry.entry_type not in ASSISTANT_CHAT_ENTRY_TYPES:
            continue
        cid = str(det.get('chat_id') or '')
        tid = str(det.get('turn_id') or '')
        role = str(det.get('role') or '')
        raw_parent = det.get('parent_turn_id')
        pid = str(raw_parent) if isinstance(raw_parent, str) and raw_parent else None
        raw_replaces = det.get('replaces_turn_id')
        replaces_id = str(raw_replaces) if isinstance(raw_replaces, str) and raw_replaces else None
        raw_regen = det.get('regenerates_turn_id')
        regen_id = str(raw_regen) if isinstance(raw_regen, str) and raw_regen else None
        linked_after = det.get('linked_after_the_fact') is True

        if tid in seen_turns:
            issues.append({
                'code': 'duplicate_chat_turn_id',
                'seq': entry.seq,
                'entry_id': entry.entry_id,
                'message': f'Entry #{entry.seq} repeats duplicate assistant chat turn_id {tid!r}.',
            })
            continue

        if linked_after:
            link_eid = str(det.get('link_entry_id') or '')
            t_linked_at = str(det.get('linked_at') or '')
            t_src_kind = str(det.get('source_home_kind') or '')
            raw_t_course = det.get('source_course_id')
            t_src_course = str(raw_t_course) if isinstance(raw_t_course, str) and raw_t_course else None
            link_target = seen_links_by_entry_id.get(link_eid)
            if link_target is None:
                if link_eid in all_unredacted_links:
                    issues.append({
                        'code': 'invalid_chat_link_reference',
                        'seq': entry.seq,
                        'entry_id': entry.entry_id,
                        'message': (
                            f'Entry #{entry.seq} references assistant_chat_linked entry {link_eid!r} '
                            'that appears later in the record.'
                        ),
                    })
                elif not has_redacted_before:
                    issues.append({
                        'code': 'invalid_chat_link_reference',
                        'seq': entry.seq,
                        'entry_id': entry.entry_id,
                        'message': (
                            f'Entry #{entry.seq} references missing assistant_chat_linked entry {link_eid!r}.'
                        ),
                    })
            else:
                if link_target['chat_id'] != cid:
                    issues.append({
                        'code': 'invalid_chat_link_reference',
                        'seq': entry.seq,
                        'entry_id': entry.entry_id,
                        'message': f'Entry #{entry.seq} link_entry_id belongs to a different chat.',
                    })
                elif (
                    link_target['linked_at'] != t_linked_at
                    or link_target['source_home_kind'] != t_src_kind
                    or link_target['source_course_id'] != t_src_course
                ):
                    issues.append({
                        'code': 'invalid_chat_link_reference',
                        'seq': entry.seq,
                        'entry_id': entry.entry_id,
                        'message': (
                            f'Entry #{entry.seq} linked-chat metadata does not match assistant_chat_linked entry {link_eid!r}.'
                        ),
                    })
                elif link_eid in seen_live_turn_after_link:
                    issues.append({
                        'code': 'invalid_chat_link_reference',
                        'seq': entry.seq,
                        'entry_id': entry.entry_id,
                        'message': (
                            f'Entry #{entry.seq} marks a linked-after-the-fact turn after live turns were already recorded for chat {cid!r}.'
                        ),
                    })
                else:
                    pos = link_target['turn_id_positions'].get(tid)
                    if pos is None:
                        issues.append({
                            'code': 'invalid_chat_link_reference',
                            'seq': entry.seq,
                            'entry_id': entry.entry_id,
                            'message': (
                                f'Entry #{entry.seq} turn {tid!r} is not listed in assistant_chat_linked entry {link_eid!r}.'
                            ),
                        })
                    elif pos <= link_target['last_observed_pos']:
                        issues.append({
                            'code': 'invalid_chat_link_reference',
                            'seq': entry.seq,
                            'entry_id': entry.entry_id,
                            'message': (
                                f'Entry #{entry.seq} linked turn {tid!r} appears out of order relative to assistant_chat_linked entry {link_eid!r}.'
                            ),
                        })
                    else:
                        link_target['last_observed_pos'] = pos
                        link_target['observed_turn_ids'].append(tid)
                        link_target['observed_positions'].append(pos)
                        link_target['observed_seqs'].append(entry.seq)
                        link_target['observed_timestamps'].append(entry.timestamp)
        else:
            existing_link = seen_links_by_chat.get(cid)
            if existing_link is not None:
                seen_live_turn_after_link.add(existing_link['entry_id'])
                if existing_link['first_live_seq'] is None:
                    existing_link['first_live_seq'] = entry.seq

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
        seen_chats_with_turns.add(cid)

    # Verify whole-chat completeness against exact redacted-gap intervals and always verify visible endpoints.
    for link_state in seen_links_by_chat.values():
        declared_ids = link_state['turn_ids']
        observed_ids = link_state['observed_turn_ids']
        observed_positions = link_state['observed_positions']
        observed_seqs = link_state['observed_seqs']
        obs_ts = link_state['observed_timestamps']
        first_live_seq = link_state['first_live_seq']

        if observed_ids != declared_ids:
            gap_can_explain = True
            prev_pos = -1
            prev_seq = int(link_state['seq'])
            for pos, turn_seq in zip(observed_positions, observed_seqs):
                missing_in_gap = pos - prev_pos - 1
                if missing_in_gap > 0:
                    redacted_in_gap = sum(1 for r in redacted_seq_list if prev_seq < r < turn_seq)
                    if missing_in_gap > redacted_in_gap:
                        gap_can_explain = False
                        break
                prev_pos = pos
                prev_seq = turn_seq
            if gap_can_explain:
                missing_tail = len(declared_ids) - 1 - prev_pos
                if missing_tail > 0:
                    if first_live_seq is not None:
                        redacted_in_tail = sum(1 for r in redacted_seq_list if prev_seq < r < first_live_seq)
                    else:
                        redacted_in_tail = sum(1 for r in redacted_seq_list if r > prev_seq)
                    if missing_tail > redacted_in_tail:
                        gap_can_explain = False
            if not gap_can_explain:
                issues.append({
                    'code': 'invalid_chat_link_reference',
                    'seq': link_state['seq'],
                    'entry_id': link_state['entry_id'],
                    'message': (
                        f'Entry #{link_state["seq"]} declares {len(declared_ids)} linked turn(s) for chat '
                        f'{link_state["chat_id"]!r}, but {len(observed_ids)} matching linked turn(s) were verified.'
                    ),
                })

        if declared_ids and observed_positions:
            first_visible_mismatch = (
                observed_positions[0] == 0
                and obs_ts[0] != link_state['first_turn_timestamp']
            )
            last_visible_mismatch = (
                observed_positions[-1] == len(declared_ids) - 1
                and obs_ts[-1] != link_state['last_turn_timestamp']
            )
            if first_visible_mismatch or last_visible_mismatch:
                issues.append({
                    'code': 'invalid_chat_link_reference',
                    'seq': link_state['seq'],
                    'entry_id': link_state['entry_id'],
                    'message': (
                        f'Entry #{link_state["seq"]} first/last turn timestamps do not match the linked turn entries.'
                    ),
                })

    return issues


def derive_assistant_chats(entries: Sequence[WorkRecordEntry]) -> dict[str, Any]:
    """Derive grouped project assistant chats, link provenance, latest paths, and complete branch trees from entries."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    chat_order: list[str] = []
    chat_titles: dict[str, str] = {}
    chat_links: dict[str, dict[str, Any]] = {}
    declines_by_turn: dict[tuple[str, str], list[dict[str, Any]]] = {}
    tool_entries_by_id: dict[str, WorkRecordEntry] = {}
    global_pointer_by_handle: dict[str, tuple[str, dict[str, Any]]] = {}

    for entry in entries:
        if entry.entry_type in (
            'agent_search',
            'agent_read',
            'agent_citation',
            'selection_suggested',
            'agent_policy_refusal',
        ):
            tool_entries_by_id[entry.entry_id] = entry
            if (
                entry.entry_type in ('agent_search', 'agent_read', 'agent_citation', 'selection_suggested')
                and isinstance(entry.details, dict)
            ):
                raw_linked_ptrs = entry.details.get('passage_pointers')
                if isinstance(raw_linked_ptrs, list):
                    for lp in raw_linked_ptrs:
                        if isinstance(lp, dict):
                            lh = str(lp.get('handle') or '').strip()
                            if lh and lh not in global_pointer_by_handle:
                                global_pointer_by_handle[lh] = (entry.entry_id, dict(lp))
        if entry.entry_type == ASSISTANT_CHAT_LINK_ENTRY_TYPE:
            det = entry.details if isinstance(entry.details, dict) else {}
            chat_id = str(det.get('chat_id') or '').strip()
            if not chat_id:
                continue
            if chat_id not in grouped:
                grouped[chat_id] = []
                chat_order.append(chat_id)
            title = str(det.get('chat_title') or '').strip()
            if title:
                chat_titles[chat_id] = title
            raw_src_course_id = det.get('source_course_id')
            raw_src_course_title = det.get('source_course_title')
            chat_links[chat_id] = {
                'link_seq': entry.seq,
                'link_entry_id': entry.entry_id,
                'chat_title': title,
                'linked_at': str(det.get('linked_at') or entry.timestamp),
                'source_home_kind': str(det.get('source_home_kind') or ''),
                'source_course_id': (
                    str(raw_src_course_id).strip()
                    if isinstance(raw_src_course_id, str) and raw_src_course_id.strip()
                    else None
                ),
                'source_course_title': (
                    str(raw_src_course_title).strip()
                    if isinstance(raw_src_course_title, str) and raw_src_course_title.strip()
                    else None
                ),
                'chat_created_at': str(det.get('chat_created_at') or entry.timestamp),
                'started_project_from_chat': bool(det.get('started_project_from_chat')),
                'declared_turn_count': int(det.get('turn_count') or 0),
                'first_turn_timestamp': (
                    str(det['first_turn_timestamp'])
                    if isinstance(det.get('first_turn_timestamp'), str) and det['first_turn_timestamp']
                    else None
                ),
                'last_turn_timestamp': (
                    str(det['last_turn_timestamp'])
                    if isinstance(det.get('last_turn_timestamp'), str) and det['last_turn_timestamp']
                    else None
                ),
            }
            continue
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
            'linked_after_the_fact': bool(det.get('linked_after_the_fact')),
            'linked_at': str(det['linked_at']) if isinstance(det.get('linked_at'), str) else None,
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
                if (
                    linked.entry_type in ('agent_search', 'agent_read', 'agent_citation', 'selection_suggested')
                    and isinstance(linked.details, dict)
                ):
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
        linked_after = det.get('linked_after_the_fact') is True
        raw_linked_at = det.get('linked_at') if linked_after else None
        raw_link_eid = det.get('link_entry_id') if linked_after else None
        raw_src_kind = det.get('source_home_kind') if linked_after else None
        raw_src_course = det.get('source_course_id') if linked_after else None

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
            'linked_after_the_fact': linked_after,
            'linked_at': str(raw_linked_at) if isinstance(raw_linked_at, str) and raw_linked_at else None,
            'link_entry_id': str(raw_link_eid) if isinstance(raw_link_eid, str) and raw_link_eid else None,
            'source_home_kind': str(raw_src_kind) if isinstance(raw_src_kind, str) and raw_src_kind else None,
            'source_course_id': str(raw_src_course) if isinstance(raw_src_course, str) and raw_src_course else None,
        })

    chats: list[dict[str, Any]] = []
    total_turns = 0
    total_user_turns = 0
    total_assistant_turns = 0
    total_edit_branches = 0
    total_regenerate_branches = 0
    total_interrupted_or_failed = 0
    total_policy_declines = 0
    linked_chat_count = 0

    for chat_id in chat_order:
        turns = grouped[chat_id]
        link_info = chat_links.get(chat_id)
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
        linked_turns = [t for t in turns if t.get('linked_after_the_fact')]
        is_linked_chat = bool(link_info is not None or linked_turns)
        if is_linked_chat:
            linked_chat_count += 1

        first_linked_turn = linked_turns[0] if linked_turns else None
        resolved_linked_at = (
            link_info['linked_at']
            if link_info is not None
            else (first_linked_turn['linked_at'] if first_linked_turn is not None else None)
        )
        resolved_link_entry_id = (
            link_info['link_entry_id']
            if link_info is not None
            else (first_linked_turn['link_entry_id'] if first_linked_turn is not None else None)
        )
        resolved_link_seq = link_info['link_seq'] if link_info is not None else None
        resolved_source_home_kind = (
            link_info['source_home_kind']
            if link_info is not None
            else (first_linked_turn['source_home_kind'] if first_linked_turn is not None else 'project')
        )
        resolved_source_course_id = (
            link_info['source_course_id']
            if link_info is not None
            else (first_linked_turn['source_course_id'] if first_linked_turn is not None else None)
        )
        resolved_source_course_title = (
            link_info['source_course_title'] if link_info is not None else None
        )
        started_project_from_chat = bool(link_info['started_project_from_chat']) if link_info is not None else False

        total_turns += len(turns)
        total_user_turns += len(user_turns)
        total_assistant_turns += len(assistant_turns)
        total_edit_branches += edit_count
        total_regenerate_branches += regen_count
        total_interrupted_or_failed += interrupted_failed_count
        total_policy_declines += chat_policy_decline_count

        first_seq = link_info['link_seq'] if (link_info is not None and not turns) else (
            min(link_info['link_seq'], turns[0]['seq']) if link_info is not None else turns[0]['seq']
        )
        last_seq = turns[-1]['seq'] if turns else (link_info['link_seq'] if link_info is not None else 0)
        first_ts = turns[0]['timestamp'] if turns else (link_info['chat_created_at'] if link_info is not None else '')
        last_ts = turns[-1]['timestamp'] if turns else (link_info['linked_at'] if link_info is not None else '')

        chats.append({
            'chat_id': chat_id,
            'title': chat_titles.get(chat_id, chat_id),
            'first_seq': first_seq,
            'last_seq': last_seq,
            'first_timestamp': first_ts,
            'last_timestamp': last_ts,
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
            'linked_after_the_fact': is_linked_chat,
            'linked_at': resolved_linked_at,
            'link_entry_id': resolved_link_entry_id,
            'link_seq': resolved_link_seq,
            'source_home_kind': resolved_source_home_kind or 'project',
            'source_course_id': resolved_source_course_id,
            'source_course_title': resolved_source_course_title,
            'started_project_from_chat': started_project_from_chat,
            'linked_turn_count': len(linked_turns),
            'live_turn_count': len(turns) - len(linked_turns),
            'link_info': link_info,
            'latest_path': latest_path,
            'all_turns': turns,
        })

    return {
        'chats': chats,
        'chat_count': len(chats),
        'linked_chat_count': linked_chat_count,
        'total_turns': total_turns,
        'user_turn_count': total_user_turns,
        'assistant_turn_count': total_assistant_turns,
        'edit_branch_count': total_edit_branches,
        'regenerate_branch_count': total_regenerate_branches,
        'branch_event_count': total_edit_branches + total_regenerate_branches,
        'interrupted_or_failed_count': total_interrupted_or_failed,
        'policy_decline_count': total_policy_declines,
    }
