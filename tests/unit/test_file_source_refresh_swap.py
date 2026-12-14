"""tests/unit/test_file_source_refresh_swap.py

A csv / local_files --full-refresh builds the new table apart and swaps it in at once (real DuckDB).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import duckdb
import pytest

from dango.ingestion import file_refresh
from dango.ingestion.csv_loader import CSVLoader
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
    runner.duckdb_path.parent.mkdir(parents=True, exist_ok=True)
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
        "SELECT table_name FROM information_schema.tables "
        f"WHERE lower(table_schema) = '{SCHEMA}' ORDER BY 1",
    )
    return [r[0] for r in rows]


def _metadata(runner: DltPipelineRunner) -> list[tuple]:
    return _sql(
        runner,
        "SELECT source_name, file_path, rows_loaded, status, file_mtime "
        "FROM _dango_file_metadata ORDER BY source_name, file_path",
    )


def _indexes(runner: DltPipelineRunner) -> list[str]:
    rows = _sql(
        runner,
        "SELECT index_name FROM duckdb_indexes() "
        f"WHERE lower(schema_name) = '{SCHEMA}' AND lower(table_name) = '{NAME}' ORDER BY 1",
    )
    return [r[0] for r in rows]


def _seed(kind: str, uploads: Path, runner: DltPipelineRunner):
    write_good(uploads / "a.csv", ["1,a", "2,a"])
    write_good(uploads / "b.csv", ["3,b", "4,b"])
    src = make_source(kind, uploads)
    assert run_method(runner, src)["status"] == "success"
    assert _ids(runner) == ORIGINAL
    return src


def _full(runner: DltPipelineRunner, src, allow: bool = False) -> dict[str, Any]:
    return run_method(runner, src, full_refresh=True, allow_empty_replace=allow)


def _change_b(uploads: Path) -> None:
    write_good(uploads / "b.csv", ["3,b", "4,b", "5,b"])
    bump_mtime(uploads / "b.csv")


def _no_leftovers(runner: DltPipelineRunner) -> None:
    assert [t for t in _tables(runner) if t != NAME] == []
    assert {row[0] for row in _metadata(runner)} == {NAME}


def test_the_live_table_keeps_the_old_rows_until_the_new_table_is_swapped_in(
    kind, uploads, runner, monkeypatch
):
    src = _seed(kind, uploads, runner)
    _change_b(uploads)
    seen: list[list[int]] = []
    real_load = CSVLoader.load

    def load_then_look(self, *args, **kwargs):
        result = real_load(self, *args, **kwargs)
        seen.append(_ids(runner))  # what any other reader of the warehouse sees now
        return result

    monkeypatch.setattr(CSVLoader, "load", load_then_look)

    result = _full(runner, src)

    assert result["status"] == "success"
    assert seen == [ORIGINAL]
    assert _ids(runner) == [1, 2, 3, 4, 5]
    _no_leftovers(runner)


def test_an_index_on_the_table_is_kept(kind, uploads, runner):
    src = _seed(kind, uploads, runner)
    _sql(
        runner,
        f"CREATE INDEX by_id ON {LIVE}(id)",
        f'CREATE UNIQUE INDEX "My Item Index" ON {LIVE}(id, item)',
    )
    _change_b(uploads)

    result = _full(runner, src)

    assert result["status"] == "success", result.get("error")
    assert _ids(runner) == [1, 2, 3, 4, 5]
    assert _indexes(runner) == ["My Item Index", "by_id"]
    _no_leftovers(runner)


def test_a_unique_index_the_new_rows_break_refuses_and_changes_nothing(kind, uploads, runner):
    src = _seed(kind, uploads, runner)
    _sql(runner, f"CREATE UNIQUE INDEX one_per_id ON {LIVE}(id)")
    before = _metadata(runner)
    write_good(uploads / "b.csv", ["3,b", "3,again"])
    bump_mtime(uploads / "b.csv")

    result = _full(runner, src)

    assert result["status"] == "failed"
    assert result["rows_loaded"] == 0
    assert "break the unique index one_per_id" in result["error"]
    assert _ids(runner) == ORIGINAL
    assert _indexes(runner) == ["one_per_id"]
    assert _metadata(runner) == before
    _no_leftovers(runner)


def test_an_index_on_a_column_the_new_files_lack_refuses_without_calling_it_unique(
    kind, uploads, runner
):
    (uploads / "a.csv").write_text("id,item,extra\n1,a,x\n2,a,y\n", encoding="utf-8")
    (uploads / "b.csv").write_text("id,item,extra\n3,b,x\n4,b,y\n", encoding="utf-8")
    src = make_source(kind, uploads)
    assert run_method(runner, src)["status"] == "success"
    _sql(runner, f"CREATE INDEX by_extra ON {LIVE}(extra)")
    before = _metadata(runner)
    write_good(uploads / "a.csv", ["1,a", "2,a"])
    write_good(uploads / "b.csv", ["3,b", "4,b"])
    bump_mtime(uploads / "a.csv")
    bump_mtime(uploads / "b.csv")

    result = _full(runner, src)

    assert result["status"] == "failed"
    assert "index by_extra on it could not be created again" in result["error"]
    assert "unique" not in result["error"]
    assert _ids(runner) == ORIGINAL
    assert _indexes(runner) == ["by_extra"]
    assert _metadata(runner) == before
    _no_leftovers(runner)


def test_a_failed_index_never_shows_the_values_in_the_new_rows(kind, uploads, runner, capsys):
    secret = "SYNTH-SECRET-7Q"  # a made-up value: DuckDB quotes it in its own error text
    write_good(uploads / "a.csv", ["1,n10", "2,n20"])
    write_good(uploads / "b.csv", ["3,n30", "4,n40"])
    src = make_source(kind, uploads)
    assert run_method(runner, src)["status"] == "success"
    _sql(runner, f"CREATE INDEX by_number ON {LIVE}((CAST(substr(item, 2) AS INTEGER)))")
    before = _metadata(runner)
    write_good(uploads / "b.csv", ["3,n30", f"4,n{secret}"])
    bump_mtime(uploads / "b.csv")

    result = _full(runner, src)

    shown = capsys.readouterr().out + result["error"]
    assert result["status"] == "failed"
    assert "by_number" in result["error"]
    assert "DROP INDEX" in result["error"]
    assert secret not in shown
    assert _metadata(runner) == before
    assert _indexes(runner) == ["by_number"]
    _no_leftovers(runner)


def test_a_foreign_key_to_the_table_refuses_and_changes_nothing(kind, uploads, runner):
    src = _seed(kind, uploads, runner)
    _sql(
        runner,
        f"ALTER TABLE {LIVE} ADD PRIMARY KEY (id)",
        f"CREATE TABLE {SCHEMA}.notes (id BIGINT REFERENCES {LIVE}(id))",
        f"INSERT INTO {SCHEMA}.notes VALUES (1)",
    )
    before = _metadata(runner)
    _change_b(uploads)

    result = _full(runner, src)

    assert result["status"] == "failed"
    assert f"{SCHEMA}.notes has a foreign key" in result["error"]
    assert "renamed to a backup" not in result["error"]
    assert _ids(runner) == ORIGINAL
    assert _ids(runner, f"{SCHEMA}.notes") == [1]
    assert _metadata(runner) == before
    assert sorted(_tables(runner)) == sorted([NAME, "notes"])


def test_a_view_in_place_of_the_table_is_named_and_nothing_is_changed(kind, uploads, runner):
    """V3-5: the swap fails on a view named like the table; say so, change and drop nothing."""
    src = _seed(kind, uploads, runner)
    _sql(
        runner,
        f"CREATE TABLE {SCHEMA}.real_copy AS SELECT * FROM {LIVE}",
        f"DROP TABLE {LIVE}",
        f"CREATE VIEW {LIVE} AS SELECT * FROM {SCHEMA}.real_copy",
    )
    before = _metadata(runner)
    _change_b(uploads)

    result = _full(runner, src)

    assert result["status"] == "failed"
    assert f"A view named {LIVE} is in the way" in result["error"]
    assert "Nothing was changed" in result["error"]
    assert "Dango never drops it for you" in result["error"]
    assert "CatalogException" not in result["error"]
    assert _ids(runner) == ORIGINAL  # the view still reads
    assert _metadata(runner) == before
    assert sorted(_tables(runner)) == sorted([NAME, "real_copy"])


@pytest.mark.parametrize(
    "leftover", ["sales_pre_refresh_backup", "sales_second_pre_refresh_backup"]
)
def test_a_leftover_backup_table_does_not_block_and_is_not_touched(
    kind, uploads, runner, leftover, capsys
):
    src = _seed(kind, uploads, runner)
    _sql(runner, f"CREATE TABLE {SCHEMA}.{leftover} AS SELECT 99 AS id")
    _change_b(uploads)

    result = _full(runner, src)

    assert result["status"] == "success", result.get("error")
    assert _ids(runner) == [1, 2, 3, 4, 5]
    assert _ids(runner, f"{SCHEMA}.{leftover}") == [99]
    out = " ".join(capsys.readouterr().out.split())
    assert f'DROP TABLE "{SCHEMA}"."{leftover}"' in out


def test_a_table_named_like_a_build_that_this_project_did_not_make_is_not_touched(
    kind, uploads, runner
):
    src = _seed(kind, uploads, runner)
    stranger = f"{NAME}_build_0123abcd_pre_refresh_backup"
    _sql(runner, f"CREATE TABLE {SCHEMA}.{stranger} AS SELECT 7 AS id")
    _change_b(uploads)

    assert _full(runner, src)["status"] == "success"
    assert _full(runner, src)["status"] == "success"

    assert _ids(runner, f"{SCHEMA}.{stranger}") == [7]
    assert _ids(runner) == [1, 2, 3, 4, 5]


@pytest.mark.parametrize("allow", [False, True])
def test_a_refresh_that_fails_keeps_the_old_rows_when_the_schema_has_other_letter_case(
    kind, uploads, runner, allow
):
    _sql(runner, 'CREATE SCHEMA "Raw_Sales"')
    src = _seed(kind, uploads, runner)
    before = _metadata(runner)
    (uploads / "b.csv").write_text("id,other\n3,x\n", encoding="utf-8")  # other columns
    bump_mtime(uploads / "b.csv")

    result = _full(runner, src, allow=allow)

    assert result["status"] in ("failed", "error")
    assert _ids(runner) == ORIGINAL
    assert _metadata(runner) == before
    _no_leftovers(runner)


def test_a_refresh_works_when_the_schema_has_other_letter_case(kind, uploads, runner):
    _sql(runner, 'CREATE SCHEMA "Raw_Sales"')
    src = _seed(kind, uploads, runner)
    _change_b(uploads)

    result = _full(runner, src)

    assert result["status"] == "success", result.get("error")
    assert _ids(runner) == [1, 2, 3, 4, 5]
    _no_leftovers(runner)


@pytest.mark.parametrize("when", ["before", "after"])
def test_an_interrupt_at_the_swap_commit_leaves_one_whole_state(
    kind, uploads, runner, monkeypatch, capsys, when
):
    src = _seed(kind, uploads, runner)
    before = _metadata(runner)
    _change_b(uploads)
    real_connect = file_refresh._connect

    class StopAtCommit:
        def __init__(self, conn):
            self.conn = conn

        def execute(self, sql, *args):
            if sql.strip().upper() != "COMMIT":
                return self.conn.execute(sql, *args)
            if when == "after":
                self.conn.execute(sql, *args)
            raise KeyboardInterrupt

        def __getattr__(self, name):
            return getattr(self.conn, name)

    def connect(duckdb_path, source_name, operation):
        conn = real_connect(duckdb_path, source_name, operation)
        return StopAtCommit(conn) if operation.endswith("full-refresh-swap") else conn

    monkeypatch.setattr(file_refresh, "_connect", connect)

    result = _full(runner, src)

    assert result["status"] == "interrupted"
    if when == "before":
        assert _ids(runner) == ORIGINAL
        assert _metadata(runner) == before
    shown = capsys.readouterr().out
    if when == "before":
        assert "The previous data was not changed" in shown
        assert "already been applied" not in shown
    else:
        assert _ids(runner) == [1, 2, 3, 4, 5]
        assert [row[2] for row in _metadata(runner)] == [2, 3]
        assert "The full refresh had already been applied" in shown
        assert "The previous data was not changed" not in shown
    _no_leftovers(runner)


def test_a_failed_refresh_of_an_empty_table_leaves_the_table_and_its_records(kind, uploads, runner):
    src = _seed(kind, uploads, runner)
    _sql(runner, f"DELETE FROM {LIVE}")
    before = _metadata(runner)
    (uploads / "a.csv").unlink()
    (uploads / "b.csv").unlink()

    result = _full(runner, src)

    assert result["status"] == "error"
    assert "No files found to load" in result["error"]
    assert _ids(runner) == []
    assert _tables(runner) == [NAME]
    assert _metadata(runner) == before


def test_an_edited_build_record_never_drops_a_table_that_is_not_a_build(kind, uploads, runner):
    src = _seed(kind, uploads, runner)
    _sql(runner, f"CREATE TABLE {SCHEMA}.notes AS SELECT 5 AS id")
    record = runner.project_root / ".dango" / "state" / "refresh_builds" / f"{NAME}.json"
    record.parent.mkdir(parents=True)
    record.write_text(json.dumps({"builds": ["notes", NAME, "sales_build_xyz"]}), encoding="utf-8")
    _change_b(uploads)

    assert _full(runner, src)["status"] == "success"

    assert _ids(runner, f"{SCHEMA}.notes") == [5]
    assert _ids(runner) == [1, 2, 3, 4, 5]
