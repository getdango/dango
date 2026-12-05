"""tests/unit/test_atomic_dlt_upgrade.py

A project last synced by Dango 1.0.14 (replace tables loaded straight into the live table) syncs.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import patch

import dlt
import pytest
from dlt.destinations.impl.duckdb.duck import DuckDbClient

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
