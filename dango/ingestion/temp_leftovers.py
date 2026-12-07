"""dango/ingestion/temp_leftovers.py

Removes the per-file copies an older Dango version's file load left in the warehouse after a kill.

Before 1.0.15 the csv / local_files loader read each file into a normal table in schema ``main``
(``_temp_<source>_<seconds>``, or ``_temp_schema_<seconds>`` for a new table's first file) and
dropped it afterwards, so a hard kill left it behind, visible in Metabase. The loader now uses
temp tables, which never reach the warehouse file. ``sweep_temp_leftovers()`` runs after a
successful sync of a source and drops only a table that is proven to be such a copy of that
source's files:

- a base table in schema ``main`` of the warehouse, named exactly as the loader named it;
- its last four columns are exactly the loader's (``_dango_filename`` VARCHAR,
  ``_dango_file_mtime`` TIMESTAMP, ``_dango_loaded_at`` TIMESTAMP WITH TIME ZONE,
  ``_dango_deleted`` BOOLEAN, in that order);
- every file name in it is recorded in ``_dango_file_metadata`` as loaded for this source, so its
  rows are already in the source's table (``_temp_schema_*`` names no source, so its files must
  also be recorded for no other source); a ``_temp_<source>_*`` copy with no rows holds nothing.

A view, a table elsewhere, another source's copy or one holding a file that is not loaded is never
changed; a loader-shaped copy that is kept gets a note with the statement that deletes it.
"""

from __future__ import annotations

import re

import duckdb

from dango.ingestion.interrupts import reraise_if_interrupt
from dango.logging import get_logger
from dango.validation import quote_identifier

logger = get_logger(__name__)

LOADER_COLUMNS = [
    ("_dango_filename", "VARCHAR"),
    ("_dango_file_mtime", "TIMESTAMP"),
    ("_dango_loaded_at", "TIMESTAMP WITH TIME ZONE"),
    ("_dango_deleted", "BOOLEAN"),
]
_SCHEMA_COPY = re.compile(r"_temp_schema_\d+")


def _candidates(conn: duckdb.DuckDBPyConnection, source_name: str) -> list[str]:
    """Base tables of ``main`` named as the loader named its copies for this source."""
    own = re.compile(rf"_temp_{re.escape(source_name)}_\d+")
    rows = conn.execute(
        "SELECT table_name FROM duckdb_tables() WHERE database_name = current_database() "
        "AND schema_name = 'main' AND NOT temporary ORDER BY table_name"
    ).fetchall()
    return [n for (n,) in rows if own.fullmatch(n) or _SCHEMA_COPY.fullmatch(n)]


def _has_loader_columns(conn: duckdb.DuckDBPyConnection, table: str) -> bool:
    rows = conn.execute(
        "SELECT column_name, data_type FROM duckdb_columns() WHERE database_name = "
        "current_database() AND schema_name = 'main' AND table_name = ? ORDER BY column_index",
        [table],
    ).fetchall()
    return len(rows) > len(LOADER_COLUMNS) and list(rows[-4:]) == LOADER_COLUMNS


def _file_names(conn: duckdb.DuckDBPyConnection, table: str) -> set[str | None]:
    rows = conn.execute(
        f"SELECT DISTINCT _dango_filename FROM main.{quote_identifier(table)}"
    ).fetchall()
    return {r[0] for r in rows}


def _recorded_names(conn: duckdb.DuckDBPyConnection) -> dict[str, set[str]]:
    """Each source's loaded file names (base names, as the loader writes ``_dango_filename``)."""
    rows = conn.execute(
        "SELECT source_name, file_path FROM _dango_file_metadata "
        "WHERE status IN ('loaded', 'updated')"
    ).fetchall()
    names: dict[str, set[str]] = {}
    for source, path in rows:
        names.setdefault(str(source), set()).add(re.split(r"[\\/]", str(path))[-1])
    return names


def _proven(table: str, files: set[str | None], source_name: str, recorded: dict) -> bool:
    if not files:
        return not _SCHEMA_COPY.fullmatch(table)  # an empty copy named for this source
    mine = recorded.get(source_name, set())
    if not files <= mine:
        return False
    if _SCHEMA_COPY.fullmatch(table):  # the name says nothing: no other source may have them
        return not any(files & names for src, names in recorded.items() if src != source_name)
    return True


def sweep_temp_leftovers(conn: duckdb.DuckDBPyConnection, source_name: str) -> list[str]:
    """Drop this source's proven leftover copies; return a note for each one that is kept.

    The caller holds the dbt lock and has just synced *source_name* successfully. Never raises
    except for an interrupt: a failure is logged and leaves every table as it was.
    """
    notes: list[str] = []
    try:
        candidates = [t for t in _candidates(conn, source_name) if _has_loader_columns(conn, t)]
        if not candidates:
            return notes
        recorded = _recorded_names(conn)
        for table in candidates:
            files = _file_names(conn, table)
            if _proven(table, files, source_name, recorded):
                conn.execute(f"DROP TABLE main.{quote_identifier(table)}")
                logger.info("temp_leftover_dropped", source=source_name, table=table)
            elif table.startswith(f"_temp_{source_name}_") or files & recorded.get(
                source_name, set()
            ):
                notes.append(
                    f"main.{table} looks like a copy an older Dango version's file load left "
                    f"after it was stopped, but it holds files that are not loaded for "
                    f"{source_name}, so it is kept. If you no longer need it, delete it with "
                    f"DROP TABLE main.{table} on data/warehouse.duckdb."
                )
    except Exception as exc:
        reraise_if_interrupt(exc)
        logger.warning(
            "temp_leftover_sweep_failed", source=source_name, error_type=type(exc).__name__
        )
    return notes
