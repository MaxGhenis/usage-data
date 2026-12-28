"""The processes that scan the session files."""

import multiprocessing
import os
import signal
import sqlite3
import time
from contextlib import closing
from multiprocessing.connection import Connection

import pytest

import extract
from test_codex_archives import archive, cached
from test_codex_inheritance import context, scan as write_session, token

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


def remove_before_reading(path):
    os.unlink(path)
    return extract.scan_codex_file(path)


def test_an_archive_lost_in_a_worker_keeps_its_counters_in_this_run(tmp_path):
    plain = tmp_path / "one.jsonl"
    write_session(plain, [context(), token([100, 40, 20], [100, 40, 20])])
    path = str(archive(plain))
    with closing(extract._cache_conn()) as con:
        previous = cached(con, [path])[path]["token_stream"]
        assert previous
        with open(path, "ab") as changed:
            changed.write(b"x")  # force a new scan after stat()
        results = extract._scan_with_cache(con, "codex", [path], remove_before_reading,
                                           workers=1, algo=extract.CODEX_SCAN_ALGO, may_open={path})
        assert not os.path.exists(path)
        assert results[path]["token_stream"] == previous
        assert not results[path]["_cache"]["present"]
        assert con.execute("SELECT stem, present FROM files").fetchall() == [("one", 0)]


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
