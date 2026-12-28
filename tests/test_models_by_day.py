"""The website adds up byModelDaily itself, for any stretch of days. So it must say the same as the page's other tables."""

from collections import defaultdict

from hypothesis import given, settings, strategies as st

import build_usage
import extract

DAYS = ["2025-12-31", "2026-01-01", "2026-01-02", "2026-03-09"]
MODELS = {"claude": ["claude-opus-5-5", "claude-haiku-5-5", "(unknown)"], "codex": ["gpt-6.3-astra", "codex-auto-review"]}
VECTORS = {"claude": 5, "codex": 3}

usage = st.lists(
    st.sampled_from(sorted(MODELS)).flatmap(lambda client: st.tuples(
        st.sampled_from(DAYS), st.sampled_from(["human", "automated"]), st.just(client), st.sampled_from(MODELS[client]),
        st.lists(st.integers(0, 10**9), min_size=5, max_size=5))),
    min_size=1, max_size=25)


def page(entries):
    daily = extract.DailyUsage()
    for day, group, client, model, vector in entries:
        old = daily[day][group][client].get(model)
        daily[day][group][client][model] = [a + b for a, b in zip(old, vector)] if old else list(vector)
    return build_usage.build(daily, {}, {}, {})


def near(a, b, entries):
    return abs(a - b) <= 0.01 * (entries + 1)


@settings(deadline=None, max_examples=150)
@given(usage)
def test_the_days_of_the_models_add_up_to_the_other_tables(entries):
    out = page(entries)
    by_day, by_model = defaultdict(lambda: [0, 0.0]), defaultdict(lambda: [0, 0.0])
    for row in out["byModelDaily"]:
        days = [day for day, *_ in row["days"]]
        assert days == sorted(set(days))
        for day, *used in row["days"]:
            assert used[0] or used[2]
            for i, group in enumerate(("human", "automated")):
                for sums in (by_day[day, group, row["client"]], by_model[row["client"], row["model"], group]):
                    sums[0] += used[2 * i]
                    sums[1] += used[2 * i + 1]
    for row in out["daily"]:
        for group in ("human", "automated"):
            for client in ("claude", "codex"):
                tokens, cost = by_day[row["date"], group, client]
                assert tokens == row[group][client]["tokens"]
                assert near(cost, row[group][client]["cost"], len(entries))
    assert [(row["client"], row["model"]) for row in out["byModelDaily"]] == [(row["client"], row["model"]) for row in out["byModel"]]
    for row in out["byModel"]:
        for group in ("human", "automated"):
            tokens, cost = by_model[row["client"], row["model"], group]
            assert tokens == row[group]["tokens"]
            assert near(cost, row[group]["cost"], len(entries))


def test_a_year_is_the_sum_of_its_days():
    out = page([(day, "human", "claude", "claude-opus-5-5", [1, 0, 0, 10, 2]) for day in DAYS])
    (row,) = out["byModelDaily"]
    assert [day for day, *_ in row["days"]] == DAYS
    assert sum(tokens for day, tokens, *_ in row["days"] if day.startswith("2026")) == 3 * 13
