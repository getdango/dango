"""dango/ingestion/orphan_drop.py

Drops the tables `dango db clean` listed, with the file load history that goes with them, in one
transaction: an interrupted clean leaves the warehouse as it was, so no dlt record is left naming a
dropped table and no history outlives its table. A table that cannot be dropped keeps everything
listed in its schema; the other schemas are still cleaned. Local code: Windows, macOS and Linux.
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from typing import Any, NamedTuple

import duckdb

from dango.ingestion.interrupts import reraise_if_interrupt
from dango.validation import quote_identifier

__all__ = ["DropResult", "drop_orphans"]


class DropResult(NamedTuple):
    """What is committed: tables dropped and history rows deleted. `failed` was rolled back."""

    dropped: list[tuple[str, str]]
    failed: list[tuple[str, str, Exception]]
    history: dict[str, int]  # source name -> file metadata rows deleted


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
    duckdb_path: Path, rows: list[tuple[str, str, str]], configured_names: Iterable[str]
) -> DropResult:
    """Drop the (schema, table, size) *rows*.

    History is deleted for a source name only when its own file table `raw_<name>.<name>` is
    dropped here and no configured source (enabled or not, in any letter case) has that name.
    """
    configured = {name.casefold() for name in configured_names}
    # dlt's own tables last
    remaining = sorted((row[:2] for row in rows), key=lambda row: row[1].startswith("_dlt_"))
    failed: list[tuple[str, str, Exception]] = []
    conn = duckdb.connect(str(duckdb_path))
    try:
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
                refused = schema
                remaining = [row for row in remaining if row[0] != refused]
                continue
            conn.execute("COMMIT")
            return DropResult(remaining, failed, history)
        return DropResult([], failed, {})
    finally:
        conn.close()
