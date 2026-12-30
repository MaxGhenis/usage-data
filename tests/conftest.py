"""Made-up session files are all open, unless a test says otherwise."""

import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import access
import antigravity
import extract


@pytest.fixture(autouse=True)
def rules(tmp_path_factory, monkeypatch):
    """The rules file in force: write_text() on it to change the rules."""
    path = tmp_path_factory.mktemp("rules") / "local_rules.py"
    # A checkout may already carry the public history of the publishing machine.
    monkeypatch.setattr("extract.CODEX_HISTORY", path.with_name("codex_history.json"))
    path.write_text("def closed(paths):\n    return set()\n")
    monkeypatch.setattr(access, "RULES", path)
    return path


@pytest.fixture(autouse=True)
def no_index(tmp_path_factory, monkeypatch):
    """The real codex_index.json isn't part of a made-up day."""
    monkeypatch.setattr(extract, "CODEX_INDEX", tmp_path_factory.mktemp("index") / "codex_index.json")


@pytest.fixture(autouse=True)
def no_antigravity(monkeypatch):
    """Nor are this machine's Antigravity conversations."""
    monkeypatch.setattr(antigravity, "ROOTS", {})


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    """read_logpile() still tries three times, but doesn't wait six seconds for a ledger that a test doesn't have."""
    monkeypatch.setattr(extract, "time", SimpleNamespace(**{**vars(time), "sleep": lambda seconds: None}))
