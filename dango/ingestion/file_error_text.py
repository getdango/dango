"""dango/ingestion/file_error_text.py

What a failed file load may say about the failure: the kind of problem, the line and the column.

DuckDB's messages quote the file's rows, cells and keys in many shapes, so none of their text is
passed on and nothing is "cleaned" out of them: a description is put together from fixed wording
plus a line number, column counts, a type name, a column name or the operating system's reason,
each read from a position DuckDB writes itself. A message this module does not know is named by
its error type. Level 1 module; local code, runs on Windows, macOS and Linux.
"""

from __future__ import annotations

import re

import duckdb

from dango.exceptions import CSVSchemaMismatchError
from dango.ingestion.csv_date_types import DateFormatMismatch

# DuckDB's own opening words, matched from the start of the message: no file content precedes them
_CSV_LINE = re.compile(r"\A[A-Za-z ]+Error: CSV Error on Line: (\d+)")
_JSON = re.compile(
    r'\A[A-Za-z ]+Error: (Malformed JSON|JSON transform error) in file "[^\n]*?",'
    r"(?: at byte \d+)? in (line|record/value) (\d+): (Failed to cast)?"
)
_OPEN_FILE = re.compile(r'\AIO Error: Cannot open file "[^\n]*?": ([^\n]+)')

# The sentence naming a CSV problem follows the quoted row, so the last one found is DuckDB's own
_CSV_PROBLEMS = {
    "type": re.compile(
        r"^Column ([^\n]+) is being converted as type ([A-Z][A-Z0-9_ ,()]*)\r?$", re.M
    ),
    "columns": re.compile(r"^Expected Number of Columns: (\d+) Found: (\d+)", re.M),
    "encoding": re.compile(r"^Invalid unicode \(byte sequence mismatch\)", re.M),
    "long": re.compile(r"^Maximum line size of (\d+) bytes exceeded", re.M),
    "quote": re.compile(r"^Value with unterminated quote found", re.M),
}

_CONSTRAINTS = (
    ("NOT NULL constraint failed: ", "a required value is missing (NOT NULL constraint)"),
    ("CHECK constraint failed", "a value is refused by a CHECK constraint on the table"),
    ("PRIMARY KEY or UNIQUE constraint violation", "a duplicate value in a unique column"),
    ("Duplicate key", "a duplicate value in a unique column"),
    ("Violates foreign key constraint", "a foreign key constraint was violated"),
)


class FileShapeError(Exception):
    """A file that cannot be loaded because of its layout. The text holds no cell value."""


class FileReadError(Exception):
    """A file whose columns could not be read, described without any of its contents."""

    def __init__(self, what: str, error: BaseException):
        self.problem = describe_file_error(error)
        super().__init__(f"{what}: {self.problem}")


def describe_file_error(error: BaseException) -> str:
    """The failure in *error* as text that cannot contain anything from inside the file."""
    if isinstance(error, FileReadError):
        return error.problem
    if isinstance(error, CSVSchemaMismatchError):
        return str(error)  # Dango's own text: column names and types
    if isinstance(error, DateFormatMismatch):
        return str(error)  # Dango's own text: file, column, setting and first row, never a value
    if isinstance(error, FileShapeError):
        return str(error)  # Dango's own text: column names only
    unknown = f"the file could not be loaded ({type(error).__name__})"
    if isinstance(error, OSError):
        return error.strerror or unknown
    if not isinstance(error, duckdb.Error):
        return unknown
    text = str(error)
    csv_line = _CSV_LINE.match(text)
    if csv_line:
        return _csv_problem(error, text, csv_line.group(1), unknown)
    json_problem = _JSON.match(text)
    if json_problem:
        kind, unit, number, cast = json_problem.groups()
        what = "malformed JSON"
        if kind != "Malformed JSON":
            what = (
                "a value has a different type than in earlier records"
                if cast
                else "a record does not have the structure of earlier records"
            )
        return f"{'line' if unit == 'line' else 'record'} {number}: {what}"
    return _other_problem(error, text) or unknown


def _csv_problem(error: BaseException, text: str, line: str, unknown: str) -> str:
    found = [(m.start(), kind, m) for kind, p in _CSV_PROBLEMS.items() for m in p.finditer(text)]
    if not found:
        return f"line {line}: {unknown}"
    _, kind, match = max(found, key=lambda item: item[0])
    if kind == "type" and isinstance(error, duckdb.ConversionException):
        column, type_name = match.groups()
        return f'line {line}, column "{column}": Could not convert string to {type_name}'
    if kind == "columns":
        expected, got = match.groups()
        return f"line {line}: wrong number of columns (expected {expected}, found {got})"
    if kind == "encoding":
        return f"line {line}: the file is not UTF-8 encoded (convert it to UTF-8 and sync again)"
    if kind == "long":
        return f"line {line}: the line is longer than {match.group(1)} bytes"
    if kind == "quote":
        return f"line {line}: unterminated quote"
    return f"line {line}: {unknown}"


def _other_problem(error: BaseException, text: str) -> str | None:
    if isinstance(error, duckdb.ConversionException):
        # no column: DuckDB names it after the quoted value, and not at all for a nested value
        return "a value does not match the column's type in the table"
    if isinstance(error, duckdb.ConstraintException):
        for opening, what in _CONSTRAINTS:
            if text.startswith(f"Constraint Error: {opening}"):
                return what
        return "a constraint on the table refused a row"
    if isinstance(error, duckdb.OutOfMemoryException):
        return "DuckDB ran out of memory"
    if isinstance(error, duckdb.IOException):
        reason = _OPEN_FILE.match(text)
        if reason:
            return f"the file could not be opened: {reason.group(1)}"
        if "No space left on device" in text:
            return "No space left on device"
        return "the file could not be read or written (IOException)"
    if text.startswith("Invalid Input Error: Error when sniffing file"):
        return "the CSV format could not be detected"
    if text.startswith("Invalid Input Error: No magic bytes found"):
        return "not a valid Parquet file"
    return None
