"""Separate monthly budget, conservative reservations, and plain-language meter
for the optional in-app AI assistant (ADR 0017, extending ADR 0007).

Invariants:
- Stored completely separately from the semantic/review budget: configuration
  lives under ``config['assistant_budget']`` and ledger events live in
  ``.library/assistant-costs.jsonl`` (mode 0o600, symlink-rejected).
- Fresh libraries suggest $10/month and require explicit acceptance before any
  billable assistant request can start. Accepting the semantic/review budget
  never accepts the assistant budget (and vice versa).
- Reuses ADR 0007 accounting discipline: persisted accounting timezone,
  conservative reservation before sending, settlement to provider-reported
  actual usage, retained conservative holds for unpriced custom models and
  uncertain timeouts/ambiguous network errors, and zero replayed charges.
- Nothing raises automatically: at the limit, requests are refused before
  sending with a plain explanation and an explicit recorded raise action.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone as dt_timezone
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_DOWN, ROUND_HALF_UP
import errno
import json
import os
from pathlib import Path
import re
import stat
from typing import Any, Callable, Literal
from zoneinfo import ZoneInfo

from ..budget import (
    BudgetExceeded,
    PaidRequestsDisabledError,
    _record_context_request,
    require_paid_requests_allowed,
)
from ..public_config import (
    budget_settings as semantic_budget_settings,
    initialize as initialize_public_config,
    read_settings,
    validate_timezone,
)
from ..storage import atomic_json, fsync_dir, now, uid, writer
from .catalog import (
    CatalogModel,
    careful_cost_note_for_provider,
    get_provider_info,
    load_catalog,
)
from .provider import (
    AssistantBudgetRequiredError,
    AssistantDisabledError,
    CompletionRequest,
    CompletionResponse,
    ProviderAuthError,
    ProviderContextTooLongError,
    ProviderError,
    ProviderModelUnavailableError,
    ProviderNetworkError,
    ProviderRateLimitError,
    ProviderResponseError,
    ProviderTimeoutError,
    TokenUsage,
    loads_strict_json,
)
from .step_cap import DEFAULT_TOOL_STEP_CAP, validate_tool_step_cap

ASSISTANT_BUDGET_VERSION = 1
SUGGESTED_MONTHLY_USD = Decimal('10')
DEFAULT_RAISE_USD = Decimal('5')
MAX_MONTHLY_USD = Decimal('10000')
ASSISTANT_COSTS_FILENAME = 'assistant-costs.jsonl'
_MAX_LEDGER_LINE_BYTES = 64 * 1024
_CLAUDE_CACHE_WRITE_MULTIPLIER = Decimal('1.25')
_PERIOD_RE = re.compile(r'^\d{4}-(?:0[1-9]|1[0-2])$')
_SAFE_ID_RE = re.compile(r'^[A-Za-z0-9_.:-]{1,160}$')

ThresholdLevel = Literal['normal', 'warning_80', 'limit_100']
CostBasis = Literal[
    'actual',
    'estimated_hold',
    'uncertain_timeout',
    'uncertain_network',
    'uncertain_response',
    'uncertain_incomplete_usage',
    'uncertain_error',
    'released_pre_dispatch',
    'released_pre_connect',
    'released_rejected',
]
_VALID_COST_BASES = frozenset({
    'actual',
    'estimated_hold',
    'uncertain_timeout',
    'uncertain_network',
    'uncertain_response',
    'uncertain_incomplete_usage',
    'uncertain_error',
    'released_pre_dispatch',
    'released_pre_connect',
    'released_rejected',
})


class AssistantBudgetExceededError(BudgetExceeded):
    """Raised before sending when an assistant request exceeds remaining monthly budget."""

    code = 'assistant_budget_exceeded'

    def __init__(
        self,
        message: str,
        *,
        period: str,
        limit_usd: str,
        spent_or_reserved_usd: str,
        remaining_usd: str,
        required_usd: str,
        suggested_raise_usd: str,
        can_raise: bool = True,
        raise_endpoint: str = '/api/assistant/budget/raise',
    ) -> None:
        super().__init__(message)
        self.user_message = message
        self.period = period
        self.limit_usd = limit_usd
        self.spent_or_reserved_usd = spent_or_reserved_usd
        self.remaining_usd = remaining_usd
        self.required_usd = required_usd
        self.suggested_raise_usd = suggested_raise_usd
        self.can_raise = bool(can_raise)
        self.raise_endpoint = raise_endpoint

    def to_error_payload(self) -> dict[str, Any]:
        return {
            'error': self.user_message,
            'code': self.code,
            'budget': {
                'period': self.period,
                'limit_usd': self.limit_usd,
                'spent_or_reserved_usd': self.spent_or_reserved_usd,
                'remaining_usd': self.remaining_usd,
                'required_usd': self.required_usd,
                'suggested_raise_usd': self.suggested_raise_usd,
                'can_raise': self.can_raise,
                'raise_endpoint': self.raise_endpoint,
            },
        }


class AssistantBudgetConflictError(RuntimeError):
    """Raised when a monthly budget raise targets an outdated month or superseded limit."""

    code = 'assistant_budget_conflict'

    def __init__(
        self,
        message: str,
        *,
        current_period: str,
        current_limit_usd: str,
        expected_period: str | None = None,
        expected_limit_usd: str | None = None,
    ) -> None:
        super().__init__(message)
        self.user_message = message
        self.current_period = current_period
        self.current_limit_usd = current_limit_usd
        self.expected_period = expected_period
        self.expected_limit_usd = expected_limit_usd

    def to_error_payload(self) -> dict[str, Any]:
        return {
            'error': self.user_message,
            'code': self.code,
            'budget': {
                'period': self.current_period,
                'effective_limit_usd': self.current_limit_usd,
                'expected_period': self.expected_period,
                'expected_limit_usd': self.expected_limit_usd,
            },
        }


def _validate_text(
    raw: Any,
    field: str,
    *,
    max_len: int = 1000,
    allow_none: bool = False,
) -> str | None:
    if raw is None:
        if allow_none:
            return None
        raise ValueError(f'Assistant budget {field} is required.')
    if not isinstance(raw, str) or len(raw) > max_len:
        raise ValueError(f'Assistant budget {field} must be text of at most {max_len} characters.')
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise ValueError(f'Assistant budget {field} contains unsupported control characters.')
    try:
        raw.encode('utf-8')
    except UnicodeEncodeError as exc:
        raise ValueError(f'Assistant budget {field} contains invalid Unicode.') from exc
    cleaned = raw.strip()
    if not cleaned:
        if allow_none:
            return None
        raise ValueError(f'Assistant budget {field} must not be blank.')
    return cleaned


def _validate_safe_id(raw: Any, field: str) -> str:
    if not isinstance(raw, str) or not _SAFE_ID_RE.fullmatch(raw):
        raise ValueError(f'Assistant budget {field} is not a valid identifier.')
    return raw


def _parse_usd_amount(
    raw: Any,
    *,
    field_label: str,
    allow_zero: bool,
    max_amount: Decimal = MAX_MONTHLY_USD,
    max_decimals: int = 2,
) -> Decimal:
    if isinstance(raw, bool) or raw is None:
        raise ValueError(f'{field_label} must be a valid dollar amount.')
    if isinstance(raw, str):
        cleaned = raw.strip()
        if cleaned.startswith('$'):
            cleaned = cleaned[1:].strip()
        if not cleaned:
            raise ValueError(f'{field_label} is required.')
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
            raise ValueError(f'{field_label} must be a valid dollar amount.')
        text_val = cleaned
    elif isinstance(raw, (int, Decimal)):
        text_val = str(raw)
    elif isinstance(raw, float):
        text_val = repr(raw)
    else:
        raise ValueError(f'{field_label} must be a valid dollar amount.')
    try:
        amount = Decimal(text_val)
    except (InvalidOperation, ValueError):
        raise ValueError(f'{field_label} must be a valid dollar amount (for example, 10 or 12.50).') from None
    if not amount.is_finite():
        raise ValueError(f'{field_label} must be a finite dollar amount.')
    if allow_zero and amount < 0:
        raise ValueError(f'{field_label} must be a nonnegative dollar amount.')
    if not allow_zero and amount <= 0:
        raise ValueError(f'{field_label} must be greater than $0.')
    if amount > max_amount:
        raise ValueError(f'{field_label} must be at most {format_usd_limit(max_amount)}.')
    if amount.as_tuple().exponent < -max_decimals:
        raise ValueError(f'{field_label} must have at most {max_decimals} decimal places.')
    return amount


def _canonical_usd_str(amount: Decimal) -> str:
    """Format a validated 0–2 decimal dollar cap cleanly ('10' or '12.50')."""
    if amount == amount.to_integral_value():
        return str(int(amount))
    return format(amount.quantize(Decimal('0.01')), 'f')


def validate_monthly_usd(raw: Any, *, field_label: str = 'Assistant monthly budget') -> str:
    amount = _parse_usd_amount(raw, field_label=field_label, allow_zero=True)
    return _canonical_usd_str(amount)


def validate_raise_usd(raw: Any, *, field_label: str = 'Limit increase amount') -> str:
    amount = _parse_usd_amount(raw, field_label=field_label, allow_zero=False)
    return _canonical_usd_str(amount)


def format_usd_limit(amount: Decimal) -> str:
    """Format a monthly dollar limit in plain language ('$10' or '$12.50')."""
    if amount == amount.to_integral_value():
        return f'${int(amount)}'
    return f'${format(amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "f")}'


def format_usd_spent(amount: Decimal, *, below_cap: Decimal | None = None) -> str:
    """Format spent/reserved dollars to cents without falsely rounding up to a limit."""
    rounded = amount.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    if below_cap is not None and amount < below_cap and rounded >= below_cap:
        rounded = amount.quantize(Decimal('0.01'), rounding=ROUND_DOWN)
    return f'${format(rounded, "f")}'


def format_usd_estimate(amount: Decimal) -> str:
    """Format a conservative single-request cost estimate honestly (never rounding a nonzero hold to $0.00)."""
    if amount <= 0:
        return '$0.00'
    rounded = amount.quantize(Decimal('0.01'), rounding=ROUND_CEILING)
    return f'${format(rounded, "f")}'


def format_meter_summary(*, accepted: bool, spent: Decimal, effective_limit: Decimal) -> str:
    """Format the plain-language assistant budget meter sentence."""
    if not accepted:
        return (
            f'AI assistant budget not yet accepted '
            f'(suggested {format_usd_limit(effective_limit)} per month)'
        )
    spent_str = format_usd_spent(spent, below_cap=effective_limit if spent < effective_limit else None)
    limit_str = format_usd_limit(effective_limit)
    return f'AI assistant this month: {spent_str} of {limit_str}'


def default_assistant_budget_config(timezone: str | None = None) -> dict[str, Any]:
    return {
        'version': ASSISTANT_BUDGET_VERSION,
        'monthly_usd': _canonical_usd_str(SUGGESTED_MONTHLY_USD),
        'timezone': validate_timezone(timezone) if timezone is not None else None,
        'accepted_at': None,
        'approval_evidence': None,
        'tool_step_cap': DEFAULT_TOOL_STEP_CAP,
        'updated_at': None,
    }


def _library_accounting_timezone(state: Path) -> str:
    """Reuse the persisted library accounting timezone from ADR 0007 settings."""
    return semantic_budget_settings(state)['timezone']


def validate_assistant_budget_config(raw: Any, *, fallback_timezone: str) -> dict[str, Any]:
    """Validate ``config.json['assistant_budget']`` strictly (fail-closed)."""
    resolved_fallback_tz = validate_timezone(fallback_timezone)
    if raw is None:
        return {
            'version': ASSISTANT_BUDGET_VERSION,
            'monthly_usd': _canonical_usd_str(SUGGESTED_MONTHLY_USD),
            'timezone': resolved_fallback_tz,
            'timezone_inherited': True,
            'accepted_at': None,
            'approval_evidence': None,
            'tool_step_cap': DEFAULT_TOOL_STEP_CAP,
            'updated_at': None,
        }
    if not isinstance(raw, dict):
        raise ValueError('Assistant budget configuration must be a JSON object.')
    version = raw.get('version', ASSISTANT_BUDGET_VERSION)
    if type(version) is not int or version != ASSISTANT_BUDGET_VERSION:
        raise ValueError('Unsupported assistant budget configuration version.')
    monthly_usd = validate_monthly_usd(raw.get('monthly_usd', _canonical_usd_str(SUGGESTED_MONTHLY_USD)))
    raw_tz = raw.get('timezone')
    if raw_tz is None:
        timezone_name = resolved_fallback_tz
        timezone_inherited = True
    else:
        timezone_name = validate_timezone(raw_tz)
        timezone_inherited = False
    accepted_at = _validate_text(raw.get('accepted_at'), 'accepted_at', max_len=64, allow_none=True)
    approval_evidence = _validate_text(
        raw.get('approval_evidence'), 'approval_evidence', max_len=4000, allow_none=True
    )
    updated_at = _validate_text(raw.get('updated_at'), 'updated_at', max_len=64, allow_none=True)
    if accepted_at is not None and not approval_evidence:
        raise ValueError('Accepted assistant budget configuration must record approval_evidence.')
    if accepted_at is None and approval_evidence is not None:
        raise ValueError('Unaccepted assistant budget configuration cannot record approval_evidence.')
    tool_step_cap = validate_tool_step_cap(raw.get('tool_step_cap', DEFAULT_TOOL_STEP_CAP))
    return {
        'version': ASSISTANT_BUDGET_VERSION,
        'monthly_usd': monthly_usd,
        'timezone': timezone_name,
        'timezone_inherited': timezone_inherited,
        'accepted_at': accepted_at,
        'approval_evidence': approval_evidence,
        'tool_step_cap': tool_step_cap,
        'updated_at': updated_at,
    }


def read_assistant_budget_config(state: Path) -> dict[str, Any]:
    config = read_settings(state)
    fallback_tz = _library_accounting_timezone(state)
    return validate_assistant_budget_config(config.get('assistant_budget'), fallback_timezone=fallback_tz)


def _check_state_dir(state: Path, *, create: bool = False) -> Path:
    state_path = Path(state)
    try:
        info = state_path.lstat()
    except FileNotFoundError:
        if not create:
            return state_path
        state_path.mkdir(parents=True, exist_ok=True)
        info = state_path.lstat()
    except OSError as exc:
        raise ValueError('Assistant cost ledger directory is unreadable.') from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise ValueError('Assistant cost ledger requires an ordinary library state directory.')
    return state_path


def _parse_nonnegative_ledger_decimal(raw: Any, field: str, *, allow_zero: bool = True) -> Decimal:
    if isinstance(raw, bool) or not isinstance(raw, (str, int, Decimal)):
        raise ValueError(f'Assistant cost ledger field {field!r} must be a decimal dollar amount.')
    try:
        val = Decimal(str(raw).strip())
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f'Assistant cost ledger field {field!r} is invalid.') from exc
    if not val.is_finite() or (val < 0 if allow_zero else val <= 0):
        raise ValueError(f'Assistant cost ledger field {field!r} is out of range.')
    return val


def _validate_ledger_event(event: Any) -> dict[str, Any]:
    if not isinstance(event, dict):
        raise ValueError('Assistant cost ledger entry must be a JSON object.')
    kind = event.get('kind')
    if kind not in ('reserve', 'settle', 'limit_raise'):
        raise ValueError(f'Unknown assistant cost ledger event kind: {kind!r}.')
    period = event.get('period')
    if not isinstance(period, str) or not _PERIOD_RE.fullmatch(period):
        raise ValueError('Assistant cost ledger entry has an invalid accounting period.')
    _validate_text(event.get('created_at'), 'created_at', max_len=64)
    if kind == 'reserve':
        _validate_safe_id(event.get('request_id'), 'request_id')
        _parse_nonnegative_ledger_decimal(event.get('dollars'), 'dollars', allow_zero=True)
    elif kind == 'settle':
        _validate_safe_id(event.get('request_id'), 'request_id')
        _parse_nonnegative_ledger_decimal(event.get('dollars'), 'dollars', allow_zero=True)
        cost_basis = event.get('cost_basis')
        if not isinstance(cost_basis, str) or cost_basis not in _VALID_COST_BASES:
            raise ValueError('Assistant cost ledger settle.cost_basis is invalid.')
        if 'uncertain' in event and type(event['uncertain']) is not bool:
            raise ValueError('Assistant cost ledger settle.uncertain must be true or false.')
        if 'estimated' in event and type(event['estimated']) is not bool:
            raise ValueError('Assistant cost ledger settle.estimated must be true or false.')
        if 'tokens' in event and (type(event['tokens']) is not int or event['tokens'] < 0):
            raise ValueError('Assistant cost ledger settle.tokens must be a nonnegative integer.')
        if 'usage' in event and event['usage'] is not None and not isinstance(event['usage'], dict):
            raise ValueError('Assistant cost ledger settle.usage must be a JSON object or null.')
    elif kind == 'limit_raise':
        _validate_safe_id(event.get('raise_id'), 'raise_id')
        if event.get('request_id') is not None:
            _validate_safe_id(event.get('request_id'), 'request_id')
        _parse_nonnegative_ledger_decimal(event.get('amount_usd'), 'amount_usd', allow_zero=False)
        _parse_nonnegative_ledger_decimal(event.get('previous_limit_usd'), 'previous_limit_usd', allow_zero=True)
        _parse_nonnegative_ledger_decimal(event.get('new_limit_usd'), 'new_limit_usd', allow_zero=True)
        _validate_text(event.get('reason'), 'reason', max_len=1000)
    return event


def _parse_completed_ledger_line(raw_line: bytes, events: list[dict[str, Any]]) -> None:
    line = raw_line.rstrip(b'\r')
    if not line.strip():
        return
    try:
        text = line.decode('utf-8')
    except UnicodeDecodeError as exc:
        raise ValueError('Assistant cost ledger contains invalid UTF-8 in a completed record.') from exc
    try:
        parsed = loads_strict_json(text)
        events.append(_validate_ledger_event(parsed))
    except ValueError as exc:
        raise ValueError(f'Assistant cost ledger contains a corrupt record: {exc}') from exc


def _read_ledger_events(state: Path) -> list[dict[str, Any]]:
    """Stream and strictly validate ``.library/assistant-costs.jsonl`` safely (no symlinks/FIFOs).

    Enforces a per-line byte ceiling instead of a lifetime file-size cap so long-lived
    libraries never hit a ledger bricking cliff while keeping per-line memory bounded.
    """
    state_path = _check_state_dir(state, create=False)
    path = state_path / ASSISTANT_COSTS_FILENAME
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return []
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError('Assistant cost ledger must not be a symbolic link.') from exc
        if exc.errno == errno.ENXIO:
            raise ValueError('Assistant cost ledger must be an ordinary file.') from exc
        raise ValueError(f'Assistant cost ledger is unreadable ({exc.strerror or "I/O error"}).') from exc
    events: list[dict[str, Any]] = []
    pending = bytearray()
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError('Assistant cost ledger must be an ordinary file.')
        # Split strictly on physical newline bytes (never str.splitlines, which splits U+2028/U+2029).
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            start = 0
            while True:
                nl = chunk.find(b'\n', start)
                if nl == -1:
                    segment = chunk[start:]
                    if len(pending) + len(segment) > _MAX_LEDGER_LINE_BYTES:
                        raise ValueError('Assistant cost ledger contains an oversized record.')
                    pending.extend(segment)
                    break
                segment = chunk[start:nl]
                if len(pending) + len(segment) > _MAX_LEDGER_LINE_BYTES:
                    raise ValueError('Assistant cost ledger contains an oversized record.')
                if pending:
                    pending.extend(segment)
                    raw_line = bytes(pending)
                    pending.clear()
                else:
                    raw_line = segment
                start = nl + 1
                _parse_completed_ledger_line(raw_line, events)
    except OSError as exc:
        raise ValueError(f'Assistant cost ledger is unreadable ({exc.strerror or "I/O error"}).') from exc
    finally:
        os.close(fd)

    if pending:
        tail = bytes(pending).rstrip(b'\r')
        if tail.strip():
            try:
                parsed = loads_strict_json(tail.decode('utf-8'))
                events.append(_validate_ledger_event(parsed))
            except (UnicodeDecodeError, ValueError):
                # Tolerate an interrupted partial trailing write until the next append repairs it.
                pass
    return events


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    written = 0
    while written < len(view):
        n = os.write(fd, view[written:])
        if n <= 0:
            raise OSError('Short write while appending to assistant cost ledger.')
        written += n


def _is_valid_ledger_tail(tail: bytes) -> bool:
    stripped = tail.rstrip(b'\r')
    if not stripped.strip():
        return False
    try:
        parsed = loads_strict_json(stripped.decode('utf-8'))
        _validate_ledger_event(parsed)
    except (UnicodeDecodeError, ValueError):
        return False
    return True


def _append_ledger_event(state: Path, record: dict[str, Any]) -> None:
    """Durably append one validated JSONL event to ``.library/assistant-costs.jsonl`` (mode 0o600).

    Caller must hold ``writer(state)``.
    """
    _validate_ledger_event(record)
    encoded = (json.dumps(record, ensure_ascii=False) + '\n').encode('utf-8')
    if len(encoded) - 1 > _MAX_LEDGER_LINE_BYTES:
        raise ValueError('Assistant cost ledger record exceeds the maximum record size.')
    state_path = _check_state_dir(state, create=True)
    path = state_path / ASSISTANT_COSTS_FILENAME
    create_flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, 'O_NOFOLLOW', 0)
    created_new = False
    try:
        fd = os.open(path, create_flags, 0o600)
        created_new = True
    except FileExistsError:
        fd = -1
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError('Assistant cost ledger must not be a symbolic link.') from exc
        raise

    if created_new:
        os.close(fd)
        try:
            fsync_dir(path.parent)
        except BaseException:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    open_flags = os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    try:
        fd = os.open(path, open_flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError('Assistant cost ledger must not be a symbolic link.') from exc
        if exc.errno == errno.ENXIO:
            raise ValueError('Assistant cost ledger must be an ordinary file.') from exc
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError('Assistant cost ledger must be an ordinary file.')
        if st.st_size == 0 and not created_new:
            fsync_dir(path.parent)
        elif st.st_size > 0:
            os.lseek(fd, st.st_size - 1, os.SEEK_SET)
            last_byte = os.read(fd, 1)
            if last_byte != b'\n':
                tail_window = min(st.st_size, _MAX_LEDGER_LINE_BYTES + 1)
                window_start = st.st_size - tail_window
                os.lseek(fd, window_start, os.SEEK_SET)
                chunks: list[bytes] = []
                remaining = tail_window
                while remaining > 0:
                    chunk = os.read(fd, min(65536, remaining))
                    if not chunk:
                        break
                    chunks.append(chunk)
                    remaining -= len(chunk)
                tail_buf = b''.join(chunks)
                nl_pos = tail_buf.rfind(b'\n')
                if nl_pos == -1:
                    if window_start > 0:
                        raise ValueError('Assistant cost ledger contains an oversized unterminated record.')
                    tail_start = 0
                    tail_bytes = tail_buf
                else:
                    tail_start = window_start + nl_pos + 1
                    tail_bytes = tail_buf[nl_pos + 1 :]
                if _is_valid_ledger_tail(tail_bytes):
                    os.lseek(fd, 0, os.SEEK_END)
                    _write_all(fd, b'\n')
                else:
                    os.ftruncate(fd, tail_start)
                os.fsync(fd)
        os.lseek(fd, 0, os.SEEK_END)
        _write_all(fd, encoded)
        os.fsync(fd)
    finally:
        os.close(fd)


@dataclass(frozen=True)
class ResolvedRequestPricing:
    """Resolved model pricing contract used for both reservation and settlement."""

    provider: str
    level: str
    model_id: str
    pricing_mode: Literal['curated', 'per_million', 'conservative_hold']
    input_usd_per_million: Decimal | None = None
    output_usd_per_million: Decimal | None = None
    cached_input_usd_per_million: Decimal | None = None
    long_context_threshold_tokens: int | None = None
    long_context_input_multiplier: Decimal = Decimal('1')
    long_context_output_multiplier: Decimal = Decimal('1')
    conservative_hold_usd: Decimal | None = None
    price_check_date: str | None = None
    catalog_version: str | None = None

    @classmethod
    def from_catalog_model(
        cls, provider_id: str, model: CatalogModel, *, catalog_version: str
    ) -> ResolvedRequestPricing:
        return cls(
            provider=provider_id,
            level=model.level,
            model_id=model.model_id,
            pricing_mode='curated',
            input_usd_per_million=model.input_usd_per_million,
            output_usd_per_million=model.output_usd_per_million,
            cached_input_usd_per_million=model.cached_input_usd_per_million,
            long_context_threshold_tokens=model.long_context_threshold_tokens,
            long_context_input_multiplier=model.long_context_input_multiplier,
            long_context_output_multiplier=model.long_context_output_multiplier,
            conservative_hold_usd=None,
            price_check_date=model.price_check_date,
            catalog_version=catalog_version,
        )


@dataclass(frozen=True)
class AssistantBudgetReservation:
    """Durable pre-send budget hold recorded before a provider request."""

    request_id: str
    period: str
    provider: str
    level: str
    model_id: str
    pricing_mode: Literal['curated', 'per_million', 'conservative_hold']
    estimated_input_tokens: int
    max_output_tokens: int
    reserved_dollars: Decimal
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            'request_id': self.request_id,
            'period': self.period,
            'provider': self.provider,
            'level': self.level,
            'model_id': self.model_id,
            'pricing_mode': self.pricing_mode,
            'estimated_input_tokens': self.estimated_input_tokens,
            'max_output_tokens': self.max_output_tokens,
            'reserved_dollars': format(self.reserved_dollars, 'f'),
            'created_at': self.created_at,
        }


@dataclass(frozen=True)
class AssistantBudgetSettlement:
    """Finalized accounting record for one assistant request reservation."""

    request_id: str
    period: str
    dollars: Decimal
    reserved_dollars: Decimal
    cost_basis: CostBasis
    uncertain: bool
    estimated: bool
    tokens: int
    usage: dict[str, Any] | None
    created_at: str
    note: str = ''

    def to_dict(self) -> dict[str, Any]:
        return {
            'request_id': self.request_id,
            'period': self.period,
            'dollars': format(self.dollars, 'f'),
            'reserved_dollars': format(self.reserved_dollars, 'f'),
            'cost_basis': self.cost_basis,
            'uncertain': self.uncertain,
            'estimated': self.estimated,
            'tokens': self.tokens,
            'usage': self.usage,
            'created_at': self.created_at,
            'note': self.note,
        }


@dataclass(frozen=True)
class AssistantBudgetRaiseRecord:
    """Durable record of an explicit monthly budget increase."""

    raise_id: str
    period: str
    amount_usd: str
    previous_limit_usd: str
    new_limit_usd: str
    reason: str
    created_at: str
    request_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            'raise_id': self.raise_id,
            'period': self.period,
            'amount_usd': self.amount_usd,
            'previous_limit_usd': self.previous_limit_usd,
            'new_limit_usd': self.new_limit_usd,
            'reason': self.reason,
            'created_at': self.created_at,
            'request_id': self.request_id,
        }


def _utf8_byte_len(text: str) -> int:
    try:
        return len(text.encode('utf-8'))
    except UnicodeEncodeError as exc:
        raise ValueError('Completion request contains invalid Unicode text.') from exc


def validate_sendable_completion_request(request: CompletionRequest) -> None:
    """Reject locally unsendable requests before reserving any budget."""
    has_sendable = False
    for msg in request.messages:
        if msg.role in ('user', 'tool'):
            has_sendable = True
            break
        if msg.role == 'assistant' and (msg.content or msg.tool_calls or msg.continuation_items):
            has_sendable = True
            break
    if not has_sendable:
        raise ValueError('Completion request must include at least one non-system message.')


def estimate_input_tokens(request: CompletionRequest) -> int:
    """Conservatively upper-bound input tokens without network calls or model downloads.

    Uses 1 token per UTF-8 byte (a conservative upper bound across byte-level BPE
    tokenizers such as ``o200k_base``) plus per-message, tool-schema, and
    structured-output framing overhead so token-dense punctuation, code, JSON
    schemas, and multibyte Greek/Hebrew text never under-reserve or miss
    long-context pricing thresholds before sending.
    """
    total_bytes = 0
    overhead_tokens = 16

    if request.system_prompt:
        total_bytes += _utf8_byte_len(request.system_prompt)
        overhead_tokens += 8

    for message in request.messages:
        overhead_tokens += 8
        total_bytes += _utf8_byte_len(message.role)
        if message.content:
            total_bytes += _utf8_byte_len(message.content)
        if message.tool_name:
            total_bytes += _utf8_byte_len(message.tool_name)
        if message.tool_call_id:
            total_bytes += _utf8_byte_len(message.tool_call_id)
        for call in message.tool_calls:
            overhead_tokens += 12
            total_bytes += _utf8_byte_len(call.id) + _utf8_byte_len(call.name)
            args_text = call.raw_arguments or json.dumps(call.arguments, ensure_ascii=False, separators=(',', ':'))
            total_bytes += _utf8_byte_len(args_text)
        for item in message.continuation_items:
            overhead_tokens += 12
            serialized = json.dumps(item.payload, ensure_ascii=False, separators=(',', ':'))
            total_bytes += _utf8_byte_len(serialized)

    for tool in request.tools:
        overhead_tokens += 16
        total_bytes += _utf8_byte_len(tool.name) + _utf8_byte_len(tool.description)
        schema_text = json.dumps(tool.parameters, ensure_ascii=False, separators=(',', ':'))
        total_bytes += _utf8_byte_len(schema_text)

    if request.structured_output is not None:
        overhead_tokens += 24
        total_bytes += (
            _utf8_byte_len(request.structured_output.name)
            + _utf8_byte_len(request.structured_output.description)
        )
        schema_text = json.dumps(request.structured_output.schema, ensure_ascii=False, separators=(',', ':'))
        total_bytes += _utf8_byte_len(schema_text)

    estimated = total_bytes + overhead_tokens
    return max(1, estimated)


def resolve_request_pricing(
    cfg: dict[str, Any],
    active: dict[str, Any],
    request: CompletionRequest,
) -> ResolvedRequestPricing:
    """Resolve authoritative pricing for ``request.model`` without silent substitution."""
    provider_id = cfg['provider']
    catalog = load_catalog()
    provider_info = get_provider_info(provider_id)

    custom = cfg.get('custom_model')
    if isinstance(custom, dict) and custom.get('model_id') == request.model:
        mode = custom.get('pricing_mode')
        if mode == 'per_million':
            return ResolvedRequestPricing(
                provider=provider_id,
                level='custom',
                model_id=request.model,
                pricing_mode='per_million',
                input_usd_per_million=Decimal(str(custom['input_usd_per_million'])),
                output_usd_per_million=Decimal(str(custom['output_usd_per_million'])),
                catalog_version=catalog.catalog_version,
            )
        if mode == 'conservative_hold' and custom.get('conservative_hold_accepted') is True:
            hold_raw = custom.get('conservative_hold_usd')
            hold_usd = (
                Decimal(str(hold_raw))
                if hold_raw is not None
                else catalog.custom_model_default_hold_usd
            )
            if not hold_usd.is_finite() or hold_usd <= 0:
                raise ValueError('Custom model conservative hold must be a positive dollar amount.')
            return ResolvedRequestPricing(
                provider=provider_id,
                level='custom',
                model_id=request.model,
                pricing_mode='conservative_hold',
                conservative_hold_usd=hold_usd,
                catalog_version=catalog.catalog_version,
            )
        raise ValueError(
            'Custom model pricing is incomplete. Enter input/output prices or accept the conservative hold.'
        )

    for level_model in provider_info.levels.values():
        if level_model.model_id == request.model:
            return ResolvedRequestPricing.from_catalog_model(
                provider_id,
                level_model,
                catalog_version=catalog.catalog_version,
            )

    active_model_id = active.get('model_id') if isinstance(active, dict) else None
    raise ValueError(
        f'Model {request.model!r} is not in the curated {provider_info.display_name} catalog '
        f'or your saved custom model ({active_model_id!r}). Configure its pricing in AI assistant settings first.'
    )


def calculate_reservation_dollars(
    pricing: ResolvedRequestPricing,
    request: CompletionRequest,
) -> tuple[int, Decimal]:
    """Compute ``(estimated_input_tokens, reserved_dollars)`` conservatively before sending."""
    est_input = estimate_input_tokens(request)
    if pricing.pricing_mode == 'conservative_hold':
        if pricing.conservative_hold_usd is None or pricing.conservative_hold_usd <= 0:
            raise ValueError('Conservative hold amount is missing for this custom model.')
        return est_input, pricing.conservative_hold_usd

    if pricing.input_usd_per_million is None or pricing.output_usd_per_million is None:
        raise ValueError('Model input and output prices are required to calculate a reservation.')

    in_mult = Decimal('1')
    out_mult = Decimal('1')
    if (
        pricing.long_context_threshold_tokens is not None
        and est_input > pricing.long_context_threshold_tokens
    ):
        in_mult = pricing.long_context_input_multiplier
        out_mult = pricing.long_context_output_multiplier

    input_cost = Decimal(est_input) * pricing.input_usd_per_million * in_mult / Decimal(1_000_000)
    output_cost = (
        Decimal(request.max_output_tokens)
        * pricing.output_usd_per_million
        * out_mult
        / Decimal(1_000_000)
    )
    return est_input, input_cost + output_cost


def calculate_settlement_dollars(
    pricing: ResolvedRequestPricing,
    usage: TokenUsage,
    reserved_dollars: Decimal,
) -> tuple[Decimal, CostBasis, bool, bool]:
    """Compute ``(settled_dollars, cost_basis, uncertain, estimated)`` from provider-reported usage."""
    if not isinstance(usage, TokenUsage):
        return reserved_dollars, 'uncertain_incomplete_usage', True, False

    if pricing.pricing_mode == 'conservative_hold':
        # Unpriced custom model: retain conservative flat hold as an explicitly labeled estimate.
        return reserved_dollars, 'estimated_hold', False, True

    if not usage.complete:
        return reserved_dollars, 'uncertain_incomplete_usage', True, False

    cache_create_tokens = usage.cache_creation_input_tokens
    if usage.cached_input_tokens + cache_create_tokens > usage.input_tokens:
        return reserved_dollars, 'uncertain_incomplete_usage', True, False

    if cache_create_tokens > 0 and pricing.provider != 'claude':
        return reserved_dollars, 'uncertain_incomplete_usage', True, False

    if pricing.input_usd_per_million is None or pricing.output_usd_per_million is None:
        return reserved_dollars, 'uncertain_incomplete_usage', True, False

    in_mult = Decimal('1')
    out_mult = Decimal('1')
    if (
        pricing.long_context_threshold_tokens is not None
        and usage.input_tokens > pricing.long_context_threshold_tokens
    ):
        in_mult = pricing.long_context_input_multiplier
        out_mult = pricing.long_context_output_multiplier

    uncached_input = usage.input_tokens - usage.cached_input_tokens - cache_create_tokens
    cached_rate = (
        pricing.cached_input_usd_per_million
        if pricing.cached_input_usd_per_million is not None
        else pricing.input_usd_per_million
    )
    cache_create_rate = pricing.input_usd_per_million * _CLAUDE_CACHE_WRITE_MULTIPLIER
    input_cost = (
        Decimal(uncached_input) * pricing.input_usd_per_million
        + Decimal(usage.cached_input_tokens) * cached_rate
        + Decimal(cache_create_tokens) * cache_create_rate
    ) * in_mult / Decimal(1_000_000)

    output_cost = Decimal(usage.output_tokens) * pricing.output_usd_per_million * out_mult / Decimal(1_000_000)
    return input_cost + output_cost, 'actual', False, False


def _is_confirmed_non_billed_provider_error(exc: ProviderError) -> tuple[bool, CostBasis]:
    """Return ``(confirmed_not_billed, release_basis)`` strictly when no provider generation occurred."""
    if exc.uncertain_cost:
        if isinstance(exc, ProviderTimeoutError):
            return False, 'uncertain_timeout'
        if isinstance(exc, ProviderNetworkError):
            return False, 'uncertain_network'
        return False, 'uncertain_error'
    if isinstance(exc, ProviderResponseError):
        # Provider already sent a response payload that failed local parsing; never release.
        return False, 'uncertain_response'
    if isinstance(
        exc,
        (
            ProviderAuthError,
            ProviderRateLimitError,
            ProviderModelUnavailableError,
            ProviderContextTooLongError,
        ),
    ):
        return True, 'released_rejected'
    if isinstance(exc, (ProviderTimeoutError, ProviderNetworkError)):
        # Adapter explicitly marked uncertain_cost=False (confirmed pre-connect error).
        return True, 'released_pre_connect'
    if exc.http_status is not None and 400 <= exc.http_status < 500:
        return True, 'released_rejected'
    return False, 'uncertain_error'


def _suggested_raise_amount(effective_limit: Decimal, shortfall: Decimal) -> tuple[Decimal, bool]:
    headroom = MAX_MONTHLY_USD - effective_limit
    if headroom <= 0 or shortfall > headroom:
        return Decimal('0'), False
    needed_whole = shortfall.to_integral_value(rounding=ROUND_CEILING) if shortfall > 0 else Decimal('0')
    desired = max(DEFAULT_RAISE_USD, needed_whole)
    chosen = min(desired, headroom)
    return chosen, chosen > 0


class AssistantBudget:
    """Separate durable monthly accounting ledger for the optional in-app AI assistant."""

    def __init__(
        self,
        state: Path,
        *,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self.state = Path(state)
        self.path = self.state / ASSISTANT_COSTS_FILENAME
        self._now_fn = now_fn or (lambda: datetime.now(dt_timezone.utc))

    def _current_datetime_utc(self) -> datetime:
        current = self._now_fn()
        if current.tzinfo is None:
            return current.replace(tzinfo=dt_timezone.utc)
        return current

    def settings(self) -> dict[str, Any]:
        return read_assistant_budget_config(self.state)

    def require_accepted(self) -> dict[str, Any]:
        cfg = self.settings()
        if not cfg['accepted_at']:
            raise AssistantBudgetRequiredError(
                'Accept the separate AI assistant monthly budget (suggested $10/month) in AI assistant '
                'settings before sending assistant requests.'
            )
        return cfg

    def _period_for_timezone(self, tz_name: str) -> str:
        local_now = self._current_datetime_utc().astimezone(ZoneInfo(tz_name))
        return local_now.strftime('%Y-%m')

    def _next_reset_for_timezone(self, tz_name: str) -> str:
        zone = ZoneInfo(tz_name)
        local_now = self._current_datetime_utc().astimezone(zone)
        reset = datetime(
            local_now.year + (1 if local_now.month == 12 else 0),
            (local_now.month % 12) + 1,
            1,
            0,
            0,
            0,
            tzinfo=zone,
        )
        return reset.isoformat()

    def current_period(self) -> str:
        return self._period_for_timezone(self.settings()['timezone'])

    def _summarize_period(
        self,
        events: list[dict[str, Any]],
        period: str,
        base_limit: Decimal,
    ) -> dict[str, Any]:
        reservations: dict[str, Decimal] = {}
        settlements: dict[str, dict[str, Any]] = {}
        raises: list[AssistantBudgetRaiseRecord] = []

        for event in events:
            if event.get('period') != period:
                continue
            kind = event['kind']
            if kind == 'reserve':
                rid = event['request_id']
                if rid in reservations:
                    raise ValueError('Assistant cost ledger contains duplicate reservation request_id.')
                reservations[rid] = Decimal(str(event['dollars']))
            elif kind == 'settle':
                rid = event['request_id']
                if rid in settlements:
                    raise ValueError('Assistant cost ledger contains duplicate settlement request_id.')
                settlements[rid] = event
            elif kind == 'limit_raise':
                raises.append(
                    AssistantBudgetRaiseRecord(
                        raise_id=event['raise_id'],
                        period=period,
                        amount_usd=_canonical_usd_str(Decimal(str(event['amount_usd']))),
                        previous_limit_usd=_canonical_usd_str(Decimal(str(event['previous_limit_usd']))),
                        new_limit_usd=_canonical_usd_str(Decimal(str(event['new_limit_usd']))),
                        reason=event['reason'],
                        created_at=event['created_at'],
                        request_id=event.get('request_id'),
                    )
                )

        spent_or_reserved = Decimal('0')
        uncertain_count = 0
        estimated_hold_count = 0
        settled_tokens = 0

        for rid, reserved_amt in reservations.items():
            settled = settlements.get(rid)
            if settled is None:
                spent_or_reserved += reserved_amt
                uncertain_count += 1
            else:
                spent_or_reserved += Decimal(str(settled['dollars']))
                if settled.get('uncertain') is True:
                    uncertain_count += 1
                if settled.get('estimated') is True:
                    estimated_hold_count += 1
                settled_tokens += int(settled.get('tokens', 0))

        raised_total = sum((Decimal(item.amount_usd) for item in raises), Decimal('0'))
        effective_limit = base_limit + raised_total
        remaining = max(Decimal('0'), effective_limit - spent_or_reserved)

        return {
            'spent_or_reserved': spent_or_reserved,
            'base_limit': base_limit,
            'raised_total': raised_total,
            'effective_limit': effective_limit,
            'remaining': remaining,
            'requests': len(reservations),
            'uncertain_reservations': uncertain_count,
            'estimated_holds': estimated_hold_count,
            'actual_tokens': settled_tokens,
            'raises': raises,
        }

    def spent_or_reserved(self, period: str | None = None) -> Decimal:
        cfg = self.settings()
        target_period = period or self._period_for_timezone(cfg['timezone'])
        events = _read_ledger_events(self.state)
        summary = self._summarize_period(events, target_period, Decimal(cfg['monthly_usd']))
        return summary['spent_or_reserved']

    def effective_limit(self, period: str | None = None) -> Decimal:
        cfg = self.settings()
        target_period = period or self._period_for_timezone(cfg['timezone'])
        events = _read_ledger_events(self.state)
        summary = self._summarize_period(events, target_period, Decimal(cfg['monthly_usd']))
        return summary['effective_limit']

    def reserve(
        self,
        cfg: dict[str, Any],
        active: dict[str, Any],
        request: CompletionRequest,
        *,
        request_id: str | None = None,
        before_reserve: Callable[[], None] | None = None,
    ) -> tuple[AssistantBudgetReservation, ResolvedRequestPricing]:
        """Conservatively reserve spend before sending an assistant request."""
        require_paid_requests_allowed('In-app AI assistant budget reservation')
        validate_sendable_completion_request(request)
        pricing = resolve_request_pricing(cfg, active, request)
        est_input, reserve_dollars = calculate_reservation_dollars(pricing, request)
        clean_rid = _validate_safe_id(request_id, 'request_id') if request_id is not None else None

        with writer(self.state):
            require_paid_requests_allowed('In-app AI assistant budget reservation')
            if before_reserve is not None:
                before_reserve()
            budget_cfg = self.require_accepted()
            period = self._period_for_timezone(budget_cfg['timezone'])
            events = _read_ledger_events(self.state)

            rid = clean_rid or uid('asst_req')
            if any(e.get('request_id') == rid and e['kind'] in ('reserve', 'settle') for e in events):
                raise ValueError('This assistant request has already been reserved and cannot be replayed.')

            summary = self._summarize_period(events, period, Decimal(budget_cfg['monthly_usd']))
            spent = summary['spent_or_reserved']
            limit = summary['effective_limit']
            remaining = summary['remaining']

            if limit <= 0 or spent >= limit or spent + reserve_dollars > limit:
                shortfall = max(Decimal('0'), (spent + reserve_dollars) - limit)
                suggested_raise, can_raise = _suggested_raise_amount(limit, shortfall)
                spent_str = format_usd_spent(spent, below_cap=limit if spent < limit else None)
                limit_str = format_usd_limit(limit)
                remaining_str = format_usd_spent(remaining)
                required_str = format_usd_estimate(reserve_dollars)
                if can_raise:
                    raise_hint = (
                        f"You can raise this month's limit by {format_usd_limit(suggested_raise)} "
                        f"to {format_usd_limit(limit + suggested_raise)} to continue."
                    )
                elif limit >= MAX_MONTHLY_USD:
                    raise_hint = (
                        f"This month's limit has already reached the maximum of {format_usd_limit(MAX_MONTHLY_USD)}."
                    )
                else:
                    raise_hint = (
                        f"Even raising this month's limit to the maximum of {format_usd_limit(MAX_MONTHLY_USD)} "
                        f"would not cover this request. Shorten the prompt or lower the maximum response length "
                        f"before trying again."
                    )
                if limit <= 0:
                    message = (
                        f"AI assistant requests are paused because this month's AI assistant budget "
                        f"is set to {limit_str}. Nothing was sent. {raise_hint}"
                    )
                elif spent >= limit:
                    message = (
                        f"AI assistant requests are paused because this month's {limit_str} AI assistant "
                        f"limit has been reached ({spent_str} of {limit_str} used or reserved). "
                        f"Nothing was sent. {raise_hint}"
                    )
                else:
                    message = (
                        f"This request needs up to {required_str}, which exceeds the {remaining_str} remaining "
                        f"in this month's {limit_str} AI assistant budget ({spent_str} of {limit_str} used or reserved). "
                        f"Nothing was sent. {raise_hint}"
                    )
                raise AssistantBudgetExceededError(
                    message,
                    period=period,
                    limit_usd=_canonical_usd_str(limit),
                    spent_or_reserved_usd=format(spent, 'f'),
                    remaining_usd=format(remaining, 'f'),
                    required_usd=format(reserve_dollars, 'f'),
                    suggested_raise_usd=_canonical_usd_str(suggested_raise),
                    can_raise=can_raise,
                )

            created_at = now()
            _append_ledger_event(
                self.state,
                {
                    'kind': 'reserve',
                    'request_id': rid,
                    'period': period,
                    'provider': pricing.provider,
                    'level': pricing.level,
                    'model': pricing.model_id,
                    'pricing_mode': pricing.pricing_mode,
                    'estimated_input_tokens': est_input,
                    'max_output_tokens': request.max_output_tokens,
                    'dollars': format(reserve_dollars, 'f'),
                    'catalog_version': pricing.catalog_version,
                    'price_check_date': pricing.price_check_date,
                    'created_at': created_at,
                },
            )
            _record_context_request()

        reservation = AssistantBudgetReservation(
            request_id=rid,
            period=period,
            provider=pricing.provider,
            level=pricing.level,
            model_id=pricing.model_id,
            pricing_mode=pricing.pricing_mode,
            estimated_input_tokens=est_input,
            max_output_tokens=request.max_output_tokens,
            reserved_dollars=reserve_dollars,
            created_at=created_at,
        )
        return reservation, pricing

    def _finalize(
        self,
        reservation: AssistantBudgetReservation,
        *,
        dollars: Decimal,
        cost_basis: CostBasis,
        uncertain: bool,
        estimated: bool,
        tokens: int,
        usage_dict: dict[str, Any] | None,
        note: str = '',
    ) -> AssistantBudgetSettlement:
        if not isinstance(reservation, AssistantBudgetReservation):
            raise ValueError('A valid AssistantBudgetReservation is required.')
        if not dollars.is_finite() or dollars < 0:
            raise ValueError('Settled dollar amount must be nonnegative.')
        if type(tokens) is not int or tokens < 0:
            raise ValueError('Settled token count must be a nonnegative integer.')
        clean_note = _validate_text(note, 'note', max_len=500, allow_none=True) or ''

        with writer(self.state):
            events = _read_ledger_events(self.state)
            original = next(
                (e for e in events if e['kind'] == 'reserve' and e['request_id'] == reservation.request_id),
                None,
            )
            if original is None:
                raise ValueError('Unknown assistant budget reservation.')
            if original['period'] != reservation.period:
                raise ValueError('Assistant reservation period mismatch.')

            existing = next(
                (e for e in events if e['kind'] == 'settle' and e['request_id'] == reservation.request_id),
                None,
            )
            if existing is not None:
                if (
                    Decimal(str(existing['dollars'])) == dollars
                    and existing.get('cost_basis') == cost_basis
                    and bool(existing.get('uncertain', False)) == uncertain
                    and bool(existing.get('estimated', False)) == estimated
                    and int(existing.get('tokens', 0)) == tokens
                    and existing.get('usage') == usage_dict
                ):
                    return AssistantBudgetSettlement(
                        request_id=reservation.request_id,
                        period=original['period'],
                        dollars=Decimal(str(existing['dollars'])),
                        reserved_dollars=Decimal(str(original['dollars'])),
                        cost_basis=existing['cost_basis'],
                        uncertain=bool(existing.get('uncertain', False)),
                        estimated=bool(existing.get('estimated', False)),
                        tokens=int(existing.get('tokens', 0)),
                        usage=existing.get('usage'),
                        created_at=existing['created_at'],
                        note=str(existing.get('note', '')),
                    )
                raise ValueError('Conflicting settlement for an already finalized assistant reservation.')

            created_at = now()
            _append_ledger_event(
                self.state,
                {
                    'kind': 'settle',
                    'request_id': reservation.request_id,
                    'period': original['period'],
                    'provider': reservation.provider,
                    'level': reservation.level,
                    'model': reservation.model_id,
                    'dollars': format(dollars, 'f'),
                    'reserved_dollars': str(original['dollars']),
                    'cost_basis': cost_basis,
                    'uncertain': uncertain,
                    'estimated': estimated,
                    'tokens': tokens,
                    'usage': usage_dict,
                    'note': clean_note,
                    'created_at': created_at,
                },
            )
            return AssistantBudgetSettlement(
                request_id=reservation.request_id,
                period=original['period'],
                dollars=dollars,
                reserved_dollars=Decimal(str(original['dollars'])),
                cost_basis=cost_basis,
                uncertain=uncertain,
                estimated=estimated,
                tokens=tokens,
                usage=usage_dict,
                created_at=created_at,
                note=clean_note,
            )

    def settle(
        self,
        reservation: AssistantBudgetReservation,
        pricing: ResolvedRequestPricing,
        usage: TokenUsage,
    ) -> AssistantBudgetSettlement:
        """Settle a completed request to provider-reported usage (or retain hold when unpriced/incomplete)."""
        dollars, cost_basis, uncertain, estimated = calculate_settlement_dollars(
            pricing,
            usage,
            reservation.reserved_dollars,
        )
        usage_dict = usage.to_dict() if isinstance(usage, TokenUsage) else None
        tokens = (usage.input_tokens + usage.output_tokens) if isinstance(usage, TokenUsage) else 0
        note = ''
        if cost_basis == 'estimated_hold':
            note = 'Custom model without token pricing; conservative flat hold retained as an estimate.'
        elif cost_basis == 'uncertain_incomplete_usage':
            note = 'Provider returned incomplete token usage; conservative reservation retained.'
        return self._finalize(
            reservation,
            dollars=dollars,
            cost_basis=cost_basis,
            uncertain=uncertain,
            estimated=estimated,
            tokens=tokens,
            usage_dict=usage_dict,
            note=note,
        )

    def mark_uncertain(
        self,
        reservation: AssistantBudgetReservation,
        *,
        cost_basis: CostBasis = 'uncertain_timeout',
        note: str = '',
    ) -> AssistantBudgetSettlement:
        """Retain the full conservative reservation after a timeout or ambiguous error."""
        return self._finalize(
            reservation,
            dollars=reservation.reserved_dollars,
            cost_basis=cost_basis,
            uncertain=True,
            estimated=False,
            tokens=0,
            usage_dict=None,
            note=note or 'Outcome uncertain; conservative reservation retained.',
        )

    def release(
        self,
        reservation: AssistantBudgetReservation,
        *,
        cost_basis: CostBasis = 'released_rejected',
        note: str = '',
    ) -> AssistantBudgetSettlement:
        """Release a reservation to $0 strictly when confirmed no provider charge occurred."""
        return self._finalize(
            reservation,
            dollars=Decimal('0'),
            cost_basis=cost_basis,
            uncertain=False,
            estimated=False,
            tokens=0,
            usage_dict=None,
            note=note or 'Confirmed non-billed rejection; reservation released.',
        )

    def raise_monthly_limit(
        self,
        amount_usd: Any = DEFAULT_RAISE_USD,
        *,
        reason: str = "Explicit user increase of this month's AI assistant limit",
        request_id: str | None = None,
        expected_period: str | None = None,
        expected_limit_usd: Any = None,
    ) -> tuple[AssistantBudgetRaiseRecord, dict[str, Any]]:
        """Explicitly record a timestamped increase to the current month's assistant limit."""
        amount_str = validate_raise_usd(amount_usd)
        amount_dec = Decimal(amount_str)
        clean_reason = _validate_text(reason, 'reason', max_len=1000) or ''
        clean_req_id = _validate_safe_id(request_id, 'request_id') if request_id is not None else None
        clean_expected_period: str | None = None
        if expected_period is not None:
            if not isinstance(expected_period, str) or not _PERIOD_RE.fullmatch(expected_period.strip()):
                raise ValueError('Expected accounting period must use YYYY-MM format.')
            clean_expected_period = expected_period.strip()
        clean_expected_limit: Decimal | None = None
        if expected_limit_usd is not None:
            clean_expected_limit = Decimal(
                validate_monthly_usd(expected_limit_usd, field_label='Expected monthly limit')
            )

        with writer(self.state):
            cfg = self.require_accepted()
            period = self._period_for_timezone(cfg['timezone'])
            events = _read_ledger_events(self.state)

            if clean_req_id is not None:
                prior = next(
                    (
                        e
                        for e in events
                        if e['kind'] == 'limit_raise' and e.get('request_id') == clean_req_id
                    ),
                    None,
                )
                if prior is not None:
                    period_matches = (
                        prior['period'] == clean_expected_period
                        if clean_expected_period is not None
                        else prior['period'] == period
                    )
                    limit_matches = (
                        clean_expected_limit is None
                        or Decimal(str(prior['previous_limit_usd'])) == clean_expected_limit
                    )
                    if (
                        period_matches
                        and limit_matches
                        and Decimal(str(prior['amount_usd'])) == amount_dec
                        and prior.get('reason') == clean_reason
                    ):
                        record = AssistantBudgetRaiseRecord(
                            raise_id=prior['raise_id'],
                            period=prior['period'],
                            amount_usd=_canonical_usd_str(Decimal(str(prior['amount_usd']))),
                            previous_limit_usd=_canonical_usd_str(Decimal(str(prior['previous_limit_usd']))),
                            new_limit_usd=_canonical_usd_str(Decimal(str(prior['new_limit_usd']))),
                            reason=prior['reason'],
                            created_at=prior['created_at'],
                            request_id=prior.get('request_id'),
                        )
                        return record, self.meter(period=period)
                    raise ValueError('Conflicting budget raise request identifier.')

            summary = self._summarize_period(events, period, Decimal(cfg['monthly_usd']))
            previous_limit = summary['effective_limit']
            if clean_expected_period is not None and clean_expected_period != period:
                raise AssistantBudgetConflictError(
                    f"This month's AI assistant budget rolled over from {clean_expected_period} to {period} "
                    f"(current limit {format_usd_limit(previous_limit)}). Refresh the meter before raising "
                    f"this month's limit.",
                    current_period=period,
                    current_limit_usd=_canonical_usd_str(previous_limit),
                    expected_period=clean_expected_period,
                    expected_limit_usd=(
                        _canonical_usd_str(clean_expected_limit) if clean_expected_limit is not None else None
                    ),
                )
            if clean_expected_limit is not None and clean_expected_limit != previous_limit:
                raise AssistantBudgetConflictError(
                    f"This month's AI assistant limit already changed from {format_usd_limit(clean_expected_limit)} "
                    f"to {format_usd_limit(previous_limit)}. Refresh the meter before raising it again.",
                    current_period=period,
                    current_limit_usd=_canonical_usd_str(previous_limit),
                    expected_period=clean_expected_period,
                    expected_limit_usd=_canonical_usd_str(clean_expected_limit),
                )
            new_limit = previous_limit + amount_dec
            if new_limit > MAX_MONTHLY_USD:
                raise ValueError(
                    f"Raising this month's limit by {format_usd_limit(amount_dec)} would exceed the "
                    f"maximum monthly limit of {format_usd_limit(MAX_MONTHLY_USD)}."
                )

            raise_id = uid('asst_raise')
            created_at = now()
            _append_ledger_event(
                self.state,
                {
                    'kind': 'limit_raise',
                    'raise_id': raise_id,
                    'request_id': clean_req_id,
                    'period': period,
                    'amount_usd': amount_str,
                    'previous_limit_usd': _canonical_usd_str(previous_limit),
                    'new_limit_usd': _canonical_usd_str(new_limit),
                    'reason': clean_reason,
                    'created_at': created_at,
                },
            )
            record = AssistantBudgetRaiseRecord(
                raise_id=raise_id,
                period=period,
                amount_usd=amount_str,
                previous_limit_usd=_canonical_usd_str(previous_limit),
                new_limit_usd=_canonical_usd_str(new_limit),
                reason=clean_reason,
                created_at=created_at,
                request_id=clean_req_id,
            )

        return record, self.meter(period=period)

    def meter(self, *, period: str | None = None, provider: str | None = None) -> dict[str, Any]:
        """Build the plain-language monthly meter payload (read-only)."""
        cfg = self.settings()
        accepted = bool(cfg['accepted_at'])
        tz_name = cfg['timezone']
        target_period = period or self._period_for_timezone(tz_name)
        if not _PERIOD_RE.fullmatch(target_period):
            raise ValueError('Accounting period must use YYYY-MM format.')
        events = _read_ledger_events(self.state)
        summary = self._summarize_period(events, target_period, Decimal(cfg['monthly_usd']))

        spent: Decimal = summary['spent_or_reserved']
        effective_limit: Decimal = summary['effective_limit']
        remaining: Decimal = summary['remaining']
        base_limit: Decimal = summary['base_limit']
        raised_total: Decimal = summary['raised_total']

        threshold_level: ThresholdLevel = 'normal'
        at_limit = False
        percent_used = 0.0

        if accepted:
            if effective_limit <= 0:
                threshold_level = 'limit_100'
                at_limit = True
                percent_used = 100.0
            else:
                exact_pct = (spent * Decimal('100')) / effective_limit
                rounded_pct = exact_pct.quantize(Decimal('0.1'), rounding=ROUND_HALF_UP)
                if spent >= effective_limit:
                    threshold_level = 'limit_100'
                    at_limit = True
                    percent_used = float(max(Decimal('100.0'), rounded_pct))
                elif spent * Decimal('5') >= effective_limit * Decimal('4'):
                    threshold_level = 'warning_80'
                    at_limit = False
                    capped = min(Decimal('99.9'), rounded_pct)
                    percent_used = float(max(Decimal('80.0'), capped))
                else:
                    threshold_level = 'normal'
                    at_limit = False
                    percent_used = float(min(Decimal('79.9'), rounded_pct))

        summary_text = format_meter_summary(
            accepted=accepted,
            spent=spent,
            effective_limit=effective_limit,
        )
        spent_display = format_usd_spent(spent, below_cap=effective_limit if spent < effective_limit else None)
        limit_display = format_usd_limit(effective_limit)
        remaining_display = format_usd_spent(remaining)
        suggested_raise, can_raise = _suggested_raise_amount(effective_limit, Decimal('0'))

        announcement_text: str | None = None
        announcement_key: str | None = None
        paused_reason: str | None = None

        if not accepted:
            paused_reason = (
                'Accept the separate AI assistant monthly budget (suggested $10 per month) '
                'before sending assistant requests.'
            )
        elif threshold_level == 'limit_100':
            announcement_key = f'{target_period}:{_canonical_usd_str(effective_limit)}:limit_100'
            announcement_text = (
                f"AI assistant monthly limit reached: {spent_display} of {limit_display}. "
                f"Assistant requests are paused until you raise this month's limit."
            )
            paused_reason = (
                f"AI assistant requests are paused because this month's {limit_display} limit "
                f"has been reached ({spent_display} of {limit_display}). Nothing raises automatically."
            )
        elif threshold_level == 'warning_80':
            announcement_key = f'{target_period}:{_canonical_usd_str(effective_limit)}:warning_80'
            announcement_text = (
                f"AI assistant monthly budget has reached 80%: {spent_display} of {limit_display} used this month."
            )

        provider_id = provider
        if provider_id is None:
            raw_asst = read_settings(self.state).get('assistant')
            if isinstance(raw_asst, dict) and isinstance(raw_asst.get('provider'), str):
                provider_id = raw_asst['provider']
            else:
                provider_id = 'openai'
        try:
            careful_note = careful_cost_note_for_provider(provider_id)
        except ValueError:
            careful_note = None

        return {
            'accepted': accepted,
            'accepted_at': cfg['accepted_at'],
            'approval_evidence': cfg['approval_evidence'],
            'suggested_monthly_usd': _canonical_usd_str(SUGGESTED_MONTHLY_USD),
            'base_monthly_usd': _canonical_usd_str(base_limit),
            'raised_this_month_usd': _canonical_usd_str(raised_total),
            'effective_limit_usd': _canonical_usd_str(effective_limit),
            'spent_or_reserved_usd': format(spent, 'f'),
            'remaining_usd': format(remaining, 'f'),
            'spent_display': spent_display,
            'limit_display': limit_display,
            'remaining_display': remaining_display,
            'percent_used': percent_used,
            'threshold_level': threshold_level,
            'at_limit': at_limit,
            'can_spend': accepted and not at_limit,
            'paused_reason': paused_reason,
            'summary_text': summary_text,
            'announcement_text': announcement_text,
            'announcement_key': announcement_key,
            'period': target_period,
            'timezone': tz_name,
            'timezone_inherited': cfg['timezone_inherited'],
            'resets_at': self._next_reset_for_timezone(tz_name),
            'requests': summary['requests'],
            'actual_tokens': summary['actual_tokens'],
            'uncertain_reservations': summary['uncertain_reservations'],
            'estimated_holds': summary['estimated_holds'],
            'raises': [item.to_dict() for item in summary['raises']],
            'suggested_raise_usd': _canonical_usd_str(suggested_raise),
            'can_raise': accepted and can_raise,
            'tool_step_cap': cfg['tool_step_cap'],
            'careful_cost_note': careful_note,
            'unavailable': False,
            'error': None,
        }

    def make_gate(
        self,
        lib: Any,
        *,
        request_id: str | None = None,
        on_event: Callable[[dict[str, Any]], None] | None = None,
        level: str | None = None,
    ) -> Callable[
        [dict[str, Any], dict[str, Any], CompletionRequest, Callable[[], CompletionResponse]],
        CompletionResponse,
    ]:
        """Build a production budget gate for ``complete_assistant_request``."""
        from .settings import model_selection_for_level, read_assistant_config

        def _gate(
            cfg: dict[str, Any],
            active: dict[str, Any],
            request: CompletionRequest,
            dispatch: Callable[[], CompletionResponse],
        ) -> CompletionResponse:
            expected_pricing = resolve_request_pricing(cfg, active, request)

            def _recheck_under_lock() -> None:
                latest_cfg = read_assistant_config(lib.state)
                if latest_cfg['enabled'] is not True:
                    raise AssistantDisabledError(
                        'The in-app AI assistant is turned off. Turn it on in AI assistant settings '
                        'before sending assistant requests.'
                    )
                if latest_cfg['provider'] != cfg['provider']:
                    raise ValueError(
                        'AI assistant provider settings changed while preparing this request. Please retry.'
                    )
                latest_pricing = resolve_request_pricing(
                    latest_cfg,
                    model_selection_for_level(latest_cfg, level=level),
                    request,
                )
                if latest_pricing != expected_pricing:
                    raise ValueError(
                        'AI assistant model pricing changed while preparing this request. Please retry.'
                    )

            reservation, pricing = self.reserve(
                cfg,
                active,
                request,
                request_id=request_id,
                before_reserve=_recheck_under_lock,
            )
            if on_event is not None:
                try:
                    on_event({'event': 'reserved', 'reservation': reservation.to_dict()})
                except BaseException as exc:
                    try:
                        self.release(
                            reservation,
                            cost_basis='released_pre_dispatch',
                            note=f'Pre-dispatch callback failed ({type(exc).__name__}); reservation released.',
                        )
                    except OSError:
                        pass
                    raise

            try:
                response = dispatch()
            except (AssistantDisabledError, PaidRequestsDisabledError) as exc:
                try:
                    settlement = self.release(
                        reservation,
                        cost_basis='released_pre_dispatch',
                        note=str(exc),
                    )
                    if on_event is not None:
                        on_event({'event': 'released', 'settlement': settlement.to_dict()})
                except OSError:
                    pass
                raise
            except ProviderError as exc:
                confirmed_free, basis = _is_confirmed_non_billed_provider_error(exc)
                try:
                    if confirmed_free:
                        settlement = self.release(reservation, cost_basis=basis, note=str(exc))
                        if on_event is not None:
                            on_event({'event': 'released', 'settlement': settlement.to_dict()})
                    elif (
                        isinstance(exc.usage, TokenUsage)
                        and exc.usage.complete
                        and not exc.uncertain_cost
                    ):
                        settlement = self.settle(reservation, pricing, exc.usage)
                        if on_event is not None:
                            on_event({'event': 'settled', 'settlement': settlement.to_dict()})
                    else:
                        settlement = self.mark_uncertain(reservation, cost_basis=basis, note=str(exc))
                        if on_event is not None:
                            on_event({'event': 'uncertain', 'settlement': settlement.to_dict()})
                except OSError:
                    pass
                raise
            except BaseException as exc:
                try:
                    settlement = self.mark_uncertain(
                        reservation,
                        cost_basis='uncertain_error',
                        note=f'Interrupted ({type(exc).__name__}); conservative reservation retained.',
                    )
                    if on_event is not None:
                        on_event({'event': 'uncertain', 'settlement': settlement.to_dict()})
                except OSError:
                    pass
                raise

            settlement = self.settle(reservation, pricing, response.usage)
            if on_event is not None:
                on_event({'event': 'settled', 'settlement': settlement.to_dict()})
            return response

        return _gate


def unavailable_assistant_budget_meter(
    error: str,
    *,
    provider: str | None = None,
) -> dict[str, Any]:
    """Return a fail-closed, read-only meter payload when budget config or ledger cannot be read."""
    clean_error = str(error).strip() or 'Assistant budget configuration or cost ledger could not be read.'
    try:
        careful_note = careful_cost_note_for_provider(provider or 'openai')
    except ValueError:
        careful_note = None
    return {
        'accepted': False,
        'accepted_at': None,
        'approval_evidence': None,
        'suggested_monthly_usd': _canonical_usd_str(SUGGESTED_MONTHLY_USD),
        'base_monthly_usd': _canonical_usd_str(SUGGESTED_MONTHLY_USD),
        'raised_this_month_usd': '0',
        'effective_limit_usd': _canonical_usd_str(SUGGESTED_MONTHLY_USD),
        'spent_or_reserved_usd': '0',
        'remaining_usd': '0',
        'spent_display': '$0.00',
        'limit_display': format_usd_limit(SUGGESTED_MONTHLY_USD),
        'remaining_display': '$0.00',
        'percent_used': 0.0,
        'threshold_level': 'normal',
        'at_limit': False,
        'can_spend': False,
        'paused_reason': (
            'AI assistant requests are blocked because the assistant budget configuration or '
            'cost ledger could not be read.'
        ),
        'summary_text': 'AI assistant monthly budget unavailable',
        'announcement_text': None,
        'announcement_key': None,
        'period': '',
        'timezone': 'UTC',
        'timezone_inherited': True,
        'resets_at': '',
        'requests': 0,
        'actual_tokens': 0,
        'uncertain_reservations': 0,
        'estimated_holds': 0,
        'raises': [],
        'suggested_raise_usd': _canonical_usd_str(DEFAULT_RAISE_USD),
        'can_raise': False,
        'tool_step_cap': DEFAULT_TOOL_STEP_CAP,
        'careful_cost_note': careful_note,
        'unavailable': True,
        'error': clean_error,
    }


def accept_assistant_budget(
    lib: Any,
    *,
    monthly_usd: Any = None,
    timezone: str | None = None,
    approval_evidence: str = 'Explicit AI assistant monthly budget acceptance',
    tool_step_cap: int | None = None,
    now_fn: Callable[[], datetime] | None = None,
) -> dict[str, Any]:
    """Explicitly accept or edit the separate AI assistant monthly budget."""
    evidence = _validate_text(approval_evidence, 'approval_evidence', max_len=4000)
    if timezone is not None:
        validate_timezone(timezone)
    validated_cap = validate_tool_step_cap(tool_step_cap) if tool_step_cap is not None else None
    validated_monthly = validate_monthly_usd(monthly_usd) if monthly_usd is not None else None

    with writer(lib.state):
        initialize_public_config(lib, locked=True)
        config = read_settings(lib.state)
        fallback_tz = _library_accounting_timezone(lib.state)
        current = validate_assistant_budget_config(config.get('assistant_budget'), fallback_timezone=fallback_tz)
        next_monthly = validated_monthly if validated_monthly is not None else current['monthly_usd']
        next_tz = validate_timezone(timezone) if timezone is not None else current['timezone']
        budget_tracker = AssistantBudget(lib.state, now_fn=now_fn)
        target_period = budget_tracker._period_for_timezone(next_tz)
        events = _read_ledger_events(lib.state)
        projected = budget_tracker._summarize_period(events, target_period, Decimal(next_monthly))
        if projected['effective_limit'] > MAX_MONTHLY_USD:
            raise ValueError(
                f"Setting the ongoing monthly budget to {format_usd_limit(Decimal(next_monthly))} plus "
                f"{format_usd_limit(projected['raised_total'])} already added in {target_period} would exceed "
                f"the maximum monthly limit of {format_usd_limit(MAX_MONTHLY_USD)}."
            )
        timestamp = now()
        updated = {
            'version': ASSISTANT_BUDGET_VERSION,
            'monthly_usd': next_monthly,
            'timezone': next_tz,
            'accepted_at': timestamp,
            'approval_evidence': evidence,
            'tool_step_cap': validated_cap if validated_cap is not None else current['tool_step_cap'],
            'updated_at': timestamp,
        }
        config['assistant_budget'] = updated
        atomic_json(lib.state / 'config.json', config)
    return AssistantBudget(lib.state, now_fn=now_fn).meter()


def configure_tool_step_cap(lib: Any, max_steps: int) -> dict[str, Any]:
    """Persist the per-question tool-step cap (1–20, default 8) without altering budget acceptance."""
    validated_cap = validate_tool_step_cap(max_steps)
    with writer(lib.state):
        initialize_public_config(lib, locked=True)
        config = read_settings(lib.state)
        fallback_tz = _library_accounting_timezone(lib.state)
        current = validate_assistant_budget_config(config.get('assistant_budget'), fallback_timezone=fallback_tz)
        updated = {
            'version': ASSISTANT_BUDGET_VERSION,
            'monthly_usd': current['monthly_usd'],
            'timezone': None if current['timezone_inherited'] else current['timezone'],
            'accepted_at': current['accepted_at'],
            'approval_evidence': current['approval_evidence'],
            'tool_step_cap': validated_cap,
            'updated_at': now(),
        }
        config['assistant_budget'] = updated
        atomic_json(lib.state / 'config.json', config)
    return AssistantBudget(lib.state).meter()


def raise_assistant_monthly_limit(
    lib: Any,
    *,
    amount_usd: Any = DEFAULT_RAISE_USD,
    reason: str = "Explicit user increase of this month's AI assistant limit",
    request_id: str | None = None,
    expected_period: str | None = None,
    expected_limit_usd: Any = None,
    now_fn: Callable[[], datetime] | None = None,
) -> tuple[AssistantBudgetRaiseRecord, dict[str, Any]]:
    """Record an explicit, timestamped increase to this month's assistant limit."""
    return AssistantBudget(lib.state, now_fn=now_fn).raise_monthly_limit(
        amount_usd=amount_usd,
        reason=reason,
        request_id=request_id,
        expected_period=expected_period,
        expected_limit_usd=expected_limit_usd,
    )


def assistant_budget_meter(
    lib: Any,
    *,
    now_fn: Callable[[], datetime] | None = None,
) -> dict[str, Any]:
    """Read-only plain-language meter snapshot for the library's assistant budget."""
    return AssistantBudget(lib.state, now_fn=now_fn).meter()


def assistant_budget_summary(state: Path) -> dict[str, Any]:
    """Fault-isolated, read-only summary safe for Library status and diagnostics."""
    try:
        meter = AssistantBudget(state).meter()
    except (ValueError, OSError) as exc:
        return {
            'accepted': False,
            'unavailable': True,
            'error': str(exc),
        }
    return {
        'accepted': meter['accepted'],
        'period': meter['period'],
        'timezone': meter['timezone'],
        'effective_limit_usd': meter['effective_limit_usd'],
        'spent_or_reserved_usd': meter['spent_or_reserved_usd'],
        'summary_text': meter['summary_text'],
        'threshold_level': meter['threshold_level'],
        'at_limit': meter['at_limit'],
        'tool_step_cap': meter['tool_step_cap'],
        'unavailable': False,
    }
