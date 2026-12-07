"""dango/ingestion/csv_read_options.py

How a data file is read, and the checks on a file's shape that need no query on its rows.

A CSV file is read as DuckDB reads it, except in two cases. If a row of its first 20,480 rows has a
different number of fields than the header, DuckDB cannot settle on a delimiter and reads the whole
file as one column (or as a different set of columns): such a file is read with
``null_padding=true``, which gives a short row NULLs for the missing fields. A file whose types
have to be worked out from every row (``sample_size=-1``) is read that way only after a value past
DuckDB's sample failed to convert. Level 1 module (no SQL, no I/O except ``is_blank_file``); local
code, runs on Windows, macOS and Linux.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import duckdb

from dango.ingestion.file_error_text import FileShapeError

# Dango's own columns start with this; a file with such a column name cannot be loaded
RESERVED_PREFIX = "_dango_"

_SAMPLED_SUFFIXES = (".csv", ".json", ".jsonl", ".ndjson")
_BLANK_BYTES = frozenset(b" \t\r\n") | frozenset(b"\xef\xbb\xbf")
_CHUNK = 65536


def _quote(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def read_expression(
    read_function: str,
    quoted_path: str,
    *,
    padded: bool = False,
    wide: bool = False,
    types: dict[str, str] | None = None,
) -> str:
    """The ``FROM`` text reading *quoted_path* (already escaped) with *read_function*.

    *types* sets the type of columns by name: ``types=`` for a CSV file (the columns to override)
    and ``columns=`` for a JSON file (the columns to read: a key not listed is not read, so a
    caller that needs every key leaves it out and uses *wide*).
    """
    options = []
    if types:
        pairs = ", ".join(f"{_quote(name)}: {_quote(kind)}" for name, kind in types.items())
        keyword = "columns" if read_function == "read_json_auto" else "types"
        options.append(f"{keyword}={{{pairs}}}")
    if padded and read_function == "read_csv_auto":
        options.append("null_padding=true")
    if wide and read_function in ("read_csv_auto", "read_json_auto"):
        options.append("sample_size=-1")
    extra = "".join(f", {option}" for option in options)
    return f"{read_function}('{quoted_path}'{extra})"


def can_read_wider(path: str, error: BaseException) -> bool:
    """True when *error* may come from a value past the sample, so a full-file read can help."""
    if Path(path).suffix.lower() not in _SAMPLED_SUFFIXES:
        return False
    if isinstance(error, duckdb.ConversionException):
        return True
    return isinstance(error, duckdb.InvalidInputException) and "JSON transform error" in str(error)


def is_blank_file(path: str) -> bool:
    """True for a CSV file that holds only blank lines, spaces and a byte-order mark."""
    if Path(path).suffix.lower() != ".csv":
        return False
    try:
        with open(path, "rb") as handle:
            while chunk := handle.read(_CHUNK):
                if any(byte not in _BLANK_BYTES for byte in chunk):
                    return False
    except OSError:
        return False
    return True


def shape_problem(
    path: str,
    columns: list[str],
    *,
    ragged: bool,
    holds_value: Callable[[str], bool] = lambda _name: True,
) -> FileShapeError | None:
    """What stops a file with these *columns* from loading, or None.

    *ragged*: the columns differ when short rows are padded, so DuckDB named the fields past
    the header (``column3``); without it such a name is an empty header field or a real name.
    *holds_value(name)*: a name past the header counts only if some row has a value there (a
    trailing delimiter makes an empty field, not a long row).
    """
    reserved = sorted({c for c in columns if c.lower().startswith(RESERVED_PREFIX)})
    if reserved:
        names = ", ".join(f"'{name}'" for name in reserved)
        return FileShapeError(
            f"the file has a column named {names}; names starting with '_dango_' are reserved "
            "for Dango's own columns, rename it in the file"
        )
    if ragged and Path(path).suffix.lower() == ".csv":
        extra = [f"'{name}'" for name in _extra_field_columns(columns) if holds_value(name)]
        if extra:
            return FileShapeError(
                f"a row has more fields than the header (extra column {', '.join(extra)}); "
                "fix that row"
            )
    return None


def _extra_field_columns(columns: list[str]) -> list[str]:
    """Names DuckDB gave to fields past the header's last column (``column3`` and so on)."""
    start = len(columns)
    while start > 0 and columns[start - 1] == f"column{start - 1}":
        start -= 1
    return columns[start:] if 0 < start < len(columns) else []
