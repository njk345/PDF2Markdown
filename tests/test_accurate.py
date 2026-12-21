"""Accurate mode: page routing, merging and billing, with Docling replaced by a fake.

The real Docling path is exercised by test_docling_real when Docling is installed
(it isn't in CI's fast job, so that test is skipped there).
"""
import importlib.util
import json
import os
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tests", "fakes"))
sys.path.insert(1, ROOT)

import src.accurate as accurate  # noqa: E402
from src.extract import Block, ConvertOptions, PageResult, convert_pdf  # noqa: E402
from tests.test_extract import FIX  # noqa: E402


def page(n, method="text", *blocks):
    return PageResult(page=n, method=method, blocks=list(blocks))


def test_page_ranges():
    assert accurate.page_ranges([9, 1, 2, 3, 7, 10, 2]) == [(1, 3), (7, 7), (9, 10)]
    assert accurate.page_ranges([]) == []


def test_auto_routing_picks_tables_missed_tables_and_scans():
    table = Block("table", "| a |\n| --- |", rows=[["a"]])
    assert accurate.wants_accurate(page(1, "text", table))
    assert accurate.wants_accurate(page(2, "text", Block("paragraph", "Table 3: Variations on the model.")))
    assert accurate.wants_accurate(page(3, "ocr", Block("paragraph", "scanned words")))
    assert not accurate.wants_accurate(page(4, "text", Block("paragraph", "Just prose about tables.")))
    assert not accurate.wants_accurate(page(5, "empty"))


class FakeConverter:
    """Stands in for Docling: returns one heading and one table per requested page."""

    def __init__(self, calls, fail=False):
        self.calls, self.fail = calls, fail

    def convert(self, path, page_range, raises_on_error=False):
        self.calls.append(page_range)
        if self.fail:
            raise RuntimeError("model crashed")
        return self

    @property
    def document(self):
        return self


@pytest.fixture
def fake_docling(monkeypatch):
    calls = []
    state = {"fail": False}
    monkeypatch.setattr(accurate, "_converter", lambda ocr, langs: FakeConverter(calls, state["fail"]))

    def blocks(doc):
        start, end = calls[-1]
        return {n: [Block("heading", f"## Docling page {n}", level=2),
                    Block("table", "| x | y |\n| --- | --- |\n| 1 | 2 |", rows=[["x", "y"], ["1", "2"]])]
                for n in range(start, end + 1)}

    monkeypatch.setattr(accurate, "document_blocks", blocks)
    return calls, state


def test_auto_mode_upgrades_only_table_pages(fake_docling):
    calls, _ = fake_docling
    fast = convert_pdf(FIX["report"])
    doc = convert_pdf(FIX["report"], ConvertOptions(accuracy="auto"))
    table_pages = [p.page for p in fast.pages if p.tables]
    assert table_pages, "fixture should have a table page"
    assert [p.page for p in doc.pages if p.method == "accurate"] == table_pages
    for fp, p in zip(fast.pages, doc.pages):
        if p.method != "accurate":
            assert p.markdown == fp.markdown  # untouched pages keep the fast result
    assert doc.pages[table_pages[0] - 1].tables == [[["x", "y"], ["1", "2"]]]


def test_accurate_mode_sends_every_non_empty_page(fake_docling):
    calls, _ = fake_docling
    doc = convert_pdf(FIX["report"], ConvertOptions(accuracy="accurate"))
    assert all(p.method == "accurate" for p in doc.pages)
    assert calls == [(1, len(doc.pages))]  # one contiguous range, one Docling call


def test_scattered_pages_go_through_one_subset_pdf(fake_docling):
    calls, _ = fake_docling
    fast = convert_pdf(FIX["report"]).pages
    merged = accurate.convert_pages(FIX["report"], fast, [1, 3], "eng")
    assert calls == [(1, 2)]  # pages 1 and 3 as a 2-page subset, one Docling call
    assert [p.method for p in merged] == ["accurate", "text", "accurate", "text"]
    assert merged[0].blocks[0].text == "## Docling page 1"
    assert merged[2].blocks[0].text == "## Docling page 2"  # subset page 2 is original page 3


def test_docling_failure_falls_back_to_fast(fake_docling):
    _, state = fake_docling
    state["fail"] = True
    fast = convert_pdf(FIX["report"])
    doc = convert_pdf(FIX["report"], ConvertOptions(accuracy="accurate"))
    assert [p.markdown for p in doc.pages] == [p.markdown for p in fast.pages]
    assert all(p.method != "accurate" for p in doc.pages)


def test_actor_bills_accurate_pages(fake_docling, monkeypatch):
    from tests.test_main import run
    monkeypatch.setenv("ACTOR_MEMORY_MBYTES", "8192")
    a = run({"urls": ["https://example.com/report.pdf"], "accuracy": "auto"})
    billed = {}
    for event, n in a.charges:
        billed[event] = billed.get(event, 0) + n
    s = a.kv["SUMMARY"]
    assert billed.get("page-accurate") == s["pagesAccurate"] >= 1
    assert billed.get("page-text", 0) == s["pagesText"]
    assert s["pagesAccurate"] + s["pagesText"] == 4


def test_actor_falls_back_to_fast_with_little_memory(fake_docling, monkeypatch):
    from tests.test_main import run
    calls, _ = fake_docling
    monkeypatch.setenv("ACTOR_MEMORY_MBYTES", "2048")
    a = run({"urls": ["https://example.com/report.pdf"], "accuracy": "accurate"})
    assert not calls
    assert {e for e, _ in a.charges} == {"page-text"}
    assert a.kv["SUMMARY"]["pagesAccurate"] == 0


@pytest.mark.skipif(importlib.util.find_spec("docling") is None, reason="Docling not installed")
def test_docling_real():
    # Run in a clean interpreter: the fake httpx used by the other tests breaks huggingface_hub.
    code = (
        "import sys, json; sys.path.insert(0, %r)\n"
        "from src.extract import convert_pdf, ConvertOptions\n"
        "doc = convert_pdf(%r, ConvertOptions(accuracy='accurate'))\n"
        "print(json.dumps([[p.method, len(p.tables), sum(b.kind == 'heading' for b in p.blocks)] for p in doc.pages]))\n"
    ) % (ROOT, FIX["report"])
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=600, check=True)
    pages = json.loads(out.stdout.strip().splitlines()[-1])
    upgraded = [p for p in pages if p[0] == "accurate"]
    assert upgraded, "Docling should convert the report's pages: " + out.stderr[-2000:]
    assert any(p[1] for p in upgraded)
    assert any(p[2] for p in upgraded)
