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

import duckdb

# Rows looked at when no format is declared: enough to see how DuckDB will read the file
SAMPLE_ROWS = 20000
_MAX_COLUMNS_NAMED = 3

_ISO = re.compile(r"\d{4}-\d{1,2}-\d{1,2}(?:[ T].*)?")
_LEAD = r"^(\d{1,2})[-/.](\d{1,2})[-/.](\d{2,4})"
_TIME = r"\d{1,2}:\d{2}(?::\d{2}(?:[.,]\d+)?)?(?: ?[AaPp][Mm])?"
_EXAMPLE = re.compile(r"(\d{1,2})([-/.])(\d{1,2})\2(\d{2,4})(?:[ T](.*))?")
_TIME_PARTS = re.compile(r"\d{1,2}:\d{2}(?::(\d{2}))?( ?)([AaPp][Mm])?")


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
    blank_in_sample: bool = False  # no value in the sample: a declared format still looks further
    demoted: bool = False  # looked like dates in the sample, but a later value is not one

    @property
    def layout(self) -> Layout | None:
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


Layout = tuple[str, int, str | None]  # separator, year digits, time layout


def format_for_layout(layout: Layout, order: str) -> str | None:
    """The strptime layout for a layout read day first (``dmy``) or month first (``mdy``)."""
    sep, digits, time = layout
    if digits not in (2, 4):
        return None
    day, month = ("%d", "%m") if order == "dmy" else ("%m", "%d")
    text = f"{day}{sep}{month}{sep}{'%Y' if digits == 4 else '%y'}"
    return f"{text} {time}" if time else text


def format_fits(conn: duckdb.DuckDBPyConnection, path: str, name: str, kind: str, fmt: str) -> bool:
    """True when every date value in the first ``SAMPLE_ROWS`` rows of the column fits *fmt*."""
    v = f"NULLIF(TRIM({_ident(name)}), '')"
    shape = sql_literal(_shapes(DateSettings())[0 if kind == "date" else 1])
    bad = _bad(f"regexp_full_match({v}, {shape})", v, fmt)
    row = conn.execute(
        f"SELECT count(*) FILTER (WHERE {bad}) FROM "
        f"(SELECT * FROM {_read(path, True)} LIMIT {SAMPLE_ROWS})"
    ).fetchone()
    return not (row and row[0])


def column_layouts(
    conn: duckdb.DuckDBPyConnection, path: str, name: str, kind: str
) -> set[Layout | None]:
    """The layouts the date values of a column are written in (None: one that has no layout).

    Looks at the first ``SAMPLE_ROWS`` rows. A column that writes its years two ways, or whose
    values use two separators or time layouts, has more than one.
    """
    v = f"NULLIF(TRIM({_ident(name)}), '')"
    shape = sql_literal(_shapes(DateSettings())[0 if kind == "date" else 1])
    rows = conn.execute(
        f"SELECT min(v) FROM (SELECT {v} AS v FROM {_read(path, True)} LIMIT {SAMPLE_ROWS}) "
        f"WHERE regexp_full_match(v, {shape}) "
        f"GROUP BY regexp_replace(v, '[0-9]+', 'N', 'g'), "
        f"length(regexp_extract(v, {sql_literal(_LEAD)}, 3))"
    ).fetchall()
    return {ColumnScan(name, kind, examples=(r[0], "")).layout for r in rows}


def sql_literal(value: str) -> str:
    """*value* as a quoted SQL string (quotes doubled)."""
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


def _read(
    path: str, all_text: bool, *, serial: bool = False, types: dict[str, str] | None = None
) -> str:
    args = ", all_varchar=true" if all_text else ""
    if serial:
        args += ", parallel=false"  # rows come in file order, which row numbers rely on
    if types:
        pairs = ", ".join(f"{sql_literal(k)}: {sql_literal(v)}" for k, v in types.items())
        args += f", types={{{pairs}}}"
    return f"read_csv_auto({sql_literal(path)}{args})"


_SAMPLE_TABLE = "__dango_date_sample"
_WIDTH = 11  # values per column in the counting query
_SHAPE_BATCH = 25  # columns per query when looking for date-shaped values


def _bad(looks_like: str, v: str, fmt: str) -> str:
    """A value (flag *looks_like* is true) that is not written the way *fmt* says.

    DuckDB's ``%Y`` also takes ``05/06/26`` (as the year 26), so the digits must match too.
    """
    return (
        f"{looks_like} AND (try_strptime({v}, {sql_literal(fmt)}) IS NULL OR "
        f"NOT regexp_full_match({v}, {sql_literal(_derived_regex(fmt))}))"
    )


def _names_of(conn: duckdb.DuckDBPyConnection, source: str) -> list[str]:
    description = conn.execute(f"SELECT * FROM {source} LIMIT 0").description
    return [d[0] for d in description or []]


def scan_file(
    conn: duckdb.DuckDBPyConnection,
    path: str,
    settings: DateSettings,
    *,
    full: bool,
    only_numeric: bool = False,
) -> list[ColumnScan]:
    """Look at every column of a CSV file: do its values look like dates, and which way.

    The first ``SAMPLE_ROWS`` rows (about what DuckDB itself looks at) are read once into a
    temporary table and checked with aggregates. ``full`` is for a declared format: the columns
    that look like dates there are then checked over the whole file, so that a late value that is
    not a date, or does not match the format, is found. The first bad row of a column is looked
    for (in a second, ordered read) only when it has a bad value.

    ``only_numeric`` (for reading that does not change) looks in detail only at columns with a
    value written like ``NN/NN/NNNN``; the others come back as plain columns. That is all the
    warnings need, and most columns of most files are not dates.
    """
    sample = f"temp.main.{_SAMPLE_TABLE}"
    conn.execute(
        f"CREATE OR REPLACE TEMP TABLE {_SAMPLE_TABLE} AS "
        f"SELECT * FROM {_read(path, True)} LIMIT {SAMPLE_ROWS}"
    )
    try:
        scans = _scan_sample(conn, sample, settings, only_numeric)
        rows = conn.execute(f"SELECT count(*) FROM {sample}").fetchone()
    finally:
        conn.execute(f"DROP TABLE IF EXISTS {sample}")
    if full and rows and rows[0] >= SAMPLE_ROWS:
        _check_whole_file(conn, path, scans, settings)
    if full and any(scan.bad_count for scan in scans):
        _find_first_bad_rows(conn, path, scans, settings)
    return scans


def _numeric_columns(conn: duckdb.DuckDBPyConnection, source: str, names: list[str]) -> set[int]:
    """Indexes of the columns with a value that starts like a day/month/year date."""
    lead = sql_literal(_LEAD)
    found: set[int] = set()
    for start in range(0, len(names), _SHAPE_BATCH):
        batch = names[start : start + _SHAPE_BATCH]
        hits = ", ".join(
            f"count(*) FILTER (WHERE regexp_matches(TRIM({_ident(n)}), {lead}))" for n in batch
        )
        row = conn.execute(f"SELECT {hits} FROM {source}").fetchone() or ()
        found |= {start + i for i, count in enumerate(row) if count}
    return found


def _shape_columns(
    conn: duckdb.DuckDBPyConnection, source: str, names: list[str], settings: DateSettings
) -> tuple[set[int], set[int]]:
    """Indexes of the columns with a value shaped like a date or timestamp, and of the blank ones.

    Asked a few columns at a time: every regular expression of a query keeps its own matcher,
    and hundreds of them at once take gigabytes of memory on a wide file.
    """
    date_re, stamp_re = (sql_literal(p) for p in _shapes(settings))
    wanted: set[int] = set()
    blank: set[int] = set()
    for start in range(0, len(names), _SHAPE_BATCH):
        batch = names[start : start + _SHAPE_BATCH]
        parts: list[str] = []
        for n in batch:
            v = f"TRIM({_ident(n)})"
            parts += [
                f"count(NULLIF({v}, ''))",
                f"count(*) FILTER (WHERE regexp_full_match({v}, {date_re}) "
                f"OR regexp_full_match({v}, {stamp_re}))",
            ]
        row = conn.execute(f"SELECT {', '.join(parts)} FROM {source}").fetchone() or ()
        wanted |= {start + i for i in range(len(batch)) if row[2 * i + 1]}
        blank |= {start + i for i in range(len(batch)) if not row[2 * i]}
    return wanted, blank


def _scan_sample(
    conn: duckdb.DuckDBPyConnection, source: str, settings: DateSettings, only_numeric: bool
) -> list[ColumnScan]:
    all_names = _names_of(conn, source)
    if not all_names:
        return []
    wanted: set[int] | None = None
    blank: set[int] = set()
    if only_numeric:
        wanted = _numeric_columns(conn, source, all_names)
    elif settings.declared:
        wanted, blank = _shape_columns(conn, source, all_names, settings)
    plain = [ColumnScan(n, None, blank_in_sample=i in blank) for i, n in enumerate(all_names)]
    if wanted is not None and not wanted:
        return plain
    names = [n for i, n in enumerate(all_names) if wanted is None or i in wanted]
    date_re, stamp_re = (sql_literal(p) for p in _shapes(settings))
    lead, iso = sql_literal(_LEAD), sql_literal(_ISO.pattern)
    values, flags, parts = [], [], []
    for k, name in enumerate(names):
        values.append(f"NULLIF(TRIM({_ident(name)}), '') AS v{k}")
        flags += [
            f"v{k}",
            f"regexp_full_match(v{k}, {date_re}) AS d{k}",
            f"regexp_full_match(v{k}, {stamp_re}) AS t{k}",
            f"regexp_full_match(v{k}, {iso}) AS i{k}",
            f"CASE WHEN d{k} OR t{k} THEN regexp_extract(v{k}, {lead}, ['a', 'b', 'c']) END "
            f"AS m{k}",
        ]
        parts += [
            f"count(v{k})",
            f"count(*) FILTER (WHERE d{k})",
            f"count(*) FILTER (WHERE t{k})",
            f"count(*) FILTER (WHERE i{k})",
            f"max(try_cast(m{k}.a AS INTEGER))",
            f"max(try_cast(m{k}.b AS INTEGER))",
            f"coalesce(bool_or(length(m{k}.c) = 2), false)",
            f"min(v{k}) FILTER (WHERE d{k} OR t{k})",
            f"max(v{k}) FILTER (WHERE d{k} OR t{k})",
        ]
        for fmt, flag in ((settings.date_format, "d"), (settings.timestamp_format, "t")):
            parts.append(
                f"count(*) FILTER (WHERE {_bad(f'{flag}{k}', f'v{k}', fmt)})" if fmt else "0"
            )
    sql = (
        f"SELECT {', '.join(parts)} FROM (SELECT {', '.join(flags)} FROM "
        f"(SELECT {', '.join(values)} FROM {source}))"
    )
    row = conn.execute(sql).fetchone()
    if row is None:
        return []
    found = {
        name: _column(name, row[i * _WIDTH : (i + 1) * _WIDTH]) for i, name in enumerate(names)
    }
    return [found.get(name) or plain[i] for i, name in enumerate(all_names)]


def _check_whole_file(
    conn: duckdb.DuckDBPyConnection, path: str, scans: list[ColumnScan], settings: DateSettings
) -> None:
    """Re-check the columns a declared format governs over every row of the file.

    A column that looked like dates in the sample but has another value further down becomes
    text (``demoted``); a column that was blank in the sample gets its kind from the whole file;
    the rest get their ISO flag and bad-value count from the whole file.
    """
    shapes = {
        "date": sql_literal(_shapes(settings)[0]),
        "timestamp": sql_literal(_shapes(settings)[1]),
    }
    formats = {"date": settings.date_format, "timestamp": settings.timestamp_format}
    iso = sql_literal(_ISO.pattern)
    checked: list[tuple[ColumnScan, list[str]]] = []
    parts: list[str] = []
    values: list[str] = []
    flags: list[str] = []
    for scan in scans:
        if scan.kind is not None:
            kinds = [scan.kind]
        elif scan.blank_in_sample:
            kinds = ["date", "timestamp"]
        else:
            continue
        kinds = [kind for kind in kinds if formats[kind]]
        if not kinds:
            continue
        k = len(checked)
        checked.append((scan, kinds))
        values.append(f"NULLIF(TRIM({_ident(scan.name)}), '') AS v{k}")
        flags += [f"v{k}", f"regexp_full_match(v{k}, {iso}) AS i{k}"]
        parts += [f"count(v{k})", f"count(*) FILTER (WHERE i{k})"]
        for j, kind in enumerate(kinds):
            flags.append(f"regexp_full_match(v{k}, {shapes[kind]}) AS f{k}_{j}")
            bad = _bad(f"f{k}_{j}", f"v{k}", formats[kind] or "")
            parts += [f"count(*) FILTER (WHERE f{k}_{j})", f"count(*) FILTER (WHERE {bad})"]
    if not checked:
        return
    sql = (
        f"SELECT {', '.join(parts)} FROM (SELECT {', '.join(flags)} FROM "
        f"(SELECT {', '.join(values)} FROM {_read(path, True)}))"
    )
    row = conn.execute(sql).fetchone() or ()
    offset = 0
    for scan, kinds in checked:
        nonblank, n_iso = row[offset], row[offset + 1]
        found = [
            (kind, row[offset + 2 + 2 * j + 1])
            for j, kind in enumerate(kinds)
            if nonblank and row[offset + 2 + 2 * j] == nonblank
        ]
        offset += 2 + 2 * len(kinds)
        if not found:
            if scan.kind is not None:
                scan.kind, scan.bad_count, scan.demoted = None, 0, True
            continue
        scan.kind, scan.iso_only, scan.bad_count = found[0][0], n_iso == nonblank, found[0][1] or 0


def _find_first_bad_rows(
    conn: duckdb.DuckDBPyConnection, path: str, scans: list[ColumnScan], settings: DateSettings
) -> None:
    """Fill in ``first_bad_row`` of the columns with bad values (a second read, in file order)."""
    date_re, stamp_re = (sql_literal(p) for p in _shapes(settings))
    picks = []
    for scan in scans:
        if not scan.bad_count:
            continue
        fmt = settings.date_format if scan.kind == "date" else settings.timestamp_format
        shape = date_re if scan.kind == "date" else stamp_re
        v = f"NULLIF(TRIM({_ident(scan.name)}), '')"
        looks = f"regexp_full_match({v}, {shape})"
        picks.append((scan, f"min(__rn) FILTER (WHERE {_bad(looks, v, fmt or '')})"))
    sql = (
        f"SELECT {', '.join(expr for _s, expr in picks)} FROM "
        f"(SELECT row_number() OVER () AS __rn, * FROM {_read(path, True, serial=True)})"
    )
    row = conn.execute(sql).fetchone()
    for (scan, _expr), first in zip(picks, row or (), strict=False):
        scan.first_bad_row = first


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
    scan.bad_count = (c[9] if kind == "date" else c[10]) or 0
    return scan


def declared_format(scan: ColumnScan, settings: DateSettings) -> str | None:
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
        fmt = declared_format(scan, settings)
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
    demoted = [scan.name for scan in scans if scan.demoted]
    if not converted and not demoted:
        return DateReading()
    types = dict.fromkeys([*(c[0] for c in converted), *demoted], "VARCHAR")
    if not converted:  # text after the sample: the column stays text, as the file's own
        return DateReading(_read(path, False, types=types))
    replace = ", ".join(
        f"CASE WHEN NULLIF(TRIM({_ident(n)}), '') IS NULL THEN NULL "
        f"ELSE CAST(try_strptime(TRIM({_ident(n)}), {sql_literal(f)}) AS {t}) END AS {_ident(n)}"
        for n, f, t in converted
    )
    return DateReading(f"(SELECT * REPLACE ({replace}) FROM {_read(path, False, types=types)})")
