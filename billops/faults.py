"""Named places where a test or the demo can kill the process, the way a power cut would.

Does nothing unless BILLOPS_CRASH_AT names the place.
"""

import os

EXIT_CODE = 86


def point(name: str) -> None:
    if os.environ.get("BILLOPS_CRASH_AT") == name:
        os._exit(EXIT_CODE)  # no cleanup, no exception handlers, no flushing
