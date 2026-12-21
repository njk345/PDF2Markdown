# PDF to Markdown Pro: Tables, OCR & RAG Chunks

Turn PDFs, Word and PowerPoint files, web pages and scanned images into clean, structured Markdown that LLMs and RAG pipelines can actually use. **You only pay for pages that convert.** Paste links or upload files. Empty pages, failed downloads and unreadable files are free.

## Why this one

Most PDF extractors dump raw text: columns mixed together, page headers repeated on every page, tables flattened into word soup. This Actor rebuilds the document's structure:

- **Real headings** (`#`, `##`, `###`) detected from font size and weight and ranked across the document, so chunkers and LLMs can see the sections. Mixed documents (a letter in large type before pages of small-print financials) keep their paragraphs as paragraphs.
- **Two-column layouts read in the right order** (left column, then right), as in research papers and reports.
- **Running headers, footers and page numbers removed**, so they don't pollute every chunk.
- **Tables as Markdown and as JSON rows**: ruled tables, and borderless tables found from how the columns line up (financial statements, academic tables). `$` signs and closing brackets are kept with their numbers, and headers split over two rows (`2023` over `Amount` and `%`) are joined.
- **Figures don't leak into the text**: axis labels, tick numbers and diagram labels are dropped, captions kept, and plots are never mistaken for tables.
- **Math that reads right**: symbols stay on their line, and superscripts and subscripts are marked (`10^20`, `d_model`).
- **Lists kept as lists**, with words that were hyphenated across lines joined back together (while real hyphens, as in `English-to-German`, stay). Table-of-contents dot leaders are cleaned up.
- **OCR for scanned pages** (Tesseract), switched on automatically only for image pages with no text layer. Scans are straightened and despeckled first, and OCR'd pages get the same headings, tables and header/footer cleanup as text pages.
- **Accurate mode for hard pages** (optional): set `accuracy` to `auto` and pages with tables, or with a table caption the fast engine couldn't turn into a table, plus scanned pages, are re-converted with the [Docling](https://github.com/docling-project/docling) layout and table models. Every other page stays on the fast engine and the fast price.
- **RAG-ready chunks** that follow sections, carry their heading path and page numbers, and split long tables by row with the header repeated.
- **More than PDFs**: Word (`.docx`), PowerPoint (`.pptx`) and HTML files keep their headings, lists and tables. Images (PNG, JPEG, TIFF, BMP, WebP) go through the same OCR as scanned PDFs. The type is detected from the file itself, not the link.
- **Spending limits respected**: set a max cost per run and the Actor stops cleanly before going over it.

## How it compares

We ran the same PDFs through this Actor and the best-known open-source converters, and scored every output against hand-made answer keys: the real section headings, key table rows, paragraph order, and the exact figures in a financial statement. The test set is two research papers (*Attention Is All You Need* and the *ResNet* paper), Berkshire Hathaway's 152-page 2023 annual report, and scanned copies of pages from both.

| | This Actor (fast) | This Actor (`accuracy: auto`) | Docling | Marker | PyMuPDF4LLM | MarkItDown |
|---|---|---|---|---|---|---|
| Section headings found (40 in the two papers) | **40/40** | **40/40** | **40/40** | 30/40 | 39/40 | 0/40 |
| Key table rows found (12 in the two papers) | 10/12 | **12/12** | **12/12** | 11/12 | **12/12** | 4/12 |
| Paragraphs in the right reading order (26) | **26/26** | **26/26** | 25/26 | **26/26** | **26/26** | 2/26 |
| Annual report financial rows exactly right (10) | **10/10** | **10/10** | **10/10** | **10/10** | **10/10** | 0/10 |
| OCR word accuracy on scanned paper pages | 95.5% | 94.8% | 92.4% | **96.5%** | no OCR | no OCR |
| OCR word accuracy on scanned annual report pages | 99.4% | 98.5% | 89.2% | **99.7%** | no OCR | no OCR |

Docling and Marker run machine-learning layout models, which need a lot of memory and, for good speed, a GPU. This Actor matches or beats them on headings, reading order and financial tables, and comes within a point of the best on scans, with a lightweight engine: the full 152-page annual report converts in about 24 seconds using under 60 MB of memory, which is what keeps the price at $0.80 per 1,000 pages. Where the fast engine still trails is complex academic tables with merged cells; `accuracy: auto` sends those pages to Docling's layout and table models and closes the gap.

Scores from 18 December 2026, using Docling 2.159, Marker 2.2 and current PyMuPDF4LLM and MarkItDown with default settings.

## Pricing

| Event | Price |
|---|---|
| Page converted from its text layer | $0.80 per 1,000 pages |
| Scanned page converted with OCR | $2.50 per 1,000 pages |
| Page converted with layout models (`accuracy` `auto` or `accurate`) | $6.00 per 1,000 pages |
| Empty page, failed or unreadable file | Free |

Word, PowerPoint and HTML pages are billed as text pages ($0.80 per 1,000). A slide is one page. Word and HTML files have no fixed pages, so they're split into pages of up to 3,000 characters (about one printed page), always between paragraphs, tables or list items. An image is billed like a scanned page.

Each page is charged once, at the rate of the engine that produced it. In `auto` mode only the pages sent to the layout models cost $6.00 per 1,000; the rest stay at $0.80.

Examples: a 20-page report costs $0.016. 1,000 ten-page PDFs cost $8. A 100-page scanned contract costs $0.25. No platform usage charges on top, apart from Apify's standard start fee of $0.00005 per run.

## Input

```json
{
  "urls": ["https://arxiv.org/pdf/1706.03762"],
  "outputMode": "pages",
  "ocr": "auto",
  "pages": "1-10",
  "chunkSize": 800
}
```

| Field | What it does |
|---|---|
| `urls` | Direct links to PDF, Word (`.docx`), PowerPoint (`.pptx`), HTML or image files: public URLs, presigned S3/GCS links or Apify key-value store record URLs. |
| `files` | Files uploaded from your computer in the input form, in the same formats. Converted along with `urls`. |
| `outputMode` | `pages` (one row per page), `document` (one row per PDF) or `chunks` (ready-to-embed RAG chunks). |
| `accuracy` | `fast` (default, cheapest), `auto` (layout models only on pages with tables, missed tables or scans) or `accurate` (layout models on every page). Model pages take about 3 to 5 seconds each; give the run 8 GB of memory or more (with under 4 GB the run falls back to `fast`). |
| `ocr` | `auto` (scanned pages only), `off`, or `force` (every page, for PDFs whose text layer is garbage). |
| `ocrLanguages` | Tesseract codes joined with `+`, e.g. `eng+fra`. Included: eng, spa, fra, deu, ita, por. |
| `pages` | Page selection for every PDF, e.g. `1-3, 7, 10-`. |
| `maxPagesPerPdf` | Caps what one long document can cost (default 300). |
| `includeTablesJson` | Also return each table as rows (default on). |
| `chunkSize` / `chunkOverlap` | Chunk length and overlap in approximate tokens (chunks mode). |
| `maxFileSizeMb` | Skips PDFs larger than this, free of charge, with `errorCode` `TOO_LARGE` (default 100). |
| `maxConcurrency` | How many PDFs to convert at once. `0` (default) picks automatically from the run's memory, about one per 2 GB; the cap is 16. |

## Output

**Pages mode** (one row per page):

```json
{
  "url": "https://example.com/annual-report.pdf",
  "fileName": "annual-report.pdf",
  "fileType": "pdf",
  "pageCount": 4,
  "page": 2,
  "method": "text",
  "markdown": "## Segment Results\n\n| Segment | Revenue | Margin |\n| --- | --- | --- |\n| Retail | $120M | 18% |",
  "tables": [{ "rows": [["Segment", "Revenue", "Margin"], ["Retail", "$120M", "18%"]] }],
  "charCount": 412,
  "tokenEstimate": 103
}
```

**Chunks mode** (one row per chunk):

```json
{
  "url": "https://example.com/annual-report.pdf",
  "chunkIndex": 3,
  "chunkCount": 12,
  "pageStart": 2,
  "pageEnd": 3,
  "headings": ["Annual Report 2026", "Segment Results"],
  "text": "## Segment Results\n\n...",
  "tokenEstimate": 640
}
```

`method` says which engine produced the page: `text`, `ocr`, `accurate` (layout models) or `empty`.

Files that fail come back as a free row with `errorCode` (`DOWNLOAD_FAILED`, `UNSUPPORTED_FORMAT`, `TOO_LARGE`, `ENCRYPTED`, `CORRUPT_PDF`, `CORRUPT_FILE`, `OUT_OF_MEMORY`) and a plain-English `error`. A run summary is saved to the key-value store as `SUMMARY`.

## Use it from code or an AI agent

```python
from apify_client import ApifyClient

client = ApifyClient("<YOUR_APIFY_TOKEN>")
run = client.actor("<your-username>/pdf-to-markdown-pro").call(run_input={
    "urls": ["https://arxiv.org/pdf/1706.03762"],
    "outputMode": "chunks",
})
for chunk in client.dataset(run["defaultDatasetId"]).iterate_items():
    print(chunk["headings"], chunk["text"][:80])
```

It also works as a tool for AI agents through Apify's MCP server: an agent hands it a PDF link and gets Markdown back.

## Good to know

- **Complex tables** (merged cells, nested brackets, tables inside figures) can come out with cells shifted or merged in `fast` mode. `accuracy: auto` fixes most of them.
- **Accurate mode is slower**: about 3 to 5 seconds per model page and about 2.5 GB of memory per worker, against a fraction of a second and under 60 MB in fast mode.
- **Math formulas** come out as plain text with `^` and `_` marks, not LaTeX.
- **Dot leaders on scans** (a scanned table of contents) can confuse OCR.
- **Password-protected PDFs** are skipped (free).
- **Old Office formats** (`.doc`, `.ppt`), spreadsheets and e-books aren't read yet; save them as PDF or `.docx`/`.pptx` first. HTML is read as one page as served: pages that build their content with JavaScript come out thin.
