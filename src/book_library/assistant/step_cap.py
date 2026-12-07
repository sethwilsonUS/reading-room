"""Configurable per-question tool-step cap service for the in-app AI assistant.

Limits how many tool-calling steps the assistant may execute for a single
question before stopping and returning a typed ``ask_to_continue`` result so
the user stays in control of both run length and API spend.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Literal

from ..storage import now

DEFAULT_TOOL_STEP_CAP = 8
MIN_TOOL_STEP_CAP = 1
MAX_TOOL_STEP_CAP = 20
MAX_TOTAL_STEPS_PER_QUESTION = 100

StepCapStatus = Literal['allow', 'ask_to_continue']
StepLoopStatus = Literal['completed', 'ask_to_continue']


def validate_tool_step_cap(raw: Any, *, field_label: str = 'Tool-step cap') -> int:
    """Validate a per-question tool-step limit within safe bounds (1–20)."""
    if type(raw) is not int:
        raise ValueError(
            f'{field_label} must be a whole number between {MIN_TOOL_STEP_CAP} and {MAX_TOOL_STEP_CAP}.'
        )
    if not MIN_TOOL_STEP_CAP <= raw <= MAX_TOOL_STEP_CAP:
        raise ValueError(
            f'{field_label} must be between {MIN_TOOL_STEP_CAP} and {MAX_TOOL_STEP_CAP} steps per question.'
        )
    return raw


def parse_tool_step_cap_text(raw: Any, *, field_label: str = 'Tool-step cap') -> int:
    """Parse an integer or text input (from CLI or web form) into a validated step cap."""
    if type(raw) is int:
        return validate_tool_step_cap(raw, field_label=field_label)
    if isinstance(raw, str):
        cleaned = raw.strip()
        if not cleaned or len(cleaned) > 4 or not cleaned.isascii() or not cleaned.isdigit():
            raise ValueError(
                f'{field_label} must be a whole number between {MIN_TOOL_STEP_CAP} and {MAX_TOOL_STEP_CAP}.'
            )
        return validate_tool_step_cap(int(cleaned), field_label=field_label)
    raise ValueError(
        f'{field_label} must be a whole number between {MIN_TOOL_STEP_CAP} and {MAX_TOOL_STEP_CAP}.'
    )


def _validate_step_text(raw: Any, field: str, *, max_len: int = 500, allow_empty: bool = False) -> str:
    if not isinstance(raw, str) or len(raw) > max_len:
        raise ValueError(f'Step record {field!r} must be text of at most {max_len} characters.')
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise ValueError(f'Step record {field!r} contains unsupported control characters.')
    try:
        raw.encode('utf-8')
    except UnicodeEncodeError as exc:
        raise ValueError(f'Step record {field!r} contains invalid Unicode.') from exc
    cleaned = raw.strip()
    if not allow_empty and not cleaned:
        raise ValueError(f'Step record {field!r} must not be empty.')
    return cleaned


@dataclass(frozen=True)
class ToolStepRecord:
    """Immutable record of one completed tool-calling step for a question."""

    step_number: int
    tool_name: str
    summary: str = ''
    recorded_at: str = ''

    def __post_init__(self) -> None:
        if type(self.step_number) is not int or self.step_number < 1:
            raise ValueError('ToolStepRecord.step_number must be a positive integer.')
        object.__setattr__(self, 'tool_name', _validate_step_text(self.tool_name, 'tool_name', max_len=128))
        object.__setattr__(
            self,
            'summary',
            _validate_step_text(self.summary, 'summary', max_len=500, allow_empty=True),
        )
        if self.recorded_at:
            object.__setattr__(
                self,
                'recorded_at',
                _validate_step_text(self.recorded_at, 'recorded_at', max_len=64),
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            'step_number': self.step_number,
            'tool_name': self.tool_name,
            'summary': self.summary,
            'recorded_at': self.recorded_at,
        }

    @classmethod
    def from_dict(cls, raw: Any) -> ToolStepRecord:
        if not isinstance(raw, dict):
            raise ValueError('Tool step record must be a JSON object.')
        return cls(
            step_number=raw.get('step_number'),  # type: ignore[arg-type]
            tool_name=raw.get('tool_name'),  # type: ignore[arg-type]
            summary=raw.get('summary', ''),
            recorded_at=raw.get('recorded_at', ''),
        )


@dataclass(frozen=True)
class StepCapDecision:
    """Typed decision returned when checking or advancing a tool-step cap."""

    status: StepCapStatus
    steps_taken: int
    step_limit: int
    active_ceiling: int
    remaining_steps: int
    continuation_round: int
    next_step_number: int
    prompt_message: str | None = None
    can_continue: bool = True
    hard_limit: int = MAX_TOTAL_STEPS_PER_QUESTION

    @property
    def allowed(self) -> bool:
        return self.status == 'allow'

    @property
    def ask_to_continue(self) -> bool:
        return self.status == 'ask_to_continue'

    def to_dict(self) -> dict[str, Any]:
        return {
            'status': self.status,
            'ask_to_continue': self.ask_to_continue,
            'steps_taken': self.steps_taken,
            'step_limit': self.step_limit,
            'active_ceiling': self.active_ceiling,
            'remaining_steps': self.remaining_steps,
            'continuation_round': self.continuation_round,
            'next_step_number': self.next_step_number,
            'prompt_message': self.prompt_message,
            'can_continue': self.can_continue,
            'hard_limit': self.hard_limit,
        }


@dataclass(frozen=True)
class StepCapLoopResult:
    """Typed outcome of running a tool-calling loop under a :class:`ToolStepCap`."""

    status: StepLoopStatus
    steps_taken: int
    step_limit: int
    decision: StepCapDecision
    history: tuple[ToolStepRecord, ...] = ()
    result: Any = None

    @property
    def ask_to_continue(self) -> bool:
        return self.status == 'ask_to_continue'

    def to_dict(self) -> dict[str, Any]:
        return {
            'status': self.status,
            'ask_to_continue': self.ask_to_continue,
            'steps_taken': self.steps_taken,
            'step_limit': self.step_limit,
            'decision': self.decision.to_dict(),
            'history': [item.to_dict() for item in self.history],
        }


class ToolStepCap:
    """Per-question tool-step tracker with explicit user continuation support."""

    def __init__(
        self,
        max_steps: int = DEFAULT_TOOL_STEP_CAP,
        *,
        hard_limit: int = MAX_TOTAL_STEPS_PER_QUESTION,
        steps_taken: int = 0,
        active_ceiling: int | None = None,
        continuation_round: int = 0,
        history: tuple[ToolStepRecord, ...] | list[ToolStepRecord] = (),
    ) -> None:
        self._step_limit = validate_tool_step_cap(max_steps)
        if type(hard_limit) is not int or not self._step_limit <= hard_limit <= MAX_TOTAL_STEPS_PER_QUESTION:
            raise ValueError(
                f'Hard tool-step limit must be between {self._step_limit} and {MAX_TOTAL_STEPS_PER_QUESTION}.'
            )
        if type(steps_taken) is not int or steps_taken < 0 or steps_taken > hard_limit:
            raise ValueError('steps_taken must be a nonnegative integer within the hard step limit.')
        if type(continuation_round) is not int or continuation_round < 0:
            raise ValueError('continuation_round must be a nonnegative integer.')
        resolved_ceiling = self._step_limit if active_ceiling is None else active_ceiling
        if (
            type(resolved_ceiling) is not int
            or resolved_ceiling < self._step_limit
            or resolved_ceiling > hard_limit
            or resolved_ceiling < steps_taken
        ):
            raise ValueError('active_ceiling must be within the configured step limits.')
        validated_history = list(history)
        if any(not isinstance(item, ToolStepRecord) for item in validated_history):
            raise ValueError('history entries must be ToolStepRecord instances.')
        if len(validated_history) != steps_taken:
            raise ValueError('history length must match steps_taken.')
        self._hard_limit = hard_limit
        self._steps_taken = steps_taken
        self._active_ceiling = resolved_ceiling
        self._continuation_round = continuation_round
        self._history: list[ToolStepRecord] = validated_history

    @classmethod
    def for_library(cls, lib: Any, *, max_steps: int | None = None) -> ToolStepCap:
        """Create a tracker using the library's saved tool-step cap (or an explicit bounded override)."""
        if max_steps is not None:
            return cls(max_steps=max_steps)
        from .budget import read_assistant_budget_config

        cfg = read_assistant_budget_config(lib.state)
        return cls(max_steps=cfg['tool_step_cap'])

    @property
    def step_limit(self) -> int:
        return self._step_limit

    @property
    def active_ceiling(self) -> int:
        return self._active_ceiling

    @property
    def hard_limit(self) -> int:
        return self._hard_limit

    @property
    def steps_taken(self) -> int:
        return self._steps_taken

    @property
    def remaining_steps(self) -> int:
        return max(0, self._active_ceiling - self._steps_taken)

    @property
    def continuation_round(self) -> int:
        return self._continuation_round

    @property
    def history(self) -> tuple[ToolStepRecord, ...]:
        return tuple(self._history)

    def check_next_step(self) -> StepCapDecision:
        """Return whether another tool step may run or the caller must ask the user to continue."""
        next_step = self._steps_taken + 1
        if self._steps_taken < self._active_ceiling:
            return StepCapDecision(
                status='allow',
                steps_taken=self._steps_taken,
                step_limit=self._step_limit,
                active_ceiling=self._active_ceiling,
                remaining_steps=self.remaining_steps,
                continuation_round=self._continuation_round,
                next_step_number=next_step,
                prompt_message=None,
                can_continue=self._active_ceiling < self._hard_limit,
                hard_limit=self._hard_limit,
            )
        remaining_until_hard = max(0, self._hard_limit - self._steps_taken)
        can_continue = remaining_until_hard > 0
        next_batch = min(self._step_limit, remaining_until_hard)
        if can_continue:
            step_word = 'step' if self._steps_taken == 1 else 'steps'
            more_word = 'step' if next_batch == 1 else 'steps'
            prompt = (
                f'The assistant has taken {self._steps_taken} tool {step_word} on this question '
                f'(limit: {self._active_ceiling}). Do you want to continue for up to {next_batch} more {more_word}?'
            )
        else:
            prompt = (
                f'The assistant reached the maximum of {self._hard_limit} tool steps for one question. '
                'Start a follow-up message if you want to keep searching.'
            )
        return StepCapDecision(
            status='ask_to_continue',
            steps_taken=self._steps_taken,
            step_limit=self._step_limit,
            active_ceiling=self._active_ceiling,
            remaining_steps=0,
            continuation_round=self._continuation_round,
            next_step_number=next_step,
            prompt_message=prompt,
            can_continue=can_continue,
            hard_limit=self._hard_limit,
        )

    def record_step(self, tool_name: str, *, summary: str = '') -> StepCapDecision:
        """Reserve and record one tool step, or return ``ask_to_continue`` when the cap is reached."""
        decision = self.check_next_step()
        if decision.ask_to_continue:
            return decision
        record = ToolStepRecord(
            step_number=self._steps_taken + 1,
            tool_name=tool_name,
            summary=summary,
            recorded_at=now(),
        )
        self._history.append(record)
        self._steps_taken += 1
        return StepCapDecision(
            status='allow',
            steps_taken=self._steps_taken,
            step_limit=self._step_limit,
            active_ceiling=self._active_ceiling,
            remaining_steps=self.remaining_steps,
            continuation_round=self._continuation_round,
            next_step_number=self._steps_taken + 1,
            prompt_message=None,
            can_continue=self._active_ceiling < self._hard_limit,
            hard_limit=self._hard_limit,
        )

    def grant_continuation(self, *, extra_steps: int | None = None) -> StepCapDecision:
        """Explicitly allow another bounded batch of tool steps after user confirmation."""
        increment = self._step_limit if extra_steps is None else validate_tool_step_cap(extra_steps, field_label='Continuation steps')
        if self._steps_taken >= self._hard_limit:
            return self.check_next_step()
        next_ceiling = min(self._hard_limit, max(self._active_ceiling, self._steps_taken) + increment)
        if next_ceiling <= self._active_ceiling:
            return self.check_next_step()
        self._active_ceiling = next_ceiling
        self._continuation_round += 1
        return self.check_next_step()

    def to_dict(self) -> dict[str, Any]:
        return {
            'step_limit': self._step_limit,
            'active_ceiling': self._active_ceiling,
            'hard_limit': self._hard_limit,
            'steps_taken': self._steps_taken,
            'continuation_round': self._continuation_round,
            'history': [item.to_dict() for item in self._history],
        }

    @classmethod
    def from_dict(cls, raw: Any) -> ToolStepCap:
        if not isinstance(raw, dict):
            raise ValueError('Serialized tool-step cap must be a JSON object.')
        raw_history = raw.get('history', [])
        if not isinstance(raw_history, list):
            raise ValueError('Serialized tool-step cap history must be a list.')
        history = [ToolStepRecord.from_dict(item) for item in raw_history]
        return cls(
            max_steps=raw.get('step_limit'),  # type: ignore[arg-type]
            hard_limit=raw.get('hard_limit', MAX_TOTAL_STEPS_PER_QUESTION),
            steps_taken=raw.get('steps_taken', len(history)),
            active_ceiling=raw.get('active_ceiling'),
            continuation_round=raw.get('continuation_round', 0),
            history=history,
        )


def run_with_step_cap(
    step_fn: Callable[[int], tuple[Literal['continue', 'done'], str, Any]],
    *,
    step_cap: ToolStepCap,
) -> StepCapLoopResult:
    """Run ``step_fn`` up to ``step_cap``, returning a typed ``ask_to_continue`` result at the cap.

    ``step_fn(step_number)`` returns ``('done', label, final_value)`` to finish
    immediately, or ``('continue', tool_name, summary)`` to consume one tool
    step and continue the loop.
    """
    if not isinstance(step_cap, ToolStepCap):
        raise ValueError('step_cap must be a ToolStepCap instance.')
    while True:
        decision = step_cap.check_next_step()
        if decision.ask_to_continue:
            return StepCapLoopResult(
                status='ask_to_continue',
                steps_taken=step_cap.steps_taken,
                step_limit=step_cap.step_limit,
                decision=decision,
                history=step_cap.history,
                result=None,
            )
        outcome, label, payload = step_fn(decision.next_step_number)
        if outcome == 'done':
            return StepCapLoopResult(
                status='completed',
                steps_taken=step_cap.steps_taken,
                step_limit=step_cap.step_limit,
                decision=step_cap.check_next_step(),
                history=step_cap.history,
                result=payload,
            )
        if outcome != 'continue':
            raise ValueError(f'Unsupported step loop outcome: {outcome!r}.')
        summary_text = payload if isinstance(payload, str) else ''
        step_cap.record_step(label, summary=summary_text)
