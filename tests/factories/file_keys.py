"""tests/factories/file_keys.py

Warehouses of csv / local_files sources as Dango 1.0.10-1.0.14 left them (rows and file records
without the file key), and readers for the file-key tests.

``legacy_load()`` writes what those versions' loader wrote for one file: the four ``_dango_*``
columns (base name, time to the second, load time, false) after the file's columns, and a record
``(source_name, file_path, file_size, file_mtime, rows_loaded, status, loaded_at, error_message)``
with the absolute path as listed (``str(project_root / directory)`` joined with the path below).
The gates' fixtures (release planning, built with the released wheels) confirm that layout.
"""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path
from typing import Any

import duckdb

from dango.config.models import CSVSourceConfig
from dango.ingestion.csv_loader import CSVLoader

SOURCE = "s"
TABLE = f'"raw_{SOURCE}"."{SOURCE}"'
OLD_RECORDS = """
    CREATE TABLE IF NOT EXISTS _dango_file_metadata (
        source_name VARCHAR, file_path VARCHAR, file_size BIGINT, file_mtime TIMESTAMP,
        rows_loaded BIGINT, status VARCHAR, loaded_at TIMESTAMP, error_message VARCHAR,
        PRIMARY KEY (source_name, file_path)
    )
"""


def put(folder: Path, relative: str, ids: list[int], mtime: float | None = None) -> Path:
    """A CSV ``id,src`` whose ``src`` column names the file, so every row can be traced."""
    path = folder / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    body = "".join(f"{i},{relative}\n" for i in ids)
    path.write_text("id,src\n" + body, encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def legacy_load(db: Path, path: Path, status: str = "loaded", source: str = SOURCE) -> int:
    """Load *path* as 1.0.14 did (a reload deletes by name; insert; record by path): no key."""
    st = path.stat()
    mtime = datetime.fromtimestamp(st.st_mtime)
    name = path.name.replace("'", "''")
    read = f"read_csv_auto('{str(path).replace(chr(39), chr(39) * 2)}')"
    select = (
        f"SELECT *, '{name}' AS _dango_filename, "
        f"TIMESTAMP '{mtime.strftime('%Y-%m-%d %H:%M:%S')}' AS _dango_file_mtime, "
        f"CURRENT_TIMESTAMP AS _dango_loaded_at, false AS _dango_deleted FROM {read}"
    )
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = duckdb.connect(str(db))
    try:
        conn.execute(OLD_RECORDS)
        conn.execute(f'CREATE SCHEMA IF NOT EXISTS "raw_{source}"')
        table = f'"raw_{source}"."{source}"'
        conn.execute(f"CREATE TABLE IF NOT EXISTS {table} AS {select} WHERE 1=0")
        if status == "updated":  # a reload deleted the name's rows first; a new file did not
            conn.execute(f"DELETE FROM {table} WHERE _dango_filename = ?", [path.name])
        columns = [r[0] for r in conn.execute(f"DESCRIBE {table}").fetchall()]
        picked = ", ".join(c if c != "_dango_file_path" else "NULL" for c in columns)
        conn.execute(f"INSERT INTO {table} SELECT {picked} FROM ({select})")
        rows = conn.execute(f"SELECT COUNT(*) FROM {read}").fetchone()[0]
        conn.execute(
            "INSERT OR REPLACE INTO _dango_file_metadata (source_name, file_path, file_size, "
            "file_mtime, rows_loaded, status, loaded_at) VALUES (?, ?, ?, ?, ?, ?, "
            "CURRENT_TIMESTAMP)",
            [source, str(path), st.st_size, mtime, rows, status],
        )
    finally:
        conn.close()
    return int(rows)


def warehouse(project: Path) -> Path:
    """Where ``DltPipelineRunner`` keeps the warehouse of *project*."""
    return project / "data" / "warehouse.duckdb"


def sync(
    project: Path, directory: str | Path = "src", pattern: str = "**/*.csv", **kwargs: Any
) -> dict[str, Any]:
    """One plain sync of source ``s`` (files in ``<project>/src``) with the real loader."""
    warehouse(project).parent.mkdir(parents=True, exist_ok=True)
    loader = CSVLoader(project, warehouse(project))
    config = CSVSourceConfig(directory=Path(directory), file_pattern=pattern)
    return loader.load(SOURCE, config, target_schema=f"raw_{SOURCE}", **kwargs)


def query(db: Path, sql: str, params: list[Any] | None = None) -> list[tuple]:
    """Rows of *sql* on a connection of its own."""
    conn = duckdb.connect(str(db))
    try:
        return conn.execute(sql, params or []).fetchall()
    finally:
        conn.close()


def columns(db: Path) -> list[str]:
    """The source table's column names."""
    return [r[0] for r in query(db, f"DESCRIBE {TABLE}")]


def rows_by_src(db: Path) -> list[tuple]:
    """``(src, _dango_file_path)`` per row: the file a row came from and the key it carries."""
    return sorted(query(db, f"SELECT src, _dango_file_path FROM {TABLE}"), key=str)


def records(db: Path, source: str = SOURCE) -> list[tuple]:
    """``(file_path, file_key, status, rows_loaded)`` of the source's records, sorted by path."""
    return query(
        db,
        "SELECT file_path, file_key, status, rows_loaded FROM _dango_file_metadata "
        "WHERE source_name = ? ORDER BY file_path",
        [source],
    )


def has_record_key_column(db: Path) -> bool:
    """True when the records table has ``file_key``."""
    return bool(
        query(
            db,
            "SELECT 1 FROM information_schema.columns WHERE table_name = '_dango_file_metadata' "
            "AND column_name = 'file_key'",
        )
    )


def data(db: Path) -> list[tuple]:
    """The data columns of every row (what a fill must never change)."""
    return sorted(query(db, f"SELECT id, src, _dango_filename, _dango_file_mtime FROM {TABLE}"))


def link(target: Path, at: Path, folder: bool = False) -> None:
    """A symlink, or skip the test where links cannot be made (Windows without the right)."""
    import pytest

    at.parent.mkdir(parents=True, exist_ok=True)
    try:
        at.symlink_to(target, target_is_directory=folder)
    except OSError as error:  # pragma: no cover - Windows without symlink rights
        pytest.skip(f"symlinks cannot be made here: {error}")
