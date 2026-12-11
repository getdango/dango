"""dango/ingestion/file_records.py

Whether a csv / local_files source's file records agree with the rows of its raw table, and who may
delete rows by file name (the upload page; the loader deletes by file key).

Each row of ``raw_<name>.<name>`` carries only its file's name (``_dango_filename``), and each file
the loader loaded has a record in ``_dango_file_metadata`` (path, ``rows_loaded``, status). A record
whose status is not ``deleted`` is *live*: it says its file's rows are in the table. Every version
since 0.0.1 records ``rows_loaded`` as the number of rows it inserted for the file and never records
a file read with no rows.

- ``refusal_before_sync()``: at the start of a plain sync, per file name, the rows in the table must
  equal the sum of ``rows_loaded`` of the live records of that name, and no live record may exist
  while the table is missing. Otherwise the sync is refused before anything is written (rows deleted
  or added outside a sync, a table dropped by hand, an earlier version's lost delete), naming the
  file names and ``--full-refresh``, which loads every file again. With no file of the source left,
  ``--allow-empty-replace`` empties the table instead (``empty_table()``). Not checked: a table
  without ``_dango_filename`` (not the loader's: its schema check names it), and a name this run
  deletes whose one live record is on the delete list while no file of that name is left (1.0.14
  deleted the rows and marked the record in two statements: the run deletes and retires it anyway).
- ``refusal_before_sync(by_key=True)``: the same per file key (``_dango_file_path`` against the one
  live record of each ``file_key``, see ``file_keys.py``), once the keys are filled. The loader finds,
  reloads and deletes rows by key.
- ``may_delete_rows()``: the upload page's rule for deleting rows by file name: only when every live
  record of that name is one of the records the delete is for. A ``deleted`` record owns no rows,
  so it never makes a delete possible.

Local code: Windows, macOS, Linux.
"""

from __future__ import annotations

import contextlib
import os
from collections import Counter
from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import duckdb
from rich.console import Console
from rich.markup import escape

from dango.ingestion.file_error_text import FileShapeError
from dango.ingestion.shared_dataset import shared_dataset_note
from dango.validation import quote_identifier

console = Console()

DISAGREE_ERROR_TYPE = "file_records_disagree"
_SHOWN_NAMES = 5
_DELETED = "deleted"


class RowsNotOwned(FileShapeError):
    """A reload whose name-delete would also take rows another live record of the name owns."""

    def __init__(self) -> None:
        super().__init__(
            "another file recorded as loaded has the same name, so its rows cannot be replaced by "
            "name; its earlier rows were kept"
        )


def is_live(status: str | None) -> bool:
    """A record that says its file's rows are in the table (any status but ``deleted``)."""
    return status != _DELETED


def may_delete_rows(
    records: Iterable[tuple[str, str | None]],
    name: str,
    is_own: Callable[[str], bool],
    *,
    untracked_ok: bool = False,
) -> bool:
    """True if the rows named *name* may be deleted by name for the records *is_own* accepts.

    *records* are the source's ``(file_path, status)`` rows. The rows go only when every live
    record of *name* is one of these; rows of a name no live record has go only with
    *untracked_ok* (the upload page: a file no sync loaded, when no other file has its name).
    """
    live = [path for path, status in records if is_live(status) and os.path.basename(path) == name]
    if live:
        return all(is_own(path) for path in live)
    return untracked_ok


def source_records(
    conn: duckdb.DuckDBPyConnection, source_name: str
) -> list[tuple[str, str | None]]:
    """The ``(file_path, status)`` records of *source_name*."""
    return list(
        conn.execute(
            "SELECT file_path, status FROM _dango_file_metadata WHERE source_name = ?",
            [source_name],
        ).fetchall()
    )


@dataclass
class Disagreement:
    """Where the records and the rows differ: the table is missing, or these file names."""

    live_records: int
    table_missing: bool = False
    names: list[str] = field(default_factory=list)


def records_disagree(
    conn: duckdb.DuckDBPyConnection,
    source_name: str,
    target_table: str,
    table_exists: bool,
    gone: Collection[str] = (),
    by_key: bool = False,
) -> Disagreement | None:
    """None when the rows of *target_table* match the live records of *source_name* by file name.

    A name is left out when its only live record's path is in *gone* (paths this run deletes, of
    names no file on disk has): the run deletes every row of it and retires the record anyway.
    *by_key*: also per file key (``_dango_file_path`` against the one live record of each
    ``file_key``, see ``file_keys.py``; a key whose record's path is in *gone* is left out), and
    the names of both are listed.
    """
    by_name = _names_disagree(conn, source_name, target_table, table_exists, gone)
    if not by_key or not table_exists:
        return by_name
    by_keys = _keys_disagree(conn, source_name, target_table, gone)
    if by_keys is None:
        return by_name
    if by_name is not None:
        by_keys.names = sorted(set(by_keys.names) | set(by_name.names))
    return by_keys


def _names_disagree(
    conn: duckdb.DuckDBPyConnection,
    source_name: str,
    target_table: str,
    table_exists: bool,
    gone: Collection[str],
) -> Disagreement | None:
    records = list(
        conn.execute(
            "SELECT file_path, rows_loaded FROM _dango_file_metadata "
            "WHERE source_name = ? AND status IS DISTINCT FROM ?",
            [source_name, _DELETED],
        ).fetchall()
    )
    if not table_exists:
        return Disagreement(len(records), table_missing=True) if records else None
    expected: dict[str | None, int | None] = {}
    for path, rows in records:
        name = os.path.basename(path)
        before = expected.get(name, 0)
        # a count no version writes (NULL) cannot be proven
        expected[name] = None if before is None or rows is None else before + rows
    found: dict[str | None, int] = dict(
        conn.execute(
            f"SELECT _dango_filename, COUNT(*) FROM {target_table} GROUP BY _dango_filename"
        ).fetchall()
    )
    per_name = Counter(os.path.basename(path) for path, _ in records)
    for path, _ in records:
        name = os.path.basename(path)
        if path in gone and per_name[name] == 1:
            expected.pop(name, None)
            found.pop(name, None)
    names = [n for n in set(expected) | set(found) if expected.get(n, 0) != found.get(n, 0)]
    if not names:
        return None
    shown = sorted(("rows with no file name" if n is None else n) for n in names)
    return Disagreement(len(records), names=shown)


def _keys_disagree(
    conn: duckdb.DuckDBPyConnection, source_name: str, target_table: str, gone: Collection[str]
) -> Disagreement | None:
    records = list(
        conn.execute(
            "SELECT file_path, file_key, rows_loaded FROM _dango_file_metadata "
            "WHERE source_name = ? AND status IS DISTINCT FROM ?",
            [source_name, _DELETED],
        ).fetchall()
    )
    expected: dict[str | None, int | None] = {}
    exempt: set[str | None] = set()
    for path, key, rows in records:
        # two live records of one key, or a record without a key, cannot be proven
        expected[key] = None if key is None or key in expected or rows is None else rows
        if path in gone:
            exempt.add(key)
    found: dict[str | None, int] = dict(
        conn.execute(
            f"SELECT _dango_file_path, COUNT(*) FROM {target_table} GROUP BY _dango_file_path"
        ).fetchall()
    )
    keys = [
        k
        for k in set(expected) | set(found)
        if k not in exempt and (expected.get(k, 0) is None or expected.get(k, 0) != found.get(k, 0))
    ]
    if not keys:
        return None
    shown = sorted({"rows with no file" if k is None else k.rsplit("/", 1)[-1] for k in keys})
    return Disagreement(len(records), names=shown)


def disagreement_text(
    source_name: str, table_label: str, disagreement: Disagreement, files_left: bool
) -> str:
    """The refusal: which file names, that nothing changed, and the way on (no path is named)."""
    names = disagreement.names
    shown = ", ".join(names[:_SHOWN_NAMES])
    more = len(names) - _SHOWN_NAMES
    if more > 0:
        shown += f" and {more} more"
    text = (
        f"The rows of {table_label} do not match the files recorded as loaded for "
        f"{len(names)} file name(s): {shown}. Rows were deleted or added outside a sync, or an "
        "earlier sync stopped part-way. Nothing was changed."
    )
    refresh = f"dango sync {source_name} --full-refresh"
    if files_left:
        return f"{text} Run '{refresh}' to load every file again."
    return (
        f"{text} No file of the source is left: put the files back and run '{refresh}', or run "
        f"'dango sync {source_name} --allow-empty-replace' to empty the table."
    )


def empty_table(conn: duckdb.DuckDBPyConnection, source_name: str, target_table: str) -> int:
    """Remove every row of *target_table* and retire every live record, in one transaction.

    Only for ``--allow-empty-replace`` with no file of the source left, when the records and the
    rows disagree (a delete by name cannot reach the rows no record names). Returns how many file
    names lost their rows or records.
    """
    conn.execute("BEGIN TRANSACTION")
    try:
        names = _count(
            conn, f"SELECT COUNT(DISTINCT COALESCE(_dango_filename, '')) FROM {target_table}", []
        )
        retired = _count(
            conn,
            "SELECT COUNT(*) FROM _dango_file_metadata WHERE source_name = ? "
            "AND status IS DISTINCT FROM ?",
            [source_name, _DELETED],
        )
        conn.execute(f"DELETE FROM {target_table}")
        conn.execute(
            "UPDATE _dango_file_metadata SET status = ?, loaded_at = CURRENT_TIMESTAMP "
            "WHERE source_name = ? AND status IS DISTINCT FROM ?",
            [_DELETED, source_name, _DELETED],
        )
        conn.execute("COMMIT")
    except BaseException:
        with contextlib.suppress(Exception):  # the original error is what the caller reports
            conn.execute("ROLLBACK")
        raise
    return max(names, retired)


def _count(conn: duckdb.DuckDBPyConnection, sql: str, params: list[Any]) -> int:
    row = conn.execute(sql, params).fetchone()
    return int(row[0]) if row else 0


def _has_name_column(conn: duckdb.DuckDBPyConnection, schema: str, table: str) -> bool:
    return bool(
        _count(
            conn,
            "SELECT COUNT(*) FROM information_schema.columns WHERE lower(table_schema) = lower(?) "
            "AND lower(table_name) = lower(?) AND lower(column_name) = '_dango_filename'",
            [schema, table],
        )
    )


FOREIGN_TABLE_ERROR_TYPE = "table_not_made_by_loader"


def foreign_table_error(
    conn: duckdb.DuckDBPyConnection, source_name: str, target_schema: str, table_name: str
) -> str | None:
    """Why *table_name* must not be written or replaced, or None when it is the loader's (or absent).

    Every version's file loader gives its table ``_dango_filename``. A table or view of that name
    without it is someone else's: the user's own, or one a removed source of another type left.
    """
    exists = _count(
        conn,
        "SELECT COUNT(*) FROM information_schema.tables WHERE lower(table_schema) = lower(?) "
        "AND lower(table_name) = lower(?)",
        [target_schema, table_name],
    )
    if not exists or _has_name_column(conn, target_schema, table_name):
        return None
    label = f"{target_schema}.{table_name}"
    qualified = f"{quote_identifier(target_schema)}.{quote_identifier(table_name)}"
    return (
        f"{label} already exists but was not made by Dango's file loader (it has no "
        f"_dango_filename column), so '{source_name}' loaded nothing and the table was not "
        "changed. It may be your own table, or one a removed source left. To keep it, rename it "
        f"(ALTER TABLE {qualified} RENAME TO {quote_identifier(table_name + '_kept')} on "
        "data/warehouse.duckdb), then run the sync again."
    )


def _missing_table_text(
    conn: duckdb.DuckDBPyConnection,
    project_root: Path,
    source_name: str,
    target_schema: str,
    table_name: str,
    recorded: int,
) -> str:
    """Files recorded as loaded, no table: a copy an earlier full refresh kept is named."""
    from dango.ingestion.refresh_leftovers import missing_table_error

    message = None
    if target_schema == f"raw_{source_name}" and table_name == source_name:
        message = missing_table_error(conn, project_root, source_name, recorded)
    return message or (
        f"{recorded} file(s) are recorded as loaded, but the table {target_schema}.{table_name} "
        f"does not exist. Run 'dango sync {source_name} --full-refresh' to load the files again."
    )


def refusal_before_sync(
    conn: duckdb.DuckDBPyConnection,
    project_root: Path,
    *,
    source_name: str,
    target_schema: str,
    table_name: str,
    table_exists: bool,
    files_left: bool,
    allow_empty_replace: bool,
    gone: Collection[str] = (),
    by_key: bool = False,
) -> dict[str, Any] | None:
    """A plain sync's result when the live table's rows and the records disagree, else None.

    The result is a refusal (nothing written), or, with no file left and *allow_empty_replace*,
    the table emptied. *conn* is closed when a result is returned or the check raises. With no
    file left and no table, nothing is checked: there is no row anywhere and nothing to load.
    A table or view without ``_dango_filename`` is refused (``foreign_table_error()``): it is not
    the loader's, so nothing is written into it. *gone* and *by_key* are passed to
    ``records_disagree()``.
    """
    if not files_left and not table_exists:
        return None
    target_table = f"{quote_identifier(target_schema)}.{quote_identifier(table_name)}"
    stats = {"new": 0, "updated": 0, "deleted": 0, "skipped": 0, "total_rows": 0}
    try:
        # never written into: not the loader's table (rows of the user's own, or a removed source's)
        foreign = foreign_table_error(conn, source_name, target_schema, table_name)
        found = (
            None
            if foreign
            else records_disagree(conn, source_name, target_table, table_exists, gone, by_key)
        )
    except BaseException:
        conn.close()
        raise
    if foreign is not None:
        conn.close()
        console.print(f"  [red]✗ {escape(foreign)}[/red]")
        return {
            **stats,
            "status": "error",
            "error": foreign,
            "error_type": FOREIGN_TABLE_ERROR_TYPE,
        }
    if found is None:
        return None
    label = f"{target_schema}.{table_name}"
    try:
        if found.table_missing:
            message = _missing_table_text(
                conn, project_root, source_name, target_schema, table_name, found.live_records
            )
            result = {**stats, "status": "error", "error": message, "skipped": found.live_records}
        elif not files_left and allow_empty_replace:
            deleted = empty_table(conn, source_name, target_table)
            console.print(f"  🗑️  No file is left: every row of {escape(label)} was removed")
            return {**stats, "status": "success", "deleted": deleted}
        else:
            message = disagreement_text(source_name, label, found, files_left)
            shared = shared_dataset_note(project_root, source_name, target_schema)
            if shared:
                message = f"{message} {shared}"
            result = {**stats, "status": "error", "error": message}
            result["error_type"] = DISAGREE_ERROR_TYPE
    finally:
        conn.close()
    console.print(f"  [red]✗ {escape(message)}[/red]")
    return result
