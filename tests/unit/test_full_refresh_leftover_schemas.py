"""tests/unit/test_full_refresh_leftover_schemas.py

A staged `--full-refresh` finds its staging schema already there. What an earlier refresh left behind
(dlt wrote it, so it holds `_dlt_version`) is cleared and the retry succeeds; tables without dlt's
bookkeeping were not made by a refresh and are never dropped. Real dlt + DuckDB, both sync methods.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import duckdb
import pytest

from tests.factories.custom_dataset_projects import ids_in, plant, tables_by_schema, warehouse
from tests.factories.dlt_state_projects import isolate_home, project
from tests.factories.full_refresh_runs import METHODS, entry_of, error_of, source_of, sync_all

pytestmark = pytest.mark.unit

STAGING = "raw_a_fullrefresh_staging"
INTERNAL = "raw_a_fullrefresh_staging_staging"


@pytest.fixture(autouse=True)
def _throwaway_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    isolate_home(monkeypatch, tmp_path / "home")


def upto(n: int) -> list[int]:
    return list(range(1, n + 1))


def die(*args: object, **kwargs: object) -> None:
    raise KeyboardInterrupt


def execute(root: Path, sql: str) -> None:
    con = duckdb.connect(str(warehouse(root)))
    try:
        con.execute(sql)
    finally:
        con.close()


@pytest.mark.parametrize("method", METHODS)
class TestTheRefreshStillClearsItsOwnLeftovers:
    @pytest.mark.parametrize("disposition", ["append", "merge"])
    def test_an_ordinary_staged_refresh_leaves_no_staging_schema(
        self, tmp_path: Path, method: str, disposition: str
    ) -> None:
        root = project(tmp_path, "p", entry_of(method, "a"))
        source = source_of(method, "a")
        sync_all(root, [source], disposition=disposition)

        summary = sync_all(
            root, [source], rows={"a": 8}, full_refresh=True, disposition=disposition
        )

        assert summary["failed_count"] == 0, summary["failed_sources"]
        assert ids_in(root, "raw_a") == upto(8)
        assert not [s for s in tables_by_schema(root) if "fullrefresh" in s]

    @pytest.mark.parametrize("disposition", ["append", "merge"])
    def test_a_retry_after_an_interrupted_refresh_succeeds(
        self, tmp_path: Path, method: str, disposition: str
    ) -> None:
        root = project(tmp_path, "p", entry_of(method, "a"))
        source = source_of(method, "a")
        sync_all(root, [source], disposition=disposition)
        # Stops after the staging load, before the swap and the cleanup
        with (
            patch("dango.ingestion.dlt_runner.staged_source_state", die),
            pytest.raises(KeyboardInterrupt),
        ):
            sync_all(root, [source], rows={"a": 7}, full_refresh=True, disposition=disposition)
        assert "_dlt_version" in tables_by_schema(root)[STAGING]
        assert (INTERNAL in tables_by_schema(root)) is (disposition == "merge")

        summary = sync_all(
            root, [source], rows={"a": 8}, full_refresh=True, disposition=disposition
        )

        assert summary["failed_count"] == 0, summary["failed_sources"]
        assert ids_in(root, "raw_a") == upto(8)
        assert not [s for s in tables_by_schema(root) if "fullrefresh" in s]

    def test_an_empty_leftover_schema_does_not_block_the_refresh(
        self, tmp_path: Path, method: str
    ) -> None:
        root = project(tmp_path, "p", entry_of(method, "a"))
        source = source_of(method, "a")
        sync_all(root, [source])
        execute(root, f"CREATE SCHEMA {STAGING}")

        summary = sync_all(root, [source], rows={"a": 8}, full_refresh=True)

        assert summary["failed_count"] == 0, summary["failed_sources"]
        assert ids_in(root, "raw_a") == upto(8)


@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize("schema", [STAGING, INTERNAL], ids=["staging", "staging_staging"])
class TestTablesNoRefreshMadeAreNeverDropped:
    def test_a_hand_made_table_survives_and_the_refresh_is_refused(
        self, tmp_path: Path, method: str, schema: str
    ) -> None:
        root = project(tmp_path, "p", entry_of(method, "a"))
        source = source_of(method, "a")
        sync_all(root, [source])
        plant(root, schema, ("keep_me",))

        summary = sync_all(root, [source], rows={"a": 8}, full_refresh=True)

        message = error_of(summary, "a")
        assert "was not fully refreshed" in message
        assert schema in message and "keep_me" in message and "drop that schema" in message
        assert tables_by_schema(root)[schema] == ["keep_me"]
        assert ids_in(root, schema, "keep_me") == [1]
        assert ids_in(root, "raw_a") == upto(5)

    def test_a_hand_made_view_survives_too(self, tmp_path: Path, method: str, schema: str) -> None:
        root = project(tmp_path, "p", entry_of(method, "a"))
        source = source_of(method, "a")
        sync_all(root, [source])
        execute(root, f"CREATE SCHEMA {schema}")
        execute(root, f"CREATE VIEW {schema}.my_view AS SELECT * FROM raw_a.events")

        summary = sync_all(root, [source], rows={"a": 8}, full_refresh=True)

        assert "my_view" in error_of(summary, "a")
        assert ids_in(root, schema, "my_view") == upto(5)
