"""PDF -> Markdown extraction engine.

This module has no Apify dependency, so it can be run and tested locally.

Pipeline for one document:
  1. Read the selected pages' words (with font size / weight) and ruled
     tables using pdfplumber.
  2. Work out the body font size, find running headers/footers and page
     numbers that repeat across pages (they are dropped), and detect
     two-column layouts so columns are read left-then-right.
  3. Turn text lines into blocks: headings (from font size or bold),
     list items, paragraphs (with hyphenated line breaks re-joined) and
     Markdown tables.
  4. Pages with no usable text layer (scans, photos) are rendered with
     pypdfium2 and read with Tesseract OCR.
"""
from __future__ import annotations

import math
import re
import statistics
from collections import Counter
from dataclasses import dataclass, field

import pdfplumber
import pypdfium2 as pdfium

# A page with fewer real characters than this, plus an image, is treated as scanned.
MIN_TEXT_CHARS = 25
# Share of the page height treated as header / footer margin.
MARGIN_SHARE = 0.08

# Bullet glyphs, including the private-use code points Word/Symbol/Wingdings fonts produce.
BULLETS = "•●▪■□◦‣·∙⁃○➢➤►✓✔\uf0b7\uf0a7\uf0d8\uf0fc\uf076\uf06e\uf0a8\\-–—*"
LIST_RE = re.compile(
    rf"^(?:(?P<bullet>[{BULLETS}])|(?P<num>\(?\d{{1,3}}[.)])|(?P<alpha>\(?[a-z]\)))\s+(?P<body>.+)$"
)
CID_RE = re.compile(r"\(cid:\d+\)")
PAGE_NUMBER_RE = re.compile(r"^(?:page\s*)?\d{1,4}(?:\s*(?:of|/)\s*\d{1,4})?$", re.IGNORECASE)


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
        body_size = _body_font_size(raw_pages)
        repeated = _repeated_margin_texts(raw_pages)

        needs_ocr = [r for r in raw_pages if _wants_ocr(r, opts.ocr)]
        pdfium_doc = pdfium.PdfDocument(path) if needs_ocr else None
        try:
            pages = [_finish_page(r, body_size, repeated, opts, pdfium_doc) for r in raw_pages]
        finally:
            if pdfium_doc is not None:
                pdfium_doc.close()

    return DocumentResult(page_count=page_count, pages=pages, metadata=metadata)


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
# Pass 1: read words, lines and tables from each page
# --------------------------------------------------------------------------- #
def _read_page(page, number: int) -> dict:
    raw = {
        "page": number,
        "width": float(page.width),
        "height": float(page.height),
        "lines": [],
        "tables": [],
        "text_ok": False,
        "has_images": False,
    }
    try:
        raw["has_images"] = bool(page.images)
        tables = []
        try:
            found = page.find_tables()
        except Exception:
            found = []
        for t in found:
            rows = _clean_rows(t.extract())
            if len(rows) >= 2 and len(rows[0]) >= 2:
                x0, top, x1, bottom = t.bbox
                tables.append({"kind": "table", "x0": x0, "x1": x1, "top": top, "bottom": bottom, "rows": rows})
        # A size-relative tolerance keeps tightly-set (e.g. LaTeX, justified) words apart.
        words = page.extract_words(extra_attrs=["size", "fontname"], x_tolerance_ratio=0.15)
        # Rotated text (margin stamps like arXiv IDs, decorative or curved text) is noise for LLMs.
        words = [w for w in words if w.get("upright", True)]
        if tables:
            words = [w for w in words if not _inside_any(w, tables)]
        raw["tables"] = tables
        raw["lines"] = [_finish_line(ws) for ws in _group_lines(words)]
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


def _inside_any(word: dict, boxes: list[dict]) -> bool:
    cx = (word["x0"] + word["x1"]) / 2
    cy = (word["top"] + word["bottom"]) / 2
    return any(b["x0"] - 1 <= cx <= b["x1"] + 1 and b["top"] - 1 <= cy <= b["bottom"] + 1 for b in boxes)


def _group_lines(words: list[dict]) -> list[list[dict]]:
    """Group words into visual lines by vertical position."""
    lines: list[list[dict]] = []
    mids: list[float] = []
    for w in sorted(words, key=lambda w: (w["top"], w["x0"])):
        mid = (w["top"] + w["bottom"]) / 2
        tol = max(2.0, 0.45 * float(w.get("size") or 10))
        for i in range(len(lines) - 1, max(-1, len(lines) - 4), -1):
            if abs(mids[i] - mid) <= tol:
                lines[i].append(w)
                break
        else:
            lines.append([w])
            mids.append(mid)
    return lines


def _finish_line(words: list[dict]) -> dict:
    words = sorted(words, key=lambda w: w["x0"])
    parts: list[str] = []
    for i, w in enumerate(words):
        if i:
            prev = words[i - 1]
            gap = w["x0"] - prev["x1"]
            if gap > 0.15 * float(w.get("size") or 10):
                parts.append(" ")
        parts.append(w["text"])
    text = "".join(parts).replace("\u00ad", "-").strip()
    # Unmapped glyphs show up as "(cid:NN)". At the start of a line followed by text
    # they're almost always bullets; anywhere else they're noise.
    text = re.sub(r"^\(cid:\d+\)\s+(?=\S)", "• ", text)
    text = CID_RE.sub("", text).strip()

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
    return {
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


def _is_bold(fontname: str) -> bool:
    f = (fontname or "").lower()
    return any(k in f for k in ("bold", "black", "heavy", "semibold", "demi"))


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
def _body_font_size(raw_pages: list[dict]) -> float:
    weights: Counter = Counter()
    for r in raw_pages:
        for ln in r["lines"]:
            weights[ln["size"]] += len(ln["text"])
    return weights.most_common(1)[0][0] if weights else 10.0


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
    threshold = max(3, math.ceil(0.5 * len(raw_pages)))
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
def _finish_page(raw, body_size, repeated, opts, pdfium_doc) -> PageResult:
    if _wants_ocr(raw, opts.ocr) and pdfium_doc is not None:
        blocks, conf = _ocr_page(pdfium_doc, raw["page"] - 1, opts)
        if blocks:
            return PageResult(page=raw["page"], method="ocr", blocks=blocks, ocr_confidence=conf)
        # OCR found nothing: fall through to whatever text layer exists.

    lines = [ln for ln in raw["lines"] if not _is_margin_noise(ln, raw, repeated)]
    ordered = _reading_order(lines, raw["tables"], raw["width"])
    blocks = _blocks_from_items(ordered, body_size)
    return PageResult(page=raw["page"], method="text" if blocks else "empty", blocks=blocks)


def _spans(line: dict, x: float) -> bool:
    """Does this line run across vertical position x (i.e. it isn't split by a gutter there)?"""
    left_edge = None
    right_edge = None
    for w in line["words"]:
        if w["x0"] < x < w["x1"]:
            return True
        if w["x1"] <= x:
            left_edge = w["x1"] if left_edge is None else max(left_edge, w["x1"])
        elif w["x0"] >= x:
            right_edge = w["x0"] if right_edge is None else min(right_edge, w["x0"])
    if left_edge is None or right_edge is None:
        return False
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


def _reading_order(lines: list[dict], tables: list[dict], page_width: float) -> list[dict]:
    gutter = _find_gutter(lines, page_width)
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
    for ln in lines:
        if _spans(ln, gutter):
            full.append(ln)
            continue
        lw = [w for w in ln["words"] if w["x1"] <= gutter]
        rw = [w for w in ln["words"] if w["x0"] >= gutter]
        if lw:
            left.append(_finish_line(lw))
        if rw:
            right.append(_finish_line(rw))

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


def _heading_level(line: dict, body_size: float) -> int:
    text = line["text"].strip()
    if len(text) > 150 or not re.search(r"[^\W\d_]", text):
        return 0
    ratio = (line["size"] / body_size) if body_size else 1.0
    if ratio >= 1.6:
        return 1
    if ratio >= 1.3:
        return 2
    if ratio >= 1.12:
        return 3
    if line["bold"] and len(text) <= 90 and not text.endswith((".", ",", ";", ":")):
        return 4  # bold body-size line: a heading only if it stands alone (decided later)
    return 0


def _join_lines(texts: list[str]) -> str:
    out = ""
    for t in texts:
        t = t.strip()
        if not t:
            continue
        if not out:
            out = t
        elif out.endswith("-") and len(out) > 1 and out[-2].isalpha() and t[:1].islower():
            out = out[:-1] + t  # re-join a word hyphenated across lines
        else:
            out += " " + t
    return out


def _table_markdown(rows: list[list[str]]) -> str:
    def esc(c: str) -> str:
        return c.replace("|", "\\|")

    header, body = rows[0], rows[1:]
    lines = ["| " + " | ".join(esc(c) for c in header) + " |", "| " + " | ".join("---" for _ in header) + " |"]
    lines += ["| " + " | ".join(esc(c) for c in r) + " |" for r in body]
    return "\n".join(lines)


def _blocks_from_items(items: list[dict], body_size: float) -> list[Block]:
    text_lines = [it for it in items if it["kind"] == "line"]
    gaps = [
        b["top"] - a["bottom"]
        for a, b in zip(text_lines, text_lines[1:])
        if a["size"] == body_size and b["size"] == body_size and -1 < b["top"] - a["bottom"] < 3 * body_size
    ]
    typical_gap = statistics.median(gaps) if gaps else 0.3 * body_size

    blocks: list[Block] = []
    cur: dict | None = None  # {"kind", "level", "lines": [line dicts], "marker"}

    def flush():
        nonlocal cur
        if not cur:
            return
        texts = [ln["text"] for ln in cur["lines"]]
        if cur["kind"] == "heading":
            level = cur["level"]
            if level == 4:
                if len(texts) == 1:
                    level = 3
                else:  # several bold lines in a row: a bold paragraph, not a heading
                    blocks.append(Block("paragraph", "**" + _join_lines(texts) + "**"))
                    cur = None
                    return
            text = _join_lines(texts)
            blocks.append(Block("heading", "#" * level + " " + text, level=level))
        elif cur["kind"] == "list_item":
            blocks.append(Block("list_item", cur["marker"] + _join_lines(texts)))
        else:
            blocks.append(Block("paragraph", _join_lines(texts)))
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
        level = _heading_level(it, body_size)
        gap = (it["top"] - prev["bottom"]) if prev else math.inf
        jumped = gap < -2 * max(body_size, 1)  # moved back up the page: a new column
        para_gap = gap > typical_gap * 1.7 + 1.0
        list_match = LIST_RE.match(text) if level == 0 else None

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
def _ocr_page(pdfium_doc, index: int, opts: ConvertOptions) -> tuple[list[Block], float | None]:
    import pytesseract

    page = pdfium_doc[index]
    try:
        image = page.render(scale=opts.ocr_dpi / 72, grayscale=True).to_pil()
    finally:
        page.close()

    data = pytesseract.image_to_data(image, lang=opts.ocr_languages, output_type=pytesseract.Output.DICT)
    paragraphs: dict[tuple[int, int], dict[int, list[tuple[int, str, int]]]] = {}
    confidences: list[float] = []
    for i, word in enumerate(data["text"]):
        word = (word or "").strip()
        try:
            conf = float(data["conf"][i])
        except (TypeError, ValueError):
            conf = -1.0
        if not word or conf < 0:
            continue
        key = (int(data["block_num"][i]), int(data["par_num"][i]))
        line_no = int(data["line_num"][i])
        paragraphs.setdefault(key, {}).setdefault(line_no, []).append(
            (int(data["left"][i]), word, int(data["height"][i]))
        )
        confidences.append(conf)

    heights = [h for para in paragraphs.values() for ws in para.values() for (_, _, h) in ws]
    median_h = statistics.median(heights) if heights else 0
    blocks: list[Block] = []
    for key in sorted(paragraphs):
        para = paragraphs[key]
        lines = [" ".join(w for _, w, _ in sorted(ws)) for _, ws in sorted(para.items())]
        text = _join_lines(lines)
        if not text:
            continue
        para_h = statistics.median(h for ws in para.values() for (_, _, h) in ws)
        match = LIST_RE.match(text)
        if median_h and para_h >= 1.5 * median_h and len(text) <= 150:
            level = 1 if para_h >= 2.0 * median_h else 2
            blocks.append(Block("heading", "#" * level + " " + text, level=level))
        elif match and match.group("bullet"):
            blocks.append(Block("list_item", "- " + match.group("body")))
        else:
            blocks.append(Block("paragraph", text))
    conf = round(statistics.mean(confidences) / 100, 3) if confidences else None
    return blocks, conf
