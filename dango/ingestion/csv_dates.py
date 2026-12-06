"""dango/ingestion/csv_dates.py

Dates in CSV files: reading them the way the source declares, and warning when it does not.

With ``date_format`` / ``timestamp_format`` set on a source, every column whose values look like
dates (or date-and-times) is read as text and converted with that layout; a value that does not
match fails the file, with a reason that names the column, the setting and the row but never a
value. With neither set, DuckDB reads the files as it always did, and the columns whose dates
can be read two ways are reported (see ``ambiguity_warnings``).

A column holding only ISO values (2026-06-05) is left to DuckDB: those are never ambiguous.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import duckdb

from dango.ingestion.interrupts import reraise_current_if_interrupt

# Rows looked at when no format is declared: enough to see how DuckDB will read the file
SAMPLE_ROWS = 20000
MAX_WARNINGS = 10
_MAX_NAMED = 3
_MAX_COLUMNS_NAMED = 3
# Each earlier file looked at costs one sniff per sync that loads a file with such dates
MAX_EARLIER_FILES = 25

_ISO = re.compile(r"\d{4}-\d{1,2}-\d{1,2}(?:[ T].*)?")
_LEAD = r"^(\d{1,2})[-/.](\d{1,2})[-/.](\d{2,4})"
_TIME = r"\d{1,2}:\d{2}(?::\d{2}(?:[.,]\d+)?)?(?: ?[AaPp][Mm])?"
_EXAMPLE = re.compile(r"(\d{1,2})([-/.])(\d{1,2})\2(\d{2,4})(?:[ T](.*))?")
_TIME_PARTS = re.compile(r"\d{1,2}:\d{2}(?::(\d{2}))?( ?)([AaPp][Mm])?")
_SWAPPABLE = re.compile(r"%([dm])([-/.])%([dm])\2%Y(.*)")


class DateFormatMismatch(Exception):
    """A file has values that do not match the declared format. The text holds no cell value."""


@dataclass(frozen=True)
class DateSettings:
    """The formats a source declares (None: not declared)."""

    date_format: str | None = None
    timestamp_format: str | None = None

    @property
    def declared(self) -> bool:
        """True when the source declares a date or a timestamp format."""
        return bool(self.date_format or self.timestamp_format)


@dataclass
class ColumnScan:
    """What one column's values look like."""

    name: str
    kind: str | None  # "date", "timestamp" or None (not all values are dates)
    iso_only: bool = False
    numeric: bool = False  # some value is written day/month/year or month/day/year
    ambiguous: bool = False  # no value settles whether the first number is the day
    two_digit_year: bool = False
    examples: tuple[str, str] = ("", "")
    bad_count: int = 0  # values that do not match the declared format
    first_bad_row: int | None = None

    @property
    def layout(self) -> tuple[str, int, str | None] | None:
        """``(separator, year digits, time layout)`` of the first example, or None."""
        match = _EXAMPLE.fullmatch(self.examples[0])
        if not match:
            return None
        time = None
        if self.kind == "timestamp":
            time = _time_layout(match[5] or "")
            if time is None:
                return None
        return match[2], len(match[4]), time


@dataclass
class DateReading:
    """How to read one file: the ``FROM`` text, and what to tell the user."""

    source: str | None = None  # None: read the file as before
    warnings: list[str] = field(default_factory=list)


def _time_layout(text: str) -> str | None:
    match = _TIME_PARTS.fullmatch(text)
    if not match:
        return None
    seconds, space, ampm = match[1], match[2], match[3]
    layout = ("%I" if ampm else "%H") + ":%M" + (":%S" if seconds else "")
    return layout + (f"{space}%p" if ampm else "")


def format_for(scan: ColumnScan, order: str) -> str | None:
    """The strptime layout for a column read day first (``dmy``) or month first (``mdy``)."""
    layout = scan.layout
    if layout is None or layout[1] not in (2, 4):
        return None
    sep, digits, time = layout
    day, month = ("%d", "%m") if order == "dmy" else ("%m", "%d")
    text = f"{day}{sep}{month}{sep}{'%Y' if digits == 4 else '%y'}"
    return f"{text} {time}" if time else text


def _literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _derived_regex(fmt: str) -> str:
    """A pattern for values written in *fmt*: used for layouts with month names."""
    codes = {
        "d": r"\d{1,2}",
        "m": r"\d{1,2}",
        "Y": r"\d{4}",
        "y": r"\d{2}",
        "b": "[A-Za-z]{3}",
        "B": "[A-Za-z]{3,9}",
        "H": r"\d{1,2}",
        "I": r"\d{1,2}",
        "M": r"\d{2}",
        "S": r"\d{2}",
        "p": "[AaPp][Mm]",
    }
    out, i = [], 0
    while i < len(fmt):
        if fmt[i] == "%":
            out.append(codes[fmt[i + 1]])
            i += 2
        else:
            out.append(re.escape(fmt[i]) if fmt[i] != " " else " +")
            i += 1
    return "".join(out)


def _shapes(settings: DateSettings) -> tuple[str, str]:
    """Patterns for values that look like dates, and for values that look like date-and-times."""
    dotted = "." in (settings.date_format or "") + (settings.timestamp_format or "")
    sep = "[-/.]" if dotted else "[-/]"
    numeric = rf"\d{{4}}{sep}\d{{1,2}}{sep}\d{{1,2}}|\d{{1,2}}{sep}\d{{1,2}}{sep}\d{{2,4}}"
    date, stamp = f"(?:{numeric})", f"(?:{numeric})[ T]{_TIME}"
    if settings.date_format:
        date += f"|{_derived_regex(settings.date_format)}"
    if settings.timestamp_format:
        stamp += f"|{_derived_regex(settings.timestamp_format)}"
    return f"(?:{date})", f"(?:{stamp})"


def _read(path: str, all_text: bool, types: dict[str, str] | None = None) -> str:
    args = ", all_varchar=true, parallel=false" if all_text else ""
    if types:
        pairs = ", ".join(f"{_literal(k)}: {_literal(v)}" for k, v in types.items())
        args += f", types={{{pairs}}}"
    return f"read_csv_auto({_literal(path)}{args})"


def scan_file(
    conn: duckdb.DuckDBPyConnection, path: str, settings: DateSettings, *, full: bool
) -> list[ColumnScan]:
    """Look at every column of a CSV file: do its values look like dates, and which way.

    ``full`` reads the whole file (needed to check a declared format); otherwise the first
    ``SAMPLE_ROWS`` rows, which is about what DuckDB itself looks at.
    """
    names = [r[0] for r in conn.execute(f"DESCRIBE SELECT * FROM {_read(path, True)}").fetchall()]
    if not names:
        return []
    date_re, stamp_re = (_literal(p) for p in _shapes(settings))
    lead, iso = _literal(_LEAD), _literal(_ISO.pattern)
    limit = "" if full else f" LIMIT {SAMPLE_ROWS}"
    parts: list[str] = []
    for name in names:
        v = f"NULLIF(TRIM({_ident(name)}), '')"
        match_either = f"(regexp_full_match({v}, {date_re}) OR regexp_full_match({v}, {stamp_re}))"
        parts += [
            f"count({v})",
            f"count(*) FILTER (WHERE regexp_full_match({v}, {date_re}))",
            f"count(*) FILTER (WHERE regexp_full_match({v}, {stamp_re}))",
            f"count(*) FILTER (WHERE regexp_full_match({v}, {iso}))",
            f"max(try_cast(regexp_extract({v}, {lead}, 1) AS INTEGER))",
            f"max(try_cast(regexp_extract({v}, {lead}, 2) AS INTEGER))",
            f"coalesce(bool_or(length(regexp_extract({v}, {lead}, 3)) = 2), false)",
            f"min({v}) FILTER (WHERE {match_either})",
            f"max({v}) FILTER (WHERE {match_either})",
        ]
        for fmt, shape in ((settings.date_format, date_re), (settings.timestamp_format, stamp_re)):
            if fmt:
                bad = f"regexp_full_match({v}, {shape}) AND try_strptime({v}, {_literal(fmt)}) IS NULL"
                parts += [f"count(*) FILTER (WHERE {bad})", f"min(__rn) FILTER (WHERE {bad})"]
            else:
                parts += ["0", "NULL"]
    sql = (
        f"SELECT {', '.join(parts)} FROM "
        f"(SELECT row_number() OVER () AS __rn, * FROM (SELECT * FROM {_read(path, True)}{limit}))"
    )
    row = conn.execute(sql).fetchone()
    if row is None:
        return []
    width = 13
    scans = []
    for index, name in enumerate(names):
        cells = row[index * width : (index + 1) * width]
        scans.append(_column(name, cells))
    return scans


def _column(name: str, c: tuple) -> ColumnScan:
    nonblank, n_date, n_stamp, n_iso, max_a, max_b, two, low, high = c[:9]
    kind = None
    if nonblank:
        kind = "date" if n_date == nonblank else "timestamp" if n_stamp == nonblank else None
    scan = ColumnScan(name, kind, examples=(low or "", high or ""))
    if kind is None:
        return scan
    scan.iso_only = n_iso == nonblank
    scan.numeric = max_a is not None
    scan.two_digit_year = bool(two)
    scan.ambiguous = scan.numeric and max_a <= 12 and max_b <= 12
    bad_date = (c[9], c[10]) if kind == "date" else (c[11], c[12])
    scan.bad_count, scan.first_bad_row = bad_date[0] or 0, bad_date[1]
    return scan


def _declared_format(scan: ColumnScan, settings: DateSettings) -> str | None:
    """The declared format that governs *scan*'s column, or None."""
    fmt = settings.date_format if scan.kind == "date" else settings.timestamp_format
    if scan.kind is None or not fmt:
        return None
    if scan.iso_only and not fmt.startswith("%Y-%m-%d"):
        return None  # ISO values are unambiguous; the column is read as before
    return fmt


def read_declared(path: str, scans: list[ColumnScan], settings: DateSettings) -> DateReading:
    """How to read *path* under the declared formats; raises ``DateFormatMismatch``.

    The exception text names the column, the setting and the first row, never a value.
    """
    problems: list[str] = []
    converted: list[tuple[str, str, str]] = []
    for scan in scans:
        fmt = _declared_format(scan, settings)
        if fmt is None:
            continue
        setting = "date_format" if scan.kind == "date" else "timestamp_format"
        if scan.bad_count:
            problems.append(
                f"column '{scan.name}' has {scan.bad_count} value(s) that do not match "
                f"{setting} '{fmt}' (first on row {scan.first_bad_row})"
            )
        converted.append((scan.name, fmt, "DATE" if scan.kind == "date" else "TIMESTAMP"))
    if problems:
        shown = "; ".join(problems[:_MAX_COLUMNS_NAMED])
        more = len(problems) - _MAX_COLUMNS_NAMED
        extra = f"; and {more} more column(s)" if more > 0 else ""
        raise DateFormatMismatch(f"{shown}{extra}. Fix the file or the setting in sources.yml")
    if not converted:
        return DateReading()
    replace = ", ".join(
        f"CASE WHEN NULLIF(TRIM({_ident(n)}), '') IS NULL THEN NULL "
        f"ELSE CAST(try_strptime(TRIM({_ident(n)}), {_literal(f)}) AS {t}) END AS {_ident(n)}"
        for n, f, t in converted
    )
    types = {n: "VARCHAR" for n, _f, _t in converted}
    return DateReading(f"(SELECT * REPLACE ({replace}) FROM {_read(path, False, types)})")


def _names(paths: list[str]) -> str:
    shown = ", ".join(Path(p).name for p in paths[:_MAX_NAMED])
    more = len(paths) - _MAX_NAMED
    return f"{shown} and {more} more" if more > 0 else shown


def _how_to_declare(source_name: str, setting: str) -> str:
    return (
        f"To choose, set {setting} on this source in .dango/sources.yml (for example "
        f"'%d/%m/%Y' day first or '%m/%d/%Y' month first), then reload files already loaded "
        f"with: dango sync {source_name} --full-refresh"
    )


def ambiguity_warnings(
    source_name: str, scanned: dict[str, list[ColumnScan]], settings: DateSettings
) -> list[str]:
    """Warnings for columns of the scanned files that no declared format governs."""
    groups: dict[tuple[str, str, str, str], list[str]] = {}
    for path, scans in scanned.items():
        for scan in scans:
            if scan.kind is None or scan.iso_only or not scan.numeric:
                continue
            if _declared_format(scan, settings):
                continue
            reasons = []
            if scan.ambiguous:
                reasons.append("day and month are both 12 or below, so each can be read either way")
            if scan.two_digit_year:
                reasons.append("it uses a two-digit year")
            if not reasons:
                continue
            setting = "date_format" if scan.kind == "date" else "timestamp_format"
            layout = scan.layout
            shape = (
                f"NN{layout[0]}NN{layout[0]}{'NNNN' if layout[1] == 4 else 'NN'}"
                if layout
                else "dd/mm/yyyy"
            )
            kind_text = "dates" if scan.kind == "date" else "dates and times"
            key = (scan.name, setting, f"{kind_text} like {shape}", " and ".join(reasons))
            groups.setdefault(key, []).append(path)
    out = []
    for (name, setting, what, why), paths in groups.items():
        out.append(
            f"{source_name}: column '{name}' in {_names(paths)} has {what}: {why}. "
            f"DuckDB guesses the order for each file. {_how_to_declare(source_name, setting)}"
        )
    return out


def _swapped(fmt: str | None) -> str | None:
    """*fmt* with day and month exchanged, or None when it has no order to exchange."""
    match = _SWAPPABLE.fullmatch(fmt or "")
    if not match or match[1] == match[3]:
        return None
    return f"%{match[3]}{match[2]}%{match[1]}{match[2]}%Y{match[4]}"


def _order(fmt: str) -> str:
    return "day first" if fmt.startswith("%d") else "month first"


def disagreement_warnings(
    conn: duckdb.DuckDBPyConnection,
    source_name: str,
    loading: list[str],
    earlier: list[str],
) -> list[str]:
    """Warn when files of the source with the same date layout are read in different orders.

    *loading* are files with such dates that are being loaded now; *earlier* are other files of
    the source (looked at so that a new file that disagrees with them is reported).
    """
    guesses: dict[str, str | None] = {}
    for path in [*loading, *earlier]:
        try:
            row = conn.execute(f"SELECT DateFormat FROM sniff_csv({_literal(path)})").fetchone()
            guesses[path] = row[0] if row else None
        except Exception:
            reraise_current_if_interrupt()
            guesses[path] = None
    by_format: dict[str, list[str]] = {}
    for path, fmt in guesses.items():
        if fmt and _swapped(fmt):
            by_format.setdefault(fmt, []).append(path)
    out, seen = [], set()
    for fmt, paths in by_format.items():
        other = _swapped(fmt)
        if other is None or other not in by_format or frozenset((fmt, other)) in seen:
            continue
        seen.add(frozenset((fmt, other)))
        group = [*paths, *by_format[other]]
        if not any(p in loading for p in group):
            continue
        out.append(
            f"{source_name}: the files disagree on the order of their dates: "
            f"{_names(paths)} are read {_order(fmt)}, {_names(by_format[other])} are read "
            f"{_order(other)}. {_how_to_declare(source_name, 'date_format')}"
        )
    return out
