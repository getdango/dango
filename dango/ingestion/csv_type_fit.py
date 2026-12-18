"""dango/ingestion/csv_type_fit.py

Whether a later file's column fits the type the table locked in without changing a value.

``TRY_CAST`` alone accepts a decimal into a whole-number column (rounded), digits with leading
zeros into a number column (zeros dropped), a date-and-time into a date (time dropped) and a
nested value with more fields than the table's (fields dropped). A value fits when casting it to
the table's type and back gives the same value.

A table made in this run takes one type per column, chosen before any file loads
(``settled_type``): the type every file reads the column as; else, when CSV files disagree, text
(each CSV file then reads the column as text, so every value is exactly as written); else, for
JSON, a struct with the fields of every file (``struct_union``). A CSV column whose values are all
whole numbers and decimals, or ISO dates and date-and-times, that a DOUBLE or TIMESTAMP holds
without any change is that type instead of text (``value_shapes`` reads every value of every
file, ``lossless_type`` decides). Nothing else is widened: a file that does not fit is refused by
name. Level 1 module; local code, runs on Windows, macOS and Linux.
"""

from __future__ import annotations

from typing import Any

import duckdb

from dango.ingestion.interrupts import reraise_if_interrupt

TEXT = "VARCHAR"
_NUMBERS = frozenset(
    "TINYINT SMALLINT INTEGER BIGINT HUGEINT UTINYINT USMALLINT UINTEGER UBIGINT UHUGEINT "
    "FLOAT DOUBLE".split()
)
_ROW = "__dango_row"  # alias of a whole row: counting it reads every column (see csv_loader)
_EXACT_IN_DOUBLE = 9007199254740992  # 2^53: every whole number up to it is exact in a DOUBLE
_MOST_DIGITS = 15  # every decimal of up to 15 significant digits comes back from a DOUBLE
# no plus sign, leading zero, exponent, separator or space: a value written another way is text
_WHOLE_TEXT = "-?(0|[1-9][0-9]{0,15})"
_DECIMAL_TEXT = "-?(0|[1-9][0-9]*)[.][0-9]+"
_DATE_TEXT = "[0-9]{4}-[0-9]{2}-[0-9]{2}"
_STAMP_TEXT = _DATE_TEXT + "[ T][0-9]{2}:[0-9]{2}:[0-9]{2}([.][0-9]{1,6})?"
# the type a table column may have when a file's values are all of the shape of the key
FITS = {"DOUBLE": ("BIGINT", "DOUBLE"), "TIMESTAMP": ("DATE", "TIMESTAMP")}
# (values, all whole, all whole or decimal, all dates, all dates or date-and-times)
Shape = tuple[int, bool, bool, bool, bool]


def unconvertible_where(column: str, table_type: str) -> str:
    """A ``WHERE`` condition true for a value of *column* that cannot be converted to *table_type*."""
    return f"{column} IS NOT NULL AND TRY_CAST({column} AS {table_type}) IS NULL"


def changed_where(column: str, table_type: str, file_type: str) -> str:
    """A ``WHERE`` condition true for a value that converts to *table_type* but not back unchanged."""
    if _changes_meaning(table_type, file_type):
        return f"{column} IS NOT NULL"
    cast = f"TRY_CAST({column} AS {table_type})"
    # a leading plus is how the number is written, not a different number
    same = f"regexp_replace({column}, '^[+]', '')" if file_type == "VARCHAR" else column
    return (
        f"{column} IS NOT NULL AND {cast} IS NOT NULL AND "
        f"TRY_CAST({cast} AS {file_type}) IS DISTINCT FROM {same}"
    )


def _changes_meaning(table_type: str, file_type: str) -> bool:
    """True for a pair whose cast and back can hide a change: a time with a UTC offset and one
    without (both are read in the machine's time zone), or true/false and a number."""
    zoned = "TIMESTAMP WITH TIME ZONE"
    if table_type != file_type and zoned in (table_type, file_type):
        return True
    kinds = {table_type, file_type}
    return "BOOLEAN" in kinds and any(_is_number(kind) for kind in kinds)


def _is_number(kind: str) -> bool:
    """True for a DuckDB number type name."""
    return kind in _NUMBERS or kind.startswith("DECIMAL")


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


def _ident(name: str) -> str:
    """*name* as a quoted SQL identifier."""
    return '"' + name.replace('"', '""') + '"'


def _shape_checks(value: str) -> list[str]:
    """The aggregates of one column (read as text) that ``Shape`` holds."""
    whole = (
        f"(regexp_full_match({value}, '{_WHOLE_TEXT}') "
        f"AND abs(TRY_CAST({value} AS BIGINT)) <= {_EXACT_IN_DOUBLE})"
    )
    digits = f"trim(replace(replace({value}, '-', ''), '.', ''), '0')"
    # the DOUBLE printed back is the value written, less trailing zeros (10.50 -> 10.5)
    printed = f"regexp_replace(CAST(TRY_CAST({value} AS DOUBLE) AS VARCHAR), '[.]0$', '')"
    decimal = (
        f"(regexp_full_match({value}, '{_DECIMAL_TEXT}') AND length({digits}) <= {_MOST_DIGITS} "
        f"AND {printed} = regexp_replace({value}, '[.]?0+$', ''))"
    )
    date = (
        f"(regexp_full_match({value}, '{_DATE_TEXT}') "
        f"AND CAST(TRY_CAST({value} AS DATE) AS VARCHAR) = {value})"
    )
    written = (
        f"regexp_replace(regexp_replace(replace({value}, 'T', ' '), "
        f"'([.][0-9]*[1-9])0+$', '\\1'), '[.]0+$', '')"
    )
    stamp = (
        f"(regexp_full_match({value}, '{_STAMP_TEXT}') "
        f"AND CAST(TRY_CAST({value} AS TIMESTAMP) AS VARCHAR) = {written})"
    )

    def every(condition: str) -> str:
        """True when *condition* holds for every value of the column (no value counts as true)."""
        # a check that gives NULL (TRY_CAST of 2024-02-30) is a value that does not fit
        return f"coalesce(bool_and({value} IS NULL OR coalesce({condition}, false)), true)"

    return [
        f"count({value})",
        every(whole),
        every(f"{whole} OR {decimal}"),
        every(date),
        every(f"{date} OR {stamp}"),
    ]


def whole_file_checks(conn: duckdb.DuckDBPyConnection, source: str, checks: list[str]) -> list[Any]:
    """The aggregates *checks* over one read of the whole file, then the number of rows.

    *source* is the ``FROM`` text of the file. The whole row is counted: DuckDB 1.5 fails with an
    internal error that closes the database when it reads only some columns of a big file with
    bytes that are not UTF-8 past its sample. Raises the read's error.
    """
    row = conn.execute(
        f"SELECT {', '.join(checks)}, count({_ROW}) FROM {source} AS {_ROW}"
    ).fetchone()
    return list(row or ())


def value_shapes(
    conn: duckdb.DuckDBPyConnection, source: str, columns: list[str]
) -> dict[str, Shape]:
    """What every value of each of *columns* looks like, in one read of the whole file.

    *source* is the ``FROM`` text of the file with *columns* read as text. Raises the read's
    error (the caller then keeps the columns as they were).
    """
    checks = [check for column in columns for check in _shape_checks(_ident(column))]
    values = whole_file_checks(conn, source, checks)
    shapes: dict[str, Shape] = {}
    for i, column in enumerate(columns):
        count, whole, number, date, stamp = values[i * 5 : i * 5 + 5]
        shapes[column] = (int(count or 0), bool(whole), bool(number), bool(date), bool(stamp))
    return shapes


def lossless_type(shapes: list[Shape | None]) -> str | None:
    """The type that holds every value of a column in all its files unchanged, or None.

    BIGINT for whole numbers, DOUBLE when there are decimals too (every whole number up to
    2^53, every decimal of up to 15 significant digits whose DOUBLE prints back as written),
    DATE for ISO dates, TIMESTAMP when there are date-and-times too (no offset). None when a
    file could not be read, when no file has a value, or for any other value.
    """
    if not shapes or any(shape is None for shape in shapes):
        return None
    known = [shape for shape in shapes if shape is not None]
    if not sum(shape[0] for shape in known):
        return None
    for i, kind in enumerate(("BIGINT", "DOUBLE", "DATE", "TIMESTAMP"), start=1):
        if all(shape[i] for shape in known):
            return kind
    return None
