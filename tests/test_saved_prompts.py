"""A day's prompts never fall, whatever happens to the session files."""

import builtins
import json
import os
import shutil
import sqlite3
import tempfile
import time
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings, strategies as st

import build_usage
import extract
from test_codex_archives import archive

DAYS = ("2026-10-01", "2026-10-02")


def claude_text(prompts):
    """A session with this many prompts on each of DAYS, among lines that are none."""
    lines = [{"type": "assistant", "timestamp": DAYS[0] + "T09:00:00Z", "message": {"role": "assistant"}},
             {"type": "user", "userType": "external", "timestamp": DAYS[0] + "T09:00:00Z",
              "message": {"role": "user", "content": [{"type": "tool_result"}]}}]
    lines += [{"type": "user", "userType": "external", "timestamp": f"{day}T10:00:{n:02}Z",
               "message": {"role": "user", "content": "hello"}}
              for day, count in zip(DAYS, prompts) for n in range(count)]
    return "".join(json.dumps(line) + "\n" for line in lines)


def codex_text(prompts, source="cli"):
    lines = [{"type": "session_meta", "payload": {"source": source}},
             {"type": "event_msg", "timestamp": DAYS[0] + "T09:00:00Z", "payload": {"type": "token_count"}}]
    lines += [{"type": "event_msg", "timestamp": f"{day}T10:00:{n:02}Z", "payload": {"type": "user_message"}}
              for day, count in zip(DAYS, prompts) for n in range(count)]
    return "".join(json.dumps(line) + "\n" for line in lines)


TEXT = {"claude": claude_text, "codex": codex_text}
COUNTER = {"claude": "_claude_prompts", "codex": "_codex_prompts"}
PLACES = {"claude": (".claude/projects/one", ".claude/projects/two"),
          "codex": (".codex/sessions/2026/10/01", ".codex/archived_sessions")}


class Mac:
    """A made-up home folder, and what the refresh counts in it."""

    def __init__(self, home, patch):
        self.home, self.shut, self.clock = Path(home), set(), 1790000000
        patch.setattr(extract, "CACHE_DB", self.home / "scan-cache.sqlite")
        patch.setattr(Path, "home", lambda: self.home)

    def path(self, client, name="s", place=0):
        return self.home / PLACES[client][place] / f"{name}.jsonl"

    def write(self, client, prompts, name="s", place=0, **kwargs):
        path = self.path(client, name, place)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(TEXT[client](prompts, **kwargs))
        return self.stamp(path)

    def stamp(self, path):
        """Give the file a time of its own. Some disks round the time, and two quick writes would share it."""
        self.clock += 1
        os.utime(path, (self.clock, self.clock))
        return path

    def count(self):
        files = build_usage.prompt_files()
        may_open = {path for paths in files for path in paths} - {str(path) for path in self.shut}
        found = build_usage._count_prompts(files, may_open)
        return {client: tuple(found[day][client] if day in found else 0 for day in DAYS) for client in TEXT}

    def rows(self, table):
        con = sqlite3.connect(extract.CACHE_DB)
        try:
            return con.execute(f"SELECT * FROM {table}").fetchall()
        finally:
            con.close()


@pytest.fixture
def mac(tmp_path, monkeypatch):
    return Mac(tmp_path, monkeypatch)


@pytest.fixture
def opened(mac, monkeypatch):
    """The name of every session file opened from here on."""
    seen, real = [], builtins.open

    def spy(file, *args, **kwargs):
        if str(file).endswith(".jsonl"):
            seen.append(Path(file).stem)
        return real(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", spy)
    return seen


both = pytest.mark.parametrize("client", list(TEXT))


def deleted(mac, path):
    path.unlink()


def compressed(mac, path):
    result = archive(path)
    path.unlink()
    return result


def renamed(mac, path):
    path.rename(path.with_name("t.jsonl"))


def moved(mac, path):
    client = "codex" if ".codex" in str(path) else "claude"
    new = mac.path(client, place=1)
    new.parent.mkdir(parents=True, exist_ok=True)
    path.rename(new)


def cut_off(mac, path):
    path.write_text(path.read_text()[:-200])


def emptied(mac, path):
    path.write_text("")


def closed(mac, path):
    mac.shut = {path}


def everything_deleted(mac, path):
    for folder in (".claude", ".codex"):
        shutil.rmtree(mac.home / folder, ignore_errors=True)


@both
@pytest.mark.parametrize("happens", [
    deleted, compressed, renamed, moved, cut_off, emptied, closed, everything_deleted])
def test_no_day_changes_whatever_happens_to_a_file(mac, client, happens):
    mac.write(client, (1, 1), "other")
    path = mac.write(client, (2, 3))
    assert mac.count()[client] == (3, 4)
    happens(mac, path)
    for _ in range(2):
        assert mac.count()[client] == (3, 4)
    mac.shut = set()
    mac.write(client, (1, 1), "other")
    for place in (0, 1):
        mac.path(client, place=place).unlink(missing_ok=True)
    mac.path(client, "t").unlink(missing_ok=True)
    mac.write(client, (2, 3))                    # everything is back as it was
    assert mac.count()[client] == (3, 4)


@both
def test_two_files_of_one_session_add_up_also_when_one_goes(mac, client):
    first = mac.write(client, (5, 0))
    second = mac.write(client, (0, 3), place=1)
    assert mac.count()[client] == (5, 3)
    first.unlink()
    assert mac.count()[client] == (5, 3)
    second.rename(first)
    assert mac.count()[client] == (5, 3)


def test_saved_plain_and_archived_counts_share_one_daily_maximum(mac, monkeypatch):
    plain = mac.write("codex", (3, 1))
    assert mac.count()["codex"] == (3, 1)
    other = mac.write("codex", (2, 4), place=1)
    compressed = archive(other)
    other.unlink()

    reads, reader = [], build_usage._session_text

    def record(path):
        reads.append(Path(path))
        return reader(path)

    monkeypatch.setattr(build_usage, "_session_text", record)
    assert mac.count()["codex"] == (3, 4)  # saved plain file and new archive
    assert mac.count()["codex"] == (3, 4)  # both saved
    assert reads == [compressed]
    assert {row[0] for row in mac.rows("prompt_files")} == {str(plain), str(compressed)}

    plain.unlink()
    new = mac.write("codex", (2, 1), "new")
    assert mac.count()["codex"] == (4, 5)  # the old plain row cannot add to today's files
    assert reads == [compressed, new]
    assert sorted(mac.rows("prompt_days")) == [("codex", DAYS[0], 4), ("codex", DAYS[1], 5)]


@both
def test_a_session_goes_on_after_its_first_file_has_gone(mac, client):
    mac.write(client, (5, 0)).unlink()
    assert mac.count()[client] == (0, 0)
    path = mac.write(client, (5, 0))
    mac.count()
    path.unlink()
    mac.write(client, (0, 3), place=1)
    assert mac.count()[client] == (5, 3)
    mac.write(client, (0, 7), place=1)
    assert mac.count()[client] == (5, 7)


@both
def test_only_new_and_changed_files_are_opened(mac, opened, client):
    mac.write(client, (1, 0), "same")
    mac.write(client, (1, 0), "grows")
    assert mac.count()[client] == (2, 0)
    assert sorted(opened) == ["grows", "same"]
    opened.clear()
    mac.write(client, (1, 2), "grows")
    mac.write(client, (0, 1), "new")
    assert mac.count()[client] == (2, 3)
    assert sorted(opened) == ["grows", "new"]
    opened.clear()
    assert mac.count()[client] == (2, 3)
    assert not opened


@both
def test_a_closed_file_is_never_opened(mac, opened, client):
    mac.write(client, (1, 0), "other")
    mac.shut = {mac.write(client, (2, 0))}
    assert mac.count()[client] == (1, 0)
    assert opened == ["other"]
    mac.shut = set()
    assert mac.count()[client] == (3, 0)


@both
def test_a_file_that_cannot_be_read_lowers_nothing_and_is_tried_again(mac, monkeypatch, client):
    path = mac.write(client, (2, 0))
    mac.count()
    mac.write(client, (2, 5))
    real = builtins.open

    def fail(file, *args, **kwargs):
        if str(file) == str(path):
            raise PermissionError(file)
        return real(file, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(builtins, "open", fail)
        assert mac.count()[client] == (2, 0)
    assert mac.count()[client] == (2, 5)


@both
def test_a_new_counting_rule_reads_every_file_again(mac, opened, monkeypatch, client):
    mac.write(client, (1, 0), "left")
    mac.write(client, (2, 0), "gone").unlink()
    mac.count()
    opened.clear()
    monkeypatch.setattr(build_usage, "PROMPT_ALGO", build_usage.PROMPT_ALGO + 1)
    monkeypatch.setattr(build_usage, COUNTER[client], lambda _lines: {DAYS[0]: 4})
    assert mac.count()[client] == (4, 0)
    assert opened == ["left"]


@both
def test_a_run_that_breaks_off_keeps_the_files_it_has_read(mac, opened, monkeypatch, client):
    for name in "abc":
        mac.write(client, (1, 0), name)
    monkeypatch.setattr(build_usage, "SAVE_EVERY", 1)
    real = getattr(build_usage, COUNTER[client])

    def stop_at_the_third(lines):
        if len(opened) == 3:
            raise RuntimeError("stopped")
        return real(lines)

    with monkeypatch.context() as patch:
        patch.setattr(build_usage, COUNTER[client], stop_at_the_third)
        with pytest.raises(RuntimeError, match="stopped"):
            mac.count()
    assert len(mac.rows("prompt_files")) == 2 and not mac.rows("prompt_days")
    unread = opened.pop()
    opened.clear()
    assert mac.count()[client] == (3, 0)
    assert opened == [unread]


@both
def test_a_prompt_typed_during_the_count_is_counted_next_time(mac, monkeypatch, client):
    path = mac.write(client, (1, 0))
    real = getattr(build_usage, COUNTER[client])

    def and_then_one_more(lines):
        counts = real(lines)
        path.write_text(TEXT[client]((1, 1)))
        return counts

    with monkeypatch.context() as patch:
        patch.setattr(build_usage, COUNTER[client], and_then_one_more)
        assert mac.count()[client] == (1, 0)
    assert mac.count()[client] == (1, 1)


def count_these(client, *paths):
    files = tuple([str(path) for path in paths] if name == client else [] for name in ("history", "claude", "codex"))
    found = build_usage._count_prompts(files, {str(path) for path in paths})
    return tuple(found[day][client] if day in found else 0 for day in DAYS)


@both
@pytest.mark.parametrize("comes_back_empty", (False, True))
def test_a_file_that_moves_during_the_count_counts_once(mac, monkeypatch, client, comes_back_empty):
    path, empty = mac.write(client, (5, 0)), mac.write(client, (0, 0), place=1)
    moves = [1]
    real = getattr(build_usage, COUNTER[client])

    def then_it_moves(lines):
        counts = real(lines)
        if moves:
            moves.pop()
            path.replace(empty)
            if comes_back_empty:
                mac.write(client, (0, 0))
        return counts

    monkeypatch.setattr(build_usage, COUNTER[client], then_it_moves)
    assert count_these(client, path, empty) == (5, 0)
    assert mac.count()[client] == (5, 0)


@both
def test_a_count_is_saved_with_the_file_it_came_from(mac, monkeypatch, client):
    path, full = mac.write(client, (0, 0)), mac.write(client, (5, 0), "full")
    aside, real = mac.home / "aside", builtins.open

    def swap_first(file, *args, **kwargs):
        if str(file) == str(path) and not aside.exists():
            path.rename(aside)
            full.rename(path)
        return real(file, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(builtins, "open", swap_first)
        assert count_these(client, path) == (5, 0)
    path.rename(full)
    aside.rename(path)
    assert mac.count()[client] == (5, 0)


@both
def test_a_slow_run_does_not_undo_a_newer_one(mac, monkeypatch, client):
    path = mac.write(client, (1, 0))
    real, finds = build_usage._prompts_in, []

    def slow(*args):
        found = real(*args)
        if not finds:
            finds.append(found)                  # a whole newer run, before this one saves its days
            mac.write(client, (1, 0), "a")
            mac.write(client, (1, 0), "b")
            finds.append(mac.count()[client])
        return found

    monkeypatch.setattr(build_usage, "_prompts_in", slow)
    assert mac.count()[client] == (3, 0)
    assert finds[1] == (3, 0)
    path.unlink()
    assert mac.count()[client] == (3, 0)


def test_automated_codex_sessions_have_no_prompts(mac):
    mac.write("codex", (3, 0), source="exec")
    mac.write("codex", (3, 0), "child", source={"subagent": {}})
    assert mac.count()["codex"] == (0, 0)


def write_history(mac, stamps):
    path = mac.home / ".claude/history.jsonl"
    path.parent.mkdir(exist_ok=True)
    path.write_text("".join(json.dumps({"display": f"prompt {n}", "timestamp": stamp}) + "\n"
                            for n, stamp in enumerate(stamps)))
    return path


def test_the_larger_of_history_and_sessions_counts(mac):
    noon = 1790870400000   # 2026-10-01, 12:00 in New York
    mac.write("claude", (1, 2))
    path = write_history(mac, [noon] * 3)
    assert mac.count()["claude"] == (3, 2)
    path.unlink()
    assert mac.count()["claude"] == (3, 2)


@pytest.mark.parametrize("zone", ["America/New_York", "Asia/Kolkata", "Pacific/Honolulu"])
def test_travelling_moves_no_prompt_to_another_day(mac, monkeypatch, zone):
    evening = 1790899200000   # 2026-10-01, 20:00 in New York, and 2026-10-02 in UTC and India
    write_history(mac, [evening] * 2)
    assert mac.count()["claude"] == (2, 0)
    monkeypatch.setenv("TZ", zone)
    time.tzset()
    try:
        write_history(mac, [evening] * 3)
        assert mac.count()["claude"] == (3, 0)
    finally:
        monkeypatch.undo()
        time.tzset()


def test_an_older_cache_gets_the_tables_and_keeps_its_rows(mac):
    con = sqlite3.connect(extract.CACHE_DB)
    con.execute("CREATE TABLE files (path TEXT PRIMARY KEY, stem TEXT NOT NULL, client TEXT NOT NULL, "
                "size INTEGER NOT NULL, mtime REAL NOT NULL, present INTEGER NOT NULL DEFAULT 1, result TEXT NOT NULL)")
    con.execute("INSERT INTO files VALUES ('/gone', 'gone', 'codex', 1, 1.0, 0, '{}')")
    con.commit()
    con.close()
    mac.write("claude", (1, 0))
    assert mac.count()["claude"] == (1, 0)
    assert [row[0] for row in mac.rows("files")] == ["/gone"]


def test_the_cache_holds_only_counts(mac):
    mac.write("claude", (2, 0))
    mac.write("codex", (0, 2))
    mac.count()
    assert sorted(mac.rows("prompt_days")) == [("claude", DAYS[0], 2), ("codex", DAYS[1], 2)]
    assert sorted(row[-1] for row in mac.rows("prompt_files")) == ['{"2026-10-01": 2}', '{"2026-10-02": 2}']


STEPS = st.lists(st.tuples(
    st.sampled_from(list(TEXT)), st.sampled_from(("write", "write", "delete", "move", "copy", "compress", "close", "open")),
    st.sampled_from(("a", "b")), st.integers(0, 1), st.sampled_from(("a", "b")), st.integers(0, 1),
    st.tuples(st.integers(0, 4), st.integers(0, 4)), st.booleans()), max_size=20)


@settings(max_examples=300, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(STEPS)
def test_each_day_counts_the_most_that_was_ever_on_disk_and_open(steps):
    with tempfile.TemporaryDirectory() as home, pytest.MonkeyPatch.context() as patch:
        mac, disk, most = Mac(home, patch), {}, {client: [0, 0] for client in TEXT}
        for client, step, name, place, to_name, to_place, prompts, refresh in [*steps, ("claude", "", "a", 0, "a", 0, (0, 0), True)]:
            path, to = mac.path(client, name, place), mac.path(client, to_name, to_place)
            if step == "write":
                disk[path] = client, prompts
                mac.write(client, prompts, name, place)
            elif step == "close":
                mac.shut.add(path)
            elif step == "open":
                mac.shut.discard(path)
            elif path in disk and step in ("delete", "compress"):
                row = disk.pop(path)
                if step == "compress" and client == "codex":
                    disk[compressed(mac, path)] = row
                else:
                    path.unlink()
            elif path in disk and step in ("move", "copy") and to != path:
                to.parent.mkdir(parents=True, exist_ok=True)
                mac.stamp(shutil.copy(path, to))
                disk[to] = disk[path]
                if step == "move":
                    del disk[path]
                    path.unlink()
            if refresh:
                for client in TEXT:
                    here = {}
                    for path, (owner, held) in disk.items():
                        if owner == client and path not in mac.shut:
                            # Codex files of one name are copies, and the larger count holds for each day.
                            key = path.name.removesuffix(".zst") if client == "codex" else path
                            here[key] = [max(pair) for pair in zip(here.get(key, (0, 0)), held)]
                    most[client] = [max(old, sum(held[i] for held in here.values())) for i, old in enumerate(most[client])]
                assert mac.count() == {client: tuple(days) for client, days in most.items()}
