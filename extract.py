"""Token-usage extraction from raw Claude Code + Codex session JSONL.

This is the measurement core behind usage.json. Design goals, in order:
1. Bill-faithful token counts (what the API would have charged).
2. Usage dated to when it happened (per-event timestamps, UTC).
3. Durable history (scan cache retains results after source files rotate).

Codex accounting
----------------
Codex rollout files carry cumulative ``total_token_usage`` counters in
``token_count`` events. Three accounting traps:

* Inherited history. A fork, a spawned child or a reverted thread goes on
  from an earlier counter, and its file may repeat the earlier lines under
  new timestamps. None of that may count twice. What a file inherited is
  read from the best evidence it offers, in this order:

  1. ``subagent_history_start_ordinal``: Codex names the child's first own
     line.
  2. ``history_base``: nothing is copied; Codex names the earlier file and
     the first line not inherited. The last counter before it is the
     starting point.
  3. Turn dates. A turn cannot start before its thread exists, and copied
     ``task_started`` lines keep their ``started_at``. If a file declares a
     parent and holds lines only another thread can have written (its
     metadata, or a turn from before this thread was created), everything
     before this thread's first own turn is inherited. Turns written
     before Codex 0.119 have no date; then the direct parent decides (4).
  4. The parent's counters: a leading run that equals a run in an
     available parent's file, totals and last requests alike.
  5. Otherwise the first own total minus its last request.

  A parent reference alone removes nothing: a child that copied nothing
  counts from zero. Bursts of lines in one second prove nothing either.
  Usage these rules cannot place is still published, and reported as
  unresolved. Resume continues in the same file; a repeated total adds
  nothing.
* Counter resets: an explicit all-zero ``total_token_usage`` vector ends
  the current billing epoch; later counters accrue again from zero and
  the epochs are summed. Partial downward wobbles inside an epoch still
  clamp to zero (componentwise-max baseline per epoch), so telemetry
  noise cannot double-count.
* Rate-limit-only ``token_count`` heartbeats (no usage components) are
  ignored entirely, so they can neither reset an epoch nor contribute.

Claude accounting
-----------------
Assistant events carry per-request ``usage``. One API request can emit
several records sharing (message.id, requestId): stream snapshots inside
subagent transcripts (the first is the message_start placeholder with
output_tokens~1; the last carries the billed totals), verbatim copies
in resumed-session files, and occasional truncated copies. Dedup is
therefore global by (message.id, requestId), keeping the most complete
record (largest token total) — bill-faithful for streams, a no-op for
verbatim copies, and independent of file order. cache_creation is
captured, split 5m/1h when the breakdown is present (they bill
differently).

Both scanners cache per-file results keyed by (size, mtime, algo version)
in SQLite. Files that later disappear (Claude Code rotates transcripts
after ~30 days; codex sessions get archived) keep contributing from the
cache.
"""

from __future__ import annotations

import glob
import json
import os
import re
import sqlite3
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from datetime import date, datetime, timezone
from pathlib import Path

HOME = Path.home()
TRACKER_DIR = Path(__file__).resolve().parent
CACHE_DB = TRACKER_DIR / "scan-cache.sqlite"
LOGPILE_DB = HOME / "logpile" / "logpile.db"
SEED_PATH = TRACKER_DIR / "claude_history_seed.json"

CODEX_ROOTS = [
    home_dir / sub
    for home_dir in (
        HOME / ".codex",
        HOME / ".codex-2",
        HOME / ".codex-3",
        HOME / ".codex-4",
    )
    for sub in ("sessions", "archived_sessions")
] + [Path(p) for p in glob.glob(str(HOME / ".openclaw/agents/*/agent/codex-home/sessions"))]


def _lane_session_roots(lanes):
    """Session folders below each ``codex-*`` lane home.

    Subfleet moved lane homes out of ~/.codex-N. They are direct homes or
    nested ones (codex-N/.codex/sessions). Session trees are not searched for
    more roots; stem dedup handles sessions that moved between homes.
    """
    roots = []
    for lane in sorted(lanes.glob("codex-*")):
        for dirpath, dirnames, _files in os.walk(lane):
            for sub in ("sessions", "archived_sessions"):
                if sub in dirnames:
                    roots.append(Path(dirpath) / sub)
                    dirnames.remove(sub)
            dirnames[:] = [d for d in dirnames if d not in {
                "node_modules", ".git", "plugins", "skills", "logs", "tmp",
            }]
    return roots


CODEX_ROOTS += _lane_session_roots(HOME / ".subfleet/lanes")

CLAUDE_ROOT = HOME / ".claude" / "projects"

# Token vectors are [fresh_input, cache_write_5m, cache_write_1h, cache_read, output]
N_FIELDS = 5

# Bump when a scanner's accounting rules change: cached results carrying a
# different algo version are rescanned (files still on disk) or served
# as-is (rotated files — best available).
CODEX_SCAN_ALGO = 4  # v3: parent streams, request pricing; v4: own-turn start, history_base
CLAUDE_SCAN_ALGO = 2  # v2: fast-mode requests scanned as "<model>-fast"

HUMAN_ORIGINS = {"human_direct", "human_delegated"}


# ─────────────────────────────────────────────────────────
# Pricing — public API list prices, $ per 1M tokens.
# Anthropic rows: platform.claude.com/docs/en/about-claude/pricing
# (model pricing table, read 2026-09-29). Claude 4.6+ bill the full 1M
# context at these rates (no long-context premium). cache_read is the
# cache-hit rate — 0.1x input, except 0.05x on Opus 5.5 and 0.025x on
# Fable 5.1; cw5m/cw1h are prompt-cache write rates (1.25x / 2x input).
# OpenAI rows: developers.openai.com/api/docs/pricing, each model's own
# page under /api/docs/models, and /api/docs/changelog (read 2026-12-23).
# PRICING retains launch rates for undated callers; OPENAI_RATE_CHANGES
# supplies later standard rates at UTC start of day. OpenAI bills cache
# writes at 1.25x input from GPT-5.6 on. Codex logs them only since 0.146,
# as cache_write_input_tokens inside input_tokens; the scanner does not
# read that field, so those tokens are priced as plain input.
#
# Keys are model tiers. resolve_price() matches a key only when the rest
# of the id is a date stamp or a Codex product variant, never a version
# component, so every new model generation needs its own row here: an
# unknown generation resolves to "unpriced" and the build reports it,
# instead of silently borrowing an older generation's price. (Until
# 2026-09-28, prefix matching priced claude-opus-5 and claude-opus-5-5 as
# legacy Opus 4.1 and claude-fable-5-1 cache reads as Fable 5 — about
# $270k of phantom September cost.)
# ─────────────────────────────────────────────────────────
PRICING = {
    # Anthropic
    "claude-fable-5-1": {"input": 10.0, "cached": 0.25, "output": 50.0, "cw5m": 12.50, "cw1h": 20.0, "source": "Anthropic list"},
    "claude-fable-5":   {"input": 10.0, "cached": 1.00, "output": 50.0, "cw5m": 12.50, "cw1h": 20.0, "source": "Anthropic list"},
    "claude-opus-5-5":  {"input": 4.0,  "cached": 0.20, "output": 20.0, "cw5m": 5.00,  "cw1h": 8.0,  "source": "Anthropic list"},
    "claude-opus-5":    {"input": 5.0,  "cached": 0.50, "output": 25.0, "cw5m": 6.25,  "cw1h": 10.0, "source": "Anthropic list"},
    "claude-opus-4-8":  {"input": 5.0,  "cached": 0.50, "output": 25.0, "cw5m": 6.25,  "cw1h": 10.0, "source": "Anthropic list"},
    # Fast mode (usage.speed == "fast"; scan_claude_file appends "-fast"):
    # 2x input/output, with the model's cache multipliers on top.
    "claude-opus-5-5-fast": {"input": 8.0,  "cached": 0.40, "output": 40.0, "cw5m": 10.0,  "cw1h": 16.0, "source": "Anthropic list (fast mode)"},
    "claude-opus-5-fast":   {"input": 10.0, "cached": 1.00, "output": 50.0, "cw5m": 12.50, "cw1h": 20.0, "source": "Anthropic list (fast mode)"},
    "claude-opus-4-8-fast": {"input": 10.0, "cached": 1.00, "output": 50.0, "cw5m": 12.50, "cw1h": 20.0, "source": "Anthropic list (fast mode)"},
    # Opus 4.6 accepts speed="fast" but runs and bills at standard rates.
    "claude-opus-4-6-fast": {"input": 5.0,  "cached": 0.50, "output": 25.0, "cw5m": 6.25,  "cw1h": 10.0, "source": "Anthropic list (4.6 fast bills standard)"},
    "claude-opus-4-7":  {"input": 5.0,  "cached": 0.50, "output": 25.0, "cw5m": 6.25,  "cw1h": 10.0, "source": "Anthropic list"},
    "claude-opus-4-6":  {"input": 5.0,  "cached": 0.50, "output": 25.0, "cw5m": 6.25,  "cw1h": 10.0, "source": "Anthropic list"},
    "claude-opus-4-5":  {"input": 5.0,  "cached": 0.50, "output": 25.0, "cw5m": 6.25,  "cw1h": 10.0, "source": "Anthropic list"},
    "claude-opus-4-1":  {"input": 15.0, "cached": 1.50, "output": 75.0, "cw5m": 18.75, "cw1h": 30.0, "source": "Anthropic list"},
    "claude-opus-4":    {"input": 15.0, "cached": 1.50, "output": 75.0, "cw5m": 18.75, "cw1h": 30.0, "source": "Anthropic list"},
    "claude-sonnet-5-5": {"input": 2.0, "cached": 0.20, "output": 10.0, "cw5m": 2.50,  "cw1h": 4.0,  "source": "Anthropic list"},
    "claude-sonnet-5":  {"input": 2.0,  "cached": 0.20, "output": 10.0, "cw5m": 2.50,  "cw1h": 4.0,  "source": "Anthropic list"},
    "claude-sonnet-4-6": {"input": 3.0, "cached": 0.30, "output": 15.0, "cw5m": 3.75,  "cw1h": 6.0,  "source": "Anthropic list"},
    "claude-sonnet-4-5": {"input": 3.0, "cached": 0.30, "output": 15.0, "cw5m": 3.75,  "cw1h": 6.0,  "source": "Anthropic list"},
    "claude-sonnet-4":  {"input": 3.0,  "cached": 0.30, "output": 15.0, "cw5m": 3.75,  "cw1h": 6.0,  "source": "Anthropic list"},
    "claude-haiku-4-5": {"input": 1.0,  "cached": 0.10, "output": 5.0,  "cw5m": 1.25,  "cw1h": 2.0,  "source": "Anthropic list"},
    # OpenAI
    "gpt-6-astra":     {"input": 10.0, "cached": 1.00, "output": 50.0, "source": "OpenAI list"},
    "gpt-6-sol":       {"input": 2.0,  "cached": 0.20, "output": 10.0, "source": "OpenAI list"},
    "gpt-6-luna":      {"input": 0.1,  "cached": 0.01, "output": 0.5,  "source": "OpenAI list"},
    "gpt-5.6-sol":     {"input": 5.0,  "cached": 0.50, "output": 30.0, "source": "OpenAI list"},
    "gpt-5.6-terra":   {"input": 2.5,  "cached": 0.25, "output": 15.0, "source": "OpenAI list"},
    "gpt-5.6-luna":    {"input": 1.0,  "cached": 0.10, "output": 6.0,  "source": "OpenAI list"},
    "gpt-5.6":         {"input": 5.0,  "cached": 0.50, "output": 30.0, "source": "OpenAI list"},
    "gpt-5.5":         {"input": 5.0,  "cached": 0.50, "output": 30.0, "source": "OpenAI list"},
    "gpt-5.4-mini":    {"input": 0.75, "cached": 0.075, "output": 4.5, "source": "OpenAI list"},
    "gpt-5.4":         {"input": 2.5,  "cached": 0.25, "output": 15.0, "source": "OpenAI list"},
    "gpt-5.3":         {"input": 1.75, "cached": 0.175, "output": 14.0, "source": "OpenAI list (codex rate)"},
    "gpt-5.2":         {"input": 1.75, "cached": 0.175, "output": 14.0, "source": "OpenAI list (codex rate)"},
    "gpt-5.1":         {"input": 1.25, "cached": 0.125, "output": 10.0, "source": "OpenAI list"},
    "gpt-5":           {"input": 1.25, "cached": 0.125, "output": 10.0, "source": "OpenAI list"},
    "gpt-4.1":         {"input": 2.0,  "cached": 0.50, "output": 8.0,  "source": "OpenAI list"},
    "o3":              {"input": 2.0,  "cached": 0.50, "output": 8.0,  "source": "OpenAI list"},
    "o4-mini":         {"input": 1.1,  "cached": 0.275, "output": 4.4, "source": "OpenAI list"},
    "codex-mini":      {"input": 1.5,  "cached": 0.375, "output": 6.0, "source": "OpenAI list"},
}

_UNPRICED = {"input": 0.0, "cached": 0.0, "output": 0.0, "source": "unpriced"}

# Date-only announcements take effect at 00:00 UTC by convention. The
# gpt-5.6 alias is explicitly documented as routing to gpt-5.6-sol.
#
# Sol's August cut was promotional, "at least through November 21" in the
# changelog. The model page lists $5/$0.50/$30 again. No changelog entry
# dates the return; OpenAI's email to API customers put it at November 30
# (runtimewire.com/article/gpt-5-6-sol-promo-pricing-november-30-customer-email).
_GPT_5_6_SOL_CHANGES = [
    ("2026-08-21", {"input": 4.0, "cached": 0.40, "output": 20.0}),
    ("2026-11-30", {"input": 5.0, "cached": 0.50, "output": 30.0}),
]
OPENAI_RATE_CHANGES = {
    "gpt-5.6-sol": _GPT_5_6_SOL_CHANGES,
    "gpt-5.6": _GPT_5_6_SOL_CHANGES,
    "gpt-5.6-terra": [("2026-07-30", {"input": 2.0, "cached": 0.20, "output": 12.0})],
    "gpt-5.6-luna": [("2026-07-30", {"input": 0.2, "cached": 0.02, "output": 1.2})],
}

LONG_CONTEXT_INPUT_THRESHOLD = 272_000
_LONG_CONTEXT_TIERS = {
    "gpt-5.4", "gpt-5.5", "gpt-5.6", "gpt-5.6-sol", "gpt-5.6-terra",
    "gpt-5.6-luna", "gpt-6-astra", "gpt-6-sol", "gpt-6-luna",
}

# What may follow a tier key without changing the price: a provider date
# stamp (claude-haiku-4-5-20251001, gpt-5.4-2026-03-05) and/or a Codex
# product variant billed at its base model's rates (gpt-5.2-codex,
# gpt-5.1-codex-max, gpt-5.3-codex-spark). Anything else is a different
# model: above all a version component, as in claude-opus-5 + "-5", but
# also cheaper variants such as -codex-mini and -mini, and "-fast".
_TIER_SUFFIX = re.compile(
    r"(?:-\d{8}|-\d{4}-\d{2}-\d{2})?(?:-(?:codex(?:-max|-spark)?|latest))?"
)


def _pricing_day(usage_date: str | date | datetime | None) -> str | None:
    """Normalize a timestamp to UTC; missing/invalid dates use initial rates."""
    if usage_date is None:
        return None
    if isinstance(usage_date, datetime):
        ts = usage_date
    elif isinstance(usage_date, date):
        return usage_date.isoformat()
    else:
        try:
            ts = datetime.fromisoformat(usage_date.replace("Z", "+00:00"))
        except (ValueError, AttributeError):
            # A damaged rollout timestamp cannot stop the refresh job.
            return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(timezone.utc).date().isoformat()


def resolve_price(
    model: str,
    usage_date: str | date | datetime | None = None,
    request_input_tokens: int | None = None,
) -> dict:
    """Most specific PRICING tier whose key is the id up to a tier suffix.

    Unknown ids — including a new version of a known family — return the
    "unpriced" sentinel rather than a neighbouring tier's rates. An event
    date selects historical OpenAI rates; omitting it preserves launch
    rates for old callers. Long-context eligibility uses one request's
    total input (including cache hits), never a daily/cumulative sum.

    OpenAI's price page applies the long-context rates request by request.
    The GPT-5.4 and GPT-5.5 model pages still say "for the full session";
    the price page, which lists both models, is followed here.
    """
    m = (model or "").lower()
    best = None
    for tier in PRICING:
        if (
            m.startswith(tier)
            and _TIER_SUFFIX.fullmatch(m[len(tier):])
            and (best is None or len(tier) > len(best))
        ):
            best = tier
    if best:
        rates = PRICING[best]
        day = _pricing_day(usage_date)
        if day:
            for effective_from, changed_rates in OPENAI_RATE_CHANGES.get(best, []):
                if day >= effective_from:
                    rates = {**rates, **changed_rates}
        if (
            best in _LONG_CONTEXT_TIERS
            and request_input_tokens is not None
            and request_input_tokens > LONG_CONTEXT_INPUT_THRESHOLD
        ):
            rates = {
                **rates,
                "input": rates["input"] * 2,
                "cached": rates["cached"] * 2,
                "output": rates["output"] * 1.5,
            }
        return rates
    return _UNPRICED


def cost_usd(
    model: str,
    v: list[int],
    usage_date: str | date | datetime | None = None,
    request_input_tokens: int | None = None,
) -> float:
    """Price a vector, optionally at its event date and request context size."""
    r = resolve_price(model, usage_date, request_input_tokens)
    return (
        v[0] * r["input"]
        + v[1] * r.get("cw5m", 0.0)
        + v[2] * r.get("cw1h", 0.0)
        + v[3] * r["cached"]
        + v[4] * r["output"]
    ) / 1_000_000


def _fallback_codex_model(first_day: str) -> str:
    """Model guess for rollout files with no turn_context (rare)."""
    if first_day >= "2026-07-01":
        return "gpt-5.6-sol"
    if first_day >= "2026-04-23":
        return "gpt-5.5"
    if first_day >= "2026-03-01":
        return "gpt-5.4"
    return "gpt-5"


# ─────────────────────────────────────────────────────────
# Codex scanner
# ─────────────────────────────────────────────────────────
def _id_str(value) -> str | None:
    """Codex ids appear as strings (occasionally ints); normalize or None."""
    if isinstance(value, (str, int)) and str(value):
        return str(value)
    return None


def _int_or_none(value) -> int | None:
    return value if isinstance(value, int) else None


def _epoch_second(ts) -> int | None:
    """ISO-8601 timestamp -> UTC epoch second (naive values assumed UTC)."""
    if not isinstance(ts, str) or not ts.strip():
        return None
    value = ts.strip()
    if value.endswith(("Z", "z")):
        value = value[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp())


def _started_at_second(value) -> int | None:
    """task_started.started_at -> epoch second (tolerates milliseconds)."""
    try:
        started = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if abs(started) >= 100_000_000_000:
        started /= 1000
    try:
        return int(started)
    except (ValueError, OverflowError):
        return None


def _codex_components(totals) -> tuple[int, int, int] | None:
    """(input, cached, output) from a total_token_usage dict.

    Returns None when no usage component key is present at all —
    rate-limit-only heartbeats must not touch accounting state.
    """
    if not isinstance(totals, dict):
        return None
    if not any(
        k in totals
        for k in (
            "input_tokens",
            "cached_input_tokens",
            "output_tokens",
            "reasoning_output_tokens",
        )
    ):
        return None
    return (
        int(totals.get("input_tokens", 0) or 0),
        int(totals.get("cached_input_tokens", 0) or 0),
        int(totals.get("output_tokens", 0) or 0),
    )


def _is_explicit_reset(totals: dict) -> bool:
    """True for an explicit all-zero cumulative vector (billing-epoch reset).

    Every billed component must be present and zero (reasoning too, when
    given). Partial dips are telemetry wobbles and merely clamp.
    """
    required = ("input_tokens", "cached_input_tokens", "output_tokens")
    if not all(k in totals for k in required):
        return False
    try:
        return all(
            int(totals.get(k, 0) or 0) == 0
            for k in (*required, "reasoning_output_tokens")
        )
    except (TypeError, ValueError):
        return False


def _codex_parent_ids(payload):
    """Parent references occur on leaf metadata and copied metadata alike."""
    refs = [_id_str(payload.get("forked_from_id"))]
    source = payload.get("source")
    if isinstance(source, dict):
        subagent = source.get("subagent")
        spawn = subagent.get("thread_spawn") if isinstance(subagent, dict) else None
        if isinstance(spawn, dict):
            refs.append(_id_str(spawn.get("parent_thread_id")))
    return [ref for ref in refs if ref is not None]


def _utc_day(ts):
    second = _epoch_second(ts)
    if second is not None:
        return datetime.fromtimestamp(second, timezone.utc).date().isoformat()
    # Preserve a usable date from incomplete telemetry, but never pass an
    # invalid calendar date to build(). The scanner reports the uncertainty.
    try:
        return date.fromisoformat(ts[:10]).isoformat() if isinstance(ts, str) else ""
    except ValueError:
        return ""


def _codex_vector(comp):
    inp, cached, out = comp
    return [max(0, inp - cached), 0, 0, cached, out]


def _codex_signature(event):
    # Cumulative AND last components are preserved when history is copied.
    # Using cumulative counters avoids ccusage's false match when two fresh
    # requests merely have identical per-request usage.
    return (tuple(event[2]), tuple(event[3]) if event[3] is not None else None,
            event[4])


def _codex_own_start(starts, created_at):
    """(line of the first own turn or None, saw copied starts, saw undated starts).

    A turn cannot start before its thread exists. Copied ``task_started``
    lines keep their original ``started_at``, so a start from before this
    thread was created is inherited, and the first one from after it is the
    thread's own. Line timestamps are not used while the creation time is
    known: copies are stamped again when written, and a live start is
    stamped when it is flushed, which can fall in a later second. Codex
    before 0.119 wrote no ``started_at``; those starts stay undated.
    """
    created = _epoch_second(created_at)
    copied = undated = False
    for line, started, written in starts:
        if started is None:
            undated = True
        elif (started == written) if created is None else (started >= created):
            return line, copied, undated
        else:
            copied = True
    return None, copied, undated


def _codex_file_id(stem, session_id):
    """Id of one rollout file: its thread's id, except after a revert.

    ``thread/revert`` keeps the thread id and continues in a new file named
    rollout-<time>-<thread id>_<file id>.
    """
    _before, reverted, file_id = stem.partition(f"{session_id}_")
    return file_id if reverted else session_id


def _codex_base_total(result, by_file):
    """Counter value this file took over at its ``history_base``, if known.

    Paginated forks and reverts copy nothing. They name an earlier file and
    the first line of it they do not inherit, and continue from the last
    counter before that line. If that file has none there, its own
    ``history_base`` leads further back, and a thread that continued nothing
    started from zero.
    """
    base = result.get("meta", {}).get("history_base")
    seen = set()
    while base and tuple(base) not in seen:
        seen.add(tuple(base))
        file_id, end = base
        source = by_file.get(file_id)
        if source is None:
            return None
        for event in reversed(source.get("token_stream", [])):
            number = event[9] if len(event) > 9 else None
            if number is None:
                return None
            if number < end:
                return event[2]
        base = source.get("meta", {}).get("history_base")
        if not base:
            return [0, 0, 0]
    return None


def _codex_parent_prefix(stream, parents, created_at):
    """Length of child's copied prefix matched within an available parent.

    A fork may contain only the parent's last N turns, so its leading
    stream can align inside the parent stream. Native task boundaries
    stop matching, even when a no-fork child's usage happens to coincide.
    Parent indexes are shared across children during aggregation.
    """
    if not stream or stream[0][6]:
        return 0
    first = _codex_signature(stream[0])
    best = 0
    cutoff = _epoch_second(created_at)
    for parent in parents:
        parent_stream = parent.get("token_stream", [])
        index = parent.get("_signature_index")
        if index is None:
            index = defaultdict(list)
            for i, event in enumerate(parent_stream):
                index[_codex_signature(event)].append(i)
            parent["_signature_index"] = index
        for start in index.get(first, []):
            matched = 0
            for offset, child_event in enumerate(stream):
                if start + offset >= len(parent_stream):
                    break
                parent_event = parent_stream[start + offset]
                parent_time = _epoch_second(parent_event[0])
                if (child_event[6]
                    or (cutoff is not None and parent_time is not None
                        and parent_time > cutoff)
                    or _codex_signature(child_event) != _codex_signature(parent_event)):
                    break
                matched += 1
            best = max(best, matched)
    return best


def _reconcile_codex_result(result, parents=(), base_total=None):
    """Derive native requests from immutable, content-free per-file counters.

    Parent reconciliation deliberately happens after cache loading. A new
    or relocated parent therefore changes the result without invalidating
    its children's size/mtime cache entries. ``base_total`` is the counter
    at this file's ``history_base``, when that file is available.
    """
    stream = result.get("token_stream", [])
    meta = result.get("meta", {})
    missing_parents = set(meta.get("parent_ids", ())) - {
        parent.get("meta", {}).get("session_id") for parent in parents
    }
    created_at = _epoch_second(meta.get("created_at"))
    prefix = _codex_parent_prefix(stream, parents, meta.get("created_at"))
    # With no structural/native boundary, a fresh no-fork child's first
    # request can coincidentally equal the parent's first request. These
    # records cannot establish which interpretation is right. Apply the
    # requested prefix exclusion, but disclose its full token uncertainty.
    ambiguous_prefix = bool(
        prefix and stream[0][3] is not None
        and tuple(stream[0][2]) == tuple(stream[0][3])
        and not any(event[5] or event[6] for event in stream)
    )
    # Turns without a start time cannot be placed: part of what looks copied
    # may be this thread's own. The direct parent's counters settle that, even
    # by matching nothing. Without them it stays inherited and is disclosed.
    undated = bool(meta.get("undated_turns"))
    parent_known = any(parent.get("meta", {}).get("session_id") == meta.get("parent_id")
                       for parent in parents)
    baseline = [0, 0, 0]
    # A thread that continues nothing counts from zero.
    known_baseline = not (meta.get("parent_ids") or meta.get("history_base"))
    daily = defaultdict(lambda: defaultdict(lambda: [0] * N_FIELDS))
    native = []
    reasons = set()
    unresolved = 0
    removed_prefix = 0
    removed_baseline = 0
    if ambiguous_prefix:
        reasons.add("ambiguous_parent_prefix")
    for i, event in enumerate(stream):
        ts, model, total, last, reset, structural, native_task = event[:7]
        inherited = i < prefix or (structural and not (undated and parent_known))
        if reset:
            # A reset proves the next epoch starts at zero. Its first observed
            # total can contain several requests; subtracting total-last would
            # discard real post-reset work.
            baseline = [0, 0, 0]
            known_baseline = True
            continue
        delta = [max(0, t - b) for t, b in zip(total, baseline)]
        uncertain = False
        observed_tokens = sum(_codex_vector(delta))
        if inherited:
            removed_prefix += observed_tokens
            if ambiguous_prefix and i < prefix:
                unresolved += observed_tokens
            elif undated and not parent_known:
                unresolved += observed_tokens
                reasons.add("undated_turn_start")
            known_baseline = True
        elif any(delta):
            if not known_baseline:
                # First own counter of a thread that copied no counters: it
                # stands at H + r for an inherited H and own work r.
                known_baseline = True
                inherited_baseline = None
                if base_total is not None and all(b <= t for b, t in zip(base_total, total)):
                    inherited_baseline = list(base_total)
                elif last is not None:
                    inherited_baseline = [max(0, t - l) for t, l in zip(total, last)]
                    if meta.get("history_base") or any(inherited_baseline) and not any(
                        tuple(event[2]) == tuple(inherited_baseline)
                        and (created_at is None or _epoch_second(event[0]) is None
                             or _epoch_second(event[0]) <= created_at)
                        for parent in parents for event in parent.get("token_stream", [])
                    ):
                        uncertain = True
                        reasons.add("unverified_initial_baseline")
                else:
                    uncertain = True
                    reasons.add("missing_first_last_usage")
                if inherited_baseline is not None:
                    # Never let the inherited H enter the billed vector.
                    removed_baseline += sum(_codex_vector(inherited_baseline))
                    baseline = inherited_baseline
                    delta = [t - b for t, b in zip(total, baseline)]
        if any(delta) and not inherited:
            if missing_parents and not native_task:
                # A grandparent can prove only part of a copied prefix.
                # Missing intermediate history remains uncertain until a
                # native task boundary, even when another ancestor matched.
                uncertain = True
                reasons.add("parent_stream_unavailable")
            # Cumulative deltas retain usage when an intermediate snapshot
            # was omitted. The last request's size is still the best known
            # context-tier evidence; report the mismatch instead of failing.
            if last is None:
                uncertain = True
                reasons.add("missing_request_usage")
            elif delta != list(last):
                uncertain = True
                reasons.add("delta_last_mismatch")
            if _epoch_second(ts) is None:
                uncertain = True
                reasons.add("invalid_event_timestamp")
            if uncertain:
                unresolved += observed_tokens
            vector = _codex_vector(delta)
            if any(vector):
                native.append([ts, model, vector, last[0] if last is not None else None])
                bucket = daily[_utc_day(ts)][model]
                for j, value in enumerate(vector):
                    bucket[j] += value
        elif uncertain:
            unresolved += observed_tokens
        baseline = [max(a, b) for a, b in zip(baseline, total)]
    return {
        **{k: v for k, v in result.items() if k != "_signature_index"},
        "daily": {day: dict(models) for day, models in daily.items()},
        "events": native,
        "accounting": {
            "unresolvedTokens": unresolved,
            "unresolvedReasons": sorted(reasons),
            "inheritedPrefixTokens": removed_prefix,
            "inheritedBaselineTokens": removed_baseline,
        },
    }


def scan_codex_file(path: str):
    """Scan metadata and token counters, retaining no prompts or messages.

    ``events`` holds [timestamp, model, vector5, request_input_tokens].
    ``token_stream`` additionally retains cumulative/last components, whether
    the file itself shows a counter to be inherited or own, and its line
    number, so available parents can be reconciled after every file has been
    loaded, independently of file order and home.
    """
    model = first_model = source = originator = session_id = created_at = None
    parent_ids = set()
    ccusage_meta = {}
    forked_from = None
    replay_candidate = False
    parent_id = history_base = own_from = None
    other_meta = []  # lines holding another thread's session_meta
    starts = []  # task_started: (line, started_at, line timestamp)
    events = []
    try:
        with open(path, "r", errors="replace") as f:
            for i, line in enumerate(f):
                if not any(marker in line for marker in (
                    '"token_count"', '"turn_context"', '"task_started"', '"session_meta"',
                )):
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict) or not isinstance(obj.get("payload"), dict):
                    continue
                p = obj["payload"]
                otype = obj.get("type")
                if otype == "session_meta":
                    sid = _id_str(p.get("id"))
                    if session_id is None:
                        session_id = sid
                        created_at = p.get("timestamp") or obj.get("timestamp")
                        parent_id = next(iter(_codex_parent_ids(p)), None)
                        own_from = _int_or_none(p.get("subagent_history_start_ordinal"))
                        base = p.get("history_base")
                        if isinstance(base, dict):
                            history_base = [_id_str(base.get("thread_id")),
                                            _int_or_none(base.get("end_ordinal_exclusive"))]
                            if None in history_base:
                                history_base = None
                            else:
                                own_from = None  # a reference; nothing is copied
                    elif sid is not None and sid != session_id:
                        other_meta.append(i)
                    parent_ids.update(_codex_parent_ids(p))
                    if i == 0:
                        forked_from = _id_str(p.get("forked_from_id"))
                        first_parents = _codex_parent_ids(p)
                        ccusage_meta = {"ccusage_session_id": sid,
                                        "ccusage_parent_id": first_parents[0] if first_parents else None,
                                        "ccusage_timestamp": obj.get("timestamp")}
                    elif i == 1 and forked_from:
                        replay_candidate = sid == forked_from
                    if source is None:
                        src = p.get("source")
                        source = src if isinstance(src, str) else "subagent" if src else None
                        originator = p.get("originator")
                elif otype == "turn_context":
                    m = p.get("model")
                    if m:
                        model = m
                        first_model = first_model or m
                elif otype == "event_msg":
                    if p.get("type") == "token_count":
                        info = p.get("info")
                        if not isinstance(info, dict):
                            continue
                        totals = info.get("total_token_usage")
                        try:
                            comp = _codex_components(totals)
                            last = _codex_components(info.get("last_token_usage"))
                        except (ValueError, TypeError, OverflowError):
                            continue
                        if comp is not None:
                            last_raw = info.get("last_token_usage")
                            if not isinstance(last_raw, dict):
                                last_raw = {}
                            aux = lambda usage: [int(usage.get(k, 0) or 0) for k in
                                                 ("reasoning_output_tokens", "total_tokens")]
                            try:
                                total_aux, last_aux = aux(totals), aux(last_raw)
                            except (ValueError, TypeError, OverflowError):
                                total_aux = last_aux = [0, 0]
                            events.append((i, obj.get("timestamp") or "", model, comp,
                                           last, _is_explicit_reset(totals), total_aux, last_aux,
                                           _int_or_none(obj.get("ordinal"))))
                    elif p.get("type") == "task_started":
                        starts.append((i, _started_at_second(p.get("started_at")),
                                       _epoch_second(obj.get("timestamp"))))
    except OSError:
        return None
    if not events and session_id is None:
        return None
    parent_ids.discard(session_id)
    own_start, copied_start, undated = _codex_own_start(starts, created_at)
    # A declared parent alone does not show that lines were copied: the file
    # must also hold something only another thread can have written.
    if own_start is not None:
        copied = replay_candidate or bool(parent_ids) and (
            copied_start or any(line < own_start for line in other_meta))
    else:
        # Dated copies prove that no own turn has begun. Adjacent metadata is
        # accepted without them: a snapshot still being written.
        copied = replay_candidate or bool(parent_ids) and copied_start and not undated

    def placed(line, ordinal):
        """(inherited, own) for one line; neither when the file cannot tell."""
        if own_from is not None and ordinal is not None:
            return ordinal < own_from, ordinal >= own_from  # Codex says so itself
        return (copied and (own_start is None or line < own_start),
                own_start is not None and line > own_start)

    default_model = first_model or _fallback_codex_model(
        _utc_day(events[0][1]) if events else "")
    result = {
        "token_stream": [
            [ts, mdl or default_model, comp, last, reset, *placed(idx, ordinal),
             total_aux, last_aux, ordinal]
            for idx, ts, mdl, comp, last, reset, total_aux, last_aux, ordinal in events
        ],
        "meta": {"source": source, "originator": originator,
                 "session_id": session_id, "parent_ids": sorted(parent_ids),
                 "parent_id": parent_id, "history_base": history_base,
                 "undated_turns": copied and own_from is None and (
                     undated or (own_start is None and not copied_start)),
                 "created_at": created_at, **ccusage_meta},
    }
    return _reconcile_codex_result(result)


# ─────────────────────────────────────────────────────────
# Claude scanner
# ─────────────────────────────────────────────────────────
def scan_claude_file(path: str):
    """One transcript -> rows [(dedup_key, day, model, [5])].

    Dedup happens at aggregation time (across files), not here.
    """
    rows = []
    try:
        with open(path, "r", errors="replace") as f:
            for i, line in enumerate(f):
                if '"usage"' not in line or '"assistant"' not in line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if obj.get("type") != "assistant":
                    continue
                msg = obj.get("message", {})
                usage = msg.get("usage")
                if not usage:
                    continue
                model = msg.get("model") or "(unknown)"
                if model == "<synthetic>":
                    continue
                if usage.get("speed") == "fast":
                    # Billed at the fast-mode rates, its own PRICING tier.
                    model = f"{model}-fast"
                mid = msg.get("id")
                rid = obj.get("requestId")
                key = f"{mid}:{rid}" if (mid and rid) else (obj.get("uuid") or f"{os.path.basename(path)}:{i}")
                cw_total = int(usage.get("cache_creation_input_tokens", 0) or 0)
                cc = usage.get("cache_creation") or {}
                cw5 = int(cc.get("ephemeral_5m_input_tokens", 0) or 0)
                cw1 = int(cc.get("ephemeral_1h_input_tokens", 0) or 0)
                if cw5 + cw1 == 0:
                    cw5 = cw_total  # no breakdown -> assume 5m
                rows.append((
                    key,
                    (obj.get("timestamp") or "")[:10],
                    model,
                    [
                        int(usage.get("input_tokens", 0) or 0),
                        cw5,
                        cw1,
                        int(usage.get("cache_read_input_tokens", 0) or 0),
                        int(usage.get("output_tokens", 0) or 0),
                    ],
                ))
    except OSError:
        return None
    return {"rows": rows}


# ─────────────────────────────────────────────────────────
# Scan cache — per-file results survive source-file rotation.
# ─────────────────────────────────────────────────────────
def _cache_conn():
    con = sqlite3.connect(str(CACHE_DB))
    con.execute(
        """CREATE TABLE IF NOT EXISTS files (
               path TEXT PRIMARY KEY,
               stem TEXT NOT NULL,
               client TEXT NOT NULL,
               size INTEGER NOT NULL,
               mtime REAL NOT NULL,
               present INTEGER NOT NULL DEFAULT 1,
               result TEXT NOT NULL,
               algo INTEGER NOT NULL DEFAULT 1
           )"""
    )
    if "algo" not in {r[1] for r in con.execute("PRAGMA table_info(files)")}:
        con.execute("ALTER TABLE files ADD COLUMN algo INTEGER NOT NULL DEFAULT 1")
        con.commit()
    con.execute("CREATE INDEX IF NOT EXISTS idx_files_stem ON files(stem)")
    return con


def _list_files(roots):
    out = []
    for root in roots:
        if root.is_dir():
            for dirpath, _dn, filenames in os.walk(root):
                for fn in filenames:
                    if fn.endswith(".jsonl"):
                        out.append(os.path.join(dirpath, fn))
    return out


def _scan_with_cache(con, client, files, scan_fn, workers=8, algo=1):
    """Return {path: result} for all files, using and refreshing the cache.

    A cache row hits only when size, mtime, AND algo version all match, so
    accounting-rule changes rescan every still-present file. Rotated files
    keep serving whatever algo version they were last scanned with (best
    available — their bytes are gone).
    """
    cached = {
        p: (sz, mt, res, a)
        for p, sz, mt, res, a in con.execute(
            "SELECT path, size, mtime, result, algo FROM files WHERE client = ?",
            (client,),
        )
    }
    todo = []
    results = {}
    on_disk = set(files)
    for p in files:
        try:
            st = os.stat(p)
        except OSError:
            continue
        hit = cached.get(p)
        if (
            hit
            and hit[0] == st.st_size
            and abs(hit[1] - st.st_mtime) < 1e-6
            and hit[3] == algo
        ):
            results[p] = json.loads(hit[2])
            results[p]["_cache"] = {"algo": hit[3], "present": True}
        else:
            todo.append((p, st.st_size, st.st_mtime))

    if todo:
        with ProcessPoolExecutor(max_workers=workers) as ex:
            for (p, size, mtime), res in zip(
                todo, ex.map(scan_fn, [t[0] for t in todo], chunksize=16)
            ):
                if res is None:
                    res = {}
                results[p] = res
                con.execute(
                    "INSERT OR REPLACE INTO files "
                    "(path, stem, client, size, mtime, present, result, algo) "
                    "VALUES (?, ?, ?, ?, ?, 1, ?, ?)",
                    (p, Path(p).stem, client, size, mtime, json.dumps(res), algo),
                )
                res["_cache"] = {"algo": algo, "present": True}
        con.commit()

    # Rotated/archived files: keep cached results, marked absent.
    for p, (sz, mt, res, a) in cached.items():
        if p not in on_disk and p not in results:
            results[p] = json.loads(res)
            results[p]["_cache"] = {"algo": a, "present": False}
    con.executemany(
        "UPDATE files SET present = ? WHERE path = ?",
        [(1 if p in on_disk else 0, p) for p in cached],
    )
    con.commit()
    return results


def _dedupe_codex_paths(results):
    """One result per stem, preferring available, complete, current scans.

    Content ranks before home names, so relocating identical rollouts does
    not change accounting. A stable serialized result breaks residual ties.
    A thread without counters is kept: it can still be someone's parent.
    """
    def rank_prefix(path, result):
        cache = result.get("_cache", {})
        present = cache.get("present", os.path.exists(path))
        stream = result.get("token_stream", [])
        return (bool(present), cache.get("algo", CODEX_SCAN_ALGO if stream else 0),
                len(stream))

    def prefer(candidate, current):
        # Moved homes leave many duplicate cache paths. Usually availability
        # or scanner version settles the choice; serializing both complete
        # histories just to compare that first field is needlessly expensive.
        a, b = rank_prefix(*candidate), rank_prefix(*current)
        if a != b:
            return a > b
        a_result, b_result = candidate[1], current[1]
        def token_total(result):
            return sum(sum(v) for models in result.get("daily", {}).values()
                       for v in models.values())
        a, b = token_total(a_result), token_total(b_result)
        if a != b:
            return a > b
        def content(result):
            return json.dumps({k: v for k, v in result.items()
                               if not k.startswith("_")}, sort_keys=True)
        return content(a_result) > content(b_result)

    by_stem = {}
    for path, result in results.items():
        if not (result.get("daily") or result.get("token_stream")
                or result.get("meta", {}).get("session_id")):
            continue
        stem = Path(path).stem
        if stem not in by_stem or prefer((path, result), by_stem[stem]):
            by_stem[stem] = (path, result)
    return by_stem


def reconcile_codex_results(results):
    """Reconcile every child against all available parent streams at once."""
    by_stem = _dedupe_codex_paths(results)
    by_id, by_file = defaultdict(list), {}
    for stem in sorted(by_stem):
        result = by_stem[stem][1]
        if "token_stream" in result:
            sid = result.get("meta", {}).get("session_id")
            if sid:
                by_id[sid].append(result)
                by_file.setdefault(_codex_file_id(stem, sid), result)
    reconciled = {}
    for stem, (path, result) in by_stem.items():
        cache = result.get("_cache", {})
        # Old cache-only rows cannot be repaired from absent source bytes.
        # Keep their published measurements and report them as unverified.
        if result.get("token_stream") and not (
            cache.get("present") is False and cache.get("algo") != CODEX_SCAN_ALGO
        ):
            parents = [p for parent_id in result.get("meta", {}).get("parent_ids", [])
                       for p in by_id.get(parent_id, []) if p is not result]
            result = _reconcile_codex_result(
                result, parents, _codex_base_total(result, by_file))
        reconciled[stem] = (path, result)
    # Indexes are only a runtime acceleration and never enter cache/output.
    for entries in by_id.values():
        for result in entries:
            result.pop("_signature_index", None)
    return reconciled


# ─────────────────────────────────────────────────────────
# Origin classification (human vs automated), via the Logpile ledger.
# ─────────────────────────────────────────────────────────
def connect_logpile_ro():
    """Open logpile.db for reading.

    SQLite cannot open a WAL database with ``mode=ro`` unless the -shm
    sidecar already exists (read-only connections may not build the WAL
    index), i.e. only while some writer holds the db open. Fall back to a
    plain same-user connection used strictly for SELECTs.
    """
    try:
        return sqlite3.connect(f"file:{LOGPILE_DB}?mode=ro", uri=True, timeout=30)
    except sqlite3.OperationalError:
        return sqlite3.connect(str(LOGPILE_DB), timeout=30)


def load_origin_map(cache_con=None):
    """{session_stem: 'human'|'automated'} from logpile.db.

    The ledger may be locked by a concurrent `logpile sync`; retry briefly,
    then fall back to the last successful copy persisted in the scan cache
    (which also preserves origins for sessions the ledger later drops).
    """
    import time

    rows = None
    if LOGPILE_DB.exists():
        for attempt in range(3):
            try:
                con = connect_logpile_ro()
                rows = con.execute(
                    "SELECT session_id, session_origin FROM sessions"
                ).fetchall()
                con.close()
                break
            except sqlite3.Error:
                time.sleep(2 * (attempt + 1))

    if cache_con is not None:
        cache_con.execute(
            "CREATE TABLE IF NOT EXISTS origins (stem TEXT PRIMARY KEY, origin TEXT NOT NULL)"
        )
        if rows is not None:
            cache_con.executemany(
                "INSERT OR REPLACE INTO origins (stem, origin) VALUES (?, ?)",
                [(sid, o or "") for sid, o in rows],
            )
            cache_con.commit()
        else:
            rows = cache_con.execute("SELECT stem, origin FROM origins").fetchall()

    return {
        sid: ("human" if origin in HUMAN_ORIGINS else "automated")
        for sid, origin in (rows or [])
    }


def _codex_origin(stem, meta, origin_map):
    o = origin_map.get(stem)
    if o:
        return o
    meta = meta or {}
    if meta.get("source") in ("exec", "subagent"):
        return "automated"
    if meta.get("originator") in ("Codex Desktop", "codex_vscode", "vscode"):
        return "human"
    return "automated"


def _claude_origin(path, origin_map):
    stem = Path(path).stem
    o = origin_map.get(stem)
    if o:
        return o
    # Subagent transcripts inherit the parent session's origin.
    parts = Path(path).parts
    if "subagents" in parts:
        parent = parts[parts.index("subagents") - 1]
        o = origin_map.get(parent)
        if o:
            return o
        return "automated"
    return "human"


# ─────────────────────────────────────────────────────────
# Aggregation
# ─────────────────────────────────────────────────────────
def _snapshot_rank(day, origin, model, v):
    """Total order on one request's records: the most complete one wins.

    A request's records are its stream snapshots (the message_start
    placeholder with output_tokens~1, then the billed final) plus copies
    in other files — verbatim resume copies, and occasionally truncated
    ones carrying only part of the usage. The billed final dominates the
    others componentwise (true for all but 2 of the 1,034,078
    multi-record requests in the 2026-09-28 scan cache), so the largest
    token total picks it. (In those two, the largest total may be a
    placeholder: about $0.10 in all, and ccusage keeps the same record.) The trailing fields only break exact ties,
    making the pick independent of file and line order; an identical
    record present in both a human- and an automated-origin file counts
    as "human" (the larger string).
    """
    return (sum(v), v[4], tuple(v), day, model, origin)


def dedupe_claude_rows(claude_results, origin_for_path):
    """Global dedup of scanned Claude rows: one record per request.

    {key: (day, origin, model, vector)} for each (message.id, requestId),
    keeping the most complete record (_snapshot_rank). Until 2026-09-28
    the LAST record in path-then-line order won, which picked a truncated
    resume copy over the billed record whenever the copy's file sorted
    later (July 2026: -$40 at list prices).
    """
    picked = {}
    for path in sorted(claude_results):
        res = claude_results[path]
        if not res:
            continue
        origin = origin_for_path(path)
        for key, day, model, v in res.get("rows", []):
            row = (day, origin, model, v)
            cur = picked.get(key)
            if cur is None or _snapshot_rank(*row) > _snapshot_rank(*cur):
                picked[key] = row
    return picked


def aggregate_claude(picked, daily):
    """Add each deduplicated request's vector to daily[day][origin]['claude']."""
    for day, origin, model, v in picked.values():
        b = daily[day][origin]["claude"][model]
        for i in range(N_FIELDS):
            b[i] += v[i]


def _new_day():
    return {
        "human": defaultdict(lambda: defaultdict(lambda: [0] * N_FIELDS)),
        "automated": defaultdict(lambda: defaultdict(lambda: [0] * N_FIELDS)),
    }


class DailyUsage(defaultdict):
    """Existing daily schema with private event-cost/accounting sidecars."""
    def __init__(self, *args, **kwargs):
        super().__init__(_new_day, *args, **kwargs)
        self.codex_costs = defaultdict(lambda: defaultdict(lambda: defaultdict(float)))
        self.accounting = {"codex": {"unresolvedFiles": 0, "unresolvedTokens": 0,
                                     "legacyCacheOnlyTokens": 0}}


def aggregate_codex(results, daily, origin_map):
    """Price reconciled requests before adding them to existing daily buckets.

    The returned per-file results support private reconciliation audits;
    only aggregate uncertainty counts are exposed by the build.
    """
    reconciled = reconcile_codex_results(results)
    accounting = getattr(daily, "accounting", {}).get("codex")
    costs = getattr(daily, "codex_costs", None)
    for stem, (_path, result) in reconciled.items():
        origin = _codex_origin(stem, result.get("meta"), origin_map)
        cache = result.get("_cache", {})
        cache_only = cache.get("present") is False
        legacy = cache_only and (
            cache.get("algo") != CODEX_SCAN_ALGO or "token_stream" not in result)
        if accounting is not None:
            status = result.get("accounting", {})
            if cache_only:
                accounting["legacyCacheOnlyTokens"] += sum(
                    sum(v) for models in result.get("daily", {}).values() for v in models.values())
            if not legacy and status.get("unresolvedReasons"):
                accounting["unresolvedFiles"] += 1
                accounting["unresolvedTokens"] += status.get("unresolvedTokens", 0)
        for day, models in result.get("daily", {}).items():
            for model, vector in models.items():
                bucket = daily[day][origin]["codex"][model]
                for i, value in enumerate(vector):
                    bucket[i] += value
        if costs is not None:
            if "events" in result and not legacy:
                for ts, model, vector, request_input_tokens in result["events"]:
                    costs[_utc_day(ts)][origin][model] += cost_usd(
                        model, vector, ts, request_input_tokens)
            else:
                for day, models in result.get("daily", {}).items():
                    for model, vector in models.items():
                        costs[day][origin][model] += cost_usd(model, vector, day)
    return reconciled


def extract_daily(workers: int = 8):
    """Full extraction, always publishable with additive accounting metadata."""
    con = _cache_conn()
    origin_map = load_origin_map(con)
    daily = DailyUsage()
    codex_results = _scan_with_cache(
        con, "codex", _list_files(CODEX_ROOTS), scan_codex_file, workers,
        algo=CODEX_SCAN_ALGO,
    )
    aggregate_codex(codex_results, daily, origin_map)
    claude_results = _scan_with_cache(
        con, "claudecode", _list_files([CLAUDE_ROOT]), scan_claude_file, workers,
        algo=CLAUDE_SCAN_ALGO,
    )
    aggregate_claude(
        dedupe_claude_rows(claude_results, lambda p: _claude_origin(p, origin_map)),
        daily,
    )
    con.close()
    _merge_seed(daily)
    return daily


def _merge_seed(daily):
    """Fold in ledger-known Claude history where the ledger knows more.

    Arbitration is per DAY, wholesale: if the seed's (Logpile ledger's)
    total Claude tokens for a day exceed what the scan found, that day's
    Claude buckets are replaced entirely with the seed's. Day-level
    arbitration is required because the two sources bucket models
    differently — the ledger attributes a whole session's usage to one
    model while the scan splits by per-message model — so per-model
    comparison would double-count the same tokens across model cells.
    Scan-won days keep usage the ledger excludes (private sessions).
    """
    if not SEED_PATH.exists():
        return
    try:
        seed = json.loads(SEED_PATH.read_text())
    except (OSError, json.JSONDecodeError):
        return
    for day, models in seed.get("daily", {}).items():
        seed_cells = {}  # (origin, model) -> [5]
        seed_total = 0
        for model, origins in models.items():
            for origin, v4 in origins.items():
                v = [int(v4[0]), int(v4[1]), 0, int(v4[2]), int(v4[3])]
                seed_cells[(origin, model)] = v
                seed_total += sum(v)
        scanned_total = sum(
            sum(v)
            for o in ("human", "automated")
            for v in daily[day][o]["claude"].values()
        ) if day in daily else 0
        if seed_total > scanned_total:
            for o in ("human", "automated"):
                daily[day][o]["claude"].clear()
            for (origin, model), v in seed_cells.items():
                daily[day][origin]["claude"][model] = v
