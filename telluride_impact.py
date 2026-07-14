#!/usr/bin/env python3
"""Fetch Google Scholar results for Telluride Neuromorphic and compute impact metrics."""

from __future__ import annotations

import argparse
import base64
import copy
import html
import json
import os
import re
import sys
import time
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from scholarly import ProxyGenerator, scholarly
from scholarly._proxy_generator import MaxTriesExceededException


QUERY = '"telluride neuromorphic"'
TOP_PAPERS = 100
SCHOLAR_PROFILE_NAME = "Telluride Neuromorphic Workshop"
SCHOLAR_PROFILE_AFFILIATION = (
    "Telluride Neuromorphic Cognition Engineering Workshop"
)
SCHOLAR_PROFILE_INTERESTS = (
    "Neuromorphic engineering, workshop impact, Telluride, Google Scholar"
)
SCHOLAR_PROFILE_LOGO = Path("telluride logo background.png")
IMPACT_CUSTOM_URL = (
    "/scholar?q=%22telluride+neuromorphic%22&hl=en&as_sdt=0,5"
)
ACK_QUERY = "Telluride AROUND(20) neuromorphic AROUND(20) workshop"
ACK_CUSTOM_URL = (
    "/scholar?q=Telluride+AROUND(20)+neuromorphic+AROUND(20)+workshop&hl=en&as_sdt=0,5"
)
ACK_PROXIMITY_WINDOW = 20
DEFAULT_MIN_CITATIONS = 2
DEFAULT_SUPPLEMENTAL_PAPERS = Path("missing-from-search-papers.txt")
SUPPLEMENTAL_MATCH_SOURCE = "manual_supplement"
SUPPLEMENTAL_MATCH_FIELD = "supplemental"
CHECKPOINT_INTERVAL = 10
SCHOLAR_HOST_DEFAULT = "https://scholar.google.ch"
SCRAPERAPI_ENV_VAR = "SCRAPERAPI_API_KEY"
SCRAPERAPI_TIMEOUT = 60


@dataclass(frozen=True)
class RunConfig:
    mode: str
    query: str
    custom_url: str
    search_url: str
    default_checkpoint: Path
    default_json_out: Path
    default_md_out: Path
    default_html_out: Path
    proximity_window: int = ACK_PROXIMITY_WINDOW
    min_citations: int = DEFAULT_MIN_CITATIONS

    @classmethod
    def impact(cls) -> RunConfig:
        return cls(
            mode="impact",
            query=QUERY,
            custom_url=IMPACT_CUSTOM_URL,
            search_url="https://scholar.google.ch/scholar?q=%22telluride+neuromorphic%22&hl=en&as_sdt=0,5",
            default_checkpoint=Path("checkpoint.json"),
            default_json_out=Path("results.json"),
            default_md_out=Path("results.md"),
            default_html_out=Path("results.html"),
        )

    @classmethod
    def acknowledgements(cls) -> RunConfig:
        return cls(
            mode="acknowledgements",
            query=ACK_QUERY,
            custom_url=ACK_CUSTOM_URL,
            search_url="https://scholar.google.com/scholar?q=Telluride+AROUND(20)+neuromorphic+AROUND(20)+workshop&hl=en&as_sdt=0,5",
            default_checkpoint=Path("checkpoint-ack.json"),
            default_json_out=Path("results-ack.json"),
            default_md_out=Path("results-ack.md"),
            default_html_out=Path("results-ack.html"),
        )


@dataclass
class Paper:
    rank: int
    title: str
    year: str | None
    citations: int
    authors: str
    venue: str
    scholar_id: str | None
    acknowledgement_match: str | None = None
    match_source: str | None = None
    match_field: str | None = None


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
        cites = pub.get("citations")
    if cites is None:
        return 0
    try:
        return int(cites)
    except (TypeError, ValueError):
        return 0


def filter_raw_papers_by_min_citations(
    raw_papers: list[dict],
    min_citations: int,
) -> tuple[list[dict], int]:
    if min_citations <= 0:
        return raw_papers, 0
    kept: list[dict] = []
    skipped = 0
    for pub in raw_papers:
        if parse_citations(pub) >= min_citations:
            kept.append(pub)
        else:
            skipped += 1
    if skipped:
        log_progress(
            f"Skipped {skipped} papers with fewer than {min_citations} citations."
        )
    return kept, skipped


def parse_year(pub: dict) -> str | None:
    bib = pub.get("bib", {})
    year = bib.get("pub_year")
    if year is None:
        return None
    year_str = str(year).strip()
    if not year_str or year_str.upper() == "NA":
        return None
    return year_str


VENUE_HINTS = (
    "proceedings",
    "conference",
    "journal",
    "transactions",
    "symposium",
    "workshop",
    "arxiv",
    "ieee",
    "acm",
    "springer",
    "elsevier",
    "nature",
    "science",
    "vol.",
    "pp.",
    "pages",
    "press",
    "publisher",
    "books.google",
    "frontiersin.org",
)


def looks_like_venue(segment: str) -> bool:
    s = segment.strip().lower()
    if not s:
        return True
    if re.fullmatch(r"(19|20)\d{2}", s):
        return True
    if re.search(r"\d+\s*\(\d+\)", s):
        return True
    if re.search(r"\d+,\s*\d+-\d+", s):
        return True
    if any(hint in s for hint in VENUE_HINTS):
        return True
    if re.search(r",\s*(19|20)\d{2}\b", s):
        return True
    return False


def clean_author_name(name: str) -> str:
    name = name.strip().replace("…", "").strip()
    if not name or re.fullmatch(r"\d+", name):
        return ""
    if looks_like_venue(name):
        return ""
    return name


def parse_authors_from_authorinfo(authorinfo: str) -> list[str]:
    """Parse authors from Scholar gs_a plain text.

    scholarly's parser only uses the substring before the first ' - ', which
    drops authors when Scholar places later coauthors after an extra dash, e.g.
    'A, B, C, D - E Lastauthor - Journal ...'.
    """
    authorinfo = authorinfo.replace("\xa0", " ").replace("&amp;", "&")
    authors: list[str] = []
    for part in authorinfo.split(" - "):
        part = part.strip()
        if looks_like_venue(part):
            break
        for chunk in part.split(","):
            name = clean_author_name(chunk)
            if name:
                authors.append(name)
    return authors


def parse_authors_from_gs_a_html(authorinfo_html: str) -> list[str]:
    from bs4 import BeautifulSoup

    authors: list[str] = []
    for part in authorinfo_html.split(" - "):
        plain = BeautifulSoup(part, "html.parser").get_text(" ", strip=True)
        if looks_like_venue(plain):
            break
        for chunk in part.split(","):
            name = clean_author_name(BeautifulSoup(chunk, "html.parser").get_text(strip=True))
            if name:
                authors.append(name)
    return authors


def patch_scholarly_author_parser() -> None:
    if getattr(patch_scholarly_author_parser, "_patched", False):
        return

    from scholarly.publication_parser import PublicationParser

    original_scholar_pub = PublicationParser._scholar_pub

    def _scholar_pub_patched(parser_self, __data, publication):
        result = original_scholar_pub(parser_self, __data, publication)
        databox = __data.find("div", class_="gs_ri")
        if databox is None:
            return result
        title = databox.find("h3", class_="gs_rt")
        author_div = databox.find("div", class_="gs_a")
        if author_div is None:
            return result
        authorinfo = author_div.text.replace("\xa0", " ").replace("&amp;", "&")
        authorinfo = normalize_authorinfo_separators(authorinfo)
        authors = parse_authors_from_gs_a_html(author_div.decode_contents())
        if not authors:
            authors = parse_authors_from_authorinfo(authorinfo)
        if authors:
            publication["bib"]["author"] = authors
        if title is not None:
            publication["bib"]["title"] = parse_scholar_title_from_gs_rt(title)
        venue, year = parse_venue_year_from_authorinfo(authorinfo)
        cleaned_venue = clean_venue_text(venue)
        if cleaned_venue:
            publication["bib"]["venue"] = cleaned_venue
        elif venue_is_abbreviated(publication["bib"].get("venue", "")):
            publication["bib"]["venue"] = ""
        if year:
            publication["bib"]["pub_year"] = year
        return result

    PublicationParser._scholar_pub = _scholar_pub_patched
    patch_scholarly_author_parser._patched = True
    patch_scholarly_result_parser()


def patch_scholarly_result_parser() -> None:
    if getattr(patch_scholarly_result_parser, "_patched", False):
        return

    from scholarly.publication_parser import _SearchScholarIterator

    original_load_url = _SearchScholarIterator._load_url

    def _load_url_patched(self, url: str) -> None:
        original_load_url(self, url)
        if self._rows:
            return
        fallback_rows = [
            row
            for row in self._soup.select("div.gs_r")
            if row.select_one("div.gs_ri") is not None
        ]
        if fallback_rows:
            self._rows = fallback_rows
            self._pos = 0

    _SearchScholarIterator._load_url = _load_url_patched
    patch_scholarly_result_parser._patched = True


def normalize_scholar_host(host: str) -> str:
    host = host.strip().rstrip("/")
    if not host:
        return SCHOLAR_HOST_DEFAULT
    if host.startswith("http://") or host.startswith("https://"):
        return host
    return f"https://{host}"


def patch_scholarly_host(host: str = SCHOLAR_HOST_DEFAULT) -> None:
    host = normalize_scholar_host(host)
    if getattr(patch_scholarly_host, "_host", None) == host:
        return

    from scholarly._navigator import Navigator

    _original_get_page = Navigator._get_page

    def _get_page_patched(self, pagerequest: str, premium: bool = False) -> str:
        if pagerequest.startswith("https://scholar.google.com"):
            pagerequest = host + pagerequest[len("https://scholar.google.com"):]
        elif pagerequest.startswith("http://scholar.google.com"):
            pagerequest = host + pagerequest[len("http://scholar.google.com"):]
        elif pagerequest.startswith("/"):
            pagerequest = host + pagerequest
        return _original_get_page(self, pagerequest, premium)

    Navigator._get_page = _get_page_patched
    patch_scholarly_host._host = host


def parse_authors(pub: dict) -> str:
    authors = pub.get("bib", {}).get("author", [])
    if isinstance(authors, list):
        return ", ".join(authors)
    if isinstance(authors, str) and authors.strip():
        return format_bibtex_authors_display(authors)
    return str(authors) if authors else ""


def format_bibtex_authors_display(author_field: str) -> str:
    return ", ".join(parse_bibtex_authors(author_field))


def parse_bibtex_authors(author_field: str | list[str]) -> list[str]:
    if isinstance(author_field, list):
        return [name.strip() for name in author_field if str(name).strip()]
    if not author_field or not str(author_field).strip():
        return []

    authors: list[str] = []
    for part in re.split(r"\s+and\s+", str(author_field)):
        part = part.strip()
        if not part:
            continue
        if "," in part:
            last, first = part.split(",", 1)
            name = f"{first.strip()} {last.strip()}".strip()
        else:
            name = part
        if name:
            authors.append(name)
    return authors


def clean_scholar_title(title: str) -> str:
    """Normalize Scholar titles: LaTeX math, multiplication signs, collapsed dimensions."""
    if not title:
        return title

    title = html.unescape(title)
    title = title.replace("\u00d7", "×").replace("\u00b5", "µ").replace("\u03bc", "µ")
    title = title.replace("\u2013", "-").replace("\u2014", "-").replace("\u2026", "")

    def replace_math_block(match: re.Match[str]) -> str:
        inner = match.group(1)
        inner = re.sub(r"\\times", "×", inner)
        inner = re.sub(r"\\mu\b", "µ", inner)
        inner = re.sub(r"\\,", "", inner)
        inner = re.sub(r"\\[a-z]+\{([^}]*)\}", r"\1", inner)
        inner = re.sub(r"\\[a-z]+\b", "", inner)
        inner = re.sub(r"[{}$]", "", inner)
        inner = re.sub(r"\s+", "", inner)
        return inner

    title = re.sub(r"\$([^$]+)\$", replace_math_block, title)
    title = re.sub(r"\\times\b", "×", title)
    title = re.sub(r"\\mu\b", "µ", title)
    title = re.sub(r"(?<=\d)x(?=\d)", "×", title, flags=re.IGNORECASE)

    title = re.sub(
        r"\bWith\s+((?:\d+\s+){2,}\d+)\s+Channel\b",
        lambda m: "With " + "×".join(m.group(1).split()) + " Channel",
        title,
        flags=re.IGNORECASE,
    )
    title = re.sub(
        r"\bWith\s+(\d)(\d{2,})(\d)\s+Channel\b",
        lambda m: f"With {m.group(1)}×{m.group(2)}×{m.group(3)} Channel",
        title,
        flags=re.IGNORECASE,
    )
    title = re.sub(
        r"\b((?:\d+\s+){2,}\d+)\s+Channel\b",
        lambda m: "×".join(m.group(1).split()) + " Channel",
        title,
        flags=re.IGNORECASE,
    )
    title = re.sub(r"\s+", " ", title).strip()
    return title


def normalize_authorinfo_separators(authorinfo: str) -> str:
    authorinfo = authorinfo.replace("\xa0", " ").replace("&amp;", "&")
    authorinfo = re.sub(r"\s+-\s+", " - ", authorinfo)
    return authorinfo.strip()


def clean_venue_text(venue: str | None) -> str:
    if venue is None:
        return ""
    venue = str(venue).strip()
    if not venue or venue.upper() == "NA" or venue == "None":
        return ""
    venue = venue.replace("\xa0", " ")
    venue = re.sub(r"\s*…\s*$", "", venue)
    venue = re.sub(r"\s*\.{3,}\s*$", "", venue)
    return re.sub(r"\s+", " ", venue).strip()


def venue_is_abbreviated(venue: str) -> bool:
    """True when Scholar truncated the venue with an ellipsis suffix."""
    venue = venue.strip()
    if not venue or venue.upper() == "NA":
        return True
    return bool(re.search(r"(…|\.{3,})\s*$", venue))


def parse_venue_year_from_authorinfo(authorinfo: str) -> tuple[str, str | None]:
    authorinfo = normalize_authorinfo_separators(authorinfo)
    parts = [part.strip() for part in authorinfo.split(" - ")]
    if len(parts) <= 2:
        return "", None

    middle = parts[1]
    if "," in middle:
        chunks = middle.rsplit(",", 1)
        year_candidate = chunks[-1].strip()
        if year_candidate.isdigit() and len(year_candidate) == 4:
            venue = ",".join(chunks[:-1]).strip()
            return venue, year_candidate

    if middle.isdigit() and len(middle) == 4:
        return "", middle

    return middle, None


def parse_scholar_title_from_gs_rt(title_tag) -> str:
    from bs4 import BeautifulSoup

    tag = BeautifulSoup(str(title_tag), "html.parser").find("h3") or title_tag
    for span in tag.find_all("span", class_=["gs_ctu", "gs_ctc"]):
        span.decompose()
    text = tag.get_text(separator=" ", strip=True)
    return clean_scholar_title(text)


def title_search_queries(pub: dict) -> list[str]:
    title = pub.get("bib", {}).get("title", "").strip()
    if not title:
        return []

    authors = pub.get("bib", {}).get("author", [])
    first_author = ""
    if authors:
        first_author = str(authors[0]).split()[-1]

    normalized = (
        title.replace("\u00d7", "x")
        .replace("\u00b5", "u")
        .replace("\u2013", "-")
        .replace("\u2014", "-")
        .replace("\u2026", "")
    )
    words = re.findall(r"[A-Za-z0-9]+", normalized)

    queries = [f'"{title}"', f'"{normalized}"', normalized]
    if len(words) >= 4:
        queries.append(" ".join(words[:8]))
    if first_author and len(words) >= 3:
        queries.append(" ".join(words[:6] + [first_author]))

    seen: set[str] = set()
    unique: list[str] = []
    for query in queries:
        query = query.strip()
        if query and query not in seen:
            seen.add(query)
            unique.append(query)
    return unique


def normalize_title_for_match(title: str) -> str:
    title = clean_scholar_title(title)
    title = re.sub(r"[^a-z0-9×µ]+", " ", title.lower()).strip()
    return title.replace("×", "x").replace("µ", "u")


ACK_TITLE_STOPWORDS = frozenset({"a", "an", "the", "of"})


def cluster_key_for_ack_merge(title: str) -> str:
    norm = normalize_title_for_match(title)
    if not norm:
        return ""
    tokens = [
        token
        for token in norm.split()
        if token not in ACK_TITLE_STOPWORDS
    ]
    tokens = [token.replace("extending", "extension") for token in tokens]
    return " ".join(tokens)


def merge_ack_publications_by_title(
    pubs: list[dict],
) -> tuple[list[dict], int, int]:
    groups: dict[str, list[dict]] = {}
    for pub in pubs:
        title = pub.get("bib", {}).get("title", "")
        key = cluster_key_for_ack_merge(title)
        if not key:
            continue
        groups.setdefault(key, []).append(pub)

    merged: list[dict] = []
    ack_skipped = 0
    title_merged = 0
    for members in groups.values():
        donors = [pub for pub in members if pub.get("_ack_match")]
        if not donors:
            ack_skipped += len(members)
            continue

        best = max(members, key=parse_citations)
        donor = max(donors, key=lambda pub: len(pub.get("_ack_match") or ""))
        if best.get("_ack_match") is None:
            best = copy.deepcopy(best)
            best["_ack_match"] = donor["_ack_match"]
            best["_ack_field"] = donor.get("_ack_field")
            best["_ack_source"] = "scholar_snippet_title_merge"
            if len(members) > 1:
                title_merged += 1
        elif len(members) > 1:
            donor_match = donor.get("_ack_match") or ""
            best_match = best.get("_ack_match") or ""
            if len(donor_match) > len(best_match):
                best = copy.deepcopy(best)
                best["_ack_match"] = donor_match
                best["_ack_field"] = donor.get("_ack_field")
                best["_ack_source"] = "scholar_snippet_title_merge"
            if len(members) > 1 and any(
                parse_citations(pub) < parse_citations(best) for pub in members
            ):
                title_merged += 1
        merged.append(best)

    merged.sort(key=parse_citations, reverse=True)
    for index, pub in enumerate(merged, start=1):
        pub["gsrank"] = index
    return merged, ack_skipped, title_merged


def title_match_score(expected: str, actual: str) -> int:
    expected_norm = normalize_title_for_match(expected)
    actual_norm = normalize_title_for_match(actual)
    if not expected_norm or not actual_norm:
        return 0
    if expected_norm == actual_norm:
        return 100
    if actual_norm.startswith(expected_norm) or expected_norm.startswith(actual_norm):
        return 85
    if expected_norm in actual_norm:
        return 60
    return 0


def author_last_names(authors: str | list[str]) -> set[str]:
    names: list[str]
    if isinstance(authors, str):
        names = [part.strip() for part in authors.split(",") if part.strip()]
    else:
        names = [str(name).strip() for name in authors if str(name).strip()]
    last_names: set[str] = set()
    for name in names:
        token = name.split()[-1].lower()
        token = re.sub(r"[^a-z]", "", token)
        if token:
            last_names.add(token)
    return last_names


def url_search_queries(pub: dict) -> list[str]:
    url = str(pub.get("pub_url") or pub.get("author_pub_id") or "")
    queries: list[str] = []
    diva_match = re.search(r"diva2:\d+", url)
    if diva_match:
        queries.append(diva_match.group(0))
    if url.startswith("http"):
        queries.append(url)
    return queries


def expand_fill_search_queries(pub: dict, cfg: RunConfig | None = None) -> list[str]:
    queries = list(title_search_queries(pub))
    queries.extend(url_search_queries(pub))
    if cfg is not None:
        source_query = cfg.query.strip().strip('"')
        if source_query:
            authors = pub.get("bib", {}).get("author", [])
            if authors:
                last_name = str(authors[0]).split()[-1]
                queries.append(f"{source_query} {last_name}")
            title = pub.get("bib", {}).get("title", "").strip()
            if title:
                queries.append(f'"{title}" {source_query}')
    seen: set[str] = set()
    unique: list[str] = []
    for query in queries:
        query = query.strip()
        if query and query not in seen:
            seen.add(query)
            unique.append(query)
    return unique


def collect_fill_candidates(
    pub: dict,
    cfg: RunConfig | None = None,
    *,
    max_per_query: int = 8,
    max_total: int = 24,
) -> list[dict]:
    candidates: list[dict] = []
    seen_bib_urls: set[str] = set()
    for query in expand_fill_search_queries(pub, cfg):
        try:
            search = scholarly.search_pubs_custom_url(
                f"/scholar?q={quote(query)}&hl=en&as_sdt=0,5"
            )
            for _ in range(max_per_query):
                candidate = next(search)
                bib_url = candidate.get("url_scholarbib")
                key = bib_url or candidate.get("bib", {}).get("title")
                if key in seen_bib_urls:
                    continue
                seen_bib_urls.add(key)
                candidates.append(candidate)
                if len(candidates) >= max_total:
                    return candidates
        except StopIteration:
            continue
        except Exception:
            continue
    return candidates


def score_fill_candidate(pub: dict, candidate: dict) -> int:
    expected_title = pub.get("bib", {}).get("title", "")
    actual_title = candidate.get("bib", {}).get("title", "")
    score = title_match_score(expected_title, actual_title)

    stored_last_names = author_last_names(pub.get("bib", {}).get("author", []))
    candidate_last_names = author_last_names(candidate.get("bib", {}).get("author", []))
    if stored_last_names & candidate_last_names:
        score += 25

    stored_url = str(pub.get("pub_url") or pub.get("author_pub_id") or "")
    candidate_url = str(candidate.get("pub_url") or "")
    if urls_match(stored_url, candidate_url):
        score += 50

    return score


def safe_scholarly_fill(candidate: dict) -> dict | None:
    try:
        return scholarly.fill(copy.deepcopy(candidate))
    except IndexError:
        return None


GENERIC_URL_SEGMENTS = frozenset({
    "full", "abstract", "html", "pdf", "view", "record", "article", "articles",
})


def url_match_keys(url: str) -> set[str]:
    url = url.strip().rstrip("/")
    if not url:
        return set()

    keys = {url}
    for pattern in (
        r"10\.\d+/[^\s/?#\"]+",
        r"/document/(\d+)",
        r"diva2:\d+",
        r"arxiv\.org/abs/[\d.]+",
    ):
        for match in re.finditer(pattern, url):
            keys.add(match.group(0))

    parts = [part for part in url.split("/") if part and part not in GENERIC_URL_SEGMENTS]
    if len(parts) >= 2:
        keys.add("/".join(parts[-2:]))
    if len(parts) >= 3:
        keys.add("/".join(parts[-3:]))
    return keys


def urls_match(stored_url: str, candidate_url: str) -> bool:
    stored = stored_url.strip().rstrip("/")
    candidate = candidate_url.strip().rstrip("/")
    if not stored or not candidate:
        return False
    if stored == candidate:
        return True
    return bool(url_match_keys(stored) & url_match_keys(candidate))


def authors_match_expectation(pub: dict, authors: list[str], candidate: dict) -> bool:
    if not authors:
        return False

    title_score = title_match_score(
        pub.get("bib", {}).get("title", ""),
        candidate.get("bib", {}).get("title", ""),
    )
    if title_score != 100:
        return False

    stored_url = str(pub.get("pub_url") or pub.get("author_pub_id") or "")
    candidate_url = str(candidate.get("pub_url") or "")
    if urls_match(stored_url, candidate_url):
        return True

    stored_last_names = author_last_names(pub.get("bib", {}).get("author", []))
    filled_last_names = author_last_names(authors)
    if stored_last_names & filled_last_names:
        return True

    candidate_last_names = author_last_names(candidate.get("bib", {}).get("author", []))
    return bool(filled_last_names & candidate_last_names)


def resolve_pub_for_fill(pub: dict, cfg: RunConfig | None = None) -> dict:
    if pub.get("url_scholarbib"):
        return pub

    candidates = collect_fill_candidates(pub, cfg)
    if not candidates:
        title = pub.get("bib", {}).get("title", "(untitled)")
        raise ValueError(f"could not locate Scholar entry for {title}")

    ranked = sorted(
        candidates,
        key=lambda candidate: score_fill_candidate(pub, candidate),
        reverse=True,
    )
    return ranked[0]


def fill_pub_authors(pub: dict, cfg: RunConfig | None = None) -> dict:
    candidates = collect_fill_candidates(pub, cfg)
    if not candidates:
        title = pub.get("bib", {}).get("title", "(untitled)")
        raise ValueError(f"could not locate Scholar entry for {title}")

    ranked = sorted(
        candidates,
        key=lambda candidate: score_fill_candidate(pub, candidate),
        reverse=True,
    )
    errors: list[str] = []
    for candidate in ranked[:5]:
        filled = safe_scholarly_fill(candidate)
        if filled is None:
            errors.append("empty BibTeX response")
            continue
        author_field = filled.get("bib", {}).get("author")
        authors = parse_bibtex_authors(author_field) if author_field else []
        if not authors_match_expectation(pub, authors, candidate):
            errors.append("filled authors did not match expected paper")
            continue
        pub["bib"]["author"] = authors
        pub["_authors_filled"] = True
        return pub

    title = pub.get("bib", {}).get("title", "(untitled)")
    detail = errors[0] if errors else "no fill candidates succeeded"
    raise ValueError(f"could not fill authors for {title}: {detail}")


def paper_dict_to_pub(paper: dict) -> dict:
    pub = {
        "gsrank": paper.get("rank"),
        "num_citations": paper.get("citations", 0),
        "author_pub_id": paper.get("scholar_id"),
        "pub_url": paper.get("scholar_id"),
        "_ack_match": paper.get("acknowledgement_match"),
        "_ack_field": paper.get("match_field"),
        "_ack_source": paper.get("match_source"),
        "_authors_filled": bool(paper.get("authors_filled")),
        "bib": {
            "title": paper.get("title", "(untitled)"),
            "pub_year": paper.get("year"),
            "author": [a.strip() for a in paper.get("authors", "").split(",") if a.strip()],
            "journal": paper.get("venue"),
        },
    }
    return pub


def normalize_paper_url(url: str | None) -> str:
    if not url:
        return ""
    return url.strip().rstrip("/").lower()


def parse_supplemental_paper_block(block: str) -> dict | None:
    lines = [
        line.strip()
        for line in block.strip().splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    if not lines:
        return None

    url = lines[0]
    if not url.startswith(("http://", "https://")):
        raise ValueError(f"Supplemental paper block must start with a URL, got: {url!r}")

    fields: dict[str, str] = {}
    for line in lines[1:]:
        if ":" not in line:
            raise ValueError(f"Invalid supplemental field line (expected key: value): {line!r}")
        key, value = line.split(":", 1)
        fields[key.strip().lower()] = value.strip()

    title = fields.get("title") or url
    authors_raw = fields.get("authors", "")
    authors = [a.strip() for a in authors_raw.split(",") if a.strip()]
    citations = int(fields["citations"]) if fields.get("citations") else 0
    note = fields.get("note") or (
        "Manually added: incomplete Scholar acknowledgement indexing or truncated workshop phrase."
    )
    year = fields.get("year") or None
    venue = fields.get("venue") or ""

    return {
        "gsrank": None,
        "num_citations": citations,
        "author_pub_id": url,
        "pub_url": url,
        "_ack_match": note,
        "_ack_field": SUPPLEMENTAL_MATCH_FIELD,
        "_ack_source": SUPPLEMENTAL_MATCH_SOURCE,
        "bib": {
            "title": title,
            "pub_year": year,
            "author": authors,
            "journal": venue,
        },
    }


def load_supplemental_papers(path: Path) -> list[dict]:
    text = path.read_text(encoding="utf-8")
    blocks = re.split(r"\n\s*\n", text)
    papers: list[dict] = []
    for block in blocks:
        pub = parse_supplemental_paper_block(block)
        if pub is not None:
            papers.append(pub)
    return papers


def enrich_supplemental_from_impact(
    pubs: list[dict],
    impact_json: Path = Path("results.json"),
) -> list[dict]:
    """Fill missing citation counts / metadata from impact results when URLs match."""
    if not impact_json.exists():
        return pubs
    try:
        data = json.loads(impact_json.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return pubs

    by_url: dict[str, dict] = {}
    for paper in data.get("papers", []):
        url = normalize_paper_url(paper.get("scholar_id"))
        if url:
            by_url[url] = paper

    enriched: list[dict] = []
    for pub in pubs:
        url = normalize_paper_url(pub.get("pub_url") or pub.get("author_pub_id"))
        hit = by_url.get(url)
        if not hit:
            enriched.append(pub)
            continue
        pub = copy.deepcopy(pub)
        if not pub.get("num_citations") and hit.get("citations") is not None:
            pub["num_citations"] = int(hit["citations"])
        bib = pub.setdefault("bib", {})
        if (not bib.get("title") or bib.get("title") == url) and hit.get("title"):
            bib["title"] = hit["title"]
        if not bib.get("pub_year") and hit.get("year"):
            bib["pub_year"] = hit["year"]
        if not bib.get("author") and hit.get("authors"):
            bib["author"] = [
                a.strip() for a in str(hit["authors"]).split(",") if a.strip()
            ]
        if not bib.get("journal") and hit.get("venue"):
            bib["journal"] = hit["venue"]
        enriched.append(pub)
    return enriched


def merge_supplemental_into_raw_papers(
    raw_papers: list[dict],
    supplemental: list[dict],
) -> tuple[list[dict], int]:
    existing_urls = {
        normalize_paper_url(pub.get("pub_url") or pub.get("author_pub_id"))
        for pub in raw_papers
    }
    existing_urls.discard("")
    existing_titles = {
        normalize_title_for_match(pub.get("bib", {}).get("title", ""))
        for pub in raw_papers
    }
    existing_titles.discard("")

    merged = list(raw_papers)
    added = 0
    for pub in supplemental:
        url = normalize_paper_url(pub.get("pub_url") or pub.get("author_pub_id"))
        title_key = normalize_title_for_match(pub.get("bib", {}).get("title", ""))
        if url and url in existing_urls:
            continue
        if title_key and title_key in existing_titles:
            continue
        merged.append(pub)
        added += 1
        if url:
            existing_urls.add(url)
        if title_key:
            existing_titles.add(title_key)
    return merged, added


def apply_supplemental_papers(
    raw_papers: list[dict],
    cfg: RunConfig,
    supplemental_path: Path | None,
) -> list[dict]:
    if cfg.mode != "acknowledgements" or supplemental_path is None:
        return raw_papers
    if not supplemental_path.exists():
        log_progress(f"No supplemental papers file at {supplemental_path}; skipping.")
        return raw_papers
    try:
        supplemental = load_supplemental_papers(supplemental_path)
    except ValueError as exc:
        raise ValueError(f"Invalid {supplemental_path}: {exc}") from exc
    supplemental = enrich_supplemental_from_impact(supplemental)
    merged, added = merge_supplemental_into_raw_papers(raw_papers, supplemental)
    log_progress(
        f"Supplemental list {supplemental_path}: {len(supplemental)} entries, "
        f"{added} added to acknowledgements set."
    )
    return merged


def load_papers_from_json(path: Path, cfg: RunConfig) -> tuple[list[dict], int | None, int]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("mode") and data.get("mode") != cfg.mode:
        raise ValueError(
            f"Results mode {data.get('mode')!r} does not match run mode {cfg.mode!r}."
        )
    papers = [paper_dict_to_pub(paper) for paper in data.get("papers", [])]
    scholar_total = data.get("scholar_total_estimate")
    scholar_scanned = int(data.get("scholar_scanned") or len(papers))
    log_progress(f"Loaded {len(papers)} papers from {path}.")
    return papers, scholar_total, scholar_scanned


def fill_authors_in_papers(
    raw_papers: list[dict],
    cfg: RunConfig,
    *,
    delay: float,
    checkpoint_path: Path | None = None,
    scholar_total: int | None = None,
    scholar_scanned: int | None = None,
    timeout: int = 30,
    use_free_proxy: bool = False,
    scholar_host: str = SCHOLAR_HOST_DEFAULT,
    scraperapi_key: str | None = None,
    scraperapi_country: str | None = None,
    force_refill: bool = False,
    max_papers: int | None = None,
) -> tuple[list[dict], bool]:
    patch_scholarly_author_parser()
    setup_scholarly(
        timeout=timeout,
        use_free_proxy=use_free_proxy,
        scholar_host=scholar_host,
        scraperapi_key=scraperapi_key,
        scraperapi_country=scraperapi_country,
    )

    if force_refill:
        for pub in raw_papers:
            pub["_authors_filled"] = False

    pending = [pub for pub in raw_papers if not pub.get("_authors_filled")]
    log_progress(
        f"Filling authors for {len(pending)} papers "
        f"({len(raw_papers) - len(pending)} already filled)."
    )
    if not pending:
        return raw_papers, False

    if max_papers is not None:
        log_progress(f"Author-fill limit: {max_papers} papers.")

    started = time.monotonic()
    interrupted = False
    filled_count = 0
    for index, pub in enumerate(raw_papers, start=1):
        if pub.get("_authors_filled"):
            continue
        if max_papers is not None and filled_count >= max_papers:
            break
        title = pub.get("bib", {}).get("title", "(untitled)")
        try:
            fill_pub_authors(pub, cfg)
            filled_count += 1
            author_count = len(pub.get("bib", {}).get("author", []))
            log_progress(f"[{index}/{len(raw_papers)}] Filled authors for: {title} ({author_count} authors)")
        except KeyboardInterrupt:
            interrupted = True
            log_progress(f"Interrupted after filling {filled_count} papers.")
            break
        except Exception as exc:
            log_progress(f"[{index}/{len(raw_papers)}] Could not fill authors for {title}: {exc}")

        if checkpoint_path is not None and filled_count and filled_count % CHECKPOINT_INTERVAL == 0:
            write_checkpoint(
                checkpoint_path,
                raw_papers,
                cfg,
                complete=False,
                scholar_total=scholar_total,
                scholar_scanned=scholar_scanned,
            )
            elapsed = time.monotonic() - started
            remaining = len(pending) - filled_count
            eta = estimate_completion(filled_count, len(pending), elapsed, delay)
            log_progress(
                f"Author-fill checkpoint saved ({filled_count}/{len(pending)} pending filled; "
                f"ETA {eta} for remaining {remaining})."
            )

        if delay > 0:
            try:
                time.sleep(delay)
            except KeyboardInterrupt:
                interrupted = True
                log_progress(f"Interrupted after filling {filled_count} papers.")
                break

    return raw_papers, interrupted


def format_authors_display(authors: str) -> str:
    if not authors:
        return ""
    names = [name.strip() for name in authors.split(",") if name.strip()]
    if len(names) <= 4:
        return ", ".join(names)
    return f"{names[0]}, {names[1]}, ...., {names[-2]}, {names[-1]}"


def parse_venue(pub: dict) -> str:
    bib = pub.get("bib", {})
    parts = [
        bib.get("journal"),
        bib.get("conference"),
        bib.get("publisher"),
        bib.get("venue"),
    ]
    for part in parts:
        cleaned = clean_venue_text(str(part))
        if cleaned:
            return cleaned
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


def build_search_url(cfg: RunConfig, start: int = 0) -> str:
    if start <= 0:
        return cfg.custom_url
    separator = "&" if "?" in cfg.custom_url else "?"
    return f"{cfg.custom_url}{separator}start={start}"


SCHOLAR_HTML_PAGE_RE = re.compile(r"^(\d+)")


def scholar_html_page_number(path: Path) -> int:
    match = SCHOLAR_HTML_PAGE_RE.match(path.name)
    if match:
        return int(match.group(1))
    if path.name.startswith("_"):
        return 1
    return 0


def list_scholar_html_pages(directory: Path) -> list[Path]:
    pages = [
        path
        for path in directory.glob("*.html")
        if path.is_file() and "_files" not in path.parts and ":Zone.Identifier" not in path.name
    ]
    return sorted(pages, key=scholar_html_page_number)


def is_scholar_citation_row(row) -> bool:
    title_tag = row.select_one("div.gs_ri h3.gs_rt")
    if title_tag is None:
        return True
    return title_tag.find("span", class_="gs_ctu") is not None


def parse_scholar_total_from_soup(soup) -> int | None:
    for block in soup.select("div.gs_ab_mdw"):
        match = re.match(r"(?:^|\s*About)\s*([0-9,\.\s’]+)", block.get_text())
        if match:
            return int(re.sub(r"[,\.\s’]", "", match.group(1)))
    return None


def parse_scholar_html_row(row) -> dict | None:
    if is_scholar_citation_row(row):
        return None

    databox = row.find("div", class_="gs_ri")
    if databox is None:
        return None

    title_tag = databox.find("h3", class_="gs_rt")
    if title_tag is None:
        return None

    for span in title_tag.find_all("span", class_=["gs_ctc"]):
        span.decompose()

    pub: dict = {"bib": {}}
    pub["bib"]["title"] = parse_scholar_title_from_gs_rt(title_tag)
    title_link = title_tag.find("a")
    if title_link and title_link.get("href"):
        pub["pub_url"] = title_link["href"]
        pub["author_pub_id"] = title_link["href"]

    author_div = databox.find("div", class_="gs_a")
    if author_div is not None:
        authorinfo = author_div.get_text().replace("\xa0", " ").replace("&amp;", "&")
        authorinfo = normalize_authorinfo_separators(authorinfo)
        authors = parse_authors_from_gs_a_html(author_div.decode_contents())
        if not authors:
            authors = parse_authors_from_authorinfo(authorinfo)
        if authors:
            pub["bib"]["author"] = authors
        venue, year = parse_venue_year_from_authorinfo(authorinfo)
        cleaned_venue = clean_venue_text(venue)
        if cleaned_venue:
            pub["bib"]["venue"] = cleaned_venue
        if year:
            pub["bib"]["pub_year"] = year

    abstract_div = databox.find("div", class_="gs_rs")
    if abstract_div is not None:
        abstract = abstract_div.get_text().replace("\u2026", "").replace("\n", " ").strip()
        if abstract.lower().startswith("abstract"):
            abstract = abstract[9:].strip()
        if abstract:
            pub["bib"]["abstract"] = abstract

    pub["num_citations"] = 0
    footer = databox.find("div", class_="gs_fl")
    if footer is not None:
        for link in footer.find_all("a"):
            if "Cited by" in link.get_text():
                matches = re.findall(r"\d+", link.get_text())
                if matches:
                    pub["num_citations"] = int(matches[0])
                if link.get("href"):
                    pub["citedby_url"] = link["href"]
                break

    eprint_div = row.find("div", class_="gs_ggs gs_fl")
    if eprint_div is not None:
        eprint_link = eprint_div.find("a")
        if eprint_link and eprint_link.get("href"):
            pub["eprint_url"] = eprint_link["href"]

    return pub


def scholar_pub_identity(pub: dict) -> str:
    url = pub.get("pub_url") or pub.get("author_pub_id") or ""
    if url:
        return url.split("#", 1)[0].rstrip("/")
    title = normalize_title_for_match(pub.get("bib", {}).get("title", ""))
    return f"title:{title}"


def import_scholar_html_pages(
    directory: Path,
    cfg: RunConfig,
) -> tuple[list[dict], int | None, int]:
    from bs4 import BeautifulSoup

    pages = list_scholar_html_pages(directory)
    if not pages:
        raise ValueError(f"No Scholar HTML pages found in {directory}")

    raw_papers: list[dict] = []
    imported_pubs: list[dict] = []
    seen: set[str] = set()
    scholar_total: int | None = None
    scholar_scanned = 0
    citations_skipped = 0
    duplicates_skipped = 0
    ack_skipped = 0
    title_merged = 0

    for page_path in pages:
        soup = BeautifulSoup(page_path.read_text(encoding="utf-8", errors="replace"), "html.parser")
        if scholar_total is None:
            scholar_total = parse_scholar_total_from_soup(soup)

        rows = soup.select("div.gs_r")
        if not rows:
            rows = [
                row
                for row in soup.select("div.gs_r")
                if row.select_one("div.gs_ri") is not None
            ]

        for row in rows:
            if row.select_one("div.gs_ri") is None:
                continue
            scholar_scanned += 1
            if is_scholar_citation_row(row):
                citations_skipped += 1
                continue
            pub = parse_scholar_html_row(row)
            if pub is None:
                continue
            identity = scholar_pub_identity(pub)
            if identity in seen:
                duplicates_skipped += 1
                continue
            seen.add(identity)
            if cfg.mode == "acknowledgements":
                ack = find_acknowledgement_in_pub(pub, window=cfg.proximity_window)
                if ack is not None:
                    pub["_ack_match"], pub["_ack_field"] = ack
                    pub["_ack_source"] = "scholar_snippet"
            imported_pubs.append(pub)

    if cfg.mode == "acknowledgements":
        raw_papers, ack_skipped, title_merged = merge_ack_publications_by_title(imported_pubs)
    else:
        raw_papers = imported_pubs
        for index, pub in enumerate(raw_papers, start=1):
            pub["gsrank"] = index

    log_parts = [
        f"Imported {len(raw_papers)} papers from {len(pages)} HTML pages in {directory}",
        f"skipped {citations_skipped} [CITATION] entries",
        f"{duplicates_skipped} duplicates",
    ]
    if cfg.mode == "acknowledgements":
        log_parts.append(f"{ack_skipped} without proximity match")
        if title_merged:
            log_parts.append(f"{title_merged} merged by title")
    log_progress(", ".join(log_parts) + ".")
    if scholar_total is not None:
        log_progress(f"Scholar total estimate from HTML: ~{scholar_total}")
    return raw_papers, scholar_total, scholar_scanned


def scholar_text_fields(pub: dict) -> list[tuple[str, str]]:
    bib = pub.get("bib", {})
    fields: list[tuple[str, str]] = []
    title = bib.get("title")
    if title:
        fields.append(("title", str(title)))
    abstract = bib.get("abstract")
    if abstract:
        fields.append(("abstract", str(abstract)))
    return fields


def window_matches_acknowledgement(window: str) -> bool:
    if "Telluride" not in window:
        return False
    if not re.search(r"workshop", window, re.IGNORECASE):
        return False
    if not re.search(r"neuromorphic", window, re.IGNORECASE):
        return False
    return True


def extract_match_snippet(text: str, start: int, end: int, padding: int = 90) -> str:
    snippet_start = max(0, start - padding)
    snippet_end = min(len(text), end + padding)
    snippet = text[snippet_start:snippet_end].strip()
    snippet = re.sub(r"\s+", " ", snippet)
    if snippet_start > 0:
        snippet = "..." + snippet
    if snippet_end < len(text):
        snippet = snippet + "..."
    return snippet


def find_acknowledgement_match(text: str, window: int = ACK_PROXIMITY_WINDOW) -> str | None:
    words = re.findall(r"\S+", text)
    if not words:
        return None
    for index in range(len(words)):
        chunk = words[index : index + window]
        if len(chunk) < 3:
            continue
        window_text = " ".join(chunk)
        if not window_matches_acknowledgement(window_text):
            continue
        start = text.find(chunk[0])
        if start < 0:
            return window_text
        end = start + len(window_text)
        return extract_match_snippet(text, start, end)
    return None


def find_acknowledgement_in_pub(
    pub: dict,
    window: int = ACK_PROXIMITY_WINDOW,
) -> tuple[str, str] | None:
    for field_name, text in scholar_text_fields(pub):
        match = find_acknowledgement_match(text, window=window)
        if match:
            return match, field_name
    combined = " ".join(text for _, text in scholar_text_fields(pub))
    match = find_acknowledgement_match(combined, window=window)
    if match:
        return match, "title+abstract"
    return None


def write_checkpoint(
    path: Path,
    raw_papers: list[dict],
    cfg: RunConfig,
    complete: bool = False,
    scholar_total: int | None = None,
    scholar_scanned: int | None = None,
) -> None:
    raw_papers, _ = filter_raw_papers_by_min_citations(raw_papers, cfg.min_citations)
    payload = {
        "mode": cfg.mode,
        "query": cfg.query,
        "search_url": cfg.search_url,
        "complete": complete,
        "scholar_total_estimate": scholar_total,
        "scholar_scanned": scholar_scanned,
        "total_results": len(raw_papers),
        "papers": [paper_to_checkpoint_dict(pub, cfg) for pub in raw_papers],
    }
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def paper_to_checkpoint_dict(pub: dict, cfg: RunConfig) -> dict:
    paper = build_stats([pub], cfg).papers[0]
    data = asdict(paper)
    if pub.get("_authors_filled"):
        data["authors_filled"] = True
    return data


def load_checkpoint(path: Path, cfg: RunConfig) -> tuple[list[dict], int | None, bool, int]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("mode") and data.get("mode") != cfg.mode:
        raise ValueError(
            f"Checkpoint mode {data.get('mode')!r} does not match run mode {cfg.mode!r}."
        )
    papers = data.get("papers", [])
    scholar_total = data.get("scholar_total_estimate")
    scholar_scanned = int(data.get("scholar_scanned") or len(papers))
    complete = bool(data.get("complete"))
    if not papers:
        return [], scholar_total, complete, scholar_scanned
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
            "_ack_match": paper.get("acknowledgement_match"),
            "_ack_field": paper.get("match_field"),
            "_ack_source": paper.get("match_source"),
            "_authors_filled": bool(paper.get("authors_filled")),
            "bib": {
                "title": paper.get("title", "(untitled)"),
                "pub_year": paper.get("year"),
                "author": [a.strip() for a in paper.get("authors", "").split(",") if a.strip()],
                "journal": paper.get("venue"),
            },
        }
        for paper in papers
    ], scholar_total, complete, scholar_scanned


def setup_scholarly(
    timeout: int,
    use_free_proxy: bool,
    scholar_host: str = SCHOLAR_HOST_DEFAULT,
    scraperapi_key: str | None = None,
    scraperapi_country: str | None = None,
) -> None:
    patch_scholarly_host(scholar_host)
    if scraperapi_key:
        if use_free_proxy:
            print(
                "Ignoring --use-free-proxy because ScraperAPI is configured.",
                file=sys.stderr,
            )
        print("Configuring ScraperAPI for Scholar requests...", file=sys.stderr)
        pg = ProxyGenerator()
        if not pg.ScraperAPI(scraperapi_key, country_code=scraperapi_country):
            raise MaxTriesExceededException(
                "ScraperAPI setup failed. Check your API key and account credits."
            )
        scholarly.set_timeout(max(timeout, SCRAPERAPI_TIMEOUT))
        scholarly.use_proxy(pg, pg)
        return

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


def open_search(cfg: RunConfig, start_at: int, retries: int, retry_wait: float):
    last_error: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            return scholarly.search_pubs_custom_url(build_search_url(cfg, start_at))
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
    cfg: RunConfig,
    delay: float,
    max_papers: int | None = None,
    start_at: int = 0,
    existing_papers: list[dict] | None = None,
    checkpoint_path: Path | None = None,
    timeout: int = 30,
    use_free_proxy: bool = False,
    scholar_host: str = SCHOLAR_HOST_DEFAULT,
    scraperapi_key: str | None = None,
    scraperapi_country: str | None = None,
    retries: int = 5,
    retry_wait: float = 60.0,
    scholar_total_hint: int | None = None,
    scholar_scanned_hint: int = 0,
    max_scan: int | None = None,
    fill_authors: bool = False,
) -> tuple[list[dict], bool, int | None, int]:
    patch_scholarly_author_parser()
    setup_scholarly(
        timeout=timeout,
        use_free_proxy=use_free_proxy,
        scholar_host=scholar_host,
        scraperapi_key=scraperapi_key,
        scraperapi_country=scraperapi_country,
    )
    search = open_search(cfg, start_at=start_at, retries=retries, retry_wait=retry_wait)
    scholar_total = search.total_results or scholar_total_hint
    papers: list[dict] = []
    base_count = len(existing_papers or [])
    scanned = scholar_scanned_hint
    fetch_target = max_papers if max_papers is not None else None
    pagination_retries = 0
    max_pagination_retries = 3
    if cfg.mode == "acknowledgements":
        log_progress(
            f"Acknowledgement mode: scanning Scholar results and keeping papers where "
            f"Telluride + neuromorphic + workshop appear within {cfg.proximity_window} words "
            f"in title or abstract."
        )
    if scholar_total is not None:
        remaining = max(scholar_total - scanned, 0)
        log_progress(
            f"Scholar reports ~{scholar_total} results; "
            f"scanned {scanned}; matched {base_count}; "
            f"remaining to scan {remaining}. "
            f"Estimated completion: "
            f"{estimate_completion(scanned, scholar_total, 0, delay)}"
        )
    else:
        log_progress("Scholar total result count unavailable; ETA will appear after first batch.")

    fetch_started = time.monotonic()
    interrupted = False
    while True:
        if cfg.mode == "impact" and fetch_target is not None and len(papers) >= fetch_target:
            break
        if cfg.mode == "acknowledgements" and fetch_target is not None and base_count + len(papers) >= fetch_target:
            break
        if max_scan is not None and scanned >= max_scan:
            break
        try:
            pub = next(search)
        except StopIteration:
            if (
                pagination_retries < max_pagination_retries
                and (scholar_total is None or scanned < scholar_total)
            ):
                pagination_retries += 1
                wait = max(delay, 2.0) * pagination_retries
                log_progress(
                    f"Pagination stopped early at {scanned} Scholar hits; "
                    f"retrying at start={scanned} (attempt {pagination_retries}/{max_pagination_retries}) "
                    f"after {wait:.0f}s."
                )
                time.sleep(wait)
                try:
                    search = open_search(
                        cfg,
                        start_at=scanned,
                        retries=retries,
                        retry_wait=retry_wait,
                    )
                    if search.total_results:
                        scholar_total = max(scholar_total or 0, search.total_results)
                    continue
                except MaxTriesExceededException as exc:
                    log_progress(f"Pagination retry failed at start={scanned}: {exc}")
            if scholar_total is not None and scanned < scholar_total:
                log_progress(
                    f"Warning: pagination ended after {scanned} hits but Scholar estimated "
                    f"~{scholar_total}. Crawl is incomplete; resume with --resume."
                )
                interrupted = True
            break
        except KeyboardInterrupt:
            interrupted = True
            combined = (existing_papers or []) + papers
            if checkpoint_path is not None and (combined or scanned > scholar_scanned_hint):
                write_checkpoint(
                    checkpoint_path,
                    combined,
                    cfg,
                    complete=False,
                    scholar_total=scholar_total,
                    scholar_scanned=scanned,
                )
                log_progress(
                    f"Interrupted after scanning {scanned} Scholar hits "
                    f"({base_count + len(papers)} matches). "
                    f"Saved checkpoint to {checkpoint_path}."
                )
            else:
                log_progress(
                    f"Interrupted after scanning {scanned} Scholar hits "
                    f"({base_count + len(papers)} matches)."
                )
            break
        except MaxTriesExceededException as exc:
            combined = (existing_papers or []) + papers
            if checkpoint_path is not None and (combined or scanned > scholar_scanned_hint):
                write_checkpoint(
                    checkpoint_path,
                    combined,
                    cfg,
                    complete=False,
                    scholar_total=scholar_total,
                    scholar_scanned=scanned,
                )
                log_progress(
                    f"Scholar blocked further requests after scanning {scanned} hits. "
                    f"Saved checkpoint to {checkpoint_path}."
                )
            log_progress(f"Warning: stopped early after scanning {scanned} hits: {exc}")
            break
        except Exception as exc:
            log_progress(f"Warning: stopped early after scanning {scanned} hits: {exc}")
            break

        scanned += 1
        keep = True
        if cfg.mode == "acknowledgements":
            ack = find_acknowledgement_in_pub(pub, window=cfg.proximity_window)
            if ack is None:
                keep = False
            else:
                pub["_ack_match"], pub["_ack_field"] = ack
                pub["_ack_source"] = "scholar_snippet"
        if keep and cfg.min_citations > 0 and parse_citations(pub) < cfg.min_citations:
            keep = False

        if keep:
            if fill_authors:
                try:
                    pub = fill_pub_authors(pub, cfg)
                except Exception as exc:
                    title = pub.get("bib", {}).get("title", "(untitled)")
                    log_progress(f"Could not fill authors for {title}: {exc}")
            papers.append(pub)

        try:
            if delay > 0:
                time.sleep(delay)
        except KeyboardInterrupt:
            interrupted = True
            combined = (existing_papers or []) + papers
            if checkpoint_path is not None and (combined or scanned > scholar_scanned_hint):
                write_checkpoint(
                    checkpoint_path,
                    combined,
                    cfg,
                    complete=False,
                    scholar_total=scholar_total,
                    scholar_scanned=scanned,
                )
                log_progress(
                    f"Interrupted after scanning {scanned} Scholar hits "
                    f"({base_count + len(papers)} matches). "
                    f"Saved checkpoint to {checkpoint_path}."
                )
            else:
                log_progress(
                    f"Interrupted after scanning {scanned} Scholar hits "
                    f"({base_count + len(papers)} matches)."
                )
            break

        if scanned % CHECKPOINT_INTERVAL == 0:
            elapsed = time.monotonic() - fetch_started
            if checkpoint_path is not None and (existing_papers or papers or scanned > scholar_scanned_hint):
                write_checkpoint(
                    checkpoint_path,
                    (existing_papers or []) + papers,
                    cfg,
                    complete=False,
                    scholar_total=scholar_total,
                    scholar_scanned=scanned,
                )
                log_progress(
                    f"Checkpoint saved (scanned {scanned}, matched {base_count + len(papers)})."
                )
            progress = f"Scanned {scanned} Scholar hits, matched {base_count + len(papers)}"
            if scholar_total is not None:
                pct = min(100, int(100 * scanned / scholar_total))
                progress += f" / ~{scholar_total} ({pct}%)"
                progress += f" — ETA {estimate_completion(scanned, scholar_total, elapsed, delay)}"
            log_progress(progress)
    return papers, interrupted, scholar_total, scanned


def normalize_json_year(year: str | int | None) -> str | None:
    if year is None:
        return None
    year_str = str(year).strip()
    if not year_str or year_str.upper() == "NA":
        return None
    return year_str


def normalize_json_venue(venue: str | None) -> str:
    if not venue:
        return ""
    venue_str = str(venue).strip()
    if venue_str.upper() == "NA":
        return ""
    return venue_str


def load_stats_from_json(path: Path, cfg: RunConfig) -> tuple[ImpactStats, int | None, int, RunConfig]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("mode") and data.get("mode") != cfg.mode:
        raise ValueError(
            f"Results mode {data.get('mode')!r} does not match run mode {cfg.mode!r}."
        )
    if data.get("search_url"):
        cfg = replace(cfg, search_url=str(data["search_url"]))
    if data.get("min_citations") is not None:
        cfg = replace(cfg, min_citations=int(data["min_citations"]))
    papers: list[Paper] = []
    citation_counts: list[int] = []
    skipped = 0
    for idx, paper in enumerate(data.get("papers", []), start=1):
        cites = int(paper.get("citations", 0))
        if cfg.min_citations > 0 and cites < cfg.min_citations:
            skipped += 1
            continue
        citation_counts.append(cites)
        papers.append(
            Paper(
                rank=paper.get("rank", idx),
                title=paper.get("title", "(untitled)"),
                year=normalize_json_year(paper.get("year")),
                citations=cites,
                authors=paper.get("authors", ""),
                venue=normalize_json_venue(paper.get("venue")),
                scholar_id=paper.get("scholar_id"),
                acknowledgement_match=paper.get("acknowledgement_match"),
                match_source=paper.get("match_source"),
                match_field=paper.get("match_field"),
            )
        )
    stats = ImpactStats(
        query=data.get("query", cfg.query),
        total_results=data.get("total_results", len(papers)),
        total_citations=data.get("total_citations", sum(citation_counts)),
        h_index=data.get("h_index", compute_h_index(citation_counts)),
        i10_index=data.get("i10_index", compute_i10_index(citation_counts)),
        papers=papers,
    )
    scholar_total = data.get("scholar_total_estimate")
    scholar_scanned = int(data.get("scholar_scanned") or len(papers))
    if skipped:
        log_progress(
            f"Skipped {skipped} papers with fewer than {cfg.min_citations} citations."
        )
    log_progress(f"Loaded {len(papers)} papers from {path} for export.")
    return stats, scholar_total, scholar_scanned, cfg


def build_stats(raw_papers: list[dict], cfg: RunConfig) -> ImpactStats:
    raw_papers, _ = filter_raw_papers_by_min_citations(raw_papers, cfg.min_citations)
    papers: list[Paper] = []
    citation_counts: list[int] = []

    for idx, pub in enumerate(raw_papers, start=1):
        cites = parse_citations(pub)
        citation_counts.append(cites)
        bib = pub.get("bib", {})
        ack_match = pub.get("_ack_match")
        if ack_match is None and cfg.mode == "acknowledgements":
            ack_match = pub.get("acknowledgement_match")

        papers.append(
            Paper(
                rank=pub.get("gsrank", idx),
                title=clean_scholar_title(bib.get("title", "(untitled)")),
                year=parse_year(pub),
                citations=cites,
                authors=parse_authors(pub),
                venue=parse_venue(pub),
                scholar_id=pub.get("author_pub_id") or pub.get("pub_url"),
                acknowledgement_match=ack_match,
                match_source=pub.get("_ack_source") or pub.get("match_source"),
                match_field=pub.get("_ack_field") or pub.get("match_field"),
            )
        )

    return ImpactStats(
        query=cfg.query,
        total_results=len(papers),
        total_citations=sum(citation_counts),
        h_index=compute_h_index(citation_counts),
        i10_index=compute_i10_index(citation_counts),
        papers=papers,
    )


def format_count(value: int) -> str:
    return f"{value:,}"


def format_h_index_summary(h_index: int) -> str:
    return (
        f"{h_index} ({format_count(h_index)} papers have at least "
        f"{h_index} citations)"
    )


def format_i10_index_summary(i10_index: int) -> str:
    return (
        f"{i10_index} ({format_count(i10_index)} papers have at least "
        f"10 citations)"
    )


def format_results_md(
    stats: ImpactStats,
    cfg: RunConfig,
    scholar_total: int | None,
    scholar_scanned: int | None = None,
    *,
    partial: bool = False,
    note: str = "",
) -> str:
    now = datetime.now()
    generated = f"{now.strftime('%B')} {now.day}, {now.year}"
    title = (
        "Telluride Workshop Acknowledgements — Google Scholar"
        if cfg.mode == "acknowledgements"
        else "Telluride Neuromorphic — Google Scholar Impact"
    )
    lines = [
        f"# {title}",
        "",
        f"*Updated: {generated}*",
        "",
        f"**Search query:** {stats.query}",
    ]
    if scholar_total is not None:
        lines.append(f"**Scholar results (approx.):** {format_count(scholar_total)}")
    if scholar_scanned is not None:
        lines.append(f"**Scholar hits scanned:** {format_count(scholar_scanned)}")
    if partial:
        status = note or "partial results"
        lines.extend(["", f"*Note: {status}.*"])
    lines.extend([
        "",
        "## Summary",
        "",
        f"- **Papers matched:** {format_count(stats.total_results)}",
        f"- **Total citations:** {format_count(stats.total_citations)}",
        f"- **h-index:** {format_h_index_summary(stats.h_index)}",
        f"- **i10-index:** {format_i10_index_summary(stats.i10_index)}",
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
        if paper.venue:
            details.append(paper.venue)
        if details:
            lines.append(" · ".join(details))
        if paper.acknowledgement_match:
            field = paper.match_field or "unknown"
            lines.append(f"*Match ({field}):* {paper.acknowledgement_match}")
        elif paper.scholar_id and paper.scholar_id.startswith(("http://", "https://")):
            lines.append(f"[View paper]({paper.scholar_id})")
        lines.append("")

    if cfg.mode == "acknowledgements":
        footer = (
            "*Matches require case-sensitive Telluride plus neuromorphic and workshop "
            f"within {cfg.proximity_window} words in Scholar title or abstract snippets. "
            "Acknowledgement-only mentions in full papers are not indexed by Scholar. "
            f"Papers listed in `{DEFAULT_SUPPLEMENTAL_PAPERS.name}` are merged in manually "
            "when the acknowledgement form is incomplete or missing from Scholar snippets.*"
        )
    else:
        footer = (
            "*Metrics computed from Google Scholar search results matching "
            '"telluride neuromorphic". h-index: largest h where h papers each have '
            "at least h citations. i10-index: papers with at least 10 citations.*"
        )
    lines.extend(["---", "", footer])
    return "\n".join(lines)


def format_paper_line_html(paper: Paper, cfg: RunConfig) -> str:
    year = html.escape(paper.year or "n.d.")
    title = html.escape(paper.title)
    venue = html.escape(paper.venue)
    lead = f"({year}, {format_count(paper.citations)} cites)"
    if paper.scholar_id and paper.scholar_id.startswith(("http://", "https://")):
        url = html.escape(paper.scholar_id, quote=True)
        title_html = f'<a href="{url}">{title}</a>'
    else:
        title_html = f"<strong>{title}</strong>"

    tail_parts: list[str] = []
    if venue:
        tail_parts.append(venue)
    tail = f" — {' · '.join(tail_parts)}" if tail_parts else ""
    match_html = ""
    if paper.acknowledgement_match:
        field = html.escape(paper.match_field or "unknown")
        match = html.escape(paper.acknowledgement_match)
        match_html = f' <span class="match">[{field}: {match}]</span>'
    return f'<li><span class="lead">{lead}</span> {title_html}{tail}{match_html}</li>'


def format_results_html(
    stats: ImpactStats,
    cfg: RunConfig,
    scholar_total: int | None,
    scholar_scanned: int | None = None,
    *,
    partial: bool = False,
    note: str = "",
) -> str:
    now = datetime.now()
    generated = f"{now.strftime('%B')} {now.day}, {now.year}"
    top = sorted(stats.papers, key=lambda p: p.citations, reverse=True)[:TOP_PAPERS]
    paper_items = "\n  ".join(format_paper_line_html(paper, cfg) for paper in top)
    page_title = (
        "Telluride Workshop Acknowledgements"
        if cfg.mode == "acknowledgements"
        else "Telluride Neuromorphic — Google Scholar Impact"
    )

    partial_note = ""
    if partial:
        status = html.escape(note or "partial results")
        partial_note = f'<p class="note"><em>Note: {status}.</em></p>'

    scholar_line = ""
    if scholar_total is not None:
        scholar_line = (
            f"<p><strong>Scholar results (approx.):</strong> "
            f"{format_count(scholar_total)}</p>"
        )
    scanned_line = ""
    if scholar_scanned is not None:
        scanned_line = (
            f"<p><strong>Scholar hits scanned:</strong> "
            f"{format_count(scholar_scanned)}</p>"
        )

    search_url = html.escape(cfg.search_url, quote=True)
    search_url_line = (
        f'<p><strong>Search URL:</strong> '
        f'<a href="{search_url}">{html.escape(cfg.search_url)}</a></p>'
    )
    if cfg.min_citations > 0:
        min_citations_line = (
            f"<p><strong>Minimum citations:</strong> {cfg.min_citations} "
            f"(papers with fewer citations excluded)</p>"
        )
    else:
        min_citations_line = (
            "<p><strong>Minimum citations:</strong> none (filter disabled)</p>"
        )

    footer = (
        "Matches require case-sensitive Telluride plus neuromorphic and workshop "
        f"within {cfg.proximity_window} words in Scholar title or abstract snippets. "
        f"Papers listed in {html.escape(DEFAULT_SUPPLEMENTAL_PAPERS.name)} are merged "
        "in manually when the acknowledgement form is incomplete or missing from "
        "Scholar snippets."
        if cfg.mode == "acknowledgements"
        else "Metrics computed from Google Scholar search results matching "
        "&ldquo;telluride neuromorphic&rdquo;."
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{html.escape(page_title)}</title>
  <style>
    body {{
      font-family: Arial, Helvetica, sans-serif;
      line-height: 1.25;
      color: #202124;
      max-width: 56rem;
      margin: 0 auto;
      padding: 0.75rem 1rem 1rem;
      font-size: 0.95rem;
    }}
    h2.page-title {{
      font-size: 1.6rem;
      margin: 0 0 0.25rem;
    }}
    h3 {{
      font-size: 1.15rem;
      margin: 0.75rem 0 0.25rem;
      border-bottom: 1px solid #dadce0;
      padding-bottom: 0.15rem;
    }}
    p {{
      margin: 0.15rem 0;
    }}
    .updated, .note, .lead, .match {{
      color: #5f6368;
    }}
    ul, ol {{
      margin: 0.25rem 0;
      padding-left: 1.25rem;
    }}
    .summary li, ol.papers li {{
      margin: 0;
      padding: 0;
    }}
    a {{
      color: #1a73e8;
      text-decoration: none;
    }}
    a:hover {{
      text-decoration: underline;
    }}
    footer {{
      margin-top: 0.75rem;
      padding-top: 0.5rem;
      border-top: 1px solid #dadce0;
      color: #5f6368;
      font-size: 0.9rem;
    }}
    footer p {{
      margin: 0;
    }}
  </style>
</head>
<body>
  <h2 class="page-title">{html.escape(page_title)}</h2>
  <p class="updated"><em>Updated: {html.escape(generated)}</em></p>
  <p><strong>Search query:</strong> {html.escape(stats.query)}</p>
  {search_url_line}
  {min_citations_line}
  {scholar_line}
  {scanned_line}
  {partial_note}

  <h3>Summary</h3>
  <ul class="summary">
    <li><strong>Papers matched:</strong> {format_count(stats.total_results)}</li>
    <li><strong>Total citations:</strong> {format_count(stats.total_citations)}</li>
    <li><strong>h-index:</strong> {html.escape(format_h_index_summary(stats.h_index))}</li>
    <li><strong>i10-index:</strong> {html.escape(format_i10_index_summary(stats.i10_index))}</li>
  </ul>

  <h3>Top {TOP_PAPERS} papers by citations</h3>
  <ol class="papers">
  {paper_items}
  </ol>

  <footer>
    <p><em>{footer}</em></p>
  </footer>
</body>
</html>
"""


def papers_published_by_year(papers: list[Paper]) -> dict[int, int]:
    """Count papers published in each calendar year."""
    counts: dict[int, int] = {}
    for paper in papers:
        if not paper.year:
            continue
        try:
            year = int(paper.year)
        except ValueError:
            continue
        counts[year] = counts.get(year, 0) + 1
    return dict(sorted(counts.items()))


def load_logo_data_uri(logo_path: Path = SCHOLAR_PROFILE_LOGO) -> str | None:
    if not logo_path.is_file():
        return None
    suffix = logo_path.suffix.lower().lstrip(".")
    mime = {
        "png": "image/png",
        "jpg": "image/jpeg",
        "jpeg": "image/jpeg",
        "gif": "image/gif",
        "webp": "image/webp",
        "svg": "image/svg+xml",
    }.get(suffix, "image/png")
    encoded = base64.b64encode(logo_path.read_bytes()).decode("ascii")
    return f"data:{mime};base64,{encoded}"


def format_papers_by_year_svg(year_counts: dict[int, int]) -> str:
    if not year_counts:
        return (
            '<div class="gsc_rsb_cit_empty">'
            "No publication years available for papers-per-year chart."
            "</div>"
        )

    years = list(year_counts.keys())
    values = [year_counts[year] for year in years]
    max_value = max(values) or 1
    chart_w = 220
    chart_h = 120
    pad_left = 8
    pad_right = 8
    pad_top = 8
    pad_bottom = 28
    plot_w = chart_w - pad_left - pad_right
    plot_h = chart_h - pad_top - pad_bottom
    bar_gap = 1
    bar_w = max(2, (plot_w - bar_gap * (len(years) - 1)) / len(years))

    bars: list[str] = []
    for index, (year, value) in enumerate(zip(years, values)):
        height = 0 if max_value <= 0 else (value / max_value) * plot_h
        x = pad_left + index * (bar_w + bar_gap)
        y = pad_top + plot_h - height
        noun = "paper" if value == 1 else "papers"
        title = html.escape(f"{year}: {format_count(value)} {noun}")
        bars.append(
            f'<rect class="gsc_bar" x="{x:.1f}" y="{y:.1f}" '
            f'width="{bar_w:.1f}" height="{height:.1f}" data-year="{year}">'
            f"<title>{title}</title></rect>"
        )

    label_years = [years[0], years[len(years) // 2], years[-1]] if len(years) >= 3 else years
    labels: list[str] = []
    for year in label_years:
        index = years.index(year)
        x = pad_left + index * (bar_w + bar_gap) + bar_w / 2
        labels.append(
            f'<text class="gsc_bar_label" x="{x:.1f}" y="{chart_h - 8}" '
            f'text-anchor="middle">{year}</text>'
        )

    return f"""<div id="gsc_rsb_cit" class="gsc_rsb_cit">
  <div class="gsc_rsb_cit_title">Papers published per year</div>
  <svg viewBox="0 0 {chart_w} {chart_h}" width="100%" height="{chart_h}" role="img"
       aria-label="Number of papers published each year">
    {"".join(bars)}
    {"".join(labels)}
  </svg>
  <div class="gsc_rsb_cit_note">
    Count of matched papers by publication year (not citations received that year).
  </div>
</div>"""


def format_scholar_profile_article_row(paper: Paper) -> str:
    title = html.escape(paper.title)
    if paper.scholar_id and paper.scholar_id.startswith(("http://", "https://")):
        url = html.escape(paper.scholar_id, quote=True)
        title_html = f'<a class="gsc_a_at" href="{url}">{title}</a>'
    else:
        title_html = f'<span class="gsc_a_at">{title}</span>'

    meta_parts: list[str] = []
    if paper.authors:
        meta_parts.append(f'<div class="gs_gray">{html.escape(paper.authors)}</div>')
    if paper.venue:
        venue = html.escape(paper.venue)
        year_suffix = f", {html.escape(paper.year)}" if paper.year else ""
        meta_parts.append(f'<div class="gs_gray">{venue}{year_suffix}</div>')
    elif paper.year:
        meta_parts.append(f'<div class="gs_gray">, {html.escape(paper.year)}</div>')
    if paper.match_source == SUPPLEMENTAL_MATCH_SOURCE:
        meta_parts.append(
            '<div class="gs_gray">Supplemental: incomplete Scholar acknowledgement form</div>'
        )
    meta_html = "\n".join(meta_parts)

    cite_cell = format_count(paper.citations)
    if paper.scholar_id and paper.scholar_id.startswith(("http://", "https://")):
        cite_url = html.escape(paper.scholar_id, quote=True)
        cite_cell = f'<a href="{cite_url}">{cite_cell}</a>'

    year_cell = html.escape(paper.year) if paper.year else ""
    return f"""<tr class="gsc_a_tr">
  <td class="gsc_a_t">
    {title_html}
    {meta_html}
  </td>
  <td class="gsc_a_c gsc_a_c_y">{cite_cell}</td>
  <td class="gsc_a_y">{year_cell}</td>
</tr>"""


def format_scholar_profile_html(
    stats: ImpactStats,
    cfg: RunConfig,
    scholar_total: int | None,
    scholar_scanned: int | None = None,
    *,
    json_source: str | None = None,
) -> str:
    now = datetime.now()
    generated = f"{now.strftime('%B')} {now.day}, {now.year}"
    papers = sorted(stats.papers, key=lambda paper: paper.citations, reverse=True)
    article_rows = "\n".join(format_scholar_profile_article_row(paper) for paper in papers)
    year_counts = papers_published_by_year(papers)
    citations_chart = format_papers_by_year_svg(year_counts)

    logo_uri = load_logo_data_uri()
    if logo_uri:
        photo_html = (
            f'<img class="gsc_prf_pho" src="{logo_uri}" '
            f'alt="{html.escape(SCHOLAR_PROFILE_NAME)} logo">'
        )
    else:
        photo_html = '<div class="gsc_prf_pho gsc_prf_pho_fallback" aria-hidden="true">T</div>'

    scholar_meta = ""
    if scholar_total is not None:
        scholar_meta = (
            f"<p class=\"meta\">Scholar results (approx.): "
            f"{format_count(scholar_total)}</p>"
        )
    scanned_meta = ""
    if scholar_scanned is not None:
        scanned_meta = (
            f"<p class=\"meta\">Scholar hits scanned: "
            f"{format_count(scholar_scanned)}</p>"
        )

    source_note = json_source or cfg.default_json_out.name
    paper_count = format_count(len(papers))

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{html.escape(SCHOLAR_PROFILE_NAME)} - Google Scholar (styled)</title>
  <style>
    *, *::before, *::after {{
      box-sizing: border-box;
    }}
    html {{
      -webkit-text-size-adjust: 100%;
    }}
    body {{
      font-family: Arial, Helvetica, sans-serif;
      font-size: 13px;
      line-height: 1.35;
      color: #222;
      background: #fff;
      margin: 0;
      padding: 0;
      overflow-x: hidden;
      width: 100%;
    }}
    a {{
      color: #1a0dab;
      text-decoration: none;
      overflow-wrap: anywhere;
      word-break: break-word;
    }}
    a:hover {{
      text-decoration: underline;
    }}
    .gs_gray {{
      color: #777;
      overflow-wrap: anywhere;
      word-break: break-word;
    }}
    .gsc_wrap {{
      max-width: 980px;
      width: 100%;
      margin: 0 auto;
      padding: 16px 12px 28px;
    }}
    .gsc_prf_w {{
      display: flex;
      gap: 16px;
      align-items: flex-start;
      margin-bottom: 16px;
      padding-bottom: 14px;
      border-bottom: 1px solid #e5e5e5;
    }}
    .gsc_prf_pho {{
      width: 96px;
      height: 96px;
      border-radius: 50%;
      flex: 0 0 96px;
      object-fit: cover;
      border: 1px solid #e5e5e5;
      background: #e8f4fc;
    }}
    .gsc_prf_pho_fallback {{
      display: flex;
      align-items: center;
      justify-content: center;
      color: #1a73e8;
      font-size: 36px;
      font-weight: bold;
      background: linear-gradient(135deg, #e8f0fe 0%, #c6dafc 100%);
    }}
    .gsc_prf_text {{
      min-width: 0;
      flex: 1 1 auto;
    }}
    .gsc_prf_in {{
      font-size: 22px;
      font-weight: normal;
      margin: 0 0 4px;
      color: #222;
      overflow-wrap: anywhere;
    }}
    .gsc_prf_il {{
      color: #222;
      margin-bottom: 4px;
    }}
    .gsc_prf_int {{
      color: #1a0dab;
      margin-bottom: 8px;
    }}
    .meta {{
      color: #777;
      margin: 2px 0;
      font-size: 12px;
      overflow-wrap: anywhere;
    }}
    .gsc_bdy {{
      display: flex;
      flex-wrap: wrap;
      gap: 20px;
      align-items: flex-start;
    }}
    .gsc_main {{
      flex: 1 1 320px;
      min-width: 0;
      order: 1;
    }}
    .gsc_rsb {{
      flex: 0 1 220px;
      width: 220px;
      max-width: 100%;
      order: 2;
    }}
    .gsc_a_scroll {{
      width: 100%;
      overflow-x: auto;
      -webkit-overflow-scrolling: touch;
    }}
    .gsc_a_t {{
      width: 100%;
      min-width: 280px;
      border-collapse: collapse;
      table-layout: fixed;
    }}
    .gsc_a_t thead th {{
      text-align: left;
      color: #777;
      font-weight: normal;
      font-size: 12px;
      padding: 0 6px 8px 0;
      border-bottom: 1px solid #e5e5e5;
    }}
    .gsc_a_t thead th.cites {{
      width: 64px;
      text-align: right;
    }}
    .gsc_a_t thead th.year {{
      width: 48px;
      text-align: right;
    }}
    .gsc_a_tr td {{
      vertical-align: top;
      padding: 10px 6px 10px 0;
      border-bottom: 1px solid #f1f1f1;
    }}
    .gsc_a_t .gsc_a_t {{
      width: auto;
    }}
    td.gsc_a_t {{
      width: auto;
    }}
    .gsc_a_at {{
      font-size: 15px;
      line-height: 1.3;
      display: inline;
      margin-bottom: 2px;
    }}
    .gsc_a_c {{
      text-align: right;
      color: #1a0dab;
      white-space: nowrap;
      font-size: 13px;
    }}
    .gsc_a_y {{
      text-align: right;
      color: #222;
      white-space: nowrap;
      font-size: 13px;
    }}
    .gsc_rsb_st {{
      width: 100%;
      border-collapse: collapse;
      margin-bottom: 16px;
    }}
    .gsc_rsb_st th,
    .gsc_rsb_st td {{
      padding: 4px 8px;
      text-align: right;
      border-bottom: 1px solid #e5e5e5;
    }}
    .gsc_rsb_st th:first-child,
    .gsc_rsb_st td.label {{
      text-align: left;
      color: #777;
      font-weight: normal;
    }}
    .gsc_rsb_st td.value {{
      color: #1a0dab;
      font-weight: bold;
    }}
    .gsc_rsb_h {{
      font-size: 16px;
      margin: 0 0 8px;
      color: #222;
    }}
    .gsc_rsb_cit {{
      margin-top: 4px;
    }}
    .gsc_rsb_cit_title {{
      color: #777;
      font-size: 12px;
      margin-bottom: 4px;
    }}
    .gsc_rsb_cit svg {{
      display: block;
      width: 100%;
      height: auto;
      max-width: 280px;
      overflow: visible;
    }}
    .gsc_bar {{
      fill: #777;
    }}
    .gsc_bar:hover {{
      fill: #555;
    }}
    .gsc_bar_label {{
      fill: #777;
      font-size: 10px;
      font-family: Arial, Helvetica, sans-serif;
    }}
    .gsc_rsb_cit_note,
    .gsc_rsb_cit_empty {{
      color: #777;
      font-size: 11px;
      line-height: 1.35;
      margin-top: 6px;
    }}
    .footer-note {{
      margin-top: 20px;
      color: #777;
      font-size: 12px;
      border-top: 1px solid #e5e5e5;
      padding-top: 10px;
    }}
    @media (max-width: 720px) {{
      .gsc_wrap {{
        padding: 12px 10px 20px;
      }}
      .gsc_bdy {{
        flex-direction: column;
        gap: 16px;
      }}
      .gsc_rsb {{
        width: 100%;
        flex: 1 1 auto;
        order: 1;
      }}
      .gsc_main {{
        order: 2;
        flex: 1 1 auto;
      }}
      .gsc_rsb_cit svg {{
        max-width: 100%;
      }}
      .gsc_prf_in {{
        font-size: 20px;
      }}
      .gsc_a_at {{
        font-size: 14px;
      }}
    }}
    @media (max-width: 480px) {{
      .gsc_prf_w {{
        gap: 12px;
      }}
      .gsc_prf_pho {{
        width: 72px;
        height: 72px;
        flex: 0 0 72px;
      }}
      .gsc_prf_pho_fallback {{
        font-size: 28px;
      }}
      .gsc_a_t thead th.cites {{
        width: 52px;
      }}
      .gsc_a_t thead th.year {{
        width: 40px;
      }}
      .gsc_a_tr td {{
        padding: 8px 4px 8px 0;
      }}
      .gsc_a_at {{
        font-size: 13px;
      }}
      .gs_gray {{
        font-size: 12px;
      }}
    }}
  </style>
</head>
<body>
  <div class="gsc_wrap">
    <div class="gsc_prf_w">
      {photo_html}
      <div class="gsc_prf_text">
        <h1 class="gsc_prf_in">{html.escape(SCHOLAR_PROFILE_NAME)}</h1>
        <div class="gsc_prf_il">{html.escape(SCHOLAR_PROFILE_AFFILIATION)}</div>
        <div class="gsc_prf_int">{html.escape(SCHOLAR_PROFILE_INTERESTS)}</div>
        <p class="meta">Search: {html.escape(stats.query)}</p>
        <p class="meta">Updated: {html.escape(generated)}</p>
        <p class="meta">Papers listed: {paper_count} (all matches)</p>
        {scholar_meta}
        {scanned_meta}
      </div>
    </div>

    <div class="gsc_bdy">
      <div class="gsc_main">
        <div class="gsc_a_scroll">
          <table class="gsc_a_t">
            <thead>
              <tr>
                <th>Title</th>
                <th class="cites">Cited by</th>
                <th class="year">Year</th>
              </tr>
            </thead>
            <tbody>
{article_rows}
            </tbody>
          </table>
        </div>
      </div>

      <aside class="gsc_rsb">
        <h2 class="gsc_rsb_h">Cited by</h2>
        <table class="gsc_rsb_st">
          <thead>
            <tr>
              <th></th>
              <th>All</th>
            </tr>
          </thead>
          <tbody>
            <tr>
              <td class="label">Citations</td>
              <td class="value">{format_count(stats.total_citations)}</td>
            </tr>
            <tr>
              <td class="label">h-index</td>
              <td class="value">{stats.h_index}</td>
            </tr>
            <tr>
              <td class="label">i10-index</td>
              <td class="value">{stats.i10_index}</td>
            </tr>
          </tbody>
        </table>
        {citations_chart}
      </aside>
    </div>

    <p class="footer-note">
      Styled summary of all {paper_count} papers from {html.escape(source_note)}.
      Metrics: {html.escape(format_h_index_summary(stats.h_index))};
      {html.escape(format_i10_index_summary(stats.i10_index))}.
      Mobile layout stacks metrics above the paper list for Google Sites embeds.
    </p>
  </div>
</body>
</html>
"""


def write_scholar_profile_html(
    path: Path,
    stats: ImpactStats,
    cfg: RunConfig,
    scholar_total: int | None,
    scholar_scanned: int | None = None,
    *,
    json_source: Path | None = None,
) -> None:
    path.write_text(
        format_scholar_profile_html(
            stats,
            cfg,
            scholar_total,
            scholar_scanned,
            json_source=json_source.name if json_source else None,
        ),
        encoding="utf-8",
    )
    log_progress(f"Wrote {path}")


def write_results_md(
    md_out: Path,
    stats: ImpactStats,
    cfg: RunConfig,
    scholar_total: int | None,
    scholar_scanned: int | None = None,
    *,
    partial: bool = False,
    note: str = "",
) -> None:
    md_out.write_text(
        format_results_md(
            stats,
            cfg,
            scholar_total,
            scholar_scanned,
            partial=partial,
            note=note,
        ),
        encoding="utf-8",
    )
    log_progress(f"Wrote {md_out}")


def write_results_html(
    html_out: Path,
    stats: ImpactStats,
    cfg: RunConfig,
    scholar_total: int | None,
    scholar_scanned: int | None = None,
    *,
    partial: bool = False,
    note: str = "",
) -> None:
    html_out.write_text(
        format_results_html(
            stats,
            cfg,
            scholar_total,
            scholar_scanned,
            partial=partial,
            note=note,
        ),
        encoding="utf-8",
    )
    log_progress(f"Wrote {html_out}")


def write_results(
    json_out: Path,
    md_out: Path,
    html_out: Path,
    stats: ImpactStats,
    cfg: RunConfig,
    scholar_total: int | None,
    scholar_scanned: int | None = None,
    *,
    partial: bool = False,
    note: str = "",
    scholar_profile_out: Path | None = None,
) -> None:
    payload = {
        "mode": cfg.mode,
        "query": stats.query,
        "search_url": cfg.search_url,
        "scholar_total_estimate": scholar_total,
        "scholar_scanned": scholar_scanned,
        "total_results": stats.total_results,
        "total_citations": stats.total_citations,
        "h_index": stats.h_index,
        "i10_index": stats.i10_index,
        "min_citations": cfg.min_citations,
        "papers": [asdict(p) for p in stats.papers],
    }
    json_out.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    log_progress(f"Wrote {json_out}")
    write_results_md(
        md_out,
        stats,
        cfg,
        scholar_total,
        scholar_scanned,
        partial=partial,
        note=note,
    )
    write_results_html(
        html_out,
        stats,
        cfg,
        scholar_total,
        scholar_scanned,
        partial=partial,
        note=note,
    )
    if scholar_profile_out is not None:
        write_scholar_profile_html(
            scholar_profile_out,
            stats,
            cfg,
            scholar_total,
            scholar_scanned,
            json_source=json_out,
        )


def print_summary(
    stats: ImpactStats,
    cfg: RunConfig,
    *,
    scholar_scanned: int | None = None,
    partial: bool = False,
    note: str = "interrupted",
) -> None:
    print()
    title = (
        "Telluride Workshop Acknowledgements"
        if cfg.mode == "acknowledgements"
        else "Telluride Neuromorphic — Google Scholar Impact"
    )
    if partial:
        title += f" (partial — {note})"
    print(title)
    print("=" * 48)
    print(f"Query:             {stats.query}")
    if scholar_scanned is not None:
        print(f"Scholar scanned:   {scholar_scanned}")
    print(f"Papers matched:    {stats.total_results}")
    print(f"Total citations:   {stats.total_citations}")
    print(f"h-index:           {stats.h_index}")
    print(f"i10-index:         {stats.i10_index}")
    print()
    print(f"Top {TOP_PAPERS} papers by citations:")
    top = sorted(stats.papers, key=lambda p: p.citations, reverse=True)[:TOP_PAPERS]
    for i, paper in enumerate(top, start=1):
        year = paper.year or "?"
        print(f"  {i:2d}. [{paper.citations:4d} cites, {year}] {paper.title}")
        if paper.acknowledgement_match:
            print(f"      match: {paper.acknowledgement_match}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--mode",
        choices=("impact", "acknowledgements"),
        default="impact",
        help="impact: citation metrics for telluride neuromorphic papers; "
        "acknowledgements: scan Telluride/neuromorphic/workshop Scholar hits and keep proximity matches",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=2.0,
        help="Seconds to wait between page fetches (default: 2.0)",
    )
    parser.add_argument(
        "--json-out",
        type=Path,
        default=None,
        help="Path to write full JSON results",
    )
    parser.add_argument(
        "--md-out",
        type=Path,
        default=None,
        help="Path to write formatted Markdown for Google Sites",
    )
    parser.add_argument(
        "--html-out",
        type=Path,
        default=None,
        help="Path to write formatted HTML for Google Sites embed",
    )
    parser.add_argument(
        "--max-papers",
        type=int,
        default=None,
        metavar="N",
        help="impact: stop after N papers; acknowledgements: stop after N matches; "
        "fill-authors-only: fill at most N papers",
    )
    parser.add_argument(
        "--max-scan",
        type=int,
        default=None,
        metavar="N",
        help="acknowledgements mode only: stop after scanning N Scholar hits",
    )
    parser.add_argument(
        "--min-citations",
        type=int,
        default=DEFAULT_MIN_CITATIONS,
        metavar="N",
        help="drop papers with fewer than N citations (default: 2; use 0 to disable)",
    )
    parser.add_argument(
        "--checkpoint",
        type=Path,
        default=None,
        help="Path for periodic progress saves",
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
    parser.add_argument(
        "--scraperapi-key",
        default=None,
        metavar="KEY",
        help=f"ScraperAPI key (or set {SCRAPERAPI_ENV_VAR} in the environment)",
    )
    parser.add_argument(
        "--scraperapi-country",
        default="",
        metavar="CC",
        help="ScraperAPI country_code (default: none; use ch for Swiss egress if supported)",
    )
    parser.add_argument(
        "--scholar-host",
        default="scholar.google.ch",
        metavar="HOST",
        help="Google Scholar host to query (default: scholar.google.ch)",
    )
    parser.add_argument(
        "--fill-authors",
        action="store_true",
        help="Fetch full author lists from Scholar BibTeX during crawl (1 extra request per paper)",
    )
    parser.add_argument(
        "--fill-authors-only",
        action="store_true",
        help="Only fill authors for papers already in --checkpoint or --json-out; skip search crawl",
    )
    parser.add_argument(
        "--force-refill-authors",
        action="store_true",
        help="With --fill-authors-only, re-fill every paper (fixes prior bad author matches)",
    )
    parser.add_argument(
        "--import-scholar-html",
        type=Path,
        metavar="DIR",
        help="Import papers from saved Scholar HTML pages in DIR (no network)",
    )
    parser.add_argument(
        "--export-only",
        action="store_true",
        help="Rewrite MD/HTML from --json-out without fetching (no web lookups)",
    )
    parser.add_argument(
        "--scholar-profile-out",
        type=Path,
        default=Path("scholar-profile.html"),
        metavar="PATH",
        help="Write Google Scholar-style profile HTML (default: scholar-profile.html)",
    )
    parser.add_argument(
        "--no-scholar-profile",
        action="store_true",
        help="Skip scholar-profile.html generation",
    )
    parser.add_argument(
        "--supplemental",
        type=Path,
        default=DEFAULT_SUPPLEMENTAL_PAPERS,
        metavar="PATH",
        help=(
            "Acknowledgements mode: merge papers from this list that miss Scholar "
            f"proximity search (default: {DEFAULT_SUPPLEMENTAL_PAPERS})"
        ),
    )
    parser.add_argument(
        "--no-supplemental",
        action="store_true",
        help="Acknowledgements mode: do not merge missing-from-search-papers.txt",
    )
    args = parser.parse_args(argv)

    scraperapi_key = args.scraperapi_key or os.environ.get(SCRAPERAPI_ENV_VAR)
    scraperapi_country = args.scraperapi_country or None

    cfg = RunConfig.acknowledgements() if args.mode == "acknowledgements" else RunConfig.impact()
    cfg = replace(cfg, min_citations=args.min_citations)
    if args.checkpoint is None:
        args.checkpoint = cfg.default_checkpoint
    if args.json_out is None:
        args.json_out = cfg.default_json_out
    if args.md_out is None:
        args.md_out = cfg.default_md_out
    if args.html_out is None:
        args.html_out = cfg.default_html_out

    raw_papers: list[dict] = []
    start_at = 0
    scholar_total_hint: int | None = None
    scholar_scanned_hint = 0
    checkpoint_complete = False
    scholar_host = normalize_scholar_host(args.scholar_host)
    scholar_profile_out = None if args.no_scholar_profile else args.scholar_profile_out
    supplemental_path = None if args.no_supplemental else args.supplemental

    if args.import_scholar_html:
        if not args.import_scholar_html.is_dir():
            print(f"Not a directory: {args.import_scholar_html}", file=sys.stderr)
            return 1
        try:
            raw_papers, scholar_total_hint, scholar_scanned_hint = import_scholar_html_pages(
                args.import_scholar_html,
                cfg,
            )
            raw_papers = apply_supplemental_papers(raw_papers, cfg, supplemental_path)
        except ValueError as exc:
            print(exc, file=sys.stderr)
            return 1
        stats = build_stats(raw_papers, cfg)
        write_results(
            args.json_out,
            args.md_out,
            args.html_out,
            stats,
            cfg,
            scholar_total_hint,
            scholar_scanned_hint,
            scholar_profile_out=scholar_profile_out,
        )
        write_checkpoint(
            args.checkpoint,
            raw_papers,
            cfg,
            complete=True,
            scholar_total=scholar_total_hint,
            scholar_scanned=scholar_scanned_hint,
        )
        print_summary(stats, cfg, scholar_scanned=scholar_scanned_hint)
        return 0

    if args.export_only:
        if not args.json_out.exists():
            print(f"No papers to export. Ensure {args.json_out} exists.", file=sys.stderr)
            return 1
        try:
            _, _, _, cfg = load_stats_from_json(args.json_out, cfg)
            raw_papers, scholar_total_hint, scholar_scanned_hint = load_papers_from_json(
                args.json_out,
                cfg,
            )
            raw_papers = apply_supplemental_papers(raw_papers, cfg, supplemental_path)
        except ValueError as exc:
            print(exc, file=sys.stderr)
            return 1
        stats = build_stats(raw_papers, cfg)
        write_results(
            args.json_out,
            args.md_out,
            args.html_out,
            stats,
            cfg,
            scholar_total_hint,
            scholar_scanned_hint,
            scholar_profile_out=scholar_profile_out,
        )
        print_summary(stats, cfg, scholar_scanned=scholar_scanned_hint)
        return 0

    if args.fill_authors_only:
        if args.resume and args.checkpoint.exists():
            raw_papers, scholar_total_hint, checkpoint_complete, scholar_scanned_hint = load_checkpoint(
                args.checkpoint,
                cfg,
            )
        elif args.json_out.exists():
            raw_papers, scholar_total_hint, scholar_scanned_hint = load_papers_from_json(
                args.json_out,
                cfg,
            )
        else:
            print(
                f"No papers to update. Use --resume with {args.checkpoint} or ensure "
                f"{args.json_out} exists.",
                file=sys.stderr,
            )
            return 1

        log_progress(f"Using Scholar host: {scholar_host}")
        if scraperapi_key:
            country_note = scraperapi_country or "default"
            log_progress(f"Using ScraperAPI (country_code={country_note})")
        try:
            raw_papers, interrupted = fill_authors_in_papers(
                raw_papers,
                cfg,
                delay=args.delay,
                checkpoint_path=args.checkpoint,
                scholar_total=scholar_total_hint,
                scholar_scanned=scholar_scanned_hint,
                timeout=args.timeout,
                use_free_proxy=args.use_free_proxy,
                scholar_host=scholar_host,
                scraperapi_key=scraperapi_key,
                scraperapi_country=scraperapi_country,
                force_refill=args.force_refill_authors,
                max_papers=args.max_papers,
            )
        except MaxTriesExceededException as exc:
            log_progress(f"Error: {exc}")
            return 1

        raw_papers = apply_supplemental_papers(raw_papers, cfg, supplemental_path)
        stats = build_stats(raw_papers, cfg)
        write_results(
            args.json_out,
            args.md_out,
            args.html_out,
            stats,
            cfg,
            scholar_total_hint,
            scholar_scanned_hint,
            partial=interrupted,
            note="author fill interrupted" if interrupted else "",
            scholar_profile_out=scholar_profile_out,
        )
        write_checkpoint(
            args.checkpoint,
            raw_papers,
            cfg,
            complete=not interrupted,
            scholar_total=scholar_total_hint,
            scholar_scanned=scholar_scanned_hint,
        )
        print_summary(
            stats,
            cfg,
            scholar_scanned=scholar_scanned_hint,
            partial=interrupted,
            note="author fill interrupted" if interrupted else "",
        )
        return 0

    if not args.resume and args.checkpoint.exists():
        try:
            existing_checkpoint = json.loads(args.checkpoint.read_text(encoding="utf-8"))
            existing_count = len(existing_checkpoint.get("papers", []))
            if existing_count:
                print(
                    f"Warning: {args.checkpoint} already has {existing_count} papers. "
                    "A fresh crawl will overwrite it. Use --resume to continue, or "
                    f"back up/remove {args.checkpoint} first.",
                    file=sys.stderr,
                )
        except (OSError, json.JSONDecodeError):
            pass

    if args.resume and args.checkpoint.exists():
        raw_papers, scholar_total_hint, checkpoint_complete, scholar_scanned_hint = load_checkpoint(
            args.checkpoint,
            cfg,
        )
        start_at = scholar_scanned_hint
        if args.max_papers is not None:
            args.max_papers = max(0, args.max_papers - len(raw_papers))
            if args.max_papers == 0:
                log_progress("Checkpoint already satisfies --max-papers.")
                raw_papers = apply_supplemental_papers(raw_papers, cfg, supplemental_path)
                stats = build_stats(raw_papers, cfg)
                write_results(
                    args.json_out,
                    args.md_out,
                    args.html_out,
                    stats,
                    cfg,
                    scholar_total_hint,
                    scholar_scanned_hint,
                    scholar_profile_out=scholar_profile_out,
                )
                print_summary(stats, cfg, scholar_scanned=scholar_scanned_hint)
                return 0
        if checkpoint_complete and raw_papers and not args.fill_authors:
            log_progress("Checkpoint is complete; skipping fetch.")
            raw_papers = apply_supplemental_papers(raw_papers, cfg, supplemental_path)
            stats = build_stats(raw_papers, cfg)
            write_results(
                args.json_out,
                args.md_out,
                args.html_out,
                stats,
                cfg,
                scholar_total_hint,
                scholar_scanned_hint,
                scholar_profile_out=scholar_profile_out,
            )
            print_summary(stats, cfg, scholar_scanned=scholar_scanned_hint)
            return 0

    log_progress(f"Using Scholar host: {scholar_host}")
    if scraperapi_key:
        country_note = scraperapi_country or "default"
        log_progress(f"Using ScraperAPI (country_code={country_note})")
    log_progress(f"Searching Google Scholar for {cfg.query} ...")
    if start_at:
        log_progress(f"Skipping first {start_at} Scholar results.")
    try:
        fetched, interrupted, scholar_total, scholar_scanned = fetch_all_papers(
            cfg,
            delay=args.delay,
            max_papers=args.max_papers,
            start_at=start_at,
            existing_papers=raw_papers,
            checkpoint_path=args.checkpoint,
            timeout=args.timeout,
            use_free_proxy=args.use_free_proxy,
            scholar_host=scholar_host,
            scraperapi_key=scraperapi_key,
            scraperapi_country=scraperapi_country,
            retries=args.retries,
            retry_wait=args.retry_wait,
            scholar_total_hint=scholar_total_hint,
            scholar_scanned_hint=scholar_scanned_hint,
            max_scan=args.max_scan,
            fill_authors=args.fill_authors,
        )
    except MaxTriesExceededException as exc:
        log_progress(f"Error: {exc}")
        print(
            "Google Scholar is blocking requests from this network. "
            "Wait 30-60 minutes, try a different network/VPN, use "
            f"--scraperapi-key or ${SCRAPERAPI_ENV_VAR}, or retry with "
            "--use-free-proxy after uv sync.",
            file=sys.stderr,
        )
        if raw_papers:
            raw_papers = apply_supplemental_papers(raw_papers, cfg, supplemental_path)
            stats = build_stats(raw_papers, cfg)
            write_results(
                args.json_out,
                args.md_out,
                args.html_out,
                stats,
                cfg,
                scholar_total_hint,
                scholar_scanned_hint,
                partial=True,
                note="fetch failed; showing checkpoint",
                scholar_profile_out=scholar_profile_out,
            )
            print_summary(
                stats,
                cfg,
                scholar_scanned=scholar_scanned_hint,
                partial=True,
                note="fetch failed; showing checkpoint",
            )
            return 1
        return 1
    raw_papers.extend(fetched)
    raw_papers = apply_supplemental_papers(raw_papers, cfg, supplemental_path)
    stats = build_stats(raw_papers, cfg)
    scholar_total = scholar_total or scholar_total_hint

    if not raw_papers and scholar_scanned <= scholar_scanned_hint:
        print(
            "No papers fetched. Scholar may be rate-limiting this IP. "
            f"Retry with --scraperapi-key or ${SCRAPERAPI_ENV_VAR}, increase "
            "--delay, or use --use-free-proxy.",
            file=sys.stderr,
        )
        return 1
    if not raw_papers and cfg.mode == "acknowledgements":
        log_progress("No acknowledgement matches found in scanned Scholar hits.")

    if interrupted:
        write_results(
            args.json_out,
            args.md_out,
            args.html_out,
            stats,
            cfg,
            scholar_total,
            scholar_scanned,
            partial=True,
            note="interrupted before fetch completed",
            scholar_profile_out=scholar_profile_out,
        )
    else:
        write_results(
            args.json_out,
            args.md_out,
            args.html_out,
            stats,
            cfg,
            scholar_total,
            scholar_scanned,
            scholar_profile_out=scholar_profile_out,
        )
    if interrupted:
        write_checkpoint(
            args.checkpoint,
            raw_papers,
            cfg,
            complete=False,
            scholar_total=scholar_total,
            scholar_scanned=scholar_scanned,
        )
        log_progress(f"Wrote partial checkpoint {args.checkpoint}")
        print_summary(stats, cfg, scholar_scanned=scholar_scanned, partial=True)
        return 130

    write_checkpoint(
        args.checkpoint,
        raw_papers,
        cfg,
        complete=not interrupted and (
            scholar_total is None or scholar_scanned >= scholar_total
        ),
        scholar_total=scholar_total,
        scholar_scanned=scholar_scanned,
    )
    log_progress(f"Wrote final checkpoint {args.checkpoint}")

    print_summary(stats, cfg, scholar_scanned=scholar_scanned)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
