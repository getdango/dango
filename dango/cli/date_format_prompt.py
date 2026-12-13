"""dango/cli/date_format_prompt.py

The source wizard's date check: sample a file source's CSV files, and when dates in them could be
read either way, show them and ask how they are written. Keeping the current behaviour is the
default, so the question never blocks.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import duckdb
import inquirer
from inquirer import themes
from rich.console import Console
from rich.markup import escape

from dango.ingestion.csv_date_types import format_for_layout
from dango.ingestion.csv_dates import (
    ColumnScan,
    DateSettings,
    Layout,
    column_layouts,
    format_fits,
    scan_file,
)
from dango.ingestion.interrupts import reraise_if_interrupt

MAX_FILES_LOOKED_AT = 5
_SETTINGS = {"date": "date_format", "timestamp": "timestamp_format"}
_TITLES = {"date": "Dates", "timestamp": "Dates with a time"}


@dataclass
class DateColumns:
    """The columns of one kind (dates, or dates with a time) found in the sampled files."""

    risky: list[ColumnScan] = field(default_factory=list)  # can be read two ways: shown
    layouts: set[Layout | None] = field(default_factory=set)  # every layout a setting must cover
    formats: dict[str, str] = field(default_factory=dict)  # order -> format that fits every column


def find_date_columns(directory: Path, pattern: str) -> dict[str, DateColumns]:
    """Date columns of the first few CSV files, by kind.

    ``risky`` holds the columns whose dates could be read two ways (once per column name).
    ``layouts`` holds the layouts of all values in every column a declared format would govern,
    in all the sampled files: one setting fits only when there is exactly one.
    A file that cannot be read is skipped; the sync reports it.
    """
    # the loader's own listing: ``**``, hidden folders, lock files and links behave the same
    from dango.ingestion.csv_loader import SUPPORTED_READ_FUNCTIONS
    from dango.ingestion.file_listing import list_source_files

    listing = list_source_files(directory, pattern, SUPPORTED_READ_FUNCTIONS)
    paths = sorted(p for p in listing.files if Path(p).suffix.lower() == ".csv")
    found = {"date": DateColumns(), "timestamp": DateColumns()}
    if not paths:
        return found
    governed: dict[str, list[tuple[str, str]]] = {"date": [], "timestamp": []}
    conn = duckdb.connect()
    try:
        for path in paths[:MAX_FILES_LOOKED_AT]:
            try:
                scans = scan_file(conn, path, DateSettings(), full=False)
            except Exception as exc:
                reraise_if_interrupt(exc)
                continue
            for scan in scans:
                if not scan.kind or scan.iso_only:
                    continue
                governed[scan.kind].append((path, scan.name))
                risky = scan.numeric and (scan.ambiguous or scan.two_digit_year)
                if risky and scan.name not in {c.name for c in found[scan.kind].risky}:
                    found[scan.kind].risky.append(scan)
        for kind, columns in found.items():
            if not columns.risky:
                continue
            for path, name in governed[kind]:
                try:
                    columns.layouts |= column_layouts(conn, path, name, kind)
                except Exception as exc:
                    reraise_if_interrupt(exc)
                    columns.layouts.add(None)
            only = [lay for lay in columns.layouts if lay is not None]
            if len(columns.layouts) == 1 and only:
                for order in ("dmy", "mdy"):
                    fmt = format_for_layout(only[0], order)
                    if fmt and _fits_all(conn, governed[kind], kind, fmt):
                        columns.formats[order] = fmt
    finally:
        conn.close()
    return found


def _fits_all(
    conn: duckdb.DuckDBPyConnection, columns: list[tuple[str, str]], kind: str, fmt: str
) -> bool:
    """True when *fmt* reads every value of every listed (file, column) the way it is written."""
    for path, name in columns:
        try:
            if not format_fits(conn, path, name, kind, fmt):
                return False
        except Exception as exc:
            reraise_if_interrupt(exc)
            return False
    return True


def _describe(scan: ColumnScan) -> str:
    low, high = scan.examples
    shown = ", ".join(dict.fromkeys(e for e in (low, high) if e))
    note = " (two-digit year)" if scan.two_digit_year else ""
    return f"  '{escape(scan.name)}': {escape(shown)}{note}"


def ask_date_formats(
    project_root: Path, params: dict[str, Any], console: Console
) -> dict[str, str]:
    """Settings (``date_format`` / ``timestamp_format``) the user chose; ``{}`` to change nothing."""
    directory = Path(str(params.get("directory") or ""))
    directory = directory if directory.is_absolute() else project_root / directory
    pattern = str(params.get("file_pattern") or "*.csv")
    if not directory.is_dir():
        return {}
    try:
        found = find_date_columns(directory, pattern)
    except Exception as exc:
        reraise_if_interrupt(exc)
        return {}
    chosen: dict[str, str] = {}
    for kind, columns in found.items():
        if not columns.risky:
            continue
        console.print(
            f"\n[bold]{_TITLES[kind]} that can be read either way[/bold] "
            "[dim](day first or month first)[/dim]"
        )
        for scan in columns.risky:
            console.print(_describe(scan))
        if not columns.formats:
            reason = (
                "No single order reads all of them as they are written."
                if len(columns.layouts) == 1 and None not in columns.layouts
                else "These are written in more than one way, so one format cannot cover them."
            )
            console.print(
                f"  [dim]{reason} Set {_SETTINGS[kind]} in "
                f".dango/sources.yml once they agree.[/dim]"
            )
            continue
        names = {
            "dmy": "Day first",
            "mdy": "Month first",
        }
        choices = [("Keep current behaviour (DuckDB guesses for each file; syncs warn)", "keep")]
        choices += [(f"{names[o]}: {fmt}", o) for o, fmt in columns.formats.items()]
        question = inquirer.List(
            "order",
            message=f"How are these {_TITLES[kind].lower()} written?",
            choices=choices,
            default="keep",
        )
        answers = inquirer.prompt(
            [question], theme=themes.GreenPassion(), raise_keyboard_interrupt=True
        )
        fmt = columns.formats.get((answers or {}).get("order", "keep"))
        if fmt:
            chosen[_SETTINGS[kind]] = fmt
            console.print(f"  [green]✓[/green] {_SETTINGS[kind]}: {escape(fmt)}")
    return chosen
