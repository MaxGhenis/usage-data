"""Logpile's database can be read at any time, is never written, and a failed read changes no figure."""

import json
import os
import sqlite3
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


def add(con, name, source, origin, user, assistant):
    con.execute("INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?)",
                (name, source, origin, build_usage.USERNAME, f"{DAY}T10:00:00Z", user, assistant))
    con.commit()


def test_reading_after_a_sync_ended_normally_leaves_no_trace(database):
    before = database.read_bytes(), database.stat().st_mtime_ns
    assert build_usage.read_msgs_by_day() == COUNTS
    assert extract.load_origin_map() == ORIGINS
    assert (database.read_bytes(), database.stat().st_mtime_ns) == before
    assert os.listdir(database.parent) == [database.name]


def test_reading_during_a_sync_sees_what_it_has_saved(database):
    with closing(sqlite3.connect(database)) as sync:
        add(sync, "three", "claudecode", "human_direct", 1, 1)
        assert database.with_name("logpile.db-wal").stat().st_size > 0
        assert build_usage.read_msgs_by_day()[DAY]["human"]["claude"] == 9
        assert extract.load_origin_map() == {**ORIGINS, "three": "human"}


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


@pytest.mark.parametrize("damage", ["gone", "broken"])
def test_a_failed_read_keeps_the_last_figures(database, tmp_path, monkeypatch, capsys, damage):
    daily = extract.DailyUsage()
    daily[DAY]["human"]["claude"]["claude-opus-5-6"] = [1_000_000, 0, 0, 0, 10]
    daily[DAY]["automated"]["codex"]["gpt-6.3-astra"] = [1_000_000, 0, 0, 0, 10]
    page = build_usage.build(daily, build_usage.read_msgs_by_day(), {}, {})
    assert page["summary"]["lifetime"]["all"]["total"]["msgs"] == 18
    monkeypatch.setattr(build_usage, "PAGE", tmp_path / "usage.json")
    build_usage.PAGE.write_text(json.dumps(page))
    with closing(sqlite3.connect(":memory:")) as cache:
        assert extract.load_origin_map(cache) == ORIGINS
        database.unlink() if damage == "gone" else database.write_bytes(b"no database" * 1000)
        capsys.readouterr()

        again = build_usage.build(daily, build_usage.read_msgs_by_day(), {}, {})

        assert (again["daily"], again["summary"]) == (page["daily"], page["summary"])
        assert extract.load_origin_map(cache) == ORIGINS
    said = capsys.readouterr().out
    assert "keeping the message counts of the last page" in said
    assert ("DatabaseError" in said) == (damage == "broken")
