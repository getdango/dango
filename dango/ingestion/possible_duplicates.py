"""dango/ingestion/possible_duplicates.py

Finds a resumed dlt load that may write append-table rows twice, and saves a warning. Never
changes or deletes a row.

dlt marks a load job done only after the job's rows are committed. If the process is killed between
that commit and the "done" marker, dlt keeps the job as started and the next sync runs it again. For
an append table that writes the same rows a second time. Merge tables load through a staging table,
and replace tables are replaced by the next load, so they end up right. Dango cannot tell those
copies from rows the source really sent twice, so it only warns.

``check_before_load()`` runs under the write lock, just before dlt loads. It looks for started jobs
of root append tables, in packages dlt will resume, whose rows are already in the table (rows with
that package's ``_dlt_load_id``). It saves the warning before the load starts, so a second kill
cannot lose it. When the warning cannot be saved it raises ``WarningNotSaved`` and nothing loads.
``apply_to_result()`` runs after each source sync: a successful full refresh clears the warning;
otherwise an active warning is added to the result and its message returned for printing. The saved record and the message
are in ``dango/utils/possible_duplicates.py``. Local code: runs on Windows, macOS and Linux.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

from dango.utils.possible_duplicates import (
    clear_warning,
    qualified_tables,
    read_warning,
    save_warning,
    warning_text,
)

logger = logging.getLogger(__name__)

__all__ = [
    "WarningNotSaved",
    "apply_to_result",
    "check_before_load",
    "read_warning",
    "resumed_append_jobs",
    "warning_text",
]


class WarningNotSaved(Exception):
    """The possible-duplicates warning could not be saved, so the load did not start."""


def resumed_append_jobs(pipeline: Any) -> dict[str, set[str]]:
    """Root append tables with a started job that dlt will run again: ``{table: {load_id}}``.

    A started job that has its "done" marker is finished without running again, so it is left out.
    dlt's own tables and nested tables are left out too.
    """
    from dlt.common.schema.utils import get_write_disposition, is_nested_table
    from dlt.common.storages.load_package import ParsedLoadJobFileName

    load_storage = pipeline._get_load_storage()
    if not load_storage.is_storage_ready():
        return {}
    packages = load_storage.normalized_packages
    found: dict[str, set[str]] = {}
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
            schema_table = tables.get(table)
            if table.startswith("_dlt") or schema_table is None or is_nested_table(schema_table):
                continue
            if get_write_disposition(tables, table) == "append":
                found.setdefault(table, set()).add(load_id)
    return found


def _has_rows_of(connection: Any, dataset: str, table: str, load_ids: set[str]) -> bool:
    """True when the table already holds rows of one of *load_ids*, or that cannot be read."""
    try:
        present = connection.execute(
            "SELECT 1 FROM information_schema.tables WHERE table_schema = ? AND table_name = ?",
            [dataset, table],
        ).fetchone()
        if present is None:
            return False
        from duckdb import ColumnExpression, ConstantExpression

        # A table name, not SQL text (a name with a double quote fails here: counted as unknown)
        rows = connection.table(f'"{dataset}"."{table}"')
        load_id = ColumnExpression("_dlt_load_id")
        wanted = load_id.isin(*(ConstantExpression(i) for i in sorted(load_ids)))
        return rows.filter(wanted).limit(1).fetchone() is not None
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
        found = resumed_append_jobs(pipeline)
    except Exception as exc:  # dlt cannot list its packages: its own load will report that
        logger.warning("possible_duplicates_jobs_unreadable: %s", type(exc).__name__)
        return
    if not found:
        return
    connection = connect()
    try:
        found = {t: ids for t, ids in found.items() if _has_rows_of(connection, dataset, t, ids)}
    finally:
        connection.close()
    if not found:
        return
    try:
        save_warning(project_root, source_name, dataset, found)
    except Exception as exc:
        raise WarningNotSaved(
            f"Some rows of an earlier, interrupted load of '{source_name}' are already in the "
            "warehouse, and loading it again may write them a second time. Dango could not save "
            f"the warning about that ({type(exc).__name__}), so it did not load anything. Make "
            "sure the project's .dango/state folder can be written, then run the sync again."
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
