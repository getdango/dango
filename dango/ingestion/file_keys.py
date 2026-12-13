"""dango/ingestion/file_keys.py

Which file each row of a csv / local_files source came from: its *key*, the file's path below the
source folder with ``/`` separators (``2026-09/sales.csv``), or the path as listed when the file is
not below the folder (an absolute ``file_pattern``). Rows carry it in ``_dango_file_path`` and the
file records (``_dango_file_metadata``) in ``file_key``; both are written in the transaction that
loads the file, so a row and its record always hold the same key. ``file_path`` keeps its meaning
(the absolute path where the file was last listed) and the records' primary key is unchanged, so
1.0.14 keeps working on a warehouse with keys (it ignores both columns and writes NULL keys).

``fill_file_keys()`` gives the rows and records that have no key one (rows written before 1.0.15,
or by 1.0.14 after a downgrade). It runs at the start of a plain sync, after the per-name check of
``file_records.refusal_before_sync()`` has passed, in one transaction, and proves its result before
it commits: no row without a key, and per key exactly ``rows_loaded`` rows of one live record.
Anything it cannot prove changes nothing and refuses the sync with the way out:

- R2: two or more files of one name are recorded as loaded and two of them are still there (the
  rows cannot be told apart). When only one of them is still listed and the others are gone
  (a file edited, then moved to another folder, by 1.0.10-1.0.14), their records become that file's
  one record with every row of the name, marked to load again: the sync then replaces the rows by
  loading the file (nothing is deleted before the new rows are in).
- R3: the table already has a ``_dango_file_path`` column (any letter case) that Dango did not
  fill (values while no record has a key, or not text): it is never overwritten.
- R4: two live records get one key.
- R5: the warehouse refuses a statement (the table is a view, the disk is full): the error type is
  named, never DuckDB's text.
- The proof fails: the same refusal as a per-name disagreement.

A key that already exists is never computed again (a copied project keeps its relative keys). A
record that has none gets: the key of the listed file at its path; else its path below the source
folder; else, for a project copied or moved before 1.0.15 (the record names the old project's
folder), its path below the configured relative ``directory`` when that folder name appears once
in it; else its path. A key that names another file than the rows came from only makes that record
look gone or changed: its rows are reloaded or deleted by that same key, never another file's.

Local code: Windows, macOS, Linux.
"""

from __future__ import annotations

import contextlib
import os
from collections import defaultdict
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import duckdb
from rich.console import Console
from rich.markup import escape

from dango.ingestion.interrupts import reraise_if_interrupt
from dango.validation import quote_identifier

console = Console()

ROW_KEY = "_dango_file_path"
RECORD_KEY = "file_key"
FILE_KEYS_ERROR_TYPE = "file_keys_not_recorded"
# a record whose file must load again (its rows are several files' rows): every version reloads a
# file whose time is newer than the recorded one
MUST_RELOAD_MTIME = datetime(1970, 1, 1)
_DELETED = "deleted"
_MAP = "_dango_file_key_map"
_SHOWN = 5


def _separators() -> tuple[str, ...]:
    return ("/", "\\") if os.sep == "\\" else ("/",)


def _below(path: str, folder: str) -> str | None:
    """*path* below *folder* with ``/`` separators, or None when it is not below it.

    Plain prefix removal (never resolving links), letter case as the OS compares paths.
    """
    seps = _separators()
    base = folder.rstrip("".join(seps)) or folder[:1]
    head, rest = path[: len(base)], path[len(base) :]
    if os.path.normcase(head) != os.path.normcase(base):
        return None
    if base not in seps and (not rest or rest[0] not in seps):
        return None
    rest = rest.lstrip("".join(seps))
    if not rest:
        return None
    return rest.replace("\\", "/") if os.sep == "\\" else rest


def file_key(path: str, folder: str) -> str:
    """The key of a listed file: its path below *folder*, or *path* itself when not below it."""
    return _below(path, folder) or path


def below_setting(path: str, setting: Path) -> str | None:
    """*path* below the relative folder *setting* when its parts appear exactly once in *path*.

    For a record an earlier version wrote in a project that was copied or moved since: it names the
    old project's folder, and the file's place in that folder is what the record's rows came from.
    """
    if setting.is_absolute():
        return None
    wanted = [p for p in setting.parts if p not in ("", ".")]
    if not wanted or ".." in wanted:
        return None
    text = path
    for sep in _separators()[1:]:
        text = text.replace(sep, "/")
    parts = text.split("/")
    norm = [os.path.normcase(p) for p in parts]
    want = [os.path.normcase(p) for p in wanted]
    width = len(want)
    found = [i for i in range(1, len(parts) - width) if norm[i : i + width] == want]
    if len(found) != 1:
        return None
    rest = [p for p in parts[found[0] + width :] if p]
    return "/".join(rest) or None


@dataclass
class FillPlace:
    """Where the source's files are: the folder as listed, its setting, and what is there now."""

    folder: str
    setting: Path
    listed: Mapping[str, str]  # listed path -> key
    present: Callable[[str], bool]  # a recorded path whose file is still there (listed or not)
    gone: Collection[str] = ()  # recorded paths this run deletes whose name no file has


@dataclass
class FillResult:
    """``refusal`` (the load's result, connection closed) or what the fill changed."""

    refusal: dict[str, Any] | None = None
    keyed: int = 0
    reload: list[str] = field(default_factory=list)  # paths whose record now owns a name's rows


class _Refused(Exception):
    def __init__(self, text: str) -> None:
        super().__init__(text)
        self.text = text


def _one(conn: duckdb.DuckDBPyConnection, sql: str, params: list[Any] | None = None) -> Any:
    row = conn.execute(sql, params or []).fetchone()
    return row[0] if row else None


def _row_key_column(conn: duckdb.DuckDBPyConnection, schema: str, table: str) -> str | None:
    """The data type of the table's ``_dango_file_path`` column (any letter case), or None."""
    found = _row_key_spelling(conn, schema, table)
    return None if found is None else found[1]


def _row_key_spelling(
    conn: duckdb.DuckDBPyConnection, schema: str, table: str
) -> tuple[str, str] | None:
    """The name as spelled and the data type of the ``_dango_file_path`` column, or None."""
    row = conn.execute(
        "SELECT column_name, data_type FROM information_schema.columns "
        "WHERE lower(table_schema) = lower(?) AND lower(table_name) = lower(?) "
        "AND lower(column_name) = lower(?)",
        [schema, table, ROW_KEY],
    ).fetchone()
    return None if row is None else (str(row[0]), str(row[1]))


def _warehouse_file(conn: duckdb.DuckDBPyConnection) -> str:
    """The file of the connection's database, for advice the user runs on it."""
    path = _one(
        conn, "SELECT path FROM duckdb_databases() WHERE database_name = current_database()"
    )
    return str(path) if path else "the warehouse"


def _has_record_key(conn: duckdb.DuckDBPyConnection) -> bool:
    return bool(
        _one(
            conn,
            "SELECT COUNT(*) FROM information_schema.columns WHERE table_schema = 'main' "
            "AND table_name = '_dango_file_metadata' AND column_name = ?",
            [RECORD_KEY],
        )
    )


def fill_needed(
    conn: duckdb.DuckDBPyConnection, source_name: str, schema: str, table: str, table_exists: bool
) -> bool:
    """True when a record of *source_name* or a row of its table has no key (or no key column)."""
    if _has_record_key(conn):
        unkeyed = _one(
            conn,
            "SELECT COUNT(*) FROM _dango_file_metadata WHERE source_name = ? AND file_key IS NULL",
            [source_name],
        )
    else:
        unkeyed = _one(
            conn, "SELECT COUNT(*) FROM _dango_file_metadata WHERE source_name = ?", [source_name]
        )
    if unkeyed:
        return True
    if not table_exists:
        return False
    if _row_key_column(conn, schema, table) is None:
        return True
    target = f"{quote_identifier(schema)}.{quote_identifier(table)}"
    return bool(_one(conn, f"SELECT COUNT(*) FROM {target} WHERE {ROW_KEY} IS NULL"))


def _refusal(source_name: str, text: str) -> dict[str, Any]:
    console.print(f"  [red]✗ {escape(text)}[/red]")
    return {
        "status": "error",
        "error": text,
        "error_type": FILE_KEYS_ERROR_TYPE,
        "new": 0,
        "updated": 0,
        "deleted": 0,
        "skipped": 0,
        "total_rows": 0,
    }


def _shown(items: list[str]) -> str:
    text = "; ".join(items[:_SHOWN])
    return text + (f"; and {len(items) - _SHOWN} more" if len(items) > _SHOWN else "")


def _refresh(source_name: str) -> str:
    return f"Run 'dango sync {source_name} --full-refresh' to load every file again."


def _key_records(
    conn: duckdb.DuckDBPyConnection, source_name: str, place: FillPlace
) -> dict[str, tuple[str, str | None, int | None]]:
    """Step 2: give every record of the source without a key one; drop the ``deleted`` records
    that then share a key with another record. Returns ``file_path -> (key, status, rows)``."""
    records = conn.execute(
        "SELECT file_path, file_key, status, rows_loaded, loaded_at FROM _dango_file_metadata "
        "WHERE source_name = ? ORDER BY file_path",
        [source_name],
    ).fetchall()
    keys: dict[str, str] = {path: key for path, key, *_ in records if key is not None}
    computed: dict[str, str] = {}
    guessed: dict[str, str] = {}  # keys taken from the folder setting (a copied project's record)
    for path, key, *_ in records:
        if key is not None:
            continue
        if path in place.listed:
            computed[path] = place.listed[path]
        elif (below := _below(path, place.folder)) is not None:
            computed[path] = below
        elif (layout := below_setting(path, place.setting)) is not None:
            guessed[path] = layout
        else:
            computed[path] = path
    taken = set(keys.values()) | set(computed.values())
    for path, key in guessed.items():
        clash = key in taken or list(guessed.values()).count(key) > 1
        computed[path] = path if clash else key
    keys.update(computed)

    by_key: dict[str, list[tuple[str, str | None, Any]]] = defaultdict(list)
    for path, _key, status, _rows, loaded_at in records:
        by_key[keys[path]].append((path, status, loaded_at))
    dropped: set[str] = set()
    for key, owners in by_key.items():
        live = [p for p, s, _t in owners if s != _DELETED]
        if len(live) > 1:
            raise _Refused(
                f"Two files recorded as loaded for '{source_name}' have one file path "
                f"({key}), so their rows cannot be told apart. Nothing was changed. "
                f"{_refresh(source_name)}"
            )
        if len(owners) > 1:
            keep = live[0] if live else max(owners, key=lambda o: (str(o[2]), o[0]))[0]
            dropped.update(p for p, _s, _t in owners if p != keep)
    for path in sorted(dropped):
        conn.execute(
            "DELETE FROM _dango_file_metadata WHERE source_name = ? AND file_path = ?",
            [source_name, path],
        )
    for path in sorted(set(computed) - dropped):
        conn.execute(
            "UPDATE _dango_file_metadata SET file_key = ? WHERE source_name = ? AND file_path = ?",
            [computed[path], source_name, path],
        )
    return {
        path: (keys[path], status, rows)
        for path, _k, status, rows, _t in records
        if path not in dropped
    }


def _one_record_per_name(
    conn: duckdb.DuckDBPyConnection,
    source_name: str,
    records: dict[str, tuple[str, str | None, int | None]],
    place: FillPlace,
    result: FillResult,
) -> tuple[dict[str, str], set[str]]:
    """Step 4's mapping ``name -> key`` from the one live record per file name, and the names
    whose records were made one (their rows are several files' rows)."""
    by_name: dict[str, list[str]] = defaultdict(list)
    for path, (_key, status, _rows) in records.items():
        if status != _DELETED:
            by_name[os.path.basename(path)].append(path)
    both_there: list[str] = []
    mapping: dict[str, str] = {}
    merged: set[str] = set()
    for name, paths in sorted(by_name.items()):
        if len(paths) == 1:
            mapping[name] = records[paths[0]][0]
            continue
        there = [p for p in paths if place.present(p)]
        if len(there) > 1:
            both_there.append(f"{name} ({', '.join(sorted(records[p][0] for p in there))})")
            continue
        listed = [p for p in paths if p in place.listed]
        owner = listed[0] if listed else (there[0] if there else sorted(paths)[0])
        rows = [records[p][2] for p in paths]
        if any(r is None for r in rows):
            raise _Refused(
                f"The rows of {name} in '{source_name}' cannot be matched to its files (a record "
                f"has no row count). Nothing was changed. {_refresh(source_name)}"
            )
        total = sum(r for r in rows if r is not None)
        for path in paths:
            if path != owner:
                conn.execute(
                    "UPDATE _dango_file_metadata SET status = ?, loaded_at = CURRENT_TIMESTAMP "
                    "WHERE source_name = ? AND file_path = ?",
                    [_DELETED, source_name, path],
                )
        conn.execute(
            "UPDATE _dango_file_metadata SET rows_loaded = ?, file_mtime = ? "
            "WHERE source_name = ? AND file_path = ?",
            [total, MUST_RELOAD_MTIME, source_name, owner],
        )
        for path in paths:
            records[path] = (records[path][0], _DELETED, records[path][2])
        records[owner] = (records[owner][0], "loaded", total)
        mapping[name] = records[owner][0]
        merged.add(name)
        result.reload.append(owner)
    if both_there:
        raise _Refused(
            f"Two or more files with the same name are recorded as loaded for '{source_name}' "
            f"and are still in the source folder: {_shown(both_there)}. Their rows cannot be told "
            "apart, so the file of each row was not recorded. Nothing was changed. Move or "
            f"rename one of them out of the source folder, or run 'dango sync {source_name} "
            "--full-refresh' to load every file again."
        )
    return mapping, merged


def _prove(
    conn: duckdb.DuckDBPyConnection,
    target: str,
    records: dict[str, tuple[str, str | None, int | None]],
    exempt: set[str],
) -> bool:
    """Step 5: no row without a key, and per key the rows of its one live record."""
    if _one(conn, f"SELECT COUNT(*) FROM {target} WHERE {ROW_KEY} IS NULL"):
        return False
    expected = {key: rows for key, status, rows in records.values() if status != _DELETED}
    found = dict(conn.execute(f"SELECT {ROW_KEY}, COUNT(*) FROM {target} GROUP BY 1").fetchall())
    for key in set(expected) | set(found):
        if key not in expected:
            return False
        if key in exempt:
            continue
        if expected[key] is None or expected[key] != found.get(key, 0):
            return False
    return True


def fill_file_keys(
    conn: duckdb.DuckDBPyConnection,
    *,
    source_name: str,
    schema: str,
    table: str,
    table_exists: bool,
    place: FillPlace,
) -> FillResult:
    """Give the source's records and rows their keys, proven, in one transaction (see module).

    On a refusal the connection is closed and ``FillResult.refusal`` is the load's result; an
    interrupt or unexpected error rolls back and propagates (the caller closes the connection).
    """
    result = FillResult()
    target = f"{quote_identifier(schema)}.{quote_identifier(table)}"
    label = f"{schema}.{table}"
    conn.execute("BEGIN TRANSACTION")
    try:
        try:
            # step 3 checks first: whether a column of this name is the user's, before any change
            if table_exists:
                found = _row_key_spelling(conn, schema, table)
                keyed_before = _has_record_key(conn) and _one(
                    conn,
                    "SELECT COUNT(*) FROM _dango_file_metadata "
                    "WHERE source_name = ? AND file_key IS NOT NULL",
                    [source_name],
                )
                # Dango spells it in lower case: any other spelling is the user's (the loader's
                # schema checks would take it for a data column and every reload would fail)
                if found is not None and (
                    found[0] != ROW_KEY
                    or found[1].upper() != "VARCHAR"
                    or (
                        not keyed_before
                        and _one(conn, f"SELECT COUNT(*) FROM {target} WHERE {ROW_KEY} IS NOT NULL")
                    )
                ):
                    raise _Refused(
                        f"{label} already has a column named {ROW_KEY} (any letter case) that "
                        "Dango did not fill. Dango records the file of each row in that column, "
                        "so nothing was changed and your column was kept as it is. Rename it "
                        f"(ALTER TABLE {target} RENAME COLUMN {quote_identifier(found[0])} TO "
                        f"{quote_identifier(ROW_KEY + '_kept')} on {_warehouse_file(conn)}), then "
                        "run the sync again."
                    )
            # steps 1-2
            conn.execute(
                f"ALTER TABLE _dango_file_metadata ADD COLUMN IF NOT EXISTS {RECORD_KEY} VARCHAR"
            )
            records = _key_records(conn, source_name, place)
            result.keyed = sum(1 for _k, s, _r in records.values() if s != _DELETED)
            if table_exists:
                mapping, merged = _one_record_per_name(conn, source_name, records, place, result)
                # steps 3-4: every row of a mapped name, also one that has a key already
                conn.execute(f"ALTER TABLE {target} ADD COLUMN IF NOT EXISTS {ROW_KEY} VARCHAR")
                conn.execute(f"DROP TABLE IF EXISTS temp.main.{_MAP}")
                conn.execute(f"CREATE TEMP TABLE {_MAP} (name VARCHAR, key VARCHAR)")
                if mapping:
                    conn.executemany(
                        f"INSERT INTO temp.main.{_MAP} VALUES (?, ?)", list(mapping.items())
                    )
                conn.execute(
                    f"UPDATE {target} SET {ROW_KEY} = m.key FROM temp.main.{_MAP} AS m "
                    "WHERE _dango_filename = m.name"
                )
                conn.execute(f"DROP TABLE temp.main.{_MAP}")
                # a gone file a crash half-deleted (1.0.14): this run deletes its rows by key
                exempt = {
                    records[p][0]
                    for p in place.gone
                    if p in records and os.path.basename(p) not in merged
                }
                if not _prove(conn, target, records, exempt):
                    raise _Refused(
                        f"The rows of {label} could not be matched to the files recorded as "
                        "loaded, so the file of each row was not recorded. Nothing was changed. "
                        f"{_refresh(source_name)}"
                    )
            conn.execute("COMMIT")
        except _Refused as refused:
            conn.execute("ROLLBACK")
            conn.close()
            result.refusal = _refusal(source_name, refused.text)
            return result
        except duckdb.Error as error:
            reraise_if_interrupt(error)
            conn.execute("ROLLBACK")
            conn.close()
            result.refusal = _refusal(
                source_name,
                f"Could not record the file of each row in {label}: the warehouse refused it "
                f"({type(error).__name__}). Nothing was changed. If {label} was changed by hand "
                "(a view in its place, a column type), put it back; otherwise free disk space "
                f"and run the sync again, or run 'dango sync {source_name} --full-refresh' to "
                "load every file again.",
            )
            return result
    except BaseException:
        with contextlib.suppress(Exception):
            conn.execute("ROLLBACK")
        raise
    if result.keyed and table_exists:
        console.print(f"  Recorded the file path of {result.keyed} file(s) in {escape(label)}")
    for path in result.reload:
        console.print(
            f"  {escape(os.path.basename(path))}: rows of earlier files with this name are "
            "replaced by loading it again"
        )
    return result
