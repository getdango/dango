"""dango/ingestion/csv_late_values.py

Values past DuckDB's type sample that DuckDB converts without an error.

DuckDB works out a column's type from its first 20,480 rows. A whole-number column then rounds a
later ``2.5`` to 3 and a date column drops the time of a later timestamp, with no error. For a
file big enough to have such rows, the whole-number and date columns are read once more as
DOUBLE and TIMESTAMP (one parallel pass) and any column holding a fraction or a time is returned
with the wider type, to read the file with. Level 1 module; local code, runs on Windows, macOS and
Linux.
"""

from __future__ import annotations

from pathlib import Path

import duckdb

from dango.ingestion.csv_read_options import read_expression

SAMPLED_SUFFIXES = (".csv", ".json", ".jsonl", ".ndjson")
# A file with more than 20,480 rows has at least one byte a row (a blank line is a row);
# smaller files were sampled whole
MIN_BYTES = 20480
_WHOLE = ("BIGINT", "INTEGER", "SMALLINT", "TINYINT", "HUGEINT", "UBIGINT", "UINTEGER")


def is_big_enough(path: str) -> bool:
    """True for a CSV or JSON file that may have rows past the type sample."""
    if Path(path).suffix.lower() not in SAMPLED_SUFFIXES:
        return False
    try:
        return Path(path).stat().st_size > MIN_BYTES
    except OSError:
        return False


def late_value_types(
    conn: duckdb.DuckDBPyConnection,
    read_function: str,
    quoted_path: str,
    *,
    padded: bool,
    file_types: dict[str, str],
) -> dict[str, str]:
    """The wider ``types`` of the columns holding a late fraction or time ({} if none).

    A CSV file is then read with them. A JSON file is read in full instead (explicit columns would
    drop a key that first appears late), so for JSON only "is the dict empty" matters.
    """
    whole = [c for c, kind in file_types.items() if kind in _WHOLE]
    dates = [c for c, kind in file_types.items() if kind == "DATE"]
    if not whole and not dates:
        return {}
    wider = {**dict.fromkeys(whole, "DOUBLE"), **dict.fromkeys(dates, "TIMESTAMP")}
    json = read_function == "read_json_auto"
    source = read_expression(
        read_function,
        quoted_path,
        padded=padded,
        types={**file_types, **wider} if json else wider,
    )

    def ident(name: str) -> str:
        """*name* as a quoted SQL identifier."""
        return '"' + name.replace('"', '""') + '"'

    checks = [f"bool_or({ident(c)} <> round({ident(c)}))" for c in whole]
    checks += [f"bool_or({ident(c)} <> CAST({ident(c)} AS DATE))" for c in dates]
    row = conn.execute(f"SELECT {', '.join(checks)} FROM {source}").fetchone()
    hits = {c: wider[c] for c, hit in zip(whole + dates, row or (), strict=False) if hit}
    if not hits:
        return {}
    return hits
