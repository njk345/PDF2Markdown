"""File types other than PDF: Word, PowerPoint, HTML and images.

- Images (PNG, JPEG, TIFF, BMP, WebP) are wrapped into a PDF and go through the normal PDF
  path, so they get the same OCR, deskewing and table detection as scanned PDFs.
- DOCX, PPTX and HTML are read with Docling's format backends. These parse the file's own
  structure (headings, lists, tables) and load no ML models, so they're fast.

Pages: a PowerPoint slide is one page. Word and HTML files have no pages, so their Markdown is
cut at block boundaries into pages of up to PAGE_CHARS characters (about one printed page).
Pages are what the Actor bills for and what `pages` and `maxPagesPerPdf` select.
"""
from __future__ import annotations

import os
import tempfile
import zipfile

from .extract import Block, ConvertOptions, DocumentResult, PageResult, PdfError, convert_pdf, parse_page_selection

PAGE_CHARS = 3000

IMAGE_EXTS = {".png", ".jpg", ".tif", ".bmp", ".webp"}
DOCLING_EXTS = {".docx", ".pptx", ".html"}
EXTENSIONS = {".pdf"} | IMAGE_EXTS | DOCLING_EXTS

FILE_TYPES = {".pdf": "pdf", ".docx": "docx", ".pptx": "pptx", ".html": "html", **{e: "image" for e in IMAGE_EXTS}}


def sniff_extension(path: str, head: bytes, content_type: str = "") -> str | None:
    """The file's real type from its first bytes (and, for HTML, the server's content type), as an extension."""
    if b"%PDF-" in head[:1024]:
        return ".pdf"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if head.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if head.startswith((b"II*\x00", b"MM\x00*")):
        return ".tif"
    if head.startswith(b"BM"):
        return ".bmp"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ".webp"
    if head.startswith(b"PK\x03\x04"):
        try:
            with zipfile.ZipFile(path) as z:
                names = set(z.namelist())
        except (zipfile.BadZipFile, OSError):
            return None
        if "word/document.xml" in names:
            return ".docx"
        if "ppt/presentation.xml" in names:
            return ".pptx"
        return None
    text = head[:2048].lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    if "html" in content_type.lower() or text.startswith((b"<!doctype html", b"<html")) or b"<html" in text[:512]:
        return ".html"
    return None


def file_type(path: str) -> str:
    return FILE_TYPES.get(os.path.splitext(path)[1].lower(), "pdf")


def convert_document(path: str, opts: ConvertOptions | None = None) -> DocumentResult:
    """Convert any supported file by its extension (set by the downloader from the file's content)."""
    opts = opts or ConvertOptions()
    ext = os.path.splitext(path)[1].lower()
    if ext in IMAGE_EXTS:
        pdf_path = _image_to_pdf(path)
        try:
            return convert_pdf(pdf_path, opts)
        finally:
            os.remove(pdf_path)
    if ext in DOCLING_EXTS:
        return _convert_with_docling(path, ext, opts)
    return convert_pdf(path, opts)


def _image_to_pdf(path: str) -> str:
    from PIL import Image, ImageSequence, UnidentifiedImageError

    try:
        img = Image.open(path)
        frames = [f.convert("RGB") if f.mode not in ("L", "RGB") else f.copy() for f in ImageSequence.Iterator(img)]
    except (UnidentifiedImageError, OSError) as exc:
        raise PdfError("CORRUPT_FILE", "Couldn't read the image.") from exc
    dpi = img.info.get("dpi", (200, 200))[0] or 200
    fd, out = tempfile.mkstemp(suffix=".pdf")
    os.close(fd)
    frames[0].save(out, "PDF", save_all=True, append_images=frames[1:], resolution=float(dpi))
    return out


_docling_converter = None


def _converter():
    global _docling_converter
    if _docling_converter is None:
        try:
            from docling.datamodel.base_models import InputFormat
            from docling.document_converter import DocumentConverter
        except ImportError as exc:
            raise PdfError("UNSUPPORTED_FORMAT", "Word, PowerPoint and HTML files need the Docling package.") from exc
        _docling_converter = DocumentConverter(allowed_formats=[InputFormat.DOCX, InputFormat.PPTX, InputFormat.HTML])
    return _docling_converter


def _convert_with_docling(path: str, ext: str, opts: ConvertOptions) -> DocumentResult:
    from .accurate import document_blocks

    result = _converter().convert(path, raises_on_error=False)
    doc = result.document
    if doc is None:
        raise PdfError("CORRUPT_FILE", f"Couldn't read the {ext[1:].upper()} file.")
    if ext == ".pptx":
        by_page = document_blocks(doc, default_page=1, title_level=2)  # one page per slide
        count = max([getattr(doc, "num_pages", lambda: 0)() or 0, *by_page.keys(), 1])
        pages_blocks = [by_page.get(n, []) for n in range(1, count + 1)]
    else:
        blocks = document_blocks(doc, default_page=1).get(1, [])
        pages_blocks = split_pages(blocks)

    metadata = {}
    title = next((b.text.lstrip("# ") for bs in pages_blocks for b in bs if b.kind == "heading"), None)
    if title:
        metadata["title"] = title
    selected = parse_page_selection(opts.pages, len(pages_blocks))[: max(1, opts.max_pages)]
    pages = [PageResult(page=n, method="text" if pages_blocks[n - 1] else "empty", blocks=pages_blocks[n - 1])
             for n in selected]
    return DocumentResult(page_count=len(pages_blocks), pages=pages, metadata=metadata)


def split_pages(blocks: list[Block], limit: int = PAGE_CHARS) -> list[list[Block]]:
    """Cut a page-less document into pages of up to `limit` characters, at block boundaries.

    A page break never separates a heading from the block after it. A single block longer
    than the limit (a very long table or paragraph) gets a page of its own.
    """
    pages: list[list[Block]] = [[]]
    size = 0
    for i, b in enumerate(blocks):
        n = len(b.text) + 2
        if pages[-1] and size + n > limit:
            carry = []
            if pages[-1][-1].kind == "heading" and len(pages[-1]) > 1:
                carry = [pages[-1].pop()]  # keep the heading with its section
            pages.append(carry)
            size = sum(len(c.text) + 2 for c in carry)
        pages[-1].append(b)
        size += n
    return pages if pages[0] else [[]]
