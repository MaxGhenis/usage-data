"""Generated Codex files, their archived copies and the cache."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

import build_usage
import extract
from test_codex_inheritance import MODEL, context, metadata, scan, token, total_daily


def archive(path):
    binary = shutil.which("zstd") or shutil.which("zstd", path="/opt/homebrew/bin:/usr/local/bin")
    if not binary:
        pytest.skip("needs zstd to create a test archive")
    compressed = path.with_suffix(".jsonl.zst")
    compressed.write_bytes(subprocess.check_output([binary, "-qc", str(path)]))
    return compressed


def cached(con, files):
    return extract._scan_with_cache(
        con, "codex", files, extract.scan_codex_file, workers=1,
        algo=extract.CODEX_SCAN_ALGO, may_open=set(files))


def test_archive_replaces_old_scan_and_keeps_origin_and_prompts(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(extract, "CACHE_DB", tmp_path / "cache.sqlite")
    path = tmp_path / ".codex" / "sessions" / "one.jsonl"
    v = [310_000, 20_000, 40]
    result = scan(path, [metadata("one"), context(), token(v, v),
                         {"type": "event_msg", "timestamp": "2026-07-02T01:01:02Z",
                          "payload": {"type": "user_message"}}])
    compressed = archive(path)
    assert set(extract._list_files([path.parent])) == {str(path), str(compressed)}
    assert build_usage.parse_real_user_prompts()["2026-07-02"]["codex"] == 1
    path.unlink()
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    assert extract.scan_codex_file(str(compressed)) == result
    assert build_usage.parse_real_user_prompts()["2026-07-02"]["codex"] == 1
    con = extract._cache_conn()
    old = {"daily": {"2026-07-02": {MODEL: [999999, 0, 0, 0, 1]}}}
    con.execute("INSERT INTO files VALUES (?, 'one', 'codex', 0, 0, 0, ?, 2)",
                (str(path), json.dumps(old)))
    con.commit()
    for _ in range(2):
        daily = extract.DailyUsage()
        chosen = extract.aggregate_codex(cached(con, [str(compressed)]), daily, {"one": "human"})
        assert list(chosen) == ["one"]
        assert chosen["one"][0] == str(compressed)
        assert daily["2026-07-02"]["human"]["codex"][MODEL] == [290_000, 0, 0, 20_000, 40]
        assert daily.accounting["codex"]["legacyCacheOnlyTokens"] == 0
    assert con.execute("SELECT DISTINCT stem FROM files").fetchall() == [("one",)]
    con.close()


def test_decoder_failure_does_not_cache_partial_output(tmp_path, monkeypatch):
    monkeypatch.setattr(extract, "CACHE_DB", tmp_path / "cache.sqlite")
    path = tmp_path / "one.jsonl"
    scan(path, [metadata("one"), context(), token([100, 40, 20], [100, 40, 20])])
    compressed = archive(path)
    con = extract._cache_conn()
    cached(con, [str(compressed)])
    before = con.execute("SELECT size, mtime, result FROM files").fetchone()
    # A complete first frame followed by a truncated frame can produce valid JSON.
    frame = compressed.read_bytes()
    compressed.write_bytes(frame + frame[:-2])
    results = cached(con, [str(compressed)])
    assert con.execute("SELECT size, mtime, result FROM files").fetchone() == before
    daily = extract.DailyUsage()
    extract.aggregate_codex(results, daily, {})
    assert total_daily(daily) == [60, 0, 0, 40, 20]
    assert not results[str(compressed)]["_cache"]["present"]
    con.close()


def test_missing_decoder_fails_for_usage_and_prompts(tmp_path, monkeypatch):
    path = tmp_path / "one.jsonl.zst"
    path.touch()
    monkeypatch.setattr(shutil, "which", lambda *a, **kw: None)
    with pytest.raises(RuntimeError, match="zstd"):
        extract.scan_codex_file(str(path))
    files = ([], [], [str(path)])
    with pytest.raises(RuntimeError, match="zstd"):
        build_usage._count_prompts(files, {str(path)})
    assert not build_usage._count_prompts(files, set())
