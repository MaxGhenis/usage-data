"""Runs counted from Codex's index: made-up indexes and caches."""
import hashlib
import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

import build_usage
import codex_index as tool
import extract
import test_codex_inheritance as inherit

SOL, ASTRA = "gpt-6.1-sol", "gpt-6.3-astra"
at = lambda text: int(datetime.fromisoformat(text).replace(tzinfo=timezone.utc).timestamp())
name = lambda n: f"{n:08x}-0000-7000-8000-000000000000"


@pytest.fixture
def place(tmp_path, monkeypatch):
    """index(...) and cache(...) write made-up files; run(...) is the tool; read() is what the page then holds."""
    class Place:
        states, caches, page = [], [], None

        def index(self, *threads):
            path = tmp_path / f"state{len(list(tmp_path.iterdir()))}.sqlite"
            with sqlite3.connect(path) as con:
                con.execute("CREATE TABLE threads (id, tokens_used, model, created_at, updated_at, source, title)")
                con.executemany("INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, 'secret')", threads)
            self.states = [*self.states, str(path)]

        def cache(self, *files):
            path = tmp_path / f"cache{len(list(tmp_path.iterdir()))}.sqlite"
            with sqlite3.connect(path) as con:
                con.execute("CREATE TABLE files (stem, client, result)")
                con.executemany("INSERT INTO files VALUES (?, 'codex', ?)", [(s, json.dumps(r)) for s, r in files])
            self.caches = [*self.caches, str(path)]
            return str(path)

        def run(self, *chosen):
            (tmp_path / "chosen").write_text(json.dumps(chosen))
            stamp = tool.main(tmp_path / "chosen", tmp_path, [self.page, *self.caches], self.states, "2026-12-29T00:00:00Z")
            monkeypatch.setattr(extract, "CODEX_INDEX", tmp_path / "codex_index.json")
            monkeypatch.setattr(extract, "CACHE_DB", tmp_path / "scan-cache.sqlite")
            return stamp

        def read(self):
            """What a refresh finds: the index and the session files."""
            return extract.extract_daily(1)

        def session(self, stem, thread, *totals, day="2026-10-05", first_line=True):
            """A session file with one request per total: [input, repeated input, output] so far."""
            before, records = [0, 0, 0], [inherit.metadata(thread, ts=f"{day}T10:00:00Z")] if first_line else []
            records.append({"type": "turn_context", "payload": {"model": SOL}})
            for minute, total in enumerate(totals, 1):
                records.append(inherit.token(total, [a - b for a, b in zip(total, before)], f"{day}T10:{minute:02}:00Z"))
                before = total
            (tmp_path / "sessions").mkdir(exist_ok=True)
            path = tmp_path / f"sessions/{stem}.jsonl"
            path.write_text("".join(json.dumps(r) + "\n" for r in records))
            return path

    monkeypatch.setattr(tool, "ENOUGH", 2)
    monkeypatch.setattr(extract, "CACHE_DB", tmp_path / "scan-cache.sqlite")
    monkeypatch.setattr(extract, "CODEX_ROOTS", [tmp_path / "sessions"])
    monkeypatch.setattr(extract, "CLAUDE_ROOT", tmp_path / "none")
    monkeypatch.setattr(extract, "COWORK", tmp_path / "none")
    monkeypatch.setattr(extract, "LOGINS", tmp_path / "none")
    monkeypatch.setattr(extract, "SEED_PATH", tmp_path / "none")
    monkeypatch.setattr(extract, "read_logpile", lambda query: [])     # without it, each read waits for Logpile
    here = Place()
    here.root = tmp_path
    here.page = here.cache()
    here.caches = []        # the page's own cache comes first in run()
    here.cache(*[(f"a{n}", {"token_stream": [["", SOL, [100, 90, 10], None]]}) for n in range(2)],
               ("b", {"token_stream": [["", ASTRA, [1000, 500, 0], None]]}))
    return here


def run(n, tokens=1100, model=SOL, begun="2026-10-05T10:00", ended="2026-10-05T11:00", source="exec"):
    return name(n), tokens, model, at(begun), at(ended), source


def cells(daily):
    return {(day, group, model): vector for day, groups in daily.items() for group, clients in groups.items()
            for model, vector in clients.get("codex", {}).items() if sum(vector)}


def total(daily):
    return sum(map(sum, cells(daily).values()))


def test_a_run_counts_on_its_day_with_the_mix_of_its_model(place):
    place.index(run(1), run(2, source='{"subagent": {}}'), run(3, source="vscode"))
    stamp = place.run(name(1), name(2), name(3))
    daily = place.read()
    assert cells(daily) == {("2026-10-05", "automated", SOL): [200, 0, 0, 1800, 200],
                            ("2026-10-05", "human", SOL): [100, 0, 0, 900, 100]}
    for who, n in (("human", 1), ("automated", 2)):
        assert daily.codex_costs["2026-10-05"][who][SOL] == pytest.approx(
            extract.cost_usd(SOL, [100 * n, 0, 0, 900 * n, 100 * n], "2026-10-05"))
    assert (stamp["threads"], stamp["tokens"], daily.accounting["codex"]["estimatedTokens"]) == (3, 3300, 3300)


def test_only_what_was_chosen_and_the_page_does_not_know_counts(place):
    place.page = place.cache((f"rollout-2026-{name(2)}", {}), ("renamed", {"meta": {"session_id": name(3)}}))
    place.caches.pop()
    place.cache((f"rollout-2026-{name(1)}", {}))    # an older cache, which the page doesn't read
    place.index(run(1), run(2), run(3), run(4), run(5, 0), run(6, model=None), run(7, model="gpt-6-luna"))
    stamp = place.run(*(name(n) for n in (1, 2, 3, 5, 6, 7, 8)), name(1))
    assert stamp["threads"] == 1 and stamp["tokens"] == 1100
    assert stamp["skipped"] == {"known already": 2, "no tokens": 1, "no model": 1, "no runs to compare": 1,
                                "not in the index": 1}


def test_a_model_with_enough_runs_has_a_mix_of_its_own(place):
    place.cache(*[(f"c{n}", {"token_stream": [["", "gpt-6.2-sol", [100, 0, 0], None]]}) for n in range(2)])
    place.index(run(1), run(2, model="gpt-6.2-sol"))
    place.run(name(1), name(2))
    assert cells(place.read()) == {("2026-10-05", "automated", SOL): [100, 0, 0, 900, 100],
                                   ("2026-10-05", "automated", "gpt-6.2-sol"): [1100, 0, 0, 0, 0]}


def test_a_thread_in_several_files_counts_once_for_the_mix(place):
    copy = lambda total: (f"rollout-{name(9)}", {"token_stream": [["", SOL, total, None]]})
    place.cache(copy([1000, 0, 0]), copy([2000, 0, 0]))
    place.cache(copy([1000, 0, 0]))
    assert tool.read_caches([place.page, *place.caches])[1][SOL] == [3, 2020, 180, 20]


def test_the_longest_history_counts_for_the_mix_even_after_a_reset(place):
    place.cache((name(8), {"token_stream": [["", ASTRA, [101, 0, 0], None]]}),
                ("copy", {"meta": {"session_id": name(8)}, "token_stream": [["", ASTRA, [101, 0, 0], None], ["", ASTRA, [50, 50, 0], None]]}))
    assert tool.read_caches([place.page, *place.caches])[1][ASTRA] == [2, 500, 550, 0]


def test_every_account_counts_and_two_that_know_a_thread_agree_on_the_higher_total(place):
    place.index(run(1, 100), run(2, 1100))
    place.index(run(1, 1100), run(2, 100), run(3))
    assert place.run(name(1), name(2), name(3))["tokens"] == 3300
    place.states.reverse()
    assert place.run(name(1), name(2), name(3))["tokens"] == 3300


def test_a_model_with_few_runs_takes_the_mix_of_its_tier(place):
    place.index(run(1, model="gpt-6-astra"), run(2, model="gpt-6.2-sol"))
    place.run(name(1), name(2))
    assert cells(place.read()) == {("2026-10-05", "automated", "gpt-6-astra"): [550, 0, 0, 550, 0],
                                   ("2026-10-05", "automated", "gpt-6.2-sol"): [100, 0, 0, 900, 100]}


def test_a_run_past_midnight_is_shared_out_by_the_time(place):
    place.index(run(1, 1100, begun="2026-10-05T23:00", ended="2026-10-06T03:00"))
    place.run(name(1))
    assert {day: sum(v) for (day, _, _), v in cells(place.read()).items()} == {"2026-10-05": 275, "2026-10-06": 825}


@pytest.mark.parametrize("stem,thread,first_line", [
    (f"rollout-2026-10-05T10-00-00-{name(1)}", name(1), True), ("renamed", name(1), True),
    (f"backup-{name(1)}", name(1), False), (f"rollout-{name(7)}", name(1), True), (f"rollout-{name(2)}", name(1), True),
    (f"{name(7)}-rollout-{name(1)}", name(1), False)])
@pytest.mark.parametrize("totals", [[[1000, 900, 100]], [[1000, 900, 100], [1500, 1000, 200]], [[300, 0, 10]]])
def test_a_session_file_that_comes_back_is_reported_and_changes_nothing(place, stem, thread, first_line, totals):
    place.index(run(1), run(2, 400))
    place.run(name(1), name(2))
    before = place.read()
    place.session(stem, thread, *totals, first_line=first_line)
    place.session("copy", name(1), *totals)
    after = place.read()
    assert cells(after) == cells(before) and after.codex_costs == before.codex_costs
    # Two copies of a session merge before anything is counted, unless their names contradict each other.
    assert before.accounting["codex"]["returnedFiles"] == 0 and after.accounting["codex"]["returnedFiles"] in (1, 2)


def test_a_helper_of_an_indexed_thread_still_counts_without_what_it_inherited(place):
    place.index(run(1, 1000))
    place.run(name(1))
    place.session(name(1), name(1), [900, 0, 100])
    records = [inherit.metadata(name(3), name(1), True, "2026-10-05T10:05:00Z"), {"type": "turn_context", "payload": {"model": SOL}},
               inherit.token([900, 0, 100], [900, 0, 100], "2026-10-05T10:05:00Z"), inherit.token([950, 0, 100], [50, 0, 0], "2026-10-05T10:06:00Z")]
    (place.root / f"sessions/{name(3)}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records))
    assert total(place.read()) == 1050


def test_a_session_that_the_index_does_not_have_counts_as_ever(place):
    place.index(run(1))
    place.run(name(1))
    place.session(f"rollout-2026-10-05T10-00-00-{name(2)}", name(2), [10, 0, 0])
    daily = place.read()
    assert total(daily) == 1110 and daily.accounting["codex"]["returnedFiles"] == 0


def test_a_later_run_keeps_what_was_counted(place):
    place.index(run(1), run(2))
    first = place.run(name(1))
    second = place.run(name(2))
    assert second["threads"] == 2 and total(place.read()) == 2200
    assert second["earlier"] == [{k: first[k] for k in ("made", "mix", "mix_runs")}]
    third = place.run()
    assert third["threads"] == 2 and [e["made"] for e in third["earlier"]] == [second["made"], first["made"]]


@pytest.mark.parametrize("known", [False, True])
def test_a_later_run_counts_what_codex_has_counted_since(place, known):
    place.index(run(1))
    place.run(name(1))
    if known:       # a part of the session has come back, and the page's cache has seen it
        place.page = place.cache((name(1), {}))
    for tokens, counted in ((1500, 1500), (200, 1500)):
        place.states.clear()
        place.index(run(1, tokens))
        assert place.run()["tokens"] == counted == total(place.read())


def test_an_interrupted_run_leaves_what_was_there(place, monkeypatch):
    place.index(run(1), run(2))
    place.run(name(1))
    written, write = [], Path.write_bytes

    def full(path, content):
        written.append(path)
        if len(written) == 2:
            raise OSError("no space left")
        return write(path, content)
    monkeypatch.setattr(Path, "write_bytes", full)
    with pytest.raises(OSError):
        place.run(name(2))
    monkeypatch.setattr(Path, "write_bytes", write)
    assert total(place.read()) == 1100 and place.run(name(2))["threads"] == 2


@pytest.mark.parametrize("trouble", ["no private file", "another private file", "no public file"])
def test_a_later_run_does_not_replace_what_it_cannot_check(place, trouble):
    place.index(run(1), run(2, 200))
    place.run(name(1))
    public, private = place.root / "codex_index.json", place.root / "indexed-threads.json"
    {"no private file": private.unlink, "another private file": lambda: private.write_text("{}"), "no public file": public.unlink}[trouble]()
    before = {f: f.read_bytes() for f in (public, private) if f.exists()}
    with pytest.raises((SystemExit, FileNotFoundError)):
        place.run(name(2))
    assert {f: f.read_bytes() for f in (public, private) if f.exists()} == before


@pytest.fixture
def settle(place, monkeypatch):
    """The settled history with these threads: {thread: its counters, or None after a reset}, 750 tokens in all."""
    def write(threads):
        private = json.dumps(threads)
        (place.root / "settled.json").write_text(private)
        history = {"rows": [["2026-09-05", SOL, "automated", False, [400, 0, 0, 300, 50]]],
                   "stamp": {"settled_sha256": hashlib.sha256(private.encode()).hexdigest(), "unresolved_files": 0,
                             "unresolved": {}, "legacy": 0, "tokens": {"september": {"2026-09": 750}}}}
        monkeypatch.setattr(extract, "CODEX_HISTORY", place.root / "codex_history.json")
        extract.CODEX_HISTORY.write_text(json.dumps(history))
    return write


@pytest.mark.parametrize("returns", [False, True])
def test_a_thread_of_the_settled_history_leaves_the_index(place, settle, returns):
    """September's scan cache knows the requests of some of these threads. Both files name them."""
    place.index(run(1), run(2, 400))
    place.run(name(1), name(2))
    settle({name(1): [700, 300, 50], name(3): [10, 0, 0]})
    if returns:     # and goes on: only what is new counts, from the file
        place.session(name(1), name(1), [700, 300, 50], [800, 300, 50])
        place.session(name(2), name(2), [900, 0, 0])
    daily = place.read()
    assert sum(cells(daily)["2026-09-05", "automated", SOL]) == 750
    assert total(daily) == 750 + 400 + 100 * returns
    assert daily.accounting["codex"]["estimatedTokens"] == 400
    assert daily.accounting["codex"]["returnedFiles"] == returns


@pytest.mark.parametrize("known,indexed", [([0, 0, 0], 400), ([10, 0, 0], 0), (None, 0)])
def test_only_a_thread_with_use_leaves_the_index(place, settle, known, indexed):
    place.index(run(1, 400))
    place.run(name(1))
    settle({name(1): known})
    assert total(place.read()) == 750 + indexed
    place.session(name(1), name(1), [900, 0, 0])
    assert total(place.read()) == 750 + (indexed or (0 if known is None else 890))


def test_a_thread_whose_use_is_in_its_second_file_leaves_the_index(place, settle):
    place.index(run(1, 400))
    place.run(name(1))
    settle({name(1): [0, 0, 0], f"{name(1)}_{name(9)}": [300, 0, 10]})
    assert total(place.read()) == 750


def test_a_settled_helper_counts_its_new_work_even_if_it_begins_with_an_indexed_parent(place, settle):
    place.index(run(1, 100))
    place.run(name(1))
    settle({name(2): [50, 0, 0]})
    place.session(name(2), name(1), [50, 0, 0], [75, 0, 0])
    daily = place.read()
    assert total(daily) == 750 + 100 + 25 and daily.accounting["codex"]["returnedFiles"] == 0
    # A name with the id of an indexed thread as well is its backup, whichever comes first.
    place.session(f"{name(2)}-rollout-{name(1)}", name(1), [100, 0, 0], first_line=False)
    daily = place.read()
    assert total(daily) == 750 + 100 + 25 and daily.accounting["codex"]["returnedFiles"] == 1


def test_the_refresh_adds_the_file_and_the_page_says_so(place, monkeypatch):
    place.index(run(1))
    place.run(name(1))
    daily = place.read()
    page = build_usage.build(daily, {}, {}, {})
    assert page["summary"]["lifetime"]["all"]["codex"]["tokens"] == 1100
    assert page["accounting"]["codex"]["estimatedTokens"] == 1100 and "estimates" in page["pricing"]["note"]
    monkeypatch.setattr(extract, "CODEX_INDEX", place.root / "none")
    daily = extract.extract_daily(1)
    assert "estimatedTokens" not in daily.accounting["codex"]
    daily["2026-10-05"]["human"]["codex"][SOL] = [1, 0, 0, 0, 0]
    assert "estimates" not in build_usage.build(daily, {}, {}, {})["pricing"]["note"]


def test_the_public_file_names_no_thread_and_the_private_one_is_private(place):
    place.index(run(1), run(2))
    place.run(name(1), name(2))
    public = (place.root / "codex_index.json").read_text()
    assert not re.search(r"[0-9a-f]{8}-[0-9a-f]{4}-", public) and "secret" not in public
    private = place.root / "indexed-threads.json"
    assert list(json.loads(private.read_text())) == [name(1), name(2)] and private.stat().st_mode & 0o777 == 0o600


def test_without_the_public_file_nothing_changes_and_without_its_twin_nothing_is_published(place, monkeypatch):
    monkeypatch.setattr(extract, "CODEX_INDEX", place.root / "none.json")
    assert cells(place.read()) == {}
    place.index(run(1))
    place.run(name(1))
    twin = place.root / "indexed-threads.json"
    twin.write_text(twin.read_text().replace(name(1), name(9)))     # the same sums for another thread
    with pytest.raises(ValueError):
        place.read()
    twin.unlink()
    with pytest.raises(FileNotFoundError):
        place.read()


@pytest.mark.parametrize("spoil", [
    lambda rows: rows.pop(), lambda rows: rows[0][3].append(1), lambda rows: rows[0][3].__setitem__(0, -1),
    lambda rows: rows[0].__setitem__(2, "nobody"), lambda rows: rows[0].__setitem__(0, "yesterday"),
    lambda rows: rows[0].__setitem__(0, ""), lambda rows: rows[0].__setitem__(0, "2026-10-05T10:00"),
    lambda rows: rows[0].__setitem__(3, [-1, 0, 0, 1001, 100]),
    lambda rows: rows[0].__setitem__(3, [100.5, 0, 0, 899.5, 100])])
@pytest.mark.parametrize("both", [False, True])
def test_a_damaged_file_is_refused(place, spoil, both):
    place.index(run(1), run(2, begun="2026-10-07T10:00", ended="2026-10-07T10:01"))
    place.run(name(1), name(2))
    path, private = place.root / "codex_index.json", place.root / "indexed-threads.json"
    index = json.loads(path.read_text())
    if both and spoil.__code__.co_names != ("pop",):     # the private file has the same mistake, and its new hash
        threads = json.loads(private.read_text())
        spoil(threads[name(1)])
        private.write_text(json.dumps(threads))
        index["stamp"]["threads_sha256"] = hashlib.sha256(private.read_bytes()).hexdigest()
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
    counted, stamp = tool.count(threads, list(threads), set(), mixes)
    assert {i: sum(sum(r[3]) for r in rows) for i, rows in counted.items()} == {i: t[0] for i, t in threads.items()}
    assert all(n >= 0 for rows in counted.values() for r in rows for n in r[3]) and not stamp["skipped"]
