"""Strictly on-device PDF OCR via the macOS Vision framework.

OCR never transmits source images or text to any network or cloud service.
On macOS, a bundled Swift helper renders requested image-only PDF pages in
memory with PDFKit/CoreGraphics and runs Apple's on-device Vision framework
(``VNRecognizeTextRequest``). On non-macOS platforms (or when macOS Command
Line Tools / Xcode are absent), availability is reported honestly as
``unavailable`` without crashing or falling back to a cloud service.

Derived OCR artifacts are cached privately under ``.library/ocr/`` by source
PDF SHA-256 so original PDF bytes are never modified and index rebuilds reuse
completed on-device recognition.
"""
from __future__ import annotations

import copy
from dataclasses import dataclass, field
import errno
import gzip
import hashlib
import json
import math
import os
from pathlib import Path
import selectors
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Iterable, Protocol
import zlib

OCR_CACHE_VERSION = "1"
DEFAULT_LOW_CONFIDENCE_THRESHOLD = 0.75
DEFAULT_MAX_OCR_PAGES = 200
DEFAULT_PAGE_TIMEOUT_S = 20.0
DEFAULT_TOTAL_TIMEOUT_S = 300.0
DEFAULT_ACCURATE_PROBE_TIMEOUT_S = 8.0
DEFAULT_ACCURATE_FALLBACK_TTL_S = 300.0
DEFAULT_SWIFT_NEGATIVE_TTL_S = 60.0
DEFAULT_RENDER_DPI = 200.0
DEFAULT_MAX_IMAGE_DIMENSION = 4096
MAX_OCR_CACHE_BYTES = 32 * 1024 * 1024
MAX_STDOUT_LINE_BYTES = 4 * 1024 * 1024
MAX_STDOUT_TOTAL_BYTES = 64 * 1024 * 1024
_ALLOWED_LIMIT_KEYS = frozenset(
    {
        "max_pages",
        "page_timeout_s",
        "total_timeout_s",
        "render_dpi",
        "max_image_dimension",
        "low_confidence_threshold",
        "macos_vision_only",
        "cloud_fallback",
    }
)

_PROBE_LOCK = threading.Lock()
_SWIFT_BIN_CACHE: tuple[bool, str | None, str | None, float | None] | None = None
_ACCURATE_FALLBACK_STATE: tuple[float, str] | None = None
_HELPER_SHA_CACHE: tuple[int, int, str] | None = None


def reset_vision_probe_cache() -> None:
    """Clear cached macOS toolchain, helper digest, and accurate-mode probe state (for tests)."""
    global _SWIFT_BIN_CACHE, _ACCURATE_FALLBACK_STATE, _HELPER_SHA_CACHE
    with _PROBE_LOCK:
        _SWIFT_BIN_CACHE = None
        _ACCURATE_FALLBACK_STATE = None
        _HELPER_SHA_CACHE = None


def _is_valid_utf8_str(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _is_sha256_hex(value: Any) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(c in "0123456789abcdef" for c in value)
    )


_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
_FSYNC_DIR_UNSUPPORTED_ERRNOS = frozenset(
    code
    for name in ("EINVAL", "EBADF", "EROFS", "EOPNOTSUPP", "ENOTSUP")
    if (code := getattr(errno, name, None)) is not None
)


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"Non-standard JSON numeric constant is not permitted: {token!r}")


def _require_strict_int(
    value: Any,
    name: str,
    *,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer.")
    if minimum is not None and value < minimum:
        raise ValueError(f"{name} must be >= {minimum}.")
    if maximum is not None and value > maximum:
        raise ValueError(f"{name} must be <= {maximum}.")
    return value


def _require_finite_float(
    value: Any,
    name: str,
    *,
    minimum: float | None = None,
    maximum: float | None = None,
    strictly_positive: bool = False,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number.")
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError(f"{name} must be a finite number.")
    if strictly_positive and parsed <= 0.0:
        raise ValueError(f"{name} must be > 0.")
    if minimum is not None and parsed < minimum:
        raise ValueError(f"{name} must be >= {minimum}.")
    if maximum is not None and parsed > maximum:
        raise ValueError(f"{name} must be <= {maximum}.")
    return parsed


def _validate_ocr_run_params(
    *,
    max_pages: Any,
    page_timeout_s: Any,
    total_timeout_s: Any,
    low_confidence_threshold: Any,
) -> tuple[int, float, float, float]:
    return (
        _require_strict_int(max_pages, "max_pages", minimum=1),
        _require_finite_float(page_timeout_s, "page_timeout_s", strictly_positive=True),
        _require_finite_float(total_timeout_s, "total_timeout_s", strictly_positive=True),
        _require_finite_float(
            low_confidence_threshold,
            "low_confidence_threshold",
            minimum=0.0,
            maximum=1.0,
        ),
    )


def _open_regular_nofollow(path: Path) -> tuple[int, os.stat_result]:
    """Open an ordinary regular file with O_NOFOLLOW|O_NONBLOCK and verify S_ISREG."""
    fd = os.open(path, os.O_RDONLY | _NOFOLLOW | _NONBLOCK)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.ENXIO, "Not a regular file", str(path))
    except BaseException:
        os.close(fd)
        raise
    return fd, st


def _sha256_fd(fd: int) -> str:
    hasher = hashlib.sha256()
    try:
        stream = os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise
    with stream:
        while True:
            chunk = stream.read(65536)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


def _validate_and_hash_regular_pdf(path: Path, *, compute_sha256: bool = False) -> str | None:
    """Verify ``path`` is an ordinary regular file without following symlinks or blocking on FIFOs."""
    try:
        fd, _st = _open_regular_nofollow(path)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENXIO, errno.EISDIR, errno.ENOENT, errno.ENOTDIR):
            raise ValueError(
                "PDF OCR requires an existing regular PDF file (symlinks and special files are not permitted)."
            ) from None
        detail = exc.strerror or type(exc).__name__
        raise ValueError(f"PDF OCR requires an existing readable regular PDF file ({detail}).") from None
    if compute_sha256:
        try:
            return _sha256_fd(fd)
        except OSError as exc:
            detail = exc.strerror or type(exc).__name__
            raise ValueError(f"PDF OCR could not read regular PDF file ({detail}).") from None
    os.close(fd)
    return None


def _round_confidence(value: float, low_confidence_threshold: float) -> float:
    """Round confidence to 3 decimals without rounding a low-confidence value up to threshold."""
    rounded = round(value, 3)
    if value < low_confidence_threshold and rounded >= low_confidence_threshold:
        floored = math.floor(value * 1000.0) / 1000.0
        return floored if floored < low_confidence_threshold else max(0.0, round(low_confidence_threshold - 0.001, 3))
    return rounded


def _macos_helper_sha256() -> str | None:
    """Return the SHA-256 hex digest of the bundled Swift helper, refreshing if modified."""
    global _HELPER_SHA_CACHE
    helper = Path(__file__).with_name("macos_vision_ocr.swift")
    try:
        fd, st = _open_regular_nofollow(helper)
    except OSError:
        return None
    with _PROBE_LOCK:
        cached = _HELPER_SHA_CACHE
        if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
            os.close(fd)
            return cached[2]
    try:
        sha = _sha256_fd(fd)
    except OSError:
        return None
    with _PROBE_LOCK:
        _HELPER_SHA_CACHE = (st.st_mtime_ns, st.st_size, sha)
    return sha


def _fsync_dir(path: Path) -> None:
    """Flush directory entry changes to stable storage on POSIX, propagating real I/O errors."""
    if os.name != "posix":
        return
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | _NOFOLLOW
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno in _FSYNC_DIR_UNSUPPORTED_ERRNOS:
            return
        raise
    try:
        os.fsync(fd)
    except OSError as exc:
        if exc.errno not in _FSYNC_DIR_UNSUPPORTED_ERRNOS:
            raise
    finally:
        os.close(fd)


def _clamp01(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    val = float(value)
    if not math.isfinite(val):
        return None
    return min(1.0, max(0.0, val))


def _positive_finite(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    val = float(value)
    if not math.isfinite(val) or val <= 0.0:
        return None
    return val


@dataclass
class OcrObservation:
    """One recognized text line/region in normalized bottom-left coordinates."""

    text: str
    confidence: float
    x: float
    y: float
    width: float
    height: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "confidence": float(self.confidence),
            "x": round(self.x, 5),
            "y": round(self.y, 5),
            "width": round(self.width, 5),
            "height": round(self.height, 5),
        }

    @classmethod
    def from_dict(cls, raw: Any) -> OcrObservation | None:
        if not isinstance(raw, dict):
            return None
        text = raw.get("text")
        if not _is_valid_utf8_str(text) or not text.strip():
            return None
        conf = _clamp01(raw.get("confidence"))
        x = _clamp01(raw.get("x"))
        y = _clamp01(raw.get("y"))
        w = _clamp01(raw.get("width"))
        h = _clamp01(raw.get("height"))
        if None in (conf, x, y, w, h):
            return None
        return cls(
            text=text.strip(),
            confidence=conf,  # type: ignore[arg-type]
            x=x,  # type: ignore[arg-type]
            y=y,  # type: ignore[arg-type]
            width=w,  # type: ignore[arg-type]
            height=h,  # type: ignore[arg-type]
        )


def is_non_text_graphic_artifact(obs: OcrObservation) -> bool:
    """Detect obvious Vision hallucinations on solid plates/boxes (e.g. a 600pt-tall 'I')."""
    text = obs.text.strip()
    if not text:
        return True
    # No book page contains 1-3 characters taller than 25% of the page height
    # (~200pt on Letter) or <= 8 characters taller than 45% of the page height.
    if len(text) <= 3 and obs.height > 0.25:
        return True
    if len(text) <= 8 and obs.height > 0.45:
        return True
    return False


@dataclass
class OcrPageResult:
    """On-device OCR output for a single 1-based PDF page."""

    pdf_page: int
    width_pt: float
    height_pt: float
    observations: list[OcrObservation] = field(default_factory=list)
    duration_ms: int = 0
    recognition_level: str = "accurate"
    revision: int | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "pdf_page": self.pdf_page,
            "width_pt": round(self.width_pt, 2),
            "height_pt": round(self.height_pt, 2),
            "duration_ms": int(max(0, self.duration_ms)),
            "recognition_level": self.recognition_level,
            "revision": self.revision,
            "error": self.error,
            "observations": [obs.to_dict() for obs in self.observations],
        }

    @classmethod
    def from_dict(cls, raw: Any) -> OcrPageResult | None:
        if not isinstance(raw, dict):
            return None
        pdf_page = raw.get("pdf_page")
        if isinstance(pdf_page, bool) or not isinstance(pdf_page, int) or pdf_page < 1:
            return None
        width_pt = _positive_finite(raw.get("width_pt"))
        height_pt = _positive_finite(raw.get("height_pt"))
        if width_pt is None or height_pt is None:
            return None
        raw_obs = raw.get("observations")
        if not isinstance(raw_obs, list):
            return None
        observations: list[OcrObservation] = []
        for item in raw_obs:
            parsed = OcrObservation.from_dict(item)
            if parsed is None:
                return None
            observations.append(parsed)
        duration_ms = raw.get("duration_ms", 0)
        if isinstance(duration_ms, bool) or not isinstance(duration_ms, int) or duration_ms < 0:
            return None
        rec_level = raw.get("recognition_level", "accurate")
        if not _is_valid_utf8_str(rec_level) or not rec_level:
            return None
        revision = raw.get("revision")
        if revision is not None and (isinstance(revision, bool) or not isinstance(revision, int)):
            return None
        error = raw.get("error")
        if error is not None and not _is_valid_utf8_str(error):
            return None
        return cls(
            pdf_page=pdf_page,
            width_pt=width_pt,
            height_pt=height_pt,
            observations=observations,
            duration_ms=duration_ms,
            recognition_level=rec_level,
            revision=revision,
            error=error,
        )


@dataclass
class OcrDocumentResult:
    """Aggregated on-device OCR outcome, timing, and limits for one PDF."""

    status: str  # completed | partial | unavailable | failed | no_text_recognized
    engine: str
    local_only: bool = True
    pages: dict[int, OcrPageResult] = field(default_factory=dict)
    requested_pages: list[int] = field(default_factory=list)
    recognized_pages: list[int] = field(default_factory=list)
    empty_ocr_pages: list[int] = field(default_factory=list)
    failed_pages: list[int] = field(default_factory=list)
    timed_out_pages: list[int] = field(default_factory=list)
    skipped_limit_pages: list[int] = field(default_factory=list)
    duration_ms: int = 0
    recognition_level_requested: str = "accurate"
    recognition_level_used: str | None = None
    fallback_reason: str | None = None
    low_confidence_threshold: float = DEFAULT_LOW_CONFIDENCE_THRESHOLD
    limits: dict[str, Any] = field(default_factory=dict)
    limits_hit: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    unavailable_reason: str | None = None
    cached: bool = False
    helper_sha256: str | None = None
    languages: tuple[str, ...] = ()

    def to_cache_dict(self, *, pdf_sha256: str) -> dict[str, Any]:
        return {
            "schema_version": OCR_CACHE_VERSION,
            "pdf_sha256": pdf_sha256,
            "status": self.status,
            "engine": self.engine,
            "local_only": True,
            "helper_sha256": self.helper_sha256,
            "languages": list(self.languages),
            "requested_pages": list(self.requested_pages),
            "recognized_pages": list(self.recognized_pages),
            "empty_ocr_pages": list(self.empty_ocr_pages),
            "failed_pages": list(self.failed_pages),
            "timed_out_pages": list(self.timed_out_pages),
            "skipped_limit_pages": list(self.skipped_limit_pages),
            "duration_ms": int(max(0, self.duration_ms)),
            "recognition_level_requested": self.recognition_level_requested,
            "recognition_level_used": self.recognition_level_used,
            "fallback_reason": self.fallback_reason,
            "low_confidence_threshold": self.low_confidence_threshold,
            "limits": dict(self.limits),
            "limits_hit": list(self.limits_hit),
            "warnings": list(self.warnings),
            "unavailable_reason": self.unavailable_reason,
            "pages": [self.pages[p].to_dict() for p in sorted(self.pages)],
        }

    @classmethod
    def from_cache_dict(
        cls,
        raw: Any,
        *,
        expected_sha256: str,
        expected_engine: str,
        expected_pages: list[int],
        expected_max_pages: int,
        expected_threshold: float,
        expected_helper_sha256: str | None = None,
        expected_render_dpi: float | None = None,
        expected_max_image_dimension: int | None = None,
        expected_languages: tuple[str, ...] | None = None,
        expected_recognition_level: str | None = None,
    ) -> OcrDocumentResult | None:
        if not isinstance(raw, dict):
            return None
        if raw.get("schema_version") != OCR_CACHE_VERSION:
            return None
        if raw.get("pdf_sha256") != expected_sha256:
            return None
        if raw.get("engine") != expected_engine:
            return None
        if raw.get("local_only") is not True:
            return None
        status = raw.get("status")
        if not isinstance(status, str) or status not in {"completed", "partial", "no_text_recognized"}:
            return None
        raw_helper_sha = raw.get("helper_sha256")
        if raw_helper_sha is not None and not _is_sha256_hex(raw_helper_sha):
            return None
        if expected_helper_sha256 is not None and raw_helper_sha != expected_helper_sha256:
            return None
        raw_langs = raw.get("languages")
        if raw_langs is None:
            parsed_langs: tuple[str, ...] = ()
            if expected_languages is not None and expected_languages:
                return None
        else:
            if not isinstance(raw_langs, list) or any(not _is_valid_utf8_str(x) for x in raw_langs):
                return None
            parsed_langs = tuple(raw_langs)
            if expected_languages is not None and parsed_langs != expected_languages:
                return None
        req_pages = raw.get("requested_pages")
        if (
            not isinstance(req_pages, list)
            or any(isinstance(p, bool) or not isinstance(p, int) or p < 1 for p in req_pages)
            or len(set(req_pages)) != len(req_pages)
            or req_pages != expected_pages
        ):
            return None
        limits = raw.get("limits")
        if not isinstance(limits, dict) or set(limits.keys()) != _ALLOWED_LIMIT_KEYS:
            return None
        cached_max_pages = limits.get("max_pages")
        if isinstance(cached_max_pages, bool) or not isinstance(cached_max_pages, int) or cached_max_pages != expected_max_pages:
            return None
        if limits.get("cloud_fallback") is not False or limits.get("macos_vision_only") is not True:
            return None
        cached_page_timeout = _positive_finite(limits.get("page_timeout_s"))
        cached_total_timeout = _positive_finite(limits.get("total_timeout_s"))
        cached_dpi = _positive_finite(limits.get("render_dpi"))
        if cached_page_timeout is None or cached_total_timeout is None or cached_dpi is None:
            return None
        if expected_render_dpi is not None and abs(cached_dpi - float(expected_render_dpi)) > 1e-3:
            return None
        max_dim = limits.get("max_image_dimension")
        if isinstance(max_dim, bool) or not isinstance(max_dim, int) or max_dim <= 0:
            return None
        if expected_max_image_dimension is not None and max_dim != int(expected_max_image_dimension):
            return None
        limit_threshold = _clamp01(limits.get("low_confidence_threshold"))
        if limit_threshold is None or abs(limit_threshold - expected_threshold) > 1e-6:
            return None
        threshold = _clamp01(raw.get("low_confidence_threshold"))
        if threshold is None or abs(threshold - expected_threshold) > 1e-6:
            return None
        raw_pages = raw.get("pages")
        if not isinstance(raw_pages, list):
            return None
        expected_set = set(expected_pages)
        safe_max = max(1, int(expected_max_pages))
        expected_target_pages = expected_pages[:safe_max]
        expected_target_set = set(expected_target_pages)
        expected_skipped_pages = expected_pages[safe_max:]

        pages: dict[int, OcrPageResult] = {}
        raw_nonempty_pages: set[int] = set()
        for item in raw_pages:
            parsed = OcrPageResult.from_dict(item)
            if parsed is None or parsed.pdf_page not in expected_target_set or parsed.pdf_page in pages:
                return None
            if parsed.observations:
                raw_nonempty_pages.add(parsed.pdf_page)
            parsed.observations = [
                obs for obs in parsed.observations if not is_non_text_graphic_artifact(obs)
            ]
            pages[parsed.pdf_page] = parsed
        if set(pages.keys()) != expected_target_set:
            return None

        def _page_list(key: str) -> list[int] | None:
            val = raw.get(key)
            if (
                not isinstance(val, list)
                or any(isinstance(x, bool) or not isinstance(x, int) or x not in expected_set for x in val)
                or len(set(val)) != len(val)
            ):
                return None
            return list(val)

        def _str_list(key: str) -> list[str] | None:
            val = raw.get(key)
            if not isinstance(val, list) or any(not _is_valid_utf8_str(x) for x in val):
                return None
            return list(val)

        recognized_pages = _page_list("recognized_pages")
        empty_ocr_pages = _page_list("empty_ocr_pages")
        failed_pages = _page_list("failed_pages")
        timed_out_pages = _page_list("timed_out_pages")
        skipped_limit_pages = _page_list("skipped_limit_pages")
        limits_hit = _str_list("limits_hit")
        warnings = _str_list("warnings")
        if None in (
            recognized_pages,
            empty_ocr_pages,
            failed_pages,
            timed_out_pages,
            skipped_limit_pages,
            limits_hit,
            warnings,
        ):
            return None
        # Never replay transient timeout/failure outcomes from cache.
        if failed_pages or timed_out_pages:
            return None
        # Enforce strict sorted pairwise-disjoint partition covering expected_pages.
        assert recognized_pages is not None and empty_ocr_pages is not None and skipped_limit_pages is not None
        if skipped_limit_pages != expected_skipped_pages:
            return None
        if recognized_pages != sorted(recognized_pages) or empty_ocr_pages != sorted(empty_ocr_pages):
            return None
        rec_set = set(recognized_pages)
        empty_set = set(empty_ocr_pages)
        if rec_set & empty_set:
            return None
        if (rec_set | empty_set) != expected_target_set:
            return None
        if rec_set != raw_nonempty_pages:
            return None
        expected_raw_status = (
            "completed"
            if not expected_pages
            else (
                ("partial" if (empty_ocr_pages or skipped_limit_pages) else "completed")
                if recognized_pages
                else "no_text_recognized"
            )
        )
        if status != expected_raw_status:
            return None

        duration_ms = raw.get("duration_ms")
        if isinstance(duration_ms, bool) or not isinstance(duration_ms, int) or duration_ms < 0:
            return None
        rec_req = raw.get("recognition_level_requested")
        rec_used = raw.get("recognition_level_used")
        fallback_reason = raw.get("fallback_reason")
        unavailable_reason = raw.get("unavailable_reason")
        if not _is_valid_utf8_str(rec_req):
            return None
        if rec_used is not None and not _is_valid_utf8_str(rec_used):
            return None
        if fallback_reason is not None and not _is_valid_utf8_str(fallback_reason):
            return None
        if unavailable_reason is not None and not _is_valid_utf8_str(unavailable_reason):
            return None
        if expected_recognition_level == "accurate" and rec_used != "accurate":
            return None
        if expected_recognition_level == "fast" and rec_used != "fast":
            return None

        # Reconcile recognized/empty pages and status after graphic-artifact filtering.
        reconciled_recognized = sorted(p for p, res in pages.items() if res.observations)
        reconciled_empty = sorted(p for p, res in pages.items() if not res.observations)
        if not expected_pages:
            reconciled_status = "completed"
        elif reconciled_recognized:
            reconciled_status = "partial" if (reconciled_empty or skipped_limit_pages) else "completed"
        else:
            reconciled_status = "no_text_recognized"

        validated_limits = _build_limits_dict(
            max_pages=cached_max_pages,
            page_timeout_s=cached_page_timeout,
            total_timeout_s=cached_total_timeout,
            low_confidence_threshold=limit_threshold,
            render_dpi=cached_dpi,
            max_image_dimension=max_dim,
        )

        return cls(
            status=reconciled_status,
            engine=expected_engine,
            local_only=True,
            pages=pages,
            requested_pages=list(req_pages),
            recognized_pages=reconciled_recognized,
            empty_ocr_pages=reconciled_empty,
            failed_pages=[],
            timed_out_pages=[],
            skipped_limit_pages=skipped_limit_pages,
            duration_ms=duration_ms,
            recognition_level_requested=rec_req,
            recognition_level_used=rec_used,
            fallback_reason=fallback_reason,
            low_confidence_threshold=threshold,
            limits=validated_limits,
            limits_hit=limits_hit,  # type: ignore[arg-type]
            warnings=warnings,  # type: ignore[arg-type]
            unavailable_reason=unavailable_reason,
            cached=True,
            helper_sha256=raw_helper_sha,
            languages=parsed_langs,
        )


class OcrBackend(Protocol):
    """Protocol for strictly on-device PDF OCR backends."""

    engine: str
    local_only: bool

    def availability(self) -> tuple[bool, str | None]:
        """Return ``(available, unavailable_reason)`` without network access."""
        ...

    def recognize_pdf_pages(
        self,
        pdf_path: Path,
        pdf_pages: list[int],
        *,
        max_pages: int = DEFAULT_MAX_OCR_PAGES,
        page_timeout_s: float = DEFAULT_PAGE_TIMEOUT_S,
        total_timeout_s: float = DEFAULT_TOTAL_TIMEOUT_S,
        low_confidence_threshold: float = DEFAULT_LOW_CONFIDENCE_THRESHOLD,
    ) -> OcrDocumentResult:
        """Recognize text on the given 1-based PDF pages strictly on-device."""
        ...


def _build_limits_dict(
    *,
    max_pages: int,
    page_timeout_s: float,
    total_timeout_s: float,
    low_confidence_threshold: float,
    render_dpi: float = DEFAULT_RENDER_DPI,
    max_image_dimension: int = DEFAULT_MAX_IMAGE_DIMENSION,
) -> dict[str, Any]:
    return {
        "max_pages": int(max_pages),
        "page_timeout_s": float(page_timeout_s),
        "total_timeout_s": float(total_timeout_s),
        "render_dpi": float(render_dpi),
        "max_image_dimension": int(max_image_dimension),
        "low_confidence_threshold": float(low_confidence_threshold),
        "macos_vision_only": True,
        "cloud_fallback": False,
    }


def _resolve_macos_swift() -> tuple[bool, str | None, str | None]:
    """Safely locate macOS ``swift`` without triggering a CLT install prompt."""
    global _SWIFT_BIN_CACHE
    now_t = time.monotonic()
    with _PROBE_LOCK:
        cached = _SWIFT_BIN_CACHE
        if cached is not None:
            ok, bin_path, reason, expires_at = cached
            if expires_at is None or now_t < expires_at:
                return ok, bin_path, reason
            _SWIFT_BIN_CACHE = None

    if sys.platform != "darwin":
        result = (
            False,
            None,
            "On-device PDF OCR uses the macOS Vision framework and is only available on macOS.",
        )
        with _PROBE_LOCK:
            _SWIFT_BIN_CACHE = (*result, None)
        return result

    helper = Path(__file__).with_name("macos_vision_ocr.swift")
    try:
        helper_ok = helper.is_file()
    except OSError:
        helper_ok = False
    if not helper_ok:
        return (
            False,
            None,
            "The bundled macOS Vision OCR helper script is missing from this installation.",
        )

    try:
        # `xcode-select -p` exits non-zero cleanly if CLT/Xcode is missing without launching GUI dialogs.
        dev = subprocess.run(
            ["/usr/bin/xcode-select", "-p"],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        dev_dir = dev.stdout.strip()
        if dev.returncode != 0 or not dev_dir or not Path(dev_dir).is_dir():
            res = (
                False,
                None,
                "macOS Command Line Tools or Xcode is required to invoke the on-device Vision OCR helper.",
            )
            with _PROBE_LOCK:
                _SWIFT_BIN_CACHE = (*res, time.monotonic() + DEFAULT_SWIFT_NEGATIVE_TTL_S)
            return res
        xcrun = subprocess.run(
            ["/usr/bin/xcrun", "--find", "swift"],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        swift_bin = xcrun.stdout.strip()
        if xcrun.returncode != 0 or not swift_bin or not Path(swift_bin).is_file():
            res = (
                False,
                None,
                "macOS Swift toolchain could not be located for on-device Vision OCR.",
            )
            with _PROBE_LOCK:
                _SWIFT_BIN_CACHE = (*res, time.monotonic() + DEFAULT_SWIFT_NEGATIVE_TTL_S)
            return res
        res = (True, swift_bin, None)
        with _PROBE_LOCK:
            _SWIFT_BIN_CACHE = (*res, None)
        return res
    except (OSError, subprocess.SubprocessError):
        # Never permanently cache transient OS/subprocess probe failures.
        return (
            False,
            None,
            "Unable to verify the local macOS Swift toolchain for on-device Vision OCR.",
        )


class UnavailableOcrBackend:
    """Graceful cross-platform fallback reporting on-device OCR unavailability."""

    engine = "unavailable"
    local_only = True

    def __init__(self, reason: str | None = None):
        self._reason = reason or (
            "On-device PDF OCR uses the macOS Vision framework and is unavailable on this platform."
        )

    def availability(self) -> tuple[bool, str | None]:
        return False, self._reason

    def recognize_pdf_pages(
        self,
        pdf_path: Path,
        pdf_pages: list[int],
        *,
        max_pages: int = DEFAULT_MAX_OCR_PAGES,
        page_timeout_s: float = DEFAULT_PAGE_TIMEOUT_S,
        total_timeout_s: float = DEFAULT_TOTAL_TIMEOUT_S,
        low_confidence_threshold: float = DEFAULT_LOW_CONFIDENCE_THRESHOLD,
    ) -> OcrDocumentResult:
        max_pages, page_timeout_s, total_timeout_s, low_confidence_threshold = _validate_ocr_run_params(
            max_pages=max_pages,
            page_timeout_s=page_timeout_s,
            total_timeout_s=total_timeout_s,
            low_confidence_threshold=low_confidence_threshold,
        )
        requested = sorted({int(p) for p in pdf_pages if isinstance(p, int) and not isinstance(p, bool) and p >= 1})
        return OcrDocumentResult(
            status="unavailable",
            engine=self.engine,
            local_only=True,
            requested_pages=requested,
            duration_ms=0,
            recognition_level_requested="accurate",
            recognition_level_used=None,
            low_confidence_threshold=low_confidence_threshold,
            limits=_build_limits_dict(
                max_pages=max_pages,
                page_timeout_s=page_timeout_s,
                total_timeout_s=total_timeout_s,
                low_confidence_threshold=low_confidence_threshold,
            ),
            limits_hit=["platform_unavailable"],
            warnings=[self._reason],
            unavailable_reason=self._reason,
        )


def _signal_process_group(proc: subprocess.Popen[bytes], sig: int) -> None:
    if os.name == "posix":
        try:
            os.killpg(proc.pid, sig)
            return
        except ProcessLookupError:
            return
        except PermissionError:
            pass
    try:
        if sig == signal.SIGTERM:
            proc.terminate()
        else:
            proc.kill()
    except OSError:
        pass


def _terminate_process(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is None:
        _signal_process_group(proc, signal.SIGTERM)
        try:
            proc.wait(timeout=1.5)
        except (OSError, subprocess.SubprocessError):
            _signal_process_group(proc, signal.SIGKILL)
            try:
                proc.wait(timeout=2.0)
            except (OSError, subprocess.SubprocessError):
                pass
    else:
        try:
            proc.wait(timeout=0.5)
        except (OSError, subprocess.SubprocessError):
            pass
    # Clean up any surviving grandchildren in the child's session/process group.
    if os.name == "posix":
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass


class MacOSVisionOcrBackend:
    """Strictly on-device macOS Vision OCR using PDFKit + VNRecognizeTextRequest."""

    engine = "macos_vision"
    local_only = True

    def __init__(
        self,
        *,
        recognition_level: str = "auto",
        dpi: float = DEFAULT_RENDER_DPI,
        max_image_dimension: int = DEFAULT_MAX_IMAGE_DIMENSION,
        accurate_probe_timeout_s: float = DEFAULT_ACCURATE_PROBE_TIMEOUT_S,
        languages: tuple[str, ...] = (),
    ):
        if recognition_level not in ("auto", "accurate", "fast"):
            raise ValueError("recognition_level must be 'auto', 'accurate', or 'fast'.")
        self.recognition_level = recognition_level
        self.dpi = _require_finite_float(dpi, "dpi", minimum=72.0, maximum=300.0)
        self.max_image_dimension = _require_strict_int(
            max_image_dimension,
            "max_image_dimension",
            minimum=512,
            maximum=8192,
        )
        self.accurate_probe_timeout_s = _require_finite_float(
            accurate_probe_timeout_s,
            "accurate_probe_timeout_s",
            minimum=0.5,
        )
        if isinstance(languages, (str, bytes)):
            raise ValueError("languages must be a sequence of language tag strings.")
        cleaned_langs: list[str] = []
        for lang in languages:
            if not _is_valid_utf8_str(lang):
                raise ValueError("languages must contain valid UTF-8 strings.")
            if _has_control_chars(lang):
                raise ValueError("languages must not contain control characters.")
            if "," in lang:
                raise ValueError("languages entries must be individual language tags without commas.")
            stripped = lang.strip()
            if not stripped:
                continue
            cleaned_langs.append(stripped)
        self.languages = tuple(cleaned_langs)
        self._pass_state = threading.local()

    def availability(self) -> tuple[bool, str | None]:
        available, _swift_bin, reason = _resolve_macos_swift()
        return available, reason

    def _run_swift_pass(
        self,
        swift_bin: str,
        helper_path: Path,
        resolved_pdf: Path,
        target_pages: list[int],
        *,
        level: str,
        first_page_timeout_s: float,
        page_timeout_s: float,
        total_timeout_s: float,
    ) -> tuple[dict[int, OcrPageResult], list[int], list[int], bool, int | None, str]:
        """Run one Vision subprocess pass with streaming JSONL and strict deadlines.

        Returns ``(pages, failed_pages, timed_out_pages, first_page_timed_out, returncode, stderr_tail)``.
        """
        global _SWIFT_BIN_CACHE
        self._pass_state.recognition_error_pages = []
        self._pass_state.spawn_error = None
        cmd = [
            swift_bin,
            str(helper_path),
            "--pdf",
            str(resolved_pdf),
            "--pages",
            ",".join(str(p) for p in target_pages),
            "--recognition-level",
            level,
            "--dpi",
            f"{self.dpi:.1f}",
            "--max-pixels",
            str(self.max_image_dimension),
        ]
        if self.languages:
            cmd.extend(["--languages", ",".join(self.languages)])

        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                stdin=subprocess.DEVNULL,
                bufsize=0,
                start_new_session=(os.name == "posix"),
            )
        except OSError as exc:
            with _PROBE_LOCK:
                _SWIFT_BIN_CACHE = None
            detail = exc.strerror or type(exc).__name__
            self._pass_state.spawn_error = detail
            return {}, list(target_pages), [], False, None, f"Unable to launch macOS Vision OCR helper ({detail})."
        assert proc.stdout is not None and proc.stderr is not None

        pages: dict[int, OcrPageResult] = {}
        failed_pages: list[int] = []
        recognition_error_pages: list[int] = []
        timed_out_pages: list[int] = []
        first_page_timed_out = False
        stdout_buf = bytearray()
        stdout_total_bytes = 0
        stdout_overflow = False
        stderr_chunks: list[bytes] = []
        stderr_bytes = 0
        target_set = set(target_pages)

        start = time.monotonic()
        last_activity = start
        total_deadline = start + max(0.5, total_timeout_s)
        sel = selectors.DefaultSelector()
        try:
            sel.register(proc.stdout, selectors.EVENT_READ, "stdout")
            sel.register(proc.stderr, selectors.EVENT_READ, "stderr")

            def _consume_line(raw_line: bytes) -> None:
                nonlocal last_activity
                if not raw_line:
                    return
                try:
                    event = json.loads(
                        raw_line.decode("utf-8", errors="replace"),
                        parse_constant=_reject_json_constant,
                    )
                except (ValueError, RecursionError):
                    return
                if not isinstance(event, dict):
                    return
                etype = event.get("type")
                if etype == "page":
                    parsed = OcrPageResult.from_dict(event)
                    if parsed is not None and parsed.pdf_page in target_set:
                        parsed.observations = [
                            obs for obs in parsed.observations if not is_non_text_graphic_artifact(obs)
                        ]
                        pages[parsed.pdf_page] = parsed
                        last_activity = time.monotonic()
                elif etype == "page_error":
                    pnum = event.get("pdf_page")
                    if isinstance(pnum, int) and not isinstance(pnum, bool) and pnum in target_set:
                        if pnum not in failed_pages:
                            failed_pages.append(pnum)
                        err_kind = event.get("error_kind")
                        err_msg = event.get("error")
                        if err_kind == "recognition" or (
                            err_kind is None
                            and isinstance(err_msg, str)
                            and err_msg.startswith("Vision recognition failed:")
                        ):
                            if pnum not in recognition_error_pages:
                                recognition_error_pages.append(pnum)
                        last_activity = time.monotonic()
                elif etype == "done":
                    last_activity = time.monotonic()

            while sel.get_map():
                now_t = time.monotonic()
                has_page_event = bool(pages or failed_pages)
                page_limit = page_timeout_s if has_page_event else min(page_timeout_s, first_page_timeout_s)
                next_deadline = min(total_deadline, last_activity + max(0.2, page_limit))
                remaining = next_deadline - now_t
                if remaining <= 0:
                    if not has_page_event and now_t < total_deadline:
                        first_page_timed_out = True
                    seen = set(pages) | set(failed_pages)
                    timed_out_pages = [p for p in target_pages if p not in seen]
                    _terminate_process(proc)
                    break

                events = sel.select(timeout=min(remaining, 0.25))
                if not events:
                    continue

                for key, _mask in events:
                    stream = key.fileobj
                    chunk = os.read(stream.fileno(), 65536)
                    if not chunk:
                        if key.data == "stdout" and stdout_buf:
                            if len(stdout_buf) > MAX_STDOUT_LINE_BYTES:
                                stdout_overflow = True
                            else:
                                _consume_line(bytes(stdout_buf).strip())
                            stdout_buf.clear()
                        sel.unregister(stream)
                        continue
                    if key.data == "stderr":
                        if stderr_bytes < 16_384:
                            stderr_chunks.append(chunk[: 16_384 - stderr_bytes])
                            stderr_bytes += len(stderr_chunks[-1])
                        continue
                    stdout_total_bytes += len(chunk)
                    if stdout_total_bytes > MAX_STDOUT_TOTAL_BYTES:
                        stdout_overflow = True
                        break
                    search_from = len(stdout_buf)
                    stdout_buf.extend(chunk)
                    scan_pos = 0
                    while True:
                        nl = stdout_buf.find(b"\n", max(scan_pos, search_from))
                        if nl == -1:
                            break
                        if nl - scan_pos > MAX_STDOUT_LINE_BYTES:
                            stdout_overflow = True
                            break
                        raw_line = bytes(stdout_buf[scan_pos:nl]).strip()
                        scan_pos = nl + 1
                        _consume_line(raw_line)
                    if scan_pos > 0:
                        del stdout_buf[:scan_pos]
                    if not stdout_overflow and len(stdout_buf) > MAX_STDOUT_LINE_BYTES:
                        stdout_overflow = True
                    if stdout_overflow:
                        break
                if stdout_overflow:
                    seen = set(pages) | set(failed_pages)
                    for p in target_pages:
                        if p not in seen:
                            failed_pages.append(p)
                    _terminate_process(proc)
                    break
        finally:
            try:
                sel.close()
            finally:
                try:
                    proc.stdout.close()
                finally:
                    try:
                        proc.stderr.close()
                    finally:
                        _terminate_process(proc)

        self._pass_state.recognition_error_pages = list(recognition_error_pages)
        stderr_text = b"".join(stderr_chunks).decode("utf-8", errors="replace").strip()
        if stdout_overflow:
            overflow_note = "Helper stdout exceeded safety byte limit."
            stderr_text = f"{stderr_text}\n{overflow_note}".strip() if stderr_text else overflow_note
        returncode = -1 if stdout_overflow else proc.returncode
        return pages, failed_pages, timed_out_pages, first_page_timed_out, returncode, stderr_text

    def recognize_pdf_pages(
        self,
        pdf_path: Path,
        pdf_pages: list[int],
        *,
        max_pages: int = DEFAULT_MAX_OCR_PAGES,
        page_timeout_s: float = DEFAULT_PAGE_TIMEOUT_S,
        total_timeout_s: float = DEFAULT_TOTAL_TIMEOUT_S,
        low_confidence_threshold: float = DEFAULT_LOW_CONFIDENCE_THRESHOLD,
    ) -> OcrDocumentResult:
        global _ACCURATE_FALLBACK_STATE
        t0 = time.perf_counter()
        max_pages, page_timeout_s, total_timeout_s, low_confidence_threshold = _validate_ocr_run_params(
            max_pages=max_pages,
            page_timeout_s=page_timeout_s,
            total_timeout_s=total_timeout_s,
            low_confidence_threshold=low_confidence_threshold,
        )
        requested = sorted({int(p) for p in pdf_pages if isinstance(p, int) and not isinstance(p, bool) and p >= 1})
        limits = _build_limits_dict(
            max_pages=max_pages,
            page_timeout_s=page_timeout_s,
            total_timeout_s=total_timeout_s,
            low_confidence_threshold=low_confidence_threshold,
            render_dpi=self.dpi,
            max_image_dimension=self.max_image_dimension,
        )
        req_level_label = "fast" if self.recognition_level == "fast" else "accurate"

        available, swift_bin, unavailable_reason = _resolve_macos_swift()
        if not available or not swift_bin:
            return OcrDocumentResult(
                status="unavailable",
                engine=self.engine,
                local_only=True,
                requested_pages=requested,
                duration_ms=0,
                recognition_level_requested=req_level_label,
                recognition_level_used=None,
                low_confidence_threshold=low_confidence_threshold,
                limits=limits,
                limits_hit=["platform_unavailable"],
                warnings=[unavailable_reason or "macOS Vision OCR is unavailable."],
                unavailable_reason=unavailable_reason or "macOS Vision OCR is unavailable.",
            )

        raw_path = Path(pdf_path)
        _validate_and_hash_regular_pdf(raw_path, compute_sha256=False)
        resolved_pdf = raw_path.resolve()
        helper_path = Path(__file__).with_name("macos_vision_ocr.swift")

        if not requested:
            return OcrDocumentResult(
                status="completed",
                engine=self.engine,
                local_only=True,
                requested_pages=[],
                duration_ms=0,
                recognition_level_requested=req_level_label,
                recognition_level_used=req_level_label,
                low_confidence_threshold=low_confidence_threshold,
                limits=limits,
                helper_sha256=_macos_helper_sha256(),
                languages=self.languages,
            )

        safe_max = max(1, int(max_pages))
        target_pages = requested[:safe_max]
        skipped_limit_pages = requested[safe_max:]
        limits_hit: list[str] = []
        warnings: list[str] = []
        if skipped_limit_pages:
            limits_hit.append("max_pages")
            warnings.append(
                f"On-device OCR capped at {safe_max} image-only pages per PDF; "
                f"{len(skipped_limit_pages)} remaining image-only "
                f"{'page was' if len(skipped_limit_pages) == 1 else 'pages were'} not OCRed."
            )

        fallback_reason: str | None = None
        use_level = "fast" if self.recognition_level == "fast" else "accurate"
        if self.recognition_level == "auto":
            with _PROBE_LOCK:
                cached_fb = _ACCURATE_FALLBACK_STATE
                if cached_fb is not None:
                    expires_at, cached_reason = cached_fb
                    if time.monotonic() < expires_at:
                        use_level = "fast"
                        fallback_reason = cached_reason
                    else:
                        _ACCURATE_FALLBACK_STATE = None
            if fallback_reason is not None:
                limits_hit.append(f"{fallback_reason}_fallback_fast")
                warnings.append(
                    "macOS Vision accurate mode was recently unavailable in this execution environment; "
                    "on-device Vision fast recognition was used instead (confidence scores are conservative)."
                )

        first_timeout = (
            self.accurate_probe_timeout_s
            if (self.recognition_level == "auto" and use_level == "accurate")
            else page_timeout_s
        )
        self._pass_state.recognition_error_pages = []
        self._pass_state.spawn_error = None
        pages, failed_pages, timed_out_pages, first_timed_out, rc, stderr_text = self._run_swift_pass(
            swift_bin,
            helper_path,
            resolved_pdf,
            target_pages,
            level=use_level,
            first_page_timeout_s=first_timeout,
            page_timeout_s=page_timeout_s,
            total_timeout_s=total_timeout_s,
        )
        had_recognition_error = bool(getattr(self._pass_state, "recognition_error_pages", ()))
        spawn_error = getattr(self._pass_state, "spawn_error", None)

        # If auto mode stalled on the first page or hit a non-input Vision runtime/recognition error
        # (exit code 2 denotes PDF open/encryption/argument errors, and spawn errors indicate a missing
        # toolchain binary — neither should retry), fall back strictly on-device to Vision fast mode
        # within the remaining total budget.
        elapsed_so_far = time.perf_counter() - t0
        remaining_total = total_timeout_s - elapsed_so_far
        should_fallback_fast = (
            self.recognition_level == "auto"
            and use_level == "accurate"
            and not pages
            and spawn_error is None
            and remaining_total >= 0.5
            and (first_timed_out or had_recognition_error or (rc not in (0, 2, None)))
        )
        if should_fallback_fast:
            reason = "accurate_timeout" if first_timed_out else "accurate_error"
            fallback_reason = reason
            use_level = "fast"
            limits_hit.append(f"{reason}_fallback_fast")
            warnings.append(
                "macOS Vision accurate mode timed out or encountered a runtime error in this execution environment; "
                "fell back strictly on-device to Vision fast recognition (confidence scores are conservative)."
            )
            self._pass_state.recognition_error_pages = []
            self._pass_state.spawn_error = None
            pages, failed_pages, timed_out_pages, _ft2, rc, stderr_text = self._run_swift_pass(
                swift_bin,
                helper_path,
                resolved_pdf,
                target_pages,
                level="fast",
                first_page_timeout_s=min(page_timeout_s, remaining_total),
                page_timeout_s=page_timeout_s,
                total_timeout_s=remaining_total,
            )
            spawn_error = getattr(self._pass_state, "spawn_error", None)
            # Only cache the fallback briefly when fast mode actually succeeded, so a transient
            # spike never permanently downgrades a long-running server session.
            if first_timed_out and pages and not timed_out_pages and rc == 0:
                with _PROBE_LOCK:
                    _ACCURATE_FALLBACK_STATE = (time.monotonic() + DEFAULT_ACCURATE_FALLBACK_TTL_S, reason)

        duration_ms = int(round((time.perf_counter() - t0) * 1000))
        recognized_pages = sorted(p for p, res in pages.items() if res.observations)
        empty_ocr_pages = sorted(p for p, res in pages.items() if not res.observations)

        # Any target page neither in pages nor timed_out_pages nor failed_pages is failed.
        accounted = set(pages) | set(failed_pages) | set(timed_out_pages)
        for p in target_pages:
            if p not in accounted:
                failed_pages.append(p)
        failed_pages = sorted(set(failed_pages))
        timed_out_pages = sorted(set(timed_out_pages))

        if timed_out_pages:
            limits_hit.append("timeout")
            warnings.append(
                f"On-device OCR timed out before finishing {len(timed_out_pages)} image-only "
                f"{'page' if len(timed_out_pages) == 1 else 'pages'}."
            )
        if spawn_error is not None:
            warnings.append(
                f"Unable to launch the local macOS Vision OCR helper ({spawn_error}); "
                "native PDF text remains readable."
            )
        elif failed_pages:
            msg = (
                f"On-device OCR could not process {len(failed_pages)} "
                f"{'page' if len(failed_pages) == 1 else 'pages'}."
            )
            if stderr_text and not pages:
                msg += " Helper exited with an error."
            warnings.append(msg)

        if recognized_pages:
            incomplete = bool(failed_pages or timed_out_pages or skipped_limit_pages or empty_ocr_pages)
            status = "partial" if incomplete else "completed"
        elif pages and not failed_pages and not timed_out_pages and not skipped_limit_pages:
            status = "no_text_recognized"
        elif failed_pages or timed_out_pages or (rc not in (0, None)):
            status = "failed"
        else:
            status = "no_text_recognized"

        return OcrDocumentResult(
            status=status,
            engine=self.engine,
            local_only=True,
            pages=pages,
            requested_pages=requested,
            recognized_pages=recognized_pages,
            empty_ocr_pages=empty_ocr_pages,
            failed_pages=failed_pages,
            timed_out_pages=timed_out_pages,
            skipped_limit_pages=skipped_limit_pages,
            duration_ms=duration_ms,
            recognition_level_requested=req_level_label,
            recognition_level_used=use_level,
            fallback_reason=fallback_reason,
            low_confidence_threshold=low_confidence_threshold,
            limits=limits,
            limits_hit=list(dict.fromkeys(limits_hit)),
            warnings=list(dict.fromkeys(warnings)),
            helper_sha256=_macos_helper_sha256(),
            languages=self.languages,
        )


def get_default_ocr_backend() -> OcrBackend:
    """Return the platform's strictly on-device OCR backend (never cloud)."""
    if sys.platform == "darwin":
        return MacOSVisionOcrBackend()
    return UnavailableOcrBackend()


def ocr_availability(backend: OcrBackend | None = None) -> dict[str, Any]:
    """Read-only availability check for diagnostics and status views."""
    active = backend if backend is not None else get_default_ocr_backend()
    if not getattr(active, "local_only", False):
        return {
            "available": False,
            "engine": str(getattr(active, "engine", "unknown")),
            "local_only": False,
            "reason": "Non-local OCR backends are prohibited.",
        }
    ok, reason = active.availability()
    return {
        "available": bool(ok),
        "engine": active.engine,
        "local_only": True,
        "reason": reason,
    }


def _safe_cache_path(cache_dir: Path, pdf_sha256: str, *, partial: bool = False) -> Path | None:
    if not _is_sha256_hex(pdf_sha256):
        return None
    # Verify cache_dir and its immediate parent when present (catching symlinked parents
    # even if the resolved child exists), and walk upward to the deepest existing ancestor
    # so missing intermediate dirs never traverse a symlinked grandparent.
    for ancestor in (cache_dir.parent, cache_dir):
        try:
            st = os.lstat(ancestor)
        except FileNotFoundError:
            continue
        except OSError:
            return None
        if not stat.S_ISDIR(st.st_mode):
            return None
    cursor = cache_dir
    while True:
        try:
            st = os.lstat(cursor)
            if not stat.S_ISDIR(st.st_mode):
                return None
            break
        except FileNotFoundError:
            parent = cursor.parent
            if parent == cursor:
                return None
            cursor = parent
        except OSError:
            return None
    suffix = ".partial.json.gz" if partial else ".json.gz"
    target = cache_dir / f"{pdf_sha256}-v{OCR_CACHE_VERSION}{suffix}"
    try:
        st = os.lstat(target)
    except FileNotFoundError:
        return target
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    return target


def _read_gzip_json(target: Path) -> Any | None:
    try:
        fd, _st = _open_regular_nofollow(target)
    except OSError:
        return None
    try:
        stream = os.fdopen(fd, "rb")
    except OSError:
        os.close(fd)
        return None
    except BaseException:
        os.close(fd)
        raise
    try:
        with stream:
            with gzip.GzipFile(fileobj=stream, mode="rb") as gz_in:
                chunks: list[bytes] = []
                total = 0
                while True:
                    piece = gz_in.read(65536)
                    if not piece:
                        break
                    total += len(piece)
                    if total > MAX_OCR_CACHE_BYTES:
                        return None
                    chunks.append(piece)
            return json.loads(
                b"".join(chunks).decode("utf-8"),
                parse_constant=_reject_json_constant,
            )
    except (OSError, EOFError, ValueError, TypeError, RecursionError, zlib.error):
        return None


def _write_gzip_cache_file(cache_dir: Path, target: Path, encoded: bytes) -> Path | None:
    if len(encoded) > MAX_OCR_CACHE_BYTES:
        return None
    missing_dirs: list[Path] = []
    cursor = cache_dir
    while True:
        try:
            st = os.lstat(cursor)
            if not stat.S_ISDIR(st.st_mode):
                return None
            break
        except FileNotFoundError:
            missing_dirs.append(cursor)
            parent = cursor.parent
            if parent == cursor:
                return None
            cursor = parent
        except OSError:
            return None
    for directory in reversed(missing_dirs):
        try:
            os.mkdir(directory, 0o700)
        except FileExistsError:
            st = os.lstat(directory)
            if not stat.S_ISDIR(st.st_mode):
                return None
        else:
            _fsync_dir(directory.parent)
    try:
        cache_st = os.lstat(cache_dir)
    except OSError:
        return None
    if not stat.S_ISDIR(cache_st.st_mode):
        return None
    fd, tmp_name = tempfile.mkstemp(prefix="." + target.name, dir=cache_dir)
    try:
        try:
            raw_out = os.fdopen(fd, "wb")
        except BaseException:
            os.close(fd)
            raise
        with raw_out:
            if os.name == "posix":
                os.fchmod(raw_out.fileno(), 0o600)
            with gzip.GzipFile(fileobj=raw_out, mode="wb") as gz_out:
                gz_out.write(encoded)
            raw_out.flush()
            os.fsync(raw_out.fileno())
        try:
            target_st = os.lstat(target)
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISREG(target_st.st_mode):
                return None
        os.replace(tmp_name, target)
        _fsync_dir(cache_dir)
        return target
    finally:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass


def load_ocr_cache(
    cache_dir: Path,
    *,
    pdf_sha256: str,
    engine: str,
    requested_pages: list[int],
    max_pages: int,
    low_confidence_threshold: float,
    expected_helper_sha256: str | None = None,
    expected_render_dpi: float | None = None,
    expected_max_image_dimension: int | None = None,
    expected_languages: tuple[str, ...] | None = None,
    expected_recognition_level: str | None = None,
) -> OcrDocumentResult | None:
    """Load a validated private ``.library/ocr/`` artifact if intact and matching."""
    max_pages = _require_strict_int(max_pages, "max_pages", minimum=1)
    low_confidence_threshold = _require_finite_float(
        low_confidence_threshold,
        "low_confidence_threshold",
        minimum=0.0,
        maximum=1.0,
    )
    target = _safe_cache_path(cache_dir, pdf_sha256)
    if target is None:
        return None
    raw = _read_gzip_json(target)
    if raw is None:
        return None
    try:
        return OcrDocumentResult.from_cache_dict(
            raw,
            expected_sha256=pdf_sha256,
            expected_engine=engine,
            expected_pages=requested_pages,
            expected_max_pages=max_pages,
            expected_threshold=low_confidence_threshold,
            expected_helper_sha256=expected_helper_sha256,
            expected_render_dpi=expected_render_dpi,
            expected_max_image_dimension=expected_max_image_dimension,
            expected_languages=expected_languages,
            expected_recognition_level=expected_recognition_level,
        )
    except (ValueError, TypeError):
        return None


def load_partial_ocr_cache(
    cache_dir: Path,
    *,
    pdf_sha256: str,
    engine: str,
    allowed_pages: list[int],
    low_confidence_threshold: float,
    expected_helper_sha256: str | None = None,
    expected_render_dpi: float | None = None,
    expected_max_image_dimension: int | None = None,
    expected_languages: tuple[str, ...] | None = None,
    expected_recognition_level: str | None = None,
) -> tuple[dict[int, OcrPageResult], dict[str, Any]] | None:
    """Load validated per-page OCR checkpoint results saved before a partial timeout or failure."""
    low_confidence_threshold = _require_finite_float(
        low_confidence_threshold,
        "low_confidence_threshold",
        minimum=0.0,
        maximum=1.0,
    )
    target = _safe_cache_path(cache_dir, pdf_sha256, partial=True)
    if target is None:
        return None
    raw = _read_gzip_json(target)
    if not isinstance(raw, dict):
        return None
    try:
        if raw.get("schema_version") != OCR_CACHE_VERSION or raw.get("kind") != "partial_pages":
            return None
        if raw.get("pdf_sha256") != pdf_sha256 or raw.get("engine") != engine or raw.get("local_only") is not True:
            return None
        raw_helper_sha = raw.get("helper_sha256")
        if raw_helper_sha is not None and not _is_sha256_hex(raw_helper_sha):
            return None
        if expected_helper_sha256 is not None and raw_helper_sha != expected_helper_sha256:
            return None
        raw_langs = raw.get("languages")
        if raw_langs is None:
            parsed_langs: tuple[str, ...] = ()
            if expected_languages is not None and expected_languages:
                return None
        else:
            if not isinstance(raw_langs, list) or any(not _is_valid_utf8_str(x) for x in raw_langs):
                return None
            parsed_langs = tuple(raw_langs)
            if expected_languages is not None and parsed_langs != expected_languages:
                return None
        limits = raw.get("limits")
        if not isinstance(limits, dict) or set(limits.keys()) != _ALLOWED_LIMIT_KEYS:
            return None
        if limits.get("cloud_fallback") is not False or limits.get("macos_vision_only") is not True:
            return None
        cached_dpi = _positive_finite(limits.get("render_dpi"))
        max_dim = limits.get("max_image_dimension")
        limit_threshold = _clamp01(limits.get("low_confidence_threshold"))
        threshold = _clamp01(raw.get("low_confidence_threshold"))
        if (
            cached_dpi is None
            or isinstance(max_dim, bool)
            or not isinstance(max_dim, int)
            or max_dim <= 0
            or limit_threshold is None
            or threshold is None
            or abs(limit_threshold - low_confidence_threshold) > 1e-6
            or abs(threshold - low_confidence_threshold) > 1e-6
        ):
            return None
        if expected_render_dpi is not None and abs(cached_dpi - float(expected_render_dpi)) > 1e-3:
            return None
        if expected_max_image_dimension is not None and max_dim != int(expected_max_image_dimension):
            return None
        duration_ms = raw.get("duration_ms", 0)
        if isinstance(duration_ms, bool) or not isinstance(duration_ms, int) or duration_ms < 0:
            return None
        rec_req = raw.get("recognition_level_requested", "accurate")
        rec_used = raw.get("recognition_level_used")
        fallback_reason = raw.get("fallback_reason")
        if not _is_valid_utf8_str(rec_req):
            return None
        if rec_used is not None and not _is_valid_utf8_str(rec_used):
            return None
        if fallback_reason is not None and not _is_valid_utf8_str(fallback_reason):
            return None
        raw_pages = raw.get("pages")
        if not isinstance(raw_pages, list) or not raw_pages:
            return None
        allowed_set = {p for p in allowed_pages if isinstance(p, int) and not isinstance(p, bool) and p >= 1}
        all_seen: set[int] = set()
        pages: dict[int, OcrPageResult] = {}
        for item in raw_pages:
            parsed = OcrPageResult.from_dict(item)
            if parsed is None or parsed.pdf_page in all_seen:
                return None
            all_seen.add(parsed.pdf_page)
            if parsed.pdf_page not in allowed_set:
                continue
            if expected_recognition_level in ("accurate", "fast") and parsed.recognition_level != expected_recognition_level:
                continue
            parsed.observations = [
                obs for obs in parsed.observations if not is_non_text_graphic_artifact(obs)
            ]
            pages[parsed.pdf_page] = parsed
        if not pages:
            return None
        meta = {
            "duration_ms": duration_ms,
            "recognition_level_requested": rec_req,
            "recognition_level_used": rec_used,
            "fallback_reason": fallback_reason,
            "helper_sha256": raw_helper_sha,
            "languages": parsed_langs,
            "render_dpi": cached_dpi,
            "max_image_dimension": max_dim,
        }
        return pages, meta
    except (ValueError, TypeError):
        return None


def save_partial_ocr_cache(cache_dir: Path, *, pdf_sha256: str, result: OcrDocumentResult) -> Path | None:
    """Atomically save already-completed OCR pages so retries resume without repeating finished work."""
    if not result.pages or not (result.timed_out_pages or result.failed_pages):
        return None
    if not result.local_only:
        raise ValueError("Refusing to cache non-local OCR result.")
    target = _safe_cache_path(cache_dir, pdf_sha256, partial=True)
    if target is None:
        return None
    payload = {
        "schema_version": OCR_CACHE_VERSION,
        "kind": "partial_pages",
        "pdf_sha256": pdf_sha256,
        "engine": result.engine,
        "local_only": True,
        "helper_sha256": result.helper_sha256,
        "languages": list(result.languages),
        "duration_ms": int(max(0, result.duration_ms)),
        "recognition_level_requested": result.recognition_level_requested,
        "recognition_level_used": result.recognition_level_used,
        "fallback_reason": result.fallback_reason,
        "low_confidence_threshold": result.low_confidence_threshold,
        "limits": dict(result.limits),
        "pages": [result.pages[p].to_dict() for p in sorted(result.pages)],
    }
    try:
        encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (UnicodeEncodeError, ValueError, TypeError):
        return None
    return _write_gzip_cache_file(cache_dir, target, encoded)


def save_ocr_cache(cache_dir: Path, *, pdf_sha256: str, result: OcrDocumentResult) -> Path | None:
    """Atomically save a settled derived OCR artifact into private ``.library/ocr/``."""
    if not isinstance(result.status, str) or result.status not in {"completed", "partial", "no_text_recognized"}:
        return None
    # Never cache transient timeout or page-failure outcomes as settled; partial progress uses save_partial_ocr_cache.
    if result.timed_out_pages or result.failed_pages:
        return None
    if not result.local_only:
        raise ValueError("Refusing to cache non-local OCR result.")
    target = _safe_cache_path(cache_dir, pdf_sha256)
    if target is None:
        return None
    payload = result.to_cache_dict(pdf_sha256=pdf_sha256)
    try:
        encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (UnicodeEncodeError, ValueError, TypeError):
        return None
    saved = _write_gzip_cache_file(cache_dir, target, encoded)
    if saved is not None:
        partial_path = _safe_cache_path(cache_dir, pdf_sha256, partial=True)
        if partial_path is not None:
            try:
                p_st = os.lstat(partial_path)
                if stat.S_ISREG(p_st.st_mode):
                    os.unlink(partial_path)
                    _fsync_dir(cache_dir)
            except FileNotFoundError:
                pass
            except OSError:
                pass
    return saved


def run_pdf_ocr(
    pdf_path: Path,
    pdf_pages: list[int],
    *,
    backend: OcrBackend | None = None,
    cache_dir: Path | None = None,
    pdf_sha256: str | None = None,
    max_pages: int = DEFAULT_MAX_OCR_PAGES,
    page_timeout_s: float = DEFAULT_PAGE_TIMEOUT_S,
    total_timeout_s: float = DEFAULT_TOTAL_TIMEOUT_S,
    low_confidence_threshold: float = DEFAULT_LOW_CONFIDENCE_THRESHOLD,
) -> OcrDocumentResult:
    """Run strictly on-device OCR for ``pdf_pages``, reusing private ``.library/ocr/`` cache."""
    max_pages, page_timeout_s, total_timeout_s, low_confidence_threshold = _validate_ocr_run_params(
        max_pages=max_pages,
        page_timeout_s=page_timeout_s,
        total_timeout_s=total_timeout_s,
        low_confidence_threshold=low_confidence_threshold,
    )
    active = backend if backend is not None else get_default_ocr_backend()
    if getattr(active, "local_only", False) is not True:
        raise ValueError("Cloud or external OCR backends are prohibited; OCR must run strictly on-device.")

    raw_path = Path(pdf_path)
    need_sha = cache_dir is not None and pdf_sha256 is None
    computed_sha = _validate_and_hash_regular_pdf(raw_path, compute_sha256=need_sha)
    sha = pdf_sha256 if pdf_sha256 is not None else computed_sha

    requested = sorted({int(p) for p in pdf_pages if isinstance(p, int) and not isinstance(p, bool) and p >= 1})
    target_pages = requested[:max_pages]
    skipped_limit_pages = requested[max_pages:]

    available, unavailable_reason = active.availability()
    is_vision = isinstance(active, MacOSVisionOcrBackend)
    cache_engine = "macos_vision" if active.engine == "unavailable" else active.engine
    expected_helper_sha = (_macos_helper_sha256() if is_vision else None) if available else None
    expected_dpi = active.dpi if is_vision else None
    expected_max_dim = active.max_image_dimension if is_vision else None
    expected_langs = active.languages if is_vision else None
    expected_rec_level = active.recognition_level if is_vision else None

    # Reuse validated local .library/ocr/ artifacts before requiring a live recognizer so
    # offline or non-macOS rebuilds preserve already-recognized pages.
    if requested and cache_dir is not None and sha is not None:
        cached = load_ocr_cache(
            cache_dir,
            pdf_sha256=sha,
            engine=cache_engine,
            requested_pages=requested,
            max_pages=max_pages,
            low_confidence_threshold=low_confidence_threshold,
            expected_helper_sha256=expected_helper_sha,
            expected_render_dpi=expected_dpi,
            expected_max_image_dimension=expected_max_dim,
            expected_languages=expected_langs,
            expected_recognition_level=expected_rec_level,
        )
        if cached is not None:
            return cached

    partial_hit: tuple[dict[int, OcrPageResult], dict[str, Any]] | None = None
    if target_pages and cache_dir is not None and sha is not None:
        partial_hit = load_partial_ocr_cache(
            cache_dir,
            pdf_sha256=sha,
            engine=cache_engine,
            allowed_pages=target_pages,
            low_confidence_threshold=low_confidence_threshold,
            expected_helper_sha256=expected_helper_sha,
            expected_render_dpi=expected_dpi,
            expected_max_image_dimension=expected_max_dim,
            expected_languages=expected_langs,
            expected_recognition_level=expected_rec_level,
        )

    if not available:
        if partial_hit is not None:
            partial_pages, partial_meta = partial_hit
            recognized_pages = sorted(p for p, res in partial_pages.items() if res.observations)
            empty_ocr_pages = sorted(p for p, res in partial_pages.items() if not res.observations)
            remaining_unavail = [p for p in target_pages if p not in partial_pages]
            limits_hit: list[str] = []
            warnings: list[str] = []
            unavail_msg: str | None = None
            if remaining_unavail:
                limits_hit.append("platform_unavailable")
                unavail_msg = unavailable_reason or "On-device PDF OCR is unavailable."
                warnings.append(unavail_msg)
            if skipped_limit_pages:
                limits_hit.append("max_pages")
                warnings.append(
                    f"On-device OCR capped at {max_pages} image-only pages per PDF; "
                    f"{len(skipped_limit_pages)} remaining image-only "
                    f"{'page was' if len(skipped_limit_pages) == 1 else 'pages were'} not OCRed."
                )
            if recognized_pages:
                incomplete = bool(remaining_unavail or empty_ocr_pages or skipped_limit_pages)
                partial_status = "partial" if incomplete else "completed"
            else:
                partial_status = "unavailable" if remaining_unavail else "no_text_recognized"
            return OcrDocumentResult(
                status=partial_status,
                engine=cache_engine,
                local_only=True,
                pages=partial_pages,
                requested_pages=requested,
                recognized_pages=recognized_pages,
                empty_ocr_pages=empty_ocr_pages,
                failed_pages=[],
                timed_out_pages=[],
                skipped_limit_pages=skipped_limit_pages,
                duration_ms=partial_meta["duration_ms"],
                recognition_level_requested=partial_meta["recognition_level_requested"],
                recognition_level_used=partial_meta["recognition_level_used"],
                fallback_reason=partial_meta["fallback_reason"],
                low_confidence_threshold=low_confidence_threshold,
                limits=_build_limits_dict(
                    max_pages=max_pages,
                    page_timeout_s=page_timeout_s,
                    total_timeout_s=total_timeout_s,
                    low_confidence_threshold=low_confidence_threshold,
                    render_dpi=partial_meta["render_dpi"],
                    max_image_dimension=partial_meta["max_image_dimension"],
                ),
                limits_hit=limits_hit,
                warnings=warnings,
                unavailable_reason=unavail_msg,
                cached=True,
                helper_sha256=partial_meta["helper_sha256"],
                languages=partial_meta["languages"],
            )
        return OcrDocumentResult(
            status="unavailable",
            engine=active.engine,
            local_only=True,
            requested_pages=requested,
            duration_ms=0,
            recognition_level_requested="accurate",
            recognition_level_used=None,
            low_confidence_threshold=low_confidence_threshold,
            limits=_build_limits_dict(
                max_pages=max_pages,
                page_timeout_s=page_timeout_s,
                total_timeout_s=total_timeout_s,
                low_confidence_threshold=low_confidence_threshold,
            ),
            limits_hit=["platform_unavailable"],
            warnings=[unavailable_reason or "On-device PDF OCR is unavailable."],
            unavailable_reason=unavailable_reason or "On-device PDF OCR is unavailable.",
        )

    if partial_hit is not None:
        partial_pages, partial_meta = partial_hit
        remaining_target = [p for p in target_pages if p not in partial_pages]
        if remaining_target:
            fresh = active.recognize_pdf_pages(
                Path(pdf_path),
                remaining_target,
                max_pages=max_pages,
                page_timeout_s=page_timeout_s,
                total_timeout_s=total_timeout_s,
                low_confidence_threshold=low_confidence_threshold,
            )
            if fresh.local_only is not True:
                raise ValueError("Cloud or external OCR backends are prohibited; OCR must run strictly on-device.")
            merged_pages = {**partial_pages, **fresh.pages}
            recognized_pages = sorted(p for p, res in merged_pages.items() if res.observations)
            empty_ocr_pages = sorted(p for p, res in merged_pages.items() if not res.observations)
            failed_pages = sorted({p for p in fresh.failed_pages if p in remaining_target and p not in merged_pages})
            timed_out_pages = sorted(
                {p for p in fresh.timed_out_pages if p in remaining_target and p not in merged_pages and p not in failed_pages}
            )
            accounted = set(merged_pages) | set(failed_pages) | set(timed_out_pages)
            for p in target_pages:
                if p not in accounted:
                    failed_pages.append(p)
            failed_pages = sorted(set(failed_pages))
            limits_hit = list(fresh.limits_hit)
            warnings = list(fresh.warnings)
            if skipped_limit_pages and "max_pages" not in limits_hit:
                limits_hit.append("max_pages")
                warnings.append(
                    f"On-device OCR capped at {max_pages} image-only pages per PDF; "
                    f"{len(skipped_limit_pages)} remaining image-only "
                    f"{'page was' if len(skipped_limit_pages) == 1 else 'pages were'} not OCRed."
                )
            if recognized_pages:
                incomplete = bool(failed_pages or timed_out_pages or skipped_limit_pages or empty_ocr_pages)
                status = "partial" if incomplete else "completed"
            elif merged_pages and not failed_pages and not timed_out_pages and not skipped_limit_pages:
                status = "no_text_recognized"
            elif failed_pages or timed_out_pages:
                status = "failed"
            else:
                status = "no_text_recognized"
            result = OcrDocumentResult(
                status=status,
                engine=fresh.engine,
                local_only=True,
                pages=merged_pages,
                requested_pages=requested,
                recognized_pages=recognized_pages,
                empty_ocr_pages=empty_ocr_pages,
                failed_pages=failed_pages,
                timed_out_pages=timed_out_pages,
                skipped_limit_pages=skipped_limit_pages,
                duration_ms=partial_meta["duration_ms"] + fresh.duration_ms,
                recognition_level_requested=fresh.recognition_level_requested or partial_meta["recognition_level_requested"],
                recognition_level_used=fresh.recognition_level_used or partial_meta["recognition_level_used"],
                fallback_reason=fresh.fallback_reason or partial_meta["fallback_reason"],
                low_confidence_threshold=low_confidence_threshold,
                limits=dict(fresh.limits),
                limits_hit=list(dict.fromkeys(limits_hit)),
                warnings=list(dict.fromkeys(warnings)),
                unavailable_reason=fresh.unavailable_reason,
                cached=False,
                helper_sha256=fresh.helper_sha256 or partial_meta["helper_sha256"],
                languages=fresh.languages or partial_meta["languages"],
            )
        else:
            recognized_pages = sorted(p for p, res in partial_pages.items() if res.observations)
            empty_ocr_pages = sorted(p for p, res in partial_pages.items() if not res.observations)
            limits_hit = ["max_pages"] if skipped_limit_pages else []
            warnings = (
                [
                    f"On-device OCR capped at {max_pages} image-only pages per PDF; "
                    f"{len(skipped_limit_pages)} remaining image-only "
                    f"{'page was' if len(skipped_limit_pages) == 1 else 'pages were'} not OCRed."
                ]
                if skipped_limit_pages
                else []
            )
            if recognized_pages:
                status = "partial" if (empty_ocr_pages or skipped_limit_pages) else "completed"
            else:
                status = "no_text_recognized"
            result = OcrDocumentResult(
                status=status,
                engine=cache_engine,
                local_only=True,
                pages=partial_pages,
                requested_pages=requested,
                recognized_pages=recognized_pages,
                empty_ocr_pages=empty_ocr_pages,
                failed_pages=[],
                timed_out_pages=[],
                skipped_limit_pages=skipped_limit_pages,
                duration_ms=partial_meta["duration_ms"],
                recognition_level_requested=partial_meta["recognition_level_requested"],
                recognition_level_used=partial_meta["recognition_level_used"],
                fallback_reason=partial_meta["fallback_reason"],
                low_confidence_threshold=low_confidence_threshold,
                limits=_build_limits_dict(
                    max_pages=max_pages,
                    page_timeout_s=page_timeout_s,
                    total_timeout_s=total_timeout_s,
                    low_confidence_threshold=low_confidence_threshold,
                    render_dpi=partial_meta["render_dpi"],
                    max_image_dimension=partial_meta["max_image_dimension"],
                ),
                limits_hit=limits_hit,
                warnings=warnings,
                cached=True,
                helper_sha256=partial_meta["helper_sha256"],
                languages=partial_meta["languages"],
            )
    else:
        result = active.recognize_pdf_pages(
            Path(pdf_path),
            requested,
            max_pages=max_pages,
            page_timeout_s=page_timeout_s,
            total_timeout_s=total_timeout_s,
            low_confidence_threshold=low_confidence_threshold,
        )
        if result.local_only is not True:
            raise ValueError("Cloud or external OCR backends are prohibited; OCR must run strictly on-device.")

    if requested and cache_dir is not None and sha is not None:
        try:
            if result.timed_out_pages or result.failed_pages:
                if result.pages:
                    save_partial_ocr_cache(cache_dir, pdf_sha256=sha, result=result)
            else:
                save_ocr_cache(cache_dir, pdf_sha256=sha, result=result)
        except (OSError, UnicodeEncodeError):
            pass
    return result


def slice_block_ocr(ocr: dict[str, Any] | None, start: int, end: int) -> dict[str, Any] | None:
    """Project a block's OCR provenance onto a Unicode code-point sub-range ``[start, end)``."""
    if not isinstance(ocr, dict):
        return None
    updated = copy.deepcopy(ocr)
    raw_thresh = ocr.get("low_confidence_threshold", DEFAULT_LOW_CONFIDENCE_THRESHOLD)
    threshold = (
        float(raw_thresh)
        if isinstance(raw_thresh, (int, float))
        and not isinstance(raw_thresh, bool)
        and math.isfinite(float(raw_thresh))
        and 0.0 <= float(raw_thresh) <= 1.0
        else DEFAULT_LOW_CONFIDENCE_THRESHOLD
    )

    # Project per-observation spans when present and untruncated so slice confidence is exact.
    raw_seg_spans = ocr.get("segment_spans")
    seg_spans_truncated = bool(ocr.get("segment_spans_truncated"))
    shifted_seg_spans: list[dict[str, Any]] = []
    seg_confs: list[float] = []
    seg_weighted_sum = 0.0
    seg_total_weight = 0
    seg_spans_valid = isinstance(raw_seg_spans, list) and bool(raw_seg_spans) and not seg_spans_truncated
    if seg_spans_valid:
        assert isinstance(raw_seg_spans, list)
        for seg_span in raw_seg_spans:
            if not isinstance(seg_span, dict):
                seg_spans_valid = False
                break
            ss = seg_span.get("start")
            se = seg_span.get("end")
            sc = seg_span.get("confidence")
            if (
                isinstance(ss, bool)
                or isinstance(se, bool)
                or not isinstance(ss, int)
                or not isinstance(se, int)
                or ss < 0
                or se <= ss
                or isinstance(sc, bool)
                or not isinstance(sc, (int, float))
                or not math.isfinite(float(sc))
            ):
                seg_spans_valid = False
                break
            lo = max(start, ss)
            hi = min(end, se)
            if hi > lo:
                sval = float(sc)
                shifted_seg_spans.append(
                    {"start": lo - start, "end": hi - start, "confidence": _round_confidence(sval, threshold)}
                )
                seg_confs.append(sval)
                weight = hi - lo
                seg_weighted_sum += sval * weight
                seg_total_weight += weight
        if seg_spans_valid:
            updated["segment_spans"] = shifted_seg_spans
            updated["segment_count"] = len(shifted_seg_spans)
        else:
            updated["segment_spans"] = []
            updated["segment_spans_truncated"] = True

    raw_spans = ocr.get("low_confidence_spans")
    parent_low = bool(ocr.get("low_confidence"))
    low_seg_count = ocr.get("low_confidence_segment_count")
    spans_list = raw_spans if isinstance(raw_spans, list) else []
    spans_incomplete = bool(ocr.get("low_confidence_spans_truncated")) or (
        parent_low and not spans_list
    ) or (
        isinstance(low_seg_count, int)
        and not isinstance(low_seg_count, bool)
        and low_seg_count > len(spans_list)
    )
    if spans_list or parent_low:
        shifted: list[dict[str, Any]] = []
        confs: list[float] = []
        for span in spans_list:
            if not isinstance(span, dict):
                spans_incomplete = True
                continue
            sp_start = span.get("start")
            sp_end = span.get("end")
            if (
                isinstance(sp_start, bool)
                or isinstance(sp_end, bool)
                or not isinstance(sp_start, int)
                or not isinstance(sp_end, int)
                or sp_start < 0
                or sp_end <= sp_start
            ):
                spans_incomplete = True
                continue
            lo = max(start, sp_start)
            hi = min(end, sp_end)
            if hi > lo:
                item = copy.deepcopy(span)
                item["start"] = lo - start
                item["end"] = hi - start
                shifted.append(item)
                conf = span.get("confidence")
                if isinstance(conf, (int, float)) and not isinstance(conf, bool) and math.isfinite(float(conf)):
                    confs.append(float(conf))
        if shifted:
            updated["low_confidence_spans"] = shifted
            updated["low_confidence_segment_count"] = len(shifted)
            updated["low_confidence"] = True
            if spans_incomplete:
                updated["low_confidence_spans_truncated"] = True
            parent_min = ocr.get("min_confidence")
            if spans_incomplete and isinstance(parent_min, (int, float)) and not isinstance(parent_min, bool) and math.isfinite(float(parent_min)):
                confs.append(float(parent_min))
            if confs:
                slice_min = _round_confidence(min(confs), threshold)
                updated["min_confidence"] = slice_min
                if seg_spans_valid and seg_total_weight > 0:
                    slice_mean = _round_confidence(seg_weighted_sum / seg_total_weight, threshold)
                    updated["confidence"] = max(slice_mean, slice_min)
                else:
                    base_conf = ocr.get("confidence")
                    if isinstance(base_conf, (int, float)) and not isinstance(base_conf, bool) and math.isfinite(float(base_conf)):
                        updated["confidence"] = round(max(float(base_conf), slice_min), 3)
        elif spans_incomplete and parent_low:
            # Fail closed: truncated/missing span coverage cannot prove this sub-range is clean.
            updated["low_confidence_spans"] = []
            updated["low_confidence"] = True
            updated["low_confidence_spans_truncated"] = True
        else:
            # Exhaustive span list had no overlap with this selected sub-range.
            updated["low_confidence_spans"] = []
            updated["low_confidence_segment_count"] = 0
            updated["low_confidence"] = False
            if seg_spans_valid and seg_confs:
                clean_min = max(round(threshold, 3), _round_confidence(min(seg_confs), threshold))
                clean_mean = _round_confidence(seg_weighted_sum / seg_total_weight, threshold)
                updated["min_confidence"] = clean_min
                updated["confidence"] = max(clean_mean, clean_min)
            else:
                # Without per-observation spans, report only the verified lower bound (threshold)
                # rather than inflating min_confidence to the parent block's weighted average.
                clean_min = round(threshold, 3)
                updated["min_confidence"] = clean_min
                base_conf = ocr.get("confidence")
                if isinstance(base_conf, (int, float)) and not isinstance(base_conf, bool) and math.isfinite(float(base_conf)):
                    updated["confidence"] = round(max(float(base_conf), clean_min), 3)
                else:
                    updated["confidence"] = clean_min
    elif seg_spans_valid and seg_confs:
        slice_min = _round_confidence(min(seg_confs), threshold)
        slice_mean = _round_confidence(seg_weighted_sum / seg_total_weight, threshold)
        updated["min_confidence"] = slice_min
        updated["confidence"] = max(slice_mean, slice_min)
    return updated


def summarize_blocks_ocr(blocks: Iterable[dict[str, Any]]) -> dict[str, Any] | None:
    """Summarize OCR provenance and low-confidence blocks across an iterable of blocks."""
    ocr_block_count = 0
    low_block_count = 0
    low_block_ids: list[str] = []
    low_pages: list[int] = []
    low_pages_seen: set[int] = set()
    min_text_conf: float | None = None
    min_text_threshold: float = DEFAULT_LOW_CONFIDENCE_THRESHOLD
    min_folio_conf: float | None = None
    min_folio_threshold: float = DEFAULT_LOW_CONFIDENCE_THRESHOLD
    engines: set[str] = set()
    levels: set[str] = set()
    low_folio = False
    for b in blocks:
        if (
            not isinstance(b, dict)
            or b.get("kind") == "pagebreak"
            or not (b.get("text_source") == "ocr" or isinstance(b.get("ocr"), dict))
        ):
            continue
        ocr_block_count += 1
        ocr = b.get("ocr") if isinstance(b.get("ocr"), dict) else {}
        raw_bt = ocr.get("low_confidence_threshold", DEFAULT_LOW_CONFIDENCE_THRESHOLD)
        block_thresh = (
            float(raw_bt)
            if isinstance(raw_bt, (int, float))
            and not isinstance(raw_bt, bool)
            and math.isfinite(float(raw_bt))
            and 0.0 <= float(raw_bt) <= 1.0
            else DEFAULT_LOW_CONFIDENCE_THRESHOLD
        )
        if ocr.get("engine"):
            engines.add(str(ocr["engine"]))
        if ocr.get("recognition_level"):
            levels.add(str(ocr["recognition_level"]))
        loc = b.get("locator") if isinstance(b.get("locator"), dict) else {}
        pdf_page = loc.get("pdf_page")
        valid_page = isinstance(pdf_page, int) and not isinstance(pdf_page, bool)
        ev = loc.get("printed_page_evidence") if isinstance(loc.get("printed_page_evidence"), dict) else {}
        if ev.get("ocr_low_confidence"):
            low_folio = True
            fc = ev.get("ocr_confidence")
            if isinstance(fc, (int, float)) and not isinstance(fc, bool) and math.isfinite(float(fc)):
                fval = float(fc)
                if min_folio_conf is None or fval < min_folio_conf:
                    min_folio_conf = fval
                    min_folio_threshold = block_thresh
            if valid_page and pdf_page not in low_pages_seen:
                low_pages_seen.add(pdf_page)
                if len(low_pages) < 20:
                    low_pages.append(pdf_page)
        mc = ocr.get("min_confidence", ocr.get("confidence"))
        if isinstance(mc, (int, float)) and not isinstance(mc, bool) and math.isfinite(float(mc)):
            mval = float(mc)
            if min_text_conf is None or mval < min_text_conf:
                min_text_conf = mval
                min_text_threshold = block_thresh
        if ocr.get("low_confidence"):
            low_block_count += 1
            if b.get("id") and len(low_block_ids) < 20:
                low_block_ids.append(str(b["id"]))
            if valid_page and pdf_page not in low_pages_seen:
                low_pages_seen.add(pdf_page)
                if len(low_pages) < 20:
                    low_pages.append(pdf_page)
    if ocr_block_count == 0:
        return None
    rounded_text = _round_confidence(min_text_conf, min_text_threshold) if min_text_conf is not None else None
    rounded_folio = _round_confidence(min_folio_conf, min_folio_threshold) if min_folio_conf is not None else None
    all_rounded = [v for v in (rounded_text, rounded_folio) if v is not None]
    return {
        "has_ocr": True,
        "ocr_block_count": ocr_block_count,
        "low_confidence": bool(low_block_count > 0 or low_folio),
        "low_confidence_text": bool(low_block_count > 0),
        "low_confidence_block_count": low_block_count,
        "low_confidence_block_ids": low_block_ids,
        "low_confidence_pages": low_pages,
        "low_confidence_folio": low_folio,
        "min_confidence": min(all_rounded) if all_rounded else None,
        "min_text_confidence": rounded_text,
        "min_folio_confidence": rounded_folio,
        "engines": sorted(engines),
        "recognition_levels": sorted(levels),
    }
