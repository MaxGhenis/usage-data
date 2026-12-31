"""Made-up Antigravity conversations."""
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

import antigravity
import build_usage
import extract

NEON, CARBON, OPUS = 1532, 1427, 1402
DAY = int(datetime(2026, 12, 20, 12, tzinfo=timezone.utc).timestamp())


def varint(n):
    out = bytearray()
    while n > 127:
        out.append(n & 127 | 128)
        n >>= 7
    return bytes([*out, n])


def message(*fields):
    """A protobuf message from (number, int or bytes) pairs."""
    return b"".join(varint(k << 3) + varint(v) if isinstance(v, int) else varint(k << 3 | 2) + varint(len(v)) + v
                    for k, v in fields)


def use(name, model=NEON, fresh=0, written=0, cached=0, output=0, thinking=0, answer=0, other="", third=""):
    return message((1, model), (2, fresh), (3, output), (4, written), (5, cached), (9, thinking), (10, answer),
                   *[(n, text.encode()) for n, text in ((11, name), (12, other), (7, third)) if text])


def step(usage=None, second=DAY, retries=(), model=0, field=1):
    return message(*([(field, message((1, second)))] if second else []), *([(9, usage)] if usage else []),
                   *[(28, message((2, r))) for r in retries], *([(24, message((1, model)))] if model else []))


@pytest.fixture
def place(tmp_path, monkeypatch):
    class Place:
        app, cli = tmp_path / "app", tmp_path / "cli"

        def talk(self, name, *steps, folder=None):
            path = (folder or self.app) / f"{name}.db"
            path.unlink(missing_ok=True)
            with sqlite3.connect(path) as con:
                con.execute("CREATE TABLE steps (idx INTEGER, step_payload BLOB, metadata BLOB)")
                con.executemany("INSERT INTO steps VALUES (?, 'secret', ?)", list(enumerate(steps)))
            con.close()
            self.clock += 10
            os.utime(path, (self.clock, self.clock))
            return str(path)

        clock = DAY

        def read(self, closed=()):
            paths = antigravity.files()
            results, self.unread = antigravity.read(self.con, paths, set(paths) - set(closed))
            return results

        def days(self, **kwargs):
            daily = extract.DailyUsage()
            antigravity.add(self.read(**kwargs), daily)
            return {(day, who, model): vector for day, groups in daily.items() for who, clients in groups.items()
                    for model, vector in clients.get("antigravity", {}).items()}

    here = Place()
    here.app.mkdir()
    here.cli.mkdir()
    monkeypatch.setattr(antigravity, "ROOTS", {here.app: "human", here.cli: "automated"})
    monkeypatch.setattr(extract, "CACHE_DB", tmp_path / "cache.sqlite")
    here.con = extract._cache_conn()
    yield here
    here.con.close()


def test_the_counters_of_a_request(place):
    place.talk("a", step(use("r1", fresh=100, written=7, cached=900, output=20)), step(None))
    place.talk("b", step(use("r2", CARBON, fresh=1, output=5, thinking=30, answer=20)), folder=place.cli)
    assert place.days() == {("2026-12-20", "human", "gemini-4-neon"): [100, 7, 0, 900, 20],
                            ("2026-12-20", "automated", "gemini-4-carbon"): [1, 0, 0, 0, 50]}


def test_a_request_counts_once_with_its_highest_counters(place):
    first, last = use("r1", 0, fresh=10, output=1), use("r1", NEON, fresh=10, output=9)
    place.talk("a", step(first), step(last, DAY + 86400, retries=[last]))
    place.talk("copy", step(last))
    assert place.days() == {("2026-12-20", "human", "gemini-4-neon"): [10, 0, 0, 0, 9]}


def test_a_retry_with_an_id_of_its_own_counts_too(place):
    place.talk("a", step(use("r1", fresh=10), retries=[use("r1", fresh=10), use("r2", fresh=10)]))
    assert place.days() == {("2026-12-20", "human", "gemini-4-neon"): [20, 0, 0, 0, 0]}


def total(place, **kwargs):
    return sum(map(sum, place.days(**kwargs).values()))


def test_requests_without_an_id_stay_apart_but_a_retry_that_repeats_one_does_not_count(place):
    place.talk("a", step(use("", fresh=10)), step(use("", fresh=10), retries=[use("", fresh=10), use("", fresh=10)]))
    place.talk("b", step(use("", fresh=10)))
    assert total(place) == 40


@pytest.mark.parametrize("first,second", [
    (use("r", fresh=10, other="p"), use("", fresh=12, other="p")), (use("r", fresh=10, third="m"), use("", fresh=12, third="m")),
    (use("", fresh=12, other="p", third="m"), use("r", fresh=10, third="m"))])
def test_any_shared_id_makes_two_records_one_request(place, first, second):
    place.talk("a", step(first), step(second))
    assert total(place) == 12
    place.talk("a", step(first))
    place.talk("b", step(second))
    assert total(place) == 12


def test_the_same_text_as_two_kinds_of_id_is_two_requests(place):
    place.talk("a", step(use("x", fresh=10)), step(use("", fresh=10, other="x")))
    assert total(place) == 20


def test_a_record_that_links_two_makes_them_one(place):
    place.talk("a", step(use("r", fresh=1)), step(use("", fresh=2, other="p")), step(use("r", fresh=3, other="p")))
    assert total(place) == 3


def test_thinking_and_answer_can_come_in_different_records(place):
    place.talk("a", step(use("r", thinking=30)), step(use("r", answer=20)))
    assert total(place) == 50


def test_a_record_without_counters_can_link_two(place):
    place.talk("a", step(use("r", fresh=10)), step(use("", fresh=10, other="p")), step(use("r", other="p")))
    assert total(place) == 10
    place.talk("b", step(use("empty"), DAY - 86400))
    assert {day for day, _, _ in place.days()} == {"2026-12-20"}


@pytest.mark.parametrize("retry,expected", [
    (use("r2", CARBON, fresh=10), {"gemini-4-neon": 10, "gemini-4-carbon": 10}),     # its own id shows that it's the second request
    (use("", CARBON, fresh=10), {"gemini-4-neon": 10, "gemini-4-carbon": 10})])
def test_a_retry_can_name_the_model(place, retry, expected):
    place.talk("a", step(use("r1", fresh=10)), step(use("r2", 0, fresh=10), retries=[retry]))
    assert {m: sum(v) for (_, _, m), v in place.days().items()} == expected


def test_a_nameless_retry_by_another_model_is_a_request_of_its_own(place):
    place.talk("a", step(use("", fresh=10), retries=[use("", CARBON, fresh=10)]))
    assert total(place) == 20


def test_a_request_without_an_id_counts_once_when_it_gets_one(place):
    place.talk("a", step(use("", fresh=5)))
    assert total(place) == 5
    place.talk("a", step(use("r", fresh=5)))
    assert total(place) == 5


def test_the_day_is_utc_and_a_step_without_a_time_takes_the_one_before(place):
    late = int(datetime(2026, 12, 20, 23, 59, 59, tzinfo=timezone.utc).timestamp())
    place.clock = late
    place.talk("a", step(use("r0", fresh=8), 0), step(use("r1", fresh=1), late, field=8), step(use("r2", fresh=2), 0),
               step(use("r3", fresh=4), late + 1))
    assert {day: sum(v) for (day, _, _), v in place.days().items()} == {"2026-12-20": 11, "2026-12-21": 4}


def test_a_time_that_becomes_known_replaces_the_one_nearby(place):
    place.clock = DAY + 3 * 86400
    place.talk("a", step(use("r1", fresh=5)), step(use("r2", fresh=6), 0))
    days = lambda: {day: sum(v) for (day, _, _), v in place.days().items()}
    assert days() == {"2026-12-20": 11}
    place.talk("a", step(use("r1", fresh=5)), step(use("r2", fresh=6), DAY + 86400))
    assert days() == {"2026-12-20": 5, "2026-12-21": 6}


def test_a_step_without_a_request_can_give_the_time(place):
    place.talk("a", step(None, DAY - 86400), step(use("r1", fresh=6), 0))
    assert {day: sum(v) for (day, _, _), v in place.days().items()} == {"2026-12-19": 6}


@pytest.mark.parametrize("wrong", [0, 1, 253402300800, 1 << 62, DAY + 40 * 86400])
def test_an_impossible_time_counts_as_missing(place, wrong):
    place.talk("a", step(use("r1", fresh=1), wrong))
    assert {day: sum(v) for (day, _, _), v in place.days().items()} == {"2026-12-20": 1}
    place.talk("a", step(use("r1", fresh=1), DAY - 86400), step(use("r2", fresh=2), wrong))
    assert {day: sum(v) for (day, _, _), v in place.days().items()} == {"2026-12-19": 3}


@pytest.mark.parametrize("odd", [message((28, 1)), message((9, message((2, 5), (11, 1)))), message((8, 1), (24, 1)),
                                 message((9, message((2, b"x")))), message((1, message((1, b"x"))))])
def test_fields_of_another_type_do_not_stop_the_reading(place, odd):
    place.talk("a", step(use("r1", fresh=1)), odd)
    assert total(place) in (1, 6)


def test_a_model_number_can_stand_beside_the_counters_and_an_unknown_one_shows(place):
    place.talk("a", step(use("r1", 0, fresh=1), model=OPUS), step(use("r2", 9999, fresh=2)))
    place.talk("b", step(use("r3", NEON)), step(use("r4", 9999, fresh=2)))
    assert {model for _, _, model in place.days()} == {"claude-opus-5-5", "antigravity-model-9999"}


def test_a_request_without_a_model_takes_that_of_its_neighbor_until_its_own_is_known(place):
    place.talk("a", step(use("r0", 0, fresh=1)), step(use("r1", NEON, fresh=2)), step(use("r2", 0, fresh=4)))
    place.talk("b", step(use("r9", 0, fresh=16)))
    models = lambda: {m: sum(v) for (_, _, m), v in place.days().items()}
    assert models() == {"gemini-4-neon": 7, "antigravity-model-0": 16}
    place.talk("a", step(use("r1", NEON, fresh=2)), step(use("r2", CARBON, fresh=4)))
    assert models() == {"gemini-4-neon": 3, "gemini-4-carbon": 4, "antigravity-model-0": 16}
    place.talk("a", step(use("r1", NEON, fresh=2)), step(use("r2", 9999, fresh=4)))
    assert models() == {"gemini-4-neon": 3, "antigravity-model-9999": 4, "antigravity-model-0": 16}


def test_what_has_counted_stays(place):
    path = place.talk("a", step(use("r1", fresh=1)), step(use("r2", fresh=2)))
    assert sum(map(sum, place.days().values())) == 3
    place.talk("a", step(use("r2", fresh=2)), step(use("r3", fresh=4)))     # taken back and continued
    assert sum(map(sum, place.days().values())) == 7
    os.unlink(path)
    assert sum(map(sum, place.days().values())) == 7


@pytest.mark.parametrize("trouble", ["closed", "written to", "damaged", "no longer SQLite", "text", "a number"])
def test_a_conversation_that_cannot_be_read_keeps_its_last_result(place, trouble):
    path = place.talk("a", step(use("r1", fresh=1)))
    place.talk("b", step(use("other", fresh=10)))
    place.read()
    place.talk("a", step(use("r1", fresh=1)), {"damaged": b"\x0a\xff", "text": "x", "a number": 1.5}.get(trouble, step(use("r2", fresh=2))))
    if trouble == "written to":
        (place.app / "a.db-wal").write_bytes(b"x")
    if trouble == "no longer SQLite":
        (place.app / "a.db").write_bytes(b"x" * 5000)
    assert sum(map(sum, place.days(closed=[path] if trouble == "closed" else []).values())) == 11
    if trouble == "written to":
        (place.app / "a.db-wal").write_bytes(b"")
    assert place.unread == (trouble not in ("closed", "written to"))
    if trouble in ("closed", "written to"):
        assert sum(map(sum, place.days().values())) == 13


def test_a_conversation_that_goes_while_it_is_read_is_no_trouble(place, monkeypatch):
    path, state = place.talk("a", step(use("r1", fresh=1))), antigravity._state

    def gone(p):
        found = state(p)
        Path(path).unlink(missing_ok=True)
        return found
    monkeypatch.setattr(antigravity, "_state", gone)
    assert place.days() == {} and place.unread == 0


def test_nor_is_one_that_goes_just_before_it_is_opened(place, monkeypatch):
    path, connect = place.talk("a", step(use("r1", fresh=1))), sqlite3.connect

    def late(name, **kwargs):
        if "mode=ro" in name:
            Path(path).unlink(missing_ok=True)
        return connect(name, **kwargs)
    monkeypatch.setattr(antigravity.sqlite3, "connect", late)
    assert place.days() == {} and place.unread == 0


@pytest.mark.parametrize("problem", [PermissionError, FileNotFoundError, OSError])
def test_a_folder_that_cannot_be_listed_keeps_its_results_and_the_other_goes_on(place, monkeypatch, problem):
    place.talk("a", step(use("r1", fresh=1)))
    assert total(place) == 1
    place.talk("a", step(use("r1", fresh=1)), step(use("r2", fresh=2)))
    place.talk("b", step(use("r3", fresh=4)), folder=place.cli)
    (place.app / "a.db.new").write_bytes(b"")
    listdir = os.listdir

    def refused(folder):
        if folder == place.app:
            raise problem
        return listdir(folder)
    monkeypatch.setattr(antigravity.os, "listdir", refused)
    assert total(place) == 5
    monkeypatch.setattr(antigravity.os, "listdir", listdir)
    assert total(place) == 7


def test_a_cache_of_an_older_version_is_read_again(place):
    path = place.talk("a", step(use("r1", fresh=1)))
    place.read()
    place.con.execute("UPDATE files SET algo = 1, result = ?", ('{"r1": [1, 2, 3]}',))
    assert total(place) == 1
    os.unlink(path)
    place.con.execute("UPDATE files SET algo = 1, result = ?", ('{"r1": [1, 2, 3]}',))
    assert total(place) == 0


def test_a_conversation_that_changes_while_it_is_read_waits(place, monkeypatch):
    path, scan = place.talk("a", step(use("r1", fresh=1))), antigravity.scan

    def slow(p):
        found = scan(p)
        os.utime(path, (DAY, DAY))
        return found
    monkeypatch.setattr(antigravity, "scan", slow)
    assert place.days() == {}
    monkeypatch.setattr(antigravity, "scan", scan)
    assert sum(map(sum, place.days().values())) == 1


def test_a_write_beside_the_file_during_the_reading_makes_it_wait(place, monkeypatch):
    path, scan = place.talk("a", step(use("r1", fresh=1))), antigravity.scan
    monkeypatch.setattr(antigravity, "scan", lambda p: (open(path + "-wal", "w").close(), scan(p))[1])
    assert place.days() == {}
    monkeypatch.setattr(antigravity, "scan", scan)
    assert sum(map(sum, place.days().values())) == 1


def test_an_unchanged_conversation_is_not_read_again_until_the_reading_changes(place, monkeypatch):
    place.talk("a", step(use("r1", fresh=1)))
    before = place.read()
    monkeypatch.setattr(antigravity, "scan", lambda path: pytest.fail("read again"))
    assert place.read() == before


def test_a_new_way_of_reading_corrects_a_request_but_loses_none(place, monkeypatch):
    place.talk("a", step(use("r1", fresh=10)), step(use("r2", fresh=5)))
    place.read()
    path = place.talk("a", step(use("r1", fresh=10)))
    ids = antigravity.scan(path)[0][0]
    monkeypatch.setattr(antigravity, "scan", lambda path: [[ids, DAY, DAY, NEON, NEON, 7, 0, 0, 0, 0, 0]])
    monkeypatch.setattr(antigravity, "ALGO", antigravity.ALGO + 1)
    assert total(place) == 12


@pytest.mark.parametrize("which", ["a.db", "a.db-wal"])
@pytest.mark.parametrize("after", [False, True])
def test_a_conversation_whose_state_is_refused_keeps_its_result_and_is_reported(place, monkeypatch, which, after):
    place.talk("a", step(use("r1", fresh=1)))
    assert total(place) == 1 and place.unread == 0
    path, stat, scan = place.talk("a", step(use("r1", fresh=1)), step(use("r2", fresh=2))), os.stat, antigravity.scan
    scanned = []

    def refused(p, *args, **kwargs):
        if str(p) == str(place.app / which) and bool(scanned) == after:
            raise PermissionError
        return stat(p, *args, **kwargs)
    monkeypatch.setattr(antigravity, "scan", lambda p: (scan(p), scanned.append(p))[0])
    monkeypatch.setattr(antigravity.os, "stat", refused)
    assert total(place) == 1 and place.unread == 1
    monkeypatch.setattr(antigravity.os, "stat", stat)
    assert total(place) == 3 and place.unread == 0


def test_reading_leaves_the_folder_as_it_was(place):
    path = place.talk("a", step(use("r1", fresh=1)))
    con = sqlite3.connect(path)
    con.execute("PRAGMA journal_mode = WAL")
    con.close()
    state = lambda: {e.name: (e.stat().st_size, e.stat().st_mtime_ns) for e in os.scandir(place.app)}
    before = state()
    assert sum(map(sum, place.days().values())) == 1 and state() == before


def test_a_database_without_steps_is_empty(place):
    sqlite3.connect(place.app / "x.db").close()
    assert place.days() == {}


def test_the_page_shows_it_as_other_and_by_its_own_name(place):
    place.talk("a", step(use("r1", fresh=1_000_000, cached=1_000_000, output=1_000_000)))
    daily = extract.DailyUsage()
    antigravity.add(place.read(), daily)
    page = build_usage.build(daily, {}, {}, {})
    assert page["daily"][0]["human"]["other"]["cost"] == 18.15
    assert page["summary"]["lifetime"]["all"]["total"]["tokens"] == 3_000_000
    assert [(m["client"], m["model"], m["priceSource"]) for m in page["byModel"]] == [
        ("antigravity", "gemini-4-neon", "Google list")]
    assert page["byModelDaily"] == [{"client": "antigravity", "model": "gemini-4-neon",
                                     "days": [["2026-12-20", 3_000_000, 18.15, 0, 0.0]]}]
    first, changes = page["pricing"]["initialRates"]["gemini-4-neon"], page["pricing"]["rateChanges"]["gemini-4-neon"]
    assert first == {"input": 3.0, "cached": 0.15, "output": 15.0, "cw5m": 3.0} and changes == [("2027-01-12", {"cw5m": 3.75})]


def test_each_number_stands_for_its_model():
    assert antigravity.MODELS == {
        1402: "claude-opus-5-5", **dict.fromkeys((1427, 1437), "gemini-4-carbon"), **dict.fromkeys((1532, 1534, 1535), "gemini-4-neon"),
        **dict.fromkeys((1525, 1526, 1530, 1531), "gemini-4-hydrogen"), **dict.fromkeys((1556, 1557, 1558, 1559), "gemini-4-helium")}


def test_prices_are_those_of_googles_page_on_december_28():
    page = {"gemini-4-carbon": (4, .2, 20), "gemini-4-neon": (3, .15, 15), "gemini-4-hydrogen": (1.5, .075, 7.5),
            "gemini-4-helium": (1.5, .075, 7.5)}
    rates = {model: extract.resolve_price(model, "2026-12-28") for model in antigravity.MODELS.values()}
    assert {m: (r["input"], r["cached"], r["output"]) for m, r in rates.items() if m in page} == page
    writes = lambda day: [extract.resolve_price(model, day)["cw5m"] for model in page]
    assert writes("2027-01-11") == [4, 3, 1.5, 1.5] and writes("2027-01-12") == [5, 3.75, 1.875, 1.875]
    assert set(rates) - set(page) == {"claude-opus-5-5"} and rates["claude-opus-5-5"]["input"] == 4


def test_a_refresh_asks_about_the_conversations_and_counts_them(place, monkeypatch, rules):
    path = place.talk("a", step(use("r1", fresh=1)))
    monkeypatch.setattr(extract, "CODEX_ROOTS", [])
    monkeypatch.setattr(extract, "CLAUDE_ROOT", place.app / "none")
    monkeypatch.setattr(extract, "COWORK", place.app / "none")
    monkeypatch.setattr(extract, "LOGINS", place.app / "none")
    monkeypatch.setattr(extract, "SEED_PATH", place.app / "none")
    monkeypatch.setattr(extract, "read_logpile", lambda query: [])     # without it, each read waits for Logpile
    count = lambda: sum(sum(v) for g in extract.extract_daily(1).values() for c in g.values()
                        for v in c.get("antigravity", {}).values())
    rules.write_text(f"def closed(paths):\n    return {{{path!r}}} & set(paths)\n")
    assert count() == 0 and extract.extract_daily(1).accounting["antigravity"] == {"closedFiles": 1, "unreadFiles": 0}
    listed = antigravity.files
    monkeypatch.setattr(antigravity, "files", lambda: [*listed(), str(place.app / "gone.db")])
    rules.write_text("def closed(paths):\n    return set(paths)\n")
    assert extract.extract_daily(1).accounting["antigravity"] == {"closedFiles": 1, "unreadFiles": 0}
    monkeypatch.setattr(antigravity, "files", listed)
    rules.write_text("def closed(paths):\n    return set()\n")
    assert count() == 1 and extract.extract_daily(1).accounting["antigravity"] == {"closedFiles": 0, "unreadFiles": 0}
    history = place.app.parent / "history.jsonl"
    history.write_text("")
    monkeypatch.setattr(build_usage, "prompt_files", lambda: ([str(history)], [], []))
    place.talk("new", step(use("r2", fresh=2)))
    daily, _prompts = build_usage.read_sessions(1)      # what a refresh calls
    assert daily["2026-12-20"]["human"]["antigravity"] == {"gemini-4-neon": [3, 0, 0, 0, 0]}


@settings(max_examples=150, deadline=None)
@given(st.lists(st.tuples(st.lists(st.sampled_from("abcdefgh"), max_size=3, unique=True), st.integers(DAY, DAY + 9 * 86400),
                          st.sampled_from([0, NEON, CARBON]), st.lists(st.integers(0, 1 << 40), min_size=6, max_size=6)), max_size=20),
       st.integers(1, 4), st.randoms())
def test_order_and_copies_change_nothing(records, copies, order):
    def days(some):
        daily, results = extract.DailyUsage(), {}
        for n, (ids, second, model, counters) in enumerate(some):
            results.setdefault(f"/{n % copies}", []).append([ids, second, second, model, NEON, *counters])
        antigravity.add(results, daily)
        return {(d, w, m): v for d, g in daily.items() for w, c in g.items() for m, v in c.get("antigravity", {}).items()}
    named = [r for r in records if r[0]]
    mixed = named * copies + [r for r in records if not r[0]]
    order.shuffle(mixed)
    assert days(records) == days(mixed)


@given(st.binary(max_size=60))
def test_any_bytes_are_read_or_refused(blob):
    try:
        antigravity._fields(blob)
    except ValueError:
        pass
