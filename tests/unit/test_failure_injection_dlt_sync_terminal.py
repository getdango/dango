"""tests/unit/test_failure_injection_dlt_sync_terminal.py

A dlt plain sync whose load job fails for good (a row the table refuses) at any of dlt's load
statements, so dlt aborts the package after other tables may have committed (B05): no row is lost,
and the next sync (with the full refresh its refusal names, when it is refused) loads nothing twice
and misses nothing. Real dlt, real DuckDB.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.factories import failure_dlt_scenarios as scenarios
from tests.factories.failure_cases import References, scenario_failures
from tests.factories.failure_injection import TERMINAL, load_job_statements

pytestmark = pytest.mark.unit

CASES = [
    ("dlt-plain-sync-recovering", TERMINAL),
    ("native-plain-sync-recovering", TERMINAL),
    ("dlt-incremental-recovering", TERMINAL),
    ("native-incremental-recovering", TERMINAL),
]


@pytest.fixture(scope="module")
def prepared() -> dict[str, References]:
    return {}


@pytest.mark.parametrize(("name", "mode"), CASES)
def test_no_row_is_lost_or_doubled(
    name: str, mode: str, prepared: dict[str, References], tmp_path_factory: pytest.TempPathFactory
) -> None:
    def workdir(label: str) -> Path:
        return tmp_path_factory.mktemp(label)

    failures, ran = scenario_failures(scenarios, name, mode, prepared, workdir, load_job_statements)
    assert ran >= 5, f"{name}: only {ran} case(s) ran"
    assert not failures, "\n".join(failures)
