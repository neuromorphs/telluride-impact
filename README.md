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

For both impact and acknowledgements crawls, **manual page saving worked better than ScraperAPI** (no automation CAPTCHAs, no pagination gaps). See [ScraperAPI vs manual saving](#scraperapi-vs-manual-page-saving) below.

### 1. Run the search in Chrome

Open [Google Scholar](https://scholar.google.com) and paste one of these queries into the search box, or open the URL directly.

**Impact mode** — exact phrase (~332 hits):

```
"telluride neuromorphic"
```

```
https://scholar.google.com/scholar?q=%22telluride+neuromorphic%22&hl=en&as_sdt=0,5&start=0
```

**Acknowledgements mode** — Telluride, neuromorphic, and workshop within a 20-word window (~862 hits):

```
Telluride AROUND(20) neuromorphic AROUND(20) workshop
```

```
https://scholar.google.com/scholar?q=Telluride+AROUND(20)+neuromorphic+AROUND(20)+workshop&hl=en&as_sdt=0,5&start=0
```

Scholar shows **10 results per page** by default. Paginate by changing `start` in the URL:

| Page | `start` value |
|------|---------------|
| 1 | `0` |
| 2 | `10` |
| 3 | `20` |
| … | add 10 each time |

For acknowledgements (~862 hits), save through `start=860` (87 pages). For impact (~332 hits), save through `start=330` (34 pages at 10/page) or use `&num=20` and step `start` by 20 (17 pages).

Optional: add `&num=20` to get 20 results per page (fewer saves, larger files).

### 2. Save each results page

On each page:

1. Scroll to the bottom and confirm results loaded (complete the “I'm not a robot” check if Scholar asks).
2. **Save as:** `Ctrl+S` (or **File → Save Page As**).
3. Format: **Webpage, HTML only** (not “Complete” — the `_files` asset folder is not needed).
4. Save into a directory such as `web_search_html_pages/`.

**Naming:** any `.html` filename works. Files are imported in order by leading digits (`1.html`, `2.html`, … `85.html`). Chrome’s default name (e.g. `Telluride AROUND(20) neuromorphic AROUND(20) workshop - Google Scholar.html`) also works; rename or prefix with page numbers if you want an explicit sort order.

Ignore companion `*_files/` folders and `:Zone.Identifier` sidecar files.

### 3. Import and generate outputs

**Impact** (default mode):

```bash
uv run telluride-impact --import-scholar-html web_search_html_pages
```

Writes `results.json`, `results.md`, and `results.html`.

**Acknowledgements**:

```bash
uv run telluride-impact --mode acknowledgements --import-scholar-html web_search_html_pages
```

Writes `results-ack.json`, `results-ack.md`, and `results-ack.html`.

By default, papers with **fewer than 2 citations** are dropped (`--min-citations 2`). Use `--min-citations 0` to keep everything.

Papers that acknowledge the workshop but miss Scholar proximity (truncated snippets, incomplete phrases like “Neuromorphic Workshop”) can be listed in `missing-from-search-papers.txt` and are merged into acknowledgements outputs automatically. Use `--no-supplemental` to skip.

Regenerate MD/HTML from JSON without network:

```bash
uv run telluride-impact --export-only
uv run telluride-impact --mode acknowledgements --export-only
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

- **Works for:** complete, reproducible datasets without ongoing API cost (impact or acknowledgements).
- **Advantages:** you see exactly what Scholar shows; no proxy pagination gaps; import runs in a few seconds offline.
- **Limitations:**
  - Journal names in `gs_a` are often truncated with `…` (e.g. “IEEE Journal of Solid” instead of full “IEEE Journal of Solid-State Circuits”).
  - Books and some entries have no journal line (venue left empty).
  - One-time manual effort — ~17 pages for impact (with `num=20`), ~87 pages for acknowledgements at 10/page.

**Bottom line:** use ScraperAPI for exploratory live crawls; use **saved HTML + `--import-scholar-html`** for definitive results (impact or acknowledgements).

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

Manual HTML import (recommended) or live crawl via ScraperAPI:

```bash
uv run telluride-impact --mode acknowledgements --import-scholar-html web_search_html_pages
```

Live crawl (checkpointed; use `--resume` if interrupted):

```bash
uv run telluride-impact --mode acknowledgements --resume --delay 2
```

Quick test while rate-limited:

```bash
uv run telluride-impact --mode acknowledgements --max-scan 30 --delay 3 --use-free-proxy
```

Search query: `Telluride AROUND(20) neuromorphic AROUND(20) workshop` (see [manual search workflow](#recommended-workflow-save-scholar-html-in-the-browser) for the full URL and save instructions).

## Options

- `--mode impact|acknowledgements` — citation metrics or workshop acknowledgement search
- `--import-scholar-html DIR` — build results from saved Scholar HTML (no network; skips `[CITATION]` rows)
- `--supplemental PATH` / `--no-supplemental` — acknowledgements: merge or skip `missing-from-search-papers.txt`
- `--export-only` — rewrite `results.md` / `results.html` from `results.json` (no web lookups)
- `--resume` — continue from `checkpoint.json` after an interrupt
- `--delay 2.0` — pause between live-crawl page fetches
- `--max-papers N` — stop after N papers (impact) or N matches (acknowledgements)
- `--max-scan N` — acknowledgements only: stop after scanning N Scholar hits
- `--min-citations N` — drop papers with fewer than N citations (default: 2; use 0 to disable)
- `--checkpoint checkpoint.json` — save progress every 10 Scholar hits
- `--scraperapi-key KEY` — route Scholar requests through ScraperAPI (or `SCRAPERAPI_API_KEY` in `.env`)
- `--scraperapi-country ch` — optional ScraperAPI egress country
- `--use-free-proxy` — rotating free proxies if Scholar blocks your IP
- `--retries 5 --retry-wait 60` — retry blocked startup requests with backoff
- `--json-out` / `--md-out` / `--html-out` — output paths

Acknowledgement mode uses separate defaults: `results-ack.json`, `checkpoint-ack.json`, etc.

Acknowledgement matches require case-sensitive `Telluride` plus `neuromorphic` and `workshop` within 20 words in Scholar title or abstract snippets. Acknowledgement-only mentions in full papers are not indexed by Scholar.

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
