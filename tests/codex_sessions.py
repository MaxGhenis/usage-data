"""Made-up Codex session files with known usage, written the way Codex writes them.

The formats come from the public source of openai/codex (codex-rs, releases
0.90 to 0.180). What matters for counting:

* Every line is stamped when it is written, so copied history gets new line
  timestamps. A copied ``task_started`` keeps its original ``started_at``.
* A fork's counter starts from the last ``token_count`` it inherited.
* ``undated``: before 0.119, ``task_started`` had no ``started_at``.
* ``copying``: until 0.145, a fork's file repeats its parent's lines.
* ``paginated``: from 0.146, lines are numbered. A fork or a reverted thread
  only names an earlier file and the first line it does not inherit
  (``history_base``). A spawned child still gets a copy, and its metadata
  names its first own line (``subagent_history_start_ordinal``).

``Codex.check`` compares what the scanner counts for each file with the
requests that file's own thread made.
"""

import itertools
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import extract

FIELDS = ("input_tokens", "cached_input_tokens", "output_tokens")
VERSIONS = ("undated", "copying", "paginated")


class Codex:
    """A Codex home: its clock, its version's file format, and its threads."""

    def __init__(self, version):
        self.version = version
        self.now = datetime(2026, 10, 1, 10, 0, 0, 500_000, tzinfo=timezone.utc)
        self.threads = []
        self.serial = itertools.count(1)

    def thread(self, name="root"):
        thread = Thread(self, name)
        thread.write("session_meta", thread.meta())
        return thread

    def wait(self, seconds):
        self.now += timedelta(seconds=seconds)

    def scan(self, folder, missing=()):
        """{file name: reconciled result} for every file except the missing ones."""
        results = {}
        for thread in self.threads:
            if thread not in missing:
                path = Path(folder) / f"{thread.file}.jsonl"
                path.write_text("".join(json.dumps(line) + "\n" for line in thread.lines))
                results[str(path)] = json.loads(json.dumps(extract.scan_codex_file(str(path))))
        return {stem: result for stem, (_path, result)
                in extract.reconcile_codex_results(results).items()}

    def check(self, folder, missing=(), flagged=()):
        """Each file counts its own requests, and only ``flagged`` files report doubt."""
        results = self.scan(folder, missing)
        for thread in self.threads:
            if thread in missing:
                continue
            result = results[thread.file]
            assert counted(result) == extract._codex_vector(thread.own), thread.file
            reasons = result["accounting"]["unresolvedReasons"]
            assert bool(reasons) == (thread in flagged), (thread.file, reasons)
        return results


class Thread:
    """One session file: its lines, the history it can see, and its own usage."""

    def __init__(self, codex, name, file=None):
        self.codex, self.name, self.file = codex, name, file or name
        self.lines = []
        self.first = 0       # number of this file's first line (paginated)
        self.history = []    # (type, payload, file id, line number) it can see
        self.total = None    # Codex's running counter; None before any usage
        self.last = None
        self.own = [0, 0, 0]  # the truth: usage of requests this file made
        codex.threads.append(self)

    # -- lines -----------------------------------------------------------------

    def write(self, kind, payload):
        line = {"timestamp": self.codex.now.isoformat(), "type": kind, "payload": payload}
        number = None
        if self.codex.version == "paginated":
            number = line["ordinal"] = self.first + len(self.lines)
        self.lines.append(line)
        self.history.append((kind, payload, self.file.split("_")[-1], number))

    def meta(self, **extra):
        return {"id": self.name, "timestamp": self.codex.now.isoformat(),
                "source": "cli", "originator": "codex_cli_rs", **extra}

    def counter(self):
        self.write("event_msg", {"type": "token_count", "info": {
            "total_token_usage": dict(zip(FIELDS, self.total)),
            "last_token_usage": dict(zip(FIELDS, self.last))}})

    # -- what a thread does ------------------------------------------------------

    def start(self, flushed_late=0):
        """Begin a turn. The line can be written after the second has passed."""
        self.codex.wait(30)
        start = {"type": "task_started"}
        if self.codex.version != "undated":
            start["started_at"] = int(self.codex.now.timestamp())
        self.codex.wait(flushed_late)
        self.write("event_msg", start)
        self.write("turn_context", {"model": "gpt-5.6-sol"})
        return self

    def turn(self, requests=1, flushed_late=0):
        self.start(flushed_late)
        for _ in range(requests):
            self.use(reported=True)
        return self

    def use(self, reported):
        """One request. No two are alike, so a match is never a coincidence.

        An incomplete response moves the total but leaves ``last`` as it was.
        """
        self.codex.wait(5)
        n = next(self.codex.serial)
        usage = [1000 * n, 700 * n, n]
        self.total = [a + b for a, b in zip(self.total or [0, 0, 0], usage)]
        self.own = [a + b for a, b in zip(self.own, usage)]
        if reported or self.last is None:
            self.last = usage if reported else [0, 0, 0]
        self.counter()
        return self

    def resend(self):
        """A failed attempt's rate-limit update repeats the current counter."""
        self.codex.wait(1)
        self.counter()
        return self

    def compact(self):
        """The counter is written again with an all-zero last request."""
        self.last = [0, 0, 0]
        return self.resend()

    def reset(self):
        """A full context window sets every component of the counter to zero."""
        self.total = self.last = [0, 0, 0]
        return self.resend()

    # -- threads that continue this one --------------------------------------------

    def turns(self):
        return [i for i, (_k, payload, _f, _n) in enumerate(self.history)
                if payload.get("type") == "task_started"]

    def fork(self, name, before=None):
        """A user's fork, of everything or of the turns before ``before``."""
        self.codex.wait(60)
        end = len(self.history) if before is None else self.turns()[before]
        if self.codex.version == "paginated":
            return Thread(self.codex, name)._refer(
                self.history[:end], forked_from_id=self.name)
        return Thread(self.codex, name)._copy(
            self.history[:end], forked_from_id=self.name)

    def revert(self, before):
        """Drop later turns: the same thread goes on in a new file (paginated only)."""
        self.codex.wait(60)
        file = f"{self.name}_{next(self.codex.serial)}"
        return Thread(self.codex, self.name, file)._refer(
            self.history[:self.turns()[before]])

    def spawn(self, name, copy=None):
        """A subagent that sees nothing, "all", or this many of the last turns.

        A last-turns copy begins at a prompt, after that turn's start line, and
        brings no metadata, so the child has no forked_from_id.
        """
        self.codex.wait(3)
        source = {"subagent": {"thread_spawn": {"parent_thread_id": self.name}}}
        if copy is None:
            child = Thread(self.codex, name)
            child.write("session_meta", child.meta(source=source))
            return child
        items, extra = list(self.history), {"forked_from_id": self.name}
        if copy != "all" and copy < len(self.turns()):
            items, extra = items[self.turns()[-copy] + 1:], {}
        return Thread(self.codex, name)._copy(items, source=source, **extra)

    def review(self, name):
        """A parallel auto-review (paginated only). It takes over this reviewer's
        counter as one copied line and names neither this thread nor a fork."""
        self.codex.wait(3)
        items = [item for item in self.history if item[1].get("type") == "token_count"][-1:]
        return Thread(self.codex, name)._copy(
            items, source={"subagent": {"other": "guardian"}}, parent_thread_id="main")

    def _copy(self, items, **extra):
        if self.codex.version == "paginated":
            extra["subagent_history_start_ordinal"] = len(items) + 1
        self.write("session_meta", self.meta(**extra))
        for kind, payload, _file, _number in items:
            self.write(kind, payload)
        return self._take_over(items)

    def _refer(self, items, **extra):
        items = [item for item in items if item[0] != "session_meta"]
        if items:
            _kind, _payload, file, number = items[-1]
            self.first = number + 1
            extra["history_base"] = {"thread_id": file, "end_ordinal_exclusive": number + 1}
        self.write("session_meta", self.meta(**extra))
        self.history[1:] = items
        return self._take_over(items)

    def _take_over(self, items):
        for _kind, payload, _file, _number in reversed(items):
            if payload.get("type") == "token_count":
                info = payload["info"]
                self.total = [info["total_token_usage"][field] for field in FIELDS]
                self.last = [info["last_token_usage"][field] for field in FIELDS]
                break
        return self


def counted(result):
    return [sum(vector[i] for models in result["daily"].values()
                for vector in models.values()) for i in range(extract.N_FIELDS)]
