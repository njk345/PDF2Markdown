"""Non-PDF inputs: file-type detection, downloads, images, and Word/PowerPoint/HTML via Docling.

The Docling tests are skipped where Docling isn't installed (CI's fast job); the
`docling` CI job runs them.
"""
import asyncio
import importlib.util
import io
import os
import sys
import tempfile
import zipfile

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tests", "fakes"))
sys.path.insert(1, ROOT)

from src import formats  # noqa: E402
from src.download import DownloadError, download_file  # noqa: E402
from src.extract import Block, ConvertOptions  # noqa: E402
from tests.test_extract import FIX  # noqa: E402

needs_docling = pytest.mark.skipif(importlib.util.find_spec("docling") is None, reason="Docling not installed")


def _zip(names) -> str:
    fd, path = tempfile.mkstemp(suffix=".zip")
    os.close(fd)
    with zipfile.ZipFile(path, "w") as z:
        for n in names:
            z.writestr(n, "<x/>")
    return path


def test_sniff_extension():
    sniff = formats.sniff_extension
    assert sniff("x", b"%PDF-1.7\n") == ".pdf"
    assert sniff("x", b"\xef\xbb\xbf  %PDF-1.4") == ".pdf"
    assert sniff("x", b"\x89PNG\r\n\x1a\n....") == ".png"
    assert sniff("x", b"\xff\xd8\xff\xe0") == ".jpg"
    assert sniff("x", b"II*\x00abc") == ".tif"
    assert sniff("x", b"RIFF\x00\x00\x00\x00WEBPVP8 ") == ".webp"
    assert sniff("x", b"\n  <!DOCTYPE html><html>") == ".html"
    assert sniff("x", b"<div>hi</div>", "text/html; charset=utf-8") == ".html"
    assert sniff("x", b"plain words") is None
    docx, pptx, other = _zip(["word/document.xml"]), _zip(["ppt/presentation.xml"]), _zip(["a.txt"])
    try:
        assert sniff(docx, b"PK\x03\x04") == ".docx"
        assert sniff(pptx, b"PK\x03\x04") == ".pptx"
        assert sniff(other, b"PK\x03\x04") is None
    finally:
        for p in (docx, pptx, other):
            os.remove(p)


def test_split_pages_keeps_headings_with_their_section():
    blocks = [Block("heading", "# Title", level=1)]
    for i in range(6):
        blocks += [Block("heading", f"## Part {i}", level=2), Block("paragraph", "x" * 900)]
    pages = formats.split_pages(blocks, limit=2000)
    assert len(pages) > 1
    assert [b for p in pages for b in p] == blocks  # nothing lost or reordered
    for p in pages:
        assert p[-1].kind != "heading"  # no page ends on a heading
        assert sum(len(b.text) + 2 for b in p) <= 2000 or len(p) <= 2
    assert formats.split_pages([]) == [[]]
    huge = [Block("paragraph", "y" * 5000)]
    assert formats.split_pages(huge, limit=2000) == [huge]


def test_image_goes_through_ocr():
    import pypdfium2 as pdfium

    doc = pdfium.PdfDocument(FIX["scanned"])
    img = doc[0].render(scale=1).to_pil()  # the scan's embedded image, back out as a PNG
    doc.close()
    fd, path = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    img.save(path)
    try:
        result = formats.convert_document(path, ConvertOptions())
    finally:
        os.remove(path)
    assert result.page_count == 1
    assert result.pages[0].method == "ocr"
    assert len(result.pages[0].markdown) > 100
    assert formats.file_type(path) == "image"


class _Resp:
    def __init__(self, status, body, headers):
        self.status_code, self._body, self.headers = status, body, headers

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def aiter_bytes(self, n):
        for i in range(0, len(self._body), n):
            yield self._body[i:i + n]


class _Client:
    """Serves canned responses; a 403 unless the Authorization header is sent, for /private."""

    def __init__(self, routes):
        self.routes, self.seen = routes, []

    def stream(self, method, url, headers=None):
        self.seen.append((url, dict(headers or {})))
        status, body, ctype = self.routes[url]
        if status == 403 and "Authorization" in (headers or {}):
            status = 200
        return _Resp(status, body, {"content-type": ctype})


def test_download_names_file_by_detected_type(tmp_path, monkeypatch):
    with open(FIX["report"], "rb") as f:
        pdf = f.read()
    store = "https://api.apify.com/v2/key-value-stores/abc/records/upload"
    client = _Client({
        "https://x.test/a": (200, pdf, "application/octet-stream"),
        "https://x.test/page": (200, b"<html><body><h1>Hi</h1></body></html>", "text/html"),
        "https://x.test/zip": (200, b"PK\x03\x04garbage", "application/zip"),
        "https://x.test/gone": (404, b"", "text/plain"),
        store: (403, pdf, "application/pdf"),
    })
    run = lambda url: asyncio.run(download_file(client, url, 10_000_000, str(tmp_path)))  # noqa: E731
    assert run("https://x.test/a").endswith(".pdf")
    assert run("https://x.test/page").endswith(".html")
    for url, code in (("https://x.test/zip", "UNSUPPORTED_FORMAT"), ("https://x.test/gone", "DOWNLOAD_FAILED"),
                      ("ftp://x.test/a", "INVALID_URL")):
        with pytest.raises(DownloadError) as err:
            run(url)
        assert err.value.code == code
    with pytest.raises(DownloadError):
        run(store)  # private store record, no token
    monkeypatch.setenv("APIFY_TOKEN", "t0ken")
    assert run(store).endswith(".pdf")  # retried with the run's token
    assert client.seen[-1][1]["Authorization"] == "Bearer t0ken"
    with pytest.raises(DownloadError) as err:
        asyncio.run(download_file(client, "https://x.test/a", 100, str(tmp_path)))
    assert err.value.code == "TOO_LARGE"
    leftovers = [p for p in os.listdir(tmp_path) if p.endswith(".download")]
    assert not leftovers


@needs_docling
def test_docx_pptx_html(tmp_path):
    import subprocess

    from docx import Document
    from pptx import Presentation

    d = Document()
    d.add_heading("Quarterly Report", 0)
    d.add_heading("1. Revenue", 1)
    d.add_paragraph("Revenue grew 12% in the quarter. " * 30)
    t = d.add_table(rows=3, cols=3)
    for i, row in enumerate([["Segment", "Revenue", "Margin"], ["Retail", "$120M", "18%"], ["Cloud", "$80M", "31%"]]):
        for j, c in enumerate(row):
            t.cell(i, j).text = c
    d.add_paragraph("First point", style="List Bullet")
    docx = str(tmp_path / "r.docx")
    d.save(docx)

    p = Presentation()
    for k in range(3):
        s = p.slides.add_slide(p.slide_layouts[1])
        s.shapes.title.text = f"Slide {k + 1}"
        s.placeholders[1].text = f"Point A{k}\nPoint B{k}"
    pptx = str(tmp_path / "s.pptx")
    p.save(pptx)

    html = str(tmp_path / "g.html")
    with open(html, "w") as f:
        f.write("<html><body><h1>Guide</h1><p>Intro.</p><h2>Setup</h2><ul><li>One</li></ul>"
                "<table><tr><th>a</th><th>b</th></tr><tr><td>1</td><td>2</td></tr></table></body></html>")

    # Docling in a clean interpreter: the fake httpx on sys.path breaks huggingface_hub imports.
    code = (
        "import sys, json; sys.path.insert(0, %r)\n"
        "from src.formats import convert_document\n"
        "out = {}\n"
        "for path in sys.argv[1:]:\n"
        "    d = convert_document(path)\n"
        "    out[path[-4:]] = [d.page_count, d.metadata.get('title'), [[p.method, p.markdown] for p in d.pages]]\n"
        "print(json.dumps(out))\n"
    ) % ROOT
    res = subprocess.run([sys.executable, "-c", code, docx, pptx, html], capture_output=True, text=True,
                         timeout=600, check=True)
    import json
    out = json.loads(res.stdout.strip().splitlines()[-1])

    count, title, pages = out["docx"]
    md = "\n\n".join(m for _, m in pages)
    assert title == "Quarterly Report" and count >= 1
    assert "# Quarterly Report" in md and "## 1. Revenue" in md
    assert "| Retail | $120M | 18% |" in md
    assert "- First point" in md

    count, _, pages = out["pptx"]
    assert count == 3 and [m for m, _ in pages] == ["text"] * 3
    assert pages[1][1].startswith("## Slide 2") and "- Point A1" in pages[1][1]

    _, title, pages = out["html"]
    md = pages[0][1]
    assert title == "Guide" and "## Setup" in md and "| 1 | 2 |" in md
