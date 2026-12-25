"""Named moments at which a test or the demo can kill the process, the way a power cut would.

Costs one look at the environment and does nothing unless one of these is set:
BILLOPS_CRASH_AT    die at this moment, e.g. "execute: POST /refunds answered" or, for the third time it comes, "...#3"
BILLOPS_FAULT_TRACE write every moment that is reached to this file, so that a harness can visit them all
"""

from __future__ import annotations

import os
from collections import Counter
from contextvars import ContextVar

EXIT_CODE = 86
node: ContextVar[str] = ContextVar("node", default="worker")
_seen: Counter[str] = Counter()


def point(name: str) -> None:
    crash_at, trace = os.environ.get("BILLOPS_CRASH_AT"), os.environ.get("BILLOPS_FAULT_TRACE")
    if not crash_at and not trace:
        return
    _seen[name] += 1
    label = f"{name}#{_seen[name]}"
    if trace:
        with open(trace, "a", encoding="utf-8") as file:
            file.write(label + "\n")
    if crash_at == label or (crash_at == name and _seen[name] == 1):
        os._exit(EXIT_CODE)  # no cleanup, no exception handlers, no flushing
