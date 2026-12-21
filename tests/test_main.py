"""End-to-end test of the Actor flow (input -> download -> convert -> charge -> output)
using offline fakes for the Apify SDK and httpx."""
import asyncio
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tests", "fakes"))  # fake apify + httpx first
sys.path.insert(1, ROOT)

import src.main as actor_main  # noqa: E402
from apify import Actor  # noqa: E402  (the fake)
from src.download import DownloadError, looks_like_pdf  # noqa: E402
from tests.test_extract import FIX  # noqa: E402

URLS = {
    "https://example.com/report.pdf": FIX["report"],
    "https://example.com/scan.pdf": FIX["scanned"],
    "https://example.com/locked.pdf": FIX["encrypted"],
}


async def fake_download(client, url, max_bytes, dest_dir):
    if url not in URLS:
        raise DownloadError("DOWNLOAD_FAILED", "The server answered HTTP 404.")
    fd, path = tempfile.mkstemp(suffix=os.path.splitext(URLS[url])[1], dir=dest_dir)
    os.close(fd)
    shutil.copy(URLS[url], path)
    return path


actor_main.download_file = fake_download


def run(actor_input, **kwargs):
    Actor.reset(actor_input, **kwargs)
    asyncio.run(actor_main.main())
    return Actor


def test_pages_mode_bills_only_converted_pages():
    a = run({"urls": list(URLS) + ["https://example.com/missing.pdf"], "maxConcurrency": 2})
    pages = [i for i in a.dataset if "page" in i]
    errors = {i["url"]: i["errorCode"] for i in a.dataset if "errorCode" in i}
    assert len(pages) == 5  # 4 report pages + 1 scanned page
    assert errors == {"https://example.com/locked.pdf": "ENCRYPTED", "https://example.com/missing.pdf": "DOWNLOAD_FAILED"}
    billed = {}
    for event, n in a.charges:
        billed[event] = billed.get(event, 0) + n
    assert billed == {"page-text": 4, "page-ocr": 1}
    s = a.kv["SUMMARY"]
    assert (s["pdfsConverted"], s["pdfsFailed"], s["pagesText"], s["pagesOcr"]) == (2, 2, 4, 1)
    assert not s["stoppedAtSpendingLimit"]
    report_p2 = next(i for i in pages if i["fileName"] == "report.pdf" and i["page"] == 2)
    assert report_p2["tables"][0]["rows"][0] == ["Segment", "Revenue", "Margin"]
    scan = next(i for i in pages if i["fileName"] == "scan.pdf")
    assert scan["method"] == "ocr" and "ocrConfidence" in scan


def test_spending_limit_stops_cleanly():
    # Budget for exactly 2 text pages: output must stop at 2 paid pages, never more.
    a = run({"urls": ["https://example.com/report.pdf", "https://example.com/scan.pdf"], "maxConcurrency": 1},
            limit_usd=0.0016)
    pages = [i for i in a.dataset if "page" in i]
    assert len(pages) == 2
    assert sum(n for _, n in a.charges) == 2
    assert a.spent_usd <= 0.0016 + 1e-12
    assert a.kv["SUMMARY"]["stoppedAtSpendingLimit"]


def test_document_and_chunk_modes():
    a = run({"urls": ["https://example.com/report.pdf"], "outputMode": "document"})
    assert len(a.dataset) == 1
    doc = a.dataset[0]
    assert doc["pagesConverted"] == 4 and doc["methods"]["text"] == 4
    assert "<!-- page 3 -->" in doc["markdown"] and doc["tables"][0]["page"] == 2

    a = run({"urls": ["https://example.com/report.pdf"], "outputMode": "chunks", "chunkSize": 120, "chunkOverlap": 20})
    assert len(a.dataset) >= 3
    assert all(i["chunkCount"] == len(a.dataset) for i in a.dataset)
    assert a.dataset[0]["headings"][0] == "Annual Report 2026"


def test_no_ppe_means_no_charges_and_empty_input_fails():
    a = run({"urls": ["https://example.com/report.pdf"]}, ppe=False)
    assert a.charges == [] and len(a.dataset) == 4
    a = run({"urls": []})
    assert a.failed and "document URL" in a.failed


def test_pdf_sniffing():
    assert looks_like_pdf(b"%PDF-1.7\n...")
    assert looks_like_pdf(b"\xef\xbb\xbf  %PDF-1.4")
    assert not looks_like_pdf(b"<!DOCTYPE html><html>")


def _die():
    os._exit(1)


def test_worker_pool_recovers_after_a_crash():
    from concurrent.futures.process import BrokenProcessPool

    async def go():
        pool = actor_main.WorkerPool(1)
        try:
            try:
                await pool.run(_die)
                raise AssertionError("expected the pool to break")
            except BrokenProcessPool:
                pass
            return await pool.run(pow, 2, 10)  # the replacement pool keeps working
        finally:
            pool.shutdown()

    assert asyncio.run(go()) == 1024


def test_uploaded_image_is_ocrd_and_billed_as_ocr(tmp_path):
    import pypdfium2 as pdfium

    pdf = pdfium.PdfDocument(FIX["scanned"])
    png = str(tmp_path / "scan.png")
    pdf[0].render(scale=1).to_pil().save(png)
    pdf.close()
    upload = "https://api.apify.com/v2/key-value-stores/abc/records/scan-upload"
    URLS[upload] = png
    try:
        a = run({"files": [upload]})
    finally:
        del URLS[upload]
    (item,) = a.dataset
    assert item["fileType"] == "image" and item["method"] == "ocr"
    assert a.charges == [("page-ocr", 1)]
