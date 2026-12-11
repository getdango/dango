"""tests/unit/test_file_source_broken_link_name.py

Rows are tracked by file name. A loaded file that became a link that can no longer be followed
still holds its rows under its name, so a new file of the same name elsewhere is refused (both
paths named, nothing changed) instead of loading a second set of rows under that name. Once the
link is gone, the new file loads and the old rows go with it: the table then holds exactly the
files on disk. A table an earlier version left with two files' rows under one name is repaired
the same way: the file on disk is loaded again in place of every row of that name.
"""

from __future__ import annotations

from pathlib import Path

import duckdb
import pytest

from dango.config.models import CSVSourceConfig, DataSource, LocalFilesSourceConfig, SourceType
from dango.ingestion.dlt_runner import DltPipelineRunner
from tests.factories.partial_file_source import NAME, SCHEMA, run_method, write_good

pytestmark = pytest.mark.unit

TABLE = f"{SCHEMA}.{NAME}"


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


def _source(kind: str, directory: Path) -> DataSource:
    if kind == "csv":
        csv = CSVSourceConfig(directory=directory, file_pattern="*/*.csv")
        return DataSource(name=NAME, type=SourceType.CSV, csv=csv)
    files = LocalFilesSourceConfig(directory=directory, file_pattern="*/*.csv")
    return DataSource(name=NAME, type=SourceType.LOCAL_FILES, local_files=files)


def _put(uploads: Path, relative: str, rows: list[str]) -> Path:
    path = uploads / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    return write_good(path, rows)


def _query(runner: DltPipelineRunner, sql: str) -> list[tuple]:
    conn = duckdb.connect(str(runner.duckdb_path), config={"access_mode": "read_only"})
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def _rows(runner: DltPipelineRunner) -> list[tuple]:
    return _query(runner, f"SELECT id, item, _dango_filename FROM {TABLE} ORDER BY id")


def _records(runner: DltPipelineRunner) -> dict[str, str]:
    rows = _query(runner, "SELECT file_path, status FROM _dango_file_metadata ORDER BY file_path")
    return {
        Path(path).relative_to(Path(path).parents[1]).as_posix(): status for path, status in rows
    }


def _break_link(uploads: Path, tmp_path: Path, relative: str) -> Path:
    """Replace a loaded file by a link to a file that is gone."""
    path = uploads / relative
    path.unlink()
    path.symlink_to(tmp_path / "gone.csv")
    return path


def test_a_file_named_like_a_broken_link_is_refused_until_the_link_is_gone(
    kind, uploads, tmp_path, runner
) -> None:
    src = _source(kind, uploads)
    _put(uploads, "a/c.csv", ["1,a", "2,b"])
    assert run_method(runner, src)["status"] == "success"
    link = _break_link(uploads, tmp_path, "a/c.csv")
    _put(uploads, "b/c.csv", ["3,c", "4,d", "5,e"])

    refused = run_method(runner, src)

    assert refused["status"] not in ("success", "partial")
    assert "Multiple files share the same file name: c.csv" in refused["error"]
    shown = refused["error"].replace("\\", "/")  # Windows lists native separators
    assert "a/c.csv" in shown and "b/c.csv" in shown
    assert _rows(runner) == [(1, "a", "c.csv"), (2, "b", "c.csv")]  # nothing changed
    assert _records(runner) == {"a/c.csv": "loaded"}

    link.unlink()
    result = run_method(runner, src)

    assert result["status"] == "success", result.get("error")
    # exactly the files on disk: b/c.csv's rows, none of a/c.csv's
    assert _rows(runner) == [(3, "c", "c.csv"), (4, "d", "c.csv"), (5, "e", "c.csv")]
    assert _records(runner) == {"a/c.csv": "deleted", "b/c.csv": "loaded"}
    run_method(runner, src)
    assert _rows(runner) == [(3, "c", "c.csv"), (4, "d", "c.csv"), (5, "e", "c.csv")]


def test_two_files_rows_under_one_name_are_repaired_once_the_old_file_is_gone(
    kind, uploads, runner
) -> None:
    """The state an earlier version could leave: a gone file and a file on disk, both recorded
    as loaded under one name, both sets of rows in the table."""
    src = _source(kind, uploads)
    _put(uploads, "b/c.csv", ["3,c", "4,d"])
    assert run_method(runner, src)["status"] == "success"
    old = str(uploads / "a" / "c.csv")
    conn = duckdb.connect(str(runner.duckdb_path))
    try:
        conn.execute(
            f"INSERT INTO {TABLE} SELECT * REPLACE (id + 100 AS id, 'old' AS item) FROM {TABLE}"
        )
        conn.execute(
            "INSERT INTO _dango_file_metadata SELECT * REPLACE (? AS file_path) "
            "FROM _dango_file_metadata",
            [old],
        )
        # an earlier version wrote no file paths (keys)
        conn.execute(f"UPDATE {TABLE} SET _dango_file_path = NULL")
        conn.execute("UPDATE _dango_file_metadata SET file_key = NULL")
    finally:
        conn.close()
    assert len(_rows(runner)) == 4

    result = run_method(runner, src)

    assert result["status"] == "success", result.get("error")
    assert _rows(runner) == [(3, "c", "c.csv"), (4, "d", "c.csv")]
    assert _records(runner) == {"a/c.csv": "deleted", "b/c.csv": "updated"}  # loaded again
    run_method(runner, src)
    assert _rows(runner) == [(3, "c", "c.csv"), (4, "d", "c.csv")]


def test_a_broken_link_alone_keeps_its_rows_and_is_named(kind, uploads, tmp_path, runner) -> None:
    """Control: with no other file of its name, a broken link's rows stay and the sync says so."""
    src = _source(kind, uploads)
    _put(uploads, "a/c.csv", ["1,a"])
    _put(uploads, "a/d.csv", ["2,b"])
    assert run_method(runner, src)["status"] == "success"
    _break_link(uploads, tmp_path, "a/c.csv")

    result = run_method(runner, src)

    assert result["status"] in ("partial", "error")
    assert [f["file"] for f in result["failed_files"]] == ["c.csv"]
    assert _rows(runner) == [(1, "a", "c.csv"), (2, "b", "d.csv")]


def test_a_moved_file_is_not_loaded_again_on_every_sync(kind, uploads, runner) -> None:
    """Control: after a move the old path's record is marked deleted (its rows went with the
    move), so the file on disk is not loaded again by the repair above."""
    src = _source(kind, uploads)
    _put(uploads, "a/c.csv", ["1,a"])
    assert run_method(runner, src)["status"] == "success"
    (uploads / "b").mkdir()
    (uploads / "a" / "c.csv").rename(uploads / "b" / "c.csv")
    assert run_method(runner, src)["status"] == "success"
    assert _records(runner) == {"a/c.csv": "deleted", "b/c.csv": "loaded"}

    later = run_method(runner, src)

    assert later.get("updated", 0) == 0 and later.get("new", 0) == 0
    assert _records(runner) == {"a/c.csv": "deleted", "b/c.csv": "loaded"}
    assert _rows(runner) == [(1, "a", "c.csv")]
