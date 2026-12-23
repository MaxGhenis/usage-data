"""Forks, spawned children, resumes, counter resets and missing parent files.

Each session file must count the requests its own thread made and nothing
else. The files are made up in the formats Codex has used, so their true
usage is known; codex_sessions.py says how they are written.
"""

import sys
import tempfile
from pathlib import Path

import pytest
from hypothesis import given, settings, strategies as st

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import extract
from codex_sessions import VERSIONS, Codex, counted


@pytest.fixture(params=VERSIONS)
def codex(request):
    return Codex(request.param)


def reasons(result):
    return result["accounting"]["unresolvedReasons"]


# ── A fork ────────────────────────────────────────────────


def test_forks_count_only_their_own_requests(codex, tmp_path):
    root = codex.thread().turn(2)
    child = root.fork("child").turn()
    root.turn()  # the parent goes on after the fork
    child.fork("grandchild").turn(2)
    root.fork("sibling").turn()
    root.fork("idle")  # never used
    codex.check(tmp_path)


def test_fork_from_an_earlier_turn(codex, tmp_path):
    root = codex.thread().turn(2).turn().turn()
    root.fork("child", before=1).turn(2)
    root.fork("blank", before=0).turn(2)
    codex.check(tmp_path)


def test_fork_of_a_thread_that_made_no_request(codex, tmp_path):
    idle = codex.thread().start()
    idle.fork("child").turn(2)
    codex.check(tmp_path)


@pytest.mark.parametrize("version", ["copying", "paginated"])
def test_own_turn_is_found_when_its_line_is_written_late(version, tmp_path):
    # started_at is 1.5 s before the line's own timestamp.
    codex = Codex(version)
    root = codex.thread().turn()
    root.fork("child").turn(2, flushed_late=1.5)
    codex.check(tmp_path)


def test_copy_that_kept_its_line_timestamps_is_still_a_copy(tmp_path):
    codex = Codex("copying")
    root = codex.thread().turn(2)
    child = root.fork("child")
    child.lines[1:1 + len(root.lines)] = root.lines
    child.turn()
    codex.check(tmp_path)


def test_fork_from_before_turns_were_dated(tmp_path):
    # Nothing in the file says where the child's own turns begin.
    codex = Codex("undated")
    root = codex.thread().turn(2)
    child = root.fork("child").turn(2)
    codex.version = "copying"
    child.turn()  # resumed by a newer Codex, whose turns are dated
    codex.check(tmp_path)


def test_first_counter_can_move_further_than_its_last_request(codex, tmp_path):
    # An incomplete response adds to the total but not to last_token_usage.
    root = codex.thread().turn(2)
    child = root.fork("child").start().use(reported=False).turn()
    results = codex.check(tmp_path, flagged=[child])
    assert reasons(results["child"]) == ["delta_last_mismatch"]


@pytest.mark.parametrize("parent_requests", [1, 2])
@pytest.mark.parametrize("first", ["resend", "compact"])
def test_fork_that_repeats_the_inherited_counter_first(codex, tmp_path, parent_requests, first):
    root = codex.thread().turn(parent_requests)
    getattr(root.fork("child").start(), first)().turn(2)
    codex.check(tmp_path)


def test_fork_through_a_fork_that_made_no_request(codex, tmp_path):
    root = codex.thread().turn(2)
    root.fork("idle").start().fork("child").start().resend().turn()
    codex.check(tmp_path)


# ── A spawned child ───────────────────────────────────────


@pytest.mark.parametrize("copy", [None, "all", 1, 2])
def test_spawned_child_counts_only_its_own_requests(codex, tmp_path, copy):
    root = codex.thread().turn().turn(2).turn()
    root.spawn("child", copy).turn(2)
    root.turn()
    codex.check(tmp_path)


def test_child_of_a_fork_copies_counters_from_two_files(codex, tmp_path):
    root = codex.thread().turn(2)
    fork = root.fork("fork").turn()
    fork.spawn("child", "all").turn(2)
    codex.check(tmp_path)


def test_forked_review_names_no_source_for_its_counter(tmp_path):
    codex = Codex("paginated")
    reviewer = codex.thread("reviewer").turn(2)
    reviewer.review("parallel").turn(2)
    codex.check(tmp_path)
    codex.check(tmp_path, missing=[reviewer])


# ── A resume ──────────────────────────────────────────────


def test_resume_goes_on_in_the_same_file(codex, tmp_path):
    root = codex.thread().turn(2)
    child = root.fork("child").turn()
    codex.wait(86_400)
    root.resend().turn()
    child.resend().compact().turn(2)
    codex.check(tmp_path)


def test_reverted_thread_goes_on_in_a_new_file(tmp_path):
    # The thread id stays the same and no parent is named.
    codex = Codex("paginated")
    root = codex.thread().turn(2).turn().turn()
    second = root.revert(before=2).turn(2)
    third = second.revert(before=1).start().resend().turn()
    third.fork("child").turn()
    third.spawn("agent", "all").turn()
    codex.check(tmp_path)


def test_reverted_thread_without_its_original_file(tmp_path):
    codex = Codex("paginated")
    root = codex.thread().turn(2).turn()
    again = root.revert(before=1).turn(2)
    codex.check(tmp_path, missing=[root], flagged=[again])


# ── A counter reset ───────────────────────────────────────


def test_reset_before_and_after_a_fork(codex, tmp_path):
    root = codex.thread().turn(2).reset()
    root.fork("at reset").turn(2)
    root.turn()
    root.fork("after reset").turn().reset().turn(2)
    root.fork("resets first").start().reset().turn(2)
    root.spawn("agent", "all").turn().reset().turn()
    codex.check(tmp_path)


# ── A missing parent file ─────────────────────────────────


@pytest.mark.parametrize("version,make", [
    ("copying", lambda root: root.fork("child")),
    ("copying", lambda root: root.spawn("child", "all")),
    ("copying", lambda root: root.spawn("child", 2)),  # no forked_from_id
    ("paginated", lambda root: root.spawn("child", "all")),
    ("paginated", lambda root: root.spawn("child", 1)),
], ids=["fork", "spawn-all", "spawn-two-turns", "numbered-all", "numbered-one-turn"])
@pytest.mark.parametrize("turns", [0, 1, 2])
def test_copy_is_recognized_without_its_parent(version, make, turns, tmp_path):
    codex = Codex(version)
    root = codex.thread().turn().turn(2).turn()
    child = make(root)
    for _ in range(turns):
        child.turn(2, flushed_late=1.5)
    codex.check(tmp_path, missing=[root])


@pytest.mark.parametrize("version", VERSIONS)
def test_child_that_copied_nothing_is_whole_without_its_parent(version, tmp_path):
    codex = Codex(version)
    root = codex.thread().turn(2)
    child = root.spawn("child").turn(2)
    # An undated child cannot show that its first counter was not a copy.
    codex.check(tmp_path, missing=[root], flagged=[child] if version == "undated" else [])


def test_parent_that_is_gone_but_cached_is_not_missing(codex, tmp_path, monkeypatch):
    monkeypatch.setattr(extract, "CACHE_DB", tmp_path / "cache.sqlite")
    root = codex.thread().turn(2).turn()
    root.fork("child").start().resend().turn(2)
    root.spawn("agent", 1).turn()
    codex.check(tmp_path)  # writes the files
    files = [str(tmp_path / f"{thread.file}.jsonl") for thread in codex.threads]

    def scan(paths, scanner):
        con = extract._cache_conn()
        results = extract._scan_with_cache(
            con, "codex", paths, scanner, workers=1, algo=extract.CODEX_SCAN_ALGO)
        con.close()
        return {stem: (result["daily"], reasons(result)) for stem, (_path, result)
                in extract.reconcile_codex_results(results).items()}

    before = scan(files, extract.scan_codex_file)
    (tmp_path / "root.jsonl").unlink()
    assert scan(files[1:], lambda path: pytest.fail(f"scanned {path} again")) == before
    for thread in codex.threads:
        assert counted({"daily": before[thread.file][0]}) == extract._codex_vector(thread.own)
        assert before[thread.file][1] == []


def test_missing_reference_is_flagged_even_when_the_count_looks_fresh(tmp_path):
    codex = Codex("paginated")
    root = codex.thread().turn()
    plain = root.fork("plain").turn()
    # Repeats the parent's only request first: total equals last, as in a new thread.
    repeats = root.fork("repeats").start().resend().turn()
    results = codex.scan(tmp_path, missing=[root])
    assert counted(results["plain"]) == extract._codex_vector(plain.own)
    assert sum(counted(results["repeats"])) > sum(extract._codex_vector(repeats.own))
    for name in ("plain", "repeats"):
        assert reasons(results[name]) == ["unverified_initial_baseline"]


def test_what_a_missing_parent_leaves_unproven_is_flagged(tmp_path):
    # Before turns were dated: the child's own turns cannot be told apart, so
    # they stay with the inherited history instead of counting it twice.
    codex = Codex("undated")
    root = codex.thread().turn(2)
    root.fork("older").turn()
    results = codex.scan(tmp_path, missing=[root])
    assert counted(results["older"]) == [0, 0, 0, 0, 0]
    assert reasons(results["older"]) == ["undated_turn_start"]

    # A copy of one turn holds no start line or metadata of its parent's, so
    # that turn's requests count again. Its earlier history does not.
    codex = Codex("copying")
    root = codex.thread().turn(3).turn()
    child = root.spawn("child", 1).turn()
    results = codex.scan(tmp_path, missing=[root])
    copied_turn = [4000, 2800, 4]
    assert counted(results["child"]) == extract._codex_vector(
        [a + b for a, b in zip(child.own, copied_turn)])
    assert "parent_stream_unavailable" in reasons(results["child"])


# ── Any mixture of these ──────────────────────────────────


def grow(codex, steps):
    codex.thread().turn()
    for n, (what, who, size) in enumerate(steps):
        thread, name = codex.threads[who % len(codex.threads)], f"t{n}"
        turns = len(thread.turns())
        if what == "turn":
            late = 0 if codex.version == "undated" else size
            thread.turn(1 + size, flushed_late=late)
        elif what == "wait":
            codex.wait(10_000 * size)
        elif what == "fork":
            thread.fork(name)
        elif what == "early fork" and turns:
            thread.fork(name, before=size % turns)
        elif what == "spawn":
            thread.spawn(name, (None, "all", 1, 2)[size] if turns else None)
        elif what == "revert" and turns and codex.version == "paginated":
            thread.revert(before=size % turns)
        elif what == "review" and codex.version == "paginated":
            thread.review(name)
        elif thread.total and what == "first":
            step = ("resend", "compact", "reset", "incomplete")[size]
            thread.start()
            thread.use(reported=False) if step == "incomplete" else getattr(thread, step)()


STEPS = st.lists(st.tuples(
    st.sampled_from(["turn", "turn", "turn", "first", "wait", "fork", "early fork",
                     "spawn", "spawn", "revert", "review"]),
    st.integers(0, 30), st.integers(0, 3)), max_size=16)


@pytest.mark.parametrize("version", VERSIONS)
@settings(max_examples=120, deadline=None)
@given(steps=STEPS, data=st.data())
def test_every_file_counts_exactly_its_own_requests(version, steps, data):
    codex = Codex(version)
    grow(codex, steps)
    with tempfile.TemporaryDirectory() as folder:
        results = codex.scan(folder)
        for thread in codex.threads:
            assert counted(results[thread.file]) == extract._codex_vector(thread.own), thread.file
    missing = data.draw(st.sets(st.sampled_from(codex.threads), max_size=3))
    with tempfile.TemporaryDirectory() as folder:
        results = codex.scan(folder, missing)
        for thread in codex.threads:
            if thread not in missing and (
                    counted(results[thread.file]) != extract._codex_vector(thread.own)):
                assert reasons(results[thread.file]), f"{thread.file} is wrong and not flagged"
