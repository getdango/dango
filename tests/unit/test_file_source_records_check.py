"""tests/unit/test_file_source_records_check.py

A plain csv / local_files sync trusts the file records (``_dango_file_metadata``): a file recorded
as loaded and unchanged is skipped. When the rows no longer match those records (rows deleted or
added by hand, a table dropped by hand, an interrupted or failed delete of an older version) the sync
is refused before anything is written and names the file(s) and ``--full-refresh``, which always
gets the source out of that state. Rows are deleted by file name only for the one live record that
owns the name: a record already marked ``deleted`` never deletes rows (WP-167 T1, T2).

A header-only file beside loaded files does not make every later sync an error (WP-167 Z1).
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from unittest.mock import patch

import duckdb
import pytest

from dango.config.models import CSVSourceConfig, DataSource, LocalFilesSourceConfig, SourceType
from dango.ingestion.csv_loader import CSVLoader
from dango.ingestion.dlt_runner import DltPipelineRunner
from tests.factories.partial_file_source import NAME, SCHEMA, bump_mtime, run_method, write_good

pytestmark = pytest.mark.unit

TABLE = f"{SCHEMA}.{NAME}"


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


def _write_db(runner: DltPipelineRunner, sql: str) -> None:
    conn = duckdb.connect(str(runner.duckdb_path))
    try:
        conn.execute(sql)
    finally:
        conn.close()


def _has_table(runner: DltPipelineRunner) -> bool:
    found = _query(
        runner,
        "SELECT count(*) FROM information_schema.tables "
        f"WHERE table_schema = '{SCHEMA}' AND table_name = '{NAME}'",
    )
    return found == [(1,)]


def _rows(runner: DltPipelineRunner) -> list[tuple]:
    return _query(runner, f"SELECT id, _dango_filename FROM {TABLE} ORDER BY id, _dango_filename")


def _records(runner: DltPipelineRunner, root: Path) -> dict[str, tuple[str, int]]:
    rows = _query(runner, "SELECT file_path, status, rows_loaded FROM _dango_file_metadata")
    return {Path(os.path.relpath(p, root)).as_posix(): (s, n) for p, s, n in rows}


def _assert_refused(result: dict, names: list[str], root: Path) -> None:
    """A refusal before any write that names the files and the full refresh, and no path."""
    assert result["status"] == "error", result
    error = result["error"]
    assert f"dango sync {NAME} --full-refresh" in error
    for name in names:
        assert name in error
    assert str(root) not in error and str(root.parent) not in error


def _refresh_heals(runner: DltPipelineRunner, src: DataSource, expected: list[tuple]) -> None:
    """The way out the refusal names works, and the next plain sync succeeds."""
    refreshed = run_method(runner, src, full_refresh=True)
    assert refreshed["status"] == "success", refreshed.get("error")
    assert _rows(runner) == expected
    again = run_method(runner, src)
    assert again["status"] == "success", again.get("error")
    assert _rows(runner) == expected


# ---- rows changed outside a sync: refused, nothing written, full refresh heals ----


def test_rows_deleted_by_hand_are_refused_until_a_full_refresh(kind, src_dir, runner) -> None:
    src = _source(kind, src_dir)
    _put(src_dir, "a.csv", ["1,a", "2,b"])
    _put(src_dir, "b.csv", ["3,c"])
    assert run_method(runner, src)["status"] == "success"
    _write_db(runner, f"DELETE FROM {TABLE} WHERE id = 1")
    _put(src_dir, "c.csv", ["4,d"])  # a new file is not loaded by a refused sync
    before = _records(runner, src_dir)

    result = run_method(runner, src)

    _assert_refused(result, ["a.csv"], src_dir)
    assert "b.csv" not in result["error"]
    assert _rows(runner) == [(2, "a.csv"), (3, "b.csv")]
    assert _records(runner, src_dir) == before
    _assert_refused(run_method(runner, src), ["a.csv"], src_dir)  # every sync until it is fixed
    _refresh_heals(runner, src, [(1, "a.csv"), (2, "a.csv"), (3, "b.csv"), (4, "c.csv")])


def test_rows_added_by_hand_are_refused_until_a_full_refresh(kind, src_dir, runner) -> None:
    src = _source(kind, src_dir)
    _put(src_dir, "a.csv", ["1,a"])
    assert run_method(runner, src)["status"] == "success"
    _write_db(
        runner, f"INSERT INTO {TABLE} SELECT * REPLACE ('zz.csv' AS _dango_filename) FROM {TABLE}"
    )
    _write_db(runner, f"INSERT INTO {TABLE} SELECT * FROM {TABLE} WHERE _dango_filename = 'a.csv'")

    result = run_method(runner, src)

    _assert_refused(result, ["a.csv", "zz.csv"], src_dir)
    assert len(_rows(runner)) == 3
    _refresh_heals(runner, src, [(1, "a.csv")])


def test_a_missing_table_is_refused_even_when_every_recorded_file_changed(
    kind, src_dir, runner
) -> None:
    """A table made from this run's files would trust every record that stays: refused instead."""
    src = _source(kind, src_dir)
    a = _put(src_dir, "a.csv", ["1,a"])
    _put(src_dir, "b/x.csv", ["2,b"])
    assert run_method(runner, src)["status"] == "success"
    _write_db(runner, f"DROP TABLE {TABLE}")
    _put(src_dir, "a.csv", ["1,a", "5,e"])
    bump_mtime(a)
    shutil.move(src_dir / "b" / "x.csv", src_dir / "x.csv")

    result = run_method(runner, src)

    _assert_refused(result, [], src_dir)
    assert f"the table {TABLE} does not exist" in result["error"]
    assert not _has_table(runner)
    _refresh_heals(runner, src, [(1, "a.csv"), (2, "x.csv"), (5, "a.csv")])


# ---- WP-167 T1: the table is gone and a protected file's record stays loaded ----


@pytest.mark.parametrize("variant", ["dangling-link", "unreadable-copy", "failed-record-update"])
def test_a_lost_table_never_leads_to_a_success_without_a_files_rows(
    kind, src_dir, runner, tmp_path, variant
) -> None:
    _put(src_dir, "a.csv", ["1,a", "2,a"])
    _put(src_dir, "b/x.csv", ["10,x", "11,x", "12,x"])
    assert run_method(runner, _source(kind, src_dir))["status"] == "success"
    _write_db(runner, f"DROP TABLE {TABLE}")
    a = _put(src_dir, "a.csv", ["1,a", "2,a", "3,a"])
    bump_mtime(a)
    keep = tmp_path / "elsewhere.csv"
    narrow = _source(kind, src_dir, "*.csv")
    if variant == "dangling-link":
        (src_dir / "x.csv").symlink_to(tmp_path / "nowhere.csv")
        first = run_method(runner, narrow)
        (src_dir / "x.csv").unlink()
    elif variant == "unreadable-copy":
        shutil.move(src_dir / "b" / "x.csv", keep)
        (src_dir / "c").mkdir()
        (src_dir / "c" / "x.csv").write_bytes(b"id,item\n20,\xff\n")
        first = run_method(runner, _source(kind, src_dir))
        (src_dir / "c" / "x.csv").unlink()
        shutil.move(keep, src_dir / "b" / "x.csv")
    else:
        failing = staticmethod(lambda *a, **k: (_ for _ in ()).throw(duckdb.IOException("disk")))
        with patch.object(CSVLoader, "_mark_deleted", failing):
            first = run_method(runner, narrow)

    # the first sync after the loss: never a table rebuilt without x.csv's rows
    _assert_refused(first, [], src_dir)
    assert not _has_table(runner)
    _assert_refused(run_method(runner, _source(kind, src_dir)), [], src_dir)
    a_rows = [(1, "a.csv"), (2, "a.csv"), (3, "a.csv")]
    _refresh_heals(
        runner, _source(kind, src_dir), [*a_rows, (10, "x.csv"), (11, "x.csv"), (12, "x.csv")]
    )


# ---- WP-167 T2: a record already marked deleted deletes rows by name again ----


class _FailRecordUpdate:
    """The loader's connection with the record update raising *error* (one file's delete only)."""

    def __init__(self, inner, error: BaseException):
        self._inner, self._error = inner, error

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def execute(self, sql, *args, **kwargs):
        if sql.lstrip().upper().startswith("UPDATE _DANGO_FILE_METADATA"):
            raise self._error
        return self._inner.execute(sql, *args, **kwargs)


@pytest.mark.parametrize(
    "error", [duckdb.IOException("injected disk error"), KeyboardInterrupt()], ids=["io", "ctrl-c"]
)
def test_a_deleted_record_never_deletes_the_rows_of_a_live_file(
    kind, src_dir, runner, error
) -> None:
    _put(src_dir, "top.csv", ["1,t"])
    _put(src_dir, "a/x.csv", ["10,x", "11,x", "12,x"])
    wide, narrow = _source(kind, src_dir), _source(kind, src_dir, "*.csv")
    assert run_method(runner, wide)["status"] == "success"
    (src_dir / "b").mkdir()
    os.rename(src_dir / "a" / "x.csv", src_dir / "b" / "x.csv")
    assert run_method(runner, wide)["status"] == "success"
    assert _records(runner, src_dir)["a/x.csv"][0] == "deleted"
    real = CSVLoader._delete_file_data

    def failing(self, conn, filepath, *args, **kwargs):
        if filepath.endswith(os.path.join("b", "x.csv")):
            conn = _FailRecordUpdate(conn, error)
        return real(self, conn, filepath, *args, **kwargs)

    with patch.object(CSVLoader, "_delete_file_data", failing):
        stopped = run_method(runner, narrow)  # b/x.csv is no longer picked up; its delete fails

    assert stopped["status"] in ("partial", "interrupted"), stopped
    # its rows are where its record says they are: kept, as the result says
    assert _rows(runner) == [(1, "top.csv"), (10, "x.csv"), (11, "x.csv"), (12, "x.csv")]
    back = run_method(runner, wide)
    assert back["status"] == "success", back.get("error")
    assert _rows(runner) == [(1, "top.csv"), (10, "x.csv"), (11, "x.csv"), (12, "x.csv")]


# ---- delete by name: only for the one live record that owns the name ----


def _table_with(conn, records: list[tuple[str, str, int]], rows: dict[str, int]) -> None:
    conn.execute(f"CREATE SCHEMA {SCHEMA}")
    conn.execute(f"CREATE TABLE {TABLE} (id INTEGER, _dango_filename VARCHAR)")
    CSVLoader(Path("."), Path("x"))._setup_metadata_table(conn)
    for name, count in rows.items():
        for i in range(count):
            conn.execute(f"INSERT INTO {TABLE} VALUES (?, ?)", [i, name])
    for path, status, loaded in records:
        conn.execute(
            "INSERT INTO _dango_file_metadata (source_name, file_path, rows_loaded, status) "
            "VALUES (?, ?, ?, ?)",
            [NAME, path, loaded, status],
        )


@pytest.mark.parametrize(
    ("records", "delete_for", "allowed"),
    [
        ([("/s/a/x.csv", "loaded", 2), ("/s/b/x.csv", "loaded", 3)], "/s/a/x.csv", False),
        ([("/s/a/x.csv", "deleted", 2), ("/s/b/x.csv", "loaded", 5)], "/s/a/x.csv", False),
        ([("/s/a/x.csv", "loaded", 5), ("/s/b/x.csv", "deleted", 3)], "/s/a/x.csv", True),
        ([("/s/a/x.csv", "updated", 5)], "/s/a/x.csv", True),
    ],
    ids=["two-live-records", "for-a-deleted-record", "own-live-record", "updated-record"],
)
def test_rows_are_deleted_by_name_only_for_the_live_record_that_owns_them(
    tmp_path, records, delete_for, allowed
) -> None:
    conn = duckdb.connect(str(tmp_path / "w.duckdb"))
    try:
        _table_with(conn, records, {"x.csv": 5, "y.csv": 1})
        loader = CSVLoader(tmp_path, tmp_path / "w.duckdb")
        conn.execute("BEGIN TRANSACTION")
        assert loader._delete_file_data(conn, delete_for, TABLE, NAME) is allowed
        conn.execute("COMMIT")
        left = conn.execute(f"SELECT _dango_filename, count(*) FROM {TABLE} GROUP BY 1").fetchall()
        assert dict(left) == ({"y.csv": 1} if allowed else {"x.csv": 5, "y.csv": 1})
        status = conn.execute(
            "SELECT status FROM _dango_file_metadata WHERE file_path = ?", [delete_for]
        ).fetchone()[0]
        assert status == ("deleted" if allowed else {p: s for p, s, _n in records}[delete_for])
    finally:
        conn.close()


def test_a_reload_never_deletes_the_rows_of_another_live_record_of_its_name(
    src_dir, runner
) -> None:
    """The reload's delete by name goes through the same rule: another live record of the name
    (one the reload does not replace) keeps the reload from deleting, and the file fails by name."""
    a = _put(src_dir, "a/x.csv", ["10,x", "11,x"])
    src = _source("csv", src_dir)
    assert run_method(runner, src)["status"] == "success"
    _write_db(
        runner,
        "INSERT INTO _dango_file_metadata (source_name, file_path, rows_loaded, status) "
        f"VALUES ('{NAME}', '{src_dir / 'b' / 'x.csv'}', 0, 'loaded')",
    )
    _put(src_dir, "a/x.csv", ["20,x"])
    bump_mtime(a)
    loader = CSVLoader(runner.project_root, runner.duckdb_path)
    conn = duckdb.connect(str(runner.duckdb_path))
    try:
        assert (
            loader._reload_updated_file(conn, str(a), TABLE, NAME, skip_schema_check=True) is False
        )
    finally:
        conn.close()

    assert [f["file"] for f in loader.failed_files] == ["x.csv"]
    assert "same name" in loader.failed_files[0]["reason"]
    assert _rows(runner) == [(10, "x.csv"), (11, "x.csv")]
    # once the other path is one it replaces, the same reload goes through
    conn = duckdb.connect(str(runner.duckdb_path))
    try:
        assert loader._reload_updated_file(
            conn,
            str(a),
            TABLE,
            NAME,
            skip_schema_check=True,
            replaces=[str(src_dir / "b" / "x.csv")],
        )
    finally:
        conn.close()
    assert _rows(runner) == [(20, "x.csv")]


def test_a_new_copy_that_cannot_replace_the_old_record_keeps_both_files_rows(
    kind, src_dir, runner
) -> None:
    """The moved copy loads without taking over the old path's rows (its rows could not be counted
    first): the old path's name-delete would take the new copy's rows too, so it is refused."""
    _put(src_dir, "a/x.csv", ["10,x", "11,x"])
    _put(src_dir, "k.csv", ["1,k"])
    src = _source(kind, src_dir)
    assert run_method(runner, src)["status"] == "success"
    (src_dir / "b").mkdir()
    os.rename(src_dir / "a" / "x.csv", src_dir / "b" / "x.csv")

    with patch.object(CSVLoader, "_has_rows", return_value=False):
        moved = run_method(runner, src)

    assert moved["status"] == "partial", moved
    assert [f["file"] for f in moved["failed_files"]] == ["x.csv"]
    assert (10, "x.csv") in _rows(runner)
    repaired = run_method(runner, src)  # the gone record's rows go when the copy loads again
    assert repaired["status"] == "success", repaired.get("error")
    assert _rows(runner) == [(1, "k.csv"), (10, "x.csv"), (11, "x.csv")]
    assert run_method(runner, src)["status"] == "success"


# ---- no file left: the refusal names a way out that works ----


def test_with_no_file_left_the_refusal_offers_emptying_and_that_empties(
    kind, src_dir, runner
) -> None:
    src = _source(kind, src_dir)
    _put(src_dir, "a.csv", ["1,a", "2,a"])
    assert run_method(runner, src)["status"] == "success"
    _write_db(
        runner, f"INSERT INTO {TABLE} SELECT * REPLACE ('zz.csv' AS _dango_filename) FROM {TABLE}"
    )
    (src_dir / "a.csv").unlink()

    refused = run_method(runner, src)

    _assert_refused(refused, ["zz.csv"], src_dir)
    assert f"dango sync {NAME} --allow-empty-replace" in refused["error"]
    assert len(_rows(runner)) == 4
    emptied = run_method(runner, src, allow_empty_replace=True)
    assert emptied["status"] == "success", emptied.get("error")
    assert _rows(runner) == []
    assert {s for s, _n in _records(runner, src_dir).values()} == {"deleted"}
    _put(src_dir, "a.csv", ["7,a"])
    assert run_method(runner, src)["status"] == "success"
    assert _rows(runner) == [(7, "a.csv")]


# ---- WP-167 Z1: a header-only file beside loaded files ----


@pytest.mark.parametrize("empty", [b"id,item\n", b""], ids=["header-only", "zero-bytes"])
def test_an_empty_file_beside_loaded_files_does_not_make_every_sync_an_error(
    kind, src_dir, runner, empty
) -> None:
    src = _source(kind, src_dir)
    _put(src_dir, "a.csv", ["1,a", "2,b"])
    assert run_method(runner, src)["status"] == "success"
    (src_dir / "empty.csv").write_bytes(empty)

    for _ in range(3):
        result = run_method(runner, src)
        assert result["status"] == "success", result.get("error")
        assert result.get("empty_files") == ["empty.csv"]
    assert _rows(runner) == [(1, "a.csv"), (2, "a.csv")]


def test_a_first_sync_of_only_an_empty_file_is_still_an_error(kind, src_dir, runner) -> None:
    """Control (BUG-169): nothing at all was loaded, so the sync says so."""
    (src_dir / "empty.csv").write_bytes(b"id,item\n")

    result = run_method(runner, _source(kind, src_dir))

    assert result["status"] == "error"
