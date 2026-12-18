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

The same stop is left when a sync's load committed and a later step failed, and the position from
before the sync was put back because keeping the new one is not known to be safe (N7: `dlt_native`
and `rest_api` sources, whose code or settings decide how tables are written, and a built-in
connector with a replace table whose position may carry over). A plain sync would read the committed
rows again and store them twice in tables that add rows. `CommittedWrites` notes what each load of
a run committed; the runner writes its record (``after_commit``) before it puts the state back, so a
kill in the put-back leaves the stop. When no committed table adds rows, the re-read is exact and
nothing is recorded.

- `aborted_packages()`: the packages dlt aborted in a failed load, from the error (dlt's
  ``PipelineStepFailed`` of the load step carries them, also when another error followed it).
- `assess()`: what to record, or None.
- `CommittedWrites`: what a run's loads committed; `record()` says what to record (N7).
- `combine()`: one record of an aborted load and of committed packages put back beside it.
- `write_marker()`, `read_marker()`, `clear_marker()`, `refusal_text()`.
- The same stop is held by a staged full refresh over its swap (`refresh_stop.py`, V4-1); its
  record has ``FULL_REFRESH`` and `refusal_text()` says so.

Local code: Windows, macOS, Linux.
"""

from __future__ import annotations

import json
import os
import re
import stat
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

from dango.logging import get_logger
from dango.utils.atomic_files import move_into_place, write_text_atomic

logger = get_logger(__name__)

__all__ = [
    "ABORTED_LOAD_ERROR_TYPE",
    "MARKER",
    "AbortedLoad",
    "CommittedWrites",
    "aborted_packages",
    "assess",
    "FULL_REFRESH",
    "clear_marker",
    "combine",
    "read_marker",
    "refusal_text",
    "write_content",
    "write_marker",
]

#: In the pipeline's own folder: it goes with the folder (a replace-only full refresh, a removed
#: source and a restore move or delete it together with the saved position it is about).
MARKER = "dango_aborted_load.json"
ABORTED_LOAD_ERROR_TYPE = "aborted_partial_load"
#: Marker key: a staged full refresh started its swap and has not yet saved the matching position.
FULL_REFRESH = "full_refresh"
_MAX_MARKER_BYTES = 64 * 1024
_NAME = re.compile(r"[\w.$-]{1,200}")  # dlt load ids and table names: shown, never used as paths


@dataclass(frozen=True)
class AbortedLoad:
    """What an aborted load left: its load ids and the tables it concerns."""

    load_ids: tuple[str, ...]
    doubled: tuple[str, ...]  # committed tables a re-read adds to again (append, merge without key)
    missing: tuple[str, ...]  # tables some of whose rows did not load
    reread: bool  # the old position was put back: a plain sync reads the missing rows again
    after_commit: bool = False  # N7: committed loads put back, nothing missing (not aborted)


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


def _committed_doubled(package: Any) -> frozenset[str]:
    """Tables of *package*'s committed jobs that a re-read adds to again. Raises when unreadable."""
    tables = package.schema.tables
    return frozenset(
        t for t in _tables(package, ("completed_jobs",)) if _adds_rows_again(tables, t)
    )


def _schema_doubled(package: Any) -> frozenset[str] | None:
    """Every table of *package*'s schema that a re-read adds to again (its job list is gone)."""
    try:
        tables = package.schema.tables
        return frozenset(
            t for t in tables if not t.startswith("_dlt") and _adds_rows_again(tables, t)
        )
    except Exception as exc:
        logger.debug("committed_package_unreadable: %s", type(exc).__name__)
        return None


class CommittedWrites:
    """The packages one sync run's loads committed, and the tables of each that a re-read adds
    to again (N7). Made before the run's first load; never raises.

    A returned load is noted at once (``loaded()``): dlt deletes the job files of a committed package
    (``LOAD__DELETE_COMPLETED_JOBS``) and an error raised after the load loses the returned info.
    """

    def __init__(self) -> None:
        self._doubled: dict[str, frozenset[str] | None] = {}

    def _note(self, packages: Iterable[Any]) -> None:
        for package in packages:
            if getattr(package, "state", None) != "loaded" or package.load_id in self._doubled:
                continue
            try:
                self._doubled[package.load_id] = _committed_doubled(package)
            except Exception as exc:
                logger.debug("committed_package_unreadable: %s", type(exc).__name__)
                self._doubled[package.load_id] = None

    def loaded(self, load_info: Any) -> None:
        """Note the packages a load that returned committed."""
        try:
            self._note(load_info.load_packages)
        except Exception as exc:
            logger.debug("load_info_unreadable: %s", type(exc).__name__)

    def record(
        self,
        pipeline: Any,
        this_run: frozenset[str] | None,
        errors: tuple[BaseException | None, ...] = (),
        *,
        reread: bool = True,
    ) -> AbortedLoad | None:
        """What to record when the old position goes back after this run, or None (exact).

        *this_run*: this sync's load ids (None: unknown, then every package its loads committed
        counts). A committed package is one a load returned, one a failed load's error names as
        loaded, or one ``loaded`` on disk; one whose tables cannot be read is recorded with the
        tables a re-read may double "not known".
        """
        try:
            for error in errors:
                for failure in _load_failures(error):
                    self._note(getattr(failure.step_info, "load_packages", None) or ())
        except Exception as exc:
            logger.debug("load_failure_unreadable: %s", type(exc).__name__)
        ids = this_run if this_run is not None else frozenset(self._doubled)
        doubled: set[str] = set()
        named: list[str] = []
        for load_id in sorted(ids):
            if load_id in self._doubled:
                tables = self._doubled[load_id]
            else:
                try:
                    package = pipeline.get_load_package_info(load_id)
                except Exception:
                    continue  # no package of that id on disk: nothing of it was committed
                if getattr(package, "state", None) != "loaded":
                    continue  # waiting or aborted: not this record's (state kept, or B05)
                tables = _schema_doubled(package)
            if tables is None or tables:
                named.append(load_id)
                doubled |= tables or set()
        if not named:
            return None
        return AbortedLoad(
            load_ids=tuple(named),
            doubled=tuple(sorted(doubled)),
            missing=(),
            reread=reread,
            after_commit=True,
        )


def combine(first: AbortedLoad | None, second: AbortedLoad | None) -> AbortedLoad | None:
    """One record of both (an aborted load and committed packages put back beside it)."""
    if first is None or second is None:
        return first or second
    return AbortedLoad(
        load_ids=tuple(sorted({*first.load_ids, *second.load_ids})),
        doubled=tuple(sorted({*first.doubled, *second.doubled})),
        missing=tuple(sorted({*first.missing, *second.missing})),
        reread=first.reread and second.reread,
        after_commit=first.after_commit and second.after_commit,
    )


def read_marker(pipeline_dir: Path) -> dict[str, Any] | None:
    """The marker's content; None without one, ``{}`` when it cannot be read (not a regular file,
    e.g. a link to a device or a folder, over 64 KiB, or not a JSON object)."""
    path = pipeline_dir / MARKER
    if not os.path.lexists(path):
        return None
    try:
        if not stat.S_ISREG(path.stat().st_mode):  # a FIFO would block, a device never end
            return {}
        with open(path, "rb") as handle:
            data = handle.read(_MAX_MARKER_BYTES + 1)
        if len(data) > _MAX_MARKER_BYTES:
            return {}
        content = json.loads(data.decode("utf-8"))
    except (OSError, ValueError):
        return {}
    return content if isinstance(content, dict) else {}


def write_content(pipeline_dir: Path, content: dict[str, Any]) -> None:
    """Write *content* as the marker atomically. A link there is replaced, never written through
    (`write_text_atomic` follows a link and would rewrite whatever file it points to)."""
    path = pipeline_dir / MARKER
    text = json.dumps(content, indent=2) + "\n"
    if not os.path.islink(path):
        write_text_atomic(path, text)
        return
    temporary = pipeline_dir / f"{MARKER}.{uuid4().hex}.tmp"
    try:
        write_text_atomic(temporary, text)
        move_into_place(temporary, path)  # os.replace: the link itself is replaced
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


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
        "after_commit": record.after_commit,
    }
    write_content(pipeline_dir, content)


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

    A record with ``after_commit`` (N7) is about committed loads put back: nothing is missing.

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
    after_commit = bool(content) and content.get("after_commit") is True
    reread = bool(content) and content.get("reread") is True
    twice = f"(those rows have _dlt_load_id {_listed(load_ids)})"
    if not content:
        what = "The record of what it wrote cannot be read."
    elif after_commit:
        what = (
            f"Load {_listed(load_ids)}: tables a plain sync would add its rows to a second time: "
            f"{_listed(doubled)} {twice}."
        )
    else:
        what = f"Load {_listed(load_ids)}: tables without all of its rows: {_listed(missing)}."
        if doubled:
            what += (
                f" Tables holding rows it wrote that a plain sync would add a second time: "
                f"{_listed(doubled)} {twice}."
            )
    if reread and doubled:
        tables = "table" if len(doubled) == 1 else "tables"
        verb = "holds" if len(doubled) == 1 else "hold"
        anyway = (
            f"{tables} {_listed(doubled)} then {verb} the rows of load {_listed(load_ids)} twice "
            "(no row is missing)"
        )
    elif reread or after_commit:
        anyway = f"the rows of load {_listed(load_ids)} may then be stored twice"
    else:
        anyway = "the rows that did not load may then stay missing, and rows may be stored twice"
    if after_commit:
        put_back = (
            "the position from before that sync was put back"
            if reread
            else "putting the position from before that sync back failed, so either may be saved"
        )
        stopped = (
            f"Plain syncs of '{source_name}' are stopped: an earlier sync failed after its load "
            f"was written to the warehouse, and {put_back} (keeping the new one is not known to be "
            f"safe for this source). {what} See the source's sync history for that failure"
        )
    else:
        stopped = (
            f"Plain syncs of '{source_name}' are stopped: an earlier sync's load failed for good "
            f"after part of it was written to the warehouse, and dlt does not retry it. {what} Fix "
            f"the cause of that failure (see the source's sync history)"
        )
    refreshing = bool(content) and content.get(FULL_REFRESH) is True
    if refreshing:
        earlier = any(key in content for key in ("load_ids", "doubled", "missing"))
        refresh_anyway = (
            "if that full refresh had replaced the tables, tables that add rows each sync may "
            "then store rows twice"
        )
        stopped = (
            f"Plain syncs of '{source_name}' are stopped: a full refresh of it did not finish. It "
            "was stopped (killed or interrupted), failed, or could not save the new sync position, "
            "while it replaced the source's tables or just after. The tables may already hold the refreshed rows while the saved sync "
            "position is still the old one; a plain sync would then read the rows added since the "
            "previous sync again, and tables that add rows each sync (append) would store them "
            "twice"
        ) + (
            f". That refresh started while plain syncs were already stopped by an earlier load: "
            f"{what} See the source's sync history for that failure"
            if earlier
            else ""
        )
        anyway = f"{anyway}; {refresh_anyway}" if earlier else refresh_anyway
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
    then_run = f". Run {refresh} again" if refreshing else f", then run {refresh}"
    return (
        f"{stopped}{then_run}: it reloads the source's tables, which repairs them, and "
        f"plain syncs run again ({lost}). To run plain syncs without a full refresh instead, "
        f"delete {marker}; {anyway}."
    )
