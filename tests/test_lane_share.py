"""The lane report: right on made-up homes, and without side effects."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import build_usage
import extract
import lane_share
from codex_sessions import Codex, vector


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A home with one session of its own, one only in a lane, and one in both."""
    codex = Codex("copying")
    plain, lane, moved = (codex.thread(name).turn(2) for name in ("plain", "lane", "moved"))
    child = plain.fork("child").turn()  # made in a lane from a session outside it
    twin = moved.copy()
    for thread, folder in ((plain, ".codex/sessions"), (moved, ".codex/archived_sessions"),
                           (lane, ".subfleet/lanes/codex-5/sessions"),
                           (child, ".subfleet/lanes/codex-5/.codex/sessions"),
                           (twin, ".subfleet/lanes/codex-6/sessions")):
        thread.home = folder
    codex.write(tmp_path)
    lanes = tmp_path / ".subfleet/lanes"
    monkeypatch.setattr(extract, "LANES", lanes)
    monkeypatch.setattr(extract, "CODEX_ROOTS", [
        tmp_path / ".codex/sessions", tmp_path / ".codex/archived_sessions",
        *extract._lane_session_roots(lanes)])
    monkeypatch.setattr(extract, "CACHE_DB", tmp_path / "scan-cache.sqlite")
    return {"plain": plain, "moved": moved, "lane": lane, "child": child}


def usage(*threads):
    vectors = [vector([request]) for thread in threads for request in thread.requests.values()]
    return [sum(map(sum, vectors)), pytest.approx(sum(
        extract.cost_usd("gpt-5.6-sol", v, "2026-10-01") for v in vectors))]


def test_share_is_what_only_the_lane_folders_hold(home):
    everything, elsewhere = usage(*home.values()), usage(home["plain"], home["moved"])
    assert lane_share.lane_share(lane_share.scan(workers=1)) == [
        ("2026-10", everything, elsewhere), ("total", everything, elsewhere)]


def test_report_changes_nothing(home, tmp_path, monkeypatch, capsys):
    con = extract._cache_conn()
    extract._scan_with_cache(con, "codex", [], extract.scan_codex_file, workers=1, may_open=set())
    con.close()
    monkeypatch.setattr(build_usage, "main", lambda: pytest.fail("built usage.json"))
    monkeypatch.setattr("socket.socket", lambda *a, **k: pytest.fail("used the network"))
    monkeypatch.setattr(extract, "ProcessPoolExecutor", _InProcess)
    before = {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}
    lane_share.main()
    assert {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()} == before
    total = capsys.readouterr().out.splitlines()[-1].replace(",", "").split()
    all_tokens, elsewhere = usage(*home.values())[0], usage(home["plain"], home["moved"])[0]
    assert total[:4] == ["total", str(all_tokens), str(elsewhere), str(all_tokens - elsewhere)]


class _InProcess:
    """Stands in for the process pool, whose workers would need sockets of their own."""

    def __init__(self, max_workers):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        pass

    def map(self, function, items, chunksize):
        return map(function, items)
