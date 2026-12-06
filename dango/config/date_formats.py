"""dango/config/date_formats.py

The ``date_format`` and ``timestamp_format`` settings of a file source: which strptime layouts
are accepted. Pure functions; no I/O.
"""

from __future__ import annotations

from typing import Literal

Kind = Literal["date", "timestamp"]

MAX_FORMAT_LENGTH = 40

# What each accepted code stands for. %y is a two-digit year (00-68 is 20xx, 69-99 is 19xx).
_PARTS = {
    "d": "day",
    "m": "month",
    "b": "month",
    "B": "month",
    "Y": "year",
    "y": "year",
    "H": "hour",
    "I": "hour",
    "M": "minute",
    "S": "second",
    "p": "am/pm",
}
# Characters that may stand between the codes
_LITERALS = frozenset("/-. ,:T")

EXAMPLES = {
    "date": "'%d/%m/%Y' (day first), '%m/%d/%Y' (month first) or '%d/%m/%y' (two-digit year)",
    "timestamp": "'%d/%m/%Y %H:%M:%S', '%m/%d/%Y %H:%M' or '%d/%m/%y %I:%M %p'",
}


def format_problem(value: str, kind: Kind) -> str | None:
    """Why *value* is not usable as a date or timestamp format, or None when it is.

    Accepted: the codes %d %m %b %B %Y %y (and for timestamps %H %I %M %S %p) joined by
    ``/ - . : , T`` or a space. A format needs a day, a month and a year, once each; a
    timestamp format also needs an hour and minute, and %I and %p go together.
    """
    if not value.strip():
        return "must not be empty"
    if len(value) > MAX_FORMAT_LENGTH:
        return f"must be at most {MAX_FORMAT_LENGTH} characters"
    seen: dict[str, int] = {}
    codes: set[str] = set()
    i = 0
    while i < len(value):
        char = value[i]
        if char == "%":
            code = value[i + 1] if i + 1 < len(value) else ""
            if code not in _PARTS:
                shown = f"%{code}" if code else "a trailing %"
                return f"uses {shown}, which is not supported (use {EXAMPLES[kind]})"
            part = _PARTS[code]
            seen[part] = seen.get(part, 0) + 1
            if seen[part] > 1:
                return f"has the {part} more than once"
            codes.add(code)
            i += 2
            continue
        if char not in _LITERALS:
            return f"contains '{char}': write dates with % codes such as {EXAMPLES[kind]}"
        i += 1
    for needed in ("day", "month", "year"):
        if needed not in seen:
            return f"has no {needed} (use {EXAMPLES[kind]})"
    time_parts = {"hour", "minute", "second", "am/pm"} & set(seen)
    if kind == "date":
        if time_parts:
            return "must not include a time; set timestamp_format for date-and-time columns"
        return None
    if "hour" not in seen or "minute" not in seen:
        return f"needs an hour and a minute (use {EXAMPLES[kind]})"
    if ("I" in codes) != ("p" in codes):
        return "must use %I (12-hour clock) together with %p"
    return None


def validated_format(value: str | None, kind: Kind, name: str) -> str | None:
    """*value* trimmed, or None when unset; raises ValueError naming *name* when unusable."""
    if value is None:
        return None
    text = value.strip()
    problem = format_problem(text, kind)
    if problem:
        raise ValueError(f"{name} {problem}")
    return text
