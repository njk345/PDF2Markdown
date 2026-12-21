"""Quality benchmark on real PDFs, used as a CI gate.

Downloads two arXiv papers and Berkshire Hathaway's 2023 annual report, makes degraded
"scans" of a few pages, converts everything with the Actor's engine and scores:

  headings   share of the papers' real section titles that come out as Markdown headings
  spurious   heading lines that are not real section titles (title excluded)
  tables     known table rows that come out as one Markdown table row with their key values
  order      anchor sentences of the two-column papers found in the right order
  fin_rows   annual-report statement rows whose label and numbers sit in clean cells
  long_heads annual-report headings over 20 words (paragraphs mistaken for headings)
  ocr_f1     word F1 of the scanned pages against the PDF's own text layer

The run fails if any score is worse than its threshold in THRESHOLDS, so a change can't
quietly lower quality. Raise a threshold when a change improves a score.

    python benchmarks/bench.py [--cache DIR] [--accuracy fast|auto|accurate]
"""
from __future__ import annotations

import argparse
import bisect
import collections
import io
import os
import random
import re
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from src.extract import ConvertOptions, convert_pdf  # noqa: E402

PDFS = {
    "attention": "https://arxiv.org/pdf/1706.03762v7",
    "resnet": "https://arxiv.org/pdf/1512.03385v1",
    "brk": "https://www.berkshirehathaway.com/2023ar/2023ar.pdf",
}
SCANS = {"scan_resnet": ("resnet", [1, 3, 6]), "scan_brk": ("brk", [4, 5, 6])}

# Minimum (or, for spurious/long_heads, maximum) scores. Current main meets all of them.
THRESHOLDS = {
    ("attention", "headings"): 24, ("attention", "spurious"): 5, ("attention", "tables"): 4, ("attention", "order"): 15,
    ("resnet", "headings"): 16, ("resnet", "spurious"): 9, ("resnet", "tables"): 6, ("resnet", "order"): 11,
    ("brk", "fin_rows"): 10, ("brk", "long_heads"): 2,
    ("scan_resnet", "ocr_f1"): 0.93, ("scan_brk", "ocr_f1"): 0.97,
}
LOWER_IS_BETTER = {"spurious", "long_heads"}

HEADINGS = {
    "attention": ["abstract", "1 introduction", "2 background", "3 model architecture", "3.1 encoder and decoder stacks",
                  "3.2 attention", "3.2.1 scaled dot-product attention", "3.2.2 multi-head attention",
                  "3.2.3 applications of attention in our model", "3.3 position-wise feed-forward networks",
                  "3.4 embeddings and softmax", "3.5 positional encoding", "4 why self-attention", "5 training",
                  "5.1 training data and batching", "5.2 hardware and schedule", "5.3 optimizer", "5.4 regularization",
                  "6 results", "6.1 machine translation", "6.2 model variations", "6.3 english constituency parsing",
                  "7 conclusion", "references"],
    "resnet": ["abstract", "1. introduction", "2. related work", "3. deep residual learning", "3.1. residual learning",
               "3.2. identity mapping by shortcuts", "3.3. network architectures", "3.4. implementation",
               "4. experiments", "4.1. imagenet classification", "4.2. cifar-10 and analysis",
               "4.3. object detection on pascal and ms coco", "references", "a. object detection baselines",
               "b. object detection improvements", "c. imagenet localization"],
}
TABLE_ROWS = {
    "attention": [["self-attention", "o(1)"], ["transformer (big)", "28.4", "41.8"], ["big", "1024", "4096", "300k"],
                  ["petrov et al", "90.4"]],
    "resnet": [["conv1", "112"], ["34 layers", "28.54", "25.03"], ["resnet-152", "21.43", "5.71"],
               ["resnet-152", "19.38", "4.49"], ["ilsvrc", "3.57"], ["110", "1.7m", "6.43"], ["vgg-16", "73.2", "70.4"],
               ["resnet-101", "83.8"]],
}
ORDER = {
    "attention": ["the dominant sequence transduction models", "recurrent neural networks, long short-term memory",
                  "the goal of reducing sequential computation", "most competitive neural sequence transduction models",
                  "an attention function can be described", "we call our particular attention",
                  "instead of performing a single attention function", "in addition to attention sub-layers",
                  "since our model contains no recurrence", "in this section we compare various aspects",
                  "this section describes the training regime",
                  "on the wmt 2014 english-to-german translation task, the big transformer",
                  "to evaluate the importance of different components", "to evaluate if the transformer can generalize",
                  "in this work, we presented the transformer"],
    "resnet": ["deeper neural networks are more difficult to train", "the depth of representations is of central importance",
               "when deeper networks are able to start converging", "similar phenomena are also shown on the cifar",
               "this reformulation is motivated by the counterintuitive", "we adopt residual learning to every few stacked",
               "here x and y are the input and output", "we evaluate our method on the imagenet 2012",
               "we conducted more studies on the cifar-10", "in this section we introduce our detection method",
               "our localization algorithm is based on"],
}
FIN_ROWS = [
    ["unpaid losses and loss adjustment expenses", "111,082", "107,472"], ["unearned premiums", "30,507", "28,657"],
    ["total liabilities", "499,208", "466,784"], ["accumulated other comprehensive income", "(3,763)", "(5,052)"],
    ["treasury stock, at cost", "(76,802)", "(67,826)"], ["insurance premiums earned", "83,403", "74,576", "69,460"],
    ["total revenues", "364,482", "302,020", "276,185"],
    ["investment and derivative contract gains (losses)", "74,855", "(67,899)", "78,542"],
    ["interest expense", "1,258", "1,187", "1,086"], ["freight rail transportation revenues", "23,791", "25,802", "23,177"],
]


def norm(s: str) -> str:
    s = re.sub(r"</?(sup|sub|span|b|i|em|strong)[^>]*>", "", s)
    s = s.replace("$", "").replace("**", "").replace("`", "").replace("\\", "")
    s = re.sub(r"(?<!\w)_|_(?!\w)", "", s)
    return re.sub(r"\s+", " ", s).strip().lower()


def score_paper(name: str, md: str) -> dict:
    lines = md.split("\n")
    heads = [norm(re.sub(r"^#+\s*", "", ln)) for ln in lines if re.match(r"^#{1,6}\s", ln)]

    def match(gt: str, h: str) -> bool:
        return h == gt or (h.startswith(gt) and len(h) < len(gt) + 4)

    gts = HEADINGS[name]
    rows = [norm(ln) for ln in lines if ln.strip().startswith("|")]
    flat = re.sub(r"(\w)-\s*\n\s*(\w)", r"\1\2", md)
    flat = norm(re.sub(r"-\s+", "-", flat).replace("\n", " "))
    lis: list[int] = []
    for p in (flat.find(a) for a in ORDER[name]):
        if p >= 0:
            i = bisect.bisect_left(lis, p)
            lis[i:i + 1] = [p]
    return {
        "headings": sum(any(match(g, h) for h in heads) for g in gts),
        "spurious": max(0, sum(not any(match(g, h) for g in gts) for h in heads) - 1),
        "tables": sum(any(all(k in r for k in ks) for r in rows) for ks in TABLE_ROWS[name]),
        "order": len(lis),
    }


def _cells(line: str) -> list[str]:
    line = re.sub(r"<br>|<[^>]+>|\*\*|\\|\$", "", line)
    line = re.sub(r"\(\s*([\d,]+)\s*\|?\s*\)", r"(\1)", line)
    cells = (re.sub(r"\s+", " ", c).strip().strip("_").lower() for c in line.strip().strip("|").split("|"))
    return [c for c in cells if c]


def score_report(md: str) -> dict:
    rows = [_cells(ln) for ln in md.split("\n") if ln.strip().startswith("|")]
    heads = [ln for ln in md.split("\n") if re.match(r"^#{1,6}\s", ln)]
    return {
        "fin_rows": sum(any(r[:len(g)] == g for r in rows) for g in FIN_ROWS),
        "long_heads": sum(len(h.split()) > 20 for h in heads),  # the "#" marker counts as one
    }


def _words(text: str) -> collections.Counter:
    text = re.sub(r"<[^>]+>|!\[[^\]]*\]\([^)]*\)", "", text)
    text = re.sub(r"(\w)-\s*\n\s*(\w)", r"\1\2", text)
    return collections.Counter(w for w in re.findall(r"[a-z0-9]+(?:[.,'][a-z0-9]+)*", text.lower()) if len(w) > 1)


def score_scan(md: str, reference: str) -> dict:
    ref, hyp = _words(reference), _words(md)
    hit = sum((ref & hyp).values())
    recall, precision = hit / max(1, sum(ref.values())), hit / max(1, sum(hyp.values()))
    return {"ocr_f1": round(2 * precision * recall / max(1e-9, precision + recall), 3)}


def make_scan(src: str, pages: list[int], out: str) -> str:
    """Rasterize pages at 200 dpi with a slight tilt, blur, speckle and JPEG artefacts; return their text layer."""
    import pypdfium2 as pdfium
    from PIL import Image, ImageFilter

    doc = pdfium.PdfDocument(src)
    rng = random.Random(1)
    images, texts = [], []
    for p in pages:
        page = doc[p - 1]
        texts.append(page.get_textpage().get_text_range())
        im = page.render(scale=200 / 72, grayscale=True).to_pil().convert("L")
        im = im.rotate(0.8, expand=False, fillcolor=255, resample=Image.BICUBIC).filter(ImageFilter.GaussianBlur(0.6))
        px = im.load()
        w, h = im.size
        for _ in range(w * h // 400):
            px[rng.randrange(w), rng.randrange(h)] = rng.choice([0, 90, 200])
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=55)
        images.append(Image.open(buf).convert("L"))
    images[0].save(out, save_all=True, append_images=images[1:], resolution=200)
    doc.close()
    return "\n".join(texts)


def fetch(url: str, path: str) -> None:
    if os.path.exists(path) and os.path.getsize(path) > 0:
        return
    for attempt in range(4):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "pdf2markdown-benchmark"})
            with urllib.request.urlopen(req, timeout=120) as resp, open(path + ".part", "wb") as f:
                f.write(resp.read())
            os.replace(path + ".part", path)
            return
        except OSError:
            if attempt == 3:
                raise
            time.sleep(5 * 2 ** attempt)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cache", default=os.path.join(ROOT, ".benchmark-cache"))
    ap.add_argument("--accuracy", default="fast", choices=["fast", "auto", "accurate"])
    ap.add_argument("--out", help="directory to write each converted document's Markdown to")
    args = ap.parse_args()
    os.makedirs(args.cache, exist_ok=True)
    if args.out:
        os.makedirs(args.out, exist_ok=True)

    paths = {}
    for name, url in PDFS.items():
        paths[name] = os.path.join(args.cache, name + ".pdf")
        fetch(url, paths[name])
    refs = {}
    for name, (src, pages) in SCANS.items():
        paths[name] = os.path.join(args.cache, name + ".pdf")
        refs[name] = make_scan(paths[src], pages, paths[name])

    scores, seconds = {}, {}
    for name, path in paths.items():
        t = time.time()
        doc = convert_pdf(path, ConvertOptions(accuracy=args.accuracy))
        seconds[name] = time.time() - t
        md = "\n\n".join(p.markdown for p in doc.pages)
        if args.out:
            with open(os.path.join(args.out, name + ".md"), "w") as f:
                f.write(md)
        if name in HEADINGS:
            scores[name] = score_paper(name, md)
        elif name == "brk":
            scores[name] = score_report(md)
        else:
            scores[name] = score_scan(md, refs[name])

    failures = []
    report = ["| Document | Metric | Score | Threshold | |", "| --- | --- | --- | --- | --- |"]
    for name, metrics in scores.items():
        for metric, value in metrics.items():
            limit = THRESHOLDS.get((name, metric))
            ok = limit is None or (value <= limit if metric in LOWER_IS_BETTER else value >= limit)
            if not ok:
                failures.append(f"{name} {metric}: {value} (threshold {limit})")
            report.append(f"| {name} | {metric} | {value} | {'' if limit is None else limit} | {'ok' if ok else 'FAIL'} |")
    report.append("")
    report.append("Seconds: " + ", ".join(f"{n} {s:.1f}" for n, s in seconds.items()) + f" (accuracy={args.accuracy})")
    text = "\n".join(report)
    print(text)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
            f.write("## Conversion quality benchmark\n\n" + text + "\n")
    if failures:
        print("\nBenchmark regressions:\n  " + "\n  ".join(failures), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
