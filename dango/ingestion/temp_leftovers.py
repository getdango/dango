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
- it holds what one load wrote: one file name and one ``_dango_loaded_at`` time, 0 to 3600
  seconds after the second in its name (the loader named the copy, then made it, so the time
  follows the name; a real one was 0.18 s after). A source's raw table ends with the same four
  columns, so a user's copy of it passes the column check; it fails this one (many load times,
  or a name like a date, which as seconds is in 1970). When this cannot be checked, it fails;
- every file name in it is recorded in ``_dango_file_metadata`` as loaded for this source
  (``_temp_schema_*`` names no source, so its files must also be recorded for no other source);
- the proof: every row of it is already in ``raw_<source>.<source>``, each repeat counted
  (``EXCEPT ALL`` over every column except ``_dango_loaded_at`` and ``_dango_file_mtime``, which
  each load sets anew, leaves nothing). Each column must be in that table with the same type,
  both must be tables of this database (not views), and neither may use a collation.
  The checks above only pick out candidates: a user's own table can pass them all, but then
  nothing is lost when it is dropped, because all its rows are in the source's table. A check
  that fails or cannot run keeps the table.

A view, a table elsewhere, another source's copy, a copy that is not one load's, or a copy with a
row the source's table does not have is never changed. A dropped copy gets one line in the sync
output. A kept copy of one load that is named for
this source, or holds this source's files, gets a note with the statement that deletes it; any
other kept table gets no note.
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
LATEST_STAMP = 3600  # seconds after the name's second: much more than the loader ever took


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


def _one_load(conn: duckdb.DuckDBPyConnection, table: str) -> bool:
    """Whether a copy with rows holds one file stamped 0 to ``LATEST_STAMP`` s after its name."""
    try:
        named = int(table.rsplit("_", 1)[1])
        row = conn.execute(
            "SELECT count(DISTINCT _dango_filename), count(DISTINCT _dango_loaded_at), "
            "count(*) - count(_dango_loaded_at), min(epoch(_dango_loaded_at)) "
            f"FROM main.{quote_identifier(table)}"
        ).fetchone()
        if row is None:
            return False
        files, stamps, unstamped, first = row
        if files != 1 or stamps != 1 or unstamped != 0 or first is None:
            return False
        return 0 <= float(first) - named <= LATEST_STAMP
    except Exception as exc:
        reraise_if_interrupt(exc)
        return False  # cannot be checked (a name too long for a number, say): keep it


_SET_BY_EACH_LOAD = ("_dango_loaded_at", "_dango_file_mtime")


def _columns(conn: duckdb.DuckDBPyConnection, schema: str, table: str) -> list[tuple[str, str]]:
    return conn.execute(
        "SELECT column_name, data_type FROM duckdb_columns() WHERE database_name = "
        "current_database() AND schema_name = ? AND table_name = ? ORDER BY column_index",
        [schema, table],
    ).fetchall()


def _rows_all_loaded(conn: duckdb.DuckDBPyConnection, table: str, source_name: str) -> bool:
    """Whether every row of the copy, each repeat counted, is in ``raw_<source>.<source>``."""
    try:
        schema = f"raw_{source_name}"
        # Both must be tables of this database: a view named like the source's table can read
        # the copy itself. A column with a collation (COLLATE NOCASE) compares 'A' equal to 'a',
        # and duckdb_columns() does not show it, so the statement that made the table is read.
        made_by = conn.execute(
            "SELECT sql FROM duckdb_tables() WHERE database_name = current_database() AND NOT "
            "temporary AND ((schema_name = ? AND table_name = ?) OR (schema_name = 'main' AND "
            "table_name = ?))",
            [schema, source_name, table],
        ).fetchall()
        if len(made_by) != 2 or any("collate" in (sql or "").lower() for (sql,) in made_by):
            return False
        loaded = dict(_columns(conn, schema, source_name))
        compared = [(n, t) for n, t in _columns(conn, "main", table) if n not in _SET_BY_EACH_LOAD]
        if any(loaded.get(n) != t for n, t in compared):
            return False  # a column it lacks or has with another type (or no such table)
        cols = ", ".join(quote_identifier(n) for n, _ in compared)
        row = conn.execute(
            f"SELECT count(*) FROM (SELECT {cols} FROM main.{quote_identifier(table)} EXCEPT ALL "
            f"SELECT {cols} FROM {quote_identifier(schema)}.{quote_identifier(source_name)})"
        ).fetchone()
        return row is not None and row[0] == 0
    except Exception as exc:
        reraise_if_interrupt(exc)
        return False  # cannot be checked: keep it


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
    """Drop this source's proven leftover copies; return a line for each one dropped or kept.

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
            if files and not _one_load(conn, table):
                continue  # not what one load wrote (a user's copy of the raw table, say): kept
            if _proven(table, files, source_name, recorded) and _rows_all_loaded(
                conn, table, source_name
            ):
                conn.execute(f"DROP TABLE main.{quote_identifier(table)}")
                logger.info("temp_leftover_dropped", source=source_name, table=table)
                notes.append(
                    f"Removed main.{table}, a copy an older Dango version's file load left; "
                    f"all of its rows are in raw_{source_name}.{source_name}."
                )
            elif table.startswith(f"_temp_{source_name}_") or files & recorded.get(
                source_name, set()
            ):
                notes.append(
                    f"main.{table} looks like a copy an older Dango version's file load left "
                    f"after it was stopped, but Dango cannot confirm that all of its rows are in "
                    f"raw_{source_name}.{source_name}, so it is kept. If you no longer need it, "
                    f"delete it with DROP TABLE main.{table} on data/warehouse.duckdb."
                )
    except Exception as exc:
        reraise_if_interrupt(exc)
        logger.warning(
            "temp_leftover_sweep_failed", source=source_name, error_type=type(exc).__name__
        )
    return notes
