""".github/wp165/os_exit_child.py

WP-165 PROBE (temporary, not for merge): run a kill child with the old kill (``os._exit``) in place
of ``hard_kill``, to catch the access violation under cdb.

Usage: python .github/wp165/os_exit_child.py <child module> <child args...>
"""

from __future__ import annotations

import os
import runpy
import sys

from tests.factories import failure_injection, marker_kill_child


def old_kill(code: int = failure_injection.KILL_EXIT_CODE) -> None:
    """The kill before WP-165."""
    sys.stdout.flush()
    os._exit(code)


failure_injection.hard_kill = old_kill  # type: ignore[assignment]
marker_kill_child.hard_kill = old_kill  # type: ignore[assignment]

if __name__ == "__main__":
    module = sys.argv[1]
    sys.argv = [module, *sys.argv[2:]]
    if module == "tests.factories.marker_kill_child":
        sys.exit(marker_kill_child.main(sys.argv[1:]))
    runpy.run_module(module, run_name="__main__", alter_sys=True)
