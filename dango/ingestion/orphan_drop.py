"""dango/ingestion/orphan_drop.py

Drops the tables `dango db clean` listed, with the file load history that goes with them, in one
transaction: an interrupted clean leaves the warehouse as it was, so no dlt record is left naming a
dropped table and no history outlives its table. A table that cannot be dropped keeps everything
listed in its schema; the other schemas are still cleaned. Local code: Windows, macOS and Linux.

Before anything is dropped, each table is copied into one DuckDB file,
`.dango/db-clean-copies/<UTC time>/copies.duckdb`, under its own schema and name (A12): nothing in
the warehouse tells a removed source's table from a full copy the user made under the same name, so
a drop must not lose either. A DuckDB file keeps every column type exactly (Parquet does not:
HUGEINT, INTERVAL, TIMETZ and UNION change or cannot be loaded back). A copy counts only when it
holds as many rows as the table. A table that cannot be copied is not dropped, and neither is
anything else listed in its schema. Copies of tables that were not dropped are removed again; the
rest stay until the user deletes them.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, NamedTuple

import duckdb

from dango.ingestion.interrupts import reraise_if_interrupt
from dango.validation import quote_identifier

__all__ = [
    "COPIES_ALIAS",
    "COPIES_DIR",
    "COPIES_FILE",
    "CopyNotSaved",
    "DropResult",
    "drop_orphans",
]

COPIES_DIR = Path(".dango") / "db-clean-copies"
COPIES_FILE = "copies.duckdb"
COPIES_ALIAS = "dango_clean_copies"  # the name the copy file is attached under


class CopyNotSaved(Exception):
    """A table was not dropped because its copy could not be written first."""


class DropResult(NamedTuple):
    """What is committed: tables dropped and history rows deleted. `failed` was rolled back."""

    dropped: list[tuple[str, str]]
    failed: list[tuple[str, str, Exception]]
    history: dict[str, int]  # source name -> file metadata rows deleted
    copies: dict[tuple[str, str], Path]  # (schema, table) dropped -> the DuckDB file holding it


def _copy_folder(project_root: Path) -> Path:
    """A new folder for this clean's copies, readable by the owner only, ignored by git."""
    base = project_root / COPIES_DIR
    base.mkdir(parents=True, exist_ok=True)
    ignore = base / ".gitignore"
    if not ignore.exists():
        ignore.write_text("*\n", encoding="utf-8", newline="\n")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    for n in range(1000):
        folder = base / (stamp if n == 0 else f"{stamp}-{n}")
        try:
            folder.mkdir(mode=0o700)
            return folder
        except FileExistsError:
            continue
    raise FileExistsError(f"no free name for a new folder in {base}")


def _table(schema: str, table: str, catalog: str | None = None) -> str:
    """The quoted `[catalog.]schema.table`."""
    name = f"{quote_identifier(schema)}.{quote_identifier(table)}"
    return f"{quote_identifier(catalog)}.{name}" if catalog else name


def _count(conn: Any, name: str) -> int:
    return int(conn.execute(f"SELECT count(*) FROM {name}").fetchone()[0])


def _save_copies(
    conn: Any, folder: Path, tables: list[tuple[str, str]]
) -> tuple[dict[tuple[str, str], Path], list[tuple[str, str, Exception]]]:
    """Copy each table into `<folder>/copies.duckdb`; a failure refuses the rest of its schema."""
    saved: dict[tuple[str, str], Path] = {}
    failed: list[tuple[str, str, Exception]] = []
    refused: set[str] = set()
    dest = folder / COPIES_FILE
    literal = str(dest).replace("'", "''")
    try:
        conn.execute(f"ATTACH '{literal}' AS {quote_identifier(COPIES_ALIAS)}")
    except Exception as exc:
        reraise_if_interrupt(exc)
        why = CopyNotSaved(f"a copy could not be saved first ({exc})")
        return {}, [(schema, table, why) for schema, table in tables]
    try:
        for schema, table in tables:
            if schema in refused:
                continue
            source, copy = _table(schema, table), _table(schema, table, COPIES_ALIAS)
            try:
                conn.execute(
                    f"CREATE SCHEMA IF NOT EXISTS "
                    f"{quote_identifier(COPIES_ALIAS)}.{quote_identifier(schema)}"
                )
                conn.execute(f"CREATE TABLE {copy} AS SELECT * FROM {source}")
                if _count(conn, copy) != _count(conn, source):
                    raise CopyNotSaved("the copy does not hold every row")
            except Exception as exc:
                reraise_if_interrupt(exc)
                try:  # no part of a failed copy stays in the file
                    conn.execute(f"DROP TABLE IF EXISTS {copy}")
                except Exception as cleanup:
                    reraise_if_interrupt(cleanup)
                failed.append(
                    (schema, table, CopyNotSaved(f"a copy could not be saved first ({exc})"))
                )
                refused.add(schema)
                continue
            saved[(schema, table)] = dest
    finally:
        conn.execute(f"DETACH {quote_identifier(COPIES_ALIAS)}")
    return saved, failed


def _discard(copies: dict[tuple[str, str], Path], keep: set[tuple[str, str]], folder: Path) -> None:
    """Remove the copies this clean made of tables it did not drop (they are still in place)."""
    dest = folder / COPIES_FILE
    if not keep:
        for path in (dest, dest.with_name(dest.name + ".wal")):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
    elif set(copies) - keep:
        try:
            con = duckdb.connect(str(dest))
            try:
                for schema, table in set(copies) - keep:
                    con.execute(f"DROP TABLE IF EXISTS {_table(schema, table)}")
            finally:
                con.close()
        except Exception as exc:  # the extra copies stay; the dropped tables' copies are kept
            reraise_if_interrupt(exc)
    try:
        if not any(folder.iterdir()):
            folder.rmdir()
    except OSError:
        pass


def _history_counts(conn: Any) -> dict[str, int]:
    """File metadata rows per source name; empty when there is none or it cannot be read."""
    try:
        rows = conn.execute(
            "SELECT source_name, COUNT(*) FROM main._dango_file_metadata GROUP BY source_name"
        ).fetchall()
    except Exception as exc:
        reraise_if_interrupt(exc)
        return {}
    return {str(name): int(count) for name, count in rows}


def drop_orphans(
    duckdb_path: Path,
    rows: list[tuple[str, str, str]],
    configured_names: Iterable[str],
    *,
    project_root: Path,
) -> DropResult:
    """Copy, then drop, the (schema, table, size) *rows*.

    Each table is first copied to `<project_root>/.dango/db-clean-copies/<time>/copies.duckdb`
    (see the module).
    History is deleted for a source name only when its own file table `raw_<name>.<name>` is
    dropped here and no configured source (enabled or not, in any letter case) has that name.
    """
    configured = {name.casefold() for name in configured_names}
    # dlt's own tables last
    remaining = sorted((row[:2] for row in rows), key=lambda row: row[1].startswith("_dlt_"))
    try:
        folder = _copy_folder(project_root)
    except OSError as exc:
        why = CopyNotSaved(f"a copy could not be saved first ({exc.strerror or exc})")
        return DropResult([], [(schema, table, why) for schema, table in remaining], {}, {})
    conn = duckdb.connect(str(duckdb_path))
    copies: dict[tuple[str, str], Path] = {}
    dropped: list[tuple[str, str]] = []
    try:
        copies, failed = _save_copies(conn, folder, remaining)
        refused = {schema for schema, _table, _exc in failed}
        remaining = [row for row in remaining if row[0] not in refused]
        counts = _history_counts(conn)
        while remaining:
            history: dict[str, int] = {}
            conn.execute("BEGIN TRANSACTION")
            try:
                for schema, table in remaining:
                    conn.execute(
                        f"DROP TABLE IF EXISTS {quote_identifier(schema)}.{quote_identifier(table)}"
                    )
                    own_file_table = schema == f"raw_{table}" and table in counts
                    if own_file_table and table.casefold() not in configured:
                        conn.execute(
                            "DELETE FROM main._dango_file_metadata WHERE source_name = ?", [table]
                        )
                        history[table] = counts[table]
            except Exception as exc:
                reraise_if_interrupt(exc)  # closing the connection discards the transaction
                conn.execute("ROLLBACK")
                failed.append((schema, table, exc))
                remaining = [row for row in remaining if row[0] != schema]
                continue
            # Set first: if the commit is interrupted, the copies are kept rather than lost
            dropped = remaining
            conn.execute("COMMIT")
            return DropResult(dropped, failed, history, {k: copies[k] for k in dropped})
        return DropResult([], failed, {}, {})
    finally:
        conn.close()
        _discard(copies, set(dropped), folder)
