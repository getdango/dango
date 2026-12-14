"""tests/factories/state_save_kill_child.py

Child process for the state catch-up tests: one plain sync of the failure-injection source that is
killed hard (no cleanup runs) right after dlt committed the extract package and before it saved
``state.json``.

usage: python -m tests.factories.state_save_kill_child <project> <method>
"""

from __future__ import annotations

import sys
from pathlib import Path

from dlt.pipeline.pipeline import Pipeline

from tests.factories import failure_dlt_scenarios as scenarios
from tests.factories.failure_cases import in_project
from tests.factories.failure_injection import hard_kill

_REAL_SAVE = Pipeline._save_state


def _killing_save(self: Pipeline, state: object) -> None:
    if self.list_extracted_load_packages():  # the package is committed: die before the save
        hard_kill()
    _REAL_SAVE(self, state)  # type: ignore[arg-type]


def main() -> None:
    project, method = Path(sys.argv[1]), sys.argv[2]
    Pipeline._save_state = _killing_save  # type: ignore[method-assign,assignment]
    with in_project(project):
        scenarios.sync(project, method, scenarios.NOW, scenarios.INCREMENTAL)
    raise SystemExit(3)  # not killed: the test fails on this exit code


if __name__ == "__main__":
    main()
