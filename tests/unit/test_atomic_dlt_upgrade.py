"""tests/unit/test_atomic_dlt_upgrade.py

A project last synced by Dango 1.0.14 (replace tables loaded straight into the live table) syncs.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import patch

import dlt
import pytest
from dlt.common.destination.client import RunnableLoadJob
from dlt.common.storages.load_package import ParsedLoadJobFileName
from dlt.destinations.impl.duckdb.duck import DuckDbClient
from dlt.load.load import Load

from tests.factories.custom_dataset_projects import tables_by_schema
from tests.factories.dlt_state_projects import isolate_home
from tests.unit.test_atomic_dlt_loads import METHODS, rebuild, rows, run, source

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _throwaway_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    isolate_home(monkeypatch, tmp_path / "home")


OLD_EVENTS = [(1, "a"), (2, "a")]
NEW_EVENTS = [(1, "b"), (2, "b"), (3, "b")]
NEW = {"dims": [(1,), (2,), (9,)], "kids": [(1,), (2,), (9,)], "events": NEW_EVENTS}


def old_dango() -> Any:
    """Load as 1.0.14 did: dlt's DuckDB defaults (a replace table is emptied, then filled)."""
    return patch(
        "dango.ingestion.dlt_runner._warehouse_destination",
        side_effect=lambda path: dlt.destinations.duckdb(credentials=str(path)),
    )


CHAIN = ("dims", "dims__kids")


class Stop(Exception):
    """Stands in for a kill or Ctrl+C: the load ends at this point."""


def stop_between_chain_jobs(monkeypatch: pytest.MonkeyPatch, first: str) -> None:
    """Load the table *first* of the `dims` chain, then stop before the other one is loaded."""
    monkeypatch.setenv("LOAD__WORKERS", "1")
    real_run, real_complete = RunnableLoadJob.run_managed, Load.complete_jobs

    def run_managed(job: Any, client: Any, done: Any, /) -> None:
        table = ParsedLoadJobFileName.parse(job._file_path).table_name
        if table in CHAIN and table != first:

            def not_yet() -> None:
                raise RuntimeError("not yet")  # dlt retries the job later

            monkeypatch.setattr(job, "run", not_yet)
        real_run(job, client, done)

    def complete_jobs(load: Any, load_id: str, jobs: Any, schema: Any) -> Any:
        result = real_complete(load, load_id, jobs, schema)
        package = load.load_storage.normalized_packages.get_load_package_jobs(load_id)
        if first in {job.table_name for job in package["completed_jobs"]}:
            raise Stop
        return result

    monkeypatch.setattr(RunnableLoadJob, "run_managed", run_managed)
    monkeypatch.setattr(Load, "complete_jobs", complete_jobs)


def stop_after_first_package() -> Any:
    real = Load.complete_package

    def complete_package(load: Any, load_id: str, schema: Any, aborted: bool = False) -> None:
        real(load, load_id, schema, aborted)
        raise Stop

    return patch.object(Load, "complete_package", complete_package)


def project(tmp_path: Path) -> Path:
    root = tmp_path / "p"
    (root / "data").mkdir(parents=True)
    return root


@pytest.mark.parametrize("method", METHODS)
class TestAfterAnUpgrade:
    def test_a_staging_schema_1_0_14_left_behind(self, tmp_path: Path, method: str) -> None:
        """1.0.14 kept merge staging only, under the same schema version the next load has.

        `run` syncs through the runner alone, so no end-of-sync cleanup drops that schema.
        """
        root = project(tmp_path)
        with old_dango():
            assert run(root, method, source([1, 2, 3], OLD_EVENTS)) == "success"
        assert "raw_ev_staging" in tables_by_schema(root)

        assert run(root, method, source([1, 2, 9], NEW_EVENTS)) == "success"

        assert rows(root) == NEW

    def test_a_failed_1_0_14_sync(self, tmp_path: Path, method: str) -> None:
        root = project(tmp_path)
        with old_dango():
            assert run(root, method, source([1, 2, 3], OLD_EVENTS)) == "success"
            rebuild(root, "dims", "id < 9")
            assert run(root, method, source([1, 2, 9], NEW_EVENTS)) == "failed"
        rebuild(root, "dims", None)

        assert run(root, method, source([1, 2, 9], NEW_EVENTS)) == "success"

        assert rows(root) == NEW

    def test_a_load_1_0_14_started_and_did_not_finish(self, tmp_path: Path, method: str) -> None:
        """Every file was written, then the load stopped: dlt resumes it without its set-up."""
        root = project(tmp_path)
        with old_dango():
            assert run(root, method, source([1, 2, 3], OLD_EVENTS)) == "success"
            with patch.object(DuckDbClient, "complete_load", side_effect=RuntimeError("cut")):
                assert run(root, method, source([1, 2, 9], NEW_EVENTS)) == "failed"

        assert run(root, method, source([1, 2, 9], NEW_EVENTS)) == "success"

        assert rows(root) == NEW

    @pytest.mark.parametrize("first", CHAIN)
    def test_a_load_1_0_14_stopped_between_the_tables_of_a_replace_table(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str, first: str
    ) -> None:
        """1.0.14 emptied both tables and loaded one; dlt copies both from staging at the end.

        The sync stops again right after it finishes that old load, before its own new rows.
        """
        root = project(tmp_path)
        with old_dango():
            assert run(root, method, source([1, 2, 3], OLD_EVENTS)) == "success"
            with monkeypatch.context() as stopping:
                stop_between_chain_jobs(stopping, first)
                assert run(root, method, source([1, 2, 9], NEW_EVENTS)) == "failed"

        with stop_after_first_package():
            assert run(root, method, source([1, 2, 10], NEW_EVENTS)) == "failed"

        assert rows(root) == NEW
