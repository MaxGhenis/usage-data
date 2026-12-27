"""Made-up session files are all open, unless a test says otherwise."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import access
import extract


@pytest.fixture(autouse=True)
def cache(tmp_path_factory, monkeypatch):
    """No test reads or writes the scan cache beside the code."""
    monkeypatch.setattr(extract, "CACHE_DB", tmp_path_factory.mktemp("cache") / "scan-cache.sqlite")


@pytest.fixture(autouse=True)
def rules(tmp_path_factory, monkeypatch):
    """The rules file in force: write_text() on it to change the rules."""
    path = tmp_path_factory.mktemp("rules") / "local_rules.py"
    path.write_text("def closed(paths):\n    return set()\n")
    monkeypatch.setattr(access, "RULES", path)
    return path
