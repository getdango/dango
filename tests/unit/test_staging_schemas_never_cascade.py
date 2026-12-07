"""tests/unit/test_staging_schemas_never_cascade.py

Neither staging cleanup drops a schema with CASCADE: only tables dlt recorded are dropped, and anything else in a staging schema, or depending on it, survives. Real dlt + DuckDB.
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
from dlt.destinations.job_client_impl import SqlJobClientBase

from dango.ingestion.dlt_runner import DltPipelineRunner
from dango.ingestion.staging_cleanup import (
    drop_merge_staging_schemas,
    drop_refresh_staging_schemas,
    staged_refresh_content_refusal,
)
from tests.factories.custom_dataset_projects import ids_in, tables_by_schema, warehouse
from tests.factories.dlt_state_projects import isolate_home, project
from tests.factories.full_refresh_runs import METHODS, entry_of, error_of, source_of, sync_all

pytestmark = pytest.mark.unit

MERGE = "raw_a_staging"
STAGING = "raw_a_fullrefresh_staging"
INTERNAL = "raw_a_fullrefresh_staging_staging"
# A table elsewhere whose ids come from a counter that lives in the staging schema
COUNTER = (
    "CREATE SEQUENCE {schema}.counter",
    "CREATE TABLE main.mine (n INTEGER DEFAULT nextval('{schema}.counter'), v INTEGER)",
    "INSERT INTO main.mine (v) VALUES (7)",
)


@pytest.fixture(autouse=True)
def _throwaway_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    isolate_home(monkeypatch, tmp_path / "home")


def upto(n: int) -> list[int]:
    return list(range(1, n + 1))


def execute(root: Path, *statements: str) -> list[Any]:
    con = duckdb.connect(str(warehouse(root)))
    try:
        return [con.execute(statement).fetchall() for statement in statements][-1]
    finally:
        con.close()


def interrupted_merge_load(root: Path, method: str) -> None:
    """A merge load that wrote its staging tables and stopped: the staging schema stays."""
    with patch.object(DuckDbClient, "complete_load", side_effect=RuntimeError("stopped")):
        summary = sync_all(root, [source_of(method, "a")], disposition="merge")
    assert summary["success_sources"] == []
    assert "events" in tables_by_schema(root)[MERGE]


def interrupted_refresh(root: Path, method: str) -> None:
    """A staged refresh stopped after its staging load: both staging schemas stay."""
    with (
        patch("dango.ingestion.dlt_runner.staged_source_state", side_effect=KeyboardInterrupt),
        pytest.raises(KeyboardInterrupt),
    ):
        sync_all(
            root, [source_of(method, "a")], rows={"a": 7}, full_refresh=True, disposition="merge"
        )
    assert "events" in tables_by_schema(root)[STAGING]
    assert "events" in tables_by_schema(root)[INTERNAL]


def counter_still_works(root: Path, schema: str) -> None:
    """The table elsewhere and its counter are as they were."""
    rows = execute(root, "INSERT INTO main.mine (v) VALUES (8)", "SELECT n, v FROM main.mine")
    assert sorted(rows) == [(1, 7), (2, 8)], schema


@contextmanager
def statements_run() -> Iterator[list[str]]:
    """Every statement either cleanup sends to the warehouse."""
    from dango.ingestion import dlt_runner

    connect = dlt_runner._connect_with_lock_retry
    seen: list[str] = []

    class _Recording:
        def __init__(self, connection: Any) -> None:
            self._connection = connection

        def execute(self, query: str, *args: Any) -> Any:
            seen.append(query)
            return self._connection.execute(query, *args)

        def close(self) -> None:
            self._connection.close()

    def _connect(path: Path, name: str, operation: str, **kwargs: Any) -> Any:
        connection = connect(path, name, operation, **kwargs)
        cleanup = operation in ("staging-cleanup", "fullrefresh-staging-cleanup")
        return _Recording(connection) if cleanup else connection

    with patch.object(dlt_runner, "_connect_with_lock_retry", _connect):
        yield seen


# `_dlt_version` holding no schema record that can be read
UNREADABLE = {
    "no_schema_column": "CREATE OR REPLACE TABLE {s}._dlt_version AS SELECT 1 AS version",
    "not_json": "UPDATE {s}._dlt_version SET schema = 'not a record'",
    "no_rows": "DELETE FROM {s}._dlt_version",
}


def schema_names(root: Path) -> set[str]:
    """Every schema of the warehouse, the empty ones included."""
    return {row[0] for row in execute(root, "SELECT schema_name FROM information_schema.schemata")}


@pytest.mark.parametrize("method", METHODS)
class TestTheEndOfSyncCleanup:
    def test_it_drops_dlts_own_staging_without_cascade(self, tmp_path: Path, method: str) -> None:
        root = project(tmp_path, "p", entry_of(method, "a"))
        source = source_of(method, "a")
        sync_all(root, [source], disposition="merge")

        with statements_run() as seen:
            sync_all(root, [source], rows={"a": 6}, disposition="merge")

        assert MERGE not in tables_by_schema(root)
        assert any(s.startswith("DROP TABLE") for s in seen)
        assert not [s for s in seen if "CASCADE" in s.upper()]

    @pytest.mark.parametrize(
        "statement",
        [
            "CREATE TABLE raw_a_staging.mine AS SELECT 1 AS id",
            "CREATE VIEW raw_a_staging.mine AS SELECT 1 AS id",
        ],
        ids=["table", "view"],
    )
    def test_your_table_beside_dlts_keeps_the_schema(
        self, tmp_path: Path, method: str, statement: str
    ) -> None:
        root = project(tmp_path, "p", entry_of(method, "a"))
        interrupted_merge_load(root, method)
        execute(root, statement)
        before = tables_by_schema(root)[MERGE]

        summary = sync_all(root, [source_of(method, "a")], disposition="merge")

        assert summary["failed_count"] == 0, summary["failed_sources"]
        assert ids_in(root, MERGE, "mine") == [1]
        assert tables_by_schema(root)[MERGE] == before  # left whole, so the next load still works
        sync_all(root, [source_of(method, "a")], rows={"a": 6}, disposition="merge")
        assert ids_in(root, "raw_a") == upto(6)
        assert ids_in(root, MERGE, "mine") == [1]

    def test_a_counter_used_elsewhere_survives(self, tmp_path: Path, method: str) -> None:
        root = project(tmp_path, "p", entry_of(method, "a"))
        interrupted_merge_load(root, method)
        execute(root, *(s.format(schema=MERGE) for s in COUNTER))

        summary = sync_all(root, [source_of(method, "a")], disposition="merge")

        assert summary["failed_count"] == 0, summary["failed_sources"]
        counter_still_works(root, MERGE)

    def test_a_record_dlt_stored_compressed_is_read(
        self, tmp_path: Path, method: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """dlt compresses a schema too long for the destination's text type."""
        root = project(tmp_path, "p", entry_of(method, "a"))
        original = SqlJobClientBase._update_schema_in_storage

        def compressed(client: Any, schema: Any) -> None:
            with patch.object(client.capabilities, "max_text_data_type_length", 1):
                original(client, schema)

        with patch.object(SqlJobClientBase, "_update_schema_in_storage", compressed):
            interrupted_merge_load(root, method)
        assert not execute(root, f'SELECT "schema" FROM {MERGE}._dlt_version')[0][0].startswith("{")
        execute(root, f"CREATE TABLE {MERGE}.mine AS SELECT 1 AS id")

        sync_all(root, [source_of(method, "a")], disposition="merge")
        assert ids_in(root, MERGE, "mine") == [1]  # told apart from dlt's tables
        execute(root, f"DROP TABLE {MERGE}.mine")
        sync_all(root, [source_of(method, "a")], disposition="merge")

        assert MERGE not in tables_by_schema(root)


def test_a_drop_that_is_refused_leaves_every_table_of_the_schema(tmp_path: Path) -> None:
    """The tables and the schema go together or not at all."""
    root = project(tmp_path, "p", entry_of("dlt_native", "a"))
    interrupted_merge_load(root, "dlt_native")
    execute(root, f"CREATE MACRO {MERGE}.double(x) AS x * 2")
    before = tables_by_schema(root)[MERGE]

    con = duckdb.connect(str(warehouse(root)))
    try:
        assert drop_merge_staging_schemas(con, [MERGE]) == []
    finally:
        con.close()

    assert tables_by_schema(root)[MERGE] == before


@pytest.mark.parametrize("record", list(UNREADABLE))
def test_a_schema_whose_record_cannot_be_read_is_kept(tmp_path: Path, record: str) -> None:
    root = project(tmp_path, "p", entry_of("dlt_native", "a"))
    interrupted_merge_load(root, "dlt_native")
    execute(root, UNREADABLE[record].format(s=MERGE))
    before = tables_by_schema(root)[MERGE]

    con = duckdb.connect(str(warehouse(root)))
    try:
        assert drop_merge_staging_schemas(con, [MERGE]) == []
    finally:
        con.close()

    assert tables_by_schema(root)[MERGE] == before


@pytest.mark.parametrize("method", METHODS)
class TestTheFullRefreshCleanup:
    def test_it_drops_dlts_own_staging_without_cascade(self, tmp_path: Path, method: str) -> None:
        root = project(tmp_path, "p", entry_of(method, "a"))
        source = source_of(method, "a")
        sync_all(root, [source], disposition="merge")
        interrupted_refresh(root, method)

        with statements_run() as seen:
            summary = sync_all(
                root, [source], rows={"a": 8}, full_refresh=True, disposition="merge"
            )

        assert summary["failed_count"] == 0, summary["failed_sources"]
        assert ids_in(root, "raw_a") == upto(8)
        assert not [s for s in tables_by_schema(root) if "fullrefresh" in s]
        assert not [s for s in seen if "CASCADE" in s.upper()]

    @pytest.mark.parametrize("schema", [STAGING, INTERNAL], ids=["staging", "staging_staging"])
    def test_your_table_beside_a_leftover_refuses_the_refresh(
        self, tmp_path: Path, method: str, schema: str
    ) -> None:
        root = project(tmp_path, "p", entry_of(method, "a"))
        source = source_of(method, "a")
        sync_all(root, [source], disposition="merge")
        interrupted_refresh(root, method)
        execute(root, f"CREATE TABLE {schema}.mine AS SELECT 1 AS id")
        before = tables_by_schema(root)

        summary = sync_all(root, [source], rows={"a": 8}, full_refresh=True, disposition="merge")

        message = error_of(summary, "a")
        assert "was not fully refreshed" in message and "(mine)" in message
        assert tables_by_schema(root) == before
        assert ids_in(root, schema, "mine") == [1]

    def test_your_table_made_while_the_refresh_runs_survives(
        self, tmp_path: Path, method: str
    ) -> None:
        root = project(tmp_path, "p", entry_of(method, "a"))
        source = source_of(method, "a")
        sync_all(root, [source], disposition="merge")
        adopt = DltPipelineRunner._adopt_staged_cursor

        def add_a_table(*args: Any) -> None:
            execute(root, f"CREATE TABLE {STAGING}.mine AS SELECT 1 AS id")
            adopt(*args)

        with patch.object(DltPipelineRunner, "_adopt_staged_cursor", add_a_table):
            summary = sync_all(
                root, [source], rows={"a": 8}, full_refresh=True, disposition="merge"
            )

        assert summary["failed_count"] == 0, summary["failed_sources"]
        assert tables_by_schema(root)[STAGING] == ["mine"]
        assert ids_in(root, STAGING, "mine") == [1]

    def test_a_counter_used_elsewhere_survives_and_no_stale_row_returns(
        self, tmp_path: Path, method: str
    ) -> None:
        root = project(tmp_path, "p", entry_of(method, "a"))
        source = source_of(method, "a")
        sync_all(root, [source], disposition="merge")
        interrupted_refresh(root, method)
        execute(
            root,
            f"INSERT INTO {STAGING}.events SELECT * REPLACE (999 AS id, 'x' AS _dlt_id) "
            f"FROM {STAGING}.events LIMIT 1",
        )
        execute(root, *(s.format(schema=STAGING) for s in COUNTER))

        summary = sync_all(root, [source], rows={"a": 8}, full_refresh=True, disposition="merge")

        assert summary["failed_count"] == 0, summary["failed_sources"]
        assert ids_in(root, "raw_a") == upto(8)
        assert tables_by_schema(root).get(STAGING, []) == []
        counter_still_works(root, STAGING)

    @pytest.mark.parametrize("record", list(UNREADABLE))
    def test_a_leftover_whose_record_cannot_be_read_refuses_the_refresh(
        self, tmp_path: Path, method: str, record: str
    ) -> None:
        root = project(tmp_path, "p", entry_of(method, "a"))
        source = source_of(method, "a")
        sync_all(root, [source], disposition="merge")
        interrupted_refresh(root, method)
        execute(root, UNREADABLE[record].format(s=STAGING))
        before = tables_by_schema(root)

        summary = sync_all(root, [source], rows={"a": 8}, full_refresh=True, disposition="merge")

        message = error_of(summary, "a")
        assert "was not fully refreshed" in message and "events" in message
        assert tables_by_schema(root) == before


@pytest.mark.parametrize("method", METHODS)
def test_a_cleanup_that_stops_partway_leaves_a_schema_the_next_refresh_can_clear(
    tmp_path: Path, method: str
) -> None:
    """`_dlt_version` goes last: while it stays, what is left is still known to be dlt's."""
    root = project(tmp_path, "p", entry_of(method, "a"))
    source = source_of(method, "a")
    sync_all(root, [source], disposition="merge")
    interrupted_refresh(root, method)
    assert len(tables_by_schema(root)[STAGING]) >= 3  # _dlt_version and two more

    class _Fails:
        """A connection whose second table drop fails."""

        def __init__(self, connection: Any) -> None:
            self.connection, self.drops = connection, 0

        def execute(self, query: str, *args: Any) -> Any:
            if query.startswith("DROP TABLE"):
                self.drops += 1
                if self.drops == 2:
                    raise duckdb.IOException("disk full")
            return self.connection.execute(query, *args)

    con = duckdb.connect(str(warehouse(root)))
    try:
        with pytest.raises(duckdb.IOException):
            drop_refresh_staging_schemas(_Fails(con), [STAGING])
        left = con.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = ?", [STAGING]
        ).fetchall()
        assert "_dlt_version" in {name for (name,) in left}
        assert staged_refresh_content_refusal(con, "a", [STAGING]) is None
    finally:
        con.close()

    summary = sync_all(root, [source], rows={"a": 8}, full_refresh=True, disposition="merge")

    assert summary["failed_count"] == 0, summary["failed_sources"]
    assert ids_in(root, "raw_a") == upto(8)
    assert tables_by_schema(root).get(STAGING, []) == []


@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize(
    "disposition,full_refresh,dropped",
    [
        ("merge", True, True),
        ("append", True, True),
        ("merge", False, False),
        ("replace", True, False),
    ],
    ids=["merge-refresh", "append-refresh", "plain-sync", "replace-refresh"],
)
def test_only_a_staged_full_refresh_drops_the_refresh_staging_schemas(
    tmp_path: Path, method: str, disposition: str, full_refresh: bool, dropped: bool
) -> None:
    root = project(tmp_path, "p", entry_of(method, "a"))
    source = source_of(method, "a")
    sync_all(root, [source], disposition=disposition)
    execute(root, f"CREATE SCHEMA {STAGING}", f"CREATE SCHEMA {INTERNAL}")

    summary = sync_all(
        root, [source], rows={"a": 6}, full_refresh=full_refresh, disposition=disposition
    )

    assert summary["failed_count"] == 0, summary["failed_sources"]
    assert schema_names(root) & {STAGING, INTERNAL} == (set() if dropped else {STAGING, INTERNAL})
