#!/usr/bin/env python3
"""Build usage.json for maxghenis.com/usage.

Data source: raw Claude Code and Codex session JSONL on this machine,
processed by extract.py (see its docstring for the accounting rules).
Headlines: usage is dated to when each API call happened (per-event
timestamps, UTC), Codex history that a fork, spawned child or reverted
thread inherits is not counted again, Codex counter resets are
summed as billing epochs, Claude messages are deduplicated across
resumed session files, and Claude cache-creation tokens are captured and
priced. Every model is priced at its own generation's list rates
(extract.PRICING); a model with no listed rate is published at $0 and
named under pricing.unpriced rather than borrowing a neighbour's price.
A scan cache plus a one-time seed from the Logpile ledger keep
months alive after the CLIs rotate their on-disk transcripts.

Dollar figures use public API list prices (standard tier; no Batch/Flex
modifiers). Codex events use the rate for their UTC date and a per-request
long-context premium where applicable. Remaining uncertainty is published
under accounting.codex; it never blocks the build. See RECONCILIATION.md
for comparisons with ccusage and the retained legacy cache.

Output schema (daily buckets unchanged; additive pricing/accounting metadata):
{
  "generatedAt": ISO8601,
  "dateRange": {start, end},
  "daily": [ {date, human:{claude,codex,other}, automated:{claude,codex,other}} ],
            each client bucket = {tokens, cost, msgs, prompts}
  "summary": {week, month, lifetime},
  "byModel": [ {client, model, priceSource, human:{tokens,cost},
                automated:{tokens,cost}, all:{tokens,cost}} ],
  "byModelDaily": [ {client, model, days: [[date, human tokens, human cost,
                automated tokens, automated cost], ...]} ],
  "pricing": {note, models:[...], unpriced:[{client, model, tokens}]},
  "accounting": {codex:{unresolvedFiles, unresolvedTokens, legacyCacheOnlyTokens,
                        closedFiles, estimatedTokens, returnedFiles}, claude:{closedFiles},
                 antigravity:{closedFiles, unreadFiles}},
  "leaderboards": {tokscale, straude}
}
"""

from __future__ import annotations

import json
import glob
import os
import sys
import urllib.request
from datetime import datetime, date, timedelta, timezone
from pathlib import Path
from collections import Counter, defaultdict
from itertools import chain
from zoneinfo import ZoneInfo

from access import openable
from extract import (
    HUMAN_ORIGINS,
    N_FIELDS,
    RATE_CHANGES,
    PRICING,
    _cache_conn,
    cost_usd,
    _extract_daily,
    read_logpile,
    resolve_price,
    session_files,
)

USERNAME = "maxghenis"


def _fmt_tokens(n: int) -> str:
    for unit, scale in (("B", 1e9), ("M", 1e6), ("K", 1e3)):
        if n >= scale:
            return f"{n / scale:.2f}{unit}"
    return str(n)


def _bucket():
    return {"tokens": 0, "cost": 0.0, "msgs": 0, "prompts": 0}


# ─────────────────────────────────────────────────────────
# Real user-typed prompts (independent of token accounting; covers the
# full Claude Code history-file retention, which reaches back further
# than the per-project session files).
# ─────────────────────────────────────────────────────────
_CLAUDE_SKIP_DISPLAY = {"/clear", "/compact", "exit", "exit0", "exit1"}


def prompt_files():
    """(Claude's prompt history, Claude session files, Codex session files)."""
    history = Path.home() / ".claude" / "history.jsonl"
    claude = glob.glob(
        str(Path.home() / ".claude" / "projects" / "**" / "*.jsonl"),
        recursive=True,
    )
    codex = sorted(
        glob.glob(
            str(Path.home() / ".codex" / "sessions" / "**" / "*.jsonl"),
            recursive=True,
        )
    ) + sorted(
        glob.glob(str(Path.home() / ".codex" / "archived_sessions" / "*.jsonl"))
    )
    return [str(history)] if history.exists() else [], claude, codex


def read_sessions(workers=4):
    """(usage by day, prompts by date), asking access.py once about every file.

    If there is no prompt source, or a client has some and all are closed, the
    rules have most likely failed, and this stops before anything is published.
    """
    files, prompts = session_files(), prompt_files()
    history, claude, codex = prompts
    may_open = set(openable(dict.fromkeys([*sum(files.values(), []), *history, *claude, *codex])))
    sources = [paths for paths in (history + claude, codex) if paths]
    if not sources or any(may_open.isdisjoint(paths) for paths in sources):
        raise RuntimeError("no file with a client's prompts may be opened, so nothing is published")
    daily = _extract_daily(files, may_open, workers)
    # The two listings can differ by a file made in between, so count over both.
    for client, paths in (("codex", codex), ("claude", history + claude)):
        closed = {*files[client], *paths} - may_open
        daily.accounting[client]["closedFiles"] = sum(map(os.path.exists, closed))
    return daily, _count_prompts(prompts, may_open)


def parse_real_user_prompts():
    """Walk Claude Code + Codex sources for real user-typed prompts.

    Returns {date: {"claude": int, "codex": int}}. No day falls below what an
    earlier run counted (see _count_prompts).

    Claude: union (max per day) of ~/.claude/history.jsonl and the
    per-project session files. Codex: user_message events in session JSONL,
    skipping automated exec / subagent sessions.
    """
    files = prompt_files()
    return _count_prompts(files, set(openable(path for paths in files for path in paths)))


def _count_prompts(files, may_open):
    """parse_real_user_prompts() for a caller that has asked access.py about these files.

    Session files get deleted, compressed, moved and closed. So the scan cache
    keeps the highest count that each day has had, and that is what counts.
    """
    history, claude, codex = files
    con = _cache_conn()
    try:
        saved = {path: ((size, mtime, algo), days) for path, size, mtime, algo, days in con.execute(
            "SELECT path, size, mtime, algo, days FROM prompt_files")}

        def prompts_in(paths, count):
            return _prompts_in(con, saved, [p for p in paths if p in may_open], count)

        found = {
            # The larger of the two: each can hold prompts that the other has lost.
            "claude": prompts_in(history, _history_prompts) | prompts_in(claude, _claude_prompts),
            "codex": prompts_in(codex, _codex_prompts),
        }
        con.executemany(
            "INSERT INTO prompt_days VALUES (?, ?, ?) ON CONFLICT (client, day) "
            "DO UPDATE SET prompts = excluded.prompts WHERE excluded.prompts > prompts",
            [(client, day, n) for client, days in found.items() for day, n in days.items()])
        con.commit()
        daily = defaultdict(lambda: {"claude": 0, "codex": 0})
        for client, day, n in con.execute("SELECT client, day, prompts FROM prompt_days"):
            daily[day][client] = n
        return daily
    finally:
        con.close()


PROMPT_ALGO = 1  # raise it when a counting rule below changes, so that every file is read again
SAVE_EVERY = 2000


def _prompts_in(con, saved, files, count):
    """{day: prompts} in these files, reading only the new and changed ones."""
    found, read = {}, 0
    for path in files:
        try:
            known, days = saved.get(path, (None, None))
            stat = os.stat(path)
            if known == _version(stat):
                days = json.loads(days)
            else:
                with open(path, encoding="utf-8", errors="replace") as f:
                    stat = os.fstat(f.fileno())  # of this very file, before it's read
                    days = count(f)
                con.execute("INSERT OR REPLACE INTO prompt_files VALUES (?, ?, ?, ?, ?)",
                            (path, *_version(stat), json.dumps(days)))
                read += 1
                if read % SAVE_EVERY == 0:
                    con.commit()  # a first run reads every file, so keep what it has done
        except OSError:
            continue
        if days:
            found[path] = stat, days
    con.commit()
    total = Counter()
    for path, (stat, days) in found.items():
        # A file that has moved in the meantime may have been counted in its new place too.
        try:
            if os.path.samestat(os.stat(path), stat):
                total.update(days)
        except OSError:
            continue
    return total


def _version(stat):
    return stat.st_size, stat.st_mtime, PROMPT_ALGO


def _records(lines):
    """The JSON objects among these lines.

    Not every .jsonl file in the clients' folders is a session: programs keep
    lists and other data there too. Such a line must not stop the page.
    """
    for line in lines:
        try:
            obj = json.loads(line)
        except (ValueError, RecursionError):  # damaged, empty, or nested too deeply
            continue
        if isinstance(obj, dict):
            yield obj


# Fixed, because a day keeps its highest count. If the days moved with the Mac's
# time zone, some prompts would end up counting on two of them.
HISTORY_ZONE = ZoneInfo("America/New_York")


def _history_prompts(lines):
    """{day: prompts} in Claude's prompt history."""
    counts = Counter()
    for obj in _records(lines):
        display = obj.get("display")
        if not isinstance(display, str) or not display.strip() or display.strip() in _CLAUDE_SKIP_DISPLAY:
            continue
        ts_ms = obj.get("timestamp", 0)
        try:
            d = datetime.fromtimestamp(ts_ms / 1000, HISTORY_ZONE).date()
        except Exception:
            continue
        counts[d.isoformat()] += 1
    return counts


def _claude_prompts(lines):
    """{day: prompts} in one Claude session file."""
    counts = Counter()
    for obj in _records(lines):
        if obj.get("type") != "user":
            continue
        if obj.get("isSidechain") or obj.get("userType") != "external":
            continue
        msg = obj.get("message")
        if not isinstance(msg, dict) or msg.get("role") != "user":
            continue
        content = msg.get("content", "")
        if isinstance(content, list) and all(
            isinstance(c, dict) and c.get("type") == "tool_result"
            for c in content
        ):
            continue
        if isinstance(content, str) and not content.strip():
            continue
        ts = obj.get("timestamp", "")
        try:
            d = datetime.fromisoformat(ts.replace("Z", "+00:00")).date()
        except Exception:
            continue
        counts[d.isoformat()] += 1
    return counts


def _codex_prompts(lines):
    """{day: prompts} in one Codex session file."""
    counts = Counter()
    header = next(lines, "")
    first = next(_records([header]), None)
    if first is None:
        return counts
    is_new_format = first.get("type") == "session_meta"
    if is_new_format:
        payload = first.get("payload")
        source = payload.get("source") if isinstance(payload, dict) else None
        if isinstance(source, dict) or source == "exec":
            return counts
        for obj in _records(lines):
            payload = obj.get("payload")
            if (
                obj.get("type") == "event_msg"
                and isinstance(payload, dict)
                and payload.get("type") == "user_message"
            ):
                ts = obj.get("timestamp", "")
                try:
                    d = datetime.fromisoformat(ts.replace("Z", "+00:00")).date()
                except Exception:
                    continue
                counts[d.isoformat()] += 1
    else:
        try:
            session_d = datetime.fromisoformat(
                first.get("timestamp", "").replace("Z", "+00:00")
            ).date()
        except Exception:
            return counts
        for obj in chain([first], _records(lines)):
            if obj.get("type") != "message" or obj.get("role") != "user":
                continue
            content = obj.get("content", [])
            is_wrapper = False
            has_text = False
            if isinstance(content, list):
                for c in content:
                    if not isinstance(c, dict):
                        continue
                    txt = c.get("text")
                    if not isinstance(txt, str):
                        continue
                    if txt.startswith("<environment_context>") or txt.startswith(
                        "<user_instructions>"
                    ):
                        is_wrapper = True
                        break
                    if txt.strip():
                        has_text = True
            if is_wrapper or not has_text:
                continue
            counts[session_d.isoformat()] += 1
    return counts


# ─────────────────────────────────────────────────────────
# Message counts, from the Logpile ledger (session-start-day attribution;
# counts only, not used for cost).
# ─────────────────────────────────────────────────────────
PAGE = Path(__file__).resolve().parent / "usage.json"


def read_msgs_by_day():
    rows = read_logpile(
        """
        SELECT substr(first_timestamp, 1, 10) AS day,
               source,
               session_origin AS origin,
               SUM(user_message_count + assistant_message_count) AS msgs
        FROM sessions
        WHERE username = ? AND first_timestamp IS NOT NULL AND first_timestamp != ''
        GROUP BY day, source, origin
        """,
        (USERNAME,),
    )
    if rows is None:
        print("  (keeping the message counts of the last page)")
        return {day["date"]: {group: {client: figures["msgs"] for client, figures in day[group].items()}
                              for group in ("human", "automated")}
                for day in json.loads(PAGE.read_text())["daily"]}
    out = defaultdict(lambda: {"human": defaultdict(int), "automated": defaultdict(int)})
    for day, source, origin, msgs in rows:
        client = "claude" if source == "claudecode" else "codex" if source == "codex" else "other"
        group = "human" if origin in HUMAN_ORIGINS else "automated"
        out[day][group][client] += msgs or 0
    return out


def fetch_leaderboards():
    """Fetch live tokscale ranks. Falls back to last-known values (with an
    asOf date) if the network call fails, so the build never breaks."""
    tokscale = {
        "url": "https://tokscale.ai/u/MaxGhenis",
        "rank": {},
        "users": None,
        "asOf": None,
    }

    def lookup(period):
        url = f"https://tokscale.ai/api/leaderboard?period={period}&limit=1000"
        req = urllib.request.Request(url, headers={"User-Agent": "usage-tracker"})
        with urllib.request.urlopen(req, timeout=15) as r:
            data = json.loads(r.read().decode())
        users = data.get("users", [])
        pg = data.get("pagination") or {}
        total = pg.get("totalUsers") or (data.get("stats") or {}).get("uniqueUsers")
        me = next(
            (u for u in users if str(u.get("username", "")).lower() == "maxghenis"),
            None,
        )
        return (me.get("rank") if me else None), total

    try:
        for period, key in (("week", "week"), ("month", "month"), ("all", "allTime")):
            rank, total = lookup(period)
            if rank is not None:
                tokscale["rank"][key] = rank
            if period == "all" and total:
                tokscale["users"] = total
        tokscale["asOf"] = datetime.now(timezone.utc).date().isoformat()
    except Exception as e:  # noqa: BLE001
        print(f"  (leaderboard fetch failed: {e}; using last-known)")
        tokscale["rank"] = {"month": 4, "allTime": 8}
        tokscale["users"] = 252
        tokscale["asOf"] = "2026-05-31"

    straude = {
        "url": "https://straude.com/u/maxghenis",
        "embedSvg": "https://straude.com/api/embed/maxghenis/svg",
    }
    return {"tokscale": tokscale, "straude": straude}


def _is_day(text):
    """Whether this is a day of the calendar, written like 2026-12-28."""
    try:
        return date.fromisoformat(text).isoformat() == text
    except (TypeError, ValueError):
        return False


def build(daily_usage, msgs_by_day, prompts_by_date, leaderboards):
    if not daily_usage:
        return None

    generated_at = datetime.now(timezone.utc)
    by_date: dict[str, dict] = {}
    by_model: dict[tuple, dict] = {}
    model_days: dict[tuple, dict] = {}

    for day, groups in daily_usage.items():
        if not _is_day(day):
            continue
        row = by_date.setdefault(
            day,
            {
                "human": {"claude": _bucket(), "codex": _bucket(), "other": _bucket()},
                "automated": {"claude": _bucket(), "codex": _bucket(), "other": _bucket()},
            },
        )
        for group, clients in groups.items():
            for client, models in clients.items():
                for model, v in models.items():
                    tokens = sum(v)
                    cost = None
                    if client == "codex":
                        cost = (
                            getattr(daily_usage, "codex_costs", {})
                            .get(day, {}).get(group, {}).get(model)
                        )
                    if cost is None:
                        # Legacy cache rows lack request context sizes.
                        cost = cost_usd(model, v, day)
                    if client == "claude":
                        cost += (
                            getattr(daily_usage, "claude_surcharges", {})
                            .get(day, {}).get(group, {}).get(model, 0.0)
                        )
                    b = row[group][client if client in row[group] else "other"]
                    b["tokens"] += tokens
                    b["cost"] += cost

                    mk = (client, model)
                    mrow = by_model.setdefault(
                        mk,
                        {
                            "human": {"tokens": 0, "cost": 0.0},
                            "automated": {"tokens": 0, "cost": 0.0},
                            "source": resolve_price(model)["source"],
                        },
                    )
                    mrow[group]["tokens"] += tokens
                    mrow[group]["cost"] += cost

                    used = model_days.setdefault(mk, {}).setdefault(day, {"human": [0, 0.0], "automated": [0, 0.0]})
                    used[group][0] += tokens
                    used[group][1] += cost

    for day, groups in msgs_by_day.items():
        row = by_date.get(day)
        if row is None:
            continue
        for group in ("human", "automated"):
            for client, n in groups[group].items():
                if client in row[group]:
                    row[group][client]["msgs"] += n

    for day, p in prompts_by_date.items():
        row = by_date.get(day)
        if row is None:
            continue
        row["human"]["claude"]["prompts"] = p.get("claude", 0)
        row["human"]["codex"]["prompts"] = p.get("codex", 0)

    for row in by_date.values():
        for group in ("human", "automated"):
            for client in ("claude", "codex", "other"):
                row[group][client]["cost"] = round(row[group][client]["cost"], 2)

    # Gap-fill one row per calendar day so the chart x-axis is linear.
    all_iso = sorted(by_date.keys())
    start_d = date.fromisoformat(all_iso[0])
    end_d = date.fromisoformat(all_iso[-1])
    daily_rows = []
    cur = start_d
    while cur <= end_d:
        iso = cur.isoformat()
        daily_rows.append(
            {
                "date": iso,
                **(
                    by_date.get(iso)
                    or {
                        "human": {"claude": _bucket(), "codex": _bucket(), "other": _bucket()},
                        "automated": {"claude": _bucket(), "codex": _bucket(), "other": _bucket()},
                    }
                ),
            }
        )
        cur += timedelta(days=1)

    def window(rows, start: date, end: date):
        out = {
            g: {
                "claude": _bucket(),
                "codex": _bucket(),
                "other": _bucket(),
                "total": _bucket(),
            }
            for g in ("human", "automated", "all")
        }
        for r in rows:
            d = date.fromisoformat(r["date"])
            if not (start <= d <= end):
                continue
            for group in ("human", "automated"):
                for client in ("claude", "codex", "other"):
                    src = r[group][client]
                    for dest in (out[group][client], out["all"][client]):
                        dest["tokens"] += src["tokens"]
                        dest["cost"] += src["cost"]
                        dest["msgs"] += src["msgs"]
                        dest["prompts"] += src["prompts"]
        for g in ("human", "automated", "all"):
            for client in ("claude", "codex", "other"):
                c = out[g][client]
                c["cost"] = round(c["cost"], 2)
                for f in ("tokens", "cost", "msgs", "prompts"):
                    out[g]["total"][f] += c[f]
            out[g]["total"]["cost"] = round(out[g]["total"]["cost"], 2)
        return out

    today = generated_at.date()
    summary = {
        "week": window(daily_rows, today - timedelta(days=6), today),
        "month": window(daily_rows, today - timedelta(days=29), today),
        "lifetime": window(daily_rows, start_d, max(end_d, today)),
    }

    by_model_out = []
    for (client, model), v in by_model.items():
        h, a = v["human"], v["automated"]
        by_model_out.append(
            {
                "client": client,
                "model": model,
                "priceSource": v["source"],
                "human": {"tokens": h["tokens"], "cost": round(h["cost"], 2)},
                "automated": {"tokens": a["tokens"], "cost": round(a["cost"], 2)},
                "all": {
                    "tokens": h["tokens"] + a["tokens"],
                    "cost": round(h["cost"] + a["cost"], 2),
                },
            }
        )
    by_model_out.sort(key=lambda r: -r["all"]["cost"])

    # What each model did on each day. The website adds up any stretch of days from this, a calendar year included.
    # Costs stay unrounded (ten decimals), so that a sum over many days rounds to the same cent as the totals here.
    by_model_daily = [
        {
            "client": row["client"],
            "model": row["model"],
            "days": [
                [day, v["human"][0], round(v["human"][1], 10), v["automated"][0], round(v["automated"][1], 10)]
                for day, v in sorted(model_days[row["client"], row["model"]].items())
                if v["human"][0] or v["automated"][0]
            ],
        }
        for row in by_model_out
    ]

    # Models with usage but no PRICING tier are published at $0 and listed
    # here, so a new model generation shows up instead of being silently
    # mispriced (see extract.resolve_price).
    unpriced = sorted(
        (
            {"client": client, "model": model,
             "tokens": v["human"]["tokens"] + v["automated"]["tokens"]}
            for (client, model), v in by_model.items()
            if v["source"] == "unpriced"
            and v["human"]["tokens"] + v["automated"]["tokens"] > 0
        ),
        key=lambda r: -r["tokens"],
    )

    pricing_models = [
        {
            "tier": k,
            "input": v["input"],
            "cached": v["cached"],
            "output": v["output"],
            **{name: v[rate] for name, rate in (("cacheWrite5m", "cw5m"), ("cacheWrite1h", "cw1h")) if rate in v},
            "source": v["source"],
        }
        for k in PRICING
        for v in [resolve_price(k, today)]
    ]

    return {
        "generatedAt": generated_at.isoformat(),
        "dateRange": {"start": start_d.isoformat(), "end": max(end_d, today).isoformat()},
        "daily": daily_rows,
        "summary": summary,
        "byModel": by_model_out,
        "byModelDaily": by_model_daily,
        "pricing": {
            "note": (
                "Costs computed at public API list prices (standard tier; "
                "no Batch/Flex modifiers). Usage is priced at the rates of its "
                "UTC date, with announced changes effective at UTC start of "
                "day. Codex requests also use OpenAI's long-context rates for each "
                "request above 272,000 input tokens on GPT-5.4/5.5/5.6 and "
                "GPT-6 to 6.3 tiers. Claude Haiku 5.5 requests with more than "
                "100,000 input tokens use its higher rates for long prompts. Codex cache writes are priced as plain input. "
                "Legacy cache rows without request context sizes use dated "
                "short-context rates and are reported under accounting.codex. "
                "Usage is dated to "
                "when each API call happened (per-message timestamps, UTC). "
                "Codex history that a fork, spawned child or reverted thread "
                "inherits is not counted again, and usage whose origin the "
                "session files cannot prove is reported under "
                "accounting.codex; genuine counter resets are summed as billing "
                "epochs; Claude API requests are deduplicated across stream "
                "snapshots and resumed sessions by (message id, request id), "
                "keeping the most complete record; Claude cache-creation "
                "(write) tokens are captured and priced at 5m/1h rates. Each "
                "model is priced at its own generation's list rates; models "
                "without a listed rate are published at $0 and named under "
                "pricing.unpriced. Claude history before 2026-05-09 "
                "predates on-disk transcript retention and is seeded from the "
                "Logpile session ledger (session-start-day attribution, all "
                "cache writes at the 5m rate), plus the requests of Claude "
                "Code's other homes, such as Claude Cowork's, which the ledger "
                "never read. Some session files may not be opened by "
                "scripts, so usage and prompts in them can be missing; "
                "closedFiles under accounting says how many."
                + (" Codex runs whose session files are gone are counted from the "
                   "token totals in Codex's own index; estimatedTokens under "
                   "accounting.codex says how many tokens. For these, the shares of "
                   "input, cached input and output and the days of runs that went "
                   "past midnight are estimates, and every request has the "
                   "short-context rate."
                   if getattr(daily_usage, "accounting", {}).get("codex", {}).get("estimatedTokens") else "")
            ),
            "models": pricing_models,
            "modelsAsOf": today.isoformat(),
            "initialRates": {
                model: {field: PRICING[model][field]
                        for field in dict.fromkeys(["input", "cached", "output", *(f for _day, r in changes for f in r)])}
                for model, changes in RATE_CHANGES.items()
            },
            "rateChanges": RATE_CHANGES,
            "unpriced": unpriced,
        },
        "accounting": getattr(daily_usage, "accounting", {
            "codex": {"unresolvedFiles": 0, "unresolvedTokens": 0,
                      "legacyCacheOnlyTokens": 0, "closedFiles": 0},
            "claude": {"closedFiles": 0},
        }),
        "leaderboards": leaderboards,
    }


def main():
    print("Reading usage and real user prompts from session JSONL...")
    daily_usage, prompts_by_date = read_sessions()
    print("Reading message counts from logpile.db...")
    msgs_by_day = read_msgs_by_day()
    print("Fetching leaderboards...")
    leaderboards = fetch_leaderboards()
    output = build(daily_usage, msgs_by_day, prompts_by_date, leaderboards)

    with open(PAGE, "w") as f:
        json.dump(output, f, indent=2, default=str)

    s = output["summary"]
    print(f"\nWrote {PAGE}")
    for r in output["pricing"]["unpriced"]:
        print(
            f"WARNING: {r['client']} model {r['model']} has no PRICING tier; "
            f"{_fmt_tokens(r['tokens'])} tokens published at $0",
            file=sys.stderr,
        )
    print(f"  Date range: {output['dateRange']['start']} → {output['dateRange']['end']}")
    for w in ("week", "month", "lifetime"):
        for g in ("human", "automated", "all"):
            t = s[w][g]["total"]
            print(
                f"  {w:10} {g:10}: ${t['cost']:>10,.0f} / {t['tokens']/1e9:>6.1f}B"
                f"  ({t['prompts']:,} prompts)"
            )


if __name__ == "__main__":
    main()
