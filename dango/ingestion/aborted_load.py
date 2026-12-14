"""dango/ingestion/aborted_load.py

A load dlt aborted after part of it was written, and the stop on plain syncs it leaves (B05).

When one load job fails terminally (a row the table refuses, for example), dlt aborts the whole
package: the jobs that already finished stay committed, the rest never load, and dlt never retries
it. No saved position is then right for a plain sync. The position from before the sync reads the
committed rows again, so tables that add rows each sync (append, or merge without a key) store them
twice, once more on every failing retry. The new position skips the rows that did not load. So a
sync whose load aborted a package writes a marker (``MARKER``, in the pipeline's folder) as soon as
dlt's load raises, with the worst case (the new position kept), before the lock is released, so a
kill or Ctrl+C after it leaves the stop. Only after the runner has kept or put back the position is
the marker rewritten with what it did (or removed, see below), so a kill, Ctrl+C or failed put-back
in between leaves the worst-case stop. Every later plain sync of that pipeline (of every source that
uses it) is refused until a successful
``--full-refresh`` (which reloads every table and removes the marker) or until the user deletes the
marker to go on anyway (the message says what that costs).

No marker is kept when putting the old position back is exact: every aborted package is this
run's, the old position was put back (the put-back succeeded), and no table that adds rows had any job committed. The next
sync then reads the same rows again and rewrites the same keys (merge with a key, replace, scd2).

- `aborted_packages()`: the packages dlt aborted in a failed load, from the error (dlt's
  ``PipelineStepFailed`` of the load step carries them, also when another error followed it).
- `assess()`: what to record, or None.
- `write_marker()`, `read_marker()`, `clear_marker()`, `refusal_text()`.

Local code: Windows, macOS, Linux.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from dango.logging import get_logger
from dango.utils.atomic_files import write_text_atomic

logger = get_logger(__name__)

__all__ = [
    "ABORTED_LOAD_ERROR_TYPE",
    "MARKER",
    "AbortedLoad",
    "aborted_packages",
    "assess",
    "clear_marker",
    "read_marker",
    "refusal_text",
    "write_marker",
]

#: In the pipeline's own folder: it goes with the folder (a replace-only full refresh, a removed
#: source and a restore move or delete it together with the saved position it is about).
MARKER = "dango_aborted_load.json"
ABORTED_LOAD_ERROR_TYPE = "aborted_partial_load"
_NAME = re.compile(r"[\w.$-]{1,200}")  # dlt load ids and table names: shown, never used as paths


@dataclass(frozen=True)
class AbortedLoad:
    """What an aborted load left: its load ids and the tables it concerns."""

    load_ids: tuple[str, ...]
    doubled: tuple[str, ...]  # committed tables a re-read adds to again (append, merge without key)
    missing: tuple[str, ...]  # tables some of whose rows did not load
    reread: bool  # the old position was put back: a plain sync reads the missing rows again


def _load_failures(error: BaseException | None) -> Iterable[Any]:
    """Every dlt load-step ``PipelineStepFailed`` in *error*'s chain (causes and contexts)."""
    seen: set[int] = set()
    stack = [error]
    while stack:
        current = stack.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        if getattr(current, "step", None) == "load" and hasattr(current, "step_info"):
            yield current
        stack += [current.__cause__, current.__context__]


def aborted_packages(*errors: BaseException | None) -> list[Any]:
    """dlt's ``LoadPackageInfo`` of every package a failed load in *errors* aborted (by load id)."""
    found: dict[str, Any] = {}
    for error in errors:
        for failure in _load_failures(error):
            for package in getattr(failure.step_info, "load_packages", None) or ():
                if getattr(package, "state", None) == "aborted":
                    found[package.load_id] = package
    return [found[load_id] for load_id in sorted(found)]


def _adds_rows_again(tables: dict[str, Any], table: str) -> bool:
    """True when loading the same rows into *table* again stores them twice (unknown: True)."""
    from dlt.common.schema.utils import (
        get_columns_names_with_prop,
        get_merge_strategy,
        get_root_table,
        get_write_disposition,
    )

    try:
        disposition = get_write_disposition(tables, table)
        if disposition == "append":
            return True
        if disposition != "merge":
            return False  # replace (or dlt's skip): the next load rewrites the whole table
        if get_merge_strategy(tables, table) == "scd2":
            return False  # a row with the same content is not versioned again
        root = get_root_table(tables, table)
        return not (
            get_columns_names_with_prop(root, "primary_key")
            or get_columns_names_with_prop(root, "merge_key")
        )
    except Exception as exc:
        logger.debug("aborted_table_unreadable: %s", type(exc).__name__)
        return True


def _tables(package: Any, states: tuple[str, ...]) -> set[str]:
    """User tables of *package*'s jobs in *states* (dlt's own tables left out)."""
    names: set[str] = set()
    for state in states:
        for job in package.jobs.get(state) or ():
            name = job.job_file_info.table_name
            if not name.startswith("_dlt"):
                names.add(name)
    return names


def assess(
    packages: list[Any], this_run: frozenset[str] | None, state_put_back: bool
) -> AbortedLoad | None:
    """What to record about *packages* (aborted by this sync's load), or None when nothing is.

    *this_run*: this sync's load ids (None: unknown). *state_put_back*: the position from before
    the sync is put back. Nothing is recorded only when that makes the next plain sync exact.
    """
    if not packages:
        return None
    doubled: set[str] = set()
    missing: set[str] = set()
    unknown = False
    for package in packages:
        try:
            tables = package.schema.tables
            written = _tables(package, ("completed_jobs",))
            doubled |= {t for t in written if _adds_rows_again(tables, t)}
            missing |= _tables(package, ("failed_jobs", "new_jobs", "started_jobs"))
        except Exception as exc:  # unreadable: record it, so the next sync stops and says so
            logger.debug("aborted_package_unreadable: %s", type(exc).__name__)
            unknown = True
    ours = this_run is not None and all(p.load_id in this_run for p in packages)
    reread = ours and state_put_back
    if reread and not doubled and not unknown:
        return None
    return AbortedLoad(
        load_ids=tuple(sorted(p.load_id for p in packages)),
        doubled=tuple(sorted(doubled)),
        missing=tuple(sorted(missing)),
        reread=reread,
    )


def read_marker(pipeline_dir: Path) -> dict[str, Any] | None:
    """The marker's content; None without one, ``{}`` when it cannot be read."""
    path = pipeline_dir / MARKER
    if not os.path.lexists(path):
        return None
    try:
        content = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return content if isinstance(content, dict) else {}


def _names(value: Any) -> list[str]:
    """The valid names in a marker field (anything else is dropped)."""
    if not isinstance(value, list):
        return []
    return [v for v in value if isinstance(v, str) and _NAME.fullmatch(v)]


def write_marker(pipeline_dir: Path, record: AbortedLoad) -> None:
    """Write the marker atomically, replacing one already there. Raises ``OSError``."""
    content = {
        "load_ids": list(record.load_ids),
        "doubled": list(record.doubled),
        "missing": list(record.missing),
        "reread": record.reread,
    }
    write_text_atomic(pipeline_dir / MARKER, json.dumps(content, indent=2) + "\n")


def clear_marker(pipeline_dir: Path) -> bool:
    """Remove the marker if there is one. True when none is left (False: it could not be removed)."""
    path = pipeline_dir / MARKER
    try:
        if os.path.lexists(path):
            path.unlink()
    except OSError as exc:
        logger.warning("aborted_load_marker_not_removed: %s", type(exc).__name__)
        return False
    return True


def _listed(names: list[str]) -> str:
    return ", ".join(names) if names else "(not known)"


def refusal_text(
    source_name: str, pipeline_dir: Path, shared_with: list[str] | None = None
) -> str | None:
    """Why a plain sync of *source_name* is refused, or None when no aborted load is recorded.

    *shared_with*: the other sources that use the same dlt pipeline (one folder, one marker). Their
    full refresh is refused while they share it, so the text then names the ways on that work.
    """
    content = read_marker(pipeline_dir)
    if content is None:
        return None
    marker = pipeline_dir / MARKER
    load_ids = _names(content.get("load_ids"))
    doubled = _names(content.get("doubled"))
    missing = _names(content.get("missing"))
    if not content:
        what = "The record of what it wrote cannot be read."
    else:
        what = f"Load {_listed(load_ids)}: tables without all of its rows: {_listed(missing)}."
        if doubled:
            what += (
                f" Tables holding rows it wrote that a plain sync would add a second time: "
                f"{_listed(doubled)} (those rows have _dlt_load_id {_listed(load_ids)})."
            )
    if content and content.get("reread") is True and doubled:
        tables = "table" if len(doubled) == 1 else "tables"
        verb = "holds" if len(doubled) == 1 else "hold"
        anyway = (
            f"{tables} {_listed(doubled)} then {verb} the rows of load {_listed(load_ids)} twice "
            "(no row is missing)"
        )
    elif content and content.get("reread") is True:
        anyway = f"the rows of load {_listed(load_ids)} may then be stored twice"
    else:
        anyway = "the rows that did not load may then stay missing, and rows may be stored twice"
    stopped = (
        f"Plain syncs of '{source_name}' are stopped: an earlier sync's load failed for good after "
        f"part of it was written to the warehouse, and dlt does not retry it. {what} Fix the cause "
        f"of that failure (see the source's sync history)"
    )
    lost = "rows the source no longer returns are lost"
    if shared_with:
        names = [source_name, *shared_with]
        quoted = ", ".join(f"'{n}'" for n in shared_with)
        others = f"source {quoted} uses" if len(shared_with) == 1 else f"sources {quoted} use"
        listed = ", ".join(f"'{n}'" for n in names)
        return (
            f"{stopped}. The stop is in the folder of dlt pipeline '{pipeline_dir.name}', which "
            f"{others} too, so it stops those as well, and a full refresh is refused while sources "
            f"share a pipeline. Two ways on: give each source its own pipeline_name (`dango "
            f"validate` explains how), then run `dango sync <source> --full-refresh` for each of "
            f"{listed}, the one that keeps the pipeline name '{pipeline_dir.name}' first: that "
            f"reloads their tables, which repairs them, and plain syncs run again ({lost}); or "
            f"delete {marker}, which lets plain syncs of all of them run again without a refresh; "
            f"{anyway}."
        )
    refresh = f"`dango sync {source_name} --full-refresh`"
    return (
        f"{stopped}, then run {refresh}: it reloads the source's tables, which repairs them, and "
        f"plain syncs run again ({lost}). To run plain syncs without a full refresh instead, "
        f"delete {marker}; {anyway}."
    )
