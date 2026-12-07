"""dango/utils/possible_duplicates.py

The saved "rows may be loaded twice" warning of a source: where it lives, reading, saving, clearing
and the message. Detection is in ``dango/ingestion/possible_duplicates.py``.

One JSON file per source in ``.dango/state/possible_duplicates/<source>.json``, replaced atomically.
It names the dataset, the tables and the dlt load ids whose rows may be there twice, and for a
child table (dlt's nested table) its parent tables up to the root table. ``verify`` lists the merge
tables among them: after a later successful load, Dango runs the table's query from the message and
removes the table when it finds no row stored twice (``remove_tables``). ``whole`` lists the upsert
tables: their query checks the whole table, because dlt's upsert gives both copies of a row the
newer load id and parent id when the source sends that key again. Upsert tables, append tables and
tables saved over a file that could not be read are never removed that way. The rest stays until
``dango source clear-duplicate-warning <source>``, or a successful full refresh that reloads the
table (``remove_refreshed``).
A file that cannot be read still counts as a warning (with the tables unknown). Level 0.
Local code: runs on Windows, macOS and Linux.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

STATE_DIR = Path(".dango") / "state" / "possible_duplicates"
CLEAR_COMMAND = "dango source clear-duplicate-warning"
_VERSION = 1


def _record_path(project_root: Path, source_name: str) -> Path:
    from dango.utils.safe_names import contained_child

    contained_child(Path(project_root), source_name, "source name")
    return Path(project_root) / STATE_DIR / f"{source_name}.json"


def _parse(source_name: str, text: str) -> dict[str, Any]:
    try:
        data = json.loads(text)
        tables = data["tables"]
        if not isinstance(tables, dict):
            raise TypeError("tables")
        parents = data.get("parents") or {}
        if not isinstance(parents, dict) or not all(
            isinstance(up, list) and up and all(isinstance(p, str) for p in up)
            for up in parents.values()
        ):
            raise TypeError("parents")  # each child table: a non-empty list of table names
        verify, whole = data.get("verify") or [], data.get("whole") or []
        for names in (verify, whole):
            if not isinstance(names, list) or not all(isinstance(t, str) for t in names):
                raise TypeError("verify or whole")
        return {
            "source": source_name,
            "dataset": str(data["dataset"]),
            "tables": {str(t): sorted(str(i) for i in ids) for t, ids in tables.items()},
            "parents": {str(t): [str(p) for p in up] for t, up in parents.items() if t in tables},
            "verify": sorted(t for t in set(verify) if t in tables),
            "whole": sorted(t for t in set(whole) if t in tables),
            "first_seen": data.get("first_seen"),
        }
    except Exception as exc:
        logger.warning("possible_duplicates_unreadable: %s", type(exc).__name__)
        return {
            "source": source_name,
            "dataset": "",
            "tables": {},
            "parents": {},
            "verify": [],
            "whole": [],
            "first_seen": None,
        }


def read_warning(project_root: Path, source_name: str) -> dict[str, Any] | None:
    """The saved warning of a source, or None when there is none."""
    try:
        path = _record_path(project_root, source_name)
        text = path.read_text(encoding="utf-8")
    except (ValueError, FileNotFoundError):
        return None
    except OSError as exc:
        logger.warning("possible_duplicates_unreadable: %s", type(exc).__name__)
        text = ""
    return _parse(source_name, text)


def list_warnings(project_root: Path) -> list[dict[str, Any]]:
    """Every saved warning of the project, by source name."""
    folder = Path(project_root) / STATE_DIR
    try:
        names = sorted(p.stem for p in folder.glob("*.json") if p.is_file())
    except OSError:
        return []
    return [w for name in names if (w := read_warning(project_root, name)) is not None]


def save_warning(
    project_root: Path,
    source_name: str,
    dataset: str,
    found: dict[str, set[str]],
    parents: dict[str, list[str]] | None = None,
    verify: set[str] | None = None,
    whole: set[str] | None = None,
) -> dict[str, Any]:
    """Add *found* (``{table: {load_id}}``) to the source's warning; what was there stays.

    *parents* names, for each child table, its parent tables, nearest first, up to the root.
    *verify* names the tables of *found* that a later load may check and remove (merge tables). A
    table stays checkable only while every save that named it said so. *whole* names the tables of
    *found* whose query checks the whole table (upsert tables); such a table stays so and is never
    checkable. Over a file that could not be read, no table is made checkable.

    Raises:
        OSError: the file could not be written (the old one, if any, is unchanged).
    """
    from dango.utils.private_files import write_private_text

    path = _record_path(project_root, source_name)
    old = read_warning(project_root, source_name) or {}
    tables = {t: set(ids) for t, ids in (old.get("tables") or {}).items()}
    checkable = set(old.get("verify") or [])
    for table, ids in found.items():
        if table in (verify or set()) and (table not in tables or table in checkable):
            checkable.add(table)
        else:
            checkable.discard(table)
        tables.setdefault(table, set()).update(ids)
    whole_tables = set(old.get("whole") or []) | (set(whole or ()) & set(found))
    if old and not old.get("tables"):
        checkable = set()  # the unreadable file still stands for a warning: never remove it
    checkable -= whole_tables
    lineages = {**(old.get("parents") or {}), **(parents or {})}
    record = {
        "version": _VERSION,
        "source": source_name,
        "dataset": old.get("dataset") or dataset,
        "first_seen": old.get("first_seen") or datetime.now(tz=timezone.utc).isoformat(),
        "tables": {t: sorted(ids) for t, ids in sorted(tables.items())},
        "parents": {t: up for t, up in sorted(lineages.items()) if t in tables},
        "verify": sorted(checkable),
        "whole": sorted(whole_tables),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    write_private_text(path, json.dumps(record, indent=2) + "\n")
    return _parse(source_name, path.read_text(encoding="utf-8"))


def remove_tables(project_root: Path, source_name: str, tables: set[str]) -> None:
    """Remove *tables* from the warning, if they are in its ``verify`` list; no table left: no file.

    Raises:
        OSError: the file could not be written or removed (it is unchanged).
    """
    warning = read_warning(project_root, source_name)
    if warning is not None:
        _drop(project_root, source_name, warning, tables & set(warning["verify"]))


def remove_refreshed(project_root: Path, source_name: str, dataset: str, tables: set[str]) -> None:
    """Remove *tables* from the warning after a full refresh reloaded them in *dataset*.

    Only when the warning is about *dataset*. A warning whose tables are not known (its file could
    not be read) stays. No table left: no file.

    Raises:
        OSError: the file could not be written or removed (it is unchanged).
    """
    warning = read_warning(project_root, source_name)
    if warning is not None and warning["dataset"] == dataset:
        _drop(project_root, source_name, warning, tables & set(warning["tables"]))


def _drop(project_root: Path, source_name: str, warning: dict[str, Any], gone: set[str]) -> None:
    """Write *warning* without the tables *gone*; with no table left, remove the file."""
    from dango.utils.private_files import write_private_text

    if not gone:
        return
    left = {t: ids for t, ids in warning["tables"].items() if t not in gone}
    if not left:
        clear_warning(project_root, source_name)
        return
    record = {
        "version": _VERSION,
        "source": source_name,
        "dataset": warning["dataset"],
        "first_seen": warning["first_seen"],
        "tables": left,
        "parents": {t: up for t, up in warning["parents"].items() if t in left},
        "verify": [t for t in warning["verify"] if t in left],
        "whole": [t for t in warning["whole"] if t in left],
    }
    write_private_text(_record_path(project_root, source_name), json.dumps(record, indent=2) + "\n")


def clear_warning(project_root: Path, source_name: str) -> bool:
    """Remove the source's warning. True when there was one.

    Raises:
        ValueError: the name is not a single path component.
    """
    try:
        _record_path(project_root, source_name).unlink()
    except FileNotFoundError:
        return False
    return True


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _quote_text(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def qualified_tables(warning: dict[str, Any]) -> list[str]:
    """``dataset.table`` names of the warning."""
    dataset = warning.get("dataset") or ""
    return [f"{dataset}.{t}" if dataset else t for t in sorted(warning.get("tables") or {})]


def duplicate_query(
    dataset: str,
    table: str,
    load_ids: list[str],
    parents: list[str] | None = None,
    whole: bool = False,
) -> str:
    """Read-only query listing the rows of *table* that are stored more than once.

    A root table is narrowed to the rows of *load_ids*. A direct child of the root table is narrowed
    to the rows under those root rows. A deeper child table, or any table when *whole*, is checked
    whole.
    """
    where = ""
    ids = ", ".join(_quote_text(i) for i in load_ids)
    narrow = bool(load_ids) and not whole
    if narrow and not parents:
        where = f" WHERE _dlt_load_id IN ({ids})"
    elif narrow and parents and len(parents) == 1:
        root = f"{_quote_ident(dataset)}.{_quote_ident(parents[0])}"
        where = (
            f" WHERE _dlt_parent_id IN (SELECT _dlt_id FROM {root} WHERE _dlt_load_id IN ({ids}))"
        )
    return (
        f"SELECT _dlt_id, COUNT(*) AS copies FROM {_quote_ident(dataset)}.{_quote_ident(table)}"
        f"{where} GROUP BY _dlt_id HAVING COUNT(*) > 1;"
    )


def table_query(warning: dict[str, Any], table: str) -> str:
    """The query the message gives for *table* of *warning*."""
    return duplicate_query(
        warning["dataset"],
        table,
        warning["tables"][table],
        (warning.get("parents") or {}).get(table),
        table in (warning.get("whole") or []),
    )


def warning_text(warning: dict[str, Any]) -> str:
    """The message shown wherever the warning appears (plain ASCII; no row values, no paths)."""
    source = warning["source"]
    tables = warning.get("tables") or {}
    lines = [f"Warning: some rows of source '{source}' may be in the warehouse twice."]
    if tables:
        lines += [
            "A sync stopped after it had written rows to these tables, but before it noted that,",
            f"so a later sync wrote the same rows again: {', '.join(qualified_tables(warning))}.",
            "Dango has not changed or deleted any row. To list the rows stored more than once",
            "(read-only):",
        ]
        parents = warning.get("parents") or {}
        lines += ["  " + table_query(warning, t) for t in sorted(tables)]
        lines.append("If a query returns no rows, nothing in that table was stored twice.")
        if parents:
            child, up = sorted(parents.items())[0]
            lines.append(
                f"(A table such as '{child}' holds the lists found inside the rows of '{up[-1]}'.)"
            )
    else:
        lines.append("The saved warning cannot be read, so the tables are not known.")
    lines += [
        "Identical rows are sometimes legitimate (for example, when the source itself sends the",
        "same record twice or sets its own row ids), so check before removing any.",
        f"When you have checked, run: {CLEAR_COMMAND} {source}",
    ]
    if tables:
        lines.append(
            f"(a successful 'dango sync {source} --full-refresh' also clears the tables it reloads)."
        )
    return "\n".join(lines)


def history_field(warning: dict[str, Any]) -> dict[str, Any]:
    """What a sync history entry stores about an active warning."""
    return {"tables": qualified_tables(warning), "message": warning_text(warning)}
