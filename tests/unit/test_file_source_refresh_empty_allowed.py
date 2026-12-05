"""tests/unit/test_file_source_refresh_empty_allowed.py

A csv / local_files --full-refresh drops old rows only for what it really loaded (real DuckDB).
"""

from __future__ import annotations

import re
import shutil
from pathlib import Path
from typing import Any

import duckdb
import pytest

from dango.ingestion import dlt_runner
from dango.ingestion.csv_loader import CSVLoader
from dango.ingestion.dlt_runner import EMPTY_REPLACE_PROTECTION_ERROR_TYPE, DltPipelineRunner
from tests.factories.partial_file_source import (
    NAME,
    SCHEMA,
    make_source,
    run_method,
    write_good,
    write_latin1,
)

pytestmark = pytest.mark.unit

LIVE = f"{SCHEMA}.{NAME}"
BACKUP = f"{NAME}_pre_refresh_backup"
SECOND = f"{NAME}_second_pre_refresh_backup"
ORIGINAL = [1, 2, 3, 4]
FLAG = "--allow-empty-replace"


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


def _only_an_unreadable_file(uploads: Path) -> None:
    (uploads / "b.csv").unlink()
    write_latin1(uploads / "a.csv")


def _one_unreadable_file(uploads: Path) -> None:
    write_latin1(uploads / "b.csv")


def _columns_differ(uploads: Path) -> None:
    (uploads / "b.csv").write_text("id,other\n3,x\n", encoding="utf-8")


def _types_differ(uploads: Path) -> None:
    write_good(uploads / "b.csv", ["zz,x"])


def _no_files(uploads: Path) -> None:
    (uploads / "a.csv").unlink()
    (uploads / "b.csv").unlink()


def _no_directory(uploads: Path) -> None:
    shutil.rmtree(uploads)


def _header_only(uploads: Path) -> None:
    write_good(uploads / "a.csv", [])
    write_good(uploads / "b.csv", [])


def _header_only_and_unreadable(uploads: Path) -> None:
    write_good(uploads / "a.csv", [])
    write_latin1(uploads / "b.csv")


# --- --allow-empty-replace: only a result that was really read may replace the rows ---------


@pytest.mark.parametrize(
    "change",
    [
        _one_unreadable_file,
        _columns_differ,
        _types_differ,
        _no_files,
        _header_only_and_unreadable,
    ],
)
def test_allowed_empty_does_not_cover_what_did_not_load(kind, uploads, runner, change):
    src = _seed(kind, uploads, runner)
    before = _metadata(runner)
    change(uploads)

    result = _full(runner, src, allow=True)

    assert result["status"] == "failed"
    assert result["rows_loaded"] == 0
    assert _ids(runner) == ORIGINAL
    assert _tables(runner) == [NAME]
    assert _metadata(runner) == before


@pytest.mark.parametrize("change", [_only_an_unreadable_file, _no_directory])
def test_allowed_empty_restores_when_the_load_raises(kind, uploads, runner, change):
    src = _seed(kind, uploads, runner)
    change(uploads)

    with pytest.raises((duckdb.Error, FileNotFoundError)):
        _full(runner, src, allow=True)

    assert _ids(runner) == ORIGINAL
    assert _tables(runner) == [NAME]


def test_allowed_empty_restores_after_an_interrupt(kind, uploads, runner, monkeypatch):
    src = _seed(kind, uploads, runner)

    def interrupted(self, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(CSVLoader, "load", interrupted)

    assert _full(runner, src, allow=True)["status"] == "interrupted"
    assert _ids(runner) == ORIGINAL
    assert _tables(runner) == [NAME]


def test_the_saved_allow_policy_does_not_skip_the_backup(kind, uploads, runner):
    src = _seed(kind, uploads, runner)
    src.empty_sync_policy = "allow"
    _types_differ(uploads)

    assert runner.run_source(src, full_refresh=True)["status"] == "failed"
    assert _ids(runner) == ORIGINAL


def test_allowed_empty_with_no_files_says_how_to_remove_the_rows(kind, uploads, runner):
    src = _seed(kind, uploads, runner)
    _no_files(uploads)

    result = _full(runner, src, allow=True)

    assert "No source files were found" in result["error"]
    assert f"dango sync {NAME} {FLAG}` without --full-refresh" in result["error"]
    assert result["error_type"] == EMPTY_REPLACE_PROTECTION_ERROR_TYPE
    # the route it names does empty the table
    assert run_method(runner, src, allow_empty_replace=True)["status"] == "success"
    assert _ids(runner) == []


@pytest.mark.parametrize("allow", [False, True])
@pytest.mark.parametrize("new_empty_file", [False, True])
def test_files_that_were_not_read_again_are_not_an_empty_result(
    kind, uploads, runner, monkeypatch, new_empty_file, allow
):
    """The file records could not be cleared, so the old files count as already loaded."""
    src = _seed(kind, uploads, runner)
    if new_empty_file:
        write_good(uploads / "c.csv", [])
    real_connect = dlt_runner._connect_with_lock_retry

    class KeepsRecords:
        def __init__(self, conn):
            self.conn = conn

        def execute(self, sql, *args):
            if sql.startswith("DELETE FROM _dango_file_metadata"):
                raise duckdb.IOException("cannot delete")
            return self.conn.execute(sql, *args)

        def close(self):
            self.conn.close()

    def connect(duckdb_path, source_name, operation, project_root=None):
        conn = real_connect(duckdb_path, source_name, operation, project_root)
        return KeepsRecords(conn) if operation.endswith("full-refresh-drop") else conn

    monkeypatch.setattr(dlt_runner, "_connect_with_lock_retry", connect)

    result = _full(runner, src, allow=allow)

    assert result["status"] == "failed"
    assert FLAG not in result["error"]
    assert _ids(runner) == ORIGINAL
    assert _tables(runner) == [NAME]


def test_allowed_empty_applies_when_the_files_were_read_and_are_empty(kind, uploads, runner):
    src = _seed(kind, uploads, runner)
    _header_only(uploads)

    result = _full(runner, src, allow=True)

    assert result["status"] == "success"
    assert result["rows_loaded"] == 0
    assert "error" not in result
    assert _ids(runner) == []
    assert _tables(runner) == [NAME]


def test_the_requested_empty_result_is_recorded_as_a_success(kind, uploads, runner):
    src = _seed(kind, uploads, runner)
    _header_only(uploads)

    assert runner.run_source(src, full_refresh=True, allow_empty_replace=True)["status"] == (
        "success"
    )
    assert _ids(runner) == []


# --- a backup name that is already taken, and a table that cannot be moved aside ------------


def test_a_leftover_backup_and_the_current_rows_are_both_kept(kind, uploads, runner):
    src = _seed(kind, uploads, runner)
    _sql(runner, f"CREATE TABLE {SCHEMA}.{BACKUP} AS SELECT 77 AS id")
    _one_unreadable_file(uploads)

    assert _full(runner, src, allow=True)["status"] == "failed"

    assert _ids(runner) == ORIGINAL
    assert _ids(runner, f"{SCHEMA}.{BACKUP}") == [77]
    assert _tables(runner) == [NAME, BACKUP]


def test_an_empty_result_restores_the_current_rows_not_the_leftover(kind, uploads, runner):
    src = _seed(kind, uploads, runner)
    _sql(runner, f"CREATE TABLE {SCHEMA}.{BACKUP} AS SELECT 77 AS id")
    _no_files(uploads)

    assert _full(runner, src, allow=True)["status"] == "failed"

    assert _ids(runner) == ORIGINAL
    assert _ids(runner, f"{SCHEMA}.{BACKUP}") == [77]
    assert _tables(runner) == [NAME, BACKUP]


def test_both_backup_names_taken_refuses_and_touches_nothing(kind, uploads, runner):
    src = _seed(kind, uploads, runner)
    _sql(
        runner,
        f"CREATE TABLE {SCHEMA}.{BACKUP} AS SELECT 77 AS id",
        f"CREATE TABLE {SCHEMA}.{SECOND} AS SELECT 88 AS id",
    )
    before = _metadata(runner)

    result = _full(runner, src, allow=True)

    assert result["status"] == "failed"
    assert f"{SCHEMA}.{BACKUP} already exists" in result["error"]
    assert _ids(runner) == ORIGINAL
    assert _ids(runner, f"{SCHEMA}.{BACKUP}") == [77]
    assert _ids(runner, f"{SCHEMA}.{SECOND}") == [88]
    assert _metadata(runner) == before


def test_a_failed_restore_names_the_table_that_holds_the_rows(kind, uploads, runner, monkeypatch):
    src = _seed(kind, uploads, runner)
    _sql(runner, f"CREATE TABLE {SCHEMA}.{BACKUP} AS SELECT 77 AS id")
    _one_unreadable_file(uploads)
    real_connect = dlt_runner._connect_with_lock_retry

    def no_restore(duckdb_path, source_name, operation, project_root=None):
        if "restore" in operation:
            raise OSError("cannot open")
        return real_connect(duckdb_path, source_name, operation, project_root)

    monkeypatch.setattr(dlt_runner, "_connect_with_lock_retry", no_restore)

    result = _full(runner, src, allow=True)

    assert result["status"] == "failed"
    assert f"kept in {SCHEMA}.{SECOND}" in result["error"]
    assert _ids(runner, f"{SCHEMA}.{SECOND}") == ORIGINAL
    assert _ids(runner, f"{SCHEMA}.{BACKUP}") == [77]


def _assert_not_renamed(result: dict[str, Any], runner: DltPipelineRunner, before) -> None:
    assert result["status"] == "failed"
    assert result["rows_loaded"] == 0
    assert f"{LIVE} could not be renamed to a backup" in result["error"]
    assert "nothing was dropped or loaded" in result["error"]
    assert _ids(runner) == ORIGINAL
    assert _tables(runner)[0] == NAME
    assert _metadata(runner) == before


@pytest.mark.parametrize("allow", [False, True])
@pytest.mark.parametrize("change", [_header_only, _types_differ, _no_files])
def test_a_table_that_cannot_be_renamed_is_left_alone(kind, uploads, runner, change, allow):
    src = _seed(kind, uploads, runner)
    _sql(runner, f"CREATE INDEX by_id ON {LIVE}(id)")
    before = _metadata(runner)
    change(uploads)

    _assert_not_renamed(_full(runner, src, allow=allow), runner, before)


def test_the_statements_for_the_indexes_clear_the_way(kind, uploads, runner):
    src = _seed(kind, uploads, runner)
    _sql(
        runner,
        f"CREATE INDEX by_id ON {LIVE}(id)",
        f'CREATE UNIQUE INDEX "My Item Index" ON {LIVE}(id, item)',
    )
    before = _metadata(runner)

    result = _full(runner, src, allow=False)

    _assert_not_renamed(result, runner, before)
    assert "create the index again" in result["error"]
    statements = re.findall(r'DROP INDEX "[^"]+"\."[^"]+"', result["error"])
    assert len(statements) == 2
    _sql(runner, *statements)
    assert _full(runner, src, allow=False)["status"] == "success"
    assert _ids(runner) == ORIGINAL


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

    _assert_not_renamed(result, runner, before)
    assert f"{SCHEMA}.notes has a foreign key" in result["error"]
    copy = re.search(r'CREATE TABLE "[^"]+"\."[^"]+" AS FROM "[^"]+"\."[^"]+"', result["error"])
    drop = re.search(r'DROP TABLE "[^"]+"\."[^"]+"', result["error"])
    assert copy and drop, result["error"]
    _sql(runner, copy.group(0), drop.group(0))
    assert _full(runner, src, allow=False)["status"] == "success"
    assert _ids(runner, f"{SCHEMA}.notes_without_key") == [1]


@pytest.mark.parametrize("lookup_fails", [False, True])
def test_a_rename_that_fails_for_another_reason_says_what_duckdb_said(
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
            if lookup_fails and "duckdb_indexes" in sql:
                raise duckdb.IOException("cannot list")
            return self.conn.execute(sql, *args)

        def close(self):
            self.conn.close()

    def connect(duckdb_path, source_name, operation, project_root=None):
        conn = real_connect(duckdb_path, source_name, operation, project_root)
        return NoRename(conn) if operation.endswith("full-refresh-drop") else conn

    monkeypatch.setattr(dlt_runner, "_connect_with_lock_retry", connect)

    result = _full(runner, src, allow=False)

    _assert_not_renamed(result, runner, before)
    assert "disk is full" in result["error"]
    assert "DROP" not in result["error"]


# --- the flag is only advised when the files really were read and empty --------------------


@pytest.mark.parametrize(
    ("change", "cause"),
    [
        (_columns_differ, "Schema validation failed"),
        (_types_differ, "Column type mismatch detected in 'b.csv'"),
        (_header_only_and_unreadable, "1 file(s) failed to load: b.csv"),
    ],
)
def test_a_load_failure_is_reported_as_one(kind, uploads, runner, change, cause):
    src = _seed(kind, uploads, runner)
    change(uploads)

    result = _full(runner, src, allow=False)

    assert result["status"] == "failed"
    assert cause in result["error"]
    assert "previous data was restored" in result["error"]
    assert FLAG not in result["error"]
    assert "returned 0 rows" not in result["error"]
    assert result.get("error_type") != EMPTY_REPLACE_PROTECTION_ERROR_TYPE
    assert _ids(runner) == ORIGINAL
    assert _tables(runner) == [NAME]


def test_the_advice_for_empty_files_is_a_command_that_works(kind, uploads, runner):
    src = _seed(kind, uploads, runner)
    _header_only(uploads)

    result = _full(runner, src, allow=False)

    assert result["error_type"] == EMPTY_REPLACE_PROTECTION_ERROR_TYPE
    assert "existing 4 rows preserved" in result["error"]
    assert f"dango sync {NAME} --full-refresh {FLAG}" in result["error"]
    assert _ids(runner) == ORIGINAL
    assert _full(runner, src, allow=True)["status"] == "success"
    assert _ids(runner) == []


# Controls: green before and after the change.


def test_control_no_files_without_the_flag_keeps_the_same_advice(kind, uploads, runner):
    src = _seed(kind, uploads, runner)
    _no_files(uploads)

    result = _full(runner, src, allow=False)

    assert result["error_type"] == EMPTY_REPLACE_PROTECTION_ERROR_TYPE
    assert f"dango sync {NAME} {FLAG}" in result["error"]
    assert _ids(runner) == ORIGINAL


def test_control_allowed_empty_with_good_files_refreshes(kind, uploads, runner):
    src = _seed(kind, uploads, runner)
    write_good(uploads / "b.csv", ["9,b"])

    assert _full(runner, src, allow=True)["status"] == "success"
    assert _ids(runner) == [1, 2, 9]
    assert _tables(runner) == [NAME]
