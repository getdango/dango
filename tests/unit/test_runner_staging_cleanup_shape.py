"""tests/unit/test_runner_staging_cleanup_shape.py

The end-of-sync cleanup drops a `*_staging` schema only when it is shaped like dlt's merge staging:
empty, or holding `_dlt_version` and no `_dlt_loads`. Real dlt pipelines against a local DuckDB
through `run_sync` with the real `run_source`, a throwaway HOME, no network.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import patch

import duckdb
import pytest
from dlt.destinations.impl.duckdb.duck import DuckDbClient

from dango.ingestion import dlt_runner
from dango.ingestion.staging_cleanup import staging_schemas_to_drop
from tests.factories.custom_dataset_projects import ids_in, plant, tables_by_schema
from tests.factories.dlt_state_projects import isolate_home, project, write_sources
from tests.factories.full_refresh_runs import METHODS, entry_of, source_of, sync_all

pytestmark = pytest.mark.unit

ONE_TO_FIVE = [1, 2, 3, 4, 5]
# dlt's own tables of a merge-staging schema (`_dlt_version` is what marks it)
MERGE_STAGING = ("_dlt_version", "events")


@pytest.fixture(autouse=True)
def _throwaway_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    isolate_home(monkeypatch, tmp_path / "home")


def execute(root: Path, *statements: str) -> None:
    (root / "data").mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(str(root / "data" / "warehouse.duckdb"))
    try:
        for statement in statements:
            con.execute(statement)
    finally:
        con.close()


def schemas(root: Path) -> set[str]:
    """Every schema of the warehouse, the empty ones included."""
    con = duckdb.connect(str(root / "data" / "warehouse.duckdb"), read_only=True)
    try:
        return {
            r[0]
            for r in con.execute("SELECT schema_name FROM information_schema.schemata").fetchall()
        }
    finally:
        con.close()


def sync_a(root: Path, method: str = "dlt_native", **kwargs: Any) -> None:
    """A successful sync of source `a` (dataset `raw_a`)."""
    summary = sync_all(root, [source_of(method, "a")], **kwargs)
    assert summary["success_sources"] == ["a"], summary


@pytest.mark.parametrize("method", METHODS)
class TestDataNoMergeStagingMadeIsKept:
    @pytest.mark.parametrize("schema", ["a_staging", "raw_a_staging"])
    def test_a_hand_made_schema_survives_a_sync(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], method: str, schema: str
    ) -> None:
        root = project(tmp_path, "p", entry_of(method, "a"))
        execute(
            root,
            f"CREATE SCHEMA {schema}",
            f"CREATE TABLE {schema}.hand_made AS SELECT 7 AS id",
        )

        sync_a(root, method)

        assert ids_in(root, schema, "hand_made") == [7]
        assert ids_in(root, "raw_a") == ONE_TO_FIVE
        assert "Cleaned up" not in capsys.readouterr().out

    def test_a_removed_source_keeps_its_data(self, tmp_path: Path, method: str) -> None:
        root = project(tmp_path, "p", entry_of(method, "a"), entry_of(method, "a_staging"))
        summary = sync_all(root, [source_of(method, "a_staging")], rows={"a_staging": 9})
        assert summary["success_sources"] == ["a_staging"]
        write_sources(root, entry_of(method, "a"))  # `a_staging` is removed, its data kept

        sync_a(root, method)

        assert ids_in(root, "raw_a_staging") == list(range(1, 10))
        assert "_dlt_loads" in tables_by_schema(root)["raw_a_staging"]
        assert ids_in(root, "raw_a") == ONE_TO_FIVE


class TestOtherContentsAreKept:
    @pytest.mark.parametrize(
        "statement",
        [
            "CREATE VIEW a_staging.v AS SELECT 7 AS id",
            "CREATE SEQUENCE a_staging.s",
            "CREATE MACRO a_staging.m(x) AS x + 1",
            "CREATE TYPE a_staging.mood AS ENUM ('ok')",
        ],
        ids=["view", "sequence", "macro", "type"],
    )
    def test_a_schema_holding_something_else_than_tables_is_kept(
        self, tmp_path: Path, statement: str
    ) -> None:
        root = project(tmp_path, "p", entry_of("dlt_native", "a"))
        execute(root, "CREATE SCHEMA a_staging", statement)

        sync_a(root)

        assert "a_staging" in schemas(root)

    def test_a_schema_whose_contents_cannot_be_read_is_kept_and_the_others_are_handled(
        self, tmp_path: Path
    ) -> None:
        root = project(tmp_path, "p", entry_of("dlt_native", "a"))
        plant(root, "a_staging", MERGE_STAGING, proven=True)  # with dlt's record
        plant(root, "raw_a_staging", MERGE_STAGING, proven=True)

        with unreadable("a_staging"):
            sync_a(root)

        assert "a_staging" in schemas(root)
        assert "raw_a_staging" not in schemas(root)


class _Unreadable:
    """A warehouse connection that cannot list the tables of one schema."""

    def __init__(self, connection: Any, schema: str) -> None:
        self._connection = connection
        self._schema = schema

    def execute(self, query: str, parameters: Any = None) -> Any:
        if "information_schema.tables" in query and self._schema in (parameters or []):
            raise duckdb.IOException("cannot read")
        return self._connection.execute(query, parameters)

    def close(self) -> None:
        self._connection.close()


@contextmanager
def unreadable(schema: str) -> Iterator[None]:
    connect = dlt_runner._connect_with_lock_retry

    def _connect(path: Path, source_name: str, operation: str, **kwargs: Any) -> Any:
        connection = connect(path, source_name, operation, **kwargs)
        return _Unreadable(connection, schema) if operation == "staging-cleanup" else connection

    with patch.object(dlt_runner, "_connect_with_lock_retry", _connect):
        yield


@pytest.mark.parametrize("method", METHODS)
class TestMergeStagingIsStillDropped:
    def test_the_staging_schema_of_a_merge_load(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], method: str
    ) -> None:
        root = project(tmp_path, "p", entry_of(method, "a"))

        sync_a(root, method, disposition="merge")
        sync_a(root, method, disposition="merge", rows={"a": 6})

        assert capsys.readouterr().out.count("Cleaned up 1 staging schema") == 2
        assert "raw_a_staging" not in schemas(root)
        assert ids_in(root, "raw_a") == [1, 2, 3, 4, 5, 6]

    def test_the_staging_schema_of_a_replace_that_inserts_from_staging(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        method: str,
    ) -> None:
        monkeypatch.setenv("DESTINATION__REPLACE_STRATEGY", "insert-from-staging")
        root = project(tmp_path, "p", entry_of(method, "a"))

        sync_a(root, method, disposition="replace")

        assert "Cleaned up 1 staging schema" in capsys.readouterr().out
        assert "raw_a_staging" not in schemas(root)
        assert ids_in(root, "raw_a") == ONE_TO_FIVE


class TestAnEmptySchema:
    @pytest.mark.parametrize("schema", ["a_staging", "raw_a_staging"])
    def test_it_is_dropped_even_when_made_by_hand(self, tmp_path: Path, schema: str) -> None:
        """It holds nothing, and nothing tells it apart from one an interrupted load left."""
        root = project(tmp_path, "p", entry_of("dlt_native", "a"))
        execute(root, f"CREATE SCHEMA {schema}")

        sync_a(root)  # an append load: dlt does not write into a staging schema

        assert schema not in schemas(root)


class TestWhatAnInterruptedMergeLoadLeaves:
    @pytest.mark.parametrize(
        ("step", "left"),
        [("update_stored_schema", []), ("complete_load", ["_dlt_version", "events"])],
        ids=["empty_schema", "loaded_staging"],
    )
    def test_it_is_dropped_by_the_next_successful_sync(
        self, tmp_path: Path, step: str, left: list[str]
    ) -> None:
        root = project(tmp_path, "p", entry_of("dlt_native", "a"))
        original = getattr(DuckDbClient, step)

        def interrupted(client: Any, *args: Any, **kwargs: Any) -> Any:
            if step == "complete_load" or client.in_staging_dataset_mode:
                raise RuntimeError("interrupted")
            return original(client, *args, **kwargs)

        with patch.object(DuckDbClient, step, interrupted):
            summary = sync_all(root, [source_of("dlt_native", "a")], disposition="merge")
        assert summary["success_sources"] == []
        assert "raw_a_staging" in schemas(root)
        assert tables_by_schema(root).get("raw_a_staging", []) == left

        sync_a(root, disposition="merge")

        assert "raw_a_staging" not in schemas(root)
        assert ids_in(root, "raw_a") == ONE_TO_FIVE


class TestTheOtherConditionsStillHoldForMergeShapedSchemas:
    """A schema shaped like merge staging is still only dropped for a source that synced, and never
    when a configured source loads into it."""

    def test_a_source_that_did_not_sync_keeps_its_staging_schema(self, tmp_path: Path) -> None:
        root = project(tmp_path, "p", entry_of("dlt_native", "a"), entry_of("dlt_native", "b"))
        plant(root, "raw_b_staging", MERGE_STAGING)

        sync_a(root)

        assert "raw_b_staging" in schemas(root)

    def test_a_failed_source_keeps_its_staging_schema(self, tmp_path: Path) -> None:
        root = project(tmp_path, "p", entry_of("dlt_native", "a"), entry_of("dlt_native", "b"))
        plant(root, "raw_a_staging", MERGE_STAGING)

        with patch.object(
            dlt_runner.DltPipelineRunner, "_load_with_lock", side_effect=RuntimeError("no")
        ):
            summary = sync_all(root, [source_of("dlt_native", "a")])

        assert summary["success_sources"] == []
        assert "raw_a_staging" in schemas(root)

    def test_a_schema_a_configured_source_loads_into_is_kept(self, tmp_path: Path) -> None:
        root = project(
            tmp_path,
            "p",
            entry_of("dlt_native", "a", "custom"),
            entry_of("dlt_native", "a_staging", enabled=False),
        )
        plant(root, "raw_a_staging", MERGE_STAGING)

        summary = sync_all(root, [source_of("dlt_native", "a", "custom")])

        assert summary["success_sources"] == ["a"]
        assert "raw_a_staging" in schemas(root)

    def test_a_source_of_the_sync_missing_from_sources_yml_still_protects_its_schema(
        self, tmp_path: Path
    ) -> None:
        root = project(tmp_path, "p", entry_of("dlt_native", "a"))
        given = [source_of("dlt_native", "a_staging")]

        assert staging_schemas_to_drop(["raw_a_staging"], ["a"], root, []) == ["raw_a_staging"]
        assert staging_schemas_to_drop(["raw_a_staging"], ["a"], root, given) == []
