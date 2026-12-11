"""tests/unit/test_file_source_refresh_emptied_file.py

A csv / local_files --full-refresh when a file that had rows now has none (real DuckDB).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import duckdb
import pytest

from dango.ingestion import dlt_runner
from dango.ingestion.dlt_runner import EMPTY_REPLACE_PROTECTION_ERROR_TYPE, DltPipelineRunner
from tests.factories.partial_file_source import (
    NAME,
    SCHEMA,
    make_source,
    run_method,
    write_good,
)

pytestmark = pytest.mark.unit

LIVE = f"{SCHEMA}.{NAME}"
ORIGINAL = [1, 2, 3, 4]
FLAG = f"dango sync {NAME} --full-refresh --allow-empty-replace"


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
    return [int(r[0]) for r in _sql(runner, f"SELECT id FROM {table} ORDER BY id")]


def _tables(runner: DltPipelineRunner) -> list[str]:
    rows = _sql(
        runner,
        "SELECT table_name FROM information_schema.tables "
        f"WHERE table_schema = '{SCHEMA}' ORDER BY 1",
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


def _full(runner: DltPipelineRunner, src, allow: bool = False) -> dict[str, Any]:
    return run_method(runner, src, full_refresh=True, allow_empty_replace=allow)


def _assert_refused(result: dict[str, Any], runner, before, name: str) -> None:
    assert result["status"] == "failed", result
    assert result["rows_loaded"] == 0
    assert result["error_type"] == EMPTY_REPLACE_PROTECTION_ERROR_TYPE
    assert "previous data was not changed" in result["error"]
    assert f"{name} has no rows now" in result["error"]
    assert FLAG in result["error"]
    assert _ids(runner) == ORIGINAL
    assert _tables(runner) == [NAME]
    assert _metadata(runner) == before


# --- a file that had rows and now has none ------------------------------------------------


def _file_names_cannot_be_compared(runner: DltPipelineRunner) -> None:
    """The live table keeps a _dango_filename column (it is the loader's), but of a type the
    comparison with the new table's file names fails on."""
    _sql(
        runner,
        f"ALTER TABLE {LIVE} DROP COLUMN _dango_filename",
        f"ALTER TABLE {LIVE} ADD COLUMN _dango_filename INTEGER[] DEFAULT [1]",
    )


@pytest.mark.parametrize("content", ["id,item\n", "id,item\n\n\n"], ids=["header", "blank-lines"])
@pytest.mark.parametrize("name", ["a.csv", "b.csv"], ids=["first-file", "later-file"])
def test_a_file_that_lost_all_its_rows_stops_the_refresh(kind, uploads, runner, name, content):
    src = _seed(kind, uploads, runner)
    before = _metadata(runner)
    (uploads / name).write_text(content, encoding="utf-8")

    _assert_refused(_full(runner, src), runner, before, name)


@pytest.mark.parametrize("name", ["a.parquet", "b.parquet"])
def test_a_parquet_file_with_no_rows_stops_the_refresh(kind, uploads, runner, name):
    def write(path: Path, select: str) -> None:
        duckdb.connect().execute(f"COPY ({select}) TO '{path}' (FORMAT PARQUET)")

    write(uploads / "a.parquet", "SELECT * FROM (VALUES (1, 'a'), (2, 'a')) t(id, item)")
    write(uploads / "b.parquet", "SELECT * FROM (VALUES (3, 'b'), (4, 'b')) t(id, item)")
    src = make_source(kind, uploads)
    (src.csv or src.local_files).file_pattern = "*.parquet"
    assert run_method(runner, src)["status"] == "success"
    before = _metadata(runner)
    write(uploads / name, "SELECT 1 AS id, 'x' AS item LIMIT 0")

    _assert_refused(_full(runner, src), runner, before, name)


def test_rows_a_plain_sync_kept_for_an_emptied_file_are_not_dropped(kind, uploads, runner):
    src = _seed(kind, uploads, runner)
    write_good(uploads / "b.csv", [])
    run_method(runner, src)
    assert _ids(runner) == ORIGINAL
    before = _metadata(runner)

    _assert_refused(_full(runner, src), runner, before, "b.csv")


def test_every_file_that_lost_its_rows_is_named(kind, uploads, runner):
    src = _seed(kind, uploads, runner)
    write_good(uploads / "c.csv", ["5,c"])
    assert run_method(runner, src)["status"] == "success"
    write_good(uploads / "a.csv", [])
    write_good(uploads / "b.csv", [])

    result = _full(runner, src)

    assert result["status"] == "failed"
    assert "a.csv, b.csv have no rows now" in result["error"]
    assert _ids(runner) == [*ORIGINAL, 5]


def test_the_printed_command_applies_the_refresh(kind, uploads, runner):
    src = _seed(kind, uploads, runner)
    write_good(uploads / "b.csv", [])

    result = _full(runner, src, allow=True)

    assert result["status"] == "success"
    assert _ids(runner) == [1, 2]
    assert _tables(runner) == [NAME]


def test_a_build_that_cannot_be_dropped_never_hides_the_cause(kind, uploads, runner, monkeypatch):
    src = _seed(kind, uploads, runner)
    before = _metadata(runner)
    write_good(uploads / "b.csv", [])
    real_connect = dlt_runner._connect_with_lock_retry

    def no_drop(duckdb_path, source_name, operation, project_root=None):
        if operation.endswith("drop-build"):
            raise OSError("cannot open")
        return real_connect(duckdb_path, source_name, operation, project_root)

    monkeypatch.setattr(dlt_runner, "_connect_with_lock_retry", no_drop)

    result = _full(runner, src)

    assert result["status"] == "failed"
    assert result["error_type"] == EMPTY_REPLACE_PROTECTION_ERROR_TYPE
    assert "b.csv has no rows now" in result["error"]
    assert _ids(runner) == ORIGINAL
    assert [
        r for r in _metadata(runner) if r[0] == NAME
    ] == before  # the build's own rows stay with it


def test_a_previous_table_that_cannot_be_checked_is_restored(kind, uploads, runner):
    src = _seed(kind, uploads, runner)
    _file_names_cannot_be_compared(runner)
    write_good(uploads / "b.csv", [])

    result = _full(runner, src)

    assert result["status"] == "failed"
    assert "could not be checked" in result["error"]
    assert _ids(runner) == ORIGINAL


# --- controls: nothing was lost from a file still on disk --------------------------------


def _delete_b(uploads: Path) -> None:
    (uploads / "b.csv").unlink()


def _rename_b(uploads: Path) -> None:
    (uploads / "b.csv").rename(uploads / "c.csv")


def _add_an_empty_file(uploads: Path) -> None:
    write_good(uploads / "c.csv", [])


def _delete_b_and_add_an_empty_file(uploads: Path) -> None:
    _delete_b(uploads)
    _add_an_empty_file(uploads)


def _rename_b_and_add_an_empty_file(uploads: Path) -> None:
    _rename_b(uploads)
    write_good(uploads / "d.csv", [])


@pytest.mark.parametrize(
    ("change", "ids"),
    [
        (_delete_b, [1, 2]),
        (_rename_b, ORIGINAL),
        (_add_an_empty_file, ORIGINAL),
        (_delete_b_and_add_an_empty_file, [1, 2]),
        (_rename_b_and_add_an_empty_file, ORIGINAL),
    ],
)
def test_control_deleted_renamed_and_new_empty_files_do_not_stop_it(
    kind, uploads, runner, change, ids
):
    src = _seed(kind, uploads, runner)
    change(uploads)

    result = _full(runner, src)

    assert result["status"] == "success", result
    assert _ids(runner) == ids
    assert _tables(runner) == [NAME]


def test_control_a_first_run_with_an_empty_file(kind, uploads, runner):
    write_good(uploads / "a.csv", ["1,a"])
    write_good(uploads / "b.csv", [])

    result = _full(runner, make_source(kind, uploads))

    assert result["status"] == "success", result
    assert _ids(runner) == [1]


def test_control_a_file_whose_rows_a_sync_already_removed(kind, uploads, runner):
    src = _seed(kind, uploads, runner)
    _delete_b(uploads)
    assert run_method(runner, src)["status"] == "success"
    write_good(uploads / "b.csv", [])

    result = _full(runner, src)

    assert result["status"] == "success", result
    assert _ids(runner) == [1, 2]


def test_control_repeated_rows_and_fewer_rows_do_not_stop_it(kind, uploads, runner):
    src = _seed(kind, uploads, runner)
    # the same row in two files, and a file with one row fewer: each file still has rows
    write_good(uploads / "a.csv", ["1,a"])
    write_good(uploads / "c.csv", ["1,a"])

    result = _full(runner, src)

    assert result["status"] == "success", result
    assert _ids(runner) == [1, 1, 3, 4]


def test_control_a_table_without_file_names_refreshes_when_no_file_is_empty(kind, uploads, runner):
    src = _seed(kind, uploads, runner)
    _file_names_cannot_be_compared(runner)

    result = _full(runner, src)

    assert result["status"] == "success", result
    assert _ids(runner) == ORIGINAL


def test_control_a_plain_sync_still_keeps_the_old_rows(kind, uploads, runner):
    src = _seed(kind, uploads, runner)
    write_good(uploads / "b.csv", [])

    run_method(runner, src)

    assert _ids(runner) == ORIGINAL
    assert _tables(runner) == [NAME]
