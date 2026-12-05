"""dango/ingestion/csv_date_order.py

Read CSV dates such as ``05/06/2026`` in the same order across the files of a source.

DuckDB guesses day-first or month-first file by file. A file is read in the other order only when
it can be read either way, another file of the source with the same date layout can only be read
that way, and no file with that layout can only be read the way DuckDB guessed. Column types are
never changed, and any failure while looking leaves the file to DuckDB's own guess.

Only date columns are handled: DuckDB does not recognise both orders for date-and-time values, so
a file whose times would need the other order too is left as DuckDB reads it.

Other files are judged by DuckDB's sample of them (the first rows); only a file about to be read in
the other order is read in full, so a file that loads with DuckDB's guess cannot start failing.
The files looked at are those being loaded and the most recently modified of the others.
"""

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

import duckdb

from dango.ingestion.interrupts import reraise_current_if_interrupt

# Day and month first, then a four-digit year: the layouts where the two can be swapped
_DAY_MONTH_YEAR = re.compile(r"^%([dm])([-/.])%([dm])\2%Y(.*)$")
_MAX_NAMED = 3
# Each file looked at costs a sniff on every sync that loads a CSV with day/month dates
_MAX_UNCHANGED_LOOKED_AT = 100


def _swapped(fmt: str | None) -> str | None:
    """*fmt* with day and month exchanged, or None when it has no order to exchange."""
    match = _DAY_MONTH_YEAR.match(fmt or "")
    if not match or match[1] == match[3]:
        return None
    return f"%{match[3]}{match[2]}%{match[1]}{match[2]}%Y{match[4]}"


def _order(fmt: str) -> str:
    return "day first" if fmt.startswith("%d") else "month first"


def _literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _modified(path: str) -> float:
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0.0


def _csv(paths: list[str]) -> list[str]:
    return [p for p in paths if Path(p).suffix.lower() == ".csv"]


def _names(paths: list[str]) -> str:
    shown = ", ".join(Path(p).name for p in paths[:_MAX_NAMED])
    more = len(paths) - _MAX_NAMED
    return f"{shown} and {more} more" if more > 0 else shown


@dataclass
class DateOrderPlan:
    """The ``dateformat`` to read each listed file with, and what to tell the user."""

    formats: dict[str, str] = field(default_factory=dict)
    messages: list[str] = field(default_factory=list)


class DateOrder:
    """Looks at the CSV files of one source on an open DuckDB connection."""

    def __init__(self, conn: duckdb.DuckDBPyConnection, source_name: str):
        self.conn = conn
        self.source_name = source_name
        self._guesses: dict[str, tuple[str | None, str | None]] = {}
        self._same: dict[tuple[str, str], bool | None] = {}

    def _sniff(self, path: str) -> tuple[str | None, str | None]:
        row = self.conn.execute(
            f"SELECT DateFormat, TimestampFormat FROM sniff_csv({_literal(path)})"
        ).fetchone()
        return row if row else (None, None)

    def _guess(self, path: str) -> tuple[str | None, str | None]:
        """DuckDB's (date, timestamp) formats for *path*."""
        if path not in self._guesses:
            try:
                self._guesses[path] = self._sniff(path)
            except Exception:
                reraise_current_if_interrupt()
                self._guesses[path] = (None, None)
        return self._guesses[path]

    def _columns(self, path: str, args: str = "") -> list[tuple]:
        query = f"DESCRIBE SELECT * FROM read_csv_auto({_literal(path)}{args})"
        return [(row[0], row[1]) for row in self.conn.execute(query).fetchall()]

    def _same_columns(self, path: str, fmt: str) -> bool | None:
        """Whether *fmt* gives the same columns and types (None: the file cannot be looked at)."""
        if (path, fmt) not in self._same:
            try:
                other = self._columns(path, f", dateformat={_literal(fmt)}")
                self._same[path, fmt] = other == self._columns(path)
            except Exception:
                reraise_current_if_interrupt()
                self._same[path, fmt] = None
        return self._same[path, fmt]

    def _reads_whole(self, path: str, fmt: str) -> bool:
        """True if every value of the file converts with *fmt*, with unchanged column types."""
        if not self._same_columns(path, fmt):
            return False
        try:
            # count(*) alone converts nothing; this converts every value
            self.conn.execute(
                f"SELECT count(COLUMNS(*)) FROM "
                f"read_csv_auto({_literal(path)}, dateformat={_literal(fmt)})"
            ).fetchone()
        except Exception:
            reraise_current_if_interrupt()
            return False
        return True

    def _proves(self, path: str, fmt: str) -> bool:
        """True if *path* is read as *fmt* and cannot be read in the other order."""
        other = _swapped(fmt)
        return (
            other is not None
            and self._guess(path)[0] == fmt
            and self._same_columns(path, other) is False
        )

    def _proof(self, files: list[str], fmt: str) -> str | None:
        return next((f for f in files if self._proves(f, fmt)), None)

    def plan(self, loading: list[str], unchanged: list[str]) -> DateOrderPlan:
        """Decide how to read the files in *loading*; files in *unchanged* are not re-read."""
        plan = DateOrderPlan()
        loading = _csv(loading)
        earlier = sorted(_csv(unchanged), key=_modified, reverse=True)[:_MAX_UNCHANGED_LOOKED_AT]
        switched: dict[tuple[str, str], list[str]] = {}  # (format used, proof file)
        mixed: dict[tuple[str, str, str], list[str]] = {}  # (guess, both proof files)
        timed: dict[tuple[str, str], list[str]] = {}  # (format wanted, proof file)
        noted: set[str] = set()
        for path in loading:
            guess, times = self._guess(path)
            other = _swapped(guess)
            if guess is None or other is None:
                continue
            self._note_earlier_files(plan, path, guess, other, earlier, noted)
            others = [f for f in loading + earlier if f != path]
            # Cheap look first: without a file guessed the other way there can be no proof
            if not any(self._guess(f)[0] == other for f in others):
                continue
            proof = self._proof(others, other)
            if proof is None or not self._reads_whole(path, other):
                continue
            against = self._proof(others, guess)
            if against is not None:
                mixed.setdefault((guess, proof, against), []).append(path)
            elif times and _swapped(times) and _order(times) == _order(guess):
                timed.setdefault((other, proof), []).append(path)
            else:
                plan.formats[path] = other
                switched.setdefault((other, proof), []).append(path)

        for (fmt, proof), paths in switched.items():
            plan.messages.append(
                f"Dates in {_names(paths)} could be read either way: read {_order(fmt)}, "
                f"because {Path(proof).name} can only be read that way."
            )
        for (guess, proof, against), paths in mixed.items():
            plan.messages.append(
                f"This source has dates in both orders ({Path(proof).name} is not {_order(guess)}, "
                f"{Path(against).name} is). {_names(paths)} could be read either way and "
                f"was read {_order(guess)}. Use YYYY-MM-DD dates to be sure."
            )
        for (fmt, proof), paths in timed.items():
            left = "day first" if _order(fmt) == "month first" else "month first"
            plan.messages.append(
                f"{Path(proof).name} shows that dates are {_order(fmt)}, but {_names(paths)} also "
                f"has date-and-time values, which are not changed and are read {left}, "
                "so the dates were left to match them. Use YYYY-MM-DD in this source to be sure."
            )
        return plan

    def _note_earlier_files(
        self,
        plan: DateOrderPlan,
        path: str,
        fmt: str,
        other: str,
        earlier: list[str],
        noted: set[str],
    ) -> None:
        """When *path* is the first to show the order, point at files loaded without it."""
        guessed_other = [f for f in earlier if self._guess(f)[0] == other]
        if fmt in noted or not guessed_other or not self._proves(path, fmt):
            return
        if self._proof(earlier, fmt) or self._proof(earlier, other):
            return  # the order was already known, or the files do not agree on one
        stale = [f for f in guessed_other if self._same_columns(f, fmt)]
        if not stale:
            return
        noted.add(fmt)
        plan.messages.append(
            f"{Path(path).name} shows that dates are {_order(fmt)}, but rows loaded earlier from "
            f"{_names(stale)} may have been read {_order(other)}. Rows already loaded are not "
            f"changed. To reload every file: dango sync {self.source_name} --full-refresh"
        )
