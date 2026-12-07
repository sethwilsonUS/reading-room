"""Shared HTTP, error-classification, and formatting helpers for provider adapters."""
from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
import logging
import math
import socket
import threading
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
MAX_PROVIDER_ERROR_BYTES = 512 * 1024


@dataclass(frozen=True)
class BoundedHttpResponse:
    """HTTP response read through a streaming byte cap before buffering."""

    status_code: int
    headers: httpx.Headers
    body: bytes
    truncated: bool = False


class StreamCancelledSignal(Exception):
    """Internal signal raised when an SSE stream is cancelled via cancel_event."""


@dataclass(frozen=True)
class SseEvent:
    """One parsed Server-Sent Events frame."""

    event: str
    data: str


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


def send_bounded_request(
    client: httpx.Client,
    method: str,
    url: str,
    *,
    headers: dict[str, str],
    params: dict[str, Any] | None = None,
    json_body: dict[str, Any] | None = None,
    provider_id: str,
    provider_label: str,
    model: str,
    max_success_bytes: int = MAX_PROVIDER_RESPONSE_BYTES,
    max_error_bytes: int = MAX_PROVIDER_ERROR_BYTES,
) -> BoundedHttpResponse:
    """Stream an HTTP response through explicit byte caps before buffering in memory."""
    with client.stream(
        method,
        url,
        headers=headers,
        params=params,
        json=json_body,
    ) as response:
        status_code = response.status_code
        resp_headers = httpx.Headers(response.headers)
        is_success = status_code == 200
        limit = max_success_bytes if is_success else max_error_bytes

        # Fast-fail declared oversized uncompressed success bodies before reading any chunks.
        raw_content_length = resp_headers.get('content-length')
        if is_success and raw_content_length is not None and 'content-encoding' not in resp_headers:
            try:
                declared = int(raw_content_length.strip())
            except ValueError:
                declared = -1
            if declared > limit:
                raise ProviderResponseError(
                    f'{provider_label} returned an unexpectedly large response payload.',
                    provider=provider_id,
                    model=model,
                    http_status=status_code,
                )

        chunks: list[bytes] = []
        total = 0
        truncated = False
        for chunk in response.iter_bytes(chunk_size=65536):
            if not chunk:
                continue
            total += len(chunk)
            if total > limit:
                if is_success:
                    raise ProviderResponseError(
                        f'{provider_label} returned an unexpectedly large response payload.',
                        provider=provider_id,
                        model=model,
                        http_status=status_code,
                    )
                truncated = True
                break
            chunks.append(chunk)

        return BoundedHttpResponse(
            status_code=status_code,
            headers=resp_headers,
            body=b'' if truncated else b''.join(chunks),
            truncated=truncated,
        )


def parse_json_response_object(
    response: BoundedHttpResponse | httpx.Response,
    *,
    provider_id: str,
    provider_label: str,
    model: str,
    max_bytes: int = MAX_PROVIDER_RESPONSE_BYTES,
) -> dict[str, Any]:
    """Decode an HTTP response body with strict JSON, depth, and size guards."""
    raw_bytes = response.body if isinstance(response, BoundedHttpResponse) else response.content
    if len(raw_bytes) > max_bytes:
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


def try_parse_error_json(
    response: BoundedHttpResponse | httpx.Response,
    *,
    max_bytes: int = MAX_PROVIDER_ERROR_BYTES,
) -> dict[str, Any] | None:
    """Best-effort strict JSON parse of a bounded error body (returns None on failure)."""
    if isinstance(response, BoundedHttpResponse):
        if response.truncated:
            return None
        raw_bytes = response.body
    else:
        raw_bytes = response.content
    if not raw_bytes or len(raw_bytes) > max_bytes:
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


def iter_sse_events(
    client: httpx.Client,
    method: str,
    url: str,
    *,
    headers: dict[str, str],
    params: dict[str, Any] | None = None,
    json_body: dict[str, Any] | None = None,
    cancel_event: threading.Event | None = None,
    register_close_hook: Callable[[Callable[[], None]], None] | None = None,
    provider_id: str,
    provider_label: str,
    model: str,
    max_total_bytes: int = MAX_PROVIDER_RESPONSE_BYTES,
    max_error_bytes: int = MAX_PROVIDER_ERROR_BYTES,
) -> Iterator[SseEvent | BoundedHttpResponse]:
    """Stream an SSE HTTP response with explicit byte caps and cancellation hooks.

    For non-200 responses, yields one ``BoundedHttpResponse`` carrying the bounded
    error payload and returns so the caller can invoke its standard HTTP error mapper.
    For HTTP 200 responses, yields ``SseEvent`` frames as lines arrive, closing the
    underlying HTTP stream immediately if ``cancel_event`` fires.
    """
    if cancel_event is not None and cancel_event.is_set():
        raise StreamCancelledSignal()

    def _close_client() -> None:
        try:
            client.close()
        except Exception:
            pass

    if register_close_hook is not None:
        register_close_hook(_close_client)
    try:
        with client.stream(
            method,
            url,
            headers=headers,
            params=params,
            json=json_body,
        ) as response:
            def _close_stream() -> None:
                try:
                    response.close()
                except Exception:
                    pass

            if register_close_hook is not None:
                register_close_hook(_close_stream)

            status_code = response.status_code
            resp_headers = httpx.Headers(response.headers)
            if status_code != 200:
                chunks: list[bytes] = []
                total = 0
                truncated = False
                for chunk in response.iter_bytes(chunk_size=65536):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > max_error_bytes:
                        truncated = True
                        break
                    chunks.append(chunk)
                yield BoundedHttpResponse(
                    status_code=status_code,
                    headers=resp_headers,
                    body=b'' if truncated else b''.join(chunks),
                    truncated=truncated,
                )
                return

            total_bytes = 0
            event_name = ''
            data_lines: list[str] = []
            for raw_line in response.iter_lines():
                if cancel_event is not None and cancel_event.is_set():
                    raise StreamCancelledSignal()
                line = raw_line.rstrip('\r')
                total_bytes += len(line.encode('utf-8')) + 1
                if total_bytes > max_total_bytes:
                    raise ProviderResponseError(
                        f'{provider_label} returned an unexpectedly large streaming response.',
                        provider=provider_id,
                        model=model,
                        http_status=status_code,
                        uncertain_cost=True,
                    )
                if line == '':
                    if data_lines:
                        yield SseEvent(
                            event=event_name or 'message',
                            data='\n'.join(data_lines),
                        )
                        event_name = ''
                        data_lines = []
                    continue
                if line.startswith(':'):
                    continue
                field, sep, value = line.partition(':')
                if sep and value.startswith(' '):
                    value = value[1:]
                if field == 'event':
                    event_name = value
                elif field == 'data':
                    data_lines.append(value)

            if cancel_event is not None and cancel_event.is_set():
                raise StreamCancelledSignal()
            if data_lines:
                yield SseEvent(
                    event=event_name or 'message',
                    data='\n'.join(data_lines),
                )
    except StreamCancelledSignal:
        raise
    except Exception:
        if cancel_event is not None and cancel_event.is_set():
            raise StreamCancelledSignal() from None
        raise


def infer_curated_level(info: Any, model_id: str) -> str:
    if model_id == info.levels['everyday'].model_id:
        return 'everyday'
    if model_id == info.levels['careful'].model_id:
        return 'careful'
    return 'custom'
