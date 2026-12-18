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


# --------------------------------------------------------------------------- #
# Layouts that real documents throw at the extractor (see tests/test_quality.py)
# --------------------------------------------------------------------------- #
LETTER = ("Dear shareholders, this letter is set in a larger type than the financial pages that "
          "follow it, and every paragraph here is ordinary body text rather than a heading. ") * 3
SMALL = ("The notes to the financial statements are set in small type and run for many pages, so "
         "this size dominates the document as a whole even though the letter is larger. ") * 6


def make_mixed_sizes(path: str) -> None:
    """A 12pt letter followed by pages of 8pt notes, like an annual report with its 10-K."""
    c = canvas.Canvas(path, pagesize=letter)
    c.setFont("Helvetica-Bold", 18)
    c.drawString(72, H - 90, "Letter to Shareholders")
    y = H - 130
    for _ in range(3):
        y = _para(c, LETTER, 72, y, W - 144, size=12, leading=15)
    c.showPage()
    for _ in range(3):
        y = H - 90
        for _ in range(6):
            y = _para(c, SMALL, 72, y, W - 144, size=8, leading=10)
        c.showPage()
    c.save()


def make_layouts(path: str) -> None:
    c = canvas.Canvas(path, pagesize=letter)

    # Page 1: a borderless financial table ($ in its own column, header over two rows)
    c.setFont("Helvetica-Bold", 15)
    c.drawString(72, H - 90, "Underwriting Results")
    c.setFont("Helvetica", 10)
    top = H - 130
    c.drawString(300, top, "2023")
    c.drawString(420, top, "2022")
    c.drawString(290, top - 14, "Amount")
    c.drawString(360, top - 14, "%")
    c.drawString(410, top - 14, "Amount")
    c.drawString(480, top - 14, "%")
    data = [("Premiums written", "$", "22,360", "", "$", "16,962", ""),
            ("Premiums earned", "$", "21,938", "100.0", "$", "16,040", "100.0"),
            ("Losses and expenses", "", "12,664", "57.7", "", "10,605", "66.1"),
            ("Underwriting earnings", "$", "3,508", "", "$", "(237)", "")]
    for i, (label, s1, a1, p1, s2, a2, p2) in enumerate(data):
        y = top - 34 - i * 14
        c.drawString(72, y, label)
        c.drawString(280, y, s1)
        c.drawRightString(330, y, a1)
        c.drawRightString(375, y, p1)
        c.drawString(400, y, s2)
        c.drawRightString(450, y, a2)
        c.drawRightString(495, y, p2)
    _para(c, "Premiums written rose in 2023 on new property business and higher rates.", 72, top - 110, W - 144)

    # A table of contents with dot leaders
    c.setFont("Helvetica-Bold", 13)
    c.drawString(72, H - 330, "Contents")
    c.setFont("Helvetica", 10)
    for i, (title, page) in enumerate([("Chairman's Letter", "3"), ("Risk Factors", "K-25"), ("Financial Statements", "K-66")]):
        y = H - 355 - i * 16
        c.drawString(72, y, title)
        dots_from = 72 + stringWidth(title, "Helvetica", 10) + 6
        c.drawString(dots_from, y, " ." * int((470 - dots_from) / stringWidth(" .", "Helvetica", 10)))
        c.drawRightString(520, y, page)

    # Superscripts and a word hyphenated at a line break
    c.setFont("Helvetica", 11)
    y = H - 450
    c.drawString(72, y, "Training cost was 3.3")
    x = 72 + stringWidth("Training cost was 3.3 ", "Helvetica", 11)
    c.drawString(x, y, "\u00b7 10")
    x += stringWidth("\u00b7 10", "Helvetica", 11)
    c.setFont("Helvetica", 7)
    c.drawString(x, y + 4, "18")
    c.setFont("Helvetica", 11)
    c.drawString(x + stringWidth("18", "Helvetica", 7) + 3, y, "FLOPs on the English-")
    c.drawString(72, y - 14, "to-German task, which is lower than the cost to train any earlier model we tried.")
    c.showPage()

    # Page 2: a vector plot (axes, curves, tick labels, legend) beside a text column
    c.setFont("Helvetica", 10)
    px, py, pw, ph = 72, H - 300, 200, 150
    c.rect(px, py, pw, ph)
    for k in range(6):
        c.drawString(px + k * 38, py - 12, str(k * 10))
        c.drawRightString(px - 4, py + k * 28, str(k * 20))
    path_ = c.beginPath()
    path_.moveTo(px, py + 10)
    path_.curveTo(px + 60, py + 120, px + 120, py + 40, px + pw, py + 130)
    c.drawPath(path_, stroke=1, fill=0)
    path_ = c.beginPath()
    path_.moveTo(px, py + 5)
    path_.curveTo(px + 70, py + 60, px + 130, py + 20, px + pw, py + 70)
    c.drawPath(path_, stroke=1, fill=0)
    c.drawString(px + 120, py + 135, "plain-34")
    c.drawString(px + 120, py + 75, "ResNet-34")
    c.drawString(px + 80, py - 26, "iter. (1e4)")
    c.drawString(px, py - 44, "Figure 1. Training error of plain and residual networks.")
    col = ("RIGHTTEXT The right column carries on with the discussion of the experiment while "
           "the figure sits in the left column beside it. ") * 4
    _para(c, col, 310, H - 150, W - 310 - 72, size=10, leading=13)
    c.showPage()
    c.save()


def make_scanned_table(path: str) -> None:
    """A tilted scan of a table with a page number, as a photocopier would produce."""
    img = Image.new("L", (1700, 2200), 255)
    draw = ImageDraw.Draw(img)
    big = ImageFont.truetype(os.path.join(FONT_DIR, "DejaVuSans-Bold.ttf"), 56)
    body = ImageFont.truetype(os.path.join(FONT_DIR, "DejaVuSans.ttf"), 34)
    draw.text((150, 150), "Quarterly Sales", font=big, fill=0)
    rows = [("Region", "Spring", "Summer", "Autumn"), ("North", "1,200", "1,350", "1,410"),
            ("South", "980", "1,020", "1,105"), ("West", "2,310", "2,280", "2,465"),
            ("East", "1,640", "1,700", "1,820")]
    for i, row in enumerate(rows):
        y = 330 + i * 70
        draw.text((150, y), row[0], font=body, fill=0)
        for j, cell in enumerate(row[1:]):
            draw.text((700 + j * 300, y), cell, font=body, fill=0)
    draw.text((150, 760), "Sales grew in every region during the third quarter of the year.", font=body, fill=0)
    draw.text((830, 2080), "7", font=body, fill=0)
    img = img.rotate(1.2, resample=Image.BICUBIC, fillcolor=255)
    img_path = path + ".png"
    img.save(img_path)
    c = canvas.Canvas(path, pagesize=letter)
    c.drawImage(img_path, 0, 0, width=W, height=H)
    c.showPage()
    c.save()
    os.remove(img_path)


def build_quality(out_dir: str) -> dict:
    os.makedirs(out_dir, exist_ok=True)
    paths = {name: os.path.join(out_dir, f"{name}.pdf") for name in ("mixed", "layouts", "scanned_table")}
    make_mixed_sizes(paths["mixed"])
    make_layouts(paths["layouts"])
    make_scanned_table(paths["scanned_table"])
    return paths
