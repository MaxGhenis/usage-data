"""Files that no script may open: never opened, reported, earlier results kept."""

import builtins
import json
import os
from pathlib import Path

import pytest

import access
import build_usage
import extract
from codex_sessions import Codex

CLOSE = "def closed(paths):\n    return {p for p in paths if '/closed' in p}\n"


@pytest.fixture
def home(tmp_path, monkeypatch):
    """An open and a closed session of each client, below a made-up home."""
    codex = Codex("copying")
    for name in ("open", "closed"):
        codex.thread(name).turn(2).home = f"{name}/sessions"
    codex.write(tmp_path)
    projects = tmp_path / ".claude/projects"
    for name in ("open", "closed"):
        (projects / name).mkdir(parents=True)
        (projects / name / "session.jsonl").write_text("".join(json.dumps(line) + "\n" for line in (
            {"type": "user", "userType": "external", "timestamp": "2026-10-01T10:00:00Z",
             "message": {"role": "user", "content": "hello"}},
            {"type": "assistant", "timestamp": "2026-10-01T10:00:01Z", "requestId": name,
             "message": {"id": name, "model": "claude-opus-5-5",
                         "usage": {"input_tokens": 100, "output_tokens": 10}}})))
    monkeypatch.setattr(extract, "CODEX_ROOTS", [tmp_path / "open/sessions", tmp_path / "closed/sessions"])
    monkeypatch.setattr(extract, "CLAUDE_ROOT", projects)
    monkeypatch.setattr(extract, "CACHE_DB", tmp_path / "scan-cache.sqlite")
    monkeypatch.setattr(extract, "LOGPILE_DB", tmp_path / "none.db")
    monkeypatch.setattr(extract, "SEED_PATH", tmp_path / "none.json")
    monkeypatch.setattr(extract, "ProcessPoolExecutor", _InProcess)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    return tmp_path


@pytest.fixture
def opened(home, monkeypatch):
    """Every session file opened from here on."""
    seen, real = [], builtins.open

    def spy(file, *args, **kwargs):
        if str(file).endswith(".jsonl"):
            seen.append(os.path.relpath(file, home))
        return real(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", spy)
    return seen


def tokens(daily):
    return {client: sum(sum(vector) for day in daily.values() for origin in day.values()
                        for vector in origin[client].values()) for client in ("codex", "claude")}


def touch(home):
    """Every session file changes, so that the next scan has to read it again."""
    for path in home.rglob("*.jsonl"):
        stat = path.stat()
        os.utime(path, (stat.st_atime, stat.st_mtime + 60))


def test_closed_files_are_never_opened_and_are_reported(home, opened, rules):
    everything = tokens(extract.extract_daily(workers=1))
    assert any("closed" in path for path in opened)
    extract.CACHE_DB.unlink()
    opened.clear()
    rules.write_text(CLOSE)

    daily = extract.extract_daily(workers=1)
    build_usage.parse_real_user_prompts()

    assert opened and not [path for path in opened if "closed" in path]
    assert [daily.accounting[client]["closedFiles"] for client in ("codex", "claude")] == [1, 1]
    out = build_usage.build(daily, {}, {}, {})
    assert out["accounting"]["codex"]["closedFiles"] == out["accounting"]["claude"]["closedFiles"] == 1
    assert "closed/" not in json.dumps(out)

    # The totals are those of a machine that never had the closed files.
    for path in home.rglob("*.jsonl"):
        if "/closed" in str(path):
            path.unlink()
    extract.CACHE_DB.unlink()
    without = tokens(extract.extract_daily(workers=1))
    assert tokens(daily) == without
    assert all(0 < without[client] < everything[client] for client in everything)


def test_an_earlier_result_stays_when_a_file_is_closed_later(home, opened, rules):
    before = tokens(extract.extract_daily(workers=1))
    touch(home)
    opened.clear()
    rules.write_text(CLOSE)
    for _ in range(2):
        daily = extract.extract_daily(workers=1)
        assert tokens(daily) == before
        assert daily.accounting["codex"]["closedFiles"] == 1
    assert opened and not [path for path in opened if "closed" in path]


def test_prompts_leave_closed_files_out(home, rules):
    assert build_usage.parse_real_user_prompts()["2026-10-01"]["claude"] == 2
    rules.write_text(CLOSE)
    assert build_usage.parse_real_user_prompts()["2026-10-01"]["claude"] == 1


@pytest.mark.parametrize("text", [
    None,                                                 # no rules file
    "def closed(paths):\n    raise RuntimeError\n",
    "def closed(paths):\n    return None\n",
    "def closed(paths):\n    return {'/somewhere/else'}\n",
    "",
])
def test_any_doubt_about_the_rules_opens_nothing(home, opened, rules, text):
    rules.unlink() if text is None else rules.write_text(text)
    for run in (extract.extract_daily, build_usage.parse_real_user_prompts):
        with pytest.raises(Exception):
            run()
    assert not opened


def test_openable_keeps_the_order(rules):
    rules.write_text(CLOSE)
    assert access.openable([Path("/b"), "/closed", "/a"]) == ["/b", "/a"]


class _InProcess:
    """Stands in for the process pool, whose workers the spy can't see."""

    def __init__(self, max_workers):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        pass

    def map(self, function, items, chunksize):
        return map(function, items)
