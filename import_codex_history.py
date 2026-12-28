"""Bring lost Codex sessions into a scan cache from a read-only v3 snapshot.

Run after a scan with archive support, so that the cache knows every session
that can still be read. Two kinds are imported: sessions whose files are gone
and whose saved result comes from an older scanner, and sessions that only the
snapshot knows, because their files went before this cache ever saw them. The
next build compares their counters with all available parents, including
parents discovered after the import.
"""

import argparse
import json
import sqlite3
from collections import defaultdict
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
    # A reverted thread goes on in <thread>_<file id>, from the earlier file's counter.
    continues = bool(parents) or (bool(thread) and f"{thread}_" in stem)
    stream = []
    for event in result["token_stream"]:
        # The remaining v3 fields are pairs (reasoning, total) for ccusage.
        # Neither is a line ordinal. Both versions use (input, cached, output).
        ts, model, total, last, reset, _replay, native = event[:7]
        # A replay flag is no proof of a copy: a fork without a dated turn has it on its own
        # requests too. Left open, they are compared with the parent's counters.
        place = extract.OWN if native else extract.OPEN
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
            "continues": continues,
            "begins_with_copy": bool(result["token_stream"][0][5]),
            "identified": bool(thread) and (thread in stem or (
                old.get("ccusage_session_id") == thread and not extract._UUID.search(stem))),
        },
    }


def import_history(source, target):
    """Replace legacy rows and add lost sessions in one transaction. Return how many."""
    source, target = Path(source).resolve(), Path(target).resolve()
    if source.samefile(target):
        raise ValueError("source and target must be different caches")
    if extract.CODEX_SCAN_ALGO != 5:
        raise RuntimeError("this importer writes version 5 counters")
    # mode=rw requires a pre-existing target. A typo cannot start a new cache.
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as src, \
            closing(sqlite3.connect(target.as_uri() + "?mode=rw", uri=True)) as dst, dst:
        return import_rows(src, dst)


def import_rows(src, dst):
    """import_history() on open databases, without the commit."""
    before = dst.total_changes
    # Group by both file name (even the oldest scans have one) and thread
    # id. A compacted file can be much smaller even after further requests.
    latest, largest = defaultdict(str), defaultdict(int)
    for stem, size, raw in dst.execute("SELECT stem, size, result FROM files WHERE client='codex'"):
        result = json.loads(raw)
        day = max(result.get("daily", {}), default="")
        if result.get("token_stream"):
            day = max(day, extract._utc_day(result["token_stream"][-1][0]))
        thread = (result.get("meta") or {}).get("session_id")
        keys = {stem, thread} if thread else {stem}
        if not thread and day:
            # Only September may still know which thread used this name.
            keys.update(t for t, in src.execute(
                "SELECT json_extract(result, '$.meta.session_id') FROM files "
                "WHERE client='codex' AND algo=3 AND stem=?", (stem,)) if t)
        for key in keys:
            latest[key] = max(latest[key], day)
        # Bytes are comparable only for the same file, not a differently
        # named backup or a numbered continuation of the thread.
        largest[stem] = max(largest[stem], size)

    later, larger = set(), set()

    def eligible(stem, size, result):
        stream = result.get("token_stream")
        if not stream:
            return False
        thread = result["meta"].get("session_id") or stem
        newer = max(latest[stem], latest[thread]) > extract._utc_day(stream[-1][0])
        bigger = largest[stem] > size
        if newer:
            later.add(thread)
        if bigger:
            larger.add(thread)
        return not (newer or bigger)

    candidates = dst.execute("""
        SELECT path, stem
        FROM files AS old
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
            SELECT path, result, size FROM files
            WHERE client='codex' AND algo=3 AND stem=?
            ORDER BY path=? DESC LIMIT 2
        """, (stem, path)).fetchall()
        if not rows or (len(rows) > 1 and rows[0][0] != path):
            continue
        result = json.loads(rows[0][1])
        if not eligible(stem, rows[0][2], result):
            continue
        converted = convert_v3(stem, result)
        # Force a fresh scan if the original ever returns. v3 didn't
        # save the turn ids or ordinals a v5 scan would recover.
        dst.execute("""
            UPDATE files SET result=?, algo=5, size=-1
            WHERE path=? AND client='codex' AND present=0 AND algo<5
        """, (json.dumps(converted, separators=(",", ":")), path))
    known = {stem for stem, in dst.execute("SELECT stem FROM files WHERE client='codex'")}
    lost = [row for row in src.execute(
        "SELECT path, stem FROM files WHERE client='codex' AND algo=3") if row[1] not in known]
    for path, stem in lost:
        mtime, size, result = src.execute(
            "SELECT mtime, size, result FROM files WHERE path=?", (path,)).fetchone()
        result = json.loads(result)
        if eligible(stem, size, result):
            dst.execute("INSERT INTO files (path, stem, client, size, mtime, present, result, algo) "
                        "VALUES (?, ?, 'codex', -1, ?, 0, ?, 5)",
                        (path, stem, mtime, json.dumps(convert_v3(stem, result), separators=(",", ":"))))
    print(f"Sessions kept for later usage {len(later)}, for larger size {len(larger)}, "
          f"for both {len(later & larger)}")
    return dst.total_changes - before


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="September v3 scan cache (read only)")
    parser.add_argument("target", type=Path, help="existing scan cache to update")
    args = parser.parse_args()
    print(f"Imported {import_history(args.source, args.target)} Codex counter streams")


if __name__ == "__main__":
    main()
