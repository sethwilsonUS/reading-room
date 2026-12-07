"""Pure-stdlib Finish-and-submit disclosure template, stamp copy/mailto, and derivation helpers.

This module intentionally uses Python stdlib only with zero imports from
``book_library`` internals outside ``work_record``.
"""
from __future__ import annotations

import hashlib
import re
from typing import Any, Mapping, Sequence
from urllib.parse import quote

from .assistant_chats import derive_assistant_chats
from .fingerprint import parse_record_fingerprint
from .hybrid import derive_evidence_attachments, derive_work_notes
from .models import (
    ASSISTIVE_TECHNOLOGY_DISCLOSURE_SENTENCE,
    MAX_DISCLOSURE_TEXT,
    WORK_NOTE_CATEGORY_LABELS,
    WorkRecordEntry,
)
from .pre_submission import compute_ai_activity_tallies, resolve_course_ai_level
from .proofreading import derive_proofreading_passes

FINISH_SUBMIT_STEP_IDS: tuple[str, ...] = (
    'ready_check',
    'disclosure',
    'stamp',
    'seal',
    'packet',
)
FINISH_SUBMIT_STATUSES: tuple[str, ...] = ('done', 'needs_attention', 'skipped')
FINISH_SUBMIT_STATUS_LABELS: dict[str, str] = {
    'done': 'done',
    'needs_attention': 'needs attention',
    'skipped': 'skipped',
}

DISCLOSURE_REFERENCE_PREFIX = 'Work record reference: '
STAMP_TIMING_ONE_SENTENCE = (
    'This protects you if the timing of your work is ever questioned, '
    'and instructors need do nothing unless they choose to check it later.'
)
SEAL_UPLOAD_EXACT_FILE_NOTICE = 'Upload this exact file. If you change it, seal it again.'

_PROVIDER_LABELS: dict[str, str] = {
    'openai': 'OpenAI',
    'claude': 'Claude',
    'anthropic': 'Claude',
    'gemini': 'Gemini',
    'google': 'Gemini',
}
_LEVEL_LABELS: dict[str, str] = {
    'everyday': 'Everyday',
    'careful': 'Careful',
    'custom': 'Custom model',
}


def _provider_label(raw: str) -> str:
    cleaned = raw.strip()
    if not cleaned:
        return ''
    return _PROVIDER_LABELS.get(cleaned.lower(), cleaned)


def _level_label(raw: str) -> str:
    cleaned = raw.strip()
    if not cleaned:
        return ''
    return _LEVEL_LABELS.get(cleaned.lower(), cleaned.capitalize())


def _plural(count: int, singular: str, plural: str | None = None) -> str:
    word = singular if count == 1 else (plural or f'{singular}s')
    return f'{count} {word}'


def _join_natural(items: Sequence[str]) -> str:
    cleaned = [item.strip() for item in items if isinstance(item, str) and item.strip()]
    if not cleaned:
        return ''
    if len(cleaned) == 1:
        return cleaned[0]
    if len(cleaned) == 2:
        return f'{cleaned[0]} and {cleaned[1]}'
    return f"{', '.join(cleaned[:-1])}, and {cleaned[-1]}"


def _count_sentences(text: str) -> int:
    parts = [part.strip() for part in re.split(r'(?<=[.!?])\s+', text.strip()) if part.strip()]
    return len(parts)


def _sanitize_single_line(raw: str, *, maximum: int, fallback: str = '') -> str:
    cleaned = ''.join(ch if (ord(ch) >= 32 and ord(ch) != 127) else ' ' for ch in raw)
    cleaned = re.sub(r'\s+', ' ', cleaned).strip()
    if not cleaned:
        return fallback
    if len(cleaned) > maximum:
        return cleaned[: maximum - 3].rstrip() + '...'
    return cleaned


def format_disclosure_reference_line(fingerprint: str) -> str:
    """Validate a Record stamp and return the single paste-safe disclosure reference line."""
    parsed = parse_record_fingerprint(fingerprint)
    line = f'{DISCLOSURE_REFERENCE_PREFIX}{parsed.canonical}'
    if not line.isascii() or any(ord(ch) < 32 or ord(ch) == 127 for ch in line):
        raise ValueError('Work record reference line must be a single printable ASCII line.')
    return line


def build_mailto_stamp_href(
    *,
    project_title: str,
    stamp_line: str,
    spoken_summary: str = '',
) -> str:
    """Build an offline RFC 6068 ``mailto:`` handoff URL with zero network calls."""
    copy_line = format_disclosure_reference_line(stamp_line)
    safe_title = _sanitize_single_line(project_title, maximum=120, fallback='Project')
    safe_spoken = _sanitize_single_line(spoken_summary, maximum=200, fallback='')
    subject = f'Work record reference — {safe_title}'
    body_lines = [
        f'Project: {safe_title}',
        '',
        copy_line,
    ]
    if safe_spoken:
        body_lines.append(f'Recorded: {safe_spoken}')
    body_lines.extend([
        '',
        STAMP_TIMING_ONE_SENTENCE,
    ])
    body = '\r\n'.join(body_lines)
    return f"mailto:?subject={quote(subject, safe='')}&body={quote(body, safe='')}"


def summarize_proofreading_decisions(passes: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Summarize accepted, rewritten, rejected, and undecided suggestions across all passes."""
    pass_count = len(passes)
    in_app_pass_count = 0
    external_pass_count = 0
    proposed_edits = 0
    accepted = 0
    rewritten = 0
    rejected = 0
    observed_adopted = 0
    observed_rewritten = 0
    observed_rejected = 0
    undecided = 0
    ambiguous = 0
    incomplete_passes = 0
    notes_total = 0
    notes_reviewed = 0
    studio_notes_unreviewed = 0

    for item in passes:
        producer = str(item.get('producer') or '')
        is_in_app = producer == 'reading_room_studio_ai' or bool(
            str(item.get('provider') or '').strip() and str(item.get('model') or '').strip()
        )
        if is_in_app:
            in_app_pass_count += 1
        else:
            external_pass_count += 1
        if item.get('incomplete_batch'):
            incomplete_passes += 1

        edits = item.get('edits') if isinstance(item.get('edits'), list) else []
        comments = item.get('comments') if isinstance(item.get('comments'), list) else []
        proposed_edits += len(edits)
        notes_total += len(comments)
        for comment in comments:
            if isinstance(comment, Mapping) and comment.get('reviewed') is True:
                notes_reviewed += 1
            elif is_in_app:
                studio_notes_unreviewed += 1

        for edit in edits:
            if not isinstance(edit, Mapping):
                continue
            cls = str(edit.get('classification') or 'pending').strip().lower()
            confirmed = edit.get('confirmed') is True
            needs_confirm = edit.get('needs_author_confirmation') is True
            review_dec = str(edit.get('review_decision') or '').strip().lower()

            # Explicit author choices always take precedence over unconfirmed diff observations.
            if confirmed and cls in ('adopted', 'rejected', 'rewritten'):
                if cls == 'adopted':
                    accepted += 1
                elif cls == 'rewritten':
                    rewritten += 1
                else:
                    rejected += 1
            elif review_dec in ('accepted', 'rejected', 'rewrite'):
                if review_dec == 'accepted':
                    accepted += 1
                elif review_dec == 'rewrite':
                    rewritten += 1
                else:
                    rejected += 1
            elif cls in ('adopted', 'rejected', 'rewritten') and not needs_confirm:
                if cls == 'adopted':
                    observed_adopted += 1
                elif cls == 'rewritten':
                    observed_rewritten += 1
                else:
                    observed_rejected += 1
            else:
                undecided += 1
                if cls == 'ambiguous':
                    ambiguous += 1

    unconfirmed_diff_observations = observed_adopted + observed_rewritten + observed_rejected

    return {
        'pass_count': pass_count,
        'in_app_pass_count': in_app_pass_count,
        'external_pass_count': external_pass_count,
        'proposed_edits': proposed_edits,
        'accepted': accepted,
        'rewritten': rewritten,
        'rejected': rejected,
        'observed_adopted': observed_adopted,
        'observed_rewritten': observed_rewritten,
        'observed_rejected': observed_rejected,
        'unconfirmed_diff_observations': unconfirmed_diff_observations,
        'undecided': undecided,
        'ambiguous': ambiguous,
        'incomplete_passes': incomplete_passes,
        'notes_total': notes_total,
        'notes_reviewed': notes_reviewed,
        'notes_unreviewed': max(0, notes_total - notes_reviewed),
        'studio_notes_unreviewed': studio_notes_unreviewed,
    }


def collect_providers_models_levels(
    entries: Sequence[WorkRecordEntry],
    *,
    assistant_chats: Mapping[str, Any] | None = None,
    passes: Sequence[Mapping[str, Any]] | None = None,
) -> list[dict[str, str]]:
    """Deterministically collect unique recorded ``(provider, model, level)`` combinations."""
    chats_data = assistant_chats if assistant_chats is not None else derive_assistant_chats(entries)
    passes_data = passes if passes is not None else derive_proofreading_passes(entries)

    seen: dict[tuple[str, str, str], dict[str, str]] = {}

    def _add(raw_provider: Any, raw_model: Any, raw_level: Any) -> None:
        prov = str(raw_provider or '').strip()
        model = str(raw_model or '').strip()
        level = str(raw_level or '').strip().lower()
        if not prov and not model:
            return
        key = (prov.lower(), model.lower(), level)
        if key in seen:
            return
        prov_label = _provider_label(prov)
        lvl_label = _level_label(level)
        if prov_label and model and lvl_label:
            display = f'{prov_label} {model} ({lvl_label})'
        elif prov_label and model:
            display = f'{prov_label} {model}'
        elif model and lvl_label:
            display = f'{model} ({lvl_label})'
        else:
            display = model or prov_label
        seen[key] = {
            'provider': prov,
            'provider_label': prov_label,
            'model': model,
            'level': level,
            'level_label': lvl_label,
            'display': display,
        }

    raw_chats = chats_data.get('chats') if isinstance(chats_data, Mapping) else []
    if isinstance(raw_chats, list):
        for chat in raw_chats:
            if not isinstance(chat, Mapping):
                continue
            all_turns = chat.get('all_turns')
            if isinstance(all_turns, list):
                for turn in all_turns:
                    if isinstance(turn, Mapping):
                        _add(turn.get('provider'), turn.get('model'), turn.get('level'))

    for item in passes_data:
        if isinstance(item, Mapping):
            _add(item.get('provider'), item.get('model'), item.get('level'))

    return [seen[k] for k in sorted(seen.keys())]


def summarize_recorded_activities(
    *,
    tallies: Mapping[str, Any],
    proofreading: Mapping[str, Any],
    agent_pre_sub_check_count: int = 0,
) -> list[str]:
    """Return a deterministic list of AI assistance activities actually recorded in the work record."""
    activities: list[str] = []
    if int(tallies.get('assistant_chat_turn_count', 0)) > 0:
        activities.append('in-app assistant chats')
    if int(tallies.get('in_app_tool_action_count', 0)) > 0:
        activities.append('in-app assistant library tools')
    if int(proofreading.get('pass_count', 0)) > 0:
        in_app = int(proofreading.get('in_app_pass_count', 0))
        external = int(proofreading.get('external_pass_count', 0))
        if in_app > 0 and external > 0:
            activities.append('in-app and local agent proofreading')
        elif in_app > 0:
            activities.append('in-app proofreading')
        else:
            activities.append('local agent proofreading')

    breakdown = tallies.get('agent_cli_breakdown')
    if isinstance(breakdown, Mapping):
        if int(breakdown.get('search', 0)) > 0:
            activities.append('Agent CLI library search')
        if int(breakdown.get('read', 0)) > 0:
            activities.append('Agent CLI reading lookups')
        if int(breakdown.get('selection', 0)) > 0:
            activities.append('Agent CLI source selections')
        if int(breakdown.get('citation', 0)) > 0:
            activities.append('Agent CLI citation drafting')
        if int(breakdown.get('action', 0)) > 0:
            activities.append('Agent CLI actions')
    if agent_pre_sub_check_count > 0:
        activities.append('Agent CLI ready-to-submit checks')

    if int(tallies.get('linked_conversation_count', 0)) > 0:
        activities.append('linked external agent conversations')
    if int(tallies.get('external_chat_attachment_count', 0)) > 0:
        activities.append('attached external chat transcripts')
    if int(tallies.get('manual_ai_count', 0)) > 0:
        activities.append('attested manual AI entries')
    return activities


def derive_latest_disclosure_entry(entries: Sequence[WorkRecordEntry]) -> dict[str, Any] | None:
    """Return the latest recorded ``ai_disclosure_finalized`` entry details, if any."""
    latest: dict[str, Any] | None = None
    for entry in entries:
        if entry.entry_type != 'ai_disclosure_finalized':
            continue
        det = entry.details if isinstance(entry.details, dict) else {}
        disclosure_text = str(det.get('disclosure_text') or '').strip()
        if not disclosure_text:
            continue
        latest = {
            'entry_id': entry.entry_id,
            'seq': entry.seq,
            'timestamp': entry.timestamp,
            'disclosure_text': disclosure_text,
            'customized': bool(det.get('customized', True)),
            'template_sha256': str(det.get('template_sha256') or ''),
            'include_assistive_technology_disclosure': bool(
                det.get('include_assistive_technology_disclosure', False)
            ),
        }
    return latest


def derive_pre_seal_stamps(entries: Sequence[WorkRecordEntry]) -> dict[str, Any]:
    """Separate pre-seal Record stamps from post-seal Record stamps minted during sealing."""
    pre_seal: list[dict[str, Any]] = []
    post_seal: list[dict[str, Any]] = []
    all_stamps: list[dict[str, Any]] = []

    for entry in entries:
        if entry.entry_type != 'record_fingerprint_shared':
            continue
        det = entry.details if isinstance(entry.details, dict) else {}
        fp = str(det.get('fingerprint') or '').strip()
        if not fp:
            continue
        try:
            copy_line = format_disclosure_reference_line(fp)
        except ValueError:
            copy_line = ''
        item = {
            'entry_id': entry.entry_id,
            'seq': entry.seq,
            'timestamp': entry.timestamp,
            'fingerprint': fp,
            'copy_line': copy_line,
            'spoken_summary': str(det.get('spoken_summary') or ''),
            'captured_at': str(det.get('captured_at') or entry.timestamp),
            'fingerprinted_seq': det.get('fingerprinted_seq'),
            'fingerprinted_hash': str(det.get('fingerprinted_hash') or ''),
            'record_tag': str(det.get('record_tag') or ''),
            'note': str(det.get('note') or ''),
            'submission_id': str(det.get('submission_id') or '') or None,
            'is_post_seal': bool(det.get('submission_id') or det.get('seal_seq')),
        }
        all_stamps.append(item)
        if item['is_post_seal']:
            post_seal.append(item)
        else:
            pre_seal.append(item)

    return {
        'pre_seal_stamps': pre_seal,
        'post_seal_stamps': post_seal,
        'all_stamps': all_stamps,
        'latest_pre_seal_stamp': pre_seal[-1] if pre_seal else None,
        'latest_post_seal_stamp': post_seal[-1] if post_seal else None,
        'latest_stamp': all_stamps[-1] if all_stamps else None,
    }


def build_guided_disclosure_template(
    *,
    project: Mapping[str, Any],
    entries: Sequence[WorkRecordEntry],
    work_record_enabled: bool,
    include_assistive_technology_disclosure: bool,
    latest_check_summary: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Deterministically build an editable AI disclosure draft from recorded facts (zero AI calls).

    Ordering is strictly author's own recorded work first, then AI assistance
    (activities used, assistant chats, providers/models/levels, proofreading
    decisions), optional course AI policy level, optional assistive-technology
    sentence when explicitly opted in, and an explicit statement of the record's
    limits. Never claims more than the record shows.
    """
    notes_state = derive_work_notes(entries)
    confirmed_notes = list(notes_state.get('confirmed') or [])
    pending_notes = list(notes_state.get('pending') or [])
    attachments_state = derive_evidence_attachments(entries)
    linked_attachments = list(attachments_state.get('linked') or [])
    process_evidence_count = sum(
        1 for item in linked_attachments if item.get('kind') == 'process_evidence'
    )
    assistant_chats = derive_assistant_chats(entries)
    passes = derive_proofreading_passes(entries)
    tallies = compute_ai_activity_tallies(entries)
    proofreading = summarize_proofreading_decisions(passes)
    providers_models_levels = collect_providers_models_levels(
        entries,
        assistant_chats=assistant_chats,
        passes=passes,
    )
    user_pre_sub_check_count = sum(
        1 for e in entries if e.entry_type == 'pre_submission_check' and e.actor.kind == 'user'
    )
    agent_pre_sub_check_count = sum(
        1 for e in entries if e.entry_type == 'pre_submission_check' and e.actor.kind == 'agent'
    )
    activities_used = summarize_recorded_activities(
        tallies=tallies,
        proofreading=proofreading,
        agent_pre_sub_check_count=agent_pre_sub_check_count,
    )

    # Author's own recorded work facts (strictly from recorded user entries; never overclaimed).
    reading_marked_count = sum(1 for e in entries if e.entry_type == 'reading_marked')
    reading_opened_count = sum(1 for e in entries if e.entry_type == 'reading_opened')
    selection_created_count = sum(1 for e in entries if e.entry_type == 'selection_created')
    quotation_verified_count = sum(
        1 for e in entries if e.entry_type in ('quotation_verified', 'citation_verified')
    )
    draft_snapshot_count = sum(1 for e in entries if e.entry_type == 'draft_snapshot')
    editorial_decision_count = sum(1 for e in entries if e.entry_type == 'editorial_decision')
    latest_check_is_user = bool(
        isinstance(latest_check_summary, Mapping)
        and latest_check_summary.get('draft_filename')
        and str(latest_check_summary.get('actor_kind') or 'user') == 'user'
    )
    has_local_check = user_pre_sub_check_count > 0 or latest_check_is_user

    author_clauses: list[str] = []
    if confirmed_notes:
        cats = sorted({
            WORK_NOTE_CATEGORY_LABELS.get(str(n.get('note_category') or ''), str(n.get('note_category') or '')).lower()
            for n in confirmed_notes
            if str(n.get('note_category') or '').strip()
        })
        cat_suffix = f" ({', '.join(cats)})" if cats else ''
        author_clauses.append(f'{_plural(len(confirmed_notes), "confirmed work note")}{cat_suffix}')
    if reading_marked_count > 0:
        author_clauses.append(_plural(reading_marked_count, 'library reading marked read', 'library readings marked read'))
    if reading_opened_count > 0:
        author_clauses.append(_plural(reading_opened_count, 'recorded reading session'))
    if selection_created_count > 0:
        author_clauses.append(_plural(selection_created_count, 'saved source selection'))
    if quotation_verified_count > 0:
        author_clauses.append(_plural(quotation_verified_count, 'quotation or citation verification'))
    if process_evidence_count > 0:
        author_clauses.append(_plural(process_evidence_count, 'process-evidence attachment'))
    if draft_snapshot_count > 0:
        author_clauses.append(_plural(draft_snapshot_count, 'draft snapshot'))
    if editorial_decision_count > 0:
        author_clauses.append(_plural(editorial_decision_count, 'recorded editorial decision'))
    if has_local_check:
        if latest_check_is_user and isinstance(latest_check_summary, Mapping) and latest_check_summary.get('quotation_count') is not None:
            q_total = int(latest_check_summary.get('quotation_count') or 0)
            author_clauses.append(
                f'a local quotation and citation check ({_plural(q_total, "quotation")} checked)'
            )
        else:
            author_clauses.append(
                _plural(max(1, user_pre_sub_check_count), 'local quotation and citation check')
            )

    sentences: list[str] = []

    # 1. Author's own recorded work FIRST
    if author_clauses:
        sentences.append(
            f'My recorded work for this project includes {_join_natural(author_clauses)}.'
        )
    elif work_record_enabled:
        sentences.append(
            'No author reading sessions, confirmed work notes, or verifications are recorded '
            "in this project's work record yet."
        )
    else:
        sentences.append(
            "This project's work record is turned off, so author reading sessions, notes, "
            'and verifications were not recorded automatically.'
        )

    # 2. Recorded AI assistance SECOND
    has_ai = bool(tallies.get('has_ai_assistance', False)) or agent_pre_sub_check_count > 0
    assistant_chat_count = int(tallies.get('assistant_chat_count', 0))
    assistant_chat_linked_count = int(tallies.get('assistant_chat_linked_count', 0))
    assistant_chat_turn_count = int(tallies.get('assistant_chat_turn_count', 0))
    assistant_chat_branch_count = int(tallies.get('assistant_chat_branch_count', 0))
    in_app_tool_count = int(tallies.get('in_app_tool_action_count', 0))
    policy_decline_count = int(assistant_chats.get('policy_decline_count', 0))
    linked_conv_count = int(tallies.get('linked_conversation_count', 0))
    ext_chat_count = int(tallies.get('external_chat_attachment_count', 0))
    manual_ai_count = int(tallies.get('manual_ai_count', 0))
    agent_cli_count = int(tallies.get('agent_cli_action_count', 0))
    named_agents = [str(n) for n in (tallies.get('named_agents') or []) if str(n).strip()]
    if agent_pre_sub_check_count > 0:
        for e in entries:
            if e.entry_type == 'pre_submission_check' and e.actor.kind == 'agent' and e.actor.name not in named_agents:
                named_agents.append(e.actor.name)
    manual_tools = [str(n) for n in (tallies.get('manual_tools') or []) if str(n).strip()]

    if not has_ai:
        if work_record_enabled:
            sentences.append(
                'No generative AI assistance is recorded in this project work record '
                '(0 assistant chats, 0 proofreading passes, and 0 recorded agent actions).'
            )
        else:
            sentences.append(
                'No generative AI assistance is recorded in the Reading Room for this project '
                'because the project work record is turned off.'
            )
    else:
        sentences.append(
            f'Recorded AI assistance covered {_join_natural(activities_used)}.'
        )

        # Assistant chats & external chats summary
        chat_parts: list[str] = []
        if assistant_chat_turn_count > 0:
            extras: list[str] = [_plural(assistant_chat_turn_count, 'turn')]
            if assistant_chat_linked_count > 0:
                extras.append(f'{assistant_chat_linked_count} linked after the fact')
            if assistant_chat_branch_count > 0:
                extras.append(_plural(assistant_chat_branch_count, 'edit or regenerate branch', 'edit or regenerate branches'))
            if policy_decline_count > 0:
                extras.append(_plural(policy_decline_count, 'activity-rule decline'))
            if in_app_tool_count > 0:
                extras.append(_plural(in_app_tool_count, 'library tool call'))
            chat_parts.append(
                f"{_plural(assistant_chat_count, 'recorded assistant chat')} ({', '.join(extras)})"
            )
        else:
            chat_parts.append('0 recorded assistant chats')
            if in_app_tool_count > 0:
                chat_parts.append(_plural(in_app_tool_count, 'in-app assistant library tool call'))
        if linked_conv_count > 0:
            chat_parts.append(_plural(linked_conv_count, 'linked external agent conversation'))
        if ext_chat_count > 0:
            chat_parts.append(_plural(ext_chat_count, 'external chat attachment'))
        if agent_cli_count > 0:
            chat_parts.append(_plural(agent_cli_count, 'Agent CLI action'))
        if agent_pre_sub_check_count > 0:
            chat_parts.append(_plural(agent_pre_sub_check_count, 'agent-run ready-to-submit check'))
        if manual_ai_count > 0:
            tool_note = f" ({', '.join(manual_tools[:5])})" if manual_tools else ''
            chat_parts.append(f"{_plural(manual_ai_count, 'attested manual AI entry', 'attested manual AI entries')}{tool_note}")
        sentences.append(f'Recorded AI activity included {_join_natural(chat_parts)}.')

        # Providers, models, and levels
        if providers_models_levels:
            model_displays = [item['display'] for item in providers_models_levels]
            if len(model_displays) > 8:
                extra_models = len(model_displays) - 8
                model_summary = f"{', '.join(model_displays[:8])}, and {extra_models} more"
            else:
                model_summary = _join_natural(model_displays)
            sentences.append(f'Providers, models, and levels recorded: {model_summary}.')
        elif named_agents:
            agent_list = _join_natural(named_agents[:6])
            sentences.append(f'Recorded external agent tool(s): {agent_list} (provider and model not recorded by the Reading Room).')

        # Proofreading decisions (explicit author choices separated from unconfirmed diff observations)
        if proofreading['pass_count'] > 0:
            pass_label = _plural(proofreading['pass_count'], 'proofreading pass', 'proofreading passes')
            if proofreading['proposed_edits'] > 0:
                decision_parts = [
                    f"{proofreading['accepted']} accepted",
                    f"{proofreading['rewritten']} rewritten",
                    f"{proofreading['rejected']} rejected",
                ]
                unconfirmed_obs = int(proofreading.get('unconfirmed_diff_observations', 0))
                if unconfirmed_obs > 0:
                    obs_breakdown: list[str] = []
                    if int(proofreading.get('observed_adopted', 0)) > 0:
                        obs_breakdown.append(f"{proofreading['observed_adopted']} matched wording")
                    if int(proofreading.get('observed_rewritten', 0)) > 0:
                        obs_breakdown.append(f"{proofreading['observed_rewritten']} rewritten wording")
                    if int(proofreading.get('observed_rejected', 0)) > 0:
                        obs_breakdown.append(f"{proofreading['observed_rejected']} unchanged wording")
                    obs_detail = f" ({', '.join(obs_breakdown)})" if obs_breakdown else ''
                    decision_parts.append(
                        f"{_plural(unconfirmed_obs, 'unconfirmed diff observation')}{obs_detail}"
                    )
                if proofreading['undecided'] > 0:
                    decision_parts.append(f"{proofreading['undecided']} still undecided")
                sentences.append(
                    f"Across {pass_label}, {_plural(proofreading['proposed_edits'], 'suggestion')} "
                    f"{'was' if proofreading['proposed_edits'] == 1 else 'were'} proposed: "
                    f"{_join_natural(decision_parts)}."
                )
            else:
                sentences.append(f'Across {pass_label}, 0 edit suggestions were proposed.')

    # 3. Optional verbatim Course / Project AI policy level (zero taxonomy inference)
    course_ai_level, course_ai_level_source = resolve_course_ai_level(dict(project))
    if course_ai_level:
        safe_level = course_ai_level.replace('"', "'")
        policy_label = 'course AI policy' if course_ai_level_source == 'course' else 'project AI policy'
        sentences.append(
            f'The {policy_label} notes "{safe_level}" (confirm or edit this wording as needed).'
        )

    # 4. Optional Assistive technology disclosure sentence ONLY when explicitly opted in
    if include_assistive_technology_disclosure:
        sentences.append(ASSISTIVE_TECHNOLOGY_DISCLOSURE_SENTENCE)

    # 5. Explicit statement of the record's limits (required so template never overclaims)
    if work_record_enabled:
        limits_sentence = (
            'Record limits: this summary reflects only what was recorded in this project work record '
            'in the Reading Room; it does not cover unrecorded work in external editors or outside tools, '
            'cannot prove that no other AI was used, and does not establish where ideas originated.'
        )
    else:
        limits_sentence = (
            'Record limits: because this project work record is off, this draft cannot summarize '
            'unrecorded work or AI use in this project or in outside tools.'
        )
    sentences.append(limits_sentence)

    draft_text = ' '.join(sentences)
    if len(draft_text) > MAX_DISCLOSURE_TEXT:
        reserve = len(limits_sentence) + 5
        prefix = ' '.join(sentences[:-1])[: max(0, MAX_DISCLOSURE_TEXT - reserve)].rstrip()
        draft_text = f'{prefix}... {limits_sentence}'

    template_sha256 = hashlib.sha256(draft_text.encode('utf-8')).hexdigest()

    return {
        'unavailable': False,
        'text': draft_text,
        'template_sha256': template_sha256,
        'sentence_count': _count_sentences(draft_text),
        'has_ai_assistance': has_ai,
        'author_work_first': True,
        'record_limits_included': True,
        'limits_statement': limits_sentence,
        'course_ai_level': course_ai_level,
        'course_ai_level_source': course_ai_level_source,
        'include_assistive_technology_disclosure': bool(include_assistive_technology_disclosure),
        'facts': {
            'work_record_enabled': bool(work_record_enabled),
            'author_work': {
                'confirmed_work_notes': len(confirmed_notes),
                'pending_work_notes': len(pending_notes),
                'reading_marked': reading_marked_count,
                'reading_opened': reading_opened_count,
                'selections_created': selection_created_count,
                'quotations_or_citations_verified': quotation_verified_count,
                'process_evidence_attachments': process_evidence_count,
                'draft_snapshots': draft_snapshot_count,
                'editorial_decisions': editorial_decision_count,
                'local_checks': user_pre_sub_check_count,
            },
            'activities_used': activities_used,
            'assistant_chat_count': assistant_chat_count,
            'assistant_chat_turn_count': assistant_chat_turn_count,
            'assistant_chat_branch_count': assistant_chat_branch_count,
            'assistant_chat_policy_decline_count': policy_decline_count,
            'agent_pre_sub_check_count': agent_pre_sub_check_count,
            'linked_conversation_count': linked_conv_count,
            'external_chat_attachment_count': ext_chat_count,
            'agent_cli_action_count': agent_cli_count,
            'manual_ai_count': manual_ai_count,
            'manual_tools': manual_tools,
            'named_agents': named_agents,
            'providers_models_levels': providers_models_levels,
            'proofreading': proofreading,
            'read_aloud_count': int(tallies.get('read_aloud_count', 0)),
        },
    }


__all__ = [
    'DISCLOSURE_REFERENCE_PREFIX',
    'FINISH_SUBMIT_STATUSES',
    'FINISH_SUBMIT_STATUS_LABELS',
    'FINISH_SUBMIT_STEP_IDS',
    'SEAL_UPLOAD_EXACT_FILE_NOTICE',
    'STAMP_TIMING_ONE_SENTENCE',
    'build_guided_disclosure_template',
    'build_mailto_stamp_href',
    'collect_providers_models_levels',
    'derive_latest_disclosure_entry',
    'derive_pre_seal_stamps',
    'format_disclosure_reference_line',
    'summarize_proofreading_decisions',
    'summarize_recorded_activities',
]
