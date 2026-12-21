"""Apify Actor: PDF to Markdown Pro (tables, OCR, RAG chunks).

Billing (pay per event), charged only for pages that produced content:
  page-text  a page converted from its text layer
  page-ocr   a scanned page converted with OCR
  page-accurate  a page re-converted with the Docling layout and table models (accuracy auto/accurate)
Empty pages, failed downloads and unreadable files are free.
"""
from __future__ import annotations

import asyncio
import math
import os
import tempfile
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from itertools import groupby

import httpx
from apify import Actor

from .chunking import chunk_pages, estimate_tokens
from .download import DownloadError, download_file, file_name_from_url
from .extract import ConvertOptions, DocumentResult, PdfError
from .formats import convert_document, file_type

EVENT_FOR_METHOD = {"text": "page-text", "ocr": "page-ocr", "accurate": "page-accurate"}
METHOD_SUMMARY_KEY = {"text": "pagesText", "ocr": "pagesOcr", "accurate": "pagesAccurate"}
CHEAPEST_EVENT = "page-text"
MIN_ACCURATE_MEMORY_MB = 4096  # Docling peaks at about 2.6 GB per worker


class Budget:
    """Wraps Apify's pay-per-event charging so the Actor stops cleanly at the user's spending limit."""

    def __init__(self) -> None:
        self.manager = Actor.get_charging_manager()
        try:
            self.enabled = bool(self.manager.get_pricing_info().is_pay_per_event)
        except Exception:
            self.enabled = False
        self.exhausted = False

    def pages_left(self) -> float:
        """Upper bound on pages the user can still pay for (inf when there's no limit)."""
        if not self.enabled:
            return math.inf
        try:
            n = self.manager.calculate_max_event_charge_count_within_limit(CHEAPEST_EVENT)
        except Exception:
            return math.inf
        return math.inf if n is None else n

    async def charge(self, pages) -> list:
        """Charge pages in order; return the pages the user actually paid for (plus free empty pages)."""
        if not self.enabled:
            return list(pages)
        kept = []
        for event, run in groupby(pages, key=lambda p: EVENT_FOR_METHOD.get(p.method)):
            run = list(run)
            if event is None:  # empty pages are free
                kept.extend(run)
                continue
            result = await Actor.charge(event_name=event, count=len(run))
            paid = result.charged_count if result.charged_count is not None else len(run)
            kept.extend(run[:paid])
            if paid < len(run):
                self.exhausted = True
                break
        return kept


def read_input(raw: dict) -> dict:
    urls = []
    for u in [*(raw.get("urls") or []), *(raw.get("files") or [])]:
        u = (u.get("url") if isinstance(u, dict) else u) or ""
        u = u.strip()
        if u and u not in urls:
            urls.append(u)
    mode = raw.get("outputMode") or "pages"
    if mode not in ("pages", "document", "chunks"):
        mode = "pages"
    ocr = raw.get("ocr") or "auto"
    if ocr not in ("auto", "off", "force"):
        ocr = "auto"
    accuracy = raw.get("accuracy") or "fast"
    if accuracy not in ("fast", "auto", "accurate"):
        accuracy = "fast"
    return {
        "urls": urls,
        "accuracy": accuracy,
        "mode": mode,
        "ocr": ocr,
        "ocr_languages": (raw.get("ocrLanguages") or "eng").replace(",", "+").replace(" ", ""),
        "pages": raw.get("pages") or None,
        "max_pages": int(raw.get("maxPagesPerPdf") or 300),
        "tables_json": raw.get("includeTablesJson", True),
        "chunk_tokens": int(raw.get("chunkSize") or 800),
        "chunk_overlap": int(raw.get("chunkOverlap") if raw.get("chunkOverlap") is not None else 100),
        "max_bytes": int(raw.get("maxFileSizeMb") or 100) * 1_000_000,
        "concurrency": int(raw.get("maxConcurrency") or 0),
    }


def build_items(url: str, doc: DocumentResult, pages, cfg: dict, ftype: str = "pdf") -> list[dict]:
    base = {"url": url, "fileName": file_name_from_url(url), "fileType": ftype, "pageCount": doc.page_count}
    if doc.metadata.get("title"):
        base["title"] = doc.metadata["title"]

    if cfg["mode"] == "pages":
        items = []
        for p in pages:
            md = p.markdown
            item = {**base, "page": p.page, "method": p.method, "markdown": md,
                    "charCount": len(md), "tokenEstimate": estimate_tokens(md)}
            if cfg["tables_json"] and p.tables:
                item["tables"] = [{"rows": rows} for rows in p.tables]
            if p.ocr_confidence is not None:
                item["ocrConfidence"] = p.ocr_confidence
            items.append(item)
        return items

    if cfg["mode"] == "document":
        md = "\n\n".join(f"<!-- page {p.page} -->\n\n{p.markdown}" if p.markdown else f"<!-- page {p.page} -->" for p in pages)
        item = {**base, "pagesConverted": len(pages), "markdown": md, "charCount": len(md),
                "tokenEstimate": estimate_tokens(md), "metadata": doc.metadata,
                "methods": {m: sum(1 for p in pages if p.method == m) for m in ("text", "ocr", "accurate", "empty")}}
        if cfg["tables_json"]:
            item["tables"] = [{"page": p.page, "rows": rows} for p in pages for rows in p.tables]
        return [item]

    chunks = chunk_pages(pages, cfg["chunk_tokens"], cfg["chunk_overlap"])
    return [
        {**base, "chunkIndex": i, "chunkCount": len(chunks), "pageStart": c.page_start, "pageEnd": c.page_end,
         "headings": c.headings, "text": c.text, "tokenEstimate": c.tokens}
        for i, c in enumerate(chunks)
    ]


def error_item(url: str, code: str, message: str) -> dict:
    return {"url": url, "fileName": file_name_from_url(url), "error": message, "errorCode": code}


class WorkerPool:
    """Process pool that replaces itself if a worker dies (e.g. out of memory on a huge PDF)."""

    def __init__(self, workers: int) -> None:
        self.workers = workers
        self.pool = ProcessPoolExecutor(max_workers=workers)

    async def run(self, fn, *args):
        pool = self.pool
        try:
            return await asyncio.get_running_loop().run_in_executor(pool, fn, *args)
        except BrokenProcessPool:
            if self.pool is pool:
                Actor.log.warning("A worker process died (often out of memory); starting a fresh pool.")
                pool.shutdown(wait=False, cancel_futures=True)
                self.pool = ProcessPoolExecutor(max_workers=self.workers)
            raise

    def shutdown(self) -> None:
        self.pool.shutdown(wait=True)


def memory_mb() -> int:
    return int(os.environ.get("ACTOR_MEMORY_MBYTES") or os.environ.get("APIFY_MEMORY_MBYTES") or 2048)


def worker_count(requested: int, accuracy: str = "fast") -> int:
    if requested > 0:
        return min(requested, 16)
    mem = memory_mb()
    if accuracy != "fast":
        # Docling's models need about 2.5 GB per worker; give each one 8 GB (2 CPU cores on Apify).
        return max(1, min(8, mem // 8192))
    # Apify gives one CPU core per 4 GB of memory; use about one worker per 2 GB.
    return max(1, min(8, mem // 2048))


def docling_threads(workers: int) -> int:
    """Torch threads per worker: share the run's CPU cores (one per 4 GB on Apify) between workers."""
    cores = max(1, memory_mb() // 4096)
    return max(1, cores // max(1, workers))


async def main() -> None:
    async with Actor:
        cfg = read_input(await Actor.get_input() or {})
        if not cfg["urls"]:
            await Actor.fail(status_message="Add at least one document URL in 'urls' or upload a file in 'files'.")
            return

        budget = Budget()
        summary = {"pdfsRequested": len(cfg["urls"]), "pdfsConverted": 0, "pdfsFailed": 0,
                   "pagesText": 0, "pagesOcr": 0, "pagesAccurate": 0, "pagesEmpty": 0, "stoppedAtSpendingLimit": False}
        if cfg["accuracy"] != "fast" and memory_mb() < MIN_ACCURATE_MEMORY_MB:
            Actor.log.warning(f"accuracy={cfg['accuracy']} needs at least {MIN_ACCURATE_MEMORY_MB // 1024} GB of memory "
                              f"(8 GB or more recommended); this run has {memory_mb()} MB, so it uses fast mode.")
            cfg["accuracy"] = "fast"
        workers = worker_count(cfg["concurrency"], cfg["accuracy"])
        if cfg["accuracy"] != "fast":
            os.environ.setdefault("DOCLING_THREADS", str(docling_threads(workers)))  # inherited by workers
        Actor.log.info(f"Converting {len(cfg['urls'])} file(s) with {workers} worker(s), mode={cfg['mode']}, "
                       f"ocr={cfg['ocr']}, accuracy={cfg['accuracy']}")

        semaphore = asyncio.Semaphore(workers)
        lock = asyncio.Lock()
        tmp_dir = tempfile.mkdtemp(prefix="pdfs-")

        async def handle(url: str, client: httpx.AsyncClient, pool: WorkerPool) -> None:
            async with semaphore:
                if budget.exhausted or budget.pages_left() <= 0:
                    budget.exhausted = True
                    return
                try:
                    path = await download_file(client, url, cfg["max_bytes"], tmp_dir)
                except DownloadError as exc:
                    await Actor.push_data(error_item(url, exc.code, str(exc)))
                    summary["pdfsFailed"] += 1
                    return
                try:
                    left = budget.pages_left()
                    max_pages = cfg["max_pages"] if left == math.inf else max(1, min(cfg["max_pages"], int(left)))
                    opts = ConvertOptions(ocr=cfg["ocr"], ocr_languages=cfg["ocr_languages"],
                                          pages=cfg["pages"], max_pages=max_pages, accuracy=cfg["accuracy"])
                    doc = await pool.run(convert_document, path, opts)
                except PdfError as exc:
                    await Actor.push_data(error_item(url, exc.code, str(exc)))
                    summary["pdfsFailed"] += 1
                    return
                except BrokenProcessPool:
                    await Actor.push_data(error_item(
                        url, "OUT_OF_MEMORY", "The converter ran out of memory on this file. Try a run with more memory "
                        "or a smaller page range."))
                    summary["pdfsFailed"] += 1
                    return
                except Exception as exc:  # never let one bad file kill the run
                    Actor.log.exception(f"Unexpected error on {url}")
                    await Actor.push_data(error_item(url, "CONVERSION_FAILED", f"Conversion failed ({type(exc).__name__})."))
                    summary["pdfsFailed"] += 1
                    return
                finally:
                    if os.path.exists(path):
                        os.remove(path)

                async with lock:  # charge and push one document at a time
                    pages = await budget.charge(doc.pages)
                    if not pages:
                        return
                    await Actor.push_data(build_items(url, doc, pages, cfg, file_type(path)))
                    summary["pdfsConverted"] += 1
                    for p in pages:
                        key = METHOD_SUMMARY_KEY.get(p.method, "pagesEmpty")
                        summary[key] += 1
                    done = summary["pdfsConverted"] + summary["pdfsFailed"]
                    await Actor.set_status_message(
                        f"{done}/{len(cfg['urls'])} files done, "
                        f"{summary['pagesText'] + summary['pagesOcr'] + summary['pagesAccurate']} pages converted"
                    )

        timeout = httpx.Timeout(60.0, connect=15.0)
        pool = WorkerPool(workers)
        try:
            async with httpx.AsyncClient(follow_redirects=True, timeout=timeout) as client:
                await asyncio.gather(*(handle(u, client, pool) for u in cfg["urls"]))
        finally:
            pool.shutdown()

        summary["stoppedAtSpendingLimit"] = budget.exhausted
        await Actor.set_value("SUMMARY", summary)
        msg = (f"Done: {summary['pdfsConverted']} files converted, {summary['pdfsFailed']} failed, "
               f"{summary['pagesText']} text pages, {summary['pagesOcr']} OCR pages, "
               f"{summary['pagesAccurate']} accurate pages.")
        if budget.exhausted:
            msg += " Stopped at your spending limit."
        Actor.log.info(msg)
        await Actor.set_status_message(msg)
