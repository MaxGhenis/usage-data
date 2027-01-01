"""The processes that scan the session files."""

import json
import multiprocessing
import os
import signal
import sqlite3
import time
from contextlib import closing
from multiprocessing.connection import Connection
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings, strategies as st

import extract

PATHS = [f"/sessions/{n}.jsonl" for n in range(100)]


@pytest.fixture(autouse=True)
def deadline():
    """A test that waits forever fails, and none leaves a process behind."""
    def late(*_):
        pytest.fail("still waiting after two minutes")      # no OSError, which the scan would catch

    before = signal.signal(signal.SIGALRM, late)
    signal.alarm(120)
    yield
    signal.alarm(0)
    signal.signal(signal.SIGALRM, before)
    assert multiprocessing.active_children() == []


def scan(scan_fn, paths=PATHS, workers=2, size=7):
    with closing(extract._scan_files(scan_fn, paths, workers, size)) as scanned:
        return list(scanned)


def slow_start(path):
    if path == PATHS[0]:
        time.sleep(1)
    return os.path.basename(path)


@pytest.mark.parametrize("workers", [1, 4])
@pytest.mark.parametrize("files", [0, 1, 7, 100])
def test_every_file_once_and_in_order(files, workers):
    assert scan(slow_start, PATHS[:files], workers) == [(p, os.path.basename(p)) for p in PATHS[:files]]


def dies(path):
    if path == PATHS[50]:
        os._exit(1)
    return path


def dies_answering(path):
    """Ends the process after half of the answer's first part."""
    def half(connection, data, *_):
        os.write(connection.fileno(), bytes(data)[:len(data) // 2])
        os._exit(1)

    if path == PATHS[50]:
        Connection._send = half
    return path


@pytest.mark.parametrize("scan_fn", [dies, dies_answering])
def test_a_dead_process_raises(scan_fn):
    with pytest.raises(RuntimeError, match="a scan process died"):
        scan(scan_fn)


def test_a_process_killed_from_outside_raises():
    with closing(extract._scan_files(slow_start, PATHS, workers=1, size=7)) as scanned:
        next(scanned)
        for process in multiprocessing.active_children():
            process.kill()
            process.join()
        with pytest.raises(RuntimeError, match="a scan process died"):
            list(scanned)


def fails(path):
    raise ValueError(path)


def test_no_workers_is_an_error():
    with pytest.raises(ValueError, match="workers"):
        scan(slow_start, workers=0)


def test_an_error_in_the_scan_is_raised():
    with pytest.raises(ValueError, match=PATHS[0]) as raised:
        scan(fails, PATHS[:1])
    assert "in fails" in str(raised.value.__cause__)


def test_a_database_error_leaves_no_process(tmp_path, monkeypatch):
    monkeypatch.setattr(extract, "CACHE_DB", tmp_path / "cache.sqlite")
    paths = [str(tmp_path / f"{n}.jsonl") for n in range(40)]
    for path in paths:
        open(path, "w").close()
    con = extract._cache_conn()
    con.execute("CREATE TRIGGER full BEFORE INSERT ON files BEGIN SELECT RAISE(ABORT, 'full'); END")
    with pytest.raises(sqlite3.Error, match="full") as error:
        extract._scan_with_cache(con, "codex", paths, extract.scan_claude_file, 2, may_open=set(paths))
    assert multiprocessing.active_children() == [], error       # which still holds every frame
    con.close()


def fails_at_the_last(path):
    if path.endswith("last.jsonl"):
        raise ValueError(path)
    return extract.scan_claude_file(path)


def test_a_stopped_scan_goes_on_where_it_was(tmp_path, monkeypatch):
    monkeypatch.setattr(extract, "CACHE_DB", tmp_path / "cache.sqlite")
    monkeypatch.setattr(extract, "SAVE_EVERY", 10)
    paths = [str(tmp_path / f"{n:02}.jsonl") for n in range(37)] + [str(tmp_path / "last.jsonl")]
    for path in paths:
        open(path, "w").close()
    con = extract._cache_conn()
    with pytest.raises(ValueError, match="last"):
        extract._scan_with_cache(con, "claudecode", paths, fails_at_the_last, 1, may_open=set(paths))
    con.close()     # without a commit, as when the process ends
    con = extract._cache_conn()
    saved = [path for path, in con.execute("SELECT path FROM files ORDER BY path")]
    assert saved == paths[:30]      # two lists of 16 were through, and every tenth file saves
    results = extract._scan_with_cache(con, "claudecode", paths, extract.scan_claude_file, 2, may_open=set(paths))
    assert set(results) == set(paths)
    con.close()


def cannot_read(path):
    return None


def test_a_file_that_cannot_be_read_keeps_its_last_result(tmp_path, monkeypatch):
    monkeypatch.setattr(extract, "CACHE_DB", tmp_path / "cache.sqlite")
    known, new = str(tmp_path / "known.jsonl"), str(tmp_path / "new.jsonl")
    for path in (known, new):
        open(path, "w").close()
    con = extract._cache_conn()

    def scan_all(scan_fn, algo):
        return extract._scan_with_cache(con, "claudecode", [known, new], scan_fn, 1, algo=algo, may_open={known, new})

    row = ["m:r", "2026-12-22", "claude-opus-5-6", [1, 0, 0, 0, 7]]
    last = json.dumps({"rows": [row]})
    con.execute("INSERT INTO files VALUES (?, 'known', 'claudecode', 1, 1.0, 1, ?, 2)", (known, last))
    assert scan_all(cannot_read, 3) == {known: {"rows": [row], "_cache": {"algo": 2, "present": False}}}
    assert con.execute("SELECT path, size, present, result, algo FROM files").fetchall() == [
        (known, 1, 0, last, 2)]
    results = scan_all(extract.scan_claude_file, 3)      # the next refresh tries again
    assert results == {path: {"rows": rows, "_cache": {"algo": 3, "present": True}}
                       for path, rows in ((known, [[*row, 2]]), (new, []))}
    con.close()


def record(output, message="msg_1", request="r", **more):
    """One line of a session file. With ``calls``, an advisor's call and a compaction inside the request."""
    usage = {"input_tokens": 1, "output_tokens": output}
    if more.pop("calls", False):
        usage["iterations"] = [{"type": "advisor_message", "model": "claude-fable-5-2", "output_tokens": 5},
                               {"type": "compaction", "output_tokens": 6}]
    return json.dumps({"type": "assistant", "timestamp": "2026-12-22T17:00:00Z", "requestId": request, **more,
                       "message": {"id": message, "model": "claude-opus-5-6", "usage": usage}}) + "\n"


def scan_without_calls(path):
    """As version 2 did."""
    return {"rows": [row for row in extract.scan_claude_file(path)["rows"] if "#" not in str(row[0])]}


def scan_too_much(factor):
    """A version with a mistake."""
    return lambda path: {"rows": [(key, day, model, [n * factor for n in vector])
                                  for key, day, model, vector in extract.scan_claude_file(path)["rows"]]}


class Log:
    """A session file. .has(*lines) overwrites it and returns the output tokens of each request after a refresh.

    The refresh reads every file in the folder, and its cache lasts as long as the test.
    """

    def __init__(self, folder, cache, name="a"):
        self.cache, self.path = cache, folder / f"{name}.jsonl"

    def next_to_it(self, name):
        return Log(self.path.parent, self.cache, name)

    def has(self, *lines, scan_fn=extract.scan_claude_file, algo=3):
        self.path.write_text("".join(lines))
        return self.counts(scan_fn, algo)

    def counts(self, scan_fn=extract.scan_claude_file, algo=3):
        files = [str(path) for path in self.path.parent.glob("*.jsonl")]
        results = extract._scan_with_cache(
            self.cache, "claudecode", files, scan_fn, 1, algo=algo, may_open=set(files))
        self.rows = [tuple(row) for row in results.get(str(self.path), {"rows": []})["rows"]]
        return counts(results)

    def has_only_its_own_rows(self):
        return self.rows == extract.scan_claude_file(str(self.path))["rows"]


def counts(results):
    return {key: row[3][4] for key, row in extract.dedupe_claude_rows(results, lambda path: "human").items()}


def picked(log):
    """{request: (day, origin, model, vector)} of every file in the log's folder."""
    files = log.path.parent.glob("*.jsonl")
    return extract.dedupe_claude_rows({str(path): extract.scan_claude_file(str(path)) for path in files}, lambda path: "human")


@pytest.fixture
def log(tmp_path, monkeypatch):
    monkeypatch.setattr(extract, "CACHE_DB", ":memory:")
    monkeypatch.setattr(extract, "_scan_files", lambda scan_fn, paths, workers: ((p, scan_fn(p)) for p in paths))
    with closing(extract._cache_conn()) as cache:
        yield Log(tmp_path, cache)


CALLS = {"msg_1#0": 5, "msg_1#1": 6}


@pytest.mark.parametrize("last_scan, last_algo, calls", [
    (scan_without_calls, 2, {}), (extract.scan_claude_file, 3, CALLS)])
def test_a_request_once_read_stays_when_its_file_is_overwritten(log, last_scan, last_algo, calls):
    """December 30, 2026: one copy of a session was overwritten with the other, which lacked 1,839 of its requests."""
    both, only_here = record(1, "msg_b"), record(20, calls=True)
    before = {"msg_b:r": 1, "msg_1:r": 20, **calls}
    assert log.has(both, only_here, scan_fn=last_scan, algo=last_algo) == before
    both, new, later = record(7, "msg_b"), record(300, "msg_n"), record(4000, "msg_l")
    after = {**before, "msg_b:r": 7, "msg_n:r": 300}
    assert log.has(both, new) == after
    assert log.counts() == after                                        # unchanged: from the cache
    assert log.has(both, new, later) == {**after, "msg_l:r": 4000}      # and after every further scan
    log.path.unlink()
    assert log.counts() == {**after, "msg_l:r": 4000}


def test_what_a_file_still_has_is_kept_once(log):
    lines = [record(1), record(30, calls=True), record(2, "msg_2")]
    log.has(*lines)
    log.has(*lines, record(4, "msg_3"))
    assert len(log.rows) == 6 and log.has_only_its_own_rows()


def test_a_request_keeps_the_most_that_its_file_ever_showed(log):
    """The other copy of a session can end in the middle of a request, with its placeholder."""
    full = {"msg_1:r": 105, **CALLS}
    assert log.has(record(105, calls=True)) == full
    assert log.has(record(1)) == full
    assert log.has(record(105, calls=True)) == full
    assert len(log.rows) == 4       # its own three, and the placeholder


@pytest.mark.parametrize("between", [(), ([],), ([], [record(1, "msg_2")])])
def test_a_mistake_of_an_older_version_ends_when_the_message_is_read_again(log, between):
    """Until then nothing better is known."""
    wrong = {"msg_1:r": 90, "msg_1#0": 15, "msg_1#1": 18}
    assert log.has(record(30, calls=True), scan_fn=scan_too_much(3), algo=2) == wrong
    for lines in between:
        assert wrong.items() <= log.has(*lines).items()
    assert log.has(record(30))["msg_1:r"] == 30 and "msg_1#0" not in log.counts()


@pytest.mark.parametrize("before, after", [
    # The same record, with and without one of its ids.
    (record(30, request=None, uuid="u", calls=True), record(30, uuid="u", calls=True)),
    (record(30, request=None, uuid="u", calls=True), record(30, message=None, request=None, uuid="u", calls=True)),
    (record(30, request=None, uuid="urn:uuid:1"), record(30, uuid="urn:uuid:1")),
    (record(30, message=None, uuid=1234), record(30, uuid=1234)),
    (record(30, message=None, request=None), record(30)),
])
def test_a_record_without_both_ids_goes_with_its_line(log, before, after):
    log.has(before)
    log.has(after)
    assert log.has_only_its_own_rows()
    log.has(after, record(1, "msg_2"))
    assert log.has_only_its_own_rows()


def damaged(line, **fields):
    """The line with other values for the record's fields, or its message's ``model``."""
    line = json.loads(line)
    (line["message"] if "model" in fields else line).update(fields)
    return json.dumps(line) + "\n"


ODD = [["bad"], {"a": 1}, 7, True, 1.5, False, 0, None]
DAMAGE = [{field: odd} for field in ("model", "timestamp") for odd in ODD]


@pytest.mark.parametrize("damage", DAMAGE)
@pytest.mark.parametrize("damaged_first", [True, False])
def test_a_damaged_record_stops_no_refresh(log, damage, damaged_first):
    good, bad = record(30), damaged(record(1), **damage)
    assert log.has(bad) == {"msg_1:r": 1}
    assert log.has(*([bad, good] if damaged_first else [good, bad])) == {"msg_1:r": 30}
    assert log.has(good) == {"msg_1:r": 30}
    assert log.has(good, record(2, "msg_2")) == {"msg_1:r": 30, "msg_2:r": 2}


@pytest.mark.parametrize("damage", DAMAGE)
@pytest.mark.parametrize("damaged_name", ["0", "b"])
def test_a_damaged_copy_hides_no_date_or_model(log, damage, damaged_name):
    """build_usage.py leaves out a day that is no date."""
    good = record(30)
    log.has(good)
    alone = picked(log)
    log.next_to_it(damaged_name).has(damaged(good, **damage))
    assert picked(log) == alone and alone["msg_1:r"][0] == "2026-12-22"


@pytest.mark.parametrize("uuid", ODD)
def test_records_with_the_same_damaged_uuid_stay_apart(log, uuid):
    lines = [record(n, f"msg_{n}", request=None, uuid=uuid) for n in (2, 5)]
    assert sorted(log.has(*lines).values()) == [2, 5]
    assert sorted(log.has(record(1, request=None, uuid="u"), *lines).values()) == [1, 2, 5]


@pytest.mark.parametrize("damage", DAMAGE)
def test_a_damaged_record_ties_with_a_kept_one_of_another_file(log, damage):
    """The more complete record comes after the tie."""
    b, c = log.next_to_it("b"), log.next_to_it("c")
    c.has(record(30))
    log.has(record(30), algo=2)
    for lines in ([], [record(1)], []):
        assert log.has(*lines) == {"msg_1:r": 30}
    assert b.has(damaged(record(1), **damage)) == {"msg_1:r": 30}
    assert log.counts() == {"msg_1:r": 30}


def test_a_damaged_row_of_an_earlier_scan_goes_with_its_line(log):
    def as_it_was(path):
        return {"rows": [(key, day, 7, vector) for key, day, _, vector in extract.scan_claude_file(path)["rows"]]}

    log.has(record(1), scan_fn=as_it_was, algo=2)
    assert log.has(record(2, "msg_2")) == {"msg_2:r": 2} and log.has_only_its_own_rows()


RECORDS = st.builds(record, st.integers(0, 9), st.sampled_from(["msg_1", "msg_2", "msg_3"]), calls=st.booleans())
RECORDS |= st.builds(lambda line, damage: damaged(line, **damage), RECORDS, st.sampled_from(DAMAGE))
STEPS = st.tuples(st.sampled_from("abc"), st.lists(RECORDS, max_size=4), st.integers(0, 1), st.booleans())


@settings(max_examples=75, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(st.lists(STEPS, min_size=1, max_size=7))
def test_a_request_counts_the_most_that_the_last_version_to_read_it_saw(log, history):
    """Whatever three files held in turn, while the version of the scan went up now and then."""
    for path in log.path.parent.iterdir():
        path.unlink()
    log.cache.execute("DELETE FROM files")
    version, seen, holds = 1, {}, {}    # seen: {(file, message): (the last version to read it there, all that it read)}
    for name, lines, step, deleted in history:
        version += step
        holds[name] = lines
        changed = log.next_to_it(name)
        got = changed.has(*lines, scan_fn=scan_too_much(10 - version), algo=version)
        for file, held in holds.items():        # a new version reads every file again
            for line in held:
                at = file, json.loads(line)["message"]["id"]
                last, read = seen.get(at, (version, []))
                seen[at] = version, [*(read if last == version else []), line]
        expected = {}
        for number, (last, read) in enumerate(seen.values()):
            other = log.path.with_name(f"{number}.expected")
            other.write_text("".join(read))
            expected[str(other)] = scan_too_much(10 - last)(str(other))
        assert got == counts(expected)
        assert len({repr(row) for row in changed.rows}) <= sum(
            3 * len(read) for (file, _), (_, read) in seen.items() if file == name)
        if deleted:
            changed.path.unlink()
            del holds[name]
            assert log.counts(scan_too_much(10 - version), version) == got


def plainly_deduped(results, origin_for_path):
    """What dedupe_claude_rows() returns, without the packing, and the keys that no file below CLAUDE_ROOT has."""
    picked, vectors, main = {}, {}, set()
    for path in sorted(results):
        for key, day, model, v, *_ in results[path].get("rows", []):
            row, cur = (day, origin_for_path(path), model, v), picked.get(key)
            if cur is not None and v != cur[3]:
                vectors[key] = extract._most_complete(vectors.get(key, cur[3]), v)
            if cur is None or extract._snapshot_rank(*row) > extract._snapshot_rank(*cur):
                picked[key] = row
            if path.startswith("/main/"):
                main.add(key)
    return [(key, (*row[:3], vectors.get(key, row[3]))) for key, row in picked.items()], picked.keys() - main


COUNTS = st.integers(0, 3) | st.sampled_from([2**31, 2**63, 10**30])
ROWS = st.lists(st.tuples(st.sampled_from(["m:r", "m#0", "n:r", "u"]), st.sampled_from(["2026-12-22", "2026-12-23", ""]),
                          st.sampled_from(["claude-a", "claude-b"]), st.lists(COUNTS, min_size=5, max_size=5)), max_size=6)


@settings(max_examples=300, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(st.dictionaries(st.sampled_from(["/a/1", "/main/2", "/main/3", "/z/4"]), st.builds(lambda rows: {"rows": rows}, ROWS) | st.just({})))
def test_packed_requests_are_the_same_in_the_same_order(monkeypatch, results):
    monkeypatch.setattr(extract, "CLAUDE_ROOT", Path("/main"))
    origin = {"/a/1": "automated", "/main/2": "human", "/main/3": "automated", "/z/4": "human"}.get
    plain, elsewhere = plainly_deduped(results, origin)
    packed = extract.dedupe_claude_rows(results, origin)
    assert list(packed.items()) == plain and len(packed) == len(plain)
    assert list(packed.only_in_other_homes().items()) == [(key, row) for key, row in plain if key in elsewhere]


def test_claudes_results_stay_in_the_cache_until_they_are_asked_for(log):
    """All at once, they took 10 GB of memory."""
    log.has(record(1))
    log.next_to_it("b").has(record(2, "msg_2"))
    asked, files = [], [str(path) for path in log.path.parent.glob("*.jsonl")]
    log.cache.set_trace_callback(asked.append)
    results = extract._scan_with_cache(log.cache, "claudecode", files, extract.scan_claude_file, 1, algo=3, may_open=set(files))
    assert sorted(results) == sorted(files) and len(results) == 2 and "gone" not in results
    assert not [query for query in asked if query.startswith("SELECT result") and "gone" not in query]
    assert results[files[0]]["rows"] and [query for query in asked if query.startswith("SELECT result") and files[0] in query]
