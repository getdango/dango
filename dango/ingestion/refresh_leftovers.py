"""dango/ingestion/refresh_leftovers.py

What to say about the tables a stopped csv / local_files full refresh left in ``raw_<name>``.

Since 1.0.15 a full refresh loads into ``<name>_build_<8 hex>_pre_refresh_backup`` and records that
name in ``.dango/state/refresh_builds/<name>.json`` first, so a hard kill before the swap leaves a
build that the record names (the live table is unchanged). Before 1.0.15 a full refresh renamed the
live table to ``<name>_pre_refresh_backup`` first, so a hard kill could leave the rows only in that
copy and no live table at all. Read-only: nothing here changes a table.
"""

from __future__ import annotations

from pathlib import Path

import duckdb

from dango.ingestion.file_refresh import recorded_builds, table_exists
from dango.utils.refresh_backup import REFRESH_BACKUP_SUFFIX, is_refresh_backup_table

_PREFIX = "raw_"


def leftover_note(project_root: Path, schema: str, table: str, live_exists: bool) -> str | None:
    """One line for ``dango db status`` about *table*, or None when it is not such a leftover.

    *live_exists* says whether the source's own table (``raw_<name>.<name>``) exists.
    """
    if not schema.startswith(_PREFIX) or not is_refresh_backup_table(table):
        return None
    source = schema[len(_PREFIX) :]
    live = f"{schema}.{source}"
    if table in recorded_builds(project_root, source):
        return (
            f"{schema}.{table} was left by a full refresh that was stopped before it finished. "
            f"{live} was not changed. The next 'dango sync {source} --full-refresh' removes it."
        )
    note = f"{schema}.{table} was kept by an earlier full refresh. Dango does not use or change it."
    if not live_exists:
        return (
            f"{note} {live} does not exist: the rows of that refresh are in this copy. "
            f"'dango sync {source} --full-refresh' loads the files again (this copy is kept)."
        )
    return (
        f"{note} If you no longer need it, delete it with DROP TABLE {schema}.{table} "
        "on data/warehouse.duckdb."
    )


def missing_table_error(
    conn: duckdb.DuckDBPyConnection, project_root: Path, source_name: str, recorded_files: int
) -> str | None:
    """Why a plain sync found nothing to load, when its files are recorded but its table is gone.

    None when the live table exists (the caller keeps its own message). A copy an earlier full
    refresh kept is named, because the rows may be only there.
    """
    schema = f"{_PREFIX}{source_name}"
    if table_exists(conn, schema, source_name):
        return None
    builds = set(recorded_builds(project_root, source_name))
    rows = conn.execute(
        "SELECT table_name FROM information_schema.tables WHERE lower(table_schema) = lower(?) "
        "AND table_type = 'BASE TABLE' AND lower(table_name) LIKE ? ESCAPE '\\' ORDER BY 1",
        [schema, "%" + REFRESH_BACKUP_SUFFIX.replace("_", "\\_")],
    ).fetchall()
    copies = [f"{schema}.{name}" for (name,) in rows if name not in builds]
    text = (
        f"{recorded_files} file(s) are recorded as loaded, but the table {schema}.{source_name} "
        "does not exist."
    )
    fix = f"Run 'dango sync {source_name} --full-refresh' to load the files again"
    if copies:
        return (
            f"{text} The rows of an earlier full refresh that was stopped are in "
            f"{', '.join(copies)}. {fix} (that table is kept)."
        )
    return f"{text} {fix}."
