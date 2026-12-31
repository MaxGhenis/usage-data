"""Logpile's database can be read at any time, is never written, and a failed read changes no figure."""

import json
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing

import pytest

import build_usage
import extract

DAY = "2026-12-20"
COUNTS = {DAY: {"human": {"claude": 7}, "automated": {"codex": 11}}}
ORIGINS = {"one": "human", "two": "automated"}


@pytest.fixture
def database(tmp_path, monkeypatch):
    """As a sync that ended normally leaves it: a WAL database without its two side files."""
    path = tmp_path / "logpile.db"
    with closing(sqlite3.connect(path)) as con:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("CREATE TABLE sessions (session_id, source, session_origin, username, first_timestamp,"
                    " user_message_count, assistant_message_count)")
        add(con, "one", "claudecode", "human_direct", 3, 4)
        add(con, "two", "codex", "exec", 5, 6)
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    for end in ("-wal", "-shm"):   # Apple's SQLite leaves them, others don't
        path.with_name(path.name + end).unlink(missing_ok=True)
    monkeypatch.setattr(extract, "LOGPILE_DB", path)
    monkeypatch.setattr(extract.time, "sleep", lambda seconds: None)
    return path


def files(database):
    return {path.name: (path.read_bytes(), path.stat().st_mtime_ns) for path in database.parent.glob("logpile.db*")}


def add(con, name, source, origin, user, assistant):
    con.execute("INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?)",
                (name, source, origin, build_usage.USERNAME, f"{DAY}T10:00:00Z", user, assistant))
    con.commit()


def test_reading_after_a_sync_ended_normally_leaves_no_trace(database):
    before = files(database)
    assert build_usage.read_msgs_by_day() == COUNTS
    assert extract.load_origin_map() == ORIGINS
    assert files(database) == before and list(before) == [database.name]


def test_reading_during_a_sync_sees_what_it_has_saved(database):
    # The sync is a program of its own, as in life: within one, SQLite shares the open files.
    script = """if True:
        import sqlite3, sys
        con = sqlite3.connect(sys.argv[1])
        for name in sys.stdin:
            con.execute("INSERT INTO sessions VALUES (?, 'claudecode', 'human_direct', ?, ?, 1, 1)",
                        (name.strip(), *sys.argv[2:]))
            con.commit()
            print("saved", flush=True)"""
    with subprocess.Popen([sys.executable, "-c", script, str(database), build_usage.USERNAME, f"{DAY}T10:00:00Z"],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1) as sync:
        for number, name in enumerate(("three", "four", "five"), 1):
            print(name, file=sync.stdin)
            assert sync.stdout.readline() == "saved\n"
            before = files(database)
            assert before["logpile.db-wal"][0]
            assert build_usage.read_msgs_by_day()[DAY]["human"]["claude"] == 7 + 2 * number
            assert extract.load_origin_map()[name] == "human"
            assert files(database) == before
        sync.stdin.close()


@pytest.mark.parametrize("left", ["both", "both, empty", "no index"])
def test_reading_after_a_sync_broke_off_writes_nothing(database, tmp_path, monkeypatch, capsys, left):
    crashed = tmp_path / "crashed" / database.name
    crashed.parent.mkdir()
    with closing(sqlite3.connect(database)) as sync:
        add(sync, "three", "claudecode", "human_direct", 1, 1)
        if left == "both, empty":
            sync.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        for name in files(database):
            if not (left == "no index" and name.endswith("-shm")):
                shutil.copy2(database.with_name(name), crashed.with_name(name))
    monkeypatch.setattr(extract, "LOGPILE_DB", crashed)
    before = files(crashed)
    rows = extract.read_logpile("SELECT count(*) FROM sessions")
    if left == "no index":   # what the sync saved last can't be read without writing, so the old figures stay
        assert rows is None and "logpile.db can't be read" in capsys.readouterr().out
    else:
        assert rows == [(3,)]
    assert files(crashed) == before


@pytest.mark.parametrize("ends", [True, False])
def test_an_answer_from_before_a_sync_does_not_count(database, monkeypatch, ends):
    connect, syncs = sqlite3.connect, []

    class Closing(closing):
        """A sync comes in while the first query runs."""
        def __exit__(self, *error):
            super().__exit__(*error)
            if not syncs:
                syncs.append(connect(database))
                add(syncs[0], "three", "claudecode", "human_direct", 1, 1)
                if ends:
                    syncs[0].execute("PRAGMA wal_checkpoint(TRUNCATE)")
                    syncs[0].close()
                    for end in ("-wal", "-shm"):
                        database.with_name(database.name + end).unlink(missing_ok=True)

    monkeypatch.setattr(extract, "closing", Closing)
    assert build_usage.read_msgs_by_day()[DAY]["human"]["claude"] == 9
    syncs[0].close()


@pytest.mark.parametrize("damage", ["gone", "broken", "closed"])
def test_a_failed_read_keeps_the_last_figures(database, tmp_path, monkeypatch, capsys, request, damage):
    daily = extract.DailyUsage()
    daily[DAY]["human"]["claude"]["claude-opus-5-6"] = [1_000_000, 0, 0, 0, 10]
    daily[DAY]["automated"]["codex"]["gpt-6.3-astra"] = [1_000_000, 0, 0, 0, 10]
    page = build_usage.build(daily, build_usage.read_msgs_by_day(), {}, {})
    assert page["summary"]["lifetime"]["all"]["total"]["msgs"] == 18
    monkeypatch.setattr(build_usage, "PAGE", tmp_path / "usage.json")
    build_usage.PAGE.write_text(json.dumps(page))
    with closing(sqlite3.connect(":memory:")) as cache:
        assert extract.load_origin_map(cache) == ORIGINS
        if damage == "gone":
            database.unlink()
        elif damage == "broken":
            database.write_bytes(b"no database" * 1000)
        else:
            locked = tmp_path / "locked"
            locked.mkdir()
            monkeypatch.setattr(extract, "LOGPILE_DB", database.rename(locked / database.name))
            locked.chmod(0)
            request.addfinalizer(lambda: locked.chmod(0o700))
        capsys.readouterr()

        again = build_usage.build(daily, build_usage.read_msgs_by_day(), {}, {})

        assert (again["daily"], again["summary"]) == (page["daily"], page["summary"])
        assert extract.load_origin_map(cache) == ORIGINS
    said = capsys.readouterr().out
    assert "keeping the message counts of the last page" in said
    assert {"gone": "FileNotFoundError", "broken": "DatabaseError", "closed": "PermissionError"}[damage] in said


def test_failed_reads_keep_the_figures_of_a_transcript_that_goes_during_the_scan(database, tmp_path, monkeypatch):
    projects = tmp_path / "projects"
    projects.mkdir()
    for name, day in (("one", DAY), ("later", "2026-12-21")):
        (projects / f"{name}.jsonl").write_text(json.dumps(
            {"type": "assistant", "timestamp": f"{day}T10:00:00Z", "requestId": name,
             "message": {"id": name, "model": "claude-opus-5-6",
                         "usage": {"input_tokens": 100, "output_tokens": 10}}}) + "\n")
    monkeypatch.setattr(extract, "CODEX_ROOTS", [])
    monkeypatch.setattr(extract, "CLAUDE_ROOT", projects)
    monkeypatch.setattr(extract, "COWORK", tmp_path / "none")
    monkeypatch.setattr(extract, "LOGINS", tmp_path / "none")
    monkeypatch.setattr(extract, "CACHE_DB", tmp_path / "scan-cache.sqlite")
    monkeypatch.setattr(extract, "SEED_PATH", tmp_path / "none.json")
    monkeypatch.setattr(build_usage, "PAGE", tmp_path / "usage.json")
    listing = extract.session_files

    def then_one_goes():
        files = listing()
        (projects / "one.jsonl").unlink(missing_ok=True)
        return files

    def figures():
        page = build_usage.build(extract.extract_daily(workers=1), build_usage.read_msgs_by_day(), {}, {})
        build_usage.PAGE.write_text(json.dumps(page))
        return page["daily"], page["summary"]

    before = figures()
    claude = before[0][0]["human"]["claude"]
    assert (before[0][0]["date"], claude["tokens"], claude["msgs"]) == (DAY, 110, 7)
    database.write_bytes(b"no database" * 1000)
    monkeypatch.setattr(extract, "session_files", then_one_goes)
    assert figures() == before      # it goes between the listing and stat()
    assert figures() == before      # each page takes its message counts from the one before
