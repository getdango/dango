"""dango/ingestion/file_key_delete.py

The upload page deletes one file of a csv / local_files source by its key (``file_keys.py``): the
rows whose ``_dango_file_path`` is the file's key and the records of that key. A key is only right
once the source's keys are filled and follow the current ``directory`` setting, so before its delete
the route (under the dbt lock it already holds) runs what a plain sync runs first:
``keys_ready_for_delete()`` = the per-name check (#891), the fill when it is needed, and the rebase.
Each of those is its own transaction and changes nothing when it refuses; the route then answers 409
with the refusal's text and deletes nothing.

Local code: Windows, macOS, Linux.
"""

from __future__ import annotations

from functools import partial
from pathlib import Path

import duckdb

from dango.ingestion.file_key_rebase import rebase_keys
from dango.ingestion.file_keys import FillPlace, file_key, fill_file_keys, fill_needed
from dango.ingestion.file_listing import list_source_files
from dango.ingestion.file_records import refusal_before_sync


def keys_ready_for_delete(
    conn: duckdb.DuckDBPyConnection,
    project_root: Path,
    *,
    source_name: str,
    folder: Path,
    setting: Path,
    pattern: str,
) -> str | None:
    """Fill and rebase *source_name*'s keys as a plain sync does before it loads. Returns None when
    the keys are ready, else the refusal's text (*conn* is then closed, nothing changed).

    Only for a source whose raw table exists (without rows nothing is matched by key). *folder* is
    the source folder as listed (project root joined with *setting*), as the loader keys files.
    """
    # lazy: csv_loader imports file_keys and file_records; this module is imported by the web route
    from dango.ingestion.csv_loader import SUPPORTED_READ_FUNCTIONS, _still_there

    schema = f"raw_{source_name}"
    listing = list_source_files(folder, pattern, SUPPORTED_READ_FUNCTIONS)
    if fill_needed(conn, source_name, schema, source_name, True):
        refused = refusal_before_sync(
            conn,
            project_root,
            source_name=source_name,
            target_schema=schema,
            table_name=source_name,
            table_exists=True,
            files_left=bool(listing.files or listing.kept),
            allow_empty_replace=False,
        )
        if refused is not None:
            return str(refused.get("error") or "The file records do not match the table.")
        place = FillPlace(
            folder=str(folder),
            setting=setting,
            listed={f: file_key(f, str(folder)) for f in listing.files},
            present=partial(_still_there, set(listing.files), listing, folder, setting),
        )
        filled = fill_file_keys(
            conn,
            source_name=source_name,
            schema=schema,
            table=source_name,
            table_exists=True,
            place=place,
        )
        if filled.refusal is not None:
            return str(filled.refusal.get("error"))
    rebased = rebase_keys(
        conn,
        source_name=source_name,
        schema=schema,
        table=source_name,
        table_exists=True,
        folder=str(folder),
        project_root=str(project_root),
        setting=setting,
    )
    if rebased.refusal is not None:
        return str(rebased.refusal.get("error"))
    return None
