"""dango/ingestion/refresh_outcome.py

What happens to a csv / local_files full refresh's backup once the load has returned.

The backup is dropped only when the new table can replace it: a success with rows (and, unless
``--allow-empty-replace`` is set, no file with no rows now that the backup has rows from), a
``partial`` load that has rows again for every file the backup has rows from, or an empty result
that ``--allow-empty-replace`` asked for and whose files were all read and had no rows. Anything
else puts the previous data back. Level 1 module; local code, runs on Windows, macOS and Linux.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import duckdb
from rich.console import Console
from rich.markup import escape

from dango.ingestion.file_refresh import RefreshState, _connect, _restore_quietly
from dango.ingestion.interrupts import reraise_if_interrupt
from dango.utils.refresh_backup import refresh_backup_table_name
from dango.validation import quote_identifier

console = Console()


def is_unwanted_empty_result(result: dict[str, Any], allow_empty_replace: bool) -> bool:
    """True when the load found nothing to load, which is not to replace the previous rows.

    Either no file matched (the flag does not cover that: no file was read), or every file was
    read and had no rows and the run did not ask for an empty result. A file that failed, or one
    that was not read again, makes it a load that did not work instead.
    """
    if result.get("rows_loaded") != 0 or result.get("skipped"):
        return False
    if result.get("files_read_empty"):
        return not allow_empty_replace
    return result.get("status") == "success"


def empty_result_error(
    state: RefreshState, result: dict[str, Any], allow_empty_replace: bool
) -> str:
    """What to say for an empty result that was not applied, with the command that applies it."""
    source_name, previous_rows = result["source"], state.previous_rows
    flag = f"dango sync {source_name} --allow-empty-replace"
    if result.get("files_read_empty"):
        # a plain sync keeps the old rows of a file that now has none
        flag = f"dango sync {source_name} --full-refresh --allow-empty-replace"
    elif allow_empty_replace:
        return (
            f"No source files were found for '{source_name}', so the full refresh was not "
            f"applied and the existing {previous_rows:,} rows preserved: it empties a table only "
            f"from files it has read. If you removed the files on purpose, run `{flag}` without "
            "--full-refresh."
        )
    return (
        f"Sync returned 0 rows — existing {previous_rows:,} rows preserved. "
        f"To force sync with empty data, use: {flag}"
    )


def _files_not_loaded_again(
    conn: duckdb.DuckDBPyConnection, target_schema: str, source_name: str, backup_name: str
) -> list[str] | None:
    """Files with rows in the backup and none in the new table (None: cannot be told)."""
    try:
        backup_found = conn.execute(
            "SELECT 1 FROM information_schema.tables WHERE table_schema = ? AND table_name = ?",
            [target_schema, backup_name],
        ).fetchall()
        if not backup_found:
            return []
        schema = quote_identifier(target_schema)
        rows = conn.execute(
            "SELECT _dango_filename FROM query_table(?) "
            "EXCEPT SELECT _dango_filename FROM query_table(?) ORDER BY 1",
            [f"{schema}.{quote_identifier(n)}" for n in (backup_name, source_name)],
        ).fetchall()
    except Exception as exc:
        reraise_if_interrupt(exc)
        return None
    return [str(row[0]) for row in rows]


def _listed(names: list[str]) -> str:
    """Up to five file names for a message."""
    return ", ".join(names[:5]) + (", ..." if len(names) > 5 else "")


def _emptied_files(result: dict[str, Any]) -> list[str]:
    """Files with no rows in a load that otherwise succeeded."""
    return list(result.get("empty_files") or []) if result.get("status") == "success" else []


def _incomplete_refresh_error(
    source_name: str,
    target_schema: str,
    backup_name: str,
    result: dict[str, Any],
    missing: list[str] | None,
    restored: bool,
) -> str:
    """What happened to a refresh that was not applied, and how to go on.

    The first line stands alone; without per-file failures the loader's own error follows it.
    """
    again = f"`dango sync {source_name} --full-refresh`"
    failed = result.get("failed_files") or []
    shown = "; ".join(f"{f['file']} ({f['reason']})" for f in failed[:5])
    if len(failed) > 5:
        shown += f"; and {len(failed) - 5} more"
    what = f"{len(failed)} file(s) failed to load: {shown}."
    cause, anyway = "", ""
    emptied = _emptied_files(result)
    if emptied:
        names = _listed(missing or emptied)
        one = len(missing or emptied) == 1
        what = f"{names} {'has' if one else 'have'} no rows now, " + (
            f"and the previous table had rows loaded from {'it' if one else 'them'}."
            if missing
            else "and the previous table could not be checked for rows loaded from "
            f"{'it' if one else 'them'}."
        )
        anyway = (
            f" If those rows are meant to go, run `dango sync {source_name} --full-refresh "
            "--allow-empty-replace`."
        )
    elif not failed:
        what = "the files could not be loaded (cause below)."
        cause = f"\n{result.get('error') or 'The load did not finish.'}"
    if not restored:
        after = f"check that table before you run {again} again."
        if backup_name == refresh_backup_table_name(source_name):
            after = (
                f"then run {again}: it is refused while that table exists and says how to keep "
                "or delete it."
            )
        return (
            f"Full refresh of '{source_name}' did not finish: {what} The previous data could not "
            f"be put back. It is kept in {target_schema}.{backup_name} and was not deleted; "
            f"{target_schema}.{source_name} holds only what loaded now. Fix the file(s), "
            f"{after}{cause}"
        )
    why = ""
    if emptied:
        pass  # what happened already names them
    elif missing:
        why = f" The new table had no rows previously loaded from {_listed(missing)}."
    elif result.get("status") == "partial":
        why = " The new table could not be shown to cover the previous one."
    return (
        f"Full refresh of '{source_name}' was not applied and the previous data was restored: "
        f"{what}{why} Fix the file(s) and run {again} again. A file you remove from the folder "
        f"takes its rows with it.{anyway}{cause}"
    )


def settle_refresh_backup(
    state: RefreshState,
    result: dict[str, Any],
    *,
    duckdb_path: Path,
    source_name: str,
    target_schema: str,
    label: str,
    allow_empty_replace: bool,
) -> dict[str, Any] | None:
    """Drop the backup of a refresh whose new table replaces it; otherwise put it back.

    Returns ``None`` when *result* stands, else the result to return instead: ``success`` for an
    empty result that was asked for, ``failed`` when the previous data was not replaced.
    Without ``allow_empty_replace`` that includes a success in which a file that now has no rows
    had rows in the previous table.
    """
    if not state.has_backup:
        return None
    status = result.get("status")
    emptied = allow_empty_replace and bool(result.get("files_read_empty"))
    loaded = bool(result.get("rows_loaded")) and status in ("success", "partial")
    # a file still recorded from before was not read again, so its rows are only in the backup
    loaded = loaded and not result.get("skipped")
    # A file read with no rows takes its previous rows with it only when that was asked for
    rowless = set() if allow_empty_replace else set(result.get("empty_files") or [])
    compare = status == "partial" or bool(rowless)
    missing: list[str] | None = None
    if emptied or loaded:
        conn = _connect(duckdb_path, source_name, f"{label}-backup-cleanup")
        try:
            if compare:
                missing = _files_not_loaded_again(
                    conn, target_schema, source_name, state.backup_name
                )
                if status == "success" and missing is not None:
                    # a deleted or renamed file is no longer there to have lost its rows
                    missing = [name for name in missing if name in rowless]
            if emptied or not compare or missing == []:
                conn.execute(
                    f"DROP TABLE IF EXISTS "
                    f"{quote_identifier(target_schema)}.{quote_identifier(state.backup_name)}"
                )
                if not emptied:
                    return None
                # after the loader's "No data loaded" line, say that this one was asked for
                console.print("  Empty result applied: the files were read and have no rows")
                kept = {k: v for k, v in result.items() if k not in ("error", "files_read_empty")}
                return {**kept, "status": "success"}
        finally:
            conn.close()

    restored = _restore_quietly(
        duckdb_path, source_name, target_schema, state, f"{label}-partial-refresh-restore"
    )
    error = _incomplete_refresh_error(
        source_name, target_schema, state.backup_name, result, missing, restored
    )
    console.print(f"  [red]{escape(error.splitlines()[0])}[/red]", soft_wrap=True)
    kind: dict[str, Any] = {}
    if restored and _emptied_files(result):
        # as for the other empty-replace refusals: the data is unchanged, not stale
        from dango.ingestion.dlt_runner import EMPTY_REPLACE_PROTECTION_ERROR_TYPE

        kind = {"error_type": EMPTY_REPLACE_PROTECTION_ERROR_TYPE}
    return {
        **kind,
        "status": "failed",
        "source": source_name,
        "error": error,
        "failed_files": result.get("failed_files") or [],
        "rows_loaded": 0,
        "uses_replace_mode": True,
    }
