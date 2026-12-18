"""tests/factories/failure_kill_child.py

The child process of a hard-kill case: runs one scenario's operation and ends itself at one point.

Usage: python -m tests.factories.failure_kill_child <module>:<scenario> <project> <key> <occurrence>
It exits with ``KILL_EXIT_CODE`` at the point (no cleanup runs, as with SIGKILL), or 0 if the run
ended without reaching it.
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

from tests.factories.failure_injection import KILL, Injector, injecting


def main(argv: list[str]) -> int:
    scenario_ref, project, key, occurrence = argv
    module_name, scenario_name = scenario_ref.split(":", 1)
    scenario = importlib.import_module(module_name).SCENARIOS[scenario_name]
    injector = Injector(mode=KILL, target=(key, int(occurrence)))
    with injecting(injector):
        try:
            scenario.run(Path(project))
        except BaseException as exc:  # reported, not raised: the parent reads the exit code
            print(f"run ended with {type(exc).__name__} before the point", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
