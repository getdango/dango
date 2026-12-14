"""dango/ingestion/refresh_outcome.py

Whether a csv / local_files full refresh's new table replaces the live one, and the swap itself.

The files were loaded into a build table (``file_refresh``). One transaction then decides and, if
the answer is yes, swaps: drop the live table, rename the build table to the live name, replace the
source's file records with the build's, and create the user's indexes on it again. A no (or a swap
that fails) rolls back, so the live table and its records are exactly as before, and the caller
drops the build table.

When the live table has rows, the new table replaces it only after a success with rows (and, unless
``--allow-empty-replace`` is set, no file with no rows now that the live table has rows from), a
``partial`` load that has rows again for every file the live table has rows from, or an empty result
that ``--allow-empty-replace`` asked for and whose files were all read and had no rows. When the
live table has no rows (or is missing), a ``success`` or ``partial`` load replaces it. Level 1
module; local code, runs on Windows, macOS and Linux.
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable
from pathlib import Path
from typing import Any

import duckdb
from rich.console import Console
from rich.markup import escape

from dango.ingestion import file_refresh
from dango.ingestion.file_refresh import FileRefresh, table_exists
from dango.ingestion.interrupts import reraise_if_interrupt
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
    previous_rows: int, result: dict[str, Any], allow_empty_replace: bool
) -> str:
    """What to say for an empty result that was not applied, with the command that applies it."""
    source_name = result["source"]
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
    conn: duckdb.DuckDBPyConnection, refresh: FileRefresh
) -> list[str] | None:
    """Files with rows in the live table and none in the build table (None: cannot be told)."""
    try:
        rows = conn.execute(
            "SELECT _dango_filename FROM query_table(?) "
            "EXCEPT SELECT _dango_filename FROM query_table(?) ORDER BY 1",
            [refresh.qualified(refresh.source_name), refresh.qualified(refresh.build_name)],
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
    source_name: str, result: dict[str, Any], missing: list[str] | None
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
    cause, anyway, why = "", "", ""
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
    if emptied:
        pass  # what happened already names them
    elif missing:
        why = f" The new table had no rows previously loaded from {_listed(missing)}."
    elif result.get("status") == "partial":
        why = " The new table could not be shown to cover the previous one."
    return (
        f"Full refresh of '{source_name}' was not applied and the previous data was not changed: "
        f"{what}{why} Fix the file(s) and run {again} again. A file you remove from the folder "
        f"takes its rows with it.{anyway}{cause}"
    )


def _refusal(
    source_name: str, error: str, result: dict[str, Any], protects_rows: bool
) -> dict[str, Any]:
    """The failed result of a refresh whose new table was not swapped in."""
    kind: dict[str, Any] = {}
    if protects_rows:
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


def _decide(
    conn: duckdb.DuckDBPyConnection,
    refresh: FileRefresh,
    result: dict[str, Any],
    allow_empty_replace: bool,
) -> tuple[bool, dict[str, Any] | None]:
    """(swap?, the result to return instead of *result*, or None to keep it).

    The same rules as before the build table existed, with the live table in the place of the
    backup it used to be renamed to.
    """
    source_name, status = refresh.source_name, result.get("status")
    built = table_exists(conn, refresh.target_schema, refresh.build_name)
    if not refresh.previous_rows:
        # nothing to protect: whatever a load that ran replaces it
        return built and status in ("success", "partial"), None
    if is_unwanted_empty_result(result, allow_empty_replace):
        error = empty_result_error(refresh.previous_rows, result, allow_empty_replace)
        console.print(f"  [red]❌ {error}[/red]")
        return False, _refusal(source_name, error, result, protects_rows=True)
    emptied = allow_empty_replace and bool(result.get("files_read_empty"))
    loaded = bool(result.get("rows_loaded")) and status in ("success", "partial")
    # a file still recorded from before was not read again, so its rows are only in the live table
    loaded = loaded and not result.get("skipped")
    # A file read with no rows takes its previous rows with it only when that was asked for
    rowless = set() if allow_empty_replace else set(result.get("empty_files") or [])
    compare = status == "partial" or bool(rowless)
    missing: list[str] | None = None
    if built and (emptied or loaded):
        if compare:
            missing = _files_not_loaded_again(conn, refresh)
            if status == "success" and missing is not None:
                # a deleted or renamed file is no longer there to have lost its rows
                missing = [name for name in missing if name in rowless]
        if emptied or not compare or missing == []:
            if not emptied:
                return True, None
            # after the loader's "No data loaded" line, say that this one was asked for
            console.print("  Empty result applied: the files were read and have no rows")
            kept = {k: v for k, v in result.items() if k not in ("error", "files_read_empty")}
            return True, {**kept, "status": "success"}
    error = _incomplete_refresh_error(source_name, result, missing)
    console.print(f"  [red]{escape(error.splitlines()[0])}[/red]", soft_wrap=True)
    return False, _refusal(source_name, error, result, protects_rows=bool(_emptied_files(result)))


def _swap(conn: duckdb.DuckDBPyConnection, refresh: FileRefresh) -> list[str]:
    """The swap statements (inside the caller's transaction); returns the indexes created again.

    The user's indexes on the live table are read first and created again on the new table: a
    UNIQUE one the new rows break makes the whole swap fail.
    """
    indexes = conn.execute(
        "SELECT index_name, sql FROM duckdb_indexes() WHERE lower(schema_name) = lower(?) "
        "AND lower(table_name) = lower(?) ORDER BY index_name",
        [refresh.target_schema, refresh.source_name],
    ).fetchall()
    if table_exists(conn, refresh.target_schema, refresh.source_name):
        conn.execute(f"DROP TABLE {refresh.qualified(refresh.source_name)}")
    conn.execute(
        f"ALTER TABLE {refresh.qualified(refresh.build_name)} "
        f"RENAME TO {quote_identifier(refresh.source_name)}"
    )
    conn.execute("DELETE FROM _dango_file_metadata WHERE source_name = ?", [refresh.source_name])
    conn.execute(
        "UPDATE _dango_file_metadata SET source_name = ? WHERE source_name = ?",
        [refresh.source_name, refresh.build_name],
    )
    created = []
    for name, sql in indexes:
        if sql:
            refresh.failing_index = str(name)
            conn.execute(sql)
            created.append(str(name))
    refresh.failing_index = ""
    return created


def _swap_refused_reason(
    conn: duckdb.DuckDBPyConnection, refresh: FileRefresh, exc: Exception
) -> str:
    """Why the swap failed (after its rollback), and how to clear what blocks it.

    Another table's foreign key to the live table blocks the drop; a UNIQUE index the new rows
    break blocks creating it again, and so does an index on a column the new files no longer
    have. Otherwise only the type of DuckDB's error is named (its text can quote row values).
    """
    schema, name = refresh.target_schema, refresh.source_name

    def _named(table: str) -> str:
        return f"{quote_identifier(schema)}.{quote_identifier(table)}"

    try:
        referring = conn.execute(
            "SELECT DISTINCT table_name FROM duckdb_constraints() "
            "WHERE constraint_type = 'FOREIGN KEY' AND lower(schema_name) = lower(?) "
            "AND lower(referenced_table) = lower(?) AND lower(table_name) <> lower(?) ORDER BY 1",
            [schema, name, name],  # a key onto itself does not block, and must not be dropped
        ).fetchall()
    except Exception as lookup_error:
        reraise_if_interrupt(lookup_error)
        referring = []
    try:
        other = conn.execute(
            "SELECT table_type FROM information_schema.tables WHERE lower(table_schema) = "
            "lower(?) AND lower(table_name) = lower(?) AND table_type <> 'BASE TABLE'",
            [schema, name],
        ).fetchall()
    except Exception as lookup_error:
        reraise_if_interrupt(lookup_error)
        other = []
    steps = []
    for (table,) in referring:
        copy = f"{table}_without_key"
        steps.append(
            f"{schema}.{table} has a foreign key to it, which DuckDB cannot remove on its "
            f"own. To keep its rows, run CREATE TABLE {_named(copy)} AS FROM {_named(table)}; "
            f"only once that copy is made, DROP TABLE {_named(table)}; then ALTER TABLE "
            f"{_named(copy)} RENAME TO {quote_identifier(table)}."
        )
    if other:
        kind = str(other[0][0]).lower()
        how = (
            f"A {kind} named {schema}.{name} is in the way: the refresh replaces a table, and "
            f"this is not one. Nothing was changed. Put the original table back, or, after "
            f"checking that nothing needs the {kind}, drop it yourself "
            f"(DROP VIEW {_named(name)} for a view) in a DuckDB client on "
            f"data/warehouse.duckdb, then run the refresh again. Dango never drops it for you."
        )
    elif steps:
        how = (
            "Use a DuckDB client, or the duckdb Python package installed with Dango, on "
            "data/warehouse.duckdb. " + " ".join(steps) + " Then run the refresh again."
        )
    # DuckDB's own text is never shown: it can quote values from the new rows (an index on an
    # expression, a duplicate key), so only the error type is named.
    elif refresh.failing_index and isinstance(exc, duckdb.ConstraintException):
        how = (
            f"The new rows break the unique index {refresh.failing_index} on it "
            f"(DuckDB {type(exc).__name__}). Fix the file(s), or drop the index with DROP INDEX "
            f"{_named(refresh.failing_index)}, then run the refresh again."
        )
    elif refresh.failing_index:
        how = (
            f"The index {refresh.failing_index} on it could not be created again on the new "
            f"table (DuckDB {type(exc).__name__}). Fix the file(s), or drop the index "
            f"with DROP INDEX {_named(refresh.failing_index)}, then run the refresh again."
        )
    else:
        how = f"DuckDB reported an error ({type(exc).__name__}) while swapping in the new table."
    return (
        f"Source '{name}' was not fully refreshed: the new table could not replace "
        f"{schema}.{name}, so the previous data was not changed. {how}"
    )


def settle_full_refresh(
    refresh: FileRefresh,
    result: dict[str, Any],
    *,
    duckdb_path: Path,
    label: str,
    allow_empty_replace: bool,
    guard: Callable[..., dict[str, Any] | None] | None = None,
) -> tuple[bool, dict[str, Any] | None]:
    """Decide and, when the new table replaces the live one, swap it in (one transaction).

    Returns (swapped, the result to return instead of *result* or None to keep it). When not
    swapped, nothing changed and the caller drops the build table. ``guard(conn=...)`` is asked
    again inside the transaction (no table another source shares is dropped), then
    ``file_refresh.foreign_table_refusal()`` (no table the file loader did not make is dropped).
    """
    conn = file_refresh._connect(duckdb_path, refresh.source_name, f"{label}-full-refresh-swap")
    try:
        conn.execute("BEGIN TRANSACTION")
        try:
            blocked = guard(conn=conn) if guard is not None else None
            if blocked is None:
                # the live table may have been made while the files loaded
                blocked = file_refresh.foreign_table_refusal(conn, refresh)
            if blocked is not None:
                conn.execute("ROLLBACK")
                return False, blocked
            swap, replacement = _decide(conn, refresh, result, allow_empty_replace)
            if not swap:
                conn.execute("ROLLBACK")
                return False, replacement
            try:
                created = _swap(conn, refresh)
            except duckdb.Error as exc:
                reraise_if_interrupt(exc)
                conn.execute("ROLLBACK")
                reason = _swap_refused_reason(conn, refresh, exc)
                console.print(f"  [red]{escape(reason)}[/red]", soft_wrap=True)
                return False, _refusal(refresh.source_name, reason, result, protects_rows=False)
            refresh.swapping = True
            conn.execute("COMMIT")
        except BaseException:
            with contextlib.suppress(Exception):
                conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()
    shown = f" (indexes kept: {', '.join(created)})" if created else ""
    console.print(f"  Full refresh: new table swapped in{escape(shown)}")
    return True, replacement
