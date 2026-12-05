"""tests/unit/test_failure_injection_dlt_sync_kills.py

A dlt plain sync (replace, merge and append tables) killed hard (no cleanup runs) at any write
loses no row, and the next sync loads nothing twice. The kill happens in a child process.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.factories import failure_dlt_scenarios as scenarios
from tests.factories.failure_cases import References, scenario_failures
from tests.factories.failure_injection import KILL, kill_points

pytestmark = pytest.mark.unit

CASES = [
    ("dlt-incremental-plain-sync", KILL),
    ("native-incremental-plain-sync", KILL),
    ("dlt-plain-sync", KILL),
    ("native-plain-sync", KILL),
    ("dlt-replace-plain-sync", KILL),
    ("native-replace-plain-sync", KILL),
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

    failures, ran = scenario_failures(scenarios, name, mode, prepared, workdir, kill_points)
    assert ran >= 8, f"{name}: only {ran} case(s) ran"
    assert not failures, "\n".join(failures)
