"""dango/ingestion/file_refresh.py

The write window of a csv / local_files sync: the dbt lock it holds, and for a full refresh the
backup of the table and file metadata that is put back when the refresh does not finish.

``dlt_runner`` runs one window per ``--full-refresh``. The live table is renamed to
``<name>_pre_refresh_backup`` and the source's ``_dango_file_metadata`` rows are cleared, so the
files load as new. A successful load drops the backup; an exception, an interrupt (Ctrl+C or
SIGTERM), an empty result, or failed files whose absence leaves the new table without a file the
previous one had, restores it. A backup this run did not make is never dropped: the refresh is
refused while one has the name. Level 1 module; local code, runs on Windows, macOS and Linux.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import duckdb
from rich.console import Console
from rich.markup import escape

from dango.exceptions import DbtLockError
from dango.ingestion.interrupts import is_interrupt, reraise_if_interrupt
from dango.utils.dbt_lock import DbtLock
from dango.utils.refresh_backup import REFRESH_BACKUP_SUFFIX, refresh_backup_table_name
from dango.validation import quote_identifier

console = Console()
logger = logging.getLogger(__name__)

_METADATA_INSERT = (
    "INSERT INTO _dango_file_metadata "
    "(source_name, file_path, file_size, file_mtime, "
    "rows_loaded, status, loaded_at, error_message) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
)


@dataclass
class RefreshState:
    """What a full refresh has changed so far (filled in step by step, so an interrupt at any
    point still knows what to put back).

    ``metadata_backup`` stays ``None`` until the source's file metadata rows have been read; the
    rows are only deleted after that, so ``None`` means they were never touched.
    """

    has_backup: bool = False
    metadata_backup: list[tuple] | None = None
    previous_rows: int | None = None


def _describe_holder(lock_info: dict[str, Any] | None) -> str:
    """Plain ASCII description of whoever holds the lock (PID and operation, if known)."""

    def clean(value: object) -> str:
        """Printable ASCII, at most 60 characters."""
        return re.sub(r"[^\x20-\x7e]", "?", str(value))[:60]

    parts = []
    if lock_info and lock_info.get("pid") is not None:
        parts.append(f"PID {clean(lock_info['pid'])}")
    if lock_info and lock_info.get("operation"):
        parts.append(clean(lock_info["operation"]))
    return ", ".join(parts) or "holder unknown"


def _acquire_noting_the_wait(lock: DbtLock, max_lock_wait: float) -> None:
    """Take *lock*; when it is busy, say so once and wait up to *max_lock_wait* seconds.

    Raises ``DbtLockError`` when the lock stays busy (at once for a wait of 0).
    """
    try:
        lock.acquire(timeout=0)
        return
    except DbtLockError as busy:
        if max_lock_wait <= 0:
            raise
        holder = escape(_describe_holder(busy.lock_info))
    console.print(
        f"  [dim]Waiting for another sync or dbt run to finish ({holder}); "
        f"up to {int(max_lock_wait)}s...[/dim]"
    )
    lock.acquire(timeout=max_lock_wait)


def run_in_write_window(
    project_root: Path,
    source_name: str,
    max_lock_wait: float,
    work: Callable[[], dict[str, Any]],
) -> dict[str, Any]:
    """Run *work* (everything that reads or writes the warehouse) while holding the dbt lock.

    Same lock and operation name as the dlt path, so a dbt run and a file sync never write at the
    same time. It is released on every exit: success, failure, interrupt and ``SystemExit``, and
    only after *work* has finished its own restore. When the lock stays busy for *max_lock_wait*
    seconds nothing is touched and a failed result comes back; an interrupt while waiting comes
    back as the ``interrupted`` result.
    """
    lock = DbtLock(project_root, source="sync", operation=f"load:{source_name}")
    try:
        _acquire_noting_the_wait(lock, max_lock_wait)
    except DbtLockError:
        message = (
            f"Another sync or a dbt run is using the warehouse, so '{source_name}' was not "
            "synced and nothing was changed. Try again when it has finished."
        )
        console.print(f"  [red]❌ {message}[/red]")
        return {
            "status": "failed",
            "source": source_name,
            "error": message,
            "rows_loaded": 0,
            "uses_replace_mode": True,
        }
    except KeyboardInterrupt:
        console.print("\n  [yellow]Sync interrupted while waiting; nothing was changed[/yellow]")
        return {
            "status": "interrupted",
            "source": source_name,
            "rows_loaded": 0,
            "uses_replace_mode": True,
        }
    try:
        return work()
    finally:
        lock.release()


def _connect(duckdb_path: Path, source_name: str, operation: str) -> duckdb.DuckDBPyConnection:
    # Lazy import: dlt_runner imports this module at its own top level
    from dango.ingestion.dlt_runner import _connect_with_lock_retry

    return _connect_with_lock_retry(duckdb_path, source_name, operation)


def _existing_backup_reason(
    conn: duckdb.DuckDBPyConnection, source_name: str, target_schema: str
) -> str | None:
    """Why a full refresh must not use the backup name (None: nothing has it).

    Whatever has the name was not made by this run. It may be the only copy of the data an earlier
    refresh moved there, or a table of the user's own, so it is neither dropped nor renamed here.
    """
    backup_name = refresh_backup_table_name(source_name)
    matches = conn.execute(
        "SELECT table_type FROM information_schema.tables "
        "WHERE lower(table_schema) = lower(?) AND lower(table_name) = lower(?)",
        [target_schema, backup_name],
    ).fetchall()
    # DuckDB names are not case-sensitive, so there is at most one match
    for (table_type,) in matches:
        kind = "VIEW" if table_type == "VIEW" else "TABLE"
        backup = f"{quote_identifier(target_schema)}.{quote_identifier(backup_name)}"
        # Keeps the suffix, so the saved copy stays out of models, monitors and the catalog
        saved = quote_identifier(f"{source_name}_saved{REFRESH_BACKUP_SUFFIX}")
        return (
            f"Source '{source_name}' was not fully refreshed: {target_schema}.{backup_name} "
            "already exists. A full refresh that was stopped, or could not restore, leaves the "
            "previous data there, so it may be the only copy and is not replaced. No data was "
            "dropped or loaded. Check what it holds, then with a DuckDB client, or the duckdb "
            "Python package installed with Dango, run one statement on data/warehouse.duckdb: "
            f"to keep it, ALTER {kind} {backup} RENAME TO {saved} (use another name ending in "
            f"{REFRESH_BACKUP_SUFFIX} if that one is taken); to delete it, DROP {kind} {backup}; "
            "then run the refresh again."
        )
    return None


def _live_row_count(
    conn: duckdb.DuckDBPyConnection, source_name: str, target_schema: str
) -> int | None:
    """Rows in the live table, counted on the connection that would drop it (None: no table)."""
    matches = conn.execute(
        "SELECT 1 FROM information_schema.tables WHERE lower(table_schema) = lower(?) "
        "AND lower(table_name) = lower(?) AND table_type = 'BASE TABLE'",
        [target_schema, source_name],
    ).fetchall()
    for _ in matches:
        live = f"{quote_identifier(target_schema)}.{quote_identifier(source_name)}"
        return int(conn.execute("SELECT COUNT(*) FROM query_table(?)", [live]).fetchall()[0][0])
    return None


def begin_full_refresh(
    state: RefreshState,
    *,
    duckdb_path: Path,
    source_name: str,
    target_schema: str,
    label: str,
    pre_refresh_rows: int | None,
    allow_empty_replace: bool,
    rich_err: Callable[[Exception], str],
    guard: Callable[..., dict[str, Any] | None] | None = None,
) -> dict[str, Any] | None:
    """Back up (or drop) the existing table and clear the source's file metadata.

    ``guard(conn=...)`` is asked first, on the connection that would do it, so nothing can change
    the warehouse in between; the result it returns is handed back and nothing is touched. A failed
    result also comes back, with nothing touched, when the table needs a backup and something
    already has the backup name.

    ``pre_refresh_rows=None`` means the earlier read found no table or could not be made, so the
    table is looked at again here; a failure of that look raises with nothing touched.

    Sets ``state.has_backup`` before the rename and ``state.metadata_backup`` before the rows are
    deleted, so :func:`finish_aborted_refresh` can undo whatever was done.
    """
    live = f"{quote_identifier(target_schema)}.{quote_identifier(source_name)}"
    conn = _connect(duckdb_path, source_name, f"{label}-full-refresh-drop")
    # The checks stay outside the handler below: a failed check must not be passed over
    blocked: dict[str, Any] | None = None
    try:
        if guard is not None:
            blocked = guard(conn=conn)
        if blocked is None and pre_refresh_rows is None and not allow_empty_replace:
            pre_refresh_rows = _live_row_count(conn, source_name, target_schema)
        state.previous_rows = pre_refresh_rows
        keeps_backup = (
            pre_refresh_rows is not None and pre_refresh_rows > 0 and not allow_empty_replace
        )
        if blocked is None and keeps_backup:
            reason = _existing_backup_reason(conn, source_name, target_schema)
            if reason is not None:
                console.print(f"  [red]{escape(reason)}[/red]", soft_wrap=True)
                blocked = {
                    "status": "failed",
                    "source": source_name,
                    "error": reason,
                    "rows_loaded": 0,
                    "uses_replace_mode": True,
                }
    except BaseException:
        conn.close()
        raise
    if blocked is not None:
        conn.close()
        return blocked
    try:
        if keeps_backup:
            backup_name = refresh_backup_table_name(source_name)
            # Rename to backup instead of dropping; restored if the load does not finish.
            # Nothing else has the name (checked above), so a restore only puts back this table
            state.has_backup = True
            try:
                conn.execute(f"ALTER TABLE {live} RENAME TO {quote_identifier(backup_name)}")
                console.print("  🔄 Full refresh: existing data backed up")
            except duckdb.CatalogException:
                # Table does not exist — nothing to protect
                state.has_backup = False
                console.print("  🔄 Full refresh: no existing table")
        else:
            # No data to protect — drop normally
            conn.execute(f"DROP TABLE IF EXISTS {live}")
            console.print("  🔄 Full refresh: dropped existing table")

        # Backup metadata rows before deleting (restored when the refresh does not finish)
        if state.has_backup:
            state.metadata_backup = conn.execute(
                "SELECT * FROM _dango_file_metadata WHERE source_name = ?",
                [source_name],
            ).fetchall()

        # Clear metadata so files are treated as new
        conn.execute("DELETE FROM _dango_file_metadata WHERE source_name = ?", [source_name])
        console.print("  🔄 Full refresh: cleared file metadata")
    except Exception as exc:
        reraise_if_interrupt(exc)
        console.print(f"  ⚠️  Could not drop table/metadata: {rich_err(exc)}")
    finally:
        conn.close()
    return None


def restore_refresh_backup(
    duckdb_path: Path,
    source_name: str,
    target_schema: str,
    metadata_backup: list[tuple] | None,
    operation: str,
) -> bool:
    """Put the backed-up table and file metadata back; any partial live table is dropped.

    One transaction: either the previous table and metadata are back, or nothing changed. With
    ``metadata_backup=None`` the metadata rows are not touched. Returns
    True when the live table holds the previous data afterwards (also when no backup table exists,
    because then nothing was moved), False when no restore was possible. Errors propagate.
    """
    backup_name = refresh_backup_table_name(source_name)
    conn = _connect(duckdb_path, source_name, operation)
    try:
        backup_found = conn.execute(
            "SELECT 1 FROM information_schema.tables WHERE table_schema = ? AND table_name = ?",
            [target_schema, backup_name],
        ).fetchall()
        if not backup_found:
            return True
        has_metadata_table = bool(
            conn.execute(
                "SELECT 1 FROM information_schema.tables "
                "WHERE table_schema = current_schema() AND table_name = '_dango_file_metadata'"
            ).fetchall()
        )
        conn.execute("BEGIN TRANSACTION")
        try:
            conn.execute(
                f"DROP TABLE IF EXISTS {quote_identifier(target_schema)}.{quote_identifier(source_name)}"
            )
            conn.execute(
                f"ALTER TABLE {quote_identifier(target_schema)}.{quote_identifier(backup_name)} "
                f"RENAME TO {quote_identifier(source_name)}"
            )
            # Whatever the unfinished load recorded is replaced by the previous rows
            # (never snapshotted: the rows were never deleted, so they are left as they are)
            if has_metadata_table and metadata_backup is not None:
                conn.execute(
                    "DELETE FROM _dango_file_metadata WHERE source_name = ?", [source_name]
                )
                if metadata_backup:
                    conn.executemany(_METADATA_INSERT, metadata_backup)
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        return True
    finally:
        conn.close()


def _restore_quietly(
    duckdb_path: Path,
    source_name: str,
    target_schema: str,
    state: RefreshState,
    operation: str,
) -> bool:
    """:func:`restore_refresh_backup` that never raises (so it cannot hide the original error)."""
    try:
        return restore_refresh_backup(
            duckdb_path, source_name, target_schema, state.metadata_backup, operation
        )
    except Exception as exc:
        # The type only: the message can carry paths or file names
        logger.warning(
            "file_refresh_restore_failed: source=%s error_type=%s", source_name, type(exc).__name__
        )
        console.print(
            f"  ⚠️  Could not restore the previous data automatically ({type(exc).__name__}); "
            f"it is kept in {target_schema}.{refresh_backup_table_name(source_name)}"
        )
        return False


def _files_not_loaded_again(
    conn: duckdb.DuckDBPyConnection, source_name: str, target_schema: str
) -> list[str] | None:
    """Files with rows in the backup and none in the new table (None: cannot be told)."""
    backup_name = refresh_backup_table_name(source_name)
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


def _incomplete_refresh_error(
    source_name: str,
    target_schema: str,
    failed: list[dict[str, str]],
    missing: list[str] | None,
    restored: bool,
) -> str:
    """What happened to a refresh that was not applied, and how to go on."""
    shown = "; ".join(f"{f['file']} ({f['reason']})" for f in failed[:5])
    if len(failed) > 5:
        shown += f"; and {len(failed) - 5} more"
    what = f"{len(failed)} file(s) failed to load: {shown}."
    again = f"`dango sync {source_name} --full-refresh`"
    if not restored:
        return (
            f"Full refresh of '{source_name}' did not finish: {what} The previous data could not "
            f"be put back. It is kept in {target_schema}.{refresh_backup_table_name(source_name)} "
            f"and was not deleted; {target_schema}.{source_name} holds only what loaded now. Fix "
            f"the file(s), then run {again}: it is refused while that table exists and says how "
            "to keep or delete it."
        )
    if missing:
        names = ", ".join(missing[:5]) + (", ..." if len(missing) > 5 else "")
        why = f"The new table had no rows previously loaded from {names}."
    else:
        why = "The new table could not be shown to cover the previous one."
    return (
        f"Full refresh of '{source_name}' was not applied and the previous data was restored: "
        f"{what} {why} Fix the file(s) and run {again} again. A file you remove from the folder "
        "takes its rows with it."
    )


def settle_refresh_backup(
    state: RefreshState,
    result: dict[str, Any],
    *,
    duckdb_path: Path,
    source_name: str,
    target_schema: str,
    label: str,
) -> dict[str, Any] | None:
    """Drop the backup of a refresh whose new table replaces it; otherwise put it back.

    It does after a success, or a ``partial`` load in which every file with rows in the backup has
    rows again. Returns ``None`` when *result* stands, else the failed result to return instead.
    """
    if not state.has_backup:
        return None
    status = result.get("status")
    missing: list[str] | None = None
    conn = _connect(duckdb_path, source_name, f"{label}-backup-cleanup")
    try:
        if status == "partial":
            missing = _files_not_loaded_again(conn, source_name, target_schema)
        if status == "success" or missing == []:
            backup_name = refresh_backup_table_name(source_name)
            conn.execute(
                f"DROP TABLE IF EXISTS "
                f"{quote_identifier(target_schema)}.{quote_identifier(backup_name)}"
            )
            return None
    finally:
        conn.close()

    restored = _restore_quietly(
        duckdb_path, source_name, target_schema, state, f"{label}-partial-refresh-restore"
    )
    failed = result.get("failed_files") or []
    error = _incomplete_refresh_error(source_name, target_schema, failed, missing, restored)
    console.print(f"  [red]{escape(error)}[/red]", soft_wrap=True)
    return {
        "status": "failed",
        "source": source_name,
        "error": error,
        "failed_files": failed,
        "rows_loaded": 0,
        "uses_replace_mode": True,
    }


def finish_aborted_refresh(
    exc: BaseException,
    state: RefreshState,
    *,
    duckdb_path: Path,
    source_name: str,
    target_schema: str,
    label: str,
) -> dict[str, Any] | None:
    """Undo a full refresh that ended by *exc* (any ``BaseException``), without hiding it.

    Restores the previous table and metadata when a backup was taken. Returns the ``interrupted``
    result when *exc* is an interrupt (Ctrl+C, SIGTERM, DuckDB's report of one); for any other
    exception returns ``None`` and the caller re-raises it.
    """
    restored = False
    if state.has_backup:
        restored = _restore_quietly(
            duckdb_path, source_name, target_schema, state, f"{label}-refresh-restore"
        )
    if not (isinstance(exc, KeyboardInterrupt) or is_interrupt(exc)):
        if restored:
            console.print("  [green]Full refresh did not finish: previous data restored[/green]")
        return None
    console.print("\n  [yellow]Sync interrupted[/yellow]")
    if restored:
        console.print("  [green]Previous data restored — run the same command again[/green]")
    elif not state.has_backup:
        console.print("  [green]Progress saved — resume with the same command[/green]")
    return {
        "status": "interrupted",
        "source": source_name,
        "rows_loaded": 0,
        "uses_replace_mode": True,
    }
