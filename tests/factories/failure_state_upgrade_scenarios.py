"""tests/factories/failure_state_upgrade_scenarios.py

The first sync after upgrading a 1.0.14 project: its dlt state is in dlt's machine-wide folder and is
copied into `<project>/.dlt/pipelines` (`pipeline_home.adopt_machine_state()`) before the sync runs.

The harness points `DLT_DATA_DIR` at the project's `dlt_data` folder; these scenarios set it only
while they make the 1.0.14 layout (`DLT_DATA_DIR` = the machine-wide folder's parent, which is where
1.0.14 kept state with no `DLT_DATA_DIR`) and remove it for the run and the next sync, so both run
as a 1.0.15 project does by default. HOME and USERPROFILE stay inside the project folder, so each
case's copy carries its own machine-wide folder.
"""

from __future__ import annotations

import contextlib
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from tests.factories import failure_dlt_scenarios as dlt_scenarios
from tests.factories.failure_cases import Scenario

NAME = dlt_scenarios.NAME


@contextlib.contextmanager
def _layout(project: Path, machine_wide: bool) -> Iterator[None]:
    """1.0.14's layout (state in dlt's machine-wide folder) or 1.0.15's default (per project)."""
    keys = ("DLT_DATA_DIR", "USERPROFILE", "XDG_DATA_HOME")
    saved = {key: os.environ.get(key) for key in keys}
    os.environ.pop("XDG_DATA_HOME", None)
    os.environ["USERPROFILE"] = os.environ.get("HOME", str(project / "home"))
    os.environ.pop("DLT_DATA_DIR", None)
    if machine_wide:
        from dango.ingestion.pipeline_home import machine_pipelines_dir

        os.environ["DLT_DATA_DIR"] = str(machine_pipelines_dir().parent)
    try:
        yield
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def upgrade_scenario(name: str, method: str, tables: tuple[str, ...]) -> Scenario:
    def prepare(project: Path) -> None:
        with _layout(project, machine_wide=True):
            result = dlt_scenarios.sync(project, method, dlt_scenarios.BEFORE, tables)
        assert result["status"] == "success"
        assert not (project / ".dlt" / "pipelines").exists()

    def run(project: Path) -> Any:
        with _layout(project, machine_wide=False):
            return dlt_scenarios.sync(project, method, dlt_scenarios.NOW, tables)

    return Scenario(
        name=name,
        prepare=prepare,
        run=run,
        read=dlt_scenarios.read,
        follow=run,
        warned=dlt_scenarios.warned,
    )


SCENARIOS: dict[str, Scenario] = {
    scn.name: scn
    for scn in (
        upgrade_scenario("dlt-upgrade-plain-sync", "dlt", dlt_scenarios.MIXED),
        upgrade_scenario("native-upgrade-plain-sync", "native", dlt_scenarios.MIXED),
    )
}
