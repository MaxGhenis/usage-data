"""Forks, spawned children, resumes, counter resets, and files that are missing,
cut short, damaged, duplicated or converted.

Each session must count the requests its own thread made and nothing else, and
what the files can't settle must be reported. The files are made up in the
formats Codex has used, so their true usage is known; codex_sessions.py says
how they are written.
"""

import json
import sys
import tempfile
from pathlib import Path

import pytest
from hypothesis import given, settings, strategies as st

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import extract
from codex_sessions import (
    CLI_VERSIONS, VERSIONS, Codex, counted, miscounted, reasons, vector,
)


@pytest.fixture(params=VERSIONS)
def codex(request):
    return Codex(request.param)


def unresolved(result):
    return result["accounting"]["unresolvedTokens"]


def tokens(*usages):
    return sum(vector(usages))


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


def test_everything_within_one_second(codex, tmp_path):
    # started_at holds whole seconds only. The ids tell the turns apart.
    codex.pace = 0.001
    root = codex.thread().turn(2)
    root.fork("child").turn(2)
    root.spawn("agent", "all").turn()
    root.spawn("plain agent").turn()
    codex.check(tmp_path)
    codex.check(tmp_path, missing=[root] if codex.version != "paginated" else [])


@pytest.mark.parametrize("version,ids", [
    ("copying", True), ("copying", False), ("paginated", True)])
def test_own_turn_is_found_when_its_line_is_written_late(version, ids, tmp_path):
    # The turn began 1.5 s before the line's own timestamp.
    codex = Codex(version, ids)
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


def test_first_counter_can_move_further_than_its_last_request(codex, tmp_path):
    # An incomplete response adds to the total but not to last_token_usage.
    root = codex.thread().turn(2)
    child = root.fork("child").start().use(reported=False).turn()
    results = codex.check(tmp_path, flagged=[child])
    assert reasons(results[child]) == ["delta_last_mismatch"]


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


# ── Turns whose date proves nothing ───────────────────────


def test_same_second_without_timed_ids_is_settled_by_the_parent(tmp_path):
    codex = Codex("copying", ids=False)
    codex.pace = 0.001
    root = codex.thread().turn()
    child = root.fork("child")  # in the second in which the copied turn began
    codex.pace = 1
    child.turn(2)
    codex.check(tmp_path)
    # Without the parent, the copied turn could be the child's own.
    results = codex.check(tmp_path, missing=[root], flagged=[child])
    assert reasons(results[child]) == ["undated_turn_start"]
    assert unresolved(results[child]) == tokens(*root.requests.values())


def test_own_turn_in_the_same_second_is_counted_and_reported(tmp_path):
    codex = Codex("copying", ids=False)
    codex.pace = 0.001
    root = codex.thread().turn()
    child = root.fork("child").turn(2)
    results = codex.check(tmp_path, flagged=[child])
    assert reasons(results[child]) == ["parent_stream_incomplete"]
    codex.pace = 1
    root.turn()  # its next counter shows that the child had copied all there was
    codex.check(tmp_path)


@pytest.mark.parametrize("ids", [True, False])
def test_clock_that_was_set_back(ids, tmp_path):
    codex = Codex("copying", ids)
    root = codex.thread().turn()
    codex.wait(3600)
    root.turn()
    codex.wait(-3600)
    child = root.fork("child").turn()  # its copy holds a turn from the future
    earlier = root.fork("earlier")
    codex.wait(-3600)
    earlier.turn()  # its own turn seems older than the thread
    results = codex.scan(tmp_path)
    for thread in (child, earlier):
        assert reasons(results[thread]) == ["parent_disagrees"]
    assert not miscounted({root: results[root]})


# ── Before Codex 0.100 a turn left no start line ──────────


def test_unmarked_fork_is_settled_by_a_parent_that_went_on(tmp_path):
    codex = Codex("unmarked")
    root = codex.thread().turn(2).turn()
    child, early = root.fork("child"), root.fork("early", before=1)
    blank, agent = root.fork("blank", before=0), root.spawn("agent")
    root.turn()
    child.turn(2).fork("grandchild").turn()
    child.resend().turn()
    for thread in (early, blank, agent):
        thread.turn(2)
    codex.version = "copying"  # resumed by a newer Codex, which marks its turns
    for thread in (root, child, early, blank, agent):
        thread.turn()
    codex.check(tmp_path)


def test_unmarked_fork_from_before_forks_named_their_parent(tmp_path):
    codex = Codex("unmarked")
    root = codex.thread().turn(2)
    child = root.fork("child")
    del child.lines[0]["payload"]["forked_from_id"]  # added in 0.90
    root.turn()
    child.turn()
    codex.check(tmp_path)


def test_parent_file_that_ends_inside_the_copy(tmp_path):
    codex = Codex("unmarked")
    root = codex.thread().turn(3)
    child = root.fork("child").turn()
    lost, own = root.requests[3], child.requests[4]
    del root.lines[root.counters()[-1]:]
    results = codex.scan(tmp_path)
    assert counted(results[child]) == vector([lost, own])
    assert reasons(results[child]) == ["parent_stream_incomplete"]
    assert unresolved(results[child]) == tokens(lost, own)


def test_parent_file_without_its_counters(tmp_path):
    codex = Codex("unmarked")
    root = codex.thread().turn(2)
    child = root.fork("child").turn()
    root.lines = root.lines[:root.counters()[0]]
    results = codex.scan(tmp_path)
    assert reasons(results[child]) == ["parent_stream_incomplete"]
    assert unresolved(results[child]) == tokens(*root.requests.values(), *child.requests.values())


@pytest.mark.parametrize("counters", [1, 2, 3])
def test_parent_known_only_from_an_older_scan(counters, tmp_path):
    codex = Codex("unmarked")
    root = codex.thread().turn(2)
    child = root.fork("child").turn()
    root.turn()

    def from_older_scan(results):
        results[root]["token_stream"] = results[root]["token_stream"][:counters]
        results[root]["_cache"] = {"present": False, "algo": extract.CODEX_SCAN_ALGO - 1}

    results = codex.scan(tmp_path, edit=from_older_scan)
    assert reasons(results[child]) == ["parent_stream_incomplete"]
    if counters > 1:  # all that was copied
        assert not miscounted({child: results[child]})


def test_first_request_that_equals_the_parents_first(tmp_path):
    codex = Codex("unmarked")
    root = codex.thread().turn(usage=[1000, 700, 1]).turn()
    agent = root.spawn("agent").turn(usage=[1000, 700, 1])  # copied nothing
    codex.version = "copying"
    agent.turn()  # a dated turn later in the file says nothing about the first one
    result = codex.scan(tmp_path)[agent]
    first, second = agent.requests.values()
    assert counted(result) == vector([second])
    assert reasons(result) == ["ambiguous_parent_prefix"]
    assert unresolved(result) == tokens(first)


def test_request_repeated_after_a_fork_from_an_earlier_turn(tmp_path):
    # The same prompt sent again, with the same result as in the parent.
    codex = Codex("unmarked")
    root = codex.thread().turn().turn(usage=[5000, 700, 9]).turn()
    again = root.fork("again", before=1).turn(usage=[5000, 700, 9]).turn()
    result = codex.scan(tmp_path)[again]
    repeated, new = again.requests.values()
    assert counted(result) == vector([new])
    assert reasons(result) == ["ambiguous_parent_prefix"]
    assert unresolved(result) == tokens(repeated)


# ── A spawned child ───────────────────────────────────────


@pytest.mark.parametrize("copy", [None, "all", 1, 2])
def test_spawned_child_counts_only_its_own_requests(codex, tmp_path, copy):
    root = codex.thread().turn().turn(2).turn()
    root.spawn("child", copy).turn(2)
    root.turn()
    codex.check(tmp_path)


def test_agent_starts_its_own_count_in_a_numbered_file(tmp_path):
    codex = Codex("paginated")
    root = codex.thread().turn(3)
    copied, refers = root.spawn("copied", "all"), root.spawn("refers", "reference")
    unsure = root.spawn("unsure", 1).start().use(reported=False).turn()
    copied.turn(2)
    refers.turn().turn(2)
    again = refers.revert(before=2)
    early = refers.revert(before=1)  # back to where only the parent's turn is left
    refers.fork("fork of an agent").turn()
    for thread in (again, early):
        thread.turn(2)
    codex.check(tmp_path, flagged=[unsure])
    codex.check(tmp_path, missing=[root], flagged=[unsure])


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


def test_counter_that_goes_back_without_a_reset(codex, tmp_path):
    root = codex.thread().turn(3)
    lines = root.counters()
    root.lines[lines[1]]["payload"], root.lines[lines[2]]["payload"] = (
        root.lines[lines[2]]["payload"], root.lines[lines[1]]["payload"])
    results = codex.check(tmp_path, flagged=[root])
    assert "counter_went_back" in reasons(results[root])


# ── A missing parent file ─────────────────────────────────


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("copy", ["fork", "all", 1, 2])
@pytest.mark.parametrize("turns", [0, 1, 2])
def test_copy_is_recognized_without_its_parent(version, copy, turns, tmp_path):
    codex = Codex(version)
    root = codex.thread().turn().turn(2).turn()
    child = root.fork("child") if copy == "fork" else root.spawn("child", copy)
    for _ in range(turns):
        child.turn(2, flushed_late=1.5)
    by_reference = version == "paginated" and copy == "fork" and turns
    codex.check(tmp_path, missing=[root], flagged=[child] if by_reference else [])


@pytest.mark.parametrize("version", ["unmarked", *VERSIONS])
def test_child_that_copied_nothing_is_whole_without_its_parent(version, tmp_path):
    codex = Codex(version)
    root = codex.thread().turn(2)
    child = root.spawn("child").turn(2)
    # Without start lines a child cannot show that its first counter is its own.
    codex.check(tmp_path, missing=[root], flagged=[child] if version == "unmarked" else [])


def test_unmarked_fork_without_its_parent(tmp_path):
    # Its own turns cannot be told apart, so they stay with the inherited
    # history. Counting it all would repeat that history for every fork.
    codex = Codex("unmarked")
    root = codex.thread().turn(2)
    child = root.fork("child").turn()
    result = codex.scan(tmp_path, missing=[root])[child]
    assert counted(result) == vector([])
    assert reasons(result) == ["undated_turn_start"]
    assert unresolved(result) == tokens(*root.requests.values(), *child.requests.values())


def test_agent_of_a_fork_whose_own_source_is_missing(tmp_path):
    # Line numbers settle what the agent copied, also from the missing file.
    codex = Codex("paginated")
    root = codex.thread().turn(2)
    fork = root.fork("fork").turn()
    fork.spawn("agent", "all").turn()
    codex.check(tmp_path, missing=[root], flagged=[fork])


def test_missing_reference_is_flagged_even_when_the_count_looks_fresh(tmp_path):
    codex = Codex("paginated")
    root = codex.thread().turn()
    plain = root.fork("plain").turn()
    # Repeats the parent's only request first: total equals last, as in a new thread.
    repeats = root.fork("repeats").start().resend().turn()
    results = codex.scan(tmp_path, missing=[root])
    assert miscounted(results) == [
        (["repeats"], vector([root.requests[1], repeats.requests[3]]), vector([repeats.requests[3]]))]
    for thread in (plain, repeats):
        assert reasons(results[thread]) == ["unverified_initial_baseline"]


def test_parent_that_is_gone_but_cached_is_not_missing(codex, tmp_path, monkeypatch):
    monkeypatch.setattr(extract, "CACHE_DB", tmp_path / "cache.sqlite")
    root = codex.thread().turn(2).turn()
    root.fork("child").start().resend().turn(2)
    root.spawn("agent", 1).turn()
    paths = codex.write(tmp_path)

    def scan(files, scanner):
        con = extract._cache_conn()
        results = extract._scan_with_cache(
            con, "codex", files, scanner, workers=1, algo=extract.CODEX_SCAN_ALGO,
            may_open=set(files))
        con.close()
        return {paths[path]: result
                for path, result in extract.reconcile_codex_results(results).values()}

    before = scan(list(paths), extract.scan_codex_file)
    gone = next(iter(paths))
    Path(gone).unlink()
    after = scan(list(paths)[1:], lambda path: pytest.fail(f"scanned {path} again"))
    for results in (before, after):
        assert len(results) == 3 and not miscounted(results)
        assert not any(reasons(result) for result in results.values())


# ── The same session in several files ─────────────────────


@pytest.mark.parametrize("copies", [{"file": "backup"}, {"home": "other"}],
                         ids=["another name", "another home"])
@pytest.mark.parametrize("version", ["unmarked", *VERSIONS])
def test_copied_session_counts_once(version, copies, tmp_path):
    codex = Codex(version)
    root = codex.thread().turn(2)
    child = root.fork("child")
    root.turn()
    root.copy(**copies)
    root.turn()  # the copy is older than the file it was made from
    if version == "paginated":
        again = root.revert(before=1).turn()  # shares the thread's id, not its requests
        again.copy(**{**copies, **({"file": "revert backup"} if "file" in copies else {})})
        again.fork("later child").turn()
    child.turn()
    codex.check(tmp_path)


@pytest.mark.parametrize("copies", [{"file": "backup"}, {"home": "other"}],
                         ids=["another name", "another home"])
@pytest.mark.parametrize("extra", [1, 3])
def test_copies_that_were_both_continued(codex, copies, extra, tmp_path):
    root = codex.thread().turn(2)
    twin = root.copy(**copies)
    root.turn(2)
    twin.turn(extra)
    root.fork("child").turn()
    twin.fork("other child").turn()
    codex.check(tmp_path)


def test_renamed_copy_of_a_file_reverted_to_its_start(tmp_path):
    # Under this name it could be the thread's first file, which a fork refers to.
    codex = Codex("paginated")
    root = codex.thread().turn()
    child = root.fork("child").start().resend()
    root.revert(before=0).turn().copy("backup").turn()
    root.turn()
    results = codex.scan(tmp_path)
    assert not miscounted(results) or reasons(results[child]) == ["unverified_initial_baseline"]


def test_copies_made_before_the_first_request(codex, tmp_path):
    blank = codex.thread().turn().fork("blank", before=0)
    twin = blank.copy(home="other")
    blank.turn()
    twin.turn()
    codex.check(tmp_path)


@pytest.mark.parametrize("copies", [{"home": "other"}, {"file": "backup"}],
                         ids=["same name", "another name"])
def test_agent_kept_both_before_and_after_a_conversion(copies, tmp_path):
    # The converted file holds only the last lines, all with one new timestamp.
    codex = Codex("copying")
    root = codex.thread().turn(2)
    agent = root.spawn("agent").turn(4)
    agent.copy(**copies).convert(keep=2)
    results = codex.scan(tmp_path)
    if "home" in copies:
        assert not miscounted(results)
    else:
        assert any(reasons(result) for thread, result in results.items()
                   if thread.original is agent)


def test_copy_that_lost_a_line_adds_nothing(codex, tmp_path):
    root = codex.thread().turn(3)
    twin = root.copy("backup")
    del twin.lines[twin.counters()[1]]
    codex.check(tmp_path)


def test_sessions_that_share_a_file_name_both_count(codex, tmp_path):
    for home in ("a", "b"):
        thread = codex.thread(home).turn()
        thread.file, thread.home = "session", home
    codex.check(tmp_path)


def test_copied_session_known_only_from_an_older_scan(tmp_path):
    # Scans before v3 kept daily totals but no counters.
    codex = Codex("copying")
    root = codex.thread().turn(2)
    twin = root.copy(home="gone")

    def from_older_scan(results):
        for key in ("token_stream", "meta", "events"):
            del results[twin][key]
        results[twin]["_cache"] = {"present": False, "algo": 2}

    assert not miscounted(codex.scan(tmp_path, edit=from_older_scan))


# ── Damaged files ─────────────────────────────────────────


def spoil(thread, n, field, value):
    """Replace a field of the thread's nth counter."""
    thread.lines[thread.counters()[n]]["payload"]["info"][field] = value


@pytest.mark.parametrize("value", [
    None, "many", [1], {"input_tokens": "many"}, {"output_tokens": float("inf")}, {"input_tokens": {}},
], ids=str)
@pytest.mark.parametrize("n", [0, 1])
def test_unreadable_last_request_keeps_its_counter(codex, n, value, tmp_path):
    root = codex.thread().turn(2)
    spoil(root, n, "last_token_usage", value)
    root.fork("child").turn()
    results = codex.check(tmp_path, flagged=[root])
    assert reasons(results[root]) == ["missing_request_usage"]
    assert unresolved(results[root]) == tokens(root.requests[n + 1])


def test_unreadable_last_request_in_a_copy_still_matches(tmp_path):
    codex = Codex("unmarked")
    root = codex.thread().turn(2)
    child = root.fork("child")
    spoil(child, 0, "last_token_usage", "many")
    root.turn()
    child.turn()
    codex.check(tmp_path)


def test_unreadable_counter_is_reported(codex, tmp_path):
    threads = [codex.thread(name).turn(3) for name in ("text", "type", "number", "cut", "last")]
    text, kind, number, cut, last = threads
    spoil(text, 1, "total_token_usage", "many")
    spoil(kind, 1, "total_token_usage", {"input_tokens": []})
    spoil(number, 1, "total_token_usage", None)
    for thread, n in (cut, 1), (last, 2):
        line = thread.counters()[n]
        thread.lines[line] = json.dumps(thread.lines[line])[:-9] + "\n"
    results = codex.scan(tmp_path)
    for thread in threads:
        assert "unreadable_counter" in reasons(results[thread])
    # The next counter makes up for a lost one. Nothing follows the last.
    assert [names for names, _got, _truth in miscounted(results)] == [["last"]]


@pytest.mark.parametrize("version", ["undated", "copying"])
def test_unreadable_counter_in_a_copy_does_not_matter(version, tmp_path):
    codex = Codex(version)
    root = codex.thread().turn(3)
    agent = root.spawn("agent", "all").turn()
    spoil(agent, 1, "total_token_usage", "many")
    codex.check(tmp_path)


def test_numbered_file_cut_short_before_a_fork(tmp_path):
    codex = Codex("paginated")
    root = codex.thread().turn(3)
    child = root.fork("child").start().resend().turn()
    lost = root.requests[3]
    root.lines = root.lines[:root.counters()[-1]]
    result = codex.scan(tmp_path)[child]
    assert reasons(result) == ["unverified_initial_baseline"]
    assert counted(result) == vector([lost, *child.requests.values()])


def test_file_that_lost_its_first_line_is_reported(codex, tmp_path):
    root = codex.thread().turn()
    child = root.fork("child").turn()
    plain = codex.thread("plain").turn()
    for thread in (child, plain):
        thread.lines = thread.lines[1:]  # now the child's copy of the parent's comes first
    results = codex.scan(tmp_path)
    assert not miscounted({root: results[root], plain: results[plain]})
    for thread in (child, plain):
        assert "missing_session_metadata" in reasons(results[thread])


# ── Files that Codex converted to numbered lines ──────────


@pytest.mark.parametrize("version", ["undated", "copying"])
@pytest.mark.parametrize("missing", [False, True])
def test_converted_files_keep_their_counts(version, missing, tmp_path):
    codex = Codex(version)
    root = codex.thread().turn(2).turn()
    threads = [root, root.fork("fork").turn(), root.spawn("agent", "all").turn(2),
               root.spawn("plain agent").turn(2)]
    for thread in threads:
        thread.convert()
    # An agent's boundary now stands after its own first turns, not before them.
    for thread in threads:
        thread.turn()
    threads[1].fork("child").turn()
    codex.check(tmp_path, missing=[root] if missing else [])


def test_converted_unmarked_fork_gets_start_lines_dated_by_the_copy(tmp_path):
    codex = Codex("unmarked")
    root = codex.thread().turn(2)
    child = root.fork("child").turn()
    codex.wait(3)
    root.turn().convert()
    child.convert().turn()
    # The parent's metadata is gone, so only equal counters show the copy.
    results = codex.check(tmp_path, flagged=[child])
    assert reasons(results[child]) == ["ambiguous_parent_prefix"]
    results = codex.scan(tmp_path, missing=[root])
    assert reasons(results[child]) == ["parent_stream_unavailable"]


@pytest.mark.parametrize("begun_by", ["copying", "paginated"])
def test_converted_agent_of_a_parent_in_the_old_format(begun_by, tmp_path):
    # Agents get their parent's format, so a new Codex can begin an old-format one.
    codex = Codex("copying")
    root = codex.thread().turn(2)
    codex.version = begun_by
    root.spawn("agent", "all").turn(2).convert().turn()
    codex.check(tmp_path)
    codex.check(tmp_path, missing=[root])


@pytest.mark.parametrize("begun_by", ["copying", "paginated"])
def test_converted_agent_that_lost_its_earlier_lines_is_reported(begun_by, tmp_path):
    codex = Codex("copying")
    root = codex.thread().turn(2)
    codex.version = begun_by
    agent = root.spawn("agent", "all").turn(4)
    agent.convert(keep=2).turn()
    results = codex.scan(tmp_path)
    assert miscounted(results) and reasons(results[agent])


# ── Any mixture of these ──────────────────────────────────

ORDER = list(CLI_VERSIONS)


def grow(codex, steps):
    codex.thread().turn()
    for n, (what, who, size) in enumerate(steps):
        thread, name = codex.threads[who % len(codex.threads)], f"t{n}"
        turns = len(thread.turns())
        codex.pace = 0.001 if what.startswith("quick") else 1
        what = what.removeprefix("quick ")
        if what == "turn":
            thread.turn(1 + size, flushed_late=size / 2)
        elif what == "wait":
            codex.wait(10_000 * size)
        elif what == "upgrade":  # every thread can be resumed by a newer Codex
            latest = 3 if codex.ids else 2
            codex.version = ORDER[min(ORDER.index(codex.version) + 1, latest)]
        elif what == "convert" and codex.version == "paginated" and not thread.numbered:
            thread.convert()
        elif what == "copy":
            thread.copy(**[{"file": f"backup {n}"}, {"home": f"home {n}"}][size % 2])
        elif what == "fork":
            thread.fork(name)
        elif what == "early fork" and turns > thread.hidden:
            thread.fork(name, before=thread.hidden + size % (turns - thread.hidden))
        elif what == "spawn":
            copies = turns and codex.version != "unmarked"
            how = (None, "all", 1, "reference" if thread.numbered else 2)[size]
            thread.spawn(name, how if copies else None)
        elif what == "revert" and turns and thread.numbered:
            thread.revert(before=size % turns)
        elif what == "review" and thread.numbered:
            thread.review(name)
        elif thread.total and what == "first":
            step = ("resend", "compact", "reset", "incomplete")[size]
            thread.start()
            thread.use(reported=False) if step == "incomplete" else getattr(thread, step)()


STEPS = st.lists(st.tuples(
    st.sampled_from(["turn", "turn", "turn", "quick turn", "first", "wait", "fork", "quick fork",
                     "early fork", "spawn", "spawn", "quick spawn", "revert", "review", "copy",
                     "upgrade", "convert"]),
    st.integers(0, 30), st.integers(0, 3)), max_size=16)


def unreported(results):
    """Miscounted sessions of which no file reports any doubt."""
    return [(names, got, truth) for names, got, truth in miscounted(results)
            if not any(reasons(result) for thread, result in results.items()
                       if thread.name in names)]


@pytest.mark.parametrize("version", ORDER)
@settings(max_examples=150, deadline=None)
@given(steps=STEPS, ids=st.booleans(), data=st.data())
def test_every_session_counts_its_own_requests_or_reports_doubt(version, steps, ids, data):
    codex = Codex(version, ids or version == "paginated")
    grow(codex, steps)
    with tempfile.TemporaryDirectory() as folder:
        results = codex.scan(folder)
    assert not unreported(results)
    if all(thread.original is thread for thread in codex.threads):
        assert not miscounted(results)
    if codex.ids and version != "unmarked":  # then only a request's size leaves doubt
        expected = {"delta_last_mismatch", "unverified_initial_baseline"}
        if any(what == "convert" for what, _who, _size in steps):
            expected.add("ambiguous_parent_prefix")
        assert {why for result in results.values() for why in reasons(result)} <= expected
    # Copies go together. If two were both continued and only one is left, old
    # files don't show that a fork came from the other one.
    gone = data.draw(st.sets(st.sampled_from([t.original for t in codex.threads]), max_size=3))
    with tempfile.TemporaryDirectory() as folder:
        results = codex.scan(folder, [t for t in codex.threads if t.original in gone])
    assert not unreported(results)
