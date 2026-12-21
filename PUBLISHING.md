# Publishing checklist

Everything in this folder is ready to push to Apify. Allow about an hour for the steps below.

## 1. Set up (one time)

1. Create a free account at apify.com.
2. Install the Apify CLI and log in:
   ```bash
   npm install -g apify-cli
   apify login
   ```

## 2. Test on your machine (optional but recommended)

You need Python 3.11+ and Tesseract (`brew install tesseract` on a Mac).

```bash
cd PDF2Markdown                    # the folder you cloned this repo into
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt pytest reportlab pypdf
python -m pytest -q tests          # 26 tests, all should pass
```

Try a real run locally, with the pay-per-event charging simulated:

```bash
mkdir -p storage/key_value_stores/default
echo '{"urls": ["https://arxiv.org/pdf/1706.03762"], "outputMode": "pages"}' > storage/key_value_stores/default/INPUT.json
ACTOR_TEST_PAY_PER_EVENT=true apify run
```

Results land in `storage/datasets/default/`, and each simulated charge is logged in `storage/datasets/charging-log/`.

## 3. Deploy

```bash
apify push
```

This uploads the code and builds the Docker image on Apify (a few minutes the first time). Then run it once in Apify Console with the prefilled input to check the output.

## 4. Turn on pay-per-event pricing

In Apify Console, open the Actor's monetization settings, choose **Pay per event**, and set up:

| Event name (must match the code) | Title shown to users | Price |
|---|---|---|
| `page-text` | Page converted from text layer | $0.0008 |
| `page-ocr` | Scanned page converted with OCR | $0.0025 |
| `page-accurate` | Page converted with layout models | $0.006 |

- Keep Apify's built-in `apify-actor-start` event: it covers the first 5 seconds of compute on each run.
- **Remove or zero out `apify-default-dataset-item`**. Otherwise users get billed again for every output row on top of the page events.
- Leave "users absorb platform costs" off. The listing promises no usage fees on top.
- Complete the identity check (KYC) and payout details, or no payouts can be made.

Pricing changes take effect after a notice period, so pick prices you're comfortable keeping for a while.

## 5. Run settings

`.actor/actor.json` already sets the default memory to **2048 MB** and the timeout to **3600 seconds**. Check they came through in the Actor's settings after the first push. Apify gives about one CPU core per 4 GB of memory, so bigger batches run faster with more memory. The Actor uses about one worker per 2 GB. In `accuracy` `auto` or `accurate` it uses one worker per 8 GB, since Docling's models need about 2.5 GB each; runs with less than 4 GB fall back to fast mode with a warning in the log.

## 6. Publish to the Store

- Categories: AI, Developer tools, and MCP servers if offered.
- Use the README as the listing. Add a screenshot of the Output tab showing a table converted to Markdown.
- Check apify.com/ideas for requests like "PDF to Markdown" or "PDF tables to JSON", and claim any your Actor fulfils.

## 7. After launch

- Watch the Issues tab and run failures in Insights for the first few weeks. Fast fixes and replies help ranking.
- Add `ocrLanguages` packs to the Dockerfile if users ask for them.
- Upgrade ideas, roughly by value:
  1. **Niche structured version**: invoices, bank statements or SEC filings turned into fixed JSON fields, priced per document.
  2. **AI layout mode** with Docling (MIT license) for borderless and complex tables, priced as a premium event.
  3. **Word and PowerPoint input**.
