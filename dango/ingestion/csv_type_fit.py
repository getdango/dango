"""dango/ingestion/csv_type_fit.py

Whether a later file's column fits the type the table locked in without changing a value.

``TRY_CAST`` alone accepts a decimal into a whole-number column (rounded), digits with leading
zeros into a number column (zeros dropped), a date-and-time into a date (time dropped) and a
nested value with more fields than the table's (fields dropped). A value fits when casting it to
the table's type and back gives the same value. A table made in this run holds no rows yet, so
each of its columns first takes the type every new file fits (``widen_new_table``). Level 1 module; local code, runs
on Windows, macOS and Linux.
"""

from __future__ import annotations

from collections.abc import Callable

import duckdb

from dango.ingestion.interrupts import reraise_if_interrupt
from dango.validation import quote_identifier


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


def widen_new_table(
    conn: duckdb.DuckDBPyConnection,
    target_table: str,
    table_types: dict[str, str],
    files_types: list[dict[str, str]],
    fits: Callable[[str], bool],
) -> dict[str, tuple[str, str]]:
    """Give each column of an EMPTY *target_table* a type every file so far fits.

    Returns ``{column: (type before, type now)}`` for the columns changed. The wider type is
    DuckDB's own union of the two (whole numbers and decimals give DOUBLE, a date and a timestamp
    give TIMESTAMP, anything and text give VARCHAR, structs get the fields of both). The union of
    NULLs is not always a type real values fit (a whole number and a date give DATE), so after
    each change *fits(column)* must say every file read so far still fits; if not, the column
    becomes VARCHAR, and if that does not fit either it keeps its type and the file that does not
    fit is refused by name. A pair DuckDB cannot unite, or a table that refuses the change, is
    left as it is.
    """
    changes: dict[str, tuple[str, str]] = {}
    types = dict(table_types)
    for file_types in files_types:
        for column, file_type in file_types.items():
            table_type = types.get(column)
            if table_type is None or table_type == file_type:
                continue
            try:
                union = conn.execute(
                    f"SELECT typeof(x) FROM (SELECT NULL::{table_type} AS x "
                    f"UNION ALL SELECT NULL::{file_type}) LIMIT 1"
                ).fetchone()
                if not union or union[0] == table_type:
                    continue
                chosen = table_type
                for kind in dict.fromkeys((str(union[0]), "VARCHAR", table_type)):
                    conn.execute(
                        f"ALTER TABLE {target_table} ALTER COLUMN {quote_identifier(column)} "
                        f"SET DATA TYPE {kind}"
                    )
                    chosen = kind
                    if kind == table_type or fits(column):
                        break
            except duckdb.Error as exc:
                reraise_if_interrupt(exc)
                continue
            types[column] = chosen
            if chosen != table_type:
                changes[column] = (changes.get(column, (table_type, ""))[0], chosen)
    return changes
