"""tests/unit/test_file_source_partial_refresh_backup.py

A csv / local_files --full-refresh that loads only part of its files keeps the old data (real DuckDB).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import duckdb
import pytest

from dango.ingestion import dlt_runner
from dango.ingestion.dlt_runner import DltPipelineRunner, run_sync
from dango.utils.sync_history import load_sync_history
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
KEPT = f"{SCHEMA}.{BACKUP}"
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


def _assert_previous_data_kept(result: dict[str, Any], runner: DltPipelineRunner) -> None:
    assert result["status"] == "failed"
    assert result["rows_loaded"] == 0
    assert "previous data was restored" in result["error"]
    assert f"dango sync {NAME} --full-refresh" in result["error"]
    assert result["error"].isascii() and "\n" not in result["error"]
    assert _ids(runner) == ORIGINAL
    assert _tables(runner) == [NAME]


def test_a_loaded_file_that_now_fails_keeps_the_previous_data(kind, uploads, runner, tmp_path):
    src = _seed(kind, uploads, runner)
    before = _metadata(runner)
    write_latin1(uploads / "b.csv")

    result = run_method(runner, src, full_refresh=True)

    _assert_previous_data_kept(result, runner)
    assert _metadata(runner) == before
    assert [f["file"] for f in result["failed_files"]] == ["b.csv"]
    assert "b.csv" in result["error"]
    assert str(tmp_path) not in result["error"]


def test_a_file_that_was_reloaded_by_an_earlier_sync_counts_too(kind, uploads, runner):
    src = _seed(kind, uploads, runner)
    _sql(runner, "UPDATE _dango_file_metadata SET status = 'updated'")
    write_latin1(uploads / "b.csv")

    _assert_previous_data_kept(run_method(runner, src, full_refresh=True), runner)


def test_a_removed_file_next_to_a_failing_new_one_keeps_the_previous_data(kind, uploads, runner):
    src = _seed(kind, uploads, runner)
    (uploads / "b.csv").unlink()
    write_latin1(uploads / "c.csv")

    result = run_method(runner, src, full_refresh=True)

    _assert_previous_data_kept(result, runner)
    assert "previously loaded from b.csv" in result["error"]


def test_a_previous_table_without_file_names_is_not_taken_as_redundant(kind, uploads, runner):
    src = _seed(kind, uploads, runner)
    _sql(runner, f"ALTER TABLE {LIVE} DROP COLUMN _dango_filename")
    write_latin1(uploads / "c.csv")

    _assert_previous_data_kept(run_method(runner, src, full_refresh=True), runner)


def test_after_the_file_is_fixed_the_full_refresh_needs_no_other_step(kind, uploads, runner):
    src = _seed(kind, uploads, runner)
    write_latin1(uploads / "b.csv")
    assert run_method(runner, src, full_refresh=True)["status"] == "failed"
    write_good(uploads / "b.csv", ["9,b"])

    result = run_method(runner, src, full_refresh=True)

    assert result["status"] == "success"
    assert _ids(runner) == [1, 2, 9]
    assert _tables(runner) == [NAME]


def test_a_restore_that_fails_keeps_the_backup_and_says_so(kind, uploads, runner, monkeypatch):
    src = _seed(kind, uploads, runner)
    write_latin1(uploads / "b.csv")
    real_connect = dlt_runner._connect_with_lock_retry

    def no_restore(duckdb_path, source_name, operation, project_root=None):
        if "restore" in operation:
            raise OSError("cannot open")
        return real_connect(duckdb_path, source_name, operation, project_root)

    with monkeypatch.context() as broken:
        broken.setattr(dlt_runner, "_connect_with_lock_retry", no_restore)
        result = run_method(runner, src, full_refresh=True)

    assert result["status"] == "failed"
    assert f"kept in {KEPT}" in result["error"]
    assert "previous data was restored" not in result["error"]
    assert _ids(runner, KEPT) == ORIGINAL
    assert _ids(runner) == [1, 2]
    again = run_method(runner, src, full_refresh=True)
    assert f"{KEPT} already exists" in again["error"]
    assert _ids(runner, KEPT) == ORIGINAL


def test_an_interrupt_while_comparing_keeps_the_backup(kind, uploads, runner, monkeypatch):
    src = _seed(kind, uploads, runner)
    write_latin1(uploads / "b.csv")
    real_connect = dlt_runner._connect_with_lock_retry

    class Interrupted:
        def __init__(self, conn):
            self.conn = conn

        def execute(self, sql, *args):
            if "EXCEPT" in sql:
                raise duckdb.InterruptException("interrupted")
            return self.conn.execute(sql, *args)

        def close(self):
            self.conn.close()

    def connect(duckdb_path, source_name, operation, project_root=None):
        conn = real_connect(duckdb_path, source_name, operation, project_root)
        return Interrupted(conn) if operation.endswith("backup-cleanup") else conn

    monkeypatch.setattr(dlt_runner, "_connect_with_lock_retry", connect)

    # reported as every other interrupt in the loader is
    with pytest.raises(KeyboardInterrupt):
        run_method(runner, src, full_refresh=True)

    assert _ids(runner, KEPT) == ORIGINAL


def test_history_and_summary_report_a_failure(kind, uploads, runner, tmp_path):
    src = _seed(kind, uploads, runner)
    write_latin1(uploads / "b.csv")

    assert runner.run_source(src, full_refresh=True)["status"] == "failed"
    last = load_sync_history(tmp_path, NAME, limit=1)[0]
    assert last["status"] == "failed"
    assert "previous data was restored" in last["error_message"]

    summary = run_sync(tmp_path, [src], full_refresh=True, skip_dbt=True)

    assert summary["failed_count"] == 1 and summary["success_count"] == 0
    assert "b.csv" in summary["failed_sources"][0]["error"]
    assert _ids(runner) == ORIGINAL


# The row count read before the refresh can fail while the table is there: here because the process
# already holds the warehouse open for writing, so a read-only connection is refused.


@pytest.fixture
def unreadable_count(runner):
    held: list[duckdb.DuckDBPyConnection] = []

    def hold() -> None:
        held.append(duckdb.connect(str(runner.duckdb_path)))
        assert runner._get_csv_table_rows(NAME) is None

    yield hold
    for conn in held:
        conn.close()


def test_an_unread_row_count_does_not_drop_the_table(kind, uploads, runner, unreadable_count):
    src = _seed(kind, uploads, runner)
    write_latin1(uploads / "a.csv")
    unreadable_count()

    with pytest.raises(duckdb.Error):
        run_method(runner, src, full_refresh=True)

    assert _ids(runner) == ORIGINAL
    assert _tables(runner) == [NAME]


def test_an_unread_row_count_still_reports_an_empty_result(kind, uploads, runner, unreadable_count):
    src = _seed(kind, uploads, runner)
    (uploads / "a.csv").unlink()
    (uploads / "b.csv").unlink()
    unreadable_count()

    result = run_method(runner, src, full_refresh=True)

    assert result["status"] == "failed"
    assert "existing 4 rows preserved" in result["error"]
    assert _ids(runner) == ORIGINAL
    assert _tables(runner) == [NAME]


def test_a_count_that_cannot_be_made_at_all_touches_nothing(kind, uploads, runner, monkeypatch):
    src = _seed(kind, uploads, runner)
    monkeypatch.setattr(DltPipelineRunner, "_get_csv_table_rows", lambda self, name: None)
    real_connect = dlt_runner._connect_with_lock_retry

    class NoCount:
        def __init__(self, conn):
            self.conn = conn

        def execute(self, sql, *args):
            if "COUNT(*)" in sql:
                raise duckdb.IOException("cannot read the table")
            return self.conn.execute(sql, *args)

        def close(self):
            self.conn.close()

    def connect(duckdb_path, source_name, operation, project_root=None):
        conn = real_connect(duckdb_path, source_name, operation, project_root)
        return NoCount(conn) if operation.endswith("full-refresh-drop") else conn

    monkeypatch.setattr(dlt_runner, "_connect_with_lock_retry", connect)

    with pytest.raises(duckdb.IOException):
        run_method(runner, src, full_refresh=True)

    assert _ids(runner) == ORIGINAL
    assert _tables(runner) == [NAME]


def test_control_a_refresh_whose_rename_failed_reports_what_it_loaded(kind, uploads, runner):
    src = _seed(kind, uploads, runner)
    # an index blocks the rename: no backup can be made, so nothing is loaded
    _sql(runner, f"CREATE INDEX by_id ON {LIVE}(id)")
    before = _metadata(runner)
    write_good(uploads / "c.csv", ["5,c"])
    write_latin1(uploads / "d.csv")

    result = run_method(runner, src, full_refresh=True)

    assert result["status"] == "failed"
    assert result["rows_loaded"] == 0
    assert "nothing was dropped or loaded" in result["error"]
    assert _ids(runner) == ORIGINAL
    assert _tables(runner) == [NAME]
    assert _metadata(runner) == before


# Controls: green before and after the change.


def test_control_an_unread_row_count_with_good_files_refreshes(
    kind, uploads, runner, unreadable_count
):
    src = _seed(kind, uploads, runner)
    write_good(uploads / "b.csv", ["9,b"])
    unreadable_count()

    assert run_method(runner, src, full_refresh=True)["status"] == "success"
    assert _ids(runner) == [1, 2, 9]
    assert _tables(runner) == [NAME]


def test_control_a_first_sync_with_full_refresh_works(kind, uploads, runner):
    write_good(uploads / "a.csv", ["1,a"])

    result = run_method(runner, make_source(kind, uploads), full_refresh=True)

    assert result["status"] == "success"
    assert _ids(runner) == [1]
    assert _tables(runner) == [NAME]


def test_control_a_failing_file_that_was_never_loaded_leaves_the_partial_result(
    kind, uploads, runner
):
    src = _seed(kind, uploads, runner)
    write_good(uploads / "b.csv", ["9,b"])
    write_latin1(uploads / "c.csv")

    result = run_method(runner, src, full_refresh=True)

    assert result["status"] == "partial"
    assert _ids(runner) == [1, 2, 9]
    assert _tables(runner) == [NAME]
