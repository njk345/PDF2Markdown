"""PDF -> Markdown extraction engine.

This module has no Apify dependency, so it can be run and tested locally.

Pipeline for one document:
  1. Read the selected pages' words (with font size, weight and baseline), ruled
     tables and vector-graphics regions using pdfplumber.
  2. Work out the body font size (per page, with a document fallback), the
     document's heading sizes, running headers/footers and page numbers that
     repeat across pages (they are dropped), and a vocabulary used to decide
     whether a line-end hyphen is a real hyphen.
  3. Drop figure labels (short text inside plots and diagrams), find borderless
     tables from column alignment, detect two-column layouts so columns are
     read left-then-right, and turn the remaining lines into blocks: headings,
     list items, paragraphs (with hyphenated line breaks re-joined) and tables.
  4. Pages with no usable text layer (scans, photos) are rendered with
     pypdfium2, cleaned up and read with Tesseract OCR. The OCR words then go
     through the same layout steps as a text page.
"""
from __future__ import annotations

import logging
import math
import re
import statistics
from collections import Counter
from dataclasses import dataclass, field

import pdfplumber
import pypdfium2 as pdfium

log = logging.getLogger(__name__)

# A page with fewer real characters than this, plus an image, is treated as scanned.
MIN_TEXT_CHARS = 25
# Share of the page height treated as header / footer margin.
MARGIN_SHARE = 0.08
# A page needs this many body-size characters before its own body size is trusted.
PAGE_BODY_MIN_CHARS = 300
# A heading longer than this (lines / characters) is really a paragraph.
MAX_HEADING_LINES = 3
MAX_HEADING_CHARS = 200
# OCR words below this Tesseract confidence (0-100) are dropped as noise.
OCR_MIN_WORD_CONF = 50
# An OCR line needs this mean confidence to be promoted to a heading.
OCR_MIN_HEADING_CONF = 60

# Bullet glyphs, including the private-use code points Word/Symbol/Wingdings fonts produce.
BULLETS = "•●▪■□◦‣·∙⁃○➢➤►✓✔\uf0b7\uf0a7\uf0d8\uf0fc\uf076\uf06e\uf0a8\\-–—*"
LIST_RE = re.compile(
    rf"^(?:(?P<bullet>[{BULLETS}])|(?P<num>\(?\d{{1,3}}[.)])|(?P<alpha>\(?[a-z]\)))\s+(?P<body>.+)$"
)
CID_RE = re.compile(r"\(cid:\d+\)")
PAGE_NUMBER_RE = re.compile(
    r"^(?:page\s*)?(?:\d{1,4}(?:\s*(?:of|/)\s*\d{1,4})?|[A-Z]{1,2}-\d{1,3}|[ivxlc]{1,6})$", re.IGNORECASE
)
BOLD_RE = re.compile(r"bold|black|heavy|semibold|demi|medi|cmbx|bx\d|[-,_]bd\b|[-,_]b$", re.IGNORECASE)
LEADER_RE = re.compile(r"^[.·…‥_]+$")
NUMERIC_RE = re.compile(r"^[(\[]?[-–−+]?[$€£¥]?\s?[-–−+]?\d[\d,.]*\s?(?:%|x|×|[kmbKMB]n?)?[)\]]?%?\*?$|^[-–—]$|^n/?a$", re.IGNORECASE)
CAPTION_RE = re.compile(r"^(fig(ure)?|table|chart|exhibit|source)\b", re.IGNORECASE)
WORD_RE = re.compile(r"[A-Za-z][A-Za-z'-]*[A-Za-z]")


class PdfError(Exception):
    """A document-level failure with a stable error code for the output."""

    def __init__(self, code: str, message: str):
        super().__init__(code, message)  # both in args so it survives pickling across processes
        self.code = code
        self.message = message

    def __str__(self) -> str:
        return self.message


@dataclass
class Block:
    kind: str  # heading | paragraph | list_item | table
    text: str  # Markdown for this block
    level: int = 0  # heading level 1-3
    rows: list[list[str]] | None = None  # table cells, header row first


@dataclass
class PageResult:
    page: int  # 1-based page number in the original PDF
    method: str  # text | ocr | empty
    blocks: list[Block] = field(default_factory=list)
    ocr_confidence: float | None = None

    @property
    def markdown(self) -> str:
        return render_markdown(self.blocks)

    @property
    def tables(self) -> list[list[list[str]]]:
        return [b.rows for b in self.blocks if b.kind == "table" and b.rows]


@dataclass
class DocumentResult:
    page_count: int
    pages: list[PageResult]
    metadata: dict


@dataclass
class ConvertOptions:
    ocr: str = "auto"  # auto | off | force
    ocr_languages: str = "eng"
    ocr_dpi: int = 300
    pages: str | None = None  # e.g. "1-3, 7, 10-"
    max_pages: int = 300
    accuracy: str = "fast"  # fast | auto | accurate (auto/accurate re-convert pages with Docling)


@dataclass
class _DocContext:
    """Document-wide facts shared by every page."""

    body_size: float
    repeated: set[str]
    vocab: set[str]
    heading_levels: dict[float, int]  # rounded font size -> heading level 1-3
    bold_level: int  # level for bold body-size headings
    labels: set[str]  # heading-like texts repeated on many pages (figure labels, page titles)


# --------------------------------------------------------------------------- #
# Public entry point
# --------------------------------------------------------------------------- #
def convert_pdf(path: str, opts: ConvertOptions | None = None) -> DocumentResult:
    """Convert one PDF file on disk. Raises PdfError for document-level problems."""
    opts = opts or ConvertOptions()
    try:
        pdf = pdfplumber.open(path)
        page_count = len(pdf.pages)
    except Exception as exc:  # pdfminer raises many different types, often wrapped
        related = [exc, exc.__cause__, exc.__context__, *getattr(exc, "args", ())]
        msg = " ".join(f"{type(e).__name__} {e}" for e in related if e is not None).lower()
        if "password" in msg or "encrypt" in msg:
            raise PdfError("ENCRYPTED", "The PDF is password-protected.") from exc
        raise PdfError("CORRUPT_PDF", f"Couldn't open the PDF ({type(exc).__name__}).") from exc

    with pdf:
        if page_count == 0:
            raise PdfError("EMPTY_PDF", "The PDF has no pages.")
        selected = parse_page_selection(opts.pages, page_count)[: max(1, opts.max_pages)]
        metadata = _metadata(pdf)

        raw_pages = [_read_page(pdf.pages[n - 1], n) for n in selected]
        needs_ocr = [r for r in raw_pages if _wants_ocr(r, opts.ocr)]
        pdfium_doc = pdfium.PdfDocument(path) if needs_ocr else None
        try:
            # OCR first, so OCR'd pages count towards running headers and heading sizes.
            for r in needs_ocr:
                _ocr_into_raw(r, pdfium_doc, opts)
            ctx = _doc_context(raw_pages)
            pages = [_finish_page(r, ctx) for r in raw_pages]
        finally:
            if pdfium_doc is not None:
                pdfium_doc.close()

    if opts.accuracy in ("auto", "accurate"):
        pages = _upgrade_pages(path, pages, opts)
    return DocumentResult(page_count=page_count, pages=pages, metadata=metadata)


def _upgrade_pages(path: str, pages: list[PageResult], opts: ConvertOptions) -> list[PageResult]:
    """Send the pages that need it through Docling. Any failure keeps the fast-pass pages."""
    from . import accurate  # lazy: loads torch and Docling only when asked for

    if opts.accuracy == "accurate":
        targets = [p.page for p in pages if p.method != "empty"]
    else:
        targets = [p.page for p in pages if accurate.wants_accurate(p)]
    if not targets:
        return pages
    try:
        return accurate.convert_pages(path, pages, targets, opts.ocr_languages)
    except Exception:
        log.exception("Accurate conversion failed; keeping the fast-mode result for this PDF.")
        return pages


def parse_page_selection(spec: str | None, page_count: int) -> list[int]:
    """Parse '1-3, 7, 10-' into sorted 1-based page numbers within the document."""
    if not spec or not spec.strip():
        return list(range(1, page_count + 1))
    pages: set[int] = set()
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        m = re.fullmatch(r"(\d+)?\s*-\s*(\d+)?", part)
        if m and (m.group(1) or m.group(2)):
            start, end = int(m.group(1) or 1), int(m.group(2) or page_count)
        elif part.isdigit():
            start = end = int(part)
        else:
            raise PdfError("INVALID_PAGES", f"Can't read the page selection '{part}'. Use a format like 1-3, 7, 10-")
        if start > end:
            start, end = end, start
        pages.update(range(max(1, start), min(page_count, end) + 1))
    if not pages:
        raise PdfError("INVALID_PAGES", f"The page selection matches no pages (the PDF has {page_count}).")
    return sorted(pages)


def render_markdown(blocks: list[Block]) -> str:
    out: list[str] = []
    for i, b in enumerate(blocks):
        if i and not (b.kind == "list_item" and blocks[i - 1].kind == "list_item"):
            out.append("")  # blank line between blocks, but keep lists tight
        out.append(b.text)
    return "\n".join(out).strip()


# --------------------------------------------------------------------------- #
# Pass 1: read words, lines, tables and graphics from each page
# --------------------------------------------------------------------------- #
def _read_page(page, number: int) -> dict:
    raw = {
        "page": number,
        "width": float(page.width),
        "height": float(page.height),
        "lines": [],
        "tables": [],
        "figures": [],
        "text_ok": False,
        "has_images": False,
        "char_count": 0,
        "ocr": False,
        "ocr_confidence": None,
    }
    try:
        raw["has_images"] = bool(page.images)
        words = page.extract_words(
            extra_attrs=["size", "fontname"], x_tolerance_ratio=0.15, return_chars=True
        )
        for w in words:
            w["baseline"] = _baseline(w)
            w.pop("chars", None)
        # Rotated text (margin stamps like arXiv IDs, labels inside figures) is noise for LLMs.
        rotated = [w for w in words if not w.get("upright", True)]
        words = [w for w in words if w.get("upright", True)]
        curves = [_box(o) for o in (page.curves or [])]

        tables = []
        try:
            found = page.find_tables()
        except Exception:
            found = []
        for t in found:
            x0, top, x1, bottom = t.bbox
            box = {"x0": x0, "x1": x1, "top": top, "bottom": bottom}
            try:
                cells = t.extract(x_tolerance=1.5)
            except Exception:
                continue
            rows = _clean_rows(cells)
            if _plausible_ruled_table(rows, box, rotated, curves):
                tables.append({"kind": "table", **box, "rows": _tidy_table(rows)})
        if tables:
            words = [w for w in words if not _inside_any(w, tables)]
        raw["tables"] = tables
        raw["figures"] = _figure_regions(page, tables)
        words = _drop_figure_labels(words, raw["figures"])
        raw["lines"] = [ln for ln in (_finish_line(_strip_leaders(ws)) for ws in _group_lines(words)) if ln]
        raw["text_ok"] = _text_layer_ok(words) or bool(tables)
        raw["char_count"] = sum(len(w["text"]) for w in words)
    except Exception:
        # A single broken page shouldn't sink the document; OCR may still rescue it.
        raw["char_count"] = 0
    finally:
        close = getattr(page, "close", None)
        if close:
            close()  # frees pdfplumber's per-page cache on long documents
    return raw


def _baseline(word: dict) -> float:
    """The word's baseline in top-down page coordinates.

    Glyph boxes from math and symbol fonts (TeX's CMSY, CMMI, CMEX) sit several points
    away from the text around them, so grouping lines by box position puts symbols like
    × and √ on the wrong line. The baseline comes from the text matrix and doesn't.
    """
    chars = word.get("chars") or []
    for c in chars:
        m = c.get("matrix")
        if m and c.get("upright", True) and c.get("y1") is not None:
            return float(c["top"]) + (float(c["y1"]) - float(m[5]))
    return float(word["bottom"]) - 0.2 * float(word.get("size") or 10)


def _box(obj: dict) -> dict:
    return {"x0": float(obj["x0"]), "x1": float(obj["x1"]), "top": float(obj["top"]), "bottom": float(obj["bottom"])}


def _clean_rows(raw_rows) -> list[list[str]]:
    rows = []
    for r in raw_rows or []:
        cells = [(c or "").strip() for c in r]
        # Tables without a rule between every row come back as one row whose cells hold
        # several lines each. If every filled cell has the same number of lines, split them.
        line_counts = {len(c.split("\n")) for c in cells if c}
        if len(line_counts) == 1 and (n := line_counts.pop()) > 1:
            parts = [c.split("\n") if c else [""] * n for c in cells]
            split_rows = [[p[i] for p in parts] for i in range(n)]
        else:
            split_rows = [cells]
        for sr in split_rows:
            sr = [re.sub(r"\s+", " ", c).strip() for c in sr]
            if any(sr):
                rows.append(sr)
    if not rows:
        return []
    width = max(len(r) for r in rows)
    rows = [r + [""] * (width - len(r)) for r in rows]
    keep = [i for i in range(width) if any(r[i] for r in rows)]  # drop all-empty columns
    return [[r[i] for i in keep] for r in rows]


def _plausible_ruled_table(rows: list[list[str]], box: dict, rotated: list[dict], curves: list[dict]) -> bool:
    """Reject 'tables' that are really vector figures (plots, diagrams, attention maps)."""
    if len(rows) < 2 or len(rows[0]) < 2:
        return False
    cells = [c for r in rows for c in r]
    filled = [c for c in cells if c]
    if not filled:
        return False
    avg_len = sum(len(c) for c in filled) / len(filled)
    ncols = len(rows[0])
    if len(filled) / len(cells) < 0.25 or avg_len < 2:
        return False
    if ncols >= 12 and avg_len < 4:
        return False
    if any(len(c) > 400 for c in filled):
        return False
    if len(rows) == 2 and avg_len < 4 and not any(_is_number(c) for c in filled):
        return False  # labelled boxes in a diagram
    # Rotated text or curved paths inside the box mean a figure (axis labels, plotted lines).
    if sum(1 for w in rotated if _inside(w, box)) >= 3:
        return False
    if sum(1 for c in curves if _inside(c, box)) >= 4:
        return False
    return True


def _inside(obj: dict, box: dict, pad: float = 1.0) -> bool:
    cx = (obj["x0"] + obj["x1"]) / 2
    cy = (obj["top"] + obj["bottom"]) / 2
    return box["x0"] - pad <= cx <= box["x1"] + pad and box["top"] - pad <= cy <= box["bottom"] + pad


def _inside_any(word: dict, boxes: list[dict]) -> bool:
    return any(_inside(word, b) for b in boxes)


def _figure_regions(page, tables: list[dict]) -> list[dict]:
    """Boxes around plots and diagrams: clusters of vector paths that include curves.

    Plain rectangles alone (table shading, boxed text) don't count, so text in them is kept.
    """
    pw, ph = float(page.width), float(page.height)
    objs = []
    for kind, items in (("curve", page.curves), ("rect", page.rects), ("line", page.lines)):
        for o in items or []:
            b = _box(o)
            area = (b["x1"] - b["x0"]) * (b["bottom"] - b["top"])
            if area > 0.5 * pw * ph or _inside_any(b, tables):
                continue
            objs.append((kind, b))
    if len(objs) < 3 or len(objs) > 5000:
        return []
    # Union-find over boxes that touch (with a little padding).
    parent = list(range(len(objs)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    pad = 6.0
    order = sorted(range(len(objs)), key=lambda i: objs[i][1]["x0"])
    for a_i, a in enumerate(order):
        ba = objs[a][1]
        for b in order[a_i + 1:]:
            bb = objs[b][1]
            if bb["x0"] > ba["x1"] + pad:
                break
            if bb["top"] <= ba["bottom"] + pad and ba["top"] <= bb["bottom"] + pad:
                parent[find(a)] = find(b)
    clusters: dict[int, list] = {}
    for i in range(len(objs)):
        clusters.setdefault(find(i), []).append(objs[i])
    regions = []
    for members in clusters.values():
        n_curves = sum(1 for k, _ in members if k == "curve")
        if len(members) < 3 or n_curves < 2:
            continue
        box = {
            "x0": min(b["x0"] for _, b in members),
            "x1": max(b["x1"] for _, b in members),
            "top": min(b["top"] for _, b in members),
            "bottom": max(b["bottom"] for _, b in members),
        }
        if (box["x1"] - box["x0"]) * (box["bottom"] - box["top"]) < 0.6 * pw * ph:
            regions.append(box)
    return regions


def _group_lines(words: list[dict]) -> list[list[dict]]:
    """Group words into visual lines by baseline, attaching each word to the nearest line."""
    lines: list[list[dict]] = []
    bases: list[float] = []
    sizes: list[float] = []
    for w in sorted(words, key=lambda w: (w["baseline"], w["x0"])):
        size = float(w.get("size") or 10)
        best, best_d = None, None
        for i in range(len(lines) - 1, max(-1, len(lines) - 5), -1):
            d = abs(bases[i] - w["baseline"])
            if d <= max(2.0, 0.5 * max(sizes[i], size)) and (best_d is None or d < best_d):
                best, best_d = i, d
        if best is None:
            lines.append([w])
            bases.append(w["baseline"])
            sizes.append(size)
        else:
            lines[best].append(w)
            if size > sizes[best]:  # the main text, not a superscript, sets the line's baseline
                sizes[best], bases[best] = size, w["baseline"]
    return lines


def _strip_leaders(words: list[dict]) -> list[dict]:
    """Remove dot leaders ('Chapter 1 . . . . . 12') and mark where they were."""
    words = sorted(words, key=lambda w: w["x0"])
    out: list[dict] = []
    run: list[dict] = []

    def close_run():
        nonlocal run
        if len(run) >= 3 or any(len(w["text"]) >= 4 for w in run):
            if out:
                out[-1] = dict(out[-1], leader_after=True)
        else:
            out.extend(run)
        run = []

    for w in words:
        if LEADER_RE.match(w["text"]):
            run.append(w)
        else:
            if run:
                close_run()
            out.append(w)
    if run:
        close_run()
    return out


def _finish_line(words: list[dict]) -> dict | None:
    words = sorted(words, key=lambda w: w["x0"])
    if not words:
        return None
    weights: Counter = Counter()
    bold_chars = 0
    total_chars = 0
    for w in words:
        n = len(w["text"])
        weights[round(float(w.get("size") or 0) * 2) / 2] += n
        total_chars += n
        if _is_bold(w.get("fontname", "")):
            bold_chars += n
    size = weights.most_common(1)[0][0] if weights else 0.0
    letters = "".join(ch for w in words for ch in w["text"] if ch.isalpha())
    if letters.isupper() and len(letters) >= 3:
        # Small caps ('1 INTRODUCTION' with a big I and small NTRODUCTION): the capitals
        # give the real size.
        big = max(round(float(w.get("size") or 0) * 2) / 2 for w in words)
        if big >= 1.15 * size and float(words[0].get("size") or 0) >= big - 0.5:
            size = big
    main = [w for w in words if round(float(w.get("size") or 0) * 2) / 2 == size] or words
    base = statistics.median(w["baseline"] for w in main)

    parts: list[str] = []
    for i, w in enumerate(words):
        wsize = float(w.get("size") or size or 10)
        text = w["text"]
        script = ""
        if size and wsize <= 0.85 * size and not w.get("ocr"):
            if w["baseline"] < base - 0.18 * size:
                script = "^"
            elif w["baseline"] > base + 0.1 * size:
                script = "_"
        if i:
            prev = words[i - 1]
            gap = w["x0"] - prev["x1"]
            if prev.get("leader_after"):
                parts.append(" … ")
            elif gap > 0.15 * wsize and not (script and gap < 0.3 * size):
                parts.append(" ")
        if script and re.search(r"\w", text):
            inner = text if re.fullmatch(r"[\w*∗†‡]+", text) else f"({text})"
            text = script + inner
        parts.append(text)
    text = "".join(parts).replace("\u00ad", "-").strip()
    # Unmapped glyphs show up as "(cid:NN)". At the start of a line followed by text
    # they're almost always bullets; anywhere else they're noise.
    text = re.sub(r"^\(cid:\d+\)\s+(?=\S)", "• ", text)
    text = CID_RE.sub("", text).strip()
    # A footnote marker opening a line ('^5We used') reads better as '^5 We used'.
    text = re.sub(r"^(\^\w+)(?=[A-Za-z])", r"\1 ", text)

    line = {
        "kind": "line",
        "words": words,
        "text": text,
        "x0": min(w["x0"] for w in words),
        "x1": max(w["x1"] for w in words),
        "top": min(w["top"] for w in words),
        "bottom": max(w["bottom"] for w in words),
        "size": size,
        "bold": total_chars > 0 and bold_chars / total_chars >= 0.6,
    }
    confs = [w["conf"] for w in words if "conf" in w]
    if confs:
        line["conf"] = sum(confs) / len(confs)
        line["ocr"] = True
    return line


def _is_bold(fontname: str) -> bool:
    name = (fontname or "").split("+")[-1]
    return bool(BOLD_RE.search(name))


def _text_layer_ok(words: list[dict]) -> bool:
    text = "".join(w["text"] for w in words)
    if len(text) < MIN_TEXT_CHARS:
        return False
    bad = text.count("(cid:") * 6 + sum(1 for ch in text if ch == "\ufffd" or ord(ch) < 32)
    return bad / len(text) < 0.2


def _metadata(pdf) -> dict:
    out = {}
    for key in ("Title", "Author", "Subject", "Keywords", "Creator", "Producer", "CreationDate", "ModDate"):
        val = (pdf.metadata or {}).get(key)
        if val is None:
            continue
        if isinstance(val, bytes):
            val = val.decode("utf-8", "ignore")
        val = str(val).strip().strip("'\"")
        if val and not val.startswith("/"):
            out[key[0].lower() + key[1:]] = val
    return out


# --------------------------------------------------------------------------- #
# Document-level analysis
# --------------------------------------------------------------------------- #
def _size_weights(lines: list[dict]) -> Counter:
    weights: Counter = Counter()
    for ln in lines:
        weights[ln["size"]] += len(ln["text"])
    return weights


def _page_body_size(raw: dict, doc_body: float) -> float:
    weights = _size_weights(raw["lines"])
    if weights:
        size, chars = weights.most_common(1)[0]
        if chars >= PAGE_BODY_MIN_CHARS:
            return size
    return doc_body


def _doc_context(raw_pages: list[dict]) -> _DocContext:
    weights: Counter = Counter()
    for r in raw_pages:
        weights.update(_size_weights(r["lines"]))
    body = weights.most_common(1)[0][0] if weights else 10.0

    vocab: set[str] = set()
    candidates: list[dict] = []
    text_pages: Counter = Counter()
    for r in raw_pages:
        r["body_size"] = _page_body_size(r, body)
        prev_hyphen = False
        for ln in r["lines"]:
            tokens = WORD_RE.findall(ln["text"])
            ends_hyphen = ln["text"].endswith("-")
            # Halves of words broken at a line end ('Ko-' / 'ray') aren't vocabulary.
            if ends_hyphen and tokens:
                tokens = tokens[:-1]
            if prev_hyphen and tokens:
                tokens = tokens[1:]
            prev_hyphen = ends_hyphen
            vocab.update(t.lower() for t in tokens)
            if _heading_ratio_level(ln, r["body_size"]):
                text_pages[_label_key(ln["text"])] += 1
                if _heading_ratio_level(ln, r["body_size"]) in (1, 2, 3):
                    candidates.append(ln)
    # The same 'heading' three or more times is a label (figure legends, repeated page
    # titles), not a section: it shouldn't be a heading or claim a heading size.
    labels = {t for t, c in text_pages.items() if c >= 3}
    heading_sizes: Counter = Counter(ln["size"] for ln in candidates if _label_key(ln["text"]) not in labels)

    # Rank the distinct heading sizes: the largest is H1, the next H2, everything smaller H3.
    # Sizes within half a point of each other are one level.
    levels: dict[float, int] = {}
    rank = 0
    prev = None
    for s in sorted(heading_sizes, reverse=True):
        if prev is None or prev - s > 0.6:
            rank += 1
        levels[s] = min(rank, 3)
        prev = s
    bold_level = min(3, max(levels.values(), default=0) + 1)
    bold_level = max(bold_level, 2)
    return _DocContext(
        body_size=body,
        repeated=_repeated_margin_texts(raw_pages),
        vocab=vocab,
        heading_levels=levels,
        bold_level=bold_level,
        labels=labels,
    )


def _label_key(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"\d+", "#", text.lower())).strip()


def _margin_key(line: dict, raw: dict) -> str | None:
    h = raw["height"]
    if line["top"] < h * MARGIN_SHARE or line["bottom"] > h * (1 - MARGIN_SHARE):
        return re.sub(r"\d+", "#", line["text"].lower()).strip()
    return None


def _repeated_margin_texts(raw_pages: list[dict]) -> set[str]:
    if len(raw_pages) < 3:
        return set()
    counts: Counter = Counter()
    for r in raw_pages:
        keys = {k for k in (_margin_key(ln, r) for ln in r["lines"]) if k}
        counts.update(keys)
    # Running headers often cover only one section (a letter, a 10-K), not the whole file.
    threshold = max(3, math.ceil(0.2 * len(raw_pages)))
    return {k for k, c in counts.items() if c >= threshold}


def _is_margin_noise(line: dict, raw: dict, repeated: set[str]) -> bool:
    key = _margin_key(line, raw)
    if key is None:
        return False
    return key in repeated or bool(PAGE_NUMBER_RE.match(line["text"].strip()))


def _wants_ocr(raw: dict, mode: str) -> bool:
    if mode == "force":
        return True
    if mode == "off":
        return False
    # auto: OCR only image pages without a usable text layer
    return not raw["text_ok"] and raw["has_images"]


# --------------------------------------------------------------------------- #
# Pass 2: reading order and blocks
# --------------------------------------------------------------------------- #
def _finish_page(raw: dict, ctx: _DocContext) -> PageResult:
    body_size = raw.get("body_size") or ctx.body_size
    lines = [ln for ln in raw["lines"] if not _is_margin_noise(ln, raw, ctx.repeated)]
    ordered = _reading_order(lines, raw["tables"], raw["width"], body_size)
    blocks = _blocks_from_items(ordered, body_size, ctx)
    if raw["ocr"] and blocks:
        return PageResult(page=raw["page"], method="ocr", blocks=blocks, ocr_confidence=raw["ocr_confidence"])
    return PageResult(page=raw["page"], method="text" if blocks else "empty", blocks=blocks)


def _drop_figure_labels(words: list[dict], figures: list[dict], pad: float = 10.0) -> list[dict]:
    """Drop axis labels, tick numbers, legends and box labels inside plots and diagrams.

    Works on line segments (runs of words with normal spacing), not whole lines, because a
    figure in one column shares its baselines with prose in the other. A segment goes only
    if all of it sits in the figure, so captions and prose running past the figure stay, as
    do boxed text panels (mostly long lines). Axis titles a little further out (below or left
    of the plot) go too if they are short, plain and no bigger than the labels inside.
    """
    if not figures:
        return words
    segments = []
    for ws in _group_lines(words):
        line = _finish_line(ws)
        if line:
            segments.extend(_finish_line(seg) for seg in _segments(line))
    drop: set[int] = set()
    for f in figures:
        core = [sg for sg in segments if all(_inside(w, f, pad=pad) for w in sg["words"])]
        if not core or sum(1 for sg in core if len(sg["text"]) > 40) >= 0.5 * len(core):
            continue  # nothing there, or a text panel rather than a figure
        for sg in core:
            if len(sg["text"]) <= 60 and not CAPTION_RE.match(sg["text"]):
                drop.update(id(w) for w in sg["words"])
        label_size = statistics.median(sg["size"] for sg in core)
        outer = {"x0": f["x0"] - 3 * pad, "x1": f["x1"] + pad, "top": f["top"] - pad, "bottom": f["bottom"] + 3 * pad}
        for sg in segments:
            if sg in core or not all(_inside(w, outer, pad=0) for w in sg["words"]):
                continue
            text = sg["text"]
            if (len(text) <= 25 and not text.endswith(".") and not sg["bold"]
                    and sg["size"] <= label_size + 0.5 and not CAPTION_RE.match(text)):
                drop.update(id(w) for w in sg["words"])
    return [w for w in words if id(w) not in drop]


def _spans(line: dict, x: float) -> bool:
    """Does this line run across vertical position x (i.e. it isn't split by a gutter there)?"""
    left_edge = None
    right_edge = None
    left_word = None
    for w in line["words"]:
        if w["x0"] < x < w["x1"]:
            return True
        if w["x1"] <= x:
            if left_edge is None or w["x1"] > left_edge:
                left_edge, left_word = w["x1"], w
        elif w["x0"] >= x:
            right_edge = w["x0"] if right_edge is None else min(right_edge, w["x0"])
    if left_edge is None or right_edge is None:
        return False
    if left_word.get("leader_after"):
        return True  # a dot leader joins the two sides ('Chapter 1 . . . . 12')
    # Word spaces (even stretched in justified text) are narrower than a column gutter,
    # which is often only ~10pt in LaTeX papers.
    return right_edge - left_edge < max(6.0, 0.7 * (line["size"] or 10))


def _find_gutter(lines: list[dict], page_width: float) -> float | None:
    """Find the x position of a two-column gutter, if the page has one."""
    if len(lines) < 12:
        return None
    best = None
    x = page_width * 0.3
    while x <= page_width * 0.7:
        spanning = sum(1 for ln in lines if _spans(ln, x))
        if spanning <= 0.15 * len(lines):
            left = [ln for ln in lines if not _spans(ln, x) and ln["x0"] < x]
            right = [ln for ln in lines if not _spans(ln, x) and ln["x1"] > x]
            if len(left) >= 5 and len(right) >= 5:
                lw = statistics.median(min(ln["x1"], x) - ln["x0"] for ln in left)
                rw = statistics.median(ln["x1"] - max(ln["x0"], x) for ln in right)
                if lw >= 0.25 * page_width and rw >= 0.25 * page_width:
                    score = (spanning, abs(x - page_width / 2))
                    if best is None or score < best[0]:
                        best = (score, x)
        x += 2.0
    return best[1] if best else None


def _reading_order(lines: list[dict], tables: list[dict], page_width: float, body_size: float) -> list[dict]:
    # Full-width borderless tables first, before a gutter search could split them.
    found, lines = _find_text_tables(lines, body_size)
    gutter = _find_gutter(lines, page_width)
    if gutter is not None:
        # On a two-column page, a 'table' whose rows mostly don't reach across the gutter is
        # really two tables side by side (one per column): give its lines back for the column
        # pass. A full-width table has cells on both sides of the gutter in nearly every row.
        for t in list(found):
            both = sum(
                1 for ln in t["lines"]
                if _spans(ln, gutter) or (ln["x0"] < gutter < ln["x1"])
            )
            if both < 0.8 * len(t["lines"]):
                found.remove(t)
                lines = lines + t["lines"]
    tables = tables + found
    if gutter is None:
        return sorted(lines + tables, key=lambda it: (round(it["top"], 1), it["x0"]))

    full, left, right = [], [], []
    for t in tables:
        if t["x0"] < gutter < t["x1"]:
            full.append(t)
        elif t["x1"] <= gutter:
            left.append(t)
        else:
            right.append(t)
    left_lines, right_lines = [], []
    for ln in lines:
        if _spans(ln, gutter):
            full.append(ln)
            continue
        lw = [w for w in ln["words"] if w["x1"] <= gutter]
        rw = [w for w in ln["words"] if w["x0"] >= gutter]
        if lw:
            left_lines.append(_finish_line(lw))
        if rw:
            right_lines.append(_finish_line(rw))
    # Then tables that sit inside one column.
    for col, col_lines in ((left, left_lines), (right, right_lines)):
        found, rest = _find_text_tables(col_lines, body_size)
        col.extend(found)
        col.extend(rest)

    # Walk down the page in bands separated by full-width items:
    # within each band, read the left column, then the right column.
    full.sort(key=lambda it: it["top"])
    out: list[dict] = []
    upper = -math.inf
    for item in full + [None]:
        lower = item["top"] if item else math.inf
        for col in (left, right):
            out.extend(sorted((it for it in col if upper <= it["top"] < lower), key=lambda it: it["top"]))
        if item:
            out.append(item)
            upper = item["top"]
    return out


# --------------------------------------------------------------------------- #
# Borderless tables (found from how words line up in columns)
# --------------------------------------------------------------------------- #
def _segments(line: dict) -> list[list[dict]]:
    """Split a line's words where the gap is wider than a word space: candidate table cells."""
    words = line["words"]
    size = line["size"] or 10
    segs = [[words[0]]]
    for prev, w in zip(words, words[1:]):
        gap = w["x0"] - prev["x1"]
        if gap > max(0.8 * size, 5.0) or prev.get("leader_after"):
            segs.append([w])
        else:
            segs[-1].append(w)
    return segs


def _seg_box(seg: list[dict]) -> tuple[float, float]:
    return min(w["x0"] for w in seg), max(w["x1"] for w in seg)


def _find_text_tables(lines: list[dict], body_size: float) -> tuple[list[dict], list[dict]]:
    """Find tables with no ruling: runs of lines whose words fall into aligned columns."""
    if len(lines) < 3:
        return [], lines
    lines = sorted(lines, key=lambda ln: (ln["top"], ln["x0"]))
    segs = [_segments(ln) for ln in lines]
    used: set[int] = set()
    tables: list[dict] = []
    i = 0
    while i < len(lines):
        if len(segs[i]) < 2:
            i += 1
            continue
        # Grow a run of multi-cell lines, allowing short one-cell label lines inside it.
        run = [i]
        j = i + 1
        while j < len(lines):
            gap = lines[j]["top"] - lines[run[-1]]["bottom"]
            size = max(lines[j]["size"] or body_size, 1)
            if gap > 2.2 * size:
                break
            if len(segs[j]) >= 2:
                run.append(j)
            elif len(lines[j]["text"]) <= 45 and j + 1 < len(lines) and len(segs[j + 1]) >= 2:
                run.append(j)
            else:
                break
            j += 1
        table = _build_text_table([lines[k] for k in run], [segs[k] for k in run])
        if table:
            # A one-cell header line right above the run (e.g. a spanning title row) stays text.
            tables.append(table)
            used.update(run)
            i = j
        else:
            i += 1
    rest = [ln for k, ln in enumerate(lines) if k not in used]
    return tables, rest


def _build_text_table(lines: list[dict], segs: list[list[list[dict]]]) -> dict | None:
    multi = [s for s in segs if len(s) >= 2]
    if len(multi) < 3:
        return None
    # Column boundaries come from the rows with the most cells (spanning headers excluded).
    counts = sorted(len(s) for s in multi)
    typical = counts[len(counts) // 2]
    body_rows = [s for s in multi if len(s) >= typical]
    # Prefer rows holding numbers: header rows often merge sub-column labels into one cell.
    numeric_rows = [s for s in body_rows if any(_is_number(" ".join(w["text"] for w in seg)) for seg in s)]
    if len(numeric_rows) >= 2:
        body_rows = numeric_rows
    intervals = sorted(_seg_box(seg) for s in body_rows for seg in s)
    cols: list[list[float]] = []
    for x0, x1 in intervals:
        if cols and x0 <= cols[-1][1] + 1.0:
            cols[-1][1] = max(cols[-1][1], x1)
        else:
            cols.append([x0, x1])
    if len(cols) < 2 or len(cols) > 20:
        return None

    def col_of(seg) -> int:
        x0, x1 = _seg_box(seg)
        best, best_ov = 0, -math.inf
        for ci, (c0, c1) in enumerate(cols):
            ov = min(x1, c1) - max(x0, c0)
            if ov > best_ov:
                best, best_ov = ci, ov
        if best_ov <= 0:  # in a gap: nearest column by centre
            cx = (x0 + x1) / 2
            best = min(range(len(cols)), key=lambda ci: abs((cols[ci][0] + cols[ci][1]) / 2 - cx))
        return best

    rows: list[list[str]] = []
    for ln, s in zip(lines, segs):
        row = [""] * len(cols)
        for seg in s:
            ci = col_of(seg)
            text = _finish_line(seg)["text"]
            row[ci] = (row[ci] + " " + text).strip()
        rows.append(row)

    if any(ln.get("ocr") for ln in lines):
        # OCR junk (misread dot leaders, specks) lands in sparse text-only columns: drop them.
        keep = [0] + [
            j for j in range(1, len(cols))
            if sum(1 for r in rows if r[j]) >= 0.25 * len(rows) or any(_is_number(r[j]) for r in rows if r[j])
        ]
        rows = [[r[j] for j in keep] for r in rows]
    filled = [c for r in rows for c in r if c]
    if not filled or any(len(c) > 100 for c in filled):
        return None
    avg_len = sum(len(c) for c in filled) / len(filled)
    if avg_len > 30:
        return None  # prose split by a wide gap (e.g. two text columns), not a table
    for j in range(len(rows[0])):
        col = [r[j] for r in rows if r[j]]
        if col and sum(len(c) for c in col) / len(col) > 40:
            return None  # one column is running prose (a table beside a text column)
    data_cells = [c for r in rows for c in r[1:] if c]
    numeric = sum(1 for c in data_cells if NUMERIC_RE.match(c)) / max(1, len(data_cells))
    fill = len(filled) / (len(rows) * len(rows[0]))
    if not (numeric >= 0.4 or (len(rows[0]) >= 3 and fill >= 0.6 and len(multi) >= 4)):
        return None
    rows = _tidy_table(rows)
    if len(rows) < 3 or len(rows[0]) < 2:
        return None
    return {
        "kind": "table",
        "lines": lines,
        "x0": min(ln["x0"] for ln in lines),
        "x1": max(ln["x1"] for ln in lines),
        "top": min(ln["top"] for ln in lines),
        "bottom": max(ln["bottom"] for ln in lines),
        "rows": rows,
    }


def _tidy_table(rows: list[list[str]]) -> list[list[str]]:
    """Fix the usual financial-table debris: '$' and ')' in their own columns, header words
    sitting over the wrong column, spacer columns, and headers split over several rows."""
    if not rows:
        return rows
    rows = [list(r) for r in rows]
    data = [i for i, r in enumerate(rows) if any(_is_number(c) for c in r if c)]
    first_data = data[0] if data else len(rows)

    def drop_col(j):
        for r in rows:
            del r[j]

    def data_cells(j):
        return [rows[i][j] for i in data if rows[i][j]]

    def headers(j):
        return [rows[i][j] for i in range(first_data)]

    j = 0
    while rows and j < len(rows[0]) - 1:
        cells = data_cells(j)
        if cells and all(re.fullmatch(r"[$€£¥]", c) for c in cells):
            for i, r in enumerate(rows):
                sym, nxt = r[j], r[j + 1]
                if re.fullmatch(r"[$€£¥]", sym or ""):
                    r[j + 1] = f"{sym}{nxt}" if nxt else sym
                elif sym and not nxt:  # a header word sitting over the symbol column
                    r[j + 1] = sym
                elif sym:
                    r[j + 1] = f"{sym} {nxt}"
            drop_col(j)
            continue
        j += 1
    j = 1
    while rows and j < len(rows[0]):
        cells = [r[j] for r in rows if r[j]]
        if cells and all(re.fullmatch(r"\)%?|%|\)\*?", c) for c in cells) and not any(headers(j)):
            for r in rows:
                if r[j]:
                    r[j - 1] = r[j - 1] + r[j]
            drop_col(j)
            continue
        j += 1
    # A column holding only header text belongs to the data column beside it.
    j = 0
    while rows and data and j < len(rows[0]):
        if not data_cells(j) and any(headers(j)) and j > 0:
            hj = headers(j)
            for k in (j + 1, j - 1):
                if 0 < k < len(rows[0]) and data_cells(k) and not any(
                    h and rows[i][k] for i, h in enumerate(hj)
                ):
                    for i, h in enumerate(hj):
                        if h:
                            rows[i][k] = h
                    drop_col(j)
                    break
            else:
                j += 1
            continue
        j += 1
    if rows:
        keep = [j for j in range(len(rows[0])) if any(r[j] for r in rows)]
        rows = [[r[j] for j in keep] for r in rows]
    return _fold_header_rows(rows)


def _is_number(cell: str) -> bool:
    return bool(NUMERIC_RE.match(cell)) and not re.fullmatch(r"(19|20)\d\d\*?", cell)


def _fold_header_rows(rows: list[list[str]]) -> list[list[str]]:
    """Merge a header split over several rows into one: a spanning label ('2023', 'BLEU')
    over its sub-columns ('Amount', '%'), or a long label wrapped onto a second line."""
    if len(rows) < 3 or len(rows[0]) < 2:
        return rows
    ncols = len(rows[0])
    # A wrapped header label: a sparse second row whose cells sit under filled header cells.
    r0, r1 = rows[0], rows[1]
    if (len(rows) >= 4 and not r1[0] and not any(_is_number(c) for c in r1 if c)
            and 0 < sum(1 for c in r1 if c) <= ncols // 2
            and all(r0[j] for j in range(ncols) if r1[j])):
        rows = [[f"{r0[j]} {r1[j]}".strip() for j in range(ncols)]] + rows[2:]
    n = 0
    while n < min(3, len(rows) - 1) and not any(_is_number(c) for c in rows[n] if c):
        n += 1
    if n < 2 or not any(_is_number(c) for r in rows[n:] for c in r if c):
        return rows
    header_rows = [list(r) for r in rows[:n]]
    lower = header_rows[-1]
    for k in range(n - 1):
        upper = header_rows[k]
        if sum(1 for c in upper[1:] if c) < sum(1 for c in lower[1:] if c):
            for j in range(2, ncols):  # spread a spanning label over the empty cells to its right
                if not upper[j] and upper[j - 1] and lower[j]:
                    upper[j] = upper[j - 1]
    header = [" ".join(r[j] for r in header_rows if r[j]) for j in range(ncols)]
    return [header] + rows[n:]


# --------------------------------------------------------------------------- #
# Blocks
# --------------------------------------------------------------------------- #
def _heading_ratio_level(line: dict, body_size: float) -> int:
    """1-3 for a larger-than-body line, 4 for a bold body-size line, 0 for body text."""
    text = line["text"].strip()
    if len(text) > 150 or not re.search(r"[^\W\d_]", text):
        return 0
    if line.get("ocr") and line.get("conf", 100) < OCR_MIN_HEADING_CONF:
        return 0
    ratio = (line["size"] / body_size) if body_size else 1.0
    # OCR sizes come from line heights, which wobble, so OCR needs a clearer jump.
    if ratio >= (1.3 if line.get("ocr") else 1.12):
        return 1 if ratio >= 1.6 else 2 if ratio >= 1.3 else 3
    first_alpha = next((ch for ch in text if ch.isalpha()), "")
    if line["bold"] and len(text) <= 90 and not text.endswith((".", ",", ";", ":")) and first_alpha.isupper():
        return 4  # bold body-size line: a heading only if it stands alone (decided later)
    return 0


def _heading_level(line: dict, body_size: float, ctx: _DocContext) -> int:
    level = _heading_ratio_level(line, body_size)
    if level and _label_key(line["text"]) in ctx.labels:
        return 0
    if level in (1, 2, 3):
        ranked = ctx.heading_levels.get(line["size"], level)
        # A heading barely bigger than body text is never the document's top level.
        ratio = line["size"] / body_size if body_size else 1.0
        return max(ranked, 2) if ratio < 1.3 else ranked
    return level


def _join_lines(texts: list[str], vocab: set[str] | None = None) -> str:
    out = ""
    for t in texts:
        t = t.strip()
        if not t:
            continue
        if not out:
            out = t
        elif out.endswith("-") and len(out) > 1 and out[-2].isalpha() and t[:1].islower():
            if _keep_hyphen(out, t, vocab or set()):
                out = out + t
            else:
                out = out[:-1] + t  # re-join a word hyphenated across lines
        else:
            out += " " + t
    return out


def _keep_hyphen(left: str, right: str, vocab: set[str]) -> bool:
    """Is the hyphen at a line break part of the word ('English-to-German') or just a break?"""
    m1 = re.search(r"([A-Za-z]+)-$", left)
    m2 = re.match(r"([a-z]+)", right)
    if not m1 or not m2:
        return False
    first, second = m1.group(1), m2.group(1)
    joined = (first + second).lower()
    if joined in vocab:
        return False
    if f"{first}-{second}".lower() in vocab:
        return True
    # Both halves are words in their own right: 'high-level', 'English-to-German'.
    first_ok = (first.lower() in vocab and len(first) >= 3) or (first[:1].isupper() and len(first) >= 4)
    return first_ok and second in vocab and len(second) >= 2


def _table_markdown(rows: list[list[str]]) -> str:
    def esc(c: str) -> str:
        return c.replace("|", "\\|")

    header, body = rows[0], rows[1:]
    lines = ["| " + " | ".join(esc(c) for c in header) + " |", "| " + " | ".join("---" for _ in header) + " |"]
    lines += ["| " + " | ".join(esc(c) for c in r) + " |" for r in body]
    return "\n".join(lines)


def _blocks_from_items(items: list[dict], body_size: float, ctx: _DocContext) -> list[Block]:
    text_lines = [it for it in items if it["kind"] == "line"]
    gaps = [
        b["top"] - a["bottom"]
        for a, b in zip(text_lines, text_lines[1:])
        if a["size"] == body_size and b["size"] == body_size and -1 < b["top"] - a["bottom"] < 3 * body_size
    ]
    typical_gap = statistics.median(gaps) if gaps else 0.3 * body_size
    vocab = ctx.vocab

    blocks: list[Block] = []
    cur: dict | None = None  # {"kind", "level", "lines": [line dicts], "marker"}

    def flush():
        nonlocal cur
        if not cur:
            return
        texts = [ln["text"] for ln in cur["lines"]]
        if cur["kind"] == "heading":
            level = cur["level"]
            joined = _join_lines(texts, vocab)
            if len(texts) > MAX_HEADING_LINES or len(joined) > MAX_HEADING_CHARS:
                blocks.append(Block("paragraph", joined))  # too long for a heading
                cur = None
                return
            if level == 4:
                if len(texts) == 1:
                    level = ctx.bold_level
                else:  # several bold lines in a row: a bold paragraph, not a heading
                    blocks.append(Block("paragraph", "**" + joined + "**"))
                    cur = None
                    return
            blocks.append(Block("heading", "#" * level + " " + joined, level=level))
        elif cur["kind"] == "list_item":
            blocks.append(Block("list_item", cur["marker"] + _join_lines(texts, vocab)))
        else:
            blocks.append(Block("paragraph", _join_lines(texts, vocab)))
        cur = None

    prev: dict | None = None
    for it in items:
        if it["kind"] == "table":
            flush()
            blocks.append(Block("table", _table_markdown(it["rows"]), rows=it["rows"]))
            prev = None
            continue

        text = it["text"].strip()
        if not text:
            continue
        level = _heading_level(it, body_size, ctx)
        gap = (it["top"] - prev["bottom"]) if prev else math.inf
        jumped = gap < -2 * max(body_size, 1)  # moved back up the page: a new column
        para_gap = gap > typical_gap * 1.7 + 1.0
        list_match = LIST_RE.match(text) if level == 0 else None
        if level == 0 and not list_match and any(w.get("leader_after") for w in it["words"][:-1]):
            list_match = LIST_RE.match("- " + text)  # table-of-contents entry: one item per line

        if level:
            same_heading = (
                cur is not None
                and cur["kind"] == "heading"
                and cur["level"] == level
                and not jumped
                and gap <= 0.9 * max(it["size"], 1)
            )
            if not same_heading:
                flush()
                cur = {"kind": "heading", "level": level, "lines": []}
            cur["lines"].append(it)
        elif list_match:
            flush()
            if list_match.group("num"):
                marker = list_match.group("num").strip("()").rstrip(".)") + ". "
                body = list_match.group("body")
            elif list_match.group("alpha"):
                marker = "- "
                body = list_match.group("alpha") + " " + list_match.group("body")
            else:
                marker = "- "
                body = list_match.group("body")
            cur = {"kind": "list_item", "marker": marker, "lines": [dict(it, text=body)], "x0": it["x0"]}
        else:
            continues = (
                cur is not None
                and cur["kind"] in ("paragraph", "list_item")
                and not para_gap
                and prev is not None
                and abs(it["size"] - prev["size"]) <= 1
            )
            if continues and jumped:
                # Moving to the top of the next column: keep the paragraph only if the
                # sentence clearly carries on (no full stop, next line starts lowercase).
                prev_text = prev["text"].rstrip()
                continues = not prev_text.endswith((".", "!", "?", ":")) and (
                    text[:1].islower() or prev_text.endswith("-")
                )
            if continues and cur["kind"] == "list_item" and it["x0"] < cur["x0"] - 1:
                continues = False  # a line that starts left of the bullet ends the list item
            if continues and cur["kind"] == "paragraph" and prev is not None:
                # A short line ending a sentence closes the paragraph (ragged text with no spacing).
                col_right = max(ln["x1"] for ln in cur["lines"])
                col_left = min(ln["x0"] for ln in cur["lines"])
                short = prev["x1"] < col_right - 0.15 * max(col_right - col_left, 1)
                if short and prev["text"].rstrip().endswith((".", "!", "?", ":")):
                    continues = False
            if not continues and it.get("ocr") and cur is not None and cur["kind"] == "paragraph" and prev:
                # OCR line heights wobble, so spacing alone splits paragraphs mid-sentence.
                prev_text = prev["text"].rstrip()
                if (prev_text.endswith("-") or not prev_text.endswith((".", "!", "?", ":"))) and text[:1].islower():
                    continues = gap < 3 * max(body_size, 1) and not jumped
            if not continues:
                flush()
                cur = {"kind": "paragraph", "lines": []}
            cur["lines"].append(it)
        prev = it
    flush()
    return blocks


# --------------------------------------------------------------------------- #
# OCR
# --------------------------------------------------------------------------- #
def _ocr_into_raw(raw: dict, pdfium_doc, opts: ConvertOptions) -> None:
    """OCR a page and replace its text layer with the OCR words, as line dicts in points."""
    import pytesseract
    from PIL import ImageFilter, ImageOps

    page = pdfium_doc[raw["page"] - 1]
    try:
        scale = opts.ocr_dpi / 72
        image = page.render(scale=scale, grayscale=True).to_pil().convert("L")
    finally:
        page.close()
    # A 3x3 median removes scanner speckle (which Tesseract reads as stray punctuation)
    # without hurting strokes at OCR resolutions; autocontrast lifts faded scans.
    image = ImageOps.autocontrast(image.filter(ImageFilter.MedianFilter(3)), cutoff=1)
    # Even a 1-degree tilt mixes up table rows across a page width, so straighten first.
    image = _deskew(image)

    data = pytesseract.image_to_data(image, lang=opts.ocr_languages, output_type=pytesseract.Output.DICT)
    by_line: dict[tuple[int, int, int], list[dict]] = {}
    confidences: list[float] = []
    for i, text in enumerate(data["text"]):
        text = (text or "").strip()
        try:
            conf = float(data["conf"][i])
        except (TypeError, ValueError):
            conf = -1.0
        if not text or conf < 0:
            continue
        left, top = int(data["left"][i]), int(data["top"][i])
        width, height = int(data["width"][i]), int(data["height"][i])
        confidences.append(conf)
        if conf < OCR_MIN_WORD_CONF and not (len(text) > 3 and conf >= 30 and text.isalpha() and text.islower()):
            continue
        if len(text) >= 3 and height > 1.8 * width:
            continue  # vertical text (margin stamps, rotated labels)
        text = re.sub(r"(?<=[$€£¥])[_—–-]+(?=\d)", "", text).strip("_|")  # '$_22,360' -> '$22,360'
        if not text:
            continue
        key = (int(data["block_num"][i]), int(data["par_num"][i]), int(data["line_num"][i]))
        by_line.setdefault(key, []).append({
            "text": text,
            "x0": left / scale,
            "x1": (left + width) / scale,
            "top": top / scale,
            "bottom": (top + height) / scale,
            "conf": conf,
            "ocr": True,
            "upright": True,
            "fontname": "",
        })

    words: list[dict] = []
    for ws in by_line.values():
        # One size per Tesseract line (its height), so a line's words agree with each other.
        line_h = max(w["bottom"] for w in ws) - min(w["top"] for w in ws)
        size = round(line_h / 1.2 * 2) / 2 or 1.0
        for w in ws:
            w["size"] = size
            w["baseline"] = max(x["bottom"] for x in ws) - 0.2 * size
        words.extend(ws)

    lines = [ln for ln in (_finish_line(_strip_leaders(ws)) for ws in _group_lines(words)) if ln]
    if not lines:
        return  # OCR found nothing: keep whatever text layer the page has
    raw.update(
        lines=lines,
        tables=[],
        figures=[],
        ocr=True,
        ocr_confidence=round(statistics.mean(confidences) / 100, 3) if confidences else None,
    )


def _deskew(image):
    """Rotate a scanned page so its text lines are horizontal (finds tilts up to 5 degrees)."""
    try:
        import numpy as np
        from PIL import Image
    except ImportError:
        return image
    w, h = image.size
    factor = 900 / max(w, h)
    small = image.resize((max(1, int(w * factor)), max(1, int(h * factor))))
    ink = Image.fromarray(((np.asarray(small) < 140) * 255).astype("uint8"))

    def score(angle: float) -> float:
        rows = np.asarray(ink.rotate(angle, resample=Image.BILINEAR)).sum(axis=1, dtype=np.float64)
        return float(np.square(np.diff(rows)).sum())  # sharp row edges = level text lines

    if not np.asarray(ink).any():
        return image
    best = max(np.arange(-5.0, 5.01, 0.5), key=score)
    best = max(np.arange(best - 0.5, best + 0.51, 0.1), key=score)
    if abs(best) < 0.15:
        return image
    return image.rotate(float(best), resample=Image.BICUBIC, fillcolor=255)
