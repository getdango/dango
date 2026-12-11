"""dango/ingestion/file_key_rebase.py

Keys are a file's path below the source folder (``file_keys.py``), so a change of the source's
``directory`` setting changes every key. ``rebase_keys()`` runs on every plain sync of a csv /
local_files source, after the fill and before the files are classified: the records of this project
whose key is not the one their path has under the current folder get it, and their rows with them,
in one transaction. Without it an old file's key can become another file's (``src/x.csv`` was
``x.csv``; with ``directory: src/sub``, ``src/sub/x.csv`` is ``x.csv``) and the two files' rows mix.

Local code: Windows, macOS, Linux.
"""

from __future__ import annotations

import contextlib
import os
from pathlib import Path

import duckdb

from dango.ingestion.file_keys import (
    _DELETED,
    _MAP,
    ROW_KEY,
    FillResult,
    _below,
    _refresh,
    _refusal,
    _Refused,
    _separators,
    console,
    file_key,
)
from dango.ingestion.interrupts import reraise_if_interrupt
from dango.validation import quote_identifier


def rebase_keys(
    conn: duckdb.DuckDBPyConnection,
    *,
    source_name: str,
    schema: str,
    table: str,
    table_exists: bool,
    folder: str,
    project_root: str,
    setting: Path,
) -> FillResult:
    """Give the records whose key was made below another source folder (the ``directory`` setting
    changed) the key their path has now, with their rows, in one transaction.

    A copied or moved project's records name the old project, and their key stays (it is what the
    copy's files are matched by): a record outside *project_root* whose path ends in the relative
    *setting* and then its key (``_names_a_copy``). Every other record is rebased, also one under
    an absolute folder outside the project. A file now outside the folder gets its path as key, so
    it is a gone file like any other, and a file still below it keeps one key whatever folder its
    key was made in. Two live records of one key afterwards refuse (nothing changed). Returns
    ``FillResult.keyed`` = the records changed.
    """
    result = FillResult()
    recorded = conn.execute(
        "SELECT file_path, file_key, status FROM _dango_file_metadata "
        "WHERE source_name = ? AND file_key IS NOT NULL ORDER BY file_path",
        [source_name],
    ).fetchall()
    final = {
        path: (
            key
            if _below(path, project_root) is None and _names_a_copy(path, key, setting)
            else file_key(path, folder)
        )
        for path, key, _status in recorded
    }
    changed = {path: final[path] for path, key, _s in recorded if final[path] != key}
    if not changed:
        return result
    target = f"{quote_identifier(schema)}.{quote_identifier(table)}"
    label = f"{schema}.{table}"
    live = [(path, key) for path, key, status in recorded if status != _DELETED]
    conn.execute("BEGIN TRANSACTION")
    try:
        try:
            new_keys = [final[path] for path, _k in live]
            old_keys = [key for _p, key in live]
            if len(set(new_keys)) != len(new_keys) or len(set(old_keys)) != len(old_keys):
                raise _Refused(
                    f"The source folder of '{source_name}' changed, and two files recorded as "
                    "loaded would then have one file path, so their rows cannot be told apart. "
                    f"Nothing was changed. {_refresh(source_name)}"
                )
            taken = set(new_keys)
            for path, _key, status in recorded:
                # a deleted record owns no rows: it goes when a live record takes its key
                if status == _DELETED and final[path] in taken:
                    conn.execute(
                        "DELETE FROM _dango_file_metadata WHERE source_name = ? AND file_path = ?",
                        [source_name, path],
                    )
                    changed.pop(path, None)
            if table_exists:
                conn.execute(f"DROP TABLE IF EXISTS temp.main.{_MAP}")
                conn.execute(f"CREATE TEMP TABLE {_MAP} (name VARCHAR, key VARCHAR)")
                pairs = [(key, final[path]) for path, key in live if path in changed]
                if pairs:
                    conn.executemany(f"INSERT INTO temp.main.{_MAP} VALUES (?, ?)", pairs)
                # one statement: a key that moves to another record's old key is not mixed up
                conn.execute(
                    f"UPDATE {target} SET {ROW_KEY} = m.key FROM temp.main.{_MAP} AS m "
                    f"WHERE {ROW_KEY} = m.name"
                )
                conn.execute(f"DROP TABLE temp.main.{_MAP}")
            for path, key in changed.items():
                conn.execute(
                    "UPDATE _dango_file_metadata SET file_key = ? "
                    "WHERE source_name = ? AND file_path = ?",
                    [key, source_name, path],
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
                f"Could not record the new file paths of {label} after its source folder changed: "
                f"the warehouse refused it ({type(error).__name__}). Nothing was changed. Free "
                f"disk space and run the sync again, or run 'dango sync {source_name} "
                "--full-refresh' to load every file again.",
            )
            return result
    except BaseException:
        with contextlib.suppress(Exception):
            conn.execute("ROLLBACK")
        raise
    result.keyed = len(changed)
    console.print(
        f"  The source folder changed: recorded the new file path of {len(changed)} file(s)"
    )
    return result


def _names_a_copy(path: str, key: str, setting: Path) -> bool:
    """True when *path* is the relative folder *setting*, then *key*, below some other folder: the
    record of a project copied or moved since (its key is still the file's place in the folder).
    An absolute setting never moves with the project, so its records are rebased like any other."""
    if setting.is_absolute():
        return False
    wanted = [p for p in setting.parts if p not in ("", ".")]
    if ".." in wanted:  # a folder beside the project: what follows the last ".." names it
        wanted = wanted[len(wanted) - wanted[::-1].index("..") :]
    if not wanted:
        return False
    text = path
    for sep in _separators()[1:]:
        text = text.replace(sep, "/")
    got = [os.path.normcase(p) for p in text.split("/") if p]
    want = [os.path.normcase(p) for p in [*wanted, *key.split("/")] if p]
    return len(got) > len(want) and got[-len(want) :] == want
