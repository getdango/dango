"""dango/ingestion/possible_duplicates.py

Finds a resumed dlt load that may write rows twice, and saves a warning. Never changes or deletes a
row: every query here is a SELECT.

dlt marks a load job done only after the job's rows are committed. If the process is killed between
that commit and the "done" marker, dlt keeps the job as started and the next sync runs it again.
For an append table, and for the child tables dlt makes from lists inside its rows, that writes the
same rows a second time. For a merge table (any of dlt's merge strategies: delete-insert, upsert,
insert-only, scd2), and its child tables, the job loads into dlt's staging schema, so the staging
table gets the rows twice and dlt's merge step may copy both into the table. Whether it does
depends on the strategy and the table. Replace tables are not checked. Dango cannot tell the
copies from rows the source really sent twice, so it only warns.

``check_before_load()`` runs under the write lock, just before dlt loads. It looks for started jobs
(not the SQL merge step) in packages dlt will resume:
- An append table, or its child table (dlt's nested table, made from lists inside rows), counts
  when the job's rows are already in the table. A root table's rows carry the package's
  ``_dlt_load_id``. A child table has no load id, so its rows count as new unless their parent row
  is an older one (``_dlt_parent_id`` -> the parent's ``_dlt_id``, up to the root). That also finds
  child rows committed before their parent rows.
- A merge table, or its child table, counts when its staging table already has rows (dlt empties
  staging when a package starts, not when it is resumed; a root table's rows carry the load id).
It saves the warning before the load starts, so a second kill cannot lose it. When the warning
cannot be saved it raises ``WarningNotSaved`` and nothing loads.
``verify_after_load()`` runs after a successful load, still under the lock. For each merge table of
the warning it runs that table's query from the message on the table itself and removes the table
from the warning when no row is stored twice. A table it cannot check stays. Upsert tables are
never checked this way: dlt's upsert gives both copies of a row the newer load id and parent id
when the source sends that key again, so their query checks the whole table instead. A table that
is upsert in the pipeline's current schema (``upsert_tables()``; the user may have switched it since
the warning was saved) is moved for good to the whole-table list before anything is checked. Append
and upsert tables are only removed by the clear command or a full refresh that reloads them.
A sync timeout or an interrupt during either check is raised as it came, as in the rest of the load.
``apply_to_result()`` runs after each source sync. A successful full refresh clears the tables it
reloaded: both refresh paths (the staged reload and the replace-only path) name them in the
result's private ``_refreshed`` key, which is removed here. A warned table it did not reload stays. What is left of the warning is added to the result
and its message returned for printing. The saved
record and the message are in ``dango/utils/possible_duplicates.py``. Local code: runs on Windows,
macOS and Linux.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable, Collection
from pathlib import Path
from typing import Any, NamedTuple

from dango.ingestion.interrupts import find_sync_timeout, reraise_if_interrupt
from dango.utils.possible_duplicates import (
    qualified_tables,
    read_warning,
    remove_refreshed,
    remove_tables,
    save_warning,
    table_query,
    warning_text,
)

logger = logging.getLogger(__name__)

__all__ = [
    "ResumedJobs",
    "WarningNotSaved",
    "apply_to_result",
    "check_before_load",
    "read_warning",
    "resumed_jobs",
    "upsert_tables",
    "verify_after_load",
    "warning_text",
]


class WarningNotSaved(Exception):
    """The possible-duplicates warning could not be saved, so the load did not start."""


class ResumedJobs(NamedTuple):
    """Append and merge tables with a started job that dlt will run again."""

    tables: dict[str, set[str]]  # table -> load ids of its packages
    parents: dict[str, list[str]]  # child table -> its parent tables, nearest first, up to the root
    merge: dict[str, set[str]]  # the merge tables among them -> their staging schemas
    whole: set[str]  # the upsert tables among them (root and child)


def _raise_if_stopped(error: Exception) -> None:
    """Raise again a sync timeout or an interrupt that *error* is or wraps; else do nothing."""
    reraise_if_interrupt(error)
    timeout = find_sync_timeout(error)
    if timeout is not None:
        raise timeout


def _lineage(tables: dict[str, Any], table: str) -> list[str]:
    """The parent tables of *table*, nearest first, up to the root table."""
    lineage: list[str] = []
    parent = tables[table].get("parent")
    while parent and parent not in lineage and len(lineage) < len(tables):
        lineage.append(parent)
        parent = (tables.get(parent) or {}).get("parent")
    return lineage


def resumed_jobs(pipeline: Any) -> ResumedJobs:
    """Append and merge tables, and their child tables, with a started job dlt will run again.

    A started job that has its "done" marker is finished without running again, so it is left out.
    dlt's own tables are left out too, and so is a merge table's SQL merge step (it loads no file).
    A child table counts as its root table does (dlt gives it the root's write disposition).
    """
    from dlt.common.schema.utils import get_merge_strategy, get_write_disposition
    from dlt.common.storages.load_package import ParsedLoadJobFileName

    from dango.ingestion.staging_cleanup import staging_dataset_name

    found = ResumedJobs({}, {}, {}, set())
    load_storage = pipeline._get_load_storage()
    if not load_storage.is_storage_ready():
        return found
    packages = load_storage.normalized_packages
    for load_id in packages.list_packages():
        started = packages.list_started_jobs(load_id)
        if not started:
            continue
        marked = set(packages.list_pending_transitions(load_id))
        tables = packages.load_schema(load_id).tables
        for job_path in started:
            file_name = os.path.basename(job_path)
            if file_name in marked:
                continue
            job = ParsedLoadJobFileName.parse(file_name)
            table = job.table_name
            if table.startswith("_dlt") or table not in tables:
                continue
            disposition = get_write_disposition(tables, table)
            if disposition == "merge" and job.file_format != "sql":
                staging = staging_dataset_name(pipeline, load_id)
                found.merge.setdefault(table, set()).add(staging)
                if get_merge_strategy(tables, table) == "upsert":  # a child table: its root's
                    found.whole.add(table)
            elif disposition != "append":
                continue
            found.tables.setdefault(table, set()).add(load_id)
            lineage = _lineage(tables, table)
            if lineage:
                found.parents[table] = lineage
    return found


def _exists(connection: Any, dataset: str, table: str) -> bool:
    present = connection.execute(
        "SELECT 1 FROM information_schema.tables WHERE table_schema = ? AND table_name = ?",
        [dataset, table],
    ).fetchone()
    return present is not None


def _relation(connection: Any, dataset: str, table: str) -> Any:
    # A table name, not SQL text (a name with a double quote fails here: counted as unknown)
    return connection.table(f'"{dataset}"."{table}"')


def _load_id_in(load_ids: set[str]) -> Any:
    from duckdb import ColumnExpression, ConstantExpression

    return ColumnExpression("_dlt_load_id").isin(*(ConstantExpression(i) for i in sorted(load_ids)))


def _under(rows: Any, parents: Any, how: str) -> Any:
    """*rows* whose parent row is in *parents* (``semi``), or is not (``anti``)."""
    return rows.set_alias("c").join(
        parents.select("_dlt_id").set_alias("p"), "c._dlt_parent_id = p._dlt_id", how=how
    )


def _old_rows(connection: Any, dataset: str, lineage: list[str], load_ids: set[str]) -> Any:
    """Rows of ``lineage[0]`` stored by earlier loads, or None when there are none.

    *lineage* is a table and then its parent tables up to the root. A root row is old when its
    ``_dlt_load_id`` is another load's; a child row is old when its parent row is old.
    """
    table, *up = lineage
    if not _exists(connection, dataset, table):
        return None
    rows = _relation(connection, dataset, table)
    if not up:
        return rows.filter(~_load_id_in(load_ids))
    old_parents = _old_rows(connection, dataset, up, load_ids)
    if old_parents is None:
        return None
    return _under(rows, old_parents, "semi")


def _has_rows_of(
    connection: Any, dataset: str, table: str, load_ids: set[str], parents: list[str]
) -> bool:
    """True when the table already holds rows of one of *load_ids*, or that cannot be read.

    *parents* are the table's parent tables, nearest first (empty for a root table).
    """
    try:
        if not _exists(connection, dataset, table):
            return False
        rows = _relation(connection, dataset, table)
        if not parents:
            return rows.filter(_load_id_in(load_ids)).limit(1).fetchone() is not None
        old_parents = _old_rows(connection, dataset, parents, load_ids)
        if old_parents is not None:
            rows = _under(rows, old_parents, "anti")
        return rows.limit(1).fetchone() is not None
    except Exception as exc:  # cannot tell: warn rather than stay silent
        _raise_if_stopped(exc)
        logger.warning("possible_duplicates_check_unreadable: %s", type(exc).__name__)
        return True


def _staging_has_rows(
    connection: Any, staging: set[str], table: str, load_ids: set[str], parents: list[str]
) -> bool:
    """True when a staging table of *table* has rows (a root table: of *load_ids*), or that cannot
    be read."""
    try:
        for schema in sorted(staging):
            if not _exists(connection, schema, table):
                continue
            rows = _relation(connection, schema, table)
            if not parents:
                rows = rows.filter(_load_id_in(load_ids))
            if rows.limit(1).fetchone() is not None:
                return True
        return False
    except Exception as exc:  # cannot tell: warn rather than stay silent
        _raise_if_stopped(exc)
        logger.warning("possible_duplicates_check_unreadable: %s", type(exc).__name__)
        return True


def _committed(connection: Any, dataset: str, resumed: ResumedJobs, table: str) -> bool:
    ids, parents = resumed.tables[table], resumed.parents.get(table, [])
    if table in resumed.merge:
        return _staging_has_rows(connection, resumed.merge[table], table, ids, parents)
    return _has_rows_of(connection, dataset, table, ids, parents)


def check_before_load(
    project_root: Path,
    source_name: str,
    pipeline: Any,
    dataset: str,
    connect: Callable[[], Any],
) -> None:
    """Save the warning when the coming load may write some rows a second time.

    Raises:
        WarningNotSaved: the warning could not be saved; the caller must not load.
    """
    try:
        resumed = resumed_jobs(pipeline)
    except Exception as exc:  # dlt cannot list its packages: its own load will report that
        _raise_if_stopped(exc)
        logger.warning("possible_duplicates_jobs_unreadable: %s", type(exc).__name__)
        return
    if not resumed.tables:
        return
    connection = connect()
    try:
        found = {
            table: ids
            for table, ids in resumed.tables.items()
            if _committed(connection, dataset, resumed, table)
        }
    finally:
        connection.close()
    if not found:
        return
    parents = {t: lineage for t, lineage in resumed.parents.items() if t in found}
    try:
        save_warning(
            project_root, source_name, dataset, found, parents, set(resumed.merge), resumed.whole
        )
    except Exception as exc:
        _raise_if_stopped(exc)
        raise WarningNotSaved(
            f"Some rows of an earlier, interrupted load of '{source_name}' are already in the "
            "warehouse, and loading it again may write them a second time. Dango could not save "
            f"the warning about that ({type(exc).__name__}), so it did not load anything. Make "
            "sure the project's .dango/state folder can be written, then run the sync again. "
            f"Or run 'dango sync {source_name} --full-refresh', which reloads the source from "
            "the start and gets it syncing again."
        ) from exc


def _no_rows_twice(connection: Any, warning: dict[str, Any], table: str) -> bool:
    """True when the message's query for *table* finds no row stored twice; False when it does,
    or cannot run."""
    try:
        return connection.execute(table_query(warning, table)).fetchone() is None
    except Exception as exc:
        _raise_if_stopped(exc)
        logger.warning("possible_duplicates_verify_failed: %s", type(exc).__name__)
        return False


def upsert_tables(pipeline: Any) -> set[str] | None:
    """The tables that are upsert in *pipeline*'s current schema (a child table: its root's), or
    None when that cannot be read."""
    from dlt.common.schema.utils import get_merge_strategy

    try:
        tables = pipeline.default_schema.tables
        return {t for t in tables if get_merge_strategy(tables, t) == "upsert"}
    except Exception as exc:
        _raise_if_stopped(exc)
        logger.warning("possible_duplicates_strategy_unreadable: %s", type(exc).__name__)
        return None


def verify_after_load(
    project_root: Path,
    source_name: str,
    connect: Callable[[], Any],
    upsert: Collection[str] | None = (),
) -> None:
    """After a successful load: remove each merge table whose rows are no longer stored twice.

    *upsert* names the tables that are upsert now (None: not known, so nothing is checked). Such a
    table is moved for good to the whole-table list and saved before anything is checked. Anything
    that goes wrong keeps the warning as it is. Raises only a sync timeout or an interrupt.
    """
    try:
        warning = read_warning(project_root, source_name)
        if warning is None or not warning["verify"] or upsert is None:
            return
        moved = set(warning["verify"]) & set(upsert)
        if moved:
            found = {t: set(warning["tables"][t]) for t in moved}
            warning = save_warning(
                project_root, source_name, warning["dataset"], found, whole=moved
            )
        if not warning["verify"]:
            return
        connection = connect()
        try:
            clean = {t for t in warning["verify"] if _no_rows_twice(connection, warning, t)}
        finally:
            connection.close()
        remove_tables(project_root, source_name, clean)
    except Exception as exc:
        _raise_if_stopped(exc)
        logger.warning("possible_duplicates_verify_failed: %s", type(exc).__name__)


def apply_to_result(
    project_root: Path, source_name: str, result: dict[str, Any], full_refresh: bool
) -> str | None:
    """Clear the tables a successful full refresh reloaded; add what is left of the warning to *result*.

    Returns the message to print, or None. Never raises: a warning that cannot be read or cleared
    is logged and left as it is.
    """
    refreshed = result.pop("_refreshed", None)  # the tables the full refresh rewrote
    try:
        if full_refresh and result.get("status") == "success" and refreshed:
            remove_refreshed(
                project_root, source_name, refreshed["dataset"], set(refreshed["tables"])
            )
        warning = read_warning(project_root, source_name)
    except Exception as exc:
        logger.warning("possible_duplicates_not_applied: %s", type(exc).__name__)
        return None
    if warning is None:
        return None
    result["possible_duplicates"] = qualified_tables(warning)
    return warning_text(warning)
