"""dango/utils/orphan_proof.py

Which of the tables the orphan scan found does the warehouse itself show Dango's loaders created?

A table is proven when it is a table (not a view), the warehouse recorded its name, and its columns
are the loader's. A recorded name alone is not enough: the user may have made a table of that name
since.
- dlt: the name is in a table list of that schema's `_dlt_version` (any row: dlt writes a new list
  without a table it stopped loading); it has `_dlt_id` with `_dlt_load_id` (a nested table:
  `_dlt_parent_id` and `_dlt_list_idx`); and dlt recorded every one of its columns for that name.
  dlt's own three tables need the name only. NOT NULL is not required: the full-refresh swap copies
  tables with `CREATE TABLE AS`, which drops it.
- file sources: it is `raw_<n>.<n>`, `main._dango_file_metadata` has rows for `<n>`, and it has the
  four `_dango_*` columns the file loader adds.
Anything else, and anything that cannot be read, is kept; so are tables dlt loads without its
columns (Arrow and pandas data). A schema with a `_dlt_version` is dropped from only
when every candidate in it is proven AND the `_dlt_version` is one of them: dropping tables while
the record stays would leave it naming tables that are gone, and a source loading there again would
fail. So nothing is dropped from `raw` with a record (dlt's tables there are never candidates).
Read-only; runs on Windows, macOS and Linux.
"""

from __future__ import annotations

import json
from typing import Any, NamedTuple

from dango.validation import quote_identifier as _quoted

__all__ = ["ProofSplit", "split_by_proof"]

_DLT_OWN = frozenset({"_dlt_loads", "_dlt_pipeline_state", "_dlt_version"})
_DLT_ROW = frozenset({"_dlt_id", "_dlt_load_id"})
_DLT_NESTED_ROW = frozenset({"_dlt_id", "_dlt_parent_id", "_dlt_list_idx"})
_FILE_ROW = frozenset(
    {"_dango_filename", "_dango_file_mtime", "_dango_loaded_at", "_dango_deleted"}
)


class ProofSplit(NamedTuple):
    """`proven`: rows that may be dropped. `kept`: lines to print. `kept_tables`: (schema, table)."""

    proven: list[tuple[str, str, str]]
    kept: list[str]
    kept_tables: set[tuple[str, str]]


def _dlt_recorded(conn: Any, schema: str) -> dict[str, set[str]]:
    """Recorded columns by table name, over every list in ``<schema>._dlt_version``.

    Empty if any list cannot be read.
    """
    try:
        rows = conn.execute(
            "SELECT schema FROM query_table(?)", [f"{_quoted(schema)}._dlt_version"]
        ).fetchall()
        recorded: dict[str, set[str]] = {}
        for (stored,) in rows:
            tables = json.loads(stored)["tables"]
            if not isinstance(tables, dict):
                return {}
            for name, table in tables.items():
                columns = table.get("columns", {})
                recorded.setdefault(name, set()).update(columns.keys())
        return recorded
    except Exception:
        return {}


def _columns(conn: Any) -> dict[tuple[str, str], set[str]]:
    """Column names of every table in the warehouse."""
    found: dict[tuple[str, str], set[str]] = {}
    for schema, table, column in conn.execute(
        "SELECT table_schema, table_name, column_name FROM information_schema.columns"
    ).fetchall():
        found.setdefault((schema, table), set()).add(column)
    return found


def _is_dlts(table: str, columns: set[str], recorded: set[str]) -> bool:
    """Does a table whose name dlt recorded also look like the one dlt made?"""
    if table in _DLT_OWN:
        return True
    return (_DLT_ROW <= columns or _DLT_NESTED_ROW <= columns) and columns <= recorded


def _file_sources(conn: Any) -> set[str]:
    """Source names that have file metadata rows; empty when there is none or it cannot be read."""
    try:
        rows = conn.execute("SELECT source_name FROM main._dango_file_metadata").fetchall()
    except Exception:
        return set()
    return {str(row[0]) for row in rows}


def _unproven_line(schema: str, table: str, kind: str | None, name_recorded: bool) -> str:
    drop = "DROP VIEW" if kind == "VIEW" else "DROP TABLE"
    if name_recorded and kind == "BASE TABLE":
        why = (
            "a load once recorded this name, but its columns do not show that the load made this "
            "table (it may be your own)"
        )
    else:
        why = "Dango has no record that it created it"
    return (
        f"Kept {schema}.{table}: {why}, so 'dango db clean' "
        f"leaves it. To remove it yourself you need a DuckDB client, or the duckdb Python package "
        f"installed with Dango: run {drop} {_quoted(schema)}.{_quoted(table)} on "
        f"data/warehouse.duckdb."
    )


def _held_line(schema: str, tables: list[str], blockers: list[str], record_goes: bool) -> str:
    """The line for the proven *tables* of *schema* that stay although they could be proven.

    *record_goes*: the schema's `_dlt_version` is itself a proven candidate, so *blockers* are all
    that holds the schema.
    """
    names = ", ".join(f"{schema}.{table}" for table in tables)
    them = "it" if len(tables) == 1 else "them"
    if record_goes:
        they = "it stays" if len(tables) == 1 else "they stay"
        until = ", ".join(f"{schema}.{table}" for table in blockers)
        verb = "is" if len(blockers) == 1 else "are"
        return (
            f"Kept {names}: Dango drops nothing from {schema} while it keeps something there, so "
            f"{they} until {until} {verb} removed; a later 'dango db clean' then removes {them}."
        )
    if "_dlt_version" in blockers:  # removing it would remove the proof as well
        return (
            f"Kept {names}: Dango drops nothing from {schema} while it keeps something there, and "
            f"without a usable dlt record it cannot show later that it created {them}, so "
            f"'dango db clean' leaves {them}."
        )
    # the record is never a candidate: `raw`, or a schema a configured source loads into
    return (
        f"Kept {names}: dlt's record in {schema} stays, and a source that loads into {schema} "
        f"needs the tables it lists, so 'dango db clean' does not remove {them}."
    )


def split_by_proof(conn: Any, rows: list[tuple[str, str, str]]) -> ProofSplit:
    """Split orphan candidates (schema, table, size) into those with proof and those to keep.

    dlt's own `_dlt_*` tables need the same proof. In a schema that has a `_dlt_version`, one
    unproven candidate, or a `_dlt_version` that is not itself being dropped, keeps every candidate
    of that schema.
    """
    kinds = {
        (schema, table): kind
        for schema, table, kind in conn.execute(
            "SELECT table_schema, table_name, table_type FROM information_schema.tables"
        ).fetchall()
    }
    columns = _columns(conn)
    file_sources = _file_sources(conn)
    records: dict[str, dict[str, set[str]]] = {}
    proven: list[tuple[str, str, str]] = []
    lines: list[str] = []
    unproven: dict[str, list[str]] = {}

    for row in rows:
        schema, table, _size = row
        if schema not in records:
            records[schema] = _dlt_recorded(conn, schema)
        kind = kinds.get((schema, table))
        found = columns.get((schema, table), set())
        recorded = records[schema].get(table)
        file_table = schema == f"raw_{table}" and table in file_sources
        proof = (recorded is not None and _is_dlts(table, found, recorded)) or (
            file_table and _FILE_ROW <= found
        )
        if kind == "BASE TABLE" and proof:
            proven.append(row)
        else:
            unproven.setdefault(schema, []).append(table)
            name_recorded = recorded is not None or file_table
            lines.append(_unproven_line(schema, table, kind, name_recorded))

    kept = {(schema, table) for schema, tables in unproven.items() for table in tables}
    candidates = {row[:2] for row in proven}
    for schema in dict.fromkeys(row[0] for row in proven):
        if (schema, "_dlt_version") not in kinds:
            continue
        record_goes = (schema, "_dlt_version") in candidates
        blockers = unproven.get(schema, [])
        if record_goes and not blockers:
            continue  # the record and everything it lists go together
        held = [table for s, table, _size in proven if s == schema]
        kept.update((schema, table) for table in held)
        lines.append(_held_line(schema, held, blockers, record_goes))

    return ProofSplit([row for row in proven if row[:2] not in kept], lines, kept)
