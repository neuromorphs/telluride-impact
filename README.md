# Telluride Neuromorphic Impact

Compute citation impact metrics for Google Scholar papers matching `"telluride neuromorphic"`, or find papers acknowledging the Telluride workshop.

## Final results (July 2026)

Data source: 16 browser-saved Scholar HTML pages imported with `--import-scholar-html`.

| Metric | Value |
|--------|------:|
| Scholar estimate | ~332 hits |
| Scholar rows scanned | 320 |
| Papers matched | **299** |
| `[CITATION]` rows skipped | 21 |
| Total citations | **23,185** |
| h-index | **65** |
| i10-index | **166** |
| Papers with venue populated | 236 |

Top cited papers include *The spinnaker project* (1,981), the 240×180 DVS sensor paper (1,578), and *Memory and information processing in neuromorphic systems* (1,409).

Outputs: `results.json` (full paper list), `results.md`, `results.html` (top 30 by citations; titles, venues, and links — no author lines).

Regenerate MD/HTML from JSON without any network calls:

```bash
uv run telluride-impact --export-only
```

## Recommended workflow: save Scholar HTML in the browser

For the impact crawl, **manual page saving worked better than ScraperAPI**. See [ScraperAPI vs manual saving](#scraperapi-vs-manual-page-saving) below.

1. In a browser, open Scholar with 20 results per page (`num=20`):

   ```
   https://scholar.google.ch/scholar?q=%22telluride+neuromorphic%22&hl=en&as_sdt=0,5&num=20&start=0
   ```

   Then `start=20`, `start=40`, … through `start=300` (16 pages for ~320 rows).

2. Save each page as **Webpage, HTML only** into `web_search_html_pages/` (only the `.html` file is needed; `_files` asset folders can be ignored).

3. Import and generate all outputs:

   ```bash
   uv run telluride-impact --import-scholar-html web_search_html_pages
   ```

The importer skips `[CITATION]` entries (Scholar bibliography stubs, not real papers), deduplicates by URL, and parses titles, years, citations, authors, and venues from the saved HTML.

## ScraperAPI vs manual page saving

### ScraperAPI (`SCRAPERAPI_API_KEY`)

- **Works for:** initial connectivity when Scholar blocks your IP; small test crawls; acknowledgements mode paging (with patience).
- **Cost:** about 25 credits per Scholar page request.
- **Problems we hit on the full impact crawl:**
  - **Unreliable pagination** — the iterator often stopped after ~50–110 hits even when Scholar reported ~332 total. Empty pages appeared mid-crawl; `--resume` helped only partially.
  - **Unstable total count** — the same query reported ~99, ~332, or ~88 on different requests.
  - **False “complete” checkpoints** — early versions marked crawls complete when pagination died early (now fixed: incomplete crawls stay resumable).
  - **Author-fill mode** — `--fill-authors-only` needed ~2 requests per paper (~50 credits each), was slow, and sometimes matched the wrong paper; we dropped authors from MD/HTML output instead.

### Manual HTML saving

- **Works for:** complete, reproducible impact dataset without ongoing API cost.
- **Advantages:** you see exactly what Scholar shows; no proxy pagination gaps; import runs in a few seconds offline.
- **Limitations:**
  - Journal names in `gs_a` are often truncated with `…` (e.g. “IEEE Journal of Solid” instead of full “IEEE Journal of Solid-State Circuits”).
  - Books and some entries have no journal line (venue left empty).
  - One-time manual effort to save 16 pages.

**Bottom line:** use ScraperAPI for exploratory or acknowledgement crawls; use **saved HTML + `--import-scholar-html`** for the definitive impact results.

## Setup

```bash
uv sync
```

Optional ScraperAPI key in `.env`:

```bash
SCRAPERAPI_API_KEY=your_key_here
```

## Run

### Impact mode (default)

Live crawl via ScraperAPI or direct network (checkpointed; use `--resume` if interrupted):

```bash
uv run telluride-impact --delay 2
uv run telluride-impact --resume --delay 2
```

Import from saved HTML (recommended for final results):

```bash
uv run telluride-impact --import-scholar-html web_search_html_pages
```

### Acknowledgements mode

Scans Scholar for `Telluride AROUND(20) workshop` and keeps proximity matches in title/abstract snippets:

```bash
uv run telluride-impact --mode acknowledgements --resume --delay 2
```

Quick test while rate-limited:

```bash
uv run telluride-impact --mode acknowledgements --max-scan 30 --delay 3 --use-free-proxy
```

## Options

- `--mode impact|acknowledgements` — citation metrics or workshop acknowledgement search
- `--import-scholar-html DIR` — build results from saved Scholar HTML (no network; skips `[CITATION]` rows)
- `--export-only` — rewrite `results.md` / `results.html` from `results.json` (no web lookups)
- `--resume` — continue from `checkpoint.json` after an interrupt
- `--delay 2.0` — pause between live-crawl page fetches
- `--max-papers N` — stop after N papers (impact) or N matches (acknowledgements)
- `--max-scan N` — acknowledgements only: stop after scanning N Scholar hits
- `--checkpoint checkpoint.json` — save progress every 10 Scholar hits
- `--scraperapi-key KEY` — route Scholar requests through ScraperAPI (or `SCRAPERAPI_API_KEY` in `.env`)
- `--scraperapi-country ch` — optional ScraperAPI egress country
- `--use-free-proxy` — rotating free proxies if Scholar blocks your IP
- `--retries 5 --retry-wait 60` — retry blocked startup requests with backoff
- `--json-out` / `--md-out` / `--html-out` — output paths

Acknowledgement mode uses separate defaults: `results-ack.json`, `checkpoint-ack.json`, etc.

Acknowledgement matches require case-sensitive `Telluride` plus `workshop` and `engineering` within 20 words in Scholar title or abstract snippets. Acknowledgement-only mentions in full papers are not indexed by Scholar.

## Output

- `results.json` — full paper list and metrics
- `results.md` — Markdown summary (top 30 papers)
- `results.html` — HTML for Google Sites embed (**Insert → Embed → Embed code**)

To re-crawl live from scratch (destructive — back up first):

```bash
mv checkpoint.json checkpoint.json.bak
uv run telluride-impact --delay 2
```

## Metrics

- **Total citations** — sum of citation counts across all matching papers
- **h-index** — largest *h* where *h* papers each have at least *h* citations
- **i10-index** — number of papers with at least 10 citations
