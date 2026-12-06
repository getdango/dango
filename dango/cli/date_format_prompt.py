"""dango/cli/date_format_prompt.py

The source wizard's date check: sample a file source's CSV files, and when dates in them could be
read either way, show them and ask how they are written. Keeping the current behaviour is the
default, so the question never blocks.
"""

from __future__ import annotations

import glob
from pathlib import Path
from typing import Any

import duckdb
import inquirer
from inquirer import themes
from rich.console import Console
from rich.markup import escape

from dango.ingestion.csv_dates import ColumnScan, DateSettings, format_for, scan_file
from dango.ingestion.interrupts import reraise_if_interrupt

MAX_FILES_LOOKED_AT = 5
_SETTINGS = {"date": "date_format", "timestamp": "timestamp_format"}
_TITLES = {"date": "Dates", "timestamp": "Dates with a time"}


def ambiguous_columns(directory: Path, pattern: str) -> dict[str, list[ColumnScan]]:
    """Columns of the first few CSV files whose dates could be read two ways, by kind.

    A file that cannot be read is skipped; the sync reports it. A column is listed once.
    """
    paths = sorted(
        p for p in glob.glob(str(directory / pattern)) if Path(p).suffix.lower() == ".csv"
    )
    found: dict[str, list[ColumnScan]] = {"date": [], "timestamp": []}
    if not paths:
        return found
    conn = duckdb.connect()
    try:
        for path in paths[:MAX_FILES_LOOKED_AT]:
            try:
                scans = scan_file(conn, path, DateSettings(), full=False)
            except Exception as exc:
                reraise_if_interrupt(exc)
                continue
            for scan in scans:
                risky = (
                    scan.numeric and not scan.iso_only and (scan.ambiguous or scan.two_digit_year)
                )
                listed = {c.name for c in found.get(scan.kind or "", [])}
                if scan.kind and risky and scan.name not in listed:
                    found[scan.kind].append(scan)
    finally:
        conn.close()
    return found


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
        found = ambiguous_columns(directory, pattern)
    except Exception as exc:
        reraise_if_interrupt(exc)
        return {}
    chosen: dict[str, str] = {}
    for kind, scans in found.items():
        if not scans:
            continue
        console.print(
            f"\n[bold]{_TITLES[kind]} that can be read either way[/bold] "
            "[dim](day first or month first)[/dim]"
        )
        for scan in scans:
            console.print(_describe(scan))
        day_first, month_first = format_for(scans[0], "dmy"), format_for(scans[0], "mdy")
        if day_first is None or month_first is None:
            console.print(
                f"  [dim]Set {_SETTINGS[kind]} in .dango/sources.yml to choose the order.[/dim]"
            )
            continue
        choices = [
            ("Keep current behaviour (DuckDB guesses for each file; syncs warn)", "keep"),
            (f"Day first: {day_first}", "dmy"),
            (f"Month first: {month_first}", "mdy"),
        ]
        question = inquirer.List(
            "order",
            message=f"How are these {_TITLES[kind].lower()} written?",
            choices=choices,
            default="keep",
        )
        answers = inquirer.prompt([question], theme=themes.GreenPassion())
        order = (answers or {}).get("order", "keep")
        fmt = format_for(scans[0], order) if order in ("dmy", "mdy") else None
        if fmt:
            chosen[_SETTINGS[kind]] = fmt
            console.print(f"  [green]✓[/green] {_SETTINGS[kind]}: {escape(fmt)}")
    return chosen
