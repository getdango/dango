"""tests/unit/test_failure_injection_dlt_refresh.py

A dlt full refresh (the staged one for merge and append sources, and the one for replace-only
sources) that fails at any write, by an exception or an interrupt, loses no row.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.factories import failure_dlt_scenarios as scenarios
from tests.factories.failure_cases import References, references, run_case, scenario_failures
from tests.factories.failure_injection import (
    BATCH_JOIN,
    EXCEPTION,
    INTERRUPT,
    first_and_batch_occurrences,
)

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

    failures, ran = scenario_failures(
        scenarios, name, mode, prepared, workdir, first_and_batch_occurrences
    )
    assert ran >= 10, f"{name}: only {ran} case(s) ran"
    assert not failures, "\n".join(failures)


def test_the_second_create_batch_is_a_case_of_its_own(
    prepared: dict[str, References], tmp_path_factory: pytest.TempPathFactory
) -> None:
    """The staged full refresh creates tables in two staging schemas, as two batches of the same
    kinds of statement. They share a key, so the second batch must still be chosen and reached."""
    name = "dlt-staged-full-refresh"
    if name not in prepared:
        prepared[name] = references(scenarios.SCENARIOS[name], tmp_path_factory.mktemp(name))
    refs = prepared[name]
    second = [
        p
        for p in first_and_batch_occurrences(refs.points)
        if BATCH_JOIN in p.key and "CREATE TABLE" in p.key and p.occurrence == 2
    ]
    assert len(second) == 1, [p.label() for p in refs.points]
    outcome = run_case(scenarios.SCENARIOS[name], refs, second[0], EXCEPTION)
    assert outcome.fired and not outcome.problems, outcome.describe()
