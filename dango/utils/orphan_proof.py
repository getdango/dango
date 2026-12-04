"""dango/utils/orphan_proof.py

Which of the tables the orphan scan found does the warehouse itself show Dango's loaders created?

A table is proven when it is a table (not a view) and either dlt recorded its name in a table list of
that schema's `_dlt_version` (any row: dlt writes a new list without a table it stopped loading), or
it is `raw_<n>.<n>` and `main._dango_file_metadata` has rows for the file source `<n>`. Anything
else, and anything that cannot be read, is kept. A schema with a `_dlt_version` is dropped from only
when every candidate in it is proven: dropping some of its tables would leave dlt's record naming
tables that are gone, and a source loading there again would fail. Read-only; runs on Windows, macOS
and Linux.
"""

from __future__ import annotations

import json
from typing import Any, NamedTuple

from dango.validation import quote_identifier as _quoted

__all__ = ["ProofSplit", "split_by_proof"]


class ProofSplit(NamedTuple):
    """`proven`: rows that may be dropped. `kept`: lines to print. `kept_tables`: (schema, table)."""

    proven: list[tuple[str, str, str]]
    kept: list[str]
    kept_tables: set[tuple[str, str]]


def _dlt_recorded(conn: Any, schema: str) -> set[str]:
    """Table names in every list stored in ``<schema>._dlt_version``; empty if any cannot be read."""
    try:
        rows = conn.execute(
            "SELECT schema FROM query_table(?)", [f"{_quoted(schema)}._dlt_version"]
        ).fetchall()
        names: set[str] = set()
        for (stored,) in rows:
            tables = json.loads(stored)["tables"]
            if not isinstance(tables, dict):
                return set()
            names.update(tables)
        return names
    except Exception:
        return set()


def _file_sources(conn: Any) -> set[str]:
    """Source names that have file metadata rows; empty when there is none or it cannot be read."""
    try:
        rows = conn.execute("SELECT source_name FROM main._dango_file_metadata").fetchall()
    except Exception:
        return set()
    return {str(row[0]) for row in rows}


def _unproven_line(schema: str, table: str, kind: str | None) -> str:
    drop = "DROP VIEW" if kind == "VIEW" else "DROP TABLE"
    return (
        f"Kept {schema}.{table}: Dango has no record that it created it (to remove it yourself, "
        f"run {drop} {_quoted(schema)}.{_quoted(table)} on data/warehouse.duckdb)."
    )


def _held_line(schema: str, tables: list[str], unproven: list[str], will_go: bool) -> str:
    """The line for the proven *tables* of *schema* that stay because of the *unproven* ones."""
    names = ", ".join(f"{schema}.{table}" for table in tables)
    blockers = ", ".join(f"{schema}.{table}" for table in unproven)
    line = (
        f"Kept {names}: Dango drops nothing from {schema} while it keeps something there, so "
        f"they stay until {blockers} is removed"
    )
    return f"{line}; a later 'dango db clean' then removes them." if will_go else f"{line}."


def split_by_proof(conn: Any, rows: list[tuple[str, str, str]]) -> ProofSplit:
    """Split orphan candidates (schema, table, size) into those with proof and those to keep.

    dlt's own `_dlt_*` tables need the same proof. In a schema that has a `_dlt_version`, one
    unproven candidate keeps every candidate of that schema.
    """
    kinds = {
        (schema, table): kind
        for schema, table, kind in conn.execute(
            "SELECT table_schema, table_name, table_type FROM information_schema.tables"
        ).fetchall()
    }
    file_sources = _file_sources(conn)
    records: dict[str, set[str]] = {}
    proven: list[tuple[str, str, str]] = []
    lines: list[str] = []
    unproven: dict[str, list[str]] = {}

    for row in rows:
        schema, table, _size = row
        if schema not in records:
            records[schema] = _dlt_recorded(conn, schema)
        kind = kinds.get((schema, table))
        from_files = schema == f"raw_{table}" and table in file_sources
        if kind == "BASE TABLE" and (table in records[schema] or from_files):
            proven.append(row)
        else:
            unproven.setdefault(schema, []).append(table)
            lines.append(_unproven_line(schema, table, kind))

    kept = {(schema, table) for schema, tables in unproven.items() for table in tables}
    for schema, blockers in unproven.items():
        if (schema, "_dlt_version") not in kinds:
            continue
        held = [table for s, table, _size in proven if s == schema]
        if held:
            kept.update((schema, table) for table in held)
            # without its record nothing here can be proven later
            lines.append(_held_line(schema, held, blockers, "_dlt_version" not in blockers))

    return ProofSplit([row for row in proven if row[:2] not in kept], lines, kept)
