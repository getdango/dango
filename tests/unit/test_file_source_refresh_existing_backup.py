"""tests/unit/test_file_source_refresh_existing_backup.py

A csv / local_files --full-refresh never drops a _pre_refresh_backup it did not make (real DuckDB).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import duckdb
import pytest

from dango.config.models import (
    CSVSourceConfig,
    DataSource,
    LocalFilesSourceConfig,
    SourceType,
)
from dango.ingestion import dlt_runner, file_refresh
from dango.ingestion.csv_loader import CSVLoader
from dango.ingestion.dlt_runner import DltPipelineRunner

NAME = "orders"
SCHEMA = f"raw_{NAME}"
LIVE = f"{SCHEMA}.{NAME}"
BACKUP = f"{NAME}_pre_refresh_backup"
KEPT = f"{SCHEMA}.{BACKUP}"
ORIGINAL = [1, 2, 3, 4, 5]


@pytest.fixture(params=["csv", "local_files"])
def kind(request) -> str:
    return request.param


@pytest.fixture
def runner(tmp_path: Path) -> DltPipelineRunner:
    (tmp_path / "uploads").mkdir()
    return DltPipelineRunner(tmp_path)


def _write(root: Path, name: str, ids: list[int]) -> None:
    body = "id\n" + "".join(f"{i}\n" for i in ids)
    (root / "uploads" / name).write_text(body, encoding="utf-8")


def _sync(runner: DltPipelineRunner, kind: str, **kw: Any) -> dict[str, Any]:
    uploads = runner.project_root / "uploads"
    if kind == "csv":
        cfg = CSVSourceConfig(directory=uploads, file_pattern="*.csv")
        src = DataSource(name=NAME, type=SourceType.CSV, csv=cfg)
        return runner._run_csv_source(src, **kw)
    local = LocalFilesSourceConfig(directory=uploads, file_pattern="*.csv")
    src = DataSource(name=NAME, type=SourceType.LOCAL_FILES, local_files=local)
    return runner._run_local_files_source(src, **kw)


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


def _ids(runner: DltPipelineRunner, table: str) -> list[int]:
    return [r[0] for r in _sql(runner, f"SELECT id FROM {table} ORDER BY id")]


def _tables(runner: DltPipelineRunner) -> list[str]:
    rows = _sql(
        runner,
        "SELECT table_schema || '.' || table_name FROM information_schema.tables "
        "WHERE table_schema LIKE 'raw%' ORDER BY 1",
    )
    return [r[0] for r in rows]


def _metadata(runner: DltPipelineRunner) -> list[tuple]:
    return _sql(runner, "SELECT * FROM _dango_file_metadata ORDER BY file_path")


def _seed(runner: DltPipelineRunner, kind: str) -> None:
    _write(runner.project_root, "a.csv", [1, 2, 3])
    _write(runner.project_root, "b.csv", [4, 5])
    assert _sync(runner, kind)["status"] == "success"
    assert _ids(runner, LIVE) == ORIGINAL


def _files_now_hold_less(runner: DltPipelineRunner) -> None:
    (runner.project_root / "uploads" / "a.csv").unlink()
    _write(runner.project_root, "b.csv", [9])


def _leave_only_the_backup(runner: DltPipelineRunner) -> None:
    """What a refresh killed right after its rename leaves (no exception handler ran)."""
    _sql(
        runner,
        f"ALTER TABLE {LIVE} RENAME TO {BACKUP}",
        f"DELETE FROM _dango_file_metadata WHERE source_name = '{NAME}'",
    )


def _assert_refused(result: dict[str, Any]) -> None:
    assert result["status"] == "failed"
    assert result["rows_loaded"] == 0
    assert f"{KEPT} already exists" in result["error"]
    assert "No data was dropped or loaded" in result["error"]
    assert result["error"].isascii()


def _assert_refused_and_untouched(runner: DltPipelineRunner, kind: str) -> dict[str, Any]:
    tables, meta = _tables(runner), _metadata(runner)
    live = _ids(runner, LIVE)

    result = _sync(runner, kind, full_refresh=True)

    _assert_refused(result)
    assert _tables(runner) == tables
    assert _ids(runner, LIVE) == live
    assert _metadata(runner) == meta
    return result


def test_partial_table_from_a_killed_refresh_does_not_cost_the_backup(runner, kind):
    _seed(runner, kind)
    _leave_only_the_backup(runner)
    _sql(runner, f"CREATE TABLE {LIVE} AS SELECT * FROM {KEPT} WHERE id = 1")
    _files_now_hold_less(runner)

    _assert_refused_and_untouched(runner, kind)

    assert _ids(runner, KEPT) == ORIGINAL


@pytest.mark.parametrize("between", ["full", "plain"])
def test_backup_survives_the_sync_after_a_kill_and_the_refresh_after_that(runner, kind, between):
    _seed(runner, kind)
    _leave_only_the_backup(runner)
    _files_now_hold_less(runner)
    # No live table yet: this run makes a new one and has nothing to put in the backup's place
    assert _sync(runner, kind, full_refresh=between == "full")["status"] == "success"
    assert _ids(runner, KEPT) == ORIGINAL

    _assert_refused_and_untouched(runner, kind)

    assert _ids(runner, KEPT) == ORIGINAL


def test_backup_kept_by_a_failed_restore_survives_the_next_refresh(runner, kind, monkeypatch):
    _seed(runner, kind)
    real_connect = dlt_runner._connect_with_lock_retry

    def no_restore(duckdb_path, source_name, operation, project_root=None):
        if "restore" in operation:
            raise OSError("cannot open")
        return real_connect(duckdb_path, source_name, operation, project_root)

    def partial_then_fail(self, **kwargs):
        conn = duckdb.connect(str(self.duckdb_path))
        try:
            conn.execute(f"CREATE TABLE {LIVE} AS SELECT 99 AS id")
        finally:
            conn.close()
        raise OSError("disk full")

    with monkeypatch.context() as broken:
        broken.setattr(dlt_runner, "_connect_with_lock_retry", no_restore)
        broken.setattr(CSVLoader, "load", partial_then_fail)
        with pytest.raises(OSError, match="disk full"):
            _sync(runner, kind, full_refresh=True)
    assert _ids(runner, KEPT) == ORIGINAL

    _assert_refused_and_untouched(runner, kind)

    assert _ids(runner, KEPT) == ORIGINAL


@pytest.mark.parametrize("name", [BACKUP, "Orders_Pre_Refresh_Backup"])
def test_a_table_of_that_name_that_the_user_made_is_not_dropped(runner, kind, name):
    _seed(runner, kind)
    _sql(runner, f'CREATE TABLE {SCHEMA}."{name}" AS SELECT 77 AS mine')

    result = _sync(runner, kind, full_refresh=True)

    assert result["status"] == "failed"
    assert _sql(runner, f'SELECT mine FROM {SCHEMA}."{name}"') == [(77,)]
    assert _ids(runner, LIVE) == ORIGINAL


def _statements(error: str) -> tuple[str, str]:
    """The (keep, delete) statements printed in the refusal."""
    keep = re.search(r"to keep it, (ALTER \w+ .+? RENAME TO \"[^\"]+\")", error)
    drop = re.search(r"to delete it, (DROP \w+ \"[^\"]+\"\.\"[^\"]+\")", error)
    assert keep and drop, error
    return keep.group(1), drop.group(1)


@pytest.mark.parametrize("relation", ["TABLE", "VIEW"])
@pytest.mark.parametrize("choice", ["keep", "delete"])
def test_the_printed_statement_clears_the_way(runner, kind, relation, choice):
    _seed(runner, kind)
    _sql(runner, f"CREATE {relation} {KEPT} AS SELECT 77 AS id")
    result = _sync(runner, kind, full_refresh=True)
    _assert_refused(result)
    keep, delete = _statements(result["error"])

    _sql(runner, keep if choice == "keep" else delete)
    _files_now_hold_less(runner)
    again = _sync(runner, kind, full_refresh=True)

    assert again["status"] == "success"
    assert _ids(runner, LIVE) == [9]
    left = [t for t in _tables(runner) if t != LIVE]
    if choice == "delete":
        assert left == []
    else:
        # the saved name keeps the suffix, so it stays out of models, monitors and the catalog
        assert left == [f"{SCHEMA}.{NAME}_saved_pre_refresh_backup"]
        assert _ids(runner, left[0]) == [77]


def test_a_failed_check_for_the_backup_is_not_passed_over(runner, kind, monkeypatch):
    _seed(runner, kind)
    _sql(runner, f"CREATE TABLE {KEPT} AS SELECT 77 AS id")
    real_connect = file_refresh._connect

    class Unreadable:
        def __init__(self, conn):
            self.conn = conn

        def execute(self, sql, *args):
            if "information_schema" in sql:
                raise duckdb.IOException("cannot read the catalog")
            return self.conn.execute(sql, *args)

        def close(self):
            self.conn.close()

    monkeypatch.setattr(file_refresh, "_connect", lambda *a: Unreadable(real_connect(*a)))

    with pytest.raises(duckdb.IOException):
        _sync(runner, kind, full_refresh=True)

    assert _ids(runner, LIVE) == ORIGINAL
    assert _ids(runner, KEPT) == [77]


# Controls: green before and after the change.


def test_control_repeated_full_refresh_needs_nothing_from_the_user(runner, kind):
    _seed(runner, kind)

    for _ in range(3):
        assert _sync(runner, kind, full_refresh=True)["status"] == "success"
        assert _tables(runner) == [LIVE]
        assert _ids(runner, LIVE) == ORIGINAL


def test_control_the_same_table_name_in_another_schema_does_not_block(runner, kind):
    _seed(runner, kind)
    _sql(runner, "CREATE SCHEMA raw_other", f"CREATE TABLE raw_other.{BACKUP} AS SELECT 1 AS id")

    assert _sync(runner, kind, full_refresh=True)["status"] == "success"
    assert _ids(runner, f"raw_other.{BACKUP}") == [1]


@pytest.mark.parametrize("how", ["allow_empty_replace", "empty_live_table"])
def test_control_a_refresh_that_makes_no_backup_leaves_an_existing_one(runner, kind, how):
    _seed(runner, kind)
    _sql(runner, f"CREATE TABLE {KEPT} AS SELECT 77 AS id")
    if how == "empty_live_table":
        _sql(runner, f"DELETE FROM {LIVE}")

    result = _sync(
        runner, kind, full_refresh=True, allow_empty_replace=how == "allow_empty_replace"
    )

    assert result["status"] == "success"
    assert _ids(runner, LIVE) == ORIGINAL
    assert _ids(runner, KEPT) == [77]


def test_control_a_plain_sync_works_with_a_backup_present(runner, kind):
    _seed(runner, kind)
    _sql(runner, f"CREATE TABLE {KEPT} AS SELECT 77 AS id")
    _write(runner.project_root, "c.csv", [6])

    assert _sync(runner, kind)["status"] == "success"
    assert _ids(runner, LIVE) == [*ORIGINAL, 6]
    assert _ids(runner, KEPT) == [77]
