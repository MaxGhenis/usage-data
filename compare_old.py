"""The old and the new counter on random session files. Only on the scratch branch."""
import json, os, sys, tempfile
from pathlib import Path
import pytest
from hypothesis import HealthCheck, given, settings, strategies as st
sys.path[:0] = [os.getcwd(), os.getcwd() + "/old"]
import build_usage, extract, old_build_usage
some = st.sampled_from
stamp = some(["2026-10-01T10:00:00Z", "2026-10-01T23:59:59.999Z", "2026-10-02T00:00:00+00:00", "2026-10-02T01:00:00.123456Z", "", "nonsense", "2026-13-01T00:00:00Z"])
text = some(["hello", "", "  ", "<environment_context>x", "<user_instructions>y", "\u2028 odd", "/clear"])
part = st.one_of(st.fixed_dictionaries({"type": some(["text", "tool_result", "input_text"]), "text": text}), some(["loose", 3, None]))
content = st.one_of(text, st.lists(part, max_size=3), some([None, 5]))
claude = st.fixed_dictionaries({"type": some(["user", "user", "assistant"]), "userType": some(["external", "external", "internal"]), "timestamp": stamp,
    "message": st.fixed_dictionaries({"role": some(["user", "user", "assistant"]), "content": content})}, optional={"isSidechain": st.booleans()})
event = st.fixed_dictionaries({"type": some(["event_msg", "event_msg", "response_item"]), "timestamp": stamp, "payload": st.fixed_dictionaries({"type": some(["user_message", "user_message", "token_count"])})})
early = st.fixed_dictionaries({"type": some(["message", "message", "reasoning"]), "role": some(["user", "assistant"]), "content": content})
head = st.one_of(st.fixed_dictionaries({"type": some(["session_meta"]), "payload": st.fixed_dictionaries({"source": some(["cli", "cli", "vscode", "vscode", "exec", {"subagent": {}}, None])})}),
                 st.fixed_dictionaries({"id": some(["x"]), "timestamp": stamp}))
modern = st.fixed_dictionaries({"type": some(["session_meta"]), "payload": st.fixed_dictionaries({"source": some(["cli", "vscode"])})})
old_head = st.fixed_dictionaries({"id": some(["x"]), "timestamp": some(["2026-10-01T10:00:00Z", "2026-10-02T00:00:00+00:00"])})
def lines(items):
    junk = some(["", "   ", "{not json"])
    return st.lists(st.one_of(items.map(json.dumps), items.map(json.dumps), junk), max_size=8)
codex = st.one_of(st.tuples(modern.map(json.dumps), lines(event)), st.tuples(old_head.map(json.dumps), lines(early)), st.tuples(st.one_of(head.map(json.dumps), some(["{not json"])), lines(st.one_of(event, early)))).map(lambda t: [t[0], *t[1]])
history = lines(st.fixed_dictionaries({"display": text, "timestamp": some([1790848800000, 1790935200000, "x", None])}))
seen = {"claude": 0, "codex": 0}; tally = {"compared": 0, "both raised": 0}
@settings(max_examples=6000, deadline=None, suppress_health_check=list(HealthCheck))
@given(st.lists(lines(claude), max_size=3), st.lists(codex, max_size=3), history)
def test_same(claudes, codexes, hist):
    with tempfile.TemporaryDirectory() as home, pytest.MonkeyPatch.context() as patch:
        home = Path(home); patch.setattr(extract, "CACHE_DB", home / "c.sqlite")
        def write(p, ls): p.parent.mkdir(parents=True, exist_ok=True); p.write_text("\n".join(ls).replace("user_message", "user\\u005fmessage" if len(ls) % 5 == 4 else "user_message") + "\n", encoding="utf-8"); return str(p)  # some with escaped letters
        files = ([write(home / "history.jsonl", hist)], [write(home / f"p/{i}.jsonl", x) for i, x in enumerate(claudes)], [write(home / f"c/{i}.jsonl", x) for i, x in enumerate(codexes)])
        may = {p for ps in files for p in ps}
        try: old = {d: v for d, v in old_build_usage._count_prompts(files, may).items() if any(v.values())}
        except Exception as e: old = type(e).__name__
        for _ in range(2):
            try: new = {d: v for d, v in build_usage._count_prompts(files, may).items() if any(v.values())}
            except Exception as e: new = type(e).__name__
            assert new == old
        tally["compared" if isinstance(old, dict) else "both raised"] += 1
        if isinstance(old, dict):
            for v in old.values():
                for k in seen: seen[k] += v[k]
def test_it_counted_something():
    print("PROMPTS COMPARED", seen, tally); assert min(seen.values()) > 500
