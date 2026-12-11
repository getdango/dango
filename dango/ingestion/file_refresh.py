"""dango/ingestion/file_refresh.py

The write window of a csv / local_files sync (the dbt lock it holds), and for a full refresh the
build table the files load into before ``refresh_outcome`` swaps it in.

A full refresh never moves or empties the live table while it loads. The files load into a build
table in the same schema, ``<name>_build_<8 hex>_pre_refresh_backup``, with their file records under
that name; the live table and its records change only in the one transaction that swaps the build
in (``refresh_outcome.settle_full_refresh``). A build that is not swapped in is dropped: after a
refused result, an exception or an interrupt. Each build name is written to
``.dango/state/refresh_builds/<name>.json`` before anything loads, so a build a hard kill left behind
is dropped by the next full refresh of the source, by that record and never by its name alone. The
suffix keeps a leftover out of staging models, monitors and the catalog until then. A table this
code did not make (an older ``<name>_pre_refresh_backup`` included) is never dropped or changed,
and neither is a live table the file loader did not make (no ``_dango_filename``): the refresh is
refused before the load and again inside the swap (``foreign_table_refusal()``).
Level 1 module; local code, runs on Windows, macOS and Linux.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import secrets
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import duckdb
from rich.console import Console
from rich.markup import escape

from dango.exceptions import DbtLockError
from dango.ingestion.file_records import FOREIGN_TABLE_ERROR_TYPE, foreign_table_error
from dango.ingestion.interrupts import is_interrupt, reraise_if_interrupt
from dango.utils.dbt_lock import DbtLock
from dango.utils.refresh_backup import REFRESH_BACKUP_SUFFIX
from dango.validation import quote_identifier

console = Console()
logger = logging.getLogger(__name__)


@dataclass
class FileRefresh:
    """One full refresh: where the new table is built and what the live table held before.

    ``previous_rows`` is ``None`` until it is known (no live table, or it could not be counted
    before the load; the swap counts again). ``swapping`` is set just before the swap commits, so
    an interrupt can tell which state it left. ``failing_index`` names the index being created
    again while the swap runs (for the message when the new rows break it).
    """

    source_name: str
    target_schema: str
    build_name: str
    previous_rows: int | None = None
    swapping: bool = False
    failing_index: str = ""

    def qualified(self, table: str) -> str:
        """*table* in the source's schema, both quoted for SQL."""
        return f"{quote_identifier(self.target_schema)}.{quote_identifier(table)}"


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
    only after *work* has dropped its own build table. When the lock stays busy for
    *max_lock_wait* seconds nothing is touched and a failed result comes back; an interrupt while
    waiting comes back as the ``interrupted`` result.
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


def interrupted_result(source_name: str) -> dict[str, Any]:
    """The result of a csv / local_files sync stopped by Ctrl+C or SIGTERM (the CLI exits 130)."""
    return {
        "status": "interrupted",
        "source": source_name,
        "rows_loaded": 0,
        "uses_replace_mode": True,
    }


def table_exists(conn: duckdb.DuckDBPyConnection, schema: str, table: str) -> bool:
    """True when a base table *schema.table* exists, in any letter case (DuckDB ignores case)."""
    rows = conn.execute(
        "SELECT 1 FROM information_schema.tables WHERE lower(table_schema) = lower(?) "
        "AND lower(table_name) = lower(?) AND table_type = 'BASE TABLE'",
        [schema, table],
    ).fetchall()
    return bool(rows)


def live_row_count(conn: duckdb.DuckDBPyConnection, refresh: FileRefresh) -> int | None:
    """Rows in the live table (None: there is no live table)."""
    if not table_exists(conn, refresh.target_schema, refresh.source_name):
        return None
    live = refresh.qualified(refresh.source_name)
    return int(conn.execute("SELECT COUNT(*) FROM query_table(?)", [live]).fetchall()[0][0])


def foreign_table_refusal(
    conn: duckdb.DuckDBPyConnection, refresh: FileRefresh
) -> dict[str, Any] | None:
    """The failed result when the live table is not the file loader's (it is never replaced)."""
    error = foreign_table_error(
        conn, refresh.source_name, refresh.target_schema, refresh.source_name
    )
    if error is None:
        return None
    console.print(f"  [red]❌ {escape(error)}[/red]", soft_wrap=True)
    return {
        "status": "failed",
        "source": refresh.source_name,
        "error": error,
        "error_type": FOREIGN_TABLE_ERROR_TYPE,
        "rows_loaded": 0,
        "uses_replace_mode": True,
    }


# --- Build ownership record -------------------------------------------------------------------


def _build_pattern(source_name: str) -> re.Pattern[str]:
    return re.compile(re.escape(f"{source_name}_build_") + "[0-9a-f]{8}" + REFRESH_BACKUP_SUFFIX)


def _record_path(project_root: Path, source_name: str) -> Path:
    return project_root / ".dango" / "state" / "refresh_builds" / f"{source_name}.json"


def recorded_builds(project_root: Path, source_name: str) -> list[str]:
    """Build tables this project made for *source_name* and has not dropped yet.

    Only names of the build form are returned, so an edited or damaged record can never point at
    another table. An unreadable record counts as empty (nothing is dropped).
    """
    path = _record_path(project_root, source_name)
    try:
        names = json.loads(path.read_text(encoding="utf-8")).get("builds", [])
    except FileNotFoundError:
        return []
    except (OSError, ValueError, AttributeError) as exc:
        logger.warning("refresh_build_record_unreadable: source=%s error=%s", source_name, exc)
        return []
    pattern = _build_pattern(source_name)
    return [n for n in names if isinstance(n, str) and pattern.fullmatch(n)]


def _write_record(project_root: Path, source_name: str, names: list[str]) -> None:
    """Replace the record with *names* in one step (no record at all when there are none)."""
    path = _record_path(project_root, source_name)
    if not names:
        with contextlib.suppress(FileNotFoundError):
            path.unlink()
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{source_name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump({"builds": names}, handle)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def forget_build(project_root: Path, source_name: str, build_name: str) -> None:
    """Take *build_name* off the record (best effort: a stale entry only names a missing table)."""
    try:
        names = recorded_builds(project_root, source_name)
        _write_record(project_root, source_name, [n for n in names if n != build_name])
    except OSError as exc:
        logger.warning("refresh_build_record_not_updated: source=%s error=%s", source_name, exc)


def _drop_build_tables(
    conn: duckdb.DuckDBPyConnection, target_schema: str, names: list[str]
) -> list[str]:
    """Drop the build tables *names* and their file records; return the ones that could not be."""
    kept = []
    has_records = table_exists(conn, "main", "_dango_file_metadata")
    for name in names:
        try:
            conn.execute("BEGIN TRANSACTION")
            conn.execute(
                f"DROP TABLE IF EXISTS {quote_identifier(target_schema)}.{quote_identifier(name)}"
            )
            if has_records:
                conn.execute("DELETE FROM _dango_file_metadata WHERE source_name = ?", [name])
            conn.execute("COMMIT")
        except Exception as exc:
            reraise_if_interrupt(exc)
            with contextlib.suppress(Exception):
                conn.execute("ROLLBACK")
            logger.warning("refresh_build_not_dropped: table=%s error=%s", name, type(exc).__name__)
            kept.append(name)
    return kept


def _note_old_backups(
    conn: duckdb.DuckDBPyConnection, refresh: FileRefresh, recorded: list[str]
) -> None:
    """One line per older backup table in the schema: it stays, and how to delete it."""
    rows = conn.execute(
        "SELECT table_name, table_type FROM information_schema.tables "
        "WHERE lower(table_schema) = lower(?) AND lower(table_name) LIKE ? ESCAPE '\\' "
        "ORDER BY 1",
        [refresh.target_schema, "%" + REFRESH_BACKUP_SUFFIX.replace("_", "\\_")],
    ).fetchall()
    for name, table_type in rows:
        if name in recorded or name == refresh.build_name:
            continue
        kind = "VIEW" if table_type == "VIEW" else "TABLE"
        console.print(
            f"  Note: {escape(refresh.target_schema)}.{escape(name)} is left from an earlier "
            "full refresh. It is not used or changed. If you no longer need it, delete it with "
            f"DROP {kind} {escape(refresh.qualified(name))} on data/warehouse.duckdb.",
            soft_wrap=True,
        )


def begin_full_refresh(
    *,
    project_root: Path,
    duckdb_path: Path,
    source_name: str,
    target_schema: str,
    label: str,
    pre_refresh_rows: int | None,
    guard: Callable[..., dict[str, Any] | None] | None = None,
) -> FileRefresh | dict[str, Any]:
    """Get ready to build: returns the ``FileRefresh``, or the failed result of a refusal.

    ``guard(conn=...)`` is asked first, then ``foreign_table_refusal()``; a result either returns
    is handed back and nothing is touched. ``pre_refresh_rows=None`` (no table, or the earlier count failed) is counted again
    here; a failure of that count, or of any other check, raises with nothing touched. Then the
    builds an earlier run left (only those on the record) are dropped, and the new build's name is
    recorded before anything loads. The live table is not touched here.
    """
    refresh = FileRefresh(
        source_name,
        target_schema,
        f"{source_name}_build_{secrets.token_hex(4)}{REFRESH_BACKUP_SUFFIX}",
        previous_rows=pre_refresh_rows,
    )
    # "drop": the builds an earlier run left behind are dropped on this connection
    conn = _connect(duckdb_path, source_name, f"{label}-full-refresh-drop")
    try:
        blocked = guard(conn=conn) if guard is not None else None
        if blocked is None:
            blocked = foreign_table_refusal(conn, refresh)
        if blocked is not None:
            return blocked
        if refresh.previous_rows is None:
            refresh.previous_rows = live_row_count(conn, refresh)
        recorded = recorded_builds(project_root, source_name)
        _note_old_backups(conn, refresh, recorded)
        kept = _drop_build_tables(conn, target_schema, recorded) if recorded else []
        _write_record(project_root, source_name, [*kept, refresh.build_name])
    finally:
        conn.close()
    console.print("  Full refresh: loading the files into a new table")
    return refresh


def drop_build(refresh: FileRefresh, *, project_root: Path, duckdb_path: Path, label: str) -> bool:
    """Drop this refresh's build table and its file records; never raises.

    True when it is gone (also when it was never made). When it stays, the next full refresh of
    the source drops it (it stays on the record).
    """
    try:
        conn = _connect(duckdb_path, refresh.source_name, f"{label}-full-refresh-drop-build")
        try:
            kept = _drop_build_tables(conn, refresh.target_schema, [refresh.build_name])
        finally:
            conn.close()
    except Exception as exc:
        # The type only: the message can carry paths or file names
        logger.warning(
            "refresh_build_not_dropped: source=%s error_type=%s",
            refresh.source_name,
            type(exc).__name__,
        )
        kept = [refresh.build_name]
    if kept:
        console.print(
            f"  Warning: the unused new table {refresh.target_schema}.{refresh.build_name} could not "
            "be removed; the next full refresh of this source removes it"
        )
        return False
    forget_build(project_root, refresh.source_name, refresh.build_name)
    return True


def _build_remains(refresh: FileRefresh, duckdb_path: Path, label: str) -> bool | None:
    """Whether the build table still exists (None: the warehouse could not be read)."""
    try:
        conn = _connect(duckdb_path, refresh.source_name, f"{label}-full-refresh-check")
        try:
            return table_exists(conn, refresh.target_schema, refresh.build_name)
        finally:
            conn.close()
    except Exception as exc:
        reraise_if_interrupt(exc)
        return None


def finish_aborted_refresh(
    exc: BaseException,
    refresh: FileRefresh | None,
    *,
    project_root: Path,
    duckdb_path: Path,
    source_name: str,
    label: str,
) -> dict[str, Any] | None:
    """End a sync that stopped with *exc* (any ``BaseException``), without hiding it.

    For a full refresh, the build is dropped unless the swap had already committed (then the new
    data is in place; only an interrupt during the swap can end here that way). Returns the
    ``interrupted`` result when *exc* is an interrupt (Ctrl+C, SIGTERM, DuckDB's report of one);
    for any other exception returns ``None`` and the caller re-raises it.
    """
    applied: bool | None = False
    if refresh is not None:
        # The build table exists only until the swap commits
        remains = _build_remains(refresh, duckdb_path, label) if refresh.swapping else True
        applied = None if remains is None else not remains
        if applied:
            forget_build(project_root, source_name, refresh.build_name)
        else:
            drop_build(refresh, project_root=project_root, duckdb_path=duckdb_path, label=label)
    interrupted = isinstance(exc, KeyboardInterrupt) or is_interrupt(exc)
    if applied is None:
        console.print(
            "  Warning: the full refresh stopped while the new table was being swapped in, and the "
            "warehouse could not be checked: the table holds either the previous data or the "
            "new data, never a mix"
        )
    elif refresh is not None and not applied and not interrupted:
        console.print(
            "  [green]Full refresh did not finish: the previous data was not changed[/green]"
        )
    if not interrupted:
        return None
    console.print("\n  [yellow]Sync interrupted[/yellow]")
    if applied:
        console.print("  [green]The full refresh had already been applied[/green]")
    elif applied is None:
        pass  # said above
    elif refresh is not None:
        console.print(
            "  [green]The previous data was not changed. Run the same command again[/green]"
        )
    else:
        console.print("  [green]Progress saved — resume with the same command[/green]")
    return interrupted_result(source_name)
