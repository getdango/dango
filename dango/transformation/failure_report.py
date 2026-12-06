"""dango/transformation/failure_report.py

Turns the output of a failed `run_dbt_models` into what a user is shown once (printable lines) and
what a log records (one short line). Secrets are redacted before anything is cut or escaped.
Never raises.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from dango.transformation.build_outcome import (
    ERRORED_NOTE_START,
    NOTICE_PREFIX,
    UNEXPLAINED_NOTE,
    notes_in,
    without_notes,
)
from dango.utils.error_text import redacted_error_text, rich_error_text

REASON_LOG_CHARS = 300
STORED_REASON_CHARS = 500  # the stored `transform_error` (sync history, initial sync, webhook)
_DETAIL_BLOCKS = 3
_DETAIL_LINES = 3
_STAMP_RE = re.compile(r"^\d{2}:\d{2}:\d{2}\s{2}")
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
# dbt's per-failure blocks after "Completed with ...": `Failure in model x (path)` (older dbt:
# `Database Error in model x`) and the message lines below it. Test failures are skipped: their names
# are in the notes already.
_HEADER_RE = re.compile(r"^(?:Failure|(?:Database|Runtime|Compilation) Error) in (?!test\b)\w+ ")
_NOISE_RE = re.compile(
    r"^(?:(?:Database|Runtime|Compilation) Error in |compiled code at |LINE \d+:|\^+$)"
)
_CAUSE_RE = re.compile(r"(?:Error in |Error:|timed out|Failure in )")
# dbt prints a compile, parse, profile or dependency error as `Encountered an error:`, then a bare
# `<Kind> Error` (or `<Kind> Error in model x (path)`) line and the message on the next line.
_KIND_HEADER_RE = re.compile(
    r"^(?:Compilation|Parsing|Runtime|Database|Dependency) Error(?: in .*)?$"
)
_FIX_PREFIX = "Suggested fix:"
# A DuckDB message starts with its kind ("Conversion Error: Could not convert string '<cell>' ...").
# The text after the kind can quote a row's values, so stored and sent text keeps only the kind.
_DB_KIND_RE = re.compile(r"^([A-Za-z][A-Za-z-]*(?: [A-Za-z-]+){0,3} Error):")
# Only a kind on this fixed list (DuckDB's exception type names) is kept, so no word of an error's
# text can reach stored or sent text: a value can hold a line shaped like "<words> Error: ...".
_DUCKDB_KINDS = frozenset(
    f"{name} Error"
    for name in (
        "Auto-load",
        "Binder",
        "Catalog",
        "Connection",
        "Constraint",
        "Conversion",
        "Decimal",
        "Dependency",
        "Divide by Zero",
        "Executor",
        "Expression",
        "Extension Autoloading",
        "FATAL",
        "HTTP",
        "INTERNAL",
        "INTERRUPT",
        "IO",
        "Index",
        "Invalid",
        "Invalid Configuration",
        "Invalid Input",
        "Invalid type",
        "Mismatch Type",
        "Missing Extension",
        "Network",
        "Not implemented",
        "NullPointer",
        "Object Size",
        "Optimizer",
        "Out of Memory",
        "Out of Range",
        "Parameter Not Allowed",
        "Parameter Not Resolved",
        "Parser",
        "Permission",
        "Planner",
        "Scheduler",
        "Sequence",
        "Serialization",
        "Settings",
        "Stat",
        "Syntax",
        "TransactionContext",
        "Unknown Type",
    )
)
_GENERIC_KIND = "Error"
# A failure dbt reports for one node while it ran against data: its message can quote a value.
# Hooks (`on-run-start`, `on-run-end`) are compiled during the run, so a hook macro can read
# data with run_query and raise with it: their `Compilation Error in operation` counts too.
_DATA_HEADER_RE = re.compile(r"^(?:(?:Runtime|Database) Error in |Compilation Error in operation )")
_UNKNOWN_CAUSE = "dbt error (the full message is in the terminal output and dbt's log)"
# Dango's own fixed sentence when it stops dbt (`run_dbt_models`, `run_dbt_snapshots`, `dbt parse`)
_OWN_TIMEOUT_RE = re.compile(
    r"^dbt (?:build|snapshot|parse) timed out after \d+ (?:minutes|seconds)$"
)
_WHOLE_KINDS = frozenset({"IO Error"})
_NODE_RE = re.compile(
    r"^(?:Failure|(?:(Database|Runtime|Compilation) Error)) in (?!test\b)(\w+) ([^\s(]+)"
)


@dataclass(frozen=True)
class FailureText:
    """What to print for a failed transform. Every line is redacted and Rich-escaped.

    ``reason`` is printed once, after the headline. ``raw`` is dbt's raw output (redacted, cut):
    set only when the verdict gave no usable reason, so a failure never has no cause.
    """

    reason: tuple[str, ...]
    raw: str = ""

    @property
    def explained(self) -> bool:
        """True when ``reason`` says what failed (no raw output is needed)."""
        return not self.raw


def _unstamped(line: str) -> str:
    return _STAMP_RE.sub("", line, count=1)


def _error_details(output: str) -> list[str]:
    """dbt's own error message lines for failed models, seeds, snapshots and hooks."""
    lines = output.splitlines()
    start = next((i for i, ln in enumerate(lines) if "Completed with" in ln), None)
    if start is None:
        return []
    found: list[str] = []
    blocks = 0
    in_block = False
    taken = 0
    for line in lines[start + 1 :]:
        body = _unstamped(line)
        stamped = body != line
        if body.startswith("Done."):
            break
        if _HEADER_RE.match(body):
            in_block = blocks < _DETAIL_BLOCKS
            blocks += 1
            taken = 0
            continue
        if not in_block:
            continue
        text = body.strip()
        if stamped and not text:
            in_block = False
        elif text and not _NOISE_RE.match(text) and taken < _DETAIL_LINES:
            found.append(text)
            taken += 1
    return found


def _is_explained(notes: list[str], details: list[str]) -> bool:
    if not notes or notes == [_sentence(UNEXPLAINED_NOTE)]:
        return False
    errored = any(n.startswith(_sentence(ERRORED_NOTE_START)) for n in notes)
    return bool(details) or not errored  # a failed node whose error text is unknown: show raw


def _sentence(note: str) -> str:
    text = note[len(NOTICE_PREFIX) :].strip() if note.startswith(NOTICE_PREFIX) else note
    return text[:1].upper() + text[1:]


def _suggested_fix(text: str) -> list[str]:
    """The single `Suggested fix:` line of `run_dbt_models`'s structured block, if there is one."""
    for line in text.splitlines():
        if line.startswith(_FIX_PREFIX):
            # the block puts the reason below the fix; here the reason is printed above it
            return [line.strip().replace("named below", "named above")]
    return []


def _known_kind(line: str) -> str | None:
    """The DuckDB kind *line* starts with, when it is on the fixed list."""
    kind = _DB_KIND_RE.match(line)
    return kind.group(1) if kind and kind.group(1) in _DUCKDB_KINDS else None


def _without_values(line: str) -> str:
    """*line*, or only its error kind when it is shaped like a DuckDB message (which can quote values).

    A kind that is not on the fixed list becomes the word "Error". An ``IO Error`` is kept whole: it
    names a file and the operating system's reason (a held warehouse lock, a full disk), never a
    row's values, and it tells the user what to do.
    """
    if _DB_KIND_RE.match(line) is None:
        return line
    kind = _known_kind(line)
    if kind in _WHOLE_KINDS:
        return line
    return kind or _GENERIC_KIND


def _failed_nodes(output: str) -> list[str]:
    """``<type> <name> (<error kind>)`` for each failed model, seed, snapshot or hook block.

    Only dbt's header (node type and name) and a DuckDB kind from the fixed list are read. A header
    counts only on a line dbt stamped with its time: the message lines under it are not stamped, so
    a value that holds "Failure in model x" on a line of its own cannot add a node.
    """
    lines = output.splitlines()
    start = next((i for i, ln in enumerate(lines) if "Completed with" in ln), None)
    if start is None:
        return []
    nodes: list[list[str]] = []  # [label, dbt kind, DuckDB kind]
    for line in lines[start + 1 :]:
        unstamped = _unstamped(line)
        body = unstamped.strip()
        if body.startswith("Done."):
            break
        stamped = unstamped != line
        node = _NODE_RE.match(body) if stamped and _HEADER_RE.match(body) else None
        if node:
            label = f"{node.group(2)} {node.group(3)}"
            dbt_kind = f"{node.group(1)} Error" if node.group(1) else ""
            if nodes and nodes[-1][0] == label:  # `Runtime Error in model x` under `Failure in`
                nodes[-1][1] = nodes[-1][1] or dbt_kind
            else:
                nodes.append([label, dbt_kind, ""])
            continue
        db_kind = _known_kind(body)
        if nodes and db_kind and not nodes[-1][2]:
            nodes[-1][2] = db_kind
    # no "name: kind" shape: a name like `x_token` would read as a secret to redact
    return [f"{label} ({db or dbt or 'error'})" for label, dbt, db in nodes[:_DETAIL_BLOCKS]]


def _stored_kind(line: str) -> str:
    """Only what a fixed list allows from a line that may quote data: dbt's node header, Dango's own
    timeout sentence, a DuckDB kind on the list (an ``IO Error`` line whole), or "" otherwise."""
    if _NODE_RE.match(line) or _OWN_TIMEOUT_RE.match(line):
        return line
    kind = _known_kind(line)
    if kind in _WHOLE_KINDS:
        return line
    return kind or ""


def _first_cause(text: str) -> str:
    """The first line of dbt's output that names an error, with its message line if it has one.

    A project-level error (parse, profile, packages, connection: no data was read) keeps its
    message, a DuckDB message cut to its kind. A node that failed while running against data
    (``Runtime Error in model x``, ``Database Error in model x``) and a bare error line keep only
    dbt's header and a DuckDB kind on the fixed list: a Python model's error can quote a value.
    """
    lines = [_unstamped(ln).strip() for ln in text.splitlines()]
    for i, line in enumerate(lines):
        if _KIND_HEADER_RE.match(line):
            message = next((ln for ln in lines[i + 1 :] if ln), "")
            if _DATA_HEADER_RE.match(line):
                message = _stored_kind(message)
            else:
                message = _without_values(message)
            return f"{line}: {message}" if message else line
        if _CAUSE_RE.search(line):
            return _stored_kind(line) or _UNKNOWN_CAUSE
    return ""


def describe_failure(project_root: Path | None, dbt_output: str) -> FailureText:
    """The printable text of a failed ``run_dbt_models`` output (see ``FailureText``)."""
    redacted = _ANSI_RE.sub("", redacted_error_text(project_root, dbt_output))
    notes = notes_in(redacted)
    details = _error_details(redacted)
    if _is_explained(notes, details):
        shown = [*notes, *details, *_suggested_fix(redacted)]
        return FailureText(reason=tuple(rich_error_text(None, ln) for ln in shown))
    return FailureText(
        reason=tuple(rich_error_text(None, n) for n in notes),
        raw=rich_error_text(None, without_notes(redacted)),
    )


def reason_line(project_root: Path | None, dbt_output: str, limit: int = REASON_LOG_CHARS) -> str:
    """One short plain line saying why a ``run_dbt_models`` build failed (stored, sent and logged).

    The known reason: the notes plus each failed node's name and error kind, never DuckDB's message
    (it can quote a row's values; the terminal and dbt's own log keep it). Otherwise the first line
    of dbt's output that names an error, a DuckDB message cut to its kind. Redacted first, then cut
    to ``limit``; never contains a newline.
    """
    redacted = _ANSI_RE.sub("", redacted_error_text(project_root, dbt_output))
    notes = notes_in(redacted)
    details = _error_details(redacted)
    if _is_explained(notes, details):
        parts = [*notes, *_failed_nodes(redacted)]
    else:
        parts = [_first_cause(redacted) or (notes[0] if notes else "dbt exited with an error")]
    return _one_line("; ".join(parts), limit)


def exception_line(project_root: Path | None, error: object, limit: int = REASON_LOG_CHARS) -> str:
    """One short plain line for an exception (redacted first, then cut to ``limit``). Never raises.

    An exception whose message is empty or cannot be printed is named by its type instead.
    """
    try:
        redacted = _ANSI_RE.sub("", redacted_error_text(project_root, error))
        line = _one_line(redacted, limit)
    except Exception:  # str(error) may raise or return a non-string
        line = ""
    if line:
        return line
    return type(error).__name__ if isinstance(error, BaseException) else "unknown error"


def _one_line(text: str, limit: int) -> str:
    line = " ".join(text.split())
    return line if len(line) <= limit else f"{line[: limit - 3]}..."
