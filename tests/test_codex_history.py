"""Synthetic counters only. Neither scanner needs a real home or ledger."""
import hashlib
import json
import shutil
import sqlite3
import subprocess
import tempfile
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import pytest
from hypothesis import example, given, settings, strategies as st

import build_usage
import extract
import settle_codex_history as tool
from test_codex_inheritance import MODEL, context, metadata, scan, task, token


def test_decoder_lines_and_split_uncertainty():
    # An unknown parent could account for the first 110 tokens. Only the
    # last request is counted, and it too has an uncertain baseline.
    lines = [metadata("fork", "gone"), context(), token([130, 20, 14], [30, 5, 4])]
    result = extract.scan_codex_file("fork.jsonl", map(json.dumps, lines))
    audit = []
    extract.reconcile_codex_results({"fork.jsonl": result}, audit=lambda *a: audit.append(a[1:]))
    assert audit == [
        ("counted", "2026-07-02T01:01:00Z", MODEL, [25, 0, 0, 5, 4], 30),
        ("left_out", "2026-07-02T01:01:00Z", MODEL, [85, 0, 0, 15, 10], 30),
    ]


DAY, LATER = "2026-07-02", "2026-09-02"
OLD = {"daily": {DAY: {MODEL: [999999, 0, 0, 0, 1]}}}
ORIGINS = {"parent": "human"}


def save(path, files):
    with patch.object(extract, "CACHE_DB", path), closing(extract._cache_conn()) as db, db:
        for name, row in files.items():
            version, result, size, time = (*row, 10, 1) if len(row) == 2 else row
            db.execute("INSERT OR REPLACE INTO files VALUES (?, ?, 'codex', ?, ?, 0, ?, ?)",
                       (str(name), Path(name).stem, size, time, json.dumps(result), version))
    return path


def v3(records):
    first = records[0]["payload"]
    parents = extract._codex_parent_ids(first)
    stream, native = [], False
    for line in records:
        payload = line["payload"]
        if payload.get("type") == "task_started":
            native |= payload["started_at"] == extract._epoch_second(line["timestamp"])
        if payload.get("type") == "token_count":
            info = payload["info"]
            total, last = [extract._codex_components(info[k + "_token_usage"])
                           for k in ("total", "last")]
            stream.append([line["timestamp"], MODEL, total, last, not any(total),
                           bool(parents and not native), native, [0, 1], [0, 1]])
    return {**OLD, "token_stream": stream, "meta": dict(
        session_id=first["id"], created_at=first["timestamp"], parent_ids=parents,
        ccusage_parent_id=next(iter(parents), None), ccusage_session_id=first["id"])}


def fixture(name, n=100):
    return v3([metadata(name), context(), token([n, 0, 1], [n, 0, 1])])


def run(folder, old, saved, allowed=extract.openable, origins=ORIGINS):
    now = save(folder / "now", old)
    then = save(folder / "then", saved)
    # In these small fixtures any change to either database is a bug.
    before = now.read_bytes(), then.read_bytes()
    tool.settle(now, then, folder, allowed, origins, workers=1, say=lambda _: None)
    assert before == (now.read_bytes(), then.read_bytes())
    public = json.loads((folder / "codex_history.json").read_text())
    report = json.loads((folder / "report.json").read_text())
    private = [json.loads(line) for line in (folder / "sessions.json").read_text().splitlines()]
    return public, report, {r["stem"]: r for r in private}


def plain_decoder(path, scan):
    data = Path(path).read_bytes()
    if data == b"fail":
        return None
    return extract.scan_codex_file(path[:-4], data.decode().splitlines()) if scan else len(data)


def archive(path, records):
    packed = Path(str(path) + ".zst")
    packed.parent.mkdir(parents=True, exist_ok=True)
    packed.write_text("".join(json.dumps(r) + "\n" for r in records))
    return str(packed)


@pytest.mark.skipif(not shutil.which("zstd"), reason="only the manual tool needs zstd")
def test_decoder_discards_a_valid_prefix_on_error(tmp_path):
    path = tmp_path / "fork.jsonl.zst"
    data = json.dumps(metadata("fork")).encode() + b"\n"
    path.write_bytes(subprocess.check_output(["zstd", "-cq"], input=data))
    assert tool.decode(str(path), True)["meta"]["session_id"] == "fork"
    assert tool.decode(str(path), False) == len(data)
    path.write_bytes(path.read_bytes() + b"broken")
    assert tool.decode(str(path), True) is None


def test_classes_overlap_duplicates_privacy_and_failures(tmp_path, monkeypatch):
    paths = {key: tmp_path / (key + ".jsonl")
             for key in ("both", "closed", "broken", "empty", "live", "lost")}
    old = {p: (2, OLD) for p in paths.values()}
    old[paths["empty"]] = (2, {})
    old[paths["live"]] = (5, {"daily": {}})
    allowed = set()
    for key in ("both", "closed", "broken", "live"):
        path = archive(paths[key], [metadata(key), context(), token([100, 0, 1], [100, 0, 1])])
        if key == "broken":
            Path(path).write_bytes(b"fail")
        if key != "closed":
            allowed.add(path)

    def guarded(path, scan):
        assert path in allowed
        return plain_decoder(path, scan)

    monkeypatch.setattr(tool, "decode", guarded)
    saved = {paths[k]: (3, fixture(k)) for k in ("both", "closed")}
    saved[paths["empty"]] = (3, v3([metadata("empty")]))
    saved["first/only-september.jsonl"] = (3, fixture("only-september", 1), 5, 1)
    saved["other/only-september.jsonl"] = (3, fixture("only-september", 30))
    public, report, sessions = run(tmp_path, old, saved, allowed)
    stamp = public["stamp"]
    assert stamp["september_sha256"] == hashlib.sha256((tmp_path / "then").read_bytes()).hexdigest()
    assert len(stamp["commit"]) == 40
    assert stamp["sessions"] == {"archive": 1, "september": 2, "empty": 1, "kept": 2}
    assert stamp["tokens"]["september"] == {"2026-07": 132}
    assert sessions["only-september"]["tokens"] == 31
    assert sessions["both"]["class"] == "archive"
    assert sessions["broken"]["class"] == "kept"
    assert sessions["broken"]["reasons"] == ["unverified_old_days"]
    assert report["comparison"] == dict(both=1, agree=1, live_decoded=1, different_size=1)
    for k in ("closed", "failed"):
        assert report["archives"][k]["files"] == 1
        assert report["archives"][k]["months"]["2026-07"]["tokens"] == 1000000
    assert report["old"]["2026-07"]["tokens"] == 4000000
    assert report["file"]["2026-07"]["tokens"] == 2000233
    assert stamp["unresolved"] == {"counted": 2000000, "left_out": 0}
    assert report["unresolved"]["counted"]["2026-07"]["cost"] > 0
    for name in ("sessions.json", "settled.json"):
        assert (tmp_path / name).stat().st_mode & 0o777 == 0o600
    for name in ("codex_history.json", "report.json"):
        text = (tmp_path / name).read_text()
        assert all(s not in text for s in ("only-september", str(tmp_path), ".jsonl", "broken"))


@pytest.mark.parametrize("length,mtime", [(11, 1), (8, 2), (10, 2)])
def test_went_on_keeps_only_later_days(tmp_path, length, mtime):
    prior = {"daily": {**OLD["daily"], LATER: {MODEL: [3, 0, 0, 2, 1]}}}
    public, _, sessions = run(tmp_path, {"a.jsonl": (2, prior, length, mtime)},
                              {"a.jsonl": (3, fixture("a"))})
    assert sessions["a"]["days"] == {DAY: 101, LATER: 6}
    assert public["stamp"]["unresolved"]["counted"] == 6
    assert json.loads((tmp_path / "settled.json").read_text()) == {"a": [105, 2, 2]}


@pytest.mark.parametrize("error", ["empty origin map", "size mismatch", "also live",
                                    "two names", "two classes", "no class", "do not add up"])
def test_refuses_bad_publication(tmp_path, error, monkeypatch):
    saved = {"sample.jsonl": (3, fixture("sample"))}
    old = {"sample.jsonl": (2, OLD)}
    if error == "size mismatch":
        old["sample.jsonl"] = (2, OLD, 8, 1)
    if error == "also live":
        old["other.jsonl"] = (5, {"meta": {"session_id": "sample"}})
    if error == "two names":
        saved["other.jsonl"] = saved["sample.jsonl"]
    if error in ("two classes", "no class", "do not add up"):
        reconcile = extract.reconcile_codex_results

        def damaged(results, **kwargs):
            rows = reconcile(results, **kwargs)
            if kwargs.get("audit"):
                if error == "two classes":
                    rows["duplicate"] = rows["sample"]
                elif error == "no class":
                    rows.clear()
                else:
                    rows["sample"][1]["daily"][DAY][MODEL][4] += 1
            return rows
        monkeypatch.setattr(extract, "reconcile_codex_results", damaged)
    with pytest.raises(ValueError, match=error + r": 1"):
        run(tmp_path, old, saved, origins={} if error == "empty origin map" else ORIGINS)
    assert not (tmp_path / "codex_history.json").exists()


def test_v3_native_in_the_copy_and_later_equal_request(tmp_path):
    created = LATER + "T00:00:00Z"
    usage = [100, 0, 1]
    copied = token(usage, usage, created)
    same = token([200, 0, 2], usage, created)
    parent = [metadata("parent"), context(), task(created), copied, same]
    child = [metadata("fork", "parent", ts=created), parent[0], context(),
             task(created), copied, task(LATER + "T01:00:00Z"),
             token([200, 0, 2], usage, LATER + "T01:01:00Z")]
    _, _, sessions = run(tmp_path, {}, {"parent.jsonl": (3, v3(parent)), "fork.jsonl": (3, v3(child))})
    assert sessions["parent"]["tokens"] == 202
    assert sessions["fork"]["tokens"] == 101


def test_report_distinguishes_live_child_with_and_without_its_parent(tmp_path):
    # Without a dated turn or the parent's counters the copy is unresolved.
    usage = [100, 0, 1]
    child = scan(tmp_path / "fork.jsonl", [metadata("fork", "parent", ts=LATER + "T00:00:00Z"),
                 context(), token(usage, usage, LATER + "T01:00:00Z")])
    _, report, _ = run(tmp_path, {"fork.jsonl": (5, child)}, {"parent.jsonl": (3, fixture("parent"))})
    assert report["live_alone"]["2026-09"]["tokens"] == 101
    assert report["live_with_history"] == {}
    assert report["published"] == report["live_alone"]


def counters(requests, day, initial=(0, 0, 0)):
    records = []
    for i, usage in enumerate(requests):
        initial = [a + b for a, b in zip(initial, usage)]
        records.append(token(initial, usage, f"{day}T01:01:{i:02d}Z"))
    return records, initial


places = st.sampled_from(("archive", "september", "both", "live"))
amount = st.integers(1, 200000)
ledger = st.lists(st.builds(lambda a, b, c: [a+b, b, c], amount, amount, amount), min_size=1, max_size=4)


@settings(max_examples=24, deadline=None)
@example("archive", "live", [[1, 0, 1]], [[1, 0, 1]], 1, True)
@example("live", "september", [[300000, 5000, 1]], [[2, 1, 1]], 1, False)
@example("september", "both", [[10, 5, 2]], [[10, 5, 2]], 0, True)
@given(places, places, ledger, ledger, st.integers(0, 4), st.booleans())
def test_cross_source_requests(parent_place, child_place, first, second, copied, spawn):
    before, base = counters(first[:copied], DAY)
    made, _ = counters(second, LATER, base)
    parent = [metadata("parent"), context(), task(), *counters(first, DAY)[0]]
    created = LATER + "T00:00:00Z"
    child = [metadata("fork", "parent", spawn, created), *([] if spawn else [parent[0]]),
             context(), {**task(), "timestamp": created},
             *[{**r, "timestamp": created} for r in before], task(LATER + "T01:00:00Z"), *made]

    with tempfile.TemporaryDirectory() as folder, patch.object(tool, "decode", plain_decoder):
        root, saved, old = Path(folder), {}, {}
        for name, records, place in (("parent", parent, parent_place), ("fork", child, child_place)):
            path = root / (name + ".jsonl")
            old[path] = (5, scan(path, records)) if place == "live" else (2, OLD)
            if place in ("september", "both"):
                saved[path] = (3, v3(records))
            if place in ("archive", "both"):
                archive(path, records)
        with patch.object(tool.subprocess, "check_output", return_value="a" * 40):
            public, report, sessions = run(root, old, saved)
        for day, requests, name, place in ((DAY, first, "parent", parent_place),
                                           (LATER, second, "fork", child_place)):
            expected = sum(v[0] + v[2] for v in requests)
            price = sum(extract.cost_usd(MODEL, extract._codex_vector(v), day, v[0]) for v in requests)
            category = "live_with_history" if place == "live" else "file"
            assert report[category][day[:7]] == pytest.approx({"tokens": expected, "cost": price})
            if place != "live":
                assert sessions[name]["days"] == {day: expected}
                assert sessions[name]["class"] == ("archive" if place == "both" else place)
