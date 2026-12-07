"""tests/unit/test_failure_injection_dlt_refresh_persistent.py

A dlt full refresh (staged, or replace-only) that hits an error which repeats on every retry, at
any write, loses no row, and the next sync ends as it would without the error.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.factories import failure_dlt_scenarios as scenarios
from tests.factories.failure_cases import References, scenario_failures
from tests.factories.failure_injection import PERSISTENT, first_and_batch_occurrences

pytestmark = pytest.mark.unit

CASES = [("dlt-staged-full-refresh", PERSISTENT), ("native-replace-full-refresh", PERSISTENT)]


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
        scenarios, name, mode, prepared, workdir, first_and_batch_occurrences
    )
    assert ran >= 8, f"{name}: only {ran} case(s) ran"
    assert not failures, "\n".join(failures)
