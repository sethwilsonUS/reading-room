"""Pure-stdlib pre-submission check report builder and AI disclosure generator.

Combines local quotation-check findings, reconciled proofreading pass outcomes,
pending agent-dictated Work notes, record-completeness checks, and an editable
2-4 sentence AI disclosure draft grounded in recorded activity and course policy.

This module intentionally uses Python stdlib only with zero imports from
``book_library`` internals.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Sequence

from .assistant_chats import derive_assistant_chats
from .conversations import derive_conversation_links
from .hybrid import derive_evidence_attachments, derive_work_notes
from .models import (
    ASSISTIVE_TECHNOLOGY_DISCLOSURE_SENTENCE,
    PRE_SUBMISSION_SEVERITY_ORDER,
    WorkRecordEntry,
)
from .proofreading import derive_proofreading_passes

_SEVERITY_RANK: dict[str, int] = {
    kind: idx for idx, kind in enumerate(PRE_SUBMISSION_SEVERITY_ORDER)
}

_SEVERITY_LEVEL_ORDER: dict[str, int] = {
    'critical': 0,
    'high': 1,
    'medium': 2,
    'warning': 3,
    'info': 4,
}


def _finding_severity_rank(kind: str) -> int:
    level = _SEVERITY_LEVEL.get(kind, 'medium')
    level_idx = _SEVERITY_LEVEL_ORDER.get(level, 2)
    kind_idx = _SEVERITY_RANK.get(kind, 50)
    return level_idx * 100 + kind_idx

_SEVERITY_LEVEL: dict[str, str] = {
    'not_in_library': 'critical',
    'embedded_quotation': 'high',
    'locator_mismatch': 'high',
    'footnote_fact_mismatch': 'high',
    'proofread_incomplete_batch': 'high',
    'proofread_missing_snapshot': 'high',
    'wording_drift': 'medium',
    'proofread_ambiguous_edit': 'medium',
    'pending_work_note': 'medium',
    'footnote_match_uncertain': 'warning',
    'missing_ai_chat_evidence': 'warning',
    'quotation_coverage_truncated': 'warning',
    'footnote_coverage_truncated': 'warning',
    'footnote_not_in_library': 'info',
    'proofread_provisional_observation': 'info',
}

_FOOTNOTE_PRE_SUB_KINDS: frozenset[str] = frozenset({
    'footnote_fact_mismatch',
    'footnote_match_uncertain',
    'footnote_not_in_library',
})

_SEVERITY_LABELS: dict[str, str] = {
    'critical': 'Critical',
    'high': 'High',
    'medium': 'Medium',
    'warning': 'Warning',
    'info': 'Info',
}

_QUOTATION_STATUS_LABELS: dict[str, str] = {
    'not_in_library': 'Not in library',
    'embedded_quotation': 'Embedded quotation ("quoted in")',
    'locator_mismatch': 'Locator mismatch',
    'wording_drift': 'Wording drift',
    'verified': 'Verified',
}

# Entry types that count as genuine Agent CLI research/citation/selection/action work
# (never read-aloud, never OCR, never dictated work notes, never record checks/refusals).
_AGENT_CLI_ACTION_ENTRY_TYPES: frozenset[str] = frozenset({
    'agent_search',
    'agent_read',
    'agent_selection',
    'agent_citation',
    'agent_action',
})

# Explicit course AI-use level/category phrases only; never infer a taxonomy or compute a score.
# Structured scale headings run first, then clause-level negation/prohibition patterns,
# then positive permissions ONLY inside clauses free of prohibition words so
# phrases like "No use of AI is permitted for writing." never invert negation into permission.
_COURSE_AI_SCALE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r'\b((?:AI\s+Assessment\s+Scale|AIAS)\s*(?:[-:—–]\s*)?Level\s+[0-9A-Za-z]+'
        r'(?:\s*[:—–-]\s*[^.\n;]{1,120})?)',
        re.IGNORECASE,
    ),
    re.compile(
        r'\b(Level\s+[0-9A-Za-z]+\s*(?:of|on)\s+(?:the\s+)?(?:AI\s+Assessment\s+Scale|AIAS)'
        r'(?:\s*[:—–-]\s*[^.\n;]{1,120})?)',
        re.IGNORECASE,
    ),
    re.compile(
        r'\b((?:AI[-\s]+(?:use|assistance)\s+(?:level|category|tier)|AI\s+policy\s+level)'
        r'\s*[:—–-]\s*[^.\n;]{2,140})',
        re.IGNORECASE,
    ),
)

_COURSE_AI_PROHIBITION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r'\b(No\s+(?:use\s+of\s+)?(?:generative\s+)?AI\b(?:\s+[^.\n;]{1,120})?)',
        re.IGNORECASE,
    ),
    re.compile(
        r'\b((?:Do\s+not|Never)\s+(?:use|rely\s+on|submit)\s+(?:generative\s+)?AI\b(?:\s+[^.\n;]{1,120})?)',
        re.IGNORECASE,
    ),
    re.compile(
        r'\b((?:generative\s+)?AI\s+(?:tools?\s+|use\s+)?(?:is|are)\s+(?:not\s+(?:permitted|allowed)|'
        r'prohibited|forbidden)(?:\s+[^.\n;]{1,120})?)',
        re.IGNORECASE,
    ),
    re.compile(
        r'\b((?:generative\s+)?AI\s+(?:tools?\s+)?(?:prohibited|forbidden|not\s+permitted|not\s+allowed)'
        r'(?:\s+[^.\n;]{1,120})?)',
        re.IGNORECASE,
    ),
)

_COURSE_AI_PERMISSION_PATTERN = re.compile(
    r'\b((?:generative\s+)?AI\s+(?:tools?\s+)?(?:(?:is|are)\s+)?'
    r'(?:permitted|allowed|restricted)\s+(?:only\s+)?(?:for|to|in)\s+[^.\n;]{2,120})',
    re.IGNORECASE,
)

_CLAUSE_NEGATION_RE = re.compile(
    r'\b(no|not|never|prohibit(?:ed)?|forbid(?:den)?|ban(?:ned)?|disallow(?:ed)?|'
    r'must\s+not|may\s+not|cannot|can\'t|don\'t|do\s+not|without)\b',
    re.IGNORECASE,
)


def _clip_policy_phrase(raw: str) -> str:
    extracted = raw.strip().rstrip('.,;: ')
    if len(extracted) > 180:
        extracted = extracted[:177].rstrip() + '...'
    return extracted


def extract_course_ai_level(policy_text: str | None) -> str | None:
    """Return an explicitly named AI-use level or category from policy text without inferring a taxonomy."""
    if not isinstance(policy_text, str):
        return None
    cleaned = re.sub(r'\s+', ' ', policy_text).strip()
    if not cleaned:
        return None
    for pattern in _COURSE_AI_SCALE_PATTERNS:
        match = pattern.search(cleaned)
        if match:
            extracted = _clip_policy_phrase(match.group(1))
            if extracted:
                return extracted
    clauses = [part.strip() for part in re.split(r'[.;!\n]+', cleaned) if part.strip()]
    for clause in clauses:
        for pattern in _COURSE_AI_PROHIBITION_PATTERNS:
            match = pattern.search(clause)
            if match:
                extracted = _clip_policy_phrase(match.group(1))
                if extracted:
                    return extracted
    for clause in clauses:
        if _CLAUSE_NEGATION_RE.search(clause):
            continue
        match = _COURSE_AI_PERMISSION_PATTERN.search(clause)
        if match:
            extracted = _clip_policy_phrase(match.group(1))
            if extracted:
                return extracted
    return None


def resolve_course_ai_level(project: dict[str, Any]) -> tuple[str | None, str | None]:
    """Extract an explicit AI-use level from Course policy first, then Project policy note."""
    course_policy = str(project.get('course_ai_policy') or '').strip()
    if course_policy:
        level = extract_course_ai_level(course_policy)
        if level is not None:
            return level, 'course'
    project_policy = str(project.get('ai_policy') or '').strip()
    if project_policy:
        level = extract_course_ai_level(project_policy)
        if level is not None:
            return level, 'project'
    return None, None


def compute_target_sha256(payload: dict[str, Any]) -> str:
    """Compute a deterministic SHA-256 fingerprint for binding non-quotation acknowledgments."""
    encoded = json.dumps(payload, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()


_IN_APP_ASSISTANT_PRODUCER = 'in_app_assistant'
_IN_APP_TOOL_ACTION_ENTRY_TYPES: frozenset[str] = _AGENT_CLI_ACTION_ENTRY_TYPES | {'selection_suggested'}


def compute_ai_activity_tallies(entries: Sequence[WorkRecordEntry]) -> dict[str, Any]:
    """Summarize genuine AI assistance and author work separately from assistive technology."""
    agent_cli_entries = [
        e for e in entries
        if e.category == 'ai_assistance'
        and e.entry_type in _AGENT_CLI_ACTION_ENTRY_TYPES
        and e.producer != _IN_APP_ASSISTANT_PRODUCER
    ]
    in_app_tool_entries = [
        e for e in entries
        if e.category == 'ai_assistance'
        and e.entry_type in _IN_APP_TOOL_ACTION_ENTRY_TYPES
        and e.producer == _IN_APP_ASSISTANT_PRODUCER
    ]
    manual_ai_entries = [
        e for e in entries
        if e.category == 'ai_assistance' and e.entry_type == 'manual_ai_entry'
    ]
    policy_refusal_entries = [
        e for e in entries
        if e.entry_type == 'agent_policy_refusal'
    ]
    author_entries = [e for e in entries if e.category == 'author_work']
    read_aloud_entries = [e for e in entries if e.entry_type == 'read_aloud']

    passes = derive_proofreading_passes(entries)
    conv_links = derive_conversation_links(entries)
    attachments = derive_evidence_attachments(entries)
    work_notes = derive_work_notes(entries)
    assistant_chats = derive_assistant_chats(entries)

    linked_conversations = conv_links['linked']
    linked_attachments = attachments['linked']
    external_chat_attachments = [
        item for item in linked_attachments if item.get('kind') == 'external_chat'
    ]
    process_evidence_attachments = [
        item for item in linked_attachments if item.get('kind') == 'process_evidence'
    ]

    manual_tools = sorted({
        str(e.details.get('tool')).strip()
        for e in manual_ai_entries
        if isinstance(e.details, dict)
        and isinstance(e.details.get('tool'), str)
        and str(e.details.get('tool')).strip()
    })

    named_agents_set: set[str] = set()
    for e in agent_cli_entries:
        if e.actor.kind == 'agent' and e.actor.name:
            named_agents_set.add(e.actor.name)
    for p in passes:
        agent_name = str(p.get('agent_name') or '').strip()
        if agent_name:
            named_agents_set.add(agent_name)

    breakdown = {
        'search': sum(1 for e in agent_cli_entries if e.entry_type == 'agent_search'),
        'read': sum(1 for e in agent_cli_entries if e.entry_type == 'agent_read'),
        'selection': sum(1 for e in agent_cli_entries if e.entry_type == 'agent_selection'),
        'citation': sum(1 for e in agent_cli_entries if e.entry_type == 'agent_citation'),
        'action': sum(1 for e in agent_cli_entries if e.entry_type == 'agent_action'),
    }
    in_app_tool_breakdown = {
        'search': sum(1 for e in in_app_tool_entries if e.entry_type == 'agent_search'),
        'read': sum(1 for e in in_app_tool_entries if e.entry_type == 'agent_read'),
        'citation': sum(1 for e in in_app_tool_entries if e.entry_type == 'agent_citation'),
        'selection_suggested': sum(1 for e in in_app_tool_entries if e.entry_type == 'selection_suggested'),
        'other': sum(
            1
            for e in in_app_tool_entries
            if e.entry_type not in ('agent_search', 'agent_read', 'agent_citation', 'selection_suggested')
        ),
    }

    agent_cli_action_count = len(agent_cli_entries)
    in_app_tool_action_count = len(in_app_tool_entries)
    proofread_pass_count = len(passes)
    manual_ai_count = len(manual_ai_entries)
    linked_conversation_count = len(linked_conversations)
    external_chat_attachment_count = len(external_chat_attachments)
    assistant_chat_count = int(assistant_chats['chat_count'])
    assistant_chat_linked_count = int(assistant_chats.get('linked_chat_count') or 0)
    assistant_chat_turn_count = int(assistant_chats['total_turns'])

    has_ai_assistance = bool(
        agent_cli_action_count > 0
        or in_app_tool_action_count > 0
        or proofread_pass_count > 0
        or manual_ai_count > 0
        or linked_conversation_count > 0
        or external_chat_attachment_count > 0
        or assistant_chat_turn_count > 0
    )

    return {
        'agent_cli_action_count': agent_cli_action_count,
        'agent_cli_breakdown': breakdown,
        'in_app_tool_action_count': in_app_tool_action_count,
        'in_app_tool_breakdown': in_app_tool_breakdown,
        'agent_policy_refusal_count': len(policy_refusal_entries),
        'proofread_pass_count': proofread_pass_count,
        'proofread_pass_ids': [str(p.get('pass_id') or '') for p in passes if p.get('pass_id')],
        'manual_ai_count': manual_ai_count,
        'manual_tools': manual_tools,
        'assistant_chat_count': assistant_chat_count,
        'assistant_chat_linked_count': assistant_chat_linked_count,
        'assistant_chat_turn_count': assistant_chat_turn_count,
        'assistant_chat_user_turn_count': int(assistant_chats['user_turn_count']),
        'assistant_chat_assistant_turn_count': int(assistant_chats['assistant_turn_count']),
        'assistant_chat_branch_count': int(assistant_chats['branch_event_count']),
        'assistant_chat_interrupted_or_failed_count': int(assistant_chats['interrupted_or_failed_count']),
        'assistant_chat_ids': [str(c['chat_id']) for c in assistant_chats['chats']],
        'linked_conversation_count': linked_conversation_count,
        'linked_conversation_ids': [
            str(c.get('conversation_id') or '') for c in linked_conversations if c.get('conversation_id')
        ],
        'external_chat_attachment_count': external_chat_attachment_count,
        'external_chat_attachment_ids': [
            str(a.get('attachment_id') or '') for a in external_chat_attachments if a.get('attachment_id')
        ],
        'process_evidence_attachment_count': len(process_evidence_attachments),
        'named_agents': sorted(named_agents_set),
        'author_work_count': len(author_entries),
        'read_aloud_count': len(read_aloud_entries),
        'work_note_confirmed_count': work_notes['counts']['confirmed'],
        'work_note_pending_count': work_notes['counts']['pending'],
        'work_note_dismissed_count': work_notes['counts']['dismissed'],
        'has_ai_assistance': has_ai_assistance,
    }


def _summarize_tool_names(names: Sequence[str], *, max_items: int = 3, max_item_chars: int = 60) -> str:
    cleaned = [
        (n[: max_item_chars - 3].rstrip() + '...') if len(n) > max_item_chars else n
        for n in names
        if n
    ]
    if not cleaned:
        return ''
    if len(cleaned) <= max_items:
        return ', '.join(cleaned)
    extra = len(cleaned) - max_items
    return f'{", ".join(cleaned[:max_items])}, and {extra} more'


def _count_sentences(text: str) -> int:
    parts = [part.strip() for part in re.split(r'(?<=[.!?])\s+', text.strip()) if part.strip()]
    return len(parts)


def build_ai_disclosure_draft(
    *,
    tallies: dict[str, Any],
    proofread_summaries: Sequence[dict[str, Any]],
    course_ai_level: str | None,
    course_ai_level_source: str | None,
    include_assistive_technology_disclosure: bool,
) -> dict[str, Any]:
    """Generate an editable 2-4 sentence AI disclosure draft grounded in recorded activity and policy."""
    has_ai = bool(tallies.get('has_ai_assistance', False))
    agent_cli_count = int(tallies.get('agent_cli_action_count', 0))
    in_app_tool_count = int(tallies.get('in_app_tool_action_count', 0))
    proofread_count = int(tallies.get('proofread_pass_count', 0))
    manual_ai_count = int(tallies.get('manual_ai_count', 0))
    assistant_chat_count = int(tallies.get('assistant_chat_count', 0))
    assistant_chat_linked_count = int(tallies.get('assistant_chat_linked_count', 0))
    assistant_chat_turn_count = int(tallies.get('assistant_chat_turn_count', 0))
    conv_count = int(tallies.get('linked_conversation_count', 0))
    ext_chat_count = int(tallies.get('external_chat_attachment_count', 0))
    named_agents = [str(name) for name in (tallies.get('named_agents') or []) if str(name).strip()]
    manual_tools = [str(name) for name in (tallies.get('manual_tools') or []) if str(name).strip()]

    sentences: list[str] = []

    if not has_ai:
        sentences.append(
            'No generative AI assistance is recorded in the project work record.'
        )
        sentences.append(
            'Quotations and citations were checked locally against the project library and recorded source work.'
        )
    else:
        clauses: list[str] = []
        if agent_cli_count > 0:
            action_word = 'action' if agent_cli_count == 1 else 'actions'
            agent_summary = _summarize_tool_names(named_agents)
            agent_note = f' via {agent_summary}' if agent_summary else ''
            clauses.append(f'{agent_cli_count} Agent CLI {action_word}{agent_note}')
        if proofread_count > 0:
            pass_word = 'pass' if proofread_count == 1 else 'passes'
            total_edits = sum(int(p.get('total_edits', 0)) for p in proofread_summaries)
            adopted = sum(int(p.get('adopted_count', 0)) for p in proofread_summaries)
            rejected = sum(int(p.get('rejected_count', 0)) for p in proofread_summaries)
            rewritten = sum(int(p.get('rewritten_count', 0)) for p in proofread_summaries)
            ambiguous = sum(int(p.get('ambiguous_count', 0)) for p in proofread_summaries)
            if total_edits > 0:
                clauses.append(
                    f'{proofread_count} local proofreading {pass_word} '
                    f'({adopted} adopted, {rejected} rejected, {rewritten} rewritten, {ambiguous} ambiguous)'
                )
            else:
                clauses.append(f'{proofread_count} local proofreading {pass_word} with no proposed edits')
        if manual_ai_count > 0:
            entry_word = 'entry' if manual_ai_count == 1 else 'entries'
            tool_summary = _summarize_tool_names(manual_tools)
            tool_note = f' ({tool_summary})' if tool_summary else ''
            clauses.append(f'{manual_ai_count} attested manual AI {entry_word}{tool_note}')
        if assistant_chat_turn_count > 0:
            chat_word = 'chat' if assistant_chat_count == 1 else 'chats'
            turn_word = 'turn' if assistant_chat_turn_count == 1 else 'turns'
            linked_suffix = (
                f', including {assistant_chat_linked_count} linked after the fact'
                if assistant_chat_linked_count > 0
                else ''
            )
            tool_suffix = (
                f', {in_app_tool_count} library tool {"call" if in_app_tool_count == 1 else "calls"}'
                if in_app_tool_count > 0
                else ''
            )
            clauses.append(
                f'{assistant_chat_count} recorded assistant {chat_word} '
                f'({assistant_chat_turn_count} {turn_word}{linked_suffix}{tool_suffix})'
            )
        elif in_app_tool_count > 0:
            tool_word = 'call' if in_app_tool_count == 1 else 'calls'
            clauses.append(f'{in_app_tool_count} in-app assistant library tool {tool_word}')
        if conv_count > 0:
            conv_word = 'conversation' if conv_count == 1 else 'conversations'
            clauses.append(f'{conv_count} linked agent {conv_word}')
        if ext_chat_count > 0:
            att_word = 'attachment' if ext_chat_count == 1 else 'attachments'
            clauses.append(f'{ext_chat_count} external chat evidence {att_word}')

        sentences.append(
            f"Recorded AI-assisted activity for this project included {'; '.join(clauses)}."
        )
        if assistant_chat_turn_count > 0 or conv_count > 0 or ext_chat_count > 0:
            if assistant_chat_turn_count > 0 and conv_count == 0 and ext_chat_count == 0:
                sentences.append(
                    'Complete project assistant chats (including all branches) are preserved in the project work record.'
                )
            else:
                sentences.append(
                    'Recorded tool actions, proofreading decisions, and linked chat evidence are preserved in the project work record.'
                )
        else:
            sentences.append(
                'Recorded tool actions and proofreading decisions appear in the project work record; no linked chat transcripts or external chat attachments are recorded.'
            )

    if course_ai_level:
        safe_level = course_ai_level.replace('"', "'")
        label = 'course AI policy' if course_ai_level_source == 'course' else 'project AI policy'
        sentences.append(
            f'The {label} notes "{safe_level}" (confirm or edit this wording as needed).'
        )

    if include_assistive_technology_disclosure:
        sentences.append(ASSISTIVE_TECHNOLOGY_DISCLOSURE_SENTENCE)

    draft_text = ' '.join(sentences)
    if len(draft_text) > 3800:
        draft_text = draft_text[:3797].rstrip() + '...'
    return {
        'text': draft_text,
        'sentence_count': _count_sentences(draft_text),
        'has_ai_assistance': has_ai,
        'course_ai_level': course_ai_level,
        'course_ai_level_source': course_ai_level_source,
        'include_assistive_technology_disclosure': bool(include_assistive_technology_disclosure),
    }


def _attach_pre_sub_ack(
    finding: dict[str, Any],
    *,
    target_key: str,
    target_sha256: str,
    acks: Sequence[dict[str, Any]],
) -> None:
    kind = finding['kind']
    active_exact = next(
        (
            a for a in acks
            if a.get('active')
            and a.get('finding_kind') == kind
            and a.get('target_key') == target_key
            and a.get('target_sha256') == target_sha256
        ),
        None,
    )
    if active_exact is not None:
        finding['acknowledged'] = True
        finding['blocking'] = False
        finding['acknowledgment'] = active_exact
        finding['expired_acknowledgment'] = None
        return

    expired = next(
        (
            a for a in acks
            if a.get('active')
            and a.get('target_key') == target_key
            and (
                (a.get('finding_kind') == kind and a.get('target_sha256') != target_sha256)
                or (
                    kind in _FOOTNOTE_PRE_SUB_KINDS
                    and a.get('finding_kind') in _FOOTNOTE_PRE_SUB_KINDS
                    and a.get('finding_kind') != kind
                )
            )
        ),
        None,
    )
    finding['acknowledged'] = False
    finding['acknowledgment'] = None
    if expired is not None:
        finding['expired_acknowledgment'] = {
            **expired,
            'expired_reason': 'underlying_record_or_draft_changed',
        }
    else:
        finding['expired_acknowledgment'] = None


def build_pre_submission_report(
    *,
    project: dict[str, Any],
    draft_info: dict[str, Any],
    quotation_report: dict[str, Any],
    footnote_report: dict[str, Any] | None = None,
    proofread_summaries: Sequence[dict[str, Any]],
    pending_work_notes: Sequence[dict[str, Any]],
    tallies: dict[str, Any],
    linked_conversations: Sequence[dict[str, Any]],
    linked_attachments: Sequence[dict[str, Any]],
    available_conversations_count: int,
    pre_submission_acks: Sequence[dict[str, Any]],
    work_record_enabled: bool,
    work_record_verification: dict[str, Any],
    include_assistive_technology_disclosure: bool,
) -> dict[str, Any]:
    """Assemble the complete severity-ordered, listenable pre-submission check report."""
    course_ai_level, course_ai_level_source = resolve_course_ai_level(project)
    disclosure = build_ai_disclosure_draft(
        tallies=tallies,
        proofread_summaries=proofread_summaries,
        course_ai_level=course_ai_level,
        course_ai_level_source=course_ai_level_source,
        include_assistive_technology_disclosure=include_assistive_technology_disclosure,
    )

    findings: list[dict[str, Any]] = []

    # 1. Quotation & citation-locator issues (body and footnotes)
    q_items = list(quotation_report.get('items') or [])
    for q_item in q_items:
        q_status = str(q_item.get('status') or '')
        if q_status == 'verified':
            continue
        item_id = str(q_item.get('item_id') or '')
        acknowledged = bool(q_item.get('acknowledged'))
        loc = str(q_item.get('draft_location') or 'Draft')
        status_label = _QUOTATION_STATUS_LABELS.get(q_status, q_status)
        issues_list = [str(x) for x in (q_item.get('issues') or []) if str(x).strip()]
        wording_chk = q_item.get('wording_check') if isinstance(q_item.get('wording_check'), dict) else {}
        locator_chk = q_item.get('locator_check') if isinstance(q_item.get('locator_check'), dict) else {}
        quoted_in = q_item.get('quoted_in') if isinstance(q_item.get('quoted_in'), dict) else {}
        detail_parts: list[str] = []
        if q_status == 'not_in_library':
            detail_parts.append(f'No matching source passage was found in the library for {loc}.')
        else:
            if quoted_in.get('is_embedded') and quoted_in.get('recommended_citation'):
                detail_parts.append(f"Embedded quotation ({quoted_in['recommended_citation']}).")
            if locator_chk.get('reason') and not locator_chk.get('matched', True):
                detail_parts.append(str(locator_chk['reason']))
            if wording_chk.get('diff_summary') and not wording_chk.get('exact', True):
                detail_parts.append(str(wording_chk['diff_summary']))
        summary_msg = ' '.join(detail_parts).strip() or (
            f'{status_label} reported at {loc}.' if not issues_list else f'{status_label} ({", ".join(issues_list)}) at {loc}.'
        )
        src_match = q_item.get('source_match') if isinstance(q_item.get('source_match'), dict) else {}
        findings.append({
            'finding_id': f'q_{item_id}',
            'section': 'quotations',
            'kind': q_status,
            'severity': _SEVERITY_LEVEL.get(q_status, 'medium'),
            'severity_rank': _finding_severity_rank(q_status),
            'blocking': not acknowledged,
            'acknowledged': acknowledged,
            'acknowledgment': q_item.get('acknowledgment'),
            'expired_acknowledgment': q_item.get('expired_acknowledgment'),
            'title': f'Quotation issue ({status_label}) — {loc}',
            'summary': summary_msg,
            'remediation': [
                'Fix the quotation or citation locator in the draft and re-run the check.',
                'Or acknowledge this discrepancy with a recorded reason (expires automatically if the quote or locator changes).',
            ],
            'remediation_kind': 'quotation',
            'target': {
                'item_id': item_id,
                'draft_location': loc,
                'quote_text': str(q_item.get('quote_text') or ''),
                'quote_sha256': str(q_item.get('quote_sha256') or ''),
                'cited_locator': str(q_item.get('cited_locator_display') or ''),
                'citation_text': str(q_item.get('citation_text') or ''),
                'locator_sha256': str(q_item.get('locator_sha256') or ''),
                'issue_status': q_status,
                'source_work_id': str(src_match.get('work_id') or ''),
                'source_passage_id': str(src_match.get('passage_id') or ''),
            },
        })

    if quotation_report.get('truncated'):
        found_total = int(quotation_report.get('total_quotations_found', 0))
        checked_total = int(quotation_report.get('total_quotations', 0))
        findings.append({
            'finding_id': 'q_coverage_truncated',
            'section': 'quotations',
            'kind': 'quotation_coverage_truncated',
            'severity': 'warning',
            'severity_rank': _finding_severity_rank('quotation_coverage_truncated'),
            'blocking': False,
            'acknowledged': False,
            'acknowledgment': None,
            'expired_acknowledgment': None,
            'title': 'Partial quotation coverage',
            'summary': (
                f'Draft contains {found_total} quotations; only the first {checked_total} were checked.'
            ),
            'remediation': ['Split or check the remaining draft sections separately.'],
            'remediation_kind': 'info',
            'blocks_when_open': False,
            'target': {},
        })

    # 1b. Footnote & endnote bibliographic-fact check findings
    normalized_fn_report: dict[str, Any] = (
        dict(footnote_report)
        if isinstance(footnote_report, dict)
        else {
            'project_id': str(project['id']),
            'draft_name': str(draft_info.get('filename') or 'Draft'),
            'total_notes': 0,
            'total_notes_found': 0,
            'skipped_non_citation_count': 0,
            'truncated': False,
            'max_footnote_items': 500,
            'receipts_unavailable': False,
            'by_status': {
                'mismatch': 0,
                'uncertain_match': 0,
                'not_in_library': 0,
                'matched_unverified': 0,
                'matched_verified': 0,
            },
            'open_mismatches_count': 0,
            'uncertain_count': 0,
            'not_in_library_count': 0,
            'matched_verified_count': 0,
            'matched_unverified_count': 0,
            'acknowledged_count': 0,
            'expired_acknowledgment_count': 0,
            'items': [],
        }
    )
    fn_items = list(normalized_fn_report.get('items') or [])
    for fn_item in fn_items:
        fn_status = str(fn_item.get('status') or '')
        if fn_status in ('matched_verified', 'matched_unverified'):
            continue
        fn_kind = str(fn_item.get('finding_kind') or '')
        if fn_kind not in _FOOTNOTE_PRE_SUB_KINDS:
            continue
        fn_item_id = str(fn_item.get('item_id') or '')
        note_label = str(fn_item.get('note_label') or 'Footnote')
        target_key = str(fn_item.get('target_key') or f'footnote:{fn_item_id}')
        target_sha = str(fn_item.get('target_sha256') or '')
        summary_msg = str(fn_item.get('summary') or '')
        meta_ver = str(fn_item.get('metadata_verification') or 'not_applicable')
        meta_ver_label = str(fn_item.get('metadata_verification_label') or '')
        blocks_when_open = fn_kind == 'footnote_fact_mismatch'

        if fn_kind == 'footnote_fact_mismatch':
            title = f'Footnote bibliographic mismatch — {note_label}'
            remediation = [
                'Update the footnote author, title, year, or edition in your draft (or verify/update the library record) and re-run.',
                'Or acknowledge this finding with a recorded reason (expires automatically if the note or recorded library metadata changes).',
            ]
        elif fn_kind == 'footnote_match_uncertain':
            title = f'Footnote source match uncertain — {note_label}'
            remediation = [
                'Check which library copy this note cites (uncertain matches are reported as uncertain, not as errors).',
                'Or acknowledge with a recorded reason.',
            ]
        else:
            title = f'Footnote not checked (not in your library) — {note_label}'
            remediation = [
                'Verify this outside source directly; notes citing sources outside your library are reported as not checked, never as passing.',
                'Optionally acknowledge with a recorded reason once checked.',
            ]

        fn_src = fn_item.get('source_match') if isinstance(fn_item.get('source_match'), dict) else {}
        fn_finding: dict[str, Any] = {
            'finding_id': f'fn_{fn_item_id}',
            'section': 'footnotes',
            'kind': fn_kind,
            'severity': _SEVERITY_LEVEL.get(fn_kind, 'info'),
            'severity_rank': _finding_severity_rank(fn_kind),
            'blocking': blocks_when_open,
            'blocks_when_open': blocks_when_open,
            'acknowledged': False,
            'acknowledgment': None,
            'expired_acknowledgment': None,
            'title': title,
            'summary': summary_msg,
            'remediation': remediation,
            'remediation_kind': 'acknowledge_only',
            'metadata_verification': meta_ver,
            'metadata_verification_label': meta_ver_label,
            'target': {
                'item_id': fn_item_id,
                'note_type': str(fn_item.get('note_type') or 'footnote'),
                'note_id': str(fn_item.get('note_id') or ''),
                'note_label': note_label,
                'note_text': str(fn_item.get('note_text') or ''),
                'status': fn_status,
                'status_label': str(fn_item.get('status_label') or ''),
                'match_method': str(fn_item.get('match_method') or ''),
                'match_method_label': str(fn_item.get('match_method_label') or ''),
                'metadata_verification': meta_ver,
                'metadata_verification_label': meta_ver_label,
                'mismatched_fields': list(fn_item.get('mismatched_fields') or []),
                'field_comparisons': list(fn_item.get('field_comparisons') or []),
                'candidates': list(fn_item.get('candidates') or []),
                'source_work_id': str(fn_src.get('work_id') or ''),
                'source_work_title': str(fn_src.get('work_title') or ''),
                'finding_kind': fn_kind,
                'target_key': target_key,
                'target_sha256': target_sha,
            },
        }
        _attach_pre_sub_ack(
            fn_finding,
            target_key=target_key,
            target_sha256=target_sha,
            acks=pre_submission_acks,
        )
        findings.append(fn_finding)

    if normalized_fn_report.get('truncated'):
        fn_found_total = int(normalized_fn_report.get('total_notes_found', 0))
        fn_checked_total = int(normalized_fn_report.get('total_notes', 0))
        findings.append({
            'finding_id': 'fn_coverage_truncated',
            'section': 'footnotes',
            'kind': 'footnote_coverage_truncated',
            'severity': 'warning',
            'severity_rank': _finding_severity_rank('footnote_coverage_truncated'),
            'blocking': False,
            'blocks_when_open': False,
            'acknowledged': False,
            'acknowledgment': None,
            'expired_acknowledgment': None,
            'title': 'Partial footnote coverage',
            'summary': (
                f'Draft contains {fn_found_total} citation footnotes/endnotes; only the first {fn_checked_total} were checked.'
            ),
            'remediation': ['Split or check the remaining draft sections separately.'],
            'remediation_kind': 'info',
            'target': {},
        })

    # 2. Reconciled proofreading pass outcomes
    for pr in proofread_summaries:
        pass_id = str(pr.get('pass_id') or '')
        if pr.get('incomplete_batch'):
            target_key = f'pass:{pass_id}:incomplete'
            target_sha = compute_target_sha256({
                'pass_id': pass_id,
                'incomplete_batch': True,
                'total_edits': int(pr.get('total_edits', 0)),
                'comment_count': int(pr.get('comment_count', 0)),
            })
            finding: dict[str, Any] = {
                'finding_id': f'pr_incomplete_{pass_id}',
                'section': 'proofreading',
                'kind': 'proofread_incomplete_batch',
                'severity': 'high',
                'severity_rank': _finding_severity_rank('proofread_incomplete_batch'),
                'blocking': True,
                'acknowledged': False,
                'acknowledgment': None,
                'expired_acknowledgment': None,
                'title': f'Incomplete proofreading pass ({pass_id})',
                'summary': f'Proofreading pass {pass_id} has an interrupted write and could not be reconciled.',
                'remediation': [
                    'Re-record the proofreading pass cleanly or acknowledge with a recorded reason.',
                ],
                'remediation_kind': 'acknowledge_only',
                'target': {
                    'pass_id': pass_id,
                    'finding_kind': 'proofread_incomplete_batch',
                    'target_key': target_key,
                    'target_sha256': target_sha,
                },
            }
            _attach_pre_sub_ack(
                finding,
                target_key=target_key,
                target_sha256=target_sha,
                acks=pre_submission_acks,
            )
            findings.append(finding)
            continue

        if pr.get('missing_snapshot'):
            target_key = f'pass:{pass_id}:missing_snapshot'
            target_sha = compute_target_sha256({
                'pass_id': pass_id,
                'snapshot_id': str(pr.get('snapshot_id') or ''),
                'error': str(pr.get('error') or ''),
            })
            finding = {
                'finding_id': f'pr_snapshot_{pass_id}',
                'section': 'proofreading',
                'kind': 'proofread_missing_snapshot',
                'severity': 'high',
                'severity_rank': _finding_severity_rank('proofread_missing_snapshot'),
                'blocking': True,
                'acknowledged': False,
                'acknowledgment': None,
                'expired_acknowledgment': None,
                'title': f'Proofreading snapshot unavailable ({pass_id})',
                'summary': str(pr.get('error') or f'Baseline snapshot for proofreading pass {pass_id} could not be read.'),
                'remediation': [
                    'Verify the work record snapshot archive or acknowledge with a recorded reason.',
                ],
                'remediation_kind': 'acknowledge_only',
                'target': {
                    'pass_id': pass_id,
                    'finding_kind': 'proofread_missing_snapshot',
                    'target_key': target_key,
                    'target_sha256': target_sha,
                },
            }
            _attach_pre_sub_ack(
                finding,
                target_key=target_key,
                target_sha256=target_sha,
                acks=pre_submission_acks,
            )
            findings.append(finding)
            continue

        outcomes = list(pr.get('outcomes') or [])
        for outcome in outcomes:
            if outcome.get('classification') != 'ambiguous' or outcome.get('confirmed'):
                continue
            edit_id = str(outcome.get('edit_id') or '')
            target_key = f'pass:{pass_id}:edit:{edit_id}'
            target_sha = compute_target_sha256({
                'pass_id': pass_id,
                'edit_id': edit_id,
                'classification': 'ambiguous',
                'reason': str(outcome.get('reason') or ''),
                'before': str(outcome.get('before') or ''),
                'after': str(outcome.get('after') or ''),
                'observed_text': outcome.get('observed_text'),
            })
            finding = {
                'finding_id': f'pr_ambig_{pass_id}_{edit_id}',
                'section': 'proofreading',
                'kind': 'proofread_ambiguous_edit',
                'severity': 'medium',
                'severity_rank': _finding_severity_rank('proofread_ambiguous_edit'),
                'blocking': True,
                'acknowledged': False,
                'acknowledgment': None,
                'expired_acknowledgment': None,
                'title': f'Ambiguous proofreading outcome ({pass_id}, {edit_id})',
                'summary': (
                    f'Proposed {outcome.get("category", "mechanics")} edit {edit_id} '
                    f'(“{outcome.get("before", "")}” → “{outcome.get("after", "")}”) '
                    f'is ambiguous in the current draft ({outcome.get("reason", "needs confirmation")}).'
                ),
                'remediation': [
                    'Confirm whether you adopted, rejected, or rewrote this suggestion.',
                    'Or acknowledge with a recorded reason.',
                ],
                'remediation_kind': 'proofread_confirm',
                'target': {
                    'pass_id': pass_id,
                    'edit_id': edit_id,
                    'before': str(outcome.get('before') or ''),
                    'after': str(outcome.get('after') or ''),
                    'category': str(outcome.get('category') or ''),
                    'reason': str(outcome.get('reason') or ''),
                    'finding_kind': 'proofread_ambiguous_edit',
                    'target_key': target_key,
                    'target_sha256': target_sha,
                },
            }
            _attach_pre_sub_ack(
                finding,
                target_key=target_key,
                target_sha256=target_sha,
                acks=pre_submission_acks,
            )
            findings.append(finding)

        if pr.get('latest_reconciliation_provisional') and int(pr.get('ambiguous_count', 0)) == 0 and int(pr.get('total_edits', 0)) > 0:
            findings.append({
                'finding_id': f'pr_prov_{pass_id}',
                'section': 'proofreading',
                'kind': 'proofread_provisional_observation',
                'severity': 'info',
                'severity_rank': _finding_severity_rank('proofread_provisional_observation'),
                'blocking': False,
                'acknowledged': False,
                'acknowledgment': None,
                'expired_acknowledgment': None,
                'title': f'Provisional proofreading reconciliation ({pass_id})',
                'summary': (
                    f'Pass {pass_id} was reconciled provisionally by an agent; you can confirm editorial decisions on the Proofreading panel.'
                ),
                'remediation': ['Confirm editorial decisions in the Proofreading section if desired.'],
                'remediation_kind': 'info',
                'target': {'pass_id': pass_id},
            })

    # 3. Unconfirmed agent-dictated Work notes
    for note in pending_work_notes:
        note_id = str(note.get('note_id') or '')
        note_cat = str(note.get('note_category_label') or note.get('note_category') or 'Work note')
        note_date = str(note.get('note_date') or '')
        actor_obj = note.get('created_by') if isinstance(note.get('created_by'), dict) else {}
        actor_name = str(actor_obj.get('name') or 'Agent')
        note_text = str(note.get('text') or '')
        preview = note_text[:140] + ('...' if len(note_text) > 140 else '')
        findings.append({
            'finding_id': f'wn_{note_id}',
            'section': 'work_notes',
            'kind': 'pending_work_note',
            'severity': 'medium',
            'severity_rank': _finding_severity_rank('pending_work_note'),
            'blocking': True,
            'acknowledged': False,
            'acknowledgment': None,
            'expired_acknowledgment': None,
            'title': f'Unconfirmed agent-dictated Work note ({note_cat}, {note_date})',
            'summary': f'Dictated by {actor_name}: “{preview}” — pending author confirmation.',
            'remediation': [
                'Confirm as your own work, edit and confirm, or dismiss this provisional Work note.',
            ],
            'remediation_kind': 'work_note',
            'target': {
                'note_id': note_id,
                'note_date': note_date,
                'note_category': str(note.get('note_category') or ''),
                'source': str(note.get('source') or ''),
                'text': note_text,
                'dictated_by': actor_name,
            },
        })

    # 4. Record-completeness reminders (whether external agent chats or Evidence attachments are linked)
    agent_cli_count = int(tallies.get('agent_cli_action_count', 0))
    proofread_count = int(tallies.get('proofread_pass_count', 0))
    external_proofread_count = sum(
        1 for p in proofread_summaries
        if str(p.get('producer') or '') != 'reading_room_studio_ai'
    ) if proofread_summaries else proofread_count
    linked_conv_count = int(tallies.get('linked_conversation_count', 0))
    ext_chat_count = int(tallies.get('external_chat_attachment_count', 0))

    if (agent_cli_count > 0 or external_proofread_count > 0) and linked_conv_count == 0 and ext_chat_count == 0:
        target_key = 'record:missing_ai_chat_evidence'
        target_sha = compute_target_sha256({
            'agent_cli_action_count': agent_cli_count,
            'proofread_pass_ids': list(tallies.get('proofread_pass_ids') or []),
            'linked_conversation_ids': list(tallies.get('linked_conversation_ids') or []),
            'external_chat_attachment_ids': list(tallies.get('external_chat_attachment_ids') or []),
            'manual_ai_count': int(tallies.get('manual_ai_count', 0)),
        })
        avail_hint = (
            f' ({available_conversations_count} archived conversation(s) in the library are unlinked.)'
            if available_conversations_count > 0
            else ''
        )
        finding = {
            'finding_id': 'rec_missing_ai_chat_evidence',
            'section': 'record_completeness',
            'kind': 'missing_ai_chat_evidence',
            'severity': 'warning',
            'severity_rank': _finding_severity_rank('missing_ai_chat_evidence'),
            'blocking': True,
            'acknowledged': False,
            'acknowledgment': None,
            'expired_acknowledgment': None,
            'title': 'No linked agent conversation or external chat evidence',
            'summary': (
                f'Recorded {agent_cli_count} Agent CLI action(s) and {proofread_count} proofreading pass(es), '
                f'but no agent conversation or external chat Evidence attachment is linked to this project.{avail_hint}'
            ),
            'remediation': [
                'Import or link an agent conversation or attach an external chat Evidence attachment and re-run.',
                'Or acknowledge this reminder with a recorded reason.',
            ],
            'remediation_kind': 'record_completeness',
            'target': {
                'finding_kind': 'missing_ai_chat_evidence',
                'target_key': target_key,
                'target_sha256': target_sha,
                'agent_cli_action_count': agent_cli_count,
                'proofread_pass_count': proofread_count,
                'available_conversations_count': available_conversations_count,
            },
        }
        _attach_pre_sub_ack(
            finding,
            target_key=target_key,
            target_sha256=target_sha,
            acks=pre_submission_acks,
        )
        findings.append(finding)

    # Sort worst-first deterministically
    findings.sort(key=lambda item: (int(item['severity_rank']), str(item['finding_id'])))

    blocking_count = sum(1 for item in findings if item['blocking'])
    acknowledged_count = sum(1 for item in findings if item['acknowledged'])
    expired_acknowledgment_count = sum(
        1 for item in findings if item.get('expired_acknowledgment') is not None
    )
    pending_work_note_count = len(pending_work_notes)
    ready = blocking_count == 0 and pending_work_note_count == 0

    open_quotation_discrepancies = int(quotation_report.get('open_discrepancies_count', 0))
    total_quotations = int(quotation_report.get('total_quotations', 0))
    total_footnotes = int(normalized_fn_report.get('total_notes', 0))
    fn_open_mismatches = sum(
        1 for item in findings
        if item.get('kind') == 'footnote_fact_mismatch' and not item.get('acknowledged')
    )
    fn_uncertain_open = sum(
        1 for item in findings
        if item.get('kind') == 'footnote_match_uncertain' and not item.get('acknowledged')
    )
    fn_not_in_library_count = int(normalized_fn_report.get('not_in_library_count', 0))
    fn_matched_verified = int(normalized_fn_report.get('matched_verified_count', 0))
    fn_matched_unverified = int(normalized_fn_report.get('matched_unverified_count', 0))
    fn_acknowledged = sum(
        1 for item in findings
        if item.get('section') == 'footnotes' and item.get('acknowledged')
    )

    if ready:
        soft_gate_notice = (
            'Ready (soft gate): no unacknowledged blocking findings or unconfirmed agent-dictated '
            'Work notes remain. Exporting and submission are never blocked.'
        )
    else:
        soft_gate_notice = (
            f'Review recommended (soft gate): {blocking_count} unacknowledged blocking '
            f'{"item remains" if blocking_count == 1 else "items remain"}. Exporting and submission are never blocked.'
        )

    disc_word = 'discrepancy' if open_quotation_discrepancies == 1 else 'discrepancies'
    fn_mismatch_word = 'mismatch' if fn_open_mismatches == 1 else 'mismatches'
    spoken_parts: list[str] = [
        f'Ready-to-submit check for {draft_info["filename"]}: {"Ready" if ready else "Review recommended"} (soft gate; never blocks submission).',
        f'Quotations: {total_quotations} checked, {open_quotation_discrepancies} open {disc_word}.',
    ]
    if total_footnotes > 0:
        spoken_parts.append(
            f'Footnotes: {total_footnotes} checked, {fn_open_mismatches} open bibliographic {fn_mismatch_word}, '
            f'{fn_uncertain_open} uncertain, {fn_not_in_library_count} not in library.'
        )
    if proofread_summaries:
        pr_adopted = sum(int(p.get('adopted_count', 0)) for p in proofread_summaries)
        pr_rejected = sum(int(p.get('rejected_count', 0)) for p in proofread_summaries)
        pr_rewritten = sum(int(p.get('rewritten_count', 0)) for p in proofread_summaries)
        pr_ambig = sum(int(p.get('ambiguous_count', 0)) for p in proofread_summaries)
        spoken_parts.append(
            f'Proofreading: {len(proofread_summaries)} pass(es) reconciled '
            f'({pr_adopted} adopted, {pr_rejected} rejected, {pr_rewritten} rewritten, {pr_ambig} ambiguous).'
        )
    else:
        spoken_parts.append('Proofreading: no proofreading passes recorded.')
    if pending_work_note_count > 0:
        note_word = 'Work note' if pending_work_note_count == 1 else 'Work notes'
        spoken_parts.append(f'Work notes: {pending_work_note_count} unconfirmed agent-dictated {note_word} pending.')
    else:
        spoken_parts.append('Work notes: no pending agent-dictated Work notes.')
    if tallies.get('has_ai_assistance'):
        spoken_parts.append(
            f'Record completeness: {agent_cli_count} Agent CLI action(s), {linked_conv_count} linked conversation(s), '
            f'{ext_chat_count} external chat attachment(s).'
        )
    else:
        spoken_parts.append('AI disclosure: no generative AI assistance recorded.')

    return {
        'project_id': str(project['id']),
        'project_title': str(project.get('title') or project['id']),
        'draft': {
            'filename': str(draft_info['filename']),
            'format': str(draft_info['format']),
            'sha256': str(draft_info['sha256']),
            'byte_size': int(draft_info['byte_size']),
        },
        'ready': ready,
        'ready_status': 'ready' if ready else 'needs_review',
        'soft_gate': True,
        'blocks_submission': False,
        'soft_gate_notice': soft_gate_notice,
        'severity_order': list(PRE_SUBMISSION_SEVERITY_ORDER),
        'severity_labels': dict(_SEVERITY_LABELS),
        'counts': {
            'total_findings': len(findings),
            'blocking_count': blocking_count,
            'acknowledged_count': acknowledged_count,
            'expired_acknowledgment_count': expired_acknowledgment_count,
            'total_quotations': total_quotations,
            'quotation_open_discrepancies': open_quotation_discrepancies,
            'quotation_acknowledged': int(quotation_report.get('acknowledged_count', 0)),
            'total_footnotes': total_footnotes,
            'footnote_open_mismatches': fn_open_mismatches,
            'footnote_uncertain_count': fn_uncertain_open,
            'footnote_not_in_library_count': fn_not_in_library_count,
            'footnote_matched_verified_count': fn_matched_verified,
            'footnote_matched_unverified_count': fn_matched_unverified,
            'footnote_acknowledged': fn_acknowledged,
            'proofread_pass_count': len(proofread_summaries),
            'pending_work_note_count': pending_work_note_count,
            'agent_cli_action_count': agent_cli_count,
            'manual_ai_count': int(tallies.get('manual_ai_count', 0)),
            'linked_conversation_count': linked_conv_count,
            'external_chat_attachment_count': ext_chat_count,
            'process_evidence_attachment_count': int(tallies.get('process_evidence_attachment_count', 0)),
            'read_aloud_count': int(tallies.get('read_aloud_count', 0)),
        },
        'findings': findings,
        'sections': {
            'quotations': quotation_report,
            'footnotes': normalized_fn_report,
            'proofreading': {
                'pass_count': len(proofread_summaries),
                'passes': list(proofread_summaries),
            },
            'work_notes': {
                'pending_count': pending_work_note_count,
                'pending': list(pending_work_notes),
                'confirmed_count': int(tallies.get('work_note_confirmed_count', 0)),
                'dismissed_count': int(tallies.get('work_note_dismissed_count', 0)),
            },
            'record_completeness': {
                'work_record_enabled': bool(work_record_enabled),
                'verification': dict(work_record_verification),
                'agent_cli_action_count': agent_cli_count,
                'agent_cli_breakdown': dict(tallies.get('agent_cli_breakdown') or {}),
                'agent_policy_refusal_count': int(tallies.get('agent_policy_refusal_count', 0)),
                'proofread_pass_count': proofread_count,
                'manual_ai_count': int(tallies.get('manual_ai_count', 0)),
                'manual_tools': list(tallies.get('manual_tools') or []),
                'named_agents': list(tallies.get('named_agents') or []),
                'linked_conversation_count': linked_conv_count,
                'linked_conversations': [
                    {
                        'conversation_id': str(c.get('conversation_id') or ''),
                        'title': str(c.get('title') or ''),
                        'format': str(c.get('format') or ''),
                    }
                    for c in linked_conversations
                ],
                'external_chat_attachment_count': ext_chat_count,
                'process_evidence_attachment_count': int(tallies.get('process_evidence_attachment_count', 0)),
                'linked_attachments': [
                    {
                        'attachment_id': str(a.get('attachment_id') or ''),
                        'kind': str(a.get('kind') or ''),
                        'source_label': str(a.get('source_label') or ''),
                    }
                    for a in linked_attachments
                ],
                'available_conversations_count': available_conversations_count,
                'has_ai_assistance': bool(tallies.get('has_ai_assistance', False)),
                'read_aloud_count': int(tallies.get('read_aloud_count', 0)),
            },
        },
        'disclosure_draft': disclosure,
        'spoken_summary': ' '.join(spoken_parts),
    }


def format_pre_submission_text(report: dict[str, Any]) -> str:
    """Format a pre-submission check report into an accessible, listenable plain-text report."""
    draft = report.get('draft') if isinstance(report.get('draft'), dict) else {}
    counts = report.get('counts') if isinstance(report.get('counts'), dict) else {}
    disclosure = report.get('disclosure_draft') if isinstance(report.get('disclosure_draft'), dict) else {}

    lines: list[str] = [
        f"Ready-to-submit check: {report.get('project_title', report.get('project_id', 'Project'))} — {draft.get('filename', 'Draft')}",
        str(report.get('soft_gate_notice') or ''),
        (
            f"Summary: {counts.get('blocking_count', 0)} blocking, "
            f"{counts.get('acknowledged_count', 0)} acknowledged, "
            f"{counts.get('total_quotations', 0)} quotation(s) checked, "
            f"{counts.get('total_footnotes', 0)} footnote(s) checked "
            f"({counts.get('footnote_open_mismatches', 0)} mismatch(es), "
            f"{counts.get('footnote_not_in_library_count', 0)} not in library), "
            f"{counts.get('proofread_pass_count', 0)} proofreading pass(es), "
            f"{counts.get('pending_work_note_count', 0)} pending Work note(s), "
            f"{counts.get('agent_cli_action_count', 0)} Agent CLI action(s)."
        ),
    ]

    findings = report.get('findings') or []
    lines.append('')
    lines.append('Findings (ordered by severity):')
    if not findings:
        lines.append('  None — no discrepancies, ambiguous edits, pending Work notes, or completeness gaps flagged.')
    else:
        for idx, item in enumerate(findings, 1):
            sev = str(item.get('severity') or 'info').upper()
            ack_tag = ' [Acknowledged]' if item.get('acknowledged') else ''
            lines.append(f"  {idx}. [{sev}{ack_tag}] {item.get('title', '')}")
            lines.append(f"     {item.get('summary', '')}")
            if item.get('acknowledged') and isinstance(item.get('acknowledgment'), dict):
                lines.append(f"     Reason: {item['acknowledgment'].get('reason', '')}")
            elif item.get('remediation'):
                lines.append(f"     Remediation: {' '.join(item['remediation'])}")
            if isinstance(item.get('expired_acknowledgment'), dict):
                lines.append('     Note: Prior acknowledgment expired because the draft or record changed.')

    lines.append('')
    lines.append('AI disclosure draft (editable):')
    lines.append(f"  {disclosure.get('text', '')}")
    if disclosure.get('course_ai_level'):
        lines.append(f"  Course policy AI-use wording echoed: {disclosure['course_ai_level']} (confirm or edit)")
    return '\n'.join(lines)


__all__ = [
    'build_ai_disclosure_draft',
    'build_pre_submission_report',
    'compute_ai_activity_tallies',
    'compute_target_sha256',
    'extract_course_ai_level',
    'format_pre_submission_text',
    'resolve_course_ai_level',
]
