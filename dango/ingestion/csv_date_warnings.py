"""dango/ingestion/csv_date_warnings.py

The words of the date warnings a sync gives when no format is declared: columns whose dates can
be read two ways, and files that DuckDB reads in different orders.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any

import duckdb

from dango.ingestion.csv_date_types import DateReading, format_for_layout
from dango.ingestion.csv_dates import (
    ColumnScan,
    DateFormatMismatch,
    DateSettings,
    declared_format,
    read_declared,
    scan_file,
    sql_literal,
)
from dango.ingestion.interrupts import reraise_current_if_interrupt, reraise_if_interrupt

MAX_WARNINGS = 10
_MAX_NAMED = 3
_MAX_COLUMNS_NAMED = 3
# Files sniffed for the order DuckDB reads their dates in, per sync: of those loading, and of
# the earlier ones (each costs a read of the file)
MAX_EARLIER_FILES = 25

_SWAPPABLE = re.compile(r"%([dm])([-/.])%([dm])\2%Y(.*)")


def _clean(text: str) -> str:
    """*text* on one line: a name may hold a newline or another control character."""
    return "".join(c if c.isprintable() else " " if c.isspace() else "?" for c in text)


def _names(paths: list[str]) -> str:
    shown = ", ".join(_clean(Path(p).name) for p in paths[:_MAX_NAMED])
    more = len(paths) - _MAX_NAMED
    return f"{shown} and {more} more" if more > 0 else shown


def _columns(names: list[str]) -> str:
    shown = ", ".join(f"'{_clean(n)}'" for n in names[:_MAX_COLUMNS_NAMED])
    more = len(names) - _MAX_COLUMNS_NAMED
    label = "columns" if len(names) > 1 else "column"
    return f"{label} {shown} and {more} more" if more > 0 else f"{label} {shown}"


def _how_to_declare(source_name: str, setting: str, example: str | None = None) -> str:
    example = example or ("%d/%m/%Y" if setting == "date_format" else "%d/%m/%Y %H:%M:%S")
    return (
        f"Set {setting} in .dango/sources.yml (for example '{example}'), "
        f"then run: dango sync {source_name} --full-refresh"
    )


def _time_shape(time_layout: str | None) -> str:
    """The time part of a layout as digits: ``%H:%M:%S`` is ``NN:NN:NN``."""
    shape = re.sub(r"%[HIMS]", "NN", time_layout or "")
    return shape.replace("%p", "AM")


def _shape_of(scan: ColumnScan) -> str:
    layout = scan.layout
    if layout is None:
        return "dd/mm/yyyy"
    sep, digits, time = layout
    text = f"NN{sep}NN{sep}{'NNNN' if digits == 4 else 'NN'}"
    return f"{text} {_time_shape(time)}" if time else text


def ambiguity_warnings(
    source_name: str, scanned: dict[str, list[ColumnScan]], settings: DateSettings
) -> list[str]:
    """Warnings for columns of the scanned files that no declared format governs.

    Columns of the same files with the same layout and reason share one line.
    """
    groups: dict[tuple, list[str]] = {}
    for path, scans in scanned.items():
        for scan in scans:
            if scan.kind is None or scan.iso_only or not scan.numeric:
                continue
            if declared_format(scan, settings):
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
            as_text = scan.kind == "timestamp" and (
                layout is None or ":%S" not in (layout[2] or "")
            )
            kind_text = "dates" if scan.kind == "date" else "dates and times"
            what = f"{kind_text} like {_shape_of(scan)}"
            example = format_for_layout(layout, "dmy") if layout else None
            key = (setting, what, " and ".join(reasons), as_text, example, path)
            groups.setdefault(key, []).append(scan.name)
    merged: dict[tuple, tuple[list[str], list[str]]] = {}
    for group, names in groups.items():
        merged.setdefault((*group[:-1], tuple(names)), ([], names))[0].append(group[-1])
    out = []
    for (setting, what, why, as_text, example, _names_key), (paths, names) in merged.items():
        how = "DuckDB loads it as text." if as_text else "DuckDB guesses the order for each file."
        out.append(
            f"{source_name}: {_columns(names)} in {_names(paths)} "
            f"{'has' if len(names) == 1 else 'have'} {what}: {why}. "
            f"{how} {_how_to_declare(source_name, setting, example)}"
        )
    return out


def capped(source_name: str, warnings: list[str]) -> list[str]:
    """At most ``MAX_WARNINGS`` lines: the last one says how many more there were."""
    if len(warnings) <= MAX_WARNINGS:
        return list(warnings)
    shown = warnings[: MAX_WARNINGS - 1]
    return [*shown, f"{source_name}: and {len(warnings) - len(shown)} more date warning(s)"]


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
            row = conn.execute(f"SELECT DateFormat FROM sniff_csv({sql_literal(path)})").fetchone()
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


@dataclass
class DatePlan:
    """How the CSV files about to load are read, and what to tell the user."""

    reads: dict[str, str] = field(default_factory=dict)  # file -> FROM text with declared dates
    # file -> the same read with other column types set (``read_declared``'s *types*)
    rereads: dict[str, Callable[[dict[str, str]], DateReading]] = field(default_factory=dict)
    failures: dict[str, Exception] = field(default_factory=dict)  # file -> why its dates fail
    converted: dict[str, set[str]] = field(default_factory=dict)  # file -> declared columns
    warnings: list[str] = field(default_factory=list)
    scanned: bool = False  # some CSV file's dates were looked at


def plan_dates(
    conn: duckdb.DuckDBPyConnection,
    source_name: str,
    settings: DateSettings,
    loading: list[str],
    unchanged: list[Any],
) -> DatePlan:
    """Decide how each CSV file about to load is read, and collect the date warnings.

    With a declared date or timestamp format, the files are read as declared and a file with
    values that do not match goes into ``failures`` (it fails when its turn comes). Without one
    nothing about reading changes: ambiguous dates are only reported. Anything that goes wrong
    while looking leaves the file to be read, and fail, as before. *unchanged* are the
    ``(path, metadata)`` entries of files already loaded.
    """
    plan = DatePlan()
    scanned: dict[str, list[ColumnScan]] = {}
    for path in (f for f in loading if Path(f).suffix.lower() == ".csv"):
        try:
            scans = scan_file(
                conn, path, settings, full=settings.declared, only_numeric=not settings.declared
            )
            reading = read_declared(path, scans, settings) if settings.declared else None
        except DateFormatMismatch as exc:
            plan.failures[path] = exc
            continue
        except Exception as exc:
            reraise_if_interrupt(exc)
            if settings.declared:
                plan.failures[path] = exc
            continue
        scanned[path] = scans
        if reading is not None and reading.source:
            plan.reads[path] = reading.source
            plan.rereads[path] = partial(read_declared, path, scans, settings)
            plan.converted[path] = reading.converted
    plan.scanned = bool(scanned)
    warnings = ambiguity_warnings(source_name, scanned, settings)
    dated = [
        path
        for path, scans in scanned.items()
        if any(c.kind == "date" and c.numeric and not c.iso_only for c in scans)
    ]
    if dated and not settings.date_format:
        newest_first = sorted(
            (e for e in unchanged if Path(e[0]).suffix.lower() == ".csv"),
            key=lambda entry: entry[1]["mtime"],  # the recorded time: the file may be gone
            reverse=True,
        )
        earlier = [path for path, _m in newest_first][:MAX_EARLIER_FILES]
        # sniffing costs a read of the file: look at no more than a few files of each kind
        warnings += disagreement_warnings(conn, source_name, dated[:MAX_EARLIER_FILES], earlier)
    plan.warnings = capped(source_name, warnings)
    return plan
