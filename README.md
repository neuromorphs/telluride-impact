# Telluride Neuromorphic Impact

Compute citation impact metrics for Google Scholar papers matching `"telluride neuromorphic"`.

## Setup

```bash
uv sync
```

## Run

```bash
uv run telluride-impact
```

Options:

- `--delay 2.0` — pause between page fetches (helps avoid Scholar rate limits)
- `--max-papers 10` — stop after N papers (quick test run)
- `--checkpoint checkpoint.json` — save progress every 10 papers
- `--resume` — continue from an existing checkpoint after an interrupt
- `--use-free-proxy` — use rotating free proxies if Scholar blocks your IP
- `--retries 5 --retry-wait 60` — retry blocked startup requests with backoff
- `--json-out results.json` — write full paper list and metrics to JSON
- `--md-out results.md` — write formatted summary for pasting into Google Sites

## Output

After a run, open [results.md](results.md) for a formatted summary ready to paste into Google Sites.

## Metrics

- **Total citations** — sum of citation counts across all matching papers
- **h-index** — largest *h* where *h* papers each have at least *h* citations
- **i10-index** — number of papers with at least 10 citations
