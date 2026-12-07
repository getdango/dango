"""tests/unit/test_possible_duplicates_stops.py

A sync timeout or an interrupt during the checks goes through; the check after a load needs success.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import duckdb
import pytest

from dango.exceptions import SyncTimeoutError
from tests.unit.test_possible_duplicates_verify import DS, NAME, STAGING, saved

pytestmark = pytest.mark.unit


class _Stopping:
    """A connection whose queries are stopped by *error* (a sync timeout or an interrupt)."""

    def __init__(self, error: BaseException) -> None:
        self.error = error

    def execute(self, *args: Any) -> Any:
        raise self.error

    def table(self, *args: Any) -> Any:
        raise self.error

    def close(self) -> None:
        pass


STOPS = [
    (SyncTimeoutError("Sync exceeded 1 minute timeout"), SyncTimeoutError),
    (KeyboardInterrupt(), KeyboardInterrupt),
    (duckdb.InterruptException("INTERRUPT Error"), KeyboardInterrupt),
]


@pytest.mark.parametrize(("error", "raised"), STOPS)
def test_check_after_load_lets_a_stop_through_and_keeps_the_warning(
    tmp_path: Path, error: BaseException, raised: type[BaseException]
) -> None:
    from dango.ingestion.possible_duplicates import verify_after_load
    from dango.utils.possible_duplicates import save_warning

    save_warning(tmp_path, NAME, DS, {"once": {"1"}}, verify={"once"})
    with pytest.raises(raised):
        verify_after_load(tmp_path, NAME, lambda: _Stopping(error))

    after = saved(tmp_path)
    assert after is not None and after["tables"] == {"once": ["1"]}


@pytest.mark.parametrize(("error", "raised"), STOPS)
def test_check_before_load_lets_a_stop_through(
    error: BaseException, raised: type[BaseException]
) -> None:
    from dango.ingestion.possible_duplicates import _has_rows_of, _staging_has_rows

    with pytest.raises(raised):
        _staging_has_rows(_Stopping(error), {STAGING}, "log", {"2"}, [])
    with pytest.raises(raised):
        _has_rows_of(_Stopping(error), DS, "log", {"2"}, [])


@pytest.mark.parametrize(("failed", "checks"), [(True, 0), (False, 1)])
def test_check_runs_only_after_a_load_without_failed_jobs(
    tmp_path: Path, failed: bool, checks: int
) -> None:
    import importlib
    from unittest.mock import MagicMock, patch

    from dango.ingestion.dlt_runner import DltPipelineRunner

    # The module itself: dango.utils exports a function of the same name
    lock_module = importlib.import_module("dango.utils.dbt_lock")

    runner = MagicMock(spec=DltPipelineRunner)
    runner.project_root = tmp_path
    pipeline = MagicMock()
    pipeline.load.return_value = MagicMock(has_failed_jobs=failed)
    with (
        patch("dango.platform.common.metabase_lifecycle.stop_metabase_for_writes", return_value=0),
        patch.object(lock_module, "DbtLock"),
        patch("dango.ingestion.dlt_runner.merge_staging_refusal", return_value=None),
        patch("dango.ingestion.dlt_runner.check_before_load"),
        patch("dango.ingestion.dlt_runner.verify_after_load") as check,
    ):
        DltPipelineRunner._load_with_lock(runner, pipeline, NAME)

    assert check.call_count == checks


def test_stop_while_dlt_lists_its_packages_goes_through(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from dango.ingestion.possible_duplicates import check_before_load

    def stopped() -> Any:
        raise SyncTimeoutError("Sync exceeded 1 minute timeout")

    pipeline = SimpleNamespace(_get_load_storage=stopped)
    with pytest.raises(SyncTimeoutError):
        check_before_load(tmp_path, NAME, pipeline, DS, lambda: None)


def test_stop_while_the_warning_is_saved_goes_through(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import dango.ingestion.possible_duplicates as pd

    def stopped(*args: Any, **kwargs: Any) -> Any:
        raise SyncTimeoutError("Sync exceeded 1 minute timeout")

    resumed = pd.ResumedJobs({"log": {"1"}}, {}, {}, set())
    monkeypatch.setattr(pd, "resumed_jobs", lambda pipeline: resumed)
    monkeypatch.setattr(pd, "_committed", lambda *args: True)
    monkeypatch.setattr(pd, "save_warning", stopped)
    with pytest.raises(SyncTimeoutError):
        pd.check_before_load(tmp_path, NAME, None, DS, lambda: _Stopping(KeyboardInterrupt()))


def test_stop_while_the_strategies_are_read_goes_through() -> None:
    from dango.ingestion.possible_duplicates import upsert_tables

    class Stopped:
        @property
        def default_schema(self) -> Any:
            raise SyncTimeoutError("Sync exceeded 1 minute timeout")

    with pytest.raises(SyncTimeoutError):
        upsert_tables(Stopped())
