"""Files that no script may open: never opened, reported, earlier results kept."""

import builtins
import inspect
import json
import os
import traceback
from pathlib import Path

import pytest

import access
import build_usage
import extract
import lane_share
from codex_sessions import Codex
from test_codex_archives import archive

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
    monkeypatch.setattr(extract, "_scan_files", _in_process)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    return tmp_path


@pytest.fixture
def opened(home, monkeypatch):
    """Every session file opened from here on."""
    seen, real = [], builtins.open

    def spy(file, *args, **kwargs):
        if str(file).endswith((".jsonl", ".jsonl.zst")):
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

    daily, _prompts = build_usage.read_sessions(workers=1)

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


def test_prompts_in_closed_files_count_only_if_they_were_counted_before(home, opened, rules):
    rules.write_text(CLOSE)
    assert build_usage.read_sessions(workers=1)[1]["2026-10-01"]["claude"] == 1
    assert not [path for path in opened if "closed" in path]
    rules.write_text("def closed(paths):\n    return set()\n")
    assert build_usage.read_sessions(workers=1)[1]["2026-10-01"]["claude"] == 2
    rules.write_text(CLOSE)
    opened.clear()
    daily, prompts = build_usage.read_sessions(workers=1)
    assert prompts["2026-10-01"]["claude"] == 2
    assert not [path for path in opened if "closed" in path]
    # Nothing on disk changed, and the count still shows what may be missing.
    assert [daily.accounting[client]["closedFiles"] for client in ("codex", "claude")] == [1, 1]


def test_a_closed_prompt_history_is_counted(home, opened, rules):
    (home / ".claude/history.jsonl").write_text("{}\n")
    rules.write_text("def closed(paths):\n    return {p for p in paths if p.endswith('history.jsonl')}\n")
    daily, _prompts = build_usage.read_sessions(workers=1)
    assert daily.accounting["claude"]["closedFiles"] == 1
    assert ".claude/history.jsonl" not in opened


BROKEN = {
    "missing": None,
    "empty": "",
    "not python": "def closed(paths:\n",
    "raises": "def closed(paths):\n    raise ValueError(paths)\n",
    "exits": "def closed(paths):\n    raise SystemExit(paths)\n",
    "raises on Claude's files only": "def closed(paths):\n    if any('.claude' in p for p in paths):\n"
                                     "        raise ValueError(paths)\n    return set()\n",
    "returns nothing": "def closed(paths):\n    return None\n",
    "returns a string": "def closed(paths):\n    return ''\n",
    "names another file": "def closed(paths):\n    return {'/somewhere/else'}\n",
}


@pytest.mark.parametrize("warm", [False, True])
@pytest.mark.parametrize("text", BROKEN.values(), ids=BROKEN)
def test_without_working_rules_nothing_opens_or_is_written(home, opened, rules, monkeypatch, text, warm):
    monkeypatch.setattr(build_usage, "__file__", str(home / "build_usage.py"))
    (home / "usage.json").write_text("the last good one")
    if warm:                                     # every result is cached, so no scan is needed
        extract.extract_daily(workers=1)
        opened.clear()
    rules.unlink() if text is None else rules.write_text(text)
    runs = [build_usage.main, extract.extract_daily, build_usage.parse_real_user_prompts]
    if text != BROKEN["raises on Claude's files only"]:
        runs.append(lane_share.scan)             # it reads Codex files only
    for run in runs:
        with pytest.raises(RuntimeError) as caught:
            run()
        shown = "".join(traceback.format_exception(caught.type, caught.value, caught.tb))
        assert str(home) not in shown.replace(str(home / "build_usage.py"), "") and ".jsonl" not in shown
    assert not opened
    assert (home / "usage.json").read_text() == "the last good one"


def write_codex_prompts(home):
    folder = home / ".codex/sessions"
    folder.mkdir(parents=True)
    (folder / "rollout.jsonl").write_text("".join(json.dumps(line) + "\n" for line in (
        {"type": "session_meta", "payload": {"source": "cli"}},
        {"type": "event_msg", "timestamp": "2026-10-01T10:00:00Z", "payload": {"type": "user_message"}})))


def test_one_access_decision_covers_archives_for_usage_and_prompts(home, opened, rules, monkeypatch):
    write_codex_prompts(home)
    folder = home / ".codex/sessions"
    plain = folder / "rollout.jsonl"
    allowed = archive(plain)
    plain.unlink()
    refused = folder / "closed.jsonl.zst"
    refused.write_bytes(allowed.read_bytes())
    monkeypatch.setattr(extract, "CODEX_ROOTS", [folder])
    monkeypatch.setattr(extract, "load_origin_map", lambda con: {})
    rules.write_text(CLOSE)
    asked = []

    def check(paths):
        asked.append(list(paths))
        return access.openable(asked[-1])

    monkeypatch.setattr(build_usage, "openable", check)
    monkeypatch.setattr(extract, "openable", check)
    daily, prompts = build_usage.read_sessions()
    expected = [allowed, refused, *home.glob(".claude/projects/*/*.jsonl")]
    assert len(asked) == 1 and sorted(asked[0]) == sorted(map(str, expected))
    assert opened.count(str(allowed.relative_to(home))) == 2
    assert not any("closed" in name for name in opened)
    assert daily.accounting["codex"]["closedFiles"] == 1
    assert prompts["2026-10-01"]["codex"] == 1


@pytest.mark.parametrize("closed", ["", ".claude/", ".codex/"])
def test_nothing_is_published_when_all_of_a_clients_prompts_are_closed(home, opened, rules, closed):
    write_codex_prompts(home)
    (home / ".claude/history.jsonl").write_text("{}\n")
    assert build_usage.read_sessions(workers=1)[1]["2026-10-01"] == {"claude": 2, "codex": 1}
    opened.clear()
    # Files that hold only usage stay open in the last two cases.
    rules.write_text(f"def closed(paths):\n    return {{p for p in paths if '/{closed}' in p}}\n")
    with pytest.raises(RuntimeError, match="nothing is published"):
        build_usage.read_sessions(workers=1)
    assert not opened


def test_nothing_is_published_without_a_prompt_source(home, opened):
    extract.extract_daily(workers=1)
    for path in (home / ".claude").rglob("*.jsonl"):
        path.unlink()
    opened.clear()
    with pytest.raises(RuntimeError, match="nothing is published"):
        build_usage.read_sessions(workers=1)
    assert not opened


def test_an_open_history_keeps_a_closed_sessions_prompts(home, rules):
    (home / ".claude/history.jsonl").write_text(
        json.dumps({"display": "hello", "timestamp": 1790848800000}) + "\n")
    rules.write_text("def closed(paths):\n    return {p for p in paths if '/projects/' in p}\n")
    _daily, prompts = build_usage.read_sessions(workers=1)
    assert sum(day["claude"] for day in prompts.values()) == 1


def test_a_closed_file_made_between_the_listings_is_counted(home, opened, rules, monkeypatch):
    rules.write_text(CLOSE)
    listing = extract.session_files

    def then_a_new_session():
        files = listing()
        (home / ".claude/projects/closed/new.jsonl").write_text("{}\n")
        return files

    monkeypatch.setattr(build_usage, "session_files", then_a_new_session)
    daily, _prompts = build_usage.read_sessions(workers=1)
    assert daily.accounting["claude"]["closedFiles"] == 2
    assert not [path for path in opened if "closed" in path]


@pytest.mark.parametrize("run", [extract.extract_daily, build_usage.parse_real_user_prompts, lane_share.scan])
def test_no_caller_can_bring_its_own_answer(run):
    assert not {"files", "may_open"} & set(inspect.signature(run).parameters)


def test_openable_keeps_the_order(rules):
    rules.write_text(CLOSE)
    assert access.openable([Path("/b"), "/closed", "/a"]) == ["/b", "/a"]


def test_changed_rules_apply_at_once(rules):
    for name, left in (("a", ["/b"]), ("b", ["/a"]), ("a", ["/b"])):
        rules.write_text(f"def closed(paths):\n    return {{'/{name}'}}\n")
        os.utime(rules, (1, 1))                  # same size, same time
        assert access.openable(["/a", "/b"]) == left


def test_rules_cannot_add_a_file(rules):
    rules.write_text("def closed(paths):\n    paths.append('/extra')\n    return set()\n")
    assert access.openable(["/first"]) == ["/first"]


def _in_process(scan_fn, paths, workers):
    """Stands in for the scan processes, whose files the spy can't see."""
    for path in paths:
        yield path, scan_fn(path)
