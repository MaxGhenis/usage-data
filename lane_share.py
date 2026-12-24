"""Show what including the session folders of lane homes adds to Codex usage.

    python3 lane_share.py

Prints tokens and cost at list prices per month: over all session folders,
without the files under ~/.subfleet/lanes, and the difference. Both sides are
reconciled on their own, so the difference is the effect of including the lane
folders: a parent or a copy in there can change what a file elsewhere counts.
What a session elsewhere holds too is not in the difference.

Usage without a usable date shows as a blank month here. usage.json leaves it
out of its daily rows and totals. The dollar columns are rounded separately, so
they can differ by a cent.

Files that access.py keeps closed are left out of every column, unless the
cache has a result from an earlier scan.

It changes and publishes nothing. It works on a temporary copy of the scan
cache, writes no usage.json and uses no network. Until the refresh has scanned
every file with the current rules, each run does that itself, which takes a
while.
"""

import sqlite3
import tempfile
from collections import defaultdict
from contextlib import closing
from pathlib import Path

import extract
from access import openable


def scan(workers=8):
    """{path: result} for every Codex session file, leaving the cache as it is."""
    files = extract._list_files(extract.CODEX_ROOTS)
    may_open = set(openable(files))
    with tempfile.TemporaryDirectory() as folder:
        cache, extract.CACHE_DB = extract.CACHE_DB, Path(folder) / "scan-cache.sqlite"
        try:
            if cache.exists():
                with (closing(sqlite3.connect(f"file:{cache}?mode=ro", uri=True)) as saved,
                      closing(sqlite3.connect(extract.CACHE_DB)) as copy):
                    saved.backup(copy)
            with closing(extract._cache_conn()) as con:
                return extract._scan_with_cache(
                    con, "codex", files, extract.scan_codex_file, workers,
                    algo=extract.CODEX_SCAN_ALGO, may_open=may_open)
        finally:
            extract.CACHE_DB = cache


def by_month(results):
    """{month: [tokens, cost]} after reconciling these files with each other."""
    daily = extract.DailyUsage()
    extract.aggregate_codex(results, daily, {})
    months = defaultdict(lambda: [0, 0.0])
    for day, origins in daily.items():
        for origin, clients in origins.items():
            for model, vector in clients["codex"].items():
                months[day[:7]][0] += sum(vector)
                months[day[:7]][1] += daily.codex_costs[day][origin][model]
    return months


def lane_share(results):
    """[(month, all folders, without the lanes)], each [tokens, cost]; total last."""
    everything = by_month(results)
    elsewhere = by_month({path: result for path, result in results.items()
                          if extract.LANES not in Path(path).parents})
    rows = [(month, everything[month], elsewhere[month])
            for month in sorted({*everything, *elsewhere})]
    return rows + [("total", *([sum(row[side][i] for row in rows) for i in (0, 1)]
                               for side in (1, 2)))]


def main():
    print(f"{'month':8}{'tokens':>18}{'without lanes':>18}{'only in lanes':>18}"
          f"{'cost':>14}{'without lanes':>15}{'only in lanes':>15}")
    for month, (tokens, cost), (other_tokens, other_cost) in lane_share(scan()):
        print(f"{month:8}{tokens:18,}{other_tokens:18,}{tokens - other_tokens:18,}"
              f"{cost:14,.2f}{other_cost:15,.2f}{cost - other_cost:15,.2f}")


if __name__ == "__main__":
    main()
