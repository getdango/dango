"""dango/ingestion/possible_duplicates.py

Finds a resumed dlt load that may write append-table rows twice, and saves a warning. Never
changes or deletes a row.

dlt marks a load job done only after the job's rows are committed. If the process is killed between
that commit and the "done" marker, dlt keeps the job as started and the next sync runs it again. For
an append table, and for the child tables dlt makes from lists inside its rows, that writes the same
rows a second time. Only those tables are checked; merge and replace tables are not. Dango cannot
tell the copies from rows the source really sent twice, so it only warns.

``check_before_load()`` runs under the write lock, just before dlt loads. It looks for started jobs
of append tables and their child tables (dlt's nested tables, made from lists inside rows), in
packages dlt will resume, whose rows are already in the table. A root table's rows carry the
package's ``_dlt_load_id``. A child table has no load id, so its rows count as new unless their
parent row is an older one (``_dlt_parent_id`` -> the parent's ``_dlt_id``, up to the root). That
also finds child rows committed before their parent rows. It saves the warning before the load
starts, so a second kill cannot lose it. When the warning cannot be saved it raises ``WarningNotSaved`` and nothing loads.
``apply_to_result()`` runs after each source sync: a successful full refresh clears the warning;
otherwise an active warning is added to the result and its message returned for printing. The saved record and the message
are in ``dango/utils/possible_duplicates.py``. Local code: runs on Windows, macOS and Linux.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any, NamedTuple

from dango.utils.possible_duplicates import (
    clear_warning,
    qualified_tables,
    read_warning,
    save_warning,
    warning_text,
)

logger = logging.getLogger(__name__)

__all__ = [
    "ResumedJobs",
    "WarningNotSaved",
    "apply_to_result",
    "check_before_load",
    "read_warning",
    "resumed_append_jobs",
    "warning_text",
]


class WarningNotSaved(Exception):
    """The possible-duplicates warning could not be saved, so the load did not start."""


class ResumedJobs(NamedTuple):
    """Append tables with a started job that dlt will run again."""

    tables: dict[str, set[str]]  # table -> load ids of its packages
    parents: dict[str, list[str]]  # child table -> its parent tables, nearest first, up to the root


def _lineage(tables: dict[str, Any], table: str) -> list[str]:
    """The parent tables of *table*, nearest first, up to the root table."""
    lineage: list[str] = []
    parent = tables[table].get("parent")
    while parent and parent not in lineage and len(lineage) < len(tables):
        lineage.append(parent)
        parent = (tables.get(parent) or {}).get("parent")
    return lineage


def resumed_append_jobs(pipeline: Any) -> ResumedJobs:
    """Append tables, and their child tables, with a started job that dlt will run again.

    A started job that has its "done" marker is finished without running again, so it is left out.
    dlt's own tables are left out too. A child table counts when its root table is an append table.
    """
    from dlt.common.schema.utils import get_write_disposition
    from dlt.common.storages.load_package import ParsedLoadJobFileName

    found = ResumedJobs({}, {})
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
            table = ParsedLoadJobFileName.parse(file_name).table_name
            if table.startswith("_dlt") or table not in tables:
                continue
            if get_write_disposition(tables, table) != "append":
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
        logger.warning("possible_duplicates_check_unreadable: %s", type(exc).__name__)
        return True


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
        resumed = resumed_append_jobs(pipeline)
    except Exception as exc:  # dlt cannot list its packages: its own load will report that
        logger.warning("possible_duplicates_jobs_unreadable: %s", type(exc).__name__)
        return
    if not resumed.tables:
        return
    connection = connect()
    try:
        found = {
            table: ids
            for table, ids in resumed.tables.items()
            if _has_rows_of(connection, dataset, table, ids, resumed.parents.get(table, []))
        }
    finally:
        connection.close()
    if not found:
        return
    parents = {t: lineage for t, lineage in resumed.parents.items() if t in found}
    try:
        save_warning(project_root, source_name, dataset, found, parents)
    except Exception as exc:
        raise WarningNotSaved(
            f"Some rows of an earlier, interrupted load of '{source_name}' are already in the "
            "warehouse, and loading it again may write them a second time. Dango could not save "
            f"the warning about that ({type(exc).__name__}), so it did not load anything. Make "
            "sure the project's .dango/state folder can be written, then run the sync again. "
            f"Or run 'dango sync {source_name} --full-refresh', which reloads the source from "
            "the start and gets it syncing again."
        ) from exc


def apply_to_result(
    project_root: Path, source_name: str, result: dict[str, Any], full_refresh: bool
) -> str | None:
    """Clear the warning after a successful full refresh; else add it to *result*.

    Returns the message to print, or None. Never raises: a warning that cannot be read or cleared
    is logged and left as it is.
    """
    try:
        if full_refresh and result.get("status") == "success":
            clear_warning(project_root, source_name)
            return None
        warning = read_warning(project_root, source_name)
    except Exception as exc:
        logger.warning("possible_duplicates_not_applied: %s", type(exc).__name__)
        return None
    if warning is None:
        return None
    result["possible_duplicates"] = qualified_tables(warning)
    return warning_text(warning)
