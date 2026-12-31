"""The processes that scan the session files."""

import multiprocessing
import os
import signal
import sqlite3
import time
from contextlib import closing
from multiprocessing.connection import Connection
from pathlib import Path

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

    con.execute("INSERT INTO files VALUES (?, 'known', 'claudecode', 1, 1.0, 1, ?, 2)", (known, '{"rows": [7]}'))
    assert scan_all(cannot_read, 3) == {known: {"rows": [7], "_cache": {"algo": 2, "present": False}}}
    assert con.execute("SELECT path, size, present, result, algo FROM files").fetchall() == [
        (known, 1, 0, '{"rows": [7]}', 2)]
    results = scan_all(extract.scan_claude_file, 3)      # the next refresh tries again
    assert results == {path: {"rows": [], "_cache": {"algo": 3, "present": True}} for path in (known, new)}
    con.close()


def test_claude_code_has_other_homes(tmp_path, monkeypatch):
    """One for each Subfleet login and one for each Cowork session, where other .jsonl files, such as its audit log, aren't session files."""
    monkeypatch.setattr(extract, "CODEX_ROOTS", [])
    monkeypatch.setattr(extract, "CLAUDE_ROOT", tmp_path / ".claude/projects")
    monkeypatch.setattr(extract, "LOGINS", tmp_path / "logins")
    monkeypatch.setattr(extract, "COWORK", tmp_path / "cowork")
    monkeypatch.setattr(extract.antigravity, "files", lambda: [])
    ours = {str(tmp_path / name): origin for name, origin in (
        (".claude/projects/a/1.jsonl", "human"),
        ("logins/one/projects/a/2.jsonl", "automated"),
        ("cowork/user/org/local_1/.claude/projects/b/3.jsonl", "human"),
        ("cowork/user/org/local_1/.claude/projects/b/3/subagents/agent-4.jsonl", "automated"),
        ("cowork/user/org/agent/local_5/.claude/projects/c/5.jsonl", "human"))}
    others = [str(tmp_path / name) for name in (
        "logins/one/history.jsonl",
        "cowork/user/org/local_1/audit.jsonl",
        "cowork/user/org/local_1/outputs/projects/data.jsonl",
        "cowork/user/org/local_1/.claude/other/6.jsonl")]
    for path in map(Path, [*ours, *others]):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    found = extract.session_files()["claude"]
    assert {path: extract._claude_origin(path, {}) for path in found} == ours and len(found) == len(ours)
    assert extract._claude_origin(found[1], {"2": "human"}) == "human"      # Logpile's word comes first
    monkeypatch.setattr(extract, "LOGINS", tmp_path / "none")
    monkeypatch.setattr(extract, "COWORK", tmp_path / "none")
    assert extract.session_files()["claude"] == list(ours)[:1]
