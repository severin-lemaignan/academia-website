#!/usr/bin/env python3
"""
Scrape Google Scholar citation counts and merge them into publications.json.

For each publication, adds/updates:

    "gscholar_citations": {"citations": 123, "last_checked": "<iso date>"}

Entries whose `last_checked` is fresher than --max-age-days (default 7) are
skipped, so the script is safe to re-run frequently.

Usage:
    python3 update_gscholar_citations.py
    python3 update_gscholar_citations.py --force            # ignore freshness
    python3 update_gscholar_citations.py --dry-run          # don't write json
    python3 update_gscholar_citations.py --user-id XXXXXXX  # different profile

Requests are throttled (5–15s between page fetches) to avoid being banned.
"""

import argparse
import datetime as dt
import json
import os
import random
import re
import sys
import time
import unicodedata
from difflib import SequenceMatcher

import requests
from bs4 import BeautifulSoup

PUBLICATIONS_JSON = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "static", "publications.json"
)

DEFAULT_USER_ID = "-CUOP2gAAAAJ"
PAGE_SIZE = 100  # Google Scholar's per-page maximum
SCHOLAR_URL = "https://scholar.google.com/citations"

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

# Minimum normalized-title similarity to accept a match.
MATCH_THRESHOLD = 0.85


def normalize_title(title: str) -> str:
    """Normalize a title for comparison: lowercase, ascii, alphanumerics only."""
    title = unicodedata.normalize("NFKD", title)
    title = title.encode("ascii", "ignore").decode("ascii")
    title = title.lower()
    title = re.sub(r"[^a-z0-9]+", " ", title)
    return title.strip()


def fetch_page(session: requests.Session, user_id: str, cstart: int) -> str:
    params = {
        "hl": "en",
        "user": user_id,
        "cstart": cstart,
        "pagesize": PAGE_SIZE,
    }
    resp = session.get(SCHOLAR_URL, params=params, timeout=30)
    if resp.status_code == 429 or "unusual traffic" in resp.text.lower():
        raise RuntimeError(
            f"Google Scholar rate-limited the request (status={resp.status_code}). "
            "Wait a while before trying again."
        )
    resp.raise_for_status()
    return resp.text


def parse_page(html: str) -> list[dict]:
    """Return a list of {title, citations} dicts for the rows on a profile page."""
    soup = BeautifulSoup(html, "html.parser")
    rows = soup.select("tr.gsc_a_tr")
    out = []
    for row in rows:
        title_a = row.select_one("td.gsc_a_t a.gsc_a_at")
        cite_a = row.select_one("td.gsc_a_c a")
        if not title_a:
            continue
        title = title_a.get_text(strip=True)
        cites_text = cite_a.get_text(strip=True) if cite_a else ""
        # Empty string (or "*") means zero citations on the profile listing.
        try:
            citations = int(cites_text)
        except ValueError:
            citations = 0
        out.append({"title": title, "citations": citations})
    return out


def fetch_all_scholar_entries(user_id: str, throttle: tuple[float, float]) -> list[dict]:
    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": USER_AGENT,
            "Accept-Language": "en-US,en;q=0.9",
        }
    )

    entries: list[dict] = []
    cstart = 0
    page = 1
    while True:
        print(f"  Fetching page {page} (cstart={cstart})...", file=sys.stderr)
        html = fetch_page(session, user_id, cstart)
        page_entries = parse_page(html)
        if not page_entries:
            break
        entries.extend(page_entries)
        if len(page_entries) < PAGE_SIZE:
            break
        cstart += PAGE_SIZE
        page += 1
        delay = random.uniform(*throttle)
        print(f"  Sleeping {delay:.1f}s before next page...", file=sys.stderr)
        time.sleep(delay)
    return entries


def match_title(target_norm: str, scholar_index: list[tuple[str, dict]]) -> dict | None:
    """Find the best Scholar entry for `target_norm` (already normalized).

    Handles Google Scholar truncated titles (which end with the actual
    characters, not an ellipsis — they're just cut short) via prefix match,
    and falls back to fuzzy similarity for messier cases.
    """
    # 1. Exact normalized match.
    for s_norm, entry in scholar_index:
        if s_norm == target_norm:
            return entry

    # 2. Prefix match (Scholar truncates long titles).
    best_prefix = None
    best_prefix_len = 0
    for s_norm, entry in scholar_index:
        if not s_norm:
            continue
        # Either side may be the truncated one, but in practice it's Scholar
        # that truncates, so the Scholar title is a prefix of the JSON one.
        if target_norm.startswith(s_norm) and len(s_norm) >= 30:
            if len(s_norm) > best_prefix_len:
                best_prefix_len = len(s_norm)
                best_prefix = entry
    if best_prefix is not None:
        return best_prefix

    # 3. Fuzzy fallback.
    best = None
    best_ratio = 0.0
    for s_norm, entry in scholar_index:
        ratio = SequenceMatcher(None, target_norm, s_norm).ratio()
        if ratio > best_ratio:
            best_ratio = ratio
            best = entry
    if best is not None and best_ratio >= MATCH_THRESHOLD:
        return best
    return None


def is_fresh(entry: dict, max_age_days: int) -> bool:
    info = entry.get("gscholar_citations")
    if not info or "last_checked" not in info:
        return False
    try:
        # fromisoformat accepts "YYYY-MM-DD" as well as full datetimes.
        last = dt.date.fromisoformat(info["last_checked"][:10])
    except ValueError:
        return False
    age = (dt.date.today() - last).days
    return age < max_age_days


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--user-id", default=DEFAULT_USER_ID,
                        help=f"Google Scholar user id (default: {DEFAULT_USER_ID})")
    parser.add_argument("--max-age-days", type=int, default=7,
                        help="Skip publications checked more recently than this (default: 7)")
    parser.add_argument("--force", action="store_true",
                        help="Update every publication regardless of last_checked")
    parser.add_argument("--dry-run", action="store_true",
                        help="Show what would change without writing publications.json")
    parser.add_argument("--throttle-min", type=float, default=5.0,
                        help="Minimum delay (s) between page fetches (default: 5)")
    parser.add_argument("--throttle-max", type=float, default=15.0,
                        help="Maximum delay (s) between page fetches (default: 15)")
    parser.add_argument("--publications", default=PUBLICATIONS_JSON,
                        help=f"Path to publications.json (default: {PUBLICATIONS_JSON})")
    args = parser.parse_args()

    with open(args.publications, "r", encoding="utf-8") as f:
        publications = json.load(f)

    # Decide which entries actually need refreshing — skip the network entirely
    # if everything is fresh.
    pending = [
        p for p in publications
        if args.force or not is_fresh(p, args.max_age_days)
    ]
    if not pending:
        print(f"All {len(publications)} publications are fresh "
              f"(checked within {args.max_age_days} days). Nothing to do.")
        return 0

    print(f"{len(pending)}/{len(publications)} publications need refreshing.",
          file=sys.stderr)
    print(f"Fetching Google Scholar profile for user {args.user_id}...",
          file=sys.stderr)

    try:
        scholar_entries = fetch_all_scholar_entries(
            args.user_id, throttle=(args.throttle_min, args.throttle_max)
        )
    except RuntimeError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1

    print(f"  Got {len(scholar_entries)} entries from Google Scholar.",
          file=sys.stderr)

    scholar_index = [(normalize_title(e["title"]), e) for e in scholar_entries]

    today = dt.date.today().isoformat()
    updated = 0
    unmatched: list[str] = []

    for pub in pending:
        title = pub.get("title", "")
        if not title:
            continue
        match = match_title(normalize_title(title), scholar_index)
        if match is None:
            unmatched.append(title)
            continue
        prev = pub.get("gscholar_citations", {}).get("citations")
        pub["gscholar_citations"] = {
            "citations": match["citations"],
            "last_checked": today,
        }
        if prev != match["citations"]:
            print(f"  {title[:70]:<70}  {prev} -> {match['citations']}")
        updated += 1

    print(f"\nUpdated {updated} publications.")
    if unmatched:
        print(f"\n{len(unmatched)} publication(s) not found on Google Scholar:",
              file=sys.stderr)
        for t in unmatched:
            print(f"  - {t}", file=sys.stderr)

    if args.dry_run:
        print("(dry-run — publications.json not modified)")
        return 0

    with open(args.publications, "w", encoding="utf-8") as f:
        json.dump(publications, f, indent=4, ensure_ascii=False)
        f.write("\n")
    print(f"Wrote {args.publications}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
