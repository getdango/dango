"""tests/unit/test_file_load_temp_leftover_rows.py

An old `_temp_*` file-load copy is removed only when every row of it is already in the source's table.
"""

from __future__ import annotations

import time
from pathlib import Path

import duckdb
import pytest

from tests.factories.file_load_leftovers import (
    NAME,
    SCHEMA,
    load_second,
    make_project,
    old_loader_copy,
)
from tests.factories.file_load_leftovers import main_tables as _main_tables
from tests.factories.file_load_leftovers import sql as _sql
from tests.factories.file_load_leftovers import sync as _sync

pytestmark = pytest.mark.unit


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return make_project(tmp_path)


# --- Only a copy whose every row is already in the source's table is removed --------------------


def test_a_users_copy_of_one_files_rows_named_after_its_load_second_is_kept(root: Path) -> None:
    assert _sync(root)["status"] == "success"
    copy = f"_temp_{NAME}_{load_second(root, 'a.csv')}"  # looks exactly like one load's copy
    _sql(
        root,
        f"CREATE TABLE main.{copy} AS SELECT * FROM {SCHEMA}.{NAME} "
        "WHERE _dango_filename = 'a.csv'",
    )
    (root / "uploads" / "a.csv").write_text("id,item\n1,CHANGED\n2,CHANGED\n", encoding="utf-8")

    assert _sync(root)["status"] == "success"

    assert f"main.{copy}" in _main_tables(root)
    assert _sql(root, f"SELECT item FROM main.{copy} ORDER BY id") == [("a",), ("b",)]


def test_a_users_copy_of_a_one_file_sources_table_made_at_once_is_kept(root: Path) -> None:
    (root / "uploads" / "b.csv").unlink()
    assert _sync(root)["status"] == "success"
    copy = f"_temp_{NAME}_{load_second(root, 'a.csv')}"  # copied in the second of the load
    _sql(root, f"CREATE TABLE main.{copy} AS SELECT * FROM {SCHEMA}.{NAME}")
    (root / "uploads" / "a.csv").write_text("id,item\n1,CHANGED\n", encoding="utf-8")

    assert _sync(root)["status"] == "success"

    assert f"main.{copy}" in _main_tables(root)
    assert _sql(root, f"SELECT COUNT(*) FROM main.{copy}") == [(2,)]


def test_the_old_loaders_statement_on_another_folders_file_is_kept(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _sync(root)["status"] == "success"
    elsewhere = root / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "a.csv").write_text("id,item\n7,never loaded\n", encoding="utf-8")
    copy = f"_temp_{NAME}_{int(time.time())}"
    old_loader_copy(root, copy, f"SELECT * FROM read_csv('{(elsewhere / 'a.csv').as_posix()}')")
    capsys.readouterr()

    assert _sync(root)["status"] == "success"

    assert _sql(root, f"SELECT id, item FROM main.{copy}") == [(7, "never loaded")]
    out = " ".join(capsys.readouterr().out.split())
    assert copy in out and "DROP TABLE" in out  # looks like Dango's: the note says how to delete


def test_a_copy_with_one_row_that_is_not_in_the_sources_table_is_kept_with_a_note(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _sync(root)["status"] == "success"
    copy = f"_temp_{NAME}_{int(time.time())}"
    data = (root / "uploads" / "a.csv").as_posix()
    old_loader_copy(root, copy, f"SELECT * FROM read_csv('{data}') UNION ALL SELECT 99, 'extra'")
    capsys.readouterr()

    assert _sync(root)["status"] == "success"

    assert _sql(root, f"SELECT COUNT(*) FROM main.{copy}") == [(3,)]
    out = " ".join(capsys.readouterr().out.split())
    assert copy in out and "DROP TABLE" in out


@pytest.mark.parametrize(
    "text",
    ["id,item\n1,\n2,b\n", "id,item\n1,a\n1,a\n2,b\n"],
    ids=["empty-cell", "repeated-row"],
)
def test_a_real_leftover_of_a_file_with_empty_cells_or_repeated_rows_is_removed(
    root: Path, text: str
) -> None:
    (root / "uploads" / "b.csv").unlink()
    (root / "uploads" / "a.csv").write_text(text, encoding="utf-8")
    assert _sync(root)["status"] == "success"
    copy = f"_temp_{NAME}_{int(time.time())}"
    old_loader_copy(
        root, copy, f"SELECT * FROM read_csv('{(root / 'uploads' / 'a.csv').as_posix()}')"
    )

    assert _sync(root)["status"] == "success"

    assert f"main.{copy}" not in _main_tables(root)


@pytest.mark.parametrize(
    "rows_sql",
    [
        "SELECT * FROM read_csv('{a}') UNION ALL SELECT 1, 'a'",  # a row once more than loaded
        "SELECT id, upper(item) AS item FROM read_csv('{a}')",  # 'A' is not 'a'
        "SELECT id::VARCHAR AS id, item FROM read_csv('{a}')",  # '1' is not the number 1
        "SELECT *, 0 AS extra FROM read_csv('{a}')",  # a column the source's table lacks
    ],
    ids=["one-more-copy", "case", "type", "extra-column"],
)
def test_a_copy_that_differs_from_the_sources_rows_is_kept(root: Path, rows_sql: str) -> None:
    assert _sync(root)["status"] == "success"
    copy = f"_temp_{NAME}_{int(time.time())}"
    old_loader_copy(root, copy, rows_sql.format(a=(root / "uploads" / "a.csv").as_posix()))

    assert _sync(root)["status"] == "success"

    assert f"main.{copy}" in _main_tables(root)


def test_a_name_with_a_huge_number_is_kept_and_does_not_stop_the_clean_up(root: Path) -> None:
    assert _sync(root)["status"] == "success"
    huge = f"_temp_{NAME}_1{'0' * 400}"  # sorts before the real leftover
    real = f"_temp_{NAME}_{int(time.time())}"
    data = (root / "uploads" / "a.csv").as_posix()
    old_loader_copy(root, huge, f"SELECT * FROM read_csv('{data}')")
    old_loader_copy(root, real, f"SELECT * FROM read_csv('{data}')")

    assert _sync(root)["status"] == "success"

    assert f"main.{huge}" in _main_tables(root)
    assert f"main.{real}" not in _main_tables(root)


def test_a_copy_of_two_loaded_files_rows_is_kept(root: Path) -> None:
    assert _sync(root)["status"] == "success"
    copy = f"_temp_{NAME}_{int(time.time())}"
    a, b = ((root / "uploads" / f).as_posix() for f in ("a.csv", "b.csv"))
    _sql(  # each row is loaded, but one load of the old loader read one file
        root,
        f"CREATE TABLE main.{copy} AS SELECT *, CASE WHEN id = 3 THEN 'b.csv' ELSE 'a.csv' END "
        "AS _dango_filename, TIMESTAMP '2026-01-01 00:00:00' AS _dango_file_mtime, "
        "CURRENT_TIMESTAMP AS _dango_loaded_at, false AS _dango_deleted FROM "
        f"(SELECT * FROM read_csv('{a}') UNION ALL SELECT * FROM read_csv('{b}'))",
    )

    assert _sync(root)["status"] == "success"

    assert f"main.{copy}" in _main_tables(root)


def test_a_real_leftover_is_kept_when_its_rows_cannot_be_compared(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dango.ingestion import temp_leftovers

    assert _sync(root)["status"] == "success"
    copy = f"_temp_{NAME}_{int(time.time())}"
    old_loader_copy(
        root, copy, f"SELECT * FROM read_csv('{(root / 'uploads' / 'a.csv').as_posix()}')"
    )

    def unreadable(*args: object) -> list:
        raise duckdb.IOException("the column list could not be read")

    monkeypatch.setattr(temp_leftovers, "_columns", unreadable)

    assert _sync(root)["status"] == "success"

    assert f"main.{copy}" in _main_tables(root)


def test_a_copy_is_kept_when_the_sources_table_is_a_view_over_it(root: Path) -> None:
    (root / "uploads" / "b.csv").unlink()
    assert _sync(root)["status"] == "success"
    copy = f"_temp_{NAME}_{load_second(root, 'a.csv')}"
    _sql(root, f"CREATE TABLE main.{copy} AS SELECT * FROM {SCHEMA}.{NAME}")
    _sql(
        root,
        f"DROP TABLE {SCHEMA}.{NAME}; CREATE VIEW {SCHEMA}.{NAME} AS SELECT * FROM main.{copy}",
    )

    assert _sync(root)["status"] == "success"  # the file is unchanged, so nothing is loaded

    assert f"main.{copy}" in _main_tables(root)
    assert _sql(root, f"SELECT COUNT(*) FROM {SCHEMA}.{NAME}") == [(2,)]  # the view still works


_NOCASE_COLUMNS = (
    "(id BIGINT, item VARCHAR{collate}, _dango_filename VARCHAR, _dango_file_mtime TIMESTAMP, "
    "_dango_loaded_at TIMESTAMP WITH TIME ZONE, _dango_deleted BOOLEAN)"
)


def test_a_copy_with_a_case_blind_column_is_kept(root: Path) -> None:
    assert _sync(root)["status"] == "success"
    copy = f"_temp_{NAME}_{int(time.time())}"
    data = (root / "uploads" / "a.csv").as_posix()
    _sql(
        root,
        f"CREATE TABLE main.{copy} {_NOCASE_COLUMNS.format(collate=' COLLATE NOCASE')}; "
        f"INSERT INTO main.{copy} SELECT id, upper(item), 'a.csv', TIMESTAMP '2026-01-01', "
        f"CURRENT_TIMESTAMP, false FROM read_csv('{data}')",
    )

    assert _sync(root)["status"] == "success"

    assert _sql(root, f"SELECT item FROM main.{copy} ORDER BY id") == [("A",), ("B",)]


def test_the_sync_output_names_a_copy_it_removes(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _sync(root)["status"] == "success"
    copy = f"_temp_{NAME}_{int(time.time())}"
    old_loader_copy(
        root, copy, f"SELECT * FROM read_csv('{(root / 'uploads' / 'a.csv').as_posix()}')"
    )
    capsys.readouterr()

    assert _sync(root)["status"] == "success"

    assert f"main.{copy}" not in _main_tables(root)
    out = " ".join(capsys.readouterr().out.split())
    assert f"Removed main.{copy}" in out
    assert f"all of its rows are in {SCHEMA}.{NAME}" in out
