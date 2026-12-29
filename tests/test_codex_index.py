"""Runs counted from Codex's index: made-up indexes and caches."""
import json
import re
import sqlite3
from datetime import datetime, timezone

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

import codex_index as tool
import extract

SOL, ASTRA = "gpt-6.1-sol", "gpt-6.3-astra"
at = lambda text: int(datetime.fromisoformat(text).replace(tzinfo=timezone.utc).timestamp())
name = lambda n: f"{n:08x}-0000-7000-8000-000000000000"


@pytest.fixture
def place(tmp_path, monkeypatch):
    """index(...) and cache(...) write made-up files; run(...) is the tool; read() is what the page then holds."""
    class Place:
        states, caches = [], []

        def index(self, *threads):
            path = tmp_path / f"state{len(self.states)}.sqlite"
            with sqlite3.connect(path) as con:
                con.execute("CREATE TABLE threads (id, tokens_used, model, created_at, updated_at, source, title)")
                con.executemany("INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, 'secret')", threads)
            self.states = [*self.states, str(path)]

        def cache(self, *files):
            path = tmp_path / f"cache{len(self.caches)}.sqlite"
            with sqlite3.connect(path) as con:
                con.execute("CREATE TABLE files (stem, client, result)")
                con.executemany("INSERT INTO files VALUES (?, 'codex', ?)", [(s, json.dumps(r)) for s, r in files])
            self.caches = [*self.caches, str(path)]

        def run(self, *chosen):
            (tmp_path / "chosen").write_text(json.dumps(chosen))
            stamp = tool.main(tmp_path / "chosen", tmp_path, self.caches, self.states, "2026-12-29T00:00:00Z")
            monkeypatch.setattr(extract, "CODEX_INDEX", tmp_path / "codex_index.json")
            monkeypatch.setattr(extract, "CACHE_DB", tmp_path / "scan-cache.sqlite")
            return stamp

        def read(self, results=None):
            daily = extract.DailyUsage()
            extract.aggregate_codex(results or {}, daily, {}, extract._add_codex_index(daily))
            return daily

    monkeypatch.setattr(tool, "ENOUGH", 2)
    here = Place()
    here.root = tmp_path
    here.cache(*[(f"a{n}", {"token_stream": [["", SOL, [100, 90, 10], None]]}) for n in range(2)],
               ("b", {"token_stream": [["", ASTRA, [1000, 500, 0], None]]}))
    return here


def run(n, tokens=1100, model=SOL, begun="2026-10-05T10:00", ended="2026-10-05T11:00", source="exec"):
    return name(n), tokens, model, at(begun), at(ended), source


def cells(daily):
    return {(day, group, model): vector for day, groups in daily.items() for group, clients in groups.items()
            for model, vector in clients.get("codex", {}).items() if sum(vector)}


def test_a_run_counts_on_its_day_with_the_mix_of_its_model(place):
    place.index(run(1), run(2, source='{"subagent": {}}'), run(3, source="vscode"))
    stamp = place.run(name(1), name(2), name(3))
    daily = place.read()
    assert cells(daily) == {("2026-10-05", "automated", SOL): [200, 0, 0, 1800, 200],
                            ("2026-10-05", "human", SOL): [100, 0, 0, 900, 100]}
    assert daily.codex_costs["2026-10-05"]["human"][SOL] == pytest.approx(
        extract.cost_usd(SOL, [100, 0, 0, 900, 100], "2026-10-05"))
    assert (stamp["threads"], stamp["tokens"], daily.accounting["codex"]["estimatedTokens"]) == (3, 3300, 3300)


def test_only_what_was_chosen_and_nobody_knows_yet_counts(place):
    place.cache((f"rollout-2026-{name(2)}", {}), ("renamed", {"meta": {"session_id": name(3)}}))
    place.index(run(1), run(2), run(3), run(4), run(5, 0), run(6, model=None), run(7, model="gpt-6-luna"))
    stamp = place.run(*(name(n) for n in (1, 2, 3, 5, 6, 7, 8)), name(1))
    assert stamp["threads"] == 1 and stamp["tokens"] == 1100
    assert stamp["skipped"] == {"known already": 2, "no tokens": 1, "no model": 1, "no runs to compare": 1,
                                "not in the index": 1}


def test_a_model_with_few_runs_takes_the_mix_of_its_tier(place):
    place.index(run(1, model="gpt-6-astra"), run(2, model="gpt-6.2-sol"))
    place.run(name(1), name(2))
    assert cells(place.read()) == {("2026-10-05", "automated", "gpt-6-astra"): [550, 0, 0, 550, 0],
                                   ("2026-10-05", "automated", "gpt-6.2-sol"): [100, 0, 0, 900, 100]}


def test_a_run_past_midnight_is_shared_out_by_the_time(place):
    place.index(run(1, 1100, begun="2026-10-05T23:00", ended="2026-10-06T03:00"))
    place.run(name(1))
    assert {day: sum(v) for (day, _, _), v in cells(place.read()).items()} == {"2026-10-05": 275, "2026-10-06": 825}


def test_a_session_file_that_comes_back_does_not_count_again(place):
    place.index(run(1))
    place.run(name(1))
    back = {f"/x/rollout-2026-10-05T10-00-00-{name(n)}.jsonl": {
        "daily": {"2026-10-05": {SOL: [1, 0, 0, 0, 0]}}, "_cache": {"present": False, "algo": 1}} for n in (1, 2)}
    assert sum(map(sum, cells(place.read(back)).values())) == 1101


def test_the_public_file_names_no_thread_and_the_private_one_is_private(place):
    place.index(run(1), run(2))
    place.run(name(1), name(2))
    public = (place.root / "codex_index.json").read_text()
    assert not re.search(r"[0-9a-f]{8}-[0-9a-f]{4}-", public) and "secret" not in public
    private = place.root / "indexed-threads.json"
    assert json.loads(private.read_text()) == [name(1), name(2)] and private.stat().st_mode & 0o777 == 0o600


def test_without_the_public_file_nothing_changes_and_without_its_twin_nothing_is_published(place, monkeypatch):
    monkeypatch.setattr(extract, "CODEX_INDEX", place.root / "none.json")
    assert cells(place.read()) == {}
    place.index(run(1))
    place.run(name(1))
    twin = place.root / "indexed-threads.json"
    twin.write_text("[]")
    with pytest.raises(ValueError):
        place.read()
    twin.unlink()
    with pytest.raises(FileNotFoundError):
        place.read()


@pytest.mark.parametrize("spoil", [
    lambda rows: rows.pop(), lambda rows: rows[0][3].append(1), lambda rows: rows[0][3].__setitem__(0, -1),
    lambda rows: rows[0].__setitem__(2, "nobody"), lambda rows: rows[0].__setitem__(0, "yesterday")])
def test_a_damaged_public_file_is_refused(place, spoil):
    place.index(run(1), run(2, begun="2026-10-07T10:00", ended="2026-10-07T10:01"))
    place.run(name(1), name(2))
    path = place.root / "codex_index.json"
    index = json.loads(path.read_text())
    spoil(index["rows"])
    path.write_text(json.dumps(index))
    with pytest.raises(ValueError):
        place.read()


@settings(max_examples=200, deadline=None)
@given(st.lists(st.tuples(st.integers(1, 10**12), st.sampled_from([SOL, "gpt-6.2-sol", ASTRA]),
                          st.integers(1788000000, 1797000000), st.integers(0, 300000), st.booleans()), max_size=12))
def test_every_token_of_the_index_is_counted_once(runs):
    threads = {name(n): (t, m, b, b + s, own) for n, (t, m, b, s, own) in enumerate(runs)}
    mixes = {SOL: [5000, 3, 90, 7], ASTRA: [2, 1, 0, 1]}
    rows, stamp, counted = tool.count(threads, list(threads), set(), mixes)
    assert sum(sum(r[3]) for r in rows) == stamp["tokens"] == sum(t for t, *_ in runs)
    assert all(n >= 0 for r in rows for n in r[3]) and counted == sorted(threads)
    assert len({tuple(r[:3]) for r in rows}) == len(rows)
