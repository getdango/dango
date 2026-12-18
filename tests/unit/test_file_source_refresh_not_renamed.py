"""tests/unit/test_file_source_refresh_not_renamed.py

A csv / local_files --full-refresh of a table with indexes or keys on it (real DuckDB).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import duckdb
import pytest

from dango.ingestion import dlt_runner
from dango.ingestion.dlt_runner import DltPipelineRunner
from tests.factories.partial_file_source import (
    NAME,
    SCHEMA,
    bump_mtime,
    make_source,
    run_method,
    write_good,
)

pytestmark = pytest.mark.unit

LIVE = f"{SCHEMA}.{NAME}"
ORIGINAL = [1, 2, 3, 4]


@pytest.fixture(params=["csv", "local_files"])
def kind(request) -> str:
    return request.param


@pytest.fixture
def uploads(tmp_path: Path) -> Path:
    directory = tmp_path / "uploads"
    directory.mkdir()
    return directory


@pytest.fixture
def runner(tmp_path: Path) -> DltPipelineRunner:
    return DltPipelineRunner(tmp_path)


def _sql(runner: DltPipelineRunner, *statements: str) -> list[tuple]:
    """Run *statements* in turn and return the rows of the last one."""
    conn = duckdb.connect(str(runner.duckdb_path))
    try:
        rows: list[tuple] = []
        for statement in statements:
            rows = conn.execute(statement).fetchall()
        return rows
    finally:
        conn.close()


def _ids(runner: DltPipelineRunner, table: str = LIVE) -> list[int]:
    return [r[0] for r in _sql(runner, f"SELECT id FROM {table} ORDER BY id")]


def _tables(runner: DltPipelineRunner) -> list[str]:
    rows = _sql(
        runner,
        f"SELECT table_name FROM information_schema.tables WHERE table_schema = '{SCHEMA}' "
        "ORDER BY 1",
    )
    return [r[0] for r in rows]


def _metadata(runner: DltPipelineRunner) -> list[tuple]:
    return _sql(runner, "SELECT * FROM _dango_file_metadata ORDER BY file_path")


def _seed(kind: str, uploads: Path, runner: DltPipelineRunner):
    write_good(uploads / "a.csv", ["1,a", "2,a"])
    write_good(uploads / "b.csv", ["3,b", "4,b"])
    src = make_source(kind, uploads)
    assert run_method(runner, src)["status"] == "success"
    assert _ids(runner) == ORIGINAL
    return src


def _full(runner: DltPipelineRunner, src, allow: bool) -> dict[str, Any]:
    return run_method(runner, src, full_refresh=True, allow_empty_replace=allow)


def _header_only(uploads: Path) -> None:
    write_good(uploads / "a.csv", [])
    write_good(uploads / "b.csv", [])


def _columns_differ(uploads: Path) -> None:
    (uploads / "b.csv").write_text("id,other\n3,x\n", encoding="utf-8")


def _change_b(uploads: Path) -> None:
    write_good(uploads / "b.csv", ["3,b", "4,b", "5,b"])
    bump_mtime(uploads / "b.csv")


def _no_files(uploads: Path) -> None:
    (uploads / "a.csv").unlink()
    (uploads / "b.csv").unlink()


def _indexes(runner: DltPipelineRunner) -> list[str]:
    rows = _sql(
        runner,
        f"SELECT index_name FROM duckdb_indexes() WHERE schema_name = '{SCHEMA}' "
        f"AND table_name = '{NAME}' ORDER BY 1",
    )
    return [r[0] for r in rows]


def _assert_not_replaced(result: dict[str, Any], runner: DltPipelineRunner, before) -> None:
    assert result["status"] == "failed"
    assert result["rows_loaded"] == 0
    assert f"the new table could not replace {LIVE}" in result["error"]
    assert "the previous data was not changed" in result["error"]
    assert _ids(runner) == ORIGINAL
    assert NAME in _tables(runner)
    assert not any("pre_refresh_backup" in t for t in _tables(runner))
    assert _metadata(runner) == before


@pytest.mark.parametrize("allow", [False, True])
@pytest.mark.parametrize("change", [_header_only, _columns_differ, _no_files])
def test_an_index_does_not_change_what_the_refresh_does(kind, uploads, runner, change, allow):
    src = _seed(kind, uploads, runner)
    _sql(runner, f"CREATE INDEX by_id ON {LIVE}(id)")
    before = _metadata(runner)
    change(uploads)

    result = _full(runner, src, allow=allow)

    assert _indexes(runner) == ["by_id"]
    assert not any("pre_refresh_backup" in t for t in _tables(runner))
    if change is _header_only and allow:
        # the empty result that was asked for
        assert result["status"] == "success"
        assert _ids(runner) == []
    else:
        assert result["status"] in ("failed", "error")
        assert _ids(runner) == ORIGINAL
        assert _metadata(runner) == before


def test_the_indexes_on_the_table_are_kept(kind, uploads, runner):
    src = _seed(kind, uploads, runner)
    _sql(
        runner,
        f"CREATE INDEX by_id ON {LIVE}(id)",
        f'CREATE UNIQUE INDEX "My Item Index" ON {LIVE}(id, item)',
    )

    result = _full(runner, src, allow=False)

    assert result["status"] == "success"
    assert _ids(runner) == ORIGINAL
    assert _indexes(runner) == ["My Item Index", "by_id"]
    assert _tables(runner) == [NAME]


def test_the_statements_for_a_foreign_key_keep_the_rows_and_clear_the_way(kind, uploads, runner):
    src = _seed(kind, uploads, runner)
    _sql(
        runner,
        f"ALTER TABLE {LIVE} ADD PRIMARY KEY (id)",
        f"CREATE TABLE {SCHEMA}.notes (id BIGINT REFERENCES {LIVE}(id))",
        f"INSERT INTO {SCHEMA}.notes VALUES (1)",
    )
    before = _metadata(runner)

    result = _full(runner, src, allow=False)

    _assert_not_replaced(result, runner, before)
    assert f"{SCHEMA}.notes has a foreign key" in result["error"]
    copy = re.search(r'CREATE TABLE "[^"]+"\."[^"]+" AS FROM "[^"]+"\."[^"]+"', result["error"])
    drop = re.search(r'DROP TABLE "[^"]+"\."[^"]+"', result["error"])
    back = re.search(r'ALTER TABLE "[^"]+"\."[^"]+" RENAME TO "[^"]+"', result["error"])
    assert copy and drop and back, result["error"]
    _sql(runner, copy.group(0), drop.group(0), back.group(0))
    assert _full(runner, src, allow=False)["status"] == "success"
    assert _ids(runner, f"{SCHEMA}.notes") == [1]


def test_a_key_on_the_table_itself_does_not_block(kind, uploads, runner):
    src = _seed(kind, uploads, runner)
    _sql(
        runner,
        f"CREATE TABLE {SCHEMA}.copy AS FROM {LIVE}",
        f"DROP TABLE {LIVE}",
        f"CREATE TABLE {LIVE} (id BIGINT PRIMARY KEY, item VARCHAR, "
        f"_dango_filename VARCHAR, parent BIGINT REFERENCES {LIVE}(id))",
        f"INSERT INTO {LIVE} (id, item, _dango_filename) "
        f"SELECT id, item, _dango_filename FROM {SCHEMA}.copy",
        f"CREATE INDEX by_item ON {LIVE}(item)",
    )

    result = _full(runner, src, allow=False)

    # the new table is built from the files, as before: keys made by hand are not carried over
    assert result["status"] == "success"
    assert _ids(runner) == ORIGINAL
    assert _indexes(runner) == ["by_item"]


@pytest.mark.parametrize("lookup_fails", [False, True])
def test_a_swap_that_fails_for_another_reason_says_what_duckdb_said(
    kind, uploads, runner, monkeypatch, lookup_fails
):
    src = _seed(kind, uploads, runner)
    before = _metadata(runner)
    real_connect = dlt_runner._connect_with_lock_retry

    class NoRename:
        def __init__(self, conn):
            self.conn = conn

        def execute(self, sql, *args):
            if " RENAME TO " in sql:
                raise duckdb.IOException("disk is full")
            if lookup_fails and "duckdb_constraints" in sql:
                raise duckdb.IOException("cannot list")
            return self.conn.execute(sql, *args)

        def close(self):
            self.conn.close()

    def connect(duckdb_path, source_name, operation, project_root=None):
        conn = real_connect(duckdb_path, source_name, operation, project_root)
        return NoRename(conn) if operation.endswith("full-refresh-swap") else conn

    monkeypatch.setattr(dlt_runner, "_connect_with_lock_retry", connect)

    _change_b(uploads)
    result = _full(runner, src, allow=False)

    _assert_not_replaced(result, runner, before)
    assert "IOException" in result["error"]
    assert "disk is full" not in result["error"]  # DuckDB's own text can quote row values
    assert "DROP" not in result["error"]
