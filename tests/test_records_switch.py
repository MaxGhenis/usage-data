"""Message counts reach the page only while the local file RECORDS-ON exists."""

import sqlite3
from contextlib import closing

import pytest

import build_usage
import extract

DAY = "2026-12-20"


@pytest.mark.parametrize("on, records", [(False, 0), (True, 18)])
def test_only_the_message_counts_depend_on_the_switch(tmp_path, monkeypatch, on, records):
    database = tmp_path / "logpile.db"
    with closing(sqlite3.connect(database)) as con, con:
        con.execute("CREATE TABLE sessions (source, session_origin, username, first_timestamp,"
                    " user_message_count, assistant_message_count)")
        con.executemany("INSERT INTO sessions VALUES (?, 'human_direct', 'maxghenis', ?, ?, ?)",
                        [("claudecode", f"{DAY}T10:00:00Z", 3, 4), ("codex", f"{DAY}T11:00:00Z", 5, 6)])
    monkeypatch.setattr(build_usage, "LOGPILE_DB", database)
    monkeypatch.setattr(extract, "LOGPILE_DB", database)
    monkeypatch.setattr(build_usage, "RECORDS_ON", tmp_path / "RECORDS-ON")
    if on:
        build_usage.RECORDS_ON.touch()
    daily = extract.DailyUsage()
    daily[DAY]["human"]["claude"]["claude-opus-5-6"] = [1_000_000, 0, 0, 0, 10]

    page = build_usage.build(daily, build_usage.read_msgs_by_day(), {DAY: {"claude": 2, "codex": 1}}, {})

    total = page["summary"]["lifetime"]["all"]["total"]
    assert total == {"tokens": 1_000_010, "cost": pytest.approx(4, abs=0.01), "msgs": records, "prompts": 3}
    assert sum(day[group][client]["msgs"] for day in page["daily"]
               for group in ("human", "automated") for client in ("claude", "codex", "other")) == records


def test_the_switch_is_off_in_a_fresh_copy():
    assert build_usage.RECORDS_ON.name in (build_usage.RECORDS_ON.parent / ".gitignore").read_text().split()
