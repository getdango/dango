"""tests/unit/test_failure_injection_restore.py

A local backup restore that fails at any file step (an exception, one that repeats, Ctrl+C or a
hard kill) leaves the old or the restored warehouse whole; the next sync ends as without the failure.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.factories import failure_restore_scenarios as scenarios
from tests.factories.failure_cases import References, scenario_failures
from tests.factories.failure_injection import (
    EXCEPTION,
    INTERRUPT,
    KILL,
    PERSISTENT,
    first_occurrences,
)

pytestmark = pytest.mark.unit

CASES = [
    ("local-restore-file-source", EXCEPTION),
    ("local-restore-file-source", INTERRUPT),
    ("local-restore-file-source", KILL),
    ("local-restore-file-source", PERSISTENT),
    ("local-restore", EXCEPTION),
    ("local-restore", INTERRUPT),
    ("local-restore", KILL),
    ("local-restore", PERSISTENT),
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
    assert ran >= 3, f"{name}: only {ran} case(s) ran"
    assert not failures, "\n".join(failures)
