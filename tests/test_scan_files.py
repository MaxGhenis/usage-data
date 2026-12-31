"""The processes that scan the session files."""

import json
import multiprocessing
import os
import signal
import sqlite3
import time
from contextlib import closing
from multiprocessing.connection import Connection

import pytest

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
                       for path, rows in ((known, [row]), (new, []))}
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


@pytest.fixture
def log(tmp_path, monkeypatch):
    """One session file: .has(*lines) overwrites it and returns the output tokens of each request after a refresh."""
    monkeypatch.setattr(extract, "CACHE_DB", tmp_path / "cache.sqlite")

    class Log:
        path = tmp_path / "a.jsonl"

        def has(self, *lines, scan_fn=extract.scan_claude_file, algo=3):
            self.path.write_text("".join(lines))
            return self.counts(scan_fn, algo)

        def counts(self, scan_fn=extract.scan_claude_file, algo=3):
            files = [str(self.path)] if self.path.exists() else []
            with closing(extract._cache_conn()) as con:
                results = extract._scan_with_cache(
                    con, "claudecode", files, scan_fn, 1, algo=algo, may_open=set(files))
            self.rows = [tuple(row) for row in results[str(self.path)]["rows"]]
            picked = extract.dedupe_claude_rows(results, lambda path: "human")
            return {key: row[3][4] for key, row in picked.items()}

        def has_these_rows(self):
            return self.rows == extract.scan_claude_file(str(self.path))["rows"]
    return Log()


@pytest.mark.parametrize("last_scan, last_algo, calls", [
    (scan_without_calls, 2, {}), (extract.scan_claude_file, 3, {"msg_a#0": 5, "msg_a#1": 6})])
def test_a_request_once_read_stays_when_its_file_is_overwritten(log, last_scan, last_algo, calls):
    """December 30, 2026: one copy of a session was overwritten with the other, which lacked 1,839 of its requests."""
    both, only_here = record(1, "msg_b"), record(20, "msg_a", calls=True)
    before = {"msg_b:r": 1, "msg_a:r": 20, **calls}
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
    assert len(log.rows) == 6 and log.has_these_rows()


def test_a_request_keeps_the_most_that_its_file_ever_showed(log):
    """The other copy of a session can end in the middle of a request, with its placeholder."""
    full = {"msg_1:r": 105, "msg_1#0": 5, "msg_1#1": 6}
    assert log.has(record(105, calls=True)) == full
    assert log.has(record(1)) == full
    assert log.has(record(105, calls=True)) == full


def scan_too_much(path):
    """As a version with a mistake might have."""
    return {"rows": [(key, day, model, [n * 3 for n in vector])
                     for key, day, model, vector in extract.scan_claude_file(path)["rows"]]}


def test_older_rules_say_nothing_about_a_message_that_the_file_still_has(log):
    assert log.has(record(30, calls=True), scan_fn=scan_too_much, algo=2) == {"msg_1:r": 90, "msg_1#0": 15, "msg_1#1": 18}
    assert log.has(record(30), record(1, "msg_2")) == {"msg_1:r": 30, "msg_2:r": 1}


@pytest.mark.parametrize("before, after", [
    # The same record, with and without one of its ids.
    (record(30, request=None, uuid="u", calls=True), record(30, uuid="u", calls=True)),
    (record(30, request=None, uuid="u", calls=True), record(30, message=None, request=None, uuid="u", calls=True)),
    (record(30, message=None, uuid=1234), record(30, uuid=1234)),
    (record(30, message=None, request=None), record(30)),
])
def test_a_record_without_both_ids_goes_with_its_line(log, before, after):
    log.has(before)
    log.has(after)
    assert log.has_these_rows()
    log.has(after, record(1, "msg_2"))
    assert log.has_these_rows()
