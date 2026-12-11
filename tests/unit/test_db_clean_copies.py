"""tests/unit/test_db_clean_copies.py

`dango db clean` saves a copy of every table before it drops it (A12): Dango cannot tell a removed
source's table from a full copy the user made under the same name, so nothing it drops is lost.
The copy must hold every value exactly (any DuckDB type), and the statement `db clean` prints must
load it back as it was.
"""

from __future__ import annotations

import re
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

# column type -> a value Parquet would not keep exactly (or could not load back)
LOSSY_IN_PARQUET = {
    "h": ("HUGEINT", "170141183460469231731687303715884105727::HUGEINT"),
    "uh": ("UHUGEINT", "340282366920938463463374607431768211455::UHUGEINT"),
    "iv": ("INTERVAL", "INTERVAL '1 month 2 days 03:00:00.000123'"),
    "tz": ("TIMETZ", "'12:34:56+05:30'::TIMETZ"),
    "un": ("UNION(i INTEGER, s VARCHAR)", "union_value(s := 'x')"),
    "en": ("ENUM('x', 'y')", "'y'"),
    "arr": ("INTEGER[3]", "[1, 2, 3]"),
}


@pytest.fixture(autouse=True)
def _throwaway_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    isolate_home(monkeypatch, tmp_path / "home")


def removed_source(root: Path) -> None:
    """`b` synced (events 1..4) and removed: `raw_b` is left for `db clean`."""
    write_sources(root, entry("b"))
    result = sync(DltPipelineRunner(root), "native", "b", named_source("b", 4))
    assert result["status"] == "success", result
    write_sources(root)


def copy_files(root: Path) -> list[Path]:
    return sorted((root / ".dango" / "db-clean-copies").glob("*/*.duckdb"))


def copied_tables(root: Path) -> set[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    for path in copy_files(root):
        con = duckdb.connect(str(path), read_only=True)
        try:
            found |= set(
                con.execute("SELECT schema_name, table_name FROM duckdb_tables()").fetchall()
            )
        finally:
            con.close()
    return found


def values(con: Any, schema: str, table: str) -> list[tuple[Any, ...]]:
    return con.execute(f'SELECT typeof(c), c::VARCHAR FROM "{schema}"."{table}"').fetchall()


def printed_statement(output: str) -> str:
    """The load-back SQL `db clean` printed (between `run on data/warehouse.duckdb:` and `Delete`)."""
    flat = " ".join(output.split())
    match = re.search(r"run on data/warehouse\.duckdb: (.*?) Delete the folder", flat)
    assert match, output
    return match.group(1)


def test_every_dropped_table_has_a_copy_with_its_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = project(tmp_path, "p1")
    removed_source(root)
    dropped = raw_tables(root)["raw_b"]

    result = db_clean(root, monkeypatch)

    assert result.exit_code == 0, result.output
    assert raw_tables(root) == {}
    assert copied_tables(root) == {("raw_b", table) for table in dropped}
    (path,) = copy_files(root)
    con = duckdb.connect(str(path), read_only=True)
    try:
        ids = sorted(r[0] for r in con.execute("SELECT id FROM raw_b.events").fetchall())
    finally:
        con.close()
    assert ids == [1, 2, 3, 4]
    assert ".dango/db-clean-copies/" in " ".join(result.output.split())


def test_the_printed_statement_loads_a_copy_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = project(tmp_path, "p1")
    removed_source(root)

    result = db_clean(root, monkeypatch)

    assert result.exit_code == 0, result.output
    statement = printed_statement(result.output)
    con = duckdb.connect(str(warehouse(root)))
    try:
        con.execute(statement)
    finally:
        con.close()
    assert ids_in(root, "raw_b") == [1, 2, 3, 4]


def test_every_column_type_is_kept_exactly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A user's table in a removed source's schema, of types Parquet changes, comes back the same."""
    root = project(tmp_path, "p1")
    removed_source(root)
    con = duckdb.connect(str(warehouse(root)))
    try:
        for table, (kind, value) in LOSSY_IN_PARQUET.items():
            con.execute(f'CREATE TABLE raw_b."{table}" (c {kind})')
            con.execute(f'INSERT INTO raw_b."{table}" VALUES ({value})')
        before = {table: values(con, "raw_b", table) for table in LOSSY_IN_PARQUET}
    finally:
        con.close()

    result = db_clean(root, monkeypatch)

    assert result.exit_code == 0, result.output
    con = duckdb.connect(str(warehouse(root)))
    try:
        kept = {
            t
            for (t,) in con.execute(
                "SELECT table_name FROM duckdb_tables() WHERE schema_name = 'raw_b'"
            ).fetchall()
        }
        (path,) = copy_files(root)
        literal = str(path).replace("'", "''")
        con.execute(f"ATTACH '{literal}' AS saved (READ_ONLY)")
        for table in LOSSY_IN_PARQUET:
            if table in kept:  # not dropped: unchanged in place
                assert values(con, "raw_b", table) == before[table], table
                continue
            con.execute(f'CREATE TABLE raw_b."{table}" AS SELECT * FROM saved.raw_b."{table}"')
            assert values(con, "raw_b", table) == before[table], table
    finally:
        con.close()


class _FailingCopy:
    """A write connection whose copy of `target` raises; everything else is real."""

    def __init__(self, conn: Any, target: str) -> None:
        self._conn, self._target = conn, target

    def execute(self, query: str, *args: Any) -> Any:
        if query.startswith("CREATE TABLE") and self._target in query:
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
        if args or kwargs or path == ":memory:" or not str(path).endswith("warehouse.duckdb"):
            return conn
        return _FailingCopy(conn, '"events"')

    with monkeypatch.context() as patched:
        patched.setattr(duckdb, "connect", connect)
        result = db_clean(root, patched)

    assert result.exit_code == 0, result.output
    assert raw_tables(root) == before
    output = " ".join(result.output.split())
    assert "a copy could not be saved first" in output
    assert "Nothing in raw_b was dropped." in output
    assert "Dropped" not in output
    assert copy_files(root) == []
