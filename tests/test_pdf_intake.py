"""Synthetic PDF text-layer intake, layout order, page evidence, and AI permission tests.

Every fixture in this module is generated programmatically with invented prose.
No real books, private records, or external network providers are used.
"""
from __future__ import annotations

import builtins
import copy
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import sys

from fastapi.testclient import TestClient
import numpy as np
import pypdf
from pypdf import PdfWriter
from pypdf.errors import LimitReachedError, PageSizeNotDefinedError, ParseError, XmpDocumentError
from pypdf.generic import (
    ArrayObject,
    DecodedStreamObject,
    DictionaryObject,
    IndirectObject,
    NameObject,
    NullObject,
    NumberObject,
    TextStringObject,
)
import pytest

from book_library import ai_permissions, cli, intake, pdf_extract, review_ai, semantic, semantic_library, service
from book_library.ai_permissions import (
    ExternalAIProhibitedError,
    PermissionConfirmationRequiredError,
    PermissionRequiredError,
)
from book_library.citations import cite_passage, validate_locator
from book_library.extract import ExtractionError, extract_file
from book_library.service import Library
from book_library.unit_citations import cite_selection, cite_unit, create_selection
from book_library.web import create_app


def _pdf_escape(text: str) -> bytes:
    escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    return escaped.encode("latin-1", errors="replace")


def _text_block(
    lines: list[tuple[float, float, str, float, str]],
) -> bytes:
    """Build separate BT...ET PDF operators for positioned text lines.

    Each tuple is ``(x, y, text, font_size, font_ref)`` where ``font_ref`` is
    ``/F1`` (Helvetica) or ``/F2`` (Helvetica-Bold).
    """
    parts: list[bytes] = []
    for x, y, text, size, font_ref in lines:
        parts.append(
            f"BT {font_ref} {size:.1f} Tf {x:.1f} {y:.1f} Td (".encode("ascii")
            + _pdf_escape(text)
            + b") Tj ET\n"
        )
    return b"".join(parts)


def make_synthetic_pdf(
    path: Path,
    pages: list[dict],
    *,
    page_labels: list[tuple[int, dict]] | None = None,
    hierarchical_page_labels: bool = False,
    outlines: list[tuple[str, int, list[tuple[str, int]] | None]] | None = None,
    metadata: dict[str, str] | None = None,
    encrypt_password: str | None = None,
) -> Path:
    """Generate a synthetic PDF file in ``path`` using only invented content."""
    path.parent.mkdir(parents=True, exist_ok=True)
    writer = PdfWriter()

    font_regular = writer._add_object(
        DictionaryObject({
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        })
    )
    font_bold = writer._add_object(
        DictionaryObject({
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica-Bold"),
        })
    )

    for spec in pages:
        width = spec.get("width", 612)
        height = spec.get("height", 792)
        page = writer.add_blank_page(width=width, height=height)
        if spec.get("cropbox"):
            page[NameObject("/CropBox")] = ArrayObject(
                [NumberObject(coord) for coord in spec["cropbox"]]
            )
        if spec.get("rotate"):
            page[NameObject("/Rotate")] = NumberObject(int(spec["rotate"]))

        resources = DictionaryObject({
            NameObject("/Font"): DictionaryObject({
                NameObject("/F1"): font_regular,
                NameObject("/F2"): font_bold,
            })
        })
        stream_parts: list[bytes] = []
        if spec.get("image_xobject"):
            # Minimal 1x1 RGB image XObject (never decoded by text extractor).
            img = DecodedStreamObject()
            img.update({
                NameObject("/Type"): NameObject("/XObject"),
                NameObject("/Subtype"): NameObject("/Image"),
                NameObject("/Width"): NumberObject(1),
                NameObject("/Height"): NumberObject(1),
                NameObject("/ColorSpace"): NameObject("/DeviceRGB"),
                NameObject("/BitsPerComponent"): NumberObject(8),
            })
            img.set_data(b"\xff\x00\x00")
            img_ref = writer._add_object(img)
            resources[NameObject("/XObject")] = DictionaryObject({
                NameObject("/Im0"): img_ref,
            })
            stream_parts.append(b"q 400 0 0 600 100 100 cm /Im0 Do Q\n")
        if spec.get("lines"):
            stream_parts.append(_text_block(spec["lines"]))
        if spec.get("raw_stream"):
            stream_parts.append(spec["raw_stream"])

        page[NameObject("/Resources")] = resources
        if stream_parts:
            stream = DecodedStreamObject()
            stream.set_data(b"".join(stream_parts))
            page[NameObject("/Contents")] = writer._add_object(stream)

    if page_labels is not None:
        if hierarchical_page_labels and len(page_labels) >= 2:
            kids = ArrayObject()
            for start_idx, label_spec in page_labels:
                entry = DictionaryObject()
                for k, v in label_spec.items():
                    if k == "/S":
                        entry[NameObject(k)] = NameObject(v)
                    elif k == "/P":
                        entry[NameObject(k)] = TextStringObject(v)
                    elif k == "/St":
                        entry[NameObject(k)] = NumberObject(int(v))
                kid = DictionaryObject({
                    NameObject("/Nums"): ArrayObject([NumberObject(start_idx), entry])
                })
                kids.append(writer._add_object(kid))
            writer._root_object[NameObject("/PageLabels")] = writer._add_object(
                DictionaryObject({NameObject("/Kids"): kids})
            )
        else:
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

    if outlines:
        for title, page_idx, children in outlines:
            parent = writer.add_outline_item(title, page_idx)
            for child_title, child_page in (children or []):
                writer.add_outline_item(child_title, child_page, parent=parent)

    if metadata:
        writer.add_metadata(metadata)

    if encrypt_password is not None:
        writer.encrypt(encrypt_password, algorithm="RC4-128")

    with path.open("wb") as out:
        writer.write(out)
    return path


def _drain_intake(lib: Library, limit: int = 20) -> None:
    for _ in range(limit):
        if not intake.run_next(lib):
            break


def _accept_budget(lib: Library) -> None:
    from book_library import public_config
    public_config.accept_budget(
        lib,
        timezone="UTC",
        approval_evidence="Synthetic test explicitly accepts spending limits.",
    )


def test_single_column_pdf_with_page_labels_and_outlines(tmp_path):
    pdf_path = make_synthetic_pdf(
        tmp_path / "Lanterns.pdf",
        pages=[
            {
                "lines": [
                    (72, 710, "Preface", 18, "/F2"),
                    (72, 670, "Quiet lanterns illuminate the orchard bridge", 11, "/F1"),
                    (72, 655, "along the autumn river.", 11, "/F1"),
                ]
            },
            {
                "lines": [
                    (72, 710, "Chapter One: Meadow Lamps", 18, "/F2"),
                    (72, 670, "Travelers noted careful inter-", 11, "/F1"),
                    (72, 655, "pretation of the willow maps.", 11, "/F1"),
                    (72, 610, "A second paragraph describes cedar benches", 11, "/F1"),
                    (72, 595, "beside the stone kiln.", 11, "/F1"),
                ]
            },
            {
                "lines": [
                    (72, 710, "Section One: Kiln Notes", 14, "/F2"),
                    (72, 675, "Copper vessels cooled overnight in the yard.", 11, "/F1"),
                ]
            },
        ],
        page_labels=[
            (0, {"/S": "/r", "/St": 9}),
            (1, {"/S": "/D", "/St": 41}),
        ],
        outlines=[
            ("Preface", 0, None),
            ("Chapter One: Meadow Lamps", 1, [("Section One: Kiln Notes", 2)]),
        ],
        metadata={"/Title": "Lanterns Along the Bridge", "/Author": "Elena Vance"},
    )
    before = hashlib.sha256(pdf_path.read_bytes()).digest()

    result = extract_file(pdf_path)

    assert hashlib.sha256(pdf_path.read_bytes()).digest() == before
    assert set(result) == {"metadata", "blocks", "warnings", "images"}
    assert result["metadata"]["format"] == "pdf"
    assert result["metadata"]["identity_verified"] is False
    assert result["metadata"]["title"] == "Lanterns Along the Bridge"

    pdf_meta = result["metadata"]["pdf"]
    assert pdf_meta["page_count"] == 3
    assert pdf_meta["has_page_labels_tree"] is True
    assert pdf_meta["text_layer_status"] == "present"
    assert pdf_meta["needs_ocr"] is False
    assert [p["pdf_page"] for p in pdf_meta["page_map"]] == [1, 2, 3]
    assert [p["pdf_page_label"] for p in pdf_meta["page_map"]] == ["ix", "41", "42"]

    text_blocks = [b for b in result["blocks"] if b["kind"] != "pagebreak"]
    # Never populate EPUB locator.page on PDF blocks.
    assert all("page" not in b["locator"] for b in result["blocks"])
    assert [b["text"] for b in text_blocks] == [
        "Preface",
        "Quiet lanterns illuminate the orchard bridge along the autumn river.",
        "Chapter One: Meadow Lamps",
        "Travelers noted careful inter-pretation of the willow maps.",
        "A second paragraph describes cedar benches beside the stone kiln.",
        "Section One: Kiln Notes",
        "Copper vessels cooled overnight in the yard.",
    ]

    # Outline headings carry confirmed outline evidence and hierarchy.
    preface, _, chap1, para1, _, sec1, sec1_para = text_blocks
    assert preface["kind"] == "heading" and preface["level"] == 1
    assert preface["heading_evidence"]["origin"] == "pdf_outline"
    assert chap1["kind"] == "heading" and chap1["level"] == 1
    assert sec1["kind"] == "heading" and sec1["level"] == 2
    assert sec1_para["heading_path"] == ["Chapter One: Meadow Lamps", "Section One: Kiln Notes"]

    # Page evidence is pending verification and distinct from PDF page indices.
    assert preface["locator"]["pdf_page"] == 1
    assert preface["locator"]["printed_page_evidence"] == {
        "label": "ix",
        "source": "pdf_page_labels",
        "status": "pending_verification",
        "pdf_page": 1,
    }
    assert para1["locator"]["pdf_page"] == 2
    assert para1["locator"]["printed_page_evidence"]["label"] == "41"
    assert sec1_para["locator"]["pdf_page"] == 3
    assert sec1_para["locator"]["printed_page_evidence"]["label"] == "42"


def test_two_column_pdf_reading_order_separate_and_interleaved(tmp_path):
    # Page 1: full-width title above two columns drawn in separate BT blocks (interleaved vertically).
    # Page 2: two columns drawn inside a single BT block using horizontal Td jumps.
    interleaved_stream = (
        b"BT /F1 11 Tf 54 680 Td (Left alpha line one.) Tj 270 0 Td (Right gamma line one.) Tj ET\n"
        b"BT /F1 11 Tf 54 664 Td (Left alpha line two.) Tj 270 0 Td (Right gamma line two.) Tj ET\n"
        b"BT /F1 11 Tf 54 648 Td (Left alpha line three.) Tj 270 0 Td (Right gamma line three.) Tj ET\n"
    )
    pdf_path = make_synthetic_pdf(
        tmp_path / "TwoColumnJournal.pdf",
        pages=[
            {
                "lines": [
                    (72, 725, "Orchard Architecture Across Two Valleys", 18, "/F2"),
                    # Interleaved emission order: right-top emitted before left-bottom.
                    (54, 670, "Left column opening sentence", 10.5, "/F1"),
                    (324, 670, "Right column opening sentence", 10.5, "/F1"),
                    (54, 655, "continues smoothly downward", 10.5, "/F1"),
                    (324, 655, "follows after the left column", 10.5, "/F1"),
                    (54, 640, "until the left column ends.", 10.5, "/F1"),
                    (324, 640, "finishing the right column.", 10.5, "/F1"),
                ]
            },
            {
                "raw_stream": interleaved_stream,
            },
        ],
        page_labels=[(0, {"/S": "/D", "/St": 108})],
    )

    result = extract_file(pdf_path)
    pdf_meta = result["metadata"]["pdf"]
    assert [p["column_count"] for p in pdf_meta["page_map"]] == [2, 2]

    page1_blocks = [
        b for b in result["blocks"]
        if b["kind"] != "pagebreak" and b["locator"]["pdf_page"] == 1
    ]
    assert [b["text"] for b in page1_blocks] == [
        "Orchard Architecture Across Two Valleys",
        "Left column opening sentence continues smoothly downward until the left column ends.",
        "Right column opening sentence follows after the left column finishing the right column.",
    ]
    assert page1_blocks[0]["kind"] == "heading"
    assert page1_blocks[0]["heading_evidence"]["origin"] == "pdf_typography"
    assert page1_blocks[0]["heading_evidence"]["status"] == "provisional"
    assert "column" not in page1_blocks[0]["locator"]
    assert page1_blocks[1]["locator"]["column"] == 1
    assert page1_blocks[2]["locator"]["column"] == 2

    page2_blocks = [
        b for b in result["blocks"]
        if b["kind"] != "pagebreak" and b["locator"]["pdf_page"] == 2
    ]
    assert [b["text"] for b in page2_blocks] == [
        "Left alpha line one. Left alpha line two. Left alpha line three.",
        "Right gamma line one. Right gamma line two. Right gamma line three.",
    ]
    assert [b["locator"]["column"] for b in page2_blocks] == [1, 2]


def test_pdf_without_page_labels_detects_folios_and_ignores_copyright_year(tmp_path):
    pdf_path = make_synthetic_pdf(
        tmp_path / "FolioBook.pdf",
        pages=[
            {
                "lines": [
                    (72, 748, "MEADOW BRIDGES", 9.5, "/F1"),
                    (72, 680, "First folio page prose about woven baskets.", 11, "/F1"),
                    (300, 42, "73", 10, "/F1"),
                ]
            },
            {
                "lines": [
                    (72, 748, "MEADOW BRIDGES", 9.5, "/F1"),
                    (520, 748, "74", 9.5, "/F1"),
                    (72, 680, "Second folio page prose about river reeds.", 11, "/F1"),
                ]
            },
            {
                "lines": [
                    (72, 748, "MEADOW BRIDGES", 9.5, "/F1"),
                    (72, 680, "Colophon note without a printed page number.", 11, "/F1"),
                    (290, 42, "2024", 9.5, "/F1"),
                ]
            },
        ],
    )

    result = extract_file(pdf_path)
    pdf_meta = result["metadata"]["pdf"]
    assert pdf_meta["has_page_labels_tree"] is False
    assert [p["detected_folio"] for p in pdf_meta["page_map"]] == ["73", "74", None]

    text_blocks = [b for b in result["blocks"] if b["kind"] != "pagebreak"]
    joined = " ".join(b["text"] for b in text_blocks)
    # Repeated running headers and detected folios do not pollute body prose.
    assert "MEADOW BRIDGES" not in joined
    assert [b["text"] for b in text_blocks[:2]] == [
        "First folio page prose about woven baskets.",
        "Second folio page prose about river reeds.",
    ]
    assert text_blocks[0]["locator"]["pdf_page"] == 1
    assert text_blocks[0]["locator"]["printed_page_evidence"] == {
        "label": "73",
        "source": "printed_folio",
        "folio_position": "bottom",
        "status": "pending_verification",
        "pdf_page": 1,
    }
    assert text_blocks[1]["locator"]["pdf_page"] == 2
    assert text_blocks[1]["locator"]["printed_page_evidence"] == {
        "label": "74",
        "source": "printed_folio",
        "folio_position": "top",
        "status": "pending_verification",
        "pdf_page": 2,
    }
    # Bare 2024 year in bottom margin is NOT mistaken for page 2024.
    page3_blocks = [b for b in text_blocks if b["locator"]["pdf_page"] == 3]
    assert all("printed_page_evidence" not in b["locator"] for b in page3_blocks)


def test_hierarchical_page_labels_conflict_rotation_and_error_guards(tmp_path):
    # Hierarchical /Kids /PageLabels with unnumbered cover, offset decimal, and folio conflict.
    kids_pdf = make_synthetic_pdf(
        tmp_path / "Hierarchical.pdf",
        pages=[
            {"lines": [(72, 680, "Cover title of an invented monograph.", 14, "/F2")]},
            {
                "lines": [
                    (72, 680, "Body prose where page label and folio disagree.", 11, "/F1"),
                    (300, 40, "105", 10, "/F1"),
                ]
            },
        ],
        page_labels=[
            (0, {}),
            (1, {"/S": "/D", "/St": 101}),
        ],
        hierarchical_page_labels=True,
    )
    res = extract_file(kids_pdf)
    assert res["metadata"]["pdf"]["has_page_labels_tree"] is True
    assert res["metadata"]["pdf"]["page_map"][0]["printed_page_evidence"] is None
    ev = res["metadata"]["pdf"]["page_map"][1]["printed_page_evidence"]
    assert ev["label"] == "101"
    assert ev["conflict"] is True
    assert ev["pdf_page_label"] == "101"
    assert ev["detected_folio"] == "105"
    assert any("conflicting page evidence" in w for w in res["warnings"])

    # Rotated 90-degree page keeps upright top-to-bottom reading order.
    # For /Rotate 90, visual y = right - x, so smaller x appears higher on the rotated page.
    rotated_pdf = make_synthetic_pdf(
        tmp_path / "Rotated.pdf",
        pages=[
            {
                "rotate": 90,
                "lines": [
                    (200, 100, "Second line on rotated sheet.", 11, "/F1"),
                    (100, 100, "First line on rotated sheet.", 11, "/F1"),
                ],
            }
        ],
    )
    rot_res = extract_file(rotated_pdf)
    rot_texts = [b["text"] for b in rot_res["blocks"] if b["kind"] != "pagebreak"]
    assert rot_texts[0].startswith("First line on rotated sheet.")
    assert "Second line on rotated sheet." in " ".join(rot_texts)
    assert rot_texts[0].index("First") == 0

    # Encrypted PDFs are refused honestly (no DRM removal).
    encrypted_pdf = make_synthetic_pdf(
        tmp_path / "Encrypted.pdf",
        pages=[{"lines": [(72, 700, "Locked prose.", 11, "/F1")]}],
        encrypt_password="secret",
    )
    with pytest.raises(ExtractionError, match="Encrypted"):
        extract_file(encrypted_pdf)

    # Corrupt non-PDF bytes with .pdf suffix raise ExtractionError.
    corrupt = tmp_path / "NotReally.pdf"
    corrupt.write_bytes(b"definitely not a pdf document")
    with pytest.raises(ExtractionError, match="PDF"):
        extract_file(corrupt)


def test_pdf_citations_keep_page_evidence_pending_and_never_use_pdf_index(tmp_path):
    root = tmp_path / "books"
    # Book 1: PDF with explicit /PageLabels (41-42 on PDF pages 1-2).
    labelled_pdf = make_synthetic_pdf(
        root / "Labelled Study" / "LabelledStudy.pdf",
        pages=[
            {
                "lines": [
                    (72, 720, "Chapter One: Cedar Looms", 18, "/F2"),
                    (72, 675, "Cedar looms hummed softly in the northern courtyard.", 11, "/F1"),
                ]
            },
            {
                "lines": [
                    (72, 700, "Weavers sorted flax bundles before dusk fell.", 11, "/F1"),
                ]
            },
        ],
        page_labels=[(0, {"/S": "/D", "/St": 41})],
        outlines=[("Chapter One: Cedar Looms", 0, None)],
    )
    # Book 2: PDF with NO /PageLabels and NO folios (PDF pages 1-3).
    unlabelled_pdf = make_synthetic_pdf(
        root / "Unlabelled Essay" / "UnlabelledEssay.pdf",
        pages=[
            {
                "lines": [
                    (72, 720, "Opening Notes", 18, "/F2"),
                    (72, 675, "Unlabelled stone steps lead toward the reservoir.", 11, "/F1"),
                ]
            },
            {
                "lines": [
                    (72, 700, "Amber pebbles shimmered beneath clear creek water.", 11, "/F1"),
                ]
            },
        ],
        outlines=[("Opening Notes", 0, None)],
    )
    # Book 3: Unlabelled PDF with no headings at all (falls back to unavailable locator).
    bare_pdf = make_synthetic_pdf(
        root / "Bare Fragment" / "BareFragment.pdf",
        pages=[
            {"lines": [(72, 700, "Cobalt tiles lined the quiet vestibule floor.", 11, "/F1")]},
            {"lines": [(72, 700, "Bronze latches fastened the garden gate.", 11, "/F1")]},
        ],
    )
    # Book 4: Folio-only PDF (no /PageLabels dictionary).
    folio_pdf = make_synthetic_pdf(
        root / "Folio Article" / "FolioArticle.pdf",
        pages=[
            {
                "lines": [
                    (72, 720, "River Craft", 18, "/F2"),
                    (72, 675, "Willow ferries crossed the marsh at sunrise.", 11, "/F1"),
                    (300, 42, "88", 10, "/F1"),
                ]
            }
        ],
        outlines=[("River Craft", 0, None)],
    )

    lib = Library(root)
    for pdf_file, title in (
        (labelled_pdf, "Labelled Study"),
        (unlabelled_pdf, "Unlabelled Essay"),
        (bare_pdf, "Bare Fragment"),
        (folio_pdf, "Folio Article"),
    ):
        lib.intake(
            pdf_file.parent,
            context={"provider": "local", "metadata": {"title": title}},
            ai_permission="local-only",
            ai_permission_reason="Synthetic fixture kept local.",
            local_only=True,
        )
    _drain_intake(lib)

    # 1. Labelled PDF: page evidence 41-42 is pending verification and distinct from PDF pages 1-2.
    hit = lib.search("cedar looms", engine="exact")["direct"][0]
    assert "printed page 41 (pending verification; PDF page 1)" in hit["location"]
    citation = cite_passage(lib, hit["id"])
    assert citation["locator"]["type"] == "page"
    assert citation["locator"]["value"] == "41–42"
    assert citation["locator"]["verified"] is False
    assert citation["locator"]["status"] == "pending_verification"
    assert citation["locator"]["origin"] == "pdf_page_labels"
    assert citation["locator"]["pdf_pages"] == [1, 2]
    assert "locator" in citation["review_fields"]
    assert citation["needs_review"] is True
    assert citation["ready"] is False
    assert "41–42, PDF." in citation["full_note"]
    assert any("pending verification" in w.lower() for w in citation["warnings"])

    # Reading unit & selection citations preserve pending-verification page evidence.
    outline = lib.contents(hit["work_id"])
    unit_id = outline["nodes"][0]["unit_id"]
    unit_view = lib.read_unit(unit_id)
    unit_cite = cite_unit(lib, unit_id)
    assert unit_cite["locator"]["value"] == "41–42"
    assert unit_cite["locator"]["verified"] is False
    assert unit_cite["locator"]["status"] == "pending_verification"
    assert unit_cite["locator"]["origin"] == "pdf_page_labels"
    assert any("pending verification" in w.lower() for w in unit_cite["warnings"])

    page2_block = next(b for b in unit_view["blocks"] if "flax bundles" in b["text"])
    sel = create_selection(lib, unit_id, [{"block_id": page2_block["id"], "start": 0, "end": 28}])
    sel_cite = cite_selection(lib, sel["id"])
    assert sel_cite["locator"]["value"] == "42"
    assert sel_cite["locator"]["pdf_pages"] == [2]
    assert sel_cite["locator"]["verified"] is False
    assert sel_cite["locator"]["status"] == "pending_verification"

    # 2. Folio-only PDF: detected folio 88 is pending verification (never PDF page 1).
    folio_hit = lib.search("willow ferries", engine="exact")["direct"][0]
    folio_cite = cite_passage(lib, folio_hit["id"])
    assert folio_cite["locator"]["type"] == "page"
    assert folio_cite["locator"]["value"] == "88"
    assert folio_cite["locator"]["origin"] == "pdf_printed_folio"
    assert folio_cite["locator"]["verified"] is False
    assert folio_cite["locator"]["status"] == "pending_verification"
    assert folio_cite["locator"]["pdf_pages"] == [1]

    # 3. Unlabelled PDF with section heading: NEVER presents PDF page 1 or 2 as a printed page.
    unlabelled_hit = lib.search("amber pebbles", engine="exact")["direct"][0]
    assert "PDF page 1" in unlabelled_hit["location"] or "PDF page 2" in unlabelled_hit["location"]
    assert "printed page" not in unlabelled_hit["location"]
    unlabelled_cite = cite_passage(lib, unlabelled_hit["id"])
    assert unlabelled_cite["locator"]["type"] == "section"
    assert unlabelled_cite["locator"]["value"] == "Opening Notes"
    assert unlabelled_cite["locator"]["verified"] is False
    assert "PDF page indices are not printed pages" in " ".join(unlabelled_cite["warnings"])
    assert ", 1," not in unlabelled_cite["full_note"]
    assert ", 2," not in unlabelled_cite["full_note"]
    assert "1–2" not in unlabelled_cite["full_note"]

    unlabelled_unit_id = lib.contents(unlabelled_hit["work_id"])["nodes"][0]["unit_id"]
    unlabelled_unit_cite = cite_unit(lib, unlabelled_unit_id)
    assert unlabelled_unit_cite["locator"]["type"] == "section"
    assert "1–2" not in unlabelled_unit_cite["full_note"]

    # 4. Bare unlabelled PDF without headings: unavailable locator, never PDF page 1/2.
    bare_hit = lib.search("cobalt tiles", engine="exact")["direct"][0]
    bare_cite = cite_passage(lib, bare_hit["id"])
    assert bare_cite["locator"]["type"] is None
    assert bare_cite["locator"]["value"] is None
    assert bare_cite["locator"]["display"] == ""
    assert "locator" in bare_cite["missing_fields"]
    assert "PDF page indices" in " ".join(bare_cite["warnings"])

    # 5. Manual locator validation rejects raw PDF page index strings as printed pages.
    with pytest.raises(ValueError, match="PDF page indices"):
        validate_locator({"type": "page", "value": "PDF page 2", "verified": True, "evidence": "PDF viewer"})


def test_image_only_and_partial_scan_pdfs_reported_as_needs_ocr(tmp_path):
    root = tmp_path / "books"
    scan_pdf = make_synthetic_pdf(
        root / "Scanned Book" / "ScannedBook.pdf",
        pages=[
            {"image_xobject": True},
            {"image_xobject": True},
        ],
    )
    partial_pdf = make_synthetic_pdf(
        root / "Partial Scan" / "PartialScan.pdf",
        pages=[
            {"lines": [(72, 700, "Readable first page about limestone arches.", 11, "/F1")]},
            {"image_xobject": True},
        ],
    )

    # Direct extraction diagnostics.
    scan_ext = extract_file(scan_pdf)
    assert scan_ext["blocks"] == []
    assert scan_ext["metadata"]["pdf"]["text_layer_status"] == "missing_needs_ocr"
    assert scan_ext["metadata"]["pdf"]["needs_ocr"] is True
    assert scan_ext["metadata"]["pdf"]["image_only_pages"] == [1, 2]
    assert any("require OCR" in w for w in scan_ext["warnings"])

    partial_ext = extract_file(partial_pdf)
    assert partial_ext["metadata"]["pdf"]["text_layer_status"] == "partial"
    assert partial_ext["metadata"]["pdf"]["needs_ocr"] is True
    assert partial_ext["metadata"]["pdf"]["image_only_pages"] == [2]

    lib = Library(root)
    scan_job = lib.intake(
        scan_pdf.parent,
        context={"provider": "interlibrary_loan", "metadata": {"title": "Scanned Book"}},
        local_only=True,
    )
    partial_job = lib.intake(
        partial_pdf.parent,
        context={"provider": "interlibrary_loan", "metadata": {"title": "Partial Scan"}},
        local_only=True,
    )
    _drain_intake(lib)

    # Image-only PDF does NOT silently succeed as complete/ready.
    scan_status = lib.intake_status(scan_job["id"])
    assert scan_status["status"] == "needs_attention"
    assert scan_status["reason_code"] == "needs_ocr"
    assert scan_status["readiness"]["text"] == "needs_ocr"
    assert scan_status["needs_ocr"] is True
    assert scan_status["ocr_report"][0]["image_only_pages"] == [1, 2]

    # Resuming an unchanged image-only PDF re-checks honestly instead of flipping to complete.
    lib.resume_intake(scan_job["id"])
    _drain_intake(lib)
    scan_status_after = lib.intake_status(scan_job["id"])
    assert scan_status_after["status"] == "needs_attention"
    assert scan_status_after["reason_code"] == "needs_ocr"
    assert scan_status_after["readiness"]["text"] == "needs_ocr"

    # Library status reports image-only PDFs under needs_ocr_files without spurious freshness drift.
    lib_status = lib.status()
    assert len(lib_status["needs_ocr_files"]) == 1
    assert lib_status["needs_ocr_files"][0]["path"] == str(scan_pdf.resolve())
    assert lib_status["freshness"]["fresh"] is True

    # Partial scan PDF indexes its text-layer page while surfacing needs_attention / partial_ocr.
    partial_status = lib.intake_status(partial_job["id"])
    assert partial_status["status"] == "needs_attention"
    assert partial_status["reason_code"] == "partial_ocr"
    assert partial_status["readiness"]["text"] == "partial"
    assert partial_status["ocr_report"][0]["image_only_pages"] == [2]
    hits = lib.search("limestone arches", engine="exact")["direct"]
    assert len(hits) == 1

    # Web UI surfaces clear OCR status label on the intake page and hides review action.
    app = create_app(lib, enable_intake_worker=False)
    client = TestClient(app, base_url="http://127.0.0.1:18765")
    resp = client.get(f"/api/ui/intake/{scan_job['id']}")
    assert resp.status_code == 200
    payload = resp.json()["data"]
    assert payload["job"]["text_label"] == "Needs OCR (image-only PDF)"
    assert payload["job"]["status_label"] == "Needs your attention"
    assert payload["can_request_review"] is False

    # Even if an image-only PDF is marked external-allowed, review_intake refuses cleanly.
    open_scan_pdf = make_synthetic_pdf(
        root / "Open Scan" / "OpenScan.pdf",
        pages=[{"image_xobject": True}],
    )
    open_scan_job = lib.intake(
        open_scan_pdf.parent,
        context={"provider": "local", "metadata": {"title": "Open Scan"}},
        ai_permission="external-allowed",
        local_only=True,
    )
    _drain_intake(lib)
    with pytest.raises(ValueError, match="requires OCR"):
        lib.review_intake(open_scan_job["id"])
    resp_open_scan = client.get(f"/api/ui/intake/{open_scan_job['id']}")
    assert resp_open_scan.status_code == 200
    assert resp_open_scan.json()["data"]["can_request_review"] is False


def test_smu_pdf_defaults_local_only_and_never_reaches_external_provider(tmp_path, monkeypatch):
    root = tmp_path / "books"
    smu_pdf = make_synthetic_pdf(
        root / "SMU Reading" / "SMUReading.pdf",
        pages=[
            {
                "lines": [
                    (72, 720, "Chapter One: Limestone Wells", 18, "/F2"),
                    (72, 675, "SMU_PRIVATE_SYNTHETIC_TOKEN_7741 Limestone wells stored rain.", 11, "/F1"),
                ]
            }
        ],
        page_labels=[(0, {"/S": "/D", "/St": 12})],
        outlines=[("Chapter One: Limestone Wells", 0, None)],
    )
    ill_pdf = make_synthetic_pdf(
        root / "ILL Scan" / "ILLScan.pdf",
        pages=[{"lines": [(72, 700, "Interlibrary scan about pine lanterns.", 11, "/F1")]}],
    )
    hathi_pdf = make_synthetic_pdf(
        root / "Hathi Volume" / "HathiVolume.pdf",
        pages=[{"lines": [(72, 700, "HathiTrust text layer about harbor bells.", 11, "/F1")]}],
    )
    open_pdf = make_synthetic_pdf(
        root / "Personal Essay" / "PersonalEssay.pdf",
        pages=[
            {
                "lines": [
                    (72, 720, "Personal Notes", 18, "/F2"),
                    (72, 675, "OPEN_ALLOWED_TOKEN_8822 Personal essay on orchard timber.", 11, "/F1"),
                ]
            }
        ],
    )

    lib = Library(root)
    # 1. SMU Libraries / ILL / HathiTrust PDFs infer local-only automatically with no --ai-permission.
    smu_job = lib.intake(
        smu_pdf.parent,
        context={
            "provider": "smu_libraries",
            "source_label": "SMU Bridwell Library course reading",
            "metadata": {"title": "SMU Reading", "source_url": "https://smu.illiad.oclc.org/request/42"},
        },
    )
    assert smu_job["ai_processing_permission"]["is_local_only"] is True
    assert smu_job["ai_processing_permission"]["origin"] == "institutional_license"

    ill_job = lib.intake(
        ill_pdf.parent,
        context={"provider": "local", "source_label": "SMU Perkins interlibrary loan"},
    )
    assert ill_job["ai_processing_permission"]["is_local_only"] is True
    assert ill_job["ai_processing_permission"]["origin"] == "institutional_license"

    hathi_job = lib.intake(
        hathi_pdf.parent,
        context={"provider": "hathitrust", "metadata": {"title": "Hathi Volume"}},
    )
    assert hathi_job["ai_processing_permission"]["is_local_only"] is True
    assert hathi_job["ai_processing_permission"]["origin"] == "institutional_license"

    # Overriding SMU PDF to external-allowed without confirmation is rejected.
    with pytest.raises(PermissionConfirmationRequiredError):
        lib.intake(
            smu_pdf.parent,
            context={
                "provider": "smu_libraries",
                "source_label": "SMU Bridwell Library course reading",
                "metadata": {"title": "SMU Reading", "source_url": "https://smu.illiad.oclc.org/request/42"},
            },
            ai_permission="external-allowed",
        )

    # Personal non-licensed PDF explicitly allowed on initial intake (no confirmation ceremony needed).
    open_job = lib.intake(
        open_pdf.parent,
        context={"provider": "local", "metadata": {"title": "Personal Essay"}},
        ai_permission="external-allowed",
        ai_permission_reason="Personal public-domain PDF approved for external AI.",
    )
    assert open_job["ai_processing_permission"]["allows_external_ai"] is True

    _drain_intake(lib)

    # Prove SMU/ILL/Hathi PDF text NEVER reaches a fake external embedding or review provider.
    _accept_budget(lib)
    semantic_library.configure_engine(lib, "openai", approval_evidence="Synthetic test approval")

    embedded_texts: list[str] = []

    def fake_embed(_state, texts, scope="pilot", **_kwargs):
        embedded_texts.extend(texts)
        vectors = np.ones((len(texts), semantic.OPENAI_DIMENSIONS), dtype=np.float32)
        return vectors / np.linalg.norm(vectors, axis=1, keepdims=True)

    def fail_review(*_args, **_kwargs):
        raise AssertionError("External AI metadata review provider must never be called for local-only PDFs")

    monkeypatch.setattr(semantic, "embed_openai", fake_embed)
    monkeypatch.setattr(review_ai, "suggest", fail_review)

    built = semantic_library.build_index(lib)
    assert built["eligible_books"] == 1
    assert built["local_only_skipped_books"] == 3
    assert any("OPEN_ALLOWED_TOKEN_8822" in t for t in embedded_texts)
    assert not any("SMU_PRIVATE_SYNTHETIC_TOKEN_7741" in t for t in embedded_texts)
    assert not any("pine lanterns" in t for t in embedded_texts)
    assert not any("harbor bells" in t for t in embedded_texts)

    # Authorizing AI metadata review on the SMU intake is explicitly prohibited.
    with pytest.raises(ExternalAIProhibitedError):
        lib.review_intake(smu_job["id"])

    # Exact search still finds the SMU PDF locally!
    exact_hits = lib.search("SMU_PRIVATE_SYNTHETIC_TOKEN_7741", engine="exact")["direct"]
    assert len(exact_hits) == 1


def test_new_non_licensed_pdf_asks_or_requires_permission_and_sync_fails_closed(tmp_path, monkeypatch):
    root = tmp_path / "books"
    personal_pdf = make_synthetic_pdf(
        root / "Unmarked PDF" / "Unmarked.pdf",
        pages=[{"lines": [(72, 700, "UNMARKED_PDF_TOKEN_5519 Quiet hillside path.", 11, "/F1")]}],
    )
    lib = Library(root)

    # 1. Programmatic / non-interactive intake without --ai-permission or licensed context raises.
    with pytest.raises(PermissionRequiredError, match="--ai-permission"):
        lib.intake(personal_pdf.parent, local_only=True)
    # Nothing was persisted when validation rejected the intake.
    assert not (lib.state / "acquisitions").exists() or not list((lib.state / "acquisitions").glob("*.json"))

    # 2. Non-interactive CLI (--json) fails cleanly asking for --ai-permission.
    args = cli.parser().parse_args(["--root", str(root), "intake", "--path", str(personal_pdf.parent), "--json"])
    with pytest.raises(PermissionRequiredError):
        cli.run(args)

    # 3. Interactive TTY CLI prompts and defaults safely to local-only when Enter is pressed.
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(builtins, "input", lambda _prompt="": "")
    tty_args = cli.parser().parse_args(["--root", str(root), "intake", "--path", str(personal_pdf.parent), "--local-only"])
    prompted = cli.run(tty_args)
    assert prompted["ai_processing_permission"]["is_local_only"] is True
    assert prompted["ai_processing_permission"]["recorded"] is True

    # Re-intaking the same PDF reuses its recorded permission without prompting again.
    monkeypatch.setattr(builtins, "input", lambda _prompt="": (_ for _ in ()).throw(AssertionError("Should not prompt twice")))
    repeated = lib.intake(personal_pdf.parent, local_only=True)
    assert repeated["id"] == prompted["id"]

    # 4. Interactive TTY CLI accepts explicit external-allowed choice for a new non-licensed PDF.
    second_pdf = make_synthetic_pdf(
        root / "Open PDF" / "Open.pdf",
        pages=[{"lines": [(72, 700, "Open hillside meadow notes.", 11, "/F1")]}],
    )
    monkeypatch.setattr(builtins, "input", lambda _prompt="": "external-allowed")
    tty_args2 = cli.parser().parse_args(["--root", str(root), "intake", "--path", str(second_pdf.parent), "--local-only"])
    prompted2 = cli.run(tty_args2)
    assert prompted2["ai_processing_permission"]["allows_external_ai"] is True

    # EOF during interactive prompt fails cleanly with ValueError.
    third_pdf = make_synthetic_pdf(
        root / "Third PDF" / "Third.pdf",
        pages=[{"lines": [(72, 700, "Third hillside meadow notes.", 11, "/F1")]}],
    )
    monkeypatch.setattr(builtins, "input", lambda _prompt="": (_ for _ in ()).throw(EOFError()))
    tty_args3 = cli.parser().parse_args(["--root", str(root), "intake", "--path", str(third_pdf.parent), "--local-only"])
    with pytest.raises(ValueError, match="--ai-permission"):
        cli.run(tty_args3)

    # 5. A bare PDF synced directly without intake fails closed to local-only for external AI.
    bare_root = tmp_path / "sync_only_books"
    make_synthetic_pdf(
        bare_root / "Direct Drop" / "DirectDrop.pdf",
        pages=[{"lines": [(72, 700, "DIRECT_DROP_TOKEN_9031 Unregistered PDF text.", 11, "/F1")]}],
    )
    bare_lib = Library(bare_root)
    bare_lib.sync(semantic=False)
    work_id = bare_lib.books()[0]["id"]
    perm = bare_lib.ai_permission(work_id)
    assert perm["is_local_only"] is True
    assert perm["inferred_pdf_default"] is True
    assert perm["recorded"] is False

    _accept_budget(bare_lib)
    semantic_library.configure_engine(bare_lib, "openai", approval_evidence="Synthetic test approval")

    def fail_embed(*_args, **_kwargs):
        raise AssertionError("Unrecorded PDF must fail closed and never call external embedder")

    monkeypatch.setattr(semantic, "embed_openai", fail_embed)
    built = semantic_library.build_index(bare_lib)
    assert built["eligible_books"] == 0
    assert built["local_only_skipped_books"] == 1
    assert len(bare_lib.search("DIRECT_DROP_TOKEN_9031", engine="exact")["direct"]) == 1


def test_pdf_untrusted_script_text_and_multiple_pdfs_in_one_folder_guard(tmp_path):
    root = tmp_path / "books"
    xss_pdf = make_synthetic_pdf(
        root / "Scripted" / "Scripted.pdf",
        pages=[
            {
                "lines": [
                    (72, 720, "Safety Check", 18, "/F2"),
                    (72, 680, "<script>window.pwned = true</script> Lantern text stays plain.", 11, "/F1"),
                ]
            }
        ],
        page_labels=[(0, {"/P": "<script>x</script>", "/S": "/D", "/St": 5})],
        outlines=[("Safety Check", 0, None)],
        metadata={"/Title": "<script>alert(1)</script> Lantern Study"},
    )
    # Two PDFs in one folder without explicit ordered files list are rejected.
    ambig_dir = root / "Ambiguous"
    make_synthetic_pdf(ambig_dir / "PartA.pdf", pages=[{"lines": [(72, 700, "One.", 11, "/F1")]}])
    make_synthetic_pdf(ambig_dir / "PartB.pdf", pages=[{"lines": [(72, 700, "Two.", 11, "/F1")]}])

    lib = Library(root)
    with pytest.raises(ValueError, match="exact ordered files"):
        lib.intake(ambig_dir, ai_permission="local-only", local_only=True)

    job = lib.intake(
        xss_pdf.parent,
        context={"provider": "local"},
        ai_permission="local-only",
        local_only=True,
    )
    _drain_intake(lib)
    assert lib.intake_status(job["id"])["status"] == "complete"

    app = create_app(lib, enable_intake_worker=False)
    client = TestClient(app, base_url="http://127.0.0.1:18765")
    hit = lib.search("Lantern text", engine="exact")["direct"][0]
    read_resp = client.get(f"/api/ui/read/{hit['id']}")
    assert read_resp.status_code == 200
    assert read_resp.headers["content-type"].startswith("application/json")
    assert read_resp.headers.get("x-content-type-options") == "nosniff"
    assert "default-src 'none'" in read_resp.headers.get("content-security-policy", "")
    read_data = read_resp.json()["data"]
    assert "<script>window.pwned = true</script> Lantern text stays plain." in json.dumps(read_data)

    cite_resp = client.get(f"/api/ui/cite/{hit['id']}")
    assert cite_resp.status_code == 200
    assert cite_resp.headers["content-type"].startswith("application/json")
    assert cite_resp.headers.get("x-content-type-options") == "nosniff"
    citation = cite_resp.json()["data"]["citation"]
    assert citation["locator"]["value"] == "<script>x</script>5"
    assert citation["locator"]["verified"] is False
    html_full_note = citation["html"]["full_note"]
    assert "&lt;script&gt;" in html_full_note
    assert "<script>" not in html_full_note


def test_pdf_partial_and_conflicting_page_evidence_and_dense_body_number_guard(tmp_path):
    root = tmp_path / "books"
    # Page 1 unnumbered cover; Page 2 has /PageLabels "101" conflicting with folio "105".
    conflict_pdf = make_synthetic_pdf(
        root / "Mixed Evidence" / "MixedEvidence.pdf",
        pages=[
            {"lines": [(72, 680, "Opening unnumbered cover prose about riverboats.", 11, "/F1")]},
            {
                "lines": [
                    (72, 680, "Continuation prose on a page with conflicting labels.", 11, "/F1"),
                    (300, 40, "105", 10, "/F1"),
                ]
            },
        ],
        page_labels=[(0, {}), (1, {"/S": "/D", "/St": 101})],
    )
    # Dense page where a lone number at y=86 sits only 14pt below body at y=100 (NOT a folio).
    dense_pdf = make_synthetic_pdf(
        root / "Dense Page" / "DensePage.pdf",
        pages=[
            {
                "lines": [
                    (72, 114, "Body prose running close to the lower edge.", 11, "/F1"),
                    (72, 100, "Final sentence ending near figure count", 11, "/F1"),
                    (72, 86, "19", 11, "/F1"),
                ]
            }
        ],
    )

    dense_res = extract_file(dense_pdf)
    assert dense_res["metadata"]["pdf"]["page_map"][0]["detected_folio"] is None
    assert "19" in " ".join(b["text"] for b in dense_res["blocks"])

    lib = Library(root)
    lib.intake(
        conflict_pdf.parent,
        context={"provider": "local", "metadata": {"title": "Mixed Evidence"}},
        ai_permission="local-only",
        local_only=True,
    )
    _drain_intake(lib)
    hit = lib.search("riverboats", engine="exact")["direct"][0]
    cite = cite_passage(lib, hit["id"])
    assert cite["locator"]["value"] == "101"
    assert cite["locator"]["verified"] is False
    assert cite["locator"]["status"] == "pending_verification"
    assert cite["locator"]["has_conflict"] is True
    assert cite["locator"]["partial_coverage"] is True
    assert cite["locator"]["pdf_pages"] == [1, 2]
    joined_warnings = " ".join(cite["warnings"])
    assert "disagreed" in joined_warnings
    assert "only part of this span" in joined_warnings

    # Confirm explicit ordered multi-part PDFs intake cleanly when declared in context.
    parts_dir = root / "Split PDF"
    part1 = make_synthetic_pdf(parts_dir / "Part1.pdf", pages=[{"lines": [(72, 700, "First part prose on stone arches.", 11, "/F1")]}])
    part2 = make_synthetic_pdf(parts_dir / "Part2.pdf", pages=[{"lines": [(72, 700, "Second part prose on slate roofs.", 11, "/F1")]}])
    split_job = lib.intake(
        parts_dir,
        context={
            "provider": "local",
            "metadata": {"title": "Split PDF"},
            "files": [{"path": str(part1), "sequence": 0}, {"path": str(part2), "sequence": 1}],
        },
        ai_permission="local-only",
        local_only=True,
    )
    _drain_intake(lib)
    assert lib.intake_status(split_job["id"])["status"] == "complete"
    assert len(lib.search("slate roofs", engine="exact")["direct"]) == 1


def test_two_column_realistic_academic_gutters_and_midline_font_switches(tmp_path):
    # Page 1: realistic 612pt US Letter two-column academic layout (54pt margins,
    # 18pt gutter -> left x=54..297, right x=315..558, 10pt font, ~50-char lines)
    # emitted in separate interleaved BT blocks.
    # Page 2: same tight 18pt gutter emitted inside single BT blocks via horizontal Td jumps.
    # Page 3: single-BT two-column layout with mid-line font switches in left, right,
    # and both columns.
    single_bt_academic = (
        b"BT /F1 10 Tf 54 680 Td (Careful readers inspect village records carefully.) Tj "
        b"261 0 Td (Quiet lantern keepers tend timber bridges nightly.) Tj ET\n"
        b"BT /F1 10 Tf 54 666 Td (Each cedar ledger documents river canal masonry.) Tj "
        b"261 0 Td (Later annotations compare harbor stone foundations.) Tj ET\n"
        b"BT /F1 10 Tf 54 652 Td (Winter surveys verify willow floodgate clearances.) Tj "
        b"261 0 Td (Spring travelers cross the narrow footbridge safely.) Tj ET\n"
    )
    midline_font_switch_stream = (
        b"BT /F1 11 Tf 54 680 Td (Left ) Tj /F2 11 Tf (bold) Tj /F1 11 Tf ( end.) Tj "
        b"270 0 Td (Right one.) Tj ET\n"
        b"BT /F1 11 Tf 54 664 Td (Left two.) Tj "
        b"270 0 Td (Right ) Tj /F2 11 Tf (bold) Tj /F1 11 Tf ( end.) Tj ET\n"
        b"BT /F1 11 Tf 54 648 Td (Left ) Tj /F2 11 Tf (strong) Tj /F1 11 Tf ( third.) Tj "
        b"270 0 Td (Right ) Tj /F2 11 Tf (strong) Tj /F1 11 Tf ( third.) Tj ET\n"
    )
    pdf_path = make_synthetic_pdf(
        tmp_path / "AcademicTwoColumn.pdf",
        pages=[
            {
                "lines": [
                    (54, 680, "Academic monographs examine civic stone arches in", 10, "/F1"),
                    (315, 680, "Secondary notes compare valley bridges in detail.", 10, "/F1"),
                    (54, 666, "detail while tracing guild masonry tools across", 10, "/F1"),
                    (315, 666, "Archival drawings preserve timber truss spans.", 10, "/F1"),
                    (54, 652, "three neighboring hillside orchard parishes.", 10, "/F1"),
                    (315, 652, "Seasonal ferries operated when rivers flooded.", 10, "/F1"),
                ]
            },
            {"raw_stream": single_bt_academic},
            {"raw_stream": midline_font_switch_stream},
        ],
    )

    result = extract_file(pdf_path)
    pdf_meta = result["metadata"]["pdf"]
    assert [p["column_count"] for p in pdf_meta["page_map"]] == [2, 2, 2]

    p1 = [b for b in result["blocks"] if b["kind"] != "pagebreak" and b["locator"]["pdf_page"] == 1]
    assert [b["text"] for b in p1] == [
        "Academic monographs examine civic stone arches in detail while tracing guild masonry tools across three neighboring hillside orchard parishes.",
        "Secondary notes compare valley bridges in detail. Archival drawings preserve timber truss spans. Seasonal ferries operated when rivers flooded.",
    ]
    assert [b["locator"]["column"] for b in p1] == [1, 2]

    p2 = [b for b in result["blocks"] if b["kind"] != "pagebreak" and b["locator"]["pdf_page"] == 2]
    assert [b["text"] for b in p2] == [
        "Careful readers inspect village records carefully. Each cedar ledger documents river canal masonry. Winter surveys verify willow floodgate clearances.",
        "Quiet lantern keepers tend timber bridges nightly. Later annotations compare harbor stone foundations. Spring travelers cross the narrow footbridge safely.",
    ]
    assert [b["locator"]["column"] for b in p2] == [1, 2]

    p3 = [b for b in result["blocks"] if b["kind"] != "pagebreak" and b["locator"]["pdf_page"] == 3]
    assert [b["text"] for b in p3] == [
        "Left bold end. Left two. Left strong third.",
        "Right one. Right bold end. Right strong third.",
    ]
    assert [b["locator"]["column"] for b in p3] == [1, 2]


def test_partial_ocr_pdf_allows_later_review_authorization_and_runs_targets(tmp_path, monkeypatch):
    root = tmp_path / "books"
    partial_pdf = make_synthetic_pdf(
        root / "Partial Review" / "PartialReview.pdf",
        pages=[
            {
                "lines": [
                    (72, 720, "Chapter One: Harbor Clocks", 18, "/F2"),
                    (72, 675, "Readable text-layer page describing brass harbor clocks.", 11, "/F1"),
                ]
            },
            {"image_xobject": True},
        ],
        outlines=[("Chapter One: Harbor Clocks", 0, None)],
    )
    lib = Library(root)
    job = lib.intake(
        partial_pdf.parent,
        context={"provider": "local", "metadata": {"title": "Partial Review"}},
        ai_permission="external-allowed",
        ai_permission_reason="Synthetic partial-scan fixture approved for review test.",
        local_only=True,
    )
    _drain_intake(lib)

    initial = lib.intake_status(job["id"])
    assert initial["status"] == "needs_attention"
    assert initial["reason_code"] == "partial_ocr"
    assert initial["readiness"]["text"] == "partial"
    assert initial["readiness"]["metadata_review"] == "not_requested"

    app = create_app(lib, enable_intake_worker=False)
    client = TestClient(app, base_url="http://127.0.0.1:18765")
    ui_before = client.get(f"/api/ui/intake/{job['id']}")
    assert ui_before.status_code == 200
    assert ui_before.json()["data"]["can_request_review"] is True

    _accept_budget(lib)
    reviewed_targets: list[str] = []

    def fake_suggest(_lib, context, **_kwargs):
        reviewed_targets.append(context["target"]["id"])
        return {
            "status": "complete",
            "suggestions": [],
            "unresolved": [],
            "warnings": [],
            "coverage_complete": True,
        }

    monkeypatch.setattr(review_ai, "suggest", fake_suggest)

    authorized = lib.review_intake(job["id"])
    assert authorized["status"] == "queued"
    assert authorized["stage"] == "reviewing"
    assert authorized["reason_code"] is None
    assert authorized["readiness"]["metadata_review"] == "pending"

    _drain_intake(lib)
    assert len(reviewed_targets) >= 1

    final = lib.intake_status(job["id"])
    assert final["status"] == "needs_attention"
    assert final["reason_code"] == "partial_ocr"
    assert final["readiness"]["text"] == "partial"
    assert final["readiness"]["metadata_review"] == "complete"


def test_verified_section_bibliography_locator_preserved_on_pdf_unit_and_selection_citations(tmp_path):
    root = tmp_path / "books"
    pdf_path = make_synthetic_pdf(
        root / "Verified Monograph" / "VerifiedMonograph.pdf",
        pages=[
            {
                "lines": [
                    (72, 720, "Chapter Two: Stone Aqueducts", 18, "/F2"),
                    (72, 675, "Stone aqueducts carried cool hillside springs into town.", 11, "/F1"),
                ]
            },
            {
                "lines": [
                    (72, 700, "Masons inspected the mortar channels each autumn.", 11, "/F1"),
                ]
            },
        ],
        page_labels=[(0, {"/S": "/D", "/St": 41})],
        outlines=[("Chapter Two: Stone Aqueducts", 0, None)],
    )
    lib = Library(root)
    lib.intake(
        pdf_path.parent,
        context={"provider": "local", "metadata": {"title": "Verified Monograph"}},
        ai_permission="local-only",
        local_only=True,
    )
    _drain_intake(lib)

    hit = lib.search("stone aqueducts", engine="exact")["direct"][0]
    lib.annotate(
        hit["section_id"],
        {
            "field": "bibliography",
            "value": {
                "type": "chapter",
                "title": "Chapter Two: Stone Aqueducts",
                "locator": {
                    "type": "page",
                    "value": "141–142",
                    "verified": True,
                    "evidence": "Verified directly against printed monograph pages 141–142.",
                },
            },
            "status": "confirmed",
            "origin": "user",
            "evidence": "Verified directly against printed monograph.",
        },
    )

    passage_cite = cite_passage(lib, hit["id"])
    assert passage_cite["locator"]["verified"] is True
    assert passage_cite["locator"]["value"] == "141–142"
    assert passage_cite["locator"]["origin"] == "supplied_override"
    assert "locator" not in passage_cite["review_fields"]

    unit_id = lib.contents(hit["work_id"])["nodes"][0]["unit_id"]
    unit_cite = cite_unit(lib, unit_id)
    assert unit_cite["locator"]["verified"] is True
    assert unit_cite["locator"]["value"] == "141–142"
    assert unit_cite["locator"]["origin"] == "supplied_override"
    assert "locator" not in unit_cite["review_fields"]

    unit_view = lib.read_unit(unit_id)
    prose_block = next(b for b in unit_view["blocks"] if "mortar channels" in b["text"])
    sel = create_selection(lib, unit_id, [{"block_id": prose_block["id"], "start": 0, "end": 28}])
    sel_cite = cite_selection(lib, sel["id"])
    assert sel_cite["locator"]["verified"] is True
    assert sel_cite["locator"]["value"] == "141–142"
    assert sel_cite["locator"]["origin"] == "supplied_override"
    assert "locator" not in sel_cite["review_fields"]


def test_forbidden_pdf_page_labels_rejected_in_extraction_and_citations(tmp_path):
    from book_library import citations

    root = tmp_path / "books"
    # PDF A: /PageLabels emits "PDF page 1" and there is no printed folio.
    bad_label_only = make_synthetic_pdf(
        root / "Bad Label Only" / "BadLabelOnly.pdf",
        pages=[
            {
                "lines": [
                    (72, 720, "Meadow Ledger", 18, "/F2"),
                    (72, 675, "Spruce planks were stacked beside the boat shed.", 11, "/F1"),
                ]
            }
        ],
        page_labels=[(0, {"/P": "PDF page ", "/S": "/D", "/St": 1})],
        outlines=[("Meadow Ledger", 0, None)],
    )
    # PDF B: /PageLabels emits "PDF page 1", but page also has a real printed folio "42".
    bad_label_with_folio = make_synthetic_pdf(
        root / "Bad Label Folio" / "BadLabelFolio.pdf",
        pages=[
            {
                "lines": [
                    (72, 720, "Harbor Ledger", 18, "/F2"),
                    (72, 675, "Tide charts hung inside the wooden watchtower.", 11, "/F1"),
                    (300, 42, "42", 10, "/F1"),
                ]
            }
        ],
        page_labels=[(0, {"/P": "PDF page ", "/S": "/D", "/St": 1})],
        outlines=[("Harbor Ledger", 0, None)],
    )

    ext_a = extract_file(bad_label_only)
    assert ext_a["metadata"]["pdf"]["page_map"][0]["pdf_page_label"] is None
    assert ext_a["metadata"]["pdf"]["page_map"][0]["printed_page_evidence"] is None
    assert any("not used as printed page evidence" in w for w in ext_a["warnings"])

    ext_b = extract_file(bad_label_with_folio)
    assert ext_b["metadata"]["pdf"]["page_map"][0]["pdf_page_label"] is None
    assert ext_b["metadata"]["pdf"]["page_map"][0]["printed_page_evidence"] == {
        "label": "42",
        "source": "printed_folio",
        "folio_position": "bottom",
        "status": "pending_verification",
        "pdf_page": 1,
    }
    assert any("not used as printed page evidence" in w for w in ext_b["warnings"])

    lib = Library(root)
    for pdf_file, title in ((bad_label_only, "Bad Label Only"), (bad_label_with_folio, "Bad Label Folio")):
        lib.intake(
            pdf_file.parent,
            context={"provider": "local", "metadata": {"title": title}},
            ai_permission="local-only",
            local_only=True,
        )
    _drain_intake(lib)

    hit_a = lib.search("spruce planks", engine="exact")["direct"][0]
    cite_a = cite_passage(lib, hit_a["id"])
    assert cite_a["locator"]["type"] == "section"
    assert cite_a["locator"]["value"] == "Meadow Ledger"
    assert "PDF page 1" not in cite_a["full_note"]
    unit_a = lib.contents(hit_a["work_id"])["nodes"][0]["unit_id"]
    unit_cite_a = cite_unit(lib, unit_a)
    assert unit_cite_a["locator"]["type"] == "section"
    assert "PDF page 1" not in unit_cite_a["full_note"]

    hit_b = lib.search("tide charts", engine="exact")["direct"][0]
    cite_b = cite_passage(lib, hit_b["id"])
    assert cite_b["locator"]["type"] == "page"
    assert cite_b["locator"]["value"] == "42"
    assert cite_b["locator"]["origin"] == "pdf_printed_folio"
    assert cite_b["locator"]["verified"] is False

    # Defense-in-depth: even if cached block data contains a forbidden label string,
    # citations._locator rejects it instead of rendering it as a printed page.
    warnings: list[str] = []
    cached_block = {
        "data": json.dumps({
            "path": "/synthetic/cached.pdf",
            "kind": "paragraph",
            "locator": {
                "pdf_page": 1,
                "printed_page_evidence": {
                    "label": "PDF page 1",
                    "source": "pdf_page_labels",
                    "status": "pending_verification",
                    "pdf_page": 1,
                },
            },
        })
    }
    guarded = citations._locator(lib, {}, [cached_block], {"title": "Meadow Ledger"}, None, warnings)
    assert guarded["type"] == "section"
    assert guarded["value"] == "Meadow Ledger"
    assert any("Ignored a PDF page label" in w for w in warnings)


def test_folio_detection_prefers_non_year_across_margins_and_preserves_multispace_headers(tmp_path):
    pdf_path = make_synthetic_pdf(
        tmp_path / "MarginVariants.pdf",
        pages=[
            # Page 1: top running header + folio 74 AND bottom copyright year 2024.
            {
                "lines": [
                    (72, 748, "MEADOW BRIDGES", 9.5, "/F1"),
                    (520, 748, "74", 9.5, "/F1"),
                    (72, 680, "Page one body prose with both top folio and bottom year.", 11, "/F1"),
                    (290, 42, "2024", 9.5, "/F1"),
                ]
            },
            # Page 2: two-segment bottom margin line containing year 2024 and folio 75.
            {
                "lines": [
                    (72, 680, "Page two body prose with two-segment bottom margin.", 11, "/F1"),
                    (72, 42, "2024", 9.5, "/F1"),
                    (520, 42, "75", 9.5, "/F1"),
                ]
            },
            # Page 3: single-segment top header with multiple spaces separating folio 76.
            {
                "lines": [
                    (72, 748, "MEADOW BRIDGES    76", 9.5, "/F1"),
                    (72, 680, "Page three body prose under multispace running header.", 11, "/F1"),
                ]
            },
            # Page 4: single-segment top header with a tab separating leading folio 77.
            {
                "lines": [
                    (72, 748, "77\tMEADOW BRIDGES", 9.5, "/F1"),
                    (72, 680, "Page four body prose under tabbed running header.", 11, "/F1"),
                ]
            },
            # Page 5: single-segment top header with both leading year and trailing folio 78.
            {
                "lines": [
                    (72, 748, "2024    MEADOW BRIDGES    78", 9.5, "/F1"),
                    (72, 680, "Page five body prose under year-and-folio header.", 11, "/F1"),
                ]
            },
        ],
    )

    result = extract_file(pdf_path)
    page_map = result["metadata"]["pdf"]["page_map"]
    assert [p["detected_folio"] for p in page_map] == ["74", "75", "76", "77", "78"]
    body_text = " ".join(b["text"] for b in result["blocks"] if b["kind"] != "pagebreak")
    assert "MEADOW BRIDGES" not in body_text


def test_cropped_pdf_uses_cropbox_for_margins_and_folios(tmp_path):
    pdf_path = make_synthetic_pdf(
        tmp_path / "CroppedPage.pdf",
        pages=[
            {
                "width": 1000,
                "height": 1200,
                # Visible 612x792 region offset inside a larger MediaBox.
                "cropbox": [100, 200, 712, 992],
                "lines": [
                    # Body sits inside CropBox (ny = 880 - 200 = 680).
                    (172, 880, "Cropped monograph prose describing stone cisterns.", 11, "/F1"),
                    # Folio at y=240 sits at ny=40 in CropBox (bottom 5% margin),
                    # whereas in MediaBox y=240 would be 20% from the bottom.
                    (400, 240, "55", 10, "/F1"),
                ],
            }
        ],
    )

    result = extract_file(pdf_path)
    pm = result["metadata"]["pdf"]["page_map"][0]
    assert pm["detected_folio"] == "55"
    assert pm["printed_page_evidence"] == {
        "label": "55",
        "source": "printed_folio",
        "folio_position": "bottom",
        "status": "pending_verification",
        "pdf_page": 1,
    }
    text_blocks = [b for b in result["blocks"] if b["kind"] != "pagebreak"]
    assert [b["text"] for b in text_blocks] == ["Cropped monograph prose describing stone cisterns."]


@pytest.mark.parametrize(
    "exc_factory",
    [
        lambda: LimitReachedError("FlateDecode limit exceeded"),
        lambda: PageSizeNotDefinedError("No MediaBox"),
        lambda: ParseError("Malformed token"),
        lambda: XmpDocumentError("Broken XMP"),
        lambda: OverflowError("cannot convert float infinity to integer"),
    ],
)
def test_pdf_pypdf_error_subclasses_and_overflow_convert_to_extraction_error(tmp_path, monkeypatch, exc_factory):
    pdf_path = make_synthetic_pdf(
        tmp_path / "Valid.pdf",
        pages=[{"lines": [(72, 700, "Ordinary prose.", 11, "/F1")]}],
    )

    def boom(*_args, **_kwargs):
        raise exc_factory()

    monkeypatch.setattr(pdf_extract, "PdfReader", boom)
    with pytest.raises(ExtractionError, match="Could not safely extract PDF"):
        extract_file(pdf_path)


def test_pdf_non_finite_coordinates_do_not_crash_column_detection(tmp_path):
    # Repeated valid PDF cm scaling overflows IEEE-754 float into inf/nan during coordinate math.
    scale_overflow = b"100000000000000000000 0 0 100000000000000000000 100 100 cm\n" * 20
    raw = (
        b"q\n"
        + scale_overflow
        + b"BT /F1 11 Tf 10 10 Td (Overflow text.) Tj ET\nQ\n"
        b"BT /F1 11 Tf 72 680 Td (Healthy visible orchard line.) Tj ET\n"
    )
    pdf_path = make_synthetic_pdf(
        tmp_path / "NonFiniteCoords.pdf",
        pages=[{"raw_stream": raw}],
    )
    result = extract_file(pdf_path)
    texts = [b["text"] for b in result["blocks"] if b["kind"] != "pagebreak"]
    assert texts == ["Healthy visible orchard line."]

    # Direct column-split guard against non-finite segment coordinates.
    bad_segs = [
        pdf_extract._Segment(float("-inf"), float("inf"), 600.0, 11.0, "/F1", False, "bad"),
        pdf_extract._Segment(54.0, 200.0, 580.0, 11.0, "/F1", False, "left"),
        pdf_extract._Segment(320.0, 500.0, 580.0, 11.0, "/F1", False, "right"),
    ]
    assert pdf_extract._detect_two_column_split(bad_segs, 612.0, 11.0) is None


def test_pdf_unpaired_surrogates_null_objects_and_invalid_page_label_start(tmp_path):
    root = tmp_path / "books"
    pdf_path = root / "SurrogateAndNull" / "SurrogateAndNull.pdf"
    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    writer = PdfWriter()

    # Build a Type1 font with a /ToUnicode CMap mapping <41> to an unpaired UTF-16 surrogate <D800>.
    cmap = DecodedStreamObject()
    cmap.set_data(
        b"/CIDInit /ProcSet findresource begin\n"
        b"12 dict begin begincmap\n"
        b"/CIDSystemInfo << /Registry (Syn) /Ordering (UCS) /Supplement 0 >> def\n"
        b"/CMapName /Syn-UCS def /CMapType 2 def\n"
        b"1 begincodespacerange <00> <FF> endcodespacerange\n"
        b"1 beginbfchar <41> <D800> endbfchar\n"
        b"endcmap CMapName currentdict /CMap defineresource pop end end\n"
    )
    cmap_ref = writer._add_object(cmap)
    font_bad = writer._add_object(
        DictionaryObject({
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
            NameObject("/ToUnicode"): cmap_ref,
        })
    )
    font_ok = writer._add_object(
        DictionaryObject({
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        })
    )

    page_streams = [
        b"BT /F0 11 Tf 72 680 Td <41> Tj /F1 11 Tf ( Cedar lanterns glow softly.) Tj ET\n",
        b"BT /F1 11 Tf 72 680 Td (Second page prose.) Tj ET\n",
        b"BT /F1 11 Tf 72 680 Td (Third page with zero start.) Tj ET\n",
        b"BT /F1 11 Tf 72 680 Td (Fourth page with negative start.) Tj ET\n",
        b"BT /F1 11 Tf 72 680 Td (Fifth page with NameObject prefix.) Tj ET\n",
    ]
    for raw_stream in page_streams:
        page = writer.add_blank_page(width=612, height=792)
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({
                NameObject("/F0"): font_bad,
                NameObject("/F1"): font_ok,
            })
        })
        st = DecodedStreamObject()
        st.set_data(raw_stream)
        page[NameObject("/Contents")] = writer._add_object(st)

    # /PageLabels with NullObject /P, non-string array /P, /St 0, /St -5, and NameObject /P.
    nums = ArrayObject([
        NumberObject(0),
        DictionaryObject({NameObject("/P"): NullObject(), NameObject("/S"): NameObject("/D")}),
        NumberObject(1),
        DictionaryObject({
            NameObject("/P"): ArrayObject([NumberObject(1), NumberObject(2)]),
            NameObject("/S"): NameObject("/D"),
            NameObject("/St"): NumberObject(10),
        }),
        NumberObject(2),
        DictionaryObject({NameObject("/S"): NameObject("/D"), NameObject("/St"): NumberObject(0)}),
        NumberObject(3),
        DictionaryObject({NameObject("/S"): NameObject("/D"), NameObject("/St"): NumberObject(-5)}),
        NumberObject(4),
        DictionaryObject({NameObject("/P"): NameObject("/BadPrefix"), NameObject("/S"): NameObject("/D"), NameObject("/St"): NumberObject(20)}),
    ])
    writer._root_object[NameObject("/PageLabels")] = writer._add_object(
        DictionaryObject({NameObject("/Nums"): nums})
    )

    # /Info with NullObject /Title, NameObject /Creator, ArrayObject /Author, valid /Subject.
    info = DictionaryObject({
        NameObject("/Title"): NullObject(),
        NameObject("/Creator"): NameObject("/BadName"),
        NameObject("/Author"): ArrayObject([NumberObject(1), NumberObject(2)]),
        NameObject("/Subject"): TextStringObject("River Notes"),
    })
    writer._info = writer._add_object(info)

    with pdf_path.open("wb") as out:
        writer.write(out)

    assert pdf_extract._pdf_str(NameObject("/BadName")) is None
    res = extract_file(pdf_path)
    joined = " ".join(b["text"] for b in res["blocks"])
    assert "Cedar lanterns glow softly." in joined
    assert not any(0xD800 <= ord(ch) <= 0xDFFF for ch in joined)

    props = res["metadata"].get("package_properties", {})
    assert "title" not in props
    assert "creator" not in props
    assert "author" not in props
    assert props.get("subject") == "River Notes"
    assert "NullObject" not in json.dumps(res)
    assert "/BadName" not in json.dumps(res)
    assert "/BadPrefix" not in json.dumps(res)
    assert "[1, 2]" not in json.dumps(res)

    labels = [p["pdf_page_label"] for p in res["metadata"]["pdf"]["page_map"]]
    assert labels == ["1", "10", None, None, "20"]

    # Full sync writes gzip UTF-8 cache without UnicodeEncodeError.
    lib = Library(root)
    sync_res = lib.sync(semantic=False)
    assert sync_res["errors"] == []
    assert len(lib.search("Cedar lanterns", engine="exact")["direct"]) == 1


def test_pdf_cropbox_malformed_inverted_bleed_clipping_and_midpage_char_cap(tmp_path, monkeypatch):
    # 1. Malformed /CropBox [0, 0] falls back cleanly to /MediaBox without raising.
    malformed_path = tmp_path / "MalformedCrop.pdf"
    writer = PdfWriter()
    font = writer._add_object(
        DictionaryObject({
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        })
    )
    page = writer.add_blank_page(width=612, height=792)
    page[NameObject("/CropBox")] = ArrayObject([NumberObject(0), NumberObject(0)])
    page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})})
    st = DecodedStreamObject()
    st.set_data(_text_block([(72, 680, "Fallback mediabox prose works cleanly.", 11, "/F1")]))
    page[NameObject("/Contents")] = writer._add_object(st)
    with malformed_path.open("wb") as out:
        writer.write(out)

    mal_res = extract_file(malformed_path)
    assert [b["text"] for b in mal_res["blocks"] if b["kind"] != "pagebreak"] == [
        "Fallback mediabox prose works cleanly."
    ]

    # 2. Inverted /CropBox [712, 992, 100, 200] (PDF §7.9.5) normalizes corners, intersects
    # with /MediaBox, detects visible folio "55", and clips printer mark "999" below CropBox
    # as well as right-side bleed outside CropBox.
    inverted_path = make_synthetic_pdf(
        tmp_path / "InvertedCropBleed.pdf",
        pages=[
            {
                "width": 1000,
                "height": 1200,
                "cropbox": [712, 992, 100, 200],
                "lines": [
                    (172, 880, "Visible cropped prose describing stone cisterns.", 11, "/F1"),
                    (745, 880, "BLEED_OUTSIDE_RIGHT_EDGE", 11, "/F1"),
                    (400, 240, "55", 10, "/F1"),
                    (400, 150, "999", 10, "/F1"),
                ],
            }
        ],
    )
    inv_res = extract_file(inverted_path)
    pm = inv_res["metadata"]["pdf"]["page_map"][0]
    assert pm["detected_folio"] == "55"
    texts = [b["text"] for b in inv_res["blocks"] if b["kind"] != "pagebreak"]
    assert texts == ["Visible cropped prose describing stone cisterns."]
    assert "BLEED_OUTSIDE_RIGHT_EDGE" not in " ".join(texts)
    assert "999" not in " ".join(texts)

    # 3. MAX_PDF_CHARS is enforced mid-page inside on_text rather than post-page.
    long_pdf = make_synthetic_pdf(
        tmp_path / "CharCap.pdf",
        pages=[
            {
                "lines": [
                    (72, 700, "First line over twenty five characters long.", 11, "/F1"),
                    (72, 680, "Second line should never finish extracting.", 11, "/F1"),
                ]
            }
        ],
    )
    monkeypatch.setattr(pdf_extract, "MAX_PDF_CHARS", 25)
    with pytest.raises(ExtractionError, match="safety character limit"):
        extract_file(long_pdf)


def test_pdf_deref_cycle_guard_and_page_labels_nums_cap(tmp_path, monkeypatch):
    # Two-node cycle returning fresh IndirectObject wrappers on every get_object() call.
    calls = 0

    class _CyclicPdf:
        def get_object(self, ref):
            nonlocal calls
            calls += 1
            next_id = 2 if ref.idnum == 1 else 1
            return IndirectObject(next_id, 0, self)

    cyclic_ref = IndirectObject(1, 0, _CyclicPdf())
    assert pdf_extract._deref(cyclic_ref) is None
    assert calls <= 4

    # /PageLabels /Nums entry cap bounds parsing on oversized arrays.
    nums_spec = [(i, {"/S": "/D", "/St": i + 1}) for i in range(25)]
    pdf_path = make_synthetic_pdf(
        tmp_path / "ManyLabels.pdf",
        pages=[{"lines": [(72, 700, f"Page {i} prose.", 11, "/F1")]} for i in range(25)],
        page_labels=nums_spec,
    )
    monkeypatch.setattr(pdf_extract, "MAX_PAGE_LABEL_ENTRIES", 5)
    res = extract_file(pdf_path)
    # Only the first 5 /Nums entries were parsed, so page 10 inherits range 4 (St=5 -> 5 + 6 = 11)
    # without spinning past MAX_PAGE_LABEL_ENTRIES.
    assert res["metadata"]["pdf"]["has_page_labels_tree"] is True
    assert res["metadata"]["pdf"]["page_map"][0]["pdf_page_label"] == "1"


def test_pdf_rejects_symlinks_and_non_regular_files(tmp_path):
    real_pdf = make_synthetic_pdf(
        tmp_path / "Real.pdf",
        pages=[{"lines": [(72, 700, "Real regular file prose.", 11, "/F1")]}],
    )
    sym_pdf = tmp_path / "Link.pdf"
    sym_pdf.symlink_to(real_pdf)
    with pytest.raises(ExtractionError, match="Cannot read PDF file") as sym_exc:
        extract_file(sym_pdf)
    assert str(sym_pdf) not in str(sym_exc.value)
    assert str(tmp_path) not in str(sym_exc.value)

    fifo_pdf = tmp_path / "Pipe.pdf"
    os.mkfifo(fifo_pdf)
    with pytest.raises(ExtractionError, match="regular file"):
        extract_file(fifo_pdf)


def test_margin_only_scan_zero_page_and_empty_vector_pdfs_never_silently_succeed(tmp_path):
    root = tmp_path / "books"

    # 1. Image-only scan with only a margin folio "42" (zero body text after chrome stripping).
    margin_scan = make_synthetic_pdf(
        root / "Margin Scan" / "MarginScan.pdf",
        pages=[
            {
                "image_xobject": True,
                "lines": [(300, 42, "42", 10, "/F1")],
            }
        ],
    )
    margin_ext = extract_file(margin_scan)
    assert margin_ext["blocks"] == []
    assert margin_ext["metadata"]["pdf"]["text_layer_status"] == "missing_needs_ocr"
    assert margin_ext["metadata"]["pdf"]["needs_ocr"] is True
    assert margin_ext["metadata"]["pdf"]["image_only_pages"] == [1]
    assert margin_ext["metadata"]["pdf"]["page_map"][0]["detected_folio"] == "42"

    # 2. Zero-page PDF is rejected with ExtractionError.
    zero_path = root / "Zero Page" / "ZeroPage.pdf"
    zero_path.parent.mkdir(parents=True, exist_ok=True)
    with zero_path.open("wb") as out:
        PdfWriter().write(out)
    with pytest.raises(ExtractionError, match="no pages"):
        extract_file(zero_path)

    # 3. Textless vector-only PDF (paths only, no text, no image XObject).
    vector_pdf = make_synthetic_pdf(
        root / "Vector Only" / "VectorOnly.pdf",
        pages=[{"raw_stream": b"0 0 100 100 re S\n"}],
    )
    vec_ext = extract_file(vector_pdf)
    assert vec_ext["blocks"] == []
    assert vec_ext["metadata"]["pdf"]["text_layer_status"] == "empty"
    assert any("no extractable text layer" in w for w in vec_ext["warnings"])

    # Direct sync() reports empty/vector-only PDF in errors (both initial and repeat sync).
    vec_sync_root = tmp_path / "vec_sync"
    vec_sync_pdf = make_synthetic_pdf(
        vec_sync_root / "VectorDirect" / "VectorDirect.pdf",
        pages=[{"raw_stream": b"0 0 100 100 re S\n"}],
    )
    vec_lib = Library(vec_sync_root)
    first_sync = vec_lib.sync(semantic=False)
    assert len(first_sync["errors"]) == 1
    assert first_sync["errors"][0]["path"] == str(vec_sync_pdf.resolve())
    assert "no extractable text layer" in first_sync["errors"][0]["error"]
    second_sync = vec_lib.sync(semantic=False)
    assert len(second_sync["errors"]) == 1
    assert second_sync["errors"][0]["path"] == str(vec_sync_pdf.resolve())

    lib = Library(root)
    margin_job = lib.intake(
        margin_scan.parent,
        context={"provider": "interlibrary_loan", "metadata": {"title": "Margin Scan"}},
        local_only=True,
    )
    zero_job = lib.intake(
        zero_path.parent,
        context={"provider": "local", "metadata": {"title": "Zero Page"}},
        ai_permission="external-allowed",
        local_only=True,
    )
    vector_job = lib.intake(
        vector_pdf.parent,
        context={"provider": "local", "metadata": {"title": "Vector Only"}},
        ai_permission="external-allowed",
        local_only=True,
    )
    _drain_intake(lib)

    m_st = lib.intake_status(margin_job["id"])
    assert m_st["status"] == "needs_attention"
    assert m_st["reason_code"] == "needs_ocr"
    assert m_st["readiness"]["text"] == "needs_ocr"

    for empty_job in (zero_job, vector_job):
        st = lib.intake_status(empty_job["id"])
        assert st["status"] == "needs_attention"
        assert st["reason_code"] == "text_unavailable"
        assert st["readiness"]["text"] == "unavailable"
        with pytest.raises(ValueError, match="No readable text"):
            lib.review_intake(empty_job["id"])

    app = create_app(lib, enable_intake_worker=False)
    client = TestClient(app, base_url="http://127.0.0.1:18765")
    resp = client.get(f"/api/ui/intake/{vector_job['id']}")
    assert resp.status_code == 200
    assert resp.json()["data"]["can_request_review"] is False


def test_forbidden_page_label_variants_blocked_in_extract_citations_and_location():
    forbidden = [
        "PDF page 1",
        "PDF page1",
        "PDF_page_1",
        "pdf_index_2",
        "PDF pages 1-2",
        "PDF p. 1",
        "PDF pg 1",
        "PDF 1",
        "pdf-1",
        "block_1",
        "block1",
        "paragraph_2",
        "offset_4",
    ]
    for label in forbidden:
        with pytest.raises(ValueError, match="PDF page indices"):
            validate_locator({"type": "page", "value": label, "verified": False})
        rendered = service.location(
            {
                "ordinal": 0,
                "locator": {
                    "pdf_page": 2,
                    "printed_page_evidence": {"label": label, "source": "pdf_page_labels"},
                },
            },
            {"path": "/synthetic/Sample.pdf"},
        )
        assert rendered == "Sample.pdf · PDF page 2"
        assert "printed page" not in rendered

    for valid in ("42", "ix", "A-1", "p. 42"):
        validate_locator({"type": "page", "value": valid, "verified": False})
        rendered = service.location(
            {
                "ordinal": 0,
                "locator": {
                    "pdf_page": 2,
                    "printed_page_evidence": {"label": valid, "source": "pdf_page_labels"},
                },
            },
            {"path": "/synthetic/Sample.pdf"},
        )
        assert rendered == f"Sample.pdf · printed page {valid} (pending verification; PDF page 2)"


def test_fail_closed_acquisition_corruption_snakecase_cache_repair_and_linked_pdf_confirmation(tmp_path):
    # 1. snake_case licensed context & _work_has_pdf dict guard.
    for ctx in (
        {"provenance": {"source_type": "course_reading"}},
        {"provenance": {"source_type": "interlibrary_loan"}},
        {"provenance": {"source_type": "smu_libraries"}},
        {"source_label": "SMU_Bridwell"},
    ):
        assert ai_permissions.is_licensed_library_context(ctx) is True
    assert ai_permissions._work_has_pdf({"files": None}, "work_any") is False

    # 2. Fail-closed SMU/PDF intake permission on null, corrupt, partial, or missing acquisition JSON.
    root = tmp_path / "books"
    smu_pdf = make_synthetic_pdf(
        root / "SMU FailClosed" / "SMUFailClosed.pdf",
        pages=[{"lines": [(72, 700, "SMU prose for fail-closed check.", 11, "/F1")]}],
    )
    lib = Library(root)
    smu_job = lib.intake(
        smu_pdf.parent,
        context={"provider": "smu_libraries", "source_label": "SMU_Bridwell reading"},
        local_only=True,
    )
    # Remove ai-permissions.json before indexing (work_ids still unbound) and corrupt acquisition file.
    perm_file = lib.state / "ai-permissions.json"
    if perm_file.exists():
        perm_file.unlink()
    acq_path = lib.state / "acquisitions" / f"{smu_job['acquisition_id']}.json"
    job_data = json.loads((lib.state / "intakes" / f"{smu_job['id']}.json").read_text(encoding="utf-8"))
    assert job_data.get("work_ids") == []

    for payload in ("null", "{corrupt json", "{}"):
        acq_path.write_text(payload, encoding="utf-8")
        resolved = intake._job_permission(lib, job_data)
        assert resolved["is_local_only"] is True
        assert resolved["allows_external_ai"] is False
    acq_path.unlink()
    resolved_missing = intake._job_permission(lib, job_data)
    assert resolved_missing["is_local_only"] is True
    assert resolved_missing["allows_external_ai"] is False

    # 3. JSON null file in .library/acquisitions/ does not crash unrelated intake_registration,
    # while corrupt/null/empty target acquisition records fail closed instead of silently overwriting.
    (lib.state / "acquisitions" / "corrupt_null.json").write_text("null", encoding="utf-8")
    extra_pdf = make_synthetic_pdf(
        root / "Fresh PDF" / "Fresh.pdf",
        pages=[{"lines": [(72, 700, "Fresh PDF prose beside null acquisition.", 11, "/F1")]}],
    )
    extra_job = lib.intake(extra_pdf.parent, ai_permission="local-only", local_only=True)
    assert extra_job["ai_processing_permission"]["is_local_only"] is True

    target_acq_path = lib.state / "acquisitions" / f"{extra_job['acquisition_id']}.json"
    for bad_target in ("{corrupt json", "null", "{}"):
        target_acq_path.write_text(bad_target, encoding="utf-8")
        with pytest.raises(ValueError, match="unreadable or invalid"):
            lib.intake(
                extra_pdf.parent,
                context={"provider": "local", "metadata": {"title": "Overwritten Title"}},
                ai_permission="local-only",
                local_only=True,
            )
        assert target_acq_path.read_text(encoding="utf-8") == bad_target

    # Empty {} in acquisitions/<id>.json fails closed even for non-PDF acquisitions without licensed labels.
    empty_non_pdf_id = "acq_empty_non_pdf"
    (lib.state / "acquisitions" / f"{empty_non_pdf_id}.json").write_text("{}", encoding="utf-8")
    empty_non_pdf_perm = ai_permissions.acquisition_permission(
        lib,
        empty_non_pdf_id,
        fallback_context={"files": [{"path": "/synthetic/Book.epub"}], "source_label": "Personal copy"},
    )
    assert empty_non_pdf_perm["is_local_only"] is True
    assert empty_non_pdf_perm["allows_external_ai"] is False

    # 4. Corrupt or JSON-null extraction cache for a healthy PDF repairs cleanly on sync.
    cache_root = tmp_path / "cache_books"
    healthy_pdf = make_synthetic_pdf(
        cache_root / "Healthy" / "Healthy.pdf",
        pages=[{"lines": [(72, 700, "Healthy cedar lantern prose for cache repair.", 11, "/F1")]}],
    )
    cache_lib = Library(cache_root)
    cache_lib.sync(semantic=False)
    file_rec = next(iter(cache_lib._catalog()["files"].values()))
    cache_path = cache_lib.state / "extractions" / file_rec["cache"]

    for bad_cache in (b"null", b'{"metadata":{"pdf":{"page_count":"bad"}},"blocks":[]}'):
        cache_path.write_bytes(gzip.compress(bad_cache))
        res = cache_lib.sync(semantic=False, rebuild=True)
        assert res["errors"] == []
        updated = next(iter(cache_lib._catalog()["files"].values()))
        assert updated["state"] == "ready"
        assert len(cache_lib.search("cedar lantern", engine="exact")["direct"]) == 1

    # 5. Confirmation parity: re-intaking an already bare-synced local-only PDF
    # as external-allowed requires confirm_less_restrictive=True.
    bare_root = tmp_path / "bare_confirm"
    bare_pdf = make_synthetic_pdf(
        bare_root / "Bare Book" / "BareBook.pdf",
        pages=[{"lines": [(72, 700, "Already bare-synced PDF prose.", 11, "/F1")]}],
    )
    bare_lib = Library(bare_root)
    bare_lib.sync(semantic=False)
    wid = bare_lib.books()[0]["id"]
    assert bare_lib.ai_permission(wid)["is_local_only"] is True

    with pytest.raises(PermissionConfirmationRequiredError):
        bare_lib.intake(
            bare_pdf.parent,
            ai_permission="external-allowed",
            ai_permission_reason="Attempting to loosen without confirmation.",
            local_only=True,
        )
    confirmed = bare_lib.intake(
        bare_pdf.parent,
        ai_permission="external-allowed",
        ai_permission_reason="Checked personal rights and confirmed.",
        confirm_less_restrictive=True,
        local_only=True,
    )
    assert confirmed["ai_processing_permission"]["allows_external_ai"] is True


def test_pdf_normalized_block_locations_and_ocr_permission_reconciliation(tmp_path, monkeypatch):
    # 1. Normalized block records reconstruct PDF locations via format_block_location
    #    without redundant storage in blocks.data, preserving page evidence and PDF-index guards.
    root = tmp_path / "books"
    labeled_pdf = make_synthetic_pdf(
        root / "Normalized PDF" / "Normalized.pdf",
        pages=[
            {
                "lines": [
                    (72, 720, "Chapter One", 18, "/F2"),
                    (72, 675, "Normalized cedar signal prose on page forty-two.", 11, "/F1"),
                ]
            },
            {
                "lines": [
                    (72, 675, "Unlabelled continuation prose on PDF page two.", 11, "/F1"),
                ]
            },
        ],
        page_labels=[(0, {"/S": "/D", "/St": 42})],
        outlines=[("Chapter One", 0, None)],
    )
    lib = Library(root)
    lib.sync(semantic=False)
    hit = lib.search("cedar signal", engine="exact")["direct"][0]
    reading = lib.read(hit["id"])
    assert any(
        b["location"] == "Normalized.pdf · printed page 42 (pending verification; PDF page 1)"
        for b in reading["blocks"]
    )
    with lib._db() as db:
        rows = list(db.execute("SELECT id, data FROM blocks"))
        assert rows
        assert all('"location"' not in r["data"] for r in rows)

    # 2. Loosening AI permission on a local-only image-only PDF reconciles semantic and
    #    metadata_review to unavailable (not not_requested) and keeps can_request_review False
    #    even when post-commit UI refresh fails.
    scan_pdf = make_synthetic_pdf(
        root / "Locked Scan" / "LockedScan.pdf",
        pages=[{"image_xobject": True}],
    )
    scan_job = lib.intake(
        scan_pdf.parent,
        context={"provider": "smu_libraries", "source_label": "SMU scan"},
        local_only=True,
    )
    _drain_intake(lib)
    settled = lib.intake_status(scan_job["id"])
    assert settled["status"] == "needs_attention"
    assert settled["readiness"]["text"] == "needs_ocr"

    app = create_app(lib, enable_intake_worker=False)
    client = TestClient(app, base_url="http://127.0.0.1:18765")
    csrf = client.get("/api/ui/bootstrap").json()["csrf"]
    headers = {"Origin": "http://127.0.0.1:18765", "X-CSRF-Token": csrf}

    from book_library import intake_curation
    monkeypatch.setattr(
        intake_curation,
        "automatic_changes",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("synthetic refresh fault")),
    )
    resp = client.post(
        f"/api/ui/intake/{scan_job['id']}/ai-permission",
        json={
            "fields": {
                "version": str(settled["ai_processing_permission"]["version"]),
                "permission": "external_allowed",
                "origin": "user_choice",
                "reason": "Confirmed personal rights on scan copy.",
                "confirm_less_restrictive": "yes",
            }
        },
        headers=headers,
    )
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["refresh_failed"] is True
    assert data["can_request_review"] is False
    assert data["job"]["readiness"]["semantic"] == "unavailable"
    assert data["job"]["readiness"]["metadata_review"] == "unavailable"
    assert all(t["status"] == "skipped" for t in data["job"]["targets"])


def test_pdf_acquisition_symlink_fifo_corrupt_files_map_and_uncovered_pdf_fail_closed(tmp_path):
    root = tmp_path / "books"
    pdf_path = make_synthetic_pdf(
        root / "Guard Book" / "Guard.pdf",
        pages=[{"lines": [(72, 700, "Guard prose for acquisition hardening.", 11, "/F1")]}],
    )
    lib = Library(root)
    job = lib.intake(pdf_path.parent, ai_permission="local-only", local_only=True)
    _drain_intake(lib)
    acq_id = job["acquisition_id"]
    acq_path = lib.state / "acquisitions" / f"{acq_id}.json"

    # Symlink at acquisitions/<id>.json fails closed on intake registration and permission lookup.
    decoy = tmp_path / "decoy.json"
    decoy.write_text('{"provider": "local"}', encoding="utf-8")
    acq_path.unlink()
    acq_path.symlink_to(decoy)
    try:
        with pytest.raises(ValueError, match="unreadable or invalid"):
            lib.intake(pdf_path.parent, context={"provider": "local"}, ai_permission="local-only", local_only=True)
        resolved = ai_permissions.acquisition_permission(
            lib,
            acq_id,
            work_ids=[],
            fallback_context={"files": [{"path": "/synthetic/Book.epub"}]},
        )
        assert resolved["is_local_only"] is True
        assert resolved["allows_external_ai"] is False
    finally:
        acq_path.unlink()

    # FIFO at acquisitions/<id>.json never blocks and fails closed.
    os.mkfifo(acq_path)
    try:
        with pytest.raises(ValueError, match="unreadable or invalid"):
            lib.intake(pdf_path.parent, context={"provider": "local"}, ai_permission="local-only", local_only=True)
        resolved_fifo = ai_permissions.acquisition_permission(
            lib,
            acq_id,
            work_ids=[],
            fallback_context={"files": [{"path": "/synthetic/Book.epub"}]},
        )
        assert resolved_fifo["is_local_only"] is True
        assert resolved_fifo["allows_external_ai"] is False
    finally:
        acq_path.unlink()

    # Corrupt catalog['files'] = None fails closed in work_permission & require_sources_external_allowed.
    work_id = lib.books()[0]["id"]
    cat_path = lib.state / "catalog.json"
    saved_cat = cat_path.read_text(encoding="utf-8")
    perm_path = lib.state / "ai-permissions.json"
    saved_perm = perm_path.read_text(encoding="utf-8")
    try:
        perm_path.unlink()
        bad_cat = json.loads(saved_cat)
        bad_cat["files"] = None
        cat_path.write_text(json.dumps(bad_cat), encoding="utf-8")
        with pytest.raises(ValueError, match="files"):
            ai_permissions.work_permission(lib, work_id)
        with pytest.raises(ExternalAIProhibitedError):
            ai_permissions.require_sources_external_allowed(lib.state, work_ids=[work_id])
    finally:
        cat_path.write_text(saved_cat, encoding="utf-8")
        perm_path.write_text(saved_perm, encoding="utf-8")

    # An uncovered unrecorded PDF acquisition attached to an existing external-allowed work fails closed.
    lib.set_ai_permission(
        work_id,
        "external_allowed",
        reason="Confirmed rights for original copy.",
        origin="user_choice",
        confirm_less_restrictive=True,
    )
    assert lib.ai_permission(work_id)["allows_external_ai"] is True
    cat_data = json.loads(cat_path.read_text(encoding="utf-8"))
    cat_data["acquisitions"]["acq_new_pdf"] = {
        "id": "acq_new_pdf",
        "work_id": work_id,
        "provider": "local",
        "record": {"files": [{"path": str(pdf_path), "format": "pdf"}]},
    }
    cat_path.write_text(json.dumps(cat_data), encoding="utf-8")
    try:
        perm_after = lib.ai_permission(work_id)
        assert perm_after["is_local_only"] is True
        assert perm_after["inferred_pdf_default"] is True
    finally:
        cat_path.write_text(saved_cat, encoding="utf-8")


def test_acquisition_provenance_forwarding_corrupt_sync_multi_acq_and_needs_ocr_disk_guard(tmp_path):
    from zipfile import ZipFile
    from book_library import disk_guard, intake_registration

    # 1. Institutional provenance forwarded through acquisition_books() -> _bootstrap() for DOCX and PDF
    #    without leaking host paths into work metadata or catalog provenance.
    root = tmp_path / "books"
    docx_path = root / "SMU Docx" / "SMUDocx.docx"
    docx_path.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(docx_path, "w") as zf:
        zf.writestr(
            "word/document.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            "<w:body><w:p><w:r><w:t>Synthetic licensed Word prose about cedar harbors.</w:t></w:r></w:p></w:body>"
            "</w:document>",
        )
    pdf_path = make_synthetic_pdf(
        root / "SMU Pdf" / "SMUPdf.pdf",
        pages=[{"lines": [(72, 700, "Synthetic licensed PDF prose about pine lanterns.", 11, "/F1")]}],
    )
    lib = Library(root)
    docx_acq = intake_registration.register_intake(
        lib,
        docx_path,
        {"institution": "SMU Libraries", "source_file": str(docx_path)},
    )
    pdf_acq = intake_registration.register_intake(
        lib,
        pdf_path,
        {"institution": "SMU Libraries", "source_file": str(pdf_path)},
    )
    synced = lib.sync(semantic=False)
    assert synced["errors"] == []

    cat = lib._catalog()
    for acq in (docx_acq, pdf_acq):
        cat_acq = cat["acquisitions"][acq["id"]]
        assert cat_acq["provenance"]["institution"] == "SMU Libraries"
        assert "source_file" not in cat_acq["provenance"]
        assert ai_permissions.is_licensed_library_context(cat_acq) is True
        work_id = cat_acq["work_id"]
        assert "_provenance" not in cat["works"][work_id]["metadata"]
        assert "source_file" not in cat["works"][work_id]["metadata"]
        perm = lib.ai_permission(work_id)
        assert perm["is_local_only"] is True
        assert perm["origin"] == "institutional_license"
        assert perm["recorded"] is True

    # Fallback to catalog acquisition provenance still infers institutional_license when
    # ai-permissions.json is absent and acquisitions/<id>.json is unreadable.
    perm_path = lib.state / "ai-permissions.json"
    saved_perm = perm_path.read_text(encoding="utf-8")
    pdf_acq_path = lib.state / "acquisitions" / f"{pdf_acq['id']}.json"
    saved_pdf_acq = pdf_acq_path.read_text(encoding="utf-8")
    try:
        perm_path.unlink()
        pdf_acq_path.write_text("{corrupt", encoding="utf-8")
        fallback_perm = ai_permissions.acquisition_permission(lib, pdf_acq["id"], work_ids=[])
        assert fallback_perm["is_local_only"] is True
        assert fallback_perm["inferred_licensed_default"] is True
        assert fallback_perm["origin"] == "institutional_license"
    finally:
        perm_path.write_text(saved_perm, encoding="utf-8")
        pdf_acq_path.write_text(saved_pdf_acq, encoding="utf-8")

    # 2. acquisition_books() and lib.sync() tolerate null, corrupt, symlink, and FIFO files in acquisitions/.
    acq_dir = lib.state / "acquisitions"
    decoy = tmp_path / "decoy_acq.json"
    decoy.write_text('{"schema_version": 1}', encoding="utf-8")
    null_file = acq_dir / "z_null.json"
    corrupt_file = acq_dir / "z_corrupt.json"
    sym_file = acq_dir / "z_symlink.json"
    fifo_file = acq_dir / "z_fifo.json"
    null_file.write_text("null", encoding="utf-8")
    corrupt_file.write_text("{corrupt json", encoding="utf-8")
    sym_file.symlink_to(decoy)
    os.mkfifo(fifo_file)
    try:
        books = intake_registration.acquisition_books(lib)
        assert {b["_intake_acquisition_id"] for b in books} == {docx_acq["id"], pdf_acq["id"]}
        res = lib.sync(semantic=False)
        assert res["errors"] == []
    finally:
        for p in (null_file, corrupt_file, sym_file, fifo_file):
            if p.exists() or p.is_symlink():
                p.unlink()

    # 3. Whitespace provider tokenization and multi-acquisition fail-closed precedence when store['works'] is empty.
    assert ai_permissions.is_licensed_library_context({"provider": "SMU Libraries"}) is True
    assert ai_permissions.is_licensed_library_context({"provider": "Bridwell Library"}) is True

    synthetic_store = {
        "schema_version": 1,
        "works": {},
        "acquisitions": {
            "acq_open": {
                "permission": "external_allowed",
                "origin": "user_choice",
                "reason": "Open EPUB copy.",
                "version": 1,
            }
        },
    }
    cat_mixed_licensed = {
        "works": {"w1": {"id": "w1", "title": "Mixed"}},
        "files": {},
        "acquisitions": {
            "acq_open": {"id": "acq_open", "work_id": "w1", "provider": "local"},
            "acq_smu": {"id": "acq_smu", "work_id": "w1", "provider": "SMU Libraries"},
        },
    }
    resolved_licensed = ai_permissions._work_permission_from_store(synthetic_store, cat_mixed_licensed, "w1")
    assert resolved_licensed["is_local_only"] is True
    assert resolved_licensed["inferred_licensed_default"] is True

    cat_mixed_pdf = {
        "works": {"w1": {"id": "w1", "title": "Mixed"}},
        "files": {},
        "acquisitions": {
            "acq_open": {"id": "acq_open", "work_id": "w1", "provider": "local"},
            "acq_pdf": {
                "id": "acq_pdf",
                "work_id": "w1",
                "provider": "local",
                "record": {"files": [{"path": "/synthetic/Extra.pdf", "format": "pdf"}]},
            },
        },
    }
    resolved_pdf = ai_permissions._work_permission_from_store(synthetic_store, cat_mixed_pdf, "w1")
    assert resolved_pdf["is_local_only"] is True
    assert resolved_pdf["inferred_pdf_default"] is True

    # 4. disk_guard treats an unchanged synced needs_ocr PDF as up-to-date (no false pending bytes or rebuild).
    ocr_root = tmp_path / "ocr_books"
    make_synthetic_pdf(ocr_root / "Scan Only" / "ScanOnly.pdf", pages=[{"image_xobject": True}])
    ocr_lib = Library(ocr_root)
    ocr_lib.sync(semantic=False)
    repeat_sync = ocr_lib.sync(semantic=False)
    assert repeat_sync["changed"] is False
    assert ocr_lib.status()["freshness"]["fresh"] is True
    assert disk_guard.exact_build_needed(ocr_lib) is False
    _total, pending_bytes, stale_fids, _pending_by_fid, pending_unready_count = disk_guard._scan_sources(
        ocr_lib, ocr_lib._catalog()
    )
    assert pending_bytes == 0
    assert stale_fids == set()
    assert pending_unready_count == 0


def test_work_permission_strict_precedence_for_explicit_and_work_file_pdf_records():
    # Explicit external_allowed covering only acq_epub must still respect strict precedence
    # across all uncovered acquisitions: recorded LOCAL_ONLY > inferred_licensed > inferred_pdf_default.
    base_store = {
        "schema_version": 1,
        "works": {
            "w1": {
                "permission": "external_allowed",
                "origin": "user_choice",
                "reason": "Approved EPUB copy.",
                "version": 2,
                "covered_acquisition_ids": ["acq_epub"],
            }
        },
        "acquisitions": {
            "acq_epub": {
                "permission": "external_allowed",
                "origin": "user_choice",
                "reason": "Approved EPUB copy.",
                "version": 2,
            },
            "acq_local": {
                "permission": "local_only",
                "origin": "user_choice",
                "reason": "Restricted second copy.",
                "version": 4,
            },
            "acq_local_pdf": {
                "permission": "local_only",
                "origin": "user_choice",
                "reason": "Restricted PDF file acquisition.",
                "version": 5,
            },
        },
    }
    pdf_acq_unrec = {
        "id": "acq_pdf_unrec",
        "work_id": "w1",
        "provider": "local",
        "record": {"files": [{"path": "/synthetic/Copy.pdf", "format": "pdf"}]},
    }
    lic_acq_unrec = {
        "id": "acq_lic_unrec",
        "work_id": "w1",
        "provider": "proquest",
    }

    # Uncovered unrecorded PDF before a recorded LOCAL_ONLY acquisition returns recorded LOCAL_ONLY.
    cat_pdf_then_local = {
        "works": {"w1": {"id": "w1", "title": "Mixed"}},
        "files": {},
        "acquisitions": {
            "acq_epub": {"id": "acq_epub", "work_id": "w1", "provider": "local"},
            "acq_pdf_unrec": pdf_acq_unrec,
            "acq_local": {"id": "acq_local", "work_id": "w1", "provider": "local"},
        },
    }
    res_local = ai_permissions._work_permission_from_store(base_store, cat_pdf_then_local, "w1")
    assert res_local["is_local_only"] is True
    assert res_local["recorded"] is True
    assert res_local["origin"] == "user_choice"
    assert res_local["inferred_pdf_default"] is False
    assert res_local["version"] == 4

    # Uncovered unrecorded PDF before an uncovered licensed acquisition returns institutional_license.
    cat_pdf_then_lic = {
        "works": {"w1": {"id": "w1", "title": "Mixed"}},
        "files": {},
        "acquisitions": {
            "acq_epub": {"id": "acq_epub", "work_id": "w1", "provider": "local"},
            "acq_pdf_unrec": pdf_acq_unrec,
            "acq_lic_unrec": lic_acq_unrec,
        },
    }
    res_lic = ai_permissions._work_permission_from_store(base_store, cat_pdf_then_lic, "w1")
    assert res_lic["is_local_only"] is True
    assert res_lic["inferred_licensed_default"] is True
    assert res_lic["inferred_pdf_default"] is False
    assert res_lic["origin"] == "institutional_license"

    # Explicit external_allowed must not bypass uncovered PDF work_files carrying an acquisition_id.
    cat_file_local_pdf = {
        "works": {"w1": {"id": "w1", "title": "Mixed"}},
        "files": {
            "f_pdf": {
                "id": "f_pdf",
                "work_id": "w1",
                "path": "/synthetic/Restricted.pdf",
                "acquisition_id": "acq_local_pdf",
            }
        },
        "acquisitions": {
            "acq_epub": {"id": "acq_epub", "work_id": "w1", "provider": "local"},
        },
    }
    res_file_local = ai_permissions._work_permission_from_store(base_store, cat_file_local_pdf, "w1")
    assert res_file_local["is_local_only"] is True
    assert res_file_local["recorded"] is True
    assert res_file_local["version"] == 5

    cat_file_unrec_pdf = {
        "works": {"w1": {"id": "w1", "title": "Mixed"}},
        "files": {
            "f_pdf": {
                "id": "f_pdf",
                "work_id": "w1",
                "path": "/synthetic/Unrecorded.pdf",
                "acquisition_id": "acq_unrec_pdf",
            }
        },
        "acquisitions": {
            "acq_epub": {"id": "acq_epub", "work_id": "w1", "provider": "local"},
        },
    }
    res_file_unrec = ai_permissions._work_permission_from_store(base_store, cat_file_unrec_pdf, "w1")
    assert res_file_unrec["is_local_only"] is True
    assert res_file_unrec["inferred_pdf_default"] is True

    # Explicit external_allowed only covers direct-synced PDFs recorded at approval time;
    # newly attached or unrecorded direct-synced PDFs fail closed until explicitly approved.
    cat_file_bare_pdf = {
        "works": {"w1": {"id": "w1", "title": "Mixed"}},
        "files": {
            "f_pdf": {
                "id": "f_pdf",
                "work_id": "w1",
                "path": "/synthetic/DirectSynced.pdf",
                "sha256": "sha_direct_1",
            }
        },
        "acquisitions": {
            "acq_epub": {"id": "acq_epub", "work_id": "w1", "provider": "local"},
        },
    }
    res_bare_uncovered = ai_permissions._work_permission_from_store(base_store, cat_file_bare_pdf, "w1")
    assert res_bare_uncovered["is_local_only"] is True
    assert res_bare_uncovered["inferred_pdf_default"] is True

    covered_pdf_store = copy.deepcopy(base_store)
    covered_pdf_store["works"]["w1"]["covered_pdf_file_ids"] = ["f_pdf"]
    covered_pdf_store["works"]["w1"]["covered_pdf_hashes"] = ["sha_direct_1"]
    res_bare_covered = ai_permissions._work_permission_from_store(covered_pdf_store, cat_file_bare_pdf, "w1")
    assert res_bare_covered["is_local_only"] is False
    assert res_bare_covered["allows_external_ai"] is True

    cat_file_second_pdf = copy.deepcopy(cat_file_bare_pdf)
    cat_file_second_pdf["files"]["f_pdf_2"] = {
        "id": "f_pdf_2",
        "work_id": "w1",
        "path": "/synthetic/SecondDirect.pdf",
        "sha256": "sha_direct_2",
    }
    res_second_uncovered = ai_permissions._work_permission_from_store(covered_pdf_store, cat_file_second_pdf, "w1")
    assert res_second_uncovered["is_local_only"] is True
    assert res_second_uncovered["inferred_pdf_default"] is True

    # With no explicit work record, recorded LOCAL_ONLY on a later work_file beats an earlier unrecorded PDF
    # and folds its version into the effective work revision.
    no_work_store = {
        "schema_version": 1,
        "works": {},
        "acquisitions": {
            "acq_local_file": {
                "permission": "local_only",
                "origin": "user_choice",
                "reason": "Restricted PDF copy.",
                "version": 7,
            }
        },
    }
    cat_two_pdf_files = {
        "works": {"w1": {"id": "w1", "title": "Two PDFs"}},
        "files": {
            "f_unrec": {"id": "f_unrec", "work_id": "w1", "path": "/synthetic/First.pdf"},
            "f_local": {
                "id": "f_local",
                "work_id": "w1",
                "path": "/synthetic/Second.pdf",
                "acquisition_id": "acq_local_file",
            },
        },
        "acquisitions": {},
    }
    res_two_files = ai_permissions._work_permission_from_store(no_work_store, cat_two_pdf_files, "w1")
    assert res_two_files["is_local_only"] is True
    assert res_two_files["recorded"] is True
    assert res_two_files["version"] == 7

    # With no explicit work record, work-level licensed metadata beats inferred_pdf_default.
    empty_store = {"schema_version": 1, "works": {}, "acquisitions": {}}
    cat_licensed_pdf_work = {
        "works": {"w1": {"id": "w1", "title": "Licensed PDF", "provider": "proquest"}},
        "files": {
            "f_pdf": {"id": "f_pdf", "work_id": "w1", "path": "/synthetic/ProQuest.pdf"},
        },
        "acquisitions": {},
    }
    res_lic_work = ai_permissions._work_permission_from_store(empty_store, cat_licensed_pdf_work, "w1")
    assert res_lic_work["is_local_only"] is True
    assert res_lic_work["inferred_licensed_default"] is True
    assert res_lic_work["inferred_pdf_default"] is False
    assert res_lic_work["origin"] == "institutional_license"


def test_binding_would_restrict_and_lock_guard_for_unrecorded_pdf_acquisition(tmp_path):
    root = tmp_path / "books"
    root.mkdir()
    lib = Library(root)
    pdf_acq = {
        "id": "acq_pdf",
        "work_id": "w1",
        "provider": "local",
        "record": {"files": [{"path": "/synthetic/Copy.pdf", "format": "pdf"}]},
    }
    store_with_open_work = {
        "schema_version": 1,
        "works": {
            "w1": {
                "permission": "external_allowed",
                "origin": "user_choice",
                "reason": "Approved EPUB copy.",
                "version": 1,
                "covered_acquisition_ids": ["acq_epub"],
            }
        },
        "acquisitions": {},
    }
    assert ai_permissions._binding_would_restrict(store_with_open_work, "acq_pdf", "w1", pdf_acq) is True
    assert ai_permissions.restrictive_bind_work_ids(
        lib,
        [("acq_pdf", "w1", pdf_acq)],
        existing_work_ids={"w1"},
        store=store_with_open_work,
    ) == ["w1"]

    empty_store = {"schema_version": 1, "works": {}, "acquisitions": {}}
    assert ai_permissions._binding_would_restrict(empty_store, "acq_pdf", "w1", pdf_acq) is True
    assert ai_permissions.restrictive_bind_work_ids(
        lib,
        [("acq_pdf", "w1", pdf_acq)],
        existing_work_ids={"w1"},
        store=empty_store,
    ) == ["w1"]

    approved_pdf_store = {
        "schema_version": 1,
        "works": store_with_open_work["works"],
        "acquisitions": {
            "acq_pdf": {
                "permission": "external_allowed",
                "origin": "user_choice",
                "reason": "Explicitly approved PDF.",
                "version": 2,
            }
        },
    }
    assert ai_permissions._binding_would_restrict(approved_pdf_store, "acq_pdf", "w1", pdf_acq) is False

    # Binding an unrecorded PDF onto an existing open work under locked=True enforces permission_write_guard.
    with pytest.raises(RuntimeError, match="permission_write_guard"):
        ai_permissions.bind_acquisition_to_work(
            lib,
            "acq_pdf",
            "w1",
            acquisition_record=pdf_acq,
            store=copy.deepcopy(store_with_open_work),
            locked=True,
            require_write_lock=True,
        )
    with ai_permissions.permission_write_guard(lib.state, ["w1"]):
        bound = ai_permissions.bind_acquisition_to_work(
            lib,
            "acq_pdf",
            "w1",
            acquisition_record=pdf_acq,
            store=copy.deepcopy(store_with_open_work),
            locked=True,
            require_write_lock=True,
        )
        assert bound is not None


def test_corrupt_pdf_cache_fields_are_validated_independently_and_repaired(tmp_path):
    from book_library.service import _valid_extraction_payload

    root = tmp_path / "books"
    pdf_path = make_synthetic_pdf(
        root / "Cache Validation" / "CacheValidation.pdf",
        pages=[{"lines": [(72, 700, "Fresh cedar harbor prose for independent cache validation.", 11, "/F1")]}],
    )
    lib = Library(root)
    assert lib.sync(semantic=False)["errors"] == []
    file_rec = next(iter(lib._catalog()["files"].values()))
    cache_path = lib.state / "extractions" / file_rec["cache"]

    with gzip.open(cache_path, "rt", encoding="utf-8") as inp:
        healthy_payload = json.load(inp)
    assert _valid_extraction_payload(healthy_payload, str(pdf_path)) is True

    independent_mutations = [
        ("bogus text_layer_status", {"text_layer_status": "bogus_status"}),
        ("non-bool needs_ocr", {"needs_ocr": "yes"}),
        ("non-int image_only_pages dict", {"image_only_pages": [{"bad": 1}]}),
        ("zero image_only_pages entry", {"image_only_pages": [0]}),
        ("bool image_only_pages entry", {"image_only_pages": [True]}),
    ]
    for _label, patch in independent_mutations:
        mutated = copy.deepcopy(healthy_payload)
        mutated["metadata"]["pdf"].update(patch)
        assert _valid_extraction_payload(mutated, str(pdf_path)) is False
        cache_path.write_bytes(gzip.compress(json.dumps(mutated).encode("utf-8")))
        res = lib.sync(semantic=False, rebuild=True)
        assert res["errors"] == []
        repaired_rec = next(iter(lib._catalog()["files"].values()))
        assert repaired_rec["state"] == "ready"
        assert repaired_rec["pdf_text_layer"]["status"] == "present"
        assert repaired_rec["pdf_text_layer"]["needs_ocr"] is False
        assert repaired_rec["pdf_text_layer"]["image_only_pages"] == []


def test_agent_cli_checkpoint_enforces_local_only_pdf_bounds_refuses_intake_and_preserves_pdf_warnings(
    tmp_path, monkeypatch
):
    from book_library import agent_checkpoint
    from book_library.agent_checkpoint import PolicyStateError
    from book_library.ai_policy import DEFAULT_LOCAL_ONLY_MAX_EXCERPT_CHARS

    root = tmp_path / "books"
    tail_canary = "TAIL_CANARY_BEYOND_LOCAL_BOUND_9941"
    long_prose = " ".join(f"Harbor sentence {i} with distinct cedar phrasing." for i in range(80)) + " " + tail_canary
    pdf_path = make_synthetic_pdf(
        root / "Agent PDF" / "AgentBook.pdf",
        pages=[
            {
                "lines": [
                    (72, 740, "Chapter 1", 16, "/F2"),
                    (72, 700, long_prose, 11, "/F1"),
                    (300, 42, "14", 10, "/F1"),
                ],
            }
        ],
    )
    lib = Library(root)
    assert lib.sync(semantic=False)["errors"] == []
    # Direct-synced PDF defaults to local_only (inferred_pdf_default=True).
    hits = lib.search("Harbor sentence", engine="exact")["direct"]
    assert hits
    passage_id = hits[0]["id"]

    # Agent CLI intake add is refused before any interactive PDF permission prompt.
    monkeypatch.setenv("LIBRARY_AGENT_NAME", "synthetic-agent")
    parser = cli.parser()
    intake_args = parser.parse_args(["--root", str(root), "intake", "add", "--path", str(pdf_path.parent)])
    with pytest.raises(Exception, match="author"):
        cli.run(intake_args)

    # Agent CLI read bounds direct-synced PDF prose under local_only excerpt caps.
    read_args = parser.parse_args(["--root", str(root), "read", passage_id])
    bounded_read = cli.run(read_args)
    assert bounded_read["bounded"] is True
    assert bounded_read["source_permission"] == "local_only"
    assert bounded_read["bound_scope"] == "source_permission"
    assert len(bounded_read["passage"]["text"]) <= DEFAULT_LOCAL_ONLY_MAX_EXCERPT_CHARS
    assert tail_canary not in json.dumps(bounded_read)

    # Agent CLI cite preserves static PDF printed-page verification warnings while bounding excerpts.
    cite_args = parser.parse_args(["--root", str(root), "cite", passage_id])
    bounded_cite = cli.run(cite_args)
    assert bounded_cite["bounded"] is True
    assert bounded_cite["locator"]["verified"] is False
    assert bounded_cite["locator"]["status"] == "pending_verification"
    assert any("pending verification" in w for w in bounded_cite.get("warnings", []))

    # Corrupt catalog['files'] fails closed in AgentCheckpoint snapshot verification.
    cat_path = lib.state / "catalog.json"
    saved_cat = cat_path.read_text(encoding="utf-8")
    try:
        bad_cat = json.loads(saved_cat)
        bad_cat["files"] = None
        cat_path.write_text(json.dumps(bad_cat), encoding="utf-8")
        with pytest.raises(PolicyStateError, match="files"):
            agent_checkpoint.verify_private_policy_state(lib)
    finally:
        cat_path.write_text(saved_cat, encoding="utf-8")

    # Author intake add --context rejects non-standard JSON constants (NaN) via strict CLI parser.
    monkeypatch.delenv("LIBRARY_AGENT_NAME", raising=False)
    bad_ctx = tmp_path / "bad_ctx.json"
    bad_ctx.write_text('{"provider": "local", "count": NaN}', encoding="utf-8")
    bad_ctx_args = parser.parse_args(
        ["--root", str(root), "intake", "add", "--path", str(pdf_path.parent), "--context", str(bad_ctx)]
    )
    with pytest.raises(ValueError, match="JSON constant"):
        cli.run(bad_ctx_args)


def test_unreadable_pre_sync_acquisition_fails_closed_for_external_ai_while_exact_sync_continues(tmp_path):
    from zipfile import ZipFile
    from book_library import agent_checkpoint, intake_registration
    from book_library.ai_permissions import ExternalAIProhibitedError
    from book_library.work_record import Actor

    root = tmp_path / "books"
    docx_path = root / "SMU PreSync" / "PreSync.docx"
    docx_path.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(docx_path, "w") as zf:
        zf.writestr(
            "word/document.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            "<w:body><w:p><w:r><w:t>Pre-sync licensed Word prose about willow harbors.</w:t></w:r></w:p></w:body>"
            "</w:document>",
        )
    lib = Library(root)
    acq = intake_registration.register_intake(lib, docx_path, {"institution": "SMU Libraries"})
    acq_path = lib.state / "acquisitions" / f"{acq['id']}.json"
    saved_acq = acq_path.read_text(encoding="utf-8")

    # Corrupt acquisition JSON BEFORE first sync so _inventory discovers the DOCX bare.
    decoy = tmp_path / "decoy.json"
    decoy.write_text("{}", encoding="utf-8")
    for kind in ("corrupt", "null", "malformed", "symlink", "fifo"):
        if acq_path.exists() or acq_path.is_symlink():
            acq_path.unlink()
        if kind == "corrupt":
            acq_path.write_text("{corrupt", encoding="utf-8")
        elif kind == "null":
            acq_path.write_text("null", encoding="utf-8")
        elif kind == "malformed":
            acq_path.write_text('{"schema_version": 1, "id": "bad_only"}', encoding="utf-8")
        elif kind == "symlink":
            acq_path.symlink_to(decoy)
        else:
            os.mkfifo(acq_path)
        try:
            synced = lib.sync(semantic=False)
            assert synced["errors"] == []
            assert len(lib.search("willow harbors", engine="exact")["direct"]) == 1
            wid = lib.books()[0]["id"]
            perm = lib.ai_permission(wid)
            assert perm["is_local_only"] is True
            assert perm["allows_external_ai"] is False
            assert perm.get("unavailable") is True
            assert wid in ai_permissions.local_only_work_ids(lib)
            with pytest.raises(ExternalAIProhibitedError):
                ai_permissions.require_external_ai_allowed(lib, wid)
            with pytest.raises(ExternalAIProhibitedError):
                ai_permissions.require_sources_external_allowed(lib.state, work_ids=[wid])
            cp = agent_checkpoint.AgentCheckpoint(lib, actor=Actor.agent("synthetic-agent"))
            assert cp.resolve_source_policy(wid).source_permission == "local_only"
        finally:
            if acq_path.exists() or acq_path.is_symlink():
                acq_path.unlink()

    # Restoring the acquisition record allows bootstrap to reconcile it cleanly.
    acq_path.write_text(saved_acq, encoding="utf-8")
    assert lib.sync(semantic=False)["errors"] == []
    wid = lib.books()[0]["id"]
    reconciled = lib.ai_permission(wid)
    assert reconciled["is_local_only"] is True
    assert reconciled["origin"] == "institutional_license"
    assert not reconciled.get("unavailable")


def test_direct_sync_pdf_approval_binds_covered_files_and_blocks_later_pdf_additions(tmp_path):
    root = tmp_path / "books"
    folder = root / "Collected Notes"
    pdf_one = make_synthetic_pdf(
        folder / "Part1.pdf",
        pages=[{"lines": [(72, 700, "First direct-synced PDF about pine bridges.", 11, "/F1")]}],
    )
    lib = Library(root)
    assert lib.sync(semantic=False)["errors"] == []
    wid = lib.books()[0]["id"]
    assert lib.ai_permission(wid)["is_local_only"] is True

    approved = lib.set_ai_permission(
        wid,
        "external_allowed",
        reason="Confirmed personal notes rights for Part 1.",
        origin="user_choice",
        confirm_less_restrictive=True,
    )
    assert approved["allows_external_ai"] is True
    assert lib.ai_permission(wid)["allows_external_ai"] is True

    # Adding a second direct-synced PDF into the same work folder must flip the work back to local_only.
    make_synthetic_pdf(
        folder / "Part2.pdf",
        pages=[{"lines": [(72, 700, "Second unapproved PDF added later.", 11, "/F1")]}],
    )
    assert lib.sync(semantic=False)["errors"] == []
    after_second = lib.ai_permission(wid)
    assert after_second["is_local_only"] is True
    assert after_second["allows_external_ai"] is False
    assert after_second["inferred_pdf_default"] is True

    # Replacing an approved direct-synced PDF in place with new bytes also requires re-approval.
    root2 = tmp_path / "books_replace"
    pdf_replace = make_synthetic_pdf(
        root2 / "Mutable Notes" / "Original.pdf",
        pages=[{"lines": [(72, 700, "Original direct-synced PDF bytes.", 11, "/F1")]}],
    )
    lib2 = Library(root2)
    assert lib2.sync(semantic=False)["errors"] == []
    wid2 = lib2.books()[0]["id"]
    lib2.set_ai_permission(
        wid2,
        "external_allowed",
        reason="Approved original PDF bytes.",
        origin="user_choice",
        confirm_less_restrictive=True,
    )
    assert lib2.ai_permission(wid2)["allows_external_ai"] is True
    make_synthetic_pdf(
        pdf_replace,
        pages=[{"lines": [(72, 700, "Completely different replacement PDF content.", 11, "/F1")]}],
    )
    assert lib2.sync(semantic=False)["errors"] == []
    after_replace = lib2.ai_permission(wid2)
    assert after_replace["is_local_only"] is True
    assert after_replace["inferred_pdf_default"] is True


def test_books_wrapped_intake_context_preserves_institution_and_infers_licensed_local_only(tmp_path):
    root = tmp_path / "books"
    pdf_path = make_synthetic_pdf(
        root / "Wrapped SMU" / "WrappedSMU.pdf",
        pages=[{"lines": [(72, 700, "Wrapped institutional context PDF prose.", 11, "/F1")]}],
    )
    lib = Library(root)
    wrapped_ctx = {
        "institution": "SMU Libraries",
        "books": [{"title": "Wrapped SMU Volume"}],
    }
    job = lib.intake(pdf_path.parent, context=wrapped_ctx, local_only=True)
    assert job["ai_processing_permission"]["is_local_only"] is True
    assert job["ai_processing_permission"]["origin"] == "institutional_license"

    pdf_path2 = make_synthetic_pdf(
        root / "Wrapped SMU Override" / "WrappedSMU2.pdf",
        pages=[{"lines": [(72, 700, "Second wrapped institutional context PDF prose.", 11, "/F1")]}],
    )
    with pytest.raises(PermissionConfirmationRequiredError):
        lib.intake(
            pdf_path2.parent,
            context={"institution": "SMU Libraries", "books": [{"title": "Wrapped SMU Volume 2"}]},
            ai_permission="external-allowed",
            local_only=True,
        )


def test_mixed_epub_and_pdf_passage_never_certifies_epub_page_as_verified():
    from book_library import citations

    epub_block = {
        "id": "b_epub",
        "kind": "paragraph",
        "text": "EPUB paragraph on page 12.",
        "path": "/synthetic/Book.epub",
        "locator": {"page": "12"},
    }
    pdf_block = {
        "id": "b_pdf",
        "kind": "paragraph",
        "text": "PDF paragraph on PDF page 2.",
        "path": "/synthetic/Book.pdf",
        "locator": {"pdf_page": 2},
    }
    mixed_warnings: list[str] = []
    mixed_loc = citations._locator(None, {}, [epub_block, pdf_block], {"title": "Chapter 1"}, None, mixed_warnings)
    assert mixed_loc["verified"] is False
    assert mixed_loc["origin"] == "mixed_epub_pdf_partial"
    assert mixed_loc["partial_coverage"] is True
    assert any("EPUB page markers and PDF blocks" in w for w in mixed_warnings)

    pure_epub_warnings: list[str] = []
    pure_epub_loc = citations._locator(None, {}, [epub_block], {"title": "Chapter 1"}, None, pure_epub_warnings)
    assert pure_epub_loc["verified"] is True
    assert pure_epub_loc["origin"] == "source_page_markers"
    assert pure_epub_loc["value"] == "12"


def test_mixed_labelled_pdf_and_unlabelled_non_pdf_passage_marks_partial_coverage():
    from book_library import citations

    pdf_labelled = {
        "id": "b_pdf_labelled",
        "kind": "paragraph",
        "text": "PDF paragraph with detected printed folio 14.",
        "path": "/synthetic/Book.pdf",
        "locator": {
            "pdf_page": 2,
            "printed_page_evidence": {
                "label": "14",
                "source": "printed_folio",
                "status": "pending_verification",
                "pdf_page": 2,
            },
        },
    }
    epub_unlabelled = {
        "id": "b_epub_unlabelled",
        "kind": "paragraph",
        "text": "Unlabelled EPUB paragraph with no page marker.",
        "path": "/synthetic/Companion.epub",
        "locator": {},
    }
    docx_block = {
        "id": "b_docx",
        "kind": "paragraph",
        "text": "DOCX paragraph without fixed printed page markers.",
        "path": "/synthetic/Notes.docx",
        "locator": {},
    }

    for extra_block in (epub_unlabelled, docx_block):
        warnings: list[str] = []
        loc = citations._locator(None, {}, [pdf_labelled, extra_block], {"title": "Chapter 1"}, None, warnings)
        assert loc["verified"] is False
        assert loc["partial_coverage"] is True
        assert loc["origin"] == "pdf_printed_folio"
        assert loc["value"] == "14"
        assert any("covers only part of this span" in w for w in warnings)

    # Pure labelled PDF passage remains complete (no partial_coverage flag or warning).
    pure_pdf_warnings: list[str] = []
    pure_pdf_loc = citations._locator(None, {}, [pdf_labelled], {"title": "Chapter 1"}, None, pure_pdf_warnings)
    assert pure_pdf_loc["verified"] is False
    assert "partial_coverage" not in pure_pdf_loc
    assert not any("covers only part of this span" in w for w in pure_pdf_warnings)


def test_unreadable_pdf_page_breaks_passage_and_resets_section_continuity(tmp_path):
    root = tmp_path / "books"
    make_synthetic_pdf(
        root / "Gap Book" / "GapBook.pdf",
        pages=[
            {
                "lines": [
                    (72, 740, "Chapter 1: Opening Shore", 16, "/F2"),
                    (72, 700, "Opening shore prose on page one.", 11, "/F1"),
                ]
            },
            {"image_xobject": True},
            {
                "lines": [
                    (72, 700, "Resumed prose on page three after image scan.", 11, "/F1"),
                ]
            },
        ],
    )
    lib = Library(root)
    assert lib.sync(semantic=False)["errors"] == []

    with lib._db() as db:
        passages = [dict(r) for r in db.execute("SELECT id, section_id, text, heading, data FROM passages ORDER BY ordinal")]
        sections = {r["id"]: json.loads(r["data"]) for r in db.execute("SELECT id, data FROM sections")}

    p1 = next(p for p in passages if "Opening shore prose" in p["text"])
    p3 = next(p for p in passages if "Resumed prose on page three" in p["text"])
    assert p1["id"] != p3["id"]
    assert "Resumed prose on page three" not in p1["text"]
    assert p1["section_id"] != p3["section_id"]
    assert p3["heading"] == "Continuation after unavailable source part"
    assert sections[p3["section_id"]].get("continuity_warning")
    assert any("unavailable or unreadable" in lim.lower() for lim in json.loads(p3["data"]).get("limitations", []))


def test_unique_heading_beside_printed_folio_is_preserved_while_folio_is_stripped(tmp_path):
    pdf_path = make_synthetic_pdf(
        tmp_path / "HeadingBesideFolio.pdf",
        pages=[
            {
                "lines": [
                    (72, 748, "Chapter 1: Harbor Lights", 14, "/F2"),
                    (520, 748, "42", 10, "/F1"),
                    (72, 680, "Body prose beneath the unique chapter heading.", 11, "/F1"),
                ]
            },
            {
                "lines": [
                    (520, 748, "43", 10, "/F1"),
                    (72, 680, "Continuation body prose on the next page.", 11, "/F1"),
                ]
            },
        ],
        outlines=[("Chapter 1: Harbor Lights", 0, None)],
    )
    result = extract_file(pdf_path)
    assert [p["detected_folio"] for p in result["metadata"]["pdf"]["page_map"]] == ["42", "43"]
    text_blocks = [b for b in result["blocks"] if b["kind"] != "pagebreak"]
    texts = [b["text"] for b in text_blocks]
    assert "Chapter 1: Harbor Lights" in texts
    assert "42" not in texts
    assert "43" not in texts
    heading_block = next(b for b in text_blocks if b["text"] == "Chapter 1: Harbor Lights")
    assert heading_block["kind"] == "heading"


def test_single_run_heading_with_folio_preserves_heading_and_strips_only_folio(tmp_path):
    pdf_path = make_synthetic_pdf(
        tmp_path / "SingleRunHeadingFolio.pdf",
        pages=[
            {
                "lines": [
                    (72, 748, "Chapter 1: Harbor Lights    42", 14, "/F2"),
                    (72, 680, "Opening body prose beneath the trailing-folio heading.", 11, "/F1"),
                ]
            },
            {
                "lines": [
                    (72, 748, "43\tChapter 2: Lantern Creek", 14, "/F2"),
                    (72, 680, "Second page prose beneath the leading-folio heading.", 11, "/F1"),
                ]
            },
        ],
        outlines=[
            ("Chapter 1: Harbor Lights", 0, None),
            ("Chapter 2: Lantern Creek", 1, None),
        ],
    )
    result = extract_file(pdf_path)
    assert [p["detected_folio"] for p in result["metadata"]["pdf"]["page_map"]] == ["42", "43"]
    text_blocks = [b for b in result["blocks"] if b["kind"] != "pagebreak"]
    texts = [b["text"] for b in text_blocks]
    assert "Chapter 1: Harbor Lights" in texts
    assert "Chapter 2: Lantern Creek" in texts
    assert all("42" not in t and "43" not in t for t in texts)
    h1 = next(b for b in text_blocks if b["text"] == "Chapter 1: Harbor Lights")
    h2 = next(b for b in text_blocks if b["text"] == "Chapter 2: Lantern Creek")
    assert h1["kind"] == "heading"
    assert h1["heading_evidence"]["origin"] == "pdf_outline"
    assert h2["kind"] == "heading"
    assert h2["heading_evidence"]["origin"] == "pdf_outline"

    # Independent cross-page repetition of the remaining title still strips repeated running headers.
    repeated_pdf = make_synthetic_pdf(
        tmp_path / "SingleRunRepeatedHeader.pdf",
        pages=[
            {
                "lines": [
                    (72, 748, "HARBOR CHRONICLES    10", 9.5, "/F1"),
                    (72, 680, "First page prose under repeated single-run header.", 11, "/F1"),
                ]
            },
            {
                "lines": [
                    (72, 748, "11\tHARBOR CHRONICLES", 9.5, "/F1"),
                    (72, 680, "Second page prose under repeated single-run header.", 11, "/F1"),
                ]
            },
            {
                "lines": [
                    (72, 748, "HARBOR CHRONICLES    12", 9.5, "/F1"),
                    (72, 680, "Third page prose under repeated single-run header.", 11, "/F1"),
                ]
            },
        ],
    )
    repeated_res = extract_file(repeated_pdf)
    assert [p["detected_folio"] for p in repeated_res["metadata"]["pdf"]["page_map"]] == ["10", "11", "12"]
    repeated_text = " ".join(b["text"] for b in repeated_res["blocks"] if b["kind"] != "pagebreak")
    assert "HARBOR CHRONICLES" not in repeated_text


def test_form_xobject_enclosing_ctm_and_matrix_preserve_reading_order(tmp_path):
    pdf_path = tmp_path / "FormXObjectOrder.pdf"
    writer = PdfWriter()
    page = writer.add_blank_page(width=612, height=792)
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    font_ref = writer._add_object(font)
    form_resources = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref})})

    # Bottom Form written FIRST in content stream, translated to y=200.
    fm_bottom = DecodedStreamObject()
    fm_bottom.update({
        NameObject("/Type"): NameObject("/XObject"),
        NameObject("/Subtype"): NameObject("/Form"),
        NameObject("/BBox"): ArrayObject([NumberObject(0), NumberObject(0), NumberObject(500), NumberObject(100)]),
        NameObject("/Resources"): form_resources,
    })
    fm_bottom.set_data(b"BT /F1 11 Tf 1 0 0 1 72 20 Tm (Second paragraph placed lower on the page.) Tj ET\n")

    # Top Form written SECOND in content stream, translated to y=650 with /Matrix y+20 -> y=670.
    fm_top = DecodedStreamObject()
    fm_top.update({
        NameObject("/Type"): NameObject("/XObject"),
        NameObject("/Subtype"): NameObject("/Form"),
        NameObject("/BBox"): ArrayObject([NumberObject(0), NumberObject(0), NumberObject(500), NumberObject(100)]),
        NameObject("/Matrix"): ArrayObject([
            NumberObject(1), NumberObject(0), NumberObject(0), NumberObject(1), NumberObject(0), NumberObject(20),
        ]),
        NameObject("/Resources"): form_resources,
    })
    fm_top.set_data(b"BT /F1 11 Tf 1 0 0 1 72 20 Tm (First paragraph placed near top via enclosing transform.) Tj ET\n")

    fm_bottom_ref = writer._add_object(fm_bottom)
    fm_top_ref = writer._add_object(fm_top)
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref}),
        NameObject("/XObject"): DictionaryObject({
            NameObject("/FmBottom"): fm_bottom_ref,
            NameObject("/FmTop"): fm_top_ref,
        }),
    })
    stream = DecodedStreamObject()
    stream.set_data(b"q 1 0 0 1 0 200 cm /FmBottom Do Q\nq 1 0 0 1 0 650 cm /FmTop Do Q\n")
    page[NameObject("/Contents")] = writer._add_object(stream)
    with pdf_path.open("wb") as out:
        writer.write(out)

    result = extract_file(pdf_path)
    texts = [b["text"] for b in result["blocks"] if b["kind"] != "pagebreak"]
    assert texts == [
        "First paragraph placed near top via enclosing transform.",
        "Second paragraph placed lower on the page.",
    ]


def test_line_end_hyphens_preserved_unless_discretionary_soft_hyphen(tmp_path):
    from book_library.pdf_extract import _join_paragraph_lines

    pdf_path = make_synthetic_pdf(
        tmp_path / "HyphenCompound.pdf",
        pages=[
            {
                "lines": [
                    (72, 700, "We visited well-", 11, "/F1"),
                    (72, 685, "known archives yesterday.", 11, "/F1"),
                ]
            }
        ],
    )
    result = extract_file(pdf_path)
    texts = [b["text"] for b in result["blocks"] if b["kind"] != "pagebreak"]
    assert texts == ["We visited well-known archives yesterday."]

    # Discretionary soft hyphen (U+00AD) joins cleanly without retaining the soft hyphen.
    assert _join_paragraph_lines(["Cataloging inter\u00ad", "national editions cleanly."]) == (
        "Cataloging international editions cleanly."
    )
    assert _join_paragraph_lines(["We visited well-", "known archives yesterday."]) == (
        "We visited well-known archives yesterday."
    )


def test_unreferenced_image_in_shared_resources_does_not_flag_blank_page_needs_ocr(tmp_path):
    # Case A: Shared /Pages /Resources contains /Im0, Page 1 has text, Page 2 is intentionally blank.
    shared_blank = tmp_path / "SharedBlank.pdf"
    writer = PdfWriter()
    p1 = writer.add_blank_page(width=612, height=792)
    p2 = writer.add_blank_page(width=612, height=792)
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    img = DecodedStreamObject()
    img.update({
        NameObject("/Type"): NameObject("/XObject"),
        NameObject("/Subtype"): NameObject("/Image"),
        NameObject("/Width"): NumberObject(1),
        NameObject("/Height"): NumberObject(1),
        NameObject("/ColorSpace"): NameObject("/DeviceRGB"),
        NameObject("/BitsPerComponent"): NumberObject(8),
    })
    img.set_data(b"\xff\x00\x00")
    shared_res = writer._add_object(DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)}),
        NameObject("/XObject"): DictionaryObject({NameObject("/Im0"): writer._add_object(img)}),
    }))
    writer._pages.get_object()[NameObject("/Resources")] = shared_res
    p1[NameObject("/Resources")] = shared_res
    p2.pop(NameObject("/Resources"), None)
    s1 = DecodedStreamObject()
    s1.set_data(b"BT /F1 11 Tf 1 0 0 1 72 700 Tm (Readable prose on page one.) Tj ET\n")
    p1[NameObject("/Contents")] = writer._add_object(s1)
    # p2 has no /Contents (intentionally blank) and never paints /Im0.
    assert p2 is not None
    with shared_blank.open("wb") as out:
        writer.write(out)

    res_blank = extract_file(shared_blank)
    assert res_blank["metadata"]["pdf"]["text_layer_status"] == "present"
    assert res_blank["metadata"]["pdf"]["needs_ocr"] is False
    assert res_blank["metadata"]["pdf"]["image_only_pages"] == []
    assert res_blank["metadata"]["pdf"]["page_map"][1]["image_count"] == 0

    # Case B: Page 2 actually paints /Im0 inside an invoked Form XObject -> flagged needs_ocr.
    painted_form = tmp_path / "PaintedFormImage.pdf"
    w2 = PdfWriter()
    q1 = w2.add_blank_page(width=612, height=792)
    q2 = w2.add_blank_page(width=612, height=792)
    font2 = w2._add_object(DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    }))
    img2 = DecodedStreamObject()
    img2.update({
        NameObject("/Type"): NameObject("/XObject"),
        NameObject("/Subtype"): NameObject("/Image"),
        NameObject("/Width"): NumberObject(1),
        NameObject("/Height"): NumberObject(1),
        NameObject("/ColorSpace"): NameObject("/DeviceRGB"),
        NameObject("/BitsPerComponent"): NumberObject(8),
    })
    img2.set_data(b"\xff\x00\x00")
    img2_ref = w2._add_object(img2)
    fm_img = DecodedStreamObject()
    fm_img.update({
        NameObject("/Type"): NameObject("/XObject"),
        NameObject("/Subtype"): NameObject("/Form"),
        NameObject("/BBox"): ArrayObject([NumberObject(0), NumberObject(0), NumberObject(400), NumberObject(600)]),
        NameObject("/Resources"): DictionaryObject({
            NameObject("/XObject"): DictionaryObject({NameObject("/Im0"): img2_ref}),
        }),
    })
    fm_img.set_data(b"q 400 0 0 600 0 0 cm /Im0 Do Q\n")
    fm_img_ref = w2._add_object(fm_img)
    q1[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F1"): font2})})
    qs1 = DecodedStreamObject()
    qs1.set_data(b"BT /F1 11 Tf 1 0 0 1 72 700 Tm (Readable prose on page one.) Tj ET\n")
    q1[NameObject("/Contents")] = w2._add_object(qs1)
    q2[NameObject("/Resources")] = DictionaryObject({NameObject("/XObject"): DictionaryObject({NameObject("/FmImg"): fm_img_ref})})
    qs2 = DecodedStreamObject()
    qs2.set_data(b"/FmImg Do\n")
    q2[NameObject("/Contents")] = w2._add_object(qs2)
    with painted_form.open("wb") as out:
        w2.write(out)

    res_painted = extract_file(painted_form)
    assert res_painted["metadata"]["pdf"]["text_layer_status"] == "partial"
    assert res_painted["metadata"]["pdf"]["needs_ocr"] is True
    assert res_painted["metadata"]["pdf"]["image_only_pages"] == [2]
    assert res_painted["metadata"]["pdf"]["page_map"][1]["image_count"] == 1


def test_resume_after_transient_extraction_failure_requeues_skipped_review_targets(tmp_path, monkeypatch):
    from book_library import extract as extract_mod
    from book_library.storage import atomic_json, read_json

    root = tmp_path / "books"
    pdf_path = make_synthetic_pdf(
        root / "Transient Book" / "Transient.pdf",
        pages=[
            {
                "lines": [
                    (72, 740, "Chapter 1: Harbor Notes", 16, "/F2"),
                    (72, 700, "Substantive prose for transient recovery review.", 11, "/F1"),
                ]
            }
        ],
    )
    lib = Library(root)
    _accept_budget(lib)
    job = lib.intake(
        pdf_path.parent,
        ai_permission="external-allowed",
        review_metadata=True,
    )

    real_extract = extract_mod.extract_file

    def fail_once(_path):
        raise ExtractionError("Simulated transient read failure.")

    monkeypatch.setattr(extract_mod, "extract_file", fail_once)
    assert intake.run_next(lib) is True
    failed_status = lib.intake_status(job["id"])
    assert failed_status["status"] == "needs_attention"
    assert failed_status["reason_code"] == "text_unavailable"
    assert failed_status["readiness"]["text"] == "unavailable"
    assert failed_status["readiness"]["metadata_review"] == "unavailable"
    work_target = next(t for t in failed_status["targets"] if t["scope"] == "work")
    assert work_target["status"] == "skipped"
    assert work_target["attempts"] == 0

    # Also seed a synthetic completed section-like target (attempts=1, status='applied') to verify it is NOT replayed.
    job_path = lib.state / "intakes" / f"{job['id']}.json"
    stored_job = read_json(job_path)
    # Restore real extractor (same unchanged file bytes on disk) and resume explicitly.
    monkeypatch.setattr(extract_mod, "extract_file", real_extract)
    resumed = lib.resume_intake(job["id"])
    assert resumed["status"] == "queued"
    assert resumed["readiness"]["metadata_review"] == "pending"

    # Run _index stage only; work target skipped solely due to unavailable text must be requeued!
    assert intake.run_next(lib) is True
    after_index = lib.intake_status(job["id"])
    assert after_index["readiness"]["text"] == "ready"
    assert after_index["readiness"]["metadata_review"] == "pending"
    requeued_work = next(t for t in after_index["targets"] if t["scope"] == "work")
    assert requeued_work["status"] == "queued"
    assert "reason" not in requeued_work

    # Verify a completed target (attempts=1, status='applied') is preserved across needs_ocr/partial_ocr resume.
    stored_after = read_json(job_path)
    for t in stored_after["targets"]:
        if t["scope"] == "work":
            t["status"] = "applied"
            t["attempts"] = 1
    stored_after.update(status="needs_attention", reason_code="partial_ocr", stage="complete")
    atomic_json(job_path, stored_after)
    lib.resume_intake(job["id"])
    assert intake.run_next(lib) is True
    preserved = lib.intake_status(job["id"])
    preserved_work = next(t for t in preserved["targets"] if t["scope"] == "work")
    assert preserved_work["status"] == "applied"
    assert preserved_work["attempts"] == 1


def test_pausing_and_resuming_needs_attention_intake_retries_extraction_instead_of_completing(tmp_path, monkeypatch):
    from book_library import extract as extract_mod
    from book_library.storage import atomic_json, read_json

    root = tmp_path / "books"
    transient_pdf = make_synthetic_pdf(
        root / "PauseRetry Book" / "PauseRetry.pdf",
        pages=[
            {
                "lines": [
                    (72, 740, "Chapter 1: Cedar Pier", 16, "/F2"),
                    (72, 700, "Substantive prose for pause-and-resume extraction recovery.", 11, "/F1"),
                ]
            }
        ],
    )
    scan_pdf = make_synthetic_pdf(
        root / "PauseScan Book" / "PauseScan.pdf",
        pages=[{"image_xobject": True}],
    )
    lib = Library(root)
    _accept_budget(lib)
    job = lib.intake(
        transient_pdf.parent,
        ai_permission="external-allowed",
        review_metadata=True,
    )

    real_extract = extract_mod.extract_file

    def fail_transient(_path):
        raise ExtractionError("Simulated transient read failure.")

    monkeypatch.setattr(extract_mod, "extract_file", fail_transient)
    assert intake.run_next(lib) is True
    failed = lib.intake_status(job["id"])
    assert failed["status"] == "needs_attention"
    assert failed["reason_code"] == "text_unavailable"
    assert failed["readiness"]["text"] == "unavailable"

    # Pausing a settled needs_attention job preserves its needs_attention state cleanly.
    paused = lib.pause_intake(job["id"])
    assert paused["status"] == "needs_attention"
    assert paused["reason_code"] == "text_unavailable"

    # Simulate a persisted job whose status/reason_code were already overwritten to paused/user
    # while stage remained complete and text readiness remained unavailable.
    job_path = lib.state / "intakes" / f"{job['id']}.json"
    stored = read_json(job_path)
    stored.update(status="paused", reason_code="user", reason="Paused at your request.", stage="complete")
    atomic_json(job_path, stored)

    monkeypatch.setattr(extract_mod, "extract_file", real_extract)
    resumed = lib.resume_intake(job["id"])
    assert resumed["status"] == "queued"
    assert resumed["readiness"]["metadata_review"] == "pending"

    assert intake.run_next(lib) is True
    recovered = lib.intake_status(job["id"])
    assert recovered["readiness"]["text"] == "ready"
    assert recovered["readiness"]["metadata_review"] == "pending"
    work_target = next(t for t in recovered["targets"] if t["scope"] == "work")
    assert work_target["status"] == "queued"

    # Pause the recovered job (now active in semantic/review stage) before exercising scan_job.
    lib.pause_intake(job["id"])

    # Image-only needs_ocr job paused/persisted with reason_code='user' and stage='complete'
    # must still re-run indexing on resume and return to needs_attention (never status='complete').
    scan_job = lib.intake(scan_pdf.parent, ai_permission="local-only")
    assert intake.run_next(lib) is True
    scan_failed = lib.intake_status(scan_job["id"])
    assert scan_failed["status"] == "needs_attention"
    assert scan_failed["reason_code"] == "needs_ocr"
    assert scan_failed["readiness"]["text"] == "needs_ocr"

    scan_paused = lib.pause_intake(scan_job["id"])
    assert scan_paused["status"] == "needs_attention"
    assert scan_paused["reason_code"] == "needs_ocr"

    scan_job_path = lib.state / "intakes" / f"{scan_job['id']}.json"
    stored_scan = read_json(scan_job_path)
    stored_scan.update(status="paused", reason_code="user", reason="Paused at your request.", stage="complete")
    atomic_json(scan_job_path, stored_scan)

    scan_resumed = lib.resume_intake(scan_job["id"])
    assert scan_resumed["status"] == "queued"
    assert intake.run_next(lib) is True
    scan_after = lib.intake_status(scan_job["id"])
    assert scan_after["status"] == "needs_attention"
    assert scan_after["reason_code"] == "needs_ocr"
    assert scan_after["readiness"]["text"] == "needs_ocr"

    # Settled partial_ocr job paused/persisted with reason_code='user' and stage='complete'
    # must also re-index cleanly and preserve partial_ocr needs_attention rather than completing.
    partial_pdf = make_synthetic_pdf(
        root / "PausePartial Book" / "PausePartial.pdf",
        pages=[
            {"lines": [(72, 700, "Readable page one of partial scan PDF.", 11, "/F1")]},
            {"image_xobject": True},
        ],
    )
    partial_job = lib.intake(partial_pdf.parent, ai_permission="local-only")
    for _ in range(5):
        if not intake.run_next(lib):
            break
    partial_settled = lib.intake_status(partial_job["id"])
    assert partial_settled["status"] == "needs_attention"
    assert partial_settled["reason_code"] == "partial_ocr"
    assert partial_settled["readiness"]["text"] == "partial"

    partial_paused = lib.pause_intake(partial_job["id"])
    assert partial_paused["status"] == "needs_attention"
    assert partial_paused["reason_code"] == "partial_ocr"

    partial_job_path = lib.state / "intakes" / f"{partial_job['id']}.json"
    stored_partial = read_json(partial_job_path)
    stored_partial.update(status="paused", reason_code="user", reason="Paused at your request.", stage="complete")
    atomic_json(partial_job_path, stored_partial)

    partial_resumed = lib.resume_intake(partial_job["id"])
    assert partial_resumed["status"] == "queued"
    assert read_json(partial_job_path)["stage"] == "indexing"
    for _ in range(5):
        if not intake.run_next(lib):
            break
    partial_after = lib.intake_status(partial_job["id"])
    assert partial_after["status"] == "needs_attention"
    assert partial_after["reason_code"] == "partial_ocr"
    assert partial_after["readiness"]["text"] == "partial"


def test_inventory_skips_fifo_pdf_without_blocking_sync(tmp_path):
    root = tmp_path / "books"
    healthy = make_synthetic_pdf(
        root / "Healthy Book" / "Healthy.pdf",
        pages=[{"lines": [(72, 700, "Healthy cedar harbor prose beside a FIFO.", 11, "/F1")]}],
    )
    fifo_dir = root / "Pipe Book"
    fifo_dir.mkdir(parents=True, exist_ok=True)
    fifo_pdf = fifo_dir / "pipe.pdf"
    os.mkfifo(fifo_pdf)

    lib = Library(root)
    inv = lib._inventory()
    assert str(healthy) in inv
    assert str(fifo_pdf) not in inv
    res = lib.sync(semantic=False)
    assert res["errors"] == []
    assert all(f["path"] != str(fifo_pdf) for f in lib._catalog()["files"].values())


def test_cli_intake_missing_context_file_raises_clean_value_error(tmp_path, monkeypatch, capsys):
    root = tmp_path / "books"
    pdf_path = make_synthetic_pdf(
        root / "Missing Ctx" / "Book.pdf",
        pages=[{"lines": [(72, 700, "Prose for missing context file test.", 11, "/F1")]}],
    )
    missing_ctx = tmp_path / "does_not_exist.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "library",
            "--root",
            str(root),
            "intake",
            "add",
            "--path",
            str(pdf_path.parent),
            "--context",
            str(missing_ctx),
            "--json",
        ],
    )
    code = cli.main()
    assert code != 0
    captured = capsys.readouterr()
    payload = json.loads(captured.err or captured.out)
    assert "does not exist" in payload["error"].lower()
