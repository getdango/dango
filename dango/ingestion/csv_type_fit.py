"""dango/ingestion/csv_type_fit.py

Whether a later file's column fits the type the table locked in without changing a value.

``TRY_CAST`` alone accepts a decimal into a whole-number column (rounded), digits with leading
zeros into a number column (zeros dropped), a date-and-time into a date (time dropped) and a
nested value with more fields than the table's (fields dropped). A value fits when casting it to
the table's type and back gives the same value.

A table made in this run takes one type per column, chosen before any file loads
(``settled_type``): the type every file reads the column as; else, when CSV files disagree, text
(each CSV file then reads the column as text, so every value is exactly as written); else, for
JSON, a struct with the fields of every file (``struct_union``). Dango never picks another number
or date type: a file that still does not fit is refused by name. Level 1 module; local code, runs
on Windows, macOS and Linux.
"""

from __future__ import annotations

from typing import Any

import duckdb

from dango.ingestion.interrupts import reraise_if_interrupt

TEXT = "VARCHAR"


def unconvertible_where(column: str, table_type: str) -> str:
    """A ``WHERE`` condition true for a value of *column* that cannot be converted to *table_type*."""
    return f"{column} IS NOT NULL AND TRY_CAST({column} AS {table_type}) IS NULL"


def changed_where(column: str, table_type: str, file_type: str) -> str:
    """A ``WHERE`` condition true for a value that converts to *table_type* but not back unchanged."""
    cast = f"TRY_CAST({column} AS {table_type})"
    # a leading plus is how the number is written, not a different number
    same = f"regexp_replace({column}, '^[+]', '')" if file_type == "VARCHAR" else column
    return (
        f"{column} IS NOT NULL AND {cast} IS NOT NULL AND "
        f"TRY_CAST({cast} AS {file_type}) IS DISTINCT FROM {same}"
    )


def mismatch_text(filename: str, column: str, table_type: str, changed: bool) -> list[str]:
    """The first lines of the type-mismatch error (never a value from the file)."""
    if changed:
        problem = (
            "but this file has a value in that column that would change if loaded as that "
            "type (a decimal rounded to a whole number, leading zeros dropped, a time dropped "
            "from a date-and-time, or fields of a nested value left out)."
        )
    else:
        problem = "but this file has a value in that column that cannot be converted to that type."
    return [
        f"❌ Column type mismatch detected in '{filename}'",
        "",
        f"Column '{column}' is type {table_type} in the existing table, {problem}",
    ]


def settled_type(
    conn: duckdb.DuckDBPyConnection, votes: list[tuple[str, bool]]
) -> tuple[str | None, bool]:
    """The one type of a column, from the types its files read it as, in load order.

    *votes* are ``(type, from a CSV file)`` of the files that hold a value in the column. Returns
    ``(type, text)``: *text* is True when the CSV files disagree, and then every CSV file reads
    the column as text. Otherwise the type all files agree on, or a struct with the fields of
    every JSON file; None when there is no vote or no such type (the table keeps the first file's
    type, and a file that does not fit it is refused by name).
    """
    if len({kind for kind, from_csv in votes if from_csv}) > 1:
        return TEXT, True
    kinds = list(dict.fromkeys(kind for kind, _from_csv in votes))
    if len(kinds) <= 1:
        return (kinds[0] if kinds else None), False
    return struct_union(conn, kinds), False


def struct_union(conn: duckdb.DuckDBPyConnection, kinds: list[str]) -> str | None:
    """The struct (or list of structs) type that holds each of *kinds* by adding fields, or None.

    A field both types have must have the same type in both (no number or date is widened).
    """
    try:
        merged: Any = conn.sqltype(kinds[0])
        for kind in kinds[1:]:
            merged = _with_fields_of(conn, merged, conn.sqltype(kind))
            if merged is None:
                return None
        return str(merged)
    except duckdb.Error as exc:
        reraise_if_interrupt(exc)
        return None


def _with_fields_of(conn: duckdb.DuckDBPyConnection, first: Any, other: Any) -> Any:
    """*first* with the fields *other* adds, or None when they differ in another way."""
    if str(first) == str(other):
        return first
    if first.id == "struct" and other.id == "struct":
        fields = dict(first.children)
        for name, kind in other.children:
            if name in fields:
                fields[name] = _with_fields_of(conn, fields[name], kind)
                if fields[name] is None:
                    return None
            else:
                fields[name] = kind
        return conn.struct_type(fields)
    if first.id == "list" and other.id == "list":
        child = _with_fields_of(conn, first.children[0][1], other.children[0][1])
        return None if child is None else conn.list_type(child)
    return None
