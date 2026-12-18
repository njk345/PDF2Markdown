"""Regression tests for layouts found in real documents (annual reports, arXiv papers, scans)."""
import os
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.extract import _fold_header_rows, _is_bold, _tidy_table, convert_pdf  # noqa: E402
from tests.fixtures import build_quality  # noqa: E402

FIX = build_quality(os.path.join(tempfile.gettempdir(), "pdf-actor-quality"))


@pytest.fixture(scope="module")
def layouts():
    return convert_pdf(FIX["layouts"])


def test_body_size_is_per_page():
    doc = convert_pdf(FIX["mixed"])
    letter = doc.pages[0].markdown
    assert letter.startswith("# Letter to Shareholders")
    assert letter.count("#") == 1, "letter paragraphs were turned into headings"
    assert "Dear shareholders" in letter


def test_borderless_table_with_currency_and_two_row_header(layouts):
    page = layouts.pages[0]
    assert page.tables, "borderless table not detected"
    rows = page.tables[0]
    assert rows[0] == ["", "2023 Amount", "2023 %", "2022 Amount", "2022 %"]
    assert rows[1] == ["Premiums written", "$22,360", "", "$16,962", ""]
    assert rows[2] == ["Premiums earned", "$21,938", "100.0", "$16,040", "100.0"]
    assert rows[4][3] == "$(237)"
    assert "Premiums written rose" in page.markdown


def test_dot_leaders(layouts):
    md = layouts.pages[0].markdown
    assert "- Chairman's Letter … 3" in md
    assert "- Risk Factors … K-25" in md
    assert ". . ." not in md


def test_superscript_and_real_hyphen(layouts):
    md = layouts.pages[0].markdown
    assert "3.3 · 10^18 FLOPs" in md
    assert "English-to-German" in md


def test_figure_labels_dropped_caption_kept(layouts):
    page = layouts.pages[1]
    md = page.markdown
    assert not page.tables, "a plot was detected as a table"
    assert "Figure 1. Training error of plain and residual networks." in md
    assert "plain-34" not in md and "iter. (1e4)" not in md
    assert "RIGHTTEXT The right column carries on" in md


def test_tilted_scan_table_and_page_number():
    doc = convert_pdf(FIX["scanned_table"])
    page = doc.pages[0]
    assert page.method == "ocr"
    assert page.markdown.startswith("# Quarterly Sales")
    assert page.tables, "table on the scan not detected"
    rows = page.tables[0]
    assert rows[0] == ["Region", "Spring", "Summer", "Autumn"]
    assert ["West", "2,310", "2,280", "2,465"] in rows
    assert not page.markdown.rstrip().endswith("7"), "page number kept"


def test_bold_font_names():
    assert _is_bold("ABCDEF+NimbusRomNo9L-Medi")
    assert _is_bold("CMBX10")
    assert _is_bold("Arial-BoldMT")
    assert not _is_bold("NimbusRomNo9L-Regu")
    assert not _is_bold("CMR10")


def test_tidy_table_merges_symbol_and_paren_columns():
    rows = [["", "2023", "", "", "2022", "", "", ""],
            ["", "Amount", "", "%", "Amount", "", "", "%"],
            ["Earnings", "$", "354", "", "$", "(237", ")", ""],
            ["Benefits", "", "3,593", "70.8", "", "4,112", "", "84.1"]]
    out = _tidy_table(rows)
    assert out[0] == ["", "2023 Amount", "2023 %", "2022 Amount", "2022 %"]
    assert out[1] == ["Earnings", "$354", "", "$(237)", ""]


def test_wrapped_header_label_is_joined():
    rows = [["Layer Type", "Complexity", "Sequential", "Path"],
            ["", "", "Operations", ""],
            ["Self-Attention", "O(1)", "O(1)", "O(1)"],
            ["Recurrent", "O(n)", "O(n)", "O(n)"]]
    assert _fold_header_rows(rows)[0] == ["Layer Type", "Complexity", "Sequential Operations", "Path"]
