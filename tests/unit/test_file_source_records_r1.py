"""tests/unit/test_file_source_records_r1.py

WP-168 review r1 on the records check of a plain csv / local_files sync (``file_records.py``):

- F1: a ``raw_<name>.<name>`` table without ``_dango_filename`` (left by a removed non-file source,
  or made by hand) gets the loader's own schema message, not DuckDB's Binder Error.
- F2: 1.0.14 deleted a removed file's rows and marked its record deleted in two statements; a Ctrl+C
  between them left the file gone, its rows gone and its record loaded. The next sync retires the
  record (its rows are gone with the file) instead of refusing every sync. A name whose file is
  still there (listed, kept or a duplicate path) is never left out of the check.
- F3: when the source shares its dataset with another source, the refusal says that its full
  refresh is refused too until they are separated.
- F4: with no listed file but a kept one, ``--allow-empty-replace`` never empties the table; and
  emptying removes rows with no file name too.
"""

from __future__ import annotations

import os
from pathlib import Path

import duckdb
import pytest

from dango.config.models import CSVSourceConfig, DataSource, LocalFilesSourceConfig, SourceType
from dango.ingestion.dlt_runner import DltPipelineRunner
from tests.factories.dlt_state_projects import isolate_home, project
from tests.factories.full_refresh_runs import entry_of, error_of, source_of
from tests.factories.partial_file_source import NAME, SCHEMA, run_method, write_good
from tests.factories.shared_dataset_runs import file_entry_of, file_source, sync_tables, write_ids

pytestmark = pytest.mark.unit

TABLE = f"{SCHEMA}.{NAME}"
DISAGREE = "file_records_disagree"


@pytest.fixture(params=["csv", "local_files"])
def kind(request) -> str:
    return request.param


@pytest.fixture
def src_dir(tmp_path: Path) -> Path:
    d = tmp_path / "src"
    d.mkdir()
    return d


@pytest.fixture
def runner(tmp_path: Path) -> DltPipelineRunner:
    return DltPipelineRunner(tmp_path)


def _source(kind: str, directory: Path, pattern: str = "**/*.csv") -> DataSource:
    if kind == "csv":
        csv = CSVSourceConfig(directory=directory, file_pattern=pattern)
        return DataSource(name=NAME, type=SourceType.CSV, csv=csv)
    files = LocalFilesSourceConfig(directory=directory, file_pattern=pattern)
    return DataSource(name=NAME, type=SourceType.LOCAL_FILES, local_files=files)


def _put(root: Path, relative: str, rows: list[str]) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    return write_good(path, rows)


def _query(runner: DltPipelineRunner, sql: str) -> list[tuple]:
    conn = duckdb.connect(str(runner.duckdb_path), config={"access_mode": "read_only"})
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def _write_db(runner: DltPipelineRunner, *sql: str) -> None:
    conn = duckdb.connect(str(runner.duckdb_path))
    try:
        for statement in sql:
            conn.execute(statement)
    finally:
        conn.close()


def _rows(runner: DltPipelineRunner) -> list[tuple]:
    return _query(runner, f"SELECT id, _dango_filename FROM {TABLE} ORDER BY id, _dango_filename")


def _status(runner: DltPipelineRunner, root: Path) -> dict[str, str]:
    rows = _query(runner, "SELECT file_path, status FROM _dango_file_metadata")
    return {os.path.relpath(p, root): s for p, s in rows}


def _refused(result: dict, name: str) -> None:
    assert result["status"] == "error", result
    assert result.get("error_type") == DISAGREE, result
    assert name in result["error"]


# ---- F1: a table at raw_<name>.<name> that the file loader did not make ----


def test_a_table_without_the_file_name_column_is_refused_by_name(kind, src_dir, runner) -> None:
    _write_db(
        runner,
        f"CREATE SCHEMA {SCHEMA}",
        f"CREATE TABLE {TABLE} (id INTEGER, item VARCHAR, _dlt_id VARCHAR, _dlt_load_id VARCHAR)",
        f"INSERT INTO {TABLE} VALUES (1, 'x', 'a', 'b')",
    )
    _put(src_dir, "a.csv", ["1,a", "2,b"])

    result = run_method(runner, _source(kind, src_dir))

    assert result["status"] == "error", result
    assert "was not made by Dango's file loader" in result["error"]
    assert TABLE in result["error"]
    assert _query(runner, f"SELECT count(*) FROM {TABLE}") == [(1,)]


# ---- F2: an older version's delete stopped between the rows and the record ----


def _deleted_rows_left_record(kind: str, src_dir: Path, runner: DltPipelineRunner) -> DataSource:
    """a.csv and b.csv loaded; b.csv's rows deleted by name with its record still loaded."""
    src = _source(kind, src_dir)
    _put(src_dir, "a.csv", ["1,a", "2,a"])
    _put(src_dir, "b.csv", ["3,b", "4,b"])
    assert run_method(runner, src)["status"] == "success"
    _write_db(runner, f"DELETE FROM {TABLE} WHERE _dango_filename = 'b.csv'")
    return src


def test_a_gone_file_whose_rows_an_older_delete_removed_is_retired(kind, src_dir, runner) -> None:
    src = _deleted_rows_left_record(kind, src_dir, runner)
    (src_dir / "b.csv").unlink()

    result = run_method(runner, src)

    assert result["status"] == "success", result.get("error")
    assert _rows(runner) == [(1, "a.csv"), (2, "a.csv")]
    assert _status(runner, src_dir) == {"a.csv": "loaded", "b.csv": "deleted"}
    assert run_method(runner, src)["status"] == "success"


def test_a_name_whose_file_is_still_listed_is_checked(kind, src_dir, runner) -> None:
    """Control: b.csv is still in the folder, so its missing rows are refused."""
    src = _deleted_rows_left_record(kind, src_dir, runner)

    _refused(run_method(runner, src), "b.csv")
    assert _rows(runner) == [(1, "a.csv"), (2, "a.csv")]


def test_a_name_whose_file_is_still_there_elsewhere_is_checked(kind, src_dir, runner) -> None:
    """Control: b.csv moved to another folder (same name, now on disk there): not a gone name."""
    src = _deleted_rows_left_record(kind, src_dir, runner)
    (src_dir / "x").mkdir()
    os.rename(src_dir / "b.csv", src_dir / "x" / "b.csv")

    _refused(run_method(runner, src), "b.csv")
    assert _rows(runner) == [(1, "a.csv"), (2, "a.csv")]


def test_a_name_whose_file_is_kept_is_checked(kind, src_dir, runner, tmp_path) -> None:
    """Control: b.csv is a link that cannot be followed (kept, never deleted): still checked."""
    src = _deleted_rows_left_record(kind, src_dir, runner)
    (src_dir / "b.csv").unlink()
    (src_dir / "b.csv").symlink_to(tmp_path / "nowhere.csv")

    _refused(run_method(runner, src), "b.csv")
    assert _rows(runner) == [(1, "a.csv"), (2, "a.csv")]


def test_a_name_whose_path_is_a_duplicate_is_checked(kind, src_dir, runner) -> None:
    """Control: b.csv is now a link to another match (a duplicate path): still checked."""
    src = _deleted_rows_left_record(kind, src_dir, runner)
    (src_dir / "b.csv").unlink()
    (src_dir / "b.csv").symlink_to(src_dir / "a.csv")

    _refused(run_method(runner, src), "b.csv")
    assert _rows(runner) == [(1, "a.csv"), (2, "a.csv")]


# ---- F4: --allow-empty-replace with a kept file, and rows with no file name ----


def test_a_kept_file_stops_allow_empty_replace_from_emptying(
    kind, src_dir, runner, tmp_path
) -> None:
    src = _source(kind, src_dir)
    _put(src_dir, "a.csv", ["1,a", "2,a"])
    target = _put(tmp_path, "t.csv", ["5,l", "6,l"])
    (src_dir / "l.csv").symlink_to(target)
    assert run_method(runner, src)["status"] == "success"
    _write_db(runner, f"DELETE FROM {TABLE} WHERE id = 5")
    (src_dir / "a.csv").unlink()
    target.unlink()

    result = run_method(runner, src, allow_empty_replace=True)

    _refused(result, "l.csv")
    assert "--allow-empty-replace" not in result["error"]
    assert _rows(runner) == [(1, "a.csv"), (2, "a.csv"), (6, "l.csv")]


def test_emptying_also_removes_rows_with_no_file_name(kind, src_dir, runner) -> None:
    src = _source(kind, src_dir)
    _put(src_dir, "a.csv", ["1,a"])
    assert run_method(runner, src)["status"] == "success"
    _write_db(runner, f"INSERT INTO {TABLE} (id) VALUES (9)")
    (src_dir / "a.csv").unlink()

    emptied = run_method(runner, src, allow_empty_replace=True)

    assert emptied["status"] == "success", emptied.get("error")
    assert _query(runner, f"SELECT count(*) FROM {TABLE}") == [(0,)]
    _put(src_dir, "b.csv", ["7,b"])
    after = run_method(runner, src)
    assert after["status"] == "success", after.get("error")
    assert _rows(runner) == [(7, "b.csv")]


# ---- F3: a dataset shared with another source ----


def test_the_refusal_says_when_the_dataset_is_shared(monkeypatch, tmp_path) -> None:
    isolate_home(monkeypatch, tmp_path / "home")
    root = project(tmp_path, "p", file_entry_of("csv", "f"), entry_of("dlt_native", "a", "raw_f"))
    write_ids(root, "f", [100, 101])
    assert not sync_tables(root, [source_of("dlt_native", "a", "raw_f")], {"a": {"other": [1]}})[
        "failed_count"
    ]
    assert not sync_tables(root, [file_source("csv", "f")], {})["failed_count"]
    conn = duckdb.connect(str(root / "data" / "warehouse.duckdb"))
    try:
        conn.execute("DELETE FROM raw_f.f WHERE id = 100")
    finally:
        conn.close()

    error = error_of(sync_tables(root, [file_source("csv", "f")], {}), "f")

    assert "do not match the files recorded" in error
    assert "shares the dataset raw_f" in error
    assert "Give 'a' a dataset_name of its own" in error


def test_the_last_file_gone_with_its_rows_is_retired(kind, src_dir, runner) -> None:
    """The older version's interrupted delete of the only file: nothing left to refuse over."""
    src = _source(kind, src_dir)
    _put(src_dir, "b.csv", ["3,b"])
    assert run_method(runner, src)["status"] == "success"
    _write_db(runner, f"DELETE FROM {TABLE}")
    (src_dir / "b.csv").unlink()

    result = run_method(runner, src)

    assert result["status"] == "success", result.get("error")
    assert _status(runner, src_dir) == {"b.csv": "deleted"}
    assert _rows(runner) == []


def test_an_unshared_dataset_adds_no_note(monkeypatch, tmp_path) -> None:
    isolate_home(monkeypatch, tmp_path / "home")
    root = project(tmp_path, "p", file_entry_of("csv", "f"), entry_of("dlt_native", "a", "raw_a"))
    write_ids(root, "f", [100, 101])
    assert not sync_tables(root, [file_source("csv", "f")], {})["failed_count"]
    conn = duckdb.connect(str(root / "data" / "warehouse.duckdb"))
    try:
        conn.execute("DELETE FROM raw_f.f WHERE id = 100")
    finally:
        conn.close()

    error = error_of(sync_tables(root, [file_source("csv", "f")], {}), "f")

    assert "do not match the files recorded" in error
    assert "shares the dataset" not in error
