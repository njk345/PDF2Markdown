"""Run with:  python -m pytest -q tests   (from the project root)"""
import os
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.chunking import chunk_pages  # noqa: E402
from src.extract import ConvertOptions, PdfError, convert_pdf, parse_page_selection  # noqa: E402
from tests.fixtures import build_all  # noqa: E402

FIX = build_all(os.path.join(tempfile.gettempdir(), "pdf-actor-fixtures"))


@pytest.fixture(scope="module")
def report():
    return convert_pdf(FIX["report"])


def test_headings_and_title(report):
    md = report.pages[0].markdown
    assert md.startswith("# Annual Report 2026")
    assert "## Business Overview" in md
    assert "### Key Risks" in md  # bold body-size line promoted to a heading


def test_dehyphenation_and_paragraphs(report):
    md = report.pages[0].markdown
    assert "strong performance in every segment" in md
    assert "perfor-" not in md


def test_lists(report):
    md = report.pages[0].markdown
    assert "- Interest rates may stay higher for longer than planned, which would raise our funding costs." in md
    assert "- Supply chain delays." in md
    assert "1. Review pricing quarterly." in md
    assert "2. Hedge currency exposure." in md


def test_headers_footers_removed(report):
    for p in report.pages:
        assert "Confidential" not in p.markdown
        assert "Page " not in p.markdown


def test_table(report):
    page = report.pages[1]
    assert page.tables, "table not detected"
    rows = page.tables[0]
    assert rows[0] == ["Segment", "Revenue", "Margin"]
    assert rows[2][0] == "Wholesale | B2B"
    assert "| Segment | Revenue | Margin |" in page.markdown
    assert "Wholesale \\| B2B" in page.markdown  # pipe escaped inside the Markdown table
    assert page.markdown.index("## Segment Results") < page.markdown.index("| Segment |")


def test_two_columns_read_in_order(report):
    md = report.pages[2].markdown
    assert md.startswith("## Regional Detail")
    left_last = md.rfind("LEFTCOL")
    right_first = md.find("RIGHTCOL")
    assert left_last != -1 and right_first != -1
    assert left_last < right_first, "right column text appeared before the left column finished"


def test_ocr_scanned_page():
    doc = convert_pdf(FIX["scanned"])
    p = doc.pages[0]
    assert p.method == "ocr"
    assert "Invoice Summary" in p.markdown
    assert "4,250" in p.markdown
    assert p.ocr_confidence and p.ocr_confidence > 0.7


def test_ocr_off_gives_empty_free_page():
    doc = convert_pdf(FIX["scanned"], ConvertOptions(ocr="off"))
    assert doc.pages[0].method == "empty"


def test_page_selection():
    assert parse_page_selection("1-3, 7, 10-", 12) == [1, 2, 3, 7, 10, 11, 12]
    assert parse_page_selection("", 3) == [1, 2, 3]
    doc = convert_pdf(FIX["report"], ConvertOptions(pages="2"))
    assert [p.page for p in doc.pages] == [2]
    with pytest.raises(PdfError):
        parse_page_selection("abc", 5)


def test_encrypted_and_corrupt():
    with pytest.raises(PdfError) as e:
        convert_pdf(FIX["encrypted"])
    assert e.value.code == "ENCRYPTED"
    with pytest.raises(PdfError) as e:
        convert_pdf(FIX["garbage"])
    assert e.value.code in ("CORRUPT_PDF", "EMPTY_PDF")


def test_chunks(report):
    chunks = chunk_pages(report.pages, chunk_tokens=120, overlap_tokens=20)
    assert len(chunks) >= 3
    assert all(c.tokens <= 160 for c in chunks)
    assert any(c.headings and c.headings[0] == "Annual Report 2026" for c in chunks)
    assert any("Regional Detail" in c.headings for c in chunks)
    assert chunks[0].page_start == 1 and chunks[-1].page_end == 4
