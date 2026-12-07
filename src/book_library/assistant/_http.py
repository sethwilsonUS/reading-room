"""Shared HTTP, error-classification, and formatting helpers for provider adapters."""
from __future__ import annotations

import logging
import math
import socket
from typing import Any

import httpx

from .provider import (
    ConnectionTestResult,
    ProviderAuthError,
    ProviderError,
    ProviderNetworkError,
    ProviderRateLimitError,
    ProviderResponseError,
    ProviderTimeoutError,
    loads_strict_json,
)

LOG = logging.getLogger(__name__)
MAX_PROVIDER_RESPONSE_BYTES = 16 * 1024 * 1024


def is_confirmed_pre_connect_error(exc: Exception) -> bool:
    """Return True only when a failure occurred strictly before sending the HTTP request."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(
            current,
            (
                httpx.ConnectError,
                httpx.ConnectTimeout,
                httpx.PoolTimeout,
                httpx.ProxyError,
                httpx.UnsupportedProtocol,
                ConnectionRefusedError,
                socket.gaierror,
            ),
        ):
            return True
        if isinstance(
            current,
            (
                httpx.ReadError,
                httpx.WriteError,
                httpx.CloseError,
                httpx.ReadTimeout,
                httpx.WriteTimeout,
                httpx.RemoteProtocolError,
                httpx.LocalProtocolError,
            ),
        ):
            return False
        current = current.__cause__ if current.__cause__ is not None else current.__context__
    return False


def parse_retry_after_header(headers: Any) -> float | None:
    """Parse numeric Retry-After seconds safely (non-negative finite float)."""
    if headers is None or not hasattr(headers, 'get'):
        return None
    raw = headers.get('retry-after')
    if not isinstance(raw, str):
        return None
    try:
        val = float(raw.strip())
    except ValueError:
        return None
    if not math.isfinite(val) or val < 0:
        return None
    return val


def close_client_safely(client: Any, *, label: str) -> None:
    close = getattr(client, 'close', None)
    if callable(close):
        try:
            close()
        except Exception as exc:
            LOG.warning('%s assistant client cleanup failed (%s).', label, type(exc).__name__)


def parse_json_response_object(
    response: httpx.Response,
    *,
    provider_id: str,
    provider_label: str,
    model: str,
) -> dict[str, Any]:
    """Decode an HTTP response body with strict JSON, depth, and size guards."""
    raw_bytes = response.content
    if len(raw_bytes) > MAX_PROVIDER_RESPONSE_BYTES:
        raise ProviderResponseError(
            f'{provider_label} returned an unexpectedly large response payload.',
            provider=provider_id,
            model=model,
            http_status=response.status_code,
        )
    try:
        text = raw_bytes.decode('utf-8')
    except UnicodeDecodeError as exc:
        raise ProviderResponseError(
            f'{provider_label} returned a non-UTF-8 response payload.',
            provider=provider_id,
            model=model,
            http_status=response.status_code,
        ) from exc
    try:
        parsed = loads_strict_json(text)
    except ValueError as exc:
        raise ProviderResponseError(
            f'{provider_label} returned an unreadable response payload.',
            provider=provider_id,
            model=model,
            http_status=response.status_code,
        ) from exc
    if not isinstance(parsed, dict):
        raise ProviderResponseError(
            f'{provider_label} returned an unreadable response payload.',
            provider=provider_id,
            model=model,
            http_status=response.status_code,
        )
    return parsed


def try_parse_error_json(response: httpx.Response) -> dict[str, Any] | None:
    """Best-effort strict JSON parse of a bounded error body (returns None on failure)."""
    raw_bytes = response.content
    if not raw_bytes or len(raw_bytes) > 512 * 1024:
        return None
    try:
        parsed = loads_strict_json(raw_bytes.decode('utf-8', errors='replace'))
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def map_connection_error_result(
    mapped: ProviderError,
    *,
    provider_id: str,
    provider_label: str,
    model: str,
    level: str,
    checked_at: str,
    checking_model_detail: bool = False,
) -> ConnectionTestResult:
    """Convert a mapped ProviderError during test_connection into a ConnectionTestResult."""
    if isinstance(mapped, ProviderAuthError):
        return ConnectionTestResult(
            ok=False,
            outcome='key_rejected',
            provider=provider_id,
            model=model,
            level=level,
            billable=False,
            message=mapped.user_message,
            checked_at=checked_at,
        )
    if isinstance(mapped, ProviderRateLimitError):
        return ConnectionTestResult(
            ok=False,
            outcome='rate_limited',
            provider=provider_id,
            model=model,
            level=level,
            billable=False,
            message=mapped.user_message,
            checked_at=checked_at,
        )
    if isinstance(mapped, ProviderTimeoutError):
        msg = (
            f'Timed out while checking model availability with {provider_label}. '
            'Check your internet connection and try again.'
            if checking_model_detail
            else f'Timed out while reaching {provider_label}. Check your internet connection and try again.'
        )
        return ConnectionTestResult(
            ok=False,
            outcome='timeout',
            provider=provider_id,
            model=model,
            level=level,
            billable=False,
            message=msg,
            checked_at=checked_at,
        )
    if isinstance(mapped, ProviderNetworkError):
        return ConnectionTestResult(
            ok=False,
            outcome='network_unavailable',
            provider=provider_id,
            model=model,
            level=level,
            billable=False,
            message=mapped.user_message,
            checked_at=checked_at,
        )
    return ConnectionTestResult(
        ok=False,
        outcome='provider_error',
        provider=provider_id,
        model=model,
        level=level,
        billable=False,
        message=mapped.user_message,
        checked_at=checked_at,
    )


def infer_curated_level(info: Any, model_id: str) -> str:
    if model_id == info.levels['everyday'].model_id:
        return 'everyday'
    if model_id == info.levels['careful'].model_id:
        return 'careful'
    return 'custom'
