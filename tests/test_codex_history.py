"""Synthetic counters only. Neither scanner needs a real home or ledger."""
import hashlib
import json
import shutil
import sqlite3
import subprocess
import tempfile
from contextlib import closing, nullcontext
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


NAME = "rollout-2026-07-02T01-00-00-0197c5e6-0000-7000-8000-000000000001"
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


def run(folder, old, saved, allowed=extract.openable, origins=ORIGINS, refused=None):
    # Unless a test says otherwise, an archive is the very file that the old row is from.
    old = {p: (*row, Path(f"{p}.zst").stat().st_size, 1) if len(row) == 2 and Path(f"{p}.zst").exists() else row
           for p, row in old.items()}
    now = save(folder / "now", old)
    then = save(folder / "then", saved)
    # In these small fixtures any change to either database is a bug.
    before = now.read_bytes(), then.read_bytes()
    # The scan processes don't know what a test has patched.
    with patch.object(extract, "_scan_files", lambda fn, items, workers: ((i, fn(i)) for i in items)):
        with pytest.raises(ValueError, match=refused) if refused else nullcontext():
            tool.settle(now, then, folder, allowed, origins, workers=1, say=lambda _: None)
    assert before == (now.read_bytes(), then.read_bytes())
    assert (folder / "codex_history.json").exists() == (not refused)
    public = None if refused else json.loads((folder / "codex_history.json").read_text())
    report = json.loads((folder / "report.json").read_text())
    private = [json.loads(line) for line in (folder / "sessions.json").read_text().splitlines()]
    return public, report, {r["stem"]: r for r in private}


def plain_decoder(path, scan):
    data = Path(path).read_bytes()
    if data == b"fail":
        return None
    return [len(data), extract.scan_codex_file(path[:-4], data.decode().splitlines()) if scan else None]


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
    size, result = tool.decode(str(path), True)
    assert (size, result["meta"]["session_id"]) == (len(data), "fork")
    assert tool.decode(str(path), False) == [len(data), None]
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
    assert report["comparison"] == dict(both=1, agree=1, archive_differs=0,
                                       live_archive_differs=0, later_days_kept=0)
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
    # The one run on the real files is long, so a refusal still leaves its figures.
    if error != "empty origin map":
        report = json.loads((tmp_path / "report.json").read_text())
        assert [n for k, n in report["refused"].items() if error in k] == [1]
        assert report["published"] and (tmp_path / "sessions.json").exists()


@pytest.mark.parametrize("empty", ["first", "second"])
@pytest.mark.parametrize("source", ["archive", "september"])
def test_a_thread_in_two_files_counts_once_if_one_of_them_is_empty(tmp_path, refresh, monkeypatch, empty, source):
    monkeypatch.setattr(tool, "decode", plain_decoder)
    thread, files = NAME[-36:], [tmp_path / f"{NAME}.jsonl", tmp_path / f"{NAME}_{NAME[-36:-1]}9.jsonl"]
    bare, used = files if empty == "first" else files[::-1]
    header = [metadata(thread), context()]
    lines = [*header, *counters([[100, 0, 1]], DAY)[0]]
    if source == "archive":
        run(tmp_path, {used: (2, OLD), bare: (2, {})}, {}, {archive(used, lines), archive(bare, header)})
    else:
        run(tmp_path, {used: (2, OLD), bare: (2, {})}, {used: (3, v3(lines)), bare: (3, v3(header))})
    assert json.loads((tmp_path / "settled.json").read_text()) == {
        extract._settled_key(used.stem, thread, {}): [100, 0, 1], extract._settled_key(bare.stem, thread, {}): [0, 0, 0]}
    settled = refresh()
    assert sum(settled[DAY]["automated"]["codex"][MODEL]) == 101
    scan(used, lines)       # and not once more when it comes back
    assert refresh(used)[DAY] == settled[DAY]
    # Either file can go on. The empty one begins at zero, the other one at its total.
    scan(used, [*lines, *counters([[30, 0, 1]], LATER, [100, 0, 1])[0]])
    assert sum(refresh(used)[LATER]["automated"]["codex"][MODEL]) == 31
    scan(bare, [*header, *counters([[30, 0, 1]], LATER)[0]])
    assert sum(refresh(used, bare)[LATER]["automated"]["codex"][MODEL]) == 31 + 31


def reverted(thread, base, end, day):
    """The first line of the file in which Codex goes on after a revert: it copies nothing and names the file before it."""
    line = metadata(thread, ts=day + "T00:00:00Z")
    line["payload"]["history_base"] = {"thread_id": base, "end_ordinal_exclusive": end}
    return line


@pytest.mark.parametrize("known", ["new", "live and empty", "settled"])
def test_a_file_after_a_revert_counts_from_its_own_start(tmp_path, refresh, monkeypatch, known):
    monkeypatch.setattr(tool, "decode", plain_decoder)
    thread, first, second = NAME[-36:], tmp_path / f"{NAME}.jsonl", tmp_path / f"{NAME}_{NAME[-36:-1]}9.jsonl"
    made, head = [metadata(thread), context(), *counters([[200, 0, 4]], DAY)[0]], [reverted(thread, thread, 0, LATER), context()]
    old, saved, packed = {first: (2, OLD)}, {first: (3, v3(made))}, set()
    if known == "live and empty":   # with September's row alone, the tool refuses a thread that is live too
        saved, packed = {}, {archive(first, made)}
        old[second] = (5, extract.scan_codex_file(str(second), map(json.dumps, head)))
    if known == "settled":
        old[second], saved[second] = (2, {}), (3, v3(head))
    run(tmp_path, old, saved, packed)
    scan(second, [*head, *counters([[30, 0, 1]], LATER)[0]])
    after = refresh(second)
    assert sum(after[DAY]["automated"]["codex"][MODEL]) == 204
    assert sum(after[LATER]["automated"]["codex"][MODEL]) == 31


@pytest.mark.parametrize("name", ["backup", f"{NAME}_{NAME[-36:-1]}9_backup"])
def test_a_file_after_a_revert_is_left_out_if_its_name_does_not_say_which(tmp_path, refresh, name):
    thread, first, odd = NAME[-36:], tmp_path / f"{NAME}.jsonl", tmp_path / f"{name}.jsonl"
    run(tmp_path, {first: (2, OLD)}, {first: (3, v3([metadata(thread), context(), *counters([[200, 0, 4]], DAY)[0]]))})
    scan(odd, [reverted(thread, thread, 0, LATER), context(), *counters([[30, 0, 1]], LATER)[0]])
    after = refresh(odd)
    assert sum(after[DAY]["automated"]["codex"][MODEL]) == 204 and not sum(after[LATER]["automated"]["codex"][MODEL])
    assert after.accounting["codex"]["unresolvedTokens"] == 31


def test_a_thread_without_use_but_with_a_zero_counter_is_not_settled(tmp_path):
    path = tmp_path / f"{NAME}.jsonl"
    run(tmp_path, {path: (2, {})}, {path: (3, v3([metadata(NAME[-36:]), context(), token([0, 0, 0], [0, 0, 0])]))})
    assert json.loads((tmp_path / "settled.json").read_text()) == {NAME[-36:]: [0, 0, 0]}


def test_an_empty_settled_file_takes_nothing_from_the_thread_after_a_reset(tmp_path, refresh):
    header, live = [metadata(NAME[-36:]), context()], tmp_path / f"{NAME}_{NAME[-36:-1]}9.jsonl"
    run(tmp_path, {tmp_path / f"{NAME}.jsonl": (2, {})}, {tmp_path / f"{NAME}.jsonl": (3, v3(header))})
    scan(live, [*header, *counters([[100, 0, 2]], LATER)[0], token([0, 0, 0], [0, 0, 0], LATER + "T08:00:00Z"),
                token([30, 0, 1], [30, 0, 1], LATER + "T09:00:00Z")])
    assert sum(refresh(live)[LATER]["automated"]["codex"][MODEL]) == 133


@pytest.mark.parametrize("second", ["later days", "live without its first line"])
def test_two_files_with_use_are_refused_however_the_use_is_known(tmp_path, second):
    first, other = tmp_path / f"{NAME}.jsonl", tmp_path / f"{NAME}_{NAME[-36:-1]}9.jsonl"
    made = [metadata(NAME[-36:]), context(), *counters([[100, 0, 1]], DAY)[0]]
    old, saved = {first: (2, OLD)}, {first: (3, v3(made))}
    if second == "later days":
        old[other] = (2, {"daily": {LATER: {MODEL: [30, 0, 0, 0, 1]}}}, 11, 2)
        saved[other] = (3, v3([metadata(NAME[-36:]), context(), token([0, 0, 0], [0, 0, 0])]))
    else:
        old[other] = (5, {"meta": {}, "daily": {DAY: {MODEL: [30, 0, 0, 0, 1]}}})
    with pytest.raises(ValueError, match="two names: 1"):
        run(tmp_path, old, saved)


def test_a_refusal_takes_away_an_earlier_file(tmp_path):
    saved = {"sample.jsonl": (3, fixture("sample"))}
    run(tmp_path, {"sample.jsonl": (2, OLD)}, saved)
    with pytest.raises(ValueError, match="size mismatch"):
        run(tmp_path, {"sample.jsonl": (2, OLD, 8, 1)}, saved)
    assert not (tmp_path / "codex_history.json").exists()


@pytest.mark.parametrize("first", ["a", "b"])
def test_a_shorter_copy_with_the_same_usage_is_no_mismatch(tmp_path, first):
    copies = {"a": (2, OLD, 8, 1), "b": (2, OLD, 10, 1)}
    old = {f"{'x' if k == first else 'y'}/sample.jsonl": row for k, row in copies.items()}
    public, _, _ = run(tmp_path, old, {"x/sample.jsonl": (3, fixture("sample"))})
    assert public["stamp"]["sessions"]["september"] == 1


def test_a_live_thread_with_two_files_is_none_of_its_business(tmp_path):
    live = {"meta": {"session_id": "live"}, "daily": {}}
    old = {"live.jsonl": (5, live), "live_second.jsonl": (5, live), "sample.jsonl": (2, OLD)}
    public, report, _ = run(tmp_path, old, {"sample.jsonl": (3, fixture("sample"))})
    assert public["stamp"]["tokens"]["september"] == {"2026-07": 101} and report["refused"] == {}


@pytest.mark.parametrize("tool_there", ["none", "broken"])
def test_without_a_working_decoder_it_stops_before_it_starts(tmp_path, monkeypatch, tool_there):
    # launchd's PATH has no Homebrew. Every archive would look damaged, and the old figures would stay.
    archive(tmp_path / "sample.jsonl", [metadata("sample")])
    monkeypatch.setattr(tool, "ZSTD", ("/bin/cat",) if tool_there == "broken" else (str(tmp_path / "none"),))
    with pytest.raises(ValueError, match="zstd"):
        run(tmp_path, {str(tmp_path / "sample.jsonl"): (2, OLD)}, {})
    assert not (tmp_path / "report.json").exists()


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
        reconcile = extract.reconcile_codex_results
        ledger_seen = {}

        def record(results, **kwargs):
            rows = reconcile(results, **kwargs)
            if kwargs.get("audit"):
                for stem, (_, r) in rows.items():
                    ledger_seen[stem] = [(ts[:10], v, size) for ts, _, v, size in r["events"]]
            return rows

        with patch.object(tool.subprocess, "check_output", return_value="a" * 40), \
                patch.object(extract, "reconcile_codex_results", record):
            public, report, sessions = run(root, old, saved)
        for day, requests, name, place in ((DAY, first, "parent", parent_place),
                                           (LATER, second, "fork", child_place)):
            assert ledger_seen[name] == [(day, [a - b, 0, 0, b, c], a) for a, b, c in requests]
            expected = sum(v[0] + v[2] for v in requests)
            price = sum(extract.cost_usd(MODEL, extract._codex_vector(v), day, v[0]) for v in requests)
            category = "live_with_history" if place == "live" else "file"
            assert report[category][day[:7]] == pytest.approx({"tokens": expected, "cost": price})
            if place != "live":
                assert sessions[name]["days"] == {day: expected}
                assert sessions[name]["class"] == ("archive" if place == "both" else place)


@pytest.fixture
def refresh(tmp_path, monkeypatch):
    monkeypatch.setattr(extract, "CODEX_HISTORY", tmp_path / "codex_history.json")
    monkeypatch.setattr(extract, "CACHE_DB", tmp_path / "now")
    monkeypatch.setattr(extract, "SEED_PATH", tmp_path / "none")
    monkeypatch.setattr(extract, "load_origin_map", lambda con: ORIGINS)
    monkeypatch.setattr(extract, "_scan_files", lambda fn, files, workers: ((p, fn(p)) for p in files))

    def read(*files):
        paths = list(map(str, files))
        return extract._extract_daily({"codex": paths, "claude": [], "antigravity": []}, set(paths), 1)
    return read


def test_new_page_by_day_group_model_and_request_tier(tmp_path, refresh, monkeypatch):
    # Together the short prompts also exceed the threshold.
    requests = [[272000, 100000, 9], [200000, 50000, 8], [272001, 100000, 7]]
    saved = v3([metadata("parent"), context(), *counters(requests, DAY)[0]])
    other = "gpt-5.4"
    existing = {"daily": {DAY: {MODEL: [11, 0, 0, 3, 7]}, LATER: {other: [10, 0, 0, 0, 0]}}}
    old = {"parent.jsonl": (2, OLD), "lost.jsonl": (1, existing),
           "live.jsonl": (5, existing)}
    save(tmp_path / "now", old)
    before = refresh()
    assert before[DAY]["human"]["codex"][MODEL] == OLD["daily"][DAY][MODEL]
    assert before[LATER]["automated"]["codex"][other][0] == 20
    public, _, _ = run(tmp_path, old, {"parent.jsonl": (3, saved)})
    assert [r[3] for r in public["rows"] if r[2] == "human"] == [False, True]
    monkeypatch.setattr(extract, "CODEX_SCAN_ALGO", 6)
    monkeypatch.setitem(extract.PRICING[MODEL], "input", 80.0)
    after = refresh()
    expected = extract.DailyUsage()
    for day, models in existing["daily"].items():
        for model, vector in models.items():
            expected[day]["automated"]["codex"][model] = [2 * v for v in vector]
    expected[DAY]["human"]["codex"][MODEL] = [494001, 0, 0, 250000, 24]
    assert after == expected
    assert after.codex_costs[DAY]["human"][MODEL] == pytest.approx(sum(
        extract.cost_usd(MODEL, extract._codex_vector(v), DAY, v[0]) for v in requests))
    output = build_usage.build(after, {}, {}, {})
    assert set(output["accounting"]["codex"]) == set(before.accounting["codex"])
    assert output["accounting"]["codex"]["unresolvedTokens"] == 31
    assert not any(s in json.dumps(output) for s in ('"parent"', "lost.jsonl", str(tmp_path)))
    extract.CODEX_HISTORY.unlink()
    (tmp_path / "settled.json").write_text("ignored")
    assert refresh() == before


def test_missing_or_unreadable_history_stops_refresh(tmp_path, refresh):
    run(tmp_path, {}, {"parent.jsonl": (3, fixture("parent"))})
    local = tmp_path / "settled.json"
    local.unlink()
    with pytest.raises(FileNotFoundError):
        refresh()
    local.write_text("{}")
    with pytest.raises(ValueError):
        refresh()
    extract.CODEX_HISTORY.write_text("partial")
    with pytest.raises(json.JSONDecodeError):
        refresh()


@pytest.mark.parametrize("change", ["unchanged", "shorter", "restamped", "continued", "tail", "reset"])
def test_settled_session_returns(tmp_path, refresh, change):
    path = tmp_path / "parent.jsonl"
    records, base = counters([[10, 2, 1], [20, 4, 2]], DAY)
    header = [metadata("parent"), context()]
    run(tmp_path, {path: (2, OLD)}, {path: (3, v3(header + records))})
    if change == "shorter":
        records.pop()
    if change == "restamped":
        records = [{**r, "timestamp": LATER + "T06:10:00Z"} for r in records]
    if change == "tail":
        records.clear()
    if change == "reset":
        records += [token([0, 0, 0], [0, 0, 0])]
        base = [0, 0, 0]
    if change in ("continued", "tail", "reset"):
        records += counters([[30, 6, 3]], LATER, base)[0]
    scan(path, header + records)
    daily = refresh(path)
    assert daily[DAY]["human"]["codex"][MODEL] == [24, 0, 0, 6, 3]
    if change in ("continued", "tail"):
        assert daily[LATER]["human"]["codex"][MODEL] == [24, 0, 0, 6, 3]
    else:
        assert LATER not in daily
    assert daily.accounting["codex"]["unresolvedFiles"] == (change == "reset")
    if change == "reset":
        assert daily.accounting["codex"]["unresolvedTokens"] == 66
    # Cached after it rotates away, the same cutoff applies.
    path.unlink()
    assert refresh() == daily


def test_shortened_return_can_hide_an_old_reset(tmp_path, refresh):
    path = tmp_path / "parent.jsonl"
    first = [metadata("parent"), context(), token([70, 0, 4], [70, 0, 4])]
    saved = first + [token([0, 0, 0], [0, 0, 0]), token([5, 0, 1], [5, 0, 1])]
    run(tmp_path, {path: (2, OLD)}, {path: (3, v3(saved))})
    scan(path, first)
    result = refresh(path)
    assert result[DAY]["human"]["codex"][MODEL] == [75, 0, 0, 0, 5]
    assert result.accounting["codex"]["unresolvedTokens"] == 74


def test_a_returning_session_that_repeats_old_lines_adds_nothing_and_says_so(tmp_path, refresh):
    path = tmp_path / "parent.jsonl"
    first = [metadata("parent"), context(), token([100, 0, 0], [100, 0, 0]), token([200, 0, 0], [100, 0, 0])]
    run(tmp_path, {path: (2, OLD)}, {path: (3, v3(first))})
    scan(path, first + [first[2], token([300, 0, 0], [100, 0, 0])])
    result = refresh(path)
    assert result[DAY]["human"]["codex"][MODEL] == [200, 0, 0, 0, 0]
    assert result.accounting["codex"]["unresolvedTokens"] > 0


def test_uncertain_amounts_and_dollars_split_across_both_sides(tmp_path):
    records = [metadata("fork", "missing"), context(), task(), token([100, 0, 10], [10, 0, 1])]
    public, report, _ = run(tmp_path, {}, {"fork.jsonl": (3, v3(records))})
    assert public["stamp"]["unresolved"] == {"counted": 11, "left_out": 99}
    for key, n in (("counted", 1), ("left_out", 9)):
        assert report["unresolved"][key][DAY[:7]] == {
            "tokens": n * 11, "cost": extract.cost_usd(MODEL, [10 * n, 0, 0, 0, n], DAY)}


@pytest.mark.parametrize("change, row_from, kind, counted", [
    ("none", "the archive", "archive", 303), ("went on", "the archive", "archive", 404),
    ("converted", "September", "september", 303), ("converted", "the archive", "september", 303)])
def test_an_archive_counts_only_if_it_holds_what_was_seen_before(
        tmp_path, monkeypatch, change, row_from, kind, counted):
    # Codex can shorten a file and stamp its lines anew when it converts it.
    monkeypatch.setattr(tool, "decode", plain_decoder)
    path, header = tmp_path / "sample.jsonl", [metadata("sample"), context()]
    made, total = counters([[100, 0, 1]] * 3, DAY)
    now = {"none": made, "went on": made + counters([[100, 0, 1]], DAY, total)[0],
           "converted": [{**made[2], "timestamp": LATER + "T00:00:00Z"}]}[change]
    packed = archive(path, header + now)
    then, size = sum(len(json.dumps(r)) + 1 for r in header + made), Path(packed).stat().st_size
    old = {path: (2, OLD, size if row_from == "the archive" else then, 2)}
    _, report, sessions = run(tmp_path, old, {path: (3, v3(header + made), then, 1)}, {packed},
                              refused="1" if change == "converted" else None)
    assert (sessions["sample"]["class"], sessions["sample"]["tokens"]) == (kind, counted)
    assert report["comparison"]["archive_differs"] == (change == "converted")


def test_an_archive_of_the_shorter_copy_is_not_taken_for_the_longer_one(tmp_path, monkeypatch):
    monkeypatch.setattr(tool, "decode", plain_decoder)
    header = [metadata("sample"), context()]
    made, _ = counters([[100, 0, 1]] * 3, DAY)
    size = lambda lines: sum(len(json.dumps(r)) + 1 for r in lines)
    old, saved, packed = {}, {}, set()
    for folder, lines in (("long", header + made), ("short", header + made[:1])):
        path = tmp_path / folder / "sample.jsonl"
        old[path], saved[path] = (2, OLD, size(lines), 1), (3, v3(lines), size(lines), 1)
        if folder == "short":
            packed.add(archive(path, lines))
    for order in (1, -1):
        _, _, sessions = run(tmp_path, dict(list(old.items())[::order]), saved, packed)
        assert sessions["sample"]["tokens"] == 303 and sessions["sample"]["class"] == "september"


def test_an_archive_without_counters_does_not_erase_old_usage(tmp_path, monkeypatch):
    monkeypatch.setattr(tool, "decode", plain_decoder)
    path = tmp_path / "sample.jsonl"
    public, _, sessions = run(tmp_path, {path: (2, OLD)}, {}, {archive(path, [metadata("sample"), context()])})
    assert sessions["sample"]["class"] == "kept"
    assert public["stamp"]["unresolved"]["counted"] == sessions["sample"]["tokens"] == 1000000




@pytest.mark.parametrize("change", ["no header", "counter went back"])
def test_an_unchanged_session_adds_nothing_when_it_returns(tmp_path, refresh, change):
    path, thread = tmp_path / f"{NAME}.jsonl", NAME[-36:]
    lines = [metadata(thread), context(), *counters([[100, 40, 10], [100, 40, 10]], DAY)[0]]
    if change == "counter went back":
        lines.append(token([150, 60, 15], [50, 20, 5], DAY + "T02:00:00Z"))
    run(tmp_path, {path: (2, OLD)}, {path: (3, v3(lines))})
    settled = refresh()
    assert sum(settled[DAY]["automated"]["codex"][MODEL]) == (275 if change == "counter went back" else 220)
    scan(path, lines[change == "no header":])
    assert refresh(path) == settled


def test_the_private_file_must_be_the_one_made_with_the_public_one(tmp_path, refresh):
    path = tmp_path / "sample.jsonl"
    run(tmp_path, {path: (2, OLD)}, {path: (3, fixture("sample"))})
    refresh()
    private = tmp_path / "settled.json"
    private.write_text(private.read_text().replace("sample", "simple"))
    with pytest.raises(ValueError, match="settled.json"):
        refresh()


def test_what_children_copied_beyond_the_parents_saved_end_is_uncertain(tmp_path):
    # September has the parent only up to its second request. Both children copied four.
    made, total = counters([[100, 0, 1]] * 4, DAY)
    header, created = [metadata("parent"), context()], LATER + "T00:00:00Z"
    saved = {"parent.jsonl": (3, v3(header + made[:2]))}
    for name in ("one", "two"):
        lines = [metadata(name, "parent", ts=created), metadata("parent"), context(),
                 *[{**line, "timestamp": created} for line in made], task(LATER + "T01:00:00Z"),
                 *counters([[1000, 0, 5]], LATER, total)[0]]
        saved[f"{name}.jsonl"] = (3, v3(lines))
    public, _, sessions = run(tmp_path, {}, saved)
    assert sessions["parent"]["tokens"] == 202 and not sessions["parent"]["reasons"]
    for name in ("one", "two"):
        assert sessions[name]["tokens"] >= 1005 and sessions[name]["reasons"]
    beyond = sum(s["tokens"] for s in sessions.values()) - 202 - 2 * 1005
    assert 0 <= beyond <= sum(public["stamp"]["unresolved"].values())


def test_an_interrupted_run_goes_on_where_it_was(tmp_path, monkeypatch):
    read = []

    def counting(path, scan):
        read.append(Path(path).name)
        if len(read) == 3:
            raise KeyboardInterrupt
        return plain_decoder(path, scan)

    monkeypatch.setattr(tool, "decode", counting)
    old, allowed = {}, set()
    for name in "abcd":
        path = tmp_path / f"{name}.jsonl"
        old[path] = (2, OLD)
        allowed.add(archive(path, [metadata(name), context(), token([100, 0, 1], [100, 0, 1])]))
    with pytest.raises(KeyboardInterrupt):
        run(tmp_path, old, {}, allowed)
    with open(tmp_path / "archives.jsonl", "a") as f:
        f.write('{"path": "cut o')
    public, _, _ = run(tmp_path, old, {}, allowed)
    assert public["stamp"]["tokens"]["archive"] == {"2026-07": 404}
    assert sorted(read) == ["a.jsonl.zst", "b.jsonl.zst", "c.jsonl.zst", "c.jsonl.zst", "d.jsonl.zst"]
    assert (tmp_path / "archives.jsonl").stat().st_mode & 0o777 == 0o600
    # A changed archive is read again.
    archive(tmp_path / "a.jsonl", [metadata("a"), context(), token([5000, 0, 1], [5000, 0, 1])])
    assert run(tmp_path, old, {}, allowed)[0]["stamp"]["tokens"]["archive"] == {"2026-07": 5304}


def test_an_archive_that_ends_before_the_old_row_keeps_its_later_days(tmp_path, monkeypatch):
    monkeypatch.setattr(tool, "decode", plain_decoder)
    path, header = tmp_path / "sample.jsonl", [metadata("sample"), context()]
    made, _ = counters([[100, 0, 1]], DAY)
    prior = {"daily": {**OLD["daily"], LATER: {MODEL: [3, 0, 0, 2, 1]}}}
    _, report, sessions = run(tmp_path, {path: (2, prior, 11, 2)}, {path: (3, v3(header + made))},
                                   {archive(path, header + made)}, refused="1")
    assert sessions["sample"]["days"] == {DAY: 101, LATER: 6}
    assert report["unresolved"]["counted"]["2026-09"]["tokens"] == 6 and report["comparison"]["later_days_kept"] == 1


@pytest.mark.parametrize("spawn", [False, True])
def test_a_returning_fork_without_its_header_is_known_by_its_name(tmp_path, refresh, spawn):
    name = NAME[:-1] + "2"
    created = DAY + "T05:00:00Z"
    made, total = counters([[1000, 0, 1]], DAY)
    parent = [metadata(NAME[-36:]), context(), *made]
    child = [metadata(name[-36:], NAME[-36:], spawn, created), metadata(NAME[-36:]), context(),
             *[{**line, "timestamp": created} for line in made], task(DAY + "T06:00:00Z"),
             *counters([[2000, 0, 5]], DAY, total)[0]]
    paths = [tmp_path / f"{n}.jsonl" for n in (NAME, name)]
    run(tmp_path, {p: (2, OLD) for p in paths}, {p: (3, v3(lines)) for p, lines in zip(paths, (parent, child))})
    settled = refresh()
    assert sum(settled[DAY]["automated"]["codex"][MODEL]) == 1001 + 2005
    scan(paths[1], child[1:])
    assert refresh(paths[1])[DAY] == settled[DAY]


def test_a_fork_settled_before_its_first_request_bills_only_its_own(tmp_path, refresh):
    # Codex 0.145 on: a fork copies nothing, and its counter goes on from its parent's.
    parent = [metadata("parent"), context(), token([1000, 0, 1], [1000, 0, 1])]
    fork = [metadata("fork", "parent", ts=LATER + "T00:00:00Z"), context()]
    paths = [tmp_path / "parent.jsonl", tmp_path / "fork.jsonl"]
    run(tmp_path, {paths[0]: (2, OLD), paths[1]: (2, {})},
        {paths[0]: (3, v3(parent)), paths[1]: (3, v3(fork))})
    assert json.loads((tmp_path / "settled.json").read_text())["fork"] == [0, 0, 0]
    scan(paths[1], fork + [task(LATER + "T01:00:00Z"), token([3000, 0, 6], [2000, 0, 5], LATER + "T01:01:00Z")])
    assert sum(refresh(paths[1])[LATER]["automated"]["codex"][MODEL]) == 2005


def test_a_request_without_a_day_does_not_make_a_history_that_the_page_refuses(tmp_path):
    path = tmp_path / "a.jsonl"
    lines = [metadata("a"), context(), token([100, 0, 1], [100, 0, 1], "")]
    with pytest.raises(ValueError):
        run(tmp_path, {path: (2, OLD)}, {path: (3, v3(lines))})
    assert not (tmp_path / "codex_history.json").exists()


def test_a_request_that_a_conversion_moved_to_another_day_counts_once(tmp_path, monkeypatch):
    monkeypatch.setattr(tool, "decode", plain_decoder)
    path, header = tmp_path / "sample.jsonl", [metadata("sample"), context()]
    made = [token([100, 0, 1], [100, 0, 1]), token([300, 0, 3], [200, 0, 2], LATER + "T01:00:00Z")]
    moved = [made[0], {**made[1], "timestamp": DAY + "T05:00:00Z"}]
    prior = {"daily": {DAY: {MODEL: [100, 0, 0, 0, 1]}, LATER: {MODEL: [200, 0, 0, 0, 2]}}}
    _, report, sessions = run(tmp_path, {path: (2, prior, 7, 2)}, {path: (3, v3(header + made))},
                              {archive(path, header + moved)}, refused="1")
    assert sessions["sample"]["tokens"] == 303 and report["comparison"]["later_days_kept"] == 0
