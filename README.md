# PDF to Markdown Pro: Tables, OCR & RAG Chunks

Turn PDF links into clean, structured Markdown that LLMs and RAG pipelines can actually use. **You only pay for pages that convert.** Empty pages, failed downloads and unreadable files are free.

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
- **RAG-ready chunks** that follow sections, carry their heading path and page numbers, and split long tables by row with the header repeated.
- **Spending limits respected**: set a max cost per run and the Actor stops cleanly before going over it.

## Pricing

| Event | Price |
|---|---|
| Page converted from its text layer | $0.80 per 1,000 pages |
| Scanned page converted with OCR | $4.00 per 1,000 pages |
| Empty page, failed or unreadable file | Free |

Examples: a 20-page report costs $0.016. 1,000 ten-page PDFs cost $8. No platform usage charges on top, apart from Apify's standard start fee of $0.00005 per run.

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
| `urls` | Direct PDF links: public URLs, presigned S3/GCS links or Apify key-value store record URLs. |
| `outputMode` | `pages` (one row per page), `document` (one row per PDF) or `chunks` (ready-to-embed RAG chunks). |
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

Files that fail come back as a free row with `errorCode` (`DOWNLOAD_FAILED`, `NOT_A_PDF`, `TOO_LARGE`, `ENCRYPTED`, `CORRUPT_PDF`, `OUT_OF_MEMORY`) and a plain-English `error`. A run summary is saved to the key-value store as `SUMMARY`.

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

- **Complex tables** (merged cells, nested brackets, tables inside figures) can come out with cells shifted or merged.
- **Math formulas** come out as plain text with `^` and `_` marks, not LaTeX.
- **Dot leaders on scans** (a scanned table of contents) can confuse OCR.
- **Password-protected PDFs** are skipped (free).
- Only PDFs: for Word, PowerPoint or web pages use a converter built for those formats.
