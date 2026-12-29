"""Dated OpenAI prices and request-level context premiums."""

import json
import sys
import tempfile
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from hypothesis import given, settings, strategies as st

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import build_usage
from extract import (
    PRICING, DailyUsage, aggregate_codex, cost_usd, resolve_price, scan_codex_file,
)


# The first rates are those in OpenAI's launch post, openai.com/index/gpt-5-6.
CUTS = [
    ("gpt-5.6-sol", "2026-08-21", (5.0, .5, 30.0), (4.0, .4, 20.0)),
    ("gpt-5.6", "2026-08-21", (5.0, .5, 30.0), (4.0, .4, 20.0)),
    ("gpt-5.6-terra", "2026-07-30", (2.5, .25, 15.0), (2.0, .2, 12.0)),
    ("gpt-5.6-luna", "2026-07-30", (1.0, .1, 6.0), (.2, .02, 1.2)),
]
# GPT-5.6 Sol's August price was promotional; the launch price came back.
CHANGES = CUTS + [
    ("gpt-5.6-sol", "2026-11-30", (4.0, .4, 20.0), (5.0, .5, 30.0)),
    ("gpt-5.6", "2026-11-30", (4.0, .4, 20.0), (5.0, .5, 30.0)),
]

# Standard rates on OpenAI's price and model pages, read 2026-12-24:
# developers.openai.com/api/docs/pricing and /api/docs/models/<model>.
OPENAI_PAGES = {
    "gpt-6.3-astra": (8, .4, 40),
    "gpt-6.2-astra": (8, .4, 40),
    "gpt-6.2-sol": (2, .1, 10),
    "gpt-6.1-sol": (2, .1, 10),
    "gpt-6.1-terra": (1, .05, 5),
    "gpt-6-astra": (10, 1, 50),
    "gpt-6-sol": (2, .2, 10),
    "gpt-6-luna": (.1, .01, .5),
    "gpt-5.6-sol": (5, .5, 30),
    "gpt-5.6": (5, .5, 30),
    "gpt-5.6-terra": (2, .2, 12),
    "gpt-5.6-luna": (.2, .02, 1.2),
    "gpt-5.5": (5, .5, 30),
    "gpt-5.4": (2.5, .25, 15),
    "gpt-5.4-mini": (.75, .075, 4.5),
    "gpt-5.3-codex": (1.75, .175, 14),
    "gpt-5.2-codex": (1.75, .175, 14),
    "gpt-5.2": (1.75, .175, 14),
    "gpt-5.1-codex-max": (1.25, .125, 10),
    "gpt-5.1": (1.25, .125, 10),
    "gpt-5": (1.25, .125, 10),
    "gpt-4.1": (2, .5, 8),
    "o3": (2, .5, 8),
    "o4-mini": (1.1, .275, 4.4),
    "codex-mini-latest": (1.5, .375, 6),
}


def _rates(model, timestamp, request_input=None):
    r = resolve_price(model, timestamp, request_input)
    return r["input"], r["cached"], r["output"]


@pytest.mark.parametrize("model,rates", OPENAI_PAGES.items())
def test_openai_rates_match_the_public_pages(model, rates):
    assert _rates(model, "2026-12-23") == rates


def test_every_openai_row_is_checked_against_a_public_page():
    # gpt-5.3 is sold as gpt-5.3-codex, and codex-mini as codex-mini-latest.
    checked = [resolve_price(model) for model in OPENAI_PAGES]
    for tier, row in PRICING.items():
        assert tier.startswith(("claude-", "gemini-")) or any(row is rates for rates in checked), tier


@pytest.mark.parametrize("model,change,before,after", CHANGES)
def test_price_change_applies_at_utc_midnight(model, change, before, after):
    boundary = datetime.fromisoformat(change).replace(tzinfo=timezone.utc)
    assert _rates(model, boundary - timedelta(microseconds=1)) == before
    assert _rates(model, boundary) == after
    assert _rates(model + "-2026-07-09", boundary) == after
    # The model snapshot's release date does not control the usage price.
    assert _rates(model + "-2026-07-09", boundary - timedelta(days=1)) == before


def test_price_date_is_utc_not_timestamp_local_day():
    assert _rates("gpt-5.6-sol", "2026-08-20T20:00:00-04:00") == (4, .4, 20)
    assert _rates("gpt-5.6-sol", "2026-08-21T00:59:59+01:00") == (5, .5, 30)


@pytest.mark.parametrize("timestamp", [None, "", "invalid", "2026-99-99"])
def test_missing_or_invalid_pricing_date_does_not_block_refresh(timestamp):
    assert _rates("gpt-5.6-sol", timestamp) == (5, .5, 30)


@pytest.mark.parametrize("model,expected", [
    ("gpt-6-astra", (10, 1, 50)),
    ("gpt-6-sol", (2, .2, 10)),
    ("gpt-6-luna", (.1, .01, .5)),
])
def test_gpt6_models_have_own_rates(model, expected):
    assert _rates(model, "2026-09-28") == expected
    assert resolve_price(model + "-2", "2026-09-28")["source"] == "unpriced"


@pytest.mark.parametrize("model", [
    "gpt-5.4", "gpt-5.5", "gpt-5.6", "gpt-5.6-sol", "gpt-5.6-terra",
    "gpt-5.6-luna", "gpt-6-astra", "gpt-6-sol", "gpt-6-luna",
    "gpt-6.1-sol", "gpt-6.1-terra", "gpt-6.2-astra", "gpt-6.2-sol", "gpt-6.3-astra",
])
def test_long_context_threshold_is_strict_and_per_request(model):
    short = _rates(model, "2026-09-28", 272_000)
    long = _rates(model, "2026-09-28", 272_001)
    assert min(short) > 0
    assert long == tuple(v * m for v, m in zip(short, (2, 2, 1.5)))
    assert _rates(model, "2026-09-28", 10_000) == short
    assert _rates(model, "2026-09-28") == short


def test_cached_input_counts_toward_threshold_and_receives_premium():
    v = [72_001, 0, 0, 200_000, 10_000]
    assert cost_usd("gpt-6-sol", v, "2026-09-28", 272_001) == pytest.approx(
        (72_001 * 4 + 200_000 * .4 + 10_000 * 15) / 1e6
    )


@pytest.mark.parametrize("model", ["gpt-5.4-mini", "gpt-5.3-codex", "codex-auto-review"])
def test_long_context_does_not_add_rates_to_other_tiers(model):
    assert _rates(model, "2026-09-28", 300_000) == _rates(model, "2026-09-28", 100)


@settings(max_examples=100, deadline=None)
@given(
    cut=st.sampled_from(CUTS),
    events=st.lists(st.tuples(
        st.dates(min_value=date(2026, 7, 1), max_value=date(2026, 9, 30)),
        st.integers(0, 400_000), st.integers(0, 400_000), st.integers(0, 50_000),
    ), min_size=1, max_size=30),
)
def test_every_event_uses_its_own_date_and_request_context(cut, events):
    model, boundary, before, after = cut
    actual = expected = 0.0
    for day, fresh, cached, output in events:
        vector = [fresh, 0, 0, cached, output]
        actual += cost_usd(model, vector, day, fresh + cached)
        rates = before if day.isoformat() < boundary else after
        multipliers = (2, 2, 1.5) if fresh + cached > 272_000 else (1, 1, 1)
        expected += sum(n * r * m for n, r, m in
                        zip((fresh, cached, output), rates, multipliers)) / 1e6
    assert actual == pytest.approx(expected)


def test_build_keeps_event_costs_and_uncertainty_without_blocking():
    class Usage(dict):
        pass

    daily = Usage({
        "2026-08-21": {"human": {"codex": {
            "gpt-5.6-sol": [400_000, 0, 0, 200_000, 20_000],
        }}, "automated": {}},
    })
    # One long and one short request; aggregating first would choose the
    # wrong tier for the second request.
    event_cost = sum([
        cost_usd("gpt-5.6-sol", [300_000, 0, 0, 100_000, 10_000], "2026-08-21", 400_000),
        cost_usd("gpt-5.6-sol", [100_000, 0, 0, 100_000, 10_000], "2026-08-21", 200_000),
    ])
    daily.codex_costs = {"2026-08-21": {"human": {"gpt-5.6-sol": event_cost}}}
    daily.accounting = {"codex": {
        "unresolvedFiles": 1, "unresolvedTokens": 17, "legacyCacheOnlyTokens": 19,
    }}
    out = build_usage.build(daily, {}, {}, {})
    row = next(row for row in out["daily"] if row["date"] == "2026-08-21")
    assert row["human"]["codex"]["cost"] == pytest.approx(event_cost)
    assert out["byModel"][0]["human"]["cost"] == pytest.approx(event_cost)
    assert out["accounting"] == daily.accounting


def test_daily_fallback_uses_historical_date_without_inventing_context_size():
    daily = {
        "2026-08-20": {"human": {"codex": {"gpt-5.6-sol": [1_000_000, 0, 0, 0, 0]}},
                       "automated": {}},
        "2026-08-21": {"human": {"codex": {"gpt-5.6-sol": [1_000_000, 0, 0, 0, 0]}},
                       "automated": {}},
    }
    out = build_usage.build(daily, {}, {}, {})
    rows = {row["date"]: row for row in out["daily"]}
    assert rows["2026-08-20"]["human"]["codex"]["cost"] == 5
    assert rows["2026-08-21"]["human"]["codex"]["cost"] == 4


def test_scanner_to_build_prices_each_native_request(tmp_path):
    path = tmp_path / "rollout-pricing.jsonl"
    lines = [
        {"type": "session_meta", "payload": {"id": "pricing", "source": "vscode", "originator": "Codex Desktop"}},
        {"type": "turn_context", "payload": {"model": "gpt-5.6-sol"}},
    ]
    # One session crosses the price-cut boundary. Only the first request
    # is long; its cumulative counter cannot make later requests long.
    inputs = outputs = 0
    for ts, inp, out in [
        ("2026-08-20T23:59:59Z", 300_000, 10_000),
        ("2026-08-21T00:00:01Z", 100_000, 10_000),
    ]:
        inputs += inp
        outputs += out
        def usage(i, o):
            return {"input_tokens": i, "cached_input_tokens": 0, "output_tokens": o}
        lines.append({"timestamp": ts, "type": "event_msg", "payload": {
            "type": "token_count", "info": {
                "total_token_usage": usage(inputs, outputs),
                "last_token_usage": usage(inp, out),
            },
        }})
    path.write_text("\n".join(map(json.dumps, lines)) + "\n")
    daily = DailyUsage()
    aggregate_codex({str(path): scan_codex_file(str(path))}, daily, {})
    out = build_usage.build(daily, {}, {}, {})
    rows = {row["date"]: row for row in out["daily"]}
    assert rows["2026-08-20"]["human"]["codex"]["cost"] == 3.45
    assert rows["2026-08-21"]["human"]["codex"]["cost"] == .6


@settings(max_examples=80, deadline=None)
@given(
    cut=st.sampled_from(CHANGES),
    requests=st.lists(st.tuples(
        st.integers(-2, 2),
        st.integers(0, 400_000),
        st.integers(0, 400_000),
        st.integers(1, 50_000),
    ), min_size=1, max_size=20),
)
def test_scanned_events_keep_date_and_context_rates_through_aggregation(cut, requests):
    """Request pricing survives scanner/cache representation and daily totals."""
    model, boundary, before, after = cut
    records = [
        {"type": "session_meta", "payload": {"id": "priced", "source": "cli", "originator": "Codex Desktop"}},
        {"type": "turn_context", "payload": {"model": model}},
    ]
    total = [0, 0, 0]
    expected_costs = defaultdict(float)
    expected_tokens = defaultdict(int)
    for index, (offset, fresh, cached, output) in enumerate(sorted(requests)):
        day = date.fromisoformat(boundary) + timedelta(days=offset)
        ts = datetime.combine(day, datetime.min.time(), tzinfo=timezone.utc)
        ts += timedelta(seconds=index)
        request = [fresh + cached, cached, output]
        total = [old + new for old, new in zip(total, request)]
        fields = ("input_tokens", "cached_input_tokens", "output_tokens")
        records.append({"timestamp": ts.isoformat(), "type": "event_msg", "payload": {
            "type": "token_count", "info": {
                "total_token_usage": dict(zip(fields, total)),
                "last_token_usage": dict(zip(fields, request)),
            },
        }})
        rates = before if offset < 0 else after
        multipliers = (2, 2, 1.5) if fresh + cached > 272_000 else (1, 1, 1)
        expected_costs[day.isoformat()] += sum(
            count * rate * multiplier for count, rate, multiplier in
            zip((fresh, cached, output), rates, multipliers)
        ) / 1e6
        expected_tokens[day.isoformat()] += fresh + cached + output
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "rollout-priced.jsonl"
        path.write_text("\n".join(map(json.dumps, records)) + "\n")
        daily = DailyUsage()
        # Exercise JSON round-trip as well: request sizes must survive caching.
        result = json.loads(json.dumps(scan_codex_file(str(path))))
        aggregate_codex({str(path): result}, daily, {})
    published = build_usage.build(daily, {}, {}, {})
    for row in published["daily"]:
        cell = row["human"]["codex"]
        assert cell["tokens"] == expected_tokens[row["date"]]
        assert cell["cost"] == pytest.approx(round(expected_costs[row["date"]], 2))


def test_missing_request_size_uses_base_rate_and_discloses_uncertainty(tmp_path):
    path = tmp_path / "rollout-missing-last.jsonl"
    records = [
        {"type": "session_meta", "payload": {"id": "missing-last", "source": "cli", "originator": "Codex Desktop"}},
        {"type": "turn_context", "payload": {"model": "gpt-6-sol"}},
        {"timestamp": "2026-09-28T00:00:00Z", "type": "event_msg", "payload": {
            "type": "token_count", "info": {"total_token_usage": {
                "input_tokens": 1_000_000, "cached_input_tokens": 0,
                "output_tokens": 10_000,
            }},
        }},
    ]
    path.write_text("\n".join(map(json.dumps, records)) + "\n")
    daily = DailyUsage()
    aggregate_codex({str(path): scan_codex_file(str(path))}, daily, {})
    published = build_usage.build(daily, {}, {}, {})
    assert published["daily"][0]["human"]["codex"]["cost"] == 2.1
    assert published["accounting"]["codex"]["unresolvedFiles"] == 1
    assert published["accounting"]["codex"]["unresolvedTokens"] == 1_010_000


@pytest.mark.parametrize("model,expected", [
    ("gpt-5.4", (.38, .685005, .04)),
    ("gpt-5.5", (.76, 1.37001, .08)),
])
def test_matches_ccusage_20_0_24_request_context_probe(model, expected):
    # What ccusage 20.0.24 reported, in dollars, for three requests in one
    # made-up session file: exactly 272,000 input tokens (200,000 of them
    # cached) with 10,000 output tokens, the same with one input token more,
    # and 10,000 input with 1,000 output. Only the second is over the limit;
    # the third is back at the base rates although it shares the session.
    requests = [(272_000, 200_000, 10_000), (272_001, 200_000, 10_000), (10_000, 0, 1_000)]
    observed = [cost_usd(model, [inp - cached, 0, 0, cached, out], "2026-09-20", inp)
                for inp, cached, out in requests]
    assert observed == pytest.approx(expected)


def test_pricing_metadata_preserves_initial_rates_and_utc_as_of(monkeypatch):
    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            assert tz == timezone.utc
            return cls(2026, 8, 21, tzinfo=tz)

    monkeypatch.setattr(build_usage, "datetime", FrozenDatetime)
    daily = {"2026-08-20": {"human": {"codex": {"gpt-5.6-sol": [100, 0, 0, 0, 1]}},
                             "automated": {}}}
    pricing = build_usage.build(daily, {}, {}, {})["pricing"]
    assert pricing["modelsAsOf"] == "2026-08-21"
    sol = next(row for row in pricing["models"] if row["tier"] == "gpt-5.6-sol")
    assert (sol["input"], sol["cached"], sol["output"]) == (4, .4, 20)
    assert pricing["initialRates"]["gpt-5.6-sol"] == {"input": 5, "cached": .5, "output": 30}
    assert pricing["rateChanges"]["gpt-5.6-sol"] == [
        ("2026-08-21", {"input": 4, "cached": .4, "output": 20}),
        ("2026-11-30", {"input": 5, "cached": .5, "output": 30}),
    ]
