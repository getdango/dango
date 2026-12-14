"""tests/unit/test_failure_injection_dlt_sync.py

A dlt plain sync (merge and append tables, or replace tables) that fails at any write, by an
exception or an interrupt, loses no row and the next sync loads nothing twice. A `dlt_native` sync
that fails after its load committed puts the old position back and stops plain syncs (N7); the
"recovering" scenarios follow it with the `--full-refresh` the refusal names. Real dlt, real DuckDB.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.factories import failure_dlt_scenarios as scenarios
from tests.factories.failure_cases import References, scenario_failures
from tests.factories.failure_injection import EXCEPTION, INTERRUPT, first_occurrences

pytestmark = pytest.mark.unit

CASES = [
    ("dlt-plain-sync", EXCEPTION),
    ("dlt-plain-sync", INTERRUPT),
    ("native-plain-sync", INTERRUPT),
    ("native-plain-sync-recovering", EXCEPTION),
    ("dlt-incremental-plain-sync", EXCEPTION),
    ("dlt-incremental-plain-sync", INTERRUPT),
    ("native-incremental-plain-sync", INTERRUPT),
    ("native-incremental-recovering", EXCEPTION),
    ("dlt-replace-plain-sync", EXCEPTION),
    ("dlt-replace-plain-sync", INTERRUPT),
    ("native-replace-plain-sync", EXCEPTION),
    ("native-replace-plain-sync", INTERRUPT),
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
