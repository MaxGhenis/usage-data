"""Which session files the scripts here may open.

A machine can have session files that no script may open. ``local_rules.py``,
next to this file, says which. It belongs to the machine: git ignores it, and
nothing it knows belongs in this repository. It holds one function,

    closed(paths) -> the ones among them that must stay closed

Each script asks once, about every file it could open, before it opens any.
Without the rules file, or when the rules fail, it stops there. Where nothing
is off limits, the rules are:

    def closed(paths):
        return set()
"""

from pathlib import Path

RULES = Path(__file__).resolve().parent / "local_rules.py"


def openable(paths):
    """The paths that may be opened, in their order. Any doubt raises.

    The errors name no path, because a refresh writes them to its log.
    """
    asked = [str(path) for path in paths]
    if not RULES.is_file():
        raise RuntimeError("local_rules.py is missing: see access.py")
    problem = None
    try:
        # Run from the text each time: an import could reuse an older compiled copy.
        rules = {"__name__": "local_rules", "__file__": str(RULES)}
        exec(compile(RULES.read_text(encoding="utf-8"), "local_rules.py", "exec"), rules)
        answer = rules["closed"](list(asked))
        if not isinstance(answer, (set, frozenset, list, tuple)):
            raise TypeError
        closed = set(answer)
    except (Exception, SystemExit) as error:
        problem = type(error).__name__
    if problem:
        raise RuntimeError(f"local_rules.py failed ({problem}), so nothing is opened")
    if not closed <= set(asked):
        raise RuntimeError("local_rules.py named files it wasn't asked about")
    return [path for path in asked if path not in closed]
