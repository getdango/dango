"""tests/factories/marker_kill_child.py

Child process that runs one dlt scenario step and ends itself just after a load job committed.

Usage: python -m tests.factories.marker_kill_child <scenario> <project> <table> <step>
<step> is "run" (the scenario's run) or "follow" (the next normal sync). The process exits with
``KILL_EXIT_CODE`` (no cleanup runs, as with SIGKILL) just before dlt writes the "done" marker of the
first job of <table>: the job's rows are committed, but dlt still lists the job as started. With
``MARKER_KILL_WHERE=started`` it exits as soon as that job is listed as started, before it writes
anything. With ``MARKER_KILL_FORMAT=sql`` the job is <table>'s SQL follow-up job (a merge table's
merge step) instead of its first load file. It exits 0 if the step ended without reaching the point.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

from dlt.common.storages.load_package import PackageStorage

from tests.factories import failure_dlt_scenarios as scenarios
from tests.factories import nested_log_scenarios as nested
from tests.factories.failure_injection import KILL_EXIT_CODE, _wp165_exit


def main(argv: list[str]) -> int:
    name, project, table, step = argv
    started = os.environ.get("MARKER_KILL_WHERE") == "started"
    sql_job = os.environ.get("MARKER_KILL_FORMAT") == "sql"
    real_marker = PackageStorage.save_pending_transition
    real_start = PackageStorage.start_job

    def is_target(file_name: str) -> bool:
        base = os.path.basename(file_name)
        return base.startswith(f"{table}.") and base.endswith(".sql") == sql_job

    def before_marker(self: Any, load_id: str, file_name: str, *args: Any, **kwargs: Any) -> Any:
        if not started and is_target(file_name):
            _wp165_exit(KILL_EXIT_CODE)
        return real_marker(self, load_id, file_name, *args, **kwargs)

    def after_start(self: Any, load_id: str, file_name: str) -> str:
        moved = real_start(self, load_id, file_name)
        if started and is_target(file_name):
            _wp165_exit(KILL_EXIT_CODE)
        return moved

    scenario = {**scenarios.SCENARIOS, **nested.SCENARIOS}[name]
    operation = scenario.run if step == "run" else scenario.follow
    assert operation is not None
    with (
        patch.object(PackageStorage, "save_pending_transition", before_marker),
        patch.object(PackageStorage, "start_job", after_start),
    ):
        try:
            operation(Path(project))
        except BaseException as exc:  # reported, not raised: the parent reads the exit code
            print(f"step ended with {type(exc).__name__} before the point", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
