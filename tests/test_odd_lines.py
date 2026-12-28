"""Programs also keep files that are no sessions in the clients' folders. Such lines count for nothing and stop nothing."""

import json

import pytest
from hypothesis import HealthCheck, given, settings, strategies as st

import build_usage
import extract

from test_saved_prompts import DAYS, TEXT, codex_text, mac  # noqa: F401 (a fixture)

LEAF = st.one_of(st.none(), st.booleans(), st.integers(), st.text(max_size=5))
VALUE = st.recursive(LEAF, lambda inner: st.lists(inner, max_size=3) | st.dictionaries(st.text(max_size=5), inner, max_size=3))
NO_RECORD = VALUE.filter(lambda value: not isinstance(value, dict)).map(json.dumps)
DAMAGED = st.sampled_from(["", " ", "{", '{"type": "user"', "nonsense", "[" * 100_000])

HISTORY = [json.dumps({"display": "hello", "timestamp": 1790870400000 + n}) for n in range(3)]
OLD_CODEX = [json.dumps(line) for line in (
    {"timestamp": f"{DAYS[0]}T09:00:00Z"},
    {"type": "message", "role": "user", "content": [{"text": "hello"}]},
    {"type": "message", "role": "user", "content": [{"text": "<environment_context>"}]})]
# Each counter with a file whose prompts it knows, and records of its own kind whose inside is not what it should be.
COUNTERS = {
    "history": (build_usage._history_prompts, HISTORY, lambda odd: [{"display": odd, "timestamp": 1790870400000}]),
    "claude": (build_usage._claude_prompts, TEXT["claude"]((2, 3)).splitlines(),
               lambda odd: [{"type": "user", "userType": "external", "timestamp": f"{DAYS[0]}T10:00:00Z", "message": odd}]),
    "codex": (build_usage._codex_prompts, codex_text((2, 3)).splitlines(),
              lambda odd: [{"type": "event_msg", "timestamp": f"{DAYS[0]}T10:00:00Z", "payload": odd}]),
    "old codex": (build_usage._codex_prompts, OLD_CODEX,
                  lambda odd: [{"type": "message", "role": "user", "content": [{"text": odd}]}]),
}


@pytest.mark.parametrize("name", list(COUNTERS))
@settings(deadline=None, max_examples=60)
@given(st.data())
def test_a_line_that_is_no_record_changes_no_count(name, data):
    count, lines, odd_inside = COUNTERS[name]
    expected = count(iter(lines))
    assert expected
    not_text_or_dict = VALUE.filter(lambda value: not isinstance(value, (dict, str)))
    odd = NO_RECORD | DAMAGED | not_text_or_dict.map(lambda value: json.dumps(odd_inside(value)[0]))
    mixed = [lines[0]]   # a Codex file is read by its first line
    for line in lines[1:]:
        mixed += [*data.draw(st.lists(odd, max_size=2)), line]
    assert count(iter(mixed + data.draw(st.lists(odd, max_size=2)))) == expected


@pytest.mark.parametrize("name", list(COUNTERS))
@settings(deadline=None, max_examples=60)
@given(lines=st.lists(NO_RECORD | DAMAGED, max_size=4))
def test_a_file_without_records_holds_no_prompts(name, lines):
    assert not COUNTERS[name][0](iter(lines))


def test_a_codex_header_without_details_is_read_on():
    for payload in (None, [], "text"):
        lines = [json.dumps({"type": "session_meta", "payload": payload}), *codex_text((2, 3)).splitlines()[1:]]
        assert build_usage._codex_prompts(iter(lines)) == {DAYS[0]: 2, DAYS[1]: 3}


def test_a_file_of_lists_among_the_sessions_does_not_stop_the_count(mac):   # as on 28 December 2026
    for client in TEXT:
        mac.write(client, (2, 3))
        mac.path(client, "rest").write_text('["user", "assistant"]\n' * 5)
    assert mac.count() == {client: (2, 3) for client in TEXT}


def test_the_usage_scan_skips_what_is_no_record(tmp_path):
    def assistant(message):
        return {"type": "assistant", "requestId": "r", "timestamp": f"{DAYS[0]}T10:00:00Z", "message": message, "note": {"usage": 1}}

    good = assistant({"id": "m", "model": "claude-opus-5-6", "usage": {"input_tokens": 7, "output_tokens": 2}})
    odd = [["usage", "assistant"], assistant(["usage"]), assistant(None), assistant({"usage": ["all"]}), assistant({"usage": "all"})]
    path = tmp_path / "s.jsonl"
    path.write_text(json.dumps(good) + "\n")
    expected = extract.scan_claude_file(str(path))
    assert len(expected["rows"]) == 1
    lines = [json.dumps(line) for line in [*odd[:3], good, *odd[3:]]]
    assert all('"usage"' in line and '"assistant"' in line for line in lines)   # or the scan wouldn't look at them
    path.write_text("\n".join(lines) + "\n")
    assert extract.scan_claude_file(str(path)) == expected
