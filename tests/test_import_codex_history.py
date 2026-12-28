"""The one-time import of version 3 scans, on made-up sessions and caches."""

import json
import os
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import pytest
from hypothesis import example, given, settings, strategies as st

import build_usage
import extract
from import_codex_history import import_history
from test_codex_archives import archive, cached
from test_codex_inheritance import MODEL, context, metadata, scan, task, token, total_daily

OLD_SCAN = {"daily": {"2026-07-02": {MODEL: [999_999, 0, 0, 0, 1]}}}
PARENT, CHILD = "2026-07-02", "2026-09-02"  # GPT-5.6 Sol's price changed in between


def v3_scan(records):
    """What the version 3 scanner cached for these lines, but with absurd derived totals."""
    first, second = (r["payload"] if r["type"] == "session_meta" else {} for r in records[:2])
    # The first turn whose line was written within the second that it names.
    turn = next((i for i, r in enumerate(records) if r["payload"].get("type") == "task_started"
                 and r["payload"].get("started_at") == extract._epoch_second(r["timestamp"])), None)
    fork, parents = first.get("forked_from_id"), extract._codex_parent_ids(first)
    stream = []
    for i, record in enumerate(records):
        if record["payload"].get("type") == "token_count":
            both = [record["payload"]["info"][f"{kind}_token_usage"] for kind in ("total", "last")]
            replay = fork is not None and second.get("id") == fork and (turn is None or i < turn)
            stream.append([record["timestamp"], MODEL, *map(extract._codex_components, both),
                           extract._is_explicit_reset(both[0]), replay,
                           turn is not None and i > turn,
                           *([u["reasoning_output_tokens"], u["total_tokens"]] for u in both)])
    return {"token_stream": stream, "events": [], "accounting": {}, **OLD_SCAN, "meta": {
        "source": "cli" if first["source"] == "cli" else "subagent", "originator": None,
        "session_id": first["id"], "parent_ids": parents, "created_at": first["timestamp"],
        "ccusage_session_id": first["id"], "ccusage_parent_id": parents[0] if parents else None,
        "ccusage_timestamp": records[0]["timestamp"]}}


def cache(path, rows):
    """A scan cache with these rows: {session path: (present, version, result)}."""
    with patch.object(extract, "CACHE_DB", path), closing(extract._cache_conn()) as con, con:
        con.executemany("INSERT INTO files VALUES (?, ?, 'codex', 10, 1, ?, ?, ?)", [
            (str(p), extract._session_stem(p), present, json.dumps(result), version)
            for p, (present, version, result) in rows.items()])
    return path


def usage_in(path, files=()):
    daily = extract.DailyUsage()
    with patch.object(extract, "_scan_files", _in_process), \
            closing(sqlite3.connect(path)) as con:
        return daily, extract.aggregate_codex(cached(con, [str(f) for f in files]), daily, {})


def counters(usages, day, start=(0, 0, 0)):
    lines, total = [], start
    for i, usage in enumerate(usages):
        total = [a + b for a, b in zip(total, usage)]
        lines.append(token(total, usage, f"{day}T01:{i:02d}:01Z"))
    return lines, total


def family(parent_usage, child_usage, copied, spawn=False, start=task(f"{CHILD}T01:00:00Z")):
    """The lines of a parent and of a child that repeats its first ``copied`` requests."""
    parent = metadata("parent", ts=f"{PARENT}T00:00:00Z")
    copy, total = counters(parent_usage[:copied], PARENT)
    copy = [{**line, "timestamp": f"{CHILD}T00:00:0{i}Z"} for i, line in enumerate(copy)]
    return {"parent": [parent, context(), *counters(parent_usage, PARENT)[0]], "child": [
        metadata("child", "parent", spawn, f"{CHILD}T00:00:00Z"), *([] if spawn else [parent]),
        context(), *copy, start, *counters(child_usage, CHILD, total)[0]]}


def after_import(folder, sessions):
    """The usage when all these sessions are imported: {file stem: lines}."""
    source = cache(folder / "v3", {f"a/{s}.jsonl": (0, 3, v3_scan(x)) for s, x in sessions.items()})
    target = cache(folder / "now", {f"b/{stem}.jsonl": (0, 2, OLD_SCAN) for stem in sessions})
    assert import_history(source, target) == len(sessions)
    return usage_in(target)[0]


amount = st.integers(1, 200_000)  # some prompts pass 272,000 tokens, which cost more
usages = st.lists(st.builds(lambda a, b, c: [a + b, b, c], amount, amount, amount),
                  min_size=1, max_size=4)
PLACES = ["file", "archive", "copy", "row", "copy's row"]  # where a session can be left
places = st.one_of(st.just({"row"}), st.sets(st.sampled_from(PLACES), min_size=1))


@settings(max_examples=50, deadline=None)
@example([[2, 1, 1]], [[2, 1, 1]], 0, False, True, ({"copy", "row"}, {"row"}))
@example([[2, 1, 1]], [[2, 1, 1]], 0, False, False, ({"row"}, {"row"}))
@given(parent_usage=usages, child_usage=usages, copied=st.integers(0, 4), spawn=st.booleans(),
       scan_first=st.booleans(), where=st.tuples(places, places))
def test_each_request_is_priced_once_wherever_its_session_is(
        parent_usage, child_usage, copied, spawn, scan_first, where):
    sessions = family(parent_usage, child_usage, copied, spawn)
    with tempfile.TemporaryDirectory() as folder:
        root, files, old, saved = Path(folder), [], {}, {}
        for (name, lines), at in zip(sessions.items(), where):
            path, twin = root / f"{name}.jsonl", root / "home" / f"copy of {name[0]}.jsonl"
            for place, lost in (("row", path), ("copy's row", root / f"backup {name[0]}.jsonl")):
                if place in at:
                    old[lost], saved[f"then/{lost.name}"] = (0, 2, OLD_SCAN), (0, 3, v3_scan(lines))
            scan(path, lines), scan(twin, lines)
            on_disk = {"file": path, "archive": archive(path), "copy": twin}
            files += [file for place, file in on_disk.items() if place in at]  # others are lost
        source, target = cache(root / "v3", saved), cache(root / "now", old)
        if scan_first:
            usage_in(target, files)
        import_history(source, target)
        daily, counted = usage_in(target, files)

    published = {row["date"]: row["automated"]["codex"]
                 for row in build_usage.build(daily, {}, {}, {})["daily"]}
    requests = [event for _path, result in counted.values() for event in result["events"]]
    for day, made in ((PARENT, parent_usage), (CHILD, child_usage)):
        priced = [(vector, size) for ts, _model, vector, size in requests if ts[:10] == day]
        assert sorted(priced) == sorted((extract._codex_vector(usage), usage[0]) for usage in made)
        assert published[day]["tokens"] == sum(sum(vector) for vector, _size in priced)
        assert published[day]["cost"] == pytest.approx(sum(
            extract.cost_usd(MODEL, vector, day, size) for vector, size in priced), abs=0.006)


# Version 3 set "replay" on every counter of a fork without a dated turn (Codex up to 0.118, or a
# start line written a second late), so the flag is no proof of a copy.
@pytest.mark.parametrize("parent_known", [True, False])
def test_fork_without_a_dated_turn_keeps_or_reports_its_requests(tmp_path, parent_known):
    start = {**task(f"{CHILD}T01:00:00Z"), "timestamp": f"{CHILD}T01:00:01Z"}
    sessions = family([[100, 40, 10]], [[70, 20, 5]], copied=1, start=start)
    if not parent_known:
        del sessions["parent"]
    daily = after_import(tmp_path, sessions)
    assert total_daily(daily) == [110, 0, 0, 60, 15] or (
        not parent_known and daily.accounting["codex"]["unresolvedTokens"] >= 75)


# A reverted thread (Codex 0.145 on) goes on in the file <thread>_<file id>, from the earlier
# file's counter.
def test_reverted_thread_does_not_bill_its_earlier_file_again(tmp_path):
    history, total = counters([[100, 40, 10]], PARENT)
    later, _total = counters([[70, 20, 5]], CHILD, total)
    daily = after_import(tmp_path, {
        "rollout-thread": [metadata("thread"), context(), *history],
        "rollout-thread_second": [metadata("thread"), context(), task(), *later]})
    assert total_daily(daily) == [110, 0, 0, 60, 15]


@pytest.mark.parametrize("home", ["then", "moved"])
def test_a_session_that_went_on_after_september_keeps_its_later_scan(tmp_path, home):
    grown = {"daily": {"2026-10-02": {MODEL: [900, 0, 0, 0, 1]}}}
    saved = v3_scan([metadata("one"), context(), *counters([[100, 40, 10]], PARENT)[0]])
    source = cache(tmp_path / "v3", {"then/one.jsonl": (0, 3, saved)})
    target = cache(tmp_path / "now", {"then/one.jsonl": (0, 2, OLD_SCAN)})
    with closing(sqlite3.connect(target)) as con, con:
        con.execute("INSERT OR REPLACE INTO files VALUES (?, 'one', 'codex', 11, 2, 0, ?, 2)",
                    (f"{home}/one.jsonl", json.dumps(grown)))
    assert import_history(source, target) == 0
    if home == "then":
        assert total_daily(usage_in(target)[0]) == [900, 0, 0, 0, 1]


STREAM = v3_scan([metadata("one"), context(), *counters([[100, 40, 10]], PARENT)[0]])
ROWS = [f"{home}/{name}" for home in "ab" for name in ("one.jsonl", "one.jsonl.zst", "two.jsonl")]
LOST, SAVED, stem = (0, 2, OLD_SCAN), (0, 3, STREAM), extract._session_stem


@settings(max_examples=100, deadline=None)
@example({ROWS[0]: LOST, ROWS[4]: (1, 2, OLD_SCAN)}, {ROWS[0]: SAVED})  # another file is on disk
@example({ROWS[0]: LOST, ROWS[3]: (0, 5, OLD_SCAN)}, {ROWS[0]: SAVED})  # already version 5
@example({ROWS[0]: LOST}, {ROWS[0]: (0, 3, OLD_SCAN)})  # no counters were saved
@example({ROWS[0]: LOST}, {ROWS[3]: SAVED, ROWS[4]: SAVED})  # two streams, neither its own
@given(old=st.dictionaries(st.sampled_from(ROWS), st.tuples(
           st.sampled_from([0, 0, 0, 1]), st.sampled_from([1, 2, 3, 5]), st.just(OLD_SCAN))),
       saved=st.dictionaries(st.sampled_from(ROWS), st.tuples(
           st.integers(0, 1), st.sampled_from([2, 3]), st.sampled_from([STREAM, {}, OLD_SCAN]))))
def test_only_lost_sessions_with_a_saved_stream_change_and_only_once(old, saved):
    known = {stem(p) for p in old}
    added = {p for p, row in saved.items() if row[1] == 3 and row[2] is STREAM and stem(p) not in known}
    expected = set(added)
    for path in old:
        same = [p for p, row in saved.items() if stem(p) == stem(path) and row[1] == 3]
        match = path if path in same else same[0] if len(same) == 1 else None
        if match and saved[match][2] is STREAM and all(
                not row[0] and row[1] < 5 for p, row in old.items() if stem(p) == stem(path)):
            expected.add(path)
    with tempfile.TemporaryDirectory() as d, closing(sqlite3.connect(Path(d, "now"))) as con:
        source, target = cache(Path(d, "v3"), saved), cache(Path(d, "now"), old)
        rows = lambda: con.execute("SELECT * FROM files ORDER BY path").fetchall()
        september, before = source.read_bytes(), rows()
        assert import_history(source, target) == len(expected)
        after = rows()
        assert {row[0] for row in set(after) - set(before)} == expected
        assert {row[0] for row in after} - {row[0] for row in before} == added
        assert all(row[3] == -1 and row[5] == 0 and row[7] == 5 for row in after if row[0] in expected)
        assert import_history(source, target) == 0
        assert rows() == after and source.read_bytes() == september


def test_a_session_that_only_september_knows_counts_in_full(tmp_path):
    """Its files went before this cache saw them, as in the lane homes of August 2026."""
    sessions = family([[100, 50, 10]] * 3, [[200, 100, 20]] * 2, copied=3)
    source = cache(tmp_path / "v3", {f"lane/{s}.jsonl": (1, 3, v3_scan(x)) for s, x in sessions.items()})
    target, again = cache(tmp_path / "now", {}), tmp_path / "again"
    again.mkdir()
    assert import_history(source, target) == 2
    assert usage_in(target)[0] == after_import(again, sessions)
    # The parent's copy in the child isn't counted again, whichever of the two the cache knew.
    for name in sessions:
        folder = tmp_path / name
        folder.mkdir()
        target = cache(folder / "now", {f"b/{name}.jsonl": (0, 2, OLD_SCAN)})
        assert import_history(source, target) == 2
        assert usage_in(target)[0] == usage_in(tmp_path / "now")[0]


@pytest.mark.parametrize("target", ["v3", "link", "hard link", "missing"])
def test_same_or_missing_target_is_refused_and_creates_nothing(tmp_path, target):
    source = cache(tmp_path / "v3", {"one.jsonl": (0, 3, STREAM)})
    (tmp_path / "link").symlink_to(source)
    os.link(source, tmp_path / "hard link")
    before = {path.name: path.read_bytes() for path in tmp_path.iterdir()}
    with pytest.raises(FileNotFoundError if target == "missing" else ValueError):
        import_history(source, tmp_path / target)
    assert {path.name: path.read_bytes() for path in tmp_path.iterdir()} == before


def _in_process(scan_fn, paths, workers):
    """Stands in for the scan processes, which don't know this test's changes."""
    for path in paths:
        yield path, scan_fn(path)


@pytest.mark.parametrize("other", ["then/one.jsonl", "moved/one.jsonl.zst", "moved/alias.jsonl"])
def test_smaller_later_scan_protects_every_copy(tmp_path, other, capsys):
    later = {"daily": {"2026-10-02": {MODEL: [900, 0, 0, 0, 1]}},
             "meta": {"session_id": "one"}}
    source = cache(tmp_path / "v3", {"then/one.jsonl": SAVED})
    target = cache(tmp_path / "now", {"then/one.jsonl": LOST, other: (0, 2, later)})
    with closing(sqlite3.connect(target)) as con, con:
        con.execute("UPDATE files SET size=5")
        con.commit()
        before = con.execute("SELECT * FROM files").fetchall()
        assert import_history(source, target) == 0
        assert con.execute("SELECT * FROM files").fetchall() == before
        assert "later usage 1" in capsys.readouterr().out


@settings(max_examples=24, deadline=None)
@example(same_second=True, prefix=[], requests=[[100, 40, 10]])
@example(same_second=False, prefix=[[40, 10, 1]], requests=[[100, 40, 10]])
@given(same_second=st.booleans(), prefix=st.one_of(st.just([]), usages), requests=usages)
def test_v3_native_copy_and_equal_requests_count_once(same_second, prefix, requests):
    # The copied start fools v3 with either the original clock or a new stamp
    # in the same second. The parent also makes identical requests *after* the fork.
    created = f"{CHILD}T00:00:00Z"
    started = created if same_second else f"{PARENT}T02:00:00Z"
    header = metadata("parent")
    before, base = counters(prefix, PARENT)
    copied, base = counters(requests, PARENT, base)
    later, _ = counters(requests, CHILD, base)
    copied = [{**r, "timestamp": started} for r in copied]
    parent = [header, context(), *before, task(started), *copied, *later]
    child = [metadata("child", "parent", ts=created), header, context(), *before,
             task(started), *copied, task(f"{CHILD}T01:00:00Z"), *later]
    expected = [extract._codex_vector(u) for u in requests]
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        source = cache(root / "v3", {"child.jsonl": (0, 3, v3_scan(child))})
        target = cache(root / "now", {})
        import_history(source, target)
        # Without the parent the native boundary is the only remaining clue.
        daily, counted = usage_in(target)
        kept = [v for _, _, v, _ in counted["child"][1]["events"]]
        assert kept == expected
        assert daily.accounting["codex"]["unresolvedTokens"] > 0
        # The parent can turn up later, without reimporting the child.
        cache(source, {"parent.jsonl": (0, 3, v3_scan(parent))})
        import_history(source, target)
        _, counted = usage_in(target)
        assert [v for _, _, v, _ in counted["child"][1]["events"]] == expected
        assert [v for _, _, v, _ in counted["parent"][1]["events"]] == [
            extract._codex_vector(u) for u in prefix + requests * 2]


@settings(max_examples=6, deadline=None)
@example(history=[[100, 40, 10], [80, 0, 5]], more=[[25, 5, 2]])
@given(history=usages, more=usages)
def test_returning_archive_counts_each_request_once_in_either_order(history, more):
    if len(history) == 1:
        history = history * 2
    header = [metadata("one"), context()]
    old, base = counters(history, PARENT)
    extra, _ = counters(more, CHILD, base)
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        saved = v3_scan(header + old)
        source = cache(root / "v3", {"then/one.jsonl": (0, 3, saved)})
        target = cache(root / "now", {})
        import_history(source, target)
        path = root / "one.jsonl"
        for part in (old, old + extra, old[:1], old[1:]):
            for restamped in (True, False):
                lines = [{**r, "timestamp": f"{CHILD}T00:00:00Z"} for r in part] if restamped else part
                scan(path, header + lines)
                compressed = str(archive(path))
                with patch.object(extract, "_scan_files", _in_process), \
                        closing(sqlite3.connect(target)) as con:
                    results = cached(con, [compressed])
                made = history + (more if len(part) > len(old) else [])
                for order in (results, dict(reversed(results.items()))):
                    counted = extract.reconcile_codex_results(order)
                    assert [v for _, result in counted.values() for _, _, v, _ in result["events"]] == [
                        extract._codex_vector(u) for u in made]


def test_september_can_identify_a_renamed_legacy_row(tmp_path):
    later = {"daily": {"2026-10-02": {MODEL: [900, 0, 0, 0, 1]}}}
    source = cache(tmp_path / "v3", {"one.jsonl": SAVED, "alias.jsonl": SAVED})
    target = cache(tmp_path / "now", {"one.jsonl": LOST, "alias.jsonl": (0, 2, later)})
    assert import_history(source, target) == 0
