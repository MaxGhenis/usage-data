"""Token counts from Antigravity, Google's agent app and command line.

Each conversation is an SQLite file. The table ``steps`` holds, for every step,
a small protobuf record (the column ``metadata``) with the counters of its
request and of any retries. Only that column is read, and from it only the
counters, the model's number, the time and the request's id. The fields' numbers
are those that ccusage reads (rust/adapters/antigravity in ccusage/ccusage).

A request counts once, by its ids, however many steps, retries or copies of a
conversation repeat it, with the highest value of each counter. One with an id
that has counted stays, even if its step or its conversation is deleted. The table
``gen_metadata`` repeats the requests and isn't read. On December 29, 2026 it
held none that the steps lack.
"""

import hashlib
import json
import os
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

HOME = Path.home()
# {folder: who started its conversations}. A rule of thumb, because the files don't say: the app's count as a person's.
ROOTS = {
    HOME / ".gemini/antigravity/conversations": "human",
    HOME / ".gemini/antigravity-cli/conversations": "automated",
}
ALGO = 2  # raise it when the reading changes: every file is then read again
# A record: ids, time, time nearby, model, model nearby, input, cache writes, cache reads, output, thinking, answer.
# If this changes, convert the cached ones: a taken-back request is only there.
FIELDS = 11
EARLIEST = 1735689600  # 2025, before Antigravity existed
# Antigravity records a number for each model and effort. A new one is published without a price until it's named here.
MODELS = {
    1402: "claude-opus-5-5",
    1427: "gemini-4-carbon", 1437: "gemini-4-carbon",
    1525: "gemini-4-hydrogen", 1526: "gemini-4-hydrogen", 1530: "gemini-4-hydrogen", 1531: "gemini-4-hydrogen",
    1532: "gemini-4-neon", 1534: "gemini-4-neon", 1535: "gemini-4-neon",
    1556: "gemini-4-helium", 1557: "gemini-4-helium", 1558: "gemini-4-helium", 1559: "gemini-4-helium",
}


def files():
    """Every conversation file. If a folder can't be listed, its conversations keep their last results."""
    out = []
    for root in ROOTS:
        try:
            out += (str(root / name) for name in os.listdir(root) if name.endswith(".db"))
        except FileNotFoundError:
            pass
        except OSError as problem:
            print(f"antigravity: a folder can't be listed ({type(problem).__name__})", file=sys.stderr)
    return sorted(out)


def _gone(path):
    try:
        os.stat(path)
    except FileNotFoundError:
        return True
    except OSError:
        pass
    return False


def _fields(blob):
    """{field number: [ints or bytes]} of a protobuf message."""
    out, at = {}, 0

    def varint():
        nonlocal at
        value = shift = 0
        while True:
            if at >= len(blob) or shift > 63:
                raise ValueError("not a protobuf message")
            byte = blob[at]
            at += 1
            value |= (byte & 127) << shift
            shift += 7
            if byte < 128:
                return value

    while at < len(blob):
        tag = varint()
        if tag & 7 == 0:
            value = varint()
            value = value if value < 1 << 63 else 0     # -1 stands for "not set"
        else:
            size = {1: lambda: 8, 2: varint, 5: lambda: 4}.get(tag & 7, lambda: len(blob) + 1)()
            value = blob[at:at + size]
            at += size
            if at > len(blob):
                raise ValueError("not a protobuf message")
        out.setdefault(tag >> 3, []).append(value)
    return out


def _message(fields, number):
    return _fields(next((v for v in fields.get(number, ()) if isinstance(v, bytes)), b""))


def _number(fields, number):
    return next((v for v in reversed(fields.get(number, ())) if isinstance(v, int)), 0)


def _join(records):
    """One record for each request, whatever the order: those that share an id belong together.

    The earliest known time counts, and the highest value of everything else.
    """
    place, out = {}, {}
    for new, record in enumerate(records):
        for old in {place[i] for i in record[0] if i in place}:
            other = out.pop(old)
            record = [[*other[0], *(i for i in record[0] if i not in other[0])],
                      *(min(a or b, b or a) for a, b in zip(record[1:3], other[1:3])), *map(max, record[3:], other[3:])]
        out[new] = record
        place.update(dict.fromkeys(record[0], new))
    return list(out.values())


def _use(fields):
    """[ids, counters] of a request or a retry. The counters: input, cache writes, cache reads, output, thinking, answer."""
    texts = ((n, value) for n in (11, 12, 7) for value in fields.get(n, ())[-1:] if value and isinstance(value, bytes))
    return [hashlib.blake2b(b"%d:" % n + value, digest_size=8).hexdigest() for n, value in texts], [
        _number(fields, n) for n in (2, 4, 5, 3, 9, 10)]


def _filled(values):
    """Each missing value from the one before it, and the first ones from the one after them."""
    last = next(filter(None, values), 0)
    return [last := value or last for value in values]


def scan(path):
    """The requests of one conversation, as records for _join(). Raises if any of it can't be read."""
    records, steps, times, changed = [], [], [], int(os.stat(path).st_mtime)
    with closing(sqlite3.connect(f"{Path(path).as_uri()}?mode=ro&immutable=1", uri=True)) as con:
        if not con.execute("SELECT 1 FROM sqlite_master WHERE name = 'steps'").fetchone():
            return records
        for blob, in con.execute("SELECT metadata FROM steps WHERE metadata IS NOT NULL ORDER BY idx"):
            if not isinstance(blob, bytes):
                raise ValueError("not a protobuf message")
            fields = _fields(blob)
            known = (_number(_message(fields, n), 1) for n in (8, 1))
            # A damaged time counts as missing.
            times.append(next((t for t in known if EARLIEST < t < changed + 86400), 0))
            main = _message(fields, 9)
            uses = [main, *(_message(_fields(retry), 2) for retry in fields.get(28, ()) if isinstance(retry, bytes))]
            first = None
            for use in uses:
                ids, counters = _use(use)
                model = _number(use, 1) or _number(_message(fields, 24), 1)
                if first and not ids and counters == first[5:] and (model == first[3] or 0 in (model, first[3])):
                    first[3] = model or first[3]    # the retries repeat the request itself once, sometimes without its id
                    first = None
                elif any(counters) or ids:
                    records.append([ids, times[-1], 0, model, 0, *counters])
                    steps.append(len(times) - 1)
                    first = records[-1] if use is main else first
    times, models = _filled(times), _filled([record[3] for record in records])
    for record, step, model in zip(records, steps, models):
        record[2], record[4] = times[step] or changed, model
    return _join(records)


def _state(path):
    """(size, last change, last change of the file beside it), or None while that one holds Antigravity's latest writes."""
    stat = os.stat(path)
    try:
        beside = os.stat(path + "-wal")
    except FileNotFoundError:
        return stat.st_size, stat.st_mtime, 0
    return None if beside.st_size else (stat.st_size, stat.st_mtime, beside.st_mtime)


def read(con, paths, may_open):
    """({path: records} for every conversation ever read, how many can't be read now). Those that changed are read again.

    One that is being written to, closed by access.py or unreadable keeps its
    last result and gets its turn at a later refresh.
    """
    cached = {path: (size, mtime, algo, [r for r in json.loads(result) if isinstance(r, list) and len(r) == FIELDS])
              for path, size, mtime, algo, result in con.execute(
                  "SELECT path, size, mtime, algo, result FROM files WHERE client = 'antigravity'")}
    results, unread = {path: row[3] for path, row in cached.items()}, 0
    for path in paths:
        if path not in may_open:
            continue
        try:
            state = _state(path)
            if not state or path in cached and cached[path][:3] == (*state[:2], ALGO):
                continue
            found = scan(path)
            if _state(path) != state:
                continue        # it changed meanwhile
        except Exception:       # whatever is wrong with one conversation, the page goes on
            unread += not _gone(path)
            continue
        if path in cached:
            # What was taken back since stays. A request without an id can't be told from its later self, so only the new reading counts.
            known = [record for record in cached[path][3] if record[0]]
            if cached[path][2] != ALGO:
                now = {i for record in found for i in record[0]}
                known = [record for record in known if now.isdisjoint(record[0])]
            found = _join([*found, *known])
        results[path] = found
        con.execute("INSERT OR REPLACE INTO files (path, stem, client, size, mtime, present, result, algo) "
                    "VALUES (?, ?, 'antigravity', ?, ?, 1, ?, ?)",
                    (path, Path(path).stem, *state[:2], json.dumps(found), ALGO))
    con.commit()
    return results, unread


def add(results, daily):
    """Add every request once to the daily totals."""
    records = [[*record, ROOTS.get(Path(path).parent) == "human"] for path, found in sorted(results.items()) for record in found]
    for _ids, time, near, model, nearby, fresh, written, cached, output, thinking, answer, human in _join(records):
        vector = fresh, written, 0, cached, max(output, thinking + answer)
        if not any(vector):
            continue
        day = datetime.fromtimestamp(time or near, timezone.utc).date().isoformat()
        model = MODELS.get(model or nearby, f"antigravity-model-{model or nearby}")
        bucket = daily[day]["human" if human else "automated"]["antigravity"][model]
        for i, n in enumerate(vector):
            bucket[i] += n
