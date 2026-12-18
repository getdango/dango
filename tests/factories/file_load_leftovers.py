"""tests/factories/file_load_leftovers.py

A csv source project and warehouse helpers for the tests of old `_temp_*` file-load copies.
"""

from __future__ import annotations

from pathlib import Path

import duckdb

from dango.config.models import CSVSourceConfig, DataSource, SourceType
from dango.ingestion.dlt_runner import DltPipelineRunner

NAME = "orders"
SCHEMA = f"raw_{NAME}"


def make_project(tmp_path: Path) -> Path:
    """A project folder with two csv files in uploads/: a.csv (2 rows) and b.csv (1 row)."""
    folder = tmp_path / "proj" / "uploads"
    folder.mkdir(parents=True)
    (folder / "a.csv").write_text("id,item\n1,a\n2,b\n", encoding="utf-8")
    (folder / "b.csv").write_text("id,item\n3,c\n", encoding="utf-8")
    return tmp_path / "proj"


def source(root: Path, name: str = NAME) -> DataSource:
    cfg = CSVSourceConfig(directory=root / "uploads", file_pattern="*.csv")
    return DataSource(name=name, type=SourceType.CSV, csv=cfg)


def sync(root: Path, name: str = NAME) -> dict:
    return DltPipelineRunner(root)._run_csv_source(source(root, name))


def warehouse(root: Path) -> Path:
    return root / "data" / "warehouse.duckdb"


def sql(root: Path, statement: str) -> list[tuple]:
    con = duckdb.connect(str(warehouse(root)))
    try:
        return con.execute(statement).fetchall()
    finally:
        con.close()


def main_tables(root: Path) -> set[str]:
    rows = sql(
        root,
        "SELECT schema_name || '.' || table_name FROM duckdb_tables() "
        "WHERE database_name = current_database() AND NOT temporary",
    )
    rows += sql(
        root,
        "SELECT schema_name || '.' || view_name FROM duckdb_views() "
        "WHERE database_name = current_database() AND NOT internal",
    )
    return {r[0] for r in rows}


def old_loader_copy(root: Path, name: str, rows_sql: str, filename: str = "a.csv") -> None:
    """The old loader's own statement, over *rows_sql* in place of the file's rows."""
    sql(
        root,
        f"CREATE TABLE main.\"{name}\" AS SELECT *, '{filename}' AS _dango_filename, "
        "TIMESTAMP '2026-01-01 00:00:00' AS _dango_file_mtime, CURRENT_TIMESTAMP AS "
        f"_dango_loaded_at, false AS _dango_deleted FROM ({rows_sql})",
    )


def load_second(root: Path, filename: str) -> int:
    return sql(
        root,
        f"SELECT floor(epoch(min(_dango_loaded_at)))::BIGINT FROM {SCHEMA}.{NAME} "
        f"WHERE _dango_filename = '{filename}'",
    )[0][0]
