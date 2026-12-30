"""Content-free fork, cache and request-accounting regression fixtures."""

import copy
import json
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import pytest
from hypothesis import given, settings, strategies as st

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import extract


MODEL = "gpt-5.6-sol"


def metadata(sid, parent=None, spawn=False, ts="2026-07-02T00:00:00Z"):
    payload = {"id": sid, "timestamp": ts, "source": "cli"}
    if parent:
        if spawn:
            payload["source"] = {"subagent": {"thread_spawn": {"parent_thread_id": parent}}}
        else:
            payload["forked_from_id"] = parent
    return {"type": "session_meta", "timestamp": ts, "payload": payload}


def context():
    return {"type": "turn_context", "payload": {"model": MODEL}}


def task(ts="2026-07-02T01:00:00Z"):
    return {"type": "event_msg", "timestamp": ts, "payload": {
        "type": "task_started", "started_at": int(datetime.fromisoformat(
            ts.replace("Z", "+00:00")).timestamp()),
    }}


def token(total, last=None, ts="2026-07-02T01:01:00Z", context_size=None):
    def fields(v):
        return dict(zip(("input_tokens", "cached_input_tokens", "output_tokens"), v),
                    reasoning_output_tokens=0, total_tokens=v[0] + v[2])
    usage = fields(total)
    if context_size is not None:
        usage["total_tokens"] = context_size
    info = {"total_token_usage": usage}
    if last is not None:
        info["last_token_usage"] = fields(last)
    return {"type": "event_msg", "timestamp": ts,
            "payload": {"type": "token_count", "info": info}}


def scan(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n")
    return extract.scan_codex_file(str(path))


def summed(result):
    return [sum(v[i] for models in result["daily"].values() for v in models.values())
            for i in range(5)]


def total_daily(daily):
    return [sum(v[i] for origins in daily.values() for clients in origins.values()
                for models in clients.values() for v in models.values()) for i in range(5)]


def lines_of(*pairs):
    """Counter lines from (total, last) with one number each: that many input tokens, a second apart."""
    return [token([total, 0, 0], None if last is None else [last, 0, 0], f"2026-07-02T01:{i // 60:02d}:{i % 60:02d}Z") for i, (total, last) in enumerate(pairs, 1)]


@pytest.mark.parametrize("pairs,expected,reported", [
    # The counter starts again without a zero line, stays below its peak, then passes it.
    ([(100, 100), (900, 800), (50, 50), (90, 40), (990, 900)], 1890, False),
    # It goes on from an earlier value.
    ([(100, 100), (900, 800), (150, 50), (180, 30)], 980, False),
    # Two programs have the thread open and write in turns.
    ([(100, 100), (130, 30), (140, 40), (170, 40), (160, 20), (200, 30)], 260, False),
    # Lines repeated in the file.
    ([(100, 100), (900, 800), (100, 100), (900, 800), (950, 50)], 950, True),
    # Lines out of order: the jump to 300 has counted the request that comes after it.
    ([(100, 100), (300, 100), (200, 100), (400, 100)], 400, True),
    # The same if the jump's own line doesn't give its request's size.
    ([(100, 100), (300, None), (200, 100), (400, 100)], 400, True),
    # The request that comes late reaches past the jump's unexplained part (200 to 250): only that part has counted.
    ([(100, 100), (200, 100), (300, 50), (250, 150)], 400, False),
    # Another starts in that part (200 to 300) and ends past it.
    ([(100, 100), (200, 100), (400, 100), (350, 150)], 450, False),
    # A lower counter that nothing explains.
    ([(100, 100), (900, 800), (500, 7), (950, 50)], 950, True),
    # The same after a zero line: an old counter that goes on isn't a new count.
    ([(100, 100), (900, 800), (0, 0), (50, 50), (960, 60)], 1010, False)])
def test_a_counter_that_goes_back_counts_what_is_new(tmp_path, pairs, expected, reported):
    result = scan(tmp_path / "a.jsonl", [metadata("a"), context(), *lines_of(*pairs)])
    counted = extract.reconcile_codex_results({"a.jsonl": result})["a"][1]
    assert sum(summed(counted)) == expected
    assert ("counter_went_back" in counted["accounting"]["unresolvedReasons"]) == reported


def test_what_a_jump_leaves_of_a_late_request_never_has_more_cached_than_input(tmp_path):
    result = scan(tmp_path / "a.jsonl", [metadata("a"), context(), *[token(*pair, f"2026-07-02T01:00:0{i}Z") for i, pair in enumerate([
        ([100, 0, 1], [100, 0, 1]), ([300, 0, 2], [100, 0, 1]), ([210, 100, 3], [110, 100, 2])])]])
    counted = extract.reconcile_codex_results({"a.jsonl": result})["a"][1]
    assert summed(counted) == [300, 0, 0, 10, 4]


def test_a_copied_fall_counts_for_the_parent_only(tmp_path):
    made = lines_of((100, 100), (900, 800), (50, 50), (90, 40))
    parent = scan(tmp_path / "parent.jsonl", [metadata("parent"), context(), *made])
    child = scan(tmp_path / "child.jsonl", [
        metadata("child", "parent", ts="2026-07-03T00:00:00Z"), context(),
        *[{**line, "timestamp": "2026-07-03T00:00:00Z"} for line in made], task("2026-07-03T01:00:00Z"),
        token([120, 0, 0], [30, 0, 0], "2026-07-03T01:01:00Z")])
    results = extract.reconcile_codex_results({"parent.jsonl": parent, "child.jsonl": child})
    assert [sum(summed(results[name][1])) for name in ("parent", "child")] == [990, 30]


@pytest.mark.parametrize("spawn", [False, True])
@pytest.mark.parametrize("metadata_position", [0, 2, 4])
def test_parent_reference_anywhere_baselines_first_native_total(tmp_path, spawn, metadata_position):
    records = [context(), token([1100, 850, 120], [100, 50, 20]),
               token([1100, 850, 120], [100, 50, 20]),
               token([1200, 900, 140], [100, 50, 20])]
    records.insert(metadata_position, metadata("child", "missing", spawn))
    result = scan(tmp_path / "rollout-child.jsonl", records)
    assert summed(result) == [100, 0, 0, 100, 40]
    assert result["accounting"]["inheritedBaselineTokens"] == 1100
    assert result["accounting"]["unresolvedReasons"]


@pytest.mark.parametrize("spawn", [False, True])
def test_parent_prefix_with_no_adjacent_ancestor_metadata(tmp_path, spawn):
    parent = scan(tmp_path / "parent.jsonl", [metadata("parent"), context(),
        token([1000, 800, 100], [1000, 800, 100], "2026-07-01T01:00:00Z"),
        token([1500, 1100, 150], [500, 300, 50], "2026-07-01T02:00:00Z")])
    child = scan(tmp_path / "child.jsonl", [metadata("child", "parent", spawn), context(),
        token([1000, 800, 100], [1000, 800, 100], "2026-07-02T00:00:01Z"),
        token([1500, 1100, 150], [500, 300, 50], "2026-07-02T00:00:03Z"),
        task(), token([1600, 1150, 170], [100, 50, 20])])
    results = {str(tmp_path / "child.jsonl"): child, str(tmp_path / "parent.jsonl"): parent}
    reconciled = extract.reconcile_codex_results(results)
    assert summed(reconciled["child"][1]) == [50, 0, 0, 50, 20]
    assert reconciled["child"][1]["accounting"]["unresolvedReasons"] == []
    daily = extract.DailyUsage()
    extract.aggregate_codex(results, daily, {})
    assert total_daily(daily) == [450, 0, 0, 1150, 170]


def test_truncated_parent_prefix_starts_inside_parent_stream(tmp_path):
    parent = scan(tmp_path / "p.jsonl", [metadata("parent"), context(),
        token([100, 80, 10], [100, 80, 10], "2026-07-01T01:00:00Z"),
        token([200, 160, 20], [100, 80, 10], "2026-07-01T02:00:00Z")])
    child = scan(tmp_path / "c.jsonl", [metadata("child", "parent", True), context(),
        token([200, 160, 20], [100, 80, 10]), token([250, 180, 25], [50, 20, 5])])
    results = extract.reconcile_codex_results({"p.jsonl": parent, "c.jsonl": child})
    assert summed(results["c"][1]) == [30, 0, 0, 20, 5]


@pytest.mark.parametrize("parent_time,verified", [
    ("2026-07-01T23:59:59Z", True),
    ("2026-07-02T00:00:00Z", True),
    ("2026-07-02T00:00:01Z", False),
])
def test_initial_baseline_requires_parent_counter_at_or_before_child_creation(
        tmp_path, parent_time, verified):
    parent = scan(tmp_path / "p.jsonl", [metadata("parent"), context(),
        token([100, 80, 10], [100, 80, 10], parent_time)])
    child = scan(tmp_path / "c.jsonl", [metadata("child", "parent", True), context(),
        task(), token([150, 100, 15], [50, 20, 5])])
    results = extract.reconcile_codex_results({"p.jsonl": parent, "c.jsonl": child})
    assert summed(results["c"][1]) == [30, 0, 0, 20, 5]
    reasons = results["c"][1]["accounting"]["unresolvedReasons"]
    assert ("unverified_initial_baseline" not in reasons) is verified


def test_no_fork_spawn_native_boundary_prevents_coincidental_parent_match(tmp_path):
    parent = scan(tmp_path / "p.jsonl", [metadata("parent"), context(),
        token([100, 80, 10], [100, 80, 10], "2026-07-01T01:00:00Z")])
    child = scan(tmp_path / "c.jsonl", [metadata("child", "parent", True), context(),
        task(), token([100, 80, 10], [100, 80, 10])])
    results = extract.reconcile_codex_results({"p.jsonl": parent, "c.jsonl": child})
    assert summed(results["c"][1]) == [20, 0, 0, 80, 10]


def test_available_grandparent_does_not_hide_missing_parent_uncertainty(tmp_path):
    grandparent = scan(tmp_path / "g.jsonl", [metadata("grandparent"), context(),
        token([100, 80, 10], [100, 80, 10], "2026-07-01T01:00:00Z")])
    child = scan(tmp_path / "c.jsonl", [metadata("child", "missing-parent"),
        context(), metadata("missing-parent", "grandparent"),
        token([100, 80, 10], [100, 80, 10]),
        token([200, 160, 20], [100, 80, 10]),
        token([300, 240, 30], [100, 80, 10])])
    results = extract.reconcile_codex_results({"g.jsonl": grandparent, "c.jsonl": child})
    result = results["c"][1]
    assert summed(result) == [40, 0, 0, 160, 20]
    assert "parent_stream_unavailable" in result["accounting"]["unresolvedReasons"]
    assert result["accounting"]["unresolvedTokens"] >= 220


def test_coincidental_prefix_without_native_boundary_is_reported_as_ambiguous(tmp_path):
    parent = scan(tmp_path / "p.jsonl", [metadata("parent"), context(),
        token([100, 80, 10], [100, 80, 10], "2026-07-01T01:00:00Z")])
    child = scan(tmp_path / "c.jsonl", [metadata("child", "parent", True), context(),
        token([100, 80, 10], [100, 80, 10])])
    daily = extract.DailyUsage()
    results = extract.aggregate_codex({"p.jsonl": parent, "c.jsonl": child}, daily, {})
    # Without a task boundary the two possible histories are identical:
    # a copied parent counter, or a native request with the same vector.
    assert summed(results["c"][1]) == [0, 0, 0, 0, 0]
    assert results["c"][1]["accounting"]["unresolvedReasons"] == ["ambiguous_parent_prefix"]
    assert daily.accounting["codex"]["unresolvedTokens"] == 110


def test_resume_does_not_recount_identical_snapshot_and_reset_retains_epochs(tmp_path):
    result = scan(tmp_path / "resume.jsonl", [metadata("child", "parent"), context(),
        token([1100, 850, 120], [100, 50, 20]),
        metadata("child", "parent"),
        token([1100, 850, 120], [100, 50, 20]),
        token([0, 0, 0], [0, 0, 0], context_size=400000),
        token([300, 200, 30], [100, 50, 10])])
    # Only the first counter is baselined from last; after reset retain all
    # cumulative requests, including a missing intermediate snapshot.
    assert summed(result) == [150, 0, 0, 250, 50]


def test_native_reset_before_first_native_counter_clears_inherited_baseline(tmp_path):
    parent_event = token([100, 80, 10], [100, 80, 10], "2026-07-01T01:00:00Z")
    parent = scan(tmp_path / "parent.jsonl", [metadata("parent"), context(), parent_event])
    child = scan(tmp_path / "child.jsonl", [metadata("child", "parent", True), context(),
        parent_event, task(),
        token([0, 0, 0], [0, 0, 0], context_size=400000),
        token([300, 200, 30], [100, 50, 10])])
    result = extract.reconcile_codex_results({"parent.jsonl": parent, "child.jsonl": child})["child"][1]
    # The explicit native reset proves a zero baseline. Missing intermediate
    # snapshots account for total > last here; it cannot be inherited history.
    assert summed(result) == [100, 0, 0, 200, 30]
    assert result["accounting"]["inheritedBaselineTokens"] == 0
    assert result["accounting"]["unresolvedReasons"] == ["delta_last_mismatch"]


def test_unresolved_and_legacy_rows_still_publish(tmp_path):
    child = scan(tmp_path / "c.jsonl", [metadata("child", "missing"), context(),
        token([100, 80, 10])])
    legacy = {"daily": {"2026-07-01": {MODEL: [10, 0, 0, 20, 3]}},
              "_cache": {"present": False, "algo": 1}}
    daily = extract.DailyUsage()
    extract.aggregate_codex({"c.jsonl": child, "rotated.jsonl": legacy}, daily, {})
    assert total_daily(daily) == [30, 0, 0, 100, 13]
    assert daily.accounting["codex"] == {
        "unresolvedFiles": 1, "unresolvedTokens": 110, "legacyCacheOnlyTokens": 33,
        "closedFiles": 0}


@pytest.mark.parametrize("listed", [False, True])
def test_cache_only_old_algorithm_is_preserved(tmp_path, monkeypatch, listed):
    monkeypatch.setattr(extract, "CACHE_DB", tmp_path / "cache.sqlite")
    con = extract._cache_conn()
    result = {"daily": {"2026-07-01": {MODEL: [10, 0, 0, 20, 3]}}}
    gone = str(tmp_path / "gone.jsonl")
    con.execute("INSERT INTO files VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (gone, "gone", "codex", 10, 1, 0, json.dumps(result), 1))
    con.commit()
    files = [gone] if listed else []    # listed: it went between the listing and stat()
    results = extract._scan_with_cache(
        con, "codex", files, extract.scan_codex_file, algo=extract.CODEX_SCAN_ALGO, may_open=set(files))
    daily = extract.DailyUsage()
    extract.aggregate_codex(results, daily, {})
    assert total_daily(daily) == [10, 0, 0, 20, 3]
    assert daily.accounting["codex"]["legacyCacheOnlyTokens"] == 33
    assert json.loads(con.execute("SELECT result FROM files").fetchone()[0]) == result
    con.close()


def test_cached_child_reconciles_when_parent_appears_without_child_rescan(tmp_path, monkeypatch):
    child_path = tmp_path / "child.jsonl"
    child = scan(child_path, [metadata("child", "parent", True), context(),
        token([100, 80, 10], [100, 80, 10], "2026-07-02T00:00:01Z"),
        task(), token([150, 100, 15], [50, 20, 5])])
    monkeypatch.setattr(extract, "CACHE_DB", tmp_path / "cache.sqlite")
    con = extract._cache_conn()
    stat = child_path.stat()
    serialized = json.dumps(child)
    con.execute("INSERT INTO files VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (str(child_path), "child", "codex", stat.st_size, stat.st_mtime,
                 1, serialized, extract.CODEX_SCAN_ALGO))
    con.commit()

    def must_not_scan(path):
        pytest.fail(f"unchanged child was rescanned: {path}")

    cached = extract._scan_with_cache(con, "codex", [str(child_path)], must_not_scan, may_open={str(child_path)},
                                      algo=extract.CODEX_SCAN_ALGO)
    assert summed(extract.reconcile_codex_results(cached)["child"][1]) == [50, 0, 0, 100, 15]
    parent = scan(tmp_path / "parent.jsonl", [metadata("parent"), context(),
        token([100, 80, 10], [100, 80, 10], "2026-07-01T01:00:00Z")])
    cached["parent.jsonl"] = parent
    assert summed(extract.reconcile_codex_results(cached)["child"][1]) == [30, 0, 0, 20, 5]
    assert con.execute("SELECT result FROM files").fetchone()[0] == serialized
    con.close()


def test_current_algorithm_cache_only_tokens_are_also_unverified(tmp_path):
    child = scan(tmp_path / "child.jsonl", [metadata("child"), context(),
        token([100, 80, 10], [100, 80, 10])])
    child["_cache"] = {"present": False, "algo": extract.CODEX_SCAN_ALGO}
    daily = extract.DailyUsage()
    extract.aggregate_codex({"child.jsonl": child}, daily, {})
    assert total_daily(daily) == [20, 0, 0, 80, 10]
    assert daily.accounting["codex"]["legacyCacheOnlyTokens"] == 110


def test_equal_completeness_stem_dedup_does_not_depend_on_archive_home(tmp_path):
    a = scan(tmp_path / "a.jsonl", [metadata("session"), context(),
        token([100, 80, 10], [100, 80, 10])])
    b = copy.deepcopy(a)
    for event in b["token_stream"]:
        event[1] = "gpt-6-astra"
    b = extract._reconcile_codex_result(b)
    # A copied path can contain a different model annotation. Choosing a
    # winner must depend on retained evidence rather than its home name.
    first, second = extract.DailyUsage(), extract.DailyUsage()
    extract.aggregate_codex({"a/sessions/same.jsonl": a,
                             "b/archived_sessions/same.jsonl": b}, first, {})
    extract.aggregate_codex({"b/archived_sessions/same.jsonl": a,
                             "a/sessions/same.jsonl": b}, second, {})
    assert first == second
    assert first.codex_costs == second.codex_costs


def test_parent_prefix_matches_reset_epochs_and_repeated_snapshots(tmp_path):
    history = [token([100, 80, 10], [100, 80, 10], "2026-07-01T01:00:00Z"),
               token([100, 80, 10], [100, 80, 10], "2026-07-01T01:01:00Z"),
               token([0, 0, 0], [0, 0, 0], "2026-07-01T02:00:00Z", context_size=400000),
               token([200, 150, 20], [200, 150, 20], "2026-07-01T03:00:00Z")]
    parent = scan(tmp_path / "parent.jsonl", [metadata("parent"), context(), *history])
    copied = copy.deepcopy(history)
    for i, event in enumerate(copied):
        event["timestamp"] = f"2026-07-02T00:00:{i:02d}Z"
    child = scan(tmp_path / "child.jsonl", [metadata("child", "parent", True),
        context(), *copied, task(), token([250, 170, 25], [50, 20, 5]),
        token([0, 0, 0], [0, 0, 0], context_size=400000),
        token([300, 220, 30], [300, 220, 30])])
    results = extract.reconcile_codex_results({"parent.jsonl": parent, "child.jsonl": child})
    assert summed(results["child"][1]) == [110, 0, 0, 240, 35]
    assert results["child"][1]["accounting"]["unresolvedReasons"] == []


def test_malformed_optional_snapshot_fields_do_not_stop_publication(tmp_path):
    bad_task = task()
    bad_task["payload"]["started_at"] = "nan"
    bad_last = token([100, 80, 10])
    bad_last["payload"]["info"]["last_token_usage"] = [1]
    result = scan(tmp_path / "bad.jsonl", [metadata("root"), context(), bad_task, bad_last])
    assert summed(result) == [20, 0, 0, 80, 10]
    assert result["events"][0][3] is None
    assert result["accounting"]["unresolvedReasons"] == ["missing_request_usage"]


def test_invalid_event_date_reports_uncertainty_without_blocking_build(tmp_path):
    import build_usage
    result = scan(tmp_path / "dates.jsonl", [metadata("root"), context(),
        token([100, 80, 10], [100, 80, 10], "2026-07-02T00:00:00Z"),
        token([200, 160, 20], [100, 80, 10], "not-a-date")])
    daily = extract.DailyUsage()
    extract.aggregate_codex({"dates.jsonl": result}, daily, {})
    output = build_usage.build(daily, {}, {}, {})
    assert len(output["daily"]) == 1
    assert output["daily"][0]["date"] == "2026-07-02"
    assert output["accounting"]["codex"]["unresolvedTokens"] == 110
    assert result["accounting"]["unresolvedReasons"] == ["invalid_event_timestamp"]


@st.composite
def request(draw):
    fresh = draw(st.integers(0, 20000))
    cached = draw(st.integers(0, 20000))
    output = draw(st.integers(1, 5000))
    return [fresh + cached, cached, output]


@settings(max_examples=150, deadline=None)
@given(parent_requests=st.lists(request(), min_size=1, max_size=12),
       child_requests=st.lists(request(), min_size=1, max_size=8),
       data=st.data(), spawn=st.booleans())
def test_parent_plus_child_equals_native_and_is_independent_of_home_and_order(
        parent_requests, child_requests, data, spawn):
    prefix = data.draw(st.integers(0, len(parent_requests)))
    parent_events = []
    cumulative = [0, 0, 0]
    for i, usage in enumerate(parent_requests):
        cumulative = [a + b for a, b in zip(cumulative, usage)]
        parent_events.append(token(cumulative[:], usage, f"2026-07-01T01:{i:02d}:00Z"))
    child_events = copy.deepcopy(parent_events[:prefix])
    for i, event in enumerate(child_events):
        event["timestamp"] = f"2026-07-02T00:00:{i:02d}Z"
    cumulative = [sum(r[i] for r in parent_requests[:prefix]) for i in range(3)]
    child_events.append(task())
    for i, usage in enumerate(child_requests):
        cumulative = [a + b for a, b in zip(cumulative, usage)]
        child_events.append(token(cumulative[:], usage, f"2026-07-02T01:{i:02d}:01Z"))
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        p = scan(root / "a/sessions/parent.jsonl", [metadata("parent"), context(), *parent_events])
        c = scan(root / "b/archived_sessions/child.jsonl", [metadata("child", "parent", spawn), context(), *child_events])
        a = extract.DailyUsage()
        b = extract.DailyUsage()
        # Same stems moved to different homes, reversed iteration, duplicate
        # retained cache path: all paths contribute exactly once.
        extract.aggregate_codex({"a/parent.jsonl": p, "b/child.jsonl": c}, a, {})
        extract.aggregate_codex({"z/child.jsonl": c, "y/parent.jsonl": p, "old/child.jsonl": c}, b, {})
        assert a == b
        assert a.codex_costs == b.codex_costs
        expected = [sum(r[i] for r in parent_requests + child_requests) for i in range(3)]
        assert total_daily(a) == extract._codex_vector(expected)


@settings(max_examples=150, deadline=None)
@given(baseline=request(), native=request())
def test_inherited_initial_baseline_is_never_counted(baseline, native):
    with tempfile.TemporaryDirectory() as directory:
        total = [a + b for a, b in zip(baseline, native)]
        result = scan(Path(directory) / "child.jsonl", [metadata("child", "missing", True),
                     context(), token(total, native)])
        assert summed(result) == extract._codex_vector(native)


def ccusage_documented_prefix(parent, child):
    """v20.0.24 parser.rs replay state on its exact, fully observed domain.

    Changed totals select last usage; equal totals emit no usage. Matching
    initial usage tuples are dropped against the parent's emitted prefix.
    No timestamp-burst fallback is needed for these fixtures.
    """
    def emitted(events):
        previous = None
        out = []
        for event in events:
            info = event["payload"]["info"]
            total = info["total_token_usage"]
            if total != previous:
                out.append(info["last_token_usage"])
            previous = total
        return out
    p, c = emitted(parent), emitted(child)
    matched = 0
    while matched < min(len(p), len(c)) and p[matched] == c[matched]:
        matched += 1
    return [sum(u[k] for u in p + c[matched:]) for k in
            ("input_tokens", "cached_input_tokens", "output_tokens")]


@pytest.mark.parametrize("spawn", [False, True])
def test_differential_ccusage_documented_exact_prefix_rule(tmp_path, spawn):
    p_events = [token([100, 70, 10], [100, 70, 10], "2026-07-01T01:00:00Z"),
                token([300, 200, 30], [200, 130, 20], "2026-07-01T02:00:00Z")]
    c_events = copy.deepcopy(p_events)
    for i, event in enumerate(c_events):
        event["timestamp"] = f"2026-07-02T00:00:{i:02d}Z"
    c_events += [token([350, 220, 35], [50, 20, 5]), token([350, 220, 35], [50, 20, 5])]
    p = scan(tmp_path / "parent.jsonl", [metadata("parent"), context(), *p_events])
    c = scan(tmp_path / "child.jsonl", [metadata("child", "parent", spawn), context(), *c_events])
    daily = extract.DailyUsage()
    extract.aggregate_codex({"parent.jsonl": p, "child.jsonl": c}, daily, {})
    assert total_daily(daily) == extract._codex_vector(ccusage_documented_prefix(p_events, c_events))
