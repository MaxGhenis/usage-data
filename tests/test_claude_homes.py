"""The folders in which extract.py looks for Claude Code's session files."""

from pathlib import Path

import pytest

import extract


@pytest.fixture
def homes(tmp_path, monkeypatch):
    """Makes files below a home folder that extract.py looks in. Returns their paths."""
    monkeypatch.setattr(extract, "CODEX_ROOTS", [])
    monkeypatch.setattr(extract, "CLAUDE_ROOT", tmp_path / ".claude/projects")
    monkeypatch.setattr(extract, "LOGINS", tmp_path / "logins")
    monkeypatch.setattr(extract, "COWORK", tmp_path / "cowork")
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
                 "cowork/user/org/local_1/.claude/projects/b/3.jsonl",
                 "cowork/user/org/local_1/.claude/projects/b/3/subagents/agent-4.jsonl",
                 "cowork/user/org/agent/local_5/.claude/projects/c/5.jsonl")
    homes("logins/one/history.jsonl",
          "cowork/user/org/local_1/audit.jsonl",
          "cowork/user/org/local_1/.claude/other/6.jsonl",
          "cowork/user/org/local_1/outputs/projects/data.jsonl",
          "cowork/user/org/local_1/outputs/demo/.claude/projects/p/sample.jsonl")
    assert sorted(extract.session_files()["claude"]) == sorted(ours)
    assert [extract._claude_origin(path, {}) for path in ours] == ["human", "automated", "human", "automated", "human"]


def test_without_other_homes_only_the_main_one_is_listed(homes):
    assert extract.session_files()["claude"] == []
    ours = homes(".claude/projects/a/1.jsonl")
    assert extract.session_files()["claude"] == ours


def test_a_login_is_automated_only_where_logpile_knows_neither_the_session_nor_its_parent():
    session = str(extract.LOGINS / "one/projects/a/2.jsonl")
    subagent = str(extract.LOGINS / "one/projects/a/2/subagents/agent-3.jsonl")
    for known, expected in (({}, ("automated", "automated")), ({"2": "human"}, ("human", "human")),
                            ({"agent-3": "human"}, ("automated", "human"))):
        assert (extract._claude_origin(session, known), extract._claude_origin(subagent, known)) == expected


def test_a_link_opens_no_session_file(homes, tmp_path):
    """access.py answers for a path. Through a link, a file that it closed would have a second one."""
    ours = homes(".claude/projects/a/1.jsonl", "cowork/user/org/local_1/.claude/projects/b/3.jsonl")
    homes("logins/real/history.jsonl", "cowork/user/org/local_1/audit.jsonl", "elsewhere/projects/a/4.jsonl")
    main = tmp_path / ".claude"
    (tmp_path / "logins/real/projects").symlink_to(main / "projects")
    (tmp_path / "logins/linked").symlink_to(main)
    (tmp_path / "cowork/user/linked").symlink_to(tmp_path / "cowork/user/org")
    (tmp_path / "cowork/user/org/local_2").symlink_to(tmp_path / "elsewhere")
    Path(ours[1]).with_name("audit.jsonl").symlink_to(tmp_path / "cowork/user/org/local_1/audit.jsonl")
    Path(ours[0]).with_name("copy.jsonl").symlink_to(ours[0])
    assert sorted(extract.session_files()["claude"]) == sorted(ours)


def test_a_home_that_cannot_be_read_stops_nothing(homes, tmp_path):
    ours = homes("logins/two/projects/a/2.jsonl", "cowork/user/org/local_2/.claude/projects/b/3.jsonl")
    homes("logins/one/projects/a/1.jsonl", "cowork/user/org/local_1/.claude/projects/b/4.jsonl", "cowork/other/org/x")
    shut = [tmp_path / name for name in ("logins/one", "cowork/user/org/local_1", "cowork/other")]
    for folder in shut:
        folder.chmod(0)
    try:
        assert sorted(extract.session_files()["claude"]) == sorted(ours)
    finally:
        for folder in shut:
            folder.chmod(0o700)
