"""Upgrade missing Codex files in a scan cache from a read-only v3 snapshot.

Run after a scan with archive support. Only previously recorded, absent
sessions are eligible. The next build compares their counters with all
available parents, including parents discovered after the import.
"""

import argparse
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import extract


def convert_v3(stem, result):
    """Translate the September scanner's evidence, never its derived totals."""
    old = result["meta"]
    thread = old.get("session_id")
    parents = old.get("parent_ids", [])
    # v3 accumulated references from every session_meta in parent_ids. Only
    # the first line supplied ccusage_parent_id. Sorting loses that distinction.
    parent = old.get("ccusage_parent_id")
    stream = []
    for event in result["token_stream"]:
        # The remaining v3 fields are pairs (reasoning, total) for ccusage.
        # Neither is a line ordinal. Both versions use (input, cached, output).
        ts, model, total, last, reset, replay, native = event[:7]
        place = extract.COPIED if replay else extract.OWN if native else extract.OPEN
        stream.append([ts, model, total, last, reset, place, None])
    return {
        "token_stream": stream,
        "meta": {
            "imported_v3": True,
            "source": old.get("source"),
            "originator": old.get("originator"),
            "session_id": thread,
            "created_at": old.get("created_at"),
            "parent_id": parent,
            "parent_ids": parents,
            "continues": bool(parents),
            "begins_with_copy": stream[0][5] == extract.COPIED,
            "identified": bool(thread) and (thread in stem or (
                old.get("ccusage_session_id") == thread and not extract._UUID.search(stem))),
        },
    }


def import_history(source, target):
    """Replace legacy rows in one transaction. Return the number changed."""
    source, target = Path(source).resolve(), Path(target).resolve()
    if source.samefile(target):
        raise ValueError("source and target must be different caches")
    if extract.CODEX_SCAN_ALGO != 5:
        raise RuntimeError("this importer writes version 5 counters")
    # mode=rw requires a pre-existing target. A typo cannot start a new cache.
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as src, \
            closing(sqlite3.connect(target.as_uri() + "?mode=rw", uri=True)) as dst, dst:
        candidates = dst.execute("""
            SELECT path, stem FROM files AS old
            WHERE client='codex' AND present=0 AND algo<5
              AND NOT EXISTS (
                SELECT 1 FROM files AS newer
                WHERE newer.client='codex' AND newer.stem=old.stem
                  AND (newer.present=1 OR newer.algo>=5)
              )
        """).fetchall()
        for path, stem in candidates:
            # A move between homes changes the path. Only use a different
            # path when the stem identifies a single saved stream.
            rows = src.execute("""
                SELECT path, result FROM files
                WHERE client='codex' AND algo=3 AND stem=?
                ORDER BY path=? DESC LIMIT 2
            """, (stem, path)).fetchall()
            if not rows or (len(rows) > 1 and rows[0][0] != path):
                continue
            result = json.loads(rows[0][1])
            if not result.get("token_stream"):
                continue
            converted = convert_v3(stem, result)
            # Force a fresh scan if the original ever returns. v3 didn't
            # save the turn ids or ordinals a v5 scan would recover.
            dst.execute("""
                UPDATE files SET result=?, algo=5, size=-1
                WHERE path=? AND client='codex' AND present=0 AND algo<5
            """, (json.dumps(converted, separators=(",", ":")), path))
        return dst.total_changes


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="September v3 scan cache (read only)")
    parser.add_argument("target", type=Path, help="existing scan cache to update")
    args = parser.parse_args()
    print(f"Imported {import_history(args.source, args.target)} Codex counter streams")


if __name__ == "__main__":
    main()
