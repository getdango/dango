"""dango/ingestion/csv_late_values.py

Which columns of a file DuckDB's own type would change, so the file is read with them as text.

DuckDB works out a column's type from its first 20,480 rows. A value further down that does not fit
is then changed without an error (a whole-number column rounds a later ``2.5`` to 3, drops the
zeros of ``007``; a date column drops the time of a later timestamp) or fails the read (``N/A``, a
number too big for BIGINT). A DOUBLE column cannot hold every whole number above 2^53 and rounds it,
wherever it is in the file. ``csv_text_columns`` finds those columns of a CSV file, by reading the
file once more with them as text (one parallel pass); the file is then loaded with them as text,
exactly as written. Dango never picks another number or date type. DuckDB's own DATE, TIMESTAMP
and TIME reads also change some values anywhere in the file without an error (a DATE drops an
invalid time such as ``25:00:00``); ``changed_dates_and_times`` finds those columns of any CSV file
(a declared date format reads its own kind, so only the other kinds), and they are read as text too. A JSON file with a late value
is read in full (``json_has_late_value``, the keys and types come from every row), and a JSON
DOUBLE column holding such a whole number is read as text (``json_text_columns``). Level 1 module;
local code, runs on Windows, macOS and Linux.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path

import duckdb

from dango.ingestion.csv_read_options import read_expression
from dango.ingestion.csv_type_fit import whole_file_checks

SAMPLED_SUFFIXES = (".csv", ".json", ".jsonl", ".ndjson")
# A file with more than 20,480 rows has at least one byte a row (a blank line is a row);
# smaller files were sampled whole
MIN_BYTES = 20480
_WHOLE = ("BIGINT", "INTEGER", "SMALLINT", "TINYINT", "HUGEINT", "UBIGINT", "UINTEGER")
_DOUBLE = ("DOUBLE", "FLOAT")
_INTEGER = "[+-]?[0-9]+"
_LEADING_ZERO = "[+-]?0[0-9]+"  # DuckDB reads such a column as text when it sees one
_LEADING_ZERO_DECIMAL = "[+-]?0[0-9].*"  # 007.5: DuckDB reads it as text in its sample
_EXACT_IN_DOUBLE = 9007199254740992  # 2^53: every whole number up to it is exact in a DOUBLE
_ROW = "__dango_row"  # alias of a whole row of the file
_NONE = "(empty)"  # how sniff_csv shows that no quote or escape character was found
TIME_KINDS = ("DATE", "TIMESTAMP", "TIME")  # the types DuckDB itself parses as dates and times
# a time (minutes or seconds, a fraction) followed by more than spaces: a zone or other text
_AFTER_TIME = ":[0-9]+([.][0-9]*)?[[:space:]]*[^[:space:]0-9.:]"
_PAST_MICROSECONDS = "[.][0-9]{6}[0-9]*[1-9]"  # a digit DuckDB drops (it keeps microseconds)
_CONVERTING = re.compile(r'Error when converting column "(.*?)"\. Could not convert')


def is_big_enough(path: str) -> bool:
    """True for a CSV or JSON file that may have rows past the type sample."""
    if Path(path).suffix.lower() not in SAMPLED_SUFFIXES:
        return False
    try:
        return Path(path).stat().st_size > MIN_BYTES
    except OSError:
        return False


def late_quote(
    conn: duckdb.DuckDBPyConnection, quoted_path: str, *, padded: bool
) -> tuple[str, str] | None:
    """The quote and escape characters of a CSV file whose first quoted value is past the sample.

    DuckDB guesses the quote character from its sample: a file with no quoted value there is
    read with none, so a later ``"1,234"`` or a value over two lines is split into the wrong
    fields. When the sample shows no quote and the file holds a ``"``, the quote is guessed from
    every row. Only the quote and escape are taken: column types still come from the sample.
    """
    pad = ", null_padding=true" if padded else ""
    sniff = "SELECT Quote, Escape FROM sniff_csv('" + quoted_path + "'"
    sampled = conn.execute(sniff + pad + ")").fetchone()
    if sampled is None or sampled[0] != _NONE or not _holds_quote(quoted_path.replace("''", "'")):
        return None
    whole = conn.execute(sniff + ", sample_size=-1" + pad + ")").fetchone()
    if whole is None or whole[0] == _NONE:
        return None
    return whole[0], "" if whole[1] == _NONE else whole[1]


def _holds_quote(path: str) -> bool:
    with open(path, "rb") as handle:
        while chunk := handle.read(1 << 20):
            if b'"' in chunk:
                return True
    return False


def converting_column(error: BaseException) -> str | None:
    """The column DuckDB names in a CSV value that failed to convert, or None."""
    if not isinstance(error, duckdb.ConversionException):
        return None
    match = _CONVERTING.search(str(error))
    return match.group(1) if match else None


def _ident(name: str) -> str:
    """*name* as a quoted SQL identifier."""
    return '"' + name.replace('"', '""') + '"'


def _whole_checks(value: str, kind: str) -> tuple[str, str]:
    """(a value a whole-number column of *kind* would change, a value it cannot hold)."""
    held = f"TRY_CAST({value} AS {kind})"
    changed = (
        f"{value} IS NOT NULL AND {held} IS NOT NULL AND (NOT regexp_full_match({value}, "
        f"'{_INTEGER}') OR regexp_full_match({value}, '{_LEADING_ZERO}'))"
    )
    return changed, f"{value} IS NOT NULL AND {held} IS NULL"


def _double_checks(value: str) -> tuple[str, str]:
    """(a value a DOUBLE column would change, a value it cannot hold).

    A whole number above 2^53 is rounded; leading zeros (``007.5``) are dropped.
    """
    big = f"coalesce(abs(TRY_CAST({value} AS HUGEINT)) > {_EXACT_IN_DOUBLE}, true)"
    rounded = f"(regexp_full_match({value}, '{_INTEGER}') AND {big})"
    changed = (
        f"{value} IS NOT NULL AND ({rounded} OR regexp_full_match({value}, "
        f"'{_LEADING_ZERO_DECIMAL}'))"
    )
    return changed, f"{value} IS NOT NULL AND TRY_CAST({value} AS DOUBLE) IS NULL"


def csv_text_columns(
    conn: duckdb.DuckDBPyConnection,
    read: Callable[[dict[str, str]], str],
    file_types: dict[str, str],
    *,
    big: bool,
    dates: bool = True,
) -> tuple[set[str], set[str]]:
    """The columns of a CSV file to read as text so that no value changes.

    *read(types)* is the ``FROM`` text of the file with those columns' types set. DOUBLE columns
    are checked in every file; in a file *big* enough to have rows past DuckDB's sample, so are
    whole-number columns (a fraction, leading zeros, text or a number too big), DATE columns (a
    time; read as TIMESTAMP, unless *dates* is False) and every other typed column (a value that
    does not convert makes the read fail, and that column is text).

    Returns ``(text, fails_only)``: *fails_only* are the columns of *text* whose only odd values
    would make the normal read fail (it names the line) rather than change without an error.
    """
    text: set[str] = set()
    changes: set[str] = set()
    stamps = {c for c, kind in file_types.items() if big and dates and kind == "DATE"}
    for _attempt in range(len(file_types) + 1):
        overrides = dict.fromkeys(sorted(text), "VARCHAR")  # found by a failed read below
        checks: list[tuple[str, str, str]] = []  # column, would change, cannot hold
        for column, kind in file_types.items():
            if column in text or kind == "VARCHAR":
                continue
            value = f"NULLIF(trim({_ident(column)}), '')"
            if kind in _DOUBLE:
                overrides[column] = "VARCHAR"
                checks.append((column, *_double_checks(value)))
            elif not big:
                continue
            elif kind in _WHOLE:
                overrides[column] = "VARCHAR"
                checks.append((column, *_whole_checks(value, kind)))
            elif column in stamps:
                overrides[column] = "TIMESTAMP"
                ident = _ident(column)
                checks.append((column, f"{ident} <> CAST({ident} AS DATE)", "false"))
        if not checks and not big:
            return text, text - changes
        select = "".join(f"bool_or({changed}), bool_or({fails}), " for _c, changed, fails in checks)
        try:
            # counting the whole row reads and converts every column: a value of another typed
            # column that does not convert fails the read, naming the column. It also keeps
            # DuckDB 1.5 from failing with an internal error (that closes the database) when it
            # reads only some columns of a file with bytes that are not UTF-8 past its sample
            row = conn.execute(
                f"SELECT {select}count({_ROW}) FROM {read(overrides)} AS {_ROW}"
            ).fetchone()
        except duckdb.ConversionException as exc:
            failed = converting_column(exc)
            if failed in stamps:
                stamps.discard(failed)  # not a date DuckDB can read as a timestamp: read as is
            elif failed is not None and failed in file_types and failed not in text:
                text.add(failed)
            else:
                raise
            continue
        hits = list(row or ())
        for i, (column, _changed, _fails) in enumerate(checks):
            if i * 2 + 1 < len(hits) and (hits[i * 2] or hits[i * 2 + 1]):
                text.add(column)
                if hits[i * 2]:
                    changes.add(column)
        return text, text - changes
    return text, text - changes


def _changed_time(value: str, kind: str) -> str:
    """True for a value DuckDB reads as *kind* (DATE, TIMESTAMP or TIME) but not as written.

    *value* is the column read as text, trimmed. Only DuckDB's own reading (no date format) is
    looked at: a value it reads some other way is NULL in these casts and counts as unchanged
    (DuckDB's read with a format fails on a value that does not match it). A DATE drops all that
    follows the date: the date-and-time must be the date at midnight (an invalid time such as
    ``25:00:00`` is not one). A TIMESTAMP moves ``24:00:00`` to the next day; a TIME drops
    trailing text. All three drop a time zone or other text after the time, and digits past the
    microsecond. A value with no digit (``infinity``, ``epoch``) is read as text too.
    """
    stamp = f"TRY_CAST({value} AS TIMESTAMP)"
    lossy = [
        f"regexp_matches({value}, '{_AFTER_TIME}')",
        f"regexp_matches({value}, '{_PAST_MICROSECONDS}')",
        f"NOT regexp_matches({value}, '[0-9]')",
    ]
    if kind == "DATE":
        lossy.append(f"{stamp} IS DISTINCT FROM CAST(TRY_CAST({value} AS DATE) AS TIMESTAMP)")
    elif kind == "TIMESTAMP":
        lossy.append(f"regexp_matches({value}, '[ T]24:')")
    else:
        lossy.append(f"TRY_CAST('2000-01-01 ' || {value} AS TIMESTAMP) IS NULL")
    return f"TRY_CAST({value} AS {kind}) IS NOT NULL AND ({' OR '.join(lossy)})"


def changed_dates_and_times(
    conn: duckdb.DuckDBPyConnection, source: str, file_types: dict[str, str]
) -> set[str]:
    """The DATE, TIMESTAMP and TIME columns of a CSV file holding a value DuckDB would change.

    DuckDB reads such a value without an error: ``2024-01-07 25:00:00`` in a DATE column is
    stored as 2024-01-07. *source* is the ``FROM`` text of the file with every column read as
    text; every value of the file is checked in one read (aggregates only). Read those columns as
    text: every value then stays exactly as written. Raises the read's error.
    """
    columns = [c for c, kind in file_types.items() if kind in TIME_KINDS]
    if not columns:
        return set()
    checks = []
    for column in columns:
        value = f"NULLIF(trim({_ident(column)}), '')"
        checks.append(f"coalesce(bool_or({_changed_time(value, file_types[column])}), false)")
    found = whole_file_checks(conn, source, checks)
    return {column for column, hit in zip(columns, found, strict=False) if hit}


def json_has_late_value(
    conn: duckdb.DuckDBPyConnection, quoted_path: str, file_types: dict[str, str]
) -> bool:
    """True when a whole-number or DATE column of a JSON file has a fraction or a time.

    The columns are read as DOUBLE and TIMESTAMP only to look; the file is then read in full.
    """
    whole = [c for c, kind in file_types.items() if kind in _WHOLE]
    dates = [c for c, kind in file_types.items() if kind == "DATE"]
    if not whole and not dates:
        return False
    wider = {**dict.fromkeys(whole, "DOUBLE"), **dict.fromkeys(dates, "TIMESTAMP")}
    source = read_expression("read_json_auto", quoted_path, types={**file_types, **wider})
    checks = [f"bool_or({_ident(c)} <> round({_ident(c)}))" for c in whole]
    checks += [f"bool_or({_ident(c)} <> CAST({_ident(c)} AS DATE))" for c in dates]
    row = conn.execute(f"SELECT {', '.join(checks)} FROM {source}").fetchone()
    return any(row or ())


def json_text_columns(
    conn: duckdb.DuckDBPyConnection, quoted_path: str, file_types: dict[str, str]
) -> set[str]:
    """The DOUBLE columns of a JSON file holding a whole number above 2^53 (read them as text).

    Only those columns are read, as text (a JSON number read as VARCHAR keeps its digits).
    """
    doubles = [c for c, kind in file_types.items() if kind in _DOUBLE]
    if not doubles:
        return set()
    source = read_expression("read_json_auto", quoted_path, types=dict.fromkeys(doubles, "VARCHAR"))
    checks = []
    for column in doubles:
        changed, fails = _double_checks(f"NULLIF(trim({_ident(column)}), '')")
        checks.append(f"bool_or(({changed}) OR ({fails}))")
    row = conn.execute(f"SELECT {', '.join(checks)} FROM {source}").fetchone()
    return {c for c, hit in zip(doubles, row or (), strict=False) if hit}
