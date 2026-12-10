"""dango/ingestion/csv_date_types.py

The values the CSV date code passes around: the declared settings, what a scan found in a
column, how to read a file, and the layout of a written date.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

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
    converted: set[str] = field(default_factory=set)  # columns read by a declared format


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
