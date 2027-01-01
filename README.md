# usage-data

Public, auto-refreshed data file powering [maxghenis.com/usage](https://maxghenis.com/usage).

`usage.json` is regenerated every ~30 minutes by `build_usage.py` + `extract.py`,
which read the raw Claude Code, Codex and Antigravity sessions on my machine and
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
  Each file counts only what its own thread added, apart from the
  [known gaps](#known-gaps-in-the-codex-counts). Copied lines come first in a
  file, and the best evidence there is decides where the thread's own begin:
  1. **Line numbers**, in files begun by Codex 0.145 or later: the first line
     that is a spawned child's own (`subagent_history_start_ordinal`), or the
     file and line that a fork or reverted thread goes on from
     (`history_base`). Spawned children count from zero in these files.
  2. **When each turn began.** A turn can't start before its thread exists,
     and a copied turn keeps its id and start time. Since Codex 0.100
     (February 2026), the ids of turns and threads hold the millisecond they
     were made. Without such ids, a turn from the same second as its thread
     proves nothing.
  3. **The parent's file.** Totals at the start that the parent's file has too
     are copies. What follows is the thread's own if the parent's file shows
     what came next there. If it ends at that point, lines may be missing from
     it, and what follows is reported.
  4. Otherwise, the first total minus the last request.

  Naming a parent is not enough: a child that copied nothing counts in full.
  Nor is timing: several updates in one second can be real work, and a copy
  can take many seconds.
- **A Codex session in several files counts once.** Copies in another home or
  under another name are recognized by the thread's id and by totals with the
  same timestamps. If two copies were both continued, the later work of each
  counts, with one exception under
  [known gaps](#known-gaps-in-the-codex-counts).
- **Codex counter resets.** An all-zero total starts a new count, and the
  counts are added up. A total can also start again without such a line, or go
  on from an earlier value, for example when two programs have one thread open.
  Then a request counts with its own size if its total minus that size is a
  value that the file has shown before, or zero after a fall. It must not stand
  in the file twice or in the parent's file. If a jump of the total has counted
  part of it already, only the rest counts. If a total goes down in any other
  way, it adds nothing until it catches up, and the file is reported.
  Rate-limit-only updates are ignored.
- **What the scanner finds uncertain is published and reported.** It doesn't
  notice every case: see [known gaps](#known-gaps-in-the-codex-counts).
  `accounting.codex` in `usage.json` holds `unresolvedFiles` and
  `unresolvedTokens`: the session files with a doubt about origin, date or
  size, and the tokens it touches.
  Those tokens are counted, unless they look like a copy or stand in a file
  that begins with one and doesn't show where it ends. Typical causes are a
  parent file that is gone or ends too early, a total that moved further than
  its last request, and a damaged line. `legacyCacheOnlyTokens` are tokens
  from files no longer on disk, or closed to scripts, whose earlier result is
  still used.
- **Some session files stay closed.** The machine keeps a list of session
  files that no script may open. Each script asks once (`access.py`), about
  every session file it could open, before it opens any. `closedFiles`, under
  `accounting.codex`, `.claude` and `.antigravity`, counts the closed files that
  are on disk. Claude's prompt history counts as one of them if it's closed.
  A result from an earlier scan still counts, for tokens and for prompts.
  Anything newer is missing, so the totals can be too low. Claude's prompt
  history can still hold a closed session's prompts.
- **A day's prompts never fall.** Session files get deleted, compressed and
  moved, so the scan cache keeps the highest count each day has had. If a file
  goes while its day is still under way, that day can end up too low. A mistake
  that counted too many would stay as well: it takes deleting that day from the
  cache's `prompt_days` table to correct it. Files that haven't changed aren't
  read again. In session files, a prompt's day is the date written in its
  timestamp, without time-zone conversion. In the original Codex format, it's
  the session's start date. Claude's prompt history uses New York dates.
- **Claude requests deduplicated globally** by `(message.id, requestId)`,
  keeping the **most complete** record (largest token total): subagent
  transcripts stream several usage snapshots per request (the first is a
  placeholder with `output_tokens≈1`; the last normally carries the billed
  totals, but [some files lack it](https://github.com/anthropics/claude-code/issues/84223),
  and such a request can count with too little output),
  a session's history can be copied into a new transcript file (usually
  verbatim, occasionally truncated), and the pick must not depend on
  which file sorts last. Where another record of the request shows more of one
  kind of token, that count is taken from it. A record without a request id
  counts as a request of its own (2 of 14.6 million records on 2026-12-30, each
  the only one of its message).
- **A Claude request once read stays.** Session files get deleted, and a
  session that sits in two project folders can have one copy overwritten with
  the other. The scan cache keeps what a deleted file had, and the requests
  that an overwritten one no longer has. Each counts as the last version of
  the scan that read it understood it, with the most that its records showed.
  A record without a message id or a request id goes when its file is
  overwritten, because it couldn't be recognized if it came back.
- **Calls inside a Claude request.** Claude Code can ask a second model, the
  advisor, for advice in the middle of a request. The request's top-level usage
  [leaves the advisor's tokens out](https://platform.claude.com/docs/en/agents-and-tools/tool-use/advisor-tool)
  and lists them under `iterations`. They count under the advisor's model, at
  its rates. A compaction inside a request is listed the same way and counts
  under the request's model. Session files that were gone before this rule
  (version 3 of the Claude scan) keep their results without these calls.
- **Cache-creation captured.** Claude prompt-cache writes are priced at the
  5m/1h write rates; cache reads at the cache-hit rate. The request's total of
  cache writes counts, and its 5m/1h split only sets the share of each rate: in
  a request with an advisor's call, the top-level split covers just the part
  before the call. Where the total is missing or zero, as in the copy of a
  request that Claude Code makes when it compacts, the split is the count.
- **Pricing** uses public list prices for the standard tier, without Batch or
  Flex discounts. A price row applies only to its own model id (plus date
  stamps and Codex variants such as `-codex`), so a new generation such as
  `claude-opus-5-5` can never inherit an older row's rates. A model with no
  row is published at $0 and named under `pricing.unpriced` in `usage.json`.
  `codex-auto-review` stays there: OpenAI lists no price for it.
  - **Claude** rates come from
    [Anthropic's pricing page](https://platform.claude.com/docs/en/about-claude/pricing).
    Fast mode has its own rows. Each model has one rate for all dates,
    except that cache reads on Sonnet 5.5 cost $0.20 per million tokens until
    October 7, 2026 and $0.10 from then on
    ([release notes](https://platform.claude.com/docs/en/release-notes/overview)).
    Haiku 5.5 costs five times as much for a request with more than 100,000
    input tokens, cached ones included, and each request is priced by its own
    size. Until March 13, 2026, Opus 4.6 also cost more for requests over
    200,000 input tokens. That isn't counted here, because all its use up to
    then comes from the Logpile ledger, which has no request sizes.
  - **Codex** requests are each priced by their UTC date and their size. The
    rates come from [OpenAI's pricing page](https://developers.openai.com/api/docs/pricing)
    and its [model pages](https://developers.openai.com/api/docs/models);
    see [Codex prices](#codex-prices).
- **Durability.** A local scan cache (keyed by size, mtime, and accounting-
  algorithm version) retains per-file results after Claude Code rotates
  transcripts (~30 days) or codex archives sessions. A file that is gone
  keeps the result of the version that last read it. For Codex scans before
  version 5, [settled history](#settled-codex-history) can replace those
  results.
  For days whose transcripts rotated before the cache existed,
  `claude_history_seed.json` carries the Logpile ledger's deduplicated daily
  totals; per day, whichever source knows more tokens wins wholesale. The
  ledger read `~/.claude/projects` only. So it's compared with the requests
  found there, and those found only in Claude Code's other homes (see
  *Coverage* below) are added to the day of either source.
- **Codex runs whose session files are gone.** Codex keeps one number per thread
  in its own index (`state_5.sqlite`), all input plus output, and keeps it when
  the session file is deleted. `codex_index.py` turns those numbers into
  `codex_index.json`, by hand. `accounting.codex.estimatedTokens` says how many
  tokens that is.
  - The number of tokens is Codex's own. Where a session file still exists, the
    two agree within 1% overall. A helper's total starts at zero: Codex drops the
    parent's counters when the parent's history is paged (0.153 to 0.159 in
    `agent/control/spawn.rs`), and all parents of these helpers have paged
    histories. The 1,380 helpers whose counters September's cache still has all
    started at zero. Threads that a person forked weren't checked.
  - Three things are estimates. The shares of input, repeated input and output
    come from the runs of the same model that still have their counters, or of
    the same tier (all `sol` models, for example) if there are fewer than 1,000.
    A thread that ran past midnight (UTC) is divided by the time. Long requests
    can't be told apart, so all have the ordinary rate.
  - These threads count from the index only. A session file with the id of one, in
    its name or in its first line, doesn't count, even if it names another thread
    as well. Only a thread of the settled history (below) can begin with the
    first line of one and count. `accounting.codex.returnedFiles` says how many such sessions the scan
    has seen. If Codex goes on with such a thread, its number in the index grows, and
    the next run of `codex_index.py` takes that over.
- **Antigravity.** Google's agent app and command line keep one SQLite file per
  conversation in `~/.gemini/antigravity{,-cli}/conversations`.
  `antigravity.py` reads the token counters, the model, the time and the ids of
  the requests in its `steps` table, and nothing else.
  - A request counts once, retries that repeat it included. With an id it stays
    counted if its step or its conversation is deleted. A request without a time
    or a model gets those of its neighbor until its own are known.
  - A conversation that is being written to waits for a later refresh. One that
    can't be read keeps its last result, and `accounting.antigravity.unreadFiles`
    counts it.
  - Rates come from [Google's pricing page](https://ai.google.dev/gemini-api/docs/pricing).
    Claude models used through Antigravity have Claude's prices.
  - Conversations in the app count as human and those of the command line as
    automated. That's a rule of thumb, because the files don't say who started
    one: agents have worked in the app too.
  - `byModel` and `byModelDaily` have a client `antigravity`. In `daily` and
    `summary` it's part of `other`.
- **Coverage:** `~/.codex{,-2,-3,-4}/{sessions,archived_sessions}`, the same
  two folders anywhere under `~/.subfleet/lanes/codex-*`, OpenClaw codex
  homes, `~/.claude/projects` (including `subagents/` transcripts), the same
  folder in Claude Code's other homes, and Antigravity's two folders above.
  - Claude Code's other homes are `~/.subfleet/logins/*` and the `.claude`
    folder of each Claude Cowork session, below
    `~/Library/Application Support/Claude/local-agent-mode-sessions`. Cowork,
    in the desktop app, runs Claude Code, so its requests count as Claude
    Code's. The count of prompts doesn't look in these homes.
  - For Codex and Claude Code, the token count skips session files that are
    symbolic links. The search for Claude Code's other homes follows no
    symbolic link.
  - The search under the lane homes skips folders named `node_modules`,
    `.git`, `plugins`, `skills`, `logs` and `tmp`. It doesn't look for more
    session folders inside one it has found, but it reads every session file
    in there.
  - For Codex and Claude Code, the refresh reads only `.jsonl` files. A
    compressed Codex session (`.jsonl.zst`) contributes through the cache or
    settled history.
- **Human or automated** comes from [Logpile](https://logpile.ai)'s
  classification of where each session started. Sessions that Logpile doesn't
  know, which can include those in the lane homes, are classed by their own
  metadata:
  - Codex: spawned children and `codex exec` runs are automated, sessions
    from the desktop app or VS Code are human, and everything else is
    automated, the terminal included.
  - Claude Code: a subagent takes its parent session's class and is automated
    if that is unknown too. Sessions in Subfleet's logins are automated, and
    any other session is human.
  - Antigravity: by its folder, see above.

### Settled Codex history

Older scanners counted some of the history a fork or child copied from its
parent. When `codex_history.json` is present it replaces all Codex cache rows
from scanners before version 5. Without it the refresh uses the cache as
before. Prompt counts are independent of this correction.

The file holds token totals by UTC day, model, human or automated use, and
whether the individual request exceeded 272,000 input tokens. Each refresh
prices those totals with the current price table for that day. The stamp
records the date, code revision, September cache checksum, session counts,
monthly tokens by source and uncertain tokens counted or left out.

The one-time calculation reads permitted archives first. Where an archive
is missing, closed or unreadable, it uses saved counters from September
2026, including sessions that only that snapshot remembers. It compares
children with their parents across all sources, including version 5. A
whole-second timestamp in September can make a copied turn look new, so
matching parent counters take precedence until a clearly later turn.

Some sessions have neither source. Empty ones contribute nothing. For the
rest, the old daily amounts stay and may still include copies. If a session
grew or changed later, we also keep old amounts for days after its last
September counter. Those daily figures lack request sizes and use ordinary
rates. A day that straddles the cutoff can lose later requests. The live
refresh cannot consult an old parent's individual counters, so it can still
misjudge a copy in a newer file.

To prepare the file, run `python3 settle_codex_history.py CACHE SEPTEMBER OUT`
once with the two scan caches and a separate output directory. The tool
uses the cache's saved origins, the machine's access rules and the `zstd`
command. Check `report.json` for archive failures, disagreements, and the
monthly difference between live usage with and without the old parents.
Keep the per-session audit in `sessions.json` private, and `archives.jsonl` too:
it holds what was read of each archive, so that a run after an interruption
goes on from there. An archive counts only if it is the file that was seen before:
of the size that the scan cache knows and, unless September saw that size too,
beginning with every counter that September saw. Codex can shorten a file and stamp its lines anew when it
converts it. If there is such an archive, the tool writes its report but no
`codex_history.json`.

Install the private `settled.json` beside the scan cache before publishing
only `codex_history.json` beside `extract.py`. The refresh stops if either
required file cannot be read or if the two were not made together.

Codex's index also has 2,082 of the threads that September's cache saw. They
count from the settled history, which knows their requests. What 22 of them did
after September's cache was saved, 51 million tokens, isn't counted.

When a session returns, only increases beyond its saved total count. Where only
daily amounts survived, that total is an estimate. A total that
starts again makes the cutoff ambiguous, so such a returning session is left out and reported as
unresolved, unless nothing of it was counted before. When Codex reverts a thread,
it goes on in a second file. Each file has its own total, and one that wasn't
settled counts from its own start.

### Known gaps in the Codex counts

These cases lose usage, and `accounting.codex` doesn't report it:

- **A spawned child's earlier requests.** The first total saved in the child's
  file covers more than its last request, and the part before that request
  happens to equal a total in the parent's file. That part is taken for the
  parent's and left out.
- **Two continued copies with the same totals.** A session was copied before
  its first request, both files kept the same name, and both were continued.
  If every total in one also stands in the other, only one of them counts.
- **A fork's request that equals its parent's.** An early fork, from before
  Codex 0.100, goes on from an earlier turn. Its next request has the same size
  as the parent's next one and is saved within about a second of the total
  before it. It is taken for a copy and left out.

None of the three was found in the 18,968 session files checked on
December 23, 2026, of 29,098 on the machine.

One rarer case counts too much instead, also without a report, and that check
didn't look for it: a session from before Codex 0.100 was copied, both copies
were continued, and the one that was forked is gone. The fork's copied history
is then counted again.

### What the lane homes add

`python3 lane_share.py` prints Codex tokens and cost per month over all
session folders, without the ones under `~/.subfleet/lanes`, and the
difference. That is the effect of including the lane folders: a file there can
also change what a file elsewhere counts. Usage without a usable date shows as
a blank month here and is left out of the daily rows and totals in
`usage.json`. The dollar columns are rounded separately, so they can differ by
a cent. The report works on a temporary copy of the scan cache and publishes
nothing.

### Codex prices

Dollars per million tokens. A change applies from 00:00 UTC on its date.

| Model | From | Input | Cached input | Output | Source |
|---|---|---:|---:|---:|---|
| GPT-5.6 Terra | launch | 2.50 | 0.25 | 15 | [launch post](https://openai.com/index/gpt-5-6/) |
| GPT-5.6 Terra | 2026-07-30 | 2 | 0.20 | 12 | [July 30 post](https://openai.com/index/advancing-the-price-performance-frontier-with-gpt-5-6/), [model page](https://developers.openai.com/api/docs/models/gpt-5.6-terra) |
| GPT-5.6 Luna | launch | 1 | 0.10 | 6 | [launch post](https://openai.com/index/gpt-5-6/) |
| GPT-5.6 Luna | 2026-07-30 | 0.20 | 0.02 | 1.20 | [July 30 post](https://openai.com/index/advancing-the-price-performance-frontier-with-gpt-5-6/), [model page](https://developers.openai.com/api/docs/models/gpt-5.6-luna) |
| GPT-5.6 Sol | launch | 5 | 0.50 | 30 | [launch post](https://openai.com/index/gpt-5-6/) |
| GPT-5.6 Sol | 2026-08-21 | 4 | 0.40 | 20 | [changelog](https://developers.openai.com/api/docs/changelog), promotional |
| GPT-5.6 Sol | 2026-11-30 | 5 | 0.50 | 30 | [model page](https://developers.openai.com/api/docs/models/gpt-5.6-sol) |

Two of these rest on more than the page named:

- **Cached input at launch and during Sol's promotion.** The launch post gives
  input and output prices and a 90% discount for cached input, which is where
  0.25, 0.10, 0.50 and 0.40 come from. OpenAI's pages no longer show Sol's
  0.40; [RuntimeWire](https://runtimewire.com/article/gpt-5-6-sol-promo-pricing-november-30-customer-email)
  read it on OpenAI's model page while the promotion ran.
- **November 30, the end of Sol's promotion.** OpenAI's changelog only says "at
  least through November 21, 2026", and its other pages no longer mention the
  promotion. The date comes from RuntimeWire's report of an email from OpenAI
  to a customer, from [a customer on OpenAI's forum](https://community.openai.com/t/20-price-reduction-for-gpt-5-6-sol-api-codex-credits-and-chatgpt-work/1391726)
  who describes the same email, and from [TokenCost](https://tokencost.app/blog/gpt-5-6-sol-promo-ends-november-30),
  which quoted OpenAI's pricing page in November. They leave open whether the
  promotion still covered November 30 itself. Here it doesn't.

Every other model here has one rate, listed on its model page.

- **Long requests.** A request with more than 272,000 input tokens, cached
  ones included, costs twice as much for input and cached input and 1.5 times
  as much for output ([pricing page](https://developers.openai.com/api/docs/pricing)).
  This applies to GPT-5.4, 5.5, 5.6 and 6 to 6.3 (not GPT-5.4 mini), one request at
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

## Files that stay closed

The scripts need a file `local_rules.py` next to them. Git ignores it, because
it belongs to one machine. `access.py` describes it. If it's missing or fails,
the scripts stop before they open any session file, and `usage.json` stays as it
was. A refresh also stops if there is no file to count prompts from, or if all
of Claude's or all of Codex's are closed, because then the rules have most likely
failed.

## Tests

```bash
uv run --no-project --with pytest --with hypothesis python -m pytest -q
```

- `tests/test_codex_sessions.py`: forks, spawned children, resumes and counter
  resets, and files that are missing, cut short, damaged, duplicated or
  converted, in the file formats Codex has used, and random mixtures of them.
  Every session must count exactly its own requests or report a doubt.
- `tests/test_codex_history.py` covers one-time settlement, publication
  checks, pricing and returning sessions using synthetic data.
- `tests/test_codex_inheritance.py`: matching a parent's counters, the scan
  cache, and what is reported as unresolved.
- `tests/test_codex_pricing.py`: every OpenAI rate, its dates, and long
  requests.
- `tests/test_lane_share.py`: the lane report, and that it changes nothing.
- `tests/test_saved_prompts.py`: a day's prompts stay whatever happens to the
  files, also in random sequences, and only new and changed files are read.
- `tests/test_access.py`: closed files are never opened, are counted, and keep
  an earlier result; without rules that work, nothing is opened or written.
- `tests/test_codex_index.py`: runs without a session file add up to exactly
  what Codex's index says, count once, and name no thread in public.
- `tests/test_antigravity.py`: every Antigravity request counts once, one with an
  id stays counted, and reading leaves the conversations' folder as it was.
- `tests/test_accounting_properties.py`: every billed Claude request is
  counted exactly once at its billed vector, per-day totals equal the sum
  over unique requests, the result is independent of file order, and no model
  id is priced at another generation's rates.
