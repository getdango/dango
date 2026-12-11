"""tests/unit/test_file_source_missing_table.py

A csv / local_files source whose raw table is gone (dropped by hand, or renamed away by a full
refresh an older version stopped) while its files are still recorded as loaded:

- a plain sync never rebuilds the table from only this run's files and calls that a success: the
  recorded files' rows would be missing with nothing saying so. It fails, names the missing table
  and suggests ``--full-refresh``, which loads every file again;
- this holds whatever else changed (a moved, new, changed or failing file): with a file recorded
  as loaded and no table, a plain sync is refused before any write (WP-168), and the full refresh
  it names gives the complete table.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import duckdb
import pytest

from dango.config.models import CSVSourceConfig, DataSource, LocalFilesSourceConfig, SourceType
from dango.ingestion.dlt_runner import DltPipelineRunner
from tests.factories.partial_file_source import NAME, SCHEMA, bump_mtime, run_method, write_good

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
    """Every *.csv one folder below *directory* (so a file can move between folders)."""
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


def _drop_table(runner: DltPipelineRunner) -> None:
    conn = duckdb.connect(str(runner.duckdb_path))
    try:
        conn.execute(f"DROP TABLE {TABLE}")
    finally:
        conn.close()


def _has_table(runner: DltPipelineRunner) -> bool:
    found = _query(
        runner,
        f"SELECT count(*) FROM information_schema.tables "
        f"WHERE table_schema = '{SCHEMA}' AND table_name = '{NAME}'",
    )
    return found == [(1,)]


def _rows(runner: DltPipelineRunner) -> list[tuple]:
    return _query(runner, f"SELECT id, item, _dango_filename FROM {TABLE} ORDER BY id")


def _records(runner: DltPipelineRunner) -> dict[str, str]:
    rows = _query(runner, "SELECT file_path, status FROM _dango_file_metadata ORDER BY file_path")
    return {
        Path(path).relative_to(Path(path).parents[1]).as_posix(): status for path, status in rows
    }


def _sync(runner: DltPipelineRunner, src: DataSource, **kwargs) -> dict:
    return run_method(runner, src, **kwargs)


def _assert_names_the_missing_table(result: dict, recorded: int) -> None:
    assert result["status"] == "error"
    error = result["error"]
    assert f"{recorded} file(s) are recorded as loaded, but the table {TABLE} does not exist" in (
        error
    )
    assert f"dango sync {NAME} --full-refresh" in error


# ---- the table is gone and a recorded file is unchanged: never a partial table ----


def test_a_new_file_does_not_rebuild_the_table_without_the_recorded_files(
    kind, uploads, runner
) -> None:
    src = _source(kind, uploads)
    _put(uploads, "one/a.csv", ["1,a", "2,b"])
    _put(uploads, "one/b.csv", ["3,c"])
    assert _sync(runner, src)["status"] == "success"
    _drop_table(runner)
    _put(uploads, "one/c.csv", ["4,d"])

    result = _sync(runner, src)

    _assert_names_the_missing_table(result, recorded=2)
    assert not _has_table(runner)  # nothing loaded: no table holding only c.csv
    assert _records(runner) == {"one/a.csv": "loaded", "one/b.csv": "loaded"}
    again = _sync(runner, src)
    _assert_names_the_missing_table(again, recorded=2)

    # the fix the message names loads every file again
    assert _sync(runner, src, full_refresh=True)["status"] == "success"
    assert _rows(runner) == [
        (1, "a", "a.csv"),
        (2, "b", "a.csv"),
        (3, "c", "b.csv"),
        (4, "d", "c.csv"),
    ]


def test_a_moved_file_does_not_rebuild_the_table_without_the_recorded_files(
    kind, uploads, runner
) -> None:
    src = _source(kind, uploads)
    _put(uploads, "one/a.csv", ["1,a"])
    _put(uploads, "one/b.csv", ["2,b"])
    assert _sync(runner, src)["status"] == "success"
    _drop_table(runner)
    (uploads / "two").mkdir()
    shutil.move(uploads / "one" / "a.csv", uploads / "two" / "a.csv")

    result = _sync(runner, src)

    # both a.csv's old record and b.csv's are recorded as loaded with no row anywhere
    _assert_names_the_missing_table(result, recorded=2)
    assert not _has_table(runner)
    assert _sync(runner, src, full_refresh=True)["status"] == "success"
    assert _rows(runner) == [(1, "a", "a.csv"), (2, "b", "b.csv")]


def test_a_recorded_file_behind_a_broken_link_also_counts_as_missing(
    kind, uploads, tmp_path, runner
) -> None:
    """A link that cannot be followed keeps its earlier rows: with the table gone there are none."""
    src = _source(kind, uploads)
    target = tmp_path / "elsewhere.csv"
    write_good(target, ["1,a"])
    (uploads / "one").mkdir()
    (uploads / "one" / "a.csv").symlink_to(target)
    assert _sync(runner, src)["status"] == "success"
    _drop_table(runner)
    target.unlink()
    _put(uploads, "one/c.csv", ["4,d"])

    result = _sync(runner, src)

    _assert_names_the_missing_table(result, recorded=1)
    assert not _has_table(runner)


# ---- the table is gone and no recorded file is unchanged: still refused (WP-168) ----
# A table made from this run's files would trust every record that stays, and the ways a record can
# stay without rows keep growing (WP-162 H-a, WP-167 T1): refused before any write; the full refresh
# the message names gives the complete table.


def test_a_moved_file_is_not_deleted_by_its_own_old_record(kind, uploads, runner) -> None:
    """The old path's record would delete 'a.csv' rows: those are the rows just loaded."""
    src = _source(kind, uploads)
    _put(uploads, "one/a.csv", ["1,a"])
    assert _sync(runner, src)["status"] == "success"
    _drop_table(runner)
    (uploads / "two").mkdir()
    shutil.move(uploads / "one" / "a.csv", uploads / "two" / "a.csv")

    result = _sync(runner, src)

    _assert_names_the_missing_table(result, recorded=1)
    assert not _has_table(runner)
    assert _records(runner) == {"one/a.csv": "loaded"}
    assert _sync(runner, src, full_refresh=True)["status"] == "success"
    assert _rows(runner) == [(1, "a", "a.csv")]
    assert _records(runner) == {"two/a.csv": "loaded"}
    assert _sync(runner, src)["status"] == "success"  # nothing changed: the rows stay
    assert _rows(runner) == [(1, "a", "a.csv")]


def test_a_returning_name_is_not_deleted_by_an_old_deleted_record(kind, uploads, runner) -> None:
    src = _source(kind, uploads)
    _put(uploads, "one/a.csv", ["1,a"])
    _put(uploads, "one/b.csv", ["2,b"])
    assert _sync(runner, src)["status"] == "success"
    (uploads / "one" / "a.csv").unlink()
    (uploads / "one" / "b.csv").unlink()
    _put(uploads, "one/k.csv", ["9,k"])  # keeps the source from being emptied
    assert _sync(runner, src)["status"] == "success"
    assert _records(runner)["one/a.csv"] == "deleted"
    _drop_table(runner)
    (uploads / "one" / "k.csv").unlink()
    _put(uploads, "two/a.csv", ["3,c"])

    result = _sync(runner, src)

    _assert_names_the_missing_table(result, recorded=1)  # k.csv's record
    assert not _has_table(runner)
    assert _sync(runner, src, full_refresh=True)["status"] == "success"
    assert _rows(runner) == [(3, "c", "a.csv")]
    assert _sync(runner, src)["status"] == "success"
    assert _rows(runner) == [(3, "c", "a.csv")]


def test_every_recorded_file_changed_is_refused_and_the_full_refresh_is_complete(
    kind, uploads, runner
) -> None:
    """Each recorded file would be loaded again in this run, but a plain sync no longer rebuilds a
    missing table (one failed reload was enough to lose a file's rows, WP-162 H-a)."""
    src = _source(kind, uploads)
    a = _put(uploads, "one/a.csv", ["1,a"])
    b = _put(uploads, "one/b.csv", ["2,b"])
    assert _sync(runner, src)["status"] == "success"
    _drop_table(runner)
    _put(uploads, "one/a.csv", ["1,a", "5,e"])
    _put(uploads, "one/b.csv", ["2,b", "6,f"])
    bump_mtime(a)
    bump_mtime(b)

    result = _sync(runner, src)

    _assert_names_the_missing_table(result, recorded=2)
    assert not _has_table(runner)
    assert _sync(runner, src, full_refresh=True)["status"] == "success"
    assert _rows(runner) == [
        (1, "a", "a.csv"),
        (2, "b", "b.csv"),
        (5, "e", "a.csv"),
        (6, "f", "b.csv"),
    ]


@pytest.mark.parametrize(
    "broken",
    [b"\xff\xfe\x00garbage\x00\n", b"id,item\n2,b,extra,fields\n"],
    ids=["not-utf8", "too-many-fields"],
)
def test_a_recorded_file_that_fails_to_reload_loads_again_once_restored(
    kind, uploads, runner, tmp_path, broken
) -> None:
    """Every recorded file changed and b.csv fails: no table is rebuilt without b.csv's rows
    (refused, records unchanged). Restored from a backup that keeps its size and mtime (cp -p,
    rsync -a, unzip), the sync is still refused while the table is missing, never a success
    without b.csv; the full refresh it names loads every file."""
    src = _source(kind, uploads)
    a = _put(uploads, "one/a.csv", ["1,a"])
    b = _put(uploads, "one/b.csv", ["2,b"])
    assert _sync(runner, src)["status"] == "success"
    backup = tmp_path / "b_backup.csv"
    shutil.copy2(b, backup)
    _drop_table(runner)
    _put(uploads, "one/a.csv", ["1,a", "11,k"])
    bump_mtime(a)
    b.write_bytes(broken)
    bump_mtime(b)

    failed = _sync(runner, src)

    _assert_names_the_missing_table(failed, recorded=2)
    assert not _has_table(runner)
    assert _records(runner) == {"one/a.csv": "loaded", "one/b.csv": "loaded"}

    shutil.copy2(backup, b)  # the user's restore keeps the original size and mtime
    result = _sync(runner, src)

    _assert_names_the_missing_table(result, recorded=2)
    assert _sync(runner, src, full_refresh=True)["status"] == "success"
    assert _rows(runner) == [(1, "a", "a.csv"), (2, "b", "b.csv"), (11, "k", "a.csv")]
    assert _records(runner)["one/b.csv"] in ("loaded", "updated")
    assert _sync(runner, src)["status"] == "success"
    assert _rows(runner) == [(1, "a", "a.csv"), (2, "b", "b.csv"), (11, "k", "a.csv")]


def test_a_failed_reload_into_an_existing_table_keeps_its_rows_and_record(
    kind, uploads, runner, tmp_path
) -> None:
    """Control: with the table present, a file that fails to reload keeps its earlier rows, so
    its record stays as it was; restored with its old mtime it is unchanged, never loaded twice."""
    src = _source(kind, uploads)
    _put(uploads, "one/a.csv", ["1,a"])
    b = _put(uploads, "one/b.csv", ["2,b"])
    assert _sync(runner, src)["status"] == "success"
    backup = tmp_path / "b_backup.csv"
    shutil.copy2(b, backup)
    b.write_bytes(b"\xff\xfe\x00garbage\x00\n")
    bump_mtime(b)

    assert _sync(runner, src)["status"] in ("partial", "error")
    assert _records(runner) == {"one/a.csv": "loaded", "one/b.csv": "loaded"}
    assert _rows(runner) == [(1, "a", "a.csv"), (2, "b", "b.csv")]

    shutil.copy2(backup, b)
    assert _sync(runner, src)["status"] == "success"
    assert _rows(runner) == [(1, "a", "a.csv"), (2, "b", "b.csv")]


def test_a_first_sync_beside_an_excel_lock_file_loads(kind, uploads, runner) -> None:
    """Control: a lock file left out of the listing was never loaded, so it has no rows to miss."""
    src = _source(kind, uploads)
    _put(uploads, "one/a.csv", ["1,a"])
    (uploads / "one" / "~$a.csv").write_text("lock", encoding="utf-8")

    result = _sync(runner, src)

    assert result["status"] == "success", result.get("error")
    assert _rows(runner) == [(1, "a", "a.csv")]
