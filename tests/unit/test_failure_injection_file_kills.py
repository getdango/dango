"""tests/unit/test_failure_injection_file_kills.py

A file-source sync or full refresh killed hard (no cleanup runs) at any write loses no row, and
the next sync ends as it would without the kill. The kill happens in a child process.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.factories import failure_file_scenarios as scenarios
from tests.factories.failure_cases import References, scenario_failures
from tests.factories.failure_injection import KILL, kill_points_first_and_last

pytestmark = pytest.mark.unit

CASES = [
    ("csv-plain-sync", KILL),
    ("csv-plain-sync-no-removal", KILL),
    ("local_files-plain-sync", KILL),
    ("csv-full-refresh", KILL),
    ("csv-full-refresh-allow-empty", KILL),
    ("local_files-full-refresh", KILL),
    ("local_files-full-refresh-allow-empty", KILL),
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

    failures, ran = scenario_failures(
        scenarios, name, mode, prepared, workdir, kill_points_first_and_last
    )
    assert ran >= 8, f"{name}: only {ran} case(s) ran"
    assert not failures, "\n".join(failures)
