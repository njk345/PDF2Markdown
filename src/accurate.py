"""Accurate mode: re-convert selected pages with Docling's layout and table models.

Docling (MIT licence) runs a layout model and TableFormer on CPU. It is much slower and
heavier than the heuristic engine in extract.py (about 3-5 s per page on 2 cores and 2.5 GB per worker), so the
Actor only sends it the pages that need it: in `auto` mode, pages with tables, table captions
the fast pass couldn't turn into a table, and scanned pages.

Docling is imported lazily so fast-mode runs and the unit tests never load torch.
"""
from __future__ import annotations

import os
import re
import tempfile

from .extract import Block, PageResult, _table_markdown

# Docling labels we turn into Markdown; anything else (pictures, page headers/footers) is skipped.
_TEXT_LABELS = {"text", "paragraph", "caption", "footnote", "reference", "code", "formula", "checkbox_selected",
                "checkbox_unselected", "key_value_region"}
_TABLE_CAPTION_RE = re.compile(r"^(\*\*)?\s*table\s+[0-9ivx]+\b", re.IGNORECASE)
_MAX_HEADING_LEVEL = 3

_converters: dict[tuple, object] = {}


def wants_accurate(page: PageResult) -> bool:
    """auto mode: does this fast-pass page benefit from the layout model?"""
    if page.method == "ocr":
        return True  # scans: layout model adds tables and structure to the OCR text
    if page.method != "text":
        return False
    if any(b.kind == "table" for b in page.blocks):
        return True
    # A table caption with no table under it usually means the fast pass missed the table.
    return any(b.kind == "paragraph" and _TABLE_CAPTION_RE.match(b.text) for b in page.blocks)


def page_ranges(pages: list[int]) -> list[tuple[int, int]]:
    """[1, 2, 3, 7, 9, 10] -> [(1, 3), (7, 7), (9, 10)]"""
    ranges: list[tuple[int, int]] = []
    for p in sorted(set(pages)):
        if ranges and p == ranges[-1][1] + 1:
            ranges[-1] = (ranges[-1][0], p)
        else:
            ranges.append((p, p))
    return ranges


def _converter(ocr: bool, languages: str):
    """One Docling converter per (ocr, languages), kept for the life of the worker process."""
    key = (ocr, languages if ocr else "")
    if key in _converters:
        return _converters[key]

    from docling.datamodel.accelerator_options import AcceleratorOptions
    from docling.datamodel.base_models import InputFormat
    from docling.datamodel.pipeline_options import (HeadingHierarchyOptions, PdfPipelineOptions,
                                                    TesseractCliOcrOptions)
    from docling.document_converter import DocumentConverter, PdfFormatOption

    opts = PdfPipelineOptions(do_table_structure=True, do_ocr=ocr)
    # TableFormer's fast mode halves the time on table-heavy pages and scored the same as its
    # accurate mode on our benchmark; DOCLING_TABLE_MODE=accurate switches back.
    from docling.datamodel.pipeline_options import TableFormerMode
    accurate_tables = os.environ.get("DOCLING_TABLE_MODE", "").lower() == "accurate"
    opts.table_structure_options.mode = TableFormerMode.ACCURATE if accurate_tables else TableFormerMode.FAST
    opts.heading_hierarchy_options = HeadingHierarchyOptions(enabled=True)
    opts.accelerator_options = AcceleratorOptions(device="cpu", num_threads=int(os.environ.get("DOCLING_THREADS") or 2))
    if os.environ.get("DOCLING_ARTIFACTS_PATH"):
        opts.artifacts_path = os.environ["DOCLING_ARTIFACTS_PATH"]  # models baked into the Docker image
    if ocr:
        langs = [lang for lang in languages.split("+") if lang] or ["eng"]
        opts.ocr_options = TesseractCliOcrOptions(lang=langs, force_full_page_ocr=True)
    conv = DocumentConverter(format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=opts)})
    _converters[key] = conv
    return conv


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _table_rows(table, doc) -> list[list[str]]:
    grid = getattr(getattr(table, "data", None), "grid", None) or []
    rows = [[_clean(getattr(cell, "text", "")) for cell in row] for row in grid]
    rows = [r for r in rows if any(r)]
    if not rows:
        return []
    width = max(len(r) for r in rows)
    return [r + [""] * (width - len(r)) for r in rows]


def document_blocks(doc, default_page: int | None = None, title_level: int = 1) -> dict[int, list[Block]]:
    """Turn a DoclingDocument into our Blocks, grouped by 1-based page number.

    Items without a page (DOCX and HTML have none) go to `default_page`, or are skipped when it is None.
    """
    out: dict[int, list[Block]] = {}
    for item, _depth in doc.iterate_items():
        prov = getattr(item, "prov", None) or []
        if prov:
            page_no = prov[0].page_no
        elif default_page is not None:
            page_no = default_page
        else:
            continue
        label = str(getattr(getattr(item, "label", ""), "value", getattr(item, "label", "")))
        block = None
        if label == "table":
            rows = _table_rows(item, doc)
            if rows:
                block = Block("table", _table_markdown(rows), rows=rows)
        elif label in ("title", "section_header"):
            text = _clean(item.text)
            if text:
                level = title_level if label == "title" else min(_MAX_HEADING_LEVEL, int(getattr(item, "level", 1) or 1) + 1)
                block = Block("heading", "#" * level + " " + text, level=level)
        elif label == "list_item":
            text = _clean(item.text)
            if text:
                marker = (getattr(item, "marker", "") or "").strip()
                prefix = marker + " " if getattr(item, "enumerated", False) and marker else "- "
                block = Block("list_item", prefix + text)
        elif label in _TEXT_LABELS:
            text = _clean(getattr(item, "text", "") or getattr(item, "orig", ""))
            if text:
                block = Block("paragraph", text)
        if block is not None:
            out.setdefault(page_no, []).append(block)
    return out


def _subset_pdf(path: str, pages: list[int]) -> str:
    """Write a temporary PDF with just `pages` (1-based), so Docling makes one pass over them."""
    import pypdfium2 as pdfium

    src = pdfium.PdfDocument(path)
    out = pdfium.PdfDocument.new()
    try:
        out.import_pages(src, [p - 1 for p in pages])
        fd, tmp = tempfile.mkstemp(suffix=".pdf")
        os.close(fd)
        out.save(tmp)
    finally:
        out.close()
        src.close()
    return tmp


def convert_pages(path: str, fast_pages: list[PageResult], targets: list[int], ocr_languages: str) -> list[PageResult]:
    """Re-convert `targets` (1-based page numbers) with Docling and return the merged page list.

    Pages Docling returns nothing for keep their fast-pass result and price.
    """
    by_number = {p.page: p for p in fast_pages}
    scanned = {n for n in targets if by_number.get(n) and by_number[n].method == "ocr"}
    upgraded: dict[int, list[Block]] = {}
    for ocr in (False, True):
        group = sorted(n for n in set(targets) if (n in scanned) == ocr)
        if not group:
            continue
        conv = _converter(ocr, ocr_languages)
        # One Docling call per group: a single contiguous range as is, otherwise a subset PDF
        # (Docling's per-call setup costs seconds, so many small ranges would be slow).
        contiguous = page_ranges(group) == [(group[0], group[-1])]
        source = path if contiguous else _subset_pdf(path, group)
        try:
            page_range = (group[0], group[-1]) if contiguous else (1, len(group))
            result = conv.convert(source, page_range=page_range, raises_on_error=False)
        finally:
            if source != path:
                os.remove(source)
        if result.document is None:
            continue
        for page_no, blocks in document_blocks(result.document).items():
            original = page_no if contiguous else (group[page_no - 1] if 1 <= page_no <= len(group) else None)
            if original in group:
                upgraded[original] = blocks

    merged = []
    for p in fast_pages:
        blocks = upgraded.get(p.page)
        if blocks:
            merged.append(PageResult(page=p.page, method="accurate", blocks=blocks, ocr_confidence=p.ocr_confidence))
        else:
            merged.append(p)
    return merged
