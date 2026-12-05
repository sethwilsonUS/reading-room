"""On-device PDF OCR tests (cross-platform fake backend + real macOS Vision test).

Every scanned PDF fixture is generated programmatically using Pillow and pypdf
with invented prose. No real books, private records, or network/cloud services
are ever used.
"""
from __future__ import annotations

import dataclasses
import errno
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import socket
import stat
import subprocess
import sys
import time

from fastapi.testclient import TestClient
import numpy as np
from PIL import Image, ImageDraw, ImageFont
from pypdf import PdfWriter
from pypdf.generic import (
    ArrayObject,
    DecodedStreamObject,
    DictionaryObject,
    NameObject,
    NumberObject,
    TextStringObject,
)
import pytest

from book_library import disk_guard, intake, pdf_ocr, review_ai, semantic, semantic_library
from book_library.ai_permissions import ExternalAIProhibitedError
from book_library.citations import cite_passage
from book_library.extract import ExtractionError, extract_file
from book_library.pdf_extract import extract_pdf
from book_library.pdf_ocr import (
    DEFAULT_LOW_CONFIDENCE_THRESHOLD,
    MacOSVisionOcrBackend,
    OcrDocumentResult,
    OcrObservation,
    OcrPageResult,
    UnavailableOcrBackend,
    load_ocr_cache,
    ocr_availability,
    reset_vision_probe_cache,
    run_pdf_ocr,
    save_ocr_cache,
    slice_block_ocr,
    summarize_blocks_ocr,
)
from book_library.service import Library
from book_library.storage_maintenance import storage as storage_report
from book_library.unit_citations import cite_selection, cite_unit, create_selection, selection as get_selection
from book_library.unit_reading import read_unit
from book_library.web import create_app


@pytest.fixture(autouse=True)
def _isolate_vision_probe_cache():
    """Prevent module-global Vision probe/fallback state from leaking across tests."""
    reset_vision_probe_cache()
    try:
        yield
    finally:
        reset_vision_probe_cache()


def _load_synthetic_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = [
        "/System/Library/Fonts/Supplemental/Georgia.ttf",
        "/System/Library/Fonts/Helvetica.ttc",
        "/System/Library/Fonts/Times.ttc",
        "/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ]
    for candidate in candidates:
        if Path(candidate).is_file():
            try:
                return ImageFont.truetype(candidate, size)
            except OSError:
                continue
    return ImageFont.load_default()


def _render_synthetic_scan_image(lines: list[tuple[int, int, str, int]]) -> Image.Image:
    """Render invented prose onto a white 1224x1584 (200 DPI US Letter) bitmap."""
    img = Image.new("RGB", (1224, 1584), "white")
    draw = ImageDraw.Draw(img)
    for x, y, text, font_px in lines:
        draw.text((x, y), text, fill="black", font=_load_synthetic_font(font_px))
    return img


def make_synthetic_scanned_pdf(
    path: Path,
    pages: list[dict],
    *,
    page_labels: list[tuple[int, dict]] | None = None,
) -> Path:
    """Create a synthetic PDF mixing image-only raster pages and/or native text pages."""
    path.parent.mkdir(parents=True, exist_ok=True)
    writer = PdfWriter()
    font_regular = writer._add_object(
        DictionaryObject({
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        })
    )
    for spec in pages:
        width = spec.get("width", 612)
        height = spec.get("height", 792)
        page = writer.add_blank_page(width=width, height=height)
        resources = DictionaryObject()
        stream_parts: list[bytes] = []

        if spec.get("scan_lines") is not None or spec.get("blank_image"):
            if spec.get("scan_lines") is not None:
                im = _render_synthetic_scan_image(spec["scan_lines"])
            else:
                im = Image.new("RGB", (64, 64), "white")
            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=92)
            xobj = DecodedStreamObject()
            xobj.update({
                NameObject("/Type"): NameObject("/XObject"),
                NameObject("/Subtype"): NameObject("/Image"),
                NameObject("/Width"): NumberObject(im.width),
                NameObject("/Height"): NumberObject(im.height),
                NameObject("/ColorSpace"): NameObject("/DeviceRGB"),
                NameObject("/BitsPerComponent"): NumberObject(8),
                NameObject("/Filter"): NameObject("/DCTDecode"),
            })
            xobj._data = buf.getvalue()
            img_ref = writer._add_object(xobj)
            resources[NameObject("/XObject")] = DictionaryObject({NameObject("/Im0"): img_ref})
            stream_parts.append(f"q {width} 0 0 {height} 0 0 cm /Im0 Do Q\n".encode("ascii"))

        if spec.get("text_lines"):
            resources[NameObject("/Font")] = DictionaryObject({NameObject("/F1"): font_regular})
            for x, y, text, size in spec["text_lines"]:
                escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
                stream_parts.append(
                    f"BT /F1 {size:.1f} Tf {x:.1f} {y:.1f} Td (".encode("ascii")
                    + escaped.encode("latin-1", errors="replace")
                    + b") Tj ET\n"
                )

        page[NameObject("/Resources")] = resources
        if stream_parts:
            content = DecodedStreamObject()
            content.set_data(b"".join(stream_parts))
            page[NameObject("/Contents")] = writer._add_object(content)

    if page_labels is not None:
        nums = ArrayObject()
        for start_idx, label_spec in page_labels:
            entry = DictionaryObject()
            for k, v in label_spec.items():
                if k == "/S":
                    entry[NameObject(k)] = NameObject(v)
                elif k == "/P":
                    entry[NameObject(k)] = TextStringObject(v)
                elif k == "/St":
                    entry[NameObject(k)] = NumberObject(int(v))
            nums.append(NumberObject(start_idx))
            nums.append(entry)
        writer._root_object[NameObject("/PageLabels")] = writer._add_object(
            DictionaryObject({NameObject("/Nums"): nums})
        )

    with path.open("wb") as out:
        writer.write(out)
    return path


class FakeLocalOcrBackend:
    """Deterministic on-device OCR backend for cross-platform tests (macOS + Linux CI)."""

    engine = "macos_vision"
    local_only = True

    def __init__(
        self,
        pages_map: dict[int, list[OcrObservation]],
        *,
        duration_ms: int = 340,
        recognition_level: str = "accurate",
        timed_out_pages: set[int] | None = None,
        failed_pages: set[int] | None = None,
    ):
        self.pages_map = pages_map
        self.duration_ms = duration_ms
        self.recognition_level = recognition_level
        self.timed_out_pages = set(timed_out_pages or ())
        self.failed_pages = set(failed_pages or ())
        self.calls: list[tuple[Path, list[int]]] = []

    def availability(self) -> tuple[bool, str | None]:
        return True, None

    def recognize_pdf_pages(
        self,
        pdf_path: Path,
        pdf_pages: list[int],
        *,
        max_pages: int = 200,
        page_timeout_s: float = 20.0,
        total_timeout_s: float = 300.0,
        low_confidence_threshold: float = DEFAULT_LOW_CONFIDENCE_THRESHOLD,
    ) -> OcrDocumentResult:
        requested = sorted(pdf_pages)
        self.calls.append((Path(pdf_path), requested))
        target = requested[:max_pages]
        skipped = requested[max_pages:]
        pages: dict[int, OcrPageResult] = {}
        timed_out: list[int] = []
        failed: list[int] = []
        limits_hit: list[str] = []
        warnings: list[str] = []
        if skipped:
            limits_hit.append("max_pages")
            warnings.append(f"On-device OCR capped at {max_pages} image-only pages per PDF.")
        for p in target:
            if p in self.timed_out_pages:
                timed_out.append(p)
                continue
            if p in self.failed_pages:
                failed.append(p)
                continue
            obs = [dataclasses.replace(o) for o in self.pages_map.get(p, [])]
            pages[p] = OcrPageResult(
                pdf_page=p,
                width_pt=612.0,
                height_pt=792.0,
                observations=obs,
                duration_ms=max(1, self.duration_ms // max(1, len(target))),
                recognition_level=self.recognition_level,
                revision=3,
            )
        if timed_out:
            limits_hit.append("timeout")
            warnings.append(f"On-device OCR timed out on {len(timed_out)} page(s).")
        recognized = sorted(p for p, res in pages.items() if res.observations)
        empty = sorted(p for p, res in pages.items() if not res.observations)
        if recognized:
            status = "partial" if (skipped or timed_out or failed or empty) else "completed"
        elif pages and not (skipped or timed_out or failed):
            status = "no_text_recognized"
        else:
            status = "failed"
        return OcrDocumentResult(
            status=status,
            engine=self.engine,
            local_only=True,
            pages=pages,
            requested_pages=requested,
            recognized_pages=recognized,
            empty_ocr_pages=empty,
            failed_pages=failed,
            timed_out_pages=timed_out,
            skipped_limit_pages=skipped,
            duration_ms=self.duration_ms,
            recognition_level_requested=self.recognition_level,
            recognition_level_used=self.recognition_level,
            low_confidence_threshold=low_confidence_threshold,
            limits={
                "max_pages": max_pages,
                "page_timeout_s": page_timeout_s,
                "total_timeout_s": total_timeout_s,
                "render_dpi": 200.0,
                "max_image_dimension": 4096,
                "low_confidence_threshold": low_confidence_threshold,
                "macos_vision_only": True,
                "cloud_fallback": False,
            },
            limits_hit=limits_hit,
            warnings=warnings,
        )


def _drain_intake(lib: Library, limit: int = 20) -> None:
    for _ in range(limit):
        if not intake.run_next(lib):
            break


def _block_all_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def _deny(*args, **kwargs):
        raise AssertionError(f"Network access is forbidden during on-device OCR: {args!r}")

    monkeypatch.setattr(socket, "create_connection", _deny)
    monkeypatch.setattr(socket, "getaddrinfo", _deny)

    class _NoNetSocket(socket.socket):
        def connect(self, *args, **kwargs):
            raise AssertionError(f"Outbound socket.connect is forbidden during on-device OCR: {args!r}")

        def connect_ex(self, *args, **kwargs):
            raise AssertionError(f"Outbound socket.connect_ex is forbidden during on-device OCR: {args!r}")

    monkeypatch.setattr(socket, "socket", _NoNetSocket)


def test_full_scan_ocr_end_to_end_reading_citations_and_low_confidence_flagging(tmp_path, monkeypatch):
    _block_all_network(monkeypatch)
    root = tmp_path / "books"
    scan_pdf = make_synthetic_scanned_pdf(
        root / "Cedar Scan" / "CedarScan.pdf",
        pages=[
            {"blank_image": True},
            {"blank_image": True},
        ],
    )
    original_sha = hashlib.sha256(scan_pdf.read_bytes()).hexdigest()

    fake_backend = FakeLocalOcrBackend(
        {
            1: [
                OcrObservation("Chapter One: Cedar Lanterns", 0.96, 0.12, 0.87, 0.56, 0.028),
                OcrObservation("Quiet lanterns illuminate the orchard bridge beside the creek.", 0.95, 0.12, 0.81, 0.68, 0.016),
                OcrObservation("41", 0.94, 0.48, 0.05, 0.03, 0.015),
            ],
            2: [
                OcrObservation("Masons repaired the limestone arch before winter.", 0.93, 0.12, 0.84, 0.62, 0.016),
                OcrObservation("Faded archival marginalia notes timber bracing.", 0.41, 0.12, 0.818, 0.60, 0.016),
                OcrObservation("42", 0.92, 0.48, 0.05, 0.03, 0.015),
            ],
        },
        duration_ms=485,
    )

    lib = Library(root, ocr_backend=fake_backend)
    job = lib.intake(
        scan_pdf.parent,
        context={"provider": "local", "metadata": {"title": "Cedar Lanterns"}},
        ai_permission="local-only",
        ai_permission_reason="Synthetic scan kept local.",
        local_only=True,
    )
    _drain_intake(lib)

    # 1. Original PDF bytes are completely untouched.
    assert hashlib.sha256(scan_pdf.read_bytes()).hexdigest() == original_sha
    assert len(fake_backend.calls) == 1
    assert fake_backend.calls[0][1] == [1, 2]

    # 2. Private .library/ocr/ cache exists, reports in storage, and survives rebuilds without re-OCR.
    ocr_cache_files = list((lib.state / "ocr").glob("*.json.gz"))
    assert len(ocr_cache_files) == 1
    stor = storage_report(lib)
    assert stor["components"]["ocr"]["files"] == 1
    assert stor["components"]["ocr"]["logical_bytes"] > 0

    for ext_cache in (lib.state / "extractions").glob("*.json.gz"):
        ext_cache.unlink()
    lib.sync(rebuild=True, semantic=False)
    assert len(fake_backend.calls) == 1  # Reused .library/ocr/ cache!
    assert hashlib.sha256(scan_pdf.read_bytes()).hexdigest() == original_sha

    # 3. Intake status & coverage report duration, recognized pages, low-confidence counts, and limits.
    status = lib.intake_status(job["id"])
    assert status["status"] == "complete"
    assert status["readiness"]["text"] == "ready"
    assert "needs_ocr" not in status
    cov = status["ocr_coverage"]
    assert cov["pages_recognized"] == 2
    assert cov["pages_needing_ocr"] == 0
    assert cov["low_confidence_pages"] == 1
    assert cov["low_confidence_blocks"] == 1
    assert cov["ocr_duration_ms"] == 485
    assert cov["ocr_duration_seconds"] == 0.485
    assert cov["local_only"] is True
    assert cov["limits"]["macos_vision_only"] is True
    assert cov["limits"]["cloud_fallback"] is False
    assert status["ocr_report"][0]["ocr_pages"] == [1, 2]
    assert status["ocr_report"][0]["low_confidence_pages"] == [2]

    # 4. Reading views expose OCR provenance and flag low-confidence blocks.
    hit = lib.search("orchard bridge", engine="exact")["direct"][0]
    assert "printed page 41 (pending verification; PDF page 1)" in hit["location"]
    reading = lib.read(hit["id"], context=2)
    assert reading["ocr"]["has_ocr"] is True
    assert reading["ocr"]["low_confidence"] is True
    p1_block = next(b for b in reading["blocks"] if "orchard bridge" in b["text"])
    p2_block = next(b for b in reading["blocks"] if "Faded archival marginalia" in b["text"])
    assert p1_block["text_source"] == "ocr"
    assert p1_block["ocr"]["low_confidence"] is False
    assert p1_block["ocr"]["min_confidence"] == 0.95
    assert p1_block["locator"]["printed_page_evidence"]["label"] == "41"
    assert p1_block["locator"]["printed_page_evidence"]["status"] == "pending_verification"
    assert p1_block["locator"]["printed_page_evidence"]["text_source"] == "ocr"
    assert p2_block["text_source"] == "ocr"
    assert p2_block["ocr"]["low_confidence"] is True
    assert p2_block["ocr"]["min_confidence"] == 0.41
    assert len(p2_block["ocr"]["low_confidence_spans"]) == 1

    # Reading unit view preserves low-confidence flags and limitations.
    outline = lib.contents(hit["work_id"])
    unit_id = outline["nodes"][0]["unit_id"]
    unit_view = lib.read_unit(unit_id)
    assert unit_view["ocr"]["low_confidence"] is True
    assert any("low-confidence OCR" in lim for lim in unit_view["limitations"])

    # 5. Citations flag low-confidence OCR in cite, cite_unit, and span-accurate cite_selection.
    p_cite = cite_passage(lib, hit["id"])
    assert p_cite["ocr"]["low_confidence"] is True
    assert "ocr.low_confidence" in p_cite["review_fields"]
    assert p_cite["needs_review"] is True
    assert p_cite["ready"] is False
    assert any("low-confidence OCR" in w for w in p_cite["warnings"])
    assert p_cite["locator"]["value"] == "41–42"
    assert p_cite["locator"]["verified"] is False
    assert p_cite["locator"]["status"] == "pending_verification"

    u_cite = cite_unit(lib, unit_id)
    assert u_cite["ocr"]["low_confidence"] is True
    assert "ocr.low_confidence" in u_cite["review_fields"]
    assert any("low-confidence OCR" in w for w in u_cite["warnings"])

    unit_p2 = next(b for b in unit_view["blocks"] if "Faded archival marginalia" in b["text"])
    # Selection covering ONLY the high-confidence first sentence of the mixed block:
    first_sentence_end = unit_p2["text"].index("Faded archival") - 1
    sel_high = create_selection(
        lib, unit_id, [{"block_id": unit_p2["id"], "start": 0, "end": first_sentence_end}]
    )
    assert sel_high["ocr"]["low_confidence"] is False
    sel_high_cite = cite_selection(lib, sel_high["id"])
    assert sel_high_cite["ocr"]["low_confidence"] is False
    assert "ocr.low_confidence" not in sel_high_cite["review_fields"]

    # Selection overlapping the low-confidence second sentence:
    low_start = unit_p2["text"].index("Faded archival")
    sel_low = create_selection(
        lib, unit_id, [{"block_id": unit_p2["id"], "start": low_start, "end": len(unit_p2["text"])}]
    )
    assert sel_low["ocr"]["low_confidence"] is True
    assert any("low-confidence OCR" in w for w in sel_low.get("warnings", []))
    sel_low_cite = cite_selection(lib, sel_low["id"])
    assert sel_low_cite["ocr"]["low_confidence"] is True
    assert "ocr.low_confidence" in sel_low_cite["review_fields"]
    assert any("low-confidence OCR" in w for w in sel_low_cite["warnings"])

    # Even after manually verifying work bibliography and locator, low-confidence OCR stays flagged.
    lib.annotate(
        hit["work_id"],
        {
            "field": "bibliography",
            "value": {
                "title": "Cedar Lanterns",
                "authors": [{"given": "Elena", "family": "Vance"}],
                "publisher": "Orchard Press",
                "year": "2024",
            },
            "status": "confirmed",
            "origin": "user",
            "evidence": "Verified against synthetic title page.",
        },
    )
    verified_loc = {"type": "page", "value": "42", "verified": True, "evidence": "Checked synthetic scan."}
    verified_low_cite = cite_selection(lib, sel_low["id"], locator=verified_loc)
    assert "ocr.low_confidence" in verified_low_cite["review_fields"]
    assert verified_low_cite["ready"] is False
    assert verified_low_cite["needs_review"] is True

    # Low-confidence folio on an otherwise high-confidence OCR page still flags the citation cleanly.
    folio_backend = FakeLocalOcrBackend(
        {
            1: [
                OcrObservation("Crisp paragraph text recognized with high confidence.", 0.96, 0.12, 0.82, 0.60, 0.016),
                OcrObservation("77", 0.44, 0.48, 0.05, 0.03, 0.015),
            ]
        },
        duration_ms=120,
    )
    lib_folio = Library(tmp_path / "folio_books", ocr_backend=folio_backend)
    folio_pdf = make_synthetic_scanned_pdf(
        tmp_path / "folio_books" / "Low Folio" / "LowFolio.pdf",
        pages=[{"blank_image": True}],
    )
    lib_folio.intake(
        folio_pdf.parent,
        context={"provider": "local", "metadata": {"title": "Low Folio"}},
        ai_permission="local-only",
        local_only=True,
    )
    _drain_intake(lib_folio)
    f_hit = lib_folio.search("high confidence", engine="exact")["direct"][0]
    f_cite = cite_passage(lib_folio, f_hit["id"])
    assert f_cite["ocr"]["low_confidence"] is True
    assert f_cite["ocr"]["low_confidence_text"] is False
    assert f_cite["ocr"]["low_confidence_folio"] is True
    assert f_cite["ocr"]["min_confidence"] == 0.44
    assert "ocr.low_confidence" in f_cite["review_fields"]
    assert any("printed page folio" in w and "44%" in w for w in f_cite["warnings"])

    # 6. Web API responses carry OCR flags and intake coverage cleanly.
    app = create_app(lib, enable_intake_worker=False)
    client = TestClient(app, base_url="http://127.0.0.1:18765")
    resp_read = client.get(f"/api/ui/read/{hit['id']}")
    assert resp_read.status_code == 200
    assert resp_read.json()["data"]["reading"]["ocr"]["low_confidence"] is True
    resp_cite = client.get(f"/api/ui/cite/{hit['id']}")
    assert resp_cite.status_code == 200
    assert resp_cite.json()["data"]["citation"]["ocr"]["low_confidence"] is True
    resp_intake = client.get(f"/api/ui/intake/{job['id']}")
    assert resp_intake.status_code == 200
    assert resp_intake.json()["data"]["job"]["ocr_coverage"]["ocr_duration_ms"] == 485


def test_partial_scan_merges_native_text_layer_and_ocr_pages_with_two_column_order(tmp_path, monkeypatch):
    _block_all_network(monkeypatch)
    root = tmp_path / "books"
    partial_pdf = make_synthetic_scanned_pdf(
        root / "Mixed Journal" / "MixedJournal.pdf",
        pages=[
            {
                "text_lines": [
                    (72, 700, "Native text-layer opening about harbor lanterns.", 11),
                ]
            },
            {"blank_image": True},
        ],
        page_labels=[(0, {"/S": "/D", "/St": 101})],
    )

    # Only page 2 should be sent to OCR; page 2 has a two-column layout.
    fake_backend = FakeLocalOcrBackend(
        {
            2: [
                OcrObservation("Left column scanned line one", 0.94, 0.08, 0.84, 0.36, 0.015),
                OcrObservation("Right column scanned line one", 0.91, 0.54, 0.84, 0.36, 0.015),
                OcrObservation("continues down the left side.", 0.93, 0.08, 0.818, 0.36, 0.015),
                OcrObservation("continues down the right side.", 0.92, 0.54, 0.818, 0.36, 0.015),
            ]
        },
        duration_ms=210,
    )

    ext = extract_file(partial_pdf, ocr_backend=fake_backend)
    assert len(fake_backend.calls) == 1
    assert fake_backend.calls[0][1] == [2]  # Page 1 native text was NOT sent to OCR.

    pdf_meta = ext["metadata"]["pdf"]
    assert pdf_meta["text_layer_status"] == "mixed_text_and_ocr"
    assert pdf_meta["needs_ocr"] is False
    assert pdf_meta["pages_with_native_text"] == 1
    assert pdf_meta["pages_recognized_by_ocr"] == 1
    assert pdf_meta["ocr_pages"] == [2]
    assert pdf_meta["page_map"][1]["column_count"] == 2

    blocks = [b for b in ext["blocks"] if b["kind"] != "pagebreak"]
    assert [b["text"] for b in blocks] == [
        "Native text-layer opening about harbor lanterns.",
        "Left column scanned line one continues down the left side.",
        "Right column scanned line one continues down the right side.",
    ]
    assert "text_source" not in blocks[0]
    assert blocks[1]["text_source"] == "ocr"
    assert blocks[1]["locator"]["column"] == 1
    assert blocks[2]["text_source"] == "ocr"
    assert blocks[2]["locator"]["column"] == 2
    assert blocks[0]["locator"]["printed_page_evidence"]["label"] == "101"
    assert blocks[1]["locator"]["printed_page_evidence"]["label"] == "102"

    lib = Library(root, ocr_backend=fake_backend)
    job = lib.intake(
        partial_pdf.parent,
        context={"provider": "local", "metadata": {"title": "Mixed Journal"}},
        ai_permission="local-only",
        local_only=True,
    )
    _drain_intake(lib)
    status = lib.intake_status(job["id"])
    assert status["status"] == "complete"
    assert status["readiness"]["text"] == "ready"
    assert len(lib.search("right side", engine="exact")["direct"]) == 1


def test_smu_local_only_scan_runs_on_device_ocr_and_never_reaches_external_ai(tmp_path, monkeypatch):
    _block_all_network(monkeypatch)
    root = tmp_path / "books"
    smu_scan = make_synthetic_scanned_pdf(
        root / "SMU Bridwell Scan" / "SMUScan.pdf",
        pages=[{"blank_image": True}],
        page_labels=[(0, {"/S": "/D", "/St": 14})],
    )
    open_scan = make_synthetic_scanned_pdf(
        root / "Public Notes Scan" / "OpenScan.pdf",
        pages=[{"blank_image": True}],
        page_labels=[(0, {"/S": "/D", "/St": 5})],
    )

    class PerFileFakeOcrBackend(FakeLocalOcrBackend):
        def __init__(self, by_name: dict[str, dict[int, list[OcrObservation]]]):
            super().__init__({}, duration_ms=175)
            self._by_name = by_name

        def recognize_pdf_pages(self, pdf_path: Path, pdf_pages: list[int], **kwargs) -> OcrDocumentResult:
            self.pages_map = self._by_name[Path(pdf_path).name]
            return super().recognize_pdf_pages(pdf_path, pdf_pages, **kwargs)

    fake_backend = PerFileFakeOcrBackend(
        {
            "SMUScan.pdf": {
                1: [
                    OcrObservation("SMU_OCR_LOCAL_ONLY_TOKEN_9042 Bridwell seminar handout.", 0.94, 0.12, 0.82, 0.68, 0.016),
                ]
            },
            "OpenScan.pdf": {
                1: [
                    OcrObservation("OPEN_OCR_ALLOWED_TOKEN_3141 Personal seminar notes.", 0.96, 0.12, 0.82, 0.68, 0.016),
                ]
            },
        }
    )
    lib = Library(root, ocr_backend=fake_backend)

    # Enable budget acceptance before intake; configure OpenAI semantic engine right before build_index.
    from book_library import public_config

    public_config.accept_budget(
        lib,
        timezone="UTC",
        approval_evidence="Synthetic test budget acceptance.",
    )
    embedded_texts: list[str] = []
    review_calls: list[str] = []

    def fake_external_embed(_state, texts, scope="pilot", **_kwargs):
        embedded_texts.extend(texts)
        vectors = np.ones((len(texts), semantic.OPENAI_DIMENSIONS), dtype=np.float32)
        return vectors / np.linalg.norm(vectors, axis=1, keepdims=True)

    def fail_external_review(*args, **kwargs):
        review_calls.append("openai_review")
        raise AssertionError("SMU local-only OCR text must NEVER reach external AI metadata review.")

    monkeypatch.setattr(semantic, "embed_openai", fake_external_embed)
    monkeypatch.setattr(review_ai, "suggest", fail_external_review)

    job = lib.intake(
        smu_scan.parent,
        context={
            "provider": "smu_libraries",
            "source_label": "SMU Bridwell Library scanned reserve",
            "metadata": {"title": "SMU Seminar Scan"},
        },
    )
    assert job["ai_processing_permission"]["is_local_only"] is True
    assert job["ai_processing_permission"]["origin"] == "institutional_license"

    open_job = lib.intake(
        open_scan.parent,
        context={"provider": "local", "metadata": {"title": "Personal Seminar Notes"}},
        ai_permission="external-allowed",
        ai_permission_reason="Personal notes scan approved for external semantic search.",
    )
    assert open_job["ai_processing_permission"]["allows_external_ai"] is True

    _drain_intake(lib)
    status = lib.intake_status(job["id"])
    assert status["status"] == "complete"
    assert status["readiness"]["text"] == "ready"
    assert status["readiness"]["metadata_review"] == "skipped_local_only"
    assert review_calls == []

    # Building the external OpenAI semantic index embeds only the external-allowed scan
    # and never sends SMU local-only OCR text to semantic.embed_openai.
    semantic_library.configure_engine(lib, "openai", approval_evidence="Synthetic OpenAI engine approval.")
    built = semantic_library.build_index(lib)
    assert built["eligible_books"] == 1
    assert built["local_only_skipped_books"] == 1
    assert any("OPEN_OCR_ALLOWED_TOKEN_3141" in text for text in embedded_texts)
    assert not any("SMU_OCR_LOCAL_ONLY_TOKEN_9042" in text for text in embedded_texts)
    assert review_calls == []

    # Exact search finds the on-device OCR text locally.
    hits = lib.search("SMU_OCR_LOCAL_ONLY_TOKEN_9042", engine="exact")["direct"]
    assert len(hits) == 1

    # Explicitly attempting external AI review still fails closed for SMU scan.
    with pytest.raises(ExternalAIProhibitedError):
        lib.review_intake(job["id"])
    assert review_calls == []

    # Cloud/non-local OCR backend is strictly rejected.
    class ForbiddenCloudOcr:
        engine = "cloud_ocr"
        local_only = False

        def availability(self):
            return True, None

        def recognize_pdf_pages(self, *args, **kwargs):
            raise AssertionError("Cloud OCR must never be invoked.")

    with pytest.raises(ExtractionError, match="strictly on-device"):
        extract_pdf(smu_scan, ocr_backend=ForbiddenCloudOcr())


def test_non_macos_unavailable_ocr_limits_and_cache_boundary_validation(tmp_path, monkeypatch):
    _block_all_network(monkeypatch)
    root = tmp_path / "books"
    scan_pdf = make_synthetic_scanned_pdf(
        root / "Four Page Scan" / "FourPageScan.pdf",
        pages=[{"blank_image": True} for _ in range(4)],
    )

    # 1. Unavailable platform (e.g. Linux CI): graceful ocr_unavailable with zero cloud fallback.
    unavailable = UnavailableOcrBackend("On-device macOS Vision OCR is unavailable on Linux.")
    avail = ocr_availability(unavailable)
    assert avail["available"] is False
    assert avail["local_only"] is True

    lib_linux = Library(root, ocr_backend=unavailable)
    job = lib_linux.intake(
        scan_pdf.parent,
        context={"provider": "local", "metadata": {"title": "Four Page Scan"}},
        ai_permission="local-only",
        local_only=True,
    )
    _drain_intake(lib_linux)
    linux_status = lib_linux.intake_status(job["id"])
    assert linux_status["status"] == "needs_attention"
    assert linux_status["reason_code"] == "needs_ocr"
    assert linux_status["readiness"]["text"] == "needs_ocr"
    assert linux_status["ocr_coverage"]["limits_hit"] == ["platform_unavailable"]
    assert "unavailable" in linux_status["reason"].lower()

    # 2. Moving the same library to a host with OCR available upgrades the scan cleanly on sync.
    capped_backend = FakeLocalOcrBackend(
        {
            1: [OcrObservation("Page one recognized cleanly.", 0.95, 0.12, 0.82, 0.50, 0.016)],
            2: [OcrObservation("Page two recognized cleanly.", 0.94, 0.12, 0.82, 0.50, 0.016)],
            3: [OcrObservation("Page three would be beyond cap.", 0.94, 0.12, 0.82, 0.50, 0.016)],
            4: [OcrObservation("Page four would be beyond cap.", 0.94, 0.12, 0.82, 0.50, 0.016)],
        },
        duration_ms=260,
    )
    capped_ext = extract_pdf(scan_pdf, ocr_backend=capped_backend, ocr_max_pages=2)
    assert capped_ext["metadata"]["pdf"]["text_layer_status"] == "partial"
    assert capped_ext["metadata"]["pdf"]["pages_recognized_by_ocr"] == 2
    assert capped_ext["metadata"]["pdf"]["pages_needing_ocr"] == 2
    assert capped_ext["metadata"]["pdf"]["ocr"]["skipped_limit_pages"] == [3, 4]
    assert "max_pages" in capped_ext["metadata"]["pdf"]["ocr"]["limits_hit"]

    timeout_backend = FakeLocalOcrBackend(
        {
            1: [OcrObservation("Page one completed before timeout.", 0.95, 0.12, 0.82, 0.50, 0.016)],
        },
        duration_ms=900,
        timed_out_pages={2, 3, 4},
    )
    lib_mac = Library(root, ocr_backend=timeout_backend)
    lib_mac.resume_intake(job["id"])
    _drain_intake(lib_mac)
    partial_status = lib_mac.intake_status(job["id"])
    assert partial_status["status"] == "needs_attention"
    assert partial_status["reason_code"] == "partial_ocr"
    assert partial_status["readiness"]["text"] == "partial"
    assert partial_status["ocr_coverage"]["pages_recognized"] == 1
    assert partial_status["ocr_coverage"]["pages_needing_ocr"] == 3
    assert "timeout" in partial_status["ocr_coverage"]["limits_hit"]
    assert partial_status["ocr_report"][0]["timed_out_pages"] == [2, 3, 4]

    # 3. Runtime boundary validation on corrupt/malformed .library/ocr/ cache payloads.
    cache_dir = tmp_path / "ocr-cache"
    sha = "a" * 64
    valid_res = capped_backend.recognize_pdf_pages(scan_pdf, [1, 2])
    saved = save_ocr_cache(cache_dir, pdf_sha256=sha, result=valid_res)
    assert saved is not None and saved.is_file()
    loaded = load_ocr_cache(
        cache_dir,
        pdf_sha256=sha,
        engine="macos_vision",
        requested_pages=[1, 2],
        max_pages=200,
        low_confidence_threshold=DEFAULT_LOW_CONFIDENCE_THRESHOLD,
    )
    assert loaded is not None and loaded.cached is True

    # Negative test: duplicate page entry in cache is rejected.
    with gzip.open(saved, "wt", encoding="utf-8") as out:
        dup_payload = valid_res.to_cache_dict(pdf_sha256=sha)
        dup_payload["pages"].append(dict(dup_payload["pages"][0]))
        json.dump(dup_payload, out)
    assert (
        load_ocr_cache(
            cache_dir,
            pdf_sha256=sha,
            engine="macos_vision",
            requested_pages=[1, 2],
            max_pages=200,
            low_confidence_threshold=DEFAULT_LOW_CONFIDENCE_THRESHOLD,
        )
        is None
    )

    # Graphic-artifact filter rejects giant full-page solid-box hallucinations while preserving folios/headings.
    assert pdf_ocr.is_non_text_graphic_artifact(OcrObservation("I", 0.5, 0.17, 0.13, 0.64, 0.75)) is True
    assert pdf_ocr.is_non_text_graphic_artifact(OcrObservation("41", 0.92, 0.48, 0.04, 0.04, 0.018)) is False
    assert pdf_ocr.is_non_text_graphic_artifact(OcrObservation("IV", 0.88, 0.45, 0.85, 0.08, 0.09)) is False

    # Negative test: outer fields look valid, one nested observation lacks valid confidence.
    tampered = valid_res.to_cache_dict(pdf_sha256=sha)
    tampered["pages"][0]["observations"][0]["confidence"] = "not-a-number"
    with gzip.open(saved, "wt", encoding="utf-8") as out:
        json.dump(tampered, out)
    assert (
        load_ocr_cache(
            cache_dir,
            pdf_sha256=sha,
            engine="macos_vision",
            requested_pages=[1, 2],
            max_pages=200,
            low_confidence_threshold=DEFAULT_LOW_CONFIDENCE_THRESHOLD,
        )
        is None
    )

    # Negative tests: bool coercion, invalid limits, corrupt page dimensions, out-of-set/dup pages, symlinks.
    assert OcrPageResult.from_dict(
        {"pdf_page": 1, "width_pt": -10, "height_pt": 792, "observations": [], "duration_ms": 1, "recognition_level": "accurate"}
    ) is None
    assert OcrPageResult.from_dict(
        {"pdf_page": 1, "width_pt": 612, "height_pt": "bad", "observations": [], "duration_ms": 1, "recognition_level": "accurate"}
    ) is None

    for mutator in (
        lambda d: d.__setitem__("requested_pages", [True, 2]),
        lambda d: d["limits"].__setitem__("max_pages", True),
        lambda d: d["limits"].__setitem__("cloud_fallback", True),
        lambda d: d["limits"].__setitem__("macos_vision_only", False),
        lambda d: d["limits"].__setitem__("page_timeout_s", -5.0),
        lambda d: d.__setitem__("recognized_pages", [1, 99]),
        lambda d: d.__setitem__("recognized_pages", [1, 1]),
        lambda d: d.__setitem__("timed_out_pages", [2]),
        lambda d: d.__setitem__("failed_pages", [2]),
    ):
        bad = valid_res.to_cache_dict(pdf_sha256=sha)
        mutator(bad)
        with gzip.open(saved, "wt", encoding="utf-8") as out:
            json.dump(bad, out)
        assert (
            load_ocr_cache(
                cache_dir,
                pdf_sha256=sha,
                engine="macos_vision",
                requested_pages=[1, 2],
                max_pages=200,
                low_confidence_threshold=DEFAULT_LOW_CONFIDENCE_THRESHOLD,
            )
            is None
        )

    # Symlinked PDF path is rejected in run_pdf_ocr before digest() for any backend.
    link_pdf = tmp_path / "symlink_scan.pdf"
    link_pdf.symlink_to(scan_pdf)
    with pytest.raises(ValueError, match="symlink"):
        run_pdf_ocr(link_pdf, [1], backend=capped_backend, cache_dir=cache_dir)

    # MacOSVisionOcrBackend: rc==2 (PDF open/encryption/arg error) skips fast retry;
    # runtime error tags accurate_error_fallback_fast; timeout fallback TTL expires cleanly.
    reset_vision_probe_cache()
    monkeypatch.setattr(pdf_ocr, "_resolve_macos_swift", lambda: (True, "/usr/bin/swift", None))
    pass_levels: list[str] = []

    def fake_rc2(self, *args, level, **kwargs):
        pass_levels.append(level)
        return {}, [1], [], False, 2, "Encrypted PDF"

    monkeypatch.setattr(MacOSVisionOcrBackend, "_run_swift_pass", fake_rc2)
    rc2_res = MacOSVisionOcrBackend(recognition_level="auto").recognize_pdf_pages(scan_pdf, [1])
    assert pass_levels == ["accurate"]  # Did NOT retry fast mode on input error rc==2.
    assert rc2_res.status == "failed"

    pass_levels.clear()

    def fake_runtime_err(self, *args, level, **kwargs):
        pass_levels.append(level)
        if level == "accurate":
            return {}, [], [], False, 1, "Vision runtime failure"
        return {1: OcrPageResult(1, 612, 792, [OcrObservation("Recovered fast", 0.5, 0.1, 0.8, 0.4, 0.02)], 50, "fast")}, [], [], False, 0, ""

    monkeypatch.setattr(MacOSVisionOcrBackend, "_run_swift_pass", fake_runtime_err)
    err_res = MacOSVisionOcrBackend(recognition_level="auto").recognize_pdf_pages(scan_pdf, [1])
    assert pass_levels == ["accurate", "fast"]
    assert err_res.status == "completed"
    assert err_res.fallback_reason == "accurate_error"
    assert "accurate_error_fallback_fast" in err_res.limits_hit
    assert "accurate_timeout_fallback_fast" not in err_res.limits_hit

    # Timeout fallback TTL expires cleanly instead of permanently downgrading a server session.
    reset_vision_probe_cache()
    pass_levels.clear()
    now_clock = [1000.0]
    monkeypatch.setattr(pdf_ocr.time, "monotonic", lambda: now_clock[0])

    def fake_timeout_then_ok(self, *args, level, **kwargs):
        pass_levels.append(level)
        if level == "accurate" and now_clock[0] < 1200.0:
            return {}, [], [1], True, None, ""
        return {1: OcrPageResult(1, 612, 792, [OcrObservation("OK text", 0.9 if level == "accurate" else 0.5, 0.1, 0.8, 0.4, 0.02)], 30, level)}, [], [], False, 0, ""

    monkeypatch.setattr(MacOSVisionOcrBackend, "_run_swift_pass", fake_timeout_then_ok)
    b_auto = MacOSVisionOcrBackend(recognition_level="auto")
    r_first = b_auto.recognize_pdf_pages(scan_pdf, [1])
    assert r_first.recognition_level_used == "fast"
    assert pass_levels == ["accurate", "fast"]
    # Within TTL: uses fast directly without paying probe timeout again.
    now_clock[0] = 1050.0
    r_cached_ttl = b_auto.recognize_pdf_pages(scan_pdf, [1])
    assert r_cached_ttl.recognition_level_used == "fast"
    assert pass_levels == ["accurate", "fast", "fast"]
    # Past TTL (300s): re-probes accurate mode and recovers!
    now_clock[0] = 1400.0
    r_recovered = b_auto.recognize_pdf_pages(scan_pdf, [1])
    assert r_recovered.recognition_level_used == "accurate"
    assert pass_levels == ["accurate", "fast", "fast", "accurate"]
    reset_vision_probe_cache()


def test_long_low_confidence_paragraph_and_truncated_spans_fail_closed(tmp_path, monkeypatch):
    """Selecting lines 24-25 of a 25-line low-confidence paragraph stays flagged; truncated spans fail closed."""
    _block_all_network(monkeypatch)
    root = tmp_path / "books"
    scan_pdf = make_synthetic_scanned_pdf(
        root / "Long Scan" / "LongScan.pdf",
        pages=[{"blank_image": True}],
        page_labels=[(0, {"/S": "/D", "/St": 7})],
    )
    # 25 closely spaced lines inside a single paragraph, all at 0.40 confidence.
    obs = [
        OcrObservation(
            f"Paragraph line number {i:02d} with weathered scanned ink.",
            0.40,
            0.12,
            0.90 - i * 0.024,
            0.70,
            0.014,
        )
        for i in range(1, 26)
    ]
    backend = FakeLocalOcrBackend({1: obs}, duration_ms=140)
    lib = Library(root, ocr_backend=backend)
    job = lib.intake(
        scan_pdf.parent,
        context={"provider": "local", "metadata": {"title": "Long Scan"}},
        ai_permission="local-only",
        local_only=True,
    )
    _drain_intake(lib)
    assert lib.intake_status(job["id"])["status"] == "complete"

    hit = lib.search("line number 24", engine="exact")["direct"][0]
    unit_id = lib.contents(hit["work_id"])["nodes"][0]["unit_id"]
    unit_read = lib.read_unit(unit_id)
    long_block = next(b for b in unit_read["blocks"] if "line number 25" in b["text"])
    assert len(long_block["ocr"]["low_confidence_spans"]) == 25
    assert long_block["ocr"]["low_confidence_spans_truncated"] is False

    tail_start = long_block["text"].index("Paragraph line number 24")
    tail_end = len(long_block["text"])
    sel = create_selection(lib, unit_id, [{"block_id": long_block["id"], "start": tail_start, "end": tail_end}])
    assert sel["ocr"]["low_confidence"] is True
    assert sel["ocr"]["min_confidence"] == pytest.approx(0.40, abs=0.01)
    cite_sel = cite_selection(lib, sel["id"])
    assert cite_sel["ocr"]["low_confidence"] is True
    assert cite_sel["ocr"]["min_confidence"] == pytest.approx(0.40, abs=0.01)
    assert "ocr.low_confidence" in cite_sel["review_fields"]
    assert cite_sel["needs_review"] is True
    assert cite_sel["ready"] is False

    # Fail-closed check when spans are truncated or legacy count exceeds recorded spans.
    truncated_ocr = {
        "engine": "macos_vision",
        "recognition_level": "accurate",
        "confidence": 0.40,
        "min_confidence": 0.40,
        "low_confidence": True,
        "low_confidence_threshold": 0.75,
        "segment_count": 250,
        "low_confidence_segment_count": 250,
        "low_confidence_spans": [{"start": 0, "end": 50, "confidence": 0.40}],
        "low_confidence_spans_truncated": True,
    }
    sliced_trunc = slice_block_ocr(truncated_ocr, 100, 140)
    assert sliced_trunc is not None
    assert sliced_trunc["low_confidence"] is True
    assert sliced_trunc["min_confidence"] == 0.40

    legacy_capped = dict(truncated_ocr)
    legacy_capped.pop("low_confidence_spans_truncated")
    sliced_legacy = slice_block_ocr(legacy_capped, 100, 140)
    assert sliced_legacy is not None
    assert sliced_legacy["low_confidence"] is True
    assert sliced_legacy["min_confidence"] == 0.40

    # Clean untruncated sub-range clears low_confidence and keeps confidence >= min_confidence.
    mixed_ocr = {
        "engine": "macos_vision",
        "recognition_level": "accurate",
        "confidence": 0.65,
        "min_confidence": 0.40,
        "low_confidence": True,
        "low_confidence_threshold": 0.75,
        "segment_count": 2,
        "low_confidence_segment_count": 1,
        "low_confidence_spans": [{"start": 0, "end": 30, "confidence": 0.40}],
        "low_confidence_spans_truncated": False,
    }
    sliced_clean = slice_block_ocr(mixed_ocr, 40, 80)
    assert sliced_clean is not None
    assert sliced_clean["low_confidence"] is False
    assert sliced_clean["min_confidence"] == 0.75
    assert sliced_clean["confidence"] >= sliced_clean["min_confidence"]


def test_timed_out_partial_ocr_not_cached_and_recovers_on_resume_and_rebuild(tmp_path, monkeypatch):
    """Transient OCR timeouts are never cached and recover cleanly on resume_intake and sync(rebuild=True)."""
    _block_all_network(monkeypatch)
    root = tmp_path / "books"
    scan_pdf = make_synthetic_scanned_pdf(
        root / "Retry Scan" / "RetryScan.pdf",
        pages=[{"blank_image": True}, {"blank_image": True}],
        page_labels=[(0, {"/S": "/D", "/St": 1})],
    )
    timeout_backend = FakeLocalOcrBackend(
        {1: [OcrObservation("Page one recognized cleanly.", 0.94, 0.12, 0.82, 0.60, 0.016)]},
        duration_ms=400,
        timed_out_pages={2},
    )
    lib_timeout = Library(root, ocr_backend=timeout_backend)
    job = lib_timeout.intake(
        scan_pdf.parent,
        context={"provider": "local", "metadata": {"title": "Retry Scan"}},
        ai_permission="local-only",
        local_only=True,
    )
    _drain_intake(lib_timeout)
    partial = lib_timeout.intake_status(job["id"])
    assert partial["status"] == "needs_attention"
    assert partial["reason_code"] == "partial_ocr"
    assert partial["ocr_coverage"]["pages_recognized"] == 1
    assert partial["ocr_coverage"]["pages_needing_ocr"] == 1
    # Timed-out OCR outcome must NOT be saved as a settled cache, while already-completed page 1
    # IS preserved in a private partial checkpoint so retries only OCR remaining page 2.
    ocr_files = sorted(p.name for p in (root / ".library" / "ocr").glob("*.json.gz"))
    assert len(ocr_files) == 1
    assert ocr_files[0].endswith(".partial.json.gz")
    if os.name == "posix":
        assert stat.S_IMODE((root / ".library" / "ocr" / ocr_files[0]).stat().st_mode) == 0o600

    # Resuming with a healthy backend reuses cached page 1 and invokes Vision ONLY for page 2.
    healthy_backend = FakeLocalOcrBackend(
        {
            2: [OcrObservation("Page two recovered after timeout.", 0.93, 0.12, 0.82, 0.60, 0.016)],
        },
        duration_ms=220,
    )
    lib_healthy = Library(root, ocr_backend=healthy_backend)
    lib_healthy.resume_intake(job["id"])
    _drain_intake(lib_healthy)
    recovered = lib_healthy.intake_status(job["id"])
    assert recovered["status"] == "complete"
    assert recovered["readiness"]["text"] == "ready"
    assert recovered["ocr_coverage"]["pages_recognized"] == 2
    assert recovered["ocr_coverage"]["pages_needing_ocr"] == 0
    assert len(healthy_backend.calls) == 1
    assert healthy_backend.calls[0][1] == [2]
    settled_files = sorted(p.name for p in (root / ".library" / "ocr").glob("*.json.gz"))
    assert len(settled_files) == 1
    assert not settled_files[0].endswith(".partial.json.gz")
    assert len(lib_healthy.search("Page one recognized cleanly", engine="exact")["direct"]) == 1
    assert len(lib_healthy.search("recovered after timeout", engine="exact")["direct"]) == 1

    # Also verify direct sync(rebuild=True) recovers after an initial timeout without repeating page 1.
    root2 = tmp_path / "books2"
    scan_pdf2 = make_synthetic_scanned_pdf(
        root2 / "Rebuild Scan" / "RebuildScan.pdf",
        pages=[{"blank_image": True}, {"blank_image": True}],
    )
    lib_t2 = Library(root2, ocr_backend=timeout_backend)
    lib_t2.sync(semantic=False)
    t2_files = sorted(p.name for p in (root2 / ".library" / "ocr").glob("*.json.gz"))
    assert len(t2_files) == 1 and t2_files[0].endswith(".partial.json.gz")
    healthy_backend2 = FakeLocalOcrBackend(
        {
            2: [OcrObservation("Page two recovered on rebuild.", 0.93, 0.12, 0.82, 0.60, 0.016)],
        },
        duration_ms=200,
    )
    lib_h2 = Library(root2, ocr_backend=healthy_backend2)
    lib_h2.sync(semantic=False, rebuild=True)
    assert len(healthy_backend2.calls) == 1
    assert healthy_backend2.calls[0][1] == [2]
    assert len(lib_h2.search("Page one recognized cleanly", engine="exact")["direct"]) == 1
    assert len(lib_h2.search("recovered on rebuild", engine="exact")["direct"]) == 1


def test_linux_needs_ocr_resume_on_macos_unskips_work_target_and_restores_readiness(tmp_path, monkeypatch):
    """Resuming a Linux needs_ocr intake on macOS un-skips the work target and restores metadata_review readiness."""
    _block_all_network(monkeypatch)
    from book_library import public_config

    root = tmp_path / "books"
    scan_pdf = make_synthetic_scanned_pdf(
        root / "Linux To Mac Scan" / "LinuxToMac.pdf",
        pages=[{"blank_image": True}],
        page_labels=[(0, {"/S": "/D", "/St": 12})],
    )
    lib_linux = Library(root, ocr_backend=UnavailableOcrBackend("Unavailable on Linux."))
    public_config.accept_budget(
        lib_linux,
        timezone="UTC",
        approval_evidence="Synthetic test budget acceptance.",
    )
    job = lib_linux.intake(
        scan_pdf.parent,
        context={"provider": "local", "metadata": {"title": "Linux To Mac Scan"}},
        ai_permission="external-allowed",
        ai_permission_reason="Synthetic scan approved for review test.",
        review_metadata=True,
    )
    _drain_intake(lib_linux)
    initial = lib_linux.intake_status(job["id"])
    assert initial["status"] == "needs_attention"
    assert initial["reason_code"] == "needs_ocr"
    assert initial["readiness"]["metadata_review"] == "unavailable"
    assert any(t["scope"] == "work" and t["status"] == "skipped" for t in initial["targets"])

    reviewed_scopes: list[str] = []

    def fake_suggest(_lib, context, **_kwargs):
        reviewed_scopes.append(context["target"]["scope"])
        return {
            "status": "complete",
            "suggestions": [],
            "unresolved": [],
            "warnings": [],
            "coverage_complete": True,
        }

    monkeypatch.setattr(review_ai, "suggest", fake_suggest)

    mac_backend = FakeLocalOcrBackend(
        {
            1: [
                OcrObservation("Chapter One: Harbor Clocks", 0.95, 0.12, 0.86, 0.50, 0.028),
                OcrObservation("Brass harbor clocks chimed along the northern quay.", 0.94, 0.12, 0.80, 0.68, 0.016),
            ]
        },
        duration_ms=160,
    )
    lib_mac = Library(root, ocr_backend=mac_backend)
    lib_mac.resume_intake(job["id"])
    # Step 1: run _index only and verify work+section targets are both queued and readiness restored.
    assert intake.run_next(lib_mac) is True
    after_index = lib_mac.intake_status(job["id"])
    assert after_index["readiness"]["text"] == "ready"
    assert after_index["readiness"]["metadata_review"] == "pending"
    target_map = {(t["scope"], t["status"]) for t in after_index["targets"]}
    assert ("work", "queued") in target_map
    assert ("section", "queued") in target_map

    # Drain remaining semantic/review steps: both work and section targets must be reviewed!
    _drain_intake(lib_mac)
    final = lib_mac.intake_status(job["id"])
    assert final["status"] == "complete"
    assert final["readiness"]["text"] == "ready"
    assert final["readiness"]["metadata_review"] == "complete"
    assert "work" in reviewed_scopes
    assert "section" in reviewed_scopes


def test_folio_only_and_combined_text_folio_low_confidence_consistency(tmp_path, monkeypatch):
    """Consistent low-confidence tracking across /PageLabels override, folio-only, and combined text+folio scans."""
    _block_all_network(monkeypatch)
    root = tmp_path / "books"

    # (a) /PageLabels supersedes a low-confidence OCR folio -> must NOT flag low_confidence_pages or coverage.
    labeled_pdf = make_synthetic_scanned_pdf(
        root / "Labeled Scan" / "LabeledScan.pdf",
        pages=[{"blank_image": True}],
        page_labels=[(0, {"/S": "/D", "/St": 55})],
    )
    labeled_backend = FakeLocalOcrBackend(
        {
            1: [
                OcrObservation("High-confidence scanned body text on labeled page.", 0.96, 0.12, 0.80, 0.68, 0.016),
                OcrObservation("55", 0.42, 0.48, 0.04, 0.04, 0.016),
            ]
        },
        duration_ms=100,
    )
    labeled_ext = extract_file(labeled_pdf, ocr_backend=labeled_backend)
    assert labeled_ext["metadata"]["pdf"]["ocr"]["low_confidence_pages"] == []
    assert labeled_ext["metadata"]["pdf"]["ocr"]["low_confidence_folio_pages"] == []
    assert labeled_ext["metadata"]["coverage"]["has_low_confidence_ocr"] is False

    # (b) Folio-only low confidence (no /PageLabels): coverage, min_confidence, warnings, summarize_blocks_ocr, intake.
    folio_pdf = make_synthetic_scanned_pdf(
        root / "Folio Only" / "FolioOnly.pdf",
        pages=[{"blank_image": True}],
    )
    folio_backend = FakeLocalOcrBackend(
        {
            1: [
                OcrObservation("High-confidence prose with dim printed folio.", 0.96, 0.12, 0.80, 0.68, 0.016),
                OcrObservation("73", 0.45, 0.48, 0.04, 0.04, 0.016),
            ]
        },
        duration_ms=110,
    )
    folio_ext = extract_file(folio_pdf, ocr_backend=folio_backend)
    assert folio_ext["metadata"]["coverage"]["has_low_confidence_ocr"] is True
    assert folio_ext["metadata"]["pdf"]["ocr"]["min_confidence"] == pytest.approx(0.45, abs=0.01)
    assert folio_ext["metadata"]["pdf"]["ocr"]["low_confidence_pages"] == [1]
    assert folio_ext["metadata"]["pdf"]["ocr"]["low_confidence_folio_pages"] == [1]
    assert any("printed page folio" in w.lower() for w in folio_ext["warnings"])
    folio_summary = summarize_blocks_ocr(folio_ext["blocks"])
    assert folio_summary is not None
    assert folio_summary["low_confidence"] is True
    assert folio_summary["low_confidence_text"] is False
    assert folio_summary["low_confidence_folio"] is True
    assert folio_summary["low_confidence_pages"] == [1]

    lib_folio = Library(root / "folio-lib", ocr_backend=folio_backend)
    folio_pdf_in_lib = make_synthetic_scanned_pdf(
        root / "folio-lib" / "Folio Book" / "FolioBook.pdf",
        pages=[{"blank_image": True}],
    )
    fjob = lib_folio.intake(
        folio_pdf_in_lib.parent,
        context={"provider": "local", "metadata": {"title": "Folio Book"}},
        ai_permission="local-only",
        local_only=True,
    )
    _drain_intake(lib_folio)
    fstatus = lib_folio.intake_status(fjob["id"])
    assert fstatus["ocr_coverage"]["low_confidence_pages"] == 1
    assert fstatus["ocr_coverage"]["low_confidence_folio_pages"] == 1
    assert "printed folio" in fstatus["ocr_report"][0]["message"].lower()

    # (c) Combined low-confidence text (62%) AND lower-confidence folio (41%):
    # every surface emits BOTH warnings with exact distinct percentages (62% text, 41% folio).
    combo_root = tmp_path / "combo-lib"
    combo_pdf = make_synthetic_scanned_pdf(
        combo_root / "Combo Book" / "ComboBook.pdf",
        pages=[{"blank_image": True}],
    )
    combo_backend = FakeLocalOcrBackend(
        {
            1: [
                OcrObservation("Dim scanned body text at sixty-two percent.", 0.62, 0.12, 0.80, 0.68, 0.016),
                OcrObservation("88", 0.41, 0.48, 0.04, 0.04, 0.016),
            ]
        },
        duration_ms=130,
    )
    lib_combo = Library(combo_root, ocr_backend=combo_backend)
    cjob = lib_combo.intake(
        combo_pdf.parent,
        context={"provider": "local", "metadata": {"title": "Combo Book"}},
        ai_permission="local-only",
        local_only=True,
    )
    _drain_intake(lib_combo)
    hit = lib_combo.search("sixty-two percent", engine="exact")["direct"][0]
    assert any("62%" in w and "text" in w.lower() for w in hit["limitations"])
    assert any("41%" in w and "folio" in w.lower() for w in hit["limitations"])

    reading = lib_combo.read(hit["id"], context=1)
    assert any("62%" in w and "text" in w.lower() for w in reading["warnings"])
    assert any("41%" in w and "folio" in w.lower() for w in reading["warnings"])

    unit_id = lib_combo.contents(hit["work_id"])["nodes"][0]["unit_id"]
    u_read = lib_combo.read_unit(unit_id)
    assert any("62%" in w and "text" in w.lower() for w in u_read["limitations"])
    assert any("41%" in w and "folio" in w.lower() for w in u_read["limitations"])

    blk = next(b for b in u_read["blocks"] if "sixty-two" in b["text"])
    sel = create_selection(lib_combo, unit_id, [{"block_id": blk["id"], "start": 0, "end": len(blk["text"])}])
    assert any("62%" in w and "text" in w.lower() for w in sel["warnings"])
    assert any("41%" in w and "folio" in w.lower() for w in sel["warnings"])
    sel_reloaded = get_selection(lib_combo, sel["id"])
    assert any("62%" in w and "text" in w.lower() for w in sel_reloaded["warnings"])
    assert any("41%" in w and "folio" in w.lower() for w in sel_reloaded["warnings"])

    cit = cite_passage(lib_combo, hit["id"])
    assert any("62%" in w and "text" in w.lower() for w in cit["warnings"])
    assert any("41%" in w and "folio" in w.lower() for w in cit["warnings"])


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS Vision framework only")
def test_real_macos_vision_handles_rotated_and_cropped_scans(tmp_path, monkeypatch):
    """Real macOS Vision helper correctly handles /Rotate 90 and non-zero /CropBox without double-transform."""
    _block_all_network(monkeypatch)
    backend = MacOSVisionOcrBackend(accurate_probe_timeout_s=4.0)
    available, reason = backend.availability()
    if not available:
        pytest.skip(f"macOS Swift/Vision toolchain unavailable: {reason}")

    font = (
        ImageFont.truetype("/System/Library/Fonts/Helvetica.ttc", 42)
        if Path("/System/Library/Fonts/Helvetica.ttc").is_file()
        else _load_synthetic_font(42)
    )

    def _write_single_image_pdf(
        dest: Path, img: Image.Image, *, width: int = 612, height: int = 792, rotate: int = 0, cropbox: list[int] | None = None
    ) -> Path:
        buf = io.BytesIO()
        img.convert("RGB").save(buf, format="JPEG", quality=92)
        jpg = buf.getvalue()
        writer = PdfWriter()
        page = writer.add_blank_page(width=width, height=height)
        if cropbox:
            page[NameObject("/CropBox")] = ArrayObject([NumberObject(c) for c in cropbox])
        if rotate:
            page[NameObject("/Rotate")] = NumberObject(rotate)
        im = DecodedStreamObject()
        im.update(
            {
                NameObject("/Type"): NameObject("/XObject"),
                NameObject("/Subtype"): NameObject("/Image"),
                NameObject("/Width"): NumberObject(img.width),
                NameObject("/Height"): NumberObject(img.height),
                NameObject("/ColorSpace"): NameObject("/DeviceRGB"),
                NameObject("/BitsPerComponent"): NumberObject(8),
                NameObject("/Filter"): NameObject("/DCTDecode"),
            }
        )
        im._data = jpg
        im_ref = writer._add_object(im)
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/XObject"): DictionaryObject({NameObject("/Im0"): im_ref})}
        )
        stream = DecodedStreamObject()
        stream.set_data(f"q {width} 0 0 {height} 0 0 cm /Im0 Do Q\n".encode("ascii"))
        page[NameObject("/Contents")] = writer._add_object(stream)
        dest.parent.mkdir(parents=True, exist_ok=True)
        with dest.open("wb") as out:
            writer.write(out)
        return dest

    # 1. /Rotate 90 scan (image rotated CCW 90 so /Rotate 90 CW makes it upright).
    upright = Image.new("RGB", (1584, 1224), "white")
    ImageDraw.Draw(upright).text((220, 260), "Rotated Harbor Lanterns", fill="black", font=font)
    rot_pdf = _write_single_image_pdf(tmp_path / "rot90.pdf", upright.rotate(90, expand=True), rotate=90)
    rot_res = backend.recognize_pdf_pages(rot_pdf, [1])
    assert rot_res.status == "completed"
    rot_text = " ".join(o.text for o in rot_res.pages[1].observations).lower()
    assert "rotated" in rot_text and "harbor" in rot_text and "lanterns" in rot_text

    # 2. Non-zero /CropBox (100, 100, 512, 692) scan must not clip the left margin.
    crop_img = Image.new("RGB", (1224, 1584), "white")
    ImageDraw.Draw(crop_img).text((280, 320), "Cropped Orchard Text", fill="black", font=font)
    crop_pdf = _write_single_image_pdf(tmp_path / "cropped.pdf", crop_img, cropbox=[100, 100, 512, 692])
    crop_res = backend.recognize_pdf_pages(crop_pdf, [1])
    assert crop_res.status == "completed"
    crop_text = " ".join(o.text for o in crop_res.pages[1].observations).lower()
    assert "cropped orchard text" in crop_text
    assert crop_res.pages[1].observations[0].x >= 0.05


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS Vision framework only")
def test_real_macos_vision_ocr_on_synthetic_scanned_pdf(tmp_path, monkeypatch):
    """Run REAL on-device macOS Vision VNRecognizeTextRequest on a synthetic scanned PDF."""
    _block_all_network(monkeypatch)

    # Confirm the bundled Swift helper imports zero networking frameworks.
    swift_helper = Path(pdf_ocr.__file__).with_name("macos_vision_ocr.swift").read_text(encoding="utf-8")
    for forbidden in ("URLSession", "CFNetwork", "import Network", "NSURLConnection"):
        assert forbidden not in swift_helper

    backend = MacOSVisionOcrBackend(accurate_probe_timeout_s=4.0)
    available, reason = backend.availability()
    if not available:
        pytest.skip(f"macOS Swift/Vision toolchain unavailable: {reason}")

    root = tmp_path / "books"
    scan_pdf = make_synthetic_scanned_pdf(
        root / "Vision Orchard" / "VisionOrchard.pdf",
        pages=[
            {
                "scan_lines": [
                    (140, 140, "Chapter One: Cedar Lanterns", 42),
                    (140, 235, "Quiet lanterns illuminate the stone bridge beside the creek.", 26),
                    (140, 280, "Travelers recorded careful notes about willow baskets.", 26),
                    (590, 1475, "41", 26),
                ]
            },
            {
                "scan_lines": [
                    (140, 180, "Masons inspected the mortar arches along the northern meadow.", 26),
                    (590, 1475, "42", 26),
                ]
            },
        ],
    )
    original_sha = hashlib.sha256(scan_pdf.read_bytes()).hexdigest()

    lib = Library(root, ocr_backend=backend)
    t0 = time.perf_counter()
    job = lib.intake(
        scan_pdf.parent,
        context={"provider": "local", "metadata": {"title": "Vision Orchard"}},
        ai_permission="local-only",
        ai_permission_reason="Synthetic macOS Vision test kept local.",
        local_only=True,
    )
    _drain_intake(lib)
    wall_s = time.perf_counter() - t0

    # Original scan bytes remain strictly unchanged.
    assert hashlib.sha256(scan_pdf.read_bytes()).hexdigest() == original_sha

    status = lib.intake_status(job["id"])
    assert status["status"] == "complete"
    assert status["readiness"]["text"] == "ready"
    cov = status["ocr_coverage"]
    assert cov["pages_recognized"] == 2
    assert cov["pages_needing_ocr"] == 0
    assert cov["ocr_duration_ms"] > 0
    assert cov["engines"] == ["macos_vision"]
    assert cov["local_only"] is True
    assert wall_s < 30.0

    # Real Vision recognized our invented prose and printed folios 41-42.
    hits = lib.search("stone bridge", engine="exact")["direct"]
    assert len(hits) >= 1
    hit = hits[0]
    reading = lib.read(hit["id"], context=2)
    full_text = " ".join(b["text"] for b in reading["blocks"])
    assert "stone bridge" in full_text.lower()
    assert "willow baskets" in full_text.lower()
    assert "mortar arches" in full_text.lower()

    ocr_blocks = [b for b in reading["blocks"] if b.get("text_source") == "ocr"]
    assert len(ocr_blocks) >= 2
    for b in ocr_blocks:
        assert 0.0 <= b["ocr"]["min_confidence"] <= 1.0
        assert 0.0 <= b["ocr"]["confidence"] <= 1.0

    # Printed folios 41-42 come from OCR as unverified page evidence, never PDF page 1-2.
    citation = cite_passage(lib, hit["id"])
    assert citation["ocr"]["has_ocr"] is True
    assert citation["locator"]["type"] == "page"
    assert citation["locator"]["value"] == "41–42"
    assert citation["locator"]["verified"] is False
    assert citation["locator"]["status"] == "pending_verification"
    assert citation["locator"]["pdf_pages"] == [1, 2]
    assert storage_report(lib)["components"]["ocr"]["files"] == 1


def test_ocr_cache_rejects_surrogates_structural_corruption_symlinks_gzip_bombs_and_param_drift(
    tmp_path, monkeypatch
):
    """End-state tests for Defects 1, 2, and 3: surrogates, cache invariants, O_NOFOLLOW, gzip cap, param drift."""
    _block_all_network(monkeypatch)
    cache_dir = tmp_path / "ocr-cache"
    sha = "b" * 64
    base_backend = FakeLocalOcrBackend(
        {
            1: [OcrObservation("Page one text.", 0.94, 0.12, 0.80, 0.60, 0.016)],
            2: [OcrObservation("Page two text.", 0.91, 0.12, 0.80, 0.60, 0.016)],
        },
        duration_ms=120,
    )
    pdf_path = make_synthetic_scanned_pdf(
        tmp_path / "books" / "Cache Book" / "CacheBook.pdf",
        pages=[{"blank_image": True}, {"blank_image": True}],
    )
    valid_res = base_backend.recognize_pdf_pages(pdf_path, [1, 2])
    valid_res.helper_sha256 = "c" * 64
    valid_res.languages = ("en-US",)
    saved = save_ocr_cache(cache_dir, pdf_sha256=sha, result=valid_res)
    assert saved is not None and saved.is_file()

    def _write_raw(payload: dict) -> None:
        # Use ensure_ascii=True so lone surrogates serialize cleanly as \uD800 escapes in JSON.
        with gzip.open(saved, "wt", encoding="utf-8") as out:
            json.dump(payload, out, ensure_ascii=True)

    # Lone UTF-16 surrogates (and unknown keys in limits) invalidate cache.
    for mut in (
        lambda d: d["pages"][0]["observations"][0].__setitem__("text", "\ud800bad"),
        lambda d: d.__setitem__("warnings", ["bad \udfff warning"]),
        lambda d: d.__setitem__("fallback_reason", "err_\ud800"),
        lambda d: d["limits"].__setitem__("extra", "\ud800bad"),
        lambda d: d["limits"].__setitem__("extra", "unexpected_key"),
    ):
        bad = valid_res.to_cache_dict(pdf_sha256=sha)
        mut(bad)
        _write_raw(bad)
        assert (
            load_ocr_cache(
                cache_dir,
                pdf_sha256=sha,
                engine="macos_vision",
                requested_pages=[1, 2],
                max_pages=200,
                low_confidence_threshold=DEFAULT_LOW_CONFIDENCE_THRESHOLD,
            )
            is None
        )

    # End-to-end sync recovers cleanly when a tampered .library/ocr/ cache contains a lone surrogate.
    lib_root = tmp_path / "surrogate-lib"
    surr_pdf = make_synthetic_scanned_pdf(
        lib_root / "Surr Book" / "SurrBook.pdf",
        pages=[{"blank_image": True}],
    )
    surr_sha = hashlib.sha256(surr_pdf.read_bytes()).hexdigest()
    surr_cache_dir = lib_root / ".library" / "ocr"
    surr_cache_dir.mkdir(parents=True, exist_ok=True)
    bad_cached = FakeLocalOcrBackend(
        {1: [OcrObservation("Valid text", 0.92, 0.12, 0.80, 0.50, 0.016)]}
    ).recognize_pdf_pages(surr_pdf, [1]).to_cache_dict(pdf_sha256=surr_sha)
    bad_cached["pages"][0]["observations"][0]["text"] = "\ud800tampered"
    with gzip.open(surr_cache_dir / f"{surr_sha}-v1.json.gz", "wt", encoding="utf-8") as out:
        json.dump(bad_cached, out, ensure_ascii=True)
    healthy = FakeLocalOcrBackend(
        {1: [OcrObservation("Clean re-recognized text.", 0.95, 0.12, 0.80, 0.50, 0.016)]}
    )
    lib = Library(lib_root, ocr_backend=healthy)
    lib.sync(semantic=False)
    assert len(healthy.calls) == 1
    assert len(lib.search("Clean re-recognized", engine="exact")["direct"]) == 1

    # save_ocr_cache returns None on lone surrogate without crashing or leaving temp files.
    surr_res = base_backend.recognize_pdf_pages(pdf_path, [1])
    surr_res.pages[1].observations[0].text = "bad\ud800text"
    surr_dir = tmp_path / "surr-save"
    assert save_ocr_cache(surr_dir, pdf_sha256="d" * 64, result=surr_res) is None
    assert not surr_dir.exists() or list(surr_dir.iterdir()) == []

    # Structural cache invariants and post-artifact-filter reconciliation.
    for mut in (
        # (a) status=completed, recognized_pages=[1,2], pages=[]
        lambda d: d.__setitem__("pages", []),
        # (b) overlapping recognized_pages and empty_ocr_pages
        lambda d: d.__setitem__("empty_ocr_pages", [1]),
        # (c) skipped_limit_pages contradicting expected_pages[max_pages:]
        lambda d: d.__setitem__("skipped_limit_pages", [2]),
        # (d) recognized_pages claims page 1 when page 1 has empty observations
        lambda d: d["pages"][0].__setitem__("observations", []),
        # (e) unsorted recognized_pages
        lambda d: d.__setitem__("recognized_pages", [2, 1]),
        # (f) status=partial when all pages recognized and none empty/skipped
        lambda d: d.__setitem__("status", "partial"),
    ):
        bad = valid_res.to_cache_dict(pdf_sha256=sha)
        mut(bad)
        _write_raw(bad)
        assert (
            load_ocr_cache(
                cache_dir,
                pdf_sha256=sha,
                engine="macos_vision",
                requested_pages=[1, 2],
                max_pages=200,
                low_confidence_threshold=DEFAULT_LOW_CONFIDENCE_THRESHOLD,
            )
            is None
        )

    # Cached page emptied by graphic-artifact filter reconciles recognized/empty/status cleanly.
    artifact_res = FakeLocalOcrBackend(
        {1: [OcrObservation("I", 0.5, 0.17, 0.13, 0.64, 0.75)]}
    ).recognize_pdf_pages(pdf_path, [1])
    art_sha = "e" * 64
    art_saved = save_ocr_cache(cache_dir, pdf_sha256=art_sha, result=artifact_res)
    assert art_saved is not None
    reconciled = load_ocr_cache(
        cache_dir,
        pdf_sha256=art_sha,
        engine="macos_vision",
        requested_pages=[1],
        max_pages=200,
        low_confidence_threshold=DEFAULT_LOW_CONFIDENCE_THRESHOLD,
    )
    assert reconciled is not None
    assert reconciled.pages[1].observations == []
    assert reconciled.recognized_pages == []
    assert reconciled.empty_ocr_pages == [1]
    assert reconciled.status == "no_text_recognized"

    # Symlinked cache file, symlinked cache_dir.parent, and gzip decompression cap.
    assert save_ocr_cache(cache_dir, pdf_sha256=sha, result=valid_res) is not None
    real_target = tmp_path / "elsewhere.json.gz"
    real_target.write_bytes(saved.read_bytes())
    saved.unlink()
    saved.symlink_to(real_target)
    assert (
        load_ocr_cache(
            cache_dir,
            pdf_sha256=sha,
            engine="macos_vision",
            requested_pages=[1, 2],
            max_pages=200,
            low_confidence_threshold=DEFAULT_LOW_CONFIDENCE_THRESHOLD,
        )
        is None
    )
    saved.unlink()
    assert save_ocr_cache(cache_dir, pdf_sha256=sha, result=valid_res) is not None

    real_parent = tmp_path / "real-parent"
    real_parent.mkdir()
    sym_parent = tmp_path / "sym-parent"
    sym_parent.symlink_to(real_parent)
    assert save_ocr_cache(sym_parent / "ocr", pdf_sha256=sha, result=valid_res) is None

    monkeypatch.setattr(pdf_ocr, "MAX_OCR_CACHE_BYTES", 128)
    assert (
        load_ocr_cache(
            cache_dir,
            pdf_sha256=sha,
            engine="macos_vision",
            requested_pages=[1, 2],
            max_pages=200,
            low_confidence_threshold=DEFAULT_LOW_CONFIDENCE_THRESHOLD,
        )
        is None
    )
    monkeypatch.undo()
    _block_all_network(monkeypatch)

    # helper_sha256, render_dpi, max_image_dimension, languages, and explicit recognition_level invalidation.
    assert (
        load_ocr_cache(
            cache_dir,
            pdf_sha256=sha,
            engine="macos_vision",
            requested_pages=[1, 2],
            max_pages=200,
            low_confidence_threshold=DEFAULT_LOW_CONFIDENCE_THRESHOLD,
            expected_helper_sha256="c" * 64,
            expected_render_dpi=200.0,
            expected_max_image_dimension=4096,
            expected_languages=("en-US",),
            expected_recognition_level="accurate",
        )
        is not None
    )
    assert load_ocr_cache(cache_dir, pdf_sha256=sha, engine="macos_vision", requested_pages=[1, 2], max_pages=200, low_confidence_threshold=DEFAULT_LOW_CONFIDENCE_THRESHOLD, expected_helper_sha256="f" * 64) is None
    assert load_ocr_cache(cache_dir, pdf_sha256=sha, engine="macos_vision", requested_pages=[1, 2], max_pages=200, low_confidence_threshold=DEFAULT_LOW_CONFIDENCE_THRESHOLD, expected_render_dpi=300.0) is None
    assert load_ocr_cache(cache_dir, pdf_sha256=sha, engine="macos_vision", requested_pages=[1, 2], max_pages=200, low_confidence_threshold=DEFAULT_LOW_CONFIDENCE_THRESHOLD, expected_max_image_dimension=2048) is None
    assert load_ocr_cache(cache_dir, pdf_sha256=sha, engine="macos_vision", requested_pages=[1, 2], max_pages=200, low_confidence_threshold=DEFAULT_LOW_CONFIDENCE_THRESHOLD, expected_languages=("fr-FR",)) is None

    # Explicit "accurate" caller must NOT replay a cached ".fast" fallback entry, while "auto" MAY reuse it.
    fast_res = base_backend.recognize_pdf_pages(pdf_path, [1, 2])
    fast_res.recognition_level_used = "fast"
    fast_res.helper_sha256 = "c" * 64
    assert save_ocr_cache(cache_dir, pdf_sha256=sha, result=fast_res) is not None
    assert load_ocr_cache(cache_dir, pdf_sha256=sha, engine="macos_vision", requested_pages=[1, 2], max_pages=200, low_confidence_threshold=DEFAULT_LOW_CONFIDENCE_THRESHOLD, expected_recognition_level="accurate") is None
    assert load_ocr_cache(cache_dir, pdf_sha256=sha, engine="macos_vision", requested_pages=[1, 2], max_pages=200, low_confidence_threshold=DEFAULT_LOW_CONFIDENCE_THRESHOLD, expected_recognition_level="auto") is not None

    # Empty requested_pages=[] reconciliation preserves status="completed", populates helper_sha256/languages
    # on MacOSVisionOcrBackend, and run_pdf_ocr(..., []) never clobbers an existing non-empty PDF cache.
    vision_backend = MacOSVisionOcrBackend(languages=("en-US",))
    monkeypatch.setattr(pdf_ocr, "_resolve_macos_swift", lambda: (True, "/usr/bin/swift", None))
    empty_res = vision_backend.recognize_pdf_pages(pdf_path, [])
    assert empty_res.status == "completed"
    assert empty_res.helper_sha256 == pdf_ocr._macos_helper_sha256()
    assert empty_res.languages == ("en-US",)
    roundtrip_empty = OcrDocumentResult.from_cache_dict(
        empty_res.to_cache_dict(pdf_sha256=sha),
        expected_sha256=sha,
        expected_engine="macos_vision",
        expected_pages=[],
        expected_max_pages=200,
        expected_threshold=DEFAULT_LOW_CONFIDENCE_THRESHOLD,
        expected_helper_sha256=pdf_ocr._macos_helper_sha256(),
        expected_languages=("en-US",),
    )
    assert roundtrip_empty is not None
    assert roundtrip_empty.status == "completed"
    assert roundtrip_empty.requested_pages == []

    # Existing cached pages [1, 2] remain intact after run_pdf_ocr(..., []) for the same pdf_sha256.
    assert save_ocr_cache(cache_dir, pdf_sha256=sha, result=valid_res) is not None
    empty_run = run_pdf_ocr(
        pdf_path,
        [],
        backend=vision_backend,
        cache_dir=cache_dir,
        pdf_sha256=sha,
    )
    assert empty_run.status == "completed"
    still_cached = load_ocr_cache(
        cache_dir,
        pdf_sha256=sha,
        engine="macos_vision",
        requested_pages=[1, 2],
        max_pages=200,
        low_confidence_threshold=DEFAULT_LOW_CONFIDENCE_THRESHOLD,
        expected_helper_sha256="c" * 64,
        expected_languages=("en-US",),
    )
    assert still_cached is not None
    assert still_cached.recognized_pages == [1, 2]


def test_subprocess_swift_pass_timeout_process_group_kill_malformed_jsonl_and_stdout_caps(
    tmp_path, monkeypatch
):
    """Cross-platform subprocess tests for _run_swift_pass, process-group cleanup, caps, budget, probe cache, and Linux default."""
    _block_all_network(monkeypatch)
    dummy_pdf = make_synthetic_scanned_pdf(tmp_path / "dummy.pdf", pages=[{"blank_image": True}])
    backend = MacOSVisionOcrBackend(recognition_level="auto")

    # 1. Malformed JSONL lines skipped cleanly while valid page events succeed.
    malformed_script = tmp_path / "malformed_helper.py"
    malformed_script.write_text(
        "import json, sys\n"
        "print('not-json-at-all', flush=True)\n"
        "print('[]', flush=True)\n"
        "print(json.dumps({'type': 'page', 'pdf_page': 1, 'width_pt': 612, 'height_pt': 792, "
        "'duration_ms': 12, 'recognition_level': 'accurate', 'revision': 3, "
        "'observations': [{'text': 'Valid line after noise', 'confidence': 0.91, 'x': 0.1, 'y': 0.8, 'width': 0.5, 'height': 0.02}]}), flush=True)\n"
        "print(json.dumps({'type': 'done', 'pages_processed': 1, 'total_duration_ms': 12, 'recognition_level': 'accurate', 'revision': 3}), flush=True)\n",
        encoding="utf-8",
    )
    pages, failed, timed_out, first_to, rc, _stderr = backend._run_swift_pass(
        sys.executable,
        malformed_script,
        dummy_pdf,
        [1],
        level="accurate",
        first_page_timeout_s=5.0,
        page_timeout_s=5.0,
        total_timeout_s=10.0,
    )
    assert rc == 0 and not failed and not timed_out and not first_to
    assert pages[1].observations[0].text == "Valid line after noise"

    # 2. Timeout terminates the entire POSIX process group (including grandchild holding stdout open).
    pid_file = tmp_path / "grandchild.pid"
    pgroup_script = tmp_path / "pgroup_helper.py"
    pgroup_script.write_text(
        "import subprocess, sys, time\n"
        f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        f"open({str(pid_file)!r}, 'w').write(str(p.pid))\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    pages, failed, timed_out, first_to, _rc, _stderr = backend._run_swift_pass(
        sys.executable,
        pgroup_script,
        dummy_pdf,
        [1],
        level="accurate",
        first_page_timeout_s=0.6,
        page_timeout_s=0.6,
        total_timeout_s=5.0,
    )
    assert first_to is True and timed_out == [1] and not pages
    if os.name == "posix" and pid_file.is_file():
        gc_pid = int(pid_file.read_text().strip())
        # Wait briefly for kernel process teardown after SIGKILL.
        deadline = time.monotonic() + 2.0
        alive = True
        while time.monotonic() < deadline:
            try:
                os.kill(gc_pid, 0)
                time.sleep(0.05)
            except ProcessLookupError:
                alive = False
                break
        assert alive is False, f"Grandchild pid {gc_pid} survived process-group kill"

    # 3. Runaway stdout exceeding line cap terminates helper and fails remaining pages cleanly.
    overflow_script = tmp_path / "overflow_helper.py"
    overflow_script.write_text(
        "import sys\n"
        "sys.stdout.write('A' * 4096)\n"
        "sys.stdout.flush()\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(pdf_ocr, "MAX_STDOUT_LINE_BYTES", 1024)
    pages, failed, timed_out, _ft, rc, stderr = backend._run_swift_pass(
        sys.executable,
        overflow_script,
        dummy_pdf,
        [1],
        level="accurate",
        first_page_timeout_s=5.0,
        page_timeout_s=5.0,
        total_timeout_s=5.0,
    )
    assert not pages and failed == [1] and rc == -1
    assert "safety byte limit" in stderr.lower()

    # 4. total_timeout_s budget exhaustion prevents .fast fallback overrun.
    monkeypatch.setattr(pdf_ocr, "_resolve_macos_swift", lambda: (True, "/usr/bin/swift", None))
    calls: list[tuple[str, float]] = []
    perf_now = [100.0]
    monkeypatch.setattr(pdf_ocr.time, "perf_counter", lambda: perf_now[0])

    def fake_near_deadline(self, *args, level, total_timeout_s, **kwargs):
        calls.append((level, total_timeout_s))
        perf_now[0] += 0.9  # Leaves only 0.1s (< 0.5s) of 1.0s budget!
        return {}, [], [1], True, None, ""

    monkeypatch.setattr(MacOSVisionOcrBackend, "_run_swift_pass", fake_near_deadline)
    res_budget = MacOSVisionOcrBackend(recognition_level="auto").recognize_pdf_pages(
        dummy_pdf, [1], total_timeout_s=1.0
    )
    assert calls == [("accurate", 1.0)]  # Must NOT launch a +2s overrun .fast pass!
    assert res_budget.timed_out_pages == [1]
    assert res_budget.status == "failed"

    # 5. Transient OSError in _resolve_macos_swift is NOT permanently cached.
    monkeypatch.undo()
    _block_all_network(monkeypatch)
    reset_vision_probe_cache()
    monkeypatch.setattr(pdf_ocr.sys, "platform", "darwin")
    attempts = [0]

    def fake_subproc_run(cmd, **kwargs):
        attempts[0] += 1
        if attempts[0] == 1:
            raise OSError("Transient EAGAIN")
        if cmd[0] == "/usr/bin/xcode-select":
            return subprocess.CompletedProcess(cmd, 0, stdout=str(tmp_path) + "\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout=sys.executable + "\n", stderr="")

    monkeypatch.setattr(pdf_ocr.subprocess, "run", fake_subproc_run)
    ok1, _, _ = pdf_ocr._resolve_macos_swift()
    assert ok1 is False
    ok2, swift_path2, _ = pdf_ocr._resolve_macos_swift()
    assert ok2 is True and swift_path2 == sys.executable

    # 6. Linux platform default backend returns UnavailableOcrBackend cleanly.
    reset_vision_probe_cache()
    monkeypatch.setattr(pdf_ocr.sys, "platform", "linux")
    linux_backend = pdf_ocr.get_default_ocr_backend()
    assert isinstance(linux_backend, UnavailableOcrBackend)
    assert linux_backend.availability()[0] is False


def test_low_confidence_rounding_boundary_and_malformed_span_fail_closed(tmp_path, monkeypatch):
    """0.7496 at 0.75 threshold stays low-confidence everywhere; malformed spans fail closed; deep copy."""
    _block_all_network(monkeypatch)
    pdf_path = make_synthetic_scanned_pdf(tmp_path / "boundary.pdf", pages=[{"blank_image": True}])
    boundary_backend = FakeLocalOcrBackend(
        {
            1: [
                OcrObservation("Boundary confidence body text line.", 0.7496, 0.12, 0.80, 0.65, 0.016),
                OcrObservation("91", 0.7496, 0.48, 0.04, 0.04, 0.016),
            ]
        },
        duration_ms=80,
    )
    ext = extract_file(pdf_path, ocr_backend=boundary_backend)
    block = next(b for b in ext["blocks"] if b["kind"] != "pagebreak")
    assert block["ocr"]["low_confidence"] is True
    assert block["ocr"]["min_confidence"] < 0.75
    assert block["ocr"]["confidence"] >= block["ocr"]["min_confidence"]
    assert block["ocr"]["low_confidence_spans"][0]["confidence"] < 0.75
    ev = block["locator"]["printed_page_evidence"]
    assert ev["ocr_low_confidence"] is True
    assert ev["ocr_confidence"] < 0.75

    # Slicing the boundary block preserves low_confidence=True and deep-copies nested lists.
    sliced = slice_block_ocr(block["ocr"], 0, len(block["text"]))
    assert sliced is not None and sliced["low_confidence"] is True
    sliced["low_confidence_spans"][0]["start"] = 999
    assert block["ocr"]["low_confidence_spans"][0]["start"] == 0

    # Malformed spans (sp_end <= sp_start or sp_start < 0) fail closed on a parent_low=True block.
    for bad_span in (
        {"start": 10, "end": 10, "confidence": 0.40},
        {"start": 15, "end": 5, "confidence": 0.40},
        {"start": -3, "end": 5, "confidence": 0.40},
    ):
        parent = {
            "engine": "macos_vision",
            "recognition_level": "accurate",
            "confidence": 0.40,
            "min_confidence": 0.40,
            "low_confidence": True,
            "low_confidence_threshold": 0.75,
            "segment_count": 1,
            "low_confidence_segment_count": 1,
            "low_confidence_spans": [bad_span],
            "low_confidence_spans_truncated": False,
        }
        res = slice_block_ocr(parent, 0, 20)
        assert res is not None
        assert res["low_confidence"] is True
        assert res["min_confidence"] == 0.40


def test_cite_unit_over_2000_blocks_preserves_ocr_low_confidence_flags(tmp_path, monkeypatch):
    """>2,000 blocks with resolved PDF page evidence still flag low-confidence OCR past index 2,000."""
    _block_all_network(monkeypatch)
    from book_library import unit_citations

    # Synthesize a 2,005-block scanned PDF where only block 2,004 (past index 2,000) is low-confidence OCR.
    root = tmp_path / "books"
    scan_pdf = make_synthetic_scanned_pdf(
        root / "Long Unit" / "LongUnit.pdf",
        pages=[{"blank_image": True}],
        page_labels=[(0, {"/S": "/D", "/St": 1})],
    )
    backend = FakeLocalOcrBackend(
        {
            1: [
                OcrObservation("Chapter One: Vast Archive", 0.96, 0.12, 0.90, 0.50, 0.030),
                OcrObservation("Clear high-confidence opening text.", 0.96, 0.12, 0.80, 0.65, 0.016),
            ]
        },
        duration_ms=90,
    )
    lib = Library(root, ocr_backend=backend)
    job = lib.intake(
        scan_pdf.parent,
        context={"provider": "local", "metadata": {"title": "Long Unit"}},
        ai_permission="local-only",
        local_only=True,
    )
    _drain_intake(lib)
    assert lib.intake_status(job["id"])["status"] == "complete"
    hit = lib.search("opening text", engine="exact")["direct"][0]
    unit_id = lib.contents(hit["work_id"])["nodes"][0]["unit_id"]

    orig_load_unit = unit_citations._load_unit

    def load_2005_blocks(library, uid):
        unit, work, blocks, sections = orig_load_unit(library, uid)
        template = blocks[-1]
        many = []
        for idx in range(2005):
            b = json.loads(json.dumps(template))
            b["id"] = f"{template['id']}_dup_{idx}"
            b["global_ordinal"] = idx
            b["text"] = f"High confidence OCR block {idx}."
            b["ocr"] = {
                "engine": "macos_vision",
                "recognition_level": "accurate",
                "confidence": 0.95,
                "min_confidence": 0.95,
                "low_confidence": False,
                "low_confidence_threshold": 0.75,
                "segment_count": 1,
                "low_confidence_segment_count": 0,
                "low_confidence_spans": [],
                "low_confidence_spans_truncated": False,
            }
            if idx == 2003:
                b["text"] = "Weathered OCR passage past block two thousand."
                b["ocr"].update(
                    confidence=0.43,
                    min_confidence=0.43,
                    low_confidence=True,
                    low_confidence_segment_count=1,
                    low_confidence_spans=[{"start": 0, "end": len(b["text"]), "confidence": 0.43}],
                )
            many.append(b)
        return unit, work, many, sections

    monkeypatch.setattr(unit_citations, "_load_unit", load_2005_blocks)
    cit = cite_unit(lib, unit_id)
    assert cit["ocr"]["has_ocr"] is True
    assert cit["ocr"]["ocr_block_count"] == 2005
    assert cit["ocr"]["low_confidence"] is True
    assert cit["ocr"]["low_confidence_block_count"] == 1
    assert cit["ocr"]["min_confidence"] == pytest.approx(0.43, abs=0.01)
    assert "locator.coverage" not in cit["review_fields"]
    assert "ocr.low_confidence" in cit["review_fields"]
    assert cit["needs_review"] is True
    assert cit["ready"] is False
    assert any("43%" in w for w in cit["warnings"])


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS Vision framework only")
def test_real_swift_helper_rejects_symlinks_and_fifos(tmp_path):
    """Bundled Swift helper uses lstat (.typeRegular), rejecting symlinks and FIFOs immediately."""
    ok, swift_bin, reason = pdf_ocr._resolve_macos_swift()
    if not ok or not swift_bin:
        pytest.skip(f"macOS Swift toolchain unavailable: {reason}")
    helper = Path(pdf_ocr.__file__).with_name("macos_vision_ocr.swift")
    real_pdf = make_synthetic_scanned_pdf(tmp_path / "real.pdf", pages=[{"blank_image": True}])
    link_pdf = tmp_path / "link.pdf"
    link_pdf.symlink_to(real_pdf)
    fifo_pdf = tmp_path / "pipe.pdf"
    os.mkfifo(fifo_pdf)

    for bad_path in (link_pdf, fifo_pdf):
        proc = subprocess.run(
            [swift_bin, str(helper), "--pdf", str(bad_path), "--pages", "1", "--recognition-level", "fast"],
            capture_output=True,
            text=True,
            timeout=15.0,
            check=False,
        )
        assert proc.returncode == 2
        assert "regular file" in proc.stderr.lower()


def test_fsync_dir_propagates_real_errors_and_ignores_unsupported_errnos(tmp_path, monkeypatch):
    """_fsync_dir propagates ELOOP/ENOTDIR/EIO/ENOSPC while ignoring unsupported-fsync errnos."""
    target_dir = tmp_path / "ocr-dir"
    target_dir.mkdir()
    real_file = tmp_path / "not-a-dir.txt"
    real_file.write_text("data", encoding="utf-8")
    sym_dir = tmp_path / "sym-dir"
    sym_dir.symlink_to(target_dir)

    with pytest.raises(OSError) as sym_exc:
        pdf_ocr._fsync_dir(sym_dir)
    # Linux returns ELOOP and macOS returns ENOTDIR for O_DIRECTORY | O_NOFOLLOW on a symlink.
    assert sym_exc.value.errno in (errno.ELOOP, errno.ENOTDIR)

    with pytest.raises(OSError) as notdir_exc:
        pdf_ocr._fsync_dir(real_file)
    assert notdir_exc.value.errno == errno.ENOTDIR

    real_open = os.open

    def _raise_eloop(*_args, **_kwargs):
        raise OSError(errno.ELOOP, os.strerror(errno.ELOOP))

    monkeypatch.setattr(os, "open", _raise_eloop)
    with pytest.raises(OSError) as eloop_exc:
        pdf_ocr._fsync_dir(target_dir)
    assert eloop_exc.value.errno == errno.ELOOP
    monkeypatch.setattr(os, "open", real_open)

    for fatal_errno in (errno.EIO, errno.ENOSPC):
        def _raise_fsync(_fd, code=fatal_errno):
            raise OSError(code, os.strerror(code))

        monkeypatch.setattr(os, "fsync", _raise_fsync)
        with pytest.raises(OSError) as fsync_exc:
            pdf_ocr._fsync_dir(target_dir)
        assert fsync_exc.value.errno == fatal_errno

    for ignorable_name in ("EINVAL", "EBADF", "EROFS", "EOPNOTSUPP", "ENOTSUP"):
        code = getattr(errno, ignorable_name, None)
        if code is None:
            continue

        def _raise_ignorable(_fd, err=code):
            raise OSError(err, os.strerror(err))

        monkeypatch.setattr(os, "fsync", _raise_ignorable)
        pdf_ocr._fsync_dir(target_dir)


def test_ocr_cache_and_pdf_opens_reject_fifos_enforce_0600_and_validate_languages(tmp_path, monkeypatch):
    """Private OCR cache files use 0o600; FIFOs/symlinks are rejected non-blockingly; languages validated."""
    _block_all_network(monkeypatch)
    pdf_path = make_synthetic_scanned_pdf(tmp_path / "sample.pdf", pages=[{"blank_image": True}])
    sha = hashlib.sha256(pdf_path.read_bytes()).hexdigest()
    backend = FakeLocalOcrBackend(
        {1: [OcrObservation("Private scanned OCR content.", 0.94, 0.12, 0.80, 0.55, 0.016)]}
    )
    res = backend.recognize_pdf_pages(pdf_path, [1])
    cache_dir = tmp_path / "ocr-cache"
    saved = save_ocr_cache(cache_dir, pdf_sha256=sha, result=res)
    assert saved is not None
    if os.name == "posix":
        assert stat.S_IMODE(saved.stat().st_mode) == 0o600

    # Replacing the cache target with a FIFO must not block load_ocr_cache or save_ocr_cache.
    saved.unlink()
    os.mkfifo(saved)
    assert (
        load_ocr_cache(
            cache_dir,
            pdf_sha256=sha,
            engine="macos_vision",
            requested_pages=[1],
            max_pages=200,
            low_confidence_threshold=DEFAULT_LOW_CONFIDENCE_THRESHOLD,
        )
        is None
    )
    assert save_ocr_cache(cache_dir, pdf_sha256=sha, result=res) is None
    saved.unlink()

    # Passing a FIFO directly as a PDF fails immediately with ValueError instead of blocking.
    fifo_pdf = tmp_path / "pipe-source.pdf"
    os.mkfifo(fifo_pdf)
    with pytest.raises(ValueError, match="regular PDF file"):
        run_pdf_ocr(fifo_pdf, [1], backend=backend, cache_dir=cache_dir)

    # MacOSVisionOcrBackend.recognize_pdf_pages rejects FIFOs too (even when toolchain resolves).
    vision = MacOSVisionOcrBackend()
    monkeypatch.setattr(pdf_ocr, "_resolve_macos_swift", lambda: (True, "/usr/bin/swift", None))
    with pytest.raises(ValueError, match="regular PDF file"):
        vision.recognize_pdf_pages(fifo_pdf, [1])

    # Languages validation rejects control characters and unpaired UTF-16 surrogates.
    with pytest.raises(ValueError, match="control characters"):
        MacOSVisionOcrBackend(languages=("en-US\n",))
    with pytest.raises(ValueError, match="control characters"):
        MacOSVisionOcrBackend(languages=("en\x00US",))
    with pytest.raises(ValueError, match="UTF-8"):
        MacOSVisionOcrBackend(languages=("\ud800",))

    # slice_block_ocr preserves threshold-aware rounding (0.7496 stays 0.749 < 0.75).
    sliced = slice_block_ocr(
        {
            "engine": "macos_vision",
            "recognition_level": "accurate",
            "confidence": 0.7496,
            "min_confidence": 0.749,
            "low_confidence": True,
            "low_confidence_threshold": 0.75,
            "segment_count": 1,
            "low_confidence_segment_count": 1,
            "low_confidence_spans": [{"start": 0, "end": 12, "confidence": 0.7496}],
            "low_confidence_spans_truncated": False,
        },
        0,
        12,
    )
    assert sliced is not None
    assert sliced["low_confidence"] is True
    assert sliced["min_confidence"] == 0.749


def test_disk_guard_parity_across_ocr_completed_unavailable_retryable_and_capped_pdfs(tmp_path, monkeypatch):
    """disk_guard._scan_sources and exact_build_needed match sync() across every PDF OCR state."""
    _block_all_network(monkeypatch)
    root = tmp_path / "books"
    scan_pdf = make_synthetic_scanned_pdf(
        root / "Guard Scan" / "GuardScan.pdf",
        pages=[{"blank_image": True}, {"blank_image": True}],
        page_labels=[(0, {"/S": "/D", "/St": 1})],
    )
    pdf_size = scan_pdf.stat().st_size

    # 1. Linux/unavailable platform: synced needs_ocr PDF stays up-to-date while OCR remains unavailable.
    lib_unavail = Library(root, ocr_backend=UnavailableOcrBackend("Unavailable on Linux."))
    lib_unavail.sync(semantic=False)
    assert disk_guard.exact_build_needed(lib_unavail) is False
    _, pending, stale_fids, _, pending_unready = disk_guard._scan_sources(lib_unavail, lib_unavail._catalog())
    assert pending == 0
    assert stale_fids == set()
    assert pending_unready == 0

    # 2. Same library reopened with available OCR: disk_guard recognizes the retryable needs_ocr PDF.
    ok_backend = FakeLocalOcrBackend(
        {
            1: [OcrObservation("First recognized scan page text.", 0.94, 0.12, 0.80, 0.65, 0.016)],
            2: [OcrObservation("Second recognized scan page text.", 0.92, 0.12, 0.80, 0.65, 0.016)],
        }
    )
    lib_avail = Library(root, ocr_backend=ok_backend)
    assert disk_guard.exact_build_needed(lib_avail) is True
    _, pending_avail, stale_avail, _, pending_unready_avail = disk_guard._scan_sources(lib_avail, lib_avail._catalog())
    assert pending_avail == pdf_size
    assert len(stale_avail) == 1
    assert pending_unready_avail == 1

    # 3. Once OCR completes, disk_guard reports up-to-date with zero pending bytes.
    lib_avail.sync(semantic=False)
    assert disk_guard.exact_build_needed(lib_avail) is False
    _, pending_done, stale_done, _, pending_unready_done = disk_guard._scan_sources(lib_avail, lib_avail._catalog())
    assert pending_done == 0
    assert stale_done == set()
    assert pending_unready_done == 0

    # 4. Timed-out partial OCR scan remains retryable in disk_guard until recovered.
    root_timeout = tmp_path / "timeout-books"
    timeout_pdf = make_synthetic_scanned_pdf(
        root_timeout / "Partial Timeout" / "PartialTimeout.pdf",
        pages=[{"blank_image": True}, {"blank_image": True}],
    )
    timeout_backend = FakeLocalOcrBackend(
        {1: [OcrObservation("Page one recognized before timeout.", 0.93, 0.12, 0.80, 0.65, 0.016)]},
        timed_out_pages=[2],
    )
    lib_timeout = Library(root_timeout, ocr_backend=timeout_backend)
    lib_timeout.sync(semantic=False)
    assert disk_guard.exact_build_needed(lib_timeout) is True
    _, pending_to, stale_to, _, pending_unready_to = disk_guard._scan_sources(lib_timeout, lib_timeout._catalog())
    assert pending_to == timeout_pdf.stat().st_size
    assert len(stale_to) == 1
    assert pending_unready_to == 0

    # 5. Completed no_text_recognized (no timeouts/failures) is NOT retryable in sync() or disk_guard.
    root_empty = tmp_path / "empty-books"
    make_synthetic_scanned_pdf(root_empty / "Blank Plate" / "BlankPlate.pdf", pages=[{"blank_image": True}])
    empty_backend = FakeLocalOcrBackend({})
    lib_empty = Library(root_empty, ocr_backend=empty_backend)
    lib_empty.sync(semantic=False)
    assert disk_guard.exact_build_needed(lib_empty) is False
    _, pending_empty, stale_empty, _, pending_unready_empty = disk_guard._scan_sources(lib_empty, lib_empty._catalog())
    assert pending_empty == 0
    assert stale_empty == set()
    assert pending_unready_empty == 0

    # 6. Capped max_pages partial scan (no timeouts/failures) is NOT retryable in sync() or disk_guard.
    root_cap = tmp_path / "capped-books"
    make_synthetic_scanned_pdf(
        root_cap / "Capped Scan" / "CappedScan.pdf",
        pages=[{"blank_image": True}, {"blank_image": True}],
    )
    cap_backend = FakeLocalOcrBackend(
        {
            1: [OcrObservation("First page within cap.", 0.94, 0.12, 0.80, 0.65, 0.016)],
            2: [OcrObservation("Second page past cap.", 0.94, 0.12, 0.80, 0.65, 0.016)],
        }
    )
    from book_library import pdf_extract as pdf_extract_mod

    monkeypatch.setattr(pdf_extract_mod, "DEFAULT_MAX_OCR_PAGES", 1)
    # extract_pdf reads its default arg at definition time, so patch run_pdf_ocr default max_pages via wrapper.
    real_run_pdf_ocr = pdf_extract_mod.run_pdf_ocr
    monkeypatch.setattr(
        pdf_extract_mod,
        "run_pdf_ocr",
        lambda *args, **kwargs: real_run_pdf_ocr(*args, **{**kwargs, "max_pages": 1}),
    )
    lib_cap = Library(root_cap, ocr_backend=cap_backend)
    lib_cap.sync(semantic=False)
    cap_file = next(iter(lib_cap._catalog()["files"].values()))
    assert cap_file["state"] == "ready"
    assert cap_file["pdf_text_layer"]["ocr"]["status"] == "partial"
    assert cap_file["pdf_text_layer"]["ocr"]["skipped_limit_pages"] == [2]
    assert disk_guard.exact_build_needed(lib_cap) is False
    _, pending_cap, stale_cap, _, pending_unready_cap = disk_guard._scan_sources(lib_cap, lib_cap._catalog())
    assert pending_cap == 0
    assert stale_cap == set()
    assert pending_unready_cap == 0


def test_sub_threshold_074996_confidence_preserved_through_extraction_and_cache(tmp_path, monkeypatch):
    """Exact confidence 0.74996 (< 0.75) never promotes to 0.75 in text, folios, or OCR cache reload."""
    _block_all_network(monkeypatch)
    pdf_path = make_synthetic_scanned_pdf(tmp_path / "float32_boundary.pdf", pages=[{"blank_image": True}])
    cache_dir = tmp_path / "ocr-cache"
    backend = FakeLocalOcrBackend(
        {
            1: [
                OcrObservation("Near-threshold archival paragraph.", 0.74996, 0.12, 0.80, 0.65, 0.016),
                OcrObservation("42", 0.74996, 0.48, 0.04, 0.04, 0.016),
            ]
        },
        duration_ms=60,
    )

    # First run populates .library/ocr/ cache; second run reloads from cache.
    for run_idx in range(2):
        ext = extract_pdf(pdf_path, ocr_backend=backend, ocr_cache_dir=cache_dir)
        assert ext["metadata"]["pdf"]["ocr"]["cached"] is (run_idx == 1)
        assert ext["metadata"]["pdf"]["ocr"]["low_confidence_block_count"] == 1
        assert ext["metadata"]["pdf"]["ocr"]["low_confidence_folio_page_count"] == 1
        assert ext["metadata"]["pdf"]["ocr"]["min_confidence"] == 0.749
        block = next(b for b in ext["blocks"] if b["kind"] != "pagebreak")
        assert block["ocr"]["low_confidence"] is True
        assert block["ocr"]["min_confidence"] == 0.749
        ev = block["locator"]["printed_page_evidence"]
        assert ev["label"] == "42"
        assert ev["ocr_low_confidence"] is True
        assert ev["ocr_confidence"] == 0.749
    assert len(backend.calls) == 1

    # Verify raw cached observation confidence is unrounded (< 0.75) on disk and via summarize_blocks_ocr.
    sha = hashlib.sha256(pdf_path.read_bytes()).hexdigest()
    reloaded = load_ocr_cache(
        cache_dir,
        pdf_sha256=sha,
        engine="macos_vision",
        requested_pages=[1],
        max_pages=200,
        low_confidence_threshold=DEFAULT_LOW_CONFIDENCE_THRESHOLD,
    )
    assert reloaded is not None
    assert [obs.confidence for obs in reloaded.pages[1].observations] == [0.74996, 0.74996]
    summary = summarize_blocks_ocr(
        [
            {
                "id": "b-raw",
                "kind": "paragraph",
                "text": "Raw unrounded",
                "text_source": "ocr",
                "ocr": {"low_confidence": True, "min_confidence": 0.74996, "low_confidence_threshold": 0.75},
                "locator": {"pdf_page": 1, "printed_page_evidence": {"ocr_low_confidence": True, "ocr_confidence": 0.74996}},
            }
        ]
    )
    assert summary is not None
    assert summary["min_confidence"] == 0.749
    assert summary["min_text_confidence"] == 0.749
    assert summary["min_folio_confidence"] == 0.749


def test_save_ocr_cache_blocks_symlinked_grandparent_fsyncs_chain_and_closes_fd_on_fdopen_error(
    tmp_path, monkeypatch
):
    """save_ocr_cache rejects symlinked grandparents, fsyncs every created dir, and never leaks fd."""
    _block_all_network(monkeypatch)
    pdf_path = make_synthetic_scanned_pdf(tmp_path / "gp.pdf", pages=[{"blank_image": True}])
    sha = hashlib.sha256(pdf_path.read_bytes()).hexdigest()
    res = FakeLocalOcrBackend(
        {1: [OcrObservation("Cache target safety text.", 0.94, 0.12, 0.80, 0.55, 0.016)]}
    ).recognize_pdf_pages(pdf_path, [1])

    outside = tmp_path / "outside"
    outside.mkdir()
    sym_gp = tmp_path / "sym-gp"
    sym_gp.symlink_to(outside)
    assert save_ocr_cache(sym_gp / "new_parent" / "ocr", pdf_sha256=sha, result=res) is None
    assert not (outside / "new_parent").exists()

    # Step-by-step creation fsyncs every newly created parent directory plus final cache_dir.
    fsynced_dirs: list[Path] = []
    real_fsync_dir = pdf_ocr._fsync_dir

    def spy_fsync_dir(path: Path) -> None:
        fsynced_dirs.append(path)
        real_fsync_dir(path)

    monkeypatch.setattr(pdf_ocr, "_fsync_dir", spy_fsync_dir)
    nested_cache = tmp_path / "fresh_root" / ".library" / "ocr"
    saved = save_ocr_cache(nested_cache, pdf_sha256=sha, result=res)
    assert saved is not None and saved.is_file()
    assert fsynced_dirs == [
        tmp_path,
        tmp_path / "fresh_root",
        tmp_path / "fresh_root" / ".library",
        nested_cache,
    ]
    monkeypatch.setattr(pdf_ocr, "_fsync_dir", real_fsync_dir)

    # If os.fdopen fails in save_ocr_cache, the mkstemp fd is closed and the temp file is unlinked.
    closed_fds: list[int] = []
    opened_fds: list[int] = []
    real_mkstemp = pdf_ocr.tempfile.mkstemp
    real_close = os.close

    def spy_mkstemp(*args, **kwargs):
        fd, name = real_mkstemp(*args, **kwargs)
        opened_fds.append(fd)
        return fd, name

    def spy_close(fd: int) -> None:
        closed_fds.append(fd)
        real_close(fd)

    def fail_fdopen(_fd, *_args, **_kwargs):
        raise OSError(errno.EMFILE, "Simulated fdopen failure")

    monkeypatch.setattr(pdf_ocr.tempfile, "mkstemp", spy_mkstemp)
    monkeypatch.setattr(os, "close", spy_close)
    monkeypatch.setattr(os, "fdopen", fail_fdopen)
    fail_dir = tmp_path / "fdopen-fail"
    with pytest.raises(OSError, match="Simulated fdopen failure"):
        save_ocr_cache(fail_dir, pdf_sha256=sha, result=res)
    assert len(opened_fds) == 1
    assert opened_fds[0] in closed_fds
    assert list(fail_dir.iterdir()) == []


def test_ocr_param_validation_comma_languages_and_nan_json_rejection(tmp_path, monkeypatch):
    """Numeric params reject bool/non-finite/out-of-range, languages reject commas, JSON rejects NaN."""
    _block_all_network(monkeypatch)
    pdf_path = make_synthetic_scanned_pdf(tmp_path / "params.pdf", pages=[{"blank_image": True}])
    sha = hashlib.sha256(pdf_path.read_bytes()).hexdigest()
    backend = FakeLocalOcrBackend(
        {1: [OcrObservation("Valid synthetic OCR line.", 0.93, 0.12, 0.80, 0.55, 0.016)]}
    )

    # MacOSVisionOcrBackend constructor validation.
    for bad_kwargs in (
        {"dpi": float("nan")},
        {"dpi": float("inf")},
        {"dpi": True},
        {"dpi": 50.0},
        {"dpi": 400.0},
        {"max_image_dimension": True},
        {"max_image_dimension": 256},
        {"max_image_dimension": 16384},
        {"max_image_dimension": 1024.5},
        {"accurate_probe_timeout_s": float("nan")},
        {"accurate_probe_timeout_s": float("inf")},
        {"accurate_probe_timeout_s": False},
        {"accurate_probe_timeout_s": 0.1},
        {"languages": ("en-US,fr-FR",)},
        {"languages": "en-US"},
    ):
        with pytest.raises(ValueError):
            MacOSVisionOcrBackend(**bad_kwargs)  # type: ignore[arg-type]

    # run_pdf_ocr, extract_pdf, UnavailableOcrBackend, and MacOSVisionOcrBackend param validation.
    unavail = UnavailableOcrBackend()
    vision = MacOSVisionOcrBackend()
    for bad_run in (
        {"max_pages": 0},
        {"max_pages": -5},
        {"max_pages": True},
        {"max_pages": 2.5},
        {"page_timeout_s": float("nan")},
        {"page_timeout_s": 0.0},
        {"page_timeout_s": True},
        {"total_timeout_s": float("inf")},
        {"total_timeout_s": -1.0},
        {"low_confidence_threshold": float("nan")},
        {"low_confidence_threshold": 1.5},
        {"low_confidence_threshold": -0.1},
        {"low_confidence_threshold": False},
    ):
        with pytest.raises(ValueError):
            run_pdf_ocr(pdf_path, [1], backend=backend, **bad_run)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            unavail.recognize_pdf_pages(pdf_path, [1], **bad_run)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            vision.recognize_pdf_pages(pdf_path, [1], **bad_run)  # type: ignore[arg-type]

    for bad_extract in (
        {"ocr_max_pages": 0},
        {"ocr_max_pages": -1},
        {"ocr_max_pages": True},
        {"low_confidence_threshold": float("nan")},
        {"low_confidence_threshold": 1.5},
        {"low_confidence_threshold": True},
    ):
        with pytest.raises(ValueError):
            extract_pdf(pdf_path, ocr_backend=backend, **bad_extract)  # type: ignore[arg-type]

    # save_ocr_cache refuses non-finite NaN floats (allow_nan=False) without creating a file.
    nan_res = backend.recognize_pdf_pages(pdf_path, [1])
    nan_res.pages[1].observations[0].confidence = float("nan")
    nan_dir = tmp_path / "nan-cache"
    assert save_ocr_cache(nan_dir, pdf_sha256=sha, result=nan_res) is None
    assert not nan_dir.exists() or list(nan_dir.iterdir()) == []

    # load_ocr_cache rejects non-standard JSON NaN/Infinity constants cleanly (returns None).
    valid_res = backend.recognize_pdf_pages(pdf_path, [1])
    cache_dir = tmp_path / "const-cache"
    saved = save_ocr_cache(cache_dir, pdf_sha256=sha, result=valid_res)
    assert saved is not None
    raw_json = json.dumps(valid_res.to_cache_dict(pdf_sha256=sha)).replace("0.93", "NaN", 1)
    with gzip.open(saved, "wt", encoding="utf-8") as out:
        out.write(raw_json)
    assert (
        load_ocr_cache(
            cache_dir,
            pdf_sha256=sha,
            engine="macos_vision",
            requested_pages=[1],
            max_pages=200,
            low_confidence_threshold=DEFAULT_LOW_CONFIDENCE_THRESHOLD,
        )
        is None
    )

    # _run_swift_pass ignores helper JSONL lines containing non-standard NaN constants.
    nan_line_script = tmp_path / "emit_nan.py"
    nan_line_script.write_text(
        'import sys\n'
        'sys.stdout.write(\'{"type":"page","pdf_page":1,"width_pt":612,"height_pt":792,"duration_ms":5,'
        '"recognition_level":"fast","revision":3,"observations":[{"text":"Bad","confidence":NaN,"x":0.1,"y":0.8,"width":0.2,"height":0.02}]}\\n\')\n'
        'sys.stdout.write(\'{"type":"done","pages_processed":0,"total_duration_ms":5,"recognition_level":"fast","revision":3}\\n\')\n'
        'sys.stdout.flush()\n',
        encoding="utf-8",
    )
    pages_out, _failed_out, _to_out, _ft_out, rc_out, _err_out = vision._run_swift_pass(
        sys.executable,
        nan_line_script,
        pdf_path,
        [1],
        level="fast",
        first_page_timeout_s=5.0,
        page_timeout_s=5.0,
        total_timeout_s=5.0,
    )
    assert rc_out == 0
    assert pages_out == {}


def test_single_run_ocr_margin_header_and_folio_preserves_ocr_folio_provenance(tmp_path, monkeypatch):
    """Single-run OCR margin line ('112   Chapter Four') keeps OCR folio confidence and non-repeated title."""
    _block_all_network(monkeypatch)
    pdf_path = make_synthetic_scanned_pdf(tmp_path / "single_run_header_folio.pdf", pages=[{"blank_image": True}])
    backend = FakeLocalOcrBackend(
        {
            1: [
                OcrObservation("112   Chapter Four", 0.54, 0.12, 0.93, 0.60, 0.018),
                OcrObservation(
                    "Archival body text recognized clearly on page one hundred twelve.",
                    0.95,
                    0.12,
                    0.65,
                    0.72,
                    0.016,
                ),
            ]
        }
    )
    extraction = extract_pdf(pdf_path, ocr_backend=backend)
    page_info = extraction["metadata"]["pdf"]["page_map"][0]
    ev = page_info["printed_page_evidence"]
    assert ev["label"] == "112"
    assert ev["source"] == "printed_folio"
    assert ev["text_source"] == "ocr"
    assert ev["ocr_low_confidence"] is True
    assert ev["ocr_confidence"] == pytest.approx(0.54, abs=1e-3)
    assert extraction["metadata"]["pdf"]["ocr"]["low_confidence_folio_pages"] == [1]
    body_texts = [b["text"] for b in extraction["blocks"] if b.get("kind") != "pagebreak"]
    assert any("Chapter Four" in t for t in body_texts)
    assert any("Archival body text recognized clearly" in t for t in body_texts)


def test_ocr_path_redaction_recursion_guard_and_midpage_char_cap(tmp_path, monkeypatch):
    """pdf_ocr redacts OSError paths, survives deeply nested JSON, and enforces mid-page MAX_PDF_CHARS."""
    _block_all_network(monkeypatch)
    secret_dir = tmp_path / "private_secret_dir_name"
    secret_dir.mkdir()
    pdf_path = make_synthetic_scanned_pdf(secret_dir / "secret_scan.pdf", pages=[{"blank_image": True}])

    # 1. OSError during PDF open/read never exposes host path in ValueError message.
    monkeypatch.setattr(
        pdf_ocr,
        "_open_regular_nofollow",
        lambda p: (_ for _ in ()).throw(PermissionError(errno.EACCES, "Permission denied", str(p))),
    )
    with pytest.raises(ValueError) as exc_info:
        pdf_ocr._validate_and_hash_regular_pdf(pdf_path, compute_sha256=False)
    assert "Permission denied" in str(exc_info.value)
    assert "private_secret_dir_name" not in str(exc_info.value)
    assert "secret_scan.pdf" not in str(exc_info.value)
    monkeypatch.undo()
    _block_all_network(monkeypatch)

    # 2. Deeply nested JSON (RecursionError) fails closed in load_ocr_cache and _run_swift_pass.
    sha = hashlib.sha256(pdf_path.read_bytes()).hexdigest()
    cache_dir = tmp_path / "deep-cache"
    cache_dir.mkdir()
    cache_file = cache_dir / f"{sha}-v{pdf_ocr.OCR_CACHE_VERSION}.json.gz"
    deep_payload = ("[" * 2500) + "0" + ("]" * 2500)
    with gzip.open(cache_file, "wt", encoding="utf-8") as out:
        out.write(deep_payload)
    assert (
        load_ocr_cache(
            cache_dir,
            pdf_sha256=sha,
            engine="macos_vision",
            requested_pages=[1],
            max_pages=200,
            low_confidence_threshold=DEFAULT_LOW_CONFIDENCE_THRESHOLD,
        )
        is None
    )

    deep_script = tmp_path / "emit_deep.py"
    deep_script.write_text(
        'import sys\n'
        'sys.stdout.write(("[" * 2500) + "0" + ("]" * 2500) + "\\n")\n'
        'sys.stdout.write(\'{"type":"done","pages_processed":0,"total_duration_ms":1,"recognition_level":"fast","revision":3}\\n\')\n'
        'sys.stdout.flush()\n',
        encoding="utf-8",
    )
    vision = MacOSVisionOcrBackend()
    pages_out, _failed_out, _to_out, _ft_out, rc_out, _err_out = vision._run_swift_pass(
        sys.executable,
        deep_script,
        pdf_path,
        [1],
        level="fast",
        first_page_timeout_s=5.0,
        page_timeout_s=5.0,
        total_timeout_s=5.0,
    )
    assert rc_out == 0
    assert pages_out == {}

    # 3. Mid-page MAX_PDF_CHARS enforcement inside _build_ocr_segments aborts immediately.
    from book_library import pdf_extract as pdf_extract_mod
    from book_library.extract import ExtractionError

    monkeypatch.setattr(pdf_extract_mod, "MAX_PDF_CHARS", 40)
    big_backend = FakeLocalOcrBackend(
        {
            1: [
                OcrObservation("A" * 25, 0.94, 0.12, 0.80, 0.65, 0.016),
                OcrObservation("B" * 25, 0.94, 0.12, 0.75, 0.65, 0.016),
            ]
        }
    )
    with pytest.raises(ExtractionError, match="safety character limit"):
        extract_pdf(pdf_path, ocr_backend=big_backend)


def test_agent_checkpoint_bounds_local_only_ocr_blocks_and_preserves_ocr_citation_warnings(tmp_path, monkeypatch):
    """AgentCheckpoint re-slices OCR spans on bounded blocks and preserves static/percent OCR warnings."""
    _block_all_network(monkeypatch)
    root = tmp_path / "books"
    scan_pdf = make_synthetic_scanned_pdf(
        root / "SMU OCR Scan" / "ArchiveScan.pdf",
        pages=[{"blank_image": True}],
        page_labels=[(0, {"/S": "/D", "/St": 42})],
    )
    long_clear = "Clear recognized opening paragraph sentence with verified syntax. " * 4
    low_tail = "Faded marginal gloss that falls past the bounded local-only excerpt cap."
    backend = FakeLocalOcrBackend(
        {
            1: [
                OcrObservation("Archive Reading Heading", 0.95, 0.12, 0.85, 0.50, 0.032),
                OcrObservation(long_clear.strip(), 0.96, 0.12, 0.72, 0.74, 0.016),
                OcrObservation(low_tail, 0.51, 0.12, 0.69, 0.74, 0.016),
            ]
        }
    )
    lib = Library(root, ocr_backend=backend)
    job = lib.intake(
        scan_pdf.parent,
        context={"provider": "smu_libraries", "metadata": {"title": "Archive Scan"}},
    )
    _drain_intake(lib)
    done = lib.intake_status(job["id"])
    assert done["status"] == "complete"
    work_id = done["work_ids"][0]

    from book_library.agent_checkpoint import AgentCheckpoint
    from book_library.work_records import Actor

    cp = AgentCheckpoint(lib, actor=Actor.agent("TestAgent"), project=None)
    policy = cp.resolve_source_policy(work_id)
    assert policy.source_permission == "local_only"
    assert policy.excerpt_bounded is True

    # Bounded read re-slices low_confidence_spans and keeps OCR span coordinates inside clipped block text.
    hits = lib.search("Archive Reading Heading", engine="exact")["direct"]
    assert hits
    pid = hits[0]["id"]
    raw_read = lib.read(pid, context=0)
    bounded_read = cp.apply_read_bounds(raw_read, policy, max_chars_override=90, max_blocks_override=2)
    assert bounded_read["bounded"] is True
    for blk in bounded_read["blocks"]:
        if isinstance(blk.get("ocr"), dict):
            txt_len = len(str(blk.get("text") or ""))
            for sp in blk["ocr"].get("low_confidence_spans") or []:
                assert 0 <= sp["start"] < sp["end"] <= txt_len
    # Bounded read dropped the low-confidence tail; top-level ocr summary reflects returned blocks only.
    assert bounded_read["ocr"]["has_ocr"] is True
    assert bounded_read["ocr"]["low_confidence"] is False

    # Bounded read_unit also re-slices low_confidence_spans and updates top-level ocr summary.
    unit_id = lib.contents(work_id)["nodes"][0]["unit_id"]
    raw_unit = lib.read_unit(unit_id)
    bounded_unit = cp.apply_read_unit_bounds(raw_unit, policy, max_chars_override=90)
    assert bounded_unit["bounded"] is True
    assert bounded_unit["ocr"]["has_ocr"] is True
    assert bounded_unit["ocr"]["low_confidence"] is False
    for blk in bounded_unit["blocks"]:
        if isinstance(blk.get("ocr"), dict):
            txt_len = len(str(blk.get("text") or ""))
            for sp in blk["ocr"].get("low_confidence_spans") or []:
                assert 0 <= sp["start"] < sp["end"] <= txt_len

    # Citation warnings for OCR (exact and percentage-parameterized) are treated as static, never dropped.
    raw_cite = lib.cite(pid, _include_warning_provenance=True)
    assert any("low-confidence OCR text" in w for w in raw_cite["warnings"])
    bounded_cite = cp.apply_cite_bounds(raw_cite, policy, max_chars_override=0, max_blocks_override=0)
    assert any("low-confidence OCR text" in w for w in bounded_cite["warnings"])
    assert AgentCheckpoint._is_static_citation_warning(
        "This cited passage contains low-confidence OCR text (lowest confidence 51%) from a scanned PDF; "
        "verify the exact wording against the original scan before quoting or submitting."
    )
    assert AgentCheckpoint._is_static_citation_warning(
        "A printed page folio on an affected page came from low-confidence OCR (confidence 54%); "
        "verify the printed page number against the original scanned PDF."
    )
    assert not AgentCheckpoint._is_static_citation_warning(
        "This cited passage contains low-confidence OCR text (lowest confidence 999%) from a scanned PDF; "
        "verify the exact wording against the original scan before quoting or submitting."
    )
    assert not AgentCheckpoint._is_static_citation_warning(
        "Curated user note with arbitrary prose that must stay bounded."
    )

    # apply_correction_preview_bounds retains OCR citation warnings even when budget is zero.
    preview_in = {
        "changes": [],
        "citation": {
            "warnings": [
                "This cited passage contains low-confidence OCR text (lowest confidence 51%) from a scanned PDF; "
                "verify the exact wording against the original scan before quoting or submitting.",
                "Arbitrary user note prose.",
            ]
        },
    }
    cp.effective_restrictions["forbid_reading"] = True
    preview_out = cp.apply_correction_preview_bounds(preview_in, target_id=pid)
    assert len(preview_out["citation"]["warnings"]) == 1
    assert "low-confidence OCR text (lowest confidence 51%)" in preview_out["citation"]["warnings"][0]


def test_native_block_passage_and_selection_anchors_survive_earlier_page_ocr(tmp_path, monkeypatch):
    """Filling an earlier scanned page via OCR preserves unchanged native block IDs, passage IDs, and selections."""
    _block_all_network(monkeypatch)
    root = tmp_path / "books"
    mixed_pdf = make_synthetic_scanned_pdf(
        root / "Anchored Mixed" / "AnchoredMixed.pdf",
        pages=[
            {"blank_image": True},
            {
                "text_lines": [
                    (72, 720, "Chapter Two: Native Anchor", 18),
                    (72, 680, "Native paragraph two must keep its durable block and selection anchor.", 11),
                    (72, 660, "Second native paragraph confirming passage stability.", 11),
                ]
            },
        ],
        page_labels=[(0, {"/S": "/D", "/St": 1})],
    )

    # Pure-native PDF emits zero stable_anchor_key overrides (byte-identical to native extraction).
    pure_native = make_synthetic_scanned_pdf(
        tmp_path / "PureNative.pdf",
        pages=[{"text_lines": [(72, 700, "Native-only line.", 11)]}],
    )
    pure_ext = extract_pdf(pure_native, ocr_backend=UnavailableOcrBackend("Unavailable."))
    assert all("stable_anchor_key" not in b for b in pure_ext["blocks"])

    # Pass 1: Sync on Linux / unavailable OCR -> Page 1 is unreadable, Page 2 is indexed natively.
    lib_before = Library(root, ocr_backend=UnavailableOcrBackend("Unavailable on Linux."))
    lib_before.sync(semantic=False)
    hits_before = lib_before.search("durable block and selection anchor", engine="exact")["direct"]
    assert len(hits_before) == 1
    pid_before = hits_before[0]["id"]
    wid = hits_before[0]["work_id"]
    read_before = lib_before.read(pid_before, context=0)
    native_block_before = next(b for b in read_before["blocks"] if "durable block" in b["text"])
    block_id_before = native_block_before["id"]

    # Record a passage annotation AND a saved selection on the native Page 2 block.
    lib_before.annotate(
        pid_before,
        {"field": "notes", "value": "Preserved passage note.", "status": "confirmed", "origin": "user", "evidence": "Test."},
    )
    unit_node_before = next(n for n in lib_before.contents(wid)["nodes"] if "Chapter Two" in n["title"])
    unit_id_before = unit_node_before["unit_id"]
    sel = create_selection(
        lib_before,
        unit_id_before,
        [{"block_id": block_id_before, "start": 0, "end": 35}],
    )
    assert sel["available"] is True

    # Pass 2: Reopen with macOS Vision OCR filling Page 1 with multiple OCR blocks.
    ocr_backend = FakeLocalOcrBackend(
        {
            1: [
                OcrObservation("Chapter One: Recovered Scan", 0.95, 0.12, 0.86, 0.55, 0.030),
                OcrObservation("First OCR paragraph inserted before native page two.", 0.94, 0.12, 0.78, 0.65, 0.016),
                OcrObservation("Second OCR paragraph shifting raw ordinals.", 0.92, 0.12, 0.70, 0.65, 0.016),
            ]
        }
    )
    lib_after = Library(root, ocr_backend=ocr_backend)
    lib_after.sync(semantic=False)
    hits_after = lib_after.search("durable block and selection anchor", engine="exact")["direct"]
    assert len(hits_after) == 1
    assert hits_after[0]["id"] == pid_before
    read_after = lib_after.read(pid_before, context=0)
    native_block_after = next(b for b in read_after["blocks"] if "durable block" in b["text"])
    assert native_block_after["id"] == block_id_before
    assert read_after["passage"].get("notes") == "Preserved passage note."
    from book_library.unit_citations import selection as load_selection

    sel_after = load_selection(lib_after, sel["id"])
    assert sel_after["available"] is True
    assert sel_after["quotation"] == sel["quotation"]
    # OCR page 1 text is also indexed and searchable without colliding with native block IDs.
    assert len(lib_after.search("First OCR paragraph inserted", engine="exact")["direct"]) == 1


def test_valid_extraction_cache_accepts_ocr_statuses_and_offline_reuse(tmp_path, monkeypatch):
    """Extraction validation accepts 'ocr' & 'mixed_text_and_ocr', and rebuild/offline reuse preserves OCR."""
    _block_all_network(monkeypatch)
    root = tmp_path / "books"
    scan_pdf = make_synthetic_scanned_pdf(
        root / "Cached Scan" / "CachedScan.pdf",
        pages=[{"blank_image": True}],
        page_labels=[(0, {"/S": "/D", "/St": 7})],
    )
    mixed_pdf = make_synthetic_scanned_pdf(
        root / "Mixed Scan" / "MixedScan.pdf",
        pages=[
            {"text_lines": [(72, 700, "Native opening sentence on page one.", 11)]},
            {"blank_image": True},
        ],
    )

    class CountingBackend(FakeLocalOcrBackend):
        def recognize_pdf_pages(self, pdf_path: Path, pdf_pages: list[int], **kwargs) -> OcrDocumentResult:
            name = Path(pdf_path).name
            if name == "CachedScan.pdf":
                self.pages_map = {1: [OcrObservation("PureScanToken7781 recognized archival text.", 0.94, 0.12, 0.80, 0.60, 0.016)]}
            else:
                self.pages_map = {2: [OcrObservation("MixedScanToken9912 recognized archival text.", 0.93, 0.12, 0.80, 0.60, 0.016)]}
            return super().recognize_pdf_pages(pdf_path, pdf_pages, **kwargs)

    backend = CountingBackend({})
    lib_mac = Library(root, ocr_backend=backend)
    first_sync = lib_mac.sync(semantic=False)
    # Each PDF extracted ONCE (not re-extracted during shard indexing!).
    assert first_sync["extracted"] == 2
    assert len(backend.calls) == 2

    from book_library.service import _valid_extraction_payload

    for f in lib_mac._catalog()["files"].values():
        with gzip.open(root / ".library" / "extractions" / f["cache"], "rt", encoding="utf-8") as inp:
            payload = json.load(inp)
        assert _valid_extraction_payload(payload, f["path"]) is True
        assert payload["metadata"]["pdf"]["text_layer_status"] in {"ocr", "mixed_text_and_ocr"}

    # Rebuilding with UnavailableOcrBackend preserves the intact OCR extraction cache (0 re-extractions).
    lib_linux = Library(root, ocr_backend=UnavailableOcrBackend("Unavailable on Linux."))
    rebuild_sync = lib_linux.sync(semantic=False, rebuild=True)
    assert rebuild_sync["extracted"] == 0
    assert len(lib_linux.search("PureScanToken7781", engine="exact")["direct"]) == 1
    assert len(lib_linux.search("MixedScanToken9912", engine="exact")["direct"]) == 1

    # Even if extraction caches are deleted, run_pdf_ocr reuses the validated local .library/ocr/
    # artifact BEFORE requiring a live recognizer!
    for ext_file in (root / ".library" / "extractions").glob("*.json.gz"):
        ext_file.unlink()
    reextract_sync = lib_linux.sync(semantic=False, rebuild=True)
    assert reextract_sync["extracted"] == 2
    assert len(lib_linux.search("PureScanToken7781", engine="exact")["direct"]) == 1
    assert len(lib_linux.search("MixedScanToken9912", engine="exact")["direct"]) == 1


def test_partial_ocr_checkpoint_multi_step_recovery_and_no_coverage_regression(tmp_path, monkeypatch):
    """Multi-step timeouts accumulate completed pages in partial cache and never lose prior pages on worse retry."""
    _block_all_network(monkeypatch)
    pdf_path = make_synthetic_scanned_pdf(
        tmp_path / "three_page_scan.pdf",
        pages=[{"blank_image": True}, {"blank_image": True}, {"blank_image": True}],
    )
    cache_dir = tmp_path / "ocr-cache"

    # Attempt 1: Page 1 succeeds, pages 2 & 3 time out.
    b1 = FakeLocalOcrBackend(
        {1: [OcrObservation("First page done.", 0.94, 0.12, 0.80, 0.60, 0.016)]},
        timed_out_pages={2, 3},
    )
    r1 = run_pdf_ocr(pdf_path, [1, 2, 3], backend=b1, cache_dir=cache_dir)
    assert r1.status == "partial"
    assert r1.recognized_pages == [1]
    assert r1.timed_out_pages == [2, 3]
    assert b1.calls[0][1] == [1, 2, 3]

    # Attempt 2: Worse retry fails completely on remaining pages 2 & 3 -> Page 1 MUST NOT regress!
    b2 = FakeLocalOcrBackend({}, failed_pages={2, 3})
    r2 = run_pdf_ocr(pdf_path, [1, 2, 3], backend=b2, cache_dir=cache_dir)
    assert b2.calls[0][1] == [2, 3]
    assert r2.status == "partial"
    assert r2.recognized_pages == [1]
    assert r2.failed_pages == [2, 3]

    # Attempt 3: Page 2 succeeds, page 3 times out -> Pages 1 & 2 accumulated.
    b3 = FakeLocalOcrBackend(
        {2: [OcrObservation("Second page done.", 0.93, 0.12, 0.80, 0.60, 0.016)]},
        timed_out_pages={3},
    )
    r3 = run_pdf_ocr(pdf_path, [1, 2, 3], backend=b3, cache_dir=cache_dir)
    assert b3.calls[0][1] == [2, 3]
    assert r3.recognized_pages == [1, 2]
    assert r3.timed_out_pages == [3]

    # Offline/Linux check while partial: UnavailableOcrBackend still preserves completed pages 1 & 2.
    r_offline = run_pdf_ocr(pdf_path, [1, 2, 3], backend=UnavailableOcrBackend("Linux"), cache_dir=cache_dir)
    assert r_offline.status == "partial"
    assert r_offline.recognized_pages == [1, 2]
    assert "platform_unavailable" in r_offline.limits_hit

    # Attempt 4: Page 3 succeeds -> ONLY page 3 runs, all 3 pages settled, partial file removed.
    b4 = FakeLocalOcrBackend({3: [OcrObservation("Third page done.", 0.95, 0.12, 0.80, 0.60, 0.016)]})
    r4 = run_pdf_ocr(pdf_path, [1, 2, 3], backend=b4, cache_dir=cache_dir)
    assert b4.calls[0][1] == [3]
    assert r4.status == "completed"
    assert r4.recognized_pages == [1, 2, 3]
    assert list(cache_dir.glob("*.partial.json.gz")) == []
    assert len(list(cache_dir.glob("*.json.gz"))) == 1


def test_margin_only_native_folio_page_is_sent_to_ocr_and_preserves_native_folio(tmp_path, monkeypatch):
    """A scanned page whose only native text is a margin folio runs Vision OCR and keeps crisp native folio evidence."""
    _block_all_network(monkeypatch)
    pdf_path = make_synthetic_scanned_pdf(
        tmp_path / "margin_only_folio.pdf",
        pages=[
            {
                "blank_image": True,
                "text_lines": [(295, 36, "42", 10)],
            }
        ],
    )
    backend = FakeLocalOcrBackend(
        {
            1: [
                OcrObservation("42", 0.55, 0.48, 0.04, 0.04, 0.015),
                OcrObservation("Scanned body text beneath a native folio.", 0.94, 0.12, 0.72, 0.70, 0.016),
            ]
        }
    )
    ext = extract_pdf(pdf_path, ocr_backend=backend)
    assert len(backend.calls) == 1
    assert backend.calls[0][1] == [1]
    assert ext["metadata"]["pdf"]["pages_recognized_by_ocr"] == 1
    assert ext["metadata"]["pdf"]["pages_needing_ocr"] == 0
    page_info = ext["metadata"]["pdf"]["page_map"][0]
    ev = page_info["printed_page_evidence"]
    assert ev["label"] == "42"
    assert ev["source"] == "printed_folio"
    assert ev.get("text_source") != "ocr"
    assert not ev.get("ocr_low_confidence")
    body = [b["text"] for b in ext["blocks"] if b["kind"] != "pagebreak"]
    assert body == ["Scanned body text beneath a native folio."]


def test_zero_exit_recognition_page_error_triggers_fast_fallback_and_popen_oserror_keeps_native_pages(
    tmp_path, monkeypatch
):
    """Zero-exit Vision recognition page_error retries fast mode; render error does not; Popen OSError keeps native text."""
    _block_all_network(monkeypatch)
    pdf_path = make_synthetic_scanned_pdf(
        tmp_path / "mixed_fallback.pdf",
        pages=[
            {"text_lines": [(72, 700, "Native page one survives OCR failure.", 11)]},
            {"blank_image": True},
        ],
    )
    fake_helper = tmp_path / "fake_vision.py"
    fake_helper.write_text(
        "import json, sys\n"
        "args = sys.argv[1:]\n"
        "level = args[args.index('--recognition-level') + 1]\n"
        "if level == 'accurate':\n"
        "    print(json.dumps({'type': 'page_error', 'pdf_page': 2, 'error': 'Vision recognition failed: Espresso error', 'error_kind': 'recognition', 'duration_ms': 5}), flush=True)\n"
        "    print(json.dumps({'type': 'done', 'pages_processed': 0, 'total_duration_ms': 5, 'recognition_level': 'accurate', 'revision': 3}), flush=True)\n"
        "else:\n"
        "    print(json.dumps({'type': 'page', 'pdf_page': 2, 'width_pt': 612, 'height_pt': 792, 'duration_ms': 4, 'recognition_level': 'fast', 'revision': 3, 'observations': [{'text': 'Fast fallback succeeded.', 'confidence': 0.88, 'x': 0.12, 'y': 0.8, 'width': 0.5, 'height': 0.02}]}), flush=True)\n"
        "    print(json.dumps({'type': 'done', 'pages_processed': 1, 'total_duration_ms': 4, 'recognition_level': 'fast', 'revision': 3}), flush=True)\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(pdf_ocr, "_resolve_macos_swift", lambda: (True, sys.executable, None))
    orig_path = pdf_ocr.Path

    class HelperRedirectPath(type(Path())):
        def with_name(self, name: str):
            if name == "macos_vision_ocr.swift":
                return fake_helper
            return super().with_name(name)

    monkeypatch.setattr(pdf_ocr, "Path", HelperRedirectPath)
    vision = MacOSVisionOcrBackend(recognition_level="auto")
    res = vision.recognize_pdf_pages(pdf_path, [2])
    assert res.status == "completed"
    assert res.recognition_level_used == "fast"
    assert res.fallback_reason == "accurate_error"
    assert res.pages[2].observations[0].text == "Fast fallback succeeded."

    # Non-recognition page_error (render failure) with exit code 0 must NOT trigger fast fallback.
    render_helper = tmp_path / "render_fail.py"
    render_helper.write_text(
        "import json, sys\n"
        "args = sys.argv[1:]\n"
        "level = args[args.index('--recognition-level') + 1]\n"
        "print(json.dumps({'type': 'page_error', 'pdf_page': 2, 'error': 'Failed to rasterize PDF page.', 'error_kind': 'render', 'duration_ms': 2}), flush=True)\n"
        "print(json.dumps({'type': 'done', 'pages_processed': 0, 'total_duration_ms': 2, 'recognition_level': level, 'revision': 3}), flush=True)\n",
        encoding="utf-8",
    )
    calls_seen: list[str] = []
    real_run = MacOSVisionOcrBackend._run_swift_pass

    def spy_run(self, swift_bin, helper_path, resolved_pdf, target_pages, **kwargs):
        calls_seen.append(kwargs["level"])
        return real_run(self, swift_bin, render_helper, resolved_pdf, target_pages, **kwargs)

    monkeypatch.setattr(MacOSVisionOcrBackend, "_run_swift_pass", spy_run)
    res_render = MacOSVisionOcrBackend(recognition_level="auto").recognize_pdf_pages(pdf_path, [2])
    assert calls_seen == ["accurate"]
    assert res_render.status == "failed"
    assert res_render.fallback_reason is None
    monkeypatch.setattr(MacOSVisionOcrBackend, "_run_swift_pass", real_run)
    monkeypatch.setattr(pdf_ocr, "Path", orig_path)

    # Subprocess Popen OSError invalidates _SWIFT_BIN_CACHE and keeps native pages readable in extract_pdf.
    pdf_ocr._SWIFT_BIN_CACHE = (True, "/nonexistent/swift", None, None)
    monkeypatch.setattr(
        pdf_ocr.subprocess,
        "Popen",
        lambda *a, **kw: (_ for _ in ()).throw(FileNotFoundError(errno.ENOENT, "No such file or directory", "/nonexistent/swift")),
    )
    ext = extract_pdf(pdf_path, ocr_backend=MacOSVisionOcrBackend(recognition_level="auto"))
    assert pdf_ocr._SWIFT_BIN_CACHE is None
    assert ext["metadata"]["pdf"]["text_layer_status"] == "partial"
    assert ext["metadata"]["pdf"]["pages_with_native_text"] == 1
    assert ext["metadata"]["pdf"]["ocr"]["status"] == "failed"
    assert any("Native page one survives OCR failure." in b["text"] for b in ext["blocks"])


def test_same_baseline_merged_ocr_observations_and_clean_slice_confidence_bounds(tmp_path, monkeypatch):
    """Merged same-baseline OCR observations keep per-word spans, and clean slices never inflate to block average."""
    _block_all_network(monkeypatch)
    pdf_path = make_synthetic_scanned_pdf(tmp_path / "inline_mixed.pdf", pages=[{"blank_image": True}])
    backend = FakeLocalOcrBackend(
        {
            1: [
                # Two adjacent observations on the SAME baseline separated by less than a column gutter.
                OcrObservation("Clear opening phrase", 0.96, 0.12, 0.80, 0.25, 0.016),
                OcrObservation("smudged", 0.52, 0.378, 0.80, 0.10, 0.016),
                # Second line: moderate clean confidence (0.76) beneath a long 0.98 line.
                OcrObservation("Moderate confidence archival clause.", 0.76, 0.12, 0.77, 0.45, 0.016),
            ]
        }
    )
    ext = extract_pdf(pdf_path, ocr_backend=backend)
    para = next(b for b in ext["blocks"] if b["kind"] == "paragraph")
    assert "Clear opening phrase smudged" in para["text"]
    assert para["ocr"]["low_confidence"] is True
    # Only "smudged" is in low_confidence_spans, NOT "Clear opening phrase".
    low_spans = para["ocr"]["low_confidence_spans"]
    assert len(low_spans) == 1
    smudged_text = para["text"][low_spans[0]["start"] : low_spans[0]["end"]]
    assert smudged_text == "smudged"

    # Slicing ONLY "Clear opening phrase" is clean with exact confidence 0.96.
    clear_end = para["text"].index("smudged") - 1
    sliced_clear = slice_block_ocr(para["ocr"], 0, clear_end)
    assert sliced_clear is not None
    assert sliced_clear["low_confidence"] is False
    assert sliced_clear["min_confidence"] == pytest.approx(0.96, abs=1e-3)

    # Slicing ONLY "Moderate confidence archival clause." reports exact 0.76 (NOT inflated to block average!).
    mod_start = para["text"].index("Moderate")
    sliced_mod = slice_block_ocr(para["ocr"], mod_start, len(para["text"]))
    assert sliced_mod is not None
    assert sliced_mod["low_confidence"] is False
    assert sliced_mod["min_confidence"] == pytest.approx(0.76, abs=1e-3)

    # Without segment_spans, a clean slice with high parent block average (0.92) reports ONLY threshold (0.75).
    no_seg_ocr = {
        "engine": "macos_vision",
        "recognition_level": "accurate",
        "confidence": 0.92,
        "min_confidence": 0.45,
        "low_confidence": True,
        "low_confidence_threshold": 0.75,
        "segment_count": 3,
        "low_confidence_segment_count": 1,
        "low_confidence_spans": [{"start": 0, "end": 10, "confidence": 0.45}],
        "low_confidence_spans_truncated": False,
    }
    sliced_lower_bound = slice_block_ocr(no_seg_ocr, 20, 45)
    assert sliced_lower_bound is not None
    assert sliced_lower_bound["low_confidence"] is False
    assert sliced_lower_bound["min_confidence"] == 0.75


def test_malformed_cache_status_write_cap_and_pure_scan_partial_intake_message(tmp_path, monkeypatch):
    """Non-string cache status is a clean miss, save_ocr_cache enforces MAX_OCR_CACHE_BYTES, and pure scan partial wording is honest."""
    _block_all_network(monkeypatch)
    pdf_path = make_synthetic_scanned_pdf(
        tmp_path / "cache_edge.pdf",
        pages=[{"blank_image": True}],
    )
    sha = hashlib.sha256(pdf_path.read_bytes()).hexdigest()
    cache_dir = tmp_path / "ocr-cache"
    backend = FakeLocalOcrBackend({1: [OcrObservation("Valid scan text.", 0.93, 0.12, 0.80, 0.50, 0.016)]})
    res = backend.recognize_pdf_pages(pdf_path, [1])
    saved = save_ocr_cache(cache_dir, pdf_sha256=sha, result=res)
    assert saved is not None

    # Non-string unhashable status (list / dict) in cache file returns None cleanly (no TypeError).
    for bad_status in (["completed"], {"status": "completed"}, 123):
        bad_payload = res.to_cache_dict(pdf_sha256=sha)
        bad_payload["status"] = bad_status
        with gzip.open(saved, "wt", encoding="utf-8") as out:
            json.dump(bad_payload, out)
        assert (
            load_ocr_cache(
                cache_dir,
                pdf_sha256=sha,
                engine="macos_vision",
                requested_pages=[1],
                max_pages=200,
                low_confidence_threshold=DEFAULT_LOW_CONFIDENCE_THRESHOLD,
            )
            is None
        )

    # save_ocr_cache refuses payloads exceeding MAX_OCR_CACHE_BYTES without writing.
    monkeypatch.setattr(pdf_ocr, "MAX_OCR_CACHE_BYTES", 64)
    tiny_dir = tmp_path / "tiny-cache"
    assert save_ocr_cache(tiny_dir, pdf_sha256=sha, result=res) is None
    assert not tiny_dir.exists() or list(tiny_dir.iterdir()) == []
    monkeypatch.undo()
    _block_all_network(monkeypatch)

    # Pure scan where page 1 recognizes OCR text and page 2 recognizes no text reports honest partial_ocr message.
    root = tmp_path / "pure-partial-books"
    pure_partial_pdf = make_synthetic_scanned_pdf(
        root / "Pure Partial Scan" / "PurePartial.pdf",
        pages=[{"blank_image": True}, {"blank_image": True}],
    )
    pure_partial_backend = FakeLocalOcrBackend(
        {
            1: [OcrObservation("Page one recognized cleanly on pure scan.", 0.94, 0.12, 0.80, 0.60, 0.016)],
            2: [],
        }
    )
    lib = Library(root, ocr_backend=pure_partial_backend)
    job = lib.intake(
        pure_partial_pdf.parent,
        context={"provider": "local", "metadata": {"title": "Pure Partial Scan"}},
        ai_permission="local-only",
        local_only=True,
    )
    _drain_intake(lib)
    status = lib.intake_status(job["id"])
    assert status["status"] == "needs_attention"
    assert status["reason_code"] == "partial_ocr"
    assert "text-layer" not in status["reason"].lower()
    assert "scanned pages" in status["reason"].lower()


def test_offline_partial_checkpoint_reuse_retries_remaining_pages_when_vision_returns(tmp_path, monkeypatch):
    """Offline rebuild reusing a partial OCR checkpoint remains retryable when a live recognizer returns."""
    _block_all_network(monkeypatch)
    root = tmp_path / "books"
    scan_pdf = make_synthetic_scanned_pdf(
        root / "Offline Resume Scan" / "OfflineResume.pdf",
        pages=[{"blank_image": True}, {"blank_image": True}],
    )

    # 1. Initial intake on macOS recognizes page 1 and times out on page 2 -> writes .partial.json.gz.
    timeout_backend = FakeLocalOcrBackend(
        {1: [OcrObservation("PageOneCachedToken101 recognized early.", 0.94, 0.12, 0.80, 0.60, 0.016)]},
        timed_out_pages={2},
    )
    lib_mac1 = Library(root, ocr_backend=timeout_backend)
    job = lib_mac1.intake(
        scan_pdf.parent,
        context={"provider": "local", "metadata": {"title": "Offline Resume Scan"}},
        ai_permission="local-only",
        local_only=True,
    )
    _drain_intake(lib_mac1)
    assert lib_mac1.intake_status(job["id"])["reason_code"] == "partial_ocr"

    # 2. Rebuild offline (without extraction cache) using UnavailableOcrBackend -> reuses partial checkpoint.
    for ext_file in (root / ".library" / "extractions").glob("*.json.gz"):
        ext_file.unlink()
    lib_offline = Library(root, ocr_backend=UnavailableOcrBackend("Unavailable on Linux."))
    lib_offline.sync(semantic=False, rebuild=True)
    frec = next(iter(lib_offline._catalog()["files"].values()))
    assert frec["pdf_text_layer"]["needs_ocr"] is True
    assert frec["pdf_text_layer"]["ocr"]["status"] == "partial"
    assert frec["pdf_text_layer"]["ocr"]["failed_pages"] == []
    assert frec["pdf_text_layer"]["ocr"]["timed_out_pages"] == []
    assert "platform_unavailable" in frec["pdf_text_layer"]["ocr"]["limits_hit"]
    assert disk_guard.exact_build_needed(lib_offline) is False

    # 3. Once a live recognizer returns, disk_guard, sync(), and intake resume all recognize it as retryable.
    healthy_backend = FakeLocalOcrBackend(
        {2: [OcrObservation("PageTwoRecoveredToken202 after offline reuse.", 0.95, 0.12, 0.80, 0.60, 0.016)]}
    )
    lib_mac2 = Library(root, ocr_backend=healthy_backend)
    assert disk_guard.exact_build_needed(lib_mac2) is True
    _, pending, stale_fids, _, _ = disk_guard._scan_sources(lib_mac2, lib_mac2._catalog())
    assert pending == scan_pdf.stat().st_size
    assert len(stale_fids) == 1

    lib_mac2.resume_intake(job["id"])
    _drain_intake(lib_mac2)
    done = lib_mac2.intake_status(job["id"])
    assert done["status"] == "complete"
    assert done["readiness"]["text"] == "ready"
    assert done["ocr_coverage"]["pages_recognized"] == 2
    assert done["ocr_coverage"]["pages_needing_ocr"] == 0
    assert len(healthy_backend.calls) == 1
    assert healthy_backend.calls[0][1] == [2]
    assert len(lib_mac2.search("PageOneCachedToken101", engine="exact")["direct"]) == 1
    assert len(lib_mac2.search("PageTwoRecoveredToken202", engine="exact")["direct"]) == 1
    assert disk_guard.exact_build_needed(lib_mac2) is False


def test_unheaded_native_page_after_scanned_gap_preserves_section_unit_correction_and_selection(tmp_path, monkeypatch):
    """Unheaded native blocks after a scanned gap retain section_id, unit_id, edits, and selections after OCR."""
    _block_all_network(monkeypatch)
    root = tmp_path / "books"
    mixed_pdf = make_synthetic_scanned_pdf(
        root / "Unheaded Continuation" / "UnheadedGap.pdf",
        pages=[
            {"blank_image": True},
            {
                "text_lines": [
                    (72, 700, "Unheaded native paragraph continuing directly after a scanned opening page.", 11),
                    (72, 680, "Second unheaded native paragraph remaining in the same durable reading unit.", 11),
                ]
            },
        ],
        page_labels=[(0, {"/S": "/D", "/St": 1})],
    )

    # 1. Sync before OCR: Page 1 is unreadable; Page 2 creates a continuation section/unit.
    lib_before = Library(root, ocr_backend=UnavailableOcrBackend("Unavailable on Linux."))
    lib_before.sync(semantic=False)
    hits_before = lib_before.search("continuing directly after a scanned opening page", engine="exact")["direct"]
    assert len(hits_before) == 1
    pid_before = hits_before[0]["id"]
    wid = hits_before[0]["work_id"]
    read_before = lib_before.read(pid_before, context=0)
    sec_id_before = read_before["section"]["id"]
    block_id_before = next(b["id"] for b in read_before["blocks"] if "continuing directly" in b["text"])
    cont_node_before = next(n for n in lib_before.contents(wid)["nodes"] if n["id"] == sec_id_before)
    unit_id_before = cont_node_before["unit_id"]
    assert unit_id_before is not None

    # Record section title + attribution corrections AND a saved selection on that unit.
    lib_before.annotate(
        sec_id_before,
        {"field": "title", "value": "Verified Native Section", "status": "confirmed", "origin": "user", "evidence": "Check."},
    )
    lib_before.annotate(
        sec_id_before,
        {"field": "attribution", "value": "Clara Mercer", "status": "confirmed", "origin": "user", "evidence": "Check."},
    )
    sel = create_selection(
        lib_before,
        unit_id_before,
        [{"block_id": block_id_before, "start": 0, "end": 40}],
    )
    assert sel["available"] is True

    # 2. OCR later fills Page 1 (with an OCR heading + paragraph).
    ocr_backend = FakeLocalOcrBackend(
        {
            1: [
                OcrObservation("Opening Scanned Chapter", 0.95, 0.12, 0.86, 0.55, 0.030),
                OcrObservation("Recognized opening prose from page one scan.", 0.94, 0.12, 0.78, 0.65, 0.016),
            ]
        }
    )
    lib_after = Library(root, ocr_backend=ocr_backend)
    lib_after.sync(semantic=False)

    # Unheaded Page 2 native blocks MUST retain identical section_id, unit_id, block_id, passage_id, edits, and selection.
    hits_after = lib_after.search("continuing directly after a scanned opening page", engine="exact")["direct"]
    assert len(hits_after) == 1
    assert hits_after[0]["id"] == pid_before
    read_after = lib_after.read(pid_before, context=0)
    assert read_after["section"]["id"] == sec_id_before
    assert read_after["section"]["title"] == "Verified Native Section"
    assert read_after["section"]["attribution"] == "Clara Mercer"
    block_id_after = next(b["id"] for b in read_after["blocks"] if "continuing directly" in b["text"])
    assert block_id_after == block_id_before
    cont_node_after = next(n for n in lib_after.contents(wid)["nodes"] if n["id"] == sec_id_before)
    assert cont_node_after["unit_id"] == unit_id_before
    assert cont_node_after["title"] == "Verified Native Section"

    from book_library.unit_citations import selection as load_selection

    sel_after = load_selection(lib_after, sel["id"])
    assert sel_after["available"] is True
    assert sel_after["quotation"] == sel["quotation"]

    # Idempotent across a subsequent full rebuild.
    lib_after.sync(semantic=False, rebuild=True)
    sel_rebuilt = load_selection(lib_after, sel["id"])
    assert sel_rebuilt["available"] is True
    assert lib_after.read(pid_before, context=0)["section"]["id"] == sec_id_before

    # Fresh macOS import (no prior gap index) does NOT split unheaded native page 2 out of page 1's OCR section.
    fresh_root = tmp_path / "fresh-books"
    make_synthetic_scanned_pdf(
        fresh_root / "Fresh Mixed" / "FreshMixed.pdf",
        pages=[
            {"blank_image": True},
            {"text_lines": [(72, 700, "Fresh unheaded native continuation under chapter one.", 11)]},
        ],
    )
    lib_fresh = Library(fresh_root, ocr_backend=ocr_backend)
    lib_fresh.sync(semantic=False)
    fresh_wid = next(iter(lib_fresh._catalog()["works"]))
    fresh_titles = [n["title"] for n in lib_fresh.contents(fresh_wid)["nodes"]]
    assert "Opening Scanned Chapter" in fresh_titles
    assert not any("Continuation" in t for t in fresh_titles)

    # Fresh import with an unheaded page-2 paragraph matching a later heading-only divider on page 3
    # must NOT hijack the page-3 heading's section_id or curation edits across sync(rebuild=True).
    hijack_root = tmp_path / "hijack-books"
    make_synthetic_scanned_pdf(
        hijack_root / "Part Divider" / "PartDivider.pdf",
        pages=[
            {"blank_image": True},
            {
                "text_lines": [
                    (72, 620, "Section Overview", 11),
                    (72, 585, "Unheaded native prose on page two beneath a scanned cover.", 11),
                ]
            },
            {
                "text_lines": [
                    (72, 640, "Section Overview", 22),
                    (72, 600, "Chapter One", 16),
                    (72, 560, "Body text under the real page three heading.", 11),
                ]
            },
        ],
    )
    cover_backend = FakeLocalOcrBackend(
        {1: [OcrObservation("Scanned frontispiece inscription.", 0.94, 0.12, 0.80, 0.60, 0.016)]}
    )
    lib_hijack = Library(hijack_root, ocr_backend=cover_backend)
    lib_hijack.sync(semantic=False)
    h_wid = next(iter(lib_hijack._catalog()["works"]))
    part_node_before = next(n for n in lib_hijack.contents(h_wid)["nodes"] if n["title"] == "Section Overview")
    part_sid = part_node_before["id"]
    # Verify the page-3 heading-only divider actually recorded the exact same empty-following signature
    # as page 2's unheaded "Section Overview" paragraph, proving the collision is genuinely exercised.
    from book_library.storage import read_json, stable

    h_fid = next(iter(lib_hijack._catalog()["files"]))
    reg_rec = read_json(lib_hijack.state / "section-identities.json")["records"][part_sid]
    assert stable("section_signature", h_fid, "Section Overview", "") in reg_rec["signatures"]
    lib_hijack.annotate(
        part_sid,
        {
            "field": "title",
            "value": "Section Overview: Verified Heading",
            "status": "confirmed",
            "origin": "user",
            "evidence": "Verified page three heading.",
        },
    )
    lib_hijack.sync(semantic=False, rebuild=True)
    nodes_after_rebuild = lib_hijack.contents(h_wid)["nodes"]
    part_node_after = next(n for n in nodes_after_rebuild if n["id"] == part_sid)
    assert part_node_after["title"] == "Section Overview: Verified Heading"
    assert not any("Continuation" in n["title"] for n in nodes_after_rebuild)
    # Page 2's unheaded paragraph remains inside Front matter (NOT owning part_sid).
    p2_hit = lib_hijack.search("Unheaded native prose on page two", engine="exact")["direct"][0]
    p2_read = lib_hijack.read(p2_hit["id"], context=0)
    assert p2_read["section"]["id"] != part_sid
    assert p2_read["section"]["title"] == "Front matter"


def test_mixed_passage_ocr_warning_preserved_under_forbid_reading_and_zero_budget(tmp_path, monkeypatch):
    """Mixed-passage low-confidence OCR warning matches _STATIC_CITATION_WARNINGS_EXACT and survives zero budget."""
    _block_all_network(monkeypatch)
    root = tmp_path / "books"
    scan_pdf = make_synthetic_scanned_pdf(
        root / "SMU Segmented Scan" / "SegmentedScan.pdf",
        pages=[{"blank_image": True}],
        page_labels=[(0, {"/S": "/D", "/St": 10})],
    )
    backend = FakeLocalOcrBackend(
        {
            1: [
                OcrObservation("First block of archival quotation with clear type.", 0.95, 0.12, 0.80, 0.65, 0.016),
                OcrObservation("Second block with faded marginal commentary.", 0.52, 0.12, 0.72, 0.65, 0.016),
            ]
        }
    )
    lib = Library(root, ocr_backend=backend)
    job = lib.intake(
        scan_pdf.parent,
        context={"provider": "smu_libraries", "metadata": {"title": "Segmented Scan"}},
    )
    _drain_intake(lib)
    work_id = lib.intake_status(job["id"])["work_ids"][0]
    hit = lib.search("faded marginal commentary", engine="exact")["direct"][0]
    pid = hit["id"]
    raw_read = lib.read(pid, context=0)
    block_ids = [b["id"] for b in raw_read["blocks"] if b["text"].strip()]
    assert len(block_ids) == 2

    # Annotate two distinct segments so cite_passage returns a mixed component citation with OCR warning.
    lib.annotate(
        pid,
        {
            "field": "segments",
            "value": [
                {
                    "first_block_id": block_ids[0],
                    "last_block_id": block_ids[0],
                    "text_type": "commentary",
                    "attribution": "Author One",
                    "bibliography": {},
                    "notes": "Private curated note one.",
                },
                {
                    "first_block_id": block_ids[1],
                    "last_block_id": block_ids[1],
                    "text_type": "commentary",
                    "attribution": "Author Two",
                    "bibliography": {},
                    "notes": "Private curated note two.",
                },
            ],
            "status": "confirmed",
            "origin": "user",
            "evidence": "Synthetic multi-contributor split.",
        },
    )
    raw_cite = lib.cite(pid, _include_warning_provenance=True)
    expected_mixed_warning = (
        "One or more components in this passage contain low-confidence OCR text; "
        "verify exact wording against the original scanned PDF."
    )
    assert expected_mixed_warning in raw_cite["warnings"]

    from book_library.agent_checkpoint import AgentCheckpoint
    from book_library.work_records import Actor

    assert AgentCheckpoint._is_static_citation_warning(expected_mixed_warning)
    cp = AgentCheckpoint(lib, actor=Actor.agent("TestAgent"), project=None)
    policy = cp.resolve_source_policy(work_id)
    bounded_cite = cp.apply_cite_bounds(raw_cite, policy, max_chars_override=0, max_blocks_override=0)
    assert expected_mixed_warning in bounded_cite["warnings"]

    cp.effective_restrictions["forbid_reading"] = True
    preview_out = cp.apply_correction_preview_bounds(
        {"changes": [], "citation": {"warnings": [expected_mixed_warning, "Arbitrary user note prose."]}},
        target_id=pid,
    )
    assert preview_out["citation"]["warnings"] == [expected_mixed_warning]


def test_mixed_native_and_ocr_partial_intake_emits_mixed_explanation(tmp_path, monkeypatch):
    """A mixed native + OCR + unrecognized-scan PDF emits the mixed text-layer-and-OCR partial_ocr explanation."""
    _block_all_network(monkeypatch)
    root = tmp_path / "books"
    mixed_partial_pdf = make_synthetic_scanned_pdf(
        root / "Mixed Partial Scan" / "MixedPartial.pdf",
        pages=[
            {"text_lines": [(72, 700, "Native page one text layer.", 11)]},
            {"blank_image": True},
            {"blank_image": True},
        ],
    )
    backend = FakeLocalOcrBackend(
        {
            2: [OcrObservation("Page two recognized via OCR.", 0.94, 0.12, 0.80, 0.60, 0.016)],
            3: [],
        }
    )
    lib = Library(root, ocr_backend=backend)
    job = lib.intake(
        mixed_partial_pdf.parent,
        context={"provider": "local", "metadata": {"title": "Mixed Partial Scan"}},
        ai_permission="local-only",
        local_only=True,
    )
    _drain_intake(lib)
    status = lib.intake_status(job["id"])
    assert status["status"] == "needs_attention"
    assert status["reason_code"] == "partial_ocr"
    assert status["ocr_coverage"]["pages_with_native_text"] == 1
    assert status["ocr_coverage"]["pages_recognized"] == 1
    assert status["ocr_coverage"]["pages_needing_ocr"] == 1
    assert "text-layer and ocr-recognized pages were indexed" in status["reason"].lower()
