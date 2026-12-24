"""Which session files the scripts here may open.

A machine can have session files that no script may open. ``local_rules.py``,
next to this file, says which. It belongs to the machine: git ignores it, and
nothing it knows belongs in this repository. It holds one function,

    closed(paths) -> the ones among them that must stay closed

Without that file nothing is opened and the scripts stop, so losing it can't
open everything. Where nothing is off limits, it is:

    def closed(paths):
        return set()
"""

import importlib.util
from pathlib import Path

RULES = Path(__file__).resolve().parent / "local_rules.py"


def openable(paths):
    """The paths that may be opened, in their order. Any doubt raises."""
    paths = [str(path) for path in paths]
    if not RULES.exists():
        raise RuntimeError("local_rules.py is missing: see access.py")
    spec = importlib.util.spec_from_file_location("local_rules", RULES)
    rules = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rules)
    closed = set(rules.closed(paths))
    if not closed <= set(paths):
        raise RuntimeError("local_rules.py named files it wasn't asked about")
    return [path for path in paths if path not in closed]
