"""Unit tests for the usage-extraction accounting rules."""

import json
import sqlite3
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import extract
from extract import (
    N_FIELDS,
    cost_usd,
    resolve_price,
    scan_claude_file,
    scan_codex_file,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "codex"


def _codex_line(ts, inp, cached, out, event_type="token_count"):
    return json.dumps({
        "timestamp": ts,
        "type": "event_msg",
        "payload": {
            "type": event_type,
            "info": {
                "total_token_usage": {
                    "input_tokens": inp,
                    "cached_input_tokens": cached,
                    "output_tokens": out,
                    "total_tokens": inp + out,
                }
            },
        },
    })


def _rate_limit_line(ts, totals=None):
    """token_count heartbeat with no usage components."""
    info = {"rate_limits": {"primary_used_percent": 50}}
    if totals is not None:
        info["total_token_usage"] = totals
    return json.dumps({
        "timestamp": ts,
        "type": "event_msg",
        "payload": {"type": "token_count", "info": info},
    })


def _task_started(ts, started_at):
    return json.dumps({
        "timestamp": ts,
        "type": "event_msg",
        "payload": {"type": "task_started", "turn_id": "t1",
                    "started_at": started_at},
    })


def _turn_context(ts, model):
    return json.dumps({
        "timestamp": ts,
        "type": "turn_context",
        "payload": {"model": model},
    })


def _session_meta(ts, source="vscode", sid="abc", forked_from=None):
    payload = {"id": sid, "timestamp": ts, "source": source,
               "originator": "Codex Desktop"}
    if forked_from is not None:
        payload["forked_from_id"] = forked_from
    return json.dumps({"timestamp": ts, "type": "session_meta",
                       "payload": payload})


def _epoch(ts):
    return int(datetime.fromisoformat(ts.replace("Z", "+00:00"))
               .astimezone(timezone.utc).timestamp())


def write_lines(path, lines):
    path.write_text("\n".join(lines) + "\n")


class TestCodexScanner:
    def test_fresh_session_counts_full_totals_per_event_date(self, tmp_path):
        f = tmp_path / "rollout-fresh.jsonl"
        write_lines(f, [
            _session_meta("2026-06-30T23:00:00.000Z"),
            _turn_context("2026-06-30T23:00:00.100Z", "gpt-5.5"),
            _codex_line("2026-06-30T23:01:00.000Z", 1000, 600, 50),
            _codex_line("2026-07-01T01:00:00.000Z", 3000, 2400, 120),
        ])
        res = scan_codex_file(str(f))
        june = res["daily"]["2026-06-30"]["gpt-5.5"]
        july = res["daily"]["2026-07-01"]["gpt-5.5"]
        # june: fresh=1000-600=400, cached=600, out=50
        assert june == [400, 0, 0, 600, 50]
        # july delta: input 2000 (cached 1800 -> fresh 200), out 70
        assert july == [200, 0, 0, 1800, 70]

    def test_fresh_same_second_burst_is_counted(self, tmp_path):
        # Same-second timing alone is NOT replay evidence: a fresh session
        # writing several counters inside one second keeps all its work
        # (the old ccusage-style heuristic wrongly discarded this).
        f = tmp_path / "rollout-burst.jsonl"
        sec = "2026-06-08T11:39:04"
        write_lines(f, [
            _session_meta(sec + ".000Z", sid="fresh-thread"),
            _turn_context(sec + ".050Z", "gpt-5.5"),
            _codex_line(sec + ".100Z", 1000, 600, 50),
            _codex_line(sec + ".500Z", 2000, 1400, 90),
            _codex_line(sec + ".900Z", 3000, 2400, 120),
        ])
        res = scan_codex_file(str(f))
        assert res["daily"] == {
            "2026-06-08": {"gpt-5.5": [600, 0, 0, 2400, 120]}
        }

    def test_structural_replay_skipped_but_baselines_deltas(self, tmp_path):
        # Copied prefix spanning multiple wall-clock seconds: identified by
        # leaf/ancestor session_meta adjacency, ended by the first
        # task_started whose started_at agrees with its own outer clock.
        f = tmp_path / "rollout-replay.jsonl"
        boundary_ts = "2026-06-08T12:00:00.000Z"
        write_lines(f, [
            _session_meta("2026-06-08T11:39:04.000Z", sid="leaf",
                          forked_from="parent"),
            _session_meta("2026-06-08T11:39:04.001Z", sid="parent"),
            _turn_context("2026-06-08T11:39:04.100Z", "gpt-5.5"),
            # replayed history: re-stamped outer clocks, stale started_at
            _task_started("2026-06-08T11:39:04.200Z",
                          _epoch("2026-04-01T00:00:00.000Z")),
            _codex_line("2026-06-08T11:39:04.300Z", 10_000, 8_000, 500),
            _codex_line("2026-06-08T11:39:05.400Z", 500_000, 400_000, 9_000),
            _codex_line("2026-06-08T11:39:07.500Z", 1_000_000, 800_000, 20_000),
            # native boundary: started_at == outer clock
            _task_started(boundary_ts, _epoch(boundary_ts)),
            _codex_line("2026-06-08T12:01:00.000Z", 1_050_000, 840_000, 21_000),
        ])
        res = scan_codex_file(str(f))
        assert list(res["daily"].keys()) == ["2026-06-08"]
        live = res["daily"]["2026-06-08"]["gpt-5.5"]
        # only the post-replay delta: input 50k (cached 40k), out 1k
        assert live == [10_000, 0, 0, 40_000, 1_000]

    def test_fork_metadata_without_adjacent_parent_meta_is_fresh(self, tmp_path):
        # forked_from_id alone is not enough: fresh child threads carry it
        # with no copied prefix. Everything counts.
        f = tmp_path / "rollout-child.jsonl"
        sec = "2026-06-08T11:39:04"
        write_lines(f, [
            _session_meta(sec + ".000Z", sid="child", forked_from="parent"),
            _turn_context(sec + ".050Z", "gpt-5.5"),
            _codex_line(sec + ".100Z", 1000, 600, 50),
            _codex_line(sec + ".900Z", 2000, 1400, 90),
        ])
        res = scan_codex_file(str(f))
        assert res["daily"] == {
            "2026-06-08": {"gpt-5.5": [600, 0, 0, 1400, 90]}
        }

    def test_replay_without_native_boundary_contributes_nothing(self, tmp_path):
        # A structurally identified snapshot still being written (no
        # clock-agreeing task_started yet) is inherited in full.
        f = tmp_path / "rollout-snapshot.jsonl"
        write_lines(f, [
            _session_meta("2026-06-08T11:39:04.000Z", sid="leaf",
                          forked_from="parent"),
            _session_meta("2026-06-08T11:39:04.001Z", sid="parent"),
            _task_started("2026-06-08T11:39:04.200Z",
                          _epoch("2026-04-01T00:00:00.000Z")),
            _codex_line("2026-06-08T11:39:04.300Z", 10_000, 8_000, 500),
            _codex_line("2026-06-08T11:39:06.400Z", 500_000, 400_000, 9_000),
        ])
        res = scan_codex_file(str(f))
        assert res["daily"] == {}

    def test_explicit_reset_starts_new_epoch_and_epochs_are_summed(self, tmp_path):
        f = tmp_path / "rollout-reset.jsonl"
        write_lines(f, [
            _session_meta("2026-05-01T00:00:00.000Z"),
            _turn_context("2026-05-01T00:00:00.100Z", "gpt-5.5"),
            _codex_line("2026-05-01T01:00:00.000Z", 1000, 800, 100),
            _codex_line("2026-05-01T02:00:00.000Z", 0, 0, 0),  # explicit reset
            _codex_line("2026-05-01T03:00:00.000Z", 900, 700, 60),
        ])
        res = scan_codex_file(str(f))
        v = res["daily"]["2026-05-01"]["gpt-5.5"]
        # epoch 1: fresh 200, cached 800, out 100
        # epoch 2 (post-reset counts from zero): fresh 200, cached 700, out 60
        assert v == [400, 0, 0, 1500, 160]

    def test_partial_wobble_clamps_within_epoch(self, tmp_path):
        # A downward dip that is not an explicit all-zero vector is
        # telemetry noise: clamps to zero, creates no epoch, never
        # double-counts when the counter recovers.
        f = tmp_path / "rollout-wobble.jsonl"
        write_lines(f, [
            _session_meta("2026-05-01T00:00:00.000Z"),
            _turn_context("2026-05-01T00:00:00.100Z", "gpt-5.5"),
            _codex_line("2026-05-01T01:00:00.000Z", 1000, 800, 100),
            _codex_line("2026-05-01T02:00:00.000Z", 900, 700, 90),   # wobble
            _codex_line("2026-05-01T03:00:00.000Z", 1000, 800, 100),  # recover
        ])
        res = scan_codex_file(str(f))
        assert res["daily"]["2026-05-01"]["gpt-5.5"] == [200, 0, 0, 800, 100]

    def test_reset_inside_replay_baselines_terminal_epoch(self, tmp_path):
        # A reset within the copied prefix: only the terminal inherited
        # epoch baselines the native continuation.
        f = tmp_path / "rollout-replay-reset.jsonl"
        boundary_ts = "2026-06-08T12:00:00.000Z"
        write_lines(f, [
            _session_meta("2026-06-08T11:39:04.000Z", sid="leaf",
                          forked_from="parent"),
            _session_meta("2026-06-08T11:39:04.001Z", sid="parent"),
            _turn_context("2026-06-08T11:39:04.100Z", "gpt-5.5"),
            _codex_line("2026-06-08T11:39:04.300Z", 1000, 800, 100),
            _codex_line("2026-06-08T11:39:05.000Z", 0, 0, 0),  # replayed reset
            _codex_line("2026-06-08T11:39:06.000Z", 500, 400, 50),
            _task_started(boundary_ts, _epoch(boundary_ts)),
            _codex_line("2026-06-08T12:01:00.000Z", 600, 450, 70),
        ])
        res = scan_codex_file(str(f))
        # native deltas vs terminal inherited epoch (500/400/50):
        # input 100 (cached 50 -> fresh 50), out 20
        assert res["daily"] == {
            "2026-06-08": {"gpt-5.5": [50, 0, 0, 50, 20]}
        }

    def test_rate_limit_heartbeats_neither_reset_nor_contribute(self, tmp_path):
        f = tmp_path / "rollout-heartbeat.jsonl"
        write_lines(f, [
            _session_meta("2026-05-01T00:00:00.000Z"),
            _turn_context("2026-05-01T00:00:00.100Z", "gpt-5.5"),
            _codex_line("2026-05-01T01:00:00.000Z", 1000, 800, 100),
            # no total_token_usage at all
            _rate_limit_line("2026-05-01T01:30:00.000Z"),
            # total_token_usage present but without any component key
            _rate_limit_line("2026-05-01T01:45:00.000Z",
                             totals={"total_tokens": 5}),
            _codex_line("2026-05-01T02:00:00.000Z", 1100, 850, 120),
        ])
        res = scan_codex_file(str(f))
        # e1: fresh 200, cached 800, out 100; e2 delta: fresh 50, cached 50,
        # out 20 — heartbeats created no zero-reset epoch in between.
        assert res["daily"]["2026-05-01"]["gpt-5.5"] == [250, 0, 0, 850, 120]

    def test_model_backfill_for_events_before_turn_context(self, tmp_path):
        f = tmp_path / "rollout-late-model.jsonl"
        write_lines(f, [
            _session_meta("2026-07-02T00:00:00.000Z"),
            _codex_line("2026-07-02T01:00:00.000Z", 1000, 0, 100),
            _turn_context("2026-07-02T01:00:01.000Z", "gpt-5.6-sol"),
            _codex_line("2026-07-02T02:00:00.000Z", 2000, 0, 200),
        ])
        res = scan_codex_file(str(f))
        assert set(res["daily"]["2026-07-02"].keys()) == {"gpt-5.6-sol"}

    def test_no_turn_context_uses_date_fallback(self, tmp_path):
        f = tmp_path / "rollout-nomodel.jsonl"
        write_lines(f, [
            _session_meta("2026-07-02T00:00:00.000Z"),
            _codex_line("2026-07-02T01:00:00.000Z", 1000, 0, 100),
        ])
        res = scan_codex_file(str(f))
        assert set(res["daily"]["2026-07-02"].keys()) == {"gpt-5.6-sol"}


class TestCodexFixtures:
    """Real-format fixtures mirrored from logpile tests/fixtures/codex/."""

    def test_replay_multisecond_counts_only_native_continuation(self):
        res = scan_codex_file(str(FIXTURES / "replay-multisecond.jsonl"))
        # 236.7M inherited input folds into the baseline; only the native
        # delta (input 5000 / cached 3000 / out 500) counts.
        assert res["daily"] == {
            "2026-06-08": {"gpt-5.5": [2000, 0, 0, 3000, 500]}
        }

    def test_counter_reset_epochs_are_summed(self):
        res = scan_codex_file(str(FIXTURES / "counter-reset-epochs.jsonl"))
        assert res["daily"] == {
            "2026-05-01": {"gpt-5.5": [400, 0, 0, 1500, 160]}
        }

    def test_fresh_same_second_burst_is_kept(self):
        res = scan_codex_file(str(FIXTURES / "fresh-same-second.jsonl"))
        assert res["daily"] == {
            "2026-06-08": {"gpt-5.5": [600, 0, 0, 2400, 120]}
        }


def _claude_line(ts, model, mid, rid, inp, cw, cr, out, cc_breakdown=None):
    usage = {
        "input_tokens": inp,
        "cache_creation_input_tokens": cw,
        "cache_read_input_tokens": cr,
        "output_tokens": out,
    }
    if cc_breakdown:
        usage["cache_creation"] = cc_breakdown
    return json.dumps({
        "type": "assistant",
        "timestamp": ts,
        "requestId": rid,
        "message": {"id": mid, "model": model, "usage": usage},
    })


class TestClaudeScanner:
    def test_rows_and_5m_fallback(self, tmp_path):
        f = tmp_path / "session.jsonl"
        write_lines(f, [
            _claude_line("2026-07-02T10:00:00.000Z", "claude-fable-5",
                         "msg_1", "req_1", 100, 5000, 20000, 300),
        ])
        res = scan_claude_file(str(f))
        key, day, model, v = res["rows"][0]
        assert key == "msg_1:req_1"
        assert day == "2026-07-02"
        assert v == [100, 5000, 0, 20000, 300]  # no breakdown -> all 5m

    def test_1h_split(self, tmp_path):
        f = tmp_path / "session.jsonl"
        write_lines(f, [
            _claude_line("2026-07-02T10:00:00.000Z", "claude-opus-4-8",
                         "msg_2", "req_2", 10, 9000, 0, 50,
                         cc_breakdown={"ephemeral_5m_input_tokens": 1000,
                                       "ephemeral_1h_input_tokens": 8000}),
        ])
        (_, _, _, v), = scan_claude_file(str(f))["rows"]
        assert v == [10, 1000, 8000, 0, 50]

    def test_synthetic_model_skipped(self, tmp_path):
        f = tmp_path / "session.jsonl"
        write_lines(f, [
            _claude_line("2026-07-02T10:00:00.000Z", "<synthetic>",
                         "msg_3", "req_3", 10, 0, 0, 5),
        ])
        assert scan_claude_file(str(f))["rows"] == []


class TestClaudeSideCalls:
    """Calls that a request's top-level usage leaves out: an advisor's and a compaction's."""

    MAIN = {"type": "message", "input_tokens": 4, "cache_creation_input_tokens": 10,
            "cache_read_input_tokens": 900, "output_tokens": 26}
    ADVISOR = {"type": "advisor_message", "model": "claude-fable-5-2", "input_tokens": 176236,
               "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0, "output_tokens": 12059}
    COMPACTION = {"type": "compaction", "input_tokens": 180000, "cache_creation_input_tokens": 50,
                  "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 50},
                  "cache_read_input_tokens": 7, "output_tokens": 3500}

    def _line(self, iterations, mid="m1", rid="r1", speed=None, out=26, **message):
        line = json.loads(_claude_line("2026-12-28T10:00:00.000Z", "claude-opus-5-6", mid, rid, 4, 10, 900, out))
        line["message"]["usage"]["iterations"] = iterations
        if speed:
            line["message"]["usage"]["speed"] = speed
        return json.dumps(line)

    def _count(self, tmp_path, files):
        results = {}
        for name, lines in files.items():
            write_lines(tmp_path / name, lines)
            results[name] = scan_claude_file(str(tmp_path / name))
        daily = extract.DailyUsage()
        extract.aggregate_claude(extract.dedupe_claude_rows(results, lambda p: "human"), daily)
        return {m: list(v) for m, v in daily["2026-12-28"]["human"]["claude"].items()}

    def test_an_advisor_counts_under_its_own_model(self, tmp_path):
        assert self._count(tmp_path, {"a.jsonl": [self._line([self.MAIN, self.ADVISOR, self.MAIN])]}) == {
            "claude-opus-5-6": [4, 10, 0, 900, 26], "claude-fable-5-2": [176236, 0, 0, 0, 12059]}

    def test_snapshots_and_copies_count_each_call_once(self, tmp_path):
        done = self._line([self.MAIN, self.ADVISOR, self.MAIN, self.ADVISOR])
        lines = [self._line([self.MAIN], out=1), done, done]
        assert self._count(tmp_path, {"a.jsonl": lines, "resumed.jsonl": lines}) == {
            "claude-opus-5-6": [4, 10, 0, 900, 26], "claude-fable-5-2": [2 * 176236, 0, 0, 0, 2 * 12059]}

    def test_a_copy_made_by_a_compaction_adds_nothing(self, tmp_path):
        """Claude Code 2.1.321 repeats the last request in the continued file, with zeros at the top level only."""
        line = json.loads(self._line([self.MAIN, self.ADVISOR]))
        copy = json.loads(json.dumps(line))
        copy["message"]["usage"].update({
            "input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0,
            "cache_creation": {"ephemeral_5m_input_tokens": 10, "ephemeral_1h_input_tokens": 0}})
        for names in (("a.jsonl", "z.jsonl"), ("z.jsonl", "a.jsonl")):
            assert self._count(tmp_path, {names[0]: [json.dumps(line)], names[1]: [json.dumps(copy)]}) == {
                "claude-opus-5-6": [4, 10, 0, 900, 26], "claude-fable-5-2": [176236, 0, 0, 0, 12059]}

    def test_a_compactions_copy_alone_counts_what_it_shows(self, tmp_path):
        copy = json.loads(self._line([self.MAIN, self.ADVISOR]))
        copy["message"]["usage"].update({
            "input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0,
            "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 10}})
        assert self._count(tmp_path, {"a.jsonl": [json.dumps(copy)]}) == {
            "claude-opus-5-6": [0, 0, 10, 0, 0], "claude-fable-5-2": [176236, 0, 0, 0, 12059]}

    @pytest.mark.parametrize("gone, left", [("a", "z"), ("z", "a")])
    def test_a_compactions_copy_corrects_the_split_of_a_deleted_file(self, tmp_path, monkeypatch, gone, left):
        """Scans before v3 took all cache writes for 5-minute ones when the first part had none."""
        monkeypatch.setattr(extract, "CACHE_DB", tmp_path / "cache.sqlite")
        part = {"type": "message", "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 24000}}
        copy = json.loads(self._line([self.MAIN, self.ADVISOR, part]))
        copy["message"]["usage"].update(dict.fromkeys(
            ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"), 0))
        path = str(tmp_path / f"{left}.jsonl")
        write_lines(Path(path), [json.dumps(copy)])
        con = extract._cache_conn()
        old = json.dumps({"rows": [["m1:r1", "2026-12-28", "claude-opus-5-6", [4, 24000, 0, 0, 1000]]]})
        con.execute("INSERT INTO files VALUES (?, ?, 'claudecode', 1, 1.0, 1, ?, 2)", (str(tmp_path / f"{gone}.jsonl"), gone, old))
        con.commit()
        for _ in range(2):      # and again with the cache reopened, when no file is read
            results = extract._scan_with_cache(con, "claudecode", [path], scan_claude_file, 1,
                                               algo=extract.CLAUDE_SCAN_ALGO, may_open={path})
            picked = extract.dedupe_claude_rows(results, lambda p: "human")
            assert {key: row[3] for key, row in picked.items()} == {
                "m1:r1": [4, 0, 24000, 0, 1000], "m1#0": [176236, 0, 0, 0, 12059]}
            con.close()
            con = extract._cache_conn()
        con.close()

    @pytest.mark.parametrize("splits, expected", [
        ([(0, 1508), (0, 903)], [0, 2411]),         # as Claude Code writes it: the top level has only the first
        ([(0, 1508), (903, 0)], [903, 1508]),
        ([(0, 1508), None], [903, 1508]),           # a part without one: the rest of the total at 5 minutes
        ([(0, 1508), (0, 9000)], [0, 2411]),        # never more than the total
        ([(0, 0), (0, 0)], [903, 1508]),            # parts that show less than the top level
        ([(), ()], [903, 1508]),
        ([("?", None), (None, "?")], [903, 1508]),
    ])
    def test_cache_writes_after_an_advisors_call_count(self, tmp_path, splits, expected):
        line = json.loads(_claude_line("2026-12-28T10:00:00.000Z", "claude-opus-5-6", "m1", "r1", 4, 2411, 553892, 431))
        parts = [{"type": "message", "input_tokens": 2, "output_tokens": 1} for _ in splits]
        for part, split in zip(parts, splits):
            if split is not None:
                part["cache_creation"] = dict(zip(("ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens"), split))
        line["message"]["usage"].update(cache_creation={"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 1508},
                                        iterations=[parts[0], self.ADVISOR, parts[1]])
        counted = self._count(tmp_path, {"a.jsonl": [json.dumps(line)]})
        assert counted["claude-opus-5-6"] == [4, *expected, 553892, 431]
        assert counted["claude-fable-5-2"] == [176236, 0, 0, 0, 12059]

    @pytest.mark.parametrize("total, expected", [(0, [3, 7]), (None, [3, 7]), (10, [3, 7]), (6, [0, 6]), (12, [5, 7])])
    def test_the_total_of_the_cache_writes_counts(self, total, expected):
        """Without one, or with the zero in a compaction's copy, the split is all there is."""
        usage = {"cache_creation": {"ephemeral_5m_input_tokens": 3, "ephemeral_1h_input_tokens": 7}}
        if total is not None:
            usage["cache_creation_input_tokens"] = total
        assert extract._claude_vector(usage) == [0, *expected, 0, 0]

    def test_two_requests_count_their_calls_separately(self, tmp_path):
        lines = [self._line([self.MAIN, self.ADVISOR], mid=m, rid=r) for m, r in (("m1", "r1"), ("m2", "r2"))]
        assert self._count(tmp_path, {"a.jsonl": lines})["claude-fable-5-2"] == [2 * 176236, 0, 0, 0, 2 * 12059]

    def test_a_compaction_counts_under_the_requests_model(self, tmp_path):
        assert self._count(tmp_path, {"a.jsonl": [self._line([self.COMPACTION, self.MAIN])]}) == {
            "claude-opus-5-6": [180004, 10, 50, 907, 3526]}
        assert set(self._count(tmp_path, {"b.jsonl": [self._line([self.COMPACTION], speed="fast")]})) == {
            "claude-opus-5-6-fast"}
        named = {**self.COMPACTION, "model": "claude-opus-5-6"}
        assert set(self._count(tmp_path, {"c.jsonl": [self._line([named], speed="fast")]})) == {
            "claude-opus-5-6-fast"}

    @pytest.mark.parametrize("without", [{"a.jsonl", "b.jsonl"}, {"a.jsonl"}, {"b.jsonl"}])
    @pytest.mark.parametrize("one_file", [False, True])
    @pytest.mark.parametrize("outputs", [(26, 26), (1, 26), (26, 1)])
    def test_records_without_a_request_id_share_the_message(self, tmp_path, without, one_file, outputs):
        files = {}
        for name, out in zip(("a.jsonl", "b.jsonl"), outputs):
            line = json.loads(self._line([self.MAIN, self.ADVISOR], out=out))
            line["uuid"] = name
            if name in without:
                del line["requestId"]
            files.setdefault("a.jsonl" if one_file else name, []).append(json.dumps(line))
        assert self._count(tmp_path, files) == {
            "claude-opus-5-6": [4, 10, 0, 900, 26], "claude-fable-5-2": [176236, 0, 0, 0, 12059]}

    def test_a_record_without_a_request_id_never_joins_two_requests(self):
        rows = [[key, "2026-12-28", "claude-opus-5-6", [n, 0, 0, 0, n]]
                for n, key in enumerate(("m1", "m1:r1", "m1:r2", "m2:r3", "m2", "m3", "uuid", "a.jsonl:7"), 1)]
        for order in (rows, rows[::-1]):
            picked = extract.dedupe_claude_rows({"a": {"rows": order}}, lambda p: "human")
            assert {key: row[3][0] for key, row in picked.items()} == {
                "m1": 1, "m1:r1": 2, "m1:r2": 3, "m2:r3": 5, "m3": 6, "uuid": 7, "a.jsonl:7": 8}

    def test_an_advisor_has_its_own_speed(self, tmp_path):
        fast = {**self.ADVISOR, "speed": "fast"}
        assert set(self._count(tmp_path, {"a.jsonl": [self._line([self.ADVISOR], speed="fast")]})) == {
            "claude-opus-5-6-fast", "claude-fable-5-2"}
        assert set(self._count(tmp_path, {"b.jsonl": [self._line([fast])]})) == {
            "claude-opus-5-6", "claude-fable-5-2-fast"}

    def test_an_advisor_without_a_model_is_reported_not_guessed(self, tmp_path):
        nameless = {k: v for k, v in self.ADVISOR.items() if k != "model"}
        assert self._count(tmp_path, {"a.jsonl": [self._line([nameless])]})["(unknown)"] == [176236, 0, 0, 0, 12059]

    @pytest.mark.parametrize("iterations", [
        None, [], "x", [None, 3], [{"type": []}, {"type": {}}, {}], [MAIN, MAIN], [MAIN, {**MAIN, "type": "fallback_message", "model": "claude-opus-5-5"}]])
    def test_the_rest_is_in_the_top_level_already(self, tmp_path, iterations):
        assert self._count(tmp_path, {"a.jsonl": [self._line(iterations)]}) == {"claude-opus-5-6": [4, 10, 0, 900, 26]}

    @pytest.mark.parametrize("odd", ["?", None, [], {}, 1.5, True, -3])
    def test_a_counter_that_is_no_number_counts_as_zero(self, tmp_path, odd):
        advisor = {**self.ADVISOR, "input_tokens": odd, "cache_read_input_tokens": odd, "cache_creation": odd}
        assert self._count(tmp_path, {"a.jsonl": [self._line([self.MAIN, advisor])]}) == {
            "claude-opus-5-6": [4, 10, 0, 900, 26], "claude-fable-5-2": [0, 0, 0, 0, 12059]}

    @pytest.mark.parametrize("model", [None, "", [], {}])
    def test_an_advisor_with_an_odd_model_is_reported_too(self, tmp_path, model):
        assert self._count(tmp_path, {"a.jsonl": [self._line([{**self.ADVISOR, "model": model}])]}) == {
            "claude-opus-5-6": [4, 10, 0, 900, 26], "(unknown)": [176236, 0, 0, 0, 12059]}

    @pytest.mark.parametrize("before, now, expected", [
        ([4, 24000, 0, 0, 1000], [4, 0, 24000, 0, 1000], [4, 0, 24000, 0, 1000]),   # all of them after the call
        ([4, 0, 15000, 0, 1000], [4, 0, 24000, 0, 1], [4, 0, 24000, 0, 1000]),      # and only a snapshot is left
        ([4, 0, 15000, 0, 1000], [0, 0, 0, 0, 0], [4, 0, 15000, 0, 1000]),          # or a compaction's copy
    ])
    def test_a_deleted_file_of_the_version_before_adds_what_only_it_has(self, before, now, expected):
        rows = {name: {"rows": [["m1:r1", "2026-12-28", "claude-opus-5-6", v]]}
                for name, v in (("gone", before), ("left", now))}
        for names in (("gone", "left"), ("left", "gone")):
            results = {str(n): rows[name] for n, name in enumerate(names)}
            assert extract.dedupe_claude_rows(results, lambda p: "human") == {
                "m1:r1": ("2026-12-28", "human", "claude-opus-5-6", expected)}

    def test_a_file_of_the_version_before_is_read_again(self, tmp_path):
        """And one that is gone keeps its earlier result."""
        path = tmp_path / "a.jsonl"
        write_lines(path, [self._line([self.MAIN, self.ADVISOR])])
        gone = str(tmp_path / "gone.jsonl")
        con = sqlite3.connect(":memory:")
        con.execute("CREATE TABLE files (path TEXT PRIMARY KEY, stem TEXT, client TEXT, size INTEGER, "
                    "mtime REAL, present INTEGER, result TEXT, algo INTEGER)")
        st = path.stat()
        old = json.dumps({"rows": [["m1:r1", "2026-12-28", "claude-opus-5-6", [4, 10, 0, 900, 26]]]})
        for p, size, mtime in ((str(path), st.st_size, st.st_mtime), (gone, 1, 1.0)):
            con.execute("INSERT INTO files VALUES (?, ?, 'claudecode', ?, ?, 1, ?, ?)",
                        (p, Path(p).stem, size, mtime, old, extract.CLAUDE_SCAN_ALGO - 1))
        results = extract._scan_with_cache(con, "claudecode", [str(path)], scan_claude_file, 1,
                                           algo=extract.CLAUDE_SCAN_ALGO, may_open={str(path)})
        assert [row[2] for row in results[str(path)]["rows"]] == ["claude-opus-5-6", "claude-fable-5-2"]
        assert [row[2] for row in results[gone]["rows"]] == ["claude-opus-5-6"]


class TestClaudeDedup:
    def test_stream_snapshots_last_wins(self, tmp_path):
        # Subagent transcripts emit several records per API request: the
        # first is the message_start placeholder (output_tokens ~1), the
        # last normally carries the billed totals, and it must win.
        f = tmp_path / "agent-a1.jsonl"
        write_lines(f, [
            _claude_line("2026-07-02T10:00:00.000Z", "claude-fable-5",
                         "msg_1", "req_1", 100, 5000, 20000, 1),
            _claude_line("2026-07-02T10:00:05.000Z", "claude-fable-5",
                         "msg_1", "req_1", 100, 5000, 20000, 87),
        ])
        results = {str(f): scan_claude_file(str(f))}
        picked = extract.dedupe_claude_rows(results, lambda p: "human")
        (day, origin, model, v), = picked.values()
        assert v == [100, 5000, 0, 20000, 87]

    def test_cross_file_resume_copy_counted_once(self, tmp_path):
        line = _claude_line("2026-07-02T10:00:00.000Z", "claude-fable-5",
                            "msg_1", "req_1", 100, 0, 0, 50)
        f1 = tmp_path / "a-original.jsonl"
        f2 = tmp_path / "b-resumed-copy.jsonl"
        write_lines(f1, [line])
        write_lines(f2, [line])
        results = {str(f1): scan_claude_file(str(f1)),
                   str(f2): scan_claude_file(str(f2))}
        picked = extract.dedupe_claude_rows(results, lambda p: "human")
        assert len(picked) == 1
        (_, _, _, v), = picked.values()
        assert v == [100, 0, 0, 0, 50]


class TestPricing:
    def test_recent_opus_is_not_legacy_opus(self):
        assert resolve_price("claude-opus-4-8")["input"] == 5.0
        assert resolve_price("claude-opus-4-1-20250805")["input"] == 15.0

    def test_fable_and_sol_priced(self):
        assert resolve_price("claude-fable-5")["input"] == 10.0
        assert resolve_price("gpt-5.6-sol")["cached"] == 0.50

    def test_sonnet_5_vs_sonnet_4(self):
        assert resolve_price("claude-sonnet-5")["input"] == 2.0
        assert resolve_price("claude-sonnet-4-6")["input"] == 3.0

    def test_dateversioned_id_collapses_to_tier(self):
        assert resolve_price("gpt-5.4-2026-03-05")["input"] == 2.5

    def test_unknown_unpriced(self):
        assert resolve_price("mystery-model")["source"] == "unpriced"

    def test_cost_vector(self):
        # 1M of each bucket on fable-5: 10 + 12.5 + 20 + 1 + 50
        v = [1_000_000] * N_FIELDS
        assert cost_usd("claude-fable-5", v) == pytest.approx(93.5)


class TestSeedMerge:
    def test_seed_wins_when_day_total_larger(self, tmp_path, monkeypatch):
        seed = {
            "cutoff": "2026-07-12",
            "daily": {"2026-04-01": {"claude-opus-4-6": {
                "human": [100, 0, 900, 50]}}},
        }
        p = tmp_path / "seed.json"
        p.write_text(json.dumps(seed))
        monkeypatch.setattr(extract, "SEED_PATH", p)
        daily = defaultdict(extract._new_day)
        daily["2026-04-01"]["human"]["claude"]["claude-opus-4-6"] = [10, 0, 0, 90, 5]
        extract._merge_seed(daily)
        assert daily["2026-04-01"]["human"]["claude"]["claude-opus-4-6"] == \
            [100, 0, 0, 900, 50]

    def test_scan_wins_when_day_total_larger(self, tmp_path, monkeypatch):
        seed = {
            "cutoff": "2026-07-12",
            "daily": {"2026-05-05": {"claude-opus-4-7": {
                "human": [10, 0, 90, 5]}}},
        }
        p = tmp_path / "seed.json"
        p.write_text(json.dumps(seed))
        monkeypatch.setattr(extract, "SEED_PATH", p)
        daily = defaultdict(extract._new_day)
        daily["2026-05-05"]["human"]["claude"]["claude-opus-4-7"] = [100, 50, 0, 900, 50]
        extract._merge_seed(daily)
        assert daily["2026-05-05"]["human"]["claude"]["claude-opus-4-7"] == \
            [100, 50, 0, 900, 50]

    def test_day_level_replacement_no_cross_model_double_count(
        self, tmp_path, monkeypatch
    ):
        # Ledger attributes a session's tokens to ONE model; the scan
        # splits by per-message model. A winning seed day must replace
        # the day wholesale — mixing seed cells with leftover scan cells
        # for other models would count the same tokens twice.
        seed = {
            "cutoff": "2026-07-12",
            "daily": {"2026-06-01": {"claude-fable-5": {
                "human": [0, 0, 1000, 100]}}},
        }
        p = tmp_path / "seed.json"
        p.write_text(json.dumps(seed))
        monkeypatch.setattr(extract, "SEED_PATH", p)
        daily = defaultdict(extract._new_day)
        daily["2026-06-01"]["human"]["claude"]["claude-fable-5"] = [0, 0, 0, 700, 60]
        daily["2026-06-01"]["human"]["claude"]["claude-haiku-4-5"] = [0, 0, 0, 200, 20]
        extract._merge_seed(daily)
        assert dict(daily["2026-06-01"]["human"]["claude"]) == {
            "claude-fable-5": [0, 0, 0, 1000, 100]
        }
        assert dict(daily["2026-06-01"]["automated"]["claude"]) == {}


class TestCodexRoots:
    def test_lane_homes_are_found_at_any_depth_without_searching_sessions(self, tmp_path):
        lanes = tmp_path / "lanes"
        wanted = [
            "codex-1/sessions",
            "codex-1/archived_sessions",
            "codex-2/.codex/sessions",
            "codex-3/homes/a/.codex/archived_sessions",
        ]
        ignored = [
            "codex-1/sessions/2026/12/23/sessions",  # inside a session tree
            "codex-2/node_modules/pkg/sessions",
            "claude-1/sessions",  # not a Codex lane
        ]
        for folder in wanted + ignored:
            (lanes / folder).mkdir(parents=True)
        assert sorted(extract._lane_session_roots(lanes)) == sorted(lanes / w for w in wanted)
        assert extract._lane_session_roots(tmp_path / "absent") == []


def test_a_save_waits_for_readers_of_the_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(extract, "CACHE_DB", tmp_path / "scan-cache.sqlite")
    con = extract._cache_conn()
    assert con.execute("PRAGMA busy_timeout").fetchone()[0] >= 600_000
    con.close()
