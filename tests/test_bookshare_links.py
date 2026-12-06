"""Deterministic Bookshare Web Reader deep links across OPF layouts, DOCX, CLI, HTTP, and citations."""
from __future__ import annotations

import json
from pathlib import Path
from xml.sax.saxutils import escape
from zipfile import ZIP_STORED, ZipFile

from fastapi.testclient import TestClient
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
import pytest

from book_library.bookshare_links import (
    BOOKSHARE_READER_ORIGIN,
    build_bookshare_reader_url,
    opf_relative_member,
    resolve_block_bookshare_reader_url,
    safe_bookshare_id,
    spine_hrefs_from_extraction_metadata,
    validate_bookshare_id,
    validate_epub_href,
)
from book_library.cli import main as cli_main
from book_library.extract import extract_file
from book_library.service import Library
from book_library.storage import open_sqlite
from book_library.web import create_app

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def _make_epub(
    path: Path,
    *,
    opf_path: str,
    spine_docs: dict[str, str],
    supplemental_docs: dict[str, str] | None = None,
    title: str = "Synthetic Harbor Book",
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    opf_dir = opf_path.rsplit("/", 1)[0] if "/" in opf_path else ""
    prefix = f"{opf_dir}/" if opf_dir else ""
    all_docs = {**spine_docs, **(supplemental_docs or {})}
    items = "".join(
        f'<item id="doc{i}" href="{escape(href)}" media-type="application/xhtml+xml"/>'
        for i, href in enumerate(all_docs)
    )
    href_to_id = {href: f"doc{i}" for i, href in enumerate(all_docs)}
    refs = "".join(f'<itemref idref="{href_to_id[href]}"/>' for href in spine_docs)
    members: dict[str, str] = {
        "mimetype": "application/epub+zip",
        "META-INF/container.xml": (
            '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            "<rootfiles>"
            f'<rootfile full-path="{escape(opf_path)}" media-type="application/oebps-package+xml"/>'
            "</rootfiles></container>"
        ),
        opf_path: (
            '<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            f"<dc:title>{escape(title)}</dc:title>"
            "<dc:creator>Jordan Vale</dc:creator>"
            "</metadata>"
            f"<manifest>{items}</manifest>"
            f"<spine>{refs}</spine>"
            "</package>"
        ),
    }
    for href, body in all_docs.items():
        members[f"{prefix}{href}"] = (
            '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">'
            f"<head><title>{escape(title)}</title></head>"
            f"<body>{body}</body></html>"
        )
    with ZipFile(path, "w") as zf:
        for member, content in members.items():
            zf.writestr(member, content)
    return path


def _make_docx(path: Path, paragraphs: list[str | tuple[str, str]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    elements = []
    for item in paragraphs:
        style, body = item if isinstance(item, tuple) else ("", item)
        props = f'<w:pPr><w:pStyle w:val="{style}"/></w:pPr>' if style else ""
        runs = "<w:br/>".join(f'<w:t xml:space="preserve">{escape(line)}</w:t>' for line in body.split("\n"))
        elements.append(f"<w:p>{props}<w:r>{runs}</w:r></w:p>")
    with ZipFile(path, "w") as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Override PartName="/word/document.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
            "</Types>",
        )
        zf.writestr(
            "word/document.xml",
            f'<w:document xmlns:w="{W}"><w:body>{"".join(elements)}</w:body></w:document>',
        )
        zf.writestr(
            "word/styles.xml",
            f'<w:styles xmlns:w="{W}"><w:style w:type="paragraph" w:styleId="Heading1">'
            '<w:name w:val="heading 1"/><w:pPr><w:outlineLvl w:val="0"/></w:pPr>'
            "</w:style></w:styles>",
        )
    return path


def _make_pdf(path: Path, lines: list[str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    writer = PdfWriter()
    font = writer._add_object(
        DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
    )
    page = writer.add_blank_page(width=612, height=792)
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})}
    )
    commands = []
    for idx, line in enumerate(lines):
        escaped = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        y = 720 - idx * 24
        commands.append(f"BT /F1 12 Tf 72 {y} Td ({escaped}) Tj ET\n".encode("latin-1"))
    stream = DecodedStreamObject()
    stream.set_data(b"".join(commands))
    page[NameObject("/Contents")] = writer._add_object(stream)
    with path.open("wb") as handle:
        writer.write(handle)
    return path


def _seed_library(root: Path, entries: list[dict]) -> Library:
    root.mkdir(parents=True, exist_ok=True)
    (root / ".catalog").mkdir(exist_ok=True)
    records = []
    for spec in entries:
        files = []
        for p in spec["paths"]:
            fmt = Path(p).suffix.lower().lstrip(".")
            files.append({"path": str(p), "name": Path(p).name, "format": fmt})
        rec: dict = {
            "title": spec["title"],
            "author": spec.get("author", "Jordan Vale"),
            "folder": str(Path(spec["paths"][0]).parent),
            "files": files,
        }
        if "bookshare_id" in spec:
            rec["bookshare_id"] = spec["bookshare_id"]
        if "provider" in spec:
            rec["provider"] = spec["provider"]
        records.append(rec)
    (root / ".catalog" / "library.json").write_text(json.dumps({"books": records}))
    lib = Library(root)
    lib.sync(semantic=False)
    return lib


def test_validation_accepts_clean_ids_and_hrefs_and_rejects_injection() -> None:
    assert validate_bookshare_id("12345") == "12345"
    assert validate_bookshare_id(9000001) == "9000001"
    assert safe_bookshare_id("42") == "42"
    assert build_bookshare_reader_url("12345") == f"{BOOKSHARE_READER_ORIGIN}?bookshareId=12345"
    assert (
        build_bookshare_reader_url("12345", "xhtml/chapter004.xhtml#p100")
        == "https://read.bookshare.org/?bookshareId=12345&href=xhtml%2Fchapter004.xhtml%23p100"
    )
    assert validate_epub_href("chapter01.xhtml") == "chapter01.xhtml"
    assert validate_epub_href("chapter%notes.xhtml") == "chapter%notes.xhtml"
    assert (
        build_bookshare_reader_url("12345", "chapter%notes.xhtml")
        == "https://read.bookshare.org/?bookshareId=12345&href=chapter%25notes.xhtml"
    )
    assert validate_epub_href("100%.xhtml") == "100%.xhtml"
    assert validate_epub_href("text/part 1/ch01.xhtml#sec_1.2") == "text/part 1/ch01.xhtml#sec_1.2"
    assert opf_relative_member("OEBPS/content.opf", "OEBPS/chapter%notes.xhtml") == "chapter%notes.xhtml"
    assert opf_relative_member("OEBPS/content.opf", "OEBPS/xhtml/chapter004.xhtml") == "xhtml/chapter004.xhtml"
    assert opf_relative_member("content.opf", "xhtml/chapter004.xhtml") == "xhtml/chapter004.xhtml"
    assert opf_relative_member("OEBPS/content.opf", "other/chapter004.xhtml") is None

    for bad_id in (None, "", "0", "0123", -5, True, False, "123 ", "123&x=1", "../123", "abc", "123\n"):
        assert safe_bookshare_id(bad_id) is None
        if bad_id is not None:
            with pytest.raises(ValueError):
                validate_bookshare_id(bad_id)

    for bad_href in (
        "",
        "../secret.xhtml",
        "xhtml/../../secret.xhtml",
        "./chapter.xhtml",
        "xhtml/./chapter.xhtml",
        "%2e%2e/secret.xhtml",
        "%2e%2e%2fsecret.xhtml",
        "%252e%252e/secret.xhtml",
        "%252e%252e%252fsecret.xhtml",
        "xhtml/%2e%2e/secret.xhtml",
        "chapter%FF.xhtml",
        "/etc/passwd",
        "//evil.example/ch1.xhtml",
        "https://evil.example/ch1.xhtml",
        "javascript:alert(1)",
        "javascript%3Aalert(1)",
        "C:\\books\\ch1.xhtml",
        "xhtml\\ch1.xhtml",
        "ch1.xhtml?admin=1",
        "ch1.xhtml&admin=1",
        "ch1.xhtml#p1&admin=1",
        "ch1.xhtml#p1?x=1",
        "ch1.xhtml#p1#p2",
        "ch1.xhtml#",
        "ch1.xhtml#<script>",
        "ch1.xhtml#has space",
        "ch1.xhtml\n",
        "ch1.xhtml\x00",
        "ch1.xhtml\x7f",
        "ch1.xhtml\ud800",
        " ch1.xhtml",
    ):
        with pytest.raises(ValueError):
            validate_epub_href(bad_href)


@pytest.mark.parametrize(
    ("opf_path", "rel_doc", "expected_href"),
    [
        ("OEBPS/content.opf", "xhtml/chapter004.xhtml", "xhtml/chapter004.xhtml"),
        ("EPUB/package.opf", "text/ch02.xhtml", "text/ch02.xhtml"),
        ("content.opf", "chapter01.xhtml", "chapter01.xhtml"),
    ],
)
def test_epub_opf_layouts_produce_deterministic_deep_links_across_granularities(
    tmp_path: Path, opf_path: str, rel_doc: str, expected_href: str
) -> None:
    root = tmp_path / "books"
    epub_path = _make_epub(
        root / "Bookshare EPUB" / "harbor.epub",
        opf_path=opf_path,
        spine_docs={
            rel_doc: (
                '<h1 id="ch4">Chapter Four</h1>'
                '<p id="intro-p">Amber lantern beacons shine across the harbor.</p>'
                '<p><span epub:type="pagebreak" id="p100" title="100"/>'
                "Unanchored paragraph on printed page one hundred.</p>"
                "<p>Plain paragraph without explicit anchor or page marker.</p>"
            )
        },
        supplemental_docs={
            "extra/notes.xhtml": '<h2 id="sup1">Supplemental Note</h2><p>Supplemental non-spine prose.</p>'
        },
        title="Harbor Lanterns",
    )
    extracted = extract_file(epub_path)
    full_member = f"{opf_path.rsplit('/', 1)[0]}/{rel_doc}" if "/" in opf_path else rel_doc
    assert extracted["metadata"]["spine_hrefs"] == {full_member: expected_href}

    lib = _seed_library(
        root,
        [{"title": "Harbor Lanterns", "bookshare_id": "445566", "paths": [epub_path]}],
    )
    books = lib.books()
    assert books[0]["bookshare_reader_url"] == "https://read.bookshare.org/?bookshareId=445566"
    assert lib.browse_books()["books"][0]["bookshare_reader_url"] == "https://read.bookshare.org/?bookshareId=445566"

    work_id = books[0]["id"]
    book = lib.book(work_id)
    assert book["bookshare_reader_url"] == "https://read.bookshare.org/?bookshareId=445566"
    assert lib.contents(work_id)["work"]["bookshare_reader_url"] == "https://read.bookshare.org/?bookshareId=445566"

    search_res = lib.search("lantern beacons", engine="exact")
    hit = search_res["direct"][0]
    assert hit["bookshare_reader_url"] == build_bookshare_reader_url("445566", f"{expected_href}#ch4")

    read_res = lib.read(hit["id"])
    assert read_res["bookshare_reader_url"] == build_bookshare_reader_url("445566", f"{expected_href}#ch4")
    assert read_res["passage"]["bookshare_reader_url"] == build_bookshare_reader_url("445566", f"{expected_href}#ch4")
    assert read_res["work"]["bookshare_reader_url"] == "https://read.bookshare.org/?bookshareId=445566"

    unit_id = hit["unit_id"]
    unit_res = lib.read_unit(unit_id)
    assert unit_res["bookshare_reader_url"] == build_bookshare_reader_url("445566", f"{expected_href}#ch4")
    assert unit_res["unit"]["bookshare_reader_url"] == build_bookshare_reader_url("445566", f"{expected_href}#ch4")
    assert unit_res["work"]["bookshare_reader_url"] == "https://read.bookshare.org/?bookshareId=445566"

    # Printed-page marker anchor in read_unit resolves to #p100 even though pagebreak has no body block.
    with lib._db() as db:
        from book_library import block_records

        all_unit_blocks = block_records.blocks_for_unit(db, unit_id)
        pb_block = next(b for b in all_unit_blocks if b.get("kind") == "pagebreak")
    page_unit_res = lib.read_unit(unit_id, anchor=pb_block["id"])
    assert page_unit_res["bookshare_reader_url"] == build_bookshare_reader_url("445566", f"{expected_href}#p100")


def test_docx_fallback_non_bookshare_omission_and_invalid_id_omission(tmp_path: Path) -> None:
    root = tmp_path / "books"
    bks_docx = _make_docx(
        root / "Bookshare DOCX" / "cedar.docx",
        [("Heading1", "Cedar Bridge"), "Cedar bridge timber spans the quiet valley."],
    )
    local_docx = _make_docx(
        root / "Local DOCX" / "local.docx",
        [("Heading1", "Local Meadow"), "Meadow reed whistles in winter wind."],
    )
    local_pdf = _make_pdf(
        root / "Local PDF" / "reserve.pdf",
        ["Granite ridge journal on reserve shelves."],
    )
    bad_id_epub = _make_epub(
        root / "Bad ID" / "bad.epub",
        opf_path="OEBPS/content.opf",
        spine_docs={"xhtml/ch1.xhtml": '<h1 id="c1">Chapter One</h1><p>Cobalt slate pathway.</p>'},
        title="Bad ID Book",
    )
    non_bks_provider_epub = _make_epub(
        root / "Publisher EPUB" / "pub.epub",
        opf_path="OEBPS/content.opf",
        spine_docs={"xhtml/ch1.xhtml": '<h1 id="c1">Chapter One</h1><p>Velvet orchard lantern.</p>'},
        title="Publisher EPUB",
    )
    lib = _seed_library(
        root,
        [
            {"title": "Cedar Bridge", "bookshare_id": "777888", "paths": [bks_docx]},
            {"title": "Local Meadow", "paths": [local_docx]},
            {"title": "Granite Reserve", "paths": [local_pdf]},
            {"title": "Bad ID Book", "bookshare_id": "123&evil=1", "paths": [bad_id_epub]},
            {
                "title": "Publisher EPUB",
                "bookshare_id": "999111",
                "provider": "publisher",
                "paths": [non_bks_provider_epub],
            },
        ],
    )

    by_title = {b["title"]: b for b in lib.books()}
    assert by_title["Cedar Bridge"]["bookshare_reader_url"] == "https://read.bookshare.org/?bookshareId=777888"
    for omitted in ("Local Meadow", "Granite Reserve", "Bad ID Book", "Publisher EPUB"):
        assert "bookshare_reader_url" not in by_title[omitted]
        assert "bookshare_reader_url" not in lib.book(by_title[omitted]["id"])

    # Bookshare DOCX falls back to book-level URL across search, read, and read_unit alongside chapter cue.
    docx_hit = lib.search("cedar bridge timber", engine="exact")["direct"][0]
    assert docx_hit["bookshare_reader_url"] == "https://read.bookshare.org/?bookshareId=777888"
    assert docx_hit["heading"] == "Cedar Bridge"
    docx_read = lib.read(docx_hit["id"])
    assert docx_read["bookshare_reader_url"] == "https://read.bookshare.org/?bookshareId=777888"
    assert docx_read["passage"]["bookshare_reader_url"] == "https://read.bookshare.org/?bookshareId=777888"
    docx_unit = lib.read_unit(docx_hit["unit_id"])
    assert docx_unit["bookshare_reader_url"] == "https://read.bookshare.org/?bookshareId=777888"
    assert docx_unit["unit"]["title"] == "Cedar Bridge"

    # Non-Bookshare PDF & local DOCX omit bookshare_reader_url everywhere.
    for query in ("meadow reed", "granite ridge", "cobalt slate", "velvet orchard"):
        hit = lib.search(query, engine="exact")["direct"][0]
        assert "bookshare_reader_url" not in hit
        read_res = lib.read(hit["id"])
        assert "bookshare_reader_url" not in read_res
        assert "bookshare_reader_url" not in read_res["passage"]
        assert "bookshare_reader_url" not in read_res["work"]
        if "unit_id" in hit:
            unit_res = lib.read_unit(hit["unit_id"])
            assert "bookshare_reader_url" not in unit_res
            assert "bookshare_reader_url" not in unit_res["unit"]
            assert "bookshare_reader_url" not in unit_res["work"]


def test_legacy_cached_extraction_compatibility_without_shard_spine_metadata(tmp_path: Path) -> None:
    root = tmp_path / "books"
    epub_path = _make_epub(
        root / "Legacy" / "legacy.epub",
        opf_path="OEBPS/content.opf",
        spine_docs={"xhtml/ch03.xhtml": '<h1 id="c3">Third Chapter</h1><p>Silver compass needle turns north.</p>'},
    )
    lib = _seed_library(root, [{"title": "Compass", "bookshare_id": "24680", "paths": [epub_path]}])
    # Simulate a pre-existing shard missing `epub_spine_hrefs` in SQLite metadata.
    work_id = lib.books()[0]["id"]
    with lib._db() as db:
        shard_path = db.shard_path(work_id)
    with open_sqlite(shard_path) as shard_db:
        shard_db.execute("DELETE FROM metadata WHERE key='epub_spine_hrefs'")
        shard_db.commit()

    # Compatibility helper also handles extraction metadata lacking `spine_hrefs`.
    assert spine_hrefs_from_extraction_metadata(
        {"packages": [{"member": "OEBPS/content.opf"}], "spine_members": ["OEBPS/xhtml/ch03.xhtml"]}
    ) == {"OEBPS/xhtml/ch03.xhtml": "xhtml/ch03.xhtml"}

    hit = lib.search("compass needle", engine="exact")["direct"][0]
    assert hit["bookshare_reader_url"] == build_bookshare_reader_url("24680", "xhtml/ch03.xhtml#c3")


def test_scholarly_citations_and_exports_never_contain_bookshare_reader_url(tmp_path: Path) -> None:
    root = tmp_path / "books"
    epub_path = _make_epub(
        root / "Cited Bookshare" / "cited.epub",
        opf_path="OEBPS/content.opf",
        spine_docs={
            "xhtml/chapter004.xhtml": (
                '<h1 id="ch4">Chapter Four</h1>'
                '<p><span epub:type="pagebreak" id="p100" title="100"/>'
                "Scholarly evidence sentence on printed page one hundred.</p>"
            )
        },
        title="Scholarly Source",
    )
    lib = _seed_library(root, [{"title": "Scholarly Source", "bookshare_id": "13579", "paths": [epub_path]}])
    hit = lib.search("scholarly evidence", engine="exact")["direct"][0]
    assert "read.bookshare.org" in hit["bookshare_reader_url"]

    cite_passage = lib.cite(hit["id"])
    cite_unit = lib.cite_unit(hit["unit_id"])
    unit_reading = lib.read_unit(hit["unit_id"])
    block = next(b for b in unit_reading["blocks"] if "Scholarly evidence" in b["text"])
    sel = lib.create_selection(
        hit["unit_id"],
        [{"block_id": block["id"], "start": 0, "end": len("Scholarly evidence")}],
    )
    cite_sel = lib.cite_selection(sel["id"])

    for payload in (cite_passage, cite_unit, cite_sel):
        serialized = json.dumps(payload, ensure_ascii=False)
        assert "bookshare_reader_url" not in serialized
        assert "read.bookshare.org" not in serialized

    # Verify newly merged Zotero exports (CSL-JSON + Zotero item JSON) and quotation-check
    # payloads never leak Bookshare Reader URLs either.
    from book_library.quotation_check import check_quotations
    from book_library.zotero_export import csl_item_to_zotero_item, export_csl_json

    for target_id, scope in (
        (hit["id"], "passage"),
        (hit["unit_id"], "unit"),
        (sel["id"], "selection"),
        (hit["work_id"], "work"),
    ):
        csl_pkg = export_csl_json(lib, target_id, scope=scope)
        zot_items = [
            csl_item_to_zotero_item(
                item,
                ready=csl_pkg["ready"],
                verification_state=csl_pkg["verification_state"],
                unverified_statuses={u["status"] for u in csl_pkg["unverified_fields"]},
            )
            for item in csl_pkg["items"]
        ]
        for exported in (csl_pkg, zot_items):
            encoded = json.dumps(exported, ensure_ascii=False)
            assert "bookshare_reader_url" not in encoded
            assert "read.bookshare.org" not in encoded

    qcheck = check_quotations(
        lib,
        text='The author writes, "Scholarly evidence sentence on printed page one hundred." (100)',
        fmt="markdown",
    )
    qcheck_encoded = json.dumps(qcheck, ensure_ascii=False)
    assert "bookshare_reader_url" not in qcheck_encoded
    assert "read.bookshare.org" not in qcheck_encoded

    with TestClient(create_app(lib, enable_intake_worker=False), base_url="http://127.0.0.1:18765") as client:
        for path in (
            f"/api/cite/{hit['id']}",
            f"/api/cite/unit/{hit['unit_id']}",
            f"/api/cite/selection/{sel['id']}",
        ):
            resp = client.get(path)
            assert resp.status_code == 200
            assert "read.bookshare.org" not in resp.text
            assert "bookshare_reader_url" not in resp.text

        for ui_path in (
            f"/api/ui/cite/{hit['id']}",
            f"/api/ui/cite/unit/{hit['unit_id']}",
            f"/api/ui/cite/selection/{sel['id']}",
        ):
            resp = client.get(ui_path)
            assert resp.status_code == 200
            cit_json = json.dumps(resp.json()["data"]["citation"], ensure_ascii=False)
            assert "read.bookshare.org" not in cit_json
            assert "bookshare_reader_url" not in cit_json

        for fmt in ("txt", "md", "json"):
            export_resp = client.get(f"/cite/{hit['id']}/export?format={fmt}")
            assert export_resp.status_code == 200
            assert "read.bookshare.org" not in export_resp.text
            assert "bookshare_reader_url" not in export_resp.text

        expected_url = build_bookshare_reader_url("13579", "xhtml/chapter004.xhtml#ch4")
        assert client.get(f"/api/ui/books/{lib.books()[0]['id']}").json()["data"]["work"]["bookshare_reader_url"] == "https://read.bookshare.org/?bookshareId=13579"
        assert client.get(f"/api/ui/units/{hit['unit_id']}").json()["data"]["reading"]["bookshare_reader_url"] == expected_url
        assert client.get(f"/api/ui/read/{hit['id']}").json()["data"]["reading"]["bookshare_reader_url"] == expected_url


def test_cli_human_and_agent_json_modes_respect_policy_and_include_bookshare_urls(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "books"
    epub_path = _make_epub(
        root / "Agent EPUB" / "agent.epub",
        opf_path="OEBPS/content.opf",
        spine_docs={
            "xhtml/ch01.xhtml": '<h1 id="h1">Opening</h1><p>Harbor lighthouse signal shines steadily.</p>'
        },
        title="Harbor Lighthouse",
    )
    lib = _seed_library(root, [{"title": "Harbor Lighthouse", "bookshare_id": "86420", "paths": [epub_path]}])
    work_id = lib.books()[0]["id"]
    lib.set_ai_permission(work_id, "local_only", reason="Licensed library text", origin="user_choice")
    project = lib.create_project(title="Sermon Prep", ai_policy_restrictions={"forbid_reading": False})

    def run_cli(argv: list[str]) -> tuple[int, str, str]:
        monkeypatch.setattr("sys.argv", ["library", "--root", str(root), *argv])
        rc = cli_main()
        captured = capsys.readouterr()
        return rc, captured.out, captured.err

    # Human search mode prints Bookshare Reader link.
    rc, out, _ = run_cli(["search", "lighthouse signal", "--exact"])
    assert rc == 0
    expected_deep_url = build_bookshare_reader_url("86420", "xhtml/ch01.xhtml#h1")
    assert f"Bookshare Reader: {expected_deep_url}" in out

    # Agent --json search --with-context includes bookshare_reader_url on hit but never inside hit['citation'].
    rc, out, _ = run_cli(
        [
            "search",
            "lighthouse signal",
            "--project",
            project["id"],
            "--agent-name",
            "codex",
            "--with-context",
            "--json",
        ]
    )
    assert rc == 0
    search_json = json.loads(out)
    agent_hit = search_json["direct"][0]
    assert agent_hit["bookshare_reader_url"] == expected_deep_url
    assert agent_hit["bounded"] is True
    assert "bookshare_reader_url" not in json.dumps(agent_hit["citation"])
    assert "read.bookshare.org" not in json.dumps(agent_hit["citation"])

    # Agent read --json and read-unit --json include bookshare_reader_url.
    rc, out, _ = run_cli(
        ["read", agent_hit["id"], "--project", project["id"], "--agent-name", "codex", "--json"]
    )
    assert rc == 0
    read_json = json.loads(out)
    assert read_json["bookshare_reader_url"] == expected_deep_url
    assert read_json["passage"]["bookshare_reader_url"] == expected_deep_url
    assert read_json["bounded"] is True

    rc, out, _ = run_cli(
        ["read-unit", agent_hit["unit_id"], "--project", project["id"], "--agent-name", "codex", "--json"]
    )
    assert rc == 0
    unit_json = json.loads(out)
    assert unit_json["bookshare_reader_url"] == expected_deep_url
    assert unit_json["unit"]["bookshare_reader_url"] == expected_deep_url
    assert unit_json["bounded"] is True

    # Project policy refusal blocks read without leaking bookshare_reader_url.
    forbid_proj = lib.create_project(title="Closed Policy", ai_policy_restrictions={"forbid_reading": True})
    rc, out, err = run_cli(
        ["read", agent_hit["id"], "--project", forbid_proj["id"], "--agent-name", "codex", "--json"]
    )
    assert rc == 1
    assert "policy_refused" in err
    assert "read.bookshare.org" not in out + err


def test_audit_regressions_shard_cache_hash_filename_multipkg_and_long_pagebreak(
    tmp_path: Path, monkeypatch
) -> None:
    # 1 & 4: Shard epub_spine_hrefs resolution in read()/read_unit() without extraction cache,
    # plus printed page spanning >40 short blocks still resolving #p401.
    root = tmp_path / "books"
    short_verse = "".join(
        f"<p>Verse line {i:02d} {'unique_tail_marker' if i == 54 else 'common_line_padding_text_here'}.</p>"
        for i in range(55)
    )
    long_epub = _make_epub(
        root / "Long Page Book" / "long.epub",
        opf_path="OEBPS/content.opf",
        spine_docs={
            "xhtml/verse.xhtml": (
                '<h1 id="ch_verse">Long Verse Chapter</h1>'
                '<p><span epub:type="pagebreak" id="p401" title="401"/>Opening line on page 401.</p>'
                + short_verse
            )
        },
        title="Long Page Book",
    )
    lib = _seed_library(root, [{"title": "Long Page Book", "bookshare_id": "515151", "paths": [long_epub]}])

    # Remove extraction caches so read() and read_unit() MUST resolve epub_spine_hrefs from the work shard.
    for gz in (root / ".library" / "extractions").glob("*.json.gz"):
        gz.unlink()

    hit = lib.search("unique_tail_marker", engine="exact")["direct"][0]
    read_res = lib.read(hit["id"])
    assert read_res["bookshare_reader_url"] == build_bookshare_reader_url("515151", "xhtml/verse.xhtml#p401")

    full_unit = lib.read_unit(hit["unit_id"])
    pb_block = next(b for b in full_unit["blocks"] if "Opening line on page 401" in b["text"])
    tail_block = next(b for b in full_unit["blocks"] if "unique_tail_marker" in b["text"])
    assert tail_block["global_ordinal"] - pb_block["global_ordinal"] > 40
    # Verify resolve_block_bookshare_reader_url directly with empty fallback_blocks (must scan >40 blocks in shard).
    with lib._db() as db:
        assert (
            resolve_block_bookshare_reader_url(db, None, lib.book(hit["work_id"]), tail_block)
            == build_bookshare_reader_url("515151", "xhtml/verse.xhtml#p401")
        )
    unit_res = lib.read_unit(hit["unit_id"], anchor=tail_block["id"])
    assert unit_res["bookshare_reader_url"] == build_bookshare_reader_url("515151", "xhtml/verse.xhtml#p401")

    # 2: Encoded '#' in manifest href (decoded ZIP member 'chapter#1.xhtml') never splits as fragment.
    assert opf_relative_member("OEBPS/content.opf", "OEBPS/chapter#1.xhtml") is None
    assert spine_hrefs_from_extraction_metadata({"spine_hrefs": {"OEBPS/ch#1.xhtml": "ch#1.xhtml"}}) == {}

    hash_root = tmp_path / "hash_books"
    hash_epub = hash_root / "Hash File Book" / "hashfile.epub"
    hash_epub.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(hash_epub, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip", compress_type=ZIP_STORED)
        zf.writestr(
            "META-INF/container.xml",
            '<?xml version="1.0" encoding="utf-8"?>'
            '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles><rootfile full-path="OEBPS/content.opf" '
            'media-type="application/oebps-package+xml"/></rootfiles></container>',
        )
        zf.writestr(
            "OEBPS/content.opf",
            '<?xml version="1.0" encoding="utf-8"?>'
            '<package version="3.0" xmlns="http://www.idpf.org/2007/opf" unique-identifier="uid">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>Hash File Book</dc:title></metadata>'
            '<manifest>'
            '<item id="item_hash" href="chapter%231.xhtml" media-type="application/xhtml+xml"/>'
            '</manifest>'
            '<spine><itemref idref="item_hash"/></spine></package>',
        )
        zf.writestr(
            "OEBPS/chapter#1.xhtml",
            '<?xml version="1.0" encoding="utf-8"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>Hash</title></head>'
            '<body><h1 id="sec1">Hash Named Spine</h1><p>Amber beacon signal in hash named spine.</p></body></html>',
        )
    hash_lib = _seed_library(
        hash_root,
        [{"title": "Hash File Book", "bookshare_id": "626262", "paths": [hash_epub]}],
    )
    hash_hit = hash_lib.search("amber beacon signal", engine="exact")["direct"][0]
    assert hash_hit["bookshare_reader_url"] == "https://read.bookshare.org/?bookshareId=626262"
    assert "href=" not in hash_hit["bookshare_reader_url"]

    # 3: Ambiguous legacy multi-OPF package fallback omits ambiguous members cleanly.
    ambig = spine_hrefs_from_extraction_metadata(
        {
            "packages": [{"member": "content.opf"}, {"member": "sub/other.opf"}],
            "spine_members": ["cover.xhtml", "sub/ch1.xhtml"],
        }
    )
    assert ambig == {"cover.xhtml": "cover.xhtml"}
    disjoint = spine_hrefs_from_extraction_metadata(
        {
            "packages": [{"member": "OEBPS/content.opf"}, {"member": "ALT/other.opf"}],
            "spine_members": ["OEBPS/ch1.xhtml", "ALT/ch2.xhtml"],
        }
    )
    assert disjoint == {"OEBPS/ch1.xhtml": "ch1.xhtml", "ALT/ch2.xhtml": "ch2.xhtml"}

    # 5: Bookshare DOCX search skips full passage block decoding when no EPUB spine map exists.
    from book_library import block_records

    docx_root = tmp_path / "docx_books"
    bks_docx = _make_docx(docx_root / "Docx" / "doc.docx", ["Cedar Ridge", "Obsidian mast signal."])
    docx_lib = _seed_library(docx_root, [{"title": "Docx", "bookshare_id": "737373", "paths": [bks_docx]}])
    monkeypatch.setattr(
        block_records,
        "blocks_in_range",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("blocks_in_range should not run")),
    )
    docx_hit = docx_lib.search("obsidian mast signal", engine="exact")["direct"][0]
    assert docx_hit["bookshare_reader_url"] == "https://read.bookshare.org/?bookshareId=737373"

    # 6: Corrupt deflate stream (zlib.error) in legacy extraction cache falls back cleanly.
    work_id = lib.books()[0]["id"]
    with lib._db() as db:
        shard_path = db.shard_path(work_id)
    with open_sqlite(shard_path) as shard_db:
        shard_db.execute("DELETE FROM metadata WHERE key='epub_spine_hrefs'")
        shard_db.commit()
    cache_dir = root / ".library" / "extractions"
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_name = next(iter(lib.book(work_id)["files"]))["cache"]
    (cache_dir / cache_name).write_bytes(b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x02\xff\xff\xff\x00\x00\x00")
    degraded_read = lib.read(hit["id"])
    assert degraded_read["bookshare_reader_url"] == "https://read.bookshare.org/?bookshareId=515151"
