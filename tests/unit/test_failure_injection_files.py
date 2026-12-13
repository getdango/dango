"""tests/unit/test_failure_injection_files.py

A file-source sync or full refresh (csv and local_files) that fails at any write (an exception,
one that repeats, or Ctrl+C) loses no row; the next sync ends as it would without the failure.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.factories import failure_file_scenarios as scenarios
from tests.factories.failure_cases import References, scenario_failures
from tests.factories.failure_injection import EXCEPTION, INTERRUPT, PERSISTENT, edge_occurrences

pytestmark = pytest.mark.unit

CASES = [
    (f"{kind}-{name}", mode)
    for kind in ("csv", "local_files")
    for name, mode in (
        ("plain-sync", EXCEPTION),
        ("plain-sync", INTERRUPT),
        ("plain-sync-no-removal", EXCEPTION),
        ("plain-sync-no-removal", INTERRUPT),
        ("plain-sync-moved-project", EXCEPTION),
        ("plain-sync-moved-project", INTERRUPT),
        ("full-refresh", EXCEPTION),
        ("full-refresh", INTERRUPT),
        ("full-refresh-allow-empty", EXCEPTION),
        ("full-refresh-allow-empty", INTERRUPT),
    )
] + [
    (f"{kind}-{name}", PERSISTENT)
    for kind in ("csv", "local_files")
    for name in (
        "plain-sync",
        "plain-sync-no-removal",
        "plain-sync-moved-project",
        "full-refresh",
        "full-refresh-allow-empty",
    )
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

    failures, ran = scenario_failures(scenarios, name, mode, prepared, workdir, edge_occurrences)
    assert ran >= 10, f"{name}: only {ran} case(s) ran"
    assert not failures, "\n".join(failures)
