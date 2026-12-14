"""tests/unit/test_failure_injection_state_upgrade.py

The first sync after upgrading a 1.0.14 project copies its dlt state from dlt's machine-wide folder
into `<project>/.dlt/pipelines`, then syncs. Failed at any write (the copy, its rename, every write of
the sync), by an exception, an interrupt or a hard kill in a child process, it loses no row, and the
next sync ends exactly where it ends without the failure: no row missing, none loaded twice. Both
sync methods, real dlt and DuckDB.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.factories import failure_state_upgrade_scenarios as scenarios
from tests.factories.failure_cases import References, scenario_failures
from tests.factories.failure_injection import (
    EXCEPTION,
    INTERRUPT,
    KILL,
    first_occurrences,
    kill_points,
)

pytestmark = pytest.mark.unit

CASES = [
    ("dlt-upgrade-plain-sync", EXCEPTION),
    ("dlt-upgrade-plain-sync", INTERRUPT),
    # No native EXCEPTION case, as in test_failure_injection_dlt_sync.py: an error after a
    # dlt_native load committed restores the older state by design (committed_load.py), so the
    # next sync appends those rows again, with or without this change.
    ("native-upgrade-plain-sync", INTERRUPT),
    ("dlt-upgrade-plain-sync", KILL),
    ("native-upgrade-plain-sync", KILL),
]


@pytest.fixture(scope="module")
def prepared() -> dict[str, References]:
    return {}


@pytest.mark.parametrize(("name", "mode"), CASES)
def test_no_row_is_lost(
    name: str, mode: str, prepared: dict[str, References], tmp_path_factory: pytest.TempPathFactory
) -> None:
    def workdir(label: str) -> Path:
        return tmp_path_factory.mktemp(label)

    choose = kill_points if mode == KILL else first_occurrences
    failures, ran = scenario_failures(scenarios, name, mode, prepared, workdir, choose)
    assert ran >= 8, f"{name}: only {ran} case(s) ran"
    assert not failures, "\n".join(failures)


def test_the_copy_and_its_rename_are_points(
    prepared: dict[str, References], tmp_path_factory: pytest.TempPathFactory
) -> None:
    """Positive control: the run passes through the copy and the rename, so the cases above hit them."""
    from tests.factories.failure_cases import references

    refs = references(
        scenarios.SCENARIOS["native-upgrade-plain-sync"], tmp_path_factory.mktemp("points")
    )
    keys = {p.key for p in refs.points}
    assert any("pipeline_home._copy_checked|file:copytree" in k for k in keys), keys
    assert any("pipeline_home.adopt_machine_state|file:rename" in k for k in keys), keys
