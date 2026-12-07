"""tests/unit/test_file_load_temp_leftovers.py

A killed file load leaves no `_temp_*` table in the warehouse, and older leftovers are removed only when proven.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import duckdb
import pytest

from dango.config.models import CSVSourceConfig, DataSource, SourceType
from dango.ingestion.dlt_runner import DltPipelineRunner

pytestmark = pytest.mark.unit

NAME = "orders"
SCHEMA = f"raw_{NAME}"
REPO = Path(__file__).resolve().parents[2]


@pytest.fixture
def root(tmp_path: Path) -> Path:
    folder = tmp_path / "proj" / "uploads"
    folder.mkdir(parents=True)
    (folder / "a.csv").write_text("id,item\n1,a\n2,b\n", encoding="utf-8")
    (folder / "b.csv").write_text("id,item\n3,c\n", encoding="utf-8")
    return tmp_path / "proj"


def _source(root: Path, name: str = NAME) -> DataSource:
    cfg = CSVSourceConfig(directory=root / "uploads", file_pattern="*.csv")
    return DataSource(name=name, type=SourceType.CSV, csv=cfg)


def _sync(root: Path, name: str = NAME) -> dict:
    return DltPipelineRunner(root)._run_csv_source(_source(root, name))


def _db(root: Path) -> Path:
    return root / "data" / "warehouse.duckdb"


def _sql(root: Path, sql: str) -> list[tuple]:
    con = duckdb.connect(str(_db(root)))
    try:
        return con.execute(sql).fetchall()
    finally:
        con.close()


def _main_tables(root: Path) -> set[str]:
    rows = _sql(
        root,
        "SELECT schema_name || '.' || table_name FROM duckdb_tables() "
        "WHERE database_name = current_database() AND NOT temporary",
    )
    rows += _sql(
        root,
        "SELECT schema_name || '.' || view_name FROM duckdb_views() "
        "WHERE database_name = current_database() AND NOT internal",
    )
    return {r[0] for r in rows}


def _plant(root: Path, name: str, filename: str, schema: str = "main", shape: str = "loader"):
    """A table shaped like the loader's per-file copy (or another shape), as old versions left.

    The old loader named each copy after the second it started and stamped its rows in the same
    statement, so `_dango_loaded_at` is just after the number in the name (0.18 s in a real one).
    It reads the file it names; a file that is not in the folder gets a.csv's rows.
    """
    named = root / "uploads" / filename
    data = (named if named.exists() else root / "uploads" / "a.csv").as_posix()
    second = re.search(r"_(\d+)$", name)
    stamp = f"to_timestamp({second.group(1)} + 0.18)" if second else "CURRENT_TIMESTAMP"
    meta = (
        f"'{filename}' AS _dango_filename, TIMESTAMP '2026-01-01 00:00:00' AS _dango_file_mtime, "
        f"{stamp} AS _dango_loaded_at, false AS _dango_deleted"
    )
    select = {
        "loader": f"*, {meta}",  # exactly what the loader's per-file copy holds
        "plain": "*",
        "reordered": f"{meta}, *",
        "view": f"*, {meta}",
    }[shape]
    kind = "VIEW" if shape == "view" else "TABLE"
    _db(root).parent.mkdir(parents=True, exist_ok=True)
    _sql(
        root,
        f'CREATE SCHEMA IF NOT EXISTS "{schema}"; '
        f'CREATE {kind} "{schema}"."{name}" AS SELECT {select} FROM read_csv(\'{data}\')',
    )


# --- No leftover after a hard kill -------------------------------------------------------------


CHILD = textwrap.dedent(
    """
    import os, sys
    from pathlib import Path
    from dango.config.models import CSVSourceConfig, DataSource, SourceType
    from dango.ingestion.csv_loader import CSVLoader
    from dango.ingestion.dlt_runner import DltPipelineRunner

    def die(*args, **kwargs):
        os._exit(137)  # a hard kill: no cleanup runs

    CSVLoader._build_insert_select = die  # the per-file copy exists at this point
    root = Path(sys.argv[1])
    cfg = CSVSourceConfig(directory=root / "uploads", file_pattern="*.csv")
    src = DataSource(name="orders", type=SourceType.CSV, csv=cfg)
    DltPipelineRunner(root)._run_csv_source(src)
    """
)


def test_a_hard_kill_during_a_file_load_leaves_no_temp_table(root: Path) -> None:
    env = {**os.environ, "PYTHONPATH": str(REPO)}
    done = subprocess.run(
        [sys.executable, "-c", CHILD, str(root)], env=env, capture_output=True, timeout=120
    )
    assert done.returncode == 137, done.stderr.decode(errors="replace")

    assert not [t for t in _main_tables(root) if "_temp_" in t]


def test_a_normal_load_still_loads_every_row(root: Path) -> None:
    assert _sync(root)["status"] == "success"

    assert _sql(root, f"SELECT COUNT(*) FROM {SCHEMA}.{NAME}") == [(3,)]
    assert not [t for t in _main_tables(root) if "_temp_" in t]


# --- Leftovers of older versions ---------------------------------------------------------------


def test_a_proven_leftover_of_a_loaded_file_is_removed_by_the_next_sync(root: Path) -> None:
    assert _sync(root)["status"] == "success"
    _plant(root, f"_temp_{NAME}_1700000000", "a.csv")
    _plant(root, "_temp_schema_1700000001", "b.csv")

    assert _sync(root)["status"] == "success"

    assert not [t for t in _main_tables(root) if "_temp_" in t]
    assert _sql(root, f"SELECT COUNT(*) FROM {SCHEMA}.{NAME}") == [(3,)]


def test_a_leftover_of_a_file_this_sync_loads_is_removed(root: Path) -> None:
    _plant(root, f"_temp_{NAME}_1700000000", "a.csv")  # killed during the very first load

    assert _sync(root)["status"] == "success"

    assert f"main._temp_{NAME}_1700000000" not in _main_tables(root)


def test_a_leftover_of_a_file_that_is_not_loaded_is_kept(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _sync(root)["status"] == "success"
    _plant(root, f"_temp_{NAME}_1700000000", "gone.csv")  # its file was removed since

    assert _sync(root)["status"] == "success"

    assert f"main._temp_{NAME}_1700000000" in _main_tables(root)
    out = " ".join(capsys.readouterr().out.split())
    assert f"_temp_{NAME}_1700000000" in out
    assert "DROP TABLE" in out


@pytest.mark.parametrize(
    ("schema", "name", "shape"),
    [
        ("main", "_temp_items_1700000000", "loader"),  # another source's leftover
        ("main", f"_temp_{NAME}_2023_1700000000", "loader"),  # source `orders_2023`
        ("main", f"_temp_{NAME}_1700000000", "plain"),  # no loader columns: not Dango's
        ("main", f"_temp_{NAME}_1700000000", "reordered"),  # columns not as the loader writes
        ("main", f"_temp_{NAME}_1700000000", "view"),  # a view is never ours
        (SCHEMA, f"_temp_{NAME}_1700000000", "loader"),  # not where the loader wrote them
        ("main", f"_temp_{NAME}_x1700000000", "loader"),  # not the loader's name
        ("main", f"my_temp_{NAME}_1700000000", "loader"),
    ],
)
def test_an_unproven_lookalike_is_never_removed(
    root: Path, schema: str, name: str, shape: str
) -> None:
    assert _sync(root)["status"] == "success"
    _plant(root, name, "a.csv", schema=schema, shape=shape)

    assert _sync(root)["status"] == "success"

    assert f"{schema}.{name}" in _main_tables(root)


def test_another_sources_leftover_survives_its_neighbours_sync(root: Path) -> None:
    assert _sync(root, "items")["status"] == "success"
    assert _sync(root)["status"] == "success"
    _plant(root, "_temp_items_1700000000", "a.csv")

    assert _sync(root)["status"] == "success"  # orders, not items

    assert "main._temp_items_1700000000" in _main_tables(root)
    assert _sync(root, "items")["status"] == "success"
    assert "main._temp_items_1700000000" not in _main_tables(root)


def test_nothing_is_removed_when_the_load_failed(root: Path) -> None:
    assert _sync(root)["status"] == "success"
    _plant(root, f"_temp_{NAME}_1700000000", "a.csv")
    (root / "uploads" / "c.csv").write_text("other,columns,here\n1,2,3\n", encoding="utf-8")

    result = _sync(root)

    assert result["status"] not in ("success",)
    assert f"main._temp_{NAME}_1700000000" in _main_tables(root)


# --- Only a copy made by one load of the old loader is removed ----------------------------------


def test_a_copy_made_exactly_as_the_old_loader_made_it_is_removed(root: Path) -> None:
    assert _sync(root)["status"] == "success"
    name = f"_temp_{NAME}_{int(time.time())}"
    data = (root / "uploads" / "a.csv").as_posix()
    # The old loader's own statement: named after this second, stamped with CURRENT_TIMESTAMP
    _sql(
        root,
        f"CREATE TABLE main.\"{name}\" AS SELECT *, 'a.csv' AS _dango_filename, "
        "TIMESTAMP '2026-01-01 00:00:00' AS _dango_file_mtime, CURRENT_TIMESTAMP AS "
        f"_dango_loaded_at, false AS _dango_deleted FROM read_csv('{data}')",
    )

    assert _sync(root)["status"] == "success"

    assert f"main.{name}" not in _main_tables(root)


def test_a_users_dated_snapshot_of_the_raw_table_is_kept(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _sync(root)["status"] == "success"
    snapshot = f"_temp_{NAME}_20261201"  # a date, not the second a load started
    _sql(root, f"CREATE TABLE main.{snapshot} AS SELECT * FROM {SCHEMA}.{NAME}")
    (root / "uploads" / "a.csv").write_text("id,item\n1,CHANGED\n2,CHANGED\n", encoding="utf-8")
    capsys.readouterr()

    assert _sync(root)["status"] == "success"

    assert f"main.{snapshot}" in _main_tables(root)
    assert _sql(root, f"SELECT COUNT(*) FROM main.{snapshot}") == [(3,)]
    assert snapshot not in capsys.readouterr().out  # no advice to drop the user's own table


def test_a_users_plain_copy_of_the_raw_table_is_kept(root: Path) -> None:
    assert _sync(root)["status"] == "success"
    _sql(root, f"CREATE TABLE main._temp_{NAME}_1 AS SELECT * FROM {SCHEMA}.{NAME}")

    assert _sync(root)["status"] == "success"

    assert f"main._temp_{NAME}_1" in _main_tables(root)


def test_a_copy_stamped_long_after_the_second_in_its_name_is_kept(root: Path) -> None:
    assert _sync(root)["status"] == "success"
    data = (root / "uploads" / "a.csv").as_posix()
    _sql(
        root,
        f"CREATE TABLE main._temp_{NAME}_1700000000 AS SELECT *, 'a.csv' AS _dango_filename, "
        "TIMESTAMP '2026-01-01 00:00:00' AS _dango_file_mtime, to_timestamp(1700000000 + 7200) "
        f"AS _dango_loaded_at, false AS _dango_deleted FROM read_csv('{data}')",
    )

    assert _sync(root)["status"] == "success"

    assert f"main._temp_{NAME}_1700000000" in _main_tables(root)


@pytest.mark.parametrize(
    ("filename", "stamp"),
    [
        ("CASE WHEN rn = 1 THEN 'a.csv' ELSE 'b.csv' END", "to_timestamp(1700000000.18)"),
        ("'a.csv'", "to_timestamp(1700000000.18 + rn * 60)"),  # two load times
        ("'a.csv'", "CASE WHEN rn = 1 THEN to_timestamp(1700000000.18) END"),  # a time missing
        ("'a.csv'", "to_timestamp(1700000000 - 5)"),  # stamped before the second in its name
    ],
    ids=["two-files", "two-times", "time-missing", "time-before-name"],
)
def test_a_copy_that_is_not_one_loads_is_kept(root: Path, filename: str, stamp: str) -> None:
    assert _sync(root)["status"] == "success"  # a.csv and b.csv are both recorded as loaded
    data = (root / "uploads" / "a.csv").as_posix()
    _sql(
        root,
        f"CREATE TABLE main._temp_{NAME}_1700000000 AS SELECT * EXCLUDE (rn), "
        f"{filename} AS _dango_filename, TIMESTAMP '2026-01-01 00:00:00' AS _dango_file_mtime, "
        f"{stamp} AS _dango_loaded_at, false AS _dango_deleted FROM "
        f"(SELECT *, row_number() OVER () AS rn FROM read_csv('{data}'))",
    )

    assert _sync(root)["status"] == "success"

    assert f"main._temp_{NAME}_1700000000" in _main_tables(root)


def test_a_schema_copy_of_a_file_another_source_also_loaded_is_kept(root: Path) -> None:
    # Both sources read the same folder, so both have loaded a.csv: the copy may be either's
    assert _sync(root, "items")["status"] == "success"
    assert _sync(root)["status"] == "success"
    _plant(root, "_temp_schema_1700000001", "a.csv")

    assert _sync(root)["status"] == "success"

    assert "main._temp_schema_1700000001" in _main_tables(root)


def test_a_copy_of_a_file_that_was_removed_is_kept(root: Path) -> None:
    assert _sync(root)["status"] == "success"
    (root / "uploads" / "b.csv").unlink()
    assert _sync(root)["status"] == "success"  # b.csv is now recorded as deleted
    _plant(root, f"_temp_{NAME}_1700000000", "b.csv")

    assert _sync(root)["status"] == "success"

    assert f"main._temp_{NAME}_1700000000" in _main_tables(root)


# --- Only a copy whose every row is already in the source's table is removed --------------------


def _old_loader_copy(root: Path, name: str, rows_sql: str, filename: str = "a.csv") -> None:
    """The old loader's own statement, over *rows_sql* in place of the file's rows."""
    _sql(
        root,
        f"CREATE TABLE main.\"{name}\" AS SELECT *, '{filename}' AS _dango_filename, "
        "TIMESTAMP '2026-01-01 00:00:00' AS _dango_file_mtime, CURRENT_TIMESTAMP AS "
        f"_dango_loaded_at, false AS _dango_deleted FROM ({rows_sql})",
    )


def _load_second(root: Path, filename: str) -> int:
    return _sql(
        root,
        f"SELECT floor(epoch(min(_dango_loaded_at)))::BIGINT FROM {SCHEMA}.{NAME} "
        f"WHERE _dango_filename = '{filename}'",
    )[0][0]


def test_a_users_copy_of_one_files_rows_named_after_its_load_second_is_kept(root: Path) -> None:
    assert _sync(root)["status"] == "success"
    copy = f"_temp_{NAME}_{_load_second(root, 'a.csv')}"  # looks exactly like one load's copy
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
    copy = f"_temp_{NAME}_{_load_second(root, 'a.csv')}"  # copied in the second of the load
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
    _old_loader_copy(root, copy, f"SELECT * FROM read_csv('{(elsewhere / 'a.csv').as_posix()}')")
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
    _old_loader_copy(root, copy, f"SELECT * FROM read_csv('{data}') UNION ALL SELECT 99, 'extra'")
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
    _old_loader_copy(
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
    _old_loader_copy(root, copy, rows_sql.format(a=(root / "uploads" / "a.csv").as_posix()))

    assert _sync(root)["status"] == "success"

    assert f"main.{copy}" in _main_tables(root)


def test_a_name_with_a_huge_number_is_kept_and_does_not_stop_the_clean_up(root: Path) -> None:
    assert _sync(root)["status"] == "success"
    huge = f"_temp_{NAME}_1{'0' * 400}"  # sorts before the real leftover
    real = f"_temp_{NAME}_{int(time.time())}"
    data = (root / "uploads" / "a.csv").as_posix()
    _old_loader_copy(root, huge, f"SELECT * FROM read_csv('{data}')")
    _old_loader_copy(root, real, f"SELECT * FROM read_csv('{data}')")

    assert _sync(root)["status"] == "success"

    assert f"main.{huge}" in _main_tables(root)
    assert f"main.{real}" not in _main_tables(root)
