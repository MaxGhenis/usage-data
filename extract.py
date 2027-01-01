"""Token-usage extraction from raw Claude Code + Codex session JSONL.

This is the measurement core behind usage.json. Design goals, in order:
1. Bill-faithful token counts (what the API would have charged).
2. Usage dated to when it happened (per-event timestamps, UTC).
3. Durable history (scan cache retains results after source files rotate).

Codex accounting
----------------
Codex rollout files carry cumulative ``total_token_usage`` counters in
``token_count`` events. Four accounting traps:

* Inherited history. A fork, a spawned child or a reverted thread goes on
  from an earlier counter, and its file may repeat the earlier lines under
  new timestamps. None of that may count twice. Copied lines come first in
  a file. Where the thread's own lines begin is decided by the best evidence
  there is, in this order:

  1. Line numbers (files begun by Codex 0.145 or later).
     ``subagent_history_start_ordinal`` is a spawned child's first own line.
     Its copy leaves the parent's counters out, so it counts from zero.
     With ``history_base`` nothing is copied: it names the earlier file and
     the first line not inherited, and the last counter before that line is
     the starting point.
  2. Turn starts. A turn cannot start before its thread exists, and a
     copied ``task_started`` keeps its turn's id and ``started_at``. The ids
     of threads and, since Codex 0.100, of turns hold the millisecond they
     were made. Without them ``started_at`` is compared in whole seconds,
     where a tie proves nothing.
  3. The parent's counters. A leading run that equals a run in an available
     parent's file, totals and last requests alike, is a copy. The rest is
     the thread's own if the parent's file also shows what came next there.
     If it ends with the run, or was scanned by older rules, it may be
     incomplete.
  4. Otherwise the first own total minus its last request.

  A parent reference alone removes nothing: a child that copied nothing
  counts from zero. Bursts of lines in one second prove nothing either.
  Resume continues in the same file; a repeated total adds nothing.
* One session in several files: a moved or copied home, or a backup under
  another name. Files of one thread are compared by their counters and
  timestamps, and what they share counts once.
* Counter resets: an explicit all-zero ``total_token_usage`` vector ends
  the current billing epoch; later counters accrue again from zero and
  the epochs are summed. Partial downward wobbles inside an epoch still
  clamp to zero (componentwise-max baseline per epoch), so telemetry
  noise cannot double-count.
* Rate-limit-only ``token_count`` heartbeats (no usage components) are
  ignored entirely, so they can neither reset an epoch nor contribute.

What the files cannot settle is still published, and reported as unresolved:
see ``unresolvedReasons`` in ``_reconcile_codex_result``.

Claude accounting
-----------------
Assistant events carry per-request ``usage``. One API request can emit
several records sharing (message.id, requestId): stream snapshots inside
subagent transcripts (the first is the message_start placeholder with
output_tokens~1; the last normally carries the billed totals, but some
transcripts end without it), verbatim copies in resumed-session files,
and occasional truncated copies. Dedup is therefore global by
(message.id, requestId), counting the most that a request's records show —
bill-faithful for streams that have their last record, a no-op for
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
import hashlib
import json
import marshal
import multiprocessing
import os
import re
import sqlite3
import time
import traceback
from collections import defaultdict
from collections.abc import Mapping
from contextlib import closing, nullcontext
from datetime import date, datetime, timezone
from fnmatch import fnmatchcase
from functools import cmp_to_key, lru_cache
from multiprocessing.connection import wait
from pathlib import Path

import antigravity
from access import openable

HOME = Path.home()
TRACKER_DIR = Path(__file__).resolve().parent
CACHE_DB = TRACKER_DIR / "scan-cache.sqlite"
LOGPILE_DB = HOME / "logpile" / "logpile.db"
SEED_PATH = TRACKER_DIR / "claude_history_seed.json"
CODEX_HISTORY = TRACKER_DIR / "codex_history.json"
CODEX_INDEX = TRACKER_DIR / "codex_index.json"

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


LANES = HOME / ".subfleet/lanes"
CODEX_ROOTS += _lane_session_roots(LANES)

CLAUDE_ROOT = HOME / ".claude" / "projects"
# Claude Code's other homes, below HOME: one for each login that Subfleet runs agents with,
# and a new one for each session of Claude Cowork, in the desktop app.
LOGINS = ".subfleet/logins"
COWORK = "Library/Application Support/Claude/local-agent-mode-sessions"

# Token vectors are [fresh_input, cache_write_5m, cache_write_1h, cache_read, output]
N_FIELDS = 5

# Bump when a scanner's accounting rules change: cached results carrying a
# different algo version are rescanned (files still on disk) or served
# as-is (rotated files — best available).
#
# Before raising CODEX_SCAN_ALGO, see to the version 5 rows of files that are
# gone by then. They keep their counters (token_stream) but not the priced
# requests (events), and their daily totals were saved before any comparison
# with a parent's file. Under a new version, aggregate_codex would price those
# totals at the ordinary rate, long requests included. _codex_files would drop
# a longer row for a shorter backup that shares a counter with it. So first
# reconcile and price these rows from the saved counters, and keep the counters
# that the backup lacks. Rows from version 2 hold daily totals only, so their
# long requests can't be priced, and they give way only to a file of the same
# name.
CODEX_HISTORY_VERSION = 5  # the fixed boundary between settled and live cache rows
CODEX_SCAN_ALGO = 5  # v3: counters kept, requests priced; v5: whose counter each one is
CLAUDE_SCAN_ALGO = 3  # v2: fast-mode requests scanned as "<model>-fast"; v3: advisor and compaction calls, all cache writes

SAVE_EVERY = 1000  # files scanned between two commits of the cache

HUMAN_ORIGINS = {"human_direct", "human_delegated"}


# ─────────────────────────────────────────────────────────
# Pricing — public API list prices, $ per 1M tokens.
# Anthropic rows: platform.claude.com/docs/en/about-claude/pricing
# (model pricing table, read 2026-12-24). Claude 4.6+ bill the full 1M
# context at these rates, except Haiku 5.5, whose rates for long prompts are
# in LONG_PROMPT_RATES. "cached" is the cache-hit rate — 0.1x input, except
# 0.05x on Opus 5.5 and 5.6, Sonnet 5.6, and Sonnet 5.5 since October 7,
# 2026, and 0.025x on Fable 5.1 and 5.2; cw5m/cw1h are prompt-cache write
# rates (1.25x / 2x input).
# OpenAI rows: developers.openai.com/api/docs/pricing, each model's own
# page under /api/docs/models, and /api/docs/changelog (read 2026-12-24).
# PRICING retains launch rates for undated callers; RATE_CHANGES
# supplies later standard rates at UTC start of day. GPT-5.6's launch rates,
# with cached input at 90% off, are in openai.com/index/gpt-5-6. OpenAI bills
# cache writes at 1.25x input from GPT-5.6 on. Codex logs them only since
# 0.146, as cache_write_input_tokens inside input_tokens; the scanner does not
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
    "claude-fable-5-2": {"input": 8.0,  "cached": 0.20, "output": 40.0, "cw5m": 10.0,  "cw1h": 16.0, "source": "Anthropic list"},
    "claude-fable-5-1": {"input": 10.0, "cached": 0.25, "output": 50.0, "cw5m": 12.50, "cw1h": 20.0, "source": "Anthropic list"},
    "claude-fable-5":   {"input": 10.0, "cached": 1.00, "output": 50.0, "cw5m": 12.50, "cw1h": 20.0, "source": "Anthropic list"},
    "claude-opus-5-6":  {"input": 4.0,  "cached": 0.20, "output": 20.0, "cw5m": 5.00,  "cw1h": 8.0,  "source": "Anthropic list"},
    "claude-opus-5-5":  {"input": 4.0,  "cached": 0.20, "output": 20.0, "cw5m": 5.00,  "cw1h": 8.0,  "source": "Anthropic list"},
    "claude-opus-5":    {"input": 5.0,  "cached": 0.50, "output": 25.0, "cw5m": 6.25,  "cw1h": 10.0, "source": "Anthropic list"},
    "claude-opus-4-8":  {"input": 5.0,  "cached": 0.50, "output": 25.0, "cw5m": 6.25,  "cw1h": 10.0, "source": "Anthropic list"},
    # Fast mode (usage.speed == "fast"; scan_claude_file appends "-fast"):
    # 2x input/output, with the model's cache multipliers on top.
    "claude-fable-5-2-fast": {"input": 16.0, "cached": 0.40, "output": 80.0, "cw5m": 20.0, "cw1h": 32.0, "source": "Anthropic list (fast mode)"},
    "claude-opus-5-6-fast": {"input": 8.0,  "cached": 0.40, "output": 40.0, "cw5m": 10.0,  "cw1h": 16.0, "source": "Anthropic list (fast mode)"},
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
    "claude-sonnet-5-6": {"input": 2.0, "cached": 0.10, "output": 10.0, "cw5m": 2.50,  "cw1h": 4.0,  "source": "Anthropic list"},
    "claude-sonnet-5-5": {"input": 2.0, "cached": 0.20, "output": 10.0, "cw5m": 2.50,  "cw1h": 4.0,  "source": "Anthropic list"},
    "claude-sonnet-5":  {"input": 2.0,  "cached": 0.20, "output": 10.0, "cw5m": 2.50,  "cw1h": 4.0,  "source": "Anthropic list"},
    "claude-sonnet-4-6": {"input": 3.0, "cached": 0.30, "output": 15.0, "cw5m": 3.75,  "cw1h": 6.0,  "source": "Anthropic list"},
    "claude-sonnet-4-5": {"input": 3.0, "cached": 0.30, "output": 15.0, "cw5m": 3.75,  "cw1h": 6.0,  "source": "Anthropic list"},
    "claude-sonnet-4":  {"input": 3.0,  "cached": 0.30, "output": 15.0, "cw5m": 3.75,  "cw1h": 6.0,  "source": "Anthropic list"},
    "claude-haiku-5-5": {"input": 0.1,  "cached": 0.01, "output": 0.5,  "cw5m": 0.125, "cw1h": 0.2,  "source": "Anthropic list (prompts up to 100k tokens)"},
    "claude-haiku-4-5": {"input": 1.0,  "cached": 0.10, "output": 5.0,  "cw5m": 1.25,  "cw1h": 2.0,  "source": "Anthropic list"},
    # Google. A cache write costs what other input costs until January 12, 2027 (RATE_CHANGES).
    "gemini-4-carbon":   {"input": 4.0, "cached": 0.20,  "output": 20.0, "cw5m": 4.0, "source": "Google list"},
    "gemini-4-neon":     {"input": 3.0, "cached": 0.15,  "output": 15.0, "cw5m": 3.0, "source": "Google list"},
    "gemini-4-hydrogen": {"input": 1.5, "cached": 0.075, "output": 7.5,  "cw5m": 1.5, "source": "Google list"},
    "gemini-4-helium":   {"input": 1.5, "cached": 0.075, "output": 7.5,  "cw5m": 1.5, "source": "Google list"},
    # OpenAI
    "gpt-6.3-astra":   {"input": 8.0,  "cached": 0.40, "output": 40.0, "source": "OpenAI list"},
    "gpt-6.2-astra":   {"input": 8.0,  "cached": 0.40, "output": 40.0, "source": "OpenAI list"},
    "gpt-6.2-sol":     {"input": 2.0,  "cached": 0.10, "output": 10.0, "source": "OpenAI list"},
    "gpt-6.1-sol":     {"input": 2.0,  "cached": 0.10, "output": 10.0, "source": "OpenAI list"},
    "gpt-6.1-terra":   {"input": 1.0,  "cached": 0.05, "output": 5.0,  "source": "OpenAI list"},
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
# Sol's August cut was promotional, "at least through November 21, 2026" in
# the changelog. The model page lists $5/$0.50/$30 again. OpenAI's pages no
# longer say when that began; the README names the reports of November 30.
_GPT_5_6_SOL_CHANGES = [
    ("2026-08-21", {"input": 4.0, "cached": 0.40, "output": 20.0}),
    ("2026-11-30", {"input": 5.0, "cached": 0.50, "output": 30.0}),
]
# Sonnet 5.5's cut is in Anthropic's release notes for October 7, 2026: cache
# reads "from $0.20 USD to $0.10 USD per million tokens", nothing else.
RATE_CHANGES = {
    "claude-sonnet-5-5": [("2026-10-07", {"cached": 0.10})],
    "gpt-5.6-sol": _GPT_5_6_SOL_CHANGES,
    "gpt-5.6": _GPT_5_6_SOL_CHANGES,
    "gpt-5.6-terra": [("2026-07-30", {"input": 2.0, "cached": 0.20, "output": 12.0})],
    "gpt-5.6-luna": [("2026-07-30", {"input": 0.2, "cached": 0.02, "output": 1.2})],
    # Google's pricing page: from then on, cache writes on all Gemini 4 models cost 1.25 times the input.
    **{model: [("2027-01-12", {"cw5m": 1.25 * PRICING[model]["input"]})]
       for model in ("gemini-4-carbon", "gemini-4-neon", "gemini-4-hydrogen", "gemini-4-helium")},
}

# Claude rates for a request whose prompt (input, cache reads and cache
# writes) is longer than the limit: {tier: (limit, rates)}.
LONG_PROMPT_RATES = {
    "claude-haiku-5-5": (100_000, {"input": 0.5, "cached": 0.05, "output": 2.5,
                                   "cw5m": 0.625, "cw1h": 1.0}),
}

LONG_CONTEXT_INPUT_THRESHOLD = 272_000
_LONG_CONTEXT_TIERS = {
    "gpt-5.4", "gpt-5.5", "gpt-5.6", "gpt-5.6-sol", "gpt-5.6-terra",
    "gpt-5.6-luna", "gpt-6-astra", "gpt-6-sol", "gpt-6-luna",
    "gpt-6.1-sol", "gpt-6.1-terra", "gpt-6.2-astra", "gpt-6.2-sol", "gpt-6.3-astra",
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


@lru_cache(maxsize=None)
def _price_tier(model: str) -> str | None:
    """Most specific PRICING key that is the id up to a tier suffix."""
    m = (model or "").lower()
    tiers = [tier for tier in PRICING
             if m.startswith(tier) and _TIER_SUFFIX.fullmatch(m[len(tier):])]
    return max(tiers, key=len, default=None)


def resolve_price(
    model: str,
    usage_date: str | date | datetime | None = None,
    request_input_tokens: int | None = None,
) -> dict:
    """Most specific PRICING tier whose key is the id up to a tier suffix.

    Unknown ids — including a new version of a known family — return the
    "unpriced" sentinel rather than a neighbouring tier's rates. An event
    date selects the rates of that day; omitting it preserves launch
    rates for old callers. Long-context eligibility uses one request's
    total input (including cache hits), never a daily/cumulative sum.

    OpenAI's price page applies the long-context rates request by request.
    The GPT-5.4 and GPT-5.5 model pages still say "for the full session";
    the price page, which lists both models, is followed here.
    """
    best = _price_tier(model)
    if best:
        rates = PRICING[best]
        day = _pricing_day(usage_date)
        if day:
            for effective_from, changed_rates in RATE_CHANGES.get(best, []):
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
        limit, long_rates = LONG_PROMPT_RATES.get(best, (None, None))
        if limit and request_input_tokens is not None and request_input_tokens > limit:
            rates = {**rates, **long_rates}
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

# Whose counter a line holds, as far as its own file shows. Copied history comes
# first in a file, so these never go down from one counter to the next.
COPIED = 0  # another thread's
BEFORE = 1  # stands before this thread's first turn: a copy, if the parent agrees
OPEN = 2    # the file cannot tell
OWN = 3     # this thread's


_UUID = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")


def _id_str(value) -> str | None:
    """Codex ids appear as strings (occasionally ints); normalize or None."""
    if isinstance(value, (str, int)) and str(value):
        return str(value)
    return None


def _text(value) -> str:
    return value if isinstance(value, str) else ""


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


def _uuid7_ms(value) -> int | None:
    """When a version-7 UUID was made, in ms since 1970; None for other ids."""
    digits = value.replace("-", "") if isinstance(value, str) else ""
    if len(digits) != 32 or digits[12] != "7":
        return None
    try:
        return int(digits[:12], 16)
    except ValueError:
        return None


def _codex_version(value) -> tuple[int, int] | None:
    """(major, minor) of a cli_version; None if missing or a development build."""
    found = re.match(r"(\d+)\.(\d+)\.", value) if isinstance(value, str) else None
    version = (int(found[1]), int(found[2])) if found else (0, 0)
    return version if any(version) else None


def _codex_components(totals) -> tuple[int, int, int] | None:
    """(input, cached, output) from a token usage record.

    None when no usage component is present at all: rate-limit-only heartbeats
    must not touch accounting state. Raises when a record cannot be read.
    """
    if totals is None:
        return None
    if not isinstance(totals, dict):
        raise TypeError("not a token usage record")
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
    values = [totals.get(k) for k in ("input_tokens", "cached_input_tokens", "output_tokens")]
    return tuple(0 if value is None else int(value) for value in values)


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
    except (TypeError, ValueError, OverflowError):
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


def _codex_started_here(turn_id, started_at, thread_id, created_at) -> bool | None:
    """Whether a thread started this turn itself; None if that can't be told.

    A turn cannot start before its thread exists, and a copied start keeps its
    turn's id and ``started_at``. Both ids are version-7 UUIDs, which hold the
    millisecond they were made (turns have had one since 0.100). Failing that,
    the times are compared in whole seconds, where a tie proves nothing. Line
    timestamps are no help: a copied line gets a new one, and a live start is
    stamped when it is written, which can be a second later.
    """
    turn, thread = _uuid7_ms(turn_id), _uuid7_ms(thread_id)
    if turn is None or thread is None:
        if isinstance(turn_id, str) and turn_id.startswith("rollout-"):
            return None  # Codex adds these when it converts a file, dated by the copy
        turn, thread = _started_at_second(started_at), _epoch_second(created_at)
    if turn is None or thread is None or turn == thread:
        return None
    return turn > thread


def _codex_placer(starts, foreign, version, converted):
    """place(line) -> COPIED, BEFORE, OPEN or OWN, from the turns around that line.

    ``starts`` holds (line, whether this thread started the turn) and
    ``foreign`` the lines with another thread's metadata. Everything before a
    copied line is a copy; everything after the thread's own start is its own.
    """
    copied_to = max(foreign + [line for line, here in starts if here is False], default=-1)
    own_starts = [line for line, here in starts if here]
    own_from = next((line for line in own_starts if line > copied_to), None)
    open_from = next((line for line, here in starts if here is None and line > copied_to), None)
    if own_starts and own_starts[0] < copied_to:
        copied_to = open_from = own_starts[0]  # these dates contradict each other
    # Since 0.100 a turn's start is always saved, so a counter without a start
    # of this thread's before it is not its own. A converted file may have lost
    # its first lines, and with them the start of the turn it now begins in.
    starts_are_saved = version >= (0, 100) if version else any(
        here is False for _line, here in starts)
    complete_from = -1 if not converted else starts[0][0] if starts else float("inf")

    def place(line):
        if own_from is not None and line > own_from:
            return OWN
        if line < copied_to:
            return COPIED
        if open_from is not None and line > open_from:
            return OPEN
        if starts_are_saved and line > complete_from:
            return COPIED
        return BEFORE if not version and starts and line < starts[-1][0] else OPEN

    return place


def _line_number(line):
    """A line's number in a numbered (paginated) session file, else None."""
    try:
        return _int_or_none(json.loads(line).get("ordinal"))
    except (json.JSONDecodeError, AttributeError):
        return None


def scan_codex_file(path: str, lines=None):
    """Scan metadata and token counters, retaining no prompts or messages.

    ``token_stream`` holds [timestamp, model, cumulative components, last
    request's components, explicit reset, whose counter it is, line number], so
    available parents can be reconciled after every file has been loaded,
    independently of file order and home. ``events`` holds this thread's own
    requests: [timestamp, model, vector5, request_input_tokens].
    """
    model = first_model = source = originator = session_id = created_at = None
    own_meta, own_line, copied_from = {}, None, None
    parent_ids = set()
    foreign = []  # lines with another thread's metadata: its history was copied in
    turns = []  # (line, its number, turn_id, started_at)
    unreadable = []  # lines with a counter that cannot be read
    events = []
    before = line = ""
    try:
        with (nullcontext(lines) if lines is not None else open(path, "r", errors="replace")) as f:
            for i, text in enumerate(f):
                before, line = line, text
                if not any(marker in line for marker in (
                    '"token_count"', '"turn_context"', '"task_started"', '"session_meta"',
                )):
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    # Damaged, but it still shows that something stood here.
                    if '"token_count"' in line:
                        unreadable.append(i)
                    elif '"task_started"' in line:
                        turns.append((i, None, None, None))
                    continue
                if not isinstance(obj, dict) or not isinstance(obj.get("payload"), dict):
                    continue
                p = obj["payload"]
                otype = obj.get("type")
                if otype == "session_meta":
                    sid = _id_str(p.get("id"))
                    if own_line is None:
                        own_meta, own_line, session_id = p, i, sid
                        created_at = p.get("timestamp") or obj.get("timestamp")
                    elif sid is not None and sid != session_id:
                        foreign.append(i)
                        copied_from = copied_from or sid
                        parent_ids.add(sid)
                    parent_ids.update(_codex_parent_ids(p))
                    if source is None:
                        src = p.get("source")
                        source = src if isinstance(src, str) else "subagent" if src else None
                        originator = p.get("originator")
                elif otype == "turn_context":
                    m = p.get("model")
                    if m and isinstance(m, str):
                        model = m
                        first_model = first_model or m
                elif otype == "event_msg":
                    if p.get("type") == "token_count":
                        ts = obj.get("timestamp")
                        info = p.get("info")
                        if info is None:
                            continue
                        # Read the last request apart from the counter: without it
                        # the counter still counts, and reconciliation reports
                        # that the request's size is missing.
                        try:
                            last = _codex_components(info.get("last_token_usage"))
                        except (ValueError, TypeError, OverflowError, AttributeError):
                            last = None
                        try:
                            totals = info.get("total_token_usage")
                            comp = _codex_components(totals)
                        except (ValueError, TypeError, OverflowError, AttributeError):
                            unreadable.append(i)
                            continue
                        if comp is not None:
                            events.append((i, ts if isinstance(ts, str) else "", model, list(comp),
                                           list(last) if last is not None else None,
                                           _is_explicit_reset(totals),
                                           _int_or_none(obj.get("ordinal"))))
                        elif last is not None:
                            unreadable.append(i)  # a request, but no counter
                    elif p.get("type") == "task_started":
                        turns.append((i, _int_or_none(obj.get("ordinal")),
                                      p.get("turn_id"), p.get("started_at")))
    except OSError:
        return None
    if not events and session_id is None:
        return None

    parent_ids.discard(session_id)
    history_base = own_meta.get("history_base")
    if history_base is not None:
        history_base = history_base if isinstance(history_base, dict) else {}
        history_base = [_id_str(history_base.get("thread_id")),
                        _int_or_none(history_base.get("end_ordinal_exclusive"))]
    version = _codex_version(own_meta.get("cli_version"))
    first_own = _int_or_none(own_meta.get("subagent_history_start_ordinal"))
    starts = [(i, _codex_started_here(turn_id, started_at, session_id, created_at))
              for i, _number, turn_id, started_at in turns]
    # Codex can convert an older file to a numbered one. This number then marks
    # the end of the old file, not a first own line, and that file may have lost
    # lines. An older version or an own turn before the number gives it away.
    converted = first_own is not None and (
        version is not None and version < (0, 145)
        or any(here and number is not None and number < first_own
               for (_i, here), (_i, number, _id, _at) in zip(starts, turns)))
    has_older_turns = any(here is False for _line, here in starts)
    by_number = bool(history_base or first_own is not None and not converted)
    continues = bool(parent_ids or by_number)
    by_turn = _codex_placer(starts, foreign, version, converted)

    def place(i, number):
        if history_base:
            return OWN  # it refers to earlier history instead of copying it
        if first_own is not None and number is not None:
            if number >= first_own:
                return OWN
            if not converted:
                return COPIED
        if not continues and not has_older_turns:
            return OWN
        return by_turn(i)

    stem = Path(path).stem  # Codex names a file after its thread
    default_model = first_model or _fallback_codex_model(
        _utc_day(events[0][1]) if events else "")
    end = _line_number(line)
    if end is None:
        end = _line_number(before)  # the last line can be half written
    # In numbered files only a user's fork takes over a counter. An agent's copy
    # leaves the parent's counters out, and a fork inside a session (its session
    # id is another thread's) refers to them, up to this line, but starts at zero.
    in_session = _id_str(own_meta.get("session_id")) not in (None, session_id)
    parent_ends = _int_or_none(own_meta.get("forked_from_ordinal_exclusive"))
    starts_at_zero = end is not None and not converted and (
        not history_base or first_own is None and in_session
        and None not in (parent_ends, history_base[1]) and history_base[1] <= parent_ends)
    return _reconcile_codex_result({
        "token_stream": [
            [ts, mdl or default_model, comp, last, reset, place(i, number), number]
            for i, ts, mdl, comp, last, reset, number in events
        ],
        "meta": {
            "source": source, "originator": originator,
            "session_id": session_id, "created_at": created_at,
            "parent_id": next(iter(_codex_parent_ids(own_meta)), copied_from),
            "parent_ids": sorted(parent_ids),
            "history_base": history_base,
            "continues": continues,
            # Unless the file or the parent shows a counter that it took over.
            "starts_at_zero": starts_at_zero,
            # Another thread's metadata directly follows this thread's own.
            "begins_with_copy": bool(foreign) and foreign[0] == own_line + 1,
            "identified": session_id is not None and (
                session_id in stem or own_line == 0 and not _UUID.search(stem)),
            "unreadable": sum(place(i, None) != COPIED for i in unreadable),
            "end": end + 1 if end is not None else None,
        },
    })


def _starts_again(stream):
    """Whether the counter goes back anywhere, with a zero line or without one. One total then can't say how far a file was counted."""
    return any(e[4] for e in stream) or any(
        t < b for one, after in zip(stream, stream[1:]) for b, t in zip(one[2], after[2]))


def _codex_totals(result):
    """{cumulative total: positions of the counters that show it} in one file."""
    if "_totals" not in result:
        totals = result["_totals"] = defaultdict(list)
        for i, event in enumerate(result.get("token_stream", [])):
            totals[tuple(event[2])].append(i)
    return result["_totals"]


def _from_older_scan(result):
    """The file is gone, and older rules scanned it: its rows can't be redone."""
    cache = result.get("_cache", {})
    return cache.get("present") is False and cache.get("algo") != CODEX_SCAN_ALGO


def _same_counter(a, b):
    """Cumulative and last components are preserved when history is copied.

    Totals tell requests of the same size apart. An unreadable last request
    fits any.
    """
    return a[2] == b[2] and a[4] == b[4] and (a[3] == b[3] or a[3] is None or b[3] is None)


def _written_after(event, second):
    written = _epoch_second(event[0])
    return written is not None and second is not None and written > second


def _shows_what_followed(history, i, created):
    """Whether a parent's file is complete right after counter ``i``.

    Its next counter is one request further, or it wrote this one again after
    the child was created. A file that just ends there may be cut short.
    """
    for j in range(i + 1, len(history)):
        event = history[j]
        if event[2] != history[i][2]:
            return event[3] is not None and history[i][2] == [
                t - l for t, l in zip(event[2], event[3])]
        if _written_after(event, created):
            return True
    return False


def _codex_parent_run(stream, parents, meta):
    """(n, settled): the first ``n`` counters equal a run in an available parent.

    A child may have copied only the parent's last turns, so the run can start
    anywhere in the parent's file, but nothing written after the child was
    created can be in it. ``settled`` says that the direct parent's file shows
    what came next: whatever follows the run is then the child's own. Without a
    run that takes a parent whose history is known from zero, or from the
    counter this child took over.
    """
    created = _epoch_second(meta.get("created_at"))
    first = stream[0]
    best = (0, False)
    for parent in parents:
        history, totals = parent.get("token_stream", []), _codex_totals(parent)
        reliable = (parent["meta"].get("session_id") == meta.get("parent_id")
                    and not _from_older_scan(parent))
        for start in totals.get(tuple(first[2]), []):
            n = 0
            for mine, theirs in zip(stream, history[start:start + len(stream)]):
                if (mine[5] == OWN or not _same_counter(mine, theirs)
                        or _written_after(theirs, created)):
                    break
                n += 1
            if n:
                best = max(best, (n, reliable and _shows_what_followed(
                    history, start + n - 1, created)))
        if reliable and history and first[3] is not None:
            taken_over = [t - l for t, l in zip(first[2], first[3])]
            if any(taken_over):
                known = any(_shows_what_followed(history, i, created)
                            for i in totals.get(tuple(taken_over), [])
                            if not _written_after(history[i], created))
            else:
                known = history[0][2] == history[0][3]
            best = max(best, (0, known))
    return best


def _reconcile_codex_result(result, parents=(), base_totals=(), repeated=0, all_there=True,
                            audit=None):
    """Derive native requests from immutable, content-free per-file counters.

    Parent reconciliation deliberately happens after cache loading. A new
    or relocated parent therefore changes the result without invalidating
    its children's size/mtime cache entries. ``base_totals`` are the counters
    this file can have taken over at its ``history_base``. The first
    ``repeated`` counters also stand in another file of this thread and count
    there. ``all_there``: no earlier file that a parent refers to is missing.
    """
    stream = result.get("token_stream", [])
    meta = result.get("meta", {})
    continues = meta.get("continues")
    created = _epoch_second(meta.get("created_at"))
    # The history file already paid for the prefix, even if a conversion
    # changed every timestamp or omitted the exact last settled counter.
    floor = result.get("_settled")
    returned_reset = "_settled" in result and _is_counted(floor) and (floor is None or _starts_again(stream))
    if returned_reset or not any(floor or ()):
        floor = None  # nothing was billed yet, so the counter can still begin with its parent's
    if floor:
        first = next((i for i, e in enumerate(stream)
                      if any(t > b for t, b in zip(e[2], floor))), len(stream))
        repeated = max(repeated, first)
    places = [event[5] for event in stream]
    own_from = places.index(OWN) if OWN in places else len(places)
    copied = places.count(COPIED) if continues else 0
    parent_known = any(parent["meta"].get("session_id") == meta.get("parent_id")
                       for parent in parents)
    run, settled = 0, True
    if continues and max(copied, repeated) < own_from:
        run, settled = _codex_parent_run(stream, parents, meta)
        settled = settled and run >= copied
    inherited = max(copied, run, repeated)

    def came_late(i):
        before = _epoch_second(stream[i - 1][0]) if i else created
        written = _epoch_second(stream[i][0])
        return None not in (before, written) and written - before > 1

    # A thread's own request can happen to equal the parent's. Where only the
    # match says that a counter was copied, it stays out but is reported if
    # nothing else in the file shows a copy, or if it came seconds after the
    # counter before it: a copy is written in one go.
    matched = [i for i in range(copied, run) if places[i] == OPEN]
    looks_new = stream[0][3] in (None, stream[0][2]) if stream else False
    if matched and looks_new and not copied and not meta.get("begins_with_copy"):
        ambiguous_from = 0
    else:
        ambiguous_from = next((i for i in matched if came_late(i)), run)
    # Past the inherited part the file cannot tell and no parent settles it. If
    # the file certainly begins with a copy and its source is gone, the rest
    # stays out too: counting it could repeat that history for every child.
    left_out = own_from if (
        not settled and not parent_known and meta.get("begins_with_copy")) else 0

    baseline = floor or [0, 0, 0]
    known_baseline = bool(floor) or not continues  # a thread that continues nothing starts at zero
    daily = defaultdict(lambda: defaultdict(lambda: [0] * N_FIELDS))
    native = []
    reasons = set()
    unresolved = 0
    removed_baseline = 0
    # Counters and requests so far, and the stretches billed without a request that
    # explains them: a request that comes late counts without its part in those.
    earlier, requests, jumps = set(), set(), []
    for i, (ts, model, total, last, reset, place, _number) in enumerate(stream):
        fell = i and any(t < b for t, b in zip(total, stream[i - 1][2]))
        request = tuple(total), tuple(last or ())
        again = request in requests
        earlier.add(request[0])
        requests.add(request)
        if reset:
            # A reset proves the next epoch starts at zero. Its first observed
            # total can contain several requests; subtracting total-last would
            # discard real post-reset work.
            baseline = [0, 0, 0]
            known_baseline = True
            continue
        delta = [max(0, t - b) for t, b in zip(total, baseline)]
        # The counter can start again without saying so, or go on from an earlier
        # value: two programs that have one thread open do that. The request's own
        # size then says what is new, below the highest counter as well.
        went_on = False
        if last and any(last) and delta != last and known_baseline and not again and i >= max(inherited, left_out):
            start = tuple(t - l for t, l in zip(total, last))
            own = [max(0, n - sum(max(0, min(high[k], total[k]) - max(low[k], start[k])) for low, high in jumps))
                   for k, n in enumerate(last)]
            own[1] = min(own[:2])   # of the input, so never more than that
            went_on = any(own) and (start in earlier or fell and not any(start)) and not any(
                _same_counter(stream[i], parent["token_stream"][j])
                for parent in parents for j in _codex_totals(parent).get(tuple(total), []))
            if went_on:
                delta = own
        observed = _codex_vector(delta)
        tokens = sum(observed)
        billed = None
        doubts = set()
        if tokens and i >= repeated and parent_known and not meta.get("history_base"):
            # Copied counters are in the parent's history and own ones are not.
            # If not, a clock was set back or a converted file lost its start.
            in_parent = any(_same_counter(stream[i], parent["token_stream"][j])
                            for parent in parents
                            for j in _codex_totals(parent).get(tuple(total), []))
            if in_parent != (i < inherited) and (in_parent or all_there):
                doubts.add("parent_disagrees")
        if i < max(inherited, left_out):
            known_baseline = True
            if max(repeated, ambiguous_from) <= i < run:
                doubts.add("ambiguous_parent_prefix")
            elif i >= inherited:
                doubts.add("undated_turn_start")
        elif tokens:
            if not known_baseline:
                # First own counter of a thread that copied no counters: it
                # stands at H + r for an inherited H and own work r.
                known_baseline = True
                inherited_baseline = None
                possible = [base for base in base_totals
                            if all(b <= t for b, t in zip(base, total))]
                if len(possible) == 1:
                    inherited_baseline = list(possible[0])
                elif last is not None:
                    inherited_baseline = [max(0, t - l) for t, l in zip(total, last)]
                    parent_had_it = any(
                        not _written_after(parent["token_stream"][j], created)
                        for parent in parents
                        for j in _codex_totals(parent).get(tuple(inherited_baseline), []))
                    if meta.get("starts_at_zero") and not parent_had_it:
                        inherited_baseline = [0, 0, 0]
                    elif meta.get("history_base"):
                        # Of several counters it can have taken over, one must
                        # fit alone: the last request's, or this one sent again.
                        fitting = {tuple(inherited_baseline), tuple(total)} & set(possible)
                        if fitting != {tuple(inherited_baseline)}:
                            doubts.add("unverified_initial_baseline")
                    elif any(inherited_baseline) and not parent_had_it:
                        doubts.add("unverified_initial_baseline")
                else:
                    doubts.add("missing_first_last_usage")
                if inherited_baseline is not None:
                    # Never let the inherited H enter the billed vector.
                    removed_baseline += sum(_codex_vector(inherited_baseline))
                    baseline = inherited_baseline
                    delta = [t - b for t, b in zip(total, baseline)]
            if any(delta):
                if i < own_from and not settled:
                    doubts.add("parent_stream_incomplete" if parent_known
                               else "parent_stream_unavailable")
                if not continues and place == COPIED:
                    doubts.add("turn_older_than_thread")
                if not meta.get("identified", True):
                    doubts.add("missing_session_metadata")
                # Cumulative deltas retain usage when an intermediate snapshot
                # was omitted. The last request's size is still the best known
                # context-tier evidence; report the mismatch instead of failing.
                if last is None:
                    doubts.add("missing_request_usage")
                elif delta != last and not went_on:
                    doubts.add("delta_last_mismatch")
                if delta != last and not went_on:
                    jumps.append((baseline, [t - n for t, n in zip(total, last or [0, 0, 0])]))
                if _epoch_second(ts) is None:
                    doubts.add("invalid_event_timestamp")
                billed = vector = _codex_vector(delta)
                native.append([ts, model, vector, last[0] if last is not None else None])
                bucket = daily[_utc_day(ts)][model]
                for j, value in enumerate(vector):
                    bucket[j] += value
        backwards = i >= inherited and not went_on and any(t < b for t, b in zip(total, baseline))
        if backwards:
            # Nothing shows where this lower counter comes from, so it clamps.
            # What it adds until it catches up can be missing.
            reasons.add("counter_went_back")
            unresolved += 0 if doubts else tokens or sum(_codex_vector(last or [0, 0, 0]))
        if doubts and tokens:
            unresolved += tokens
            reasons |= doubts
        if audit and (doubts or backwards):
            # A doubtful initial counter can include both a billed request
            # and an unverified baseline. Price the two parts separately.
            size = last[0] if last is not None else None
            if billed:
                audit(result, "counted", ts, model, billed, size)
                observed = [a - b for a, b in zip(observed, billed)]
            if backwards and not tokens and last:
                observed = _codex_vector(last)
            if sum(observed):
                audit(result, "left_out", ts, model, observed, size)
        baseline = [max(a, b) for a, b in zip(baseline, total)]
    if returned_reset:
        # A single last total cannot locate a counter across reset epochs.
        unresolved = sum(sum(v) for _, _, v, _ in native)
        reasons.add("settled_counter_reset")
        daily.clear()
        native.clear()
    if meta.get("unreadable"):
        reasons.add("unreadable_counter")
    return {
        **{k: v for k, v in result.items() if k != "_totals"},
        "daily": {day: dict(models) for day, models in daily.items()},
        "events": native,
        "accounting": {
            "unresolvedTokens": unresolved,
            "unresolvedReasons": sorted(reasons),
            "inheritedBaselineTokens": removed_baseline,
        },
    }


# ─────────────────────────────────────────────────────────
# Claude scanner
# ─────────────────────────────────────────────────────────
def _claude_vector(usage):
    """[input, 5m cache write, 1h cache write, cache read, output] of a usage block.

    The total of the cache writes counts, and the split only says how much of it
    is billed at the 1-hour rate. In a request with an advisor's call, the
    top-level split covers just the part before the call, but each part (an
    iteration of type "message") has its own, so the split that covers more
    counts. In the copy of a request that Claude Code makes when it compacts,
    the total is zero and the split isn't, so there the split is all there is.
    """
    def count(block, name):
        value = block.get(name) if isinstance(block, dict) else None
        return max(value, 0) if type(value) is int else 0

    def split(blocks):
        blocks = [block.get("cache_creation") for block in blocks]
        return [sum(count(block, name) for block in blocks)
                for name in ("ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens")]

    cw5, cw1 = max(split([usage]), split(_iterations(usage, "message")), key=sum)
    total = count(usage, "cache_creation_input_tokens")
    if total:
        cw1 = min(cw1, total)
        cw5 = total - cw1       # without a split, all of it
    return [count(usage, "input_tokens"), cw5, cw1,
            count(usage, "cache_read_input_tokens"), count(usage, "output_tokens")]


def _iterations(usage, *types):
    """The parts of a request that are of these types."""
    parts = usage.get("iterations")
    return [part for part in (parts if isinstance(parts, list) else ())
            if isinstance(part, dict) and part.get("type") in types]


def _claude_side_calls(message, day, model, usage):
    """One row for each call inside a request that its top-level usage leaves out.

    Anthropic bills an advisor at the rates of its own model, and a compaction
    at the request's. A request's later records repeat its calls in the same
    order, so with a key made of the message's id and the call's place each
    call counts once, like the request.
    """
    for place, call in enumerate(_iterations(usage, "advisor_message", "compaction")):
        name = model
        if call["type"] == "advisor_message":
            name = _id_str(call.get("model")) or "(unknown)"
            if call.get("speed") == "fast":
                name = f"{name}-fast"
        yield f"{message}#{place}", day, name, _claude_vector(call)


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
                # Not every .jsonl file in Claude's folder is a session.
                if not isinstance(obj, dict) or obj.get("type") != "assistant":
                    continue
                msg = obj.get("message")
                usage = msg.get("usage") if isinstance(msg, dict) else None
                if not usage or not isinstance(usage, dict):
                    continue
                # Key, day and model are strings, because rows are compared. Anything else counts as missing.
                model = _text(msg.get("model")) or "(unknown)"
                if model == "<synthetic>":
                    continue
                if usage.get("speed") == "fast":
                    # Billed at the fast-mode rates, its own PRICING tier.
                    model = f"{model}-fast"
                mid = msg.get("id")
                rid = obj.get("requestId")
                key = f"{mid}:{rid}" if (mid and rid) else (_text(obj.get("uuid")) or f"{os.path.basename(path)}:{i}")
                day = _text(obj.get("timestamp"))[:10]
                rows.append((key, day, model, _claude_vector(usage)))
                # The records of a message share its id even where one has no request id.
                rows.extend(_claude_side_calls(mid or key, day, model, usage))
    except OSError:
        return None
    return {"rows": rows}


# ─────────────────────────────────────────────────────────
# Scan cache — per-file results survive source-file rotation.
# ─────────────────────────────────────────────────────────
def _cache_conn():
    # A save waits for whoever is reading the cache. With Python's default of five seconds,
    # one long query elsewhere ended a refresh of two hours.
    con = sqlite3.connect(str(CACHE_DB), timeout=600)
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
    # Prompts, counted in build_usage.py: in each file as last read, and the most each day has had.
    con.execute(
        """CREATE TABLE IF NOT EXISTS prompt_files (
               path TEXT PRIMARY KEY,
               size INTEGER NOT NULL,
               mtime REAL NOT NULL,
               algo INTEGER NOT NULL,
               days TEXT NOT NULL
           ) WITHOUT ROWID"""
    )
    con.execute(
        """CREATE TABLE IF NOT EXISTS prompt_days (
               client TEXT NOT NULL,
               day TEXT NOT NULL,
               prompts INTEGER NOT NULL,
               PRIMARY KEY (client, day)
           ) WITHOUT ROWID"""
    )
    if "algo" not in {r[1] for r in con.execute("PRAGMA table_info(files)")}:
        con.execute("ALTER TABLE files ADD COLUMN algo INTEGER NOT NULL DEFAULT 1")
        con.commit()
    con.execute("CREATE INDEX IF NOT EXISTS idx_files_stem ON files(stem)")
    return con


def _list_files(roots):
    """Every session file below ``roots``, without links: access.py may know a file by its own path only."""
    out = []
    for root in roots:
        if os.path.isdir(root):     # on Python 3.9, Path.is_dir() raises where it may not look
            for dirpath, _dn, filenames in os.walk(root):
                for fn in filenames:
                    path = os.path.join(dirpath, fn)
                    if fn.endswith(".jsonl") and not os.path.islink(path):
                        out.append(path)
    return out


def _scan_worker(scan_fn, tasks, answers):
    """One scan process: takes lists of paths until the other end closes."""
    while True:
        try:
            paths = tasks.recv()
        except EOFError:
            return
        try:
            answer = [scan_fn(path) for path in paths], None
        except Exception as error:
            answer = None, (error, traceback.format_exc())
        answers.send(answer)
        del answer      # it can be large, and the next one takes a while


def _scan_files(scan_fn, paths, workers, size=16):
    """Yield (path, scan_fn(path)) in order, scanning in up to ``workers`` processes.

    Close this generator to stop them. Each process has two pipes of its own,
    and only the calling thread serves them, so a process that dies at its work
    closes its pipe and raises here. The pools of concurrent.futures can wait
    forever instead: on Python 3.9 even while they start.
    """
    if workers < 1:
        raise ValueError("workers must be at least 1")
    chunks = [paths[i:i + size] for i in range(0, len(paths), size)]
    waiting = iter(enumerate(chunks))
    context = multiprocessing.get_context("spawn")
    processes, busy, done = [], {}, {}

    def hand_out(tasks, answers):
        number, chunk = next(waiting, (None, None))
        if chunk:
            tasks.send(chunk)
            busy[answers] = number, tasks

    try:
        for _ in range(min(workers, len(chunks))):
            (tasks_out, tasks), (answers, answers_in) = context.Pipe(False), context.Pipe(False)
            process = context.Process(target=_scan_worker, args=(scan_fn, tasks_out, answers_in), daemon=True)
            process.start()
            processes.append(process)
            # The process now holds the only other ends, so its death closes them.
            tasks_out.close()
            answers_in.close()
            hand_out(tasks, answers)
        for number, chunk in enumerate(chunks):
            while number not in done:
                for answers in wait(list(busy)):
                    answered, tasks = busy.pop(answers)
                    try:
                        results, failure = answers.recv()
                        if not failure:
                            hand_out(tasks, answers)
                    except (EOFError, OSError) as lost:
                        raise RuntimeError("a scan process died") from lost
                    if failure:
                        error, where = failure
                        raise error from RuntimeError(f"in a scan process:\n{where}")
                    done[answered] = results
            yield from zip(chunk, done.pop(number))
    finally:
        for process in processes:
            process.kill()      # they only read
        for process in processes:
            process.join()


_REQUEST_KEY = re.compile(r"[^:#]+(?<!\.jsonl):[^:#]+")      # message:request, and not a uuid or file:line


def _lost_rows(rows, last, last_version, version):
    """The rows of ``last``, a Claude file's earlier result, that its new ``rows`` don't make up for.

    A log only grows, unless something replaces it: when a session sits in two
    project folders, one copy can be overwritten with the other, and what only
    this copy had is gone. Those requests were made and billed. A request
    counts as the last version of the scan that read it understood it, with
    the most that its records showed (dedupe_claude_rows). So each of these
    rows carries its version: [key, day, model, vector, version].

    Only the key of a request with both ids is the same wherever its records
    turn up. A record without one of them goes with its line, and so does a
    damaged one that an earlier scan gave a day or model that isn't a string.
    """
    def message(row):
        return str(row[0]).partition("#")[0].partition(":")[0]

    old = [[*row[:4], row[4] if len(row) > 4 else last_version] for row in last.get("rows", [])
           if all(isinstance(field, str) for field in row[:3])]
    requests = {message(row) for row in old if _REQUEST_KEY.fullmatch(row[0])}
    here = {repr([*row]) for row in rows}
    read = {message(row) for row in rows}
    return [row for row in old if message(row) in requests
            and (repr(row[:4]) not in here if row[4] == version else message(row) not in read)]


class _Results(Mapping):
    """{path: result} of a client. Each result is read from the cache when it's asked for."""

    def __init__(self, con, client):
        self._con, self._client = con, client

    def __len__(self):
        return self._con.execute("SELECT COUNT(*) FROM files WHERE client = ?", (self._client,)).fetchone()[0]

    def __iter__(self):
        return iter([path for path, in self._con.execute("SELECT path FROM files WHERE client = ?", (self._client,))])

    def __getitem__(self, path):
        found = self._con.execute(
            "SELECT result, algo, present FROM files WHERE path = ? AND client = ?", (path, self._client)).fetchone()
        if not found:
            raise KeyError(path)
        return {**json.loads(found[0]), "_cache": {"algo": found[1], "present": bool(found[2])}}


def _scan_with_cache(con, client, files, scan_fn, workers=8, algo=1, *, may_open, closed=None):
    """Return {path: result} for all files, using and refreshing the cache.

    Claude's results stay in the cache until they're asked for (_Results). All
    at once, they took 10 GB of memory on 2027-01-01.

    A cache row hits only when size, mtime, AND algo version all match, so
    accounting-rule changes rescan every still-present file. Rotated files
    keep serving whatever algo version they were last scanned with (best
    available — their bytes are gone). So do the requests that a Claude file
    has lost since its last scan (_lost_rows).

    ``may_open`` holds the paths that access.py lets us open. Any other file
    keeps its last result, if there is one, and once it has changed it's
    treated like a rotated one. ``closed``, a set, collects those on disk.
    """
    cached = {
        p: (sz, mt, a)
        for p, sz, mt, a in con.execute(
            "SELECT path, size, mtime, algo FROM files WHERE client = ?",
            (client,),
        )
    }
    todo = []
    stored = _Results(con, client)
    results = {}        # None: as stored
    on_disk = set(files)
    for p in files:
        try:
            st = os.stat(p)
        except OSError:
            on_disk.discard(p)      # gone since the listing
            continue
        if closed is not None and p not in may_open:
            closed.add(p)
        hit = cached.get(p)
        if (
            hit
            and hit[0] == st.st_size
            and abs(hit[1] - st.st_mtime) < 1e-6
            and hit[2] == algo
        ):
            results[p] = None
        elif p in may_open:
            todo.append((p, st.st_size, st.st_mtime))
        else:
            on_disk.discard(p)

    if todo:
        with closing(_scan_files(scan_fn, [t[0] for t in todo], workers)) as scanned:
            for n, ((p, size, mtime), (_path, res)) in enumerate(zip(todo, scanned), 1):
                if res is None:
                    on_disk.discard(p)      # it can't be read, so its last result stays
                else:
                    if client == "claudecode" and p in cached:
                        res["rows"] += _lost_rows(res["rows"], stored[p], cached[p][2], algo)
                    results[p] = res if client == "codex" else None     # a Codex result has more than is stored
                    con.execute(
                        "INSERT OR REPLACE INTO files "
                        "(path, stem, client, size, mtime, present, result, algo) "
                        "VALUES (?, ?, ?, ?, ?, 1, ?, ?)",
                        # Reconciliation derives a Codex file's requests anew each time.
                        (p, Path(p).stem, client, size, mtime,
                         json.dumps({k: v for k, v in res.items() if k != "events"}), algo),
                    )
                    res["_cache"] = {"algo": algo, "present": True}
                if n % SAVE_EVERY == 0:
                    con.commit()    # a new algo reads every file, and a stopped scan goes on from here
        con.commit()

    # Rotated/archived files: keep cached results, marked absent.
    con.executemany(
        "UPDATE files SET present = ? WHERE path = ?",
        [(1 if p in on_disk else 0, p) for p in cached],
    )
    con.commit()
    if client == "claudecode":
        return stored
    return {p: results.get(p) or stored[p] for p in dict.fromkeys([*results, *cached])}


# ─────────────────────────────────────────────────────────
# Codex sessions across files
# ─────────────────────────────────────────────────────────
def _codex_files(results):
    """{label: (path, result, repeated)}: every session once, in however many files.

    One thread can sit in several files: in two homes, in a backup under
    another name, or in the cached row of a file that moved. Copies hold the
    same counters with the same timestamps. The best file counts in full.
    Another one repeats it up to the last counter they share (``repeated``
    counters), and what follows is its own: both can have been continued.
    Files of one thread that share no counter are parts of it, and all count:
    ``thread/revert`` goes on in a new file. A thread without counters is kept
    too, because it can still be someone's parent.
    """
    def availability(path, result):
        # Content ranks before home names, so relocating identical rollouts
        # does not change accounting.
        cache, stream = result.get("_cache", {}), result.get("token_stream", [])
        thread = result.get("meta", {}).get("session_id")
        return (bool(cache.get("present", os.path.exists(path))),
                cache.get("algo", CODEX_SCAN_ALGO if stream else 0),
                bool(thread) and thread in Path(path).stem,
                len(stream))

    def tokens(_path, result):
        return sum(sum(v) for models in result.get("daily", {}).values()
                   for v in models.values())

    def content(path, result):
        return json.dumps({k: v for k, v in result.items() if not k.startswith("_")},
                          sort_keys=True), Path(path).stem

    def better_first(a, b):
        # Moved homes leave many duplicate cache paths. Usually availability
        # or scanner version settles the choice; serializing both complete
        # histories just to compare that first field is needlessly expensive.
        for measure in (availability, tokens, content):
            x, y = measure(*a), measure(*b)
            if x != y:
                return -1 if x > y else 1
        return 0

    # Scans before v3 kept no thread id. Their rows go with the file of that name.
    named = {Path(path).stem: result["meta"]["session_id"] for path, result in results.items()
             if result.get("meta", {}).get("session_id")}
    threads = defaultdict(list)
    for path, result in results.items():
        thread, stem = result.get("meta", {}).get("session_id"), Path(path).stem
        if thread or result.get("daily") or result.get("token_stream"):
            threads[thread or named.get(stem, stem)].append((path, result))
    files = {}
    for thread in sorted(threads):
        copies = threads[thread]
        if len(copies) > 1:
            copies = sorted(copies, key=cmp_to_key(better_first))
        seen, totals = set(), {}  # counters so far, and {stem: their totals}
        for path, result in copies:
            stem, counters, repeated = Path(path).stem, [], 0
            if len(copies) > 1:
                counters = [(event[0], tuple(event[2])) for event in result.get("token_stream", [])]
                repeated = next((i for i in range(len(counters), 0, -1)
                                 if counters[i - 1] in seen), 0)
            older = _from_older_scan(result)
            if repeated and (older or repeated == len(counters)):
                continue
            # Codex can stamp a file's lines anew when it converts it. Under the
            # same name, totals alone show that a file adds nothing.
            if stem in totals and not repeated and (
                    older or all(total in totals[stem] for _ts, total in counters)):
                continue
            seen.update(counters)
            totals.setdefault(stem, set()).update(total for _ts, total in counters)
            files[path if stem in files else stem] = (path, result, repeated)
    return files


def _codex_file_id(stem, meta):
    """The id that ``history_base`` uses for a file, if its name still shows it.

    That is the thread's id, except after a revert: ``thread/revert`` keeps the
    thread id and goes on in rollout-<time>-<thread id>_<file id>.
    """
    thread = meta.get("session_id")
    _before, named_after_thread, rest = stem.partition(thread)
    if named_after_thread:
        return rest[1:] if rest.startswith("_") else thread
    # Under another name, a file that refers to an earlier one may be a revert.
    return None if meta.get("history_base") else thread


def _codex_base_totals(meta, by_file, seen=()):
    """The counter values a file can have taken over at its ``history_base``.

    Paginated forks and reverts copy nothing. They name an earlier file and
    the first line of it they do not inherit, and continue from the last
    counter before that line. If that file has none there, its own
    ``history_base`` leads further back, down to a thread that started from
    zero. Empty if the file is gone or ends before that line; two values if two
    copies of it went on separately.
    """
    base = meta.get("history_base")
    if not base or meta.get("starts_at_zero"):
        return {(0, 0, 0)}
    if None in base or tuple(base) in seen:
        return set()
    file_id, end = base
    totals = set()
    for source in by_file.get(file_id, []):
        if (_from_older_scan(source) or source["meta"].get("unreadable")
                or (source["meta"].get("end") or 0) < end):
            continue
        before = next((event for event in reversed(source["token_stream"])
                       if event[6] is not None and event[6] < end), None)
        totals |= {tuple(before[2])} if before else _codex_base_totals(
            source["meta"], by_file, (*seen, tuple(base)))
    return totals


def _with_earlier_files(files, by_file):
    """(these files and those their ``history_base`` leads back to, all there)."""
    found, waiting, all_there = {}, list(files), True
    while waiting:
        result = waiting.pop(0)
        if id(result) not in found:
            found[id(result)] = result
            base = result["meta"].get("history_base")
            earlier = by_file.get(base[0], []) if base else []
            all_there = all_there and bool(earlier or not base)
            waiting += earlier
    return list(found.values()), all_there


def reconcile_codex_results(results, *, audit=None):
    """Reconcile every child against all available parent streams at once.

    {label: (path, result)}, one entry per file that counts. The label is the
    file's stem, or its path if another file already has that stem.
    """
    files = _codex_files(results)
    by_id, by_file = defaultdict(list), defaultdict(list)
    for path, result, _repeated in files.values():
        thread = result.get("meta", {}).get("session_id")
        if thread and "token_stream" in result and result["meta"].get("identified", True):
            by_id[thread].append(result)
            by_file[_codex_file_id(Path(path).stem, result["meta"])].append(result)
    reconciled = {}
    for label, (path, result, repeated) in files.items():
        # Old cache-only rows cannot be repaired from absent source bytes.
        # Keep their published measurements and report them as unverified.
        if result.get("token_stream") and not _from_older_scan(result):
            meta = result["meta"]
            parents, all_there = _with_earlier_files(
                [parent for parent_id in meta.get("parent_ids", [])
                 for parent in by_id.get(parent_id, []) if parent is not result], by_file)
            base_totals = () if not meta.get("history_base") or meta.get("starts_at_zero") else (
                _codex_base_totals(meta, by_file))
            result = _reconcile_codex_result(result, parents, base_totals, repeated, all_there, audit)
        reconciled[label] = (path, result)
    # Indexes are only a runtime acceleration and never enter cache/output.
    for _path, result, _repeated in files.values():
        result.pop("_totals", None)
    return reconciled


# ─────────────────────────────────────────────────────────
# Origin classification (human vs automated), via the Logpile ledger.
# ─────────────────────────────────────────────────────────
def read_logpile(query, params=()):
    """The rows of a query on logpile.db, or None after saying why.

    It writes nothing, not even the files SQLite keeps beside a WAL database.
    A sync that ends normally removes those, and then ``mode=ro`` alone can't
    open it. While no -wal file holds anything, the database file is complete
    and is read as it stands (``immutable``). If that changes during the
    query, the answer doesn't count and the query runs again.
    """
    wal = Path(f"{LOGPILE_DB}-wal")

    def state():
        file = LOGPILE_DB.stat()
        try:
            waiting = wal.stat().st_size
        except FileNotFoundError:
            waiting = 0
        return waiting, file.st_ino, file.st_size, file.st_mtime_ns

    for attempt in range(3):
        time.sleep(2 * attempt)
        try:
            before = state()
            complete = before[0] == 0
            how = "immutable=1" if complete else "readonly_shm=1"
            with closing(sqlite3.connect(f"{LOGPILE_DB.as_uri()}?mode=ro&{how}", uri=True, timeout=30)) as con:
                rows = con.execute(query, params).fetchall()
            if not complete or state() == before:
                return rows
            reason = "it changed during the query"
        except (sqlite3.Error, OSError) as error:
            reason = f"{type(error).__name__}: {error}"
    print(f"  (logpile.db can't be read: {reason})")
    return None


def load_origin_map(cache_con=None):
    """{session_stem: 'human'|'automated'} from logpile.db.

    If the ledger can't be read, fall back to the last successful copy in the
    scan cache (which also preserves origins for sessions the ledger later
    drops).
    """
    rows = read_logpile("SELECT session_id, session_origin FROM sessions")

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
    return "automated" if HOME / LOGINS in Path(path).parents else "human"


# ─────────────────────────────────────────────────────────
# Aggregation
# ─────────────────────────────────────────────────────────
def _snapshot_rank(day, origin, model, v):
    """Total order on one request's records: the most complete one wins.

    A request's records are its stream snapshots (the message_start
    placeholder with output_tokens~1, then normally the billed final) plus copies
    in other files — verbatim resume copies, and occasionally truncated
    ones carrying only part of the usage. The billed final dominates the
    others componentwise (true for all but 2 of the 808,763 requests
    whose records differ in the 2026-12-30 scan cache), so the largest
    token total picks it. The trailing fields only break exact ties,
    making the pick independent of file and line order; an identical
    record present in both a human- and an automated-origin file counts
    as "human" (the larger string).
    """
    return (sum(v), v[4], tuple(v), day, model, origin)


def _most_complete(a, b):
    """The most that two records of one request show, whichever of them shows it.

    A deleted file keeps its last scan, and before v3 that missed the cache
    writes after an advisor's call. So an old record can have all the output
    and a truncated copy all the cache writes. Of two equal totals of cache
    writes, the one with more at the 1-hour rate counts: without a split,
    all of them would be at the 5-minute rate.
    """
    writes = max(a[1:3], b[1:3], key=lambda split: (sum(split), split[1]))
    return [max(a[0], b[0]), *writes, max(a[3], b[3]), max(a[4], b[4])]


class _Requests(Mapping):
    """{key: (day, origin, model, vector)}, packed: there were 6.8 million on 2027-01-01.

    What is packed is the number of the kind (day, origin and model), the
    vector of the most complete record, and, if that's more, the most that the
    records show.
    """

    def __init__(self):
        self._packed, self._numbers, self._kinds = {}, {}, []
        self._elsewhere = set()     # keys that no file below CLAUDE_ROOT has

    def __len__(self):
        return len(self._packed)

    def __iter__(self):
        return iter(self._packed)

    def __getitem__(self, key):
        number, *v = marshal.loads(self._packed[key])
        return (*self._kinds[number], v[N_FIELDS:] or v)

    def add(self, rows, origin, in_main_home):
        """Count the rows of one file."""
        packed, numbers, elsewhere = self._packed, self._numbers, self._elsewhere
        for key, day, model, v, *_ in rows:
            kind = day, origin, model
            number = numbers.get(kind)
            if number is None:
                number = numbers[kind] = len(numbers)
                self._kinds.append(kind)
            new, old = marshal.dumps((number, *v), 2), packed.get(key)
            if old is None:
                packed[key] = new
                if not in_main_home:
                    elsewhere.add(key)
                continue
            if in_main_home:
                elsewhere.discard(key)
            if new != old:
                packed[key] = self._merged(old, number, v)

    def _merged(self, old, number, v):
        cur_number, *cur = marshal.loads(old)
        cur, most = cur[:N_FIELDS], cur[N_FIELDS:] or cur
        if v != cur:
            most = _most_complete(most, v)
        day, origin, model = self._kinds[number]
        cur_day, cur_origin, cur_model = self._kinds[cur_number]
        if _snapshot_rank(day, origin, model, v) > _snapshot_rank(cur_day, cur_origin, cur_model, cur):
            cur_number, cur = number, v
        return marshal.dumps((cur_number, *cur, *(most if most != cur else ())), 2)

    def only_in_other_homes(self):
        """The requests that no file below CLAUDE_ROOT has, in the same order."""
        return {key: self[key] for key in self if key in self._elsewhere}


def dedupe_claude_rows(claude_results, origin_for_path):
    """Global dedup of scanned Claude rows: one record per request.

    {key: (day, origin, model, vector)} for each (message.id, requestId):
    day, origin and model of the most complete record (_snapshot_rank) and
    the most that its records show (_most_complete). Until 2026-09-28
    the LAST record in path-then-line order won, which picked a truncated
    resume copy over the billed record whenever the copy's file sorted
    later (July 2026: -$40 at list prices).
    """
    picked, main = _Requests(), os.path.join(CLAUDE_ROOT, "")
    for path in sorted(claude_results):
        res = claude_results[path]
        if res:
            picked.add(res.get("rows", []), origin_for_path(path), path.startswith(main))
    return picked


def aggregate_claude(picked, daily):
    """Add each deduplicated request's vector to daily[day][origin]['claude'].

    A day's vector no longer shows how long each prompt was, so what a long
    prompt costs on top of the ordinary rates is added up here.
    """
    surcharges = getattr(daily, "claude_surcharges", None)
    for day, origin, model, v in picked.values():
        if surcharges is not None and _price_tier(model) in LONG_PROMPT_RATES:
            surcharges[day][origin][model] += (
                cost_usd(model, v, day, sum(v[:4])) - cost_usd(model, v, day))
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
        self.claude_surcharges = defaultdict(lambda: defaultdict(lambda: defaultdict(float)))
        self.accounting = {"codex": {"unresolvedFiles": 0, "unresolvedTokens": 0,
                                     "legacyCacheOnlyTokens": 0, "closedFiles": 0},
                           "claude": {"closedFiles": 0}}


def _load_codex_index(settled=()):
    """{thread: its rows} of the runs that codex_index.py counted: [day, model, group, vector].

    Threads in ``settled`` are left out: the settled history has their requests.

    The public file holds their sum, the private one names the threads. One
    without the other, or two that don't match, stop the build.
    """
    try:
        index = json.loads(CODEX_INDEX.read_text())
    except FileNotFoundError:
        return {}
    private = CACHE_DB.with_name("indexed-threads.json").read_bytes()
    if hashlib.sha256(private).hexdigest() != index["stamp"]["threads_sha256"]:
        raise ValueError("indexed-threads.json was not made with this codex_index.json")
    threads, total = json.loads(private), defaultdict(lambda: [0] * N_FIELDS)
    for rows in threads.values():
        for day, model, group, vector in rows:
            if (len(vector) != N_FIELDS or any(type(n) is not int or n < 0 for n in vector)
                    or group not in ("human", "automated") or date.fromisoformat(day).isoformat() != day):
                raise ValueError("invalid row in indexed-threads.json")
            total[day, model, group] = [a + b for a, b in zip(total[day, model, group], vector)]
    if sorted([*key, vector] for key, vector in total.items()) != sorted(index["rows"]):
        raise ValueError("codex_index.json is not the sum of its threads")
    return {thread: rows for thread, rows in threads.items() if thread not in settled}


def _is_counted(total):
    """Whether the settled history has any use of a file. After a reset its total isn't known (None)."""
    return total is None or any(total)


def _is_indexed(path, result, indexed):
    """Whether a session file belongs to a thread that the index counts, by any id in its name or by its first line.

    A settled thread's file can begin with the first line of its parent, so there only the name counts.
    """
    ids = {found.group() for found in _UUID.finditer(Path(path).stem)}
    if not ("_settled" in result and _is_counted(result["_settled"])):
        ids.add((result.get("meta") or {}).get("session_id"))
    return bool(ids & indexed.keys())


def aggregate_codex(results, daily, origin_map, indexed=None):
    """Price reconciled requests before adding them to existing daily buckets.

    ``indexed`` holds the threads that Codex's index counts (_load_codex_index).

    The returned per-file results support private reconciliation audits;
    only aggregate uncertainty counts are exposed by the build.
    """
    reconciled = reconcile_codex_results(results)
    accounting = getattr(daily, "accounting", {}).get("codex")
    costs = getattr(daily, "codex_costs", None)
    if indexed:
        for rows in indexed.values():
            for day, model, group, vector in rows:
                bucket = daily[day][group]["codex"][model]
                for i, value in enumerate(vector):
                    bucket[i] += value
                costs[day][group][model] += cost_usd(model, vector, day)
        # Session files can come back, from a backup for example. The index has
        # the whole total of their threads, so they are only reported.
        returned = {label for label, (path, result) in reconciled.items() if _is_indexed(path, result, indexed)}
        reconciled = {label: found for label, found in reconciled.items() if label not in returned}
        accounting["estimatedTokens"] = sum(sum(row[3]) for rows in indexed.values() for row in rows)
        accounting["returnedFiles"] = len(returned)
    for path, result in reconciled.values():
        origin = _codex_origin(Path(path).stem, result.get("meta"), origin_map)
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


def _codex_thread(stem, meta):
    """A file's thread id. Without its first line, a fork's metadata is its parent's, so its name decides."""
    named, thread = _UUID.search(stem), meta.get("session_id")
    if thread and (meta.get("identified", True) or not named):
        return thread
    return named.group() if named else stem


def _add_codex_history(results, daily):
    """Add the public vectors and mark any returning files before reconciliation.

    Returns the results that still count from the cache, and the threads that the history counts.
    """
    try:
        history = json.loads(CODEX_HISTORY.read_text())
    except FileNotFoundError:
        return results, set()
    stamp = history["stamp"]
    private = CACHE_DB.with_name("settled.json").read_bytes()
    if hashlib.sha256(private).hexdigest() != stamp["settled_sha256"]:
        raise ValueError("settled.json was not made with this Codex history")
    settled = json.loads(private)
    accounting = daily.accounting["codex"]
    accounting["unresolvedFiles"] += stamp["unresolved_files"]
    accounting["unresolvedTokens"] += sum(stamp["unresolved"].values())
    accounting["legacyCacheOnlyTokens"] += stamp["legacy"]
    tokens = 0
    for day, model, group, long, vector in history["rows"]:
        if (len(vector) != N_FIELDS or not isinstance(long, bool) or date.fromisoformat(day).isoformat() != day
                or not isinstance(model, str) or group not in ("human", "automated")
                or any(type(n) is not int or n < 0 for n in vector)):
            raise ValueError("invalid Codex history row")
        tokens += sum(vector)
        bucket = daily[day][group]["codex"][model]
        for i, n in enumerate(vector):
            bucket[i] += n
        size = LONG_CONTEXT_INPUT_THRESHOLD + 1 if long else None
        daily.codex_costs[day][group][model] += cost_usd(model, vector, day, size)
    if tokens != sum(sum(months.values()) for months in stamp["tokens"].values()):
        raise ValueError("incomplete Codex history")
    threads = {key.split("_")[0] for key in settled}
    counted = {key.split("_")[0] for key, total in settled.items() if _is_counted(total)}
    live = {}
    for path, result in results.items():
        if result["_cache"]["algo"] >= CODEX_HISTORY_VERSION:
            meta = result.get("meta", {})
            thread = _codex_thread(Path(path).stem, meta)
            key = _settled_key(Path(path).stem, thread, meta)
            if thread in threads and (key is None or key in settled):
                result = dict(result, _settled=settled.get(key))
            live[path] = result
    return live, counted


def _settled_key(stem, thread, meta):
    """What settled.json calls a file: its thread, or <thread>_<file id> after a revert, which begins a file of its own.

    None for a file after a revert whose name isn't the one that Codex gave it. It could be a settled one or a new one.
    """
    file = _codex_file_id(stem, {**meta, "session_id": thread})
    if file == thread:
        return thread
    return f"{thread}_{file}" if file and _UUID.fullmatch(file) else None


def _folders(folder, layout):
    """The folders at ``layout``, a list of names or patterns, below ``folder``.

    None is reached through a link: access.py may know its files by their own path only.
    A folder that can't be read, or goes meanwhile, has none.
    """
    if not layout:
        return [folder]
    try:
        with os.scandir(folder) as entries:
            inside = [entry.path for entry in entries
                      if fnmatchcase(entry.name, layout[0]) and entry.is_dir(follow_symlinks=False)]
    except OSError:
        return []
    return [found for each in inside for found in _folders(each, layout[1:])]


def _claude_roots():
    """The folders with Claude Code's session files: ~/.claude/projects and the same one in its other homes."""
    layouts = (f"{LOGINS}/*/projects", f"{COWORK}/*/*/local_*/.claude/projects",
               f"{COWORK}/*/*/agent/local_*/.claude/projects")
    return [CLAUDE_ROOT, *(root for layout in layouts for root in _folders(HOME, layout.split("/")))]


def session_files():
    """{client: paths} of every session file that holds usage."""
    return {"codex": _list_files(CODEX_ROOTS), "claude": _list_files(_claude_roots()),
            "antigravity": antigravity.files()}


def extract_daily(workers: int = 8):
    """Full extraction, always publishable with additive accounting metadata."""
    files = session_files()
    return _extract_daily(files, set(openable(sum(files.values(), []))), workers)


def _extract_daily(files, may_open, workers):
    """extract_daily() for a caller that has asked access.py about these files."""
    con = _cache_conn()
    origin_map = load_origin_map(con)
    daily = DailyUsage()
    closed = {"codex": set(), "claude": set()}
    codex_results = _scan_with_cache(
        con, "codex", files["codex"], scan_codex_file, workers,
        algo=CODEX_SCAN_ALGO, may_open=may_open, closed=closed["codex"],
    )
    codex_results, settled = _add_codex_history(codex_results, daily)
    aggregate_codex(codex_results, daily, origin_map, _load_codex_index(settled))
    del codex_results       # Claude's requests need the memory
    claude_results = _scan_with_cache(
        con, "claudecode", files["claude"], scan_claude_file, workers,
        algo=CLAUDE_SCAN_ALGO, may_open=may_open, closed=closed["claude"],
    )
    for client, paths in closed.items():
        daily.accounting[client]["closedFiles"] = len(paths)
    con.execute("BEGIN")    # all results as they are now, even if another refresh has new ones meanwhile
    picked = dedupe_claude_rows(claude_results, lambda p: _claude_origin(p, origin_map))
    con.commit()
    aggregate_claude(picked, daily)
    conversations, unread = antigravity.read(con, files["antigravity"], may_open)
    antigravity.add(conversations, daily)
    daily.accounting["antigravity"] = {
        "closedFiles": sum(map(os.path.exists, set(files["antigravity"]) - may_open)), "unreadFiles": unread}
    con.close()
    _merge_seed(daily, picked.only_in_other_homes())
    return daily


def _merge_seed(daily, elsewhere={}):
    """Fold in ledger-known Claude history where the ledger knows more.

    Arbitration is per DAY, wholesale: if the seed's (Logpile ledger's)
    total Claude tokens for a day exceed what the scan found, that day's
    Claude buckets are replaced entirely with the seed's. Day-level
    arbitration is required because the two sources bucket models
    differently — the ledger attributes a whole session's usage to one
    model while the scan splits by per-message model — so per-model
    comparison would double-count the same tokens across model cells.
    Scan-won days keep usage the ledger excludes (private sessions).

    ``elsewhere`` has the requests in ``daily`` that only Claude Code's other
    homes have. The ledger read ~/.claude/projects only, and on 2027-01-01
    none of these requests up to its last day was among those it has read. So
    they don't count in the comparison, and come on top of the ledger's day.
    """
    if not SEED_PATH.exists():
        return
    try:
        seed = json.loads(SEED_PATH.read_text())
    except (OSError, json.JSONDecodeError):
        return
    extra = defaultdict(dict)
    for key, row in elsewhere.items():
        extra[row[0]][key] = row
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
        scanned_total -= sum(sum(v) for *_, v in extra[day].values())
        if seed_total > scanned_total:
            for o in ("human", "automated"):
                daily[day][o]["claude"].clear()
            # The ledger's day has no request sizes.
            getattr(daily, "claude_surcharges", {}).pop(day, None)
            for (origin, model), v in seed_cells.items():
                daily[day][origin]["claude"][model] = v
            aggregate_claude(extra[day], daily)
