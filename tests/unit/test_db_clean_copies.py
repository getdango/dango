"""tests/unit/test_db_clean_copies.py

`dango db clean` saves a copy of every table before it drops it (A12): Dango cannot tell a removed
source's table from a full copy the user made under the same name, so nothing it drops is lost.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import duckdb
import pytest

from dango.ingestion.dlt_runner import DltPipelineRunner
from tests.factories.custom_dataset_projects import ids_in, warehouse
from tests.factories.dlt_state_projects import (
    db_clean,
    entry,
    isolate_home,
    named_source,
    project,
    write_sources,
)
from tests.factories.empty_guard_runs import sync
from tests.factories.ownership_runs import raw_tables

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _throwaway_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    isolate_home(monkeypatch, tmp_path / "home")


def removed_source(root: Path) -> None:
    """`b` synced (events 1..4) and removed: `raw_b` is left for `db clean`."""
    write_sources(root, entry("b"))
    result = sync(DltPipelineRunner(root), "native", "b", named_source("b", 4))
    assert result["status"] == "success", result
    write_sources(root)


def copies(root: Path) -> list[Path]:
    return sorted((root / ".dango" / "db-clean-copies").glob("*/*.parquet"))


def parquet_ids(path: Path) -> list[int]:
    con = duckdb.connect()
    try:
        return sorted(
            r[0] for r in con.execute("SELECT id FROM read_parquet(?)", [str(path)]).fetchall()
        )
    finally:
        con.close()


def test_every_dropped_table_has_a_copy_with_its_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = project(tmp_path, "p1")
    removed_source(root)
    dropped = raw_tables(root)["raw_b"]

    result = db_clean(root, monkeypatch)

    assert result.exit_code == 0, result.output
    assert raw_tables(root) == {}
    saved = {path.name for path in copies(root)}
    assert saved == {f"raw_b.{table}.parquet" for table in dropped}
    events = next(path for path in copies(root) if path.name == "raw_b.events.parquet")
    assert parquet_ids(events) == [1, 2, 3, 4]
    output = " ".join(result.output.split())
    assert ".dango/db-clean-copies/" in output


def test_a_copy_can_be_loaded_back_with_the_printed_statement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = project(tmp_path, "p1")
    removed_source(root)

    result = db_clean(root, monkeypatch)

    assert result.exit_code == 0, result.output
    output = " ".join(result.output.split())
    assert "read_parquet(" in output
    events = next(path for path in copies(root) if path.name == "raw_b.events.parquet")
    con = duckdb.connect(str(warehouse(root)))
    try:
        con.execute("CREATE SCHEMA IF NOT EXISTS raw_b")
        con.execute("CREATE TABLE raw_b.events AS SELECT * FROM read_parquet(?)", [str(events)])
    finally:
        con.close()
    assert ids_in(root, "raw_b") == [1, 2, 3, 4]


class _FailingCopy:
    """A write connection whose COPY of `target` raises; everything else is real."""

    def __init__(self, conn: Any, target: str) -> None:
        self._conn, self._target = conn, target

    def execute(self, query: str, *args: Any) -> Any:
        if query.startswith("COPY") and self._target in query:
            raise duckdb.IOException("No space left on device")
        return self._conn.execute(query, *args)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)


def test_a_table_that_cannot_be_copied_keeps_its_whole_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = project(tmp_path, "p1")
    removed_source(root)
    before = raw_tables(root)
    real = duckdb.connect

    def connect(path: Any, *args: Any, **kwargs: Any) -> Any:
        conn = real(path, *args, **kwargs)
        return conn if (args or kwargs or path == ":memory:") else _FailingCopy(conn, '"events"')

    with monkeypatch.context() as patched:
        patched.setattr(duckdb, "connect", connect)
        result = db_clean(root, patched)

    assert result.exit_code == 0, result.output
    assert raw_tables(root) == before
    output = " ".join(result.output.split())
    assert "a copy could not be saved first" in output
    assert "Nothing in raw_b was dropped." in output
    assert "Dropped" not in output
    assert copies(root) == []
