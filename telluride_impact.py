#!/usr/bin/env python3
"""Fetch Google Scholar results for Telluride Neuromorphic and compute impact metrics."""

from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

from scholarly import ProxyGenerator, scholarly
from scholarly._proxy_generator import MaxTriesExceededException


QUERY = '"telluride neuromorphic"'
TOP_PAPERS = 30 
CUSTOM_URL = (
    "/scholar?q=%22telluride+neuromorphic%22&hl=en&as_sdt=0,5"
)
CHECKPOINT_INTERVAL = 10


@dataclass
class Paper:
    rank: int
    title: str
    year: str | None
    citations: int
    authors: str
    venue: str
    scholar_id: str | None


@dataclass
class ImpactStats:
    query: str
    total_results: int
    total_citations: int
    h_index: int
    i10_index: int
    papers: list[Paper]


def parse_citations(pub: dict) -> int:
    cites = pub.get("num_citations")
    if cites is None:
        return 0
    try:
        return int(cites)
    except (TypeError, ValueError):
        return 0


def parse_year(pub: dict) -> str | None:
    bib = pub.get("bib", {})
    year = bib.get("pub_year")
    return str(year) if year is not None else None


def parse_authors(pub: dict) -> str:
    authors = pub.get("bib", {}).get("author", [])
    if isinstance(authors, list):
        return ", ".join(authors)
    return str(authors) if authors else ""


def parse_venue(pub: dict) -> str:
    bib = pub.get("bib", {})
    parts = [bib.get("journal"), bib.get("publisher"), bib.get("venue")]
    for part in parts:
        if part:
            return str(part)
    return ""


def compute_h_index(citation_counts: list[int]) -> int:
    counts = sorted(citation_counts, reverse=True)
    h = 0
    for i, c in enumerate(counts, start=1):
        if c >= i:
            h = i
        else:
            break
    return h


def compute_i10_index(citation_counts: list[int]) -> int:
    return sum(1 for c in citation_counts if c >= 10)


def timestamp() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def log_progress(message: str) -> None:
    print(f"[{timestamp()}] {message}", file=sys.stderr)


def format_duration(seconds: float) -> str:
    if seconds < 0:
        return "?"
    total = int(seconds)
    if total < 60:
        return f"{total}s"
    minutes, secs = divmod(total, 60)
    if minutes < 60:
        return f"{minutes}m {secs}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes}m"


def estimate_completion(
    fetched: int,
    target: int,
    elapsed: float,
    delay: float,
) -> str:
    if target <= fetched:
        return "done"
    remaining = target - fetched
    if fetched > 0 and elapsed > 0:
        seconds_left = remaining * (elapsed / fetched)
    else:
        seconds_left = remaining * max(delay + 2.0, 1.0)
    finish_at = datetime.now().timestamp() + seconds_left
    return f"{format_duration(seconds_left)} (around {datetime.fromtimestamp(finish_at).strftime('%H:%M:%S')})"


def build_search_url(start: int = 0) -> str:
    if start <= 0:
        return CUSTOM_URL
    separator = "&" if "?" in CUSTOM_URL else "?"
    return f"{CUSTOM_URL}{separator}start={start}"


def write_checkpoint(
    path: Path,
    raw_papers: list[dict],
    complete: bool = False,
    scholar_total: int | None = None,
) -> None:
    payload = {
        "query": QUERY,
        "search_url": "https://scholar.google.ch/scholar?q=%22telluride+neuromorphic%22&hl=en&as_sdt=0,5",
        "complete": complete,
        "scholar_total_estimate": scholar_total,
        "total_results": len(raw_papers),
        "papers": [asdict(p) for p in build_stats(raw_papers).papers],
    }
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def load_checkpoint(path: Path) -> tuple[list[dict], int | None, bool]:
    data = json.loads(path.read_text(encoding="utf-8"))
    papers = data.get("papers", [])
    scholar_total = data.get("scholar_total_estimate")
    complete = bool(data.get("complete"))
    if not papers:
        return [], scholar_total, complete
    if complete:
        log_progress(f"Checkpoint {path} is already complete ({len(papers)} papers).")
    else:
        log_progress(f"Resuming from checkpoint with {len(papers)} papers.")
    return [
        {
            "gsrank": paper.get("rank"),
            "num_citations": paper.get("citations", 0),
            "author_pub_id": paper.get("scholar_id"),
            "pub_url": paper.get("scholar_id"),
            "bib": {
                "title": paper.get("title", "(untitled)"),
                "pub_year": paper.get("year"),
                "author": [a.strip() for a in paper.get("authors", "").split(",") if a.strip()],
                "journal": paper.get("venue"),
            },
        }
        for paper in papers
    ], scholar_total, complete


def setup_scholarly(timeout: int, use_free_proxy: bool) -> None:
    scholarly.set_timeout(timeout)
    if use_free_proxy:
        print("Configuring free-proxy rotation for Scholar requests...", file=sys.stderr)
        # scholarly 1.7.11 calls FreeProxy.get_proxy_list() without the
        # required `repeat` arg that free-proxy >= 1.1.0 expects.
        from fp.fp import FreeProxy

        _original_get_proxy_list = FreeProxy.get_proxy_list

        def _patched_get_proxy_list(self, repeat=False):
            return _original_get_proxy_list(self, repeat)

        FreeProxy.get_proxy_list = _patched_get_proxy_list

        pg = ProxyGenerator()
        try:
            pg.FreeProxies(timeout=5, wait_time=300)
        except StopIteration as exc:
            raise MaxTriesExceededException(
                "No working free proxies found right now. "
                "Retry in a few minutes, or run without --use-free-proxy."
            ) from exc
        except MaxTriesExceededException as exc:
            raise MaxTriesExceededException(
                f"{exc} Try again later or use a different network."
            ) from exc
        except TypeError as exc:
            raise MaxTriesExceededException(
                "Free-proxy setup failed (library compatibility issue). "
                "Run `uv sync` and retry, or wait and use your normal network."
            ) from exc
        scholarly.use_proxy(pg, pg)


def open_search(start_at: int, retries: int, retry_wait: float):
    last_error: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            return scholarly.search_pubs_custom_url(build_search_url(start_at))
        except MaxTriesExceededException as exc:
            last_error = exc
            if attempt == retries:
                break
            wait = retry_wait * attempt
            print(
                f"Scholar blocked request (attempt {attempt}/{retries}). "
                f"Retrying in {wait:.0f}s...",
                file=sys.stderr,
            )
            time.sleep(wait)
    raise last_error or MaxTriesExceededException("Cannot Fetch from Google Scholar.")


def fetch_all_papers(
    delay: float,
    max_papers: int | None = None,
    start_at: int = 0,
    existing_papers: list[dict] | None = None,
    checkpoint_path: Path | None = None,
    timeout: int = 30,
    use_free_proxy: bool = False,
    retries: int = 5,
    retry_wait: float = 60.0,
    scholar_total_hint: int | None = None,
) -> tuple[list[dict], bool, int | None]:
    setup_scholarly(timeout=timeout, use_free_proxy=use_free_proxy)
    search = open_search(start_at=start_at, retries=retries, retry_wait=retry_wait)
    scholar_total = search.total_results or scholar_total_hint
    papers: list[dict] = []
    base_count = len(existing_papers or [])
    fetch_target = max_papers if max_papers is not None else None
    if scholar_total is not None:
        remaining = max(scholar_total - base_count, 0)
        if fetch_target is None:
            fetch_target = remaining
        else:
            fetch_target = min(fetch_target, remaining)
        log_progress(
            f"Scholar reports ~{scholar_total} results; "
            f"fetching {base_count + (fetch_target or 0)} total "
            f"({fetch_target or remaining} remaining this run). "
            f"Estimated completion: "
            f"{estimate_completion(base_count, base_count + (fetch_target or remaining), 0, delay)}"
        )
    else:
        log_progress("Scholar total result count unavailable; ETA will appear after first batch.")

    fetch_started = time.monotonic()
    interrupted = False
    while True:
        if fetch_target is not None and len(papers) >= fetch_target:
            break
        try:
            pub = next(search)
        except StopIteration:
            break
        except KeyboardInterrupt:
            interrupted = True
            combined = (existing_papers or []) + papers
            if checkpoint_path is not None and combined:
                write_checkpoint(
                    checkpoint_path,
                    combined,
                    complete=False,
                    scholar_total=scholar_total,
                )
                log_progress(
                    f"Interrupted after {base_count + len(papers)} papers. "
                    f"Saved checkpoint to {checkpoint_path}."
                )
            else:
                log_progress(f"Interrupted after {base_count + len(papers)} papers.")
            break
        except MaxTriesExceededException as exc:
            combined = (existing_papers or []) + papers
            if checkpoint_path is not None and combined:
                write_checkpoint(
                    checkpoint_path,
                    combined,
                    complete=False,
                    scholar_total=scholar_total,
                )
                log_progress(
                    f"Scholar blocked further requests after {base_count + len(papers)} papers. "
                    f"Saved checkpoint to {checkpoint_path}."
                )
            log_progress(f"Warning: stopped early after {base_count + len(papers)} papers: {exc}")
            break
        except Exception as exc:
            log_progress(f"Warning: stopped early after {base_count + len(papers)} papers: {exc}")
            break
        papers.append(pub)
        try:
            if delay > 0:
                time.sleep(delay)
        except KeyboardInterrupt:
            interrupted = True
            combined = (existing_papers or []) + papers
            if checkpoint_path is not None and combined:
                write_checkpoint(
                    checkpoint_path,
                    combined,
                    complete=False,
                    scholar_total=scholar_total,
                )
                log_progress(
                    f"Interrupted after {base_count + len(papers)} papers. "
                    f"Saved checkpoint to {checkpoint_path}."
                )
            else:
                log_progress(f"Interrupted after {base_count + len(papers)} papers.")
            break
        total = base_count + len(papers)
        elapsed = time.monotonic() - fetch_started
        if checkpoint_path is not None and total % CHECKPOINT_INTERVAL == 0:
            write_checkpoint(
                checkpoint_path,
                (existing_papers or []) + papers,
                complete=False,
                scholar_total=scholar_total,
            )
            log_progress(f"Checkpoint saved ({total} papers total).")
        if total % CHECKPOINT_INTERVAL == 0:
            progress = f"Fetched {total} papers"
            if scholar_total is not None:
                pct = min(100, int(100 * total / scholar_total))
                progress += f" / ~{scholar_total} ({pct}%)"
                progress += f" — ETA {estimate_completion(total, scholar_total, elapsed, delay)}"
            log_progress(progress)
    return papers, interrupted, scholar_total


def build_stats(raw_papers: list[dict]) -> ImpactStats:
    papers: list[Paper] = []
    citation_counts: list[int] = []

    for idx, pub in enumerate(raw_papers, start=1):
        cites = parse_citations(pub)
        citation_counts.append(cites)
        bib = pub.get("bib", {})
        papers.append(
            Paper(
                rank=pub.get("gsrank", idx),
                title=bib.get("title", "(untitled)"),
                year=parse_year(pub),
                citations=cites,
                authors=parse_authors(pub),
                venue=parse_venue(pub),
                scholar_id=pub.get("author_pub_id") or pub.get("pub_url"),
            )
        )

    return ImpactStats(
        query=QUERY,
        total_results=len(papers),
        total_citations=sum(citation_counts),
        h_index=compute_h_index(citation_counts),
        i10_index=compute_i10_index(citation_counts),
        papers=papers,
    )


def format_count(value: int) -> str:
    return f"{value:,}"


def format_results_md(
    stats: ImpactStats,
    scholar_total: int | None,
    *,
    partial: bool = False,
    note: str = "",
) -> str:
    now = datetime.now()
    generated = f"{now.strftime('%B')} {now.day}, {now.year}"
    lines = [
        "# Telluride Neuromorphic — Google Scholar Impact",
        "",
        f"*Updated: {generated}*",
        "",
        f'**Search query:** {stats.query}',
    ]
    if scholar_total is not None:
        lines.append(f"**Scholar results (approx.):** {format_count(scholar_total)}")
    if partial:
        status = note or "partial results"
        lines.extend(["", f"*Note: {status}.*"])
    lines.extend([
        "",
        "## Summary",
        "",
        f"- **Papers found:** {format_count(stats.total_results)}",
        f"- **Total citations:** {format_count(stats.total_citations)}",
        f"- **h-index:** {stats.h_index}",
        f"- **i10-index:** {stats.i10_index}",
        "",
        f"## Top {TOP_PAPERS} papers by citations",
        "",
    ])

    top = sorted(stats.papers, key=lambda p: p.citations, reverse=True)[:TOP_PAPERS]
    for i, paper in enumerate(top, start=1):
        year = paper.year or "n.d."
        lines.append(
            f"**{i}. {paper.title}** ({year}) — "
            f"{format_count(paper.citations)} citations"
        )
        details: list[str] = []
        if paper.authors:
            details.append(f"*{paper.authors}*")
        if paper.venue:
            details.append(paper.venue)
        if details:
            lines.append(" · ".join(details))
        if paper.scholar_id and paper.scholar_id.startswith(("http://", "https://")):
            lines.append(f"[View paper]({paper.scholar_id})")
        lines.append("")

    lines.extend([
        "---",
        "",
        "*Metrics computed from Google Scholar search results matching "
        '"telluride neuromorphic". h-index: largest h where h papers each have '
        "at least h citations. i10-index: papers with at least 10 citations.*",
    ])
    return "\n".join(lines)


def write_results_md(
    md_out: Path,
    stats: ImpactStats,
    scholar_total: int | None,
    *,
    partial: bool = False,
    note: str = "",
) -> None:
    md_out.write_text(
        format_results_md(stats, scholar_total, partial=partial, note=note),
        encoding="utf-8",
    )
    log_progress(f"Wrote {md_out}")


def write_results(
    json_out: Path,
    md_out: Path,
    stats: ImpactStats,
    scholar_total: int | None,
    *,
    partial: bool = False,
    note: str = "",
) -> None:
    payload = {
        "query": stats.query,
        "search_url": "https://scholar.google.ch/scholar?q=%22telluride+neuromorphic%22&hl=en&as_sdt=0,5",
        "scholar_total_estimate": scholar_total,
        "total_results": stats.total_results,
        "total_citations": stats.total_citations,
        "h_index": stats.h_index,
        "i10_index": stats.i10_index,
        "papers": [asdict(p) for p in stats.papers],
    }
    json_out.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    log_progress(f"Wrote {json_out}")
    write_results_md(md_out, stats, scholar_total, partial=partial, note=note)


def print_summary(stats: ImpactStats, *, partial: bool = False, note: str = "interrupted") -> None:
    print()
    title = "Telluride Neuromorphic — Google Scholar Impact"
    if partial:
        title += f" (partial — {note})"
    print(title)
    print("=" * 48)
    print(f"Query:             {stats.query}")
    print(f"Papers found:      {stats.total_results}")
    print(f"Total citations:   {stats.total_citations}")
    print(f"h-index:           {stats.h_index}")
    print(f"i10-index:         {stats.i10_index}")
    print()
    print(f"Top {TOP_PAPERS} papers by citations:")
    top = sorted(stats.papers, key=lambda p: p.citations, reverse=True)[:TOP_PAPERS]
    for i, paper in enumerate(top, start=1):
        year = paper.year or "?"
        print(f"  {i:2d}. [{paper.citations:4d} cites, {year}] {paper.title}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--delay",
        type=float,
        default=2.0,
        help="Seconds to wait between page fetches (default: 2.0)",
    )
    parser.add_argument(
        "--json-out",
        type=Path,
        default=Path("results.json"),
        help="Path to write full JSON results",
    )
    parser.add_argument(
        "--md-out",
        type=Path,
        default=Path("results.md"),
        help="Path to write formatted Markdown for Google Sites (default: results.md)",
    )
    parser.add_argument(
        "--max-papers",
        type=int,
        default=None,
        metavar="N",
        help="Stop after fetching N papers (useful for quick tests)",
    )
    parser.add_argument(
        "--checkpoint",
        type=Path,
        default=Path("checkpoint.json"),
        help="Path for periodic progress saves (default: checkpoint.json)",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="Continue from --checkpoint instead of starting over",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=30,
        metavar="SEC",
        help="HTTP timeout per Scholar request (default: 30)",
    )
    parser.add_argument(
        "--retries",
        type=int,
        default=5,
        metavar="N",
        help="Retry count when Scholar blocks the initial request (default: 5)",
    )
    parser.add_argument(
        "--retry-wait",
        type=float,
        default=60.0,
        metavar="SEC",
        help="Base wait between startup retries; multiplied by attempt number (default: 60)",
    )
    parser.add_argument(
        "--use-free-proxy",
        action="store_true",
        help="Route Scholar requests through rotating free proxies",
    )
    args = parser.parse_args(argv)

    raw_papers: list[dict] = []
    start_at = 0
    scholar_total_hint: int | None = None
    checkpoint_complete = False
    if args.resume and args.checkpoint.exists():
        raw_papers, scholar_total_hint, checkpoint_complete = load_checkpoint(args.checkpoint)
        start_at = len(raw_papers)
        if args.max_papers is not None:
            args.max_papers = max(0, args.max_papers - start_at)
            if args.max_papers == 0:
                log_progress("Checkpoint already satisfies --max-papers.")
                stats = build_stats(raw_papers)
                write_results(args.json_out, args.md_out, stats, scholar_total_hint)
                print_summary(stats)
                return 0
        if checkpoint_complete and raw_papers:
            log_progress("Checkpoint is complete; skipping fetch.")
            stats = build_stats(raw_papers)
            write_results(args.json_out, args.md_out, stats, scholar_total_hint)
            print_summary(stats)
            return 0

    log_progress(f"Searching Google Scholar for {QUERY} ...")
    if start_at:
        log_progress(f"Skipping first {start_at} results.")
    try:
        fetched, interrupted, scholar_total = fetch_all_papers(
            delay=args.delay,
            max_papers=args.max_papers,
            start_at=start_at,
            existing_papers=raw_papers,
            checkpoint_path=args.checkpoint,
            timeout=args.timeout,
            use_free_proxy=args.use_free_proxy,
            retries=args.retries,
            retry_wait=args.retry_wait,
            scholar_total_hint=scholar_total_hint,
        )
    except MaxTriesExceededException as exc:
        log_progress(f"Error: {exc}")
        print(
            "Google Scholar is blocking requests from this network. "
            "Wait 30-60 minutes, try a different network/VPN, or retry with "
            "--use-free-proxy after uv sync.",
            file=sys.stderr,
        )
        if raw_papers:
            stats = build_stats(raw_papers)
            write_results(
                args.json_out,
                args.md_out,
                stats,
                scholar_total_hint,
                partial=True,
                note="fetch failed; showing checkpoint",
            )
            print_summary(stats, partial=True, note="fetch failed; showing checkpoint")
            return 1
        return 1
    raw_papers.extend(fetched)
    if not raw_papers:
        print(
            "No papers fetched. Scholar may be rate-limiting this IP. "
            "Wait 30-60 minutes, increase --delay, or retry with --use-free-proxy.",
            file=sys.stderr,
        )
        return 1
    stats = build_stats(raw_papers)
    scholar_total = scholar_total or scholar_total_hint

    if interrupted:
        write_results(
            args.json_out,
            args.md_out,
            stats,
            scholar_total,
            partial=True,
            note="interrupted before fetch completed",
        )
    else:
        write_results(args.json_out, args.md_out, stats, scholar_total)
    if interrupted:
        write_checkpoint(
            args.checkpoint,
            raw_papers,
            complete=False,
            scholar_total=scholar_total,
        )
        log_progress(f"Wrote partial checkpoint {args.checkpoint}")
        print_summary(stats, partial=True)
        return 130

    write_checkpoint(
        args.checkpoint,
        raw_papers,
        complete=True,
        scholar_total=scholar_total,
    )
    log_progress(f"Wrote final checkpoint {args.checkpoint}")

    print_summary(stats)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
