"""Generated Codex files, their archived copies and the cache."""

import json
import os
import shutil
import subprocess
import warnings
from pathlib import Path

import pytest

import build_usage
import extract
from test_codex_inheritance import MODEL, context, metadata, scan, token, total_daily


@pytest.fixture(autouse=True)
def forget_decoder():
    extract._zstd_binary.cache_clear()
    yield
    extract._zstd_binary.cache_clear()


def prompt(ts="2026-07-02T01:01:02Z"):
    return {"type": "event_msg", "timestamp": ts, "payload": {"type": "user_message"}}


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


def test_archived_non_records_do_not_hide_prompts_or_usage(tmp_path):
    path = tmp_path / "one.jsonl"
    usage = [100, 40, 20]
    scan(path, [metadata("one"), context(), prompt(), ["user_message", "token_count"],
                {"type": "event_msg", "payload": ["user_message"]}, None,
                token(usage, usage), prompt()])
    compressed = str(archive(path))
    path.unlink()
    counts = build_usage._count_prompts(([], [], [compressed]), {compressed})
    assert counts["2026-07-02"]["codex"] == 2
    daily = extract.DailyUsage()
    extract.aggregate_codex({compressed: extract.scan_codex_file(compressed)}, daily, {})
    assert total_daily(daily) == [60, 0, 0, 40, 20]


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
    extract._zstd_binary.cache_clear()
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


@pytest.mark.parametrize("script", ["exit 1", "kill -ABRT $$", "exit 0"])
def test_broken_decoder_stops_usage_and_prompts(tmp_path, monkeypatch, script):
    path = tmp_path / "one.jsonl"
    scan(path, [metadata("one"), context(), token([100, 40, 20], [100, 40, 20]), prompt()])
    compressed = str(archive(path))
    broken = tmp_path / "zstd"
    broken.write_text(f"#!/bin/sh\n{script}\n")
    broken.chmod(0o755)
    monkeypatch.setattr(shutil, "which", lambda *a, **kw: str(broken))
    with pytest.raises(RuntimeError, match="zstd"):
        extract.scan_codex_file(compressed)
    with pytest.raises(RuntimeError, match="zstd"):
        build_usage._count_prompts(([], [], [compressed]), {compressed})


def test_leaving_a_sound_archive_early_is_no_damage(tmp_path):
    # An automated session is left after its first line, whatever follows. This one is far longer
    # than a pipe holds, so the decoder is still writing at that moment.
    path = tmp_path / "one.jsonl"
    header = {"type": "session_meta", "timestamp": "2026-07-02T01:00:00Z",
              "payload": {"id": "one", "source": "exec"}}
    scan(path, [header, *({**prompt(), "filler": os.urandom(400).hex()} for _ in range(1000))])
    compressed = str(archive(path))
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        for _ in range(10):
            assert not build_usage._count_prompts(([], [], [compressed]), {compressed})


@pytest.mark.parametrize("kept", [0, 20, None])
def test_a_cut_off_plain_copy_does_not_hide_the_archives_prompts(tmp_path, kept):
    path = tmp_path / "one.jsonl"
    scan(path, [metadata("one"), context(), prompt(), prompt(), prompt()])
    compressed = archive(path)
    path.write_bytes(path.read_bytes()[:kept])
    files = [str(path), str(compressed)]
    for order in (files, files[::-1]):
        assert build_usage._count_prompts(([], [], order), set(files))["2026-07-02"]["codex"] == 3


def test_a_file_that_goes_during_a_scan_keeps_its_last_result(tmp_path, monkeypatch):
    monkeypatch.setattr(extract, "CACHE_DB", tmp_path / "cache.sqlite")
    monkeypatch.setattr(extract, "_scan_files", _in_process)
    path = tmp_path / "one.jsonl"
    lines = [metadata("one"), context(), token([100, 40, 20], [100, 40, 20])]
    scan(path, lines)
    con = extract._cache_conn()
    cached(con, [str(path)])
    path.unlink()  # Codex compressed it after the listing
    seen = [cached(con, [str(path)])]
    scan(path, [*lines, context()])

    def goes_now(name):
        os.unlink(name)
        return extract.scan_codex_file(name)
    seen.append(extract._scan_with_cache(con, "codex", [str(path)], goes_now, workers=1,
                                         algo=extract.CODEX_SCAN_ALGO, may_open={str(path)}))
    for results in seen:
        daily = extract.DailyUsage()
        extract.aggregate_codex(results, daily, {})
        assert total_daily(daily) == [60, 0, 0, 40, 20]
    con.close()


def test_an_archive_without_a_session_is_read_once(tmp_path, monkeypatch):
    monkeypatch.setattr(extract, "CACHE_DB", tmp_path / "cache.sqlite")
    monkeypatch.setattr(extract, "_scan_files", _in_process)
    path, reads = tmp_path / "one.jsonl", []
    path.write_text("")
    compressed = str(archive(path))
    con = extract._cache_conn()
    for _ in range(3):
        extract._scan_with_cache(
            con, "codex", [compressed], lambda p: reads.append(p) or extract.scan_codex_file(p),
            workers=1, algo=extract.CODEX_SCAN_ALGO, may_open={compressed})
    assert len(reads) == 1
    con.close()


def test_a_scan_that_is_cut_off_keeps_what_it_has_read(tmp_path, monkeypatch):
    monkeypatch.setattr(extract, "CACHE_DB", tmp_path / "cache.sqlite")
    monkeypatch.setattr(extract, "_scan_files", _in_process)
    files = [tmp_path / f"{i:03d}.jsonl" for i in range(250)]
    for path in files:
        path.touch()

    def stops_at_the_end(name):
        if name == str(files[-1]):
            raise RuntimeError("cut off")
        return {}
    con = extract._cache_conn()
    with pytest.raises(RuntimeError, match="cut off"):
        extract._scan_with_cache(con, "codex", [str(p) for p in files], stops_at_the_end,
                                 workers=1, algo=1, may_open={str(p) for p in files})
    con.close()
    con = extract._cache_conn()
    assert con.execute("SELECT count(*) FROM files").fetchone() == (200,)
    con.close()


def _in_process(scan_fn, paths, workers):
    """Stands in for the scan processes, which don't know this test's changes."""
    for path in paths:
        yield path, scan_fn(path)


@pytest.mark.parametrize("reader", ["usage", "prompts"])
def test_damaged_archives_without_prior_results_stop_refresh(tmp_path, monkeypatch, reader):
    monkeypatch.setattr(extract, "_scan_files", _in_process)
    path = tmp_path / "one.jsonl"
    scan(path, [metadata("one"), context(), prompt(), token([100, 40, 20], [100, 40, 20])])
    warm = archive(path)
    con = extract._cache_conn()

    def read(paths):
        files = list(map(str, paths))
        if reader == "usage":
            daily = extract.DailyUsage()
            extract.aggregate_codex(cached(con, files), daily, {})
            return sum(total_daily(daily))
        return build_usage._count_prompts(([], [], files), set(files))["2026-07-02"]["codex"]

    try:
        before = read([warm])
        cold = [tmp_path / f"other{i}.jsonl.zst" for i in range(2)]
        frame = warm.read_bytes()
        for item in [warm, *cold]:
            item.write_bytes(frame + frame[:-2])
        assert read([warm]) == before > 0
        with pytest.raises(RuntimeError, match=r"^2 .*archive") as raised:
            read([warm, *cold])
        assert "other" not in str(raised.value) and str(tmp_path) not in str(raised.value)
    finally:
        con.close()


@pytest.mark.parametrize("output", ["printf '{'", "exec >&-"])
def test_stalled_decoder_is_damage_and_is_reaped(tmp_path, monkeypatch, output):
    # A partial line can block a readline. Closing stdout can block the final wait.
    path = tmp_path / "one.jsonl.zst"
    path.touch()
    decoder = tmp_path / "zstd"
    decoder.write_text(f"#!/bin/sh\n{output}\nexec sleep 2\n")
    decoder.chmod(0o755)
    monkeypatch.setattr(shutil, "which", lambda *a, **kw: str(decoder))
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess([], 0, b"ok\n"))
    monkeypatch.setattr(extract, "_ZSTD_IDLE_SECONDS", 0.1, raising=False)
    started = []
    popen = subprocess.Popen

    def start(*args, **kwargs):
        started.append(popen(*args, **kwargs))
        return started[-1]

    monkeypatch.setattr(subprocess, "Popen", start)
    assert extract.scan_codex_file(str(path)) is None
    assert started[0].returncode < 0
    with pytest.raises(ChildProcessError):
        os.waitpid(started[0].pid, os.WNOHANG)


def test_input_progress_restarts_ten_minutes_of_short_waits(tmp_path):
    # Exercise the real budget without sleeping or comparing wall clocks.
    path = tmp_path / "compressed"
    path.write_bytes(b"x")
    with path.open("rb") as source:
        waits = extract._decoder_waits(source)
        assert [next(waits) for _ in range(599)] == [1] * 599
        source.read(1)
        assert [next(waits) for _ in range(600)] == [1] * 600
        with pytest.warns(UserWarning, match="progress"), pytest.raises(OSError):
            next(waits)


@pytest.mark.parametrize("reader", ["usage", "prompts"])
@pytest.mark.parametrize("change, stops", [
    ("vanish before it is read", False), ("vanish while it is read", False),
    ("damage after the plain file was counted", False), ("damage", True)])
def test_only_a_damaged_archive_that_was_never_counted_stops_the_refresh(
        tmp_path, monkeypatch, reader, change, stops):
    monkeypatch.setattr(extract, "_scan_files", _in_process)
    plain = tmp_path / "one.jsonl"
    scan(plain, [metadata("one"), context(), prompt(), token([100, 40, 20], [100, 40, 20])])
    other = tmp_path / "other.jsonl"
    scan(other, [metadata("other"), context(), prompt(), token([10, 0, 1], [10, 0, 1])])
    con = extract._cache_conn()

    def read(*paths):
        files = list(map(str, paths))
        if reader == "usage":
            daily = extract.DailyUsage()
            extract.aggregate_codex(cached(con, files), daily, {})
            return sum(total_daily(daily))
        return build_usage._count_prompts(([], [], files), set(files))["2026-07-02"]["codex"]

    try:
        both = read(plain, other) if "after" in change else None
        alone = None if both else read(other)
        packed = archive(plain)
        plain.unlink()
        if change == "vanish before it is read":
            packed.unlink()
        elif change == "vanish while it is read":
            real = extract._session_text

            def vanishing(path):
                if str(path) == str(packed) and packed.exists():
                    packed.unlink()
                return real(path)
            monkeypatch.setattr(extract, "_session_text", vanishing)
            monkeypatch.setattr(build_usage, "_session_text", vanishing)
        else:
            packed.write_bytes(packed.read_bytes()[:-2])
        if stops:
            with pytest.raises(RuntimeError, match=r"^1 .*archive"):
                read(packed, other)
        else:
            assert read(packed, other) == (both or alone)
    finally:
        con.close()
