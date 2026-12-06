"""Disposable browser-test library. No real books, worker, or paid providers."""
from __future__ import annotations

import atexit
import json
from pathlib import Path
import socket
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tests")]

from book_library.service import Library
from book_library.web import create_app
from book_library import review_ai
from test_service import docx

directory = TemporaryDirectory(prefix="reading-room-browser-")
atexit.register(directory.cleanup)
root = Path(directory.name)
source = docx(root / "The River" / "Source.docx", [
    ("Heading1", "Publication"), "The River and the Thread", "Jane Doe", "Example Press, 2024",
    ("Heading1", "A gathering"), "Copper birds gather beside the river. A thread connects their stories.",
    "A second line of poetry\ncontinues quietly.",
    '<script>window.sourceWasExecuted = true</script>',
    ("Heading1", "Another chapter"), "Silver bells mark the morning.",
])
bks_epub = root / "Harbor Lanterns" / "Harbor.epub"
bks_epub.parent.mkdir(parents=True, exist_ok=True)
with ZipFile(bks_epub, "w") as zf:
    zf.writestr("mimetype", "application/epub+zip")
    zf.writestr(
        "META-INF/container.xml",
        '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
        '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>'
        "</container>",
    )
    zf.writestr(
        "OEBPS/content.opf",
        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
        "<dc:title>Harbor Lanterns</dc:title><dc:creator>Jordan Vale</dc:creator>"
        "</metadata>"
        '<manifest><item id="ch4" href="xhtml/chapter004.xhtml" media-type="application/xhtml+xml"/></manifest>'
        '<spine><itemref idref="ch4"/></spine>'
        "</package>",
    )
    zf.writestr(
        "OEBPS/xhtml/chapter004.xhtml",
        '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">'
        "<head><title>Harbor Lanterns</title></head>"
        '<body><h1 id="ch4">Chapter Four</h1>'
        '<p><span epub:type="pagebreak" id="p100" title="100"/>'
        "Lantern harbor beacons shine across the quiet channel.</p></body></html>",
    )
bks_docx = docx(root / "Cedar Bridge" / "Cedar.docx", [
    ("Heading1", "Cedar Bridge"), "Cedar bridge archives preserve local ferry schedules.",
])
(root / ".catalog").mkdir()
(root / ".catalog" / "library.json").write_text(json.dumps({"books": [
    {"title": "The River and the Thread", "author": "Jane Doe", "folder": str(source.parent), "files": [{"path": str(source), "name": source.name, "format": "docx"}]},
    {"title": "Harbor Lanterns", "author": "Jordan Vale", "bookshare_id": "5551234", "folder": str(bks_epub.parent), "files": [{"path": str(bks_epub), "name": bks_epub.name, "format": "epub"}]},
    {"title": "Cedar Bridge", "author": "Morgan Reed", "bookshare_id": "5559876", "folder": str(bks_docx.parent), "files": [{"path": str(bks_docx), "name": bks_docx.name, "format": "docx"}]},
]}))
library = Library(root)
library.sync(semantic=False)
sample_intake = library.intake(source.parent, review_metadata=False)
from book_library import intake as intake_module
for _ in range(10):
    if not intake_module.run_next(library):
        break
library._local_base_url = "http://127.0.0.1:18767"
with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as _probe:
    _probe.bind(("127.0.0.1", 0))
    library._zotero_url = f"http://127.0.0.1:{_probe.getsockname()[1]}"
searches: list[dict] = []
original_search = library.search
original_sync = library.sync


def search(query, **kwargs):
    searches.append({"query": query, "requested_engine": kwargs.get("engine", "combined")})
    return original_search(query, **{**kwargs, "engine": "exact"})


def disabled_ai(*args, **kwargs):
    raise ValueError("Paid providers are disabled in the browser fixture.")


library.search = search
library.sync = lambda *args, **kwargs: original_sync(*args, **{**kwargs, "semantic": False})
review_ai.suggest = disabled_ai
app = create_app(library, enable_intake_worker=False)


@app.get("/__testing/state")
def observations():
    books_by_title = {b["title"]: b for b in library.books()}
    work = books_by_title["The River and the Thread"]
    hit = original_search("copper birds", engine="exact")["direct"][0]
    bks_epub_work = books_by_title["Harbor Lanterns"]
    bks_epub_hit = original_search("lantern harbor beacons", engine="exact")["direct"][0]
    from book_library import block_records
    with library._db() as db:
        unit_blocks = block_records.blocks_for_unit(db, bks_epub_hit["unit_id"])
    pb_block = next(b for b in unit_blocks if b.get("kind") == "pagebreak")
    bks_docx_work = books_by_title["Cedar Bridge"]
    bks_docx_hit = original_search("cedar bridge archives", engine="exact")["direct"][0]
    return {
        "searches": searches,
        "work_id": work["id"],
        "intake_id": sample_intake["id"],
        "hit": hit,
        "curation_count": len(library._curation()),
        "bookshare_epub": {
            "work_id": bks_epub_work["id"],
            "hit": bks_epub_hit,
            "page_anchor_id": pb_block["id"],
        },
        "bookshare_docx": {"work_id": bks_docx_work["id"], "hit": bks_docx_hit},
    }


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=18767)
