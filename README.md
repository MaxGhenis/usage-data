# usage-data

Public, auto-refreshed data file powering [maxghenis.com/usage](https://maxghenis.com/usage).

`usage.json` is regenerated every ~30 minutes by `build_usage.py` + `extract.py`,
which read the raw Claude Code and Codex session JSONL on my machine and
aggregate to daily totals. Only daily aggregates are published: token counts,
computed cost at public API list prices, and model breakdowns. No message
content, no file paths, no project names.

## Methodology

- **Dated to when usage happened.** Every API call is bucketed by its own
  timestamp (UTC), not by session start, so sessions that span weeks don't
  pile onto their start date.
- **Codex history is counted once.** A Codex session file keeps a running
  total. A fork, a spawned child or a reverted thread goes on from an earlier
  total, and its file often repeats the earlier lines under new timestamps.
  Each file counts only what its own thread added. What it inherited is read
  from the best evidence it offers, in this order:
  1. The number Codex gives for the first line that is a spawned child's own
     (`subagent_history_start_ordinal`).
  2. The file and line that Codex says a fork or a reverted thread goes on
     from (`history_base`).
  3. Turn dates. A turn can't start before its thread exists. So in a file
     that names a parent, an older turn or another thread's metadata shows
     that lines were copied, and everything before the thread's first own
     turn is inherited.
  4. Totals at the start of the file that the parent's file has too. This
     also settles forks from before Codex 0.119, whose turns have no dates.
  5. Otherwise, the first total minus the last request.

  Naming a parent is not enough: a child that copied nothing counts in full.
  Nor is timing: several updates in one second can be real work, and a copy
  can take many seconds.
- **Codex counter resets.** An all-zero total starts a new count, and the
  counts are added up. Smaller dips and rate-limit-only updates are ignored.
- **What stays uncertain is published and reported.** `accounting.codex` in
  `usage.json` holds `unresolvedFiles` and `unresolvedTokens`: the session
  files with a doubt about origin, date or size, and the tokens it touches,
  most of which are still right. Typical causes are a parent file that is
  gone and a total that moved further than its last request.
  `legacyCacheOnlyTokens` are tokens from files no longer on disk.
- **Claude requests deduplicated globally** by `(message.id, requestId)`,
  keeping the **most complete** record (largest token total): subagent
  transcripts stream several usage snapshots per request (the first is a
  placeholder with `output_tokens≈1`; the last carries the billed totals),
  resumed sessions copy history into new transcript files (usually
  verbatim, occasionally truncated), and the pick must not depend on
  which file sorts last.
- **Cache-creation captured.** Claude prompt-cache writes are priced at the
  5m/1h write rates; cache reads at the cache-hit rate.
- **Pricing** uses public list prices for the standard tier, without Batch or
  Flex discounts. A price row applies only to its own model id (plus date
  stamps and Codex variants such as `-codex`), so a new generation such as
  `claude-opus-5-5` can never inherit an older row's rates. A model with no
  row is published at $0 and named under `pricing.unpriced` in `usage.json`.
  - **Claude** rates come from
    [Anthropic's pricing page](https://platform.claude.com/docs/en/about-claude/pricing).
    Each model has one rate for all dates, fast mode has its own rows, and
    none of the models priced here has a long-context premium.
  - **Codex** requests are each priced by their UTC date and their size. The
    rates come from [OpenAI's pricing page](https://developers.openai.com/api/docs/pricing)
    and its [model pages](https://developers.openai.com/api/docs/models);
    see [Codex prices](#codex-prices).
- **Durability.** A local scan cache (keyed by size, mtime, and accounting-
  algorithm version) retains per-file results after Claude Code rotates
  transcripts (~30 days) or codex archives sessions. A file that is gone
  keeps the result of the version that last read it, so Codex files that
  disappeared before the rules above can still hold history counted twice.
  For days whose transcripts rotated before the cache existed,
  `claude_history_seed.json` carries the Logpile ledger's deduplicated daily
  totals; per day, whichever source knows more tokens wins wholesale.
- **Coverage:** `~/.codex{,-2,-3,-4}/{sessions,archived_sessions}`, the same
  two folders anywhere under `~/.subfleet/lanes/codex-*`, OpenClaw codex
  homes, and `~/.claude/projects` (including `subagents/` transcripts). A
  session found in several homes counts once.
- **Human or automated** comes from [Logpile](https://logpile.ai)'s
  classification of where each session started.

### Codex prices

Dollars per million tokens. A change applies from 00:00 UTC on its date.

| Model | From | Input | Cached input | Output | Source |
|---|---|---:|---:|---:|---|
| GPT-5.6 Terra | launch | 2.50 | 0.25 | 15 | [changelog](https://developers.openai.com/api/docs/changelog): cut 20% on July 30 |
| GPT-5.6 Terra | 2026-07-30 | 2 | 0.20 | 12 | [model page](https://developers.openai.com/api/docs/models/gpt-5.6-terra) |
| GPT-5.6 Luna | launch | 1 | 0.10 | 6 | [changelog](https://developers.openai.com/api/docs/changelog): cut 80% on July 30 |
| GPT-5.6 Luna | 2026-07-30 | 0.20 | 0.02 | 1.20 | [model page](https://developers.openai.com/api/docs/models/gpt-5.6-luna) |
| GPT-5.6 Sol | launch | 5 | 0.50 | 30 | [changelog](https://developers.openai.com/api/docs/changelog): input cut 20%, output 33% on August 21 |
| GPT-5.6 Sol | 2026-08-21 | 4 | 0.40 | 20 | [changelog](https://developers.openai.com/api/docs/changelog): promotional |
| GPT-5.6 Sol | 2026-11-30 | 5 | 0.50 | 30 | [model page](https://developers.openai.com/api/docs/models/gpt-5.6-sol); date from [a report of OpenAI's email](https://runtimewire.com/article/gpt-5-6-sol-promo-pricing-november-30-customer-email) |

Every other model here has one rate, listed on its model page.

- **Long requests.** A request with more than 272,000 input tokens, cached
  ones included, costs twice as much for input and cached input and 1.5 times
  as much for output ([pricing page](https://developers.openai.com/api/docs/pricing)).
  This applies to GPT-5.4, 5.5, 5.6 and 6 (not GPT-5.4 mini), one request at
  a time.
- **Unknown size.** Where a file doesn't record a request's size, as in cached
  results from older versions of this scanner, the ordinary rate is used.
- **Cache writes.** From GPT-5.6 on, OpenAI charges 1.25 times the input rate
  for them ([prompt caching](https://developers.openai.com/api/docs/guides/prompt-caching)).
  Here they are priced as plain input, which is too low.

## Checks against other counters

Claude figures match [`ccusage`](https://github.com/ryoppippi/ccusage)
20.0.24 run with `--timezone UTC` to the cent for July 2026, and day by
day for September 1–27 (see RECONCILIATION.md, 2026-09-28).

The Codex comparisons in [RECONCILIATION.md](RECONCILIATION.md), with
[Logpile](https://logpile.ai) and ccusage, are from July 2026. They used an
earlier rule that recognized only copied forks with dated turns, and one rate
per model, so they don't describe the figures published now.

## Tests

```bash
uv run --no-project --with pytest --with hypothesis python -m pytest -q
```

- `tests/test_codex_sessions.py`: forks, spawned children, resumes, counter
  resets and missing parents, in the file formats Codex has used, and random
  mixtures of them. Every file must count exactly its own thread's requests.
- `tests/test_codex_inheritance.py`: matching a parent's counters, the scan
  cache, and what is reported as unresolved.
- `tests/test_codex_pricing.py`: every OpenAI rate, its dates, and long
  requests.
- `tests/test_accounting_properties.py`: every billed Claude request is
  counted exactly once at its billed vector, per-day totals equal the sum
  over unique requests, the result is independent of file order, and no model
  id is priced at another generation's rates.
