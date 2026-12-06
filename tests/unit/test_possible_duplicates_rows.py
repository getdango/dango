"""tests/unit/test_possible_duplicates_rows.py

Whether a resumed job's rows are already in its table, for root and child tables (read-only check).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import duckdb
import pytest

from tests.unit.test_possible_duplicates_jobs import job, pipeline

pytestmark = pytest.mark.unit

DS = "raw_x"
NEW = "200"  # the load id of the package dlt will resume


@pytest.fixture
def con() -> Any:
    connection = duckdb.connect()
    connection.execute(f"CREATE SCHEMA {DS}")
    connection.execute(f"CREATE TABLE {DS}.log (_dlt_id VARCHAR, _dlt_load_id VARCHAR)")
    connection.execute(f"CREATE TABLE {DS}.log__items (_dlt_id VARCHAR, _dlt_parent_id VARCHAR)")
    connection.execute(
        f"CREATE TABLE {DS}.log__items__tags (_dlt_id VARCHAR, _dlt_parent_id VARCHAR)"
    )
    # An earlier load: one root row, its child row and its grandchild row
    connection.execute(f"INSERT INTO {DS}.log VALUES ('r1', '100')")
    connection.execute(f"INSERT INTO {DS}.log__items VALUES ('i1', 'r1')")
    connection.execute(f"INSERT INTO {DS}.log__items__tags VALUES ('t1', 'i1')")
    yield connection
    connection.close()


def has_rows(con: Any, table: str, parents: list[str] | None = None) -> bool:
    from dango.ingestion.possible_duplicates import _has_rows_of

    return _has_rows_of(con, DS, table, {NEW}, parents or [])


def add(con: Any, table: str, *values: str) -> None:
    con.execute(f"INSERT INTO {DS}.{table} VALUES ({', '.join('?' for _ in values)})", values)


def test_root_table_with_rows_of_the_load(con: Any) -> None:
    assert not has_rows(con, "log")
    add(con, "log", "r2", NEW)
    assert has_rows(con, "log")


def test_missing_table_has_no_rows(con: Any) -> None:
    assert not has_rows(con, "never_loaded")
    assert not has_rows(con, "never_loaded__items", ["never_loaded"])


def test_child_rows_under_root_rows_of_the_load(con: Any) -> None:
    assert not has_rows(con, "log__items", ["log"]), "only rows of the earlier load"
    add(con, "log", "r2", NEW)
    assert not has_rows(con, "log__items", ["log"]), "the child job wrote nothing yet"
    add(con, "log__items", "i2", "r2")
    assert has_rows(con, "log__items", ["log"])


def test_child_rows_committed_before_their_root_rows(con: Any) -> None:
    # With parallel load workers the child job can commit before the root job
    add(con, "log__items", "i2", "r2")
    assert has_rows(con, "log__items", ["log"])


def test_child_rows_of_a_first_load_whose_root_table_is_not_there_yet(con: Any) -> None:
    con.execute(f"DROP TABLE {DS}.log")
    assert has_rows(con, "log__items", ["log"])


def test_grandchild_rows(con: Any) -> None:
    lineage = ["log__items", "log"]
    assert not has_rows(con, "log__items__tags", lineage)
    add(con, "log__items", "i2", "r2")  # child committed, root not yet
    assert not has_rows(con, "log__items__tags", lineage), "the grandchild job wrote nothing yet"
    add(con, "log__items__tags", "t2", "i2")
    assert has_rows(con, "log__items__tags", lineage)


def test_grandchild_rows_committed_before_their_parent_rows(con: Any) -> None:
    add(con, "log__items__tags", "t2", "i2")
    assert has_rows(con, "log__items__tags", ["log__items", "log"])


def test_grandchild_rows_of_a_first_load_whose_root_table_is_not_there_yet(con: Any) -> None:
    con.execute(f"DROP TABLE {DS}.log")
    add(con, "log__items", "i2", "r2")
    add(con, "log__items__tags", "t2", "i2")
    assert has_rows(con, "log__items__tags", ["log__items", "log"])


def test_table_that_cannot_be_read_counts_as_having_rows(con: Any) -> None:
    con.execute(f"CREATE TABLE {DS}.odd (_dlt_id VARCHAR)")  # no _dlt_load_id column
    assert has_rows(con, "odd")


def test_table_that_cannot_be_read_saves_the_warning(tmp_path: Path, con: Any) -> None:
    from dango.ingestion.possible_duplicates import check_before_load

    con.execute(f"CREATE TABLE {DS}.odd (_dlt_id VARCHAR)")
    resumed = pipeline({NEW: [job("odd")]})
    with pytest.MonkeyPatch.context() as mp:
        # The fake schema has no "odd" table: give it one, as an append table
        from dlt.common.schema.utils import new_table

        from tests.unit import test_possible_duplicates_jobs as jobs

        real = jobs.schema

        def with_odd() -> Any:
            s = real()
            s.update_table(new_table("odd", write_disposition="append"))
            return s

        mp.setattr(jobs, "schema", with_odd)
        check_before_load(tmp_path, "x", resumed, DS, lambda: _Unclosed(con))

    path = tmp_path / ".dango" / "state" / "possible_duplicates" / "x.json"
    assert json.loads(path.read_text(encoding="utf-8"))["tables"] == {"odd": [NEW]}


class _Unclosed:
    """The test's connection, kept open when the check closes it."""

    def __init__(self, con: Any) -> None:
        self._con = con

    def __getattr__(self, name: str) -> Any:
        return getattr(self._con, name)

    def close(self) -> None:
        pass
