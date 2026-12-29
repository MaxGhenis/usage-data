"""Count Codex runs whose session files are gone, from Codex's own index.

Codex keeps one number per thread in ``state_5.sqlite``: ``tokens_used``, all
input (repeated input included) plus output. It stays when the session file is
deleted. Run this by hand, after session files were deleted:

    python3 codex_index.py CHOSEN OUT CACHE [OLDER ...] -- STATE [STATE ...]

``CHOSEN`` is a JSON list of the threads that may be counted. Those that ``OUT``
has already stay, with a higher total if Codex has counted more since. New ones
that ``CACHE``, the page's scan cache, knows are left out, because the page has
them. ``OLDER`` caches only help with the estimates.

``OUT/codex_index.json`` holds totals by day, model and kind, and is public.
``OUT/indexed-threads.json`` has the same thread by thread. It is private: put it
beside the scan cache before the public file goes live. From then on these threads
count from here only, even if their session files come back.

What the index doesn't say is estimated: the shares of input, repeated input and
output, from the last counters of the runs in the caches, model by model, and on
which of its days a thread that ran past midnight (UTC) used how much, by the time.
"""

import hashlib
import json
import re
import sqlite3
import sys
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import extract as x

ENOUGH = 1000  # runs of one model for a mix of its own; below that, of its tier
TIERS = "sol", "astra", "terra", "luna"


def _open(path):
    return closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=60))


def tier(model):
    return next((t for t in TIERS if re.search(rf"-{t}\b", model)), model)


def read_caches(paths):
    """(every thread that the first cache knows, {model: [runs, input, repeated input, output]})."""
    known, last, mixes = set(), {}, defaultdict(lambda: [0] * 4)
    for path in paths:
        with _open(path) as con:
            for stem, text in con.execute("SELECT stem, result FROM files WHERE client = 'codex'"):
                result = json.loads(text)
                named = x._UUID.search(stem)
                if path == paths[0]:
                    known |= {found.group() for found in x._UUID.finditer(stem)} | {result.get("meta", {}).get("session_id")}
                stream = result.get("token_stream")
                if stream:      # a thread in several files or caches counts once, with its longest history
                    thread, total = result.get("meta", {}).get("session_id") or named and named.group() or stem, stream[-1][2]
                    last[thread] = max(last.get(thread, (0,)), (len(stream), total, stream[-1][1] or ""))
    for _length, total, model in last.values():
        for i, n in enumerate((1, total[0] - total[1], total[1], total[2])):
            mixes[model][i] += n
    return known, mixes


def read_index(paths):
    """{thread: (tokens, model, first second, last second, whether it ran on its own)}.

    If two accounts know a thread, the higher total counts.
    """
    threads = {}
    for path in paths:
        with _open(path) as con:
            for thread, tokens, model, begun, ended, source in con.execute(
                    "SELECT id, tokens_used, model, created_at, updated_at, source FROM threads"):
                found = tokens or 0, model or "", begun, max(begun, ended or begun), source != "vscode"
                threads[thread] = max(found, threads.get(thread, found))
    return threads


def split(tokens, parts):
    """Whole numbers in these proportions that add up to exactly ``tokens``."""
    whole, out, given, so_far = sum(parts), [], 0, 0
    for part in parts:
        so_far += part
        upto = tokens * so_far // whole
        out.append(upto - given)
        given = upto
    return out


def days(begun, ended):
    """{UTC day: seconds} of a thread, at least one second."""
    out, at = {}, datetime.fromtimestamp(begun, timezone.utc)
    end = datetime.fromtimestamp(max(ended, begun + 1), timezone.utc)
    while at < end:
        night = at.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(1)
        out[at.date().isoformat()] = int((min(end, night) - at).total_seconds())
        at = night
    return out


def count(threads, chosen, known, mixes):
    """({thread: its rows [day, model, kind, tokens]}, stamp)."""
    tiers = defaultdict(lambda: [0] * 4)
    for model, mix in mixes.items():
        for i, n in enumerate(mix):
            tiers[tier(model)][i] += n
    counted, skipped, used = {}, defaultdict(int), {}
    for thread in sorted(set(chosen)):
        tokens, model, begun, ended, own = threads.get(thread, (0, None, 0, 0, True))
        why = ("not in the index" if thread not in threads else "no tokens" if not tokens
               else "known already" if thread in known else "no model" if not model
               else "no runs to compare" if not tiers[tier(model)][0] else None)
        if why:
            skipped[why] += 1
            continue
        mix = used[model] = mixes[model] if mixes.get(model, [0])[0] >= ENOUGH else tiers[tier(model)]
        parts, counted[thread] = days(begun, ended), []
        for day, n in zip(parts, split(tokens, list(parts.values()))):
            fresh, repeated, output = split(n, mix[1:])
            if n:
                counted[thread].append([day, model, "automated" if own else "human", [fresh, 0, 0, repeated, output]])
    return counted, {"skipped": dict(skipped),
                     "mix": {m: [round(n / sum(v[1:]), 4) for n in v[1:]] for m, v in sorted(used.items())},
                     "mix_runs": {m: v[0] for m, v in sorted(used.items())}}


def main(chosen, out, caches, states, made):
    public, private = Path(out) / "codex_index.json", Path(out) / "indexed-threads.json"
    before, old = {}, None
    if public.exists() or private.exists():
        old, text = json.loads(public.read_text())["stamp"], private.read_bytes()
        if hashlib.sha256(text).hexdigest() != old["threads_sha256"]:
            raise SystemExit("codex_index.json and indexed-threads.json in OUT don't belong together")
        before = json.loads(text)
    known, mixes = read_caches(caches)
    counted, stamp = count(read_index(states), {*json.loads(Path(chosen).read_text()), *before},
                           known - before.keys(), mixes)
    tokens = lambda rows: sum(sum(row[3]) for row in rows)
    for thread, rows in before.items():
        if tokens(rows) >= tokens(counted.get(thread, ())):
            counted[thread] = rows
    if old:     # where the rows that stayed have their estimates from
        stamp["earlier"] = [{k: v for k, v in old.items() if k in ("made", "mix", "mix_runs")}, *old.get("earlier", [])]
    cells = defaultdict(lambda: [0] * x.N_FIELDS)
    for rows in counted.values():
        for day, model, group, vector in rows:
            cells[day, model, group] = [a + b for a, b in zip(cells[day, model, group], vector)]
    text = json.dumps(counted).encode()
    stamp = {"threads": len(counted), "tokens": sum(map(sum, cells.values())), **stamp,
             "made": made, "threads_sha256": hashlib.sha256(text).hexdigest()}
    lines = ",\n".join(json.dumps([*key, vector]) for key, vector in sorted(cells.items()))
    new = {private: text, public: f'{{"stamp": {json.dumps(stamp)},\n"rows": [\n{lines}\n]}}\n'.encode()}
    for path, content in new.items():       # both complete, before either replaces what is there
        path.with_suffix(".new").write_bytes(content)
        path.with_suffix(".new").chmod(0o600 if path == private else 0o644)
    for path in new:
        path.with_suffix(".new").replace(path)
    return stamp


if __name__ == "__main__":
    cut = sys.argv.index("--")
    print(json.dumps(main(sys.argv[1], sys.argv[2], sys.argv[3:cut], sys.argv[cut + 1:],
                          datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")), indent=1))
