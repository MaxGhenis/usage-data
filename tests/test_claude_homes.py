"""The folders in which extract.py looks for Claude Code's session files."""

import json
import sqlite3
from contextlib import closing, suppress
from pathlib import Path

import pytest

import extract


@pytest.fixture
def homes(tmp_path, monkeypatch):
    """Makes files below a home folder that extract.py looks in. Returns their paths."""
    monkeypatch.setattr(extract, "CODEX_ROOTS", [])
    monkeypatch.setattr(extract, "CLAUDE_ROOT", tmp_path / ".claude/projects")
    monkeypatch.setattr(extract, "HOME", tmp_path)
    monkeypatch.setattr(extract, "LOGINS", "logins")
    monkeypatch.setattr(extract, "COWORK", "app/cowork")
    monkeypatch.setattr(extract.antigravity, "files", lambda: [])

    def make(*names):
        for path in (tmp_path / name for name in names):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        return [str(tmp_path / name) for name in names]
    return make


def test_claude_code_has_other_homes(homes):
    """One for each Subfleet login and one for each Cowork session, where other .jsonl files, such as its audit log, aren't session files."""
    ours = homes(".claude/projects/a/1.jsonl",
                 "logins/one/projects/a/2.jsonl",
                 "app/cowork/user/org/local_1/.claude/projects/b/3.jsonl",
                 "app/cowork/user/org/local_1/.claude/projects/b/3/subagents/agent-4.jsonl",
                 "app/cowork/user/org/agent/local_5/.claude/projects/c/5.jsonl")
    homes("logins/one/history.jsonl",
          "app/cowork/user/org/local_1/audit.jsonl",
          "app/cowork/user/org/local_1/.claude/other/6.jsonl",
          "app/cowork/user/org/local_1/outputs/projects/data.jsonl",
          "app/cowork/user/org/local_1/outputs/demo/.claude/projects/p/sample.jsonl")
    assert sorted(extract.session_files()["claude"]) == sorted(ours)
    assert [extract._claude_origin(path, {}) for path in ours] == ["human", "automated", "human", "automated", "human"]


def test_without_other_homes_only_the_main_one_is_listed(homes):
    assert extract.session_files()["claude"] == []
    ours = homes(".claude/projects/a/1.jsonl")
    assert extract.session_files()["claude"] == ours


def test_a_login_is_automated_only_where_logpile_knows_neither_the_session_nor_its_parent():
    session = str(extract.HOME / extract.LOGINS / "one/projects/a/2.jsonl")
    subagent = str(extract.HOME / extract.LOGINS / "one/projects/a/2/subagents/agent-3.jsonl")
    for known, expected in (({}, ("automated", "automated")), ({"2": "human"}, ("human", "human")),
                            ({"agent-3": "human"}, ("automated", "human"))):
        assert (extract._claude_origin(session, known), extract._claude_origin(subagent, known)) == expected


def test_a_link_opens_no_session_file(homes, tmp_path):
    """access.py answers for a path. Through a link, a file that it closed would have a second one."""
    ours = homes(".claude/projects/a/1.jsonl", "app/cowork/user/org/local_1/.claude/projects/b/3.jsonl")
    homes("logins/real/history.jsonl", "app/cowork/user/org/local_1/audit.jsonl", "elsewhere/projects/a/4.jsonl")
    main = tmp_path / ".claude"
    (tmp_path / "logins/real/projects").symlink_to(main / "projects")
    (tmp_path / "logins/linked").symlink_to(main)
    (tmp_path / "app/cowork/user/linked").symlink_to(tmp_path / "app/cowork/user/org")
    (tmp_path / "app/cowork/user/org/local_2").symlink_to(tmp_path / "elsewhere")
    Path(ours[1]).with_name("audit.jsonl").symlink_to(tmp_path / "app/cowork/user/org/local_1/audit.jsonl")
    Path(ours[0]).with_name("copy.jsonl").symlink_to(ours[0])
    assert sorted(extract.session_files()["claude"]) == sorted(ours)


@pytest.mark.parametrize("linked", ["logins", "app/cowork", "app"])
def test_a_link_above_the_other_homes_opens_none_of_them(homes, tmp_path, linked):
    ours = homes(".claude/projects/a/1.jsonl", "logins/one/projects/a/2.jsonl",
                 "app/cowork/user/org/local_1/.claude/projects/b/3.jsonl")
    (tmp_path / linked).rename(tmp_path / "elsewhere")
    (tmp_path / linked).symlink_to(tmp_path / "elsewhere")
    assert sorted(extract.session_files()["claude"]) == [path for path in ours if not Path(path).is_relative_to(tmp_path / linked)]


def test_a_login_that_is_a_link_to_the_main_home_opens_none_of_its_files(homes, tmp_path):
    ours = homes(".claude/projects/a/1.jsonl")
    (tmp_path / "logins").symlink_to(tmp_path)      # logins/.claude/projects
    assert extract.session_files()["claude"] == ours


@pytest.mark.parametrize("shut", ["logins", "app/cowork", "app"])
def test_homes_that_cannot_be_looked_for_stop_nothing(homes, tmp_path, shut):
    ours = homes(".claude/projects/a/1.jsonl", "logins/one/projects/a/2.jsonl",
                 "app/cowork/user/org/local_1/.claude/projects/b/3.jsonl")
    (tmp_path / shut).chmod(0)
    try:
        assert sorted(extract.session_files()["claude"]) == [
            path for path in ours if not Path(path).is_relative_to(tmp_path / shut)]
    finally:
        (tmp_path / shut).chmod(0o700)


@pytest.mark.parametrize("gone", ["app", "app/cowork", "app/cowork/user", "app/cowork/user/org",
                                  "app/cowork/user/org/local_1", "app/cowork/user/org/local_1/.claude"])
def test_a_folder_that_goes_during_the_search_stops_nothing(homes, tmp_path, monkeypatch, gone):
    ours = homes("logins/one/projects/a/2.jsonl", "app/cowork/user/org/local_1/.claude/projects/b/3.jsonl")
    look = extract.os.scandir

    def scandir(folder="."):
        if str(folder) == str(tmp_path / gone) and Path(folder).exists():
            Path(folder).rename(tmp_path / "away")
        return look(folder)

    monkeypatch.setattr(extract.os, "scandir", scandir)
    assert extract.session_files()["claude"] == ours[:1]
    assert (tmp_path / "away").exists()


def test_a_home_that_cannot_be_read_stops_nothing(homes, tmp_path):
    ours = homes("logins/two/projects/a/2.jsonl", "app/cowork/user/org/local_2/.claude/projects/b/3.jsonl")
    homes("logins/one/projects/a/1.jsonl", "app/cowork/user/org/local_1/.claude/projects/b/4.jsonl", "app/cowork/other/org/x")
    shut = [tmp_path / name for name in ("logins/one", "app/cowork/user/org/local_1", "app/cowork/other")]
    for folder in shut:
        folder.chmod(0)
    try:
        assert sorted(extract.session_files()["claude"]) == sorted(ours)
    finally:
        for folder in shut:
            folder.chmod(0o700)


def lines(requests, day="2026-05-25"):
    """A session's lines: {message: output tokens, or those of the request and of each call inside it}. Each message has a model of its own."""
    return "".join(json.dumps({"type": "assistant", "timestamp": f"{day}T12:00:00Z", "requestId": "r", "message": {
        "id": message, "model": f"claude-{message}", "usage": {"output_tokens": output, "iterations": [
            {"type": "advisor_message", "model": f"claude-{message}-call{n}", "output_tokens": call}
            for n, call in enumerate(calls)]}}}) + "\n"
        for message, (output, *calls) in ((m, o if isinstance(o, tuple) else (o,)) for m, o in requests.items()))


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    """ledger(tokens) writes one that has May 25, 2026 only."""
    monkeypatch.setattr(extract, "SEED_PATH", tmp_path / "ledger.json")
    monkeypatch.setattr(extract, "CACHE_DB", tmp_path / "cache.sqlite")
    monkeypatch.setattr(extract, "read_logpile", lambda query: [])
    return lambda tokens: extract.SEED_PATH.write_text(json.dumps(
        {"daily": {"2026-05-25": {"claude-ledger": {"human": [0, 0, tokens, 0]}}}}))


@pytest.mark.parametrize("main, cowork, counted", [
    (dict(a=60), dict(b=50), dict(ledger=100, b=50)),       # 110 in the logs, but the ledger knows 40 of the main home that they lack
    (dict(a=130), dict(b=50), dict(a=130, b=50)),
    (dict(a=100), dict(b=1), dict(a=100, b=1)),
    (dict(), dict(b=130), dict(ledger=100, b=130)),
    (dict(a=60), dict(), dict(ledger=100)),
    (dict(a=60), dict(a=60, b=50), dict(ledger=100, b=50)),     # in both homes, so the ledger has it
    (dict(a=130), dict(a=130, b=50), dict(a=130, b=50)),
    (dict(a=1), dict(a=130), dict(a=130)),                      # the placeholder in one, the final record in the other
    (dict(a=(60, 5, 6)), dict(a=(60, 5, 6)), dict(ledger=100)),
    (dict(a=(60, 5)), dict(a=(60, 5, 6)), {"ledger": 100, "a-call1": 6}),
    (dict(a=60), dict(a=(60, 5, 6)), {"ledger": 100, "a-call0": 5, "a-call1": 6}),
    (dict(a=(95, 5, 6)), dict(b=(50, 7)), {"a": 95, "a-call0": 5, "a-call1": 6, "b": 50, "b-call0": 7}),
])
def test_the_ledger_is_compared_with_the_main_home_only(homes, ledger, main, cowork, counted):
    """The ledger read no other home, so what only they have comes on top of either source."""
    paths = homes(".claude/projects/a/1.jsonl", "logins/one/projects/a/2.jsonl",
                  "app/cowork/user/org/local_1/.claude/projects/b/3.jsonl")
    for path, requests in zip(paths, (main, {}, cowork)):
        Path(path).write_text(lines(requests))
    ledger(100)
    for _ in range(2):      # from the files, and then from the cache
        day = extract.extract_daily(1)["2026-05-25"]
        assert {model.removeprefix("claude-"): sum(v) for model, v in day["human"]["claude"].items()} == counted
        assert not day["automated"]["claude"]


def test_an_empty_result_in_the_cache_stops_no_refresh(homes, ledger):
    """On January 1, 2027 the cache had one, of a session file in the main home that was gone."""
    kept, = homes("app/cowork/user/org/local_1/.claude/projects/b/3.jsonl")
    Path(kept).write_text(lines(dict(b=50)))
    ledger(100)
    extract.extract_daily(1)
    gone = [extract.CLAUDE_ROOT / "a/gone.jsonl", extract.HOME / "logins/one/projects/a/gone.jsonl"]
    with closing(extract._cache_conn()) as cache, cache:
        cache.executemany("INSERT INTO files (path, stem, client, size, mtime, present, result, algo) VALUES (?, 'gone', 'claudecode', 1, 1, 0, '{}', 2)",
                          [(str(path),) for path in gone])
    day = extract.extract_daily(1)["2026-05-25"]["human"]["claude"]
    assert {model: sum(v) for model, v in day.items()} == {"claude-ledger": 100, "claude-b": 50}


@pytest.mark.parametrize("journal", ["DELETE", "WAL"])
def test_another_refresh_in_between_changes_nothing(homes, ledger, monkeypatch, journal):
    """It finds the request in both homes, after this one has read the main home's file without it."""
    paths = homes(".claude/projects/a/1.jsonl", "app/cowork/user/org/local_1/.claude/projects/b/2.jsonl")
    ledger(100)
    with closing(extract._cache_conn()) as cache:
        cache.execute(f"PRAGMA journal_mode = {journal}")
    origin, tried = extract._claude_origin, []

    def meanwhile(path, known):
        if not tried:
            tried.append(path)
            row = json.dumps({"rows": [["a:r", "2026-05-25", "claude-a", [0, 0, 0, 0, 100]]]})
            with closing(sqlite3.connect(extract.CACHE_DB, timeout=0)) as other, suppress(sqlite3.OperationalError):    # locked
                other.executemany("UPDATE files SET result = ? WHERE path = ?", [(row, path) for path in paths])
                other.commit()
        return origin(path, known)

    monkeypatch.setattr(extract, "_claude_origin", meanwhile)
    day = extract.extract_daily(1)["2026-05-25"]["human"]["claude"]
    assert {model: sum(v) for model, v in day.items()} == {"claude-ledger": 100} and tried == paths[:1]


@pytest.mark.parametrize("day, first", [("2026-05-25", ["ledger"]), ("2026-07-13", list("sra"))])
def test_models_come_in_the_order_of_the_files(homes, ledger, day, first):
    """Their costs are added up in this order, and another one can change the last digit."""
    main, cowork = homes(".claude/projects/a/1.jsonl", "app/cowork/user/org/local_1/.claude/projects/b/2.jsonl")
    Path(main).write_text(lines(dict(s=1, r=1, a=1), day))
    Path(cowork).write_text(lines({name: 1 for name in "qponmlkjihgfedcb"}, day))
    ledger(100)
    assert [model.removeprefix("claude-") for model in extract.extract_daily(1)[day]["human"]["claude"]] == [*first, *"qponmlkjihgfedcb"]


def test_a_long_prompt_in_another_home_keeps_its_surcharge_on_a_day_of_the_ledger(homes, ledger):
    path, = homes("logins/one/projects/a/2.jsonl")
    Path(path).write_text(json.dumps({"type": "assistant", "timestamp": "2026-05-25T12:00:00Z", "requestId": "r", "message": {
        "id": "a", "model": "claude-haiku-5-5", "usage": {"input_tokens": 300_000}}}) + "\n")
    alone = extract.extract_daily(1).claude_surcharges["2026-05-25"]["automated"]["claude-haiku-5-5"]
    ledger(400_000)
    daily = extract.extract_daily(1)
    assert daily.claude_surcharges["2026-05-25"]["automated"]["claude-haiku-5-5"] == alone > 0
    assert [sum(v) for v in daily["2026-05-25"]["human"]["claude"].values()] == [400_000]
