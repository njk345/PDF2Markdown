"""Generate test PDFs that exercise each feature of the extractor."""
from __future__ import annotations

import os

from PIL import Image, ImageDraw, ImageFont
from pypdf import PdfReader, PdfWriter
from reportlab.lib.pagesizes import letter
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.pdfgen import canvas

W, H = letter
FONT_DIR = "/usr/share/fonts/truetype/dejavu"


def _wrap(text: str, font: str, size: float, width: float) -> list[str]:
    lines, cur = [], ""
    for word in text.split():
        trial = f"{cur} {word}".strip()
        if stringWidth(trial, font, size) <= width:
            cur = trial
        else:
            lines.append(cur)
            cur = word
    if cur:
        lines.append(cur)
    return lines


def _para(c, text, x, y, width, size=11, font="Helvetica", leading=14) -> float:
    c.setFont(font, size)
    for line in _wrap(text, font, size, width):
        c.drawString(x, y, line)
        y -= leading
    return y - 8  # paragraph spacing


def _chrome(c, n, total):
    c.setFont("Helvetica", 8)
    c.drawString(72, H - 40, "ACME Corp - Annual Report 2026 - Confidential")
    c.drawString(W / 2 - 20, 30, f"Page {n} of {total}")


LEFT_TEXT = ("LEFTCOL alpha one. The left column talks about revenue growth across every region and "
             "keeps going for a while so that it wraps over many lines in a narrow column. ") * 3
RIGHT_TEXT = ("RIGHTCOL beta two. The right column covers operating costs and hiring plans and also "
              "wraps over many lines so the layout really has two columns side by side. ") * 3


def make_report(path: str) -> None:
    c = canvas.Canvas(path, pagesize=letter)
    total = 4

    # Page 1: title, headings, paragraphs, hyphenation, lists, bold heading
    _chrome(c, 1, total)
    c.setFont("Helvetica-Bold", 24)
    c.drawString(72, H - 100, "Annual Report 2026")
    c.setFont("Helvetica-Bold", 15)
    c.drawString(72, H - 140, "Business Overview")
    y = H - 165
    c.setFont("Helvetica", 11)
    c.drawString(72, y, "Our results this year reflect strong perfor-")
    c.drawString(72, y - 14, "mance in every segment and disciplined cost control across the group.")
    y = y - 14 - 22
    y = _para(c, "A second paragraph explains what changed in the fourth quarter and why it matters "
                 "for the coming year. It is long enough to wrap onto more than one line of text.", 72, y, W - 144)
    c.setFont("Helvetica-Bold", 11)
    c.drawString(72, y - 6, "Key Risks")
    y -= 28
    c.setFont("Helvetica", 11)
    c.drawString(72, y, "\u2022  Interest rates may stay higher for longer than planned,")
    c.drawString(84, y - 14, "which would raise our funding costs.")
    c.drawString(72, y - 30, "\u2022  Supply chain delays.")
    c.drawString(72, y - 50, "1.  Review pricing quarterly.")
    c.drawString(72, y - 66, "2.  Hedge currency exposure.")
    c.showPage()

    # Page 2: a ruled table with a pipe character in one cell
    _chrome(c, 2, total)
    c.setFont("Helvetica-Bold", 15)
    c.drawString(72, H - 100, "Segment Results")
    rows = [["Segment", "Revenue", "Margin"], ["Retail", "$120M", "18%"],
            ["Wholesale | B2B", "$80M", "12%"], ["Online", "$45M", "25%"]]
    x0, top, col_w, row_h = 72, H - 130, 150, 22
    for r, row in enumerate(rows):
        for ci, cell in enumerate(row):
            c.setFont("Helvetica-Bold" if r == 0 else "Helvetica", 10)
            c.drawString(x0 + ci * col_w + 6, top - (r + 1) * row_h + 7, cell)
    for r in range(len(rows) + 1):
        c.line(x0, top - r * row_h, x0 + 3 * col_w, top - r * row_h)
    for ci in range(4):
        c.line(x0 + ci * col_w, top, x0 + ci * col_w, top - len(rows) * row_h)
    _para(c, "The table above shows each segment's revenue and margin for the full year.",
          72, top - len(rows) * row_h - 30, W - 144)
    c.showPage()

    # Page 3: full-width heading over two columns
    _chrome(c, 3, total)
    c.setFont("Helvetica-Bold", 15)
    c.drawString(72, H - 100, "Regional Detail")
    col_w = (W - 144 - 24) / 2
    _para(c, LEFT_TEXT, 72, H - 130, col_w)
    _para(c, RIGHT_TEXT, 72 + col_w + 24, H - 130, col_w)
    c.showPage()

    # Page 4: closing paragraph
    _chrome(c, 4, total)
    _para(c, "In closing, we thank our customers, employees and shareholders for their continued support.",
          72, H - 100, W - 144)
    c.showPage()
    c.save()


def make_scanned(path: str) -> None:
    """A page that is only an image of text (no text layer), like a scan."""
    img = Image.new("L", (1700, 2200), 255)
    draw = ImageDraw.Draw(img)
    big = ImageFont.truetype(os.path.join(FONT_DIR, "DejaVuSans-Bold.ttf"), 64)
    body = ImageFont.truetype(os.path.join(FONT_DIR, "DejaVuSans.ttf"), 36)
    draw.text((150, 150), "Invoice Summary", font=big, fill=0)
    lines = ["This scanned page has no text layer at all.",
             "Total amount due is 4,250 dollars by March 31.",
             "Please contact billing with any questions."]
    for i, line in enumerate(lines):
        draw.text((150, 350 + i * 70), line, font=body, fill=0)
    img_path = path + ".png"
    img.save(img_path)
    c = canvas.Canvas(path, pagesize=letter)
    c.drawImage(img_path, 0, 0, width=W, height=H)
    c.showPage()
    c.save()
    os.remove(img_path)


def make_encrypted(src: str, path: str) -> None:
    writer = PdfWriter()
    for page in PdfReader(src).pages:
        writer.add_page(page)
    writer.encrypt(user_password="secret", owner_password="owner")
    with open(path, "wb") as f:
        writer.write(f)


def build_all(out_dir: str) -> dict:
    os.makedirs(out_dir, exist_ok=True)
    paths = {name: os.path.join(out_dir, f"{name}.pdf") for name in ("report", "scanned", "encrypted")}
    make_report(paths["report"])
    make_scanned(paths["scanned"])
    make_encrypted(paths["report"], paths["encrypted"])
    with open(os.path.join(out_dir, "garbage.pdf"), "wb") as f:
        f.write(b"%PDF-1.4\nthis is not really a pdf\n")
    paths["garbage"] = os.path.join(out_dir, "garbage.pdf")
    return paths
