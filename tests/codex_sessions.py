"""Made-up Codex session files with known usage, written the way Codex writes them.

The formats come from the public source of openai/codex (codex-rs, releases
0.80 to 0.180). What matters for counting:

* Every line is stamped when it is written, so copied history gets new line
  timestamps. A copied ``task_started`` keeps its turn's id and ``started_at``.
* Thread and turn ids are version-7 UUIDs: they hold the millisecond they were
  made. ``Codex(version, ids=False)`` leaves that evidence out, for the versions
  that don't number their lines.
* A fork's counter starts from the last ``token_count`` it inherited.

The versions differ in what they save:

* ``unmarked``: before 0.100, a turn left no start line.
* ``undated``: until 0.118, the start line had no ``started_at``.
* ``copying``: until 0.144, a fork's file repeated its parent's lines, as in
  the two versions before it.
* ``paginated``: from 0.145, lines are numbered. A fork or a reverted thread
  only names an earlier file and the first line it does not inherit
  (``history_base``). A spawned child still gets a copy, and its metadata
  names its first own line (``subagent_history_start_ordinal``). The copy
  leaves counters out, so the child counts from zero.

``Codex.check`` compares what the scanner counts for each file with the
requests that file's own thread made.
"""

import copy
import itertools
import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import extract

FIELDS = ("input_tokens", "cached_input_tokens", "output_tokens")
CLI_VERSIONS = {"unmarked": "0.95.0", "undated": "0.110.0",
                "copying": "0.130.0", "paginated": "0.160.0"}
VERSIONS = ("undated", "copying", "paginated")  # those that mark each turn's start
NOTHING = {"daily": {}, "accounting": {"unresolvedTokens": 0, "unresolvedReasons": []}}


class Codex:
    """A Codex home: its clock, its version's file format, and its threads."""

    def __init__(self, version, ids=True):
        self.version, self.ids = version, ids
        self.now = datetime(2026, 10, 1, 10, 0, 0, 1000, tzinfo=timezone.utc)
        self.pace = 1  # set it to 0.001 to do everything within one second
        self.threads = []
        self.serial = itertools.count(1)
        self.id_serial = itertools.count(1)

    def thread(self, name="root"):
        thread = Thread(self, name)
        thread.write("session_meta", thread.meta())
        return thread

    def wait(self, seconds):
        self.now += timedelta(seconds=seconds * self.pace)

    def new_id(self):
        ms = int(self.now.timestamp() * 1000)
        return str(uuid.UUID(int=ms << 80 | 7 << 76 | 2 << 62 | next(self.id_serial)))

    def write(self, folder, missing=()):
        """{path: thread} for every file except the missing ones."""
        paths = {}
        for thread in self.threads:
            if thread not in missing:
                path = Path(folder) / thread.home / f"{thread.file}.jsonl"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("".join(
                    line if isinstance(line, str) else json.dumps(line) + "\n"
                    for line in thread.lines))
                paths[str(path)] = thread
        return paths

    def scan(self, folder, missing=(), edit=None):
        """{thread: reconciled result}. ``edit`` can change the scanned files first."""
        paths = self.write(folder, missing)
        results = {path: json.loads(json.dumps(extract.scan_codex_file(path)))
                   for path in paths}
        if edit:
            edit({thread: results[path] for path, thread in paths.items()})
        counts = {paths[path]: result
                  for path, result in extract.reconcile_codex_results(results).values()}
        return {thread: counts.get(thread, NOTHING) for thread in paths.values()}

    def check(self, folder, missing=(), flagged=()):
        """Each file counts its own requests, and only ``flagged`` files report doubt."""
        results = self.scan(folder, missing)
        assert not miscounted(results)
        for thread, result in results.items():
            assert bool(reasons(result)) == (thread in flagged), (thread.name, reasons(result))
        return results


class Thread:
    """One session file: its lines, the history it can see, and its own usage."""

    def __init__(self, codex, name, thread_id=None):
        self.codex, self.name, self.home = codex, name, ""
        self.id = thread_id or (codex.new_id() if codex.ids else name)
        self.file_id = self.id
        self.file = f"rollout-{self.id}"
        self.original = self  # the thread whose file this one is a copy of
        self.session = self.id  # an agent has its root thread's
        self.numbered = codex.version == "paginated"
        self.lines = []
        self.first = 0       # number of this file's first line (paginated)
        self.history = []    # (type, payload, file id, line number) it can see
        self.hidden = 0      # turns in it that only its parent can go back to
        self.total = None    # Codex's running counter; None before any usage
        self.last = None
        self.requests = {}   # the truth: {serial number: usage} of its own requests
        codex.threads.append(self)

    # -- lines -----------------------------------------------------------------

    def write(self, kind, payload):
        line = {"timestamp": self.codex.now.isoformat(), "type": kind,
                "payload": copy.deepcopy(payload)}
        number = None
        if self.numbered:
            number = line["ordinal"] = self.first + len(self.lines)
        self.lines.append(line)
        self.history.append((kind, payload, self.file_id, number))

    def meta(self, **extra):
        if self.codex.version == "paginated":
            extra["session_id"] = self.session
        return {"id": self.id, "timestamp": self.codex.now.isoformat(), "source": "cli",
                "originator": "codex_cli_rs",
                "cli_version": CLI_VERSIONS[self.codex.version], **extra}

    def counter(self):
        self.write("event_msg", {"type": "token_count", "info": {
            "total_token_usage": dict(zip(FIELDS, self.total)),
            "last_token_usage": dict(zip(FIELDS, self.last))}})

    def counters(self):
        """Positions of the lines with a counter."""
        return [i for i, line in enumerate(self.lines)
                if line["payload"].get("type") == "token_count"]

    # -- what a thread does ------------------------------------------------------

    def start(self, flushed_late=0):
        """Begin a turn. The line can be written after the second has passed."""
        self.codex.wait(30)
        start = {"type": "task_started"}
        if self.codex.ids:
            start["turn_id"] = self.codex.new_id()
        if self.codex.version in ("copying", "paginated"):
            start["started_at"] = int(self.codex.now.timestamp())
        self.codex.wait(flushed_late)
        if self.codex.version != "unmarked":
            self.write("event_msg", start)
        self.write("turn_context", {"model": "gpt-5.6-sol"})
        self.write("event_msg", {"type": "user_message"})
        return self

    def turn(self, requests=1, flushed_late=0, usage=None):
        self.start(flushed_late)
        for _ in range(requests):
            self.use(usage=usage)
        return self

    def use(self, reported=True, usage=None):
        """One request. No two are alike unless ``usage`` says so.

        An incomplete response moves the total but leaves ``last`` as it was.
        """
        self.codex.wait(5)
        n = next(self.codex.serial)
        # Sizes that don't add up to each other, or two sums could look alike.
        usage = usage or [1000 * n, 500 * n + n * n, n ** 3]
        self.total = [a + b for a, b in zip(self.total or [0, 0, 0], usage)]
        self.requests[n] = usage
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
        """Where each visible turn begins: its prompt, or its start line if numbered."""
        kind = "task_started" if self.numbered else "user_message"
        return [i for i, (_k, payload, _f, _n) in enumerate(self.history)
                if payload.get("type") == kind]

    def fork(self, name, before=None):
        """A user's fork, of everything or of the turns before ``before``."""
        self.codex.wait(60)
        end = len(self.history) if before is None else self.turns()[before]
        child = Thread(self.codex, name)
        child.numbered = self.numbered
        continue_from = child._refer if self.numbered else child._copy
        return continue_from(self.history[:end], forked_from_id=self.id)

    def revert(self, before):
        """Drop later turns: the same thread goes on in a new file (paginated only)."""
        self.codex.wait(60)
        again = Thread(self.codex, self.name, self.id)
        again.file_id = self.codex.new_id()
        again.file = f"rollout-{self.id}_{again.file_id}"
        again.session = self.session
        kept = ("source", "forked_from_id", "forked_from_ordinal_exclusive")
        return again._refer(self.history[:self.turns()[before]], fork=False, **{
            key: value for key, value in self.lines[0]["payload"].items() if key in kept})

    def spawn(self, name, copy=None):
        """A subagent that sees nothing, "all", or this many of the last turns.

        A last-turns copy begins at a prompt, after that turn's start line, and
        brings no metadata, so the child has no forked_from_id. "reference" is a
        fork inside the session, which refers to all (paginated only).
        """
        self.codex.wait(3)
        source = {"subagent": {"thread_spawn": {"parent_thread_id": self.id}}}
        child = Thread(self.codex, name)
        child.session = self.session
        if copy is None:
            child.write("session_meta", child.meta(source=source))
            return child
        child.numbered = self.numbered
        items, extra = list(self.history), {"forked_from_id": self.id}
        if copy == "reference":
            child._refer(items, source=source, **extra)
            child.history = [item for item in child.history
                             if item[1].get("type") != "token_count"]
            child.hidden, child.total, child.last = len(child.turns()), None, None
            return child
        prompts = [i for i, item in enumerate(items) if item[1].get("type") == "user_message"]
        if copy != "all" and copy < len(prompts):
            items, extra = items[prompts[-copy]:], {}
        if self.numbered:
            items = [item for item in items if item[1].get("type") != "token_count"]
        return child._copy(items, source=source, **extra)

    def review(self, name):
        """A parallel auto-review (paginated only). It takes over this reviewer's
        counter as one copied line and names neither this thread nor a fork."""
        self.codex.wait(3)
        items = [item for item in self.history if item[1].get("type") == "token_count"][-1:]
        return Thread(self.codex, name)._copy(
            items, source={"subagent": {"other": "guardian"}}, parent_thread_id="main")

    def copy(self, file=None, home=""):
        """The same session file again, under another name or in another home.

        Either file can be continued without the other.
        """
        twin = Thread(self.codex, f"{self.name} copy", self.id)
        twin.file, twin.home, twin.file_id = file or self.file, home, self.file_id
        twin.original, twin.numbered, twin.session = self.original, self.numbered, self.session
        twin.lines, twin.history = copy.deepcopy(self.lines), list(self.history)
        twin.first, twin.total, twin.last = self.first, self.total, self.last
        twin.hidden = self.hidden
        twin.requests = dict(self.requests)
        return twin

    def convert(self, keep=None):
        """Rewrite the file as Codex does when it converts one to numbered lines.

        Other threads' metadata goes, and a turn without a start line gets one,
        dated by the next line. A subagent's boundary is set at the end of what it
        had so far. Of a subagent that compacted, only the last lines stay
        (``keep``), all stamped with the thread's creation.
        """
        self.codex.version, self.numbered = "paginated", True
        head, lines = self.lines[0], []
        for i, line in enumerate(self.lines[1:]):
            if line["payload"].get("type") == "user_message" and not any(
                    before["payload"].get("type") == "task_started" for before in lines[-2:]):
                lines.append({**line, "payload": {
                    "type": "task_started", "turn_id": f"rollout-{i}",
                    "started_at": int(datetime.fromisoformat(line["timestamp"]).timestamp())}})
            if line["type"] != "session_meta":
                lines.append(line)
        if keep is not None:
            lines = [{**line, "timestamp": head["timestamp"]} for line in lines[-keep:]]
        self.lines = [{**line, "ordinal": n} for n, line in enumerate([head, *lines])]
        if isinstance(head["payload"]["source"], dict):
            head["payload"]["subagent_history_start_ordinal"] = len(self.lines)
        self.history = [(line["type"], line["payload"], self.file_id, line["ordinal"])
                        for line in self.lines]
        return self

    def _copy(self, items, **extra):
        if self.numbered:
            extra["subagent_history_start_ordinal"] = len(items) + 1
        self.write("session_meta", self.meta(**extra))
        for kind, payload, _file, _number in items:
            self.write(kind, payload)
        return self._take_over(items)

    def _refer(self, items, fork=True, **extra):
        items = [item for item in items if item[0] != "session_meta"]
        if items:
            _kind, _payload, file, number = items[-1]
            self.first = number + 1
            extra["history_base"] = {"thread_id": file, "end_ordinal_exclusive": number + 1}
            if fork:  # where the parent's part ends; a revert keeps this number
                extra["forked_from_ordinal_exclusive"] = number + 1
        self.write("session_meta", self.meta(**extra))
        self.history[1:] = items
        self.write("event_msg", {"type": "thread_settings_applied", "thread_id": self.id})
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


def vector(usages):
    """Several requests' usage, the way the scanner stores it."""
    return extract._codex_vector([sum(usage[i] for usage in usages) for i in range(3)])


def reasons(result):
    return result["accounting"]["unresolvedReasons"]


def miscounted(results):
    """[(thread names, counted, true usage)] where they differ.

    Copies of one file are checked together: a request in both counts once.
    """
    wrong = []
    for original in {thread.original for thread in results}:
        files = [thread for thread in results if thread.original is original]
        requests = {n: usage for thread in files for n, usage in thread.requests.items()}
        got = [sum(parts) for parts in zip(*(counted(results[thread]) for thread in files))]
        if got != vector(requests.values()):
            wrong.append(([thread.name for thread in files], got, vector(requests.values())))
    return wrong
