#!/usr/bin/env python3
"""
Find R. Teague's new arXiv papers and add them to his SciX (ADS) libraries.

Requires:
    pip install requests
    export ADS_API_TOKEN=...   (must belong to the account that owns both libraries)

Usage:
    python3 sync_scix_libraries.py              # add any new papers
    python3 sync_scix_libraries.py --dry-run    # report what would be added, change nothing
    python3 sync_scix_libraries.py --days 60    # look further back on arXiv

What it does, in order:
  1. Queries the arXiv API for astro-ph papers submitted in the last
     LOOKBACK_DAYS days with an author whose surname is "Teague" and whose
     given name starts with "R" (so "Teague R. Henry" and "E. T. H. Teague"
     are excluded).
  2. Drops any already in the all-papers library (matched by arXiv id against
     the ADS `identifier` field, so a preprint that has since become a journal
     bibcode still counts as present) or listed in ARXIV_IGNORE.
  3. Resolves each remaining arXiv id to an ADS bibcode. ADS usually ingests
     new arXiv papers within a day; a paper it hasn't ingested yet is skipped
     and picked up on a later run (the lookback window covers that).
  4. Adds them to ALL_PAPERS_LIBRARY_ID.
  5. Files the recent papers (those from step 1 now in the all-papers library,
     whether added today or earlier) into each library in SUBSET_LIBRARIES
     whose rule they match -- first-authored by R. Teague, not first-authored,
     or "exoALMA" in the title. Only papers inside the arXiv lookback window
     are considered, so older papers you chose to leave out of a subset library
     stay out; re-checking the whole window (not just today's additions) means
     a run that died between steps 4 and 5 is repaired the next day. Nothing is
     ever removed.

When run inside GitHub Actions it writes `added=<n>` to $GITHUB_OUTPUT (n =
papers newly added to the all-papers library) so the workflow can decide
whether to regenerate the CV.

Removing a paper: if you delete a paper from the all-papers library on
purpose, add its arXiv id to ARXIV_IGNORE, otherwise it will be re-added while
it is still inside the lookback window.

Preprint -> journal bibcodes: when a paper is published, ADS merges its arXiv
bibcode into the journal one and biblib updates library entries to the
canonical bibcode on read, so no handling is needed here.
"""
import argparse
import datetime
import os
import re
import sys
import time
import xml.etree.ElementTree as ET

import requests

from update_bibliography import (
    ADS_API,
    DEFAULT_LIBRARY_ID,
    chunked,
    die,
    fetch_library_bibcodes,
    fetch_metadata,
    get_token,
    is_self_first_author,
)

ALL_PAPERS_LIBRARY_ID = DEFAULT_LIBRARY_ID  # the library the CV is built from


def is_exoalma(rec):
    return any("exoalma" in t.lower() for t in rec.get("title") or [])


# (description, library id, rule) -- each library is kept a superset of the
# all-papers library's papers matching its rule.
SUBSET_LIBRARIES = [
    ("first-author", "7Xkn3lxKTJKnWhj-rUcQcQ", is_self_first_author),
    ("not-first-author", "cy-zxSguSI66pU2EHucpzQ", lambda r: not is_self_first_author(r)),
    ("exoALMA", "ThiPezBnTuyFcRp_PniTDw", is_exoalma),
]
LOOKBACK_DAYS = 14
ARXIV_IGNORE = {  # arXiv ids (no version suffix) never to add
    "2612.13800",  # IM Lup spiral-rotation comment: not expected to be published
}

ARXIV_API = "https://export.arxiv.org/api/query"
ATOM = "{http://www.w3.org/2005/Atom}"
ARXIV_PAGE = 100


def log(msg):
    print(msg, file=sys.stderr)


def is_self(name):
    """'Richard Teague', 'R. Teague', 'R Teague' -> True; 'Teague R. Henry' -> False."""
    parts = name.replace(".", " ").split()
    return len(parts) >= 2 and parts[-1].lower() == "teague" and parts[0][:1].upper() == "R"


def strip_version(arxiv_id):
    return re.sub(r"v\d+$", "", arxiv_id)


def fetch_recent_arxiv(days):
    """arXiv ids of astro-ph papers by R. Teague submitted in the last `days` days."""
    cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=days)
    found = {}
    start = 0
    while True:
        resp = requests.get(
            ARXIV_API,
            params={
                "search_query": "au:Teague AND cat:astro-ph*",
                "sortBy": "submittedDate",
                "sortOrder": "descending",
                "start": start,
                "max_results": ARXIV_PAGE,
            },
            headers={"User-Agent": "cv-bibliography-sync/1.0"},
            timeout=60,
        )
        if resp.status_code != 200:
            die(f"arXiv query failed: {resp.status_code} {resp.text[:200]}")
        entries = ET.fromstring(resp.content).findall(f"{ATOM}entry")
        if not entries:
            break
        reached_cutoff = False
        for e in entries:
            published = datetime.datetime.fromisoformat(e.find(f"{ATOM}published").text.replace("Z", "+00:00"))
            if published < cutoff:
                reached_cutoff = True
                break
            authors = [a.find(f"{ATOM}name").text for a in e.findall(f"{ATOM}author")]
            if any(is_self(a) for a in authors):
                arxiv_id = strip_version(e.find(f"{ATOM}id").text.rsplit("/abs/", 1)[-1])
                found[arxiv_id] = " ".join(e.find(f"{ATOM}title").text.split())
        if reached_cutoff or len(entries) < ARXIV_PAGE:
            break
        start += ARXIV_PAGE
        time.sleep(3)  # arXiv API etiquette
    return found


def arxiv_ids_of(records):
    ids = set()
    for rec in records:
        for ident in rec.get("identifier") or []:
            m = re.match(r"(?i)arxiv:(.+)$", ident)
            if m:
                ids.add(strip_version(m.group(1)))
    return ids


def resolve_bibcodes(session, arxiv_ids):
    """{arxiv_id: bibcode} for the ids ADS has ingested."""
    resolved = {}
    for chunk in chunked(sorted(arxiv_ids), 50):
        query = " OR ".join(f'identifier:"arXiv:{a}"' for a in chunk)
        resp = session.get(
            f"{ADS_API}/search/query",
            params={"q": query, "fl": "bibcode,identifier", "rows": len(chunk) * 2},
            timeout=30,
        )
        if resp.status_code != 200:
            die(f"ADS search failed: {resp.status_code} {resp.text}")
        for doc in resp.json()["response"]["docs"]:
            for a in arxiv_ids_of([doc]) & set(chunk):
                resolved[a] = doc["bibcode"]
    return resolved


def add_to_library(session, library_id, bibcodes):
    resp = session.post(
        f"{ADS_API}/biblib/documents/{library_id}",
        json={"bibcode": sorted(bibcodes), "action": "add"},
        timeout=30,
    )
    if resp.status_code != 200:
        die(f"failed to add to library {library_id}: {resp.status_code} {resp.text}")
    return resp.json().get("number_added", 0)


def set_output(key, value):
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a") as f:
            f.write(f"{key}={value}\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true", help="report what would change, don't modify libraries")
    parser.add_argument("--days", type=int, default=LOOKBACK_DAYS, help="arXiv lookback window in days")
    args = parser.parse_args()

    session = requests.Session()
    session.headers.update({"Authorization": f"Bearer {get_token()}"})

    log(f"Searching arXiv for papers from the last {args.days} days...")
    recent = fetch_recent_arxiv(args.days)
    log(f"  {len(recent)} found")

    log("Fetching the all-papers library...")
    records = fetch_metadata(session, fetch_library_bibcodes(session, ALL_PAPERS_LIBRARY_ID))
    present = arxiv_ids_of(records)
    missing = {a: t for a, t in recent.items() if a not in present and a not in ARXIV_IGNORE}

    resolved = resolve_bibcodes(session, missing) if missing else {}
    for a, title in sorted(missing.items()):
        status = resolved.get(a) or "not in ADS yet, will retry on a later run"
        log(f"  new: arXiv:{a} [{status}] {title}")

    added = 0
    if resolved:
        if args.dry_run:
            log(f"[dry run] would add {len(resolved)} paper(s) to the all-papers library")
            records += fetch_metadata(session, list(resolved.values()))  # so the subset-library report includes them
        else:
            added = add_to_library(session, ALL_PAPERS_LIBRARY_ID, resolved.values())
            log(f"Added {added} paper(s) to the all-papers library")
            records = fetch_metadata(session, fetch_library_bibcodes(session, ALL_PAPERS_LIBRARY_ID))
    else:
        log("No new papers for the all-papers library")

    recent_ids = set(recent) - ARXIV_IGNORE
    recent_records = [r for r in records if arxiv_ids_of([r]) & recent_ids]
    for name, library_id, rule in SUBSET_LIBRARIES:
        log(f"Checking the {name} library...")
        wanted = {r["bibcode"] for r in recent_records if rule(r)}
        to_add = wanted - set(fetch_library_bibcodes(session, library_id)) if wanted else set()
        if not to_add:
            log(f"  nothing to add ({len(wanted)} recent matching paper(s) already there)")
        elif args.dry_run:
            log(f"  [dry run] would add {len(to_add)} paper(s): {', '.join(sorted(to_add))}")
        else:
            n = add_to_library(session, library_id, to_add)
            log(f"  added {n} paper(s)")

    set_output("added", added)


if __name__ == "__main__":
    main()
