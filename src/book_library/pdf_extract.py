"""Read-only extraction for text-layer and on-device OCR PDFs with provenance.

Original PDF bytes are never modified and external resources or scripts are never
executed. Printed page labels from PDF ``/PageLabels`` or detected margin folios
are recorded strictly as unverified page evidence distinct from 1-based PDF page
indices (``locator.pdf_page``). Image-only PDF pages are recognized strictly
on-device via the macOS Vision framework (never a cloud service) when available,
with per-region confidence recorded and low-confidence blocks flagged. When
on-device OCR is unavailable or yields no readable text, those pages are
reported explicitly as needing OCR rather than silently indexed empty.
"""
from __future__ import annotations

import copy
from dataclasses import dataclass, replace
import errno
import math
import os
from pathlib import Path
import re
import stat
import statistics
import string
from typing import Any

from pypdf import PdfReader
from pypdf.errors import PyPdfError
from pypdf.generic import (
    ArrayObject,
    ByteStringObject,
    ContentStream,
    DictionaryObject,
    IndirectObject,
    NameObject,
    NullObject,
    NumberObject,
    TextStringObject,
)

from .citations import FORBIDDEN_PAGE_LABEL_RE
from .extract import ExtractionError, _Output, _normalized
from .pdf_ocr import (
    DEFAULT_LOW_CONFIDENCE_THRESHOLD,
    DEFAULT_MAX_OCR_PAGES,
    OcrBackend,
    OcrDocumentResult,
    OcrPageResult,
    _require_finite_float,
    _require_strict_int,
    _round_confidence,
    is_non_text_graphic_artifact,
    run_pdf_ocr,
)

MAX_PDF_BYTES = 512 * 1024 * 1024
MAX_PDF_PAGES = 10_000
MAX_PDF_CHARS = 50_000_000
MAX_NUMBER_TREE_NODES = 2_000
MAX_PAGE_LABEL_ENTRIES = 20_000
MAX_DEREF_HOPS = 32
MAX_OUTLINE_ENTRIES = 5_000
MAX_OUTLINE_DEPTH = 12
MAX_PAGE_LABEL_LENGTH = 80
MAX_ROMAN_NUMERAL = 3_999

_ROMAN_RE = re.compile(
    r"^(?=[ivxlcdm]+$)m{0,3}(?:cm|cd|d?c{0,3})(?:xc|xl|l?x{0,3})(?:ix|iv|v?i{0,3})$",
    re.IGNORECASE,
)
_STANDALONE_FOLIO_RE = re.compile(
    r"^\s*(?:[-–—·•|]\s*)?(\d{1,4}|[ivxlcdm]{1,10})(?:\s*[-–—·•|])?\s*$",
    re.IGNORECASE,
)
_PREFIXED_FOLIO_RE = re.compile(
    r"^\s*(?:p\.?|pp\.?|page)\s*(\d{1,4}|[ivxlcdm]{1,10})\s*$",
    re.IGNORECASE,
)
_HEADER_LEADING_FOLIO_RE = re.compile(
    r"^\s*(\d{1,4}|[ivxlcdm]{1,10})(?:\s{2,}|\t|\s*[|·•—–]\s+)(.{2,100}?)\s*$",
    re.IGNORECASE,
)
_HEADER_TRAILING_FOLIO_RE = re.compile(
    r"^\s*(.{2,100}?)(?:\s{2,}|\t|\s+[|·•—–]\s*)(\d{1,4}|[ivxlcdm]{1,10})\s*$",
    re.IGNORECASE,
)
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_SURROGATE_RE = re.compile(r"[\ud800-\udfff]")
_BOLD_FONT_RE = re.compile(r"(?:bold|black|heavy|demi|semibold|extrabold)", re.IGNORECASE)
_INLINE_IMAGE_RE = re.compile(rb"(?:^|[\s\r\n])BI[\s\r\n]")


@dataclass
class _Span:
    x0: float
    x1: float
    y: float
    font_size: float
    font_name: str
    is_bold: bool
    text: str
    max_x1: float | None = None


@dataclass
class _Segment:
    x0: float
    x1: float
    y: float
    font_size: float
    font_name: str
    is_bold: bool
    text: str
    raw_text: str = ""
    text_source: str = "text_layer"
    ocr_confidence: float | None = None
    ocr_bbox: list[float] | None = None
    ocr_subspans: list[tuple[int, int, float, list[float] | None]] | None = None


@dataclass
class _PageLayout:
    pdf_page: int
    width: float
    height: float
    char_count: int
    image_count: int
    has_inline_image: bool
    has_text_layer: bool
    needs_ocr: bool
    segments: list[_Segment]
    text_source: str = "text_layer"
    ocr_attempted: bool = False
    ocr_recognition_level: str | None = None


def _clean_text(value: Any, *, keep_newlines: bool = False) -> str:
    if value is None or isinstance(value, NullObject):
        return ""
    text = str(value).replace("\r\n", "\n").replace("\r", "\n")
    text = _SURROGATE_RE.sub("", text)
    text = _CONTROL_RE.sub("", text)
    if not keep_newlines:
        text = text.replace("\n", " ")
    return text


def _pdf_str(value: Any) -> str | None:
    """Return a decoded string from a PDF string object, rejecting null/names/containers."""
    resolved = _deref(value)
    if resolved is None or isinstance(resolved, (NullObject, NameObject)):
        return None
    if isinstance(resolved, (str, TextStringObject)):
        return str(resolved)
    if isinstance(resolved, ByteStringObject):
        raw = bytes(resolved)
        if raw.startswith(b"\xfe\xff"):
            return raw[2:].decode("utf-16-be", errors="replace")
        if raw.startswith(b"\xff\xfe"):
            return raw[2:].decode("utf-16-le", errors="replace")
        if raw.startswith(b"\xef\xbb\xbf"):
            return raw[3:].decode("utf-8", errors="replace")
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            return raw.decode("latin-1", errors="replace")
    return None


def _roman_to_int(token: str) -> int | None:
    if not token or not _ROMAN_RE.fullmatch(token):
        return None
    values = {"I": 1, "V": 5, "X": 10, "L": 50, "C": 100, "D": 500, "M": 1000}
    total = 0
    prev = 0
    for ch in reversed(token.upper()):
        val = values[ch]
        if val < prev:
            total -= val
        else:
            total += val
            prev = val
    return total if 1 <= total <= 399 else None


def _int_to_roman(num: int, *, lower: bool = False) -> str | None:
    if num <= 0 or num > MAX_ROMAN_NUMERAL:
        return None
    table = [
        (1000, "M"), (900, "CM"), (500, "D"), (400, "CD"),
        (100, "C"), (90, "XC"), (50, "L"), (40, "XL"),
        (10, "X"), (9, "IX"), (5, "V"), (4, "IV"), (1, "I"),
    ]
    parts: list[str] = []
    remaining = num
    for value, symbol in table:
        count, remaining = divmod(remaining, value)
        if count:
            parts.append(symbol * count)
    result = "".join(parts)
    return result.lower() if lower else result


def _int_to_letters(num: int, *, lower: bool = False) -> str | None:
    if num <= 0:
        return None
    reps, pos = divmod(num - 1, 26)
    length = reps + 1
    if length > MAX_PAGE_LABEL_LENGTH:
        return None
    alphabet = string.ascii_lowercase if lower else string.ascii_uppercase
    return alphabet[pos] * length


def _deref(obj: Any, *, max_hops: int = MAX_DEREF_HOPS) -> Any:
    seen_refs: set[tuple[int, int]] = set()
    seen_ids: set[int] = set()
    current = obj
    hops = 0
    while isinstance(current, IndirectObject):
        if hops >= max_hops:
            return None
        hops += 1
        idnum = getattr(current, "idnum", None)
        generation = getattr(current, "generation", None)
        if isinstance(idnum, int) and isinstance(generation, int):
            ref_key = (idnum, generation)
            if ref_key in seen_refs:
                return None
            seen_refs.add(ref_key)
        else:
            ident = id(current)
            if ident in seen_ids:
                return None
            seen_ids.add(ident)
        try:
            current = current.get_object()
        except Exception:
            return None
    return current


def _extract_explicit_page_labels(reader: PdfReader, page_count: int) -> tuple[bool, dict[int, str]]:
    """Parse an explicit PDF ``/PageLabels`` number tree without fabricating defaults.

    Returns ``(has_tree, {page_index: label})``. When ``/PageLabels`` is absent from
    the document catalog, ``has_tree`` is ``False`` and the returned mapping is empty.
    """
    root = _deref(reader.root_object)
    if not isinstance(root, DictionaryObject) or "/PageLabels" not in root:
        return False, {}
    tree = _deref(root.get("/PageLabels"))
    if not isinstance(tree, DictionaryObject):
        return False, {}

    ranges: dict[int, DictionaryObject] = {}
    visited_refs: set[tuple[int, int]] = set()
    visited_objs: set[int] = set()
    nodes_seen = 0
    entries_seen = 0

    def walk(node: Any, depth: int = 0) -> None:
        nonlocal nodes_seen, entries_seen
        if depth > 32 or nodes_seen >= MAX_NUMBER_TREE_NODES or entries_seen >= MAX_PAGE_LABEL_ENTRIES:
            return
        if isinstance(node, IndirectObject):
            idnum = getattr(node, "idnum", None)
            gen = getattr(node, "generation", None)
            if isinstance(idnum, int) and isinstance(gen, int):
                ref_key = (idnum, gen)
                if ref_key in visited_refs:
                    return
                visited_refs.add(ref_key)
        resolved = _deref(node)
        if not isinstance(resolved, DictionaryObject):
            return
        obj_id = id(resolved)
        if obj_id in visited_objs:
            return
        visited_objs.add(obj_id)
        nodes_seen += 1

        nums = _deref(resolved.get("/Nums"))
        if isinstance(nums, ArrayObject):
            for idx in range(0, len(nums) - 1, 2):
                if entries_seen >= MAX_PAGE_LABEL_ENTRIES:
                    break
                entries_seen += 1
                raw_key = _deref(nums[idx])
                raw_val = _deref(nums[idx + 1])
                if isinstance(raw_key, (int, NumberObject)) and not isinstance(raw_key, bool):
                    page_idx = int(raw_key)
                    if page_idx >= 0 and isinstance(raw_val, DictionaryObject):
                        ranges[page_idx] = raw_val
        kids = _deref(resolved.get("/Kids"))
        if isinstance(kids, ArrayObject):
            for kid in kids:
                if nodes_seen >= MAX_NUMBER_TREE_NODES or entries_seen >= MAX_PAGE_LABEL_ENTRIES:
                    break
                walk(kid, depth + 1)

    walk(tree)
    if not ranges:
        return True, {}

    sorted_starts = sorted(ranges)
    labels: dict[int, str] = {}
    range_pos = -1
    for page_idx in range(page_count):
        while range_pos + 1 < len(sorted_starts) and sorted_starts[range_pos + 1] <= page_idx:
            range_pos += 1
        if range_pos < 0:
            continue
        start_idx = sorted_starts[range_pos]
        spec = ranges[start_idx]
        raw_style = _deref(spec.get("/S"))
        style = None if (raw_style is None or isinstance(raw_style, NullObject)) else str(raw_style)
        raw_prefix = _pdf_str(spec.get("/P"))
        prefix = _clean_text(raw_prefix) if raw_prefix is not None else ""
        start_num = 1
        if "/St" in spec:
            raw_start = _deref(spec.get("/St"))
            if raw_start is not None and not isinstance(raw_start, NullObject):
                if not isinstance(raw_start, (int, NumberObject)) or isinstance(raw_start, bool):
                    continue
                parsed_start = int(raw_start)
                if parsed_start < 1:
                    continue
                start_num = parsed_start
        num = start_num + (page_idx - start_idx)
        suffix: str | None = ""
        if style == "/D":
            suffix = str(num)
        elif style == "/R":
            suffix = _int_to_roman(num, lower=False)
        elif style == "/r":
            suffix = _int_to_roman(num, lower=True)
        elif style == "/A":
            suffix = _int_to_letters(num, lower=False)
        elif style == "/a":
            suffix = _int_to_letters(num, lower=True)
        elif style is not None:
            # Unknown numbering style; do not fabricate a fallback number.
            suffix = None
        if suffix is None:
            continue
        label = _normalized(prefix + suffix)[:MAX_PAGE_LABEL_LENGTH]
        if label:
            labels[page_idx] = label
    return True, labels


def _page_resources(page: Any) -> DictionaryObject | None:
    """Resolve page or inherited /Parent /Resources dictionary (PDF spec §7.7.3.4)."""
    current_node = page
    visited_nodes: set[int] = set()
    for _ in range(16):
        resolved_node = _deref(current_node)
        if not isinstance(resolved_node, DictionaryObject) or id(resolved_node) in visited_nodes:
            break
        visited_nodes.add(id(resolved_node))
        if "/Resources" in resolved_node:
            res = _deref(resolved_node.get("/Resources"))
            return res if isinstance(res, DictionaryObject) else None
        current_node = resolved_node.get("/Parent")
    return None


def _count_page_images(page: Any) -> tuple[int, bool]:
    """Count painted /Image XObject invocations and inline images without decoding image bytes."""
    image_count = 0
    has_inline_image = False
    ops_seen = 0
    max_ops = 200_000
    root_resources = _page_resources(page)

    def scan_stream(
        stream_obj: Any,
        resources: DictionaryObject | None,
        depth: int,
        active_forms: set[int],
    ) -> None:
        nonlocal image_count, has_inline_image, ops_seen
        if stream_obj is None or depth > 5 or ops_seen >= max_ops:
            return
        try:
            content = ContentStream(stream_obj, getattr(page, "pdf", None))
            operations = content.operations
        except Exception:
            try:
                raw = stream_obj.get_data()
                if isinstance(raw, bytes) and _INLINE_IMAGE_RE.search(raw[:262_144]):
                    has_inline_image = True
            except Exception:
                pass
            return
        xobjects = _deref(resources.get("/XObject")) if isinstance(resources, DictionaryObject) else None
        for operands, operator in operations:
            ops_seen += 1
            if ops_seen > max_ops:
                break
            if operator in (b"INLINE IMAGE", b"BI"):
                has_inline_image = True
            elif operator == b"Do" and operands and isinstance(xobjects, DictionaryObject):
                xobj = _deref(xobjects.get(operands[0]))
                if not isinstance(xobj, DictionaryObject):
                    continue
                subtype = str(_deref(xobj.get("/Subtype")) or "")
                if subtype == "/Image":
                    image_count += 1
                elif subtype == "/Form":
                    xobj_id = id(xobj)
                    if xobj_id in active_forms:
                        continue
                    form_res = _deref(xobj.get("/Resources"))
                    next_res = form_res if isinstance(form_res, DictionaryObject) else resources
                    active_forms.add(xobj_id)
                    try:
                        scan_stream(xobj, next_res, depth + 1, active_forms)
                    finally:
                        active_forms.discard(xobj_id)

    try:
        contents = page.get_contents()
    except Exception:
        contents = None
    scan_stream(contents, root_resources, 0, set())
    return image_count, has_inline_image


_IDENTITY_MATRIX = [1.0, 0.0, 0.0, 1.0, 0.0, 0.0]


def _mat_mul(m1: list[float], m2: list[float]) -> list[float]:
    """Compose two 2D affine PDF matrices in row-vector order (m1 then m2)."""
    a1, b1, c1, d1, e1, f1 = (float(v) for v in m1[:6])
    a2, b2, c2, d2, e2, f2 = (float(v) for v in m2[:6])
    return [
        a1 * a2 + b1 * c2,
        a1 * b2 + b1 * d2,
        c1 * a2 + d1 * c2,
        c1 * b2 + d1 * d2,
        e1 * a2 + f1 * c2 + e2,
        e1 * b2 + f1 * d2 + f2,
    ]


def _transform_matrix(cm: list[float], tm: list[float]) -> tuple[float, float, float, float]:
    """Compute composite TM × CTM origin and axis scales."""
    a, b, c, d, e, f = _mat_mul(tm, cm)
    return e, f, math.hypot(c, d) or 1.0, math.hypot(a, b) or 1.0


def _normalize_coords(
    x: float,
    y: float,
    left: float,
    bottom: float,
    right: float,
    top: float,
    rotation: int,
) -> tuple[float, float, float, float]:
    width = max(1.0, right - left)
    height = max(1.0, top - bottom)
    rot = rotation % 360
    if rot == 90:
        return y - bottom, right - x, height, width
    if rot == 180:
        return right - x, top - y, width, height
    if rot == 270:
        return top - y, x - left, height, width
    return x - left, y - bottom, width, height


_NARROW_CHARS = frozenset("iljtfrI1.,;:'\"!| ")
_WIDE_CHARS = frozenset("mwMW@#%&")


def _estimate_width(text: str, font_size: float) -> float:
    total = 0.0
    for ch in text:
        if ch in _NARROW_CHARS:
            total += 0.28
        elif ch in _WIDE_CHARS:
            total += 0.72
        elif "A" <= ch <= "Z":
            total += 0.62
        else:
            total += 0.46
    return max(total * font_size, font_size * 0.5)


def _split_same_bt_jumps(
    text: str,
    jump_xs: list[float],
    layout_lines: list[list[str]] | None,
) -> list[tuple[float, str]] | None:
    """Split a merged pypdf plain-mode flush using layout-mode column gaps."""
    if not layout_lines or len(jump_xs) < 2:
        return None
    target_norm = _normalized(text)
    if not target_norm:
        return None
    sorted_xs = sorted(jump_xs)
    leading_space = " " if text[:1].isspace() else ""
    trailing_space = " " if text[-1:].isspace() else ""

    def _finish(pieces: list[str]) -> list[tuple[float, str]]:
        out = list(pieces)
        if leading_space and out and not out[0].startswith(" "):
            out[0] = leading_space + out[0]
        if trailing_space and out and not out[-1].endswith(" "):
            out[-1] = out[-1] + trailing_space
        return list(zip(sorted_xs, out))

    k = len(sorted_xs)
    for parts in layout_lines:
        if len(parts) == k and _normalized(" ".join(parts)) == target_norm:
            return _finish(parts)
    # Handle mid-line font switches inside a single BT block where earlier flushes
    # already emitted the leading prefix of the first column or later flushes emit
    # the trailing suffix of the last column.
    for parts in layout_lines:
        if len(parts) < k:
            continue
        tail = parts[-k:]
        rest_norm = _normalized(" ".join(tail[1:]))
        if rest_norm and target_norm.endswith(" " + rest_norm):
            left_piece = target_norm[: -(len(rest_norm) + 1)].strip()
            if left_piece and _normalized(tail[0]).endswith(left_piece):
                return _finish([left_piece, *tail[1:]])
        head = parts[:k]
        lead_norm = _normalized(" ".join(head[:-1]))
        if lead_norm and target_norm.startswith(lead_norm + " "):
            right_piece = target_norm[len(lead_norm) + 1 :].strip()
            if right_piece and _normalized(head[-1]).startswith(right_piece):
                return _finish([*head[:-1], right_piece])
    if k == 2:
        for parts in layout_lines:
            if len(parts) < 2:
                continue
            for idx in range(len(parts) - 1):
                left_norm = _normalized(parts[idx])
                right_norm = _normalized(parts[idx + 1])
                pos = target_norm.find(" ")
                while pos != -1:
                    left_piece = target_norm[:pos].strip()
                    right_piece = target_norm[pos + 1 :].strip()
                    if (
                        left_piece
                        and right_piece
                        and left_norm.endswith(left_piece)
                        and right_norm.startswith(right_piece)
                    ):
                        return _finish([left_piece, right_piece])
                    pos = target_norm.find(" ", pos + 1)
    return None


def _rect_bounds(box: Any) -> tuple[float, float, float, float] | None:
    """Return normalized finite ``(left, bottom, right, top)`` bounds or ``None``."""
    if box is None:
        return None
    try:
        x0 = float(box.left)
        y0 = float(box.bottom)
        x1 = float(box.right)
        y1 = float(box.top)
    except Exception:
        return None
    if not (math.isfinite(x0) and math.isfinite(y0) and math.isfinite(x1) and math.isfinite(y1)):
        return None
    left, right = (x0, x1) if x0 <= x1 else (x1, x0)
    bottom, top = (y0, y1) if y0 <= y1 else (y1, y0)
    if right <= left or top <= bottom:
        return None
    return left, bottom, right, top


def _page_visible_bounds(page: Any) -> tuple[float, float, float, float]:
    """Return visible page bounds as ``CropBox ∩ MediaBox`` (PDF §14.11.2)."""
    media_bounds: tuple[float, float, float, float] | None = None
    try:
        media_bounds = _rect_bounds(page.mediabox)
    except Exception:
        media_bounds = None

    crop_bounds: tuple[float, float, float, float] | None = None
    try:
        crop_bounds = _rect_bounds(getattr(page, "cropbox", None))
    except Exception:
        crop_bounds = None

    if media_bounds is not None and crop_bounds is not None:
        left = max(media_bounds[0], crop_bounds[0])
        bottom = max(media_bounds[1], crop_bounds[1])
        right = min(media_bounds[2], crop_bounds[2])
        top = min(media_bounds[3], crop_bounds[3])
        if right > left and top > bottom:
            return left, bottom, right, top
        return media_bounds
    if media_bounds is not None:
        return media_bounds
    if crop_bounds is not None:
        return crop_bounds
    raise ExtractionError("PDF page has missing or invalid MediaBox dimensions.")


def _extract_page_spans(
    page: Any,
    char_budget: list[int] | None = None,
) -> tuple[list[_Span], float, float]:
    left, bottom, right, top = _page_visible_bounds(page)
    try:
        rotation = int(page.rotation or 0) % 360
    except (TypeError, ValueError):
        rotation = 0
    _, _, page_width, page_height = _normalize_coords(left, bottom, left, bottom, right, top, rotation)
    if not (math.isfinite(page_width) and math.isfinite(page_height) and page_width > 0 and page_height > 0):
        raise ExtractionError("PDF page has non-finite or non-positive visible dimensions.")

    pending_ops: list[tuple[float, float]] = []
    raw_flushes: list[tuple[str, float, float, float, str, bool, list[tuple[float, float]]]] = []
    root_resources = _page_resources(page)
    # Track enclosing world CTM and active /Resources across nested Form XObject `Do` calls.
    form_stack: list[tuple[list[float], DictionaryObject | None]] = [(_IDENTITY_MATRIX, root_resources)]
    do_frames: list[dict[str, Any]] = []

    def _form_matrix(xobj: DictionaryObject) -> list[float]:
        raw_mat = _deref(xobj.get("/Matrix"))
        if isinstance(raw_mat, ArrayObject) and len(raw_mat) >= 6:
            try:
                vals = [float(_deref(v)) for v in raw_mat[:6]]
                if all(math.isfinite(v) for v in vals):
                    return vals
            except (TypeError, ValueError):
                pass
        return _IDENTITY_MATRIX

    def _activate_pending_do() -> None:
        if not do_frames or do_frames[-1]["pending"] is None:
            return
        operands, outer_cm = do_frames[-1]["pending"]
        do_frames[-1]["pending"] = None
        enclosing_cm, active_res = form_stack[-1]
        world_outer_cm = _mat_mul(outer_cm, enclosing_cm)
        xobj = None
        if operands and isinstance(active_res, DictionaryObject):
            xobjects = _deref(active_res.get("/XObject"))
            if isinstance(xobjects, DictionaryObject):
                xobj = _deref(xobjects.get(operands[0]))
        form_mat = _form_matrix(xobj) if isinstance(xobj, DictionaryObject) else _IDENTITY_MATRIX
        form_res = _deref(xobj.get("/Resources")) if isinstance(xobj, DictionaryObject) else None
        next_res = form_res if isinstance(form_res, DictionaryObject) else active_res
        form_stack.append((_mat_mul(form_mat, world_outer_cm), next_res))
        do_frames[-1]["pushed"] = True

    def _world_cm(cm: list[float]) -> list[float]:
        enclosing_cm = form_stack[-1][0]
        if enclosing_cm is _IDENTITY_MATRIX:
            return cm
        return _mat_mul(cm, enclosing_cm)

    def on_op_before(operator: bytes, operands: Any, cm: list[float], tm: list[float]) -> None:
        _activate_pending_do()
        if operator == b"Do":
            try:
                cm_copy = [float(v) for v in cm[:6]]
            except (TypeError, ValueError):
                cm_copy = list(_IDENTITY_MATRIX)
            do_frames.append({"pending": (operands, cm_copy), "pushed": False})
            return
        if operator in (b"Tj", b"TJ", b"'", b'"'):
            if len(pending_ops) >= 4096:
                return
            try:
                x, y, _, _ = _transform_matrix(_world_cm(cm), tm)
                nx, ny, _, _ = _normalize_coords(x, y, left, bottom, right, top, rotation)
                if math.isfinite(nx) and math.isfinite(ny):
                    pending_ops.append((nx, ny))
            except (TypeError, ValueError, IndexError):
                pass
        elif operator == b"BT":
            pending_ops.clear()

    def on_op_after(operator: bytes, _operands: Any, _cm: list[float], _tm: list[float]) -> None:
        if operator == b"Do" and do_frames:
            frame = do_frames.pop()
            if frame["pushed"] and len(form_stack) > 1:
                form_stack.pop()

    def on_text(text: str, cm: list[float], tm: list[float], font_dict: Any, font_size: float) -> None:
        ops_snapshot = list(pending_ops)
        pending_ops.clear()
        cleaned = _clean_text(text, keep_newlines=True).strip("\n")
        if not cleaned.strip():
            return
        if char_budget is not None:
            char_budget[0] += len(cleaned.strip())
            if char_budget[0] > MAX_PDF_CHARS:
                raise ExtractionError("PDF extracted text exceeds the safety character limit.")
        try:
            x, y, scale_y, _ = _transform_matrix(_world_cm(cm), tm)
            nx, ny, _, _ = _normalize_coords(x, y, left, bottom, right, top, rotation)
        except (TypeError, ValueError, IndexError):
            return
        if not (math.isfinite(nx) and math.isfinite(ny) and math.isfinite(scale_y)):
            return
        try:
            eff_size = abs(float(font_size or 12.0)) * scale_y
        except (TypeError, ValueError):
            eff_size = 12.0
        if not math.isfinite(eff_size) or eff_size <= 0.1:
            eff_size = 12.0
        font_name = ""
        if isinstance(font_dict, dict):
            font_name = str(font_dict.get("/BaseFont") or font_dict.get("/Name") or "")
        is_bold = bool(_BOLD_FONT_RE.search(font_name))
        raw_flushes.append((cleaned, nx, ny, eff_size, font_name, is_bold, ops_snapshot))

    page.extract_text(
        visitor_operand_before=on_op_before,
        visitor_operand_after=on_op_after,
        visitor_text=on_text,
    )

    # Lazily consult pypdf layout mode ONLY if a flush contains a wide same-baseline
    # horizontal jump inside a single BT...ET block (interleaved multi-column PDFs).
    layout_lines: list[list[str]] | None = None

    def get_layout_lines() -> list[list[str]]:
        nonlocal layout_lines
        if layout_lines is None:
            layout_lines = []
            try:
                rendered = page.extract_text(extraction_mode="layout") or ""
                for line in rendered.splitlines():
                    if not line.strip():
                        continue
                    parts = [p.strip() for p in re.split(r" {4,}", line.strip()) if p.strip()]
                    if len(parts) >= 2:
                        layout_lines.append(parts)
            except Exception:
                layout_lines = []
        return layout_lines

    def _span_visible(x0: float, x1: float, y: float, size: float) -> bool:
        if not (math.isfinite(x0) and math.isfinite(x1) and math.isfinite(y) and math.isfinite(size)):
            return False
        y_bottom_tol = min(max(size * 0.4, 3.0), 18.0)
        y_top_tol = min(max(size * 0.25, 3.0), 12.0)
        if y < -y_bottom_tol or y > page_height + y_top_tol:
            return False
        if x0 >= page_width - 1.0 or x1 <= 1.0:
            return False
        return True

    spans: list[_Span] = []
    for cleaned, nx, ny, eff_size, font_name, is_bold, ops in raw_flushes:
        # Check for large horizontal jumps on the same baseline within this flush.
        same_line_xs: list[float] = []
        if len(ops) >= 2 and "\n" not in cleaned:
            base_y = ops[0][1]
            same_y = [op_x for op_x, op_y in ops if abs(op_y - base_y) <= max(2.0, eff_size * 0.5)]
            if len(same_y) >= 2:
                ordered_xs = sorted(same_y)
                clusters = [ordered_xs[0]]
                jump_threshold = max(eff_size * 2.5, 28.0)
                for candidate_x in ordered_xs[1:]:
                    if candidate_x - clusters[-1] >= jump_threshold:
                        clusters.append(candidate_x)
                if len(clusters) >= 2:
                    same_line_xs = clusters
        if same_line_xs:
            split = _split_same_bt_jumps(cleaned, same_line_xs, get_layout_lines())
            if split:
                split_guard = max(eff_size * 1.4, 13.0)
                for idx_piece, (col_x, piece) in enumerate(split):
                    est = _estimate_width(piece, eff_size)
                    raw_x1 = col_x + est
                    if not _span_visible(col_x, raw_x1, ny, eff_size):
                        continue
                    max_x1: float | None = None
                    if idx_piece + 1 < len(split):
                        next_col_x = split[idx_piece + 1][0]
                        if next_col_x - split_guard > col_x:
                            max_x1 = min(page_width, next_col_x - split_guard)
                    span_x0 = max(0.0, col_x)
                    span_x1 = min(page_width, raw_x1)
                    if max_x1 is not None:
                        span_x1 = min(span_x1, max_x1)
                    if span_x1 <= span_x0:
                        span_x1 = min(page_width, span_x0 + max(eff_size * 0.5, 1.0))
                    spans.append(_Span(span_x0, span_x1, ny, eff_size, font_name, is_bold, piece, max_x1=max_x1))
                continue
        lines = [line for line in cleaned.split("\n") if line.strip()]
        for idx, line in enumerate(lines):
            line_y = ny - idx * eff_size * 1.2
            est = _estimate_width(line, eff_size)
            raw_x1 = nx + est
            if not _span_visible(nx, raw_x1, line_y, eff_size):
                continue
            spans.append(_Span(max(0.0, nx), min(page_width, raw_x1), line_y, eff_size, font_name, is_bold, line))
    return spans, page_width, page_height


def _build_visual_segments(spans: list[_Span], page_width: float) -> list[_Segment]:
    """Group spans into horizontal segments without fusing distinct columns."""
    if not spans:
        return []
    ordered = sorted(spans, key=lambda s: (-round(s.y, 1), s.x0))
    rows: list[list[_Span]] = []
    row_ys: list[float] = []
    for span in ordered:
        placed = False
        for i in range(len(rows) - 1, -1, -1):
            tol = max(2.0, min(span.font_size, rows[i][0].font_size) * 0.45)
            if abs(span.y - row_ys[i]) <= tol:
                rows[i].append(span)
                placed = True
                break
            if row_ys[i] - span.y > max(span.font_size, 12.0) * 1.5:
                break
        if not placed:
            rows.append([span])
            row_ys.append(span.y)

    segments: list[_Segment] = []
    for row in rows:
        row.sort(key=lambda s: s.x0)
        groups: list[list[_Span]] = [[row[0]]]
        for span in row[1:]:
            prev = groups[-1][-1]
            gutter_gap = max(min(prev.font_size, span.font_size) * 1.15, 11.0)
            if span.x0 - prev.x1 >= gutter_gap:
                groups.append([span])
            else:
                groups[-1].append(span)
        for group in groups:
            parts: list[str] = []
            prev_span: _Span | None = None
            for sp in group:
                if prev_span is not None:
                    gap = sp.x0 - prev_span.x1
                    needs_space = (
                        gap >= min(prev_span.font_size, sp.font_size) * 0.15
                        and not (parts[-1].endswith(" ") or sp.text.startswith(" "))
                    )
                    if needs_space:
                        parts.append(" ")
                parts.append(sp.text)
                prev_span = sp
            raw_joined = "".join(parts).strip()
            text = _normalized(raw_joined)
            if not text:
                continue
            max_font = max(sp.font_size for sp in group)
            dominant = max(group, key=lambda sp: len(sp.text.strip()))
            is_bold = all(sp.is_bold for sp in group if sp.text.strip())
            x0 = min(sp.x0 for sp in group)
            x1 = max(max(sp.x1 for sp in group), min(page_width, x0 + _estimate_width(text, max_font)))
            caps = [sp.max_x1 for sp in group if sp.max_x1 is not None]
            if caps:
                x1 = min(x1, min(caps))
            avg_y = sum(sp.y for sp in group) / len(group)
            segments.append(_Segment(x0, x1, avg_y, dominant.font_size, dominant.font_name, is_bold, text, raw_text=raw_joined))
    segments.sort(key=lambda seg: (-seg.y, seg.x0))
    return segments


def _build_ocr_segments(
    page_result: OcrPageResult,
    page_width: float,
    page_height: float,
    *,
    char_budget: list[int] | None = None,
) -> list[_Segment]:
    """Convert normalized bottom-left Vision observations into visual segments."""
    raw_items: list[_Segment] = []
    for obs in page_result.observations:
        if is_non_text_graphic_artifact(obs):
            continue
        raw_text = _clean_text(obs.text).strip()
        text = _normalized(raw_text)
        if not text:
            continue
        if char_budget is not None:
            char_budget[0] += len(text)
            if char_budget[0] > MAX_PDF_CHARS:
                raise ExtractionError("PDF extracted text exceeds the safety character limit.")
        x0 = max(0.0, min(page_width, obs.x * page_width))
        x1 = max(x0 + 1.0, min(page_width, (obs.x + obs.width) * page_width))
        y = max(0.0, min(page_height, (obs.y + obs.height * 0.2) * page_height))
        font_size = max(6.0, min(72.0, obs.height * page_height * 0.85))
        bbox = [
            round(obs.x, 4),
            round(obs.y, 4),
            round(obs.width, 4),
            round(obs.height, 4),
        ]
        raw_items.append(
            _Segment(
                x0=x0,
                x1=x1,
                y=y,
                font_size=font_size,
                font_name="OCR",
                is_bold=False,
                text=text,
                raw_text=raw_text,
                text_source="ocr",
                ocr_confidence=float(obs.confidence),
                ocr_bbox=bbox,
            )
        )
    if not raw_items:
        return []

    # Group observations sharing a baseline only when separated by less than a column gutter,
    # keeping distinct columns and running-header + outer-folio pairs separate.
    raw_items.sort(key=lambda s: (-round(s.y, 1), s.x0))
    rows: list[list[_Segment]] = []
    row_ys: list[float] = []
    for item in raw_items:
        placed = False
        for i in range(len(rows) - 1, -1, -1):
            tol = max(2.5, min(item.font_size, rows[i][0].font_size) * 0.45)
            if abs(item.y - row_ys[i]) <= tol:
                rows[i].append(item)
                placed = True
                break
            if row_ys[i] - item.y > max(item.font_size, 12.0) * 1.5:
                break
        if not placed:
            rows.append([item])
            row_ys.append(item.y)

    merged: list[_Segment] = []
    for row in rows:
        row.sort(key=lambda s: s.x0)
        groups: list[list[_Segment]] = [[row[0]]]
        for seg in row[1:]:
            prev = groups[-1][-1]
            gutter_gap = max(min(prev.font_size, seg.font_size) * 1.15, 11.0)
            if seg.x0 - prev.x1 >= gutter_gap:
                groups.append([seg])
            else:
                groups[-1].append(seg)
        for group in groups:
            if len(group) == 1:
                merged.append(group[0])
                continue
            parts: list[str] = []
            subspans: list[tuple[int, int, float, list[float] | None]] = []
            cursor = 0
            for g in group:
                part = g.text.strip()
                if not part:
                    continue
                if parts:
                    cursor += 1
                part_start = cursor
                parts.append(part)
                cursor += len(part)
                if g.ocr_confidence is not None:
                    subspans.append((part_start, cursor, float(g.ocr_confidence), g.ocr_bbox))
            if not parts:
                continue
            joined_parts = " ".join(parts)
            raw_joined = " ".join(g.raw_text or g.text for g in group).strip()
            text = _normalized(joined_parts)
            if not text:
                continue
            valid_subspans = subspans if (text == joined_parts and subspans) else None
            dominant = max(group, key=lambda g: len(g.text))
            confs = [g.ocr_confidence for g in group if g.ocr_confidence is not None]
            min_conf = min(confs) if confs else None
            bx0 = min(g.ocr_bbox[0] for g in group if g.ocr_bbox)
            by0 = min(g.ocr_bbox[1] for g in group if g.ocr_bbox)
            bx1 = max(g.ocr_bbox[0] + g.ocr_bbox[2] for g in group if g.ocr_bbox)
            by1 = max(g.ocr_bbox[1] + g.ocr_bbox[3] for g in group if g.ocr_bbox)
            merged.append(
                _Segment(
                    x0=min(g.x0 for g in group),
                    x1=max(g.x1 for g in group),
                    y=sum(g.y for g in group) / len(group),
                    font_size=dominant.font_size,
                    font_name="OCR",
                    is_bold=False,
                    text=text,
                    raw_text=raw_joined,
                    text_source="ocr",
                    ocr_confidence=min_conf,
                    ocr_bbox=[round(bx0, 4), round(by0, 4), round(max(0.0, bx1 - bx0), 4), round(max(0.0, by1 - by0), 4)],
                    ocr_subspans=valid_subspans,
                )
            )
    merged.sort(key=lambda seg: (-seg.y, seg.x0))
    return merged


def _valid_folio_token(token: str, *, prefixed: bool = False) -> tuple[str, int | None, bool] | None:
    """Return ``(label, numeric_value, is_year_like)`` if ``token`` is a plausible folio."""
    cleaned = token.strip()
    if not cleaned:
        return None
    if cleaned.isdigit():
        if cleaned.startswith("0") and len(cleaned) > 1:
            return None
        val = int(cleaned)
        if not 1 <= val <= 9999:
            return None
        year_like = (not prefixed) and (1800 <= val <= 2100)
        return cleaned, val, year_like
    roman_val = _roman_to_int(cleaned)
    if roman_val is not None:
        return cleaned, roman_val, False
    return None


def _margin_folio_candidate(
    margin_segments: list[_Segment],
    page_width: float,
) -> tuple[str, int | None, bool, str, list[_Segment], list[tuple[_Segment, str]]] | None:
    """Inspect top or bottom margin segments for a printed page folio."""
    if not margin_segments:
        return None
    # Group margin segments by visual baseline.
    lines: list[list[_Segment]] = []
    for seg in sorted(margin_segments, key=lambda s: (-s.y, s.x0)):
        if lines and abs(seg.y - lines[-1][0].y) <= max(2.0, seg.font_size * 0.5):
            lines[-1].append(seg)
        else:
            lines.append([seg])

    found: list[tuple[str, int | None, bool, str, list[_Segment], list[tuple[_Segment, str]]]] = []
    for line in lines:
        line.sort(key=lambda s: s.x0)
        if len(line) == 1:
            seg = line[0]
            raw = (seg.raw_text or seg.text).strip()
            norm_raw = seg.text.strip()
            match = _PREFIXED_FOLIO_RE.fullmatch(norm_raw)
            if match:
                parsed = _valid_folio_token(match.group(1), prefixed=True)
                if parsed:
                    found.append((parsed[0], parsed[1], parsed[2], norm_raw, line, []))
                    continue
            match = _STANDALONE_FOLIO_RE.fullmatch(norm_raw)
            if match:
                parsed = _valid_folio_token(match.group(1), prefixed=False)
                if parsed:
                    found.append((parsed[0], parsed[1], parsed[2], norm_raw, line, []))
                    continue
            for regex, num_idx in ((_HEADER_LEADING_FOLIO_RE, 1), (_HEADER_TRAILING_FOLIO_RE, 2)):
                match = regex.fullmatch(raw)
                if match:
                    title_part = match.group(2 if num_idx == 1 else 1).strip()
                    if not re.search(r"[.?!]$", title_part) and not re.search(r"\bcopyright\b", title_part, re.I):
                        parsed = _valid_folio_token(match.group(num_idx), prefixed=False)
                        if parsed:
                            # Strip only the folio portion here; preserve remaining heading/title
                            # text unless independent cross-page repetition marks it as chrome.
                            found.append((parsed[0], parsed[1], parsed[2], raw, [], [(seg, title_part)]))
        elif len(line) == 2:
            left_seg, right_seg = line
            # Outer-margin folio + short running title on the same margin baseline.
            for folio_seg, title_seg in ((left_seg, right_seg), (right_seg, left_seg)):
                if len(title_seg.text) > 100 or re.search(r"[?!]$", title_seg.text):
                    continue
                if re.search(r"\bcopyright\b", title_seg.text, re.I):
                    continue
                match = _PREFIXED_FOLIO_RE.fullmatch(folio_seg.text.strip())
                prefixed = bool(match)
                if not match:
                    match = _STANDALONE_FOLIO_RE.fullmatch(folio_seg.text.strip())
                if match:
                    parsed = _valid_folio_token(match.group(1), prefixed=prefixed)
                    if parsed and (right_seg.x0 - left_seg.x1 >= 12.0 or folio_seg.x0 <= page_width * 0.25 or folio_seg.x1 >= page_width * 0.75):
                        raw = f"{left_seg.text}  {right_seg.text}"
                        # Strip only the folio segment here; neighboring text is stripped only
                        # when independent cross-page repetition marks it as a running header.
                        found.append((parsed[0], parsed[1], parsed[2], raw, [folio_seg], []))
    if not found:
        return None
    non_year = next((item for item in found if not item[2]), None)
    return non_year if non_year is not None else found[0]


def _detect_folios_and_chrome(
    pages: list[_PageLayout],
) -> tuple[dict[int, dict[str, str]], dict[int, set[int]], dict[int, dict[int, str]]]:
    """Detect margin printed folios and repeated running headers/footers.

    Returns ``(folios_by_page_idx, chrome_segment_indices_by_page_idx, trimmed_segment_text_by_page_idx)``.
    """
    candidates: dict[
        int, tuple[str, int | None, bool, str, str, list[int], list[tuple[int, str]]]
    ] = {}
    margin_texts: dict[str, set[int]] = {}
    margin_map: dict[int, list[tuple[int, str]]] = {}

    for page_idx, page in enumerate(pages):
        if not page.segments:
            continue
        top_cutoff = page.height * 0.88
        bottom_cutoff = page.height * 0.12
        body_ys = [s.y for s in page.segments if bottom_cutoff < s.y < top_cutoff]
        top_segs = [(i, s) for i, s in enumerate(page.segments) if s.y >= top_cutoff]
        bottom_segs = [(i, s) for i, s in enumerate(page.segments) if s.y <= bottom_cutoff]

        # Only treat margin lines as isolated chrome if separated from body text
        # (or the page only has sparse content).
        def isolated(margin_items: list[tuple[int, _Segment]], is_top: bool) -> list[tuple[int, _Segment]]:
            if not margin_items:
                return []
            if not body_ys:
                return margin_items
            ref_y = max(body_ys) if is_top else min(body_ys)
            result = []
            for idx, seg in margin_items:
                gap = (seg.y - ref_y) if is_top else (ref_y - seg.y)
                if gap >= max(seg.font_size * 1.8, 18.0):
                    result.append((idx, seg))
            return result

        top_isolated = isolated(top_segs, True)
        bottom_isolated = isolated(bottom_segs, False)

        for idx, seg in top_isolated + bottom_isolated:
            key = _normalized(seg.text).casefold()
            if key and len(key) <= 100:
                margin_texts.setdefault(key, set()).add(page_idx)
                margin_map.setdefault(page_idx, []).append((idx, key))
            raw_seg = (seg.raw_text or seg.text).strip()
            stripped = raw_seg
            for regex, num_idx, title_idx in (
                (_HEADER_LEADING_FOLIO_RE, 1, 2),
                (_HEADER_TRAILING_FOLIO_RE, 2, 1),
            ):
                match = regex.fullmatch(stripped)
                if match:
                    candidate_title = match.group(title_idx).strip()
                    if (
                        not re.search(r"[.?!]$", candidate_title)
                        and not re.search(r"\bcopyright\b", candidate_title, re.I)
                        and _valid_folio_token(match.group(num_idx), prefixed=False) is not None
                    ):
                        stripped = candidate_title
            title_key = _normalized(stripped).casefold()
            if title_key and title_key != key and len(title_key) <= 100:
                margin_texts.setdefault(title_key, set()).add(page_idx)
                margin_map.setdefault(page_idx, []).append((idx, title_key))

        # Check both bottom and top margins; prefer non-year-like candidates
        # before falling back to year-like numbers (bottom preferred on tie).
        margin_candidates: list[
            tuple[str, int | None, bool, str, str, list[int], list[tuple[int, str]]]
        ] = []
        for position, items in (("bottom", bottom_isolated), ("top", top_isolated)):
            seg_lookup = {id(s): i for i, s in items}
            cand = _margin_folio_candidate([s for _, s in items], page.width)
            if cand is not None:
                label, num_val, is_year_like, raw, matched_segs, trimmed_segs = cand
                seg_indices = [seg_lookup[id(s)] for s in matched_segs]
                trim_pairs = [(seg_lookup[id(s)], trimmed_raw) for s, trimmed_raw in trimmed_segs]
                margin_candidates.append(
                    (label, num_val, is_year_like, raw, position, seg_indices, trim_pairs)
                )
        if margin_candidates:
            non_year = next((c for c in margin_candidates if not c[2]), None)
            candidates[page_idx] = non_year if non_year is not None else margin_candidates[0]

    # Validate year-like numbers (1800..2100) only when corroborated sequentially.
    folios: dict[int, dict[str, Any]] = {}
    chrome: dict[int, set[int]] = {}
    trimmed: dict[int, dict[int, str]] = {}
    for page_idx, (label, num_val, is_year_like, raw, position, seg_indices, trim_pairs) in candidates.items():
        if is_year_like and num_val is not None:
            corroborated = any(
                other_idx != page_idx
                and abs(other_idx - page_idx) <= 2
                and candidates[other_idx][1] is not None
                and candidates[other_idx][1] - num_val == other_idx - page_idx
                for other_idx in candidates
            )
            if not corroborated:
                continue
        folio_entry: dict[str, Any] = {"label": label, "position": position, "raw": raw}
        folio_source_indices = list(
            dict.fromkeys([*seg_indices, *(seg_idx for seg_idx, _ in trim_pairs)])
        )
        matched_segs = [
            pages[page_idx].segments[i]
            for i in folio_source_indices
            if 0 <= i < len(pages[page_idx].segments)
        ]
        if any(s.text_source == "ocr" for s in matched_segs):
            confs = [s.ocr_confidence for s in matched_segs if s.ocr_confidence is not None]
            folio_entry["text_source"] = "ocr"
            if confs:
                raw_min_conf = min(confs)
                folio_entry["ocr_confidence_raw"] = raw_min_conf
                folio_entry["ocr_confidence"] = round(raw_min_conf, 3)
        folios[page_idx] = folio_entry
        chrome.setdefault(page_idx, set()).update(seg_indices)
        if trim_pairs:
            page_trimmed = trimmed.setdefault(page_idx, {})
            for seg_idx, trimmed_raw in trim_pairs:
                page_trimmed[seg_idx] = trimmed_raw

    # Also strip identical repeated running headers/footers occurring on >= 3 pages
    # (or >= 2 pages in a 2-3 page document) so chrome does not interrupt paragraphs.
    min_repeat = 2 if len(pages) <= 3 else 3
    repeated_keys = {k for k, seen_pages in margin_texts.items() if len(seen_pages) >= min_repeat}
    for page_idx, items in margin_map.items():
        for seg_idx, key in items:
            if key in repeated_keys:
                chrome.setdefault(page_idx, set()).add(seg_idx)
                if page_idx in trimmed:
                    trimmed[page_idx].pop(seg_idx, None)

    return folios, chrome, trimmed


def _detect_two_column_split(
    segments: list[_Segment],
    page_width: float,
    median_font_size: float,
    doc_split_hint: float | None = None,
) -> float | None:
    """Detect a clear central vertical gutter separating left and right columns."""
    if len(segments) < 3:
        return None
    min_split = page_width * 0.30
    max_split = page_width * 0.70
    min_gutter = max(median_font_size * 1.0, 10.0)

    candidates: set[float] = {round(page_width * 0.5, 1)}
    if doc_split_hint is not None and min_split <= doc_split_hint <= max_split:
        candidates.add(round(doc_split_hint, 1))
    # Quantize horizontal column edges to 4pt buckets so dense pages stay O(N).
    left_edges = sorted({
        round(s.x1 / 4.0) * 4.0
        for s in segments
        if math.isfinite(s.x1) and s.x1 < max_split
    })
    right_edges = sorted({
        round(s.x0 / 4.0) * 4.0
        for s in segments
        if math.isfinite(s.x0) and s.x0 > min_split
    })
    for lx in left_edges:
        for rx in right_edges:
            if rx - lx >= min_gutter:
                mid = round(((lx + rx) / 2.0) / 4.0) * 4.0
                if min_split <= mid <= max_split:
                    candidates.add(mid)
    candidate_list = sorted(candidates)
    if len(candidate_list) > 32:
        step = max(1, len(candidate_list) // 32)
        candidate_list = candidate_list[::step]

    best_split: float | None = None
    best_score = -1.0
    tol = 2.0
    for split_x in candidate_list:
        left = [s for s in segments if s.x1 <= split_x + tol]
        right = [s for s in segments if s.x0 >= split_x - tol]
        min_right_needed = 1 if (doc_split_hint is not None and abs(split_x - doc_split_hint) <= 25.0) else 2
        if len(left) < 2 or len(right) < min_right_needed:
            continue
        gutter = min(s.x0 for s in right) - max(s.x1 for s in left)
        if gutter < min_gutter:
            continue
        left_y_min, left_y_max = min(s.y for s in left), max(s.y for s in left)
        right_y_min, right_y_max = min(s.y for s in right), max(s.y for s in right)
        overlap_low = max(left_y_min, right_y_min) - median_font_size
        overlap_high = min(left_y_max, right_y_max) + median_font_size
        if overlap_high < overlap_low:
            continue
        left_overlapping = sum(1 for s in left if overlap_low <= s.y <= overlap_high)
        right_overlapping = sum(1 for s in right if overlap_low <= s.y <= overlap_high)
        if left_overlapping < 1 or right_overlapping < 1:
            continue
        if doc_split_hint is None and (left_overlapping < 2 and right_overlapping < 2):
            continue
        spanning_in_overlap = sum(
            1
            for s in segments
            if s.x0 < split_x - tol and s.x1 > split_x + tol and overlap_low <= s.y <= overlap_high
        )
        if spanning_in_overlap > max(1, int(0.15 * (len(left) + len(right)))):
            continue
        score = min(len(left), len(right)) * 10.0 + gutter - spanning_in_overlap * 25.0
        if score > best_score:
            best_score = score
            best_split = split_x
    return best_split


def _order_page_segments(
    segments: list[_Segment],
    split_x: float | None,
) -> tuple[list[tuple[int | None, _Segment]], int]:
    """Order segments top-to-bottom across full-width bands and two-column regions."""
    if not segments:
        return [], 1
    if split_x is None:
        return [(None, s) for s in sorted(segments, key=lambda s: (-s.y, s.x0))], 1

    tol = 2.0
    ordered = sorted(segments, key=lambda s: (-s.y, s.x0))
    result: list[tuple[int | None, _Segment]] = []
    band_left: list[_Segment] = []
    band_right: list[_Segment] = []

    def flush_band() -> None:
        nonlocal band_left, band_right
        if band_left:
            band_left.sort(key=lambda s: (-s.y, s.x0))
            result.extend((1, s) for s in band_left)
        if band_right:
            band_right.sort(key=lambda s: (-s.y, s.x0))
            result.extend((2, s) for s in band_right)
        band_left, band_right = [], []

    for seg in ordered:
        is_left = seg.x1 <= split_x + tol
        is_right = seg.x0 >= split_x - tol
        if is_left and not is_right:
            band_left.append(seg)
        elif is_right and not is_left:
            band_right.append(seg)
        else:
            # Full-width spanning element (e.g. article title or section divider).
            flush_band()
            result.append((None, seg))
    flush_band()
    return result, 2


def _extract_outlines(reader: PdfReader, page_count: int) -> list[dict[str, Any]]:
    """Safely read PDF outline/bookmark entries with their 0-based page destinations."""
    try:
        raw_outline = reader.outline
    except Exception:
        return []
    if not isinstance(raw_outline, list):
        return []

    entries: list[dict[str, Any]] = []

    def walk(items: list[Any], depth: int) -> None:
        if depth > MAX_OUTLINE_DEPTH or len(entries) >= MAX_OUTLINE_ENTRIES:
            return
        for item in items:
            if len(entries) >= MAX_OUTLINE_ENTRIES:
                break
            if isinstance(item, list):
                walk(item, depth + 1)
                continue
            raw_title = item.get("/Title") if isinstance(item, dict) and "/Title" in item else getattr(item, "title", None)
            title = _normalized(_clean_text(_pdf_str(raw_title) or ""))
            if not title:
                continue
            try:
                page_idx = reader.get_destination_page_number(item)
            except Exception:
                page_idx = None
            if page_idx is None or not (0 <= page_idx < page_count):
                continue
            top_val = getattr(item, "top", None)
            try:
                top_y = float(top_val) if top_val is not None and math.isfinite(float(top_val)) else None
            except (TypeError, ValueError):
                top_y = None
            entries.append({
                "title": title[:300],
                "level": min(6, max(1, depth)),
                "page_index": page_idx,
                "pdf_page": page_idx + 1,
                "top_y": top_y,
            })

    walk(raw_outline, 1)
    return entries


def _is_typography_heading(seg: _Segment, median_body_size: float) -> bool:
    text = seg.text.strip()
    if not text or len(text) > 160 or len(text) < 2:
        return False
    if text.isdigit() or _roman_to_int(text) is not None:
        return False
    # Sentence-ending prose fragments are unlikely to be standalone headings unless very large.
    if text.endswith((",", ";")):
        return False
    if seg.font_size >= median_body_size * 1.22:
        return not text.endswith(".") or len(text) <= 80
    if seg.is_bold and seg.font_size >= median_body_size * 1.08 and not text.endswith("."):
        return len(text) <= 100
    return False


def _join_paragraph_lines(lines: list[str]) -> str:
    """Join paragraph lines while preserving real hyphens and removing soft hyphens."""
    result = ""
    for line in lines:
        piece = line.strip()
        if not piece:
            continue
        if not result:
            result = piece
        elif result.endswith("\u00ad") and re.match(r"^[A-Za-z]", piece):
            result = result[:-1] + piece
        elif re.search(r"[A-Za-z]-$", result) and not result.endswith("--") and re.match(r"^[A-Za-z]", piece):
            result += piece
        else:
            result += " " + piece
    return result


def _join_paragraph_lines_with_spans(
    segments: list[_Segment],
) -> tuple[str, list[tuple[_Segment, int, int]]]:
    """Join paragraph lines while recording exact Unicode code-point spans per segment."""
    result = ""
    spans: list[tuple[_Segment, int, int]] = []
    for seg in segments:
        piece = seg.text.strip()
        if not piece:
            continue
        if not result:
            start = 0
            result = piece
        elif result.endswith("\u00ad") and re.match(r"^[A-Za-z]", piece):
            result = result[:-1]
            if spans:
                prev_seg, prev_start, prev_end = spans[-1]
                spans[-1] = (prev_seg, prev_start, max(prev_start, prev_end - 1))
            start = len(result)
            result += piece
        elif re.search(r"[A-Za-z]-$", result) and not result.endswith("--") and re.match(r"^[A-Za-z]", piece):
            start = len(result)
            result += piece
        else:
            result += " "
            start = len(result)
            result += piece
        spans.append((seg, start, len(result)))
    return result, spans


MAX_LOW_CONFIDENCE_SPANS = 200


def _summarize_block_ocr(
    segs_with_spans: list[tuple[_Segment, int, int]],
    *,
    text_length: int,
    engine: str | None,
    recognition_level: str | None,
    low_confidence_threshold: float,
) -> dict[str, Any] | None:
    ocr_items = [(seg, s, e) for seg, s, e in segs_with_spans if seg.text_source == "ocr"]
    if not ocr_items:
        return None
    atomic_spans: list[tuple[int, int, float, list[float] | None]] = []
    for seg, start, end in ocr_items:
        if seg.ocr_subspans:
            for rs, re_, conf, bbox in seg.ocr_subspans:
                a_start = max(start, min(start + rs, end))
                a_end = max(a_start, min(start + re_, end))
                atomic_spans.append((a_start, a_end, float(conf), bbox))
        else:
            conf = float(seg.ocr_confidence) if seg.ocr_confidence is not None else 0.0
            atomic_spans.append((start, end, conf, seg.ocr_bbox))
    weighted_sum = 0.0
    total_weight = 0
    confs: list[float] = []
    low_spans: list[dict[str, Any]] = []
    segment_spans: list[dict[str, Any]] = []
    low_count = 0
    spans_truncated = False
    segment_spans_truncated = False
    for start, end, conf, bbox in atomic_spans:
        confs.append(conf)
        clamped_start = max(0, min(start, text_length))
        clamped_end = max(clamped_start, min(end, text_length))
        weight = max(1, clamped_end - clamped_start)
        weighted_sum += conf * weight
        total_weight += weight
        rounded_conf = _round_confidence(conf, low_confidence_threshold)
        if clamped_end > clamped_start:
            if len(segment_spans) < MAX_LOW_CONFIDENCE_SPANS:
                segment_spans.append(
                    {
                        "start": clamped_start,
                        "end": clamped_end,
                        "confidence": rounded_conf,
                    }
                )
            else:
                segment_spans_truncated = True
        else:
            segment_spans_truncated = True
        if conf < low_confidence_threshold:
            low_count += 1
            if clamped_end > clamped_start:
                if len(low_spans) < MAX_LOW_CONFIDENCE_SPANS:
                    span_entry: dict[str, Any] = {
                        "start": clamped_start,
                        "end": clamped_end,
                        "confidence": rounded_conf,
                    }
                    if bbox:
                        span_entry["bbox"] = list(bbox)
                    low_spans.append(span_entry)
                else:
                    spans_truncated = True
            else:
                spans_truncated = True
    raw_min = min(confs) if confs else 0.0
    raw_mean = (weighted_sum / total_weight) if total_weight else raw_min
    is_low = bool(low_count > 0 or raw_min < low_confidence_threshold or raw_mean < low_confidence_threshold)
    min_conf = _round_confidence(raw_min, low_confidence_threshold)
    mean_conf = _round_confidence(raw_mean, low_confidence_threshold)
    if mean_conf < min_conf:
        mean_conf = min_conf
    return {
        "engine": engine or "macos_vision",
        "recognition_level": recognition_level or "accurate",
        "confidence": mean_conf,
        "min_confidence": min_conf,
        "low_confidence": is_low,
        "low_confidence_threshold": low_confidence_threshold,
        "segment_count": len(atomic_spans),
        "low_confidence_segment_count": low_count,
        "low_confidence_spans": low_spans,
        "low_confidence_spans_truncated": spans_truncated,
        "segment_spans": segment_spans,
        "segment_spans_truncated": segment_spans_truncated,
    }


def _group_blocks_on_page(
    ordered_segments: list[tuple[int | None, _Segment]],
    median_body_size: float,
    heading_size_levels: dict[float, int],
    page_outlines: list[dict[str, Any]],
    *,
    ocr_engine: str | None = None,
    ocr_recognition_level: str | None = None,
    low_confidence_threshold: float = DEFAULT_LOW_CONFIDENCE_THRESHOLD,
) -> list[dict[str, Any]]:
    """Reconstruct headings and paragraphs in reading order on one PDF page."""
    if not ordered_segments:
        return []

    outline_lookup: dict[str, list[dict[str, Any]]] = {}
    for entry in page_outlines:
        outline_lookup.setdefault(entry["title"].casefold(), []).append(entry)

    # Compute baseline left margin per column for first-line paragraph indent detection.
    col_lefts: dict[int | None, float] = {}
    by_col: dict[int | None, list[float]] = {}
    for col, seg in ordered_segments:
        by_col.setdefault(col, []).append(seg.x0)
    for col, xs in by_col.items():
        col_lefts[col] = min(xs)

    # Estimate typical line gap for body text on this page.
    body_gaps: list[float] = []
    for i in range(1, len(ordered_segments)):
        prev_col, prev_seg = ordered_segments[i - 1]
        col, seg = ordered_segments[i]
        if col == prev_col:
            dy = prev_seg.y - seg.y
            if 0.5 < dy < prev_seg.font_size * 2.5:
                body_gaps.append(dy)
    typical_gap = statistics.median(body_gaps) if body_gaps else median_body_size * 1.25

    blocks: list[dict[str, Any]] = []
    current_segs: list[_Segment] = []
    current_col: int | None = None
    prev_seg: _Segment | None = None
    prev_col: int | None = None
    used_outlines: set[int] = set()

    def match_outline(seg: _Segment) -> dict[str, Any] | None:
        norm = seg.text.strip().casefold()
        candidates = outline_lookup.get(norm)
        if not candidates:
            return None
        for entry in candidates:
            if id(entry) not in used_outlines:
                used_outlines.add(id(entry))
                return entry
        return None

    def flush_paragraph() -> None:
        nonlocal current_segs, current_col
        if not current_segs:
            return
        text, spans = _join_paragraph_lines_with_spans(current_segs)
        text = text.strip()
        if text:
            block: dict[str, Any] = {"kind": "paragraph", "text": text, "column": current_col}
            ocr_info = _summarize_block_ocr(
                spans,
                text_length=len(text),
                engine=ocr_engine,
                recognition_level=ocr_recognition_level,
                low_confidence_threshold=low_confidence_threshold,
            )
            if ocr_info is not None:
                block["text_source"] = "ocr"
                block["ocr"] = ocr_info
            blocks.append(block)
        current_segs = []
        current_col = None

    for col, seg in ordered_segments:
        outline_match = match_outline(seg)
        typo_heading = outline_match is None and _is_typography_heading(seg, median_body_size)

        if outline_match is not None or typo_heading:
            flush_paragraph()
            heading_text = seg.text.strip()
            ocr_info = _summarize_block_ocr(
                [(seg, 0, len(heading_text))],
                text_length=len(heading_text),
                engine=ocr_engine,
                recognition_level=ocr_recognition_level,
                low_confidence_threshold=low_confidence_threshold,
            )
            if outline_match is not None:
                heading_block: dict[str, Any] = {
                    "kind": "heading",
                    "text": heading_text,
                    "level": outline_match["level"],
                    "column": col,
                    "heading_evidence": {
                        "origin": "pdf_outline",
                        "status": "confirmed",
                        "outline_title": outline_match["title"],
                        "outline_level": outline_match["level"],
                        "pdf_page": outline_match["pdf_page"],
                    },
                }
            else:
                rounded = round(seg.font_size, 1)
                level = heading_size_levels.get(rounded, 2)
                evidence: dict[str, Any] = {
                    "origin": "pdf_typography",
                    "status": "provisional",
                    "font_size": round(seg.font_size, 2),
                    "median_body_font_size": round(median_body_size, 2),
                }
                if ocr_info is not None:
                    evidence["text_source"] = "ocr"
                heading_block = {
                    "kind": "heading",
                    "text": heading_text,
                    "level": level,
                    "column": col,
                    "heading_evidence": evidence,
                }
            if ocr_info is not None:
                heading_block["text_source"] = "ocr"
                heading_block["ocr"] = ocr_info
            blocks.append(heading_block)
            prev_seg = seg
            prev_col = col
            continue

        # Decide whether this body line starts a new paragraph.
        start_new = False
        if not current_segs or prev_seg is None:
            start_new = True
        elif col != prev_col:
            start_new = True
        else:
            dy = prev_seg.y - seg.y
            gap_limit = max(prev_seg.font_size * 1.65, typical_gap * 1.38)
            col_left = col_lefts.get(col, 0.0)
            indented = (
                dy > 2.0
                and (seg.x0 - col_left) >= seg.font_size * 0.8
                and (prev_seg.x0 - col_left) < seg.font_size * 0.5
            )
            font_shift = abs(seg.font_size - prev_seg.font_size) > 1.5
            if dy < -2.0 or dy > gap_limit or indented or font_shift:
                start_new = True

        if start_new:
            flush_paragraph()
            current_col = col
        current_segs.append(seg)
        prev_seg = seg
        prev_col = col

    flush_paragraph()
    return blocks


def extract_pdf(
    path: Path,
    *,
    ocr_backend: OcrBackend | None = None,
    ocr_cache_dir: Path | None = None,
    pdf_sha256: str | None = None,
    ocr_max_pages: int = DEFAULT_MAX_OCR_PAGES,
    low_confidence_threshold: float = DEFAULT_LOW_CONFIDENCE_THRESHOLD,
) -> dict[str, Any]:
    """Extract text-layer and on-device OCR blocks, page evidence, and diagnostics from a PDF."""
    ocr_max_pages = _require_strict_int(ocr_max_pages, "ocr_max_pages", minimum=1)
    low_confidence_threshold = _require_finite_float(
        low_confidence_threshold,
        "low_confidence_threshold",
        minimum=0.0,
        maximum=1.0,
    )
    file_path = Path(path)
    open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(file_path, open_flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ExtractionError("Cannot read PDF file: symbolic links are not allowed.") from None
        if exc.errno == getattr(errno, "ENXIO", None):
            raise ExtractionError("PDF source must be a regular file.") from None
        detail = exc.strerror or type(exc).__name__
        raise ExtractionError(f"Cannot read PDF file: {detail}") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ExtractionError("PDF source must be a regular file.")
        if st.st_size > MAX_PDF_BYTES:
            raise ExtractionError(f"PDF exceeds the {MAX_PDF_BYTES // (1024 * 1024)} MiB reading limit.")
        stream = os.fdopen(fd, "rb")
    except Exception:
        os.close(fd)
        raise

    try:
        with stream:
            header = stream.read(1024)
            if b"%PDF-" not in header:
                raise ExtractionError("Invalid PDF header; expected a PDF document.")
            stream.seek(0)
            reader = PdfReader(stream, strict=False)
            if reader.is_encrypted:
                raise ExtractionError("Encrypted or password-protected PDF files are not decrypted.")
            page_count = len(reader.pages)
            if page_count == 0:
                raise ExtractionError("PDF contains no pages.")
            if page_count > MAX_PDF_PAGES:
                raise ExtractionError(f"PDF exceeds the {MAX_PDF_PAGES}-page reading limit.")

            output = _Output("pdf")

            # Unverified package metadata candidates from PDF /Info dictionary.
            raw_meta = reader.metadata
            properties: dict[str, str] = {}
            if isinstance(raw_meta, dict):
                for key, dest in (
                    ("/Title", "title"),
                    ("/Author", "author"),
                    ("/Subject", "subject"),
                    ("/Creator", "creator"),
                    ("/Producer", "producer"),
                    ("/CreationDate", "creation_date"),
                    ("/ModDate", "mod_date"),
                ):
                    raw_val = _pdf_str(raw_meta.get(key))
                    val = _normalized(_clean_text(raw_val)) if raw_val is not None else ""
                    if val:
                        properties[dest] = val[:1000]
            if properties:
                output.metadata["package_properties"] = properties
                if properties.get("title"):
                    output.metadata["title"] = properties["title"]

            has_page_labels_tree, explicit_page_labels = _extract_explicit_page_labels(reader, page_count)
            outlines = _extract_outlines(reader, page_count)

            # Pass 1: Extract positioned spans and image counts on every page.
            pages: list[_PageLayout] = []
            char_budget = [0]
            total_chars = 0
            for page_idx in range(page_count):
                page = reader.pages[page_idx]
                image_count, has_inline_image = _count_page_images(page)
                spans, page_width, page_height = _extract_page_spans(page, char_budget=char_budget)
                segments = _build_visual_segments(spans, page_width)
                char_count = sum(len(seg.text.strip()) for seg in segments)
                total_chars += char_count
                if total_chars > MAX_PDF_CHARS:
                    raise ExtractionError("PDF extracted text exceeds the safety character limit.")
                has_text = char_count > 0
                needs_ocr = (not has_text) and (image_count > 0 or has_inline_image)
                pages.append(
                    _PageLayout(
                        pdf_page=page_idx + 1,
                        width=page_width,
                        height=page_height,
                        char_count=char_count,
                        image_count=image_count,
                        has_inline_image=has_inline_image,
                        has_text_layer=has_text,
                        needs_ocr=needs_ocr,
                        segments=segments,
                        text_source="text_layer" if has_text else ("image_only" if needs_ocr else "empty"),
                    )
                )

            # Pass 1a: Identify scanned pages whose native text consists solely of margin folios
            # or repeated running headers/footers so they are sent to OCR while retaining crisp
            # native folio evidence.
            native_folios_pre, native_chrome_pre, native_trimmed_pre = _detect_folios_and_chrome(pages)
            preserved_native_folios: dict[int, dict[str, Any]] = {}
            for page_idx, page in enumerate(pages):
                if page.needs_ocr or not page.segments or not (page.image_count > 0 or page.has_inline_image):
                    continue
                chrome_pre = native_chrome_pre.get(page_idx, set())
                trims_pre = native_trimmed_pre.get(page_idx, {})
                native_body_chars = 0
                for seg_i, seg in enumerate(page.segments):
                    if seg_i in chrome_pre:
                        continue
                    seg_text = _normalized(trims_pre.get(seg_i, seg.text))
                    native_body_chars += len(seg_text.strip())
                if native_body_chars == 0:
                    page.needs_ocr = True
                    page.has_text_layer = False
                    if page_idx in native_folios_pre:
                        preserved_native_folios[page_idx] = copy.deepcopy(native_folios_pre[page_idx])

            # Pass 1b: Strictly on-device OCR for image-only pages without a native body text layer.
            initial_ocr_pages = [p.pdf_page for p in pages if p.needs_ocr]
            ocr_result: OcrDocumentResult | None = None
            if initial_ocr_pages:
                ocr_result = run_pdf_ocr(
                    file_path,
                    initial_ocr_pages,
                    backend=ocr_backend,
                    cache_dir=ocr_cache_dir,
                    pdf_sha256=pdf_sha256,
                    max_pages=ocr_max_pages,
                    low_confidence_threshold=low_confidence_threshold,
                )
                ocr_char_budget = [total_chars]
                for page in pages:
                    page_ocr = ocr_result.pages.get(page.pdf_page)
                    if page_ocr is None:
                        continue
                    page.ocr_attempted = True
                    page.ocr_recognition_level = page_ocr.recognition_level
                    ocr_segs = _build_ocr_segments(
                        page_ocr,
                        page.width,
                        page.height,
                        char_budget=ocr_char_budget,
                    )
                    ocr_chars = sum(len(seg.text.strip()) for seg in ocr_segs)
                    total_chars += ocr_chars
                    if total_chars > MAX_PDF_CHARS:
                        raise ExtractionError("PDF extracted text exceeds the safety character limit.")
                    if ocr_chars > 0:
                        page.segments = ocr_segs
                        page.char_count = ocr_chars
                        page.text_source = "ocr"
                        page.needs_ocr = False
                    else:
                        page.text_source = "image_only"
                        page.needs_ocr = True

            # Pass 2: Detect margin printed folios and repeated running headers/footers.
            folios_by_page, chrome_by_page, trimmed_by_page = _detect_folios_and_chrome(pages)

            # Compute document-wide body font size distribution (excluding margin chrome).
            body_font_samples: list[float] = []
            body_segments_by_page: list[list[_Segment]] = []
            for page_idx, page in enumerate(pages):
                chrome_indices = chrome_by_page.get(page_idx, set())
                page_trims = trimmed_by_page.get(page_idx, {})
                body_segs: list[_Segment] = []
                for i, seg in enumerate(page.segments):
                    if i in chrome_indices:
                        continue
                    if i in page_trims:
                        trimmed_raw = page_trims[i]
                        trimmed_text = _normalized(trimmed_raw)
                        if not trimmed_text:
                            continue
                        seg = replace(seg, text=trimmed_text, raw_text=trimmed_raw, ocr_subspans=None)
                    body_segs.append(seg)
                body_segments_by_page.append(body_segs)
                for seg in body_segs:
                    weight = max(1, min(len(seg.text), 80) // 10)
                    body_font_samples.extend([round(seg.font_size, 1)] * weight)
            median_body_size = statistics.median(body_font_samples) if body_font_samples else 12.0

            # Rank distinct typography heading font sizes to assign consistent levels.
            heading_sizes = sorted(
                {
                    round(seg.font_size, 1)
                    for body_segs in body_segments_by_page
                    for seg in body_segs
                    if _is_typography_heading(seg, median_body_size)
                },
                reverse=True,
            )
            heading_size_levels = {size: min(6, rank + 1) for rank, size in enumerate(heading_sizes)}

            # Pass 3: Detect two-column layout across pages (with document-level gutter hint).
            initial_splits: list[float | None] = [
                _detect_two_column_split(body_segments_by_page[i], pages[i].width, median_body_size)
                for i in range(page_count)
            ]
            detected_splits = [s for s in initial_splits if s is not None]
            doc_split_hint = statistics.median(detected_splits) if detected_splits else None
            page_splits: list[float | None] = []
            for i in range(page_count):
                split = initial_splits[i]
                if split is None and doc_split_hint is not None:
                    split = _detect_two_column_split(
                        body_segments_by_page[i],
                        pages[i].width,
                        median_body_size,
                        doc_split_hint=doc_split_hint,
                    )
                page_splits.append(split)

            outlines_by_page: dict[int, list[dict[str, Any]]] = {}
            for entry in outlines:
                outlines_by_page.setdefault(entry["page_index"], []).append(entry)

            # Pass 4: Synthesize page evidence and emit ordered blocks per page.
            page_map: list[dict[str, Any]] = []
            image_only_pages: list[int] = []
            empty_pages: list[int] = []
            ocr_pages: list[int] = []
            low_confidence_pages: list[int] = []
            low_confidence_text_pages: list[int] = []
            low_confidence_folio_pages: list[int] = []
            ocr_block_count = 0
            low_confidence_block_count = 0
            ocr_block_confs: list[float] = []
            ocr_block_min_confs: list[float] = []
            ocr_folio_confs: list[float] = []
            # Track the 0-based ordinal timeline that native-only extraction would assign so
            # unchanged native blocks keep durable IDs when OCR later fills an earlier page.
            native_ordinal = 0
            native_emitted_any = False
            ocr_filled_gap = False

            for page_idx, page in enumerate(pages):
                pdf_page = page.pdf_page
                pdf_label = explicit_page_labels.get(page_idx)
                if pdf_label and FORBIDDEN_PAGE_LABEL_RE.search(pdf_label):
                    output.warn(
                        f"PDF page {pdf_page} has a /PageLabels entry ('{pdf_label}') that names a "
                        "PDF index or layout position rather than a printed page; it was not used as printed page evidence."
                    )
                    pdf_label = None
                folio = preserved_native_folios.get(page_idx) or folios_by_page.get(page_idx)
                printed_evidence: dict[str, Any] | None = None

                folio_is_ocr = bool(folio and folio.get("text_source") == "ocr")
                folio_ocr_raw = (
                    folio.get("ocr_confidence_raw", folio.get("ocr_confidence"))
                    if folio_is_ocr
                    else None
                )
                folio_ocr_low = bool(
                    folio_is_ocr
                    and isinstance(folio_ocr_raw, (int, float))
                    and not isinstance(folio_ocr_raw, bool)
                    and float(folio_ocr_raw) < low_confidence_threshold
                )
                folio_ocr_conf = (
                    _round_confidence(float(folio_ocr_raw), low_confidence_threshold)
                    if folio_is_ocr and isinstance(folio_ocr_raw, (int, float)) and not isinstance(folio_ocr_raw, bool)
                    else None
                )

                if pdf_label and folio:
                    if pdf_label.strip().casefold() == folio["label"].strip().casefold():
                        printed_evidence = {
                            "label": pdf_label,
                            "source": "pdf_page_labels",
                            "corroborated_by": "printed_folio",
                            "status": "pending_verification",
                            "pdf_page": pdf_page,
                        }
                    else:
                        printed_evidence = {
                            "label": pdf_label,
                            "source": "pdf_page_labels",
                            "status": "pending_verification",
                            "pdf_page": pdf_page,
                            "conflict": True,
                            "pdf_page_label": pdf_label,
                            "detected_folio": folio["label"],
                        }
                        output.warn(
                            f"PDF page {pdf_page} has conflicting page evidence: PDF page label "
                            f"'{pdf_label}' disagrees with detected printed folio '{folio['label']}'."
                        )
                elif pdf_label:
                    printed_evidence = {
                        "label": pdf_label,
                        "source": "pdf_page_labels",
                        "status": "pending_verification",
                        "pdf_page": pdf_page,
                    }
                elif folio:
                    printed_evidence = {
                        "label": folio["label"],
                        "source": "printed_folio",
                        "folio_position": folio["position"],
                        "status": "pending_verification",
                        "pdf_page": pdf_page,
                    }
                    if folio_is_ocr:
                        printed_evidence["text_source"] = "ocr"
                        if folio_ocr_conf is not None:
                            printed_evidence["ocr_confidence"] = folio_ocr_conf
                        if folio_ocr_low:
                            printed_evidence["ocr_low_confidence"] = True

                ordered_segments, column_count = _order_page_segments(
                    body_segments_by_page[page_idx],
                    page_splits[page_idx],
                )
                page_blocks = _group_blocks_on_page(
                    ordered_segments,
                    median_body_size,
                    heading_size_levels,
                    outlines_by_page.get(page_idx, []),
                    ocr_engine=ocr_result.engine if ocr_result else None,
                    ocr_recognition_level=page.ocr_recognition_level or (ocr_result.recognition_level_used if ocr_result else None),
                    low_confidence_threshold=low_confidence_threshold,
                )

                body_char_count = sum(len(item["text"].strip()) for item in page_blocks)
                has_body_text = body_char_count > 0
                page_has_ocr_body = has_body_text and page.text_source == "ocr"
                page_has_native_body = has_body_text and page.text_source == "text_layer"
                page_needs_ocr = (not has_body_text) and (page.image_count > 0 or page.has_inline_image)

                page_ocr_blocks = [b for b in page_blocks if b.get("text_source") == "ocr"]
                page_low_blocks = [b for b in page_ocr_blocks if (b.get("ocr") or {}).get("low_confidence")]
                folio_evidence_low = bool(printed_evidence and printed_evidence.get("ocr_low_confidence"))
                page_min_conf: float | None = None
                if page_ocr_blocks:
                    confs = [float(b["ocr"]["min_confidence"]) for b in page_ocr_blocks if isinstance(b.get("ocr"), dict)]
                    if confs:
                        page_min_conf = round(min(confs), 3)
                    ocr_block_count += len(page_ocr_blocks)
                    low_confidence_block_count += len(page_low_blocks)
                    ocr_block_confs.extend(float(b["ocr"]["confidence"]) for b in page_ocr_blocks if isinstance(b.get("ocr"), dict))
                    ocr_block_min_confs.extend(confs)
                if page_low_blocks:
                    low_confidence_text_pages.append(pdf_page)
                if folio_evidence_low:
                    low_confidence_folio_pages.append(pdf_page)
                    if isinstance(folio_ocr_conf, (int, float)) and not isinstance(folio_ocr_conf, bool):
                        fc_val = float(folio_ocr_conf)
                        ocr_folio_confs.append(fc_val)
                        page_min_conf = round(min(page_min_conf, fc_val), 3) if page_min_conf is not None else round(fc_val, 3)
                if page_low_blocks or folio_evidence_low:
                    low_confidence_pages.append(pdf_page)

                if page_needs_ocr:
                    image_only_pages.append(pdf_page)
                elif page_has_ocr_body:
                    ocr_pages.append(pdf_page)
                elif not has_body_text:
                    empty_pages.append(pdf_page)

                page_entry: dict[str, Any] = {
                    "pdf_page": pdf_page,
                    "pdf_page_label": pdf_label,
                    "detected_folio": folio["label"] if folio else None,
                    "printed_page_evidence": copy.deepcopy(printed_evidence),
                    "char_count": body_char_count,
                    "has_text_layer": page_has_native_body,
                    "image_count": page.image_count,
                    "needs_ocr": page_needs_ocr,
                    "column_count": column_count,
                }
                if page.text_source != "text_layer" or page.ocr_attempted:
                    page_entry["text_source"] = "image_only" if page_needs_ocr else page.text_source
                    page_entry["ocr_applied"] = page_has_ocr_body
                if page_ocr_blocks:
                    page_entry["ocr_block_count"] = len(page_ocr_blocks)
                    page_entry["ocr_low_confidence_blocks"] = len(page_low_blocks)
                if folio_evidence_low:
                    page_entry["ocr_low_confidence_folio"] = True
                if page_min_conf is not None:
                    page_entry["ocr_min_confidence"] = page_min_conf
                page_map.append(page_entry)

                if not page_blocks:
                    if page_needs_ocr:
                        unreadable_locator: dict[str, Any] = {
                            "pdf_page": pdf_page,
                            "break_type": "pdf_unreadable_page",
                        }
                        if printed_evidence is not None:
                            unreadable_locator["printed_page_evidence"] = copy.deepcopy(printed_evidence)
                        cur_native = native_ordinal
                        native_ordinal += 1
                        native_emitted_any = True
                        unreadable_extra: dict[str, Any] = {}
                        if cur_native != len(output.blocks):
                            unreadable_extra["stable_anchor_key"] = cur_native
                        output.emit(
                            "pagebreak",
                            "",
                            unreadable_locator,
                            printed_page=False,
                            unreadable_page=True,
                            needs_ocr=True,
                            page_evidence_pending=bool(printed_evidence),
                            **unreadable_extra,
                        )
                        ocr_filled_gap = False
                    continue

                if page_has_ocr_body:
                    # Reserve the single unreadable-page slot this scanned page occupied pre-OCR.
                    native_ordinal += 1
                    native_emitted_any = True
                    ocr_filled_gap = True
                    if output.blocks:
                        break_locator: dict[str, Any] = {"pdf_page": pdf_page, "break_type": "pdf_page"}
                        if printed_evidence is not None:
                            break_locator["printed_page_evidence"] = copy.deepcopy(printed_evidence)
                        output.emit(
                            "pagebreak",
                            "",
                            break_locator,
                            printed_page=False,
                            page_evidence_pending=bool(printed_evidence),
                            stable_anchor_key=f"ocr:p{pdf_page}:pagebreak",
                        )
                    for page_block_idx, item in enumerate(page_blocks, start=1):
                        locator: dict[str, Any] = {"pdf_page": pdf_page, "block": page_block_idx}
                        if item.get("column") is not None:
                            locator["column"] = item["column"]
                        if printed_evidence is not None:
                            locator["printed_page_evidence"] = copy.deepcopy(printed_evidence)
                        extra: dict[str, Any] = {
                            "stable_anchor_key": f"ocr:p{pdf_page}:{page_block_idx}",
                        }
                        if "heading_evidence" in item:
                            extra["heading_evidence"] = item["heading_evidence"]
                        if item.get("text_source") == "ocr":
                            extra["text_source"] = "ocr"
                        if "ocr" in item:
                            extra["ocr"] = item["ocr"]
                        output.emit(
                            item["kind"],
                            item["text"],
                            locator,
                            level=item.get("level"),
                            **extra,
                        )
                    continue

                if output.blocks:
                    break_locator = {"pdf_page": pdf_page, "break_type": "pdf_page"}
                    if printed_evidence is not None:
                        break_locator["printed_page_evidence"] = copy.deepcopy(printed_evidence)
                    pb_extra: dict[str, Any] = {}
                    if native_emitted_any:
                        cur_native = native_ordinal
                        native_ordinal += 1
                        if cur_native != len(output.blocks):
                            pb_extra["stable_anchor_key"] = cur_native
                    else:
                        pb_extra["stable_anchor_key"] = f"native:p{pdf_page}:pagebreak"
                    if ocr_filled_gap:
                        pb_extra["ocr_to_native_boundary"] = True
                        ocr_filled_gap = False
                    output.emit(
                        "pagebreak",
                        "",
                        break_locator,
                        printed_page=False,
                        page_evidence_pending=bool(printed_evidence),
                        **pb_extra,
                    )

                for page_block_idx, item in enumerate(page_blocks, start=1):
                    locator = {"pdf_page": pdf_page, "block": page_block_idx}
                    if item.get("column") is not None:
                        locator["column"] = item["column"]
                    if printed_evidence is not None:
                        locator["printed_page_evidence"] = copy.deepcopy(printed_evidence)
                    cur_native = native_ordinal
                    native_ordinal += 1
                    native_emitted_any = True
                    extra = {}
                    if cur_native != len(output.blocks):
                        extra["stable_anchor_key"] = cur_native
                    if "heading_evidence" in item:
                        extra["heading_evidence"] = item["heading_evidence"]
                    if item.get("text_source") == "ocr":
                        extra["text_source"] = "ocr"
                    if "ocr" in item:
                        extra["ocr"] = item["ocr"]
                    output.emit(
                        item["kind"],
                        item["text"],
                        locator,
                        level=item.get("level"),
                        **extra,
                    )

            pages_with_native_text = sum(1 for p in page_map if p["has_text_layer"])
            pages_recognized_by_ocr = len(ocr_pages)
            pages_with_text = pages_with_native_text + pages_recognized_by_ocr
            if pages_with_text == 0:
                output.blocks.clear()
            pages_needing_ocr = len(image_only_pages)

            if pages_with_text == 0 and pages_needing_ocr > 0:
                text_layer_status = "missing_needs_ocr"
                if ocr_result and ocr_result.status == "unavailable":
                    detail = f" {ocr_result.unavailable_reason}" if ocr_result.unavailable_reason else ""
                    output.warn(
                        f"This PDF has no readable text layer ({pages_needing_ocr} of {page_count} "
                        f"{'page appears' if pages_needing_ocr == 1 else 'pages appear'} to be image-only "
                        f"scans and require OCR).{detail}"
                    )
                elif ocr_result and ocr_result.status in ("no_text_recognized", "completed"):
                    output.warn(
                        f"This PDF has no readable text layer ({pages_needing_ocr} of {page_count} "
                        f"{'page appears' if pages_needing_ocr == 1 else 'pages appear'} to be image-only "
                        "scans and require OCR; on-device OCR recognized no readable text on those pages)."
                    )
                else:
                    output.warn(
                        f"This PDF has no readable text layer ({pages_needing_ocr} of {page_count} "
                        f"{'page appears' if pages_needing_ocr == 1 else 'pages appear'} to be image-only "
                        "scans and require OCR)."
                    )
            elif pages_with_text > 0 and pages_needing_ocr > 0:
                text_layer_status = "partial"
                output.warn(
                    f"This PDF has partial text coverage: {pages_needing_ocr} of {page_count} "
                    f"{'page lacks' if pages_needing_ocr == 1 else 'pages lack'} recognized text and "
                    "still require OCR."
                )
            elif pages_recognized_by_ocr > 0 and pages_with_native_text > 0:
                text_layer_status = "mixed_text_and_ocr"
            elif pages_recognized_by_ocr > 0:
                text_layer_status = "ocr"
            elif pages_with_native_text > 0:
                text_layer_status = "present"
            else:
                text_layer_status = "empty"
                output.warn(
                    "This PDF contains no extractable text layer (pages may be blank or vector outlines without embedded text)."
                )

            if ocr_result is not None:
                if pages_recognized_by_ocr > 0:
                    secs = ocr_result.duration_ms / 1000.0
                    cache_note = " (cached)" if ocr_result.cached else ""
                    output.warn(
                        f"Text on {pages_recognized_by_ocr} of {page_count} "
                        f"{'page was' if pages_recognized_by_ocr == 1 else 'pages were'} recognized "
                        f"on-device via {ocr_result.engine} OCR in {secs:.2f}s{cache_note}; "
                        "verify exact wording against the original scanned PDF before quoting."
                    )
                pct = int(round(low_confidence_threshold * 100))
                if low_confidence_block_count > 0:
                    output.warn(
                        f"{low_confidence_block_count} OCR "
                        f"{'block' if low_confidence_block_count == 1 else 'blocks'} across "
                        f"{len(low_confidence_text_pages)} "
                        f"{'page has' if len(low_confidence_text_pages) == 1 else 'pages have'} low "
                        f"recognition confidence (< {pct}%) and "
                        f"{'is' if low_confidence_block_count == 1 else 'are'} flagged for verification."
                    )
                if low_confidence_folio_pages:
                    output.warn(
                        f"Detected printed page {'folio' if len(low_confidence_folio_pages) == 1 else 'folios'} "
                        f"on {len(low_confidence_folio_pages)} "
                        f"{'page has' if len(low_confidence_folio_pages) == 1 else 'pages have'} low "
                        f"OCR confidence (< {pct}%) and should be verified against the original scanned PDF."
                    )
                for w in ocr_result.warnings:
                    output.warn(w)

            has_any_page_evidence = any(p["printed_page_evidence"] is not None for p in page_map)
            if pages_with_text > 0 and not has_any_page_evidence:
                output.warn(
                    "No PDF page labels or printed folios were detected; PDF page indices are "
                    "navigation aids only and are not printed page numbers."
                )

            pdf_metadata: dict[str, Any] = {
                "page_count": page_count,
                "has_page_labels_tree": has_page_labels_tree,
                "text_layer_status": text_layer_status,
                "needs_ocr": pages_needing_ocr > 0,
                "pages_with_text": pages_with_text,
                "pages_with_native_text": pages_with_native_text,
                "pages_recognized_by_ocr": pages_recognized_by_ocr,
                "pages_needing_ocr": pages_needing_ocr,
                "image_only_pages": image_only_pages,
                "ocr_pages": ocr_pages,
                "empty_pages": empty_pages,
                "has_outlines": bool(outlines),
                "outlines": outlines[:500],
                "page_map": page_map,
            }
            if ocr_result is not None:
                mean_conf = round(sum(ocr_block_confs) / len(ocr_block_confs), 3) if ocr_block_confs else None
                all_min_confs = ocr_block_min_confs + ocr_folio_confs
                min_conf = round(min(all_min_confs), 3) if all_min_confs else None
                pdf_metadata["ocr"] = {
                    "status": ocr_result.status,
                    "engine": ocr_result.engine,
                    "local_only": True,
                    "recognition_level_requested": ocr_result.recognition_level_requested,
                    "recognition_level_used": ocr_result.recognition_level_used,
                    "fallback_reason": ocr_result.fallback_reason,
                    "cached": ocr_result.cached,
                    "duration_ms": ocr_result.duration_ms,
                    "duration_seconds": round(ocr_result.duration_ms / 1000.0, 3),
                    "pages_requested": len(ocr_result.requested_pages),
                    "pages_recognized": pages_recognized_by_ocr,
                    "recognized_pages": ocr_pages[:100],
                    "empty_ocr_pages": ocr_result.empty_ocr_pages[:100],
                    "failed_pages": ocr_result.failed_pages[:100],
                    "timed_out_pages": ocr_result.timed_out_pages[:100],
                    "skipped_limit_pages": ocr_result.skipped_limit_pages[:100],
                    "low_confidence_threshold": low_confidence_threshold,
                    "low_confidence_pages": low_confidence_pages[:100],
                    "low_confidence_page_count": len(low_confidence_pages),
                    "low_confidence_folio_pages": low_confidence_folio_pages[:100],
                    "low_confidence_folio_page_count": len(low_confidence_folio_pages),
                    "low_confidence_block_count": low_confidence_block_count,
                    "ocr_block_count": ocr_block_count,
                    "mean_confidence": mean_conf,
                    "min_confidence": min_conf,
                    "limits": copy.deepcopy(ocr_result.limits),
                    "limits_hit": list(ocr_result.limits_hit),
                    "unavailable_reason": ocr_result.unavailable_reason,
                }

            output.metadata["pdf"] = pdf_metadata
            output.metadata["coverage"] = {
                "text_layer": pages_with_native_text > 0,
                "all_pages_text_layer": page_count > 0 and pages_with_native_text == page_count,
                "ocr_applied": pages_recognized_by_ocr > 0,
                "ocr_needed": pages_needing_ocr > 0,
                "image_text": pages_recognized_by_ocr > 0,
                "all_pages_readable": page_count > 0 and pages_with_text == page_count,
                "has_low_confidence_ocr": bool(low_confidence_pages),
                "printed_page_evidence": has_any_page_evidence,
                "outlines": bool(outlines),
            }
            return output.finish()
    except ExtractionError:
        raise
    except (
        PyPdfError,
        RecursionError,
        OverflowError,
        IndexError,
        AttributeError,
        ZeroDivisionError,
        OSError,
        ValueError,
        KeyError,
        TypeError,
    ) as exc:
        detail = (exc.strerror or type(exc).__name__) if isinstance(exc, OSError) else (str(exc) or type(exc).__name__)
        raise ExtractionError(f"Could not safely extract PDF: {detail}") from None
