"""tests/unit/test_failure_injection_dlt_sync_persistent.py

A dlt plain sync (replace, merge and append tables) that hits an error which repeats on every
retry, at any write, loses no row, and the next sync loads nothing twice.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.factories import failure_dlt_scenarios as scenarios
from tests.factories.failure_cases import References, scenario_failures
from tests.factories.failure_injection import PERSISTENT, first_occurrences

pytestmark = pytest.mark.unit

CASES = [
    ("dlt-incremental-plain-sync", PERSISTENT),
    ("dlt-plain-sync", PERSISTENT),
    ("dlt-replace-plain-sync", PERSISTENT),
    ("native-replace-plain-sync", PERSISTENT),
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

    failures, ran = scenario_failures(scenarios, name, mode, prepared, workdir, first_occurrences)
    assert ran >= 8, f"{name}: only {ran} case(s) ran"
    assert not failures, "\n".join(failures)
