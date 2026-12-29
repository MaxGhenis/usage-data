"""Settle pre-v5 Codex usage once. Only codex_history.json goes on the page."""
import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
from collections import Counter, defaultdict
from contextlib import closing
from datetime import date
from functools import lru_cache
from itertools import chain
from pathlib import Path
from tempfile import NamedTemporaryFile

import extract as x

CLASSES = ("archive", "september", "empty", "kept")
ZSTD = ("zstd", "/opt/homebrew/bin/zstd", "/usr/local/bin/zstd")  # launchd's PATH has no Homebrew


def readonly(path):
    return closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True))


def digest(path):
    sha = hashlib.sha256()
    with open(path, "rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            sha.update(block)
    return sha.hexdigest()


@lru_cache(maxsize=None)
def working_zstd(names):
    """A zstd that works. Without one every archive would look damaged, and the old figures would stay."""
    sample = bytes.fromhex("28b52ffd04581900006f6b0ad26083cb")  # "ok" and a newline
    for binary in filter(None, map(shutil.which, names)):
        if subprocess.run([binary, "-dcq"], input=sample, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL).stdout == b"ok\n":
            return binary
    raise ValueError("no working zstd")


def decode(path, scan):
    """[its size unpacked, its scan], or None: even a valid prefix doesn't count if the decoder ultimately fails."""
    size = 0

    def lines(source):
        nonlocal size
        for line in source:
            size += len(line)
            yield line.decode("utf-8", "replace")

    try:
        with open(path, "rb") as source, subprocess.Popen(
                [working_zstd(ZSTD), "-dcq"], stdin=source, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL) as decoder:
            text = lines(decoder.stdout)
            result = x.scan_codex_file(path[:-4], text) if scan else None
            for _rest in text:
                pass
            if result:
                result.pop("events", None)
            if not decoder.wait():
                return [size, result]
    except OSError:
        return None


def read_archive(task):
    return decode(*task)


def peak(stream):
    """The highest counters. A counter can go back a little without starting again."""
    return [max(values) for values in zip(*(e[2] for e in stream))] or [0, 0, 0]


def goes_on(scanned, saved):
    """Whether a file still begins with all the counters that September saw, unchanged."""
    return [(e[0], e[2]) for e in scanned[:len(saved)]] == [(e[0], e[2]) for e in saved]


def convert_v3(stem, saved, known):
    """Re-use the counters in place. v3 saved no ordinals or turn ids."""
    meta, stream = saved["meta"], saved["token_stream"]
    thread, parent = meta.get("session_id"), meta.get("ccusage_parent_id")
    parents = meta.get("parent_ids", [])
    copied = bool(stream and stream[0][5])
    previous = created = x._epoch_second(meta.get("created_at"))
    # A copied turn could pass v3's whole-second test. Let the parent
    # settle the prefix until a distinctly later native turn. That turn
    # can have exactly the same usage as the parent's next request.
    compare = parent in known
    for event in stream:
        written, native = x._epoch_second(event[0]), event[6]
        if native and None not in (created, previous, written) and written > created:
            if written - previous > 1:
                compare = False
        elif parents and native and written is not None and created is not None:
            copied, native = True, False
        event[5:] = [x.OWN if native and not compare else x.OPEN, None]
        previous = written
    meta.update(parent_id=parent, continues=bool(parents), begins_with_copy=copied,
                identified=bool(thread) and (thread in stem or (
                    meta.get("ccusage_session_id") == thread and not x._UUID.search(stem))))
    return {"meta": meta, "token_stream": stream}


def entries(result):
    if "events" in result and not x._from_older_scan(result):
        for ts, model, vector, size in result["events"]:
            yield x._utc_day(ts), model, vector, size
    else:
        for day, models in result.get("daily", {}).items():
            for model, vector in models.items():
                yield day, model, vector, None


def has_use(result):
    return any(sum(e[2]) for e in chain(result.get("token_stream", []), entries(result)))


def add(table, day, model, vector, size):
    row = table.setdefault(day[:7], {"tokens": 0, "cost": 0.0})
    row["tokens"] += sum(vector)
    cost = x.cost_usd(model, vector, day, size)
    row["cost"] += cost
    return cost


def check_parts(whole, *parts):
    bad = 0
    for month in set(whole).union(*parts):
        tokens, cost = (sum(part.get(month, {}).get(k, 0) for part in parts)
                        for k in ("tokens", "cost"))
        row = whole.get(month, {})
        bad += tokens != row.get("tokens", 0) or abs(cost - row.get("cost", 0)) > 0.0001
    return bad


def private(path, records):
    with NamedTemporaryFile("w", dir=path.parent, delete=False) as f:
        for record in records:
            print(json.dumps(record), file=f)
    Path(f.name).replace(path)


def scan_archives(current, info, live, may_open, workers, say, archives, stats, done):
    """Reading takes most of the time, so ``done`` keeps every result for a run after an interruption."""
    paths = [p + ".zst" for p in current if Path(p + ".zst").is_file()]
    allowed = set(map(str, may_open(paths) if callable(may_open) else may_open))
    scans, results, versions = {}, {}, {}
    for path in allowed.intersection(paths):
        stat = os.stat(path)
        versions[path] = [stat.st_size, stat.st_mtime, x.CODEX_SCAN_ALGO, path[:-4] not in live]
    if done.exists():
        for line in done.read_text().splitlines():
            try:
                path, version, result = json.loads(line)
            except ValueError:
                continue  # cut off
            if versions.get(path) == version:
                results[path] = result
    todo = [(p, versions[p][-1]) for p in paths if p in versions and p not in results]
    say(f"Checking {len(paths)} archives, {len(results)} of them read before")
    with open(os.open(done, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "a") as f, \
            closing(x._scan_files(read_archive, todo, workers)) as scanned:
        print(file=f)  # ends a line that was cut off
        for (path, _scan), result in scanned:
            results[path] = result
            if result is not None:
                print(json.dumps([path, versions[path], result]), file=f, flush=True)
    for archive in paths:
        path, result = archive[:-4], results.pop(archive, None)
        if result is None:
            failure = archives["failed" if archive in allowed else "closed"]
            failure["files"] += 1
            for entry in entries(current[path]):
                add(failure["months"], *entry)
        elif result[0] != info[path][0]:
            # Converted or shortened: no longer the file that the row is from.
            stats["live_archive_differs" if path in live else "archive_differs"] += 1
        elif path not in live and result[1]:
            size, result = result
            stem = Path(path).stem
            if stem not in scans or len(result["token_stream"]) > len(scans[stem][1]["token_stream"]):
                scans[stem] = size, result
    return scans


def settle(cache, september, out, may_open, origins, workers=4, say=print):
    if not origins:
        raise ValueError("empty origin map: 1")
    out, errors = Path(out), Counter()  # each kind of error keeps codex_history.json from being written
    report = {key: {} for key in ("published", "old", "file", "live_with_history", "live_alone")}
    classes = report["classes"] = {k: {} for k in CLASSES}
    unresolved = report["unresolved"] = {"counted": {}, "left_out": {}}
    archives = report["archives"] = {k: {"files": 0, "months": {}} for k in ("closed", "failed")}
    stats = report["comparison"] = dict(both=0, agree=0, archive_differs=0,
                                        live_archive_differs=0, later_days_kept=0)
    out.mkdir(parents=True, exist_ok=True)
    current, info, saved, names, sizes = {}, {}, {}, defaultdict(set), defaultdict(set)
    sql = "FROM files WHERE client='codex'"
    with readonly(cache) as db:
        for path, stem, size, mtime, algo, present, raw in db.execute(
                "SELECT path, stem, size, mtime, algo, present, result " + sql):
            r = current[path] = json.loads(raw)
            r["_cache"] = dict(algo=algo, present=bool(present))
            info[path] = size, mtime
            sizes[stem].add(size)
            if r.get("meta", {}).get("session_id") or algo >= x.CODEX_HISTORY_VERSION and x._UUID.search(stem):
                names[x._codex_thread(stem, r.get("meta", {}))].add(stem)
    live = {p: r for p, r in current.items() if r["_cache"]["algo"] >= x.CODEX_HISTORY_VERSION}
    live_names = {Path(p).stem for p in live}
    old = {Path(p).stem: p for p in current if Path(p).stem not in live_names}
    for path, r in x.reconcile_codex_results(current).values():
        for entry in entries(r):
            add(report["published"], *entry)
            if path not in live:
                add(report["old"], *entry)
                if Path(path).stem not in live_names:
                    old[Path(path).stem] = path
    for path, r in x.reconcile_codex_results(live).values():
        for entry in entries(r):
            add(report["live_alone"], *entry)
    errors["months whose old and live parts do not add up"] = check_parts(
        report["published"], report["old"], report["live_alone"])

    with readonly(september) as db:
        for path, stem, size, mtime in db.execute(
                "SELECT path, stem, size, mtime " + sql + " AND algo=3 ORDER BY size, mtime, path"):
            if stem not in live_names:
                saved[stem] = path, size, mtime  # longest of duplicate paths
    wanted = old.keys() | saved.keys()
    scans = scan_archives(current, info, live, may_open, workers, say, archives, stats,
                          out / "archives.jsonl")
    joint = live.copy()
    kinds, tails = {}, {}
    live_ids = {x._codex_thread(Path(p).stem, r.get("meta", {})) for p, r in live.items()}
    known = {r["meta"]["session_id"] for r in live.values() if r.get("token_stream")} - {None}
    with readonly(september) as db:
        for stem in sorted(wanted):
            path = old.get(stem) or saved[stem][0]
            prior = current.get(path, {})
            (packed, result), stream = scans.pop(stem, (None, None)), []
            if stem in saved:
                source, size, mtime = saved[stem]
                raw, = db.execute("SELECT result FROM files WHERE path=?", (source,)).fetchone()
                snapshot = json.loads(raw)
                stream = snapshot.get("token_stream", [])
                if snapshot.get("meta", {}).get("session_id"):
                    names[snapshot["meta"]["session_id"]].add(stem)
            scanned = result["token_stream"] if result else []
            if scanned and stream:
                stats["both"] += 1
                stats["agree"] += scanned[-1][2] == stream[-1][2]
            # An archive of another size than September's has gone on, or a conversion has shortened it.
            if result and stream and packed != size and not goes_on(scanned, stream):
                stats["archive_differs"] += not goes_on(stream, scanned)  # it isn't just a shorter copy
                result = None
            if result and (scanned or not any(sum(e[2]) for e in entries(prior))):
                kind = "archive"
            elif stream or stem not in old:
                kind = "september"
                if stem in old:
                    length, modified = info[path]
                    if stream:  # days that only the old row has seen
                        last = x._utc_day(stream[-1][0])
                        tails[stem] = [e for e in entries(prior) if e[0] > last]
                        stats["later_days_kept"] += bool(tails[stem])
                    # Copies of one session can differ in size.
                    if length <= size and modified <= mtime and size not in sizes[stem]:
                        errors["September size mismatch"] += 1
                result = {"meta": snapshot.get("meta", {}), "token_stream": stream}
                errors["September thread also live"] += result["meta"].get("session_id") in live_ids
            else:
                kind = "kept" if any(sum(e[2]) for e in entries(prior)) else "empty"
                result = {"daily": prior.get("daily", {}), "meta": prior.get("meta", {})}
            # Even an empty old row must survive the reconciler's file selection.
            thread = result["meta"]["session_id"] = x._codex_thread(stem, result["meta"])
            names[thread].add(stem)
            if result.get("token_stream"):
                known.add(thread)
            kinds[stem] = kind
            joint[path] = result
    del current, scans
    # None on the machine this was made for. What such a file has lost or moved, nobody can tell.
    errors["archives that are not the file seen before"] = stats["archive_differs"]
    # Codex can put a thread in two files. Only one of them may have use, or the thread could count twice.
    used = {Path(p).stem for p, r in joint.items() if has_use(r)} | {stem for stem, days in tails.items() if days}
    errors["threads with two names"] = sum(len(v & used) > 1 and not v.isdisjoint(wanted) for v in names.values())
    for path, r in joint.items():
        stem = Path(path).stem
        if kinds.get(stem) == "september":
            joint[path] = convert_v3(stem, r, known)

    def audit(result, side, ts, model, vector, size):
        if "_cache" not in result:
            add(unresolved[side], x._utc_day(ts), model, vector, size)

    say(f"Reconciling {len(wanted)} old sessions with {len(live)} live rows")
    totals, sessions, rows = defaultdict(dict), [], defaultdict(lambda: [0] * x.N_FIELDS)
    uncertain = legacy = inconsistent = 0
    for path, r in x.reconcile_codex_results(joint, audit=audit).values():
        if path in live:
            for entry in entries(r):
                add(report["live_with_history"], *entry)
            continue
        stem = Path(path).stem
        kind, meta = kinds[stem], r["meta"]
        group = x._codex_origin(stem, meta, origins)
        stream = r.get("token_stream", [])
        thread = meta["session_id"]
        reasons = r.get("accounting", {}).get("unresolvedReasons", [])
        days, cost = Counter(), 0.0
        total = peak(stream)
        # Daily-only amounts have no request sizes. Estimate the last
        # counter by adding them to the last observed total, if any.
        tail = tails.get(stem, [])
        unverified = list(entries(r)) if kind == "kept" else tail
        if unverified:
            reasons = reasons + ["unverified_old_days"]
        for day, model, v, size in unverified:
            legacy += sum(v)
            add(unresolved["counted"], day, model, v, size)
            total = [total[0] + v[0] + v[3], total[1] + v[3], total[2] + v[4]]
        for day, model, v, size in chain(entries(r), tail):
            long = size is not None and size > x.LONG_CONTEXT_INPUT_THRESHOLD
            vector = rows[day, model, group, long]
            for i, n in enumerate(v):
                vector[i] += n
            days[day] += sum(v)
            cost += add(classes[kind], day, model, v, size)
        expected = {d: sum(sum(v) for v in models.values()) for d, models in r.get("daily", {}).items()}
        for day, _, v, _ in tail:
            expected[day] = expected.get(day, 0) + sum(v)
        inconsistent += days != expected
        totals[thread][stem] = None if any(e[4] for e in stream) else total
        uncertain += bool(reasons)
        sessions.append(dict(stem=stem, thread=thread, days=days, tokens=sum(days.values()),
                             cost=cost, reasons=reasons, **{"class": kind}))
    seen = Counter(s["stem"] for s in sessions)
    errors.update({"sessions whose parts do not add up": inconsistent,
                   "two classes": sum(n > 1 for n in seen.values()), "no class": len(wanted - seen.keys())})
    for (day, model, group, long), v in rows.items():
        if (group not in ("human", "automated") or not re.fullmatch(r"[a-zA-Z0-9_.-]+", model)
                or x._UUID.search(model) or model in names or model in wanted
                or date.fromisoformat(day).isoformat() != day):
            raise ValueError("unsafe public fields")
        add(report["file"], day, model, v, x.LONG_CONTEXT_INPUT_THRESHOLD + 1 if long else None)
    errors["months of the file whose classes do not add up"] = check_parts(report["file"], *classes.values())
    refused = report["refused"] = {k: n for k, n in errors.items() if n}
    stamp = dict(date=date.today().isoformat(), september_sha256=digest(september),
                 commit=subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=x.TRACKER_DIR, text=True).strip(),
                 sessions={k: list(kinds.values()).count(k) for k in CLASSES},
                 tokens={k: {m: row["tokens"] for m, row in t.items()} for k, t in classes.items()},
                 unresolved={k: sum(row["tokens"] for row in t.values()) for k, t in unresolved.items()},
                 unresolved_files=uncertain, legacy=legacy)
    history = dict(stamp=stamp, rows=[[*key, v] for key, v in sorted(rows.items())])
    private(out / "sessions.json", sessions)
    # A thread has the total of its file with use. If it has two files, each has its own as well, because either can go on.
    settled = {thread: files[max(files, key=used.__contains__)] for thread, files in totals.items()}
    settled.update((stem, total) for files in totals.values() if len(files) > 1 for stem, total in files.items())
    private(out / "settled.json", [settled])
    stamp["settled_sha256"] = digest(out / "settled.json")
    (out / "report.json").write_text(json.dumps({**report, "stamp": stamp}, indent=2))
    say(stamp["sessions"])
    if refused:
        (out / "codex_history.json").unlink(missing_ok=True)
        raise ValueError(", ".join(f"{k}: {n}" for k, n in refused.items()))
    (out / "codex_history.json").write_text(json.dumps(history, separators=(",", ":")))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("cache", "september", "out"):
        parser.add_argument(name, type=Path)
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()
    with readonly(args.cache) as con:
        origins = {stem: "human" if origin in x.HUMAN_ORIGINS else "automated"
                   for stem, origin in con.execute("SELECT stem, origin FROM origins")}
    settle(args.cache, args.september, args.out, x.openable, origins, args.workers)
