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


def request(message, output, request_id="r", advisor=False):
    usage = {"input_tokens": 1, "output_tokens": output}
    if advisor:
        usage["iterations"] = [{"type": "advisor_message", "model": "claude-fable-5-2", "input_tokens": 5}]
    return json.dumps({"type": "assistant", "timestamp": "2026-12-22T17:00:00Z", "requestId": request_id,
                       "message": {"id": message, "model": "claude-opus-5-6", "usage": usage}}) + "\n"


@pytest.mark.parametrize("last_algo", [2, 3])
def test_a_request_once_read_stays_when_its_file_is_overwritten(tmp_path, monkeypatch, last_algo):
    """December 30, 2026: one copy of a session was overwritten with the other, which lacked 1,839 of its requests."""
    monkeypatch.setattr(extract, "CACHE_DB", tmp_path / "cache.sqlite")
    log, con = tmp_path / "a.jsonl", extract._cache_conn()

    def outputs(algo=3):
        results = extract._scan_with_cache(
            con, "claudecode", [str(log)], extract.scan_claude_file, 1, algo=algo, may_open={str(log)})
        picked = extract.dedupe_claude_rows(results, lambda path: "human")
        assert len(results[str(log)]["rows"]) == len(picked)
        return {key: row[3][4] for key, row in picked.items()}

    log.write_text(request("both", 1) + request("only here", 20, advisor=True))
    before = {"both:r": 1, "only here:r": 20, "only here#0": 0}
    assert outputs(last_algo) == before
    log.write_text(request("both", 7) + request("new", 300))
    after = {**before, "both:r": 7, "new:r": 300}
    assert outputs() == after
    assert outputs() == after                           # unchanged: from the cache
    log.write_text(request("both", 7) + request("new", 300) + request("later", 4000))
    assert outputs() == {**after, "later:r": 4000}      # and after every further scan
    log.unlink()
    assert extract._scan_with_cache(con, "claudecode", [], extract.scan_claude_file, 1, algo=3, may_open=set())
    con.close()
