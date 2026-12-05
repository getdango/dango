"""tests/unit/test_failure_injection_dlt_refresh.py

A dlt full refresh (the staged one for merge and append sources, and the one for replace-only
sources) that fails at any write, by an exception or an interrupt, loses no row.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.factories import failure_dlt_scenarios as scenarios
from tests.factories.failure_cases import References, scenario_failures
from tests.factories.failure_injection import EXCEPTION, INTERRUPT, first_occurrences

pytestmark = pytest.mark.unit

CASES = [
    ("dlt-staged-full-refresh", EXCEPTION),
    ("dlt-staged-full-refresh", INTERRUPT),
    ("native-replace-full-refresh", EXCEPTION),
    ("native-replace-full-refresh", INTERRUPT),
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
    assert ran >= 10, f"{name}: only {ran} case(s) ran"
    assert not failures, "\n".join(failures)
