"""The website adds up byModelDaily itself, for any stretch of days. So it must say the same as the page's other tables."""

import json
from collections import defaultdict

import pytest
from hypothesis import given, settings, strategies as st

import build_usage
import extract

DAYS = ["2025-12-31", "2026-01-01", "2026-01-02", "2026-03-09"]
MODELS = {"claude": ["claude-opus-5-5", "claude-haiku-5-5", "(unknown)"], "codex": ["gpt-6.3-astra", "codex-auto-review"]}
GROUPS = ("human", "automated")
CENT = 0.005 + 1e-6   # what rounding to a cent can move, and a little for floating point

one_use = st.sampled_from(sorted(MODELS)).flatmap(lambda client: st.tuples(
    st.sampled_from(DAYS), st.sampled_from(GROUPS), st.just(client), st.sampled_from(MODELS[client]),
    st.lists(st.integers(0, 10**9), min_size=5, max_size=5),
    st.none() | st.floats(0, 5000)))   # Codex: the cost of its single requests. Claude: a surcharge for long prompts.


def page(uses):
    daily = extract.DailyUsage()
    for day, group, client, model, vector, extra in uses:
        old = daily[day][group][client].get(model)
        daily[day][group][client][model] = [a + b for a, b in zip(old, vector)] if old else list(vector)
        if extra is not None:
            costs = daily.codex_costs if client == "codex" else daily.claude_surcharges
            costs.setdefault(day, {}).setdefault(group, {})[model] = extra
    return build_usage.build(daily, {}, {}, {})


def agrees(out):
    """byModelDaily against daily and byModel: tokens exactly, costs to the cent."""
    by_day, by_model = defaultdict(lambda: [0, 0.0]), defaultdict(lambda: [0, 0.0])
    for row in out["byModelDaily"]:
        days = [day for day, *_ in row["days"]]
        assert days == sorted(set(days))
        for day, *used in row["days"]:
            assert used[0] or used[2]
            for i, group in enumerate(GROUPS):
                for sums in (by_day[day, group, row["client"]], by_model[row["client"], row["model"], group]):
                    sums[0] += used[2 * i]
                    sums[1] += used[2 * i + 1]
    listed = {row["date"] for row in out["daily"]}
    assert {day for day, _, _ in by_day} <= listed
    for row in out["daily"]:
        for group in GROUPS:
            for client in MODELS:
                tokens, cost = by_day[row["date"], group, client]
                assert tokens == row[group][client]["tokens"]
                assert cost == pytest.approx(row[group][client]["cost"], abs=CENT)
    assert [(row["client"], row["model"]) for row in out["byModelDaily"]] == [(row["client"], row["model"]) for row in out["byModel"]]
    for row in out["byModel"]:
        for group in GROUPS:
            tokens, cost = by_model[row["client"], row["model"], group]
            assert tokens == row[group]["tokens"]
            assert cost == pytest.approx(row[group]["cost"], abs=CENT)


@settings(deadline=None, max_examples=150)
@given(st.lists(one_use.filter(lambda use: any(use[4])), min_size=1, max_size=25))
def test_the_days_of_the_models_add_up_to_the_other_tables(uses):
    agrees(page(uses))


def test_a_year_rounds_to_the_same_cent_as_its_model():
    # 0.00247 dollars a day come to 0.90 in a year. Rounded to four decimals each day, they would come to 0.91.
    from datetime import date, timedelta
    days = [(date(2026, 1, 1) + timedelta(n)).isoformat() for n in range(365)]
    out = page([(day, "human", "codex", "gpt-6.3-astra", [1, 0, 0, 0, 0], 0.00247) for day in days])
    (row,), (total,) = out["byModelDaily"], out["byModel"]
    assert len(row["days"]) == 365
    assert round(sum(cost for _, _, cost, _, _ in row["days"]), 2) == total["human"]["cost"] == 0.90


def test_usage_from_the_ledger_is_in_the_days_too(tmp_path, monkeypatch):
    daily = extract.DailyUsage()
    daily["2026-07-02"]["human"]["claude"]["claude-opus-5-5"] = [5, 0, 0, 7, 1]
    seed = tmp_path / "seed.json"
    seed.write_text(json.dumps({"daily": {"2026-07-01": {"claude-opus-4-8": {"human": [1_000_000, 0, 0, 0]}}}}))
    monkeypatch.setattr(extract, "SEED_PATH", seed)
    extract._merge_seed(daily)
    out = build_usage.build(daily, {}, {}, {})
    agrees(out)
    days = {row["model"]: row["days"] for row in out["byModelDaily"]}
    assert days["claude-opus-4-8"] == [["2026-07-01", 1_000_000, 5.0, 0, 0.0]]


@pytest.mark.parametrize("day", ["2026-02-30", "2026-1-02", "", None, "2026-01-02T", "not a day."])
def test_what_is_no_day_of_the_calendar_is_in_no_table(day):
    vector = [1, 0, 0, 10, 2]
    out = page([(d, "human", "claude", "claude-opus-5-5", vector, None) for d in ("2026-01-01", day, "2026-03-09")])
    agrees(out)
    (row,), (total,) = out["byModelDaily"], out["byModel"]
    assert [d for d, *_ in row["days"]] == ["2026-01-01", "2026-03-09"]
    assert total["human"]["tokens"] == 2 * sum(vector)
