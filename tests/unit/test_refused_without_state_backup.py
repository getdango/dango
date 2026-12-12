"""tests/unit/test_refused_without_state_backup.py

A sync killed mid-run leaves its `<pipeline>_backup_<YYYYmmdd_HHMMSS>` folder. A run that starts in
the same second used to find the name taken, run without a state backup, and, when the
empty-replace guard refused it, drop its package with no state to put back: its new append rows
were lost. Real dlt and DuckDB, both sync methods.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any
from unittest.mock import patch

import dlt
import pytest

from dango.ingestion import dlt_runner
from dango.ingestion.dlt_runner import EMPTY_REPLACE_PROTECTION_ERROR_TYPE, DltPipelineRunner
from tests.factories.empty_guard_runs import METHODS, ids, sync

pytestmark = pytest.mark.unit

NAME = "nb"
STAMP = "20260101_000000"


@pytest.fixture(autouse=True)
def _isolate_dlt_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DLT_DATA_DIR", str(tmp_path / "dlt_data"))
    monkeypatch.setattr(dlt_runner.time, "sleep", lambda _s: None)


def shop(dims: list[int], facts: int = 3) -> Any:
    @dlt.resource(name="dims", write_disposition="replace")
    def _dims() -> Any:
        yield from ({"id": i} for i in dims)

    @dlt.resource(name="facts", write_disposition="append")
    def _facts(cursor: Any = dlt.sources.incremental("id", initial_value=0)) -> Any:
        yield from ({"id": i} for i in range(1, facts + 1))

    @dlt.source(name=NAME)
    def _src() -> Any:
        return [_dims, _facts]

    return _src()


def pending() -> list[str]:
    pipeline = dlt.attach(NAME)
    return sorted(
        [*pipeline.list_extracted_load_packages(), *pipeline.list_normalized_load_packages()]
    )


def left_by_a_killed_sync(stamp: str) -> Path:
    """The backup folder a sync killed in the same second left behind."""
    folder = Path(os.environ["DLT_DATA_DIR"]) / "pipelines" / f"{NAME}_backup_{stamp}"
    folder.mkdir(parents=True)
    return folder


def seeded(tmp_path: Any, method: str) -> DltPipelineRunner:
    runner = DltPipelineRunner(tmp_path)
    assert sync(runner, method, NAME, shop([1, 2, 3]))["status"] == "success"
    return runner


@pytest.mark.parametrize("method", METHODS)
def test_refused_without_a_state_backup_keeps_its_package_and_state(
    tmp_path: Any, method: str
) -> None:
    """Every attempt finds the name taken: no backup, so nothing is dropped and the new state
    stays (they match); the next sync loads facts 4 and 5 once."""
    runner = seeded(tmp_path, method)
    left_by_a_killed_sync(STAMP)

    with patch.object(dlt_runner, "_backup_stamp", return_value=STAMP):
        result = sync(runner, method, NAME, shop([], facts=5))  # facts 4 and 5 are new

    assert result.get("error_type") == EMPTY_REPLACE_PROTECTION_ERROR_TYPE, result
    assert len(pending()) == 1
    later = sync(runner, method, NAME, shop([7, 8], facts=6))
    assert later["status"] == "success", later.get("error")
    assert ids(runner, NAME, "facts") == [1, 2, 3, 4, 5, 6]
    assert ids(runner, NAME, "dims") == [7, 8]


@pytest.mark.parametrize("method", METHODS)
def test_a_backup_name_taken_in_the_same_second_waits_for_the_next(
    tmp_path: Any, method: str
) -> None:
    """The second try gets the next second's name: the backup is made and the refused run is
    undone as usual (its package dropped, the old state back)."""
    runner = seeded(tmp_path, method)
    leftover = left_by_a_killed_sync(STAMP)
    stamps = iter([STAMP, "20260101_000001"])

    with patch.object(dlt_runner, "_backup_stamp", side_effect=lambda: next(stamps)):
        result = sync(runner, method, NAME, shop([], facts=5))

    assert result.get("error_type") == EMPTY_REPLACE_PROTECTION_ERROR_TYPE, result
    assert pending() == []
    assert leftover.is_dir()  # another run's folder is left alone
    later = sync(runner, method, NAME, shop([7, 8], facts=6))
    assert later["status"] == "success", later.get("error")
    assert ids(runner, NAME, "facts") == [1, 2, 3, 4, 5, 6]
