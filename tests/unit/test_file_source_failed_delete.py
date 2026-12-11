"""tests/unit/test_file_source_failed_delete.py

A file that left a csv / local_files source has its rows deleted by file name. When that delete
fails (real DuckDB errors: another table's foreign key, a constraint on the file records), the sync
is never reported as a success: nothing of that file changes (its rows and its record stay
together), the file is named in ``failed_files``, the sync is ``partial``, and the next sync tries
the delete again.
"""

from __future__ import annotations

from collections.abc import Iterator
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import duckdb
import pytest
from rich.console import Console

from dango.ingestion.csv_loader import CSVLoader
from dango.ingestion.dlt_runner import DltPipelineRunner, run_sync
from tests.factories.partial_file_source import (
    NAME,
    SCHEMA,
    make_source,
    run_method,
    write_good,
    write_latin1,
)

pytestmark = pytest.mark.unit

TABLE = f"{SCHEMA}.{NAME}"
KEY = 707  # a key value that must never be printed or stored in a reason


@pytest.fixture(params=["csv", "local_files"])
def kind(request) -> str:
    return request.param


@pytest.fixture
def uploads(tmp_path: Path) -> Path:
    d = tmp_path / "uploads"
    d.mkdir()
    return d


@pytest.fixture
def runner(tmp_path: Path) -> DltPipelineRunner:
    return DltPipelineRunner(tmp_path)


@pytest.fixture
def out() -> Iterator[StringIO]:
    buf = StringIO()
    console = Console(file=buf, width=2000)
    with (
        patch("dango.ingestion.dlt_runner.console", console),
        patch("dango.ingestion.csv_loader.console", console),
    ):
        yield buf


def _write_db(runner: DltPipelineRunner, *sql: str) -> None:
    conn = duckdb.connect(str(runner.duckdb_path))
    try:
        for statement in sql:
            conn.execute(statement)
    finally:
        conn.close()


def _query(runner: DltPipelineRunner, sql: str) -> list[tuple]:
    conn = duckdb.connect(str(runner.duckdb_path), config={"access_mode": "read_only"})
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def _rows(runner: DltPipelineRunner) -> list[tuple]:
    return _query(runner, f"SELECT id, _dango_filename FROM {TABLE} ORDER BY id")


def _records(runner: DltPipelineRunner) -> dict[str, str]:
    rows = _query(runner, "SELECT file_path, status FROM _dango_file_metadata ORDER BY file_path")
    return {Path(path).name: status for path, status in rows}


def _seed(kind: str, uploads: Path, runner: DltPipelineRunner):
    write_good(uploads / "a.csv", ["1,a"])
    write_good(uploads / "d.csv", [f"{KEY},d"])
    src = make_source(kind, uploads)
    assert run_method(runner, src)["status"] == "success"
    assert _rows(runner) == [(1, "a.csv"), (KEY, "d.csv")]
    return src


def _hold_key(runner: DltPipelineRunner) -> None:
    """Another table refers to d.csv's row: DuckDB refuses to delete it (ConstraintException)."""
    _write_db(
        runner,
        f"ALTER TABLE {TABLE} ADD PRIMARY KEY (id)",
        f"CREATE TABLE {SCHEMA}.orders_ref (id BIGINT REFERENCES {TABLE}(id))",
        f"INSERT INTO {SCHEMA}.orders_ref VALUES ({KEY})",
    )


def _release_key(runner: DltPipelineRunner) -> None:
    _write_db(runner, f"DELETE FROM {SCHEMA}.orders_ref")


def _refuse_deleted_status(runner: DltPipelineRunner) -> None:
    """The file records refuse the 'deleted' status: the row delete runs, then the record update
    fails (a failure between the two statements)."""
    _write_db(
        runner,
        "CREATE TABLE main.records_copy AS SELECT * FROM _dango_file_metadata",
        "DROP TABLE _dango_file_metadata",
        """
        CREATE TABLE _dango_file_metadata (
            source_name VARCHAR, file_path VARCHAR, file_size BIGINT, file_mtime TIMESTAMP,
            rows_loaded BIGINT, status VARCHAR CHECK (status <> 'deleted'), loaded_at TIMESTAMP,
            error_message VARCHAR, file_key VARCHAR, PRIMARY KEY (source_name, file_path)
        )
        """,
        "INSERT INTO _dango_file_metadata SELECT * FROM main.records_copy",
        "DROP TABLE main.records_copy",
    )


def _allow_deleted_status(runner: DltPipelineRunner) -> None:
    conn = duckdb.connect(str(runner.duckdb_path))
    try:
        conn.execute("CREATE TABLE main.records_copy AS SELECT * FROM _dango_file_metadata")
        conn.execute("DROP TABLE _dango_file_metadata")
        CSVLoader._setup_metadata_table(CSVLoader(runner.project_root, runner.duckdb_path), conn)
        conn.execute("INSERT INTO _dango_file_metadata SELECT * FROM main.records_copy")
        conn.execute("DROP TABLE main.records_copy")
    finally:
        conn.close()


def _assert_names_the_failed_delete(result: dict) -> None:
    assert result["status"] == "partial"
    assert [f["file"] for f in result["failed_files"]] == ["d.csv"]
    reason = result["failed_files"][0]["reason"]
    assert "could not be removed" in reason
    assert str(KEY) not in reason  # DuckDB's message quotes the key: never passed on
    assert "d.csv" in result["error"]
    assert "The rows of 1 file(s) no longer picked up could not be removed" in result["error"]
    assert "failed to load" not in result["error"]  # it loaded once: not named as a load failure
    assert str(KEY) not in result["error"]
    assert result["deleted"] == 0


def test_a_delete_refused_by_a_foreign_key_is_partial_and_keeps_the_file_tracked(
    kind, uploads, runner, out
) -> None:
    src = _seed(kind, uploads, runner)
    _hold_key(runner)
    (uploads / "d.csv").unlink()
    write_good(uploads / "b.csv", ["2,b"])

    result = run_method(runner, src)

    _assert_names_the_failed_delete(result)
    assert result["new"] == 1
    assert _rows(runner) == [(1, "a.csv"), (2, "b.csv"), (KEY, "d.csv")]
    assert _records(runner) == {"a.csv": "loaded", "b.csv": "loaded", "d.csv": "loaded"}
    assert str(KEY) not in out.getvalue()


def test_the_next_sync_retries_the_delete_once_it_can_succeed(kind, uploads, runner) -> None:
    src = _seed(kind, uploads, runner)
    _hold_key(runner)
    (uploads / "d.csv").unlink()
    assert run_method(runner, src)["status"] == "partial"

    again = run_method(runner, src)  # still refused: reported again, not forgotten
    _assert_names_the_failed_delete(again)
    assert _records(runner)["d.csv"] == "loaded"

    _release_key(runner)
    fixed = run_method(runner, src)

    assert fixed["status"] == "success"
    assert "failed_files" not in fixed
    assert fixed["deleted"] == 1
    assert _rows(runner) == [(1, "a.csv")]
    assert _records(runner) == {"a.csv": "loaded", "d.csv": "deleted"}


def test_a_failed_delete_alone_is_partial_not_no_files_found(kind, uploads, runner) -> None:
    src = _seed(kind, uploads, runner)
    _hold_key(runner)
    (uploads / "d.csv").unlink()

    result = run_method(runner, src)

    _assert_names_the_failed_delete(result)
    assert "No files found" not in result["error"]
    assert _rows(runner) == [(1, "a.csv"), (KEY, "d.csv")]


def test_a_record_update_that_fails_after_the_row_delete_keeps_the_rows(
    kind, uploads, runner
) -> None:
    src = _seed(kind, uploads, runner)
    _refuse_deleted_status(runner)
    (uploads / "d.csv").unlink()

    result = run_method(runner, src)

    _assert_names_the_failed_delete(result)
    # the row delete and the record update are one transaction: neither stays
    assert _rows(runner) == [(1, "a.csv"), (KEY, "d.csv")]
    assert _records(runner)["d.csv"] == "loaded"

    _allow_deleted_status(runner)
    fixed = run_method(runner, src)
    assert fixed["status"] == "success" and fixed["deleted"] == 1
    assert _rows(runner) == [(1, "a.csv")]
    assert _records(runner)["d.csv"] == "deleted"


def test_an_error_between_the_row_delete_and_the_record_update_keeps_the_rows(
    kind, uploads, runner
) -> None:
    """Not only a failed statement: any error after the row delete rolls it back."""
    src = _seed(kind, uploads, runner)
    (uploads / "d.csv").unlink()

    with patch.object(CSVLoader, "_mark_deleted", side_effect=RuntimeError("boom")):
        result = run_method(runner, src)

    assert result["status"] == "partial"
    assert [f["file"] for f in result["failed_files"]] == ["d.csv"]
    assert _rows(runner) == [(1, "a.csv"), (KEY, "d.csv")]
    assert _records(runner)["d.csv"] == "loaded"


def test_run_sync_lists_the_source_as_failed_with_the_file(kind, tmp_path, uploads, runner) -> None:
    src = _seed(kind, uploads, runner)
    _hold_key(runner)
    (uploads / "d.csv").unlink()

    summary = run_sync(tmp_path, [src], skip_dbt=True)

    assert summary["success_count"] == 0
    assert summary["failed_count"] == 1
    failed = summary["failed_sources"][0]
    assert failed["name"] == NAME and "d.csv" in failed["error"]
    assert summary["partial_sources"] == [NAME]


def test_a_removed_file_of_a_source_whose_table_is_gone_changes_nothing(
    kind, uploads, runner
) -> None:
    """No table while a.csv is recorded: the sync is refused before any write (it names the
    missing table), so neither a.csv's nor d.csv's record changes; a full refresh loads again."""
    src = _seed(kind, uploads, runner)
    _write_db(runner, f"DROP TABLE {TABLE}")
    (uploads / "d.csv").unlink()

    result = run_method(runner, src)

    assert result["status"] == "error"
    assert (
        f"2 file(s) are recorded as loaded, but the table {TABLE} does not exist"
        in (result["error"])
    )
    assert "failed_files" not in result
    assert _records(runner) == {"a.csv": "loaded", "d.csv": "loaded"}
    again = run_method(runner, src)
    assert again["status"] == "error" and "does not exist" in again["error"]
    assert run_method(runner, src, full_refresh=True)["status"] == "success"
    assert _rows(runner) == [(1, "a.csv")]


def test_a_failed_load_and_a_failed_delete_are_both_named(kind, uploads, runner) -> None:
    src = _seed(kind, uploads, runner)
    _hold_key(runner)
    (uploads / "d.csv").unlink()
    write_good(uploads / "b.csv", ["2,b"])
    write_latin1(uploads / "c.csv", first_id=1000)  # not UTF-8 past the sample: fails to load

    result = run_method(runner, src)

    assert result["status"] == "partial"
    assert sorted(f["file"] for f in result["failed_files"]) == ["c.csv", "d.csv"]
    assert "1 file(s) failed to load and were left out: c.csv" in result["error"]
    assert "no longer picked up could not be removed and were kept: d.csv" in result["error"]
    assert _rows(runner) == [(1, "a.csv"), (2, "b.csv"), (KEY, "d.csv")]


# ---- controls: these hold on the unmodified code too ----


def test_a_delete_that_succeeds_is_success(kind, uploads, runner) -> None:
    src = _seed(kind, uploads, runner)
    (uploads / "d.csv").unlink()
    write_good(uploads / "b.csv", ["2,b"])

    result = run_method(runner, src)

    assert result["status"] == "success" and "failed_files" not in result
    assert result["deleted"] == 1 and result["new"] == 1
    assert _rows(runner) == [(1, "a.csv"), (2, "b.csv")]
    assert _records(runner) == {"a.csv": "loaded", "b.csv": "loaded", "d.csv": "deleted"}
